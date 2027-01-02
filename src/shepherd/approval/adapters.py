"""平台适配器层 · Platform Approval Adapters — 只做前端渲染 + 事件翻译，不懂业务.

协议 · Protocol:
- ApprovalAdapter: send_approval_request / send_approval_resolved / parse_callback
- FeishuApprovalAdapter（首批实现）:
  - 发送：把审批表达成**意图**（:class:`~shepherd.message_form.RichForm`：标题 /
    正文 / 语义状态 / 动作），交给**注入的富形态出口**（:data:`SendRichFn`）——
    飞书侧 = ``FeishuAdapter.send_rich``（富形态 ⇒ **交互卡片**，见
    ``gateway/feishu_card.py``）；其他平台**不一定是卡片**。
  - 回调：parse_callback 从飞书事件解包，兼容 dict/str 两种 value 形态
    （现有兼容逻辑从 run_feishu._handle_card_action 收敛到适配器内）

🔴 **卡片形态不在本层**（用户原则 2026-09-25）:

    「**卡片形式也是飞书适配器这边处理的**，所以**卡片本身应该由飞书适配器
     这边来处理**。如果是其他平台的话，那它的形式就不一样，**不一定是卡片**。」

⇒ 本层**不得**出现飞书的**消息形态名**（平台 API 的消息类型取值），也**不得**
出现卡片结构那一套键（配置 / 头部 / 元素）—— 那些只许活在**飞书侧**
（``gateway/feishu_card.py`` 渲染 · ``gateway/feishu_adapter.py`` 翻译 ·
``feishu.py`` 调 API，见 ``tests/test_outbound_form_ownership.py``）。
本层只给**文案**（走 ``locales.t()``）与**事实**（动作 / 目标 / 风险 / 按钮 value
里的 ``approval_id``）；「怎么渲染成卡片」「按钮 value 怎么编码」是平台的事。

🔴 **没有会话上下文时不得静默失败**（用户裁定 2026-09-25）:

    审批**本质是给人类的** ⇒ 发起审批的上下文可能**没有会话**（工具调用 /
    分身 / 非会话回合）⇒ ``chat_id`` 为空。此时**回落**到本 profile 的
    home channel（:func:`default_home_channel`），把回落原因与目标**打进留痕**
    并**告警**；回落也不可用 / 没有出口 ⇒ 照旧返回 ``False`` ——
    **fail-closed 语义逐字不变**（由引擎立即置 timeout，绝不放行）。

下面两个 ``build_*`` 是**兼容转发**（把「意图 ⇒ 卡片」的渲染转给飞书侧），
不再自带任何结构 —— 调用方（既有测试 / run_feishu）不改契约。

按钮 value 约定 · Button value contract（**编码在飞书侧**）:
    {"shepherd_action": "approve"|"reject", "approval_id": "..."}
对齐 Hermes 的 hermes_action 拦截模式（gateway/platforms/feishu.py）。

i18n：所有用户可见文案走 `locales.t()`（approval.* 命名空间），禁止硬编码。
     卡片构建方法接收 locale 参数（默认 env → en），
     实例方法用 `self.locales`（__init__ 注入，gateway 传 zh）。
"""

from __future__ import annotations

import inspect
import json
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Optional

from ..locales import LocaleManager
from ..message_form import KIND_APPROVAL, Action, RichForm
from .engine import ApprovalRequest
from ..gateway.issue_display import issue_key

# 富形态出口签名 · Rich-form egress: send_rich_fn(chat_id, form: RichForm) -> Any
# 支持可选 ``reply_to`` 的出口可多收一个关键字（用于把审批卡挂进本轮话题）。
SendRichFn = Callable[..., Any]

#: 当前话题锚点提供者 · Reply-topic provider: reply_to_fn() -> "om_..."
ReplyToFn = Callable[[], str]

#: 无会话上下文时的回落目标 · Fallback-target provider: home_channel_fn() -> ""
HomeChannelFn = Callable[[], str]

# ── 无会话上下文的三种处境 · No-session cases（固定措辞 ⇒ 留痕 reason= 可 grep）──
#: 无会话上下文 ⇒ **已**回落到 home channel（卡片照发）
REASON_NO_SESSION_FALLBACK = "no session chat_id -> home channel fallback"
#: 无会话上下文**且**没配 home channel ⇒ 无路可发
REASON_NO_TARGET = "no session chat_id and no home channel fallback"
#: 未注入富形态出口 ⇒ 无路可发
REASON_NO_EGRESS = "no rich-form egress wired"


def default_home_channel() -> str:
    """本 profile 的飞书 home channel（取不到 ⇒ 空串）· This profile's home channel.

    审批**本质是给人类的** ⇒ 发起审批的上下文**没有会话**（工具调用 / 分身 /
    非会话回合）时，卡片仍应送到**人眼前**：回落到该 profile 的
    ``deployment.home_channel.feishu_chat_id`` —— 单一真源，与 ``/homechannel``
    命令、系统通知、桥接读的是**同一处**（:func:`shepherd._feishu_bridge.profile_home_channel`）。

    这里只**转发**既有回落机制（懒加载 ⇒ 审批层不因兜底而提前依赖别的包，
    层间仍只靠注入耦合），**不新辟配置入口**。

    取不到（未配 / 读不到 / 未设 ``SHEPHERD_PROFILE``）⇒ ``""``，
    由调用方走「**告警 + 留痕**」—— **绝不静默**。本函数自身**绝不抛**。
    """
    try:
        from .._feishu_bridge import profile_home_channel

        return profile_home_channel()
    except Exception:  # noqa: BLE001 - 兜底不可用 ⇒ 空串（调用方告警，不静默）
        return ""


def _masked(target: str) -> str:
    """日志里遮蔽目标会话 · Mask a target for logs.

    红线：日志里**不落真实会话 id**（与 ``gateway.card_trace`` 同一套遮蔽）。
    取不到留痕模块 ⇒ 退**固定占位串**（绝不退回明文）。
    """
    try:
        from ..gateway import card_trace

        return card_trace.mask_target(target)
    except Exception:  # noqa: BLE001 - 遮蔽失败只能更保守
        return "***"


