"""阶段图（036 · 阶段 3）· Phase graph: edges → topological order → derived status.

为什么单独一个模块：``db.py`` 是「表 + CRUD」的落库层；阶段推导是**纯图算法**
（边集 → 拓扑序 → 状态）。混进 ``db.py`` 会让 ``refresh_phase_statuses`` 变成第二个
状态机。拆开之后：

- 本模块只吃 ``sqlite3.Connection``，**不 import db**（没有循环依赖）；
- 推导规则只写一份：写侧（``db.refresh_phase_statuses``）与读侧（``api/reads.py``）
  调用同一组函数，读模型里的 ``blocked`` 不是另抄一遍的近似值。

三条口径（与 ``docs/design/lifecycle-and-execution-flow.md`` §3.4 一致）：

1. **边有方向**：``from_phase_id`` = 前置（先做），``to_phase_id`` = 后继（等它完成）。
2. **``depends_on`` 必须无环**，且**只有它**参与初始解锁；``rework`` 允许有环、
   ``handoff`` 只是链路留痕 —— 两者都不参与解锁（返工不是「还没开始」）。
3. **阶段状态是推导的**：Task 集合 + 入边完成 + （未来的）检查点结果。
   ``awaiting_approval`` 是人审批态，**原样保留**，不参与推导。

Task 的 ``blocked`` 同样是推导态（不新增第五个状态）：依赖未满足就是 blocked。

设计参见: docs/design/flow-phase-graph.md
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from . import _sqlite_guard as guard

# ── 常量 ────────────────────────────────────────────────────────────────

EDGE_DEPENDS_ON = "depends_on"
EDGE_REWORK = "rework"
EDGE_HANDOFF = "handoff"

#: 允许落库的边类型（与 DDL 的 CHECK 一致）。
EDGE_KINDS: tuple[str, ...] = (EDGE_DEPENDS_ON, EDGE_REWORK, EDGE_HANDOFF)

#: 参与初始解锁的边类型 —— **只有** ``depends_on``。
UNLOCK_EDGE_KINDS: tuple[str, ...] = (EDGE_DEPENDS_ON,)

#: Task 视为「已完成」的状态集。
#: 🔴 036 阶段 4 起 Task 四态（``open`` / ``assigned`` / ``in_progress`` / ``resolved``）：
#:    **执行完成的正名是 ``resolved``**。``legacy_done``（迁移后的历史 ``done``）与
#:    老库里还没迁移的 ``done`` 同样算完成 —— 判定口径只有这一处，阶段推导 / 依赖
#:    判定 / 读模型的 blocked 都读它。
TASK_COMPLETE_STATES: tuple[str, ...] = ("resolved", "legacy_done", "done")

#: Task 视为「已动过」的状态集（返工重锁只锁没动过的阶段）。
_TASK_STARTED_STATES: tuple[str, ...] = ("assigned", "in_progress", "resolved", "legacy_done", "done")

#: 阶段进入审批态 —— 推导必须原样保留（B 类审批的持久态）。
_PHASE_APPROVAL_STATE = "awaiting_approval"

CODE_EDGE_INVALID = "flow_phase_edge_invalid"
CODE_EDGE_CYCLE = "flow_phase_cycle"
CODE_PHASE_NOT_FOUND = "flow_phase_not_found"


class FlowPhaseGraphError(Exception):
    """阶段图拒绝（非法边 / 成环 / 阶段不存在）。

    ``code`` 直接进命令层的错误码；``detail`` 原样并进 ``CommandResult`` 的 detail。
    """

    def __init__(self, code: str, message: str = "", **detail: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.detail = dict(detail)


# ── 边读写 ──────────────────────────────────────────────────────────────


def has_edge_table(conn: sqlite3.Connection) -> bool:
    """老库没有边表 ⇒ 调用方按 ``sequence`` 顺序模式工作（不伪造边）。"""
    try:
        return guard.has_table(conn, "flow_phase_edges")
    except sqlite3.Error:  # pragma: no cover - 连接不可用
        return False


def list_edges(
    conn: sqlite3.Connection,
    issue_id: str,
    *,
    kinds: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Issue 的全部（或指定类型的）阶段边，按写入顺序升序。"""
    if not has_edge_table(conn):
        return []
    sql = (
        "SELECT edge_id, issue_id, from_phase_id, to_phase_id, edge_kind, created_at_ms"
        " FROM flow_phase_edges WHERE issue_id = ?"
    )
    params: list[Any] = [str(issue_id)]
    if kinds:
        placeholders = ",".join("?" for _ in kinds)
        sql += f" AND edge_kind IN ({placeholders})"
        params.extend(kinds)
    sql += " ORDER BY created_at_ms, edge_id"
    return [
        {
            "edge_id": str(row["edge_id"]),
            "issue_id": str(row["issue_id"]),
            "from_phase_id": str(row["from_phase_id"]),
            "to_phase_id": str(row["to_phase_id"]),
            "edge_kind": str(row["edge_kind"]),
            "created_at_ms": int(row["created_at_ms"] or 0),
        }
        for row in conn.execute(sql, params).fetchall()
    ]


