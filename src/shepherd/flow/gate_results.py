"""联调验收 Gate 结论 · Integration gate results（036 · 阶段 4）。

一句话：**「执行完成」与「最终完成确认」分开**。Task 做到 ``resolved`` 只表示这一步
做完了；多个 Task / 多个角色的产出能不能协同工作，由 Flow 的**联调 Gate** 判
``pass`` / ``rework``；``resolved -> done`` 的最终完成确认**不在本阶段**（另属生命周期）。

为什么单独一个模块
    ``db.py`` 是「表 + CRUD」；``phase_graph.py`` 是纯图算法。Gate 结论是
    **只追加的判定账本** + 一组判定规则（读最新结论 / 必需 Gate 汇总 / 返工落地）。
    混进 ``db.py`` 会让「谁能判、判了什么、返工到哪」散进第二个状态机。

三条硬口径（与 ``docs/design/lifecycle-and-execution-flow.md`` §3.5 / §八 一致）

1. **只追加**：``flow_gate_results`` 一行一个结论，历史不可覆盖。同一
   ``(binding_id, gate_key)`` 的**最新一行**是有效结论；库层用触发器拒 UPDATE / DELETE
   —— 应用层不假设触发器一定在，触发器也不假设应用层先查过。
2. **返工不改 Issue 状态**：``rework`` 只把目标 Task 打回 ``open``、让下游重新阻塞
   （复用 :func:`phase_graph.apply_rework`），Issue 仍是 ``in_progress``。
3. **空真不是伪造**：Flow 没有声明联调 Gate ⇒ ``in_progress -> resolved`` 放行，但读模型
   如实标 ``gate_mode='none'`` / ``gates=[]`` —— **不写一条假的 pass**。

Gate 声明从哪来
    绑定时刻的 Flow 模板（SKILL.md 的 ``process_contract.gates``，见
    :func:`templates.resolve_flow_gates`）。模板没声明 ⇒ 该绑定没有 Gate。
    已经有人判过的 Gate（有结论文本）同样算「已知 Gate」，其最新结论必须 ``pass``。

设计参见: docs/design/lifecycle-and-execution-flow.md (§3.5 验收分层) / docs/design/work-item-status-and-roles.md (§8.4 Gate、§8.5 Task)
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from . import _sqlite_guard as guard
from . import phase_graph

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

CODE_NOT_INTEGRATOR = "not_integrator"
CODE_REWORK_TARGET_REQUIRED = "rework_target_required"
#: 进 ``resolved`` 守卫：还有 Task 没到完成态（去盯执行，不是去验收）
CODE_TASKS_NOT_RESOLVED = "tasks_not_resolved"
CODE_INTEGRATION_GATE_REQUIRED = "integration_gate_required"
CODE_INTEGRATION_GATE_FAILED = "integration_gate_failed"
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


def _declared_gates(flow: str) -> list[dict[str, Any]]:
    """Flow 模板声明的 Gate（延迟 import：``templates`` 顶部 import ``db``）。"""
    if not flow:
        return []
    try:
        from .templates import resolve_flow_gates
    except Exception:  # noqa: BLE001  # pragma: no cover - 模板层不可用 ⇒ 没有声明（不猜）
        return []
    try:
        return resolve_flow_gates(flow)
    except Exception:  # noqa: BLE001  # pragma: no cover - 坏模板不挡生命周期
        return []


def required_gates(conn: sqlite3.Connection, issue_id: str) -> dict[str, Any]:
    """该 Issue 的 Gate 全景（声明 + 历史结论 + 最新态）。

    Returns:
        ``{"gate_mode", "gates": [...], "missing": [...], "failed": [...], "passed": [...]}``。

    - ``gate_mode='none'``：没有任何联调 Gate（声明或已判）⇒ 空真，读模型如实标记。
    - ``gate_mode='required'``：至少一个联调 Gate 必须 ``pass``。
    - 非联调 Gate（``review``）只留痕，不参与进 ``resolved`` 的守卫。
    """
    summary: dict[str, Any] = {
        "gate_mode": GATE_MODE_NONE,
        "gates": [],
        "missing": [],
        "failed": [],
        "passed": [],
    }
    if not has_gate_table(conn):
        return summary

    latest = latest_decisions(conn, issue_id)
    try:
        bindings = conn.execute(
            "SELECT id, flow, binding_role, scope_kind, scope_id, state"
            " FROM issue_flow_bindings WHERE issue_id = ? ORDER BY id",
            (str(issue_id),),
        ).fetchall()
    except sqlite3.Error:  # pragma: no cover - 旧库没有绑定表
        bindings = []

    merged: dict[tuple[int, str], dict[str, Any]] = {}
    for row in bindings:
        if str(row["state"] or "") != "active":
            continue
        binding_id = int(row["id"])
        for declared in _declared_gates(str(row["flow"] or "")):
            key = str(declared.get("key") or "").strip()
            if not key:
                continue
            kind = str(declared.get("gate_kind") or GATE_KIND_INTEGRATION)
            merged[(binding_id, key)] = {
                "binding_id": binding_id,
                "gate_key": key,
                "gate_kind": kind,
                "declared": True,
                "phase_id": str(declared.get("phase") or ""),
                "latest": latest.get((binding_id, key)),
            }
    for (binding_id, key), item in latest.items():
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

def pending_tasks(conn: sqlite3.Connection, issue_id: str) -> list[str]:
    """尚未完成（``resolved`` / 历史 ``legacy_done`` / 老 ``done``）的 Task id。"""
    rows = conn.execute(
        "SELECT id, status FROM flow_tasks WHERE issue_id = ? ORDER BY id",
        (str(issue_id),),
    ).fetchall()
    return [
        str(row["id"])
        for row in rows
        if str(row["status"] or "") not in phase_graph.TASK_COMPLETE_STATES
    ]


def require_resolution_ready(conn: sqlite3.Connection, issue_id: str) -> dict[str, Any]:
    """``in_progress -> resolved`` 守卫：Task 全部完成 + 必需联调 Gate 全 ``pass``。

    Raises:
        GateDecisionError: ``integration_gate_required``（有 Gate 没结论）/
            ``integration_gate_failed``（最新结论是 rework）/
            ``tasks_not_resolved``（还有 Task 没到 ``resolved``）。
    """
    pending = pending_tasks(conn, issue_id)
    if pending:
        raise GateDecisionError(
            CODE_TASKS_NOT_RESOLVED,
            f"{len(pending)} 个 Task 还没完成",
            issue_id=str(issue_id),
            pending_tasks=pending,
        )
    summary = required_gates(conn, issue_id)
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
    """读模型：``resolved`` 是否就绪 + 为什么（不抛异常，供详情页展示）。"""
    pending = pending_tasks(conn, issue_id)
    summary = required_gates(conn, issue_id)
    ready = not pending and not summary["missing"] and not summary["failed"]
    return {
        "ready": ready,
        "pending_tasks": pending,
        "gate_mode": summary["gate_mode"],
        "gates": summary["gates"],
        "missing_gates": summary["missing"],
        "failed_gates": summary["failed"],
    }
