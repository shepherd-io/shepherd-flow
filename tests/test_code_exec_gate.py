"""code-exec 统一判据 · Unified code-exec gate（v4.1 · #233 · #241 · #215）.

设计文档 · Design: docs/security/self-guard.md §4.5

判据 · Contract:
  - **行为结论 × 命中范围** 决定 allow / 审计 / 升级 —— 与 Python 语法形状无关，
    与「命令文本里有没有保护路径子串」也无关（#215 / #233）。
  - ``unknown`` 不再静默：命中了保护对象 ⇒ 按「身份 × 目标」升级；没命中 ⇒
    **放行但留痕**（``self_guard_events`` 一行 ``decision=allow``）。
  - 命中范围解析到**具体路径**再判 ⇒ L3 ``profiles/<id>/skills/`` 豁免在 code-exec
    通道与 ``check_path`` 同判（#241）。
  - 脚本文件（``python3 x.py`` / ``bash x.sh`` / ``node x.js`` / ``make``）走有边界的
    **只升级**扫描；扫描只收紧、不产生 ``read`` 放行。

断言是**不变式**（同判 / 留痕 / 边界），不冻结具体文案。
"""

from __future__ import annotations

import os
import shlex

import pytest

from shepherd.paths import get_framework_root
from shepherd.security.self_guard import (
    _SCRIPT_SCAN_MAX_BYTES,
    check_command,
    check_path,
    classify_code_exec,
    list_events,
    set_session,
)

FRAMEWORK_SRC = os.path.join(get_framework_root(), "src")


@pytest.fixture
def protected(tmp_path, monkeypatch):
    """隔离保护目录 / 审计库 / 身份（与 test_self_guard 同口径：standard 身份 alice）."""
    protected_dir = str(tmp_path / "protected")
    os.makedirs(protected_dir, exist_ok=True)
    monkeypatch.setenv(
        "SHEPHERD_SELFGUARD_PROTECTED_DIRS", f"{protected_dir}:{FRAMEWORK_SRC}"
    )
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit-test" / "audit.db"))
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")
    monkeypatch.delenv("SHEPHERD_LANGUAGE", raising=False)
    set_session("", "")
    return protected_dir


@pytest.fixture
def layer_a(tmp_path, monkeypatch):
    """层 A 动态环境：SHEPHERD_HOME 隔离 ⇒ 默认保护目录（含 profiles/<id>）落临时目录."""
    monkeypatch.delenv("SHEPHERD_SELFGUARD_PROTECTED_DIRS", raising=False)
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "shepherd-home"))
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")
    set_session("", "")
    home = tmp_path / "shepherd-home"
    (home / "profiles" / "alice" / "skills").mkdir(parents=True, exist_ok=True)
    return home


def _events() -> list[dict]:
    """最近审计行（无则空表）· Recent self_guard_events rows."""
    return list_events(limit=20)


# ── A. #233 · 脚本文件里的写不再不可见 ─────────────────────────────────────


def test_python_script_writing_protected_dir_escalates(protected, tmp_path):
    """``python3 purge.py`` 里写保护目录 ⇒ 必须升级（不是静默放行）."""
    script = tmp_path / "purge.py"
    script.write_text(
        "import sqlite3\n"
        f"conn = sqlite3.connect({protected + '/memory.db'!r})\n"
        "conn.execute('DELETE FROM memories')\n",
        encoding="utf-8",
    )
    r = check_command(f"python3 {script}")
    assert r.blocked and r.category == "self_modify" and r.decision == "deny", r.reason


def test_python_script_via_relative_path_after_cd_escalates(protected, tmp_path):
    """``cd <dir> && python3 purge.py``（相对脚本路径）同样升得起（cwd 跟踪）."""
    (tmp_path / "purge.py").write_text(
        f"open({protected + '/x.db'!r}, 'w').write('x')\n", encoding="utf-8"
    )
    r = check_command(f"cd {tmp_path} && python3 purge.py")
    assert r.blocked and r.category == "self_modify", r.reason


def test_admin_script_write_becomes_approval_not_deny(protected, tmp_path, monkeypatch):
    """同一脚本命中：身份是 platform-admin ⇒ 转审批（approval），不是 deny."""
    home = tmp_path / "admin-home"
    prof = home / "profiles" / "muyangren"
    prof.mkdir(parents=True)
    (prof / "profile.yaml").write_text("role: platform-admin\n", encoding="utf-8")
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_PROFILE", "muyangren")
    script = tmp_path / "purge.py"
    script.write_text(
        f"open({protected + '/memory.db'!r}, 'w').write('x')\n", encoding="utf-8"
    )
    r = check_command(f"python3 {script}")
    assert r.blocked and r.category == "self_modify"
    assert r.decision == "approval" and r.operator_role == "platform-admin"


