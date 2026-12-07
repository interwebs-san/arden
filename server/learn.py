"""Self-teaching skill (v2.3) — quantify + recursive learn.

From the spec (~/workspace/arden-colony/self-teach-skill.md):
Arden quantifies a goal into a measurable task tree, and when a
subtask needs a capability she does not have, she teaches herself
the skill — bounded, so the loop can never run away.

The loop: QUANTIFY → PICK → DO-or-LEARN → VERIFY → RECORD →
RE-QUANTIFY.

What a self-taught "skill" honestly is in this server
------------------------------------------------------
A skill is a *recipe*: a named list of steps, where every step is a
call to an EXISTING registry tool (workspace.read, workspace.search,
colony.spawn, ...). The model never writes new Python and nothing
is ever exec'd — there is no dynamic code execution anywhere in
this server, and this module does not add any. A recipe is drafted
by the planner, validated here, tested here (read-only steps run
for real; write steps are validated only, never executed by a
test), registered only after its test passes, and used by running
its steps through the same registry/policy gate as any other tool
call. A skill that needs another skill recurses through a
colony.learn step — bounded by the depth cap below.

Hard bounds — do not move
--------------------------
- A self-taught skill can NEVER be a trading, shell, MCP, or
  credential tool. Enforced by name (forbidden name parts, below)
  and by risk level (FINANCIAL and HOST_EXECUTION steps are
  refused). It cannot write to .env / credential-named files, and
  it cannot widen the workspace — recipes only ever call tools
  that already exist inside the confinement.
- A skill registers only after its own test passes, and a new
  draft invalidates the old test.
- Recursion depth cap 2, attempt cap 3 per skill, one new skill
  gap per heartbeat cycle (LearnBudget, enforced by the learn
  handler while a heartbeat cycle is running).
- A failed learn becomes a BLOCKER (record + plan subtask +
  trail), never an infinite loop. A blocked skill refuses further
  learn attempts until a human clears it (delete its record file
  under .arden/learn/).
- A skill's writes are approval-gated exactly like Arden's own:
  ``use`` executes read-only steps directly and returns write
  steps as pending_writes (with their fingerprints) for the
  planner to perform through workspace.write — the approval card
  appears as usual. ``use`` never writes on its own.

Storage — files under the workspace's own .arden/ directory,
the same pattern as the pheromone trails (v2.2):
- plans:  .arden/plans/<slug>.json
- skills: .arden/skills/<slug>.json
- learn records: .arden/learn/<slug>.json
Every path is built here from a sanitized slug and contained
under its directory — callers never supply a filename.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .colony import TrailLedger, _slug
from .policy import RiskLevel
from .registry import ToolCall, _validate_object
from .workspace import _is_protected_name, _is_protected_path

# A self-taught skill can never be a trading, shell, MCP, or
# credential tool. Checked by token against the skill/gap name and
# against every step's tool name. Tokens are matched by stem so
# "credentials" is caught by "credential", and "api_key"/"apikey"
# are caught by substring. Deliberately strict: a false positive
# (e.g. "keyboard") is refused rather than a forbidden skill
# slipping through.
FORBIDDEN_NAME_STEMS = (
    "trade",
    "trading",
    "alpaca",
    "order",
    "shell",
    "exec",
    "command",
    "mcp",
    "credential",
    "secret",
    "key",
    "token",
    "password",
    "env",
)
FORBIDDEN_SUBSTRINGS = ("api_key", "apikey", "private_key")

# Risk levels a recipe step may never carry.
FORBIDDEN_RISK_LEVELS = frozenset(
    {RiskLevel.FINANCIAL, RiskLevel.HOST_EXECUTION}
)

# Bounds (spec): recursion depth cap 2, attempt cap 3 per skill.
MAX_LEARN_DEPTH = 2
MAX_LEARN_ATTEMPTS = 3

PLAN_STATUSES = ("pending", "in_progress", "done", "blocked")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def forbidden_reason(name: str) -> str | None:
    """Why a skill/gap/tool name is forbidden, or None when fine."""
    low = (name or "").lower()
    for sub in FORBIDDEN_SUBSTRINGS:
        if sub in low:
            return f"forbidden name part {sub!r} in {name!r}"
    tokens = [t for t in re.split(r"[^a-z0-9]+", low) if t]
    for token in tokens:
        for stem in FORBIDDEN_NAME_STEMS:
            if token == stem or token.startswith(stem):
                return f"forbidden name part {stem!r} in {name!r}"
    return None


def _slug_for(text: str) -> str:
    return _slug(text)


# ---------------------------------------------------------------- plans


class PlanStore:
    """Measurable task trees: one JSON file per plan under
    ``<workspace>/.arden/plans/``. A plan is
    ``{slug, goal, created_at, updated_at, subtasks: [{id, what,
    done_criteria, status, evidence, needs_skill}]}``.
    Progress is always done/total — a number, re-measured on
    demand, never a feeling."""

    def __init__(self, workspace_root: str | Path):
        self.root = Path(workspace_root).expanduser().resolve()
        self.dir = self.root / ".arden" / "plans"
        self.dir.mkdir(parents=True, exist_ok=True)

    # ---- paths -------------------------------------------------------

    def _plan_path(self, slug: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", slug or ""):
            raise ValueError(f"bad plan slug: {slug!r}")
        path = (self.dir / f"{slug}.json").resolve()
        path.relative_to(self.dir.resolve())
        return path

    @staticmethod
    def slug_for(goal: str) -> str:
        return _slug_for(goal)

    # ---- CRUD ----------------------------------------------------------

    def create(self, goal: str, subtasks: list[dict]) -> dict:
        """Create (or replace) a plan from a goal + subtask drafts.
        A subtask draft is {what, done_criteria, needs_skill?}."""
        goal = (goal or "").strip()
        if not goal:
            raise ValueError("colony.quantify create needs a 'goal'")
        parsed = self._parse_subtasks(subtasks)
        if not parsed:
            raise ValueError(
                "colony.quantify create needs at least one subtask "
                "({what, done_criteria})"
            )
        slug = self.slug_for(goal)
        now = _iso(_utc_now())
        plan = {
            "slug": slug,
            "goal": goal,
            "created_at": now,
            "updated_at": now,
            "subtasks": [
                {
                    "id": f"t{i + 1}",
                    "what": s["what"],
                    "done_criteria": s["done_criteria"],
                    "status": "pending",
                    "evidence": "",
                    "needs_skill": s.get("needs_skill", ""),
                }
                for i, s in enumerate(parsed)
            ],
        }
        self._save(plan)
        return self._with_progress(plan)

    def update(self, slug: str, subtasks: list[dict]) -> dict:
        """Re-quantify a plan: subtasks are matched to the existing
        ones by their ``what`` text (case-insensitive). Matches keep
        their id, status, and evidence; new ones start pending;
        dropped ones are removed. This is how a plan stays honest
        about what is left without losing what is already done."""
        plan = self.load(slug)
        parsed = self._parse_subtasks(subtasks)
        if not parsed:
            raise ValueError(
                "colony.quantify update needs at least one subtask"
            )
        existing = {s["what"].strip().casefold(): s for s in plan["subtasks"]}
        max_n = 0
        for s in plan["subtasks"]:
            try:
                max_n = max(max_n, int(s["id"].lstrip("t")))
            except (ValueError, AttributeError):
                pass
        merged: list[dict] = []
        for s in parsed:
            key = s["what"].strip().casefold()
            old = existing.get(key)
            if old is not None:
                merged.append(
                    {
                        "id": old["id"],
                        "what": s["what"],
                        "done_criteria": s["done_criteria"],
                        "status": old["status"],
                        "evidence": old.get("evidence", ""),
                        "needs_skill": s.get("needs_skill")
                        or old.get("needs_skill", ""),
                    }
                )
            else:
                max_n += 1
                merged.append(
                    {
                        "id": f"t{max_n}",
                        "what": s["what"],
                        "done_criteria": s["done_criteria"],
                        "status": "pending",
                        "evidence": "",
                        "needs_skill": s.get("needs_skill", ""),
                    }
                )
        plan["subtasks"] = merged
        plan["updated_at"] = _iso(_utc_now())
        self._save(plan)
        return self._with_progress(plan)

    def load(self, slug: str) -> dict:
        path = self._plan_path(slug)
        if not path.exists():
            raise FileNotFoundError(f"no such plan: {slug}")
        plan = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(plan, dict) or "subtasks" not in plan:
            raise ValueError(f"plan file is corrupt: {slug}")
        return plan

    def list_plans(self) -> list[dict]:
        """All plans, most recently updated first, as summaries
        (slug, goal, progress, next subtask)."""
        out = []
        for path in sorted(self.dir.glob("*.json")):
            try:
                plan = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(plan, dict) or "subtasks" not in plan:
                continue
            out.append(self._with_progress(plan))
        out.sort(key=lambda p: p.get("updated_at", ""), reverse=True)
        return out

    def mark(
        self, slug: str, subtask_id: str, status: str, evidence: str = ""
    ) -> dict:
        """Set one subtask's status. A subtask is done only when its
        done-criteria are met with evidence — pass the evidence (a
        file, a passing test, an output), not a feeling."""
        if status not in PLAN_STATUSES:
            raise ValueError(
                f"bad subtask status {status!r} — must be one of "
                f"{list(PLAN_STATUSES)}"
            )
        plan = self.load(slug)
        for sub in plan["subtasks"]:
            if sub["id"] == subtask_id:
                sub["status"] = status
                if (evidence or "").strip():
                    sub["evidence"] = evidence.strip()
                plan["updated_at"] = _iso(_utc_now())
                self._save(plan)
                return self._with_progress(plan)
        raise ValueError(f"no subtask {subtask_id!r} in plan {slug!r}")

    # ---- measuring -----------------------------------------------------

    @staticmethod
    def progress(plan: dict) -> dict:
        """done/total as a number. An empty plan measures 0% — there
        is nothing quantified yet, not nothing left to do."""
        total = len(plan.get("subtasks", []))
        done = sum(
            1 for s in plan.get("subtasks", []) if s.get("status") == "done"
        )
        return {
            "done": done,
            "total": total,
            "percent": round(100 * done / total) if total else 0,
        }

    @staticmethod
    def next_subtask(plan: dict) -> dict | None:
        """The highest-value next subtask: the first pending one,
        else the first in progress. Blocked ones are skipped for
        picking (they are still counted in the totals)."""
        subs = plan.get("subtasks", [])
        for status in ("pending", "in_progress"):
            for sub in subs:
                if sub.get("status") == status:
                    return dict(sub)
        return None

    def active_plan(self) -> dict | None:
        """Most recently updated plan with unfinished work, or None."""
        for summary in self.list_plans():
            if summary["progress"]["done"] < summary["progress"]["total"]:
                return self.load(summary["slug"])
        return None

    def requantify(self, slug: str | None = None) -> dict | None:
        """Re-measure a plan (default: the active plan) from its
        stored subtask statuses and save it. Returns the plan
        summary with progress + next subtask, or None when there is
        no plan to measure."""
        plan = self.load(slug) if slug else self.active_plan()
        if plan is None:
            return None
        plan["updated_at"] = _iso(_utc_now())
        self._save(plan)
        return self._with_progress(plan)

    # ---- internals -----------------------------------------------------

    def _with_progress(self, plan: dict) -> dict:
        out = dict(plan)
        out["progress"] = self.progress(plan)
        out["next"] = self.next_subtask(plan)
        return out

    def _save(self, plan: dict) -> None:
        path = self._plan_path(plan["slug"])
        path.write_text(json.dumps(plan, indent=2), encoding="utf-8")

    @staticmethod
    def _parse_subtasks(subtasks) -> list[dict]:
        if not isinstance(subtasks, list):
            raise ValueError("subtasks must be a list")
        parsed = []
        for i, raw in enumerate(subtasks):
            if not isinstance(raw, dict):
                raise ValueError(f"subtask {i} must be an object")
            what = (raw.get("what") or "").strip()
            criteria = (raw.get("done_criteria") or "").strip()
            if not what:
                raise ValueError(f"subtask {i} needs a 'what'")
            if not criteria:
                raise ValueError(f"subtask {i} needs a 'done_criteria'")
            parsed.append(
                {
                    "what": what,
                    "done_criteria": criteria,
                    "needs_skill": (raw.get("needs_skill") or "").strip(),
                }
            )
        return parsed


# ---------------------------------------------------------------- budget

# One new skill gap per heartbeat cycle (spec). The budget is set by
# the heartbeat before its model turn and cleared after; outside a
# heartbeat cycle no budget is set and interactive learns are
# unbounded by it (each call is a deliberate act, still bounded by
# depth/attempt caps). Same late-binding pattern as the spawn loop.
_learn_budget = None


class LearnBudget:
    """One gap per cycle: the first gap named in a cycle is the
    cycle's learn; any other gap is refused until the next cycle.
    Read-only queries (list/status) never touch the budget."""

    def __init__(self):
        self.gap: str | None = None

    def allow(self, gap_slug: str) -> bool:
        if self.gap is None:
            self.gap = gap_slug
            return True
        return self.gap == gap_slug


def set_learn_budget(budget: LearnBudget | None) -> None:
    global _learn_budget
    _learn_budget = budget


def get_learn_budget() -> LearnBudget | None:
    return _learn_budget


# ---------------------------------------------------------------- learn


class LearnEngine:
    """The recursive self-teaching loop for one named capability
    gap. Actions, in loop order: start → draft → test → register →
    use. A failed test counts as an attempt; three failed attempts
    block the skill (record + plan subtask + trail) and further
    learn attempts are refused. A new draft invalidates the old
    test, so register always requires a fresh passing test."""

    def __init__(self, workspace_root: str | Path, ledger=None):
        self.root = Path(workspace_root).expanduser().resolve()
        self.learn_dir = self.root / ".arden" / "learn"
        self.skills_dir = self.root / ".arden" / "skills"
        self.learn_dir.mkdir(parents=True, exist_ok=True)
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        self.ledger = ledger or TrailLedger(workspace_root)
        self.plans = PlanStore(workspace_root)
        self._registry = None

    def set_registry(self, registry) -> None:
        """Late binding (like set_spawn_loop): the registry is built
        after this engine, so it is handed over once it exists."""
        self._registry = registry

    @property
    def registry(self):
        if self._registry is None:
            raise ValueError("learn engine has no registry yet")
        return self._registry

    # ---- records -------------------------------------------------------

    def _record_path(self, slug: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", slug or ""):
            raise ValueError(f"bad skill slug: {slug!r}")
        path = (self.learn_dir / f"{slug}.json").resolve()
        path.relative_to(self.learn_dir.resolve())
        return path

    def _skill_path(self, slug: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", slug or ""):
            raise ValueError(f"bad skill slug: {slug!r}")
        path = (self.skills_dir / f"{slug}.json").resolve()
        path.relative_to(self.skills_dir.resolve())
        return path

    def _load_record(self, slug: str) -> dict | None:
        path = self._record_path(slug)
        if not path.exists():
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
        return record if isinstance(record, dict) else None

    def _save_record(self, record: dict) -> None:
        record["updated_at"] = _iso(_utc_now())
        path = self._record_path(record["slug"])
        path.write_text(json.dumps(record, indent=2), encoding="utf-8")

    def _trail(self, gap: str, what: str, next_step: str = "") -> None:
        try:
            self.ledger.leave(
                who="arden:learn",
                where=f"learn/{_slug_for(gap)}",
                what=what,
                next_step=next_step,
            )
        except Exception:
            pass  # a trail is bookkeeping; it never fails the learn

    # ---- the loop ------------------------------------------------------

    def start(
        self, gap: str, goal: str = "", plan_slug: str = "", subtask_id: str = "",
        depth: int = 0,
    ) -> dict:
        """Name the gap. Returns the learn record + what to do next:
        read the docs/source in the workspace, then draft the skill
        as steps of existing tools. ``depth`` is the recursion depth
        the skill is learned at (0 for a top-level learn; a nested
        colony.learn step carries its parent's depth + 1, so the
        depth cap survives across skills — a fresh record at depth 2
        may not draft a further nested learn)."""
        gap = (gap or "").strip()
        if not gap:
            raise ValueError("colony.learn start needs a 'gap' (the missing capability)")
        reason = forbidden_reason(gap)
        if reason:
            raise ValueError(
                f"cannot learn {gap!r}: {reason} — a self-taught skill "
                "can never be a trading, shell, MCP, or credential tool"
            )
        try:
            depth = int(depth)
        except (TypeError, ValueError):
            raise ValueError("colony.learn start 'depth' must be a number")
        if depth < 0 or depth > MAX_LEARN_DEPTH:
            raise ValueError(
                f"learn depth {depth} exceeds the cap ({MAX_LEARN_DEPTH})"
            )
        slug = _slug_for(gap)
        record = self._load_record(slug)
        if record is not None and record.get("status") == "blocked":
            raise ValueError(
                f"skill {gap!r} is blocked after 3 failed attempts — "
                "delete its record under .arden/learn/ to clear it"
            )
        if record is not None and record.get("status") == "registered":
            return {"ok": True, "already_learned": True, "skill": self._skill_summary(record)}
        now = _iso(_utc_now())
        record = record or {
            "slug": slug,
            "gap": gap,
            "goal": (goal or "").strip(),
            "status": "started",
            "depth": depth,
            "attempts": 0,
            "steps": [],
            "test_result": None,
            "plan_slug": (plan_slug or "").strip(),
            "subtask_id": (subtask_id or "").strip(),
            "created_at": now,
        }
        if (goal or "").strip():
            record["goal"] = goal.strip()
        if (plan_slug or "").strip():
            record["plan_slug"] = plan_slug.strip()
        if (subtask_id or "").strip():
            record["subtask_id"] = subtask_id.strip()
        record["status"] = "started"
        self._save_record(record)
        self._trail(gap, f"learn started: {gap}", "draft the skill as steps of existing tools")
        return {
            "ok": True,
            "skill": self._skill_summary(record),
            "next": (
                "Read the docs/source for the tools you need "
                "(server/tools.py shows the registry pattern), then "
                "draft the skill with colony.learn draft: a list of "
                "steps, each an existing tool + arguments."
            ),
        }

    def draft(self, gap: str, steps, depth: int = 0) -> dict:
        """Draft the skill as a recipe of existing tools. Validates
        every step; a draft that fails validation is refused and
        does NOT count as a learn attempt (attempts count failed
        tests). A new draft invalidates the old test."""
        gap = (gap or "").strip()
        if not gap:
            raise ValueError("colony.learn draft needs a 'gap'")
        slug = _slug_for(gap)
        record = self._load_record(slug)
        if record is None:
            raise ValueError(
                f"no learn started for {gap!r} — run colony.learn start first"
            )
        if record.get("status") == "blocked":
            raise ValueError(f"skill {gap!r} is blocked after 3 failed attempts")
        if record.get("status") == "registered":
            raise ValueError(
                f"skill {gap!r} is already registered — start a new gap to learn something else"
            )
        try:
            depth = int(depth)
        except (TypeError, ValueError):
            raise ValueError("colony.learn draft 'depth' must be a number")
        if depth < 0 or depth > MAX_LEARN_DEPTH:
            raise ValueError(
                f"learn depth {depth} exceeds the cap ({MAX_LEARN_DEPTH})"
            )
        errors = self.validate_recipe(steps, depth)
        if errors:
            raise ValueError(
                "recipe refused: " + "; ".join(errors)
            )
        record["steps"] = self._normalize_steps(steps, depth)
        record["depth"] = depth
        record["test_result"] = None
        record["status"] = "drafted"
        self._save_record(record)
        self._trail(gap, f"skill drafted ({len(record['steps'])} steps)", "test it with colony.learn test")
        return {
            "ok": True,
            "skill": self._skill_summary(record),
            "next": "Test it with colony.learn test — read-only steps run for real, write steps are validated only.",
        }

    def test(self, gap: str, task_id: str = "") -> dict:
        """Run the skill's test. Read-only steps execute for real;
        write steps are validated only (a test never writes), and
        nested colony.learn steps are validated only (they would
        recurse). A failed test counts as an attempt; three failed
        attempts block the skill."""
        gap = (gap or "").strip()
        if not gap:
            raise ValueError("colony.learn test needs a 'gap'")
        slug = _slug_for(gap)
        record = self._load_record(slug)
        if record is None:
            raise ValueError(f"no learn started for {gap!r}")
        if record.get("status") == "blocked":
            raise ValueError(f"skill {gap!r} is blocked after 3 failed attempts")
        if not record.get("steps"):
            raise ValueError(f"nothing drafted for {gap!r} — run colony.learn draft first")
        errors = self.validate_recipe(record["steps"], record.get("depth", 0))
        if errors:
            return self._fail_attempt(
                record, "recipe no longer validates: " + "; ".join(errors)
            )
        results = []
        failed = None
        for step in record["steps"]:
            tool = step["tool"]
            args = step.get("arguments", {})
            definition = self.registry.get(tool)
            if definition is None:
                failed = f"step {tool!r} is no longer a registered tool"
                results.append({"tool": tool, "ok": False, "error": failed})
                break
            if definition.risk_level == RiskLevel.READ_ONLY:
                outcome = self.registry.execute(
                    task_id or f"learn-test:{slug}",
                    ToolCall(tool_name=tool, arguments=args),
                )
                results.append(
                    {
                        "tool": tool,
                        "ok": outcome.ok,
                        "error": outcome.message if not outcome.ok else "",
                    }
                )
                if not outcome.ok:
                    failed = f"step {tool!r} failed: {outcome.message}"
                    break
            elif tool == "colony.learn":
                results.append(
                    {"tool": tool, "ok": True, "note": "validated only (no recursion in test)"}
                )
            else:
                results.append(
                    {
                        "tool": tool,
                        "ok": True,
                        "note": "write step validated only — a test never writes",
                    }
                )
        if failed is not None:
            return self._fail_attempt(record, failed, results)
        record["test_result"] = {
            "ok": True,
            "steps": results,
            "tested_at": _iso(_utc_now()),
        }
        record["status"] = "tested"
        self._save_record(record)
        self._trail(gap, f"skill test passed ({len(results)} steps)", "register it with colony.learn register")
        return {
            "ok": True,
            "skill": self._skill_summary(record),
            "steps": results,
            "next": "Register it with colony.learn register.",
        }

    def register(self, gap: str) -> dict:
        """Register the skill — only after its test passes. The
        skill file lands under .arden/skills/ and the skill is
        listed by colony.learn list from then on."""
        gap = (gap or "").strip()
        if not gap:
            raise ValueError("colony.learn register needs a 'gap'")
        slug = _slug_for(gap)
        record = self._load_record(slug)
        if record is None:
            raise ValueError(f"no learn started for {gap!r}")
        if record.get("status") == "blocked":
            raise ValueError(f"skill {gap!r} is blocked after 3 failed attempts")
        test_result = record.get("test_result") or {}
        if record.get("status") != "tested" or not test_result.get("ok"):
            raise ValueError(
                f"skill {gap!r} has no passing test — run colony.learn "
                "test first. A skill registers only after its test passes."
            )
        skill = {
            "name": record["gap"],
            "slug": slug,
            "goal": record.get("goal", ""),
            "steps": record["steps"],
            "depth": record.get("depth", 0),
            "registered_at": _iso(_utc_now()),
            "test_result": test_result,
        }
        path = self._skill_path(slug)
        path.write_text(json.dumps(skill, indent=2), encoding="utf-8")
        record["status"] = "registered"
        self._save_record(record)
        self._trail(gap, f"skill registered ({len(skill['steps'])} steps)", "use it with colony.learn use")
        return {"ok": True, "skill": self._skill_summary(record)}

    def use(self, gap: str, task_id: str = "") -> dict:
        """Use a registered skill: run its steps through the
        registry, one at a time. Read-only steps execute directly.
        Write steps are NOT executed here — they are returned as
        pending_writes (with fingerprints) for the planner to
        perform through workspace.write, so the approval card
        appears exactly as usual."""
        from .policy import CapabilityPolicy

        gap = (gap or "").strip()
        if not gap:
            raise ValueError("colony.learn use needs a 'gap'")
        slug = _slug_for(gap)
        record = self._load_record(slug)
        if record is None or record.get("status") != "registered":
            raise ValueError(
                f"skill {gap!r} is not registered — run colony.learn "
                "start, draft, test, register first"
            )
        path = self._skill_path(slug)
        if not path.exists():
            raise ValueError(f"registered skill file is missing for {gap!r}")
        skill = json.loads(path.read_text(encoding="utf-8"))
        results = []
        pending_writes = []
        for step in skill.get("steps", []):
            tool = step["tool"]
            args = step.get("arguments", {})
            definition = self.registry.get(tool)
            if definition is None:
                results.append({"tool": tool, "ok": False, "error": "tool no longer registered"})
                return {
                    "ok": False,
                    "skill": self._skill_summary(record),
                    "results": results,
                    "pending_writes": pending_writes,
                }
            if definition.risk_level == RiskLevel.WORKSPACE_WRITE:
                call = ToolCall(tool_name=tool, arguments=args)
                pending_writes.append(
                    {
                        "tool": tool,
                        "arguments": args,
                        "fingerprint": CapabilityPolicy.action_fingerprint(call),
                        "note": "needs approval — perform with workspace.write",
                    }
                )
                results.append(
                    {"tool": tool, "ok": True, "note": "write step held for approval"}
                )
                continue
            outcome = self.registry.execute(
                task_id or f"learn-use:{slug}",
                ToolCall(tool_name=tool, arguments=args),
            )
            results.append(
                {
                    "tool": tool,
                    "ok": outcome.ok,
                    "error": outcome.message if not outcome.ok else "",
                    "data": outcome.data if outcome.ok else None,
                }
            )
            if not outcome.ok:
                return {
                    "ok": False,
                    "skill": self._skill_summary(record),
                    "results": results,
                    "pending_writes": pending_writes,
                }
        self._trail(gap, f"skill used ({len(results)} steps)", "")
        return {
            "ok": True,
            "skill": self._skill_summary(record),
            "results": results,
            "pending_writes": pending_writes,
        }

    def list_skills(self) -> dict:
        """Registered skills + learn records in progress."""
        skills = []
        for path in sorted(self.skills_dir.glob("*.json")):
            try:
                skill = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(skill, dict) and "slug" in skill:
                skills.append(
                    {
                        "name": skill.get("name"),
                        "slug": skill.get("slug"),
                        "goal": skill.get("goal", ""),
                        "steps": len(skill.get("steps", [])),
                        "registered_at": skill.get("registered_at"),
                    }
                )
        learning = []
        for path in sorted(self.learn_dir.glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(record, dict) and "slug" in record:
                learning.append(self._skill_summary(record))
        return {"skills": skills, "learning": learning}

    def status(self, gap: str) -> dict:
        gap = (gap or "").strip()
        if not gap:
            raise ValueError("colony.learn status needs a 'gap'")
        record = self._load_record(_slug_for(gap))
        if record is None:
            raise ValueError(f"no learn started for {gap!r}")
        return {"ok": True, "skill": self._skill_summary(record)}

    # ---- validation ------------------------------------------------------

    def validate_recipe(self, steps, depth: int = 0) -> list[str]:
        """Validate a drafted recipe. Returns a list of errors
        (empty = valid). A recipe step may be a colony.learn step
        only while depth < MAX_LEARN_DEPTH — that is the recursion
        bound, enforced here and re-checked at use time by the
        depth carried in the step's arguments."""
        errors: list[str] = []
        if not isinstance(steps, list) or not steps:
            return ["recipe needs at least one step ({tool, arguments})"]
        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                errors.append(f"step {i} must be an object")
                continue
            tool = step.get("tool", "")
            args = step.get("arguments", {})
            if not isinstance(tool, str) or not tool:
                errors.append(f"step {i} needs a 'tool' name")
                continue
            if not isinstance(args, dict):
                errors.append(f"step {i} ({tool}): 'arguments' must be an object")
                continue
            reason = forbidden_reason(tool)
            if reason:
                errors.append(f"step {i}: {reason}")
                continue
            definition = self.registry.get(tool)
            if definition is None:
                errors.append(f"step {i}: unknown tool {tool!r}")
                continue
            if definition.risk_level in FORBIDDEN_RISK_LEVELS:
                errors.append(
                    f"step {i}: tool {tool!r} is "
                    f"{definition.risk_level.value} — a self-taught "
                    "skill can never be a trading or shell tool"
                )
                continue
            if tool == "colony.learn":
                if depth >= MAX_LEARN_DEPTH:
                    errors.append(
                        f"step {i}: colony.learn would exceed the "
                        f"recursion depth cap ({MAX_LEARN_DEPTH})"
                    )
                continue
            if tool == "workspace.write":
                path = (args.get("path") or "").strip()
                if not path:
                    errors.append(f"step {i}: workspace.write needs a 'path'")
                    continue
                if _is_protected_name(Path(path).name) or _is_protected_path(
                    Path(path)
                ):
                    errors.append(
                        f"step {i}: write to a protected path {path!r} "
                        "is never allowed in a self-taught skill"
                    )
                    continue
            err = _validate_object(args, definition.input_schema)
            if err:
                errors.append(f"step {i} ({tool}): {err}")
        return errors

    # ---- attempts / blockers ----------------------------------------------

    def _fail_attempt(
        self, record: dict, reason: str, results: list | None = None
    ) -> dict:
        """A failed test counts as an attempt. Three failed
        attempts block the skill — record + plan subtask + trail —
        and further learn attempts are refused."""
        record["attempts"] = int(record.get("attempts", 0)) + 1
        record["status"] = "failed"
        record["test_result"] = {
            "ok": False,
            "error": reason,
            "steps": results or [],
            "tested_at": _iso(_utc_now()),
        }
        blocked = record["attempts"] >= MAX_LEARN_ATTEMPTS
        if blocked:
            record["status"] = "blocked"
            self._save_record(record)
            self._block_plan_subtask(record, reason)
            self._trail(
                record["gap"],
                f"BLOCKER: learn failed after {MAX_LEARN_ATTEMPTS} attempts — {reason}",
                "blocked: do not retry; pick another subtask or ask O.G.",
            )
            return {
                "ok": False,
                "error": reason,
                "attempts": record["attempts"],
                "blocked": True,
                "skill": self._skill_summary(record),
            }
        self._save_record(record)
        self._trail(
            record["gap"],
            f"learn attempt {record['attempts']} failed — {reason}",
            "fix the recipe and test again",
        )
        return {
            "ok": False,
            "error": reason,
            "attempts": record["attempts"],
            "blocked": False,
            "skill": self._skill_summary(record),
        }

    def _block_plan_subtask(self, record: dict, reason: str) -> None:
        """A failed learn becomes a blocker in the plan too: the
        subtask that needed the skill is marked blocked, with the
        reason as evidence. Never an infinite loop."""
        plan_slug = (record.get("plan_slug") or "").strip()
        subtask_id = (record.get("subtask_id") or "").strip()
        if not plan_slug or not subtask_id:
            return
        try:
            self.plans.mark(
                plan_slug,
                subtask_id,
                "blocked",
                evidence=(
                    f"learn failed after {MAX_LEARN_ATTEMPTS} attempts: {reason}"
                ),
            )
        except (FileNotFoundError, ValueError):
            pass

    # ---- helpers -----------------------------------------------------------

    def _normalize_steps(self, steps: list[dict], depth: int) -> list[dict]:
        """Store the recipe with colony.learn steps carrying their
        depth (parent depth + 1), so the bound survives into use:
        a nested learn validates against the depth it runs at."""
        out = []
        for step in steps:
            entry = {"tool": step["tool"], "arguments": dict(step.get("arguments", {}))}
            if step["tool"] == "colony.learn":
                entry["arguments"]["depth"] = depth + 1
            out.append(entry)
        return out

    @staticmethod
    def _skill_summary(record: dict) -> dict:
        return {
            "name": record.get("gap"),
            "slug": record.get("slug"),
            "goal": record.get("goal", ""),
            "status": record.get("status"),
            "depth": record.get("depth", 0),
            "attempts": record.get("attempts", 0),
            "steps": len(record.get("steps", [])),
            "plan_slug": record.get("plan_slug", ""),
            "subtask_id": record.get("subtask_id", ""),
        }


def plan_text(summary: dict | None) -> str:
    """The active plan as a short block for a heartbeat prompt:
    the measured number, the next subtask, and whether it is
    blocked on a missing skill."""
    if summary is None:
        return "(no active plan — use colony.quantify to make one when you have a goal)"
    progress = summary["progress"]
    lines = [
        f"- {summary['slug']}: {summary['goal']} — "
        f"{progress['done']}/{progress['total']} done "
        f"({progress['percent']}%)."
    ]
    nxt = summary.get("next")
    if nxt:
        line = (
            f"  Next: {nxt['id']} {nxt['what']} "
            f"(done when: {nxt['done_criteria']})"
        )
        if nxt.get("needs_skill"):
            line += f" — needs skill: {nxt['needs_skill']}"
        lines.append(line)
    else:
        lines.append("  Nothing left — all subtasks are done or blocked.")
    return "\n".join(lines)
