"""The v2.8 tool registry — eighty-one tools (SPEC.md §1.6).

Registered: workspace.list, workspace.read, workspace.search,
runtime.status (read-only), workspace.write (workspace_write,
one-time approval + diff preview), the v1.4 Gmail tools:
gmail.search, gmail.read (read-only), gmail.draft (creates a draft,
sends nothing, no approval), gmail.send (external_side_effect,
one-time approval with a full recipient/subject/body preview —
exactly like workspace.write), the v2.2 colony tools:
colony.spawn (run a specialist child from a brief — the child
inherits the same policy/approval gate and workspace confinement)
and colony.trail (pheromone ledger under .arden/trails/, Arden's
own internal bookkeeping), the v2.3 self-teach tools:
colony.quantify (break a goal into a measurable task tree with
done-criteria; progress is a number) and colony.learn (teach
herself a missing capability as a recipe of existing tools —
bounded: depth cap 2, attempt cap 3, one new skill per heartbeat
cycle; a self-taught skill can never be a trading, shell, MCP, or
credential tool), the v2.4 n8n tools: n8n.trigger (POST a JSON
payload to a named webhook — one-time approval; the hook name maps
to a localhost URL in a local file, never in chat), n8n.list and
n8n.status (read-only), n8n.activate / n8n.deactivate (publish or
pause a workflow — one-time approval), n8n.create (create a
workflow from a JSON definition — one-time approval, definition
shown on the card first), the v2.5 web.fetch tool: web.fetch
(GET one public page, SSRF-guarded, text only — read-only, no
approval, like gmail.read), and the v2.6 tools: the 47 alpaca.*
read tools (Alpaca's official MCP server, phase 1 read-only paper —
the bridge enforces the allowlist by tool name and refuses every
mutating tool before it reaches the child) and the four ante.*
engine tools: ante.status / ante.indicators / ante.cycles
(read-only, from paper.log + the Alpaca paper tools) and
ante.propose (workspace_write, one-time approval, validated against
the ANTE invariants before the card is shown; writes a proposal
file, never the engine), and the v2.8 console tools:
console.sessions / console.read (read-only, no approval) and
console.type (host_execution, one-time approval per command; tmux
only, allowlisted sessions, credential-path commands refused).
NOT registered in v2.6:
workspace.patch, host.command, host.python, testing.unittest,
process.inspect, process.control, trading.portfolio, trading.order,
and all five ante.command.* bridge tools. There is no shell, no
trading execution, no dynamic code execution anywhere — the Alpaca
MCP bridge is read-only paper and the ante.* tools never place
orders.
"""

from __future__ import annotations

from typing import Callable

from .alpaca_mcp import ALLOWED_TOOLS, AlpacaMcpBridge
from .ante import AnteTools
from .tvsearch import ALLOWED_TOOLS as TVSEARCH_ALLOWED_TOOLS
from .tvsearch import TvSearchBridge
from .colony import TrailLedger, run_child, validate_brief
from .console import ConsoleRefused, ConsoleTools, DEFAULT_READ_LINES
from .gmail import GmailTools
from .learn import (
    LearnEngine,
    PlanStore,
    forbidden_reason,
    get_learn_budget,
)
from .n8n import N8nTools
from .policy import CapabilityPolicy, RiskLevel
from .registry import ToolCall, ToolDefinition, ToolRegistry
from .store import RuntimeStore
from .webfetch import WebFetchTools
from .workspace import WorkspaceTools

_LIST_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "max_entries": {"type": "number"},
    },
    "required": [],
    "additionalProperties": False,
}

_READ_SCHEMA = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}

_SEARCH_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string"},
        "path": {"type": "string"},
    },
    "required": ["query"],
    "additionalProperties": False,
}

_STATUS_SCHEMA = {
    "type": "object",
    "properties": {"task_id": {"type": "string"}},
    "required": [],
    "additionalProperties": False,
}

_WRITE_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "content": {"type": "string"},
    },
    "required": ["path", "content"],
    "additionalProperties": False,
}

_GMAIL_SEARCH_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string"},
        "max_results": {"type": "number"},
    },
    "required": ["query"],
    "additionalProperties": False,
}

_GMAIL_READ_SCHEMA = {
    "type": "object",
    "properties": {"message_id": {"type": "string"}},
    "required": ["message_id"],
    "additionalProperties": False,
}

_GMAIL_COMPOSE_SCHEMA = {
    "type": "object",
    "properties": {
        "to": {"type": "string"},
        "subject": {"type": "string"},
        "body": {"type": "string"},
        "cc": {"type": "string"},
        "bcc": {"type": "string"},
    },
    "required": ["to", "body"],
    "additionalProperties": False,
}

