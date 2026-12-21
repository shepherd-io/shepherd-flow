"""story_delete tool — 删除 Story（需审批引擎授权）· Delete Story (requires approval engine).

审批层 · Approval layer:
Agent 调用后通过审批引擎申请（action='story.delete', risk_level='P0'）：
  user approve → 执行删除
  user reject  → 取消删除（fail-closed）
  超时         → 不删除（fail-closed）

卡片文案/按钮与旧流程一致（用户已习惯），只改内部链路：
引擎 + 适配器由 Gateway 注入（set_approval_deps），卡片由 FeishuApprovalAdapter 构建。
"""

from __future__ import annotations

from . import tool_policy

from .tool_policy import CLASS_EXECUTE, RISK_DANGEROUS, declare

import json
from typing import Any

from ..flow.db import (
    ensure_schema,
    get_issue,
    delete_issue,
)
from ..approval.guard import approval_guard
from ..locales import LocaleManager

# ── Gateway 注入 · Injected by Gateway at init ──
_engine = None    # ApprovalEngine instance
_adapter = None   # FeishuApprovalAdapter (or any ApprovalAdapter)
_chat_id: str = ""
_agent_profile: str = ""
_locales = LocaleManager()   # 默认 env SHEPHERD_LANGUAGE → en；Gateway 用 set_locale 对齐

# 审批超时 TTL（秒）· Approval timeout TTL (seconds)，对齐设计 ttl_seconds
APPROVAL_TTL_SECONDS = 600


def set_approval_deps(engine, adapter) -> None:
    """注入审批引擎 + 适配器 · Inject approval engine + adapter from Gateway."""
    global _engine, _adapter
    _engine = engine
    _adapter = adapter


def set_delete_context(chat_id: str, agent_profile: str) -> None:
    """设置当前会话上下文 · Set current session context for delete approval."""
    global _chat_id, _agent_profile
    _chat_id = chat_id
    _agent_profile = agent_profile


def set_locale(lang: str) -> None:
    """设置语言 · Set locale (Gateway 调用，与 reporter locale 对齐)."""
    global _locales
    _locales = LocaleManager(lang)



async def handler(story_id: str, reason: str = "") -> str:
    """请求删除 Story · Request Story deletion via approval engine.

    Agent 调用后通过审批引擎发送授权卡，等待用户决策：
      approve → 执行删除；reject → 取消；超时 → fail-closed 不删除。

    Args:
        story_id: Story ID
        reason: 删除理由（可选）

    Returns:
        JSON: 删除结果 / 拒绝 / 超时 / 错误
    """
    try:
        ensure_schema()
    except Exception:
        pass

    # ── 1. 验证 Story 存在 · Validate Story exists ──
    try:
        story = get_issue(story_id)
    except KeyError as exc:
        detail = str(exc.args[0]) if exc.args else story_id
        return json.dumps(
            {"error": _locales.t("story.not_found", story_id=detail)},
            ensure_ascii=False,
        )
    # 统一解析：story_id 可以是内部 id 或 KEY-123 ⇒ 之后一律用规范内部 id。
    story_id = str(getattr(story, "id", "") or story_id)

    # ── 2. 引擎/适配器未注入 → 直接报错（不静默等待超时） ──
    if _engine is None:
        return json.dumps(
            {"error": _locales.t("story.engine_not_configured")},
            ensure_ascii=False,
        )
    if _adapter is None:
        return json.dumps(
            {"error": _locales.t("story.adapter_not_configured")},
            ensure_ascii=False,
        )

    # ── 3. 防重复申请 · Prevent duplicate pending requests ──
    if _engine.has_pending("story.delete", f"Story {story_id}"):
        return json.dumps({
            "error": _locales.t("story.duplicate_pending"),
            "story_id": story_id,
        }, ensure_ascii=False)

    # ── 4. 通过审批引擎申请（P0 强制审批）· Request via approval engine (P0) ──
    # 阻塞等待用户决策：approve → 删除；reject/timeout → fail-closed
    async with approval_guard(
        action="story.delete",
        target=f"Story {story_id}",
        # 🔴 要不要人类点头，由**动作级声明**决定（P0 ⇒ 发卡等人；
        #    声明改成 None ⇒ P2「仅审计、不阻塞」）。工具不再自己写死这一档。
        risk_level=tool_policy.approval_level("story_delete"),
        requester=_agent_profile or "agent:unknown",
        chat_id=_chat_id,
        context={
            "story_id": story_id,
            "story_title": getattr(story, "title", ""),
            "reason": reason,
        },
        timeout=APPROVAL_TTL_SECONDS,
        engine=_engine,
        adapter=_adapter,
    ) as req:
        if req.approved():
            # 用户批准 → 执行删除 · User approved → execute deletion
            try:
                existed = delete_issue(story_id)
            except Exception as exc:
                return json.dumps({
                    "status": "delete_failed",
                    "story_id": story_id,
                    "approval_id": req.id,
                    "error": str(exc),
                }, ensure_ascii=False)
            if not existed:
                return json.dumps({
                    "status": "not_found",
                    "story_id": story_id,
                    "approval_id": req.id,
                    "message": _locales.t("story.already_gone"),
                }, ensure_ascii=False)
            return json.dumps({
                "status": "deleted",
                "story_id": story_id,
                "approval_id": req.id,
                "message": _locales.t("story.deleted"),
            }, ensure_ascii=False)

        if req.rejected():
            # 用户拒绝 → 取消删除 · User rejected → cancel deletion
            return json.dumps({
                "status": "rejected",
                "story_id": story_id,
                "approval_id": req.id,
                "message": _locales.t("story.rejected"),
            }, ensure_ascii=False)

        # 超时 → fail-closed 不删除 · Timeout → do NOT delete
        return json.dumps({
            "status": "timeout",
            "story_id": story_id,
            "approval_id": req.id,
            "message": _locales.t("story.timeout"),
        }, ensure_ascii=False)

    # 不可达 · Unreachable — defensive fallback（所有分支已返回）
    return json.dumps({
        "status": "error",
        "message": _locales.t("story.unexpected_state"),
    }, ensure_ascii=False)


STORY_DELETE_TOOL_DEF: dict[str, Any] = {
    "name": "story_delete",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 删 Story（破坏性）⇒ 🔴 **必须人类审批**（P0，人类授权才执行）。
    # 汇总回合不给（审批类动作本轮结构性拿不到 —— 那是「执行」，不是「收敛」）。
    "policy": declare(
        tool="story_delete",
        sole={
            "risk": RISK_DANGEROUS,
            "approval": "P0",
            "summary_turn": False,
            "class": CLASS_EXECUTE,
            "hint": "delete-story",
        },
    ),
    "description": (
        "删除 Story · Delete Story (requires user approval).\\n"
        "调用后通过审批引擎发送飞书授权卡并等待用户确认，不直接删除。\\n"
        "Sends a Feishu approval card via the approval engine and waits — does NOT delete directly."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "story_id": {
                "type": "string",
                "description": (
                    "Story ID 或 ``KEY-123``（要删除的需求单 ID；内部 id 优先）"
                ),
            },
            "reason": {
                "type": "string",
                "description": "删除理由 · Reason for deletion（可选 / optional）",
            },
        },
        "required": ["story_id"],
    },
    "handler": handler,
}
