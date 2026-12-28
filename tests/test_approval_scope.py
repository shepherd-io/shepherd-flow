"""审批作用域 · 模式键与可记忆判定（0.8.0 · #213 · M1）.

设计文档 · Design: docs/design/approval-scope.md §4.2 / §4.3 / §5 / §10.2.

覆盖 · Coverage:
  - §4.3 归一化样例逐行断言（cd … python3 -c / mode=ro / sqlite3 CLI / heredoc /
    只读 PRAGMA / cp / 无证据读 / 脚本扫描不完整 / pkill / git push）
  - §5.1 硬门槛（tool / action / category / target_class / 目录级命中 / 写信号 /
    扫描完整 / requester）
  - §5.2 只读证据闭集（ro / select / readverb / none）
  - §5.3 扫描完整（脚本读不到 / 超 64 KiB / 源码为空 / heredoc 未闭合 / 命令超长 /
    嵌套内联 / 未解析路径）
  - §4.2 归一化细则（承载段 / 路径归一 / 多重命中不同保护根 / 键 ≤512 / 不含正文）
  - §10.2 #12（键不含正文 + 同形状变体同键）与 #13（read 证明不经过 grant 路径）

断言全部是**不变式**（可记忆闭集 / 不可记忆闭集 / 键形状），不冻结卡片文案。
"""

from __future__ import annotations

import os
import shlex

import pytest

from shepherd.approval.pattern import (
    EVIDENCE_CLOSED,
    FORM_CLOSED,
    PATTERN_KEY_MAX,
    derive_scope_hint,
)
from shepherd.paths import get_framework_root
from shepherd.security import self_guard as sg
from shepherd.security.self_guard import GuardResult

FRAMEWORK_SRC = os.path.join(get_framework_root(), "src")


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    """隔离 HOME / SHEPHERD_HOME / 保护目录 / 审计库 + 显式 platform-admin 身份。"""
    home = tmp_path / "home"
    data = home / ".shepherd" / "data"
    data.mkdir(parents=True)
    shome = tmp_path / "shome"
    prof = shome / "profiles" / "muyangren"
    prof.mkdir(parents=True)
    (prof / "profile.yaml").write_text("role: platform-admin\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHEPHERD_HOME", str(shome))
    monkeypatch.setenv("SHEPHERD_PROFILE", "muyangren")
    monkeypatch.setenv(
        "SHEPHERD_SELFGUARD_PROTECTED_DIRS", f"{data}:{FRAMEWORK_SRC}"
    )
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit-test" / "audit.db"))
    monkeypatch.delenv("SHEPHERD_LANGUAGE", raising=False)
    sg.set_session("oc_scope", "muyangren")
    sg.set_session_id("ses-scope-1")
    yield {"home": home, "data": data, "shome": shome, "tmp": tmp_path}
    sg.set_session("", "")
    sg.set_session_id("")


def _approval_result(
    matched: str = "",
    *,
    target_class: str = "other",
    category: str = "self_modify",
) -> GuardResult:
    """合成一条「审批档」GuardResult（给 guard 自己放行的命令行形态做纯函数断言）."""
    return GuardResult(
        blocked=True,
        category=category,
        decision="approval",
        reason="synthetic approval fixture",
        matched=matched,
        mode="production",
        operator="muyangren",
        operator_role="platform-admin",
        target_class=target_class,
    )


def _select_inline(data: str, db: str = "runtime.db") -> str:
    """§4.3 样例 1：cd 前缀 + python3 -c 非 ro 连接 + SELECT（走到审批的典型形状）."""
    return (
        f"cd {data} && python3 -c \"import sqlite3; "
        f"c=sqlite3.connect('{db}'); "
        "print(c.execute('SELECT * FROM sessions').fetchall())\""
    )


# ── §4.3 归一化样例 ─────────────────────────────────────────────────────────


