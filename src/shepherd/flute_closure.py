"""牧笛「投递归属」· 框架侧实现 —— Flute closure ownership (framework side).

**真源**：牧笛仓库 `docs/protocol.md` §七·六「投递归属」+ `docs/delivery-reliability.md` F8。
Design: docs/design/flute-adapter.md（本仓适配器侧实现，§3.1–§3.5）。

一句话：**收尾由框架写一次，模型只声明。**

本模块只管四件事（与设计 §3.1–§3.4 一一对应）：

  1. **收尾单一写者** —— 回合边界把本轮声明各投**一次**
     （:func:`write_declared_closures`，走本仓投递管线）。
  2. **声明制** —— 模型只声明（:func:`declare_closure`）；**最后一次为准**；
     无声明 ⇒ **什么都不写** 且该会话留在**未闭合可见面**（:func:`visible_surface`）。
     🚫 **不得从入站类型推断收尾类型** —— 本模块里没有任何读入站类型的代码。
  3. **禁直发闭合型** —— 闭合型清单 :data:`DIRECT_SEND_TYPES` 由**工具层**引用，
     直发一律**本地拒绝**并返回正确姿势（见 ``tools/send_message``）。
  4. **幂等键** —— :func:`stable_msg_id` 由 `会话 ＋ 收尾类型 ＋ 正文` 派生，
     **跨重试稳定**（不是每次新生成）；服务端同键只处理一次 ⇒ 重投永远安全
     （协议侧字段名 `msg_id`，`spec/protocol.yaml` 的 `idempotency_key`）。

提问-作答（本轮做**异步待答形态**）：`feedback` 发出 ⇒ :func:`note_awaiting`
（会话标「待答」并可见）；对端 `reply` 到达 ⇒ :func:`clear_awaiting`（下一回合继续）。
**挂起 / 恢复同一回合**式（回合内阻塞等 `reply`）见**后续卡**，本模块不实现。

⚠️ 状态是**进程内、回合级**的：一轮 = 一条入站消息被网关处理的那一段
（flute 入站回调串行 ⇒ 同一进程内**牧笛**回合不重叠；跨通道见下）。

## 声明的持久性（GitHub #306 · 中断回合的收尾补投）

回合边界前进程被 SIGTERM / 硬杀时，模块级声明表会随进程消失 ⇒ 对端永远等不到
回执，新进程的可见面也是空的。**声明是持久意图**：网关的回合上下文绑定了本轮
``turn_id`` / ``profile_id`` / ``runtime.db``（:func:`bind_turn`）时，
:func:`declare_closure` 额外把**最后一次声明**写进 ``runtime.db`` 的
``flute_closure_outbox`` 表（:class:`ClosureOutbox`，按 ``(profile, 规范对端键,
会话)`` 唯一，与内存声明表同键同语义）。回合边界写出成功 ⇒ 行标 ``delivered``；
没写成就保持 ``pending`` + 记一次失败。启动时
:func:`replay_pending_closures` 对**回合被标为 ``interrupted``** 的 ``pending``
行用**同一把** :func:`stable_msg_id` 幂等补投（服务端同键只处理一次，重投安全）。
旧库/旧行兼容：表是纯增量（``CREATE TABLE IF NOT EXISTS``），没有 outbox 行的
旧中断回合不受影响；无回合绑定（单测 / 非网关调用）时纯内存行为逐字不变。

## 会话义务状态的持久读面（GitHub #307）

内存状态表（``_awaiting`` / ``_unclosed`` / ``_round_open``）**重启即丢** ⇒
「该会话还欠一条收尾 / 在等对端回话」在重启后看不见。写穿（write-through）：
状态迁移时**同时**更新 ``runtime.db`` 的 ``flute_conversation_surface``
（:mod:`shepherd.flute_surface`，迁移 039），一行 = 一个会话当前由谁欠下一步。

  · **热路径不变**：内存仍是判定来源；写穿失败只打印 warning，不改内存语义、
    不阻塞会话（与 ``_persist_declaration`` 同纪律）。
  · **运行时目标**：回合绑定（:func:`bind_turn` 的 ContextVar）优先，其次进程级
    ``configure_runtime(db_path, profile_id)``（网关启动时置位 —— 回合边界的
    ``note_open`` / ``finalize_round`` / ``mark_written`` 与入站线程的
    ``clear_awaiting`` 跑在**没有**回合上下文的线程里）；两者都没有（单测 / 非网关）
    ⇒ 纯内存行为逐字不变。
  · **启动回灌**：:func:`hydrate_surface` 把 ``awaiting_feedback`` / ``unclosed``
    读回内存（``surface_notice()`` 重启后仍可见）；残留 ``open`` 视为上次进程在回合
    中中断 ⇒ 转 ``unclosed``，``reason='process-restart'``。
  · 键沿用 ``(规范对端键, 会话号)``（:func:`_state_key`）；``note_open`` **不覆盖**
    ``awaiting_feedback``（等对端 reply 的会话不变）。

## 声明的有效范围 = 声明者所在回合（投递归属的前提）

收尾只有一个写者：**牧笛回合的回合边界**（``run_feishu._on_flute_message`` 的
:func:`write_declared_closures`）。所以一条声明的有效范围**就是**声明者所在的那个回合
—— 没有写者的回合里声明收尾，等于登记一条**永远不会被写出**的东西（旧形态的实测
后果：人类回合里声明 → 下一回合开始 ``begin_round`` 整套 ``clear()`` ⇒ 静默失效，
而模型当时收到的是「✅ 已声明成功」）。

判据 = **本回合有没有收尾写者**，即**本回合是哪一类回合**：

  · ``ROUND_FLUTE``（牧笛入站开启）⇒ 有写者 ⇒ 声明成立
  · ``ROUND_HUMAN``（人类 / 定时 / 执行体回合开启，没有牧笛入站）⇒ 无写者 ⇒
    **本地拒绝**并给出正确姿势（"人类回合的回合末文本**就是**回答"）
  · 判不出（没有回合标记：不经回合边界的直接调用）⇒ 照合同族条款 ``CA`` 的
    「判不出时不挡，但必须留痕、不得静默降级」：放行 ＋ 留痕

🚫 **不得用透传 ``origin`` 判**（它答的是「这条链最初从哪开始」，会透传上游人类链
⇒ 判身份必误伤或误放；本模块里没有任何读 ``origin`` 的代码）。

🔴 **归属校验（跨通道并发）**：人类回合跑在 ``msg-worker`` 线程、牧笛回合跑在
``flute-poll`` 线程 ⇒ **同一进程内两条通道可以并发**（实测：两条回调分属不同线程，
各自 ``_run_async`` 起执行线程，互不等待）。回合归属因此记在 **``contextvars``**
（工具侧 :func:`shepherd.tools.send_message.note_round_inbound`，随
``_run_async`` 的 ``copy_context()`` 跨线程交接）—— 不是进程级全局：全局会让
并发的另一条通道覆盖本回合的归属（把人类回合的声明当成牧笛回合的声明写出去）。
**判据读的是本上下文的值，不是「最后一次写入的值」。**

## 会话维度（F7 · 照 Hermes v4.7 已修形态）

状态表现在按 ``(规范对端键, 会话号)`` 记（:func:`shepherd.flute_target.state_key`）
—— 同一对端**可以同时跑多路会话**，只按对端记的第二路必然覆盖第一路
（「收尾 / 待答 / 未闭合落到最后写入的那个会话」）。会话未知（没给 / 形状不认）
⇒ 第二维是空串 = 旧的「按对端」槽（兜底，行为与 F7 之前逐字一致）。

🔴 「本回合在答哪一路」由**网关在回合开始置位**（``begin_round(peer=…,
conversation_id=…)`` → ``tools.send_message.note_round_inbound``）—— 这就是
Hermes v4.7 §①「会话键带 `conversation_id`」在本仓的落点：出站**知道**自己的会话，
不必从「最后一条入站」里猜。
"""

from __future__ import annotations

import contextvars
import hashlib
import os
import sqlite3
import threading
import time
from typing import Any, Awaitable, Callable, Optional

