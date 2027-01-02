"""结果交付与智能体反应 — docs/design/scheduling.md §十 / §十一。

任务跑完之后的三件事在这里分开处理（混在一起会导致「结果全涌向人」或「失败静默消失」）：

1. **投递目标**（§十 10.1）：``home``（归属智能体主频道，默认）/ ``origin``（创建任务时
   所在会话）/ **显式指定**。显式目标受权限约束 —— 只允许归属智能体主频道或
   ``profile.yaml`` 中 ``deployment.delivery_allowlist`` 列出的目标。
2. **结果形态**（§十 10.2）：按平台适配 —— 支持富形态的平台发富形态（飞书卡片），
   能力不足时**降级为 Markdown 文本而非失败**，且**降级必须留痕**（原因写入运行日志
   与唤醒记录）。与 ack-and-status.md 的「能力协商 + 降级链」是同一模式。
3. **是否唤醒智能体**（§十 10.3）：默认 ``on_failure`` —— 正常完成不唤醒（避免淹没在
   成功噪声里），非正常结束把结果**作为一条消息投递给归属智能体**（包含进收件箱，
   由归属进程按常规流程处理）。开关：``always`` / ``on_failure`` / ``never``。

兜底与升级（§十一）：连续失败达阈值或唤醒频率超上限 → 停止自主重试、关闭自主通道、
产出「需要人工介入」消息（含失败历史）。

关键区分（§十 10.3 与 §四 4.4）：这里投递的是**结果**（一条消息），不是把**执行**放进
既有会话。执行仍然隔离 —— 隔离保证环境可复现，投递保证判断被唤起。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

from . import storage as _storage

# 通道适配 + 降级留痕 + 富/降级两形态：**已提取为共享能力**（统一交付抽象），
# 这里重新导出以保持既有调用点与测试的导入路径不变（行为逐字不变）。
from ..gateway.delivery_channels import (  # noqa: F401 - 向后兼容再导出
    DEGRADE_PERMISSION,
    DEGRADE_PLATFORM,
    DEGRADE_SEND_FAILED,
    ChannelDelivery,
    DeliveryResult,
    DeliveryTransport,
    FeishuTransport,
    build_card,
    default_transport_factory,
    is_permission_error,
    parse_target,
)

# 牧笛通道已随插件化搬进 ``plugins/platforms/flute/transport.py``（本卡 S4）；
# 这里仍然再导出，保持既有调用点的导入路径不变（行为逐字不变）。
from ..plugins.platforms.flute.transport import FluteTransport  # noqa: F401 - 向后兼容再导出

# 原类名保留：cron 侧既有调用点（scheduler / 测试）按 CronDelivery 构造。
CronDelivery = ChannelDelivery

logger = logging.getLogger("shepherd.cron.delivery")

# 反应策略三态（§十 10.3）
REACTIONS = ("always", "on_failure", "never")

# 投递目标三形态（§十 10.1）
DELIVERY_TARGETS = ("home", "origin")


def is_abnormal(status: str) -> bool:
    """非正常结束判定（§十 10.3）：失败 / 超时 / 被跳过 / 部分完成 —— 只要不是 ok。"""
    return str(status or "") != "ok"


def owner_home_target(owner: str) -> str:
    """归属智能体的主频道（home channel）→ 目标串；未配置返回空串。"""
    from .executor import load_owner_environment

    try:
        env = load_owner_environment(owner)
    except Exception:  # noqa: BLE001 - 归属缺失在别处明确报错，这里只求目标
        return ""
    chat_id = (
        (env.config.get("deployment") or {}).get("home_channel", {}) or {}
    ).get("feishu_chat_id", "")
    return f"feishu:{chat_id}" if chat_id else ""


def validate_delivery_target(owner: str, target: str) -> str:
    """登记时校验投递目标权限（§十 10.1：不得投递到归属无权访问的会话）。

    - ``home`` / ``origin`` —— 由归属自身解析，始终允许
    - 显式目标 —— 必须等于归属主频道，或出现在归属配置的
      ``deployment.delivery_allowlist`` 中

    Raises:
        CronError: 目标不被允许（不静默改为 home，避免悄悄换地方）。
    """
    raw = (target or "").strip()
    if not raw:
        return "home"
    if raw in DELIVERY_TARGETS:
        return raw

    platform, ident = parse_target(raw)
    if platform not in ("feishu", "flute") or not ident:
        raise _storage.CronError(
            f"非法投递目标 · invalid delivery target: {raw!r} "
            f"(expect home | origin | feishu:<chat_id> | flute:<agent>)"
        )

    if owner_home_target(owner) == raw:
        return raw

    from .executor import load_owner_environment

    try:
        env = load_owner_environment(owner)
    except Exception:  # noqa: BLE001 - 归属不存在由归属校验单独报错
        allowlist: list[str] = []
    else:
        allowlist = list((env.config.get("deployment") or {}).get("delivery_allowlist") or [])

    if raw in allowlist or f"{platform}:{ident}" in allowlist:
        return raw

    raise _storage.CronError(
        f"投递目标未授权 · delivery target not allowed for owner {owner!r}: {raw!r} "
        f"(需在归属 profile.yaml 的 deployment.delivery_allowlist 中声明)"
    )


def resolve_delivery_target(job: dict[str, Any]) -> tuple[str, str]:
    """执行时解析出具体目标 → ``(target, error)``（解析失败不抛，交由调用方降级）。"""
    declared = str(job.get("delivery_target") or "home").strip()
    if declared in DELIVERY_TARGETS:
        if declared == "home":
            target = owner_home_target(str(job.get("owner") or ""))
            if not target:
                return "", f"归属 {job.get('owner')!r} 未配置 home_channel · no home_channel"
            return target, ""
        origin = str(job.get("origin") or "").strip()
        if not origin:
            return "", "该任务无 origin 来源可投递 · job has no origin"
        return origin, ""
    return declared, ""


# ── 唤醒收件箱（§十 10.3）────────────────────────────────────

def record_wake(
    job: dict[str, Any],
    *,
    status: str,
    reason: str,
    title: str,
    body: str,
    payload: dict[str, Any] | None = None,
    delivery: DeliveryResult | None = None,
    escalation: bool = False,
    run_id: str = "",
) -> int:
    """把结果写入归属智能体的唤醒收件箱（结果作为一条消息投递）。

    ``run_id``（040 · #122）：回链本轮 run（可空；旧行保持 NULL，不伪造对应关系）。
    """
    _storage.ensure_schema()
    with _storage._tx() as conn:
        cur = conn.execute(
            """INSERT INTO cron_wake_inbox
               (job_id, owner, status, reason, title, body, payload, form,
                degrade_reason, delivery_target, delivery_error, escalation, run_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(job.get("id") or ""),
                str(job.get("owner") or ""),
                status,
                reason,
                title,
                body,
                json.dumps(payload or {}, ensure_ascii=False),
                (delivery.form if delivery else None),
                (delivery.degrade_reason if delivery else None),
                (delivery.target if delivery else None),
                (delivery.error if delivery else None),
                1 if escalation else 0,
                (str(run_id) if run_id else None),
            ),
        )
        return int(cur.lastrowid or 0)


