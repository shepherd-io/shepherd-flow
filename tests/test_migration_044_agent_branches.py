"""迁移 044 · 子智能体分支与可恢复运行（schema + 交付 / 验收泛化）。

Design: docs/design/agent-branches.md（§2–§4）
Contract: docs/contracts/api-v1.yaml（``AgentBranch*`` / ``AgentRun`` …）

三条验收面：

1. **旧库上幂等执行**：手写 044 之前的 ``delivery_manifests`` / ``acceptance_tasks``
   （含 023 之前的数据：acceptance 的 CHECK 还没有 ``'superseded'``）与
   ``flow_tasks``，跑迁移；重复执行全部语句不报错、不丢行。
2. **旧 task 交付语义不变**：``task_id + manifest_digest``（排除 superseded）唯一；
   重建后 ``source_kind`` 默认 ``task_delivery``、``agent_run_id`` 为空。
3. **运行时自愈**：``flow_db.ensure_schema()`` 在旧形态库上把两表重建到位，
   并补齐 7 张新表与新索引（生产 ``flow.db`` 不走 MigrationRunner）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shepherd.flow import db as flow_db
from shepherd.migration_runner import Migration, MigrationRunner, _split_statements

MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "shepherd"
    / "migrations"
    / "044_agent_branches.sql"
)

#: 044 之前的最小旧形态：flow_tasks（最小列） + 两张旧表 + 触发器。
LEGACY_FLOW_TASKS_DDL = """
CREATE TABLE flow_tasks (
  id TEXT PRIMARY KEY,
  issue_id TEXT NOT NULL DEFAULT '',
  phase_id TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  sequence INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'open'
);
"""

LEGACY_MANIFEST_DDL = """
CREATE TABLE delivery_manifests (
  delivery_id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  claim_id TEXT NOT NULL,
  fence INTEGER NOT NULL,
  artifacts_json TEXT NOT NULL,
  env_json TEXT NOT NULL DEFAULT '{}',
  commands_json TEXT NOT NULL DEFAULT '[]',
  manifest_digest TEXT NOT NULL,
  evidence_level TEXT NOT NULL DEFAULT 'verified'
    CHECK (evidence_level IN ('verified','declared')),
  submitted_by_uid TEXT NOT NULL,
  submitted_at_ms INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'submitted'
    CHECK (state IN ('submitted','accepted','rejected','undecidable','superseded')),
  FOREIGN KEY (task_id) REFERENCES flow_tasks(id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX idx_dm_digest
  ON delivery_manifests(task_id, manifest_digest) WHERE state NOT IN ('superseded');
CREATE INDEX idx_dm_task ON delivery_manifests(task_id, submitted_at_ms);
CREATE TABLE acceptance_tasks (
  acceptance_id TEXT PRIMARY KEY,
  delivery_id TEXT NOT NULL,
  criteria_version TEXT NOT NULL,
  assignee_uid TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'open'
    CHECK (state IN ('open','in_review','done','cancelled')),
  verdict TEXT CHECK (verdict IN ('pass','reject','undecidable')),
  self_review INTEGER NOT NULL DEFAULT 0,
  evidence_json TEXT NOT NULL DEFAULT '{}',
  created_at_ms INTEGER NOT NULL,
  decided_at_ms INTEGER,
  FOREIGN KEY (delivery_id) REFERENCES delivery_manifests(delivery_id) ON DELETE CASCADE
);
CREATE TRIGGER trg_task_no_delete_with_delivery BEFORE DELETE ON flow_tasks
WHEN EXISTS (SELECT 1 FROM delivery_manifests d WHERE d.task_id = OLD.id AND d.state != 'superseded')
BEGIN SELECT RAISE(ABORT, 'task_has_delivery: archive instead of delete'); END;
"""

LEGACY_MIN_DDL = LEGACY_FLOW_TASKS_DDL + LEGACY_MANIFEST_DDL

#: 旧库（含 023 之前的数据）：acceptance 仍带旧 CHECK（无 superseded）。
LEGACY_SRCS = (
    ("d1", "t1", "r1", "c1", 1, "md1", "u1", 11, "submitted"),
    ("d2", "t1", "r2", "c2", 2, "md2", "u2", 12, "superseded"),
)
LEGACY_ACCEPTANCES = (
    ("a1", "d1", "v1", "u-reviewer", "open", 21),
    ("a2", "d2", "v1", "u-reviewer", "cancelled", 22),
)

#: §18.5 清单：7 张新表 + 必需新列 + 关键索引。
EXPECTED_NEW_TABLES = {
    "agent_branches",
    "agent_runs",
    "agent_branch_merges",
    "agent_attempts",
    "agent_checkpoints",
    "agent_effects",
    "agent_events",
}
EXPECTED_RUN_COLUMNS = {
    "branch_id",
    "role",
    "review_of_branch_id",
    "route_id",
    "route_kind",
    "route_snapshot_json",
    "overrides_json",
    "llm_provider",
    "llm_model",
    "context_mode",
    "context_manifest_json",
}
EXPECTED_MANIFEST_COLUMNS = {
    "source_kind",
    "agent_run_id",
    "branch_id",
    "base_commit",
    "snapshot_commit",
    "head_commit",
    "patch_digest",
    "env_fingerprint_json",
    "context_delta_ref",
}
EXPECTED_ACCEPTANCE_COLUMNS = {"assignee_kind", "assignee_ref", "grant_json"}
EXPECTED_INDEXES = {
    "idx_ab_state_project",
    "idx_ar_parent",
    "idx_ar_branch",
    "idx_aa_run_status",
    "idx_aef_run_state",
    "idx_at_assignee_ref",
    "idx_dm_agent_run_digest",
    "idx_ar_spawn_key",
}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }


def _indexes(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    }


def _build_legacy_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(LEGACY_MIN_DDL)
        conn.execute(
            "INSERT INTO flow_tasks (id, issue_id, title) VALUES ('t1', 'i1', 'T')"
        )
        for row in LEGACY_SRCS:
            conn.execute(
                "INSERT INTO delivery_manifests (delivery_id, task_id, run_id, claim_id,"
                " fence, artifacts_json, manifest_digest, submitted_by_uid,"
                " submitted_at_ms, state) VALUES (?,?,?,?,?, '[]', ?,?,?,?)",
                row,
            )
        for row in LEGACY_ACCEPTANCES:
            conn.execute(
                "INSERT INTO acceptance_tasks (acceptance_id, delivery_id,"
                " criteria_version, assignee_uid, state, created_at_ms)"
                " VALUES (?,?,?,?,?,?)",
                row,
            )
        conn.commit()
    finally:
        conn.close()


def _apply_044(path: Path) -> None:
    runner = MigrationRunner(str(path))
    runner.ensure_schema_version_table()
    runner.apply(
        Migration(
            version=44,
            name="agent_branches",
            path=str(MIGRATION_PATH),
            description="044",
        )
    )


# ── 1. 旧库上应用 044 ────────────────────────────────────────────────────


def test_migration_044_applies_on_legacy_db_and_preserves_task_delivery(tmp_path):
    path = tmp_path / "legacy.db"
    _build_legacy_db(path)
    _apply_044(path)

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        tables = _tables(conn)
        assert EXPECTED_NEW_TABLES <= tables
        assert EXPECTED_RUN_COLUMNS <= _columns(conn, "agent_runs")
        assert EXPECTED_MANIFEST_COLUMNS <= _columns(conn, "delivery_manifests")
        assert EXPECTED_ACCEPTANCE_COLUMNS <= _columns(conn, "acceptance_tasks")
        assert EXPECTED_INDEXES <= _indexes(conn)

        # 旧 task 交付行原样保留 + source_kind 回填 task_delivery
        rows = {
            str(r["delivery_id"]): r
            for r in conn.execute("SELECT * FROM delivery_manifests")
        }
        assert set(rows) == {"d1", "d2"}
        assert rows["d1"]["task_id"] == "t1"
        assert rows["d1"]["manifest_digest"] == "md1"
        assert rows["d1"]["state"] == "submitted"
        assert rows["d1"]["source_kind"] == "task_delivery"
        assert rows["d1"]["agent_run_id"] is None
        assert rows["d1"]["fence"] == 1
        assert rows["d2"]["state"] == "superseded"

        # 旧验收行保留：assignee_uid 不变；assignee_kind 空串（未分类，不猜）
        accepted = {
            str(r["acceptance_id"]): r
            for r in conn.execute("SELECT * FROM acceptance_tasks")
        }
        assert accepted["a1"]["assignee_uid"] == "u-reviewer"
        assert accepted["a1"]["assignee_kind"] == ""
        assert accepted["a1"]["state"] == "open"
        assert accepted["a2"]["state"] == "cancelled"

        # 029 的 superseded 顺带补齐（旧 CHECK 曾拒绝）
        conn.execute(
            "UPDATE acceptance_tasks SET state = 'superseded' WHERE acceptance_id = 'a1'"
        )

        # 旧 task 交付唯一性语义逐字不变
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO delivery_manifests (delivery_id, source_kind, task_id,"
                " artifacts_json, manifest_digest, submitted_by_uid, submitted_at_ms, state)"
                " VALUES ('d3', 'task_delivery', 't1', '[]', 'md1', 'u1', 99, 'submitted')"
            )

        # agent run handoff：task_id 可空；按 agent_run_id + manifest_digest 唯一
        conn.execute(
            "INSERT INTO delivery_manifests (delivery_id, source_kind, task_id,"
            " artifacts_json, manifest_digest, submitted_by_uid, submitted_at_ms, state,"
            " agent_run_id) VALUES ('h1', 'agent_run', NULL, '[]', 'md1', 'u1', 100,"
            " 'submitted', 'ar_1')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO delivery_manifests (delivery_id, source_kind, task_id,"
                " artifacts_json, manifest_digest, submitted_by_uid, submitted_at_ms, state,"
                " agent_run_id) VALUES ('h2', 'agent_run', NULL, '[]', 'md1', 'u1', 101,"
                " 'submitted', 'ar_1')"
            )
        # 不同 run 同 digest 允许；同 run 已 superseded 允许
        conn.execute(
            "INSERT INTO delivery_manifests (delivery_id, source_kind, task_id,"
            " artifacts_json, manifest_digest, submitted_by_uid, submitted_at_ms, state,"
            " agent_run_id) VALUES ('h3', 'agent_run', NULL, '[]', 'md1', 'u1', 102,"
            " 'submitted', 'ar_2')"
        )
        conn.execute(
            "INSERT INTO delivery_manifests (delivery_id, source_kind, task_id,"
            " artifacts_json, manifest_digest, submitted_by_uid, submitted_at_ms, state,"
            " agent_run_id) VALUES ('h4', 'agent_run', NULL, '[]', 'md1', 'u1', 103,"
            " 'superseded', 'ar_1')"
        )
        conn.commit()

        # 触发器被卸下后装回：有交付的 task 仍禁止物理删除
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM flow_tasks WHERE id = 't1'")
        conn.rollback()
    finally:
        conn.close()


def test_migration_044_is_idempotent_when_replayed(tmp_path):
    path = tmp_path / "replay.db"
    _build_legacy_db(path)
    _apply_044(path)

    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    conn = sqlite3.connect(str(path))
    try:
        for _ in range(2):  # 再跑两遍：重复执行不报错、不丢行
            for statement in _split_statements(sql):
                conn.execute(statement)
        conn.commit()
        assert (
            conn.execute("SELECT COUNT(*) FROM delivery_manifests").fetchone()[0] == 2
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM acceptance_tasks").fetchone()[0] == 2
        )
    finally:
        conn.close()


def test_migration_044_skips_whole_file_when_required_tables_absent(tmp_path):
    """声明式依赖：库上缺 flow_tasks（不是 flow.db）⇒ 整文件跳过、不漏一条 DDL。"""
    path = tmp_path / "memory.db"
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE something_else (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    _apply_044(path)
    conn = sqlite3.connect(str(path))
    try:
        assert not (EXPECTED_NEW_TABLES & _tables(conn))
    finally:
        conn.close()


# ── 2. 运行时自愈（ensure_schema） ───────────────────────────────────────


def _downgrade_to_pre_044(path: Path) -> None:
    """把当前新库「降级」回 044 之前的形态（含旧数据）。"""
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            DROP TRIGGER IF EXISTS trg_task_no_delete_with_delivery;
            DROP TABLE IF EXISTS agent_events;
            DROP TABLE IF EXISTS agent_effects;
            DROP TABLE IF EXISTS agent_checkpoints;
            DROP TABLE IF EXISTS agent_attempts;
            DROP TABLE IF EXISTS agent_branch_merges;
            DROP TABLE IF EXISTS agent_runs;
            DROP TABLE IF EXISTS agent_branches;
            DROP TABLE IF EXISTS delivery_manifests;
            DROP TABLE IF EXISTS acceptance_tasks;
            """
        )
        conn.executescript(LEGACY_MANIFEST_DDL)
        conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title)"
            " VALUES ('t1', 'ph1', 'i1', 'T')"
        )
        for row in LEGACY_SRCS:
            conn.execute(
                "INSERT INTO delivery_manifests (delivery_id, task_id, run_id, claim_id,"
                " fence, artifacts_json, manifest_digest, submitted_by_uid,"
                " submitted_at_ms, state) VALUES (?,?,?,?,?, '[]', ?,?,?,?)",
                row,
            )
        for row in LEGACY_ACCEPTANCES:
            conn.execute(
                "INSERT INTO acceptance_tasks (acceptance_id, delivery_id,"
                " criteria_version, assignee_uid, state, created_at_ms)"
                " VALUES (?,?,?,?,?,?)",
                row,
            )
        conn.commit()
    finally:
        conn.close()


