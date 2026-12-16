"""完成闸门 · Completion gate —— 临时区还有东西没处置，就别「静默完成」。

设计依据 · Design: ``docs/design/workspace-scratch-lifecycle.md`` §3

## 判据

任务完成前检查**该任务 / 该需求单 / 该智能体**在 ``scratch/`` 里的文件：

  * 每个文件必须是 ``promote`` / ``discard`` / ``quarantine`` / ``duplicate``，
    或是一条**尚未到期**的 ``defer``；
  * 否则拒绝完成，并把「逐项清单 + 三种处置怎么调」回给调用方 ——
    拒绝要**可行动**，只说「有文件」等于没说。

## 为什么不在数据库服务里做

``flow.completion.resolve_issue`` 是**接口层**共用的完成服务（HTTP / CLI 也走它），
那些调用方没有「工作区」这个概念（它们不是在自己的 scratch 里干活的智能体）。
把工作区事实塞进那个服务，等于让一个远程 API 调用被服务器本地目录阻塞。
⇒ 闸门只装在**智能体侧**的完成入口：

  * ``tools/issue_flow.complete_handler`` —— ``story_flow(action='complete')``
  * ``kanban/tools.kanban_complete`` + ``kanban/worker`` —— 看板任务完成

未接入点：``flow/commands.complete`` / ``/v1/.../complete``（接口层）。
它们仍受 Task 全完成 + 门禁约束；工作区文件由 ``shepherd workspace scratch check``
单独看（设计 §3.1 已写明这是**有意**的边界）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable

from ..locales import LocaleManager
from . import layout, lifecycle

#: 稳定错误码（工具层按 code 转业务错误，不解析文案）.
CODE_SCRATCH_NOT_SETTLED = "scratch_not_settled"

#: 闸门开关的配置键（默认开；关掉要给得出理由，见设计 §3）。
KEY_SCRATCH_GATE = "workspace.scratch_gate"

#: 报告里最多列出的文件数（长清单会把回话撑爆，且第 20 个文件和第 1 个一样要处置）.
MAX_LISTED = 20


def bounded_report(report: dict[str, Any], *, max_listed: int = MAX_LISTED) -> dict[str, Any]:
    """把 ``lifecycle.check`` 的原始报告压成**有界摘要** · Bounded check view.

    原始报告把同一批文件行复制进 ``entries`` / ``unhandled`` / ``deferred`` /
    ``settled`` 四份清单；文件一多（数千个 scratch 文件）工具响应会被撑到 MB 级。
    这里只保留**精确计数** + 前 ``max_listed`` 条 ``unhandled`` / ``deferred``
    + 按目录汇总的计数，绝不返回全量列表。

    传入已是有界视图时保持幂等（沿用既有计数与 ``by_dir``，不重复截断失真）。
    """
    unhandled_rows = list(report.get("unhandled") or [])
    deferred_rows = list(report.get("deferred") or [])
    entries_rows = list(report.get("entries") or [])
    settled_rows = list(report.get("settled") or [])

    def _total(key: str, rows: list[Any]) -> int:
        explicit = report.get(key)
        if isinstance(explicit, int) and explicit >= len(rows):
            return explicit
        return len(rows)

    entries_total = _total("entries_total", entries_rows)
    unhandled_total = _total("unhandled_total", unhandled_rows)
    deferred_total = _total("deferred_total", deferred_rows)
    settled_total = _total("settled_total", settled_rows)

    existing_by_dir = report.get("by_dir")
    if isinstance(existing_by_dir, dict):
        by_dir = {str(key): int(value) for key, value in existing_by_dir.items()}
        dirs_total = report.get("by_dir_total")
        if not isinstance(dirs_total, int) or dirs_total < len(by_dir):
            dirs_total = len(by_dir)
    else:
        counts: dict[str, int] = {}
        for row in unhandled_rows:
            rel = str(row.get("path") or "")
            parent = rel.rsplit("/", 1)[0] if "/" in rel else "."
            counts[parent] = counts.get(parent, 0) + 1
        dirs_total = len(counts)
        ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        by_dir = dict(ordered[:max_listed])

    unhandled_out = unhandled_rows[:max_listed]
    deferred_out = deferred_rows[:max_listed]
    truncated = (
        unhandled_total > len(unhandled_out)
        or deferred_total > len(deferred_out)
        or dirs_total > len(by_dir)
    )
    view: dict[str, Any] = {
        "ok": bool(report.get("ok", unhandled_total == 0)),
        "root": str(report.get("root") or ""),
        "owners": [str(item) for item in (report.get("owners") or [])],
        "entries_total": entries_total,
        "unhandled_total": unhandled_total,
        "deferred_total": deferred_total,
        "settled_total": settled_total,
        "unhandled": unhandled_out,
        "deferred": deferred_out,
        "by_dir": by_dir,
        "by_dir_total": dirs_total,
        "max_listed": max_listed,
        "truncated": bool(truncated),
    }
    if report.get("gate_disabled"):
        view["gate_disabled"] = True
    return view


class ScratchGateError(RuntimeError):
    """临时区未处置干净 ⇒ 拒绝完成 · The scratch is not settled yet.

    ``report`` 是 :func:`bounded_report` 压过的**有界视图**（清单在 ``unhandled``，
    最多 ``MAX_LISTED`` 条；精确总数在 ``unhandled_total``）；
    ``paths`` 是**相对工作区根**的路径列表（同样有界），方便调用方原样贴进提示。
    """

    code = CODE_SCRATCH_NOT_SETTLED

    def __init__(self, report: dict[str, Any], message: str = "") -> None:
        super().__init__(message or CODE_SCRATCH_NOT_SETTLED)
        self.report = bounded_report(report)
        self.unhandled_total = int(self.report["unhandled_total"])
        self.paths = [
            str(row.get("path") or "") for row in self.report.get("unhandled") or []
        ]

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "unhandled": self.report.get("unhandled") or [],
            "unhandled_total": self.unhandled_total,
            "owners": self.report.get("owners") or [],
            "root": self.report.get("root") or "",
            "truncated": bool(self.report.get("truncated")),
            "max_listed": int(self.report.get("max_listed") or MAX_LISTED),
        }


def gate_enabled() -> bool:
    """闸门是否启用（``workspace.scratch_gate``，缺省 **True**）."""
    try:
        from ..config_loader import load_config_value

        raw = load_config_value(KEY_SCRATCH_GATE)
    except Exception:  # pragma: no cover - 配置层不可用 ⇒ 保持默认（开）
        return True
    if raw is None:
        return True
    return bool(raw)


def scratch_owners(
    *, task_id: str = "", story_id: str = "", agent: str = ""
) -> list[str]:
    """这次完成要检查哪些 owner 目录（任务 / 需求单 / 智能体）."""
    return lifecycle.owners_for(task_id=task_id, story_id=story_id, agent=agent)


def require_settled(
    *,
    task_id: str = "",
    story_id: str = "",
    agent: str = "",
    owners: Iterable[str] | None = None,
    profile_id: str | None = None,
    base: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """断言临时区已处置干净；否则抛 :class:`ScratchGateError`.

    Returns:
        :func:`lifecycle.check` 的报告（``ok=True``）。

    Raises:
        ScratchGateError: 还有 ``unsettled`` / ``expired`` 的文件。
    """
    owner_names = (
        list(owners)
        if owners is not None
        else scratch_owners(task_id=task_id, story_id=story_id, agent=agent)
    )
    if not owner_names:
        return bounded_report(
            {
                "ok": True,
                "root": str(layout.workspace_root(profile_id, base=base)),
                "owners": [],
                "entries": [],
                "unhandled": [],
                "deferred": [],
                "settled": [],
            }
        )
    report = lifecycle.check(
        task_id=task_id,
        story_id=story_id,
        agent=agent or os.environ.get("SHEPHERD_PROFILE", ""),
        owners=owner_names,
        profile_id=profile_id,
        base=base,
    )
    if not gate_enabled():
        report = {**report, "ok": True, "gate_disabled": True}
        return bounded_report(report)
    if not report["ok"]:
        raise ScratchGateError(report, _blocked_message(report))
    return bounded_report(report)


def _blocked_message(report: dict[str, Any]) -> str:
    """拒绝文案（走 locales；路径与计数由调用方数据插值）."""
    unhandled = list(report.get("unhandled") or [])
    total = report.get("unhandled_total")
    if not isinstance(total, int) or total < len(unhandled):
        total = len(unhandled)
    listed = ", ".join(str(row.get("path") or "") for row in unhandled[:MAX_LISTED])
    more = total - MAX_LISTED
    text = LocaleManager().t(
        "workspace.scratch_gate_blocked",
        count=total,
        paths=listed,
        root=str(report.get("root") or ""),
    )
    if more > 0:
        text += " " + LocaleManager().t("workspace.scratch_gate_more", count=more)
    return text


def hint_text() -> str:
    """三种处置的调用方式（工具层与 CLI 共用一句话）."""
    return LocaleManager().t("workspace.scratch_gate_hint")
