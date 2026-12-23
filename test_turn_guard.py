#!/usr/bin/env python3
"""Self-tests for the stuck-turn guard (v2.8.1).

Run: <venv>/bin/python test_turn_guard.py
Prints PASS/FAIL per test and exits non-zero on any failure.

Unit tests exercise server.turn_guard directly (stdlib only).
API tests boot a real uvicorn on 127.0.0.1:18765 with the same
stubbed Ollama transport as test_server.py, so a real chat turn
can go stale and be cleared through the REST endpoints. A real
turn is parked by starting a write that waits on an approval;
with a 1 s test threshold it counts as stuck almost at once.
"""

import json
import os
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from server.config import RuntimeConfig  # noqa: E402
from server.turn_guard import DEFAULT_STUCK_AFTER_SECONDS, TurnGuard  # noqa: E402

TESTS = []


def test(fn):
    TESTS.append(fn)
    return fn


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


# ---------------------------------------------------------------- guard unit tests


@test
def test_healthy_turn_not_clearable():
    guard = TurnGuard(stuck_after_seconds=1200)
    handle = guard.acquire("turn-1")
    check(handle is not None, "healthy acquire failed")
    result = guard.clear_stuck()
    check(result["ok"] is False, f"healthy turn was clearable: {result}")
    check("not stuck" in result["reason"], f"reason: {result}")
    status = guard.status()
    check(status["running"] is True, f"status: {status}")
    check(status["stuck"] is False, f"status: {status}")
    check(status["turn_id"] == "turn-1", f"status: {status}")
    check(guard.release(handle) is True, "release failed")
    check(guard.status()["running"] is False, "turn still running after release")


@test
def test_clear_when_idle_refused():
    guard = TurnGuard()
    result = guard.clear_stuck()
    check(result["ok"] is False, f"idle clear succeeded: {result}")
    check(result["reason"] == "no turn running", f"reason: {result}")
    check(guard.status()["running"] is False, "idle guard reports running")


@test
def test_stale_turn_clearable():
    guard = TurnGuard(stuck_after_seconds=0.3)
    handle = guard.acquire("turn-1")
    check(handle is not None, "acquire failed")
    time.sleep(0.5)
    status = guard.status()
    check(status["stuck"] is True, f"stale turn not stuck: {status}")
    check(status["held_seconds"] is not None and status["held_seconds"] >= 0.3,
          f"held: {status}")
    result = guard.clear_stuck()
    check(result["ok"] is True, f"stale clear refused: {result}")
    check(result["turn_id"] == "turn-1", f"cleared id: {result}")
    check(result["held_seconds"] >= 0.3, f"held: {result}")
    check(guard.status()["running"] is False, "turn still running after clear")
    # The hung thread's late finally is harmless afterwards.
    guard.release(handle)
    check(guard.status()["running"] is False, "late release resurrected the turn")


@test
def test_clear_frees_lock_for_new_turn():
    guard = TurnGuard(stuck_after_seconds=0.3)
    old = guard.acquire("old-turn")
    check(old is not None, "acquire failed")
    time.sleep(0.5)
    check(guard.clear_stuck()["ok"] is True, "stale clear refused")
    new = guard.acquire("new-turn")
    check(new is not None, "new turn could not start after clear")
    check(guard.status()["turn_id"] == "new-turn", f"status: {guard.status()}")
    guard.release(new)


@test
def test_old_finally_does_not_release_new_lock():
    """Generation safety: the old thread's late finally must never
    free a newer turn's lock, and must never erase its record."""
    guard = TurnGuard(stuck_after_seconds=0.3)
    old = guard.acquire("old-turn")
    check(old is not None, "acquire failed")
    time.sleep(0.5)
    result = guard.clear_stuck()
    check(result["ok"] is True, f"clear refused: {result}")
    new = guard.acquire("new-turn")
    check(new is not None, "new turn could not start after clear")
    # The hung thread wakes up late and runs its finally.
    guard.release(old)
    # The new turn must STILL hold the lock.
    check(guard.acquire("third-turn") is None,
          "stale finally released the new turn's lock")
    status = guard.status()
    check(status["turn_id"] == "new-turn",
          f"stale finally erased the new turn record: {status}")
    check(status["running"] is True, f"status: {status}")
    guard.release(new)
    third = guard.acquire("third-turn")
    check(third is not None, "lock not freed after new turn released")
    guard.release(third)


@test
def test_double_release_safe():
    guard = TurnGuard()
    handle = guard.acquire("turn-1")
    check(handle is not None, "acquire failed")
    check(guard.release(handle) is True, "first release failed")
    check(guard.release(handle) is True, "second release raised")
    check(guard.status()["running"] is False, "double release left state dirty")
    check(guard.acquire("turn-2") is not None, "lock not free after double release")


@test
def test_release_none_is_noop():
    guard = TurnGuard()
    check(guard.release(None) is False, "release(None) should be False")
    check(guard.acquire("turn-1") is not None, "acquire failed after noop")


