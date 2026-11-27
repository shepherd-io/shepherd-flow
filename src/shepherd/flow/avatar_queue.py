"""C3 · 分身持久队列与活性 · Persistent avatar queue + liveness (reuse ``knock``).

依据 · Design:
  ``设计文档「本体身份与号数」``
  —— 附录 C.2（超限行为 = **持久队列 + 结束即提升**）+ C.3 ④
  ``设计文档「批处理规模拆分」``
  —— §三 C → C1 / C2 / C3（本模块 = **C3**：③ 持久队列 + ④ 活性）

C3 四件事（只此四件）· Scope C3:
  ① **持久队列** —— 落 flow.db（**不能只在内存**，否则重启丢队列 = 同一个病）+
     **FIFO 顺序**（``id`` 递增：先来先提升）+ 状态机
     ``waiting`` / ``promoted`` / ``cancelled``
  ② **活性** —— 「**一个分身结束 → 立即拉起队列头**」：
     分身结束（正常完成 / 挂起 / 失败回收）都是「额度释放」事件 → 触发提升
  ③ **幂等** —— 同一队列项**只能被提升一次**（带条件 ``UPDATE`` 看 ``rowcount``，
     与审批卡 ``consume_phase_approval`` 同款做法）
  ④ **激活复用现成 ``knock`` 原语** —— ``SIGNAL_KNOCK``（``perception/signals.py``），
     ``scope=agent:<agent>, predicate="knock"``（与 ``tools/story_phase.py`` /
     ``flow/phase_approval.py`` 同一原语）—— **不新造原语**

🔴 为什么「结束即提升」是硬规则，不是优化（附录 C.2 · 别让后人删）:

  > **一个分身结束 → 必须立即拉起队列头。**
  > 否则排队任务会**永久饿死** —— 而「**排了队却永远不执行**」**比直接拒绝更糟：
  > 它看起来像在工作。**

  上限引入了新的故障模式：**饿死（starvation）**。三种超限行为只有一种是安全的：
  硬拒绝 → 丢任务；回收最老的 → 打断正在做的工作；**排队等空槽 → 唯一安全**，
  但**必须配这条活性规则**。

🔴 与审批卡同一条原则：**结束事件是「通知层」，队列本身才是「依据」**

  > ``knock`` 是**加速**，不是**通路** ——
  > 即使提升事件丢失（进程重启 / knock 丢失），队列项也**必须仍在**，
  > 下次从**任一入口**进来时**仍能被提升**。

  因此本模块：
    - 队列项**落库**（``flow.db.avatar_queue``）—— 重启不丢（防丢底线）
    - ``promote_next()`` 可被**任何入口**调用（事件入口之外还有兜底入口）
    - ``_emit_knock()`` **fail-open**：写失败只记日志，绝不阻断提升
      （与 ``phase_approval._emit_knock`` 同款：激活失败 ≠ 状态没走到）

⚠️ C3 **不做**的事（边界 · Out of scope）:
  - **额度判断逻辑**（每本体上限 / 全局上限 / 挂起不占额度）→ C2（``flow/avatar.py``），
    本模块**只调用、不重写**；``AvatarLimits`` / ``QuotaDecision`` / ``queue_entry``
    载荷全部复用 C2 现成接口
  - 审批挂起路径（``core/loop.py``）→ A 系列已落地，**勿动**
  - 只读展示（本体看自己分身）→ 未来扩展

复用既有基础（不另起一套）· Reuse, don't reinvent:
  - 落库：**flow.db**，``flow/db.py::ensure_schema()`` 幂等自愈（与 B 类审批同先例）
  - 载荷：C2 ``QuotaDecision.queue_entry``（``{kind, agent, number, story_id, session_id,
    scope, flute_conv_id, deferred_reason, requested_at}``）→ 本模块**原样入库**
  - 提升动作：C2 ``acquire`` / ``suspend`` / ``resume``（复算额度，绝不绕过）
  - 激活：``memory/shared.py`` 共享记忆 + ``SIGNAL_KNOCK``
  - 幂等：带条件 ``UPDATE`` + ``rowcount``（``phase_approval.consume_phase_approval`` 同款）

Design: docs/design/session-and-memory.md
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from ..perception.signals import SIGNAL_KNOCK
from . import avatar as _avatar
from . import db as _flow_db

logger = logging.getLogger(__name__)

# ── 状态机 · Queue state machine ─────────────────────────────────────

# waiting   —— 在队列里等空槽（**唯一的非终态**）
# promoted  —— 已被提升（拉起过一次；同一项只能走到这里一次）
# cancelled —— 已取消（人类 / 调用方明确放弃 —— 第三个状态，不是「拒绝」）
QUEUE_WAITING = "waiting"
QUEUE_PROMOTED = "promoted"
QUEUE_CANCELLED = "cancelled"
VALID_QUEUE_STATES: tuple[str, ...] = (QUEUE_WAITING, QUEUE_PROMOTED, QUEUE_CANCELLED)
# 终态：不可再迁移（提升 / 取消都是「尘埃落定」）
TERMINAL_QUEUE_STATES: tuple[str, ...] = (QUEUE_PROMOTED, QUEUE_CANCELLED)

# ── 结束方式 · End modes（都是「额度释放」事件）──────────────────────

MODE_RELEASE = "release"   # 正常完成 / 失败回收（记「止」）
MODE_SUSPEND = "suspend"   # 挂起（挂起不占活跃额度 → 同样释放额度）
VALID_END_MODES: tuple[str, ...] = (MODE_RELEASE, MODE_SUSPEND)

# ── 载荷 kind · 复用 C2 常量（不另起一套）────────────────────────────

QUEUE_KINDS: tuple[str, ...] = (
    _avatar.QUEUE_KIND_ACQUIRE,
    _avatar.QUEUE_KIND_SUSPEND,
    _avatar.QUEUE_KIND_RESUME,
)

# 提升动作的调用方标记（写进 promoted_by，供只读展示指认「谁拉起的」）
PROMOTED_BY_FRAMEWORK = "framework"

# i18n 键（缺失即回退键名 —— 绝不因文案问题阻断提升）
_KEY_KNOCK_REASON = "avatar_queue.knock_reason"


# ── 数据类 · Data classes ────────────────────────────────────────────

@dataclass
class QueuedAvatar:
    """一条**持久**队列项 · One durable queue entry.

    FIFO 顺序 = ``id`` 递增（``requested_at`` 只用于展示，排序**不依赖时钟**）。
    """

    id: int
    agent: str = ""
    kind: str = _avatar.QUEUE_KIND_ACQUIRE
    number: int = 0
    story_id: str = ""
    session_id: str = ""
    scope: str = _avatar.SCOPE_INTERNAL
    flute_conv_id: str = ""
    deferred_reason: str = ""
    state: str = QUEUE_WAITING
    attempts: int = 0
    incarnation_number: int = 0
    requested_at: str = ""
    promoted_at: str = ""
    promoted_by: str = ""
    note: str = ""

    @property
    def is_waiting(self) -> bool:
        return self.state == QUEUE_WAITING

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_QUEUE_STATES

    @property
    def name(self) -> str:
        """展示名：已拉起 → ``本体·N号``；未拉起 → 本体名（**本体永远无号**）."""
        if self.incarnation_number:
            return _avatar.avatar_name(self.agent, self.incarnation_number)
        if self.number:
            return _avatar.avatar_name(self.agent, self.number)
        return self.agent

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "agent": self.agent,
            "number": self.number,
            "story_id": self.story_id,
            "session_id": self.session_id,
            "scope": self.scope,
            "flute_conv_id": self.flute_conv_id,
            "deferred_reason": self.deferred_reason,
            "state": self.state,
            "attempts": self.attempts,
            "incarnation_number": self.incarnation_number,
            "requested_at": self.requested_at,
            "promoted_at": self.promoted_at or "",
            "promoted_by": self.promoted_by or "",
            "note": self.note or "",
        }


@dataclass
class PromotionResult:
    """一次**提升**的结果 · Result of one promotion attempt.

    ``started=True`` 表示队列项对应的动作**真的执行了**（分身已启动 / 已挂起 / 已唤醒）；
    ``started=False`` 表示只认领未执行（``claim_only``）或执行时额度仍满（已回队列）。
    """

    entry: QueuedAvatar
    started: bool = False
    incarnation: Any = None
    decision: Any = None
    knock_written: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry": self.entry.to_dict(),
            "started": self.started,
            "incarnation": (
                self.incarnation.to_dict()
                if hasattr(self.incarnation, "to_dict") else None
            ),
            "reason": getattr(self.decision, "reason", "") if self.decision else "",
            "knock_written": self.knock_written,
            "note": self.note,
        }


@dataclass
class EndOutcome:
    """一次「分身结束 + 拉起队列头」的完整结果（活性规则的返回值）."""

    agent: str
    number: int
    mode: str
    released: bool = False
    incarnation: Any = None
    decision: Any = None
    promotion: PromotionResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "number": self.number,
            "mode": self.mode,
            "released": self.released,
            "promotion": self.promotion.to_dict() if self.promotion else None,
        }


# ── 连接 · Connection ────────────────────────────────────────────────

def _now() -> str:
    """本地时间字符串（与 SQLite ``datetime('now','localtime')`` 同口径）."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _memory_db_path() -> str:
    """共享/记忆库路径（延迟 import，测试可 monkeypatch paths/env）."""
    from ..paths import get_memory_db_path

    return get_memory_db_path()