def dependency_map(conn: sqlite3.Connection, issue_id: str) -> dict[str, list[str]]:
    """``{后继 phase: [前置 phase, ...]}`` —— **只含 depends_on**。

    空 dict = 这个 Issue 没有阶段依赖图（老库 / 模板没声明依赖）⇒ 调用方走
    ``sequence`` 顺序模式。这一点是「旧库兼容」的判定口径：新表为空**不能**
    被读成「没有任何依赖 = 全部解锁」，也不能读成「全部卡死」。
    """
    out: dict[str, list[str]] = {}
    for edge in list_edges(conn, issue_id, kinds=UNLOCK_EDGE_KINDS):
        out.setdefault(edge["to_phase_id"], []).append(edge["from_phase_id"])
    return out


def _phase_of_issue(conn: sqlite3.Connection, issue_id: str, phase_id: str) -> dict[str, str] | None:
    row = conn.execute(
        "SELECT id, title FROM flow_phases WHERE issue_id = ? AND id = ?",
        (str(issue_id), str(phase_id)),
    ).fetchone()
    if row is None:
        return None
    return {"id": str(row["id"]), "title": str(row["title"] or "")}


def _reaches(
    conn: sqlite3.Connection, issue_id: str, start: str, target: str
) -> bool:
    """沿 ``depends_on`` 正向（前置 → 后继）从 ``start`` 能否走到 ``target``。"""
    seen: set[str] = set()
    stack: list[str] = [str(start)]
    while stack:
        cur = stack.pop()
        if cur == str(target):
            return True
        if cur in seen:
            continue
        seen.add(cur)
        rows = conn.execute(
            "SELECT to_phase_id FROM flow_phase_edges"
            " WHERE issue_id = ? AND edge_kind = ? AND from_phase_id = ?",
            (str(issue_id), EDGE_DEPENDS_ON, cur),
        ).fetchall()
        stack.extend(str(row[0]) for row in rows)
    return False


def would_create_cycle(
    conn: sqlite3.Connection, issue_id: str, from_phase_id: str, to_phase_id: str
) -> bool:
    """加 ``from → to``（to 依赖 from）后是否成环。

    成环 ⇔ 现在 ``from`` 已经（传递地）依赖 ``to``，即从 ``to`` 沿正向能走到 ``from``。
    """
    return _reaches(conn, issue_id, to_phase_id, from_phase_id)


