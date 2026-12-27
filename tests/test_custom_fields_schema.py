"""0.7.1 · #260 M1 · 迁移 068：自定义字段（custom fields）三层数据模型。

真源：`docs/design/custom-fields.md` §2.1（field_defs）/ §2.2（field_values）/
§2.3（field_events）/ §2.4（迁移 068 与 schema_flags）/ §2.5（legacy 映射）；
`docs/design/migration-baseline.md`。

本文件只验**数据模型**（不验 API / 读模型 / 事件投影 —— 那些是 M2–M5）：

1. 迁移 068 存在且是 latest；``MIN_SUPPORTED_SCHEMA`` 不动（仍 043）。
2. 全新库由 ``ensure_schema()`` 自愈出 3 张表（列序 / 主键 / 默认值 / CHECK / 索引 / 触发器）。
3. 迁移文件单独跑出来的 ``sqlite_master`` 对象与 ``ensure_schema()`` **逐字同构**。
4. 重复执行幂等；老库（缺这 3 张表）经 ``ensure_schema()`` 补齐、存量行不动；
   ``missing_runtime_schema()`` 报得出来、补得回来。
5. 约束语义：活跃 key 部分唯一（归档后可重建同 key）、``entity_type`` CHECK、
   ``action`` CHECK、``field_values`` 外键级联、``field_events`` append-only 触发器。
6. legacy ``project_field_defs`` 一次性复制（§2.5 逐列映射）+ ``schema_flags.custom_fields_v1``
   守住一次性（重复执行不重放 / 不重复插入）；旧表保留不写。
7. 三处表清单登记（``RUNTIME_REQUIRED_TABLES`` / 删项目清理 / 备份核对表）+ 删项目无孤儿。
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path

import _flow_foundation_db as fx  # noqa: F401  (保持与其它 API 测试同一引导)
import pytest
from _api_world import World

from shepherd import schema_baseline as sb
from shepherd.cron import scheduler as cron_scheduler
from shepherd.flow import db as flow_db

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = REPO_ROOT / "src" / "shepherd" / "migrations"
MIGRATION_068 = MIGRATIONS / "068_custom_fields.sql"

#: 068 新增的三张表（删除顺序：先子后父，外键 OFF 下无依赖但保持可读）。
CUSTOM_FIELD_TABLES = (
    "field_events",
    "field_values",
    "field_defs",
)

#: 068 新增的索引（含 field_defs 活跃 key 部分唯一索引 + 类型化索引）。
CUSTOM_FIELD_INDEXES = (
    "idx_field_defs_active_key",
    "idx_field_values_num",
    "idx_field_values_text",
    "idx_field_values_entity",
    "idx_field_events_entity",
    "idx_field_events_field",
)

#: 068 新增的两只 append-only 触发器。
CUSTOM_FIELD_TRIGGERS = (
    "trg_field_events_append_only_update",
    "trg_field_events_append_only_delete",
)

EXPECTED_COLUMNS = {
    "field_defs": [
        "field_id",
        "project_id",
        "key",
        "label",
        "description",
        "value_type",
        "applies_to",
        "required_at",
        "default_json",
        "validation_json",
        "enum_json",
        "visibility",
        "editable_roles_json",
        "archived_at_ms",
        "created_by",
        "created_at_ms",
        "updated_by",
        "updated_at_ms",
        "revision",
    ],
    "field_values": [
        "field_id",
        "entity_type",
        "entity_id",
        "value_json",
        "value_num",
        "value_text",
        "revision",
        "updated_by",
        "updated_at_ms",
    ],
    "field_events": [
        "event_id",
        "field_id",
        "entity_type",
        "entity_id",
        "action",
        "old_value_json",
        "new_value_json",
        "actor_uid",
        "actor_kind",
        "request_id",
        "created_at_ms",
    ],
}

#: ``editable_roles_json`` 的默认值（§2.1；legacy 复制也用它）。
DEFAULT_EDITABLE_ROLES_JSON = '["owner","maintainer","developer"]'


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


def _field_objects(path: str) -> dict[tuple[str, str], str]:
    """``field_*`` 对象（表 / 索引 / 触发器）的归一化 DDL。"""
    conn = _connect(path)
    try:
        rows = conn.execute(
            "SELECT type, name, sql FROM sqlite_master"
            " WHERE sql IS NOT NULL AND (name LIKE 'field_%' OR name LIKE 'idx_field_%'"
            "   OR name LIKE 'trg_field_%')"
        ).fetchall()
        return {(str(r["type"]), str(r["name"])): _normalize_sql(str(r["sql"])) for r in rows}
    finally:
        conn.close()


def _drop_custom_field_tables(path: str) -> None:
    conn = sqlite3.connect(path)
    try:
        for table in CUSTOM_FIELD_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
    finally:
        conn.close()


def _clear_flag(path: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("DELETE FROM schema_flags WHERE name = 'custom_fields_v1'")
        conn.commit()
    finally:
        conn.close()


def _seed_legacy_rows(path: str) -> None:
    """按 legacy ``project_field_defs`` 的真实形状造 5 种类型的旧行。"""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-1', 'P', 'P')")
        conn.executemany(
            "INSERT INTO project_field_defs"
            " (project_id, key, type, required, enum_json, created_at_ms)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("prj-1", "story_points", "number", 1, "[]", 1700000000100),
                ("prj-1", "acceptance", "string", 0, "[]", 1700000000200),
                ("prj-1", "is_hotfix", "bool", 0, "[]", 1700000000300),
                ("prj-1", "severity", "enum", 1, '["low","high"]', 1700000000400),
                ("prj-1", "due_date", "date", 0, "[]", 1700000000500),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _make_old_db(tmp_path, name: str) -> str:
    """造一个「068 之前」的库：三张新表没有、flag 未置位、legacy 旧行已在。"""
    db_path = str(tmp_path / name)
    flow_db.ensure_schema(db_path)
    _drop_custom_field_tables(db_path)
    _clear_flag(db_path)
    _seed_legacy_rows(db_path)
    return db_path


def _def_rows(path: str) -> list[dict[str, object]]:
    """``field_defs`` 行（按 key 排序，去掉随机 ``field_id``）。"""
    conn = _connect(path)
    try:
        rows = conn.execute("SELECT * FROM field_defs ORDER BY key").fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item.pop("field_id", None)
            out.append(item)
        return out
    finally:
        conn.close()


# ── ① 迁移编号与契约 ──────────────────────────────────────────────────────


def test_migration_068_exists_and_is_latest():
    assert MIGRATION_068.is_file()
    assert sb.latest_schema_version(MIGRATIONS) == 68
    assert sb.MIN_SUPPORTED_SCHEMA == 43  # 升级支持基线不变（0.2.0）


def test_migration_068_declares_requires_tables():
    head = "\n".join(MIGRATION_068.read_text(encoding="utf-8").splitlines()[:25])
    match = re.search(r"^-- requires-table:\s*(.+)$", head, re.MULTILINE)
    assert match, "迁移 068 缺少 requires-table 声明"
    declared = {item.strip() for item in match.group(1).split(",")}
    assert declared == {"projects", "project_field_defs"}


def test_runtime_required_tables_lists_custom_field_tables():
    for table in CUSTOM_FIELD_TABLES:
        assert table in flow_db.RUNTIME_REQUIRED_TABLES


def test_backup_checklist_lists_custom_field_tables():
    """备份核对表清单（``cron/scheduler.py::NEW_STATE_TABLES``）登记三张新表。"""
    for table in CUSTOM_FIELD_TABLES:
        assert table in cron_scheduler.NEW_STATE_TABLES


# ── ② 全新库：ensure_schema 建表 ──────────────────────────────────────────


def test_fresh_db_has_custom_field_tables_with_expected_columns(tmp_path):
    db_path = str(tmp_path / "fresh.db")
    flow_db.ensure_schema(db_path)

    assert flow_db.missing_runtime_schema(db_path)["missing_tables"] == []
    assert flow_db.missing_runtime_schema(db_path)["missing_columns"] == []

    conn = _connect(db_path)
    try:
        for table, expected in EXPECTED_COLUMNS.items():
            assert _columns(conn, table) == expected, f"{table} 列序/列名不对"

        # 空表 = 没有字段定义、没有取值、没有事件（0.7.0 行为零变化）
        for table in CUSTOM_FIELD_TABLES:
            assert conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] == 0

        # 主键
        defs_pk = [r[1] for r in conn.execute('PRAGMA table_info("field_defs")') if r[5]]
        assert defs_pk == ["field_id"]
        values_pk = [
            r[1]
            for r in sorted(
                (r for r in conn.execute('PRAGMA table_info("field_values")') if r[5]),
                key=lambda r: r[5],
            )
        ]
        assert values_pk == ["field_id", "entity_type", "entity_id"]
        events_pk = [r[1] for r in conn.execute('PRAGMA table_info("field_events")') if r[5]]
        assert events_pk == ["event_id"]

        # 关键默认值（§2.1）
        defs_info = {
            str(r[1]): (r[2], r[3], r[4]) for r in conn.execute('PRAGMA table_info("field_defs")')
        }
        assert defs_info["applies_to"][2] == "'issue'"
        assert defs_info["required_at"][2] == "'none'"
        assert defs_info["visibility"][2] == "'project'"
        assert defs_info["default_json"][2] == "''"
        assert defs_info["validation_json"][2] == "'{}'"
        assert defs_info["enum_json"][2] == "'[]'"
        assert defs_info["editable_roles_json"][2] == f"'{DEFAULT_EDITABLE_ROLES_JSON}'"
        assert defs_info["description"][2] == "''"
        assert defs_info["revision"][2] == "1"
        assert defs_info["archived_at_ms"][2] is None  # 无默认值（可空 = 活跃）
        values_info = {
            str(r[1]): (r[2], r[3], r[4]) for r in conn.execute('PRAGMA table_info("field_values")')
        }
        assert values_info["value_num"][2] is None  # 类型化索引列可空
        assert values_info["value_text"][2] is None
        assert values_info["revision"][2] == "1"
        events_info = {
            str(r[1]): (r[2], r[3], r[4]) for r in conn.execute('PRAGMA table_info("field_events")')
        }
        assert events_info["action"][1] == 1  # NOT NULL
        assert events_info["created_at_ms"][2] == "0"

        # 外键：field_defs → projects（CASCADE）；field_values → field_defs（CASCADE）
        defs_fk = list(conn.execute('PRAGMA foreign_key_list("field_defs")'))
        assert [(r[2], r[3], r[4], r[6]) for r in defs_fk] == [
            ("projects", "project_id", "id", "CASCADE")
        ]
        values_fk = list(conn.execute('PRAGMA foreign_key_list("field_values")'))
        assert [(r[2], r[3], r[4], r[6]) for r in values_fk] == [
            ("field_defs", "field_id", "field_id", "CASCADE")
        ]
        # field_events 不挂外键：事件历史比字段 / 项目活得久（审计保留）
        assert list(conn.execute('PRAGMA foreign_key_list("field_events")')) == []

        # 索引（含 field_defs 活跃 key 部分唯一索引）
        indexes = {
            str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert set(CUSTOM_FIELD_INDEXES) <= indexes
        triggers = {
            str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        }
        assert set(CUSTOM_FIELD_TRIGGERS) <= triggers
        listed = {str(r["name"]): r for r in conn.execute('PRAGMA index_list("field_defs")')}
        active_key = listed["idx_field_defs_active_key"]
        assert int(active_key["unique"]) == 1
        assert int(active_key["partial"]) == 1
        assert [
            str(r["name"]) for r in conn.execute('PRAGMA index_info("idx_field_defs_active_key")')
        ] == ["project_id", "key"]
        # 类型化索引列（设计 §2.2）
        assert [
            str(r["name"]) for r in conn.execute('PRAGMA index_info("idx_field_values_num")')
        ] == ["field_id", "value_num"]
        assert [
            str(r["name"]) for r in conn.execute('PRAGMA index_info("idx_field_values_text")')
        ] == ["field_id", "value_text"]
        assert [
            str(r["name"]) for r in conn.execute('PRAGMA index_info("idx_field_values_entity")')
        ] == ["entity_type", "entity_id"]
    finally:
        conn.close()


# ── ③ 迁移 ↔ ensure_schema 逐字同构 ───────────────────────────────────────


def test_migration_068_ddl_matches_ensure_schema(tmp_path):
    db_path = str(tmp_path / "parity.db")
    flow_db.ensure_schema(db_path)
    ensure = _field_objects(db_path)
    assert ensure, "ensure_schema 没建出 field_* 对象"

    conn = sqlite3.connect(db_path)
    try:
        for table in CUSTOM_FIELD_TABLES:
            conn.execute(f"DROP TABLE {table}")
        conn.commit()
        conn.executescript(MIGRATION_068.read_text(encoding="utf-8"))
    finally:
        conn.close()

    migrated = _field_objects(db_path)
    assert set(migrated) == set(ensure)
    for key in sorted(ensure):
        assert migrated[key] == ensure[key], f"{key} 的 DDL 两处不一致"


def test_migration_068_replay_is_idempotent(tmp_path):
    db_path = str(tmp_path / "replay.db")
    flow_db.ensure_schema(db_path)
    _drop_custom_field_tables(db_path)
    _clear_flag(db_path)
    _seed_legacy_rows(db_path)
    conn = sqlite3.connect(db_path)
    try:
        sql = MIGRATION_068.read_text(encoding="utf-8")
        conn.executescript(sql)
        conn.executescript(sql)  # 重放不报错、不产生重复对象
    finally:
        conn.close()
    conn = _connect(db_path)
    try:
        names = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'field_%'"
                " OR name LIKE 'idx_field_%' OR name LIKE 'trg_field_%'"
            )
        ]
        assert len(names) == len(set(names))
        assert len(names) == 11  # 3 表 + 6 索引 + 2 触发器
        # 重放不重复插行（schema_flags.custom_fields_v1 守住一次性）
        assert conn.execute("SELECT COUNT(*) FROM field_defs").fetchone()[0] == 5
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM schema_flags WHERE name = 'custom_fields_v1'"
            ).fetchone()[0]
            == 1
        )
    finally:
        conn.close()


# ── ④ 老库自愈：缺表可见、补得回、存量不动、幂等 ─────────────────────────


def test_missing_custom_field_tables_are_reported_and_healed(tmp_path):
    db_path = str(tmp_path / "old.db")
    flow_db.ensure_schema(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-1', 'P', 'P')")
        conn.commit()
    finally:
        conn.close()

    _drop_custom_field_tables(db_path)
    report = flow_db.missing_runtime_schema(db_path)
    assert set(report["missing_tables"]) == set(CUSTOM_FIELD_TABLES)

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
    _seed_legacy_rows(db_path)

    first = _table_digest(db_path)
    flow_db.ensure_schema(db_path)
    flow_db.ensure_schema(db_path)
    assert _table_digest(db_path) == first


# ── ⑤ 约束语义 ────────────────────────────────────────────────────────────


def _insert_field_def(
    conn: sqlite3.Connection,
    *,
    field_id: str = "fld_0000000000000001",
    project_id: str = "prj-1",
    key: str = "story_points",
    value_type: str = "number",
    **overrides: object,
) -> None:
    row: dict[str, object] = {
        "field_id": field_id,
        "project_id": project_id,
        "key": key,
        "label": key,
        "value_type": value_type,
        "created_at_ms": 1700000000000,
    }
    row.update(overrides)
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO field_defs ({cols}) VALUES ({marks})", tuple(row.values()))


def test_field_defs_active_key_unique_and_rebuildable_after_archive(tmp_path):
    db_path = str(tmp_path / "defs.db")
    flow_db.ensure_schema(db_path)
    conn = _connect(db_path)
    try:
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-1', 'P', 'P')")
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-2', 'Q', 'Q')")
        _insert_field_def(conn)

        # 同项目同 key 的活跃定义只能一条
        try:
            _insert_field_def(conn, field_id="fld_0000000000000002", label="dup")
            raise AssertionError("活跃 key 部分唯一索引未生效")
        except sqlite3.IntegrityError:
            pass

        # 不同项目同 key 可以并存
        _insert_field_def(conn, field_id="fld_0000000000000003", project_id="prj-2")

        # 归档后同 key 可重建（旧归档定义仍可读历史）
        conn.execute(
            "UPDATE field_defs SET archived_at_ms = 1700000009999"
            " WHERE field_id = 'fld_0000000000000001'"
        )
        _insert_field_def(conn, field_id="fld_0000000000000004", label="rebuilt")
        # 多条同 key 的归档行不冲突（部分唯一索引只看 archived_at_ms IS NULL）
        conn.execute(
            "UPDATE field_defs SET archived_at_ms = 1700000009998"
            " WHERE field_id = 'fld_0000000000000004'"
        )
        _insert_field_def(conn, field_id="fld_0000000000000005", label="third")
        conn.commit()
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM field_defs WHERE project_id = 'prj-1' AND key = 'story_points'"
            ).fetchone()[0]
            == 3
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM field_defs"
                " WHERE project_id = 'prj-1' AND key = 'story_points' AND archived_at_ms IS NULL"
            ).fetchone()[0]
            == 1
        )
    finally:
        conn.close()


def test_field_defs_check_constraints(tmp_path):
    db_path = str(tmp_path / "checks.db")
    flow_db.ensure_schema(db_path)
    conn = _connect(db_path)
    try:
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-1', 'P', 'P')")
        bad_cases = (
            {"value_type": "money"},  # 不在十一值闭集
            {"applies_to": "story"},  # 四值闭集
            {"required_at": "done"},  # 五值闭集（不再是状态名）
            {"visibility": "public"},  # 两值闭集
        )
        for index, override in enumerate(bad_cases, start=1):
            try:
                _insert_field_def(conn, field_id=f"fld_bad_{index}", **override)
                raise AssertionError(f"CHECK 未拦住：{override}")
            except sqlite3.IntegrityError:
                pass
        # 十一值闭集逐个可写（证明 CHECK 的值与 VALUE_TYPES 一致）
        from shepherd.flow.custom_fields import VALUE_TYPES

        for index, value_type in enumerate(VALUE_TYPES, start=1):
            _insert_field_def(
                conn,
                field_id=f"fld_ok_{index:02d}",
                key=f"k_{index:02d}",
                value_type=value_type,
            )
        conn.commit()
    finally:
        conn.close()


def test_field_values_entity_type_check_and_foreign_key(tmp_path):
    db_path = str(tmp_path / "values.db")
    flow_db.ensure_schema(db_path)
    conn = _connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-1', 'P', 'P')")
        _insert_field_def(conn, value_type="integer")

        # entity_type 三值 CHECK（'story' 不是合法实体类型）
        try:
            conn.execute(
                "INSERT INTO field_values (field_id, entity_type, entity_id, value_json, value_num)"
                " VALUES ('fld_0000000000000001', 'story', 'iss-1', '1', 1)"
            )
            raise AssertionError("field_values.entity_type CHECK 未生效")
        except sqlite3.IntegrityError:
            pass

        # 未定义的 field_id 写值 ⇒ 外键拒（不留孤儿值行）
        try:
            conn.execute(
                "INSERT INTO field_values (field_id, entity_type, entity_id, value_json, value_num)"
                " VALUES ('fld_does_not_exist', 'issue', 'iss-1', '1', 1)"
            )
            raise AssertionError("field_values → field_defs 外键未生效")
        except sqlite3.IntegrityError:
            pass

        conn.execute(
            "INSERT INTO field_values (field_id, entity_type, entity_id, value_json, value_num)"
            " VALUES ('fld_0000000000000001', 'issue', 'iss-1', '5', 5)"
        )
        # 主键 (field_id, entity_type, entity_id) 唯一
        try:
            conn.execute(
                "INSERT INTO field_values (field_id, entity_type, entity_id, value_json, value_num)"
                " VALUES ('fld_0000000000000001', 'issue', 'iss-1', '6', 6)"
            )
            raise AssertionError("field_values 主键未生效")
        except sqlite3.IntegrityError:
            pass
        # 同字段不同实体 / 同实体不同字段都可以
        conn.execute(
            "INSERT INTO field_values (field_id, entity_type, entity_id, value_json, value_num)"
            " VALUES ('fld_0000000000000001', 'task', 'iss-1', '7', 7)"
        )
        conn.commit()

        # 删除字段定义 ⇒ 值行随之级联消失（CASCADE）
        conn.execute("DELETE FROM field_defs WHERE field_id = 'fld_0000000000000001'")
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM field_values").fetchone()[0] == 0
    finally:
        conn.close()


def test_field_events_is_append_only_and_validates_action(tmp_path):
    db_path = str(tmp_path / "events.db")
    flow_db.ensure_schema(db_path)
    conn = _connect(db_path)
    try:
        conn.execute(
            "INSERT INTO field_events (event_id, field_id, entity_type, entity_id, action,"
            " new_value_json, actor_uid, actor_kind, request_id, created_at_ms)"
            " VALUES ('fev_0000000000000001', 'fld_0000000000000001', 'issue', 'iss-1', 'set',"
            " '5', 'human-1', 'human', 'req-1', 1700000000000)"
        )
        # 定义事件没有实体：entity_type / entity_id 允许空串
        conn.execute(
            "INSERT INTO field_events (event_id, field_id, action, created_at_ms)"
            " VALUES ('fev_0000000000000002', 'fld_0000000000000001', 'def_create',"
            " 1700000000001)"
        )
        conn.commit()

        # append-only：UPDATE / DELETE 都被触发器 ABORT
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(
                "UPDATE field_events SET new_value_json = '6'"
                " WHERE event_id = 'fev_0000000000000001'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM field_events WHERE event_id = 'fev_0000000000000001'")
        # 主键 event_id 唯一：重复插入被拒（事件一经写入不可改，只可追加新事件）
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO field_events (event_id, field_id, action, created_at_ms)"
                " VALUES ('fev_0000000000000001', 'fld_0000000000000001', 'clear',"
                " 1700000000002)"
            )
        # 注：SQLite 的 INSERT OR REPLACE 走「隐式删除」且默认不触发 DELETE 触发器
        # （除非 PRAGMA recursive_triggers=ON），所以 append-only 的最后一层约束是
        # 「写路径只用 INSERT，不用 OR REPLACE」—— M3 写入层与本测试共同守住这点。
        assert conn.execute("SELECT COUNT(*) FROM field_events").fetchone()[0] == 2

        # action 五值闭集
        try:
            conn.execute(
                "INSERT INTO field_events (event_id, field_id, action, created_at_ms)"
                " VALUES ('fev_bad', 'fld_0000000000000001', 'delete', 1700000000003)"
            )
            raise AssertionError("field_events.action CHECK 未生效")
        except sqlite3.IntegrityError:
            pass
        # entity_type CHECK（空串 = 定义事件，不合法值仍拒）
        try:
            conn.execute(
                "INSERT INTO field_events (event_id, field_id, entity_type, action, created_at_ms)"
                " VALUES ('fev_bad_entity', 'fld_0000000000000001', 'story', 'set',"
                " 1700000000003)"
            )
            raise AssertionError("field_events.entity_type CHECK 未生效")
        except sqlite3.IntegrityError:
            pass
    finally:
        conn.close()


# ── ⑥ legacy 复制（§2.5 逐列映射）──────────────────────────────────────────


#: 设计 §2.5 的逐列映射期望（顺序按 key 排序；field_id 随机，单独校验）。
_EXPECTED_LEGACY_COPY = [
    {
        "project_id": "prj-1",
        "key": "acceptance",
        "label": "acceptance",
        "description": "",
        "value_type": "string",
        "applies_to": "issue",
        "required_at": "none",
        "default_json": "",
        "validation_json": "{}",
        "enum_json": "[]",
        "visibility": "project",
        "editable_roles_json": DEFAULT_EDITABLE_ROLES_JSON,
        "archived_at_ms": None,
        "created_by": "migration",
        "created_at_ms": 1700000000200,
        "updated_by": "",
        "updated_at_ms": 0,
        "revision": 1,
    },
    {
        "project_id": "prj-1",
        "key": "due_date",
        "label": "due_date",
        "description": "",
        "value_type": "date",
        "applies_to": "issue",
        "required_at": "none",
        "default_json": "",
        "validation_json": "{}",
        "enum_json": "[]",
        "visibility": "project",
        "editable_roles_json": DEFAULT_EDITABLE_ROLES_JSON,
        "archived_at_ms": None,
        "created_by": "migration",
        "created_at_ms": 1700000000500,
        "updated_by": "",
        "updated_at_ms": 0,
        "revision": 1,
    },
    {
        "project_id": "prj-1",
        "key": "is_hotfix",
        "label": "is_hotfix",
        "description": "",
        "value_type": "bool",
        "applies_to": "issue",
        "required_at": "none",
        "default_json": "",
        "validation_json": "{}",
        "enum_json": "[]",
        "visibility": "project",
        "editable_roles_json": DEFAULT_EDITABLE_ROLES_JSON,
        "archived_at_ms": None,
        "created_by": "migration",
        "created_at_ms": 1700000000300,
        "updated_by": "",
        "updated_at_ms": 0,
        "revision": 1,
    },
    {
        "project_id": "prj-1",
        "key": "severity",
        "label": "severity",
        "description": "",
        "value_type": "enum",
        "applies_to": "issue",
        "required_at": "create",  # required=1 → create
        "default_json": "",
        "validation_json": "{}",
        "enum_json": '["low","high"]',
        "visibility": "project",
        "editable_roles_json": DEFAULT_EDITABLE_ROLES_JSON,
        "archived_at_ms": None,
        "created_by": "migration",
        "created_at_ms": 1700000000400,
        "updated_by": "",
        "updated_at_ms": 0,
        "revision": 1,
    },
    {
        "project_id": "prj-1",
        "key": "story_points",
        "label": "story_points",
        "description": "",
        "value_type": "number",
        "applies_to": "issue",
        "required_at": "create",  # required=1 → create
        "default_json": "",
        "validation_json": "{}",
        "enum_json": "[]",
        "visibility": "project",
        "editable_roles_json": DEFAULT_EDITABLE_ROLES_JSON,
        "archived_at_ms": None,
        "created_by": "migration",
        "created_at_ms": 1700000000100,
        "updated_by": "",
        "updated_at_ms": 0,
        "revision": 1,
    },
]


def _assert_field_ids_well_formed(path: str) -> None:
    conn = _connect(path)
    try:
        ids = [str(r[0]) for r in conn.execute("SELECT field_id FROM field_defs")]
    finally:
        conn.close()
    assert len(ids) == len(set(ids))
    for field_id in ids:
        assert re.fullmatch(r"fld_[0-9a-f]{16}", field_id), f"field_id 形态不对：{field_id}"


def test_legacy_copy_via_ensure_schema_maps_every_column(tmp_path):
    db_path = _make_old_db(tmp_path, "legacy-selfheal.db")
    flow_db.ensure_schema(db_path)

    assert _def_rows(db_path) == _EXPECTED_LEGACY_COPY
    _assert_field_ids_well_formed(db_path)
    conn = _connect(db_path)
    try:
        # flag 置位 + 旧表原样保留（不改名、不写、不删）
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM schema_flags WHERE name = 'custom_fields_v1'"
            ).fetchone()[0]
            == 1
        )
        assert conn.execute("SELECT COUNT(*) FROM project_field_defs").fetchone()[0] == 5
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM project_field_defs WHERE type = 'enum'"
                " AND enum_json = '[\"low\",\"high\"]'"
            ).fetchone()[0]
            == 1
        )
    finally:
        conn.close()

    # 一次性：再跑两次 ensure_schema 不重放复制（不撞唯一索引、不重复插入）
    flow_db.ensure_schema(db_path)
    flow_db.ensure_schema(db_path)
    assert _def_rows(db_path) == _EXPECTED_LEGACY_COPY


def test_legacy_copy_via_migration_file_matches_selfheal(tmp_path):
    db_path = _make_old_db(tmp_path, "legacy-migration.db")
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(MIGRATION_068.read_text(encoding="utf-8"))
    finally:
        conn.close()

    assert _def_rows(db_path) == _EXPECTED_LEGACY_COPY
    _assert_field_ids_well_formed(db_path)
    conn = _connect(db_path)
    try:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM schema_flags WHERE name = 'custom_fields_v1'"
            ).fetchone()[0]
            == 1
        )
    finally:
        conn.close()


def test_legacy_copy_skips_when_flag_already_set(tmp_path):
    """flag 已置位 ⇒ 即使旧表还有新行也不重放复制（一次性迁移的硬判据）。"""
    db_path = _make_old_db(tmp_path, "flag-set.db")

    # 第一次自愈：复制 + 置位
    flow_db.ensure_schema(db_path)
    assert len(_def_rows(db_path)) == 5

    # 之后再往旧表塞一行：flag 已置位 ⇒ 不再复制
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO project_field_defs (project_id, key, type, required, enum_json,"
            " created_at_ms) VALUES ('prj-1', 'late_column', 'string', 0, '[]', 1700000000600)"
        )
        conn.commit()
    finally:
        conn.close()
    flow_db.ensure_schema(db_path)
    assert len(_def_rows(db_path)) == 5
    assert "late_column" not in {row["key"] for row in _def_rows(db_path)}


# ── ⑦ 删项目：字段定义 / 取值清理，事件历史保留 ─────────────────────────


def test_delete_project_cleans_field_defs_and_values_but_keeps_events(tmp_path):
    world = World(tmp_path)
    try:
        prj = "prj-cf"
        owner = "human-owner"
        world.add_project(prj, name="cf-cleanup", project_key="CFP")
        world.add_member(owner, "owner", project_id=prj)
        world._conn.execute(
            "INSERT INTO field_defs (field_id, project_id, key, label, value_type,"
            " created_at_ms) VALUES ('fld_1111111111111111', ?, 'story_points',"
            " 'story_points', 'integer', 1700000000000)",
            (prj,),
        )
        world._conn.execute(
            "INSERT INTO field_values (field_id, entity_type, entity_id, value_json, value_num)"
            " VALUES ('fld_1111111111111111', 'issue', 'iss-1', '5', 5)"
        )
        world._conn.execute(
            "INSERT INTO field_events (event_id, field_id, entity_type, entity_id, action,"
            " new_value_json, created_at_ms) VALUES ('fev_1111111111111111',"
            " 'fld_1111111111111111', 'issue', 'iss-1', 'set', '5', 1700000000000)"
        )
        world._conn.commit()

        token = world.mint(owner, label="owner")
        world.add_account(owner, kind="human")
        response = world.app.handle(
            "DELETE",
            f"/v1/projects/{prj}",
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            b'{"reason": "\xe6\xb5\x8b\xe8\xaf\x95\xe6\xb8\x85\xe7\x90\x86"}',
        )
        assert response.status == 200, response.payload

        conn = sqlite3.connect(world.db_path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM field_defs").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM field_values").fetchone()[0] == 0
            # append-only 审计历史：与 domain_events / automation_runs 同口径保留
            assert conn.execute("SELECT COUNT(*) FROM field_events").fetchone()[0] == 1
        finally:
            conn.close()
    finally:
        world.close()


# ── ⑧ 不碰既有表 ──────────────────────────────────────────────────────────


def test_migration_068_does_not_touch_existing_tables(tmp_path):
    sql = MIGRATION_068.read_text(encoding="utf-8")
    body = "\n".join(line.split("--", 1)[0] for line in sql.splitlines())
    # 不 ALTER / 不 DROP 任何既有对象；不改 legacy 旧表的形状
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
        "automation_rules",
        "automation_runs",
        "issues",
        "flow_tasks",
        "DELETE FROM",
    ):
        assert forbidden not in body, f"068 不应触碰既有表：{forbidden}"
    # 写入面只有两处：field_defs（legacy 复制）与 schema_flags（一次性标记）
    inserts = set(re.findall(r"INSERT(?:\s+OR\s+\w+)?\s+INTO\s+(\w+)", body, re.IGNORECASE))
    assert inserts == {"field_defs", "schema_flags"}
    # 旧表只读：唯一的 FROM project_field_defs 在复制语句里
    assert body.count("project_field_defs") == 1

    # 全新库自愈后既有表逐列不变（无新列 / 无缺列）
    db_path = str(tmp_path / "untouched.db")
    flow_db.ensure_schema(db_path)
    conn = _connect(db_path)
    try:
        assert "field_defs" not in {row[1] for row in conn.execute('PRAGMA table_info("issues")')}
        assert [r[1] for r in conn.execute('PRAGMA table_info("project_field_defs")')] == [
            "id",
            "project_id",
            "key",
            "type",
            "required",
            "enum_json",
            "created_at_ms",
        ]
    finally:
        conn.close()
