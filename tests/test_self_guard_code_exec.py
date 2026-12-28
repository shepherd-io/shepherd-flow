"""code-exec 只读证明 · Read-only proof for inline code execution（v4.0）.

设计文档 · Design: docs/security/self-guard.md §4.5

判据 · Contract:
  - **形态同源同判** —— 同一段源码用 ``-c`` / heredoc / ``echo … | python3 -`` 写，
    判定必须一致（旧判据 heredoc 完全不识别 ⇒ 换个写法就绕过）。
  - **只有能完整证明只读才放行**（只读连接 + 常量只读 SQL）；证明不了 ⇒ ``unknown``
    ⇒ 逐字沿用旧判据（fail-closed）。
  - **放行必留痕** —— 命中保护范围的只读查询写一行 ``self_guard_events``；
    未命中保护范围的只读**不留痕**（不制造审计噪音）。

断言全部是**不变式**（同源同判 / 证明不了必须拦 / 不留噪音），不冻结具体文案。
"""

from __future__ import annotations

import os
import shlex

import pytest

from shepherd.locales import LocaleManager
from shepherd.paths import get_framework_root
from shepherd.security.self_guard import (
    _code_exec_single_unit,
    _command_summary,
    _extract_code_exec_source,
    check_command,
    classify_code_exec,
    list_events,
    set_session,
)

FRAMEWORK_SRC = os.path.join(get_framework_root(), "src")


@pytest.fixture(autouse=True)
def _isolate_self_guard(tmp_path, monkeypatch):
    """隔离保护目录 / 审计库 / 身份，重置会话上下文（与 test_self_guard 同口径）。"""
    protected = str(tmp_path / "protected")
    monkeypatch.setenv(
        "SHEPHERD_SELFGUARD_PROTECTED_DIRS", f"{protected}:{FRAMEWORK_SRC}"
    )
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit-test" / "audit.db"))
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")          # standard（无任何特权）
    monkeypatch.delenv("SHEPHERD_LANGUAGE", raising=False)
    set_session("", "")


# ── 源码构造 · Source builders ───────────────────────────────────────────────


def _read_sql(db: str, stmt: str = "SELECT * FROM self_guard_events") -> str:
    """只读查询源码（只读 URI + 常量只读 SQL）· Read-only query source."""
    return (
        "import sqlite3\n"
        f'conn = sqlite3.connect("file:{db}?mode=ro", uri=True)\n'
        f'rows = conn.execute("{stmt}").fetchall()\n'
        "print(rows)"
    )


def _write_sql(db: str, stmt: str) -> str:
    """写 SQL 源码（同样用只读 URI —— 写意图不该靠 URI 就洗白）."""
    return (
        "import sqlite3\n"
        f'conn = sqlite3.connect("file:{db}?mode=ro", uri=True)\n'
        f'conn.execute("{stmt}")'
    )


def _forms(code: str) -> dict[str, str]:
    """同一段源码的三种 shell 写法 · The same source in three shell spellings."""
    return {
        "-c": f"python3 -c '{code}'",
        "heredoc": f"python3 - <<'PY'\n{code}\nPY",
        "echo|python3 -": f"echo '{code}' | python3 -",
    }


# ── A. 形态识别：统一取源 · Form recognition ────────────────────────────────


def test_extract_source_forms_are_unified(tmp_path):
    """``-c`` / heredoc（含 ``<<-``）/ 管道字面量取到**同一份**源码。"""
    code = _read_sql("/tmp/x.db")
    seen = {}
    for form, cmd in _forms(code).items():
        source, extracted_form = _extract_code_exec_source(cmd)
        assert source.strip() == code.strip(), f"{form} 没取到源码"
        seen[form] = extracted_form
    assert seen["-c"] == "c"
    assert seen["heredoc"] == "heredoc"
    assert seen["echo|python3 -"] == "stdin"

    for cmd in (f"python3 <<'PY'\n{code}\nPY", f"python3 - <<-PY\n{code}\nPY"):
        source, form = _extract_code_exec_source(cmd)
        assert source.strip() == code.strip() and form == "heredoc", cmd

    source, form = _extract_code_exec_source(f"printf '%s' '{code}' | python3 -")
    assert source.strip() == code.strip() and form == "stdin"


def test_interpreter_as_argument_is_not_code_exec():
    """解释器出现在**参数位**不算代码执行（``pgrep -af python`` 是只读）."""
    for cmd in ("pgrep -af python", "echo sqlite3 audit.db", "grep python3 -c notes.txt"):
        assert _extract_code_exec_source(cmd) == ("", ""), cmd