def record_edge(
    conn: sqlite3.Connection,
    issue_id: str,
    from_phase_id: str,
    to_phase_id: str,
    *,
    edge_kind: str = EDGE_DEPENDS_ON,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """写一条阶段边（幂等：同四元组已存在 ⇒ 原样返回既有行）。

    Raises:
        FlowPhaseGraphError: 类型非法 / 阶段不存在 / ``depends_on`` 自环或成环。
    """
    kind = str(edge_kind or "").strip().lower()
    if kind not in EDGE_KINDS:
        raise FlowPhaseGraphError(
            CODE_EDGE_INVALID,
            f"不支持的边类型：{edge_kind}",
            allowed=list(EDGE_KINDS),
        )
    if not has_edge_table(conn):
        raise FlowPhaseGraphError(CODE_EDGE_INVALID, "当前库没有 flow_phase_edges 表")
    src = _phase_of_issue(conn, issue_id, from_phase_id)
    dst = _phase_of_issue(conn, issue_id, to_phase_id)
    if src is None or dst is None:
        missing = from_phase_id if src is None else to_phase_id
        raise FlowPhaseGraphError(
            CODE_PHASE_NOT_FOUND, f"阶段不存在或不属于该 Issue：{missing}"
        )
    existing = conn.execute(
        "SELECT edge_id, created_at_ms FROM flow_phase_edges"
        " WHERE issue_id = ? AND from_phase_id = ? AND to_phase_id = ? AND edge_kind = ?",
        (str(issue_id), str(from_phase_id), str(to_phase_id), kind),
    ).fetchone()
    if existing is not None:
        return {
            "edge_id": str(existing["edge_id"]),
            "issue_id": str(issue_id),
            "from_phase_id": str(from_phase_id),
            "to_phase_id": str(to_phase_id),
            "edge_kind": kind,
            "created_at_ms": int(existing["created_at_ms"] or 0),
        }
    if kind == EDGE_DEPENDS_ON:
        if str(from_phase_id) == str(to_phase_id):
            raise FlowPhaseGraphError(
                CODE_EDGE_CYCLE,
                "depends_on 不允许自环",
                phase_id=str(from_phase_id),
            )
        if would_create_cycle(conn, issue_id, from_phase_id, to_phase_id):
            raise FlowPhaseGraphError(
                CODE_EDGE_CYCLE,
                f"depends_on 成环：{dst['title']} ⇢ {src['title']}",
                from_phase_id=str(from_phase_id),
                to_phase_id=str(to_phase_id),
            )
    edge = {
        "edge_id": f"edge-{uuid.uuid4().hex[:12]}",
        "issue_id": str(issue_id),
        "from_phase_id": str(from_phase_id),
        "to_phase_id": str(to_phase_id),
        "edge_kind": kind,
        "created_at_ms": int(now_ms if now_ms is not None else guard.now_ms()),
    }
    conn.execute(
        "INSERT INTO flow_phase_edges"
        " (edge_id, issue_id, from_phase_id, to_phase_id, edge_kind, created_at_ms)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            edge["edge_id"],
            edge["issue_id"],
            edge["from_phase_id"],
            edge["to_phase_id"],
            edge["edge_kind"],
            edge["created_at_ms"],
        ),
    )
    return edge


def record_edges(
    conn: sqlite3.Connection,
    issue_id: str,
    edges: Iterable[tuple[str, str, str]],
    *,
    now_ms: int | None = None,
) -> list[dict[str, Any]]:
    """批量写边（``(from, to, kind)``）；同批内成环也会被逐条拦下。"""
    return [
        record_edge(conn, issue_id, src, dst, edge_kind=kind, now_ms=now_ms)
        for src, dst, kind in edges
    ]


def record_task_dependency(
    conn: sqlite3.Connection, task_id: str, depends_on: str, *, now_ms: int | None = None
) -> bool:
    """写一条任务依赖（幂等）。返回 True = 新写入，False = 已存在。"""
    if not guard.has_table(conn, "task_dependencies"):
        raise FlowPhaseGraphError(CODE_EDGE_INVALID, "当前库没有 task_dependencies 表")
    cur = conn.execute(
        "INSERT OR IGNORE INTO task_dependencies (task_id, depends_on, created_at_ms)"
        " VALUES (?, ?, ?)",
        (str(task_id), str(depends_on), int(now_ms if now_ms is not None else guard.now_ms())),
    )
    return cur.rowcount > 0


