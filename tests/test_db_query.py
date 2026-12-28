"""db_query 只读工具 + 工具纪律软提示单测 · db_query + tool discipline tests.

设计文档 · Design: 工具纪律 (Tool Discipline) (§2.2/§2.3/§3 验收标准)

覆盖 · Coverage:
  - SELECT 返回表格（对齐 sqlite3 -header -column）
  - UPDATE/DELETE/INSERT 等写操作拒绝（写操作请走对应业务工具）
  - 非法库名拒绝 / 库不存在拒绝
  - 多语句拒绝 / 非 SELECT/WITH 开头拒绝
  - 字符串内分号不误判
  - 超时生效（monkeypatch 慢查询 + 短超时）
  - 行数上限生效（>100 行截断）
  - 每次查询经框架 ToolRegistry 统一审计写入 tool_audit（单条，handler 不自写）
  - terminal 软提示：cat/grep/sqlite3 命中不阻断
  - 工具描述引导：terminal 5 条 Do NOT + Reserve；文件工具 Use this instead
  - registry 注册 db_query
"""

from __future__ import annotations

import os
import sqlite3
import time

import pytest

from shepherd.tools import db_query_tool
from shepherd.tools.db_query import (
    _TIMEOUT_SECONDS,
    db_query,
    format_table,
    validate_sql,
)
from shepherd.tools.terminal import _soft_prompt, terminal


