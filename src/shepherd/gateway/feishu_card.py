"""飞书卡片渲染 · Feishu card rendering — **平台特有知识的唯一落脚点**。

为什么 · Why:

    「我们所有的往飞书发的途径，**必须是统一的**……**卡片形式也是飞书适配器这边
     处理的**，所以**卡片本身应该由飞书适配器这边来处理**。」
    —— 用户原则 2026-09-25

⇒ 上层（审批层 / 通道协议 / 投递层 / 状态层 / knock 轮询）只表达**意图**
（“要富形态” / “按钮是什么” / “语义状态是什么”），**卡片 JSON 与**
``msg_type='interactive'`` **只许出现在飞书侧**：

    - 本模块 —— 卡片 JSON 结构（``config.wide_screen_mode`` / ``header.template`` /
      ``elements`` / 按钮 value 编码）
    - ``gateway/feishu_adapter.py`` —— ``msg_type`` ⇒ 飞书 API payload 的**唯一**翻译点
    - ``feishu.py`` —— 飞书 IM API 调用

其他平台有自己的渲染（**不一定是卡片**）：由各自的适配器决定。

渲染入口 · Renderers:

    - :func:`build_card` —— 终态 / 通道交付卡（标题 + 正文 + 字段 + 语义状态配色）
    - :func:`build_non_self_card` —— 非本体消息卡（「邮件投递」：有来源 / 有标题 / 有边界）
    - :func:`build_approval_card` —— 审批交互卡（按钮 value 含 ``shepherd_action``）
    - :func:`build_approval_resolved_card` —— 已决策审批卡（三段式：头部决策态 +
      **主体逐字留存** + 底部「审批人 · 审批时间」；按钮移除）
    - :func:`render_rich` —— **通道协议**入口：平台无关意图 ⇒ 卡片 JSON

> 文案**不**在本模块：卡片里的字由调用方按 locale 给（审批层的
> ``build_approval_intent`` 用 ``locales.t()`` 组装意图的正文与按钮文案）；
> 本模块只管**结构**。这条分工让 i18n 仍走 ``locales`` 单一真源。

Design: docs/design/gateway.md（出站分层 · 唯一投递层）
"""

from __future__ import annotations

import json as _json
from typing import Any, Optional

from ..locales import LocaleManager
from ..message_form import KIND_APPROVAL, Action, RichForm, as_rich_form

# ── 语义状态 ⇒ 头部配色 · Semantic status → header template ────────────────
#: 状态是**语义**（``ok`` / ``P0``…），颜色是**飞书**的事 —— 表只在本模块。
_STATUS_TEMPLATES: dict[str, str] = {
    "ok": "green",
    "completed": "green",
    "approved": "green",
    "error": "red",
    "failed": "red",
    "timeout": "red",
    "escalated": "red",
    "blocked": "orange",
    "suspended": "orange",
    "cancelled": "grey",
    # 中性通报（生命周期卡片：创建）/ 需要注意（恢复）—— 语义色，不是颜色字面量
    "info": "blue",
    "warning": "orange",
    # 审批风险等级（语义）⇒ 高危红 / 常规橙（与既有视觉分级逐字一致）
    "P0": "red",
}
#: 审批的默认配色（P0 高危 ⇒ red；其余 ⇒ orange，与既有视觉分级一致）
_APPROVAL_TEMPLATE_DEFAULT = "orange"

#: 非本体消息卡片的头部配色 · Header templates for non-self cards.
#: 来源 ⇒ 配色（**一眼可辨**：三种非本体来源各自可辨，且都**不是**本体消息的形态
#: —— 本体消息是普通消息，根本没有头部）
SOURCE_HEADER_TEMPLATES: dict[str, str] = {
    "avatar": "blue",
    "system": "orange",
    "other_agent": "turquoise",
}
_SOURCE_TEMPLATE_FALLBACK = "grey"


def build_card(
    title: str,
    markdown: str,
    fields: dict[str, Any],
    status: str,
    *,
    note: str = "",
    fields_vertical: bool = False,
) -> dict[str, Any]:
    """飞书交互卡片（富形态）：状态标识 + 结构化字段 + 正文 + 可选底部备注。

    终态 / 通道交付用（原 ``gateway/delivery_channels.build_card``，逐字搬来 ——
    结构是飞书的事，不该留在**通道协议**层）。

    Args:
        note: 底部备注（纯文本 —— 卡片 1.0 的 ``note`` 元素）。空串 ⇒ 结构
            **逐字不变**（既有调用零回归）。
        fields_vertical: 字段区**一字段一行**（``is_short=False``）；默认
            ``False`` ⇒ 两列网格（既有调用逐字不变）。
    """
    elements: list[dict[str, Any]] = []
    if markdown:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": markdown[:3000]}})
    if fields:
        elements.append({"tag": "hr"})
        elements.append({
            "tag": "div",
            "fields": [
                {
                    "is_short": not fields_vertical,
                    "text": {"tag": "lark_md", "content": f"**{k}**\n{v}"},
                }
                for k, v in list(fields.items())[:10]
            ],
        })
    if not elements:
        elements = [{"tag": "div", "text": {"tag": "lark_md", "content": title}}]
    footer = (note or "").strip()
    if footer:
        # 卡片 1.0 的底部备注：灰字、不可点、不参与排版（2.0 不支持 note，故不混用）
        elements.append({
            "tag": "note",
            "elements": [{"tag": "plain_text", "content": footer[:200]}],
        })
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": _STATUS_TEMPLATES.get(status, "blue"),
            "title": {"tag": "plain_text", "content": title[:120]},
        },
        "elements": elements,
    }