def _connect() -> sqlite3.Connection:
    """打开 flow.db（运行时读 ``flow.db.DB_PATH`` → 测试 monkeypatch 即生效）."""
    conn = sqlite3.connect(_flow_db.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _ensure_schema() -> None:
    """确保 flow.db（含 ``avatar_queue``）就绪."""
    try:
        _flow_db.ensure_schema()
    except Exception as exc:  # noqa: BLE001 - schema 失败不静默：调用方据此报错
        logger.warning("avatar queue: ensure_schema failed: %s", exc)


def _row_to_entry(row: sqlite3.Row) -> QueuedAvatar:
    keys = row.keys()

    def col(name: str, default: Any = "") -> Any:
        return row[name] if name in keys else default

    return QueuedAvatar(
        id=int(row["id"]),
        agent=col("agent"),
        kind=col("kind", _avatar.QUEUE_KIND_ACQUIRE) or _avatar.QUEUE_KIND_ACQUIRE,
        number=int(col("number", 0) or 0),
        story_id=col("issue_id"),
        session_id=col("session_id"),
        scope=col("scope", _avatar.SCOPE_INTERNAL) or _avatar.SCOPE_INTERNAL,
        flute_conv_id=col("flute_conv_id"),
        deferred_reason=col("deferred_reason"),
        state=col("state", QUEUE_WAITING) or QUEUE_WAITING,
        attempts=int(col("attempts", 0) or 0),
        incarnation_number=int(col("incarnation_number", 0) or 0),
        requested_at=col("requested_at"),
        promoted_at=col("promoted_at") or "",
        promoted_by=col("promoted_by") or "",
        note=col("note") or "",
    )


# ── ① 入队 · Enqueue（持久 + FIFO）───────────────────────────────────

def enqueue(
    *,
    agent: str,
    kind: str = _avatar.QUEUE_KIND_ACQUIRE,
    number: int = 0,
    story_id: str = "",
    session_id: str = "",
    scope: str = _avatar.SCOPE_INTERNAL,
    flute_conv_id: str = "",
    reason: str = "",
    requested_at: str = "",
) -> QueuedAvatar:
    """把一项任务**落进持久队列**（FIFO 尾部）· Persist a task into the queue.

    🔴 这是「延后但**不丢**」的落库动作：一旦入库，任务就在 ``flow.db`` 里 ——
    进程重启、knock 丢失都不影响它下次被提升。

    Args:
        agent: 本体 agent（profile id；**谁在排队**）
        kind: ``acquire`` | ``suspend`` | ``resume``（复用 C2 载荷词汇）
        number: 关联号数（``suspend`` / ``resume`` 用；``acquire`` 为 0）
        story_id: 脉络 · Story
        session_id: 具现 · 会话 id
        scope: ``internal`` | ``flute``
        flute_conv_id: 跨体系协作时的 flute conversation id
        reason: 为什么排队（C2 的 ``DEFER_*`` 原因）
        requested_at: 请求时间（空 = 现在）

    Returns:
        QueuedAvatar（``state=waiting``）

    Raises:
        ValueError: agent 为空 / kind 未知 / scope 非法 / number 不是整数
    """
    agent = (agent or "").strip()
    if not agent:
        raise ValueError("agent is required (队列项必须知道是谁在排队)")
    if kind not in QUEUE_KINDS:
        raise ValueError(f"invalid kind: {kind!r} (valid: {QUEUE_KINDS})")
    if scope not in _avatar.VALID_SCOPES:
        raise ValueError(f"invalid scope: {scope!r} (valid: {_avatar.VALID_SCOPES})")
    if isinstance(number, bool) or not isinstance(number, int):
        raise ValueError(f"number must be an int, got {number!r}")

    _ensure_schema()
    conn = _connect()
    try:
        cur = conn.execute(
            "INSERT INTO avatar_queue "
            "(kind, agent, number, issue_id, session_id, scope, flute_conv_id, "
            " deferred_reason, state, requested_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind, agent, int(number), (story_id or "").strip(),
                (session_id or "").strip(), scope, (flute_conv_id or "").strip(),
                reason or "", QUEUE_WAITING, requested_at or _now(),
            ),
        )
        entry_id = int(cur.lastrowid or 0)
        conn.commit()
        row = conn.execute(
            "SELECT * FROM avatar_queue WHERE id = ?", (entry_id,)
        ).fetchone()
    finally:
        conn.close()

    entry = _row_to_entry(row)
    logger.info(
        "Avatar queued: %s (id=%s kind=%s agent=%s story=%s reason=%s) — deferred, NOT dropped",
        entry.name, entry.id, entry.kind, entry.agent, entry.story_id or "-",
        entry.deferred_reason or "-",
    )
    return entry


