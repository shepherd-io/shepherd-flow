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
2. **守卫在写入前，且顺序有讲究**：先问 :func:`gate_results.require_resolution_ready`
   （Task 全完成 + 必需联调 Gate 全 ``pass``；无 Gate 的 Flow 空真放行），再问旧发布门禁
   （``gate.release_gate(ACTION_COMPLETE)``，保持 024 既有判据与错误码）。任一不过
   ⇒ 抛异常且**一行状态都不写**。
   为什么将 ``require_resolution_ready`` 放前面：``release_gate`` 通过时会签发一次性
   ``gate_token`` —— 若先签后判，「完成被拒」这条路上就会留下一只已签发/已消费的凭证，
   而库里没有任何一次完成对应它。**凭证不该为没落地的完成记账**。
3. **凭证在写入成功后兑现**：``gate_tokens.consumed_at_ms`` 在 ``_write_resolved`` 之后才写；
   兑现失败抛 :class:`GateTokenConsumeError`（不是 :class:`CompletionError`）—— 调用方
   回滚事务，状态写入与凭证兑现要么都成立、要么都不成立。
4. **事务归调用方**：给了 ``conn`` 就不提交、不回滚（命令层/工具层各自的账要和本写入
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
from . import issue_gates
from . import status_policy
from .lifecycle_actions import CODE_INVALID_TRANSITION

#: 执行完成的常驻前置状态。
STATUS_IN_PROGRESS = "in_progress"
#: 0.5.4 · #406：``open`` 也可以直接收口到 ``resolved``（仍是「direct resolve」，
#: 但完成守卫一字不放宽 —— Task 未完成 / 联调 Gate 未过照样拒）。
STATUS_OPEN = "open"
#: 0.8.2 · #540：``assigned``（有主未开工）也能直接收口 —— 默认策略有
#: ``resolve_assigned`` 边（与 resolve_open 对称），守卫仍是同一套。
STATUS_ASSIGNED = "assigned"
#: 0.5.4 · #406：库中若存在独立的 ``reopen`` 状态（历史 / 自定义生命周期），按
#: ``in_progress`` 同语义处理 —— 也能被 assignee / claim 持有人 / maintainer 收口。
STATUS_REOPEN = "reopen"
_RESOLVE_FROM_STATUSES: tuple[str, ...] = (
    STATUS_IN_PROGRESS,
    STATUS_OPEN,
    STATUS_ASSIGNED,
    STATUS_REOPEN,
)
#: 执行完成的落点（**不是** ``done``）。
STATUS_RESOLVED = "resolved"
#: 历史完成态：只读保留，本模块不再写它。
STATUS_LEGACY_DONE = "done"
#: 归档是另一个终态（唯一写入者 ``db.archive_story``），完成路径不接受它。
STATUS_ARCHIVED = "archived"

#: 完成后的固定提示：调用方（工具 / 命令 / 通知文案）都用这一句，不各写一套。
RESOLVED_NOTE = "执行完成，等待验收（resolved ≠ done：done 由人类验收产生）"

#: 本模块自己的拒绝码（守卫码见 :mod:`shepherd.flow.gate_results`）。
CODE_STORY_NOT_FOUND = "story_not_found"
CODE_ISSUE_ARCHIVED = "issue_archived"
CODE_VERSION_CONFLICT = "version_conflict"
#: 一次性发布门禁 token 兑现失败（**基础设施故障**，不是业务拒绝）。
CODE_GATE_TOKEN_UNCONSUMED = "gate_token_consume_failed"

#: 已经算「完成过」的状态：``resolved`` 正名 + 历史 ``done`` + 0.4.0 的
#: ``reviewed`` / ``accepted``（门禁已通过 ⇒ 同样不再接受「收口到 resolved」）。
_COMPLETED_STATUSES: tuple[str, ...] = (
    STATUS_RESOLVED,
    "reviewed",
    "accepted",
    STATUS_LEGACY_DONE,
)


