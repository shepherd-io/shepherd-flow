"""反模式守卫 · Anti-pattern guard —— 「为一种要跑模型的职责新写一套执行路径」。

判据（``docs/design/scheduling.md`` §1.2 / §1.3；ADR ``2026-09-27``）::

    反模式：为一种「要跑模型」的职责新写一套执行路径。
    判据：如果两个职责的差异**全部能用参数表达**，就不许新写路径。

本文件把这条判据变成**可执行断言**（而不是一句写在文档里的纪律），三件事：

  ① **源码级**：``src/`` 里出现绕过执行内核（``core/kernel.py``）的新模型调用点 ⇒ 红。
     PR 审查据此拦住反模式：要么改成一个 :class:`~shepherd.core.kernel.ExecutionSpec`
     声明，要么先改 §1.3 的表（缺的是新的**维度**）再写代码。
  ② **调用点级**：两个已迁移的调用方（定时任务智能体段、独立执行体内置驱动器）
     跑一轮时，模型调用栈的上一帧**必须**落在 ``core/kernel.py`` —— 防「表面接了内核、
     实际自己拼一份装配再调一轮」的绕通。
  ③ **守卫自身有效**：投一枚临时探针文件，守卫必须把它抓出来（否则守卫是摆设）。

允许列表里的每一处都写明**为什么它不算反模式**；新增一处都要先回答这个问题。
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path
from typing import Any

import pytest

from shepherd.core import kernel

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "shepherd"
KERNEL_PY = (SRC / "core" / "kernel.py").resolve()

#: 直接调用「模型轮次」的源码形态（函数定义行不算调用点）。
_MODEL_CALL_RE = re.compile(r"\bagent_loop(?:_with_audit)?\s*\(")
_DEF_RE = re.compile(r"^\s*(async\s+)?def\s")

#: 允许直接调模型的**位置** —— 每一处都要能回答「为什么它不是一个职责」。
_ALLOWED_MODEL_CALL_FILES = {
    # 内核的下层实现本体：agent_loop / agent_loop_with_audit 就住在这里。
    "src/shepherd/core/loop.py",
    # 🔴 执行内核自己 —— 唯一被允许「为职责跑模型」的地方。
    "src/shepherd/core/kernel.py",
    # 消息流水线（回合载体的**唯一**承担者）：它的模型调用点在网关里，
    # 并额外带 PostLoopGuard / 刻印 / 审计。本轮**未迁移**（卡片范围明确排除
    # 「不改消息流水线的并发/循环模型」）；它是回合类的既有承担者，不是新路径。
    "src/shepherd/gateway/core.py",
    # 开发者 CLI 的单次对话入口（`shepherd run` 一类），不是框架里的一种「职责」：
    # 它面向本地调试，没有排班、没有归属、没有产出落点。
    "src/shepherd/cli.py",
}


def _model_call_sites(root: Path) -> dict[str, list[int]]:
    """``{相对仓库根的路径: [行号, ...]}`` —— 全仓直接调模型的调用点。"""
    sites: dict[str, list[int]] = {}
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _DEF_RE.match(line):
                continue
            if _MODEL_CALL_RE.search(line):
                rel = str(path.relative_to(REPO))
                sites.setdefault(rel, []).append(lineno)
    return sites


def test_no_new_model_call_path_bypasses_the_kernel():
    """🔴 反模式守卫：绕过内核的新模型调用路径 ⇒ 红（PR 审查据此拦人）。"""
    sites = _model_call_sites(SRC)
    unexpected = {f: lines for f, lines in sites.items() if f not in _ALLOWED_MODEL_CALL_FILES}
    assert not unexpected, (
        "出现了绕过执行内核的模型调用路径（反模式，见 scheduling.md §1.2）。"
        "两条正路：① 改成 core.kernel 的 ExecutionSpec 声明；"
        f"② 若差异表达不了，先改 §1.3 的表再写代码。命中：{unexpected}"
    )


def test_the_kernel_is_where_the_model_is_called():
    """正向对照：内核自己必须出现在模型调用点里（否则守卫恒真、等于没写）。"""
    assert "src/shepherd/core/kernel.py" in _model_call_sites(SRC)


def test_guard_catches_a_new_single_responsibility_path(tmp_path):
    """守卫自身有效：投一枚临时探针模块，守卫必须抓住它（否则是摆设）。

    探针自带脚手架（不走共享工作区里的任何既有文件），跑完即删 ——
    与「投一枚临时探针文件」的既有做法同一口径，不动别人的在途改动。
    """
    probe = SRC / "_guard_probe_kernel_tmp.py"
    probe.write_text(
        "from .core.loop import agent_loop\n\n\n"
        "async def run_unified_thing(prompt, config):\n"
        "    return await agent_loop(prompt, config)\n",
        encoding="utf-8",
    )
    try:
        sites = _model_call_sites(SRC)
        assert "src/shepherd/_guard_probe_kernel_tmp.py" in sites, (
            "守卫没有抓住新写的单一职责模型调用路径 —— 反模式判据形同虚设"
        )
        assert "src/shepherd/_guard_probe_kernel_tmp.py" not in _ALLOWED_MODEL_CALL_FILES
    finally:
        probe.unlink(missing_ok=True)
        for pyc in (SRC / "__pycache__").glob("_guard_probe_kernel_tmp*.pyc"):
            pyc.unlink(missing_ok=True)


def test_the_allowlist_only_names_existing_files():
    """允许列表不许出现幽灵条目（文件改名后它就成了静默通道）。"""
    for rel in _ALLOWED_MODEL_CALL_FILES:
        assert (REPO / rel).is_file(), f"允许列表里的 {rel} 不存在了"


# ── ② 调用点断言：两个已迁移的调用方，模型调用落在内核里 ──────────


class _Reason:
    def __init__(self, text: str = "ok"):
        self.text = text


async def _call_site_when_running(coro_factory, monkeypatch) -> list[str]:
    """跑一次 ``coro_factory()``，记录模型调用栈上一帧的**文件**。"""
    sites: list[str] = []

    async def fake_agent_loop(user_message, config, registry=None, **kwargs):
        frame = inspect.currentframe()
        caller = frame.f_back if frame is not None else None
        assert caller is not None
        sites.append(str(Path(caller.f_code.co_filename).resolve()))
        return "ok"

    monkeypatch.setattr("shepherd.core.loop.agent_loop", fake_agent_loop)
    await coro_factory()
    return sites


def _body_context(name: str = "review", *, persona_text: str = "只读人格"):
    """造一个最小可用的 ``BodyContext``（不读框架 SOUL、不碰任何库）。"""
    from datetime import datetime

    from shepherd.process import execution_body as eb

    spec = eb.BODY_SPECS[name]
    cfg = eb.BodyConfig(
        name=name,
        enabled=True,
        soul=spec.soul,
        language="zh",
        interval_seconds=spec.interval_hours * 3600.0,
        catch_up_max=spec.catch_up_max,
        profile="owner-a",
        task=spec.task,
        source="test",
    )
    return eb.BodyContext(
        config=cfg,
        persona=eb.Persona(
            soul=spec.soul, language="zh", text=persona_text,
            digest="0" * 12, path="souls/<probe>.md",
        ),
        identity=eb.BodyIdentity(
            profile="owner-a", model="m-1", provider="deepseek", home="/tmp/probe-home",
            config={"model": "m-1"},
        ),
        slot_at=datetime(2026, 9, 27, 12, 0, 0),
    )


class _Wait:
    """唤醒替身：现场 id 由「具现模块」生成（内核只读它，不产生它）。"""

    def __init__(self, session_id: str = "wake-session-1"):
        self.session_id = session_id


async def test_cron_agent_segment_calls_the_model_through_the_kernel(monkeypatch):
    """定时任务智能体段：唤醒 / 归属环境 / 交付留在承担者，模型调用在内核。"""
    import os

    from shepherd.cron import executor as ex

    env = ex.OwnerEnvironment(owner="owner-a", config={"model": "m-1"})
    delivered: list[tuple[Any, bool]] = []

    monkeypatch.setattr("shepherd.flow.avatar_wake.wake", lambda *a, **kw: _Wait())
    monkeypatch.setattr(
        "shepherd.flow.avatar_wake.deliver",
        lambda awakening, *, failed=False: delivered.append((awakening, failed)),
    )

    before = dict(os.environ)
    sites = await _call_site_when_running(
        lambda: ex.default_agent_runner(
            {"id": "job-1", "name": "演示任务", "owner": "owner-a"}, env=env
        ),
        monkeypatch,
    )
    after = dict(os.environ)

    assert sites == [str(KERNEL_PY)], f"定时任务智能体段绕开了内核：{sites}"
    assert len(delivered) == 1, "唤醒段必须以交付结束（否则号数/额度被永久占用）"
    assert delivered[0][1] is False
    assert before == after, "归属环境作用域必须原样还原（不污染调度器环境）"


async def test_execution_body_driver_calls_the_model_through_the_kernel(monkeypatch):
    """独立执行体内置驱动器：人格 / 身份 / 排班留在承担者，模型调用在内核。"""
    from shepherd.process import execution_body as eb

    sites = await _call_site_when_running(
        lambda: eb.agent_turn_driver(_body_context()), monkeypatch
    )
    assert sites == [str(KERNEL_PY)], f"独立执行体绕开了内核：{sites}"


async def test_both_callers_declare_trigger_and_identity_as_parameters(monkeypatch):
    """🔴 两条职责的差异**全部在声明里**：身份取值不同，内核是同一个。"""
    seen: list[kernel.ExecutionSpec] = []

    async def _record(spec: kernel.ExecutionSpec) -> kernel.ExecutionResult:
        seen.append(spec)
        return kernel.ExecutionResult(
            text="ok", trigger=spec.trigger, identity=spec.identity,
            profile=spec.profile, session_id=spec.session_id,
            label=spec.label, elapsed_ms=0,
        )

    from shepherd.cron import executor as ex
    from shepherd.process import execution_body as eb

    env = ex.OwnerEnvironment(owner="owner-a", config={"model": "m-1"})
    monkeypatch.setattr("shepherd.flow.avatar_wake.wake", lambda *a, **kw: _Wait())
    monkeypatch.setattr("shepherd.flow.avatar_wake.deliver", lambda *a, **kw: None)
    monkeypatch.setattr(kernel, "run_execution", _record)

    await ex.default_agent_runner(
        {"id": "job-1", "name": "演示任务", "owner": "owner-a"}, env=env
    )
    await eb.agent_turn_driver(_body_context())

    assert len(seen) == 2
    cron_spec, body_spec = seen
    # 差异只在声明里：身份不同（业务 vs 功课）、人格有无不同
    assert cron_spec.identity is kernel.IdentityKind.AGENT
    assert body_spec.identity is kernel.IdentityKind.DUTY
    assert cron_spec.trigger is kernel.TriggerKind.SLOT
    assert body_spec.trigger is kernel.TriggerKind.SLOT
    assert cron_spec.persona == ""
    assert body_spec.persona == "只读人格"
    # 同一份声明类型、同一份内核 —— 不是各写一份实现
    assert type(cron_spec) is type(body_spec) is kernel.ExecutionSpec


def test_kernel_serves_all_three_trigger_kinds():
    """内核能同时承载三类触发（回合 / 空闲 / 槽位）—— 对齐目标。"""
    assert {t.value for t in kernel.TriggerKind} == {"turn", "idle", "slot"}
    assert {i.value for i in kernel.IdentityKind} == {"duty", "agent", "none"}
