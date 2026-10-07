"""收尾声明工具 · declare_closure v1.0

模型**只声明、不发送**：收尾（`deliver` / `answer`）由**框架**在回合边界写出**一次**。

真源：牧笛仓库 `docs/protocol.md` §七·六「投递归属」；本仓设计
`docs/design/flute-adapter.md` §3.2（声明：表达收尾，但不发送）与 §3.3
（闭合型只能声明，不能直发）。

为什么必须这样：模型经工具直发的收尾**不在投递台账里**（失败即终结、无重投路径），
而框架在回合末又会投一次回合末文本 ⇒ 同一收尾被写两次（对端收两条、内容还可能分叉）。
声明把「写」收进框架、把「意图」留给模型 —— 单一写者、每回合每会话至多一条。

多次声明 ⇒ **最后一次为准**；**没有声明 ⇒ 什么都不写**，该会话留在**未闭合可见面**
（可查 ＋ 注入下一轮上下文）。🚫 **不得推断收尾类型**。

🔴 **声明的有效范围 = 声明者所在回合**（本文件与真源同族条款 ``CA`` 同口径）：
写者只有**牧笛回合**的回合边界 —— 人类回合（以及定时 / 执行体这类没有牧笛入站的
回合）里声明收尾**没有写者**（回合末文本就是回答）⇒ **本地拒绝**并给出正确姿势。
判不出回合类型（不经回合边界的调用）⇒ 照 ``CA`` 的「判不出时不挡、但必须留痕」：
放行 ＋ 留痕。判据住在 ``shepherd.flute_closure.round_origin``（回合上下文，
**不是**透传 ``origin``）。
"""

from __future__ import annotations

from .tool_policy import CLASS_DISPATCH, RISK_RISKY_WRITE, declare

from typing import Any


async def _handler(
    target: str,
    closure_type: str,
    body: str,
    conversation_id: str = "",
    story_id: str = "",
) -> str:
    """声明一条收尾（回合边界由框架写出一次）· Declare a closure, don't send it.

    Args:
        target: 目标会话 —— 对端 agent_id（如 ``shepherd:peer-a``）或 ``flute:`` 前缀形态。
        closure_type: 收尾类型 —— ``deliver``（交付闭合，含失败）/ ``answer``（答复一次性咨询）。
        body: 正文（对端可见的那一段）。
        conversation_id: 可选，显式会话 id（缺省用该目标当前的活跃会话）。
        story_id: 可选，脉络锚点（交付绑回同一条 Story）。

    Returns:
        给模型看的确认（含生效类型、是否覆盖了前一次声明、**本回合有没有写者**、
        以及「不声明就不写」的口径）；**本回合没有写者时如实给出被拒原因**，
        绝不无条件回「✅ 已声明」（那会让模型以为已经交付 —— 本卡要治的失败形态）。
    """
    from shepherd import flute_closure

    target = (target or "").strip()
    if target.startswith("flute:"):
        target = target.split(":", 1)[1]
    try:
        record = flute_closure.declare_closure(
            target=target,
            closure_type=closure_type,
            body=body,
            conversation_id=conversation_id,
            story_id=story_id,
        )
    except flute_closure.RoundRefusal as exc:
        # 「本回合没有写者」—— 与「参数写错了」是两件事，救法不同 ⇒ 姿势也不同。
        return (
            f"❌ 收尾声明被拒：{exc}\n"
            "**正确姿势**：收尾声明的有效范围 = **声明者所在回合** —— 只有**牧笛回合**"
            "（牧笛入站开启的那一轮）的回合边界会写出收尾。\n"
            "· 若正在等牧笛对端回话：等它这一轮的入站（`task` / `request` / `feedback` / "
            "`reply`）把你带进牧笛回合，再声明收尾。\n"
            "· 若是要开新会话 / 提问 / 通知：仍然走 `send_message`"
            "（task / request / query / feedback / reply / chat）。"
        )
    except ValueError as exc:
        return (
            f"❌ 收尾声明被拒：{exc}\n"
            "收尾只有 `deliver` / `answer` 两种；开新会话 / 提问 / 通知走 "
            "`send_message`（task / request / query / feedback / reply / chat）。"
        )

    overridden = (
        f"（本回合对 `{record['target']}` 的第 {record['declarations']} 次声明 ⇒ "
        f"**最后一次为准**）"
        if record["declarations"] > 1
        else ""
    )
    if flute_closure.round_origin() == flute_closure.ROUND_FLUTE:
        where = (
            "· 写在哪一轮：本回合是**牧笛回合** ⇒ 框架将在**回合边界写出一次**"
            "（此刻没有发出任何消息）。"
        )
    else:
        # 判不出回合类型（不经回合边界的调用）—— 如实说，不假装一定写得出去。
        where = (
            "· 写在哪一轮：收尾由框架在**回合边界写出一次**（此刻没有发出任何消息）"
            "—— 但**只有牧笛回合有写者**；本回合**没有牧笛入站归属**（判不出）⇒ "
            "这条声明不保证会被写出。人类回合的回合末文本**就是**回答，不需要声明。"
        )
    return (
        f"✅ 已声明收尾：{record['closure_type']} → {record['target']} "
        f"{overridden}\n"
        f"· 幂等键 msg_id={record['msg_id']}（跨重试稳定，重投不会造出第二条）\n"
        f"· 会话 conversation_id={record['conversation_id'] or '（无，由服务端判）'}\n"
        f"{where}\n"
        "没有声明 ⇒ 本轮什么都不写，该会话留在未闭合可见面（可查、注入下一轮上下文）。"
    )


