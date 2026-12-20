"""联调验收 Gate 结论 · Integration gate results.

「执行完成」（Task ``resolved``）与「最终完成确认」分开：多个 Task / 角色的产出
能否协同由 Flow 的联调 Gate 判 ``pass`` / ``rework``，Issue 收口另属生命周期。

硬口径：账本只追加（同一 ``binding_id + gate_key`` 取最新）；返工只动执行层；
无 Gate 空真放行；Gate 声明只认**绑定时刻的快照**，读不出来即 fail closed。
依据: docs/design/work-item-status-and-roles.md §8.4
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from . import _sqlite_guard as guard
from . import phase_graph
from . import task_lifecycle

# ── 常量 ────────────────────────────────────────────────────────────────

DECISION_PASS = "pass"
DECISION_REWORK = "rework"
DECISIONS: tuple[str, ...] = (DECISION_PASS, DECISION_REWORK)

#: 参与「进 resolved」守卫的 Gate 类型；``review`` 只是普通检查点，不算联调门禁。
GATE_KIND_INTEGRATION = "integration_acceptance"
GATE_KIND_REVIEW = "review"
GATE_KINDS: tuple[str, ...] = (GATE_KIND_INTEGRATION, GATE_KIND_REVIEW)

#: 读模型里的 Gate 形态标记。
GATE_MODE_NONE = "none"          # 该 Flow 没有声明联调 Gate（空真放行）
GATE_MODE_REQUIRED = "required"  # 至少一个联调 Gate 必须 pass

#: 声明解析状态里只有 ``ok`` 参与判断。
DECL_SOURCE_SNAPSHOT = "snapshot"   # 绑定时刻落库的声明快照
DECL_SOURCE_DIGEST = "digest"       # 无快照的老行：按绑定时摘要反查磁盘模板
DECL_SOURCE_NONE = "none"
#: 绑定行没有版本事实（历史 legacy 行）：不读今天的模板，也不冒充「无 Gate」。
DECL_STATUS_UNVERSIONED = "unversioned"

CODE_NOT_INTEGRATOR = "not_integrator"
CODE_REWORK_TARGET_REQUIRED = "rework_target_required"
#: 进 ``resolved`` 守卫：还有 Task 没到完成态（去盯执行，不是去验收）
CODE_TASKS_NOT_RESOLVED = "tasks_not_resolved"
#: 0.4.0 · #284：存在 ``refused`` 的 Task（拒绝做 / 与设计冲突）⇒ 阻塞 Issue resolve。
CODE_TASKS_REFUSED = "tasks_refused"
#: 0.4.0 · #284：所有 Task 都是 ``cancelled``（需求不要了 / 范围移除）⇒ 不允许
#: 自动 resolve 成成功，须显式关闭 / 拒绝 Issue 或补新 Task。
CODE_TASKS_ALL_CANCELLED = "tasks_all_cancelled"
CODE_INTEGRATION_GATE_REQUIRED = "integration_gate_required"
CODE_INTEGRATION_GATE_FAILED = "integration_gate_failed"
#: 进 ``resolved`` 守卫：绑定时的 Gate 声明反查不出来 ⇒ 判不了，不放行
CODE_GATE_UNRESOLVED = "flow_binding_unresolved"
CODE_GATE_BINDING_NOT_FOUND = "flow_binding_not_found"
CODE_GATE_INVALID = "flow_gate_invalid"


class GateDecisionError(Exception):
    """Gate 判定拒绝（命令层按 ``code`` 翻成业务错误码，不按 message 匹配）。"""

    def __init__(self, code: str, message: str = "", **detail: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.detail = dict(detail)


# ── 表是否存在（旧库兼容）──────────────────────────────────────────────

def has_gate_table(conn: sqlite3.Connection) -> bool:
    """老库没有结论表 ⇒ 调用方按「该 Flow 无 Gate」处理（不猜、不伪造）。"""
    try:
        return guard.has_table(conn, "flow_gate_results")
    except sqlite3.Error:  # pragma: no cover - 连接不可用
        return False


# ── 读：绑定 / 历史 / 最新结论 ──────────────────────────────────────────

def _binding_row(conn: sqlite3.Connection, issue_id: str, binding_id: int) -> dict[str, Any] | None:
    try:
        row = conn.execute(
            "SELECT id, issue_id, flow, binding_role, scope_kind, scope_id, state"
            " FROM issue_flow_bindings WHERE id = ?",
            (int(binding_id),),
        ).fetchone()
    except (sqlite3.Error, ValueError, TypeError):
        return None
    if row is None or str(row["issue_id"] or "") != str(issue_id):
        return None
    return {
        "binding_id": int(row["id"]),
        "issue_id": str(row["issue_id"]),
        "flow": str(row["flow"] or ""),
        "binding_role": str(row["binding_role"] or ""),
        "scope_kind": str(row["scope_kind"] or ""),
        "scope_id": str(row["scope_id"] or ""),
        "state": str(row["state"] or ""),
    }


def get_binding(conn: sqlite3.Connection, issue_id: str, binding_id: int) -> dict[str, Any]:
    """取一条绑定；不属于该 Issue ⇒ :class:`GateDecisionError`（``flow_binding_not_found``）。"""
    row = _binding_row(conn, issue_id, binding_id)
    if row is None:
        raise GateDecisionError(
            CODE_GATE_BINDING_NOT_FOUND,
            f"绑定不存在或不属于该 Issue：binding={binding_id}",
            issue_id=str(issue_id),
            binding_id=binding_id,
        )
    return row


def list_decisions(conn: sqlite3.Connection, issue_id: str) -> list[dict[str, Any]]:
    """Issue 的全部 Gate 结论，按写入顺序升序（历史原样，不覆盖）。"""
    if not has_gate_table(conn):
        return []
    rows = conn.execute(
        "SELECT gate_result_id, issue_id, binding_id, phase_id, gate_key, gate_kind,"
        " decision, decided_by, reason, evidence_json, rework_targets_json, created_at_ms"
        " FROM flow_gate_results WHERE issue_id = ? ORDER BY created_at_ms, rowid",
        (str(issue_id),),
    ).fetchall()
    return [
        {
            "gate_result_id": str(row["gate_result_id"]),
            "issue_id": str(row["issue_id"]),
            "binding_id": int(row["binding_id"]),
            "phase_id": str(row["phase_id"] or ""),
            "gate_key": str(row["gate_key"]),
            "gate_kind": str(row["gate_kind"] or GATE_KIND_INTEGRATION),
            "decision": str(row["decision"]),
            "decided_by": str(row["decided_by"] or ""),
            "reason": str(row["reason"] or ""),
            "evidence": guard.loads(row["evidence_json"], {}) or {},
            "rework_targets": guard.loads(row["rework_targets_json"], []) or [],
            "created_at_ms": int(row["created_at_ms"] or 0),
        }
        for row in rows
    ]


def latest_decisions(conn: sqlite3.Connection, issue_id: str) -> dict[tuple[int, str], dict[str, Any]]:
    """``{(binding_id, gate_key): 最新一条结论}`` —— 历史行不会被覆盖，只被「更新」读出。"""
    latest: dict[tuple[int, str], dict[str, Any]] = {}
    for item in list_decisions(conn, issue_id):
        latest[(int(item["binding_id"]), str(item["gate_key"]))] = item
    return latest


def latest_decision(
    conn: sqlite3.Connection, issue_id: str, binding_id: int, gate_key: str
) -> dict[str, Any] | None:
    return latest_decisions(conn, issue_id).get((int(binding_id), str(gate_key)))


# ── 写：只追加一条结论 ──────────────────────────────────────────────────

def record_decision(
    conn: sqlite3.Connection,
    *,
    issue_id: str,
    binding_id: int,
    gate_key: str,
    decision: str,
    decided_by: str = "",
    gate_kind: str = GATE_KIND_INTEGRATION,
    phase_id: str = "",
    reason: str = "",
    evidence: Mapping[str, Any] | None = None,
    rework_targets: Iterable[str] | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """追加一条 Gate 结论（**只 INSERT**）。

    Raises:
        GateDecisionError: 参数非法 / 缺返工目标 / 没有结论表。
    """
    if not has_gate_table(conn):
        raise GateDecisionError(CODE_GATE_INVALID, "当前库没有 flow_gate_results 表")
    key = str(gate_key or "").strip()
    if not key:
        raise GateDecisionError(CODE_GATE_INVALID, "gate_key 必填")
    decision_v = str(decision or "").strip().lower()
    if decision_v not in DECISIONS:
        raise GateDecisionError(
            CODE_GATE_INVALID, f"decision 必须是 {'/'.join(DECISIONS)}", decision=decision_v
        )
    kind = str(gate_kind or "").strip().lower() or GATE_KIND_INTEGRATION
    if kind not in GATE_KINDS:
        raise GateDecisionError(
            CODE_GATE_INVALID, f"gate_kind 必须是 {'/'.join(GATE_KINDS)}", gate_kind=kind
        )
    targets = [str(item).strip() for item in (rework_targets or []) if str(item).strip()]
    if decision_v == DECISION_REWORK and not targets:
        raise GateDecisionError(
            CODE_REWORK_TARGET_REQUIRED,
            "rework 必须带返工目标（任务或阶段 id）",
            gate_key=key,
        )
    if decision_v == DECISION_REWORK:
        unknown = _unknown_targets(conn, str(issue_id), targets)
        if unknown:
            # 目标不存在 = 参数问题（400），不是「找不到 Issue」（404）：路径里的 Issue 在。
            raise GateDecisionError(
                CODE_GATE_INVALID,
                f"返工目标不存在：{', '.join(unknown)}",
                rework_targets=unknown,
            )
    item = {
        "gate_result_id": f"gate-{uuid.uuid4().hex[:12]}",
        "issue_id": str(issue_id),
        "binding_id": int(binding_id),
        "phase_id": str(phase_id or ""),
        "gate_key": key,
        "gate_kind": kind,
        "decision": decision_v,
        "decided_by": str(decided_by or ""),
        "reason": str(reason or ""),
        "evidence": dict(evidence or {}),
        "rework_targets": targets if decision_v == DECISION_REWORK else [],
        "created_at_ms": int(now_ms if now_ms is not None else guard.now_ms()),
    }
    conn.execute(
        "INSERT INTO flow_gate_results"
        " (gate_result_id, issue_id, binding_id, phase_id, gate_key, gate_kind,"
        "  decision, decided_by, reason, evidence_json, rework_targets_json, created_at_ms)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            item["gate_result_id"],
            item["issue_id"],
            item["binding_id"],
            item["phase_id"],
            item["gate_key"],
            item["gate_kind"],
            item["decision"],
            item["decided_by"],
            item["reason"],
            guard.dumps(item["evidence"]),
            guard.dumps(item["rework_targets"]),
            item["created_at_ms"],
        ),
    )
    return item


# ── 必需 Gate 汇总（声明 + 已判）────────────────────────────────────────


def _unknown_targets(conn: sqlite3.Connection, issue_id: str, targets: Iterable[str]) -> list[str]:
    """返工目标必须属于这个 Issue（Task 或 Phase 都在范围内）。

    跨 Issue 的 id 一律当不存在：返工是「把这张单的某步打回」，不是跨单改状态。
    """
    wanted = {str(item).strip() for item in targets if str(item).strip()}
    if not wanted:
        return []
    known: set[str] = set()
    for table in ("flow_tasks", "flow_phases"):
        try:
            rows = conn.execute(
                f"SELECT id FROM {table} WHERE issue_id = ?", (issue_id,)
            ).fetchall()
        except sqlite3.DatabaseError:
            continue
        known.update(str(row[0]) for row in rows)
    return [target for target in targets if str(target).strip() not in known]


def _row_value(row: Any, name: str, default: Any = "") -> Any:
    """按列名取值；老库没有该列 ⇒ 默认值（不报 ``IndexError``）。"""
    try:
        keys = row.keys()
    except AttributeError:
        return default
    return row[name] if name in keys else default


def _normalize_declared_gates(raw: Iterable[Any] | None) -> list[dict[str, Any]]:
    """快照 / 模板里的声明 ⇒ 规范形态（缺 key 的条目丢弃，不猜）。"""
    out: list[dict[str, Any]] = []
    for item in raw or []:
        if not isinstance(item, Mapping):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        kind = str(item.get("gate_kind") or GATE_KIND_INTEGRATION)
        out.append(
            {
                "key": key,
                "gate_kind": kind if kind in GATE_KINDS else GATE_KIND_INTEGRATION,
                "phase": str(item.get("phase") or ""),
            }
        )
    return out


def _binding_declaration(row: Any) -> dict[str, Any]:
    """一条绑定的声明：快照优先，无快照老行按摘要反查；非 ok/unversioned ⇒ fail closed。"""
    from . import templates

    flow = str(_row_value(row, "flow") or "")
    version = str(_row_value(row, "flow_version") or "")
    digest = str(_row_value(row, "flow_digest") or "")
    raw = _row_value(row, "flow_gates_json", "") or ""
    decl: dict[str, Any] = {
        "binding_id": int(row["id"]),
        "flow": flow,
        "version": version,
        "digest": digest,
        "state": str(_row_value(row, "state") or ""),
        "origin": str(_row_value(row, "origin") or ""),
        "source": DECL_SOURCE_NONE,
        "status": templates.GATES_STATUS_OK,
        "gates": [],
    }
    if raw:
        payload = guard.loads(raw, None)
        decl["source"] = DECL_SOURCE_SNAPSHOT
        if isinstance(payload, dict):
            status = str(payload.get("status") or "")
            if status == templates.GATES_STATUS_OK:
                decl["gates"] = _normalize_declared_gates(payload.get("gates"))
                return decl
            if status:
                decl["status"] = status
                return decl
        # 坏 JSON / 没有 status ⇒ 判不了（不猜）
        decl["status"] = templates.GATES_STATUS_UNPARSABLE
        return decl

    if not version and not digest:
        # 老行没有版本事实：不读今天的模板回填历史，也不静默算成「无 Gate」
        decl["status"] = DECL_STATUS_UNVERSIONED
        return decl
    evn = templates.resolve_template_gates_at(flow, digest)
    decl["source"] = DECL_SOURCE_DIGEST
    decl["status"] = str(evn.get("status") or templates.GATES_STATUS_UNPARSABLE)
    decl["gates"] = _normalize_declared_gates(evn.get("gates"))
    return decl


def required_gates(conn: sqlite3.Connection, issue_id: str) -> dict[str, Any]:
    """该 Issue 的 Gate 全景（绑定声明 + 最新结论）。

    Returns:
        ``{"gate_mode", "gates", "missing", "failed", "passed", "bindings",
        "unresolved", "unversioned"}``。``gate_mode='none'`` = 没有联调 Gate（空真）；
        ``unresolved`` 非空 = 声明判不出来，调用方必须 fail closed。
    """
    summary: dict[str, Any] = {
        "gate_mode": GATE_MODE_NONE,
        "gates": [],
        "missing": [],
        "failed": [],
        "passed": [],
        "bindings": [],
        "unresolved": [],
        "unversioned": [],
    }
    if not has_gate_table(conn):
        return summary

    latest = latest_decisions(conn, issue_id)
    try:
        bindings = conn.execute(
            "SELECT * FROM issue_flow_bindings WHERE issue_id = ? ORDER BY id",
            (str(issue_id),),
        ).fetchall()
    except sqlite3.Error:  # pragma: no cover - 旧库没有绑定表
        bindings = []

    # 只有 active 绑定参与；已停用的历史结论不参与当前判断
    declarations = [
        _binding_declaration(row)
        for row in bindings
        if str(_row_value(row, "state") or "") == "active"
    ]
    summary["bindings"] = declarations

    merged: dict[tuple[int, str], dict[str, Any]] = {}
    active_ids = {int(decl["binding_id"]) for decl in declarations}
    for decl in declarations:
        binding_id = int(decl["binding_id"])
        if decl["status"] == DECL_STATUS_UNVERSIONED:
            summary["unversioned"].append(
                {"binding_id": binding_id, "flow": decl["flow"], "origin": decl["origin"]}
            )
            continue
        if decl["status"] != "ok":
            summary["unresolved"].append(
                {
                    "binding_id": binding_id,
                    "flow": decl["flow"],
                    "version": decl["version"],
                    "digest": decl["digest"],
                    "source": decl["source"],
                    "reason": decl["status"],
                }
            )
            continue
        for declared in decl["gates"]:
            merged[(binding_id, declared["key"])] = {
                "binding_id": binding_id,
                "gate_key": declared["key"],
                "gate_kind": declared["gate_kind"],
                "declared": True,
                "phase_id": declared["phase"],
                "latest": latest.get((binding_id, declared["key"])),
            }
    for (binding_id, key), item in latest.items():
        if binding_id not in active_ids:
            continue  # 已停用绑定的历史结论不参与当前判断
        slot = merged.get((binding_id, key))
        if slot is None:
            merged[(binding_id, key)] = {
                "binding_id": binding_id,
                "gate_key": key,
                "gate_kind": str(item["gate_kind"] or GATE_KIND_INTEGRATION),
                "declared": False,
                "phase_id": str(item["phase_id"] or ""),
                "latest": item,
            }
        else:
            slot["latest"] = item

    gates: list[dict[str, Any]] = []
    for (binding_id, key), slot in sorted(merged.items(), key=lambda pair: (pair[0][0], pair[0][1])):
        if str(slot["gate_kind"]) != GATE_KIND_INTEGRATION:
            continue  # 普通评审检查点：留痕但不挡 resolved
        latest_item = slot["latest"]
        decision = str(latest_item["decision"]) if latest_item else ""
        gates.append(
            {
                "binding_id": binding_id,
                "gate_key": key,
                "gate_kind": GATE_KIND_INTEGRATION,
                "declared": bool(slot["declared"]),
                "phase_id": str(slot["phase_id"] or ""),
                "decision": decision or None,
                "decided_by": str(latest_item["decided_by"]) if latest_item else "",
                "decided_at_ms": int(latest_item["created_at_ms"]) if latest_item else 0,
                "rework_targets": list(latest_item["rework_targets"]) if latest_item else [],
            }
        )
    summary["gates"] = gates
    if gates:
        summary["gate_mode"] = GATE_MODE_REQUIRED
        for gate in gates:
            if gate["decision"] == DECISION_PASS:
                summary["passed"].append(gate["gate_key"])
            elif gate["decision"] == DECISION_REWORK:
                summary["failed"].append(gate["gate_key"])
            else:
                summary["missing"].append(gate["gate_key"])
    return summary


# ── 守卫：进 ``resolved`` 的两条必要条件 ────────────────────────────────

def _task_status_rows(conn: sqlite3.Connection, issue_id: str) -> list[sqlite3.Row]:
    """该 Issue 的 Task 清单（id / status，按 id 稳定排序；只读）。"""
    return conn.execute(
        "SELECT id, status FROM flow_tasks WHERE issue_id = ? ORDER BY id",
        (str(issue_id),),
    ).fetchall()


def _task_ids_with_status(rows: list[sqlite3.Row], status: str) -> list[str]:
    return [str(row["id"]) for row in rows if str(row["status"] or "") == status]


def pending_tasks(conn: sqlite3.Connection, issue_id: str) -> list[str]:
    """尚未完成（``resolved`` / 历史 ``legacy_done`` / 老 ``done``）的 Task id。

    0.4.0 · #284 口径：
    - ``cancelled`` **不算未完成**（需求不要了 / 范围移除）⇒ 不进本清单；
    - ``refused`` **算未完成**（拒绝做 ≠ 做完）⇒ 进本清单、阻塞 resolve。
    """
    rows = _task_status_rows(conn, issue_id)
    return [
        str(row["id"])
        for row in rows
        if str(row["status"] or "") not in phase_graph.TASK_COMPLETE_STATES
        and str(row["status"] or "") not in task_lifecycle.TASK_PENDING_EXCLUDED
    ]


def refused_tasks(conn: sqlite3.Connection, issue_id: str) -> list[str]:
    """``refused`` 的 Task id（阻塞 resolve；需改范围 / 替换任务 / 拒绝 Issue）。"""
    return _task_ids_with_status(
        _task_status_rows(conn, issue_id), task_lifecycle.TASK_STATUS_REFUSED
    )


def cancelled_tasks(conn: sqlite3.Connection, issue_id: str) -> list[str]:
    """``cancelled`` 的 Task id（不进 pending，但不改变「Task 覆盖」的事实）。"""
    return _task_ids_with_status(
        _task_status_rows(conn, issue_id), task_lifecycle.TASK_STATUS_CANCELLED
    )


def all_tasks_cancelled(conn: sqlite3.Connection, issue_id: str) -> bool:
    """是否「有 Task 且**全部**都是 ``cancelled``」—— 此时不允许自动 resolve 成成功。

    零 Task 的存量 Issue 不受这条影响（保持既有「无 Task ⇒ 空真放行」的 legacy 口径）。
    """
    rows = _task_status_rows(conn, issue_id)
    if not rows:
        return False
    return all(
        str(row["status"] or "") == task_lifecycle.TASK_STATUS_CANCELLED for row in rows
    )


def require_resolution_ready(conn: sqlite3.Connection, issue_id: str) -> dict[str, Any]:
    """``in_progress -> resolved`` 守卫：Task 全部完成 + 必需联调 Gate 全 ``pass``。

    Raises:
        GateDecisionError: ``tasks_not_resolved``（还有 Task 没到 ``resolved``）/
            ``tasks_refused``（有 Task 被拒绝，需改范围或拒绝 Issue）/
            ``tasks_all_cancelled``（所有 Task 都被取消，不能算成功）/
            ``integration_gate_required``（有 Gate 没结论）/
            ``integration_gate_failed``（最新结论是 rework）。
    """
    refused = refused_tasks(conn, issue_id)
    if refused:
        raise GateDecisionError(
            CODE_TASKS_REFUSED,
            f"{len(refused)} 个 Task 被拒绝（refused）：需改范围、替换任务或拒绝 Issue",
            issue_id=str(issue_id),
            refused_tasks=refused,
        )
    pending = pending_tasks(conn, issue_id)
    if pending:
        raise GateDecisionError(
            CODE_TASKS_NOT_RESOLVED,
            f"{len(pending)} 个 Task 还没完成",
            issue_id=str(issue_id),
            pending_tasks=pending,
        )
    if all_tasks_cancelled(conn, issue_id):
        raise GateDecisionError(
            CODE_TASKS_ALL_CANCELLED,
            "该 Issue 的 Task 全部被取消（cancelled）：不能算成功，需显式关闭 / 拒绝或补新 Task",
            issue_id=str(issue_id),
            cancelled_tasks=cancelled_tasks(conn, issue_id),
        )
    summary = required_gates(conn, issue_id)
    if summary["unresolved"]:
        detail = ", ".join(
            f"binding#{item['binding_id']}={item['flow']} ({item['reason']})"
            for item in summary["unresolved"]
        )
        raise GateDecisionError(
            CODE_GATE_UNRESOLVED,
            "绑定时的 Gate 声明判不出来（模板缺失 / 解析失败 / 版本不可反查）：" + detail,
            issue_id=str(issue_id),
            bindings=summary["unresolved"],
        )
    if summary["missing"]:
        raise GateDecisionError(
            CODE_INTEGRATION_GATE_REQUIRED,
            "联调 Gate 还没有结论：" + ", ".join(summary["missing"]),
            issue_id=str(issue_id),
            gates=summary["missing"],
            gate_mode=summary["gate_mode"],
        )
    if summary["failed"]:
        raise GateDecisionError(
            CODE_INTEGRATION_GATE_FAILED,
            "联调 Gate 未通过：" + ", ".join(summary["failed"]),
            issue_id=str(issue_id),
            gates=summary["failed"],
            gate_mode=summary["gate_mode"],
        )
    return summary


def resolution_projection(conn: sqlite3.Connection, issue_id: str) -> dict[str, Any]:
    """读模型：``resolved`` 是否就绪 + 为什么（不抛异常，供详情页展示）。

    0.4.0 · #284 追加：``refused_tasks`` / ``cancelled_tasks`` / ``all_cancelled`` ——
    读侧能一眼看出「被拒绝的 Task 挡住」「全部取消 ≠ 成功」。
    """
    pending = pending_tasks(conn, issue_id)
    refused = refused_tasks(conn, issue_id)
    cancelled = cancelled_tasks(conn, issue_id)
    all_cancelled = all_tasks_cancelled(conn, issue_id)
    summary = required_gates(conn, issue_id)
    ready = (
        not pending
        and not refused
        and not all_cancelled
        and not summary["unresolved"]
        and not summary["missing"]
        and not summary["failed"]
    )
    return {
        "ready": ready,
        "pending_tasks": pending,
        "refused_tasks": refused,
        "cancelled_tasks": cancelled,
        "all_cancelled": all_cancelled,
        "gate_mode": summary["gate_mode"],
        "gates": summary["gates"],
        "missing_gates": summary["missing"],
        "failed_gates": summary["failed"],
        "unresolved_bindings": summary["unresolved"],
        "unversioned_bindings": summary["unversioned"],
    }