def test_sample_cd_python_inline_select(_env):
    """§4.3 样例 1：``cd <data> && python3 -c "… SELECT …"`` ⇒ python3|c|data|select."""
    data = str(_env["data"])
    cmd = _select_inline(data)
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval", "典型卡：审批档 code.modify"
    assert r.category == "self_modify" and r.target_class == "other"

    hint = derive_scope_hint("terminal", cmd, r)
    assert hint is not None
    assert hint.pattern_key == "self_modify|python3|c|~/.shepherd/data|select"
    assert (hint.verb, hint.form, hint.target, hint.evidence) == (
        "python3", "c", "~/.shepherd/data", "select",
    )
    assert hint.session_id == "ses-scope-1"
    assert hint.profile == "muyangren"
    assert hint.form in FORM_CLOSED and hint.evidence in EVIDENCE_CLOSED
    # 人话标签：有 pattern、无命令正文（I7）
    assert "python3" in hint.pattern_label and "~/.shepherd/data" in hint.pattern_label
    assert "SELECT" in hint.pattern_label
    assert "sessions" not in hint.pattern_label
    assert "sqlite3" not in hint.pattern_label


def test_sample_mode_ro_evidence(_env):
    """§4.3 样例 2：命令含 ``mode=ro`` ⇒ evidence=ro（次序在 select 之前）.

    注意：只读代码证明（#170 棘轮）现在能证出这种 ``cd … && python3 -c`` 的
    ``mode=ro`` 连接 ⇒ guard 直接 **allow**，不弹卡（§5.5：证明优先于 grant）；
    样例断言用「审批档」结果测模式键派生本身（I2）。
    """
    data = str(_env["data"])
    cmd = (
        f"cd {data} && python3 -c \"import sqlite3; "
        "c=sqlite3.connect('file:memory.db?mode=ro',uri=True); "
        "print(c.execute('SELECT 1').fetchall())\""
    )
    real = sg.check_command(cmd)
    assert not real.blocked and real.decision == "allow", "mode=ro 只读连接：guard 直接放行"
    assert derive_scope_hint("terminal", cmd, real) is None, "allow 档永不派生 hint（I2）"

    synthetic = _approval_result()
    hint = derive_scope_hint("terminal", cmd, synthetic)
    assert hint is not None
    assert hint.pattern_key == "self_modify|python3|c|~/.shepherd/data|ro"
    assert hint.evidence == "ro"


def test_sample_sqlite3_cli_select(_env):
    """§4.3 样例 3：``sqlite3 <data>/runtime.db 'SELECT …'`` ⇒ sqlite3|cli|…|select.

    注意：当前 guard 把 sqlite3 CLI 的纯查询直接 **allow**（读永远放行）——
    它其实走不到审批；样例断言用「审批档」结果测模式键派生本身（I2）。
    """
    data = str(_env["data"])
    cmd = f"sqlite3 {data}/runtime.db 'SELECT count(*) FROM sessions'"
    real = sg.check_command(cmd)
    assert not real.blocked and real.decision == "allow", "sqlite3 纯查询：guard 直接放行"
    assert derive_scope_hint("terminal", cmd, real) is None, "allow 档永不派生 hint（I2）"

    synthetic = _approval_result(f"{data}/runtime.db")
    hint = derive_scope_hint("terminal", cmd, synthetic)
    assert hint is not None
    assert hint.pattern_key == (
        "self_modify|sqlite3|cli|~/.shepherd/data/runtime.db|select"
    )
    assert hint.form == "cli" and hint.evidence == "select"


def test_sample_heredoc_select(_env):
    """§4.3 样例 4：heredoc 内 SELECT ⇒ python3|heredoc|<db>|select."""
    data = str(_env["data"])
    cmd = (
        "python3 - <<'EOF'\n"
        "import sqlite3\n"
        f"conn = sqlite3.connect('{data}/flow.db')\n"
        "print(conn.execute('SELECT 1').fetchall())\n"
        "EOF"
    )
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    hint = derive_scope_hint("terminal", cmd, r)
    assert hint is not None
    assert hint.pattern_key == (
        "self_modify|python3|heredoc|~/.shepherd/data/flow.db|select"
    )
    assert hint.form == "heredoc" and hint.evidence == "select"


def test_sample_sqlite3_cli_readonly_pragma(_env):
    """§4.3 样例 5：只读 PRAGMA 白名单内 ⇒ evidence=select（与 _classify_sql 同源）."""
    data = str(_env["data"])
    cmd = f"sqlite3 {data}/runtime.db 'PRAGMA table_info(sessions)'"
    hint = derive_scope_hint("terminal", cmd, _approval_result(f"{data}/runtime.db"))
    assert hint is not None
    assert hint.pattern_key == (
        "self_modify|sqlite3|cli|~/.shepherd/data/runtime.db|select"
    )
    assert hint.evidence == "select"


