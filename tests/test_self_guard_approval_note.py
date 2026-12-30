"""批准提示随工具结果返回 · SelfGuard approval note in the tool result (#572).

设计文档 · Design: docs/security/self-guard.md §7.4

问题：``decision="approval"`` 的调用被用户批准后，三个工具（terminal / write_file /
patch）只是「继续执行」，返回文本里没有任何「已获批准」的痕迹 ⇒ 模型回答用户
「没弹审批卡」（拒绝 / 超时那条路本来就有文案，批准这条路什么都不说 —— 不对称）。

契约：批准后把 ``format_block_message(guard, approved=True)``（= 批准提示）**prepend**
到本次调用的最终结果 —— 成功 / 失败 / 非零退出 / 后台启动 都算；拒绝 / 超时那条路
（``approved=False``）的等待文案逐字不变。提示至少含：中英双语「已获用户批准 /
本次执行」＋ 动作名。
"""

from __future__ import annotations

import importlib

import pytest

from shepherd.security.self_guard import (
    APPROVAL_NOTE_SENTENCE,
    GuardResult,
    approval_action_name,
    check_command,
    format_approval_note,
    format_block_message,
    prepend_approval_note,
    set_session,
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """隔离审计库 / 保护目录 / 会话上下文（绝不碰生产库）."""
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit-test" / "audit.db"))
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "home"))
    monkeypatch.setenv(
        "SHEPHERD_SELFGUARD_PROTECTED_DIRS", str(tmp_path / "protected")
    )
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")
    monkeypatch.delenv("SHEPHERD_FLOW_MODE", raising=False)
    set_session("", "")
    yield
    set_session("", "")


# ── 提示文本本身 · The note itself ──────────────────────────────────────


def test_format_approval_note_states_approval_and_action_name():
    """批准提示必须含：中英双语「已获用户批准 / 本次执行」＋ 动作名，且不写「拦截」."""
    r = check_command("kill 12345")
    assert r.blocked and r.decision == "approval"
    note = format_approval_note(r)
    assert "已获用户批准" in note and "User approved" in note
    assert "本次执行" in note and "executing this time" in note
    assert approval_action_name(r) in note, "动作名要如实（终端 kill = self.process）"
    assert "Blocked" not in note and "🚫" not in note, "批准后是放行，不该再写「拦截」"


def test_format_block_message_approved_is_the_approval_note():
    """``approved=True`` 与批准提示同源；``approved=False`` 的既有输出逐字不变."""
    r = check_command("kill 12345")
    assert format_block_message(r, approved=True) == format_approval_note(r)
    assert APPROVAL_NOTE_SENTENCE in format_approval_note(r)
    assert format_approval_note(r).endswith(APPROVAL_NOTE_SENTENCE)

    waiting = format_block_message(r, approved=False)
    assert "🚫 SelfGuard 拦截 · Blocked by SelfGuard" in waiting
    assert "⏳ 已发送审批卡等待用户决策" in waiting
    assert "批准后才执行" in waiting
    assert APPROVAL_NOTE_SENTENCE not in waiting
    assert waiting == format_block_message(r), "默认值仍是拒绝 / 等待那条路"


def test_prepend_approval_note_is_noop_for_empty_note():
    """没走审批 ⇒ 结果逐字不变；走了审批 ⇒ 提示在最前."""
    assert prepend_approval_note("", "body") == "body"
    assert prepend_approval_note("NOTE", "body") == "NOTE\nbody"


# ── 替身装置 · Test stand-ins ───────────────────────────────────────────


def _approval_guard(category: str = "self_process") -> GuardResult:
    """一枚 ``decision="approval"`` 的判据结果（用来驱动工具的每条返回路径）."""
    return GuardResult(
        blocked=True, category=category, decision="approval",
        reason="测试替身 · test stand-in",
        replacement="等审批 · wait for approval",
        operator="alice", operator_role="standard",
    )


def _spy_format_block_message(monkeypatch, module) -> list[dict]:
    """包住工具模块里的 ``format_block_message``，记录被调参数.

    判据是「批准分支**真的**调了 approved=True」—— 以前这条路没有任何调用方
    （死分支），把这条断言写死是为了它别再退化回去。
    """
    from shepherd.security import self_guard as sg

    seen: list[dict] = []
    real = sg.format_block_message

    def _spy(guard, **kw):
        seen.append({"approved": kw.get("approved", False), "category": guard.category})
        return real(guard, **kw)

    monkeypatch.setattr(module, "format_block_message", _spy)
    return seen