DECLARE_CLOSURE_TOOL_DEF: dict[str, Any] = {
    "name": "declare_closure",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 收尾声明：对外（写动作），汇总回合**放行但要过调用级判据** ——
    # 与本工具的邻居 ``send_message`` 同一把尺子（``outbound_target``：看**发给谁**，
    # 人类放行 / 其他智能体拒）。声明不是「发送」，但它决定回合末会写出一条对外消息，
    # 所以「发给谁」的边界必须在**声明**这一刻就判 —— 等到写出时就晚了。
    "policy": declare(
        tool="declare_closure",
        sole={
            "risk": RISK_RISKY_WRITE,
            "summary_turn": True,
            "class": CLASS_DISPATCH,
            "turn_rules": ("outbound_target",),
        },
    ),
    "description": (
        "声明一条**收尾**（deliver / answer）交给框架在**回合边界写出一次** —— "
        "收尾是**回合级**的：先声明完接着干活也行，多次声明以**最后一次为准**。\n"
        "· deliver → 交付本次协作的产出（含失败），对话闭合\n"
        "· answer  → 答复对端的一次性咨询（query），对话闭合\n"
        "🚫 收尾**不能**用 send_message 直发（本地会拒绝）—— 直发的收尾进不了投递台账，"
        "失败即终结；声明走框架投递管线（重试同键、可对账）。\n"
        "🚫 **收尾声明只在牧笛回合内成立**：写者只有牧笛回合的回合边界 —— 人类回合"
        "（以及定时 / 执行体这类没有牧笛入站的回合）里声明会被**本地拒绝**并给出正确姿势"
        "（那里的回合末文本就是回答，不需要声明）。\n"
        "🚫 **没有声明 ⇒ 本轮不出站**，会话留在未闭合可见面 —— 宁可不发，不猜类型。\n"
        "需要开新会话 / 提问 / 通知时仍用 send_message："
        "task（派单，开新会话）/ request（提需求）/ query（一次性咨询）/ "
        "feedback（有疑问，等 reply）/ reply（答复 feedback）/ chat（FYI）。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "target": {
                "type": "string",
                "description": (
                    "目标会话 —— 对端 agent_id（如 'shepherd:peer-a'，也接受 'flute:' 前缀）。"
                ),
            },
            "closure_type": {
                "type": "string",
                "enum": ["deliver", "answer"],
                "description": (
                    "收尾类型：deliver = 交付闭合（含失败）｜answer = 答复 query（对话关闭）。"
                    "`done` 是 deliver 的 deprecated 别名（等价，可不写）。"
                ),
            },
            "body": {
                "type": "string",
                "description": "正文 —— 对端最终读到的那一段（只发最终交付，不发过程信息）。",
            },
            "conversation_id": {
                "type": "string",
                "description": "可选：显式会话 id；缺省用该目标当前的活跃会话。",
            },
            "story_id": {
                "type": "string",
                "description": "可选：脉络锚点，让交付绑回同一条 Story。",
            },
        },
        "required": ["target", "closure_type", "body"],
    },
    "handler": _handler,
}