_SPAWN_SCHEMA = {
    "type": "object",
    "properties": {
        "goal": {"type": "string"},
        "tools": {"type": "array"},
        "scope": {"type": "string"},
        "done_criteria": {"type": "string"},
    },
    "required": ["goal"],
    "additionalProperties": False,
}

_TRAIL_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string"},
        "where": {"type": "string"},
        "what": {"type": "string"},
        "next": {"type": "string"},
        "who": {"type": "string"},
        "id": {"type": "string"},
        "strength": {"type": "number"},
    },
    "required": ["action"],
    "additionalProperties": False,
}

_QUANTIFY_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string"},
        "goal": {"type": "string"},
        "slug": {"type": "string"},
        "subtasks": {"type": "array"},
        "subtask_id": {"type": "string"},
        "status": {"type": "string"},
        "evidence": {"type": "string"},
    },
    "required": [],
    "additionalProperties": False,
}

_LEARN_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string"},
        "gap": {"type": "string"},
        "goal": {"type": "string"},
        "steps": {"type": "array"},
        "depth": {"type": "number"},
        "plan": {"type": "string"},
        "subtask": {"type": "string"},
    },
    "required": [],
    "additionalProperties": False,
}

_N8N_EMPTY_SCHEMA = {
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}

_N8N_TRIGGER_SCHEMA = {
    "type": "object",
    "properties": {
        "hook": {"type": "string"},
        "payload": {"type": "object"},
    },
    "required": ["hook"],
    "additionalProperties": False,
}

_N8N_WORKFLOW_ID_SCHEMA = {
    "type": "object",
    "properties": {
        "workflow_id": {"type": "string"},
        "limit": {"type": "number"},
    },
    "required": ["workflow_id"],
    "additionalProperties": False,
}

_N8N_CREATE_SCHEMA = {
    "type": "object",
    "properties": {
        "definition": {"type": "object"},
    },
    "required": ["definition"],
    "additionalProperties": False,
}

_WEB_FETCH_SCHEMA = {
    "type": "object",
    "properties": {
        "url": {"type": "string"},
    },
    "required": ["url"],
    "additionalProperties": False,
}

_CONSOLE_SESSIONS_SCHEMA = {
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}

_CONSOLE_READ_SCHEMA = {
    "type": "object",
    "properties": {
        "session": {"type": "string"},
        "lines": {"type": "number"},
    },
    "required": ["session"],
    "additionalProperties": False,
}

_CONSOLE_TYPE_SCHEMA = {
    "type": "object",
    "properties": {
        "session": {"type": "string"},
        "command": {"type": "string"},
    },
    "required": ["session", "command"],
    "additionalProperties": False,
}

# Alpaca MCP (v2.6). One permissive schema for all 47 alpaca.* tools:
# the model passes the MCP tool's named parameters directly (or nested
# under "arguments"); the MCP server itself validates the required
# ones and reports a clear error when one is missing. The bridge, not
# the schema, is the safety gate.
_ALPACA_SCHEMA = {
    "type": "object",
    "properties": {
        "arguments": {"type": "object"},
    },
    "additionalProperties": True,
}

# TradingView indicator search (v2.7). One permissive schema for
# all 7 tvsearch.* tools: the model passes the MCP tool's named
# parameters directly (or nested under "arguments"); the MCP server
# itself validates the required ones and reports a clear error when
# one is missing. The bridge, not the schema, is the safety gate.
_TVSEARCH_SCHEMA = {
    "type": "object",
    "properties": {
        "arguments": {"type": "object"},
    },
    "additionalProperties": True,
}

_ANTE_STATUS_SCHEMA = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}

_ANTE_INDICATORS_SCHEMA = {
    "type": "object",
    "properties": {
        "symbol": {"type": "string"},
    },
    "additionalProperties": False,
}

_ANTE_CYCLES_SCHEMA = {
    "type": "object",
    "properties": {
        "limit": {"type": "integer"},
    },
    "additionalProperties": False,
}

_ANTE_PROPOSE_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string"},
        "symbol": {"type": "string"},
        "field": {"type": "string"},
        "value": {},
        "size_usd": {"type": "number"},
        "rationale": {"type": "string"},
    },
    "required": ["kind"],
    "additionalProperties": False,
}


