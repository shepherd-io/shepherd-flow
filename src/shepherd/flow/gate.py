"""发布门禁 · ``release_gate`` 与一次性 ``gate_token``（批 4 · **阻断态**）。

依据：``docs/contracts/release-gate.md``（契约）与
``docs/design/api-and-state-integrity.md`` §9（设计）。

## 这一批做到哪一步

设计里的灰度分四步（§9.5）。本模块现在是**第 3/4 步**的代码：

1. 装 schema（``023`` 核心 + ``024`` 门禁）—— 已完成，``gate_policy`` 空表 ⇒ 全关
2. 影子模式：只记录 blockers、不阻断 —— 已完成
3. **切阻断**：调用方（``flow.db.archive_story`` / ``flow.commands.complete``）改为
   「不通过就不写」；不通过时抛 :class:`GateBlocked`（本模块）
4. 收口：``observe``（只记录）已删除，gate 成为唯一判据

## 仍然不改变任何既有行为

- **开关是数据行**：``gate_policy`` 没有 ``enforce=1`` 的行 ⇒ 第一时间返回 ok，
  不计算 blocker、不写表、不抛异常。**未开闸的项目行为与改动前完全一致。**
- 只在**已开闸项目**上才可能抛 :class:`GateBlocked`。
- 装 schema ≠ 启用；开闸仍需**人类显式指定项目**后插一行 policy（不由智能体自行开启）。

## 两条硬纪律

1. **纯读**：``release_gate`` 不写业务状态。唯一写入是「通过时签发 ``gate_token``」，
   而且只在**启用态**才可能发生。
2. **人类 override 不是绕过**（契约 §5）：``override_gate`` 必须带非空
   ``override_reason``，token 永久留痕（``gate_tokens.override_reason``）且写
   ``domain_events`` 审计；调用方再把原因落到 Story 上（``archived_override_reason``）。

## blocker 编码（稳定枚举，顺序即返回顺序）

返回**全部** blockers，不是遇到第一个就停 —— 修一个跑一次再发现下一个体验很差。
每个 blocker 的 ``items`` 是人可读的明细行（进日志 / 进授权卡），``refs`` 是行 id。

各编码的判据（全部机械、可复核）：

- ``unfinished_phase`` — 有阶段 ``status != 'done'``
- ``unfinished_task`` — 有任务 ``status`` 不在 ``phase_graph.TASK_COMPLETE_STATES``
  （``resolved`` / ``legacy_done`` / 历史 ``done``）
- ``open_bug`` — ``flow_bugs`` 里还有未关闭的缺陷
- ``missing_evidence`` — 已完成任务既无进度日志、也无交付记录
- ``unverified_delivery`` — 任务有交付记录，但 ``verified_delivery_id`` 没指向
  一条 ``state='accepted'`` 的交付
- ``superseded_delivery`` — 上面那种情况里，「曾经通过过」的那条已被顶替
  （``state='superseded'``）—— 曾经通过不算
- ``pending_human_approval`` — ``issue_approvals`` / ``issue_phase_approvals``
  里还有 ``pending``
- ``self_acceptance`` — 一份通过的验收里，验收人与交付人同 owner（或同一 uid），
  或该验收被标记 ``self_review=1``（自检只能当预检，不推进状态）
- ``revocation_incomplete`` — ``task_claims`` 里有已撤权但未释放的行
- ``dependency_unmet`` — 本 Story 的任务依赖了尚未完成的前置（完成态同样只认
  ``phase_graph.TASK_COMPLETE_STATES``）

## 与既有 L3 门的关系

``flow.db.check_story_complete`` 保留为**薄封装**（签名不变）：它用
``checks=(unfinished_phase, unfinished_task)`` 调本模块，即「只看阶段/任务是否
完成」的老口径。这两项是**硬门**（与 policy 无关），其余八项只在门禁启用后才参与。

## 降级

- **打不开库 ⇒ fail-closed**（``ok=False`` + ``gate_unavailable``）：**判不了就不许放行**。
  风险不在「返回不 ok」，而在**判库 ≠ 写库** —— 若门禁打不开库 A、写入发生在库 B
  （路径配错 / ``SHEPHERD_DB_PATH`` 指错 / 传了别的 ``conn``），空库上判「关闭态」就会
  放行一次本该被拦的写入。确需「库还没建、只想确认门禁不拦」的场景（一次性运维脚本），
  必须**显式**传 ``allow_unavailable=True``，默认不放行。
- 表不存在 / 列不存在 ⇒ 关闭态语义（``ok=True``，``enabled=False``）：那是「没装门禁层」，
  与「判不出来」不是一回事。
- 某个 blocker 求值抛异常 ⇒ **判不了就不放行**：该检查记一条 ``check_error`` blocker
  （``ok=False``），``logger.error`` 记录，明细进 ``snapshot.errors``。
  显式 ``checks=`` 的调用**照旧不吞异常**（老硬门，错误必须响亮地抛出去）
- 关闭态（policy 未启用）**连求值都不发生** ⇒ 求值异常在这个项目上不可能拦人
- ``gate_tokens`` 表不存在 ⇒ 不签发 token（返回空串），不报错
"""

