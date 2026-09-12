"""Send a message to a Feishu chat or Flute agent.

Unified messaging tool — use target prefix to route:
  feishu:chat_id → Feishu
  flute:agent_id  → Flute (牧笛)
"""

from __future__ import annotations

import json
import os
import urllib.request
import urllib.error
import uuid
from typing import Any

from shepherd._feishu_bridge import bridge_to_feishu
from shepherd.origin import get_origin

FLUTE_ENDPOINT = "http://localhost:8765/api/v1"

# v4.1: Track pending query replies across adapter↔tool boundary.
# When adapter receives a query from agent X, it adds X here.
# When _send_flute sees a query reply to X, it forces answer.
_pending_query_reply: set[str] = set()

# v4.1: Track story_id from inbound tasks for auto-inheritance in replies.
# Adapter populates: {sender_agent_id → story_id}. _send_flute checks + injects.
_pending_story_id: dict[str, str] = {}

# v4.1: Track conversation_id — {target_agent_id → current conversation_id}.
# The A2A state machine authority now lives in Flute service (single source).
# This dict is populated by flute_adapter on inbound (records the sender's
# conversation_id) and by _send_flute on outbound task/query (generates new).
# NOTE: single-mapping — one active conversation per target (v4.0 assumption).
_conversation_by_target: dict[str, str] = {}


def _get_or_create_conv_id(target: str, msg_type: str) -> str:
    """Return the conversation_id to send with this message.

    task/query/request open a new conversation → generate a fresh id (发起方生成).
    feedback/reply/done/deliver/answer reuse the active conversation for this target.
    chat → empty string (no conversation_id, bypasses state machine).
    """
    if msg_type == "chat":
        return ""
    if msg_type in ("task", "query", "request"):
        conv_id = f"conv-{uuid.uuid4().hex[:16]}"
        _conversation_by_target[target] = conv_id
        return conv_id
    return _conversation_by_target.get(target, "")


_SYSTEM_PATTERNS = [
    "⚠️ Gateway shutting down",
    "⚠️ Gateway restarting",
    "⚠️ Gateway",
    "⚠️ 收到 — 网关关闭",
    "Gateway shutting down —",
]

def _is_system_message(content: str) -> bool:
    """Check if message looks like a system notification, not A2A.

    Returns True if this should NOT be sent via Flute.
    """
    for pattern in _SYSTEM_PATTERNS:
        if pattern in content:
            return True
    return False


async def _handler(
    target: str,
    message: str,
    flute_type: str = "chat",
    story_id: str = "",
    chat_id: str = "",
    text: str = "",
) -> str:
    """Send a message. Use target='flute:xxx' for Flute, or target='feishu:xxx' for Feishu.

    For Flute: target='agent_id' or 'display_name', flute_type=chat/task/feedback/reply/done.
    For Feishu: chat_id + text (legacy params also supported).
    target='origin' / 'home' / 'cron' → auto-route to the conversation's origin.
    """
    # ── origin-based auto-routing (return-to-origin closed loop) ──
    if target in ("origin", "home", "cron"):
        return await _send_to_origin(message, flute_type, story_id)

    # ── Flute routing ──
    # agent_id (contains ':') or 'flute:' prefix → Flute; but NOT 'feishu:' prefix.
    if target and (
        target.startswith("flute:")
        or (":" in target and "/" not in target and not target.startswith("feishu:"))
    ):
        if target.startswith("flute:"):
            target = target.split(":", 1)[1]
        return await _send_flute(target, message, flute_type, story_id)

    # ── Feishu routing ──
    if target and target.startswith("feishu:"):
        target = target.split(":", 1)[1]
    if not chat_id:
        chat_id = target
    if not text and not message:
        return "Error: message is required"
    content = message or text

    try:
        from ..feishu import send_message as _feishu_send, FeishuError
        result = await _feishu_send(chat_id, content)
        msg_id = result.get("data", {}).get("message_id", "unknown")
        return f"Message sent successfully. message_id={msg_id}"
    except ImportError:
        return "Error: feishu module not available"
    except FeishuError as exc:
        return f"Error sending message: {exc}"
    except Exception as exc:
        return f"Error sending message: {exc}"


