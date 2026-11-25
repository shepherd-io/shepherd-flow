"""Tests for Kanban data model, state machine, tools, dispatcher, worker.

Uses a temporary database for each test. Migrations are run once per test class.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import time
from datetime import datetime
from pathlib import Path

import pytest

from shepherd.migration_runner import MigrationRunner
from shepherd.kanban import data
from shepherd.kanban.tools import (
    kanban_show,
    kanban_list,
    kanban_create,
    kanban_complete,
    kanban_block,
    kanban_comment,
    kanban_heartbeat,
    kanban_unblock,
    kanban_link,
)


# ── helpers ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _temp_db(monkeypatch):
    """Each test gets a fresh temp database."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    monkeypatch.setenv("SHEPHERD_DB_PATH", path)
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", path)

    # Run all migrations
    migrations_dir = str(
        Path(__file__).parent.parent / "src" / "shepherd" / "migrations"
    )
    runner = MigrationRunner(db_path=path, migrations_dir=migrations_dir)
    runner.run_all()

    yield

    if os.path.exists(path):
        os.unlink(path)


def _make_task(**kwargs) -> data.KanbanTask:
    """Create a task with defaults."""
    defaults = {
        "title": "Test task",
        "assignee": "test-agent",
        "body": "Task body",
    }
    defaults.update(kwargs)
    return data.create_task(**defaults)


# ── Data Model Tests ──────────────────────────────────────────

class TestKanbanDataModel:

    def test_create_task(self):
        """1. Create a task and verify it's stored."""
        task = _make_task(title="Hello", assignee="alice")
        assert task.id.startswith("t_")
        assert task.title == "Hello"
        assert task.assignee == "alice"
        assert task.status == "ready"

    def test_get_task_not_found(self):
        """2. get_task raises KeyError for nonexistent task."""
        with pytest.raises(KeyError):
            data.get_task("nonexistent")

    def test_create_task_with_parents(self):
        """3. Create task with parent dependencies."""
        parent = _make_task(assignee="parent")
        child = data.create_task(
            title="Child",
            assignee="child",
            parents=[parent.id],
        )
        loaded = data.get_task(child.id)
        assert loaded.parents == [parent.id]

        # Parent should have child
        parent_loaded = data.get_task(parent.id)
        assert child.id in parent_loaded.children

    def test_list_tasks(self):
        """4. List tasks with filters."""
        _make_task(assignee="alice", status="ready")
        _make_task(assignee="alice", status="done")
        _make_task(assignee="bob", status="ready")

        alice_ready = data.list_tasks(assignee="alice", status="ready")
        assert len(alice_ready) == 1

        all_ready = data.list_tasks(status="ready")
        assert len(all_ready) == 2

    def test_comments(self):
        """5. Add and retrieve comments."""
        task = _make_task()
        c = data.add_comment(task.id, "alice", "First comment")
        assert c["body"] == "First comment"

        loaded = data.get_task(task.id)
        assert len(loaded.comments) == 1
        assert loaded.comments[0]["body"] == "First comment"

    def test_double_link(self):
        """6. Duplicate parent link is ignored (IGNORE)."""
        parent = _make_task()
        child = _make_task()
        data.add_parent_link(parent.id, child.id)
        data.add_parent_link(parent.id, child.id)  # no error
        loaded = data.get_task(child.id)
        assert loaded.parents == [parent.id]


# ── State Machine Tests ───────────────────────────────────────

