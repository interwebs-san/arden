# © 2026 Zachary Scott Nelson (O.G. Interwebs) / ANTE — MIT License.
"""Arden v2.10 fix tests. Run: python3 -m pytest tests/ -q
(or plain: python3 tests/test_v210.py)"""
import sys, threading, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server.turn_watchdog import TurnWatchdog
from server.routing_v210 import decide
from server.system_prompt_v210 import (VERSION, build_identity_block,
                                        assemble_system_prompt)

# ---- watchdog ------------------------------------------------------
def test_heartbeat_does_not_lock_chat():
    w = TurnWatchdog(preempt_grace=0.2)
    hb = w.acquire("hb1", "heartbeat"); assert hb
    chat = w.acquire("c1", "chat"); assert chat, "chat must preempt heartbeat"
    assert hb.cancel.is_set()
    assert w.status()["badge_state"] == "THINKING"

def test_heartbeat_skips_while_chat_runs():
    w = TurnWatchdog()
    assert w.acquire("c1", "chat")
    assert w.acquire("hb1", "heartbeat") is None

def test_chat_vs_chat_still_exclusive():
    w = TurnWatchdog()
    assert w.acquire("c1", "chat")
    assert w.acquire("c2", "chat") is None

def test_watchdog_deadline_cancels_and_frees():
    w = TurnWatchdog(deadlines={"heartbeat": 0.15, "chat": 5},
                     grace_seconds=0.15)
    hb = w.acquire("hb1", "heartbeat"); assert hb
    time.sleep(0.6)
    assert hb.cancel.is_set()
    assert w.status()["slots"]["heartbeat"]["running"] is False
    assert w.status()["last_timeout"]["kind"] == "heartbeat"
    assert w.acquire("hb2", "heartbeat"), "slot freed for next cycle"

def test_force_clear_always_reports():
    w = TurnWatchdog()
    assert w.force_clear()["cleared_count"] == 0  # honest no-op
    w.acquire("c1", "chat")
    r = w.force_clear()
    assert r["ok"] and r["cleared_count"] == 1
    assert r["cleared"][0]["turn_id"] == "c1"
    assert w.acquire("c2", "chat")

def test_clear_stuck_refuses_healthy_with_detail():
    w = TurnWatchdog(deadlines={"chat": 600, "heartbeat": 180})
    w.acquire("c1", "chat")
    r = w.clear_stuck()
    assert not r["ok"] and r["refused"][0]["reason"]

def test_stale_release_harmless():
    w = TurnWatchdog(preempt_grace=0.1)
    hb = w.acquire("hb1", "heartbeat")
    w.acquire("c1", "chat")           # preempts + frees hb slot
    assert w.release(hb) is True      # late finally: no crash
    assert w.status()["slots"]["chat"]["running"] is True

def test_badge_states():
    w = TurnWatchdog(preempt_grace=0.1)
    assert w.status()["badge_state"] == "IDLE"
    hb = w.acquire("hb1", "heartbeat")
    assert w.status()["badge_state"] == "HEARTBEAT"
    w.release(hb); assert w.status()["badge_state"] == "IDLE"

# ---- routing -------------------------------------------------------
def test_status_question_goes_7b():
    # The exact 2026-12-22 failure: "running" contained "run".
    q = ("Hello Arden, quick status: what version are you, which model "
         "are you running on, are both backends healthy?")
    assert decide(q, "auto")[0] == "7b"

def test_heartbeat_always_7b():
    assert decide("x" * 5000 + " refactor debug implement",
                  "auto", kind="heartbeat")[0] == "7b"

def test_explicit_selector_wins():
    assert decide("hello", "32b")[0] == "32b"
    assert decide("refactor debug implement", "7b")[0] == "7b"

def test_heavy_signals_go_32b():
    assert decide("refactor and debug the algorithm", "auto")[0] == "32b"
    assert decide("fix server/loop.py please", "auto")[0] == "32b"
    assert decide("```python\ndef f(): pass\n```", "auto")[0] == "32b"

def test_single_weak_keyword_stays_7b():
    assert decide("please explain this to me", "auto")[0] == "7b"
    assert decide("list what you can do", "auto")[0] == "7b"

def test_cloud_only_explicit():
    assert decide("use the cloud for this", "auto")[0] == "cloud"
    assert decide("what is a cloud", "auto")[0] == "7b"

def test_backend_fallback():
    key, why = decide("hello", "auto", health={"7b": False, "32b": True})
    assert key == "32b" and "unreachable" in why
    key, why = decide("hello", "auto", health={"7b": False, "32b": False})
    assert "WARNING" in why

# ---- prompt --------------------------------------------------------
def test_prompt_version_and_rules():
    b = build_identity_block()
    assert VERSION == "2.10.0" and "2.10.0" in b
    assert "LANGUAGE" in b and "English" in b
    assert "not checked" in b  # no health claim without data

def test_prompt_health_injected():
    b = build_identity_block({"ollama_7b": "ok", "ollama_32b": "ok"})
    assert "MEASURED HEALTH" in b and "ollama_7b: ok" in b

def test_identity_block_last():
    p = assemble_system_prompt("BASE", "history mentions v1.9")
    assert p.index("v1.9") < p.index("AUTHORITATIVE IDENTITY")
    assert "HISTORY, not you" in p

if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn(); print("ok", fn.__name__)
    print(f"{len(fns)}/{len(fns)} passed")
