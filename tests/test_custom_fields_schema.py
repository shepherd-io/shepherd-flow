"""自定义字段 v3 · M1（0.7.1 / #260）—— 迁移 068 / 运行时自愈 / legacy 合并.

覆盖：
1. 迁移 068 存在且 latest = 68；`RUNTIME_REQUIRED_TABLES` 含五表。
2. `ensure_schema()` 建出五表 / 七索引 / 两个 append-only 触发器 + `schema_flags.custom_fields_v1`。
3. 迁移 068 与 `flow/db.py::_ensure_state_integrity_schema` 的 DDL **逐字同构**（归一化空白后相等）。
4. legacy `project_field_defs` 按 key 全局合并（迁移路径 + 自愈路径）与幂等。
5. 同 key 语义冲突 fail-closed：迁移路径 CHECK 断言失败回滚；自愈路径抛
   `CustomFieldLegacyConflict`（不自动改名、不丢行、flag 不置位）。
6. `field_events` append-only；`field_defs` 活跃 key 部分唯一索引；`field_values` 主键 /
   CHECK / 外键级联；`project_field_selections` 默认 `selected` 与级联。
"""

from __future__ import annotations

import re
import shutil
import sqlite3
from pathlib import Path

import pytest

from shepherd import schema_baseline as sb
from shepherd.flow import custom_fields as cf
from shepherd.flow import db as flow_db
from shepherd.migration_runner import MigrationRunner

MIGRATIONS = Path(__file__).resolve().parent.parent / "src" / "shepherd" / "migrations"
MIGRATION_068 = MIGRATIONS / "068_custom_fields.sql"

NEW_TABLES = (
    "field_defs",
    "field_values",
    "field_events",
    "project_field_selections",
    "project_field_selection_items",
)
NEW_INDEXES = (
    "idx_field_defs_key_active",
    "idx_field_values_num",
    "idx_field_values_text",
    "idx_field_values_entity",
    "idx_field_events_entity",
    "idx_field_events_field",
    "idx_pfsi_field",
)
NEW_TRIGGERS = (
    "trg_field_events_append_only_update",
    "trg_field_events_append_only_delete",
)
NEW_OBJECTS = set(NEW_TABLES) | set(NEW_INDEXES) | set(NEW_TRIGGERS)

_OLD_DDL = """
CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, project_key TEXT,
  display_name TEXT, workspace_mode TEXT, claim_lease_expiry TEXT);
CREATE TABLE project_field_defs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, key TEXT NOT NULL,
  type TEXT NOT NULL CHECK (type IN ('string','number','bool','enum','date')),
  required INTEGER NOT NULL DEFAULT 0, enum_json TEXT NOT NULL DEFAULT '[]',
  created_at_ms INTEGER NOT NULL,
  FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE);
CREATE UNIQUE INDEX idx_pfd_key ON project_field_defs(project_id, key);
INSERT INTO projects (id, name, project_key, display_name, workspace_mode, claim_lease_expiry)
  VALUES ('p1','P1','P1','P1','none','off'),('p2','P2','P2','P2','none','off'),
         ('p3','P3','P3','P3','none','off');
INSERT INTO project_field_defs (project_id, key, type, required, enum_json, created_at_ms)
  VALUES ('p1','points','number',1,'[]',1000), ('p2','points','number',1,'[]',1500),
         ('p2','env','enum',0,'["dev","prod"]',2000);
"""


def _old_db(path) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(_OLD_DDL)
    conn.commit()
    conn.close()


def _only_068_dir(tmp_path):
    mdir = tmp_path / "mig-only-068"
    mdir.mkdir()
    shutil.copy(MIGRATION_068, mdir)
    return mdir


def _norm(sql: str | None) -> str:
    return re.sub(r"\s+", " ", sql or "").strip().rstrip(";").strip().lower()


def _objects(db_path: str) -> dict[str, str]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            name: _norm(sql)
            for name, sql in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
            )
            if name in NEW_OBJECTS
        }
    finally:
        conn.close()