def list_wakes(*, owner: str | None = None, limit: int = 50,
               include_consumed: bool = True) -> list[dict[str, Any]]:
    _storage.ensure_schema()
    clauses, params = [], []
    if owner:
        clauses.append("owner = ?")
        params.append(owner)
    if not include_consumed:
        clauses.append("consumed_at IS NULL")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with _storage._tx() as conn:
        rows = conn.execute(
            f"SELECT * FROM cron_wake_inbox {where} ORDER BY id DESC LIMIT ?",
            (*params, int(limit)),
        ).fetchall()
    return [dict(r) for r in rows]


def wake_count_last_hour(job_id: str, *, now: str | None = None) -> int:
    """该任务最近一小时内已唤醒次数（唤醒频率上限用 —— §十一 11.1）。"""
    _storage.ensure_schema()
    from datetime import datetime, timedelta

    base = now or _storage._fmt(_storage._now())
    since = _storage._fmt(
        datetime.strptime(base, _storage._TS_FMT) - timedelta(hours=1)
    )
    with _storage._tx() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS n FROM cron_wake_inbox
               WHERE job_id = ? AND created_at > ?""",
            (job_id, since),
        ).fetchone()
    return int(row["n"] if row else 0)


def claim_wake(wake_id: int, *, by: str) -> bool:
    """原子认领一条唤醒（消费方处理前先认领，避免重复处理）。"""
    _storage.ensure_schema()
    with _storage._tx() as conn:
        cur = conn.execute(
            """UPDATE cron_wake_inbox SET consumed_at = ?, consumed_by = ?
               WHERE id = ? AND consumed_at IS NULL""",
            (_storage._fmt(_storage._now()), by, int(wake_id)),
        )
        return cur.rowcount == 1


class CronWakePoller:
    """归属智能体侧的唤醒消费循环：把结果按常规流程处理（§十 10.3）。

    与 ``gateway/knock_poller.py`` 同一模式：跨进程以数据库为信号面。
    ``handler`` 由宿主注入（网关注入「把结果作为一条入站消息交给 agent 管线」）。
    """

    def __init__(
        self,
        owner: str,
        handler: Callable[[dict[str, Any]], Any],
        *,
        interval: float = 30.0,
        limit: int = 10,
    ):
        self.owner = owner
        self.handler = handler
        self.interval = float(interval)
        self.limit = int(limit)

    async def poll_once(self) -> int:
        """认领并处理一批唤醒；返回处理条数（handler 可同步或异步）。"""
        import inspect

        consumed = 0
        for row in list_wakes(owner=self.owner, limit=self.limit, include_consumed=False):
            if not claim_wake(int(row["id"]), by=f"agent:{self.owner}"):
                continue
            consumed += 1
            try:
                payload = json.loads(row.get("payload") or "{}")
            except Exception:  # noqa: BLE001
                payload = {}
            record = dict(row)
            record["payload"] = payload
            record["message"] = row.get("body") or ""
            try:
                out = self.handler(record)
                if inspect.isawaitable(out):
                    await out
            except Exception:  # noqa: BLE001 - 单条失败不阻断后续
                logger.exception("唤醒处理失败 · wake handler failed: %s", row.get("id"))
        return consumed

    async def run(self, stop: asyncio.Event | None = None) -> None:
        logger.info("CronWakePoller started: owner=%s interval=%ss", self.owner, self.interval)
        while not (stop is not None and stop.is_set()):
            try:
                await self.poll_once()
            except Exception:  # noqa: BLE001
                logger.exception("CronWakePoller 轮询异常 · poll error")
            try:
                if stop is not None:
                    await asyncio.wait_for(stop.wait(), timeout=self.interval)
                else:
                    await asyncio.sleep(self.interval)
            except asyncio.TimeoutError:
                pass


# ── 兜底与升级（§十一）──────────────────────────────────────

def failure_history(job_id: str, limit: int = 5) -> list[dict[str, Any]]:
    """失败历史：哪几次、什么原因（升级消息必须附 —— §十一 11.2）。"""
    _storage.ensure_schema()
    with _storage._tx() as conn:
        rows = conn.execute(
            """SELECT status, started_at, completed_at, duration_ms, error
               FROM cron_run_log WHERE job_id = ? AND status != 'ok'
               ORDER BY id DESC LIMIT ?""",
            (job_id, int(limit)),
        ).fetchall()
    return [dict(r) for r in rows]


def build_escalation_message(job: dict[str, Any], *, reason: str,
                             history: list[dict[str, Any]]) -> str:
    """「需要人工介入」消息（§十一 11.2）—— 含失败历史与已关闭的自主通道。"""
    lines = [
        "🚨 需要人工介入 · Manual intervention required",
        "",
        f"任务 · Job: `{job.get('id')}` {job.get('name')}",
        f"归属智能体 · Owner: `{job.get('owner')}`",
        f"触发原因 · Trigger: {reason}",
        f"当前控制态 · Control state: `{job.get('status')}`（自主重试通道已关闭）",
        "",
        f"失败历史 · Failure history（最近 {len(history)} 次）:",
    ]
    if not history:
        lines.append("- （无运行记录 · no run records）")
    for item in history:
        lines.append(
            f"- {item.get('started_at')} → `{item.get('status')}` "
            f"({item.get('duration_ms')}ms): {str(item.get('error') or '')[:160]}"
        )
    lines += [
        "",
        "已停止自主重试：达上限意味着已知的自主手段都用过了，继续尝试只会消耗资源并掩盖"
        "「这件事需要人看」这个事实。",
        "处理后恢复：`shepherd cron enable <job_id>` 会清除升级标记并重算下次触发。",
    ]
    return "\n".join(lines)


# ── 终态交付统一入口接线（§十 10.2 / 统一抽象 B）──────────────────


async def _hub_deliver(
    job: dict[str, Any],
    *,
    title: str,
    markdown: str,
    fields: dict[str, Any],
    status: str,
    final_status: str,
    summary: str = "",
    detail: str = "",
    subject_marker: str = "",
    extra_targets: list[str] | None = None,
    channel: CronDelivery | None = None,
    targets: list[str] | None = None,
    dedup_suffix: str = "",
    idempotency_key: str = "",
) -> tuple[DeliveryResult, str, str]:
    """终态交付**统一走** ``flow.delivery.deliver()``（唯一入口）+ 映射回 cron 口径。

    为什么还要映射：``cron_run_log`` / ``cron_wake_inbox`` 的既有字段（form /
    degrade_reason / delivery_target）是运行日志与唤醒记录的一部分，行为不得改变
    （提取共享能力时「cron 行为不变」是硬约束）。

    幂等口径：cron 每次执行都是一次**独立的结果**，所以 ``subject_id`` 带上运行标记
    （``job_id#<run>``）—— 同一次运行重复投递只交付一次，不同运行各自交付。
    ``dedup_suffix``（#122）用于按 attempt 的交付：同一次运行的重试各留一条 delivery_log，
    否则首投那条会把重试永久判成 duplicate 跳过。

    Returns:
        (DeliveryResult, target, target_error)
    """
    from ..flow import delivery as hub

    job_id = str(job.get("id") or "")
    if targets is None:
        target, target_error = resolve_delivery_target(job)
        targets = ([target] if target else []) + list(extra_targets or [])
    else:
        # 调用方已选定目标（显式 --target）：以它为准 —— 默认解析为空（无 home_channel /
        # 无 origin）时也不得把已过 allowlist 的显式目标覆盖回空，否则发出去的会被记成拒绝
        target, target_error = (targets[0] if targets else ""), ""

    d = hub.Delivery(
        subject_type=hub.SUBJECT_TASK,
        subject_id=f"{job_id}#{subject_marker}" if subject_marker else job_id,
        subject_title=str(job.get("name") or ""),
        final_status=final_status,
        summary=summary,
        detail=detail,
        pointer=f"cron job {job_id}（shepherd cron show {job_id}）",
        targets=targets,
        fields=fields,
        title=title,
        owner=str(job.get("owner") or ""),
        dedup_suffix=dedup_suffix,
        idempotency_key=idempotency_key,
    )
    try:
        outcome = await hub.deliver(d, channel=channel)
    except Exception as exc:  # noqa: BLE001 - 交付通道异常不得影响任务自身状态
        logger.warning("统一交付失败 · unified deliver failed: %s", exc)
        dl = DeliveryResult(target=target, form="none", error=str(exc)[:300])
        # 异常发生在发送链路中 ⇒ 结果不可判定（宁可 unknown，不冒充 failed）
        dl.error_kind = "unknown"
        return dl, target, target_error

    dl = DeliveryResult(target=target)
    if not target:
        dl.form = "none"
        dl.error = target_error
        dl.error_kind = "rejected"
        return dl, target, target_error
    dl.ok = outcome.delivered
    dl.form = next((r.get("form") for r in outcome.results if r.get("form")), "markdown")
    dl.degrade_reason = next(
        (r.get("degrade_reason") for r in outcome.results if r.get("degrade_reason")), ""
    )
    dl.error = outcome.error
    # 把通道分类字段映射回来（#122）：取本目标那条结果
    entry = next(
        (r for r in outcome.results if str(r.get("target") or "") == target), None,
    ) or next((r for r in outcome.results if "target" in r), None) or {}
    dl.provider_message_id = str(entry.get("provider_message_id") or "")
    dl.confirmed = bool(entry.get("confirmed"))
    dl.error_kind = str(entry.get("error_kind") or ("" if dl.ok else "rejected"))
    return dl, target, target_error


async def _deliver_via_attempt(
    job: dict[str, Any],
    result: dict[str, Any],
    *,
    run_id: str,
    artifact: dict[str, Any] | None,
    title: str,
    body: str,
    fields: dict[str, Any],
    status: str,
    final_status: str,
    summary: str,
    detail: str,
    run_marker: str,
    delivery: CronDelivery | None,
    target: str,
    target_error: str,
    explicit_targets: list[str] | None = None,
) -> tuple[DeliveryResult, str, str]:
    """按「产物闸门 → attempt 建行 → 发送 → 落终态」执行一次投递（#122）。

    - 产物未验证 / 无需交付 ⇒ **不建 attempt**，run 级 ``delivery_status='failed'``
    - 无目标 ⇒ 不建 attempt，run 级 ``delivery_target_unavailable``
    - 同一 ``dedupe_key`` 已有活跃/已接受 attempt ⇒ 拒绝（不重发）
    """
    from . import run_outcomes as ro

    def _reject(code: str, message: str, *, form: str = "none") -> tuple[DeliveryResult, str, str]:
        dl = DeliveryResult(target=target, form=form, error=message or code)
        dl.error_kind = "rejected"
        return dl, target, target_error

    if not target:
        ro.set_run_delivery(
            run_id, ro.DELIVERY_FAILED,
            error_code=ro.ERROR_DELIVERY_TARGET_UNAVAILABLE,
            error_summary=target_error or "no delivery target",
        )
        return _reject(ro.ERROR_DELIVERY_TARGET_UNAVAILABLE, target_error or "no delivery target")

    rec = artifact if artifact is not None else ro.get_artifact(run_id)
    if rec is None:
        code, msg = ro.ERROR_ARTIFACT_UNVERIFIED, "本轮没有冻结的产物 · no frozen artifact"
    elif str(rec.get("status") or "") == ro.ARTIFACT_NOT_APPLICABLE:
        code, msg = ro.ERROR_ARTIFACT_NOT_APPLICABLE, "本轮无需交付 · artifact not applicable"
    elif str(rec.get("status") or "") != ro.ARTIFACT_VERIFIED:
        code, msg = ro.ERROR_ARTIFACT_UNVERIFIED, (
            f"产物未通过校验 · artifact status={rec.get('status')}"
            + (f" ({rec.get('error_code')})" if rec.get("error_code") else "")
        )
    else:
        code, msg = "", ""
    if code:
        if code == ro.ERROR_ARTIFACT_NOT_APPLICABLE:
            ro.set_run_delivery(run_id, ro.DELIVERY_NOT_APPLICABLE)
        else:
            ro.set_run_delivery(run_id, ro.DELIVERY_FAILED, error_code=code, error_summary=msg)
        return _reject(code, msg)

    job_id = str(job.get("id") or "")
    owner = str(job.get("owner") or "")
    dedupe_key = ro.compute_dedupe_key(run_id, target)
    try:
        attempt = ro.create_attempt(
            job_id=job_id, run_id=run_id, target=target, owner=owner,
            channel=str(job.get("delivery_channel") or ""), dedupe_key=dedupe_key,
        )
    except ro.OutcomeError as exc:
        # 已在途 / 已交付：**不再发送**（run 级汇总保持不变，不覆盖成 failed）
        logger.info("交付 attempt 被拒 · attempt rejected: run=%s %s", run_id, exc.code)
        return _reject(exc.code, exc.message)

    dl, target, target_error = await _hub_deliver(
        job,
        title=title,
        markdown=body,
        fields=fields,
        status=status,
        final_status=final_status,
        summary=summary,
        detail=detail,
        subject_marker=run_marker,
        channel=delivery,
        targets=explicit_targets,
        dedup_suffix=f"a{attempt['attempt_no']}",
        idempotency_key=dedupe_key,
    )

    attempt_status = ro.classify_delivery(
        dl.ok, confirmed=dl.confirmed, error_kind=dl.error_kind,
    )
    err_code, err_summary = ro.attempt_error_fields(attempt_status, dl.error)
    try:
        ro.finish_attempt(
            int(attempt["id"]), status=attempt_status,
            provider_message_id=dl.provider_message_id,
            error_code=err_code, error_summary=err_summary,
        )
    except Exception as exc:  # noqa: BLE001 - 收尾失败不得让交付结果消失
        logger.warning("attempt 收尾失败 · finish_attempt failed: %s", exc)
    return dl, target, target_error


def _result_message(job: dict[str, Any], result: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """按 job/result 现拼交付的标题 / 字段 / 正文（首投与重试共用同一份渲染）。"""
    status = str(result.get("status") or "error")
    title = f"🔔 定时任务结果 · Cron result — {job.get('id')}"
    if is_abnormal(status):
        title = f"⚠️ 定时任务异常 · Cron job {status} — {job.get('id')}"
    fields = {
        "任务 · Job": f"{job.get('id')} {job.get('name')}",
        "归属 · Owner": str(job.get("owner")),
        "结果 · Status": status,
        "耗时 · Duration": f"{result.get('duration_ms')}ms" if result.get("duration_ms") else "-",
        "原因 · Reason": str(result.get("reason") or "-")[:200],
        "时间 · Time": _storage._fmt(_storage._now()),
    }
    return title, fields, _result_body(job, result)


async def deliver_result(
    job: dict[str, Any],
    result: dict[str, Any],
    *,
    delivery: CronDelivery | None = None,
    wake_handler: Callable[[dict[str, Any]], Any] | None = None,
    run_id: str = "",
    artifact: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按反应策略处理一次执行结果（§十 10.3）。

    传 ``run_id``（#122）⇒ 走「产物闸门 + 按目标 attempt」的独立投递记录；
    不传 ⇒ 保持旧口径（兼容既有调用点与测试）。

    返回处理摘要（用于运行日志）：是否唤醒 / 是否升级 / 形态与降级原因 / 投递错误。
    """
    delivery = delivery or CronDelivery()
    status = str(result.get("status") or "error")
    reaction = str(job.get("reaction") or "on_failure")
    if reaction not in REACTIONS:
        reaction = "on_failure"

    summary: dict[str, Any] = {"reaction": reaction, "woken": False, "escalated": False}

    # 唤醒频率上限（§十一 11.1）——达上限直接走升级，不再唤醒
    budget = int(job.get("wake_budget_per_hour") or 0)
    over_budget = budget > 0 and wake_count_last_hour(str(job.get("id"))) >= budget

    should_wake = reaction == "always" or (reaction == "on_failure" and is_abnormal(status))
    if not should_wake:
        summary["skipped"] = "正常完成且反应策略不要求上报 · normal completion, reaction=" + reaction
        return summary

    if over_budget:
        summary["over_budget"] = True
        if run_id:
            from . import run_outcomes as ro

            ro.set_run_delivery(
                run_id, ro.DELIVERY_FAILED, error_code=ro.ERROR_WAKE_BUDGET_EXCEEDED,
                error_summary=f"唤醒频率超上限（{budget}/小时）",
            )
        summary.update(await escalate(
            job, reason=f"唤醒频率超上限（{budget}/小时）· wake rate limit exceeded",
            delivery=delivery,
        ))
        return summary

    target, target_error = resolve_delivery_target(job)
    title, fields, body = _result_message(job, result)

    # 终态交付走统一入口（唯一路径）：状态口径统一为 final_status
    # 运行标记 = 本次执行的唯一身份（任务 + 第几次 + 触发时刻）。缺失时用当前时刻兜底
    # —— 每次 cron 执行都是**独立的结果**，不允许被上一次运行的幂等键吞掉。
    run_marker = str(
        job.get("run_marker") or result.get("run_marker")
        or f"run:{_storage._fmt(_storage._now())}"
    )
    if run_id:
        dl, target, target_error = await _deliver_via_attempt(
            job, result, run_id=run_id, artifact=artifact,
            title=title, body=body, fields=fields, status=status, final_status=status,
            summary=f"定时任务 {job.get('id')} 结果：{status}",
            detail=str(result.get("reason") or ""), run_marker=run_marker,
            delivery=delivery, target=target, target_error=target_error,
        )
    else:
        dl, target, target_error = await _hub_deliver(
            job,
            title=title,
            markdown=body,
            fields=fields,
            status=status,
            final_status=status,
            summary=f"定时任务 {job.get('id')} 结果：{status}",
            detail=str(result.get("reason") or ""),
            subject_marker=run_marker,
            channel=delivery,
        )

    wake_id = record_wake(
        job, status=status, reason=str(result.get("reason") or ""), title=title, body=body,
        payload={"result": _jsonable(result), "target_error": target_error},
        delivery=dl, run_id=run_id,
    )
    summary.update({
        "woken": True,
        "wake_id": wake_id,
        "form": dl.form,
        "degrade_reason": dl.degrade_reason,
        "delivery_error": dl.error,
        "target": dl.target,
    })
    if run_id:
        from . import run_outcomes as ro

        run_row = ro.get_run_outcome(run_id) or {}
        summary["delivery_status"] = run_row.get("delivery_status")
        summary["provider_message_id"] = dl.provider_message_id
        summary["confirmed"] = dl.confirmed

    # 同进程的归属（网关自己的 profile）→ 直接交给注入的处理器，免等轮询
    if wake_handler is not None:
        try:
            wake_handler({
                "id": wake_id, "job_id": job.get("id"), "owner": job.get("owner"),
                "status": status, "message": body, "payload": {"result": _jsonable(result)},
            })
            summary["handled_inline"] = True
        except Exception:  # noqa: BLE001 - 处理器失败不影响记录
            logger.exception("内联唤醒处理失败 · inline wake handler failed")
    return summary


