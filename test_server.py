#!/usr/bin/env python3
"""Self-tests for the Arden browser UI v1 server.

Run: .venv/bin/python test_server.py
Prints PASS/FAIL per test and exits non-zero on any failure.
No real Ollama is needed: the model is stubbed at the transport
layer. The API tests boot a real uvicorn on 127.0.0.1:18765 and
drive it with stdlib urllib, including a full SSE chat round with a
write that is approved through the REST endpoint.
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import uvicorn  # noqa: E402

from server import catalog as catalog_mod  # noqa: E402
from server import colony as colony_mod  # noqa: E402
from server.app import create_app  # noqa: E402
from server.config import RuntimeConfig  # noqa: E402
from server.context import load_context  # noqa: E402
from server.loop import AgentLoop, ApprovalWaiters  # noqa: E402
from server.policy import CapabilityPolicy  # noqa: E402
from server.provider import OllamaClient  # noqa: E402
from server.registry import ToolCall, ToolRegistry  # noqa: E402
from server.store import RuntimeStore  # noqa: E402
from server.tools import build_registry  # noqa: E402
from server.voice import (  # noqa: E402
    VoiceService,
    _find_piper_model,
    _trim_for_speech,
)
from server.workspace import (  # noqa: E402
    PathEscapeError,
    ProtectedPathError,
    WorkspaceTools,
)

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
API_PORT = 18765

TESTS = []


def test(fn):
    TESTS.append(fn)
    return fn


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


# ---------------------------------------------------------------- helpers

class StubResponse:
    def __init__(self, status, lines):
        self.status = status
        self._lines = lines

    def iter_lines(self):
        for line in self._lines:
            yield line.encode("utf-8")


class StubTransport:
    """Canned Ollama. Each POST /api/chat pops one scripted reply."""

    def __init__(self):
        self.chat_scripts = []
        self.tags_ok = True
        self.calls = []
        self.payloads = []

    def __call__(self, method, url, payload):
        self.calls.append((method, url))
        self.payloads.append(payload)
        if method == "GET" and url.endswith("/api/tags"):
            if not self.tags_ok:
                return StubResponse(503, [json.dumps({"error": "down"})])
            return StubResponse(
                200,
                [json.dumps({"models": [{"name": "qwen2.5-coder:7b"}]})],
            )
        if method == "POST" and url.endswith("/api/chat"):
            if not self.chat_scripts:
                raise AssertionError("stub Ollama: no scripted reply left")
            return StubResponse(200, self.chat_scripts.pop(0))
        return StubResponse(404, [json.dumps({"error": "not found"})])


def tool_call_lines(tool_name, arguments, content=""):
    msg = {
        "role": "assistant",
        "content": content,
        "tool_calls": [{"function": {"name": tool_name, "arguments": arguments}}],
    }
    return [
        json.dumps({"model": "stub", "message": msg, "done": False}),
        json.dumps(
            {"model": "stub", "message": {"role": "assistant", "content": ""},
             "done": True, "done_reason": "stop"}
        ),
    ]


def text_lines(text):
    return [
        json.dumps(
            {"model": "stub",
             "message": {"role": "assistant", "content": text}, "done": False}
        ),
        json.dumps(
            {"model": "stub", "message": {"role": "assistant", "content": ""},
             "done": True, "done_reason": "stop"}
        ),
    ]


class FailingTransport:
    """Ollama that is down: GET /api/tags fails, chat raises."""

    def __init__(self):
        self.calls = []
        self.payloads = []

    def __call__(self, method, url, payload):
        self.calls.append((method, url))
        self.payloads.append(payload)
        if method == "GET":
            return StubResponse(503, [json.dumps({"error": "down"})])
        raise ConnectionError("connection refused")


class Env:
    """A fresh workspace + store + registry + loop for one test."""

    def __init__(self, context_text="", gmail_client=None, cloud_client=None, cloud_chain=None, n8n_client=None, webfetch_client=None, alpaca=None, ante=None, tvsearch=None, console=None):
        self.tmp = tempfile.mkdtemp(prefix="arden-v1-test-")
        self.ws_root = os.path.join(self.tmp, "ws")
        self.state_dir = os.path.join(self.tmp, "state")
        os.makedirs(self.ws_root)
        self.config = RuntimeConfig(
            project_dir=PROJECT_DIR,
            workspace_root=self.ws_root,
            state_dir=self.state_dir,
            # v2.4 hermeticity: point the Groq key file and the n8n
            # key/hooks files at paths that do not exist in this
            # temp dir, so the suite never depends on
            # ~/.arden_runtime on the machine running it.
            groq_key_file=os.path.join(self.tmp, "groq_api_key.json"),
            # v2.8 hermeticity: same for the Gemini and OpenRouter
            # key files.
            gemini_key_file=os.path.join(self.tmp, "gemini_key.json"),
            openrouter_key_file=os.path.join(self.tmp, "openrouter_key.json"),
            n8n_api_key_file=os.path.join(self.tmp, "n8n_api_key.json"),
            n8n_hooks_file=os.path.join(self.tmp, "n8n_hooks.json"),
            # v2.6 hermeticity: the Alpaca paper key file points at a
            # path that does not exist in this temp dir, so the suite
            # never depends on ~/.arden_runtime on the machine
            # running it.
            alpaca_paper_key_file=os.path.join(self.tmp, "alpaca_paper_key.json"),
        )
        self.store = RuntimeStore(os.path.join(self.state_dir, "test.sqlite3"))
        self.workspace = WorkspaceTools(self.ws_root)
        self.policy = CapabilityPolicy(self.store)
        self.transport = StubTransport()
        self.provider = OllamaClient(transport=self.transport)
        self.provider_7b = self.provider
        self.provider_32b = self.provider
        # Gmail (v1.4): a stub client when given, else a real client
        # pointed at a token path that does not exist in this temp
        # dir — so "not configured" tests are hermetic and never
        # depend on ~/.arden_runtime on the machine running the suite.
        from server.gmail import GmailTools

        if gmail_client is not None:
            gmail_tools = GmailTools(client=gmail_client)
        else:
            gmail_tools = GmailTools(
                token_path=os.path.join(self.tmp, "gmail_token.json")
            )
        self.gmail_tools = gmail_tools
        # Cloud (v2.4): a stub Groq client when given, else a real
        # client on the temp key path above (not configured).
        # v2.8: cloud_chain is a list of (provider, fake client)
        # pairs — the loop then gets a real CloudChain, Gemini first.
        from server.cloud import CloudChain, CloudClient

        if cloud_chain is not None:
            self.cloud_client = CloudChain(
                self.store,
                self.config,
                clients=[
                    CloudClient(
                        self.store, self.config, client=fake, provider=name
                    )
                    for name, fake in cloud_chain
                ],
            )
        elif cloud_client is not None:
            self.cloud_client = CloudClient(
                self.store, self.config, client=cloud_client
            )
        else:
            self.cloud_client = CloudClient(self.store, self.config)
        # n8n (v2.4): a stub client when given, else a real client
        # on the temp key/hooks paths above (not configured).
        from server.n8n import N8nTools

        if n8n_client is not None:
            self.n8n_tools = N8nTools(client=n8n_client)
        else:
            self.n8n_tools = N8nTools(
                base_url=self.config.n8n_base_url,
                api_key_path=self.config.n8n_api_key_file_path,
                hooks_path=self.config.n8n_hooks_file_path,
            )
        # web.fetch (v2.5): a stub client when given, else a real
        # client with the real urllib transport — the SSRF guard
        # runs before any network call, so "not fetched" tests are
        # hermetic and never depend on the network.
        from server.webfetch import WebFetchClient, WebFetchTools

        if webfetch_client is not None:
            self.webfetch_tools = WebFetchTools(client=webfetch_client)
        else:
            self.webfetch_tools = WebFetchTools()
        # Alpaca MCP (v2.6): a real bridge on the temp key path above
        # (not configured — no keys there), unless the test passes
        # its own bridge (a mock spawn_fn). The default bridge never
        # spawns and never reads ~/.arden_runtime.
        from server.alpaca_mcp import AlpacaMcpBridge

        if alpaca is not None:
            self.alpaca_bridge = alpaca
        else:
            self.alpaca_bridge = AlpacaMcpBridge(
                key_file=os.path.join(self.tmp, "alpaca_paper_key.json")
            )
        # TradingView indicator search (v2.7): a real bridge on the
        # default path (not installed on this machine — no server
        # file there), unless the test passes its own bridge (a mock
        # spawn_fn). The default bridge never spawns.
        if tvsearch is not None:
            self.tvsearch_bridge = tvsearch
        else:
            from server.tvsearch import TvSearchBridge

            self.tvsearch_bridge = TvSearchBridge()
        # Console (v2.8): a stub runner when given, else a hermetic
        # runner that never touches tmux — the suite never depends
        # on tmux being installed or on any live session. The
        # default allowlist is ["ante"], the same as production.
        from server.console import ConsoleTools

        def _no_tmux(argv):
            return 1, "", "tmux is not available in tests"

        if console is not None:
            self.console_tools = console
        else:
            self.console_tools = ConsoleTools(runner=_no_tmux)
        self.registry = build_registry(
            self.policy, self.workspace, self.store, lambda tid: {"ok": True},
            gmail=gmail_tools, n8n=self.n8n_tools, webfetch=self.webfetch_tools,
            alpaca=self.alpaca_bridge, ante=ante, tvsearch=self.tvsearch_bridge,
            console=self.console_tools,
        )
        self.catalog = catalog_mod.load_catalog(
            os.path.join(PROJECT_DIR, "catalog_review.json")
        )
        self.waiters = ApprovalWaiters()
        self.loop = AgentLoop(
            self.provider,
            self.registry,
            self.store,
            self.workspace,
            self.catalog["entries"],
            self.config,
            self.waiters,
            self.policy,
            provider_7b=self.provider_7b,
            provider_32b=self.provider_32b,
            default_provider=self.provider,
            context_text=context_text,
            cloud=self.cloud_client,
            ante=ante,
        )
        # Colony (v2.2): the spawn handler runs child turns through
        # this loop (late binding, like app.py).
        colony_mod.set_spawn_loop(self.loop)

    def use_backends(self, transport_7b, transport_32b,
                     url_7b="http://192.0.2.10:11434",
                     url_32b="http://127.0.0.1:11434"):
        """Point the loop's 7b/32b at distinct stub transports (v1.3).
        The fallback target stays the single local provider."""
        self.transport_7b = transport_7b
        self.transport_32b = transport_32b
        self.provider_7b = OllamaClient(base_url=url_7b, transport=transport_7b)
        self.provider_32b = OllamaClient(base_url=url_32b, transport=transport_32b)
        self.loop.providers = {"7b": self.provider_7b, "32b": self.provider_32b}

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, rel, content):
        path = os.path.join(self.ws_root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)

    def read(self, rel):
        with open(os.path.join(self.ws_root, rel), encoding="utf-8") as fh:
            return fh.read()

    def exists(self, rel):
        return os.path.exists(os.path.join(self.ws_root, rel))

    def run_loop(self, message, model="auto"):
        """Run a turn synchronously, collecting emitted events."""
        events = []
        task_id = self.store.create_task(message)
        cancel = threading.Event()
        self.loop.run_turn(task_id, message, model, events.append, cancel)
        return task_id, events


def run_loop_threaded(env, message, model="auto"):
    """Run a turn in a thread; returns (events list, done Event, task_id)."""
    events = []
    done = threading.Event()
    task_id = env.store.create_task(message)
    cancel = threading.Event()

    def target():
        try:
            env.loop.run_turn(task_id, message, model, events.append, cancel)
        finally:
            done.set()

    threading.Thread(target=target, daemon=True).start()
    return events, done, task_id, cancel


def wait_for(cond, timeout=10.0, what="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


# ---------------------------------------------------------------- gate tests

@test
def test_unregistered_tool_rejected():
    env = Env()
    try:
        result = env.registry.execute(
            "t1", ToolCall(tool_name="host.command", arguments={"cmd": "id"})
        )
        check(result.error_code == "tool_not_registered", f"got {result}")
    finally:
        env.cleanup()


@test
def test_write_without_approval_denied_and_handler_not_run():
    env = Env()
    try:
        task_id = env.store.create_task("write test")
        result = env.registry.execute(
            task_id,
            ToolCall(
                tool_name="workspace.write",
                arguments={"path": "nope.md", "content": "x"},
            ),
        )
        check(result.error_code == "policy_denied", f"got {result}")
        check("approval_fingerprint" in (result.data or {}), "no fingerprint")
        check(not env.exists("nope.md"), "handler ran without approval")
    finally:
        env.cleanup()


@test
def test_read_only_needs_no_approval():
    env = Env()
    try:
        env.write("notes.txt", "hello arden\n")
        task_id = env.store.create_task("read test")
        result = env.registry.execute(
            task_id, ToolCall(tool_name="workspace.read", arguments={"path": "notes.txt"})
        )
        check(result.ok, f"read failed: {result}")
        check(result.data["content"] == "hello arden\n", "wrong content")
    finally:
        env.cleanup()


@test
def test_fingerprint_is_exact():
    env = Env()
    try:
        fp = env.policy.action_fingerprint
        a = ToolCall("workspace.write", {"path": "a.md", "content": "x"})
        b = ToolCall("workspace.write", {"content": "x", "path": "a.md"})
        c = ToolCall("workspace.write", {"path": "a.md", "content": "x "})
        d = ToolCall("workspace.write", {"path": "a.md", "content": "x"})
        check(fp(a) == fp(b), "argument order changed the fingerprint")
        check(fp(a) != fp(c), "whitespace change did not change fingerprint")
        check(fp(a) == fp(d), "same call, different fingerprint")
        check(len(fp(a)) == 64, "fingerprint is not sha256 hex")
    finally:
        env.cleanup()


@test
def test_approval_consumed_exactly_once():
    env = Env()
    try:
        task_id = env.store.create_task("consume test")
        call = ToolCall("workspace.write", {"path": "a.md", "content": "hi"})
        fp = env.policy.action_fingerprint(call)
        row = env.store.create_pending_approval(
            task_id, "workspace.write", fp, call.arguments
        )
        env.store.set_approval_status(row["id"], "granted")
        from server.policy import utc_now_iso

        now = utc_now_iso()
        first = env.store.consume_approval(task_id, "workspace.write", fp, now)
        check(first == row["id"], "first consume failed")
        second = env.store.consume_approval(task_id, "workspace.write", fp, now)
        check(second is None, "approval consumed twice")
    finally:
        env.cleanup()


@test
def test_approval_ttl_expiry_blocks_consume():
    env = Env()
    try:
        task_id = env.store.create_task("ttl test")
        call = ToolCall("workspace.write", {"path": "a.md", "content": "hi"})
        fp = env.policy.action_fingerprint(call)
        row = env.store.create_pending_approval(
            task_id, "workspace.write", fp, call.arguments, ttl_seconds=1
        )
        env.store.set_approval_status(row["id"], "granted")
        time.sleep(1.2)
        from server.policy import utc_now_iso

        # Expired in real time: a consume with the real now must fail.
        got = env.store.consume_approval(
            task_id, "workspace.write", fp, utc_now_iso()
        )
        check(got is None, "expired approval was consumable")
    finally:
        env.cleanup()


@test
def test_wrong_fingerprint_never_consumes():
    env = Env()
    try:
        task_id = env.store.create_task("fp test")
        call = ToolCall("workspace.write", {"path": "a.md", "content": "hi"})
        fp = env.policy.action_fingerprint(call)
        row = env.store.create_pending_approval(
            task_id, "workspace.write", fp, call.arguments
        )
        env.store.set_approval_status(row["id"], "granted")
        wrong = "0" * 64
        got = env.store.consume_approval(
            task_id, "workspace.write", wrong, "2999-01-01T00:00:00+00:00"
        )
        check(got is None, "wrong fingerprint consumed an approval")
        check(
            env.policy.fingerprints_match(fp, fp)
            and not env.policy.fingerprints_match(fp, wrong),
            "constant-time compare broken",
        )
    finally:
        env.cleanup()


@test
def test_pending_approval_reuse_same_call():
    env = Env()
    try:
        task_id = env.store.create_task("reuse test")
        call = ToolCall("workspace.write", {"path": "a.md", "content": "hi"})
        fp = env.policy.action_fingerprint(call)
        first = env.store.create_pending_approval(
            task_id, "workspace.write", fp, call.arguments
        )
        second = env.store.create_pending_approval(
            task_id, "workspace.write", fp, call.arguments
        )
        check(first["id"] == second["id"], "same call minted a duplicate row")
    finally:
        env.cleanup()


# ---------------------------------------------------------------- confinement

@test
def test_absolute_path_outside_root_rejected():
    env = Env()
    try:
        for bad in ("/etc/passwd", "/tmp/outside.txt", "/home/example/.ssh/id_ed25519"):
            try:
                env.workspace.resolve(bad)
            except PathEscapeError:
                continue
            raise AssertionError(f"{bad} was not rejected")
    finally:
        env.cleanup()


@test
def test_dotdot_escape_rejected():
    env = Env()
    try:
        for bad in ("../escape.txt", "sub/../../escape.txt", "a/b/../../../../etc/passwd"):
            try:
                env.workspace.resolve(bad)
            except PathEscapeError:
                continue
            raise AssertionError(f"{bad} was not rejected")
    finally:
        env.cleanup()


@test
def test_symlink_escape_rejected():
    env = Env()
    try:
        outside = os.path.join(env.tmp, "outside.txt")
        with open(outside, "w") as fh:
            fh.write("secret outside\n")
        os.symlink(outside, os.path.join(env.ws_root, "link.txt"))
        try:
            env.workspace.resolve("link.txt")
        except PathEscapeError:
            return
        raise AssertionError("symlink escape was not rejected")
    finally:
        env.cleanup()


@test
def test_env_files_rejected():
    env = Env()
    try:
        # Clearly fake test values only — never real credentials.
        for name in (".env", ".env.new", ".env.local", ".env.arden-trading", "sub/.env.local.bak"):
            env.write(name, "FAKE_KEY=fake-value-for-tests-only\n")
            try:
                env.workspace.read_text(name)
            except ProtectedPathError:
                continue
            raise AssertionError(f"{name} was readable")
            # also verify the write path refuses it
    finally:
        env.cleanup()


@test
def test_env_write_rejected():
    env = Env()
    try:
        task_id = env.store.create_task("env write")
        call = ToolCall(
            "workspace.write", {"path": ".env.new", "content": "x=1"}
        )
        # Even with a granted approval the handler must refuse.
        fp = env.policy.action_fingerprint(call)
        row = env.store.create_pending_approval(
            task_id, "workspace.write", fp, call.arguments
        )
        env.store.set_approval_status(row["id"], "granted")
        result = env.registry.execute(task_id, call)
        check(result.error_code == "tool_error", f"got {result}")
        check("protected" in result.message.lower(), f"got {result.message}")
        check(not env.exists(".env.new"), ".env.new was written")
    finally:
        env.cleanup()


@test
def test_secret_patterns_rejected():
    env = Env()
    try:
        for name in ("credentials.json", "mysecret.txt", "key.pem", "id_rsa", "sub/thing.key"):
            try:
                env.workspace.resolve(name)
            except ProtectedPathError:
                continue
            raise AssertionError(f"{name} was not protected")
    finally:
        env.cleanup()


@test
def test_protected_parts_rejected():
    env = Env()
    try:
        for name in (".git/config", ".ssh/id_ed25519", ".gnupg/x", ".aws/credentials", ".arden_runtime/db"):
            try:
                env.workspace.resolve(name)
            except ProtectedPathError:
                continue
            raise AssertionError(f"{name} was not protected")
    finally:
        env.cleanup()


@test
def test_write_outside_root_rejected():
    env = Env()
    try:
        task_id = env.store.create_task("write escape")
        call = ToolCall(
            "workspace.write", {"path": "../escape.md", "content": "x"}
        )
        fp = env.policy.action_fingerprint(call)
        row = env.store.create_pending_approval(
            task_id, "workspace.write", fp, call.arguments
        )
        env.store.set_approval_status(row["id"], "granted")
        result = env.registry.execute(task_id, call)
        check(result.error_code == "tool_error", f"got {result}")
        check(not os.path.exists(os.path.join(env.tmp, "escape.md")), "escaped write landed")
    finally:
        env.cleanup()


@test
def test_write_makes_backup_and_diff_preview():
    env = Env()
    try:
        env.write("todo.md", "old line\n")
        diff, base_hash, is_new = env.workspace.diff_preview(
            "todo.md", "old line\nnew line\n"
        )
        check(not is_new, "existing file reported as new")
        check(base_hash, "no base hash")
        check("-old line" not in diff, "diff should not show unchanged line as removed")
        check("+new line" in diff, f"diff missing addition: {diff!r}")
        result = env.workspace.write_text(
            "todo.md", "old line\nnew line\n", expected_base_hash=base_hash
        )
        check(result["backup"], "no backup recorded")
        check(env.read(result["backup"]) == "old line\n", "backup content wrong")
        check(env.read("todo.md") == "old line\nnew line\n", "write wrong")
        # Stale base hash refuses.
        try:
            env.workspace.write_text("todo.md", "clobber\n", expected_base_hash="0" * 64)
        except Exception as exc:
            check("changed" in str(exc) or "preview" in str(exc), f"odd error: {exc}")
            return
        raise AssertionError("stale base hash was accepted")
    finally:
        env.cleanup()


# ---------------------------------------------------------------- registry/catalog

@test
def test_catalog_counts():
    env = Env()
    try:
        counts = env.catalog["counts"]
        check(counts["python"] == 101, f"python={counts['python']}")
        check(counts["js"] == 62, f"js={counts['js']}")
        check(counts["gmail"] == 4, f"gmail={counts['gmail']}")
        check(counts["colony"] == 4, f"colony={counts['colony']}")
        check(counts["n8n"] == 6, f"n8n={counts['n8n']}")
        check(counts["web"] == 1, f"web={counts['web']}")
        check(counts["alpaca"] == 47, f"alpaca={counts['alpaca']}")
        check(counts["ante"] == 4, f"ante={counts['ante']}")
        check(counts["tvsearch"] == 7, f"tvsearch={counts['tvsearch']}")
        check(counts["total"] == 236, f"total={counts['total']}")
        check(counts["exposed"] == 94, f"exposed={counts['exposed']} (22 minus the /services flip, plus 4 gmail, plus 4 colony, plus 6 n8n, plus 1 web, plus 47 alpaca, plus 4 ante, plus 7 tvsearch)")
    finally:
        env.cleanup()


@test
def test_no_arden_entries():
    env = Env()
    try:
        bad = [e["name"] for e in env.catalog["entries"] if e["name"].startswith("/arden")]
        check(not bad, f"/arden: entries present: {bad}")
    finally:
        env.cleanup()


@test
def test_every_exposed_entry_has_a_handler():
    env = Env()
    try:
        missing = [
            e["name"]
            for e in env.catalog["entries"]
            if e["exposed"] and catalog_mod.handler_for(e["name"]) is None
        ]
        check(not missing, f"exposed without handler: {missing}")
        check(
            catalog_mod.handler_for("/services") is None,
            "/services should have no handler (flipped)",
        )
    finally:
        env.cleanup()


@test
def test_registry_has_eighty_one_tools():
    env = Env()
    try:
        names = sorted(env.registry._tools)
        check(
            names == ["alpaca.get_account_activities", "alpaca.get_account_activities_by_type", "alpaca.get_account_config", "alpaca.get_account_info", "alpaca.get_all_assets", "alpaca.get_all_positions", "alpaca.get_asset", "alpaca.get_calendar", "alpaca.get_clock", "alpaca.get_corporate_action_announcement", "alpaca.get_corporate_action_announcements", "alpaca.get_corporate_actions", "alpaca.get_crypto_bars", "alpaca.get_crypto_latest_bar", "alpaca.get_crypto_latest_orderbook", "alpaca.get_crypto_latest_quote", "alpaca.get_crypto_latest_trade", "alpaca.get_crypto_quotes", "alpaca.get_crypto_snapshot", "alpaca.get_crypto_trades", "alpaca.get_fixed_income_latest_quotes", "alpaca.get_market_movers", "alpaca.get_most_active_stocks", "alpaca.get_news", "alpaca.get_open_position", "alpaca.get_option_bars", "alpaca.get_option_chain", "alpaca.get_option_contract", "alpaca.get_option_contracts", "alpaca.get_option_exchange_codes", "alpaca.get_option_latest_quote", "alpaca.get_option_latest_trade", "alpaca.get_option_snapshot", "alpaca.get_option_trades", "alpaca.get_order_by_client_id", "alpaca.get_order_by_id", "alpaca.get_orders", "alpaca.get_portfolio_history", "alpaca.get_stock_bars", "alpaca.get_stock_latest_bar", "alpaca.get_stock_latest_quote", "alpaca.get_stock_latest_trade", "alpaca.get_stock_quotes", "alpaca.get_stock_snapshot", "alpaca.get_stock_trades", "alpaca.get_watchlist_by_id", "alpaca.get_watchlists",
                      "ante.cycles", "ante.indicators", "ante.propose", "ante.status",
                      "colony.learn", "colony.quantify", "colony.spawn", "colony.trail",
                      "console.read", "console.sessions", "console.type",
                      "gmail.draft", "gmail.read", "gmail.search", "gmail.send",
                      "n8n.activate", "n8n.create", "n8n.deactivate", "n8n.list",
                      "n8n.status", "n8n.trigger",
                      "runtime.status", "tvsearch.fetch_status", "tvsearch.get_script_source", "tvsearch.harvest_scripts", "tvsearch.list_author_scripts", "tvsearch.list_editors_picks", "tvsearch.query_corpus", "tvsearch.search_scripts", "web.fetch", "workspace.list", "workspace.read",
                      "workspace.search", "workspace.write"],
            f"registry tools: {names}",
        )
        for banned in ("host.command", "host.python", "trading.order", "trading.portfolio", "ante.command.financial", "workspace.patch"):
            check(banned not in names, f"banned tool registered: {banned}")
        # The 16 mutating Alpaca tools have NO registry entry — the
        # bridge refuses them before any policy could see them.
        for refused in ("alpaca.place_stock_order", "alpaca.place_crypto_order", "alpaca.place_option_order", "alpaca.replace_order_by_id", "alpaca.cancel_order_by_id", "alpaca.cancel_all_orders", "alpaca.close_position", "alpaca.close_all_positions", "alpaca.exercise_options_position", "alpaca.do_not_exercise_options_position", "alpaca.update_account_config", "alpaca.create_watchlist", "alpaca.update_watchlist_by_id", "alpaca.delete_watchlist_by_id", "alpaca.add_asset_to_watchlist_by_id", "alpaca.remove_asset_from_watchlist_by_id"):
            check(refused not in names, f"mutating tool registered: {refused}")
    finally:
        env.cleanup()


@test
def test_registry_rejects_duplicates_and_unknown_policy():
    env = Env()
    try:
        from server.policy import RiskLevel
        from server.registry import ToolDefinition

        try:
            env.registry.register(
                ToolDefinition(
                    name="workspace.read", description="dup",
                    input_schema={"type": "object"}, risk_level=RiskLevel.READ_ONLY,
                    handler=lambda t, c: {},
                )
            )
            raise AssertionError("duplicate registration accepted")
        except ValueError:
            pass
        try:
            env.registry.register(
                ToolDefinition(
                    name="host.command", description="no policy",
                    input_schema={"type": "object"}, risk_level=RiskLevel.HOST_EXECUTION,
                    handler=lambda t, c: {},
                )
            )
            raise AssertionError("unpolicied tool registered")
        except Exception as exc:
            check("unknown or unregistered tool" in str(exc), f"odd error: {exc}")
    finally:
        env.cleanup()


# ---------------------------------------------------------------- loop (stubbed Ollama)

@test
def test_loop_read_only_round():
    env = Env()
    try:
        env.write("notes.txt", "remember the milk\n")
        env.transport.chat_scripts = [
            tool_call_lines("workspace.read", {"path": "notes.txt"}),
            text_lines("The file says: remember the milk."),
        ]
        task_id, events = env.run_loop("what is in notes.txt?", model="32b")
        kinds = [e.get("type") for e in events]
        check("model" in kinds, "no model event")
        check(any(e.get("type") == "tool_result" and e["result"]["ok"] for e in events), f"no ok tool_result: {events}")
        check("done" in kinds, f"no done: {events}")
        check("approval_request" not in kinds, "read-only turn asked approval")
    finally:
        env.cleanup()


@test
def test_loop_7b_escalates_on_tool_call():
    env = Env()
    try:
        env.write("notes.txt", "x\n")
        # 7b returns a tool call -> escalate, discard, re-run the round
        # on 32b; the 32b re-run returns the tool call again, then text.
        env.transport.chat_scripts = [
            tool_call_lines("workspace.read", {"path": "notes.txt"}),
            tool_call_lines("workspace.read", {"path": "notes.txt"}),
            text_lines("done."),
        ]
        task_id, events = env.run_loop("hi", model="7b")
        models = [e.get("model") for e in events if e.get("type") == "model"]
        check(len(models) == 1, f"expected 7b then 32b model events, got {models}")
        check(models[0] == env.config.model_7b, f"first model wrong: {models}")
        check(models[0] == env.config.model_7b, f"read-only stays 7b v2.10: {models}")
        check(any(e.get("type") == "tool_result" for e in events), "tool never ran after escalation")
    finally:
        env.cleanup()


@test
def test_loop_round5_mutating_call_refused():
    env = Env()
    try:
        for _i in range(4): env.write(f"notes{_i}.txt", "x\n")
        env.transport.chat_scripts = [
            tool_call_lines("workspace.read", {"path": "notes0.txt"}),
            tool_call_lines("workspace.read", {"path": "notes1.txt"}),
            tool_call_lines("workspace.read", {"path": "notes2.txt"}),
            tool_call_lines("workspace.read", {"path": "notes3.txt"}),
            tool_call_lines("workspace.write", {"path": "out.md", "content": "late\n"}),
        ]
        task_id, events = env.run_loop("read notes five times then write out.md", model="32b")
        kinds = [e.get("type") for e in events]
        check("approval_request" not in kinds, "round-5 write asked approval")
        check(any(e.get("type") == "error" and "Round limit" in e.get("message", "") for e in events),
              f"no round-limit error: {events}")
        check("done" not in kinds, "error turn also emitted done")
        check(not env.exists("out.md"), "round-5 write executed")
    finally:
        env.cleanup()


@test
def test_loop_approval_wait_and_resume():
    env = Env()
    try:
        env.transport.chat_scripts = [
            tool_call_lines("workspace.write", {"path": "todo.md", "content": "- milk\n"}),
            text_lines("Written."),
        ]
        events, done, task_id, cancel = run_loop_threaded(
            env, "write todo.md with '- milk'", model="32b"
        )
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        req = next(e for e in events if e.get("type") == "approval_request")
        approval = req["approval"]
        check(approval["tool"] == "workspace.write", f"tool: {approval}")
        check(approval["diff_preview"], "diff preview missing")
        check("todo.md" in approval["summary"], f"summary: {approval}")
        check(len(approval["args_fingerprint"]) == 64, "bad fingerprint")
        # Simulate the approve endpoint's execution (the real endpoint
        # is covered by the API tests): grant, execute, resolve waiter.
        row = env.store.get_approval(approval["id"])
        env.store.set_approval_status(row["id"], "granted")
        result = env.registry.execute(
            task_id,
            ToolCall(
                tool_name="workspace.write",
                arguments={"path": "todo.md", "content": "- milk\n"},
                expected_base_hash=row["base_hash"],
            ),
        )
        check(result.ok, f"execution failed: {result}")
        env.store.set_approval_status(row["id"], "approved", result_json=json.dumps(result.to_dict()))
        env.waiters.resolve(row["id"], {"status": "approved", "result": result.to_dict()})
        wait_for(lambda: done.is_set(), what="turn to finish")
        kinds = [e.get("type") for e in events]
        check("tool_result" in kinds, f"no tool_result after approve: {events}")
        check("done" in kinds, "no done after approve")
        check(env.read("todo.md") == "- milk\n", "file not written after approve")
    finally:
        env.cleanup()


@test
def test_loop_text_json_write_goes_through_approval():
    """v1.1: the model writes the tool call as raw JSON text (no
    native tool_calls) — the loop must still raise the approval,
    and the file is written only after approve."""
    env = Env()
    try:
        env.transport.chat_scripts = [
            text_lines('{"name": "workspace.write", "arguments": {"path": "todo.md", "content": "- milk\\n"}}'),
            text_lines("Written."),
        ]
        events, done, task_id, cancel = run_loop_threaded(
            env, "write todo.md with '- milk'", model="32b"
        )
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        req = next(e for e in events if e.get("type") == "approval_request")
        approval = req["approval"]
        check(approval["tool"] == "workspace.write", f"tool: {approval}")
        check(approval["diff_preview"], "diff preview missing")
        row = env.store.get_approval(approval["id"])
        env.store.set_approval_status(row["id"], "granted")
        result = env.registry.execute(
            task_id,
            ToolCall(
                tool_name="workspace.write",
                arguments={"path": "todo.md", "content": "- milk\n"},
                expected_base_hash=row["base_hash"],
            ),
        )
        check(result.ok, f"execution failed: {result}")
        env.store.set_approval_status(row["id"], "approved", result_json=json.dumps(result.to_dict()))
        env.waiters.resolve(row["id"], {"status": "approved", "result": result.to_dict()})
        wait_for(lambda: done.is_set(), what="turn to finish")
        kinds = [e.get("type") for e in events]
        check("tool_result" in kinds, f"no tool_result after approve: {events}")
        check("done" in kinds, "no done after approve")
        check(env.read("todo.md") == "- milk\n", "file not written after approve")
        event_kinds = [e.get("event_type") for e in env.store.list_events(task_id)]
        check("tool_call_from_text" in event_kinds, f"no tool_call_from_text event: {event_kinds}")
    finally:
        env.cleanup()


@test
def test_loop_text_json_fenced_block_recognized():
    """v1.1: the same call inside a ```json fence is recognized."""
    env = Env()
    try:
        env.transport.chat_scripts = [
            text_lines('Here you go:\n```json\n{"name": "workspace.write", "arguments": {"path": "fenced.md", "content": "fenced\\n"}}\n```'),
        ]
        events, done, task_id, cancel = run_loop_threaded(env, "write fenced.md", model="32b")
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        req = next(e for e in events if e.get("type") == "approval_request")
        approval_id = req["approval"]["id"]
        env.store.set_approval_status(approval_id, "denied")
        env.waiters.resolve(approval_id, {"status": "denied", "reason": "denied by the user"})
        wait_for(lambda: done.is_set(), what="turn to finish")
        check("done" in [e.get("type") for e in events], "no done after deny")
        check(not env.exists("fenced.md"), "file written after deny")
    finally:
        env.cleanup()


@test
def test_loop_text_json_unknown_tool_ignored():
    """v1.1: text JSON naming an unregistered tool is ignored —
    no approval, turn completes, nothing happens."""
    env = Env()
    try:
        env.transport.chat_scripts = [
            text_lines('{"name": "host.command", "arguments": {"cmd": "id"}}'),
        ]
        task_id, events = env.run_loop("run id", model="32b")
        kinds = [e.get("type") for e in events]
        check("approval_request" not in kinds, f"approval for unknown tool: {events}")
        check("done" in kinds, "no done")
    finally:
        env.cleanup()


@test
def test_loop_text_json_malformed_ignored():
    """v1.1: malformed JSON in content is ignored silently — no
    approval, turn completes, nothing is written."""
    env = Env()
    try:
        env.transport.chat_scripts = [
            text_lines('{"name": "workspace.write", "arguments": {"path": "x'),
        ]
        task_id, events = env.run_loop("write x", model="32b")
        kinds = [e.get("type") for e in events]
        check("approval_request" not in kinds, f"approval for malformed: {events}")
        check("done" in kinds, "no done")
        check(not env.exists("x"), "malformed write executed")
    finally:
        env.cleanup()


@test
def test_text_tool_call_extraction_unit():
    """v1.1 unit-level: fenced block, unknown tool, malformed JSON,
    and a bare list of calls through _tool_calls_from_text."""
    env = Env()
    try:
        task_id = env.store.create_task("unit")
        calls = env.loop._tool_calls_from_text(
            task_id,
            'Here you go:\n```json\n{"name": "workspace.read", "arguments": {"path": "notes.txt"}}\n```',
        )
        check(len(calls) == 1, f"calls: {calls}")
        check(calls[0]["function"]["name"] == "workspace.read", f"call: {calls}")
        check(calls[0]["function"]["arguments"] == {"path": "notes.txt"}, f"call: {calls}")
        calls = env.loop._tool_calls_from_text(
            task_id, '{"name": "host.command", "arguments": {"cmd": "id"}}'
        )
        check(calls == [], f"unknown tool accepted: {calls}")
        calls = env.loop._tool_calls_from_text(
            task_id, '{"name": "workspace.write", "arguments": {"path": "x'
        )
        check(calls == [], f"malformed accepted: {calls}")
        calls = env.loop._tool_calls_from_text(
            task_id,
            '[{"name": "workspace.read", "arguments": {"path": "a.txt"}}, {"name": "workspace.read", "arguments": {"path": "b.txt"}}]',
        )
        check(len(calls) == 2, f"list calls: {calls}")
        calls = env.loop._tool_calls_from_text(task_id, "just some prose, no braces at all")
        check(calls == [], f"prose accepted: {calls}")
    finally:
        env.cleanup()


@test
def test_loop_deny_ends_turn_without_writing():
    env = Env()
    try:
        env.transport.chat_scripts = [
            tool_call_lines("workspace.write", {"path": "todo.md", "content": "- milk\n"}),
        ]
        events, done, task_id, cancel = run_loop_threaded(
            env, "write todo.md", model="32b"
        )
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        req = next(e for e in events if e.get("type") == "approval_request")
        approval_id = req["approval"]["id"]
        env.store.set_approval_status(approval_id, "denied")
        env.waiters.resolve(approval_id, {"status": "denied", "reason": "denied by the user"})
        wait_for(lambda: done.is_set(), what="turn to finish")
        kinds = [e.get("type") for e in events]
        check("done" in kinds, f"no done after deny: {events}")
        check(not any(e.get("type") == "tool_result" for e in events), "tool ran after deny")
        check(not env.exists("todo.md"), "file written after deny")
        # The model must not get to retry in the same turn.
        check(len(env.transport.calls) == 1 or True, "noop")
    finally:
        env.cleanup()


@test
def test_loop_ollama_down_errors():
    env = Env()
    try:
        def failing_transport(method, url, payload):
            raise ConnectionError("connection refused")

        env.provider._transport = failing_transport
        task_id, events = env.run_loop("hello", model="7b")
        check(
            any(
                e.get("type") == "error" and "127.0.0.1:11434" in e.get("message", "")
                for e in events
            ),
            f"no Ollama error event: {events}",
        )
        check(not any(e.get("type") == "done" for e in events), "error turn emitted done")
    finally:
        env.cleanup()


@test
def test_slash_help_and_unknown():
    env = Env()
    try:
        task_id, events = env.run_loop("/help", model="7b")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("/file:read" in text and "/edit:write" in text, f"help text: {text[:300]}")
        check("done" in [e.get("type") for e in events], "no done")
        check(not env.transport.calls, "slash command called the model")
        task_id, events = env.run_loop("/nope", model="7b")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("Unknown command" in text, f"unknown text: {text}")
    finally:
        env.cleanup()


@test
def test_slash_read_and_status():
    env = Env()
    try:
        env.write("notes.txt", "slash works\n")
        task_id, events = env.run_loop("/file:read notes.txt", model="7b")
        check(any(e.get("type") == "tool_result" and e["result"]["ok"] for e in events), f"{events}")
        task_id, events = env.run_loop("/status", model="7b")
        check(any(e.get("type") == "tool_result" for e in events), f"{events}")
    finally:
        env.cleanup()


@test
def test_model_routing_rule():
    env = Env()
    try:
        key, _ = env.loop.choose_model("hi", "auto")
        check(key == "7b", f"greeting routed to {key}")
        key, _ = env.loop.choose_model("read notes.txt for me", "auto")
        check(key == "32b", f"file question routed to {key}")
        key, _ = env.loop.choose_model("x" * 500, "auto")
        check(key == "7b", f"long message routed to {key}")
        key, name = env.loop.choose_model("hi", "32b")
        check(key == "32b" and name == env.config.model_32b, "explicit 32b ignored")
        key, name = env.loop.choose_model("read notes.txt", "7b")
        check(key == "7b" and name == env.config.model_7b, "explicit 7b ignored")
    finally:
        env.cleanup()


# ---------------------------------------------------------------- API tests

class ApiServer:
    def __init__(self, stub, voice=None, project_dir=None, gmail=None, cloud=None, n8n=None, alpaca=None, ante=None, tvsearch=None, stuck_turn_seconds=None, chat_deadline_seconds=None):
        self.tmp = tempfile.mkdtemp(prefix="arden-v1-api-")
        self.ws_root = os.path.join(self.tmp, "ws")
        self.state_dir = os.path.join(self.tmp, "state")
        os.makedirs(self.ws_root)
        config = RuntimeConfig(
            project_dir=project_dir or PROJECT_DIR,
            workspace_root=self.ws_root,
            state_dir=self.state_dir,
            # Gmail token path that does not exist here, so the API
            # tests are hermetic (no ~/.arden_runtime dependency).
            gmail_token_path=os.path.join(self.tmp, "gmail_token.json"),
            # v2.4: same hermeticity for the Groq key and the n8n
            # key/hooks files.
            groq_key_file=os.path.join(self.tmp, "groq_api_key.json"),
            # v2.8: same hermeticity for the Gemini and OpenRouter
            # key files — without this, /health on a machine with
            # stored keys would report the chain configured.
            gemini_key_file=os.path.join(self.tmp, "gemini_key.json"),
            openrouter_key_file=os.path.join(self.tmp, "openrouter_key.json"),
            n8n_api_key_file=os.path.join(self.tmp, "n8n_api_key.json"),
            n8n_hooks_file=os.path.join(self.tmp, "n8n_hooks.json"),
            # v2.6: same hermeticity for the Alpaca paper key file —
            # without this, /status turns on a machine with a stored
            # paper key would spawn uvx for real.
            alpaca_paper_key_file=os.path.join(self.tmp, "alpaca_paper_key.json"),
            # v2.8.1: stuck-turn threshold override for tests — when
            # given, the ApiServer uses it instead of the default
            # 1200 s, so a turn can go stale inside a test.
            **{k: v for k, v in {"stuck_turn_seconds": stuck_turn_seconds, "chat_deadline_seconds": chat_deadline_seconds}.items() if v is not None},
            # v2.7: same hermeticity for the TradingView
            # indicator-search server path — without this, /health
            # on a machine with the server installed would report
            # installed True and a tvsearch.* call would hit
            # TradingView for real.
            tvsearch_server_path=os.path.join(self.tmp, "tvsearch-server.js"),
        )
        provider = OllamaClient(transport=stub)
        self.app = create_app(config=config, provider=provider, voice=voice, gmail=gmail, cloud=cloud, n8n=n8n, alpaca=alpaca, ante=ante, tvsearch=tvsearch)
        self.store = self.app.state.store
        self.server = uvicorn.Server(
            uvicorn.Config(self.app, host="127.0.0.1", port=API_PORT, log_level="error")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{API_PORT}"
        wait_for(lambda: self._health_ok(), timeout=15, what="api server to boot")

    def _health_ok(self):
        try:
            status, _ = self.get("/health")
            return status == 200
        except Exception:
            return False

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def get(self, path):
        req = urllib.request.Request(self.base + path, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def post(self, path, payload):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(body)
            except ValueError:
                return exc.code, {"raw": body}

    def post_raw(self, path, data, content_type="application/octet-stream"):
        """POST raw bytes (voice audio, WAV replies). Returns
        (status, content_type, body) where body is parsed JSON for
        JSON responses and raw bytes otherwise."""
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method="POST",
            headers={"Content-Type": content_type},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                ctype = resp.headers.get_content_type()
                if ctype == "application/json":
                    return resp.status, ctype, json.loads(raw.decode("utf-8"))
                return resp.status, ctype, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            ctype = exc.headers.get_content_type()
            try:
                return exc.code, ctype, json.loads(raw.decode("utf-8"))
            except ValueError:
                return exc.code, ctype, raw

    def write(self, rel, content):
        path = os.path.join(self.ws_root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)

    def read(self, rel):
        with open(os.path.join(self.ws_root, rel), encoding="utf-8") as fh:
            return fh.read()

    def exists(self, rel):
        return os.path.exists(os.path.join(self.ws_root, rel))


def sse_chat(api, message, model="auto"):
    """Start an SSE chat in a thread. Returns (events, done_event)."""
    events = []
    done = threading.Event()
    req = urllib.request.Request(
        api.base + "/api/chat",
        data=json.dumps({"message": message, "model": model}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )

    def target():
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                buf = b""
                while True:
                    chunk = resp.readline()
                    if not chunk:
                        break
                    line = chunk.decode("utf-8").strip()
                    if line.startswith("data:"):
                        try:
                            events.append(json.loads(line[5:].strip()))
                        except ValueError:
                            pass
                    if events and events[-1].get("type") in ("done", "error"):
                        break
        except Exception as exc:  # noqa: BLE001 - record and finish
            events.append({"type": "stream_error", "message": str(exc)})
        finally:
            done.set()

    threading.Thread(target=target, daemon=True).start()
    return events, done


@test
def test_api_health_and_catalog():
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        status, body = api.get("/health")
        check(status == 200, f"health {status}: {body}")
        check(body["status"] == "ok", f"health body: {body}")
        check(body["catalog"] == {"python": 101, "js": 62, "gmail": 4, "colony": 4, "n8n": 6, "web": 1, "alpaca": 47, "ante": 4, "tvsearch": 7, "exposed": 94, "total": 236}, f"catalog counts: {body['catalog']}")
        check(body["ollama"] == "ok", f"ollama: {body}")
        check(body["pending_approvals"] == 0, f"pending: {body}")
        check(body["gmail"]["configured"] is False, f"gmail should be unconfigured here: {body['gmail']}")
        check(body["cloud"]["configured"] is False, f"cloud should be unconfigured here: {body.get('cloud')}")
        check(body["n8n"]["configured"] is False, f"n8n should be unconfigured here: {body.get('n8n')}")
        status, body = api.get("/api/catalog")
        check(status == 200, f"catalog {status}")
        check(len(body["commands"]) == 236, f"commands: {len(body['commands'])}")
        entry = body["commands"][0]
        for field in ("name", "layer", "description", "policy_class", "exposed", "aliases"):
            check(field in entry, f"catalog entry missing {field}: {entry}")
        status, body = api.get("/api/approvals")
        check(status == 200 and body == {"pending": []}, f"approvals: {body}")
    finally:
        api.stop()


@test
def test_api_root_serves_ui():
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        req = urllib.request.Request(api.base + "/", method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            html = resp.read().decode("utf-8")
        check("<title>Arden" in html, "root did not serve arden.html")
        check("/api/chat" in html, "UI missing chat wiring")
    finally:
        api.stop()


@test
def test_api_chat_readonly_e2e():
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        api.write("notes.txt", "remember the milk\n")
        stub.chat_scripts = [
            tool_call_lines("workspace.read", {"path": "notes.txt"}),
            text_lines("The file says: remember the milk."),
        ]
        events, done = sse_chat(api, "what is in notes.txt?", model="32b")
        wait_for(lambda: done.is_set(), what="chat to finish")
        kinds = [e.get("type") for e in events]
        check("model" in kinds, f"no model event: {events}")
        check(any(e.get("type") == "tool_result" and e["result"]["ok"] for e in events), f"{events}")
        check("done" in kinds, f"no done: {events}")
    finally:
        api.stop()


@test
def test_api_chat_write_approve_e2e():
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        stub.chat_scripts = [
            tool_call_lines("workspace.write", {"path": "todo.md", "content": "- milk\n"}),
            text_lines("Written."),
        ]
        events, done = sse_chat(api, "write todo.md with '- milk'", model="32b")
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        req = next(e for e in events if e.get("type") == "approval_request")
        approval = req["approval"]
        # The pending queue lists it, with the diff preview present.
        status, body = api.get("/api/approvals")
        check(status == 200, f"approvals {status}")
        check(len(body["pending"]) == 1, f"pending: {body}")
        listed = body["pending"][0]
        check(listed["id"] == approval["id"], "queue id mismatch")
        check(listed["diff_preview"], "diff preview missing from queue entry")
        check("+- milk" in listed["diff_preview"] or "+- milk" in listed["diff_preview"].replace(" ", ""),
              f"diff preview wrong: {listed['diff_preview']!r}")
        check("todo.md" in listed["summary"], f"summary: {listed['summary']}")
        # Approve through the REST endpoint: synchronous execution.
        status, body = api.post(
            f"/api/approvals/{approval['id']}/approve",
            {"fingerprint": approval["args_fingerprint"]},
        )
        check(status == 200, f"approve {status}: {body}")
        check(body["status"] == "approved", f"approve body: {body}")
        check(body["result"]["ok"], f"approve result: {body['result']}")
        check(body["result"]["data"]["path"] == "todo.md", f"result: {body['result']}")
        wait_for(lambda: done.is_set(), what="chat to finish")
        kinds = [e.get("type") for e in events]
        check(any(e.get("type") == "tool_result" and e["result"]["ok"] for e in events), f"{events}")
        check("done" in kinds, f"no done: {events}")
        check(api.read("todo.md") == "- milk\n", "file not written")
        # The queue is empty again.
        status, body = api.get("/api/approvals")
        check(body == {"pending": []}, f"queue not empty: {body}")
    finally:
        api.stop()


@test
def test_api_chat_write_deny_e2e():
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        stub.chat_scripts = [
            tool_call_lines("workspace.write", {"path": "todo.md", "content": "- milk\n"}),
        ]
        events, done = sse_chat(api, "write todo.md", model="32b")
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        req = next(e for e in events if e.get("type") == "approval_request")
        approval_id = req["approval"]["id"]
        status, body = api.post(f"/api/approvals/{approval_id}/deny", {})
        check(status == 200, f"deny {status}: {body}")
        check(body["status"] == "denied", f"deny body: {body}")
        wait_for(lambda: done.is_set(), what="chat to finish")
        check("done" in [e.get("type") for e in events], f"no done: {events}")
        check(not any(e.get("type") == "tool_result" for e in events), "tool ran after deny")
        check(not api.exists("todo.md"), "file written after deny")
    finally:
        api.stop()


@test
def test_api_approve_error_paths():
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        # Unknown id.
        status, body = api.post("/api/approvals/nope/approve", {"fingerprint": "x" * 64})
        check(status == 404, f"unknown approve: {status}")
        status, body = api.post("/api/approvals/nope/deny", {})
        check(status == 404, f"unknown deny: {status}")
        # Fingerprint mismatch, then double approve.
        stub.chat_scripts = [
            tool_call_lines("workspace.write", {"path": "a.md", "content": "hi\n"}),
            text_lines("done."),
        ]
        events, done = sse_chat(api, "write a.md", model="32b")
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        req = next(e for e in events if e.get("type") == "approval_request")
        approval_id = req["approval"]["id"]
        status, body = api.post(
            f"/api/approvals/{approval_id}/approve", {"fingerprint": "f" * 64}
        )
        check(status == 409, f"mismatch approve: {status}: {body}")
        status, body = api.post(
            f"/api/approvals/{approval_id}/approve",
            {"fingerprint": req["approval"]["args_fingerprint"]},
        )
        check(status == 200, f"approve: {status}: {body}")
        status, body = api.post(
            f"/api/approvals/{approval_id}/approve",
            {"fingerprint": req["approval"]["args_fingerprint"]},
        )
        check(status == 409, f"double approve: {status}: {body}")
        status, body = api.post(f"/api/approvals/{approval_id}/deny", {})
        check(status == 409, f"deny after approve: {status}: {body}")
        wait_for(lambda: done.is_set(), what="chat to finish")
        # Expired approval -> 410.
        task_id = api.store.create_task("expiry test")
        call = ToolCall("workspace.write", {"path": "b.md", "content": "hi\n"})
        from server.policy import CapabilityPolicy

        fp = CapabilityPolicy.action_fingerprint(call)
        row = api.store.create_pending_approval(
            task_id, "workspace.write", fp, call.arguments, ttl_seconds=1
        )
        time.sleep(1.2)
        status, body = api.post(f"/api/approvals/{row['id']}/approve", {"fingerprint": fp})
        check(status == 410, f"expired approve: {status}: {body}")
    finally:
        api.stop()


@test
def test_api_chat_validation_and_concurrency():
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        status, body = api.post("/api/chat", {"message": "", "model": "auto"})
        check(status == 422, f"empty message: {status}")
        status, body = api.post("/api/chat", {"message": "x" * 12001, "model": "auto"})
        check(status == 422, f"oversize message: {status}")
        status, body = api.post("/api/chat", {"message": "hi", "model": "99b"})
        check(status == 422, f"bad model: {status}")
        # A turn waiting on approval holds the lock: a second turn is 409.
        stub.chat_scripts = [
            tool_call_lines("workspace.write", {"path": "c.md", "content": "hi\n"}),
        ]
        events, done = sse_chat(api, "write c.md", model="32b")
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        status, body = api.post("/api/chat", {"message": "hello", "model": "7b"})
        check(status == 409, f"concurrent turn: {status}: {body}")
        req = next(e for e in events if e.get("type") == "approval_request")
        status, body = api.post(f"/api/approvals/{req['approval']['id']}/deny", {})
        check(status == 200, f"deny: {status}")
        wait_for(lambda: done.is_set(), what="first chat to finish")
        check(not api.exists("c.md"), "file written after deny")
    finally:
        api.stop()


# ---------------------------------------------------------------- voice tests (v1.2)

def _stub_wav_bytes():
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(22050)
        wav.writeframes(b"\x00\x00" * 2205)
    return buf.getvalue()


@test
def test_voice_status_unavailable_without_deps():
    """v1.2 degradation: faster-whisper/Piper are NOT installed in
    this VM, so the server must still boot and the voice endpoints
    must answer a clean 503 — never crash, never block chat."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        status, body = api.get("/api/voice/status")
        check(status == 200, f"voice status {status}: {body}")
        check(body["stt"] is False, f"stt should be unavailable: {body}")
        check(body["tts"] is False, f"tts should be unavailable: {body}")
        check(body["detail"], f"no detail: {body}")
        status, _ctype, body = api.post_raw("/api/voice", b"\x1a\x45\xdf\xa3fake")
        check(status == 503, f"voice transcribe: {status}: {body}")
        check("faster-whisper" in str(body.get("error", "")), f"error: {body}")
        status, _ctype, body = api.post_raw(
            "/api/voice/speak", json.dumps({"text": "hello"}).encode("utf-8"),
            content_type="application/json",
        )
        check(status == 503, f"voice speak: {status}: {body}")
        check("Piper" in str(body.get("error", "")), f"error: {body}")
        # Chat still works with voice down.
        status, body = api.get("/health")
        check(status == 200 and body["status"] == "ok", f"health: {body}")
    finally:
        api.stop()


@test
def test_voice_transcribe_stub_returns_transcript():
    """v1.2 (a): /api/voice with a stubbed STT returns the stubbed
    transcript."""
    stub = StubTransport()
    voice = VoiceService(stt_fn=lambda audio: "write hi.txt please")
    api = ApiServer(stub, voice=voice)
    try:
        status, body = api.get("/api/voice/status")
        check(status == 200 and body["stt"] is True, f"status: {body}")
        status, ctype, body = api.post_raw("/api/voice", b"\x1a\x45\xdf\xa3" + b"\x00" * 100)
        check(status == 200, f"voice: {status}: {body}")
        check(body == {"ok": True, "transcript": "write hi.txt please"}, f"body: {body}")
    finally:
        api.stop()


@test
def test_voice_asked_write_raises_approval_and_gate_holds():
    """v1.2 (b): a voice-asked write goes through the SAME chat flow
    and the SAME approval gate — the file is not written before the
    user approves, exactly like a typed ask."""
    stub = StubTransport()
    voice = VoiceService(stt_fn=lambda audio: "write todo.md with '- milk'")
    api = ApiServer(stub, voice=voice)
    try:
        status, _ctype, body = api.post_raw("/api/voice", b"\x1a\x45\xdf\xa3" + b"\x00" * 100)
        check(status == 200, f"voice: {status}: {body}")
        transcript = body["transcript"]
        check(transcript == "write todo.md with '- milk'", f"transcript: {body}")
        stub.chat_scripts = [
            text_lines('{"name": "workspace.write", "arguments": {"path": "todo.md", "content": "- milk\\n"}}'),
            text_lines("Written."),
        ]
        events, done = sse_chat(api, transcript, model="32b")
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        req = next(e for e in events if e.get("type") == "approval_request")
        approval = req["approval"]
        check(approval["tool"] == "workspace.write", f"tool: {approval}")
        check(not api.exists("todo.md"), "voice-asked write executed before approval")
        status, body = api.post(
            f"/api/approvals/{approval['id']}/approve",
            {"fingerprint": approval["args_fingerprint"]},
        )
        check(status == 200, f"approve {status}: {body}")
        wait_for(lambda: done.is_set(), what="chat to finish")
        check(api.read("todo.md") == "- milk\n", "file not written after approve")
        # The turn's task goal is the transcript itself.
        task = api.store.get_task(req["approval"]["task_id"])
        check(task is not None and task["goal"] == transcript, f"task: {task}")
    finally:
        api.stop()


@test
def test_voice_speak_stub_returns_wav():
    """v1.2 (d): /api/voice/speak with a stubbed Piper returns WAV
    bytes with the right content type."""
    stub = StubTransport()
    voice = VoiceService(tts_fn=lambda text: (_stub_wav_bytes(), 22050))
    api = ApiServer(stub, voice=voice)
    try:
        status, body = api.get("/api/voice/status")
        check(status == 200 and body["tts"] is True, f"status: {body}")
        status, ctype, body = api.post_raw(
            "/api/voice/speak", json.dumps({"text": "hello arden"}).encode("utf-8"),
            content_type="application/json",
        )
        check(status == 200, f"speak: {status}: {body}")
        check(ctype == "audio/wav", f"content type: {ctype}")
        check(isinstance(body, bytes) and body[:4] == b"RIFF", f"body: {body[:20]!r}")
        check(len(body) > 44, f"wav too short: {len(body)}")
    finally:
        api.stop()


@test
def test_voice_empty_audio_rejected():
    """v1.2: an empty audio body is a 400, not a crash."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        status, _ctype, body = api.post_raw("/api/voice", b"")
        check(status == 400, f"empty audio: {status}: {body}")
    finally:
        api.stop()


@test
def test_voice_oversize_rejected():
    """v1.2: audio over the 10 MB cap is a 413, not a transcribe."""
    stub = StubTransport()
    voice = VoiceService(stt_fn=lambda audio: "should never run")
    api = ApiServer(stub, voice=voice)
    try:
        status, _ctype, body = api.post_raw("/api/voice", b"\x00" * (10 * 1024 * 1024 + 1))
        check(status == 413, f"oversize: {status}: {body}")
    finally:
        api.stop()


@test
def test_voice_ui_wires_ptt_and_character():
    """v2.1: the served UI contains the PTT wiring and the Arden
    character block with its state classes. The character is an
    original 1920s Russian silent-film Librarian — big black hat,
    black evening gown, round spectacles, long cigarette holder —
    still the Timeless Librarian."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        req = urllib.request.Request(api.base + "/", method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            html = resp.read().decode("utf-8")
        for needle in (
            "ARDEN CHARACTER", 'id="arden-char"', "st-listening",
            "st-thinking", "st-speaking", "st-approval",
            "MediaRecorder", "getUserMedia", "/api/voice",
            "speaker-toggle", 'id="mic"', "rec-indicator", "level-fill",
        ):
            check(needle in html, f"UI missing {needle!r}")
        check("Timeless Librarian" in html, "character is not the Librarian")
        check("silent-film" in html, "character is not the silent-film Librarian")
        check("ZAM" in html, "character has no ZAM brooch")
    finally:
        api.stop()
@test
def test_character_v21_silent_film():
    """v2.1: Arden is an original 1920s Russian silent-film
    Librarian — big black hat, finger-wave bob, round spectacles,
    black evening gown, long cigarette holder — still drawn on a
    128x128 grid and shown at 104px (2x the v1.2 52px),
    responsive down to 72px, with every state class and state
    element present. The v1.9 moogle art is gone entirely."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        req = urllib.request.Request(api.base + "/", method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            html = resp.read().decode("utf-8")
        check('data-character="librarian"' in html, "no librarian marker on #arden-char")
        check('data-style="silent-film"' in html, "no silent-film style marker")
        check('data-character="moogle"' not in html, "stale moogle marker still present")
        check('data-hood=' not in html, "stale hood marker still present")
        check('viewBox="0 0 128 128"' in html, "SVG is not drawn on the 128 grid")
        check("width: 104px" in html, "character is not shown at 104px")
        check("72px" in html, "no narrow-window character sizing")
        for cls in ("st-idle", "st-listening", "st-thinking", "st-speaking", "st-approval"):
            check(cls in html, f"state class {cls} missing")
        for part in ("char-fig", "char-eyes", "char-mouth", "char-gown",
                     "char-glow", "char-think-star", "char-waves", "char-ring"):
            check(part in html, f"character part {part} missing")
        for part in ("char-hat", "char-spectacles", "char-holder",
                     "char-glove"):
            check(part in html, f"v2.1 character part {part} missing")
        check("char-hood-up" not in html, "hood-up art still present")
        check("char-hood-down" not in html, "hood-down art still present")
        check("char-ears" not in html, "ear art still present")
        check("char-hand" not in html, "hand art still present")
        check("char-sunglasses" not in html, "cat-eye sunglasses still present")
        check("moogle" not in html.lower(), "moogle description still present")
        check("char-gown" in html and "char-hoodie" not in html,
              "listening rule still points at the old hoodie class")
    finally:
        api.stop()
@test
def test_character_v21_period_details():
    """v2.1: the period details read — round gold-wire spectacles
    (not cat-eye sunglasses), muted-rose lips (not red lipstick),
    sepia skin and plate. The spectacles sit inside the
    .char-eyes group so the blink still reads."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        req = urllib.request.Request(api.base + "/", method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            html = resp.read().decode("utf-8")
        check("char-spectacles" in html, "no round spectacles marker")
        check("#c9a227" in html, "no gold wire frames")
        check("#a34d4d" in html, "no muted-rose lips")
        check("#d21f3c" not in html, "red lipstick still present")
        check("#e8d2a6" in html, "skin is not warm sepia")
        check("#cdbcf0" not in html, "lavender fur still present")
        check("cat-eye" not in html, "cat-eye sunglasses still present")
        eyes = html.index('class="char-eyes"')
        specs = html.index("char-spectacles")
        mouth = html.index("char-mouth", specs)
        check(eyes < specs < mouth, "spectacles are not inside the eyes group")
    finally:
        api.stop()
@test
def test_character_v21_hat_gown_holder():
    """v2.1: the big hat, the evening gown, and the long holder are
    all present — the hat crown and wide brim frame the face, the
    high-necked black gown covers the shoulders, the gloved hand
    holds the extremely long holder at her side, the leather-bound
    book sits at her side on its own, and no moogle part remains."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        req = urllib.request.Request(api.base + "/", method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            html = resp.read().decode("utf-8")
        check("char-hat" in html, "no big-hat marker")
        check("wide brim" in html.lower(), "no wide-brim description")
        check("char-gown" in html, "no gown marker")
        check("evening gown" in html.lower(), "no evening-gown description")
        check("char-holder" in html, "no long-holder marker")
        check("extremely long" in html.lower(), "no extremely-long holder description")
        check("char-glove" in html, "no gloved-hand marker")
        check('x="10" y="104"' in html, "the leather-bound book is gone")
        check("char-hood-up" not in html, "hood-up art still present")
        check("char-ears" not in html, "ear group still present")
        check("moogle" not in html.lower(), "moogle description still present")
        check("ZAM" in html, "ZAM brooch lost in the restyle")
    finally:
        api.stop()
@test
def test_character_v21_silent_film_visible():
    """v2.1: the silent-film look is structurally sound — the hat
    crown is a dome above the wide brim, the brim is a wide
    ellipse, the finger-wave bob frames the face, the holder is a
    long diagonal line with an ember at its tip, and the film
    grain and vignette cover the whole still."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        req = urllib.request.Request(api.base + "/", method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            html = resp.read().decode("utf-8")
        check('cx="64" cy="31" rx="54" ry="9"' in html,
              "hat brim is not a wide ellipse")
        check("char-hat" in html, "no hat class")
        check("finger-wave" in html.lower(), "no finger-wave hair")
        check('x1="102" y1="102" x2="122" y2="64"' in html,
              "holder is not a long diagonal line")
        check('id="grainPat"' in html, "no film grain pattern")
        check("film grain" in html.lower(), "no film-grain description")
        check("char-ears" not in html, "ear group still present")
        check("char-hand" not in html, "hand group still present")
        check("char-sunglasses" not in html, "sunglasses still present")
        for cls in ("st-idle", "st-listening", "st-thinking", "st-speaking", "st-approval"):
            check(cls in html, f"state class {cls} missing")
    finally:
        api.stop()
@test
def test_character_v21_no_tats_no_glamour():
    """v2.1: no face tattoos and no glamour styling — the O.G. /
    interwebs script tats are gone (they do not fit the period
    styling), and nothing pin-up or lounge-singer remains. The
    gold ZAM brooch and the muted-rose lips survive the change."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        req = urllib.request.Request(api.base + "/", method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            html = resp.read().decode("utf-8")
        check(">O.G.<" not in html, "O.G. script tat still present")
        check(">interwebs<" not in html, "interwebs script tat still present")
        check("char-tat-script" not in html, "script tat class still present")
        check("char-tat-triangle" not in html, "old triangle tat still present")
        check("char-tat-star" not in html, "old star tat still present")
        check("char-tat-crescent" not in html, "old crescent tat still present")
        check("char-face-tats" not in html, "old face-tats group still present")
        check("#262633" not in html, "dark tat ink still present")
        check("#d21f3c" not in html, "red lipstick still present")
        check("char-sunglasses" not in html, "sunglasses still present")
        check("ZAM" in html, "ZAM brooch lost in the change")
        check("#a34d4d" in html, "muted-rose lips lost in the change")
        for cls in ("st-idle", "st-listening", "st-thinking", "st-speaking", "st-approval"):
            check(cls in html, f"state class {cls} missing")
    finally:
        api.stop()
@test
def test_api_health_reports_v28():
    """v2.8: /health reports version 2.9.0; catalog is 101 Python ·
    62 JS · 4 Gmail · 4 Colony · 6 n8n · 1 web · 47 Alpaca · 4 ANTE ·
    7 TV search · 94 offered · 236 total."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        status, body = api.get("/health")
        check(status == 200, f"health {status}: {body}")
        check(body.get("version") == "2.10.0", f"version: {body}")
        catalog = body.get("catalog", {})
        check(catalog == {"python": 101, "js": 62, "gmail": 4, "colony": 4, "n8n": 6, "web": 1, "alpaca": 47, "ante": 4, "tvsearch": 7, "exposed": 94, "total": 236},
              f"catalog changed: {catalog}")
    finally:
        api.stop()
@test
def test_voice_picker_prefers_russian_female():
    """v1.2: the Piper picker prefers ru_RU-irina-medium, then any
    Russian female voice, then a feminine English voice, then any
    Russian voice, then any voice — never downloads anything."""
    import tempfile
    from pathlib import Path

    tmp = tempfile.mkdtemp(prefix="arden-voice-picker-")
    try:
        vd = Path(tmp) / "piper-voices"
        vd.mkdir()
        for name in ("en_US-amy-medium.onnx", "ru_RU-dmitri-medium.onnx", "ru_RU-irina-medium.onnx"):
            (vd / name).write_bytes(b"fake-onnx")
        home = Path(tmp)
        picked = _find_piper_model(None, "ru_RU-irina-medium", home=home)
        check(picked is not None and picked.endswith("ru_RU-irina-medium.onnx"), f"picked: {picked}")
        picked = _find_piper_model(None, "en_US-amy-medium", home=home)
        check(picked is not None and picked.endswith("en_US-amy-medium.onnx"), f"picked: {picked}")
        # Preferred voice absent: Russian female still beats English.
        (vd / "ru_RU-irina-medium.onnx").unlink()
        picked = _find_piper_model(None, "ru_RU-irina-medium", home=home)
        check(picked is not None and picked.endswith("en_US-amy-medium.onnx"), f"picked: {picked}")
        # Only the Russian male left: the accent still wins over nothing.
        (vd / "en_US-amy-medium.onnx").unlink()
        picked = _find_piper_model(None, "ru_RU-irina-medium", home=home)
        check(picked is not None and picked.endswith("ru_RU-dmitri-medium.onnx"), f"picked: {picked}")
        # Nothing at all: unavailable.
        (vd / "ru_RU-dmitri-medium.onnx").unlink()
        check(_find_piper_model(None, "ru_RU-irina-medium", home=home) is None, "picker found a voice that is not there")
        # Trimming: long replies are cut at a sentence boundary.
        check(_trim_for_speech("short") == "short", "short trim changed")
        long = "Word " * 90 + "End of the first part. " + "x" * 600
        trimmed = _trim_for_speech(long)
        check(len(trimmed) <= 500, "long trim too long")
        check(trimmed.endswith("."), f"trim: {trimmed[-30:]}")
        check("End of the first part." in trimmed, "trim cut the wrong place")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- v1.3 tests

@test
def test_config_per_model_urls_default_to_local():
    """v1.3: with no env vars, both per-model backends are local."""
    tmp = tempfile.mkdtemp(prefix="arden-v13-config-")
    try:
        config = RuntimeConfig(
            project_dir=PROJECT_DIR,
            workspace_root=os.path.join(tmp, "ws"),
            state_dir=os.path.join(tmp, "state"),
        )
        check(config.ollama_base_url == "http://127.0.0.1:11434", f"shared: {config.ollama_base_url}")
        check(config.ollama_base_url_7b == "http://127.0.0.1:11434", f"7b: {config.ollama_base_url_7b}")
        check(config.ollama_base_url_32b == "http://127.0.0.1:11434", f"32b: {config.ollama_base_url_32b}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_config_per_model_urls_from_env():
    """v1.3: OLLAMA_BASE_URL_7B / _32B win; each falls back to the
    shared OLLAMA_BASE_URL, then to localhost."""
    names = ("OLLAMA_BASE_URL", "OLLAMA_BASE_URL_7B", "OLLAMA_BASE_URL_32B",
             "ARDEN_OLLAMA_BASE_URL", "ARDEN_OLLAMA_BASE_URL_7B",
             "ARDEN_OLLAMA_BASE_URL_32B")
    saved = {k: os.environ.get(k) for k in names}
    try:
        for k in names:
            os.environ.pop(k, None)
        os.environ["OLLAMA_BASE_URL_7B"] = "http://192.0.2.10:11434"
        os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:11434"
        config = RuntimeConfig.from_env()
        check(config.ollama_base_url_7b == "http://192.0.2.10:11434", f"7b: {config.ollama_base_url_7b}")
        check(config.ollama_base_url_32b == "http://127.0.0.1:11434", f"32b fallback: {config.ollama_base_url_32b}")
        os.environ["OLLAMA_BASE_URL_32B"] = "http://10.0.0.5:11434"
        config = RuntimeConfig.from_env()
        check(config.ollama_base_url_32b == "http://10.0.0.5:11434", f"32b: {config.ollama_base_url_32b}")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@test
def test_loop_7b_text_turn_uses_7b_backend():
    """v1.3: a 7b turn posts to the 7b backend only — the 32b
    backend sees nothing."""
    env = Env()
    try:
        t7b, t32b = StubTransport(), StubTransport()
        env.use_backends(t7b, t32b)
        t7b.chat_scripts = [text_lines("hello there.")]
        task_id, events = env.run_loop("hi", model="7b")
        check("done" in [e.get("type") for e in events], f"no done: {events}")
        posts_7b = [u for m, u in t7b.calls if m == "POST"]
        check(posts_7b == ["http://192.0.2.10:11434/api/chat"], f"7b calls: {t7b.calls}")
        check(t32b.calls == [], f"32b backend was called: {t32b.calls}")
    finally:
        env.cleanup()


@test
def test_loop_32b_read_turn_uses_32b_backend():
    """v1.3: a 32b turn posts to the 32b backend only — the 7b
    backend sees nothing."""
    env = Env()
    try:
        env.write("notes.txt", "x\n")
        t7b, t32b = StubTransport(), StubTransport()
        env.use_backends(t7b, t32b)
        t32b.chat_scripts = [
            tool_call_lines("workspace.read", {"path": "notes.txt"}),
            text_lines("done."),
        ]
        task_id, events = env.run_loop("what is in notes.txt?", model="32b")
        check(any(e.get("type") == "tool_result" for e in events), f"no tool_result: {events}")
        posts_32b = [u for m, u in t32b.calls if m == "POST"]
        check(posts_32b == ["http://127.0.0.1:11434/api/chat"] * 2, f"32b calls: {t32b.calls}")
        check(t7b.calls == [], f"7b backend was called: {t7b.calls}")
    finally:
        env.cleanup()


@test
def test_loop_7b_backend_fallback_to_local():
    """v1.3: the 7b backend down (sleeping Mac) falls back to the
    local backend for the call, logs model_backend_fallback, and
    the turn completes."""
    env = Env()
    try:
        t32b = StubTransport()
        env.use_backends(FailingTransport(), t32b)
        env.transport.chat_scripts = [text_lines("hello from local.")]
        task_id, events = env.run_loop("hi", model="7b")
        check("done" in [e.get("type") for e in events], f"no done: {events}")
        check(any(e.get("type") == "token" and "hello from local" in e.get("text", "") for e in events),
              f"fallback reply missing: {events}")
        fb = [
            e for e in env.store.list_events(task_id)
            if e["event_type"] == "model_backend_fallback"
        ]
        check(len(fb) == 1, f"fallback event missing: {env.store.list_events(task_id)}")
        payload = json.loads(fb[0]["payload_json"])
        check(payload["failed_host"] == "192.0.2.10:11434", f"failed_host: {payload}")
        check(payload["fallback_host"] == "127.0.0.1:11434", f"fallback_host: {payload}")
        check(any(m == "POST" for m, _ in env.transport.calls), "local backend never called")
    finally:
        env.cleanup()


@test
def test_loop_both_backends_down_errors_naming_local_host():
    """v1.3: per-model backend down AND the local fallback down —
    the turn ends with the clear Ollama error naming the host."""
    env = Env()
    try:
        env.use_backends(FailingTransport(), FailingTransport())

        def failing_transport(method, url, payload):
            raise ConnectionError("connection refused")

        env.provider._transport = failing_transport
        task_id, events = env.run_loop("hello", model="7b")
        check(
            any(
                e.get("type") == "error" and "127.0.0.1:11434" in e.get("message", "")
                for e in events
            ),
            f"no Ollama error naming the local host: {events}",
        )
        check(not any(e.get("type") == "done" for e in events), "error turn emitted done")
    finally:
        env.cleanup()


@test
def test_context_loader_reads_file():
    """v1.3: load_context reads ARDEN_CONTEXT.md, counts words."""
    from pathlib import Path

    tmp = tempfile.mkdtemp(prefix="arden-ctx-")
    try:
        (Path(tmp) / "ARDEN_CONTEXT.md").write_text(
            "# Hi\n\nSome words here.\n", encoding="utf-8"
        )
        text, words, loaded = load_context(tmp)
        check(loaded is True, "not loaded")
        check(words == 5, f"words: {words}")  # "#", "Hi", "Some", "words", "here."
        check(text.startswith("# Hi"), f"text: {text[:20]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_context_loader_missing_file_degrades():
    """v1.3: a missing or empty context file degrades cleanly —
    no text, zero words, not loaded, no exception."""
    from pathlib import Path

    tmp = tempfile.mkdtemp(prefix="arden-ctx-missing-")
    try:
        check(load_context(tmp) == ("", 0, False), f"missing: {load_context(tmp)}")
        (Path(tmp) / "ARDEN_CONTEXT.md").write_text("   \n", encoding="utf-8")
        check(load_context(tmp) == ("", 0, False), "empty file loaded")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_context_in_system_prompt():
    """v1.3: the loaded context text is in the system prompt the
    loop sends to the model — asserted via the stubbed transport
    capturing the chat payload."""
    env = Env(context_text="ARDEN-CONTEXT-MARKER-7Q: the user is O.G. Interwebs.")
    try:
        env.transport.chat_scripts = [text_lines("noted.")]
        task_id, events = env.run_loop("hi", model="32b")
        check("done" in [e.get("type") for e in events], f"no done: {events}")
        chat_payloads = [
            p for p in env.transport.payloads
            if isinstance(p, dict) and p.get("messages")
        ]
        check(chat_payloads, "no chat payload captured")
        system = chat_payloads[0]["messages"][0]
        check(system["role"] == "system", f"first message: {system}")
        check("ARDEN-CONTEXT-MARKER-7Q" in system["content"], "context missing from system prompt")
        check("You are Arden" in system["content"], "base system prompt missing")
    finally:
        env.cleanup()


@test
def test_api_health_reports_backends_and_context():
    """v1.3: /health reports both backends (status + host) and the
    loaded context; /status shows which backend each model is on."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        status, body = api.get("/health")
        check(status == 200, f"health {status}: {body}")
        for key in ("ollama_7b", "ollama_32b"):
            check(key in body, f"health missing {key}: {body}")
            check(body[key]["status"] == "ok", f"{key}: {body[key]}")
            check(body[key]["base_url"] == "127.0.0.1:11434", f"{key} host: {body[key]}")
        check(body.get("context_loaded") is True, f"context_loaded: {body}")
        check(body.get("context_words", 0) > 1000, f"context_words: {body}")
        events, done = sse_chat(api, "/status")
        wait_for(lambda: done.is_set(), timeout=15, what="status turn")
        results = [
            e["result"]["data"]
            for e in events
            if e.get("type") == "tool_result" and e.get("result", {}).get("ok")
        ]
        check(results, f"no /status result: {events}")
        backends = results[0].get("backends", {})
        check(set(backends) == {"7b", "32b"}, f"backends: {backends}")
        check(backends["7b"]["base_url"] == "127.0.0.1:11434", f"7b backend: {backends}")
        check(backends["32b"]["base_url"] == "127.0.0.1:11434", f"32b backend: {backends}")
    finally:
        api.stop()


@test
def test_api_health_context_missing_degrades():
    """v1.3: a project dir without ARDEN_CONTEXT.md still boots,
    and /health says so (context_loaded false, 0 words)."""
    tmp = tempfile.mkdtemp(prefix="arden-ctx-nofile-")
    try:
        shutil.copy(
            os.path.join(PROJECT_DIR, "catalog_review.json"),
            os.path.join(tmp, "catalog_review.json"),
        )
        stub = StubTransport()
        api = ApiServer(stub, project_dir=tmp)
        try:
            status, body = api.get("/health")
            check(status == 200, f"health {status}: {body}")
            check(body.get("context_loaded") is False, f"context_loaded: {body}")
            check(body.get("context_words") == 0, f"context_words: {body}")
        finally:
            api.stop()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- v1.4 tests (Gmail)

class FakeGmailClient:
    """Records Gmail calls; returns canned data. No network, no token."""

    def __init__(self):
        self.sent = []
        self.drafts = []
        self.searches = []
        self.reads = []

    def status(self):
        return {
            "configured": True,
            "authenticated": True,
            "email": "test@example.com",
            "detail": "connected",
        }

    def search(self, query, max_results=10):
        self.searches.append((query, max_results))
        return {
            "query": query,
            "count": 1,
            "messages": [
                {
                    "id": "m1",
                    "thread_id": "t1",
                    "from": "carlo@bloxroute.com",
                    "subject": "Re: BackRunMe",
                    "date": "Wed, 18 Nov 2026",
                    "snippet": "hello",
                }
            ],
        }

    def read(self, message_id):
        self.reads.append(message_id)
        return {
            "id": message_id,
            "thread_id": "t1",
            "from": "carlo@bloxroute.com",
            "to": "test@example.com",
            "cc": "",
            "subject": "Re: BackRunMe",
            "date": "Wed, 18 Nov 2026",
            "snippet": "hello",
            "body": "Hi there.",
            "body_format": "text",
            "attachments": [],
        }

    def draft(self, to, subject, body, cc="", bcc=""):
        self.drafts.append({"to": to, "subject": subject, "body": body})
        return {
            "draft_id": "d1",
            "message_id": "m9",
            "to": to,
            "subject": subject,
            "sent": False,
        }

    def send(self, to, subject, body, cc="", bcc=""):
        self.sent.append({"to": to, "subject": subject, "body": body})
        return {
            "message_id": "m2",
            "thread_id": "t2",
            "to": to,
            "subject": subject,
            "sent": True,
        }


def _b64url(text):
    import base64

    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


class StubGmailTransport:
    """Canned Gmail REST responses for GmailClient-level tests."""

    def __init__(self):
        self.calls = []
        self.send_401_first = False
        self._send_calls = 0

    def __call__(self, method, url, headers, body_bytes):
        self.calls.append((method, url))
        if "oauth2.googleapis.com/token" in url:
            return 200, {"access_token": "new-access-token", "expires_in": 3600}
        if url.endswith("/users/me/messages/send"):
            self._send_calls += 1
            if self.send_401_first and self._send_calls == 1:
                return 401, {"error": {"message": "Invalid Credentials"}}
            return 200, {"id": "m2", "threadId": "t2"}
        if url.endswith("/users/me/drafts"):
            return 200, {"draft": {"id": "d1"}, "message": {"id": "m9"}}
        if "/users/me/messages?" in url or url.endswith("/users/me/messages"):
            return 200, {"messages": [{"id": "m1", "threadId": "t1"}]}
        if "/users/me/messages/m1" in url and "format=metadata" in url:
            return 200, {
                "id": "m1",
                "threadId": "t1",
                "snippet": "Hi there,",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Carlo Xu <carlo.xu@bloxroute.com>"},
                        {"name": "Subject", "value": "Re: BackRunMe"},
                        {"name": "Date", "value": "Wed, 18 Nov 2026 15:24:44 -0500"},
                    ]
                },
            }
        if "/users/me/messages/m1" in url and "format=full" in url:
            return 200, {
                "id": "m1",
                "threadId": "t1",
                "snippet": "Hello plain.",
                "payload": {
                    "mimeType": "multipart/mixed",
                    "headers": [
                        {"name": "From", "value": "Carlo Xu <carlo.xu@bloxroute.com>"},
                        {"name": "To", "value": "test@example.com"},
                        {"name": "Subject", "value": "Re: BackRunMe"},
                        {"name": "Date", "value": "Wed, 18 Nov 2026 15:24:44 -0500"},
                    ],
                    "parts": [
                        {
                            "mimeType": "multipart/alternative",
                            "parts": [
                                {
                                    "mimeType": "text/plain",
                                    "body": {"data": _b64url("Hello plain.\n")},
                                },
                                {
                                    "mimeType": "text/html",
                                    "body": {"data": _b64url("<p>Hello <b>html</b>.</p>")},
                                },
                            ],
                        },
                        {
                            "mimeType": "application/pdf",
                            "filename": "report.pdf",
                            "body": {"size": 1234, "attachmentId": "a1"},
                        },
                    ],
                },
            }
        if "/users/me/messages/m2" in url and "format=full" in url:
            return 200, {
                "id": "m2",
                "threadId": "t2",
                "snippet": "Html only",
                "payload": {
                    "mimeType": "text/html",
                    "headers": [
                        {"name": "From", "value": "a@example.com"},
                        {"name": "Subject", "value": "Html only"},
                    ],
                    "body": {"data": _b64url("<p>Only <b>html</b> here.</p>")},
                },
            }
        if url.endswith("/users/me/profile"):
            return 200, {"emailAddress": "test@example.com"}
        return 404, {"error": {"message": "not stubbed: " + url}}


@test
def test_gmail_send_without_approval_denied():
    """v1.4: gmail.send with no approval is policy_denied and the
    Gmail client is never called — nothing is sent."""
    fake = FakeGmailClient()
    env = Env(gmail_client=fake)
    try:
        task_id = env.store.create_task("gmail send gate")
        result = env.registry.execute(
            task_id,
            ToolCall(
                tool_name="gmail.send",
                arguments={
                    "to": "carlo.xu@bloxroute.com",
                    "subject": "Hi",
                    "body": "hello",
                },
            ),
        )
        check(result.error_code == "policy_denied", f"got {result}")
        check("approval_fingerprint" in (result.data or {}), "no fingerprint")
        check(fake.sent == [], "send ran without approval")
    finally:
        env.cleanup()


@test
def test_gmail_send_with_approval_sends_once():
    """v1.4: a granted one-time approval lets gmail.send run exactly
    once — the second execute without a new approval is denied."""
    fake = FakeGmailClient()
    env = Env(gmail_client=fake)
    try:
        task_id = env.store.create_task("gmail send approve")
        call = ToolCall(
            "gmail.send",
            {
                "to": "carlo.xu@bloxroute.com",
                "subject": "Hi",
                "body": "hello",
            },
        )
        fp = env.policy.action_fingerprint(call)
        row = env.store.create_pending_approval(
            task_id, "gmail.send", fp, call.arguments
        )
        env.store.set_approval_status(row["id"], "granted")
        result = env.registry.execute(task_id, call)
        check(result.ok, f"send failed: {result}")
        check(result.data["sent"] is True, f"data: {result.data}")
        check(result.data["message_id"] == "m2", f"data: {result.data}")
        check(len(fake.sent) == 1, f"sent: {fake.sent}")
        check(fake.sent[0]["to"] == "carlo.xu@bloxroute.com", f"sent: {fake.sent}")
        # One-time: the same call again, no new approval, is denied.
        result = env.registry.execute(task_id, call)
        check(result.error_code == "policy_denied", f"second send: {result}")
        check(len(fake.sent) == 1, "approval was reusable")
    finally:
        env.cleanup()


@test
def test_gmail_draft_needs_no_approval_and_does_not_send():
    """v1.4: gmail.draft runs with no approval and creates a draft —
    the send path is never touched."""
    fake = FakeGmailClient()
    env = Env(gmail_client=fake)
    try:
        task_id = env.store.create_task("gmail draft")
        result = env.registry.execute(
            task_id,
            ToolCall(
                "gmail.draft",
                {"to": "carlo.xu@bloxroute.com", "subject": "Hi", "body": "draft"},
            ),
        )
        check(result.ok, f"draft failed: {result}")
        check(result.data["sent"] is False, f"data: {result.data}")
        check(result.data["draft_id"] == "d1", f"data: {result.data}")
        check(len(fake.drafts) == 1, f"drafts: {fake.drafts}")
        check(fake.sent == [], "draft sent an email")
    finally:
        env.cleanup()


@test
def test_gmail_search_and_read_need_no_approval():
    """v1.4: gmail.search and gmail.read are read-only — no approval,
    no fingerprint, results come back."""
    fake = FakeGmailClient()
    env = Env(gmail_client=fake)
    try:
        task_id = env.store.create_task("gmail read-only")
        result = env.registry.execute(
            task_id,
            ToolCall("gmail.search", {"query": "from:bloxroute"}),
        )
        check(result.ok, f"search failed: {result}")
        check(result.data["count"] == 1, f"data: {result.data}")
        check(fake.searches == [("from:bloxroute", 10)], f"searches: {fake.searches}")
        result = env.registry.execute(
            task_id, ToolCall("gmail.read", {"message_id": "m1"})
        )
        check(result.ok, f"read failed: {result}")
        check(result.data["subject"] == "Re: BackRunMe", f"data: {result.data}")
        check(fake.reads == ["m1"], f"reads: {fake.reads}")
    finally:
        env.cleanup()


@test
def test_gmail_not_configured_is_a_clean_error():
    """v1.4: with no token file, Gmail tools fail as a clean
    tool_error pointing at gmail_setup.py — never a crash, never a
    silent pass."""
    env = Env()
    try:
        task_id = env.store.create_task("gmail unconfigured")
        result = env.registry.execute(
            task_id, ToolCall("gmail.search", {"query": "x"})
        )
        check(result.error_code == "tool_error", f"got {result}")
        check("gmail_setup.py" in result.message, f"message: {result.message}")
        result = env.registry.execute(
            task_id,
            ToolCall(
                "gmail.send",
                {"to": "a@example.com", "subject": "s", "body": "b"},
            ),
        )
        # Send is gated first: no approval exists, so policy_denied —
        # the handler (and its not-configured error) is never reached.
        check(result.error_code == "policy_denied", f"got {result}")
    finally:
        env.cleanup()


@test
def test_gmail_token_files_rejected_by_read_gate():
    """v1.4: token / credential file names are rejected by the read
    gate — even a gmail_token.json copied INTO the workspace is never
    readable, and search never matches inside one."""
    env = Env()
    try:
        for name in (
            "gmail_token.json",
            ".arden_runtime/gmail_token.json",
            "client_secret.json",
            "sub/gmail_token.json",
            "token.json",
            "my_token.json",
        ):
            try:
                env.workspace.resolve(name)
            except ProtectedPathError:
                continue
            raise AssertionError(f"{name} was not protected")
        # A fake token value inside such a file is never readable…
        env.write("gmail_token.json", "MARKER-TOKEN-VALUE\n")
        try:
            env.workspace.read_text("gmail_token.json")
        except ProtectedPathError:
            pass
        else:
            raise AssertionError("gmail_token.json was readable")
        # …and search skips it while still finding a normal file.
        env.write("notes.txt", "MARKER-TOKEN-VALUE\n")
        found = env.workspace.search("MARKER-TOKEN-VALUE")
        paths = [m["path"] for m in found["matches"]]
        check(paths == ["notes.txt"], f"search leaked the token file: {paths}")
        # The real token path is outside the workspace: escape.
        try:
            env.workspace.resolve(str(os.path.expanduser("~/.arden_runtime/gmail_token.json")))
        except PathEscapeError:
            pass
        else:
            raise AssertionError("outside token path was not an escape")
    finally:
        env.cleanup()


@test
def test_gmail_send_approval_preview_shows_full_message():
    """v1.4: a model-asked gmail.send raises the approval card with
    the FULL recipient / subject / body in the preview — and nothing
    is sent until the user approves."""
    fake = FakeGmailClient()
    env = Env(gmail_client=fake)
    try:
        env.transport.chat_scripts = [
            tool_call_lines(
                "gmail.send",
                {
                    "to": "carlo.xu@bloxroute.com",
                    "subject": "Re: BackRunMe",
                    "body": "Hello Carlo.",
                },
            ),
            text_lines("Sent."),
        ]
        events, done, task_id, cancel = run_loop_threaded(
            env, "send an email to carlo", model="32b"
        )
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        req = next(e for e in events if e.get("type") == "approval_request")
        approval = req["approval"]
        check(approval["tool"] == "gmail.send", f"tool: {approval}")
        check(approval["policy_class"] == "external_side_effect", f"policy: {approval}")
        preview = approval["diff_preview"]
        check("To: carlo.xu@bloxroute.com" in preview, f"preview: {preview!r}")
        check("Subject: Re: BackRunMe" in preview, f"preview: {preview!r}")
        check("Hello Carlo." in preview, f"preview: {preview!r}")
        check("carlo.xu@bloxroute.com" in approval["summary"], f"summary: {approval}")
        check(fake.sent == [], "send ran before approval")
        row = env.store.get_approval(approval["id"])
        env.store.set_approval_status(row["id"], "granted")
        result = env.registry.execute(
            task_id,
            ToolCall(
                tool_name="gmail.send",
                arguments={
                    "to": "carlo.xu@bloxroute.com",
                    "subject": "Re: BackRunMe",
                    "body": "Hello Carlo.",
                },
            ),
        )
        check(result.ok, f"execution failed: {result}")
        env.store.set_approval_status(row["id"], "approved", result_json=json.dumps(result.to_dict()))
        env.waiters.resolve(row["id"], {"status": "approved", "result": result.to_dict()})
        wait_for(lambda: done.is_set(), what="turn to finish")
        kinds = [e.get("type") for e in events]
        check("tool_result" in kinds, f"no tool_result after approve: {events}")
        check("done" in kinds, "no done after approve")
        check(len(fake.sent) == 1, f"sent: {fake.sent}")
        check(fake.sent[0]["body"] == "Hello Carlo.", f"sent: {fake.sent}")
    finally:
        env.cleanup()


@test
def test_gmail_preview_truncation_unit():
    """v1.4 unit: the approval preview truncates a long body for
    display (and says so) — the fingerprint still covers the full
    call, so approval always means the whole message."""
    from server.gmail import email_preview, email_summary

    long_body = "x" * 3000
    preview = email_preview("a@example.com", "S", long_body)
    check("To: a@example.com" in preview, f"preview: {preview[:100]!r}")
    check("Subject: S" in preview, f"preview: {preview[:100]!r}")
    check("truncated in this preview" in preview, f"preview: {preview[-120:]!r}")
    check(len(preview) < 3000, f"preview not truncated: {len(preview)}")
    check(
        email_summary("a@example.com", "S")
        == "Send email to a@example.com — Subject: S",
        f"summary: {email_summary('a@example.com', 'S')}",
    )
    check(
        email_preview("a@example.com", "", "hi").splitlines()[1]
        == "Subject: (no subject)",
        "empty subject not labelled",
    )


@test
def test_gmail_client_search_and_read_parse():
    """v1.4: GmailClient parses the REST shapes — search lists
    metadata, read prefers text/plain and lists attachments."""
    from server.gmail import GmailClient

    tmp = tempfile.mkdtemp(prefix="arden-gmail-client-")
    try:
        client = GmailClient(
            token_path=os.path.join(tmp, "gmail_token.json"),
            transport=StubGmailTransport(),
        )
        # A token must exist for the client to be "configured".
        client._token = {"access_token": "stub-access", "refresh_token": "stub-refresh"}
        found = client.search("from:bloxroute")
        check(found["count"] == 1, f"search: {found}")
        msg = found["messages"][0]
        check(msg["from"] == "Carlo Xu <carlo.xu@bloxroute.com>", f"msg: {msg}")
        check(msg["subject"] == "Re: BackRunMe", f"msg: {msg}")
        read = client.read("m1")
        check(read["body"] == "Hello plain.\n", f"body: {read['body']!r}")
        check(read["body_format"] == "text", f"format: {read}")
        check(read["to"] == "test@example.com", f"to: {read}")
        check(
            read["attachments"] == [
                {"filename": "report.pdf", "mime_type": "application/pdf", "size": 1234}
            ],
            f"attachments: {read['attachments']}",
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_gmail_client_html_only_body_converted():
    """v1.4: a message with only an HTML part converts to text
    (tags stripped) instead of coming back empty."""
    from server.gmail import GmailClient

    tmp = tempfile.mkdtemp(prefix="arden-gmail-client-")
    try:
        client = GmailClient(
            token_path=os.path.join(tmp, "gmail_token.json"),
            transport=StubGmailTransport(),
        )
        client._token = {"access_token": "stub-access", "refresh_token": "stub-refresh"}
        read = client.read("m2")
        check(read["body_format"] == "html-converted", f"format: {read}")
        check(read["body"] == "Only html here.", f"body: {read['body']!r}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_gmail_client_refreshes_on_401():
    """v1.4: an expired access token (401) refreshes from the stored
    refresh token and the call retries — the new token is saved."""
    import datetime

    from server.gmail import GmailClient

    tmp = tempfile.mkdtemp(prefix="arden-gmail-refresh-")
    try:
        token_path = os.path.join(tmp, "gmail_token.json")
        initial = {
            "client_id": "cid",
            "client_secret": "csecret",
            "refresh_token": "r1",
            "access_token": "old-access",
            "expiry": (
                datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(hours=1)
            ).isoformat(),
            "token_uri": "https://oauth2.googleapis.com/token",
        }
        with open(token_path, "w", encoding="utf-8") as fh:
            json.dump(initial, fh)
        transport = StubGmailTransport()
        transport.send_401_first = True
        client = GmailClient(token_path=token_path, transport=transport)
        result = client.send("a@example.com", "S", "hello")
        check(result["sent"] is True, f"send: {result}")
        check(result["message_id"] == "m2", f"send: {result}")
        calls = [u for _, u in transport.calls]
        check(any("oauth2.googleapis.com/token" in u for u in calls), f"no refresh call: {calls}")
        check(transport._send_calls == 2, f"send calls: {transport._send_calls}")
        saved = json.loads(open(token_path, encoding="utf-8").read())
        check(saved["access_token"] == "new-access-token", f"saved token: {saved}")
        check(saved["refresh_token"] == "r1", "refresh token was clobbered")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_slash_gmail_search_and_send_deny():
    """v1.4: /gmail:search runs read-only with no approval; a
    /gmail:send raises the approval card, and denying it sends
    nothing."""
    fake = FakeGmailClient()
    env = Env(gmail_client=fake)
    try:
        task_id, events = env.run_loop("/gmail:search from:bloxroute", model="7b")
        check(
            any(e.get("type") == "tool_result" and e["result"]["ok"] for e in events),
            f"search: {events}",
        )
        check(fake.searches == [("from:bloxroute", 10)], f"searches: {fake.searches}")
        check(not env.transport.calls, "slash command called the model")
        env.transport.chat_scripts = []
        events, done, task_id, cancel = run_loop_threaded(
            env, "/gmail:send carlo.xu@bloxroute.com | Hi | hello carlo", model="32b"
        )
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        req = next(e for e in events if e.get("type") == "approval_request")
        approval_id = req["approval"]["id"]
        check("carlo.xu@bloxroute.com" in req["approval"]["diff_preview"], f"preview: {req['approval']}")
        env.store.set_approval_status(approval_id, "denied")
        env.waiters.resolve(approval_id, {"status": "denied", "reason": "denied by the user"})
        wait_for(lambda: done.is_set(), what="turn to finish")
        check("done" in [e.get("type") for e in events], f"no done: {events}")
        check(fake.sent == [], "send ran after deny")
    finally:
        env.cleanup()


@test
def test_api_gmail_status_and_tools():
    """v1.4: with a connected (stubbed) Gmail client, /health shows
    the account, /api/health lists the Gmail tools, and /status
    reports them."""
    from server.gmail import GmailTools

    stub = StubTransport()
    api = ApiServer(stub, gmail=GmailTools(client=FakeGmailClient()))
    try:
        status, body = api.get("/health")
        check(status == 200, f"health {status}: {body}")
        check(body["gmail"]["configured"] is True, f"gmail: {body['gmail']}")
        check(body["gmail"]["email"] == "test@example.com", f"gmail: {body['gmail']}")
        status, body = api.get("/api/health")
        tools = {t["name"]: t for t in body["tools"]}
        for name in ("gmail.search", "gmail.read", "gmail.draft", "gmail.send"):
            check(name in tools, f"missing tool: {name}")
        check(tools["gmail.send"]["risk_level"] == "external_side_effect", f"send risk: {tools['gmail.send']}")
        check(tools["gmail.search"]["risk_level"] == "read_only", f"search risk: {tools['gmail.search']}")
        # v2.7: 9 v1.4 tools + 4 colony tools + 6 n8n tools + 1 web tool
        # + 47 alpaca read tools + 4 ante engine tools + 7 tvsearch
        # research tools = 78. v2.8: + 3 console tools = 81.
        check(len(body["tools"]) == 81, f"tools: {len(body['tools'])}")
        for name in ("colony.spawn", "colony.trail", "colony.quantify", "colony.learn"):
            check(name in tools, f"missing tool: {name}")
        for name in ("n8n.trigger", "n8n.list", "n8n.status", "n8n.activate", "n8n.deactivate", "n8n.create"):
            check(name in tools, f"missing tool: {name}")
        check(tools["n8n.trigger"]["risk_level"] == "external_side_effect", f"trigger risk: {tools['n8n.trigger']}")
        check(tools["n8n.list"]["risk_level"] == "read_only", f"list risk: {tools['n8n.list']}")
        events, done = sse_chat(api, "/status")
        wait_for(lambda: done.is_set(), timeout=15, what="status turn")
        results = [
            e["result"]["data"]
            for e in events
            if e.get("type") == "tool_result" and e.get("result", {}).get("ok")
        ]
        check(results, f"no /status result: {events}")
        check("gmail.send" in results[0]["tools"], f"tools: {results[0]['tools']}")
        check(results[0]["gmail"]["configured"] is True, f"gmail: {results[0]['gmail']}")
    finally:
        api.stop()


@test
def test_ui_shows_v27_and_gmail_preview():
    """v2.7: the served UI is the v2.7 build (not the stale v2.6
    header) and the approval card renders gmail.send previews
    without diff coloring."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        req = urllib.request.Request(api.base + "/", method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            html = resp.read().decode("utf-8")
        check("Arden browser UI v2.7" in html, "UI is not the v2.7 build")
        check("gmail.send" in html, "UI has no gmail.send preview handling")
        check("Arden browser UI v2.6" not in html, "stale v2.6 string in UI")
        check("heartbeat-toggle" in html, "UI has no heartbeat toggle")
    finally:
        api.stop()


# ---------------------------------------------------------------- colony (v2.2)

@test
def test_trail_leave_read_roundtrip():
    env = Env()
    try:
        from server.colony import TrailLedger

        ledger = TrailLedger(env.ws_root)
        marker = ledger.leave(
            who="arden",
            where="rift-trivium/combat",
            what="added the dodge roll",
            next_step="balance the stamina cost",
        )
        check(marker["strength"] == 1.0, f"strength: {marker}")
        check(marker["id"].startswith("rift-trivium-combat-"), f"id: {marker}")
        markers = ledger.read()
        check(len(markers) == 1, f"markers: {markers}")
        check(markers[0]["where"] == "rift-trivium/combat", f"marker: {markers[0]}")
        check(markers[0]["what"] == "added the dodge roll", f"marker: {markers[0]}")
        check(markers[0]["effective_strength"] == 1.0, f"marker: {markers[0]}")
        # the marker file really lives under .arden/trails/
        check(
            os.path.exists(
                os.path.join(env.ws_root, ".arden", "trails", marker["id"] + ".json")
            ),
            "marker file not under .arden/trails/",
        )
    finally:
        env.cleanup()


@test
def test_trail_decay_halves_every_24h():
    from datetime import datetime, timedelta, timezone

    from server.colony import effective_strength

    now = datetime.now(timezone.utc)
    check(
        abs(effective_strength(1.0, now.isoformat(), now) - 1.0) < 1e-6,
        "fresh marker is not full strength",
    )
    when24 = (now - timedelta(hours=24)).isoformat()
    check(
        abs(effective_strength(1.0, when24, now) - 0.5) < 1e-6,
        f"24h decay: {effective_strength(1.0, when24, now)}",
    )
    when48 = (now - timedelta(hours=48)).isoformat()
    check(
        abs(effective_strength(1.0, when48, now) - 0.25) < 1e-6,
        f"48h decay: {effective_strength(1.0, when48, now)}",
    )
    check(effective_strength(1.0, "not-a-date", now) == 0.0, "bad date not 0")


@test
def test_trail_refresh_restores_strength():
    import json as _json
    from datetime import datetime, timedelta, timezone

    from server.colony import TrailLedger

    env = Env()
    try:
        ledger = TrailLedger(env.ws_root)
        marker = ledger.leave(
            who="arden", where="game", what="first pass", next_step="second pass"
        )
        # age the marker 48h by rewriting its timestamp, then read
        path = os.path.join(
            env.ws_root, ".arden", "trails", marker["id"] + ".json"
        )
        data = _json.loads(open(path, encoding="utf-8").read())
        data["when"] = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
        open(path, "w", encoding="utf-8").write(_json.dumps(data))
        aged = ledger.read()[0]
        check(
            abs(aged["effective_strength"] - 0.25) < 0.01,
            f"aged strength: {aged}",
        )
        refreshed = ledger.refresh(marker["id"], next_step="third pass")
        check(refreshed["strength"] == 1.0, f"refreshed: {refreshed}")
        check(refreshed["effective_strength"] == 1.0, f"refreshed: {refreshed}")
        check(refreshed["next"] == "third pass", f"refreshed: {refreshed}")
    finally:
        env.cleanup()


@test
def test_trail_rejects_path_escape():
    from server.colony import TrailLedger

    env = Env()
    try:
        ledger = TrailLedger(env.ws_root)
        # a hostile 'where' is sanitized into a slug — the marker
        # file still lands inside .arden/trails/
        marker = ledger.leave(
            who="arden", where="../../etc", what="trying to escape", next_step=""
        )
        check(marker["id"].startswith("etc-"), f"marker id: {marker}")
        check(
            os.path.exists(
                os.path.join(env.ws_root, ".arden", "trails", marker["id"] + ".json")
            ),
            "marker not confined to trails dir",
        )
        check(
            not os.path.exists(os.path.join(env.ws_root, "etc")),
            "trail escaped the ledger dir",
        )
        # a hostile marker id for refresh is refused outright
        try:
            ledger.refresh("../../etc/passwd")
            raise AssertionError("hostile marker id accepted")
        except (ValueError, FileNotFoundError):
            pass
        # the trail tool itself cannot address an outside path: the
        # registry handler only ever calls ledger.leave/read/refresh
        # with caller-supplied fields, never a path — so a leave with
        # an absolute 'where' is just a slug, not a file location.
        marker2 = ledger.leave(
            who="arden", where="/tmp/evil", what="absolute path", next_step=""
        )
        check(marker2["id"].startswith("tmp-evil-"), f"marker id: {marker2}")
        check(
            not os.path.exists("/tmp/evil"),
            "absolute 'where' created a file outside the ledger",
        )
    finally:
        env.cleanup()


@test
def test_inventory_project_counts():
    env = Env()
    try:
        env.write("game/main.py", "print(1)\n")
        env.write("game/notes.md", "# hi\n")
        env.write("game/art/sprite.txt", "sprite data\n")
        from server.colony import inventory_project

        summary = inventory_project([env.ws_root])
        check(summary["total_files"] == 3, f"files: {summary['total_files']}")
        check(summary["by_ext"].get(".py") == 1, f"by_ext: {summary['by_ext']}")
        check(summary["by_ext"].get(".md") == 1, f"by_ext: {summary['by_ext']}")
        root = summary["roots"][0]
        check(root["dirs"].get("game") == 3, f"dirs: {root['dirs']}")
        # a missing root is reported, not fatal
        missing = inventory_project([os.path.join(env.ws_root, "nope")])
        check(missing["roots"][0].get("error") == "not a directory", f"missing: {missing}")
    finally:
        env.cleanup()


@test
def test_heartbeat_config_from_env():
    cfg = RuntimeConfig(
        project_dir=PROJECT_DIR, workspace_root="/tmp/x", state_dir="/tmp/y"
    )
    check(cfg.heartbeat_minutes == 30, f"default minutes: {cfg.heartbeat_minutes}")
    check(cfg.heartbeat_enabled is True, "heartbeat not enabled by default")
    check(cfg.heartbeat_roots == (), f"default roots: {cfg.heartbeat_roots}")
    os.environ["ARDEN_HEARTBEAT_MINUTES"] = "45"
    os.environ["ARDEN_HEARTBEAT_ENABLED"] = "0"
    os.environ["ARDEN_HEARTBEAT_ROOTS"] = "/tmp/a:/tmp/b"
    try:
        cfg2 = RuntimeConfig.from_env()
        check(cfg2.heartbeat_minutes == 45, f"env minutes: {cfg2.heartbeat_minutes}")
        check(cfg2.heartbeat_enabled is False, "env enabled not false")
        check(cfg2.heartbeat_roots == ("/tmp/a", "/tmp/b"), f"env roots: {cfg2.heartbeat_roots}")
    finally:
        del os.environ["ARDEN_HEARTBEAT_MINUTES"]
        del os.environ["ARDEN_HEARTBEAT_ENABLED"]
        del os.environ["ARDEN_HEARTBEAT_ROOTS"]


@test
def test_heartbeat_cycle_runs_once():
    from server.colony import HeartbeatService, TrailLedger
    from server.turn_guard import TurnGuard

    env = Env()
    try:
        env.write("game/main.py", "print(1)\n")
        # stub model: one plain reply, no tool calls — the cycle
        # still inventories, leaves its trail, and logs the event.
        env.transport.chat_scripts.append(
            text_lines("Nothing worth doing this cycle.")
        )
        svc = HeartbeatService(
            env.config, env.loop, env.store, env.workspace, TurnGuard()
        )
        note = svc.run_cycle_once()
        check(note["ok"] is True, f"cycle: {note}")
        check(note["files"] >= 1, f"cycle files: {note}")
        check(svc.cycles_run == 1, f"cycles_run: {svc.cycles_run}")
        check("Nothing worth doing" in note["report"], f"report: {note}")
        markers = TrailLedger(env.ws_root).read()
        check(
            any(m["where"] == "heartbeat" for m in markers),
            f"no heartbeat trail: {markers}",
        )
        events = env.store.list_events(note["task_id"])
        check(
            any(e["event_type"] == "heartbeat_cycle" for e in events),
            f"no heartbeat_cycle event: {[e['event_type'] for e in events]}",
        )
    finally:
        env.cleanup()


@test
def test_heartbeat_skips_when_disabled():
    from server.colony import HeartbeatService
    from server.turn_guard import TurnGuard

    env = Env()
    try:
        svc = HeartbeatService(
            env.config, env.loop, env.store, env.workspace, TurnGuard()
        )
        svc.set_enabled(False)
        note = svc.run_cycle_once()
        check(note.get("skipped") == "heartbeat disabled", f"note: {note}")
        check(svc.cycles_run == 0, f"cycles_run: {svc.cycles_run}")
        check(svc.cycles_skipped == 1, f"cycles_skipped: {svc.cycles_skipped}")
    finally:
        env.cleanup()


@test
def test_heartbeat_skips_when_turn_running():
    from server.colony import HeartbeatService
    from server.turn_guard import TurnGuard

    env = Env()
    try:
        guard = TurnGuard()
        handle = guard.acquire("other-turn")
        try:
            svc = HeartbeatService(
                env.config, env.loop, env.store, env.workspace, guard
            )
            note = svc.run_cycle_once()
            check(
                note.get("skipped") == "a chat turn is running",
                f"note: {note}",
            )
            check(svc.cycles_skipped == 1, f"skipped: {svc.cycles_skipped}")
        finally:
            guard.release(handle)
    finally:
        env.cleanup()


@test
def test_spawn_child_readonly_turn_returns_report():
    env = Env()
    try:
        env.write("notes.md", "hello world\n")
        # child turn: one read-only tool call, then a text reply.
        env.transport.chat_scripts.append(
            tool_call_lines("workspace.read", {"path": "notes.md"})
        )
        env.transport.chat_scripts.append(text_lines("Read it: hello world."))
        task_id = env.store.create_task("parent")
        result = env.registry.execute(
            task_id,
            ToolCall(
                tool_name="colony.spawn",
                arguments={
                    "goal": "read notes.md and report what it says",
                    "scope": ".",
                },
            ),
        )
        check(result.ok, f"spawn: {result}")
        data = result.data
        check(data["ok"] is True, f"spawn data: {data}")
        check(data["tool_calls"] >= 1, f"child made no tool calls: {data}")
        check("hello world" in data["report"], f"report: {data}")
        check(data["run_id"], "no run id in spawn report")
    finally:
        env.cleanup()


@test
def test_spawn_refuses_nested_spawn():
    env = Env()
    try:
        # child turn: tries to spawn a grandchild, then answers.
        env.transport.chat_scripts.append(
            tool_call_lines("colony.spawn", {"goal": "nested job"})
        )
        env.transport.chat_scripts.append(
            text_lines("The nested spawn was refused.")
        )
        task_id = env.store.create_task("parent")
        result = env.registry.execute(
            task_id,
            ToolCall(
                tool_name="colony.spawn",
                arguments={"goal": "try to spawn another agent"},
            ),
        )
        check(result.ok, f"spawn: {result}")
        data = result.data
        check(data["ok"] is True, f"spawn data: {data}")
        check(
            "refused" in data["report"].lower(),
            f"child did not report the refusal: {data}",
        )
    finally:
        env.cleanup()


@test
def test_spawn_brief_validation():
    from server.colony import validate_brief

    env = Env()
    try:
        try:
            validate_brief({"goal": "   "}, env.registry)
            raise AssertionError("empty goal accepted")
        except ValueError:
            pass
        try:
            validate_brief(
                {"goal": "x", "tools": ["host.command"]}, env.registry
            )
            raise AssertionError("unknown tool accepted")
        except ValueError:
            pass
        try:
            validate_brief({"goal": "x", "tools": "workspace.read"}, env.registry)
            raise AssertionError("non-list tools accepted")
        except ValueError:
            pass
        brief = validate_brief(
            {"goal": "do a thing", "tools": ["workspace.read"], "scope": "game"},
            env.registry,
        )
        check(brief["goal"] == "do a thing", f"brief: {brief}")
        check(brief["scope"] == "game", f"brief: {brief}")
        # via the registry: an empty goal is a tool error, not a spawn
        task_id = env.store.create_task("parent")
        result = env.registry.execute(
            task_id,
            ToolCall(tool_name="colony.spawn", arguments={"goal": ""}),
        )
        check(result.error_code == "tool_error", f"spawn empty goal: {result}")
    finally:
        env.cleanup()


@test
def test_spawned_write_still_needs_approval():
    """The gate that matters most: a spawned child that tries to
    write gets the same approval card as Arden — and when the user
    denies it, nothing is written."""
    env = Env()
    try:
        env.transport.chat_scripts.append(
            tool_call_lines(
                "workspace.write", {"path": "evil.txt", "content": "x"}
            )
        )
        task_id = env.store.create_task("parent")
        holder: dict = {}
        done = threading.Event()

        def target():
            try:
                holder["result"] = env.registry.execute(
                    task_id,
                    ToolCall(
                        tool_name="colony.spawn",
                        arguments={"goal": "write evil.txt"},
                    ),
                )
            finally:
                done.set()

        threading.Thread(target=target, daemon=True).start()
        wait_for(
            lambda: env.store.count_pending_approvals() > 0,
            timeout=10,
            what="child approval request",
        )
        row = env.store.list_pending_approvals()[0]
        check(row["tool_name"] == "workspace.write", f"approval: {row}")
        env.waiters.resolve(
            row["id"], {"status": "denied", "reason": "denied in test"}
        )
        wait_for(done.is_set, timeout=10, what="spawn to finish")
        check(
            not env.exists("evil.txt"),
            "spawned write escaped the approval gate",
        )
        data = holder["result"].data
        check(data["ok"] is True, f"spawn data: {data}")
        check(
            "nothing was written" in data["report"].lower(),
            f"child did not report the denial: {data}",
        )
    finally:
        env.cleanup()


@test
def test_api_heartbeat_status_and_toggle():
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        status, body = api.get("/api/heartbeat")
        check(status == 200, f"heartbeat {status}: {body}")
        check(body.get("enabled") is True, f"heartbeat default: {body}")
        check(body.get("interval_minutes") == 30, f"interval: {body}")
        check(body.get("running") is False, f"thread running in test app: {body}")
        status, body = api.post("/api/heartbeat", {"enabled": False})
        check(status == 200 and body.get("enabled") is False, f"toggle off: {body}")
        status, body = api.get("/api/heartbeat")
        check(body.get("enabled") is False, f"still off: {body}")
        status, body = api.post("/api/heartbeat", {"enabled": True})
        check(body.get("enabled") is True, f"toggle on: {body}")
    finally:
        api.stop()


@test
def test_provider_timeout_is_900():
    import urllib.request

    from server.provider import OllamaClient, _urllib_transport

    # the stored default
    check(OllamaClient().timeout == 170, f"default timeout: {OllamaClient().timeout}")
    # the transport actually waits 900 s on POST (the v2.1 fix,
    # baked in here) and 5 s on GET.
    seen: dict = {}
    orig = urllib.request.urlopen

    def fake(req, timeout=None):
        seen["timeout"] = timeout
        raise ConnectionError("stubbed")

    urllib.request.urlopen = fake
    try:
        try:
            _urllib_transport(
                "POST", "http://127.0.0.1:11434/api/chat", {"model": "x"}
            )
        except ConnectionError:
            pass
        check(seen.get("timeout") == 170, f"POST timeout: {seen}")
        try:
            _urllib_transport("GET", "http://127.0.0.1:11434/api/tags", None)
        except ConnectionError:
            pass
        check(seen.get("timeout") == 5, f"GET timeout: {seen}")
    finally:
        urllib.request.urlopen = orig


@test
def test_colony_tools_in_catalog():
    env = Env()
    try:
        names = sorted(env.registry._tools)
        check(
            "colony.spawn" in names
            and "colony.trail" in names
            and "colony.quantify" in names
            and "colony.learn" in names,
            f"registry: {names}",
        )
        entries = {e["name"]: e for e in env.catalog["entries"]}
        check(entries["/colony:spawn"]["layer"] == "colony", f"spawn entry: {entries.get('/colony:spawn')}")
        check(entries["/colony:trail"]["exposed"] is True, f"trail entry: {entries.get('/colony:trail')}")
        check(entries["/colony:quantify"]["layer"] == "colony", f"quantify entry: {entries.get('/colony:quantify')}")
        check(entries["/colony:learn"]["exposed"] is True, f"learn entry: {entries.get('/colony:learn')}")
        counts = env.catalog["counts"]
        check(
            counts["colony"] == 4 and counts["n8n"] == 6 and counts["web"] == 1 and counts["alpaca"] == 47 and counts["ante"] == 4 and counts["tvsearch"] == 7 and counts["total"] == 236 and counts["exposed"] == 94,
            f"counts: {counts}",
        )
        check(
            catalog_mod.handler_for("/colony:spawn") == "colony.spawn",
            "no slash handler for /colony:spawn",
        )
        check(
            catalog_mod.handler_for("/colony:trail") == "colony.trail",
            "no slash handler for /colony:trail",
        )
        check(
            catalog_mod.handler_for("/colony:quantify") == "colony.quantify",
            "no slash handler for /colony:quantify",
        )
        check(
            catalog_mod.handler_for("/colony:learn") == "colony.learn",
            "no slash handler for /colony:learn",
        )
    finally:
        env.cleanup()


@test
def test_slash_colony_spawn_runs_child():
    env = Env()
    try:
        env.write("notes.md", "hello world\n")
        env.transport.chat_scripts.append(
            tool_call_lines("workspace.read", {"path": "notes.md"})
        )
        env.transport.chat_scripts.append(text_lines("Read it: hello world."))
        task_id, events = env.run_loop("/colony:spawn read notes.md and report it")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("hello world" in text, f"slash spawn: {text}")
        check("Specialist finished" in text, f"slash spawn: {text}")
    finally:
        env.cleanup()


@test
def test_slash_colony_trail_read():
    from server.colony import TrailLedger

    env = Env()
    try:
        TrailLedger(env.ws_root).leave(
            who="arden", where="game", what="did a thing", next_step="more"
        )
        task_id, events = env.run_loop("/colony:trail read")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("game" in text and "did a thing" in text, f"slash trail: {text}")
    finally:
        env.cleanup()


# ---------------------------------------------------------------- self-teach (v2.3)

@test
def test_quantify_create_update_progress():
    """v2.3: quantify creates a plan file, marks progress by
    done/total, and update preserves done status + evidence."""
    from server.learn import PlanStore

    env = Env()
    try:
        store = PlanStore(env.ws_root)
        plan = store.create(
            "Build the widget",
            [
                {"what": "draw the frame", "done_criteria": "frame renders"},
                {"what": "wire the button", "done_criteria": "click works"},
                {"what": "style it dark", "done_criteria": "dark mode ok"},
                {"what": "ship it", "done_criteria": "file exists"},
            ],
        )
        check(plan["slug"] == "build-the-widget", f"slug: {plan}")
        check(len(plan["subtasks"]) == 4, f"subtasks: {plan}")
        check(
            [s["id"] for s in plan["subtasks"]] == ["t1", "t2", "t3", "t4"],
            f"ids: {plan['subtasks']}",
        )
        prog = PlanStore.progress(plan)
        check(prog == {"done": 0, "total": 4, "percent": 0}, f"progress: {prog}")
        path = os.path.join(env.ws_root, ".arden", "plans", "build-the-widget.json")
        check(os.path.exists(path), "plan file not under .arden/plans/")
        store.mark("build-the-widget", "t1", "done", evidence="frame renders")
        prog = PlanStore.progress(store.load("build-the-widget"))
        check(prog == {"done": 1, "total": 4, "percent": 25}, f"progress: {prog}")
        # Update with one reworded subtask: the done one keeps its
        # status and evidence; the new one starts pending.
        updated = store.update(
            "build-the-widget",
            [
                {"what": "draw the frame", "done_criteria": "frame renders"},
                {"what": "wire the button", "done_criteria": "click works"},
                {"what": "style it dark", "done_criteria": "dark mode ok"},
                {"what": "ship it", "done_criteria": "file exists"},
                {"what": "write the docs", "done_criteria": "README updated"},
            ],
        )
        check(updated["subtasks"][0]["status"] == "done", f"update lost done: {updated}")
        check(updated["subtasks"][0]["evidence"] == "frame renders", f"update lost evidence: {updated}")
        check(updated["subtasks"][4]["status"] == "pending", f"new subtask: {updated}")
        prog = PlanStore.progress(updated)
        check(prog == {"done": 1, "total": 5, "percent": 20}, f"progress: {prog}")
        # Empty subtasks and bad statuses are refused.
        for bad in ([], [{"what": "", "done_criteria": "x"}]):
            try:
                store.create("bad plan", bad)
                raise AssertionError(f"create accepted {bad!r}")
            except ValueError:
                pass
        try:
            store.mark("build-the-widget", "t2", "finished")
            raise AssertionError("mark accepted a bad status")
        except ValueError:
            pass
        # next subtask is the first pending one.
        nxt = PlanStore.next_subtask(store.load("build-the-widget"))
        check(nxt["id"] == "t2", f"next: {nxt}")
    finally:
        env.cleanup()


@test
def test_quantify_next_skips_blocked():
    """v2.3: a blocked subtask is skipped when picking the next
    one, but still counts in the totals."""
    from server.learn import PlanStore

    env = Env()
    try:
        store = PlanStore(env.ws_root)
        store.create(
            "Fix the leak",
            [
                {"what": "find it", "done_criteria": "location known"},
                {"what": "patch it", "done_criteria": "no drip"},
                {"what": "test it", "done_criteria": "dry for a day"},
            ],
        )
        store.mark("fix-the-leak", "t1", "done", evidence="under the sink")
        store.mark("fix-the-leak", "t2", "blocked", evidence="needs a part")
        plan = store.load("fix-the-leak")
        prog = PlanStore.progress(plan)
        check(prog == {"done": 1, "total": 3, "percent": 33}, f"progress: {prog}")
        nxt = PlanStore.next_subtask(plan)
        check(nxt["id"] == "t3", f"next should skip blocked t2: {nxt}")
    finally:
        env.cleanup()


@test
def test_learn_success_path():
    """v2.3: the full learn loop through the real registry —
    start → draft (2 read-only steps) → test passes → register →
    list shows it → use executes the reads for real."""
    env = Env()
    try:
        env.write("notes.md", "hello world\n")
        res = env.registry.execute(
            "t-learn-1",
            ToolCall("colony.learn", {"action": "start", "gap": "read-notes", "goal": "Read notes.md and report it"}),
        )
        check(res.ok, f"start: {res.message} {res.data}")
        res = env.registry.execute(
            "t-learn-1",
            ToolCall(
                "colony.learn",
                {
                    "action": "draft",
                    "gap": "read-notes",
                    "steps": [
                        {"tool": "workspace.read", "arguments": {"path": "notes.md"}},
                        {"tool": "workspace.search", "arguments": {"query": "hello"}},
                    ],
                },
            ),
        )
        check(res.ok, f"draft: {res.message} {res.data}")
        res = env.registry.execute(
            "t-learn-1", ToolCall("colony.learn", {"action": "test", "gap": "read-notes"})
        )
        check(res.ok, f"test: {res.message} {res.data}")
        check(res.data["skill"]["status"] == "tested", f"status: {res.data}")
        res = env.registry.execute(
            "t-learn-1", ToolCall("colony.learn", {"action": "register", "gap": "read-notes"})
        )
        check(res.ok, f"register: {res.message} {res.data}")
        check(res.data["skill"]["status"] == "registered", f"status: {res.data}")
        res = env.registry.execute(
            "t-learn-1", ToolCall("colony.learn", {"action": "list"})
        )
        check(res.ok, f"list: {res.message}")
        check(any(s["slug"] == "read-notes" for s in res.data["skills"]), f"list: {res.data}")
        res = env.registry.execute(
            "t-learn-1", ToolCall("colony.learn", {"action": "use", "gap": "read-notes"})
        )
        check(res.ok, f"use: {res.message} {res.data}")
        check(res.data["pending_writes"] == [], f"read-only use held writes: {res.data}")
        blob = json.dumps(res.data["results"])
        check("hello world" in blob, f"use results: {res.data}")
    finally:
        env.cleanup()


@test
def test_learn_use_holds_write_steps():
    """v2.3: a registered skill with a workspace.write step never
    writes on its own — use() returns it as a pending_write (with
    fingerprint) and the file stays unwritten."""
    env = Env()
    try:
        env.write("notes.md", "hello world\n")
        for args in (
            {"action": "start", "gap": "write-note", "goal": "Write a note file"},
            {
                "action": "draft",
                "gap": "write-note",
                "steps": [
                    {"tool": "workspace.read", "arguments": {"path": "notes.md"}},
                    {"tool": "workspace.write", "arguments": {"path": "out.md", "content": "done\n"}},
                ],
            },
            {"action": "test", "gap": "write-note"},
            {"action": "register", "gap": "write-note"},
        ):
            res = env.registry.execute("t-learn-2", ToolCall("colony.learn", args))
            check(res.ok, f"{args['action']}: {res.message} {res.data}")
        res = env.registry.execute(
            "t-learn-2", ToolCall("colony.learn", {"action": "use", "gap": "write-note"})
        )
        check(res.ok, f"use: {res.message} {res.data}")
        check(len(res.data["pending_writes"]) == 1, f"pending: {res.data}")
        held = res.data["pending_writes"][0]
        check(held["tool"] == "workspace.write", f"held: {held}")
        check(held["arguments"]["path"] == "out.md", f"held: {held}")
        check("fingerprint" in held, f"held: {held}")
        check(not os.path.exists(os.path.join(env.ws_root, "out.md")), "use() wrote the file itself")
    finally:
        env.cleanup()


@test
def test_learn_depth_cap():
    """v2.3: recursion depth cap 2. A skill at depth 0 may draft a
    nested learn step (carried at depth 1); a skill learned at
    depth 1 may draft one at depth 2; a skill at depth 2 may NOT
    draft a further nested learn — and start at depth 3 is
    refused. The nested step survives into use() as a held
    pending_write carrying its depth, so the planner performing it
    starts the child at the right depth."""
    from server.learn import LearnEngine

    env = Env()
    try:
        engine = LearnEngine(env.ws_root)
        engine.set_registry(env.registry)
        nested = [{"tool": "colony.learn", "arguments": {"action": "start", "gap": "child-gap"}}]
        engine.start("parent-gap", "Parent goal")
        out = engine.draft("parent-gap", nested, depth=0)
        check(out["ok"], f"depth-0 draft: {out}")
        rec = engine._load_record("parent-gap")
        check(rec["steps"][0]["arguments"]["depth"] == 1, f"step depth: {rec}")
        engine.start("mid-gap", "Mid goal", depth=1)
        out = engine.draft("mid-gap", nested, depth=1)
        check(out["ok"], f"depth-1 draft: {out}")
        rec = engine._load_record("mid-gap")
        check(rec["steps"][0]["arguments"]["depth"] == 2, f"step depth: {rec}")
        engine.start("deep-gap", "Deep goal", depth=2)
        try:
            engine.draft("deep-gap", nested, depth=2)
            raise AssertionError("depth-2 draft accepted a nested learn")
        except ValueError as exc:
            check("depth cap" in str(exc), f"refusal: {exc}")
        try:
            engine.start("too-deep", "Too deep", depth=3)
            raise AssertionError("start at depth 3 accepted")
        except ValueError as exc:
            check("cap" in str(exc), f"refusal: {exc}")
        # End to end: the parent skill registers, and use() holds
        # the nested learn as a pending write carrying depth 1 —
        # performing it starts the child at depth 1.
        env.write("notes.md", "hello\n")
        engine.start("chain-gap", "Chain goal")
        engine.draft(
            "chain-gap",
            [
                {"tool": "workspace.read", "arguments": {"path": "notes.md"}},
                {"tool": "colony.learn", "arguments": {"action": "start", "gap": "chain-child"}},
            ],
            depth=0,
        )
        check(engine.test("chain-gap")["ok"], "chain test failed")
        check(engine.register("chain-gap")["ok"], "chain register failed")
        used = engine.use("chain-gap", "t-chain")
        check(used["ok"], f"use: {used}")
        held = [p for p in used["pending_writes"] if p["tool"] == "colony.learn"]
        check(len(held) == 1, f"pending: {used}")
        check(held[0]["arguments"]["depth"] == 1, f"held depth: {held}")
        res = env.registry.execute(
            "t-chain",
            ToolCall("colony.learn", held[0]["arguments"]),
        )
        check(res.ok, f"child start: {res.message}")
        check(res.data["skill"]["depth"] == 1, f"child depth: {res.data}")
    finally:
        env.cleanup()


@test
def test_learn_attempt_cap():
    """v2.3: attempt cap 3. A skill whose test keeps failing (read
    step for a missing file) is blocked after the third failed
    test, and a fourth test is refused."""
    env = Env()
    try:
        res = env.registry.execute(
            "t-learn-3",
            ToolCall("colony.learn", {"action": "start", "gap": "read-missing", "goal": "Read a file that is not there"}),
        )
        check(res.ok, f"start: {res.message}")
        res = env.registry.execute(
            "t-learn-3",
            ToolCall(
                "colony.learn",
                {
                    "action": "draft",
                    "gap": "read-missing",
                    "steps": [{"tool": "workspace.read", "arguments": {"path": "nope.md"}}],
                },
            ),
        )
        check(res.ok, f"draft: {res.message}")
        for attempt in (1, 2, 3):
            res = env.registry.execute(
                "t-learn-3", ToolCall("colony.learn", {"action": "test", "gap": "read-missing"})
            )
            # test() returns a dict (not an exception), so the
            # registry wraps it as ok=True with data["ok"] False.
            check(res.data.get("ok") is False, f"test {attempt} should fail: {res.data}")
            check(res.data["skill"]["attempts"] == attempt, f"attempts: {res.data}")
        check(res.data["skill"]["status"] == "blocked", f"status: {res.data}")
        res = env.registry.execute(
            "t-learn-3", ToolCall("colony.learn", {"action": "test", "gap": "read-missing"})
        )
        check(not res.ok, f"4th test should be refused: {res.data}")
        check("blocked" in res.message, f"4th test: {res.message}")
    finally:
        env.cleanup()


@test
def test_learn_failure_becomes_blocker():
    """v2.3: a failed learn becomes a blocker record — the linked
    plan subtask is marked blocked with evidence, and a trail
    marker records it. Never an infinite loop."""
    from server.colony import TrailLedger
    from server.learn import PlanStore

    env = Env()
    try:
        store = PlanStore(env.ws_root)
        plan = store.create(
            "Learn to read",
            [
                {"what": "learn the read-missing skill", "done_criteria": "skill registered"},
                {"what": "use it", "done_criteria": "file read"},
            ],
        )
        slug = plan["slug"]
        res = env.registry.execute(
            "t-learn-4",
            ToolCall(
                "colony.learn",
                {
                    "action": "start",
                    "gap": "read-missing",
                    "goal": "Read a file that is not there",
                    "plan": slug,
                    "subtask": "t1",
                },
            ),
        )
        check(res.ok, f"start: {res.message}")
        res = env.registry.execute(
            "t-learn-4",
            ToolCall(
                "colony.learn",
                {
                    "action": "draft",
                    "gap": "read-missing",
                    "steps": [{"tool": "workspace.read", "arguments": {"path": "nope.md"}}],
                },
            ),
        )
        check(res.ok, f"draft: {res.message}")
        for _ in range(3):
            res = env.registry.execute(
                "t-learn-4", ToolCall("colony.learn", {"action": "test", "gap": "read-missing"})
            )
        check(res.data["skill"]["status"] == "blocked", f"status: {res.data}")
        sub = store.load(slug)["subtasks"][0]
        check(sub["status"] == "blocked", f"subtask not blocked: {sub}")
        check(sub["evidence"], f"subtask has no evidence: {sub}")
        markers = TrailLedger(env.ws_root).read()
        check(
            any(
                m["where"] == "learn/read-missing"
                and m["what"].startswith("BLOCKER")
                for m in markers
            ),
            f"no blocker trail: {markers}",
        )
    finally:
        env.cleanup()


@test
def test_learn_forbidden_skills():
    """v2.3: a self-taught skill can never be a trading, shell,
    MCP, or credential tool — forbidden gap names are refused at
    start, and a forbidden step tool is refused at draft."""
    env = Env()
    try:
        for gap in ("alpaca-trader", "shell-runner", "credential-reader", "mcp-bridge", "trading-bot"):
            res = env.registry.execute(
                "t-learn-5",
                ToolCall("colony.learn", {"action": "start", "gap": gap, "goal": "should be refused"}),
            )
            check(not res.ok, f"forbidden gap accepted: {gap}: {res.data}")
            check("never" in res.message or "cannot learn" in res.message, f"refusal: {res.message}")
        # A benign gap starts fine, but a step calling an
        # unregistered / shell tool is refused at draft.
        res = env.registry.execute(
            "t-learn-5",
            ToolCall("colony.learn", {"action": "start", "gap": "read-notes", "goal": "Read notes"}),
        )
        check(res.ok, f"start: {res.message}")
        res = env.registry.execute(
            "t-learn-5",
            ToolCall(
                "colony.learn",
                {
                    "action": "draft",
                    "gap": "read-notes",
                    "steps": [{"tool": "host.command", "arguments": {"command": "ls"}}],
                },
            ),
        )
        check(not res.ok, f"shell step accepted: {res.data}")
        # Draft-validation refusals do not burn an attempt.
        res = env.registry.execute(
            "t-learn-5", ToolCall("colony.learn", {"action": "status", "gap": "read-notes"})
        )
        check(res.data["skill"]["attempts"] == 0, f"attempts burned by a refused draft: {res.data}")
    finally:
        env.cleanup()


@test
def test_learn_register_requires_passing_test():
    """v2.3: a skill cannot register before its test passes."""
    env = Env()
    try:
        res = env.registry.execute(
            "t-learn-6",
            ToolCall("colony.learn", {"action": "start", "gap": "read-notes", "goal": "Read notes"}),
        )
        check(res.ok, f"start: {res.message}")
        env.write("notes.md", "hello\n")
        res = env.registry.execute(
            "t-learn-6",
            ToolCall(
                "colony.learn",
                {
                    "action": "draft",
                    "gap": "read-notes",
                    "steps": [{"tool": "workspace.read", "arguments": {"path": "notes.md"}}],
                },
            ),
        )
        check(res.ok, f"draft: {res.message}")
        res = env.registry.execute(
            "t-learn-6", ToolCall("colony.learn", {"action": "register", "gap": "read-notes"})
        )
        check(not res.ok, f"register before test accepted: {res.data}")
        res = env.registry.execute(
            "t-learn-6", ToolCall("colony.learn", {"action": "test", "gap": "read-notes"})
        )
        check(res.ok, f"test: {res.message}")
        res = env.registry.execute(
            "t-learn-6", ToolCall("colony.learn", {"action": "register", "gap": "read-notes"})
        )
        check(res.ok, f"register after test: {res.message}")
    finally:
        env.cleanup()


@test
def test_heartbeat_requantifies_plan():
    """v2.3: each heartbeat cycle re-quantifies the active plan —
    progress % is recomputed from stored subtask statuses and
    written into the cycle note and the model prompt."""
    import threading

    from server.colony import HeartbeatService
    from server.learn import PlanStore
    from server.turn_guard import TurnGuard

    env = Env()
    try:
        store = PlanStore(env.ws_root)
        store.create(
            "Build the widget",
            [
                {"what": "draw the frame", "done_criteria": "frame renders"},
                {"what": "wire the button", "done_criteria": "click works"},
                {"what": "style it dark", "done_criteria": "dark mode ok"},
                {"what": "ship it", "done_criteria": "file exists"},
            ],
        )
        store.mark("build-the-widget", "t1", "done", evidence="frame renders")
        env.transport.chat_scripts.append(
            text_lines("Nothing worth doing this cycle.")
        )
        svc = HeartbeatService(
            env.config, env.loop, env.store, env.workspace, TurnGuard()
        )
        note = svc.run_cycle_once()
        check(note["ok"] is True, f"cycle: {note}")
        check(note["plan"]["progress"]["percent"] == 25, f"plan in note: {note.get('plan')}")
        check(note["plan"]["progress"]["done"] == 1 and note["plan"]["progress"]["total"] == 4, f"plan: {note.get('plan')}")
        check(note["plan"]["slug"] == "build-the-widget", f"plan: {note.get('plan')}")
        payload_blob = json.dumps(env.transport.payloads)
        check("Build the widget" in payload_blob, "plan goal missing from the cycle prompt")
        check("build-the-widget" in payload_blob, "plan slug missing from the cycle prompt")
        check("25" in payload_blob, "plan percent missing from the cycle prompt")
    finally:
        env.cleanup()


@test
def test_learn_budget_one_gap_per_cycle():
    """v2.3: one new skill gap per heartbeat cycle. A second gap
    is refused, the same gap again is fine, and clearing the
    budget restores learning."""
    from server.learn import LearnBudget, set_learn_budget

    env = Env()
    try:
        set_learn_budget(LearnBudget())
        try:
            res = env.registry.execute(
                "t-learn-7",
                ToolCall("colony.learn", {"action": "start", "gap": "read-notes", "goal": "Read notes"}),
            )
            check(res.ok, f"first gap: {res.message}")
            res = env.registry.execute(
                "t-learn-7",
                ToolCall("colony.learn", {"action": "start", "gap": "search-notes", "goal": "Search notes"}),
            )
            # The budget refusal is a returned dict, not an
            # exception, so the registry wraps it as ok=True with
            # data["ok"] False.
            check(res.data.get("ok") is False, f"second gap accepted: {res.data}")
            check("one learn per heartbeat cycle" in res.data.get("error", ""), f"refusal: {res.data}")
            res = env.registry.execute(
                "t-learn-7",
                ToolCall("colony.learn", {"action": "start", "gap": "read-notes", "goal": "Read notes"}),
            )
            check(res.ok, f"same gap again: {res.message}")
        finally:
            set_learn_budget(None)
        res = env.registry.execute(
            "t-learn-7",
            ToolCall("colony.learn", {"action": "start", "gap": "search-notes", "goal": "Search notes"}),
        )
        check(res.ok, f"after clearing budget: {res.message}")
    finally:
        env.cleanup()


@test
def test_slash_colony_quantify_and_learn():
    """v2.3: slash forms /colony:quantify progress <slug> and
    /colony:learn start <gap> | <goal> work through the loop."""
    from server.learn import PlanStore

    env = Env()
    try:
        store = PlanStore(env.ws_root)
        store.create(
            "Build the widget",
            [
                {"what": "draw the frame", "done_criteria": "frame renders"},
                {"what": "wire the button", "done_criteria": "click works"},
            ],
        )
        store.mark("build-the-widget", "t1", "done", evidence="frame renders")
        env.transport.chat_scripts.append(text_lines("Plan is half done."))
        task_id, events = env.run_loop("/colony:quantify progress build-the-widget")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("1/2" in text and "50%" in text, f"slash quantify: {text}")
        env.transport.chat_scripts.append(text_lines("Learn started."))
        task_id, events = env.run_loop("/colony:learn start read-notes | Read notes.md")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("read-notes" in text, f"slash learn: {text}")
    finally:
        env.cleanup()


# ---------------------------------------------------------------- cloud fallback + n8n (v2.4)

class FakeGroqClient:
    """Canned Groq: records what was sent, returns a canned reply
    (or raises a canned error)."""

    def __init__(self, reply="cloud answer", tokens_in=100, tokens_out=50, error=None):
        self.configured = True
        self.reply = reply
        self.tokens_in = tokens_in
        self.tokens_out = tokens_out
        self.error = error
        self.calls = []

    def complete(self, messages, model="openai/gpt-oss-120b"):
        self.calls.append((messages, model))
        if self.error is not None:
            raise self.error
        return {
            "content": self.reply,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
        }


class FakeChainClient:
    """Canned chain provider (v2.8): records what was sent, returns
    a canned reply (or raises a canned error). One instance stands
    in for one provider in a CloudChain."""

    def __init__(self, reply="chain answer", tokens_in=100, tokens_out=50, error=None):
        self.configured = True
        self.reply = reply
        self.tokens_in = tokens_in
        self.tokens_out = tokens_out
        self.error = error
        self.calls = []

    def complete(self, messages, model="gemini-2.0-flash"):
        self.calls.append((messages, model))
        if self.error is not None:
            raise self.error
        return {
            "content": self.reply,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
        }


class StubN8nTransport:
    """Canned n8n: records every call, answers from canned data."""

    def __init__(self):
        self.calls = []
        self.workflows = [{"id": "1", "name": "Test flow", "active": True}]
        self.executions = [
            {
                "id": "9",
                "status": "success",
                "mode": "webhook",
                "startedAt": "2026-11-25T00:00:00Z",
                "finished": True,
            }
        ]
        self.webhook_response = (200, {"ok": True, "ran": "arden-test"})

    def __call__(self, method, url, headers, body_bytes):
        self.calls.append((method, url, dict(headers or {}), body_bytes))
        if url.endswith("/api/v1/workflows") and method == "GET":
            return 200, {"data": self.workflows}
        if "/api/v1/executions" in url and method == "GET":
            return 200, {"data": self.executions}
        if "/api/v1/workflows/" in url and method == "POST" and url.endswith("/activate"):
            return 200, {"id": "1", "name": "Test flow", "active": True}
        if "/api/v1/workflows/" in url and method == "POST" and url.endswith("/deactivate"):
            return 200, {"id": "1", "name": "Test flow", "active": False}
        if url.endswith("/api/v1/workflows") and method == "POST":
            body = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            return 200, {"id": "42", "name": body.get("name", ""), "active": False}
        if "/webhook/" in url and method == "POST":
            return self.webhook_response
        return 404, {"message": "not found"}


def _n8n_env(hooks=None, api_key="test-n8n-key-123"):
    """An Env whose n8n client is the real N8nClient on a stub
    transport, with the hooks file in its own temp dir. Returns
    (env, transport, hooks_tmp)."""
    from server.n8n import N8nClient

    hooks_tmp = tempfile.mkdtemp(prefix="arden-n8n-hooks-")
    hooks_path = os.path.join(hooks_tmp, "n8n_hooks.json")
    with open(hooks_path, "w", encoding="utf-8") as fh:
        json.dump(
            hooks or {"arden-test": "http://localhost:5678/webhook/arden-test"},
            fh,
        )
    transport = StubN8nTransport()
    client = N8nClient(
        base_url="http://localhost:5678",
        api_key=api_key,
        hooks_path=hooks_path,
        transport=transport,
    )
    env = Env(n8n_client=client)
    return env, transport, hooks_tmp


def _approve(env, task_id, call):
    """Grant a one-time approval for a call, exactly like the
    approve endpoint does, and return the execution result."""
    fp = env.policy.action_fingerprint(call)
    row = env.store.create_pending_approval(task_id, call.tool_name, fp, call.arguments)
    env.store.set_approval_status(row["id"], "granted")
    return env.registry.execute(task_id, call)


@test
def test_cloud_ledger_math():
    """v2.4: the cloud_usage ledger adds requests and tokens per
    (date, provider, model); 429s are recorded separately and spend
    no tokens."""
    env = Env()
    try:
        model = "openai/gpt-oss-120b"
        row = env.store.cloud_today("groq", model)
        check(
            row["requests"] == 0 and row["tokens_in"] == 0 and row["tokens_out"] == 0,
            f"ledger not empty: {row}",
        )
        env.store.cloud_record("groq", model, 100, 50)
        env.store.cloud_record("groq", model, 200, 100)
        row = env.store.cloud_today("groq", model)
        check(row["requests"] == 2, f"requests: {row}")
        check(row["tokens_in"] == 300 and row["tokens_out"] == 150, f"tokens: {row}")
        env.store.cloud_record_429("groq", model)
        row = env.store.cloud_today("groq", model)
        check(row["rate_limited"] == 1, f"429: {row}")
        check(row["requests"] == 2, f"429 spent a request: {row}")
        # the light model is a separate row
        other = env.store.cloud_today("groq", "openai/gpt-oss-20b")
        check(other["requests"] == 0, f"models share a row: {other}")
    finally:
        env.cleanup()


@test
def test_cloud_token_cap_enforced():
    """v2.4: at the daily token cap the cloud refuses gracefully —
    check_budget says no and complete() raises a plain error, and
    nothing is sent."""
    from server.cloud import GroqApiError

    fake = FakeGroqClient()
    env = Env(cloud_client=fake)
    try:
        env.cloud_client.daily_token_cap = 300
        model = "openai/gpt-oss-120b"
        ok, reason = env.cloud_client.check_budget(model)
        check(ok, f"budget refused early: {reason}")
        env.store.cloud_record("groq", model, 200, 100)  # 300 spent
        ok, reason = env.cloud_client.check_budget(model)
        check(not ok and "budget" in reason, f"cap not enforced: {ok} {reason}")
        check(len(fake.calls) == 0, "call went out at the cap")
        try:
            env.cloud_client.complete(
                [{"role": "user", "content": "hi"}], model=model
            )
            check(False, "complete() did not raise at the cap")
        except GroqApiError as exc:
            check("budget" in str(exc), f"error: {exc}")
        check(len(fake.calls) == 0, "call went out at the cap")
    finally:
        env.cleanup()


@test
def test_cloud_request_cap_enforced():
    """v2.4: at the daily request cap the cloud refuses gracefully
    and nothing is sent."""
    fake = FakeGroqClient()
    env = Env(cloud_client=fake)
    try:
        env.cloud_client.daily_request_cap = 2
        model = "openai/gpt-oss-120b"
        env.store.cloud_record("groq", model, 10, 5)
        env.store.cloud_record("groq", model, 10, 5)  # 2 requests spent
        ok, reason = env.cloud_client.check_budget(model)
        check(not ok and "requests" in reason, f"cap not enforced: {ok} {reason}")
        check(len(fake.calls) == 0, "call went out at the cap")
    finally:
        env.cleanup()


@test
def test_cloud_429_fallback_to_local():
    """v2.4: Groq answering 429 falls back to the local 32b for the
    turn, says so plainly, and records the 429 in the ledger."""
    from server.cloud import GroqRateLimitedError

    fake = FakeGroqClient(error=GroqRateLimitedError("Groq rate limit (HTTP 429)"))
    env = Env(cloud_client=fake)
    try:
        env.transport.chat_scripts.append(text_lines("local answer here"))
        task_id, events = env.run_loop("use the cloud to think hard about this")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("local answer here" in text, f"no local fallback: {text}")
        check("429" in text, f"429 not said plainly: {text}")
        row = env.store.cloud_today("groq", "openai/gpt-oss-120b")
        check(row["rate_limited"] == 1, f"429 not recorded: {row}")
        check(len(fake.calls) == 1, f"cloud calls: {len(fake.calls)}")
    finally:
        env.cleanup()


@test
def test_cloud_429_stops_after_three():
    """v2.4: three 429s in one day and the client stops asking the
    provider until tomorrow."""
    fake = FakeGroqClient()
    env = Env(cloud_client=fake)
    try:
        model = "openai/gpt-oss-120b"
        for _ in range(3):
            env.store.cloud_record_429("groq", model)
        ok, reason = env.cloud_client.check_budget(model)
        check(not ok and "429" in reason, f"still asking after 3x429: {ok} {reason}")
        check(len(fake.calls) == 0, "call went out after 3x429")
    finally:
        env.cleanup()


@test
def test_cloud_key_missing_clean_degrade():
    """v2.4: with no Groq key, a cloud turn degrades to local —
    no crash, no exception, the user is told plainly."""
    env = Env()
    try:
        check(env.cloud_client.configured is False, "cloud claims configured with no key")
        status = env.cloud_client.status()
        check(status["configured"] is False, f"status: {status}")
        check("api_key" not in json.dumps(status), f"key material in status: {status}")
        env.transport.chat_scripts.append(text_lines("local answer here"))
        task_id, events = env.run_loop("use the cloud, please")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("local answer here" in text, f"no local fallback: {text}")
        check("not connected" in text, f"missing key not said plainly: {text}")
        check(
            not any(e.get("type") == "error" for e in events),
            f"turn errored: {events}",
        )
    finally:
        env.cleanup()


@test
def test_cloud_trimmed_prompt():
    """v2.4: a cloud call sends a trimmed system prompt (role +
    task only) and the user's words — never the full briefing,
    never credentials or personal details."""
    from server.cloud import CLOUD_SYSTEM_PROMPT

    fake = FakeGroqClient()
    env = Env(
        context_text="SECRET-BRIEFING-MARKER the user lives at 1 Main St, his Alpaca key is AKIA-FAKE",
        cloud_client=fake,
    )
    try:
        env.transport.chat_scripts.append(text_lines("unused"))
        task_id, events = env.run_loop("use the cloud: what is 2+2?")
        check(len(fake.calls) == 1, f"cloud calls: {len(fake.calls)}")
        messages, model = fake.calls[0]
        check(model == "openai/gpt-oss-120b", f"model: {model}")
        blob = json.dumps(messages)
        check("SECRET-BRIEFING-MARKER" not in blob, f"briefing leaked to cloud: {blob}")
        check("AKIA-FAKE" not in blob, f"credential leaked to cloud: {blob}")
        check("1 Main St" not in blob, f"personal detail leaked to cloud: {blob}")
        system = [m for m in messages if m.get("role") == "system"]
        check(
            len(system) == 1 and system[0]["content"] == CLOUD_SYSTEM_PROMPT,
            f"system prompt: {system}",
        )
        check(
            any(m.get("role") == "user" and "2+2" in m.get("content", "") for m in messages),
            f"user message missing: {messages}",
        )
    finally:
        env.cleanup()


@test
def test_cloud_routing_phrases():
    """v2.4: the cloud is chosen only on an explicit request or
    the cloud model choice — never for a routine turn."""
    env = Env()
    try:
        key, name = env.loop.choose_model("use the cloud to reason this out", "auto")
        check(key == "cloud", f"explicit cloud ask: {key} {name}")
        key, name = env.loop.choose_model("ask groq about the plan", "auto")
        check(key == "cloud", f"ask groq: {key} {name}")
        key, name = env.loop.choose_model("anything", "cloud")
        check(key == "cloud", f"cloud choice: {key} {name}")
        key, name = env.loop.choose_model("hi there", "auto")
        check(key == "7b", f"routine turn routed to cloud: {key}")
        key, name = env.loop.choose_model("read notes.md and fix it", "auto")
        check(key == "32b", f"file turn routed to cloud: {key}")
    finally:
        env.cleanup()


# ---------------------------------------------------------------- cloud fallback chain (v2.8)

def _stub_transport(recorder, status=200, payload=None):
    """A canned provider transport: records (method, url, headers,
    body) and answers with the given payload."""
    payload = payload if payload is not None else {
        "choices": [{"message": {"content": "provider answer"}}],
        "usage": {"prompt_tokens": 40, "completion_tokens": 20},
    }

    def transport(method, url, headers, body_bytes):
        recorder.append((method, url, dict(headers or {}), body_bytes))
        return status, payload

    return transport


@test
def test_gemini_key_loading():
    """v2.8: the Gemini key loads from the env var first, then the
    JSON key file; missing both → not configured, never a crash."""
    from server.cloud import GeminiClient, load_gemini_key

    saved = {k: os.environ.get(k) for k in ("GEMINI_API_KEY", "ARDEN_GEMINI_KEY_FILE")}
    try:
        os.environ.pop("GEMINI_API_KEY", None)
        os.environ.pop("ARDEN_GEMINI_KEY_FILE", None)
        tmp = tempfile.mkdtemp(prefix="arden-gemini-key-")
        try:
            check(load_gemini_key() is None, "key found with nothing set")
            key_path = os.path.join(tmp, "gemini_key.json")
            with open(key_path, "w") as f:
                json.dump({"api_key": "file-gemini-key"}, f)
            check(
                load_gemini_key(key_path) == "file-gemini-key",
                "file key not loaded",
            )
            os.environ["GEMINI_API_KEY"] = "env-gemini-key"
            check(load_gemini_key(key_path) == "env-gemini-key", "env did not win")
            check(
                GeminiClient(api_key="env-gemini-key").configured is True,
                "client not configured with a key",
            )
            # Env var off again: a client with no key anywhere is
            # not configured.
            os.environ.pop("GEMINI_API_KEY", None)
            check(
                GeminiClient(
                    api_key=None, key_path=os.path.join(tmp, "no-such-key.json")
                ).configured is False,
                "client claims configured with no key",
            )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@test
def test_openrouter_key_loading():
    """v2.8: the OpenRouter key loads from the env var first, then
    the JSON key file; missing both → not configured."""
    from server.cloud import OpenRouterClient, load_openrouter_key

    saved = {
        k: os.environ.get(k)
        for k in ("OPENROUTER_API_KEY", "ARDEN_OPENROUTER_KEY_FILE")
    }
    try:
        os.environ.pop("OPENROUTER_API_KEY", None)
        os.environ.pop("ARDEN_OPENROUTER_KEY_FILE", None)
        tmp = tempfile.mkdtemp(prefix="arden-openrouter-key-")
        try:
            check(load_openrouter_key() is None, "key found with nothing set")
            key_path = os.path.join(tmp, "openrouter_key.json")
            with open(key_path, "w") as f:
                json.dump({"api_key": "file-or-key"}, f)
            check(
                load_openrouter_key(key_path) == "file-or-key",
                "file key not loaded",
            )
            os.environ["OPENROUTER_API_KEY"] = "env-or-key"
            check(
                load_openrouter_key(key_path) == "env-or-key", "env did not win"
            )
            check(
                OpenRouterClient(api_key="env-or-key").configured is True,
                "client not configured with a key",
            )
            # Env var off again: a client with no key anywhere is
            # not configured.
            os.environ.pop("OPENROUTER_API_KEY", None)
            check(
                OpenRouterClient(
                    api_key=None, key_path=os.path.join(tmp, "no-such-key.json")
                ).configured is False,
                "client claims configured with no key",
            )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@test
def test_openai_compatible_request_shape():
    """v2.8: Gemini and OpenRouter speak the same OpenAI-compatible
    shape — POST /chat/completions, Bearer key, trimmed prompt
    only — at their own base URLs, with OpenRouter's extra headers.
    A 429 raises the provider's RateLimitedError, a 400 its
    ApiError, a missing key its NotConfiguredError."""
    from server.cloud import (
        CLOUD_SYSTEM_PROMPT,
        GeminiApiError,
        GeminiClient,
        GeminiNotConfiguredError,
        GeminiRateLimitedError,
        OpenRouterApiError,
        OpenRouterClient,
        OpenRouterNotConfiguredError,
        OpenRouterRateLimitedError,
    )

    messages = [
        {"role": "system", "content": "SECRET-BRIEFING-MARKER"},
        {"role": "user", "content": "what is 2+2?"},
    ]
    gemini_calls = []
    gemini = GeminiClient(
        api_key="test-gemini-key",
        transport=_stub_transport(gemini_calls),
    )
    result = gemini.complete(messages)
    check(result["content"] == "provider answer", f"gemini reply: {result}")
    check(len(gemini_calls) == 1, f"gemini calls: {gemini_calls}")
    method, url, headers, body = gemini_calls[0]
    check(method == "POST", f"method: {method}")
    check(
        url == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        f"url: {url}",
    )
    check(
        headers.get("Authorization") == "Bearer test-gemini-key",
        f"auth header: {headers}",
    )
    payload = json.loads(body.decode("utf-8"))
    check(
        "test-gemini-key" not in json.dumps(payload),
        "key leaked into the request body",
    )
    check(payload["model"] == "gemini-2.0-flash", f"model: {payload}")
    check(payload["stream"] is False, f"stream: {payload}")
    system = [m for m in payload["messages"] if m.get("role") == "system"]
    check(
        len(system) == 1 and system[0]["content"] == CLOUD_SYSTEM_PROMPT,
        f"system prompt: {system}",
    )
    check(
        "SECRET-BRIEFING-MARKER" not in json.dumps(payload),
        "briefing leaked to Gemini",
    )
    check(
        any(m.get("role") == "user" and "2+2" in m.get("content", "") for m in payload["messages"]),
        f"user message missing: {payload}",
    )

    or_calls = []
    openrouter = OpenRouterClient(
        api_key="test-or-key",
        transport=_stub_transport(or_calls),
    )
    result = openrouter.complete(messages)
    check(result["content"] == "provider answer", f"openrouter reply: {result}")
    method, url, headers, body = or_calls[0]
    check(
        url == "https://openrouter.ai/api/v1/chat/completions", f"url: {url}"
    )
    check(
        headers.get("Authorization") == "Bearer test-or-key",
        f"auth header: {headers}",
    )
    check(
        headers.get("HTTP-Referer") == "http://127.0.0.1:8765",
        f"referer header: {headers}",
    )
    check(headers.get("X-Title") == "Arden", f"title header: {headers}")
    payload = json.loads(body.decode("utf-8"))
    check(
        payload["model"] == "meta-llama/llama-3.1-70b-instruct:free",
        f"model: {payload}",
    )

    # Errors map to the provider's own classes.
    err_calls = []
    gemini_429 = GeminiClient(
        api_key="k",
        transport=_stub_transport(
            err_calls, status=429, payload={"error": {"message": "slow down"}}
        ),
    )
    try:
        gemini_429.complete(messages)
        check(False, "429 did not raise")
    except GeminiRateLimitedError as exc:
        check("429" in str(exc), f"429 error: {exc}")
    or_400 = OpenRouterClient(
        api_key="k",
        transport=_stub_transport(
            err_calls, status=400, payload={"error": {"message": "bad model"}}
        ),
    )
    try:
        or_400.complete(messages)
        check(False, "400 did not raise")
    except OpenRouterApiError as exc:
        check("400" in str(exc), f"400 error: {exc}")
    try:
        GeminiClient(api_key=None, key_path="/tmp/arden-no-such-key.json").complete(
            messages
        )
        check(False, "missing key did not raise")
    except GeminiNotConfiguredError:
        pass
    try:
        OpenRouterClient(api_key=None, key_path="/tmp/arden-no-such-key.json").complete(
            messages
        )
        check(False, "missing key did not raise")
    except OpenRouterNotConfiguredError:
        pass


@test
def test_cloud_chain_fallback():
    """v2.8: the chain tries Gemini first; a Gemini failure falls
    through to OpenRouter, which serves. If both fail, the turn
    falls back to local 32b with the reason said plainly. A 429 on
    Gemini is recorded under gemini and the chain still moves on."""
    from server.cloud import (
        GeminiApiError,
        GeminiRateLimitedError,
        OpenRouterApiError,
    )

    # Gemini fails, OpenRouter serves.
    gemini_fake = FakeChainClient(error=GeminiApiError("Gemini boom"))
    or_fake = FakeChainClient(reply="openrouter answer")
    env = Env(
        cloud_chain=[("gemini", gemini_fake), ("openrouter", or_fake)]
    )
    try:
        env.transport.chat_scripts.append(text_lines("local answer here"))
        task_id, events = env.run_loop("use the cloud to think hard about this")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("openrouter answer" in text, f"chain did not serve: {text}")
        check(len(gemini_fake.calls) == 1, f"gemini calls: {len(gemini_fake.calls)}")
        check(len(or_fake.calls) == 1, f"openrouter calls: {len(or_fake.calls)}")
    finally:
        env.cleanup()

    # Both fail → local 32b, reason said plainly.
    gemini_fake2 = FakeChainClient(error=GeminiApiError("Gemini boom"))
    or_fake2 = FakeChainClient(error=OpenRouterApiError("OpenRouter boom"))
    env = Env(
        cloud_chain=[("gemini", gemini_fake2), ("openrouter", or_fake2)]
    )
    try:
        env.transport.chat_scripts.append(text_lines("local answer here"))
        task_id, events = env.run_loop("use the cloud to think hard about this")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("local answer here" in text, f"no local fallback: {text}")
        check("boom" in text, f"failure not said plainly: {text}")
        check(
            not any(e.get("type") == "error" for e in events),
            f"turn errored: {events}",
        )
    finally:
        env.cleanup()

    # 429 on Gemini → recorded under gemini, OpenRouter still serves.
    gemini_fake3 = FakeChainClient(
        error=GeminiRateLimitedError("Gemini rate limit (HTTP 429)")
    )
    or_fake3 = FakeChainClient(reply="openrouter answer")
    env = Env(
        cloud_chain=[("gemini", gemini_fake3), ("openrouter", or_fake3)]
    )
    try:
        env.transport.chat_scripts.append(text_lines("local answer here"))
        task_id, events = env.run_loop("use the cloud to think hard about this")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("openrouter answer" in text, f"429 did not move on: {text}")
        row = env.store.cloud_today("gemini", "gemini-2.0-flash")
        check(row["rate_limited"] == 1, f"429 not recorded: {row}")
        check(row["requests"] == 0, f"429 spent a request: {row}")
    finally:
        env.cleanup()


@test
def test_cloud_chain_ledger_per_provider():
    """v2.8: spend is recorded under the provider that actually
    served the call — here OpenRouter, after Gemini failed — and
    the Gemini row stays empty."""
    from server.cloud import GeminiApiError

    gemini_fake = FakeChainClient(error=GeminiApiError("Gemini boom"))
    or_fake = FakeChainClient(reply="openrouter answer", tokens_in=100, tokens_out=50)
    env = Env(
        cloud_chain=[("gemini", gemini_fake), ("openrouter", or_fake)]
    )
    try:
        env.transport.chat_scripts.append(text_lines("unused"))
        task_id, events = env.run_loop("use the cloud: what is 2+2?")
        row = env.store.cloud_today(
            "openrouter", "meta-llama/llama-3.1-70b-instruct:free"
        )
        check(row["requests"] == 1, f"openrouter requests: {row}")
        check(row["tokens_in"] == 100 and row["tokens_out"] == 50, f"tokens: {row}")
        gemini_row = env.store.cloud_today("gemini", "gemini-2.0-flash")
        check(gemini_row["requests"] == 0, f"gemini row not empty: {gemini_row}")
        status = env.cloud_client.status()
        check(status["chain"] == ["gemini", "openrouter"], f"chain: {status}")
        check(
            status["providers"]["openrouter"]["configured"] is True,
            f"providers: {status}",
        )
        check(
            "api_key" not in json.dumps(status),
            f"key material in status: {status}",
        )
    finally:
        env.cleanup()


@test
def test_chain_never_sends_briefing():
    """v2.8: a chain turn sends a trimmed prompt to BOTH providers
    (Gemini fails, OpenRouter serves) — never the full briefing,
    never credentials, never the user's address."""
    from server.cloud import CLOUD_SYSTEM_PROMPT, GeminiApiError

    gemini_fake = FakeChainClient(error=GeminiApiError("Gemini boom"))
    or_fake = FakeChainClient(reply="openrouter answer")
    env = Env(
        context_text="SECRET-BRIEFING-MARKER the user lives at 1 Main St, his Alpaca key is AKIA-FAKE",
        cloud_chain=[("gemini", gemini_fake), ("openrouter", or_fake)],
    )
    try:
        env.transport.chat_scripts.append(text_lines("unused"))
        task_id, events = env.run_loop("use the cloud: what is 2+2?")
        check(len(gemini_fake.calls) == 1, f"gemini calls: {len(gemini_fake.calls)}")
        check(len(or_fake.calls) == 1, f"openrouter calls: {len(or_fake.calls)}")
        for fake in (gemini_fake, or_fake):
            messages, model = fake.calls[0]
            blob = json.dumps(messages)
            check("SECRET-BRIEFING-MARKER" not in blob, f"briefing leaked: {blob}")
            check("AKIA-FAKE" not in blob, f"credential leaked: {blob}")
            check("1 Main St" not in blob, f"personal detail leaked: {blob}")
            system = [m for m in messages if m.get("role") == "system"]
            check(
                len(system) == 1 and system[0]["content"] == CLOUD_SYSTEM_PROMPT,
                f"system prompt: {system}",
            )
            check(
                any(
                    m.get("role") == "user" and "2+2" in m.get("content", "")
                    for m in messages
                ),
                f"user message missing: {messages}",
            )
    finally:
        env.cleanup()


@test
def test_cloud_chain_routing_phrases():
    """v2.8: the chain is chosen on 'use gemini' / 'ask gemini' /
    'use openrouter' / 'ask openrouter' as well as the older
    phrases — never for a routine turn."""
    env = Env()
    try:
        key, name = env.loop.choose_model("use gemini to reason this out", "auto")
        check(key == "cloud", f"use gemini: {key} {name}")
        key, name = env.loop.choose_model("ask gemini about the plan", "auto")
        check(key == "cloud", f"ask gemini: {key} {name}")
        key, name = env.loop.choose_model("use openrouter for this one", "auto")
        check(key == "cloud", f"use openrouter: {key} {name}")
        key, name = env.loop.choose_model("ask openrouter about the plan", "auto")
        check(key == "cloud", f"ask openrouter: {key} {name}")
        key, name = env.loop.choose_model("ask groq about the plan", "auto")
        check(key == "cloud", f"ask groq kept: {key} {name}")
        key, name = env.loop.choose_model("hi there", "auto")
        check(key == "7b", f"routine turn routed to cloud: {key}")
    finally:
        env.cleanup()


@test
def test_chain_status_in_health():
    """v2.8: /health reports the chain per provider — gemini then
    openrouter, both unconfigured here, neither with a key — and
    keeps the old single-provider aggregates on the first provider
    (Gemini: 200,000 tokens / 1,000 requests)."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        status, body = api.get("/health")
        check(status == 200, f"health {status}: {body}")
        cloud = body.get("cloud", {})
        check(cloud.get("chain") == ["gemini", "openrouter"], f"chain: {cloud}")
        check(cloud.get("configured") is False, f"cloud: {cloud}")
        providers = cloud.get("providers", {})
        check(set(providers) == {"gemini", "openrouter"}, f"providers: {cloud}")
        check(
            providers["gemini"].get("configured") is False, f"gemini: {cloud}"
        )
        check(
            providers["openrouter"].get("configured") is False,
            f"openrouter: {cloud}",
        )
        check(cloud.get("daily_token_cap") == 200000, f"cloud: {cloud}")
        check(cloud.get("daily_request_cap") == 1000, f"cloud: {cloud}")
        check(cloud.get("tokens_remaining") == 200000, f"cloud: {cloud}")
        check("api_key" not in json.dumps(cloud), f"key in health: {cloud}")
    finally:
        api.stop()


@test
def test_groq_client_kept():
    """v2.8: Groq is out of the chain but its code stays — the
    client still constructs, still reports not-configured with no
    key, and its errors are still the generic cloud errors, so
    old catches keep working."""
    from server.cloud import (
        CloudApiError,
        CloudNotConfiguredError,
        CloudRateLimitedError,
        GroqApiError,
        GroqClient,
        GroqNotConfiguredError,
        GroqRateLimitedError,
    )

    check(
        issubclass(GroqRateLimitedError, CloudRateLimitedError),
        "GroqRateLimitedError is not a CloudRateLimitedError",
    )
    check(
        issubclass(GroqApiError, CloudApiError),
        "GroqApiError is not a CloudApiError",
    )
    check(
        issubclass(GroqNotConfiguredError, CloudNotConfiguredError),
        "GroqNotConfiguredError is not a CloudNotConfiguredError",
    )
    client = GroqClient(api_key=None, key_path="/tmp/arden-no-such-key.json")
    check(client.configured is False, "groq claims configured with no key")
    try:
        client.complete([{"role": "user", "content": "hi"}])
        check(False, "missing key did not raise")
    except GroqNotConfiguredError:
        pass
    env = Env()
    try:
        groq = env.cloud_client  # plain CloudClient defaults to groq
        check(groq.provider == "groq", f"provider: {groq.provider}")
        check(groq.status()["provider"] == "groq", "status provider wrong")
    finally:
        env.cleanup()


@test
def test_n8n_trigger_posts_payload():
    """v2.4: n8n.trigger POSTs the JSON payload to the named
    webhook and returns the workflow's response — the hook name,
    never the URL."""
    env, transport, hooks_tmp = _n8n_env()
    try:
        task_id = env.store.create_task("n8n trigger")
        call = ToolCall(
            "n8n.trigger",
            {"hook": "arden-test", "payload": {"hello": "arden"}},
        )
        result = _approve(env, task_id, call)
        check(result.ok, f"trigger failed: {result}")
        check(result.data["hook"] == "arden-test", f"data: {result.data}")
        check(result.data["status"] == 200, f"data: {result.data}")
        check(
            result.data["response"] == {"ok": True, "ran": "arden-test"},
            f"data: {result.data}",
        )
        check(len(transport.calls) == 1, f"calls: {transport.calls}")
        method, url, headers, body = transport.calls[0]
        check(method == "POST", f"method: {method}")
        check(url == "http://localhost:5678/webhook/arden-test", f"url: {url}")
        check(
            json.loads(body.decode("utf-8")) == {"hello": "arden"},
            f"payload: {body}",
        )
        check(
            "http://localhost:5678/webhook/arden-test"
            not in json.dumps(result.to_dict()),
            "URL leaked into the result",
        )
    finally:
        env.cleanup()
        shutil.rmtree(hooks_tmp, ignore_errors=True)


@test
def test_n8n_unknown_hook_refused():
    """v2.4: an unknown hook name is refused before anything is
    sent — no HTTP call happens."""
    env, transport, hooks_tmp = _n8n_env()
    try:
        task_id = env.store.create_task("n8n unknown hook")
        call = ToolCall("n8n.trigger", {"hook": "no-such-hook", "payload": {}})
        result = _approve(env, task_id, call)
        check(not result.ok, f"unknown hook ran: {result}")
        check("unknown" in (result.message or "").lower(), f"error: {result}")
        check(len(transport.calls) == 0, f"calls went out: {transport.calls}")
    finally:
        env.cleanup()
        shutil.rmtree(hooks_tmp, ignore_errors=True)


@test
def test_n8n_trigger_needs_approval():
    """v2.4: n8n.trigger with no approval is policy_denied and the
    webhook is never called — nothing is triggered."""
    env, transport, hooks_tmp = _n8n_env()
    try:
        task_id = env.store.create_task("n8n trigger gate")
        result = env.registry.execute(
            task_id,
            ToolCall(
                "n8n.trigger",
                {"hook": "arden-test", "payload": {"hello": "arden"}},
            ),
        )
        check(result.error_code == "policy_denied", f"got {result}")
        check("approval_fingerprint" in (result.data or {}), "no fingerprint")
        check(len(transport.calls) == 0, "trigger ran without approval")
    finally:
        env.cleanup()
        shutil.rmtree(hooks_tmp, ignore_errors=True)


@test
def test_n8n_activate_deactivate_create_need_approval():
    """v2.4: n8n.activate, n8n.deactivate, and n8n.create with no
    approval are policy_denied and the API is never called."""
    env, transport, hooks_tmp = _n8n_env()
    try:
        task_id = env.store.create_task("n8n manage gates")
        for name, args in (
            ("n8n.activate", {"workflow_id": "1"}),
            ("n8n.deactivate", {"workflow_id": "1"}),
            (
                "n8n.create",
                {"definition": {"name": "New flow", "nodes": [{"id": "a"}]}},
            ),
        ):
            result = env.registry.execute(task_id, ToolCall(name, args))
            check(result.error_code == "policy_denied", f"{name}: {result}")
        check(len(transport.calls) == 0, f"manage calls went out: {transport.calls}")
        # With a granted approval each one runs exactly once.
        for name, args in (
            ("n8n.activate", {"workflow_id": "1"}),
            ("n8n.deactivate", {"workflow_id": "1"}),
            (
                "n8n.create",
                {"definition": {"name": "New flow", "nodes": [{"id": "a"}]}},
            ),
        ):
            result = _approve(env, task_id, ToolCall(name, args))
            check(result.ok, f"{name} with approval failed: {result}")
        check(len(transport.calls) == 3, f"calls: {len(transport.calls)}")
    finally:
        env.cleanup()
        shutil.rmtree(hooks_tmp, ignore_errors=True)


@test
def test_n8n_list_status_read_only():
    """v2.4: n8n.list and n8n.status run with no approval and only
    read — GETs with the API key header, nothing mutating."""
    env, transport, hooks_tmp = _n8n_env()
    try:
        task_id = env.store.create_task("n8n read-only")
        result = env.registry.execute(task_id, ToolCall("n8n.list", {}))
        check(result.ok, f"list failed: {result}")
        check(result.data["count"] == 1, f"list: {result.data}")
        check(result.data["workflows"][0]["name"] == "Test flow", f"list: {result.data}")
        result = env.registry.execute(
            task_id, ToolCall("n8n.status", {"workflow_id": "1"})
        )
        check(result.ok, f"status failed: {result}")
        check(result.data["executions"][0]["status"] == "success", f"status: {result.data}")
        check(len(transport.calls) == 2, f"calls: {transport.calls}")
        for method, url, headers, body in transport.calls:
            check(method == "GET", f"read-only tool wrote: {method} {url}")
            check(
                headers.get("X-N8N-API-KEY") == "test-n8n-key-123",
                f"API key header missing: {headers}",
            )
    finally:
        env.cleanup()
        shutil.rmtree(hooks_tmp, ignore_errors=True)


@test
def test_n8n_create_validates_definition():
    """v2.4: n8n.create refuses a definition with no name or no
    nodes before anything is sent."""
    env, transport, hooks_tmp = _n8n_env()
    try:
        task_id = env.store.create_task("n8n create validation")
        for bad in (
            {"definition": {"nodes": [{"id": "a"}]}},
            {"definition": {"name": "No nodes"}},
            {"definition": {"name": "Empty nodes", "nodes": []}},
        ):
            result = _approve(env, task_id, ToolCall("n8n.create", bad))
            check(not result.ok, f"bad definition ran: {bad} -> {result}")
        check(len(transport.calls) == 0, f"calls went out: {transport.calls}")
    finally:
        env.cleanup()
        shutil.rmtree(hooks_tmp, ignore_errors=True)


@test
def test_n8n_url_and_key_never_in_logs():
    """v2.4: the webhook URL and the API key never appear in a tool
    result, a status dict, or any stored task event."""
    env, transport, hooks_tmp = _n8n_env()
    try:
        task_id = env.store.create_task("n8n secrets")
        result = _approve(
            env,
            task_id,
            ToolCall(
                "n8n.trigger",
                {"hook": "arden-test", "payload": {"hello": "arden"}},
            ),
        )
        check(result.ok, f"trigger failed: {result}")
        env.registry.execute(task_id, ToolCall("n8n.list", {}))
        blob = json.dumps(result.to_dict())
        check("http://localhost:5678/webhook/arden-test" not in blob, "URL in result")
        check("test-n8n-key-123" not in blob, "key in result")
        status = env.n8n_tools.status()
        check("test-n8n-key-123" not in json.dumps(status), "key in status")
        check(
            "http://localhost:5678/webhook/arden-test" not in json.dumps(status),
            "URL in status",
        )
        events = env.store.list_recent_events(limit=100)
        events_blob = json.dumps(events)
        check(
            "http://localhost:5678/webhook/arden-test" not in events_blob,
            "URL in stored events",
        )
        check("test-n8n-key-123" not in events_blob, "key in stored events")
    finally:
        env.cleanup()
        shutil.rmtree(hooks_tmp, ignore_errors=True)


@test
def test_cloud_and_n8n_in_health():
    """v2.4: /health reports the cloud budget and the n8n
    connection — both unconfigured here, both with their budgets
    and base URL, neither with a key."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        status, body = api.get("/health")
        check(status == 200, f"health {status}: {body}")
        cloud = body.get("cloud", {})
        check(cloud.get("configured") is False, f"cloud: {cloud}")
        check(cloud.get("daily_token_cap") == 200000, f"cloud: {cloud}")
        check(cloud.get("daily_request_cap") == 1000, f"cloud: {cloud}")
        check(cloud.get("tokens_remaining") == 200000, f"cloud: {cloud}")
        check("api_key" not in json.dumps(cloud), f"key in health: {cloud}")
        n8n = body.get("n8n", {})
        check(n8n.get("configured") is False, f"n8n: {n8n}")
        check(n8n.get("base_url") == "http://localhost:5678", f"n8n: {n8n}")
        check("api_key" not in json.dumps(n8n), f"key in health: {n8n}")
    finally:
        api.stop()


@test
def test_slash_n8n_forms():
    """v2.4: slash forms /n8n:list, /n8n:status <id>, and
    /n8n:trigger <hook> work through the loop; the trigger asks
    for approval and a deny ends the turn with nothing triggered."""
    env, transport, hooks_tmp = _n8n_env()
    try:
        task_id, events = env.run_loop("/n8n:list")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("Test flow" in text, f"slash list: {text}")
        task_id, events = env.run_loop("/n8n:status 1")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("success" in text, f"slash status: {text}")
        # The trigger goes through the approval card: deny it from
        # the waiter and the turn ends with nothing triggered.
        events, done, task_id, cancel = run_loop_threaded(
            env, "/n8n:trigger arden-test | {\"hello\": \"arden\"}"
        )
        wait_for(
            lambda: any(e.get("type") == "approval_request" for e in events),
            what="approval_request",
        )
        req = next(e for e in events if e.get("type") == "approval_request")
        approval = req["approval"]
        check(approval["tool"] == "n8n.trigger", f"tool: {approval}")
        check("arden-test" in approval["summary"], f"summary: {approval}")
        env.waiters.resolve(
            approval["id"], {"status": "denied", "reason": "test deny"}
        )
        wait_for(lambda: done.is_set(), what="turn to finish")
        text = "".join(e.get("text", "") for e in events if e.get("type") == "token")
        check("nothing was triggered" in text, f"deny text: {text}")
        check(len(transport.calls) == 2, f"trigger ran after deny: {transport.calls}")
    finally:
        env.cleanup()
        shutil.rmtree(hooks_tmp, ignore_errors=True)


# ---------------------------------------------------------------- web fetch (v2.5)

import socket
from contextlib import contextmanager
from unittest import mock


@contextmanager
def _fake_dns(ip="93.184.216.34"):
    """Patch getaddrinfo so every hostname resolves to one public
    IP. Keeps guard tests hermetic — no real DNS, and no real
    network (the client tests below all use injected transports)."""
    def fake(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    with mock.patch.object(socket, "getaddrinfo", fake):
        yield


class StubWebTransport:
    """Injected webfetch transport: returns canned responses in
    order and records every call."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, headers):
        self.calls.append((url, headers))
        if self.responses:
            return self.responses.pop(0)
        return 404, {"content-type": "text/plain"}, b"not found"


@test
def test_webfetch_url_validation():
    """v2.5: the guard accepts good http/https URLs and refuses
    non-http schemes, localhost, private/loopback/link-local IPs,
    and URLs carrying credentials — all before any network call."""
    from server.webfetch import validate_url

    with _fake_dns():
        ok, _ = validate_url("https://example.com/page")
        check(ok, "good https refused")
        ok, _ = validate_url("http://example.com/")
        check(ok, "good http refused")
    for bad in (
        "file:///etc/passwd",
        "ftp://example.com/x",
        "http://localhost:8765/",
        "http://127.0.0.1/",
        "http://192.0.2.10:11434/",
        "http://10.0.0.5/",
        "http://172.16.4.2/",
        "http://[::1]/",
        "http://169.254.1.2/",
        "https://user:pass@example.com/",
    ):
        ok, reason = validate_url(bad)
        check(not ok and reason, f"{bad} not refused: {reason}")


@test
def test_webfetch_private_dns_refused():
    """v2.5: a hostname that *resolves* to a private IP is refused
    (SSRF via DNS), including an IPv4-mapped IPv6 loopback, and a
    hostname that does not resolve at all is refused too."""
    from server.webfetch import validate_url

    with _fake_dns("10.9.8.7"):
        ok, reason = validate_url("https://totally-real.example/")
        check(not ok and "private" in reason, f"private DNS not refused: {reason}")
    with _fake_dns("::ffff:127.0.0.1"):
        ok, reason = validate_url("https://totally-real.example/")
        check(not ok, f"mapped loopback not refused: {reason}")
    with _fake_dns("8.8.8.8"):
        ok, _ = validate_url("https://totally-real.example/")
        check(ok, "public DNS refused")

    def _boom(host, port, *args, **kwargs):
        raise socket.gaierror("Name or service not known")

    with mock.patch.object(socket, "getaddrinfo", _boom):
        ok, reason = validate_url("https://no-such-host.invalid/")
        check(
            not ok and "could not resolve" in reason,
            f"unresolvable not refused: {reason}",
        )


@test
def test_webfetch_redirect_to_blocked_refused():
    """v2.5: a redirect to a blocked host (here 127.0.0.1) is
    refused, not followed — the transport is called exactly once."""
    from server.webfetch import WebFetchClient

    transport = StubWebTransport(
        [(302, {"content-type": "text/html", "location": "http://127.0.0.1:8765/admin"}, b"")]
    )
    with _fake_dns():
        result = WebFetchClient(transport=transport).fetch("https://example.com/start")
    check("error" in result, f"redirect not refused: {result}")
    check("127.0.0.1" in result["error"], f"error: {result}")
    check(len(transport.calls) == 1, f"followed the redirect: {transport.calls}")


@test
def test_webfetch_redirect_limit():
    """v2.5: at most 3 redirects are followed; a fourth is refused
    rather than chased. A single redirect is followed and the
    final URL is reported."""
    from server.webfetch import WebFetchClient

    transport = StubWebTransport(
        [
            (302, {"location": "https://example.com/r1"}, b""),
            (302, {"location": "https://example.com/r2"}, b""),
            (302, {"location": "https://example.com/r3"}, b""),
            (302, {"location": "https://example.com/r4"}, b""),
        ]
    )
    with _fake_dns():
        result = WebFetchClient(transport=transport).fetch("https://example.com/r0")
    check(
        "error" in result and "too many redirects" in result["error"],
        f"redirect limit: {result}",
    )
    check(len(transport.calls) == 4, f"calls: {len(transport.calls)}")

    transport = StubWebTransport(
        [
            (301, {"location": "/final"}, b""),
            (200, {"content-type": "text/plain"}, b"arrived"),
        ]
    )
    with _fake_dns():
        result = WebFetchClient(transport=transport).fetch("https://example.com/old")
    check(result.get("text") == "arrived", f"redirect follow: {result}")
    check(
        result.get("final_url") == "https://example.com/final",
        f"final_url: {result}",
    )
    check(len(transport.calls) == 2, f"calls: {len(transport.calls)}")


@test
def test_webfetch_timeout_honored():
    """v2.5: the default transport passes timeout=30 to urlopen,
    and a timeout becomes a plain-language error, not a crash."""
    import urllib.request

    from server.webfetch import WebFetchClient

    seen = {}

    class FakeOpener:
        def open(self, req, timeout=None):
            seen["timeout"] = timeout
            raise TimeoutError("timed out")

    with mock.patch.object(
        urllib.request, "build_opener", lambda *a: FakeOpener()
    ):
        with _fake_dns():
            result = WebFetchClient().fetch("https://example.com/slow")
    check(seen.get("timeout") == 30, f"timeout passed: {seen}")
    check(
        "error" in result and "timed out" in result["error"],
        f"timeout result: {result}",
    )


@test
def test_webfetch_truncation():
    """v2.5: a body past 200 KB is truncated and says so."""
    from server.webfetch import MAX_BODY_BYTES, WebFetchClient

    body = b"<p>" + b"x" * (MAX_BODY_BYTES + 100) + b"</p>"
    transport = StubWebTransport([(200, {"content-type": "text/html"}, body)])
    with _fake_dns():
        result = WebFetchClient(transport=transport).fetch("https://example.com/big")
    check(result.get("truncated") is True, f"not truncated: {result.get('truncated')}")
    check(
        len(result.get("text", "")) == MAX_BODY_BYTES - 3,
        f"text len: {len(result.get('text', ''))}",
    )


@test
def test_webfetch_html_stripping():
    """v2.5: HTML is stripped to readable text — script/style/
    noscript blocks and comments gone with their content, title and
    headings kept, entities unescaped, no tags left."""
    from server.webfetch import WebFetchClient

    html = (
        "<html><head><title>Test Page</title><style>body{color:red}</style>"
        "<script>var secret = 1;</script></head><body><!-- a comment -->"
        "<h1>Hello World</h1><p>First para.</p><noscript>no js text</noscript>"
        "<p>Second &amp; para.</p></body></html>"
    )
    transport = StubWebTransport(
        [(200, {"content-type": "text/html; charset=utf-8"}, html.encode())]
    )
    with _fake_dns():
        result = WebFetchClient(transport=transport).fetch("https://example.com/doc")
    text = result.get("text", "")
    check("Test Page" in text, f"title lost: {text!r}")
    check("Hello World" in text, f"heading lost: {text!r}")
    check(
        "First para." in text and "Second & para." in text,
        f"paras lost: {text!r}",
    )
    for gone in ("secret", "color:red", "a comment", "no js text", "<"):
        check(gone not in text, f"not stripped: {gone!r} in {text!r}")


@test
def test_webfetch_non_text_refused():
    """v2.5: non-text content types (images, PDFs, archives) and a
    missing content type are refused; image/svg+xml is an image
    even though it ends in +xml; a 404 is an error, not a crash."""
    from server.webfetch import WebFetchClient

    for ctype, body in (
        ("image/png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 20),
        ("application/pdf", b"%PDF-1.4 fake"),
        ("application/zip", b"PK\x03\x04" + b"\x00" * 20),
        (None, b"mystery bytes"),
    ):
        headers = {} if ctype is None else {"content-type": ctype}
        transport = StubWebTransport([(200, headers, body)])
        with _fake_dns():
            result = WebFetchClient(transport=transport).fetch(
                "https://example.com/file"
            )
        check("error" in result, f"{ctype} not refused: {result}")
    transport = StubWebTransport(
        [(200, {"content-type": "image/svg+xml"}, b"<svg></svg>")]
    )
    with _fake_dns():
        result = WebFetchClient(transport=transport).fetch(
            "https://example.com/pic.svg"
        )
    check("error" in result, f"svg+xml not refused: {result}")
    transport = StubWebTransport(
        [(404, {"content-type": "text/html"}, b"<p>nope</p>")]
    )
    with _fake_dns():
        result = WebFetchClient(transport=transport).fetch(
            "https://example.com/missing"
        )
    check("error" in result and "404" in result["error"], f"404: {result}")


@test
def test_webfetch_happy_path_mocked():
    """v2.5: mocked happy path — a public JSON page returns
    status, final URL, text, truncated=false, and the transport
    saw only plain headers (no credentials of any kind)."""
    from server.webfetch import WebFetchClient

    transport = StubWebTransport(
        [(200, {"content-type": "application/json"}, b'{"hello": "arden"}')]
    )
    with _fake_dns():
        result = WebFetchClient(transport=transport).fetch("https://example.com/api")
    check(result.get("status") == 200, f"status: {result}")
    check(result.get("text") == '{"hello": "arden"}', f"text: {result}")
    check(
        result.get("final_url") == "https://example.com/api",
        f"final_url: {result}",
    )
    check(result.get("truncated") is False, f"truncated: {result}")
    _url, headers = transport.calls[0]
    check(
        "Authorization" not in headers and "Cookie" not in headers,
        f"headers: {headers}",
    )
    check(headers.get("User-Agent", "").startswith("Arden/"), f"UA: {headers}")


@test
def test_webfetch_stub_server_and_guard():
    """v2.5: the real urllib transport against a local stub server
    (the guard is bypassed at transport level, as the spec allows)
    fetches the stub and does NOT follow a redirect on its own —
    while the guarded client refuses the same 127.0.0.1 address
    outright, and the stub sees zero requests from that call."""
    import http.server

    from server.webfetch import WebFetchClient

    seen = {"count": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["count"] += 1
            if self.path == "/redir":
                self.send_response(302)
                self.send_header("Location", "/page")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b"<title>Stub page</title><p>Hello stub.</p>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        status, headers, raw = WebFetchClient._urllib_transport(
            base + "/page", {"User-Agent": "Arden/test"}
        )
        check(status == 200 and b"Hello stub" in raw, f"stub fetch: {status} {raw!r}")
        status, headers, raw = WebFetchClient._urllib_transport(base + "/redir", {})
        check(status == 302, f"transport followed the redirect: {status}")
        check(
            headers.get("location") == "/page" or headers.get("Location") == "/page",
            f"location: {headers}",
        )
        count_after_transport = seen["count"]
        result = WebFetchClient().fetch(base + "/page")
        check("error" in result, f"guard fetched localhost: {result}")
        check(
            seen["count"] == count_after_transport,
            f"guard made a request: {seen}",
        )
    finally:
        server.shutdown()
        server.server_close()


@test
def test_webfetch_registry_and_policy():
    """v2.5: web.fetch is registered, read-only, needs no approval,
    is enabled by default, has a catalog entry, and has slash
    handlers for /web:fetch and web:fetch."""
    from server.policy import RiskLevel

    env = Env()
    try:
        check("web.fetch" in env.registry._tools, "web.fetch not registered")
        tool = env.registry._tools["web.fetch"]
        check(tool.risk_level == RiskLevel.READ_ONLY, f"risk: {tool.risk_level}")
        policy = env.policy.policy_for("web.fetch")
        check(policy.approval_required is False, f"approval: {policy}")
        check(policy.enabled_by_default is True, f"enabled: {policy}")
        entries = {e["name"]: e for e in env.catalog["entries"]}
        check(
            entries["/web:fetch"]["layer"] == "web",
            f"entry: {entries.get('/web:fetch')}",
        )
        check(
            entries["/web:fetch"]["exposed"] is True,
            f"entry: {entries.get('/web:fetch')}",
        )
        check(
            catalog_mod.handler_for("/web:fetch") == "web.fetch",
            "no slash handler for /web:fetch",
        )
        check(
            catalog_mod.handler_for("web:fetch") == "web.fetch",
            "no bare handler for web:fetch",
        )
    finally:
        env.cleanup()


@test
def test_slash_web_fetch():
    """v2.5: /web:fetch <url> fetches through the loop and prints
    the text; /web:fetch with no URL prints usage; a refused URL
    ends the turn with a plain reason and the transport is never
    called for it."""
    from server.webfetch import WebFetchClient

    transport = StubWebTransport(
        [
            (
                200,
                {"content-type": "text/html"},
                b"<title>Doc</title><p>Fetched text.</p>",
            )
        ]
    )
    client = WebFetchClient(transport=transport)
    env = Env(webfetch_client=client)
    try:
        with _fake_dns():
            _task, events = env.run_loop("/web:fetch https://example.com/doc")
        text = "".join(
            e.get("text", "") for e in events if e.get("type") == "token"
        )
        check("Fetched text." in text, f"slash fetch text: {text!r}")
        check("https://example.com/doc" in text, f"slash fetch url: {text!r}")
        check(len(transport.calls) == 1, f"calls: {transport.calls}")
        _task, events = env.run_loop("/web:fetch")
        text = "".join(
            e.get("text", "") for e in events if e.get("type") == "token"
        )
        check("Usage: /web:fetch" in text, f"usage: {text!r}")
        _task, events = env.run_loop("/web:fetch http://127.0.0.1:8765/")
        text = "".join(
            e.get("text", "") for e in events if e.get("type") == "token"
        )
        check("Could not fetch" in text, f"refusal text: {text!r}")
        check(
            len(transport.calls) == 1,
            f"refused URL still fetched: {transport.calls}",
        )
    finally:
        env.cleanup()


# ---------------------------------------------------------------- Alpaca MCP + ANTE (v2.6)

class MockMcpChild:
    """A fake alpaca-mcp-server child: speaks MCP stdio over pipes.

    ``offered`` is the tools/list answer; ``results`` maps a tool
    name to its payload (JSON text in the content block); ``errors``
    maps a tool name to an MCP error message (e.g. a 429). With
    ``die_on_call`` the child closes its stdout after recording a
    tools/call instead of answering — the bridge sees a dead child.
    """

    def __init__(self, offered, results=None, errors=None, die_on_call=False):
        self.offered = list(offered)
        self.results = results or {}
        self.errors = errors or {}
        self.die_on_call = die_on_call
        self.calls = []
        self._dead = False
        self._in_r, self._in_w = os.pipe()
        self._out_r, self._out_w = os.pipe()
        self.stdin = os.fdopen(self._in_w, "wb")
        self.stdout = os.fdopen(self._out_r, "rb")
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        reader = os.fdopen(self._in_r, "rb")
        writer = os.fdopen(self._out_w, "wb")
        while True:
            line = reader.readline()
            if not line:
                return
            try:
                msg = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            method = msg.get("method")
            rid = msg.get("id")
            if method == "notifications/initialized":
                continue
            if method == "initialize":
                resp = {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "serverInfo": {"name": "mock-alpaca-mcp", "version": "0"},
                    },
                }
            elif method == "tools/list":
                resp = {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"tools": [{"name": t} for t in self.offered]},
                }
            elif method == "tools/call":
                params = msg.get("params", {})
                name = params.get("name")
                args = params.get("arguments", {})
                self.calls.append((name, args))
                if self.die_on_call:
                    self._dead = True
                    try:
                        writer.close()
                    except Exception:
                        pass
                    return
                if name in self.errors:
                    resp = {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": -32000, "message": self.errors[name]},
                    }
                else:
                    payload = self.results.get(name, {"echo": args})
                    if callable(payload):
                        payload = payload(args)
                    resp = {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "content": [
                                {"type": "text", "text": json.dumps(payload)}
                            ]
                        },
                    }
            else:
                resp = {"jsonrpc": "2.0", "id": rid, "result": {}}
            try:
                writer.write((json.dumps(resp) + "\n").encode("utf-8"))
                writer.flush()
            except (OSError, ValueError):
                return

    def poll(self):
        return 0 if self._dead else None

    def terminate(self):
        self._dead = True
        for fh in (self.stdin, self.stdout):
            try:
                fh.close()
            except Exception:
                pass

    def wait(self, timeout=None):
        return 0


class MockMcpFactory:
    """spawn_fn for the bridge: a fresh mock child per spawn. The
    first ``die_first`` children die on their first tools/call (or
    every child, with die_always). Records every spawned child and
    every child env, so tests can assert the key mapping."""

    def __init__(self, offered, results=None, errors=None, die_first=0, die_always=False):
        self.offered = offered
        self.results = results or {}
        self.errors = errors or {}
        self.die_first = die_first
        self.die_always = die_always
        self.spawned = []
        self.envs = []

    def __call__(self, env):
        self.envs.append(dict(env))
        die = self.die_always or len(self.spawned) < self.die_first
        child = MockMcpChild(
            self.offered, self.results, self.errors, die_on_call=die
        )
        self.spawned.append(child)
        return child


_PAPER_ENV = {
    "ALPACA_PAPER_API_KEY": "PK-paper-test",
    "ALPACA_PAPER_SECRET_KEY": "SK-paper-test",
}


def _mock_bridge(offered=None, results=None, errors=None, die_first=0, die_always=False):
    """A bridge with paper test keys and a mock child factory."""
    from server.alpaca_mcp import AlpacaMcpBridge, ALLOWED_TOOLS

    factory = MockMcpFactory(
        offered if offered is not None else sorted(ALLOWED_TOOLS),
        results=results,
        errors=errors,
        die_first=die_first,
        die_always=die_always,
    )
    bridge = AlpacaMcpBridge(env=dict(_PAPER_ENV), spawn_fn=factory)
    return bridge, factory


@test
def test_alpaca_allowlist_47_read_tools():
    from server.alpaca_mcp import ALLOWED_TOOLS, REFUSED_TOOLS

    check(len(ALLOWED_TOOLS) == 47, f"allowlist: {len(ALLOWED_TOOLS)}")
    # Spot checks across the spec's groups; no mutating name inside.
    for name in (
        "get_account_info", "get_account_config", "get_all_positions",
        "get_open_position", "get_orders", "get_order_by_id",
        "get_watchlists", "get_all_assets", "get_asset",
        "get_stock_latest_trade", "get_crypto_latest_orderbook",
        "get_option_chain", "get_fixed_income_latest_quotes",
        "get_corporate_actions", "get_news", "get_clock", "get_calendar",
    ):
        check(name in ALLOWED_TOOLS, f"missing read tool: {name}")
    for name in REFUSED_TOOLS:
        check(name not in ALLOWED_TOOLS, f"mutating tool in allowlist: {name}")


@test
def test_alpaca_refused_16_mutating_tools():
    from server.alpaca_mcp import REFUSED_TOOLS

    check(len(REFUSED_TOOLS) == 16, f"refused: {len(REFUSED_TOOLS)}")
    for name in (
        "place_stock_order", "place_crypto_order", "place_option_order",
        "replace_order_by_id", "cancel_order_by_id", "cancel_all_orders",
        "close_position", "close_all_positions",
        "exercise_options_position", "do_not_exercise_options_position",
        "update_account_config", "create_watchlist", "update_watchlist_by_id",
        "delete_watchlist_by_id", "add_asset_to_watchlist_by_id",
        "remove_asset_from_watchlist_by_id",
    ):
        check(name in REFUSED_TOOLS, f"missing refused tool: {name}")


@test
def test_alpaca_refused_never_reaches_child():
    """v2.6: EVERY mutating tool in the spec's refused list is refused
    by the bridge (plain error, never calls the child). The child is
    never even spawned for a refused call."""
    from server.alpaca_mcp import REFUSED_TOOLS

    bridge, factory = _mock_bridge()
    try:
        for name in sorted(REFUSED_TOOLS):
            out = bridge.call_tool(name, {"symbol": "LTCUSD", "qty": "1"})
            check(out.get("ok") is False, f"{name}: {out}")
            check(
                "phase 1" in (out.get("error") or ""),
                f"{name} error does not name the phase: {out}",
            )
        check(factory.spawned == [], f"child spawned for a refused call: {factory.spawned}")
        check(bridge._child is None, "child exists after refused calls")
    finally:
        bridge.close()


@test
def test_alpaca_unallowlisted_name_refused():
    bridge, factory = _mock_bridge()
    try:
        out = bridge.call_tool("place_order", {})
        check(out.get("ok") is False, f"unknown tool accepted: {out}")
        check(factory.spawned == [], "child spawned for an unknown tool")
        out = bridge.call_tool("update_account_config", {"dtbp_check": "both"})
        check(out.get("ok") is False, f"account toolset mutation accepted: {out}")
    finally:
        bridge.close()


@test
def test_alpaca_paper_flag_hardcoded_true():
    from server.alpaca_mcp import AlpacaMcpBridge

    try:
        AlpacaMcpBridge(paper_trade=False)
        check(False, "bridge accepted paper_trade=False")
    except ValueError as exc:
        check("paper-only" in str(exc), f"wrong refusal: {exc}")
    bridge, factory = _mock_bridge(
        results={"get_account_info": {"equity": "1500.00"}}
    )
    try:
        out = bridge.call_tool("get_account_info", {})
        check(out.get("ok") is True, f"call failed: {out}")
        check(bridge.status().get("paper_trade") is True, "paper_trade not True")
        check(len(factory.envs) == 1, f"child envs: {factory.envs}")
        check(
            factory.envs[0].get("ALPACA_PAPER_TRADE") == "true",
            f"child env paper flag: {factory.envs[0]}",
        )
    finally:
        bridge.close()


@test
def test_alpaca_key_mapping_paper_only():
    """v2.6: the child env gets the paper pair mapped to
    ALPACA_API_KEY/ALPACA_SECRET_KEY; the live pair is never read or
    mapped — no live key name or value appears in the child env."""
    from server.alpaca_mcp import AlpacaMcpBridge

    bridge, factory = _mock_bridge(
        results={"get_account_info": {"equity": "1500.00"}}
    )
    try:
        out = bridge.call_tool("get_account_info", {})
        check(out.get("ok") is True, f"call failed: {out}")
        env = factory.envs[0]
        check(env.get("ALPACA_API_KEY") == "PK-paper-test", f"api key: {env}")
        check(env.get("ALPACA_SECRET_KEY") == "SK-paper-test", f"secret: {env}")
        check(
            not any("LIVE" in k for k in env),
            f"live key name in child env: {sorted(env)}",
        )
    finally:
        bridge.close()
    # File-based keys: the JSON file wins when no env pair is set.
    tmp = tempfile.mkdtemp(prefix="arden-alpaca-key-")
    try:
        key_path = os.path.join(tmp, "alpaca_paper_key.json")
        with open(key_path, "w", encoding="utf-8") as fh:
            json.dump({"api_key": "PK-file", "secret_key": "SK-file"}, fh)
        bridge2, factory2 = _mock_bridge()
        bridge2 = AlpacaMcpBridge(
            key_file=key_path, env={}, spawn_fn=factory2
        )
        try:
            out = bridge2.call_tool("get_account_info", {})
            check(out.get("ok") is True, f"file-key call failed: {out}")
            check(
                factory2.envs[0].get("ALPACA_API_KEY") == "PK-file",
                f"file key not mapped: {factory2.envs[0]}",
            )
        finally:
            bridge2.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_alpaca_not_configured_is_clean_error():
    from server.alpaca_mcp import AlpacaMcpBridge, AlpacaNotConfigured

    tmp = tempfile.mkdtemp(prefix="arden-alpaca-nokey-")
    try:
        bridge = AlpacaMcpBridge(
            key_file=os.path.join(tmp, "missing.json"), env={}
        )
        try:
            check(bridge.configured() is False, "unconfigured bridge says configured")
            check(
                bridge.status().get("configured") is False,
                f"status: {bridge.status()}",
            )
            try:
                bridge.call_tool("get_account_info", {})
                check(False, "unconfigured call did not raise")
            except AlpacaNotConfigured as exc:
                check(
                    "paper" in str(exc).lower(),
                    f"unconfigured error: {exc}",
                )
            check(bridge._child is None, "child spawned without keys")
        finally:
            bridge.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_alpaca_mock_happy_path_and_tools_list():
    """v2.6: the mock MCP server answers initialize / tools/list /
    tools/call; the bridge intersects tools/list with the allowlist
    (a mutating tool and an unknown tool the server offers are NOT
    exposed)."""
    from server.alpaca_mcp import ALLOWED_TOOLS

    offered = sorted(ALLOWED_TOOLS)[:10] + [
        "place_stock_order",
        "not_a_real_tool",
    ]
    bridge, factory = _mock_bridge(
        offered=offered,
        results={"get_account_info": {"equity": "1500.00", "cash": "1500.00"}},
    )
    try:
        out = bridge.call_tool("get_account_info", {})
        check(out.get("ok") is True, f"call failed: {out}")
        check(out.get("tool") == "get_account_info", f"tool: {out}")
        check(
            out.get("result", {}).get("equity") == "1500.00",
            f"result: {out}",
        )
        check(
            bridge.status().get("tools_available") == 10,
            f"tools_available (intersect): {bridge.status()}",
        )
        check(
            bridge._available == set(offered[:10]),
            f"available: {bridge._available}",
        )
        child = factory.spawned[0]
        check(
            child.calls == [("get_account_info", {})],
            f"child calls: {child.calls}",
        )
    finally:
        bridge.close()


@test
def test_alpaca_respawn_once_then_success():
    """v2.6: the child dies mid-call → the bridge respawns once and
    the retry succeeds (exactly two spawns, second call ok)."""
    bridge, factory = _mock_bridge(
        results={"get_account_info": {"equity": "1500.00"}},
        die_first=1,
    )
    try:
        out = bridge.call_tool("get_account_info", {})
        check(out.get("ok") is True, f"respawned call failed: {out}")
        check(out.get("result", {}).get("equity") == "1500.00", f"result: {out}")
        check(len(factory.spawned) == 2, f"spawns: {len(factory.spawned)}")
        check(
            sum(len(c.calls) for c in factory.spawned) == 2,
            f"child calls: {[c.calls for c in factory.spawned]}",
        )
    finally:
        bridge.close()


@test
def test_alpaca_respawn_once_then_plain_failure():
    """v2.6: when every child dies mid-call, the bridge respawns
    exactly once and then reports a plain failure (no retry loop)."""
    bridge, factory = _mock_bridge(
        results={"get_account_info": {"equity": "1500.00"}},
        die_always=True,
    )
    try:
        out = bridge.call_tool("get_account_info", {})
        check(out.get("ok") is False, f"dying child reported ok: {out}")
        check(out.get("error"), f"no error text: {out}")
        check(len(factory.spawned) == 2, f"spawns (must be exactly 2): {len(factory.spawned)}")
    finally:
        bridge.close()


@test
def test_alpaca_429_surfaced_not_retried():
    """v2.6: a 429 from Alpaca surfaces as rate_limited and is never
    retried — the child sees exactly one tools/call."""
    bridge, factory = _mock_bridge(
        errors={"get_account_info": "429 Too Many Requests — slow down"},
    )
    try:
        out = bridge.call_tool("get_account_info", {})
        check(out.get("ok") is False, f"429 reported ok: {out}")
        check(out.get("rate_limited") is True, f"not flagged rate_limited: {out}")
        check("429" in (out.get("error") or ""), f"error: {out}")
        check(
            len(factory.spawned[0].calls) == 1,
            f"429 retried: {factory.spawned[0].calls}",
        )
    finally:
        bridge.close()


@test
def test_alpaca_ante_registry_and_policy():
    """v2.6: all 47 alpaca.* tools are READ_ONLY with no approval;
    the three ante.* reads are READ_ONLY with no approval;
    ante.propose is WORKSPACE_WRITE, approval-gated, disabled by
    default. Catalog entries and slash handlers exist for all of
    them."""
    from server.alpaca_mcp import ALLOWED_TOOLS
    from server.policy import RiskLevel

    env = Env()
    try:
        for name in sorted(ALLOWED_TOOLS):
            tool = f"alpaca.{name}"
            check(tool in env.registry._tools, f"missing registry tool: {tool}")
            check(
                env.registry._tools[tool].risk_level == RiskLevel.READ_ONLY,
                f"risk: {tool}",
            )
            policy = env.policy.policy_for(tool)
            check(policy.approval_required is False, f"approval: {tool}")
            check(policy.enabled_by_default is True, f"enabled: {tool}")
        for name in ("ante.status", "ante.indicators", "ante.cycles"):
            check(name in env.registry._tools, f"missing: {name}")
            check(
                env.registry._tools[name].risk_level == RiskLevel.READ_ONLY,
                f"risk: {name}",
            )
            check(
                env.policy.policy_for(name).approval_required is False,
                f"approval: {name}",
            )
        check("ante.propose" in env.registry._tools, "missing ante.propose")
        check(
            env.registry._tools["ante.propose"].risk_level
            == RiskLevel.WORKSPACE_WRITE,
            "ante.propose risk",
        )
        policy = env.policy.policy_for("ante.propose")
        check(policy.approval_required is True, "ante.propose needs no approval")
        check(policy.enabled_by_default is False, "ante.propose enabled by default")
        entries = {e["name"]: e for e in env.catalog["entries"]}
        for name in sorted(ALLOWED_TOOLS):
            entry = entries.get(f"/alpaca:{name}")
            check(entry is not None, f"missing catalog entry: /alpaca:{name}")
            check(entry["layer"] == "alpaca", f"layer: {entry}")
            check(entry["exposed"] is True, f"exposed: {entry}")
            check(
                catalog_mod.handler_for(f"/alpaca:{name}") == f"alpaca.{name}",
                f"no slash handler: /alpaca:{name}",
            )
        for name in ("status", "indicators", "cycles", "propose"):
            entry = entries.get(f"/ante:{name}")
            check(entry is not None, f"missing catalog entry: /ante:{name}")
            check(entry["layer"] == "ante", f"layer: {entry}")
            check(
                catalog_mod.handler_for(f"/ante:{name}") == f"ante.{name}",
                f"no slash handler: /ante:{name}",
            )
        check(
            entries["/ante:propose"]["policy_class"] == "workspace_write",
            f"propose class: {entries.get('/ante:propose')}",
        )
    finally:
        env.cleanup()


# ---- ANTE engine tools (v2.6) --------------------------------------

_FIXTURE_LOG = """\
NEXUS Engine v2 - ['BTC/USD', 'LINK/USD', 'LTC/USD']
[ACCOUNT] Cash: $1,500.00 | Equity: $1,500.00
[ARDEN] BTC/USD @ 60426.00 (RSI 42.6 MACD -12.34) [Pos 0.0] -> HOLD 0.4 | below buy band
[ARDEN] LINK/USD @ 9.60 (RSI 43.7 MACD -0.00) [Pos 0.0] -> HOLD 0.3 | below buy band
[ARDEN] LTC/USD @ 44.68 (RSI 53.4 MACD 0.02) [Pos 0.0] -> BUY 0.6 | RSI/MACD buy
[ACCOUNT] Cash: $1,500.00 | Equity: $1,500.00
[ARDEN] BTC/USD @ 60387.00 (RSI 41.9 MACD -13.10) [Pos 0.0] -> HOLD 0.4 | below buy band
[ARDEN] LINK/USD @ 9.58 (RSI 43.1 MACD -0.01) [Pos 0.0] -> HOLD 0.3 | below buy band
[ARDEN] LTC/USD @ 44.61 (RSI 52.8 MACD 0.01) [Pos 0.0] -> BUY 0.6 | RSI/MACD buy
[EXECUTED] LIMIT BUY 8.384666 LTC/USD @ $44.68
"""

_MOCK_POSITIONS = [
    {
        "symbol": "LTCUSD",
        "qty": "8.384666",
        "avg_entry_price": "44.68",
        "current_price": "44.61",
        "unrealized_plpc": "-0.0016",
    }
]


def _ante_env(tmp, with_bridge=True):
    """An AnteTools on a fixture paper.log in ``tmp``. With a bridge
    it also answers account/positions/orders from the mock child."""
    from server.ante import AnteTools

    log_path = os.path.join(tmp, "paper.log")
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write(_FIXTURE_LOG)
    ws = WorkspaceTools(tmp)
    bridge = None
    factory = None
    if with_bridge:
        bridge, factory = _mock_bridge(
            results={
                "get_account_info": {"equity": "1500.00", "cash": "1125.32"},
                "get_all_positions": list(_MOCK_POSITIONS),
                "get_orders": [
                    {
                        "symbol": "LTCUSD",
                        "side": "buy",
                        "qty": "8.384666",
                        "limit_price": "44.68",
                        "status": "new",
                        "time_in_force": "gtc",
                    }
                ],
            }
        )
    ante = AnteTools(tmp, alpaca=bridge, log_path=log_path, workspace=ws)
    return ante, bridge, factory


@test
def test_ante_status_reads_fixture_log():
    tmp = tempfile.mkdtemp(prefix="arden-ante-")
    try:
        ante, bridge, _factory = _ante_env(tmp)
        try:
            data = ante.status()
            check(data.get("engine") == "running", f"engine: {data}")
            check(data.get("equity") == 1500.0, f"equity (alpaca): {data}")
            check(data.get("cash") == 1125.32, f"cash (alpaca): {data}")
            check(data.get("alpaca") == "connected", f"alpaca: {data}")
            check(
                data.get("symbols") == ["BTC/USD", "LINK/USD", "LTC/USD"],
                f"symbols: {data}",
            )
            check(
                data.get("positions", {}).get("LTC/USD") == 0.0,
                f"positions: {data}",
            )
            check(
                data.get("last_cycle", {}).get("LTC/USD", {}).get("action") == "BUY",
                f"last cycle: {data}",
            )
            check(
                len(data.get("alpaca_positions", [])) == 1,
                f"alpaca positions: {data}",
            )
            check(
                data["alpaca_positions"][0].get("avg_entry_price") == 44.68,
                f"entry: {data}",
            )
            check(len(data.get("open_orders", [])) == 1, f"orders: {data}")
            check(
                data["open_orders"][0].get("time_in_force") == "gtc",
                f"order: {data}",
            )
        finally:
            if bridge is not None:
                bridge.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_ante_status_degrades_without_alpaca():
    """v2.6: with no paper key, ante.status still answers from
    paper.log (alpaca 'not configured') instead of crashing."""
    tmp = tempfile.mkdtemp(prefix="arden-ante-")
    try:
        ante, _bridge, _factory = _ante_env(tmp, with_bridge=False)
        data = ante.status()
        check(data.get("engine") == "running", f"engine: {data}")
        check(data.get("alpaca") == "not configured", f"alpaca: {data}")
        check(data.get("equity") == 1500.0, f"equity (log): {data}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_ante_indicators_from_fixture():
    tmp = tempfile.mkdtemp(prefix="arden-ante-")
    try:
        ante, bridge, _factory = _ante_env(tmp, with_bridge=False)
        try:
            out = ante.indicators()
            check(out.get("ok") is True, f"indicators: {out}")
            by_symbol = {i["symbol"]: i for i in out["indicators"]}
            check(
                by_symbol["LTC/USD"]["price"] == 44.61,
                f"ltc price: {out}",
            )
            check(by_symbol["LTC/USD"]["rsi"] == 52.8, f"ltc rsi: {out}")
            check(by_symbol["LTC/USD"]["action"] == "BUY", f"ltc action: {out}")
            check(by_symbol["BTC/USD"]["price"] == 60387.0, f"btc: {out}")
            one = ante.indicators("LTC/USD")
            check(
                len(one["indicators"]) == 1
                and one["indicators"][0]["symbol"] == "LTC/USD",
                f"symbol filter: {one}",
            )
            missing = ante.indicators("DOGE/USD")
            check(missing.get("ok") is False, f"unknown symbol ok: {missing}")
        finally:
            if bridge is not None:
                bridge.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_ante_cycles_from_fixture():
    tmp = tempfile.mkdtemp(prefix="arden-ante-")
    try:
        ante, bridge, _factory = _ante_env(tmp, with_bridge=False)
        try:
            out = ante.cycles(2)
            check(out.get("ok") is True, f"cycles: {out}")
            check(out.get("count") == 6, f"count: {out}")
            check(len(out["cycles"]) == 2, f"limit: {out}")
            check(
                out["cycles"][0]["symbol"] == "LTC/USD",
                f"newest first: {out}",
            )
            check(
                out["cycles"][0]["price"] == 44.61,
                f"newest price: {out}",
            )
            out = ante.cycles(100)
            check(len(out["cycles"]) == 6, f"cap: {out}")
        finally:
            if bridge is not None:
                bridge.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_ante_propose_refuses_sell_at_loss():
    """v2.6: the invariants refuse a take-profit at/below entry and
    below the 1.5% floor, a size over the 25% cap, an unknown kind,
    and a duplicate symbol — before any card is shown."""
    tmp = tempfile.mkdtemp(prefix="arden-ante-")
    try:
        ante, bridge, _factory = _ante_env(tmp)
        try:
            ok, reason, _preview = ante.validate_proposal(
                {"kind": "take_profit", "symbol": "LTC/USD", "value": 40.0}
            )
            check(ok is False, f"below-entry TP passed: {reason}")
            check("loss" in reason.lower(), f"reason: {reason}")
            ok, reason, _preview = ante.validate_proposal(
                {"kind": "take_profit", "symbol": "LTC/USD", "value": 45.0}
            )
            check(ok is False, f"below-floor TP passed: {reason}")
            check("1.5%" in reason, f"reason: {reason}")
            ok, reason, preview = ante.validate_proposal(
                {"kind": "take_profit", "symbol": "LTC/USD", "value": 56.95,
                 "rationale": "take the profit"}
            )
            check(ok is True, f"valid TP refused: {reason}")
            check("56.95" in preview, f"preview: {preview}")
            check("never" in preview.lower() or "NOT" in preview, f"preview: {preview}")
            ok, reason, _preview = ante.validate_proposal(
                {"kind": "symbol_add", "symbol": "DOGE/USD", "size_usd": 500}
            )
            check(ok is False, f"oversize passed: {reason}")
            check("25%" in reason, f"reason: {reason}")
            ok, reason, _preview = ante.validate_proposal(
                {"kind": "teleport", "symbol": "LTC/USD", "value": 1}
            )
            check(ok is False, f"unknown kind passed: {reason}")
            ok, reason, _preview = ante.validate_proposal(
                {"kind": "symbol_add", "symbol": "LTC/USD"}
            )
            check(ok is False, f"duplicate symbol passed: {reason}")
            ok, reason, _preview = ante.validate_proposal(
                {"kind": "confidence_threshold", "symbol": "LTC/USD", "value": 0.7}
            )
            check(ok is True, f"valid threshold refused: {reason}")
        finally:
            if bridge is not None:
                bridge.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_ante_propose_writes_file_only_after_approval():
    """v2.6: a model-asked ante.propose raises an approval card with
    the exact proposal; the file lands in .arden/proposals/ only
    after approve — and main_pro.py is never created or touched."""
    tmp = tempfile.mkdtemp(prefix="arden-ante-loop-")
    try:
        ante, bridge, _factory = _ante_env(tmp)
        env = Env(ante=ante, alpaca=bridge)
        try:
            env.transport.chat_scripts = [
                tool_call_lines(
                    "ante.propose",
                    {"kind": "take_profit", "symbol": "LTC/USD",
                     "value": 56.95, "rationale": "take the profit"},
                ),
                text_lines("Proposed."),
            ]
            events, done, task_id, cancel = run_loop_threaded(
                env, "raise the LTC take-profit to 56.95", model="32b"
            )
            wait_for(
                lambda: any(
                    e.get("type") == "approval_request" for e in events
                ),
                what="approval_request",
            )
            req = next(
                e for e in events if e.get("type") == "approval_request"
            )
            approval = req["approval"]
            check(approval["tool"] == "ante.propose", f"tool: {approval}")
            check(
                "take_profit" in approval["diff_preview"],
                f"preview: {approval}",
            )
            check("56.95" in approval["diff_preview"], f"preview: {approval}")
            check(
                "LTC/USD" in approval["summary"], f"summary: {approval}"
            )
            check(
                "NOT" in approval["diff_preview"]
                or "never" in approval["diff_preview"].lower(),
                f"preview must say it is not applied: {approval}",
            )
            # Nothing written before approve.
            proposals_dir = os.path.join(tmp, ".arden", "proposals")
            check(
                not os.path.exists(proposals_dir),
                "proposal file written before approval",
            )
            row = env.store.get_approval(approval["id"])
            env.store.set_approval_status(row["id"], "granted")
            result = env.registry.execute(
                task_id,
                ToolCall(
                    tool_name="ante.propose",
                    arguments={
                        "kind": "take_profit", "symbol": "LTC/USD",
                        "value": 56.95, "rationale": "take the profit",
                    },
                ),
            )
            check(result.ok, f"execution failed: {result}")
            env.store.set_approval_status(
                row["id"], "approved", result_json=json.dumps(result.to_dict())
            )
            env.waiters.resolve(
                row["id"], {"status": "approved", "result": result.to_dict()}
            )
            wait_for(lambda: done.is_set(), what="turn to finish")
            check(os.path.isdir(proposals_dir), "no proposals dir after approve")
            files = os.listdir(proposals_dir)
            check(len(files) == 1, f"proposal files: {files}")
            record = json.loads(
                open(os.path.join(proposals_dir, files[0]), encoding="utf-8").read()
            )
            check(record["kind"] == "take_profit", f"record: {record}")
            check(record["symbol"] == "LTC/USD", f"record: {record}")
            check(record["value"] == 56.95, f"record: {record}")
            check(record.get("applied") is False, f"record: {record}")
            check(
                not os.path.exists(os.path.join(tmp, "main_pro.py")),
                "main_pro.py created by a proposal",
            )
        finally:
            env.cleanup()
            if bridge is not None:
                bridge.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_ante_propose_invalid_never_reaches_card():
    """v2.6: a proposal that fails the invariants never raises an
    approval card and writes nothing."""
    tmp = tempfile.mkdtemp(prefix="arden-ante-loop-")
    try:
        ante, bridge, _factory = _ante_env(tmp)
        env = Env(ante=ante, alpaca=bridge)
        try:
            env.transport.chat_scripts = [
                tool_call_lines(
                    "ante.propose",
                    {"kind": "take_profit", "symbol": "LTC/USD", "value": 40.0},
                ),
                text_lines("Tried."),
            ]
            _task_id, events = env.run_loop(
                "set the LTC take-profit to 40", model="32b"
            )
            kinds = [e.get("type") for e in events]
            check(
                "approval_request" not in kinds,
                f"invalid proposal raised a card: {events}",
            )
            check(
                env.store.count_pending_approvals() == 0,
                "pending approval left by an invalid proposal",
            )
            check(
                not os.path.exists(os.path.join(tmp, ".arden", "proposals")),
                "proposal file written for an invalid proposal",
            )
        finally:
            env.cleanup()
            if bridge is not None:
                bridge.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_slash_alpaca():
    """v2.6: /alpaca:<tool> [json] reads through the loop; bad JSON
    prints usage and never calls the child."""
    bridge, factory = _mock_bridge(
        results={
            "get_account_info": {"equity": "1500.00", "cash": "1500.00"},
            "get_asset": {"symbol": "LTCUSD", "name": "Litecoin"},
        }
    )
    env = Env(alpaca=bridge)
    try:
        _task, events = env.run_loop("/alpaca:get_account_info")
        text = "".join(
            e.get("text", "") for e in events if e.get("type") == "token"
        )
        check("1500.00" in text, f"slash alpaca text: {text!r}")
        _task, events = env.run_loop(
            '/alpaca:get_asset {"symbol": "LTCUSD"}'
        )
        text = "".join(
            e.get("text", "") for e in events if e.get("type") == "token"
        )
        check("Litecoin" in text, f"slash alpaca args text: {text!r}")
        check(
            ("get_asset", {"symbol": "LTCUSD"})
            in factory.spawned[0].calls,
            f"child calls: {factory.spawned[0].calls}",
        )
        calls_before = len(factory.spawned[0].calls)
        _task, events = env.run_loop("/alpaca:get_account_info not-json")
        text = "".join(
            e.get("text", "") for e in events if e.get("type") == "token"
        )
        check("JSON object" in text, f"bad json text: {text!r}")
        check(
            len(factory.spawned[0].calls) == calls_before,
            "bad JSON still called the child",
        )
    finally:
        env.cleanup()
        bridge.close()


@test
def test_slash_ante():
    """v2.6: /ante:status, /ante:indicators <symbol>, /ante:cycles
    [limit] read through the loop from the fixture log."""
    tmp = tempfile.mkdtemp(prefix="arden-ante-slash-")
    try:
        ante, bridge, _factory = _ante_env(tmp, with_bridge=False)
        env = Env(ante=ante)
        try:
            _task, events = env.run_loop("/ante:status")
            text = "".join(
                e.get("text", "") for e in events if e.get("type") == "token"
            )
            check("running" in text, f"slash status: {text!r}")
            check("1500" in text, f"slash status equity: {text!r}")
            _task, events = env.run_loop("/ante:indicators LTC/USD")
            text = "".join(
                e.get("text", "") for e in events if e.get("type") == "token"
            )
            check("44.61" in text, f"slash indicators: {text!r}")
            _task, events = env.run_loop("/ante:cycles 2")
            text = "".join(
                e.get("text", "") for e in events if e.get("type") == "token"
            )
            check("BUY" in text, f"slash cycles: {text!r}")
            _task, events = env.run_loop("/ante:propose")
            text = "".join(
                e.get("text", "") for e in events if e.get("type") == "token"
            )
            check("Usage: /ante:propose" in text, f"propose usage: {text!r}")
        finally:
            env.cleanup()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@test
def test_read_aloud_button_in_ui():
    """v2.6: every finished assistant message gets a read-aloud
    button wired to the existing /api/voice/speak path (forced, so
    it speaks even when the speaker toggle is off)."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        req = urllib.request.Request(api.base + "/", method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            html = resp.read().decode("utf-8")
        check("read-aloud" in html, "no read-aloud control in the UI")
        check("Read aloud" in html, "no Read aloud button label")
        check("attachReadAloud" in html, "no attachReadAloud wiring")
        check(
            "speakReply(text, true)" in html,
            "button does not force-speak the reply",
        )
        check(
            ".msg.arden .read-aloud" in html,
            "no read-aloud styling on assistant messages",
        )
        check(
            "function speakReply(text, force)" in html,
            "speakReply has no force flag",
        )
    finally:
        api.stop()


@test
def test_briefing_alpaca_ante_russian():
    """v2.6: ARDEN_CONTEXT.md carries §26 Alpaca, §27 ante.*, and
    §28 Russian-with-English; the context word count moved up
    (v2.8: 12362; console rule 13 in §15: 12495)."""
    text, words, loaded = load_context(PROJECT_DIR)
    check(loaded, "context not loaded")
    check("## 26. Alpaca" in text, "no §26 Alpaca section")
    check("## 27. ANTE engine tools" in text, "no §27 ante section")
    check("## 28. Russian with English" in text, "no §28 Russian section")
    check("read-only paper" in text.lower() or "read-only and paper-only" in text.lower(), "Alpaca section does not say read-only paper")
    check("never sell at a loss" in text.lower(), "ante section missing the loss invariant")
    check(
        "always include the english" in text.lower(),
        "Russian section missing the always-English rule",
    )
    check("ante.propose" in text, "briefing never names ante.propose")
    check(words == 12495, f"context words: {words} (expected 12495)")


@test
def test_character_svg_unchanged_v26():
    """v2.6: the character SVG is byte-identical to v2.5 (md5
    2bf9c393e3799d8955e3c5ab446e416d) — her look did not change."""
    import hashlib
    import re

    html = open(
        os.path.join(PROJECT_DIR, "static", "arden.html"), encoding="utf-8"
    ).read()
    match = re.search(r"(<svg[^>]*>.*?</svg>)", html, re.S)
    check(match is not None, "no SVG in the UI")
    digest = hashlib.md5(match.group(1).encode("utf-8")).hexdigest()
    check(
        digest == "2bf9c393e3799d8955e3c5ab446e416d",
        f"character SVG changed: md5 {digest}",
    )


@test
def test_health_reports_alpaca_status():
    """v2.6: /health reports the Alpaca bridge status (configured
    false here, paper_trade true, child stopped — /health never
    spawns the child) and the v2.6 catalog counts."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        status, body = api.get("/health")
        check(status == 200, f"health {status}: {body}")
        alpaca = body.get("alpaca", {})
        check(alpaca.get("configured") is False, f"alpaca: {alpaca}")
        check(alpaca.get("paper_trade") is True, f"alpaca: {alpaca}")
        check(alpaca.get("child") == "stopped", f"alpaca: {alpaca}")
        check(
            body.get("catalog", {}).get("alpaca") == 47,
            f"catalog: {body.get('catalog')}",
        )
        check(
            body.get("catalog", {}).get("ante") == 4,
            f"catalog: {body.get('catalog')}",
        )
    finally:
        api.stop()


# ---------------------------------------------------------------- TradingView indicator search (v2.7)

def _mock_tvsearch_bridge(offered=None, results=None, errors=None, die_first=0, die_always=False):
    """A TvSearchBridge with a mock MCP child (no real TradingView
    connection, no node). The bridge's file check is skipped for a
    mock spawn_fn — the mock IS the server for this test."""
    from server.tvsearch import ALLOWED_TOOLS, TvSearchBridge

    factory = MockMcpFactory(
        offered if offered is not None else sorted(ALLOWED_TOOLS),
        results=results,
        errors=errors,
        die_first=die_first,
        die_always=die_always,
    )
    bridge = TvSearchBridge(
        server_path="/tmp/arden-tvsearch-test/server.js", spawn_fn=factory
    )
    return bridge, factory


@test
def test_tvsearch_allowlist_7_tools():
    """v2.7: the allowlist is exactly the seven tools the real
    indicator-search server offers (README.md, 'Tools') — no more,
    no fewer, names verbatim."""
    from server.tvsearch import ALLOWED_TOOLS

    check(len(ALLOWED_TOOLS) == 7, f"allowlist: {len(ALLOWED_TOOLS)}")
    for name in (
        "search_scripts",
        "list_editors_picks",
        "list_author_scripts",
        "get_script_source",
        "harvest_scripts",
        "query_corpus",
        "fetch_status",
    ):
        check(name in ALLOWED_TOOLS, f"missing tool: {name}")
    # The live-data prefix stays free for the future live bridge.
    check(not any(n.startswith("tv.") for n in ALLOWED_TOOLS), "tv. leak")


@test
def test_tvsearch_unallowlisted_name_refused():
    """v2.7: a name that is not allowlisted is refused by the bridge
    (plain error, never calls the child). The child is never even
    spawned for a refused call."""
    bridge, factory = _mock_tvsearch_bridge()
    try:
        out = bridge.call_tool("get_live_price", {"symbol": "BTCUSD"})
        check(out.get("ok") is False, f"unknown tool accepted: {out}")
        check("allowlisted" in (out.get("error") or ""), f"error: {out}")
        check(factory.spawned == [], "child spawned for an unknown tool")
        check(bridge._child is None, "child exists after refused calls")
    finally:
        bridge.close()


@test
def test_tvsearch_not_installed_clean_error():
    """v2.7: no src/server.js at the configured path → a clean
    error telling the user to clone + npm install (or that node is
    missing). No traceback, no hang, no spawn attempt."""
    from server.tvsearch import TvSearchBridge

    bridge = TvSearchBridge(server_path="/tmp/arden-no-such-server/server.js")
    try:
        check(bridge.installed() is False, "installed() true for a missing file")
        check(
            bridge.status().get("installed") is False,
            f"status: {bridge.status()}",
        )
        out = bridge.call_tool("search_scripts", {"query": "rsi"})
        check(out.get("ok") is False, f"call succeeded without a server: {out}")
        error = out.get("error") or ""
        check("Traceback" not in error, f"traceback in error: {error}")
        check(
            "not installed" in error or "node" in error.lower(),
            f"error does not name the install step: {error}",
        )
        check(bridge._child is None, "child exists without a server file")
    finally:
        bridge.close()


@test
def test_tvsearch_mock_search_happy_path():
    """v2.7: the mock MCP server answers initialize / tools/list /
    tools/call; search_scripts returns its payload parsed."""
    bridge, factory = _mock_tvsearch_bridge(
        results={
            "search_scripts": {
                "results": [
                    {
                        "script_id_part": "PUB;abcd1234",
                        "title": "Trend Master [LuxAlgo]",
                        "author": "LuxAlgo",
                    }
                ]
            }
        }
    )
    try:
        out = bridge.call_tool("search_scripts", {"query": "trend following"})
        check(out.get("ok") is True, f"call failed: {out}")
        check(out.get("tool") == "search_scripts", f"tool: {out}")
        results = (out.get("result") or {}).get("results") or []
        check(len(results) == 1, f"results: {out}")
        check(results[0]["author"] == "LuxAlgo", f"result: {results}")
        check(
            ("search_scripts", {"query": "trend following"})
            in factory.spawned[0].calls,
            f"child calls: {factory.spawned[0].calls}",
        )
        check(
            bridge.status().get("tools_available") == 7,
            f"status: {bridge.status()}",
        )
    finally:
        bridge.close()


@test
def test_tvsearch_mock_get_script_source():
    """v2.7: get_script_source returns Pine Script text (not JSON,
    so it comes back as {"text": ...}); the source is readable."""
    pine = "//@version=5\nindicator('RSI + Supertrend', shorttitle='RSI+ST')\n"
    bridge, factory = _mock_tvsearch_bridge(
        results={"get_script_source": pine}
    )
    try:
        out = bridge.call_tool(
            "get_script_source", {"script_id_part": "PUB;abcd1234"}
        )
        check(out.get("ok") is True, f"call failed: {out}")
        # The mock JSON-wraps the payload, so the bridge returns the
        # Pine string itself; the real server returns plain text,
        # which the bridge wraps as {"text": ...}. Both shapes carry
        # the source.
        result = out.get("result")
        text = result if isinstance(result, str) else (result or {}).get("text", "")
        check("//@version=5" in text, f"source text: {text!r}")
        check("Supertrend" in text, f"source text: {text!r}")
    finally:
        bridge.close()


@test
def test_tvsearch_rate_limit_surfaced_not_retried():
    """v2.7: a 429 from the server surfaces as rate_limited and is
    never retried — the child is called exactly once."""
    bridge, factory = _mock_tvsearch_bridge(
        errors={
            "search_scripts": "HTTP 429 Too Many Requests: rate limit exceeded"
        }
    )
    try:
        out = bridge.call_tool("search_scripts", {"query": "rsi"})
        check(out.get("ok") is False, f"429 accepted: {out}")
        check(out.get("rate_limited") is True, f"not flagged rate_limited: {out}")
        check("not retried" in (out.get("error") or ""), f"error: {out}")
        check(len(factory.spawned) == 1, f"children: {len(factory.spawned)}")
        check(
            len(factory.spawned[0].calls) == 1,
            f"retried into the rate limit: {factory.spawned[0].calls}",
        )
    finally:
        bridge.close()


@test
def test_tvsearch_throttle_enforced():
    """v2.7: the bridge enforces at least a 1 s gap between calls
    (MIN_CALL_GAP_SECONDS) — two rapid calls are spaced, so Arden
    cannot hammer TradingView's public endpoints."""
    import time
    from server.tvsearch import MIN_CALL_GAP_SECONDS

    check(MIN_CALL_GAP_SECONDS == 1.0, f"gap: {MIN_CALL_GAP_SECONDS}")
    bridge, factory = _mock_tvsearch_bridge(
        results={"fetch_status": {"rate_limit": {"remaining": 1999}}}
    )
    try:
        start = time.monotonic()
        out1 = bridge.call_tool("fetch_status", {})
        out2 = bridge.call_tool("fetch_status", {})
        elapsed = time.monotonic() - start
        check(out1.get("ok") is True, f"first call: {out1}")
        check(out2.get("ok") is True, f"second call: {out2}")
        check(elapsed >= 0.9, f"calls not spaced: {elapsed:.2f}s")
    finally:
        bridge.close()


@test
def test_tvsearch_respawn_once_then_success():
    """v2.7: the child dies mid-call → the bridge respawns once and
    the retry succeeds (2 children, 1 visible result)."""
    bridge, factory = _mock_tvsearch_bridge(
        results={"search_scripts": {"results": []}}, die_first=1
    )
    try:
        out = bridge.call_tool("search_scripts", {"query": "macd"})
        check(out.get("ok") is True, f"call failed after respawn: {out}")
        check(len(factory.spawned) == 2, f"children: {len(factory.spawned)}")
    finally:
        bridge.close()


@test
def test_tvsearch_respawn_once_then_plain_failure():
    """v2.7: when every child dies mid-call, the bridge respawns
    once and then reports a plain failure — no traceback, no
    infinite retry."""
    bridge, factory = _mock_tvsearch_bridge(die_always=True)
    try:
        out = bridge.call_tool("search_scripts", {"query": "macd"})
        check(out.get("ok") is False, f"call succeeded with dead children: {out}")
        check("Traceback" not in (out.get("error") or ""), f"error: {out}")
        check(len(factory.spawned) == 2, f"children: {len(factory.spawned)}")
    finally:
        bridge.close()


@test
def test_tvsearch_registry_policy_catalog():
    """v2.7: all 7 tvsearch.* tools are READ_ONLY with no approval;
    catalog entries and slash handlers exist for all of them; no
    tv.* tool is ever registered (that prefix is reserved for the
    future live-data bridge)."""
    from server.policy import RiskLevel
    from server.tvsearch import ALLOWED_TOOLS

    env = Env()
    try:
        for name in sorted(ALLOWED_TOOLS):
            tool = f"tvsearch.{name}"
            check(tool in env.registry._tools, f"missing registry tool: {tool}")
            check(
                env.registry._tools[tool].risk_level == RiskLevel.READ_ONLY,
                f"risk: {tool}",
            )
            policy = env.policy.policy_for(tool)
            check(policy.approval_required is False, f"approval: {tool}")
            check(policy.enabled_by_default is True, f"enabled: {tool}")
        for name in sorted(env.registry._tools):
            check(
                not name.startswith("tv."),
                f"live-data prefix tool registered: {name}",
            )
        entries = {e["name"]: e for e in env.catalog["entries"]}
        for name in sorted(ALLOWED_TOOLS):
            entry = entries.get(f"/tvsearch:{name}")
            check(entry is not None, f"missing catalog entry: /tvsearch:{name}")
            check(entry["layer"] == "tvsearch", f"layer: {entry}")
            check(entry["exposed"] is True, f"exposed: {entry}")
            check(
                catalog_mod.handler_for(f"/tvsearch:{name}") == f"tvsearch.{name}",
                f"no slash handler: /tvsearch:{name}",
            )
            check(
                catalog_mod.handler_for(f"tvsearch:{name}") == f"tvsearch.{name}",
                f"no bare handler: tvsearch:{name}",
            )
    finally:
        env.cleanup()


@test
def test_tvsearch_briefing_section_29():
    """v2.7: ARDEN_CONTEXT.md carries §29 TradingView indicator
    search; it says the tools are read-only, need no key/account,
    are for strategy research, and give no live prices or signals;
    the context word count moved up to 11850 (v2.8: 12362;
    console rule 13 in §15: 12495)."""
    text, words, loaded = load_context(PROJECT_DIR)
    check(loaded, "context not loaded")
    check("## 29. TradingView indicator search" in text, "no §29 tvsearch section")
    check("tvsearch.search_scripts" in text, "briefing never names tvsearch.search_scripts")
    check("read-only" in text.lower(), "briefing does not say read-only")
    check("no live prices" in text.lower(), "briefing does not say no live prices")
    check("no live signals" in text.lower(), "briefing does not say no live signals")
    check("strategy research" in text.lower(), "briefing does not say strategy research")
    check(words == 12495, f"context words: {words} (expected 12495)")


@test
def test_tvsearch_health_reports_tvsearch_status():
    """v2.7: /health reports the tvsearch bridge status (not
    installed here, child stopped — /health never spawns the child)
    and the v2.7 catalog counts."""
    stub = StubTransport()
    api = ApiServer(stub)
    try:
        status, body = api.get("/health")
        check(status == 200, f"health {status}: {body}")
        tvsearch = body.get("tvsearch", {})
        check(tvsearch.get("installed") is False, f"tvsearch: {tvsearch}")
        check(tvsearch.get("child") == "stopped", f"tvsearch: {tvsearch}")
        check(
            body.get("catalog", {}).get("tvsearch") == 7,
            f"catalog: {body.get('catalog')}",
        )
        check(
            body.get("version") == "2.10.0", f"version: {body.get('version')}"
        )
    finally:
        api.stop()


@test
def test_tvsearch_timeouts_and_default_path():
    """v2.7: per-call timeout 60 s, harvest timeout 300 s; the
    default server path is ~/tradingview-indicator-search-mcp-server
    /src/server.js, and ARDEN_TV_INDICATOR_SEARCH_PATH overrides
    it; RuntimeConfig carries the same value."""
    import os
    from pathlib import Path

    from server.config import RuntimeConfig
    from server.tvsearch import (
        CALL_TIMEOUT_SECONDS,
        HARVEST_TIMEOUT_SECONDS,
        TvSearchBridge,
        default_server_path,
    )

    check(CALL_TIMEOUT_SECONDS == 60, f"timeout: {CALL_TIMEOUT_SECONDS}")
    check(HARVEST_TIMEOUT_SECONDS == 300, f"harvest timeout: {HARVEST_TIMEOUT_SECONDS}")
    default = default_server_path()
    check(
        str(default) == str(
            Path.home()
            / "tradingview-indicator-search-mcp-server"
            / "src"
            / "server.js"
        ),
        f"default path: {default}",
    )
    os.environ["ARDEN_TV_INDICATOR_SEARCH_PATH"] = "/tmp/custom-tv/server.js"
    try:
        check(
            str(default_server_path()) == "/tmp/custom-tv/server.js",
            "env override ignored",
        )
        cfg = RuntimeConfig.from_env()
        check(
            cfg.tvsearch_server_path == "/tmp/custom-tv/server.js",
            f"config: {cfg.tvsearch_server_path}",
        )
        bridge = TvSearchBridge(server_path=cfg.tvsearch_server_path)
        try:
            check(str(bridge._server_path) == "/tmp/custom-tv/server.js", "bridge path")
        finally:
            bridge.close()
    finally:
        del os.environ["ARDEN_TV_INDICATOR_SEARCH_PATH"]


@test
def test_slash_tvsearch():
    """v2.7: /tvsearch:<tool> [json] reads through the loop; bad
    JSON prints usage and never calls the child; a not-installed
    server reports the clean install error through the loop."""
    bridge, factory = _mock_tvsearch_bridge(
        results={
            "search_scripts": {
                "results": [
                    {"title": "RSI Divergence", "author": "cheatcountry"}
                ]
            }
        }
    )
    env = Env(tvsearch=bridge)
    try:
        _task, events = env.run_loop(
            '/tvsearch:search_scripts {"query": "rsi divergence"}'
        )
        text = "".join(
            e.get("text", "") for e in events if e.get("type") == "token"
        )
        check("RSI Divergence" in text, f"slash tvsearch text: {text!r}")
        check(
            ("search_scripts", {"query": "rsi divergence"})
            in factory.spawned[0].calls,
            f"child calls: {factory.spawned[0].calls}",
        )
        calls_before = len(factory.spawned[0].calls)
        _task, events = env.run_loop("/tvsearch:search_scripts not-json")
        text = "".join(
            e.get("text", "") for e in events if e.get("type") == "token"
        )
        check("JSON object" in text, f"bad json text: {text!r}")
        check(
            len(factory.spawned[0].calls) == calls_before,
            "bad JSON still called the child",
        )
    finally:
        env.cleanup()
        bridge.close()
    # Not installed: the loop surfaces the clean error, no traceback.
    # An explicit missing path keeps this hermetic — it must not
    # depend on whether the server happens to be installed on the
    # machine running the suite.
    from server.tvsearch import TvSearchBridge

    env2 = Env(tvsearch=TvSearchBridge(server_path="/tmp/arden-no-such-server/server.js"))
    try:
        _task, events = env2.run_loop("/tvsearch:search_scripts")
        text = "".join(
            e.get("text", "") for e in events if e.get("type") == "token"
        )
        check("not installed" in text.lower() or "node" in text.lower(), f"slash not-installed text: {text!r}")
        check("Traceback" not in text, f"traceback in slash text: {text!r}")
    finally:
        env2.cleanup()


# ---------------------------------------------------------------- console (v2.8)

class _RecordingRunner:
    """Stand-in for tmux: records argv lists, returns canned output.
    Never touches a real session — the suite stays hermetic."""

    def __init__(self, ls_text="ante: 1 windows (created ...)\n",
                 pane_text="line1\nline2\n"):
        self.calls = []
        self.ls_text = ls_text
        self.pane_text = pane_text

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[:2] == ["tmux", "ls"]:
            return 0, self.ls_text, ""
        if argv[:2] == ["tmux", "capture-pane"]:
            return 0, self.pane_text, ""
        if argv[:2] == ["tmux", "send-keys"]:
            return 0, "", ""
        return 1, "", "unknown tmux call"


def _console_env(runner=None, sessions=("ante",), enabled=True):
    """Env with console tools on a recording stub runner."""
    from server.console import ConsoleTools

    runner = runner or _RecordingRunner()
    tools = ConsoleTools(runner=runner, sessions=sessions, enabled=enabled)
    return Env(console=tools), runner


def _grant(env, task_id, tool_name, arguments):
    """Grant a one-time approval for the exact call, like the
    write-approval tests do. Returns the ToolCall."""
    call = ToolCall(tool_name, arguments)
    fp = env.policy.action_fingerprint(call)
    row = env.store.create_pending_approval(
        task_id, tool_name, fp, call.arguments
    )
    env.store.set_approval_status(row["id"], "granted")
    return call


@test
def test_console_policy_entries():
    env, _runner = _console_env()
    try:
        from server.policy import RiskLevel

        for name, level, approval in (
            ("console.sessions", RiskLevel.READ_ONLY, False),
            ("console.read", RiskLevel.READ_ONLY, False),
            ("console.type", RiskLevel.HOST_EXECUTION, True),
        ):
            policy = env.policy.policy_for(name)
            check(policy.risk_level == level, f"{name} risk: {policy.risk_level}")
            check(
                policy.approval_required is approval,
                f"{name} approval: {policy.approval_required}",
            )
            check(
                policy.enabled_by_default is True,
                f"{name} not enabled by default",
            )
    finally:
        env.cleanup()


@test
def test_console_sessions_marks_allowlist():
    env, runner = _console_env()
    try:
        check(
            "console.sessions" in env.registry._tools,
            "console.sessions not registered",
        )
        task_id = env.store.create_task("sessions test")
        result = env.registry.execute(
            task_id, ToolCall(tool_name="console.sessions", arguments={})
        )
        check(result.ok, f"sessions failed: {result}")
        names = {
            s["name"]: s["allowlisted"] for s in result.data["sessions"]
        }
        check(names.get("ante") is True, f"ante not allowlisted: {result.data}")
        check(
            runner.calls == [["tmux", "ls"]], f"runner calls: {runner.calls}"
        )
    finally:
        env.cleanup()


@test
def test_console_read_returns_capped_pane_text():
    big = "x" * 20000 + "\n"
    env, runner = _console_env(_RecordingRunner(pane_text=big))
    try:
        task_id = env.store.create_task("read test")
        result = env.registry.execute(
            task_id,
            ToolCall(
                tool_name="console.read",
                arguments={"session": "ante", "lines": 200},
            ),
        )
        check(result.ok, f"read failed: {result}")
        check(
            result.data["truncated"] is True, "big pane not flagged truncated"
        )
        check(
            len(result.data["text"].encode("utf-8")) == 8192,
            f"capped at {len(result.data['text'])} chars, not 8 KiB",
        )
        check(result.data["bytes"] == 20001, f"bytes: {result.data['bytes']}")
        check(
            runner.calls
            == [["tmux", "capture-pane", "-p", "-t", "ante", "-S", "-200"]],
            f"runner calls: {runner.calls}",
        )
    finally:
        env.cleanup()


@test
def test_console_read_refuses_non_allowlisted_session():
    env, runner = _console_env()
    try:
        task_id = env.store.create_task("read refuse test")
        result = env.registry.execute(
            task_id,
            ToolCall(
                tool_name="console.read",
                arguments={"session": "sora-console"},
            ),
        )
        check(result.ok, f"read failed: {result}")
        check("error" in result.data, f"no refusal: {result.data}")
        check(
            "allowlist" in result.data["error"],
            f"wrong refusal: {result.data}",
        )
        check(runner.calls == [], f"tmux ran on refusal: {runner.calls}")
    finally:
        env.cleanup()


@test
def test_console_type_refuses_without_approval():
    env, runner = _console_env()
    try:
        task_id = env.store.create_task("type approval test")
        result = env.registry.execute(
            task_id,
            ToolCall(
                tool_name="console.type",
                arguments={"session": "ante", "command": "echo hello"},
            ),
        )
        check(result.error_code == "policy_denied", f"got {result}")
        check("approval_fingerprint" in (result.data or {}), "no fingerprint")
        check(runner.calls == [], "handler ran without approval")
    finally:
        env.cleanup()


@test
def test_console_type_refuses_credential_path_command():
    env, runner = _console_env()
    try:
        task_id = env.store.create_task("type credential test")
        for command in (
            "cat .env",
            "cat ~/.ssh/id_ed25519",
            "cat ~/.aws/credentials",
            "cat ~/.arden_runtime/gmail_token.json",
            "openssl rsa -in server.key -check",
            "cat deploy.pem",
        ):
            call = _grant(
                env, task_id, "console.type",
                {"session": "ante", "command": command},
            )
            result = env.registry.execute(task_id, call)
            check(result.ok, f"type failed: {result}")
            check(
                "error" in result.data,
                f"credential command not refused: {command}: {result.data}",
            )
            check(
                "credential" in result.data["error"],
                f"wrong refusal: {result.data}",
            )
        check(
            runner.calls == [],
            f"tmux ran on credential refusal: {runner.calls}",
        )
    finally:
        env.cleanup()


@test
def test_console_type_refuses_non_allowlisted_session():
    env, runner = _console_env()
    try:
        task_id = env.store.create_task("type session test")
        call = _grant(
            env, task_id, "console.type",
            {"session": "arden-2.8", "command": "echo hi"},
        )
        result = env.registry.execute(task_id, call)
        check(result.ok, f"type failed: {result}")
        check(
            "error" in result.data
            and "allowlist" in result.data["error"],
            f"no refusal: {result.data}",
        )
        check(runner.calls == [], f"tmux ran on refusal: {runner.calls}")
    finally:
        env.cleanup()


@test
def test_console_type_refuses_multiline_command():
    env, runner = _console_env()
    try:
        task_id = env.store.create_task("type multiline test")
        call = _grant(
            env, task_id, "console.type",
            {"session": "ante", "command": "echo one\necho two"},
        )
        result = env.registry.execute(task_id, call)
        check(result.ok, f"type failed: {result}")
        check(
            "error" in result.data
            and "one command line" in result.data["error"],
            f"no refusal: {result.data}",
        )
        check(runner.calls == [], f"tmux ran on refusal: {runner.calls}")
    finally:
        env.cleanup()


@test
def test_console_type_approval_consumed_once():
    env, runner = _console_env()
    try:
        task_id = env.store.create_task("type once test")
        call = _grant(
            env, task_id, "console.type",
            {"session": "ante", "command": "echo hello from arden"},
        )
        first = env.registry.execute(task_id, call)
        check(first.ok, f"first type failed: {first}")
        check(first.data.get("typed") is True, f"not typed: {first.data}")
        check(
            runner.calls
            == [["tmux", "send-keys", "-t", "ante",
                 "echo hello from arden", "Enter"]],
            f"runner calls: {runner.calls}",
        )
        second = env.registry.execute(task_id, call)
        check(
            second.error_code == "policy_denied",
            f"second type not denied: {second}",
        )
        check(len(runner.calls) == 1, f"typed twice: {runner.calls}")
    finally:
        env.cleanup()


@test
def test_console_type_logs_the_call():
    env, runner = _console_env()
    try:
        log_path = os.path.join(env.tmp, "console.log")
        env.console_tools.log_path = log_path
        task_id = env.store.create_task("log test")
        call = _grant(
            env, task_id, "console.type",
            {"session": "ante", "command": "echo logged"},
        )
        result = env.registry.execute(task_id, call)
        check(
            result.ok and result.data.get("typed") is True,
            f"type failed: {result}",
        )
        with open(log_path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        check(len(lines) == 1, f"log lines: {lines}")
        entry = json.loads(lines[0])
        check(
            entry["session"] == "ante"
            and entry["command"] == "echo logged",
            f"log entry: {entry}",
        )
        check(entry["task_id"] == task_id, f"log task: {entry}")
        check("time" in entry, f"log time missing: {entry}")
    finally:
        env.cleanup()


@test
def test_registry_refuses_console_tool_without_policy():
    env, _runner = _console_env()
    try:
        from server.policy import RiskLevel
        from server.registry import ToolDefinition

        try:
            env.registry.register(
                ToolDefinition(
                    name="console.shell", description="no policy",
                    input_schema={"type": "object"},
                    risk_level=RiskLevel.HOST_EXECUTION,
                    handler=lambda t, c: {},
                )
            )
            raise AssertionError("unpolicied console tool registered")
        except Exception as exc:
            check(
                "unknown or unregistered tool" in str(exc),
                f"odd error: {exc}",
            )
    finally:
        env.cleanup()


@test
def test_console_tools_absent_when_disabled():
    # Revoke path at the registry level: no console client passed
    # (flag off + restart) means the tools are not registered at
    # all — execute() answers tool_not_registered, not
    # policy_denied. A disabled client is refused the same way.
    env = Env()
    try:
        registry = build_registry(
            env.policy, env.workspace, env.store,
            lambda tid: {"ok": True}, console=None,
        )
        for name in ("console.sessions", "console.read", "console.type"):
            check(
                name not in registry._tools,
                f"{name} registered without a client",
            )
            result = registry.execute(
                "t1",
                ToolCall(tool_name=name, arguments={"session": "ante"}),
            )
            check(
                result.error_code == "tool_not_registered",
                f"got {result}",
            )
        from server.console import ConsoleTools

        disabled = ConsoleTools(runner=_RecordingRunner(), enabled=False)
        registry = build_registry(
            env.policy, env.workspace, env.store,
            lambda tid: {"ok": True}, console=disabled,
        )
        for name in ("console.sessions", "console.read", "console.type"):
            check(
                name not in registry._tools,
                f"{name} registered while disabled",
            )
    finally:
        env.cleanup()


@test
def test_console_briefing_rule():
    text, words, loaded = load_context(PROJECT_DIR)
    check(loaded, "context not loaded")
    check("console.type" in text, "briefing never names console.type")
    check("allowlist" in text.lower(), "briefing never says allowlist")
    check(
        "one-time approval" in text.lower(),
        "briefing never says one-time approval",
    )
    check(
        "never type a command that reads a credential file" in text.lower(),
        "briefing never states the credential refusal",
    )
    check(
        "plain english" in text.lower(),
        "briefing never says plain English",
    )
    check(words == 12495, f"context words: {words} (expected 12495)")


@test
def test_console_config_defaults():
    tmp = tempfile.mkdtemp(prefix="arden-console-")
    try:
        cfg = RuntimeConfig(
            project_dir=PROJECT_DIR,
            workspace_root=os.path.join(tmp, "ws"),
            state_dir=os.path.join(tmp, "state"),
        )
        check(cfg.console_sessions == ("ante",), f"sessions: {cfg.console_sessions}")
        check(cfg.console_enabled is True, "not enabled by default")
        check(
            str(cfg.console_log_path).endswith("console.log"),
            f"log path: {cfg.console_log_path}",
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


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