def enqueue_deferred(decision: Any) -> QueuedAvatar | None:
    """把 C2 的**推迟判断**落成持久队列项 · Bridge from C2 ``QuotaDecision``.

    这是 C2 → C3 的**唯一接口**：

      - ``outcome == 'deferred'`` → 用 ``decision.queue_entry`` 载荷入队（原样，不加工）
      - ``outcome`` 为 ``applied`` / ``noop`` → 返回 ``None``
        （**未超限时行为完全不变**：不排队、不落库）

    Args:
        decision: C2 的 ``QuotaDecision``，或**直接的载荷 dict**（等价入队）

    Returns:
        入队后的 ``QueuedAvatar``；无可排队内容 → ``None``

    Raises:
        RuntimeError: 推迟却**没有载荷** —— 那等于「任务悄悄消失了」，
            fail loudly（绝不静默）
    """
    if decision is None:
        return None
    if isinstance(decision, Mapping):
        return enqueue(**_payload_to_kwargs(decision))
    if getattr(decision, "outcome", "") != _avatar.OUTCOME_DEFERRED:
        return None
    payload = getattr(decision, "queue_entry", None)
    if not payload:
        raise RuntimeError(
            "deferred quota decision without queue_entry payload — "
            "任务会静默消失，拒绝入队即静默失败的一环"
        )
    return enqueue(**_payload_to_kwargs(payload))