# ── 只重试交付（#122 · design §4.4）────────────────────────────


async def retry_delivery(
    run_id: str,
    target: str = "",
    *,
    delivery: CronDelivery | None = None,
) -> dict[str, Any]:
    """只重发交付，**不重跑执行**（执行成功 / 产物验证 / 通知送达是三个独立事实）。

    读冻结产物 → 再核对 digest → 过门禁 → 建新 attempt（同 ``dedupe_key``、
    ``attempt_no + 1``）→ 发送 → 落终态 + run 级汇总。

    不调用执行体、不改 ``agent_runs``、不改 ``run_count`` / 额度 / ``next_run_at``。
    """
    from . import run_outcomes as ro

    rid = str(run_id or "").strip()
    out: dict[str, Any] = {
        "ok": False, "run_id": rid, "code": "", "message": "", "target": str(target or ""),
    }
    run_row = ro.get_run_outcome(rid)
    if run_row is None:
        out.update(code=ro.ERROR_RUN_NOT_FOUND, message=f"找不到 run: {rid}")
        return out

    rec = ro.get_artifact(rid)
    if rec is None:
        out.update(
            code=ro.ERROR_ARTIFACT_UNVERIFIED,
            message="本轮没有冻结的产物 · no frozen artifact",
        )
        return out
    if str(rec.get("status") or "") == ro.ARTIFACT_NOT_APPLICABLE:
        out.update(
            code=ro.ERROR_ARTIFACT_NOT_APPLICABLE,
            message="本轮无需交付 · artifact not applicable",
        )
        return out
    vok, vcode, vmsg = ro.verify_frozen_artifact(rec)
    if not vok:
        # 不覆盖旧产物；只把 run 级标成失败（读面可见原因）
        ro.mark_artifact_failure(rid, vcode, vmsg)
        out.update(code=vcode, message=vmsg)
        return out

    job_id = str(run_row.get("job_id") or "")
    job: dict[str, Any] | None = None
    try:
        from . import scheduler as _scheduler

        job = _scheduler.get_job(job_id)
    except Exception:  # noqa: BLE001 - 读不到 job 就按找不到处理
        job = None
    if job is None:
        out.update(code=ro.ERROR_RUN_NOT_FOUND, message=f"job {job_id} 不存在 · job not found")
        return out

    resolved, target_error = resolve_delivery_target(job)
    target = (target or "").strip() or resolved
    if not target:
        ro.set_run_delivery(
            rid, ro.DELIVERY_FAILED,
            error_code=ro.ERROR_DELIVERY_TARGET_UNAVAILABLE,
            error_summary=target_error or "no delivery target",
        )
        out.update(
            code=ro.ERROR_DELIVERY_TARGET_UNAVAILABLE,
            message=target_error or "no delivery target",
        )
        return out
    if target != resolved:
        # 显式指定别的目标（含默认解析为空 —— 无 home_channel / 无 origin）⇒
        # 过归属 allowlist（不得投递到归属无权访问的会话；空解析不是放行理由）
        try:
            validate_delivery_target(str(job.get("owner") or ""), target)
        except Exception as exc:  # noqa: BLE001 - CronError / 非法目标
            out.update(
                code=ro.ERROR_DELIVERY_TARGET_UNAVAILABLE, message=str(exc)[:300],
            )
            return out

    out["target"] = target
    allowed, gate_code = ro.retry_gate(rid, target)
    if not allowed:
        current = ro.get_run_outcome(rid) or {}
        out.update(
            code=gate_code,
            message=f"门禁拒绝重试 · retry gate: {gate_code}",
            delivery_status=current.get("delivery_status"),
        )
        return out

    snap = ro.snapshot_of(rec) or {}
    snap_job = dict(snap.get("job") or {})
    snap_result = dict(snap.get("result") or {}) or {
        "status": str(run_row.get("status") or "ok"),
    }
    # 渲染字段以**冻结快照**为准（正文必须与首投一致）；投递归属用当前 job（归属化凭据）
    render_job = {
        **job, **snap_job,
        "owner": str(job.get("owner") or snap_job.get("owner") or ""),
    }
    status = str(snap_result.get("status") or run_row.get("status") or "ok")
    title, fields, body = _result_message(render_job, snap_result)
    run_marker = str(
        snap.get("run_marker")
        or f"run:{run_row.get('started_at') or _storage._fmt(_storage._now())}"
    )
    dedupe_key = ro.compute_dedupe_key(rid, target)

    try:
        attempt = ro.create_attempt(
            job_id=job_id, run_id=rid, target=target,
            owner=str(job.get("owner") or ""), dedupe_key=dedupe_key,
        )
    except ro.OutcomeError as exc:
        out.update(code=exc.code, message=exc.message)
        return out

    dl, _, _ = await _hub_deliver(
        job,
        title=title,
        markdown=body,
        fields=fields,
        status=status,
        final_status=status,
        summary=f"定时任务 {job_id} 结果（重发 · resend）",
        detail=str(snap_result.get("reason") or ""),
        subject_marker=run_marker,
        channel=delivery,
        targets=[target],
        dedup_suffix=f"a{attempt['attempt_no']}",
        idempotency_key=dedupe_key,
    )

    attempt_status = ro.classify_delivery(
        dl.ok, confirmed=dl.confirmed, error_kind=dl.error_kind,
    )
    err_code, err_summary = ro.attempt_error_fields(attempt_status, dl.error)
    done = attempt
    try:
        done = ro.finish_attempt(
            int(attempt["id"]), status=attempt_status,
            provider_message_id=dl.provider_message_id,
            error_code=err_code, error_summary=err_summary,
        )
    except Exception as exc:  # noqa: BLE001 - 收尾失败不得抹掉交付结果
        logger.warning("attempt 收尾失败 · finish_attempt failed: %s", exc)

    after = ro.get_run_outcome(rid) or {}
    out.update({
        "ok": attempt_status in (ro.ATTEMPT_PROVIDER_ACCEPTED, ro.ATTEMPT_CONFIRMED),
        "code": err_code,
        "message": dl.error or "",
        "attempt_status": attempt_status,
        "attempt_id": done.get("id"),
        "attempt_no": done.get("attempt_no"),
        "attempts": ro.attempts_used(rid, target),
        "delivery_status": after.get("delivery_status"),
        "provider_message_id": dl.provider_message_id,
        "degrade_reason": dl.degrade_reason,
        "error": dl.error,
    })
    return out


