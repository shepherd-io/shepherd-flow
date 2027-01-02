"""统一终态交付 · Unified terminal delivery entry.

核心区分（状态 vs 事件）：

```
事件（交付） → 解决「我不知道」    必然发生，内容短
状态（详情） → 解决「我要了解」    按需查询，内容全
```

**一次交付 = 一个事件**，职责是让人/智能体知道「有结果了」，而不是把全部内容塞进去
（详情通过 ``pointer`` 指向的 Story / 任务 / 运行记录按需查）。

**关键设计点**：

1. **状态是内容字段，不是消息类型** —— ``final_status`` ∈
   ``completed / failed / blocked / cancelled / timeout``。这样「失败」等子情况
   不需要各自实现一套交付；新增一种结果状态只是多一个取值。
2. **交付目标可能多个** —— 一个 Story 完成时可能同时要通知：任务 owner +
   外部需求提出者。``targets`` 是列表，同目标去重。
3. **交付触发点统一** —— 任何任务/Story/request 进入终态都调用 ``deliver()``。
   **不允许任何地方自己发消息**（「交付遗漏」的根治方式：只有一条路就不会漏）。
4. **``blocked`` 也必须交付** —— ``blocked`` 不是「等待」，是「请求输入」；
   请求不送达 = 永远得不到回应 = 永久停滞。
5. **幂等** —— 同一 ``(subject_type, subject_id, final_status)`` 只交付一次。
6. **降级留痕** —— 通道适配（飞书卡片 → 文本、牧笛文本）在
   ``gateway/delivery_channels.py``；降级原因写入交付记录，不静默。
7. **留痕是交付的下游，不是前置条件** —— 写 ``delivery_log`` 失败（如 DB 打不开）
   **只影响审计，不影响投递**：投递照做，失败原因进 ``DeliveryOutcome.trace_error``
   （且日志可见）。幂等读不可用时按「未见记录」处理 —— 宁可重复投递，也不可漏投。
   **反例**（不得回到）：留痕失败把整次交付吞掉，于是「兜底」本身成了更前置的失败点。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable

from . import db as flow_db
from ..gateway.delivery_channels import ChannelDelivery, parse_target

logger = logging.getLogger("shepherd.flow.delivery")

# ── final_status 取值集合（状态是字段，不是类型）─────────────────
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_BLOCKED = "blocked"
STATUS_CANCELLED = "cancelled"
STATUS_TIMEOUT = "timeout"
FINAL_STATUSES = (
    STATUS_COMPLETED, STATUS_FAILED, STATUS_BLOCKED, STATUS_CANCELLED, STATUS_TIMEOUT,
)

# 既有状态口径 → 终态口径（迁移期映射，避免「用旧的自己的状态」再实现一套交付）
_STATUS_ALIASES = {
    "ok": STATUS_COMPLETED,
    "success": STATUS_COMPLETED,
    "done": STATUS_COMPLETED,
    "completed": STATUS_COMPLETED,
    "error": STATUS_FAILED,
    "failed": STATUS_FAILED,
    "fail": STATUS_FAILED,
    "blocked": STATUS_BLOCKED,
    "escalated": STATUS_BLOCKED,
    "needs_input": STATUS_BLOCKED,
    "skipped": STATUS_CANCELLED,
    "cancelled": STATUS_CANCELLED,
    "canceled": STATUS_CANCELLED,
    "suspended": STATUS_CANCELLED,
    "timeout": STATUS_TIMEOUT,
    "timed_out": STATUS_TIMEOUT,
}

# 主体类型（交付什么）
SUBJECT_TASK = "task"
SUBJECT_STORY = "story"
SUBJECT_REQUEST = "request"
SUBJECT_TYPES = (SUBJECT_TASK, SUBJECT_STORY, SUBJECT_REQUEST)

# 可投递通道（未知通道不产出目标：宁可由调用方显式给出，也不猜错地方）
DELIVERABLE_CHANNELS = ("feishu", "flute")

_STATUS_ICON = {
    STATUS_COMPLETED: "✅",
    STATUS_FAILED: "⚠️",
    STATUS_BLOCKED: "🚧",
    STATUS_CANCELLED: "⏹️",
    STATUS_TIMEOUT: "⏱️",
}


def normalize_status(status: str) -> str:
    """把各处的状态口径统一为 ``final_status`` 取值。

    未知状态**明确报错**而非猜一个 —— 静默改写成别的状态会让交付内容误导接收方。
    """
    raw = str(status or "").strip().lower()
    if raw in FINAL_STATUSES:
        return raw
    if raw in _STATUS_ALIASES:
        return _STATUS_ALIASES[raw]
    raise ValueError(
        f"未知终态 · unknown final_status: {status!r} "
        f"(expect one of {FINAL_STATUSES})"
    )


@dataclass
class Delivery:
    """一次终态交付。"""

    # ── 交付什么 ──
    subject_type: str = ""
    subject_id: str = ""
    subject_title: str = ""

    # ── 结果是什么（状态是字段，不是类型）──
    final_status: str = ""
    summary: str = ""            # 一句话结论（事件的主体）
    detail: str = ""             # 失败原因 / 阻塞所需 / 详细产出
    pointer: str = ""            # 去哪查详情（事件短、状态全）

    # ── 交付给谁 ──
    targets: list[str] = field(default_factory=list)

    # ── 来源与回程（用于目标解析：source_type + reply_channel + assignee）──
    source_type: str = ""
    source_ref: str = ""
    reply_channel: str = "none"
    assignee: str = ""

    # ── 归属化投递（#302 wrong-bot）──
    # 出站凭据归属（profile id）：非空 ⇒ 通道用**该 profile 自己**的 bot 凭据投递
    # （不从执行进程的 os.environ 取）。空 ⇒ 历史口径（进程环境）。
    owner: str = ""

    # ── 展示 ──
    fields: dict[str, Any] = field(default_factory=dict)
    title: str = ""              # 覆盖默认标题（默认按 subject/status 生成）
    form: Any = None             # 已完成语义化的富形态意图（生命周期卡）；None ⇒ 按 title/body 现拼
    reply_to: str = ""           # 话题锚点（message id）；空 ⇒ 普通发送
    reply_chat: str = ""         # 话题锚点所属会话（只有该目标按话题回复）

    # ── 幂等留痕细分（#122 · 按 attempt 的交付）──
    # ``dedup_suffix``：附加在 dedup_key 末尾，让「同一 run 的重试交付」各自留痕，
    # 而不被首投那条 delivery_log 永久当成 duplicate 跳过。空 ⇒ 键与历史完全一致。
    # ``idempotency_key``：透传给通道（平台 uuid/client_token）；通道不支持时只作本地闸门。
    dedup_suffix: str = ""
    idempotency_key: str = ""


@dataclass
class DeliveryOutcome:
    """一次交付的结果（含幂等命中与每个目标的通道结果）。"""

    delivered: bool = False
    duplicate: bool = False
    targets: list[str] = field(default_factory=list)
    results: list[dict] = field(default_factory=list)
    final_status: str = ""
    error: str = ""
    # 留痕（delivery_log）失败的原因 —— 留痕失败**不影响交付**，但必须可见，
    # 否则就成了「静默不留痕」。与 ``error``（交付本身的失败）语义分开。
    trace_error: str = ""

    @property
    def forms(self) -> list[str]:
        return [r.get("form", "") for r in self.results]

    def as_dict(self) -> dict[str, Any]:
        return {
            "delivered": self.delivered,
            "duplicate": self.duplicate,
            "targets": list(self.targets),
            "final_status": self.final_status,
            "forms": self.forms,
            "degrade_reason": next(
                (r.get("degrade_reason") for r in self.results if r.get("degrade_reason")), ""
            ),
            "error": self.error,
            "trace_error": self.trace_error,
        }


# ── 交付目标解析（§支持多目标 + 同目标去重）────────────────────


def _target_from_source(reply_channel: str, source_ref: str) -> str:
    """由回程通道 + 来源标识推出目标串。

    ``source_ref`` 约定：``<目标标识>|<附加上下文>``（附加部分只是备注，不参与投递）。
    只有**可投递**的通道（feishu / flute）才产出目标 —— 来源标识可能只是身份
    （如 cron 的 job_id），把它当成目标会发到错误的地方，所以宁可不发、由调用方
    在执行时显式给出目标。
    """
    channel = (reply_channel or "none").strip().lower()
    ref = (source_ref or "").strip()
    if channel not in DELIVERABLE_CHANNELS or not ref:
        return ""
    ident = ref.split("|", 1)[0].strip()
    if not ident:
        return ""
    if ":" in ident:            # 已是完整目标串（如 cron 的 delivery_target）
        platform = ident.split(":", 1)[0].strip().lower()
        return ident if platform in DELIVERABLE_CHANNELS else ""
    return f"{channel}:{ident}"


def owner_target(assignee: str) -> str:
    """归属智能体的主频道（home channel）→ 目标串；未配置返回空串。"""
    owner = (assignee or "").strip()
    if not owner:
        return ""
    try:
        from ..cron.delivery import owner_home_target

        return owner_home_target(owner)
    except Exception as exc:  # noqa: BLE001 - 归属主频道不可解析 → 不算目标
        logger.debug("owner home target 解析失败 · owner=%s: %s", owner, exc)
        return ""


def resolve_targets(
    *,
    source_type: str = "",
    source_ref: str = "",
    reply_channel: str = "none",
    assignee: str = "",
    extra: Iterable[str] | None = None,
) -> list[str]:
    """``source_type`` + ``reply_channel`` + ``assignee`` → 目标列表。

    支持多目标（任务 owner + 外部需求提出者同时通知），同目标去重且保序。
    会话内来源（``reply_channel="none"``）不产生外部目标 —— 结果本来就在对话里。
    """
    out: list[str] = []
    for candidate in (
        _target_from_source(reply_channel, source_ref),
        owner_target(assignee),
    ):
        if candidate and candidate not in out:
            out.append(candidate)
    for item in (extra or []):
        target = str(item or "").strip()
        if target and target not in out:
            out.append(target)
    return out


# ── 交付记录（幂等 + 留痕）────────────────────────────────────


def _ensure_schema() -> None:
    flow_db.ensure_schema()
    conn = flow_db._connect()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS delivery_log (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            subject_type  TEXT NOT NULL DEFAULT '',
            subject_id    TEXT NOT NULL DEFAULT '',
            subject_title TEXT NOT NULL DEFAULT '',
            final_status  TEXT NOT NULL DEFAULT '',
            summary       TEXT NOT NULL DEFAULT '',
            detail        TEXT NOT NULL DEFAULT '',
            pointer       TEXT NOT NULL DEFAULT '',
            targets       TEXT NOT NULL DEFAULT '',
            forms         TEXT NOT NULL DEFAULT '',
            degrade       TEXT NOT NULL DEFAULT '',
            ok            INTEGER NOT NULL DEFAULT 0,
            error         TEXT NOT NULL DEFAULT '',
            dedup_key     TEXT NOT NULL DEFAULT '',
            created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );
        CREATE INDEX IF NOT EXISTS idx_dl_subject
            ON delivery_log(subject_type, subject_id, final_status);
        CREATE INDEX IF NOT EXISTS idx_dl_dedup ON delivery_log(dedup_key);
    """)
    conn.commit()
    conn.close()


