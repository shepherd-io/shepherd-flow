"""发布门禁 · ``release_gate`` 与一次性 ``gate_token``（批 1 · **影子模式**）。

依据：``docs/contracts/release-gate.md``（契约）与
``docs/design/api-and-state-integrity.md`` §9（设计）。

## 这一批做到哪一步

设计里的灰度分四步（§9.5）。本模块是**第 2 步**的代码：

1. 装 schema（``023`` 核心 + ``024`` 门禁）—— 已完成，``gate_policy`` 空表 ⇒ 全关
2. **改调用方为影子模式**：先问门禁，**只记录 blockers、不阻断**（本模块 + 四条归档路径）
3. 切阻断 + 置 ``enforce=1``（下一批）
4. 收口：旧分支判断删掉，gate 成为唯一判据（更后）

所以本模块的默认行为是**绝不阻断**：``release_gate`` 只读、只签发 token，
``observe`` 只写日志。任何异常都在 ``observe`` 里被吞掉并记 WARN ——
影子期不允许门禁把原路径搞挂。

## 两条硬纪律

1. **开关是数据行**：``gate_policy`` 没有 ``enforce=1`` 的行 ⇒ **第一时间返回 ok**。
   不在关闭态计算任何 blocker（性能与日志都不能污染原路径），也不写任何表。
2. **纯读**：不写业务状态、不写 ``domain_events``。唯一写入是「通过时签发
   ``gate_token``」，而且只在**启用态**才可能发生。

## blocker 编码（稳定枚举，顺序即返回顺序）

返回**全部** blockers，不是遇到第一个就停 —— 修一个跑一次再发现下一个体验很差。
每个 blocker 的 ``items`` 是人可读的明细行（进日志 / 进授权卡），``refs`` 是行 id。

各编码的判据（全部机械、可复核）：

- ``unfinished_phase`` — 有阶段 ``status != 'done'``
- ``unfinished_task`` — 有任务 ``status != 'done'``
- ``open_bug`` — ``flow_bugs`` 里还有未关闭的缺陷
- ``missing_evidence`` — 已完成任务既无进度日志、也无交付记录
- ``unverified_delivery`` — 任务有交付记录，但 ``verified_delivery_id`` 没指向
  一条 ``state='accepted'`` 的交付
- ``superseded_delivery`` — 上面那种情况里，「曾经通过过」的那条已被顶替
  （``state='superseded'``）—— 曾经通过不算
- ``pending_human_approval`` — ``story_approvals`` / ``story_phase_approvals``
  里还有 ``pending``
- ``self_acceptance`` — 一份通过的验收里，验收人与交付人同 owner（或同一 uid），
  或该验收被标记 ``self_review=1``（自检只能当预检，不推进状态）
- ``revocation_incomplete`` — ``task_claims`` 里有已撤权但未释放的行
- ``dependency_unmet`` — 本 Story 的任务依赖了尚未完成的前置

## 与既有 L3 门的关系

``flow.db.check_story_complete`` 保留为**薄封装**（签名不变）：它用
``checks=(unfinished_phase, unfinished_task)`` 调本模块，即「只看阶段/任务是否
完成」的老口径。这两项是**硬门**（与 policy 无关），其余八项只在门禁启用后才参与。

## 降级

- 打不开库 / 表不存在 / 列不存在 ⇒ 关闭态语义（``ok=True``，``enabled=False``）
- 某个 blocker 求值抛异常 ⇒ 记 WARN 并跳过该项（影子期必须 fail-open）；
  显式 ``checks=`` 的调用**不吞异常**（那是老硬门，错误必须响亮）
- ``gate_tokens`` 表不存在 ⇒ 不签发 token（返回空串），不报错
"""

from __future__ import annotations

import logging
import secrets
import sqlite3
import sys
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from shepherd.flow import _sqlite_guard as guard

logger = logging.getLogger(__name__)

# ── action 取值 ───────────────────────────────────────────────────────────

ACTION_COMPLETE = "complete"
ACTION_ARCHIVE = "archive"
ACTIONS: tuple[str, ...] = (ACTION_COMPLETE, ACTION_ARCHIVE)