async def escalate(
    job: dict[str, Any],
    *,
    reason: str,
    delivery: CronDelivery | None = None,
) -> dict[str, Any]:
    """升级给人（§十一 11.2）：停止自主重试 + 关闭自主通道 + 产出需人工介入消息。"""
    delivery = delivery or CronDelivery()
    job_id = str(job.get("id") or "")
    history = failure_history(job_id)
    message = build_escalation_message(job, reason=reason, history=history)

    _storage.ensure_schema()
    with _storage._tx() as conn:
        conn.execute(
            """UPDATE cron_jobs SET status = 'suspended', attention_required = 1,
               retry_closed_at = ?, updated_at = ? WHERE id = ?""",
            (_storage._fmt(_storage._now()), _storage._fmt(_storage._now()), job_id),
        )
    _storage.record_job_audit(
        job_id, changed_by="system:cron", field="status",
        old_value=str(job.get("status")), new_value="suspended",
        reason=f"升级：{reason}",
    )

    target, target_error = resolve_delivery_target(job)
    # 终态交付走统一入口：升级 = **请求输入**（final_status=blocked），不是「等待」
    dl, target, target_error = await _hub_deliver(
        job,
        title=f"🚨 需要人工介入 · Manual intervention — {job_id}",
        markdown=message,
        fields={"任务 · Job": job_id, "归属 · Owner": str(job.get("owner"))},
        status="escalated",
        final_status="blocked",
        summary=f"定时任务 {job_id} 已停止自主重试，需要人工介入（请求输入）· needs human input",
        detail=reason,
        subject_marker="escalated",
        channel=delivery,
    )

    wake_id = record_wake(
        job, status="escalated", reason=reason, title=f"🚨 需要人工介入 — {job_id}",
        body=message, payload={"history": history, "target_error": target_error},
        delivery=dl, escalation=True,
    )
    logger.warning(
        "Cron job %s 升级：%s（自主重试通道已关闭 · escalation, autonomous retry closed）",
        job_id, reason,
    )
    return {
        "escalated": True,
        "escalation_reason": reason,
        "wake_id": wake_id,
        "form": dl.form,
        "degrade_reason": dl.degrade_reason,
        "delivery_error": dl.error,
        "history": history,
    }


