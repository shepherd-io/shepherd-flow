"""审批引擎层 · Approval Engine — platform-agnostic, business-agnostic.

牧羊人审批层重构（阶段一）· Shepherd approval layer refactor (Phase 1):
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

# ── 默认数据库路径 · Default DB path ──
DEFAULT_DB_PATH = os.path.expanduser("~/.shepherd/data/flow.db")


def default_db_path() -> str:
    """返回审批库路径：优先 SHEPHERD_FLOW_DB_PATH（与 flow.db 同一文件）。"""
    return os.environ.get("SHEPHERD_FLOW_DB_PATH", DEFAULT_DB_PATH)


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
    decided_by    TEXT NOT NULL DEFAULT '',-- 决策人
    context       TEXT NOT NULL DEFAULT '',-- JSON 扩展（业务上下文，用于执行或审计）
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    resolved_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_approval_status ON approval_requests(status, created_at);
"""


def _now() -> str:
    """本地时间字符串 · Local time string (aligned with SQLite datetime('now','localtime'))."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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
    decided_by: str = ""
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


def _connect(db_path: str | None = None) -> sqlite3.Connection:
    """打开 SQLite 连接 · Open SQLite connection (WAL)."""
    conn = sqlite3.connect(db_path or default_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _ensure_schema_on(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    conn.commit()


def ensure_schema(db_path: str | None = None) -> None:
    """确保 approval_requests 表存在 · Ensure approval_requests table exists."""
    conn = _connect(db_path)
    try:
        _ensure_schema_on(conn)
    finally:
        conn.close()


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
    ) -> bool:
        """决策审批 · Resolve approval (approve/reject).

        返回是否通过（decision == 'approve' 且成功解析）。
        校验状态为 pending，否则返回 False（不改变状态）。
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
            new_status = "approved" if decision == "approve" else "rejected"
            conn.execute(
                "UPDATE approval_requests SET status = ?, decision = ?, decided_by = ?, resolved_at = ? WHERE id = ?",
                (new_status, decision, decided_by, _now(), approval_id),
            )
            conn.commit()
        finally:
            conn.close()

        # 先更新 DB 再 set：保证等待方醒来读到的是最新状态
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
                "INSERT INTO approval_requests (id, action, target, risk_level, requester, chat_id, status, decision, decided_by, context, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (req.id, req.action, req.target, req.risk_level, req.requester, req.chat_id,
                 req.status, req.decision, req.decided_by, req.context, req.created_at),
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
    """迁移旧 story_approvals 数据到 approval_requests（action='story.delete'）。

    幂等：INSERT OR IGNORE（旧 approval_id 已存在则跳过）。
    保留兼容读：旧表不删除，story_delete 旧流程（阶段二迁移前）继续可用。

    Returns: 迁移的行数 · number of migrated rows.
    """
    conn = _connect(db_path)
    try:
        _ensure_schema_on(conn)
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='story_approvals'"
        ).fetchone()
        if not table:
            return 0
        rows = conn.execute("SELECT * FROM story_approvals").fetchall()
        migrated = 0
        for r in rows:
            requester = f"agent:{r['agent_profile']}" if r["agent_profile"] else ""
            cur = conn.execute(
                "INSERT OR IGNORE INTO approval_requests "
                "(id, action, target, risk_level, requester, chat_id, status, created_at) "
                "VALUES (?, 'story.delete', ?, 'P0', ?, ?, ?, ?)",
                (
                    r["approval_id"],
                    f"Story {r['story_id']}",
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
    print(f"Migrated {n} story_approvals → approval_requests")
