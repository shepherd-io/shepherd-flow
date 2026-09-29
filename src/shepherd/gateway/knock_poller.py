"""Gateway Knock Poller — 后台检测 knock 信号并触发 Agent 会话。

Background task that periodically checks for unread knock signals
for the current agent profile. When a knock is found and no active
session exists, creates a synthetic session with the knock context
so the agent can start working autonomously.

Design: Flow 多 Agent 协作 Gateway Knock §3
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Poll interval (seconds)
POLL_SECONDS = 30

# How long to wait between knock-triggered sessions (prevent spam)
COOLDOWN_SECONDS = 120


async def _has_knocks(db_path: str, agent_profile: str) -> list[dict]:
    """Check for unread knock signals for *agent_profile*.

    Returns list of knock payloads (parsed JSON objects).
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """SELECT id, object, source_agent, created_at
               FROM shared_memories
               WHERE scope = ? AND predicate = 'knock'
               ORDER BY created_at ASC
               LIMIT 10""",
            (f"agent:{agent_profile}",),
        ).fetchall()
        knocks = []
        for row in rows:
            obj = row["object"]
            try:
                payload = json.loads(obj)
                payload["_memory_id"] = row["id"]
                payload["_created_at"] = row["created_at"]
                knocks.append(payload)
            except (json.JSONDecodeError, TypeError):
                knocks.append({
                    "type": "knock",
                    "from_agent": row["source_agent"],
                    "_memory_id": row["id"],
                    "_created_at": row["created_at"],
                })
        return knocks
    finally:
        conn.close()


def _delete_knock(db_path: str, memory_id: str) -> None:
    """Delete a processed knock from shared_memories."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM shared_memories WHERE id = ?", (memory_id,))
        conn.commit()
    finally:
        conn.close()


async def run_knock_poller(
    *,
    db_path: str,
    agent_profile: str,
    chat_id: str,
    gateway: Any,  # GatewayCore
    adapter: Any,  # FeishuAdapter
    status_reporter: Any,
):
    """Run the knock poller background loop.

    Periodically checks for unread knock signals. When found,
    constructs a knock message and processes it through the Gateway
    as if a user sent it — triggering the agent to start working.

    Args:
        db_path: Path to memory.db
        agent_profile: Current agent's profile ID
        chat_id: Feishu chat_id for sending knock-triggered messages
        gateway: GatewayCore instance (for process())
        adapter: 平台适配器 —— 走**通道协议**的文本形态（``send_text``），
            形态由平台自己决定（不再直调 ``send_message`` 原语）
        status_reporter: StatusReporter instance
    """
    logger.info("KnockPoller started: profile=%s interval=%ds", agent_profile, POLL_SECONDS)
    last_knock_time: float = 0.0

    while True:
        try:
            await asyncio.sleep(POLL_SECONDS)

            # Check cooldown
            if time.time() - last_knock_time < COOLDOWN_SECONDS:
                continue

            knocks = await _has_knocks(db_path, agent_profile)
            if not knocks:
                continue

            # Process first knock
            knock = knocks[0]
            memory_id = knock.get("_memory_id", "")
            from_agent = knock.get("from_agent", "unknown")
            story_id = knock.get("story_id", "")
            phase_id = knock.get("phase_id", "")
            phase_title = knock.get("phase_title", "")

            logger.info(
                "KnockPoller: received knock from=%s story=%s phase=%s",
                from_agent, story_id, phase_id,
            )

            # Build a synthetic user message that triggers the agent
            knock_msg = (
                f"🔔 敲门信号 · Knock signal\n\n"
                f"上游 Agent **{from_agent}** 已完成工作，轮到你了。\n"
                f"Upstream agent **{from_agent}** finished — your turn.\n\n"
                f"- Story ID: `{story_id}`\n"
                f"- Phase ID: `{phase_id}`\n"
                f"- Phase: **{phase_title}**\n\n"
                f"请读取 Story 文档和共享记忆，开始执行你的 Task。\n"
                f"Read the Story doc and shared memories, then start your Task.\n\n"
                f"可用工具 · Available tools:\n"
                f"- `story_flow(action='progress', story_id='{story_id}', task_id='<你的task>', status='in_progress', summary='...')` 汇报进度\n"
                f"- `story_flow(action='advance', story_id='{story_id}')` 阶段完成 → 推进\n"
                f"- 查询 flow_tasks WHERE assignee='{agent_profile}' 找你的 Task\n"
            )

            # Send knock notification via the **channel protocol** (text form) —
            # 形态由平台适配器决定，调用方只说「这是一段文本」（用户原则 2026-09-25：
            # 所有出站途径必须统一；不再直调适配器原语 ``send_message``）。
            try:
                await adapter.send_text(chat_id, knock_msg)
                logger.info("KnockPoller: sent knock message to chat_id=%s", chat_id)
            except Exception as exc:
                logger.warning("KnockPoller: failed to send knock message: %s", exc)

            # Delete the processed knock
            if memory_id:
                _delete_knock(db_path, memory_id)

            last_knock_time = time.time()

        except asyncio.CancelledError:
            logger.info("KnockPoller: cancelled")
            break
        except Exception as exc:
            logger.error("KnockPoller error: %s", exc, exc_info=True)