def record_task_dependencies(
    conn: sqlite3.Connection,
    task_id: str,
    depends_on: Iterable[str],
    *,
    now_ms: int | None = None,
) -> list[str]:
    """批量写任务依赖；返回**真正新增**的依赖 id。"""
    added: list[str] = []
    for dep in depends_on:
        if str(dep) == str(task_id):
            continue
        if record_task_dependency(conn, task_id, str(dep), now_ms=now_ms):
            added.append(str(dep))
    return added


# ── 拓扑序与状态推导 ────────────────────────────────────────────────────


def topological_order(
    phase_ids: Sequence[str], deps: Mapping[str, Sequence[str]]
) -> list[str]:
    """按 ``depends_on`` 出拓扑序；同层保持原 ``sequence`` 顺序。

    ``depends_on`` 已被写侧保证无环；若真出现环（历史脏数据），**不抛**：
    剩余节点按原顺序追加（推导退化为尽力而为，读面不至于整页报错）。
    """
    ids = [str(pid) for pid in phase_ids]
    rank = {pid: index for index, pid in enumerate(ids)}
    children: dict[str, list[str]] = {pid: [] for pid in ids}
    indegree: dict[str, int] = {pid: 0 for pid in ids}
    for pid in ids:
        for src in deps.get(pid, ()):
            if src in children:
                children[src].append(pid)
                indegree[pid] += 1
    ready = sorted((pid for pid in ids if indegree[pid] == 0), key=lambda p: rank[p])
    out: list[str] = []
    while ready:
        cur = ready.pop(0)
        out.append(cur)
        for child in children[cur]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
        ready.sort(key=lambda p: rank[p])
    if len(out) < len(ids):
        emitted = set(out)
        out.extend(pid for pid in ids if pid not in emitted)
    return out


def _phase_rows(conn: sqlite3.Connection, issue_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT id, title, sequence, status FROM flow_phases"
            " WHERE issue_id = ? ORDER BY sequence, id",
            (str(issue_id),),
        ).fetchall()
    )


def task_statuses(conn: sqlite3.Connection, phase_id: str) -> list[str]:
    return [
        str(row["status"] or "")
        for row in conn.execute(
            "SELECT status FROM flow_tasks WHERE phase_id = ?", (str(phase_id),)
        ).fetchall()
    ]


def _derive_one(
    status: str,
    tasks: Sequence[str],
    *,
    in_edges: Sequence[str],
    deps_met: bool,
) -> str:
    """单个阶段的应然状态（纯函数，未落库）。"""
    if not tasks:
        return status  # 没有任务的阶段不推导（与旧行为一致）
    all_done = all(s in TASK_COMPLETE_STATES for s in tasks)
    any_started = any(s in _TASK_STARTED_STATES for s in tasks)
    any_running = any(s == "in_progress" for s in tasks)
    if all_done:
        return "done"
    if not deps_met:
        # 依赖未满足：动过的阶段不能重锁（工作已经发生）；没动过的回到锁定态。
        return "in_progress" if any_started else "open"
    if any_running or in_edges:
        return "in_progress"
    if status == "done":
        # 任务被返工重开（返回 open）⇒ 阶段不能还是 done。
        return "in_progress"
    return status


def derived_statuses(conn: sqlite3.Connection, issue_id: str) -> dict[str, str]:
    """按阶段图推导每个阶段的**应然**状态（不写库）。

    没有 ``depends_on`` 边 ⇒ 走 ``sequence`` 顺序模式（旧库兼容，行为与
    036 之前逐字一致）。
    """
    phases = _phase_rows(conn, issue_id)
    if not phases:
        return {}
    ids = [str(p["id"]) for p in phases]
    current = {str(p["id"]): str(p["status"] or "") for p in phases}
    deps = dependency_map(conn, issue_id)
    if not deps:
        return _derived_statuses_sequence(conn, ids, current)
    for pid in topological_order(ids, deps):
        status = current[pid]
        if status == _PHASE_APPROVAL_STATE:
            continue  # 审批态：原样保留（既不当完成，也不解锁下游）
        in_edges = deps.get(pid, ())
        deps_met = all(current.get(src) == "done" for src in in_edges)
        current[pid] = _derive_one(
            status,
            task_statuses(conn, pid),
            in_edges=in_edges,
            deps_met=deps_met,
        )
    return current


