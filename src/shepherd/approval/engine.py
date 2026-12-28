"""审批引擎层 · Approval Engine — platform-agnostic, business-agnostic.

牧羊人审批层 · Shepherd approval layer:
- 引擎管状态机 + SQLite 持久化 + 等待/解锁 + 超时（fail-closed）
- 适配器管前端渲染（卡片）+ 事件翻译（回调 → 决策）
- 业务只管申请（action/target/risk_level/context）

对齐 Hermes `tools/approval.py` 的引擎-适配器架构，差异：
- Hermes 状态在内存 dict（重启丢失）；Shepherd 落 SQLite（可审计、可恢复）
- 决策语义：approve/reject 二元（二期再引入 approve_session）

跨线程等待机制（重要 · Important）:
run_feishu 每条消息在独立线程 + asyncio.run()，卡片回调在 SDK 线程，
asyncio.Event 跨事件循环不可用。因此用 threading.Event：
- request()  → await asyncio.to_thread(event.wait, timeout)   # executor 线程等待
- resolve()  → event.set()                                    # 任意线程可 set，线程安全
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from shepherd import paths

# ── 默认数据库路径 · Default DB path ──
# **单一真源**：审批库与流程库是同一个文件，路径只从 `paths` 出口取
# （`$SHEPHERD_HOME/data/flow.db`，`SHEPHERD_FLOW_DB_PATH` 覆盖）。
# 此处**禁止**再手拼 `~/.shepherd/...`：那会让 `SHEPHERD_HOME` 只搬走一半数据
# （记忆库/运行时库搬了、审批库没搬），且全新机器上父目录根本不存在 ⇒
# 首次启动 `unable to open database file`。


class ApprovalStorageError(RuntimeError):
    """审批库不可用 —— 配置类错误（文案可直接照做：说清路径 + 给一行修法）。"""


def default_db_path() -> str:
    """返回审批库路径（与 flow.db 同一文件）· Flow DB path from the single outlet."""
    return paths.get_flow_db_path()


# ── 常量 · Constants ──
VALID_RISK_LEVELS = ("P0", "P1", "P2")
VALID_DECISIONS = ("approve", "reject")
VALID_STATUSES = ("pending", "approved", "rejected", "timeout")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS approval_requests (
    id            TEXT PRIMARY KEY,        -- approval_id
    action        TEXT NOT NULL,           -- 动作类型: story.delete / config.modify / skill.delete ...
    target        TEXT NOT NULL DEFAULT '',-- 目标描述: "Story xxx" / "config.yaml 的 api_key"
    risk_level    TEXT NOT NULL DEFAULT 'P1',  -- P0 强制 / P1 默认 / P2 记录
    requester     TEXT NOT NULL DEFAULT '',-- 发起方: agent:<profile> / user:<id>
    chat_id       TEXT NOT NULL DEFAULT '',-- 来源会话（回执用）
    status        TEXT NOT NULL DEFAULT 'pending',  -- pending/approved/rejected/timeout
    decision      TEXT NOT NULL DEFAULT '',-- approve/reject
    decided_by    TEXT NOT NULL DEFAULT '',-- 决策人机器键（飞书 open_id / 机器键，审计精确回查用）
    decided_by_name TEXT NOT NULL DEFAULT '',-- 决策人名字**快照**（展示用）
    context       TEXT NOT NULL DEFAULT '',-- JSON 扩展（业务上下文，用于执行或审计）
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    resolved_at   TEXT,
    decided_by_uid TEXT NOT NULL DEFAULT ''-- 0.8.0 · #405 决策时规范人类 uid 快照（'' = 未解析 / 机器键 / 歧义）
);
CREATE INDEX IF NOT EXISTS idx_approval_status ON approval_requests(status, created_at);
"""


