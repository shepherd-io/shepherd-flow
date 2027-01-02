"""三阶段状态模型：执行 / 产物 / 投递（0.10.0 · #122）。

**为什么**：旧模型只有一张 ``cron_run_log`` —— ``status=ok`` 既当执行结果又当
「可以交付」的依据。于是「执行成功但通知没发出去」时，唯一的补救办法是**重跑整个
任务**（副作用重复），而首投失败后的重发又被 ``flow.delivery`` 的 dedupe 当成
duplicate 跳过。本模块把三个事实拆开，各有一份独立记录：

1. **执行**：``agent_runs.status`` / ``cron_run_log.status``（权威，本模块不改写）。
2. **产物**：:mod:`cron_run_artifacts` 一行冻结本轮「可交付的东西」（快照 + digest）。
   首次落库后**不覆盖**；重试只读它。
3. **投递**：``cron_delivery_attempts`` 每目标每次发送一行，状态机
   ``pending → provider_accepted | confirmed | unknown | failed``。

**口径铁律**：

- 飞书普通消息**没有送达回执** ⇒ 上限只是 ``provider_accepted``（平台收下并回了
  ``message_id``）。``confirmed`` 只给声明回执能力的通道（``supports_receipt``）。
- **宁可 ``unknown``，不冒充 ``failed``**：请求发出后超时 / 响应前断开 / 5xx 都记
  ``unknown``；``unknown`` 未对账不得重发（「unknown 误重发」是用户可感知的重复打扰）。
- ``pending`` 超过租约（``PENDING_LEASE_SECONDS``）⇒ 读侧按 ``unknown`` 处理，不自动重发。
- 产物 ``failed`` 时不建 attempt；run 级写 ``delivery_status='failed'`` +
  ``delivery_error_code='artifact_unverified'``。**执行状态不被改写**。

Design: docs/design/scheduling.md（「三阶段状态模型」）、runtime 迁移 040。
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from . import storage as _storage
from .redact import redact_secrets

logger = logging.getLogger("shepherd.cron.run_outcomes")

# ── 常量：状态机词表 ─────────────────────────────────────────────

#: 产物状态（run 级）：本轮需不需要 / 有没有可交付的东西
ARTIFACT_NOT_APPLICABLE = "not_applicable"
ARTIFACT_PENDING = "pending"
ARTIFACT_VERIFIED = "verified"
ARTIFACT_FAILED = "failed"
ARTIFACT_STATUSES = (
    ARTIFACT_NOT_APPLICABLE, ARTIFACT_PENDING, ARTIFACT_VERIFIED, ARTIFACT_FAILED,
)

#: 产物形态
KIND_INLINE = "inline"
KIND_FILE = "file"
KIND_NONE = "none"
ARTIFACT_KINDS = (KIND_INLINE, KIND_FILE, KIND_NONE)

#: 单次 attempt 状态
ATTEMPT_PENDING = "pending"
ATTEMPT_PROVIDER_ACCEPTED = "provider_accepted"
ATTEMPT_CONFIRMED = "confirmed"
ATTEMPT_UNKNOWN = "unknown"
ATTEMPT_FAILED = "failed"
ATTEMPT_STATUSES = (
    ATTEMPT_PENDING, ATTEMPT_PROVIDER_ACCEPTED, ATTEMPT_CONFIRMED,
    ATTEMPT_UNKNOWN, ATTEMPT_FAILED,
)
#: 活跃/已接受（唯一索引覆盖集合）—— 这几种状态下同 dedupe_key 不得再建 attempt
ACTIVE_ATTEMPT_STATUSES = (ATTEMPT_PENDING, ATTEMPT_PROVIDER_ACCEPTED, ATTEMPT_CONFIRMED)

#: run 级投递汇总状态
DELIVERY_NOT_APPLICABLE = "not_applicable"
DELIVERY_PENDING = "pending"
DELIVERY_PROVIDER_ACCEPTED = "provider_accepted"
DELIVERY_CONFIRMED = "confirmed"
DELIVERY_UNKNOWN = "unknown"
DELIVERY_FAILED = "failed"
DELIVERY_PARTIAL = "partial"
DELIVERY_STATUSES = (
    DELIVERY_NOT_APPLICABLE, DELIVERY_PENDING, DELIVERY_PROVIDER_ACCEPTED,
    DELIVERY_CONFIRMED, DELIVERY_UNKNOWN, DELIVERY_FAILED, DELIVERY_PARTIAL,
)

#: 对账结论（人工 / 适配器查询）：只记观察，不改写 attempt.status
RECONCILE_DELIVERED = "delivered"
RECONCILE_NOT_DELIVERED = "not_delivered"
RECONCILE_UNKNOWN = "unknown"
RECONCILE_OUTCOMES = (RECONCILE_DELIVERED, RECONCILE_NOT_DELIVERED, RECONCILE_UNKNOWN)

#: 稳定错误码（读面/CLI 直接展示，不改文案）
ERROR_ARTIFACT_MISSING = "artifact_missing"
ERROR_ARTIFACT_EMPTY = "artifact_empty"
ERROR_ARTIFACT_UNREADABLE = "artifact_unreadable"
ERROR_ARTIFACT_DIGEST_MISMATCH = "artifact_digest_mismatch"
ERROR_ARTIFACT_PERSIST_FAILED = "artifact_persist_failed"
ERROR_ARTIFACT_UNVERIFIED = "artifact_unverified"
ERROR_ARTIFACT_NOT_APPLICABLE = "artifact_not_applicable"
ERROR_DELIVERY_TARGET_UNAVAILABLE = "delivery_target_unavailable"
ERROR_DELIVERY_RECONCILE_REQUIRED = "delivery_reconcile_required"
ERROR_DELIVERY_ALREADY_DELIVERED = "delivery_already_delivered"
ERROR_DELIVERY_IN_PROGRESS = "delivery_in_progress"
ERROR_DELIVERY_RETRY_LIMIT = "delivery_retry_limit"
ERROR_DELIVERY_NOT_RECONCILABLE = "delivery_not_reconcilable"
ERROR_DELIVERY_UNKNOWN = "delivery_result_unknown"
ERROR_DELIVERY_REJECTED = "delivery_rejected"
ERROR_RUN_NOT_FOUND = "run_not_found"
ERROR_ATTEMPT_NOT_FOUND = "attempt_not_found"
ERROR_INVALID_OUTCOME = "invalid_outcome"
ERROR_WAKE_BUDGET_EXCEEDED = "wake_budget_exceeded"

#: 单 run 每目标最多 attempt 数（常量，不新增配置键 —— design §4.4）
MAX_ATTEMPTS_PER_TARGET = 5
#: pending 租约（秒）：超过即读作 unknown（不自动重发）
PENDING_LEASE_SECONDS = 300

#: 产物快照上限（64 KiB）与展示上限（沿用 _result_body 的 1500 字符）
MAX_SNAPSHOT_BYTES = 64 * 1024
TEXT_DISPLAY_LIMIT = 1500
SNAPSHOT_VERSION = 1
OUTCOME_VERSION_LEGACY = 0
OUTCOME_VERSION_CURRENT = 1

#: 参与快照的 result 字段（= _result_body 会渲染的那些 + 判断依据）
_SNAPSHOT_RESULT_KEYS = (
    "status", "reason", "stdout", "response", "handoff", "story", "story_phase",
    "story_task", "story_writeback_error", "deleted_sessions", "path",
    "exit_code", "script_exit_code", "duration_ms",
)
#: 其中按展示上限截断的文本字段（与 _result_body 一致）
_TEXT_KEYS = ("stdout", "response", "handoff", "deleted_sessions", "path")
#: 参与快照的 job 渲染字段
_SNAPSHOT_JOB_KEYS = (
    "id", "name", "owner", "participation", "agent_segment", "reaction",
    "delivery_target",
)


class OutcomeError(Exception):
    """状态机拒绝（带稳定错误码）。调用方按 ``.code`` 决策，不解析文案。"""

    def __init__(self, code: str, message: str = ""):
        self.code = str(code)
        self.message = str(message or code)
        super().__init__(f"{self.code}: {self.message}" if message else self.code)


# ── 时间 / JSON / digest ─────────────────────────────────────────


def _ts() -> str:
    return _storage._fmt(_storage._now())


def _parse_ts(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(raw[:26], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def canonical_json(obj: Any) -> str:
    """规范化 JSON（``sort_keys=True`` / ``ensure_ascii=False``）—— digest 的输入。"""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ── 产物快照 ─────────────────────────────────────────────────────


def _json_plain(value: Any) -> Any:
    """把结果里的值收成可 JSON 化的裸类型（不保留对象引用）。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [str(v)[:200] for v in list(value)[:50]]
    if isinstance(value, dict):
        return {str(k): str(v)[:200] for k, v in list(value.items())[:50]}
    return str(value)