def test_sample_cp_write_ineligible(_env):
    """§4.3 样例 6：``cp -p <data>/flow.db <data>/backups/x`` ⇒ 不可记忆（写目标）."""
    data = str(_env["data"])
    cmd = f"cp -p {data}/flow.db {data}/backups/x"
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    assert derive_scope_hint("terminal", cmd, r) is None


def test_sample_python_read_without_evidence_ineligible(_env):
    """§4.3 样例 7：``python3 -c "print(open('x').read())"`` ⇒ 不可记忆（evidence=none）."""
    data = str(_env["data"])
    cmd = f"cd {data} && python3 -c \"print(open('x').read())\""
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    probe = sg.scope_probe(cmd)
    assert not probe.ro_uri and not probe.select_trace
    assert derive_scope_hint("terminal", cmd, r) is None


def test_sample_bash_missing_script_ineligible(_env):
    """§4.3 样例 8：脚本读不到 ⇒ 不可记忆（扫描不完整）."""
    data = str(_env["data"])
    cmd = f"bash {_env['tmp']}/missing.sh {data}/x"
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    probe = sg.scope_probe(cmd)
    assert not probe.scan_complete
    assert "script_unscanned" in probe.scan_gaps
    assert derive_scope_hint("terminal", cmd, r) is None


def test_sample_pkill_ineligible(_env):
    """§4.3 样例 9：``pkill -f pull_all.sh`` ⇒ 不可记忆（category=self_process）."""
    cmd = "pkill -f pull_all.sh"
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    assert r.category == "self_process"
    assert derive_scope_hint("terminal", cmd, r) is None


def test_sample_git_push_ineligible(_env):
    """§4.3 样例 10：``git push origin main`` ⇒ 不可记忆（target_class=remote）."""
    cmd = "git push origin main"
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    assert r.target_class == "remote"
    assert derive_scope_hint("terminal", cmd, r) is None


# ── §10.2 #12 / #13 ────────────────────────────────────────────────────────


def test_key_has_no_command_body_and_variants_share_key(_env):
    """§10.2 #12：换列名 / 换空白 / 换引号 ⇒ 同一个键；键不含正文 / SQL 全文."""
    data = str(_env["data"])
    variants = [
        _select_inline(data),
        (
            f"cd {data} && python3 -c 'import sqlite3;  c = sqlite3.connect(\"runtime.db\");"
            "  print(c.execute(\"SELECT   id, name   FROM sessions\").fetchall())'"
        ),
        (
            f"cd {data} && python3 -c \"import sqlite3; \\\n"
            "c=sqlite3.connect('runtime.db'); \\\n"
            "rows=c.execute('SELECT count(*) FROM sessions').fetchall(); print(rows)\""
        ),
    ]
    keys = set()
    for cmd in variants:
        r = sg.check_command(cmd)
        assert r.blocked and r.decision == "approval", cmd
        hint = derive_scope_hint("terminal", cmd, r)
        assert hint is not None, cmd
        keys.add(hint.pattern_key)
    assert len(keys) == 1, f"同形状变体必须同键: {keys}"
    key = next(iter(keys))
    assert key == "self_modify|python3|c|~/.shepherd/data|select"
    assert len(key) <= PATTERN_KEY_MAX
    # I7：键里没有命令正文 / SQL 全文 / 源码 / 表名 / 时间戳
    for forbidden in (
        "sessions", "sqlite3", "SELECT", "connect", "fetchall", "runtime.db",
        "print", "import", "row", "id, name",
    ):
        assert forbidden not in key, f"键泄漏正文片段: {forbidden!r} in {key!r}"