class CompletionError(Exception):
    """完成收口的前置条件不成立 · A precondition of completion failed.

    ``code`` 是稳定错误码（:data:`CODE_*` 或 :mod:`gate_results` 的守卫码）；
    ``detail`` 是机器可读上下文 —— 调用方按 ``code`` 翻成业务错误，不解析文案。
    """

    def __init__(self, code: str, message: str = "", **detail: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.detail = dict(detail)


class GateTokenConsumeError(RuntimeError):
    """一次性发布门禁 token 兑现失败（**刻意不是** :class:`CompletionError`）。

    为什么单独一个类型：``CompletionError`` 在命令层被当**业务拒绝**接住并**正常返回**
    —— ``_transaction`` 随之 COMMIT，那正好把「状态写了、凭证没兑现」这一半成品留在库里。
    抛一个调用方不认识的类型 ⇒ 事务回滚 ⇒ 状态写入与凭证兑现同生共死。

    什么时候会触发：``release_gate`` 已经签发 token，但兑现时 ``gate_tokens`` 表消失 /
    行不见 / 已被消费（``consumed_at_ms`` 非空）。这三件事都是**账本坏了**，不是「这次
    完成不合法」，所以既不能静默吞掉，也不能伪装成一次干净的业务拒绝。
    """

    code = CODE_GATE_TOKEN_UNCONSUMED

    def __init__(self, message: str = "", *, token: str = "", **detail: Any) -> None:
        super().__init__(message or CODE_GATE_TOKEN_UNCONSUMED)
        self.token = token
        self.detail: dict[str, Any] = {"token": token, **detail}


# ── 公开面 ──────────────────────────────────────────────────────────────

def resolve_issue(
    story_id: str,
    *,
    conn: sqlite3.Connection | None = None,
    expected_revision: int | None = None,
    surface: str = "flow.completion.resolve_issue",
    now_ms: int | None = None,
    actor_uid: str = "",
    actor_kind: str = "",
    actor_owner_uid: str = "",
    audit_actor_uid: str = "",
) -> dict[str, Any]:
    """把 Issue 收口到 ``resolved`` · Resolve the issue (execution complete).

    Args:
        story_id: Issue id。
        conn: 复用调用方连接（**事务归调用方**：不提交、不关闭）；
            不给则自己开库、成功后提交。
        expected_revision: 给了就做乐观并发校验（0 行受影响 ⇒ ``version_conflict``）。
        surface: 发起面（只进异常的 detail，不参与判定）。
        now_ms: 同一条 UPDATE 写入 ``resolved_at_ms`` 的毫秒时间戳；不给取当前时间。

    Returns:
        ``{"story_id", "status", "revision", "changed", "gate_mode", "gates",
        "note"}``；已经是 ``resolved`` / 历史 ``done`` 时 ``changed=False``
        （幂等，不重写、不改 revision）。

    Raises:
        CompletionError: ``story_not_found`` / ``issue_archived`` / ``version_conflict``。
        gate.GateBlocked: 旧发布门禁不通过（保持 024 的既有判据与错误码）。
        gate_results.GateDecisionError: ``tasks_not_resolved`` /
            ``integration_gate_required`` / ``integration_gate_failed``。
        GateTokenConsumeError: 已签发的门禁 token 兑现不上（基础设施故障）——
            调用方必须回滚事务，状态写入与凭证兑现同生共死。
    """
    sid = str(story_id or "").strip()
    if not sid:
        raise CompletionError(CODE_STORY_NOT_FOUND, "story_id 必填", surface=surface)

    if conn is not None:
        return _resolve_body(
            conn, sid, expected_revision, surface, now_ms,
            actor_uid=actor_uid, actor_kind=actor_kind, actor_owner_uid=actor_owner_uid,
            audit_actor_uid=audit_actor_uid,
        )

    own = _open_connection()
    try:
        result = _resolve_body(
            own, sid, expected_revision, surface, now_ms,
            actor_uid=actor_uid, actor_kind=actor_kind, actor_owner_uid=actor_owner_uid,
            audit_actor_uid=audit_actor_uid,
        )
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
    now_ms: int | None = None,
    *,
    actor_uid: str = "",
    actor_kind: str = "",
    actor_owner_uid: str = "",
    audit_actor_uid: str = "",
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

    # 0.6.0 · #407 M1b：能收口的状态**只问策略引擎**（默认矩阵 = open / assigned /
    # in_progress / reopen；不在矩阵里的状态没有 resolve 边 ⇒ invalid_transition）。
    # 坏配置 fail closed。
    try:
        status_policy.require_transition(
            conn,
            _gate_row(conn, sid),
            effect=status_policy.EFFECT_RESOLVE,
            to_status=STATUS_RESOLVED,
        )
    except status_policy.PolicyError as exc:
        raise CompletionError(
            exc.code,
            str(exc),
            story_id=sid,
            status=current,
            surface=surface,
            **exc.detail,
        ) from exc

    # ① 进 resolved 守卫（036 阶段 4）：Task 全完成 + 必需联调 Gate 全 pass。
    #    **必须先问它**：下面 release_gate 通过时会签发一次性 token，凭证只该为
    #    真正会落地的完成签发 —— 先签后判会在「完成被拒」时留下孤儿凭证。
    summary = gate_results.require_resolution_ready(conn, sid)

    # Issue 级门禁前置（0.4.0 · 054）：生效的 Review / QA 必须有判定人槽位，
    # 否则进了 resolved 也没人能判（reviewer_uid_required / qa_uid_required）。
    # 两道门禁都不生效（默认）时这一步是空真，既有行为一字不变。
    try:
        issue_gates.require_deciders(conn, _gate_row(conn, sid))
    except issue_gates.IssueGateError as exc:
        raise CompletionError(exc.code, str(exc), **exc.detail) from exc

    # ② 旧发布门禁（024）：保持既有判据与错误码；关闭态零开销、不签发 token。
    gate_result = _gate.release_gate(sid, _gate.ACTION_COMPLETE, conn=conn)
    if not gate_result.ok:
        raise _gate.GateBlocked(gate_result, surface=surface)

    # ③ 唯一的状态写入（同一条 UPDATE 写 resolved_at_ms）。
    new_rev = _write_resolved(conn, sid, revision, expected_revision, surface, now_ms)

    # ④ 凭证在写入成功之后兑现：一次性 token 不为没落地的完成记账；兑现失败必须抛错
    #    （调用方回滚），否则库里会出现「状态 resolved + 凭证未兑现」的半成品。
    _consume_gate_token(conn, gate_result.token)

    # ⑤ 门禁跳过留痕（0.4.0 · 054/055）：已进入 ``resolved`` ⇒ 此刻**不生效**的门禁
    #    记为 ``decision=skipped``（actor / reason / 策略来源 ``project`` | ``issue``），
    #    状态**不**进入对应 pass 状态（跳过不进 ``reviewed`` / ``accepted``）。
    #    ⚠️ 这一步在 ``_write_resolved`` 之后 —— 顺序即判据：先有状态，再记「跨过了哪些门」。
    when_at = int(now_ms) if now_ms is not None else guard.now_ms()
    try:
        issue_gates.record_skips(
            conn,
            sid,
            _gate_row(conn, sid),
            actor_uid=str(actor_uid or "system"),
            actor_kind=str(actor_kind or "system"),
            actor_owner_uid=str(actor_owner_uid or ""),
            audit_actor_uid=str(audit_actor_uid or ""),
            now_ms=when_at,
            before_rev=revision,
            after_rev=new_rev,
        )
    except issue_gates.IssueGateError as exc:
        raise CompletionError(exc.code, str(exc), **exc.detail) from exc

    return _result(
        sid,
        status=STATUS_RESOLVED,
        revision=new_rev,
        changed=True,
        summary=summary,
        legacy=False,
    )


def _gate_row(conn: sqlite3.Connection, sid: str) -> sqlite3.Row:
    """读整行（门禁策略 / 判定人槽位要的列都在行上；缺列由 issue_gates 兜底）。"""
    columns = guard.table_columns(conn, "issues")
    alive = " AND deleted_at_ms IS NULL" if "deleted_at_ms" in columns else ""
    row = conn.execute(f"SELECT * FROM issues WHERE id = ?{alive}", (sid,)).fetchone()
    if row is None:
        raise CompletionError(CODE_STORY_NOT_FOUND, f"Issue 不存在: {sid}", story_id=sid)
    return row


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
    now_ms: int | None = None,
) -> int:
    """写 ``status='resolved'`` + ``resolved_at_ms``（不提交）；返回新 revision。

    重复 resolve 在调用方（``_COMPLETED_STATUSES`` 幂等分支）就返回了，不会走到
    这里 ⇒ 已有时间戳不被改写。老库缺 ``resolved_at_ms`` 列时按
    :func:`guard.table_columns` 口径跳过该赋值（不 500）。
    """
    cols = guard.table_columns(conn, "issues")
    has_revision = "revision" in cols
    sql = (
        "UPDATE issues SET status = ?, archived_at = NULL, "
        "updated_at = datetime('now', 'localtime')"
    )
    params: list[Any] = [STATUS_RESOLVED]
    if "resolved_at_ms" in cols:
        sql += ", resolved_at_ms = ?"
        params.append(int(now_ms) if now_ms is not None else guard.now_ms())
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

    🔴 **失败必须响亮**：调用点在 :func:`_write_resolved` 之后，兑现不上就抛
    :class:`GateTokenConsumeError` 让调用方回滚 —— 旧的 ``except: return ""`` 把
    「状态写了、凭证没兑现」这半成品留在库里，且没有任何人知道。
    """
    if not token:
        return ""
    if not guard.has_table(conn, "gate_tokens"):
        raise GateTokenConsumeError(
            "gate_tokens 表不存在，已签发的 token 无法兑现", token=token
        )
    row = conn.execute(
        "SELECT override_reason, consumed_at_ms FROM gate_tokens WHERE token = ?", (token,)
    ).fetchone()
    if row is None:
        raise GateTokenConsumeError("token 不存在（签发与兑现之间丢了行）", token=token)
    if row[1] is not None:
        raise GateTokenConsumeError("token 已被消费（一次性凭证不能兑现两次）", token=token)
    cur = conn.execute(
        "UPDATE gate_tokens SET consumed_at_ms = ? WHERE token = ? AND consumed_at_ms IS NULL",
        (guard.now_ms(), token),
    )
    if int(cur.rowcount or 0) == 0:
        raise GateTokenConsumeError("token 兑现未命中（并发消费或被改写）", token=token)
    return str(row[0] or "")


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