def _approver(result: bool):
    async def _decide(*_args, **_kwargs):
        return result
    return _decide


# ── terminal ────────────────────────────────────────────────────────────


async def test_terminal_approved_success_prepends_note(tmp_path, monkeypatch):
    """terminal：批准后成功路径的结果带批准提示（prepend 在最前）＋ 真的执行了."""
    terminal_mod = importlib.import_module("shepherd.tools.terminal")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(terminal_mod, "check_command", lambda cmd: _approval_guard())
    monkeypatch.setattr(terminal_mod, "request_code_modify_approval", _approver(True))
    seen = _spy_format_block_message(monkeypatch, terminal_mod)

    out = await terminal_mod._handler("echo approved-hello")

    assert seen and seen[0]["approved"] is True, "批准分支必须调 approved=True"
    assert "已获用户批准" in out and "User approved" in out
    assert "self.process" in out
    assert "approved-hello" in out, "命令照旧真执行"
    assert out.index("已获用户批准") < out.index("approved-hello"), "提示必须 prepend 在最前"


async def test_terminal_approved_nonzero_exit_prepends_note(tmp_path, monkeypatch):
    """terminal：批准后**退出码非 0** 也带批准提示（不能只改成功路径）."""
    terminal_mod = importlib.import_module("shepherd.tools.terminal")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(terminal_mod, "check_command", lambda cmd: _approval_guard())
    monkeypatch.setattr(terminal_mod, "request_code_modify_approval", _approver(True))

    out = await terminal_mod._handler("exit 3")

    assert "[exit code: 3]" in out
    assert "已获用户批准" in out
    assert out.index("已获用户批准") < out.index("[exit code: 3]")


async def test_terminal_approved_bad_workdir_prepends_note(tmp_path, monkeypatch):
    """terminal：批准后 workdir 不存在那条早期 return 也带批准提示."""
    terminal_mod = importlib.import_module("shepherd.tools.terminal")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(terminal_mod, "check_command", lambda cmd: _approval_guard())
    monkeypatch.setattr(terminal_mod, "request_code_modify_approval", _approver(True))

    out = await terminal_mod._handler("echo x", workdir=str(tmp_path / "missing-dir"))

    assert "Error: workdir is not a directory" in out
    assert "已获用户批准" in out
    assert out.index("已获用户批准") < out.index("Error: workdir")


async def test_terminal_approved_background_start_prepends_note(tmp_path, monkeypatch):
    """terminal：批准后**后台启动**那条 return 也带批准提示."""
    from shepherd.tools import proc_registry

    terminal_mod = importlib.import_module("shepherd.tools.terminal")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    registry = proc_registry.ProcRegistry(proc_dir=tmp_path / "proc")
    proc_registry.set_registry(registry)
    monkeypatch.setattr(terminal_mod, "check_command", lambda cmd: _approval_guard())
    monkeypatch.setattr(terminal_mod, "request_code_modify_approval", _approver(True))
    try:
        out = await terminal_mod._handler("true", background=True)
    finally:
        for record in registry.list_records():
            try:
                registry.kill(record.proc_id)
            except proc_registry.ProcHandleError:
                pass
        proc_registry.reset_registry()

    assert "已起后台任务" in out
    assert "已获用户批准" in out and "self.process" in out
    assert out.index("已获用户批准") < out.index("已起后台任务")


async def test_terminal_rejected_keeps_waiting_message(tmp_path, monkeypatch):
    """terminal：拒绝 / 超时分支（approved=False）仍含原来的等待提示，且无批准提示."""
    terminal_mod = importlib.import_module("shepherd.tools.terminal")
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(ws))
    monkeypatch.setattr(terminal_mod, "check_command", lambda cmd: _approval_guard())
    monkeypatch.setattr(terminal_mod, "request_code_modify_approval", _approver(False))

    out = await terminal_mod._handler("echo nope")

    assert "⏳ 已发送审批卡等待用户决策" in out
    assert "批准后才执行" in out
    assert "已获用户批准" not in out


# ── write_file ──────────────────────────────────────────────────────────


