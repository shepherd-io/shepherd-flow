"""story_owner tool — 查看 / 转让 Story 所有权（P0 · 设计 §L2.5）。

两类动作 · Two actions:

  - ``view``     —— **只读**：这条 Story 的所有者是谁、当前身份有没有调度权、
                    以及最近的判定留痕（**含被拒的**）
  - ``transfer`` —— **转让所有权**：**只由人类显式指定触发**

🔴 「人类显式指定」的判据不是模型自述，而是**入站通道**（``channel``）::

    gateway.outbound_identity.channel()

      - ``human``（飞书 / CLI / mock —— 人类开口）⇒ 允许转让
      - ``system``（牧笛 —— 另一个智能体开口）   ⇒ **拒绝**（那是「本体自行转让」）
      - 空（通道未知：定时 / 单测）              ⇒ **拒绝**（保守：不视为人类指定）

  为什么通道未知要拒：让「不确定」往「不放权」偏 —— 反方向的错误（把智能体的
  自作主张当成人类指令）恰好就是本次要根治的行为（设计 §L2.5 约束 ④）。

⚠️ 转让**不改**``created_by_incarnation``（创建归属是历史事实，谁开的永远是谁开的）
—— 改的是**权限现状**（谁能派）。两者互不推导，所以不会「转完所有权连历史也改了」。

Design: 设计文档「本体唤醒的意义 & Story 派发权」§L2.5（P0 卡）
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)


def _trigger_for(actor) -> str:
    """把「入站通道」翻成「转让触发来源」· Channel → transfer trigger.

    ⚠️ 通道未知 ⇒ ``agent``（**不**当成人类指定）：见模块头的判据。
    """
    from ..flow import story_owner as owner_model

    if actor.is_human_channel:
        return owner_model.TRIGGER_HUMAN
    if actor.channel == owner_model.CHANNEL_SYSTEM:
        return owner_model.TRIGGER_AGENT
    return owner_model.TRIGGER_AGENT


async def handler(
    action: str = "view",
    story_id: str = "",
    new_owner: str = "",
) -> str:
    """查看 / 转让 Story 所有权 · Inspect or transfer Story ownership.

    Args:
        action: ``view``（只读）| ``transfer``（转让，仅人类显式指定可生效）
        story_id: 目标 Story ID（两个动作都必填）
        new_owner: 新所有者的 **本体 agent id**（仅 ``transfer`` 用；分身形态会被拒）

    Returns:
        JSON 结果；被拒时 ``{"allowed": false, "reason": …}``（**被拒也留痕**）。
    """
    from ..flow import story_owner as owner_model

    act = action.lower().strip() or "view"
    sid = (story_id or "").strip()

    if act == "view":
        if not sid:
            return json.dumps(
                {"error": "story_id is required"}, ensure_ascii=False
            )
        data = owner_model.status(sid)
        data["recent_events"] = owner_model.events(sid, limit=10)
        return json.dumps(data, ensure_ascii=False)

    if act != "transfer":
        return json.dumps({
            "error": f"Unknown action: '{action}'. Must be 'view' or 'transfer'.",
        }, ensure_ascii=False)

    if not sid or not new_owner:
        return json.dumps({
            "error": "story_id and new_owner are required for transfer",
        }, ensure_ascii=False)

    actor = owner_model.current_actor()
    decision = owner_model.transfer_owner(
        sid, new_owner, trigger=_trigger_for(actor), actor=actor,
    )
    payload = decision.to_dict()
    payload["trigger_source"] = _trigger_for(actor)
    payload["channel"] = actor.channel or "(unknown)"
    if not decision.allowed:
        payload["hint"] = (
            "转让**只由人类显式指定**触发（设计 §L2.5 约束 ④）。"
            "本体自行转让一律不生效；若确需转让，请让人类在人类通道（飞书 / CLI）"
            "明确指定新所有者 · Transfers only take effect on an explicit human "
            "instruction; ask the human to say so on the human channel."
        )
    else:
        payload["hint"] = "所有权已转让（单值覆盖 ⇒ 原所有者不再有调度权）"
    return json.dumps(payload, ensure_ascii=False)


STORY_OWNER_TOOL_DEF: dict[str, Any] = {
    "name": "story_owner",
    "description": (
        "查看或转让 Story 的所有权 · Inspect or transfer Story ownership.\n"
        "每条 Story **有且仅有一个所有者**，且**只有所有者可以调度**"
        "（派发 / 拆解 / 推进）；所有者**必须是本体**（分身不得担任）。\n"
        "action='view'     → 只读：所有者 / 我有没有调度权 / 最近判定留痕\n"
        "action='transfer' → 转让所有权（**只由人类显式指定触发**："
        "本体自行转让**不生效**，且会被留痕记录）。\n"
        "🚫 不要试图用本工具给自己或同伴「放权」—— 判据在入站通道，不在参数。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["view", "transfer"],
                "description": "view = 只读查看；transfer = 转让（仅人类显式指定生效）",
                "default": "view",
            },
            "story_id": {
                "type": "string",
                "description": "目标 Story ID",
            },
            "new_owner": {
                "type": "string",
                "description": (
                    "新所有者的**本体 agent id**（仅 transfer 用）。"
                    "分身形态（如 'X#3' / '名·3号'）会被拒绝 —— 分身不得担任所有者。"
                ),
            },
        },
        "required": ["story_id"],
    },
    "handler": handler,
}