def _derived_statuses_sequence(
    conn: sqlite3.Connection, ids: Sequence[str], current: dict[str, str]
) -> dict[str, str]:
    """旧行为：按 ``sequence`` 逐个推导，前一阶段完成就解锁 ``i+1``。"""
    for index, pid in enumerate(ids):
        if current.get(pid) == _PHASE_APPROVAL_STATE:
            continue
        tasks = task_statuses(conn, pid)
        if not tasks:
            continue
        if all(s in TASK_COMPLETE_STATES for s in tasks):
            current[pid] = "done"
            if index + 1 < len(ids):
                nxt = ids[index + 1]
                if current.get(nxt) == "open":
                    current[nxt] = "in_progress"
        elif any(s == "in_progress" for s in tasks):
            current[pid] = "in_progress"
    return current


def sync_phase_statuses(conn: sqlite3.Connection, issue_id: str) -> list[dict[str, Any]]:
    """把推导结果落库（只写**真的变了**的行），返回变更清单。"""
    before = {
        str(row["id"]): str(row["status"] or "")
        for row in _phase_rows(conn, issue_id)
    }
    after = derived_statuses(conn, issue_id)
    changes: list[dict[str, Any]] = []
    for pid, new in after.items():
        old = before.get(pid, "")
        if new == old:
            continue
        conn.execute(
            "UPDATE flow_phases SET status = ? WHERE id = ?", (new, pid)
        )
        changes.append({"phase_id": pid, "from": old, "to": new})
    return changes


# ── 派生态（读面用：blocked 是算出来的，不是存出来的）──────────────────


def phase_blockers(
    statuses: Mapping[str, str], deps: Mapping[str, Sequence[str]]
) -> dict[str, list[str]]:
    """``{phase: [未完成的前置 phase, ...]}`` —— 非空 = 这个阶段被依赖挡着。"""
    out: dict[str, list[str]] = {}
    for pid, sources in deps.items():
        if statuses.get(pid) == "done":
            continue
        unmet = [str(src) for src in sources if statuses.get(str(src)) != "done"]
        if unmet:
            out[str(pid)] = unmet
    return out


def task_blockers(
    statuses: Mapping[str, str], deps: Mapping[str, Sequence[str]]
) -> dict[str, list[str]]:
    """``{task: [未完成的前置 task, ...]}`` —— 非空 = 这个任务 blocked。"""
    out: dict[str, list[str]] = {}
    for task_id, sources in deps.items():
        unmet = [
            str(src)
            for src in sources
            if statuses.get(str(src)) not in TASK_COMPLETE_STATES
        ]
        if unmet:
            out[str(task_id)] = unmet
    return out


def unmet_task_dependencies(
    conn: sqlite3.Connection, task_id: str
) -> list[str]:
    """单个任务当前未满足的依赖（``claim`` 用它判断 blocked）。"""
    if not guard.has_table(conn, "task_dependencies"):
        return []
    try:
        rows = conn.execute(
            "SELECT d.depends_on, t.status FROM task_dependencies d"
            " LEFT JOIN flow_tasks t ON t.id = d.depends_on WHERE d.task_id = ?",
            (str(task_id),),
        ).fetchall()
    except sqlite3.Error:  # pragma: no cover - 脏库
        return []
    return [
        str(row["depends_on"])
        for row in rows
        if str(row["status"] or "") not in TASK_COMPLETE_STATES
    ]


# ── 返工（rework_to 写入路径 · 阶段 4 的 Gate 复用它）──────────────────