def _longest_string(node: Any, path: tuple[Any, ...] = ()) -> tuple[tuple[Any, ...], str] | None:
    """找出快照里最长的字符串（用于总量超限时逐步截断）。"""
    best: tuple[tuple[Any, ...], str] | None = None
    if isinstance(node, dict):
        items = list(node.items())
    elif isinstance(node, list):
        items = list(enumerate(node))
    else:
        return None
    for key, val in items:
        candidate = None
        if isinstance(val, str):
            candidate = ((*path, key), val)
        elif isinstance(val, (dict, list)):
            candidate = _longest_string(val, (*path, key))
        if candidate and (best is None or len(candidate[1]) > len(best[1])):
            best = candidate
    return best


def _shrink_to_limit(snapshot: dict[str, Any], limit: int = MAX_SNAPSHOT_BYTES) -> dict[str, Any]:
    """总量超过 ``limit`` 字节时，从最长字符串开始折半截断（保结构、保 digest 可算）。"""
    for _ in range(200):
        size = len(canonical_json(snapshot).encode("utf-8"))
        if size <= limit:
            return snapshot
        found = _longest_string(snapshot)
        if not found:
            return snapshot
        path, text = found
        if len(text) <= 16:
            return snapshot
        node: Any = snapshot
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = text[: max(16, len(text) // 2)]
    return snapshot


def build_snapshot(job: dict[str, Any], result: dict[str, Any], *, run_marker: str = "") -> dict[str, Any]:
    """冻结「交付渲染所需」的输入：job 渲染字段 + result 渲染字段 + run_marker。

    不存凭据、不存完整会话、不存大文件正文。文本字段按 ``_result_body`` 的展示上限
    （1500 字符）截断 —— 这样「从快照重渲染的正文」与原交付**逐字一致**；总量再受
    64 KiB 约束（超出时从最长字段折半）。
    """
    result_blob: dict[str, Any] = {}
    for key in _SNAPSHOT_RESULT_KEYS:
        if key not in result or result[key] is None:
            continue
        val = _json_plain(result[key])
        if isinstance(val, str) and key in _TEXT_KEYS:
            val = val[:TEXT_DISPLAY_LIMIT]
        result_blob[key] = val
    job_blob: dict[str, Any] = {}
    for key in _SNAPSHOT_JOB_KEYS:
        val = job.get(key)
        if val is None or val == "":
            continue
        job_blob[key] = _json_plain(val)
    snapshot = {
        "version": SNAPSHOT_VERSION,
        "run_marker": str(run_marker or ""),
        "job": job_blob,
        "result": result_blob,
    }
    return _shrink_to_limit(snapshot)


def snapshot_digest(snapshot: dict[str, Any]) -> str:
    return sha256_text(canonical_json(snapshot))


def snapshot_body(snapshot: dict[str, Any]) -> str:
    """从冻结快照重渲染交付正文（retry 只读产物 ⇒ 正文必须与首投一致）。"""
    from .delivery import _result_body  # 延迟导入：避免 delivery ↔ outcomes 循环

    return _result_body(snapshot.get("job") or {}, snapshot.get("result") or {})


def artifact_due(job: dict[str, Any], result: dict[str, Any], *, trigger_kind: str = "scheduled") -> bool:
    """本轮**是否应交付**（= 有没有「可交付产物」的前提）。

    - 手工执行（``trigger_kind=manual``）不投递 ⇒ 无产物
    - ``reaction=never`` ⇒ 不交付
    - ``on_failure`` 只在非正常状态交付；``always`` 一律交付
    """
    if _storage.normalize_trigger_kind(trigger_kind) == "manual":
        return False
    reaction = str(job.get("reaction") or "on_failure")
    status = str(result.get("status") or "error")
    if reaction == "always":
        return True
    if reaction == "on_failure":
        from .delivery import is_abnormal

        return is_abnormal(status)
    return False


_ARTIFACT_COLUMNS = (
    "run_id", "job_id", "owner", "status", "kind", "ref", "digest", "size_bytes",
    "snapshot_json", "verified_at", "error_code", "error_summary", "created_at",
)


def _artifact_row(**kwargs: Any) -> dict[str, Any]:
    row: dict[str, Any] = {col: None for col in _ARTIFACT_COLUMNS}
    row.update(kwargs)
    if not row.get("owner"):
        row["owner"] = ""
    if not row.get("created_at"):
        row["created_at"] = _ts()
    return row


def evaluate_artifact(
    job: dict[str, Any],
    result: dict[str, Any],
    *,
    run_id: str = "",
    run_marker: str = "",
    trigger_kind: str = "scheduled",
) -> dict[str, Any]:
    """**纯计算**：给出本轮产物的校验结论（不写库）。

    校验口径（design §4.1）：
    - ``not_applicable``：不需要交付（manual / reaction=never / 正常完成且 on_failure）
    - ``agent``：``response`` 非空；``script``：``stdout`` 非空且退出码 0；
      ``hybrid``：``handoff`` 文件存在、可读、非空，并记文件 sha256
    - ``failed``：``artifact_missing`` / ``artifact_empty`` / ``artifact_unreadable``
    """
    job_id = str(job.get("id") or "")
    owner = str(job.get("owner") or "")
    if not artifact_due(job, result, trigger_kind=trigger_kind):
        return _artifact_row(
            run_id=run_id or None, job_id=job_id, owner=owner,
            status=ARTIFACT_NOT_APPLICABLE, kind=KIND_NONE,
        )

    snapshot = build_snapshot(job, result, run_marker=run_marker)
    snapshot_json = canonical_json(snapshot)
    digest = sha256_text(snapshot_json)
    size = len(snapshot_json.encode("utf-8"))
    base = dict(
        run_id=run_id or None, job_id=job_id, owner=owner, snapshot_json=snapshot_json,
    )

    def _failed(code: str, summary: str) -> dict[str, Any]:
        return _artifact_row(
            **base, status=ARTIFACT_FAILED, kind=KIND_INLINE, digest=None, size_bytes=None,
            error_code=code, error_summary=redact_secrets(summary, 300),
        )

    mode = str(job.get("participation") or "script").strip() or "script"

    if mode == "agent":
        if not str(result.get("response") or "").strip():
            return _failed(ERROR_ARTIFACT_EMPTY, "agent response 为空 · empty agent response")
        return _artifact_row(
            **base, status=ARTIFACT_VERIFIED, kind=KIND_INLINE, ref=snapshot_json[:200],
            digest=digest, size_bytes=size, verified_at=_ts(),
        )

    if mode == "hybrid":
        raw_path = str(result.get("handoff") or "").strip()
        if not raw_path:
            return _failed(ERROR_ARTIFACT_MISSING, "hybrid 缺少 handoff 文件 · missing handoff")
        path = Path(raw_path).expanduser()
        if not path.exists():
            return _failed(ERROR_ARTIFACT_MISSING, f"handoff 不存在 · missing: {raw_path}")
        if not path.is_file():
            return _failed(ERROR_ARTIFACT_UNREADABLE, f"handoff 不是文件 · not a file: {raw_path}")
        try:
            data = path.read_bytes()
        except OSError as exc:
            return _failed(ERROR_ARTIFACT_UNREADABLE, f"handoff 不可读 · unreadable: {exc}")
        if not data:
            return _failed(ERROR_ARTIFACT_EMPTY, f"handoff 为空 · empty: {raw_path}")
        return _artifact_row(
            **base, status=ARTIFACT_VERIFIED, kind=KIND_FILE, ref=str(path),
            digest=hashlib.sha256(data).hexdigest(), size_bytes=len(data),
            verified_at=_ts(),
        )

    # script（默认）
    stdout = str(result.get("stdout") or "").strip()
    exit_code = result.get("exit_code")
    if exit_code is None:
        exit_code = result.get("script_exit_code")
    if exit_code is not None and int(exit_code) != 0:
        return _failed(
            ERROR_ARTIFACT_MISSING,
            f"script 非零退出 · exit_code={exit_code}",
        )
    if not stdout:
        return _failed(ERROR_ARTIFACT_EMPTY, "script stdout 为空 · empty stdout")
    return _artifact_row(
        **base, status=ARTIFACT_VERIFIED, kind=KIND_INLINE, ref=snapshot_json[:200],
        digest=digest, size_bytes=size, verified_at=_ts(),
    )


# ── 产物落库（不覆盖）───────────────────────────────────────────


def _apply_artifact_to_run_log(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    status: str,
    error_code: str = "",
    error_summary: str = "",
    now: str,
) -> None:
    """把产物结论写回 ``cron_run_log``（只写产物/交付列，**不动执行状态**）。"""
    if status == ARTIFACT_VERIFIED:
        conn.execute(
            "UPDATE cron_run_log SET artifact_status = ?, artifact_verified_at = ?, "
            "delivery_status = ?, delivery_error_code = NULL, delivery_error_summary = NULL, "
            "delivery_updated_at = ? WHERE run_id = ?",
            (ARTIFACT_VERIFIED, now, DELIVERY_PENDING, now, run_id),
        )
        return
    if status == ARTIFACT_FAILED:
        conn.execute(
            "UPDATE cron_run_log SET artifact_status = ?, artifact_verified_at = NULL, "
            "delivery_status = ?, delivery_error_code = ?, delivery_error_summary = ?, "
            "delivery_updated_at = ? WHERE run_id = ?",
            (
                ARTIFACT_FAILED, DELIVERY_FAILED, ERROR_ARTIFACT_UNVERIFIED,
                redact_secrets(error_summary or error_code, 300), now, run_id,
            ),
        )
        return
    conn.execute(
        "UPDATE cron_run_log SET artifact_status = ?, artifact_verified_at = NULL, "
        "delivery_status = ?, delivery_updated_at = ? WHERE run_id = ?",
        (status or ARTIFACT_NOT_APPLICABLE, DELIVERY_NOT_APPLICABLE, now, run_id),
    )


def freeze_artifact(
    job: dict[str, Any],
    result: dict[str, Any],
    *,
    run_id: str = "",
    run_marker: str = "",
    trigger_kind: str = "scheduled",
    persist: bool = True,
) -> dict[str, Any]:
    """校验并**冻结**本轮产物（``cron_run_artifacts`` 首写不覆盖）+ 更新 run 日志。

    Returns:
        产物记录字典（``status`` / ``kind`` / ``digest`` / ``error_code`` …）。
    """
    rec = evaluate_artifact(
        job, result, run_id=run_id, run_marker=run_marker, trigger_kind=trigger_kind,
    )
    if not persist or not run_id:
        return rec

    now = _ts()
    try:
        with _storage._tx() as conn:
            existing = conn.execute(
                "SELECT * FROM cron_run_artifacts WHERE run_id = ?", (run_id,)
            ).fetchone()
            if existing is not None:
                # 首次落库后不覆盖（重试只读）
                return dict(existing)
            conn.execute(
                "INSERT INTO cron_run_artifacts (run_id, job_id, owner, status, kind, ref, "
                "digest, size_bytes, snapshot_json, verified_at, error_code, error_summary, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id, rec["job_id"], rec["owner"], rec["status"], rec["kind"],
                    rec["ref"], rec["digest"], rec["size_bytes"], rec["snapshot_json"],
                    rec["verified_at"], rec["error_code"], rec["error_summary"],
                    rec["created_at"] or now,
                ),
            )
            _apply_artifact_to_run_log(
                conn, run_id, status=rec["status"],
                error_code=rec.get("error_code") or "",
                error_summary=rec.get("error_summary") or "",
                now=now,
            )
    except Exception as exc:  # noqa: BLE001 - 落库失败不得拖垮执行收尾
        logger.warning("产物落库失败 · artifact persist failed: run=%s %s", run_id, exc)
        failed = dict(rec)
        failed.update({
            "status": ARTIFACT_FAILED,
            "error_code": ERROR_ARTIFACT_PERSIST_FAILED,
            "error_summary": redact_secrets(f"artifact persist failed: {exc}", 300),
            "verified_at": None,
        })
        try:
            with _storage._tx() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO cron_run_artifacts (run_id, job_id, owner, status, "
                    "kind, ref, digest, size_bytes, snapshot_json, verified_at, error_code, "
                    "error_summary, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id, failed.get("job_id") or "", failed.get("owner") or "",
                        ARTIFACT_FAILED, failed.get("kind") or KIND_NONE, None, None, None,
                        None, None, ERROR_ARTIFACT_PERSIST_FAILED,
                        failed["error_summary"], now,
                    ),
                )
                _apply_artifact_to_run_log(
                    conn, run_id, status=ARTIFACT_FAILED,
                    error_code=ERROR_ARTIFACT_PERSIST_FAILED,
                    error_summary=failed["error_summary"], now=now,
                )
        except Exception as exc2:  # noqa: BLE001 - 连兜底都写不进去，只能打日志
            logger.warning("产物落库失败兜底也失败 · artifact persist fallback failed: %s", exc2)
        return failed
    return rec


