"""ANTE engine tools (v2.6) — Arden reads the paper engine and proposes.

The ANTE Live bridge (Part 1, HTTP) does not exist yet, so these tools
read the data that exists TODAY on the laptop:

- The engine's ``paper.log`` (the tmux pipe-pane target under the
  Arden workspace: ``arden-ui-*/workspace/logs/paper.log``) — parsed
  for ``[ACCOUNT]`` lines, ``[ARDEN]`` decision lines (price / RSI /
  MACD / action / conf / position), and ``[EXECUTED]`` lines.
- The ``alpaca.*`` tools (when the paper key is configured) for live
  account equity/cash, positions, and open orders.

``ante.status`` / ``ante.indicators`` / ``ante.cycles`` are READ_ONLY.
``ante.propose`` is approval-gated: it validates the proposal against
the ANTE invariants FIRST (never sell at a loss, one position per
symbol, take-profits move only by O.G.'s word, position-size cap) and
only then shows the approval card with the exact diff. On approval it
WRITES THE PROPOSAL AS A FILE in her workspace
(``.arden/proposals/<slug>.json``) — it does NOT hot-patch
``main_pro.py`` and does NOT apply changes to the engine (no
config-reload path exists yet).

Explicitly NOT built: ``ante.order``, ``ante.cancel``,
``ante.transfer``, or any money-moving tool.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

# Engine invariants (ANTE Live design, Part 2). The take-profit floor
# is 1.5% gross: 0.50% worst-case fees + 1.00% net profit. A proposal
# that would sell below it is refused.
TP_FLOOR = 0.015
# Position-size cap: one tranche is 25% of cash in the engine, so a
# proposed size above 25% of paper equity is refused.
POSITION_SIZE_CAP_FRACTION = 0.25
# The engine cycles every ~12 s when running; no new log lines for
# this long means it is not running (or the pipe is down).
ENGINE_FRESH_SECONDS = 180
MAX_LOG_BYTES = 256 * 1024
MAX_CYCLES = 50

_PROPOSAL_KINDS = (
    "take_profit",
    "confidence_threshold",
    "rsi_band",
    "rule_parameter",
    "symbol_add",
)

_ACCOUNT_RE = re.compile(
    r"\[ACCOUNT\]\s+Cash:\s*\$(?P<cash>[\d,]+\.\d+)\s*\|\s*Equity:\s*\$(?P<equity>[\d,]+\.\d+)"
)
_ARDEN_RE = re.compile(
    r"\[ARDEN\]\s+(?P<symbol>\S+)\s+@\s+(?P<price>[\d.]+)\s+"
    r"\(RSI\s+(?P<rsi>[-\d.]+)\s+MACD\s+(?P<macd>[-\d.]+)\)\s+"
    r"\[Pos\s+(?P<position>[^\]]+)\]\s+->\s+(?P<action>\w+)\s+(?P<conf>[\d.]+)\s*\|\s*(?P<reason>.*)"
)
_EXECUTED_RE = re.compile(
    r"\[EXECUTED\]\s+LIMIT\s+(?P<side>BUY|SELL)\s+(?P<qty>[\d.]+)\s+(?P<symbol>\S+)\s+@\s*\$(?P<price>[\d.]+)"
)
_HEADER_SYMBOLS_RE = re.compile(r"NEXUS Engine v2 - \[(?P<symbols>[^\]]*)\]")


def _norm_symbol(symbol: str) -> str:
    """Alpaca returns "LTCUSD"; the engine writes "LTC/USD". Compare
    without the slash."""
    return (symbol or "").replace("/", "").upper()


def _parse_float(value, default=None):
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return default


class AnteTools:
    """The engine-facing tools. ``alpaca`` is the AlpacaMcpBridge
    (or None when the paper key is not configured); ``workspace`` is
    the WorkspaceTools instance used to write proposal files;
    ``log_path`` overrides the paper.log search (tests)."""

    def __init__(
        self,
        workspace_root,
        alpaca=None,
        log_path=None,
        workspace=None,
        clock=None,
    ):
        self.workspace_root = Path(workspace_root)
        self.alpaca = alpaca
        self._log_path = Path(log_path) if log_path else None
        self.workspace = workspace
        self._clock = clock or time.time

    # ---- paper.log ---------------------------------------------------

    def find_paper_log(self) -> Path | None:
        """The engine's paper.log. Env ``ARDEN_PAPER_LOG`` wins;
        otherwise the newest ``arden-ui-*/workspace/logs/paper.log``
        under the workspace root (robust across Arden versions)."""
        override = os.environ.get("ARDEN_PAPER_LOG", "")
        if override:
            path = Path(override).expanduser()
            return path if path.is_file() else None
        if self._log_path is not None:
            return self._log_path if self._log_path.is_file() else None
        candidates = sorted(
            self.workspace_root.glob("arden-ui-*/workspace/logs/paper.log"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        return candidates[0] if candidates else None

    def _read_log_lines(self) -> list[str]:
        """The tail of paper.log (last 256 KiB), as lines. Empty
        when the log is missing."""
        path = self.find_paper_log()
        if path is None:
            return []
        try:
            size = path.stat().st_size
            with open(path, "rb") as fh:
                if size > MAX_LOG_BYTES:
                    fh.seek(size - MAX_LOG_BYTES)
                raw = fh.read()
        except OSError:
            return []
        return raw.decode("utf-8", "replace").splitlines()

    @staticmethod
    def _parse_arden_line(line: str) -> dict | None:
        match = _ARDEN_RE.search(line)
        if not match:
            return None
        return {
            "symbol": match.group("symbol"),
            "price": _parse_float(match.group("price")),
            "rsi": _parse_float(match.group("rsi")),
            "macd": _parse_float(match.group("macd")),
            "position": _parse_float(match.group("position"), 0.0),
            "action": match.group("action"),
            "conf": _parse_float(match.group("conf"), 0.0),
            "reason": match.group("reason").strip(),
        }

    def _latest_arden(self, lines: list[str]) -> dict[str, dict]:
        """The latest [ARDEN] line per symbol."""
        latest: dict[str, dict] = {}
        for line in lines:
            parsed = self._parse_arden_line(line)
            if parsed is not None:
                latest[parsed["symbol"]] = parsed
        return latest

    def _engine_symbols(self, lines: list[str]) -> list[str]:
        """The symbol list from the engine header line, else the
        symbols seen in [ARDEN] lines."""
        for line in lines:
            match = _HEADER_SYMBOLS_RE.search(line)
            if match:
                found = re.findall(r"'([^']+)'", match.group("symbols"))
                if found:
                    return found
        return sorted(self._latest_arden(lines))

    def _latest_account(self, lines: list[str]) -> dict | None:
        for line in reversed(lines):
            match = _ACCOUNT_RE.search(line)
            if match:
                return {
                    "cash": _parse_float(match.group("cash")),
                    "equity": _parse_float(match.group("equity")),
                }
        return None

    def _log_state(self) -> dict:
        """Log freshness: path, age, and whether the engine looks
        running (new cycles inside ENGINE_FRESH_SECONDS)."""
        path = self.find_paper_log()
        if path is None:
            return {
                "path": None,
                "age_seconds": None,
                "engine": "no log",
                "note": (
                    "paper.log not found — the paper engine's pipe-pane "
                    "log is missing (engine stopped, or the pipe was "
                    "never run after the last restart)"
                ),
            }
        age = max(0.0, self._clock() - path.stat().st_mtime)
        return {
            "path": str(path),
            "age_seconds": round(age, 1),
            "engine": "running" if age < ENGINE_FRESH_SECONDS else "stale",
            "note": (
                "engine cycling (log updated %.0fs ago)" % age
                if age < ENGINE_FRESH_SECONDS
                else "no new cycles in %.0fs — the paper engine looks stopped" % age
            ),
        }

    # ---- Alpaca data (via the bridge, when configured) -----------------

    def _alpaca_positions(self) -> list[dict] | None:
        """Open positions from the paper account, or None when the
        Alpaca tools are not configured / the call fails."""
        if self.alpaca is None:
            return None
        try:
            out = self.alpaca.call_tool("get_all_positions", {})
        except Exception:
            # Unconfigured bridge (AlpacaNotConfigured), dead child,
            # timeout — status degrades, never crashes.
            return None
        if not out.get("ok"):
            return None
        result = out.get("result")
        if isinstance(result, list):
            return [p for p in result if isinstance(p, dict)]
        if isinstance(result, dict) and isinstance(result.get("positions"), list):
            return [p for p in result["positions"] if isinstance(p, dict)]
        return []

    def _alpaca_account(self) -> dict | None:
        if self.alpaca is None:
            return None
        try:
            out = self.alpaca.call_tool("get_account_info", {})
        except Exception:
            return None
        if not out.get("ok"):
            return None
        result = out.get("result")
        return result if isinstance(result, dict) else None

    def _alpaca_open_orders(self) -> list[dict] | None:
        if self.alpaca is None:
            return None
        try:
            out = self.alpaca.call_tool("get_orders", {"status": "open"})
        except Exception:
            return None
        if not out.get("ok"):
            return None
        result = out.get("result")
        if isinstance(result, list):
            return [o for o in result if isinstance(o, dict)]
        return []

    # ---- the three read tools ------------------------------------------

    def status(self) -> dict:
        """Account equity/cash, positions, open orders, engine state,
        last cycle time. Sources: paper.log + the Alpaca paper tools
        (when configured)."""
        lines = self._read_log_lines()
        log_state = self._log_state()
        account = self._latest_account(lines)
        latest = self._latest_arden(lines)
        data: dict = {
            "engine": log_state["engine"],
            "log_path": log_state["path"],
            "log_age_seconds": log_state["age_seconds"],
            "log_note": log_state["note"],
            "symbols": self._engine_symbols(lines),
            "cash": account["cash"] if account else None,
            "equity": account["equity"] if account else None,
            "positions": {
                symbol: parsed["position"] for symbol, parsed in latest.items()
            },
            "last_cycle": {
                symbol: {
                    "price": parsed["price"],
                    "action": parsed["action"],
                    "conf": parsed["conf"],
                    "reason": parsed["reason"],
                }
                for symbol, parsed in latest.items()
            },
            "alpaca": "not configured",
        }
        alpaca_account = self._alpaca_account()
        if self.alpaca is not None and self.alpaca.configured():
            data["alpaca"] = "connected" if alpaca_account is not None else "configured (account read failed)"
        if alpaca_account is not None:
            data["alpaca"] = "connected"
            equity = _parse_float(alpaca_account.get("equity"))
            cash = _parse_float(alpaca_account.get("cash"))
            if equity is not None:
                data["equity"] = equity
            if cash is not None:
                data["cash"] = cash
        positions = self._alpaca_positions()
        if positions is not None:
            data["alpaca_positions"] = [
                {
                    "symbol": p.get("symbol"),
                    "qty": _parse_float(p.get("qty")),
                    "avg_entry_price": _parse_float(p.get("avg_entry_price")),
                    "current_price": _parse_float(p.get("current_price")),
                    "unrealized_plpc": _parse_float(p.get("unrealized_plpc")),
                }
                for p in positions
            ]
        orders = self._alpaca_open_orders()
        if orders is not None:
            data["open_orders"] = [
                {
                    "symbol": o.get("symbol"),
                    "side": o.get("side"),
                    "qty": _parse_float(o.get("qty")),
                    "limit_price": _parse_float(o.get("limit_price")),
                    "status": o.get("status"),
                    "time_in_force": o.get("time_in_force"),
                }
                for o in orders
            ]
        return data

    def indicators(self, symbol: str | None = None) -> dict:
        """Per symbol — price, RSI, MACD, conf, action/reason,
        position — from the latest [ARDEN] lines in paper.log."""
        lines = self._read_log_lines()
        if not lines:
            return {
                "ok": False,
                "error": "paper.log not found — no engine output to read",
            }
        latest = self._latest_arden(lines)
        if symbol:
            wanted = _norm_symbol(symbol)
            for sym, parsed in latest.items():
                if _norm_symbol(sym) == wanted:
                    return {"ok": True, "indicators": [parsed]}
            return {
                "ok": False,
                "error": f"no recent [ARDEN] line for {symbol}",
            }
        return {"ok": True, "indicators": [latest[s] for s in sorted(latest)]}

    def cycles(self, limit: int = 10) -> dict:
        """Recent decision cycles (last N) — what the rule said, what
        the supervisor said, what happened. Newest first."""
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 10
        limit = max(1, min(MAX_CYCLES, limit))
        lines = self._read_log_lines()
        if not lines:
            return {
                "ok": False,
                "error": "paper.log not found — no engine output to read",
            }
        parsed = [
            self._parse_arden_line(line)
            for line in lines
            if "[ARDEN]" in line
        ]
        parsed = [p for p in parsed if p is not None]
        return {
            "ok": True,
            "cycles": list(reversed(parsed[-limit:])),
            "count": len(parsed),
        }

    # ---- propose: validate first, write the file on approval -----------

    def validate_proposal(self, arguments: dict) -> tuple[bool, str, str]:
        """Validate a proposal against the ANTE invariants BEFORE any
        approval card is shown. Returns (ok, reason, preview): ``ok``
        False refuses the proposal with a plain reason (no card);
        ``ok`` True carries the exact-diff preview for the card.
        Live state (positions, equity) comes from the Alpaca paper
        tools when configured; kinds that need it refuse clearly when
        it is missing."""
        args = dict(arguments or {})
        kind = str(args.get("kind") or "").strip().lower()
        symbol = str(args.get("symbol") or "").strip().upper()
        field = str(args.get("field") or "").strip()
        value = args.get("value")
        size_usd = args.get("size_usd")
        rationale = str(args.get("rationale") or "").strip()

        if kind not in _PROPOSAL_KINDS:
            return False, (
                f"unknown proposal kind {kind!r} — kind must be one of "
                + ", ".join(_PROPOSAL_KINDS)
            ), ""
        if kind != "symbol_add" and not symbol:
            return False, "ante.propose needs a 'symbol' (e.g. LTC/USD)", ""
        if kind == "symbol_add" and not symbol:
            return False, "a symbol_add proposal needs the new 'symbol'", ""

        lines = self._read_log_lines()
        engine_symbols = self._engine_symbols(lines)
        positions = self._alpaca_positions()
        account = self._alpaca_account()

        def position_for(sym: str) -> dict | None:
            if positions is None:
                return None
            wanted = _norm_symbol(sym)
            for p in positions:
                if _norm_symbol(str(p.get("symbol") or "")) == wanted:
                    return p
            return None

        notes: list[str] = []
        if kind == "take_profit":
            price = _parse_float(value)
            if price is None or price <= 0:
                return False, (
                    "a take_profit proposal needs 'value' as the new "
                    "take-profit price (a positive number)"
                ), ""
            if positions is None:
                return False, (
                    "cannot validate a take-profit proposal — the Alpaca "
                    "paper tools are not configured, so there is no "
                    "position to check it against (store the paper key "
                    "first)"
                ), ""
            pos = position_for(symbol)
            if pos is None:
                return False, (
                    f"no open position for {symbol} — nothing to take "
                    "profit on"
                ), ""
            entry = _parse_float(pos.get("avg_entry_price"))
            if entry is None or entry <= 0:
                return False, (
                    f"cannot read the average entry price for {symbol} — "
                    "refusing rather than guessing"
                ), ""
            floor = entry * (1 + TP_FLOOR)
            if price <= entry:
                return False, (
                    f"refused: take-profit ${price:.2f} is at or below the "
                    f"entry ${entry:.2f} — ANTE never sells at a loss"
                ), ""
            if price < floor:
                return False, (
                    f"refused: take-profit ${price:.2f} is below the 1.5% "
                    f"gross floor ${floor:.2f} (entry ${entry:.2f}) — "
                    "never sell at a loss or below fees"
                ), ""
            notes.append(
                f"entry ${entry:.2f} → proposed TP ${price:.2f} "
                f"(+{(price / entry - 1) * 100:.1f}%, floor +1.5%)"
            )
        elif kind == "confidence_threshold":
            conf = _parse_float(value)
            if conf is None or not 0 < conf <= 1:
                return False, (
                    "a confidence_threshold proposal needs 'value' as a "
                    "number between 0 and 1 (exclusive of 0)"
                ), ""
            notes.append(f"BUY confidence threshold → {conf}")
        elif kind == "rsi_band":
            rsi = _parse_float(value)
            if rsi is None or not 0 < rsi <= 100:
                return False, (
                    "an rsi_band proposal needs 'value' as an RSI number "
                    "between 0 and 100"
                ), ""
            notes.append(f"RSI band → {rsi}")
        elif kind == "rule_parameter":
            if not field:
                return False, (
                    "a rule_parameter proposal needs 'field' (the "
                    "parameter name) and 'value'"
                ), ""
            if _parse_float(value) is None and not isinstance(value, str):
                return False, "a rule_parameter proposal needs a 'value'", ""
            notes.append(f"rule parameter {field} → {value}")
        elif kind == "symbol_add":
            if "/" not in symbol or len(symbol) < 5:
                return False, (
                    f"{symbol!r} does not look like an Alpaca crypto pair "
                    "(e.g. DOGE/USD)"
                ), ""
            if _norm_symbol(symbol) in (
                _norm_symbol(s) for s in engine_symbols
            ):
                return False, (
                    f"{symbol} is already scanned by the engine"
                ), ""
            if positions is not None and position_for(symbol) is not None:
                return False, (
                    f"a position for {symbol} already exists — one "
                    "position per symbol"
                ), ""
            notes.append(f"new symbol to scan: {symbol}")

        # Position-size cap (any proposal carrying a size).
        if size_usd is not None:
            size = _parse_float(size_usd)
            if size is None or size <= 0:
                return False, "'size_usd' must be a positive number", ""
            if account is None:
                return False, (
                    "cannot validate the proposed size — the Alpaca paper "
                    "tools are not configured, so there is no equity to "
                    "cap it against"
                ), ""
            equity = _parse_float(account.get("equity"))
            if equity is None or equity <= 0:
                return False, (
                    "cannot read paper equity — refusing the size rather "
                    "than guessing"
                ), ""
            cap = equity * POSITION_SIZE_CAP_FRACTION
            if size > cap:
                return False, (
                    f"refused: proposed size ${size:.2f} exceeds the "
                    f"position-size cap ${cap:.2f} (25% of paper equity "
                    f"${equity:.2f})"
                ), ""
            notes.append(f"size ${size:.2f} (cap ${cap:.2f})")

        preview_lines = [
            "ANTE proposal — paper lab (nothing is applied to the engine):",
            f"  kind: {kind}",
            f"  symbol: {symbol or '(all)'}",
        ]
        if field:
            preview_lines.append(f"  field: {field}")
        preview_lines.append(f"  value: {value}")
        if size_usd is not None:
            preview_lines.append(f"  size_usd: {size_usd}")
        if rationale:
            preview_lines.append(f"  rationale: {rationale}")
        for note in notes:
            preview_lines.append(f"  check: {note}")
        preview_lines.append(
            "On approval this is written to .arden/proposals/ for O.G. to "
            "apply. It does NOT change main_pro.py or the running engine."
        )
        return True, "proposal passes the ANTE invariants", "\n".join(preview_lines)

    def write_proposal(self, arguments: dict) -> dict:
        """Write the (already validated, already approved) proposal as
        a file in her workspace. The handler calls this only after
        the approval card was approved; validation runs again here
        because state may have moved since the card was shown."""
        ok, reason, _preview = self.validate_proposal(arguments)
        if not ok:
            return {"ok": False, "error": f"proposal no longer valid: {reason}"}
        if self.workspace is None:
            return {
                "ok": False,
                "error": "no workspace configured — cannot write the proposal file",
            }
        args = dict(arguments or {})
        kind = str(args.get("kind") or "").strip().lower()
        symbol = str(args.get("symbol") or "").strip().upper()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        slug_symbol = symbol.replace("/", "").lower() or "all"
        slug = f"{kind}-{slug_symbol}-{stamp}"
        record = {
            "kind": kind,
            "symbol": symbol,
            "field": str(args.get("field") or ""),
            "value": args.get("value"),
            "size_usd": args.get("size_usd"),
            "rationale": str(args.get("rationale") or ""),
            "status": "approved",
            "validated": reason,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source": "ante.propose",
            "applied": False,
        }
        path = f".arden/proposals/{slug}.json"
        self.workspace.write_text(
            path, json.dumps(record, indent=2) + "\n"
        )
        return {
            "ok": True,
            "path": path,
            "proposal": record,
            "note": (
                "proposal written for O.G. to apply — the engine was not "
                "changed"
            ),
        }