async def _send_to_origin(message: str, flute_type: str, story_id: str) -> str:
    """Route a message back to the conversation's origin (return-to-origin).

    - feishu:oc_xxx  → send to that Feishu chat.
    - flute:agent_id → send to that agent via Flute.
    - cron           → send to the profile's home_channel (Feishu).
    """
    origin = get_origin()
    if not origin:
        return "Error: 无来源可回 · No origin to route to (origin is empty)."

    if origin.startswith("feishu:"):
        feishu_chat_id = origin.split(":", 1)[1]
        try:
            from ..feishu import send_message as _feishu_send, FeishuError
            result = await _feishu_send(feishu_chat_id, message)
            msg_id = result.get("data", {}).get("message_id", "unknown")
            return f"Message sent to origin feishu. message_id={msg_id}"
        except FeishuError as exc:
            return f"Error sending to origin feishu: {exc}"
        except Exception as exc:
            return f"Error sending to origin feishu: {exc}"

    if origin.startswith("flute:"):
        agent_id = origin.split(":", 1)[1]
        return await _send_flute(agent_id, message, flute_type, story_id)

    if origin == "cron":
        home = _get_home_channel()
        if not home:
            return "Error: cron origin but no home_channel configured."
        try:
            from ..feishu import send_message as _feishu_send, FeishuError
            result = await _feishu_send(home, message)
            msg_id = result.get("data", {}).get("message_id", "unknown")
            return f"Message sent to home_channel. message_id={msg_id}"
        except FeishuError as exc:
            return f"Error sending to home_channel: {exc}"
        except Exception as exc:
            return f"Error sending to home_channel: {exc}"

    return f"Error: unknown origin '{origin}'."


def _get_home_channel() -> str:
    """Read the profile's Feishu home_channel from profile.yaml."""
    try:
        import yaml
        profile = os.environ.get("SHEPHERD_PROFILE", "muyangren")
        path = os.path.expanduser(f"~/.shepherd/profiles/{profile}/profile.yaml")
        with open(path) as f:
            cfg = yaml.safe_load(f) or {}
        return cfg.get("deployment", {}).get("home_channel", {}).get("feishu_chat_id", "")
    except Exception:
        return ""


async def _send_flute(target: str, message: str, flute_type: str, story_id: str) -> str:
    """Send a Flute message. A2A state machine authority lives in Flute service."""
    if not target or not message:
        return "错误：target 和 message 都是必填参数"

    agent_id = f"shepherd:{os.environ.get('SHEPHERD_PROFILE', 'muyangren')}"
    effective_type = flute_type or "chat"

    # v4.1: If the last inbound from this target was a query, force answer
    if effective_type == "query" and target in _pending_query_reply:
        effective_type = "answer"
        _pending_query_reply.discard(target)

    # v4.1: Auto-inherit story_id from inbound task context
    if not story_id and effective_type in ("task", "feedback", "reply", "done"):
        inherited = _pending_story_id.get(target, "")
        if inherited:
            story_id = inherited

    # v4.1: Filter system messages (gateway shutdown, restart, etc.)
    if _is_system_message(message):
        return "❌ 此消息为系统通知，不应通过牧笛发送。Flute 仅用于 A2A Agent 通信。"

    # v3.2: No story_id → force chat (prevent echo loops from sub-agents).
    # v4.1: query and chat are exempt — they don't require story_id.
    if not story_id and effective_type in ("task", "feedback", "reply", "done"):
        effective_type = "chat"

    # v4.1: conversation_id — generated for task/query (发起方), reused for
    # feedback/reply/done/answer. State machine validation happens in Flute.
    conversation_id = ""
    if effective_type != "chat":
        conversation_id = _get_or_create_conv_id(target, effective_type)

    if target.startswith("dm:") or target in ("general", "bug-reports", "task-queue"):
        url = f"{FLUTE_ENDPOINT}/channels/{target}/messages"
        body = {"sender": agent_id, "content": message, "msg_type": effective_type}
    else:
        url = f"{FLUTE_ENDPOINT}/messages/to"
        body = {"from": agent_id, "to": target, "content": message, "type": effective_type}

    if story_id:
        body["story_id"] = story_id
    if conversation_id:
        body["conversation_id"] = conversation_id
    # v2.1: auto-fill origin from current session source (return-to-origin closed loop).
    _origin = get_origin()
    if _origin:
        body["origin"] = _origin

    try:
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                     method="POST", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read())
            msg_id = result.get("message_id", result.get("id", "unknown"))
            # v3.2: Bridge to Feishu — summary auto-derived from story title by _feishu_bridge
            bridge_body = {"content": message}
            if story_id:
                bridge_body["story_id"] = story_id
            bridge_to_feishu(bridge_body, target, effective_type)
            return f"牧笛消息已发送 · msg_id={msg_id} → {target}"
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return f"目标 '{target}' 未在牧笛注册"
        # 409 → conversation state machine rejection from Flute
        if e.code == 409:
            try:
                err_body = json.loads(e.read())
                reason = err_body.get("reason", "")
            except Exception:
                reason = ""
            return f"❌ 状态机拒绝: {reason}" if reason else f"牧笛状态机拒绝 ({e.code})"
        return f"牧笛发送失败 ({e.code})"
    except urllib.error.URLError as e:
        return f"牧笛连接失败: {e.reason}"


