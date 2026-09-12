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

logger = logging.getLogger("shepherd.cron.delivery")

# 反应策略三态（§十 10.3）
REACTIONS = ("always", "on_failure", "never")

# 投递目标三形态（§十 10.1）
DELIVERY_TARGETS = ("home", "origin")

# 富形态不可用时的降级原因前缀（降级不得静默 —— §十 10.2）
DEGRADE_PLATFORM = "平台不支持富形态 · platform has no rich form"
DEGRADE_PERMISSION = "权限不足 · permission denied"
DEGRADE_SEND_FAILED = "富形态发送失败 · rich send failed"

# 权限类错误特征（飞书缺卡片发送权限会返回这些 code / 文案）
_PERMISSION_MARKERS = (
    "99991672",  # no permission
    "99991663",
    "permission",
    "forbidden",
    "access denied",
    "403",
)


def is_abnormal(status: str) -> bool:
    """非正常结束判定（§十 10.3）：失败 / 超时 / 被跳过 / 部分完成 —— 只要不是 ok。"""
    return str(status or "") != "ok"


def is_permission_error(exc: BaseException | str) -> bool:
    text = str(exc).lower()
    return any(m in text for m in _PERMISSION_MARKERS)


# ── 投递目标（§十 10.1）──────────────────────────────────────

def parse_target(target: str) -> tuple[str, str]:
    """拆解投递目标 → ``(platform, id)``；无前缀视为飞书会话 id。"""
    raw = (target or "").strip()
    if ":" in raw:
        platform, _, ident = raw.partition(":")
        return platform.strip().lower(), ident.strip()
    return "feishu", raw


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


# ── 平台适配与降级（§十 10.2）────────────────────────────────

class DeliveryTransport(Protocol):
    """平台投递通道：富形态 + 降级形态。"""

    platform: str
    supports_rich: bool

    async def send_rich(self, ident: str, card: dict[str, Any]) -> dict[str, Any]: ...

    async def send_text(self, ident: str, text: str) -> dict[str, Any]: ...


class FeishuTransport:
    """飞书通道：富形态 = 交互卡片；降级形态 = 文本消息。"""

    platform = "feishu"
    supports_rich = True

    async def send_rich(self, ident: str, card: dict[str, Any]) -> dict[str, Any]:
        from ..feishu import send_interactive_card

        return await send_interactive_card(ident, card)

    async def send_text(self, ident: str, text: str) -> dict[str, Any]:
        from ..feishu import send_message

        return await send_message(ident, text)


class FluteTransport:
    """牧笛通道：A2A 消息只支持文本形态（富形态能力不足 → 降级并留痕）。"""

    platform = "flute"
    supports_rich = False

    def __init__(self, endpoint: str | None = None):
        self.endpoint = endpoint or os.environ.get(
            "SHEPHERD_FLUTE_ENDPOINT", "http://localhost:8765/api/v1"
        )

    async def send_rich(self, ident: str, card: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError("flute 无富形态 · no rich form on flute")

    async def send_text(self, ident: str, text: str) -> dict[str, Any]:
        import httpx

        sender = f"shepherd:{os.environ.get('SHEPHERD_PROFILE', 'muyangren')}"
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{self.endpoint}/messages/to",
                json={"sender": sender, "target": ident, "content": text, "msg_type": "chat"},
            )
            resp.raise_for_status()
            return resp.json()


def default_transport_factory(target: str) -> DeliveryTransport:
    platform, _ = parse_target(target)
    if platform == "flute":
        return FluteTransport()
    return FeishuTransport()


@dataclass
class DeliveryResult:
    """一次交付的结果：形态 / 降级原因 / 成败（降级不静默）。"""

    ok: bool = False
    target: str = ""
    form: str = "markdown"
    degrade_reason: str = ""
    error: str = ""
    fields: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "target": self.target,
            "form": self.form,
            "degrade_reason": self.degrade_reason,
            "error": self.error,
        }


def build_card(title: str, markdown: str, fields: dict[str, Any], status: str) -> dict[str, Any]:
    """飞书交互卡片（富形态）：状态标识 + 结构化字段 + 正文。"""
    colors = {"ok": "green", "error": "red", "suspended": "orange", "escalated": "red"}
    elements: list[dict[str, Any]] = []
    if markdown:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": markdown[:3000]}})
    if fields:
        elements.append({"tag": "hr"})
        elements.append({
            "tag": "div",
            "fields": [
                {
                    "is_short": True,
                    "text": {"tag": "lark_md", "content": f"**{k}**\n{v}"},
                }
                for k, v in list(fields.items())[:10]
            ],
        })
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": colors.get(status, "blue"),
            "title": {"tag": "plain_text", "content": title[:120]},
        },
        "elements": elements or [{"tag": "div", "text": {"tag": "lark_md", "content": title}}],
    }