# ── blocker 编码（稳定枚举；顺序即返回顺序）────────────────────────────

B_UNFINISHED_PHASE = "unfinished_phase"
B_UNFINISHED_TASK = "unfinished_task"
B_OPEN_BUG = "open_bug"
B_MISSING_EVIDENCE = "missing_evidence"
B_UNVERIFIED_DELIVERY = "unverified_delivery"
B_SUPERSEDED_DELIVERY = "superseded_delivery"
B_PENDING_HUMAN_APPROVAL = "pending_human_approval"
B_SELF_ACCEPTANCE = "self_acceptance"
B_REVOCATION_INCOMPLETE = "revocation_incomplete"
B_DEPENDENCY_UNMET = "dependency_unmet"

BLOCKER_CODES: tuple[str, ...] = (
    B_UNFINISHED_PHASE,
    B_UNFINISHED_TASK,
    B_OPEN_BUG,
    B_MISSING_EVIDENCE,
    B_UNVERIFIED_DELIVERY,
    B_SUPERSEDED_DELIVERY,
    B_PENDING_HUMAN_APPROVAL,
    B_SELF_ACCEPTANCE,
    B_REVOCATION_INCOMPLETE,
    B_DEPENDENCY_UNMET,
)

# ── token ────────────────────────────────────────────────────────────────

TOKEN_TTL_MS = 5 * 60 * 1000        # 5 分钟：够从检查走到写入，又短到不掩盖中途变化
TOKEN_PREFIX = "gt_"

#: ``flow_bugs.status`` 里视为「已处理」的取值（其余都算 open_bug）
_CLOSED_BUG_STATUSES = ("closed", "fixed", "resolved", "done", "rejected", "wontfix")


@dataclass(frozen=True)
class Blocker:
    """一条 blocker。``items`` 是人可读明细，``refs`` 是行 id（审计/跳转用）。"""

    code: str
    detail: str = ""
    items: tuple[str, ...] = ()
    refs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "detail": self.detail,
            "items": list(self.items),
            "refs": list(self.refs),
        }


@dataclass(frozen=True)
class GateResult:
    """``release_gate`` 的返回值。``ok=True`` 时 ``token`` 可能为空（未启用/未签发）。"""

    story_id: str
    action: str
    ok: bool
    blockers: tuple[Blocker, ...] = ()
    snapshot: dict[str, Any] | None = None
    token: str = ""
    enabled: bool = False

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(b.code for b in self.blockers)

    def to_dict(self) -> dict[str, Any]:
        return {
            "story_id": self.story_id,
            "action": self.action,
            "ok": self.ok,
            "enabled": self.enabled,
            "token": self.token,
            "blockers": [b.to_dict() for b in self.blockers],
            "snapshot": dict(self.snapshot or {}),
        }


# ── 连接与路径 ───────────────────────────────────────────────────────────


def _resolve_db_path() -> str | None:
    """flow.db 路径。

    优先级：**已经加载的** ``shepherd.flow.db.DB_PATH``（测试会 monkeypatch 它）
    → ``paths.get_flow_db_path()``。刻意用 ``sys.modules`` 读属性而不是
    ``import shepherd.flow.db``：本模块是 db.py 的下游，反向 import 会形成环，
    而测试里 ``flow_db.DB_PATH = tmp`` 的替换必须生效（否则会读到生产库）。
    """
    db_module = sys.modules.get("shepherd.flow.db")
    if db_module is not None:
        path = getattr(db_module, "DB_PATH", None) or getattr(db_module, "FLOW_DB_PATH", None)
        if path:
            return str(path)
    return guard.flow_db_path()


def _open(conn: sqlite3.Connection | None, path: str | None) -> tuple[sqlite3.Connection | None, bool]:
    """返回 ``(conn, owned)``。``owned=True`` 表示本模块自己开、自己关、自己提交。"""
    if conn is not None:
        return conn, False
    return guard.connect_existing(path or _resolve_db_path()), True


# ── 开关 ─────────────────────────────────────────────────────────────────


