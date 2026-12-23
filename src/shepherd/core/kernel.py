"""执行内核 · Execution kernel — 「怎么跑」的唯一实现。

Design: docs/design/scheduling.md（§1.2 三种触发一条内核 / §1.3 四维判据）

判据（``docs/design/scheduling.md`` §1.2 / §1.3；ADR ``2026-09-27 统一执行内核``）::

    「怎么跑」统一为一条内核；「谁在跑、什么时候跑」是**参数，不是分支**。

内核四步（§1.2）::

    装配（提示词 / 人格、技能与工具白名单、身份、触发、产出落点）
      → 跑一轮
      → 写产出
      → 落留痕

三类触发（:class:`TriggerKind`：回合 / 空闲 / 槽位）**入口语义**确实不同，但
「怎么跑」**没有业务差异** —— 职责之间的一切差别都落在 :class:`ExecutionSpec` 的
字段上，内核里不出现按身份或按触发的分叉：

========================= ========================================================
维度                       在本模块的位置
========================= ========================================================
触发                        ``spec.trigger`` —— 三类入口的唯一参数化落点
身份                        ``spec.identity`` / ``spec.profile``（功课 / 业务 / 无）
提示词 · 人格               ``spec.prompt`` / ``spec.persona``
技能 · 工具白名单           ``spec.skill_dirs`` / ``spec.skill_names`` / ``spec.tools``
产出落点                    ``spec.output``
载体                        **不在此**：由触发推出（回合 / 空闲在宿主进程内；槽位由调度方
                            负责槽位落库与漏跑补执行）—— 内核不排班
========================= ========================================================

反模式（§1.2）：**为一种「要跑模型」的职责新写一套执行路径**。

- 判据：如果两个职责的差异**全部能用参数表达**，就不许新写路径；表达不了，说明缺的是
  新的**维度** —— 那要先改 §1.3 的表，再写代码。
- ``tests/test_execution_kernel_guard.py`` 把这条判据变成可执行断言：源码里出现
  **绕过本内核**的新模型调用点即红，PR 审查据此拦住反模式。

⚠️ **本模块不承载治理与排班**：唤醒 / 交付（``flow/avatar_wake``）、槽位账本
（``process`` 包里的独立执行体）、租约与重试（``cron/scheduler``）仍在各自承担者手里 ——
内核只管「怎么跑」；把它们收进来就等于把「谁在跑、什么时候跑」也混了进来。

> 注：上面**不写**那几个承担者的模块路径字样 —— 独立执行体对应的那份测试里有一条守卫，
> 把「摘除它 ⇒ 只删两处缺省关闭的自查」变成可执行断言（按**字面**扫描 ``src/`` 下有无该
> 模块名）。内核既然不 import 它，就不该在源码里留下它的模块名；否则守卫会红，
> 而红的原因只是注释，不是依赖。

⚠️ **默认行为零变化**：两个已迁移的调用方（``cron.executor`` 的智能体段、
独立执行体的内置驱动器）传进来的东西，逐项与迁移前一致 ——
装配只做「把声明变成一次调用的确定输入」，不加步骤、不改顺序、不引入副作用。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence

from shepherd import flute_closure

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════
# 参数轴 · The parameter axes（§1.3：这三件事只在参数上取值）
# ═══════════════════════════════════════════════════════════════


class TriggerKind(str, Enum):
    """**触发**轴 —— 什么时候跑（§1.2 三类入口）。

    .. note::
       内核**不**按触发分叉：三类的「漏跑 / 重复 / 补跑」语义由各自的承担者实现
       （回合跟随对话、空闲看宿主状态、槽位落库补跑），内核只把触发如实带进产出与
       留痕 —— 于是「这一轮是被什么触发的」在审计里可回答，而「怎么跑」只有一条。
    """

    TURN = "turn"    # 回合触发：消息驱动，产物只对刚结束的那一轮有意义
    IDLE = "idle"    # 空闲触发：用户不在用，挑时机而不是挑节律
    SLOT = "slot"    # 槽位触发：时钟驱动，要求「到点的槽位可计算、可补跑」


class IdentityKind(str, Enum):
    """**身份**轴 —— 模型以谁的名义跑（§1.3 判据 = 产出的归属与责任）。"""

    DUTY = "duty"    # 框架功课身份：产出是框架自己的功课，人格随框架走且不可被改写
    AGENT = "agent"  # 业务智能体身份：身份 / 凭据 / 模型按归属 profile 加载
    NONE = "none"    # 无身份：确定性操作，**不调模型**（纯脚本）


class KernelRefused(RuntimeError):
    """内核拒绝执行 · The kernel refuses a self-inconsistent spec.

    拒绝而不是「猜一个默认值」：声明不自洽（如用无身份调模型）时静默降级，
    产出会落在没有承担者的路径上 —— 那正是本机制要消灭的状态（§1.3 第 1 / 4 条）。
    """


class PersonaRequired(KernelRefused):
    """功课身份缺人格 —— 不跑，也不假装有人格。"""


# ═══════════════════════════════════════════════════════════════
# 装配声明 · What a caller declares
# ═══════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class ExecutionSpec:
    """一次执行的**装配声明** · The assembly declaration for one model round.

    职责差异**只允许**出现在这些字段上；调用方（承担者）负责「谁在跑、什么时候跑、
    跑到点没跑到」，内核负责「怎么跑」。字段一律是**值**，不传函数式的分支钩子 ——
    否则差异就会从参数偷偷变回分支。
    """

    # ── 提示词 / 人格 ──────────────────────────────────────────
    prompt: str
    """本次要模型做的事（含交接物等已拼好的输入）。"""

    persona: str = ""
    """人格文本（只读框架 SOUL）。``IdentityKind.DUTY`` 时**必填** ——
    功课产出是框架自己的功课，人格必须随框架走，不能来自可写的 profile 层。"""

    # ── 身份（模型 / 凭据 / 归属 profile，由调用方解析后填入）───
    identity: IdentityKind = IdentityKind.AGENT
    profile: str = ""
    """归属 profile —— 业务身份必填（权限 / 能力 / 配置 / 凭据都按它加载）。"""

    config: Mapping[str, Any] = field(default_factory=dict)
    """归属环境配置（模型 / 供应商 / max_turns 等）。内核只读不改（会复制一份）。"""

    max_turns: Optional[int] = None
    """本轮的轮次上限覆盖；``None`` ⇒ 用 ``config`` 里的（与迁移前逐字一致）。"""

    # ── 技能与工具白名单 ──────────────────────────────────────
    skill_dirs: tuple[str, ...] = ()
    """技能层目录（首个 = 专属主目录，其余为 builtin 备用层）。空 = 不装技能。"""

    skill_names: tuple[str, ...] = ()
    """技能名白名单（在发现结果上收窄）。空 = 不收窄（发现到什么就是什么）。"""

    tools: tuple[str, ...] = ()
    """工具名白名单。空 = 全量内置工具（与不传注册表逐字一致）。"""

    # ── 触发 ─────────────────────────────────────────────────
    trigger: TriggerKind = TriggerKind.TURN
    session_id: str = ""
    """本轮会话标识。逐轮全新由**调用方**保证（槽位触发不许复用会话）。"""

    # ── 产出落点 ─────────────────────────────────────────────
    output: Optional[Callable[["ExecutionResult"], Any]] = None
    """产出落点：拿到 :class:`ExecutionResult` 后做什么（投递 / 落库 / 回注）。
    内核只保证「一定会被调一次」，**不解释**产出内容。"""

    label: str = ""
    """留痕标签：这是哪类职责（如 ``cron:<job>`` / ``body:review``）。"""

    # ── 回合类触发的入口语义（透传给一轮，不属于「怎么跑」）────
    round_kwargs: Mapping[str, Any] = field(default_factory=dict)
    """透传给一轮的**入口语义**参数（会话历史 / 上报器 / 注入通道 …）。
    回合触发需要它们才成立，但它们表达的是「入口怎么来」，故原样透传、内核不解释。"""

    def with_(self, **changes: Any) -> "ExecutionSpec":
        """派生一份声明（改一两个字段）· Derive a spec with a few fields changed."""
        return replace(self, **changes)


@dataclass
class ExecutionResult:
    """一轮执行的产出与留痕事实 · What one kernel round produced."""

    text: str
    trigger: TriggerKind
    identity: IdentityKind
    profile: str
    session_id: str
    label: str
    elapsed_ms: int
    output_note: str = ""
    """产出落点的结果备注（落点失败时非空 —— 失败也看得见，不静默）。"""

    @property
    def chars(self) -> int:
        return len(self.text or "")


@dataclass
class AssembledRound:
    """**装配结果** —— 一次模型调用的确定输入（可复现原则 · §四 4.1）。

    这是内核「装配」这一步的产物；测试可以只验这一步，不必真跑模型。
    """

    config: dict[str, Any]
    profile: str
    session_id: str
    ctx: Any = None
    loader: Any = None
    registry: Any = None
    persona: str = ""


# ═══════════════════════════════════════════════════════════════
# 装配 · Assembly
# ═══════════════════════════════════════════════════════════════


def build_skill_loader(
    skill_dirs: Sequence[str],
    skill_names: Sequence[str] = (),
) -> Any:
    """按技能白名单装配技能层 · Assemble the skill layer.

    与迁移前 ``cron.executor`` 同一口径：首个目录为专属主目录、其余为 builtin 备用层、
    ``contract_mode="strict"``；**装载失败不阻断执行**（记警告，退化为「无技能层」）。
    """
    if not skill_dirs:
        return None
    from ..skills.loader import SkillLoader

    try:
        loader = SkillLoader(
            skill_dirs[0],
            contract_mode="strict",
            builtin_dirs=list(skill_dirs[1:]),
        )
        loader.discover()
    except Exception as exc:  # noqa: BLE001 - 技能装载失败不阻断执行
        logger.warning("技能装载失败 · skill loader init failed: %s", exc)
        return None

    if skill_names:
        loader.restrict_to(skill_names)
    return loader


async def build_tool_registry(
    tools: Sequence[str],
    *,
    config: Mapping[str, Any] | None = None,
    profile: str = "",
    identity: Any = None,
) -> Any:
    """按工具白名单装配工具注册表 · Assemble the tool registry.

    空名单 ⇒ ``None``（调用方不传注册表 = 全量内置工具，MCP 外部工具由
    ``core/loop.py`` 的默认装配路径按同一 helper 注入，与迁移前逐字一致）。
    非空 ⇒ 先建全量再收窄：**未列名 = 不可见**，而不是「列名才加装」。

    🔴 MCP 外部工具与 ``core/loop.py`` 走**同一个**注册 helper
    （``mcp.tool_registration.attach_mcp_tools``）——不在这里另写一份真源：
    白名单点名 ``mcp__*`` 才会保留它们；``identity=IdentityKind.DUTY`` 时该
    helper 不注入（身份范围只认 AGENT）。
    """
    if not tools:
        return None
    from .loop import build_registry
    from ..mcp.tool_registration import attach_mcp_tools

    registry = build_registry()
    await attach_mcp_tools(
        registry, config=config, profile=profile, identity=identity
    )
    return registry.restrict_to(tools)


def validate_spec(spec: ExecutionSpec) -> None:
    """声明自洽性检查 · Self-consistency gate（拒绝而不是猜默认值）。"""
    if spec.identity is IdentityKind.NONE:
        raise KernelRefused(
            "无身份不跑模型 · identity=none must not run a model round"
        )
    if spec.identity is IdentityKind.DUTY and not (spec.persona or "").strip():
        raise PersonaRequired(
            "功课身份缺人格 · duty identity requires a persona "
            "(framework SOUL missing ⇒ refuse rather than fake one)"
        )
    if spec.identity is IdentityKind.AGENT and not (spec.profile or "").strip():
        raise KernelRefused(
            "业务身份缺归属 profile · agent identity requires an owner profile"
        )


async def assemble(spec: ExecutionSpec) -> AssembledRound:
    """**装配**：把声明变成一次模型调用的确定输入 · Turn the spec into one round's input.

    四件事，一件不多：人格 → 上下文、白名单 → 技能层与工具表、身份 → 配置、
    触发 → 会话标识（触发在这里**只被如实携带**，不产生分支）。

    ``async`` 只为一件事：工具表白名单（``spec.tools``）要先注入 MCP 外部工具
    再收窄，而 discovery 是异步的（与 ``core/loop.py`` 同一个 helper、同一份真源）。
    """
    validate_spec(spec)

    ctx = None
    if (spec.persona or "").strip():
        # 人格落点 = ``AgentContext.system_parts`` —— 与网关装配时的 Zone 1「你是谁」
        # 同一位置、同一机制（``context/builder.py``）。内核不另造一套 system prompt
        # 拼装，避免两处人格口径漂移。
        from ..context.builder import AgentContext

        ctx = AgentContext()
        ctx.system_parts.append(spec.persona)

    config = dict(spec.config or {})
    if spec.max_turns is not None:
        config["max_turns"] = spec.max_turns

    return AssembledRound(
        config=config,
        profile=spec.profile,
        session_id=spec.session_id,
        ctx=ctx,
        loader=build_skill_loader(spec.skill_dirs, spec.skill_names),
        registry=await build_tool_registry(
            spec.tools,
            config=config,
            profile=spec.profile,
            identity=spec.identity,
        ),
        persona=spec.persona,
    )


# ═══════════════════════════════════════════════════════════════
# 跑一轮 · One round
# ═══════════════════════════════════════════════════════════════

RoundRunner = Callable[[ExecutionSpec, AssembledRound], Awaitable[str]]


async def _agent_loop_runner(spec: ExecutionSpec, assembled: AssembledRound) -> str:
    """默认一轮 = ``core.loop.agent_loop``（惰性导入，使本模块在无 LLM 依赖时可导入）。"""
    from .loop import agent_loop

    return await agent_loop(
        spec.prompt,
        assembled.config,
        registry=assembled.registry,
        loader=assembled.loader,
        profile=assembled.profile,
        session_id=assembled.session_id,
        ctx=assembled.ctx,
        identity=spec.identity,
        **dict(spec.round_kwargs or {}),
    )


# ═══════════════════════════════════════════════════════════════
# 写产出 · Write output
# ═══════════════════════════════════════════════════════════════


def write_output(result: ExecutionResult, spec: ExecutionSpec) -> ExecutionResult:
    """**写产出**：把结果交给声明里的落点 · Hand the result to the declared sink.

    落点的异常**不许掀翻这一轮**（产出已产生，落点坏了不等于执行失败），但**不许静默**
    —— 记警告 + 备注进结果，于是「产出没落下去」在留痕里看得见（§1.3 第 2 条）。
    """
    if spec.output is None:
        return result
    try:
        spec.output(result)
    except Exception as exc:  # noqa: BLE001 - 落点是旁路，不许掀翻执行
        logger.warning(
            "执行内核落点失败 · kernel output sink failed: label=%s err=%s",
            spec.label, exc,
        )
        result.output_note = f"output-failed: {exc}"
    return result


# ═══════════════════════════════════════════════════════════════
# 留痕 · Trace
# ═══════════════════════════════════════════════════════════════

TRACE_PREVIEW_CHARS = 120


def result_preview(text: Any, *, limit: int = TRACE_PREVIEW_CHARS) -> str:
    """产出摘要（截断 + 压平为一行）· One-line, truncated output preview."""
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat or "(空)"
    return flat[: limit - 1] + "…"


def format_run_trace(
    *,
    trigger: TriggerKind,
    identity: IdentityKind,
    profile: str,
    session_id: str,
    label: str,
    status: str,
    elapsed_ms: int,
    preview: str,
) -> str:
    """执行留痕一行 · The single human-readable kernel trace line.

    含：触发 / 身份 / 归属 / 会话 / 用途标签 / 状态 / 耗时 / 产出摘要（截断）。
    排障时在 journal 里看这一行即可回答「这一轮是谁在跑、什么时候跑、跑了多久、有没有产出」。

    🔴 **为什么是 ``print``**：本仓网关从不调用 ``logging.basicConfig``，``logger.info``
    在生产看不见（Python lastResort 只吐 WARNING 以上）—— 与本仓既有留痕
    （``cron/scheduler`` 的执行留痕、``gateway/imprint_async`` 的取消留痕）同口径。
    """
    return (
        f"🧩 [kernel] 执行留痕 · run trace — trigger={trigger.value} "
        f"identity={identity.value} profile={profile or '(未声明)'} "
        f"session={session_id or '(无)'} label={label or '(未命名)'} "
        f"status={status} elapsed={int(elapsed_ms)}ms output={preview}"
    )


def status_for_exception(exc: BaseException) -> str:
    """失败的留痕状态：被取消 / 其它失败 · Failure status for the trace.

    「被取消」既非成功也非失败（关停时正常发生），两者若同措辞，
    「关停取消」与「真故障」在 journal 里就分不开（§1.3 第 2 条：被取消也算一次留痕）。
    """
    return "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"


def _emit(line: str) -> None:
    """留痕是旁路：打印失败也不许掀翻执行。"""
    try:
        print(line, flush=True)
    except Exception:  # noqa: BLE001 - pragma: no cover
        logger.exception("内核留痕打印失败 · kernel trace print failed")


# ═══════════════════════════════════════════════════════════════
# 内核 · The kernel（装配 → 跑一轮 → 写产出 → 落留痕）
# ═══════════════════════════════════════════════════════════════


async def run_execution(
    spec: ExecutionSpec,
    *,
    runner: Optional[RoundRunner] = None,
) -> ExecutionResult:
    """跑一轮 **执行内核** · Run one round through the execution kernel.

    参数只有两样：**声明**（差异全在这里）与可换的**一轮实现**（``runner``，
    测试与部署的接缝 —— 于是「验的是这条路」而不是一条只有测试才走的旁路）。

    失败也是**留痕**：异常照原样抛出（由承担者记为明确失败，不静默），但抛之前先落一行
    ``status=failed``。取消（``CancelledError``）同样走这一行。
    """
    started = time.monotonic()
    # 🔴 回合边界 · 投递归属：内核跑的每一轮**都不是**
    #    牧笛入站开启的回合（三类触发里没有 A2A 入站这一条 —— 牧笛回合走网关管线，
    #    ``run_feishu._on_flute_message``）。收尾声明的有效范围 = 声明者所在回合，
    #    写者只有牧笛回合的回合边界 ⇒ 这里如实置位「本回合没有写者」，声明由此在
    #    **当下**被本地拒绝（而不是登记下来、永远不写 —— 那正是「声明静默消失，
    #    模型却收到已声明成功」的成因）。
    #    ⚠️ 这不是按身份 / 触发分叉（内核的中立性不变）：它是**回合事实的如实置位**，
    #    且**无条件**调用 —— 牧笛回合一进这里就原样返回（将来若有 A2A 入站驱动的
    #    内核回合，承担者先 ``flute_closure.begin_round`` 置位即可；判据只有一份）。
    flute_closure.begin_human_round()
    try:
        assembled = await assemble(spec)
        round_runner = runner or _agent_loop_runner

        try:
            text = await round_runner(spec, assembled)
        except BaseException as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            _emit(
                format_run_trace(
                    trigger=spec.trigger,
                    identity=spec.identity,
                    profile=spec.profile,
                    session_id=spec.session_id,
                    label=spec.label,
                    status=status_for_exception(exc),
                    elapsed_ms=elapsed_ms,
                    preview=f"{exc.__class__.__name__}: {exc}",
                )
            )
            raise
    finally:
        # 回合结束（含异常 / 取消路径）：本回合的入站归属与出站记录显式清掉
        # （GitHub #358）—— 与上面的 ``begin_human_round`` 成对，状态不留在上下文里。
        flute_closure.end_human_round()

    result = ExecutionResult(
        text=text or "",
        trigger=spec.trigger,
        identity=spec.identity,
        profile=spec.profile,
        session_id=spec.session_id,
        label=spec.label,
        elapsed_ms=int((time.monotonic() - started) * 1000),
    )
    write_output(result, spec)
    _emit(
        format_run_trace(
            trigger=result.trigger,
            identity=result.identity,
            profile=result.profile,
            session_id=result.session_id,
            label=result.label,
            status="ok",
            elapsed_ms=result.elapsed_ms,
            preview=result_preview(result.text),
        )
    )
    return result