def _payload_to_kwargs(payload: Mapping[str, Any]) -> dict[str, Any]:
    """C2 ``queue_entry`` 载荷 → :func:`enqueue` 关键字（**字段一一对应**）."""
    return {
        "agent": str(payload.get("agent") or ""),
        "kind": str(payload.get("kind") or _avatar.QUEUE_KIND_ACQUIRE),
        "number": int(payload.get("number") or 0),
        "story_id": str(payload.get("story_id") or ""),
        "session_id": str(payload.get("session_id") or ""),
        "scope": str(payload.get("scope") or _avatar.SCOPE_INTERNAL),
        "flute_conv_id": str(payload.get("flute_conv_id") or ""),
        "reason": str(payload.get("deferred_reason") or ""),
        "requested_at": str(payload.get("requested_at") or ""),
    }


# ── 读 · Queries（FIFO 顺序的唯一口径：id 递增）───────────────────────

def get(entry_id: int) -> QueuedAvatar | None:
    """按 id 查询 · Get one queue entry by id."""
    _ensure_schema()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM avatar_queue WHERE id = ?", (int(entry_id),)
        ).fetchone()
    finally:
        conn.close()
    return _row_to_entry(row) if row else None


def _require_entry(entry_id: int) -> QueuedAvatar:
    """读一条队列项；读不到 = 代码 bug → fail loudly（不静默返回 None 掩盖）."""
    entry = get(entry_id)
    if entry is None:
        raise RuntimeError(f"avatar queue: entry id={entry_id} vanished (claimed but unreadable)")
    return entry