def policy_enabled(project_id: str = "", *, conn: sqlite3.Connection | None = None, path: str | None = None) -> bool:
    """该项目的门禁是否启用。``gate_policy`` 表不存在 / 无匹配行 ⇒ ``False``。

    口径：``project_id`` 命中**本行或全局行（``project_id=''``）**且
    ``enforce=1`` 即视为启用（任一启用行生效）。
    """
    conn, owned = _open(conn, path)
    try:
        if conn is None or not guard.has_table(conn, "gate_policy"):
            return False
        row = conn.execute(
            "SELECT MAX(enforce) FROM gate_policy WHERE project_id IN (?, '')",
            (str(project_id or ""),),
        ).fetchone()
        return bool(row and int(row[0] or 0) == 1)
    except Exception:
        return False
    finally:
        if owned:
            guard.close_quietly(conn)


def _project_id(conn: sqlite3.Connection, story_id: str) -> str:
    """Story 的项目归属 —— 真相在 ``story_project_bindings``，列只是投影。"""
    if guard.has_table(conn, "story_project_bindings"):
        try:
            row = conn.execute(
                "SELECT project_id FROM story_project_bindings "
                "WHERE story_id = ? AND unbound_at IS NULL ORDER BY id DESC LIMIT 1",
                (story_id,),
            ).fetchone()
            if row is not None:
                return str(row["project_id"] or "")
        except Exception:
            pass
    if "project_id" in guard.table_columns(conn, "flow_stories"):
        try:
            row = conn.execute(
                "SELECT project_id FROM flow_stories WHERE id = ?", (story_id,)
            ).fetchone()
            if row is not None:
                return str(row[0] or "")
        except Exception:
            pass
    return ""


# ── 单项检查（每项返回一条 blocker 或 None）─────────────────────────────


def _unfinished_phases(conn: sqlite3.Connection, story_id: str) -> Blocker | None:
    if not guard.has_table(conn, "flow_phases"):
        return None
    rows = conn.execute(
        "SELECT id, title, status FROM flow_phases WHERE story_id = ? ORDER BY sequence, id",
        (story_id,),
    ).fetchall()
    bad = [r for r in rows if str(r["status"] or "") != "done"]
    if not bad:
        return None
    return Blocker(
        code=B_UNFINISHED_PHASE,
        detail=f"{len(bad)} phase(s) not done",
        items=tuple(f"Phase '{r['title']}' — {r['status']}" for r in bad),
        refs=tuple(str(r["id"]) for r in bad),
    )


def _load_tasks(conn: sqlite3.Connection, story_id: str) -> list[sqlite3.Row]:
    columns = guard.table_columns(conn, "flow_tasks")
    if not columns:
        return []
    wanted = [c for c in ("id", "title", "status", "verified_delivery_id") if c in columns]
    rows = conn.execute(
        f"SELECT {', '.join(wanted)} FROM flow_tasks WHERE story_id = ? ORDER BY sequence, id",
        (story_id,),
    ).fetchall()
    return list(rows)


def _task_verified_id(row: sqlite3.Row) -> str:
    keys = row.keys()
    return str(row["verified_delivery_id"] or "") if "verified_delivery_id" in keys else ""


def _unfinished_tasks(tasks: Sequence[sqlite3.Row]) -> Blocker | None:
    bad = [t for t in tasks if str(t["status"] or "") != "done"]
    if not bad:
        return None
    return Blocker(
        code=B_UNFINISHED_TASK,
        detail=f"{len(bad)} task(s) not done",
        items=tuple(f"Task '{t['title']}' — {t['status']}" for t in bad),
        refs=tuple(str(t["id"]) for t in bad),
    )


def _open_bugs(conn: sqlite3.Connection, story_id: str) -> Blocker | None:
    if not guard.has_table(conn, "flow_bugs"):
        return None
    placeholders = ", ".join("?" for _ in _CLOSED_BUG_STATUSES)
    rows = conn.execute(
        f"SELECT id, title, status FROM flow_bugs "
        f"WHERE story_id = ? AND status NOT IN ({placeholders})",
        (story_id, *_CLOSED_BUG_STATUSES),
    ).fetchall()
    if not rows:
        return None
    return Blocker(
        code=B_OPEN_BUG,
        detail=f"{len(rows)} open bug(s)",
        items=tuple(f"Bug '{r['title']}' — {r['status']}" for r in rows),
        refs=tuple(str(r["id"]) for r in rows),
    )


