"""One-turn-at-a-time guard with stuck-turn detection (v2.8.1).

Replaces the bare ``threading.Lock()`` that used to guard ``/api/chat``.

The problem it fixes: ``/api/chat`` acquired a plain lock
non-blocking, and the SSE generator released it in a ``finally``.
When a turn hangs — the model call never returns, the stream never
ends — the lock stays held forever: every new chat gets HTTP 409
"a turn is already running", the heartbeat skips forever, and there
was no way to clear it short of restarting the server.

Concurrency reasoning — read this before touching it:

* The guard holds ONE lock object per "generation". Every
  ``acquire()`` captures the exact lock object it took, inside a
  handle, and ``release()`` releases exactly that object. A lock
  object is never shared across generations.
* ``clear_stuck()`` runs under the meta-lock: it checks staleness
  and swaps in a FRESH lock object in one atomic step. The old
  lock object is orphaned — nobody can ever acquire it again. If
  the hung thread's ``finally`` later runs ``release()`` on its
  handle, it releases the OLD object, which is harmless: it can
  never touch the new generation's lock.
* The reverse race is closed the same way: ``acquire()`` holds the
  meta-lock while doing its non-blocking acquire, so a clear
  cannot slip in between "lock taken" and "turn recorded". If a
  clear happens first, the acquirer takes the NEW lock and records
  against the new generation.
* ``threading.Lock.release()`` may be called from any thread in
  CPython (locks are not owned); it raises ``RuntimeError`` only
  when the lock is already unlocked, which ``release()`` swallows.
  The generation check exists so a stale ``finally`` never clears
  the recorded state of a newer turn — it does NOT exist to stop a
  cross-thread release, which is legal.
* The guard never kills a thread. Clearing only frees the lock
  for the NEXT turn; the hung model call keeps running (daemon)
  until its own timeout kills it, and its late events go nowhere
  because the client stream is gone. That is deliberate: killing
  threads is not possible in Python, and faking it would lie.

The threshold is a parameter, not a magic number: ``TurnGuard``
trusts the value it is given, and ``RuntimeConfig`` clamps it to
60..86400 s. The default (1200 s = 20 minutes) is the provider's
900 s model timeout plus 300 s of margin — a turn held longer
than that is not a slow turn, it is a stuck one.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# Default: provider timeout (900 s, server/provider.py) + margin.
# Env override: ARDEN_STUCK_TURN_SECONDS (clamped in config).
DEFAULT_STUCK_AFTER_SECONDS = 1200


@dataclass(frozen=True)
class _TurnHandle:
    """Proof that the holder owns one acquire of one generation.

    The ``lock`` is the exact object the holder took; releasing it
    can never touch a newer generation's lock, even if a clear
    swapped generations in the meantime.
    """

    lock: threading.Lock
    generation: int
    turn_id: str
    kind: str


class TurnGuard:
    """One chat turn at a time, with a hand-operated stuck escape."""

    def __init__(self, stuck_after_seconds: int = DEFAULT_STUCK_AFTER_SECONDS):
        self.stuck_after_seconds = int(stuck_after_seconds)
        self._meta = threading.Lock()
        self._lock = threading.Lock()
        self._generation = 0
        self._turn_id: str | None = None
        self._kind: str | None = None
        self._started_at: float | None = None  # time.monotonic()
        self._last_cleared: dict | None = None

    # ---- acquire / release -------------------------------------------

    def acquire(self, turn_id: str, kind: str = "chat") -> _TurnHandle | None:
        """Take the turn lock non-blocking. Returns a handle, or
        None when a turn (chat or heartbeat cycle) already holds
        it. ``kind`` is recorded for status only — "chat" or
        "heartbeat"."""
        with self._meta:
            if not self._lock.acquire(blocking=False):
                return None
            self._turn_id = turn_id
            self._kind = kind
            self._started_at = time.monotonic()
            return _TurnHandle(self._lock, self._generation, turn_id, kind)

    def release(self, handle: _TurnHandle | None) -> bool:
        """Release the lock object this handle captured. Safe to
        call from any thread, including a late ``finally`` after a
        clear swapped generations: it releases the OLD object only.
        Returns False when given no handle."""
        if handle is None:
            return False
        try:
            handle.lock.release()
        except RuntimeError:
            pass  # already released (double finally) — nothing to do
        with self._meta:
            # Only clear the recorded state if this handle is still
            # the current generation; a stale finally must never
            # erase a newer turn's record.
            if (
                handle.generation == self._generation
                and self._turn_id == handle.turn_id
            ):
                self._turn_id = None
                self._kind = None
                self._started_at = None
        return True

    # ---- status / clearing -------------------------------------------

    def status(self) -> dict:
        """Turn state for the UI. ``stuck`` is True only while a
        turn is running AND has been held past the threshold."""
        with self._meta:
            held = (
                None
                if self._started_at is None
                else time.monotonic() - self._started_at
            )
            running = self._turn_id is not None
            return {
                "running": running,
                "stuck": bool(
                    running
                    and held is not None
                    and held > self.stuck_after_seconds
                ),
                "kind": self._kind,
                "turn_id": self._turn_id,
                "held_seconds": None if held is None else round(held, 1),
                "stuck_after_seconds": self.stuck_after_seconds,
                "generation": self._generation,
                "last_cleared": self._last_cleared,
            }

    def clear_stuck(self) -> dict:
        """Free the lock, but ONLY when a turn is actually stale.

        Refuses (ok False) when no turn is running or when the
        running turn is healthy — a healthy turn can never be
        killed by accident. On success the current lock object is
        orphaned and a fresh one takes its place; the hung
        thread's late finally releases the orphan, never the new
        lock. Every clear is logged to the server log."""
        with self._meta:
            if self._turn_id is None or self._started_at is None:
                return {
                    "ok": False,
                    "reason": "no turn running",
                    "held_seconds": None,
                    "stuck_after_seconds": self.stuck_after_seconds,
                }
            held = time.monotonic() - self._started_at
            if held <= self.stuck_after_seconds:
                return {
                    "ok": False,
                    "reason": (
                        f"turn is not stuck (held {held:.0f}s, "
                        f"stuck after {self.stuck_after_seconds}s)"
                    ),
                    "held_seconds": round(held, 1),
                    "stuck_after_seconds": self.stuck_after_seconds,
                }
            cleared = {
                "turn_id": self._turn_id,
                "kind": self._kind,
                "held_seconds": round(held, 1),
                "generation": self._generation,
                "cleared_at": datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                ),
            }
            # Generation swap: the old lock object is orphaned here,
            # atomically with the staleness check above.
            self._lock = threading.Lock()
            self._generation += 1
            self._turn_id = None
            self._kind = None
            self._started_at = None
            self._last_cleared = cleared
        logger.warning(
            "cleared stuck turn %(turn_id)s (%(kind)s, held "
            "%(held_seconds)ss, generation %(generation)s)",
            cleared,
        )
        return {"ok": True, **cleared}