# ── 暂停通知（**状态**）vs 请求输入（**求助**）──────────────────────
# 混在一起会让「我只是通知你一声」被当成「需要你做点什么」；
# 分开后：suspended → 状态通知（无求助）；escalate → 请求输入（需要 X）。


def build_suspend_notice(job: dict[str, Any], *, reason: str, count: int = 0) -> tuple[str, str, dict]:
    """暂停通知文案（**不含求助请求**）。"""
    job_id = str(job.get("id") or "")
    title = f"⏸️ 定时任务已暂停 · Cron job suspended — {job_id}"
    lines = [
        f"任务 · Job: `{job_id}` {job.get('name')}",
        f"归属 · Owner: `{job.get('owner')}`",
        f"控制态 · Control state: `suspended`",
        f"原因 · Reason: {reason}",
    ]
    if count:
        lines.append(f"连续失败 · Consecutive failures: {count}")
    lines += [
        "",
        "这是一条**状态通知**：任务已暂停，不再自动触发；它**不携带求助请求**"
        "（需要人工介入的请求单独交付，见升级消息）。",
        f"恢复 · Resume: `shepherd cron enable {job_id}`",
    ]
    fields = {
        "任务 · Job": job_id,
        "归属 · Owner": str(job.get("owner")),
        "控制态 · State": "suspended",
        "连续失败 · Failures": count or "-",
    }
    return title, "\n".join(lines), fields


