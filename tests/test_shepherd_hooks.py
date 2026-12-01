"""内核工具钩子 · Shepherd core hooks —— pre/post tool call 契约测试.

守的不变式（删掉防线必须报红）：

① **配置分两层** —— Profile 只能选 ``id`` / ``matcher``；写 ``command`` /
   ``timeout_ms`` / ``fail_closed`` 必然 ``HookConfigError``。命令真源只在
   管理员注册表（``$SHEPHERD_HOME/hooks/registry.yaml``）。
② **注册表校验** —— 未知事件 / 缺字段 / 相对命令 / 不存在 / ``hooks/bin`` 之外
   （含符号链接逃逸）/ world-writable / 超时越界，全部拒绝。
③ **决策语义** —— allow / block / exit 2 / 非法输出 / 非零退出 / 超时，按
   ``fail_closed`` 与 ``fail_open`` 分别裁决。
④ **pre block 不执行** —— 工具 0 次、不播报 ``tool_called`` / ``tool_done``、
   不计数，但模型**收到明确阻断文本**（不静默、不假装执行）。
⑤ **post 只观测** —— 失败不改变工具结果；多个 post 全部执行。
⑥ **超时杀进程组** —— 子进程启动的后台孙进程也不能活下来。
⑦ **审计只写元数据** —— ``hook_audit`` 里不得出现参数 / 结果原文。
⑧ **未启用 = 接线前** —— ``hooks.enabled`` 缺失 / false 时不加载注册表、不跑
   Hook、审计 0 行。
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from shepherd.core.hooks import (
    ADMIN_UID_ENV,
    ALLOWED_EVENTS,
    DEFAULT_ADMIN_UID,
    HookConfigError,
    HookDecision,
    HookPlan,
    HookRunner,
    MAX_STDOUT_BYTES,
    digest_value,
    load_hook_registry,
    parse_hook_decision,
    resolve_hook_plan,
    trusted_admin_uid,
)
from shepherd.core.loop import _execute_tool_with_hooks, agent_loop
from shepherd.security.audit import AuditLogger
from shepherd.tools.registry import ToolRegistry

PRE = "pre_tool_call"
POST = "post_tool_call"


# ── 测试夹具 · Fixtures / helpers ────────────────────────────────────


@pytest.fixture()
def hooks_home(tmp_path, monkeypatch):
    """把实例目录整体摘到临时目录（注册表 = $SHEPHERD_HOME/hooks/…）。"""
    home = tmp_path / "shepherd-home"
    (home / "hooks" / "bin").mkdir(parents=True)
    # 部署要求 0755（umask 0002 的系统上 mkdir 会给出 0775）—— 测试同样按部署形态落盘
    for directory in (home, home / "hooks", home / "hooks" / "bin"):
        directory.chmod(0o755)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    # 属主校验（生产默认 root）：测试文件由当前用户创建，所以把「受信任管理员」
    # 显式设为当前 uid —— 这样正常路径可跑，而「非受信任属主」用例只要显式传
    # trusted_uid=0 即可模拟。
    monkeypatch.setenv("SHEPHERD_HOOKS_ADMIN_UID", str(os.geteuid()))
    monkeypatch.delenv("SHEPHERD_WORKSPACE", raising=False)
    return home


def _script(bin_dir: Path, name: str, body: str, mode: int = 0o755) -> str:
    """写一个 sh 钩子脚本 · Write a /bin/sh hook script."""
    path = bin_dir / name
    path.write_text("#!/bin/sh\nset -u\n" + body, encoding="utf-8")
    path.chmod(mode)
    return str(path)


def _registry(path: Path, hooks: dict, version: int = 1) -> Path:
    path.write_text(
        yaml.safe_dump({"version": version, "hooks": hooks}, sort_keys=False),
        encoding="utf-8",
    )
    # 部署形态：注册表 0644（umask 0002 会写出 0664，那是 group-writable = 拒收）
    path.chmod(0o644)
    return path


def _spec(exe: str, event: str = PRE, timeout_ms: int = 2000, **extra) -> dict:
    body = {"event": event, "command": [exe], "timeout_ms": timeout_ms}
    body.update(extra)
    return body


def _runner(
    config: dict,
    *,
    profile: str = "test",
    session_id: str = "s-test",
    audit: AuditLogger | None = None,
) -> HookRunner:
    return HookRunner.from_profile_config(
        profile=profile,
        config=config,
        session_id=session_id,
        audit_logger=audit,
    )


def _tool_registry(calls: list[str]) -> ToolRegistry:
    """真实 ToolRegistry + 一个会记账的 ``probe`` 工具（参数全可选）。"""
    registry = ToolRegistry()

    async def _probe(text: str = "", **_ignored: object) -> str:
        calls.append(text)
        return f"probe:{text}"

    registry.register(
        {
            "name": "probe",
            "description": "probe tool",
            "input_schema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
            },
            "handler": _probe,
        }
    )
    return registry


class _Recorder:
    """最小 reporter：只记被播报了什么（不需要真状态机）。"""

    def __init__(self) -> None:
        self.called: list[str] = []
        self.done: list[str] = []

    def tool_called(self, tool_name, args=None, *, force=False, call_id=""):
        self.called.append(tool_name)

    def tool_done(
        self, tool_name, args=None, *, elapsed_ms=0, result="", force=False, call_id=""
    ):
        self.done.append(tool_name)


# ── ① 决策解析 · Decision semantics ─────────────────────────────────


class TestDecisionParsing:
    @pytest.mark.parametrize(
        ("exit_code", "stdout", "fail_closed", "action", "message_part"),
        [
            (0, '{"action": "allow"}', True, "allow", ""),
            (0, "", True, "allow", ""),
            (0, "{}", True, "allow", ""),
            (0, '{"action": "block", "message": "生产库写入被 Hook 阻断"}', True, "block", "生产库写入"),
            (0, '{"decision": "block", "reason": "prod db"}', True, "block", "prod db"),
            (0, '{"decision": "approve"}', True, "allow", ""),
            (2, "", True, "block", "exit 2"),
            (2, '{"message": "stop it"}', True, "block", "stop it"),
            (1, "boom", True, "block", "non_zero_exit"),
            (1, "boom", False, "allow", "fail_open"),
            (0, "not-json", True, "block", "invalid_output"),
            (0, "not-json", False, "allow", "fail_open"),
            (0, '{"action": "nonsense"}', True, "block", "invalid_output"),
        ],
    )
    def test_exit_codes_and_payloads(self, exit_code, stdout, fail_closed, action, message_part):
        decision = parse_hook_decision(
            exit_code=exit_code, stdout=stdout, fail_closed=fail_closed, hook_id="h"
        )
        assert isinstance(decision, HookDecision)
        assert decision.action == action
        assert message_part in decision.message

    def test_timeout_follows_fail_closed(self):
        blocked = parse_hook_decision(
            exit_code=None, stdout="", fail_closed=True, hook_id="h", status="timeout"
        )
        assert blocked.action == "block"
        assert "timeout" in blocked.message

        allowed = parse_hook_decision(
            exit_code=None, stdout="", fail_closed=False, hook_id="h", status="timeout"
        )
        assert allowed.action == "allow"
        assert allowed.status == "timeout"

    def test_block_message_is_truncated(self):
        decision = parse_hook_decision(
            exit_code=0,
            stdout=json.dumps({"action": "block", "message": "x" * 5000}),
            fail_closed=True,
            hook_id="h",
        )
        assert decision.action == "block"
        assert len(decision.message) < 600


# ── ② 注册表校验 · Registry validation ──────────────────────────────


class TestRegistryValidation:
    def test_valid_registry(self, hooks_home):
        exe = _script(hooks_home / "hooks" / "bin", "guard", "cat >/dev/null\n")
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"guard": _spec(exe, timeout_ms=1500, fail_closed=True, description="d")},
        )
        specs = load_hook_registry()
        assert set(specs) == {"guard"}
        spec = specs["guard"]
        assert spec.event == PRE
        assert spec.command == (exe,)
        assert spec.timeout_ms == 1500
        assert spec.fail_closed is True
        assert spec.description == "d"

    def test_missing_registry(self, hooks_home):
        with pytest.raises(HookConfigError, match="not found"):
            load_hook_registry()

    def test_bad_version(self, hooks_home):
        exe = _script(hooks_home / "hooks" / "bin", "guard", "true\n")
        _registry(hooks_home / "hooks" / "registry.yaml", {"guard": _spec(exe)}, version=2)
        with pytest.raises(HookConfigError, match="version"):
            load_hook_registry()

    def test_missing_event(self, hooks_home):
        exe = _script(hooks_home / "hooks" / "bin", "guard", "true\n")
        body = _spec(exe)
        body.pop("event")
        _registry(hooks_home / "hooks" / "registry.yaml", {"guard": body})
        with pytest.raises(HookConfigError, match="event"):
            load_hook_registry()

    def test_unknown_event(self, hooks_home):
        exe = _script(hooks_home / "hooks" / "bin", "guard", "true\n")
        _registry(
            hooks_home / "hooks" / "registry.yaml", {"guard": _spec(exe, event="agent_start")}
        )
        with pytest.raises(HookConfigError, match="event must be one of"):
            load_hook_registry()

    def test_unknown_registry_key(self, hooks_home):
        exe = _script(hooks_home / "hooks" / "bin", "guard", "true\n")
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"guard": {**_spec(exe), "commnad": [exe]}},
        )
        with pytest.raises(HookConfigError, match="unknown keys"):
            load_hook_registry()

    def test_command_as_shell_string_rejected(self, hooks_home):
        exe = _script(hooks_home / "hooks" / "bin", "guard", "true\n")
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"guard": {"event": PRE, "command": f"{exe} --flag"}},
        )
        with pytest.raises(HookConfigError, match="array"):
            load_hook_registry()

    def test_relative_command_rejected(self, hooks_home):
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"guard": {"event": PRE, "command": ["guard.sh"]}},
        )
        with pytest.raises(HookConfigError, match="absolute path"):
            load_hook_registry()

    def test_env_var_command_rejected(self, hooks_home):
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"guard": {"event": PRE, "command": ["$AGENT_HOOKS/guard.sh"]}},
        )
        with pytest.raises(HookConfigError, match="absolute path"):
            load_hook_registry()

    def test_missing_executable_rejected(self, hooks_home):
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"guard": {"event": PRE, "command": [str(hooks_home / "hooks" / "bin" / "nope")]}},
        )
        with pytest.raises(HookConfigError, match="does not exist"):
            load_hook_registry()

    def test_path_outside_bin_rejected(self, hooks_home):
        outside = hooks_home / "hooks" / "guard.sh"
        outside.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        outside.chmod(0o755)
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"guard": {"event": PRE, "command": [str(outside)]}},
        )
        with pytest.raises(HookConfigError, match="outside"):
            load_hook_registry()

    def test_symlink_escape_rejected(self, hooks_home):
        outside = hooks_home / "outside.sh"
        outside.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        outside.chmod(0o755)
        link = hooks_home / "hooks" / "bin" / "sneaky"
        link.symlink_to(outside)
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"guard": {"event": PRE, "command": [str(link)]}},
        )
        with pytest.raises(HookConfigError, match="outside"):
            load_hook_registry()

    def test_world_writable_executable_rejected(self, hooks_home):
        exe = _script(hooks_home / "hooks" / "bin", "guard", "true\n", mode=0o777)
        _registry(hooks_home / "hooks" / "registry.yaml", {"guard": _spec(exe)})
        with pytest.raises(HookConfigError, match="world-writable"):
            load_hook_registry()

    def test_world_writable_registry_rejected(self, hooks_home):
        exe = _script(hooks_home / "hooks" / "bin", "guard", "true\n")
        reg = _registry(hooks_home / "hooks" / "registry.yaml", {"guard": _spec(exe)})
        reg.chmod(0o666)
        with pytest.raises(HookConfigError, match="world-writable"):
            load_hook_registry()

    @pytest.mark.parametrize("timeout_ms", [50, 30_001, "5000", True])
    def test_bad_timeout_rejected(self, hooks_home, timeout_ms):
        exe = _script(hooks_home / "hooks" / "bin", "guard", "true\n")
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"guard": {"event": PRE, "command": [exe], "timeout_ms": timeout_ms}},
        )
        with pytest.raises(HookConfigError, match="timeout_ms"):
            load_hook_registry()


# ── ②b 部署可信度 · Trusted ownership & write bits ──────────────────
#
# 威胁模型：智能体以部署用户身份运行。任何它能改写（属主是它、或 group/world
# 可写）的注册表 / 脚本 / 目录 ⇒ 下一次 run 就能加载任意命令。生产默认只信任
# root（uid 0）；非 root 部署用 SHEPHERD_HOOKS_ADMIN_UID 显式声明管理员。


class TestTrustedOwnership:
    def _valid(self, hooks_home) -> str:
        exe = _script(hooks_home / "hooks" / "bin", "guard", "cat >/dev/null\n")
        _registry(hooks_home / "hooks" / "registry.yaml", {"guard": _spec(exe)})
        return exe

    @staticmethod
    def _pretend_root_owned(monkeypatch, *paths) -> None:
        """把指定路径伪装成 root 拥有 —— 无需真 root 即可隔离出「某一个面不可信」。"""
        targets = {os.path.realpath(os.fspath(p)) for p in paths}
        real_stat = os.stat

        def fake_stat(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            try:
                key = os.path.realpath(os.fspath(path))
            except TypeError:  # pragma: no cover - fd 调用
                return st
            if key in targets:
                return os.stat_result(
                    (
                        st.st_mode,
                        st.st_ino,
                        st.st_dev,
                        st.st_nlink,
                        0,
                        st.st_gid,
                        st.st_size,
                        st.st_atime,
                        st.st_mtime,
                        st.st_ctime,
                    )
                )
            return st

        monkeypatch.setattr(os, "stat", fake_stat)

    # -- 权限位 -------------------------------------------------------

    def test_group_writable_registry_rejected(self, hooks_home):
        self._valid(hooks_home)
        (hooks_home / "hooks" / "registry.yaml").chmod(0o664)
        with pytest.raises(HookConfigError, match="group-writable"):
            load_hook_registry()

    def test_group_writable_executable_rejected(self, hooks_home):
        exe = self._valid(hooks_home)
        Path(exe).chmod(0o775)
        with pytest.raises(HookConfigError, match="group-writable"):
            load_hook_registry()

    def test_group_writable_hooks_dir_rejected(self, hooks_home):
        self._valid(hooks_home)
        (hooks_home / "hooks").chmod(0o775)
        try:
            with pytest.raises(HookConfigError, match="hooks directory is group-writable"):
                load_hook_registry()
        finally:
            (hooks_home / "hooks").chmod(0o755)

    def test_group_writable_bin_dir_rejected(self, hooks_home):
        self._valid(hooks_home)
        (hooks_home / "hooks" / "bin").chmod(0o775)
        try:
            with pytest.raises(HookConfigError, match="hooks/bin directory is group-writable"):
                load_hook_registry()
        finally:
            (hooks_home / "hooks" / "bin").chmod(0o755)

    # -- 属主 ---------------------------------------------------------

    @pytest.mark.skipif(os.geteuid() == 0, reason="root 无法模拟「属主不是 root」")
    def test_agent_owned_registry_rejected_under_root_policy(self, hooks_home):
        """生产默认 trusted_uid=0 —— ubuntu 拥有的注册表必须被拒。"""
        self._valid(hooks_home)
        with pytest.raises(HookConfigError, match="trusted administrator uid"):
            load_hook_registry(trusted_uid=DEFAULT_ADMIN_UID)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root 无法模拟「属主不是 root」")
    def test_agent_owned_executable_rejected_under_root_policy(self, hooks_home, monkeypatch):
        exe = self._valid(hooks_home)
        assert os.stat(exe).st_uid == os.geteuid() != 0
        # 目录与注册表都伪造成 root-owned ⇒ 只剩可执行文件不可信
        self._pretend_root_owned(
            monkeypatch,
            hooks_home,
            hooks_home / "hooks",
            hooks_home / "hooks" / "bin",
            hooks_home / "hooks" / "registry.yaml",
        )
        with pytest.raises(HookConfigError, match=r"command\[0\] is owned by uid"):
            load_hook_registry(trusted_uid=DEFAULT_ADMIN_UID)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root 无法模拟「属主不是 root」")
    def test_agent_owned_hooks_dir_rejected_under_root_policy(self, hooks_home, monkeypatch):
        """目录属主能删/换里面的文件 ⇒ 目录也必须可信（不只是文件）。"""
        self._valid(hooks_home)
        self._pretend_root_owned(monkeypatch, hooks_home / "hooks" / "registry.yaml")
        with pytest.raises(HookConfigError, match="hooks directory is owned by uid"):
            load_hook_registry(trusted_uid=DEFAULT_ADMIN_UID)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root 无法模拟「属主不是 root」")
    def test_agent_owned_bin_dir_rejected_under_root_policy(self, hooks_home, monkeypatch):
        self._valid(hooks_home)
        # 注册表与 hooks/ 目录伪造成 root-owned，bin/ 保持当前用户拥有
        self._pretend_root_owned(
            monkeypatch, hooks_home / "hooks", hooks_home / "hooks" / "registry.yaml"
        )
        with pytest.raises(HookConfigError, match="hooks/bin directory is owned by uid"):
            load_hook_registry(trusted_uid=DEFAULT_ADMIN_UID)

    def test_explicit_trusted_uid_allows_current_owner(self, hooks_home):
        """显式信任当前 uid（非 root 部署）⇒ 正常加载。"""
        self._valid(hooks_home)
        specs = load_hook_registry(trusted_uid=os.geteuid())
        assert set(specs) == {"guard"}

    # -- 环境变量 -----------------------------------------------------

    def test_default_trusted_uid_is_root(self, monkeypatch):
        monkeypatch.delenv(ADMIN_UID_ENV, raising=False)
        assert trusted_admin_uid() == DEFAULT_ADMIN_UID == 0

    def test_trusted_uid_env_is_read(self, monkeypatch):
        monkeypatch.setenv(ADMIN_UID_ENV, str(os.geteuid()))
        assert trusted_admin_uid() == os.geteuid()

    @pytest.mark.parametrize("raw", ["ubuntu", "-1", "1.5", "+0"])
    def test_bad_trusted_uid_env_rejected(self, monkeypatch, raw):
        monkeypatch.setenv(ADMIN_UID_ENV, raw)
        with pytest.raises(HookConfigError, match="non-negative integer uid"):
            trusted_admin_uid()

    def test_plan_uses_env_trusted_uid(self, hooks_home):
        """Profile 只选 id；deploy 环境变量决定信任谁（不读 Profile）。"""
        exe = _script(hooks_home / "hooks" / "bin", "guard", "cat >/dev/null\n")
        _registry(hooks_home / "hooks" / "registry.yaml", {"guard": _spec(exe)})
        plan = resolve_hook_plan({"hooks": {"enabled": True, PRE: [{"id": "guard"}]}})
        assert plan.enabled and [b.spec.id for b in plan.pre] == ["guard"]


# ── ③ Profile 选择 · Profile-side surface ───────────────────────────


class TestProfilePlan:
    def _setup(self, hooks_home, event: str = PRE):
        exe = _script(hooks_home / "hooks" / "bin", "guard", "cat >/dev/null\n")
        _registry(hooks_home / "hooks" / "registry.yaml", {"guard": _spec(exe, event=event)})
        return exe

    def test_valid_plan_with_matcher(self, hooks_home):
        self._setup(hooks_home)
        plan = resolve_hook_plan(
            {"hooks": {"enabled": True, "pre_tool_call": [{"id": "guard", "matcher": "terminal"}]}}
        )
        assert isinstance(plan, HookPlan)
        assert plan.enabled is True
        assert [b.spec.id for b in plan.pre] == ["guard"]
        assert plan.pre[0].matches("terminal")
        assert not plan.pre[0].matches("write_file")
        assert not plan.pre[0].matches("terminal_extra")

    def test_matcher_is_fullmatch(self, hooks_home):
        self._setup(hooks_home)
        plan = resolve_hook_plan(
            {"hooks": {"enabled": True, "pre_tool_call": [{"id": "guard", "matcher": "term"}]}}
        )
        assert not plan.pre[0].matches("terminal")

    @pytest.mark.parametrize(
        "entry",
        [
            {"id": "guard", "command": ["/bin/sh"]},
            {"id": "guard", "timeout_ms": 5000},
            {"id": "guard", "fail_closed": False},
            {"id": "guard", "event": PRE},
        ],
    )
    def test_profile_must_not_define_command_fields(self, hooks_home, entry):
        self._setup(hooks_home)
        with pytest.raises(HookConfigError, match="profile may only select"):
            resolve_hook_plan({"hooks": {"enabled": True, "pre_tool_call": [entry]}})

    def test_profile_hooks_level_command_rejected(self, hooks_home):
        self._setup(hooks_home)
        with pytest.raises(HookConfigError, match="unknown keys"):
            resolve_hook_plan({"hooks": {"enabled": True, "command": ["/bin/sh"]}})

    def test_bad_matcher_rejected(self, hooks_home):
        self._setup(hooks_home)
        with pytest.raises(HookConfigError, match="matcher"):
            resolve_hook_plan(
                {"hooks": {"enabled": True, "pre_tool_call": [{"id": "guard", "matcher": "["}]}}
            )

    def test_unknown_id_rejected(self, hooks_home):
        self._setup(hooks_home)
        with pytest.raises(HookConfigError, match="not in the registry"):
            resolve_hook_plan(
                {"hooks": {"enabled": True, "pre_tool_call": [{"id": "missing"}]}}
            )

    def test_event_mismatch_rejected(self, hooks_home):
        self._setup(hooks_home, event=POST)
        with pytest.raises(HookConfigError, match="registered for"):
            resolve_hook_plan(
                {"hooks": {"enabled": True, "pre_tool_call": [{"id": "guard"}]}}
            )

    def test_disabled_plan_skips_registry(self, hooks_home):
        # 注册表根本不存在 —— 关闭态不许因此报错（回到接线前）
        assert resolve_hook_plan({"hooks": {"enabled": False, "pre_tool_call": [{"id": "x"}]}}) == HookPlan()

    def test_missing_enabled_means_disabled(self, hooks_home):
        assert resolve_hook_plan({"hooks": {"pre_tool_call": [{"id": "x"}]}}) == HookPlan()

    def test_no_hooks_key_means_disabled(self):
        assert resolve_hook_plan({"model": "x"}) == HookPlan()

    def test_enabled_without_selection_is_noop(self, hooks_home):
        plan = resolve_hook_plan({"hooks": {"enabled": True}})
        assert plan.enabled is False
        assert plan.pre == () and plan.post == ()


# ── ④⑤ 执行语义 · Execution semantics ───────────────────────────────


class TestPreAndPostExecution:
    def _with_hook(self, hooks_home, name: str, body: str, event: str = PRE, **extra):
        exe = _script(hooks_home / "hooks" / "bin", name, body)
        _registry(hooks_home / "hooks" / "registry.yaml", {name: _spec(exe, event=event, **extra)})
        return exe

    @pytest.mark.asyncio
    async def test_allow_executes_tool_once(self, hooks_home):
        self._with_hook(hooks_home, "guard", "cat >/dev/null\nprintf '%s' '{\"action\":\"allow\"}'\n")
        calls: list[str] = []
        registry = _tool_registry(calls)
        runner = _runner({"hooks": {"enabled": True, "pre_tool_call": [{"id": "guard"}]}})

        outcome = await _execute_tool_with_hooks(
            runner, registry, "probe", {"text": "hi"}, turn=1, call_id="c1"
        )
        assert outcome.blocked is False
        assert outcome.text == "probe:hi"
        assert calls == ["hi"]

    @pytest.mark.asyncio
    async def test_block_skips_tool_and_reports_reason(self, hooks_home):
        self._with_hook(
            hooks_home,
            "guard",
            "cat >/dev/null\nprintf '%s' '{\"decision\":\"block\",\"reason\":\"prod db write\"}'\n",
        )
        calls: list[str] = []
        started: list[str] = []
        runner = _runner({"hooks": {"enabled": True, "pre_tool_call": [{"id": "guard"}]}})

        outcome = await _execute_tool_with_hooks(
            runner,
            _tool_registry(calls),
            "probe",
            {"text": "x"},
            turn=1,
            call_id="c1",
            on_start=lambda: started.append("called"),
        )
        assert outcome.blocked is True
        assert calls == []            # 工具 0 次
        assert started == []          # 不播报「正在执行」
        assert outcome.text == "Hook guard blocked tool probe: prod db write"

    @pytest.mark.asyncio
    async def test_exit_2_blocks(self, hooks_home):
        self._with_hook(hooks_home, "guard", "cat >/dev/null\nexit 2\n")
        calls: list[str] = []
        runner = _runner({"hooks": {"enabled": True, "pre_tool_call": [{"id": "guard"}]}})
        outcome = await _execute_tool_with_hooks(
            runner, _tool_registry(calls), "probe", {}, turn=1, call_id="c1"
        )
        assert outcome.blocked is True
        assert calls == []

    @pytest.mark.asyncio
    async def test_timeout_fail_closed_blocks(self, hooks_home):
        self._with_hook(
            hooks_home, "slow", "cat >/dev/null\nsleep 3\nprintf '{\"action\":\"allow\"}'\n",
            timeout_ms=150, fail_closed=True,
        )
        calls: list[str] = []
        runner = _runner({"hooks": {"enabled": True, "pre_tool_call": [{"id": "slow"}]}})
        outcome = await _execute_tool_with_hooks(
            runner, _tool_registry(calls), "probe", {}, turn=1, call_id="c1"
        )
        assert outcome.blocked is True
        assert "timeout" in outcome.text
        assert calls == []

    @pytest.mark.asyncio
    async def test_timeout_fail_open_allows(self, hooks_home):
        self._with_hook(
            hooks_home, "slow", "cat >/dev/null\nsleep 3\nprintf '{\"action\":\"allow\"}'\n",
            timeout_ms=150, fail_closed=False,
        )
        calls: list[str] = []
        runner = _runner({"hooks": {"enabled": True, "pre_tool_call": [{"id": "slow"}]}})
        outcome = await _execute_tool_with_hooks(
            runner, _tool_registry(calls), "probe", {"text": "go"}, turn=1, call_id="c1"
        )
        assert outcome.blocked is False
        assert outcome.text == "probe:go"
        assert calls == ["go"]

    @pytest.mark.asyncio
    async def test_timeout_kills_process_group(self, hooks_home, tmp_path):
        marker = tmp_path / "grandchild-marker"
        self._with_hook(
            hooks_home,
            "forker",
            f"cat >/dev/null\n( sleep 1; printf x > '{marker}' ) &\nsleep 5\n",
            timeout_ms=150,
        )
        calls: list[str] = []
        runner = _runner({"hooks": {"enabled": True, "pre_tool_call": [{"id": "forker"}]}})
        await _execute_tool_with_hooks(
            runner, _tool_registry(calls), "probe", {}, turn=1, call_id="c1"
        )
        await asyncio.sleep(1.4)  # 孙进程若没被杀，会在这里写出标记
        assert not marker.exists(), "超时后孙子进程仍存活 —— 进程组没被杀"

    @pytest.mark.asyncio
    async def test_two_pre_hooks_first_block_stops_chain(self, hooks_home, tmp_path):
        marker = tmp_path / "second-ran"
        block_exe = _script(
            hooks_home / "hooks" / "bin",
            "first",
            "cat >/dev/null\nprintf '%s' '{\"action\":\"block\",\"message\":\"no\"}'\n",
        )
        second_exe = _script(
            hooks_home / "hooks" / "bin",
            "second",
            f"cat >/dev/null\nprintf x > '{marker}'\nprintf '{{\"action\":\"allow\"}}'\n",
        )
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"first": _spec(block_exe), "second": _spec(second_exe)},
        )
        calls: list[str] = []
        runner = _runner(
            {
                "hooks": {
                    "enabled": True,
                    "pre_tool_call": [{"id": "first"}, {"id": "second"}],
                }
            }
        )
        outcome = await _execute_tool_with_hooks(
            runner, _tool_registry(calls), "probe", {}, turn=1, call_id="c1"
        )
        assert outcome.blocked is True
        assert calls == []
        assert not marker.exists(), "第一个 block 之后仍在执行后续 Hook"

    @pytest.mark.asyncio
    async def test_post_failure_does_not_change_result(self, hooks_home):
        self._with_hook(hooks_home, "audit", "cat >/dev/null\nexit 1\n", event=POST)
        calls: list[str] = []
        runner = _runner({"hooks": {"enabled": True, "post_tool_call": [{"id": "audit"}]}})
        outcome = await _execute_tool_with_hooks(
            runner, _tool_registry(calls), "probe", {"text": "keep"}, turn=1, call_id="c1"
        )
        assert outcome.blocked is False
        assert outcome.text == "probe:keep"
        assert calls == ["keep"]

    @pytest.mark.asyncio
    async def test_all_post_hooks_run(self, hooks_home, tmp_path):
        first = tmp_path / "post-1"
        second = tmp_path / "post-2"
        exe1 = _script(
            hooks_home / "hooks" / "bin", "p1",
            f"cat >/dev/null\nprintf x > '{first}'\nprintf '{{}}'\n", 
        )
        exe2 = _script(
            hooks_home / "hooks" / "bin", "p2",
            f"cat >/dev/null\nprintf x > '{second}'\nexit 3\n",
        )
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"p1": _spec(exe1, event=POST), "p2": _spec(exe2, event=POST)},
        )
        calls: list[str] = []
        runner = _runner(
            {"hooks": {"enabled": True, "post_tool_call": [{"id": "p1"}, {"id": "p2"}]}}
        )
        outcome = await _execute_tool_with_hooks(
            runner, _tool_registry(calls), "probe", {"text": "r"}, turn=1, call_id="c1"
        )
        assert outcome.text == "probe:r"
        assert first.exists() and second.exists(), "post Hook 没有全部执行"

    @pytest.mark.asyncio
    async def test_matcher_skips_other_tools(self, hooks_home):
        self._with_hook(
            hooks_home, "guard",
            "cat >/dev/null\nprintf '%s' '{\"action\":\"block\",\"message\":\"never\"}'\n",
        )
        calls: list[str] = []
        runner = _runner(
            {"hooks": {"enabled": True, "pre_tool_call": [{"id": "guard", "matcher": "terminal"}]}}
        )
        outcome = await _execute_tool_with_hooks(
            runner, _tool_registry(calls), "probe", {"text": "ok"}, turn=1, call_id="c1"
        )
        assert outcome.blocked is False
        assert calls == ["ok"]

    @pytest.mark.asyncio
    async def test_literal_args_not_expanded(self, hooks_home, tmp_path):
        out = tmp_path / "argv.txt"
        exe = _script(
            hooks_home / "hooks" / "bin",
            "argv",
            f"cat >/dev/null\nprintf '%s\\n' \"$@\" > '{out}'\nprintf '{{\"action\":\"allow\"}}'\n",
        )
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"argv": {"event": PRE, "command": [exe, "$AGENT_HOOKS/path"]}},
        )
        calls: list[str] = []
        runner = _runner({"hooks": {"enabled": True, "pre_tool_call": [{"id": "argv"}]}})
        await _execute_tool_with_hooks(
            runner, _tool_registry(calls), "probe", {}, turn=1, call_id="c1"
        )
        assert out.read_text(encoding="utf-8").strip() == "$AGENT_HOOKS/path"

    @pytest.mark.asyncio
    async def test_env_whitelist(self, hooks_home, tmp_path, monkeypatch):
        dump = tmp_path / "env.txt"
        exe = _script(
            hooks_home / "hooks" / "bin",
            "env",
            f"cat >/dev/null\nenv | sort > '{dump}'\nprintf '{{\"action\":\"allow\"}}'\n",
        )
        _registry(hooks_home / "hooks" / "registry.yaml", {"env": _spec(exe)})
        monkeypatch.setenv("SHEPHERD_API_KEY", "SECRET-KEY")
        monkeypatch.setenv("FEISHU_APP_SECRET", "SECRET-TOKEN")

        calls: list[str] = []
        runner = _runner({"hooks": {"enabled": True, "pre_tool_call": [{"id": "env"}]}})
        await _execute_tool_with_hooks(
            runner, _tool_registry(calls), "probe", {}, turn=1, call_id="c1"
        )
        text = dump.read_text(encoding="utf-8")
        assert "SECRET-KEY" not in text
        assert "SECRET-TOKEN" not in text
        assert "SHEPHERD_PROFILE=test" in text
        assert "SHEPHERD_HOOK_ID=env" in text
        assert "SHEPHERD_HOOK_EVENT=pre_tool_call" in text

    @pytest.mark.asyncio
    async def test_stdout_is_bounded(self, hooks_home):
        # 输出 1.5 MiB 也不该把内存吃穿；决策仍可解析
        exe = _script(
            hooks_home / "hooks" / "bin",
            "loud",
            "cat >/dev/null\nawk 'BEGIN{for(i=0;i<3000;i++) printf \"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\"}'\n",
        )
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"loud": {**_spec(exe), "fail_closed": False}},
        )
        calls: list[str] = []
        runner = _runner({"hooks": {"enabled": True, "pre_tool_call": [{"id": "loud"}]}})
        outcome = await _execute_tool_with_hooks(
            runner, _tool_registry(calls), "probe", {}, turn=1, call_id="c1"
        )
        # 非法 JSON（且被截断到 64 KiB）⇒ fail_open 放行；关键是没有把 190KB+ 全读进来
        assert outcome.blocked is False
        assert calls == [""]
        assert MAX_STDOUT_BYTES == 64 * 1024


# ── ⑦ 审计 · Audit trail ────────────────────────────────────────────


class TestHookAudit:
    @pytest.mark.asyncio
    async def test_audit_has_metadata_only(self, hooks_home, tmp_path):
        exe = _script(
            hooks_home / "hooks" / "bin",
            "guard",
            "cat >/dev/null\nprintf '%s' '{\"action\":\"block\",\"message\":\"blocked because secret\"}'\n",
        )
        _registry(hooks_home / "hooks" / "registry.yaml", {"guard": _spec(exe)})
        audit = AuditLogger(str(tmp_path / "audit.db"))
        caller = _runner(
            {"hooks": {"enabled": True, "pre_tool_call": [{"id": "guard"}]}},
            audit=audit,
        )

        secret_arg = "SUPER-SECRET-ARG"
        await _execute_tool_with_hooks(
            caller, _tool_registry([]), "probe", {"text": secret_arg}, turn=2, call_id="c9"
        )

        rows = audit.get_hook_audit(session_id="s-test")
        assert len(rows) == 1
        row = rows[0]
        assert row["hook_id"] == "guard"
        assert row["event"] == PRE
        assert row["tool_name"] == "probe"
        assert row["decision"] == "block"
        assert row["status"] == "ok"
        assert row["exit_code"] == 0
        assert row["args_digest"] == digest_value({"text": secret_arg})
        assert row["args_digest"].startswith("sha256:")
        assert row["result_digest"] == ""
        # 🔴 原文绝不落库
        dumped = json.dumps(row, ensure_ascii=False, default=str)
        assert secret_arg not in dumped
        # 阻断原因（截断后）可以留
        assert "blocked because secret" in row["message_preview"]

    @pytest.mark.asyncio
    async def test_post_audit_records_status_and_digests(self, hooks_home, tmp_path):
        exe = _script(hooks_home / "hooks" / "bin", "audit", "cat >/dev/null\nprintf '{}'\n")
        _registry(
            hooks_home / "hooks" / "registry.yaml", {"audit": _spec(exe, event=POST)}
        )
        audit = AuditLogger(str(tmp_path / "audit.db"))
        caller = _runner(
            {"hooks": {"enabled": True, "post_tool_call": [{"id": "audit"}]}},
            audit=audit,
        )
        await _execute_tool_with_hooks(
            caller, _tool_registry([]), "probe", {"text": "SENSITIVE"}, turn=1, call_id="c1"
        )
        rows = audit.get_hook_audit()
        assert len(rows) == 1
        row = rows[0]
        assert row["event"] == POST
        assert row["status"] == "ok"
        assert row["result_digest"] == digest_value("probe:SENSITIVE")
        dumped = json.dumps(row, ensure_ascii=False)
        assert "SENSITIVE" not in dumped

    @pytest.mark.asyncio
    async def test_timeout_is_audited(self, hooks_home, tmp_path):
        exe = _script(hooks_home / "hooks" / "bin", "slow", "cat >/dev/null\nsleep 3\n")
        _registry(
            hooks_home / "hooks" / "registry.yaml",
            {"slow": {**_spec(exe), "timeout_ms": 120}},
        )
        audit = AuditLogger(str(tmp_path / "audit.db"))
        caller = _runner(
            {"hooks": {"enabled": True, "pre_tool_call": [{"id": "slow"}]}}, audit=audit
        )
        await _execute_tool_with_hooks(
            caller, _tool_registry([]), "probe", {}, turn=1, call_id="c1"
        )
        rows = audit.get_hook_audit()
        assert rows and rows[0]["status"] == "timeout"
        assert rows[0]["decision"] == "block"      # fail_closed 默认 true
        assert rows[0]["error_type"] == "timeout"


# ── ⑥ agent_loop 接线 · Loop wiring ─────────────────────────────────


def _tool_call(name: str, params: dict, call_id: str = "t1") -> dict:
    return {
        "content": "",
        "tool_calls": [{"id": call_id, "name": name, "input": params}],
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }


def _text_response(text: str) -> dict:
    return {"content": text, "tool_calls": [], "usage": {"input_tokens": 10, "output_tokens": 3}}


class _CapturingLLM:
    def __init__(self, responses: list[dict]) -> None:
        self._responses = responses
        self.snapshots: list[list[dict]] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, **kwargs):
        self.snapshots.append(copy.deepcopy(messages))
        return self._responses[len(self.snapshots) - 1]


async def _run_loop(responses, registry, config_extra=None, reporter=None):
    llm = _CapturingLLM(responses)
    config = {"model": "test-model", "base_url": "http://localhost", "max_turns": 4}
    config.update(config_extra or {})
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        result = await agent_loop(
            "go", config, registry=registry, reporter=reporter, profile="test"
        )
    return result, llm


def _tool_result_texts(snapshot: list[dict]) -> list[str]:
    out: list[str] = []
    for msg in snapshot:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                out.append(str(block.get("content", "")))
    return out


class TestAgentLoopWiring:
    @pytest.mark.asyncio
    async def test_pre_block_reaches_model_without_execution(self, hooks_home):
        exe = _script(
            hooks_home / "hooks" / "bin",
            "guard",
            "cat >/dev/null\nprintf '%s' '{\"action\":\"block\",\"message\":\"denied\"}'\n",
        )
        _registry(hooks_home / "hooks" / "registry.yaml", {"guard": _spec(exe)})
        calls: list[str] = []
        reporter = _Recorder()
        result, llm = await _run_loop(
            [_tool_call("probe", {"text": "x"}), _text_response("好的，我换个办法。")],
            _tool_registry(calls),
            {"hooks": {"enabled": True, "pre_tool_call": [{"id": "guard"}]}},
            reporter,
        )

        assert calls == []                       # 工具没执行
        assert reporter.called == []             # 不播报「正在执行」
        assert reporter.done == []               # 不播报结果
        carried = "\n".join(_tool_result_texts(llm.snapshots[1]))
        assert "Hook guard blocked tool probe: denied" in carried
        assert result == "好的，我换个办法。"

    @pytest.mark.asyncio
    async def test_allow_still_reports_and_runs(self, hooks_home):
        exe = _script(
            hooks_home / "hooks" / "bin", "ok", "cat >/dev/null\nprintf '{\"action\":\"allow\"}'\n"
        )
        _registry(hooks_home / "hooks" / "registry.yaml", {"ok": _spec(exe)})
        calls: list[str] = []
        reporter = _Recorder()
        result, llm = await _run_loop(
            [_tool_call("probe", {"text": "hello"}), _text_response("done")],
            _tool_registry(calls),
            {"hooks": {"enabled": True, "pre_tool_call": [{"id": "ok"}]}},
            reporter,
        )
        assert calls == ["hello"]
        assert reporter.called == ["probe"]
        assert reporter.done == ["probe"]
        assert "probe:hello" in "\n".join(_tool_result_texts(llm.snapshots[1]))
        assert result == "done"

    @pytest.mark.asyncio
    async def test_empty_input_branch_also_guarded(self, hooks_home):
        """``{}`` 分支（全可选参数工具）同样走 Hook —— 两个分支统一入口。"""
        exe = _script(
            hooks_home / "hooks" / "bin",
            "guard",
            "cat >/dev/null\nprintf '%s' '{\"action\":\"block\",\"message\":\"nope\"}'\n",
        )
        _registry(hooks_home / "hooks" / "registry.yaml", {"guard": _spec(exe)})
        calls: list[str] = []
        result, llm = await _run_loop(
            [_tool_call("probe", {}), _text_response("ok")],
            _tool_registry(calls),
            {"hooks": {"enabled": True, "pre_tool_call": [{"id": "guard"}]}},
            _Recorder(),
        )
        assert calls == []
        assert "Hook guard blocked tool probe: nope" in "\n".join(
            _tool_result_texts(llm.snapshots[1])
        )
        assert result == "ok"

    @pytest.mark.asyncio
    async def test_disabled_hooks_behave_as_before(self, hooks_home, tmp_path):
        # 注册表故意不存在：enabled=false 不该去加载它
        audit = AuditLogger(str(tmp_path / "audit.db"))
        calls: list[str] = []
        registry = _tool_registry(calls)
        registry._audit_logger = audit
        result, llm = await _run_loop(
            [_tool_call("probe", {"text": "plain"}), _text_response("done")],
            registry,
            {"hooks": {"enabled": False}},
            _Recorder(),
        )
        assert calls == ["plain"]
        assert "probe:plain" in "\n".join(_tool_result_texts(llm.snapshots[1]))
        assert result == "done"
        assert audit.get_hook_audit() == []

    @pytest.mark.asyncio
    async def test_invalid_config_fails_at_run_start(self, hooks_home):
        _registry(hooks_home / "hooks" / "registry.yaml", {})
        calls: list[str] = []
        with pytest.raises(HookConfigError):
            await _run_loop(
                [_text_response("never")],
                _tool_registry(calls),
                {"hooks": {"enabled": True, "pre_tool_call": [{"id": "ghost"}]}},
                _Recorder(),
            )
        assert calls == []

    def test_only_one_execute_call_site_in_loop(self):
        """两个分支必须走**同一个** hook-aware 入口（不再各自 registry.execute）。"""
        source = Path(__file__).resolve().parents[1].joinpath(
            "src", "shepherd", "core", "loop.py"
        ).read_text(encoding="utf-8")
        assert source.count("await registry.execute(") == 1
        assert source.count("await _execute_tool_with_hooks(") == 2
        assert ALLOWED_EVENTS == (PRE, POST)
