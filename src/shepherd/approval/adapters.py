"""平台适配器层 · Platform Approval Adapters — 只做前端渲染 + 事件翻译，不懂业务.

协议 · Protocol:
- ApprovalAdapter: send_approval_request / send_approval_resolved / parse_callback
- FeishuApprovalAdapter（首批实现）:
  - 发送：飞书交互卡片（P0 header red / P1 orange 风险视觉分级）
  - 回调：parse_callback 从飞书事件解包，兼容 dict/str 两种 value 形态
    （现有兼容逻辑从 run_feishu._handle_card_action 收敛到适配器内）

按钮 value 约定 · Button value contract:
    {"shepherd_action": "approve"|"reject", "approval_id": "..."}
对齐 Hermes 的 hermes_action 拦截模式（gateway/platforms/feishu.py）。

i18n：所有用户可见文案走 `locales.t()`（approval.* 命名空间），禁止硬编码。
     卡片构建方法接收 locale 参数（classmethod 默认 env → en），
     实例方法用 `self.locales`（__init__ 注入，gateway 传 zh）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Optional

from ..locales import LocaleManager
from .engine import ApprovalRequest

# 回调消息发送函数签名 · send_message_fn(chat_id, content, msg_type='interactive') -> Any
SendMessageFn = Callable[..., Any]


@dataclass
class ApprovalCallback:
    """标准回调事件 · Standard callback event (platform-translated decision)."""
    approval_id: str
    action: str          # approve / reject
    decided_by: str      # 平台用户标识（如飞书 open_id）


class ApprovalAdapter:
    """审批适配器协议 · Approval adapter protocol (frontend rendering + event translation).

    引擎调 send_* 渲染前端；run_feishu 调 parse_callback 把平台回调翻译成决策。
    """

    async def send_approval_request(self, chat_id: str, req: ApprovalRequest) -> bool:
        """渲染审批 UI 给用户；返回是否发送成功."""
        raise NotImplementedError

    async def send_approval_resolved(self, chat_id: str, req: ApprovalRequest) -> None:
        """可选：决策结果回执（批准/拒绝后告知业务方/用户）."""
        raise NotImplementedError

    def parse_callback(self, raw_event: Any) -> ApprovalCallback | None:
        """把平台回调翻译成标准事件（approval_id + action）."""
        raise NotImplementedError


class FeishuApprovalAdapter(ApprovalAdapter):
    """飞书审批适配器 · Feishu approval adapter (first implementation).

    Args:
        send_message_fn: 异步发送函数，签名 (chat_id, content, msg_type='interactive') -> Any
        locale: 语言（默认 SHEPHERD_LANGUAGE env → en），卡片/回执走 locales.t()
    """

    # 按钮 value 的 key · Button value keys (aligned with run_feishu dispatch)
    VALUE_ACTION_KEY = "shepherd_action"
    VALUE_ID_KEY = "approval_id"

    def __init__(self, send_message_fn: SendMessageFn | None = None, locale: str | None = None):
        self._send_message_fn = send_message_fn
        self.locales = LocaleManager(locale)

    # ── 发送 · Send ──

    async def send_approval_request(self, chat_id: str, req: ApprovalRequest) -> bool:
        """发送飞书审批交互卡 · Send Feishu approval interactive card.

        「但凡卡片发送也留痕」：本卡走出站的**另一条**路（``adapter.send_message``
        直调，``msg_type='interactive'`` —— 见 ``run_feishu`` 的已知例外），
        投递层看不到它 ⇒ 在这里补一行 ``[card] approval …`` 留痕
        （卡片 id / 目标 / 正文指纹 / 结果；失败也留，绝不静默）。

        留痕只做**加法**：发送语义、异常传播、返回值逐字不变。
        """
        if not chat_id or self._send_message_fn is None:
            return False
        card = self.build_card(req, locale=self.locales.lang)
        payload = json.dumps(card, ensure_ascii=False)
        try:
            returned = await self._send_message_fn(chat_id, payload, msg_type="interactive")
        except Exception as exc:
            self._note_card(chat_id, payload, returned=None, reason=str(exc))
            raise
        self._note_card(chat_id, payload, returned=returned)
        return True

    @staticmethod
    def _note_card(
        chat_id: str, body: str, *, returned: Any = None, reason: str = ""
    ) -> None:
        """审批卡留痕（**失败也留痕**）· Trace one approval card send.

        旁路：留痕自身任何失败都不得影响审批（发送失败仍照旧抛出）。
        导入是**懒加载** —— 审批层不因留痕而依赖网关包（层间仍只靠注入耦合）。
        """
        try:
            from ..gateway import card_trace

            card_trace.note(
                kind=card_trace.KIND_APPROVAL,
                target=chat_id,
                card_id=card_trace.message_id_of(returned),
                source="system",
                body=body,
                result=card_trace.RESULT_FAIL if reason else card_trace.RESULT_OK,
                reason=reason,
                form=card_trace.FORM_CARD,
                agent=card_trace.current_agent(),
            )
        except Exception:  # noqa: BLE001 - 留痕绝不拖垮审批
            return

    async def send_approval_resolved(self, chat_id: str, req: ApprovalRequest) -> None:
        """决策结果回执 · Decision receipt (approved / rejected).

        v2: 卡片回调已返回更新后的卡片（build_resolved_card），用户可直接看到
        决策结果 — 不再发送额外复述消息（用户反馈冗余）。仅保留日志。
        """
        if not chat_id or self._send_message_fn is None:
            return
        print(
            f"[approval] resolved receipt suppressed (card updated): {req.id} -> {req.status}",
            flush=True,
        )

    # ── 回调翻译 · Callback translation ──

    def parse_callback(self, raw_event: Any) -> ApprovalCallback | None:
        """从飞书事件解包标准回调 · Parse Feishu card action into ApprovalCallback.

        兼容 dict/str 两种 value 形态：
        - 飞书 SDK 解析后 value 为 dict
        - 旧版交互卡片 / 手动构造可能为 JSON 字符串
        """
        event = raw_event.get("event", {}) if isinstance(raw_event, dict) else {}
        action = event.get("action", {}) or {}
        value_raw = action.get("value", {})
        value = self._normalize_value(value_raw)
        if not isinstance(value, dict):
            return None

        shepherd_action = value.get(self.VALUE_ACTION_KEY, "")
        approval_id = value.get(self.VALUE_ID_KEY, "")
        if shepherd_action not in ("approve", "reject") or not approval_id:
            return None

        operator = event.get("operator", {}) or {}
        decided_by = (
            operator.get("open_id", "")
            or operator.get("user_id", "")
            or ""
        )
        return ApprovalCallback(
            approval_id=str(approval_id),
            action=shepherd_action,
            decided_by=decided_by,
        )

    @staticmethod
    def _normalize_value(value_raw: Any) -> Any:
        """归一化回调 value · Normalize callback value (dict or JSON string).

        循环剥 JSON 字符串层（处理飞书双重/多重编码：SDK 反序列化后 value 是
        str 且内容还是被转义的 JSON——json.loads 一层后仍是 str，剥到 dict 为止）。
        最多剥 3 层兜底；无法再剥时返回当前值（由调用方 isinstance dict 兜底）。
        """
        value = value_raw
        for _ in range(3):
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except (json.JSONDecodeError, TypeError):
                    return value  # 无法再剥，返回当前值
            else:
                break
        return value or {}

    # ── 卡片构建 · Card building ──

    @classmethod
    def build_card(cls, req: ApprovalRequest, locale: str | None = None) -> dict:
        """构建飞书审批交互卡 · Build Feishu approval interactive card.

        action='story.delete' → 复刻旧版 _build_approval_card（用户已习惯的
        标题/文案/按钮，value 含 shepherd_action，）；
        其他 action → 通用审批卡（P0 header red / P1/P2 orange 风险视觉分级）。

        Args:
            req: ApprovalRequest
            locale: 语言（默认 env → en）；实例调用方传 self.locales.lang
        """
        lm = LocaleManager(locale)
        if req.action == "story.delete":
            return cls._build_story_delete_card(req, lm)
        return cls._build_generic_card(req, lm)

    @classmethod
    def _build_story_delete_card(cls, req: ApprovalRequest, lm: LocaleManager) -> dict:
        """Story 删除审批卡 · Story delete approval card（对齐旧版文案/按钮）.

        样式与旧 `story_delete._build_approval_card` 一致（用户已习惯）：
        - header: red（P0 高危）
        - 文案: Story / ID / 理由 / 永久删除警告
        - 按钮: ✅ 确认删除 · Confirm（primary） / ❌ 取消 · Cancel（default）
        - value: 含 shepherd_action + approval_id（新引擎回调路径）
        """
        t = lm.t
        ctx = req.context_dict()
        story_title = ctx.get("story_title", "")
        story_id = ctx.get("story_id", "")
        reason = ctx.get("reason", "")
        reason_text = reason if reason else t("approval.no_reason")
        story_display = story_title if story_title else (req.target or story_id or "—")

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "red",
                "title": {"content": t("approval.confirm_delete_title"), "tag": "plain_text"},
            },
            "elements": [
                {
                    "tag": "markdown",
                    "content": (
                        f"{t('approval.field_story', story=story_display)}\n"
                        f"{t('approval.field_id', id=story_id)}\n"
                        f"{t('approval.field_reason', reason=reason_text)}\n\n"
                        f"{t('approval.permanent_delete')}"
                    ),
                },
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": t("approval.confirm_delete_btn")},
                            "type": "primary",
                            "value": json.dumps({
                                "shepherd_action": "approve",
                                "approval_id": req.id,
                            }),
                        },
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": t("approval.cancel_btn")},
                            "type": "default",
                            "value": json.dumps({
                                "shepherd_action": "reject",
                                "approval_id": req.id,
                            }),
                        },
                    ],
                },
            ],
        }

    @classmethod
    def build_resolved_card(
        cls, *, decision: str, decided_by: str = "", locale: str | None = None
    ) -> dict:
        """构建已决策审批卡 · Build resolved approval card (buttons removed + decision shown).

        对齐 Hermes `_build_resolved_approval_card`（gateway/platforms/feishu.py L2006）：
        卡片回调响应中返回更新后的卡片，客户端立即同步显示决策结果（按钮消失即置灰，
        所有客户端看到同一状态）。不包含按钮 — 决策后不可再操作。

        Args:
            decision: 'approve' | 'reject'
            decided_by: 决策人标识（飞书 open_id 或用户名）
            locale: 语言（默认 env → en）；实例调用方传 self.locales.lang
        """
        lm = LocaleManager(locale)
        t = lm.t
        approved = decision == "approve"
        # v2: 标题去重 — locale 文案自带 ✅/❌（approval.approved="✅ 已批准" / "✅ Approved"），
        # 不再硬编码 icon 前缀，避免出现 "✅ ✅ 已批准"。
        label = t("approval.approved") if approved else t("approval.rejected")
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "green" if approved else "red",
                "title": {"content": label, "tag": "plain_text"},
            },
            "elements": [
                {
                    "tag": "markdown",
                    "content": t("approval.decided_by", decided_by=decided_by or "—"),
                },
            ],
        }

    @classmethod
    def _build_generic_card(cls, req: ApprovalRequest, lm: LocaleManager) -> dict:
        """通用审批卡 · Generic approval card (non-story.delete actions)."""
        t = lm.t
        header_template = "red" if req.risk_level == "P0" else "orange"
        risk_label = (
            t("approval.risk_p0") if req.risk_level == "P0"
            else t("approval.risk_p1") if req.risk_level == "P1"
            else t("approval.risk_p2")
        )
        requester_text = req.requester or t("approval.unspecified")

        ctx_lines: list[str] = []
        for k, v in (req.context_dict() or {}).items():
            ctx_lines.append(f"- **{k}**: {v}")
        context_text = (f"\n{t('approval.details')}:\n" + "\n".join(ctx_lines)) if ctx_lines else ""

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": header_template,
                "title": {"content": t("approval.title", action=req.action), "tag": "plain_text"},
            },
            "elements": [
                {
                    "tag": "markdown",
                    "content": (
                        f"{t('approval.field_action', action=req.action)}\n"
                        f"{t('approval.field_target', target=req.target or '—')}\n"
                        f"{t('approval.field_risk', risk=risk_label)}\n"
                        f"{t('approval.field_requester', requester=requester_text)}\n"
                        f"{t('approval.field_created', created=req.created_at or '—')}"
                        f"{context_text}\n\n"
                        f"{t('approval.requires_approval')}"
                    ),
                },
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": t("approval.approve_btn")},
                            "type": "primary",
                            "value": json.dumps({
                                "shepherd_action": "approve",
                                "approval_id": req.id,
                            }),
                        },
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": t("approval.reject_btn")},
                            "type": "default",
                            "value": json.dumps({
                                "shepherd_action": "reject",
                                "approval_id": req.id,
                            }),
                        },
                    ],
                },
            ],
        }