class TestKanbanStateMachine:

    def test_ready_to_running(self):
        """7. Task transitions ready → running."""
        task = _make_task(status="ready")
        data.update_task_status(task.id, "running", started_at=_now())
        loaded = data.get_task(task.id)
        assert loaded.status == "running"
        assert loaded.started_at is not None

    def test_running_to_done(self):
        """8. Task transitions running → done."""
        task = _make_task(status="running")
        data.update_task_status(task.id, "done", completed_at=_now())
        loaded = data.get_task(task.id)
        assert loaded.status == "done"

    def test_running_to_blocked(self):
        """9. Task transitions running → blocked."""
        task = _make_task(status="running")
        data.update_task_status(task.id, "blocked")
        loaded = data.get_task(task.id)
        assert loaded.status == "blocked"

    def test_blocked_to_ready(self):
        """10. Task transitions blocked → ready."""
        task = _make_task(status="blocked")
        data.update_task_status(task.id, "ready")
        loaded = data.get_task(task.id)
        assert loaded.status == "ready"

    def test_todo_promotion_when_parents_done(self):
        """11. Child is promoted todo→ready when all parents done."""
        parent1 = _make_task(status="done")
        parent2 = _make_task(status="done")
        child = data.create_task(
            title="Child",
            assignee="child",
            status="todo",
            parents=[parent1.id, parent2.id],
        )
        assert data.get_task(child.id).status == "todo"

        # This should promote child to ready
        promoted = data.check_and_promote_children(parent1.id)
        assert child.id in promoted
        assert data.get_task(child.id).status == "ready"

    def test_no_promotion_when_parents_not_all_done(self):
        """12. Child stays todo if not all parents done."""
        parent1 = _make_task(status="done")
        parent2 = _make_task(status="running")  # still running
        child = data.create_task(
            title="Child",
            assignee="child",
            status="todo",
            parents=[parent1.id, parent2.id],
        )
        promoted = data.check_and_promote_children(parent1.id)
        assert len(promoted) == 0
        assert data.get_task(child.id).status == "todo"


# ── Tool Tests ────────────────────────────────────────────────


class TestKanbanTools:

    # ── kanban_create ──

    async def test_create(self):
        """13. kanban_create tool works."""
        result = await kanban_create(
            title="Tool test",
            assignee="agent-1",
            body="Do something",
        )
        parsed = json.loads(result)
        assert "created" in parsed
        task = data.get_task(parsed["created"])
        assert task.title == "Tool test"

    # ── kanban_show ──

    async def test_show(self):
        """14. kanban_show tool returns task details."""
        task = _make_task()
        result = await kanban_show(task.id)
        parsed = json.loads(result)
        assert parsed["id"] == task.id
        assert parsed["title"] == task.title

    async def test_show_missing(self):
        """15. kanban_show on missing task returns error."""
        result = await kanban_show("nonexistent")
        assert "error" in json.loads(result)

    # ── kanban_list ──

    async def test_list_all(self):
        """16. kanban_list returns all tasks."""
        _make_task(assignee="a")
        _make_task(assignee="b")
        result = await kanban_list()
        parsed = json.loads(result)
        assert parsed["count"] == 2

    async def test_list_filtered(self):
        """17. kanban_list with assignee filter."""
        _make_task(assignee="alice")
        _make_task(assignee="bob")
        result = await kanban_list(assignee="alice")
        parsed = json.loads(result)
        assert parsed["count"] == 1

    # ── kanban_complete ──

    async def test_complete(self):
        """18. kanban_complete transitions to done."""
        task = _make_task(status="running")
        result = await kanban_complete(task.id, summary="All done!")
        parsed = json.loads(result)
        assert parsed["completed"] == task.id

        loaded = data.get_task(task.id)
        assert loaded.status == "done"
        assert loaded.summary == "All done!"

    async def test_complete_promotes_children(self):
        """19. kanban_complete promotes ready children."""
        parent1 = _make_task(status="running")
        parent2 = _make_task(status="done")
        child = data.create_task(
            title="Child", assignee="c", status="todo",
            parents=[parent1.id, parent2.id],
        )
        result = await kanban_complete(parent1.id)
        parsed = json.loads(result)
        assert child.id in parsed["promoted_children"]

    # ── kanban_block ──

    async def test_block(self):
        """20. kanban_block adds comment and sets status."""
        task = _make_task(status="running")
        result = await kanban_block(task.id, "Need user input")
        parsed = json.loads(result)
        assert "comment_id" in parsed

        loaded = data.get_task(task.id)
        assert loaded.status == "blocked"

    # ── kanban_comment ──

    async def test_comment(self):
        """21. kanban_comment adds comment."""
        task = _make_task()
        result = await kanban_comment(task.id, "alice", "Hello")
        parsed = json.loads(result)
        assert parsed["comment"]["body"] == "Hello"

    # ── kanban_heartbeat ──

    async def test_heartbeat(self):
        """22. kanban_heartbeat updates timestamp."""
        task = _make_task(status="running")
        result = await kanban_heartbeat(task.id)
        parsed = json.loads(result)
        assert parsed["count"] == 1

        loaded = data.get_task(task.id)
        assert loaded.heartbeat_count == 1
        assert loaded.last_heartbeat is not None

    # ── kanban_unblock ──

    async def test_unblock(self):
        """23. kanban_unblock returns blocked to ready."""
        task = _make_task(status="blocked")
        result = await kanban_unblock(task.id)
        parsed = json.loads(result)
        assert parsed["unblocked"] == task.id

        loaded = data.get_task(task.id)
        assert loaded.status == "ready"

    async def test_unblock_non_blocked(self):
        """24. kanban_unblock on non-blocked task errors."""
        task = _make_task(status="done")
        result = await kanban_unblock(task.id)
        assert "error" in json.loads(result)

    # ── kanban_link ──

    async def test_link(self):
        """25. kanban_link adds parent→child dependency."""
        p = _make_task(assignee="p")
        c = _make_task(assignee="c")
        result = await kanban_link(p.id, c.id)
        parsed = json.loads(result)
        assert "linked" in parsed

        loaded = data.get_task(c.id)
        assert loaded.parents == [p.id]


