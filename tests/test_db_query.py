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


async def test_pragma_rejected():
    result = await db_query(db="flow", sql="PRAGMA table_info(users)")
    assert "写操作请走对应业务工具" in result


# ── 白名单 · Whitelist ──────────────────────────────────────────────


async def test_invalid_db_rejected():
    result = await db_query(db="users", sql="SELECT * FROM users")
    assert "非法数据库名" in result
    assert "Invalid db name" in result


async def test_db_not_found():
    result = await db_query(db="registry", sql="SELECT * FROM x")
    assert "数据库不存在" in result
    assert "Database not found" in result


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
