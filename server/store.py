"""SQLite store — tasks, events, approvals, catalog seed.

Follows SPEC.md §1.2 / §3.3 (planner ``store.py``) with the v1
additions: ``arguments_json``, ``diff_preview``, ``summary``,
``base_hash`` and ``result_json`` columns on ``approvals``, and the
``pending`` / ``denied`` / ``approved`` statuses alongside
``granted`` / ``consumed``.

One transaction-scoped connection per operation, always closed;
``PRAGMA foreign_keys = ON`` per connection. An approval requires an
existing ``task_runs`` row (foreign key).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .policy import utc_now_iso

_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_runs (
  id TEXT PRIMARY KEY, goal TEXT NOT NULL, status TEXT NOT NULL,
  plan_json TEXT, report TEXT, error TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
  event_type TEXT NOT NULL, payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL, FOREIGN KEY (task_id) REFERENCES task_runs(id));
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY, task_id TEXT NOT NULL, tool_name TEXT NOT NULL,
  action_fingerprint TEXT NOT NULL, approved_by TEXT NOT NULL,
  status TEXT NOT NULL, expires_at TEXT NOT NULL, created_at TEXT NOT NULL,
  consumed_at TEXT,
  arguments_json TEXT NOT NULL DEFAULT '{}',
  diff_preview TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '',
  base_hash TEXT,
  result_json TEXT,
  FOREIGN KEY (task_id) REFERENCES task_runs(id));
CREATE UNIQUE INDEX IF NOT EXISTS idx_approvals_action
  ON approvals(task_id, tool_name, action_fingerprint, status);
CREATE TABLE IF NOT EXISTS command_catalog (
  name TEXT PRIMARY KEY, description TEXT NOT NULL, category TEXT NOT NULL,
  risk_level TEXT NOT NULL, aliases_json TEXT NOT NULL, source TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL);
-- Cloud fallback ledger (v2.4, Groq). One row per (UTC date, provider,
-- model): requests + tokens spent that day, and how many times the
-- provider answered 429. The caps are enforced against these rows
-- before every cloud call; the day rolls over at midnight UTC.
CREATE TABLE IF NOT EXISTS cloud_usage (
  date TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
  requests INTEGER NOT NULL DEFAULT 0,
  tokens_in INTEGER NOT NULL DEFAULT 0,
  tokens_out INTEGER NOT NULL DEFAULT 0,
  rate_limited INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (date, provider, model));
"""

_APPROVAL_COLUMNS = (
    "id, task_id, tool_name, action_fingerprint, approved_by, status,"
    " expires_at, created_at, consumed_at, arguments_json, diff_preview,"
    " summary, base_hash, result_json"
)


def _row_to_dict(row: sqlite3.Row) -> dict:
    return {key: row[key] for key in row.keys()}


class RuntimeStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    # ---- tasks / events -------------------------------------------------

    def create_task(self, goal: str) -> str:
        task_id = uuid.uuid4().hex
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO task_runs"
                " (id, goal, status, created_at, updated_at)"
                " VALUES (?, ?, 'RUNNING', ?, ?)",
                (task_id, goal, now, now),
            )
        return task_id

    def get_task(self, task_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_runs WHERE id = ?", (task_id,)
            ).fetchone()
        return _row_to_dict(row) if row else None

    def update_task(
        self,
        task_id: str,
        status: str | None = None,
        report: str | None = None,
        error: str | None = None,
    ) -> None:
        sets, params = [], []
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        if report is not None:
            sets.append("report = ?")
            params.append(report)
        if error is not None:
            sets.append("error = ?")
            params.append(error)
        if not sets:
            return
        sets.append("updated_at = ?")
        params.append(utc_now_iso())
        params.append(task_id)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE task_runs SET {', '.join(sets)} WHERE id = ?", params
            )

    def count_tasks(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM task_runs").fetchone()
        return int(row["n"])

    def add_event(self, task_id: str, event_type: str, payload: dict) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO task_events"
                " (task_id, event_type, payload_json, created_at)"
                " VALUES (?, ?, ?, ?)",
                (task_id, event_type, json.dumps(payload), utc_now_iso()),
            )

    def list_events(self, task_id: str, limit: int = 100) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM task_events WHERE task_id = ?"
                " ORDER BY id ASC LIMIT ?",
                (task_id, limit),
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def list_recent_events(self, limit: int = 20) -> list[dict]:
        """The v1 log surface backing the /logs command: newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM task_events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    # ---- approvals ------------------------------------------------------

    def create_pending_approval(
        self,
        task_id: str,
        tool_name: str,
        fingerprint: str,
        arguments: dict,
        diff_preview: str = "",
        summary: str = "",
        base_hash: str | None = None,
        approved_by: str = "local-ui",
        ttl_seconds: int = 300,
    ) -> dict:
        """Create a pending approval, reusing an existing pending/granted
        row for the same (task, tool, fingerprint) instead of inserting
        a duplicate (the unique index on that tuple + status, §1.2)."""
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM approvals WHERE task_id = ? AND tool_name = ?"
                " AND action_fingerprint = ? AND status IN ('pending', 'granted')"
                " ORDER BY created_at ASC LIMIT 1",
                (task_id, tool_name, fingerprint),
            ).fetchone()
            if existing:
                return _row_to_dict(existing)
            now = datetime.now(timezone.utc)
            expires = (now + timedelta(seconds=max(1, ttl_seconds))).isoformat()
            approval_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO approvals"
                f" ({_APPROVAL_COLUMNS}) VALUES"
                " (?, ?, ?, ?, ?, 'pending', ?, ?, NULL, ?, ?, ?, ?, NULL)",
                (
                    approval_id,
                    task_id,
                    tool_name,
                    fingerprint,
                    approved_by,
                    expires,
                    now.isoformat(),
                    json.dumps(arguments, ensure_ascii=False, sort_keys=True),
                    diff_preview,
                    summary,
                    base_hash,
                ),
            )
            row = conn.execute(
                f"SELECT {_APPROVAL_COLUMNS} FROM approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
            return _row_to_dict(row)

    def get_approval(self, approval_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_APPROVAL_COLUMNS} FROM approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
        return _row_to_dict(row) if row else None

    def list_pending_approvals(self) -> list[dict]:
        """Pending, unexpired approvals, oldest first (§3.1)."""
        now = utc_now_iso()
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_APPROVAL_COLUMNS} FROM approvals"
                " WHERE status = 'pending' AND expires_at > ?"
                " ORDER BY created_at ASC",
                (now,),
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def count_pending_approvals(self) -> int:
        now = utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM approvals"
                " WHERE status = 'pending' AND expires_at > ?",
                (now,),
            ).fetchone()
        return int(row["n"])

    def set_approval_status(
        self,
        approval_id: str,
        status: str,
        result_json: str | None = None,
    ) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            if result_json is not None:
                conn.execute(
                    "UPDATE approvals SET status = ?, consumed_at = ?,"
                    " result_json = ? WHERE id = ?",
                    (status, now, result_json, approval_id),
                )
            elif status in ("consumed", "approved"):
                conn.execute(
                    "UPDATE approvals SET status = ?, consumed_at = ?"
                    " WHERE id = ?",
                    (status, now, approval_id),
                )
            else:
                conn.execute(
                    "UPDATE approvals SET status = ? WHERE id = ?",
                    (status, approval_id),
                )

    def consume_approval(
        self, task_id: str, tool_name: str, fingerprint: str, now: str
    ) -> str | None:
        """One-time consume (§1.2 step 3): only a granted, unexpired
        row matches, and it flips to consumed exactly once."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM approvals WHERE task_id = ? AND tool_name = ?"
                " AND action_fingerprint = ? AND status = 'granted'"
                " AND expires_at > ? ORDER BY created_at ASC LIMIT 1",
                (task_id, tool_name, fingerprint, now),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE approvals SET status = 'consumed', consumed_at = ?"
                " WHERE id = ?",
                (now, row["id"]),
            )
            return row["id"]

    # ---- catalog --------------------------------------------------------

    def seed_catalog(self, entries: list[dict]) -> None:
        """Upsert the reviewed catalog (static seed data, §1.1/§8.6)."""
        now = utc_now_iso()
        with self._connect() as conn:
            for e in entries:
                conn.execute(
                    "INSERT INTO command_catalog"
                    " (name, description, category, risk_level,"
                    "  aliases_json, source, enabled, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, 1, ?)"
                    " ON CONFLICT(name) DO UPDATE SET"
                    " description = excluded.description,"
                    " category = excluded.category,"
                    " risk_level = excluded.risk_level,"
                    " aliases_json = excluded.aliases_json,"
                    " source = excluded.source, updated_at = excluded.updated_at",
                    (
                        e["name"],
                        e.get("description", ""),
                        e.get("layer", ""),
                        e.get("policy_class", "read_only"),
                        json.dumps(e.get("aliases", [])),
                        e.get("source", "catalog_review.json"),
                        now,
                    ),
                )

    def get_catalog(self) -> list[dict]:
        """All seeded entries, sorted by layer then name (§3.1)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT name, description, category, risk_level, aliases_json"
                " FROM command_catalog ORDER BY category, name"
            ).fetchall()
        return [
            {
                "name": r["name"],
                "layer": r["category"],
                "description": r["description"],
                "policy_class": r["risk_level"],
                "aliases": json.loads(r["aliases_json"]),
            }
            for r in rows
        ]

    def catalog_counts(self) -> dict:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT category, COUNT(*) AS n FROM command_catalog"
                " GROUP BY category"
            ).fetchall()
        counts = {"python": 0, "js": 0}
        for r in rows:
            if r["category"] in counts:
                counts[r["category"]] = int(r["n"])
        return counts

    # ---- cloud fallback ledger (v2.4, Groq) ----------------------------

    @staticmethod
    def _today_utc() -> str:
        return datetime.now(timezone.utc).date().isoformat()

    def cloud_today(self, provider: str, model: str) -> dict:
        """Today's (UTC) ledger row for one provider+model — zeros
        when nothing has been spent yet."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT requests, tokens_in, tokens_out, rate_limited"
                " FROM cloud_usage WHERE date = ? AND provider = ?"
                " AND model = ?",
                (self._today_utc(), provider, model),
            ).fetchone()
        if row is None:
            return {
                "date": self._today_utc(),
                "provider": provider,
                "model": model,
                "requests": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "rate_limited": 0,
            }
        return {
            "date": self._today_utc(),
            "provider": provider,
            "model": model,
            "requests": int(row["requests"]),
            "tokens_in": int(row["tokens_in"]),
            "tokens_out": int(row["tokens_out"]),
            "rate_limited": int(row["rate_limited"]),
        }

    def cloud_today_all(self, provider: str) -> list[dict]:
        """Today's rows for every model of one provider."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT model, requests, tokens_in, tokens_out,"
                " rate_limited FROM cloud_usage"
                " WHERE date = ? AND provider = ?",
                (self._today_utc(), provider),
            ).fetchall()
        return [
            {
                "model": r["model"],
                "requests": int(r["requests"]),
                "tokens_in": int(r["tokens_in"]),
                "tokens_out": int(r["tokens_out"]),
                "rate_limited": int(r["rate_limited"]),
            }
            for r in rows
        ]

    def cloud_record(self, provider: str, model: str, tokens_in: int, tokens_out: int) -> None:
        """Add one completed cloud call to today's ledger."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO cloud_usage"
                " (date, provider, model, requests, tokens_in,"
                "  tokens_out, rate_limited)"
                " VALUES (?, ?, ?, 1, ?, ?, 0)"
                " ON CONFLICT(date, provider, model) DO UPDATE SET"
                " requests = requests + 1,"
                " tokens_in = tokens_in + excluded.tokens_in,"
                " tokens_out = tokens_out + excluded.tokens_out",
                (
                    self._today_utc(),
                    provider,
                    model,
                    max(0, int(tokens_in or 0)),
                    max(0, int(tokens_out or 0)),
                ),
            )

    def cloud_record_429(self, provider: str, model: str) -> None:
        """Record a 429 (rate-limited) answer. It spends no tokens,
        but it counts — three 429s in a day and the client stops
        asking the provider until tomorrow."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO cloud_usage"
                " (date, provider, model, requests, tokens_in,"
                "  tokens_out, rate_limited)"
                " VALUES (?, ?, ?, 0, 0, 0, 1)"
                " ON CONFLICT(date, provider, model) DO UPDATE SET"
                " rate_limited = rate_limited + 1",
                (self._today_utc(), provider, model),
            )