def _has_progress_log(conn: sqlite3.Connection, task_id: str) -> bool:
    if not guard.has_table(conn, "flow_progress_log"):
        return False
    row = conn.execute(
        "SELECT 1 FROM flow_progress_log WHERE task_id = ? LIMIT 1", (task_id,)
    ).fetchone()
    return row is not None


def _deliveries(conn: sqlite3.Connection, task_id: str) -> list[tuple[str, str]]:
    """``[(delivery_id, state)]``；表不存在 ⇒ ``[]``。"""
    if not guard.has_table(conn, "delivery_manifests"):
        return []
    rows = conn.execute(
        "SELECT delivery_id, state FROM delivery_manifests WHERE task_id = ? "
        "ORDER BY submitted_at_ms DESC, delivery_id",
        (task_id,),
    ).fetchall()
    return [(str(r["delivery_id"]), str(r["state"] or "")) for r in rows]


def _evidence_gaps(
    conn: sqlite3.Connection, tasks: Sequence[sqlite3.Row]
) -> list[Blocker]:
    """已完成任务的证据面：``missing_evidence`` / ``unverified_delivery`` / ``superseded_delivery``。

    三者互斥（同一任务只会落一个）：
    没有任何交付记录且没有进度日志 ⇒ ``missing_evidence``；
    有交付记录但当前没有被认可的交付 ⇒ 看是不是「曾通过已被顶替」。
    """
    no_evidence: list[str] = []
    unverified: list[str] = []
    superseded: list[str] = []
    for task in tasks:
        if str(task["status"] or "") != "done":
            continue
        task_id = str(task["id"])
        title = str(task["title"] or task_id)
        deliveries = _deliveries(conn, task_id)
        if not deliveries:
            if not _has_progress_log(conn, task_id):
                no_evidence.append(f"Task '{title}' — no progress log and no delivery")
            continue
        verified = _task_verified_id(task)
        accepted_now = any(delivery_id == verified and state == "accepted" for delivery_id, state in deliveries)
        if accepted_now:
            continue
        if any(state == "superseded" for _, state in deliveries):
            superseded.append(f"Task '{title}' — accepted delivery was superseded (re-verify)")
        else:
            unverified.append(f"Task '{title}' — delivery not verified")

    blockers: list[Blocker] = []
    if no_evidence:
        blockers.append(Blocker(B_MISSING_EVIDENCE, f"{len(no_evidence)} task(s) missing evidence", tuple(no_evidence)))
    if unverified:
        blockers.append(Blocker(B_UNVERIFIED_DELIVERY, f"{len(unverified)} unverified delivery(ies)", tuple(unverified)))
    if superseded:
        blockers.append(Blocker(B_SUPERSEDED_DELIVERY, f"{len(superseded)} superseded delivery(ies)", tuple(superseded)))
    return blockers


def _pending_approvals(conn: sqlite3.Connection, story_id: str) -> Blocker | None:
    items: list[str] = []
    refs: list[str] = []
    for table, label in (
        ("story_approvals", "Story 审批"),
        ("story_phase_approvals", "阶段审批"),
    ):
        if not guard.has_table(conn, table):
            continue
        rows = conn.execute(
            f"SELECT approval_id AS rid, action FROM {table} "
            f"WHERE story_id = ? AND status = 'pending'",
            (story_id,),
        ).fetchall()
        for row in rows:
            items.append(f"{label} {row['rid']} — pending ({row['action']})")
            refs.append(str(row["rid"]))
    if not items:
        return None
    return Blocker(B_PENDING_HUMAN_APPROVAL, f"{len(items)} pending approval(s)", tuple(items), tuple(refs))


