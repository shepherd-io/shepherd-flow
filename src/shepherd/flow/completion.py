"""Issue 完成收口 · The single completion service（036 上线前补口）。

一句话：**「完成」只有一个写入点 —— 本模块；它写 ``resolved``，不写 ``done``。**

为什么单独一个模块
    036 阶段 4 把「执行完成」与「最终完成确认」拆成两层：执行完成落在
    ``resolved``（要求 Task 全完成 + 必需联调 Gate 全 ``pass``），``resolved -> done``
    属生命周期完成确认（尚未落地）。但**两条老的完成入口仍在直写 ``done``**：

    - 工具层 ``tools/issue_flow.py::complete_handler`` → ``update_story_status(id, "done")``
    - 命令层 ``flow/commands.py::complete`` → ``UPDATE issues SET status='done'``

    只要还留着其中任何一条，新守卫就能被绕过，「所有 ``done`` 都经过联调验收」这句话
    就不成立。两条路径各自保留 SQL / 各自写一套判定，则修订一处必漏另一处 —— 所以收成
    一个服务：谁要「完成」，谁调 :func:`resolve_issue`。

三条硬口径

1. **唯一写入者**：本模块是 ``issues.status = 'resolved'`` 的唯一写入者。``done``
   本阶段**没有任何新写入**（历史行原样保留、读侧仍当完成态）。
2. **守卫在写入前**：先问旧发布门禁（``gate.release_gate(ACTION_COMPLETE)``，保持 024
   既有判据与错误码），再问 :func:`gate_results.require_resolution_ready`
   （Task 全完成 + 必需联调 Gate 全 ``pass``；无 Gate 的 Flow 空真放行）。任一不过
   ⇒ 抛异常且**一行状态都不写**。
3. **事务归调用方**：给了 ``conn`` 就不提交、不回滚（命令层/工具层各自的账要和本写入
   同一事务）；没给就自己开库并在成功后提交。

设计参见: docs/design/lifecycle-and-execution-flow.md（§3.5 验收分层）
          docs/design/work-item-status-and-roles.md（§8.4 Gate / §8.5 Task）
          docs/ADR.md「旧 complete 收口到 resolved，禁止旁路 done」
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import _sqlite_guard as guard
from . import gate as _gate
from . import gate_results

#: 执行完成的落点（**不是** ``done``）。
STATUS_RESOLVED = "resolved"
#: 历史完成态：只读保留，本模块不再写它。
STATUS_LEGACY_DONE = "done"
#: 归档是另一个终态（唯一写入者 ``db.archive_story``），完成路径不接受它。
STATUS_ARCHIVED = "archived"

#: 完成后的固定提示：调用方（工具 / 命令 / 通知文案）都用这一句，不各写一套。
RESOLVED_NOTE = "执行完成，等待完成确认（resolved ≠ done：done 由后续完成确认产生）"

#: 本模块自己的拒绝码（守卫码见 :mod:`shepherd.flow.gate_results`）。
CODE_STORY_NOT_FOUND = "story_not_found"
CODE_ISSUE_ARCHIVED = "issue_archived"
CODE_VERSION_CONFLICT = "version_conflict"

#: 已经算「完成过」的状态：``resolved`` 正名 + 历史 ``done``。
_COMPLETED_STATUSES: tuple[str, ...] = (STATUS_RESOLVED, STATUS_LEGACY_DONE)


class CompletionError(Exception):
    """完成收口的前置条件不成立 · A precondition of completion failed.

    ``code`` 是稳定错误码（:data:`CODE_*` 或 :mod:`gate_results` 的守卫码）；
    ``detail`` 是机器可读上下文 —— 调用方按 ``code`` 翻成业务错误，不解析文案。
    """

    def __init__(self, code: str, message: str = "", **detail: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.detail = dict(detail)


# ── 公开面 ──────────────────────────────────────────────────────────────

def resolve_issue(
    story_id: str,
    *,
    conn: sqlite3.Connection | None = None,
    expected_revision: int | None = None,
    surface: str = "flow.completion.resolve_issue",
) -> dict[str, Any]:
    """把 Issue 收口到 ``resolved`` · Resolve the issue (execution complete).

    Args:
        story_id: Issue id。
        conn: 复用调用方连接（**事务归调用方**：不提交、不关闭）；
            不给则自己开库、成功后提交。
        expected_revision: 给了就做乐观并发校验（0 行受影响 ⇒ ``version_conflict``）。
        surface: 发起面（只进异常的 detail，不参与判定）。

    Returns:
        ``{"story_id", "status", "revision", "changed", "gate_mode", "gates",
        "note"}``；已经是 ``resolved`` / 历史 ``done`` 时 ``changed=False``
        （幂等，不重写、不改 revision）。

    Raises:
        CompletionError: ``story_not_found`` / ``issue_archived`` / ``version_conflict``。
        gate.GateBlocked: 旧发布门禁不通过（保持 024 的既有判据与错误码）。
        gate_results.GateDecisionError: ``tasks_not_resolved`` /
            ``integration_gate_required`` / ``integration_gate_failed``。
    """
    sid = str(story_id or "").strip()
    if not sid:
        raise CompletionError(CODE_STORY_NOT_FOUND, "story_id 必填", surface=surface)

    if conn is not None:
        return _resolve_body(conn, sid, expected_revision, surface)

    own = _open_connection()
    try:
        result = _resolve_body(own, sid, expected_revision, surface)
        own.commit()
        return result
    except Exception:
        own.rollback()
        raise
    finally:
        own.close()


# ── 内部实现 ────────────────────────────────────────────────────────────

def _open_connection() -> sqlite3.Connection:
    """开库（复用 ``flow.db`` 的唯一路径解析与 PRAGMA 口径）。"""
    from . import db as _db

    return _db._connect()


def _resolve_body(
    conn: sqlite3.Connection,
    sid: str,
    expected_revision: int | None,
    surface: str,
) -> dict[str, Any]:
    row = _read_issue(conn, sid)
    if row is None:
        raise CompletionError(
            CODE_STORY_NOT_FOUND, f"Issue 不存在: {sid}", story_id=sid, surface=surface
        )

    current = str(row["status"] or "").strip().lower()
    revision = int(row["revision"] or 0) if "revision" in row.keys() else 0

    if current == STATUS_ARCHIVED:
        # 归档是终态的另一支：先 reopen，再走完成（不在这里偷偷改 archived_at）。
        raise CompletionError(
            CODE_ISSUE_ARCHIVED,
            "Issue 已归档，不能直接完成：先 reopen 再收口",
            story_id=sid,
            status=current,
            surface=surface,
        )

    if current in _COMPLETED_STATUSES:
        # 幂等：完成过一次就不再写（历史 done 原样保留，不“升级”成 resolved）。
        summary = gate_results.required_gates(conn, sid)
        return _result(
            sid,
            status=current,
            revision=revision,
            changed=False,
            summary=summary,
            legacy=current == STATUS_LEGACY_DONE,
        )

    # ① 旧发布门禁（024）：保持既有判据与错误码；关闭态零开销。
    gate_result = _gate.release_gate(sid, _gate.ACTION_COMPLETE, conn=conn)
    if not gate_result.ok:
        raise _gate.GateBlocked(gate_result, surface=surface)
    _consume_gate_token(conn, gate_result.token)

    # ② 进 resolved 守卫（036 阶段 4）：Task 全完成 + 必需联调 Gate 全 pass。
    summary = gate_results.require_resolution_ready(conn, sid)

    # ③ 唯一的状态写入。
    new_rev = _write_resolved(conn, sid, revision, expected_revision, surface)
    return _result(
        sid,
        status=STATUS_RESOLVED,
        revision=new_rev,
        changed=True,
        summary=summary,
        legacy=False,
    )


def _read_issue(conn: sqlite3.Connection, sid: str) -> sqlite3.Row | None:
    """读一行 Issue（软删行视同不存在；列未装的旧库不拼该条件）。"""
    cols = guard.table_columns(conn, "issues")
    if not cols:
        return None
    select = "status, revision" if "revision" in cols else "status"
    alive = " AND deleted_at_ms IS NULL" if "deleted_at_ms" in cols else ""
    return conn.execute(
        f"SELECT {select} FROM issues WHERE id = ?{alive}", (sid,)
    ).fetchone()


def _write_resolved(
    conn: sqlite3.Connection,
    sid: str,
    revision: int,
    expected_revision: int | None,
    surface: str,
) -> int:
    """写 ``status='resolved'``（不提交）；返回新 revision。"""
    cols = guard.table_columns(conn, "issues")
    has_revision = "revision" in cols
    sql = (
        "UPDATE issues SET status = ?, archived_at = NULL, "
        "updated_at = datetime('now', 'localtime')"
    )
    params: list[Any] = [STATUS_RESOLVED]
    if has_revision:
        sql += ", revision = revision + 1"
    sql += " WHERE id = ?"
    params.append(sid)
    if has_revision and expected_revision is not None:
        sql += " AND revision = ?"
        params.append(int(expected_revision))
    if "deleted_at_ms" in cols:
        sql += " AND deleted_at_ms IS NULL"

    cur = conn.execute(sql, params)
    if int(cur.rowcount or 0) == 0:
        raise CompletionError(
            CODE_VERSION_CONFLICT,
            "Issue 在完成判定期间被改动，请重读后重试",
            story_id=sid,
            current_revision=revision,
            expected_revision=expected_revision,
            surface=surface,
        )
    return revision + 1 if has_revision else revision


def _consume_gate_token(conn: sqlite3.Connection, token: str) -> str:
    """兑现一次发布门禁 token（返回 ``override_reason``，空 = 普通放行）。

    写 ``resolved`` 不触发 024 的 ``trg_story_complete_gate``（那支触发器只认
    ``NEW.status='done'``），所以应用层必须自己兑现 —— 否则每完成一次就漏一只
    未消费的 token，「一次性」这条纪律在库里变成谎话。
    """
    if not token:
        return ""
    try:
        if not guard.has_table(conn, "gate_tokens"):
            return ""
        row = conn.execute(
            "SELECT override_reason FROM gate_tokens WHERE token = ?", (token,)
        ).fetchone()
        reason = str(row[0] or "") if row is not None else ""
        conn.execute(
            "UPDATE gate_tokens SET consumed_at_ms = ? WHERE token = ? AND consumed_at_ms IS NULL",
            (guard.now_ms(), token),
        )
        return reason
    except Exception:  # noqa: BLE001 - 凭证收尾失败不改变已经发生的完成
        return ""


def _result(
    sid: str,
    *,
    status: str,
    revision: int,
    changed: bool,
    summary: dict[str, Any],
    legacy: bool,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "story_id": sid,
        "status": status,
        "revision": revision,
        "changed": changed,
        "gate_mode": summary.get("gate_mode", gate_results.GATE_MODE_NONE),
        "gates": summary.get("gates", []),
        "note": RESOLVED_NOTE if status == STATUS_RESOLVED else "",
    }
    if legacy:
        payload["legacy_done"] = True
        payload["note"] = "历史 done 原样保留（读侧仍当完成态），不再写 done"
    return payload
