"""Origin tracking — 来源追踪 (return-to-origin closed loop).

The ``origin`` field records where a conversation originally started, so a
coordinating Agent can "return to origin" after an A2A sub-agent chain
finishes — without writing that behaviour into any SOUL (framework-level
capability, per docs/contracts/a2a-contract.md).

Origin values:
  feishu:oc_xxx    → human Feishu chat initiated (chat_id)
  flute:agent_id   → another Agent initiated via Flute (agent_id)
  cron             → scheduled trigger (loop target = home_channel)

This module holds the *current session's* origin as a ``contextvars.ContextVar``.
The Gateway sets it at inbound (before running the agent loop); the
``send_message`` tool and the Flute adapter read it at outbound — so origin is
threaded through the async call stack without touching every function signature,
and stays isolated across parallel sessions.

Usage:
  from shepherd.origin import set_origin, get_origin, resolve_origin
"""

from __future__ import annotations

from contextvars import ContextVar

# Current session's origin — set by the Gateway at inbound, read by tools at outbound.
_current_origin: ContextVar[str] = ContextVar("shepherd_origin", default="")


def set_origin(origin: str) -> None:
    """Set the origin for the current async task (called by the Gateway at inbound)."""
    _current_origin.set(origin or "")


def get_origin() -> str:
    """Read the current session's origin (called by tools/adapters at outbound)."""
    return _current_origin.get()


def resolve_origin(msg) -> str:
    """Derive the origin for an inbound ``InboundMessage``.

    Feishu messages come through the FeishuAdapter with a real ``chat_id``.
    Flute messages are wrapped by ``run_feishu.py`` with a ``_flute_original``
    marker in ``raw_payload`` carrying the full Flute message dict (including
    any upstream-propagated ``origin`` field).

    Returns:
        - ``feishu:<chat_id>`` for a human Feishu message.
        - the propagated ``origin`` for a Flute message that carries one.
        - ``flute:<sender_agent_id>`` for a Flute message initiated directly by another agent.
        - ``cron`` for anything else (scheduled / CLI / unknown).
    """
    raw = getattr(msg, "raw_payload", None) or {}
    if isinstance(raw, dict):
        flute_orig = raw.get("_flute_original")
        if isinstance(flute_orig, dict):
            # Flute message — propagate upstream origin if present.
            propagated = flute_orig.get("origin", "")
            if propagated:
                return propagated
            sender = flute_orig.get("sender", "") or getattr(msg, "user_id", "")
            return f"flute:{sender}" if sender else "cron"

    chat_id = getattr(msg, "chat_id", "")
    if chat_id:
        # Feishu message (real chat_id, e.g. oc_xxx).
        return f"feishu:{chat_id}"
    return "cron"


def build_origin_injection(origin: str, inbound_type: str) -> str:
    """Build the framework-level closed-loop injection for terminal A2A messages.

    When the coordinating Agent receives a terminal A2A message (done / answer)
    whose origin is a human Feishu chat, inject a rule telling the LLM to report
    back to that origin via ``send_message`` — instead of replying to the
    sub-agent. This is Layer 2 of the design (纯框架层，SOUL 不改).

    Returns an empty string when no injection is needed.
    """
    if not origin or not origin.startswith("feishu:"):
        return ""
    if inbound_type not in ("done", "answer"):
        return ""
    return (
        f"[框架注入 · Closed-loop] 你收到子 Agent 的 {inbound_type}，此任务来源 = {origin}（人类飞书会话）。\n"
        f"请判断结果是否合格；如需向人类汇报，调用 send_message(target=\"{origin}\", message=...) 回飞书，\n"
        f"不要把汇报内容当作最终文本回复——那会被发回子 Agent。\n"
    )
