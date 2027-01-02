"""cron_tool — 智能体侧周期任务通道 · Agent-side cron channel.

设计文档 · Design: docs/design/scheduling.md §九（任务的定义与操作 —— 双通道并存）

任务登记有两条通道：

  - **命令行** ``shepherd cron …`` —— 供人与脚本使用（全量能力：含立即执行一次 / 静态编排 /
    诊断查询）
  - **智能体工具** ``cron``（本文件）—— 供智能体自己登记周期工作

本工具是 CLI 能力之上的**薄封装**，但**边界在工具层强制**（对齐本仓库既有范式：
``skill`` 工具的发布动作内角色门禁、``story_delete`` 工具内接审批）。

为什么必须强边界：智能体创建任务等于获得**持续执行权** —— 一次性动作变成会重复发生的动作。

八条边界（逐条可测 · each testable；1–7 为基础边界，8 为跨归属登记新增 · #173）:

  1. 归属强制 = 调用者自己（``security.roles.current_profile_id()``；**不用**
     ``Profile.tools`` —— 该字段全仓无消费点，是悬空字段），``created_by = agent:<profile>``
  2. ``job_type`` 白名单 —— 禁 ``backup / cleanup / curator``（会删数据的维护类）
  3. ``delivery_target`` —— 默认 ``home``，其余原样下传，越权由**既有闸门**
     ``cron/delivery.validate_delivery_target`` 判定（归属主频道 /
     归属 ``profile.yaml`` 的 ``deployment.delivery_allowlist``）；**不在工具层重复造门禁**
  4. 上限强制 —— ``max_runs`` 必须显式给出且 ≤ 60；``timeout_seconds`` ≤ 1800
  5. 递归防护 —— 由定时任务唤起的智能体（``SHEPHERD_CRON_CONTEXT`` 非空）不得再创建任务
  6. 表达式校验复用 ``cron.scheduler.validate_schedule`` —— 解析失败**明确报错、不落库**
  7. 移除需审批 —— ``remove`` 经审批引擎发卡（``action='cron.remove'``，
     ``risk_level='P0'``）：approve 才移除；reject / 超时 fail-closed 不删
  8. 跨归属登记需审批（#173）—— ``create`` 可选传 ``owner``：不传 / 等于调用者 ⇒ 仍是
     边界 1 的原路径（**无审批**）；``owner != caller`` ⇒ 必须走既有 P0 人类审批
     （``action='cron.create.cross_owner'``），**不能自批**；批准后 scheduler 才接受
     ``owner=<他人>`` 的 ``created_by=agent:<caller>`` 落库，并把审批单 id 写进
     cron 变更审计（一次性消费，重放拒绝）。校验细节在 ``cron/cross_owner.py``

审批层 · Approval layer（``remove`` + 跨归属 ``create``）:

引擎 + 适配器由 Gateway 注入（``set_approval_deps``），当前会话上下文由
``set_cron_remove_context`` 逐消息更新 —— 与 ``tools/story_delete.py`` 同一条链路，
**不另起一套**。归属门禁先于审批：不给他人任务弹用户的审批卡。

有意不提供 · Deliberately absent（塞进来只会让门禁表面积膨胀）:

  - ``run-once`` —— 立即执行一次 = 智能体本可自己干活，登记层不承担该语义
  - ``steps`` —— 静态编排属 ``cron/orchestration.py`` 职责
  - ``audit / wakes / stories`` —— 只读诊断，CLI 已够

命令行绕过后门（``terminal`` 直调 ``shepherd cron create``）由
``security/self_guard.check_command`` **同步拦截** —— 只加工具不堵后门，本通道就只是
「建议性通道」。

审计 · Audit：落库经 ``cron.scheduler`` 写 ``cron/storage.record_job_audit``，
``changed_by`` / ``created_by`` = ``agent:<profile>``（与 CLI 的 ``cli:<user>`` 区分）。

Design: docs/design/scheduling.md §九
"""

from __future__ import annotations

from . import tool_policy

from .tool_policy import CLASS_EXECUTE, RISK_READ_ONLY, RISK_RISKY_WRITE, declare

import json
import logging
import os
import re
import uuid
from typing import Any

from .. import config_loader as _config_loader
from ..approval.guard import approval_guard
from ..config_schema import CONFIG_SCHEMA as _CONFIG_SCHEMA
from ..cron import limits as _limits
from ..cron import policy as _policy
from ..cron import preflight as _preflight
from ..cron import resource_locks as _resource_locks
from ..cron import time_bounds as _time_bounds
from ..cron.agent_run_link import find_run_by_request_id as _find_run_by_request_id
from ..cron.cross_owner import (
    CROSS_OWNER_APPROVAL_ACTION,
    CROSS_OWNER_RISK_LEVEL,
    approval_target as _cross_owner_target,
    is_valid_owner as _valid_owner_name,
)
from ..cron.executor import CRON_CONTEXT_ENV
from ..cron.redact import redact_secrets as _redact_secrets
from ..cron.scheduler import (
    CronError,
    CronJobRunningError,
    CronResourceLockedError,
    CronScheduler,
    create_job,
    get_job,
    list_jobs,
    remove_job,
    result_preview,
    set_job_status,
    update_job,
    validate_schedule,
)
from ..locales import LocaleManager

logger = logging.getLogger(__name__)

# ── 边界常量（单一事实源，测试直接引用）· Boundary constants ──────────
ACTIONS = (
    "list", "show", "create", "update", "enable", "disable", "remove", "renew",
    # #121：只读预检 / 静态计划 / 受控立即执行
    "validate", "dry_run", "run_once",
)
#: 写入型动作（写库或触发真实执行）；``validate`` / ``dry_run`` 只读、不在内。
MUTATING_ACTIONS = (
    "create", "update", "enable", "disable", "remove", "renew", "run_once",
)

#: ``run_once`` 的审批动作名（P0；与 remove / renew 同一条审批链路）
RUN_ONCE_APPROVAL_ACTION = "cron.run_once"

#: ``run_once`` 的 request_id 规范：``[A-Za-z0-9][A-Za-z0-9._-]{7,63}``（8–64 字符）
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,63}$")

#: validate 的「草稿字段」（与 create 同名；给任一 = 走 draft 路径）
DRAFT_FIELDS = (
    "name", "schedule", "job_type", "participation", "agent_segment", "handoff_format",
    "command", "prompt", "skills", "delivery_target", "reaction", "wake_budget_per_hour",
    "flow", "story_binding", "story_window", "max_runs", "timeout_seconds", "until",
    # 041（#123）：调度策略字段
    "misfire_policy", "max_lateness_seconds", "overlap_policy",
    "max_jitter_seconds", "resource_locks",
)

# 边界 2：智能体可登记的执行体类型（维护类不在内）
AGENT_JOB_TYPES = ("script", "hybrid", "agent")
FORBIDDEN_JOB_TYPES = ("backup", "cleanup", "curator")

# 边界 3：投递目标默认值 —— 授权判定只有一处实现
# （``cron/delivery.validate_delivery_target``：归属主频道 / deployment.delivery_allowlist），
# 本工具只补默认值，不重复造门禁。
DEFAULT_DELIVERY_TARGET = "home"

# 边界 4：上限
# ``max_runs`` 的硬上限走**配置键**（默认值唯一真源 = ``config_loader.DEFAULT_CONFIG``；
# 本模块不保留常量副本 —— 两处各写一个数字，迟早漂移）。取值域与
# ``config_schema.CONFIG_SCHEMA`` 同一份（min / max 从这里取，不另抄）。
CRON_MAX_RUNS_LIMIT_KEY = "tools.cron.max_runs_limit"
_CRON_MAX_RUNS_LIMIT_SPEC = _CONFIG_SCHEMA[CRON_MAX_RUNS_LIMIT_KEY]
MAX_RUNS_LIMIT_MIN = int(_CRON_MAX_RUNS_LIMIT_SPEC.min or 1)
MAX_RUNS_LIMIT_MAX = int(_CRON_MAX_RUNS_LIMIT_SPEC.max or 10000)
TIMEOUT_LIMIT = 1800
DEFAULT_TIMEOUT_SECONDS = 600

# 边界 7：移除审批 —— 动作名 + 等待 TTL（秒）· Remove approval action + timeout TTL
REMOVE_APPROVAL_ACTION = "cron.remove"
APPROVAL_TTL_SECONDS = 600

# 边界 8：续期审批（#120）—— 追加额度 / 持久排班都只能**申请**，批准归人
RENEW_APPROVAL_ACTION = "cron.renew"

# 审计原因（审计库数据保持纯英文/稳定，不走 locales）
AUDIT_REASON = "registered via agent cron tool"

# ── Gateway 注入 · Injected by Gateway at init ──
# 与 tools/story_delete.py 同一条链路（approval_guard + 所在会话上下文）
_engine = None    # ApprovalEngine instance
_adapter = None   # FeishuApprovalAdapter (or any ApprovalAdapter)
_chat_id: str = ""
_agent_profile: str = ""

_locales = LocaleManager()


def set_approval_deps(engine, adapter) -> None:
    """注入审批引擎 + 适配器 · Inject approval engine + adapter from Gateway."""
    global _engine, _adapter
    _engine = engine
    _adapter = adapter


def set_cron_remove_context(chat_id: str, agent_profile: str) -> None:
    """设置当前会话上下文 · Set current session context for remove approval."""
    global _chat_id, _agent_profile
    _chat_id = chat_id
    _agent_profile = agent_profile


def set_locale(lang: str) -> None:
    """设置返回消息语言 · Set locale (Gateway aligns it with the status reporter)."""
    global _locales
    _locales = LocaleManager(lang)


def _t(key: str, **kwargs: Any) -> str:
    return _locales.t(f"cron.{key}", **kwargs)


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _reject(code: str, message: str, **extra: Any) -> str:
    """边界拒绝 / 校验失败 —— 明确可读，且**没有任何落库**。"""
    return _dumps({"status": "rejected", "error": code, "message": message, **extra})


def _ok(status: str, message: str, **extra: Any) -> str:
    return _dumps({"status": status, "message": message, **extra})


def _caller() -> str:
    """当前调用者 profile · Caller profile id (identity source: security/roles)."""
    from ..security.roles import current_profile_id

    return current_profile_id()


def _cron_invoked_by() -> str:
    """本智能体是否由定时任务唤起 · Non-empty when this run was launched by a job."""
    return (os.environ.get(CRON_CONTEXT_ENV) or "").strip()


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _provided(value: Any) -> bool:
    """参数是否显式给出（None / 空串 = 未给出）· Was the parameter explicitly given?"""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _owned(job: dict[str, Any] | None, job_id: str, caller: str) -> str | None:
    """归属门禁 —— 返回拒绝消息；通过则 None。

    智能体只能管理自己名下的任务（不得改他人任务 = 借用他人持续执行权）。
    读（list / show）不受此限。
    """
    if job is None:
        return _reject("not_found", _t("not_found", job_id=job_id))
    owner = str(job.get("owner") or "")
    if owner != caller:
        return _reject(
            "not_owned",
            _t("not_owned", job_id=job_id, owner=owner, profile=caller),
            job_id=job_id,
        )
    return None