def _now() -> str:
    """本地时间字符串 · Local time string (aligned with SQLite datetime('now','localtime'))."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _merge_decided_identity(context_text: str, decided_identity: dict) -> str:
    """把 ``decided_identity`` 合并进 context JSON（既有 key 原样保留）.

    0.8.0 · #405 §5.4：证据写 ``context.decided_identity``，不改任何既有 key；
    原 context 不是对象 / JSON 坏了 ⇒ 从空对象起（不丢新证据）。
    """
    payload: dict[str, Any] = {}
    if context_text:
        try:
            parsed = json.loads(context_text)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            payload = parsed
    payload["decided_identity"] = decided_identity
    return json.dumps(payload, ensure_ascii=False)


@dataclass
class ApprovalRequest:
    """审批请求 · Approval request record."""
    id: str
    action: str
    target: str = ""
    risk_level: str = "P1"
    requester: str = ""
    chat_id: str = ""
    status: str = "pending"
    decision: str = ""
    decided_by: str = ""       # 机器键（open_id / 机器键），审计用
    decided_by_name: str = ""  # 名字快照（展示用）；空串 = 本列之前的老行
    decided_by_uid: str = ""   # 规范人类 uid 快照（0.8.0 · #405）；空串 = 未解析 / 老行
    context: str = ""          # JSON string
    created_at: str = ""
    resolved_at: str = ""

    def context_dict(self) -> dict:
        """解析 context JSON · Parse context JSON payload."""
        if not self.context:
            return {}
        try:
            return json.loads(self.context)
        except (json.JSONDecodeError, TypeError):
            return {}

    def is_pending(self) -> bool:
        return self.status == "pending"

    def approved(self) -> bool:
        return self.status == "approved"

    def rejected(self) -> bool:
        return self.status == "rejected"

    def timed_out(self) -> bool:
        return self.status == "timeout"


def _unusable_message(detail: str, exc_detail: str) -> str:
    """「审批库不可用」的人话 —— 说清路径 + 一行修法（照做就能修好）。"""
    data_dir = os.path.join(paths.get_shepherd_home(), "data")
    return (
        f"审批库不可用：{detail}（{exc_detail}）。"
        f"审批库与流程库共用 {os.path.join(data_dir, 'flow.db')}"
        f"（当前 SHEPHERD_HOME={paths.get_shepherd_home()}）。"
        f"补法：mkdir -p {data_dir} && chmod 700 {data_dir}"
        f"（或设 SHEPHERD_FLOW_DB_PATH 指向可写路径）。"
    )


def _ensure_parent_dir(path: str) -> None:
    """建库前保证父目录存在 · Ensure the DB's parent dir exists.

    SQLite **不会**创建父目录 —— 全新机器上 `$SHEPHERD_HOME/data` 不存在时
    `sqlite3.connect` 直接 `unable to open database file`（首次启动即崩的根因）。
    这里只建目录、**不改**既有目录的权限（`exist_ok=True` 对已存在目录不 chmod），
    失败则抛人话错误（说清路径 + 修法），不把裸 `OSError` 抛给上层。
    """
    parent = os.path.dirname(os.path.abspath(os.path.expanduser(path)))
    if not parent:
        return
    try:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise ApprovalStorageError(
            _unusable_message(f"无法创建数据目录 {parent}", str(exc))
        ) from exc


def _connect(db_path: str | None = None) -> sqlite3.Connection:
    """打开 SQLite 连接 · Open SQLite connection (WAL).

    父目录先建；建目录 / 打开失败 ⇒ :class:`ApprovalStorageError`（人话：路径 + 修法），
    **不**把裸 `OperationalError` 抛给上层 —— 那条英文报错完全看不出该做什么。
    """
    path = os.path.expanduser(db_path or default_db_path())
    _ensure_parent_dir(path)
    try:
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError as exc:
        raise ApprovalStorageError(
            _unusable_message(f"无法打开数据库 {path}", str(exc))
        ) from exc
    return conn


def _ensure_schema_on(conn: sqlite3.Connection) -> None:
    """建表 + **老库补列**（``CREATE TABLE IF NOT EXISTS`` 对已存在的表不补列）.

    ``decided_by_name``（043）与 ``decided_by_uid``（071）都是纯增量列：新库由
    ``SCHEMA_SQL`` 直接带出来，老库靠这里的 ``ALTER TABLE ADD COLUMN``（幂等：先查
    ``PRAGMA table_info``）。
    🔴 生产 flow.db 的**同一条 DDL** 还写在 ``flow/db.py::_RUNTIME_COLUMN_DDL``
       与 ``migrations/043_approval_decided_by_name.sql`` /
       ``migrations/071_approval_decided_by_uid.sql`` —— 改一处要改四处。
    """
    conn.executescript(SCHEMA_SQL)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(approval_requests)")}
    for column, ddl in (
        ("decided_by_name", "decided_by_name TEXT NOT NULL DEFAULT ''"),
        ("decided_by_uid", "decided_by_uid TEXT NOT NULL DEFAULT ''"),
    ):
        if column in columns:
            continue
        conn.execute(f"ALTER TABLE approval_requests ADD COLUMN {ddl}")
    conn.commit()


def ensure_schema(db_path: str | None = None) -> None:
    """确保 approval_requests 表存在 · Ensure approval_requests table exists.

    flow.db 的初始化 / 迁移入口之一（审批表与 flow.db 同库）：在**任何 DDL 之前**
    调用基线检测闸门。``unsupported`` / ``unknown`` 立即抛 ``schema_unsupported``，
    不建表、不补列。

    ``fresh``（空库 / 新库）不在这里只建 ``approval_requests`` 一张半截表 ——
    交给 :func:`shepherd.flow.db.ensure_schema` 建到完整 latest schema，否则后续
    ``flow.db.ensure_schema()`` 会把「只有审批表」的库判成 ``unknown``。
    """
    from shepherd.paths import get_flow_db_path
    from shepherd.schema_baseline import STATE_FRESH, check_flow_schema_supported

    path = os.path.expanduser(db_path or default_db_path() or get_flow_db_path())
    detection = check_flow_schema_supported(path)
    if detection.state == STATE_FRESH:
        from shepherd.flow import db as flow_db

        _ensure_parent_dir(path)
        try:
            flow_db.ensure_schema(path)
        except sqlite3.OperationalError as exc:
            raise ApprovalStorageError(
                _unusable_message(f"无法打开数据库 {path}", str(exc))
            ) from exc
        return
    conn = _connect(path)
    try:
        _ensure_schema_on(conn)
    finally:
        conn.close()


def ensure_schema_on(conn: sqlite3.Connection) -> None:
    """在**已打开的连接**上建表/补列 · Ensure the table on an open connection.

    给 ``flow/db.py::ensure_schema()`` 复用：``approval_requests`` 与 flow.db 同库，
    DDL 归审批引擎所有 —— 让 flow.db 再抄一份必然漂移（类型/默认值悄悄分叉，
    只在生产暴露）。所以那边**请引擎自愈**，而不是自己写第二份 ``CREATE TABLE``。
    """
    _ensure_schema_on(conn)


def _row_to_request(row: sqlite3.Row) -> ApprovalRequest:
    return ApprovalRequest(
        id=row["id"],
        action=row["action"],
        target=row["target"] if "target" in row.keys() else "",
        risk_level=row["risk_level"] if "risk_level" in row.keys() else "P1",
        requester=row["requester"] if "requester" in row.keys() else "",
        chat_id=row["chat_id"] if "chat_id" in row.keys() else "",
        status=row["status"] if "status" in row.keys() else "pending",
        decision=row["decision"] if "decision" in row.keys() else "",
        decided_by=row["decided_by"] if "decided_by" in row.keys() else "",
        decided_by_name=(
            row["decided_by_name"] if "decided_by_name" in row.keys() else ""
        ),
        decided_by_uid=(
            row["decided_by_uid"] if "decided_by_uid" in row.keys() else ""
        ),
        context=row["context"] if "context" in row.keys() else "",
        created_at=row["created_at"] if "created_at" in row.keys() else "",
        resolved_at=row["resolved_at"] if "resolved_at" in row.keys() else "",
    )


class ApprovalEngine:
    """通用审批引擎 · Generic approval engine.

    状态机 · State machine: pending → approved / rejected / timeout
    API（async）: request / resolve; 同步查询: get / list_pending / has_pending
    """

    def __init__(self, db_path: str | None = None):
        self._db_path = db_path or default_db_path()
        # approval_id → threading.Event（跨线程解锁；resolve set 后 pop，防泄漏）
        self._events: dict[str, threading.Event] = {}
        self._events_lock = threading.Lock()
        # approval_id → TTL Timer（open_request 不等待决策时负责兜底过期）
        self._timers: dict[str, threading.Timer] = {}
        ensure_schema(self._db_path)

    # ── 等待机制 · Waiting mechanism ──

    def _get_event(self, approval_id: str) -> threading.Event:
        with self._events_lock:
            if approval_id not in self._events:
                self._events[approval_id] = threading.Event()
            return self._events[approval_id]

    def _set_event(self, approval_id: str) -> None:
        """解锁等待方 · Unblock waiter (resolve 后调用)."""
        with self._events_lock:
            ev = self._events.pop(approval_id, None)
        if ev is not None:
            ev.set()

    # ── 核心异步 API · Core async API ──

    async def open_request(
        self,
        action: str,
        target: str,
        *,
        risk_level: str = "P1",
        requester: str = "",
        chat_id: str = "",
        context: dict | None = None,
        timeout: int | float = 600,
        adapter: Any | None = None,
    ) -> ApprovalRequest:
        """**只发卡、不等待**的审批请求 · Open an approval without blocking.

        用于「人类说一句验收 / 归档，卡片先弹出来」这类交互：调用方要的是
        **卡片已经发出**这一事实，而不是在工具线程里挂起十分钟。决策由卡片
        回调落地（``story.complete`` 的验收动作在回调侧执行）。

        与 :meth:`request` 的差别：
        - 本方法返回时状态仍是 ``pending``（发送成功）或 ``timeout``（发送失败）；
        - 通过 ``threading.Timer`` 在 TTL 到点后把仍 pending 的记录标 timeout，
          防止没人理会的卡永久占住 ``has_pending``。
        """
        if risk_level not in VALID_RISK_LEVELS:
            raise ValueError(f"invalid risk_level: {risk_level!r} (valid: {VALID_RISK_LEVELS})")

        approval_id = f"apv-{uuid.uuid4().hex[:8]}"
        req = ApprovalRequest(
            id=approval_id,
            action=action,
            target=target,
            risk_level=risk_level,
            requester=requester,
            chat_id=chat_id,
            context=json.dumps(context, ensure_ascii=False) if context else "",
            created_at=_now(),
        )
        self._insert(req)

        # 必须先创建 event 再渲染（保证回调 resolve 晚于 event 创建）
        self._get_event(approval_id)

        if adapter is not None:
            try:
                sent = await adapter.send_approval_request(chat_id, req)
                if not sent:
                    print(
                        f"[approval] adapter send returned False, fail-closed: {approval_id}",
                        flush=True,
                    )
                    self._mark_timeout(approval_id)
                    self._set_event(approval_id)
                    return self.get(approval_id) or req
            except Exception as exc:
                print(
                    f"[approval] adapter send failed, fail-closed: {approval_id}: {exc}",
                    flush=True,
                )
                self._mark_timeout(approval_id)
                self._set_event(approval_id)
                return self.get(approval_id) or req

        if timeout and timeout > 0:
            timer = threading.Timer(
                float(timeout), self._expire_open_request, args=(approval_id,)
            )
            timer.daemon = True
            self._timers[approval_id] = timer
            timer.start()
        return self.get(approval_id) or req

    def _expire_open_request(self, approval_id: str) -> None:
        """TTL 到点：只把仍 pending 的 ``open_request`` 标 timeout。"""
        self._timers.pop(approval_id, None)
        current = self.get(approval_id)
        if current is not None and current.is_pending():
            self._mark_timeout(approval_id)
        # 没有等待方（open_request 不阻塞），但 event 仍要清掉，避免长期占内存
        self._set_event(approval_id)

    async def request(
        self,
        action: str,
        target: str,
        *,
        risk_level: str = "P1",
        requester: str = "",
        chat_id: str = "",
        context: dict | None = None,
        timeout: int | float = 600,
        adapter: Any | None = None,
    ) -> ApprovalRequest:
        """申请审批 · Request approval.

        流程 · Flow:
        1. 落库 pending
        2. adapter.send_approval_request(chat_id, req) 渲染前端（发送失败 → fail-closed 立即 timeout）
        3. 挂起等待（threading.Event + to_thread，超时 TTL → timeout，fail-closed）

        返回最终状态（pending 等待中返回的是审批记录；超时返回 status='timeout'）。
        """
        if risk_level not in VALID_RISK_LEVELS:
            raise ValueError(f"invalid risk_level: {risk_level!r} (valid: {VALID_RISK_LEVELS})")

        approval_id = f"apv-{uuid.uuid4().hex[:8]}"
        req = ApprovalRequest(
            id=approval_id,
            action=action,
            target=target,
            risk_level=risk_level,
            requester=requester,
            chat_id=chat_id,
            context=json.dumps(context, ensure_ascii=False) if context else "",
            created_at=_now(),
        )
        self._insert(req)

        # 必须先创建 event 再渲染（保证回调 resolve 晚于 event 创建）
        event = self._get_event(approval_id)

        # 渲染前端 · Render frontend
        if adapter is not None:
            try:
                sent = await adapter.send_approval_request(chat_id, req)
                if not sent:
                    # 发送失败 → fail-closed：不等待，立即置 timeout
                    print(f"[approval] adapter send returned False, fail-closed: {approval_id}", flush=True)
                    self._mark_timeout(approval_id)
                    return self.get(approval_id) or req
            except Exception as exc:
                print(f"[approval] adapter send failed, fail-closed: {approval_id}: {exc}", flush=True)
                self._mark_timeout(approval_id)
                return self.get(approval_id) or req

        # 挂起等待 · Wait for resolution (cross-thread safe)
        try:
            await asyncio.to_thread(event.wait, timeout)
        except Exception:
            pass  # 超时 / loop 关闭都以 DB 状态为准

        fresh = self.get(approval_id)
        if fresh is None:
            return req
        if fresh.is_pending():
            # 超时 TTL 到仍未决策 → fail-closed
            self._mark_timeout(approval_id)
            fresh = self.get(approval_id) or fresh
        return fresh

    async def resolve(
        self,
        approval_id: str,
        decision: str,
        decided_by: str = "",
        decided_by_name: str = "",
        decided_by_uid: str = "",
        decided_identity: dict | None = None,
    ) -> bool:
        """决策审批 · Resolve approval (approve/reject).

        返回是否通过（decision == 'approve' 且成功解析）。
        校验状态为 pending，否则返回 False（不改变状态）。

        ``decided_by`` 是**机器键**（飞书 open_id / 机器键）：审计按它精确回查，
        语义不变、不回填。``decided_by_name`` 是决策当时的**名字快照**（展示用），
        解析不到名字时由调用方传掩码；老行没有它就是空串 ⇒ 渲染侧实时解析。

        0.8.0 · #405：``decided_by_uid`` 是决策时的**规范人类 uid 快照**
        （``''`` = 未解析 / 机器键 / 歧义 —— 不猜，调用方解析好再传）；
        ``decided_identity`` 是解析证据 dict，合并进 ``context.decided_identity``
        （既有 key 原样保留）。状态迁移是 ``UPDATE … WHERE id = ? AND status =
        'pending'`` + rowcount 检查：重复 / 并发决策不会覆盖已落的双键。
        """
        if decision not in VALID_DECISIONS:
            raise ValueError(f"invalid decision: {decision!r} (valid: {VALID_DECISIONS})")

        conn = _connect(self._db_path)
        try:
            row = conn.execute(
                "SELECT * FROM approval_requests WHERE id = ?", (approval_id,)
            ).fetchone()
            if row is None or row["status"] != "pending":
                return False
            context_text = row["context"] if "context" in row.keys() else ""
            if decided_identity is not None:
                context_text = _merge_decided_identity(context_text, decided_identity)
            new_status = "approved" if decision == "approve" else "rejected"
            cur = conn.execute(
                "UPDATE approval_requests SET status = ?, decision = ?, decided_by = ?, "
                "decided_by_name = ?, decided_by_uid = ?, context = ?, resolved_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (
                    new_status,
                    decision,
                    decided_by,
                    decided_by_name,
                    str(decided_by_uid or ""),
                    context_text,
                    _now(),
                    approval_id,
                ),
            )
            if cur.rowcount == 0:
                # 并发 / 重复决策：状态已被别人迁走 ⇒ 不覆盖它的双键、不 set event。
                conn.rollback()
                return False
            conn.commit()
        finally:
            conn.close()

        # 先更新 DB 再 set：保证等待方醒来读到的是最新状态
        timer = self._timers.pop(approval_id, None)
        if timer is not None:
            timer.cancel()
        self._set_event(approval_id)
        return decision == "approve"

    # ── 同步查询 · Sync queries ──

    def get(self, approval_id: str) -> ApprovalRequest | None:
        """按 ID 查询 · Get by approval_id."""
        conn = _connect(self._db_path)
        try:
            row = conn.execute(
                "SELECT * FROM approval_requests WHERE id = ?", (approval_id,)
            ).fetchone()
        finally:
            conn.close()
        return _row_to_request(row) if row else None

    def list_pending(self, action: str | None = None) -> list[ApprovalRequest]:
        """列出待处理审批 · List pending approvals (optionally filtered by action)."""
        conn = _connect(self._db_path)
        try:
            if action:
                rows = conn.execute(
                    "SELECT * FROM approval_requests WHERE status = 'pending' AND action = ? ORDER BY created_at",
                    (action,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM approval_requests WHERE status = 'pending' ORDER BY created_at"
                ).fetchall()
        finally:
            conn.close()
        return [_row_to_request(r) for r in rows]

    def has_pending(self, action: str, target: str) -> bool:
        """防重复申请 · Check if a pending approval exists for (action, target)."""
        conn = _connect(self._db_path)
        try:
            row = conn.execute(
                "SELECT 1 FROM approval_requests WHERE action = ? AND target = ? AND status = 'pending' LIMIT 1",
                (action, target),
            ).fetchone()
        finally:
            conn.close()
        return row is not None

    def record_audit(
        self,
        action: str,
        target: str,
        *,
        risk_level: str = "P2",
        requester: str = "",
        chat_id: str = "",
        context: dict | None = None,
    ) -> ApprovalRequest:
        """仅审计记录（P2，不阻塞）· Audit-only record (P2, non-blocking).

        供 @approval_guard 内部使用：P2 低危操作只落库审计（status='approved',
        decision='audit'），不发审批卡、不等待决策、不阻塞业务。
        """
        if risk_level not in VALID_RISK_LEVELS:
            raise ValueError(f"invalid risk_level: {risk_level!r} (valid: {VALID_RISK_LEVELS})")
        now = _now()
        req = ApprovalRequest(
            id=f"apv-{uuid.uuid4().hex[:8]}",
            action=action,
            target=target,
            risk_level=risk_level,
            requester=requester,
            chat_id=chat_id,
            context=json.dumps(context, ensure_ascii=False) if context else "",
            status="approved",
            decision="audit",
            decided_by="audit:P2",
            created_at=now,
            resolved_at=now,
        )
        self._insert(req)
        return req

    # ── 内部 · Internal ──

    def _insert(self, req: ApprovalRequest) -> None:
        conn = _connect(self._db_path)
        try:
            conn.execute(
                "INSERT INTO approval_requests (id, action, target, risk_level, requester, chat_id, status, decision, decided_by, decided_by_name, context, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (req.id, req.action, req.target, req.risk_level, req.requester, req.chat_id,
                 req.status, req.decision, req.decided_by, req.decided_by_name,
                 req.context, req.created_at),
            )
            conn.commit()
        finally:
            conn.close()

    def _mark_timeout(self, approval_id: str) -> None:
        """超时置 timeout（fail-closed）· Mark approval as timeout (fail-closed)."""
        conn = _connect(self._db_path)
        try:
            conn.execute(
                "UPDATE approval_requests SET status = 'timeout', resolved_at = ? WHERE id = ? AND status = 'pending'",
                (_now(), approval_id),
            )
            conn.commit()
        finally:
            conn.close()


# ── 迁移 · Migration ──

def migrate_story_approvals(db_path: str | None = None) -> int:
    """迁移旧 issue_approvals 数据到 approval_requests（action='story.delete'）。

    幂等：INSERT OR IGNORE（旧 approval_id 已存在则跳过）。
    保留兼容读：旧表不删除，story_delete 旧流程（迁移前）继续可用。

    Returns: 迁移的行数 · number of migrated rows.
    """
    conn = _connect(db_path)
    try:
        _ensure_schema_on(conn)
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='issue_approvals'"
        ).fetchone()
        if not table:
            return 0
        rows = conn.execute("SELECT * FROM issue_approvals").fetchall()
        migrated = 0
        for r in rows:
            requester = f"agent:{r['agent_profile']}" if r["agent_profile"] else ""
            cur = conn.execute(
                "INSERT OR IGNORE INTO approval_requests "
                "(id, action, target, risk_level, requester, chat_id, status, created_at) "
                "VALUES (?, 'story.delete', ?, 'P0', ?, ?, ?, ?)",
                (
                    r["approval_id"],
                    f"Story {r['issue_id']}",
                    requester,
                    r["chat_id"] or "",
                    r["status"] or "pending",
                    r["created_at"] or "",
                ),
            )
            migrated += cur.rowcount
        conn.commit()
        return migrated
    finally:
        conn.close()


if __name__ == "__main__":
    # CLI 入口 · python -m shepherd.approval.engine → 执行迁移
    n = migrate_story_approvals()
    print(f"Migrated {n} issue_approvals → approval_requests")