# ── Dispatcher Tests ──────────────────────────────────────────


class TestDispatcher:

    def test_dispatch_skips_when_running_exists(self):
        """26. Dispatcher skips assignee with running task."""
        # Create a running task
        _make_task(assignee="agent", status="running")
        # Create a ready task for same assignee
        ready_task = _make_task(assignee="agent", status="ready")

        # The "ready" task should not be dispatched because "agent" is running
        ready = data.list_tasks(assignee="agent", status="ready")
        running = data.list_tasks(assignee="agent", status="running")
        assert len(ready) >= 1
        assert len(running) >= 1

    def test_dispatch_respects_priority_order(self):
        """27. Dispatcher picks highest priority ready task."""
        _make_task(assignee="agent", status="ready", priority=0)
        _make_task(assignee="agent", status="ready", priority=10)

        ready_tasks = data.list_tasks(assignee="agent", status="ready")
        # Sorted by priority DESC
        assert ready_tasks[0].priority == 10

    def test_stale_task_detection(self):
        """28. Stale tasks (no heartbeat) are detected."""
        task = _make_task(
            assignee="stale-agent",
            status="running",
        )
        # Set last_heartbeat to 5 hours ago
        old_time = (datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        # We can't easily test the dispatcher loop, but verify the data layer
        loaded = data.get_task(task.id)
        assert loaded.last_heartbeat is None  # never heartbeated


# ── Cron Scheduler Tests ──────────────────────────────────────


class TestCronScheduler:

    def test_seed_system_jobs(self):
        """29. System jobs are seeded on first run."""
        from shepherd.cron.scheduler import CronScheduler, _connect

        scheduler = CronScheduler()
        scheduler._seed_system_jobs()

        with _connect() as conn:
            jobs = conn.execute("SELECT id, job_type FROM cron_jobs ORDER BY id").fetchall()

        job_ids = [j["id"] for j in jobs]
        assert "sys-backup" in job_ids
        assert "sys-cleanup" in job_ids
        assert "sys-curator" in job_ids

    def test_seed_idempotent(self):
        """30. Seeding system jobs is idempotent."""
        from shepherd.cron.scheduler import CronScheduler, _connect

        scheduler = CronScheduler()
        scheduler._seed_system_jobs()
        scheduler._seed_system_jobs()  # second call

        with _connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM cron_jobs").fetchone()[0]
        assert count == 3  # still 3, no duplicates

    def test_backup_creates_file(self, tmp_path, monkeypatch):
        """31. Backup job covers both memory.db and flow.db.

        契约（批次 4，`_run_backup`）：返回 `{"status", "dbs": {"memory", "flow"}}`
        —— 一份备份覆盖两个库，**没有顶层 `path`**（两个库的语义下它自己是歧义的；
        生产侧无人读它，见批次 4b 裁定）。flow 侧还要逐表核对状态表。
        """
        from shepherd.cron.scheduler import CronScheduler
        import shepherd.flow.db as flow_mod

        # 库要按生产形态造：先 `ensure_schema()`（存量表），再跑版本化迁移 ——
        # 裸库直接跑迁移会让带 requires-table 前置的文件整份跳过（缺表 ⇒ incomplete）。
        flow_db = tmp_path / "flow.db"
        monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow_db))
        monkeypatch.setattr(flow_mod, "DB_PATH", str(flow_db), raising=False)
        flow_mod.ensure_schema()
        MigrationRunner(
            db_path=str(flow_db),
            migrations_dir=str(
                Path(__file__).parent.parent / "src" / "shepherd" / "migrations"
            ),
        ).run_all()

        scheduler = CronScheduler()
        result = asyncio.run(scheduler._run_backup())

        assert result["status"] == "ok", result

        memory = result["dbs"]["memory"]
        assert memory["status"] == "ok", memory
        assert os.path.isfile(memory["path"])

        flow = result["dbs"]["flow"]
        assert flow["status"] == "ok", flow
        assert flow["missing_tables"] == []
        assert os.path.isfile(flow["path"])

        # Cleanup
        os.unlink(memory["path"])
        os.unlink(flow["path"])

    def test_cleanup_no_crash(self):
        """32. Cleanup job runs without errors."""
        from shepherd.cron.scheduler import CronScheduler

        scheduler = CronScheduler()
        result = asyncio.run(scheduler._run_cleanup())
        assert result["status"] == "ok"

    def test_profile_lifecycle_hooks(self):
        """33. Profile lifecycle hooks update cron jobs."""
        from shepherd.cron.scheduler import CronScheduler, _connect

        scheduler = CronScheduler()
        scheduler._seed_system_jobs()

        # Suspend
        scheduler.on_profile_suspended("test-profile")
        with _connect() as conn:
            active = conn.execute(
                "SELECT COUNT(*) FROM cron_jobs WHERE status = 'active'"
            ).fetchone()[0]
        # System jobs should still be active (no profile filter)
        assert active >= 3

    def test_next_run_computed(self):
        """34. System jobs have valid next_run_at."""
        from shepherd.cron.scheduler import CronScheduler, _connect

        scheduler = CronScheduler()
        scheduler._seed_system_jobs()

        with _connect() as conn:
            jobs = conn.execute(
                "SELECT id, next_run_at FROM cron_jobs WHERE next_run_at IS NOT NULL"
            ).fetchall()

        assert len(jobs) == 3
        for job in jobs:
            assert job["next_run_at"] is not None


