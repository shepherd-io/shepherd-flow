"""Security approval engine — risk classification, workspace detection, feishu approval flow.

Design (v2.2):
- Four risk levels: read_only / safe_write / risky_write / dangerous
- Three approval modes: smart (recommended) / manual / off
- Smart mode: auto-approves workspace writes, requires approval for external writes
- Feishu interactive approval with 5-minute timeout
- Observer pattern: hooks into ToolRegistry without modifying core flow

Design: docs/design/approval.md
"""

from __future__ import annotations

import asyncio
import enum
import json
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional


# ── Risk Levels ────────────────────────────────────────────────────────

class RiskLevel(str, enum.Enum):
    """Tool risk classification."""
    READ_ONLY = "read_only"        # No side effects (read_file)
    SAFE_WRITE = "safe_write"      # Workspace-bounded writes (write_file in ws)
    RISKY_WRITE = "risky_write"    # External writes, package installs
    DANGEROUS = "dangerous"        # Destructive commands, sudo, rm -rf


class ApprovalMode(str, enum.Enum):
    """Approval operation mode."""
    OFF = "off"          # No approval checks
    MANUAL = "manual"    # All writes require approval
    SMART = "smart"      # Workspace writes auto-approve (recommended)


# ── Known safe / dangerous command prefixes ────────────────────────────

_SAFE_CMDS: set[str] = {
    "ls", "cat", "echo", "pwd", "which", "whoami", "date", "uname",
    "head", "tail", "wc", "sort", "uniq", "cut", "tr", "awk", "sed",
    "grep", "find", "xargs", "tee", "basename", "dirname", "realpath",
    "python3", "python", "node", "pip list", "pip show", "npm list",
    "git status", "git log", "git diff", "git branch",
    "cargo build", "cargo check", "cargo test",
    "mkdir", "touch", "cp", "mv", "ln",
}

_DANGEROUS_PATTERNS: list[str] = [
    "rm -rf", "rm -r", "sudo ", "chmod ", "chown ",
    "curl", "wget", "/dev/", "> /dev/", "dd if=",
    "mkfs", "mount ", "umount", "fdisk", "parted",
    "shutdown", "reboot", "halt", "poweroff",
    "iptables", "ufw", "systemctl stop", "systemctl disable",
    "docker rm", "docker rmi", "docker system prune",
    ":(){ :|:& };:",  # fork bomb
    "> /etc/", ">> /etc/",
]


def _classify_command(command: str) -> RiskLevel:
    """Classify a shell command's risk level."""
    cmd_lower = command.strip().lower()

    # Check dangerous patterns first
    for pattern in _DANGEROUS_PATTERNS:
        if pattern.lower() in cmd_lower:
            return RiskLevel.DANGEROUS

    # Check pipe to shell (curl | bash, wget -O- | sh)
    if "|" in command:
        after_pipe = command.split("|")[-1].strip().lower()
        if after_pipe.startswith(("bash", "sh ", "zsh", "python ", "python3 ")):
            return RiskLevel.DANGEROUS

    # Check known safe commands
    first_word = command.strip().split()[0] if command.strip().split() else ""
    if first_word in _SAFE_CMDS:
        return RiskLevel.SAFE_WRITE
    if len(command.strip().split()) >= 2:
        first_two = " ".join(command.strip().split()[:2])
        if first_two in _SAFE_CMDS:
            return RiskLevel.SAFE_WRITE

    # Default: risky
    return RiskLevel.RISKY_WRITE


def _is_in_workspace(path_str: str, workspace: str) -> bool:
    """Check if a path is inside the workspace directory."""
    try:
        resolved = str(Path(path_str).resolve())
        ws_resolved = str(Path(workspace).resolve())
        return resolved.startswith(ws_resolved + os.sep) or resolved == ws_resolved
    except (ValueError, OSError):
        return False


# ── Approval Engine ─────────────────────────────────────────────────────

