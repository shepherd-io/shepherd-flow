"""Story 解绑 / 归档切换守卫（0.3.0 · S2f）。

设计依据：``docs/design/agent-branches.md`` §18.7 / §18.1；
真源：``docs/contracts/api-v1.yaml``（``POST /v1/stories/{storyId}/switch-request`` 与
``POST /v1/stories/{storyId}/switch-decision``）。

职责边界：

- **只判定「已解决」**：必做 Task 完成且验收通过、无未决 blocker / 审批 /
  待处理 acceptance、无同 Story 的活动子 run / 非终态分支、项目发布门禁通过。
  **判定不了按未解决**（fail safe）。
- **只解绑，不自动归档**：team 切换直接写 ``unbound_at`` 并记 ``story.unbound``；
  solo 只返回 ``{resolved, blockers, options}`` 给 UI，由人类显式决策。
- **归档≠完成**：归档沿用既有的 ``lifecycle_actions.archive_issue`` 语义，不写
  ``done``；非 ``done``/``closed`` 归档必须人类授权 + reason + 二次确认。
- **子 run / 分支无所有权**：携带子 run / 分支上下文调用 session 级解绑或归档
  一律 403 ``story_binding_owned_by_session``。``agent_branches.issue_id`` 只是
  来源引用，不拥有 binding。

本模块不建表、不改 schema。``story_session_bindings`` 优先读运行时库
（``runtime.db``，生产真源），库不存在 / 未建表时回退到 flow.db 中同名表
（老库/测试夹具形态）。
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Mapping, NoReturn

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import agent_branch_store as branch_store
from shepherd.flow import gate, gate_results

# ── 稳定错误码（与 ``flow/commands.py`` / ``api/errors.py`` 同一字面量）───────

CODE_STORY_BINDING_OWNED_BY_SESSION = "story_binding_owned_by_session"
CODE_STORY_NOT_RESOLVED = "story_not_resolved"
CODE_STORY_BINDING_NOT_FOUND = "story_binding_not_found"
CODE_CONFIRM_ARCHIVE_REQUIRED = "confirm_archive_required"
CODE_INVALID_ARGUMENT = "invalid_argument"
CODE_AGENT_RUN_NOT_FOUND = "agent_run_not_found"

# ── 选项枚举（稳定字面量）──────────────────────────────────────────────────

OPT_CONTINUE = "continue"
OPT_UNBIND_ONLY = "unbind_only"
OPT_ARCHIVE_AND_UNBIND = "archive_and_unbind"
OPT_REJECT = "reject"

OPTIONS_UNRESOLVED: tuple[str, ...] = (OPT_CONTINUE, OPT_UNBIND_ONLY)
OPTIONS_RESOLVED: tuple[str, ...] = (
    OPT_ARCHIVE_AND_UNBIND,
    OPT_REJECT,
    OPT_UNBIND_ONLY,
)
ALL_OPTIONS: tuple[str, ...] = (
    OPT_CONTINUE,
    OPT_UNBIND_ONLY,
    OPT_ARCHIVE_AND_UNBIND,
    OPT_REJECT,
)

#: 非终态分支状态（``merged`` / ``discarded`` 为终态）。
BRANCH_TERMINAL_STATES: tuple[str, ...] = ("merged", "discarded")
#: 非终态 run 状态（``succeeded`` / ``failed`` / ``cancelled`` 为终态）。
RUN_TERMINAL_STATUSES: tuple[str, ...] = ("succeeded", "failed", "cancelled")
#: 自动归档（= 已完成）的状态；其它状态提前归档需要人类授权。
DONE_STATUSES: tuple[str, ...] = ("done", "closed")


@dataclass(frozen=True)
class StorySwitchError(ValueError):
    """切换守卫领域拒绝（``code`` 稳定；``details`` 进错误信封）。"""

    code: str
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - 仅调试可读
        return f"{self.code}: {self.message or self.code}"


def _raise(code: str, message: str = "", **details: Any) -> NoReturn:
    raise StorySwitchError(code, message or code, dict(details))


def _blocker(
    code: str,
    detail: str = "",
    *,
    items: list[str] | tuple[str, ...] = (),
    refs: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "code": str(code),
        "detail": str(detail),
        "items": [str(item) for item in items],
        "refs": [str(ref) for ref in refs],
    }


# ═══════════════════════════════════════════════════════════════════════
# 绑定存储（runtime.db 优先；缺表时回退 flow.db）
# ═══════════════════════════════════════════════════════════════════════


class BindingStore:
    """``story_session_bindings`` 的读写适配器（不改表结构）。

    - 运行时库存在且已建表 ⇒ 用独立连接（``separate=True``，写事务由本对象管理）；
    - 否则若 flow.db 有同名表 ⇒ 复用调用方的 flow 连接（写事务随 flow 事务提交）；
    - 两处都没有表 ⇒ ``table_present=False``（由调用方按「绑定不存在」处理）。
    """

    def __init__(
        self,
        *,
        conn: sqlite3.Connection | None,
        separate: bool,
        issue_col: str,
        story_col: str,
        table_present: bool,
        path: str = "",
    ) -> None:
        self.conn = conn
        self.separate = separate
        self.issue_col = issue_col
        self.story_col = story_col
        self.table_present = table_present
        self.path = path
        self._begun = False
        self.changed = False

    @classmethod
    def open(
        cls, flow_conn: sqlite3.Connection, runtime_path: str | None = None
    ) -> "BindingStore":
        rt = str(runtime_path or "").strip()
        if rt and os.path.exists(rt):
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(
                    f"file:{rt}?mode=rw",
                    uri=True,
                    timeout=10.0,
                    isolation_level=None,
                )
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=10000")
                cols = guard.table_columns(conn, "story_session_bindings")
                if cols:
                    issue_col = "issue_id" if "issue_id" in cols else (
                        "story_id" if "story_id" in cols else ""
                    )
                    if issue_col:
                        return cls(
                            conn=conn,
                            separate=True,
                            issue_col=issue_col,
                            story_col="story_id" if "story_id" in cols else "issue_id",
                            table_present=True,
                            path=rt,
                        )
                conn.close()
            except sqlite3.Error:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass

        cols = guard.table_columns(flow_conn, "story_session_bindings")
        if cols:
            issue_col = "issue_id" if "issue_id" in cols else (
                "story_id" if "story_id" in cols else ""
            )
            if issue_col:
                return cls(
                    conn=flow_conn,
                    separate=False,
                    issue_col=issue_col,
                    story_col="story_id" if "story_id" in cols else "issue_id",
                    table_present=True,
                    path="",
                )
        return cls(
            conn=None,
            separate=False,
            issue_col="",
            story_col="",
            table_present=False,
        )

    # ── 读 ──────────────────────────────────────────────────────────────

    def list_bindings(self, story_id: str, session_id: str) -> list[dict[str, Any]]:
        if not self.table_present or self.conn is None:
            return []
        try:
            rows = self.conn.execute(
                f"SELECT * FROM story_session_bindings WHERE {self.issue_col} = ? "
                "AND session_id = ? ORDER BY id ASC",
                (str(story_id), str(session_id)),
            ).fetchall()
        except sqlite3.Error:
            return []
        return [dict(row) for row in rows]

    def latest_unbound_at(self, story_id: str, session_id: str) -> str:
        if not self.table_present or self.conn is None:
            return ""
        try:
            rows = self.conn.execute(
                f"SELECT unbound_at FROM story_session_bindings "
                f"WHERE {self.issue_col} = ? AND session_id = ?",
                (str(story_id), str(session_id)),
            ).fetchall()
        except sqlite3.Error:
            return ""
        values = [str(row[0] or "") for row in rows if row[0]]
        return max(values) if values else ""

    # ── 写 ──────────────────────────────────────────────────────────────

    def _begin(self) -> None:
        if not self.separate or self._begun or self.conn is None:
            return
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")
        self._begun = True

    def unbind_active(self, story_id: str, session_id: str) -> int:
        """把该 story/session 的活跃绑定统一写 ``unbound_at``（保留历史行）。"""
        if not self.table_present or self.conn is None:
            return 0
        self._begin()
        cur = self.conn.execute(
            f"UPDATE story_session_bindings "
            f"SET unbound_at = datetime('now','localtime') "
            f"WHERE {self.issue_col} = ? AND session_id = ? AND unbound_at IS NULL",
            (str(story_id), str(session_id)),
        )
        updated = int(cur.rowcount or 0)
        if updated:
            self.changed = True
        return updated

    def commit(self) -> None:
        if self.separate and self._begun and self.conn is not None:
            self.conn.commit()
            self._begun = False

    def rollback(self) -> None:
        if self.separate and self._begun and self.conn is not None:
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass
            self._begun = False

    def close(self) -> None:
        if self.separate and self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
        self.conn = None


# ═══════════════════════════════════════════════════════════════════════
# 模式 / 上下文守卫
# ═══════════════════════════════════════════════════════════════════════


def coordination_mode(conn: sqlite3.Connection, project_id: str) -> str:
    """Story 所在项目的协作模式（``solo`` / ``team``；读不出来按更保守的 solo）。"""
    pid = str(project_id or "").strip()
    if not pid:
        return "solo"
    cols = guard.table_columns(conn, "projects")
    if "operating_mode" not in cols:
        return "solo"
    try:
        row = conn.execute(
            "SELECT operating_mode FROM projects WHERE id = ?", (pid,)
        ).fetchone()
    except sqlite3.Error:
        return "solo"
    if row is None:
        return "solo"
    value = str(row[0] or "").strip().lower()
    return "team" if value == "team" else "solo"


def assert_session_level_context(
    conn: sqlite3.Connection,
    *,
    actor_run_id: str = "",
    branch_id: str = "",
) -> dict[str, Any] | None:
    """session 级解绑/归档的上下文守卫（子 run / 分支一律拒绝）。

    Returns:
        合法根 run 的行（dict）；没有给出 ``actor_run_id`` 时返回 ``None``。
    """
    br = str(branch_id or "").strip()
    if br:
        _raise(
            CODE_STORY_BINDING_OWNED_BY_SESSION,
            "分支上下文不能解绑 / 归档 session 级 Story 绑定",
            reason="branch_context",
            branch_id=br,
        )
    rid = str(actor_run_id or "").strip()
    if not rid:
        return None
    if not guard.has_table(conn, "agent_runs"):
        _raise(
            CODE_STORY_BINDING_OWNED_BY_SESSION,
            "无法核验 run 上下文（agent_runs 缺失）—— 子 run 禁止解绑 / 归档",
            reason="run_context_unverifiable",
            actor_run_id=rid,
        )
    run = branch_store.get_run(conn, rid)
    if run is None:
        _raise(CODE_AGENT_RUN_NOT_FOUND, f"run={rid} 不存在", run_id=rid)
    parent = str(run.get("parent_run_id") or "").strip()
    depth = int(run.get("depth") or 0)
    kind = str(run.get("kind") or "").strip().lower()
    run_branch = str(run.get("branch_id") or "").strip()
    if parent or depth > 0 or kind == "subagent" or run_branch:
        _raise(
            CODE_STORY_BINDING_OWNED_BY_SESSION,
            "子 run / 分支上下文不能解绑 / 归档 session 级 Story 绑定",
            reason="child_or_branch_run",
            actor_run_id=rid,
            parent_run_id=parent,
            depth=depth,
            kind=kind,
            branch_id=run_branch,
        )
    return dict(run)


# ═══════════════════════════════════════════════════════════════════════
# 「已解决」判定（fail safe：判定不了按未解决）
# ═══════════════════════════════════════════════════════════════════════


def _pending_acceptances(conn: sqlite3.Connection, story_id: str) -> list[str]:
    if not guard.has_table(conn, "acceptance_tasks"):
        return []
    dm_cols = guard.table_columns(conn, "delivery_manifests")
    clauses: list[str] = []
    params: list[str] = []
    if guard.has_table(conn, "flow_tasks") and "task_id" in dm_cols:
        clauses.append("t.issue_id = ?")
        params.append(story_id)
    if guard.has_table(conn, "agent_branches") and "branch_id" in dm_cols:
        clauses.append("b.issue_id = ?")
        params.append(story_id)
    if not clauses:
        return []
    join_branch = (
        "LEFT JOIN agent_branches b ON b.branch_id = d.branch_id"
        if "branch_id" in dm_cols and guard.has_table(conn, "agent_branches")
        else ""
    )
    sql = (
        "SELECT a.acceptance_id, a.state FROM acceptance_tasks a "
        "JOIN delivery_manifests d ON d.delivery_id = a.delivery_id "
        "LEFT JOIN flow_tasks t ON t.id = d.task_id "
        f"{join_branch} "
        "WHERE a.state IN ('open','in_review') AND (" + " OR ".join(clauses) + ")"
    )
    try:
        rows = conn.execute(sql, tuple(params)).fetchall()
    except sqlite3.Error:
        return []
    return [f"{row[0]} ({row[1]})" for row in rows]


def _active_branches(conn: sqlite3.Connection, story_id: str) -> list[dict[str, Any]]:
    if not guard.has_table(conn, "agent_branches"):
        return []
    placeholder = ",".join("?" for _ in BRANCH_TERMINAL_STATES)
    try:
        rows = conn.execute(
            f"SELECT branch_id, state FROM agent_branches "
            f"WHERE issue_id = ? AND state NOT IN ({placeholder}) ORDER BY created_at_ms ASC",
            (story_id, *BRANCH_TERMINAL_STATES),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(row) for row in rows]


def _active_runs(conn: sqlite3.Connection, story_id: str) -> list[dict[str, Any]]:
    if not guard.has_table(conn, "agent_runs"):
        return []
    placeholder = ",".join("?" for _ in RUN_TERMINAL_STATUSES)
    clauses: list[str] = []
    params: list[Any] = list(RUN_TERMINAL_STATUSES)
    if guard.has_table(conn, "agent_branches"):
        clauses.append(
            "r.branch_id IS NOT NULL AND r.branch_id IN "
            "(SELECT branch_id FROM agent_branches WHERE issue_id = ?)"
        )
        params.append(story_id)
    if guard.has_table(conn, "flow_tasks"):
        clauses.append(
            "r.source_task_id IS NOT NULL AND r.source_task_id IN "
            "(SELECT id FROM flow_tasks WHERE issue_id = ?)"
        )
        params.append(story_id)
    if not clauses:
        return []
    try:
        rows = conn.execute(
            f"SELECT r.run_id, r.status, r.branch_id, r.source_task_id FROM agent_runs r "
            f"WHERE r.status NOT IN ({placeholder}) AND (" + " OR ".join(clauses) + ")",
            tuple(params),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(row) for row in rows]


def _open_progress_blockers(conn: sqlite3.Connection, story_id: str) -> list[str]:
    """未决 blocker：每个 Task 最新一条进度日志声明 blocked（或带未清 blockers）。"""
    if not guard.has_table(conn, "flow_progress_log"):
        return []
    try:
        rows = conn.execute(
            "SELECT task_id, status, blockers, summary FROM flow_progress_log "
            "WHERE issue_id = ? ORDER BY created_at DESC, rowid DESC",
            (story_id,),
        ).fetchall()
    except sqlite3.Error:
        return []
    seen: set[str] = set()
    items: list[str] = []
    complete = {"resolved", "done", "legacy_done"}
    for row in rows:
        task_id = str(row["task_id"] or "")
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)
        status = str(row["status"] or "").strip().lower()
        blockers = str(row["blockers"] or "").strip()
        has_blockers = blockers not in ("", "[]", "null", "None")
        if status == "blocked" or (has_blockers and status not in complete):
            detail = blockers or str(row["summary"] or "")
            items.append(f"{task_id} ({status or 'blocked'}): {detail}"[:300])
    return items


def evaluate_resolved(
    conn: sqlite3.Connection,
    story_id: str,
    *,
    now_ms: int | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """判定 Story 是否「已解决」—— 返回 ``(resolved, blockers)``。

    fail safe：任何一步判定失败都追加 blocker（不吞成「没问题」）。
    """
    sid = str(story_id or "").strip()
    blockers: list[dict[str, Any]] = []
    try:
        # 1) 发布门禁口径（显式 checks ⇒ 不论项目是否开闸都求全部十项；不签 token）
        try:
            result = gate.release_gate(
                sid,
                gate.ACTION_ARCHIVE,
                conn=conn,
                checks=gate.BLOCKER_CODES,
                issue_token=False,
                now_ms=now_ms,
            )
            for blocker in result.blockers:
                blockers.append(blocker.to_dict())
            if not result.ok and not result.blockers:
                blockers.append(
                    _blocker("resolution_unknown", "发布门禁返回未通过但没有给出 blocker")
                )
        except Exception as exc:  # noqa: BLE001 - fail safe
            blockers.append(
                _blocker(
                    "gate_unavailable",
                    f"发布门禁判定失败（{type(exc).__name__}）⇒ 按未解决处理",
                    items=(str(exc)[:200],),
                )
            )

        # 2) 联调 Gate 声明反查（缺结论 / 失败 / 声明判不出来都算未解决）
        try:
            projection = gate_results.resolution_projection(conn, sid)
            missing = list(projection.get("missing_gates") or [])
            failed = list(projection.get("failed_gates") or [])
            unresolved = list(projection.get("unresolved_bindings") or [])
            if missing:
                blockers.append(
                    _blocker(
                        gate_results.CODE_INTEGRATION_GATE_REQUIRED,
                        "声明的联调 Gate 还没有结论",
                        items=[str(item.get("gate_key") or item) for item in missing],
                        refs=[
                            str(item.get("gate_key") or "")
                            for item in missing
                            if isinstance(item, Mapping)
                        ],
                    )
                )
            if failed:
                blockers.append(
                    _blocker(
                        gate_results.CODE_INTEGRATION_GATE_FAILED,
                        "最新的联调 Gate 结论为 rework",
                        items=[str(item.get("gate_key") or item) for item in failed],
                        refs=[
                            str(item.get("gate_key") or "")
                            for item in failed
                            if isinstance(item, Mapping)
                        ],
                    )
                )
            if unresolved:
                blockers.append(
                    _blocker(
                        gate_results.CODE_GATE_UNRESOLVED,
                        "绑定的 Flow 声明的 Gate 反查不出来 ⇒ 判不了",
                        items=[str(item) for item in unresolved],
                    )
                )
        except Exception as exc:  # noqa: BLE001 - fail safe
            blockers.append(
                _blocker(
                    "gate_unavailable",
                    f"联调 Gate 判定失败（{type(exc).__name__}）⇒ 按未解决处理",
                    items=(str(exc)[:200],),
                )
            )

        # 3) 待处理 acceptance
        try:
            pending_acc = _pending_acceptances(conn, sid)
        except Exception as exc:  # noqa: BLE001 - fail safe
            pending_acc = []
            blockers.append(
                _blocker(
                    "resolution_unknown",
                    f"acceptance 判定失败（{type(exc).__name__}）⇒ 按未解决处理",
                )
            )
        if pending_acc:
            blockers.append(
                _blocker(
                    "pending_acceptance",
                    "还有待处理的验收",
                    items=pending_acc,
                )
            )

        # 4) 同 Story 的非终态分支
        try:
            branches = _active_branches(conn, sid)
        except Exception as exc:  # noqa: BLE001
            branches = []
            blockers.append(
                _blocker(
                    "resolution_unknown",
                    f"分支判定失败（{type(exc).__name__}）⇒ 按未解决处理",
                )
            )
        if branches:
            blockers.append(
                _blocker(
                    "active_branch",
                    "还有与该 Story 相关的非终态分支",
                    items=[f"{row['branch_id']} ({row['state']})" for row in branches],
                    refs=[str(row["branch_id"]) for row in branches],
                )
            )

        # 5) 同 Story 的非终态子 run
        try:
            runs = _active_runs(conn, sid)
        except Exception as exc:  # noqa: BLE001
            runs = []
            blockers.append(
                _blocker(
                    "resolution_unknown",
                    f"run 判定失败（{type(exc).__name__}）⇒ 按未解决处理",
                )
            )
        if runs:
            blockers.append(
                _blocker(
                    "active_run",
                    "还有与该 Story 相关且仍在运行的子 run",
                    items=[
                        f"{row['run_id']} ({row['status']})" for row in runs
                    ],
                    refs=[str(row["run_id"]) for row in runs],
                )
            )

        # 6) 未决 blocker（最新进度日志）
        try:
            open_items = _open_progress_blockers(conn, sid)
        except Exception as exc:  # noqa: BLE001
            open_items = []
            blockers.append(
                _blocker(
                    "resolution_unknown",
                    f"blocker 判定失败（{type(exc).__name__}）⇒ 按未解决处理",
                )
            )
        if open_items:
            blockers.append(
                _blocker("open_blocker", "存在未决 blocker", items=open_items)
            )
    except Exception as exc:  # noqa: BLE001 - 外层兜底：绝不把异常当已解决
        return False, [
            _blocker(
                "resolution_unknown",
                f"已解决判定失败（{type(exc).__name__}）⇒ 按未解决处理",
            )
        ]
    return (len(blockers) == 0), blockers


def options_for(resolved: bool) -> list[str]:
    return list(OPTIONS_RESOLVED if resolved else OPTIONS_UNRESOLVED)


def default_option_for(resolved: bool) -> str:
    return OPT_REJECT if resolved else OPT_CONTINUE


__all__ = [
    "ALL_OPTIONS",
    "BindingStore",
    "CODE_AGENT_RUN_NOT_FOUND",
    "CODE_CONFIRM_ARCHIVE_REQUIRED",
    "CODE_INVALID_ARGUMENT",
    "CODE_STORY_BINDING_NOT_FOUND",
    "CODE_STORY_BINDING_OWNED_BY_SESSION",
    "CODE_STORY_NOT_RESOLVED",
    "OPTIONS_RESOLVED",
    "OPTIONS_UNRESOLVED",
    "OPT_ARCHIVE_AND_UNBIND",
    "OPT_CONTINUE",
    "OPT_REJECT",
    "OPT_UNBIND_ONLY",
    "StorySwitchError",
    "assert_session_level_context",
    "coordination_mode",
    "default_option_for",
    "evaluate_resolved",
    "options_for",
]
