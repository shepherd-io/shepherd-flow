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
from typing import Any

from ..locales import LocaleManager

# 审批类工具列表：状态必须提前可见（绕过节流窗口）· Approval-gated tools whose
# status must be visible BEFORE the approval card (bypass the throttle window).
# 扩展新审批工具（code.modify / plugin.install 等）时在此追加。
# 粒度为「工具名」：cron 是单工具多 action，只有 remove 需审批，但加入本集合会让
# 只读的 list / show 状态也不再节流 —— 仅影响可见性，无行为变更，故接受。
# Granularity is per tool name: `cron` is multi-action and only `remove` is
# approval-gated; including it also un-throttles read-only list/show status lines.
# Visibility-only, no behaviour change — accepted.
APPROVAL_TOOLS: frozenset[str] = frozenset({"story_delete", "cron", "project_create"})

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
    "skills_list": "📋",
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
    "story_view": "👁️",
    "story_bind": "🔗",
    "story_flow_bind": "🔗",
    "story_phase": "📋",
    "story_progress": "📋",
    "story_advance": "📋",
    "story_complete": "✅",
    "story_archive": "🗂️",
    "story_approval": "🔐",
    "todo": "📋",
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
        if not args:
            return ""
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

    def emit(self, level: str, message: str, **kwargs: Any) -> None:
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

        try:
            self.adapter.send_message_sync(self.chat_id, message)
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