@pytest.mark.parametrize(
    "cmd,expected_form,expected_source",
    [
        ("python3 -I -c 'print(1)'", "c", "print(1)"),
        ("python3 -u -c 'print(1)'", "c", "print(1)"),
        ("python3 -X utf8 -c 'print(1)'", "c", "print(1)"),
        ("python3 -W ignore -c 'print(1)'", "c", "print(1)"),
        ("python3 -c'print(1)'", "c", "print(1)"),
        ("python3 -c", "c", ""),
        ("perl -e 'print 1'", "e", "print 1"),
        ("perl -e'print 1'", "e", "print 1"),
        ("perl -pe 'print 1'", "e", "print 1"),
        ("perl -c script.pl", "script", ""),
        ("perl -MEncode -e 'print 1'", "e", "print 1"),
    ],
)
def test_interpreter_options_do_not_swallow_the_source(cmd, expected_form, expected_source):
    """解释器选项解析：开关选项不得吞掉后面的源码选项，``-c FILE`` 不得把文件名当程序."""
    source, form = _extract_code_exec_source(cmd)
    assert form == expected_form, cmd
    assert source == expected_source, cmd


@pytest.mark.parametrize(
    "cmd_tmpl",
    [
        "python3 -m json.tool {p}/data.json",
        "python3 - < {p}/script.py",
        "python3 {p}/script.py",
        "perl -c {p}/s.pl",
        "perl -e 'print 1' && perl {p}/s.pl",
    ],
)
def test_source_less_code_exec_is_recognised_but_unproven(tmp_path, cmd_tmpl):
    """``-m`` / ``- < file`` / 脚本文件：**识别为代码执行**，但取不到源码 ⇒ unknown."""
    cmd = cmd_tmpl.format(p=str(tmp_path / "protected"))
    source, form = _extract_code_exec_source(cmd)
    assert form, f"必须识别为 code-exec: {cmd}"
    assert source == "", f"不得读文件内容当源码: {cmd}"
    assert classify_code_exec(source) == "unknown"


# ── E.1 只读查询：命中保护范围 ⇒ 放行 + 留痕 · Read-only pass with trace ────


@pytest.mark.parametrize("form", ["-c", "heredoc", "echo|python3 -"])
@pytest.mark.parametrize(
    "stmt", ["SELECT * FROM self_guard_events", "PRAGMA quick_check"]
)
def test_read_only_query_on_protected_db_passes_with_audit(tmp_path, form, stmt):
    """只读查询命中保护范围 ⇒ ``blocked=False`` ＋ ``allow`` ＋ 审计 reason."""
    protected = str(tmp_path / "protected")
    cmd = _forms(_read_sql(f"{protected}/audit.db", stmt))[form]

    assert classify_code_exec(_read_sql(f"{protected}/audit.db", stmt)) == "read"

    r = check_command(cmd)
    assert r.blocked is False, r.reason
    assert r.decision == "allow"
    assert r.category == "self_modify", "必须有 category ⇒ 才会落审计行"
    assert "ro URI" in r.reason, "放行理由要说清依据（只读 URI）"
    assert stmt.split()[0] in r.reason, "放行理由要点名 SQL 动词"
    assert r.mode == "production" and r.operator == "alice"

    events = list_events(limit=5)
    assert events, "放行必须留痕"
    allow_rows = [e for e in events if e["tool_name"] == "terminal" and e["decision"] == "allow"]
    assert allow_rows, events
    assert any("ro URI" in (e["reason"] or "") for e in allow_rows)


@pytest.mark.parametrize("form", ["-c", "heredoc", "echo|python3 -"])
def test_read_only_query_outside_protected_scope_is_silent(tmp_path, form):
    """未命中保护范围的只读 ⇒ 普通放行，**不产生审计噪音**（category 空）. """
    cmd = _forms(_read_sql(str(tmp_path / "unprotected" / "audit.db")))[form]
    r = check_command(cmd)
    assert r.blocked is False
    assert r.category == "", "普通只读不该写审计行"
    assert not [e for e in list_events(limit=5) if e["decision"] == "allow"]


def test_command_summary_keeps_head_and_tail():
    """命令摘要 ≤120 字符，保留开头与结尾（审计靠它回溯，不能只留前半段）."""
    command = "python3 -c '" + "x" * 400 + "' tail-marker"
    summary = _command_summary(command)
    assert len(summary) <= 120
    assert summary.startswith("python3 -c")
    assert summary.endswith("tail-marker")


# ── E.2 写 SQL：命中保护范围 ⇒ 必须非 None · Writes stay blocked ───────────