def test_read_verdict_never_reaches_grant_path(_env):
    """§10.2 #13：被 AST 证明只读的命令走 allow（不查 / 不经 grant 路径）。"""
    data = str(_env["data"])
    cmd = (
        "python3 -c \"import sqlite3; "
        f"c=sqlite3.connect('file:{data}/flow.db?mode=ro',uri=True); "
        "print(c.execute('SELECT 1').fetchall())\""
    )
    r = sg.check_command(cmd)
    assert not r.blocked and r.decision == "allow", "read 证明成立 ⇒ 直接 allow"
    # 即便影子看起来「可记忆」（ro + select + 命中 data），也不派生 hint / 不落 grant
    probe = sg.scope_probe(cmd)
    assert probe.ro_uri and probe.select_trace and probe.hits
    assert derive_scope_hint("terminal", cmd, r) is None


# ── §5.2 只读证据闭集 ───────────────────────────────────────────────────────


def test_evidence_readverb_closed_set(_env):
    """readverb 闭集：``cat`` / ``grep`` 在集内；``awk`` 不在集内 ⇒ none."""
    data = str(_env["data"])
    db = f"{data}/flow.db"
    for cmd in (f"cat {db}", f"grep needle {db}", f"head -n 5 {db}"):
        hint = derive_scope_hint("terminal", cmd, _approval_result(db))
        assert hint is not None, cmd
        assert hint.evidence == "readverb", cmd
        assert hint.verb in ("cat", "grep", "head")
    # awk 可 system() ⇒ 不在 readverb 集内，且无 SQL 痕迹 ⇒ none ⇒ 不可记忆
    hint = derive_scope_hint("terminal", f"awk '{{print}}' {db}", _approval_result(db))
    assert hint is None


def test_evidence_select_only_from_readonly_pragma_whitelist(_env):
    """只读 PRAGMA 白名单与 ``_classify_sql`` 同一份：白名单内 select，写型 ⇒ 写信号."""
    data = str(_env["data"])
    db = f"{data}/runtime.db"
    ok_cmds = (
        f"sqlite3 {db} 'PRAGMA table_info(sessions)'",
        f"sqlite3 {db} 'PRAGMA index_list(sessions)'",
        f"sqlite3 {db} '.tables'",
        f"sqlite3 {db} '.schema'",
    )
    for cmd in ok_cmds:
        hint = derive_scope_hint("terminal", cmd, _approval_result(db))
        assert hint is not None and hint.evidence == "select", cmd

    write_cmds = (
        f"sqlite3 {db} 'PRAGMA journal_mode = WAL'",
        f"sqlite3 {db} 'PRAGMA writable_schema = ON'",
        f"sqlite3 {db} 'PRAGMA synchronous = OFF'",
    )
    for cmd in write_cmds:
        assert derive_scope_hint("terminal", cmd, _approval_result(db)) is None, cmd


def test_unlisted_pragma_is_not_select_evidence(_env):
    """未知 PRAGMA（不在只读白名单）⇒ 不算 select 证据 ⇒ 无证据 ⇒ 不可记忆."""
    data = str(_env["data"])
    db = f"{data}/runtime.db"
    cmd = f"sqlite3 {db} 'PRAGMA cache_spill'"
    hint = derive_scope_hint("terminal", cmd, _approval_result(db))
    assert hint is None


# ── §5.1 硬门槛 / §5.4 不可记忆清单 ─────────────────────────────────────────


def test_hard_gate_tool_name_must_be_terminal(_env):
    data = str(_env["data"])
    cmd = _select_inline(data)
    r = sg.check_command(cmd)
    assert derive_scope_hint("write_file", cmd, r) is None


def test_hard_gate_action_must_be_code_modify(_env):
    """§5.1 #1：其他审批动作（self.process 等）一律 once."""
    data = str(_env["data"])
    cmd = _select_inline(data)
    r = sg.check_command(cmd)
    assert sg.approval_action_name(r) == "code.modify"
    # 合成一个 category=self_process 的结果 ⇒ action=self.process ⇒ 不可记忆
    other = _approval_result(f"{data}/x", category="self_process")
    assert sg.approval_action_name(other) == "self.process"
    assert derive_scope_hint("terminal", cmd, other) is None


def test_hard_gate_target_class_must_be_other(_env):
    """§5.1 #4 / X4：框架源码（framework）虽同走审批，但不可记忆."""
    fsrc = FRAMEWORK_SRC
    cmd = (
        "python3 -c \"import sqlite3; "
        f"c=sqlite3.connect('{fsrc}/shepherd/cli.py'); "
        "print(c.execute('SELECT 1').fetchall())\""
    )
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    assert r.target_class == "framework"
    assert derive_scope_hint("terminal", cmd, r) is None