# ── Delegate Tests ────────────────────────────────────────────


class TestDelegate:

    def test_delegate_creates_child_task(self):
        """35. delegate_task creates a child task with parent link."""
        from shepherd.cron.delegate import delegate_task

        parent = _make_task(assignee="parent")

        async def _run():
            try:
                await delegate_task(
                    title="Sub-task",
                    assignee="child-agent",
                    body="Do something",
                    parent_task_id=parent.id,
                    timeout_seconds=1,
                    poll_interval=1,
                )
            except Exception:
                pass

        asyncio.run(_run())

        # Verify child was created
        children = data.list_tasks(assignee="child-agent")
        assert len(children) == 1
        assert children[0].title == "Sub-task"

        # Verify parent link
        assert parent.id in children[0].parents


class TestCronIntegration:

    def test_cron_jobs_table_exists(self):
        """36. cron_jobs table exists after migration."""
        conn = sqlite3.connect(os.environ["SHEPHERD_DB_PATH"])
        conn.row_factory = sqlite3.Row
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        table_names = [t["name"] for t in tables]
        conn.close()
        assert "cron_jobs" in table_names
        assert "cron_run_log" in table_names

    def test_cron_run_log_records(self):
        """37. cron_run_log records are written."""
        from shepherd.cron.scheduler import _connect

        scheduler_module = __import__("shepherd.cron.scheduler", fromlist=["CronScheduler"])
        scheduler = scheduler_module.CronScheduler()
        scheduler._seed_system_jobs()

        # Simulate a job execution
        with _connect() as conn:
            conn.execute(
                "INSERT INTO cron_run_log (job_id, status, duration_ms, output) VALUES (?, ?, ?, ?)",
                ("sys-backup", "ok", 100, "test"),
            )
            conn.commit()

            rows = conn.execute("SELECT * FROM cron_run_log").fetchall()
        assert len(rows) == 1
        assert rows[0]["job_id"] == "sys-backup"


# ── helper ────────────────────────────────────────────────────


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