def list_entries(
    agent: str = "",
    *,
    state: str = "",
    limit: int = 50,
) -> list[QueuedAvatar]:
    """列出队列项（**FIFO：按 id 升序**）· List queue entries in FIFO order."""
    _ensure_schema()
    clauses: list[str] = []
    params: list[Any] = []
    if agent:
        clauses.append("agent = ?")
        params.append(agent)
    if state:
        clauses.append("state = ?")
        params.append(state)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = _connect()
    try:
        rows = conn.execute(
            f"SELECT * FROM avatar_queue {where} ORDER BY id ASC LIMIT ?",
            params + [int(limit)],
        ).fetchall()
    finally:
        conn.close()
    return [_row_to_entry(r) for r in rows]


def pending(agent: str = "", *, limit: int = 50) -> list[QueuedAvatar]:
    """等待中的队列项（FIFO）· Waiting entries, first-come-first-promoted."""
    return list_entries(agent, state=QUEUE_WAITING, limit=limit)


def count_waiting(agent: str = "") -> int:
    """等待中的队列项数量 · Number of waiting entries."""
    _ensure_schema()
    conn = _connect()
    try:
        if agent:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM avatar_queue WHERE state = ? AND agent = ?",
                (QUEUE_WAITING, agent),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM avatar_queue WHERE state = ?", (QUEUE_WAITING,)
            ).fetchone()
    finally:
        conn.close()
    return int(row["n"])


def head(agent: str = "") -> QueuedAvatar | None:
    """队头（**先来先服务**）· FIFO head, or ``None`` when the queue is empty."""
    rows = pending(agent, limit=1)
    return rows[0] if rows else None


# ── ② 提升 · Promotion（活性：结束即拉起队列头）──────────────────────

