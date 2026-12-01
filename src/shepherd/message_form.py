"""出站意图 · Outbound intents — **平台无关**的形态意图（形态由适配器决定）。

用户原则（2026-09-25）:

    「我们所有的往飞书发的途径，**必须是统一的**。飞书适配器这边有发飞书消息的
     统一路径。**卡片形式也是飞书适配器这边处理的**，所以**卡片本身应该由飞书
     适配器这边来处理**。如果是**其他平台**的话，那它的**形式就不一样**，
     **不一定是卡片**。」

⇒ 上层只表达**意图**（要富形态 / 要文本 / 按钮是什么），**平台适配器**决定怎么实现：

    - 飞书富形态 = 交互卡片（``msg_type='interactive'``）
    - 其他平台**不一定是卡片**（由各自的适配器决定）

平台特有的东西（``msg_type`` 名字 / 卡片 JSON 结构）**一律不许**出现在上层 ——
那些字面量只许活在飞书侧（``gateway/feishu_card.py`` / ``gateway/feishu_adapter.py`` /
``feishu.py``）：见 ``tests/test_outbound_form_ownership.py``。

本模块是**叶子**（不 import 包内任何模块）—— 审批层与网关层共用这套词汇，
不因此互相依赖（与 ``locales`` / ``paths`` 同一纪律）。

Design: docs/design/gateway.md（出站分层 · 唯一投递层）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ── 富形态意图的「类型」（语义，不是平台形态）· Rich-form kinds ──────────────
#: 终态通报 / 通道交付（任务 · Story 完成通知…）
KIND_NOTICE = "notice"
#: 审批（需要人类按按钮决策）
KIND_APPROVAL = "approval"
#: 非本体消息（分身 / 系统 / 其他智能体 —— 「邮件投递」样式）
KIND_NON_SELF = "non_self"

# ── 文本形态的**内容格式**（平台无关：内容怎么组织，不是平台怎么渲染）──────
#: 纯文本（原样发出）
CONTENT_PLAIN = "text"
#: Markdown 富文本 —— **平台自己决定**怎么渲染（飞书 = post+md）
CONTENT_MARKDOWN = "markdown"


@dataclass(frozen=True)
class Action:
    """富形态里的一个动作（按钮）· One action inside a rich form.

    这是**事实**（要做什么 + 文案 + 主次），不是平台形态 ——
    「怎么把动作编码进回调」由**平台适配器**决定（飞书 = 按钮 value JSON）。

    Args:
        action: 语义动作名（``approve`` / ``reject`` …）—— 平台回调按此翻译。
        label: 按钮文案（由调用方按 locale 给；文案不是形态）。
        style: 语义主次（``primary`` / ``default``）—— 平台自决配色。
        payload: 动作携带的事实（``{"approval_id": "apv-…"}`` 等）——
            平台把它编进自己的回调 payload。
    """

    action: str
    label: str
    style: str = "default"
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class RichForm:
    """富形态**意图** · Rich-form intent（平台无关）.

    Args:
        kind: 意图类型（:data:`KIND_NOTICE` / :data:`KIND_APPROVAL` /
            :data:`KIND_NON_SELF`）；未知值 ⇒ 平台按 ``notice`` 渲染（绝不丢消息）。
        title: 标题（空 ⇒ 由平台渲染时兜底）。
        body: 正文（**逐字保留**；Markdown 语义）。
        fields: 结构化字段（键值对；空 ⇒ 不出现字段区）。
        status: **语义**状态（``ok`` / ``error`` / ``blocked`` / ``P0`` …）
            ⇒ 平台自决视觉（飞书 = 头部配色）。**不是**颜色字面量。
        actions: 动作列表（空 ⇒ 无按钮 ⇒ 平台可以不渲染成卡片）。
        footer: 底部备注（**纯文本**，平台自决落点：飞书 = 卡片底部 ``note``；
            平台没有底部区 ⇒ 由适配器自行决定，**不允许**为空时改变既有结构）。
            语义是「谁在什么时候做了这件事」，不是颜色/形态。
        fields_vertical: 字段区是否**整行竖向排列**（一字段一行）。平台无关的
            排版意图；默认 ``False`` ⇒ 沿用平台既有排布（飞书 = 两列网格）。
    """

    kind: str = KIND_NOTICE
    title: str = ""
    body: str = ""
    fields: dict[str, Any] = field(default_factory=dict)
    status: str = ""
    actions: tuple[Action, ...] = ()
    footer: str = ""
    fields_vertical: bool = False


def as_rich_form(form: Any) -> RichForm | None:
    """把任意入参归一成 :class:`RichForm`（不是富形态 ⇒ ``None``）· Coerce.

    通道协议允许两种入参：**意图**（RichForm）与**已渲染好**的平台 payload
    （历史调用方传 dict）—— 后者原样透传，本函数返回 ``None``。
    """
    if isinstance(form, RichForm):
        return form
    if isinstance(form, dict) and ("kind" in form or "title" in form or "body" in form):
        # 宽松兼容：调用方用 dict 表达意图（历史写法 / 外部集成）
        actions = tuple(
            Action(**a) if isinstance(a, dict) else a for a in (form.get("actions") or ())
        )
        return RichForm(
            kind=str(form.get("kind") or KIND_NOTICE),
            title=str(form.get("title") or ""),
            body=str(form.get("body") or ""),
            fields=dict(form.get("fields") or {}),
            status=str(form.get("status") or ""),
            actions=actions,
            footer=str(form.get("footer") or ""),
            fields_vertical=bool(form.get("fields_vertical") or False),
        )
    return None