def _scrub(text: Any) -> str:
    """日志里清洗自由文本（异常原因）· Scrub free text for logs.

    走留痕模块同一套清洗（遮蔽会话 id + 折叠单行 + 截断）；
    取不到 ⇒ 保守截断（**绝不**把带 id 的原文直接落日志）。
    """
    try:
        from ..gateway import card_trace

        return card_trace.scrub(str(text))
    except Exception:  # noqa: BLE001
        return " ".join(str(text).split())[:120]


@dataclass
class ApprovalCallback:
    """标准回调事件 · Standard callback event (platform-translated decision)."""
    approval_id: str
    action: str          # approve / reject
    decided_by: str      # 平台用户标识（如飞书 open_id）
    # 0.8.0 · #213 作用域选择（once / session / always）；旧卡 approve ⇒ once
    scope: str = "once"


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


# ══════════════════════════════════════════════════════════════════════
# 正文缓存 · Body cache（审批卡三段式：主体逐字留存）
# ══════════════════════════════════════════════════════════════════════
# 为什么 · Why：决策后重渲染卡片，正文字段必须与发送时**逐字相同**。卡片 JSON
# 属于平台侧，审批层只缓存「主体」（不含末段状态句），回调时按 ``approval_id``
# 取回；进程重启 / LRU 淘汰 ⇒ 未命中 ⇒ 用请求事实**重建并留日志**（不静默）。
BODY_MAIN_CACHE_MAX = 256
_body_main_cache: "OrderedDict[str, str]" = OrderedDict()
_body_main_lock = threading.Lock()


def cache_body_main(approval_id: str, body_main: str) -> None:
    """缓存审批主体正文（按 ``approval_id`` 的进程内 LRU）· Cache body_main.

    只在**发送成功之后**调用（发送失败 ⇒ 那张卡不存在，缓存无意义）。
    容量 ``BODY_MAIN_CACHE_MAX``（256），超限淘汰最久未用。
    """
    key = str(approval_id or "").strip()
    if not key:
        return
    with _body_main_lock:
        _body_main_cache[key] = body_main
        _body_main_cache.move_to_end(key)
        while len(_body_main_cache) > BODY_MAIN_CACHE_MAX:
            _body_main_cache.popitem(last=False)


def cached_body_main(approval_id: str) -> str:
    """取缓存的主体正文（未命中 ⇒ 空串）· Cached body_main, ``""`` on miss."""
    key = str(approval_id or "").strip()
    if not key:
        return ""
    with _body_main_lock:
        value = _body_main_cache.get(key)
        if value is None:
            return ""
        _body_main_cache.move_to_end(key)
        return value


def clear_body_main_cache() -> None:
    """清空主体缓存（测试用，生产无调用点）· Clear the cache (tests only)."""
    with _body_main_lock:
        _body_main_cache.clear()


# ══════════════════════════════════════════════════════════════════════
# 意图组装 · Intent building（文案 + 事实，**不含**卡片结构）
# ══════════════════════════════════════════════════════════════════════


def build_approval_body(req: ApprovalRequest, locale: str | None = None) -> tuple[str, str]:
    """把审批正文拆成 ``(body_main, status_sentence)`` · Split the approval body.

    三段式（审批卡）：**主体逐字留存**，末段的「状态句」决策后可替换 ——
    因此拆分在**意图层**完成（不靠字符串切分），平台怎么渲染仍是平台的事：

    - 待决策卡正文 = ``body_main`` + ``"\\n\\n"`` + ``status_sentence``
    - 已决策卡正文 = ``body_main``（逐字不变）+ 决策状态句

    Args:
        req: ApprovalRequest
        locale: 语言（默认 env → en）

    Returns:
        (主体正文, 状态句)。状态句为空 ⇒ 待决策卡正文里不加分隔。
    """
    lm = LocaleManager(locale)
    if req.action == "story.delete":
        return _story_delete_body(req, lm)
    if req.action == "story.complete":
        return _story_complete_body(req, lm)
    return _generic_body(req, lm)


def _join_body(body_main: str, status_sentence: str) -> str:
    """主体 + 状态句（状态句为空 ⇒ 只有主体）· Assemble the two parts."""
    return f"{body_main}\n\n{status_sentence}" if status_sentence else body_main


def build_approval_intent(req: ApprovalRequest, locale: str | None = None) -> RichForm:
    """构建审批**意图**（平台无关）· Build the approval rich-form intent.

    action='story.delete' → 复刻旧版 _build_approval_card 的**文案与按钮**
    （用户已习惯的标题/正文/value 事实）；
    action='story.complete' → 执行完成后的验收授权卡（不是删除/高危）；
    其他 action → 通用审批意图（P0 高危 / P1·P2 常规的风险分级语义走 ``status``）。

    Args:
        req: ApprovalRequest
        locale: 语言（默认 env → en）；实例调用方传 self.locales.lang

    Returns:
        :class:`RichForm`（``kind='approval'``）—— 渲染成什么由**平台**决定。
    """
    lm = LocaleManager(locale)
    if req.action == "story.delete":
        return _story_delete_intent(req, lm)
    if req.action == "story.complete":
        return _story_complete_intent(req, lm)
    return _generic_intent(req, lm)


#: 回调 ``shepherd_action`` ⇒ (决策, 作用域) · Action id → (decision, scope).
#: ``approve``（旧卡）等价 ``approve_once``（设计 §8.3 向后兼容）。
_CALLBACK_ACTIONS: dict[str, tuple[str, str]] = {
    "approve": ("approve", "once"),
    "approve_once": ("approve", "once"),
    "approve_session": ("approve", "session"),
    "approve_always": ("approve", "always"),
    "reject": ("reject", "once"),
}


