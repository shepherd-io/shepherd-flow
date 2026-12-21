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
    # registry 在 SHEPHERD_HOME 根下（与 registry.py 默认路径一致）→ 一并隔离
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
    result = await db_query(db="registry", sql="SELECT * FROM x")
    assert "数据库不存在" in result
    assert "Database not found" in result


# ── registry 路径语义 · registry path resolution ────────────────────


async def test_registry_resolves_to_shepherd_home_not_data_dir():
    """db=registry 打开 $SHEPHERD_HOME/registry.db，而不是 data/registry.db 诱饵."""
    from pathlib import Path

    home = Path(os.environ["SHEPHERD_HOME"])
    decoy = Path(os.environ["SHEPHERD_DATA_DIR"]) / "registry.db"
    for path, marker in ((home / "registry.db", "real-registry"), (decoy, "decoy-registry")):
        conn = sqlite3.connect(str(path))
        conn.executescript(
            "CREATE TABLE profile_registry (id TEXT);"
            f"INSERT INTO profile_registry VALUES ('{marker}');"
        )
        conn.commit()
        conn.close()

    result = await db_query(db="registry", sql="SELECT id FROM profile_registry")
    assert "real-registry" in result
    assert "decoy-registry" not in result


async def test_registry_missing_reports_shepherd_home_path():
    """registry 不存在时，报错路径是 $SHEPHERD_HOME/registry.db（不因 data/ 诱饵误判）."""
    from pathlib import Path

    decoy = Path(os.environ["SHEPHERD_DATA_DIR"]) / "registry.db"
    decoy.write_bytes(b"")  # 生产实例存在同名 0 字节诱饵 · stale 0-byte decoy

    result = await db_query(db="registry", sql="SELECT 1")
    assert "数据库不存在" in result
    expected = Path(os.environ["SHEPHERD_HOME"]) / "registry.db"
    assert str(expected) in result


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


async def test_registry_needs_no_data_dir_when_home_overridden(monkeypatch, tmp_path):
    """registry 不走 data 目录、也不回退 HOME：始终 $SHEPHERD_HOME/registry.db."""
    import sqlite3
    from pathlib import Path

    owner_home = tmp_path / "owner-home"
    decoy = owner_home / ".shepherd" / "registry.db"
    decoy.parent.mkdir(parents=True)
    real = Path(os.environ["SHEPHERD_HOME"]) / "registry.db"

    for path, marker in ((real, "real-registry"), (decoy, "decoy-registry")):
        conn = sqlite3.connect(str(path))
        conn.executescript(
            "CREATE TABLE marker (v TEXT);"
            f"INSERT INTO marker VALUES ('{marker}');"
        )
        conn.commit()
        conn.close()

    monkeypatch.setenv("HOME", str(owner_home))
    monkeypatch.delenv("SHEPHERD_DATA_DIR", raising=False)

    result = await db_query(db="registry", sql="SELECT v FROM marker")
    assert "real-registry" in result
    assert "decoy-registry" not in result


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
        "audit", "flow", "memory", "registry", "runtime",
    ]