from . import flute_surface, flute_target

# ══════════════════════════════════════════════════════════════════════
# 类型口径 · Type vocabulary（**唯一一处**，工具层与适配器都从这里读）
# ══════════════════════════════════════════════════════════════════════

#: 可声明的**收尾类型**（设计 §3.2：声明内容 = 目标会话 ＋ 收尾类型 ＋ 正文）。
CLOSURE_TYPES: tuple[str, ...] = ("deliver", "answer")

#: 收尾类型的废弃别名（协议侧：`done` 是 `deliver` 的 deprecated 别名，等价）。
CLOSURE_ALIASES: dict[str, str] = {"done": "deliver"}

#: 🚫 **禁直发**清单（设计 §3.3：对**任何**会话直发都被本地拒绝）。
#: 与 :data:`CLOSURE_TYPES` 的差别：这里含别名，因为「直发 `done`」同样是直发收尾。
DIRECT_SEND_TYPES: tuple[str, ...] = ("deliver", "done", "answer")

#: 对端**欠回话**的入站类型（= 本方这一轮**欠一条收尾**）· Types that open a round.
#: 与 ``tools/send_message._REQUIRED_REPLY_TYPES`` 同口径：这些类型进来 = 对端在等我们。
ROUND_OPENING_TYPES: tuple[str, ...] = ("task", "request", "feedback", "reply")

#: 回合类型 · Round kinds（**唯一一处** —— 置位方与判据方都从这里取）。
#:
#: 判的**不是**「谁在说话」，而是「**本回合有没有收尾写者**」：
#:   · :data:`ROUND_FLUTE` —— 牧笛入站开启的回合；写者 = 回合边界（本模块）
#:   · :data:`ROUND_HUMAN` —— 人类 / 定时 / 执行体回合开启的回合；**没有写者**
#:     （回合末文本就是回答）⇒ 声明本地拒
#: 取值经 ``tools/send_message.note_round_inbound(origin=…)`` 落进**回合上下文**；
#: 判不出（没有回合标记）⇒ 空串，口径见 :func:`declare_closure`。
ROUND_FLUTE: str = "flute"
ROUND_HUMAN: str = "human"


class RoundRefusal(ValueError):
    """收尾声明被拒：**本回合不是牧笛回合**（没有收尾写者）· Not a flute round.

    与「参数不是收尾类型 / 目标正文为空」分开成两个错误，是因为**救法不同**：
    那些是**这一条调用**写错了（改参数再发即可），这一条是**这个回合**没有写者
    （换一个回合才成立）。工具层据此把**不同的正确姿势**还给模型 —— 静默忽略会让
    模型以为已经声明成功（那正是本卡要治的失败形态）。
    """


# ══════════════════════════════════════════════════════════════════════
# 状态 · Round-scoped + cross-round state
# ══════════════════════════════════════════════════════════════════════
# 键 = ``(规范对端键, 会话号)``（F7 · ``flute_target.state_key``）；会话未知 ⇒
# 第二维空串 = 旧的「按对端」槽（兜底，行为与 F7 之前逐字一致）。
#   _declarations  本轮声明（键 → 最后一次声明）
#   _round_open    本轮「对端欠回话」的会话（未闭合面的候选）
#   _written       本轮**已写出**收尾的会话
#   _awaiting      「待答」：feedback 已发出，等对端 reply
#   _unclosed      「未闭合」：本回合没写出任何收尾 ⇒ 留在可见面上
_LOCK = threading.RLock()
_declarations: dict[tuple, dict] = {}
_round_open: dict[tuple, dict] = {}
_written: set[tuple] = set()
_awaiting: dict[tuple, dict] = {}
_unclosed: dict[tuple, dict] = {}

#: 声明的持久 outbox（runtime.db）· Durable declaration outbox.
#: 一行 = 一个 (profile, 规范对端键, 会话) 的**最后一次**声明，与内存声明表同键同语义。
#: 网关在回合开始把 ``(turn_id, profile_id, db_path)`` 绑定到上下文
#: （:func:`bind_turn`）⇒ `declare_closure` 才落库；没有绑定（单测 / 非网关调用）时
#: 纯内存行为逐字不变。
_TURN_BINDING: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "flute_closure_turn_binding", default=None
)

#: 启动补投的最大尝试次数（超限 ⇒ ``abandoned``，留痕并进未闭合可见面）· Max replay attempts.
OUTBOX_MAX_ATTEMPTS = 5

#: 已终结 outbox 行保留时长（天）· Retention for delivered/abandoned rows.
OUTBOX_RETENTION_DAYS = 7

#: 进程级运行时目标（``runtime.db`` + ``profile_id``）—— 写穿的兜底来源 ·
#: Process-level runtime target for surface write-through.
#:
#: 为什么需要：回合边界的 ``note_open`` / ``finalize_round`` / ``mark_written`` 与
#: 牧笛入站线程的 ``clear_awaiting`` 跑在**没有** :func:`bind_turn` 绑定（ContextVar
#: 是每线程/每上下文一份，子线程里的绑定不回传调用方）的上下文里；而它们同样要更新
#: 会话状态读面。网关启动时用 :func:`configure_runtime` 置位一次（一个网关进程只服务
#: 一个 profile ⇒ 进程级常量，不是「本回合归属」）。回合级绑定（含 ``turn_id``）优先。
_RUNTIME_SCOPE: Optional[dict] = None


def configure_runtime(*, db_path: str, profile_id: str) -> None:
    """置位进程级运行时目标（写穿兜底）· Configure the process-level runtime target.

    由网关在牧笛启用时调用一次（``run_feishu`` 启动段）；未调用（单测 / 非网关）⇒
    没有运行时目标 ⇒ 纯内存行为逐字不变。
    """
    global _RUNTIME_SCOPE
    db = _clean(db_path)
    _RUNTIME_SCOPE = (
        {"db_path": db, "profile_id": _clean(profile_id)} if db else None
    )

