"""执行内核 · Execution kernel —— 一条内核，三类触发，身份与触发是参数。

判据（``docs/design/scheduling.md`` §1.2 / §1.3；ADR ``2026-09-27``）::

    「怎么跑」统一为一条内核（装配 → 跑一轮 → 写产出 → 落留痕）；
    「谁在跑、什么时候跑」是**参数，不是分支**。

覆盖：

  ① 三类触发（回合 / 空闲 / 槽位）各跑一轮，各落一行留痕
  ② 触发是参数而不是分支（同一声明换触发 ⇒ 交给一轮的东西逐字相同）
  ③ 装配：人格 → 上下文、技能与工具白名单、身份 → 配置、轮次上限覆盖
  ④ 拒绝：无身份调模型 / 功课身份缺人格 / 业务身份缺归属
  ⑤ 产出落点：被调一次；落点失败不掀翻执行，但留痕可见
  ⑥ 失败与被取消：都落一行痕，且异常照旧抛出（不静默）

真正的「绕过内核」判据在 ``tests/test_execution_kernel_guard.py``。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from shepherd.core import kernel

REPO = Path(__file__).resolve().parent.parent
KERNEL_PY = (REPO / "src" / "shepherd" / "core" / "kernel.py").resolve()


# ── 夹具 · Fixtures ──────────────────────────────────────────


def _spec(**over: Any) -> kernel.ExecutionSpec:
    """一份最小自洽的声明（业务身份 + 槽位触发），测试按需覆盖单个字段。"""
    base: dict[str, Any] = dict(
        prompt="跑一轮 · run one round",
        trigger=kernel.TriggerKind.SLOT,
        identity=kernel.IdentityKind.AGENT,
        profile="owner-a",
        session_id="sess-1",
        config={"model": "m-1"},
        label="unit:demo",
    )
    base.update(over)
    return kernel.ExecutionSpec(**base)


class _Round:
    """替身一轮：记录内核交给它的**全部输入**，返回固定文本。"""

    def __init__(self, text: str = "产出文本"):
        self.text = text
        self.specs: list[kernel.ExecutionSpec] = []
        self.assembled: list[kernel.AssembledRound] = []

    async def __call__(self, spec, assembled):
        self.specs.append(spec)
        self.assembled.append(assembled)
        return self.text


def _traces(capsys) -> list[str]:
    """只看内核那一种留痕行（其它输出不算）。"""
    return [ln for ln in capsys.readouterr().out.splitlines() if "[kernel]" in ln]


def _make_skill(root: Path, name: str, category: str = "knowledge") -> None:
    """造一份契约合规的最小技能（strict 模式下必须能被 discover 收下）。"""
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} desc\n"
        f"shepherd_category: {category}\n---\n\n# {name}\n\nBody of {name}.\n",
        encoding="utf-8",
    )


# ── ① 三类触发，各跑一轮 ──────────────────────────────────────


@pytest.mark.parametrize("trigger", list(kernel.TriggerKind))
async def test_each_trigger_runs_one_round_and_leaves_one_trace(trigger, capsys):
    """回合 / 空闲 / 槽位 —— 三类入口都跑同一条内核，各落一行留痕。"""
    round_ = _Round("三段产出")
    result = await kernel.run_execution(
        _spec(trigger=trigger, label=f"unit:{trigger.value}"), runner=round_
    )

    assert len(round_.specs) == 1, "一次执行只跑一轮"
    assert result.trigger is trigger
    assert result.text == "三段产出"

    lines = _traces(capsys)
    assert len(lines) == 1, f"一次执行只落一行留痕，实际 {lines}"
    assert f"trigger={trigger.value}" in lines[0]
    assert f"label=unit:{trigger.value}" in lines[0]
    assert "status=ok" in lines[0]
    assert "output=三段产出" in lines[0]


async def test_three_triggers_are_parameters_not_branches(capsys):
    """🔴 触发是**参数**：同一声明换触发值，交给一轮的东西**逐字相同**。

    这条断言是 §1.2 的可执行形态 —— 内核里若出现按触发分叉的执行路径，
    三类触发的装配结果就会开始互不相同，这里立刻红。
    """
    round_ = _Round()
    for trigger in kernel.TriggerKind:
        await kernel.run_execution(_spec(trigger=trigger), runner=round_)

    assert len(round_.assembled) == 3
    assert [a.config for a in round_.assembled] == [{"model": "m-1"}] * 3
    assert [a.profile for a in round_.assembled] == ["owner-a"] * 3
    assert [a.session_id for a in round_.assembled] == ["sess-1"] * 3
    assert [a.loader for a in round_.assembled] == [None] * 3
    assert [a.registry for a in round_.assembled] == [None] * 3
    assert [a.ctx for a in round_.assembled] == [None] * 3
    # 唯一随触发变化的是**声明自身**（触发如实带进产出与留痕）
    assert [s.trigger for s in round_.specs] == list(kernel.TriggerKind)


# ── ③ 装配 · Assembly ────────────────────────────────────────


async def test_duty_persona_lands_in_context_system_parts():
    """功课身份的人格落在 ``AgentContext.system_parts``（与网关 Zone 1 同一机制）。"""
    round_ = _Round()
    await kernel.run_execution(
        _spec(identity=kernel.IdentityKind.DUTY, persona="只读人格"), runner=round_
    )
    ctx = round_.assembled[0].ctx
    assert ctx is not None
    assert ctx.system_parts == ["只读人格"]


async def test_agent_identity_without_persona_has_no_context():
    """业务身份不带人格 ⇒ 不凭空造一个上下文（迁移前逐字一致）。"""
    round_ = _Round()
    await kernel.run_execution(_spec(), runner=round_)
    assert round_.assembled[0].ctx is None


async def test_skill_whitelist_narrows_the_loader(tmp_path):
    root = tmp_path / "skills"
    _make_skill(root, "alpha")
    _make_skill(root, "beta")

    round_ = _Round()
    await kernel.run_execution(
        _spec(skill_dirs=(str(root),), skill_names=("alpha",)), runner=round_
    )
    loader = round_.assembled[0].loader
    assert loader is not None
    assert [s.name for s in loader.list_skills()] == ["alpha"]


async def test_unlisted_skill_name_does_not_break_assembly(tmp_path):
    """多写一个不存在的技能名只是不生效 —— 不因此让整条职责装配失败。"""
    root = tmp_path / "skills"
    _make_skill(root, "alpha")
    round_ = _Round()
    await kernel.run_execution(
        _spec(skill_dirs=(str(root),), skill_names=("alpha", "ghost")), runner=round_
    )
    assert [s.name for s in round_.assembled[0].loader.list_skills()] == ["alpha"]


async def test_skill_dirs_empty_means_no_skill_layer(tmp_path):
    round_ = _Round()
    await kernel.run_execution(_spec(), runner=round_)
    assert round_.assembled[0].loader is None


async def test_skill_loader_failure_does_not_block_the_round(monkeypatch, caplog):
    """技能装载失败不阻断执行（与迁移前的 cron 口径一致），但要留下警告。"""

    class _Boom:
        def __init__(self, *a, **kw):
            raise RuntimeError("loader exploded")

    monkeypatch.setattr("shepherd.skills.loader.SkillLoader", _Boom)
    round_ = _Round("照跑")
    result = await kernel.run_execution(_spec(skill_dirs=("/nowhere",)), runner=round_)

    assert result.text == "照跑"
    assert round_.assembled[0].loader is None
    assert "skill loader init failed" in caplog.text


async def test_tool_whitelist_narrows_the_registry():
    round_ = _Round()
    await kernel.run_execution(_spec(tools=("read_file", "write_file")), runner=round_)
    registry = round_.assembled[0].registry
    assert registry is not None
    assert {t["name"] for t in registry.get_schemas()} == {"read_file", "write_file"}


async def test_tools_empty_means_default_registry_untouched():
    """空名单 ⇒ 不传注册表（= 全量内置工具），与迁移前逐字一致。"""
    round_ = _Round()
    await kernel.run_execution(_spec(), runner=round_)
    assert round_.assembled[0].registry is None


async def test_max_turns_override_lands_in_the_config():
    round_ = _Round()
    await kernel.run_execution(_spec(max_turns=7), runner=round_)
    assert round_.assembled[0].config["max_turns"] == 7


async def test_no_max_turns_override_keeps_the_declared_one():
    round_ = _Round()
    await kernel.run_execution(_spec(config={"max_turns": 3}), runner=round_)
    assert round_.assembled[0].config["max_turns"] == 3


async def test_declared_config_is_copied_not_mutated():
    declared = {"model": "m-1"}
    round_ = _Round()
    await kernel.run_execution(_spec(config=declared, max_turns=9), runner=round_)
    assert declared == {"model": "m-1"}, "内核对声明只读"


# ── ④ 拒绝 · Refusals（拒绝而不是猜默认值）────────────────────


async def test_none_identity_must_not_run_a_model_round():
    round_ = _Round()
    with pytest.raises(kernel.KernelRefused):
        await kernel.run_execution(
            _spec(identity=kernel.IdentityKind.NONE), runner=round_
        )
    assert round_.specs == [], "拒绝时一轮都不许跑"


async def test_duty_identity_without_persona_is_refused():
    """功课身份缺人格 ⇒ 不跑，也不假装有人格（§1.3 身份轴）。"""
    round_ = _Round()
    with pytest.raises(kernel.PersonaRequired):
        await kernel.run_execution(
            _spec(identity=kernel.IdentityKind.DUTY, persona="   "), runner=round_
        )
    assert round_.specs == []


async def test_agent_identity_without_owner_profile_is_refused():
    round_ = _Round()
    with pytest.raises(kernel.KernelRefused):
        await kernel.run_execution(_spec(profile=""), runner=round_)
    assert round_.specs == []


# ── ⑤ 写产出 · Output sink ───────────────────────────────────


async def test_output_sink_receives_the_result_once():
    seen: list[kernel.ExecutionResult] = []
    await kernel.run_execution(_spec(output=seen.append), runner=_Round("交付物"))
    assert len(seen) == 1
    assert seen[0].text == "交付物"
    assert seen[0].chars == 3


async def test_output_sink_failure_is_visible_but_not_fatal(capsys):
    """落点坏了 ≠ 执行失败：产出仍在，但「没落下去」必须在结果与留痕里看得见。"""

    def boom(_result):
        raise RuntimeError("sink down")

    result = await kernel.run_execution(_spec(output=boom), runner=_Round("产出仍在"))
    assert result.text == "产出仍在"
    assert "output-failed" in result.output_note
    assert "status=ok" in _traces(capsys)[0]


# ── ⑥ 失败与被取消 · Failures ────────────────────────────────


async def test_failed_round_leaves_a_failed_trace_and_reraises(capsys):
    async def boom(_spec, _assembled):
        raise ValueError("轮次炸了")

    with pytest.raises(ValueError):
        await kernel.run_execution(_spec(), runner=boom)

    lines = _traces(capsys)
    assert len(lines) == 1
    assert "status=failed" in lines[0]
    assert "ValueError" in lines[0]


async def test_cancelled_round_is_traced_as_cancelled_not_failed(capsys):
    """被取消既非成功也非失败（关停时正常发生）—— 两者措辞必须分得开。"""

    async def cancelled(_spec, _assembled):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await kernel.run_execution(_spec(), runner=cancelled)

    lines = _traces(capsys)
    assert len(lines) == 1
    assert "status=cancelled" in lines[0]


# ── 默认一轮：真调 agent_loop，且调用点在内核里 ────────────────


async def test_default_runner_hands_the_assembled_inputs_to_the_round(monkeypatch):
    captured: dict = {}

    async def fake_agent_loop(user_message, config, registry=None, **kwargs):
        captured.update(
            {"prompt": user_message, "config": config, "registry": registry, **kwargs}
        )
        return "ok"

    monkeypatch.setattr("shepherd.core.loop.agent_loop", fake_agent_loop)
    await kernel.run_execution(
        _spec(round_kwargs={"reporter": "R", "steer_text": "S"})
    )

    assert captured["prompt"] == "跑一轮 · run one round"
    assert captured["config"] == {"model": "m-1"}
    assert captured["registry"] is None
    assert captured["loader"] is None
    assert captured["ctx"] is None
    assert captured["profile"] == "owner-a"
    assert captured["session_id"] == "sess-1"
    # 回合类触发的入口语义原样透传（内核不解释）
    assert captured["reporter"] == "R"
    assert captured["steer_text"] == "S"


async def test_the_model_call_site_is_inside_the_kernel(monkeypatch):
    """🔴 调用点断言：模型的调用发生在**内核**里，而不是在调用方。

    这就是「防绕通」—— 只断言「函数存在」不够：调用方可以自己拼一份装配再调一轮。
    这里记录真实调用栈的上一帧，要求它落在 ``core/kernel.py``。
    """
    import inspect

    sites: list[str] = []

    async def fake_agent_loop(user_message, config, registry=None, **kwargs):
        caller = inspect.currentframe().f_back
        sites.append(str(Path(caller.f_code.co_filename).resolve()))
        return "ok"

    monkeypatch.setattr("shepherd.core.loop.agent_loop", fake_agent_loop)
    await kernel.run_execution(_spec())

    assert sites == [str(KERNEL_PY)], f"模型调用绕开了内核：{sites}"


# ── 留痕与摘要 · Trace formatting ────────────────────────────


def test_trace_line_is_one_line_with_every_dimension():
    line = kernel.format_run_trace(
        trigger=kernel.TriggerKind.IDLE,
        identity=kernel.IdentityKind.DUTY,
        profile="p-1",
        session_id="s-1",
        label="unit:trace",
        status="ok",
        elapsed_ms=12,
        preview="产出",
    )
    for token in (
        "trigger=idle", "identity=duty", "profile=p-1", "session=s-1",
        "label=unit:trace", "status=ok", "elapsed=12ms", "output=产出",
    ):
        assert token in line, f"留痕缺 {token}：{line}"
    assert "\n" not in line


def test_trace_line_marks_missing_dimensions_instead_of_leaving_gaps():
    line = kernel.format_run_trace(
        trigger=kernel.TriggerKind.TURN,
        identity=kernel.IdentityKind.AGENT,
        profile="",
        session_id="",
        label="",
        status="ok",
        elapsed_ms=0,
        preview="x",
    )
    assert "profile=(未声明)" in line
    assert "session=(无)" in line
    assert "label=(未命名)" in line


def test_result_preview_flattens_and_truncates():
    assert kernel.result_preview("a\nb\tc") == "a b c"
    assert kernel.result_preview("") == "(空)"
    long = kernel.result_preview("x" * 1000)
    assert len(long) == kernel.TRACE_PREVIEW_CHARS
    assert long.endswith("…")


def test_spec_derivation_keeps_everything_else():
    spec = _spec()
    other = spec.with_(trigger=kernel.TriggerKind.IDLE, label="unit:derived")
    assert other.trigger is kernel.TriggerKind.IDLE
    assert other.label == "unit:derived"
    assert other.prompt == spec.prompt
    assert other.profile == spec.profile
    assert other.identity is spec.identity