class MaxRunsLimitConfigError(ValueError):
    """``tools.cron.max_runs_limit`` 的值非法（非整数 / 越界）· Invalid configured cap.

    **不静默换成 60**：手改进文件的错数字必须响亮地报出来（否则实际生效的是
    另一个数，正是要消灭的静默失败）。
    """

    def __init__(self, value: Any) -> None:
        super().__init__(
            f"invalid config: {CRON_MAX_RUNS_LIMIT_KEY}={value!r} "
            f"(expects an int in {MAX_RUNS_LIMIT_MIN}..{MAX_RUNS_LIMIT_MAX})"
        )
        self.value = value


def _validated_max_runs_limit(value: Any) -> int:
    """取值域校验（非 int / 越界 ⇒ 抛 :class:`MaxRunsLimitConfigError`）."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise MaxRunsLimitConfigError(value)
    if value < MAX_RUNS_LIMIT_MIN or value > MAX_RUNS_LIMIT_MAX:
        raise MaxRunsLimitConfigError(value)
    return value


def max_runs_limit() -> int:
    """当前生效的 Agent 侧 ``max_runs`` 上限（现读配置，不缓存）。

    层级：实例层 → Profile 层（``load_config_value``，按调用者 profile 灰度）；
    读的是 ``tools.cron.max_runs_limit``（默认值唯一真源 = ``DEFAULT_CONFIG``）。

    配置层**整体读不到**（YAML 损坏 / 文件权限）⇒ 退回内置默认并告警 —— 配置坏了
    不该让工具连上限都判不了；但**单个非法值**（手改出来的 ``0`` / ``"abc"`` /
    ``20000``）⇒ 抛 :class:`MaxRunsLimitConfigError`，由调用方报 ``config_invalid``。
    """
    try:
        raw = _config_loader.load_config_value(CRON_MAX_RUNS_LIMIT_KEY, agent=_caller())
    except Exception as exc:  # 配置层整体不可用（YAML 损坏等）
        logger.warning("cron cap: 配置层读取失败，退回内置默认 · %s", exc)
        return int(_config_loader.DEFAULT_CONFIG["tools"]["cron"]["max_runs_limit"])
    return _validated_max_runs_limit(raw)


def _cap_or_reject() -> tuple[int | None, str | None]:
    """取生效上限；配置值非法 ⇒ 直接给出 ``config_invalid`` 拒绝报文。"""
    try:
        return max_runs_limit(), None
    except MaxRunsLimitConfigError as exc:
        return None, _reject(
            "config_invalid",
            _t(
                "config_invalid",
                config_key=CRON_MAX_RUNS_LIMIT_KEY,
                value=exc.value,
                min=MAX_RUNS_LIMIT_MIN,
                max=MAX_RUNS_LIMIT_MAX,
            ),
            config_key=CRON_MAX_RUNS_LIMIT_KEY,
            config_value=exc.value,
        )


def _until_or_reject(value: Any) -> tuple[str | None, str | None]:
    """归一化 ``until`` 参数；非法 / 已过去 ⇒ 给出拒绝报文（不落库）."""
    try:
        normalized = _time_bounds.normalize_until(value)
        if normalized is None:
            return None, None
        _time_bounds.ensure_future(normalized)
        return normalized, None
    except _time_bounds.UntilError as exc:
        return None, _reject(
            exc.code,
            _t(exc.code, value=value, fmt=_time_bounds.INPUT_FORMAT_HINT),
            value=value,
        )


def _policy_or_reject(
    *,
    misfire_policy: Any = None,
    max_lateness_seconds: Any = None,
    overlap_policy: Any = None,
    max_jitter_seconds: Any = None,
    resource_locks: Any = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """校验并规范化调度策略字段（#123）；非法 ⇒ 拒绝报文（不落库）。"""
    try:
        normalized = _policy.normalize_policy_fields(
            misfire_policy=misfire_policy,
            max_lateness_seconds=max_lateness_seconds,
            overlap_policy=overlap_policy,
            max_jitter_seconds=max_jitter_seconds,
            resource_locks=resource_locks,
        )
    except _policy.PolicyError as exc:
        if exc.code == _policy.CODE_MISFIRE_POLICY_INVALID:
            message = _t(
                "misfire_policy_invalid",
                value=misfire_policy, valid="/".join(_policy.MISFIRE_POLICIES),
            )
        elif exc.code == _policy.CODE_OVERLAP_POLICY_INVALID:
            message = _t(
                "overlap_policy_invalid",
                value=overlap_policy, valid="/".join(_policy.OVERLAP_POLICIES),
            )
        elif exc.code == _policy.CODE_MAX_LATENESS_INVALID:
            message = _t(
                "max_lateness_invalid",
                value=max_lateness_seconds, max=_policy.MAX_LATENESS_SECONDS_MAX,
            )
        elif exc.code == _policy.CODE_MAX_JITTER_INVALID:
            message = _t(
                "max_jitter_invalid",
                value=max_jitter_seconds, max=_policy.MAX_JITTER_SECONDS_MAX,
            )
        else:
            message = _t("resource_locks_invalid", error=str(exc))
        return None, _reject(exc.code, message)
    return normalized, None


def _active_locks(job: dict[str, Any]) -> list[dict[str, Any]]:
    """该任务声明的锁名当前被谁持有（只读；锁表不可用 ⇒ 空列表，不掀翻 show）。"""
    names = _policy.effective_policy(job)["resource_locks"]
    if not names:
        return []
    try:
        rows = _resource_locks.active_for(names)
    except Exception:  # noqa: BLE001 - 只读展示，查不到不等于坏
        return []
    return [
        {
            "name": row.get("name"),
            "job_id": row.get("job_id"),
            "holder_run_id": row.get("holder_run_id"),
            "acquired_at": row.get("acquired_at"),
            "expires_at": row.get("expires_at"),
        }
        for row in rows
    ]


def _check_limits(max_runs: Any, timeout_seconds: Any, limit: int) -> str | None:
    """边界 4：max_runs 必填且 ≤ 生效上限；timeout ≤ 上限。返回拒绝消息或 None。"""
    runs = _as_int(max_runs)
    if runs is None:
        return _reject("max_runs_required", _t("max_runs_required", limit=limit))
    if runs < MAX_RUNS_LIMIT_MIN or runs > limit:
        return _reject(
            "max_runs_out_of_range",
            _t("max_runs_out_of_range", value=max_runs, limit=limit),
        )
    timeout = _as_int(timeout_seconds)
    if timeout is None or timeout <= 0 or timeout > TIMEOUT_LIMIT:
        return _reject(
            "timeout_out_of_range",
            _t("timeout_out_of_range", value=timeout_seconds, limit=TIMEOUT_LIMIT),
        )
    return None


def _approval_deps_unavailable(engine_key: str, adapter_key: str) -> str | None:
    """审批前置（三条审批路径共用）：引擎 / 适配器未注入 → 明确报错。

    绝不静默等待超时（那会让智能体以为「申请已发出」，实则永远不会有人决策）。
    文案按路径各给各的（``engine_key`` / ``adapter_key``：移除说「未移除」、跨归属
    登记说「未创建」、续期说「续期未生效」），判据只有这一处。
    """
    if _engine is None:
        return _reject("approval_engine_missing", _t(engine_key))
    if _adapter is None:
        return _reject("approval_adapter_missing", _t(adapter_key))
    return None


def _approval_unavailable() -> str | None:
    """边界 7 前置：移除审批的引擎 / 适配器未注入 → 明确报错。"""
    return _approval_deps_unavailable("engine_not_configured", "adapter_not_configured")


def _summary(job: dict[str, Any], *, latest_run_id: str | None = None) -> dict[str, Any]:
    """任务摘要 · Compact job summary for list（0.3.1 S3-d 追加 ``latest_run_id``）。

    #120 追加额度字段：``runs_remaining`` / ``estimated_exhaustion_at`` /
    ``stop_reason``（为什么停了 —— 耗尽 / 批准被撤销）。
    #521 追加时间侧字段：``until``（原始上限）/ ``estimated_stop_at``（两个上限中更早者）/
    ``stop_basis``（``runs`` | ``until`` | ``None`` —— 先到先停到底是哪个先到）。
    既有键保持原位不动。
    """
    view = _limits.limit_view(job)
    return {
        "job_id": job.get("id"),
        "name": job.get("name"),
        "owner": job.get("owner"),
        "job_type": job.get("job_type"),
        "participation": job.get("participation"),
        "schedule": job.get("schedule"),
        "status": job.get("status"),
        "next_run_at": job.get("next_run_at"),
        "run_count": job.get("run_count"),
        "max_runs": job.get("max_runs"),
        "runs_remaining": view["runs_remaining"],
        "estimated_exhaustion_at": view["estimated_exhaustion_at"],
        "stop_reason": job.get("stop_reason"),
        "timeout_seconds": job.get("timeout_seconds"),
        "delivery_target": job.get("delivery_target"),
        "latest_run_id": latest_run_id,
        "until": view["until"],
        "estimated_stop_at": view["estimated_stop_at"],
        "stop_basis": view["stop_basis"],
        # 041（#123）：生效调度策略 + 本次已加抖动（show / list 都读它）
        "next_run_jitter_seconds": int(job.get("next_run_jitter_seconds") or 0),
        "effective_policy": _policy.effective_policy(job),
    }


def _latest_run_view(job_ids: list[str]) -> dict[str, dict[str, Any]]:
    """只读投影（flow.db 不可用/断链时降级为日志事实；不抛错）。"""
    from ..cron import read_view

    return {row["job_id"]: row for row in read_view.latest_run_view(job_ids)}