def _owner_of(conn: sqlite3.Connection, uid: str) -> str:
    """``accounts.owner_uid``；表/列不存在 ⇒ ``''``（判不出来）。"""
    if not uid or "owner_uid" not in guard.table_columns(conn, "accounts"):
        return ""
    try:
        row = conn.execute("SELECT owner_uid FROM accounts WHERE uid = ?", (uid,)).fetchone()
        return str(row[0] or "") if row is not None else ""
    except Exception:
        return ""


def _self_acceptance(conn: sqlite3.Connection, story_id: str) -> Blocker | None:
    if not (guard.has_table(conn, "acceptance_tasks") and guard.has_table(conn, "delivery_manifests")):
        return None
    if not guard.has_table(conn, "flow_tasks"):
        return None
    rows = conn.execute(
        "SELECT a.acceptance_id, a.assignee_uid, a.self_review, d.delivery_id, d.submitted_by_uid "
        "FROM acceptance_tasks a "
        "JOIN delivery_manifests d ON d.delivery_id = a.delivery_id "
        "JOIN flow_tasks t ON t.id = d.task_id "
        "WHERE t.story_id = ? AND a.verdict = 'pass'",
        (story_id,),
    ).fetchall()
    items: list[str] = []
    refs: list[str] = []
    for row in rows:
        acceptor = str(row["assignee_uid"] or "")
        deliverer = str(row["submitted_by_uid"] or "")
        same_uid = bool(acceptor) and acceptor == deliverer
        same_owner = bool(acceptor) and _owner_of(conn, acceptor) == _owner_of(conn, deliverer) != ""
        if int(row["self_review"] or 0) == 1 or same_uid or same_owner:
            items.append(
                f"Acceptance {row['acceptance_id']} — self review ({acceptor or '-'} vs {deliverer or '-'})"
            )
            refs.append(str(row["acceptance_id"]))
    if not items:
        return None
    return Blocker(B_SELF_ACCEPTANCE, f"{len(items)} self-acceptance(s)", tuple(items), tuple(refs))


def _revocation_incomplete(conn: sqlite3.Connection, story_id: str) -> Blocker | None:
    if not guard.has_table(conn, "task_claims"):
        return None
    rows = conn.execute(
        "SELECT c.claim_id, c.task_id, c.uid, c.state FROM task_claims c "
        "JOIN flow_tasks t ON t.id = c.task_id "
        "WHERE t.story_id = ? AND c.state IN ('revoked','revoked_no_artifact') "
        "AND c.released_at_ms IS NULL",
        (story_id,),
    ).fetchall()
    if not rows:
        return None
    return Blocker(
        B_REVOCATION_INCOMPLETE,
        f"{len(rows)} incomplete revocation(s)",
        tuple(f"Claim {r['claim_id']} — {r['state']} (uid {r['uid']})" for r in rows),
        tuple(str(r["claim_id"]) for r in rows),
    )


def _dependency_unmet(conn: sqlite3.Connection, story_id: str) -> Blocker | None:
    if not guard.has_table(conn, "task_dependencies"):
        return None
    rows = conn.execute(
        "SELECT d.task_id, d.depends_on, t2.status AS dep_status, t.title AS dep_title "
        "FROM task_dependencies d "
        "JOIN flow_tasks t ON t.id = d.task_id "
        "JOIN flow_tasks t2 ON t2.id = d.depends_on "
        "WHERE t.story_id = ? AND t2.status != 'done'",
        (story_id,),
    ).fetchall()
    if not rows:
        return None
    return Blocker(
        B_DEPENDENCY_UNMET,
        f"{len(rows)} unmet dependency(ies)",
        tuple(
            f"Task {r['task_id']} depends on '{r['dep_title']}' — {r['dep_status']}"
            for r in rows
        ),
        tuple(str(r["depends_on"]) for r in rows),
    )