def delivery_dedup_key(d: Delivery) -> str:
    """幂等键：同一 ``(subject_type, subject_id, final_status)`` 只交付一次。

    ``dedup_suffix``（#122）非空时追加在末尾（``…:a2`` 之类），用于 cron 按 attempt
    留痕 —— 默认空 ⇒ 键与历史逐字一致，不影响其他 subject 的幂等语义。
    """
    base = f"{d.subject_type}:{d.subject_id}:{normalize_status(d.final_status)}"
    suffix = (getattr(d, "dedup_suffix", "") or "").strip()
    return f"{base}:{suffix}" if suffix else base


def find_delivery(dedup_key: str) -> dict | None:
    """查已交付记录（幂等判定 + 联调验证用）。"""
    if not (dedup_key or "").strip():
        return None
    _ensure_schema()
    conn = flow_db._connect()
    row = conn.execute(
        "SELECT * FROM delivery_log WHERE dedup_key = ? ORDER BY id LIMIT 1",
        (dedup_key,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def list_deliveries(*, subject_id: str = "", limit: int = 50) -> list[dict]:
    """列出交付记录（按时间倒序）—— 审计「交付过什么」。"""
    _ensure_schema()
    conn = flow_db._connect()
    if subject_id:
        rows = conn.execute(
            "SELECT * FROM delivery_log WHERE subject_id = ? ORDER BY id DESC LIMIT ?",
            (subject_id, int(limit)),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM delivery_log ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _record(d: Delivery, out: DeliveryOutcome, *, dedup_key: str) -> None:
    _ensure_schema()
    conn = flow_db._connect()
    conn.execute(
        "INSERT INTO delivery_log (subject_type, subject_id, subject_title, final_status,"
        " summary, detail, pointer, targets, forms, degrade, ok, error, dedup_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            d.subject_type, d.subject_id, d.subject_title, out.final_status,
            d.summary, d.detail, d.pointer,
            ",".join(out.targets),
            ",".join(out.forms),
            "; ".join(r.get("degrade_reason", "") for r in out.results if r.get("degrade_reason")),
            1 if out.delivered else 0,
            out.error,
            dedup_key,
        ),
    )
    conn.commit()
    conn.close()


# ── 留痕边界（留痕是交付的**下游**，不是前置条件）────────────────

# 为什么需要这层：交付的作用是「让接收方知道有结果了」，留痕的作用是「事后可审计」。
# 审计失败必须不影响通知 —— 否则「写库打不开」这种环境问题会直接吞掉交付，
# 而交付恰恰是富形态不可用时的兜底手段，因果关系颠倒。
_TRACE_UNAVAILABLE = "交付留痕不可用（不影响交付本身）"


def _note_trace_error(out: DeliveryOutcome, exc: Exception) -> None:
    """记录留痕失败原因（可见、可拼接，不静默）。"""
    msg = f"{type(exc).__name__}: {exc}"[:300]
    out.trace_error = f"{out.trace_error}; {msg}".strip("; ") if out.trace_error else msg
    logger.warning("%s · delivery trace failed: %s", _TRACE_UNAVAILABLE, msg)


def find_delivery_safe(dedup_key: str, out: DeliveryOutcome) -> dict | None:
    """留痕不可读时按「未见记录」处理 —— **宁可重复投递，也不可漏投**。"""
    try:
        return find_delivery(dedup_key)
    except Exception as exc:  # noqa: BLE001 - 留痕不可用不得中断交付
        _note_trace_error(out, exc)
        return None


def record_delivery_safe(d: Delivery, out: DeliveryOutcome, *, dedup_key: str) -> None:
    """写交付记录；失败只影响留痕（原因写进 ``out.trace_error``）。"""
    try:
        _record(d, out, dedup_key=dedup_key)
    except Exception as exc:  # noqa: BLE001 - 留痕失败不得中断交付
        _note_trace_error(out, exc)


# ── 渲染 ─────────────────────────────────────────────────────


def delivery_title(d: Delivery, status: str) -> str:
    if d.title:
        return d.title
    icon = _STATUS_ICON.get(status, "🔔")
    subject = f"{d.subject_type} {d.subject_id}".strip()
    return f"{icon} 终态交付 · Delivery — {subject}"


def delivery_body(d: Delivery, status: str) -> str:
    lines = [
        f"主体 · Subject: `{d.subject_type}` {d.subject_id}"
        + (f" · {d.subject_title}" if d.subject_title else ""),
        f"状态 · final_status: `{status}`",
    ]
    if d.summary:
        lines += ["", d.summary]
    if d.detail:
        lines += ["", "详情 · Detail:", d.detail]
    if d.pointer:
        lines += ["", f"查详情 · Pointer: {d.pointer}"]
    lines += ["", "（状态是字段 · status is a field —— 同一条交付路径承担全部结果状态）"]
    return "\n".join(lines)


# ── 唯一入口 ─────────────────────────────────────────────────


async def deliver(
    d: Delivery,
    *,
    channel: ChannelDelivery | None = None,
) -> DeliveryOutcome:
    """**唯一的**终态交付入口。

    内部负责：解析目标通道 → 渲染形态（不可用则降级留痕）→ 幂等 → 审计。
    调用方**不要**自己发消息通知终态 —— 只有一条路，就不会漏。
    """
    status = normalize_status(d.final_status)
    d.final_status = status
    out = DeliveryOutcome(final_status=status)

    if not (d.subject_id or "").strip():
        out.error = "缺少交付主体 id · missing subject_id"
        logger.warning("终端交付缺少主体 id · deliver without subject_id: %s", d)
        return out

    targets = list(d.targets) or resolve_targets(
        source_type=d.source_type, source_ref=d.source_ref,
        reply_channel=d.reply_channel, assignee=d.assignee,
    )
    # 同目标去重且保序
    deduped: list[str] = []
    for t in targets:
        t = str(t or "").strip()
        if t and t not in deduped:
            deduped.append(t)
    out.targets = deduped

    key = delivery_dedup_key(d)
    if find_delivery_safe(key, out) is not None:
        out.duplicate = True
        out.results = [{"skipped": "duplicate", "dedup_key": key}]
        logger.info("终态重复触发，跳过交付 · duplicate terminal delivery skipped: %s", key)
        return out

    if not deduped:
        # 无外部目标（如 agent-tool 会话内来源）：不视为失败，但要留痕说明
        out.error = "无外部投递目标（会话内来源）· no external target"
        record_delivery_safe(d, out, dedup_key=key)
        return out

    sender = channel or ChannelDelivery()
    title = delivery_title(d, status)
    body = delivery_body(d, status)
    fields = {
        "主体 · Subject": f"{d.subject_type} {d.subject_id}",
        "状态 · Status": status,
        "时间 · Time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    fields.update(d.fields or {})

    ok_any = False
    for target in deduped:
        # 话题锚点只对锚点所属会话有效；其他目标照常发，避免回复到错误会话
        reply_to = ""
        if d.reply_to and d.reply_chat and parse_target(target)[1] == d.reply_chat:
            reply_to = d.reply_to
        res = await sender.deliver(
            target, title=title, markdown=body, fields=fields, status=status,
            form=d.form, reply_to=reply_to,
            **({"owner": d.owner} if d.owner else {}),
            **({"idempotency_key": d.idempotency_key} if d.idempotency_key else {}),
        )
        entry = res.as_dict()
        entry["target"] = target
        out.results.append(entry)
        ok_any = ok_any or bool(res.ok)
        if res.degrade_reason:
            logger.info("终态交付降级留痕 · degrade: target=%s reason=%s", target, res.degrade_reason)

    out.delivered = ok_any
    if not ok_any:
        out.error = "; ".join(r.get("error", "") for r in out.results if r.get("error"))[:300]
    record_delivery_safe(d, out, dedup_key=key)
    return out


# ── 便捷构造（供既有终态位置迁移使用）─────────────────────────


def story_delivery(
    story: Any,
    *,
    final_status: str,
    summary: str = "",
    detail: str = "",
    pointer: str = "",
    extra_targets: Iterable[str] | None = None,
    form: Any = None,
    reply_to: str = "",
    reply_chat: str = "",
) -> Delivery:
    """由 Story 的来源与回程信息构造交付（任务 owner + 外部提出者）。

    ``form`` 是已完成语义化的富形态意图（生命周期卡）；``reply_to`` /
    ``reply_chat`` 指定话题锚点及其所属会话。
    """
    return Delivery(
        subject_type=SUBJECT_STORY,
        subject_id=getattr(story, "id", "") or str(story),
        subject_title=getattr(story, "title", ""),
        final_status=final_status,
        summary=summary,
        detail=detail,
        pointer=pointer or f"story(action='view', story_id={getattr(story, 'id', '')})",
        source_type=getattr(story, "source_type", "") or "",
        source_ref=getattr(story, "source_ref", "") or "",
        reply_channel=getattr(story, "reply_channel", "none") or "none",
        assignee=getattr(story, "assignee", "") or "",
        targets=list(extra_targets or []),
        form=form,
        reply_to=reply_to,
        reply_chat=reply_chat,
    )


def flow_pending_delivery(
    story: Any,
    candidates: Iterable[str],
    *,
    asker: str = "",
    target: str = "",
) -> Delivery:
    """「等待 flow 选择」这个**状态本身**也要能交付出去（否则就是卡住但不说）。

    内容 = 请求输入（``final_status="blocked"``）：我需要你在候选中选一个。
    """
    names = [c for c in candidates if c]
    detail = "\n".join(f"- `{n}`" for n in names)
    return Delivery(
        subject_type=SUBJECT_STORY,
        subject_id=getattr(story, "id", "") or str(story),
        subject_title=getattr(story, "title", ""),
        final_status=STATUS_BLOCKED,
        summary="这条需求命中了多个已知流程，需要人类选定一个（框架不猜）· "
                "Multiple known flows matched — human must choose",
        detail=detail,
        pointer=f"story(action='view', story_id={getattr(story, 'id', '')})",
        source_type=getattr(story, "source_type", "") or "",
        source_ref=getattr(story, "source_ref", "") or "",
        reply_channel=getattr(story, "reply_channel", "none") or "none",
        assignee=getattr(story, "assignee", "") or "",
        targets=[target] if target else [],
        fields={"待选项 · Candidates": ", ".join(names), "询问者 · Asked by": asker or "-"},
    )


def make_deliverer(channel: ChannelDelivery | None = None) -> Callable[[Delivery], Any]:
    """生成 ``deliver`` 的偏应用（调用方注入用，避免各处再持一个通道实例）。"""

    async def _deliver(d: Delivery) -> DeliveryOutcome:
        return await deliver(d, channel=channel)

    return _deliver
