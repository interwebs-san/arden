"""HTTP layer — FastAPI app factory and route table (SPEC.md §3).

Endpoints (exact): GET /health, GET /api/health (planner-shape
alias), GET /api/catalog, GET /api/approvals, POST /api/chat (SSE),
GET /api/chat/turn, POST /api/chat/clear-stuck-turn,
POST /api/approvals/{id}/approve, POST /api/approvals/{id}/deny,
GET / (the UI), /static mount.

Approve executes synchronously (coordinator decision): it verifies
id + fingerprint + not-expired + still-pending, re-checks the
previewed file base, runs the tool call right there (consuming the
one-time approval), stores the result, marks the approval approved,
and returns {"status":"approved","approval":{...},"result":...}. It
also wakes any paused loop task with the same outcome so the loop
can continue the turn (the loop then emits a tool_result SSE event
if its stream is still open). Deny marks denied and wakes the loop
with a refusal; the loop ends the turn with no retry. TTL expiry
while a loop waits resolves as a deny.
"""

from __future__ import annotations

import asyncio
import json
import queue
import threading
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import catalog as catalog_mod
from .alpaca_mcp import ALLOWED_TOOLS, AlpacaMcpBridge
from .ante import AnteTools
from .tvsearch import ALLOWED_TOOLS as TVSEARCH_ALLOWED_TOOLS
from .tvsearch import TvSearchBridge
from .cloud import CloudChain, CloudClient
from .colony import HeartbeatService, set_spawn_loop
from .config import HOST, PORT, RuntimeConfig, VERSION
from .console import ConsoleTools
from .context import load_context
from .gmail import GmailTools
from .loop import AgentLoop, ApprovalWaiters, public_approval
from .n8n import N8nTools
from .policy import CapabilityPolicy, utc_now_iso
from .provider import OllamaClient, host_label
from .registry import ToolCall
from .store import RuntimeStore
from .tools import build_registry
from .turn_guard import TurnGuard
from .turn_watchdog import TurnWatchdog
from .hum_guard import HumGuard
from .voice import MAX_VOICE_BYTES, VoiceError, VoiceService, VoiceUnavailableError
from .workspace import BaseMismatchError, PathEscapeError, ProtectedPathError, WorkspaceTools

DECIDED_STATUSES = ("approved", "consumed", "granted", "denied")


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=12000)
    model: str = "auto"

    def model_post_init(self, __context):
        if self.model not in ("auto", "32b", "7b", "cloud"):
            raise ValueError("model must be auto, 32b, 7b, or cloud")


class ApproveRequest(BaseModel):
    fingerprint: str = ""


class DenyRequest(BaseModel):
    pass


class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class HeartbeatRequest(BaseModel):
    enabled: bool