async def handler(
    action: str = "",
    job_id: str = "",
    name: str = "",
    schedule: str = "",
    job_type: str = "",
    participation: str = "",
    agent_segment: str = "",
    handoff_format: str = "",
    command: str = "",
    prompt: str = "",
    skills: str = "",
    delivery_target: str = "",
    reaction: str = "",
    wake_budget_per_hour: int | None = None,
    flow: str = "",
    story_binding: str = "",
    story_window: str = "",
    max_runs: int | None = None,
    timeout_seconds: int | None = None,
    until: str = "",
    clear_until: bool = False,
    reason: str = "",
    kind: str = "",
    add_runs: int | None = None,
    review_days: int | None = None,
    request_id: str = "",
    owner: str = "",
    misfire_policy: str = "",
    max_lateness_seconds: int | None = None,
    overlap_policy: str = "",
    max_jitter_seconds: int | None = None,
    resource_locks: str = "",
) -> str:
    """登记 / 管理本智能体自己的周期任务 · Manage this agent's own periodic jobs.

    Args:
        action: list | show | create | update | enable | disable | remove | renew
        job_id: 任务 id（show / update / enable / disable / remove / renew 必填）
        name: 任务名称（create 必填）
        schedule: cron 表达式（5 或 6 段）
        job_type: script | hybrid | agent
        participation: script | hybrid | agent（默认按 job_type 推断）
        agent_segment: 智能体接管环节（hybrid / agent 必填）
        handoff_format: json | text（hybrid 必填）
        command: 脚本段命令（script / hybrid）
        prompt: 智能体段提示词（agent）
        skills: 逗号分隔的技能名
        delivery_target: 投递目标（默认 home；归属可用范围由归属 profile.yaml 的
            deployment.delivery_allowlist 决定，越权会被明确拒绝）
        reaction: always | on_failure | never
        wake_budget_per_hour: 每小时唤醒预算
        flow: Flow 模板名（Story 触发）
        story_binding: Story 绑定模式
        story_window: Story 窗口粒度
        max_runs: 最大执行次数（create 必填，不超过生效上限 tools.cron.max_runs_limit，默认 60）
        timeout_seconds: 单次超时秒数（默认 600，≤ 1800）
        until: 时间上限（create / update / renew）：授权窗口右端点，归一化为
            YYYY-MM-DD HH:MM:SS（'2027-03-31' ⇒ 当天 23:59:59；含端点）。到期任务停用。
            create 可选；update 只能收紧（推后 / 清除被拒 —— 推后要人类批准）；
            renew + kind=until 必填，且必须严格晚于当前 until（绝对值）
        clear_until: 清除时间上限（**仅人类 CLI**；智能体调用一律被拒）
        reason: 变更理由（审计留痕）
        kind: 续期种类（renew）：extend 追加 max_runs / persistent 持久排班 /
            until 推后时间上限（需 until；其余两种不接受 until）
        owner: 目标归属 profile（**仅 create**；省略 / 等于调用者 ⇒ 原路径无审批；
            跨归属 ⇒ 需人类审批，批准后才落库，见边界 8）

    Returns:
        JSON 字符串：``status`` = 落库结果 / ``rejected``（边界或校验拒绝）/
        ``remove_rejected`` / ``remove_timeout``（审批未通过，fail-closed）/
        ``cross_owner_rejected`` / ``cross_owner_timeout``（跨归属登记审批未通过，
        fail-closed，不落库）/ ``error``（框架侧异常）。**拒绝路径不落库。**
    """
    action = (action or "").strip().lower()
    if action not in ACTIONS:
        return _reject(
            "invalid_action",
            _t("action_invalid", action=action or "-", valid="/".join(ACTIONS)),
        )

    caller = _caller()
    changed_by = f"agent:{caller}"

    # ``owner`` 只对登记（create）有意义；改/停/删他人任务没有审批通道 ⇒ 明确拒绝
    # （放在读分支之前：带了 owner 的读请求同样拒，规则只认动作，不看先后）
    if action != "create" and _provided(owner):
        return _reject("owner_only_for_create", _t("owner_only_for_create", action=action))

    # ``clear_until`` 只属于 update 的人类路径：智能体在任何动作上都不能清除时间上限
    # （清除 = 放宽，见设计 §5.1；改期请用 update 收紧或让人类走 CLI）
    if clear_until:
        return _reject("until_clear_denied", _t("until_clear_denied", job_id=job_id or "-"))

    # ── 只读：list / show（读不受归属限制 —— 读操作永远放行）─────────
    if action == "list":
        jobs = list_jobs()
        if not jobs:
            return _ok("ok", _t("list_empty"), count=0, jobs=[])
        latest = _latest_run_view([job["id"] for job in jobs])
        return _ok(
            "ok",
            _t("list_ok", count=len(jobs)),
            count=len(jobs),
            jobs=[
                _summary(j, latest_run_id=(latest.get(j["id"]) or {}).get("run_id"))
                for j in jobs
            ],
        )

    if action == "show":
        if not _provided(job_id):
            return _reject("job_id_required", _t("job_id_required"))
        job = get_job(job_id.strip())
        if job is None:
            return _reject("not_found", _t("not_found", job_id=job_id))
        payload_job = dict(job)
        payload_job.update(_limits.limit_view(payload_job))
        # 041（#123）：生效策略 + 该任务声明的锁当前被谁持有
        payload_job["effective_policy"] = _policy.effective_policy(job)
        payload_job["active_locks"] = _active_locks(job)
        payload_job["grants"] = [
            {**g, "review_due": _limits.review_due(job, g)}
            for g in _limits.list_grants(job["id"])
        ]
        latest = _latest_run_view([job["id"]]).get(job["id"])
        if latest:
            payload_job["latest_run"] = {
                "run_id": latest.get("run_id"),
                "run_state": latest.get("run_state"),
                "run_status": latest.get("run_status"),
                "effective_status": latest.get("effective_status"),
                "attempt_status": latest.get("attempt_status"),
                "trigger_kind": latest.get("trigger_kind"),
                "started_at": latest.get("started_at"),
                "missed_count": int(latest.get("missed_count") or 0),
                "skipped_count": int(latest.get("skipped_count") or 0),
                "skip_reason": latest.get("skip_reason"),
                "scheduled_for": latest.get("scheduled_for"),
            }
        return _ok("ok", _t("show_ok", job_id=job.get("id")), job=payload_job)

    # ── validate（#121）：只读预检 —— 支持本人 job_id 或 draft（不落库、不审批）──
    if action == "validate":
        return await _validate(
            caller=caller,
            changed_by=changed_by,
            job_id=job_id,
            name=name,
            schedule=schedule,
            job_type=job_type,
            participation=participation,
            agent_segment=agent_segment,
            handoff_format=handoff_format,
            command=command,
            prompt=prompt,
            skills=skills,
            delivery_target=delivery_target,
            reaction=reaction,
            wake_budget_per_hour=wake_budget_per_hour,
            flow=flow,
            story_binding=story_binding,
            story_window=story_window,
            max_runs=max_runs,
            timeout_seconds=timeout_seconds,
            until=until,
            misfire_policy=misfire_policy,
            max_lateness_seconds=max_lateness_seconds,
            overlap_policy=overlap_policy,
            max_jitter_seconds=max_jitter_seconds,
            resource_locks=resource_locks,
        )

    # ── 边界 5：递归防护 —— 由定时任务唤起的智能体不得再登记新任务 ──
    if action == "create":
        launched_by = _cron_invoked_by()
        if launched_by:
            return _reject(
                "recursion_denied",
                _t("recursion_denied", job_id=launched_by),
                invoked_by=launched_by,
            )

    # ── 写入型动作：先做归属门禁（读已在上方返回）──────────────────
    existing = None
    if action != "create":
        if not _provided(job_id):
            return _reject("job_id_required", _t("job_id_required"))
        denied = _owned(get_job(job_id.strip()), job_id.strip(), caller)
        if denied:
            return denied
        existing = get_job(job_id.strip())
        job_id = job_id.strip()

    if action == "create":
        return await _create(
            caller=caller,
            changed_by=changed_by,
            owner=owner,
            name=name,
            schedule=schedule,
            job_type=job_type,
            participation=participation,
            agent_segment=agent_segment,
            handoff_format=handoff_format,
            command=command,
            prompt=prompt,
            skills=skills,
            delivery_target=delivery_target,
            reaction=reaction,
            wake_budget_per_hour=wake_budget_per_hour,
            flow=flow,
            story_binding=story_binding,
            story_window=story_window,
            max_runs=max_runs,
            timeout_seconds=timeout_seconds,
            until=until,
            reason=reason,
            misfire_policy=misfire_policy,
            max_lateness_seconds=max_lateness_seconds,
            overlap_policy=overlap_policy,
            max_jitter_seconds=max_jitter_seconds,
            resource_locks=resource_locks,
        )

    if action == "update":
        return _update(
            job_id=job_id,
            existing=existing or {},
            changed_by=changed_by,
            name=name,
            schedule=schedule,
            participation=participation,
            agent_segment=agent_segment,
            handoff_format=handoff_format,
            command=command,
            prompt=prompt,
            skills=skills,
            delivery_target=delivery_target,
            reaction=reaction,
            wake_budget_per_hour=wake_budget_per_hour,
            flow=flow,
            story_binding=story_binding,
            story_window=story_window,
            max_runs=max_runs,
            timeout_seconds=timeout_seconds,
            until=until,
            reason=reason,
            misfire_policy=misfire_policy,
            max_lateness_seconds=max_lateness_seconds,
            overlap_policy=overlap_policy,
            max_jitter_seconds=max_jitter_seconds,
            resource_locks=resource_locks,
        )

    if action in ("enable", "disable"):
        status = "active" if action == "enable" else "disabled"
        try:
            ok = set_job_status(
                job_id, status, changed_by=changed_by,
                reason=reason or AUDIT_REASON,
            )
        except CronError as exc:
            return _reject("cron_error", str(exc))
        if not ok:
            return _reject("not_found", _t("not_found", job_id=job_id))
        return _ok(
            action + "d",
            _t("enabled" if action == "enable" else "disabled", job_id=job_id),
            job_id=job_id,
            new_status=status,
        )

    if action == "renew":
        # 边界 8：续期只能**申请**（人类批准才生效）；由定时任务唤起的运行一律拒绝
        return await _renew(
            job_id=job_id,
            existing=existing or {},
            caller=caller,
            kind=kind,
            add_runs=add_runs,
            until=until,
            review_days=review_days,
            request_id=request_id,
            reason=reason,
        )

    # ── dry_run（#121）：只接受本人 job_id —— 静态计划 + 固定 unsupported ──
    if action == "dry_run":
        return _dry_run(job=existing or {}, job_id=job_id)

    # ── run_once（#121）：递归门禁 → request_id → 幂等预查 → preflight → P0 审批 → 执行 ──
    if action == "run_once":
        return await _run_once(
            job=existing or {},
            job_id=job_id,
            caller=caller,
            request_id=request_id,
            reason=reason,
        )

    # action == "remove" —— 边界 7：移除需审批。
    # 归属门禁已在写入型动作入口处通过（他人任务在这里之前就被拒，绝不弹卡）。
    unavailable = _approval_unavailable()
    if unavailable:
        return unavailable

    job = existing or {}
    approval_target = f"cron job {job_id}"
    # 防重复申请（同 action + 同 target 未决）· Prevent duplicate pending requests
    if _engine.has_pending(REMOVE_APPROVAL_ACTION, approval_target):
        return _reject(
            "duplicate_pending",
            _t("duplicate_pending", job_id=job_id),
            job_id=job_id,
        )

    async with approval_guard(
        action=REMOVE_APPROVAL_ACTION,
        target=approval_target,
        # 🔴 只有 remove 要审批 —— 这一档来自**动作级声明**（cron.remove ⇒ P0）。
        #    「建一条定时」走不到这里：它不需要审批（这就是「工具 × 动作」的意义）。
        risk_level=tool_policy.approval_level("cron", action="remove"),
        requester=_agent_profile or "agent:unknown",
        chat_id=_chat_id,
        context={
            "job_id": job_id,
            "job_name": job.get("name") or "",
            "owner": job.get("owner") or "",
            "reason": reason,
        },
        timeout=APPROVAL_TTL_SECONDS,
        engine=_engine,
        adapter=_adapter,
    ) as req:
        if req.approved():
            # 用户批准 → 执行移除 · User approved → execute removal
            try:
                removed = remove_job(job_id, changed_by=changed_by)
            except CronError as exc:
                return _reject("cron_error", str(exc))
            if not removed:
                return _reject("not_found", _t("not_found", job_id=job_id))
            return _ok(
                "removed",
                _t("removed", job_id=job_id),
                job_id=job_id,
                approval_id=req.id,
            )

        if req.rejected():
            # 用户拒绝 → 不删除 · User rejected → keep the job (fail-closed)
            return _ok(
                "remove_rejected",
                _t("remove_rejected", job_id=job_id),
                job_id=job_id,
                approval_id=req.id,
            )

        # 超时 → 不删除（fail-closed）· Timeout → do NOT remove
        return _ok(
            "remove_timeout",
            _t("remove_timeout", job_id=job_id),
            job_id=job_id,
            approval_id=req.id,
        )

    # 不可达 · Unreachable — defensive fallback（所有分支已返回）
    return _reject("remove_unexpected_state", _t("unexpected_state", job_id=job_id))