class ApprovalEngine:
    """Manages tool approval workflow with Feishu integration.

    Stores pending approvals in SQLite. The Feishu listener checks for
    approval responses (Y-<token> / N-<token>) and updates the DB.
    The agent loop polls the DB for results.

    Usage:
        engine = ApprovalEngine(db_path="audit.db", feishu_sender=send_fn,
                                feishu_chat_id="oc_xxx", mode=ApprovalMode.SMART)
        approved = await engine.check("terminal", {"command": "rm -rf /"})
    """

    _instance: Optional[ApprovalEngine] = None

    def __init__(
        self,
        db_path: str = "audit.db",
        feishu_sender: Optional[Callable] = None,
        feishu_chat_id: str = "",
        mode: ApprovalMode = ApprovalMode.SMART,
        timeout: int = 300,
        workspace: str = "/tmp/shepherd_ws",
    ) -> None:
        self.db_path = db_path
        self._feishu_sender = feishu_sender
        self.feishu_chat_id = feishu_chat_id
        self.mode = mode
        self.timeout = timeout
        self.workspace = workspace
        self._init_db()

    def _init_db(self) -> None:
        """Create the pending_approvals table if it doesn't exist."""
        conn = sqlite3.connect(self.db_path)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_approvals (
                id TEXT PRIMARY KEY,
                tool_name TEXT NOT NULL,
                params_json TEXT NOT NULL,
                risk_level TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at REAL NOT NULL,
                resolved_at REAL,
                resolved_by TEXT
            )
        """)
        conn.commit()
        conn.close()

    # ── Public API ──────────────────────────────────────────────────

    async def check(
        self,
        tool_name: str,
        params: dict[str, Any],
        *,
        session_id: str = "",
    ) -> bool:
        """Check if a tool call should be allowed. Returns True to proceed.

        Args:
            tool_name: Name of the tool being called.
            params: Tool parameters dict.
            session_id: Optional session identifier for audit trail.

        Returns:
            True if the tool call is approved, False if rejected.
        """
        risk = self._classify_tool(tool_name, params)

        # Off mode — allow everything
        if self.mode == ApprovalMode.OFF:
            self._log_decision(tool_name, params, risk, "auto_allow", "off_mode")
            return True

        # Read-only — always allow
        if risk == RiskLevel.READ_ONLY:
            self._log_decision(tool_name, params, risk, "auto_allow", "read_only")
            return True

        # Smart mode: auto-approve safe workspace writes
        if self.mode == ApprovalMode.SMART:
            if risk == RiskLevel.SAFE_WRITE and self._is_workspace_op(tool_name, params):
                self._log_decision(tool_name, params, risk, "auto_allow", "smart_workspace")
                return True

        # Needs approval
        return await self._request_approval(tool_name, params, risk)

    def _classify_tool(self, tool_name: str, params: dict[str, Any]) -> RiskLevel:
        """Determine risk level for a tool + params combination."""
        if tool_name == "read_file":
            return RiskLevel.READ_ONLY

        if tool_name == "write_file":
            path = params.get("path", "")
            if _is_in_workspace(path, self.workspace):
                return RiskLevel.SAFE_WRITE
            return RiskLevel.RISKY_WRITE

        if tool_name == "terminal":
            command = params.get("command", "")
            return _classify_command(command)

        # Unknown tools: conservative
        return RiskLevel.RISKY_WRITE

    def _is_workspace_op(self, tool_name: str, params: dict[str, Any]) -> bool:
        """Check if the tool operation is bounded to the workspace."""
        if tool_name == "write_file":
            return _is_in_workspace(params.get("path", ""), self.workspace)
        if tool_name == "terminal":
            # Terminal ops run in workspace by default (via the tool handler's cwd)
            return True
        return False

    async def _request_approval(
        self, tool_name: str, params: dict[str, Any], risk: RiskLevel
    ) -> bool:
        """Request feishu approval and poll for result."""
        approval_id = str(uuid.uuid4())[:8]

        # Store pending approval
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """INSERT INTO pending_approvals (id, tool_name, params_json, risk_level, status, created_at)
               VALUES (?, ?, ?, ?, 'pending', ?)""",
            (approval_id, tool_name, json.dumps(params), risk.value, time.time()),
        )
        conn.commit()
        conn.close()

        # Send feishu notification
        if self._feishu_sender and self.feishu_chat_id:
            emoji_map = {
                RiskLevel.SAFE_WRITE: "🟡",
                RiskLevel.RISKY_WRITE: "🟠",
                RiskLevel.DANGEROUS: "🔴",
            }
            emoji = emoji_map.get(risk, "⚠️")
            params_str = json.dumps(params, ensure_ascii=False)
            if len(params_str) > 200:
                params_str = params_str[:197] + "..."

            msg = (
                f"{emoji} **Shepherd 安全审批**\n\n"
                f"工具: `{tool_name}`\n"
                f"风险: {risk.value}\n"
                f"参数: {params_str}\n\n"
                f"回复 **Y-{approval_id}** 同意 / **N-{approval_id}** 拒绝\n"
                f"⏰ {self.timeout}秒后自动拒绝"
            )
            try:
                await self._feishu_sender(self.feishu_chat_id, msg)
            except Exception:
                pass  # Don't block on send failure — will timeout

        # Poll for approval
        return await self._poll_approval(approval_id)

    async def _poll_approval(self, approval_id: str) -> bool:
        """Poll the DB every second until resolved or timeout."""
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            conn = sqlite3.connect(self.db_path)
            row = conn.execute(
                "SELECT status FROM pending_approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            conn.close()

            if row is None:
                return False  # Was cleaned up
            if row[0] == "approved":
                return True
            if row[0] == "rejected":
                return False

            await asyncio.sleep(1)

        # Timeout — auto-reject
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "UPDATE pending_approvals SET status='rejected', resolved_at=? WHERE id=? AND status='pending'",
            (time.time(), approval_id),
        )
        conn.commit()
        conn.close()
        return False

    def _log_decision(
        self, tool_name: str, params: dict[str, Any],
        risk: RiskLevel, decision: str, reason: str,
    ) -> None:
        """Record approval decision for audit trail."""
        # Handled by AuditLogger when wired in; this is a lightweight fallback
        pass

    # ── Static helpers for Feishu listener ──────────────────────────

    @staticmethod
    def resolve_approval(db_path: str, text: str) -> Optional[str]:
        """Check if *text* is an approval response and update the DB.

        Called by the Feishu listener on every incoming message.

        Returns 'approved', 'rejected', or None if not an approval response.
        """
        text_upper = text.strip().upper()
        if text_upper.startswith("Y-"):
            token = text.strip()[2:].strip()  # preserve original case
            return ApprovalEngine._update_approval(db_path, token, "approved")
        elif text_upper.startswith("N-"):
            token = text.strip()[2:].strip()  # preserve original case
            return ApprovalEngine._update_approval(db_path, token, "rejected")
        return None

    @staticmethod
    def _update_approval(db_path: str, token: str, status: str) -> Optional[str]:
        """Update a pending approval's status. Returns status on success, None if not found."""
        conn = sqlite3.connect(db_path)
        row = conn.execute(
            "SELECT id FROM pending_approvals WHERE id=? AND status='pending'",
            (token,),
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE pending_approvals SET status=?, resolved_at=? WHERE id=?",
                (status, time.time(), token),
            )
            conn.commit()
            conn.close()
            return status
        conn.close()
        return None

    @staticmethod
    def get_pending_count(db_path: str) -> int:
        """Return number of pending approvals (for health checks)."""
        conn = sqlite3.connect(db_path)
        count = conn.execute(
            "SELECT COUNT(*) FROM pending_approvals WHERE status='pending'"
        ).fetchone()[0]
        conn.close()
        return count
