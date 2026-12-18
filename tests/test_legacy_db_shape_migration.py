"""旧库形态回归 · Legacy DB shapes must self-heal before use.

背景 · Background
-----------------
``flow.db`` 的 Issue 化改名（``story_id`` → ``issue_id``）落到主库后，四张**跨载体**
的表没跟上：代码写新列名，生产库还是旧列名，而 ``CREATE TABLE IF NOT EXISTS``
**不补列、不改列**，``CREATE INDEX IF NOT EXISTS`` 还会被旧索引静默跳过 ——
于是三条路径在生产上是静默/半静默失败：

1. ``audit.db::project_scope_events`` —— ``story_id``（P0，已在生产静默失败：
   journal 只有一条 ``scope audit write failed``，审计事件停在切换那一刻）
2. ``runtime.db::cron_story_bindings`` —— ``story_id``（``put_story_binding`` 直接
   ``no column named issue_id``；``get_story_binding`` 返回的键也是 ``story_id``，
   调用方读 ``existing["issue_id"]`` 会 KeyError）
3. ``flow.db::flow_progress_log`` —— 缺 ``progress_pct``（幂等分支读
   ``existing["progress_pct"]`` ⇒ ``IndexError: No item with that key``）

为什么不用 ``ensure_schema()`` 新建库来测 · Why not a freshly built DB
---------------------------------------------------------------------
新建库直接就是**新形态**，一条都测不出来（正是它们漏网的原因）。本文件按
「Issue 化改名之前的备份库」与生产 ``audit.db`` / ``runtime.db`` 的**旧列形态**
手写最小 DDL（只建相关表），再让生产代码去碰它 —— 断言的是「旧库能自愈并被
正确读写」，不是「新库能建」。

跑法 · How to run
-----------------
``pytest tests/test_legacy_db_shape_migration.py -q``
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

import shepherd.flow.db as flow_db
from shepherd.cron import storage as cron_storage
from shepherd.flow import project_context

# 生产库改名前的列名（拆开写：避免批量改名脚本误伤本文件）
OLD_ID_COL = "story_" + "id"


# ── 旧形态 DDL（列序与生产/备份库一致）────────────────────────────

_LEGACY_SCOPE_DDL = f"""
CREATE TABLE project_scope_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tool_name    TEXT NOT NULL DEFAULT '',
    {OLD_ID_COL}     TEXT NOT NULL DEFAULT '',
    project_id   TEXT NOT NULL DEFAULT '',
    project_name TEXT NOT NULL DEFAULT '',
    path         TEXT NOT NULL DEFAULT '',
    reason       TEXT NOT NULL DEFAULT '',
    created_at   REAL NOT NULL
);
CREATE INDEX idx_pse_time ON project_scope_events(created_at);
"""

_LEGACY_BINDINGS_DDL = f"""
CREATE TABLE cron_story_bindings (
    job_id       TEXT NOT NULL,
    binding_key  TEXT NOT NULL,
    {OLD_ID_COL}     TEXT NOT NULL,
    mode         TEXT NOT NULL,
    window_key   TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    last_used_at TEXT,
    PRIMARY KEY (job_id, binding_key)
);
CREATE INDEX idx_csb_story ON cron_story_bindings({OLD_ID_COL});
"""

# 生产 flow.db 的形态：列名已随迁移改成 issue_id，但**没有** progress_pct
# （备份库里则还有 completed_items / current_item / artifacts 三列）。
_LEGACY_PROGRESS_DDL = """
CREATE TABLE flow_progress_log (
    report_id             TEXT PRIMARY KEY,
    issue_id              TEXT NOT NULL,
    task_id               TEXT NOT NULL,
    status                TEXT NOT NULL,
    summary               TEXT NOT NULL DEFAULT '',
    completed_items       TEXT,
    current_item          TEXT,
    blockers              TEXT NOT NULL DEFAULT '',
    artifacts             TEXT,
    estimated_remaining_minutes INTEGER DEFAULT 0,
    idempotency_hash      TEXT NOT NULL DEFAULT '',
    created_at            TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX idx_fpl_task ON flow_progress_log(task_id, created_at);
CREATE INDEX idx_fpl_story ON flow_progress_log(issue_id, created_at);
CREATE INDEX idx_fpl_idempotency ON flow_progress_log(idempotency_hash, created_at);
"""


@pytest.fixture
def legacy_scope_db(tmp_path, monkeypatch):
    """旧形态 audit.db（只有 project_scope_events 一张表）。"""
    path = tmp_path / "audit.db"
    conn = sqlite3.connect(path)
    conn.executescript(_LEGACY_SCOPE_DDL)
    conn.executemany(
        "INSERT INTO project_scope_events "
        f"(tool_name, {OLD_ID_COL}, project_id, path, reason, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("read_file", "story-legacy-1", "", "/tmp/a", "beyond_anchor", 1.0),
            ("write_file", "story-legacy-2", "", "/tmp/b", "beyond_anchor", 2.0),
            ("read_file", "story-legacy-3", "", "/tmp/c", "out_of_scope", 3.0),
        ],
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(path))
    return path


@pytest.fixture
def legacy_bindings_db(tmp_path, monkeypatch):
    """旧形态 runtime.db（只有 cron_story_bindings；cron_jobs 等由自愈补建）。"""
    path = tmp_path / "runtime.db"
    conn = sqlite3.connect(path)
    conn.executescript(_LEGACY_BINDINGS_DDL)
    conn.execute(
        "INSERT INTO cron_story_bindings (job_id, binding_key, "
        f"{OLD_ID_COL}, mode) VALUES ('legacy-job', 'k', 'story-legacy', 'singleton')"
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(path))
    return path


@pytest.fixture
def legacy_progress_db(tmp_path, monkeypatch):
    """旧形态 flow.db（只有 flow_progress_log；其余表由 ensure_schema 补建）。"""
    path = tmp_path / "flow.db"
    conn = sqlite3.connect(path)
    conn.executescript(_LEGACY_PROGRESS_DDL)
    conn.execute(
        "INSERT INTO flow_progress_log "
        "(report_id, issue_id, task_id, status, summary) "
        "VALUES ('rpt-legacy', 'issue-legacy', 'task-legacy', 'done', '旧行')"
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(flow_db, "DB_PATH", str(path))
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(path))
    # 极简旧表 fixture（只有 flow_progress_log）：显式跳过基线闸门，专门测自愈补列
    original_ensure_schema = flow_db.ensure_schema
    monkeypatch.setattr(
        flow_db,
        "ensure_schema",
        lambda path=None, *, check_baseline=True: original_ensure_schema(
            path, check_baseline=False
        ),
    )
    return path


def _columns(path, table: str) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
    finally:
        conn.close()


# ── 1. audit.db scope 审计 ────────────────────────────────────

def test_scope_audit_writes_on_legacy_shape(legacy_scope_db):
    """旧库列名 story_id ⇒ 自愈改名，历史行全在，新审计能落、能读。"""
    conn = sqlite3.connect(legacy_scope_db)
    before_rows = conn.execute("SELECT COUNT(*) FROM project_scope_events").fetchone()[0]
    conn.close()
    assert before_rows == 3
    assert OLD_ID_COL in _columns(legacy_scope_db, "project_scope_events")

    res = SimpleNamespace(
        context=SimpleNamespace(project_id="", project_name="", binding=None),
        out_of_scope=["/etc/passwd"],
        beyond_anchor=[],
        anchor_root=None,
    )
    project_context._audit_scope_events(res, tool="legacy-probe")

    assert "issue_id" in _columns(legacy_scope_db, "project_scope_events")
    assert OLD_ID_COL not in _columns(legacy_scope_db, "project_scope_events")

    conn = sqlite3.connect(legacy_scope_db)
    after_rows = conn.execute("SELECT COUNT(*) FROM project_scope_events").fetchone()[0]
    legacy_hits = conn.execute(
        "SELECT COUNT(*) FROM project_scope_events WHERE issue_id LIKE 'story-legacy-%'"
    ).fetchone()[0]
    conn.close()
    assert after_rows == before_rows + 1, (before_rows, after_rows)
    assert legacy_hits == 3, "改名不得丢历史行"

    newest = project_context.list_scope_events(1)[0]
    assert newest["tool_name"] == "legacy-probe"
    assert newest["path"] == "/etc/passwd"
    # 对外字段名保持 story_id（调用方契约不变）
    assert newest["story_id"] == newest["issue_id"]


# ── 2. runtime.db cron 绑定 ──────────────────────────────────

def test_cron_binding_roundtrip_on_legacy_shape(legacy_bindings_db):
    """旧库列名 story_id ⇒ 自愈改名，put/get 往返成功，老行可读。"""
    old_row = cron_storage.get_story_binding("legacy-job", "k")
    assert old_row is not None
    assert old_row["issue_id"] == "story-legacy", old_row  # 键统一成 issue_id

    cron_storage.put_story_binding("legacy-job", "k", "issue-new", mode="singleton")
    again = cron_storage.get_story_binding("legacy-job", "k")
    assert again is not None
    assert again["issue_id"] == "issue-new", again

    cron_storage.touch_story_binding("legacy-job", "k")
    listed = cron_storage.list_story_bindings("legacy-job")
    assert [r["issue_id"] for r in listed] == ["issue-new"]

    cols = _columns(legacy_bindings_db, "cron_story_bindings")
    assert "issue_id" in cols and OLD_ID_COL not in cols, cols

    conn = sqlite3.connect(legacy_bindings_db)
    idx_sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_csb_story'"
    ).fetchone()
    conn.close()
    assert idx_sql is not None, "索引必须还在（不能靠删索引绕过）"
    assert "issue_id" in idx_sql[0], idx_sql


# ── 3. flow.db progress 日志 ─────────────────────────────────

def test_progress_log_twice_on_legacy_shape(legacy_progress_db):
    """旧库缺 progress_pct ⇒ 自愈补列；连续两次同键写入，第二次走幂等合并。"""
    assert "progress_pct" not in _columns(legacy_progress_db, "flow_progress_log")

    first = flow_db.write_progress_log(
        "issue-legacy", "task-legacy", "in_progress", "same summary"
    )
    assert first.checkpoint_status == "ok"

    second = flow_db.write_progress_log(
        "issue-legacy", "task-legacy", "in_progress", "same summary"
    )
    assert second.checkpoint_status == "idempotent_merge"
    assert second.report_id == first.report_id

    assert "progress_pct" in _columns(legacy_progress_db, "flow_progress_log")

    conn = sqlite3.connect(legacy_progress_db)
    rows = conn.execute(
        "SELECT report_id, summary FROM flow_progress_log WHERE issue_id = 'issue-legacy'"
    ).fetchall()
    conn.close()
    # 旧行仍在 + 只新增一次
    assert ("rpt-legacy", "旧行") in rows, rows
    assert len(rows) == 2, rows


# ── 4. 极老库的项目绑定表 ─────────────────────────────────────

def test_legacy_project_bindings_column_renamed(tmp_path):
    """极老库的 ``story_project_bindings`` 先改名成 legacy 表，列也必须跟着改。

    退役旧表时曾把 ``legacy_story_project_bindings`` 从列迁移清单里摘掉，
    结果老库把 ``story_project_bindings`` 改名后仍留 ``story_id``，后续
    ``_ensure_issue_project_truth`` / ``_ensure_state_integrity_schema`` 查
    ``b.issue_id`` 直接 ``no such column`` —— 这正是用迁移前备份复现出来的。
    """
    path = tmp_path / "old_flow.db"
    conn = sqlite3.connect(path)
    conn.executescript(f"""
        CREATE TABLE story_project_bindings (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            {OLD_ID_COL}    TEXT NOT NULL,
            project_id TEXT NOT NULL,
            bound_by   TEXT NOT NULL DEFAULT '',
            reason     TEXT NOT NULL DEFAULT '',
            source     TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            unbound_at TEXT,
            unbound_by TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO story_project_bindings
            ({OLD_ID_COL}, project_id, bound_by, reason)
        VALUES ('story-old-1', 'project-old', 'tester', 'legacy');
    """)
    flow_db._migrate_issue_table_names(conn)
    flow_db._migrate_issue_column_names(conn)
    cols = {
        str(r[1])
        for r in conn.execute(
            "PRAGMA table_info(legacy_story_project_bindings)"
        ).fetchall()
    }
    rows = conn.execute(
        "SELECT issue_id, project_id FROM legacy_story_project_bindings"
    ).fetchall()
    conn.close()

    assert "issue_id" in cols, cols
    assert OLD_ID_COL not in cols, cols
    assert rows == [("story-old-1", "project-old")], rows