def promote_next(
    agent: str = "",
    *,
    start: bool = True,
    limits: Any = None,
    emit: bool = True,
    promoted_by: str = "",
) -> PromotionResult | None:
    """**拉起队列头** · Promote the FIFO head of the queue.

    🔴 这是防饿死的那一步：调用方在「一个分身结束」时调用它，
    否则排队任务**永久饿死**（而「排了队却永远不执行」比直接拒绝更糟）。

    幂等 · Idempotency:
      认领走**带条件 UPDATE**（``WHERE id = ? AND state = 'waiting'``）+ ``rowcount``：
      并发下只有一个调用者拿到 ``rowcount=1``，其余返回 ``None``
      —— 与 ``consume_phase_approval`` 同款。**同一项不会被提升两次。**

    执行 · Execution（``start=True``，默认）:
      认领后**真的执行**该队列项的动作 —— 复用 C2 的 ``acquire`` / ``suspend`` /
      ``resume``（**额度复算，绝不绕过上限**）。若此刻额度仍满（例如全局额度被
      别的本体占住）→ 该项**回到 waiting**（``attempts`` +1），**延后但不丢**。

    激活 · Activation:
      执行成功后写 ``knock``（``SIGNAL_KNOCK``）通知本体「你排队的分身起来了」。
      ⚠️ **knock 是加速不是通路**：写失败只记日志，绝不阻断提升。

    Args:
        agent: 只提升该本体的队头；空 = 任意本体的队头（全局 FIFO）
        start: 是否真的执行动作（``False`` = 只认领，供工具/测试用）
        limits: C2 额度上限（缺省 = C2 现读配置）
        emit: 是否写 knock 信号
        promoted_by: 谁拉起的（写进 ``promoted_by``，默认 ``framework``）

    Returns:
        ``PromotionResult``；队列空 / 已被别的提升者抢走 → ``None``
    """
    agent = (agent or "").strip()
    _ensure_schema()

    entry_id = _claim_head(agent, promoted_by or PROMOTED_BY_FRAMEWORK)
    if entry_id is None:
        return None

    entry = _require_entry(entry_id)

    if not start:
        return PromotionResult(entry=entry, started=False, note="claim_only")

    decision, incarnation, applied, note = _start_entry(entry, limits=limits, emit=emit)
    if not applied:
        # 拉起时额度仍满 → 回 waiting：**延后但不丢**（不是拒绝）
        _return_to_wait(entry.id, note)
        logger.warning(
            "Avatar promotion deferred again: id=%s agent=%s (%s) -> back to waiting",
            entry.id, entry.agent, note or "-",
        )
        return PromotionResult(
            entry=_require_entry(entry.id), started=False, decision=decision,
            note=note or "deferred",
        )

    if incarnation is not None:
        _mark_started(entry.id, int(incarnation.number))

    updated = _require_entry(entry.id)
    knock_written = _emit_knock(updated, incarnation=incarnation) if emit else False
    logger.info(
        "Avatar queue head promoted: id=%s %s (agent=%s kind=%s attempts=%s knock=%s)",
        updated.id, updated.name, updated.agent, updated.kind, updated.attempts, knock_written,
    )
    return PromotionResult(
        entry=updated, started=True, incarnation=incarnation, decision=decision,
        knock_written=knock_written,
    )


def _claim_head(agent: str, promoted_by: str) -> int | None:
    """认领队头（**条件 UPDATE + rowcount**）· Claim the FIFO head, exactly once.

    返回 ``None`` = 队列空，或并发下已被别的提升者抢走（同一项只能被提升一次）。
    """
    conn = _connect()
    claimed = False
    entry_id = 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        if agent:
            row = conn.execute(
                "SELECT id FROM avatar_queue WHERE state = ? AND agent = ? "
                "ORDER BY id ASC LIMIT 1",
                (QUEUE_WAITING, agent),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT id FROM avatar_queue WHERE state = ? ORDER BY id ASC LIMIT 1",
                (QUEUE_WAITING,),
            ).fetchone()
        if row is None:
            conn.rollback()
            return None
        entry_id = int(row["id"])
        cur = conn.execute(
            "UPDATE avatar_queue SET state = ?, promoted_at = ?, promoted_by = ?, "
            "attempts = attempts + 1 WHERE id = ? AND state = ?",
            (QUEUE_PROMOTED, _now(), promoted_by or "", entry_id, QUEUE_WAITING),
        )
        claimed = int(cur.rowcount) > 0
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return entry_id if claimed else None


def _start_entry(
    entry: QueuedAvatar, *, limits: Any, emit: bool
) -> tuple[Any, Any, bool, str]:
    """执行队列项的动作（复用 C2 的准入函数，**额度复算**）.

    Returns:
        ``(decision, incarnation, applied, note)``
    """
    if entry.kind == _avatar.QUEUE_KIND_ACQUIRE:
        decision = _avatar.acquire(
            entry.agent,
            story_id=entry.story_id,
            session_id=entry.session_id,
            scope=entry.scope,
            flute_conv_id=entry.flute_conv_id,
            limits=limits,
            emit=emit,
        )
    elif entry.kind == _avatar.QUEUE_KIND_SUSPEND:
        decision = _avatar.suspend(entry.agent, entry.number, limits=limits, emit=emit)
    elif entry.kind == _avatar.QUEUE_KIND_RESUME:
        decision = _avatar.resume(entry.agent, entry.number, limits=limits, emit=emit)
    else:
        raise ValueError(f"invalid queued kind: {entry.kind!r} (valid: {QUEUE_KINDS})")

    applied = getattr(decision, "outcome", "") == _avatar.OUTCOME_APPLIED
    return (
        decision,
        getattr(decision, "incarnation", None),
        applied,
        getattr(decision, "reason", "") or "",
    )


