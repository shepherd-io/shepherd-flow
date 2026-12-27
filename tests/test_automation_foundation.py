"""0.7.0 · #432 M0 · 迁移 067：事件自动化基础层（automation foundation）。

真源：`docs/design/event-automation.md` §5.1 / §9.1 / §3.4；``docs/design/migration-baseline.md``。

本文件只验**数据模型**（不验 API / runner / 动作执行 —— 那些是 M1 / M2）：

1. 迁移 067 存在且是 latest；``MIN_SUPPORTED_SCHEMA`` 不动（仍 043）。
2. 全新库由 ``ensure_schema()`` 自愈出 4 张表（列序 / 主键 / 唯一约束 / CHECK / 索引）。
3. 迁移文件单独跑出来的 ``sqlite_master`` DDL 与 ``ensure_schema()`` **逐字同构**
   （去注释与空白后精确相等）—— 两处漂移即红。
4. 重复执行幂等；老库（缺这 4 张表）经 ``ensure_schema()`` 补齐、存量行不动；
   ``missing_runtime_schema()`` 报得出来、补得回来。
5. 约束语义：``automation_runs`` 唯一 ``(rule_id, event_id)``、``status`` 只收
   ``succeeded`` / ``failed``；规则随项目删除（FK CASCADE），run 历史保留（无外键）。
6. 不碰 0.6：迁移不 ALTER 任何既有表，且 ``automation`` 不进 ``workflow_roles``。
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path

from shepherd import schema_baseline as sb
from shepherd.flow import db as flow_db

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = REPO_ROOT / "src" / "shepherd" / "migrations"
MIGRATION_067 = MIGRATIONS / "067_automation_foundation.sql"

#: 067 新增的四张表（删除顺序：先子后父，外键 OFF 下无依赖但保持可读）。
AUTOMATION_TABLES = (
    "automation_runner_lease",
    "automation_runner_state",
    "automation_runs",
    "automation_rules",
)

EXPECTED_COLUMNS = {
    "automation_rules": [
        "id",
        "project_id",
        "name",
        "description",
        "enabled",
        "rule_revision",
        "trigger_json",
        "condition_json",
        "actions_json",
        "start_after_event_id",
        "disabled_reason",
        "consecutive_failures",
        "created_by",
        "created_at_ms",
        "updated_by",
        "updated_at_ms",
        "deleted_at_ms",
    ],
    "automation_runs": [
        "id",
        "project_id",
        "rule_id",
        "rule_revision",
        "rule_name",
        "event_id",
        "event_action",
        "trigger_actor_uid",
        "resource_type",
        "resource_id",
        "issue_id",
        "status",
        "actions_json",
        "error_code",
        "error_message",
        "started_at_ms",
        "finished_at_ms",
        "duration_ms",
    ],
    "automation_runner_state": [
        "runner_name",
        "last_event_id",
        "last_tick_at_ms",
        "last_error",
        "updated_at_ms",
    ],
    "automation_runner_lease": [
        "lease_name",
        "owner",
        "expires_at_ms",
        "acquired_at_ms",
        "renewed_at_ms",
    ],
}


# ── helpers ────────────────────────────────────────────────────────────────


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')]


def _table_digest(path: str) -> dict[str, tuple[int, str]]:
    conn = _connect(path)
    try:
        tables = sorted(
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        )
        out: dict[str, tuple[int, str]] = {}
        for table in tables:
            cols = _columns(conn, table)
            order = ", ".join(f'"{c}"' for c in cols)
            digest = hashlib.sha256()
            count = 0
            for row in conn.execute(f'SELECT {order} FROM "{table}" ORDER BY 1'):
                digest.update(repr(tuple(row)).encode("utf-8", "replace"))
                count += 1
            out[table] = (count, digest.hexdigest())
        return out
    finally:
        conn.close()


def _normalize_sql(sql: str) -> str:
    """去行注释 + 折叠空白 + 去尾分号 + 小写 —— 只抹平排版，不抹平语义。"""
    without_comments = "\n".join(line.split("--", 1)[0] for line in sql.splitlines())
    text = re.sub(r"\s+", " ", without_comments).strip()
    return text.rstrip(";").strip().lower()


def _automation_objects(path: str) -> dict[tuple[str, str], str]:
    conn = _connect(path)
    try:
        rows = conn.execute(
            "SELECT type, name, sql FROM sqlite_master"
            " WHERE sql IS NOT NULL AND name LIKE '%automation%'"
        ).fetchall()
        return {(str(r["type"]), str(r["name"])): _normalize_sql(str(r["sql"])) for r in rows}
    finally:
        conn.close()


def _drop_automation_tables(path: str) -> None:
    conn = sqlite3.connect(path)
    try:
        for table in AUTOMATION_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
    finally:
        conn.close()


# ── ① 迁移编号与契约 ──────────────────────────────────────────────────────


def test_migration_067_exists_and_is_latest():
    assert MIGRATION_067.is_file()
    # 0.7.1 · #260 M1：068_custom_fields.sql 起 latest 前进到 68（067 仍在，不是最新）；
    # 后续合法迁移（如 069）可继续推进 —— 这里只守「067 仍在 + 序号不倒退」。
    assert sb.latest_schema_version(MIGRATIONS) >= 68
    assert sb.MIN_SUPPORTED_SCHEMA == 43  # 升级支持基线不变（0.2.0）


def test_runtime_required_tables_lists_automation_tables():
    for table in AUTOMATION_TABLES:
        assert table in flow_db.RUNTIME_REQUIRED_TABLES


# ── ② 全新库：ensure_schema 建表 ──────────────────────────────────────────


def test_fresh_db_has_automation_tables_with_expected_columns(tmp_path):
    db_path = str(tmp_path / "fresh.db")
    flow_db.ensure_schema(db_path)

    assert flow_db.missing_runtime_schema(db_path)["missing_tables"] == []
    assert flow_db.missing_runtime_schema(db_path)["missing_columns"] == []

    conn = _connect(db_path)
    try:
        for table, expected in EXPECTED_COLUMNS.items():
            assert _columns(conn, table) == expected, f"{table} 列序/列名不对"

        # 空表 = 没有规则、没有 run、没有游标行、没有租约（0.6 行为零变化）
        for table in AUTOMATION_TABLES:
            assert conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] == 0

        # 主键
        rule_pk = [r[1] for r in conn.execute('PRAGMA table_info("automation_rules")') if r[5]]
        assert rule_pk == ["id"]
        run_pk = [r[1] for r in conn.execute('PRAGMA table_info("automation_runs")') if r[5]]
        assert run_pk == ["id"]
        state_pk = [
            r[1] for r in conn.execute('PRAGMA table_info("automation_runner_state")') if r[5]
        ]
        assert state_pk == ["runner_name"]
        lease_pk = [
            r[1] for r in conn.execute('PRAGMA table_info("automation_runner_lease")') if r[5]
        ]
        assert lease_pk == ["lease_name"]

        # 关键默认值
        rule_info = {
            str(r[1]): (r[2], r[3], r[4]) for r in conn.execute('PRAGMA table_info("automation_rules")')
        }
        assert rule_info["enabled"][2] == "1"
        assert rule_info["rule_revision"][2] == "1"
        assert rule_info["deleted_at_ms"][2] is None  # 无默认值（可空）
        run_info = {
            str(r[1]): (r[2], r[3], r[4]) for r in conn.execute('PRAGMA table_info("automation_runs")')
        }
        assert run_info["status"][1] == 1  # NOT NULL

        # 唯一约束 (rule_id, event_id)
        unique_sets = []
        for index in conn.execute('PRAGMA index_list("automation_runs")'):
            if int(index[2]) == 1:  # unique
                cols = [r[2] for r in conn.execute(f'PRAGMA index_info("{index[1]}")')]
                unique_sets.append(cols)
        assert ["rule_id", "event_id"] in unique_sets

        # 索引
        indexes = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert {"idx_automation_rules_project", "idx_automation_runs_project"} <= indexes
    finally:
        conn.close()


# ── ③ 迁移 ↔ ensure_schema 逐字同构 ───────────────────────────────────────


def test_migration_067_ddl_matches_ensure_schema(tmp_path):
    db_path = str(tmp_path / "parity.db")
    flow_db.ensure_schema(db_path)
    ensure = _automation_objects(db_path)
    assert ensure, "ensure_schema 没建出 automation 对象"

    conn = sqlite3.connect(db_path)
    try:
        for table in AUTOMATION_TABLES:
            conn.execute(f"DROP TABLE {table}")
        conn.commit()
        conn.executescript(MIGRATION_067.read_text(encoding="utf-8"))
    finally:
        conn.close()

    migrated = _automation_objects(db_path)
    assert set(migrated) == set(ensure)
    for key in sorted(ensure):
        assert migrated[key] == ensure[key], f"{key} 的 DDL 两处不一致"


def test_migration_067_replay_is_idempotent(tmp_path):
    db_path = str(tmp_path / "replay.db")
    flow_db.ensure_schema(db_path)
    _drop_automation_tables(db_path)
    conn = sqlite3.connect(db_path)
    try:
        sql = MIGRATION_067.read_text(encoding="utf-8")
        conn.executescript(sql)
        conn.executescript(sql)  # 重放不报错、不产生重复对象
    finally:
        conn.close()
    conn = _connect(db_path)
    try:
        names = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE '%automation%'"
                " AND name NOT LIKE 'sqlite_%'"
            )
        ]
        assert len(names) == len(set(names))
        assert len(names) == 6  # 4 表 + 2 索引
    finally:
        conn.close()


# ── ④ 老库自愈：缺表可见、补得回、存量不动、幂等 ─────────────────────────


def test_missing_automation_tables_are_reported_and_healed(tmp_path):
    db_path = str(tmp_path / "old.db")
    flow_db.ensure_schema(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-1', 'P', 'P')")
        conn.commit()
    finally:
        conn.close()

    _drop_automation_tables(db_path)
    report = flow_db.missing_runtime_schema(db_path)
    assert set(report["missing_tables"]) == set(AUTOMATION_TABLES)

    flow_db.ensure_schema(db_path)
    assert flow_db.missing_runtime_schema(db_path)["missing_tables"] == []
    assert flow_db.missing_runtime_schema(db_path)["missing_columns"] == []

    conn = _connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM projects WHERE id='prj-1'").fetchone()[0] == 1
    finally:
        conn.close()


def test_ensure_schema_is_idempotent_on_fresh_db(tmp_path):
    db_path = str(tmp_path / "idem.db")
    flow_db.ensure_schema(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-1', 'P', 'P')")
        conn.execute(
            "INSERT INTO automation_rules (id, project_id, name, trigger_json, actions_json)"
            " VALUES ('rule_aaaaaaaaaaaaaaaa', 'prj-1', 'r1', '{\"events\":[\"story.created\"]}',"
            " '[{\"type\":\"archive\",\"reason\":\"done\"}]')"
        )
        conn.commit()
    finally:
        conn.close()

    first = _table_digest(db_path)
    flow_db.ensure_schema(db_path)
    flow_db.ensure_schema(db_path)
    assert _table_digest(db_path) == first


# ── ⑤ 约束语义 ────────────────────────────────────────────────────────────


def test_automation_runs_unique_rule_event_and_status_check(tmp_path):
    db_path = str(tmp_path / "runs.db")
    flow_db.ensure_schema(db_path)
    conn = _connect(db_path)
    try:
        conn.execute(
            "INSERT INTO automation_runs (id, project_id, rule_id, event_id, status)"
            " VALUES ('run_1111111111111111', 'prj-1', 'rule_a', 10, 'succeeded')"
        )
        # 同 (rule_id, event_id) 第二条终态 run 必须被唯一约束拒绝
        try:
            conn.execute(
                "INSERT INTO automation_runs (id, project_id, rule_id, event_id, status)"
                " VALUES ('run_2222222222222222', 'prj-1', 'rule_a', 10, 'failed')"
            )
            raise AssertionError("唯一约束 (rule_id, event_id) 未生效")
        except sqlite3.IntegrityError:
            pass

        # 不同事件 / 不同规则都可以
        conn.execute(
            "INSERT INTO automation_runs (id, project_id, rule_id, event_id, status)"
            " VALUES ('run_3333333333333333', 'prj-1', 'rule_a', 11, 'failed')"
        )
        conn.execute(
            "INSERT INTO automation_runs (id, project_id, rule_id, event_id, status)"
            " VALUES ('run_4444444444444444', 'prj-1', 'rule_b', 10, 'succeeded')"
        )

        # status 只收 succeeded / failed
        try:
            conn.execute(
                "INSERT INTO automation_runs (id, project_id, rule_id, event_id, status)"
                " VALUES ('run_5555555555555555', 'prj-1', 'rule_c', 12, 'pending')"
            )
            raise AssertionError("status CHECK 未生效")
        except sqlite3.IntegrityError:
            pass
        conn.commit()
    finally:
        conn.close()


def test_project_delete_cascades_rules_but_keeps_runs(tmp_path):
    db_path = str(tmp_path / "cascade.db")
    flow_db.ensure_schema(db_path)
    conn = _connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-1', 'P', 'P')")
        conn.execute(
            "INSERT INTO automation_rules (id, project_id, name) VALUES ('rule_a', 'prj-1', 'r')"
        )
        conn.execute(
            "INSERT INTO automation_runs (id, project_id, rule_id, event_id, status)"
            " VALUES ('run_1111111111111111', 'prj-1', 'rule_a', 10, 'succeeded')"
        )
        conn.commit()

        # 规则挂外键 → 随项目 cascade；run log 无外键 → 保留（审计历史）
        conn.execute("DELETE FROM projects WHERE id = 'prj-1'")
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM automation_rules").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM automation_runs").fetchone()[0] == 1
    finally:
        conn.close()


# ── ⑥ 不碰 0.6 ────────────────────────────────────────────────────────────


def test_migration_067_does_not_touch_existing_tables_or_workflow_roles(tmp_path):
    sql = MIGRATION_067.read_text(encoding="utf-8")
    body = "\n".join(line.split("--", 1)[0] for line in sql.splitlines())
    # 不 ALTER / 不 DROP 任何既有对象、不写 workflow_* / issues / flow_tasks
    assert "ALTER TABLE" not in body.upper()
    assert "DROP " not in body.upper()
    for forbidden in (
        "workflow_statuses",
        "workflow_roles",
        "workflow_policies",
        "workflow_transitions",
        "workflow_transition_roles",
        "workflow_role_presets",
        "project_workflow_bindings",
        "issue_roles",
        "issues",
        "flow_tasks",
    ):
        assert forbidden not in body, f"067 不应触碰既有表：{forbidden}"
    # 迁移自身不写行（无 INSERT / UPDATE / DELETE；FK 的 ON DELETE CASCADE 除外）
    upper = body.replace("ON DELETE CASCADE", "").upper()
    assert "INSERT " not in upper
    assert "UPDATE " not in upper
    assert "DELETE " not in upper

    # automation 不是 Issue 角色：workflow_roles 里没有它（新鲜库）
    db_path = str(tmp_path / "roles.db")
    flow_db.ensure_schema(db_path)
    conn = _connect(db_path)
    try:
        rows = [
            str(r[0]) for r in conn.execute("SELECT key FROM workflow_roles ORDER BY key")
        ]
        assert "automation" not in rows
        assert set(rows) == {"handler", "reviewer", "qa", "pm", "issue_owner"}
    finally:
        conn.close()
