"""工作区工具 · ``workspace`` —— 写对落点、处置临时文件、看住完成闸门。

设计依据 · Design: ``docs/design/workspace-scratch-lifecycle.md``

一个工具七个动作（同一对象「工作区文件」、同一风险族、≤ 8 动作 —— 符合
``docs/design/tool-system.md`` §3.4 的合并判据）：

  ================  ==========  ==================================================
  action            风险        做什么
  ================  ==========  ==================================================
  ``write``         safe_write  按 ``kind`` 落盘（知识 ⇒ ``knowledge/inbox``）
  ``promote``       safe_write  把 scratch / handoff 的文件**移动**进知识库
  ``discard``       safe_write  把 scratch 文件移进隔离区（不是 unlink）
  ``defer``         safe_write  带到期时间与理由地延后处置
  ``check``         read_only   查这些 owner 的临时区是否都处置过
  ``duplicates``    read_only   找临时区里知识库已有的副本（同内容 / 疑似改过）
  ``sweep``         safe_write  按 TTL 清扫（过期进隔离区，隔离再过期才删）
  ================  ==========  ==================================================

为什么 ``kind`` 没有默认值（写动作）：
    按扩展名猜「这是不是文档」正是本机制要消灭的模糊匹配。唯一允许的缺省是
    **Markdown ⇒ knowledge**（``.md`` / ``.markdown`` 天然是文档）；其余后缀
    必须显式给 ``kind``，否则报错让人（模型）自己说清这是临时还是交接产物。
"""

from __future__ import annotations

import json
import os
from typing import Any

from ..tools.tool_policy import (
    CLASS_EXECUTE,
    CLASS_READ,
    RISK_READ_ONLY,
    RISK_SAFE_WRITE,
    declare,
)

from ..locales import LocaleManager
from . import gate, layout, lifecycle

#: 动作词表（与 ``input_schema`` 的 enum 同源 —— 加动作只改这一处）.
WORKSPACE_ACTIONS: tuple[str, ...] = (
    "write",
    "promote",
    "discard",
    "defer",
    "check",
    "duplicates",
    "sweep",
)

#: 视为「文档」的后缀（缺省 kind 时唯一允许的推断）.
DOCUMENT_SUFFIXES: frozenset[str] = frozenset({".md", ".markdown"})

_locales = LocaleManager()


def set_locale(lang: str) -> None:
    """设置语言 · Set locale（与网关 reporter 对齐）."""
    global _locales
    _locales = LocaleManager(lang)


def _caller_agent(agent: str) -> str:
    """调用者归属：显式 ``agent`` > ``SHEPHERD_PROFILE`` > ``unknown``."""
    return (agent or "").strip() or os.environ.get("SHEPHERD_PROFILE", "")


def _json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)


async def _handler(
    action: str,
    kind: str = "",
    path: str = "",
    content: str | None = None,
    to: str = "",
    project: str = "",
    task_id: str = "",
    story_id: str = "",
    agent: str = "",
    expires_at: str = "",
    reason: str = "",
    clean: bool = False,
    apply: bool = True,
) -> str:
    """工作区动作分发 · Dispatch one workspace action.

    Args:
        action: ``write`` / ``promote`` / ``discard`` / ``defer`` / ``check`` /
            ``duplicates`` / ``sweep``。
        kind: ``write`` 专用落点：``knowledge`` / ``scratch`` / ``handoff``
            （Markdown 可省略，缺省 ``knowledge``）。
        path: 目标（``write``）或源文件（其余）相对工作区根的路径。
        content: ``write`` 的正文。
        to: ``promote`` 的知识库内目标目录（缺省 ``inbox``）。
        project: ``promote`` 到项目知识库时给项目 id。
        task_id / story_id: 归属（决定 scratch/<owner>/ 目录，也进账本）。
        agent: 调用者 profile（缺省取 ``SHEPHERD_PROFILE``）。
        expires_at: ``defer`` 的到期时间（ISO 格式）。
        reason: ``defer`` / ``discard`` 的理由。
        clean: ``duplicates`` 是否顺手把副本移进隔离区。
        apply: ``sweep`` 是否真的执行（``False`` = 只报告）。
    """
    name = (action or "").strip().lower()
    who = _caller_agent(agent)
    try:
        if name == "write":
            return _write(kind, path, content, task_id, story_id, who)
        if name == "promote":
            result = lifecycle.promote(
                path,
                to=to,
                project_id=project,
                task_id=task_id,
                agent=who,
            )
            if result["duplicate"]:
                return _locales.t(
                    "workspace.promote_duplicate", src=result["src"], dst=result["dst"]
                )
            return _locales.t("workspace.promote_ok", src=result["src"], dst=result["dst"])
        if name == "discard":
            result = lifecycle.discard(
                path, reason=reason, task_id=task_id, agent=who
            )
            return _locales.t(
                "workspace.discard_ok",
                src=result["src"],
                dst=result["dst"],
                reason=result["reason"] or "-",
            )
        if name == "defer":
            result = lifecycle.defer(
                path,
                expires_at=expires_at,
                reason=reason,
                task_id=task_id,
                agent=who,
            )
            return _locales.t(
                "workspace.defer_ok",
                path=result["path"],
                expires_at=result["expires_at"],
                reason=result["reason"],
            )
        if name == "check":
            report = lifecycle.check(
                task_id=task_id, story_id=story_id, agent=who
            )
            # 有界视图：精确计数 + 前 MAX_LISTED 条，不把全量清单塞进工具响应。
            return _json(gate.bounded_report(report))
        if name == "duplicates":
            report = lifecycle.duplicates(clean=clean, project_id=project)
            return _json(report)
        if name == "sweep":
            report = lifecycle.sweep(apply=apply).as_dict()
            return _json(report)
    except (layout.WorkspaceError, lifecycle.LifecycleError) as exc:
        return f"Error: {exc}"
    return f"Error: {_locales.t('workspace.unknown_action', action=action)}"