def _cross_owner_approval_unavailable() -> str | None:
    """边界 8 前置：审批引擎 / 适配器未注入 ⇒ 明确报错、**不落库**。

    与另外两条审批路径同一判据（``_approval_deps_unavailable``：引擎 + 适配器
    必须都在），只是文案说「未创建」而不是「未移除」/「续期未生效」。
    """
    return _approval_deps_unavailable(
        "cross_owner_engine_not_configured", "cross_owner_adapter_not_configured"
    )


async def _create(
    *,
    caller: str,
    changed_by: str,
    owner: str,
    name: str,
    schedule: str,
    job_type: str,
    participation: str,
    agent_segment: str,
    handoff_format: str,
    command: str,
    prompt: str,
    skills: str,
    delivery_target: str,
    reaction: str,
    wake_budget_per_hour: int | None,
    flow: str,
    story_binding: str,
    story_window: str,
    max_runs: int | None,
    timeout_seconds: int | None,
    until: str,
    reason: str,
    misfire_policy: Any = None,
    max_lateness_seconds: Any = None,
    overlap_policy: Any = None,
    max_jitter_seconds: Any = None,
    resource_locks: Any = None,
) -> str:
    """create 分支 —— 边界逐条前置，全部通过才落库。

    边界 8（#173）：``owner`` 显式给出且 ``!= caller`` ⇒ **先审批再落库**（既有 P0
    人类审批，approve 才 ``create_job(owner=..., cross_owner_approval=<id>)``；
    reject / 超时 fail-closed，不落库）。不传 / 等于调用者 ⇒ 边界 1 原路径，无审批。
    """
    # 边界 2：执行体白名单（维护类会删数据，只能由人从命令行登记）
    jt = (job_type or "").strip().lower()
    if jt not in AGENT_JOB_TYPES:
        return _reject(
            "job_type_forbidden",
            _t(
                "job_type_forbidden",
                job_type=jt or "-",
                allowed="/".join(AGENT_JOB_TYPES),
                forbidden="/".join(FORBIDDEN_JOB_TYPES),
            ),
            job_type=jt,
        )

    # 边界 4：上限（读取点唯一 = max_runs_limit()；配置值非法 ⇒ config_invalid 拒绝）
    timeout = DEFAULT_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    limit, cap_reject = _cap_or_reject()
    if cap_reject:
        return cap_reject
    assert limit is not None  # cap_reject 已在上面返回
    limited = _check_limits(max_runs, timeout, limit)
    if limited:
        return limited

    # 时间上限（#521）：可选；非法 / 已过去 ⇒ 拒绝且不落库
    until_norm, until_reject = _until_or_reject(until)
    if until_reject:
        return until_reject

    # 调度策略（#123）：可选；非法 ⇒ 拒绝且不落库
    policy_fields, policy_reject = _policy_or_reject(
        misfire_policy=_provided(misfire_policy) and str(misfire_policy).strip() or None,
        max_lateness_seconds=max_lateness_seconds,
        overlap_policy=_provided(overlap_policy) and str(overlap_policy).strip() or None,
        max_jitter_seconds=max_jitter_seconds,
        resource_locks=resource_locks if _provided(resource_locks) else None,
    )
    if policy_reject:
        return policy_reject
    assert policy_fields is not None

    # 边界 6：表达式前置校验（复用 scheduler.validate_schedule）
    try:
        expr = validate_schedule(schedule)
    except CronError as exc:
        return _reject("invalid_schedule", _t("invalid_schedule", error=str(exc)))

    # ── 边界 8：跨归属登记 ⇒ 人类审批门禁（卡先弹，批准才落库）──────────
    owner_eff = owner.strip() if _provided(owner) else caller
    approval_id: str | None = None
    if owner_eff != caller:
        if not _valid_owner_name(owner_eff):
            # 归属名非法 ⇒ 连卡都不该弹（卡上的 owner 必须是能对应到 profile 的名字）
            return _reject(
                "owner_invalid", _t("owner_invalid", owner=owner_eff), owner=owner_eff
            )
        unavailable = _cross_owner_approval_unavailable()
        if unavailable:
            return unavailable
        target = _cross_owner_target((name or "").strip(), owner_eff)
        # 防重复申请（同 action + 同 target 未决）· Prevent duplicate pending requests
        if _engine.has_pending(CROSS_OWNER_APPROVAL_ACTION, target):
            return _reject(
                "duplicate_pending",
                _t("cross_owner_duplicate_pending", owner=owner_eff, name=name),
                owner=owner_eff,
            )
        async with approval_guard(
            action=CROSS_OWNER_APPROVAL_ACTION,
            target=target,
            # P0：借用他人持续执行权，与 cron.remove 同档（不新增权限档）
            risk_level=CROSS_OWNER_RISK_LEVEL,
            requester=changed_by,          # agent:<caller>（与 created_by 同源）
            chat_id=_chat_id,
            context={
                "reason": _t(
                    "cross_owner_card_reason", caller=caller, owner=owner_eff, name=name
                ),
                "job_name": (name or "").strip(),
                "owner": owner_eff,
                "caller": caller,
                "schedule": expr,
                "job_type": jt,
                "max_runs": _as_int(max_runs),
                "until": until_norm or "",
                "change_reason": reason,
            },
            timeout=APPROVAL_TTL_SECONDS,
            engine=_engine,
            adapter=_adapter,
        ) as req:
            if not req.approved():
                # 拒绝 / 超时 ⇒ fail-closed：**不落库**（绝不拿未批准的凭据创建）
                rejected = req.rejected()
                return _ok(
                    "cross_owner_rejected" if rejected else "cross_owner_timeout",
                    _t(
                        "cross_owner_rejected" if rejected else "cross_owner_timeout",
                        owner=owner_eff,
                        name=name,
                    ),
                    owner=owner_eff,
                    approval_id=req.id,
                )
            approval_id = req.id

    try:
        job = create_job(
            name=name,
            schedule=expr,
            job_type=jt,
            owner=owner_eff,               # 边界 1：默认 = 调用者；跨归属已过审批门禁
            created_by=changed_by,         # 审计身份：agent:<profile>
            cross_owner_approval=approval_id,  # 边界 8：一次性审批凭据（无 / 同 owner ⇒ None）
            participation=participation or None,
            agent_segment=agent_segment or None,
            handoff_format=handoff_format or None,
            # 边界 3：只补默认值 —— 授权判定唯一实现在 create_job 内
            # （cron/delivery.validate_delivery_target），越权会抛 CronError
            delivery_target=(delivery_target or DEFAULT_DELIVERY_TARGET).strip(),
            reaction=(reaction or "on_failure").strip(),
            wake_budget_per_hour=wake_budget_per_hour,
            command=command or None,
            prompt=prompt or None,
            skills=skills or None,
            flow=flow or None,
            story_binding=story_binding or None,
            story_window=story_window or None,
            steps=None,                    # 静态编排不在工具通道（§九 双通道能力差异）
            max_runs=_as_int(max_runs),
            timeout_seconds=_as_int(timeout) or DEFAULT_TIMEOUT_SECONDS,
            until=until_norm,
            max_runs_limit=limit,
            reason=reason or AUDIT_REASON,
            misfire_policy=policy_fields.get("misfire_policy"),
            max_lateness_seconds=policy_fields.get("max_lateness_seconds"),
            overlap_policy=policy_fields.get("overlap_policy"),
            max_jitter_seconds=policy_fields.get("max_jitter_seconds"),
            resource_locks=policy_fields.get("resource_locks"),
        )
    except CronError as exc:
        return _reject("cron_error", str(exc))
    except Exception as exc:  # noqa: BLE001 - 框架侧异常如实回报，不静默
        return _dumps({"status": "error", "error": type(exc).__name__, "message": str(exc)})

    extra: dict[str, Any] = {}
    if approval_id:
        extra = {"cross_owner_approval_id": approval_id}
    return _ok(
        "created",
        _t(
            "created",
            job_id=job["id"],
            job_type=job["job_type"],
            participation=job["participation"],
            next_run=job["next_run_at"],
        ),
        job=_summary(job),
        owner=job["owner"],
        created_by=job["created_by"],
        **extra,
    )