@pytest.fixture(autouse=True)
def _isolate_data_dir(tmp_path, monkeypatch):
    """隔离数据目录到临时路径，并创建测试库 · Isolate data dir + seed test DB."""
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("SHEPHERD_DATA_DIR", str(data_dir))
    # SHEPHERD_HOME 仍要隔离：is_framework_db_location 会看实例根（退役的 registry.db 在那里）
    home_dir = tmp_path / "home"
    home_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home_dir))

    conn = sqlite3.connect(data_dir / "flow.db")
    conn.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            score INTEGER
        );
        INSERT INTO users (name, score) VALUES
            ('alice', 10), ('bob', 20), ('carol', 30);
        """
    )
    conn.commit()
    conn.close()
    yield data_dir


# ── 只读强制 · Read-only enforcement ────────────────────────────────


async def test_select_returns_table():
    result = await db_query(
        db="flow", sql="SELECT id, name, score FROM users ORDER BY id"
    )
    assert "id" in result
    assert "name" in result
    assert "alice" in result
    assert "bob" in result
    assert "---" in result  # header separator


async def test_update_rejected():
    result = await db_query(db="flow", sql="UPDATE users SET score = 0")
    assert "写操作请走对应业务工具" in result
    assert "Write operations" in result


async def test_delete_rejected():
    result = await db_query(db="flow", sql="DELETE FROM users")
    assert "写操作请走对应业务工具" in result


async def test_insert_rejected():
    result = await db_query(db="flow", sql="INSERT INTO users (name) VALUES ('x')")
    assert "写操作请走对应业务工具" in result


async def test_drop_rejected():
    result = await db_query(db="flow", sql="DROP TABLE users")
    assert "写操作请走对应业务工具" in result


async def test_with_update_rejected():
    """CTE 前缀的写操作也必须拒绝 · WITH-prefixed write must be rejected."""
    result = await db_query(
        db="flow",
        sql="WITH t AS (SELECT 1) UPDATE users SET score = 0",
    )
    assert "写操作请走对应业务工具" in result


async def test_pragma_table_info_allowed():
    """只读 PRAGMA 放行（契约变更：旧版一律当写操作拒绝）· Read-only PRAGMA allowed."""
    result = await db_query(db="flow", sql="PRAGMA table_info(users)")
    assert "写操作" not in result
    assert "SQL error" not in result
    assert "score" in result
    assert "TEXT" in result


async def test_pragma_readonly_discovery_variants_allowed():
    """index_list / foreign_key_list / table_list 等只读 PRAGMA 放行."""
    for sql in (
        "PRAGMA index_list(users)",
        "PRAGMA foreign_key_list(users)",
        "PRAGMA table_list",
        "PRAGMA main.table_info(users)",
    ):
        result = await db_query(db="flow", sql=sql)
        assert "写操作" not in result, sql
        assert "SQL error" not in result, sql


async def test_write_pragma_rejected():
    """写 / 危险 / 未知 PRAGMA 继续拒绝 · Write/dangerous PRAGMA still rejected."""
    for sql in (
        "PRAGMA journal_mode=WAL",
        "PRAGMA user_version = 1",
        "PRAGMA writable_schema = ON",
        "PRAGMA table_info(users) = 1",
        "PRAGMA unknown_pragma(users)",
    ):
        result = await db_query(db="flow", sql=sql)
        assert "写操作请走对应业务工具" in result, sql
        assert "Write operations" in result, sql


# ── 白名单 · Whitelist ──────────────────────────────────────────────


async def test_invalid_db_rejected():
    result = await db_query(db="users", sql="SELECT * FROM users")
    assert "非法数据库名" in result
    assert "Invalid db name" in result


async def test_db_not_found():
    result = await db_query(db="memory", sql="SELECT * FROM x")
    assert "数据库不存在" in result
    assert "Database not found" in result


# ── registry 别名已移除（#102 M3）· retired registry alias ────────────


async def test_registry_alias_removed_with_dedicated_migration_message():
    """db="registry" 给专属迁移报文（指路 memory），**不是**「库名非法」."""
    result = await db_query(db="registry", sql="SELECT * FROM profile_registry")
    assert "`registry` 入口已移除" in result
    assert "memory.db" in result and "profile_registry" in result
    assert 'db="memory"' in result
    assert "非法数据库名" not in result           # 专属报文，不走笼统白名单拒绝
    assert "白名单 · Whitelist" not in result


async def test_registry_alias_removed_even_when_sql_is_invalid():
    """入口已移除 ⇒ 先给迁移报文（不先报 SQL 校验错，也不先找库文件）."""
    result = await db_query(db="registry", sql="")
    assert "`registry` 入口已移除" in result
    assert "SQL 为空" not in result


def test_registry_is_not_a_whitelist_entry_nor_a_pseudo_alias():
    """白名单 / enum / 描述 / 地图里都没有 registry 入口（**不得保留伪别名**）."""
    from shepherd.tools.db_query import DB_PURPOSES, DB_WHITELIST, db_map_block

    assert "registry" not in DB_WHITELIST
    assert "registry" not in DB_PURPOSES
    prop = db_query_tool["input_schema"]["properties"]["db"]
    assert prop["enum"] == sorted(DB_PURPOSES)
    assert "registry" not in prop["enum"]
    assert "identity/web/registry" not in db_query_tool["description"]
    assert "identity/web/registry" not in prop["description"]
    # 地图里没有 registry 条目、也没有「例外路径」那句（`profile_registry` 不算）
    assert "\n  - `registry`" not in db_map_block()
    assert "registry.db" not in db_map_block()
    # memory 的描述补了派生索引（设计 §5.3）
    assert "profile_registry" in DB_PURPOSES["memory"]
    assert "profile_registry" in db_query_tool["description"]
    assert "profile_registry" in db_map_block()


async def test_memory_holds_profile_registry_and_is_queryable():
    """profile_registry 在 db="memory" 下可查（索引并入 memory.db 的表）."""
    data_dir = os.environ["SHEPHERD_DATA_DIR"]
    conn = sqlite3.connect(os.path.join(data_dir, "memory.db"))
    conn.executescript(
        "CREATE TABLE profile_registry (id TEXT, name TEXT);"
        "INSERT INTO profile_registry VALUES ('alpha', 'Alpha 羊'),"
        " ('beta', 'Beta 羊');"
    )
    conn.commit()
    conn.close()

    result = await db_query(
        db="memory", sql="select id,name from profile_registry order by id"
    )
    assert "alpha" in result and "Alpha 羊" in result
    assert "beta" in result
    assert "SQL error" not in result


# ── data 目录解析 · data dir resolution (#303) ──────────────────────


def test_data_dir_follows_shepherd_home_when_home_overridden(monkeypatch, tmp_path):
    """HOME 被覆盖（cron owner-env）时 data 库仍按 SHEPHERD_HOME 解析 (#303).

    旧实现 ``~/.shepherd/data`` 经 HOME 展开 ⇒ HOME 被改写后全部 db_query
    找不到库、退化成 terminal sqlite3（P0 审批链）。
    """
    from pathlib import Path

    from shepherd.tools.db_query import _db_path

    owner_home = tmp_path / "owner-home"
    owner_home.mkdir()
    monkeypatch.setenv("HOME", str(owner_home))
    monkeypatch.delenv("SHEPHERD_DATA_DIR", raising=False)

    expected = Path(os.environ["SHEPHERD_HOME"]) / "data" / "flow.db"
    assert _db_path("flow") == expected
    assert _db_path("flow") != owner_home / ".shepherd" / "data" / "flow.db"


async def test_flow_query_works_with_overridden_home(monkeypatch, tmp_path):
    """HOME 被覆盖但 SHEPHERD_HOME 正确时，db_query("flow") 仍查真实库."""
    import sqlite3

    owner_home = tmp_path / "owner-home"
    decoy_dir = owner_home / ".shepherd" / "data"
    decoy_dir.mkdir(parents=True)
    real_data = os.path.join(os.environ["SHEPHERD_HOME"], "data")
    os.makedirs(real_data, exist_ok=True)

    for data_dir, marker in ((real_data, "real-home-flow"), (decoy_dir, "decoy-home-flow")):
        conn = sqlite3.connect(os.path.join(str(data_dir), "flow.db"))
        conn.executescript(
            "CREATE TABLE marker (v TEXT);"
            f"INSERT INTO marker VALUES ('{marker}');"
        )
        conn.commit()
        conn.close()

    monkeypatch.setenv("HOME", str(owner_home))
    monkeypatch.delenv("SHEPHERD_DATA_DIR", raising=False)

    result = await db_query(db="flow", sql="SELECT v FROM marker")
    assert "real-home-flow" in result
    assert "decoy-home-flow" not in result


def test_shepherd_data_dir_override_still_wins(monkeypatch, tmp_path):
    """显式 SHEPHERD_DATA_DIR 覆盖优先于 SHEPHERD_HOME 推导."""
    from shepherd.tools.db_query import _db_path

    override = tmp_path / "explicit-data"
    override.mkdir()
    monkeypatch.setenv("SHEPHERD_DATA_DIR", str(override))
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "some-home"))

    assert _db_path("flow") == override / "flow.db"
    assert _db_path("runtime") == override / "runtime.db"
    assert _db_path("memory") == override / "memory.db"
    assert _db_path("audit") == override / "audit.db"


async def test_memory_needs_no_data_dir_when_home_overridden(monkeypatch, tmp_path):
    """memory 与 flow 同一出口：HOME 被覆盖时走 SHEPHERD_HOME/data，不回退 HOME."""
    import sqlite3
    from pathlib import Path

    owner_home = tmp_path / "owner-home"
    decoy = owner_home / ".shepherd" / "data" / "memory.db"
    decoy.parent.mkdir(parents=True)
    real = Path(os.environ["SHEPHERD_HOME"]) / "data" / "memory.db"
    real.parent.mkdir(parents=True, exist_ok=True)

    for path, marker in ((real, "real-memory"), (decoy, "decoy-memory")):
        conn = sqlite3.connect(str(path))
        conn.executescript(
            "CREATE TABLE profile_registry (name TEXT);"
            f"INSERT INTO profile_registry VALUES ('{marker}');"
        )
        conn.commit()
        conn.close()

    monkeypatch.setenv("HOME", str(owner_home))
    monkeypatch.delenv("SHEPHERD_DATA_DIR", raising=False)

    result = await db_query(db="memory", sql="SELECT name FROM profile_registry")
    assert "real-memory" in result
    assert "decoy-memory" not in result


# ── 安全 · Safety ───────────────────────────────────────────────────


async def test_multi_statement_rejected():
    result = await db_query(
        db="flow", sql="SELECT * FROM users; SELECT * FROM users"
    )
    assert "仅支持单条语句" in result
    assert "Multiple statements" in result


async def test_non_select_rejected():
    result = await db_query(db="flow", sql="EXPLAIN SELECT * FROM users")
    assert "仅支持只读查询" in result


async def test_empty_sql_rejected():
    result = await db_query(db="flow", sql="   ")
    assert "SQL 为空" in result


async def test_semicolon_inside_string_ok():
    """字符串字面量内的分号不误判 · Semicolon inside string literal is fine."""
    result = await db_query(db="flow", sql="SELECT 'a;b' AS s")
    assert "仅支持单条语句" not in result
    assert "a;b" in result


async def test_quoted_keyword_in_string_ok():
    """字符串字面量内的写关键字不误判 · Write keyword inside string is fine."""
    assert validate_sql("SELECT 'UPDATE' AS w") is None


# ── 上限与超时 · Caps & timeout ─────────────────────────────────────


async def test_row_cap_truncates():
    # 准备 150 行数据 · Seed 150 rows
    conn = sqlite3.connect(os.path.join(os.environ["SHEPHERD_DATA_DIR"], "flow.db"))
    conn.executemany(
        "INSERT INTO users (name, score) VALUES (?, ?)",
        [(f"u{i}", i) for i in range(150)],
    )
    conn.commit()
    conn.close()

    result = await db_query(db="flow", sql="SELECT * FROM users ORDER BY id")
    assert "结果截断" in result
    assert "truncated" in result
    # 上限行数仍可见 · Cap rows still present (id 1-100, last is u96)
    assert "u96" in result
    assert "u97" not in result  # 超出 100 行被截断


async def test_timeout_enforced(monkeypatch):
    """慢查询在超时后放弃 · Slow query aborts after timeout."""
    import shepherd.tools.db_query as mod

    def slow_query(db_file, sql):
        time.sleep(2)
        return [], [], False

    monkeypatch.setattr(mod, "_run_query_sync", slow_query)
    monkeypatch.setattr(mod, "_TIMEOUT_SECONDS", 0.1)
    result = await db_query(db="flow", sql="SELECT 1")
    assert "超时" in result
    assert "timed out" in result


# ── 审计 · Audit ────────────────────────────────────────────────────


async def test_audit_single_write_via_registry(tmp_path):
    """去重后：审计由框架统一写（ToolRegistry → AuditLogger），handler 不自写。

    经 registry.execute 执行 db_query 应恰好写一条 tool_audit（params/
    duration/result_preview 均由框架记录）——不存在同 SQL 双条冗余。
    Auditing is handled by the framework registry (single row, no self-write).
    """
    from shepherd.security.audit import AuditLogger
    from shepherd.tools.registry import ToolRegistry

    audit_file = tmp_path / "audit-single" / "audit.db"
    audit_file.parent.mkdir(parents=True, exist_ok=True)

    registry = ToolRegistry()
    registry.register(db_query_tool)
    registry.set_audit_logger(AuditLogger(str(audit_file)))
    registry.set_session_id("sess-dbq")

    result = await registry.execute(
        "db_query", {"db": "flow", "sql": "SELECT id, name FROM users"}
    )
    assert "alice" in result  # 查询真实执行 · query actually ran

    conn = sqlite3.connect(str(audit_file))
    rows = conn.execute(
        "SELECT tool_name, params_json, approved FROM tool_audit "
        "WHERE tool_name = 'db_query' ORDER BY id"
    ).fetchall()
    conn.close()

    assert len(rows) == 1          # 单条：框架统一审计 · single framework audit row
    assert rows[0][0] == "db_query"
    assert "flow" in rows[0][1]    # db 参数
    assert "users" in rows[0][1]   # sql 参数
    assert rows[0][2] == 1         # approved


# ── 表格格式 · Table format ─────────────────────────────────────────


def test_format_table_column_style():
    out = format_table(
        ["id", "name"], [(1, "alice"), (2, "bob")], truncated=False
    )
    lines = out.split("\n")
    assert lines[0].startswith("id")
    assert lines[1].startswith("--")
    assert "alice" in lines[2]
    assert "bob" in lines[3]


def test_format_table_truncated_flag():
    out = format_table(["x"], [(1,)], truncated=True)
    assert "结果截断" in out


def test_format_table_no_columns():
    out = format_table([], [], truncated=False)
    assert "无结果" in out


# ── DDL 可读性与输出边界 · DDL readability + output bounds ──────────


async def test_ddl_not_silently_clipped():
    """SELECT sql FROM sqlite_master 完整可读（不因 80 字符无提示截断）."""
    conn = sqlite3.connect(os.path.join(os.environ["SHEPHERD_DATA_DIR"], "flow.db"))
    conn.execute(
        "CREATE TABLE wide_table ("
        + ", ".join(f"column_{i:02d} TEXT" for i in range(12))
        + ", tail_marker TEXT)"
    )
    conn.commit()
    conn.close()

    result = await db_query(
        db="flow",
        sql="SELECT sql FROM sqlite_master WHERE type='table' AND name='wide_table'",
    )
    assert len(result) < 8000
    assert "column_11 TEXT" in result
    assert "tail_marker" in result
    assert "…(+" not in result


async def test_max_col_width_clips_with_visible_marker():
    conn = sqlite3.connect(os.path.join(os.environ["SHEPHERD_DATA_DIR"], "flow.db"))
    conn.execute(
        "CREATE TABLE wide_table ("
        + ", ".join(f"column_{i:02d} TEXT" for i in range(12))
        + ", tail_marker TEXT)"
    )
    conn.commit()
    conn.close()

    result = await db_query(
        db="flow",
        sql="SELECT sql FROM sqlite_master WHERE type='table' AND name='wide_table'",
        max_col_width=40,
    )
    assert "…(+" in result
    assert "chars)" in result
    assert "tail_marker" not in result  # 截断可见，不再是静默削尾


def test_format_table_max_col_width_marker_reports_omitted_count():
    out = format_table(["v"], [("x" * 50,)], truncated=False, max_col_width=20)
    assert "…(+30 chars)" in out


def test_total_output_cap_stays_bounded_with_marker():
    out = format_table(["v"], [("x" * 20000,)], truncated=False)
    assert len(out) < 8000 + 200
    assert "输出截断" in out
    assert "output truncated" in out
    assert "chars omitted" in out


# ── terminal 软提示 · Soft prompts (non-blocking) ──────────────────


def test_soft_prompt_read_patterns():
    assert _soft_prompt("cat /tmp/a")[0].startswith("[提示]")
    assert "read_file" in _soft_prompt("head -5 /tmp/a")[0]
    assert "search_files" in _soft_prompt("grep foo /tmp/a")[0]
    assert "search_files" in _soft_prompt("ls -la")[0]


def test_soft_prompt_write_patterns():
    assert "write_file" in _soft_prompt("echo x > /tmp/a")[0]
    assert "patch" in _soft_prompt("sed -i 's/a/b/' /tmp/a")[0]
    assert "write_file" in _soft_prompt("mv /tmp/a /tmp/b")[0]


def test_soft_prompt_sqlite_pattern():
    prompt = _soft_prompt("sqlite3 ~/.shepherd/data/flow.db 'SELECT 1'")[0]
    assert "db_query" in prompt
    assert "registry" not in prompt            # 裸名列表里没有退役别名（#102 M3）


def test_soft_prompt_clean_command_no_hint():
    # 无文件/数据库操作 → 无提示 · Clean shell commands get no hint
    assert _soft_prompt("echo hello") == []
    assert _soft_prompt("git status") == []
    assert _soft_prompt("python3 -m pytest") == []


async def test_terminal_execution_not_blocked_with_hint():
    """软提示不阻断执行 · Soft prompt never blocks execution."""
    result = await terminal["handler"](command="cat /etc/hostname")
    assert "[提示]" in result
    # 命令真实执行了（提示前有主机名输出）· Command actually ran
    first_line = result.split("\n")[0].strip()
    assert first_line and first_line != ""


async def test_terminal_clean_execution_no_hint():
    result = await terminal["handler"](command="echo hello")
    assert "hello" in result
    assert "[提示]" not in result


# ── 描述引导 · Description guidance (schema-level) ─────────────────


def test_terminal_description_has_do_not_guidance():
    desc = terminal["description"]
    assert desc.count("Do NOT use") == 5
    assert "Reserve terminal for" in desc
    assert "read_file" in desc
    assert "search_files" in desc
    assert "patch" in desc
    assert "write_file" in desc


def test_file_tool_descriptions_have_use_instead():
    from shepherd.tools.read_file import read_file

    assert "Use this instead of cat/head/tail" in read_file["description"]

    from shepherd.tools.search_tool import search_files_tool

    assert "Use this instead of grep/rg/find" in search_files_tool["description"]

    from shepherd.tools.write_file import write_file

    assert "Use this instead of echo/cat heredoc" in write_file["description"]

    from shepherd.tools.patch_tool import patch_tool

    assert "Use this instead of sed/awk" in patch_tool["description"]


# ── registry 注册 · Registry registration ──────────────────────────


def test_registry_registers_db_query():
    from shepherd.core.loop import _build_registry

    registry = _build_registry()
    names = {s["name"] for s in registry.get_schemas()}
    assert "db_query" in names
    assert db_query_tool["name"] == "db_query"
    assert db_query_tool["input_schema"]["properties"]["db"]["enum"] == [
        "audit", "flow", "identity", "memory", "runtime", "web",
    ]


# ── 白名单：identity / web（#214）＋ 裸名边界 ─────────────────────────


def test_whitelist_covers_identity_and_web_from_single_source():
    """白名单 / schema enum / 描述 / 上下文地图都派生自 DB_PURPOSES（唯一真源）."""
    from shepherd.tools.db_query import DB_PURPOSES, DB_WHITELIST

    assert {"identity", "web"} <= DB_WHITELIST
    assert DB_WHITELIST == set(DB_PURPOSES)
    prop = db_query_tool["input_schema"]["properties"]["db"]
    assert prop["enum"] == sorted(DB_PURPOSES)
    assert set(prop["enum"]) == DB_WHITELIST
    for name in DB_WHITELIST:
        assert name in db_query_tool["description"], name
        assert name in prop["description"], name
    assert "never a path" in db_query_tool["description"]
    assert "不接受路径" in prop["description"]


def test_identity_and_web_resolve_to_data_dir(monkeypatch, tmp_path):
    """identity / web 与 flow 等同一出口：SHEPHERD_DATA_DIR 优先、get_data_dir() 回落."""
    from shepherd.tools.db_query import _db_path

    data = tmp_path / "explicit-data"
    data.mkdir()
    monkeypatch.setenv("SHEPHERD_DATA_DIR", str(data))
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "some-home"))
    for name in ("identity", "web"):
        assert _db_path(name) == data / f"{name}.db"

    monkeypatch.delenv("SHEPHERD_DATA_DIR", raising=False)
    for name in ("identity", "web"):
        assert _db_path(name) == tmp_path / "some-home" / "data" / f"{name}.db"
    # 不再有例外库：registry 的 $SHEPHERD_HOME/registry.db 特判已随别名一起移除
    assert _db_path("memory") == tmp_path / "some-home" / "data" / "memory.db"


async def test_identity_and_web_are_queryable():
    """identity.db / web.db 走 db_query 真能读到（#214 的因果链第一环）."""
    data_dir = os.environ["SHEPHERD_DATA_DIR"]
    for name in ("identity", "web"):
        conn = sqlite3.connect(os.path.join(data_dir, f"{name}.db"))
        conn.executescript(
            f"CREATE TABLE marker_{name} (v TEXT);"
            f"INSERT INTO marker_{name} VALUES ('ok-{name}');"
        )
        conn.commit()
        conn.close()

        result = await db_query(db=name, sql=f"SELECT v FROM marker_{name}")
        assert f"ok-{name}" in result, result


def test_db_name_for_path_maps_only_framework_locations(monkeypatch, tmp_path):
    """路径 → 裸名只认「白名单名 + 父目录就是该库的数据目录」——别处的同名库不猜."""
    from pathlib import Path

    from shepherd.tools.db_query import db_name_for_path

    data = Path(os.environ["SHEPHERD_DATA_DIR"])
    home = Path(os.environ["SHEPHERD_HOME"])
    assert db_name_for_path(data / "audit.db") == "audit"
    assert db_name_for_path(data / "identity.db") == "identity"
    assert db_name_for_path(data / "web.db") == "web"
    assert db_name_for_path(data / "memory.db") == "memory"

    elsewhere = tmp_path / "project"
    elsewhere.mkdir()
    assert db_name_for_path(elsewhere / "flow.db") is None     # 同名但不在数据目录
    assert db_name_for_path(data / "notify.db") is None        # 非白名单库
    assert db_name_for_path(data / "flow.txt") is None         # 非库文件
    assert db_name_for_path(home / "registry.db") is None      # 已退役别名：不再映射成裸名
    assert db_name_for_path(data / "registry.db") is None      # 也不在数据目录白名单里


def test_is_framework_db_location_covers_data_dir_and_home():
    from pathlib import Path

    from shepherd.tools.db_query import is_framework_db_location

    data = Path(os.environ["SHEPHERD_DATA_DIR"])
    home = Path(os.environ["SHEPHERD_HOME"])
    assert is_framework_db_location(data / "notify.db")
    assert is_framework_db_location(data / "sub" / "x.db")
    # 退役的 registry.db 仍在实例根下 ⇒ 依旧是受保护位置（无只读入口，也不教直连）
    assert is_framework_db_location(home / "registry.db")
    assert not is_framework_db_location(Path("/tmp") / "elsewhere.db")


def test_read_file_guidance_for_retired_registry_db_no_longer_maps_to_db_query():
    """read_file 的框架库映射走 db_name_for_path ⇒ registry.db 不再给 db="registry" 指路."""
    from pathlib import Path

    from shepherd.tools.read_file import _db_next_steps

    home = Path(os.environ["SHEPHERD_HOME"])
    steps = _db_next_steps(str(home / "registry.db"), home / "registry.db")
    joined = "\n".join(steps)
    assert 'db_query(db="registry"' not in joined
    assert "不在 db_query 白名单" in joined
    assert "profile_registry" not in joined  # 不再教模型去查退役库


async def test_invalid_db_name_path_hint_suggests_bare_name():
    """#282 defect 2：传路径 ⇒ 报错告诉调用方该用哪个裸名（而不是只回白名单）."""
    data_dir = os.environ["SHEPHERD_DATA_DIR"]
    result = await db_query(db=os.path.join(data_dir, "audit.db"), sql="SELECT 1")
    assert "非法数据库名" in result
    assert 'db="audit"' in result
    assert "看起来像路径" in result


async def test_invalid_db_name_unknown_path_says_bare_names_only():
    result = await db_query(db="/tmp/whatever/other.db", sql="SELECT 1")
    assert "非法数据库名" in result
    assert 'db="other"' not in result
    assert "只接受白名单裸名，不接受路径" in result


async def test_invalid_db_name_non_path_has_no_path_hint():
    result = await db_query(db="users", sql="SELECT 1")
    assert "非法数据库名" in result
    assert "看起来像路径" not in result
    assert "不接受路径" not in result


# ── 只读完整性自检 PRAGMA（#282 defect 5）────────────────────────────


async def test_pragma_integrity_checks_allowed():
    """integrity_check / quick_check / foreign_key_check 是只读自检 ⇒ 放行."""
    for sql in (
        "PRAGMA integrity_check",
        "PRAGMA quick_check",
        "PRAGMA foreign_key_check",
    ):
        result = await db_query(db="flow", sql=sql)
        assert "写操作" not in result, sql
        assert "SQL error" not in result, sql
    result = await db_query(db="flow", sql="PRAGMA integrity_check")
    assert "ok" in result.lower()


async def test_write_form_of_integrity_check_still_rejected():
    """赋值形态仍是写 PRAGMA（白名单放宽到自检、不放宽到写）."""
    result = await db_query(db="flow", sql="PRAGMA writable_schema = ON")
    assert "写操作请走对应业务工具" in result


# ── Zone 2 数据库地图（#282 defect 4）──────────────────────────────


def test_db_map_block_lists_names_purposes_and_rules():
    from shepherd.tools.db_query import DB_PURPOSES, db_map_block

    block = db_map_block()
    assert "数据库地图 · DB map" in block
    assert os.environ["SHEPHERD_DATA_DIR"] in block
    assert 'db_query(db="<裸名>"' in block
    assert "不接受路径" in block
    assert "保护目录" in block and "审批卡" in block
    for name, purpose in DB_PURPOSES.items():
        assert f"`{name}`" in block, name
        assert purpose in block, name
    # 退役别名不再出现在地图里（也没有「例外路径」那句）
    assert "\n  - `registry`" not in block
    assert "registry.db" not in block
    assert "例外" not in block


# ── 拒绝路径上的 sqlite 软提示（#282 defect 3）───────────────────────


def test_refusal_hints_sqlite_point_to_db_query_bare_name():
    from shepherd.tools.terminal import _refusal_hints

    hints = _refusal_hints('sqlite3 ~/.shepherd/data/flow.db "SELECT 1"')
    assert hints and 'db_query(db="<裸名>"' in hints[0]
    assert "不接受路径" in hints[0]
    assert all(n in hints[0] for n in ("flow", "identity", "web"))
    assert "registry" not in hints[0]          # 退役别名不再列在裸名里（#102 M3）
    # 非 sqlite 命令沿用一般软提示（无命中则空）
    assert _refusal_hints("echo hello") == []
    assert "read_file" in _refusal_hints("cat /tmp/a")[0]


async def test_blocked_sqlite_probe_carries_db_query_hint(tmp_path, monkeypatch):
    """被 SelfGuard 拦下的 sqlite 命令也要带「用 db_query(db=…)」那句（不再只有「无权修改」）."""
    home = tmp_path / "shepherd-home-guard"
    (home / "data").mkdir(parents=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    db_file = home / "data" / "flow.db"
    sqlite3.connect(str(db_file)).close()

    out = await terminal["handler"](command=f'sqlite3 "{db_file}" "DELETE FROM users"')

    assert "SelfGuard 拦截" in out
    assert 'db_query(db="<裸名>"' in out
    assert "不接受路径" in out


# ── SQL 错误附带 schema 提示（#308）────────────────────────────────


def _seed_secret_db(data_dir):
    """另一个白名单库（memory）里放一张表 —— 用于证明提示不跨库泄露."""
    conn = sqlite3.connect(data_dir / "memory.db")
    conn.executescript("CREATE TABLE secret_markers (token TEXT);")
    conn.commit()
    conn.close()


def _add_issues_table(data_dir):
    """模仿生产 flow：issues(id, issue_key) —— 用「列名 guess 错」验证 did-you-mean."""
    conn = sqlite3.connect(data_dir / "flow.db")
    conn.executescript(
        "CREATE TABLE issues (id INTEGER PRIMARY KEY, issue_key TEXT, title TEXT);"
    )
    conn.commit()
    conn.close()


async def test_no_such_table_error_carries_table_list(_isolate_data_dir):
    """no such table ⇒ 原错误保留 + 真实表列表（来自 sqlite_master）."""
    _seed_secret_db(_isolate_data_dir)
    result = await db_query(db="flow", sql="SELECT * FROM stories")

    assert "no such table: stories" in result
    assert "SQL 执行失败 · SQL error:" in result
    assert "schema 提示 · Schema hint (db=flow)" in result
    assert "users" in result
    assert "PRAGMA table_info" in result
    assert "secret_markers" not in result          # 不泄露其他库的表
    assert "<table>" in result                      # 提示里给的是占位符，不是路径


async def test_no_such_table_suggests_closest_table_with_columns(_isolate_data_dir):
    """表名接近既存表 ⇒ 「最近似表」+ 它的列."""
    _add_issues_table(_isolate_data_dir)
    result = await db_query(db="flow", sql="SELECT * FROM issue")

    assert "no such table: issue" in result
    assert "最近似表 · Closest table: issues" in result
    assert "issue_key" in result
    assert "title" in result


async def test_no_such_column_error_carries_columns_of_referenced_table(
    _isolate_data_dir,
):
    """no such column ⇒ 语句引用的表的真实列 + did-you-mean."""
    _add_issues_table(_isolate_data_dir)
    result = await db_query(db="flow", sql="SELECT key FROM issues")

    assert "no such column: key" in result
    assert "schema 提示 · Schema hint (db=flow)" in result
    assert "表 issues 的列 · columns of issues" in result
    assert "issue_key" in result
    assert "title" in result
    assert "did you mean: issue_key" in result


async def test_no_such_column_with_unknown_table_lists_tables(_isolate_data_dir):
    """列错但表也不存在 ⇒ 退化为表列表（不编造列）."""
    result = await db_query(db="flow", sql="SELECT nope FROM ghost_table")

    # SQLite 先报 no such table ⇒ 表列表
    assert "no such table: ghost_table" in result
    assert "可用表 · Tables" in result
    assert "users" in result


async def test_normal_query_has_no_schema_hint(_isolate_data_dir):
    """成功路径逐字不变：正常查询不带任何 schema 提示."""
    result = await db_query(db="flow", sql="SELECT id, name FROM users ORDER BY id")

    assert "alice" in result
    assert "schema 提示" not in result
    assert "SQL error" not in result


async def test_non_schema_sql_error_stays_unchanged(_isolate_data_dir):
    """非 no such table/column 的 SQL 错误：只保留原错误（不加 schema 提示）."""
    result = await db_query(db="flow", sql="SELECT id FROM users WHERE")

    assert result.startswith("❌ SQL 执行失败 · SQL error:")
    assert "schema 提示" not in result


async def test_schema_hint_is_capped(_isolate_data_dir, monkeypatch):
    """超大 schema ⇒ 表列表与总长度都有上限（提示截断可见）."""
    import shepherd.tools.db_query as mod

    conn = sqlite3.connect(_isolate_data_dir / "flow.db")
    conn.executescript(
        "\n".join(f"CREATE TABLE t{i} (a TEXT, b TEXT, c TEXT);" for i in range(8))
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(mod, "_SCHEMA_HINT_MAX_TABLES", 3)
    result = await db_query(db="flow", sql="SELECT * FROM missing_tbl")
    assert "(+6 more)" in result

    monkeypatch.setattr(mod, "_SCHEMA_HINT_MAX_CHARS", 60)
    result = await db_query(db="flow", sql="SELECT * FROM missing_tbl")
    assert "提示截断 · hint truncated" in result
    assert len(result) < 400


async def test_schema_hint_reports_column_host_table(_isolate_data_dir):
    """no such column ⇒ 先给语句引用的表的列；无表引用时指出该列真正存在于哪张表."""
    _add_issues_table(_isolate_data_dir)
    result = await db_query(db="flow", sql="SELECT issue_key FROM users")

    assert "no such column: issue_key" in result
    assert "表 users 的列 · columns of users" in result
    assert "name" in result and "score" in result

    bare = await db_query(db="flow", sql="SELECT issue_key")
    assert "no such column: issue_key" in bare
    assert "column found in: issues" in bare