class CronDelivery:
    """结果交付器：按平台适配形态，能力不足时降级为文本且记录原因。"""

    def __init__(self, transport_factory: Callable[[str], DeliveryTransport] | None = None):
        self.transport_factory = transport_factory or default_transport_factory

    async def deliver(
        self,
        target: str,
        *,
        title: str,
        markdown: str,
        fields: dict[str, Any] | None = None,
        status: str = "ok",
    ) -> DeliveryResult:
        fields = fields or {}
        result = DeliveryResult(target=target)
        if not target:
            result.error = "无投递目标 · no delivery target"
            return result

        platform, ident = parse_target(target)
        if not ident:
            result.error = f"投递目标缺少会话标识 · missing target id: {target!r}"
            return result

        try:
            transport = self.transport_factory(target)
        except Exception as exc:  # noqa: BLE001
            result.error = f"投递通道不可用 · transport unavailable: {exc}"[:300]
            return result

        # ① 优先富形态
        if transport.supports_rich:
            try:
                await transport.send_rich(ident, build_card(title, markdown, fields, status))
                result.ok, result.form = True, "card"
                return result
            except Exception as exc:  # noqa: BLE001 - 富形态失败 → 降级，不硬失败
                result.degrade_reason = (
                    f"{DEGRADE_PERMISSION}: {exc}" if is_permission_error(exc)
                    else f"{DEGRADE_SEND_FAILED}: {exc}"
                )[:300]
                logger.warning("富形态投递失败，降级为文本 · rich form failed → markdown: %s", exc)
        else:
            result.degrade_reason = f"{DEGRADE_PLATFORM}: {transport.platform}"

        # ② 降级为 Markdown 文本（信息不丢）
        try:
            await transport.send_text(ident, f"{title}\n\n{markdown}"[:15000])
            result.ok, result.form = True, "markdown"
        except Exception as exc:  # noqa: BLE001
            result.error = f"文本投递失败 · markdown send failed: {exc}"[:300]
            logger.warning("降级投递同样失败 · markdown delivery failed: %s", exc)
        return result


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
) -> int:
    """把结果写入归属智能体的唤醒收件箱（结果作为一条消息投递）。"""
    _storage.ensure_schema()
    with _storage._tx() as conn:
        cur = conn.execute(
            """INSERT INTO cron_wake_inbox
               (job_id, owner, status, reason, title, body, payload, form,
                degrade_reason, delivery_target, delivery_error, escalation)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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


async def deliver_result(
    job: dict[str, Any],
    result: dict[str, Any],
    *,
    delivery: CronDelivery | None = None,
    wake_handler: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """按反应策略处理一次执行结果（§十 10.3）。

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
        summary.update(await escalate(
            job, reason=f"唤醒频率超上限（{budget}/小时）· wake rate limit exceeded",
            delivery=delivery,
        ))
        return summary

    target, target_error = resolve_delivery_target(job)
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
    body = _result_body(job, result)

    dl: DeliveryResult | None = None
    if target:
        dl = await delivery.deliver(target, title=title, markdown=body, fields=fields, status=status)
    else:
        dl = DeliveryResult(target="", error=target_error, form="none")

    wake_id = record_wake(
        job, status=status, reason=str(result.get("reason") or ""), title=title, body=body,
        payload={"result": _jsonable(result), "target_error": target_error}, delivery=dl,
    )
    summary.update({
        "woken": True,
        "wake_id": wake_id,
        "form": dl.form,
        "degrade_reason": dl.degrade_reason,
        "delivery_error": dl.error,
        "target": dl.target,
    })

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
    dl: DeliveryResult | None = None
    if target:
        dl = await delivery.deliver(
            target,
            title=f"🚨 需要人工介入 · Manual intervention — {job_id}",
            markdown=message,
            fields={"任务 · Job": job_id, "归属 · Owner": str(job.get("owner"))},
            status="escalated",
        )
    else:
        dl = DeliveryResult(target="", error=target_error, form="none")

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