async def test_write_file_approved_success_prepends_note(tmp_path, monkeypatch):
    """write_file：批准后写入成功路径带批准提示（写入内容本身不含提示）."""
    write_file_mod = importlib.import_module("shepherd.tools.write_file")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(
        write_file_mod, "check_path", lambda target, tool: _approval_guard("self_modify")
    )
    monkeypatch.setattr(write_file_mod, "request_code_modify_approval", _approver(True))
    seen = _spy_format_block_message(monkeypatch, write_file_mod)

    out = await write_file_mod._handler("notes/x.txt", "hello-note")

    assert seen and seen[0]["approved"] is True
    assert "Written" in out
    assert "已获用户批准" in out and "code.modify" in out
    assert out.index("已获用户批准") < out.index("Written")
    written = (tmp_path / "notes" / "x.txt").read_text(encoding="utf-8")
    assert written == "hello-note", "批准提示只进工具返回文本，不写进文件内容"


async def test_write_file_approved_write_error_prepends_note(tmp_path, monkeypatch):
    """write_file：批准后**写入失败**那条 return（路径是目录）也带批准提示."""
    write_file_mod = importlib.import_module("shepherd.tools.write_file")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(
        write_file_mod, "check_path", lambda target, tool: _approval_guard("self_modify")
    )
    monkeypatch.setattr(write_file_mod, "request_code_modify_approval", _approver(True))
    (tmp_path / "adir").mkdir()

    out = await write_file_mod._handler("adir", "x")

    assert "path is a directory" in out
    assert "已获用户批准" in out
    assert out.index("已获用户批准") < out.index("path is a directory")


async def test_write_file_rejected_keeps_waiting_message(tmp_path, monkeypatch):
    """write_file：拒绝 / 超时分支仍含等待提示，且文件一个字没写."""
    write_file_mod = importlib.import_module("shepherd.tools.write_file")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(
        write_file_mod, "check_path", lambda target, tool: _approval_guard("self_modify")
    )
    monkeypatch.setattr(write_file_mod, "request_code_modify_approval", _approver(False))

    out = await write_file_mod._handler("notes/y.txt", "nope")

    assert "⏳ 已发送审批卡等待用户决策" in out
    assert "已获用户批准" not in out
    assert not (tmp_path / "notes" / "y.txt").exists()


# ── patch ───────────────────────────────────────────────────────────────


async def test_patch_approved_success_prepends_note(tmp_path, monkeypatch):
    """patch：批准后修改成功路径带批准提示（文件内容本身不含提示）."""
    patch_mod = importlib.import_module("shepherd.tools.patch_tool")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    target = tmp_path / "code.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    monkeypatch.setattr(
        patch_mod, "check_path", lambda target, tool: _approval_guard("self_modify")
    )
    monkeypatch.setattr(patch_mod, "request_code_modify_approval", _approver(True))
    seen = _spy_format_block_message(monkeypatch, patch_mod)

    out = await patch_mod.patch(str(target), "beta", "gamma")

    assert seen and seen[0]["approved"] is True
    assert "Modified" in out
    assert "已获用户批准" in out and "code.modify" in out
    assert out.index("已获用户批准") < out.index("Modified")
    assert target.read_text(encoding="utf-8") == "alpha\ngamma\n"


async def test_patch_approved_no_match_prepends_note(tmp_path, monkeypatch):
    """patch：批准后**未找到匹配文本**那条 return 也带批准提示."""
    patch_mod = importlib.import_module("shepherd.tools.patch_tool")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    target = tmp_path / "code.txt"
    target.write_text("alpha\n", encoding="utf-8")
    monkeypatch.setattr(
        patch_mod, "check_path", lambda target, tool: _approval_guard("self_modify")
    )
    monkeypatch.setattr(patch_mod, "request_code_modify_approval", _approver(True))

    out = await patch_mod.patch(str(target), "zzz", "y")

    assert "No match found" in out
    assert "已获用户批准" in out
    assert out.index("已获用户批准") < out.index("No match found")


async def test_patch_rejected_keeps_waiting_message(tmp_path, monkeypatch):
    """patch：拒绝 / 超时分支仍含等待提示，且文件未被改写."""
    patch_mod = importlib.import_module("shepherd.tools.patch_tool")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    target = tmp_path / "code.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    monkeypatch.setattr(
        patch_mod, "check_path", lambda target, tool: _approval_guard("self_modify")
    )
    monkeypatch.setattr(patch_mod, "request_code_modify_approval", _approver(False))

    out = await patch_mod.patch(str(target), "beta", "gamma")

    assert "⏳ 已发送审批卡等待用户决策" in out
    assert "已获用户批准" not in out
    assert target.read_text(encoding="utf-8") == "alpha\nbeta\n"