def _write(
    kind: str,
    path: str,
    content: str | None,
    task_id: str,
    story_id: str,
    agent: str,
) -> str:
    """``write`` 的落点判定 + 落盘（Markdown 缺省 knowledge，其余必须显式 kind）."""
    if content is None:
        return f"Error: {_locales.t('workspace.content_required')}"
    chosen = (kind or "").strip().lower()
    suffix = os.path.splitext(path or "")[1].lower()
    if not chosen:
        if suffix in DOCUMENT_SUFFIXES:
            chosen = layout.KIND_KNOWLEDGE
        else:
            return f"Error: {_locales.t('workspace.kind_required', path=path or '')}"
    if chosen not in layout.KINDS:
        return f"Error: {_locales.t('workspace.unknown_kind', kind=kind)}"
    result = lifecycle.write(
        chosen,
        path,
        content,
        task_id=task_id,
        story_id=story_id,
        agent=agent,
    )
    return _locales.t(
        "workspace.write_ok", kind=result["kind"], path=result["path"]
    )


workspace: dict[str, Any] = {
    "name": "workspace",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）─────────
    "policy": declare(
        tool="workspace",
        actions={
            "write": {"risk": RISK_SAFE_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "promote": {"risk": RISK_SAFE_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "discard": {"risk": RISK_SAFE_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "defer": {"risk": RISK_SAFE_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "check": {"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
            "duplicates": {"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
            "sweep": {"risk": RISK_SAFE_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
        },
        hint="workspace-landing-zone",
    ),
    "description": (
        "工作区文件与临时区生命周期 · Workspace files and scratch lifecycle "
        "(one tool, seven actions).\n\n"
        "ACTION write: 按 kind 落盘 —— 持久的 Markdown / 设计 / 决策文档写 "
        "knowledge（落 knowledge/inbox/，由整理者合并）；日志 / 下载 / 生成图片 / "
        "一次性脚本写 scratch；交给下一个智能体的中间产物写 handoff。"
        "Markdown 可省略 kind（默认 knowledge）；其它后缀必须显式给 kind。\n"
        "ACTION promote: 把 scratch / handoff 里的文件**移动**进知识库"
        "（源文件随之消失；同内容已存在时源文件被清理并记 duplicate）。\n"
        "ACTION discard: 把 scratch 文件移进隔离区（不是删除）。\n"
        "ACTION defer: 延后处置 —— 必须给 expires_at 与 reason；到期后重新算未处置。\n"
        "ACTION check: 查 task / story / agent 在 scratch 里是否还有未处置的文件"
        "（返回有界摘要：前 20 条 + 精确总数 unhandled_total/entries_total 等）。\n"
        "ACTION duplicates: 找 scratch / handoff 里知识库已有的副本"
        "（同内容 = 确定重复；同名不同内容 = 疑似改过，需人复核）。\n"
        "ACTION sweep: 按 TTL 清扫（scratch 24h / handoff 7d 过期先进隔离区，"
        "隔离再 7 天才删；knowledge 永不自动清理）。\n\n"
        "任务完成闸门 · Completion gate: story_flow(action='complete') 与看板任务完成"
        "会检查同一个 task / story / agent 的 scratch —— 有未处置文件时拒绝完成，"
        "并列出清单。逐项 promote / discard / defer 之后才能完成。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(WORKSPACE_ACTIONS),
                "description": (
                    "操作类型 · Action: write / promote / discard / defer / check / "
                    "duplicates / sweep"
                ),
            },
            "kind": {
                "type": "string",
                "enum": list(layout.KINDS),
                "description": (
                    "write 的落点 · Landing kind: knowledge（持久，进 inbox）/ "
                    "scratch（临时）/ handoff（交接）。Markdown 可省略（默认 knowledge）。"
                ),
            },
            "path": {
                "type": "string",
                "description": (
                    "相对工作区根的路径 · Path relative to the workspace root "
                    "（write 是目标；promote / discard / defer 是源，如 "
                    "scratch/task-abc/notes.md）"
                ),
            },
            "content": {
                "type": "string",
                "description": "write 的正文 · Content to write",
            },
            "to": {
                "type": "string",
                "description": (
                    "promote 的知识库内目标目录 · Target dir inside the KB "
                    "（缺省 inbox；也可 knowledge/decisions）"
                ),
            },
            "project": {
                "type": "string",
                "description": (
                    "promote 到项目知识库时的项目 id · Project id "
                    "（projects/<id>/knowledge，未建库会报错）"
                ),
            },
            "task_id": {
                "type": "string",
                "description": "任务归属（决定 scratch/task-<id>/，并进账本）· Task scope",
            },
            "story_id": {
                "type": "string",
                "description": "需求单归属（决定 scratch/story-<id>/）· Story scope",
            },
            "agent": {
                "type": "string",
                "description": (
                    "调用者 profile（缺省取 SHEPHERD_PROFILE）· Caller profile"
                ),
            },
            "expires_at": {
                "type": "string",
                "description": (
                    "defer 的到期时间（ISO：2026-12-15 或 2026-12-15T10:00:00+08:00）"
                ),
            },
            "reason": {
                "type": "string",
                "description": "defer / discard 的理由 · Why（defer 必填）",
            },
            "clean": {
                "type": "boolean",
                "description": "duplicates 是否把副本移进隔离区 · Quarantine copies",
            },
            "apply": {
                "type": "boolean",
                "description": "sweep 是否真的执行（false = 只报告）· Apply the sweep",
            },
        },
        "required": ["action"],
    },
    "handler": _handler,
}
