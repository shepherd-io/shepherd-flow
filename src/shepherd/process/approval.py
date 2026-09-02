"""Human approval engine — process-level approval cards, timeout escalation, 
and event-driven response handling for ProcessEngine human steps.

Design: docs/design/flow-engine.md
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..paths import get_runtime_db_path

logger = logging.getLogger(__name__)


# ── Data types ────────────────────────────────────────

@dataclass
class ApprovalRequest:
    """A pending human approval request linked to a process instance."""
    id: str                          # Unique approval ID (pa_XXXXXXXX)
    instance_id: str                 # ProcessInstance ID
    step_id: str                     # ProcessStep ID
    template_name: str               # Template name for display
    step_name: str                   # Step name for display
    action_text: str                 # Action description shown to human
    user_id: str                     # Owner user
    chat_id: str = ""                # Feishu chat to send card to
    status: str = "pending"          # pending | approved | rejected | modified | timeout
    response: str = ""               # Human's response text (for 'modify' action)
    created_at: float = 0.0
    resolved_at: Optional[float] = None
    notified_count: int = 0          # How many times the card was sent
    last_notified_at: Optional[float] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_pending(self) -> bool:
        return self.status == "pending"

    @property
    def age_seconds(self) -> float:
        return time.time() - self.created_at


class ApprovalManager:
    """Manages process-level human approval workflow.

    Stores pending approvals in SQLite (process_approvals table).
    Integrates with feishu listener for event-driven responses.

    Usage:
        mgr = ApprovalManager(db_path="~/.shepherd/data/runtime.db", feishu_sender=send_fn)
        approval = await mgr.request(
            instance_id="pi_abc123",
            step_id="review",
            template_name="create-doc",
            step_name="人工审核",
            action_text="请审核文档内容",
            user_id="ou_xxx",
            chat_id="oc_xxx",
        )
        # ... feishu listener detects Y-{id} / N-{id} / M-{id} ...
        result = await mgr.wait_for_resolution(approval.id, timeout=48*3600)
    """

    # Timeout configuration (seconds)
    RE_NOTIFY_AFTER = 48 * 3600       # 48h → re-push
    BLOCK_AFTER = 72 * 3600           # 72h → mark blocked

    def __init__(
        self,
        db_path: Optional[str] = None,
        feishu_sender: Optional[Callable] = None,
        feishu_chat_id: str = "",
    ) -> None:
        self.db_path = db_path or get_runtime_db_path()
        self._feishu_sender = feishu_sender
        self.feishu_chat_id = feishu_chat_id
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        """Create the process_approvals table if it doesn't exist."""
        conn = self._connect()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS process_approvals (
                id TEXT PRIMARY KEY,
                instance_id TEXT NOT NULL,
                step_id TEXT NOT NULL,
                template_name TEXT NOT NULL,
                step_name TEXT NOT NULL,
                action_text TEXT NOT NULL,
                user_id TEXT NOT NULL,
                chat_id TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                response TEXT DEFAULT '',
                created_at REAL NOT NULL,
                resolved_at REAL,
                notified_count INTEGER DEFAULT 0,
                last_notified_at REAL,
                metadata_json TEXT DEFAULT '{}'
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_pa_status 
            ON process_approvals(status)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_pa_instance 
            ON process_approvals(instance_id)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_pa_user_pending 
            ON process_approvals(user_id, status)
        """)
        conn.commit()
        conn.close()

    # ── Public API ──────────────────────────────────

    async def request(
        self,
        instance_id: str,
        step_id: str,
        template_name: str,
        step_name: str,
        action_text: str,
        user_id: str,
        chat_id: str = "",
    ) -> ApprovalRequest:
        """Create an approval request and send Feishu notification card.

        Returns the ApprovalRequest. The caller should then await resolution.
        """
        approval_id = f"pa_{uuid.uuid4().hex[:8]}"
        now = time.time()

        approval = ApprovalRequest(
            id=approval_id,
            instance_id=instance_id,
            step_id=step_id,
            template_name=template_name,
            step_name=step_name,
            action_text=action_text,
            user_id=user_id,
            chat_id=chat_id,
            status="pending",
            created_at=now,
            last_notified_at=now,
            notified_count=1,
        )

        # Persist to DB
        conn = self._connect()
        conn.execute(
            """INSERT INTO process_approvals 
               (id, instance_id, step_id, template_name, step_name,
                action_text, user_id, chat_id, status, created_at,
                notified_count, last_notified_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, 1, ?)""",
            (approval_id, instance_id, step_id, template_name, step_name,
             action_text, user_id, chat_id, now, now),
        )
        conn.commit()
        conn.close()

        # Send Feishu notification card
        await self._send_approval_card(approval)

        return approval

    async def resolve(self, approval_id: str, action: str, response: str = "") -> Optional[ApprovalRequest]:
        """Resolve a pending approval with user action.

        Args:
            approval_id: The approval ID.
            action: 'approve', 'reject', or 'modify'.
            response: Modified action text (for 'modify' action).

        Returns:
            The resolved ApprovalRequest, or None if not found/not pending.
        """
        now = time.time()
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM process_approvals WHERE id=? AND status='pending'",
            (approval_id,),
        ).fetchone()

        if not row:
            conn.close()
            return None

        data = dict(row)

        conn.execute(
            "UPDATE process_approvals SET status=?, response=?, resolved_at=? WHERE id=?",
            (action, response, now, approval_id),
        )
        conn.commit()
        conn.close()

        return self._row_to_approval({**data, "status": action, "response": response, "resolved_at": now})

    async def get_pending(self, approval_id: str) -> Optional[ApprovalRequest]:
        """Get a pending approval by ID."""
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM process_approvals WHERE id=? AND status='pending'",
            (approval_id,),
        ).fetchone()
        conn.close()

        if not row:
            return None

        return self._row_to_approval(dict(row))

    async def get_pending_for_instance(self, instance_id: str) -> list[ApprovalRequest]:
        """Get all pending approvals for a process instance."""
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM process_approvals WHERE instance_id=? AND status='pending'",
            (instance_id,),
        ).fetchall()
        conn.close()
        return [self._row_to_approval(dict(r)) for r in rows]

    async def check_timeouts(self) -> list[ApprovalRequest]:
        """Check all pending approvals for timeout escalation.

        Returns list of escalated approvals.
        """
        now = time.time()
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM process_approvals WHERE status='pending'"
        ).fetchall()
        conn.close()

        escalated: list[ApprovalRequest] = []
        for row in rows:
            approval = self._row_to_approval(dict(row))
            age = now - approval.created_at

            if age >= self.BLOCK_AFTER:
                # 72h → mark as timeout/blocked
                await self._mark_timeout(approval.id)
                approval.status = "timeout"
                escalated.append(approval)

            elif age >= self.RE_NOTIFY_AFTER and approval.notified_count < 2:
                # 48h → re-push notification
                await self._send_approval_card(approval, is_reminder=True)
                # Update notified_count
                conn2 = self._connect()
                conn2.execute(
                    "UPDATE process_approvals SET notified_count=2, last_notified_at=? WHERE id=?",
                    (now, approval.id),
                )
                conn2.commit()
                conn2.close()
                approval.notified_count = 2
                escalated.append(approval)

        return escalated

    async def wait_for_resolution(
        self,
        approval_id: str,
        timeout: float = 48 * 3600,
        poll_interval: float = 2.0,
    ) -> ApprovalRequest:
        """Wait for a human to resolve the approval (polling-based).

        Args:
            approval_id: The approval ID to wait for.
            timeout: Max seconds to wait (default 48h).
            poll_interval: Seconds between DB checks.

        Returns:
            The resolved ApprovalRequest.

        Raises:
            asyncio.TimeoutError: If timeout is reached.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            conn = self._connect()
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM process_approvals WHERE id=? AND status!='pending'",
                (approval_id,),
            ).fetchone()
            conn.close()

            if row:
                return self._row_to_approval(dict(row))

            await asyncio.sleep(poll_interval)

        raise asyncio.TimeoutError(f"Approval {approval_id} timed out after {timeout}s")

    # ── Feishu card ─────────────────────────────────

    async def _send_approval_card(self, approval: ApprovalRequest, is_reminder: bool = False) -> None:
        """Send a Feishu approval notification card.

        Uses the interactive card format with clear response instructions.
        The feishu listener detects Y-{id}/N-{id}/M-{id} text responses.
        """
        if not self._feishu_sender:
            logger.warning("No feishu_sender configured, cannot send approval card")
            return

        target_chat = approval.chat_id or self.feishu_chat_id
        if not target_chat:
            logger.warning("No chat_id for approval card")
            return

        prefix = "🔔 **提醒** — " if is_reminder else ""
        emoji = "📋" if not is_reminder else "⏰"

        msg = (
            f"{emoji} {prefix}**人工审批**\n\n"
            f"**流程**: {approval.template_name}\n"
            f"**步骤**: {approval.step_name}\n\n"
            f"{approval.action_text}\n\n"
            f"---\n"
            f"请回复以下代码来操作：\n"
            f"• **Y-{approval.id}** — ✅ 批准\n"
            f"• **N-{approval.id}** — ❌ 拒绝\n"
            f"• **M-{approval.id}** — ✏️ 修改后继续\n"
            f"\n"
            f"⏰ 48小时后将再次提醒，72小时后自动标记为超时"
        )

        try:
            await self._feishu_sender(target_chat, msg)
        except Exception as e:
            logger.warning("Failed to send approval card: %s", e)

    async def _mark_timeout(self, approval_id: str) -> None:
        """Mark an approval as timed out."""
        now = time.time()
        conn = self._connect()
        conn.execute(
            "UPDATE process_approvals SET status='timeout', resolved_at=? WHERE id=? AND status='pending'",
            (now, approval_id),
        )
        conn.commit()
        conn.close()
        logger.info("Approval %s timed out (72h)", approval_id)

    # ── Static helpers for feishu listener ──────────

    @staticmethod
    def resolve_approval(db_path: str, text: str) -> Optional[dict]:
        """Check if *text* is a process approval response and update the DB.

        Called by the Feishu listener on every incoming message.
        Detects: Y-{id} (approve), N-{id} (reject), M-{id} (modify).

        Args:
            db_path: Path to runtime.db.
            text: Incoming message text.

        Returns:
            {'id': approval_id, 'action': 'approved'|'rejected'|'modified'}
            or None if not a process approval response.
        """
        text_stripped = text.strip()
        text_upper = text_stripped.upper()

        action = None
        token = None

        if text_upper.startswith("Y-"):
            action = "approved"
            token = text_stripped[2:].strip()
        elif text_upper.startswith("N-"):
            action = "rejected"
            token = text_stripped[2:].strip()
        elif text_upper.startswith("M-"):
            action = "modified"
            token = text_stripped[2:].strip()

        if not action or not token:
            return None

        # Check if this matches a process approval
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        row = conn.execute(
            "SELECT id FROM process_approvals WHERE id=? AND status='pending'",
            (token,),
        ).fetchone()
        if row:
            now = time.time()
            conn.execute(
                "UPDATE process_approvals SET status=?, resolved_at=? WHERE id=?",
                (action, now, token),
            )
            conn.commit()
            conn.close()
            return {"id": token, "action": action}
        conn.close()
        return None

    @staticmethod
    def get_pending_count(db_path: str) -> int:
        """Return number of pending process approvals (for health checks)."""
        conn = sqlite3.connect(db_path)
        count = conn.execute(
            "SELECT COUNT(*) FROM process_approvals WHERE status='pending'"
        ).fetchone()[0]
        conn.close()
        return count

    # ── Helpers ─────────────────────────────────────

    def _row_to_approval(self, data: dict[str, Any]) -> ApprovalRequest:
        """Convert a DB row dict to an ApprovalRequest."""
        metadata_raw = data.get("metadata_json", "{}")
        try:
            metadata = json.loads(metadata_raw) if isinstance(metadata_raw, str) else metadata_raw
        except (json.JSONDecodeError, TypeError):
            metadata = {}

        return ApprovalRequest(
            id=data["id"],
            instance_id=data["instance_id"],
            step_id=data["step_id"],
            template_name=data["template_name"],
            step_name=data["step_name"],
            action_text=data["action_text"],
            user_id=data["user_id"],
            chat_id=data.get("chat_id", ""),
            status=data["status"],
            response=data.get("response", ""),
            created_at=data["created_at"],
            resolved_at=data.get("resolved_at"),
            notified_count=data.get("notified_count", 0),
            last_notified_at=data.get("last_notified_at"),
            metadata=metadata,
        )