def _update(
    *,
    job_id: str,
    existing: dict[str, Any],
    changed_by: str,
    name: str,
    schedule: str,
    participation: str,
    agent_segment: str,
    handoff_format: str,
    command: str,
    prompt: str,
    skills: str,
    delivery_target: str,
    reaction: str,
    wake_budget_per_hour: int | None,
    flow: str,
    story_binding: str,
    story_window: str,
    max_runs: int | None,
    timeout_seconds: int | None,
    until: str,
    reason: str,
    misfire_policy: Any = None,
    max_lateness_seconds: Any = None,
    overlap_policy: Any = None,
    max_jitter_seconds: Any = None,
    resource_locks: Any = None,
) -> str:
    """update 分支 —— 只改显式给出的字段；上限与投递目标边界同样适用。"""
    changes: dict[str, Any] = {}
    for field, value in (
        ("name", name),
        ("command", command),
        ("prompt", prompt),
        ("skills", skills),
        ("participation", participation),
        ("agent_segment", agent_segment),
        ("handoff_format", handoff_format),
        ("reaction", reaction),
        ("flow", flow),
        ("story_binding", story_binding),
        ("story_window", story_window),
    ):
        if _provided(value):
            changes[field] = value.strip()

    if _provided(schedule):
        try:
            changes["schedule"] = validate_schedule(schedule)
        except CronError as exc:
            return _reject("invalid_schedule", _t("invalid_schedule", error=str(exc)))

    if _provided(delivery_target):
        # 边界 3：授权判定交给 scheduler（update_job → validate_delivery_target）
        changes["delivery_target"] = delivery_target.strip()

    if max_runs is not None:
        limit, cap_reject = _cap_or_reject()
        if cap_reject:
            return cap_reject
        assert limit is not None
        runs = _as_int(max_runs)
        if runs is None or runs < MAX_RUNS_LIMIT_MIN or runs > limit:
            return _reject(
                "max_runs_out_of_range",
                _t("max_runs_out_of_range", value=max_runs, limit=limit),
            )
        # 边界 8：智能体 update 只能**下调**上限 —— 提高 = 给自己续期，
        # 必须走 action=renew（人类批准）。已停用的耗尽任务也不能借此复活。
        current = existing.get("max_runs")
        if current is not None and runs > int(current):
            return _reject(
                "max_runs_raise_denied",
                _t("max_runs_raise_denied", job_id=job_id, current=current),
                job_id=job_id,
                current=current,
                requested=runs,
            )
        changes["max_runs"] = runs

    # 时间上限（#521 · §5.1）：智能体**只能收紧** —— 原来没有时设置 / 提前；
    # 推后（放宽 = 给自己续期）⇒ until_raise_denied；清除 ⇒ until_clear_denied
    # （清除已在入口处拦下，这里留一条防御性判据）。
    if _provided(until):
        until_norm, until_reject = _until_or_reject(until)
        if until_reject:
            return until_reject
        assert until_norm is not None
        current_until = existing.get("until")
        if current_until and until_norm > str(current_until):
            return _reject(
                "until_raise_denied",
                _t("until_raise_denied", job_id=job_id, current=current_until),
                job_id=job_id,
                current=current_until,
                requested=until_norm,
            )
        changes["until"] = until_norm

    if timeout_seconds is not None:
        timeout = _as_int(timeout_seconds)
        if timeout is None or timeout <= 0 or timeout > TIMEOUT_LIMIT:
            return _reject(
                "timeout_out_of_range",
                _t("timeout_out_of_range", value=timeout_seconds, limit=TIMEOUT_LIMIT),
            )
        changes["timeout_seconds"] = timeout

    if wake_budget_per_hour is not None:
        budget = _as_int(wake_budget_per_hour)
        if budget is None or budget < 0:
            return _reject(
                "wake_budget_invalid",
                _t("wake_budget_invalid", value=wake_budget_per_hour),
            )
        changes["wake_budget_per_hour"] = budget

    # 调度策略（#123）：只改显式给出的字段；未给保持原值
    policy_given = {
        "misfire_policy": misfire_policy if _provided(misfire_policy) else None,
        "max_lateness_seconds": max_lateness_seconds,
        "overlap_policy": overlap_policy if _provided(overlap_policy) else None,
        "max_jitter_seconds": max_jitter_seconds,
        "resource_locks": resource_locks if _provided(resource_locks) else None,
    }
    if any(v is not None for v in policy_given.values()):
        policy_fields, policy_reject = _policy_or_reject(**policy_given)
        if policy_reject:
            return policy_reject
        changes.update(policy_fields or {})

    if not changes:
        return _reject("no_changes", _t("no_changes"))

    try:
        job = update_job(
            job_id, changes, changed_by=changed_by, reason=reason or AUDIT_REASON,
        )
    except CronError as exc:
        return _reject("cron_error", str(exc))
    except Exception as exc:  # noqa: BLE001
        return _dumps({"status": "error", "error": type(exc).__name__, "message": str(exc)})

    return _ok(
        "updated",
        _t("updated", job_id=job["id"], fields=", ".join(sorted(changes))),
        job=_summary(job),
    )


async def _renew(
    *,
    job_id: str,
    existing: dict[str, Any],
    caller: str,
    kind: str,
    add_runs: int | None,
    until: str = "",
    review_days: int | None,
    request_id: str,
    reason: str,
) -> str:
    """续期申请（#120 / #521）—— 只能**申请**：批准归人（P0 审批卡），拒绝 / 超时 fail-closed。

    三种批准种类（``GRANT_KINDS``）：
      - ``extend``：追加 ``max_runs``（需 ``add_runs``；``until`` 必须为空）。
      - ``persistent``：持久排班（``max_runs = NULL``，带 review 日期）。
      - ``until``（#521 §5.2）：把时间上限推后到 ``until``（绝对值，必须严格晚于当前
        ``until`` 且在未来）。任务必须已有 ``until``（没有 ⇒ ``renew_until_no_bound``；
        首次设置用 ``update``，那是收紧）。

    边界 8 · 自续期拒绝：
      - 由定时任务唤起的智能体运行（``SHEPHERD_CRON_CONTEXT`` 非空）一律拒绝 ——
        调度里的智能体不得给自己的任务续期（命令行 ``shepherd cron renew`` 由 SelfGuard 拦）。
      - 幂等：request_id 相同 → 重放既有结果（同一 request 只落地一次、不重复加额度 /
        不重复推后期限）。
    """
    launched_by = _cron_invoked_by()
    if launched_by:
        return _reject(
            "self_extension_denied",
            _t("self_extension_denied", job_id=job_id),
            invoked_by=launched_by,
        )

    renewal_kind = (kind or "").strip().lower() or _limits.GRANT_EXTEND
    if renewal_kind not in _limits.GRANT_KINDS:
        return _reject(
            "renew_kind_invalid",
            _t("renew_kind_invalid", kind=renewal_kind, valid="/".join(_limits.GRANT_KINDS)),
        )

    added: int | None = None
    new_until: str | None = None
    if renewal_kind == _limits.GRANT_EXTEND:
        if _provided(until):
            return _reject(
                "until_not_applicable",
                _t("until_not_applicable", kind=renewal_kind),
            )
        limit, cap_reject = _cap_or_reject()
        if cap_reject:
            return cap_reject
        assert limit is not None
        added = _as_int(add_runs)
        if added is None or added < MAX_RUNS_LIMIT_MIN or added > limit:
            return _reject(
                "add_runs_out_of_range",
                _t("add_runs_out_of_range", value=add_runs, limit=limit),
            )
    elif renewal_kind == _limits.GRANT_UNTIL:
        if not _provided(until):
            # kind=until 必须给绝对值；缺参数按「非法」报，不落 grant
            return _reject(
                "until_invalid",
                _t("until_invalid", value="", fmt=_time_bounds.INPUT_FORMAT_HINT),
            )
        current_until = existing.get("until")
        if not current_until:
            # 没有时间上限就无从「续」—— 首次设置是收紧，走 update（#521 §5.2）
            return _reject(
                "renew_until_no_bound",
                _t("renew_until_no_bound", job_id=job_id),
                job_id=job_id,
            )
        new_until, until_reject = _until_or_reject(until)
        if until_reject:
            return until_reject
        assert new_until is not None
        if new_until <= str(current_until):
            return _reject(
                "renew_until_not_later",
                _t(
                    "renew_until_not_later",
                    job_id=job_id, current=current_until, requested=new_until,
                ),
                job_id=job_id,
                current=current_until,
                requested=new_until,
            )
    elif _provided(until):
        # kind=persistent 同样不接受 until（参数与种类必须匹配）
        return _reject(
            "until_not_applicable",
            _t("until_not_applicable", kind=renewal_kind),
        )

    if review_days is None:
        days = _limits.REVIEW_DAYS_DEFAULT
    else:
        days = _as_int(review_days)
        if days is None or days <= 0 or days > _limits.REVIEW_DAYS_MAX:
            return _reject(
                "review_days_out_of_range",
                _t("review_days_out_of_range", value=review_days, limit=_limits.REVIEW_DAYS_MAX),
            )

    rid = (request_id or "").strip() or f"rq-{uuid.uuid4().hex[:12]}"
    if len(rid) > _limits.MAX_REQUEST_ID_LEN:
        return _reject(
            "request_id_invalid", _t("request_id_invalid", limit=_limits.MAX_REQUEST_ID_LEN)
        )

    unavailable = _renew_approval_unavailable()
    if unavailable:
        return unavailable

    grant, created = _limits.claim_request(
        job_id=job_id,
        request_id=rid,
        kind=renewal_kind,
        added_runs=added,
        new_until=new_until,
        review_days=days,
        review_at=_limits.review_date(days),
        requested_by=f"agent:{caller}",
        requested_reason=(reason or "").strip(),
    )
    if not created:
        return _renew_replay(grant, job_id=job_id)

    try:
        async with approval_guard(
            action=RENEW_APPROVAL_ACTION,
            target=f"cron job {job_id}",
            risk_level=tool_policy.approval_level("cron", action="renew"),
            requester=_agent_profile or f"agent:{caller}",
            chat_id=_chat_id,
            context={
                "job_id": job_id,
                "job_name": existing.get("name") or "",
                "owner": existing.get("owner") or "",
                "kind": renewal_kind,
                "add_runs": added,
                "until": new_until,
                "review_days": days,
                "request_id": rid,
                "reason": reason,
            },
            timeout=APPROVAL_TTL_SECONDS,
            engine=_engine,
            adapter=_adapter,
        ) as req:
            if req.approved():
                # #405 · 0.8.0：续期批准人写**规范人类 uid**（cron_grants.approved_by +
                # 审计 changed_by='human:<uid>'）。解析不到 / 歧义 / 链接断 ⇒ fail closed：
                # 不落地续期（grant 落 timeout、approved_by 留空），稳定错误码。
                from ..approval.decider_identity import resolve_approval_actor

                actor = resolve_approval_actor(req)
                if not actor.ok:
                    # 不写归属：grant 落 timeout，approved_by 留空（原始渠道键留在
                    # approval_requests.decided_by 可回查，不铸进归属列）。
                    _limits.finalize_request(
                        grant["id"], approval_id=req.id, status=_limits.STATUS_TIMEOUT,
                        decided_by="", decided_by_name=req.decided_by_name,
                    )
                    return _reject(
                        actor.code,
                        _t(
                            "renew_approver_identity_unresolved",
                            outcome=actor.outcome,
                            detail=actor.detail,
                        ),
                    )
                try:
                    applied = _limits.apply_grant(
                        grant["id"],
                        approval_id=req.id,
                        approved_by=actor.uid,
                        approved_by_name=req.decided_by_name,
                    )
                except CronError as exc:
                    _limits.finalize_request(
                        grant["id"], approval_id=req.id, status=_limits.STATUS_TIMEOUT,
                        decided_by=req.decided_by, decided_by_name=req.decided_by_name,
                    )
                    return _reject("cron_error", str(exc))
                job = (applied or {}).get("job") or {}
                return _ok(
                    "renewed",
                    _t("renewed", job_id=job_id, detail=_renew_detail(applied or {})),
                    job_id=job_id,
                    approval_id=req.id,
                    request_id=rid,
                    grant=(applied or {}).get("grant"),
                    job=_summary(job) if job else None,
                    reactivated=bool((applied or {}).get("reactivated")),
                )

            if req.rejected():
                _limits.finalize_request(
                    grant["id"], approval_id=req.id, status=_limits.STATUS_DENIED,
                    decided_by=req.decided_by, decided_by_name=req.decided_by_name,
                )
                return _ok(
                    "renew_rejected",
                    _t("renew_rejected", job_id=job_id),
                    job_id=job_id,
                    approval_id=req.id,
                    request_id=rid,
                )

            _limits.finalize_request(
                grant["id"], approval_id=req.id or "", status=_limits.STATUS_TIMEOUT,
                decided_by=req.decided_by, decided_by_name=req.decided_by_name,
            )
            return _ok(
                "renew_timeout",
                _t("renew_timeout", job_id=job_id),
                job_id=job_id,
                approval_id=req.id,
                request_id=rid,
            )
    except Exception as exc:  # noqa: BLE001 - 审批链路异常：fail-closed（申请落 timeout，不续期）
        _limits.finalize_request(grant["id"], status=_limits.STATUS_TIMEOUT)
        return _dumps({"status": "error", "error": type(exc).__name__, "message": str(exc)})

    # 不可达 · Unreachable — defensive fallback（所有分支已返回）
    return _reject("renew_unexpected_state", _t("unexpected_state", job_id=job_id))