def _scope_ctx(req: ApprovalRequest) -> dict:
    """取 ``context.scope``（缺失 / 非对象 ⇒ 空 dict）· Read the request scope hint.

    请求期由 ``security/self_guard.py::_scope_context`` 写入：可记忆 ⇒
    ``{"eligible": True, pattern_key, pattern_label, verb, form, target, evidence,
    session_id, profile}``；不可记忆 ⇒ ``{"eligible": False}``。卡片渲染是**只读**消费。
    """
    try:
        ctx = req.context_dict() or {}
    except Exception:  # noqa: BLE001 - 坏 context ⇒ 当不可记忆
        return {}
    if not isinstance(ctx, dict):
        return {}
    scope = ctx.get("scope")
    return scope if isinstance(scope, dict) else {}


def _buttons(
    req: ApprovalRequest,
    lm: LocaleManager,
    *,
    story_delete: bool,
    scope_eligible: bool = False,
    has_session: bool = False,
) -> tuple[Action, ...]:
    """审批动作（按钮文案 + 语义主次 + ``approval_id`` 事实）· Approval actions.

    ``approval_id`` 是**事实**（哪张审批单）；把它编进回调 payload 是**平台**的事
    （飞书 = 按钮 value JSON，见 ``gateway/feishu_card._button``）。

    0.8.0 · #213（设计 §8.1）：**可记忆**的请求（``scope_eligible``）给 4 枚按钮 ——
    ``approve_once``（主）/ ``approve_session`` / ``approve_always`` / ``reject``；
    session id 未知（``has_session=False``）⇒ 去掉 ``approve_session``。
    **不可记忆**的请求保持 2 枚按钮**一字不改**（``approve`` + ``reject``，文案沿用
    ``approval.approve_btn`` / ``approval.reject_btn``）。
    ``story_delete=True`` 的专用渲染永远 2 枚按钮（不进可记忆闭集）。
    """
    t = lm.t
    reject_default = t("approval.cancel_btn") if story_delete else t("approval.reject_btn")
    if story_delete or not scope_eligible:
        approve_label = (
            t("approval.confirm_delete_btn") if story_delete else t("approval.approve_btn")
        )
        return (
            Action("approve", approve_label, "primary", {"approval_id": req.id}),
            Action("reject", reject_default, "default", {"approval_id": req.id}),
        )
    actions: list[Action] = [
        Action("approve_once", t("approval.approve_once_btn"), "primary", {"approval_id": req.id}),
    ]
    if has_session:
        actions.append(
            Action(
                "approve_session",
                t("approval.approve_session_btn"),
                "default",
                {"approval_id": req.id},
            )
        )
    actions.append(
        Action("approve_always", t("approval.approve_always_btn"), "default", {"approval_id": req.id})
    )
    actions.append(Action("reject", t("approval.reject_btn"), "default", {"approval_id": req.id}))
    return tuple(actions)


def _story_delete_body(req: ApprovalRequest, lm: LocaleManager) -> tuple[str, str]:
    """Story 删除审批正文（主体, 状态句）· Story delete body parts.

    主体 = Story / ID / 理由；状态句 = 永久删除警告（决策后换成决策状态句）。
    """
    t = lm.t
    ctx = req.context_dict()
    story_title = ctx.get("story_title", "")
    story_id = ctx.get("story_id", "")
    reason = ctx.get("reason", "")
    reason_text = reason if reason else t("approval.no_reason")
    story_display = story_title if story_title else (req.target or story_id or "—")
    body_main = (
        f"{t('approval.field_story', story=story_display)}\n"
        f"{t('approval.field_id', id=story_id)}\n"
        f"{t('approval.field_reason', reason=reason_text)}"
    )
    return body_main, t("approval.permanent_delete")


def _story_delete_intent(req: ApprovalRequest, lm: LocaleManager) -> RichForm:
    """Story 删除审批**意图** · Story delete intent（对齐旧版文案/按钮）.

    样式与旧 `story_delete._build_approval_card` 一致（用户已习惯）：
    - 风险：P0 高危 ⇒ red
    - 文案: Story / ID / 理由 / 永久删除警告
    - 按钮: ✅ 确认删除 · Confirm（主） / ❌ 取消 · Cancel（次）
    """
    t = lm.t
    body_main, status_sentence = _story_delete_body(req, lm)
    return RichForm(
        kind=KIND_APPROVAL,
        title=t("approval.confirm_delete_title"),
        body=_join_body(body_main, status_sentence),
        # P0 = 高危（旧版硬编码 red）—— 语义交给平台配色
        status="P0",
        actions=_buttons(req, lm, story_delete=True),
    )


def _story_complete_body(req: ApprovalRequest, lm: LocaleManager) -> tuple[str, str]:
    """执行完成验收卡正文（主体, 状态句）· Acceptance body parts.

    主体 = ``key 名称`` 横向一行 + 执行流程 / 结果；状态句 = 请确认验收。
    """
    t = lm.t
    ctx = req.context_dict()
    story_title = str(ctx.get("story_title") or "").strip()
    story_id = str(ctx.get("story_id") or "").strip()
    flow = str(ctx.get("flow") or "").strip() or t("story.card.flow_custom")
    key = issue_key(story_id) if story_id else ""
    headline = f"{key} {story_title}".strip() or (story_title or story_id or "—")
    body_main = (
        f"{headline}\n\n"
        f"**{t('story.card.field_flow')}**\n{flow}\n"
        f"**{t('story.card.field_result')}**\n{t('approval.story_complete_result')}"
    )
    return body_main, t("approval.story_complete_sentence")


def _story_complete_intent(req: ApprovalRequest, lm: LocaleManager) -> RichForm:
    """执行完成后的**验收授权卡** · Acceptance approval intent.

    - 状态：info（蓝）—— 不是删除那种高危红
    - 按钮：✅ 确认验收（主） / ↩️ 打回整改（次）
    """
    t = lm.t
    body_main, status_sentence = _story_complete_body(req, lm)
    return RichForm(
        kind=KIND_APPROVAL,
        title=t("approval.story_complete_title"),
        body=_join_body(body_main, status_sentence),
        status="info",
        actions=(
            Action("approve", t("approval.accept_btn"), "primary", {"approval_id": req.id}),
            Action("reject", t("approval.rework_btn"), "default", {"approval_id": req.id}),
        ),
    )


