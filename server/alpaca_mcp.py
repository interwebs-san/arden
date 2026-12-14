"""Alpaca MCP bridge (v2.6) — Arden talks to Alpaca's official MCP server.

The bridge spawns ``uvx alpaca-mcp-server`` as a child process and
speaks MCP over stdio (JSON-RPC 2.0, newline-delimited): ``initialize``,
``tools/list``, ``tools/call``. It presents a curated subset as ordinary
registry tools under an ``alpaca.`` prefix.

Phase 1 is READ-ONLY PAPER, and the bridge is the enforcer:

- The allowlist is enforced BY TOOL NAME in this module. Toolset
  filtering (``ALPACA_TOOLSETS``) is NOT trusted — the ``account``
  toolset contains a mutating tool (``update_account_config``), so
  toolset filtering alone is not a read-only guarantee. Anything not
  allowlisted is never exposed, even if the server offers it.
- Every mutating tool is refused by the bridge BEFORE the call reaches
  the child, with a plain error naming the tool and the phase. A
  refused call is never silently downgraded to a read.
- Keys are PAPER ONLY. The paper pair comes from
  ``~/.arden_runtime/alpaca_paper_key.json`` (0600,
  ``{"api_key", "secret_key"}``) or the ``ALPACA_PAPER_API_KEY`` /
  ``ALPACA_PAPER_SECRET_KEY`` env vars. ``ALPACA_PAPER_TRADE=true``
  is HARDCODED — the bridge refuses to start the child with paper
  trading off. The live pair is never read, never mapped, never
  logged. Key values are never logged, never returned in tool
  results, and never written into the workspace.

Transport notes: one call in flight at a time (serialized with a
lock). Per-call timeout 60 s. A 429 from Alpaca is surfaced to the
planner as a rate-limit error, not retried silently. If the child
dies, the bridge respawns it once, then reports the failure plainly
instead of retrying forever. The child is spawned LAZILY — on the
first ``alpaca.*`` call, not at server startup — and is killed on
server shutdown (atexit).

Stdlib only (json, subprocess, threading). No new dependency.
The spawn function and the key source are injectable so tests can
drive the bridge against a mock MCP server with no real Alpaca
connection and no uvx.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

CALL_TIMEOUT_SECONDS = 60
SPAWN_COMMAND = ("uvx", "alpaca-mcp-server")
PROTOCOL_VERSION = "2024-11-05"
CLIENT_NAME = "arden"
CLIENT_VERSION = "2.6.0"

# Phase 1 allowlist — every read tool in the MCP spec. Registry names
# mirror the MCP tools with an ``alpaca.`` prefix.
ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        # Account (reads only)
        "get_account_info",
        "get_account_config",
        "get_portfolio_history",
        "get_account_activities",
        "get_account_activities_by_type",
        # Orders (reads only)
        "get_orders",
        "get_order_by_id",
        "get_order_by_client_id",
        # Positions
        "get_all_positions",
        "get_open_position",
        # Watchlists (reads only)
        "get_watchlists",
        "get_watchlist_by_id",
        # Assets
        "get_all_assets",
        "get_asset",
        "get_option_contracts",
        "get_option_contract",
        "get_calendar",
        "get_clock",
        "get_corporate_action_announcements",
        "get_corporate_action_announcement",
        # Stock data
        "get_stock_bars",
        "get_stock_quotes",
        "get_stock_trades",
        "get_stock_latest_bar",
        "get_stock_latest_quote",
        "get_stock_latest_trade",
        "get_stock_snapshot",
        "get_most_active_stocks",
        "get_market_movers",
        # Crypto data
        "get_crypto_bars",
        "get_crypto_quotes",
        "get_crypto_trades",
        "get_crypto_latest_bar",
        "get_crypto_latest_quote",
        "get_crypto_latest_trade",
        "get_crypto_snapshot",
        "get_crypto_latest_orderbook",
        # Options data
        "get_option_bars",
        "get_option_trades",
        "get_option_latest_trade",
        "get_option_latest_quote",
        "get_option_snapshot",
        "get_option_chain",
        "get_option_exchange_codes",
        # Fixed income
        "get_fixed_income_latest_quotes",
        # Corporate actions & news
        "get_corporate_actions",
        "get_news",
    }
)

# Refused in phase 1 — every mutating tool. The bridge rejects the
# call before it reaches the child.
REFUSED_TOOLS: frozenset[str] = frozenset(
    {
        "place_stock_order",
        "place_crypto_order",
        "place_option_order",
        "replace_order_by_id",
        "cancel_order_by_id",
        "cancel_all_orders",
        "close_position",
        "close_all_positions",
        "exercise_options_position",
        "do_not_exercise_options_position",
        "update_account_config",
        "create_watchlist",
        "update_watchlist_by_id",
        "delete_watchlist_by_id",
        "add_asset_to_watchlist_by_id",
        "remove_asset_from_watchlist_by_id",
    }
)


class AlpacaNotConfigured(Exception):
    """No paper key pair is available (file or env)."""


class AlpacaRefused(Exception):
    """The bridge refused the call (mutating tool / not allowlisted)."""


class AlpacaError(Exception):
    """The child or Alpaca failed the call (transport, timeout, 429,
    or an MCP error). ``rate_limited`` is True for a 429."""

    def __init__(self, message: str = "", *, rate_limited: bool = False):
        super().__init__(message)
        self.rate_limited = rate_limited


def default_paper_key_file() -> Path:
    """The paper key file (v2.6). Env override wins; otherwise the
    default outside the workspace and outside the repo."""
    override = os.environ.get("ARDEN_ALPACA_PAPER_KEY_FILE", "")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".arden_runtime" / "alpaca_paper_key.json"


def load_paper_keys(
    key_file: str | Path | None = None,
    env: dict | None = None,
) -> tuple[str, str]:
    """Load the PAPER pair. Env vars ``ALPACA_PAPER_API_KEY`` /
    ``ALPACA_PAPER_SECRET_KEY`` win when both are present; otherwise
    the JSON file ``{"api_key", "secret_key"}``. The LIVE pair is
    never read. Raises AlpacaNotConfigured when nothing usable is
    found. Key values are returned to the caller (the bridge, which
    maps them into the child's env) and are never logged."""
    env = os.environ if env is None else env
    api_key = (env.get("ALPACA_PAPER_API_KEY") or "").strip()
    secret = (env.get("ALPACA_PAPER_SECRET_KEY") or "").strip()
    if api_key and secret:
        return api_key, secret
    path = Path(key_file).expanduser() if key_file else default_paper_key_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AlpacaNotConfigured(
            "no Alpaca paper key found — store the paper pair in "
            f"{path} (0600) or set ALPACA_PAPER_API_KEY / "
            f"ALPACA_PAPER_SECRET_KEY ({exc})"
        ) from exc
    api_key = str(data.get("api_key") or "").strip()
    secret = str(data.get("secret_key") or "").strip()
    if not api_key or not secret:
        raise AlpacaNotConfigured(
            f"paper key file {path} has no usable api_key/secret_key — "
            "store the paper pair there (0600)"
        )
    return api_key, secret


def _default_spawn(env: dict):
    """Spawn the real MCP server child."""
    return subprocess.Popen(
        list(SPAWN_COMMAND),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        bufsize=0,
    )


class _ChildReader(threading.Thread):
    """Reads NDJSON lines from the child's stdout into a queue.
    EOF (child died) is signalled by putting None on the queue."""

    def __init__(self, stdout, inbox: "queue.Queue"):
        super().__init__(daemon=True)
        self._stdout = stdout
        self._inbox = inbox

    def run(self):
        try:
            while True:
                line = self._stdout.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    self._inbox.put(json.loads(line.decode("utf-8", "replace")))
                except ValueError:
                    continue
        except (OSError, ValueError):
            pass
        finally:
            self._inbox.put(None)


class AlpacaMcpBridge:
    """The MCP bridge. One instance per server; lazy child spawn."""

    def __init__(
        self,
        key_file: str | Path | None = None,
        env: dict | None = None,
        spawn_fn=None,
        paper_trade: bool = True,
    ):
        # ALPACA_PAPER_TRADE is hardcoded true in phase 1. The
        # constructor refuses paper off outright — there is no code
        # path that starts the child with paper trading off.
        if not paper_trade:
            raise ValueError(
                "Alpaca MCP phase 1 is paper-only — the bridge refuses "
                "to start the child with paper trading off"
            )
        self._key_file = key_file
        self._env = env
        self._spawn_fn = spawn_fn or _default_spawn
        self._lock = threading.Lock()
        self._child = None
        self._reader: _ChildReader | None = None
        self._inbox: queue.Queue | None = None
        self._next_id = 1
        self._available: set[str] | None = None
        self._configured: bool | None = None
        self._spawned_env: dict | None = None
        atexit.register(self.close)

    # ---- configuration ----------------------------------------------

    def configured(self) -> bool:
        """True when a paper key pair is available (file or env)."""
        if self._configured is None:
            try:
                load_paper_keys(self._key_file, self._env)
                self._configured = True
            except AlpacaNotConfigured:
                self._configured = False
        return self._configured

    def status(self) -> dict:
        """What /health and the briefing need: configured, paper,
        child state, and how many allowlisted tools the child
        actually offers (None until the first call). No key values."""
        child = "stopped"
        if self._child is not None:
            child = "running" if self._child.poll() is None else "dead"
        return {
            "configured": self.configured(),
            "paper_trade": True,
            "child": child,
            "tools_available": (
                len(self._available) if self._available is not None else None
            ),
        }

    # ---- child lifecycle ---------------------------------------------

    def _child_env(self) -> dict:
        """The child's env: the paper pair mapped into the names the
        MCP server reads, paper trade hardcoded on. The live pair is
        never read or mapped. The returned dict is kept for tests to
        inspect (key values never leave this module's callers)."""
        api_key, secret = load_paper_keys(self._key_file, self._env)
        child_env = dict(os.environ if self._env is None else self._env)
        child_env["ALPACA_API_KEY"] = api_key
        child_env["ALPACA_SECRET_KEY"] = secret
        child_env["ALPACA_PAPER_TRADE"] = "true"
        return child_env

    def _spawn(self) -> None:
        """Spawn a fresh child and run the MCP handshake (initialize
        + notifications/initialized + tools/list). Raises AlpacaError
        when the child cannot be started or does not answer."""
        env = self._child_env()
        try:
            child = self._spawn_fn(env)
        except Exception as exc:
            raise AlpacaError(f"could not start uvx alpaca-mcp-server: {exc}") from exc
        self._child = child
        self._spawned_env = env
        self._inbox = queue.Queue()
        self._reader = _ChildReader(child.stdout, self._inbox)
        self._reader.start()
        try:
            self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
                },
                timeout=CALL_TIMEOUT_SECONDS,
            )
            self._notify("notifications/initialized")
            listed = self._request("tools/list", {}, timeout=CALL_TIMEOUT_SECONDS)
        except AlpacaError:
            self._kill_child()
            raise
        names = {
            tool.get("name")
            for tool in (listed or {}).get("tools", [])
            if isinstance(tool, dict) and tool.get("name")
        }
        self._available = set(names) & set(ALLOWED_TOOLS)

    def _kill_child(self) -> None:
        child = self._child
        self._child = None
        self._reader = None
        self._inbox = None
        self._available = None
        if child is None:
            return
        try:
            child.terminate()
        except Exception:
            pass
        try:
            child.wait(timeout=5)
        except Exception:
            try:
                child.kill()
            except Exception:
                pass

    def close(self) -> None:
        """Kill the child (server shutdown). Safe to call twice."""
        with self._lock:
            self._kill_child()

    def _ensure_child(self) -> None:
        """Spawn the child on first use, or respawn it once when it
        died. A second death in the same call is a plain failure."""
        if self._child is not None and self._child.poll() is None:
            return
        if self._child is not None:
            self._kill_child()
        self._spawn()

    # ---- MCP wire ------------------------------------------------------

    def _send(self, message: dict) -> None:
        data = (json.dumps(message) + "\n").encode("utf-8")
        try:
            self._child.stdin.write(data)
            self._child.stdin.flush()
        except (OSError, ValueError) as exc:
            raise AlpacaError(f"could not write to the MCP child: {exc}") from exc

    def _notify(self, method: str) -> None:
        self._send({"jsonrpc": "2.0", "method": method})

    def _request(
        self, method: str, params: dict, timeout: int = CALL_TIMEOUT_SECONDS
    ) -> dict:
        """Send a request and wait for the matching response. Raises
        AlpacaError on timeout, child death, or an MCP error. A 429
        is surfaced as rate_limited, never retried."""
        request_id = self._next_id
        self._next_id += 1
        self._send(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        deadline = time.monotonic() + timeout
        inbox = self._inbox
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if self._child is not None and self._child.poll() is not None:
                    raise AlpacaError(
                        "the Alpaca MCP child died while waiting for a reply"
                    )
                raise AlpacaError(
                    f"Alpaca MCP call {method!r} timed out after {timeout}s"
                )
            try:
                message = inbox.get(timeout=remaining)
            except queue.Empty:
                if self._child is not None and self._child.poll() is not None:
                    raise AlpacaError(
                        "the Alpaca MCP child died while waiting for a reply"
                    )
                raise AlpacaError(
                    f"Alpaca MCP call {method!r} timed out after {timeout}s"
                )
            if message is None:
                raise AlpacaError(
                    "the Alpaca MCP child died while waiting for a reply"
                )
            if not isinstance(message, dict):
                continue
            if message.get("id") != request_id:
                continue
            if "error" in message and message["error"] is not None:
                err = message["error"]
                text = (
                    err.get("message", "")
                    if isinstance(err, dict)
                    else str(err)
                )
                if "429" in text or "rate limit" in text.lower():
                    raise AlpacaError(
                        f"Alpaca rate limit (429): {text} — not retried",
                        rate_limited=True,
                    )
                raise AlpacaError(f"Alpaca MCP error on {method!r}: {text}")
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    # ---- public API ----------------------------------------------------

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        """Call one allowlisted MCP tool by name. Returns
        ``{"ok": True, "tool": name, "result": ...}`` or
        ``{"ok": False, "tool": name, "error": ...}`` (plus
        ``"rate_limited": True`` on a 429). The allowlist and the
        refused list are enforced here, before the child is touched.
        One call in flight at a time; respawn-once-on-death."""
        name = (name or "").strip()
        if name in REFUSED_TOOLS:
            return {
                "ok": False,
                "tool": name,
                "error": (
                    f"alpaca.{name} is a trading/mutating tool — refused "
                    "in phase 1 (read-only paper). Trading tools do not "
                    "exist in this version; they need O.G.'s explicit "
                    "go-ahead for phase 2."
                ),
            }
        if name not in ALLOWED_TOOLS:
            return {
                "ok": False,
                "tool": name,
                "error": (
                    f"alpaca.{name} is not an allowlisted read tool — "
                    "the bridge only exposes the phase-1 read tools"
                ),
            }
        args = dict(arguments or {})
        with self._lock:
            try:
                self._ensure_child()
                result = self._call_once(name, args)
            except AlpacaError as exc:
                # Respawn once on death, then retry the call a single
                # time; a second failure is reported plainly.
                if self._child is not None and self._child.poll() is not None:
                    try:
                        self._kill_child()
                        self._spawn()
                        result = self._call_once(name, args)
                    except AlpacaError as exc2:
                        return {
                            "ok": False,
                            "tool": name,
                            "error": str(exc2),
                            "rate_limited": bool(
                                getattr(exc2, "rate_limited", False)
                            ),
                        }
                    return {"ok": True, "tool": name, "result": result}
                return {
                    "ok": False,
                    "tool": name,
                    "error": str(exc),
                    "rate_limited": bool(getattr(exc, "rate_limited", False)),
                }
            return {"ok": True, "tool": name, "result": result}

    def _call_once(self, name: str, arguments: dict) -> object:
        """One tools/call round trip against the live child. Returns
        the tool's result payload (parsed JSON when the content is
        JSON text, else the raw text)."""
        result = self._request(
            "tools/call",
            {"name": name, "arguments": arguments},
            timeout=CALL_TIMEOUT_SECONDS,
        )
        if result.get("isError"):
            text = _content_text(result.get("content"))
            if "429" in text or "rate limit" in text.lower():
                raise AlpacaError(
                    f"Alpaca rate limit (429): {text} — not retried",
                    rate_limited=True,
                )
            raise AlpacaError(f"Alpaca tool {name!r} failed: {text}")
        return _parse_content(result.get("content"))


def _content_text(content) -> str:
    """Concatenate the text blocks of a tools/call result."""
    parts = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
    return "\n".join(parts).strip()


def _parse_content(content) -> object:
    """Parse a tools/call result: JSON text becomes the parsed
    object, anything else comes back as {"text": ...}."""
    text = _content_text(content)
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        return {"text": text}