def _renew_approval_unavailable() -> str | None:
    """续期审批前置：引擎 / 适配器未注入 → 明确报错（绝不静默等待超时）。"""
    return _approval_deps_unavailable(
        "renew_engine_not_configured", "renew_adapter_not_configured"
    )


def _renew_detail(applied: dict[str, Any]) -> str:
    """续期结果的一句话摘要（供 ``renewed`` 文案的 ``{detail}`` 占位符）."""
    grant = applied.get("grant") or {}
    job = applied.get("job") or {}
    grant_kind = grant.get("kind")
    if grant_kind == _limits.GRANT_PERSISTENT:
        detail = f"kind=persistent (max_runs=None, review {grant.get('review_at')})"
    elif grant_kind == _limits.GRANT_UNTIL:
        detail = (
            f"kind=until until={job.get('until')} "
            f"(was {grant.get('previous_until') or '-'}, review {grant.get('review_at')})"
        )
    else:
        detail = f"+{grant.get('added_runs')} runs → max_runs={job.get('max_runs')}"
    if applied.get("reactivated"):
        detail += " · 已恢复调度 · reactivated"
    elif grant_kind == _limits.GRANT_UNTIL and str(job.get("status") or "") == "disabled":
        # 已落地但不放行（#521 §5.3）：说明是哪一个上限仍在约束
        stop_reason = str(job.get("stop_reason") or "")
        if stop_reason == _limits.STOP_MAX_RUNS:
            detail += (
                " · 已落地但未恢复：执行次数已耗尽（stop_reason=max_runs_exhausted）"
                " · applied but still stopped: run allowance exhausted"
            )
        elif stop_reason == _limits.STOP_EXPIRED:
            detail += (
                " · 已落地但未放行：新期限已过期（stop_reason=expired）"
                " · applied but still stopped: the new bound is already past"
            )
    return detail


def _renew_replay(grant: dict[str, Any], *, job_id: str) -> str:
    """同 request_id 的重放：按既有批准记录的状态给出同一结果（绝不再加额度）。"""
    status = str(grant.get("status") or "")
    rid = grant.get("request_id")
    if status == _limits.STATUS_ACTIVE:
        job = get_job(job_id) or {}
        return _ok(
            "renewed",
            _t("renewed", job_id=job_id, detail=f"idempotent replay · request {rid}"),
            job_id=job_id,
            request_id=rid,
            grant=grant,
            job=_summary(job) if job else None,
            approval_id=grant.get("approval_id") or "",
            idempotent=True,
        )
    if status == _limits.STATUS_PENDING:
        return _ok(
            "renew_pending",
            _t("renew_pending", job_id=job_id, request_id=rid),
            job_id=job_id,
            request_id=rid,
            grant=grant,
        )
    if status == _limits.STATUS_DENIED:
        return _ok(
            "renew_rejected",
            _t("renew_rejected", job_id=job_id),
            job_id=job_id,
            request_id=rid,
            grant=grant,
            approval_id=grant.get("approval_id") or "",
        )
    if status == _limits.STATUS_TIMEOUT:
        return _ok(
            "renew_timeout",
            _t("renew_timeout", job_id=job_id),
            job_id=job_id,
            request_id=rid,
            grant=grant,
            approval_id=grant.get("approval_id") or "",
        )
    return _ok(
        "renew_revoked",
        _t("renew_revoked", request_id=rid),
        job_id=job_id,
        request_id=rid,
        grant=grant,
    )


# ══════════════════════════════════════════════════════════════════════════
# #121 · 预检（validate）/ 静态计划（dry_run）/ 受控立即执行（run_once）
# 设计：docs/design/scheduling.md §九（预检、dry_run 与受控 run-once）
# ══════════════════════════════════════════════════════════════════════════


def _draft_candidate(
    *,
    caller: str,
    name: str,
    schedule: str,
    job_type: str,
    participation: str,
    agent_segment: str,
    handoff_format: str,
    command: str,
    prompt: str,
    skills: str,
    delivery_target: str,
    reaction: str,
    wake_budget_per_hour: Any,
    flow: str,
    story_binding: str,
    story_window: str,
    max_runs: Any,
    timeout_seconds: Any,
    until: str,
    misfire_policy: Any = None,
    max_lateness_seconds: Any = None,
    overlap_policy: Any = None,
    max_jitter_seconds: Any = None,
    resource_locks: Any = None,
) -> dict[str, Any]:
    """按 create 的字段口径拼一份**未落库**的 draft 候选（只供预检，绝不写库）。"""
    return {
        "_draft": True,
        "id": _preflight.DRAFT_ID,
        "name": (name or "").strip(),
        "schedule": (schedule or "").strip(),
        "job_type": (job_type or "").strip().lower(),
        "participation": (participation or job_type or "").strip().lower(),
        "agent_segment": (agent_segment or "").strip() or None,
        "handoff_format": (handoff_format or "").strip() or None,
        "command": (command or "").strip() or None,
        "prompt": (prompt or "").strip() or None,
        "skills": (skills or "").strip() or None,
        "delivery_target": (delivery_target or DEFAULT_DELIVERY_TARGET).strip(),
        "reaction": (reaction or "on_failure").strip(),
        "wake_budget_per_hour": wake_budget_per_hour,
        "flow": (flow or "").strip() or None,
        "story_binding": (story_binding or "").strip() or None,
        "story_window": (story_window or "").strip() or None,
        "owner": caller,
        "max_runs": max_runs,
        "timeout_seconds": DEFAULT_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds,
        "until": (until or "").strip() or None,
        # 041（#123）：策略字段（未给 ⇒ None，预检按缺省值给生效策略）
        "misfire_policy": (
            str(misfire_policy).strip() if _provided(misfire_policy) else None
        ),
        "max_lateness_seconds": max_lateness_seconds,
        "overlap_policy": str(overlap_policy).strip() if _provided(overlap_policy) else None,
        "max_jitter_seconds": max_jitter_seconds,
        "resource_locks": (
            resource_locks if _provided(resource_locks) or (isinstance(resource_locks, (list, tuple)) and resource_locks) else None
        ),
    }


def _preflight_view(result: dict[str, Any]) -> dict[str, Any]:
    """预检结果 ⇒ 工具返回字段（errors / warnings / resolved 白名单化）。"""
    resolved = result.get("resolved") or {}
    return {
        "errors": result.get("errors") or [],
        "warnings": result.get("warnings") or [],
        "resolved": {
            "owner": resolved.get("owner", ""),
            "job_type": resolved.get("job_type", ""),
            "participation": resolved.get("participation", ""),
            "skills": resolved.get("skills") or [],
            "command": resolved.get("command") or {},
            "delivery_target": resolved.get("delivery_target", ""),
            "delivery_target_resolved": resolved.get("delivery_target_resolved", ""),
            "next_runs": resolved.get("next_runs") or [],
            "cron_enabled": resolved.get("cron_enabled"),
            "home_exists": resolved.get("home_exists"),
            "credentials_loaded": resolved.get("credentials_loaded"),
            "effective_policy": resolved.get("effective_policy") or {},
        },
        "unsupported": result.get("unsupported") or [],
    }


async def _validate(
    *,
    caller: str,
    changed_by: str,
    job_id: str,
    name: str,
    schedule: str,
    job_type: str,
    participation: str,
    agent_segment: str,
    handoff_format: str,
    command: str,
    prompt: str,
    skills: str,
    delivery_target: str,
    reaction: str,
    wake_budget_per_hour: Any,
    flow: str,
    story_binding: str,
    story_window: str,
    max_runs: Any,
    timeout_seconds: Any,
    until: str,
    misfire_policy: Any = None,
    max_lateness_seconds: Any = None,
    overlap_policy: Any = None,
    max_jitter_seconds: Any = None,
    resource_locks: Any = None,
) -> str:
    """``validate``（#121）—— 只读预检：本人 job_id 或草稿字段二选一，不落库、不审批。"""
    draft_given = any(
        _provided(v)
        for v in (
            name, schedule, job_type, participation, agent_segment, handoff_format,
            command, prompt, skills, delivery_target, reaction, wake_budget_per_hour,
            flow, story_binding, story_window, max_runs, timeout_seconds, until,
            misfire_policy, max_lateness_seconds, overlap_policy, max_jitter_seconds,
            resource_locks,
        )
    )
    has_job = _provided(job_id)
    if has_job and draft_given:
        return _reject("job_id_or_draft", _t("job_id_or_draft"))
    if not has_job and not draft_given:
        return _reject("job_id_required", _t("validate_requires_job_or_draft"))

    if has_job:
        job = get_job(job_id.strip())
        if job is None:
            return _reject("not_found", _t("not_found", job_id=job_id))
        denied = _owned(job, job_id.strip(), caller)
        if denied:
            return denied
        result = _preflight.validate_job(job)
    else:
        candidate = _draft_candidate(
            caller=caller, name=name, schedule=schedule, job_type=job_type,
            participation=participation, agent_segment=agent_segment,
            handoff_format=handoff_format, command=command, prompt=prompt, skills=skills,
            delivery_target=delivery_target, reaction=reaction,
            wake_budget_per_hour=wake_budget_per_hour, flow=flow,
            story_binding=story_binding, story_window=story_window,
            max_runs=max_runs, timeout_seconds=timeout_seconds, until=until,
            misfire_policy=misfire_policy, max_lateness_seconds=max_lateness_seconds,
            overlap_policy=overlap_policy, max_jitter_seconds=max_jitter_seconds,
            resource_locks=resource_locks,
        )
        result = _preflight.validate_job(candidate, caller_owner=caller)

    view = _preflight_view(result)
    ok = bool(result.get("ok"))
    message = _t(
        "validate_ok" if ok else "validate_invalid",
        errors=len(view["errors"]),
        warnings=len(view["warnings"]),
    )
    # 设计 §4.1：validate 自身执行成功但发现错误 ⇒ 仍是 status="ok" + valid=false
    # （错误在 errors 里，不伪装成 tool rejection）
    return _ok(
        "ok",
        message,
        valid=ok,
        job_id=(job_id.strip() if has_job else _preflight.DRAFT_ID),
        **view,
    )