#: runtime.db 表 DDL · Single source of truth (mirrored by migrations-runtime/037).
CLOSURE_OUTBOX_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS flute_closure_outbox (
        profile_id       TEXT NOT NULL DEFAULT '',
        peer_key         TEXT NOT NULL,
        conversation_id  TEXT NOT NULL DEFAULT '',
        target           TEXT NOT NULL DEFAULT '',
        closure_type     TEXT NOT NULL DEFAULT 'deliver',
        body             TEXT NOT NULL DEFAULT '',
        story_id         TEXT NOT NULL DEFAULT '',
        msg_id           TEXT NOT NULL DEFAULT '',
        turn_id          TEXT NOT NULL DEFAULT '',
        status           TEXT NOT NULL DEFAULT 'pending',
        attempts         INTEGER NOT NULL DEFAULT 0,
        last_error       TEXT NOT NULL DEFAULT '',
        created_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        updated_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        delivered_at     TEXT,
        PRIMARY KEY (profile_id, peer_key, conversation_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_flute_closure_outbox_status "
    "ON flute_closure_outbox(profile_id, status)",
)


def bind_turn(turn_id: str, *, db_path: str, profile_id: str):
    """把本轮台账信息绑进回合上下文（返回 token，供 :func:`reset_turn`）· Bind a turn.

    由网关在回合开始（``GatewayCore._process_for_profile``，拿到 ``turn_id`` 之后）
    调用。绑定只对**本回合上下文**生效（ContextVar，随执行线程的 ``copy_context()``
    交接）—— 并发的另一条通道覆盖不了本回合的归属。
    """
    record = {
        "turn_id": _clean(turn_id),
        "db_path": _clean(db_path),
        "profile_id": _clean(profile_id),
    }
    return _TURN_BINDING.set(record if record["turn_id"] and record["db_path"] else None)


def reset_turn(token) -> None:
    """清掉本回合的台账绑定（与 :func:`bind_turn` 成对）· Reset the turn binding."""
    try:
        _TURN_BINDING.reset(token)
    except ValueError:  # 已在别的上下文里复位过 —— 不炸
        pass


def _turn_binding() -> Optional[dict]:
    return _TURN_BINDING.get()


class ClosureOutbox:
    """牧笛收尾声明的持久 outbox（``runtime.db`` · ``flute_closure_outbox``）.

    正常路径：声明 → ``pending``；回合边界写出成功 → ``delivered``（失败 → ``attempts+1``）。
    进程在边界前被杀 ⇒ 行留 ``pending``，启动时 :func:`replay_pending_closures`
    只对**回合 ``interrupted``** 的行补投（同一把 ``msg_id``，服务端去重）。
    """

    def __init__(self, db_path: str):
        self.db_path = os.path.expanduser(str(db_path or ""))
        self._lock = threading.Lock()
        self.ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=2.0)
        conn.execute("PRAGMA busy_timeout=2000")
        conn.row_factory = sqlite3.Row
        return conn

    def ensure_schema(self) -> None:
        if not self.db_path:
            raise sqlite3.OperationalError("closure outbox: db_path is empty")
        conn = self._connect()
        try:
            for statement in CLOSURE_OUTBOX_DDL:
                conn.execute(statement)
            conn.commit()
        finally:
            conn.close()

    def record_pending(
        self,
        *,
        profile_id: str,
        peer_key: str,
        target: str,
        conversation_id: str,
        closure_type: str,
        body: str,
        story_id: str,
        msg_id: str,
        turn_id: str,
    ) -> None:
        """写入/覆盖一条声明（同键最后一次为准，重置 attempts / status）· Upsert pending."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO flute_closure_outbox ("
                    " profile_id, peer_key, conversation_id, target, closure_type,"
                    " body, story_id, msg_id, turn_id, status, attempts, last_error,"
                    " created_at, updated_at, delivered_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, '',"
                    " datetime('now','localtime'), datetime('now','localtime'), NULL) "
                    "ON CONFLICT(profile_id, peer_key, conversation_id) DO UPDATE SET "
                    " target=excluded.target, closure_type=excluded.closure_type,"
                    " body=excluded.body, story_id=excluded.story_id,"
                    " msg_id=excluded.msg_id, turn_id=excluded.turn_id,"
                    " status='pending', attempts=0, last_error='',"
                    " updated_at=datetime('now','localtime'), delivered_at=NULL",
                    (
                        str(profile_id or ""), str(peer_key or ""),
                        str(conversation_id or ""), str(target or ""),
                        str(closure_type or ""), str(body or ""), str(story_id or ""),
                        str(msg_id or ""), str(turn_id or ""),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def mark_delivered(
        self, *, profile_id: str, peer_key: str, conversation_id: str, msg_id: str
    ) -> bool:
        """写出成功：只有当行仍是**这把 msg_id** 时才标 ``delivered``（防陈旧覆盖新声明）."""
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE flute_closure_outbox SET status = 'delivered',"
                    " last_error = '', updated_at = datetime('now','localtime'),"
                    " delivered_at = datetime('now','localtime') "
                    "WHERE profile_id = ? AND peer_key = ? AND conversation_id = ? "
                    "AND msg_id = ? AND status = 'pending'",
                    (str(profile_id or ""), str(peer_key or ""),
                     str(conversation_id or ""), str(msg_id or "")),
                )
                conn.commit()
                return bool(cur.rowcount)
            finally:
                conn.close()

    def note_failure(
        self,
        *,
        profile_id: str,
        peer_key: str,
        conversation_id: str,
        msg_id: str,
        error: str,
        max_attempts: Optional[int] = None,
    ) -> dict:
        """一次写出失败：``attempts+1`` ＋ 记下错误；达到上限则标 ``abandoned``.

        Returns: ``{"attempts": int, "status": str}``（找不到/不匹配 ⇒ ``attempts=0``）。
        """
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE flute_closure_outbox SET attempts = attempts + 1,"
                    " last_error = ?, updated_at = datetime('now','localtime') "
                    "WHERE profile_id = ? AND peer_key = ? AND conversation_id = ? "
                    "AND msg_id = ? AND status = 'pending'",
                    (
                        str(error or "")[:500], str(profile_id or ""),
                        str(peer_key or ""), str(conversation_id or ""),
                        str(msg_id or ""),
                    ),
                )
                row = conn.execute(
                    "SELECT attempts, status FROM flute_closure_outbox "
                    "WHERE profile_id = ? AND peer_key = ? AND conversation_id = ? "
                    "AND msg_id = ?",
                    (str(profile_id or ""), str(peer_key or ""),
                     str(conversation_id or ""), str(msg_id or "")),
                ).fetchone()
                attempts = int(row["attempts"]) if row else 0
                status = str(row["status"]) if row else ""
                if (
                    row is not None
                    and max_attempts is not None
                    and attempts >= int(max_attempts)
                    and status == "pending"
                ):
                    conn.execute(
                        "UPDATE flute_closure_outbox SET status = 'abandoned',"
                        " updated_at = datetime('now','localtime') "
                        "WHERE profile_id = ? AND peer_key = ? AND conversation_id = ? "
                        "AND msg_id = ?",
                        (str(profile_id or ""), str(peer_key or ""),
                         str(conversation_id or ""), str(msg_id or "")),
                    )
                    status = "abandoned"
                conn.commit()
                return {"attempts": attempts, "status": status}
            finally:
                conn.close()

    def mark_abandoned(
        self, *, profile_id: str, peer_key: str, conversation_id: str, msg_id: str
    ) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE flute_closure_outbox SET status = 'abandoned',"
                    " updated_at = datetime('now','localtime') "
                    "WHERE profile_id = ? AND peer_key = ? AND conversation_id = ? "
                    "AND msg_id = ? AND status = 'pending'",
                    (str(profile_id or ""), str(peer_key or ""),
                     str(conversation_id or ""), str(msg_id or "")),
                )
                conn.commit()
                return bool(cur.rowcount)
            finally:
                conn.close()

    def pending_for_interrupted_turns(self, profile_id: str) -> list[dict]:
        """本 profile 的 ``pending`` 声明，且其回合是 ``interrupted``（或行已不存在）."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT o.* FROM flute_closure_outbox o "
                "LEFT JOIN turn_journal t ON t.turn_id = o.turn_id "
                "WHERE o.profile_id = ? AND o.status = 'pending' "
                "AND (t.turn_id IS NULL OR t.status = 'interrupted') "
                "ORDER BY o.rowid",
                (str(profile_id or ""),),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def prune(self, retention_days: int = OUTBOX_RETENTION_DAYS) -> int:
        """清掉已终结（delivered / abandoned）的陈旧行 · Housekeeping."""
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "DELETE FROM flute_closure_outbox "
                    "WHERE status IN ('delivered', 'abandoned') AND updated_at < "
                    "datetime('now','localtime', ?)",
                    (f"-{int(retention_days)} days",),
                )
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()


def _now() -> float:
    """时钟（只用于留痕/可见面排序，**不参与幂等键** —— 键必须跨重试稳定）。"""
    return time.time()


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _self_agent_id() -> str:
    """本方 agent_id（uid，或存量回落 ``shepherd:<profile>``）· Own agent id.

    身份**只有一处出口**（:func:`shepherd.identity.agent_id`）—— 键空间的两端
    （入站置位 / 出站折叠）必须用同一个值，所以也不在这里拼。
    """
    from . import identity

    return identity.agent_id()


def _state_key(target: str, conversation_id: str = "") -> tuple:
    """状态表键 ``(规范对端键, 会话号 | "")`` · State key（键空间只有一处实现）.

    规范化**不在本模块**：一律走 :func:`shepherd.flute_target.state_key`
    （本仓反复出现的病就是「每处各写一份键」——两份必然发散）。会话未知
    ⇒ 第二维空串 = 旧槽。**本模块不另存会话表**，也不另造键。
    """
    return flute_target.state_key(
        _clean(target), conversation_id, self_agent_id=_self_agent_id()
    )


def _label(key: tuple) -> str:
    """键的可读形态（留痕 / 可见面用）· Human-readable key, e.g. ``peer@conv-1``.

    会话未知（空第二维）⇒ 只给对端名 —— 旧日志/旧用例的形态**逐字不变**。
    """
    target, conv = key if isinstance(key, tuple) else (key, "")
    return f"{target}@{conv}" if conv else str(target)