_CHECKS = {
    B_UNFINISHED_PHASE: lambda conn, sid, tasks: _unfinished_phases(conn, sid),
    B_UNFINISHED_TASK: lambda conn, sid, tasks: _unfinished_tasks(tasks),
    B_OPEN_BUG: lambda conn, sid, tasks: _open_bugs(conn, sid),
    B_MISSING_EVIDENCE: lambda conn, sid, tasks: _evidence_gaps(conn, tasks),
    B_UNVERIFIED_DELIVERY: lambda conn, sid, tasks: _evidence_gaps(conn, tasks),
    B_SUPERSEDED_DELIVERY: lambda conn, sid, tasks: _evidence_gaps(conn, tasks),
    B_PENDING_HUMAN_APPROVAL: lambda conn, sid, tasks: _pending_approvals(conn, sid),
    B_SELF_ACCEPTANCE: lambda conn, sid, tasks: _self_acceptance(conn, sid),
    B_REVOCATION_INCOMPLETE: lambda conn, sid, tasks: _revocation_incomplete(conn, sid),
    B_DEPENDENCY_UNMET: lambda conn, sid, tasks: _dependency_unmet(conn, sid),
}

#: 证据面三项由同一个函数产出（一次扫描出三条），单独建表避免重复求值
_EVIDENCE_CODES = (B_MISSING_EVIDENCE, B_UNVERIFIED_DELIVERY, B_SUPERSEDED_DELIVERY)


def _collect(
    conn: sqlite3.Connection, story_id: str, wanted: Iterable[str], *, strict: bool
) -> list[Blocker]:
    """按 ``wanted`` 求值，返回**按 BLOCKER_CODES 顺序**排好的 blockers。"""
    wanted_set = set(wanted)
    found: dict[str, Blocker] = {}
    tasks = _load_tasks(conn, story_id)

    if wanted_set & set(_EVIDENCE_CODES):
        try:
            for blocker in _evidence_gaps(conn, tasks):
                found[blocker.code] = blocker
        except Exception as exc:
            if strict:
                raise
            logger.warning("release_gate: missing_evidence 求值失败（跳过）story=%s: %s", story_id, exc)

    for code in BLOCKER_CODES:
        if code not in wanted_set or code in _EVIDENCE_CODES:
            continue
        try:
            blocker = _CHECKS[code](conn, story_id, tasks)
        except Exception as exc:
            if strict:
                raise
            logger.warning("release_gate: blocker %s 求值失败（跳过）story=%s: %s", code, story_id, exc)
            continue
        if blocker is not None:
            found[code] = blocker

    # 只按编码顺序返回（影子模式与 strict 都一样）—— 顺序稳定，日志可比对
    return [found[code] for code in BLOCKER_CODES if code in found]


# ── token ────────────────────────────────────────────────────────────────


def _issue_token(
    conn: sqlite3.Connection,
    story_id: str,
    action: str,
    now_ms: int,
    issued_by: str,
    *,
    override_reason: str = "",
) -> str:
    """签发一次性 token。表不存在 / 写失败 ⇒ ``""``（影子期不报错）。"""
    if not guard.has_table(conn, "gate_tokens"):
        return ""
    token = TOKEN_PREFIX + secrets.token_urlsafe(24)
    try:
        conn.execute(
            "INSERT INTO gate_tokens "
            "(token, story_id, action, issued_by, issued_at_ms, expires_at_ms, override_reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (token, story_id, action, issued_by, now_ms, now_ms + TOKEN_TTL_MS, override_reason),
        )
        return token
    except Exception as exc:
        logger.warning("release_gate: 签发 token 失败 story=%s action=%s: %s", story_id, action, exc)
        return ""


# ── 对外 API ─────────────────────────────────────────────────────────────


