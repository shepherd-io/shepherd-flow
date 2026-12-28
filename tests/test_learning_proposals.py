"""学习提案存储 · Learning proposal store (#134 · M1).

覆盖 ``docs/design/learning-review-evidence.md`` §十一 M1 全部验收项：

  - 同会话里的重复摘要只计 1 次观测；跨会话计 2 次
  - 同指纹重复不提（不新建行 + 写 ``suppressed`` 事件）
  - 同主张新证据可重开并挂 ``supersedes_id``（旧行保留）
  - 空 profile 拒绝（写） / 返回空（读）；跨 profile 读不到、改不到
  - 老 ``memory.db`` 升级后三张表自建且不动 schema 号、不碰 ``flow.db``
  - 事件只增不改（UPDATE / DELETE 被触发器拒绝）

Design: docs/design/learning-review-evidence.md
"""

from __future__ import annotations

import sqlite3

import pytest

from shepherd.learning import proposal_store as ps
from shepherd.learning.profile_scope import ProfileScopeError
from shepherd.learning.skill_candidates import session_digest
from shepherd.migration_runner import MEMORY_SCHEMA_MAX, bootstrap_memory_db

A = "agent-a"
B = "agent-b"

NEW_TABLES = {
    "learning_signal_observations",
    "learning_proposals",
    "learning_proposal_events",
}


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "memory.db")


def _kwargs(**overrides):
    kw = {
        "source": "learning_review",
        "signal_kind": "repeated_failure",
        "claim_kind": "behavioral",
        "claim_text": "部署前应先跑一组最小代表操作",
        "verification": "verified",
        "destination": "check",
        "action": "create",
        "claim_fingerprint": "claim-deploy-min-op",
        "evidence_digest": "ev-1",
    }
    kw.update(overrides)
    return kw


def _tables(path: str) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        conn.close()


# ═══════════════════════════════════════════════════════════════
# 观测去重 · Observations
# ═══════════════════════════════════════════════════════════════


class TestObservations:

    def test_same_session_duplicate_summary_counts_once(self, db):
        key = "obs-deploy-min-op"
        s1 = session_digest("session-1", A)
        first = ps.record_observation(
            A, key, "repeated_failure", "tool", s1, "ev-a",
            subject_ref="terminal", observed_at=100.0, db_path=db,
        )
        second = ps.record_observation(
            A, key, "repeated_failure", "tool", s1, "ev-a",
            subject_ref="terminal", observed_at=200.0, db_path=db,
        )
        assert first is True
        assert second is False
        assert ps.count_observations(A, key, db_path=db) == 1

        conn = sqlite3.connect(db)
        try:
            row = conn.execute(
                "SELECT first_seen_at, last_seen_at, session_digest"
                " FROM learning_signal_observations"
                " WHERE profile_id = ? AND observation_key = ?",
                (A, key),
            ).fetchone()
        finally:
            conn.close()
        assert row == (100.0, 200.0, s1)

    def test_two_independent_sessions_count_twice(self, db):
        key = "obs-deploy-min-op"
        assert ps.record_observation(
            A, key, "repeated_failure", "tool",
            session_digest("session-1", A), "ev-a", db_path=db,
        ) is True
        assert ps.record_observation(
            A, key, "repeated_failure", "tool",
            session_digest("session-2", A), "ev-a", db_path=db,
        ) is True
        # 同会话再报一次仍然只算 1 次
        assert ps.record_observation(
            A, key, "repeated_failure", "tool",
            session_digest("session-2", A), "ev-a", db_path=db,
        ) is False
        assert ps.count_observations(A, key, db_path=db) == 2

    def test_observations_are_scoped_to_profile(self, db):
        key = "obs-deploy-min-op"
        ps.record_observation(
            A, key, "repeated_failure", "tool",
            session_digest("session-1", A), "ev-a", db_path=db,
        )
        assert ps.count_observations(B, key, db_path=db) == 0
        assert ps.record_observation(
            B, key, "repeated_failure", "tool",
            session_digest("session-1", B), "ev-a", db_path=db,
        ) is True
        assert ps.count_observations(A, key, db_path=db) == 1
        assert ps.count_observations(B, key, db_path=db) == 1

    def test_empty_profile_and_empty_key_fail_closed(self, db):
        with pytest.raises(ProfileScopeError):
            ps.record_observation(
                "  ", "obs-1", "repeated_failure", "tool", "sess", "ev", db_path=db
            )
        with pytest.raises(ProfileScopeError):
            ps.record_observation(
                None, "obs-1", "repeated_failure", "tool", "sess", "ev", db_path=db
            )
        assert ps.count_observations("", "obs-1", db_path=db) == 0
        assert ps.count_observations(A, "", db_path=db) == 0

    def test_observation_validates_closed_sets_and_required_fields(self, db):
        with pytest.raises(ValueError):
            ps.record_observation(A, "obs-1", "not-a-signal", "tool", "s", "e", db_path=db)
        with pytest.raises(ValueError):
            ps.record_observation(A, "obs-1", "correction", "planet", "s", "e", db_path=db)
        with pytest.raises(ValueError):
            ps.record_observation(A, " ", "correction", "tool", "s", "e", db_path=db)
        with pytest.raises(ValueError):
            ps.record_observation(A, "obs-1", "correction", "tool", "", "e", db_path=db)
        with pytest.raises(ValueError):
            ps.record_observation(A, "obs-1", "correction", "tool", "s", "", db_path=db)