def test_hard_gate_hit_must_be_dir_level(_env):
    """§5.1 #5：命中是保护文件（铁底线）⇒ guard 直接 deny，且即便合成审批档结果
    也不可记忆（``hits[0].kind == "file"`` 硬门槛）."""
    audit = os.path.join(str(_env["tmp"]), "audit-test", "audit.db")
    cmd = f"python3 -c \"print(open('{audit}').read())\""
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "deny" and r.target_class == "protected_file"
    p = sg.scope_probe(cmd)
    assert p.hits and p.hits[0][1] == "file"
    assert derive_scope_hint("terminal", cmd, r) is None
    assert derive_scope_hint("terminal", cmd, _approval_result(audit)) is None


def test_write_signals_ineligible(_env):
    """§5.1 #6 / X2：写信号（cp / 写 SQL / 重定向 / chmod / sqlite3 写）⇒ 不可记忆."""
    data = str(_env["data"])
    cases = [
        # 写目标（写动词）
        f"cp -p {data}/flow.db {data}/backups/x",
        f"chmod 777 {data}/flow.db",
        # SQL 写关键字（命令文本）
        (
            "python3 -c \"import sqlite3; "
            f"c=sqlite3.connect('{data}/x.db'); c.execute('UPDATE t SET a=1')\""
        ),
        # 重定向写
        (
            "python3 -c \"import sqlite3; "
            f"c=sqlite3.connect('{data}/x.db'); print(c.execute('SELECT 1'))\" "
            f"> {data}/out.txt"
        ),
        # sqlite3 直连写
        f"sqlite3 {data}/flow.db 'INSERT INTO t VALUES (1)'",
    ]
    for cmd in cases:
        r = sg.check_command(cmd)
        assert r.blocked and r.decision == "approval", cmd
        probe = sg.scope_probe(cmd)
        assert (
            probe.write_target
            or probe.sqlite3_write
            or probe.write_sql_word
            or probe.write_pragma
            or probe.verdict == "write"
        ), cmd
        assert derive_scope_hint("terminal", cmd, r) is None, cmd


def test_unknown_without_evidence_ineligible(_env):
    """X1：unknown 且无只读证据（shutil.copy / 无 SELECT 的代码）⇒ 不可记忆."""
    data = str(_env["data"])
    cmd = f"python3 -c \"import shutil; shutil.copy('/a','{data}/x')\""
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    assert derive_scope_hint("terminal", cmd, r) is None


def test_no_protected_hit_ineligible(_env):
    """命中保护对象是本模块的前提；没有命中 ⇒ 不可记忆（即便合成审批结果）."""
    cmd = "python3 -c \"print('SELECT 1')\""
    assert derive_scope_hint("terminal", cmd, _approval_result("")) is None


# ── §5.3 扫描完整（scan_complete） ──────────────────────────────────────────


def test_scan_incomplete_script_unreadable_and_too_large(_env):
    """§5.3：脚本读不到 / 超 64 KiB ⇒ 扫描不完整 ⇒ 不可记忆."""
    data = str(_env["data"])
    missing = f"bash {_env['tmp']}/nope.sh {data}/x"
    p = sg.scope_probe(missing)
    assert not p.scan_complete and "script_unscanned" in p.scan_gaps

    big = str(_env["tmp"] / "big.sh")
    with open(big, "w", encoding="utf-8") as fh:
        fh.write("#" * (64 * 1024 + 16) + "\n")
    cmd = f"bash {big} {data}/x"
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    p = sg.scope_probe(cmd)
    assert not p.scan_complete and "script_unscanned" in p.scan_gaps
    assert derive_scope_hint("terminal", cmd, r) is None


def test_scan_incomplete_source_unavailable(_env):
    """§5.3：脚本文件 / -m / 取不到源 ⇒ 不完整 ⇒ 不可记忆."""
    data = str(_env["data"])
    script = str(_env["tmp"] / "ok.sh")
    with open(script, "w", encoding="utf-8") as fh:
        fh.write(f"echo {data}/flow.db\n")
    cmd = f"bash {script}"
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    p = sg.scope_probe(cmd)
    assert not p.scan_complete and "source_unavailable" in p.scan_gaps
    assert derive_scope_hint("terminal", cmd, r) is None

    # -m 模块形态同样取不到源
    mod = f"python3 -m mytool {data}/flow.db"
    p = sg.scope_probe(mod)
    assert not p.scan_complete and "source_unavailable" in p.scan_gaps