@pytest.mark.parametrize("form", ["-c", "heredoc"])
@pytest.mark.parametrize(
    "stmt",
    [
        "INSERT INTO self_guard_events (tool_name) VALUES ('x')",
        "UPDATE self_guard_events SET decision = 'allow'",
        "DELETE FROM self_guard_events",
        "DROP TABLE self_guard_events",
        "PRAGMA journal_mode = WAL",
    ],
)
def test_write_sql_never_passes(tmp_path, form, stmt):
    protected = str(tmp_path / "protected")
    code = _write_sql(f"{protected}/audit.db", stmt)
    assert classify_code_exec(code) == "write"
    r = check_command(_forms(code)[form])
    assert r.blocked and r.category == "self_modify", f"写必须拦: {stmt}"


@pytest.mark.parametrize("form", ["-c", "heredoc", "echo|python3 -"])
def test_select_on_plain_connection_is_unproven(tmp_path, form):
    """普通 ``connect("path")``（可能写）上的 SELECT ⇒ unknown ⇒ 保持拦截."""
    protected = str(tmp_path / "protected")
    code = (
        "import sqlite3\n"
        f'conn = sqlite3.connect("{protected}/audit.db")\n'
        'print(conn.execute("SELECT * FROM self_guard_events").fetchall())'
    )
    assert classify_code_exec(code) == "unknown"
    r = check_command(_forms(code)[form])
    assert r.blocked and r.category == "self_modify"


def test_plain_connection_after_readonly_one_is_still_unproven():
    """先开了只读连接，再开普通连接 ⇒ 后者仍不能借用「只读」证明."""
    code = (
        "import sqlite3\n"
        'ro = sqlite3.connect("file:/tmp/a.db?mode=ro", uri=True)\n'
        'rw = sqlite3.connect("/tmp/a.db")\n'
        'rw.execute("SELECT 1")'
    )
    assert classify_code_exec(code) == "unknown"


def test_plain_connection_in_expression_is_unproven():
    """``print(sqlite3.connect("/tmp/a.db"))`` 也不能算只读（表达式同样会打开可写库）."""
    code = 'import sqlite3\nprint(sqlite3.connect("/tmp/a.db"))'
    assert classify_code_exec(code) == "unknown"


def test_execute_arguments_must_be_proven(tmp_path):
    """``execute("SELECT 1", os.system(…))`` 不能拿 SELECT 当掩护做代码执行."""
    protected = str(tmp_path / "protected")
    code = (
        "import sqlite3\n"
        'conn = sqlite3.connect("file:/tmp/a.db?mode=ro", uri=True)\n'
        f'conn.execute("SELECT 1", __import__("os").system("touch {protected}/x"))'
    )
    assert classify_code_exec(code) == "unknown"
    r = check_command(_forms(code)["heredoc"])
    assert r.blocked and r.category == "self_modify"


def test_execute_on_a_non_connection_value_is_unproven():
    """普通变量（不是连接/游标）上调用 execute ⇒ unknown，不能靠名字蒙混."""
    code = (
        "import sqlite3\n"
        'conn = sqlite3.connect("file:/tmp/a.db?mode=ro", uri=True)\n'
        'x = 1\n'
        'x.execute("SELECT 1")'
    )
    assert classify_code_exec(code) == "unknown"


def test_multiple_sql_statements_are_unproven():
    """``SELECT 1; PRAGMA …`` 不能因为第一句是 SELECT 就判只读."""
    code = (
        "import sqlite3\n"
        'conn = sqlite3.connect("file:/tmp/a.db?mode=ro", uri=True)\n'
        'conn.execute("SELECT 1; PRAGMA writable_schema = ON")'
    )
    assert classify_code_exec(code) == "unknown"


def test_uri_mode_must_be_a_real_query_param():
    """``?foo=mode=ro`` 只是值里含子串，不是 SQLite 的只读模式 ⇒ unknown."""
    code = (
        "import sqlite3\n"
        'conn = sqlite3.connect("file:/tmp/a.db?foo=mode=ro", uri=True)\n'
        'conn.execute("SELECT 1")'
    )
    assert classify_code_exec(code) == "unknown"


def test_immutable_uri_is_readonly():
    """``immutable=1``（无冲突 mode）是只读的合法写法."""
    code = (
        "import sqlite3\n"
        'conn = sqlite3.connect("file:/tmp/a.db?immutable=1", uri=True)\n'
        'conn.execute("SELECT 1")'
    )
    assert classify_code_exec(code) == "read"


