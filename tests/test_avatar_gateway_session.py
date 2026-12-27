"""#461-A · 分身具现 ↔ 真实 gateway session 关联（迁移 069）.

覆盖卡片验收的迁移 / 自愈 / 旧库语义：

1. 迁移 069（`069_avatar_gateway_session_id.sql`）存在，flow latest 不倒退（≥ 69）。
2. 迁移 069 在**旧形态**（无该列）的 `avatar_incarnations` 上补列 + 建索引：
   存量行默认空串（**不回填**），`session_id`（现场 id）原样保留。
3. 库上没有 `avatar_incarnations` 时整文件跳过（`-- requires-table`），不炸。
4. `flow/db.py::ensure_schema()` 自愈：旧形态表补出同名列（列序在表尾，与新鲜库一致）
   + 建出 `idx_av_gateway_session`；存量行保持空串。
5. 新鲜库的 CREATE TABLE 带列与默认值 `''`；`RUNTIME_REQUIRED_COLUMNS` 登记了它。
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

from shepherd import schema_baseline as sb
from shepherd.flow import db as flow_db
from shepherd.migration_runner import MigrationRunner

MIGRATIONS = Path(__file__).resolve().parent.parent / "src" / "shepherd" / "migrations"
MIGRATION_069 = MIGRATIONS / "069_avatar_gateway_session_id.sql"

#: 069 之前（C1/C2）的 `avatar_incarnations` 形态：**没有** `gateway_session_id`。
_OLD_DDL = """
CREATE TABLE avatar_incarnations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    agent         TEXT NOT NULL,
    number        INTEGER NOT NULL,
    issue_id      TEXT NOT NULL DEFAULT '',
    session_id    TEXT NOT NULL DEFAULT '',
    scope         TEXT NOT NULL DEFAULT 'internal',
    flute_conv_id TEXT NOT NULL DEFAULT '',
    state         TEXT NOT NULL DEFAULT 'active',
    started_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    ended_at      TEXT,
    end_reason    TEXT NOT NULL DEFAULT '',
    UNIQUE(agent, number)
);
CREATE INDEX idx_av_session ON avatar_incarnations(session_id);
"""


def _only_069_dir(tmp_path: Path) -> Path:
    mdir = tmp_path / "mig-only-069"
    mdir.mkdir()
    shutil.copy(MIGRATION_069, mdir)
    return mdir


def _columns(db_path: str, table: str = "avatar_incarnations") -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return [tuple(row) for row in conn.execute(f'PRAGMA table_info("{table}")')]
    finally:
        conn.close()


def _column_names(db_path: str, table: str = "avatar_incarnations") -> list[str]:
    return [row[1] for row in _columns(db_path, table)]


def _indexes(db_path: str, table: str = "avatar_incarnations") -> dict[str, tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            row[1]: tuple(row)
            for row in conn.execute(f'PRAGMA index_list("{table}")')
        }
    finally:
        conn.close()


def _legacy_db(path: Path) -> str:
    """旧形态库 + 一条**历史行**（session_id = 现场 id，gateway_session_id 不存在）。"""
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_OLD_DDL)
        conn.execute(
            "INSERT INTO avatar_incarnations (agent, number, issue_id, session_id, scope, state) "
            "VALUES ('host-a', 1, 'story-old', 'flute:legacy-scene', 'flute', 'released')"
        )
        conn.commit()
    finally:
        conn.close()
    return str(path)


# ── ① 迁移号 ────────────────────────────────────────────────────────────


def test_migration_069_exists_and_flow_latest_is_not_below_069():
    assert MIGRATION_069.is_file()
    assert sb.latest_schema_version(MIGRATIONS) >= 69
    # 前一号仍在（不是改名 / 替换）
    assert (MIGRATIONS / "068_custom_fields.sql").is_file()
    assert sb.MIN_SUPPORTED_SCHEMA == 43  # 升级支持基线不动（0.2.0）


# ── ② 迁移 069 在旧形态表上补列 + 建索引，历史行不回填 ────────────────


def test_migration_069_adds_column_and_index_and_does_not_backfill(tmp_path):
    db_path = _legacy_db(tmp_path / "legacy.db")
    assert "gateway_session_id" not in _column_names(db_path)

    applied = MigrationRunner(
        db_path=db_path, migrations_dir=str(_only_069_dir(tmp_path))
    ).run_all()
    assert [m.version for m in applied] == [69]

    cols = _columns(db_path)
    names = [row[1] for row in cols]
    assert names[-1] == "gateway_session_id", names
    gw_col = next(row for row in cols if row[1] == "gateway_session_id")
    # PRAGMA table_info: (cid, name, type, notnull, dflt_value, pk)
    assert gw_col[2] == "TEXT" and gw_col[3] == 1 and gw_col[4] == "''"

    # 旧行：**不回填** → 默认空串 = 未知；现场 id 原样保留
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM avatar_incarnations WHERE number = 1").fetchone()
    finally:
        conn.close()
    assert row["session_id"] == "flute:legacy-scene"
    assert row["gateway_session_id"] == ""
    assert row["state"] == "released"

    idx = _indexes(db_path)
    assert "idx_av_gateway_session" in idx


def test_migration_069_skips_when_table_is_absent(tmp_path):
    """库上根本没有 `avatar_incarnations` ⇒ 整文件跳过（requires-table），不炸."""
    db_path = str(tmp_path / "flow-like-empty.db")
    Path(db_path).touch()

    applied = MigrationRunner(
        db_path=db_path, migrations_dir=str(_only_069_dir(tmp_path))
    ).run_all()
    assert [m.version for m in applied] == [69]  # 照常记账（跳过 ≠ 失败）
    assert _columns(db_path) == []  # 没建表


# ── ③ ensure_schema 自愈（旧库补列）+ 新鲜库带列 ───────────────────────


def test_ensure_schema_selfheals_legacy_table_and_keeps_history_unknown(tmp_path):
    db_path = _legacy_db(tmp_path / "legacy-selfheal.db")
    assert "gateway_session_id" not in _column_names(db_path)

    # 极简旧表 fixture：显式 opt-out baseline 闸门（与仓库其余 ALTER 分支测试同法）
    flow_db.ensure_schema(db_path, check_baseline=False)

    names = _column_names(db_path)
    assert "gateway_session_id" in names
    assert names[-1] == "gateway_session_id", "列序应放在表尾（与新鲜库一致）"
    # 自愈后必需列盘点为 0 缺口
    assert flow_db.missing_runtime_schema(db_path)["missing_columns"] == []
    assert "idx_av_gateway_session" in _indexes(db_path)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM avatar_incarnations WHERE number = 1").fetchone()
    finally:
        conn.close()
    assert row["session_id"] == "flute:legacy-scene"
    assert row["gateway_session_id"] == "", "历史行必须保持空串（未知）—— 不回填"

    # 第二次 ensure_schema 幂等（不重复 ALTER / 不重复建索引）
    flow_db.ensure_schema(db_path, check_baseline=False)
    assert _column_names(db_path) == names


def test_fresh_schema_ships_the_column_and_default(tmp_path, monkeypatch):
    db_path = str(tmp_path / "fresh-flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()

    assert ("avatar_incarnations", "gateway_session_id") in flow_db.RUNTIME_REQUIRED_COLUMNS
    cols = _columns(db_path)
    gw = [row for row in cols if row[1] == "gateway_session_id"]
    assert len(gw) == 1 and gw[0][3] == 1 and gw[0][4] == "''"
    assert "idx_av_gateway_session" in _indexes(db_path)

    # 不显式写该列 ⇒ 默认空串（未知）
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            "INSERT INTO avatar_incarnations (agent, number, session_id) "
            "VALUES ('host-a', 1, 'flute:fresh-scene')"
        )
        conn.commit()
        row = conn.execute("SELECT * FROM avatar_incarnations WHERE number = 1").fetchone()
    finally:
        conn.close()
    assert row["session_id"] == "flute:fresh-scene"
    assert row["gateway_session_id"] == ""