from __future__ import annotations

import logging
import secrets
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import events
from shepherd.flow import phase_graph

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

#: 「库不可得 ⇒ 判不了」的专用编码。
#:
#: **刻意不进** :data:`BLOCKER_CODES`：它不是一个业务检查项，而是门禁根本没跑起来
#: （没有可用的库）。进枚举会改变默认 ``checks`` 的数量、返回顺序与 ``checked`` 计数，
#: 那是把「跑不了」伪装成「跑过了」。
B_GATE_UNAVAILABLE = "gate_unavailable"

#: 「某项检查判不了 ⇒ 不放行」的专用编码（fail-closed）。
#:
#: 与 :data:`B_GATE_UNAVAILABLE` 同款取舍：**刻意不进** :data:`BLOCKER_CODES` ——
#: 它不是业务检查项，而是「这一项没判出来」。进枚举会改变默认 ``checks`` 的数量、
#: 返回顺序与 ``checked`` 计数，把「判不了」伪装成「跑过了」。
#:
#: 语义只有一条：**判不了 ≠ 没问题**。表结构漂移 / SQL 报错时，旧行为是
#: ``logger.warning`` 后跳过该项（静默放行），现在改为产出本 blocker 并 ``ok=False``。
#: 明细（哪一项、什么异常类型）进 :attr:`GateResult.snapshot` 的 ``errors``。
B_CHECK_ERROR = "check_error"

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
    #: 存在 blockers 且项目已开闸 ⇒ 人类可以显式覆盖（不是绕过：要写原因 + 审计）
    can_override: bool = False

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(b.code for b in self.blockers)

    def to_dict(self) -> dict[str, Any]:
        return {
            "story_id": self.story_id,
            "action": self.action,
            "ok": self.ok,
            "enabled": self.enabled,
            "can_override": self.can_override,
            "token": self.token,
            "blockers": [b.to_dict() for b in self.blockers],
            "snapshot": dict(self.snapshot or {}),
        }


class GateBlocked(RuntimeError):
    """门禁拦下了一次状态推进（**只有已开闸项目**才会抛）。

    调用方必须显式处理它：要么放弃推进（智能体路径），要么走
    :func:`override_gate` 拿到带 ``override_reason`` 的人类覆盖 token 再推进。
    刻意用异常而不是返回码：漏处理的调用方会**响亮地**失败，而不是静默地
    「看起来成功了但状态没变」。
    """

    def __init__(self, result: GateResult, *, surface: str = "") -> None:
        self.result = result
        self.surface = surface or "-"
        codes = ",".join(result.codes) or "-"
        super().__init__(
            f"gate_blocked[{self.surface}]: story={result.story_id} "
            f"action={result.action} blockers={codes}"
        )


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


def story_project_id(
    story_id: str, *, conn: sqlite3.Connection | None = None, path: str | None = None
) -> str:
    """Story 的项目归属（**唯一真相是 ``issues.project_id``**；判不出 ⇒ ``""``）。

    公开这一条是为了让**别的模块按同一口径判项目**（例如 ``db.delete_issue`` 决定软删
    还是物理删）—— 各写一份「我认为的项目」就会有两套判据，那是这类门禁最典型的漏点。
    """
    sid = str(story_id or "").strip()
    if not sid:
        return ""
    conn, owned = _open(conn, path)
    try:
        if conn is None:
            return ""
        return _project_id(conn, sid)
    except Exception:
        return ""
    finally:
        if owned:
            guard.close_quietly(conn)


def _project_id(conn: sqlite3.Connection, story_id: str) -> str:
    """Issue 的项目归属 —— 唯一真相在 ``issues.project_id``（无兜底表）。"""
    if "project_id" in guard.table_columns(conn, "issues"):
        try:
            row = conn.execute(
                "SELECT project_id FROM issues WHERE id = ?", (story_id,)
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
        "SELECT id, title, status FROM flow_phases WHERE issue_id = ? ORDER BY sequence, id",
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
        f"SELECT {', '.join(wanted)} FROM flow_tasks WHERE issue_id = ? ORDER BY sequence, id",
        (story_id,),
    ).fetchall()
    return list(rows)


def _task_verified_id(row: sqlite3.Row) -> str:
    keys = row.keys()
    return str(row["verified_delivery_id"] or "") if "verified_delivery_id" in keys else ""