def _rows(db_path: str, sql: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


# ── ① 迁移号与表清单 ──────────────────────────────────────────────────────


def test_migration_068_exists_and_is_latest():
    assert MIGRATION_068.is_file()
    assert sb.latest_schema_version(MIGRATIONS) == 68


def test_runtime_required_tables_include_custom_fields():
    for table in NEW_TABLES:
        assert table in flow_db.RUNTIME_REQUIRED_TABLES, table


# ── ② ensure_schema 建表 + 表对象清单 ────────────────────────────────────


def test_ensure_schema_creates_objects_and_flag(tmp_path):
    db = tmp_path / "flow.db"
    flow_db.ensure_schema(str(db), check_baseline=False)
    objs = _objects(str(db))
    assert set(objs) == NEW_OBJECTS
    assert _rows(str(db), "SELECT name FROM schema_flags WHERE name = 'custom_fields_v1'") == [
        ("custom_fields_v1",)
    ]
    # 幂等：再跑一遍不重复建表、flag 仍只有一行
    flow_db.ensure_schema(str(db), check_baseline=False)
    assert _rows(str(db), "SELECT COUNT(*) FROM schema_flags WHERE name = 'custom_fields_v1'") == [
        (1,)
    ]


# ── ③ 迁移 068 与 runtime 自愈 DDL 逐字同构 ────────────────────────────────


def test_migration_and_runtime_ddl_are_isomorphic(tmp_path):
    legacy = tmp_path / "legacy.db"
    _old_db(legacy)
    MigrationRunner(db_path=str(legacy), migrations_dir=str(_only_068_dir(tmp_path))).run_all()
    runtime = tmp_path / "flow.db"
    flow_db.ensure_schema(str(runtime), check_baseline=False)
    assert _objects(str(legacy)) == _objects(str(runtime))


# ── ④ legacy 合并（迁移路径）───────────────────────────────────────────────


def test_migration_068_merges_legacy_defs_by_key(tmp_path):
    db = tmp_path / "legacy.db"
    _old_db(db)
    MigrationRunner(db_path=str(db), migrations_dir=str(_only_068_dir(tmp_path))).run_all()

    defs = _rows(
        str(db),
        "SELECT key, label, value_type, applies_to, required_at, enum_json, visibility,"
        " created_by, created_at_ms, updated_by, updated_at_ms, revision"
        " FROM field_defs ORDER BY key",
    )
    assert defs == [
        ("env", "env", "enum", "issue", "none", '["dev","prod"]', "project", "migration", 2000, "", 0, 1),
        ("points", "points", "number", "issue", "create", "[]", "project", "migration", 1000, "", 0, 1),
    ]
    fids = _rows(str(db), "SELECT key, field_id FROM field_defs ORDER BY key")
    for _, fid in fids:
        assert re.fullmatch(r"fld_[0-9a-f]{16}", fid)
    headers = _rows(
        str(db),
        "SELECT project_id, selection_mode, updated_by, updated_at_ms, revision"
        " FROM project_field_selections ORDER BY project_id",
    )
    assert headers == [("p1", "selected", "migration", 0, 1), ("p2", "selected", "migration", 0, 1)]
    items = _rows(
        str(db),
        "SELECT s.project_id, f.key FROM project_field_selection_items s"
        " JOIN field_defs f ON f.field_id = s.field_id ORDER BY s.project_id, f.key",
    )
    assert items == [("p1", "points"), ("p2", "env"), ("p2", "points")]
    # 旧表保留但不再写入；不建同名只读视图
    assert _rows(str(db), "SELECT COUNT(*) FROM project_field_defs") == [(3,)]
    assert _rows(str(db), "SELECT COUNT(*) FROM sqlite_master WHERE type = 'view'") == [(0,)]
    assert _rows(str(db), "SELECT name FROM schema_flags WHERE name = 'custom_fields_v1'") == [
        ("custom_fields_v1",)
    ]


def test_migration_068_legacy_merge_is_idempotent(tmp_path):
    db = tmp_path / "legacy.db"
    _old_db(db)
    runner = MigrationRunner(db_path=str(db), migrations_dir=str(_only_068_dir(tmp_path)))
    runner.run_all()
    before = (
        _rows(str(db), "SELECT COUNT(*) FROM field_defs"),
        _rows(str(db), "SELECT COUNT(*) FROM project_field_selections"),
        _rows(str(db), "SELECT COUNT(*) FROM project_field_selection_items"),
    )
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("DELETE FROM schema_version")
        conn.execute("DELETE FROM schema_flags WHERE name = 'custom_fields_v1'")
        conn.commit()
    finally:
        conn.close()
    runner.run_all()
    after = (
        _rows(str(db), "SELECT COUNT(*) FROM field_defs"),
        _rows(str(db), "SELECT COUNT(*) FROM project_field_selections"),
        _rows(str(db), "SELECT COUNT(*) FROM project_field_selection_items"),
    )
    assert before == after == ([(2,)], [(2,)], [(3,)],)
    assert _rows(str(db), "SELECT name FROM schema_flags WHERE name = 'custom_fields_v1'") == [
        ("custom_fields_v1",)
    ]


# ── ⑤ 冲突 fail-closed ────────────────────────────────────────────────────


def test_migration_068_conflict_fails_closed(tmp_path):
    db = tmp_path / "legacy.db"
    _old_db(db)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "UPDATE project_field_defs SET type = 'string' WHERE project_id = 'p2' AND key = 'points'"
    )
    conn.commit()
    conn.close()
    with pytest.raises(sqlite3.IntegrityError) as exc:
        MigrationRunner(db_path=str(db), migrations_dir=str(_only_068_dir(tmp_path))).run_all()
    assert "custom_fields_v1_legacy_conflict" in str(exc.value)
    assert _rows(str(db), "SELECT COUNT(*) FROM field_defs") == [(0,)]
    assert _rows(str(db), "SELECT COUNT(*) FROM project_field_selections") == [(0,)]
    assert _rows(str(db), "SELECT COUNT(*) FROM schema_flags WHERE name = 'custom_fields_v1'") == [
        (0,)
    ]


