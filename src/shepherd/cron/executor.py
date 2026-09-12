"""执行体分级与归属环境加载 — docs/design/scheduling.md §二 / §三。

本模块回答两个问题：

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

    工具（read_file / send_message / skill_view …）从 ``os.environ`` 读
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

    ``job["story_context"]`` 由调度器在执行前注入（``cron.story_carrier``）——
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
    - 注入执行来源标记（``CRON_CONTEXT_ENV=<job_id>``）—— 递归防护的执行前提（§九）
    - 返回最终文本；异常向上抛，由调度器记为明确失败（不静默）

    重实现点：真正的 LLM 装配在 ``shepherd.core.loop.agent_loop``；本函数做惰性导入，
    使调度模块在无 LLM 依赖（如测试）时也能被导入。
    """
    from ..core.loop import agent_loop
    from ..skills.loader import SkillLoader

    env = env or load_owner_environment(str(job.get("owner") or ""))
    prompt = build_agent_prompt(job, handoff)

    loader = None
    if env.skill_dirs:
        try:
            # L3 专属为主目录，L2/L1 作为 builtin 备用层（与 context/builder.py 同一口径）
            loader = SkillLoader(
                env.skill_dirs[0],
                contract_mode="strict",
                builtin_dirs=env.skill_dirs[1:],
            )
            loader.discover()
        except Exception as exc:  # noqa: BLE001 - 技能装载失败不阻断执行
            logger.warning("技能装载失败 · skill loader init failed: %s", exc)
            loader = None

    config = dict(env.config)
    if max_turns is not None:
        config["max_turns"] = max_turns

    with owner_env_scope(env, cron_context=str(job.get("id") or "unknown")):
        # 隔离实例：独立 session_id（审计可追溯），无对话历史
        text = await agent_loop(
            prompt,
            config,
            loader=loader,
            profile=env.owner,
            session_id=f"cron:{job.get('id')}",
        )
    return text or ""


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