def test_scan_incomplete_heredoc_unclosed(_env):
    """§5.3：heredoc 未闭合 ⇒ 取源截断 ⇒ 不可记忆."""
    data = str(_env["data"])
    cmd = (
        "python3 - <<'EOF'\n"
        "import sqlite3\n"
        f"c = sqlite3.connect('{data}/flow.db')\n"
        "print(c.execute('SELECT 1').fetchall())\n"
    )
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    p = sg.scope_probe(cmd)
    assert not p.scan_complete and "heredoc_unclosed" in p.scan_gaps
    assert derive_scope_hint("terminal", cmd, r) is None


def test_scan_incomplete_command_too_long(_env):
    """§5.3：命令长度 > 64 KiB ⇒ 不可记忆."""
    data = str(_env["data"])
    cmd = (
        "python3 -c \"import sqlite3; "
        f"c=sqlite3.connect('{data}/flow.db'); print(c.execute('SELECT 1'))\" # "
        + "x" * (64 * 1024)
    )
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    p = sg.scope_probe(cmd)
    assert not p.scan_complete and "command_too_long" in p.scan_gaps
    assert derive_scope_hint("terminal", cmd, r) is None


def test_scan_incomplete_nested_inline(_env):
    """§5.3：嵌套内联承载段（``bash -c 'python3 -c …'``）⇒ 扫描只看一层 ⇒ 不可记忆."""
    data = str(_env["data"])
    inner = (
        "python3 -c \"import sqlite3; "
        f"c=sqlite3.connect('{data}/flow.db'); print(c.execute('SELECT 1').fetchall())\""
    )
    cmd = f"bash -c {shlex.quote(inner)}"
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    p = sg.scope_probe(cmd)
    assert not p.scan_complete and "nested_inline" in p.scan_gaps
    assert derive_scope_hint("terminal", cmd, r) is None


def test_unresolved_path_ineligible(_env):
    """§4.2 细则 4 / §5.3：命中路径来自未解析形态（``$X`` / 通配）⇒ 不可记忆."""
    data = str(_env["data"])
    for suffix in ("$X", "*"):
        cmd = (
            "python3 -c \"import sqlite3; "
            f"c=sqlite3.connect('{data}/x.db'); print(c.execute('SELECT 1').fetchall())\" "
            f"{data}/{suffix}"
        )
        r = sg.check_command(cmd)
        assert r.blocked and r.decision == "approval", cmd
        p = sg.scope_probe(cmd)
        assert p.unresolved_hit, cmd
        assert derive_scope_hint("terminal", cmd, r) is None, cmd


# ── §4.2 归一化细则 ─────────────────────────────────────────────────────────


def test_multi_root_hits_ineligible(_env):
    """§4.2 细则 5：命中落在不同保护根（data + framework src）⇒ 不可记忆."""
    data = str(_env["data"])
    cmd = (
        "python3 -c \"import sqlite3; "
        f"c=sqlite3.connect('{data}/x.db'); print(c.execute('SELECT 1').fetchall())\" "
        f"{FRAMEWORK_SRC}/x"
    )
    r = sg.check_command(cmd)
    assert r.blocked and r.decision == "approval"
    p = sg.scope_probe(cmd)
    assert len(p.hit_roots) == 2
    assert derive_scope_hint("terminal", cmd, r) is None


def test_target_keeps_depth_and_home_abbreviation(_env):
    """§4.2 细则 2：保留相对深度（db ≠ data 根），家目录前缀换成 ``~``."""
    data = str(_env["data"])
    deep = (
        "python3 -c \"import sqlite3; "
        f"c=sqlite3.connect('{data}/runtime.db'); "
        "print(c.execute('SELECT 1').fetchall())\""
    )
    root_cmd = _select_inline(data)
    h_deep = derive_scope_hint("terminal", deep, sg.check_command(deep))
    h_root = derive_scope_hint("terminal", root_cmd, sg.check_command(root_cmd))
    assert h_deep is not None and h_root is not None
    assert h_deep.target == "~/.shepherd/data/runtime.db"
    assert h_root.target == "~/.shepherd/data"
    assert h_deep.pattern_key != h_root.pattern_key