def _mark_started(entry_id: int, incarnation_number: int) -> None:
    """记下「拉起后拿到的号数」· Record the number the promoted avatar got."""
    conn = _connect()
    try:
        conn.execute(
            "UPDATE avatar_queue SET incarnation_number = ?, note = '' WHERE id = ?",
            (int(incarnation_number), int(entry_id)),
        )
        conn.commit()
    finally:
        conn.close()


def _return_to_wait(entry_id: int, note: str) -> None:
    """拉起未成功 → 把该项退回 waiting（**延后但不丢**）· Push back to the queue."""
    conn = _connect()
    try:
        conn.execute(
            "UPDATE avatar_queue SET state = ?, promoted_at = NULL, promoted_by = '', "
            "note = ? WHERE id = ? AND state = ?",
            (QUEUE_WAITING, note or "", int(entry_id), QUEUE_PROMOTED),
        )
        conn.commit()
    finally:
        conn.close()


def cancel(entry_id: int, *, reason: str = "") -> bool:
    """取消一个**等待中**的队列项（状态机第三态：``cancelled``）· Cancel once.

    幂等（同款条件 UPDATE + ``rowcount``）：已提升 / 已取消 → ``False``
    —— 终态不可再迁移。

    ⚠️ 这里的「取消」是**调用方/人类明确放弃**，与上限无关：
    上限造成的延后永远走 ``waiting``，**绝不走 ``cancelled``**。
    """
    _ensure_schema()
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE avatar_queue SET state = ?, note = ?, promoted_at = ? "
            "WHERE id = ? AND state = ?",
            (QUEUE_CANCELLED, reason or "", _now(), int(entry_id), QUEUE_WAITING),
        )
        cancelled = int(cur.rowcount) > 0
        conn.commit()
    finally:
        conn.close()
    if cancelled:
        logger.info("Avatar queue entry cancelled: id=%s reason=%s", entry_id, reason or "-")
    return cancelled


# ── ③ 活性入口 · Liveness entry（结束 → 立即拉起队列头）──────────────

def end_incarnation(
    agent: str,
    number: int,
    *,
    mode: str = MODE_RELEASE,
    reason: str = "",
    note: str = "",
    limits: Any = None,
    emit: bool = True,
    promote: bool = True,
) -> EndOutcome:
    """**分身结束 → 立即拉起队列头** · End an incarnation, then promote the head.

    三种结束路径都是「额度释放」事件（附录 C.2）：

      - ``mode='release'`` —— 正常完成 / **失败回收**（记「止」）
      - ``mode='suspend'`` —— 挂起（挂起不占活跃额度 → 同样释放）

    永远**成对**执行：「结束」+「拉起队列头」。若只做前者，排队任务就
    **永久饿死** —— 而「排了队却永远不执行」比直接拒绝更糟：它看起来像在工作。

    ⚠️ 结束**未生效**（记录不存在 / 已结束 / 挂起 noop）时不提升：这一次没有
    额度被释放，硬拉只会立刻回队列。此时队列项**仍在**，下次从任一入口
    调 :func:`promote_next` 仍能提升（队列才是依据，事件只是通知层）。

    Args:
        agent: 本体 agent
        number: 号数
        mode: ``release`` | ``suspend``
        reason: 释放原因（``release``；空 = ``released``；失败回收可传 ``failed``）
        note: 挂起缘由（``suspend``，不落库，进日志/信号）
        limits: C2 额度上限（缺省 = C2 现读配置）
        emit: 是否写信号（挂起告警 / 提升 knock）
        promote: 是否在结束后拉起队列头（默认 True —— 活性规则）

    Returns:
        EndOutcome（``released`` 表示本次结束是否生效；``promotion`` 为提升结果）

    Raises:
        ValueError: mode 未知
    """
    agent = (agent or "").strip()
    if mode not in VALID_END_MODES:
        raise ValueError(f"invalid mode: {mode!r} (valid: {VALID_END_MODES})")

    outcome = EndOutcome(agent=agent, number=int(number), mode=mode)

    if mode == MODE_RELEASE:
        incarnation = _avatar.release(
            agent, int(number), reason=reason or _avatar.END_REASON_RELEASED,
        )
        outcome.incarnation = incarnation
        outcome.released = incarnation is not None
    else:
        decision = _avatar.suspend(agent, int(number), note=note, limits=limits, emit=emit)
        outcome.decision = decision
        outcome.released = getattr(decision, "outcome", "") == _avatar.OUTCOME_APPLIED

    if promote and outcome.released:
        outcome.promotion = promote_next(
            agent, limits=limits, emit=emit, promoted_by=f"{agent}#{int(number)}",
        )
    return outcome