# ── 会话状态写穿（#307 只读面）· Surface write-through ─────────────────

def _surface_binding(binding: Optional[dict] = None) -> Optional[dict]:
    """写穿用的运行时目标（显式 > 回合绑定 > 进程运行时范围）· Where to write through.

    Returns: ``{"db_path", "profile_id", "turn_id"}`` 或 ``None``（无运行时目标 ⇒
    纯内存行为，与 #307 之前逐字一致）。
    """
    def _from(info: Optional[dict]) -> Optional[dict]:
        if not info:
            return None
        db = _clean(info.get("db_path"))
        if not db:
            return None
        return {
            "db_path": db,
            "profile_id": _clean(info.get("profile_id")),
            "turn_id": _clean(info.get("turn_id")),
        }

    return _from(binding) or _from(_turn_binding()) or _from(_RUNTIME_SCOPE)


def _write_surface(
    action: str,
    apply: Callable[[Any, str], Any],
    *,
    binding: Optional[dict] = None,
) -> None:
    """把一个状态迁移写穿进 ``flute_conversation_surface`` · Write one transition through.

    **失败只 warning**：不改变内存判定、不抛出、不阻塞 A2A 会话（与
    :func:`_persist_declaration` 同纪律）—— 读面因此可能少一行，但日志留痕、不静默。

    Args:
        action: 留痕用的动作名（``open`` / ``awaiting`` / ``unclosed`` / ``delete`` ...）。
        apply: ``apply(store, turn_id)`` —— 实际写库动作。
        binding: 显式运行时目标（启动补投路径用）；缺省走 :func:`_surface_binding`。
    """
    info = _surface_binding(binding)
    if not info:
        return
    try:
        store = flute_surface.SurfaceStore(
            info["db_path"], profile_id=info["profile_id"]
        )
        apply(store, info["turn_id"])
    except Exception as exc:  # noqa: BLE001 - 写穿失败不改变内存语义、不阻塞会话
        print(
            f"[flute-closure] ⚠️ 会话状态写穿失败 action={action}（内存语义照旧，"
            f"读面可能少一行）: {type(exc).__name__}: {exc}",
            flush=True,
        )


def _surface_delete(
    store: Any, key: tuple, *, states: Optional[tuple[str, ...]] = None
) -> int:
    """按状态键删行（会话未知 ⇒ 该对端全部会话，与内存的按对端兜底同口径）."""
    return store.delete(
        peer_key=key[0],
        conversation_id=key[1],
        all_conversations=not key[1],
        states=states,
    )


def hydrate_surface(profile_id: str, db_path: str) -> dict:
    """启动回灌：把持久读面读回内存（残留 ``open`` 转 ``unclosed``）· Hydrate memory.

    由网关在启动（迁移 / 收尾补投之后）调用一次：

      · ``awaiting_feedback`` ⇒ 回灌 ``_awaiting``（``surface_notice()`` 仍可见）；
      · ``unclosed`` ⇒ 回灌 ``_unclosed``（带持久化的 ``reason``）；
      · 残留 ``open`` ⇒ 上次进程在回合中中断 ⇒ 转 ``unclosed``
        （``reason='process-restart'``），避免读面永远显示「进行中」。

    多 profile 共用 ``runtime.db``：只读/只改 ``profile_id`` 这个 profile 的行。

    Returns:
        ``{"awaiting": int, "unclosed": int, "restarted": int}``（回灌计数）。
    """
    profile = _clean(profile_id)
    if not profile or not _clean(db_path):
        return {"awaiting": 0, "unclosed": 0, "restarted": 0}
    store = flute_surface.SurfaceStore(db_path, profile_id=profile)
    data = store.hydrate()
    with _LOCK:
        for rec in data["awaiting"]:
            key = (rec["peer"], rec["conversation_id"])
            if not key[0]:
                continue
            _awaiting[key] = {
                "target": key[0],
                "conversation_id": key[1],
                "story_id": rec.get("story_id", ""),
                "since": _now(),
            }
        for rec in data["unclosed"]:
            key = (rec["peer"], rec["conversation_id"])
            if not key[0]:
                continue
            _unclosed[key] = {
                "target": key[0],
                "conversation_id": key[1],
                "since": _now(),
                "reason": rec.get("reason", ""),
            }
    return {
        "awaiting": len(data["awaiting"]),
        "unclosed": len(data["unclosed"]),
        "restarted": len(data["restarted"]),
    }


# ── 回合边界 · Round boundary ─────────────────────────────────────────

def begin_round(peer: str = "", conversation_id: str = "") -> None:
    """**牧笛回合**开始：清掉**回合级**状态 ＋ 置位本轮入站归属 · Start a flute round.

    位置必须在**模型开始干活之前**（网关在 ``process()`` 之前调用）：
    上一轮崩在半路时留下的声明绝不该被本轮当成自己的 —— 那是「张冠李戴地
    替上一轮写收尾」，正是本模块要治的静默错配。

    同时清掉**工具层**的「同因连续拒绝」计数（F6）—— 那个计数器的作用域 = 一个
    回合，回合边界是它唯一的正确归属（见 ``tools/send_message._refusal_streak``）。

    Args:
        peer: 本轮入站的对端（``agent_id`` / ``display_name`` / ``dm:…``）；
            空 ⇒ 对端未知（会话表退回按对端的兜底槽 —— 出站仍**知道**自己在牧笛
            回合里，因为它由本函数置位）。
        conversation_id: 本轮入站携带的会话号（``conv-…``）—— F7：它让出站**知道**
            本回合在答哪一路会话（Hermes v4.7 §① 的会话键维度）。
    """
    _start_round(ROUND_FLUTE, peer=peer, conversation_id=conversation_id)


def begin_human_round() -> None:
    """**非牧笛回合**开始（人类 / 定时 / 执行体）：清掉回合级状态 ＋ 标「没有写者」.

    位置 = 网关的**回合边界**（``gateway/core.py::_run_processing_pipeline``，
    每条入站进管线时）与**执行内核**的回合边界（``core/kernel.py::run_execution``，
    时钟驱动的定时 / 执行体）—— 也就是「本回合不是由牧笛入站开启的」这件事**已知**
    的两个地方。两处都是**无条件**调用（不各自判一遍 —— 判据只在本模块里有一份）。

    🔴 **本回合已经是牧笛回合 ⇒ 空操作**（不降级、不清状态）：入站**由牧笛入站
    开启**时，网关管线正是跑在那一轮的上下文里（``_run_async`` 的 ``copy_context()``
    把归属交接了过来）—— 此时若把类型改成「人类」，就是**覆盖**本轮的判定
    （收尾声明会被误拒、未闭合面也会跟着错）。判「谁在跑」的地方只看一个信号源。

    为什么必须显式置位：收尾声明的有效范围 = 声明者所在回合（见模块文档头）。
    人类回合里声明收尾**没有写者** —— 旧形态下它会被登记下来、然后在下一个回合
    开始处被静默清掉（模型当时收到的是「已声明成功」）。本函数把「这个回合没有
    写者」变成**明确的事实**，声明因此能在**当下**被本地拒绝并给出正确姿势。
    """
    if round_origin() == ROUND_FLUTE:
        return  # 牧笛回合的判定归牧笛边界（本函数不覆盖）
    _start_round(ROUND_HUMAN, peer="", conversation_id="")


def end_human_round() -> None:
    """**非牧笛回合**结束：清掉本回合的入站归属与出站记录 · End a human round.

    与 :func:`begin_human_round` 成对：调用方放在 ``finally`` 里 ⇒ 正常结束、
    异常、取消三条路径都清得掉（GitHub #358 的回合级出站记录随这里清空）。

    🔴 **牧笛回合不动作**（判据与 :func:`begin_human_round` 同一个）：
    牧笛回合的收尾清空归 :func:`finalize_round` —— 两类回合各有自己的边界写者，
    本函数不越权。
    """
    if round_origin() == ROUND_FLUTE:
        return
    _end_round_inbound()