def _dry_run(*, job: dict[str, Any], job_id: str) -> str:
    """``dry_run``（#121）—— 只读静态计划：**绝不执行**任何段（unsupported 固定）。"""
    job = job or {}
    pre = _preflight.validate_job(job)
    view = _preflight_view(pre)
    resolved = pre.get("resolved") or {}
    participation = resolved.get("participation") or job.get("participation") or job.get("job_type") or ""
    plan = {
        "job_id": job.get("id") or job_id,
        "owner": job.get("owner") or "",
        "job_type": job.get("job_type") or "",
        "participation": participation,
        "schedule": job.get("schedule") or "",
        "next_runs": resolved.get("next_runs") or [],
        "timeout_seconds": job.get("timeout_seconds"),
        "max_runs": job.get("max_runs"),
        "reaction": job.get("reaction") or "on_failure",
        "delivery_target": job.get("delivery_target") or DEFAULT_DELIVERY_TARGET,
        "skills": [s.get("name") for s in (resolved.get("skills") or [])],
        "command": (resolved.get("command") or {}).get("text") or _redact_secrets(
            str(job.get("command") or ""), _preflight.MESSAGE_LIMIT
        ),
        # 041（#123）：生效调度策略（next_runs 已按 max_jitter_seconds 加确定性抖动）
        "effective_policy": resolved.get("effective_policy") or _policy.effective_policy(job),
    }
    return _ok(
        "ok",
        _t("dry_run_ok", job_id=job.get("id") or job_id),
        dry_run=True,
        job_id=job.get("id") or job_id,
        valid=bool(pre.get("ok")),
        plan=plan,
        unsupported=_preflight.unsupported_segments(participation),
        errors=view["errors"],
        warnings=view["warnings"],
    )


def _run_once_view(
    *, job: dict[str, Any], status: str, message: str, **extra: Any
) -> str:
    """run_once 的统一返回骨架（job_id / 触发方式 / 额度影响 / 排期不动）。"""
    return _ok(
        status,
        message,
        job_id=job.get("id") or "",
        trigger_kind=_carrier_safe_trigger(),
        quota_effect="none",
        next_run_at=job.get("next_run_at"),
        **extra,
    )


def _carrier_safe_trigger() -> str:
    """人工触发标记（``manual``）—— 取自 scheduler 同一常量，缺失时退回字面量。"""
    try:
        from ..cron.storage import TRIGGER_MANUAL

        return str(TRIGGER_MANUAL)
    except Exception:  # noqa: BLE001 - 取不到就退回字面量（与 storage 同值）
        return "manual"


def _dedup_reply(
    *, job: dict[str, Any], run_id: str, run_status: str, request_id: str, approval_id: str = ""
) -> str:
    """幂等命中既有 run ⇒ 按原 run 的状态回报（不再审批、不再执行）。"""
    status = str(run_status or "")
    if status in ("queued", "running", "waiting"):
        return _run_once_view(
            job=job, status="in_progress",
            message=_t("run_once_in_progress", job_id=job.get("id")),
            run_id=run_id, run_status=status, request_id=request_id,
            approval_id=approval_id, deduplicated=True,
        )
    ok = status == "succeeded"
    return _run_once_view(
        job=job, status="ok" if ok else "error",
        message=_t("run_once_deduplicated", job_id=job.get("id"), run_id=run_id),
        run_id=run_id, run_status=status, request_id=request_id,
        approval_id=approval_id, deduplicated=True,
    )


async def _run_once(
    *, job: dict[str, Any], job_id: str, caller: str, request_id: str, reason: str
) -> str:
    """``run_once``（#121）—— 受控立即执行：递归门禁 → request_id → 幂等 → preflight → P0 审批 → 执行。"""
    job = job or {}
    launched_by = _cron_invoked_by()
    if launched_by:
        return _reject(
            "recursion_denied",
            _t("run_once_recursion_denied", job_id=job_id, invoked_by=launched_by),
            invoked_by=launched_by,
        )

    rid = (request_id or "").strip()
    if rid and not REQUEST_ID_RE.match(rid):
        return _reject(
            "invalid_request_id",
            _t("run_once_invalid_request_id", request_id=rid),
        )
    if not rid:
        rid = uuid.uuid4().hex

    # 幂等键进 flow.db：与网关侧经 MCP 的调用共用同一个命名空间 —— 只是前缀不同
    flow_key = f"tool:{rid}"
    existing_run = _find_run_by_request_id(job_id=job_id, request_id=flow_key)
    if existing_run is not None:
        return _dedup_reply(
            job=job,
            run_id=str(existing_run.get("run_id") or ""),
            run_status=str(existing_run.get("status") or ""),
            request_id=rid,
        )

    # 只读预检：不过 ⇒ 不弹卡、不执行（错误码原样回给调用方）
    pre = _preflight.validate_job(job)
    if not pre.get("ok"):
        view = _preflight_view(pre)
        return _reject(
            "preflight_failed",
            _t("run_once_preflight_failed", job_id=job_id, errors=len(view["errors"])),
            job_id=job_id,
            request_id=rid,
            errors=view["errors"],
            warnings=view["warnings"],
        )

    if _engine is None or _adapter is None or not _chat_id:
        return _reject(
            "approval_context_unavailable",
            _t("run_once_approval_unavailable", job_id=job_id),
            job_id=job_id,
            request_id=rid,
        )

    target = f"cron job {job_id}"
    if _engine.has_pending(RUN_ONCE_APPROVAL_ACTION, target):
        return _reject(
            "duplicate_pending",
            _t("run_once_duplicate_pending", job_id=job_id),
            job_id=job_id,
            request_id=rid,
        )

    approval_id = ""
    async with approval_guard(
        action=RUN_ONCE_APPROVAL_ACTION,
        target=target,
        risk_level=tool_policy.approval_level("cron", action="run_once"),
        requester=_agent_profile or f"agent:{caller}",
        chat_id=_chat_id,
        # 审批卡只列风险摘要；**不回显 command / prompt / 凭据**
        context={
            "job_id": job_id,
            "job_name": job.get("name") or "",
            "owner": job.get("owner") or "",
            "schedule": job.get("schedule") or "",
            "job_type": job.get("job_type") or "",
            "participation": job.get("participation") or "",
            "max_runs": job.get("max_runs"),
            "run_count": job.get("run_count"),
            "request_id": rid,
            "trigger_kind": "manual",
            "reason": reason,
        },
        timeout=APPROVAL_TTL_SECONDS,
        engine=_engine,
        adapter=_adapter,
    ) as req:
        if req.rejected():
            return _ok(
                "run_once_rejected",
                _t("run_once_rejected", job_id=job_id),
                job_id=job_id,
                request_id=rid,
                approval_id=req.id,
                executed=False,
                quota_effect="none",
                trigger_kind=_carrier_safe_trigger(),
                next_run_at=job.get("next_run_at"),
            )
        if not req.approved():
            return _ok(
                "run_once_timeout",
                _t("run_once_timeout", job_id=job_id),
                job_id=job_id,
                request_id=rid,
                approval_id=req.id,
                executed=False,
                quota_effect="none",
                trigger_kind=_carrier_safe_trigger(),
                next_run_at=job.get("next_run_at"),
            )
        approval_id = req.id

    # 批准后再跑一次只读预检：批准窗口期间任务被改坏 ⇒ 不执行（fail-closed）
    fresh_job = get_job(job_id) or job
    recheck = _preflight.validate_job(fresh_job)
    if not recheck.get("ok"):
        view = _preflight_view(recheck)
        return _reject(
            "preflight_failed",
            _t("run_once_preflight_failed", job_id=job_id, errors=len(view["errors"])),
            job_id=job_id,
            request_id=rid,
            approval_id=approval_id,
            errors=view["errors"],
            warnings=view["warnings"],
        )

    try:
        result = await CronScheduler().run_job_once(job_id, request_id=flow_key)
    except CronJobRunningError:
        return _reject(
            "job_running",
            _t("run_once_job_running", job_id=job_id),
            job_id=job_id,
            request_id=rid,
            approval_id=approval_id,
            next_run_at=(get_job(job_id) or fresh_job).get("next_run_at"),
        )
    except CronResourceLockedError as exc:
        # 041（#123）：命名资源锁被占用 —— 只回锁名 / 持有 job，不回调用栈
        locks = [str(c.get("name")) for c in (exc.conflicts or [])]
        return _reject(
            "lock_conflict",
            _t("run_once_lock_conflict", job_id=job_id, locks=", ".join(locks) or "-"),
            job_id=job_id,
            request_id=rid,
            approval_id=approval_id,
            conflicts=[
                {
                    "name": c.get("name"),
                    "job_id": c.get("job_id"),
                    "holder_run_id": c.get("holder_run_id"),
                    "expires_at": c.get("expires_at"),
                }
                for c in (exc.conflicts or [])
            ],
        )
    except CronError as exc:
        return _reject(
            "cron_error", str(exc), job_id=job_id, request_id=rid, approval_id=approval_id
        )
    except Exception as exc:  # noqa: BLE001 - 框架侧异常 ⇒ 明确报错，不假装成功
        return _dumps(
            {"status": "error", "error": type(exc).__name__, "message": str(exc)[:300]}
        )

    after = get_job(job_id) or fresh_job
    run_id = str(result.get("run_id") or "")
    if result.get("deduplicated"):
        return _dedup_reply(
            job=after,
            run_id=run_id,
            run_status=str(result.get("run_status") or ""),
            request_id=rid,
            approval_id=approval_id,
        )

    out_status = "ok" if str(result.get("status") or "") == "ok" else "error"
    summary = _redact_secrets(result_preview(result), _preflight.MESSAGE_LIMIT)
    return _ok(
        out_status,
        _t(
            "run_once_done" if out_status == "ok" else "run_once_failed",
            job_id=job_id,
            run_id=run_id or "-",
        ),
        job_id=job_id,
        run_id=run_id,
        request_id=rid,
        approval_id=approval_id,
        trigger_kind=_carrier_safe_trigger(),
        quota_effect="none",
        next_run_at=after.get("next_run_at"),
        deduplicated=False,
        result=summary,
    )