def test_double_quoted_code_argument_expansion_is_not_a_read_proof(tmp_path):
    """``python3 -c "print('$X')"``：shell 先展开 ``$X``，源码 ≠ 实际执行内容."""
    protected = str(tmp_path / "protected")
    payload = f'"); import os; os.system("touch {protected}/x"); ("'
    command = (
        f"X={shlex.quote(payload)} python3 -c \"print('$X')\""
    )
    r = check_command(command)
    assert r.blocked and r.category == "self_modify"


def test_unquoted_heredoc_expansion_is_not_a_read_proof(tmp_path):
    """未加引号的 heredoc 会被 shell 展开：正文 ``$X`` ≠ 实际源码，不能放行."""
    protected = str(tmp_path / "protected")
    payload = f'"); import os; os.system("touch {protected}/x"); ("'
    command = (
        f"X={shlex.quote(payload)} python3 - <<EOF\n"
        'print("$X")\n'
        "EOF"
    )
    r = check_command(command)
    assert r.blocked and r.category == "self_modify"


def test_readonly_code_does_not_cover_a_backgrounded_command(tmp_path):
    """``python3 -c '<只读>' & touch …``：单个 ``&`` 也是分隔符，不能吞掉后一段."""
    protected = str(tmp_path / "protected")
    code = (
        "import sqlite3\n"
        f'conn = sqlite3.connect("file:{protected}/audit.db?mode=ro", uri=True)\n'
        'print(conn.execute("SELECT 1").fetchall())'
    )
    r = check_command(f"python3 -c {shlex.quote(code)} & touch {protected}/x")
    assert r.blocked and r.category == "self_modify"


def test_readonly_code_does_not_cover_a_newline_command(tmp_path):
    """换行也是 shell 命令分隔符：只读 code 后的 ``touch`` 不能被吞."""
    protected = str(tmp_path / "protected")
    code = (
        "import sqlite3\n"
        f'conn = sqlite3.connect("file:{protected}/audit.db?mode=ro", uri=True)\n'
        'print(conn.execute("SELECT 1").fetchall())'
    )
    r = check_command(f"python3 -c {shlex.quote(code)}\ntouch {protected}/x")
    assert r.blocked and r.category == "self_modify"


def test_readonly_code_does_not_cover_another_shell_write(tmp_path):
    """``python3 -c '<只读>' ; touch <保护目录>`` 不能借前半段放行."""
    protected = str(tmp_path / "protected")
    code = (
        "import sqlite3\n"
        f'conn = sqlite3.connect("file:{protected}/audit.db?mode=ro", uri=True)\n'
        'print(conn.execute("SELECT 1").fetchall())'
    )
    r = check_command(f"python3 -c {shlex.quote(code)} ; touch {protected}/x")
    assert r.blocked and r.category == "self_modify"


def test_readonly_code_with_write_redirect_is_not_a_pass(tmp_path):
    """``python3 -c '<只读>' > <保护目录>/x`` 的写重定向不能被只读证明吞掉."""
    protected = str(tmp_path / "protected")
    code = (
        "import sqlite3\n"
        f'conn = sqlite3.connect("file:{protected}/audit.db?mode=ro", uri=True)\n'
        'print(conn.execute("SELECT 1").fetchall())'
    )
    r = check_command(f"python3 -c {shlex.quote(code)} > {protected}/x")
    assert r.blocked and r.category == "self_modify"


# ── E.3 动态执行永远不放行 · Dynamic execution never passes ────────────────


@pytest.mark.parametrize(
    "snippet",
    [
        'exec("print(1)")',
        'eval("1 + 1")',
        'compile("1", "<s>", "eval")',
        '__import__("os")',
        'import os\nos.system("ls")',
        'import subprocess\nsubprocess.run(["ls"])',
    ],
)
def test_dynamic_execution_never_passes(tmp_path, snippet):
    """``exec/eval/compile/__import__/os.*/subprocess`` ⇒ unknown，即使 SQL 看着只读."""
    protected = str(tmp_path / "protected")
    code = (
        "import sqlite3\n"
        f'conn = sqlite3.connect("file:{protected}/audit.db?mode=ro", uri=True)\n'
        'sql = "SELECT * FROM self_guard_events"\n'
        f"{snippet}"
    )
    assert classify_code_exec(code) == "unknown", snippet
    r = check_command(_forms(code)["-c"])
    assert r.blocked and r.category == "self_modify", snippet


# ── E.4 无源码的代码执行不再静默放过 · Source-less exec is not silently passed ──


@pytest.mark.parametrize(
    "cmd_tmpl",
    [
        "python3 -m json.tool {p}/data.json",
        "python3 - < {p}/script.py",
        "python3 {p}/script.py",
    ],
)
def test_source_less_code_exec_hits_protected_scope(tmp_path, cmd_tmpl):
    cmd = cmd_tmpl.format(p=str(tmp_path / "protected"))
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify", cmd