def test_key_length_bound(_env):
    """§4.2 细则 6：键长度上限 512 字符."""
    # 超长 target 路径（正常路径不可能超，但门槛必须在）
    from shepherd.approval import pattern as P

    long_target = "~/" + "a" * (PATTERN_KEY_MAX + 100)
    key = f"self_modify|python3|c|{long_target}|select"
    assert len(key) > PATTERN_KEY_MAX
    # 用合成查询验证 derive 对超长键返回 None（通过 mock probe）
    data = str(_env["data"])
    cmd = _select_inline(data)
    r = sg.check_command(cmd)
    real_probe = sg.scope_probe
    long_probe = sg.ScopeProbe(
        verb="python3", form="c", source="x",
        hits=((data + "/" + "a" * (PATTERN_KEY_MAX + 10), "dir"),),
        hit_roots=(data,), select_trace=True, scan_complete=True,
    )
    try:
        sg.scope_probe = lambda _c: long_probe
        assert P.derive_scope_hint("terminal", cmd, r) is None
    finally:
        sg.scope_probe = real_probe
    assert len("self_modify|python3|c|~/.shepherd/data|select") < PATTERN_KEY_MAX


def test_verb_prefix_normalization():
    """§4.2 verb：去前导 sudo / NAME=VAL / nohup / env / nice / timeout N / stdbuf / command."""
    cases = {
        "sudo python3 -c 'print(1)'": "python3",
        "FOO=1 BAR=2 python3 -c 'print(1)'": "python3",
        "nohup python3 -c 'print(1)'": "python3",
        "env FOO=1 python3 -c 'print(1)'": "python3",
        "nice -n 5 python3 -c 'print(1)'": "python3",
        "nice -10 python3 -c 'print(1)'": "python3",
        "timeout 30 python3 -c 'print(1)'": "python3",
        "timeout 5s python3 -c 'print(1)'": "python3",
        "stdbuf -oL -eL python3 -c 'print(1)'": "python3",
        "command python3 -c 'print(1)'": "python3",
        "/usr/bin/python3 -c 'print(1)'": "python3",
    }
    for seg, expected in cases.items():
        assert sg._probe_verb(seg) == expected, seg


# ── §5.1 #8 / X7：profile 与会话上下文 ───────────────────────────────────────


def test_session_and_profile_fields(_env):
    """ScopeHint 的 session_id / profile 来自 self_guard 会话上下文（fail-closed）."""
    data = str(_env["data"])
    cmd = _select_inline(data)
    r = sg.check_command(cmd)

    # session id 未知（CLI / cron 回合）：still 可给 always（session_id 空串）
    sg.set_session_id("")
    hint = derive_scope_hint("terminal", cmd, r)
    assert hint is not None and hint.session_id == ""

    sg.set_session_id("ses-2")
    hint = derive_scope_hint("terminal", cmd, r)
    assert hint is not None and hint.session_id == "ses-2"

    # requester 口径兼容 ``agent:<profile>`` 与裸 profile id
    sg.set_session("oc_scope", "agent:alice")
    hint = derive_scope_hint("terminal", cmd, r)
    assert hint is not None and hint.profile == "alice"

    # requester 未知 / 空 ⇒ 不可记忆（X7 / I4）
    for raw in ("", "agent:unknown"):
        sg.set_session("oc_scope", raw)
        assert derive_scope_hint("terminal", cmd, r) is None, raw


def test_fail_closed_on_bad_inputs(_env):
    """I1：判不出来 / 异常 ⇒ None（绝不因为 scope 逻辑抛错而放过或卡死）."""
    assert derive_scope_hint("terminal", "", None) is None
    assert derive_scope_hint("terminal", None, None) is None
    data = str(_env["data"])
    cmd = _select_inline(data)
    r = sg.check_command(cmd)
    assert derive_scope_hint("terminal", cmd, None) is None
    assert derive_scope_hint("terminal", cmd, object()) is None
    assert derive_scope_hint("terminal", cmd, GuardResult()) is None  # allow 空结果
