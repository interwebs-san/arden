"""Policy gate — the five risk classes, fingerprint, grant/consume.

Follows SPEC.md §1.2 (planner ``policy.py``) with the v1 deltas:
the approval flow is request-then-approve (§3), so the store also
carries ``pending`` / ``denied`` / ``approved`` states (§3.3).
Deny-by-default holds at registration time as well as at execution:
a tool with no policy entry cannot be registered.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .registry import ToolCall
    from .store import RuntimeStore


class RiskLevel(str, Enum):
    READ_ONLY = "read_only"
    WORKSPACE_WRITE = "workspace_write"
    HOST_EXECUTION = "host_execution"
    EXTERNAL_SIDE_EFFECT = "external_side_effect"
    FINANCIAL = "financial"


class PolicyDenied(Exception):
    """Raised when a tool call is not authorized to run."""


@dataclass(frozen=True)
class ToolPolicy:
    name: str
    risk_level: RiskLevel
    description: str
    approval_required: bool
    enabled_by_default: bool


def default_tool_policies() -> dict[str, ToolPolicy]:
    """The v1.4 policy table — the five v1 tools plus the four Gmail
    tools (§1.6) — plus the two v2.2 colony tools, the two v2.3
    self-teach tools, the six v2.4 n8n tools, the v2.5 web.fetch
    tool, the 47 v2.6 alpaca.* read tools, the four v2.6 ante.*
    engine tools, the seven v2.7 tvsearch.* research tools, and the
    three v2.8 console.* tools."""
    policies = {
        "workspace.list": ToolPolicy(
            name="workspace.list",
            risk_level=RiskLevel.READ_ONLY,
            description="List directory contents inside the workspace.",
            approval_required=False,
            enabled_by_default=True,
        ),
        "workspace.read": ToolPolicy(
            name="workspace.read",
            risk_level=RiskLevel.READ_ONLY,
            description="Read a file inside the workspace (max 64 KiB, binary refused).",
            approval_required=False,
            enabled_by_default=True,
        ),
        "workspace.search": ToolPolicy(
            name="workspace.search",
            risk_level=RiskLevel.READ_ONLY,
            description="Full-text grep across workspace files.",
            approval_required=False,
            enabled_by_default=True,
        ),
        "runtime.status": ToolPolicy(
            name="runtime.status",
            risk_level=RiskLevel.READ_ONLY,
            description="Server / task status (read-only info).",
            approval_required=False,
            enabled_by_default=True,
        ),
        "workspace.write": ToolPolicy(
            name="workspace.write",
            risk_level=RiskLevel.WORKSPACE_WRITE,
            description="Create or overwrite a file inside the workspace.",
            approval_required=True,
            enabled_by_default=False,
        ),
        # Gmail (v1.4). Search and read are read-only. Draft creates a
        # draft in the user's own mailbox and sends nothing — no
        # approval by design (it is visible in Gmail, deletable
        # there). Send is the only mutating Gmail tool and requires a
        # one-time approval exactly like workspace.write.
        "gmail.search": ToolPolicy(
            name="gmail.search",
            risk_level=RiskLevel.READ_ONLY,
            description="Search the connected Gmail inbox by query.",
            approval_required=False,
            enabled_by_default=True,
        ),
        "gmail.read": ToolPolicy(
            name="gmail.read",
            risk_level=RiskLevel.READ_ONLY,
            description="Read one Gmail message by id.",
            approval_required=False,
            enabled_by_default=True,
        ),
        "gmail.draft": ToolPolicy(
            name="gmail.draft",
            risk_level=RiskLevel.EXTERNAL_SIDE_EFFECT,
            description="Compose a Gmail draft (sends nothing).",
            approval_required=False,
            enabled_by_default=True,
        ),
        "gmail.send": ToolPolicy(
            name="gmail.send",
            risk_level=RiskLevel.EXTERNAL_SIDE_EFFECT,
            description="Send an email from the connected Gmail account.",
            approval_required=True,
            enabled_by_default=False,
        ),
        # Colony (v2.2). Spawning runs a child planner turn through
        # the SAME registry, policy, and workspace confinement as
        # Arden herself — the child cannot write, send, or act
        # without its own one-time approval, so spawning itself
        # needs none. The trail ledger is Arden's internal
        # bookkeeping (the same class as task_events in the store):
        # markers are confined to .arden/trails/ and can never
        # address a user's file, so leaving/reading/refreshing one
        # needs no approval either. Both are enabled by default
        # because the heartbeat depends on them.
        "colony.spawn": ToolPolicy(
            name="colony.spawn",
            risk_level=RiskLevel.WORKSPACE_WRITE,
            description=(
                "Spawn a specialist child agent from a brief "
                "(goal, tools, scope, done-criteria). The child "
                "inherits the same policy/approval gate and "
                "workspace confinement."
            ),
            approval_required=False,
            enabled_by_default=True,
        ),
        "colony.trail": ToolPolicy(
            name="colony.trail",
            risk_level=RiskLevel.READ_ONLY,
            description=(
                "Pheromone ledger: leave, read, or refresh trail "
                "markers under .arden/trails/ (Arden's own internal "
                "state; cannot address any other path)."
            ),
            approval_required=False,
            enabled_by_default=True,
        ),
        # Self-teach (v2.3). Plan files are internal bookkeeping
        # under .arden/plans/ (same class as the trail ledger), so
        # quantify needs no approval. Learn is gated at the effect:
        # a recipe's steps run through this same registry, so a
        # write step still needs its own one-time approval — learn
        # itself needs none, exactly like colony.spawn. A
        # self-taught skill can never be a trading, shell, MCP, or
        # credential tool (enforced in server/learn.py, not here).
        "colony.quantify": ToolPolicy(
            name="colony.quantify",
            risk_level=RiskLevel.READ_ONLY,
            description=(
                "Break a goal into a measurable task tree; report "
                "progress % and the next subtask. Plans live under "
                ".arden/plans/ (Arden's own internal state)."
            ),
            approval_required=False,
            enabled_by_default=True,
        ),
        "colony.learn": ToolPolicy(
            name="colony.learn",
            risk_level=RiskLevel.WORKSPACE_WRITE,
            description=(
                "Teach herself a missing capability as a recipe of "
                "existing tools (depth cap 2, attempt cap 3, one new "
                "skill per heartbeat cycle). Gated at the effect: "
                "each recipe step passes the same policy gate."
            ),
            approval_required=False,
            enabled_by_default=True,
        ),
        # n8n (v2.4) — the automation substrate. List and status
        # are read-only (the manage calls only read n8n's state).
        # Trigger, activate, deactivate, and create change things
        # outside this machine (a workflow runs, a workflow is
        # published/paused, a workflow is created), so each needs a
        # one-time approval exactly like gmail.send. The trigger
        # posts to a named webhook — the URL itself lives in a local
        # file and never appears in the arguments, so the
        # fingerprint covers the hook name + payload only.
        "n8n.trigger": ToolPolicy(
            name="n8n.trigger",
            risk_level=RiskLevel.EXTERNAL_SIDE_EFFECT,
            description=(
                "POST a JSON payload to a named n8n webhook and "
                "return the workflow's response. The hook name maps "
                "to a localhost URL in a local file."
            ),
            approval_required=True,
            enabled_by_default=False,
        ),
        "n8n.list": ToolPolicy(
            name="n8n.list",
            risk_level=RiskLevel.READ_ONLY,
            description="List n8n workflows (id, name, active).",
            approval_required=False,
            enabled_by_default=True,
        ),
        "n8n.status": ToolPolicy(
            name="n8n.status",
            risk_level=RiskLevel.READ_ONLY,
            description=(
                "Recent executions for one n8n workflow (success / "
                "error, newest first)."
            ),
            approval_required=False,
            enabled_by_default=True,
        ),
        "n8n.activate": ToolPolicy(
            name="n8n.activate",
            risk_level=RiskLevel.EXTERNAL_SIDE_EFFECT,
            description="Publish (activate) an n8n workflow.",
            approval_required=True,
            enabled_by_default=False,
        ),
        "n8n.deactivate": ToolPolicy(
            name="n8n.deactivate",
            risk_level=RiskLevel.EXTERNAL_SIDE_EFFECT,
            description="Pause (deactivate) an n8n workflow.",
            approval_required=True,
            enabled_by_default=False,
        ),
        "n8n.create": ToolPolicy(
            name="n8n.create",
            risk_level=RiskLevel.EXTERNAL_SIDE_EFFECT,
            description=(
                "Create an n8n workflow from a JSON definition. The "
                "definition is shown on the approval card first."
            ),
            approval_required=True,
            enabled_by_default=False,
        ),
        # web.fetch (v2.5) — read-only web fetch. GET only, no
        # credentials, SSRF-guarded (localhost/private/loopback/
        # link-local destinations refused, including DNS names that
        # resolve to them), 30 s timeout, 200 KB cap, text content
        # types only. Fetching a public page changes nothing, so
        # like gmail.read it needs no approval.
        "web.fetch": ToolPolicy(
            name="web.fetch",
            risk_level=RiskLevel.READ_ONLY,
            description=(
                "Fetch one public web page (GET only, SSRF-guarded, "
                "text only) and return readable text."
            ),
            approval_required=False,
            enabled_by_default=True,
        ),
        # Console (v2.8) — drive the laptop's tmux console, route A
        # from the Dec 8 design: Arden runs on the laptop as
        # oginterwebs, so she reaches the console through the local
        # tmux socket — no browser tab, no tailnet, no ttyd, no
        # password anywhere in the path. sessions and read are
        # read-only (a pane read changes nothing), so like
        # gmail.read they need no approval. type needs a one-time
        # approval per command, exactly like workspace.write — the
        # card shows the exact command and the session, and the
        # approval is consumed once, so one approval never types
        # twice. The session allowlist (default ["ante"]) lives in
        # server/config.py, and the client refuses credential-path
        # commands outright (server/console.py).
        "console.sessions": ToolPolicy(
            name="console.sessions",
            risk_level=RiskLevel.READ_ONLY,
            description=(
                "List live tmux sessions and mark which are on the "
                "console allowlist."
            ),
            approval_required=False,
            enabled_by_default=True,
        ),
        "console.read": ToolPolicy(
            name="console.read",
            risk_level=RiskLevel.READ_ONLY,
            description=(
                "Read an allowlisted tmux session's pane text "
                "(capped at 8 KiB per call)."
            ),
            approval_required=False,
            enabled_by_default=True,
        ),
        "console.type": ToolPolicy(
            name="console.type",
            risk_level=RiskLevel.HOST_EXECUTION,
            description=(
                "Type one command line into an allowlisted tmux "
                "session (plus Enter). Requires a one-time approval "
                "per command; the card shows the exact command and "
                "the session. Credential-path commands are refused."
            ),
            approval_required=True,
            enabled_by_default=True,
        ),
    }
    # Alpaca MCP (v2.6) — the 47 phase-1 read tools. All READ_ONLY,
    # no approval: they cannot move money. The allowlist in
    # server/alpaca_mcp.py is the real gate (a tool with no entry
    # here cannot be registered at all); these entries mirror it so
    # the registry's deny-by-default holds. Mutating tools have NO
    # entry here on purpose — they are refused by the bridge before
    # any policy could ever see them.
    from .alpaca_mcp import ALLOWED_TOOLS as _ALPACA_ALLOWED

    for _tool in sorted(_ALPACA_ALLOWED):
        policies[f"alpaca.{_tool}"] = ToolPolicy(
            name=f"alpaca.{_tool}",
            risk_level=RiskLevel.READ_ONLY,
            description=(
                f"Alpaca paper account / market data read: {_tool} "
                "(phase 1, read-only paper — no approval needed)."
            ),
            approval_required=False,
            enabled_by_default=True,
        )
    # TradingView indicator search (v2.7) — the 7 research tools.
    # All READ_ONLY, no approval: they search and read public Pine
    # Script only, no account, no key, no live prices, no live
    # signals. The allowlist in server/tvsearch.py is the real gate
    # (a tool with no entry here cannot be registered at all);
    # these entries mirror it so the registry's deny-by-default
    # holds.
    from .tvsearch import ALLOWED_TOOLS as _TVSEARCH_ALLOWED

    for _tool in sorted(_TVSEARCH_ALLOWED):
        policies[f"tvsearch.{_tool}"] = ToolPolicy(
            name=f"tvsearch.{_tool}",
            risk_level=RiskLevel.READ_ONLY,
            description=(
                f"TradingView indicator search: {_tool} "
                "(strategy research — read-only, no approval needed)."
            ),
            approval_required=False,
            enabled_by_default=True,
        )
    # ANTE engine tools (v2.6). The three reads are read-only. The
    # proposal tool writes a proposal FILE in her workspace (never
    # the engine), so it needs a one-time approval exactly like
    # workspace.write — and the loop validates it against the ANTE
    # invariants before the card is even shown.
    for _name, _desc in (
        (
            "ante.status",
            "Paper engine status: equity/cash, positions, open orders, engine state, last cycle.",
        ),
        (
            "ante.indicators",
            "Per-symbol engine indicators: price, RSI, MACD, conf, action, position.",
        ),
        (
            "ante.cycles",
            "Recent paper-engine decision cycles (last N).",
        ),
    ):
        policies[_name] = ToolPolicy(
            name=_name,
            risk_level=RiskLevel.READ_ONLY,
            description=_desc,
            approval_required=False,
            enabled_by_default=True,
        )
    policies["ante.propose"] = ToolPolicy(
        name="ante.propose",
        risk_level=RiskLevel.WORKSPACE_WRITE,
        description=(
            "Propose an engine change (take-profit, confidence, RSI "
            "band, rule parameter, new symbol). Validated against the "
            "ANTE invariants first; on approval written as a proposal "
            "file — never applied to the engine."
        ),
        approval_required=True,
        enabled_by_default=False,
    )
    return policies


def utc_now_iso() -> str:
    """UTC ISO-8601 with +00:00 — the only timestamp format v1 uses.

    Lexicographic comparison of these strings is chronological, which
    is what the store's ``expires_at > now`` check relies on.
    """
    return datetime.now(timezone.utc).isoformat()


class CapabilityPolicy:
    """The gate every tool call passes through before its handler runs."""

    def __init__(self, store: "RuntimeStore", policies=None):
        self.store = store
        self._policies = policies if policies is not None else default_tool_policies()

    def policy_for(self, tool_name: str) -> ToolPolicy:
        try:
            return self._policies[tool_name]
        except KeyError:
            raise PolicyDenied(f"unknown or unregistered tool: {tool_name}")

    @staticmethod
    def action_fingerprint(call: "ToolCall") -> str:
        """SHA-256 over canonical {"tool", "arguments"} JSON (§1.3).

        The fingerprint covers the exact tool name and the exact
        argument object — any change to any argument (including
        whitespace in file content) produces a different fingerprint.
        The idempotency key is deliberately NOT included, so the same
        logical call re-issued gets the same fingerprint.
        """
        canonical = json.dumps(
            {"tool": call.tool_name, "arguments": call.arguments},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def fingerprints_match(a: str, b: str) -> bool:
        """Constant-time fingerprint comparison (approve must echo exactly)."""
        return hmac.compare_digest(a or "", b or "")

    def require_authorized(self, task_id: str, call: "ToolCall") -> ToolPolicy:
        """Gate check (§1.2 step 1).

        Read-only tools pass immediately. Anything else must have a
        matching granted, unexpired approval, which is consumed
        (one-time) here. Raises PolicyDenied otherwise — the handler
        is never invoked.
        """
        policy = self.policy_for(call.tool_name)
        if policy.enabled_by_default and not policy.approval_required:
            return policy
        fingerprint = self.action_fingerprint(call)
        consumed = self.store.consume_approval(
            task_id, call.tool_name, fingerprint, utc_now_iso()
        )
        if consumed is None:
            raise PolicyDenied(
                f"{call.tool_name} is {policy.risk_level.value} and requires "
                f"a valid one-time approval. Request approval for "
                f"fingerprint {fingerprint}."
            )
        return policy
