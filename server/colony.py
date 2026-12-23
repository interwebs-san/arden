"""Colony tools (v2.2) — pheromone trails, spawner, heartbeat.
Self-teach (v2.3) is in server/learn.py: quantify + recursive
learn. The heartbeat re-quantifies the active plan each cycle
and allows one new skill gap per cycle (LearnBudget).

Arden as colony lead (DESIGN.md, ~/workspace/arden-colony/DESIGN.md):
on a 30-minute heartbeat she inventories the project, picks ONE
focused job, and either does it herself or spawns a specialist agent
with a written brief. Agents coordinate the way ant colonies do —
stigmergy: they leave pheromone markers in the environment (a ledger
of small JSON files under ``.arden/trails/``) for whoever comes next,
and the markers fade with time unless refreshed.

Safety, stated plainly — this module does NOT change the gates:
- A spawned child is a child planner run through the SAME registry,
  policy, and workspace confinement as Arden herself. Its writes go
  through the same fingerprint-scoped one-time approval (TTL 300s,
  diff preview, deny-by-default). Spawning is not a loophole.
- The child runs at most one level deep: a child that tries to spawn
  is refused (max depth 1), so the colony cannot recurse forever.
- Trail markers are Arden's own internal bookkeeping — the same
  class as the task_events rows in the SQLite store, which also
  never go through an approval card. They are confined to the
  ``.arden/trails/`` directory and can never address any other path:
  the ledger builds every filename itself from a sanitized slug plus
  a random id, and every resolved path is contained under the trails
  directory. ``colony.trail`` cannot read or write a user's file.
- No trading, no shell, no credentials anywhere in this module.
  Trade-watch is monitor/report/draft only, exactly like Arden.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

# Pheromone evaporation: strength halves every 24 hours unless the
# marker is refreshed. A marker nobody touches fades out of steering
# — old trails stop directing work, the way real pheromones fade.
DECAY_HALF_LIFE_SECONDS = 24 * 3600
TRAIL_STALE_BELOW = 0.05
MAX_SPAWN_DEPTH = 1

# The ledger lives inside the workspace, under Arden's own hidden
# directory — never in the user's project files.
TRAILS_DIR_NAME = ".arden"
TRAILS_SUBDIR = "trails"

# Inventory caps: the heartbeat walks project folders, it does not
# read file contents. 5000 files is the same cap the workspace
# status snapshot uses.
INVENTORY_MAX_FILES = 5000
_INVENTORY_SKIP_DIRS = {
    ".git", "__pycache__", "node_modules", ".arden_runtime",
    ".arden", ".venv", "venv",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(text: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def effective_strength(stored: float, when_iso: str, now: datetime | None = None) -> float:
    """Strength after evaporation: halves every 24h since ``when``."""
    when = _parse_iso(when_iso)
    if when is None:
        return 0.0
    now = now or _utc_now()
    age = max(0.0, (now - when).total_seconds())
    return float(stored) * (0.5 ** (age / DECAY_HALF_LIFE_SECONDS))


def _slug(text: str) -> str:
    """Filename-safe slug: lowercase, [a-z0-9-] only, max 48 chars."""
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:48] or "trail"


# ---------------------------------------------------------------- trails

class TrailLedger:
    """Pheromone ledger: one JSON file per marker, under
    ``<workspace>/.arden/trails/``. Every path is built here and
    contained under the trails directory — callers never supply a
    filename, only the marker's fields."""

    def __init__(self, workspace_root: str | Path):
        self.root = Path(workspace_root).expanduser().resolve()
        self.dir = self.root / TRAILS_DIR_NAME / TRAILS_SUBDIR
        self.dir.mkdir(parents=True, exist_ok=True)

    def _marker_path(self, marker_id: str) -> Path:
        """The file for a marker id. The id is validated to a safe
        shape first, so no caller input can ever escape the dir."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", marker_id or ""):
            raise ValueError(f"bad marker id: {marker_id!r}")
        path = (self.dir / f"{marker_id}.json").resolve()
        path.relative_to(self.dir.resolve())
        return path

    def leave(
        self,
        who: str,
        where: str,
        what: str,
        next_step: str = "",
        strength: float = 1.0,
    ) -> dict:
        """Leave a pheromone marker. Returns the stored marker."""
        if not (where or "").strip():
            raise ValueError("trail.leave needs a 'where' (the area)")
        if not (what or "").strip():
            raise ValueError("trail.leave needs a 'what' (what was done)")
        marker_id = f"{_slug(where)}-{uuid.uuid4().hex[:8]}"
        now = _iso(_utc_now())
        marker = {
            "id": marker_id,
            "who": (who or "arden").strip() or "arden",
            "when": now,
            "where": where.strip(),
            "what": what.strip(),
            "next": (next_step or "").strip(),
            "strength": max(0.0, min(1.0, float(strength))),
            "created_at": now,
            "updated_at": now,
        }
        path = self._marker_path(marker_id)
        path.write_text(json.dumps(marker, indent=2), encoding="utf-8")
        return dict(marker, effective_strength=marker["strength"])

    def read(self, limit: int = 50) -> list[dict]:
        """All markers, strongest first (effective strength after
        decay). Stale markers (effective < 0.05) sort last and are
        flagged, not deleted — the record stays, the steering fades."""
        now = _utc_now()
        out = []
        for path in sorted(self.dir.glob("*.json")):
            try:
                marker = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(marker, dict) or "id" not in marker:
                continue
            eff = effective_strength(
                float(marker.get("strength", 0.0)), marker.get("when", ""), now
            )
            marker = dict(marker)
            marker["effective_strength"] = round(eff, 4)
            marker["stale"] = eff < TRAIL_STALE_BELOW
            out.append(marker)
        out.sort(key=lambda m: (-m["effective_strength"], m.get("when", "")))
        return out[: max(1, min(200, int(limit)))]

    def refresh(
        self, marker_id: str, what: str = "", next_step: str = ""
    ) -> dict:
        """Refresh a marker: strength back to 1.0, timestamp to now.
        Optionally update what/next. A refresh is how a trail stays
        alive — work done along it re-marks it."""
        path = self._marker_path(marker_id)
        if not path.exists():
            raise FileNotFoundError(f"no such trail marker: {marker_id}")
        marker = json.loads(path.read_text(encoding="utf-8"))
        now = _iso(_utc_now())
        marker["strength"] = 1.0
        marker["when"] = now
        marker["updated_at"] = now
        if (what or "").strip():
            marker["what"] = what.strip()
        if (next_step or "").strip():
            marker["next"] = next_step.strip()
        path.write_text(json.dumps(marker, indent=2), encoding="utf-8")
        return dict(marker, effective_strength=1.0)

    def summary_text(self, limit: int = 10) -> str:
        """One short block for a heartbeat prompt: the strongest
        trails and what each left as next."""
        markers = self.read(limit=limit)
        if not markers:
            return "(no trails yet — nothing has left a marker)"
        lines = []
        for m in markers:
            stale = " [stale]" if m.get("stale") else ""
            lines.append(
                f"- {m['where']} (by {m['who']}, strength "
                f"{m['effective_strength']:.2f}{stale}): {m['what']} "
                f"→ next: {m.get('next') or '(none)'}"
            )
        return "\n".join(lines)


# ---------------------------------------------------------------- inventory

def inventory_project(roots: list[str | Path]) -> dict:
    """Walk project folders and take stock — counts only, never
    file contents. Returns a summary the heartbeat can reason over:
    per-root file counts, files by extension, top directories, and
    total bytes. Roots outside the workspace are refused by the
    caller (HeartbeatService); this function only walks what it is
    given."""
    summary: dict = {"roots": [], "total_files": 0, "total_bytes": 0, "by_ext": {}}
    for raw in roots:
        root = Path(raw).expanduser().resolve()
        info: dict = {"root": str(root), "files": 0, "bytes": 0, "dirs": {}}
        if not root.exists() or not root.is_dir():
            info["error"] = "not a directory"
            summary["roots"].append(info)
            continue
        by_ext: dict[str, int] = {}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _INVENTORY_SKIP_DIRS]
            rel_dir = os.path.relpath(dirpath, root)
            for name in filenames:
                if info["files"] >= INVENTORY_MAX_FILES:
                    break
                info["files"] += 1
                try:
                    size = (Path(dirpath) / name).stat().st_size
                except OSError:
                    size = 0
                info["bytes"] += size
                ext = Path(name).suffix.lower() or "(no ext)"
                by_ext[ext] = by_ext.get(ext, 0) + 1
                top = rel_dir.split(os.sep)[0] if rel_dir != "." else "."
                info["dirs"][top] = info["dirs"].get(top, 0) + 1
            if info["files"] >= INVENTORY_MAX_FILES:
                info["truncated"] = True
                break
        info["by_ext"] = dict(sorted(by_ext.items(), key=lambda kv: -kv[1])[:12])
        info["dirs"] = dict(sorted(info["dirs"].items(), key=lambda kv: -kv[1])[:12])
        summary["roots"].append(info)
        summary["total_files"] += info["files"]
        summary["total_bytes"] += info["bytes"]
        for ext, n in by_ext.items():
            summary["by_ext"][ext] = summary["by_ext"].get(ext, 0) + n
    summary["by_ext"] = dict(
        sorted(summary["by_ext"].items(), key=lambda kv: -kv[1])[:12]
    )
    return summary


def inventory_text(summary: dict) -> str:
    """The inventory as a short block for a heartbeat prompt."""
    lines = [
        f"Project inventory: {summary['total_files']} files, "
        f"{summary['total_bytes']} bytes."
    ]
    for info in summary["roots"]:
        if info.get("error"):
            lines.append(f"- {info['root']}: {info['error']}")
            continue
        lines.append(
            f"- {info['root']}: {info['files']} files, "
            f"{info['bytes']} bytes"
            + (" (truncated at 5000)" if info.get("truncated") else "")
        )
        if info.get("dirs"):
            lines.append(
                "  top folders: "
                + ", ".join(f"{d} ({n})" for d, n in info["dirs"].items())
            )
        if info.get("by_ext"):
            lines.append(
                "  by type: "
                + ", ".join(f"{e} ({n})" for e, n in info["by_ext"].items())
            )
    return "\n".join(lines)


# ---------------------------------------------------------------- spawner

# The loop a child run uses — set by app.py once the AgentLoop
# exists (the registry is built before the loop, so this is late
# binding, not a constructor argument). Tests set it the same way.
_spawn_loop = None


def set_spawn_loop(loop) -> None:
    """Register the AgentLoop child runs execute through."""
    global _spawn_loop
    _spawn_loop = loop


def get_spawn_loop():
    return _spawn_loop


_spawn_depth = threading.local()


def validate_brief(brief: dict, registry=None) -> dict:
    """Validate and normalize a spawn brief. Raises ValueError on
    anything the child cannot honestly run."""
    if not isinstance(brief, dict):
        raise ValueError("spawn brief must be an object")
    goal = (brief.get("goal") or "").strip()
    if not goal:
        raise ValueError("spawn brief needs a 'goal'")
    tools = brief.get("tools") or []
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
        raise ValueError("spawn brief 'tools' must be a list of tool names")
    if registry is not None:
        unknown = [t for t in tools if registry.get(t) is None]
        if unknown:
            raise ValueError(f"spawn brief names unknown tools: {unknown}")
    scope = (brief.get("scope") or ".").strip() or "."
    done = (brief.get("done_criteria") or "").strip()
    return {
        "goal": goal,
        "tools": list(tools),
        "scope": scope,
        "done_criteria": done or goal,
    }


def render_brief_message(brief: dict) -> str:
    """The brief as the child run's opening message."""
    tools_line = (
        "You may use these tools only: " + ", ".join(brief["tools"])
        if brief["tools"]
        else "You may use the read-only tools, and workspace.write only "
        "when the job needs a file changed (it will ask the user for "
        "approval first, as always)."
    )
    return (
        "You are a specialist agent spawned by Arden, the colony lead, "
        "for ONE job. Do this job and nothing else; when it is done, "
        "report back briefly and stop.\n\n"
        f"Goal: {brief['goal']}\n"
        f"Files in scope: {brief['scope']} (do not touch anything "
        "outside this scope)\n"
        f"{tools_line}\n"
        f"Done when: {brief['done_criteria']}\n\n"
        "Rules you inherit from Arden: file writes always need the "
        "user's approval — emit the write call and stop, the server "
        "shows the approval card. Never read credentials, keys, or "
        ".env files. Never trade, never run shell commands, never "
        "claim something was done before a tool result says so. "
        "Do not spawn other agents."
    )