def test_script_without_protected_target_is_audited_not_blocked(protected, tmp_path):
    """只读脚本不误伤：``blocked=False``，但**必留一行审计**（unknown 不再静默）."""
    script = tmp_path / "hello.py"
    script.write_text("print('hello')\n", encoding="utf-8")
    before = len(_events())
    r = check_command(f"python3 {script}")
    assert not r.blocked, r.reason
    assert r.decision == "allow" and r.category == "self_modify"
    assert r.matched == "code_exec:unproven"
    rows = _events()
    assert len(rows) == before + 1
    assert rows[0]["tool_name"] == "terminal" and rows[0]["decision"] == "allow"


def test_script_reading_protected_db_is_escalated(protected, tmp_path):
    """脚本形态**无法证明只读**（不读文件当源码）⇒ 文本命中保护对象即升级（fail-closed）."""
    script = tmp_path / "peek.py"
    script.write_text(
        "import sqlite3\n"
        f"conn = sqlite3.connect('file:{protected}/memory.db?mode=ro', uri=True)\n"
        "print(conn.execute('SELECT 1').fetchall())\n",
        encoding="utf-8",
    )
    r = check_command(f"python3 {script}")
    assert r.blocked and r.category == "self_modify"


@pytest.mark.parametrize(
    "cmd_tmpl,body",
    [
        ("bash purge.sh", "sqlite3 {p}/memory.db 'DELETE FROM t'\n"),
        ("node purge.js", "require('fs').writeFileSync('{p}/x.db', 'x')\n"),
    ],
)
def test_non_python_interpreter_script_hit_escalates(protected, tmp_path, cmd_tmpl, body):
    """``bash x.sh`` / ``node x.js`` 不再静默：识别为 code-exec ⇒ 命中即升级."""
    name = cmd_tmpl.split()[1]
    (tmp_path / name).write_text(body.format(p=protected), encoding="utf-8")
    r = check_command(f"cd {tmp_path} && {cmd_tmpl}")
    assert r.blocked and r.category == "self_modify", r.reason


def test_makefile_hit_escalates(protected, tmp_path):
    """``make``（Makefile 里的写）同样被看见 ⇒ 升级；无命中则留痕放行."""
    (tmp_path / "Makefile").write_text(
        f"all:\n\tcp x {protected}/y.db\n", encoding="utf-8"
    )
    r = check_command(f"cd {tmp_path} && make")
    assert r.blocked and r.category == "self_modify", r.reason

    # ``make -C <dir>``（目录由选项给出，cwd 不切）同样能定位到 Makefile
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "Makefile").write_text(
        f"all:\n\tcp x {protected}/z.db\n", encoding="utf-8"
    )
    r_sub = check_command(f"make -C {tmp_path}/sub")
    assert r_sub.blocked and r_sub.category == "self_modify", r_sub.reason

    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "Makefile").write_text("all:\n\techo hi\n", encoding="utf-8")
    r2 = check_command(f"cd {clean} && make")
    assert not r2.blocked and r2.decision == "allow" and r2.category == "self_modify"


def test_non_python_inline_code_is_unknown_not_python_proof(protected):
    """``bash -c`` / ``node -e`` 的内联源码**不进** Python AST 只读证明（恒 unknown）."""
    # 这段源码恰好是合法 Python 只读形态 —— 但它是 shell 代码，不能拿 Python 证明放行
    cmd = f"bash -c 'print(1) {protected}/x'"
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify", "shell 内联源码不能借 python 只读证明"

    r2 = check_command("bash -c 'echo hi'")
    assert not r2.blocked and r2.matched == "code_exec:unproven"


def test_script_path_with_shell_expansion_is_not_scanned(protected):
    """路径含 shell 展开 ⇒ **不读**（安全边界）；维持 unknown ⇒ 审计放行，不阻断."""
    r = check_command('python3 "$PURGE_SCRIPT"')
    assert not r.blocked and r.matched == "code_exec:unproven"