def _start_round(origin: str, *, peer: str, conversation_id: str) -> None:
    """回合开始的共同部分（两类回合只差 ``origin`` 与入站归属）· Shared round start."""
    _warn_if_dropping_declarations(origin)
    with _LOCK:
        _declarations.clear()
        _round_open.clear()
        _written.clear()
    _reset_tool_refusal_streaks()
    _bind_round_inbound(peer, conversation_id, origin)


def _warn_if_dropping_declarations(origin: str) -> None:
    """清回合级状态前：**非空**的声明表要留一条**警告级痕** · Loud, never silent.

    「静默 clear」是本卡的病灶之一：一条声明登记在**没有写者**的回合里（或牧笛
    回合崩在半路），下一个回合边界把它清掉 —— 旧形态**一行日志都没有**，事后无从
    定位（模型当时还收到了「已声明成功」）。

    这里不改变行为（回合级状态本来就该清），只把**事实**说出来：哪一条声明、
    写到哪、被哪个回合类型清掉的。
    """
    with _LOCK:
        dropped = [dict(rec) for rec in _declarations.values()]
    for rec in dropped:
        print(
            f"[flute-closure] ⚠️ 回合开始丢弃了一条**没写出的**收尾声明 "
            f"type={rec['closure_type']} → {rec['target']} "
            f"conv={rec['conversation_id'] or '-'} msg_id={rec['msg_id']} "
            f"（声明只在牧笛回合内成立：本回合 origin={origin or 'unknown'} "
            f"⇒ 没有收尾写者；声明必须落在牧笛入站开启的那个回合里）",
            flush=True,
        )


def _bind_round_inbound(peer: str, conversation_id: str, origin: str) -> None:
    """把本轮入站归属（含**回合类型**）交给工具层（唯一持有者）· Bind the round.

    懒导入避免 tools ↔ 本模块的导入环（同 :func:`conversation_for`）。绑定失败
    **不影响回合开始**（最坏是出站退回兜底表、声明闸判成「判不出」——留痕放行，
    不新造故障）。
    """
    try:
        from shepherd.tools.send_message import note_round_inbound

        note_round_inbound(
            _clean(peer), _clean(conversation_id), origin=_clean(origin)
        )
    except Exception:  # noqa: BLE001 - 归属没置上位也要让回合起得来
        pass


def _end_round_inbound() -> None:
    """回合结束：清掉本回合的入站归属（下一回合重新置位）· Clear the round binding."""
    try:
        from shepherd.tools.send_message import end_round

        end_round()
    except Exception:  # noqa: BLE001 - 清不掉不影响结算
        pass


def _reset_tool_refusal_streaks() -> None:
    """清零工具层「同因连续拒绝」计数（F6）· Reset the tool-side refusal streaks.

    懒导入避免 tools ↔ 本模块的导入环（同 :func:`conversation_for`）。
    清失败**不影响回合开始**（计数没清 ≠ 业务状态；最坏是上一个回合的计数残一次）。
    """
    try:
        from shepherd.tools.send_message import reset_refusal_streaks

        reset_refusal_streaks()
    except Exception:  # noqa: BLE001 - 计数没清也要让回合起得来
        pass


def note_open(target: str, *, conversation_id: str = "") -> None:
    """记「本轮对端在等我们」（未闭合面的候选）· Mark a round-opening peer.

    只对 :data:`ROUND_OPENING_TYPES` 的入站调用（网关侧判类型）——
    `chat` / `answer` / `deliver` 之类的通知不欠回话，不该被记成未闭合。

    F7：按**会话**记 —— 同一对端两路会话各自一条，互不覆盖。
    """
    target = _clean(target)
    if not target:
        return
    key = _state_key(target, conversation_id)
    if not key[0]:
        return
    with _LOCK:
        _round_open[key] = {
            "target": key[0],
            "conversation_id": key[1],
            "since": _now(),
        }

    # 写穿（#307）：`open`＝回合进行中。**不覆盖** `awaiting_feedback`（等对端 reply
    # 的会话在 read 面上仍显示「等对端」，不被本回合的 open 顶掉）。
    def _apply(store: Any, turn_id: str) -> None:
        existing = store.get(peer_key=key[0], conversation_id=key[1])
        if existing is not None and existing.get("state") == "awaiting_feedback":
            return
        store.upsert(
            peer_key=key[0],
            conversation_id=key[1],
            state="open",
            target=target,
            turn_id=turn_id,
        )

    _write_surface("open", _apply)


def finalize_round() -> dict:
    """回合结算：算出**未闭合**面，清掉回合级状态 · Settle the round.

    未闭合 = 「本轮对端欠回话」− 「本轮写出了收尾」− 「本轮转成了待答」。

    F7：判据按**会话**（键）比 —— 同一对端两路会话，写出一路不会把另一路
    从可见面上撤下来。

    Returns:
        ``{"written": [...], "awaiting": [...], "unclosed": [...]}`` —— 目标串列表
        （同一对端多路会话时形如 ``peer@conv-x``，见 :func:`_label`）。
    """
    with _LOCK:
        written_keys = sorted(_written)
        awaiting_keys = sorted(_awaiting)
        written = sorted(_label(k) for k in written_keys)
        awaiting = sorted(_label(k) for k in awaiting_keys)
        unclosed_keys = sorted(
            k for k in _round_open if k not in _written and k not in _awaiting
        )
        newly_unclosed: list[tuple] = []
        for key in unclosed_keys:
            entry = dict(_round_open[key])
            entry["reason"] = "no-declaration"
            if key not in _unclosed:
                newly_unclosed.append(key)
            _unclosed.setdefault(key, entry)
        # 已写出 / 已转待答 ⇒ 从未闭合面撤下（可见面必须跟着事实走）
        for key in list(_unclosed):
            if key in _written or key in _awaiting:
                _unclosed.pop(key, None)
        _round_open.clear()
        _written.clear()
    _end_round_inbound()

    # 写穿（#307）：本轮没闭合的会话 ⇒ `unclosed`（reason=no-declaration）；
    # 已写出 / 已转待答 ⇒ 撤下 `open` 与旧 `unclosed` 行（`awaiting_feedback`
    # 行由 note_awaiting 写、由 clear_awaiting 删，这里不碰）。
    for key in newly_unclosed:
        _write_surface(
            "unclosed",
            lambda store, turn_id, k=key: store.upsert(
                peer_key=k[0],
                conversation_id=k[1],
                state="unclosed",
                reason="no-declaration",
                turn_id=turn_id or "",
            ),
        )
    for key in written_keys + awaiting_keys:
        _write_surface(
            "settled",
            lambda store, turn_id, k=key: _surface_delete(
                store, k, states=("open", "unclosed")
            ),
        )
    return {
        "written": written,
        "awaiting": awaiting,
        "unclosed": sorted(_label(k) for k in unclosed_keys),
    }


# ── 声明 · Declarations ───────────────────────────────────────────────

def normalize_closure_type(closure_type: str) -> str:
    """归一收尾类型（`done` → `deliver`）；**不是收尾类型 ⇒ 空串**。

    只归一**收尾类型**：把一个 `chat` 传进来不是「归一成某个收尾」，
    而是「这不是收尾」⇒ 空串（不许猜、不许回落）。
    """
    value = _clean(closure_type)
    value = CLOSURE_ALIASES.get(value, value)
    return value if value in CLOSURE_TYPES else ""


def conversation_for(target: str) -> str:
    """该目标当前的活跃会话 id · Active conversation id for *target*.

    🔴 **唯一真源 = ``tools/send_message`` 的会话解析**（
    :func:`shepherd.tools.send_message.active_conversation`）—— 它按
    「显式给的那一个 > **本回合入站所属会话** > 按对端的兜底表」取值（F7 起
    多了中间那一维：本仓的「会话键」= 一个回合，见本模块文档头）。本模块
    **不另存一份**会话表、也**不自己折键** —— 两份必然发散（一份过期一份没过期
    ⇒ 收尾到底落哪个会话说不清）。懒导入避免 tools ↔ 本模块的导入环。
    """
    try:
        from shepherd.tools.send_message import active_conversation

        return _clean(active_conversation(target))
    except Exception:  # noqa: BLE001 - 会话表读不到 ⇒ 空串（由服务端判，不猜）
        return ""