def run_child(brief: dict) -> dict:
    """Run one child planner turn synchronously and report back.
    Runs in the caller's thread (the parent turn's tool-call thread),
    one child at a time — the colony is a queue, not a swarm."""
    loop = get_spawn_loop()
    if loop is None:
        return {
            "ok": False,
            "error": "no agent loop registered for spawning",
        }
    depth = getattr(_spawn_depth, "value", 0)
    if depth >= MAX_SPAWN_DEPTH:
        return {
            "ok": False,
            "error": "colony.spawn is disabled inside a spawned run "
            "(max depth 1 — a child cannot spawn)",
        }
    _spawn_depth.value = depth + 1
    try:
        store = loop.store
        child_task = store.create_task("colony: " + brief["goal"])
        events: list[dict] = []
        cancel = threading.Event()
        try:
            loop.run_turn(
                child_task,
                render_brief_message(brief),
                "auto",
                events.append,
                cancel,
            )
        except Exception as exc:  # a child loop bug ends the child, not the parent
            store.update_task(child_task, status="FAILED", error=str(exc))
            return {
                "ok": False,
                "run_id": child_task,
                "status": "FAILED",
                "error": f"child loop error: {type(exc).__name__}: {exc}",
                "report": "",
                "tool_calls": 0,
            }
        text = "".join(
            e.get("text", "") for e in events if e.get("type") == "token"
        )
        tool_calls = sum(
            1 for e in events if e.get("type") == "tool_result"
        )
        denied = any(
            e.get("type") == "tool_result"
            and isinstance(e.get("result"), dict)
            and e["result"].get("error_code") == "denied"
            for e in events
        )
        task = store.get_task(child_task) or {}
        status = task.get("status", "COMPLETED")
        store.update_task(child_task, report=text[:2000])
        return {
            "ok": True,
            "run_id": child_task,
            "status": status,
            "report": text.strip(),
            "tool_calls": tool_calls,
            "denied": denied,
        }
    finally:
        _spawn_depth.value = depth