def release_gate(
    story_id: str,
    action: str,
    *,
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    checks: Sequence[str] | None = None,
    issue_token: bool | None = None,
    issued_by: str = "",
    now_ms: int | None = None,
) -> GateResult:
    """问一次门禁：这条 Story 能不能 ``complete`` / ``archive``。

    Args:
        story_id: Story id
        action: ``complete`` | ``archive``（非法值抛 ``ValueError``）
        conn: 复用调用方连接（**事务归调用方**：token 由调用方提交才可见）
        path: 显式库路径（测试/运维脚本用；缺省走 ``flow.db`` 的路径）
        checks: 只求这些 blocker 编码 —— **显式给 checks 即不受 policy 门控**，
            也不签 token。给 ``check_story_complete`` 的 L3 老口径用。
        issue_token: 通过时是否签发 token；缺省「policy 门控模式签、显式 checks 不签」
        issued_by: 签发人（进 ``gate_tokens.issued_by``）
        now_ms: 「现在」（测试注入用）

    Returns:
        :class:`GateResult`。**关闭态第一时间返回 ok**（不算 blockers、不写任何表）。
    """
    sid = str(story_id or "").strip()
    act = str(action or "").strip().lower()
    if act not in ACTIONS:
        raise ValueError(f"unknown action: {action!r} (expect one of {ACTIONS})")

    now = int(now_ms if now_ms is not None else guard.now_ms())
    gated = checks is None
    if checks is None:
        wanted: tuple[str, ...] = BLOCKER_CODES
        sign = True if issue_token is None else bool(issue_token)
    else:
        wanted = tuple(dict.fromkeys(str(code) for code in checks))
        unknown = [code for code in wanted if code not in BLOCKER_CODES]
        if unknown:
            raise ValueError(f"unknown blocker code(s): {unknown}")
        sign = False if issue_token is None else bool(issue_token)

    conn, owned = _open(conn, path)
    try:
        if conn is None:
            # 库都打不开 ⇒ 关闭态语义（影子期 fail-open）
            return GateResult(sid, act, True, (), {"policy": "unavailable"}, enabled=False)

        project_id = _project_id(conn, sid)
        enabled = policy_enabled(project_id, conn=conn)

        # 🔴 关闭态（且不是显式 checks）⇒ 第一时间返回，不算 blockers、不写表
        if gated and not enabled:
            return GateResult(sid, act, True, (), {"policy": "disabled", "project_id": project_id}, enabled=False)

        blockers = tuple(_collect(conn, sid, wanted, strict=not gated))
        ok = not blockers

        token = ""
        if ok and sign:
            token = _issue_token(conn, sid, act, now, issued_by or "")
            if owned and token:
                conn.commit()

        snapshot = {
            "policy": "enforced" if enabled else "explicit-checks",
            "project_id": project_id,
            "blocker_codes": list(code for code in BLOCKER_CODES if code in {b.code for b in blockers}),
            "checked_at_ms": now,
            "checked": len(wanted),
        }
        return GateResult(
            story_id=sid,
            action=act,
            ok=ok,
            blockers=blockers,
            snapshot=snapshot,
            token=token,
            enabled=enabled,
        )
    finally:
        if owned:
            guard.close_quietly(conn)


def observe(
    story_id: str,
    action: str = ACTION_ARCHIVE,
    *,
    surface: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
) -> GateResult | None:
    """**影子模式**：问一次门禁，把结论记进日志，**永不阻断、永不抛**。

    四条归档路径统一走这个入口（每个调用点一行）：

    - 关闭态 ⇒ 门禁什么都没算，``ok=True`` ⇒ 这里**一行日志都不写**（不污染原路径）
    - 启用态但不通过 ⇒ 一条 WARN，带全部 blocker 编码与明细；调用方**照旧执行**
    - 求值异常 ⇒ 一条 WARN，返回 ``None``

    Returns:
        门禁结论；求值失败 ⇒ ``None``。
    """
    try:
        result = release_gate(story_id, action, conn=conn, path=path)
    except Exception as exc:  # noqa: BLE001 - 影子期绝不允许门禁搞挂原路径
        logger.warning(
            "release_gate shadow[%s]: 求值失败（不影响原路径）story=%s action=%s: %s",
            surface or "-", story_id, action, exc,
        )
        return None
    if not result.ok:
        logger.warning(
            "release_gate shadow[%s]: story=%s action=%s blockers=%s %s",
            surface or "-",
            story_id,
            action,
            ",".join(result.codes) or "-",
            [b.items for b in result.blockers],
        )
    return result


__all__ = [
    "ACTION_ARCHIVE",
    "ACTION_COMPLETE",
    "ACTIONS",
    "BLOCKER_CODES",
    "Blocker",
    "GateResult",
    "TOKEN_TTL_MS",
    "observe",
    "policy_enabled",
    "release_gate",
]
