"""0.8.3 · #434 M1：done Issue 事后门禁 verdict 补记（late verdict）。

真源：``docs/design/work-item-status-and-roles.md`` §8.18（写入面 M1）。

口径（每条都走真 HTTP 面 ``world.app.handle``，不绕判定层）：

1. 唯一写入口 ``POST /v1/issues/{issueId}/gates/{gateKey}/late-verdicts``：对已冻结的
   ``done`` 快照**现在**做一次判定，只接受 ``decision=pass``；``reason`` 与 ``evidence``
   必填非空。
2. provenance 是显式列 ``issue_gate_results.verdict_origin ∈ {gate, late}``（迁移 075，
   ``NOT NULL DEFAULT 'gate'``）：正常门禁结论与 ``record_skips`` 保持 ``gate``；本端点
   写 ``late``。``evidence.late_verdict`` 由服务端注入，客户端自带 ⇒ 400。
3. 不改状态：``status`` / ``reopen_count`` / 快照 / 时间戳不动，只 ``revision + 1``；
   只写 ``issue.gate_verdict_backfilled``（不写 ``issue.reviewed`` / ``issue.done``）。
4. 准入：``status=done`` 且未归档；门禁**配置层**生效（``require`` 或 ``inherit`` +
   项目开关）；``qa`` 在 review 配置层生效时要求当前快照 review 已 ``pass``。
5. 权限与 ``gate_decision`` 对称：maintainer 及以上走 ``issue:gate_decide``；developer
   仅槽位持有人走 ``issue:review_own`` / ``issue:qa_own``；槽位存在性 / owner 级独立性
   沿用（``self_ok`` 模式记 ``self_decided``）。
6. 幂等：``Idempotency-Key`` 账本 + 自然幂等（最新已 ``pass`` ⇒ 200 ``changed=false``）；
   ``If-Match`` / ``expected_revision`` 冲突 ⇒ 409 ``version_conflict``。
7. 未知 body 字段 ⇒ 400 ``unknown_body_field``（不静默忽略）；未知 gateKey ⇒ 400。

定向测试（不跑全量、不起网关）。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from pathlib import Path
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import db as flow_db
from shepherd.flow import issue_gates as ig

PRJ = "prj-late"
OWNER_UID = "uid-owner"
MAINT_UID = "uid-maint"
DEV_UID = "uid-dev"
REVIEWER_UID = "uid-rev"
QA_UID = "uid-qa"
REPORTER_UID = "uid-reporter"

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_075 = REPO_ROOT / "src" / "shepherd" / "migrations" / "075_gate_late_verdicts.sql"

EVIDENCE = {"url": "https://ci.example/pipeline/42", "summary": "CI 全绿 + 人工复核"}


# ── 夹具与工具 ───────────────────────────────────────────────────────────────


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    rev: int | None = None,
    key: str | None = None,
):
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if rev is not None:
        headers["If-Match"] = f'"rev={rev}"'
    if key is not None:
        headers["Idempotency-Key"] = key
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        headers["Content-Type"] = "application/json"
    return world.app.handle(method, target, headers, payload)


def _seed(world: World) -> dict[str, str]:
    world.add_project(PRJ, name="事后门禁判定项目", project_key="LATE")
    tokens = {
        "owner": world.mint(OWNER_UID, label="owner"),
        "maintainer": world.mint(MAINT_UID, label="maint"),
        "developer": world.mint(DEV_UID, label="dev"),
        "reviewer": world.mint(REVIEWER_UID, label="rev"),
        "qa": world.mint(QA_UID, label="qa"),
        "reporter": world.mint(REPORTER_UID, label="reporter"),
    }
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    world.add_member(MAINT_UID, "maintainer", project_id=PRJ)
    world.add_member(DEV_UID, "developer", project_id=PRJ)
    world.add_member(REVIEWER_UID, "developer", project_id=PRJ)
    world.add_member(QA_UID, "developer", project_id=PRJ)
    world.add_member(REPORTER_UID, "reporter", project_id=PRJ)
    return tokens


def _issue(
    world: World,
    *,
    status: str = "done",
    review_policy: str = "require",
    qa_policy: str = "inherit",
    reviewer: str = REVIEWER_UID,
    qa: str = QA_UID,
    reopen_count: int = 0,
    archived_at: str | None = None,
    revision: int = 0,
    assignee: str = DEV_UID,
    resolved_at_ms: int = 111,
    verified_at_ms: int = 222,
) -> str:
    iid = f"issue-{uuid.uuid4().hex[:6]}"
    conn = world.writer()
    try:
        conn.execute(
            "INSERT INTO issues (id, title, status, owner, assignee, project_id,"
            " review_policy, qa_policy, reviewer_uid, qa_uid, revision, reopen_count,"
            " resolved_at_ms, verified_at_ms, archived_at, archived_from_status)"
            " VALUES (?, 'late', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')",
            (
                iid,
                status,
                OWNER_UID,
                assignee,
                PRJ,
                review_policy,
                qa_policy,
                reviewer,
                qa,
                revision,
                reopen_count,
                resolved_at_ms,
                verified_at_ms,
                archived_at,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return iid


def _set_project_switches(world: World, *, review: bool = False, qa: bool = False) -> None:
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE projects SET review_required = ?, qa_required = ? WHERE id = ?",
            (1 if review else 0, 1 if qa else 0, PRJ),
        )
        conn.commit()
    finally:
        conn.close()


def _gate_row(
    world: World,
    issue_id: str,
    *,
    gate_key: str = "review",
    decision: str = "skipped",
    snapshot: str = "cycle:0",
    decided_by: str = OWNER_UID,
    reason: str = "",
    evidence: dict[str, Any] | None = None,
    origin: str | None = None,
) -> str:
    rid = f"igr-{uuid.uuid4().hex[:10]}"
    columns = [
        "gate_result_id",
        "issue_id",
        "gate_key",
        "decision",
        "decided_by",
        "reason",
        "evidence_json",
        "snapshot_ref",
        "created_at_ms",
    ]
    values: list[Any] = [
        rid,
        issue_id,
        gate_key,
        decision,
        decided_by,
        reason,
        json.dumps(evidence or {}, ensure_ascii=False),
        snapshot,
        1,
    ]
    if origin is not None:
        columns.append("verdict_origin")
        values.append(origin)
    conn = world.writer()
    try:
        conn.execute(
            f"INSERT INTO issue_gate_results ({', '.join(columns)})"
            f" VALUES ({', '.join('?' for _ in columns)})",
            tuple(values),
        )
        conn.commit()
    finally:
        conn.close()
    return rid


def _rows(world: World, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = world.writer()
    try:
        return list(conn.execute(sql, params).fetchall())
    finally:
        conn.close()


def _issue_row(world: World, issue_id: str) -> sqlite3.Row:
    rows = _rows(world, "SELECT * FROM issues WHERE id = ?", (issue_id,))
    assert rows, issue_id
    return rows[0]


def _gate_rows(world: World, issue_id: str) -> list[sqlite3.Row]:
    return _rows(
        world,
        "SELECT * FROM issue_gate_results WHERE issue_id = ? ORDER BY rowid",
        (issue_id,),
    )


def _events(world: World, issue_id: str, action: str | None = None) -> list[dict[str, Any]]:
    if action is None:
        rows = _rows(
            world,
            "SELECT action, payload_json FROM domain_events WHERE resource_id = ? ORDER BY rowid",
            (issue_id,),
        )
    else:
        rows = _rows(
            world,
            "SELECT action, payload_json FROM domain_events"
            " WHERE resource_id = ? AND action = ? ORDER BY rowid",
            (issue_id, action),
        )
    return [{"action": r["action"], "payload": json.loads(r["payload_json"])} for r in rows]


def _late(
    world: World,
    issue_id: str,
    token: str,
    *,
    gate: str = "review",
    decision: str = "pass",
    reason: str = "事后补一次真实判定",
    evidence: Any = None,
    body: dict[str, Any] | None = None,
    rev: int | None = None,
    key: str | None = None,
):
    payload: dict[str, Any] = {}
    if body is None:
        payload = {
            "decision": decision,
            "reason": reason,
            "evidence": EVIDENCE if evidence is None else evidence,
        }
    else:
        payload = dict(body)
    return _call(
        world,
        "POST",
        f"/v1/issues/{issue_id}/gates/{gate}/late-verdicts",
        token=token,
        body=payload,
        rev=rev,
        key=key,
    )


def _capture_logs():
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


# ── ① 核心语义：对 done 快照补一次 late pass ─────────────────────────────────


def test_maintainer_backfills_review_verdict_on_done(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    resp = _late(world, iid, tokens["maintainer"])
    assert resp.status == 200, resp.payload
    data = resp.payload
    assert data["status"] == "done"
    assert data["previous_status"] == "done"
    assert data["changed"] is True
    assert data["gate_key"] == "review"
    assert data["decision"] == "pass"
    assert data["late"] is True
    assert data["previous_decision"] == "none"
    assert data["verdict_origin"] == "late"
    assert data["decided_by"] == MAINT_UID
    assert data["authz_action"] == "issue:gate_decide"
    assert data["snapshot_ref"] == "cycle:0"
    assert data["revision"] == 1
    assert data["reopen_count"] == 0
    assert data["decider_source"] == "slot"
    assert data["decider_mode"] == "independent"
    assert data["self_decided"] is False

    row = _issue_row(world, iid)
    assert row["status"] == "done"
    assert row["revision"] == 1
    assert row["reopen_count"] == 0
    assert row["resolved_at_ms"] == 111
    assert row["verified_at_ms"] == 222

    rows = _gate_rows(world, iid)
    assert len(rows) == 1
    gate = rows[0]
    assert gate["gate_result_id"] == data["gate_result_id"]
    assert gate["decision"] == "pass"
    assert gate["verdict_origin"] == "late"
    assert gate["snapshot_ref"] == "cycle:0"
    assert gate["decided_by"] == MAINT_UID
    assert gate["reason"] == "事后补一次真实判定"
    evidence = json.loads(gate["evidence_json"])
    assert evidence["url"] == EVIDENCE["url"]
    marker = evidence["late_verdict"]
    assert marker["recorded_at_status"] == "done"
    assert marker["previous_decision"] == "none"
    assert marker["configured_required"] is True
    assert gate["created_at_ms"] > 1000  # 判定时间是「现在」，不是倒签


def test_backfill_writes_only_backfilled_event_not_status_events(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    assert _late(world, iid, tokens["maintainer"]).status == 200

    events = _events(world, iid)
    actions = [e["action"] for e in events]
    assert actions == ["issue.gate_verdict_backfilled"]
    assert "issue.reviewed" not in actions
    assert "issue.done" not in actions
    assert "issue.accepted" not in actions
    payload = events[0]["payload"]
    assert payload["gate_key"] == "review"
    assert payload["decision"] == "pass"
    assert payload["late_verdict"] is True
    assert payload["verdict_origin"] == "late"
    assert payload["previous_decision"] == "none"
    assert payload["status"] == "done"
    assert payload["revision"] == 1
    assert payload["previous_revision"] == 0
    assert payload["policy"]["configured_required"] is True
    assert payload["policy"]["policy"] == "require"
    assert payload["decided_by"] == MAINT_UID
    assert payload["authz_action"] == "issue:gate_decide"
    assert payload["evidence_ref"]
    assert payload["gate_result_id"]
    assert "late_verdict" in json.loads(payload["evidence_ref"])


def test_backfill_emits_structured_log_line(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    logger_obj, handler, previous, records = _capture_logs()
    try:
        assert _late(world, iid, tokens["maintainer"]).status == 200
    finally:
        logger_obj.removeHandler(handler)
        logger_obj.setLevel(previous)
    lines = [r for r in records if r.startswith("issue.gate_verdict_backfilled ")]
    assert len(lines) == 1
    logged = json.loads(lines[0].split(" ", 1)[1])
    assert logged["issue_id"] == iid
    assert logged["gate_key"] == "review"
    assert logged["late_verdict"] is True
    assert logged["verdict_origin"] == "late"


# ── ② skipped 上追加 pass（S1）；已有 pass 自然幂等 ──────────────────────────


def test_late_verdict_appends_pass_after_skipped_without_rewriting(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    skipped_id = _gate_row(world, iid, decision="skipped", reason="当时开关关着")
    resp = _late(world, iid, tokens["maintainer"])
    assert resp.status == 200, resp.payload
    assert resp.payload["previous_decision"] == "skipped"
    assert resp.payload["changed"] is True

    rows = _gate_rows(world, iid)
    assert [r["decision"] for r in rows] == ["skipped", "pass"]
    assert [r["verdict_origin"] for r in rows] == ["gate", "late"]
    assert rows[0]["gate_result_id"] == skipped_id
    assert rows[0]["reason"] == "当时开关关着"  # skipped 行原样保留
    assert rows[1]["evidence_json"]

    conn = world.writer()
    try:
        latest = ig.current_decision(conn, iid, "review", "cycle:0")
    finally:
        conn.close()
    assert latest is not None
    assert latest["decision"] == "pass"
    assert latest["late"] is True
    assert latest["verdict_origin"] == "late"


def test_late_verdict_on_already_passed_is_changed_false(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    first = _late(world, iid, tokens["maintainer"])
    assert first.status == 200
    assert first.payload["changed"] is True
    rev_after_first = first.payload["revision"]

    second = _late(world, iid, tokens["maintainer"])
    assert second.status == 200, second.payload
    assert second.payload["changed"] is False
    assert second.payload["revision"] == rev_after_first
    assert second.payload["gate_result_id"] == first.payload["gate_result_id"]
    assert second.payload["late"] is True
    assert second.payload["verdict_origin"] == "late"

    assert _issue_row(world, iid)["revision"] == rev_after_first
    assert len(_gate_rows(world, iid)) == 1
    assert len(_events(world, iid)) == 1


def test_late_verdict_on_gate_origin_pass_keeps_origin_gate(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    existing = _gate_row(
        world,
        iid,
        decision="pass",
        reason="门禁位置上真判过",
    )
    resp = _late(world, iid, tokens["maintainer"])
    assert resp.status == 200, resp.payload
    assert resp.payload["changed"] is False
    assert resp.payload["late"] is False
    assert resp.payload["verdict_origin"] == "gate"
    assert resp.payload["gate_result_id"] == existing
    assert len(_gate_rows(world, iid)) == 1


# ── ③ 形状面：decision / reason / evidence / 保留键 / 未知字段 ───────────────


@pytest.mark.parametrize("bad", ["rework", "skipped", "", "PASSED"])
def test_decision_must_be_pass(world: World, bad: str):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    resp = _late(world, iid, tokens["maintainer"], decision=bad)
    assert resp.status == 400, resp.payload
    assert resp.payload["code"] == "invalid_argument"
    assert _gate_rows(world, iid) == []
    assert _issue_row(world, iid)["revision"] == 0


def test_reason_is_required(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    resp = _late(
        world, iid, tokens["maintainer"], body={"decision": "pass", "evidence": EVIDENCE}
    )
    assert resp.status == 400, resp.payload
    assert resp.payload["code"] == "reason_required"
    resp2 = _late(
        world,
        iid,
        tokens["maintainer"],
        body={"decision": "pass", "reason": "   ", "evidence": EVIDENCE},
    )
    assert resp2.status == 400
    assert resp2.payload["code"] == "reason_required"
    assert _gate_rows(world, iid) == []


@pytest.mark.parametrize("evidence", [None, {}, "", "   "])
def test_evidence_is_required_non_empty(world: World, evidence: Any):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    body: dict[str, Any] = {"decision": "pass", "reason": "补记"}
    if evidence is not None:
        body["evidence"] = evidence
    resp = _late(world, iid, tokens["maintainer"], body=body)
    assert resp.status == 400, resp.payload
    assert resp.payload["code"] == "invalid_argument"
    assert resp.payload["details"]["reason"] == "evidence_required"
    assert resp.payload["details"]["field"] == "evidence"
    assert _gate_rows(world, iid) == []


def test_non_object_evidence_shape_is_rejected(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    resp = _late(world, iid, tokens["maintainer"], evidence=["not", "an", "object"])
    assert resp.status == 400, resp.payload
    assert resp.payload["code"] == "invalid_argument"
    assert resp.payload["details"]["field"] == "evidence"
    assert _gate_rows(world, iid) == []


def test_client_supplied_reserved_evidence_key_is_rejected(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    forged = {"url": "https://ci.example/1", "late_verdict": {"previous_decision": "none"}}
    resp = _late(world, iid, tokens["maintainer"], evidence=forged)
    assert resp.status == 400, resp.payload
    assert resp.payload["code"] == "invalid_argument"
    assert resp.payload["details"]["reason"] == "reserved_evidence_key"
    assert resp.payload["details"]["field"] == "evidence"
    assert _gate_rows(world, iid) == []
    assert _events(world, iid) == []


def test_unknown_body_field_is_rejected_not_ignored(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    resp = _late(
        world,
        iid,
        tokens["maintainer"],
        body={
            "decision": "pass",
            "reason": "补记",
            "evidence": EVIDENCE,
            "verdict_origin": "gate",
        },
    )
    assert resp.status == 400, resp.payload
    assert resp.payload["code"] == "invalid_argument"
    assert resp.payload["details"]["reason"] == "unknown_body_field"
    assert resp.payload["details"]["field"] == "verdict_origin"
    assert _gate_rows(world, iid) == []
    assert _issue_row(world, iid)["revision"] == 0


def test_unknown_gate_key_is_rejected(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    resp = _late(world, iid, tokens["maintainer"], gate="deploy")
    assert resp.status == 400, resp.payload
    assert resp.payload["code"] == "invalid_argument"
    assert _gate_rows(world, iid) == []


def test_missing_issue_is_404(world: World):
    tokens = _seed(world)
    resp = _late(world, "issue-does-not-exist", tokens["maintainer"])
    assert resp.status == 404, resp.payload


# ── ④ 准入：状态 / 归档 / 配置层生效 / 顺序门禁 ─────────────────────────────


@pytest.mark.parametrize("status", ["resolved", "reviewed", "accepted", "open", "in_progress"])
def test_non_done_status_is_invalid_transition(world: World, status: str):
    tokens = _seed(world)
    iid = _issue(world, status=status, review_policy="require")
    resp = _late(world, iid, tokens["maintainer"])
    assert resp.status == 409, resp.payload
    assert resp.payload["code"] == "invalid_transition"
    assert resp.payload["details"]["required_status"] == ["done"]
    assert _gate_rows(world, iid) == []


def test_archived_issue_is_frozen(world: World):
    tokens = _seed(world)
    iid = _issue(
        world,
        review_policy="require",
        archived_at="2026-12-01 00:00:00",
    )
    resp = _late(world, iid, tokens["maintainer"])
    assert resp.status == 409, resp.payload
    assert resp.payload["code"] == "invalid_transition"


@pytest.mark.parametrize("policy", ["inherit", "skip"])
def test_gate_not_configured_is_invalid_transition(world: World, policy: str):
    tokens = _seed(world)
    iid = _issue(world, review_policy=policy)
    resp = _late(world, iid, tokens["maintainer"])
    assert resp.status == 409, resp.payload
    assert resp.payload["code"] == "invalid_transition"
    assert resp.payload["details"]["gate_key"] == "review"
    assert _gate_rows(world, iid) == []


def test_inherit_with_project_switch_on_is_configured(world: World):
    tokens = _seed(world)
    _set_project_switches(world, review=True)
    iid = _issue(world, review_policy="inherit")
    resp = _late(world, iid, tokens["maintainer"])
    assert resp.status == 200, resp.payload
    assert resp.payload["late"] is True


def test_qa_requires_review_pass_when_review_configured(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require", qa_policy="require")
    resp = _late(world, iid, tokens["maintainer"], gate="qa")
    assert resp.status == 409, resp.payload
    assert resp.payload["code"] == "review_not_passed"
    assert _gate_rows(world, iid) == []

    assert _late(world, iid, tokens["maintainer"], gate="review").status == 200
    ok = _late(world, iid, tokens["maintainer"], gate="qa")
    assert ok.status == 200, ok.payload
    assert ok.payload["gate_key"] == "qa"
    assert ok.payload["decision"] == "pass"
    assert ok.payload["status"] == "done"
    assert [r["gate_key"] for r in _gate_rows(world, iid)] == ["review", "qa"]
    assert _issue_row(world, iid)["revision"] == 2


def test_qa_does_not_require_review_when_review_not_configured(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="inherit", qa_policy="require")
    resp = _late(world, iid, tokens["maintainer"], gate="qa")
    assert resp.status == 200, resp.payload
    assert resp.payload["gate_key"] == "qa"


def test_late_verdict_does_not_touch_snapshot_or_timestamps(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require", reopen_count=2, revision=5)
    resp = _late(world, iid, tokens["maintainer"])
    assert resp.status == 200, resp.payload
    assert resp.payload["snapshot_ref"] == "cycle:2"
    assert resp.payload["reopen_count"] == 2
    assert resp.payload["revision"] == 6
    row = _issue_row(world, iid)
    assert row["reopen_count"] == 2
    assert row["status"] == "done"
    assert row["resolved_at_ms"] == 111
    assert row["verified_at_ms"] == 222
    assert _gate_rows(world, iid)[0]["snapshot_ref"] == "cycle:2"


# ── ⑤ 权限对称：槽位 / 角色 / 独立性 / self_ok ───────────────────────────────


def test_owner_can_backfill_too(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    resp = _late(world, iid, tokens["owner"])
    assert resp.status == 200, resp.payload
    assert resp.payload["decided_by"] == OWNER_UID


def test_developer_in_reviewer_slot_can_backfill_via_own_action(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require", reviewer=REVIEWER_UID)
    resp = _late(world, iid, tokens["reviewer"])
    assert resp.status == 200, resp.payload
    assert resp.payload["decided_by"] == REVIEWER_UID
    assert resp.payload["authz_action"] == "issue:review_own"
    assert _gate_rows(world, iid)[0]["verdict_origin"] == "late"


def test_developer_not_in_slot_is_denied(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require", reviewer=REVIEWER_UID)
    resp = _late(world, iid, tokens["developer"])
    assert resp.status == 403, resp.payload
    assert resp.payload["code"] in ("not_reviewer", "forbidden_role")
    assert _gate_rows(world, iid) == []


def test_reporter_is_denied(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require", reviewer=REVIEWER_UID)
    resp = _late(world, iid, tokens["reporter"])
    assert resp.status == 403, resp.payload
    assert _gate_rows(world, iid) == []


def test_no_credential_is_401(world: World):
    _seed(world)
    iid = _issue(world, review_policy="require")
    resp = _call(
        world,
        "POST",
        f"/v1/issues/{iid}/gates/review/late-verdicts",
        body={"decision": "pass", "reason": "补记", "evidence": EVIDENCE},
    )
    assert resp.status == 401, resp.payload


def test_slot_missing_is_reviewer_uid_required(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require", reviewer="")
    resp = _late(world, iid, tokens["maintainer"])
    assert resp.status == 409, resp.payload
    assert resp.payload["code"] == "reviewer_uid_required"
    assert _gate_rows(world, iid) == []


def test_same_responsible_party_is_self_review_under_independent_mode(world: World):
    """经办人与判定人同一责任主体 ⇒ 403 self_review（独立模式默认判据）。"""
    tokens = _seed(world)
    iid = _issue(
        world, review_policy="require", reviewer=DEV_UID, assignee=DEV_UID
    )
    resp = _late(world, iid, tokens["developer"])
    assert resp.status == 403, resp.payload
    assert resp.payload["code"] == "self_review"
    assert _gate_rows(world, iid) == []


def test_self_ok_mode_records_self_decided_true(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require", reviewer=DEV_UID, assignee=DEV_UID)
    # 切策略的 review 判定人模式 = self_ok（直接改库：策略写面由 #510 覆盖）。
    conn = world.writer()
    try:
        row = conn.execute(
            "SELECT workflow_policy_key, project_id FROM issues WHERE id = ?", (iid,)
        ).fetchone()
        policy_key = str(row["workflow_policy_key"] or "default")
        if conn.execute(
            "SELECT 1 FROM workflow_policies WHERE policy_key = ?", (policy_key,)
        ).fetchone() is None:
            conn.execute(
                "INSERT INTO workflow_policies (policy_key, name, initial_status, builtin, revision)"
                " VALUES (?, ?, 'open', 0, 1)",
                (policy_key, policy_key),
            )
            for t in conn.execute(
                "SELECT transition_key, from_status, to_status, effect,"
                " allow_any_developer, require_reason FROM workflow_transitions"
                " WHERE policy_key = 'default'"
            ).fetchall():
                conn.execute(
                    "INSERT INTO workflow_transitions (policy_key, transition_key,"
                    " from_status, to_status, effect, allow_any_developer, require_reason)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (policy_key, *tuple(t)),
                )
            for r in conn.execute(
                "SELECT transition_key, role_key FROM workflow_transition_roles"
                " WHERE policy_key = 'default'"
            ).fetchall():
                conn.execute(
                    "INSERT INTO workflow_transition_roles (policy_key, transition_key, role_key)"
                    " VALUES (?, ?, ?)",
                    (policy_key, *tuple(r)),
                )
        conn.execute(
            "UPDATE workflow_policies SET review_decider_mode = 'self_ok'"
            " WHERE policy_key = ?",
            (policy_key,),
        )
        conn.execute(
            "UPDATE issues SET workflow_policy_key = ? WHERE id = ?", (policy_key, iid)
        )
        conn.commit()
    finally:
        conn.close()
    resp = _late(world, iid, tokens["developer"])
    assert resp.status == 200, resp.payload
    assert resp.payload["decider_mode"] == "self_ok"
    assert resp.payload["self_decided"] is True
    assert resp.payload["decided_by"] == DEV_UID


# ── ⑥ 幂等与并发 ────────────────────────────────────────────────────────────


def test_if_match_conflict_is_409_and_writes_nothing(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require", revision=3)
    resp = _late(world, iid, tokens["maintainer"], rev=2)
    assert resp.status == 409, resp.payload
    assert resp.payload["code"] == "version_conflict"
    assert _gate_rows(world, iid) == []
    assert _issue_row(world, iid)["revision"] == 3


def test_expected_revision_in_body_conflict_is_409(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require", revision=2)
    resp = _late(
        world,
        iid,
        tokens["maintainer"],
        body={
            "decision": "pass",
            "reason": "补记",
            "evidence": EVIDENCE,
            "expected_revision": 1,
        },
    )
    assert resp.status == 409, resp.payload
    assert resp.payload["code"] == "version_conflict"
    assert _gate_rows(world, iid) == []


def test_idempotency_key_replays_without_second_write(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    key = f"idem-late-{uuid.uuid4().hex[:8]}"
    first = _late(world, iid, tokens["maintainer"], key=key)
    assert first.status == 200, first.payload
    assert first.payload["changed"] is True
    second = _late(world, iid, tokens["maintainer"], key=key)
    assert second.status == 200, second.payload
    assert second.payload["gate_result_id"] == first.payload["gate_result_id"]
    assert second.payload["revision"] == first.payload["revision"]
    assert len(_gate_rows(world, iid)) == 1
    assert len(_events(world, iid)) == 1


# ── ⑦ 读面：provenance 可见 + 老行默认 gate ─────────────────────────────────


def test_decisions_read_face_exposes_verdict_origin(world: World):
    tokens = _seed(world)
    iid = _issue(world, review_policy="require")
    _gate_row(world, iid, decision="skipped", decided_by="", reason="当时跳过")
    assert _late(world, iid, tokens["maintainer"]).status == 200

    view = _call(
        world, "GET", f"/v1/issues/{iid}/gates/review/decisions", token=tokens["maintainer"]
    )
    assert view.status == 200, view.payload
    items = view.payload.get("items") or view.payload.get("gate_results") or []
    assert len(items) == 2, view.payload
    by_origin = {item["verdict_origin"]: item for item in items}
    assert set(by_origin) == {"gate", "late"}
    assert by_origin["gate"]["late"] is False
    assert by_origin["gate"]["decision"] == "skipped"
    assert by_origin["late"]["late"] is True
    assert by_origin["late"]["decision"] == "pass"


def test_legacy_rows_default_to_gate_origin(world: World):
    _seed(world)
    iid = _issue(world)
    _gate_row(world, iid, decision="pass", origin=None)
    rows = _gate_rows(world, iid)
    assert rows[0]["verdict_origin"] == "gate"


def test_normalize_verdict_origin_fails_closed_to_gate():
    assert ig.normalize_verdict_origin("late") == "late"
    assert ig.normalize_verdict_origin("gate") == "gate"
    assert ig.normalize_verdict_origin("") == "gate"
    assert ig.normalize_verdict_origin("LATE") == "late"
    assert ig.normalize_verdict_origin("forged") == "gate"
    assert ig.normalize_verdict_origin(None) == "gate"


# ── ⑧ 迁移 075：只加一列，老行默认 gate，重放幂等 ──────────────────────────


def test_migration_075_adds_verdict_origin_with_gate_default(world: World):
    _seed(world)
    iid = _issue(world)
    _gate_row(world, iid, decision="pass", origin=None)
    # 降级成 074 形态：撤列 + 撤迁移账本
    conn = world.writer()
    try:
        conn.execute("ALTER TABLE issue_gate_results DROP COLUMN verdict_origin")
        conn.execute("DELETE FROM schema_version WHERE version = 75")
        conn.commit()
    finally:
        conn.close()

    flow_db.ensure_schema(world.db_path)
    from shepherd.migration_runner import MigrationRunner

    MigrationRunner(world.db_path).run_all()

    conn = world.writer()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(issue_gate_results)")}
        assert "verdict_origin" in cols
        row = conn.execute(
            "SELECT verdict_origin FROM issue_gate_results WHERE issue_id = ?", (iid,)
        ).fetchone()
        assert row["verdict_origin"] == "gate"
    finally:
        conn.close()

    sql = MIGRATION_075.read_text(encoding="utf-8")
    alters = [
        line for line in sql.splitlines() if line.strip().upper().startswith("ALTER TABLE")
    ]
    assert len(alters) == 1
    assert "ADD COLUMN verdict_origin" in alters[0]
    assert "NOT NULL DEFAULT 'gate'" in alters[0]


def test_runtime_ddl_matches_migration_075():
    ddl = [
        row
        for row in flow_db._RUNTIME_COLUMN_DDL
        if row[0] == "issue_gate_results" and row[1] == "verdict_origin"
    ]
    assert ddl == [
        ("issue_gate_results", "verdict_origin", "TEXT NOT NULL DEFAULT 'gate'")
    ]