def create_app(
    config: RuntimeConfig | None = None,
    provider: OllamaClient | None = None,
    store: RuntimeStore | None = None,
    voice: VoiceService | None = None,
    gmail: GmailTools | None = None,
    cloud: CloudClient | CloudChain | None = None,
    n8n: N8nTools | None = None,
    alpaca: AlpacaMcpBridge | None = None,
    ante: AnteTools | None = None,
    tvsearch: TvSearchBridge | None = None,
    console: ConsoleTools | None = None,
) -> FastAPI:
    config = config or RuntimeConfig.from_env()
    config.workspace_root.mkdir(parents=True, exist_ok=True)
    config.state_dir.mkdir(parents=True, exist_ok=True)

    catalog_data = catalog_mod.load_catalog(config.catalog_path)
    catalog_entries = catalog_data["entries"]
    store = store or RuntimeStore(config.db_path)
    store.seed_catalog(
        [
            {
                "name": e["name"],
                "layer": e["layer"],
                "description": e["description"],
                "policy_class": e["policy_class"],
                "aliases": e.get("aliases", []),
            }
            for e in catalog_entries
        ]
    )
    # Per-model backends (v1.3). An explicitly passed provider (the
    # tests' stub) serves both models and is the fallback; otherwise
    # each model gets its own client from config, reusing the default
    # client object when the URLs match.
    explicit_provider = provider is not None
    provider = provider or OllamaClient(config.ollama_base_url)
    if explicit_provider:
        default_client = client_7b = client_32b = provider
    else:
        default_client = provider
        client_7b = (
            provider
            if config.ollama_base_url_7b == config.ollama_base_url
            else OllamaClient(config.ollama_base_url_7b, timeout=45)
        )
        client_32b = (
            provider
            if config.ollama_base_url_32b == config.ollama_base_url
            else OllamaClient(config.ollama_base_url_32b, timeout=170)
        )
    # Arden's briefing (v1.3): ARDEN_CONTEXT.md, loaded once at
    # startup. Missing/empty degrades cleanly — see server/context.py.
    context_text, context_words, context_loaded = load_context(
        config.project_dir
    )
    workspace = WorkspaceTools(
        config.workspace_root,
        max_read_bytes=config.max_read_bytes,
        max_search_results=config.max_search_results,
        max_tool_output_chars=config.max_tool_output_chars,
    )
    policy = CapabilityPolicy(store)
    waiters = ApprovalWaiters()
    # Gmail (v1.4): the token lives outside the workspace/repo
    # (~/.arden_runtime/gmail_token.json by default). Until
    # gmail_setup.py has run, the tools report not-configured and
    # /health says so — the server still boots and chats normally.
    # Tests pass their own GmailTools (a stub client) here.
    gmail_tools = gmail or GmailTools(config.gmail_token_file)
    # Cloud fallback chain (v2.8): Gemini, then OpenRouter. The keys
    # live outside the workspace/repo (~/.arden_runtime/*_key.json
    # by default, or *_API_KEY). No key → that provider reports
    # not-configured and the chain moves on; local models carry on
    # — the server still boots and chats. Tests pass their own
    # CloudClient / CloudChain (a stub client) here.
    # The Groq client is kept available but is NOT in the active
    # chain — its key 403s at the account level (Nov 27, 2026), so
    # the chain skips it entirely until the account is fixed.
    cloud_chain = cloud if cloud is not None else CloudChain(store, config)
    groq_client = CloudClient(store, config, provider="groq")
    # n8n (v2.4): the API key lives outside the workspace/repo
    # (~/.arden_runtime/n8n_api_key.json by default, or
    # ARDEN_N8N_API_KEY); webhook names map to URLs in
    # ~/.arden_runtime/n8n_hooks.json. No key → the manage tools
    # report not-configured, the trigger still works.
    # Tests pass their own N8nTools (a stub client) here.
    n8n_tools = n8n or N8nTools(
        base_url=config.n8n_base_url,
        api_key=config.n8n_api_key or None,
        api_key_path=config.n8n_api_key_file_path,
        hooks_path=config.n8n_hooks_file_path,
    )
    # Alpaca MCP (v2.6): the paper pair lives outside the
    # workspace/repo (~/.arden_runtime/alpaca_paper_key.json by
    # default, or ALPACA_PAPER_API_KEY / ALPACA_PAPER_SECRET_KEY).
    # No key → the bridge reports not-configured and the alpaca.*
    # tools return a plain error; the server still boots and chats.
    # The child spawns lazily on the first alpaca.* call.
    # Tests pass their own AlpacaMcpBridge (a stub transport) here.
    alpaca_bridge = alpaca or AlpacaMcpBridge(
        key_file=config.alpaca_paper_key_file_path
    )
    # ANTE engine tools (v2.6): read paper.log (+ the Alpaca bridge
    # when configured); ante.propose writes a proposal file on
    # approval, never the engine. Tests pass their own AnteTools
    # (a fixture log) here.
    ante_tools = ante or AnteTools(
        config.workspace_root, alpaca=alpaca_bridge, workspace=workspace
    )
    # TradingView indicator search (v2.7): the MCP server is a git
    # repo (~/tradingview-indicator-search-mcp-server/src/server.js
    # by default, or ARDEN_TV_INDICATOR_SEARCH_PATH). No account, no
    # key — the server's endpoints are public. No server file → the
    # bridge reports not-installed and the tvsearch.* tools return a
    # plain error; the server still boots and chats. The child
    # spawns lazily on the first tvsearch.* call.
    # Tests pass their own TvSearchBridge (a stub transport) here.
    tvsearch_bridge = tvsearch or TvSearchBridge(
        server_path=config.tvsearch_server_path or None
    )
    # Console (v2.8): drive the laptop's tmux console, route A from
    # the Dec 8 design — direct local tmux, no browser tab, no
    # tailnet, no ttyd, no password anywhere in the path. The
    # allowlist (default ["ante"]) and the kill switch come from
    # config (ARDEN_CONSOLE_SESSIONS / ARDEN_CONSOLE_ENABLED).
    # Disabled means None here, so build_registry does not register
    # the tools at all — flag off + restart and they vanish from
    # the catalog, which is the revoke path. Tests pass their own
    # ConsoleTools (a stub runner) here.
    if console is not None:
        console_tools = console
    elif config.console_enabled:
        console_tools = ConsoleTools(
            sessions=config.console_sessions,
            enabled=True,
            log_path=config.console_log_path,
        )
    else:
        console_tools = None

    def status_fn(task_id: str | None) -> dict:
        def backend(client) -> dict:
            return {
                "base_url": host_label(client.base_url),
                "status": "ok" if client.health() else "unavailable",
            }

        data = {
            "version": VERSION,
            "workspace": str(config.workspace_root),
            "ollama": "ok" if client_32b.health() else "unavailable",
            "backends": {"7b": backend(client_7b), "32b": backend(client_32b)},
            "context_loaded": context_loaded,
            "context_words": context_words,
            "gmail": gmail_tools.status(),
            "cloud": cloud_chain.status(),
            "n8n": n8n_tools.status(),
            "alpaca": alpaca_bridge.status(),
            "ante": ante_tools.status(),
            "tvsearch": tvsearch_bridge.status(),
            "pending_approvals": store.count_pending_approvals(),
            "tasks": store.count_tasks(),
            "tools": sorted(
                ["workspace.list", "workspace.read", "workspace.search",
                 "runtime.status", "workspace.write",
                 "gmail.search", "gmail.read", "gmail.draft", "gmail.send",
                 "colony.spawn", "colony.trail",
                 "colony.quantify", "colony.learn",
                 "n8n.trigger", "n8n.list", "n8n.status",
                 "n8n.activate", "n8n.deactivate", "n8n.create",
                 "web.fetch",
                 "console.sessions", "console.read", "console.type"]
                + [f"alpaca.{t}" for t in sorted(ALLOWED_TOOLS)]
                + ["ante.status", "ante.indicators", "ante.cycles",
                   "ante.propose"]
                + [f"tvsearch.{t}" for t in sorted(TVSEARCH_ALLOWED_TOOLS)]
            ),
        }
        if task_id:
            task = store.get_task(task_id)
            if task is None:
                data["task"] = {"error": f"unknown task: {task_id}"}
            else:
                data["task"] = {
                    "id": task["id"],
                    "goal": task["goal"],
                    "status": task["status"],
                    "events": len(store.list_events(task_id, limit=1000)),
                }
        return data

    registry = build_registry(
        policy, workspace, store, status_fn, gmail=gmail_tools, n8n=n8n_tools,
        alpaca=alpaca_bridge, ante=ante_tools, tvsearch=tvsearch_bridge,
        console=console_tools,
    )
    loop = AgentLoop(
        client_32b,
        registry,
        store,
        workspace,
        catalog_entries,
        config,
        waiters,
        policy,
        provider_7b=client_7b,
        provider_32b=client_32b,
        default_provider=default_client,
        context_text=context_text,
        cloud=cloud_chain,
        ante=ante_tools,
    )
    # Stuck-turn guard (v2.8.1): replaces the bare lock that guarded
    # /api/chat. Same one-turn-at-a-time rule, plus a stale
    # threshold and a generation-swapped clear (see turn_guard.py).
    # The heartbeat takes the same guard, so a hung heartbeat cycle
    # is clearable the same way a hung chat turn is.
    watchdog = TurnWatchdog(deadlines={"heartbeat": config.heartbeat_deadline_seconds, "chat": config.chat_deadline_seconds, "tool": config.tool_deadline_seconds})
    turn_guard = watchdog
    voice = voice or VoiceService(config)
    # Colony (v2.2): the heartbeat runs in its own thread, started
    # by main() — never in create_app, so tests that boot the app do
    # not get a background thread. The spawn loop is registered here
    # (late binding: the registry was built before the loop existed).
    set_spawn_loop(loop)
    heartbeat = HeartbeatService(config, loop, store, workspace, turn_guard)

    app = FastAPI(title="Arden Local Workspace", version=VERSION)
    app.state.config = config
    app.state.turn_watchdog = watchdog
    app.state.hum_guard = HumGuard("arden")
    _hum_manifest = json.loads((Path(__file__).resolve().parent.parent / "manifests" / "arden.hum.json").read_text(encoding="utf-8"))
    assert _hum_manifest.get("system") == "arden" and _hum_manifest.get("version") == VERSION, "hum manifest mismatch"
    app.state.hum_manifest = _hum_manifest
    app.state.store = store
    app.state.provider = client_32b
    app.state.provider_7b = client_7b
    app.state.provider_32b = client_32b
    app.state.context_loaded = context_loaded
    app.state.context_words = context_words
    app.state.workspace = workspace
    app.state.policy = policy
    app.state.registry = registry
    app.state.gmail = gmail_tools
    app.state.cloud = cloud_chain
    app.state.groq_cloud = groq_client
    app.state.n8n = n8n_tools
    app.state.alpaca = alpaca_bridge
    app.state.ante = ante_tools
    app.state.tvsearch = tvsearch_bridge
    app.state.loop = loop
    app.state.waiters = waiters
    app.state.voice = voice
    app.state.catalog_entries = catalog_entries
    app.state.catalog_flips = catalog_data["flips"]
    app.state.heartbeat = heartbeat
    app.state.turn_guard = turn_guard

    # The UI reads j.error / j.message on failures (§3.1), while the
    # spec's error shape is {"detail": ...} — return both.
    @app.exception_handler(HTTPException)
    async def _http_exception_handler(request: Request, exc: HTTPException):
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": detail, "error": detail},
        )

    @app.get("/")
    def index():
        return FileResponse(config.ui_path)

    if config.static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(config.static_dir)), name="static")
        assets_dir = config.project_dir / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/health")
    def health():
        def backend(client) -> dict:
            return {
                "status": "ok" if client.health() else "unavailable",
                "base_url": host_label(client.base_url),
            }

        return {
            "status": "ok",
            "version": VERSION,
            "port": PORT,
            "ollama": "ok" if client_32b.health() else "unavailable",
            "ollama_7b": backend(client_7b),
            "backend_state": "Mac 7b online" if client_7b.health() else "Mac 7b offline - local fallback",
            "ollama_32b": backend(client_32b),
            "catalog": catalog_mod.catalog_counts(catalog_entries),
            "gmail": gmail_tools.status(),
            "cloud": cloud_chain.status(),
            "n8n": n8n_tools.status(),
            "alpaca": alpaca_bridge.status(),
            "tvsearch": tvsearch_bridge.status(),
            "pending_approvals": store.count_pending_approvals(),
            "context_loaded": context_loaded,
            "context_words": context_words,
        }

    @app.get("/api/health")
    def api_health():
        # Planner-shape alias (§3.6): provider health + tool catalogs.
        return {
            "status": "ok",
            "provider": {
                "ollama": "ok" if client_32b.health() else "unavailable",
                "base_url": config.ollama_base_url,
                "ollama_7b": {
                    "status": "ok" if client_7b.health() else "unavailable",
                    "base_url": host_label(client_7b.base_url),
                },
                "ollama_32b": {
                    "status": "ok" if client_32b.health() else "unavailable",
                    "base_url": host_label(client_32b.base_url),
                },
            },
            "backend_state": "Mac 7b online" if client_7b.health() else "Mac 7b offline - local fallback",
            "context_loaded": context_loaded,
            "context_words": context_words,
            "tools": registry.catalog(planner_visible_only=False),
            "planning_tools": registry.catalog(
                planner_visible_only=True, read_only_only=True
            ),
            "pending_approvals": store.count_pending_approvals(),
        }

    @app.get("/api/catalog")
    def get_catalog():
        return {"commands": catalog_entries}

    @app.get("/api/approvals")
    def get_approvals():
        pending = [
            public_approval(row, policy)
            for row in store.list_pending_approvals()
        ]
        return {"pending": pending}

    # ---- heartbeat (v2.2, colony lead) ------------------------------
    # The toggle is the user's switch: turning it off stops future
    # cycles (a cycle already running finishes). Status also reports
    # the last cycle note, so the user can see what the heartbeat
    # did while they were away.

    @app.get("/api/heartbeat")
    def heartbeat_status():
        return heartbeat.status()

    @app.post("/api/heartbeat")
    def heartbeat_toggle(body: HeartbeatRequest):
        return heartbeat.set_enabled(body.enabled)

    # ---- voice (v1.2, local only) --------------------------------------
    # STT/TTS are optional: when an engine is missing these answer
    # with a clean 503 "voice_unavailable" instead of failing the
    # server. Transcription runs in a worker thread (asyncio.to_thread)
    # so a slow CPU transcribe never blocks the event loop's health /
    # approvals polling. A voice transcript is never executed directly:
    # the UI feeds it back through POST /api/chat, so a voice-asked
    # write raises the same approval card as a typed one.

    @app.get("/api/voice/status")
    def voice_status():
        return voice.status()

    @app.post("/api/voice")
    async def voice_transcribe(request: Request):
        body = await request.body()
        if not body:
            raise HTTPException(400, "no audio received")
        if len(body) > MAX_VOICE_BYTES:
            raise HTTPException(
                413, f"audio too large (max {MAX_VOICE_BYTES // (1024 * 1024)} MB)"
            )
        try:
            text = await asyncio.to_thread(voice.transcribe, body)
        except VoiceUnavailableError as exc:
            raise HTTPException(503, str(exc))
        except VoiceError as exc:
            raise HTTPException(422, str(exc))
        return {"ok": True, "transcript": text}

    @app.post("/api/voice/speak")
    async def voice_speak(body: SpeakRequest):
        try:
            wav, rate = await asyncio.to_thread(voice.synthesize, body.text)
        except VoiceUnavailableError as exc:
            raise HTTPException(503, str(exc))
        except VoiceError as exc:
            raise HTTPException(422, str(exc))
        return Response(
            content=wav,
            media_type="audio/wav",
            headers={"X-Sample-Rate": str(rate)},
        )

    @app.post("/api/approvals/{approval_id}/approve")
    def approve(approval_id: str, body: ApproveRequest):
        row = store.get_approval(approval_id)
        if row is None:
            raise HTTPException(404, f"unknown approval id: {approval_id}")
        if row["status"] in DECIDED_STATUSES:
            raise HTTPException(
                409, f"approval already decided: {row['status']}"
            )
        if row["expires_at"] <= utc_now_iso():
            raise HTTPException(410, "approval expired")
        if row["status"] != "pending":
            raise HTTPException(409, f"approval not pending: {row['status']}")
        if not policy.fingerprints_match(
            row["action_fingerprint"], body.fingerprint
        ):
            raise HTTPException(409, "fingerprint mismatch")
        args = json.loads(row["arguments_json"] or "{}")
        # Re-check the previewed base before executing (§3.2): the
        # file must be unchanged since the diff was computed.
        if row["tool_name"] == "workspace.write":
            try:
                ok, reason = workspace.check_base(
                    args.get("path", ""), row.get("base_hash")
                )
            except (PathEscapeError, ProtectedPathError) as exc:
                ok, reason = False, str(exc)
            if not ok:
                store.set_approval_status(approval_id, "denied")
                waiters.resolve(
                    approval_id, {"status": "denied", "reason": reason}
                )
                raise HTTPException(409, reason)
        # Grant, then execute — require_authorized consumes the
        # one-time approval inside registry.execute.
        store.set_approval_status(approval_id, "granted")
        call = ToolCall(
            tool_name=row["tool_name"],
            arguments=args,
            expected_base_hash=row.get("base_hash"),
        )
        result = HumGuard("arden", approver=lambda action, payload: True).san(call.tool_name, lambda: registry.execute(row["task_id"], call), call.arguments)
        if result.error_code == "policy_denied":
            # The approval expired between the check and the consume.
            store.set_approval_status(approval_id, "denied")
            raise HTTPException(410, "approval expired")
        result_json = json.dumps(result.to_dict())
        store.set_approval_status(approval_id, "approved", result_json=result_json)
        waiters.resolve(
            approval_id, {"status": "approved", "result": result.to_dict()}
        )
        fresh = store.get_approval(approval_id) or row
        return {
            "status": "approved",
            "approval": public_approval(fresh, policy),
            "result": result.to_dict(),
        }

    @app.post("/api/approvals/{approval_id}/deny")
    def deny(approval_id: str, body: DenyRequest | None = None):
        row = store.get_approval(approval_id)
        if row is None:
            raise HTTPException(404, f"unknown approval id: {approval_id}")
        if row["status"] in DECIDED_STATUSES:
            raise HTTPException(
                409, f"approval already decided: {row['status']}"
            )
        if row["expires_at"] <= utc_now_iso():
            raise HTTPException(410, "approval expired")
        if row["status"] != "pending":
            raise HTTPException(409, f"approval not pending: {row['status']}")
        store.set_approval_status(approval_id, "denied")
        waiters.resolve(
            approval_id, {"status": "denied", "reason": "denied by the user"}
        )
        return {"status": "denied", "approval_id": approval_id}

    @app.post("/api/chat")
    def chat(req: ChatRequest):
        task_id = store.create_task(req.message)
        handle = turn_guard.acquire(task_id)
        if handle is None:
            raise HTTPException(409, "a turn is already running")
        event_queue: queue.Queue = queue.Queue()
        cancel = threading.Event()

        def emit(event: dict):
            event_queue.put(event)

        def run_loop():
            try:
                loop.run_turn(task_id, req.message, req.model, emit, cancel)
            except Exception as exc:  # a loop bug must not hang the stream
                store.update_task(task_id, status="FAILED", error=str(exc))
                emit(
                    {
                        "type": "error",
                        "message": f"loop error: {type(exc).__name__}: {exc}",
                    }
                )
            finally:
                event_queue.put(None)

        thread = threading.Thread(target=run_loop, daemon=True)
        thread.start()

        def generate():
            try:
                while True:
                    try:
                        event = event_queue.get(timeout=15)
                    except queue.Empty:
                        # Heartbeat so proxies do not time the stream
                        # out during a long approval wait (§3.1).
                        yield ": heartbeat\n\n"
                        continue
                    if event is None:
                        break
                    yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                    if event.get("type") in ("done", "error"):
                        break
            finally:
                cancel.set()
                # Release the exact lock object this turn captured.
                # If a clear swapped generations meanwhile, this
                # releases the OLD object only — never the new lock.
                turn_guard.release(handle)

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ---- stuck-turn status / clearing (v2.8.1) ----------------------
    # A turn that hangs (model call never returns, stream never
    # ends) holds the turn lock forever: new chats get 409 and the
    # heartbeat skips forever. These two endpoints let the user see
    # the turn state and, only when the turn is actually stale,
    # clear it by hand. There is no auto-clearing anywhere: a
    # healthy running turn is refused, and clearing never kills
    # the hung thread — it only frees the lock for the next turn.

    @app.get("/api/chat/turn")
    def chat_turn_status():
        return turn_guard.status()

    @app.post("/api/chat/clear-stuck-turn")
    @app.post("/api/chat/turn/clear")
    def clear_stuck_turn():
        return watchdog.force_clear()

    return app