def build_registry(
    policy: CapabilityPolicy,
    workspace: WorkspaceTools,
    store: RuntimeStore,
    status_fn: Callable[[str | None], dict],
    gmail: GmailTools | None = None,
    n8n: N8nTools | None = None,
    webfetch: WebFetchTools | None = None,
    alpaca: AlpacaMcpBridge | None = None,
    ante: AnteTools | None = None,
    tvsearch: TvSearchBridge | None = None,
    console: ConsoleTools | None = None,
) -> ToolRegistry:
    """Build the v2.6 registry. ``status_fn`` supplies runtime.status
    data (it closes over the provider + store in app.py). ``gmail``
    is the GmailTools instance (default: a fresh one on the default
    token path, which reports not-configured until gmail_setup.py
    has run). ``n8n`` is the N8nTools instance (default: a fresh
    one on the default key/hooks paths, which reports not-configured
    until an API key exists — webhook triggers still work without
    one). ``webfetch`` is the WebFetchTools instance (default: a
    fresh one with the real urllib transport; the SSRF guard runs
    before any network call). ``alpaca`` is the AlpacaMcpBridge
    (default: a fresh one on the default paper key path, lazy child
    spawn on the first alpaca.* call; not-configured until the paper
    key is stored). ``ante`` is the AnteTools instance (default: a
    fresh one on the workspace root, reading paper.log + the Alpaca
    bridge). ``console`` is the ConsoleTools instance (default:
    none — the console tools are NOT registered unless one is
    passed. app.py passes one built from config when
    ARDEN_CONSOLE_ENABLED is set, and passes None when it is off,
    which is the revoke path: flag off + restart and the console
    tools vanish from the catalog)."""

    def _list(task_id: str, call: ToolCall) -> dict:
        return workspace.list_dir(
            call.arguments.get("path", "."),
            int(call.arguments.get("max_entries", 200)),
        )

    def _read(task_id: str, call: ToolCall) -> dict:
        return workspace.read_text(call.arguments["path"])

    def _search(task_id: str, call: ToolCall) -> dict:
        return workspace.search(
            call.arguments["query"], call.arguments.get("path", ".")
        )

    def _status(task_id: str, call: ToolCall) -> dict:
        return status_fn(call.arguments.get("task_id"))

    def _write(task_id: str, call: ToolCall) -> dict:
        # expected_base_hash comes from the approve endpoint (§3.2):
        # the write refuses when the file changed since the preview.
        return workspace.write_text(
            call.arguments["path"],
            call.arguments["content"],
            expected_base_hash=call.expected_base_hash,
        )

    # Gmail (v1.4). The tools object is created here when the caller
    # did not supply one, so the registry is complete in tests too —
    # an unconfigured client reports a clean not-configured error
    # instead of crashing, and gmail.send still cannot run without
    # its one-time approval (the policy gate runs first).
    gmail_tools = gmail or GmailTools()

    def _gmail_search(task_id: str, call: ToolCall) -> dict:
        return gmail_tools.search(
            call.arguments["query"],
            max_results=int(call.arguments.get("max_results", 10)),
        )

    def _gmail_read(task_id: str, call: ToolCall) -> dict:
        return gmail_tools.read(call.arguments["message_id"])

    def _gmail_draft(task_id: str, call: ToolCall) -> dict:
        return gmail_tools.draft(
            call.arguments["to"],
            call.arguments.get("subject", ""),
            call.arguments["body"],
            cc=call.arguments.get("cc", ""),
            bcc=call.arguments.get("bcc", ""),
        )

    def _gmail_send(task_id: str, call: ToolCall) -> dict:
        return gmail_tools.send(
            call.arguments["to"],
            call.arguments.get("subject", ""),
            call.arguments["body"],
            cc=call.arguments.get("cc", ""),
            bcc=call.arguments.get("bcc", ""),
        )

    # Colony (v2.2). The spawn handler validates the brief against
    # this registry (unknown tools are refused) and runs the child
    # synchronously in the caller's thread; the trail handler only
    # ever touches the ledger directory (see server/colony.py).
    ledger = TrailLedger(workspace.root)

    def _spawn(task_id: str, call: ToolCall) -> dict:
        brief = validate_brief(
            {
                "goal": call.arguments.get("goal", ""),
                "tools": call.arguments.get("tools") or [],
                "scope": call.arguments.get("scope") or ".",
                "done_criteria": call.arguments.get("done_criteria") or "",
            },
            registry,
        )
        return run_child(brief)

    def _trail(task_id: str, call: ToolCall) -> dict:
        action = (call.arguments.get("action") or "").strip().lower()
        if action == "leave":
            return ledger.leave(
                who=call.arguments.get("who") or "arden",
                where=call.arguments.get("where") or "",
                what=call.arguments.get("what") or "",
                next_step=call.arguments.get("next") or "",
                strength=float(call.arguments.get("strength", 1.0)),
            )
        if action == "read":
            return {"markers": ledger.read()}
        if action == "refresh":
            return ledger.refresh(
                call.arguments.get("id") or "",
                what=call.arguments.get("what") or "",
                next_step=call.arguments.get("next") or "",
            )
        raise ValueError(
            f"colony.trail action must be leave, read, or refresh, not {action!r}"
        )

    # Self-teach (v2.3). Plan files and skill recipes are Arden's
    # own internal bookkeeping under .arden/ — the same class as
    # the trail ledger — so colony.quantify needs no approval.
    # colony.learn is gated at the effect: a recipe's steps run
    # through this same registry, so a write step still needs its
    # own approval card (see LearnEngine.use). The learn budget
    # (one new skill gap per heartbeat cycle) is enforced in the
    # handler while a heartbeat cycle is running.
    plans = PlanStore(workspace.root)
    learn_engine = LearnEngine(workspace.root, ledger=ledger)

    def _quantify(task_id: str, call: ToolCall) -> dict:
        action = (call.arguments.get("action") or "create").strip().lower()
        goal = (call.arguments.get("goal") or "").strip()
        slug = (call.arguments.get("slug") or "").strip() or (
            PlanStore.slug_for(goal) if goal else ""
        )
        if action == "create":
            return plans.create(goal, call.arguments.get("subtasks") or [])
        if action == "update":
            return plans.update(slug, call.arguments.get("subtasks") or [])
        if action == "mark":
            return plans.mark(
                slug,
                call.arguments.get("subtask_id") or "",
                (call.arguments.get("status") or "").strip(),
                call.arguments.get("evidence") or "",
            )
        if action == "progress":
            summary = plans.requantify(slug or None)
            if summary is None:
                raise ValueError("no plan to measure — create one first")
            return summary
        if action == "show":
            return plans._with_progress(plans.load(slug))
        if action == "next":
            plan = plans.load(slug)
            nxt = plans.next_subtask(plan)
            return {
                "slug": plan["slug"],
                "goal": plan["goal"],
                "progress": plans.progress(plan),
                "next": nxt,
            }
        if action == "list":
            return {"plans": plans.list_plans()}
        raise ValueError(
            "colony.quantify action must be create, update, mark, "
            f"progress, show, next, or list, not {action!r}"
        )

    def _learn(task_id: str, call: ToolCall) -> dict:
        action = (call.arguments.get("action") or "start").strip().lower()
        gap = (call.arguments.get("gap") or "").strip()
        # One new skill gap per heartbeat cycle: a refused gap does
        # not burn the cycle's learn (the check runs before the
        # budget, so a forbidden name costs nothing).
        if action in ("start", "draft", "test", "register", "use"):
            if not gap:
                raise ValueError(f"colony.learn {action} needs a 'gap'")
            reason = forbidden_reason(gap)
            if reason:
                raise ValueError(
                    f"cannot learn {gap!r}: {reason} — a self-taught "
                    "skill can never be a trading, shell, MCP, or "
                    "credential tool"
                )
            budget = get_learn_budget()
            if budget is not None and not budget.allow(PlanStore.slug_for(gap)):
                return {
                    "ok": False,
                    "error": (
                        "one learn per heartbeat cycle — this cycle "
                        "already learned a different skill"
                    ),
                }
        if action == "start":
            return learn_engine.start(
                gap,
                goal=call.arguments.get("goal") or "",
                plan_slug=call.arguments.get("plan") or "",
                subtask_id=call.arguments.get("subtask") or "",
                depth=call.arguments.get("depth", 0),
            )
        if action == "draft":
            return learn_engine.draft(
                gap,
                call.arguments.get("steps") or [],
                depth=call.arguments.get("depth", 0),
            )
        if action == "test":
            return learn_engine.test(gap, task_id)
        if action == "register":
            return learn_engine.register(gap)
        if action == "use":
            return learn_engine.use(gap, task_id)
        if action == "list":
            return learn_engine.list_skills()
        if action == "status":
            return learn_engine.status(gap)
        raise ValueError(
            "colony.learn action must be start, draft, test, register, "
            f"use, list, or status, not {action!r}"
        )

    # n8n (v2.4) — the automation substrate. The tools object is
    # created here when the caller did not supply one, so the
    # registry is complete in tests too — an unconfigured client
    # reports a clean not-configured error instead of crashing, and
    # n8n.trigger / activate / deactivate / create still cannot run
    # without their one-time approval (the policy gate runs first).
    # The trigger posts to a named hook only; the URL lives in a
    # local file and never appears in the arguments.
    n8n_tools = n8n or N8nTools()

    def _n8n_trigger(task_id: str, call: ToolCall) -> dict:
        return n8n_tools.trigger(
            call.arguments["hook"],
            call.arguments.get("payload") or {},
        )

    def _n8n_list(task_id: str, call: ToolCall) -> dict:
        return n8n_tools.list_workflows()

    def _n8n_status(task_id: str, call: ToolCall) -> dict:
        return n8n_tools.executions(
            call.arguments["workflow_id"],
            limit=int(call.arguments.get("limit", 10)),
        )

    def _n8n_activate(task_id: str, call: ToolCall) -> dict:
        return n8n_tools.activate(call.arguments["workflow_id"])

    def _n8n_deactivate(task_id: str, call: ToolCall) -> dict:
        return n8n_tools.deactivate(call.arguments["workflow_id"])

    def _n8n_create(task_id: str, call: ToolCall) -> dict:
        return n8n_tools.create_workflow(call.arguments["definition"])

    # web.fetch (v2.5) — read-only web fetch. The tools object is
    # created here when the caller did not supply one, so the
    # registry is complete in tests too. GET only, SSRF-guarded
    # (the guard runs before any network call, in the client), text
    # content types only, no credentials ever attached — read-only,
    # so no approval, exactly like gmail.read.
    webfetch_tools = webfetch or WebFetchTools()

    def _web_fetch(task_id: str, call: ToolCall) -> dict:
        return webfetch_tools.fetch(call.arguments["url"])

    # Console (v2.8) — drive the laptop's tmux console, route A
    # from the Dec 8 design. The tools object is created by the
    # caller (app.py, from config) when console access is enabled;
    # when it is None — or disabled — the tools are NOT registered
    # at all, which is the revoke path: flag off + restart and the
    # console tools vanish from the catalog. The client enforces
    # the session allowlist, the 8 KiB read cap, the one-line rule,
    # and the credential-path refusal before any tmux call runs.
    # console.type still cannot run without its one-time approval
    # (the policy gate runs first); the handlers below only turn a
    # client refusal into a clean {"error": ...} dict.
    console_tools = console

    def _console_sessions(task_id: str, call: ToolCall) -> dict:
        try:
            return console_tools.sessions_list()
        except ConsoleRefused as exc:
            return {"error": str(exc)}

    def _console_read(task_id: str, call: ToolCall) -> dict:
        try:
            return console_tools.read(
                call.arguments.get("session", ""),
                call.arguments.get("lines", DEFAULT_READ_LINES),
            )
        except ConsoleRefused as exc:
            return {"error": str(exc)}

    def _console_type(task_id: str, call: ToolCall) -> dict:
        try:
            return console_tools.type(
                call.arguments.get("session", ""),
                call.arguments.get("command", ""),
                task_id=task_id,
            )
        except ConsoleRefused as exc:
            return {"error": str(exc)}

    # Alpaca MCP (v2.6) — the 47 phase-1 read tools. The bridge is
    # created here when the caller did not supply one, so the
    # registry is complete in tests too — an unconfigured bridge
    # reports a clean not-configured error instead of crashing, and
    # the allowlist/refused list are enforced in the bridge before
    # any call reaches the MCP child. The child spawns lazily on the
    # first alpaca.* call.
    alpaca_bridge = alpaca or AlpacaMcpBridge()

    def _make_alpaca_handler(tool_name: str):
        def _handler(task_id: str, call: ToolCall) -> dict:
            args = call.arguments or {}
            nested = args.get("arguments")
            if isinstance(nested, dict):
                args = nested
            return alpaca_bridge.call_tool(tool_name, args)

        return _handler

    # TradingView indicator search (v2.7) — the 7 research tools.
    # The bridge is created here when the caller did not supply one,
    # so the registry is complete in tests too — an uninstalled
    # server reports a clean error instead of crashing, and the
    # allowlist is enforced in the bridge before any call reaches
    # the MCP child. The child spawns lazily on the first tvsearch.*
    # call. No account, no key — the server's endpoints are public.
    tvsearch_bridge = tvsearch or TvSearchBridge()

    def _make_tvsearch_handler(tool_name: str):
        def _handler(task_id: str, call: ToolCall) -> dict:
            args = call.arguments or {}
            nested = args.get("arguments")
            if isinstance(nested, dict):
                args = nested
            return tvsearch_bridge.call_tool(tool_name, args)

        return _handler

    # ANTE engine tools (v2.6). The three reads come from paper.log
    # (+ the Alpaca bridge when configured). ante.propose runs only
    # after its approval card was approved (the policy gate runs
    # first); the handler re-validates and then writes the proposal
    # as a file — it never touches the engine.
    ante_tools = ante or AnteTools(
        workspace.root, alpaca=alpaca_bridge, workspace=workspace
    )

    def _ante_status(task_id: str, call: ToolCall) -> dict:
        return ante_tools.status()

    def _ante_indicators(task_id: str, call: ToolCall) -> dict:
        return ante_tools.indicators(call.arguments.get("symbol"))

    def _ante_cycles(task_id: str, call: ToolCall) -> dict:
        return ante_tools.cycles(call.arguments.get("limit", 10))

    def _ante_propose(task_id: str, call: ToolCall) -> dict:
        return ante_tools.write_proposal(call.arguments)

    registry = ToolRegistry(policy)
    # Late binding (like set_spawn_loop): the learn engine was
    # built before the registry existed.
    learn_engine.set_registry(registry)
    registry.register(
        ToolDefinition(
            name="workspace.list",
            description="List directory contents inside the workspace.",
            input_schema=_LIST_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_list,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="workspace.read",
            description="Read a file inside the workspace (max 64 KiB, binary refused).",
            input_schema=_READ_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_read,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="workspace.search",
            description="Full-text grep across workspace files.",
            input_schema=_SEARCH_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_search,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="runtime.status",
            description="Server and task status (read-only info).",
            input_schema=_STATUS_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_status,
            planner_visible=False,
        )
    )
    registry.register(
        ToolDefinition(
            name="workspace.write",
            description=(
                "Create or overwrite a file inside the workspace. "
                "Requires a one-time approval; a diff preview is shown "
                "before approval and a .bak backup is kept on overwrite."
            ),
            input_schema=_WRITE_SCHEMA,
            risk_level=RiskLevel.WORKSPACE_WRITE,
            handler=_write,
            planner_visible=False,
        )
    )
    registry.register(
        ToolDefinition(
            name="gmail.search",
            description=(
                "Search the connected Gmail inbox by query "
                "(Gmail search syntax). Returns id, from, subject, "
                "date and snippet per match."
            ),
            input_schema=_GMAIL_SEARCH_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_gmail_search,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="gmail.read",
            description=(
                "Read one Gmail message by id: headers, body "
                "(text/plain preferred), and attachment names. "
                "Attachments are listed, never downloaded."
            ),
            input_schema=_GMAIL_READ_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_gmail_read,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="gmail.draft",
            description=(
                "Compose a Gmail draft (to, subject, body, optional "
                "cc/bcc). Creates the draft in the mailbox and sends "
                "nothing — no approval needed."
            ),
            input_schema=_GMAIL_COMPOSE_SCHEMA,
            risk_level=RiskLevel.EXTERNAL_SIDE_EFFECT,
            handler=_gmail_draft,
            planner_visible=False,
        )
    )
    registry.register(
        ToolDefinition(
            name="gmail.send",
            description=(
                "Send an email from the connected Gmail account "
                "(to, subject, body, optional cc/bcc). Requires a "
                "one-time approval; the full recipient, subject and "
                "body are shown on the approval card first."
            ),
            input_schema=_GMAIL_COMPOSE_SCHEMA,
            risk_level=RiskLevel.EXTERNAL_SIDE_EFFECT,
            handler=_gmail_send,
            planner_visible=False,
        )
    )
    registry.register(
        ToolDefinition(
            name="colony.spawn",
            description=(
                "Spawn a specialist child agent from a brief: goal "
                "(required), tools (tool names the child may use), "
                "scope (files it may touch), done_criteria. The child "
                "runs one focused job and reports back; it inherits "
                "the same approval gate and workspace confinement, "
                "and cannot spawn further agents."
            ),
            input_schema=_SPAWN_SCHEMA,
            risk_level=RiskLevel.WORKSPACE_WRITE,
            handler=_spawn,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="colony.trail",
            description=(
                "Pheromone ledger: leave a trail marker (where, "
                "what, next), read markers strongest-first, or "
                "refresh a marker back to full strength. Markers "
                "live under .arden/trails/ and fade with time unless "
                "refreshed; this tool cannot touch any other path."
            ),
            input_schema=_TRAIL_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_trail,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="colony.quantify",
            description=(
                "Break a goal into a measurable task tree: create or "
                "update a plan (goal + subtasks with done-criteria), "
                "mark a subtask done/blocked with evidence, or report "
                "progress % and the next subtask. Plans live under "
                ".arden/plans/; progress is done/total, re-measured "
                "every cycle."
            ),
            input_schema=_QUANTIFY_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_quantify,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="colony.learn",
            description=(
                "Teach herself a missing capability: start (name the "
                "gap), draft (the skill as steps of existing tools), "
                "test (read-only steps run for real, writes validated "
                "only), register (only after the test passes), use "
                "(run the recipe; writes are held for approval). "
                "Bounded: depth cap 2, attempt cap 3, one new skill "
                "per heartbeat cycle. A self-taught skill can never "
                "be a trading, shell, MCP, or credential tool."
            ),
            input_schema=_LEARN_SCHEMA,
            risk_level=RiskLevel.WORKSPACE_WRITE,
            handler=_learn,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="n8n.trigger",
            description=(
                "POST a JSON payload to a named n8n webhook and "
                "return the workflow's response. The hook name maps "
                "to a localhost URL in a local file — the URL itself "
                "is never typed in chat. Requires a one-time "
                "approval; the hook name and payload are shown on "
                "the approval card first."
            ),
            input_schema=_N8N_TRIGGER_SCHEMA,
            risk_level=RiskLevel.EXTERNAL_SIDE_EFFECT,
            handler=_n8n_trigger,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="n8n.list",
            description=(
                "List n8n workflows (id, name, active). Read-only."
            ),
            input_schema=_N8N_EMPTY_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_n8n_list,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="n8n.status",
            description=(
                "Recent executions for one n8n workflow (success / "
                "error, newest first). Read-only."
            ),
            input_schema=_N8N_WORKFLOW_ID_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_n8n_status,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="n8n.activate",
            description=(
                "Publish (activate) an n8n workflow. Requires a "
                "one-time approval."
            ),
            input_schema=_N8N_WORKFLOW_ID_SCHEMA,
            risk_level=RiskLevel.EXTERNAL_SIDE_EFFECT,
            handler=_n8n_activate,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="n8n.deactivate",
            description=(
                "Pause (deactivate) an n8n workflow. Requires a "
                "one-time approval."
            ),
            input_schema=_N8N_WORKFLOW_ID_SCHEMA,
            risk_level=RiskLevel.EXTERNAL_SIDE_EFFECT,
            handler=_n8n_deactivate,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="n8n.create",
            description=(
                "Create an n8n workflow from a JSON definition "
                "(name + nodes). Requires a one-time approval; the "
                "definition is shown on the approval card first."
            ),
            input_schema=_N8N_CREATE_SCHEMA,
            risk_level=RiskLevel.EXTERNAL_SIDE_EFFECT,
            handler=_n8n_create,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="web.fetch",
            description=(
                "Fetch one public web page (GET only) and return "
                "readable text: url, final_url, status, content_type, "
                "text, truncated. SSRF-guarded — localhost, private, "
                "loopback and link-local destinations are refused, "
                "including DNS names that resolve to them. Text "
                "content types only; 30 s timeout; 200 KB cap. "
                "Read-only — no approval needed."
            ),
            input_schema=_WEB_FETCH_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_web_fetch,
            planner_visible=True,
        )
    )
    # Console (v2.8): three tools, registered only when a console
    # client was passed and is enabled (see above). Deny-by-default
    # holds: the policy entries in server/policy.py are what let
    # these register at all.
    if console_tools is not None and console_tools.enabled:
        registry.register(
            ToolDefinition(
                name="console.sessions",
                description=(
                    "List live tmux sessions and mark which are on "
                    "the console allowlist. Read-only — no approval "
                    "needed."
                ),
                input_schema=_CONSOLE_SESSIONS_SCHEMA,
                risk_level=RiskLevel.READ_ONLY,
                handler=_console_sessions,
                planner_visible=True,
            )
        )
        registry.register(
            ToolDefinition(
                name="console.read",
                description=(
                    "Read an allowlisted tmux session's pane text "
                    "(capped at 8 KiB per call). Read-only — no "
                    "approval needed."
                ),
                input_schema=_CONSOLE_READ_SCHEMA,
                risk_level=RiskLevel.READ_ONLY,
                handler=_console_read,
                planner_visible=True,
            )
        )
        registry.register(
            ToolDefinition(
                name="console.type",
                description=(
                    "Type one command line into an allowlisted tmux "
                    "session, plus Enter. Requires a one-time "
                    "approval per command; the card shows the exact "
                    "command and the session. Credential-path "
                    "commands are refused outright."
                ),
                input_schema=_CONSOLE_TYPE_SCHEMA,
                risk_level=RiskLevel.HOST_EXECUTION,
                handler=_console_type,
                planner_visible=True,
            )
        )
    # Alpaca MCP (v2.6): one registry entry per allowlisted read
    # tool, named alpaca.<mcp tool>. All READ_ONLY, no approval.
    # Mutating tools have NO registry entry — the bridge refuses
    # them before any policy could ever see them.
    for _tool_name in sorted(ALLOWED_TOOLS):
        registry.register(
            ToolDefinition(
                name=f"alpaca.{_tool_name}",
                description=(
                    f"Alpaca paper account / market data read: {_tool_name}. "
                    "Phase 1, read-only paper — the MCP server's "
                    "parameters are passed as the tool arguments. "
                    "No approval needed; trading tools do not exist "
                    "in this version."
                ),
                input_schema=_ALPACA_SCHEMA,
                risk_level=RiskLevel.READ_ONLY,
                handler=_make_alpaca_handler(_tool_name),
                planner_visible=True,
            )
        )
    # TradingView indicator search (v2.7): one registry entry per
    # allowlisted tool, named tvsearch.<mcp tool>. All READ_ONLY, no
    # approval — they search and read public Pine Script only, no
    # account, no key, no live prices, no live signals. Anything
    # not allowlisted has NO registry entry.
    for _tool_name in sorted(TVSEARCH_ALLOWED_TOOLS):
        registry.register(
            ToolDefinition(
                name=f"tvsearch.{_tool_name}",
                description=(
                    f"TradingView indicator search: {_tool_name}. "
                    "Strategy research for the lab — search the public "
                    "Pine Script library, read indicator source, build "
                    "and search a local corpus. Read-only, no approval "
                    "needed; gives no live prices or signals."
                ),
                input_schema=_TVSEARCH_SCHEMA,
                risk_level=RiskLevel.READ_ONLY,
                handler=_make_tvsearch_handler(_tool_name),
                planner_visible=True,
            )
        )
    registry.register(
        ToolDefinition(
            name="ante.status",
            description=(
                "Paper engine status: account equity/cash, positions, "
                "open orders, engine state, last cycle. Sources: "
                "paper.log + the Alpaca paper tools (when configured). "
                "Read-only — no approval needed."
            ),
            input_schema=_ANTE_STATUS_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_ante_status,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="ante.indicators",
            description=(
                "Per-symbol engine indicators from the latest paper.log "
                "cycles: price, RSI, MACD, conf, action/reason, "
                "position. Optional 'symbol' (e.g. LTC/USD) for one "
                "symbol. Read-only — no approval needed."
            ),
            input_schema=_ANTE_INDICATORS_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_ante_indicators,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="ante.cycles",
            description=(
                "Recent paper-engine decision cycles (last N, default "
                "10, max 50): what the rule said, what the supervisor "
                "said, what happened. Read-only — no approval needed."
            ),
            input_schema=_ANTE_CYCLES_SCHEMA,
            risk_level=RiskLevel.READ_ONLY,
            handler=_ante_cycles,
            planner_visible=True,
        )
    )
    registry.register(
        ToolDefinition(
            name="ante.propose",
            description=(
                "Propose an engine change — kind take_profit, "
                "confidence_threshold, rsi_band, rule_parameter, or "
                "symbol_add; symbol, field, value, optional size_usd, "
                "rationale. Validated against the ANTE invariants "
                "first (never sell at a loss, one position per symbol, "
                "position-size cap); on approval written as a proposal "
                "file in .arden/proposals/ — never applied to the "
                "engine. Requires a one-time approval."
            ),
            input_schema=_ANTE_PROPOSE_SCHEMA,
            risk_level=RiskLevel.WORKSPACE_WRITE,
            handler=_ante_propose,
            planner_visible=True,
        )
    )
    return registry


def ollama_tool_schemas(registry: ToolRegistry) -> list[dict]:
    """The twenty tools as Ollama native-tool schemas (§2.2).

    Flat/simple only — strings, numbers, booleans; no deep nesting.
    """
    schemas = []
    for name in sorted(registry._tools):
        definition = registry._tools[name]
        schemas.append(
            {
                "type": "function",
                "function": {
                    "name": definition.name,
                    "description": definition.description,
                    "parameters": definition.input_schema,
                },
            }
        )
    return schemas