# ══════════════════════════════════════════════════════════════════════
# 通用审批卡正文 · Generic approval body（四段式：标题 / 原因 / 目标+参数 / 脚注）
# ══════════════════════════════════════════════════════════════════════
# 审批人要回答的只有三件事：**做什么**（标题）· **为什么**（正文第一行）·
# **具体做什么**（目标 + 参数，落全长）。内部枚举（action / tool / category /
# mode / operator_role / target_class）是给排障看的 ⇒ 降为**灰色脚注**，不占正文。

#: 目标在卡片正文里的上限 —— 超出才截断，并**如实指向审批单**（不静默丢内容）
TARGET_BODY_MAX = 4000
#: 标题里「对象」的摘要长度（标题一行放得下）
TARGET_HEADLINE_MAX = 60

#: 动作 ⇒ 人话标签的 key · Action → human label key.
#: 未登记的 action 由标题回退到 ``approval.title_labels.needs_approval``
#: （真实动作名留在脚注 ``action: …``）。
_ACTION_LABEL_KEYS: dict[str, str] = {
    "code.modify": "approval.action_labels.code_modify",
    "project.create": "approval.action_labels.project_create",
    "project.delete": "approval.action_labels.project_delete",
    "story.delete": "approval.action_labels.story_delete",
    "story.complete": "approval.action_labels.story_complete",
    "story.archive": "approval.action_labels.story_archive",
    "cron.remove": "approval.action_labels.cron_remove",
    "cron.renew": "approval.action_labels.cron_renew",
    "cron.run_once": "approval.action_labels.cron_run_once",
    "cron.create.cross_owner": "approval.action_labels.cron_create_cross_owner",
    "self.process": "approval.action_labels.self_process",
}

#: 守卫目标分类 ⇒ 标题主语 / 原因模板的 key 后缀 · Guard target_class → verdict key.
#: 例：``remote``（git push）⇒ 标题「远程发布」+ 原因模板 ``remote_publish``。
_VERDICT_TARGET_CLASS_KEYS: dict[str, str] = {
    "remote": "remote_publish",
    "soul": "soul_edit",
    "framework": "framework_edit",
    "shared_skills": "shared_skills",
    "profile_config": "profile_config",
    "protected_file": "protected_file",
    "other": "protected_dir",
    "discard": "git_discard",
}

#: 只在灰色脚注里出现的内部枚举 · Internal enums shown in the grey footnote only.
_FOOTNOTE_ENUM_KEYS = ("tool", "category", "mode", "operator_role", "target_class")

#: guard 写在 reason 末尾的机器尾巴（``[operator=... role=... target=...]``）——
#: 展示层剥掉（正文/脚注已有同一批字段），库里原样保留（审计靠它）。
_MACHINE_SUFFIX_RE = re.compile(r"\s*\[operator=.*\]\s*$", re.S)
#: 远程发布命令形态兜底（``target_class`` 缺失时按 target 识别 git push）
_GIT_PUSH_RE = re.compile(r"\bgit\b[^\n;&|]*\bpush\b")


def _value_text(value: Any) -> str:
    """上下文取值 ⇒ 一行文本（容器用 JSON，不用 Python repr）· Context value → text."""
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _action_label(action: str, lm: LocaleManager) -> str:
    """动作 ⇒ 人话标签（未登记 ⇒ 空串）· Human label for an approval action."""
    key = _ACTION_LABEL_KEYS.get(action)
    if key:
        label = lm.t_or_none(key)
        if label and label.strip():
            return label.strip()
    return ""


def _guard_verdict(ctx: dict) -> str:
    """ctx ⇒ 守卫判据名（非守卫请求 ⇒ 空串）· Guard verdict key from context."""
    category = _value_text(ctx.get("category")).strip()
    if category == "self_process":
        return "self_process"
    if category != "self_modify":
        return ""
    tclass = _value_text(ctx.get("target_class")).strip()
    return _VERDICT_TARGET_CLASS_KEYS.get(tclass, "")


def _looks_like_git_push(target: str) -> bool:
    """命令形态是否是远程发布 · Whether the target looks like a git push."""
    return bool(_GIT_PUSH_RE.search(target or ""))


def _title_label(req: ApprovalRequest, lm: LocaleManager, ctx: dict) -> str:
    """标题主语：远程发布 / 动作人话标签 / 未知回退「需要授权」.

    不能所有审批都写「修改代码」——远程发布（``git push``）不是代码修改。
    判定顺序：guard 判据（``target_class=remote``）或命令形态（git push）⇒
    「远程发布」；已登记动作 ⇒ 人话标签；未知 ⇒ 「需要授权」（locale）。
    """
    verdict = _guard_verdict(ctx)
    if verdict == "remote_publish" or _looks_like_git_push(req.target):
        label = lm.t_or_none("approval.title_labels.remote_publish")
        if label and label.strip():
            return label.strip()
    known = _action_label(req.action, lm)
    if known:
        return known
    fallback = lm.t_or_none("approval.title_labels.needs_approval")
    return (fallback or "").strip() or lm.t("approval.title_labels.needs_approval")


def _plain_reason(req: ApprovalRequest, lm: LocaleManager, ctx: dict, raw: str) -> str:
    """卡片展示的原因短句 · One plain sentence for the approval card.

    guard 判据（``category`` / ``target_class``）走确定性模板
    ``approval.reason_templates.<verdict>``（不走 LLM）；机器串原样留在
    审批行的 ``context.reason``（审计/事件字段），**不丢审计信息**。
    非 guard 请求保留人给的理由，只剥掉末尾的机器括号尾巴（与脚注重复）。
    """
    verdict = _guard_verdict(ctx)
    if verdict:
        sentence = lm.t_or_none(f"approval.reason_templates.{verdict}")
        if sentence and sentence.strip():
            return sentence.strip()
    cleaned = _MACHINE_SUFFIX_RE.sub("", raw).strip() if raw else ""
    return cleaned or lm.t("approval.no_reason")