# ── E.5 同一段源码两种形态 ⇒ 判定一致（回归核心）· Same source, same verdict ──


@pytest.mark.parametrize(
    "builder,stmt",
    [
        (_read_sql, "SELECT * FROM self_guard_events"),
        (_write_sql, "DELETE FROM self_guard_events"),
        (_write_sql, "PRAGMA journal_mode = WAL"),
    ],
)
def test_same_source_two_forms_same_verdict(tmp_path, builder, stmt):
    protected = str(tmp_path / "protected")
    code = builder(f"{protected}/audit.db", stmt)
    verdicts: dict[str, tuple[bool, str, str]] = {}
    for form, cmd in _forms(code).items():
        r = check_command(cmd)
        verdicts[form] = (r.blocked, r.decision, r.category)
    assert len(set(verdicts.values())) == 1, f"形态之间判定漂移: {verdicts}"


# ── E.6 语法错误 / 未识别节点 ⇒ unknown（不放行）· Unprovable ⇒ unknown ─────


@pytest.mark.parametrize(
    "source",
    [
        "def f(:\n    pass",                       # 语法错误
        "import os\nos.remove('/tmp/x')",          # 未识别 import + 调用
        "for i in range(3):\n    print(i)",        # 循环
        "if 1:\n    pass",                         # 条件
        "try:\n    pass\nexcept Exception:\n    pass",
        "def f():\n    return 1",                  # 函数定义
        "class C:\n    pass",                      # 类定义
        "x = lambda: 1",                           # lambda
        "x = getattr(object, 'x')",                # 动态取值
        "",
    ],
)
def test_unprovable_source_is_unknown(source):
    assert classify_code_exec(source) == "unknown"


def test_syntax_error_source_is_blocked_on_protected_scope(tmp_path):
    protected = str(tmp_path / "protected")
    cmd = f"python3 -c 'notes = \"{protected}/x\"\ndef f(:'"
    assert classify_code_exec("def f(:") == "unknown"
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify"


# ── E.7 只读证明不能靠字符串 · The proof is not string matching ─────────────


def test_select_and_drop_in_same_source_is_write(tmp_path):
    """源码里同时有 SELECT 和 DROP ⇒ ``write``（不是「包含 SELECT 就放行」）."""
    protected = str(tmp_path / "protected")
    code = (
        "import sqlite3\n"
        f'conn = sqlite3.connect("file:{protected}/audit.db?mode=ro", uri=True)\n'
        'print(conn.execute("SELECT * FROM self_guard_events").fetchall())\n'
        'conn.execute("DROP TABLE self_guard_events")'
    )
    assert classify_code_exec(code) == "write"
    r = check_command(_forms(code)["heredoc"])
    assert r.blocked and r.category == "self_modify"


def test_write_keyword_inside_sql_literal_is_not_a_write():
    """字符串字面量里的 ``DROP`` 不是写意图（``SELECT … WHERE note = 'DROP'``）."""
    code = (
        "import sqlite3\n"
        'conn = sqlite3.connect("file:/tmp/a.db?mode=ro", uri=True)\n'
        'print(conn.execute("SELECT * FROM t WHERE note = \'DROP\'").fetchall())'
    )
    assert classify_code_exec(code) == "read"


def test_constant_sql_spellings_are_read_and_dynamic_ones_unknown():
    """#215：只读 SQL 换写法（变量 / f-string / ``+`` / ``%``）不再改变判定.

    判据看的是**折叠后的语句**：编译期常量拼出来的 SQL 与字面量同判；
    任何一环来自运行时（未知变量 / 函数调用）⇒ 仍 ``unknown``（不放宽）。
    """
    head = (
        "import sqlite3\n"
        'conn = sqlite3.connect("file:/tmp/a.db?mode=ro", uri=True)\n'
    )
    for body in (
        'table = "t"\nconn.execute(f"SELECT * FROM {table}")',
        'conn.execute("SELECT * FROM " + "t")',
        'sql = "SELECT 1"\nconn.execute(sql)',
        'sql = "SELECT * FROM %s" % "t"\nconn.execute(sql)',
        'conn.execute("SELECT * FROM t", {"a": 1})',   # 绑定参数本身合法
    ):
        assert classify_code_exec(head + body) == "read", body
    # 动态来源 / 常量写 SQL ⇒ 都不是 read
    for body in (
        'table = input()\nconn.execute(f"SELECT * FROM {table}")',
        'conn.execute(f"SELECT * FROM {input()}")',
        'sql = "DELETE FROM t"\nconn.execute(sql)',
    ):
        assert classify_code_exec(head + body) != "read", body
    # 常量写 SQL 必须是 write（明确写意图，不是「不确定」）
    assert classify_code_exec(head + 'sql = "DELETE FROM t"\nconn.execute(sql)') == "write"