async def notify_suspended(
    job: dict[str, Any],
    *,
    reason: str,
    count: int = 0,
    delivery: CronDelivery | None = None,
) -> DeliveryResult:
    """暂停通知（状态）—— 与「请求输入」分开的独立交付。"""
    title, markdown, fields = build_suspend_notice(job, reason=reason, count=count)
    dl, _target, _err = await _hub_deliver(
        job,
        title=title,
        markdown=markdown,
        fields=fields,
        status="suspended",
        final_status="cancelled",
        summary=f"定时任务 {job.get('id')} 已暂停（状态通知，非求助）· suspended (status only)",
        detail=reason,
        subject_marker="suspended",
        channel=delivery,
    )
    return dl


def notify_suspended_now(
    job: dict[str, Any],
    *,
    reason: str,
    count: int = 0,
    channel: CronDelivery | None = None,
) -> bool:
    """同步上下文里的暂停通知（有事件循环 → 调度任务；无 → ``asyncio.run``）。

    用于 ``on_profile_suspended`` 这类同步钩子：通知失败**不得**影响状态变更本身。
    """
    async def _run() -> DeliveryResult:
        return await notify_suspended(job, reason=reason, count=count, delivery=channel)

    # 无解析得出来的目标（归属无主频道配置 / 归属不存在）→ 不投递、不留无意义记录
    target, target_error = resolve_delivery_target(job)
    if not target:
        logger.info(
            "暂停通知无投递目标，跳过 · suspend notice skipped (no target): job=%s (%s)",
            job.get("id"), target_error,
        )
        return False

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    try:
        if loop is not None:
            loop.create_task(_run())          # 已在事件循环中 → 不阻塞调用方
        else:
            asyncio.run(_run())
        return True
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响暂停本身
        logger.warning("暂停通知投递失败 · suspend notice failed: %s", exc)
        return False


# ── 执行额度通知（#120）—— 耗尽前提醒（需要人决定是否续期）+ 耗尽停用（状态通知）


def _limit_action_hint(job_id: str) -> list[str]:
    """续期指引（人走 CLI / 审批卡）—— 智能体不能给自己续期。"""
    return [
        "",
        "续期 · Renew（需**人类批准**，智能体不能给自己续期）:",
        f"  `shepherd cron renew {job_id} --kind extend --add-runs <N> --reason \"…\"`",
        f"  `shepherd cron renew {job_id} --kind persistent --review-days 30 --reason \"…\"`",
        f"审批轨迹 · Approval trail: `shepherd cron grants {job_id}`",
    ]