def _target_headline(target: str) -> str:
    """标题里的「对象」：``target`` 第一段 ``: `` 之后，截 ``TARGET_HEADLINE_MAX``。

    例：``terminal: python -m pytest tests/ -k approval`` ⇒ ``python -m pytest …``
    （``tool: `` 前缀是内部形状，人不必看）。取不到 ⇒ 用 target 前 60 字符。
    """
    text = (target or "").strip()
    if not text:
        return ""
    head = text.split("\n", 1)[0].strip()
    if ": " in head:
        tail = head.split(": ", 1)[1].strip()
        if tail:
            head = tail
    return head[:TARGET_HEADLINE_MAX]


def _body_target(req: ApprovalRequest, lm: LocaleManager) -> str:
    """正文里的目标 —— **落全长**；>``TARGET_BODY_MAX`` 才截，并指向审批单。

    截断只发生在**展示层**，且**明说**（「完整内容见审批单 apv-…」）——
    审批人不需要猜自己是不是只看到了一半。
    """
    text = (req.target or "").strip()
    if not text:
        return "—"
    if len(text) <= TARGET_BODY_MAX:
        return text
    kept = text[:TARGET_BODY_MAX]
    return f"{kept}\n{lm.t('approval.target_truncated', id=req.id)}"


def _scope_pattern_text(scope_ctx: dict, lm: LocaleManager) -> str:
    """「将记住」的 pattern 文本 · Pattern text shown on a memorizable card.

    按设计 §8.2 用闭集字段重组：``{verb} {form} · {target} · {evidence_label}``，
    证据标签走本地化（en/zh 各自的人话）；字段缺失时回退请求期写好的
    ``pattern_label``。两条路径都**绝不含命令正文**（I7），长度守 ≤120。
    """
    verb = str(scope_ctx.get("verb") or "").strip()
    form = str(scope_ctx.get("form") or "").strip()
    target = str(scope_ctx.get("target") or "").strip()
    evidence = str(scope_ctx.get("evidence") or "").strip()
    evidence_label = ""
    if evidence and evidence != "none":
        evidence_label = lm.t_or_none(f"approval.evidence_{evidence}") or ""
    head = f"{verb} {form}".strip()
    text = " · ".join(part for part in (head, target, evidence_label) if part)
    if not text:
        text = str(scope_ctx.get("pattern_label") or "").strip()
    if not text:
        return ""
    from .pattern import PATTERN_LABEL_MAX

    if len(text) > PATTERN_LABEL_MAX:
        text = text[: PATTERN_LABEL_MAX - 1] + "…"
    return text


def _scope_remember_block(scope_ctx: dict, lm: LocaleManager) -> str:
    """可记忆卡正文的「将记住」行（设计 §8.2）· The "Remembering" line.

    位置：正文第三段（命令/目标）之后、灰色脚注之前。不可记忆 / 取不到 pattern ⇒ 空串
    （调用方 ⇒ 不插这一行，卡与今天逐字相同）。
    """
    if not scope_ctx.get("eligible"):
        return ""
    pattern = _scope_pattern_text(scope_ctx, lm)
    if not pattern:
        return ""
    label = lm.t("approval.scope_remember_label", pattern=pattern)
    note = lm.t("approval.scope_remember_note")
    return f"{label} · {note}"


def _generic_footnote(
    req: ApprovalRequest, lm: LocaleManager, ctx: dict, *, prose: str = ""
) -> str:
    """灰色脚注：只保留正文里没有出现过的技术字段 · Grey footnote.

    枚举是**机器口径**（``tool`` / ``category`` / ``mode`` / ``operator_role`` /
    ``target_class``）—— 审批人不需要它们在正文里抢版面，但排障时要能查到。
    ``reason`` 已在正文第一段 ⇒ 脚注**不重复**；``tool`` 已在命令块前缀里出现
    ⇒ 也不再重复；其余字段若取值已在正文出现则跳过（避免同一信息渲染两遍）。

    0.8.0 · #213：``context.scope`` 是结构化对象（含 ``session_id``）⇒ **不整块 dump**；
    可记忆时只给一行 ``scope: eligible=true pattern: <pattern_key>``（排障用，§8.2），
    其余情况整块不出现（不可记忆卡与今天逐字相同）。
    """
    parts = [f"action: {req.action}"]
    for key in _FOOTNOTE_ENUM_KEYS:
        value = ctx.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        text = _value_text(value)
        if key == "tool" and prose and text and f"{text}:" in prose:
            continue
        parts.append(f"{key}: {text}")
    scope_raw = ctx.get("scope") if isinstance(ctx, dict) else None
    scope_ctx = scope_raw if isinstance(scope_raw, dict) else {}
    if scope_ctx.get("eligible"):
        pattern_key = str(scope_ctx.get("pattern_key") or "").strip()
        parts.append(
            f"scope: eligible=true pattern: {pattern_key}"
            if pattern_key
            else "scope: eligible=true"
        )
    parts.append(f"requester: {req.requester or lm.t('approval.unspecified')}")
    if req.created_at:
        parts.append(f"created: {req.created_at}")
    for key, value in ctx.items():
        if key == "reason" or key in _FOOTNOTE_ENUM_KEYS or key == "scope":
            continue
        text = _value_text(value)
        if not text:
            continue
        if prose and text in prose:
            continue
        parts.append(f"{key}: {text}")
    return f"<font color='grey'>{' · '.join(parts)}</font>"


