"""SQLite store for the bug-fix factory: bugs picked up from Azure DevOps,
their 5-stage pipeline (planner -> coder -> reviewer -> tester -> draft_pr),
every Copilot CLI run's raw activity events, and artifacts (plan text, PR
URL, test results)."""
from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STAGES = ["planner", "coder", "reviewer", "tester", "draft_pr", "pr_feedback"]
STAGE_STATUSES = {"queued", "running", "done", "failed", "changes_requested", "skipped"}
BUG_STATUSES = {"picked_up", "in_progress", "done", "failed", "blocked"}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class BugfixStore:
    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS bugs (
                    id TEXT PRIMARY KEY,
                    ado_id INTEGER NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '',
                    assigned_to TEXT NOT NULL DEFAULT '',
                    project TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'picked_up',
                    branch TEXT NOT NULL DEFAULT '',
                    worktree_path TEXT NOT NULL DEFAULT '',
                    picked_up_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS stage_runs (
                    id TEXT PRIMARY KEY,
                    bug_id TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    round INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'queued',
                    summary TEXT NOT NULL DEFAULT '',
                    verdict TEXT NOT NULL DEFAULT '',
                    credits REAL NOT NULL DEFAULT 0,
                    files_modified_json TEXT NOT NULL DEFAULT '[]',
                    error TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    FOREIGN KEY(bug_id) REFERENCES bugs(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_stage_runs_bug ON stage_runs(bug_id);
                CREATE INDEX IF NOT EXISTS idx_stage_runs_stage_status ON stage_runs(stage, status);

                CREATE TABLE IF NOT EXISTS activity_events (
                    id TEXT PRIMARY KEY,
                    stage_run_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(stage_run_id) REFERENCES stage_runs(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_activity_stage_run ON activity_events(stage_run_id, seq);

                CREATE TABLE IF NOT EXISTS artifacts (
                    id TEXT PRIMARY KEY,
                    stage_run_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL DEFAULT '',
                    extra_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(stage_run_id) REFERENCES stage_runs(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_artifacts_stage_run ON artifacts(stage_run_id);

                CREATE TABLE IF NOT EXISTS pr_feedback (
                    id TEXT PRIMARY KEY,
                    bug_id TEXT NOT NULL,
                    pr_id INTEGER NOT NULL,
                    thread_id INTEGER NOT NULL,
                    comment_id INTEGER NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    classification TEXT NOT NULL DEFAULT 'unprocessed',
                    response TEXT NOT NULL DEFAULT '',
                    processed_at TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(pr_id, thread_id, comment_id),
                    FOREIGN KEY(bug_id) REFERENCES bugs(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_pr_feedback_bug ON pr_feedback(bug_id);
                """
            )

    # ----- bugs -----

    def upsert_bug(self, *, ado_id: int, title: str, description: str, tags: str,
                   assigned_to: str, project: str) -> str:
        now = _utc_now()
        with self.connect() as conn:
            row = conn.execute("SELECT id FROM bugs WHERE ado_id = ?", (ado_id,)).fetchone()
            if row:
                conn.execute(
                    "UPDATE bugs SET title=?, description=?, tags=?, assigned_to=?, project=?, updated_at=? WHERE id=?",
                    (title, description, tags, assigned_to, project, now, row["id"]),
                )
                return str(row["id"])
            bug_id = str(uuid.uuid4())
            conn.execute(
                """INSERT INTO bugs (id, ado_id, title, description, tags, assigned_to, project, status,
                                     picked_up_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'picked_up', ?, ?)""",
                (bug_id, ado_id, title, description, tags, assigned_to, project, now, now),
            )
            return bug_id

    def set_bug_status(self, bug_id: str, status: str) -> None:
        assert status in BUG_STATUSES
        with self.connect() as conn:
            conn.execute("UPDATE bugs SET status=?, updated_at=? WHERE id=?", (status, _utc_now(), bug_id))

    def set_bug_branch(self, bug_id: str, *, branch: str, worktree_path: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE bugs SET branch=?, worktree_path=?, updated_at=? WHERE id=?",
                (branch, worktree_path, _utc_now(), bug_id),
            )

    def get_bug_by_ado_id(self, ado_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM bugs WHERE ado_id = ?", (ado_id,)).fetchone()
        return dict(row) if row else None

    def list_bugs(self, *, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        sql = "SELECT * FROM bugs"
        args: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            args.append(status)
        sql += " ORDER BY picked_up_at DESC LIMIT ?"
        args.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def get_bug(self, bug_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM bugs WHERE id = ?", (bug_id,)).fetchone()
        return dict(row) if row else None

    # ----- stage runs -----

    def create_stage_run(self, bug_id: str, stage: str, *, round_: int = 1) -> str:
        assert stage in STAGES
        stage_run_id = str(uuid.uuid4())
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO stage_runs (id, bug_id, stage, round, status, started_at) VALUES (?, ?, ?, ?, 'running', ?)",
                (stage_run_id, bug_id, stage, round_, now),
            )
        return stage_run_id

    def finish_stage_run(self, stage_run_id: str, *, status: str, summary: str = "", verdict: str = "",
                         credits: float = 0, files_modified: list[str] | None = None, error: str = "") -> None:
        assert status in STAGE_STATUSES
        with self.connect() as conn:
            conn.execute(
                """UPDATE stage_runs SET status=?, summary=?, verdict=?, credits=?, files_modified_json=?,
                                          error=?, ended_at=? WHERE id=?""",
                (status, summary, verdict, credits, json.dumps(files_modified or []), error, _utc_now(), stage_run_id),
            )

    def next_round(self, bug_id: str, stage: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT MAX(round) AS m FROM stage_runs WHERE bug_id = ? AND stage = ?", (bug_id, stage)
            ).fetchone()
        return int((row["m"] or 0) + 1)

    def latest_stage_run(self, bug_id: str, stage: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM stage_runs WHERE bug_id=? AND stage=? ORDER BY started_at DESC LIMIT 1",
                (bug_id, stage),
            ).fetchone()
        return dict(row) if row else None

    def list_stage_runs(self, bug_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM stage_runs WHERE bug_id=? ORDER BY started_at ASC", (bug_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def recent_stage_runs_for_stage(self, stage: str, limit: int = 25) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT sr.*, b.ado_id AS bug_ado_id, b.title AS bug_title FROM stage_runs sr
                   JOIN bugs b ON b.id = sr.bug_id
                   WHERE sr.stage=? ORDER BY sr.started_at DESC LIMIT ?""",
                (stage, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_stage_run(self, stage_run_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM stage_runs WHERE id=?", (stage_run_id,)).fetchone()
        return dict(row) if row else None

    # ----- activity events -----

    def add_activity_event(self, stage_run_id: str, event: dict[str, Any]) -> None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM activity_events WHERE stage_run_id = ?", (stage_run_id,)
            ).fetchone()
            seq = int(row["n"])
            conn.execute(
                "INSERT INTO activity_events (id, stage_run_id, seq, event_type, data_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), stage_run_id, seq, str(event.get("type", "")), json.dumps(event), _utc_now()),
            )

    def list_activity_events(self, stage_run_id: str, *, since_seq: int = 0, limit: int = 2000) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT seq, event_type, data_json, created_at FROM activity_events "
                "WHERE stage_run_id=? AND seq > ? ORDER BY seq ASC LIMIT ?",
                (stage_run_id, since_seq, limit),
            ).fetchall()
        return [
            {"seq": r["seq"], "event_type": r["event_type"], "data": json.loads(r["data_json"]), "created_at": r["created_at"]}
            for r in rows
        ]

    # ----- artifacts -----

    def add_artifact(self, stage_run_id: str, *, kind: str, text: str, extra: dict[str, Any] | None = None) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO artifacts (id, stage_run_id, kind, text, extra_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), stage_run_id, kind, text, json.dumps(extra or {}), _utc_now()),
            )

    def list_artifacts(self, stage_run_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT kind, text, extra_json, created_at FROM artifacts WHERE stage_run_id=? ORDER BY created_at ASC",
                (stage_run_id,),
            ).fetchall()
        return [
            {"kind": r["kind"], "text": r["text"], "extra": json.loads(r["extra_json"]), "created_at": r["created_at"]}
            for r in rows
        ]

    def add_pr_feedback(self, *, bug_id: str, pr_id: int, thread_id: int,
                        comment_id: int, author: str, content: str) -> bool:
        """Insert a comment once. Returns False when this exact comment was
        already recorded, preventing duplicate processing/replies."""
        with self.connect() as conn:
            try:
                conn.execute(
                    """INSERT INTO pr_feedback
                       (id, bug_id, pr_id, thread_id, comment_id, author, content, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (str(uuid.uuid4()), bug_id, pr_id, thread_id, comment_id, author, content, _utc_now()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def list_unprocessed_feedback(self, bug_id: str, *, pr_id: int) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM pr_feedback
                   WHERE bug_id=? AND pr_id=? AND classification='unprocessed'
                   ORDER BY created_at ASC""",
                (bug_id, pr_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def finish_feedback(self, feedback_id: str, *, classification: str, response: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """UPDATE pr_feedback SET classification=?, response=?, processed_at=?
                   WHERE id=?""",
                (classification, response, _utc_now(), feedback_id),
            )

    def list_feedback(self, bug_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM pr_feedback WHERE bug_id=? ORDER BY created_at ASC",
                (bug_id,),
            ).fetchall()
        return [dict(r) for r in rows]