def build_exhausting_notice(
    job: dict[str, Any],
    *,
    remaining: int,
    max_runs: Any,
    estimated_exhaustion_at: str | None = None,
) -> tuple[str, str, dict]:
    """耗尽前提醒（剩余执行次数 ≤ 阈值）—— 请求输入（要不要续期，归人决定）。"""
    job_id = str(job.get("id") or "")
    title = f"⚠️ 定时任务即将用完执行额度 · Cron job running low on runs — {job_id}"
    lines = [
        f"任务 · Job: `{job_id}` {job.get('name')}",
        f"归属 · Owner: `{job.get('owner')}`",
        f"已执行 / 上限 · Runs: {job.get('run_count')}/{max_runs} · 剩余 · remaining: {remaining}",
    ]
    if estimated_exhaustion_at:
        lines.append(f"预计耗尽 · Estimated exhaustion: {estimated_exhaustion_at}")
    if job.get("next_run_at"):
        lines.append(f"下一轮 · Next run: {job.get('next_run_at')}")
    lines += [
        "",
        "用完最后一次后任务会**自动停用**（`status=disabled`，`stop_reason=max_runs_exhausted`），"
        "不会自动续期、也不会自动重建。",
        "这是一条**额度提醒**：需要继续跑就由人批准续期；不需要 → 忽略即可。",
    ]
    lines += _limit_action_hint(job_id)
    fields = {
        "任务 · Job": job_id,
        "归属 · Owner": str(job.get("owner")),
        "已执行 / 上限 · Runs": f"{job.get('run_count')}/{max_runs}",
        "剩余 · Remaining": remaining,
        "预计耗尽 · Estimated exhaustion": estimated_exhaustion_at or "-",
    }
    if estimated_exhaustion_at:
        fields["预计耗尽 · Estimated exhaustion"] = estimated_exhaustion_at
    return title, "\n".join(lines), fields


async def notify_exhausting(
    job: dict[str, Any],
    *,
    remaining: int,
    max_runs: Any,
    estimated_exhaustion_at: str | None = None,
    delivery: CronDelivery | None = None,
) -> DeliveryResult:
    """耗尽前提醒 —— 走既有统一交付入口（``_hub_deliver``）。"""
    title, markdown, fields = build_exhausting_notice(
        job, remaining=remaining, max_runs=max_runs,
        estimated_exhaustion_at=estimated_exhaustion_at,
    )
    dl, _target, _err = await _hub_deliver(
        job,
        title=title,
        markdown=markdown,
        fields=fields,
        status="exhausting",
        final_status="blocked",
        summary=(
            f"定时任务 {job.get('id')} 即将用完执行额度（剩余 {remaining} 次）"
            " · runs running low"
        ),
        detail=f"remaining={remaining} max_runs={max_runs}",
        subject_marker=f"limit-warning-{max_runs}",
        channel=delivery,
    )
    return dl


def notify_exhausting_now(
    job: dict[str, Any],
    *,
    remaining: int,
    max_runs: Any,
    estimated_exhaustion_at: str | None = None,
    channel: CronDelivery | None = None,
) -> bool:
    """同步上下文里的耗尽前提醒（有事件循环 → 调度任务；无 → ``asyncio.run``）。"""
    async def _run() -> DeliveryResult:
        return await notify_exhausting(
            job, remaining=remaining, max_runs=max_runs,
            estimated_exhaustion_at=estimated_exhaustion_at, delivery=channel,
        )

    target, target_error = resolve_delivery_target(job)
    if not target:
        logger.info(
            "额度提醒无投递目标，跳过 · limit warning skipped (no target): job=%s (%s)",
            job.get("id"), target_error,
        )
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    try:
        if loop is not None:
            loop.create_task(_run())
        else:
            asyncio.run(_run())
        return True
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响任务状态
        logger.warning("额度提醒投递失败 · limit warning failed: %s", exc)
        return False


def build_exhausted_notice(
    job: dict[str, Any], *, run_count: int, max_runs: Any
) -> tuple[str, str, dict]:
    """耗尽停用通知 —— **说明为什么停**（stop_reason）+ 怎么继续（人批准续期）。"""
    job_id = str(job.get("id") or "")
    title = f"🛑 定时任务执行额度已用尽并停用 · Cron job stopped: runs exhausted — {job_id}"
    lines = [
        f"任务 · Job: `{job_id}` {job.get('name')}",
        f"归属 · Owner: `{job.get('owner')}`",
        f"已执行 / 上限 · Runs: {run_count}/{max_runs}",
        "控制态 · Control state: `disabled`",
        "停止原因 · Stop reason: `max_runs_exhausted`（执行次数用尽 · run allowance exhausted）",
        f"上一轮 · Last run: {job.get('last_run_at') or '-'}",
        "",
        "任务**已停用**，不再自动触发；任务 id、累计执行次数、运行历史与审批轨迹全部保留。",
        "这是一条**状态通知**：它说明为什么停了 —— 不是失败、不是被删。",
    ]
    lines += _limit_action_hint(job_id)
    fields = {
        "任务 · Job": job_id,
        "归属 · Owner": str(job.get("owner")),
        "已执行 / 上限 · Runs": f"{run_count}/{max_runs}",
        "控制态 · State": "disabled",
        "停止原因 · Stop reason": "max_runs_exhausted",
    }
    return title, "\n".join(lines), fields


async def notify_exhausted(
    job: dict[str, Any],
    *,
    run_count: int,
    max_runs: Any,
    delivery: CronDelivery | None = None,
) -> DeliveryResult:
    """耗尽停用通知 —— 走既有统一交付入口（``_hub_deliver``）。"""
    title, markdown, fields = build_exhausted_notice(
        job, run_count=run_count, max_runs=max_runs
    )
    dl, _target, _err = await _hub_deliver(
        job,
        title=title,
        markdown=markdown,
        fields=fields,
        status="exhausted",
        final_status="cancelled",
        summary=(
            f"定时任务 {job.get('id')} 执行额度用尽并停用"
            "（stop_reason=max_runs_exhausted）· runs exhausted"
        ),
        detail=f"run_count={run_count} max_runs={max_runs}",
        subject_marker=f"limit-exhausted-{max_runs}",
        channel=delivery,
    )
    return dl