def round_origin() -> str:
    """本回合的**类型**（``flute`` / ``human`` / 空 = 判不出）· The round's kind.

    🔴 **唯一真源 = 工具侧的回合上下文**（``tools/send_message.round_origin``）——
    与 :func:`conversation_for` 同一纪律：本模块不另存一份（两份必然发散）。
    懒导入避免 tools ↔ 本模块的导入环。
    """
    try:
        from shepherd.tools.send_message import round_origin as _round_origin

        return _clean(_round_origin())
    except Exception:  # noqa: BLE001 - 读不到 ⇒ 判不出（放行 ＋ 留痕，不猜）
        return ""


def stable_msg_id(conversation_id: str, closure_type: str, body: str) -> str:
    """出站幂等键 —— **跨重试稳定** · Stable idempotency key for one egress.

    派生自 `会话 ＋ 收尾类型 ＋ 正文`（三者都是这次交付的**事实**，不含时钟/随机）
    ⇒ 同一份交付重投多少次都是**同一把键**，服务端据此只处理一次
    （不重复落库 / 不重复投递 / 不重复推进状态）。
    """
    seed = "\x1f".join((_clean(conversation_id), _clean(closure_type), str(body or "")))
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return f"msg-{digest[:32]}"


def declare_closure(
    *,
    target: str,
    closure_type: str,
    body: str,
    conversation_id: str = "",
    story_id: str = "",
) -> dict:
    """登记一条收尾声明（**不发送**）· Record a closure declaration.

    Args:
        target: 目标会话（对端 agent_id）。
        closure_type: 收尾类型 —— :data:`CLOSURE_TYPES`（`done` 按别名归一）。
        body: 正文。
        conversation_id: 显式会话；缺省取 :func:`conversation_for`（活跃会话）。
        story_id: 可选脉络锚点。

    Returns:
        登记下来的声明记录（含派生的 :func:`stable_msg_id`）。

    Raises:
        RoundRefusal: **本回合不是牧笛回合**（→ 没有收尾写者）—— 声明的有效范围
            就是声明者所在回合（模块文档头），登记下来也永远不会被写出。
        ValueError: 目标/正文为空，或类型**不是收尾类型** —— 调用方（工具层）
            据此把**正确姿势**还给模型；静默忽略会让模型以为已经声明成功。

    🔴 **判据 = 本回合有没有收尾写者**（= :func:`round_origin`，本回合的回合类型）：

      · :data:`ROUND_FLUTE` ⇒ 登记（回合边界写出一次）
      · :data:`ROUND_HUMAN` ⇒ :class:`RoundRefusal`（本地拒 ＋ 正确姿势）
      · 空（判不出）⇒ 照同族条款 ``CA`` 的「判不出时不挡，但必须留痕」：登记
        ＋ 一条可见留痕（**绝不静默降级**）
    """
    target = _clean(target)
    body = str(body or "")
    if not target:
        raise ValueError("target 不能为空（收尾要有目标会话）")
    if not body.strip():
        raise ValueError("body 不能为空（收尾要有正文）")
    canonical = normalize_closure_type(closure_type)
    if not canonical:
        raise ValueError(
            f"`{_clean(closure_type)}` 不是收尾类型（只有 "
            f"{' / '.join(CLOSURE_TYPES)} 可声明；`done` 是 `deliver` 的别名）。"
            "其余类型（task / request / query / feedback / reply / chat）是**动作**，仍走 send_message 直发。"
        )
    # ── 投递归属的前提：声明者所在回合**有没有收尾写者** ──────────────────
    # 判据是「本回合是哪一类回合」（不是透传 origin，也不是「谁在说话」）：
    # 只有牧笛入站开启的回合会在它的边界写出收尾（`write_declared_closures`）。
    origin = round_origin()
    if origin == ROUND_HUMAN:
        raise RoundRefusal(
            "本回合**不是牧笛回合**（人类 / 定时 / 执行体回合）—— 收尾声明只在"
            "牧笛回合内成立：人类回合没有收尾写者，回合末文本**就是**回答，"
            "不需要声明。等牧笛入站开启的那一轮再声明。"
        )
    if not origin:
        # 判不出（不经回合边界的直接调用）—— 留痕放行（`CA` 条款同款纪律）
        print(
            f"[flute-closure] ⚠️ 收尾声明在**判不出回合类型**的上下文里登记了 "
            f"type={canonical} → {target}"
            f"（没有 flute/human 回合标记 ⇒ 只有牧笛回合的回合边界会写出它；"
            f"请确认这条调用发生在牧笛入站开启的回合里）",
            flush=True,
        )
    conv = _clean(conversation_id) or conversation_for(target)
    key = _state_key(target, conv)
    if not key[0]:
        raise ValueError("target 不能为空（收尾要有目标会话）")
    binding = _turn_binding()
    persist = None
    if binding:
        persist = {
            "db_path": binding["db_path"],
            "profile_id": binding["profile_id"],
            "turn_id": binding["turn_id"],
            "peer_key": key[0],
        }
    with _LOCK:
        # 「每目标至多一条」在 F7 之后判据变成「每**会话**至多一条」—— 同一对端
        # 两路会话各有各的收尾，互相不覆盖（旧口径会把第一路的声明顶掉）。
        previous = _declarations.get(key)
        count = int(previous.get("declarations", 0)) + 1 if previous else 1
        record = {
            # ⚠️ 记录里的 target 仍是**原始（去前缀后的）目标** —— 它是寻址用的
            #    收件地址（``flute_target`` 文档头：只有状态键才折键）。状态表用 key。
            "target": target,
            "closure_type": canonical,
            "body": body,
            "conversation_id": conv,
            "story_id": _clean(story_id),
            "msg_id": stable_msg_id(conv, canonical, body),
            "declarations": count,
            "since": _now(),
        }
        if persist is not None:
            # 私有台账信息：回合边界写出时据此更新 outbox（不出现在给模型看的字段里）。
            record["_persist"] = persist
        _declarations[key] = record
    if persist is not None:
        _persist_declaration(record)
    return dict(record)


def pending_declarations() -> list[dict]:
    """本轮待写出的声明（**每会话至多一条**）· Current declarations, last-wins."""
    with _LOCK:
        return [dict(rec) for rec in _declarations.values()]


def consume_declarations() -> list[dict]:
    """取走本轮全部声明（并清空）· Consume the round's declarations."""
    with _LOCK:
        records = [dict(rec) for rec in _declarations.values()]
        _declarations.clear()
        return records


def mark_written(target: str, *, conversation_id: str = "") -> None:
    """标记「收尾已写出」⇒ 该会话**闭合**（未闭合面撤下、待答清除 · 欠答案清除）· Closed.

    F7：会话已知 ⇒ **只闭合这一路**（另一路的未闭合 / 待答面照旧可见 —— 它确实
    还没收尾）；会话未知 ⇒ 按对端解（旧行为）。
    """
    target = _clean(target)
    if not target:
        return
    key = _state_key(target, conversation_id)
    if not key[0]:
        return
    known = bool(key[1])
    with _LOCK:
        _written.add(key)
        if known:
            _unclosed.pop(key, None)
            _awaiting.pop(key, None)
        else:
            # 会话未知 ⇒ 只能按对端解：该对端全部槽位一起撤（旧行为）
            for table in (_unclosed, _awaiting):
                for k in [k for k in table if k[0] == key[0]]:
                    table.pop(k, None)
    # 写穿（#307）：闭合成功 ⇒ 删行（会话未知 ⇒ 该对端全部会话，与内存同口径）
    _write_surface(
        "written", lambda store, turn_id: _surface_delete(store, key)
    )
    # F5（卡片 t_xxxxxxxx）：收尾**真的写出** ⇒ 工具侧「欠答案」标记随之清除。
    # 「拒绝时一行状态都不改」的纪律在工具层（``tools/send_message._send_flute``）——
    # 那里已**不再**提前 discard；本函数（只在投递成功后调用）才是「真写出」那一刻。
    # 懒导入避免 tools ↔ 本模块的导入环（同 :func:`conversation_for`）。
    try:
        from shepherd.tools.send_message import clear_pending_query

        clear_pending_query(target, conversation_id=key[1])
    except Exception:  # noqa: BLE001 - 清标记失败不改变「已写出」这个判定
        pass