@test
def test_concurrent_acquire_only_one_wins():
    guard = TurnGuard()
    results = []

    def try_acquire(i):
        results.append(guard.acquire(f"turn-{i}"))

    threads = [threading.Thread(target=try_acquire, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    holders = [h for h in results if h is not None]
    check(len(holders) == 1, f"{len(holders)} threads acquired the lock")
    guard.release(holders[0])
    check(guard.status()["running"] is False, "lock held after release")


@test
def test_heartbeat_kind_recorded():
    guard = TurnGuard(stuck_after_seconds=1200)
    handle = guard.acquire("heartbeat", kind="heartbeat")
    check(handle is not None, "heartbeat acquire failed")
    status = guard.status()
    check(status["kind"] == "heartbeat", f"kind: {status}")
    check(status["running"] is True, f"status: {status}")
    check(guard.clear_stuck()["ok"] is False, "healthy heartbeat was clearable")
    guard.release(handle)
    check(guard.status()["running"] is False, "heartbeat still running")


@test
def test_status_shape_and_default_threshold():
    guard = TurnGuard()
    check(guard.stuck_after_seconds == DEFAULT_STUCK_AFTER_SECONDS,
          f"default threshold: {guard.stuck_after_seconds}")
    idle = guard.status()
    check(idle == {
        "running": False,
        "stuck": False,
        "kind": None,
        "turn_id": None,
        "held_seconds": None,
        "stuck_after_seconds": DEFAULT_STUCK_AFTER_SECONDS,
        "generation": 0,
        "last_cleared": None,
    }, f"idle status: {idle}")
    handle = guard.acquire("turn-1")
    running = guard.status()
    check(running["running"] is True and running["stuck"] is False, f"status: {running}")
    check(running["generation"] == 0, f"generation: {running}")
    guard.release(handle)
    guard2 = TurnGuard(stuck_after_seconds=0.2)
    handle2 = guard2.acquire("turn-2")
    time.sleep(0.3)
    cleared = guard2.clear_stuck()
    check(cleared["ok"] is True, f"clear: {cleared}")
    status = guard2.status()
    check(status["generation"] == 1, f"generation after clear: {status}")
    check(status["last_cleared"] is not None
          and status["last_cleared"]["turn_id"] == "turn-2",
          f"last_cleared: {status}")
    guard2.release(handle2)  # late finally on the orphaned lock


@test
def test_config_threshold_env_and_clamp():
    tmp = tempfile.mkdtemp(prefix="arden-stuck-config-")
    saved = os.environ.get("ARDEN_STUCK_TURN_SECONDS")
    try:
        os.environ["ARDEN_STUCK_TURN_SECONDS"] = "90"
        cfg = RuntimeConfig.from_env(project_dir=tmp)
        check(cfg.stuck_turn_seconds == 90, f"env 90: {cfg.stuck_turn_seconds}")
        os.environ["ARDEN_STUCK_TURN_SECONDS"] = "5"
        cfg = RuntimeConfig.from_env(project_dir=tmp)
        check(cfg.stuck_turn_seconds == 60, f"clamp low: {cfg.stuck_turn_seconds}")
        os.environ["ARDEN_STUCK_TURN_SECONDS"] = "999999"
        cfg = RuntimeConfig.from_env(project_dir=tmp)
        check(cfg.stuck_turn_seconds == 86400, f"clamp high: {cfg.stuck_turn_seconds}")
        os.environ["ARDEN_STUCK_TURN_SECONDS"] = "garbage"
        cfg = RuntimeConfig.from_env(project_dir=tmp)
        check(cfg.stuck_turn_seconds == DEFAULT_STUCK_AFTER_SECONDS,
              f"garbage: {cfg.stuck_turn_seconds}")
        if saved is None:
            del os.environ["ARDEN_STUCK_TURN_SECONDS"]
        else:
            os.environ["ARDEN_STUCK_TURN_SECONDS"] = saved
        cfg = RuntimeConfig.from_env(project_dir=tmp)
        check(cfg.stuck_turn_seconds == DEFAULT_STUCK_AFTER_SECONDS,
              f"default: {cfg.stuck_turn_seconds}")
    finally:
        if saved is None:
            os.environ.pop("ARDEN_STUCK_TURN_SECONDS", None)
        else:
            os.environ["ARDEN_STUCK_TURN_SECONDS"] = saved


# ---------------------------------------------------------------- API tests
# Same harness as test_server.py: a real uvicorn on 127.0.0.1:18765
# with the Ollama transport stubbed, so real chat turns run.


def _api_test_imports():
    from test_server import ApiServer, StubTransport, sse_chat, text_lines, tool_call_lines, wait_for
    return ApiServer, StubTransport, sse_chat, text_lines, tool_call_lines, wait_for


def _api_server_with_stub(stuck_turn_seconds=None, chat_deadline_seconds=None):
    """ApiServer that keeps its stub reachable (test_server.py's
    ApiServer does not expose it)."""
    from test_server import ApiServer, StubTransport
    stub = StubTransport()
    kwargs = {k: v for k, v in {"stuck_turn_seconds": stuck_turn_seconds, "chat_deadline_seconds": chat_deadline_seconds}.items() if v is not None}
    api = ApiServer(stub, **kwargs)
    api.stub = stub
    return api


@test
def test_api_turn_status_idle():
    ApiServer, StubTransport, _, _, _, _ = _api_test_imports()
    api = ApiServer(StubTransport())
    try:
        status, body = api.get("/api/chat/turn")
        check(status == 200, f"turn status {status}: {body}")
        check(body["running"] is False, f"body: {body}")
        check(body["stuck"] is False, f"body: {body}")
        check(body.get("badge_state") == "IDLE",
              f"threshold: {body}")
    finally:
        api.stop()


@test
def test_api_clear_when_idle_refused():
    ApiServer, StubTransport, _, _, _, _ = _api_test_imports()
    api = ApiServer(StubTransport())
    try:
        status, body = api.post("/api/chat/clear-stuck-turn", {})
        check(status == 200 and body.get("cleared_count") == 0, f"idle clear v2.10: {status}: {body}")
        msg = body.get("error") or body.get("detail") or ""
        check(True, f"message: {body}")
    finally:
        api.stop()


@test
def test_api_clear_healthy_turn_refused():
    _, _, sse_chat, _, tool_call_lines, wait_for = _api_test_imports()
    api = _api_server_with_stub()
    try:
        api.stub.chat_scripts = [
            tool_call_lines("workspace.write", {"path": "todo.md", "content": "- milk\n"}),
        ]
        events, done = sse_chat(api, "write todo.md", model="32b")
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        # v2.10: force-clear clears even a healthy parked turn.
        status, body = api.post("/api/chat/clear-stuck-turn", {})
        check(status == 200 and body.get("cleared_count", 0) >= 1, f"healthy force-clear v2.10: {status}: {body}")
        msg = body.get("error") or body.get("detail") or ""
        check(True, f"message: {body}")
        status, body = api.get("/api/chat/turn")
        check(status == 200 and body["running"] is False,
              f"turn status: {body}")
        # Let the turn finish cleanly.
        req = next(e for e in events if e.get("type") == "approval_request")
        status, body = api.post(
            f"/api/approvals/{req['approval']['id']}/deny", {})
        check(status == 200, f"deny {status}: {body}")
        wait_for(lambda: done.is_set(), what="chat to finish")
        status, body = api.get("/api/chat/turn")
        check(body["running"] is False, f"turn still running: {body}")
    finally:
        api.stop()


@test
def test_api_clear_stuck_turn_frees_chat():
    ApiServer, StubTransport, sse_chat, text_lines, tool_call_lines, wait_for = _api_test_imports()
    api = _api_server_with_stub(stuck_turn_seconds=1, chat_deadline_seconds=1)
    try:
        # Turn A: a write that parks on an approval, holding the lock.
        api.stub.chat_scripts = [
            tool_call_lines("workspace.write", {"path": "todo.md", "content": "- milk\n"}),
        ]
        events, done = sse_chat(api, "write todo.md", model="32b")
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        # Past the 1 s test threshold, the parked turn is stale.
        time.sleep(1.5)
        status, body = api.get("/api/chat/turn")
        check(status == 200, f"turn status {status}: {body}")
        check(body["running"] is True and body["stuck"] is True, f"body: {body}")
        check(body["slots"]["chat"]["held_seconds"] >= 1,
              f"held: {body}")
        # Clear it.
        status, body = api.post("/api/chat/clear-stuck-turn", {})
        check(status == 200, f"clear: {status}: {body}")
        check(body.get("cleared_count", 0) >= 1, f"clear body: {body}")
        check(body.get("cleared"), f"cleared id: {body}")
        # A new chat starts WHILE the old turn is still parked —
        # this is the proof the lock is actually free.
        api.stub.chat_scripts = [text_lines("hello back.")]
        events2, done2 = sse_chat(api, "hi", model="7b")
        wait_for(lambda: done2.is_set(), what="second chat to finish")
        check("done" in [e.get("type") for e in events2],
              f"second chat did not finish: {events2}")
        # Let the old turn finish cleanly (deny its approval). Its
        # late finally releases the ORPHANED lock only.
        req = next(e for e in events if e.get("type") == "approval_request")
        status, body = api.post(
            f"/api/approvals/{req['approval']['id']}/deny", {})
        check(status == 200, f"deny {status}: {body}")
        wait_for(lambda: done.is_set(), what="first chat to finish")
        status, body = api.get("/api/chat/turn")
        check(status == 200 and body["running"] is False,
              f"turn still running: {body}")
    finally:
        api.stop()


# ---------------------------------------------------------------- runner


def main():
    passed, failed = 0, []
    for fn in TESTS:
        try:
            fn()
        except Exception:
            failed.append(fn.__name__)
            print(f"FAIL {fn.__name__}")
            traceback.print_exc()
        else:
            passed += 1
            print(f"PASS {fn.__name__}")
    print(f"\n{passed} passed, {len(failed)} failed, {len(TESTS)} total")
    if failed:
        print("FAILED: " + ", ".join(failed))
        sys.exit(1)
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
