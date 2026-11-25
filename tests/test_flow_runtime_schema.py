"""运行时 schema 自愈（023/024/025/026 的**部署缺口**回归测试）。

为什么需要这个文件（卡片 运行时 schema 自愈 的根因）：

本仓约定 ``flow.db`` **不在启动时跑迁移文件**，表由 ``flow/db.py::ensure_schema()``
幂等自愈（见 ``migrations/020`` 头注释与 ``scripts/install.sh`` 的 doctor 说明）。
上一轮 023/025/026 的 DDL 只写进了 ``migrations/*.sql``，于是：

- ``src/shepherd/api/`` 在真实安装上起不来（认证要 ``agent_keys``、读模型要
  ``project_members``）；
- ``flow/commands.py`` 一调就 ``no such table``；
- **测试全绿** —— 因为 ``tests/_flow_foundation_db.py`` 自己执行了契约 SQL，
  把部署缺口盖住了。

本文件只建「生产形态」的库（``ensure_schema()`` 是唯一建表入口），然后断言
``RUNTIME_REQUIRED_TABLES`` / ``RUNTIME_REQUIRED_COLUMNS`` 全部就位；再人为
拆掉一张表、一列，断言 ``missing_runtime_schema()`` 报得出来、``ensure_schema()``
补得回来。**不许**在这里手抄 DDL —— 手抄的 DDL 跟生产漂移时，这个测试就又会变成
一层「假绿」。

机器约束（卡片边界）：定向测试，不跑全量、不起 gateway。
"""

from __future__ import annotations

import sqlite3

import pytest

from shepherd.flow import db as flow_db


@pytest.fixture()
def prod_shaped_db(tmp_path, monkeypatch):
    """一张**只经 ensure_schema() 建出来**的库（= 生产形态）。"""
    path = str(tmp_path / "flow-prod-shaped.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()
    yield path


def _tables(path: str) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
    finally:
        conn.close()


def test_ensure_schema_lands_every_runtime_required_table(prod_shaped_db):
    """本版本必需的表**全部**由 ensure_schema 落地（清单是唯一真源）。"""
    have = _tables(prod_shaped_db)
    missing = [name for name in flow_db.RUNTIME_REQUIRED_TABLES if name not in have]
    assert missing == [], f"ensure_schema 未落地必需表: {missing}"
    # 清单本身不许空 —— 空清单会让检查恒真（空扫描的绿是空转的绿）
    assert len(flow_db.RUNTIME_REQUIRED_TABLES) >= 15


def test_ensure_schema_lands_every_runtime_required_column(prod_shaped_db):
    """本版本必需的列**全部**由 ensure_schema 落地。"""
    conn = sqlite3.connect(prod_shaped_db)
    try:
        missing = []
        for table, column in flow_db.RUNTIME_REQUIRED_COLUMNS:
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                missing.append(f"{table}.{column}")
        assert missing == [], f"ensure_schema 未落地必需列: {missing}"
        # 023 / 026 两张的增量都在清单里
        assert ("flow_stories", "project_id") in flow_db.RUNTIME_REQUIRED_COLUMNS
        assert ("flow_stories", "deleted_at_ms") in flow_db.RUNTIME_REQUIRED_COLUMNS
    finally:
        conn.close()


def test_gate_tables_land_empty_and_triggers_exist(prod_shaped_db):
    """024：表与触发器落地，但 ``gate_policy`` **必须 0 行**（空表 = 全关）。"""
    conn = sqlite3.connect(prod_shaped_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM gate_policy").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM gate_tokens").fetchone()[0] == 0
        triggers = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        }
        assert "trg_story_archive_gate" in triggers
        assert "trg_story_complete_gate" in triggers
    finally:
        conn.close()


def test_agent_keys_lands_without_default_credentials(prod_shaped_db):
    """025：表落地且**没有**任何默认凭据行（默认拒绝 —— 装完谁也进不来）。"""
    conn = sqlite3.connect(prod_shaped_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM agent_keys").fetchone()[0] == 0
    finally:
        conn.close()


def test_missing_runtime_schema_sees_complete_db_as_complete(prod_shaped_db):
    """健康的库 ⇒ 缺表/缺列清单都为空（doctor / ``api --check`` 才不会误报）。"""
    report = flow_db.missing_runtime_schema(prod_shaped_db)
    assert report["exists"] is True
    assert report["error"] == ""
    assert report["missing_tables"] == []
    assert report["missing_columns"] == []


def test_missing_runtime_schema_reports_and_ensure_schema_repairs(prod_shaped_db):
    """拆掉一张表 + 一列：**报得出来**，再 ``ensure_schema()`` 补得回来且幂等。"""
    conn = sqlite3.connect(prod_shaped_db)
    try:
        conn.execute("INSERT INTO flow_stories(id, title) VALUES ('story-keep', '保留行')")
        conn.execute("ALTER TABLE flow_tasks DROP COLUMN verified_delivery_id")
        conn.execute("DROP TABLE task_claims")
        conn.commit()
    finally:
        conn.close()

    broken = flow_db.missing_runtime_schema(prod_shaped_db)
    assert broken["missing_tables"] == ["task_claims"]
    assert broken["missing_columns"] == ["flow_tasks.verified_delivery_id"]

    flow_db.ensure_schema()
    repaired = flow_db.missing_runtime_schema(prod_shaped_db)
    assert repaired["missing_tables"] == []
    assert repaired["missing_columns"] == []

    conn = sqlite3.connect(prod_shaped_db)
    try:
        # 补 schema 不许动存量行
        assert conn.execute("SELECT COUNT(*) FROM flow_stories WHERE id='story-keep'").fetchone()[0] == 1
    finally:
        conn.close()

    # 幂等：再跑一次不改变表集合
    before = _tables(prod_shaped_db)
    flow_db.ensure_schema()
    assert _tables(prod_shaped_db) == before


def test_missing_runtime_schema_absent_db_is_not_missing_tables(tmp_path):
    """库根本不存在 ⇒ ``exists=False`` 且清单为空（「没有库」不是「缺表」）。"""
    report = flow_db.missing_runtime_schema(str(tmp_path / "nope.db"))
    assert report["exists"] is False
    assert report["missing_tables"] == []
    assert report["missing_columns"] == []
