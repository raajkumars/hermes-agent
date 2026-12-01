"""Regression coverage for scheduled-task due timestamps."""

import sqlite3
from pathlib import Path

import hermes_cli.kanban_db as kb
import hermes_cli.kanban_db_connect as kbc


def test_connect_adds_due_time_to_legacy_tasks_table(tmp_path):
    db_path = tmp_path / "legacy-kanban.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE tasks ("
            "id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT, assignee TEXT, "
            "status TEXT NOT NULL, priority INTEGER DEFAULT 0, created_by TEXT, "
            "created_at INTEGER NOT NULL, started_at INTEGER, completed_at INTEGER, "
            "workspace_kind TEXT NOT NULL DEFAULT 'scratch', workspace_path TEXT, "
            "claim_lock TEXT, claim_expires INTEGER)"
        )

    kbc.init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(tasks)")}

    assert "due_time" in columns
    assert "idx_tasks_scheduled_due" in indexes


def test_schedule_task_accepts_and_stores_optional_due_time(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="delayed recheck", assignee="ops")
        assert kb.schedule_task(conn, task_id, due_time="2027-01-02T03:04:05Z")
        task = kb.get_task(conn, task_id)
        assert task is not None
        assert task.status == "scheduled"
        assert task.due_time == 1798859045

        without_expiry = kb.create_task(conn, title="manual release", assignee="ops")
        assert kb.schedule_task(conn, without_expiry)
        legacy_task = kb.get_task(conn, without_expiry)
        assert legacy_task is not None
        assert legacy_task.due_time is None