# ── 待答（提问-作答 · 异步待答形态）· Awaiting a reply ────────────────

def note_awaiting(
    target: str, *, conversation_id: str = "", story_id: str = ""
) -> None:
    """`feedback` 已发出 ⇒ 该会话标「**待答**」并可见 · Waiting for the peer's reply.

    F7：按**会话**记 —— 同一对端两路 `feedback` 各欠各的回话（旧口径第二路会顶掉
    第一路 ⇒ 第一路的待答**永远无人解除**，而第二路解除一次就把两路一起撤下）。
    """
    target = _clean(target)
    if not target:
        return
    key = _state_key(target, conversation_id)
    if not key[0]:
        return
    with _LOCK:
        _awaiting[key] = {
            "target": key[0],
            "conversation_id": key[1],
            "story_id": _clean(story_id),
            "since": _now(),
        }
        _unclosed.pop(key, None)

    # 写穿（#307）：`feedback` 已发出 ⇒ `awaiting_feedback`（覆盖 open / unclosed）
    _write_surface(
        "awaiting",
        lambda store, turn_id: store.upsert(
            peer_key=key[0],
            conversation_id=key[1],
            state="awaiting_feedback",
            target=target,
            story_id=_clean(story_id),
            turn_id=turn_id,
        ),
    )


def clear_awaiting(target: str, *, conversation_id: str = "") -> bool:
    """对端 `reply` 到达 ⇒ 解除「待答」（下一回合继续）· The reply arrived.

    F7：会话已知 ⇒ 只解除**这一路**；会话未知 ⇒ 按对端解（该对端全部槽位，旧行为）。

    Returns: 是否真的清掉了一条（``False`` = 本来就不在等 —— 只留痕，不报错）。
    """
    target = _clean(target)
    if not target:
        return False
    key = _state_key(target, conversation_id)
    if not key[0]:
        return False
    with _LOCK:
        if key[1]:
            dropped = _awaiting.pop(key, None) is not None
        else:
            removed = [k for k in _awaiting if k[0] == key[0]]
            for k in removed:
                _awaiting.pop(k, None)
            dropped = bool(removed)
    if dropped:
        # 写穿（#307）：待答解除 ⇒ 删 `awaiting_feedback` 行（`unclosed` 行不动 ——
        # 内存也只弹 `_awaiting`，同一口径）
        _write_surface(
            "awaiting-cleared",
            lambda store, turn_id: _surface_delete(
                store, key, states=("awaiting_feedback",)
            ),
        )
    return dropped


def awaiting_sessions() -> list[dict]:
    """当前「待答」清单（可查）· Sessions waiting for a reply."""
    with _LOCK:
        return [dict(rec) for rec in _awaiting.values()]


def unclosed_sessions() -> list[dict]:
    """当前「未闭合」清单（可查）· Sessions left visible without a closure."""
    with _LOCK:
        return [dict(rec) for rec in _unclosed.values()]


# ── 收尾单一写者 · The single writer at the round boundary ───────────

def _result_ok(result: Any) -> tuple[bool, str]:
    """把投递结果归一成 ``(是否成功, 错误)``（``SendResult`` / 列表 / ``bool``）."""
    if isinstance(result, bool):
        return result, ""
    if isinstance(result, (list, tuple)):
        if not result:
            return False, "no delivery result"
        oks = [bool(getattr(r, "success", False)) for r in result]
        error = next(
            (str(getattr(r, "error", "") or "") for r in result
             if not getattr(r, "success", False)),
            "",
        )
        return all(oks), error
    if result is None:
        return False, "no delivery result"
    return bool(getattr(result, "success", False)), str(getattr(result, "error", "") or "")