def _generic_body(req: ApprovalRequest, lm: LocaleManager) -> tuple[str, str]:
    """通用审批正文（主体, 状态句）· Generic approval body parts.

    **四段式 · Four sections**（顺序固定 —— 审批人从上往下读就能做决定）::

        **原因**                     ← ① 原因（正文第一行，目标之前；guard 判据走模板）
        <reason>
        **目标**                     ← ② 非 code.* 目标：**落全长**（>4000 字符才截）
        <target>
        **参数预览**                 ← ③ ``code.*``：**唯一一个命令块**，命令落全长
        ```<full command>```
        P0 高危 · 强制审批           ← ④ 风险：只有 P0 再给一句（P1/P2 不重复）
        <font color='grey'>…</font>  ← ⑤ 脚注：只留正文未出现的技术字段

    ``code.*`` 不再同时渲染「目标」和「参数预览」两块（同一命令只渲染一次）。
    正文只回答「**做什么 / 为什么**」；枚举是排障用的，降到脚注，不占正文。
    状态句 = 「此操作需要您的授权。」（决策后换成决策状态句）。
    """
    t = lm.t
    ctx = req.context_dict() or {}

    # ① 原因 —— guard 判据走确定性模板；非 guard 保留人给的理由并剥机器尾巴
    raw_reason = ctx.get("reason")
    reason_text = _value_text(raw_reason).strip() if raw_reason is not None else ""
    why_text = _plain_reason(req, lm, ctx, reason_text)
    blocks = [f"{t('approval.why_label')}\n{why_text}"]

    # ② 目标 / ③ 命令块 —— code.* 只保留一个命令块（完整命令，不截 200 字符）
    target_text = _body_target(req, lm)
    if req.action.startswith("code."):
        blocks.append(f"{t('approval.params_label')}\n```\n{target_text}\n```")
    else:
        blocks.append(f"{t('approval.target_label')}\n{target_text}")

    # ④ 风险 —— 头部颜色/标签已有；正文只给 P0 一句短警示
    if req.risk_level == "P0":
        blocks.append(t("approval.risk_p0"))

    # ④′ 「将记住」—— 可记忆的请求多一行（设计 §8.2）：审批人在**点之前**就知道授权了什么
    scope_ctx = _scope_ctx(req)
    remember_line = _scope_remember_block(scope_ctx, lm)
    if remember_line:
        blocks.append(remember_line)

    # ⑤ 脚注 —— 只保留正文未出现的内部枚举/上下文（不重复同一信息）
    prose = "\n\n".join(blocks)
    blocks.append(_generic_footnote(req, lm, ctx, prose=prose))

    return "\n\n".join(blocks), t("approval.requires_approval")


def _generic_intent(req: ApprovalRequest, lm: LocaleManager) -> RichForm:
    """通用审批**意图**（非 story.delete / story.complete）· Generic approval intent.

    标题 = 「🔐 **主语 · 对象**」—— 主语按 action / ``target_class`` / ``target``
    区分（远程发布 ⇒ 「远程发布」；普通自改代码 ⇒ 「修改代码」；未知 ⇒
    「需要授权」），不再把 ``code.modify`` 这类枚举直接端给人看。
    对象取 ``target`` 的第一段（``: `` 之后）。
    """
    t = lm.t
    ctx = req.context_dict() or {}
    scope_ctx = _scope_ctx(req)
    body_main, status_sentence = _generic_body(req, lm)
    return RichForm(
        kind=KIND_APPROVAL,
        title=t(
            "approval.generic_title",
            action=_title_label(req, lm, ctx),
            target=_target_headline(req.target) or "—",
        ),
        body=_join_body(body_main, status_sentence),
        status=req.risk_level or "",
        actions=_buttons(
            req,
            lm,
            story_delete=False,
            scope_eligible=bool(scope_ctx.get("eligible")),
            has_session=bool(str(scope_ctx.get("session_id") or "").strip()),
        ),
    )


def intent_digest_text(form: RichForm) -> str:
    """意图的正文摘要（留痕 ``digest=`` 用：长度@指纹）· Text used for the trace digest.

    「是否重复内容」只需比较长度 + 指纹 —— 因此留痕里不落正文全文
    （见 :func:`shepherd.gateway.card_trace.body_digest`）。
    """
    return f"{form.title}\n{form.body}"