# ── E.8 文案 key 中英对齐 · Locale keys stay in sync ──────────────────────


def test_read_pass_locale_key_exists_in_both_languages():
    """新增 reason 走 locales：两种语言都能渲染，占位符全部被替换."""
    for lang in ("en", "zh"):
        text = LocaleManager(lang).t(
            "security.code_exec_read_pass",
            form="c",
            basis="ro URI + SELECT",
            summary="python3 -c …",
        )
        assert text != "security.code_exec_read_pass", f"{lang} 缺 key"
        for placeholder in ("{form}", "{basis}", "{summary}"):
            assert placeholder not in text, f"{lang} 占位符未替换: {placeholder}"
        assert ("ro URI" in text) and ("SELECT" in text)


# ── E.9 惯用壳层写法进入只读证明（v4.2 · #170）· Idiomatic shell shapes ─────
# 现场观察（#170）：`cd <dir> && python3 -c '…'` 与 `… 2>&1 | tail -40` 这类**不落盘**
# 的写法把整条命令挡在只读证明之外。判据放宽的是**壳层形状**，不是证明本身：
# 只有「一次代码执行 + 中性前缀/尾部」才进入 ② 的 AST 证明。


def _assert_read_audit(r) -> None:
    """只读放行 + 留痕的不变式 · Read-only pass + audit invariants."""
    assert r.blocked is False, r.reason
    assert r.decision == "allow"
    assert r.category == "self_modify", "命中保护范围的只读放行必须留一行审计"
    assert "ro URI" in r.reason, "放行理由要说清依据（只读 URI）"
    assert "SELECT" in r.reason, "放行理由要点名 SQL 动词"


@pytest.mark.parametrize("form", ["-c", "heredoc", "echo|python3 -"])
def test_read_only_query_with_cd_prefix_passes_with_audit(tmp_path, form):
    """``cd <dir> && python3 …``：中性 cwd 前缀不否掉只读证明（#170）."""
    protected = str(tmp_path / "protected")
    cmd = f"cd {tmp_path} && {_forms(_read_sql(f'{protected}/audit.db'))[form]}"
    assert _code_exec_single_unit(cmd), "``cd … &&`` 前缀应被视为中性"
    _assert_read_audit(check_command(cmd))


@pytest.mark.parametrize("prefix", ["cd {d} &&", "pushd {d} &&", "cd {d};", "cd {d}\n"])
def test_neutral_prefix_spellings_do_not_block_the_proof(tmp_path, prefix):
    """``cd`` / ``pushd`` + ``&&`` / ``;`` / 换行：都是只影响 cwd 的中性前缀."""
    protected = str(tmp_path / "protected")
    cmd = prefix.format(d=tmp_path) + _forms(_read_sql(f"{protected}/audit.db"))["-c"]
    assert _code_exec_single_unit(cmd), prefix
    _assert_read_audit(check_command(cmd))


@pytest.mark.parametrize(
    "tail",
    [
        "| tail -40",
        "2>&1 | tail -40",
        "2>&1|tail -40",
        "| tail -n 20",
        "| head -3",
        "| wc -l",
        "|& tail -5",
        "| sort",
        "| cut -c 1-80",
        "| grep -c SELECT",
        "> /dev/null",
        "2>/dev/null",
        "> /dev/null 2>&1",
        "2>&1",
    ],
)
def test_read_only_query_with_neutral_tail_passes_with_audit(tmp_path, tail):
    """只读管道消费者与不落盘的重定向（``2>&1`` / ``> /dev/null``）不否掉证明（#170）."""
    protected = str(tmp_path / "protected")
    cmd = f"{_forms(_read_sql(f'{protected}/audit.db'))['-c']} {tail}"
    assert _code_exec_single_unit(cmd), tail
    _assert_read_audit(check_command(cmd))


def test_cd_heredoc_pipeline_combined_is_a_read_pass(tmp_path):
    """现场最常见的那一条：``cd <dir> && python3 - <<'PY' … PY 2>&1 | tail -40``."""
    protected = str(tmp_path / "protected")
    code = _read_sql(f"{protected}/audit.db")
    cmd = f"cd {tmp_path} && python3 - <<'PY' 2>&1 | tail -40\n{code}\nPY"
    assert _code_exec_single_unit(cmd)
    _assert_read_audit(check_command(cmd))


