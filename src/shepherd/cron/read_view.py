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
    return project_run_records(records, flow_db_path=flow_db_path)


def latest_run_view(
    job_ids: list[str] | None = None, *, flow_db_path: str | None = None
) -> list[dict[str, Any]]:
    """每个 job 的最新一轮投影（``cron show`` / ``cron list`` 用）。"""
    records = _storage.latest_run_records(job_ids)
    return project_run_records(records, flow_db_path=flow_db_path)


__all__ = [
    "RUN_STATE_LINKED",
    "RUN_STATE_MISSING",
    "RUN_STATE_NONE",
    "RUN_STATE_UNAVAILABLE",
    "STATUS_SOURCE_LOG",
    "STATUS_SOURCE_RUN",
    "latest_run_view",
    "list_run_view",
    "project_run_record",
    "project_run_records",
]