def notify_exhausted_now(
    job: dict[str, Any],
    *,
    run_count: int,
    max_runs: Any,
    channel: CronDelivery | None = None,
) -> bool:
    """同步上下文里的耗尽停用通知（有事件循环 → 调度任务；无 → ``asyncio.run``）。"""
    async def _run() -> DeliveryResult:
        return await notify_exhausted(
            job, run_count=run_count, max_runs=max_runs, delivery=channel,
        )

    target, target_error = resolve_delivery_target(job)
    if not target:
        logger.info(
            "耗尽通知无投递目标，跳过 · exhaustion notice skipped (no target): job=%s (%s)",
            job.get("id"), target_error,
        )
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    try:
        if loop is not None:
            loop.create_task(_run())
        else:
            asyncio.run(_run())
        return True
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响任务状态
        logger.warning("耗尽通知投递失败 · exhaustion notice failed: %s", exc)
        return False


# ── 时间上限到期通知（#521 §4.6 · 状态通知）—— 为什么停 / 停在哪一刻 / 怎么继续


def _until_action_hint(job_id: str) -> list[str]:
    """到期后的两条人走的路（推后日期 / 清除上限 —— 都要人批准，智能体不能给自己续期）."""
    return [
        "",
        "续期 / 改期 · Renew（需**人类批准**，智能体不能给自己续期）:",
        f"  `shepherd cron renew {job_id} --kind until --until <更晚的日期> --reason \"…\"`",
        f"  `shepherd cron update {job_id} --until <更晚的日期> --reason \"…\"`",
        f"审批轨迹 · Approval trail: `shepherd cron grants {job_id}`",
    ]


def build_expired_notice(
    job: dict[str, Any], *, until: str, run_count: int, max_runs: Any
) -> tuple[str, str, dict]:
    """到期停用通知 —— 说明**为什么停**（``stop_reason=expired``）、**停在哪一刻**（``until``）、
    **已执行多少**（``run_count/max_runs``），并给出两条人走的路。"""
    job_id = str(job.get("id") or "")
    title = f"⌛ 定时任务到期停用 · Cron job stopped: time bound reached — {job_id}"
    runs_txt = f"{run_count}/{max_runs if max_runs is not None else '-'}"
    lines = [
        f"任务 · Job: `{job_id}` {job.get('name')}",
        f"归属 · Owner: `{job.get('owner')}`",
        f"时间上限 · until: {until}",
        f"已执行 / 上限 · Runs: {runs_txt}",
        "控制态 · Control state: `disabled`",
        "停止原因 · Stop reason: `expired`（时间上限到期 · `stop_reason=expired`）",
        f"上一轮 · Last run: {job.get('last_run_at') or '-'}",
        "",
        "任务**已停用**，不再自动触发；任务 id、累计执行次数、运行历史与审批轨迹全部保留。",
        "这是一条**状态通知**：它说明为什么停了 —— 到期是授权窗口关闭，不是失败、不是被删。",
    ]
    lines += _until_action_hint(job_id)
    fields = {
        "任务 · Job": job_id,
        "归属 · Owner": str(job.get("owner")),
        "时间上限 · until": until,
        "已执行 / 上限 · Runs": runs_txt,
        "控制态 · State": "disabled",
        "停止原因 · Stop reason": "expired",
    }
    return title, "\n".join(lines), fields


async def notify_expired(
    job: dict[str, Any],
    *,
    until: str,
    run_count: int,
    max_runs: Any,
    delivery: CronDelivery | None = None,
) -> DeliveryResult:
    """到期停用通知 —— 走既有统一交付入口（``_hub_deliver``）."""
    title, markdown, fields = build_expired_notice(
        job, until=until, run_count=run_count, max_runs=max_runs
    )
    dl, _target, _err = await _hub_deliver(
        job,
        title=title,
        markdown=markdown,
        fields=fields,
        status="expired",
        final_status="cancelled",
        summary=(
            f"定时任务 {job.get('id')} 时间上限到期并停用（stop_reason=expired, until={until}）"
            " · time bound reached"
        ),
        detail=f"until={until} run_count={run_count} max_runs={max_runs}",
        subject_marker=f"limit-expired-{until}",
        channel=delivery,
    )
    return dl


def notify_expired_now(
    job: dict[str, Any],
    *,
    until: str,
    run_count: int,
    max_runs: Any,
    channel: CronDelivery | None = None,
) -> bool:
    """同步上下文里的到期停用通知（有事件循环 → 调度任务；无 → ``asyncio.run``）."""
    async def _run() -> DeliveryResult:
        return await notify_expired(
            job, until=until, run_count=run_count, max_runs=max_runs, delivery=channel,
        )

    target, target_error = resolve_delivery_target(job)
    if not target:
        logger.info(
            "到期通知无投递目标，跳过 · expiry notice skipped (no target): job=%s (%s)",
            job.get("id"), target_error,
        )
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    try:
        if loop is not None:
            loop.create_task(_run())
        else:
            asyncio.run(_run())
        return True
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响任务状态
        logger.warning("到期通知投递失败 · expiry notice failed: %s", exc)
        return False


def _result_body(job: dict[str, Any], result: dict[str, Any]) -> str:
    lines = [
        f"任务 · Job: `{job.get('id')}` {job.get('name')}",
        f"参与程度 · Participation: `{job.get('participation')}`",
        f"结果 · Status: `{result.get('status')}`",
    ]
    if job.get("agent_segment"):
        lines.append(f"智能体接管环节 · Agent segment: {job.get('agent_segment')}")
    if result.get("reason"):
        lines.append(f"原因 · Reason: {result.get('reason')}")
    if result.get("story"):
        lines.append(
            f"Story 载体 · Story: `{result.get('story')}`"
            + (f" · 阶段 {result.get('story_phase')}" if result.get("story_phase") else "")
            + (f" · 写回任务 {result.get('story_task')}" if result.get("story_task") else "")
        )
    if result.get("story_writeback_error"):
        lines.append(f"写回失败 · write-back error: {result.get('story_writeback_error')}")
    for key in ("stdout", "response", "handoff", "deleted_sessions", "path"):
        if result.get(key):
            lines.append(f"{key}: {str(result[key])[:1500]}")
    lines.append("")
    lines.append(
        "（此消息由框架投递给归属智能体，请按常规流程判断：可自行修复的自己处理，"
        "需要决策的升级给人。）"
    )
    return "\n".join(lines)


def _jsonable(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except Exception:  # noqa: BLE001
        return {k: str(v)[:500] for k, v in (value or {}).items()} if isinstance(value, dict) else str(value)[:500]