# ═══════════════════════════════════════════════════════════════
# 提案 · Proposals
# ═══════════════════════════════════════════════════════════════


class TestCreateProposal:

    def test_create_proposal_persists_row_and_proposed_event(self, db):
        result = ps.create_proposal(
            A,
            **_kwargs(
                evidence=[{"kind": "command", "ref": "deploy --dry-run", "result": "contradicts"}],
                target_refs=["check:scripts/deploy.sh::preflight"],
                versions={"framework": ">=0.8.0"},
                recheck_condition={"type": ["before_apply"]},
                rationale="版本查询通过但首单失败",
                value={"reuse": 0.8},
                value_score=0.72,
                requires_approval=True,
                requested_scope="project",
                project_id="proj-1",
            ),
            db_path=db,
        )
        assert result.created is True
        assert result.suppressed is False
        assert result.status == "proposed"
        assert result.fingerprint
        assert result.supersedes_id is None

        proposal = ps.get_proposal(A, result.proposal_id, db_path=db)
        assert proposal is not None
        assert proposal["profile_id"] == A
        assert proposal["status"] == "proposed"
        assert proposal["project_id"] == "proj-1"
        assert proposal["source"] == "learning_review"
        assert proposal["claim_kind"] == "behavioral"
        assert proposal["verification"] == "verified"
        assert proposal["destination"] == "check"
        assert proposal["action"] == "create"
        assert proposal["requires_approval"] is True
        assert proposal["requested_scope"] == "project"
        assert proposal["value_score"] == pytest.approx(0.72)
        assert proposal["evidence"] == [
            {"kind": "command", "ref": "deploy --dry-run", "result": "contradicts"}
        ]
        assert proposal["target_refs"] == ["check:scripts/deploy.sh::preflight"]
        assert proposal["versions"] == {"framework": ">=0.8.0"}
        assert proposal["recheck_condition"] == {"type": ["before_apply"]}
        assert proposal["value"] == {"reuse": 0.8}
        assert proposal["decided_at"] is None

        events = ps.list_events(A, result.proposal_id, db_path=db)
        assert [e["event_type"] for e in events] == ["proposed"]
        assert events[0]["payload"]["fingerprint"] == result.fingerprint
        assert events[0]["payload"]["supersedes_id"] is None

    def test_fingerprint_is_claim_plus_evidence(self, db):
        first = ps.create_proposal(A, **_kwargs(evidence_digest="ev-1"), db_path=db)
        other_evidence = ps.create_proposal(
            A, **_kwargs(evidence_digest="ev-2"), db_path=db
        )
        other_claim = ps.create_proposal(
            A,
            **_kwargs(claim_fingerprint="claim-other", evidence_digest="ev-1"),
            db_path=db,
        )
        fingerprints = {
            first.fingerprint, other_evidence.fingerprint, other_claim.fingerprint
        }
        assert len(fingerprints) == 3
        assert first.created and other_evidence.created and other_claim.created

    def test_same_fingerprint_is_suppressed_without_new_row(self, db):
        quote = "部署前应先跑一组最小代表操作"
        first = ps.create_proposal(A, **_kwargs(claim_text=quote), db_path=db)
        again = ps.create_proposal(
            A,
            **_kwargs(claim_text=f"  {quote}  "),
            db_path=db,
            actor="reflector",
        )
        assert first.created is True
        assert again.created is False
        assert again.suppressed is True
        assert again.proposal_id == first.proposal_id
        assert again.fingerprint == first.fingerprint

        rows = ps.list_proposals(A, db_path=db)
        assert [r["id"] for r in rows] == [first.proposal_id]

        events = ps.list_events(A, first.proposal_id, db_path=db)
        assert [e["event_type"] for e in events] == ["proposed", "suppressed"]
        assert events[1]["actor"] == "reflector"
        assert events[1]["payload"]["fingerprint"] == first.fingerprint
        assert events[1]["payload"]["existing_status"] == "proposed"

    def test_closed_sets_are_enforced(self, db):
        for field, bad in (
            ("source", "guess"),
            ("signal_kind", "vibes"),
            ("claim_kind", "guess"),
            ("verification", "probably"),
            ("destination", "wiki"),
            ("action", "delete"),
            ("requested_scope", "global"),
        ):
            with pytest.raises(ValueError):
                ps.create_proposal(A, **_kwargs(**{field: bad}), db_path=db)
        with pytest.raises(ValueError):
            ps.create_proposal(A, **_kwargs(claim_text="   "), db_path=db)

    def test_bounded_fields_are_truncated(self, db):
        result = ps.create_proposal(
            A,
            **_kwargs(
                claim_text="字" * 500,
                expected_change="改" * 800,
                rationale="因" * 800,
                proposed_change="议" * 800,
            ),
            db_path=db,
        )
        proposal = ps.get_proposal(A, result.proposal_id, db_path=db)
        assert len(proposal["claim_text"]) == ps.LIMIT_CLAIM_TEXT == 300
        assert len(proposal["expected_change"]) == ps.LIMIT_EXPECTED_CHANGE
        assert len(proposal["rationale"]) == ps.LIMIT_RATIONALE
        assert len(proposal["proposed_change"]) == ps.LIMIT_PROPOSED_CHANGE

    def test_derived_claim_fingerprint_and_evidence_digest(self, db):
        # 不给 claim_fingerprint / evidence_digest ⇒ 由 claim / evidence 列表导出
        result = ps.create_proposal(
            A,
            source="owner",
            signal_kind="correction",
            claim_kind="preference",
            claim_text="记住：先用本地工具",
            verification="intent",
            destination="memory",
            action="create",
            evidence=[{"kind": "conversation", "ref": "session_digest:abc", "result": "supports"}],
            db_path=db,
        )
        proposal = ps.get_proposal(A, result.proposal_id, db_path=db)
        assert proposal["claim_fingerprint"] == ps.claim_fingerprint_of(
            "preference", "记住：先用本地工具"
        )
        assert proposal["evidence_digest"] == ps.evidence_digest_of(
            [{"kind": "conversation", "ref": "session_digest:abc", "result": "supports"}]
        )
        assert proposal["fingerprint"] == ps.proposal_fingerprint_of(
            proposal["claim_fingerprint"], proposal["evidence_digest"]
        )
        # 同 (claim, evidence) 再次提交 ⇒ 抑制
        again = ps.create_proposal(
            A,
            source="owner",
            signal_kind="correction",
            claim_kind="preference",
            claim_text="记住：先用本地工具",
            verification="intent",
            destination="memory",
            action="create",
            evidence=[{"kind": "conversation", "ref": "session_digest:abc", "result": "supports"}],
            db_path=db,
        )
        assert again.suppressed is True
        assert again.proposal_id == result.proposal_id


