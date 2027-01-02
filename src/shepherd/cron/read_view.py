"""cron 日志只读投影 —— ``cron_run_log`` ↔ flow.db ``agent_runs``（0.3.1 · S3-d）。

Design: docs/design/scheduling.md（「读取面与只读投影」）

职责边界：

- **只读**：runtime.db 经 :mod:`shepherd.cron.storage` 读 ``cron_run_log``（旧行
  ``run_id`` 为 ``NULL`` 时原样保留，不补造）；flow.db 以 SQLite ``mode=ro`` 打开，
  只查询 ``agent_runs`` / ``agent_attempts``，不建库、不 DDL、不迁移、不改状态。
- **不放宽权限**：不触碰 HTTP ``GET /v1/agent-runs*`` 的 owner 隔离。cron run 的
  ``owner_uid='cron:<job_id>'`` 是服务主体（不是某个用户），普通用户的列表 / 详情
  照旧看不到它；本模块只服务本地 CLI / 诊断读面，按 ``run_id`` 给出权威 run /
  attempt 状态，需要跳 API 时由有权限的读面用 ``run_id`` 查询。
- **run 是权威**：``agent_runs.status`` 是事实源；与日志 ``status`` 不一致时
  ``effective_status`` 取 ``run_status``（``status_source='run'``）。flow.db 缺失 /
  不可读 / 断链时**不报错、不伪造**：``status_source='log'``，``run_state`` 明确标
  ``missing`` / ``unavailable`` / ``none``（无 ``run_id`` 的旧行）。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

from shepherd.flow import _sqlite_guard as guard
from shepherd.paths import get_flow_db_path

from . import storage as _storage
from . import run_outcomes as _outcomes
from .redact import redact_secrets

#: 旧行 / 无需交付时的「不适用」字面量（与 run_outcomes 词表一致）
_OUTCOME_NOT_APPLICABLE = _outcomes.ARTIFACT_NOT_APPLICABLE

# ── 投影取值（稳定字符串；CLI / 测试按字面量引用）───────────────────────────

#: 日志行带 ``run_id`` 且 flow.db 找到对应 run。
RUN_STATE_LINKED = "linked"
#: 日志行带 ``run_id``，但 flow.db 里没有这条 run（断链）—— 不伪造。
RUN_STATE_MISSING = "missing"
#: flow.db 缺失 / 缺表 / 不可读 —— 只能展示日志侧事实。
RUN_STATE_UNAVAILABLE = "unavailable"
#: 旧行：``run_id`` 为空（0.3.1 之前）—— 没有 run 可跳，不伪造。
RUN_STATE_NONE = "none"

#: ``effective_status`` 以 run 为准。
STATUS_SOURCE_RUN = "run"
#: ``effective_status`` 取日志状态（无 run / 断链 / flow 不可用）。
STATUS_SOURCE_LOG = "log"

#: 单次 SQL 的 IN 参数分块（避免超过 SQLite 变量上限）。
_IN_CHUNK = 400


def _chunks(items: list[str], size: int = _IN_CHUNK) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _connect_flow_readonly(path: str) -> sqlite3.Connection:
    """以 ``mode=ro`` 打开 flow.db（只读；不建库、不写）。"""
    uri = f"{Path(path).resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _load_flow_facts(
    run_ids: list[str], *, flow_db_path: str | None = None
) -> tuple[dict[str, dict[str, Any]], bool]:
    """按 ``run_id`` 读 flow.db 的 run / 最新 attempt 事实。

    Returns:
        ``(facts_by_run_id, available)``。flow.db 不存在 / 缺 ``agent_runs`` 表 /
        读失败 ⇒ ``({}, False)``（调用方降级为日志侧事实，不报错）。
    """
    path = flow_db_path or get_flow_db_path()
    if not os.path.exists(path):
        return {}, False
    conn: sqlite3.Connection | None = None
    try:
        conn = _connect_flow_readonly(path)
        if not guard.has_table(conn, "agent_runs"):
            return {}, False
        facts: dict[str, dict[str, Any]] = {}
        has_attempts = guard.has_table(conn, "agent_attempts")
        for chunk in _chunks(run_ids):
            placeholders = ",".join("?" for _ in chunk)
            run_rows = conn.execute(
                f"SELECT * FROM agent_runs WHERE run_id IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for row in run_rows:
                data = dict(row)
                data.setdefault("attempt_id", None)
                data.setdefault("attempt_status", None)
                data.setdefault("attempt_no", None)
                facts[str(data["run_id"])] = data
            if has_attempts:
                attempt_rows = conn.execute(
                    f"""SELECT attempt_id, run_id, attempt_no, status
                        FROM agent_attempts
                        WHERE run_id IN ({placeholders})
                        ORDER BY attempt_no DESC""",
                    tuple(chunk),
                ).fetchall()
                seen: set[str] = set()
                for row in attempt_rows:
                    rid = str(row["run_id"])
                    if rid in seen or rid not in facts:
                        continue
                    seen.add(rid)
                    facts[rid]["attempt_id"] = str(row["attempt_id"])
                    facts[rid]["attempt_status"] = str(row["status"])
                    facts[rid]["attempt_no"] = int(row["attempt_no"] or 0)
        return facts, True
    except sqlite3.Error:
        return {}, False
    finally:
        if conn is not None:
            conn.close()


def project_run_record(
    record: dict[str, Any],
    *,
    facts: dict[str, dict[str, Any]] | None = None,
    flow_available: bool = True,
) -> dict[str, Any]:
    """给一条 ``cron_run_log`` 记录补上只读 run / attempt 投影字段。

    保留原记录全部字段（``run_id`` 原样），只**新增**：

    - ``run_state``: ``linked`` / ``missing`` / ``unavailable`` / ``none``
    - ``run_status`` / ``run_error_code`` / ``run_kind`` / ``run_trigger_kind`` /
      ``run_source_job_id`` / ``run_owner_profile``（run 找到时）
    - ``attempt_id`` / ``attempt_status``（最新 attempt）
    - ``status_source``: ``run`` 或 ``log``
    - ``effective_status``: run 在时取 ``run_status``（权威），否则取日志 ``status``
    """
    out = dict(record)
    run_id = str(out.get("run_id") or "").strip()
    log_status = out.get("status")

    def _empty_projection(state: str) -> dict[str, Any]:
        out.update(
            {
                "run_state": state,
                "run_status": None,
                "run_error_code": None,
                "run_kind": None,
                "run_trigger_kind": None,
                "run_source_job_id": None,
                "run_owner_profile": None,
                "attempt_id": None,
                "attempt_status": None,
                "status_source": STATUS_SOURCE_LOG,
                "effective_status": log_status,
            }
        )
        return out

    if not run_id:
        return _empty_projection(RUN_STATE_NONE)
    if not flow_available:
        return _empty_projection(RUN_STATE_UNAVAILABLE)
    fact = (facts or {}).get(run_id)
    if fact is None:
        return _empty_projection(RUN_STATE_MISSING)

    run_status = fact.get("status")
    out.update(
        {
            "run_state": RUN_STATE_LINKED,
            "run_status": run_status,
            "run_error_code": fact.get("error_code"),
            "run_kind": fact.get("kind"),
            "run_trigger_kind": fact.get("trigger_kind"),
            "run_source_job_id": fact.get("source_job_id"),
            "run_owner_profile": fact.get("owner_profile"),
            "attempt_id": fact.get("attempt_id"),
            "attempt_status": fact.get("attempt_status"),
            "status_source": STATUS_SOURCE_RUN,
            "effective_status": run_status,
        }
    )
    return out


def project_run_records(
    records: list[dict[str, Any]], *, flow_db_path: str | None = None
) -> list[dict[str, Any]]:
    """批量投影（共享一次 flow.db 只读查询）。"""
    run_ids = sorted(
        {str(r.get("run_id") or "").strip() for r in records}
        - {""}
    )
    if not run_ids:
        return [
            project_run_record(r, facts={}, flow_available=True) for r in records
        ]
    facts, available = _load_flow_facts(run_ids, flow_db_path=flow_db_path)
    return [
        project_run_record(r, facts=facts, flow_available=available)
        for r in records
    ]


def list_run_view(
    job_id: str | None = None,
    *,
    trigger_kind: str | None = None,
    limit: int = 50,
    flow_db_path: str | None = None,
) -> list[dict[str, Any]]:
    """cron 日志只读投影（最新在前）—— CLI ``cron runs`` 与诊断读面共用。

    Args:
        job_id: 只看某条任务；None = 全部任务
        trigger_kind: ``scheduled`` / ``manual``（未知值抛 ``CronError``）
        limit: 上限
        flow_db_path: 只读 flow.db 路径覆盖（测试 / 诊断用；缺省走
            ``SHEPHERD_FLOW_DB_PATH``）
    """
    records = _storage.list_run_records(
        job_id=job_id, trigger_kind=trigger_kind, limit=limit
    )
    projected = project_run_records(records, flow_db_path=flow_db_path)
    # 三阶段状态（#122）：旧行由 outcome_fields 标 legacy + not_applicable
    for row in projected:
        # 读面必须过脱敏：直接 update（不能 setdefault，否则原始摘要会漏出去）
        row.update(outcome_fields(row))
    return projected


def latest_run_view(
    job_ids: list[str] | None = None, *, flow_db_path: str | None = None
) -> list[dict[str, Any]]:
    """每个 job 的最新一轮投影（``cron show`` / ``cron list`` 用）。"""
    records = _storage.latest_run_records(job_ids)
    return project_run_records(records, flow_db_path=flow_db_path)


# ── 运行历史读面（#122 · owner-scoped + 游标分页 + 脱敏）──────────────


def outcome_fields(record: dict[str, Any]) -> dict[str, Any]:
    """把一条 ``cron_run_log`` 行投影成「三阶段状态」读面字段（旧行标 ``legacy``）。

    旧行（``outcome_version=0``）**固定**读出 ``legacy=True`` + 产物/投递均
    ``not_applicable`` —— **绝不**从 ``status=ok`` 推断「已交付」。这是 design
    写死的口径：迁移前的历史没有产物/投递事实，推断等于编造。
    """
    legacy = int(record.get("outcome_version") or 0) <= 0
    artifact_status = (
        _OUTCOME_NOT_APPLICABLE if legacy else str(record.get("artifact_status") or _OUTCOME_NOT_APPLICABLE)
    )
    delivery_status = (
        _OUTCOME_NOT_APPLICABLE if legacy else str(record.get("delivery_status") or _OUTCOME_NOT_APPLICABLE)
    )
    return {
        "legacy": legacy,
        "artifact_status": artifact_status,
        "artifact_verified_at": None if legacy else record.get("artifact_verified_at"),
        "delivery_status": delivery_status,
        "delivery_updated_at": None if legacy else record.get("delivery_updated_at"),
        "delivery_error_code": None if legacy else record.get("delivery_error_code"),
        "delivery_error_summary": (
            None if legacy else (
                redact_secrets(record.get("delivery_error_summary"), 300)
                if record.get("delivery_error_summary") else None
            )
        ),
    }


def _attempt_summary(row: dict[str, Any]) -> dict[str, Any]:
    """读面上的 attempt 摘要（不返回正文/凭据）。"""
    return {
        "id": row.get("id"),
        "attempt_no": row.get("attempt_no"),
        "target": row.get("target"),
        "channel": row.get("channel"),
        "status": row.get("status"),
        "effective_status": row.get("effective_status"),
        "provider_message_id": row.get("provider_message_id"),
        "error_code": row.get("error_code"),
        "error_summary": (
            redact_secrets(row.get("error_summary"), 300) if row.get("error_summary") else None
        ),
        "created_at": row.get("created_at"),
        "reconcile_outcome": row.get("reconcile_outcome"),
        "reconciled_at": row.get("reconciled_at"),
    }


def list_run_history(
    owner: str,
    *,
    job_id: str | None = None,
    before_id: int | None = None,
    limit: int = 20,
    flow_db_path: str | None = None,
) -> dict[str, Any]:
    """owner-scoped 运行历史（``id DESC`` 游标分页）—— CLI ``cron runs --owner`` 用。

    ``owner`` **必填**：只返回 ``cron_run_log.owner`` 命中的轮次；旧行（``owner`` 为
    NULL/空）回退 ``cron_jobs.owner``。跨 owner 的轮次一律不返回。

    不返回 ``output`` 全文、不返回 ``snapshot_json``、不返回凭据；错误摘要统一过
    :func:`shepherd.cron.redact.redact_secrets` 并截断到 300 字符。

    Returns:
        ``{"owner", "items", "has_more", "next_before_id", "limit"}``
    """
    who = str(owner or "").strip()
    if not who:
        raise _storage.CronError("owner 必填 · owner is required")
    size = max(1, int(limit or 20))
    _storage.ensure_schema()

    where = ["COALESCE(NULLIF(r.owner, ''), j.owner, '') = ?"]
    params: list[Any] = [who]
    if job_id:
        where.append("r.job_id = ?")
        params.append(str(job_id))
    if before_id is not None:
        where.append("r.id < ?")
        params.append(int(before_id))
    sql = (
        "SELECT r.*, j.name AS job_name, j.owner AS job_owner, a.digest AS artifact_digest, "
        "a.kind AS artifact_kind "
        "FROM cron_run_log r LEFT JOIN cron_jobs j ON j.id = r.job_id "
        "LEFT JOIN cron_run_artifacts a ON a.run_id = r.run_id "
        f"WHERE {' AND '.join(where)} ORDER BY r.id DESC LIMIT ?"
    )
    params.append(size + 1)
    conn = _storage._connect()
    try:
        rows = [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()

    has_more = len(rows) > size
    rows = rows[:size]
    projected = project_run_records(rows, flow_db_path=flow_db_path)

    items: list[dict[str, Any]] = []
    for row in projected:
        run_id = str(row.get("run_id") or "")
        item: dict[str, Any] = {
            "id": row.get("id"),
            "run_id": row.get("run_id"),
            "job_id": row.get("job_id"),
            "job_name": row.get("job_name"),
            "owner": row.get("owner") or row.get("job_owner") or "",
            "trigger_kind": row.get("trigger_kind"),
            "started_at": row.get("started_at"),
            "completed_at": row.get("completed_at"),
            "duration_ms": row.get("duration_ms"),
            "effective_status": row.get("effective_status"),
            "status_source": row.get("status_source"),
            "run_state": row.get("run_state"),
            "artifact_digest": row.get("artifact_digest"),
            "artifact_kind": row.get("artifact_kind"),
            # 041（#123）：槽位账（普通轮 1/0/None/原槽位；跳过轮带原因）
            "missed_count": int(row.get("missed_count") or 0),
            "skipped_count": int(row.get("skipped_count") or 0),
            "skip_reason": row.get("skip_reason"),
            "scheduled_for": row.get("scheduled_for"),
        }
        item.update(outcome_fields(row))
        attempts = _outcomes.list_attempts(run_id, limit=20) if run_id else []
        item["delivery_attempts"] = [_attempt_summary(a) for a in attempts]
        items.append(item)

    next_before_id = int(items[-1]["id"]) if (has_more and items) else None
    return {
        "owner": who,
        "items": items,
        "has_more": has_more,
        "next_before_id": next_before_id,
        "limit": size,
    }


__all__ = [
    "RUN_STATE_LINKED",
    "RUN_STATE_MISSING",
    "RUN_STATE_NONE",
    "RUN_STATE_UNAVAILABLE",
    "STATUS_SOURCE_LOG",
    "STATUS_SOURCE_RUN",
    "latest_run_view",
    "list_run_history",
    "list_run_view",
    "outcome_fields",
    "project_run_record",
    "project_run_records",
]