def main() -> None:
    config = RuntimeConfig.from_env()
    app = create_app(config)
    loop = app.state.loop
    heartbeat = app.state.heartbeat
    heartbeat.start()
    print(
        f"Arden v{VERSION} listening on http://{HOST}:{PORT} "
        f"(workspace: {config.workspace_root})",
        flush=True,
    )
    print(
        "Ollama backends: 7b → "
        f"{host_label(config.ollama_base_url_7b)}, 32b → "
        f"{host_label(config.ollama_base_url_32b)}",
        flush=True,
    )
    print(
        "Context: "
        + (
            f"loaded ({loop.context_words} words from ARDEN_CONTEXT.md)"
            if loop.context_loaded
            else "not loaded (no ARDEN_CONTEXT.md)"
        ),
        flush=True,
    )
    gmail_status = app.state.gmail.status()
    print(
        "Gmail: "
        + (
            f"connected as {gmail_status.get('email')}"
            if gmail_status["configured"]
            else "not connected — run gmail_setup.py to connect (see GMAIL_SETUP.md)"
        ),
        flush=True,
    )
    cloud_status = app.state.cloud.status()
    cloud_providers = cloud_status.get("providers")
    if cloud_providers:
        cloud_parts = []
        for name in cloud_status.get("chain", cloud_providers):
            st = cloud_providers.get(name, {})
            if st.get("configured"):
                cloud_parts.append(
                    f"{name}: {st['requests_remaining']} requests, "
                    f"{st['tokens_remaining']} tokens left today"
                )
            else:
                cloud_parts.append(f"{name}: not connected")
        print("Cloud (Gemini → OpenRouter): " + "; ".join(cloud_parts), flush=True)
    else:
        print(
            "Cloud (Groq): "
            + (
                f"connected — {cloud_status['requests_remaining']} requests, "
                f"{cloud_status['tokens_remaining']} tokens left today"
                if cloud_status["configured"]
                else "not connected — set GROQ_API_KEY or run the Groq key setup (see README); local models keep working"
            ),
            flush=True,
        )
    n8n_status = app.state.n8n.status()
    print(
        "n8n: "
        + (
            f"connected at {config.n8n_base_url}"
            + (
                f" — hooks: {', '.join(n8n_status['hooks'])}"
                if n8n_status["hooks"]
                else " — no hooks named yet"
            )
            if n8n_status["configured"]
            else f"API key not connected — webhooks still work at {config.n8n_base_url} (see README)"
        ),
        flush=True,
    )
    print(
        "Heartbeat: "
        + (
            f"on (every {config.heartbeat_minutes} min, "
            f"roots: {', '.join(str(p) for p in heartbeat.inventory_roots())})"
            if heartbeat.enabled
            else "off — toggle it in the UI or set ARDEN_HEARTBEAT_ENABLED=1"
        ),
        flush=True,
    )
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")


if __name__ == "__main__":
    main()