def test_runtime_ensure_schema_self_heals_pre_044_shape(tmp_path):
    path = tmp_path / "flow.db"
    flow_db.ensure_schema(str(path))
    _downgrade_to_pre_044(path)

    conn = sqlite3.connect(str(path))
    assert "source_kind" not in _columns(conn, "delivery_manifests")
    conn.close()

    flow_db.ensure_schema(str(path))

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        assert EXPECTED_NEW_TABLES <= _tables(conn)
        assert EXPECTED_RUN_COLUMNS <= _columns(conn, "agent_runs")
        assert EXPECTED_MANIFEST_COLUMNS <= _columns(conn, "delivery_manifests")
        assert EXPECTED_ACCEPTANCE_COLUMNS <= _columns(conn, "acceptance_tasks")
        assert EXPECTED_INDEXES <= _indexes(conn)
        # 行保留 + 默认值回填
        dm = conn.execute("SELECT * FROM delivery_manifests ORDER BY delivery_id").fetchall()
        assert [r["delivery_id"] for r in dm] == ["d1", "d2"]
        assert dm[0]["source_kind"] == "task_delivery"
        assert dm[0]["task_id"] == "t1"
        assert dm[0]["manifest_digest"] == "md1"
        at = conn.execute("SELECT * FROM acceptance_tasks ORDER BY acceptance_id").fetchall()
        assert [r["acceptance_id"] for r in at] == ["a1", "a2"]
        assert at[0]["assignee_uid"] == "u-reviewer"
        assert at[0]["assignee_kind"] == ""
        # 触发器装回 + 触发器仍生效
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger'"
                " AND name = 'trg_task_no_delete_with_delivery'"
            ).fetchone()[0]
            == 1
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM flow_tasks WHERE id = 't1'")
        conn.rollback()
        # 幂等：再跑一遍不报错、不丢行
        flow_db.ensure_schema(str(path))
        assert (
            conn.execute("SELECT COUNT(*) FROM delivery_manifests").fetchone()[0] == 2
        )
    finally:
        conn.close()
