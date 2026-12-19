"""handoff candidate delta 的沉淀队列（0.3.1 · L3）。

子智能体在结构化 handoff 里提交**候选**（技能 / 记忆 / 经验），但它们**只有验收
通过后**才允许进入 ``run.owner_profile`` 的沉淀队列：

```
handoff manifest.candidate_delta（随 handoff 持久化，提交时**不入队**）
   │
   ▼  验收结论 verdict=pass ⇒ branch accepted（``flow/agent_branch_acceptance``）
enqueue_handoff_delta(owner_profile=run.owner_profile, …)
   ├─ 技能  → 既有 ``skill_candidates``（L1 promoter / 复盘继续消费）
   ├─ 记忆  → ``candidate_delta_items``（kind=memory，待复盘消费；**不**直接写记忆）
   └─ 经验  → ``candidate_delta_items``（kind=experience，待复盘消费）
   ＋ ``candidate_delta_enqueues`` 台账：同一 (profile_id, delivery_id) 幂等
```

四条边界：

1. **只取 ``run.owner_profile``**：空 profile fail closed（``failed`` +
   ``owner_profile_missing``），**不**回退到当前进程 profile、不跨 profile 读写。
2. **同一 handoff 幂等**：台账 ``status=enqueued`` 后再调用只会返回
   ``enqueued / deduplicated=True``，不新增行、不涨 ``session_count``。
3. **入队失败不影响验收**：本模块公开入口**不抛异常**（返回 ``failed`` + 可重试
   的台账状态）；调用方据此留事件，但不得回滚验收或合并结果。
4. **不直接生成 L3 技能 / 不写共享记忆**：技能只进 L1 既有候选队列；记忆 / 经验
   只进候选队列等待复盘消费。

存储：``memory.db`` 自愈建表（``CREATE TABLE IF NOT EXISTS``，只加不删），
不改 ``memory_schema_max``、不改 ``flow.db`` schema。

Design: docs/design/learning-loop.md §6.7
Design: docs/design/agent-branches.md §14
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from datetime import datetime
from typing import Any, Mapping, Optional

from ..paths import get_memory_db_path
from .profile_scope import clean_profile_id
from .skill_candidates import SkillCandidateDraft, SkillCandidateQueue, session_digest

logger = logging.getLogger(__name__)

#: 入队结果状态（对 observable 的稳定字面量）。
STATUS_ENQUEUED = "enqueued"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"

#: 候选类别（与 manifest ``candidate_delta`` 三类键同名）。
KIND_SKILL = "skills"
KIND_MEMORY = "memories"
KIND_EXPERIENCE = "experiences"
KINDS: tuple[str, ...] = (KIND_SKILL, KIND_MEMORY, KIND_EXPERIENCE)

#: 来源标记（写进 ``skill_candidates.source``）。
SOURCE_HANDOFF = "handoff"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS candidate_delta_items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id   TEXT    NOT NULL,
    kind         TEXT    NOT NULL,
    item_key     TEXT    NOT NULL,
    payload_json TEXT    NOT NULL DEFAULT '{}',
    evidence     TEXT    NOT NULL DEFAULT '',
    source       TEXT    NOT NULL DEFAULT 'handoff',
    delivery_id  TEXT    NOT NULL DEFAULT '',
    run_id       TEXT    NOT NULL DEFAULT '',
    branch_id    TEXT    NOT NULL DEFAULT '',
    acceptance_id TEXT   NOT NULL DEFAULT '',
    status       TEXT    NOT NULL DEFAULT 'pending',
    created_at   TEXT    NOT NULL DEFAULT '',
    updated_at   TEXT    NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_candidate_delta_items_key
    ON candidate_delta_items(profile_id, kind, item_key, delivery_id);
CREATE INDEX IF NOT EXISTS idx_candidate_delta_items_profile
    ON candidate_delta_items(profile_id, kind, status);

CREATE TABLE IF NOT EXISTS candidate_delta_enqueues (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id        TEXT    NOT NULL,
    delivery_id       TEXT    NOT NULL,
    run_id            TEXT    NOT NULL DEFAULT '',
    branch_id         TEXT    NOT NULL DEFAULT '',
    acceptance_id     TEXT    NOT NULL DEFAULT '',
    delta_digest      TEXT    NOT NULL DEFAULT '',
    status            TEXT    NOT NULL DEFAULT '',
    reason            TEXT    NOT NULL DEFAULT '',
    detail_json       TEXT    NOT NULL DEFAULT '{}',
    skills_count      INTEGER NOT NULL DEFAULT 0,
    memories_count    INTEGER NOT NULL DEFAULT 0,
    experiences_count INTEGER NOT NULL DEFAULT 0,
    attempts          INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT    NOT NULL DEFAULT '',
    updated_at        TEXT    NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_candidate_delta_enqueues_key
    ON candidate_delta_enqueues(profile_id, delivery_id);
"""