def build_non_self_card(
    *,
    source: str,
    head_title: str,
    from_line: str,
    kind_line: str,
    title_line: str = "",
    body: str = "",
    boundary_line: str = "",
) -> dict[str, Any]:
    """「非本体消息」卡片结构（「邮件投递」）· Non-self message card structure.

    结构（**有来源 / 有标题 / 有边界**）::

        ┌ 📨 非本体消息 · {署名}          ← head_title（有来源，抬头一眼可见）
        │ {from_line}                     ← 来源（明确写出来）
        │ {kind_line}                     ← 类型（三种非本体可辨）
        ├ ── 分隔 ──
        │ {title_line}                    ← 有标题（摘要一句；空 ⇒ 不出现该行）
        │ {body}                          ← 正文（**逐字保留**）
        ├ ── 分隔 ──
        └ {boundary_line}                 ← 有边界（本体在话题里回）

    文案由调用方（``gateway/non_self_card``，走 ``locales``）给；本模块只管**结构**。
    """
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": "\n".join([from_line, kind_line]),
            },
        }
    ]
    if (title_line or "").strip():
        elements.append({
            "tag": "div",
            "text": {"tag": "lark_md", "content": title_line},
        })
    elements.append({"tag": "hr"})
    if (body or "").strip():
        elements.append({
            "tag": "div",
            "text": {"tag": "lark_md", "content": body},
        })
        elements.append({"tag": "hr"})
    # 边界（**最后**一行）：这不是本体发的 —— 本体在**本卡片的话题里**回
    elements.append({
        "tag": "note",
        "elements": [{"tag": "plain_text", "content": boundary_line}],
    })
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": SOURCE_HEADER_TEMPLATES.get(source, _SOURCE_TEMPLATE_FALLBACK),
            "title": {"tag": "plain_text", "content": head_title},
        },
        "elements": elements,
    }


def _button(action: Action) -> dict[str, Any]:
    """动作 ⇒ 飞书按钮（**回调编码在飞书侧**）· Action → Feishu button.

    ``value`` 是**飞书回调** payload（``shepherd_action`` + ``approval_id``）——
    这个编码属于平台，故只在本模块出现（``run_feishu`` 的 ``parse_callback``
    与之配对）。
    """
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": action.label},
        "type": action.style,
        "value": _json.dumps({
            "shepherd_action": action.action,
            **dict(action.payload or {}),
        }),
    }


def build_approval_card(*, title: str, body: str, status: str, actions: tuple[Action, ...]) -> dict:
    """审批交互卡结构（标题 + 正文 + 按钮）· Approval card structure.

    风险视觉分级：``status='P0'`` ⇒ red ／ 其余 ⇒ orange（与既有实现逐字一致）。
    """
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": _STATUS_TEMPLATES.get(status, _APPROVAL_TEMPLATE_DEFAULT),
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": [
            {"tag": "markdown", "content": body},
            {"tag": "action", "actions": [_button(a) for a in actions]},
        ],
    }


def _format_decided_at(value: Any) -> str:
    """审批时间的显示形态 · Normalize the decision timestamp.

    审批时间 = **卡片回调到达时刻**（调用方给的 ``datetime`` 或已格式化的字符串）；
    这里只负责归一成 ``YYYY-MM-DD HH:MM``。无值 ⇒ 空串（底部只显示审批人）。
    """
    if not value:
        return ""
    if hasattr(value, "strftime"):
        try:
            return value.strftime("%Y-%m-%d %H:%M")
        except Exception:  # noqa: BLE001 - 格式化失败 ⇒ 不显示时间，不炸回调
            return ""
    return str(value).strip()


def _decision_note(t: Any, decided_by: str, decided_at: Any) -> str:
    """底部 note 文案：``审批人：X · 审批时间：YYYY-MM-DD HH:MM`` · Footer note."""
    approver = (decided_by or "").strip() or "—"
    parts = [t("approval.decided_by", decided_by=approver)]
    when = _format_decided_at(decided_at)
    if when:
        parts.append(t("approval.decided_at", decided_at=when))
    return " · ".join(parts)