def _persist_declaration(record: dict) -> None:
    """把一条声明写进 outbox（失败只留痕，不挡声明生效）· Persist a pending declaration."""
    info = record.get("_persist") or {}
    if not info:
        return
    try:
        ClosureOutbox(info["db_path"]).record_pending(
            profile_id=info["profile_id"],
            peer_key=info["peer_key"],
            target=record.get("target", ""),
            conversation_id=record.get("conversation_id", ""),
            closure_type=record.get("closure_type", ""),
            body=record.get("body", ""),
            story_id=record.get("story_id", ""),
            msg_id=record.get("msg_id", ""),
            turn_id=info["turn_id"],
        )
    except Exception as exc:  # noqa: BLE001 - 落库失败不改变内存里的声明
        print(
            f"[flute-closure] ⚠️ 收尾声明落库失败（内存声明照旧成立；本回合被中断将无法补投）: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )


def _persist_outcome(record: dict, *, ok: bool, error: str) -> None:
    """回合边界写出的结局回写 outbox（成功 ⇒ delivered；失败 ⇒ attempts+1）· Write back."""
    info = record.get("_persist") or {}
    if not info:
        return
    try:
        outbox = ClosureOutbox(info["db_path"])
        kwargs = {
            "profile_id": info["profile_id"],
            "peer_key": info["peer_key"],
            "conversation_id": record.get("conversation_id", ""),
            "msg_id": record.get("msg_id", ""),
        }
        if ok:
            outbox.mark_delivered(**kwargs)
        else:
            outbox.note_failure(**kwargs, error=error or "delivery failed")
    except Exception as exc:  # noqa: BLE001 - 状态回写失败不改变本轮投递结局
        print(
            f"[flute-closure] ⚠️ 收尾声明状态回写 outbox 失败（内存结局照旧）: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )


def _note_unclosed(
    key: tuple, reason: str, *, binding: Optional[dict] = None
) -> None:
    """把会话放回未闭合可见面（补投失败时让下一回合看得见）· Mark visible unclosed."""
    with _LOCK:
        _unclosed[key] = {
            "target": key[0],
            "conversation_id": key[1],
            "since": _now(),
            "reason": reason,
        }
    # 写穿（#307）—— 补投路径没有回合上下文 ⇒ 由调用方显式给运行时目标
    _write_surface(
        "unclosed",
        lambda store, turn_id: store.upsert(
            peer_key=key[0],
            conversation_id=key[1],
            state="unclosed",
            reason=reason,
            turn_id=turn_id,
        ),
        binding=binding,
    )


def _clear_unclosed(key: tuple, *, binding: Optional[dict] = None) -> None:
    with _LOCK:
        _unclosed.pop(key, None)
        _awaiting.pop(key, None)
    # 写穿（#307）：补投成功 ⇒ 该会话闭合（删行）
    _write_surface(
        "closed",
        lambda store, turn_id: _surface_delete(store, key),
        binding=binding,
    )


async def write_declared_closures(
    deliver: Callable[[dict], Awaitable[Any]],
) -> list[dict]:
    """回合边界**唯一写者**：把本轮声明各投**一次** · The single closure writer.

    规则（设计 §3.1 / §3.2 / §3.4）：

      - **每目标至多一条**（声明表同键覆盖 = 最后一次为准 ⇒ 结构上不可能双写）
      - **没有声明 ⇒ 一条都不发**（不做任何推断、不留兜底）
      - **失败即失败**：投递没成功就**不标已写** ⇒ 会话留在未闭合可见面，
        下一轮可重投；重投带**同一把** ``msg_id``，服务端只处理一次
      - 投递走**调用方注入**的出口（网关侧 = 本仓投递引擎）—— 本模块不自己开第二
        条出站路径（否则署名 / 登记 / 重试三件事必然漏一处）

    Args:
        deliver: 异步出口 ``deliver(record) -> SendResult | list[SendResult] | bool``。

    Returns:
        每目标一条结果 ``{...声明, ok, error}``（供留痕与测试断言）。
    """
    outcomes: list[dict] = []
    for record in consume_declarations():
        try:
            result = await deliver(record)
            ok, error = _result_ok(result)
        except Exception as exc:  # noqa: BLE001 - 单条投递炸了不影响其余
            ok, error = False, f"{type(exc).__name__}: {exc}"
        if ok:
            mark_written(record["target"], conversation_id=record["conversation_id"])
            _persist_outcome(record, ok=True, error="")
            print(
                f"[flute-closure] 收尾已写出 type={record['closure_type']} "
                f"→ {record['target']} msg_id={record['msg_id']} "
                f"conv={record['conversation_id'] or '-'}",
                flush=True,
            )
        else:
            _persist_outcome(record, ok=False, error=error or "delivery failed")
            print(
                f"[flute-closure] ⛔ 收尾写出失败（**不标已写**，会话仍未闭合）"
                f" type={record['closure_type']} → {record['target']} "
                f"msg_id={record['msg_id']}: {error or 'delivery failed'}",
                flush=True,
            )
        outcomes.append({**record, "ok": ok, "error": error})
    return outcomes


# ── 启动补投 · Replay after restart (GitHub #306) ─────────────────────

async def replay_pending_closures(
    deliver: Callable[[dict], Awaitable[Any]],
    *,
    db_path: str,
    profile_id: str,
    max_attempts: int = OUTBOX_MAX_ATTEMPTS,
) -> list[dict]:
    """启动时补投「被中断回合」里已声明但没写出的收尾 · Replay interrupted closures.

    判据（逐条）:

      - **只补 ``interrupted`` 回合**：outbox 行经 ``turn_journal`` 关联到本轮
        ``turn_id``；``completed`` 的行属于「边界已跑过」的历史，不重放；
        ``in_flight`` 的行由既有启动对账（GitHub #301 作用域 + 陈旧窗口）决定
        何时标 ``interrupted``。
      - **同一把幂等键**：补投沿用 outbox 里存的 ``msg_id``（= :func:`stable_msg_id`），
        与回合边界写出时的那一把**逐字相同** ⇒ 服务端同键只处理一次，重投安全。
      - **重试有界**：每次补投失败 ⇒ ``attempts+1`` + 记 ``last_error``，行留
        ``pending``（下次启动再试）；达到 ``max_attempts`` ⇒ ``abandoned``，
        会话进**未闭合可见面**（下一回合模型看得见「还欠一条收尾」）。
      - **成功即闭合**：写成功 ⇒ ``delivered``，从可见面撤下；再跑一次不会重复发。

    Args:
        deliver: 与回合边界同一个异步出口（本仓 = ``_deliver_out_async``，带
            ``platform_payload`` 的协议事实）。
        db_path: ``runtime.db`` 路径（outbox 表所在库）。
        profile_id: 本进程负责的 profile（共享 runtime.db 时只补自己的行）。
        max_attempts: 补投次数上限。

    Returns:
        每行一条结果 ``{...声明, ok, error}``（供留痕与测试断言）。
    """
    profile = _clean(profile_id)
    if not db_path or not profile:
        return []
    # 写穿（#307）：补投路径跑在启动线程（无回合上下文）⇒ 显式给出运行时目标
    replay_binding = {
        "db_path": db_path, "profile_id": profile, "turn_id": "",
    }
    outbox = ClosureOutbox(db_path)
    try:
        outbox.prune()
    except sqlite3.Error:
        pass
    outcomes: list[dict] = []
    for row in outbox.pending_for_interrupted_turns(profile):
        conv = str(row.get("conversation_id") or "")
        peer_key = str(row.get("peer_key") or "")
        msg_id = str(row.get("msg_id") or "")
        key = (peer_key, conv)
        record = {
            "target": str(row.get("target") or ""),
            "closure_type": str(row.get("closure_type") or ""),
            "body": str(row.get("body") or ""),
            "conversation_id": conv,
            "story_id": str(row.get("story_id") or ""),
            "msg_id": msg_id,
            "declarations": 1,
            "since": _now(),
            "replayed": True,
        }
        attempts = int(row.get("attempts") or 0)
        if attempts >= int(max_attempts):
            outbox.mark_abandoned(
                profile_id=profile, peer_key=peer_key,
                conversation_id=conv, msg_id=msg_id,
            )
            _note_unclosed(key, "replay-abandoned", binding=replay_binding)
            print(
                f"[flute-closure] ⛔ 启动补投放弃（{attempts}/{max_attempts} 次均失败）"
                f" type={record['closure_type']} → {record['target']} msg_id={msg_id}"
                f" conv={conv or '-'}",
                flush=True,
            )
            outcomes.append({
                **record, "ok": False,
                "error": str(row.get("last_error") or "max attempts reached"),
                "attempts": attempts, "status": "abandoned",
            })
            continue
        try:
            result = await deliver(record)
            ok, error = _result_ok(result)
        except Exception as exc:  # noqa: BLE001 - 单条补投炸了不影响其余
            ok, error = False, f"{type(exc).__name__}: {exc}"
        if ok:
            outbox.mark_delivered(
                profile_id=profile, peer_key=peer_key,
                conversation_id=conv, msg_id=msg_id,
            )
            _clear_unclosed(key, binding=replay_binding)
            print(
                f"[flute-closure] ♻️ 启动补投成功：被中断回合的收尾已写出"
                f" type={record['closure_type']} → {record['target']} msg_id={msg_id}"
                f" conv={conv or '-'}",
                flush=True,
            )
            outcomes.append({**record, "ok": True, "error": ""})
            continue
        state = outbox.note_failure(
            profile_id=profile, peer_key=peer_key, conversation_id=conv,
            msg_id=msg_id, error=error or "delivery failed",
            max_attempts=max_attempts,
        )
        _note_unclosed(key, "replay-failed", binding=replay_binding)
        print(
            f"[flute-closure] ⛔ 启动补投失败（会话仍未闭合，留在未闭合可见面）"
            f" type={record['closure_type']} → {record['target']} msg_id={msg_id}"
            f" attempts={state['attempts']}/{max_attempts} status={state['status']}"
            f" error={error or 'delivery failed'}",
            flush=True,
        )
        outcomes.append({
            **record, "ok": False, "error": error,
            "attempts": state["attempts"], "status": state["status"],
        })
    return outcomes


# ── 可见面 · The visible surface ──────────────────────────────────────

def visible_surface() -> dict:
    """未闭合可见面：**可查**（状态页 / 排查 / 测试）· Queryable surface."""
    return {
        "awaiting": awaiting_sessions(),
        "unclosed": unclosed_sessions(),
    }


def surface_notice() -> str:
    """注入下一轮上下文的**一行**（无事 ⇒ 空串，零 token 成本）· Context notice.

    与适配器的协商注入同一形态：异常态才给一行，正常态是空串。
    机器可读格式（与 ``_local_injection_line`` 一致）—— 故不进 locales。

    F7：会话已知 ⇒ 写成 ``对端@会话号``（同一对端两路会话必须**看得出是两路**，
    否则模型只看到重复的名字，改不了「哪一路还欠着」）。
    """
    surface = visible_surface()
    parts: list[str] = []
    if surface["awaiting"]:
        parts.append(
            "待答=" + ",".join(_label((r["target"], r.get("conversation_id", "")))
                              for r in surface["awaiting"])
        )
    if surface["unclosed"]:
        parts.append(
            "未闭合=" + ",".join(_label((r["target"], r.get("conversation_id", "")))
                                for r in surface["unclosed"])
        )
    if not parts:
        return ""
    return (
        "[flute-closure] "
        + " · ".join(parts)
        + " ⇒ 收尾（deliver/answer）用 declare_closure 声明，框架在回合边界写一次；"
        "不声明 ⇒ 本轮不写"
    )


def reset_state() -> None:
    """清空全部状态（**测试用**；生产路径只有回合级清空）· Test hook.

    F7：连**本回合的入站归属**一起清 —— 它是进程级状态，测试之间不该串味
    （生产路径由 ``begin_round`` / ``finalize_round`` 成对置位与清空）。
    """
    with _LOCK:
        _declarations.clear()
        _round_open.clear()
        _written.clear()
        _awaiting.clear()
        _unclosed.clear()
    _TURN_BINDING.set(None)
    _end_round_inbound()
    configure_runtime(db_path="", profile_id="")