#: 台账里的计数列（kind → 列名）。
_COUNT_COLUMNS = {
    KIND_SKILL: "skills_count",
    KIND_MEMORY: "memories_count",
    KIND_EXPERIENCE: "experiences_count",
}


def _stamp(now_ms: Optional[int] = None) -> str:
    if now_ms is None:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        return datetime.fromtimestamp(int(now_ms) / 1000.0).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except Exception:  # noqa: BLE001 - 时间戳异常不该阻断入队
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def delta_digest(delta: Mapping[str, Any]) -> str:
    """candidate delta 的稳定摘要（审计用；不进队列去重判据）。"""
    encoded = json.dumps(
        dict(delta), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _delta_items(delta: Any) -> Optional[list[tuple[str, str, dict[str, Any]]]]:
    """把已校验的 delta 摊平成 ``(kind, item_key, entry)``；形状非法 ⇒ ``None``。"""
    if delta is None:
        return []
    if not isinstance(delta, Mapping):
        return None
    out: list[tuple[str, str, dict[str, Any]]] = []
    for kind in KINDS:
        values = delta.get(kind, [])
        if values is None:
            values = []
        if not isinstance(values, (list, tuple)):
            return None
        for item in values:
            if not isinstance(item, Mapping):
                return None
            entry = dict(item)
            if kind == KIND_SKILL:
                key = str(entry.get("pattern") or "").strip()
            elif kind == KIND_MEMORY:
                key = str(entry.get("key") or "").strip()
            else:
                key = " ".join(str(entry.get("title") or "").lower().split())
            if not key:
                return None
            out.append((kind, key, entry))
    return out


def _connect(db_path: str) -> sqlite3.Connection:
    """自开连接 + 幂等建表（自愈，只加不删）。"""
    path = os.path.expanduser(db_path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    conn.commit()
    return conn


def _resolve_db_path(db_path: str = "") -> str:
    if db_path and str(db_path).strip():
        return os.path.expanduser(str(db_path))
    return get_memory_db_path()


def _blank_result(pid: str, did: str) -> dict[str, Any]:
    return {
        "status": STATUS_SKIPPED,
        "reason": "",
        "profile_id": pid,
        "delivery_id": did,
        "skills": 0,
        "memories": 0,
        "experiences": 0,
        "deduplicated": False,
    }


def _ledger_counts(row: Mapping[str, Any]) -> dict[str, int]:
    return {
        "skills": int(row["skills_count"] or 0),
        "memories": int(row["memories_count"] or 0),
        "experiences": int(row["experiences_count"] or 0),
    }


def _write_ledger(
    conn: sqlite3.Connection,
    *,
    pid: str,
    did: str,
    run_id: str,
    branch_id: str,
    acceptance_id: str,
    digest: str,
    status: str,
    reason: str,
    counts: Mapping[str, int],
    detail: Mapping[str, Any],
    now: str,
) -> None:
    """台账 upsert：同一 (profile_id, delivery_id) 只一行（attempts 递增）。"""
    existing = conn.execute(
        "SELECT id FROM candidate_delta_enqueues WHERE profile_id=? AND delivery_id=?",
        (pid, did),
    ).fetchone()
    detail_json = json.dumps(dict(detail), ensure_ascii=False, sort_keys=True, default=str)
    if existing is None:
        conn.execute(
            "INSERT INTO candidate_delta_enqueues"
            "(profile_id, delivery_id, run_id, branch_id, acceptance_id, delta_digest,"
            " status, reason, detail_json, skills_count, memories_count,"
            " experiences_count, attempts, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
            (
                pid, did, run_id, branch_id, acceptance_id, digest, status, reason,
                detail_json, int(counts.get("skills", 0)),
                int(counts.get("memories", 0)), int(counts.get("experiences", 0)),
                now, now,
            ),
        )
        return
    conn.execute(
        "UPDATE candidate_delta_enqueues SET status=?, reason=?, detail_json=?,"
        " skills_count=?, memories_count=?, experiences_count=?,"
        " delta_digest=CASE WHEN ? != '' THEN ? ELSE delta_digest END,"
        " acceptance_id=CASE WHEN ? != '' THEN ? ELSE acceptance_id END,"
        " attempts=attempts+1, updated_at=? WHERE id=?",
        (
            status, reason, detail_json,
            int(counts.get("skills", 0)), int(counts.get("memories", 0)),
            int(counts.get("experiences", 0)),
            digest, digest, acceptance_id, acceptance_id, now, int(existing["id"]),
        ),
    )


def enqueue_handoff_delta(
    *,
    owner_profile: Any,
    delta: Any,
    delivery_id: str,
    run_id: str = "",
    branch_id: str = "",
    acceptance_id: str = "",
    db_path: str = "",
    now_ms: Optional[int] = None,
) -> dict[str, Any]:
    """把验收通过的 handoff candidate delta 写进 owner profile 的沉淀队列。

    Args:
        owner_profile: 目标 profile（**只**取 ``run.owner_profile``；空 ⇒ fail closed）。
        delta: 已校验的 ``candidate_delta``（三类数组；空 / 缺省 ⇒ ``skipped``）。
        delivery_id: handoff 主键（去重键的一半；也是技能候选的证据指纹来源）。
        run_id / branch_id / acceptance_id: 溯源绑定（写进候选行与台账）。
        db_path: 记忆库路径（缺省 ``paths.get_memory_db_path()``；测试可显式传）。
        now_ms: 事件时间（毫秒；缺省当前时间）。

    Returns:
        ``{status: enqueued|skipped|failed, reason, profile_id, delivery_id,
        skills, memories, experiences, deduplicated}`` —— **绝不抛异常**。
    """
    pid = clean_profile_id(owner_profile)
    did = str(delivery_id or "").strip()
    result = _blank_result(pid, did)
    if not pid:
        # fail closed：绝不回退到「当前进程 profile」，也不写无归属的行。
        logger.warning(
            "[handoff-candidate-delta] empty owner_profile — refusing to enqueue "
            "(delivery=%s)", did
        )
        result.update({"status": STATUS_FAILED, "reason": "owner_profile_missing"})
        return result
    if not did:
        result.update({"status": STATUS_FAILED, "reason": "delivery_id_missing"})
        return result

    items = _delta_items(delta)
    if items is None:
        result.update({"status": STATUS_FAILED, "reason": "invalid_delta"})
        return result
    if not items:
        result.update({"status": STATUS_SKIPPED, "reason": "no_candidate_delta"})
        return result

    path = _resolve_db_path(db_path)
    now = _stamp(now_ms)
    try:
        conn = _connect(path)
    except Exception as exc:  # noqa: BLE001 - 队列不可用 ⇒ failed（不抛）
        logger.warning(
            "[handoff-candidate-delta] queue unavailable (%s): %s", path, exc
        )
        result.update(
            {"status": STATUS_FAILED, "reason": "queue_unavailable", "detail": str(exc)}
        )
        return result

    try:
        existing = conn.execute(
            "SELECT status, skills_count, memories_count, experiences_count"
            " FROM candidate_delta_enqueues WHERE profile_id=? AND delivery_id=?",
            (pid, did),
        ).fetchone()
        if existing is not None and str(existing["status"] or "") == STATUS_ENQUEUED:
            # 同一 handoff 重复验收 / 重复调用 ⇒ 幂等：不入队、不涨计数。
            result.update(
                {
                    "status": STATUS_ENQUEUED,
                    "reason": "already_enqueued",
                    "deduplicated": True,
                    **_ledger_counts(existing),
                }
            )
            return result

        counts = {kind: 0 for kind in KINDS}
        try:
            for kind, key, entry in items:
                counts[kind] += 1
                conn.execute(
                    "INSERT OR IGNORE INTO candidate_delta_items"
                    "(profile_id, kind, item_key, payload_json, evidence, source,"
                    " delivery_id, run_id, branch_id, acceptance_id, status,"
                    " created_at, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?, 'pending', ?, ?)",
                    (
                        pid, kind, key,
                        json.dumps(entry, ensure_ascii=False, sort_keys=True),
                        str(entry.get("evidence") or ""), SOURCE_HANDOFF,
                        did, str(run_id or ""), str(branch_id or ""),
                        str(acceptance_id or ""), now, now,
                    ),
                )
            # 先提交候选行（另一条连接随后写 skill_candidates，避免自锁）。
            conn.commit()

            # 技能候选 ⇒ 既有 L1 候选队列（只入队，不生成 L3 SKILL.md）。
            drafts = [
                SkillCandidateDraft(
                    pattern=str(entry["pattern"]),
                    title=str(entry.get("title") or ""),
                    trigger=str(entry.get("trigger") or ""),
                    confidence=float(entry.get("confidence") or 0.0),
                )
                for kind, _key, entry in items
                if kind == KIND_SKILL
            ]
            if drafts:
                SkillCandidateQueue(path).record(
                    drafts,
                    digest=session_digest(did, pid),
                    profile_id=pid,
                    user_id="",
                    source=SOURCE_HANDOFF,
                    source_ref=did,
                )

            _write_ledger(
                conn,
                pid=pid, did=did, run_id=str(run_id or ""),
                branch_id=str(branch_id or ""), acceptance_id=str(acceptance_id or ""),
                digest=delta_digest(dict(delta)),
                status=STATUS_ENQUEUED, reason="", counts=counts,
                detail={"source": SOURCE_HANDOFF}, now=now,
            )
            conn.commit()
            result.update({"status": STATUS_ENQUEUED, **counts})
            logger.info(
                "[handoff-candidate-delta] enqueued profile=%s delivery=%s"
                " skills=%d memories=%d experiences=%d",
                pid, did, counts[KIND_SKILL], counts[KIND_MEMORY],
                counts[KIND_EXPERIENCE],
            )
            return result
        except Exception as exc:  # noqa: BLE001 - 入队失败绝不冒泡
            reason = f"{type(exc).__name__}: {exc}"[:300]
            logger.warning(
                "[handoff-candidate-delta] enqueue failed profile=%s delivery=%s: %s",
                pid, did, exc,
            )
            _record_failure(
                path, pid=pid, did=did, run_id=str(run_id or ""),
                branch_id=str(branch_id or ""), acceptance_id=str(acceptance_id or ""),
                digest=delta_digest(dict(delta)), reason=reason, now=now,
            )
            result.update(
                {"status": STATUS_FAILED, "reason": reason, "retryable": True}
            )
            return result
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _record_failure(
    path: str,
    *,
    pid: str,
    did: str,
    run_id: str,
    branch_id: str,
    acceptance_id: str,
    digest: str,
    reason: str,
    now: str,
) -> None:
    """记录可重试的失败状态（新建连接；再失败只记日志，绝不抛）。"""
    try:
        conn = _connect(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[handoff-candidate-delta] failure ledger unavailable: %s", exc)
        return
    try:
        _write_ledger(
            conn,
            pid=pid, did=did, run_id=run_id, branch_id=branch_id,
            acceptance_id=acceptance_id, digest=digest,
            status=STATUS_FAILED, reason=reason, counts={}, detail={}, now=now,
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[handoff-candidate-delta] failure ledger write failed: %s", exc)
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


# ═══════════════════════════════════════════════════
# 读侧（运维 / 测试 / 复盘消费）
# ═══════════════════════════════════════════════════


def enqueue_state(
    profile_id: Any, delivery_id: str, *, db_path: str = ""
) -> Optional[dict[str, Any]]:
    """某 handoff 的入队台账（没有记录 / 库不可读 ⇒ ``None``）。"""
    pid = clean_profile_id(profile_id)
    did = str(delivery_id or "").strip()
    if not pid or not did:
        return None
    try:
        conn = _connect(_resolve_db_path(db_path))
    except Exception:  # noqa: BLE001
        return None
    try:
        row = conn.execute(
            "SELECT * FROM candidate_delta_enqueues WHERE profile_id=? AND delivery_id=?",
            (pid, did),
        ).fetchone()
        if row is None:
            return None
        return {
            "profile_id": row["profile_id"],
            "delivery_id": row["delivery_id"],
            "run_id": row["run_id"],
            "branch_id": row["branch_id"],
            "acceptance_id": row["acceptance_id"],
            "status": row["status"],
            "reason": row["reason"],
            "skills": int(row["skills_count"] or 0),
            "memories": int(row["memories_count"] or 0),
            "experiences": int(row["experiences_count"] or 0),
            "attempts": int(row["attempts"] or 0),
            "updated_at": row["updated_at"],
        }
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def list_delta_items(
    profile_id: Any, *, kind: str = "", limit: int = 100, db_path: str = ""
) -> list[dict[str, Any]]:
    """本 profile 的候选沉淀行（``profile_id`` 必填；空 ⇒ 空列表 fail closed）。"""
    pid = clean_profile_id(profile_id)
    if not pid:
        return []
    try:
        conn = _connect(_resolve_db_path(db_path))
    except Exception:  # noqa: BLE001
        return []
    try:
        sql = "SELECT * FROM candidate_delta_items WHERE profile_id=?"
        args: list[Any] = [pid]
        if kind:
            sql += " AND kind=?"
            args.append(str(kind))
        sql += " ORDER BY id ASC LIMIT ?"
        args.append(max(1, int(limit)))
        rows = conn.execute(sql, args).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except Exception:  # noqa: BLE001
                payload = {}
            out.append(
                {
                    "profile_id": row["profile_id"],
                    "kind": row["kind"],
                    "item_key": row["item_key"],
                    "payload": payload,
                    "evidence": row["evidence"],
                    "source": row["source"],
                    "delivery_id": row["delivery_id"],
                    "run_id": row["run_id"],
                    "branch_id": row["branch_id"],
                    "acceptance_id": row["acceptance_id"],
                    "status": row["status"],
                    "created_at": row["created_at"],
                }
            )
        return out
    except Exception:  # noqa: BLE001
        return []
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def list_failed_enqueues(
    profile_id: Any = "", *, limit: int = 50, db_path: str = ""
) -> list[dict[str, Any]]:
    """可重试的失败入队台账（按 profile 过滤；空 profile ⇒ 空列表，不跨 profile 读）。"""
    pid = clean_profile_id(profile_id)
    if not pid:
        return []
    try:
        conn = _connect(_resolve_db_path(db_path))
    except Exception:  # noqa: BLE001
        return []
    try:
        rows = conn.execute(
            "SELECT * FROM candidate_delta_enqueues"
            " WHERE profile_id=? AND status=? ORDER BY id ASC LIMIT ?",
            (pid, STATUS_FAILED, max(1, int(limit))),
        ).fetchall()
        return [
            {
                "profile_id": row["profile_id"],
                "delivery_id": row["delivery_id"],
                "reason": row["reason"],
                "attempts": int(row["attempts"] or 0),
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]
    except Exception:  # noqa: BLE001
        return []
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


__all__ = [
    "KIND_EXPERIENCE",
    "KIND_MEMORY",
    "KIND_SKILL",
    "KINDS",
    "SOURCE_HANDOFF",
    "STATUS_ENQUEUED",
    "STATUS_FAILED",
    "STATUS_SKIPPED",
    "delta_digest",
    "enqueue_handoff_delta",
    "enqueue_state",
    "list_delta_items",
    "list_failed_enqueues",
]