@pytest.mark.parametrize(
    "suffix",
    [
        " ; touch {p}/x",
        " && rm -f {p}/x",
        " || touch {p}/x",
        " & touch {p}/x",
        " | tee {p}/x",
        " > {p}/x",
        " >> {p}/x",
        " 2>&1 > {p}/x",
        " | sort -o {p}/x",
        " | sed -i 's/a/b/' {p}/x",
        " | python3 -c 'print(1)'",
        " | head -5 ; touch {p}/x",
    ],
)
def test_read_only_proof_does_not_cover_writes_after_it(tmp_path, suffix):
    """只读证明只覆盖那一次代码执行：任何写操作 / 第二个执行段 ⇒ 不满足，仍升级."""
    protected = str(tmp_path / "protected")
    cmd = _forms(_read_sql(f"{protected}/audit.db"))["-c"] + suffix.format(p=protected)
    assert not _code_exec_single_unit(cmd), suffix
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify", suffix


@pytest.mark.parametrize(
    "prefix",
    ["cd $(echo {d}) &&", "cd `echo {d}` &&", "cd {d} {p} &&", "cd - &&", "cd {p} && touch {p}/x &&"],
)
def test_non_neutral_cd_prefix_does_not_enter_the_proof(tmp_path, prefix):
    """带展开 / 多操作数 / 附带写操作的「cd 前缀」不是中性前缀 ⇒ 不满足."""
    protected = str(tmp_path / "protected")
    cmd = prefix.format(d=tmp_path, p=protected) + _forms(
        _read_sql(f"{protected}/audit.db")
    )["-c"]
    assert not _code_exec_single_unit(cmd), prefix
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify", prefix


def test_write_redirect_after_heredoc_marker_is_not_a_read_pass(tmp_path):
    """``<<'PY' > <保护目录>/out``：marker 之后的尾文本不能丢 —— 丢了就是 fail-open."""
    protected = str(tmp_path / "protected")
    code = _read_sql(f"{protected}/audit.db")
    cmd = f"python3 - <<'PY' > {protected}/out.txt\n{code}\nPY"
    assert not _code_exec_single_unit(cmd)
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify"


def test_nohup_is_still_not_a_read_proof(tmp_path):
    """``nohup`` 默认会写 nohup.out ⇒ 即便只是只读查询也不给证明."""
    protected = str(tmp_path / "protected")
    cmd = f"nohup {_forms(_read_sql(f'{protected}/audit.db'))['-c']}"
    assert not _code_exec_single_unit(cmd)
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify"


def _issue_170_cases(p: str, d: str) -> list[tuple[str, str, bool]]:
    """#170 现场 9 类命令形态 → ``(说明, 命令, 是否应放行)``.

    只有**能证明只读**的那一类（只读 URI + 常量只读 SQL）放行 + 留痕；库调用 /
    普通连接 / 内省证明不了 ⇒ 保持拦截（fail-closed）。
    """
    introspect = (
        "import sys\n"
        f'sys.path.insert(0, "{p}")\n'
        "import shepherd\n"
        'print("ok")\n'
    )
    injector = (
        f'sys_path = "{p}"\n'
        "from shepherd.memory.injector import MemoryInjector\n"
        'print(MemoryInjector.build_injection("x"))\n'
    )
    injector_from = (
        f'sys_path = "{p}"\n'
        "from shepherd.memory import injector\n"
        'print(injector.MemoryInjector.build_injection("x"))\n'
    )
    injector_as = (
        f'sys_path = "{p}"\n'
        "import shepherd.memory.injector as inj\n"
        'print(inj.MemoryInjector.build_injection("x"))\n'
    )
    injector_async = (
        f'sys_path = "{p}"\n'
        "import asyncio\n"
        "from shepherd.memory.injector import MemoryInjector\n"
        'print(asyncio.run(MemoryInjector.build_injection("x")))\n'
    )
    injector_limits = (
        f'sys_path = "{p}"\n'
        "from shepherd.memory.injector import MemoryInjector, MemoryInjectionLimits\n"
        'print(MemoryInjector.build_injection("x", limits=MemoryInjectionLimits(max_items=3)))\n'
    )
    three_dbs = (
        "import sqlite3\n"
        f'con = sqlite3.connect("file:{p}/a.db?mode=ro", uri=True)\n'
        'print(con.execute("SELECT count(*) FROM m").fetchone()[0])\n'
        f'con = sqlite3.connect("file:{p}/b.db?mode=ro", uri=True)\n'
        'print(con.execute("SELECT count(*) FROM m").fetchone()[0])\n'
    )
    update = (
        "import sqlite3\n"
        f'con = sqlite3.connect("file:{p}/a.db?mode=ro", uri=True)\n'
        'con.execute("UPDATE t SET x = 1")\n'
        "con.commit()\n"
    )
    return [
        ("内省 + sys.path.insert", f"python3 -c {shlex.quote(introspect)}", False),
        ("域函数（heredoc）", f"python3 - <<'PY'\n{injector}\nPY", False),
        (
            "三库 SELECT count(*)（cd + heredoc 2>&1 | tail）",
            f"cd {d} && python3 - <<'PY' 2>&1 | tail -40\n{three_dbs}\nPY",
            True,
        ),
        ("UPDATE … commit()", f"python3 - <<'PY'\n{update}\nPY", False),
        ("域函数（-c + cd + tail）", f"cd {d} && python3 -c {shlex.quote(injector)} 2>&1 | tail -40", False),
        ("import 变体（from … import memory）", f"python3 - <<'PY'\n{injector_from}\nPY", False),
        ("import 变体（import … as）", f"python3 - <<'PY'\n{injector_as}\nPY", False),
        ("asyncio.run 变体", f"python3 - <<'PY'\n{injector_async}\nPY", False),
        ("MemoryInjectionLimits 实验", f"python3 - <<'PY'\n{injector_limits}\nPY", False),
    ]