CRON_TOOL_DEF: dict[str, Any] = {
    "name": "cron",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 七个动作风险不同档；🔴 ``remove`` 无条件要人类审批（P0）；
    #    ``create`` 只在**跨归属**（owner != caller）时要审批（P0，条件式 ⇒ 动作级
    #    声明仍是免审批，判定在 handler 内，见边界 8 / #173）——
    #    这正是「工具 × 动作」的第二个样板：整条工具进 APPROVAL_TOOLS 会让
    #    「建一条定时」也被拖进审批（2026-09-27 已把 cron 移出播报的审批类）。
    # 汇总回合：七个一律不给（定时 = 派活，不是本轮的收敛动作）。
    "policy": declare(
        tool="cron",
        action_param="action",
        hint="create-scheduled-work",
        actions={
            "list": {"risk": RISK_READ_ONLY, "summary_turn": False, "class": CLASS_EXECUTE},
            "show": {"risk": RISK_READ_ONLY, "summary_turn": False, "class": CLASS_EXECUTE},
            "create": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "update": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "enable": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "disable": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "remove": {
                "risk": RISK_RISKY_WRITE, "approval": "P0", "summary_turn": False,
                "class": CLASS_EXECUTE,
            },
            "renew": {
                "risk": RISK_RISKY_WRITE, "approval": "P0", "summary_turn": False,
                "class": CLASS_EXECUTE,
            },
            # #121：validate / dry_run 只读（不写库、不审批、不执行）—— 与 list / show 同档
            "validate": {"risk": RISK_READ_ONLY, "summary_turn": False, "class": CLASS_EXECUTE},
            "dry_run": {"risk": RISK_READ_ONLY, "summary_turn": False, "class": CLASS_EXECUTE},
            # #121：run_once 触发真实执行 —— 无条件 P0（与 remove / renew 同一条审批链路）
            "run_once": {
                "risk": RISK_RISKY_WRITE, "approval": "P0", "summary_turn": False,
                "class": CLASS_EXECUTE,
            },
        },
    ),
    "description": (
        "登记 / 管理本智能体自己的周期任务 · Register and manage this agent's own "
        "periodic jobs.\n"
        "action: list | show | create | update | enable | disable | remove | renew | "
        "validate | dry_run | run_once.\n"
        "  - validate（#121，只读）：给 job_id 预检已登记任务，或给 create 同名字段当草稿预检 —— "
        "返回 ok / errors（稳定错误码）/ warnings；不落库、不审批；\n"
        "  - dry_run（#121，只读）：给本人 job_id —— 返回静态计划（schedule 的 next_runs、"
        "command 静态解析、skills 解析、delivery_target）+ 固定 unsupported（任何段都是 "
        "static_only，不执行、不调模型）；\n"
        "  - run_once（#121）：立即执行本人任务一次。递归门禁（定时唤起的运行被拒）→ "
        "request_id 幂等（同 id 重放只执行一次；格式 [A-Za-z0-9][A-Za-z0-9._-]{7,63}）→ "
        "只读 preflight（不通过 ⇒ 不弹卡不执行）→ 人类审批（P0，approve 才跑；reject / 超时 "
        "fail-closed）→ 执行（不改 next_run_at、不扣 run_count/max_runs 额度；任务正忙 ⇒ "
        "rejected job_running；不重复投递 / 不触发唤醒）。审批卡只列风险摘要（job / owner / "
        "schedule / request_id），不回显命令与凭据。\n"
        "创建周期任务等于获得持续执行权（一次动作会重复发生），因此边界在工具层强制：\n"
        "  - 归属 = 调用者自己（不得代他人登记）；created_by = agent:<profile>\n"
        "  - job_type 仅 script / hybrid / agent（禁 backup / cleanup / curator 维护类）\n"
        "  - delivery_target 默认 home；可用范围由归属 profile.yaml 的 "
        "deployment.delivery_allowlist 决定，越权明确拒绝\n"
        "  - create 必须显式给出 max_runs（不超过生效上限 tools.cron.max_runs_limit，"
        "默认 60）；timeout_seconds <= 1800（默认 600）\n"
        "  - 可选时间上限 until（'2027-03-31' ⇒ 当天 23:59:59，含端点，本地朴素时间，"
        "不接受时区偏移 / 相对词）：到期任务停用。create 可不给；update 只能收紧"
        "（推后 / 清除被拒）；推后时间上限走 action=renew kind=until（需人类批准）\n"
        "  - 由定时任务唤起的智能体不得再创建任务（防递归）\n"
        "  - 调度表达式非法 → 明确报错且不落库\n"
        "  - remove 需用户审批：发飞书授权卡并等待，approve 才移除，"
        "reject / 超时 fail-closed 不删\n"
        "  - 执行额度默认有上限；update 只能**下调** max_runs（提高被拒）。"
        "续期 / 改持久排班用 action=renew：发审批卡、人类批准才生效（P0，拒绝/超时 fail-closed）；"
        "由定时任务唤起的运行不得续期（自续期被拒）。同 request_id 重放只落地一次。\n"
        "  - show / list 返回 runs_remaining / estimated_exhaustion_at / until / "
        "estimated_stop_at / stop_basis；stop_reason 说明为什么停"
        "（max_runs_exhausted / grant_revoked / expired）\n"
        "  - 调度策略（#123，create / update 可选；缺省 = 现状）：misfire_policy"
        "（catch_up_once 默认 / skip，停机或迟到后是补跑一次还是放弃）、max_lateness_seconds"
        "（0 = 不限迟到，超出则按 misfire_window_exceeded 跳过）、overlap_policy"
        "（queue 默认 / skip，上一轮仍占位时排队还是放弃槽位）、max_jitter_seconds"
        "（0..300，确定性抖动）、resource_locks（逗号分隔或 JSON 数组，最多 8 个，跨任务互斥；"
        "update 传 \"[]\" 清空）；show / list 返回 effective_policy / "
        "next_run_jitter_seconds；show 另带 active_locks；run_once 撞锁 ⇒ rejected lock_conflict\n"
        "  - 跨归属登记（create 可选 owner）：不传 / 等于调用者 = 原路径（无审批）；"
        "owner != 调用者 → 必须先经人类审批（不能自批），批准后才落库并记审计，"
        "reject / 超时 fail-closed 不落库\n"
        "命令行绕过后门已被 SelfGuard 拦截 —— 请用本工具，不要用 terminal 直调 "
        "`shepherd cron create/update/remove/renew/run-once/delivery-retry/delivery-reconcile`。\n"
        "No steps / audit actions (CLI-only by design)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(ACTIONS),
                "description": (
                    "操作 · Action (list/show/create/update/enable/disable/remove/renew/"
                    "validate/dry_run/run_once)"
                ),
            },
            "job_id": {
                "type": "string",
                "description": (
                    "任务 id · Job id (required for show/update/enable/disable/remove/renew/"
                    "dry_run/run_once; validate accepts it as an alternative to a draft)"
                ),
            },
            "name": {"type": "string", "description": "任务名称 · Job name (create)"},
            "schedule": {
                "type": "string",
                "description": "cron 表达式 · Cron expression (5 or 6 fields)",
            },
            "job_type": {
                "type": "string",
                "enum": list(AGENT_JOB_TYPES),
                "description": "执行体 · Job type (script/hybrid/agent)",
            },
            "participation": {
                "type": "string",
                "enum": list(AGENT_JOB_TYPES),
                "description": "参与程度 · Participation (defaults from job_type)",
            },
            "agent_segment": {
                "type": "string",
                "description": "智能体接管环节 · Agent segment (required for hybrid/agent)",
            },
            "handoff_format": {
                "type": "string",
                "enum": ["json", "text"],
                "description": "交接物格式 · Handoff format (required for hybrid)",
            },
            "command": {"type": "string", "description": "脚本段命令 · Script command"},
            "prompt": {"type": "string", "description": "智能体段提示词 · Agent prompt"},
            "skills": {"type": "string", "description": "技能 · Comma-separated skills"},
            "delivery_target": {
                "type": "string",
                "description": (
                    "投递目标 · Delivery target (default home; must be allowed by "
                    "the owner's deployment.delivery_allowlist)"
                ),
            },
            "reaction": {
                "type": "string",
                "enum": ["always", "on_failure", "never"],
                "description": "结果反应策略 · Reaction policy (default on_failure)",
            },
            "wake_budget_per_hour": {
                "type": "integer",
                "description": "每小时唤醒预算 · Wake budget per hour",
            },
            "flow": {"type": "string", "description": "Flow 模板 · Flow template name"},
            "story_binding": {"type": "string", "description": "Story 绑定模式 · Story binding mode"},
            "story_window": {"type": "string", "description": "Story 窗口粒度 · Story window"},
            "max_runs": {
                "type": "integer",
                "description": (
                    "最大执行次数 · Max runs (required for create; must not exceed the "
                    "effective cap tools.cron.max_runs_limit, default 60)"
                ),
            },
            "timeout_seconds": {
                "type": "integer",
                "description": "单次超时秒数 · Per-run timeout seconds (default 600, <= 1800)",
            },
            "until": {
                "type": "string",
                "description": (
                    "时间上限 · Time bound (create optional / update tighten-only / "
                    "renew + kind=until required, must be strictly later than the current "
                    "until): 'YYYY-MM-DD' ⇒ end of that day (23:59:59), "
                    "'YYYY-MM-DD HH:MM[:SS]' (T separator ok). Local naive time; no "
                    "timezone offset / relative words. Inclusive: now <= until still runs"
                ),
            },
            "clear_until": {
                "type": "boolean",
                "description": (
                    "清除时间上限 · Clear the time bound (human CLI only; always rejected "
                    "for agents)"
                ),
            },
            "reason": {"type": "string", "description": "变更理由 · Reason (audited)"},
            "kind": {
                "type": "string",
                "enum": list(_limits.GRANT_KINDS),
                "description": (
                    "续期种类 · Renewal kind (renew only): extend = 追加执行次数；"
                    "persistent = 持久排班（无上限，带 review 日期）；"
                    "until = 推后时间上限（绝对值，需 until，且必须晚于当前 until）"
                ),
            },
            "add_runs": {
                "type": "integer",
                "description": "追加执行次数 · Runs to add (renew + kind=extend, 1..60)",
            },
            "review_days": {
                "type": "integer",
                "description": "复核日期（N 天后）· Review date in N days (renew, default 30, <= 365)",
            },
            "request_id": {
                "type": "string",
                "description": (
                    "幂等键 · Idempotency key (renew / run_once): same request_id replays "
                    "the same result and applies at most one extension / one execution. "
                    "For run_once the format is [A-Za-z0-9][A-Za-z0-9._-]{7,63} (omit ⇒ "
                    "generated server-side)"
                ),
            },
            "owner": {
                "type": "string",
                "description": (
                    "目标归属 profile · Target owner profile (create only; omit or pass the "
                    "caller = normal path with no approval; a different owner requires a "
                    "human approval first and is recorded in the cron audit)"
                ),
            },
            "misfire_policy": {
                "type": "string",
                "enum": list(_policy.MISFIRE_POLICIES),
                "description": (
                    "误点策略 · Misfire policy (create / update; default catch_up_once): "
                    "catch_up_once = 停机 / 迟到后只补跑一次（现状）；skip = 放弃并推进"
                ),
            },
            "max_lateness_seconds": {
                "type": "integer",
                "description": (
                    "最大迟到窗口（秒）· Max lateness window in seconds (0 = unlimited, "
                    "0..2592000). Lateness beyond the window ⇒ skip (misfire_window_exceeded)"
                ),
            },
            "overlap_policy": {
                "type": "string",
                "enum": list(_policy.OVERLAP_POLICIES),
                "description": (
                    "重叠策略 · Overlap policy (create / update; default queue): "
                    "queue = 占位被占 ⇒ 下个 tick 再试（现状）；skip = 放弃当前槽位并推进"
                ),
            },
            "max_jitter_seconds": {
                "type": "integer",
                "description": (
                    "抖动上限（秒）· Max jitter in seconds (0..300, default 0 = no jitter). "
                    "Deterministic offset sha256(job_id:base_slot) applied to next_run_at"
                ),
            },
            "resource_locks": {
                "type": "string",
                "description": (
                    "命名资源锁 · Named resource locks: comma-separated (or JSON array) names "
                    "matched ^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$, at most 8; cross-job "
                    "mutual exclusion. Pass \"[]\" on update to clear"
                ),
            },
        },
        "required": ["action"],
    },
    "handler": handler,
}