class FeishuApprovalAdapter(ApprovalAdapter):
    """飞书审批适配器 · Feishu approval adapter (first implementation).

    Args:
        send_rich_fn: **富形态出口** —— ``(chat_id, form: RichForm) -> Any``。
            生产接线 = 飞书适配器的 ``send_rich``（渲染成交互卡片）；测试注入假出口。
        locale: 语言（默认 SHEPHERD_LANGUAGE env → en），卡片/回执走 locales.t()
        home_channel_fn: **无会话上下文时的回落目标** —— ``() -> chat_id``。
            默认 = :func:`default_home_channel`（本 profile 的 home channel，
            单一真源）；测试可注入固定值 / ``lambda: ""`` 表示「没配」。
        reply_to_fn: **话题锚点提供者** —— ``() -> message_id``。有值 ⇒ 审批卡
            以话题回复发出（跟随本轮群话题）；空 / 异常 ⇒ 普通发送（fail-soft，
            审批卡绝不因话题失败丢掉）。
    """

    # 按钮 value 的 key · Button value keys (aligned with run_feishu dispatch)
    VALUE_ACTION_KEY = "shepherd_action"
    VALUE_ID_KEY = "approval_id"

    def __init__(
        self,
        send_rich_fn: SendRichFn | None = None,
        locale: str | None = None,
        home_channel_fn: HomeChannelFn | None = None,
        reply_to_fn: ReplyToFn | None = None,
    ):
        self._send_rich_fn = send_rich_fn
        self.locales = LocaleManager(locale)
        #: 无会话上下文 ⇒ 回落这里（默认读本 profile 的 home channel）
        self._home_channel_fn: HomeChannelFn = home_channel_fn or default_home_channel
        #: 本轮话题锚点（群聊）；默认空 ⇒ 普通发送（DM / 无话题行为不变）
        self._reply_to_fn: ReplyToFn = reply_to_fn or (lambda: "")

    # ── 发送 · Send ──

    def _resolve_reply_to(self) -> str:
        """读本轮话题锚点；任何异常都当「没有话题」（fail-soft）."""
        try:
            value = self._reply_to_fn()
        except Exception:
            return ""
        return str(value or "").strip()

    async def _invoke_send_rich(self, target: str, form: Any, reply_to: str) -> Any:
        """调用富形态出口；出口支持 ``reply_to`` 时才传，兼容旧的两参出口."""
        if reply_to:
            try:
                params = inspect.signature(self._send_rich_fn).parameters
                supports = "reply_to" in params or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
            except (TypeError, ValueError):
                supports = False
            if supports:
                return await self._send_rich_fn(target, form, reply_to=reply_to)
        return await self._send_rich_fn(target, form)

    async def send_approval_request(self, chat_id: str, req: ApprovalRequest) -> bool:
        """发送审批（**意图 ⇒ 富形态出口**）· Send the approval rich form.

        本层只表达**意图**：要给谁看什么（标题/正文/风险语义/按钮）——
        「是不是卡片」「按钮怎么编码」「头部什么颜色」由**平台适配器**决定
        （用户原则 2026-09-25；飞书 = ``gateway/feishu_card.py`` 渲染的交互卡片）。

        🔴 **没有会话也要送达人类**（本卡）：

        发起审批的上下文可能**没有会话**（工具调用 / 分身 / 非会话回合 ⇒
        ``chat_id`` 为空）。审批本质是给人类的 ⇒ 不得就地放弃：

        - 回落到本 profile 的 home channel（:func:`default_home_channel`，
          既有回落机制；注入 ``home_channel_fn`` 可覆盖，测试用）；
        - 回落成功 ⇒ 照常发送，留痕带**回落原因与目标**（``reason=`` / ``chat=``），
          并打一行**告警**（进服务日志，可 ``grep '[approval]'``）；
        - 回落不可用（未配 home channel）或**没有出口**（未注入富形态出口）
          ⇒ **告警 + 留痕**，返回 ``False`` —— **绝不静默**。

        返回 ``False`` 的语义**逐字不变**：调用方（引擎）照旧立即 fail-closed。

        「但凡卡片发送也留痕」：富形态出口是**平台侧**，投递层看不到它
        ⇒ 在这里补一行 ``[card] approval …`` 留痕（目标 / 正文指纹 / 结果；
        **失败也留**，绝不静默）。

        留痕只做**加法**：发送语义、异常传播、返回值逐字不变。
        """
        if self._send_rich_fn is None:
            # 无富形态出口 ⇒ 无路可发：告警 + 留痕（不得静默 return False）
            self._note_unsent(req, reason=REASON_NO_EGRESS)
            return False

        target = (chat_id or "").strip()
        fallback_reason = ""
        if not target:
            target = self._resolve_home_channel()
            if not target:
                # 无会话上下文**且**无处回落 ⇒ 无路可发
                self._note_unsent(req, reason=REASON_NO_TARGET)
                return False
            fallback_reason = REASON_NO_SESSION_FALLBACK
            print(
                f"[approval] ⚠️ no session chat_id — approval card falls back to "
                f"home channel {_masked(target)}: {req.id}",
                flush=True,
            )

        form = build_approval_intent(req, locale=self.locales.lang)
        # 三段式的「主体」（不含末段状态句）：决策后重渲染要**逐字不变**
        body_main, _status_sentence = build_approval_body(req, locale=self.locales.lang)
        digest_src = intent_digest_text(form)
        reply_to = self._resolve_reply_to()
        try:
            returned = await self._invoke_send_rich(target, form, reply_to)
        except Exception as exc:
            reason = _scrub(exc)
            if fallback_reason:
                reason = f"{fallback_reason}; {reason}"
            self._note_card(target, digest_src, returned=None, reason=reason, sent=False)
            raise
        self._note_card(target, digest_src, returned=returned, reason=fallback_reason)
        # 发送成功 ⇒ 按 approval_id 缓存主体（卡片回调那一刻从这里取回）
        cache_body_main(req.id, body_main)
        return True

    def _resolve_home_channel(self) -> str:
        """无会话上下文时的回落目标 · Fallback target for a session-less request.

        兜底路径**绝不抛**：解析失败的后果只是「回落为空 ⇒ 走告警」，
        不允许把主链路炸成异常 —— 异常与「返回 False」在调用方那里的语义
        并不相同（引擎虽都 fail-closed，但异常路径不留这一行痕）。
        """
        try:
            return (self._home_channel_fn() or "").strip()
        except Exception as exc:  # noqa: BLE001 - 兜底解析失败 ⇒ 视作未配
            print(f"[approval] ⚠️ home channel probe failed: {_scrub(exc)}", flush=True)
            return ""

    def _note_unsent(self, req: ApprovalRequest, *, reason: str) -> None:
        """无路可发 ⇒ **告警 + 留痕**（不得静默）· Warn + trace when nothing is sent.

        本卡的核心症状就是「审批**无声消失** ⇒ 人不知道要批 ⇒ 流程卡死」，
        所以这条路径必须留下「**哪张**审批单没能送到人眼前」的直接证据。
        """
        print(
            f"[approval] ⚠️ approval card NOT sent ({reason}): {req.id} — "
            f"nobody will see this request",
            flush=True,
        )
        self._note_card("", "", returned=None, reason=reason, sent=False)

    @staticmethod
    def _note_card(
        target: str,
        body: str,
        *,
        returned: Any = None,
        reason: str = "",
        sent: bool = True,
    ) -> None:
        """审批卡留痕（**失败也留痕**）· Trace one approval card send.

        Args:
            target: 实际投递目标（回落时 = home channel；日志里遮蔽）
            sent: 是否**真的发出去了** —— ``False`` ⇒ ``result=fail``。
                发出去了但**目标是回落的** ⇒ ``sent=True`` + ``reason=`` 回落原因
                （``result=ok``：卡片确实以卡片形态发出，只是目标不同 ——
                结果语义不因回落而变，回落只在 ``reason=`` 里说明）。
            reason: 失败 / 回落原因（自由文本，留痕侧会清洗遮蔽）

        旁路：留痕自身任何失败都不得影响审批（发送失败仍照旧抛出）。
        导入是**懒加载** —— 审批层不因留痕而依赖网关包（层间仍只靠注入耦合）。
        """
        try:
            from ..gateway import card_trace

            card_trace.note(
                kind=card_trace.KIND_APPROVAL,
                target=target,
                card_id=card_trace.message_id_of(returned),
                source="system",
                body=body,
                result=card_trace.RESULT_OK if sent else card_trace.RESULT_FAIL,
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
        if not chat_id or self._send_rich_fn is None:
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
        mapped = _CALLBACK_ACTIONS.get(str(shepherd_action))
        if mapped is None or not approval_id:
            return None
        decision, scope = mapped

        operator = event.get("operator", {}) or {}
        decided_by = (
            operator.get("open_id", "")
            or operator.get("user_id", "")
            or ""
        )
        return ApprovalCallback(
            approval_id=str(approval_id),
            action=decision,
            decided_by=decided_by,
            scope=scope,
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

    # ── 卡片渲染（**兼容转发**：结构在飞书侧）· Delegating renderers ──

    @classmethod
    def build_card(cls, req: ApprovalRequest, locale: str | None = None) -> dict:
        """构建飞书审批卡 · Build the Feishu approval card.

        **渲染转给飞书侧**（:func:`shepherd.gateway.feishu_card.render_rich`）——
        本方法只把「意图」递过去；审批层不持有卡片 JSON（用户原则 2026-09-25）。

        Args:
            req: ApprovalRequest
            locale: 语言（默认 env → en）；实例调用方传 self.locales.lang
        """
        from ..gateway.feishu_card import render_rich

        return render_rich(build_approval_intent(req, locale))

    @classmethod
    def build_resolved_card(
        cls,
        *,
        decision: str,
        decided_by: str = "",
        locale: str | None = None,
        req: ApprovalRequest | None = None,
        body_main: str = "",
        title: str = "",
        decided_at: Any = "",
        action: str = "",
        scope: str = "once",
    ) -> dict:
        """构建已决策审批卡 · Build the resolved card（按钮移除 + 决策结果）.

        **渲染转给飞书侧**（:func:`shepherd.gateway.feishu_card.build_approval_resolved_card`）：
        卡片回调响应里返回更新后的卡片，客户端立即同步显示决策结果
        （按钮消失即置灰，所有客户端看到同一状态）。不包含按钮 — 决策后不可再操作。

        三段式 · Three sections: 头部（绿/红 + 已批准/已拒绝）、主体（**逐字留存**）、
        底部（审批人 + 回调时刻）。

        主体来源优先级 · Body sources:
        1. ``body_main`` 显式传入（调用方已持有）；
        2. 发送时缓存（``cache_body_main``，按 ``approval_id``）；
        3. ``req`` 重建（``build_approval_body``）—— **并留日志**（重启 / LRU 淘汰，
           不静默：用户至少要能从日志看出「正文是重建的」）。

        Args:
            decision: 'approve' | 'reject'
            decided_by: 决策人标识（飞书 open_id 或用户名）
            locale: 语言（默认 env → en）；实例调用方传 self.locales.lang
            req: 审批请求（缓存未命中时用于重建主体与标题）
            body_main: 已持有的主体正文（优先于缓存）
            title: 原标题（渲染在决策标签之后，便于同一会话里辨识是哪张卡）
            decided_at: 审批时间（**卡片回调到达时刻**，不是 DB 的 resolved_at）
            scope: 生效作用域（once / session / always）—— 决定决策状态句（设计 §8.4）
        """
        from ..gateway.feishu_card import build_approval_resolved_card

        effective_scope = scope if scope in ("session", "always") else "once"
        main = body_main if body_main.strip() else ""
        card_title = title.strip()
        if not main and req is not None:
            main = cached_body_main(req.id)
            if not main:
                try:
                    main, _status_sentence = build_approval_body(req, locale=locale)
                except Exception as exc:  # noqa: BLE001 - 重建失败不得影响回调返回
                    print(
                        f"[approval] resolved card body rebuild failed: {req.id}: {_scrub(exc)}",
                        flush=True,
                    )
                    main = ""
                else:
                    print(
                        f"[approval] body_main cache miss — rebuilt from request: {req.id}",
                        flush=True,
                    )
        if not card_title and req is not None:
            try:
                card_title = build_approval_intent(req, locale=locale).title
            except Exception as exc:  # noqa: BLE001 - 标题重建失败 ⇒ 只显示决策标签
                print(
                    f"[approval] resolved card title rebuild failed: {req.id}: {_scrub(exc)}",
                    flush=True,
                )
                card_title = ""
        if action == "story.complete" and main:
            # 决策后主体里的「结果」字段必须同步为结论，避免同时出现
            # 「执行完成（等待验收）」和「验收通过」两种说法。
            lm = LocaleManager(locale)
            target = (
                lm.t("approval.story_complete_result_accepted")
                if decision == "approve"
                else lm.t("approval.story_complete_result_reworked")
            )
            main = main.replace(lm.t("approval.story_complete_result"), target)
        return build_approval_resolved_card(
            decision=decision,
            body_main=main,
            title=card_title,
            decided_by=decided_by,
            decided_at=decided_at,
            locale=locale,
            action=action,
            scope=effective_scope,
        )


__all__ = [
    "ApprovalAdapter",
    "ApprovalCallback",
    "BODY_MAIN_CACHE_MAX",
    "FeishuApprovalAdapter",
    "SendRichFn",
    "build_approval_body",
    "build_approval_intent",
    "cache_body_main",
    "cached_body_main",
    "clear_body_main_cache",
    "intent_digest_text",
]