class TestSuppressionAndReopen:

    def test_same_evidence_is_suppressed(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        look = ps.suppression_lookup(A, "claim-deploy-min-op", "ev-1", db_path=db)
        assert look["suppressed"] is True
        assert look["proposal_id"] == created.proposal_id
        assert look["status"] == "proposed"
        assert look["supersedes_id"] is None
        assert look["reason"] == "same_evidence"
        assert look["fingerprint"] == created.fingerprint

    def test_new_evidence_reopens_with_supersedes_chain(self, db):
        first = ps.create_proposal(A, **_kwargs(evidence_digest="ev-1"), db_path=db)
        assert first.created is True

        look = ps.suppression_lookup(A, "claim-deploy-min-op", "ev-2", db_path=db)
        assert look["suppressed"] is False
        assert look["proposal_id"] is None
        assert look["supersedes_id"] == first.proposal_id
        assert look["prior_proposal_id"] == first.proposal_id
        assert look["reason"] == "new_evidence"
        assert look["fingerprint"] != first.fingerprint

        reopened = ps.create_proposal(A, **_kwargs(evidence_digest="ev-2"), db_path=db)
        assert reopened.created is True
        assert reopened.suppressed is False
        assert reopened.supersedes_id == first.proposal_id
        assert reopened.proposal_id != first.proposal_id

        old = ps.get_proposal(A, first.proposal_id, db_path=db)
        new = ps.get_proposal(A, reopened.proposal_id, db_path=db)
        assert old is not None and new is not None
        assert old["status"] == "proposed"  # 旧行原样保留，不物理删除
        assert old["evidence_digest"] == "ev-1"
        assert new["supersedes_id"] == first.proposal_id
        assert new["evidence_digest"] == "ev-2"

        events = ps.list_events(A, reopened.proposal_id, db_path=db)
        assert [e["event_type"] for e in events] == ["proposed"]
        assert events[0]["payload"]["supersedes_id"] == first.proposal_id

        # 第三条：同主张再换一份证据 ⇒ 挂到最近一条（链式 supersedes）
        third = ps.create_proposal(A, **_kwargs(evidence_digest="ev-3"), db_path=db)
        assert third.supersedes_id == reopened.proposal_id
        # 同证据 ev-2 再提一次 ⇒ 抑制，不新建
        suppressed = ps.create_proposal(A, **_kwargs(evidence_digest="ev-2"), db_path=db)
        assert suppressed.suppressed is True
        assert suppressed.proposal_id == reopened.proposal_id

    def test_suppression_lookup_fail_closed_on_empty_inputs(self, db):
        for pid, cf, ev in (("", "claim-x", "ev-1"), (A, "", "ev-1"), (A, "claim-x", "")):
            look = ps.suppression_lookup(pid, cf, ev, db_path=db)
            assert look["suppressed"] is False
            assert look["reason"] == "no_profile"
            assert look["proposal_id"] is None

    def test_no_prior_proposal_reason(self, db):
        look = ps.suppression_lookup(A, "claim-unknown", "ev-1", db_path=db)
        assert look["suppressed"] is False
        assert look["supersedes_id"] is None
        assert look["reason"] == "no_prior"


class TestProfileScope:

    def test_empty_profile_rejected_on_writes(self, db):
        with pytest.raises(ProfileScopeError):
            ps.create_proposal("", **_kwargs(), db_path=db)
        with pytest.raises(ProfileScopeError):
            ps.create_proposal(None, **_kwargs(), db_path=db)
        with pytest.raises(ProfileScopeError):
            ps.decide("", 1, "accept", db_path=db)
        with pytest.raises(ProfileScopeError):
            ps.append_event("   ", 1, "applied", db_path=db)

    def test_empty_profile_reads_return_empty(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        assert ps.get_proposal("", created.proposal_id, db_path=db) is None
        assert ps.list_proposals("", db_path=db) == []
        assert ps.list_events("", db_path=db) == []
        assert ps.count_observations("", "obs-x", db_path=db) == 0

    def test_other_profile_cannot_read_or_mutate(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        assert ps.get_proposal(B, created.proposal_id, db_path=db) is None
        assert ps.list_proposals(B, db_path=db) == []
        assert ps.list_events(B, created.proposal_id, db_path=db) == []
        with pytest.raises(LookupError):
            ps.decide(B, created.proposal_id, "reject", db_path=db)
        with pytest.raises(LookupError):
            ps.append_event(B, created.proposal_id, "applied", db_path=db)
        assert ps.suppression_lookup(B, "claim-deploy-min-op", "ev-1", db_path=db)[
            "suppressed"
        ] is False
        # A 的行没被 B 的尝试改过
        proposal = ps.get_proposal(A, created.proposal_id, db_path=db)
        assert proposal["status"] == "proposed"
        assert [e["event_type"] for e in ps.list_events(A, created.proposal_id, db_path=db)] == [
            "proposed"
        ]

    def test_same_fingerprint_in_other_profile_is_a_separate_proposal(self, db):
        a_row = ps.create_proposal(A, **_kwargs(), db_path=db)
        b_row = ps.create_proposal(B, **_kwargs(), db_path=db)
        assert b_row.created is True
        assert b_row.suppressed is False
        assert b_row.proposal_id != a_row.proposal_id


class TestDecideAndEvents:

    def test_decide_accept_records_status_and_event(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        updated = ps.decide(
            A, created.proposal_id, "accept",
            note="先加一条 preflight", actor="owner-1", decided_at=500.0, db_path=db,
        )
        assert updated["status"] == "accepted"
        assert updated["decided_at"] == 500.0
        assert updated["decided_by"] == "owner-1"
        assert updated["decision_note"] == "先加一条 preflight"
        assert updated["updated_at"] == 500.0
        # 只记决定，不碰 claim_text 原件
        assert updated["claim_text"] == _kwargs()["claim_text"]

        events = ps.list_events(A, created.proposal_id, db_path=db)
        assert [e["event_type"] for e in events] == ["proposed", "accepted"]
        assert events[1]["payload"]["decision"] == "accept"
        assert events[1]["payload"]["previous_status"] == "proposed"
        assert events[1]["payload"]["note"] == "先加一条 preflight"

    def test_decide_edit_keeps_claim_text_and_records_digest(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        updated = ps.decide(
            A, created.proposal_id, "edit",
            note="改了措辞", actor="owner-1",
            edited_digest="digest-edited-1", decided_at=600.0, db_path=db,
        )
        assert updated["status"] == "edited"
        assert updated["claim_text"] == _kwargs()["claim_text"]
        events = ps.list_events(A, created.proposal_id, db_path=db)
        assert events[-1]["event_type"] == "edited"
        assert events[-1]["payload"]["edited_digest"] == "digest-edited-1"

    @pytest.mark.parametrize(
        ("decision", "status"),
        [
            ("reject", "rejected"),
            ("defer", "deferred"),
            ("accept", "accepted"),
            ("edit", "edited"),
        ],
    )
    def test_decision_aliases_map_to_statuses(self, db, decision, status):
        created = ps.create_proposal(
            A, **_kwargs(claim_fingerprint=f"claim-{decision}"), db_path=db
        )
        updated = ps.decide(A, created.proposal_id, decision, db_path=db)
        assert updated["status"] == status

    def test_decide_rejects_invalid_decision_and_missing_proposal(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        with pytest.raises(ValueError):
            ps.decide(A, created.proposal_id, "maybe", db_path=db)
        with pytest.raises(LookupError):
            ps.decide(A, 999999, "accept", db_path=db)

    def test_list_proposals_filters_by_status_and_orders_by_update(self, db):
        first = ps.create_proposal(
            A, **_kwargs(claim_fingerprint="claim-1"), created_at=100.0, db_path=db
        )
        second = ps.create_proposal(
            A, **_kwargs(claim_fingerprint="claim-2"), created_at=200.0, db_path=db
        )
        ps.decide(A, first.proposal_id, "reject", decided_at=300.0, db_path=db)

        rejected = ps.list_proposals(A, status="rejected", db_path=db)
        assert [r["id"] for r in rejected] == [first.proposal_id]

        everything = ps.list_proposals(A, db_path=db)
        assert [r["id"] for r in everything] == [first.proposal_id, second.proposal_id]
        assert ps.list_proposals(A, limit=1, db_path=db)[0]["id"] == first.proposal_id
        with pytest.raises(ValueError):
            ps.list_proposals(A, status="archived", db_path=db)

    def test_append_event_and_closed_set(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        event_id = ps.append_event(
            A, created.proposal_id, "applied",
            actor="owner-1", payload={"note": "已加 preflight"}, created_at=700.0, db_path=db,
        )
        assert event_id > 0
        events = ps.list_events(A, created.proposal_id, db_path=db)
        assert [e["event_type"] for e in events] == ["proposed", "applied"]
        assert events[-1]["payload"] == {"note": "已加 preflight"}
        assert events[-1]["actor"] == "owner-1"

        with pytest.raises(ValueError):
            ps.append_event(A, created.proposal_id, "deleted", db_path=db)
        with pytest.raises(LookupError):
            ps.append_event(A, 999999, "applied", db_path=db)

    def test_events_are_append_only(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        before = ps.list_events(A, created.proposal_id, db_path=db)
        assert [e["event_type"] for e in before] == ["proposed"]

        conn = sqlite3.connect(db)
        try:
            with pytest.raises(sqlite3.DatabaseError) as upd:
                conn.execute(
                    "UPDATE learning_proposal_events SET event_type = 'tampered'"
                    " WHERE proposal_id = ?",
                    (created.proposal_id,),
                )
            assert "append-only" in str(upd.value)
            conn.rollback()
            with pytest.raises(sqlite3.DatabaseError) as dele:
                conn.execute(
                    "DELETE FROM learning_proposal_events WHERE proposal_id = ?",
                    (created.proposal_id,),
                )
            assert "append-only" in str(dele.value)
            conn.rollback()
        finally:
            conn.close()

        after = ps.list_events(A, created.proposal_id, db_path=db)
        assert [e["event_type"] for e in after] == ["proposed"]
        # 追加仍然可用（只增不改）
        ps.append_event(A, created.proposal_id, "compared", db_path=db)
        assert [e["event_type"] for e in ps.list_events(
            A, created.proposal_id, db_path=db
        )] == ["proposed", "compared"]

    def test_events_and_proposals_survive_schema_reensure(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        ps.decide(A, created.proposal_id, "accept", db_path=db)
        ps.ensure_schema(db)
        proposal = ps.get_proposal(A, created.proposal_id, db_path=db)
        assert proposal is not None and proposal["status"] == "accepted"
        assert [e["event_type"] for e in ps.list_events(
            A, created.proposal_id, db_path=db
        )] == ["proposed", "accepted"]


# ═══════════════════════════════════════════════════════════════
# 老库自愈 · Legacy memory.db self-heal
# ═══════════════════════════════════════════════════════════════


class TestLegacyMemoryDb:

    def test_ensure_schema_creates_tables_on_ledgered_old_memory_db(self, tmp_path, monkeypatch):
        db_path = str(tmp_path / "memory.db")
        flow_path = str(tmp_path / "flow.db")
        monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", flow_path)

        # 一个「已经首启过」的老 memory.db：迁移账本停在载体基线
        bootstrap_memory_db(db_path)
        conn = sqlite3.connect(db_path)
        try:
            versions_before = [
                row[0] for row in conn.execute("SELECT version FROM schema_version ORDER BY version")
            ]
            tables_before = {
                str(row[0])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
        finally:
            conn.close()
        assert versions_before == list(range(1, MEMORY_SCHEMA_MAX + 1))
        assert not (NEW_TABLES & tables_before)

        ps.ensure_schema(db_path)

        conn = sqlite3.connect(db_path)
        try:
            versions_after = [
                row[0] for row in conn.execute("SELECT version FROM schema_version ORDER BY version")
            ]
            tables_after = {
                str(row[0])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            triggers_after = {
                str(row[0])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
            }
        finally:
            conn.close()

        assert versions_after == versions_before == list(range(1, MEMORY_SCHEMA_MAX + 1))
        assert max(versions_after) == MEMORY_SCHEMA_MAX
        assert NEW_TABLES <= tables_after
        assert tables_after - tables_before == NEW_TABLES  # 只新增这三张表，不连带别的
        assert {
            "trg_learning_proposal_events_no_update",
            "trg_learning_proposal_events_no_delete",
        } <= triggers_after
        assert not (tmp_path / "flow.db").exists()  # 不碰 flow.db

        # 老库上照常可用
        created = ps.create_proposal(A, **_kwargs(), db_path=db_path)
        assert created.created is True
        assert ps.get_proposal(A, created.proposal_id, db_path=db_path) is not None

    def test_ensure_schema_on_fresh_db_creates_no_migration_ledger(self, tmp_path):
        db_path = str(tmp_path / "fresh.db")
        ps.ensure_schema(db_path)
        tables = _tables(db_path)
        assert NEW_TABLES <= tables
        assert "schema_version" not in tables
        assert "learning_signals" not in tables
        # 幂等：再建一次不出错、不丢数据
        created = ps.create_proposal(A, **_kwargs(), db_path=db_path)
        ps.ensure_schema(db_path)
        assert ps.get_proposal(A, created.proposal_id, db_path=db_path) is not None