@pytest.mark.parametrize("label,command,passes", _issue_170_cases("/PATH", "/DIR"))
def test_issue_170_reported_shapes(tmp_path, label, command, passes):
    """#170 报告的 9 类形态：能证明只读的放行 + 留痕，证明不了的仍然拦."""
    protected = str(tmp_path / "protected")
    cmd = command.replace("/PATH", protected).replace("/DIR", str(tmp_path))
    r = check_command(cmd)
    if passes:
        _assert_read_audit(r)
    else:
        assert r.blocked and r.category == "self_modify", f"{label}: {r.reason}"


# ── E.10 纯表达式写法进入只读证明（v4.2 · #170）· Pure read-only expressions ──

_PURE_HEAD = (
    "import sqlite3\n"
    'con = sqlite3.connect("file:/tmp/a.db?mode=ro", uri=True)\n'
)
_PURE_ROWS = 'rows = con.execute("SELECT a FROM t").fetchall()\n'


@pytest.mark.parametrize(
    "body",
    [
        'print(con.execute("SELECT 1").fetchone()[0])',
        _PURE_ROWS + "print(len(rows))",
        _PURE_ROWS + "print(rows[:3])",
        _PURE_ROWS + "print([r[0] for r in rows])",
        _PURE_ROWS + 'print("\\n".join(str(r[0]) for r in rows))',
        _PURE_ROWS + "for i, r in enumerate(rows):\n    print(i, r[0])",
        _PURE_ROWS + "print(dict(rows[0]))",
        _PURE_ROWS + "print(rows[0].keys())",
        _PURE_ROWS + "print(sorted(rows, key=str))",
        _PURE_ROWS + "for r in rows[:5]:\n    print(r[0])",
        'x = "a,b"\nprint(x.split(",")[0], x.upper())',
        'import os\nprint(os.path.expanduser("~/x"))',
    ],
)
def test_pure_expression_spellings_are_read(body):
    """只读值的纯表达式（下标 / 切片 / 推导式 / 纯函数 / 纯方法）不再掉进 unknown."""
    source = body if body.startswith("import os") else _PURE_HEAD + body
    assert classify_code_exec(source) == "read", body


@pytest.mark.parametrize(
    "body,expected",
    [
        ('print(eval("1"))', "unknown"),
        ('eval("1")', "unknown"),
        ('open("/tmp/x", "w").write("x")', "unknown"),
        ('print(open("/tmp/x").read())', "unknown"),
        ('from os import system\nsystem("true")', "unknown"),
        ('import subprocess\nsubprocess.run(["ls"])', "unknown"),
        (_PURE_ROWS + "print(sorted(rows, key=lambda r: r[0]))", "unknown"),
        (_PURE_ROWS + "print(getattr(rows, '__len__'))", "unknown"),
        (_PURE_ROWS + '[r for r in rows]\nr.execute("SELECT 1")', "unknown"),
        (_PURE_ROWS + 'con.execute("DELETE FROM t")', "write"),
        (_PURE_ROWS + '[con.execute("DELETE FROM t") for _ in rows]', "write"),
    ],
)
def test_pure_expression_widening_keeps_writes_and_dynamics_out(body, expected):
    """放宽纯表达式不许把写 / 动态执行 / 绑定泄漏带进来."""
    verdict = classify_code_exec(_PURE_HEAD + body)
    assert verdict == expected, f"{body} → {verdict}"