def test_ensure_schema_legacy_merge_and_conflict(tmp_path):
    ok = tmp_path / "ok.db"
    _old_db(ok)
    flow_db.ensure_schema(str(ok), check_baseline=False)
    assert _rows(
        str(ok),
        "SELECT key, value_type, required_at, created_by FROM field_defs ORDER BY key",
    ) == [("env", "enum", "none", "migration"), ("points", "number", "create", "migration")]
    assert _rows(str(ok), "SELECT COUNT(*) FROM project_field_selection_items") == [(3,)]

    bad = tmp_path / "bad.db"
    _old_db(bad)
    conn = sqlite3.connect(str(bad))
    conn.execute(
        "UPDATE project_field_defs SET required = 0 WHERE project_id = 'p1' AND key = 'points'"
    )
    conn.commit()
    conn.close()
    with pytest.raises(cf.CustomFieldLegacyConflict) as exc:
        flow_db.ensure_schema(str(bad), check_baseline=False)
    assert exc.value.code == cf.CUSTOM_FIELDS_V1_LEGACY_CONFLICT
    assert exc.value.conflicts == {"points": ["p1", "p2"]}
    assert _rows(str(bad), "SELECT COUNT(*) FROM field_defs") == [(0,)]
    assert _rows(str(bad), "SELECT COUNT(*) FROM schema_flags WHERE name = 'custom_fields_v1'") == [
        (0,)
    ]


# ── ⑥ 库级不变量 ──────────────────────────────────────────────────────────


def _fresh_flow(tmp_path) -> str:
    db = tmp_path / "flow.db"
    flow_db.ensure_schema(str(db), check_baseline=False)
    return str(db)


def _insert_def(db: str, field_id: str = "fld_0000000000000001", key: str = "story_points") -> None:
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute(
            "INSERT INTO field_defs (field_id, key, label, value_type)"
            " VALUES (?, ?, ?, 'integer')",
            (field_id, key, key),
        )
        conn.commit()
    finally:
        conn.close()


