"""B 类审批（人类决策）· Class-B approval — 持久对象 + 事件 + 游标 + knock.

判据（一句话）· Criterion (one line): **这件事能不能等。**
  - **不能等**（秒级 / 危险动作）→ **A 类 · 工具审批** = ``approval/engine.py``
    （同步挂起 + ``APPROVAL_TTL_SECONDS = 600``；见 ``tools/story_delete.py`` /
    ``tools/cron_tool.py`` / ``security/self_guard.py``）
  - **能等**（小时 / 天级 / 人类决策）→ **B 类 · 本模块**
    （持久对象落 Story + 事件；**异步不阻塞**；TTL = ``PHASE_APPROVAL_TTL_SECONDS`` = 72h）

⚠️ **A/B 完全解耦**：B 类 TTL **不** import 那三处 600 秒常量，也**不**共用
``approval_requests`` 表 —— 物理分表（``issue_phase_approvals`` 落在 **flow.db**，
随 Story ``ON DELETE CASCADE`` 一起清）。

设计依据 · Design:
  设计文档「本体身份与号数」§五 · §六 + 决策记录 v2.2
  设计文档「审批与分身衔接」§四 · §五

三层职责（互不替代）· Three layers:
  ① **依据** · Story 持久对象（``issue_phase_approvals``）→ 任务的身份在脉络上，不在具现上
  ② **传递** · 共享记忆信号（``memory/shared.py`` 游标未读）→ 保证**不丢**，不要求在线
  ③ **激活** · ``knock`` 信号 → 保证**被处理**（**加速，不是通路** —— 通路是游标）

⚠️ 防丢底线 · No-loss invariant:
  **knock 丢了、信号也丢了，持久对象仍必须能读出 approved** —— 恢复**不依赖唤醒成功**。
  「唤醒失败不该导致任务丢失。如果丢了，说明通路错了，不是唤醒错了。」（设计文档 A.4 ②）
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional

from . import db as _flow_db

logger = logging.getLogger(__name__)

# ── B 类 TTL · Class-B TTL ───────────────────────────────────────────
# 人类决策节奏（设计文档 §七 待拍板 2：建议 72 小时，已拍板采纳）。
# 🔴 与工具审批的 APPROVAL_TTL_SECONDS = 600 是**两个正交的常量**，
#    禁止合并、禁止互相 import —— 寿命不匹配正是本次断点的成因（错配 1）。
PHASE_APPROVAL_TTL_SECONDS: int = 72 * 60 * 60  # 259200

# ── 状态机 · State machine ───────────────────────────────────────────
# pending → approved / rejected / expired（终态不可再迁移）
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"
VALID_STATUSES: tuple[str, ...] = (STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED, STATUS_EXPIRED)

# ── 决策 · Decisions ─────────────────────────────────────────────────
DECISION_APPROVE = "approve"
DECISION_REJECT = "reject"
VALID_DECISIONS: tuple[str, ...] = (DECISION_APPROVE, DECISION_REJECT)

# ── 动作类型 · Action types ──────────────────────────────────────────
ACTION_PHASE_GATE = "phase.gate"  # 阶段放行（Phase 2/3 待人类批准）

# 阶段态标记（写进 flow_phases.status）· Phase status marker
PHASE_STATUS_AWAITING = "awaiting_approval"

# 信号谓词 · Signal predicates（写进 shared_memories.predicate）
PREDICATE_APPROVAL_REQUEST = "approval_request"
PREDICATE_APPROVAL_DECIDED = "approval_decided"
PREDICATE_KNOCK = "knock"


# ── 数据类 · Data class ──────────────────────────────────────────────

@dataclass
class PhaseApproval:
    """B 类审批对象（落 Story）· Class-B approval object (persisted on the Story).

    字段对齐设计文档 §五 ①：``{story_id, phase, action, requested_by, requested_at,
    status, decided_by, decided_at, ttl, payload}``，另加本机制落地所需的
    传递/恢复字段（``target_agent`` / ``resume_agent`` / ``consumed_by`` / ``consumed_at``）。
    """

    approval_id: str
    story_id: str
    phase: str = ""
    action: str = ACTION_PHASE_GATE
    requested_by: str = ""
    requested_at: str = ""
    status: str = STATUS_PENDING
    decided_by: str = ""
    decided_at: str = ""
    ttl: int = PHASE_APPROVAL_TTL_SECONDS
    payload: str = ""              # JSON string
    target_agent: str = ""         # 应决策方 · who should decide (传递方向)
    resume_agent: str = ""         # 分身所属 agent · who resumes (knock 方向)
    consumed_by: str = ""
    consumed_at: str = ""

    # ── 状态判定 · State checks ──
    def is_pending(self) -> bool:
        return self.status == STATUS_PENDING

    def approved(self) -> bool:
        return self.status == STATUS_APPROVED

    def rejected(self) -> bool:
        return self.status == STATUS_REJECTED

    def expired(self) -> bool:
        return self.status == STATUS_EXPIRED

    def consumed(self) -> bool:
        return bool(self.consumed_at)

    def payload_dict(self) -> dict:
        """解析 payload JSON · Parse payload JSON (never raises)."""
        if not self.payload:
            return {}
        try:
            return json.loads(self.payload)
        except (json.JSONDecodeError, TypeError):
            return {}

    def expires_at(self) -> str:
        """到期时间（本地时间字符串）· Expiry timestamp (local time string)."""
        try:
            start = datetime.strptime(self.requested_at, "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            return ""
        return (start + timedelta(seconds=int(self.ttl))).strftime("%Y-%m-%d %H:%M:%S")

    def to_dict(self) -> dict:
        """序列化（工具返回 / 调试用）· Serialize for tool return / debugging."""
        return {
            "approval_id": self.approval_id,
            "story_id": self.story_id,
            "phase": self.phase,
            "action": self.action,
            "requested_by": self.requested_by,
            "requested_at": self.requested_at,
            "status": self.status,
            "decided_by": self.decided_by,
            "decided_at": self.decided_at,
            "ttl": self.ttl,
            "payload": self.payload_dict(),
            "target_agent": self.target_agent,
            "resume_agent": self.resume_agent,
            "consumed_by": self.consumed_by,
            "consumed_at": self.consumed_at,
        }


# ── 连接 · Connection ────────────────────────────────────────────────

def _now() -> str:
    """本地时间字符串（与 SQLite datetime('now','localtime') 同口径）."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _connect() -> sqlite3.Connection:
    """打开 flow.db（运行时读 ``flow.db.DB_PATH`` → 测试 monkeypatch 即生效）."""
    conn = sqlite3.connect(_flow_db.DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _ensure_schema() -> None:
    """确保 Story 库（含 issue_phase_approvals）就绪."""
    try:
        _flow_db.ensure_schema()
    except Exception as exc:  # noqa: BLE001 - schema 失败不静默：调用方据此报错
        logger.warning("phase_approval: ensure_schema failed: %s", exc)


def _memory_db_path() -> str:
    """共享记忆库路径（延迟 import，测试可 monkeypatch paths/env）."""
    from ..paths import get_memory_db_path

    return get_memory_db_path()


def _row_to_approval(row: sqlite3.Row) -> PhaseApproval:
    keys = row.keys()

    def col(name: str, default: Any = "") -> Any:
        return row[name] if name in keys else default

    return PhaseApproval(
        approval_id=row["approval_id"],
        story_id=row["issue_id"],
        phase=col("phase"),
        action=col("action", ACTION_PHASE_GATE),
        requested_by=col("requested_by"),
        requested_at=col("requested_at"),
        status=col("status", STATUS_PENDING),
        decided_by=col("decided_by"),
        decided_at=col("decided_at"),
        ttl=col("ttl", PHASE_APPROVAL_TTL_SECONDS) or PHASE_APPROVAL_TTL_SECONDS,
        payload=col("payload"),
        target_agent=col("target_agent"),
        resume_agent=col("resume_agent"),
        consumed_by=col("consumed_by"),
        consumed_at=col("consumed_at"),
    )


# ── ① 审批对象化落库 · Persist approval object ────────────────────────

def request_phase_approval(
    story_id: str,
    phase: str = "",
    *,
    action: str = ACTION_PHASE_GATE,
    requested_by: str = "",
    target_agent: str = "",
    resume_agent: str = "",
    reason: str = "",
    payload: dict | None = None,
    ttl: int = PHASE_APPROVAL_TTL_SECONDS,
    emit: bool = True,
) -> PhaseApproval:
    """登记一条 pending 审批（**不阻塞**）· Register a pending approval (non-blocking).

    流程（设计文档 §六 第 1-3 步）· Flow:
      1. 落库 pending（持久对象 → Story）
      2. 阶段标 ``awaiting_approval``
      3. 写共享记忆信号给应决策方（传递）
      4. **返回**（本轮结束、释放会话 —— 这里没有 ``event.wait``，挂起 = 一条记录）

    幂等 · Idempotent: 同一 (issue_id, phase, action) 已有 pending → 直接返回原记录
    （沿用 ``cron_tool`` 的 ``has_pending`` 先查后动思路，不重复申请）。

    Args:
        issue_id: Story ID（任务的身份在脉络上）
        phase: Phase ID 或阶段标题
        action: 动作类型（默认 ``phase.gate`` 阶段放行）
        requested_by: 发起方（会话 / 分身标识，如 ``agent:muyangren``）
        target_agent: 应决策方（信号 target，空 = 广播 team）
        resume_agent: 分身所属 agent（批准后 knock 的目标）
        reason: 人类可读的申请理由
        payload: 业务上下文（审批通过后恢复执行所需的一切）
        ttl: B 类 TTL 秒（默认 72h，与 A 类 600s 解耦）
        emit: 是否发信号（测试可关）

    Returns:
        PhaseApproval（status=pending）
    """
    _ensure_schema()
    expire_stale_approvals()  # TTL 惰性清扫：过期的 pending 不参与「已有 pending」判定

    if ttl <= 0:
        raise ValueError(f"ttl must be positive, got {ttl!r}")

    story_id = (story_id or "").strip()
    if not story_id:
        raise ValueError("story_id is required")

    existing = _find_pending(story_id, phase, action)
    if existing is not None:
        return existing

    approval_id = f"pha-{uuid.uuid4().hex[:8]}"
    now = _now()
    body = dict(payload or {})
    if reason:
        body.setdefault("reason", reason)

    conn = _connect()
    try:
        conn.execute(
            "INSERT INTO issue_phase_approvals "
            "(approval_id, issue_id, phase, action, requested_by, requested_at, status, "
            " ttl, payload, target_agent, resume_agent) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                approval_id, story_id, (phase or "").strip(), action, requested_by, now,
                STATUS_PENDING, int(ttl),
                json.dumps(body, ensure_ascii=False) if body else "",
                target_agent or "", resume_agent or "",
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM issue_phase_approvals WHERE approval_id = ?", (approval_id,)
        ).fetchone()
    finally:
        conn.close()

    approval = _row_to_approval(row)

    # ② 阶段标 awaiting_approval（挂起 = 一条记录，不是一个活着的进程）
    _mark_phase_awaiting_approval(story_id, phase)

    # ③ 传递 · 共享记忆信号（游标未读 → 下次运行自然读到）
    if emit:
        _emit_signal(
            approval,
            predicate=PREDICATE_APPROVAL_REQUEST,
            summary=_t("approval.b_request_signal", story_id=story_id,
                       phase=phase or "-", reason=reason or _t("approval.unspecified")),
            target_agent=target_agent,
        )

    logger.info(
        "Class-B approval requested: %s story=%s phase=%s target=%s ttl=%ss",
        approval_id, story_id, phase, target_agent or "(broadcast)", ttl,
    )
    return approval


def _find_pending(story_id: str, phase: str, action: str) -> PhaseApproval | None:
    """已存在的同 (story, phase, action) pending 审批（防重复申请）."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM issue_phase_approvals "
            "WHERE issue_id = ? AND phase = ? AND action = ? AND status = 'pending' "
            "ORDER BY requested_at LIMIT 1",
            (story_id, (phase or "").strip(), action),
        ).fetchone()
    finally:
        conn.close()
    return _row_to_approval(row) if row else None


def _mark_phase_awaiting_approval(story_id: str, phase: str) -> None:
    """把阶段标记为 ``awaiting_approval``（已完成阶段不降级）."""
    phase = (phase or "").strip()
    if not phase:
        return
    conn = _connect()
    try:
        conn.execute(
            "UPDATE flow_phases SET status = ? "
            "WHERE issue_id = ? AND (id = ? OR title = ?) AND status != 'done'",
            (PHASE_STATUS_AWAITING, story_id, phase, phase),
        )
        conn.commit()
    except sqlite3.Error as exc:  # 阶段不存在 / 表缺失 → 审批对象仍有效
        logger.debug("mark awaiting_approval skipped: %s", exc)
    finally:
        conn.close()


def _release_phase(story_id: str, phase: str) -> None:
    """解除 ``awaiting_approval``：阶段回到 ``in_progress``（恢复执行现场）."""
    phase = (phase or "").strip()
    if not phase:
        return
    conn = _connect()
    try:
        conn.execute(
            "UPDATE flow_phases SET status = 'in_progress' "
            "WHERE issue_id = ? AND (id = ? OR title = ?) AND status = ?",
            (story_id, phase, phase, PHASE_STATUS_AWAITING),
        )
        conn.commit()
    except sqlite3.Error as exc:
        logger.debug("release phase skipped: %s", exc)
    finally:
        conn.close()


# ── ④ 决策（批复是一等事件）· Decision ────────────────────────────────

def decide_phase_approval(
    approval_id: str,
    decision: str,
    decided_by: str = "",
    *,
    emit: bool = True,
) -> PhaseApproval | None:
    """决策一条 pending 审批 · Decide a pending approval.

    人类**批准的是动作的授权**，不是给分身发指令 —— 决策以**状态**流回执行现场
    （设计文档 决策记录 ⑤）。批准后：
      1. 写 decided approval（持久）
      2. 写 decided 共享记忆信号（通路 · 游标能读到）
      3. 写 ``knock``（加速 · target = 分身所属 agent）—— **knock 丢了也不影响恢复**

    Returns:
        更新后的记录；不在 pending（不存在 / 已决策）→ ``None``。
    """
    if decision not in VALID_DECISIONS:
        raise ValueError(f"invalid decision: {decision!r} (valid: {VALID_DECISIONS})")

    _ensure_schema()
    new_status = STATUS_APPROVED if decision == DECISION_APPROVE else STATUS_REJECTED
    now = _now()

    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE issue_phase_approvals SET status = ?, decided_by = ?, decided_at = ? "
            "WHERE approval_id = ? AND status = 'pending'",
            (new_status, decided_by or "", now, approval_id),
        )
        conn.commit()
        changed = cur.rowcount > 0
        row = conn.execute(
            "SELECT * FROM issue_phase_approvals WHERE approval_id = ?", (approval_id,)
        ).fetchone()
    finally:
        conn.close()

    if not changed or row is None:
        return None  # 已被决策 / 不存在 —— 不覆盖既有状态（幂等）

    approval = _row_to_approval(row)

    # 解除 awaiting_approval：阶段回到执行现场（批准 → 继续；拒绝 → 修正后重试）
    _release_phase(approval.story_id, approval.phase)

    if emit:
        # 通路 · 游标信号（决定「不丢」）
        _emit_signal(
            approval,
            predicate=PREDICATE_APPROVAL_DECIDED,
            summary=_t("approval.b_decided_signal", status=approval.status,
                       story_id=approval.story_id, phase=approval.phase or "-",
                       approval_id=approval.approval_id),
            target_agent=approval.resume_agent,
        )
        # 加速 · knock（决定「被处理」；丢了不影响恢复）
        _emit_knock(approval)

    logger.info(
        "Class-B approval decided: %s story=%s phase=%s → %s by %s",
        approval_id, approval.story_id, approval.phase, approval.status, decided_by or "(unknown)",
    )
    return approval


def expire_stale_approvals() -> list[str]:
    """把超 TTL 的 pending 置 ``expired``（fail-closed，不静默）.

    到期时间 = ``requested_at + ttl`` 秒（**逐条 TTL**，与 A 类 600s 无关）。
    同时解除阶段 ``awaiting_approval``（避免阶段永久卡在等待态）。

    ⚠️ **谁调用它 · Lazy sweep**: 没有常驻调度器 —— 三个入口
    （``request_phase_approval`` / ``resumable_approvals`` / ``list_phase_approvals``）
    每次触碰先清扫。理由：**TTL 必须被强制执行，而不是只写在表里**。
    写死一个 72h 常量却永不触发，就是本卡要修的那种「声明与事实不符」；
    同时也不为此新造调度通路（只在已有入口上顺手清）。

    Returns:
        被置为 expired 的 approval_id 列表。
    """
    _ensure_schema()
    now = _now()
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT approval_id, issue_id, phase FROM issue_phase_approvals "
            "WHERE status = 'pending' "
            "AND datetime(requested_at, '+' || ttl || ' seconds') <= datetime('now','localtime')"
        ).fetchall()
        expired_ids = [r["approval_id"] for r in rows]
        if expired_ids:
            conn.execute(
                "UPDATE issue_phase_approvals SET status = ?, decided_by = 'ttl:expired', "
                "decided_at = ? WHERE status = 'pending' "
                "AND datetime(requested_at, '+' || ttl || ' seconds') <= datetime('now','localtime')",
                (STATUS_EXPIRED, now),
            )
            conn.commit()
    finally:
        conn.close()

    for r in rows:
        _release_phase(r["issue_id"], r["phase"])
        logger.info("Class-B approval expired: %s (story=%s)", r["approval_id"], r["issue_id"])
    return expired_ids


# ── ⑤ 恢复 + 幂等 · Resume + idempotency ─────────────────────────────

def resumable_approvals(
    agent: str = "",
    *,
    limit: int = 20,
) -> list[PhaseApproval]:
    """已批准且未消费的审批（→ 恢复执行）· Approved-and-unconsumed approvals.

    **这是「通路」的兜底查询**：直接读 flow.db 的持久对象，
    因此 **knock 丢了、信号丢了，这里仍读得到 approved**（防丢底线）。

    ``agent`` 为空 = 任何具现都能续（「任务在 Story 上，任何具现都能续」）。
    非空 = ``resume_agent`` 命中或为空的记录（广播型）。
    """
    _ensure_schema()
    expire_stale_approvals()  # TTL 惰性清扫：超时未决策的不该再挂在等待态
    conn = _connect()
    try:
        if agent:
            rows = conn.execute(
                "SELECT * FROM issue_phase_approvals "
                "WHERE status = 'approved' AND consumed_at IS NULL "
                "AND (resume_agent = ? OR resume_agent = '') "
                "ORDER BY decided_at, requested_at LIMIT ?",
                (agent, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM issue_phase_approvals "
                "WHERE status = 'approved' AND consumed_at IS NULL "
                "ORDER BY decided_at, requested_at LIMIT ?",
                (int(limit),),
            ).fetchall()
    finally:
        conn.close()
    return [_row_to_approval(r) for r in rows]


def consume_phase_approval(approval_id: str, consumed_by: str = "") -> PhaseApproval | None:
    """消费一条已批准的审批（**同一 approval 只消费一次**）· Consume once.

    幂等靠单条带条件的 UPDATE（``status='approved' AND consumed_at IS NULL``）
    —— 并发下只有一个调用者拿到 rowcount=1，其余返回 ``None``（不会重复施工）。

    Returns:
        消费成功的记录（含 payload，供恢复执行）；已被消费 / 未批准 → ``None``。
    """
    _ensure_schema()
    now = _now()
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE issue_phase_approvals SET consumed_by = ?, consumed_at = ? "
            "WHERE approval_id = ? AND status = 'approved' AND consumed_at IS NULL",
            (consumed_by or "", now, approval_id),
        )
        conn.commit()
        if cur.rowcount <= 0:
            return None
        row = conn.execute(
            "SELECT * FROM issue_phase_approvals WHERE approval_id = ?", (approval_id,)
        ).fetchone()
    finally:
        conn.close()

    approval = _row_to_approval(row)
    logger.info(
        "Class-B approval consumed: %s story=%s by %s",
        approval_id, approval.story_id, consumed_by or "(unknown)",
    )
    return approval


# ── 查询 · Queries ───────────────────────────────────────────────────

def get_phase_approval(approval_id: str) -> PhaseApproval | None:
    """按 ID 查询 · Get by approval id."""
    _ensure_schema()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM issue_phase_approvals WHERE approval_id = ?", (approval_id,)
        ).fetchone()
    finally:
        conn.close()
    return _row_to_approval(row) if row else None


def list_phase_approvals(
    *,
    story_id: str = "",
    status: str = "",
    limit: int = 50,
) -> list[PhaseApproval]:
    """列出审批记录 · List approval records (optionally filtered)."""
    _ensure_schema()
    expire_stale_approvals()  # TTL 惰性清扫：列表要显示事实状态，不显示僵尸 pending
    clauses: list[str] = []
    params: list[Any] = []
    if story_id:
        clauses.append("issue_id = ?")
        params.append(story_id)
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = _connect()
    try:
        rows = conn.execute(
            f"SELECT * FROM issue_phase_approvals {where} "
            "ORDER BY requested_at DESC, rowid DESC LIMIT ?",
            params + [int(limit)],
        ).fetchall()
    finally:
        conn.close()
    return [_row_to_approval(r) for r in rows]


# ── ②/③ 传递与激活 · Delivery & activation ───────────────────────────

def _emit_signal(
    approval: PhaseApproval,
    *,
    predicate: str,
    summary: str,
    target_agent: str,
) -> str | None:
    """写共享记忆信号（游标未读通路）· Write a shared-memory signal.

    **复用现成机制、不新造通路**：``scope='agent:<target>'``（空 → ``team`` 广播），
    由 ``context/builder.py::_inject_shared_signals`` 在下一轮自动注入
    「📨 共享记忆（新信号）」。

    写失败只记日志：信号是通知层，**持久对象才是依据**（防丢底线不靠它）。
    """
    scope = f"agent:{target_agent}" if target_agent else "team"
    source = approval.requested_by or approval.resume_agent or "framework"
    body = json.dumps(
        {
            "type": predicate,
            "approval_id": approval.approval_id,
            "story_id": approval.story_id,
            "phase": approval.phase,
            "action": approval.action,
            "status": approval.status,
            "ttl": approval.ttl,
            "reason": approval.payload_dict().get("reason", ""),
        },
        ensure_ascii=False,
    )
    try:
        from ..memory.shared import DuplicateError, SharedMemoryManager

        mgr = SharedMemoryManager(_memory_db_path())
        try:
            return mgr.write(
                scope=scope,
                predicate=predicate,
                object=f"{summary} | {body}",
                source_agent=source,
            )
        except DuplicateError:
            return None  # 同一条信号已写过 → 幂等跳过
    except Exception as exc:  # noqa: BLE001 - 通知失败不阻断审批对象
        logger.warning("phase_approval signal write failed (%s): %s", predicate, exc)
        return None


def _emit_knock(approval: PhaseApproval) -> None:
    """写 knock 信号（激活 · 加速）· Write a knock signal (activation, acceleration only).

    ⚠️ **knock 是加速，不是通路** —— 通路是游标（``PREDICATE_APPROVAL_DECIDED`` 信号 /
    ``issue_phase_approvals`` 持久对象）。这里失败**只记日志**。
    """
    target = approval.resume_agent or approval.target_agent
    if not target:
        logger.debug("knock skipped: no resume agent for %s", approval.approval_id)
        return
    try:
        from ..memory.shared import DuplicateError, SharedMemoryManager

        mgr = SharedMemoryManager(_memory_db_path())
        try:
            mgr.write(
                scope=f"agent:{target}",
                predicate=PREDICATE_KNOCK,
                object=json.dumps(
                    {
                        "type": "knock",
                        "from_agent": approval.requested_by or "framework",
                        "event": "approval_decided",
                        "approval_id": approval.approval_id,
                        "story_id": approval.story_id,
                        "phase": approval.phase,
                        "status": approval.status,
                        "reason": _t(
                            "approval.b_knock_reason",
                            story_id=approval.story_id,
                            phase=approval.phase or "-",
                        ),
                    },
                    ensure_ascii=False,
                ),
                source_agent=approval.requested_by or "framework",
            )
        except DuplicateError:
            pass
    except Exception as exc:  # noqa: BLE001 - knock 失败不影响恢复（通路=游标）
        logger.warning("phase_approval knock write failed: %s", exc)


# ── i18n · 复用既有 LocaleManager（不硬编码双语）─────────────────────

_locales = None  # type: ignore  # 默认 env SHEPHERD_LANGUAGE；Gateway 用 set_locale 对齐


def set_locale(lang: str) -> None:
    """设置语言 · Set locale (Gateway 调用，与 reporter locale 对齐)."""
    global _locales
    from ..locales import LocaleManager

    _locales = LocaleManager(lang)


def _t(key: str, **kwargs: Any) -> str:
    """取本地化文案（失败回退 key，绝不因 i18n 阻断审批）."""
    global _locales
    try:
        if _locales is None:
            from ..locales import LocaleManager

            _locales = LocaleManager()
        return _locales.t(key, **kwargs)
    except Exception:  # noqa: BLE001
        return key