def build_approval_resolved_card(
    *,
    decision: str,
    body_main: str = "",
    title: str = "",
    decided_by: str = "",
    decided_at: Any = "",
    locale: str | None = None,
    action: str = "",
    scope: str = "once",
) -> dict:
    """已决策审批卡 · Resolved approval card（三段式 · 按钮移除）.

    结构（三段式 · Three sections）::

        ┌ ✅ 已批准 · 原标题              ← 头部：绿/红 + 决策标签（待决策是橙/红 + 原标题）
        │ {body_main}                    ← 主体：**与发送时逐字相同**（一个字符都不动）
        │ {决策状态句}                    ← 末段状态句被替换（原「需要您的授权」→ 决策结果）
        └ 审批人：X · 审批时间：…          ← 底部 note（待决策卡没有这一行）

    卡片回调响应里返回更新后的卡片，客户端立即同步显示决策结果（按钮消失即置灰，
    所有客户端看到同一状态）。不包含按钮 — 决策后不可再操作。

    Args:
        decision: ``'approve'`` | ``'reject'``
        body_main: 审批**主体**（不含末段状态句；空 ⇒ 不渲染正文，只有底部）
        title: 原标题（接在决策标签之后，便于同一会话里辨识是哪张卡）
        decided_by: 决策人标识（飞书 open_id 或用户名）
        decided_at: 审批时间（**卡片回调到达时刻**，字符串或 ``datetime``）
        locale: 语言（默认 env → en）
        scope: 生效作用域（once / session / always）—— 批准类状态句按它换一句（设计 §8.4）
    """
    lm = LocaleManager(locale)
    t = lm.t
    approved = decision == "approve"
    if action == "story.complete":
        # 验收卡：决策后不再重复「等待验收」，直接给验收结论
        label = t("approval.accepted") if approved else t("approval.reworked")
        head_title = label
        sentence = (
            t("approval.decision_sentence_accepted")
            if approved
            else t("approval.decision_sentence_reworked")
        )
    else:
        # 标题去重 — locale 文案自带 ✅/❌（approval.approved / approval.rejected），
        # 不再硬编码 icon 前缀，避免出现 "✅ ✅ 已批准"。
        label = t("approval.approved") if approved else t("approval.rejected")
        head_title = f"{label} · {title.strip()}" if title.strip() else label
        if not approved:
            sentence = t("approval.decision_sentence_rejected")
        elif scope == "session":
            sentence = t("approval.decision_sentence_approved_session")
        elif scope == "always":
            sentence = t("approval.decision_sentence_approved_always")
        else:
            sentence = t("approval.decision_sentence_approved")

    elements: list[dict[str, Any]] = []
    body = body_main if (body_main or "").strip() else ""
    if body:
        elements.append({"tag": "markdown", "content": f"{body}\n\n{sentence}"})
    # 底部（1.0 用 note）：审批人 + 回调时刻。待决策卡（build_approval_card）没有这段。
    elements.append({
        "tag": "note",
        "elements": [
            {"tag": "plain_text", "content": _decision_note(t, decided_by, decided_at)}
        ],
    })
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "green" if approved else "red",
            "title": {"content": head_title, "tag": "plain_text"},
        },
        "elements": elements,
    }


def render_rich(form: Any) -> dict[str, Any]:
    """**通道协议**渲染入口：平台无关意图 ⇒ 飞书卡片 JSON · Render a rich intent.

    - :class:`~shepherd.message_form.RichForm`（意图）⇒ 按 ``kind`` 渲染：
      ``approval`` ⇒ 审批卡（动作 ⇒ 按钮）／ 其余 ⇒ 终态通报卡
    - 已经是 dict 的平台 payload（历史调用方）⇒ **原样透传**（兼容，不改一个字节）

    「上层只说**要富形态**，平台决定**是不是卡片**」—— 这里是飞书的决定。
    """
    intent = as_rich_form(form)
    if intent is None:
        return form if isinstance(form, dict) else {}
    if intent.kind == KIND_APPROVAL:
        return build_approval_card(
            title=intent.title,
            body=intent.body,
            status=intent.status,
            actions=tuple(intent.actions or ()),
        )
    return build_card(
        intent.title,
        intent.body,
        intent.fields,
        intent.status,
        note=intent.footer,
        fields_vertical=intent.fields_vertical,
    )


def message_id_of_response(response: Any) -> str:
    """从飞书响应里取 ``message_id``（取不到 ⇒ 空串）· Extract a message id.

    兼容两种形态：``{"code": 0, "data": {"message_id": "om_…"}}`` 与
    ``SendResult``（``.message_id``）—— 通道 / 审批两条路都用它。
    """
    if response is None:
        return ""
    if isinstance(response, dict):
        data = response.get("data")
        src = data if isinstance(data, dict) else response
        return str(src.get("message_id") or "").strip()
    return str(getattr(response, "message_id", "") or "").strip()


#: 飞书「富形态」在 API 上的形态名 —— **只许**在飞书侧出现（本模块 / feishu_adapter / feishu）
FEISHU_RICH_MSG_TYPE = "interactive"


__all__ = [
    "FEISHU_RICH_MSG_TYPE",
    "SOURCE_HEADER_TEMPLATES",
    "build_approval_card",
    "build_approval_resolved_card",
    "build_card",
    "build_non_self_card",
    "message_id_of_response",
    "render_rich",
]
