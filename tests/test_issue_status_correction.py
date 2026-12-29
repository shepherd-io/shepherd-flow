"""0.7.0 · #434 M5：管理员状态纠错（``POST /v1/issues/{issueId}/status-corrections``）。

真源：issue #434（状态纠错能力）的设计方案 v3 + issue #434 本身。

口径（每条都是真调用，不是文档复述）：

1. 纠错是**唯一**的管理员覆盖入口：任意来源状态（含终态 ``done``、含归档 ``archived``）→
   项目当前有效状态目录里的**任意**状态；不按迁移矩阵走、不复用 ``reopen``。
2. 权限固定 ``maintainer`` 及以上（``issue:correct_status``；``owner`` 同放行）；
   ``developer`` / ``reporter`` ⇒ 403；``automation:`` 主体 ⇒ 403
   （自动化窄表 ``ALLOWED_COMMAND_ACTIONS`` 里没有这个动作）。
3. ``reason`` 必填（⇒ ``reason_required``）；目标状态必须有效（⇒ ``invalid_status``，
   含 ``archived`` 永不是目标）；目标 == 当前 ⇒ ``changed=false`` 不写库不写事件。
4. 状态真变化：``reopen_count += 1``（交付快照 ``cycle:N -> N+1``）、``revision += 1``、
   追加一条 ``issue.status_corrected`` 事件（payload 带前后状态 / 原因 / 证据 /
   纠正人 / 授权动作 / 快照前后）、写一条同源结构化应用日志；**不**写
   ``issue_gate_results``、不伪造 pass / rework、不动 ``resolved_at_ms`` /
   ``verified_at_ms``、不改写 Task / Flow / 版本。
5. 终态守卫不变：``done`` 上 ``transitions/reopen`` 仍 ``already_terminal``（#436）。

定向测试（不跑全量、不起网关）。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid

import _flow_foundation_db as fx
import pytest

from shepherd.api import reads
from shepherd.flow import automation_principal, commands, lifecycle_actions, subjects

PRJ = "prj-434"
HUMAN = "human-434"
HUMAN2 = "human-434b"
MAINT = "agent-434-maint"  # maintainer
OWNER_H = HUMAN  # 人类 owner（项目角色 owner）
DEV = "agent-434-dev"  # developer
DEV_OTHER = "agent-434-dev2"
REPORTER = "agent-434-rep"
REVIEWER = "agent-434-rev"
QA_DEV = "agent-434-qa"

_OWNER_OF = {
    DEV: HUMAN,
    DEV_OTHER: HUMAN,
    REPORTER: HUMAN,
    REVIEWER: HUMAN2,
    QA_DEV: HUMAN2,
    MAINT: HUMAN2,
}


class World:
    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path
        self.cred = {
            uid: subjects.Credential(uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=owner)
            for uid, owner in _OWNER_OF.items()
        }
        self.cred[HUMAN] = subjects.Credential(HUMAN, key_label="k-human", authz_revision=1)

    # ── 造数据 ────────────────────────────────────────────────
    def issue(
        self,
        *,
        status: str = "open",
        assignee: str = DEV,
        owner: str = DEV,
        reviewer: str = "",
        qa: str = "",
        review_policy: str = "inherit",
        qa_policy: str = "inherit",
        reopen_count: int = 0,
        archived_at: str | None = None,
        archived_from_status: str = "",
        resolved_at_ms: int | None = None,
        verified_at_ms: int | None = None,
    ) -> str:
        iid = f"issue-{uuid.uuid4().hex[:8]}"
        self.conn.execute(
            "INSERT INTO issues (id, title, status, assignee, owner, project_id,"
            " review_policy, qa_policy, reviewer_uid, qa_uid, revision,"
            " reopen_count, archived_at, archived_from_status,"
            " resolved_at_ms, verified_at_ms)"
            " VALUES (?, 'corr', ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)",
            (
                iid,
                status,
                assignee,
                owner,
                PRJ,
                review_policy,
                qa_policy,
                reviewer,
                qa,
                reopen_count,
                archived_at,
                archived_from_status,
                int(resolved_at_ms or 0),
                int(verified_at_ms or 0),
            ),
        )
        self.conn.commit()
        return iid

    def row(self, issue_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        assert row is not None, issue_id
        return row

    def status(self, issue_id: str) -> str:
        return str(self.row(issue_id)["status"])

    def add_custom_status(self, key: str, *, deleted: bool = False) -> None:
        self.conn.execute(
            "INSERT INTO workflow_statuses (key, label, category, semantic, builtin,"
            " deleted_at_ms, revision) VALUES (?, ?, 'todo', '', 0, ?, 1)",
            (key, key, 1 if deleted else None),
        )
        self.conn.commit()

    # ── 走命令层 ──────────────────────────────────────────────
    def correct(self, uid: str | subjects.Credential, issue_id: str, target: str, **kw):
        cred = self.cred[uid] if isinstance(uid, str) else uid
        kw.setdefault("reason", "状态记错了，纠回正确状态")
        return commands.correct_issue_status(cred, issue_id=issue_id, target_status=target, **kw)

    def review(self, uid: str, issue_id: str, gate: str = "review", decision: str = "pass"):
        return commands.gate_decision(
            self.cred[uid], story_id=issue_id, gate_key=gate, decision=decision
        )

    def confirm(self, uid: str, issue_id: str):
        return commands.verify(
            self.cred[uid], story_id=issue_id, decision="pass", evidence={"cmd": "pytest"}
        )

    def reopen(self, uid: str, issue_id: str):
        return commands.verify(self.cred[uid], story_id=issue_id, decision="reopen", reason="返工")

    def events(self, issue_id: str) -> list[dict]:
        return list(reads.story_events(self.conn, issue_id)["items"])

    def correction_events(self, issue_id: str) -> list[dict]:
        return [e for e in self.events(issue_id) if e["action"] == "issue.status_corrected"]

    def gate_results(self, issue_id: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM issue_gate_results WHERE issue_id = ?", (issue_id,)
            ).fetchall()
        )


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "status-correction.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, HUMAN, kind="human")
    fx.add_account(conn, HUMAN2, kind="human")
    for uid, owner in _OWNER_OF.items():
        fx.add_account(conn, uid, owner_uid=owner)
        fx.bind_agent(uid, owner)
    for uid, role in (
        (DEV, "developer"),
        (DEV_OTHER, "developer"),
        (REVIEWER, "developer"),
        (QA_DEV, "developer"),
        (REPORTER, "reporter"),
        (MAINT, "maintainer"),
        (HUMAN, "owner"),
    ):
        fx.add_member(conn, uid, role, project_id=PRJ)
    yield World(conn, str(path))
    conn.close()


# ── ① 核心语义：任意来源 → 有效目录内任意状态 ─────────────────────────────


def _capture_status_correction_logs():
    """收集 ``shepherd.flow.lifecycle_actions`` 的日志行（不依赖 pytest 的 caplog）。"""
    records: list[str] = []

    class _Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:  # noqa: D102
            records.append(record.getMessage())

    handler = _Handler(level=logging.INFO)
    logger_obj = logging.getLogger("shepherd.flow.lifecycle_actions")
    previous = logger_obj.level
    logger_obj.setLevel(logging.INFO)
    logger_obj.addHandler(handler)
    return logger_obj, handler, previous, records


def test_maintainer_corrects_done_back_to_resolved(world: World):
    iid = world.issue(
        status="done",
        reopen_count=1,
        review_policy="require",
        qa_policy="require",
        reviewer=REVIEWER,
        qa=QA_DEV,
        resolved_at_ms=1_700_000_000_000,
        verified_at_ms=1_700_000_100_000,
    )
    gates_before = len(world.gate_results(iid))
    events_before = len(world.events(iid))

    logger_obj, handler, previous_level, captured = _capture_status_correction_logs()
    try:
        result = world.correct(
            MAINT,
            iid,
            "resolved",
            reason="误点确认，实际还没走 review",
            evidence={"source": "excel-import", "row": 42},
        )
    finally:
        logger_obj.removeHandler(handler)
        logger_obj.setLevel(previous_level)
    assert result.ok, result.to_dict()
    assert result.http_status == 200
    data = result.data
    assert data["status"] == "resolved"
    assert data["previous_status"] == "done"
    assert data["changed"] is True
    assert data["corrected_by"] == MAINT
    assert data["authz_action"] == "issue:correct_status"
    assert data["reopen_count"] == 2  # 快照前进
    assert data["snapshot_ref"] == "cycle:2"
    assert data["revision"] == 1
    assert data["evidence_ref"]  # 归一化后的证据引用

    row = world.row(iid)
    assert row["status"] == "resolved"
    assert row["reopen_count"] == 2
    assert row["revision"] == 1
    # 审计列不动：纠错不伪造完成时间
    assert row["resolved_at_ms"] == 1_700_000_000_000
    assert row["verified_at_ms"] == 1_700_000_100_000
    # 不写门禁结论、不伪造 pass / rework
    assert len(world.gate_results(iid)) == gates_before == 0

    corrections = world.correction_events(iid)
    assert len(corrections) == 1
    ev = corrections[0]
    assert ev["actor_uid"] == MAINT
    assert ev["resource_type"] == "issue"
    assert ev["resource_id"] == iid
    assert ev["before_rev"] == 0 and ev["after_rev"] == 1
    payload = ev["payload"]
    assert payload["from_status"] == "done"
    assert payload["to_status"] == "resolved"
    assert payload["reason"] == "误点确认，实际还没走 review"
    assert payload["evidence_ref"] == data["evidence_ref"]
    assert payload["corrected_by"] == MAINT
    assert payload["authz_action"] == "issue:correct_status"
    assert payload["reopen_count_before"] == 1
    assert payload["reopen_count_after"] == 2
    assert payload["snapshot_before"] == "cycle:1"
    assert payload["snapshot_after"] == "cycle:2"
    assert payload["correction"] is True
    # 一条事件，不是两条（不被当普通迁移记 issue.reopened）
    assert len(world.events(iid)) == events_before + 1
    assert not [e for e in world.events(iid) if e["action"] == "issue.reopened"]

    # 结构化应用日志（运维检索用）
    logged = [line for line in captured if line.startswith("issue.status_corrected ")]
    assert logged, f"必须有结构化应用日志：{captured}"
    _first, blob = logged[-1].split(" ", 1)
    record = json.loads(blob)
    assert record["action"] == "issue.status_corrected"
    assert record["issue_id"] == iid
    assert record["from_status"] == "done"
    assert record["to_status"] == "resolved"
    assert record["reason"] == "误点确认，实际还没走 review"
    assert record["corrected_by"] == MAINT
    assert record["reopen_count_before"] == 1
    assert record["reopen_count_after"] == 2
    assert record["event_id"] == ev["id"]


def test_after_correction_normal_review_and_confirm_flow_works(world: World):
    """纠错到 resolved 之后，正常门禁流程照走（新快照 cycle:N+1 是干净的）。"""
    iid = world.issue(
        status="done",
        reopen_count=1,
        review_policy="require",
        qa_policy="require",
        reviewer=REVIEWER,
        qa=QA_DEV,
    )
    assert world.correct(MAINT, iid, "resolved", reason="回到待评审").ok

    review = world.review(REVIEWER, iid, "review", "pass")
    assert review.ok, review.to_dict()
    assert review.data["status"] == "reviewed"
    # 结论绑在新快照上（不是旧 cycle:1）
    assert review.data["snapshot_ref"] == "cycle:2"

    qa = world.review(QA_DEV, iid, "qa", "pass")
    assert qa.ok, qa.to_dict()
    assert qa.data["status"] == "accepted"

    confirm = world.confirm(MAINT, iid)
    assert confirm.ok, confirm.to_dict()
    assert confirm.data["status"] == "done"


def test_correction_reaches_every_builtin_catalog_status(world: World):
    """内置目录里的每个状态都能被 `correct_status` 纠错到达。

    ⚠️ 契约变更（0.8.2 · #540 · 迁移 073）：内置目录新增第 8 个状态 `assigned`
    （有主未开工的投影态）⇒ 集合从 7 个变成 8 个；`archived` / `closed` 仍不在目录里。
    """
    catalog = lifecycle_actions.valid_status_catalog(world.conn)
    assert "archived" not in catalog
    assert "closed" not in catalog
    assert set(catalog) == {
        "open",
        "assigned",
        "in_progress",
        "resolved",
        "reviewed",
        "accepted",
        "reopen",
        "done",
    }

    for target in catalog:
        iid = world.issue(status="open", reopen_count=1)
        result = world.correct(MAINT, iid, target, reason=f"改成 {target}")
        assert result.ok, result.to_dict()
        assert result.data["status"] == target
        assert world.status(iid) == target
        # 同状态（open -> open）是 noop，快照不动；其余都 +1
        assert world.row(iid)["reopen_count"] == (1 if target == "open" else 2)


def test_correction_reaches_custom_status_but_not_soft_deleted_one(world: World):
    world.add_custom_status("triage")
    world.add_custom_status("gone", deleted=True)
    iid = world.issue(status="done")

    ok = world.correct(MAINT, iid, "triage", reason="改派到自定义状态")
    assert ok.ok, ok.to_dict()
    assert ok.data["status"] == "triage"

    bad = world.correct(MAINT, iid, "gone", reason="已软删的自定义状态")
    assert not bad.ok
    assert bad.http_status == 400
    assert bad.code == "invalid_status"
    assert world.status(iid) == "triage"


def test_correction_from_archived_clears_archived_at_but_keeps_archive_audit(world: World):
    iid = world.issue(
        status="archived",
        archived_at="2026-12-01 09:00:00",
        archived_from_status="done",
    )
    result = world.correct(MAINT, iid, "resolved", reason="归档错了，恢复到评审态")

    assert result.ok, result.to_dict()
    assert result.data["previous_status"] == "archived"
    assert result.data["status"] == "resolved"
    row = world.row(iid)
    assert row["status"] == "resolved"
    assert not row["archived_at"]  # 离开归档
    assert row["archived_from_status"] == "done"  # 归档审计字段保留
    assert row["reopen_count"] == 1


def test_same_status_is_noop_changed_false_no_event(world: World):
    iid = world.issue(status="resolved", reopen_count=1)
    before_events = len(world.events(iid))
    before_row = dict(world.row(iid))

    result = world.correct(MAINT, iid, "resolved", reason="已经是 resolved")

    assert result.ok, result.to_dict()
    assert result.data["changed"] is False
    assert result.data["reopen_count"] == 1
    assert result.data["snapshot_ref"] == "cycle:1"
    assert result.data["revision"] == before_row["revision"]
    assert world.row(iid)["reopen_count"] == 1
    assert world.row(iid)["revision"] == before_row["revision"]
    assert len(world.events(iid)) == before_events  # 一条事件都不写


def test_evidence_is_optional_and_empty_when_absent(world: World):
    iid = world.issue(status="done")
    result = world.correct(MAINT, iid, "resolved", reason="没带证据")
    assert result.ok, result.to_dict()
    assert result.data["evidence_ref"] == ""
    assert world.correction_events(iid)[0]["payload"]["evidence_ref"] == ""


def test_reason_and_evidence_are_required_bounded(world: World):
    iid = world.issue(status="done")
    missing = world.correct(MAINT, iid, "resolved", reason="   ")
    assert not missing.ok
    assert missing.http_status == 400
    assert missing.code == "reason_required"
    assert world.status(iid) == "done"
    assert world.correction_events(iid) == []

    none_target = world.correct(MAINT, iid, "", reason="没给目标")
    assert not none_target.ok
    assert none_target.code == "invalid_argument"


# ── ② 守卫：无效目标 / 权限 / 自动化 ──────────────────────────────────────


@pytest.mark.parametrize("target", ["bogus", "archived", "closed", "ARCHIVED", "donee"])
def test_invalid_target_status_is_rejected_and_changes_nothing(world: World, target: str):
    iid = world.issue(status="done", reopen_count=1)
    before = dict(world.row(iid))

    result = world.correct(MAINT, iid, target, reason="乱改")

    assert not result.ok
    assert result.http_status == 400
    assert result.code == "invalid_status"
    assert result.data["allowed"]
    after = dict(world.row(iid))
    assert after["status"] == before["status"]
    assert after["reopen_count"] == before["reopen_count"]
    assert after["revision"] == before["revision"]
    assert world.correction_events(iid) == []


def test_maintainer_and_owner_can_correct(world: World):
    for uid in (MAINT, HUMAN):
        iid = world.issue(status="done")
        result = world.correct(uid, iid, "in_progress", reason="恢复执行")
        assert result.ok, result.to_dict()
        assert result.data["status"] == "in_progress"


def test_developer_and_reporter_are_denied(world: World):
    for uid in (DEV, DEV_OTHER, REPORTER):
        iid = world.issue(status="done", assignee=uid, owner=uid)
        result = world.correct(uid, iid, "open", reason="想自己改")
        assert not result.ok, (uid, result.to_dict())
        assert result.http_status == 403
        assert result.code in ("forbidden_role", "grant_missing")
        assert world.status(iid) == "done"
        assert world.correction_events(iid) == []


def test_forged_automation_principal_is_denied(world: World):
    """``automation:`` 前缀是保留命名空间：没有 grant 一律拒，不回落普通主体。"""
    iid = world.issue(status="done")
    forged = subjects.Credential(
        uid="automation:rule_forged", key_label="k", verified=True
    )

    result = world.correct(forged, iid, "resolved", reason="自动化想改")

    assert not result.ok
    assert result.http_status == 403
    assert result.code == automation_principal.CODE_AUTOMATION_PRINCIPAL_DENIED
    assert world.status(iid) == "done"


def test_automation_narrow_table_never_allows_status_correction():
    """自动化窄表里没有 ``issue:correct_status`` ⇒ 合法的自动化凭据也做不了纠错。"""
    allowed = set().union(*automation_principal.ALLOWED_COMMAND_ACTIONS.values())
    assert "issue:correct_status" not in allowed
    assert "issue:gate_decide" not in allowed


def test_authz_action_is_registered_at_maintainer_tier():
    from shepherd.flow import authz, grant_policy

    assert authz.ACTION_MIN_ROLE["issue:correct_status"] == "maintainer"
    assert grant_policy.ACTION_GRANT_SCOPE["issue:correct_status"] == "task:manage"
    assert lifecycle_actions.AUTHZ_CORRECT_STATUS == "issue:correct_status"


def test_expected_revision_conflict_is_409(world: World):
    iid = world.issue(status="done")
    result = world.correct(MAINT, iid, "resolved", reason="并发冲突", expected_revision=5)
    assert not result.ok
    assert result.http_status == 409
    assert result.code == "version_conflict"
    assert world.status(iid) == "done"


def test_missing_issue_is_404(world: World):
    result = world.correct(MAINT, "issue-nope-434", "resolved", reason="不存在")
    assert not result.ok
    assert result.http_status == 404
    assert result.code == "story_not_found"


def test_idempotency_key_replays_without_second_event(world: World):
    iid = world.issue(status="done")
    first = world.correct(MAINT, iid, "resolved", reason="同一请求", idempotency_key="idem-corr-1")
    assert first.ok, first.to_dict()
    assert not first.replayed

    second = world.correct(MAINT, iid, "resolved", reason="同一请求", idempotency_key="idem-corr-1")

    assert second.ok, second.to_dict()
    assert second.replayed
    assert second.data["status"] == "resolved"
    assert len(world.correction_events(iid)) == 1
    assert world.row(iid)["reopen_count"] == 1


# ── ③ 终态守卫不变（#436）：done 上 reopen 仍 already_terminal ────────────


def test_transitions_reopen_on_done_still_already_terminal(world: World):
    iid = world.issue(status="done", reopen_count=1)

    result = world.reopen(MAINT, iid)

    assert not result.ok
    assert result.http_status == 409
    assert result.code == "already_terminal"
    assert world.status(iid) == "done"
    assert world.row(iid)["reopen_count"] == 1
    assert not [e for e in world.events(iid) if e["action"] == "issue.reopened"]


def test_correction_does_not_create_a_new_migration():
    """#434 M5 不加迁移：状态纠错复用既有表（issues / domain_events）。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    names = sorted(p.name for p in (root / "src" / "shepherd" / "migrations").glob("*.sql"))
    assert not [n for n in names if "status_correction" in n or "434" in n]