def _unfinished_tasks(tasks: Sequence[sqlite3.Row]) -> Blocker | None:
    # 036 阶段 4：Task 完成态含 ``resolved`` / ``legacy_done``（历史 done）——
    # 判据只有 ``phase_graph.TASK_COMPLETE_STATES`` 一份。
    bad = [t for t in tasks if str(t["status"] or "") not in phase_graph.TASK_COMPLETE_STATES]
    if not bad:
        return None
    return Blocker(
        code=B_UNFINISHED_TASK,
        detail=f"{len(bad)} task(s) not done",
        items=tuple(f"Task '{t['title']}' — {t['status']}" for t in bad),
        refs=tuple(str(t["id"]) for t in bad),
    )


def _open_bugs(conn: sqlite3.Connection, story_id: str) -> Blocker | None:
    """LEGACY 只读检查：旧库的 ``flow_bugs`` 仍能阻断完成。

    Bug 已统一为 ``issues.type='bug'``；本函数保留是为了不改变旧库的完成门禁，
    **不要**为它接新的写入方（新 Bug 走 Issue + Task 流程）。
    """
    if not guard.has_table(conn, "flow_bugs"):
        return None
    placeholders = ", ".join("?" for _ in _CLOSED_BUG_STATUSES)
    rows = conn.execute(
        f"SELECT id, title, status FROM flow_bugs "
        f"WHERE issue_id = ? AND status NOT IN ({placeholders})",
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
        if str(task["status"] or "") not in phase_graph.TASK_COMPLETE_STATES:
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
        ("issue_approvals", "Story 审批"),
        ("issue_phase_approvals", "阶段审批"),
    ):
        if not guard.has_table(conn, table):
            continue
        rows = conn.execute(
            f"SELECT approval_id AS rid, action FROM {table} "
            f"WHERE issue_id = ? AND status = 'pending'",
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
        "WHERE t.issue_id = ? AND a.verdict = 'pass'",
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
        "WHERE t.issue_id = ? AND c.state IN ('revoked','revoked_no_artifact') "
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
    """任务依赖里还有前置没到完成态（判据复用 ``phase_graph.TASK_COMPLETE_STATES``）。

    🔴 036 起 Task 完成态是 ``resolved``（历史 ``legacy_done`` / 老 ``done`` 同算）——
    这里再写一次 ``!= 'done'`` 就等于给「任务完成」造第二套枚举：所有 Task 都
    ``resolved`` 的 Issue 会因为依赖检查永远 ``dependency_unmet``，两条完成入口都被
    锁死。状态集合只许有一个来源。
    """
    if not guard.has_table(conn, "task_dependencies"):
        return None
    rows = conn.execute(
        "SELECT d.task_id, d.depends_on, t2.status AS dep_status, t2.title AS dep_title "
        "FROM task_dependencies d "
        "JOIN flow_tasks t ON t.id = d.task_id "
        "JOIN flow_tasks t2 ON t2.id = d.depends_on "
        "WHERE t.issue_id = ?",
        (story_id,),
    ).fetchall()
    unmet = [
        r for r in rows if str(r["dep_status"] or "") not in phase_graph.TASK_COMPLETE_STATES
    ]
    if not unmet:
        return None
    return Blocker(
        B_DEPENDENCY_UNMET,
        f"{len(unmet)} unmet dependency(ies)",
        tuple(
            f"Task {r['task_id']} depends on '{r['dep_title']}' — {r['dep_status']}"
            for r in unmet
        ),
        tuple(str(r["depends_on"]) for r in unmet),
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
) -> tuple[list[Blocker], list[dict[str, str]]]:
    """按 ``wanted`` 求值，返回 ``(按 BLOCKER_CODES 顺序排好的 blockers, errors)``。

    两条口径，取舍见模块文档「降级」一节：

    - ``strict=True``（显式 ``checks=`` 的老硬门）⇒ 求值异常**原样抛出**。
    - ``strict=False``（policy 门禁模式）⇒ 异常**不再跳过**，收进 ``errors``
      （``[{check, error_type}]``）。调用方据此产出 ``check_error`` blocker 并
      ``ok=False`` —— **判不了就不放行**。静默跳过等于在表结构漂移时假绿。
    """
    wanted_set = set(wanted)
    found: dict[str, Blocker] = {}
    errors: list[dict[str, str]] = []

    try:
        tasks = _load_tasks(conn, story_id)
    except Exception as exc:
        if strict:
            raise
        # 连任务清单都读不出来 ⇒ 所有想要的检查都判不了（宁可全拦，不猜）
        logger.error(
            "release_gate: 任务清单读取失败 ⇒ check_error（判不了就不放行）story=%s: %s",
            story_id,
            exc,
            exc_info=True,
        )
        return [], [
            {"check": code, "error_type": type(exc).__name__}
            for code in BLOCKER_CODES
            if code in wanted_set
        ]

    if wanted_set & set(_EVIDENCE_CODES):
        try:
            for blocker in _evidence_gaps(conn, tasks):
                found[blocker.code] = blocker
        except Exception as exc:
            if strict:
                raise
            logger.error(
                "release_gate: 证据面求值失败 ⇒ check_error（判不了就不放行）story=%s: %s",
                story_id,
                exc,
                exc_info=True,
            )
            # 一次扫描出三条 ⇒ 三条都算没判出来（不挑一条假装判过了）
            errors.extend(
                {"check": code, "error_type": type(exc).__name__}
                for code in _EVIDENCE_CODES
                if code in wanted_set
            )

    for code in BLOCKER_CODES:
        if code not in wanted_set or code in _EVIDENCE_CODES:
            continue
        try:
            blocker = _CHECKS[code](conn, story_id, tasks)
        except Exception as exc:
            if strict:
                raise
            logger.error(
                "release_gate: blocker %s 求值失败 ⇒ check_error（判不了就不放行）story=%s: %s",
                code,
                story_id,
                exc,
                exc_info=True,
            )
            errors.append({"check": code, "error_type": type(exc).__name__})
            continue
        if blocker is not None:
            found[code] = blocker

    # 只按编码顺序返回（影子模式与 strict 都一样）—— 顺序稳定，日志可比对
    return [found[code] for code in BLOCKER_CODES if code in found], errors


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
            "(token, issue_id, action, issued_by, issued_at_ms, expires_at_ms, override_reason) "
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
    allow_unavailable: bool = False,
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
        allow_unavailable: 库打不开时是否**放行**。缺省 ``False`` = fail-closed
            （``ok=False`` + ``gate_unavailable``）：**判不了就不许放行** —— 否则
            「判库 ≠ 写库」时门禁会在空库上判「关闭态」，放行一次本该被拦的写入。
            只有「库还没建、只想确认门禁不拦」的显式场景才传 ``True``。

    Returns:
        :class:`GateResult`。**关闭态第一时间返回 ok**（不算 blockers、不写任何表）；
        **库打不开默认不 ok**（见 ``allow_unavailable``）。"""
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
            # 🔴 库打不开 ⇒ **判不了就不许放行**（默认 fail-closed）。
            #    旧的 fail-open 在「判库 ≠ 写库」时会放行一次本该被拦的写入：
            #    门禁打不开库 A、写入落在库 B ⇒ 空库上判「关闭态」⇒ 假绿。
            if allow_unavailable:
                return GateResult(sid, act, True, (), {"policy": "unavailable"}, enabled=False)
            return GateResult(
                story_id=sid,
                action=act,
                ok=False,
                blockers=(
                    Blocker(
                        B_GATE_UNAVAILABLE,
                        "flow.db 打不开 ⇒ 门禁无法判定，默认不放行"
                        "（确需放行请显式传 allow_unavailable=True）",
                    ),
                ),
                snapshot={"policy": "unavailable", "checked_at_ms": now},
                enabled=False,
            )

        project_id = _project_id(conn, sid)
        enabled = policy_enabled(project_id, conn=conn)

        # 🔴 关闭态（且不是显式 checks）⇒ 第一时间返回，不算 blockers、不写表
        if gated and not enabled:
            return GateResult(sid, act, True, (), {"policy": "disabled", "project_id": project_id}, enabled=False)

        found, errors = _collect(conn, sid, wanted, strict=not gated)
        blockers = list(found)
        if errors:
            # 🔴 判不了 ≠ 没问题：任何检查求值失败都拦下（policy 模式）。
            #    明细进 items（人读）+ snapshot.errors（机读），日志走 logger.error。
            blockers.append(
                Blocker(
                    code=B_CHECK_ERROR,
                    detail=f"{len(errors)} check(s) 求值失败 ⇒ 判不了就不放行",
                    items=tuple(f"{e['check']} — {e['error_type']}" for e in errors),
                    refs=tuple(e["check"] for e in errors),
                )
            )
        blockers_t = tuple(blockers)
        ok = not blockers_t

        token = ""
        if ok and sign:
            token = _issue_token(conn, sid, act, now, issued_by or "")
            if owned and token:
                conn.commit()

        codes_in_order = [b.code for b in blockers_t]
        snapshot = {
            "policy": "enforced" if enabled else "explicit-checks",
            "project_id": project_id,
            # 业务检查按枚举顺序在前；非枚举码（check_error）追加在后 —— 顺序仍稳定
            "blocker_codes": [c for c in BLOCKER_CODES if c in codes_in_order]
            + [c for c in codes_in_order if c not in BLOCKER_CODES],
            # 求值失败明细（空列表 = 全部判出来了）。键恒在，消费方不必判存在性。
            "errors": errors,
            "checked_at_ms": now,
            "checked": len(wanted),
        }
        return GateResult(
            story_id=sid,
            action=act,
            ok=ok,
            blockers=blockers_t,
            snapshot=snapshot,
            token=token,
            enabled=enabled,
            # 只有「按 policy 判定的启用态」才给人开覆盖口子；显式 checks 是老硬门
            can_override=bool(gated and enabled and not ok),
        )
    finally:
        if owned:
            guard.close_quietly(conn)


def override_gate(
    story_id: str,
    action: str,
    *,
    reason: str,
    issued_by: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> GateResult:
    """**人类显式覆盖**：检查照跑，原因必须留痕（契约 §5）。

    与 :func:`release_gate` 的区别只有一处：``ok=False`` 时**仍然**签发 token，
    并把 ``reason`` 写进 ``gate_tokens.override_reason`` + ``domain_events``。

    🔴 不给 AI 留暗门：reason 为空一律 ``ValueError``（「确认原因」这一步不能省），
    且调用方必须是人（飞书 ``/archive <id> <原因>`` / 运维脚本），智能体工具不接这条。

    Returns:
        :class:`GateResult`，``ok=True``、``token`` 非空、``snapshot['policy']='override'``。

    Raises:
        ValueError: ``action`` 非法或 ``reason`` 为空
        RuntimeError: 库打不开 / ``gate_tokens`` 不存在（覆盖必须留痕，不能静默变成绕过）
    """
    sid = str(story_id or "").strip()
    act = str(action or "").strip().lower()
    if act not in ACTIONS:
        raise ValueError(f"unknown action: {action!r} (expect one of {ACTIONS})")
    why = str(reason or "").strip()
    if not why:
        raise ValueError("override_gate: override_reason 必填（人类覆盖必须留痕）")
    now = int(now_ms if now_ms is not None else guard.now_ms())

    conn, owned = _open(conn, path)
    try:
        if conn is None:
            raise RuntimeError("override_gate: flow.db 打不开，拒绝签发覆盖 token")
        base = release_gate(
            sid, act, conn=conn, issue_token=False, issued_by=issued_by, now_ms=now
        )
        token = _issue_token(conn, sid, act, now, issued_by or "", override_reason=why)
        if not token:
            raise RuntimeError(
                "override_gate: gate_tokens 表不存在或写入失败 —— 覆盖必须留痕，拒绝放行"
            )
        try:
            from shepherd.flow import events as _events

            _events.append(
                {
                    "action": "gate.override",
                    "resource_type": "issue",
                    "resource_id": sid,
                    "actor_agent": issued_by or "",
                    "project_id": str((base.snapshot or {}).get("project_id") or ""),
                    "payload": {
                        "action": act,
                        "override_reason": why,
                        "blocker_codes": list(base.codes),
                        "blockers": [b.to_dict() for b in base.blockers],
                        "gate_token": token,
                    },
                    "occurred_at_ms": now,
                },
                conn=conn,
            )
        except Exception as exc:  # noqa: BLE001 - 审计写失败必须响亮（覆盖是特批）
            logger.error("override_gate: 审计写入失败 story=%s: %s", sid, exc)
            if owned:
                conn.rollback()
            raise RuntimeError(f"override_gate: 审计写入失败，拒绝放行: {exc}") from exc
        if owned:
            conn.commit()

        snapshot = dict(base.snapshot or {})
        snapshot.update(
            {
                "policy": "override",
                "override_reason": why,
                "blocker_codes": list(base.codes),
                "can_override": True,
                "checked_at_ms": now,
            }
        )
        logger.warning(
            "release_gate override: story=%s action=%s by=%s blockers=%s reason=%s",
            sid, act, issued_by or "-", ",".join(base.codes) or "-", why,
        )
        return GateResult(
            story_id=sid,
            action=act,
            ok=True,
            blockers=base.blockers,
            snapshot=snapshot,
            token=token,
            enabled=base.enabled,
            can_override=True,
        )
    finally:
        if owned:
            guard.close_quietly(conn)


def policy_snapshot(
    *, conn: sqlite3.Connection | None = None, path: str | None = None
) -> dict[str, Any]:
    """门禁层的**只读**状态（``doctor`` / 运维脚本用，一律不抛异常）。

    为什么单列一个函数：doctor 是 bash，若让 bash 自己拼 SQL 判「开没开闸」，
    判据就会和运行期分叉（正是「两套判据 = 最典型的漏点」）。这里与
    :func:`policy_enabled` 读同一张表、同一列。

    ``state`` 取值：

    - ``absent`` — 库文件不存在（还没产生数据，不算问题）
    - ``not_installed`` — 库在，但没 ``gate_policy`` 表 ⇒ 关闭态
    - ``closed`` — 装了门禁层但没有 ``enforce=1`` 的行 ⇒ 行为与改动前一致
    - ``enforced`` — 至少一行 ``enforce=1`` ⇒ **已开闸：判不了就不放行**
    - ``unreadable`` — 库在但读不出来（取不到，不猜）
    """
    resolved = str(path or _resolve_db_path() or "")
    if not resolved or not Path(resolved).exists():
        return {"state": "absent", "path": resolved, "enforced_projects": []}

    own = conn is None
    if conn is None:
        conn = guard.connect_existing(resolved)
    if conn is None:
        return {"state": "unreadable", "path": resolved, "enforced_projects": []}
    try:
        if not guard.has_table(conn, "gate_policy"):
            return {"state": "not_installed", "path": resolved, "enforced_projects": []}
        rows = conn.execute(
            "SELECT project_id FROM gate_policy WHERE enforce = 1 ORDER BY project_id"
        ).fetchall()
        # 全局行 project_id='' → 用可读标签（doctor 上屏，空串看不出来是什么）
        projects = [str(row[0] or "(全局)") for row in rows]
        return {
            "state": "enforced" if projects else "closed",
            "path": resolved,
            "enforced_projects": projects,
        }
    except Exception:
        return {"state": "unreadable", "path": resolved, "enforced_projects": []}
    finally:
        if own:
            guard.close_quietly(conn)


# ── 开关写入 · gate enable / disable（人用的写路径）────────────────────────
#
# 为什么写在这里而不是 CLI 里：``gate_policy`` 的判据只允许有一份（见
# :func:`policy_snapshot` 的注释）。读（``policy_enabled`` / ``policy_snapshot``）
# 与写（``set_policy``）同模块，改口径时只有一个地方要动。
#
# 三条纪律：
#
# 1. **幂等** —— 目标值与现值相同 ⇒ 一个字节都不写（不插行、不追加事件）。
#    重复 ``enable`` 既不产生第二行，也不刷一串无意义事件。
# 2. **留痕** —— 真的发生变更时，``gate_policy`` 的 upsert 与 ``domain_events``
#    的追加在**同一个事务**里：要么都落，要么都不落。否则会出现「开了闸但查不到
#    谁开的」——那正是本卡要解决的问题。
# 3. **不建库、不建表** —— 库/表不存在 ⇒ 抛 :class:`GatePolicyError`。写命令不许
#    静默降级：静默降级的结果是「以为开了闸，其实写到了别的库 / 什么都没写」。
#
# 口径提醒：``disable`` 只关**本项目行**。若存在全局行（``project_id=''``）且
# ``enforce=1``，它照样生效（见 :func:`policy_enabled` 的 ``IN (?, '')``）——
# CLI 会把这件事明确喊出来，而不是让人以为关掉了。

POLICY_TABLE = "gate_policy"
ACTION_POLICY_ENABLED = "gate.policy.enabled"
ACTION_POLICY_DISABLED = "gate.policy.disabled"
GLOBAL_PROJECT_ID = ""
GLOBAL_LABEL = "(全局)"
_GLOBAL_ALIASES = frozenset({"", GLOBAL_LABEL, "global", "*"})


class GatePolicyError(RuntimeError):
    """门禁开关写不进去（库/表不可写、参数非法）。**不静默**：CLI 据此给退出码。"""


@dataclass(frozen=True)
class PolicyRow:
    """``gate_policy`` 的一行（原样事实）。"""

    project_id: str
    enforce: bool
    updated_at_ms: int
    updated_by: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "enforce": self.enforce,
            "updated_at_ms": self.updated_at_ms,
            "updated_by": self.updated_by,
        }


@dataclass(frozen=True)
class PolicyChange:
    """一次 enable / disable 的结果。``changed=False`` = 幂等命中，**没写库**。"""

    project_id: str
    enforce: bool
    changed: bool
    previous_enforce: bool | None
    updated_at_ms: int
    updated_by: str
    event_id: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "enforce": self.enforce,
            "changed": self.changed,
            "previous_enforce": self.previous_enforce,
            "updated_at_ms": self.updated_at_ms,
            "updated_by": self.updated_by,
            "event_id": self.event_id,
        }


def normalize_project_id(project_id: str | None) -> str:
    """规范化项目键：``""`` / ``(全局)`` / ``global`` / ``*`` ⇒ ``""``（全局行）。

    项目 id 形如 ``project-<hex>``，所以这三个别名不可能与真实项目撞车。
    """
    raw = str(project_id or "").strip()
    return GLOBAL_PROJECT_ID if raw in _GLOBAL_ALIASES else raw


def project_label(project_id: str | None) -> str:
    """上屏标签：全局行显示 ``(全局)``（空串在终端里看不出来是什么）。"""
    pid = normalize_project_id(project_id)
    return pid or GLOBAL_LABEL


def list_policies(
    *, conn: sqlite3.Connection | None = None, path: str | None = None
) -> list[PolicyRow]:
    """``gate_policy`` 全部行（含 ``enforce=0``）。表不存在 / 读失败 ⇒ ``[]``。"""
    conn, owned = _open(conn, path)
    try:
        if conn is None or not guard.has_table(conn, POLICY_TABLE):
            return []
        rows = conn.execute(
            "SELECT project_id, enforce, updated_at_ms, updated_by FROM gate_policy"
        ).fetchall()
        return [
            PolicyRow(
                project_id=str(row[0] or ""),
                enforce=int(row[1] or 0) == 1,
                updated_at_ms=int(row[2] or 0),
                updated_by=str(row[3] or ""),
            )
            for row in rows
        ]
    except Exception:
        return []
    finally:
        if owned:
            guard.close_quietly(conn)


def policy_view(
    *, conn: sqlite3.Connection | None = None, path: str | None = None
) -> dict[str, Any]:
    """``gate status`` 的数据面：每个项目**实际是否被拦** + 依据行 + 最近变更。

    只说事实（**只读，绝不建库/建表**）：``enabled`` 是 ``本项目行 enforce=1``
    或 ``全局行 enforce=1``（与 :func:`policy_enabled` 同一口径）。
    """
    snap = policy_snapshot(conn=conn, path=path)
    view: dict[str, Any] = {
        "path": snap.get("path", ""),
        "state": snap.get("state", "unknown"),
        "enforced_projects": list(snap.get("enforced_projects") or []),
        "global": None,
        "projects": [],
        "orphan_policies": [],
    }
    if snap.get("state") in ("absent", "unreadable"):
        return view

    own = conn is None
    if conn is None:
        conn = guard.connect_existing(str(snap.get("path") or "") or None)
    if conn is None:
        view["state"] = "unreadable"
        return view
    try:
        policies = {row.project_id: row for row in list_policies(conn=conn)}
        global_row = policies.get(GLOBAL_PROJECT_ID)
        if global_row is not None:
            view["global"] = {**global_row.to_dict(), "label": GLOBAL_LABEL}

        names: dict[str, str] = {}
        if guard.has_table(conn, "projects"):
            try:
                names = {
                    str(row[0] or ""): str(row[1] or "")
                    for row in conn.execute("SELECT id, name FROM projects").fetchall()
                }
            except Exception:
                names = {}

        seen: set[str] = set()
        for project_id, name in names.items():
            if not project_id:
                continue
            seen.add(project_id)
            own_row = policies.get(project_id)
            enabled_by_global = bool(global_row and global_row.enforce)
            if own_row is not None and own_row.enforce:
                scope = "project"
                source = own_row
            elif enabled_by_global:
                scope = "global"
                source = global_row
            else:
                scope = "none"
                source = own_row
            view["projects"].append(
                {
                    "project_id": project_id,
                    "name": name,
                    "enabled": bool(scope != "none"),
                    "scope": scope,
                    "enforce": bool(own_row.enforce) if own_row is not None else None,
                    "updated_at_ms": source.updated_at_ms if source is not None else 0,
                    "updated_by": source.updated_by if source is not None else "",
                }
            )
        # 不在 projects 表里的行（历史项目 / 手写 SQL 的 typo）→ 单独列出，别藏起来
        for project_id, row in sorted(policies.items()):
            if project_id in seen or project_id == GLOBAL_PROJECT_ID:
                continue
            view["orphan_policies"].append({**row.to_dict(), "label": project_id})
        return view
    finally:
        if own:
            guard.close_quietly(conn)


def resolve_project_id(
    ref: str | None, *, conn: sqlite3.Connection | None = None, path: str | None = None
) -> str | None:
    """项目 **id / project_key / name** ⇒ id（只读；``projects`` 表不存在 / 查不到 /
    歧义 / 读失败 ⇒ ``None``）。

    解析统一走 ``flow/projects.py::resolve_project_ref``（全仓唯一解析点，传 ``conn``
    即不 ``ensure_schema`` —— 读状态时**不该建库**；表不存在它按 ``not_found`` 处理）。
    为什么只读、不建：开闸写的是 ``gate_policy.project_id``，而人记得的是项目的
    KEY / 名；让 CLI 自己拼 ``SELECT`` 就等于给「项目怎么查」造第二份实现。
    """
    raw = str(ref or "").strip()
    if not raw:
        return None
    conn, owned = _open(conn, path)
    try:
        if conn is None or not guard.has_table(conn, "projects"):
            return None
        from shepherd.flow import projects as _projects

        found = _projects.resolve_project_ref(raw, conn=conn).project
        return str(found.id or "") if found is not None else None
    except Exception:
        return None
    finally:
        if owned:
            guard.close_quietly(conn)


def set_policy(
    project_id: str | None,
    *,
    enforce: bool,
    updated_by: str,
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> PolicyChange:
    """置某项目（``""`` = 全局行）的门禁开关，**幂等**且写一条 ``domain_events``。

    返回 :class:`PolicyChange`；``changed=False`` 表示现值已经等于目标值 ——
    此时**没有写库、也没有事件**（重复 enable 不该在账本里刷噪声）。

    抛 :class:`GatePolicyError`：库不存在/打不开、``gate_policy`` 表不存在、
    ``updated_by`` 为空、写库失败。**一律不静默降级**。
    """
    pid = normalize_project_id(project_id)
    who = str(updated_by or "").strip()
    if not who:
        raise GatePolicyError(
            "updated_by 不能为空：开/关闸必须留名（谁改的）—— --by 或默认 cli:<OS user>"
        )
    want = bool(enforce)

    resolved = str(path or _resolve_db_path() or "")
    own = conn is None
    if own:
        conn = guard.connect_existing(resolved or None)
        if conn is None:
            raise GatePolicyError(
                f"打不开 flow.db（不存在或不可写）：{resolved or '(未解析出路径)'}"
            )
        try:
            conn.execute("PRAGMA busy_timeout=30000")
        except Exception:
            pass
    assert conn is not None
    try:
        if not guard.has_table(conn, POLICY_TABLE):
            raise GatePolicyError(
                "gate_policy 表不存在 ⇒ 门禁层未安装：先跑 ensure_schema（或迁移 024），"
                "再开闸（不在这里替你建表：建表与开闸是两件事）"
            )
        row = conn.execute(
            "SELECT enforce, updated_at_ms, updated_by FROM gate_policy WHERE project_id = ?",
            (pid,),
        ).fetchone()
        previous: bool | None = None
        prev_ms = 0
        prev_by = ""
        if row is not None:
            previous = int(row[0] or 0) == 1
            prev_ms = int(row[1] or 0)
            prev_by = str(row[2] or "")
        if previous is not None and previous == want:
            return PolicyChange(
                project_id=pid,
                enforce=want,
                changed=False,
                previous_enforce=previous,
                updated_at_ms=prev_ms,
                updated_by=prev_by,
                event_id=None,
            )
        if previous is None and not want:
            # 没有行 = 关闭态（``policy_enabled`` 读空行 ⇒ False）⇒ 关闸是空操作。
            # 不插一行 ``enforce=0`` 的空壳：那会让「从没开过闸」和「开过又关掉」
            # 在表里长得一样，回滚审计时看不出区别。
            return PolicyChange(
                project_id=pid,
                enforce=False,
                changed=False,
                previous_enforce=None,
                updated_at_ms=0,
                updated_by="",
                event_id=None,
            )

        when = int(now_ms or guard.now_ms())
        if own:
            conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO gate_policy (project_id, enforce, updated_at_ms, updated_by) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(project_id) DO UPDATE SET "
            " enforce = excluded.enforce,"
            " updated_at_ms = excluded.updated_at_ms,"
            " updated_by = excluded.updated_by",
            (pid, 1 if want else 0, when, who),
        )
        event_id = events.append(
            events.DomainEvent(
                action=ACTION_POLICY_ENABLED if want else ACTION_POLICY_DISABLED,
                resource_type=POLICY_TABLE,
                resource_id=project_label(pid),
                actor_uid=who,
                project_id=pid,
                payload={
                    "project_id": pid,
                    "enforce": 1 if want else 0,
                    "previous_enforce": None if previous is None else int(previous),
                    "updated_by": who,
                    "source": "cli",
                },
                occurred_at_ms=when,
            ),
            conn=conn,
        )
        if own:
            conn.commit()
        return PolicyChange(
            project_id=pid,
            enforce=want,
            changed=True,
            previous_enforce=previous,
            updated_at_ms=when,
            updated_by=who,
            event_id=event_id,
        )
    except GatePolicyError:
        if own:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    except Exception as exc:
        if own:
            try:
                conn.rollback()
            except Exception:
                pass
        raise GatePolicyError(f"写 gate_policy 失败：{exc}") from exc
    finally:
        if own:
            guard.close_quietly(conn)


__all__ = [
    "ACTION_ARCHIVE",
    "ACTION_COMPLETE",
    "ACTION_POLICY_DISABLED",
    "ACTION_POLICY_ENABLED",
    "ACTIONS",
    "B_CHECK_ERROR",
    "B_GATE_UNAVAILABLE",
    "BLOCKER_CODES",
    "Blocker",
    "GLOBAL_LABEL",
    "GLOBAL_PROJECT_ID",
    "GateBlocked",
    "GatePolicyError",
    "GateResult",
    "POLICY_TABLE",
    "PolicyChange",
    "PolicyRow",
    "TOKEN_TTL_MS",
    "list_policies",
    "normalize_project_id",
    "override_gate",
    "policy_enabled",
    "policy_snapshot",
    "policy_view",
    "project_label",
    "release_gate",
    "resolve_project_id",
    "set_policy",
    "story_project_id",
]