def test_field_events_is_append_only(tmp_path):
    db = _fresh_flow(tmp_path)
    _insert_def(db)
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO field_events (field_id, entity_type, entity_id, action)"
            " VALUES ('fld_0000000000000001', 'issue', 'iss-1', 'set')"
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE field_events SET action = 'clear'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM field_events")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO field_events (field_id, entity_type, entity_id, action)"
                " VALUES ('fld_0000000000000001', 'issue', 'iss-1', 'bogus')"
            )
    finally:
        conn.close()


def test_field_defs_active_key_partial_unique_and_archive_reuse(tmp_path):
    db = _fresh_flow(tmp_path)
    _insert_def(db, "fld_0000000000000001", "story_points")
    conn = sqlite3.connect(db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO field_defs (field_id, key, label, value_type) VALUES"
                " ('fld_0000000000000002', 'story_points', 'dup', 'integer')"
            )
        conn.rollback()
        conn.execute(
            "UPDATE field_defs SET archived_at_ms = 1000 WHERE field_id = 'fld_0000000000000001'"
        )
        conn.execute(
            "INSERT INTO field_defs (field_id, key, label, value_type) VALUES"
            " ('fld_0000000000000002', 'story_points', 'reborn', 'string')"
        )
        conn.commit()
    finally:
        conn.close()
    assert _rows(str(db), "SELECT COUNT(*) FROM field_defs WHERE key = 'story_points'") == [(2,)]


def test_field_values_constraints_and_fk_cascade(tmp_path):
    db = _fresh_flow(tmp_path)
    _insert_def(db)
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute(
            "INSERT INTO field_values (field_id, entity_type, entity_id, value_json, value_num,"
            " source) VALUES ('fld_0000000000000001', 'issue', 'iss-1', '3', 3, 'api')"
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO field_values (field_id, entity_type, entity_id, value_json)"
                " VALUES ('fld_0000000000000001', 'issue', 'iss-1', '4')"
            )
        conn.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO field_values (field_id, entity_type, entity_id, value_json)"
                " VALUES ('fld_0000000000000001', 'project', 'prj-1', '1')"
            )
        conn.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO field_values (field_id, entity_type, entity_id, value_json, source)"
                " VALUES ('fld_0000000000000001', 'issue', 'iss-2', '1', 'mystery')"
            )
        conn.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO field_values (field_id, entity_type, entity_id, value_json)"
                " VALUES ('fld_missing', 'issue', 'iss-1', '1')"
            )
        conn.rollback()
        # 删定义 ⇒ 值级联删
        conn.execute("DELETE FROM field_defs WHERE field_id = 'fld_0000000000000001'")
        conn.commit()
        assert _rows(str(db), "SELECT COUNT(*) FROM field_values") == [(0,)]
    finally:
        conn.close()


def test_project_field_selection_defaults_and_cascade(tmp_path):
    db = _fresh_flow(tmp_path)
    _insert_def(db)
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute("INSERT INTO projects (id, name) VALUES ('prj-1', 'P')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO project_field_selection_items (project_id, field_id) VALUES (?, ?)",
                ("prj-1", "fld_0000000000000001"),
            )
        conn.rollback()
        conn.execute("INSERT INTO projects (id, name) VALUES ('prj-1', 'P')")
        # 先写头行（默认 selected）再写明细
        conn.execute("INSERT INTO project_field_selections (project_id) VALUES ('prj-1')")
        conn.execute(
            "INSERT INTO project_field_selection_items (project_id, field_id) VALUES (?, ?)",
            ("prj-1", "fld_0000000000000001"),
        )
        conn.commit()
        assert _rows(str(db), "SELECT selection_mode FROM project_field_selections") == [
            ("selected",)
        ]
        # 删项目 ⇒ 头行 + 明细级联
        conn.execute("DELETE FROM projects WHERE id = 'prj-1'")
        conn.commit()
        assert _rows(str(db), "SELECT COUNT(*) FROM project_field_selections") == [(0,)]
        assert _rows(str(db), "SELECT COUNT(*) FROM project_field_selection_items") == [(0,)]
    finally:
        conn.close()
