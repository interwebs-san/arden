"""TradingView indicator-search MCP bridge (v2.7) — Arden talks to the
community TradingView indicator-search MCP server
(daviddme/tradingview-indicator-search-mcp-server).

The bridge spawns ``node <path>/src/server.js`` as a child process and
speaks MCP over stdio (JSON-RPC 2.0, newline-delimited): ``initialize``,
``tools/list``, ``tools/call``. It presents the server's seven tools
as ordinary registry tools under a ``tvsearch.`` prefix.

What this is for: STRATEGY RESEARCH for the lab. Arden (the
strategist) searches TradingView's public Pine Script library by
topic, browses editors' picks, lists an author's scripts, fetches the
full Pine Script source of an open-source script, harvests scripts
into a local SQLite corpus, and searches that corpus offline —
including inside the Pine code itself. It gives NO live prices and
NO live signals. The live market-data MCPs are a separate future
piece and are NOT in this version.

Safety notes:

- READ-ONLY, no approval. The tools search and read public Pine
  Script only. There is no account, no API key, no cookie, no login
  — every endpoint the server uses is public.
- The allowlist is enforced BY TOOL NAME in this module. Anything
  not allowlisted is never exposed, even if the server offers it.
- Rate limiting: the CHILD enforces its own throttle (sequential
  requests, randomised 1.5–4.5 s delays, human break pattern,
  circuit breaker after 3 consecutive blocks, 2000-request daily
  budget — see the server's README). The bridge adds its own
  minimum 1 s gap between calls as defence in depth, serializes
  all calls, and surfaces a rate-limit / circuit-breaker error
  plainly instead of retrying silently. Never parallelise calls.
- The server is a git repo, not a package: the bridge reads its
  path from ``ARDEN_TV_INDICATOR_SEARCH_PATH`` (default
  ``~/tradingview-indicator-search-mcp-server/src/server.js``). If
  the file is not there, the bridge returns a CLEAN error telling
  the user to clone + npm install — never a traceback, never a
  hang. No ``node`` binary is the same kind of clean error.
- The child is spawned LAZILY — on the first ``tvsearch.*`` call,
  not at server startup — and is killed on server shutdown
  (atexit). If the child dies, the bridge respawns it once, then
  reports the failure plainly instead of retrying forever.

Stdlib only (json, subprocess, threading, shutil, time). No new
dependency. The spawn function is injectable so tests can drive the
bridge against a mock MCP server with no real TradingView
connection and no node.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path

CALL_TIMEOUT_SECONDS = 60
HARVEST_TIMEOUT_SECONDS = 300
MIN_CALL_GAP_SECONDS = 1.0
PROTOCOL_VERSION = "2024-11-05"
CLIENT_NAME = "arden"
CLIENT_VERSION = "2.7.0"

# The seven tools the indicator-search server offers (README.md,
# "Tools"). Registry names mirror them with a ``tvsearch.`` prefix
# (NOT ``tv.`` — that prefix is reserved for a future live
# market-data bridge).
ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        "search_scripts",
        "list_editors_picks",
        "list_author_scripts",
        "get_script_source",
        "harvest_scripts",
        "query_corpus",
        "fetch_status",
    }
)


class TvSearchNotInstalled(Exception):
    """The indicator-search MCP server is not installed (no
    src/server.js at the configured path, or no node binary)."""


class TvSearchError(Exception):
    """The child or TradingView failed the call (transport, timeout,
    rate limit, or an MCP error). ``rate_limited`` is True when the
    server reports a rate limit / tripped circuit breaker."""

    def __init__(self, message: str = "", *, rate_limited: bool = False):
        super().__init__(message)
        self.rate_limited = rate_limited


def default_server_path() -> Path:
    """The MCP server's src/server.js. Env override wins; otherwise
    the install location from the v2.7 install steps."""
    override = os.environ.get("ARDEN_TV_INDICATOR_SEARCH_PATH", "")
    if override:
        return Path(override).expanduser()
    return (
        Path.home()
        / "tradingview-indicator-search-mcp-server"
        / "src"
        / "server.js"
    )


def _default_spawn(env: dict, server_path: Path):
    """Spawn the real MCP server child (node + server.js)."""
    node = shutil.which("node")
    if not node:
        raise TvSearchNotInstalled(
            "no `node` binary found — install Node.js 22.5+ "
            "(`node --version` to check)"
        )
    if not server_path.is_file():
        raise TvSearchNotInstalled(
            "TradingView indicator-search MCP server is not installed — "
            f"no src/server.js at {server_path}. Clone it and run "
            "`npm install`: git clone "
            "https://github.com/daviddme/"
            "tradingview-indicator-search-mcp-server.git "
            "~/tradingview-indicator-search-mcp-server "
            "&& cd ~/tradingview-indicator-search-mcp-server "
            "&& npm install"
        )
    return subprocess.Popen(
        [node, str(server_path)],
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


class TvSearchBridge:
    """The MCP bridge. One instance per server; lazy child spawn."""

    def __init__(
        self,
        server_path: str | Path | None = None,
        env: dict | None = None,
        spawn_fn=None,
    ):
        self._server_path = (
            Path(server_path).expanduser()
            if server_path
            else default_server_path()
        )
        self._env = env
        self._spawn_fn = spawn_fn or _default_spawn
        self._lock = threading.Lock()
        self._child = None
        self._reader: _ChildReader | None = None
        self._inbox: queue.Queue | None = None
        self._next_id = 1
        self._available: set[str] | None = None
        self._last_call_at: float | None = None
        atexit.register(self.close)

    # ---- configuration ----------------------------------------------

    def installed(self) -> bool:
        """True when src/server.js exists at the configured path."""
        return self._server_path.is_file()

    def status(self) -> dict:
        """What /health and the briefing need: installed, server
        path, child state, and how many allowlisted tools the child
        actually offers (None until the first call). No key values —
        there are none; the server needs no account or key."""
        child = "stopped"
        if self._child is not None:
            child = "running" if self._child.poll() is None else "dead"
        return {
            "installed": self.installed(),
            "server_path": str(self._server_path),
            "child": child,
            "tools_available": (
                len(self._available) if self._available is not None else None
            ),
        }

    # ---- child lifecycle ---------------------------------------------

    def _spawn(self) -> None:
        """Spawn a fresh child and run the MCP handshake (initialize
        + notifications/initialized + tools/list). Raises
        TvSearchNotInstalled when the server is not installed, or
        TvSearchError when the child cannot be started or does not
        answer."""
        env = dict(os.environ if self._env is None else self._env)
        try:
            if self._spawn_fn is _default_spawn:
                child = self._spawn_fn(env, self._server_path)
            else:
                child = self._spawn_fn(env)
        except TvSearchNotInstalled:
            raise
        except Exception as exc:
            raise TvSearchError(
                f"could not start the TradingView indicator-search "
                f"MCP server: {exc}"
            ) from exc
        self._child = child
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
        except TvSearchError:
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
            raise TvSearchError(f"could not write to the MCP child: {exc}") from exc

    def _notify(self, method: str) -> None:
        self._send({"jsonrpc": "2.0", "method": method})

    def _request(
        self, method: str, params: dict, timeout: int = CALL_TIMEOUT_SECONDS
    ) -> dict:
        """Send a request and wait for the matching response. Raises
        TvSearchError on timeout, child death, or an MCP error. A
        rate limit / tripped circuit breaker is surfaced as
        rate_limited, never retried."""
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
                    raise TvSearchError(
                        "the TradingView MCP child died while waiting for a reply"
                    )
                raise TvSearchError(
                    f"TradingView MCP call {method!r} timed out after {timeout}s"
                )
            try:
                message = inbox.get(timeout=remaining)
            except queue.Empty:
                if self._child is not None and self._child.poll() is not None:
                    raise TvSearchError(
                        "the TradingView MCP child died while waiting for a reply"
                    )
                raise TvSearchError(
                    f"TradingView MCP call {method!r} timed out after {timeout}s"
                )
            if message is None:
                raise TvSearchError(
                    "the TradingView MCP child died while waiting for a reply"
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
                if _is_rate_limit_text(text):
                    raise TvSearchError(
                        f"TradingView rate limit: {text} — not retried",
                        rate_limited=True,
                    )
                raise TvSearchError(
                    f"TradingView MCP error on {method!r}: {text}"
                )
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    # ---- public API ----------------------------------------------------

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        """Call one allowlisted MCP tool by name. Returns
        ``{"ok": True, "tool": name, "result": ...}`` or
        ``{"ok": False, "tool": name, "error": ...}`` (plus
        ``"rate_limited": True`` on a rate limit / tripped breaker).
        The allowlist is enforced here, before the child is touched.
        One call in flight at a time (serialized + a minimum 1 s gap
        between calls, on top of the child's own throttle);
        respawn-once-on-death."""
        name = (name or "").strip()
        if name not in ALLOWED_TOOLS:
            return {
                "ok": False,
                "tool": name,
                "error": (
                    f"tvsearch.{name} is not an allowlisted TradingView "
                    "indicator-search tool — the bridge only exposes "
                    "the seven search/library tools"
                ),
            }
        args = dict(arguments or {})
        with self._lock:
            self._enforce_gap()
            try:
                self._ensure_child()
                result = self._call_once(name, args)
            except TvSearchNotInstalled as exc:
                return {"ok": False, "tool": name, "error": str(exc)}
            except TvSearchError as exc:
                # Respawn once on death, then retry the call a single
                # time; a second failure is reported plainly.
                if self._child is not None and self._child.poll() is not None:
                    try:
                        self._kill_child()
                        self._spawn()
                        result = self._call_once(name, args)
                    except (TvSearchError, TvSearchNotInstalled) as exc2:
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

    def _enforce_gap(self) -> None:
        """Minimum gap between calls (defence in depth — the child
        enforces its own 1.5–4.5 s jittered throttle on top)."""
        now = time.monotonic()
        if self._last_call_at is not None:
            wait = MIN_CALL_GAP_SECONDS - (now - self._last_call_at)
            if wait > 0:
                time.sleep(wait)
        self._last_call_at = time.monotonic()

    def _call_once(self, name: str, arguments: dict) -> object:
        """One tools/call round trip against the live child. Returns
        the tool's result payload (parsed JSON when the content is
        JSON text, else the raw text). Harvests get a longer timeout
        (300 s) than the other tools (60 s)."""
        timeout = (
            HARVEST_TIMEOUT_SECONDS
            if name == "harvest_scripts"
            else CALL_TIMEOUT_SECONDS
        )
        result = self._request(
            "tools/call",
            {"name": name, "arguments": arguments},
            timeout=timeout,
        )
        if result.get("isError"):
            text = _content_text(result.get("content"))
            if _is_rate_limit_text(text):
                raise TvSearchError(
                    f"TradingView rate limit: {text} — not retried",
                    rate_limited=True,
                )
            raise TvSearchError(f"TradingView tool {name!r} failed: {text}")
        return _parse_content(result.get("content"))


def _is_rate_limit_text(text: str) -> bool:
    """True when the text reports a rate limit, a 429/403 block, or
    a tripped circuit breaker."""
    lowered = (text or "").lower()
    return (
        "429" in lowered
        or "rate limit" in lowered
        or "circuit breaker" in lowered
        or "too many requests" in lowered
    )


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