def get_artifact(run_id: str) -> dict[str, Any] | None:
    """读本轮冻结的产物记录（无 ⇒ ``None``）。"""
    if not (run_id or "").strip():
        return None
    _storage.ensure_schema()
    with _storage._tx() as conn:
        row = conn.execute(
            "SELECT * FROM cron_run_artifacts WHERE run_id = ?", (run_id,)
        ).fetchone()
    return dict(row) if row is not None else None


def snapshot_of(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """产物记录 → 冻结快照（解析失败 ⇒ ``None``，调用方按不可用处理）。"""
    raw = (record or {}).get("snapshot_json")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def verify_frozen_artifact(record: dict[str, Any] | None) -> tuple[bool, str, str]:
    """重试前的再核对（**不覆盖**旧产物）。

    Returns:
        ``(ok, error_code, error_summary)`` —— ok=False 时错误码来自产物稳定短码集合。
    """
    if not record:
        return False, ERROR_ARTIFACT_UNVERIFIED, "本轮没有冻结的产物 · no frozen artifact"
    if str(record.get("status") or "") != ARTIFACT_VERIFIED:
        return (
            False,
            ERROR_ARTIFACT_UNVERIFIED,
            f"产物未通过校验 · artifact status={record.get('status')}",
        )
    kind = str(record.get("kind") or "")
    if kind == KIND_FILE:
        raw_path = str(record.get("ref") or "").strip()
        if not raw_path:
            return False, ERROR_ARTIFACT_MISSING, "hybrid 产物缺路径 · empty artifact ref"
        path = Path(raw_path).expanduser()
        if not path.exists():
            return False, ERROR_ARTIFACT_MISSING, f"产物文件不存在 · missing: {raw_path}"
        try:
            digest = sha256_file(path)
        except OSError as exc:
            return False, ERROR_ARTIFACT_UNREADABLE, f"产物不可读 · unreadable: {exc}"
        if digest != str(record.get("digest") or ""):
            return (
                False, ERROR_ARTIFACT_DIGEST_MISMATCH,
                f"产物 digest 不一致 · digest mismatch: {raw_path}",
            )
        return True, "", ""
    # inline：用冻结的 snapshot_json 重算 digest（防篡改/防半写）
    raw = record.get("snapshot_json")
    if not raw:
        return False, ERROR_ARTIFACT_MISSING, "产物快照缺失 · empty snapshot"
    if sha256_text(str(raw)) != str(record.get("digest") or ""):
        return False, ERROR_ARTIFACT_DIGEST_MISMATCH, "产物快照 digest 不一致 · snapshot digest mismatch"
    return True, "", ""


def mark_artifact_failure(run_id: str, code: str, summary: str = "") -> None:
    """把 run 级的产物/交付标记成失败（**不改** ``cron_run_artifacts`` 里的旧产物）。"""
    if not (run_id or "").strip():
        return
    now = _ts()
    try:
        with _storage._tx() as conn:
            conn.execute(
                "UPDATE cron_run_log SET artifact_status = ?, delivery_status = ?, "
                "delivery_error_code = ?, delivery_error_summary = ?, delivery_updated_at = ? "
                "WHERE run_id = ?",
                (
                    ARTIFACT_FAILED, DELIVERY_FAILED, str(code),
                    redact_secrets(summary or code, 300), now, run_id,
                ),
            )
    except Exception as exc:  # noqa: BLE001 - 标记失败只影响读面
        logger.warning("产物失败标记写入失败 · mark artifact failure failed: %s", exc)


# ── 运行级摘要 / 读面辅助 ────────────────────────────────────────


def _run_log_row(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM cron_run_log WHERE run_id = ? ORDER BY id DESC LIMIT 1", (run_id,)
    ).fetchone()
    return dict(row) if row is not None else None


def get_run_outcome(run_id: str) -> dict[str, Any] | None:
    """读 ``cron_run_log`` 的三阶段列（owner / outcome_version / artifact / delivery）。"""
    if not (run_id or "").strip():
        return None
    _storage.ensure_schema()
    with _storage._tx() as conn:
        return _run_log_row(conn, run_id)


def set_run_delivery(
    run_id: str, status: str, *, error_code: str | None = None, error_summary: str | None = None,
) -> None:
    """只更新 run 级投递列（无 attempt 的路径：目标不可用 / 产物未验证 / 预算超限）。"""
    if not (run_id or "").strip():
        return
    try:
        with _storage._tx() as conn:
            conn.execute(
                "UPDATE cron_run_log SET delivery_status = ?, delivery_error_code = ?, "
                "delivery_error_summary = ?, delivery_updated_at = ? WHERE run_id = ?",
                (
                    str(status), (error_code or None),
                    (redact_secrets(error_summary, 300) if error_summary else None),
                    _ts(), run_id,
                ),
            )
    except Exception as exc:  # noqa: BLE001 - 读面标记失败不影响主流程
        logger.warning("run 投递状态写入失败 · set_run_delivery failed: %s", exc)


# ── 交付 attempt ─────────────────────────────────────────────────


@contextmanager
def _immediate_tx() -> Iterator[sqlite3.Connection]:
    """``BEGIN IMMEDIATE`` 短事务（非网络调用期间使用；网络调用期间不持事务）。"""
    conn = _storage._connect()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def compute_dedupe_key(run_id: str, target: str) -> str:
    """稳定幂等键：同一 run + 同一目标**多次重试复用同一个键**。"""
    return f"cron-delivery:{run_id}:{target}"


def effective_attempt_status(row: dict[str, Any], *, now: datetime | None = None) -> str:
    """读侧有效状态。

    - ``pending`` 超过租约（300s）⇒ ``unknown``（进程崩溃残留，**不自动重发**）
    - ``unknown`` 已对账时，汇总口径按观察结论折算：``not_delivered`` → ``failed``、
      ``delivered`` → ``provider_accepted``（attempt 行本身仍是 ``unknown``，
      **不把 unknown 改写成 confirmed**）
    """
    status = str(row.get("status") or "")
    if status == ATTEMPT_PENDING:
        created = _parse_ts(row.get("created_at"))
        if created is not None:
            now_dt = now or _storage._now()
            if (now_dt - created).total_seconds() >= PENDING_LEASE_SECONDS:
                return ATTEMPT_UNKNOWN
        return status
    if status == ATTEMPT_UNKNOWN:
        reconcile = str(row.get("reconcile_outcome") or "")
        if reconcile == RECONCILE_NOT_DELIVERED:
            return ATTEMPT_FAILED
        if reconcile == RECONCILE_DELIVERED:
            return ATTEMPT_PROVIDER_ACCEPTED
    return status


def summarize_statuses(statuses: list[str]) -> str:
    """run 级 ``delivery_status`` 汇总（design §4.2）。"""
    if not statuses:
        return DELIVERY_NOT_APPLICABLE
    seen = set(statuses)
    if ATTEMPT_PENDING in seen:
        return DELIVERY_PENDING
    if seen == {ATTEMPT_CONFIRMED}:
        return DELIVERY_CONFIRMED
    if seen <= {ATTEMPT_CONFIRMED, ATTEMPT_PROVIDER_ACCEPTED}:
        return DELIVERY_PROVIDER_ACCEPTED
    success = len(seen & {ATTEMPT_CONFIRMED, ATTEMPT_PROVIDER_ACCEPTED})
    if ATTEMPT_UNKNOWN in seen and ATTEMPT_FAILED not in seen and not success:
        # 只有 unknown（无成功、无 failed）⇒ unknown：不宣称 partial，也不冒充 failed
        return DELIVERY_UNKNOWN
    if seen & {ATTEMPT_FAILED, ATTEMPT_UNKNOWN}:
        # 混合成功与失败/未知 ⇒ partial；无成功时 failed > unknown（已知失败更确定）
        if success:
            return DELIVERY_PARTIAL
        return DELIVERY_FAILED if ATTEMPT_FAILED in seen else DELIVERY_UNKNOWN
    return DELIVERY_NOT_APPLICABLE


def _attempt_dict(row: sqlite3.Row | dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    data = dict(row)
    data["effective_status"] = effective_attempt_status(data, now=now)
    return data


def get_attempt(attempt_id: int) -> dict[str, Any] | None:
    _storage.ensure_schema()
    with _storage._tx() as conn:
        row = conn.execute(
            "SELECT * FROM cron_delivery_attempts WHERE id = ?", (int(attempt_id),)
        ).fetchone()
    return _attempt_dict(row) if row is not None else None


def list_attempts(run_id: str, *, target: str = "", limit: int = 50) -> list[dict[str, Any]]:
    """列一轮的 attempt（按 attempt_no 升序；可选按目标过滤）。"""
    if not (run_id or "").strip():
        return []
    _storage.ensure_schema()
    now_dt = _storage._now()
    with _storage._tx() as conn:
        if target:
            rows = conn.execute(
                "SELECT * FROM cron_delivery_attempts WHERE run_id = ? AND target = ? "
                "ORDER BY attempt_no ASC, id ASC LIMIT ?",
                (run_id, target, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM cron_delivery_attempts WHERE run_id = ? "
                "ORDER BY target ASC, attempt_no ASC, id ASC LIMIT ?",
                (run_id, int(limit)),
            ).fetchall()
    return [_attempt_dict(r, now=now_dt) for r in rows]


def latest_attempts(run_id: str) -> dict[str, dict[str, Any]]:
    """每个目标的最新 attempt（run 级汇总的输入）。"""
    if not (run_id or "").strip():
        return {}
    _storage.ensure_schema()
    now_dt = _storage._now()
    with _storage._tx() as conn:
        rows = conn.execute(
            """SELECT a.* FROM cron_delivery_attempts a
               JOIN (SELECT target, MAX(attempt_no) AS m FROM cron_delivery_attempts
                     WHERE run_id = ? GROUP BY target) latest
                 ON a.target = latest.target AND a.attempt_no = latest.m
               WHERE a.run_id = ?
               ORDER BY a.target ASC""",
            (run_id, run_id),
        ).fetchall()
    return {str(r["target"]): _attempt_dict(r, now=now_dt) for r in rows}


def latest_attempt(run_id: str, target: str) -> dict[str, Any] | None:
    return latest_attempts(run_id).get(str(target))


def _summarize_in_tx(
    conn: sqlite3.Connection, run_id: str,
) -> tuple[str, str | None, str | None]:
    """（事务内）按所有目标的最新 attempt 汇总 run 级投递状态 + 错误摘要。"""
    rows = conn.execute(
        """SELECT a.* FROM cron_delivery_attempts a
           JOIN (SELECT target, MAX(attempt_no) AS m FROM cron_delivery_attempts
                 WHERE run_id = ? GROUP BY target) latest
             ON a.target = latest.target AND a.attempt_no = latest.m
           WHERE a.run_id = ? ORDER BY a.target ASC""",
        (run_id, run_id),
    ).fetchall()
    now_dt = _storage._now()
    statuses: list[str] = []
    err_row: sqlite3.Row | None = None
    for row in rows:
        eff = effective_attempt_status(dict(row), now=now_dt)
        statuses.append(eff)
        if eff in (ATTEMPT_FAILED, ATTEMPT_UNKNOWN) and err_row is None:
            err_row = row
    summary = summarize_statuses(statuses)
    if summary in (DELIVERY_FAILED, DELIVERY_UNKNOWN, DELIVERY_PARTIAL) and err_row is not None:
        return (
            summary,
            str(err_row["error_code"] or "") or None,
            redact_secrets(err_row["error_summary"] or "", 300) or None,
        )
    return summary, None, None


def attempts_used(run_id: str, target: str) -> int:
    """该目标已用掉几次 attempt（= 最大 attempt_no）。"""
    if not (run_id or "").strip():
        return 0
    _storage.ensure_schema()
    with _storage._tx() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(attempt_no), 0) AS m FROM cron_delivery_attempts "
            "WHERE run_id = ? AND target = ?",
            (run_id, target),
        ).fetchone()
    return int(row["m"] or 0) if row is not None else 0


def create_attempt(
    *,
    job_id: str,
    run_id: str,
    target: str,
    owner: str = "",
    channel: str = "",
    dedupe_key: str = "",
) -> dict[str, Any]:
    """在 ``BEGIN IMMEDIATE`` 短事务里建一条 ``pending`` attempt。

    Raises:
        OutcomeError: ``delivery_in_progress``（同 dedupe_key 已有活跃 attempt）、
            ``delivery_retry_limit``（超过 5 次）、``delivery_already_delivered``。
    """
    if not (run_id or "").strip() or not (target or "").strip():
        raise OutcomeError(ERROR_DELIVERY_TARGET_UNAVAILABLE, "run_id / target 不能为空")
    _storage.ensure_schema()
    key = dedupe_key or compute_dedupe_key(run_id, target)
    now = _ts()
    try:
        with _immediate_tx() as conn:
            active = conn.execute(
                "SELECT id, status FROM cron_delivery_attempts WHERE dedupe_key = ? "
                "AND status IN ('pending', 'provider_accepted', 'confirmed') LIMIT 1",
                (key,),
            ).fetchone()
            if active is not None:
                if str(active["status"]) == ATTEMPT_PENDING:
                    raise OutcomeError(ERROR_DELIVERY_IN_PROGRESS, f"attempt {active['id']} 仍在进行中")
                raise OutcomeError(
                    ERROR_DELIVERY_ALREADY_DELIVERED,
                    f"attempt {active['id']} 已处于 {active['status']}",
                )
            row = conn.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) AS m FROM cron_delivery_attempts "
                "WHERE run_id = ? AND target = ?",
                (run_id, target),
            ).fetchone()
            next_no = int(row["m"] or 0) + 1
            if next_no > MAX_ATTEMPTS_PER_TARGET:
                raise OutcomeError(
                    ERROR_DELIVERY_RETRY_LIMIT,
                    f"attempt 已达上限 {MAX_ATTEMPTS_PER_TARGET} 次 · retry limit",
                )
            cur = conn.execute(
                """INSERT INTO cron_delivery_attempts
                   (job_id, run_id, owner, target, channel, dedupe_key, attempt_no, status,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(job_id or ""), run_id, str(owner or ""), target, str(channel or ""),
                    key, next_no, ATTEMPT_PENDING, now, now,
                ),
            )
            attempt_id = int(cur.lastrowid or 0)
            # run 级：有 attempt 且仍 pending ⇒ pending
            conn.execute(
                "UPDATE cron_run_log SET delivery_status = ?, delivery_updated_at = ? "
                "WHERE run_id = ?",
                (DELIVERY_PENDING, now, run_id),
            )
    except sqlite3.IntegrityError:
        # 唯一索引兜底（并发双发）—— 当作出进行中处理
        raise OutcomeError(ERROR_DELIVERY_IN_PROGRESS, "同一 dedupe_key 已有活跃 attempt") from None
    attempt = get_attempt(attempt_id)
    if attempt is None:  # pragma: no cover - 刚插入必可读
        raise OutcomeError(ERROR_ATTEMPT_NOT_FOUND, f"attempt {attempt_id} 读写失败")
    return attempt


def finish_attempt(
    attempt_id: int,
    *,
    status: str,
    provider_message_id: str = "",
    error_code: str = "",
    error_summary: str = "",
) -> dict[str, Any]:
    """把 attempt 落到终态 + 同事务更新 run 级汇总（旧 attempt 不动）。"""
    if status not in ATTEMPT_STATUSES:
        raise OutcomeError(ERROR_INVALID_OUTCOME, f"未知 attempt 状态: {status!r}")
    _storage.ensure_schema()
    now = _ts()
    try:
        with _immediate_tx() as conn:
            row = conn.execute(
                "SELECT * FROM cron_delivery_attempts WHERE id = ?", (int(attempt_id),)
            ).fetchone()
            if row is None:
                raise OutcomeError(ERROR_ATTEMPT_NOT_FOUND, f"attempt {attempt_id} 不存在")
            if str(row["status"]) != ATTEMPT_PENDING:
                # 已终态不覆盖（重复收尾幂等）
                return _attempt_dict(row)
            accepted_at = now if status in (ATTEMPT_PROVIDER_ACCEPTED, ATTEMPT_CONFIRMED) else None
            confirmed_at = now if status == ATTEMPT_CONFIRMED else None
            conn.execute(
                "UPDATE cron_delivery_attempts SET status = ?, provider_message_id = ?, "
                "error_code = ?, error_summary = ?, accepted_at = ?, confirmed_at = ?, "
                "updated_at = ? WHERE id = ?",
                (
                    status,
                    (str(provider_message_id) or None),
                    (str(error_code) or None),
                    (redact_secrets(error_summary, 300) if error_summary else None),
                    accepted_at, confirmed_at, now, int(attempt_id),
                ),
            )
            summary, err_code, err_summary = _summarize_in_tx(conn, str(row["run_id"]))
            conn.execute(
                "UPDATE cron_run_log SET delivery_status = ?, delivery_error_code = ?, "
                "delivery_error_summary = ?, delivery_updated_at = ? WHERE run_id = ?",
                (summary, err_code, err_summary, now, str(row["run_id"])),
            )
    except OutcomeError:
        raise
    result = get_attempt(int(attempt_id))
    if result is None:  # pragma: no cover
        raise OutcomeError(ERROR_ATTEMPT_NOT_FOUND, f"attempt {attempt_id} 不存在")
    return result


def reconcile_attempt(
    attempt_id: int, *, outcome: str, note: str = "", actor: str = "user",
) -> dict[str, Any]:
    """人工/适配器对账：只写 ``reconcile_*`` 字段，**不改** ``status``。

    仅 ``unknown``（含超时 ``pending``）可对账；其余状态拒绝
    ``delivery_not_reconcilable``。``delivered`` 之后重试被判 ``delivery_already_delivered``，
    ``not_delivered`` 之后允许重试（同一 ``dedupe_key``，``attempt_no + 1``）。
    """
    if outcome not in RECONCILE_OUTCOMES:
        raise OutcomeError(ERROR_INVALID_OUTCOME, f"未知对账结论: {outcome!r}")
    _storage.ensure_schema()
    now = _ts()
    try:
        with _immediate_tx() as conn:
            row = conn.execute(
                "SELECT * FROM cron_delivery_attempts WHERE id = ?", (int(attempt_id),)
            ).fetchone()
            if row is None:
                raise OutcomeError(ERROR_ATTEMPT_NOT_FOUND, f"attempt {attempt_id} 不存在")
            data = dict(row)
            eff = effective_attempt_status(data)
            if eff != ATTEMPT_UNKNOWN:
                raise OutcomeError(
                    ERROR_DELIVERY_NOT_RECONCILABLE,
                    f"只能对 unknown（或超时 pending）attempt 对账，当前 status={data.get('status')}",
                )
            conn.execute(
                "UPDATE cron_delivery_attempts SET reconcile_outcome = ?, reconcile_note = ?, "
                "reconciled_by = ?, reconciled_at = ?, updated_at = ? WHERE id = ?",
                (
                    outcome, (redact_secrets(note, 300) if note else None),
                    str(actor or "user"), now, now, int(attempt_id),
                ),
            )
            summary, err_code, err_summary = _summarize_in_tx(conn, str(row["run_id"]))
            conn.execute(
                "UPDATE cron_run_log SET delivery_status = ?, delivery_error_code = ?, "
                "delivery_error_summary = ?, delivery_updated_at = ? WHERE run_id = ?",
                (summary, err_code, err_summary, now, str(row["run_id"])),
            )
    except OutcomeError:
        raise
    result = get_attempt(int(attempt_id))
    if result is None:  # pragma: no cover
        raise OutcomeError(ERROR_ATTEMPT_NOT_FOUND, f"attempt {attempt_id} 不存在")
    return result


def classify_delivery(ok: bool, *, confirmed: bool = False, error_kind: str = "") -> str:
    """通道结果 → attempt 终态（``confirmed`` / ``provider_accepted`` / ``unknown`` / ``failed``）。"""
    if ok:
        return ATTEMPT_CONFIRMED if confirmed else ATTEMPT_PROVIDER_ACCEPTED
    if str(error_kind or "") == "unknown":
        return ATTEMPT_UNKNOWN
    return ATTEMPT_FAILED


def attempt_error_fields(status: str, error: Any = "") -> tuple[str, str]:
    """attempt 终态 → ``(error_code, error_summary)``（稳定短码，摘要脱敏）。"""
    text = redact_secrets(error, 300) if error else ""
    if status == ATTEMPT_FAILED:
        return (ERROR_DELIVERY_REJECTED, text or "投递被拒 · delivery rejected")
    if status == ATTEMPT_UNKNOWN:
        return (ERROR_DELIVERY_UNKNOWN, text or "投递结果不可判定 · delivery result unknown")
    return ("", "")


def retry_gate(run_id: str, target: str) -> tuple[bool, str]:
    """重试门禁：最新 attempt 的状态决定能不能再发一轮。

    Returns:
        ``(allowed, code)`` —— allowed=False 时 code 是拒绝原因。
    """
    latest = latest_attempt(run_id, target)
    if latest is None:
        return True, ""
    eff = str(latest.get("effective_status") or "")
    if eff in (ATTEMPT_CONFIRMED, ATTEMPT_PROVIDER_ACCEPTED):
        return False, ERROR_DELIVERY_ALREADY_DELIVERED
    if eff == ATTEMPT_PENDING:
        return False, ERROR_DELIVERY_IN_PROGRESS
    if eff == ATTEMPT_UNKNOWN:
        reconcile = str(latest.get("reconcile_outcome") or "")
        if reconcile == RECONCILE_DELIVERED:
            return False, ERROR_DELIVERY_ALREADY_DELIVERED
        if reconcile != RECONCILE_NOT_DELIVERED:
            return False, ERROR_DELIVERY_RECONCILE_REQUIRED
        return True, ""
    # failed ⇒ 可重试（次数上限由 create_attempt 把关）
    return True, ""