def _phase_of_target(conn: sqlite3.Connection, issue_id: str, target: str) -> str | None:
    """``target`` 是 phase id 或 task id ⇒ 返回它所属的 phase id。"""
    row = conn.execute(
        "SELECT id FROM flow_phases WHERE issue_id = ? AND id = ?",
        (str(issue_id), str(target)),
    ).fetchone()
    if row is not None:
        return str(row["id"])
    row = conn.execute(
        "SELECT phase_id FROM flow_tasks WHERE issue_id = ? AND id = ?",
        (str(issue_id), str(target)),
    ).fetchone()
    return str(row["phase_id"]) if row is not None else None


def reopen_task(conn: sqlite3.Connection, task_id: str) -> bool:
    """把任务打回 ``open``（返工最小动作）。返回 True = 真有变化。"""
    cur = conn.execute(
        "UPDATE flow_tasks SET status = 'open', completed_at = NULL WHERE id = ?"
        " AND status != 'open'",
        (str(task_id),),
    )
    return cur.rowcount > 0


def reopen_phase(conn: sqlite3.Connection, phase_id: str) -> list[str]:
    """整段返工：该阶段里已完成的任务全部打回 ``open``；阶段回到 ``in_progress``。

    Returns:
        被打回的任务 id 列表。
    """
    reopened: list[str] = []
    rows = conn.execute(
        "SELECT id, status FROM flow_tasks WHERE phase_id = ?", (str(phase_id),)
    ).fetchall()
    for row in rows:
        if str(row["status"] or "") in TASK_COMPLETE_STATES and reopen_task(
            conn, str(row["id"])
        ):
            reopened.append(str(row["id"]))
    conn.execute(
        "UPDATE flow_phases SET status = 'in_progress' WHERE id = ?", (str(phase_id),)
    )
    return reopened


def apply_rework(
    conn: sqlite3.Connection,
    issue_id: str,
    targets: Iterable[str],
    *,
    source_phase_id: str = "",
    now_ms: int | None = None,
) -> dict[str, Any]:
    """返工（``rework_to`` 的写入口）：只重开目标任务 + 让下游重新阻塞。

    🔴 **不改 Issue 状态**：返工是执行层的事（设计 §3.5），Issue 仍停在
    ``in_progress``，什么时候进 ``resolved`` / ``done`` 由生命周期管。

    ``targets`` 可以是 task id（只重开这一个任务）或 phase id（重开该阶段里
    已完成的任务）。``source_phase_id`` 非空时写一条 ``rework`` 边 ——
    ``from = 返工目标（先改）``，``to = 返工发起处（改完再验收）``，
    方向与 ``depends_on`` 的「前置 → 后继」一致；``rework`` 边允许成环，
    且**不参与初始解锁**。

    Returns:
        ``{"reopened_tasks", "rework_edges", "phase_changes"}``。
    """
    reopened: list[str] = []
    edges: list[dict[str, Any]] = []
    for raw in targets:
        target = str(raw or "").strip()
        if not target:
            continue
        phase_id = _phase_of_target(conn, issue_id, target)
        if phase_id is None:
            raise FlowPhaseGraphError(
                CODE_PHASE_NOT_FOUND, f"返工目标不存在：{target}"
            )
        is_task = conn.execute(
            "SELECT 1 FROM flow_tasks WHERE phase_id = ? AND id = ?",
            (phase_id, target),
        ).fetchone() is not None
        if is_task:
            if reopen_task(conn, target):
                reopened.append(target)
            conn.execute(
                "UPDATE flow_phases SET status = 'in_progress' WHERE id = ?",
                (phase_id,),
            )
        else:
            reopened.extend(reopen_phase(conn, phase_id))
        if source_phase_id and str(source_phase_id) != phase_id:
            edges.append(
                record_edge(
                    conn,
                    issue_id,
                    phase_id,
                    source_phase_id,
                    edge_kind=EDGE_REWORK,
                    now_ms=now_ms,
                )
            )
    changes = sync_phase_statuses(conn, issue_id)
    return {
        "reopened_tasks": reopened,
        "rework_edges": edges,
        "phase_changes": changes,
    }
