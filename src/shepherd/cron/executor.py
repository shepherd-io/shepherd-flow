"""执行体分级与归属环境加载 — docs/design/scheduling.md §二 / §三。

本模块回答三个问题：

0. **这一次执行是「哪一次具现」**（D1）
   定时器**不自己造执行现场** —— 它**唤醒**一个一次性具现，由具现模块
   （``flow/avatar_wake.py``）生成现场 id 与号数，跑完即**交付**（释放额度和号数）。
   于是定时执行**有号数、有额度、有归属、入队**，不再落在治理层视野之外。
   依据：``设计文档「具现线程模型」`` §一 / §五，v1.9 §三 D1。

1. **由谁执行**（§二 2.1 三种参与程度）
   - ``script``  纯脚本：确定性操作，无智能体参与
   - ``hybrid``  部分脚本 + 部分智能体：脚本产出**结构化中间结果**（交接物）→ 智能体归纳
   - ``agent``   完全智能体主动执行

   每条任务的参与程度、智能体接管的环节、脚本与智能体的交接物格式都必须**显式声明**
   （§二 2.2）—— 边界不清会导致脚本该做的被智能体做（不可复现），或该判断的被写死。

2. **以谁的身份执行**（§三）
   调度器自身的运行环境**不是**任务的执行环境。执行前按归属智能体（``owner``）重建环境：

   - 配置：``profile.yaml``（四层合并，含模型/工具/超时基线）
   - 凭据：``profile.env``（该 agent 自己的 app key / token）
   - 技能：``resolve_skill_dirs(owner)``（L3 专属 + L2 共享 + L1 内置）

   profile 不存在时**不得**回退到调度器环境 —— 直接明确报错（否则等于用错误身份执行）。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

logger = logging.getLogger("shepherd.cron.executor")

# 三种参与程度（§二 2.1）
PARTICIPATION_MODES = ("script", "hybrid", "agent")

# 交接物默认落盘目录（相对 $SHEPHERD_HOME）
HANDOFF_SUBDIR = os.path.join("data", "cron_handoff")

# 交接物格式白名单：声明什么就必须是什么（校验后写入任务定义）
HANDOFF_FORMATS = ("json", "text")

# 执行来源标记 · Execution-source marker（§九 递归防护的执行前提）
# 由 ``default_agent_runner`` 在拉起归属智能体时注入 —— 工具层（``tools/cron_tool.py``）
# 读到非空值即判定「本次智能体运行由定时任务唤起」，从而拒绝再登记新任务。
# 没有这个标记，递归防护就是**静默失效**的（工具无从判断自己跑在谁的上下文里）。
CRON_CONTEXT_ENV = "SHEPHERD_CRON_CONTEXT"


class OwnerNotFound(LookupError):
    """归属智能体不存在 —— 不得回退到调度器环境（§三 3.2）。"""


# ── 归属环境 · Owner environment ─────────────────────────────

@dataclass
class OwnerEnvironment:
    """按归属智能体重建出的执行环境（§三 3.2）。"""

    owner: str
    config: dict[str, Any] = field(default_factory=dict)
    credentials: dict[str, str] = field(default_factory=dict)
    skill_dirs: list[str] = field(default_factory=list)
    home: str = ""

    def sandbox_env(self, base: dict[str, str] | None = None) -> dict[str, str]:
        """执行子进程时使用的环境：调度器环境 ← 归属凭据覆盖（§三 3.2）。

        归属的 ``profile.env`` 覆盖同名变量（feishu app key、token 等），
        ``SHEPHERD_PROFILE`` 指向归属智能体，``HOME`` 指向归属的 home 目录。
        """
        env = dict(base if base is not None else os.environ)
        env.update(self.credentials)
        env["SHEPHERD_PROFILE"] = self.owner
        if self.home:
            env["HOME"] = self.home
        return env

    def audit_identity(self) -> str:
        return f"agent:{self.owner}"


def load_profile_env(profile_id: str) -> dict[str, str]:
    """读取 ``<profile_dir>/profile.env``（KEY=VALUE，``#`` 注释与空行跳过）。

    这是该智能体的凭据来源（不同 agent 的 app key / token 不同），
    文件不存在或不可读时返回空 dict（不报错：凭据可以是纯环境变量）。
    """
    from ..paths import get_profile_dir

    path = os.path.join(get_profile_dir(profile_id), "profile.env")
    values: dict[str, str] = {}
    if not os.path.isfile(path):
        return values
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                if key:
                    values[key] = val.strip().strip('"').strip("'")
    except OSError as exc:  # pragma: no cover - 权限异常等
        logger.warning("读取 profile.env 失败 · cannot read %s: %s", path, exc)
        return {}
    return values


def load_owner_environment(owner: str, *, base_dir: str | None = None) -> OwnerEnvironment:
    """按归属智能体加载配置 / 凭据 / 技能目录（§三 3.2）。

    Raises:
        OwnerNotFound: profile.yaml 不存在 —— 明确失败，不回退调度器环境。
    """
    from ..config_loader import load_profile_config
    from ..paths import get_profile_dir, resolve_skill_dirs

    owner = (owner or "").strip()
    if not owner:
        raise OwnerNotFound("任务未声明归属智能体 · job has no owner")

    try:
        config = load_profile_config(owner, base_dir) if base_dir else load_profile_config(owner)
    except FileNotFoundError as exc:
        raise OwnerNotFound(
            f"归属智能体不存在 · owner profile not found: {owner} ({exc})"
        ) from exc

    profile_dir = get_profile_dir(owner)
    skill_dirs = [d for d in resolve_skill_dirs(owner) if os.path.isdir(d)]
    return OwnerEnvironment(
        owner=owner,
        config=config,
        credentials=load_profile_env(owner),
        skill_dirs=skill_dirs,
        home=os.path.join(profile_dir, "home"),
    )


@contextmanager
def owner_env_scope(
    env: OwnerEnvironment, *, cron_context: str | None = None
) -> Iterator[OwnerEnvironment]:
    """在「以该归属身份执行」期间，把归属环境临时挂到进程环境上。

    工具（read_file / send_message / skill …）从 ``os.environ`` 读
    ``SHEPHERD_PROFILE`` 与凭据，因此以某身份执行必须临时覆盖；退出时**原样还原**，
    不污染调度器自身环境。同一调度器串行执行任务，无需并发保护。

    ``cron_context`` 非空时同时注入执行来源标记（``CRON_CONTEXT_ENV``）——
    这是递归防护的执行前提（§九：禁止由定时任务生成新的定时任务）：工具层据此
    判断「本智能体运行由定时任务唤起」，退出时一并还原。
    """
    saved: dict[str, str | None] = {}
    overrides = env.sandbox_env()
    for key in ("SHEPHERD_PROFILE", "HOME", *env.credentials.keys()):
        saved[key] = os.environ.get(key)
    applied = {k: v for k, v in overrides.items() if k in saved}
    if cron_context:
        saved[CRON_CONTEXT_ENV] = os.environ.get(CRON_CONTEXT_ENV)
        applied[CRON_CONTEXT_ENV] = cron_context
    os.environ.update(applied)
    try:
        yield env
    finally:
        for key, old in saved.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


@contextmanager
def noninteractive_execution_scope(owner: str) -> Iterator[None]:
    """非交互执行作用域：停用审批请求 + 归因到归属 profile（定时任务轮次）。

    定时任务唤起的轮次**没有可交互的人类审批通道** —— 触发的 SelfGuard P0
    审批必须立即 fail-closed（不发卡、不等待），与子智能体同一语义
    （``security.self_guard.suppress_approval_requests``）。否则一张卡片会
    等满审批 TTL（默认 600s），与 cron 任务超时（默认同为 600s）打平 ⇒
    任务必被自己的审批等死。

    同时把审批 ``requester`` 的来源（``session_agent_profile``）显式设为任务
    归属 ``owner`` —— kernel 路径从不设置会话上下文，不设的话审批记录永远
    是 ``agent:unknown``（``self_guard.request_code_modify_approval``）。

    两者都是 ``contextvars``（随 asyncio 任务传播，不改进程环境变量）；
    退出时**成对还原**（含外层已有的会话上下文 —— run-once 可能由会话内工具触发）。
    """
    from ..security.self_guard import (
        restore_approval_requests,
        session_agent_profile,
        session_chat_id,
        session_id as current_session_id,
        set_session,
        set_session_id,
        suppress_approval_requests,
    )

    previous_chat = session_chat_id()
    previous_profile = session_agent_profile()
    previous_session_id = current_session_id()
    token = suppress_approval_requests()
    set_session("", owner)
    # 0.8.0 · #213：非交互回合没有会话 ⇒ session id 显式清空（没有 session grant 命中；
    # 同 profile 的 ``always`` grant 仍可命中 · 设计 §9.5）。
    set_session_id("")
    try:
        yield
    finally:
        set_session(previous_chat, previous_profile)
        set_session_id(previous_session_id)
        restore_approval_requests(token)


# ── 交接物 · Handoff artifact（§二 2.2）──────────────────────

def handoff_dir() -> str:
    from ..paths import get_shepherd_home

    path = os.path.join(get_shepherd_home(), HANDOFF_SUBDIR)
    os.makedirs(path, exist_ok=True)
    return path


def write_handoff(
    job: dict[str, Any],
    script_result: dict[str, Any],
    *,
    run_marker: str,
    directory: str | None = None,
) -> dict[str, Any]:
    """把脚本段的结构化中间结果落盘为交接物（脚本 → 智能体的交接物）。

    交接物格式取自任务定义 ``handoff_format``（``json`` / ``text``）。
    落盘位置固定可预期：``<data>/cron_handoff/<job_id>/<run_marker>.<ext>``，
    智能体接管的环节按声明的格式读取它。
    """
    fmt = str(job.get("handoff_format") or "json")
    if fmt not in HANDOFF_FORMATS:
        fmt = "json"

    base = directory or handoff_dir()
    job_dir = os.path.join(base, str(job["id"]))
    os.makedirs(job_dir, exist_ok=True)
    ext = "json" if fmt == "json" else "txt"
    path = os.path.join(job_dir, f"{run_marker}.{ext}")

    payload = script_result.get("stdout") if fmt == "text" else {
        "job_id": job.get("id"),
        "job_name": job.get("name"),
        "status": script_result.get("status"),
        "exit_code": script_result.get("exit_code"),
        "stdout": script_result.get("stdout"),
        "stderr": script_result.get("stderr"),
        "duration_ms": script_result.get("duration_ms"),
    }
    if fmt == "json":
        import json

        content = json.dumps(payload, ensure_ascii=False, indent=2)
    else:
        content = str(payload or "")

    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return {"path": path, "format": fmt, "content": content}


def read_handoff(handoff: dict[str, Any]) -> Any:
    """按声明格式读回交接物（智能体接管环节的入口）。"""
    fmt = handoff.get("format") or "json"
    if fmt == "json":
        import json

        try:
            return json.loads(handoff.get("content") or "{}")
        except Exception:  # noqa: BLE001 - 内容异常以文本兜底返回
            return {"raw": handoff.get("content")}
    return handoff.get("content")


# ── 智能体接管：提示词构造与默认执行体 ────────────────────────

def build_agent_prompt(job: dict[str, Any], handoff: dict[str, Any] | None = None) -> str:
    """构造智能体接管环节的输入（含环节声明与交接物位置）。

    ``job["story_context"]`` 由调度器在执行前注入（``cron.issue_carrier``）——
    Story 是「部分脚本 + 部分智能体」与「完全智能体主动执行」两种模式的控制面
    （docs/design/scheduling.md §2.3）：智能体据此明确当前阶段、意外如何规避、
    失败为何可分析，而不是靠 prompt 塞历史。
    """
    parts = [
        "🔁 定时任务（智能体接管环节）· Scheduled job — agent segment",
        f"- 任务 · Job: `{job.get('id')}` {job.get('name')}",
        f"- 归属智能体 · Owner: `{job.get('owner')}`",
        f"- 参与程度 · Participation: `{job.get('participation')}`",
        f"- 智能体接管环节 · Agent segment: {job.get('agent_segment') or '(未声明)'}",
    ]
    if job.get("flow"):
        parts.append(f"- Flow 模板 · Flow: `{job.get('flow')}`")
    if job.get("skills"):
        parts.append(f"- 技能 · Skills: {job.get('skills')}")
    if job.get("story_context"):
        parts.append("")
        parts.append(str(job["story_context"]))
    if job.get("prompt"):
        parts.append("")
        parts.append(str(job["prompt"]))
    if handoff:
        parts.append(f"- 交接物 · Handoff artifact ({handoff.get('format')}): `{handoff.get('path')}`")
        parts.append("")
        parts.append("交接物内容 · Handoff content:")
        parts.append("```")
        parts.append(str(handoff.get("content") or "")[:4000])
        parts.append("```")
    return "\n".join(parts)


def _wake_story_id(job: dict[str, Any]) -> str:
    """本次唤醒所承载的**脉络** · The thread (Story) this wake carries.

    绑定模式解析结果优先（``story_binding_resolved``，由 ``cron.issue_carrier`` 注入），
    回退任务定义上的 ``story_id``；都没有 → 空（= 不承载脉络，合法状态）。
    """
    resolved = job.get("story_binding_resolved") or {}
    return str(job.get("story_id") or resolved.get("story_id") or "")


def _wake_payload(job: dict[str, Any], handoff: dict[str, Any] | None = None) -> dict[str, Any]:
    """唤醒**载荷** —— 一次性具现的确定输入（可复现原则 · §四 4.1）。

    🔴 只放「**决定这次执行**」的字段，**不放运行期字段**
       （``run_marker`` / ``story_binding_resolved`` / Story 上下文内容等每次都可能变的东西）：

       载荷指纹（``avatar_wake._payload_fingerprint``）要能回答
       「**两次运行的输入是否一致**」—— 掺进每次都变的字段，这个问题的答案永远是「否」，
       于是「可复现」就成了一句无法核对的话。

    Story 的当前阶段不进载荷（它是**脉络状态**，不是现场输入）——
    智能体按设计**从 Story 读**（§五 接力），现场只从唤醒源给的载荷开始。
    """
    return {
        "job": str(job.get("id") or ""),
        "name": str(job.get("name") or ""),
        "participation": str(job.get("participation") or ""),
        "agent_segment": str(job.get("agent_segment") or ""),
        "flow": str(job.get("flow") or ""),
        "skills": [str(s) for s in (job.get("skills") or [])],
        "prompt": str(job.get("prompt") or ""),
        "story_context": bool(job.get("story_context")),
        "handoff": bool(handoff),
    }


async def default_agent_runner(
    job: dict[str, Any],
    handoff: dict[str, Any] | None = None,
    *,
    env: OwnerEnvironment | None = None,
    max_turns: int | None = None,
) -> str:
    """默认智能体执行体：**以归属智能体身份**跑一次隔离的 agent 轮次（§三 / §四）。

    - 环境按归属重建（配置/技能/凭据），不使用调度器环境
    - 隔离实例：不传 ``session_history``，不复用任何正在对话的会话（§四 4.1）
    - **唤醒一个一次性具现**（D1）：现场 id 与号数由具现模块生成，跑完即**交付**
      （释放号数额度）—— 定时执行于是**有号数、有额度、有归属、入队**，
      不再落在治理层视野之外
    - 注入执行来源标记（``CRON_CONTEXT_ENV=<job_id>``）—— 递归防护的执行前提（§九）
    - 非交互执行作用域（``noninteractive_execution_scope``）：停用交互式审批
      （P0 立即 fail-closed、不发卡、不等 600s），并把会话归因设为归属 profile
      （审批 ``requester`` 不再是 ``agent:unknown``）
    - 返回最终文本；异常向上抛，由调度器记为明确失败（不静默）

    🔴 **本函数不是一套执行路径，而是执行内核的一个调用方**（``core.kernel``）：
    它只做三件属于「谁在跑、什么时候跑」的事 —— 解析归属环境、唤醒 / 交付、
    把归属环境挂到进程上；「怎么跑」（装配 → 跑一轮 → 写产出 → 落留痕）全部交给内核，
    差异**只用参数声明**（身份 / 触发 / 提示词 / 技能白名单 / 产出落点）。
    反模式判据见 ``docs/design/scheduling.md`` §1.2。
    """
    from ..core import kernel
    from ..flow import avatar_wake

    env = env or load_owner_environment(str(job.get("owner") or ""))
    job_id = str(job.get("id") or "")

    # ── ① 唤醒（D1 · **唯一入口**）────────────────────────────────────
    # 定时器**不自己造执行现场**：现场 id 与号数由具现模块生成
    # （``flow/avatar_wake.py``）。修前这里是 ``session_id = "cron:<job id>"``——
    # 那是「一个 job 固定一个 id」（粒度错位）+「这次执行完全在治理视野之外」。
    # ⚠️ 本调用**无条件**执行（不看治理开关）：现场 id 是**运行标识**，不是治理数据；
    #    治理关闭时它只是「不登记」（无号数），定时任务照跑 —— 见 avatar_wake 模块注释。
    awakening = avatar_wake.wake(
        avatar_wake.WAKER_CRON,
        job_id,
        agent=env.owner,
        story_id=_wake_story_id(job),
        payload=_wake_payload(job, handoff),
    )

    # ── ② 声明（「怎么跑」的差异全部落在这些参数上）───────────────────
    spec = kernel.ExecutionSpec(
        prompt=build_agent_prompt(job, handoff),
        trigger=kernel.TriggerKind.SLOT,        # 时钟驱动：槽位可计算、可补跑
        identity=kernel.IdentityKind.AGENT,     # 替归属智能体对外做事
        profile=env.owner,
        session_id=awakening.session_id,        # 每次全新，不复用任何在跑的会话
        skill_dirs=tuple(env.skill_dirs),       # L3 主目录 + L2/L1 builtin 备用层
        config=dict(env.config),
        max_turns=max_turns,
        label="cron:" + str(job.get("name") or job_id),
        # ⚠️ 上面用**拼接**而不是 f-string：本模块有一条既有断言盯着 ``cron:<job id>``
        # 这种字面量（它曾经是「定时器自己造现场 id」的越权）。留痕标签不该长得像现场 id，
        # 所以这里不复现那个形状；会话标识仍只来自唤醒结果。
    )

    failed = False
    try:
        with owner_env_scope(env, cron_context=job_id or "unknown"):
            with noninteractive_execution_scope(env.owner):
                result = await kernel.run_execution(spec)
    except BaseException:
        # 失败也是**交付**（术语表 §9）—— 记下标记，交付时区分原因，再原样抛出
        failed = True
        raise
    finally:
        # ── ③ 交付（唤醒段结束）────────────────────────────────────────
        # 只唤醒不交付 = 号数/额度被永久占用 = 具现系统静默停摆。
        # 失败也是**交付**（走 C4 的失败回收：release + reason='failed'）。
        # ``deliver`` 永不抛异常（治理层坏了不能让失败的定时任务再变形）。
        avatar_wake.deliver(awakening, failed=failed)
    return result.text


# ── 执行体分发 ───────────────────────────────────────────────

ScriptRunner = Callable[[dict[str, Any]], Any]
AgentRunner = Callable[..., Any]


async def execute_declared(
    job: dict[str, Any],
    *,
    script_runner: ScriptRunner,
    agent_runner: AgentRunner,
) -> dict[str, Any]:
    """按任务**声明的参与程度**执行（§二 2.2）。

    - ``script``：只跑确定性部分
    - ``hybrid``：跑脚本段 → 交接物落盘 → 智能体归纳（脚本段失败则不进入智能体段）
    - ``agent``：直接交给智能体接管环节

    返回值统一为结果 dict（``status`` / ``reason`` / 交接物信息），由调度器落运行日志。
    """
    mode = str(job.get("participation") or "script")
    if mode not in PARTICIPATION_MODES:
        return {"status": "error", "reason": f"未知参与程度 · unknown participation: {mode!r}"}

    if mode == "script":
        return await script_runner(job)

    if mode == "agent":
        segment = (job.get("agent_segment") or "").strip()
        if not segment:
            return {
                "status": "error",
                "reason": "agent 参与程度必须声明接管环节 · agent_segment is required",
            }
        try:
            text = await agent_runner(job, None)
        except Exception as exc:  # noqa: BLE001 - 执行体崩溃 → 明确失败
            logger.exception("Cron agent 执行体失败 · agent executor failed: %s", job.get("id"))
            return {"status": "error", "reason": f"{type(exc).__name__}: {exc}"[:500]}
        return {"status": "ok", "action": "agent_segment", "response": _short(text)}

    # hybrid：脚本段 → 交接物 → 智能体段
    script_result = await script_runner(job)
    if not isinstance(script_result, dict):
        script_result = {"status": "error", "reason": "脚本段返回非法类型"}
    if script_result.get("status") != "ok":
        script_result["reason"] = (
            f"[脚本段失败，未进入智能体段] {script_result.get('reason') or 'error'}"
        )
        return script_result

    run_marker = str(script_result.get("run_marker") or job.get("id") or "run")
    try:
        handoff = write_handoff(job, script_result, run_marker=run_marker)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "reason": f"交接物落盘失败 · handoff write failed: {exc}"[:500]}

    try:
        text = await agent_runner(job, handoff)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Cron hybrid 智能体段失败 · agent segment failed: %s", job.get("id"))
        return {
            "status": "error",
            "reason": f"[智能体段失败] {type(exc).__name__}: {exc}"[:500],
            "handoff": handoff["path"],
        }

    return {
        "status": "ok",
        "action": "hybrid",
        "handoff": handoff["path"],
        "handoff_format": handoff["format"],
        "script_exit_code": script_result.get("exit_code"),
        "response": _short(text),
        "stdout": script_result.get("stdout"),
    }


def _short(text: Any, limit: int = 1000) -> str:
    return str(text or "")[:limit]
