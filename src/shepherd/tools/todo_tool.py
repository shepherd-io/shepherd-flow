"""
todo — 任务追踪 · Task Tracker

单工具双重模式：传 todos → 写入，不传 → 读取。
Single tool, dual mode: pass todos → write, omit → read.

merge=true: 按 id 更新已有项 + 追加新项 · Update by id + append new
merge=false: 完全替换列表 · Replace entire list

Status: pending → in_progress → completed / cancelled
"""

from __future__ import annotations

from .tool_policy import CLASS_EXECUTE, RISK_SAFE_WRITE, declare

import json
from typing import Any

from ..locales import LocaleManager

# ── Locale · 语言解析（Gateway 用 set_locale 与 reporter 对齐）──
_locales = LocaleManager()   # 默认 env SHEPHERD_LANGUAGE → en


def set_locale(lang: str) -> None:
    """设置语言 · Set locale (Gateway 调用，与 reporter locale 对齐)."""
    global _locales
    _locales = LocaleManager(lang)

# ── Valid statuses ──────────────────────────────────────────
VALID_STATUSES = {"pending", "in_progress", "completed", "cancelled"}

# ── Size caps (to prevent context bloat) ────────────────────
MAX_TODO_CONTENT_CHARS = 2000
MAX_TODO_ITEMS = 64
_TRUNCATION_MARKER = "… [truncated]"


class TodoStore:
    """Session-scoped in-memory todo list."""

    def __init__(self):
        self._items: list[dict[str, str]] = []

    def write(self, todos: list[dict[str, Any]], merge: bool = False) -> list[dict[str, str]]:
        if not merge:
            self._items = [self._validate(t) for t in self._dedupe_by_id(todos)]
        else:
            existing = {item["id"]: item for item in self._items}
            for t in self._dedupe_by_id(todos):
                item_id = str(t.get("id", "")).strip()
                if not item_id:
                    continue
                if item_id in existing:
                    if "content" in t and t["content"]:
                        existing[item_id]["content"] = self._cap_content(str(t["content"]).strip())
                    if "status" in t and t["status"]:
                        status = str(t["status"]).strip().lower()
                        if status in VALID_STATUSES:
                            existing[item_id]["status"] = status
                else:
                    validated = self._validate(t)
                    existing[validated["id"]] = validated
                    self._items.append(validated)
            seen: set[str] = set()
            rebuilt: list[dict[str, str]] = []
            for item in self._items:
                current = existing.get(item["id"], item)
                if current["id"] not in seen:
                    rebuilt.append(current)
                    seen.add(current["id"])
            self._items = rebuilt
        if len(self._items) > MAX_TODO_ITEMS:
            self._items = self._items[:MAX_TODO_ITEMS]
        return self.read()

    def read(self) -> list[dict[str, str]]:
        return [item.copy() for item in self._items]

    def reset(self) -> None:
        self._items.clear()

    @staticmethod
    def _cap_content(content: str) -> str:
        if len(content) > MAX_TODO_CONTENT_CHARS:
            keep = MAX_TODO_CONTENT_CHARS - len(_TRUNCATION_MARKER)
            return content[:keep] + _TRUNCATION_MARKER
        return content

    @staticmethod
    def _validate(item: dict[str, Any]) -> dict[str, str]:
        item_id = str(item.get("id", "")).strip() or "?"
        content = str(item.get("content", "")).strip() or "(no description)"
        content = TodoStore._cap_content(content)
        status = str(item.get("status", "pending")).strip().lower()
        if status not in VALID_STATUSES:
            status = "pending"
        return {"id": item_id, "content": content, "status": status}

    @staticmethod
    def _dedupe_by_id(todos: list[dict[str, Any]]) -> list[dict[str, Any]]:
        last_index: dict[str, int] = {}
        for i, item in enumerate(todos):
            item_id = str(item.get("id", "")).strip() or "?"
            last_index[item_id] = i
        return [todos[i] for i in sorted(last_index.values())]


# ── Module-level singleton (one per gateway process) ────────
_store = TodoStore()


def reset_store() -> None:
    """Reset the todo store for a new session."""
    _store.reset()


async def _handler(
    todos: list[dict[str, Any]] | None = None,
    merge: bool = False,
) -> str:
    """Read or write the task list.

    Args:
        todos: 任务列表 · Task list [{id, content, status}]
        merge: 合并模式（true=按id更新，false=替换）· Merge mode

    Returns:
        Bilingual formatted task list.
    """
    if todos is not None:
        items = _store.write(todos, merge)
    else:
        items = _store.read()

    # Status markers
    markers = {
        "completed": "✅",
        "in_progress": "🔄",
        "pending": "⬜",
        "cancelled": "❌",
    }

    if not items:
        return _locales.t("todo.list_empty")

    lines = [_locales.t("todo.list_title")]
    for item in items:
        marker = markers.get(item["status"], "❓")
        lines.append(f"  {marker} {item['id']}. {item['content']}")

    # Summary
    pending = sum(1 for i in items if i["status"] == "pending")
    in_progress = sum(1 for i in items if i["status"] == "in_progress")
    completed = sum(1 for i in items if i["status"] == "completed")
    cancelled = sum(1 for i in items if i["status"] == "cancelled")

    lines.append("")
    lines.append(
        _locales.t(
            "todo.summary",
            total=len(items),
            pending=pending,
            in_progress=in_progress,
            completed=completed,
            cancelled=cancelled,
        )
    )
    return "\n".join(lines)


todo_tool: dict[str, Any] = {
    "name": "todo",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 排自己的活：汇总回合**不给**（那是执行态的事）。
    "policy": declare(
        tool="todo",
        sole={
            "risk": RISK_SAFE_WRITE,
            "summary_turn": False,
            "class": CLASS_EXECUTE,
            "hint": "work-planning",
        },
    ),
    "description": (
        "Manage task list for complex multi-step work. "
        "Call with no params to read current list.\n"
        "Writing: todos array to create/update. merge=true updates by id.\n"
        "Status: pending|in_progress|completed|cancelled. "
        "Only ONE item in_progress at a time. Mark done immediately on completion."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "todos": {
                "type": "array",
                "description": "Task items to write. Omit to read current list.",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Unique item identifier"},
                        "content": {"type": "string", "description": "Task description"},
                        "status": {
                            "type": "string",
                            "enum": ["pending", "in_progress", "completed", "cancelled"],
                            "description": "Current status",
                        },
                    },
                    "required": ["id", "content", "status"],
                },
            },
            "merge": {
                "type": "boolean",
                "description": (
                    "true: update existing items by id, add new ones. "
                    "false (default): replace the entire list."
                ),
                "default": False,
            },
        },
        "required": [],
    },
    "handler": _handler,
}
