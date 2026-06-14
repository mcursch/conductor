"""SQLite-backed run state.

A fresh connection is opened per call so the pipeline (asyncio loop) and the
dashboard (uvicorn thread) can both touch the DB safely.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    created_at REAL,
    repo_path TEXT,
    phase TEXT,
    meta TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS epics (
    id TEXT PRIMARY KEY,
    run_id TEXT,
    position INTEGER,
    title TEXT,
    summary TEXT,
    rationale TEXT,
    decision TEXT DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    run_id TEXT,
    epic_id TEXT,
    title TEXT,
    description TEXT,
    acceptance_criteria TEXT DEFAULT '[]',
    status TEXT DEFAULT 'planned',
    linear_issue_id TEXT,
    linear_identifier TEXT,
    linear_url TEXT,
    branch TEXT,
    pr_url TEXT,
    pr_number INTEGER,
    review_verdict TEXT,
    review_cycles INTEGER DEFAULT 0,
    cost_usd REAL DEFAULT 0,
    via_pr INTEGER DEFAULT 0,
    error TEXT
);
"""

# Epic decisions: pending | approved | approved_pr | rejected
#   approved     -> implement directly (direct-to-main by default)
#   approved_pr  -> implement on a branch and open a PR for review

# Task statuses, in rough lifecycle order:
#   planned -> posted -> in_progress -> pr_open -> reviewing
#   -> review_passed | changes_unresolved | failed


class StateStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        with self._conn() as conn:
            # WAL lets multiple Conductor instances read/write the same repo's
            # state.db concurrently without writers blocking readers.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            # Migrate older state.db files that predate the via_pr column.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
            if "via_pr" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN via_pr INTEGER DEFAULT 0")

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    # -- runs ---------------------------------------------------------------

    def create_run(self, repo_path: str) -> str:
        run_id = uuid.uuid4().hex[:12]
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO runs (id, created_at, repo_path, phase) VALUES (?, ?, ?, 'planning')",
                (run_id, time.time(), repo_path),
            )
        return run_id

    def latest_run_id(self) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT id FROM runs ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        return row["id"] if row else None

    def get_run(self, run_id: str) -> dict:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        d = dict(row)
        d["meta"] = json.loads(d["meta"])
        return d

    def set_phase(self, run_id: str, phase: str) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE runs SET phase = ? WHERE id = ?", (phase, run_id))

    def update_meta(self, run_id: str, **kwargs) -> None:
        run = self.get_run(run_id)
        run["meta"].update(kwargs)
        with self._conn() as conn:
            conn.execute(
                "UPDATE runs SET meta = ? WHERE id = ?", (json.dumps(run["meta"]), run_id)
            )

    # -- epics --------------------------------------------------------------

    def add_epics(self, run_id: str, epics: list[dict]) -> None:
        with self._conn() as conn:
            for i, epic in enumerate(epics):
                conn.execute(
                    "INSERT INTO epics (id, run_id, position, title, summary, rationale)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        uuid.uuid4().hex[:12],
                        run_id,
                        i,
                        epic.get("title", "Untitled"),
                        epic.get("summary", ""),
                        epic.get("rationale", ""),
                    ),
                )

    def list_epics(self, run_id: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM epics WHERE run_id = ? ORDER BY position", (run_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def set_epic_decision(self, epic_id: str, decision: str) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE epics SET decision = ? WHERE id = ?", (decision, epic_id))

    # -- tasks --------------------------------------------------------------

    def add_task(self, run_id: str, epic_id: str, task: dict, via_pr: bool = False) -> str:
        task_id = uuid.uuid4().hex[:12]
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO tasks (id, run_id, epic_id, title, description,"
                " acceptance_criteria, via_pr) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    run_id,
                    epic_id,
                    task.get("title", "Untitled"),
                    task.get("description", ""),
                    json.dumps(task.get("acceptance_criteria", [])),
                    1 if via_pr else 0,
                ),
            )
        return task_id

    def list_tasks(self, run_id: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? ORDER BY rowid", (run_id,)
            ).fetchall()
        tasks = []
        for r in rows:
            d = dict(r)
            d["acceptance_criteria"] = json.loads(d["acceptance_criteria"])
            tasks.append(d)
        return tasks

    def get_task(self, task_id: str) -> dict:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        d = dict(row)
        d["acceptance_criteria"] = json.loads(d["acceptance_criteria"])
        return d

    def update_task(self, task_id: str, **fields) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._conn() as conn:
            conn.execute(
                f"UPDATE tasks SET {cols} WHERE id = ?", (*fields.values(), task_id)
            )

    def add_task_cost(self, task_id: str, cost: float) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE tasks SET cost_usd = cost_usd + ? WHERE id = ?", (cost, task_id)
            )