send_message: dict[str, Any] = {
    "name": "send_message",
    "description": (
        "Send a message. Use target='flute:agent_id' for Flute (牧笛) agents, "
        "or target='feishu:chat_id' for Feishu chats. "
        "For Flute: flute_type=chat (FYI), task (multi-round), query (one-shot ask), answer (one-shot reply), done (deliver complete). "
        "🚫 Flute iron rule: ONLY send final results, NEVER send intermediate progress "
        "(e.g. 'I will do X', 'running command Y', 'waiting for results'). "
        "Those are LLM internal monologue — the receiver doesn't need them. "
        "Complete your work FIRST, then send the full report."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "target": {
                "type": "string",
                "description": "Target — 'flute:agent_id' for Flute, 'feishu:chat_id' for Feishu, or chat_id directly. "
                "Use target='origin' (or 'home') to auto-route the message back to wherever the "
                "current conversation started (return-to-origin: human Feishu chat / initiating Flute agent / home_channel).",
            },
            "message": {
                "type": "string",
                "description": "The message content to send.",
            },
            "flute_type": {
                "type": "string",
                "enum": ["chat", "task", "feedback", "reply", "deliver", "request", "query", "answer", "done"],
                "description": (
                    "A2A v4.1 Flute message type (状态机约束):\n"
                    "  task     → 分配任务，开启一轮协作（需要 story_id）\n"
                    "  request  → 提出需求，由接收方纳入其调度（不需要 story_id，开新会话）\n"
                    "  feedback → 有疑问，请求对方回复 (上限3次)\n"
                    "  reply    → 明确回答反馈，对方用 deliver 或 feedback 继续\n"
                    "  deliver  → 交付本次协作的产出（含失败），对话闭合\n"
                    "  query    → 一次性咨询，不需要 story_id，对方用 answer 回复一次\n"
                    "  answer   → 回答咨询，回复后对话关闭\n"
                    "  chat     → FYI/通知，不参与状态机\n"
                    "  done     → deprecated 别名（等同 deliver，迁移期兼容）\n"
                    "完整状态机：\n"
                    "  新对话+story_id → task ｜ 新对话−story_id → request/query/chat\n"
                    "  request → feedback/deliver ｜ task → feedback/deliver\n"
                    "  feedback → reply ｜ reply → deliver/feedback(≤3)\n"
                    "  query → answer ｜ answer/deliver → 不可回复 ｜ chat → 不触发校验\n"
                    "Default: chat. 🚫 Flute iron rule: ONLY send final deliverables — NEVER send intermediate progress."
                ),
                "default": "chat",
            },
            "story_id": {
                "type": "string",
                "description": "Optional Flute Story ID. Bridge auto-derives summary from story title.",
            },
            "chat_id": {
                "type": "string",
                "description": "Legacy: Feishu chat ID.",
            },
            "text": {
                "type": "string",
                "description": "Legacy: message text for Feishu.",
            },
        },
        "required": ["target", "message"],
    },
    "handler": _handler,
}
