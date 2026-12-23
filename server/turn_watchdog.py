# © 2026 Zachary Scott Nelson (O.G. Interwebs) / ANTE — MIT License.
"""Arden v2.10 turn watchdog — replaces/augments server/turn_guard.py.

Live findings 2026-12-22 that this fixes:
* A heartbeat turn hung 25m+, held the single shared turn lock, and
  locked ALL user chat ("a turn is already running").
* "Clear stuck turn" returned HTTP 200 four times and never cleared.
* The avatar badge said IDLE while a turn was running.

Design (threaded server — the asyncio.wait_for equivalent is a
threading.Timer that sets the turn's cancel Event, plus a force
release after a grace period; a thread blocked in a socket read
cannot be killed, so the SLOT is freed and the orphan's late
release is generation-checked, exactly like v2.8.1 TurnGuard):

* Separate slots: "chat" and "heartbeat" never share one lock.
* Heartbeat yields: a user chat preempts a running heartbeat —
  its cancel Event is set, we wait a short grace, then force-clear
  the heartbeat slot and start the chat. Heartbeat can never lock
  the user out again.
* Deadlines actually fire: heartbeat 180s, chat 600s (env-tunable
  in config snippet). On deadline: cancel.set(), log loudly, and
  after `grace_seconds` force-release the slot so the next turn
  can start even if the model call never returns.
* force_clear() ALWAYS releases and returns full detail — never a
  silent 200 no-op. The endpoint returns this dict verbatim.
* status() reports badge_state: THINKING (chat) / HEARTBEAT /
  IDLE, so the UI badge cannot lie.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

DEFAULT_DEADLINES = {"heartbeat": 180, "chat": 600}
DEFAULT_GRACE_SECONDS = 10
PREEMPT_GRACE_SECONDS = 5


@dataclass
class _Slot:
    kind: str
    turn_id: str | None = None
    started_at: float | None = None
    generation: int = 0
    cancel: threading.Event | None = None
    timer: threading.Timer | None = None
    deadline: float | None = None


@dataclass(frozen=True)
class TurnHandle:
    kind: str
    turn_id: str
    generation: int
    cancel: threading.Event = field(default_factory=threading.Event)


class TurnWatchdog:
    """Two-slot turn guard: chat preempts heartbeat; deadlines fire."""

    def __init__(self, deadlines: dict | None = None,
                 grace_seconds: float = DEFAULT_GRACE_SECONDS,
                 preempt_grace: float = PREEMPT_GRACE_SECONDS):
        self.deadlines = {**DEFAULT_DEADLINES, **(deadlines or {})}
        self.grace_seconds = float(grace_seconds)
        self.preempt_grace = float(preempt_grace)
        self._meta = threading.Lock()
        self._slots = {k: _Slot(k) for k in ("chat", "heartbeat")}
        self._last_cleared: dict | None = None
        self._last_timeout: dict | None = None

    # ---- internal -------------------------------------------------
    def _held(self, slot: _Slot) -> float | None:
        return None if slot.started_at is None else time.monotonic() - slot.started_at

    def _free_locked(self, slot: _Slot, reason: str) -> dict:
        """Free a slot under meta-lock; return clear detail."""
        detail = {
            "kind": slot.kind,
            "turn_id": slot.turn_id,
            "held_seconds": None if self._held(slot) is None
                            else round(self._held(slot), 1),
            "generation": slot.generation,
            "reason": reason,
            "cleared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        if slot.timer is not None:
            slot.timer.cancel()
        if slot.cancel is not None:
            slot.cancel.set()
        slot.turn_id = None
        slot.started_at = None
        slot.cancel = None
        slot.timer = None
        slot.deadline = None
        slot.generation += 1
        self._last_cleared = detail
        logger.warning("turn slot freed: %s", detail)
        return detail

    def _on_deadline(self, kind: str, generation: int) -> None:
        with self._meta:
            slot = self._slots[kind]
            if slot.turn_id is None or slot.generation != generation:
                return  # already finished/cleared
            held = self._held(slot)
            logger.error(
                "WATCHDOG: %s turn %s exceeded deadline %.0fs (held %.1fs); "
                "cancelling, force-free in %.0fs",
                kind, slot.turn_id, slot.deadline or 0, held or 0,
                self.grace_seconds)
            if slot.cancel is not None:
                slot.cancel.set()
            self._last_timeout = {
                "kind": kind, "turn_id": slot.turn_id,
                "held_seconds": None if held is None else round(held, 1),
                "deadline_seconds": slot.deadline,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            timer = threading.Timer(self.grace_seconds,
                                    self._force_after_grace,
                                    args=(kind, generation))
            timer.daemon = True
            slot.timer = timer
            timer.start()

    def _force_after_grace(self, kind: str, generation: int) -> None:
        with self._meta:
            slot = self._slots[kind]
            if slot.turn_id is None or slot.generation != generation:
                return
            self._free_locked(slot, "watchdog deadline + grace exceeded")

    # ---- acquire / release ----------------------------------------
    def acquire(self, turn_id: str, kind: str = "chat",
                deadline: float | None = None) -> TurnHandle | None:
        """Take a slot. Chat preempts heartbeat. Returns None only
        when a same-kind turn is already running (chat vs chat)."""
        if kind not in self._slots:
            raise ValueError(f"unknown turn kind: {kind}")
        if kind == "heartbeat":
            with self._meta:
                if self._slots["chat"].turn_id is not None:
                    return None  # user is talking; heartbeat skips
        if kind == "chat":
            self._preempt_heartbeat()
        with self._meta:
            slot = self._slots[kind]
            if slot.turn_id is not None:
                return None
            cancel = threading.Event()
            slot.turn_id = turn_id
            slot.started_at = time.monotonic()
            slot.cancel = cancel
            slot.deadline = float(deadline or self.deadlines[kind])
            handle = TurnHandle(kind, turn_id, slot.generation, cancel)
            timer = threading.Timer(slot.deadline, self._on_deadline,
                                    args=(kind, slot.generation))
            timer.daemon = True
            slot.timer = timer
            timer.start()
            return handle

    def _preempt_heartbeat(self) -> None:
        with self._meta:
            hb = self._slots["heartbeat"]
            if hb.turn_id is None:
                return
            logger.warning("chat preempting heartbeat turn %s", hb.turn_id)
            if hb.cancel is not None:
                hb.cancel.set()
            gen = hb.generation
        # Give the heartbeat a moment to notice cancel and exit
        # cleanly; then force-free regardless. User never waits
        # longer than preempt_grace for a heartbeat.
        deadline = time.monotonic() + self.preempt_grace
        while time.monotonic() < deadline:
            with self._meta:
                if self._slots["heartbeat"].turn_id is None:
                    return
            time.sleep(0.05)
        with self._meta:
            hb = self._slots["heartbeat"]
            if hb.turn_id is not None and hb.generation == gen:
                self._free_locked(hb, "preempted by user chat")

    def release(self, handle: TurnHandle | None) -> bool:
        if handle is None:
            return False
        with self._meta:
            slot = self._slots[handle.kind]
            if slot.generation != handle.generation or slot.turn_id != handle.turn_id:
                return True  # stale finally after clear: harmless no-op
            if slot.timer is not None:
                slot.timer.cancel()
            slot.turn_id = None
            slot.started_at = None
            slot.cancel = None
            slot.timer = None
            slot.deadline = None
            return True

    # ---- status / clearing ----------------------------------------
    def status(self) -> dict:
        with self._meta:
            slots = {}
            for kind, slot in self._slots.items():
                held = self._held(slot)
                slots[kind] = {
                    "running": slot.turn_id is not None,
                    "turn_id": slot.turn_id,
                    "held_seconds": None if held is None else round(held, 1),
                    "deadline_seconds": slot.deadline,
                    "stuck": bool(slot.turn_id is not None and held is not None
                                  and slot.deadline is not None
                                  and held > slot.deadline),
                    "generation": slot.generation,
                }
            badge = ("THINKING" if slots["chat"]["running"]
                     else "HEARTBEAT" if slots["heartbeat"]["running"]
                     else "IDLE")
            return {
                "running": any(s["running"] for s in slots.values()),
                "badge_state": badge,
                "slots": slots,
                # Back-compat fields for the v2.9 UI poll:
                "kind": ("chat" if slots["chat"]["running"]
                         else "heartbeat" if slots["heartbeat"]["running"]
                         else None),
                "stuck": any(s["stuck"] for s in slots.values()),
                "last_cleared": self._last_cleared,
                "last_timeout": self._last_timeout,
            }

    def force_clear(self, kind: str | None = None,
                    reason: str = "owner force-clear") -> dict:
        """ALWAYS free the slot(s) and say exactly what happened.
        This is the endpoint the button calls — no silent no-op."""
        cleared = []
        with self._meta:
            kinds = [kind] if kind else ["chat", "heartbeat"]
            for k in kinds:
                slot = self._slots[k]
                if slot.turn_id is not None:
                    cleared.append(self._free_locked(slot, reason))
        result = {"ok": True, "cleared": cleared,
                  "cleared_count": len(cleared)}
        if not cleared:
            result["note"] = "no turn was running; nothing to clear"
        logger.warning("force_clear: %s", result)
        return result

    def clear_stuck(self) -> dict:
        """Compat: clear only slots past deadline; detail either way."""
        cleared, refused = [], []
        with self._meta:
            for slot in self._slots.values():
                if slot.turn_id is None:
                    continue
                held = self._held(slot) or 0
                if slot.deadline is not None and held > slot.deadline:
                    cleared.append(self._free_locked(slot, "clear_stuck"))
                else:
                    refused.append({
                        "kind": slot.kind, "turn_id": slot.turn_id,
                        "held_seconds": round(held, 1),
                        "deadline_seconds": slot.deadline,
                        "reason": "not past deadline; use force-clear to override",
                    })
        return {"ok": bool(cleared), "cleared": cleared, "refused": refused}
