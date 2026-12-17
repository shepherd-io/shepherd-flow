"""subagent run 指令消息（0.3.0 · S2c2）—— 人类 / 父 run 给 worker 的指令队列。

Design: docs/design/agent-branches.md §18.2（指令只在 checkpoint 边界投递，绝不并发推送）

职责：

- **入队**（:func:`create_message`）：仅 run owner / 父 run / 分支 owner 可发；
  ``kind`` ∈ ``instruction`` | ``note``；拒绝空白 body、超长 body、命中密钥模式的 body
  （400，不落库）；终态 run ⇒ 409 ``run_not_active``；``request_id`` 同 run 幂等。
- **读取**（:func:`list_messages`）：owner 可读；默认只返回 ``queued`` + ``delivered``
  （``status`` 可显式过滤）；不泄露其他 run；返回按状态计数。
- **边界投递**（:func:`deliver_pending`）：只在 checkpoint 创建成功（step / effect /
  manual；``dry_run`` 不投递）或 resume 成功时调用；把 ``queued`` 标成 ``delivered``
  并写 ``delivered_checkpoint_id``；同一 checkpoint 重复调用幂等（无新行 ⇒ 空列表）。
- **ack**（:func:`ack_messages`）：只允许当前 active attempt（经 lifecycle 闸门）ack；
  只能 ack 已 ``delivered`` 的消息（``queued`` ⇒ 409 ``message_not_delivered``）；
  已 acked 幂等保留首次时间；跨 run id 回报 missing。

边界：不存 CoT / 完整对话；消息 body 由发送方给出，长度上限 + 密钥模式拒绝。
事件流（append-only ``agent_events``）：``message.queued`` / ``message.delivered`` /
``message.acked``。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any, NoReturn

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_run_context as context_sel
from shepherd.flow import agent_wake_inbox as wake_inbox

# ── 稳定错误码（与 ``flow/commands.py`` / ``api/errors.py`` 同一字面量）───────

CODE_INVALID_ARGUMENT = "invalid_argument"
CODE_RUN_NOT_FOUND = "agent_run_not_found"
CODE_RUN_NOT_ACTIVE = "run_not_active"
CODE_MESSAGE_SECRET_DETECTED = "message_secret_detected"
CODE_MESSAGE_NOT_DELIVERED = "message_not_delivered"
CODE_STALE_ATTEMPT = "stale_attempt"

MESSAGE_KINDS: tuple[str, ...] = tuple(store.MESSAGE_KINDS)
MESSAGE_STATUSES: tuple[str, ...] = tuple(store.MESSAGE_STATUSES)
#: ``GET .../messages`` 默认返回的状态（未 ack 的消息）。
DEFAULT_LIST_STATUSES: tuple[str, ...] = ("queued", "delivered")
#: 消息 body 长度上限（strip 后按字符计；超限整条拒绝，不截断）。
MAX_MESSAGE_BODY_LEN = 4000
#: 读取上限（一次最多 500 行）。
MAX_LIST_LIMIT = 500

EVENT_MESSAGE_QUEUED = "message.queued"
EVENT_MESSAGE_DELIVERED = "message.delivered"
EVENT_MESSAGE_ACKED = "message.acked"

RUN_TERMINAL_STATUSES: tuple[str, ...] = ("succeeded", "failed", "cancelled")


class MessageError(ValueError):
    """消息队列领域拒绝（调用方翻译成命令失败结果 / API 错误）。"""

    def __init__(self, code: str, message: str = "", **details: Any) -> None:
        super().__init__(message or code)
        self.code = str(code)
        self.message = str(message or code)
        self.details: dict[str, Any] = {k: v for k, v in details.items() if v is not None}


def _raise(code: str, message: str = "", **details: Any) -> NoReturn:
    raise MessageError(code, message, **details)


def _sender_allowed(
    conn: sqlite3.Connection,
    run: Mapping[str, Any],
    viewer_uid: str,
    *,
    branch_owner_uid: str = "",
) -> bool:
    """发送方判定：run owner / run creator / 父 run owner 或 creator / 分支 owner。"""
    uid = str(viewer_uid or "").strip()
    if not uid:
        return False
    if str(run.get("owner_uid") or "") == uid or str(run.get("created_by_uid") or "") == uid:
        return True
    if branch_owner_uid and str(branch_owner_uid) == uid:
        return True
    parent_id = str(run.get("parent_run_id") or "").strip()
    if parent_id:
        parent = store.get_run(conn, parent_id)
        if parent is not None and (
            str(parent.get("owner_uid") or "") == uid
            or str(parent.get("created_by_uid") or "") == uid
        ):
            return True
    return False


def require_visible_run(
    conn: sqlite3.Connection,
    run_id: str,
    viewer_uid: str,
) -> dict[str, Any]:
    """owner 隔离取 run；不可见与不存在同码 404 ``agent_run_not_found``。"""
    run = wake_inbox.visible_run(conn, run_id, viewer_uid)
    if run is None:
        _raise(
            CODE_RUN_NOT_FOUND,
            f"agent_run_not_found:{run_id}",
            run_id=str(run_id or ""),
        )
    return run


def _validate_body(body: Any) -> str:
    """body 校验：字符串、非空白、长度上限、不命中密钥模式（超限 / 命中都整条拒绝）。"""
    if not isinstance(body, str):
        _raise(CODE_INVALID_ARGUMENT, "message_body_not_string", field="body")
    text = body.strip()
    if not text:
        _raise(CODE_INVALID_ARGUMENT, "message_body_required", field="body")
    if len(text) > MAX_MESSAGE_BODY_LEN:
        _raise(
            CODE_INVALID_ARGUMENT,
            "message_body_too_long",
            field="body",
            reason="message_body_too_long",
            max_body_len=MAX_MESSAGE_BODY_LEN,
            length=len(text),
        )
    if context_sel.detect_secret_pattern(text):
        _raise(
            CODE_MESSAGE_SECRET_DETECTED,
            "message body matches a secret / credential pattern",
            field="body",
        )
    return text


def create_message(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    body: Any,
    kind: str = "instruction",
    request_id: str = "",
    branch_owner_uid: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """入队一条消息（``status=queued``）。幂等返回 ``created=False`` 原行。"""
    stamp = int(now_ms)
    run_id_s = str(run_id or "").strip()
    if not run_id_s:
        _raise(CODE_INVALID_ARGUMENT, "run_id_required", field="run_id")
    run = store.get_run(conn, run_id_s)
    if run is None or not _sender_allowed(conn, run, viewer_uid, branch_owner_uid=branch_owner_uid):
        # 不存在 / 不可见 / 非合格发送方同一个 404（不泄露存在性）。
        _raise(
            CODE_RUN_NOT_FOUND,
            f"agent_run_not_found:{run_id_s}",
            run_id=run_id_s,
        )
    kind_s = str(kind or "instruction").strip() or "instruction"
    if kind_s not in MESSAGE_KINDS:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"invalid_kind:{kind_s}",
            field="kind",
            allowed=list(MESSAGE_KINDS),
        )
    text = _validate_body(body)
    if str(run.get("status") or "") in RUN_TERMINAL_STATUSES:
        _raise(
            CODE_RUN_NOT_ACTIVE,
            f"run={run_id_s} 已终态（{run.get('status')}），不再接收指令消息",
            run_id=run_id_s,
            status=str(run.get("status") or ""),
        )
    rid = str(request_id or "").strip()
    if rid:
        existing = store.get_message_by_request_id(conn, run_id_s, rid)
        if existing is not None:
            return {"message": existing, "created": False}
    inserted = store.insert_message(
        conn,
        run_id=run_id_s,
        sender_uid=str(viewer_uid or ""),
        kind=kind_s,
        body=text,
        request_id=rid,
        now_ms=stamp,
        commit=False,
    )
    if inserted is None:
        # 并发同 request_id：唯一索引兜底，返回已落库的那条（幂等）。
        existing = store.get_message_by_request_id(conn, run_id_s, rid)
        if existing is None:  # pragma: no cover - 唯一索引冲突必有原行
            _raise(CODE_INVALID_ARGUMENT, "message_duplicate_request_id", field="request_id")
        return {"message": existing, "created": False}
    store.append_event(
        conn,
        run_id_s,
        EVENT_MESSAGE_QUEUED,
        actor_uid=str(viewer_uid or ""),
        payload={
            "message_id": inserted["message_id"],
            "kind": inserted["kind"],
            "request_id": rid,
            "body_len": len(text),
        },
        now_ms=stamp,
        commit=False,
    )
    return {"message": inserted, "created": True}


def list_messages(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    status: str = "",
    limit: int = 200,
) -> dict[str, Any]:
    """读取 run 的消息（默认 queued + delivered；``status`` 可显式过滤）。"""
    run_id_s = str(run_id or "").strip()
    require_visible_run(conn, run_id_s, viewer_uid)
    status_s = str(status or "").strip()
    if status_s and status_s not in MESSAGE_STATUSES:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"invalid_status:{status_s}",
            field="status",
            allowed=list(MESSAGE_STATUSES),
        )
    try:
        limit_n = int(limit)
    except (TypeError, ValueError):
        _raise(CODE_INVALID_ARGUMENT, "invalid_limit", field="limit")
    if limit_n < 1 or limit_n > MAX_LIST_LIMIT:
        _raise(CODE_INVALID_ARGUMENT, "invalid_limit", field="limit")
    statuses: tuple[str, ...] = (status_s,) if status_s else DEFAULT_LIST_STATUSES
    items = store.list_messages(conn, run_id_s, statuses=statuses, limit=limit_n)
    counts = store.count_messages_by_status(conn, run_id_s)
    return {
        "run_id": run_id_s,
        "items": items,
        "counts": counts,
        "pending_count": int(counts.get("queued", 0)) + int(counts.get("delivered", 0)),
    }


def deliver_pending(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    checkpoint_id: str,
    now_ms: int,
) -> list[dict[str, Any]]:
    """checkpoint 边界 / resume 投递：把 ``queued`` 标成 ``delivered`` 并写事件。

    幂等：同一 checkpoint 重复调用（或队列为空）⇒ 空列表。
    """
    stamp = int(now_ms)
    run_id_s = str(run_id or "").strip()
    cp_id = str(checkpoint_id or "")
    if not run_id_s or not guard.has_table(conn, "agent_run_messages"):
        return []
    delivered = store.mark_messages_delivered(
        conn,
        run_id_s,
        checkpoint_id=cp_id,
        now_ms=stamp,
        commit=False,
    )
    for item in delivered:
        store.append_event(
            conn,
            run_id_s,
            EVENT_MESSAGE_DELIVERED,
            payload={
                "message_id": item["message_id"],
                "kind": item["kind"],
                "checkpoint_id": cp_id,
            },
            now_ms=stamp,
            commit=False,
        )
    return delivered


def ack_messages(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    attempt_id: str,
    message_ids: Iterable[str] | None = None,
    ack_all: bool = False,
    now_ms: int,
) -> dict[str, Any]:
    """当前 active attempt 消费后 ack（仅已 delivered；已 acked 幂等）。"""
    from shepherd.flow import agent_run_lifecycle as lifecycle_mod

    stamp = int(now_ms)
    run_id_s = str(run_id or "").strip()
    run = store.get_run(conn, run_id_s)
    if run is None or (
        str(run.get("owner_uid") or "") != str(viewer_uid or "").strip()
        and str(run.get("created_by_uid") or "") != str(viewer_uid or "").strip()
    ):
        _raise(
            CODE_RUN_NOT_FOUND,
            f"agent_run_not_found:{run_id_s}",
            run_id=run_id_s,
        )
    # 只允许当前 active attempt（旧 / 过期 / 非本人 run 的 attempt ⇒ stale_attempt）。
    lifecycle_mod.require_live_attempt(conn, run, str(attempt_id or ""), now_ms=stamp)
    all_rows = store.list_messages(conn, run_id_s, statuses=None, limit=10000)
    state = {str(item["message_id"]): str(item.get("status") or "") for item in all_rows}
    if ack_all:
        targets = [mid for mid, st in state.items() if st == "delivered"]
    else:
        targets = [str(item).strip() for item in (message_ids or []) if str(item).strip()]
    not_delivered = [mid for mid in targets if state.get(mid) == "queued"]
    if not_delivered:
        _raise(
            CODE_MESSAGE_NOT_DELIVERED,
            "只能 ack 已 delivered 的消息（queued 消息尚未在 checkpoint 边界投递）",
            run_id=run_id_s,
            message_ids=not_delivered,
        )
    outcome = store.ack_messages(conn, run_id_s, message_ids=targets, now_ms=stamp, commit=False)
    acked = list(outcome.get("acked_message_ids") or [])
    if acked:
        store.append_event(
            conn,
            run_id_s,
            EVENT_MESSAGE_ACKED,
            actor_uid=str(viewer_uid or ""),
            payload={
                "message_ids": acked,
                "attempt_id": str(attempt_id or ""),
            },
            now_ms=stamp,
            commit=False,
        )
    counts = dict(outcome.get("counts") or store.count_messages_by_status(conn, run_id_s))
    return {
        "run_id": run_id_s,
        "acked_message_ids": acked,
        "already_acked_message_ids": list(outcome.get("already_acked_message_ids") or []),
        "missing_message_ids": list(outcome.get("missing_message_ids") or []),
        "counts": counts,
        "pending_count": int(counts.get("queued", 0)) + int(counts.get("delivered", 0)),
    }


__all__ = [
    "CODE_INVALID_ARGUMENT",
    "CODE_MESSAGE_NOT_DELIVERED",
    "CODE_MESSAGE_SECRET_DETECTED",
    "CODE_RUN_NOT_ACTIVE",
    "CODE_RUN_NOT_FOUND",
    "CODE_STALE_ATTEMPT",
    "DEFAULT_LIST_STATUSES",
    "EVENT_MESSAGE_ACKED",
    "EVENT_MESSAGE_DELIVERED",
    "EVENT_MESSAGE_QUEUED",
    "MAX_LIST_LIMIT",
    "MAX_MESSAGE_BODY_LEN",
    "MESSAGE_KINDS",
    "MESSAGE_STATUSES",
    "MessageError",
    "ack_messages",
    "create_message",
    "deliver_pending",
    "list_messages",
    "require_visible_run",
]
