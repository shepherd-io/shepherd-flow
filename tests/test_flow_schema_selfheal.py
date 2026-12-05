"""C1 验收 · flow.db 自愈与「迁移 ↔ ensure_schema」DDL 一致性.

为什么需要这个文件（本卡的验收口径，设计《项目归属与知识库 推进方案》C1）：

``flow.db`` **不在启动时跑迁移文件** —— 表由 ``flow/db.py::ensure_schema()``
幂等自愈；``migrations/039_project_roles.sql`` 是**同一份 DDL** 的可审阅契约与
repair 基线。两份漂移过一次（023/025/026 只写进迁移文件），症状是「迁移里有表、
生产库没有」的静默缺表，而测试全绿。所以这里做两件事：

  1. **新库**：``ensure_schema()`` 建出来的两张表列名/默认值/PK 正确且为空；
  2. **老库**：拆掉两张表 ⇒ ``missing_runtime_schema()`` 报得出来，
     ``ensure_schema()`` 补得回来、存量行不动、连跑三次幂等；
  3. **一致性**：把迁移文件单独跑在一个空库上，与 ``ensure_schema()`` 建出来的
     ``sqlite_master`` DDL **逐字比对**（去掉注释与空白后精确相等）。

不许在这里手抄 DDL 当期望值 —— 手抄的 DDL 跟生产漂移时，这个测试又会变成假绿。
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from shepherd.flow import db as flow_db

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = REPO_ROOT / "src" / "shepherd" / "migrations" / "039_project_roles.sql"

#: 本卡新增的两张表（清单在此仅为「断言对象」，DDL 仍以代码/迁移文件为准）。
NEW_TABLES = ("project_agent_roles", "project_kb")

EXPECTED_COLUMNS = {
    "project_agent_roles": ["project_id", "agent_profile", "role", "priority"],
    "project_kb": [
        "project_id",
        "repo_path",
        "git_remote",
        "vault_name",
        "status",
        "created_at",
    ],
}


@pytest.fixture()
def prod_shaped_db(tmp_path, monkeypatch):
    """一张**只经 ensure_schema() 建出来**的库（= 生产形态）。"""
    path = str(tmp_path / "flow-prod-shaped.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()
    yield path


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')]


def _tables(path: str) -> set[str]:
    conn = _connect(path)
    try:
        return {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
    finally:
        conn.close()


def _object_sql(path: str, name: str) -> str:
    conn = _connect(path)
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = ?", (name,)
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, f"对象不存在: {name}"
    return str(row[0])


def _normalize_sql(sql: str) -> str:
    """去行注释 + 折叠空白 + 去尾分号 + 小写 —— 只抹平排版，不抹平语义。"""
    without_comments = "\n".join(
        line.split("--", 1)[0] for line in sql.splitlines()
    )
    text = re.sub(r"\s+", " ", without_comments).strip()
    return text.rstrip(";").strip().lower()


# ── 1. 新库：建表正确 ────────────────────────────────────────────────

def test_new_db_has_both_tables_with_expected_columns(prod_shaped_db):
    have = _tables(prod_shaped_db)
    for table in NEW_TABLES:
        assert table in have, f"ensure_schema 未建表: {table}"

    conn = _connect(prod_shaped_db)
    try:
        for table, expected in EXPECTED_COLUMNS.items():
            assert _columns(conn, table) == expected, f"{table} 列顺序/列名不对"

        # 空表 = 没有默认指派、没有默认知识库（不给任何项目伪造角色/路径）
        for table in NEW_TABLES:
            assert conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] == 0

        # 关键结构：角色表 PK 是三元组；知识库表 PK 是 project_id（结构上「至多一个」）
        role_pk = [
            str(row[1])
            for row in conn.execute('PRAGMA table_info("project_agent_roles")')
            if row[5]
        ]
        assert role_pk == ["project_id", "agent_profile", "role"]
        kb_pk = [
            str(row[1])
            for row in conn.execute('PRAGMA table_info("project_kb")')
            if row[5]
        ]
        assert kb_pk == ["project_id"]

        # project_kb.status 默认 active；created_at 由库侧落值
        kb_info = {
            str(row[1]): (row[2], row[3], row[4])
            for row in conn.execute('PRAGMA table_info("project_kb")')
        }
        assert kb_info["status"][2] == "'active'"
        assert "localtime" in str(kb_info["created_at"][2])
    finally:
        conn.close()


def test_new_tables_are_registered_as_runtime_required(prod_shaped_db):
    """纳入「缺表」判据 ⇒ doctor / api --check 在启动前就能看见缺口。"""
    for table in NEW_TABLES:
        assert table in flow_db.RUNTIME_REQUIRED_TABLES

    report = flow_db.missing_runtime_schema(prod_shaped_db)
    assert report["missing_tables"] == []
    assert report["missing_columns"] == []


# ── 2. 老库：自愈 + 幂等 + 存量行不动 ────────────────────────────────

def test_old_db_without_new_tables_is_reported_then_selfhealed(prod_shaped_db):
    """模拟老库：两张表不在。缺口报得出来 ⇒ ensure_schema 补回 ⇒ 存量行不动。"""
    conn = _connect(prod_shaped_db)
    try:
        conn.execute(
            "INSERT INTO projects (id, name, project_key) VALUES ('prj-keep', '保留项目', 'PK')"
        )
        conn.commit()
        conn.execute("DROP TABLE project_agent_roles")
        conn.execute("DROP TABLE project_kb")
        conn.commit()
    finally:
        conn.close()

    broken = flow_db.missing_runtime_schema(prod_shaped_db)
    for table in NEW_TABLES:
        assert table in broken["missing_tables"], f"缺表没报出来: {table}"
    assert flow_db._table_columns  # 清单是唯一真源（非空断言，防空扫描的绿）

    flow_db.ensure_schema()

    healed = flow_db.missing_runtime_schema(prod_shaped_db)
    assert healed["missing_tables"] == []
    assert healed["missing_columns"] == []

    conn = _connect(prod_shaped_db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM projects WHERE id='prj-keep'"
        ).fetchone()[0] == 1
        for table in NEW_TABLES:
            assert conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] == 0
    finally:
        conn.close()


def test_ensure_schema_is_idempotent_on_healed_db(prod_shaped_db):
    """自愈后再连跑三次：表集合不变、不抛异常（幂等建表）。"""
    conn = _connect(prod_shaped_db)
    try:
        conn.execute(
            "INSERT INTO projects (id, name, project_key) VALUES ('prj-x', '项目X', 'PX')"
        )
        conn.execute(
            "INSERT INTO project_agent_roles (project_id, agent_profile, role, priority) "
            "VALUES ('prj-x', 'agent-a', 'curator', 3)"
        )
        conn.commit()
    finally:
        conn.close()

    before = _tables(prod_shaped_db)
    for _ in range(3):
        flow_db.ensure_schema()
    assert _tables(prod_shaped_db) == before

    conn = _connect(prod_shaped_db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM project_agent_roles WHERE project_id='prj-x'"
        ).fetchone()[0] == 1
    finally:
        conn.close()


# ── 3. 迁移 ↔ ensure_schema：同一份 DDL ──────────────────────────────

def test_migration_file_ddl_matches_ensure_schema(prod_shaped_db, tmp_path):
    """迁移文件单独跑在空库上 ⇒ 两张表与索引的 DDL 与 ensure_schema 逐字一致。"""
    assert MIGRATION_PATH.exists(), f"缺迁移文件: {MIGRATION_PATH}"

    migration_db = str(tmp_path / "flow-from-migration.db")
    conn = sqlite3.connect(migration_db)
    try:
        conn.executescript(MIGRATION_PATH.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()

    for name in (*NEW_TABLES, "idx_par_project_role"):
        from_schema = _normalize_sql(_object_sql(prod_shaped_db, name))
        from_migration = _normalize_sql(_object_sql(migration_db, name))
        assert from_schema == from_migration, (
            f"{name} 的 DDL 在 ensure_schema 与迁移文件之间漂移:\n"
            f"  ensure_schema: {from_schema}\n"
            f"  migration    : {from_migration}"
        )

    # 列级也对一遍（文本比对的补充：类型 / NOT NULL / 默认值 / PK 位置）
    prod_conn = _connect(prod_shaped_db)
    mig_conn = _connect(migration_db)
    try:
        for table in NEW_TABLES:
            prod_shape = [
                (str(r[1]), str(r[2]), int(r[3]), r[4], int(r[5]))
                for r in prod_conn.execute(f'PRAGMA table_info("{table}")')
            ]
            mig_shape = [
                (str(r[1]), str(r[2]), int(r[3]), r[4], int(r[5]))
                for r in mig_conn.execute(f'PRAGMA table_info("{table}")')
            ]
            assert prod_shape == mig_shape, f"{table} 列定义不一致"
    finally:
        prod_conn.close()
        mig_conn.close()