# ---------------------------------------------------------------- heartbeat

HEARTBEAT_PROMPT_TEMPLATE = """Heartbeat cycle — you are Arden, the colony lead, doing your
30-minute round on the project. Work from the trails and the
inventory below; do not re-walk the whole tree yourself.

Trails (strongest first — these are the pheromones left by earlier
work, yours or a specialist's; read them before acting):
{trails}

Inventory (counts only):
{inventory}

Plans (re-quantified this cycle — progress is a measured number,
not a feeling; re-measure it with colony.quantify, never guess it):
{plans}

Pick ONE focused job — the highest-value next step, not five jobs.
Small job: do it yourself with your tools. Bigger or specialized
job: spawn ONE specialist with colony.spawn and a clear brief.
If the next subtask of the active plan is blocked on a missing
skill, run ONE colony.learn step this cycle (start, draft, test,
or register, as appropriate) — at most one new skill per cycle.
If a learn fails three times it becomes a blocker: record it in
the plan and the trails, and move on to the next subtask. Never
loop on a failed learn.
Then leave a trail marker with colony.trail (where, what you did,
what is next) so the next cycle starts informed. If there is
genuinely nothing worth doing, leave a trail saying so and stop.
Keep your reply short: what you picked, what happened, what is next.
"""


class HeartbeatService:
    """The 30-minute heartbeat: a background thread that runs one
    cycle per interval while the server is up. A cycle never runs
    while a chat turn is active — it takes the turn lock
    non-blocking and skips the cycle when the user is talking to
    Arden instead. The thread is a daemon; closing the server stops
    it. Cycle notes are kept in the state DB as task events, so the
    log surface shows them."""

    def __init__(self, config, loop, store, workspace, turn_guard):
        self.config = config
        self.loop = loop
        self.store = store
        self.workspace = workspace
        self.turn_guard = turn_guard
        self.ledger = TrailLedger(workspace.root)
        self.enabled = bool(getattr(config, "heartbeat_enabled", True))
        self.interval_seconds = max(
            60, int(getattr(config, "heartbeat_minutes", 30)) * 60
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.last_cycle: dict | None = None
        self.cycles_run = 0
        self.cycles_skipped = 0

    # ---- configuration -------------------------------------------------

    def inventory_roots(self) -> list[Path]:
        """Configured roots, defaulting to the workspace root. Roots
        outside the workspace are refused — the heartbeat inventories
        what Arden may work on, nothing else."""
        raw = list(getattr(self.config, "heartbeat_roots", ()) or ())
        roots: list[Path] = []
        ws = self.workspace.root.resolve()
        for entry in raw:
            try:
                path = Path(entry).expanduser().resolve()
                path.relative_to(ws)
            except (ValueError, OSError):
                continue
            roots.append(path)
        return roots or [ws]

    # ---- status / toggle ------------------------------------------------

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "interval_minutes": self.interval_seconds // 60,
            "running": self._thread is not None and self._thread.is_alive(),
            "cycles_run": self.cycles_run,
            "cycles_skipped": self.cycles_skipped,
            "last_cycle": self.last_cycle,
            "inventory_roots": [str(p) for p in self.inventory_roots()],
        }

    def set_enabled(self, enabled: bool) -> dict:
        self.enabled = bool(enabled)
        return self.status()

    # ---- thread ----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="arden-heartbeat"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5)

    def _run_loop(self) -> None:
        while not self._stop.wait(timeout=self.interval_seconds):
            if not self.enabled:
                continue
            try:
                self.run_cycle_once()
            except Exception:
                # A failed cycle must never kill the heartbeat thread.
                continue

    # ---- one cycle -------------------------------------------------------

    def run_cycle_once(self) -> dict:
        """Run one heartbeat cycle now. Returns the cycle note.
        Skips (and counts) when disabled or when a chat turn holds
        the turn lock."""
        if not self.enabled:
            self.cycles_skipped += 1
            return {"ok": False, "skipped": "heartbeat disabled"}
        # The heartbeat takes the same turn guard as /api/chat, as a
        # "heartbeat" turn: a hung cycle is clearable the same way
        # a hung chat turn is, and the guard's generation swap keeps
        # a late cycle finally from freeing a newer chat turn.
        handle = self.turn_guard.acquire("heartbeat", kind="heartbeat")
        if handle is None:
            self.cycles_skipped += 1
            return {"ok": False, "skipped": "a chat turn is running"}
        try:
            return self._cycle_locked()
        finally:
            self.turn_guard.release(handle)

    def _cycle_locked(self) -> dict:
        task_id = self.store.create_task("heartbeat cycle")
        self.store.add_event(task_id, "heartbeat_started", {})
        trails = self.ledger.summary_text(limit=10)
        summary = inventory_project(self.inventory_roots())
        inv_text = inventory_text(summary)
        # Self-teach (v2.3): re-quantify the active plan before the
        # model turn, so the cycle reasons over a measured number.
        # One new skill gap per cycle — the budget is set here and
        # cleared after the turn, so the learn handler enforces it.
        from .learn import LearnBudget, PlanStore, plan_text, set_learn_budget

        plan_state = None
        try:
            plan_state = PlanStore(self.workspace.root).requantify()
        except Exception:
            plan_state = None
        plans_text = plan_text(plan_state)
        prompt = HEARTBEAT_PROMPT_TEMPLATE.format(
            trails=trails, inventory=inv_text, plans=plans_text
        )
        budget = LearnBudget()
        set_learn_budget(budget)
        events: list[dict] = []
        cancel = threading.Event()
        try:
            self.loop.run_turn(task_id, prompt, "auto", events.append, cancel, kind="heartbeat")
        except Exception as exc:
            set_learn_budget(None)
            self.store.update_task(task_id, status="FAILED", error=str(exc))
            note = {"ok": False, "task_id": task_id, "error": str(exc)}
            with self._lock:
                self.last_cycle = note
            return note
        finally:
            set_learn_budget(None)
        text = "".join(
            e.get("text", "") for e in events if e.get("type") == "token"
        ).strip()
        tool_calls = sum(
            1 for e in events if e.get("type") == "tool_result"
        )
        try:
            self.ledger.leave(
                who="arden:heartbeat",
                where="heartbeat",
                what=f"cycle done ({tool_calls} tool calls): "
                + (text[:200] or "no reply text"),
                next_step="next cycle in "
                f"{self.interval_seconds // 60} minutes",
            )
        except Exception:
            pass  # the trail is bookkeeping; a failed marker never fails the cycle
        note = {
            "ok": True,
            "task_id": task_id,
            "files": summary["total_files"],
            "bytes": summary["total_bytes"],
            "tool_calls": tool_calls,
            "report": text[:1000],
            "plan": plan_state,
        }
        self.store.add_event(task_id, "heartbeat_cycle", note)
        self.store.update_task(task_id, status="COMPLETED", report=text[:2000])
        with self._lock:
            self.last_cycle = note
            self.cycles_run += 1
        return note