# ── ④ 激活 · Activation（复用 knock 原语，不新造）────────────────────

def _emit_knock(entry: QueuedAvatar, *, incarnation: Any = None) -> bool:
    """写 ``knock`` 信号（激活 · 加速）· Write a knock signal.

    复用现成原语：``SIGNAL_KNOCK``（``perception/signals.py``），
    ``scope='agent:<agent>', predicate='knock'`` —— 与 ``tools/story_phase.py``
    和 ``flow/phase_approval.py`` 同一个 ``knock``。

    ⚠️ **knock 是加速，不是通路** —— 通路是 ``flow.db.avatar_queue`` 持久对象。
    这里失败**只记日志并返回 False**，绝不阻断提升。
    """
    target = (entry.agent or "").strip()
    if not target:
        logger.debug("knock skipped: no agent for queue entry %s", entry.id)
        return False

    number = int(
        getattr(incarnation, "number", 0) or entry.incarnation_number or entry.number or 0
    )
    summary = _t(_KEY_KNOCK_REASON, agent=target, number=number)
    body = json.dumps(
        {
            "type": SIGNAL_KNOCK,
            "from_agent": PROMOTED_BY_FRAMEWORK,
            "event": "avatar_promoted",
            "queue_id": entry.id,
            "agent": target,
            "kind": entry.kind,
            "number": number,
            "story_id": entry.story_id,
            "session_id": entry.session_id,
            "scope": entry.scope,
            "flute_conv_id": entry.flute_conv_id,
            "queued_reason": entry.deferred_reason,
            "attempts": entry.attempts,
            "reason": summary,
        },
        ensure_ascii=False,
    )
    try:
        from ..memory.shared import DuplicateError, SharedMemoryManager

        mgr = SharedMemoryManager(_memory_db_path())
        try:
            mgr.write(
                scope=f"agent:{target}",
                predicate=SIGNAL_KNOCK,
                object=f"{summary} | {body}",
                source_agent=PROMOTED_BY_FRAMEWORK,
            )
        except DuplicateError:
            return False  # 同一条信号已写过 → 幂等跳过
        return True
    except Exception as exc:  # noqa: BLE001 - 激活失败不影响提升（通路=队列）
        logger.warning("avatar queue knock write failed (entry=%s): %s", entry.id, exc)
        return False


# ── i18n · 复用既有 LocaleManager（不硬编码双语）─────────────────────

_locales = None  # type: ignore  # 默认 env SHEPHERD_LANGUAGE；Gateway 用 set_locale 对齐


def set_locale(lang: str) -> None:
    """设置语言 · Set locale (Gateway 调用，与 reporter locale 对齐)."""
    global _locales
    from ..locales import LocaleManager

    _locales = LocaleManager(lang)


def _t(key: str, **kwargs: Any) -> str:
    """取本地化文案（失败回退 key，**绝不因 i18n 阻断提升**）."""
    global _locales
    try:
        if _locales is None:
            from ..locales import LocaleManager

            _locales = LocaleManager()
        return _locales.t(key, **kwargs)
    except Exception:  # noqa: BLE001
        return key