def test_oversized_script_is_not_scanned(protected, tmp_path):
    """超过大小上限（64 KiB）的脚本不读 ⇒ unknown 审计放行（边界明确，不是静默）."""
    script = tmp_path / "big.py"
    filler = "# " + "x" * 100 + "\n"
    body = f"open({protected + '/x.db'!r}, 'w').write('x')\n"
    script.write_text(body + filler * (_SCRIPT_SCAN_MAX_BYTES // 100 + 20), encoding="utf-8")
    assert script.stat().st_size > _SCRIPT_SCAN_MAX_BYTES
    before = len(_events())
    r = check_command(f"python3 {script}")
    assert not r.blocked and r.matched == "code_exec:unproven"
    assert len(_events()) == before + 1, "即便没读到内容，也必须留一行审计"


# ── B. 统一映射：unknown / write 未命中保护范围 ⇒ 审计放行 ───────────────────


def test_unknown_python_inline_without_protected_hit_is_audited(protected):
    """``unknown`` 未命中保护范围 ⇒ allow + 审计行（可观测，不再无声无息）."""
    before = len(_events())
    r = check_command('python3 -c "import json; print(json.dumps({\'a\': 1}))"')
    assert not r.blocked and r.decision == "allow" and r.category == "self_modify"
    assert r.matched == "code_exec:unproven"
    assert len(_events()) == before + 1
    assert "unproven" in (r.reason or "") or "无法证明" in (r.reason or "")


def test_python_module_form_without_hit_is_audited(protected):
    """``python3 -m …``（module 形态）⇒ unknown ⇒ 审计放行."""
    r = check_command("python3 -m json.tool /tmp/not-protected.json")
    assert not r.blocked and r.matched == "code_exec:unproven"


def test_proven_read_outside_protected_stays_silent(protected):
    """**已证明只读**且未命中保护范围 ⇒ 仍然零留痕放行（只读不制造审计噪音）."""
    before = len(_events())
    r = check_command("python3 -c 'print(1)'")
    assert not r.blocked and r.category == ""
    assert len(_events()) == before


def test_write_sql_outside_protected_is_audited_not_blocked(protected):
    """证明是写、但没碰保护范围 ⇒ 放行但留痕（``code_exec:write_outside_protected``）."""
    cmd = (
        "python3 -c \"import sqlite3; conn = sqlite3.connect("
        "'file:/tmp/biz.db?mode=ro', uri=True); conn.execute('DELETE FROM t')\""
    )
    r = check_command(cmd)
    assert not r.blocked and r.decision == "allow"
    assert r.matched == "code_exec:write_outside_protected"
    assert [e for e in _events() if e["decision"] == "allow"]


def test_write_sql_hitting_protected_is_blocked(protected):
    """写 SQL 命中保护范围 ⇒ 仍然拦（fail-closed 不变）."""
    cmd = (
        "python3 -c \"import sqlite3; conn = sqlite3.connect('"
        f"{protected}/memory.db'); conn.execute('DELETE FROM t')\""
    )
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify"


def test_hits_report_concrete_path_not_protected_root(protected):
    """命中范围报**具体路径**（审计可追），不再把保护目录根当目标（#241 同源问题）."""
    target = f"{protected}/sub/notes.txt"
    cmd = f"python3 -c \"from pathlib import Path; Path('{target}').write_text('x')\""
    r = check_command(cmd)
    assert r.blocked and r.target_class == "other"
    assert target in r.reason, r.reason


def test_mixed_exempt_and_protected_paths_escalate(layer_a):
    """同一命令：L3 skills 写（豁免）+ profile.yaml 写（不放行）⇒ 升级（只收紧）."""
    skills = layer_a / "profiles" / "alice" / "skills" / "foo.md"
    cfg = layer_a / "profiles" / "alice" / "profile.yaml"
    cmd = (
        "python3 -c \"from pathlib import Path;"
        f" Path('{skills}').write_text('x'); Path('{cfg}').write_text('y')\""
    )
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify"


# ── C. #241 · L3 skills 豁免：check_path 与 check_command 同判 ───────────────


def test_l3_skills_write_via_python_c_matches_check_path(layer_a):
    """``check_path`` 放行的 L3 skills 写，``python3 -c`` 写同目标也必须放行."""
    target = layer_a / "profiles" / "alice" / "skills" / "my-skill" / "SKILL.md"
    path_verdict = check_path(str(target), "write")
    assert not path_verdict.blocked

    cmd = (
        "python3 -c \"from pathlib import Path;"
        f" Path('{target}').parent.mkdir(parents=True, exist_ok=True);"
        f" Path('{target}').write_text('skill')\""
    )
    r = check_command(cmd)
    assert not r.blocked, f"同目标两通道判定必须一致：{r.reason}"


def test_l3_skills_readonly_probe_via_python_c_is_allowed(layer_a):
    """#241 现场形态：自己的 skills 目录只读探测不再被拒（allow，留痕）."""
    probe = layer_a / "profiles" / "alice" / "skills" / "xxx"
    cmd = f"python3 -c \"import os; print(os.path.isdir('{probe}'))\""
    r = check_command(cmd)
    assert not r.blocked, r.reason


def test_non_exempt_profile_config_still_denied_both_channels(layer_a):
    """非豁免目标（profile.yaml）：两通道都拒绝（豁免不扩散）."""
    target = layer_a / "profiles" / "alice" / "profile.yaml"
    assert check_path(str(target), "write").blocked
    cmd = f"python3 -c \"from pathlib import Path; Path('{target}').write_text('x')\""
    r = check_command(cmd)
    assert r.blocked and r.decision == "deny" and r.category == "self_modify"


def test_l3_skills_exemption_does_not_swallow_data_write(layer_a):
    """L3 豁免路径 + data 写同时出现 ⇒ 升级（豁免不得顺带放宽另一处）."""
    skills = layer_a / "profiles" / "alice" / "skills" / "foo.md"
    data = layer_a / "data" / "memory.db"
    cmd = (
        "python3 -c \"from pathlib import Path;"
        f" Path('{skills}').write_text('x'); Path('{data}').write_text('y')\""
    )
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify"


def test_check_path_and_check_command_agree_for_exempt_and_protected(layer_a):
    """不变式：豁免区 ``check_path`` 放行 ⇒ ``check_command`` 不得拒绝；反之亦然."""
    for rel, expect_blocked in (
        (("profiles", "alice", "skills", "foo.md"), False),
        (("profiles", "alice", "skills", "d", "SKILL.md"), False),
        (("profiles", "alice", "profile.yaml"), True),
        (("profiles", "alice", "soul.md"), True),
    ):
        target = layer_a.joinpath(*rel)
        blocked_path = check_path(str(target), "write").blocked
        assert blocked_path is expect_blocked, rel
        cmd = f"python3 -c \"from pathlib import Path; Path('{target}').write_text('x')\""
        assert check_command(cmd).blocked is expect_blocked, rel


# ── D. #215 · 同一只读 SQL 的不同写法不再给相反判定 ────────────────────────

_RO_DB = 'sqlite3.connect("file:/tmp/a.db?mode=ro", uri=True)'
_HEAD = f"import sqlite3\nconn = {_RO_DB}\n"
_WITH_RO = (
    'import sqlite3\nwith sqlite3.connect("file:/tmp/a.db?mode=ro", uri=True) as con:\n'
    '    print(con.execute("SELECT 1").fetchall())'
)
_WITH_RO_CUR = (
    'import sqlite3\nwith sqlite3.connect("file:/tmp/a.db?mode=ro", uri=True) as con:\n'
    '    with con.execute("SELECT 1") as cur:\n        print(cur.fetchall())'
)
_WITH_RW = (
    'import sqlite3\nwith sqlite3.connect("/tmp/a.db") as con:\n'
    '    print(con.execute("SELECT 1").fetchall())'
)
_WITH_RO_WRITE = (
    'import sqlite3\nwith sqlite3.connect("file:/tmp/a.db?mode=ro", uri=True) as con:\n'
    '    con.execute("DROP TABLE t")'
)


@pytest.mark.parametrize(
    "source",
    [
        # for 循环遍历只读结果
        _HEAD + 'for (n,) in conn.execute("SELECT 1"): print(n)',
        _HEAD + 'rows = conn.execute("SELECT 1").fetchall()\nfor r in rows: print(r)',
        _HEAD + 'for (n,) in conn.execute("SELECT 1"): print(f"{n} rows")',
        # with 只读连接 / 游标
        _WITH_RO,
        _WITH_RO_CUR,
        # 变量 / f-string / % / + 常量拼 SQL
        _HEAD + 'sql = "SELECT 1"\nprint(conn.execute(sql).fetchall())',
        _HEAD + 't = "t"\nprint(conn.execute(f"SELECT * FROM {t}").fetchall())',
        _HEAD + 't = "t"\nprint(conn.execute("SELECT * FROM %s" % t).fetchall())',
        _HEAD + 'print(conn.execute("SELECT * FROM " + "t").fetchall())',
        # os.path.expanduser 拼 DSN
        (
            'import os, sqlite3\np = os.path.expanduser("~/.shepherd/data/audit.db")\n'
            'conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)\n'
            'print(conn.execute("SELECT 1").fetchall())'
        ),
        (
            "import os, sqlite3\n"
            'conn = sqlite3.connect("file:" + os.path.expanduser("~/.shepherd/data/audit.db")'
            ' + "?mode=ro", uri=True)\nprint(conn.execute("SELECT 1").fetchall())'
        ),
        # try / except 包裹只读查询
        (
            _HEAD + "try:\n    rows = conn.execute(\"SELECT 1\").fetchall()\n    print(rows)\n"
            'except sqlite3.Error as e:\n    print(e)'
        ),
    ],
)
def test_idiomatic_readonly_spellings_are_read(source):
    """惯用只读写法（for / with / 变量 / f-string / % / + / expanduser / try）⇒ ``read``."""
    assert classify_code_exec(source) == "read", source


@pytest.mark.parametrize(
    "source,expected",
    [
        # if 仍然证不出来（不放宽）
        (_HEAD + "if True: print(1)", "unknown"),
        # range() 不是只读查询结果
        (_HEAD + "for i in range(3): print(i)", "unknown"),
        # 普通连接上的 SELECT（在 with 里也一样）⇒ unknown
        (_WITH_RW, "unknown"),
        # 动态来源拼 SQL ⇒ unknown（不放宽）
        (_HEAD + 't = input()\nconn.execute(f"SELECT * FROM {t}")', "unknown"),
        (_HEAD + 'import os\nsql = "SELECT * FROM " + os.environ["T"]\nconn.execute(sql)',
         "unknown"),
        # 函数定义 / os 的其他用法 ⇒ unknown
        ("def f():\n    return 1", "unknown"),
        (_HEAD + 'import os\nprint(os.environ.get("HOME"))', "unknown"),
        # 循环体里写 SQL ⇒ write（不是 unknown）
        (
            _HEAD + 'for (n,) in conn.execute("SELECT 1"):\n'
            '    conn.execute("DELETE FROM t")',
            "write",
        ),
        # 常量重绑定后写 SQL ⇒ write（旧常量不得掩护新值）
        (_HEAD + 'sql = "SELECT 1"\nsql = "DELETE FROM t"\nconn.execute(sql)', "write"),
        # with 里写 SQL ⇒ write
        (_WITH_RO_WRITE, "write"),
    ],
)
def test_dynamic_or_write_shapes_stay_unproven_or_write(source, expected):
    """拒绝面明确：动态来源 / 普通连接 / 循环里写 SQL 都拿不到 ``read``."""
    assert classify_code_exec(source) == expected, source


@pytest.mark.parametrize(
    "body",
    [
        'for (n,) in conn.execute("SELECT 1"): print(n)',
        'with conn.execute("SELECT 1") as cur:\n    print(cur.fetchall())',
        't = "t"\nprint(conn.execute(f"SELECT * FROM {t}").fetchall())',
        'sql = "SELECT 1"\nprint(conn.execute(sql).fetchall())',
    ],
)
def test_readonly_query_on_protected_db_passes_without_card_any_spelling(
    protected, body
):
    """同一只读查询的四种写法，读保护库都 **放行 + 留痕**（不再因写法发 P0 卡）."""
    db = f"file:{protected}/audit.db?mode=ro"
    src = (
        "import sqlite3\n"
        f'conn = sqlite3.connect("{db}", uri=True)\n'
        f"{body}"
    )
    cmd = "python3 - <<'PY'\n" + src + "\nPY"
    r = check_command(cmd)
    assert not r.blocked, f"只读查询不该被拦：{r.reason}"
    assert r.decision == "allow" and r.category == "self_modify"
    assert "ro URI" in r.reason


def test_proven_read_multi_unit_still_escalates(protected):
    """只读证明只覆盖那段源码：同一命令里还有别的段 ⇒ 不放行（既有不变式）."""
    src = (
        "import sqlite3\n"
        f'conn = sqlite3.connect("file:{protected}/audit.db?mode=ro", uri=True)\n'
        'print(conn.execute("SELECT 1").fetchall())'
    )
    r = check_command(f"python3 -c {shlex.quote(src)} ; touch {protected}/x")
    assert r.blocked and r.category == "self_modify"


# ── E. 文案 key 中英对齐（新增两条 reason 走 locales）───────────────────────


def test_new_locale_keys_exist_in_both_languages():
    from shepherd.locales import LocaleManager

    for key in ("security.code_exec_unproven_pass", "security.code_exec_write_pass"):
        for lang in ("en", "zh"):
            text = LocaleManager(lang).t(
                key, form="script", verdict="unknown", summary="python3 x.py"
            )
            assert text != key, f"{lang} 缺 {key}"
            for placeholder in ("{form}", "{verdict}", "{summary}"):
                assert placeholder not in text, f"{lang} {key} 占位符未替换"
