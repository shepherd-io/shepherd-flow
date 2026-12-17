"""子 run 唤醒收件箱（0.3.0 · S2c1）—— 父 run 的 wake inbox 领域逻辑。

Design: docs/design/agent-branches.md §18.2（状态是唯一真相：终态 / 可操作 waiting
写 event，按 ``parent_run_id`` 投递父 run wake inbox；可重放、可去重）

职责：

- **投递**（:func:`deliver_for_run`）：子 run 进入终态（``succeeded`` / ``failed`` /
  ``cancelled``）或可操作 waiting（``needs_input`` / ``approval`` / ``budget_exhausted``）
  时，把该事件投进父 run 的收件箱；唯一键 ``(run_id, source_run_id, event_id)``
  兜底去重（重试 / 重复写入幂等）。
- **补齐**（:func:`backfill_for_parent`）：父 run 崩溃恢复（claim / resume）时按
  ``parent_run_id`` 扫子 run 终态 / waiting，补投缺失的 inbox 行（去重、可重放）。
- **读取**（:func:`inbox`）：默认只返回未 ack；``include_consumed=True`` 返回全部。
- **ack**（:func:`ack`）：按 wake_id 或全部 ack（只作用于本 run 的行）。
- **消费**（:func:`mark_consumed`）：接收方 claim / resume 时给未消费行写
  ``consumed_at_ms``。

边界：payload 只放摘要事实（状态 / waiting_reason / attempt no / error_code），
截断 + 密钥模式脱敏；不放 CoT、不放完整对话、不放路由内部与密钥。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_run_context as context_sel

#: 触发唤醒的 run 状态集合（终态 + 可操作 waiting）。
WAKE_KINDS: tuple[str, ...] = (
    "run.succeeded",
    "run.failed",
    "run.cancelled",
    "run.waiting",
)
TERMINAL_STATUSES: tuple[str, ...] = ("succeeded", "failed", "cancelled")
ACTIONABLE_WAITING_REASONS: tuple[str, ...] = (
    "needs_input",
    "approval",
    "budget_exhausted",
)
#: payload 允许携带的摘要键（白名单：多一个都不落库）。
_PAYLOAD_KEYS: tuple[str, ...] = (
    "status",
    "previous_status",
    "waiting_reason",
    "attempt_id",
    "attempt_no",
    "attempt_status",
    "error_code",
    "error_summary",
    "reason",
    "cascade",
    "parent_run_id",
)
_MAX_PAYLOAD_TEXT = 200


def is_wake_state(status: str, waiting_reason: str) -> bool:
    """该状态是否应唤醒父 run（终态，或等待原因属于可操作三档）。"""
    text = str(status or "").strip()
    if text in TERMINAL_STATUSES:
        return True
    return text == "waiting" and str(waiting_reason or "").strip() in ACTIONABLE_WAITING_REASONS


def _scrub(value: Any) -> Any:
    """摘要值脱敏：长串截断 + 命中密钥模式整段替换成 ``[redacted]``。"""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    text = str(value)
    if context_sel.detect_secret_pattern(text):
        return "[redacted]"
    if len(text) > _MAX_PAYLOAD_TEXT:
        return text[:_MAX_PAYLOAD_TEXT]
    return text


def sanitize_payload(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """只保留白名单摘要键，并逐值脱敏。"""
    source = dict(payload or {})
    return {key: _scrub(source[key]) for key in _PAYLOAD_KEYS if key in source}


def visible_run(conn: sqlite3.Connection, run_id: str, viewer_uid: str) -> dict[str, Any] | None:
    """owner 隔离取 run：``owner_uid`` 或 ``created_by_uid`` 是调用方本人才可见。"""
    uid = str(viewer_uid or "").strip()
    if not uid:
        return None
    run = store.get_run(conn, str(run_id or ""))
    if run is None:
        return None
    if str(run.get("owner_uid") or "") != uid and str(run.get("created_by_uid") or "") != uid:
        return None
    return run


def deliver_for_run(
    conn: sqlite3.Connection,
    run: Mapping[str, Any],
    *,
    event_id: str,
    kind: str,
    payload: Mapping[str, Any] | None = None,
    now_ms: int,
    commit: bool = False,
) -> dict[str, Any] | None:
    """把子 run 的一条终态 / waiting 事件投进父 run 的 wake inbox。

    - 无 ``parent_run_id``（根 run）⇒ 不投递，返回 ``None``；
    - 父 run 不存在（悬空引用）⇒ 不投递（不写坏 FK）；
    - 重复（同一 ``(run_id, source_run_id, event_id)``）⇒ ``None``（去重）。
    """
    parent_id = str(run.get("parent_run_id") or "").strip()
    if not parent_id:
        return None
    if not guard.has_table(conn, "agent_wake_inbox") or not guard.has_table(conn, "agent_runs"):
        return None
    if store.get_run(conn, parent_id) is None:
        return None
    return store.insert_wake(
        conn,
        run_id=parent_id,
        source_run_id=str(run.get("run_id") or ""),
        event_id=str(event_id or ""),
        kind=str(kind or ""),
        payload=sanitize_payload(payload),
        now_ms=int(now_ms),
        commit=commit,
    )


def backfill_for_parent(
    conn: sqlite3.Connection,
    parent_run_id: str,
    *,
    now_ms: int,
    commit: bool = False,
) -> int:
    """父崩溃恢复：扫 ``parent_run_id`` 下终态 / waiting 的子 run，补投缺失 inbox。

    幂等、可重放（唯一键去重）：已投过的事件不重复；没有对应事件的子 run 也
    按 ``event_id=''`` 兜底投一条（同源只落一行），不静默丢终态。返回新插入行数。
    """
    if not guard.has_table(conn, "agent_wake_inbox") or not guard.has_table(conn, "agent_runs"):
        return 0
    rows = conn.execute(
        "SELECT * FROM agent_runs WHERE parent_run_id = ? ORDER BY created_at_ms ASC, run_id ASC",
        (str(parent_run_id),),
    ).fetchall()
    inserted = 0
    for row in rows:
        child = store.run_to_dict(row)
        status = str(child.get("status") or "")
        waiting_reason = str(child.get("waiting_reason") or "")
        if not is_wake_state(status, waiting_reason):
            continue
        kind = f"run.{status}"
        event_id = ""
        payload: dict[str, Any] = {
            "status": status,
            "waiting_reason": waiting_reason,
        }
        if guard.has_table(conn, "agent_events"):
            event_row = conn.execute(
                "SELECT * FROM agent_events WHERE run_id = ? AND event_type = ?"
                " ORDER BY seq DESC LIMIT 1",
                (str(child["run_id"]), kind),
            ).fetchone()
            if event_row is not None:
                event = store.event_to_dict(event_row)
                event_id = str(event.get("event_id") or "")
                if isinstance(event.get("payload"), Mapping):
                    payload = dict(event["payload"])
        got = deliver_for_run(
            conn,
            child,
            event_id=event_id,
            kind=kind,
            payload=payload,
            now_ms=int(now_ms),
            commit=False,
        )
        if got is not None:
            inserted += 1
    if commit:
        conn.commit()
    return inserted


def inbox(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    include_consumed: bool = False,
    limit: int = 200,
) -> dict[str, Any]:
    """读取接收方 run 的收件箱（默认未 ack；``include_consumed`` 含已消费 / 已 ack）。"""
    items = store.list_wake_inbox(
        conn, run_id, include_consumed=include_consumed, limit=limit
    )
    return {
        "run_id": str(run_id),
        "items": items,
        "pending_count": store.count_pending_wake(conn, run_id),
    }


def ack(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    wake_ids: Iterable[str] | None = None,
    ack_all: bool = False,
    now_ms: int,
    commit: bool = False,
) -> dict[str, Any]:
    """按 wake_id 或全部 ack（只作用于本 run 的行）。"""
    outcome = store.ack_wake_inbox(
        conn,
        run_id,
        wake_ids=wake_ids,
        ack_all=ack_all,
        now_ms=int(now_ms),
        commit=commit,
    )
    return {"run_id": str(run_id), **outcome}


def mark_consumed(
    conn: sqlite3.Connection, run_id: str, *, now_ms: int, commit: bool = False
) -> int:
    """接收方 claim / resume 时消费收件箱（只写 ``consumed_at_ms``）。"""
    return store.mark_wake_consumed(conn, run_id, now_ms=int(now_ms), commit=commit)


__all__ = [
    "ACTIONABLE_WAITING_REASONS",
    "TERMINAL_STATUSES",
    "WAKE_KINDS",
    "ack",
    "backfill_for_parent",
    "deliver_for_run",
    "inbox",
    "is_wake_state",
    "mark_consumed",
    "sanitize_payload",
    "visible_run",
]
