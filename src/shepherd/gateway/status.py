"""StatusReporter — multi-platform status output layer with i18n.

Provides an abstract base for emitting gateway status events with
pluggable platform adapters (CLI, Feishu, Journald, Null) and
locale-aware translations.

LocaleManager 已抽到 `shepherd.locales`（含 en 回退 + `locales check` 同步校验）。
本模块 re-export 保持向后兼容。

Design: docs/design/ack-and-status.md
Design: docs/design/ack-and-status.md
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from abc import ABC, abstractmethod
from typing import Any, Callable, Optional

from ..locales import LocaleManager
from ..message_form import CONTENT_MARKDOWN

# 审批类工具列表：状态必须提前可见（绕过节流窗口）· Approval-gated tools whose
# status must be visible BEFORE the approval card (bypass the throttle window).
# 扩展新审批工具（code.modify / plugin.install 等）时在此追加。
# 粒度为「工具名」：cron 是单工具多 action，只有 remove 需审批，但加入本集合会让
# 只读的 list / show 状态也不再节流 —— 仅影响可见性，无行为变更，故接受。
# Granularity is per tool name: `cron` is multi-action and only `remove` is
# approval-gated; including it also un-throttles read-only list/show status lines.
# Visibility-only, no behaviour change — accepted.
# story_archive 同为工具名粒度：归档**闸门命中时**才发授权卡（未完成 / 本会话新建
# ⇒ 见 tools/story_archive.py），但闸门判据在 called 阶段拿不到 ⇒ 一律提前可见
# （与 cron 同款取舍：多一条可忽略的 ⏳ 行，换来「状态先于授权卡」必达）。
# story_archive is also per-tool granularity: only gated archives send a card, but
# the gate cannot be evaluated at `called` time — same trade-off as `cron`.
APPROVAL_TOOLS: frozenset[str] = frozenset(
    {"story_delete", "cron", "project_create", "story_archive"}
)

# 查询类工具（db_query 形态）arg 预览正则 · Query-class arg preview regexes.
# 目标表名提取优先级 · Target-table extraction priority:
#   a. sqlite_master 结构查询 → name='xxx' 的目标表名（schema 查询意图）
#   b. 普通查询 → FROM/JOIN 后第一个主表名（多表取第一个）
#   c. 提取失败 → SQL 折叠空白后前 40 字符（预览总长仍受 60 截断约束）
_SQL_SQLITE_MASTER_RE = re.compile(r"\bsqlite_master\b", re.IGNORECASE)
_SQL_TARGET_NAME_RE = re.compile(
    r"""\bname\s*=\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]""", re.IGNORECASE
)
_SQL_FROM_RE = re.compile(r"\b(?:FROM|JOIN)\s+([a-z_][a-z0-9_]*)", re.IGNORECASE)

# Tool icons are language-independent: keep them in code, not in locale files.
# Locale tool.label.* carries only the pure word; _tool_label assembles
# the display label as "{icon} {word}".
TOOL_ICONS: dict[str, str] = {
    "read_file": "📖",
    "write_file": "🖋️",
    "search_files": "🔍",
    "patch": "🩹",
    "terminal": "💻",
    "process": "⚙️",
    "web_search": "🌐",
    "web_extract": "📄",
    "send_message": "💬",
    "clarify": "❓",
    "text_to_speech": "🔊",
    "skill_view": "👀",
    "skills_list": "📚",
    "skill_publish": "📤",
    "fact_store": "🧠",
    "fact_feedback": "👍",
    "execute_code": "🐍",
    "db_query": "🗄️",
    "delegate_task": "🤝",
    "kanban_show": "📌",
    "kanban_list": "📋",
    "kanban_create": "➕",
    "kanban_complete": "✅",
    "kanban_block": "🚫",
    "kanban_comment": "💬",
    "kanban_heartbeat": "💓",
    "kanban_unblock": "🔓",
    "kanban_link": "🔗",
    "story_create": "📋",
    "story_delete": "🗑️",
    "project_create": "🏗️",
    "project_list": "📁",
    "story_list": "📋",
    "story_view": "👀",
    "story_bind": "🔗",
    "story_flow_bind": "🔗",
    "story_phase": "📋",
    "story_progress": "📋",
    "story_advance": "📋",
    "story_complete": "✅",
    "story_archive": "🗂️",
    "story_approval": "🔐",
    "todo": "📋",
    # 后加工具的图标（工具注册表 ↔ 图标表必须同增同减；覆盖由单测守护）
    "cron": "⏰",
    "list_flute_agents": "🎵",
    "story_owner": "👑",
    "write_signal": "📡",
}

# Action-level icons override the tool icon for multi-action tools whose
# rendered meaning differs per action (e.g. skill_publish create/patch/archive).
# The action-icon choice is language-independent (shared by zh and en).
TOOL_ACTION_ICONS: dict[str, dict[str, str]] = {
    "skill_publish": {
        "create": "✨",
        "patch": "⬆️",
        "archive": "💾",
    },
    "story_approval": {
        "request": "⏳",
        "decide": "✅",
        "resume": "▶️",
        "list": "📋",
    },
}


# ═══════════════════════════════════════════════════════
# 模型主动调用的持久化工具 ⇒ 框架事件 · Persistent tools ⇒ framework events
# ═══════════════════════════════════════════════════════
# 设计 design-message-visual-tiers-v1.0 §二：框架事件有**两个来源** ——
#   ① 机制层：框架自动动作（run_feishu 的 ``_notify_*`` 系列）
#   ② 模型层：**智能体主动调用的持久化工具**（本集合）
# 两类都必须走框架事件形态（``post`` + ``md`` 高辨识），否则用户会把「系统的
# 持久变更」读成「助手处理中的回执」。
# 🔴 事故（本集合的由来）：``🗂️ 需求: 归档 story-b483744f`` 以工具进度灰字呈现
#    ⇒ 用户认不出这是系统事件（v1.0 只覆盖了来源 ①，漏了来源 ②）。
#
# 判据（一句话）：「这次调用**改变了系统的持久状态**吗？」
#   是 ⇒ 框架事件（:func:`is_persistent_change` 为真）
#   否（失败 / 拒绝 / 未落持久对象）⇒ 工具进度灰字（保持轻量，不升级）
FRAMEWORK_EVENT_TOOLS: tuple[str, ...] = (
    "story_create",
    "story_archive",
    "story_complete",
    "story_advance",
    "story_delete",
)

# 这批工具的框架事件**已由工具自身回调发出**（``tools/story_phase._notify`` →
# 网关 ``_deliver_out(kind=framework_event)``）⇒ 状态层只做静默（不补发第二条）：
#   · story_advance   成 / 败两分支都发（advanced / advance_rejected）
#   · story_complete  仅成功分支发（completed）；拒绝分支无事件 ⇒ 不成事件
#     （回落路径由适配器定：逐行输出型 CLI／journald 仍打印完成行；
#      飞书按方案 B 不发非 force 完成行 —— 拒绝理由由 Agent 回复正文承载）
FRAMEWORK_EVENT_CALLBACK_TOOLS: frozenset[str] = frozenset(
    {"story_advance", "story_complete"}
)

#: 各工具的「持久变更」信号 · Persistent-change signals per tool.
#: 命中 ⇒ **系统持久对象已变更** ⇒ 框架事件；未命中 ⇒ 不成事件
#: （回落路径由适配器定：逐行输出型照打印完成行；飞书不发非 force 完成行）。
#: 值里的候选用 ``==`` 比较（``True`` 不算命中字符串，反之亦然）。
_PERSISTENT_CHANGE_SIGNALS: dict[str, tuple[tuple[str, tuple[Any, ...]], ...]] = {
    # story_create 只认**建 Story**：建 phase / task 属结构细化（过程性、高频），
    # 把过程信息也做醒目 = 噪音²，反而淹没真事件 ⇒ 不成事件（故不成醒目事件）。
    # 回落路径由适配器定：逐行输出型 CLI／journald 仍打印该调用；
    # 飞书按方案 B 不发非 force 完成行 ⇒ 结构细化在飞书侧静默（有意接受）。
    "story_create": (("created", ("story",)),),
    "story_archive": (("status", ("archived", "reopened")),),
    "story_delete": (("status", ("deleted",)),),
    "story_advance": (("advanced", (True,)),),
    "story_complete": (("completed", (True,)),),
}


def is_persistent_change(tool_name: str, data: dict | None) -> bool:
    """这次工具调用**改变了系统的持久状态**吗 · Did the call change persistent state?

    Args:
        tool_name: 工具名（未登记的持久化工具 ⇒ ``False``）。
        data: 工具返回 JSON（解析后）；``None`` / 非 dict / 带 ``error`` ⇒ ``False``。

    Returns:
        命中该工具的持久变更信号 ⇒ ``True``（⇒ 框架事件）；否则 ``False``。
    """
    if not isinstance(data, dict) or data.get("error"):
        return False
    for field, expected in _PERSISTENT_CHANGE_SIGNALS.get(tool_name, ()):
        value = data.get(field)
        for candidate in expected:
            if type(value) is type(candidate) and value == candidate:
                return True
    return False


def parse_tool_json(result: str) -> dict | None:
    """解析工具返回的 JSON 对象（非 JSON / 非对象 ⇒ ``None``）· Parse tool JSON."""
    if not result or not isinstance(result, str):
        return None
    text = result.strip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def callback_notified(tool_name: str, data: dict | None) -> bool:
    """工具回调是否**已**为该调用发出框架事件 · Did the tool callback already notify?

    配套 :data:`FRAMEWORK_EVENT_CALLBACK_TOOLS`：``True`` ⇒ 状态层静默（不补发）。
    """
    if not isinstance(data, dict):
        return False
    if tool_name == "story_advance":
        # ``story_phase._notify``：advanced（含 all_done）/ advance_rejected 两分支都发
        return data.get("advanced") is not None or data.get("rejected") is True
    if tool_name == "story_complete":
        # 仅成功分支发（completed）；rejected 无事件 ⇒ 回落进度行（拒绝要看得见）
        return data.get("completed") is True
    return False


#: 框架事件投递点（网关注入）· Framework-event sink, injected by the gateway.
#: 形如 ``fn(chat_id, text) -> None``；网关用 ``_deliver_out(..., kind=framework_event)``
#: 注入 —— **与 Agent 回复同一投递层**（形态判定 / 降级 / 审计 / Outbound Guard
#: 都不被绕过 · 设计 §四）。未注入 ⇒ 回落适配器直发（形态不降级，见
#: :meth:`FeishuStatusReporter._emit_framework_event`）。
_framework_event_sink: Optional[Callable[[str, str], None]] = None


def set_framework_event_sink(fn: Optional[Callable[[str, str], None]]) -> None:
    """注入框架事件投递点 · Inject the framework-event sink (gateway init).

    Args:
        fn: ``fn(chat_id, text) -> None``；传 ``None`` 注销（测试 / 单实例网关）。

    ⚠️ 与 ``_notify_*`` 系列同一条路径：网关侧 = ``_deliver_out(kind=KIND_FRAMEWORK_EVENT)``
    ⇒ 框架事件必然 ``post`` + ``md``（高辨识）。
    """
    global _framework_event_sink
    _framework_event_sink = fn


def get_framework_event_sink() -> Optional[Callable[[str, str], None]]:
    """当前框架事件投递点（未注入 ⇒ ``None``）· Current sink."""
    return _framework_event_sink


# ═══════════════════════════════════════════════════════
# StatusReporter — abstract base
# ═══════════════════════════════════════════════════════

class StatusReporter(ABC):
    """Platform-agnostic status output abstraction.

    Subclasses implement ``emit()`` for platform-specific delivery.
    Convenience methods use ``self.locales.t(...)`` for translations.

    Factory: ``StatusReporter.create(platform="cli", locale="zh")``
    """

    def __init__(self, locale: str = "en"):
        self.locales = LocaleManager(locale)

    # ── Abstract ──────────────────────────────────

    @abstractmethod
    def emit(self, level: str, message: str, **kwargs: Any) -> None:
        """Emit a status message at the given level.

        Args:
            level: ``'info'``, ``'warn'``, ``'error'``, ``'gateway'``,
                ``'memory'``, ``'tool'``, ``'response'``, ``'gate'``.
            message: Human-readable status text.
        """

    # ── Convenience methods ───────────────────────

    def gateway_start(self, profile: str) -> None:
        """Emitted when the gateway boots for a profile."""
        self.emit("gateway", self.locales.t("gateway.start", profile=profile))

    def message_received(self, preview: str) -> None:
        self.emit("info", self.locales.t("gateway.message_received", preview=preview[:120]))

    def routing_to(self, profile: str) -> None:
        self.emit("gateway", self.locales.t("gateway.routing_to", profile=profile))

    def context_ready(self, tokens: int, budget: int) -> None:
        pct = (tokens / budget * 100) if budget > 0 else 0
        self.emit("info", self.locales.t("gateway.context_ready", tokens=tokens, pct=pct))

    def memory_injected(self, user_count: int, agent_count: int) -> None:
        self.emit("memory", self.locales.t("memory.injected", user_count=user_count, agent_count=agent_count))

    def memory_extract(self, *, candidates: int = 0, stored: int = 0, duplicates: int = 0, filtered: int = 0) -> None:
        self.emit("memory", self.locales.t("memory.extracted",
            candidates=candidates, stored=stored, duplicates=duplicates, filtered=filtered))

    def memory_retrieval(self, count: int) -> None:
        self.emit("memory", self.locales.t("memory.retrieval", count=count))

    def _tool_label(self, tool_name: str, args: dict | None = None, *, plain: bool = False) -> str:
        """Return the display label for a tool name, falling back to the raw name.

        Icons live in code (language-independent) and locale files carry only
        the pure word; the label is assembled as ``f"{icon} {word}"``.

        Args:
            tool_name: Tool name for the locale word lookup and icon mapping.
            args: Tool arguments. When ``args["action"]`` matches a key in
                ``TOOL_ACTION_ICONS[tool_name]``, the action-specific icon
                overrides the tool icon (multi-action tools like skill_publish).
            plain: When True, return the icon-free label used by approval
                tools (``tool.label_plain.{tool_name}`` first, then the plain
                word) - the approval template's hourglass/checkmark replaces
                the tool icon.

        Returns:
            ``"{icon} {word}"`` when an icon is registered; otherwise the bare
            word (raw tool name when the locale has no entry).
        """
        if plain:
            plain_key = f"tool.label_plain.{tool_name}"
            plain_label = self.locales.t(plain_key)
            if plain_label != plain_key:
                return plain_label
        word = self._tool_word(tool_name)
        if plain:
            return word
        icon = self._tool_icon(tool_name, args)
        return f"{icon} {word}" if icon else word

    def _tool_word(self, tool_name: str) -> str:
        """Pure-text word from ``tool.label.{tool}``, or the raw tool name.

        Locale files carry no icons: icons are language-independent and live
        in code (``TOOL_ICONS`` / ``TOOL_ACTION_ICONS``).
        """
        label_key = f"tool.label.{tool_name}"
        label = self.locales.t(label_key)
        return label if label != label_key else tool_name

    def _tool_icon(self, tool_name: str, args: dict | None = None) -> str | None:
        """Code-owned icon: action-level override, then the tool icon.

        Returns ``None`` for unregistered tools - the caller renders no icon.
        """
        if isinstance(args, dict):
            action = args.get("action")
            if isinstance(action, str) and action:
                action_icons = TOOL_ACTION_ICONS.get(tool_name)
                if action_icons and action in action_icons:
                    return action_icons[action]
        return TOOL_ICONS.get(tool_name)

    def _arg_preview(self, tool_name: str, args: dict | None) -> str:
        """Format tool arguments as a short preview string.

        优先查 ``tool.action.{tool_name}`` 模板（用 args 格式化），未命中
        再走通用字段扫描（command/path/query 等）。

        Args:
            tool_name: Tool name, used to look up an action template.
            args: Tool arguments dict.

        Returns:
            A short preview string (may be empty).
        """
        # 无参调用同样走模板：静态模板（「查看列表」一族）不含占位符，必须能渲染
        # —— 早退回空串会让这类工具留悬空冒号（「技能: 」），模板形同虚设。
        args = args or {}
        # 1q. Query-class tools (db_query shape): args carry both db + sql →
        #     code branch supersedes any locale action template (db/sql are
        #     both required for db_query, so this always wins for it).
        #     查询类工具（db_query 形态）：db + sql 同时存在时 arg 预览由代码
        #     分支生成（{db}.db · {查询对象}），不再走 tool.action 模板；
        #     其余工具行为完全不变。
        db_val = args.get("db")
        sql_val = args.get("sql")
        if isinstance(db_val, str) and isinstance(sql_val, str) and sql_val.strip():
            return self._query_arg_preview(db_val, sql_val)
        # 1. Action template from locale (e.g. story_delete → "删除 {story_id}")
        action_key = f"tool.action.{tool_name}"
        action_tpl = self.locales.t(action_key)
        if action_tpl != action_key:
            try:
                rendered = action_tpl.format(**args)
                if len(rendered) > 60:
                    rendered = rendered[:57] + "..."
                return rendered
            except (KeyError, IndexError, ValueError):
                pass  # template needs a missing key → fall through to generic scan
        # 1b. Action sub-branch template for multi-action tools (single tool,
        #     many actions — e.g. skill_publish → tool.action.skill_publish.create
        #     = "✨ 创建 {name}"). Top-level template is a dict (LocaleManager returns
        #     the key for non-string values) or missing → branch by args["action"].
        #     单工具多动作：一级模板是 dict 或缺失时按 args[action] 分支二级模板
        action_val = args.get("action")
        if isinstance(action_val, str) and action_val:
            sub_key = f"{action_key}.{action_val}"
            sub_tpl = self.locales.t(sub_key)
            if sub_tpl != sub_key:
                try:
                    rendered = sub_tpl.format(**args)
                    if len(rendered) > 60:
                        rendered = rendered[:57] + "..."
                    return rendered
                except (KeyError, IndexError, ValueError):
                    pass  # missing name etc → fall through to generic scan
        # 2. Generic field scan (original logic) — friendly preview for list/dict
        for key in ("command", "path", "query", "content", "message", "title", "url", "pattern"):
            if key in args:
                return self._preview_value(args[key])
        # Fallback: first key-value pair
        first_key = next(iter(args), None)
        if first_key:
            return self._preview_value(args[first_key])
        return ""

    def _query_arg_preview(self, db: str, sql: str) -> str:
        """Query-class arg preview — ``{db}.db · {query target}`` (db_query).

        目标按优先级提取 · Target extracted by priority:
          a. sqlite_master 结构查询 → name='xxx' 的目标表名（schema 查询意图）
          b. 普通查询 → FROM/JOIN 后第一个主表名（多表取第一个）
          c. 提取失败 → SQL 折叠空白后前 40 字符（仍受 60 字符总截断约束）
        """
        table = ""
        if _SQL_SQLITE_MASTER_RE.search(sql):
            m = _SQL_TARGET_NAME_RE.search(sql)
            if m:
                table = m.group(1)
        if not table:
            m = _SQL_FROM_RE.search(sql)
            if m:
                table = m.group(1)
        if not table:
            folded = re.sub(r"\s+", " ", sql).strip()
            table = folded[:40]
        db_name = db[:-3] if db.endswith(".db") else db
        return self._clip(f"{db_name}.db · {table}", 60)

    def _preview_value(self, val: Any) -> str:
        """Format a single arg value for a short preview.

        list → 数量摘要（N 项，不贴 Python repr）；
        dict → 前 2 个 key=value（嵌套 list/dict 缩写为 k=...）；
        标量 → 字符串截断 60 字符。Friendly preview for tool arg values —
        lists show item count instead of raw Python repr.
        """
        if isinstance(val, list):
            return self.locales.t("tool.arg_list_count", n=len(val))
        if isinstance(val, dict):
            if not val:
                return "{}"
            parts = []
            for k, v in list(val.items())[:2]:
                if isinstance(v, (list, dict)):
                    parts.append(f"{k}=...")
                else:
                    s = str(v)
                    if len(s) > 30:
                        s = s[:27] + "..."
                    parts.append(f"{k}={s}")
            return ", ".join(parts)
        s = str(val)
        if len(s) > 60:
            s = s[:57] + "..."
        return s

    def tool_digest_line(self, tool_name: str, args: dict | None = None) -> str:
        """一行「工具名: 做了什么」（工具调用摘要用）· One-line tool digest item.

        形态**与进度播报逐字相同**（``tool.called`` 同一个模板、同一对
        渲染函数）—— 这是刻意的：摘要不是另写一套说法，而是把人类在运行期
        看到过的那一行**收束**起来（设计 §八「必含工具调用摘要」）。
        真源只有一处 ⇒ 改文案不会出现「进度行说 A、摘要说 B」。

        Args:
            tool_name: 工具名。
            args: 工具参数（用于 label 的 action 图标与参数预览）。

        Returns:
            ``"{label}: {arg}"``；参数预览为空 ⇒ 只给 ``label``
            （**不留悬空的冒号** —— 那一行没有「做了什么」可说）。
        """
        label = self._tool_label(tool_name, args)
        arg = self._arg_preview(tool_name, args)
        if not arg:
            return label
        return self.locales.t("tool.called", label=label, arg=arg)

    def tool_called(self, tool_name: str, args: dict | None = None, *, force: bool = False) -> None:
        # 审批工具（force=True）：⏳ 前缀 + 无图标 label_plain（⏳ 替代工具图标）
        # Approval tools: hourglass + plain label; normal tools: label only, no hourglass
        if force:
            label = self._tool_label(tool_name, args, plain=True)
            arg = self._arg_preview(tool_name, args)
            self.emit("tool", self.locales.t("tool.called_approval", label=label, arg=arg), force=True)
        else:
            label = self._tool_label(tool_name, args)
            arg = self._arg_preview(tool_name, args)
            self.emit("tool", self.locales.t("tool.called", label=label, arg=arg), force=False)

    def tool_done(self, tool_name: str, args: dict | None = None, *, elapsed_ms: float = 0, result: str = "", force: bool = False) -> None:
        # 审批工具（force=True）：无图标 label_plain + done 模板（✅ 替代工具图标）
        # Approval tools: plain label + done template; normal tools keep current behavior
        label = self._tool_label(tool_name, args, plain=force)
        arg = self._arg_preview(tool_name, args)
        preview = self._result_preview(tool_name, result)
        self.emit("tool", self.locales.t(
            "tool.done", label=label, arg=arg, result=preview
        ), force=force)

    # ── 框架事件（模型主动调用的持久化工具）· Framework events (model-invoked tools) ──

    def framework_tool_event(
        self, tool_name: str, args: dict | None = None, *, result: str = ""
    ) -> bool:
        """模型主动调用的持久化工具 ⇒ 框架事件 · Persistent tool ⇒ framework event.

        设计 design-message-visual-tiers-v1.0 §二「两个来源」之②：**模型层**。

        Returns:
            ``True`` —— 已按框架事件处理 ⇒ 调用方**不得**再发工具进度灰字
            （含「事件已由工具回调发出」的静默情形）。
            ``False`` —— 未造成持久变更 / 非持久化工具 ⇒ 回落普通进度行。
        """
        if tool_name not in FRAMEWORK_EVENT_TOOLS:
            return False
        data = parse_tool_json(result)
        if tool_name in FRAMEWORK_EVENT_CALLBACK_TOOLS:
            # 事件由工具回调发出（见常量注释）⇒ 只静默，不补发第二条
            return callback_notified(tool_name, data)
        if not is_persistent_change(tool_name, data):
            return False
        text = self._framework_event_text(tool_name, data or {})
        if text is None:
            return False
        self.emit("tool", text, framework_event=True)
        return True

    def _framework_event_text(self, tool_name: str, data: dict) -> str | None:
        """框架事件文案（四要素：发生了什么 + 关键事实 + ⚠️ 影响 + 你可以）· Four-element copy.

        全部取自 ``locales``（运行时单语言，禁止代码内硬编码双语）；未登记文案
        ⇒ ``None``（调用方回落进度行，绝不因缺文案丢事件内容）。
        """
        if tool_name == "story_create":
            flow = data.get("flow") or ""
            flow_line = (
                self.locales.t(
                    "story.auto_created_flow",
                    flow=flow,
                    phases=data.get("phases_created", 0),
                )
                if flow
                else self.locales.t("story.tool_no_flow")
            )
            return self.locales.t(
                "story.tool_created",
                title=data.get("title", ""),
                story_id=data.get("id", ""),
                flow_line=flow_line,
            )
        if tool_name == "story_archive":
            story_id = data.get("story_id", "")
            if data.get("status") == "reopened":
                return self.locales.t(
                    "story.tool_reopened",
                    title=data.get("story_title", ""),
                    story_id=story_id,
                )
            focus_line = self.locales.t(
                "story.tool_archive_focus_released"
                if data.get("focus_unbound")
                else "story.tool_archive_focus_kept"
            )
            return self.locales.t(
                "story.tool_archived",
                title=data.get("story_title", ""),
                story_id=story_id,
                focus_line=focus_line,
            )
        if tool_name == "story_delete":
            return self.locales.t(
                "story.tool_deleted", story_id=data.get("story_id", "")
            )
        return None

    def _result_preview(self, tool_name: str, result: str) -> str:
        """Build a short result preview for the done line.

        JSON 输出解析后提取关键字段（错误 / story_advance 的 advanced·rejected /
        story_complete 的 completed·rejected / 通用 status），普通文本走 30 字符截断。
        JSON outputs are parsed to extract key fields (errors, story_advance
        advanced/rejected, story_complete completed/rejected, generic status);
        plain text falls back to 30-char truncation.

        Args:
            tool_name: Tool name (drives story-specific extraction).
            result: Raw tool output string.

        Returns:
            A short preview string with a leading space, or ``""`` when empty.
        """
        if not result:
            return ""
        result = result.strip()
        if result.startswith("{"):
            try:
                data = json.loads(result)
            except (ValueError, TypeError):
                data = None
            if isinstance(data, dict):
                summary = self._json_result_summary(tool_name, data)
                if summary:
                    return " " + summary
        # Plain text / unparseable JSON → 30-char truncation (existing behavior)
        if len(result) > 30:
            return " " + result[:30] + "…"
        return " " + result

    def _json_result_summary(self, tool_name: str, data: dict) -> str:
        """Extract a short summary from a JSON tool result dict (data only).

        只提取工具自身返回的数据字段（reason/error/标题等），不做语言翻译——
        运行时保持单语言，不引入双语混排。Only extracts data fields from the
        tool's own output (reason/error/title), no translation — keeps runtime
        single-language without mixed-language values.

        Args:
            tool_name: Tool name, used for story-specific extraction.
            data: Parsed JSON dict.

        Returns:
            A short summary string, or ``""`` if nothing worth showing.
        """
        # 1. Error — always surface · 错误永远值得显示
        err = data.get("error")
        if err:
            err = str(err)
            if len(err) > 40:
                err = err[:37] + "..."
            return f"⚠️ {err}"
        # 2. story_advance: advanced / rejected
        if tool_name == "story_advance":
            if data.get("advanced") is True:
                to_phase = data.get("to_phase") or {}
                if isinstance(to_phase, dict) and to_phase.get("title"):
                    return f"→ {to_phase['title']}"
                return "✓ advanced"
            if data.get("rejected") is True:
                return "❌ " + self._clip(str(data.get("reason", "rejected")), 40)
            if data.get("advanced") is False:
                return "❌ not advanced"
        # 3. story_complete: completed / rejected
        if tool_name == "story_complete":
            if data.get("completed") is True:
                title = data.get("story_title")
                if title:
                    return f"✓ {title}"
                return "✓ completed"
            if data.get("rejected") is True:
                return "❌ " + self._clip(str(data.get("reason", "rejected")), 40)
        # 4. story_progress: checkpoint status
        if tool_name == "story_progress":
            cs = data.get("checkpoint_status")
            if cs:
                return f"✓ {cs}"
            st = data.get("status")
            if st:
                return f"✓ {st}"
        # 5. Generic JSON: common status fields → otherwise compact JSON
        for key in ("success", "ok", "status", "result", "message"):
            val = data.get(key)
            if val is not None and str(val).strip():
                return self._clip(str(val), 30)
        compact = json.dumps(data, ensure_ascii=False)
        return self._clip(compact, 30)

    @staticmethod
    def _clip(text: str, limit: int) -> str:
        """Truncate *text* to *limit* chars with ``...`` suffix when cut."""
        if len(text) > limit:
            return text[: limit - 3] + "..."
        return text

    def response_ready(self, chars: int) -> None:
        self.emit("response", self.locales.t("response.ready", chars=chars))

    def gate_extracted(self, count: int) -> None:
        self.emit("gate", self.locales.t("gate.extracted", count=count))

    def error_occurred(self, error: str) -> None:
        self.emit("error", self.locales.t("error.occurred", error=error))

    def warning_issue(self, message: str) -> None:
        self.emit("warn", self.locales.t("warning.issue", message=message))

    # ── Backward-compatible aliases ──────────────

    def route(self, profile: str) -> None:
        """Alias for ``routing_to`` (legacy compatibility)."""
        self.routing_to(profile)

    def done(self, *, chars: int = 0, elapsed_s: float = 0) -> None:
        """Alias for ``response_ready`` (legacy compatibility)."""
        self.response_ready(chars=chars)

    def error(self, error: str) -> None:
        """Alias for ``error_occurred`` (legacy compatibility)."""
        self.error_occurred(error)

    # ── Factory ───────────────────────────────────

    @staticmethod
    def create(
        platform: str = "cli",
        locale: str = "en",
        *,
        adapter: Any = None,
        chat_id: str | None = None,
        throttle_sec: float = 5.0,
        enabled: bool = True,
        stream: Any = None,
    ) -> StatusReporter:
        """Create a platform-appropriate StatusReporter.

        Args:
            platform: ``'cli'`` | ``'feishu'`` | ``'journald'`` | ``'null'``
            locale: ``'en'`` or ``'zh'``.
            adapter: Required for ``'feishu'`` — the FeishuAdapter instance.
            chat_id: Required for ``'feishu'`` — the target chat ID.
            throttle_sec: Throttle window in seconds (feishu only).
            enabled: If False, the reporter is silent.
            stream: Output stream (cli/journald only).

        Returns:
            A ``StatusReporter`` subclass instance.
        """
        if platform == "cli":
            return CLIStatusReporter(locale=locale, enabled=enabled, stream=stream or sys.stderr)
        elif platform == "feishu":
            return FeishuStatusReporter(locale=locale, adapter=adapter, chat_id=chat_id, throttle_sec=throttle_sec)
        elif platform == "journald":
            return JournaldStatusReporter(locale=locale, enabled=enabled, stream=stream or sys.stderr)
        elif platform == "null":
            return NullStatusReporter(locale=locale)
        else:
            raise ValueError(f"Unknown platform: {platform}")


# ═══════════════════════════════════════════════════════
# CLIStatusReporter
# ═══════════════════════════════════════════════════════

class CLIStatusReporter(StatusReporter):
    """Terminal output — emoji prefix + ANSI color + stderr.

    Args:
        locale: Language code.
        enabled: If False, reporter is a no-op.
        stream: Output stream (default stderr).
    """

    # ANSI color codes
    _COLORS: dict[str, str] = {
        "info":     "\033[36m",   # cyan
        "gateway":  "\033[34m",   # blue
        "memory":   "\033[35m",   # magenta
        "tool":     "\033[32m",   # green
        "response": "\033[37m",   # white
        "gate":     "\033[36m",   # cyan
        "warn":     "\033[33m",   # yellow
        "error":    "\033[31m",   # red
    }
    _RESET = "\033[0m"

    _EMOJI: dict[str, str] = {
        "info":     "🔵",
        "gateway":  "🔄",
        "memory":   "💾",
        "tool":     "🔧",
        "response": "✅",
        "gate":     "🔓",
        "warn":     "⚠️",
        "error":    "❌",
    }

    def __init__(self, locale: str = "en", *, enabled: bool = True, stream=sys.stderr):
        super().__init__(locale=locale)
        self.enabled = enabled
        self._stream = stream

    def emit(self, level: str, message: str, **kwargs: Any) -> None:
        if not self.enabled:
            return
        color = self._COLORS.get(level, "")
        emoji = self._EMOJI.get(level, "•")
        ts = time.strftime("%H:%M:%S")
        reset = self._RESET if color else ""
        line = f"{color}[{ts}] {emoji} {message}{reset}"
        print(line, file=self._stream, flush=True)


# ═══════════════════════════════════════════════════════
# FeishuStatusReporter
# ═══════════════════════════════════════════════════════

class FeishuStatusReporter(StatusReporter):
    """Feishu output — errors, completion, and optionally tool progress.

    Args:
        locale: Language code.
        adapter: FeishuAdapter instance for sending messages.
        chat_id: Target chat ID (can be updated per-message).
        throttle_sec: Minimum seconds between sends (default 5).
        show_tools: If True, emit tool-call progress to Feishu (default True).
    """

    def __init__(
        self,
        locale: str = "en",
        *,
        adapter: Any = None,
        chat_id: str | None = None,
        throttle_sec: float = 5.0,
        show_tools: bool = True,
    ):
        super().__init__(locale=locale)
        self.adapter = adapter
        self.chat_id = chat_id
        self.throttle_sec = throttle_sec
        self._last_sent: float = 0.0
        self.show_tools = show_tools
        self.show_response_stats = False  # 默认关闭（飞书对话场景不适合显示字符数）

    def set_chat_id(self, chat_id: str) -> None:
        """Update target chat ID for the current message context."""
        self.chat_id = chat_id

    # ── 消息分层：持久化工具 ⇒ 框架事件（不走灰字进度）· Tier routing ──

    def tool_called(self, tool_name: str, args: dict | None = None, *, force: bool = False) -> None:
        """工具进度 —— **持久化工具不发灰字**（事件在完成时一次性发出）.

        例外：审批类持久化工具（``story_delete`` / ``story_archive`` ∈
        :data:`APPROVAL_TOOLS`）保留 ``⏳`` 进度行 —— 审批可见性要求
        「状态先于审批卡可见」（绕过节流窗口）。
        """
        if tool_name in FRAMEWORK_EVENT_TOOLS and tool_name not in APPROVAL_TOOLS:
            return
        super().tool_called(tool_name, args, force=force)

    def tool_done(self, tool_name: str, args: dict | None = None, *, elapsed_ms: float = 0, result: str = "", force: bool = False) -> None:
        """完成行分层路由 —— **代码顺序不可换**（换了会误杀框架工具）.

        ① **框架事件优先**：``FRAMEWORK_EVENT_TOOLS`` 且本次调用造成持久变更
           ⇒ 事件已发 ⇒ 静默返回（**非 force 也要发** —— 不受方案 B 影响）。
        ② **非 ``force`` 的完成行 ⇒ 不发**（方案 B）：``tool_called`` 已经发过
           那一条 ⇒ 同一次调用**恒 1 条**。此前完成行另发一条新消息，全靠 5 秒
           节流窗口压制 ⇒ 执行 <5s 时被吞（1 条）、>5s 时两条都出（2 条）——
           同一次调用两种条数，正是本次要修的不一致。
           语义对齐 Hermes（``gateway/run.py``：``tool.completed`` 直接丢弃）。
        ③ ``force=True``（审批类 ``APPROVAL_TOOLS``）⇒ 逐字保留
           ``super().tool_done(...)`` —— 「⏳ 状态先于授权卡可见」不可失。

        ⚠️ **只做减法**：``force`` 通道与框架事件通道的可见性逐字不变；
        逐行输出型（CLI／journald）**不受本覆写影响**（它们走基类，保留完成行
        与结果预览 —— 那是调试可观测性，条数不是问题）。

        📌 适用范围：本规则是「**每条上报 = 一条消息**」形态的通用纪律，飞书是今日
        唯一实例；后续新增**无编辑能力的消息平台**必须共用同一条规则，否则
        「同一次调用两行」会在那里复现。

        设计：``docs/design/ack-and-status.md`` §2.8.2 ①「完成行不发」。

        已知代价（有意接受）：非 ``force`` 路径失去 ``_result_preview`` 结果预览
        —— Hermes 本来就没有结果预览 ⇒ 属**对齐**，非退化。
        """
        # ① 框架事件优先（非 force 也要发）· framework events first
        if tool_name in FRAMEWORK_EVENT_TOOLS and self.framework_tool_event(
            tool_name, args, result=result
        ):
            return
        # ② 非 force 的完成行不发（方案 B）· no completion line without force
        if not force:
            return
        # ③ force=True（审批类）⇒ 逐字保留 · approval path unchanged
        super().tool_done(tool_name, args, elapsed_ms=elapsed_ms, result=result, force=force)

    def _emit_framework_event(self, message: str) -> None:
        """框架事件出站 —— **统一投递层**（``kind=framework_event`` ⇒ post+md）.

        投递点由网关注入（``set_framework_event_sink``，网关侧 =
        ``_deliver_out(..., kind=KIND_FRAMEWORK_EVENT)``）⇒ 与 Agent 回复同一路径。
        未注入时回落**通道协议**的文本形态（``send_text_sync(form=markdown)`` ⇒
        平台自己渲染富文本，飞书 = ``post`` + ``md``，**形态不降级**，绝不因接线
        缺失把事件降成灰字或丢弃）；框架事件**不受节流**（不能被 ``throttle_sec``
        窗口吞掉），也**不受 ``show_tools`` 影响** —— ``/tools off`` 关的是「工具
        调用进度」，不是「系统事件」（事件是状态变更的必达通知）。
        """
        if not self.chat_id:
            return
        if _framework_event_sink is not None:
            try:
                _framework_event_sink(self.chat_id, message)
                self._last_sent = time.time()
                return
            except Exception:
                pass  # 投递点异常 → 回落直发（事件比路径洁癖重要）
        if not self.adapter:
            return
        try:
            self.adapter.send_text_sync(self.chat_id, message, form=CONTENT_MARKDOWN)
            self._last_sent = time.time()
        except Exception:
            pass  # Don't crash the gateway just because status reporting fails

    def emit(self, level: str, message: str, **kwargs: Any) -> None:
        # 框架事件（模型主动调用的持久化工具）⇒ 投递层 + 不受节流（先于 allowed 判定）
        if kwargs.get("framework_event"):
            self._emit_framework_event(message)
            return
        allowed = {"error", "gateway"}
        if self.show_tools:
            allowed.add("tool")
        if self.show_response_stats:
            allowed.add("response")
        if level not in allowed:
            return
        if not self.adapter or not self.chat_id:
            return

        now = time.time()
        # force=True 绕过节流窗口直接发送（审批类工具状态必须提前可见）
        # force bypasses the throttle window (approval-gated tool status must be visible early)
        force = bool(kwargs.get("force", False))
        if not force and now - self._last_sent < self.throttle_sec:
            return

        # 工具进度 ⇒ **通道协议**的文本形态（平台决定渲染；不再直调
        # ``send_message_sync`` 原语 —— 用户原则 2026-09-25：出站途径必须统一）
        try:
            self.adapter.send_text_sync(self.chat_id, message)
            self._last_sent = now
        except Exception:
            pass  # Don't crash the gateway just because status reporting fails


# ═══════════════════════════════════════════════════════
# JournaldStatusReporter
# ═══════════════════════════════════════════════════════

class JournaldStatusReporter(StatusReporter):
    """systemd Journal output — structured JSON one-liner per event.

    Each line is a JSON object with ``PRIORITY``, ``MESSAGE``, and
    ``SHEPHERD_MODULE`` fields that journald can index.

    Args:
        locale: Language code.
        enabled: If False, reporter is a no-op.
        stream: Output stream (default stderr).
    """

    _PRIORITY: dict[str, int] = {
        "info": 6, "gateway": 6, "memory": 6,
        "tool": 6, "response": 6, "gate": 6,
        "warn": 4, "error": 3,
    }

    def __init__(self, locale: str = "en", *, enabled: bool = True, stream=sys.stderr):
        super().__init__(locale=locale)
        self.enabled = enabled
        self._stream = stream

    def emit(self, level: str, message: str, **kwargs: Any) -> None:
        if not self.enabled:
            return
        entry = {
            "PRIORITY": str(self._PRIORITY.get(level, 6)),
            "MESSAGE": message,
            "SHEPHERD_MODULE": kwargs.get("module", ""),
            "LEVEL": level,
        }
        print(json.dumps(entry, ensure_ascii=False), file=self._stream, flush=True)


# ═══════════════════════════════════════════════════════
# NullStatusReporter
# ═══════════════════════════════════════════════════════

class NullStatusReporter(StatusReporter):
    """Silent reporter — all emits are no-ops.

    Useful for production when no status output is desired.
    """

    def __init__(self, locale: str = "en"):
        super().__init__(locale=locale)

    def emit(self, level: str, message: str, **kwargs: Any) -> None:
        pass


# ═══════════════════════════════════════════════════════
# Legacy compatibility — keep old StatusReporter accessible
# ═══════════════════════════════════════════════════════

# ── Module-level instance for convenience ─────

_reporter: CLIStatusReporter | None = None


def get_reporter(*, enabled: bool = True) -> CLIStatusReporter:
    """Get or create the module-level CLI reporter (legacy).

    Args:
        enabled: If False, reporter is a no-op. Default True.
    """
    global _reporter
    if _reporter is None:
        _reporter = CLIStatusReporter(enabled=enabled)
    return _reporter
