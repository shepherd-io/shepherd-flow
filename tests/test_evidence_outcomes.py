"""结果追踪、复查与抑制 · Outcome tracking, recheck and suppression (#134 · M4).

覆盖 ``docs/design/learning-review-evidence.md`` §8.3 / §9.2 / §十一 M4 全部验收点：

  - ``applied`` / ``outcome_recorded`` / ``rechecked`` / ``expired`` 事件；
    ``retrieved`` / ``applied`` / ``outcome_recorded`` **三态分开记账**（互不混）
  - ``recheck_due`` 四条触发（``version_changed`` / ``content_changed`` / ``expires_at`` /
    ``before_apply``）；``recheck`` 结果 ``still_valid`` | ``stale`` | ``superseded``
  - ``provisional`` 只 TTL 到期、没有新证据 ⇒ ``expired``；有新提案挂 ``supersedes_id``
    ⇒ ``superseded``（旧行保留，替代链可查）
  - 被拒建议**同证据**不再入队 / 不再回注；**证据实质变化** ⇒ 重开并挂 ``supersedes_id``
  - 指标聚合：重复错误率 / 重复纠正率 / 一次通过率 / 审查负担 / 应用率；**只出计数 / 比例
    无原文**；**库存条数单列**、不进效果指标

Design: docs/design/learning-review-evidence.md
"""

from __future__ import annotations

import json

import pytest

from shepherd.learning import evidence_review as er
from shepherd.learning import proposal_store as ps
from shepherd.learning.profile_scope import ProfileScopeError

A = "agent-a"
B = "agent-b"
NOW = 1_800_000_000.0
DAY = 86400.0

RAW_CLAIM = "唯一可识别的原文 claim-xyz"
RAW_NOTE = "唯一可识别的原文 note-xyz"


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


def _events(profile, proposal_id, db):
    return ps.list_events(profile, proposal_id, db_path=db)


def _types(profile, proposal_id, db):
    return [event["event_type"] for event in _events(profile, proposal_id, db)]


def _condition(*items, ttl_days=30):
    return er.normalize_recheck_condition(
        list(items), now=NOW, ttl_days=ttl_days, required=True
    )


# ═══════════════════════════════════════════════════════════════
# 三态分开记账 · retrieved / applied / outcome_recorded
# ═══════════════════════════════════════════════════════════════


class TestTrackingStates:

    def test_closed_sets_include_tracking_events(self):
        assert "retrieved" in ps.EVENT_TYPES
        assert ps.TRACKING_EVENTS == ("retrieved", "applied", "outcome_recorded")
        assert ps.OUTCOME_VALUES == ("recurred", "not_recurred")
        for event_type in ps.TRACKING_EVENTS:
            assert event_type in ps.EVENT_TYPES

    def test_retrieved_applied_outcome_are_three_distinct_events(self, db):
        created = ps.create_proposal(A, **_kwargs(), created_at=100.0, db_path=db)

        retrieved_id = ps.mark_retrieved(
            A, created.proposal_id, channel="review_insight_inbox",
            note="inbox injected", retrieved_at=110.0, db_path=db,
        )
        applied_id = ps.mark_applied(
            A, created.proposal_id, actor="owner-1", target_ref="check:scripts/preflight.sh::min-op",
            note="preflight added", applied_at=120.0, db_path=db,
        )
        outcome_id = ps.record_outcome(
            A, created.proposal_id, "recurred", task_ref="task:42",
            note="failed again", created_at=130.0, db_path=db,
        )
        assert retrieved_id > 0 and applied_id > 0 and outcome_id > 0

        events = _events(A, created.proposal_id, db)
        assert [event["event_type"] for event in events] == [
            "proposed",
            "retrieved",
            "applied",
            "outcome_recorded",
        ]
        by_type = {event["event_type"]: event for event in events}
        assert by_type["retrieved"]["payload"]["channel"] == "review_insight_inbox"
        assert by_type["applied"]["actor"] == "owner-1"
        assert by_type["applied"]["payload"]["target_ref"] == (
            "check:scripts/preflight.sh::min-op"
        )
        assert by_type["outcome_recorded"]["payload"]["outcome"] == "recurred"
        assert by_type["outcome_recorded"]["payload"]["recurred"] is True
        assert by_type["outcome_recorded"]["payload"]["task_ref"] == "task:42"

    def test_outcome_alone_never_counts_as_applied(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        ps.record_outcome(A, created.proposal_id, "not_recurred", db_path=db)
        assert _types(A, created.proposal_id, db) == ["proposed", "outcome_recorded"]
        assert "applied" not in _types(A, created.proposal_id, db)
        assert "retrieved" not in _types(A, created.proposal_id, db)

    def test_tracking_does_not_change_status_or_assets(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        ps.mark_retrieved(A, created.proposal_id, db_path=db)
        ps.mark_applied(A, created.proposal_id, db_path=db)
        ps.record_outcome(A, created.proposal_id, "recurred", db_path=db)
        proposal = ps.get_proposal(A, created.proposal_id, db_path=db)
        assert proposal["status"] == "proposed"
        assert proposal["claim_text"] == _kwargs()["claim_text"]

    def test_retrieved_and_applied_are_recorded_once(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        first = ps.mark_retrieved(A, created.proposal_id, retrieved_at=10.0, db_path=db)
        second = ps.mark_retrieved(A, created.proposal_id, retrieved_at=20.0, db_path=db)
        assert first == second
        applied_first = ps.mark_applied(A, created.proposal_id, applied_at=30.0, db_path=db)
        applied_second = ps.mark_applied(A, created.proposal_id, applied_at=40.0, db_path=db)
        assert applied_first == applied_second
        assert _types(A, created.proposal_id, db) == ["proposed", "retrieved", "applied"]

    def test_outcome_can_record_both_verdicts_and_repeats(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        ps.record_outcome(A, created.proposal_id, "recurred", db_path=db)
        ps.record_outcome(A, created.proposal_id, recurred=False, db_path=db)
        ps.record_outcome(A, created.proposal_id, True, db_path=db)

        events = [event for event in _events(A, created.proposal_id, db) if event["event_type"] == "outcome_recorded"]
        assert [event["payload"]["outcome"] for event in events] == [
            "recurred",
            "not_recurred",
            "recurred",
        ]
        assert [event["payload"]["recurred"] for event in events] == [True, False, True]

    def test_outcome_rejects_invalid_value(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        with pytest.raises(ValueError):
            ps.record_outcome(A, created.proposal_id, "maybe", db_path=db)
        with pytest.raises(ValueError):
            ps.record_outcome(A, created.proposal_id, db_path=db)

    def test_tracking_requires_profile_and_existing_proposal(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        with pytest.raises(ProfileScopeError):
            ps.mark_retrieved("", created.proposal_id, db_path=db)
        with pytest.raises(ProfileScopeError):
            ps.mark_applied("", created.proposal_id, db_path=db)
        with pytest.raises(ProfileScopeError):
            ps.record_outcome("", created.proposal_id, "recurred", db_path=db)
        with pytest.raises(LookupError):
            ps.mark_applied(A, 999999, db_path=db)
        with pytest.raises(LookupError):
            ps.record_outcome(A, 999999, "recurred", db_path=db)
        with pytest.raises(LookupError):
            ps.mark_retrieved(B, created.proposal_id, db_path=db)

    def test_cross_profile_tracking_is_refused(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        with pytest.raises(LookupError):
            ps.record_outcome(B, created.proposal_id, "recurred", db_path=db)
        assert _types(A, created.proposal_id, db) == ["proposed"]


# ═══════════════════════════════════════════════════════════════
# recheck_due：四条触发 · version / content / expires / before_apply
# ═══════════════════════════════════════════════════════════════


class TestVersionSatisfies:

    @pytest.mark.parametrize(
        ("version", "constraint", "expected"),
        [
            ("0.7.5", ">=0.7.0,<0.8.0", True),
            ("0.8.0", ">=0.7.0,<0.8.0", False),
            ("0.7.0", ">=0.7.0,<0.8.0", True),
            ("0.8.0", ">=0.8.0", True),
            ("0.8.0", "0.8.0", True),
            ("0.8.1", "0.8.0", False),
            ("0.8.3", "0.8.*", True),
            ("0.9.0", "0.8.*", False),
            ("0.8.1", "!=0.8.1", False),
            ("0.8.2", "!=0.8.1", True),
            ("1.2.3", "*", True),
            ("1.2.3", "", True),
            ("v0.8.0", ">=0.8.0", True),
            ("0.7.9", ">=0.7.0,<=0.8.0", True),
            ("0.8.0", ">0.8.0", False),
            # 解析不了的约束 ⇒ 保守 False（触发重验比漏检好）
            ("0.8.0", "not-a-constraint", False),
        ],
    )
    def test_version_constraint_matrix(self, version, constraint, expected):
        assert er.version_satisfies(version, constraint) is expected

    def test_empty_current_version_is_unsatisfied(self):
        assert er.version_satisfies("", ">=0.7.0") is False


class TestRecheckDue:

    def _version_proposal(self, **overrides):
        base = {
            "versions": {"framework": ">=0.7.0,<0.8.0", "tool": ">=1.0.0"},
            "recheck_condition": _condition({"type": "version_changed"}),
            "verification": "verified",
            "status": "proposed",
        }
        base.update(overrides)
        return base

    def test_version_changed_when_out_of_range(self):
        due = er.recheck_due(
            self._version_proposal(), now=NOW + 10,
            current_versions={"framework": "0.8.0", "tool": "1.2.0"},
        )
        assert due.due is True
        assert due.reasons == ("version_changed",)
        assert due.details["version_changed"][0]["slot"] == "framework"
        assert due.details["version_changed"][0]["current"] == "0.8.0"

    def test_version_within_range_is_not_due(self):
        due = er.recheck_due(
            self._version_proposal(), now=NOW + 10,
            current_versions={"framework": "0.7.5", "tool": "1.2.0"},
        )
        assert due.due is False
        assert due.reasons == ()

    def test_version_changed_not_due_without_applicable_versions_or_current(self):
        no_constraint = self._version_proposal(versions={})
        assert er.recheck_due(no_constraint, current_versions={"framework": "9.9.9"}).due is False
        no_current = self._version_proposal()
        assert er.recheck_due(no_current, current_versions={}).due is False

    def _content_proposal(self, *, digest="dig-a"):
        cond = _condition({"type": "content_changed", "path": "src/deploy.py", "digest": digest})
        return {
            "versions": {},
            "recheck_condition": cond,
            "verification": "verified",
            "status": "proposed",
        }

    def test_content_changed_on_digest_mismatch(self):
        due = er.recheck_due(
            self._content_proposal(), now=NOW + 10,
            current_digests={"src/deploy.py": "dig-b"},
        )
        assert due.due is True
        assert due.reasons == ("content_changed",)
        assert due.details["content_changed"][0]["expected"] == "dig-a"
        assert due.details["content_changed"][0]["current"] == "dig-b"

    def test_content_unchanged_is_not_due(self):
        due = er.recheck_due(
            self._content_proposal(), now=NOW + 10,
            current_digests={"src/deploy.py": "dig-a"},
        )
        assert due.due is False

    def test_content_changed_ignores_missing_digest_or_path(self):
        # 条件里没有 digest / 当前没给这个路径 ⇒ 判不了，不触发
        no_digest = {"recheck_condition": _condition({"type": "content_changed", "path": "src/a.py"})}
        assert er.recheck_due(no_digest, current_digests={"src/a.py": "x"}).due is False
        assert er.recheck_due(
            self._content_proposal(), current_digests={"src/other.py": "dig-b"}
        ).due is False

    def test_expires_at_due_only_at_or_after_deadline(self):
        proposal = {
            "recheck_condition": _condition({"type": "manual"}, ttl_days=7),
            "verification": "provisional",
        }
        expires_at = NOW + 7 * DAY
        before = er.recheck_due(proposal, now=expires_at - 1)
        assert before.due is False
        assert before.expires_at == expires_at
        at = er.recheck_due(proposal, now=expires_at)
        assert at.due is True and at.reasons == ("expires_at",)
        after = er.recheck_due(proposal, now=expires_at + 1)
        assert after.due is True and after.reasons == ("expires_at",)

    def test_before_apply_needs_flag_and_condition(self):
        with_cond = {
            "recheck_condition": _condition({"type": "before_apply"}),
            "verification": "verified",
        }
        assert er.recheck_due(with_cond, now=NOW + 10).due is False
        due = er.recheck_due(with_cond, now=NOW + 10, before_apply=True)
        assert due.due is True and due.reasons == ("before_apply",)

        without_cond = {
            "recheck_condition": _condition({"type": "manual"}),
            "verification": "verified",
        }
        assert er.recheck_due(without_cond, now=NOW + 10, before_apply=True).due is False

    def test_manual_condition_never_auto_triggers(self):
        proposal = {
            "recheck_condition": {"types": ["manual"], "conditions": [{"type": "manual"}]},
            "versions": {"framework": ">=9.0.0"},
            "verification": "provisional",
        }
        assert er.recheck_due(
            proposal, now=NOW, current_versions={"framework": "0.1.0"}, before_apply=True
        ).due is False

    def test_multiple_triggers_are_ordered_and_deduplicated(self):
        proposal = {
            "versions": {"framework": ">=0.7.0,<0.8.0"},
            "recheck_condition": _condition(
                {"type": "before_apply"},
                {"type": "content_changed", "path": "src/deploy.py", "digest": "dig-a"},
                {"type": "version_changed"},
                {"type": "version_changed"},
                ttl_days=1,
            ),
            "verification": "verified",
        }
        due = er.recheck_due(
            proposal,
            now=NOW + 2 * DAY,
            current_versions={"framework": "0.8.0"},
            current_digests={"src/deploy.py": "dig-b"},
            before_apply=True,
        )
        assert due.reasons == (
            "version_changed",
            "content_changed",
            "expires_at",
            "before_apply",
        )
        assert due.conditions.count("version_changed") == 2

    def test_empty_condition_is_not_due(self):
        assert er.recheck_due({}, now=NOW).due is False
        assert er.recheck_due({"recheck_condition": {}}, now=NOW).due is False

    def test_raw_condition_shapes_are_accepted(self):
        raw_list = {"recheck_condition": [{"type": "before_apply"}]}
        assert er.recheck_due(raw_list, before_apply=True).reasons == ("before_apply",)
        raw_str = {"recheck_condition": "before_apply"}
        assert er.recheck_due(raw_str, before_apply=True).reasons == ("before_apply",)


# ═══════════════════════════════════════════════════════════════
# recheck 结论：still_valid / stale / superseded
# ═══════════════════════════════════════════════════════════════


class TestRecheckVerdict:

    def _proposal(self, db, **overrides):
        kw = _kwargs(
            claim_fingerprint="claim-version-policy",
            evidence_digest="ev-1",
            versions={"framework": ">=0.7.0,<0.8.0"},
            recheck_condition=_condition(
                {"type": "version_changed"},
                {"type": "content_changed", "path": "src/deploy.py", "digest": "dig-a"},
                {"type": "before_apply"},
                ttl_days=30,
            ),
            created_at=NOW,
        )
        kw.update(overrides)
        return ps.create_proposal(A, **kw, db_path=db)

    def test_still_valid_records_rechecked_and_keeps_status(self, db):
        created = self._proposal(db, claim_fingerprint="claim-still")
        out = er.recheck(
            A, created.proposal_id, now=NOW + 10,
            current_versions={"framework": "0.7.5"},
            current_digests={"src/deploy.py": "dig-a"},
            db_path=db,
        )
        assert out["result"] == "still_valid"
        assert out["due"] is False
        assert out["reasons"] == []
        assert out["expired"] is False
        assert out["status"] == "proposed"
        events = _events(A, created.proposal_id, db)
        assert [event["event_type"] for event in events] == ["proposed", "rechecked"]
        assert events[-1]["payload"]["result"] == "still_valid"

    def test_version_change_makes_proposal_stale_without_expiring(self, db):
        created = self._proposal(db, claim_fingerprint="claim-stale-version")
        out = er.recheck(
            A, created.proposal_id, now=NOW + 10,
            current_versions={"framework": "0.8.0"},
            current_digests={"src/deploy.py": "dig-a"},
            db_path=db,
        )
        assert out["result"] == "stale"
        assert out["reasons"] == ["version_changed"]
        assert out["expired"] is False
        assert out["status"] == "proposed"
        events = _events(A, created.proposal_id, db)
        assert [event["event_type"] for event in events] == ["proposed", "rechecked"]
        assert events[-1]["payload"]["result"] == "stale"
        assert events[-1]["payload"]["reasons"] == ["version_changed"]

    def test_content_change_makes_proposal_stale(self, db):
        created = self._proposal(db, claim_fingerprint="claim-stale-content")
        out = er.recheck(
            A, created.proposal_id, now=NOW + 10,
            current_versions={"framework": "0.7.5"},
            current_digests={"src/deploy.py": "dig-b"},
            db_path=db,
        )
        assert out["result"] == "stale"
        assert out["reasons"] == ["content_changed"]
        assert out["expired"] is False

    def test_before_apply_recheck_makes_proposal_stale(self, db):
        created = self._proposal(db, claim_fingerprint="claim-before-apply")
        out = er.recheck(
            A, created.proposal_id, now=NOW + 10,
            current_versions={"framework": "0.7.5"},
            current_digests={"src/deploy.py": "dig-a"},
            before_apply=True,
            db_path=db,
        )
        assert out["result"] == "stale"
        assert out["reasons"] == ["before_apply"]
        assert out["expired"] is False

    def test_provisional_ttl_expiry_marks_expired(self, db):
        created = ps.create_proposal(
            A,
            **_kwargs(
                claim_fingerprint="claim-provisional-expiry",
                evidence_digest="ev-prov",
                verification="provisional",
                recheck_condition=_condition({"type": "manual"}, ttl_days=30),
                created_at=NOW,
            ),
            db_path=db,
        )
        expires_at = NOW + 30 * DAY
        out = er.recheck(A, created.proposal_id, now=expires_at + 1, db_path=db)
        assert out["result"] == "stale"
        assert out["reasons"] == ["expires_at"]
        assert out["expired"] is True
        assert out["status"] == "expired"

        events = _events(A, created.proposal_id, db)
        assert [event["event_type"] for event in events] == [
            "proposed",
            "rechecked",
            "expired",
        ]
        expired_event = events[-1]
        assert expired_event["payload"]["reason"] == "expires_at"
        assert expired_event["payload"]["previous_status"] == "proposed"

        row = ps.get_proposal(A, created.proposal_id, db_path=db)
        assert row["status"] == "expired"

        # 已 expired ⇒ 再复查不会重复写 expired 事件
        again = er.recheck(A, created.proposal_id, now=expires_at + 2, db_path=db)
        assert again["result"] == "stale"
        assert again["status"] == "expired"
        assert [event["event_type"] for event in _events(A, created.proposal_id, db)] == [
            "proposed",
            "rechecked",
            "expired",
            "rechecked",
        ]

    def test_verified_ttl_expiry_is_stale_but_not_expired(self, db):
        created = ps.create_proposal(
            A,
            **_kwargs(
                claim_fingerprint="claim-verified-expiry",
                evidence_digest="ev-verified",
                verification="verified",
                recheck_condition=_condition({"type": "manual"}, ttl_days=30),
                created_at=NOW,
            ),
            db_path=db,
        )
        out = er.recheck(A, created.proposal_id, now=NOW + 31 * DAY, db_path=db)
        assert out["result"] == "stale"
        assert out["reasons"] == ["expires_at"]
        assert out["expired"] is False
        assert out["status"] == "proposed"
        assert [event["event_type"] for event in _events(A, created.proposal_id, db)] == [
            "proposed",
            "rechecked",
        ]

    def test_provisional_with_content_change_stays_stale_not_expired(self, db):
        created = ps.create_proposal(
            A,
            **_kwargs(
                claim_fingerprint="claim-prov-content",
                evidence_digest="ev-prov-content",
                verification="provisional",
                recheck_condition=_condition(
                    {"type": "content_changed", "path": "src/a.py", "digest": "dig-a"},
                    ttl_days=30,
                ),
                created_at=NOW,
            ),
            db_path=db,
        )
        out = er.recheck(
            A, created.proposal_id, now=NOW + 31 * DAY,
            current_digests={"src/a.py": "dig-b"},
            db_path=db,
        )
        assert out["result"] == "stale"
        assert out["reasons"] == ["content_changed", "expires_at"]
        assert out["expired"] is False
        assert out["status"] == "proposed"

    def test_recheck_reports_superseded_when_newer_proposal_points_at_it(self, db):
        old = ps.create_proposal(
            A,
            **_kwargs(
                claim_fingerprint="claim-supersede-chain",
                evidence_digest="ev-1",
                created_at=NOW,
            ),
            db_path=db,
        )
        new = ps.create_proposal(
            A,
            **_kwargs(
                claim_fingerprint="claim-supersede-chain",
                evidence_digest="ev-2",
                created_at=NOW + 100,
            ),
            db_path=db,
        )
        assert new.created is True and new.supersedes_id == old.proposal_id

        out = er.recheck(A, old.proposal_id, now=NOW + 200, db_path=db)
        assert out["result"] == "superseded"
        assert out["due"] is False
        assert out["expired"] is False
        assert out["superseded_by"] == new.proposal_id
        assert out["status"] == "superseded"

        assert [event["event_type"] for event in _events(A, old.proposal_id, db)] == [
            "proposed",
            "rechecked",
            "superseded",
        ]
        superseded_event = _events(A, old.proposal_id, db)[-1]
        assert superseded_event["payload"]["superseded_by"] == new.proposal_id
        assert superseded_event["payload"]["previous_status"] == "proposed"

        # 旧行保留、新行照旧；替代链可查
        assert ps.get_proposal(A, old.proposal_id, db_path=db)["status"] == "superseded"
        assert ps.get_proposal(A, new.proposal_id, db_path=db)["status"] == "proposed"
        assert ps.supersede_chain(A, old.proposal_id, db_path=db) == [
            old.proposal_id,
            new.proposal_id,
        ]
        assert ps.supersede_chain(A, new.proposal_id, db_path=db) == [
            old.proposal_id,
            new.proposal_id,
        ]

    def test_recheck_on_latest_link_of_chain_is_still_valid(self, db):
        first = ps.create_proposal(
            A, **_kwargs(claim_fingerprint="claim-chain2", evidence_digest="ev-1"), db_path=db
        )
        second = ps.create_proposal(
            A, **_kwargs(claim_fingerprint="claim-chain2", evidence_digest="ev-2"), db_path=db
        )
        third = ps.create_proposal(
            A, **_kwargs(claim_fingerprint="claim-chain2", evidence_digest="ev-3"), db_path=db
        )
        assert second.supersedes_id == first.proposal_id
        assert third.supersedes_id == second.proposal_id
        assert ps.supersede_chain(A, second.proposal_id, db_path=db) == [
            first.proposal_id,
            second.proposal_id,
            third.proposal_id,
        ]

        # 中间那条被第三条取代
        mid = er.recheck(A, second.proposal_id, now=NOW, db_path=db)
        assert mid["result"] == "superseded"
        assert mid["superseded_by"] == third.proposal_id
        # 最新那条没人指向它 ⇒ 不是 superseded
        latest = er.recheck(A, third.proposal_id, now=NOW, db_path=db)
        assert latest["result"] == "still_valid"
        assert latest["superseded_by"] is None

    def test_recheck_fails_closed_on_empty_profile_and_missing_proposal(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        with pytest.raises(ProfileScopeError):
            er.recheck("", created.proposal_id, db_path=db)
        with pytest.raises(LookupError):
            er.recheck(A, 999999, db_path=db)
        with pytest.raises(LookupError):
            er.recheck(B, created.proposal_id, db_path=db)

    def test_evaluate_recheck_is_pure_and_closed_set(self, db):
        proposal = {
            "status": "proposed",
            "verification": "verified",
            "versions": {"framework": ">=0.7.0,<0.8.0"},
            "recheck_condition": _condition({"type": "version_changed"}, ttl_days=30),
        }
        assert er.evaluate_recheck(proposal, now=NOW + 1).result == "still_valid"
        stale = er.evaluate_recheck(
            proposal, now=NOW + 1, current_versions={"framework": "0.8.0"}
        )
        assert stale.result == "stale"
        assert stale.to_dict()["result"] == "stale"
        superseded = er.evaluate_recheck(proposal, superseded_by=7, now=NOW + 1)
        assert superseded.result == "superseded"
        for outcome in (stale, superseded, er.evaluate_recheck(proposal, now=NOW + 1)):
            assert outcome.result in er.RECHECK_RESULTS

    def test_expire_proposal_helper_is_idempotent_and_profile_scoped(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        with pytest.raises(ProfileScopeError):
            ps.expire_proposal("", created.proposal_id, db_path=db)
        with pytest.raises(LookupError):
            ps.expire_proposal(B, created.proposal_id, db_path=db)
        expired = ps.expire_proposal(A, created.proposal_id, reason="expires_at", db_path=db)
        assert expired["status"] == "expired"
        again = ps.expire_proposal(A, created.proposal_id, reason="expires_at", db_path=db)
        assert again["status"] == "expired"
        assert _types(A, created.proposal_id, db) == ["proposed", "expired"]

    def test_mark_superseded_helper_and_lookup(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        with pytest.raises(LookupError):
            ps.mark_superseded(B, created.proposal_id, superseded_by=2, db_path=db)
        updated = ps.mark_superseded(
            A, created.proposal_id, superseded_by=99, note="replaced", db_path=db
        )
        assert updated["status"] == "superseded"
        again = ps.mark_superseded(A, created.proposal_id, superseded_by=100, db_path=db)
        assert again["status"] == "superseded"
        events = _events(A, created.proposal_id, db)
        assert [event["event_type"] for event in events] == ["proposed", "superseded"]
        assert events[-1]["payload"]["superseded_by"] == 99


# ═══════════════════════════════════════════════════════════════
# 抑制：rejected 同证据不重提 / 证据变化重开 / supersede 链
# ═══════════════════════════════════════════════════════════════


class TestSuppressionAfterRejection:

    def test_same_evidence_after_rejection_is_suppressed(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        ps.decide(A, created.proposal_id, "reject", note="不需要", db_path=db)

        look = ps.suppression_lookup(A, "claim-deploy-min-op", "ev-1", db_path=db)
        assert look["suppressed"] is True
        assert look["rejected"] is True
        assert look["allowed"] is False
        assert look["status"] == "rejected"
        assert look["prior_status"] == "rejected"
        assert ps.is_suppressed(A, "claim-deploy-min-op", "ev-1", db_path=db) is True

        again = ps.create_proposal(A, **_kwargs(), db_path=db)
        assert again.created is False
        assert again.suppressed is True
        assert again.proposal_id == created.proposal_id
        assert again.status == "rejected"
        assert _types(A, created.proposal_id, db) == ["proposed", "rejected", "suppressed"]

    def test_evidence_change_reopens_after_rejection(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        ps.decide(A, created.proposal_id, "reject", db_path=db)

        look = ps.suppression_lookup(A, "claim-deploy-min-op", "ev-2", db_path=db)
        assert look["suppressed"] is False
        assert look["rejected"] is True  # 上一次决定是 rejected
        assert look["allowed"] is True
        assert look["reason"] == "new_evidence"
        assert look["supersedes_id"] == created.proposal_id
        assert ps.is_suppressed(A, "claim-deploy-min-op", "ev-2", db_path=db) is False

        reopened = ps.create_proposal(A, **_kwargs(evidence_digest="ev-2"), db_path=db)
        assert reopened.created is True
        assert reopened.suppressed is False
        assert reopened.supersedes_id == created.proposal_id

        # 新证据提案是 proposed，可挂到旧链上；旧行原样保留
        old = ps.get_proposal(A, created.proposal_id, db_path=db)
        assert old["status"] == "rejected"
        assert old["evidence_digest"] == "ev-1"
        assert ps.supersede_chain(A, created.proposal_id, db_path=db) == [
            created.proposal_id,
            reopened.proposal_id,
        ]

        # 旧提案复查 ⇒ superseded（新提案的 supersedes_id 指向它）
        out = er.recheck(A, created.proposal_id, now=NOW, db_path=db)
        assert out["result"] == "superseded"
        assert out["superseded_by"] == reopened.proposal_id

    def test_reported_guard_when_rejected_then_new_evidence_suppressed_again(self, db):
        first = ps.create_proposal(A, **_kwargs(evidence_digest="ev-1"), db_path=db)
        ps.decide(A, first.proposal_id, "reject", db_path=db)
        second = ps.create_proposal(A, **_kwargs(evidence_digest="ev-2"), db_path=db)
        assert second.created is True
        ps.decide(A, second.proposal_id, "reject", db_path=db)

        # 同一份新证据（ev-2）再次出现 ⇒ 抑制
        assert ps.is_suppressed(A, "claim-deploy-min-op", "ev-2", db_path=db) is True
        # 更新的一份证据（ev-3）⇒ 再重开
        assert ps.is_suppressed(A, "claim-deploy-min-op", "ev-3", db_path=db) is False
        third = ps.create_proposal(A, **_kwargs(evidence_digest="ev-3"), db_path=db)
        assert third.created is True
        assert third.supersedes_id == second.proposal_id
        assert ps.supersede_chain(A, first.proposal_id, db_path=db) == [
            first.proposal_id,
            second.proposal_id,
            third.proposal_id,
        ]

    def test_duplicate_fingerprint_write_appends_suppressed_event(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        dup = ps.create_proposal(A, **_kwargs(), db_path=db)
        assert dup.created is False
        assert dup.suppressed is True
        assert dup.proposal_id == created.proposal_id
        events = _events(A, created.proposal_id, db)
        assert [event["event_type"] for event in events] == ["proposed", "suppressed"]
        assert events[-1]["payload"]["existing_status"] == "proposed"

    def test_lookup_flags_for_unseen_claim_and_empty_profile(self, db):
        look = ps.suppression_lookup(A, "claim-brand-new", "ev-1", db_path=db)
        assert look["suppressed"] is False
        assert look["allowed"] is True
        assert look["rejected"] is False
        assert look["reason"] == "no_prior"
        assert ps.is_suppressed(A, "claim-brand-new", "ev-1", db_path=db) is False

        for pid, cf, ev in (("", "claim-x", "ev-1"), (A, "", "ev-1"), (A, "claim-x", "")):
            look = ps.suppression_lookup(pid, cf, ev, db_path=db)
            assert look["suppressed"] is False
            assert look["allowed"] is False
            assert look["reason"] == "no_profile"
        assert ps.is_suppressed("", "claim-x", "ev-1", db_path=db) is True

    def test_other_profile_cannot_see_or_reopen(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        ps.decide(A, created.proposal_id, "reject", db_path=db)
        look = ps.suppression_lookup(B, "claim-deploy-min-op", "ev-1", db_path=db)
        assert look["suppressed"] is False
        assert look["allowed"] is True
        assert look["reason"] == "no_prior"


# ═══════════════════════════════════════════════════════════════
# 指标聚合 · aggregate_metrics（只出计数 / 比例，库存单列）
# ═══════════════════════════════════════════════════════════════


class TestMetricsAggregation:

    def _seed(self, db):
        p1 = ps.create_proposal(
            A, **_kwargs(claim_fingerprint="m1", evidence_digest="ev-1", created_at=1000.0), db_path=db
        )
        p2 = ps.create_proposal(
            A, **_kwargs(claim_fingerprint="m2", evidence_digest="ev-1", created_at=1600.0), db_path=db
        )
        p3 = ps.create_proposal(
            A, **_kwargs(claim_fingerprint="m3", evidence_digest="ev-1", created_at=2000.0), db_path=db
        )
        ps.decide(A, p1.proposal_id, "accept", decided_at=1100.0, db_path=db)
        ps.decide(A, p2.proposal_id, "reject", decided_at=1700.0, db_path=db)
        ps.decide(A, p3.proposal_id, "defer", decided_at=2100.0, db_path=db)
        ps.mark_retrieved(A, p1.proposal_id, channel="inbox", retrieved_at=1050.0, db_path=db)
        ps.mark_retrieved(A, p2.proposal_id, channel="cli", retrieved_at=1650.0, db_path=db)
        ps.mark_applied(A, p1.proposal_id, target_ref="check:x::y", applied_at=1200.0, db_path=db)
        ps.record_outcome(A, p1.proposal_id, "recurred", created_at=1300.0, db_path=db)
        ps.record_outcome(A, p1.proposal_id, "not_recurred", created_at=1400.0, db_path=db)
        # 同指纹重复 ⇒ suppressed 事件（不新建行）
        ps.create_proposal(
            A, **_kwargs(claim_fingerprint="m2", evidence_digest="ev-1", created_at=2200.0), db_path=db
        )
        return p1, p2, p3

    def test_counts_and_ratios(self, db):
        self._seed(db)
        metrics = ps.aggregate_metrics(
            A,
            ticks=4,
            comparable_tasks=10,
            repeated_errors=2,
            repeated_corrections=1,
            first_pass_successes=7,
            inventory={"memories": 120, "skills": 8},
            db_path=db,
        )
        assert metrics["profile_id"] == A
        assert metrics["repeated_error_rate"] == pytest.approx(0.2)
        assert metrics["repeated_correction_rate"] == pytest.approx(0.1)
        assert metrics["first_pass_rate"] == pytest.approx(0.7)
        assert metrics["application_rate"] == pytest.approx(0.5)

        burden = metrics["review_burden"]
        assert burden["ticks"] == 4
        assert burden["proposals"] == 3
        assert burden["proposals_per_tick"] == pytest.approx(0.75)
        assert burden["decided"] == 3
        assert burden["accepted"] == 1
        assert burden["edited"] == 0
        assert burden["rejected"] == 1
        assert burden["deferred"] == 1
        assert burden["decision_ratio"]["accepted"] == pytest.approx(0.3333)
        assert burden["decision_ratio"]["edited"] == pytest.approx(0.0)
        assert burden["decision_ratio"]["rejected"] == pytest.approx(0.3333)
        assert burden["decision_ratio"]["deferred"] == pytest.approx(0.3333)
        assert burden["avg_decision_seconds"] == pytest.approx(100.0)
        assert burden["suppressed_events"] == 1

        application = metrics["application"]
        assert application["retrieved"] == 2
        assert application["applied"] == 1
        assert application["outcome_recorded"] == 1
        assert application["decided"] == 3
        assert application["total"] == 3
        assert application["application_rate"] == pytest.approx(0.5)

        assert metrics["outcomes"] == {"recurred": 1, "not_recurred": 1, "recorded": 2}

    def test_application_rate_distinguishes_retrieved_applied_and_outcome(self, db):
        created = ps.create_proposal(A, **_kwargs(), db_path=db)
        ps.mark_retrieved(A, created.proposal_id, retrieved_at=10.0, db_path=db)
        seen = ps.aggregate_metrics(A, ticks=1, db_path=db)
        assert seen["application"] == {
            "retrieved": 1,
            "applied": 0,
            "outcome_recorded": 0,
            "decided": 0,
            "total": 1,
            "application_rate": 0.0,
        }
        assert seen["application_rate"] == 0.0

        # 只记 outcome 不记 applied ⇒ 应用率仍为 0（三态不混）
        ps.record_outcome(A, created.proposal_id, "recurred", created_at=20.0, db_path=db)
        outcome_only = ps.aggregate_metrics(A, ticks=1, db_path=db)
        assert outcome_only["application"]["applied"] == 0
        assert outcome_only["application"]["outcome_recorded"] == 1
        assert outcome_only["application_rate"] == 0.0

        ps.mark_applied(A, created.proposal_id, applied_at=30.0, db_path=db)
        applied = ps.aggregate_metrics(A, ticks=1, db_path=db)
        assert applied["application"]["applied"] == 1
        assert applied["application_rate"] == pytest.approx(1.0)

    def test_empty_profile_returns_zero_structure(self, db):
        metrics = ps.aggregate_metrics("", ticks=3, comparable_tasks=10, repeated_errors=5, db_path=db)
        assert metrics["profile_id"] == ""
        assert metrics["repeated_error_rate"] == 0.0
        assert metrics["repeated_correction_rate"] == 0.0
        assert metrics["first_pass_rate"] == 0.0
        assert metrics["application_rate"] == 0.0
        assert metrics["review_burden"]["proposals"] == 0
        assert metrics["review_burden"]["proposals_per_tick"] == 0.0
        assert metrics["application"]["retrieved"] == 0
        assert metrics["application"]["total"] == 0
        assert metrics["outcomes"]["recorded"] == 0
        assert metrics["inventory"] == {}

    def test_window_filters_proposals_decisions_and_events(self, db):
        self._seed(db)
        metrics = ps.aggregate_metrics(A, since=1500.0, ticks=2, db_path=db)
        burden = metrics["review_burden"]
        # 窗口内新建的 p2(1600) / p3(2000)；决策落在窗口内的有 p2(1700) / p3(2100)
        assert burden["proposals"] == 2
        assert burden["proposals_per_tick"] == pytest.approx(1.0)
        assert burden["decided"] == 2
        assert burden["accepted"] == 0
        assert burden["rejected"] == 1
        assert burden["deferred"] == 1
        assert burden["suppressed_events"] == 1
        # 窗口内 retrieved 只有 p2（1650）；applied / outcome 都在窗口之前
        assert metrics["application"]["retrieved"] == 1
        assert metrics["application"]["applied"] == 0
        assert metrics["application"]["outcome_recorded"] == 0
        assert metrics["application_rate"] == 0.0
        assert metrics["outcomes"] == {"recurred": 0, "not_recurred": 0, "recorded": 0}
        assert metrics["window"] == {"since": 1500.0}

    def test_inventory_is_listed_separately_and_never_moves_effect_metrics(self, db):
        self._seed(db)

        def _effect(metrics):
            return {key: value for key, value in metrics.items() if key not in ("inventory",)}

        small = ps.aggregate_metrics(
            A, ticks=2, comparable_tasks=4, repeated_errors=1, repeated_corrections=1,
            first_pass_successes=2, inventory={"memories": 10, "skills": 2}, db_path=db,
        )
        large = ps.aggregate_metrics(
            A, ticks=2, comparable_tasks=4, repeated_errors=1, repeated_corrections=1,
            first_pass_successes=2, inventory={"memories": 9999, "skills": 777}, db_path=db,
        )
        assert _effect(small) == _effect(large)
        assert small["inventory"] == {"memories": 10, "skills": 2}
        assert large["inventory"] == {"memories": 9999, "skills": 777}
        # 库存不进任何效果口径
        assert small["repeated_error_rate"] == pytest.approx(0.25)
        assert small["repeated_correction_rate"] == pytest.approx(0.25)
        assert small["first_pass_rate"] == pytest.approx(0.5)

    def test_inventory_drops_non_numeric_values(self, db):
        metrics = ps.aggregate_metrics(
            A,
            ticks=1,
            inventory={"memories": 12, "skills": 3, "note": RAW_CLAIM, "flag": True, "weird": None},
            db_path=db,
        )
        assert metrics["inventory"] == {"memories": 12, "skills": 3}

    def test_metrics_output_contains_no_raw_text(self, db):
        created = ps.create_proposal(
            A,
            **_kwargs(claim_fingerprint="raw-1", claim_text=RAW_CLAIM, rationale=RAW_NOTE),
            db_path=db,
        )
        ps.decide(A, created.proposal_id, "accept", note=RAW_NOTE, db_path=db)
        ps.mark_retrieved(A, created.proposal_id, note=RAW_NOTE, db_path=db)
        ps.mark_applied(A, created.proposal_id, note=RAW_NOTE, db_path=db)
        ps.record_outcome(A, created.proposal_id, "recurred", note=RAW_NOTE, db_path=db)
        ps.create_proposal(
            A, **_kwargs(claim_fingerprint="raw-1", claim_text=RAW_CLAIM), db_path=db
        )
        metrics = ps.aggregate_metrics(A, ticks=2, inventory={"memories": 5}, db_path=db)
        blob = json.dumps(metrics, ensure_ascii=False)
        assert RAW_CLAIM not in blob
        assert RAW_NOTE not in blob
        # 没有直接把提案行/事件行整段塞进指标输出
        assert "claim_text" not in blob and "rationale" not in blob
        assert "payload" not in blob

    def test_zero_denominators_are_safe(self, db):
        ps.create_proposal(A, **_kwargs(), db_path=db)
        metrics = ps.aggregate_metrics(A, ticks=0, comparable_tasks=0, db_path=db)
        assert metrics["repeated_error_rate"] == 0.0
        assert metrics["repeated_correction_rate"] == 0.0
        assert metrics["first_pass_rate"] == 0.0
        assert metrics["application_rate"] == 0.0
        assert metrics["review_burden"]["proposals_per_tick"] == 0.0
        assert metrics["review_burden"]["avg_decision_seconds"] == 0.0

    def test_count_observations_and_metrics_stay_profile_scoped(self, db):
        ps.create_proposal(A, **_kwargs(), created_at=100.0, db_path=db)
        ps.create_proposal(B, **_kwargs(), created_at=100.0, db_path=db)
        metrics_a = ps.aggregate_metrics(A, ticks=1, db_path=db)
        metrics_b = ps.aggregate_metrics(B, ticks=1, db_path=db)
        assert metrics_a["review_burden"]["proposals"] == 1
        assert metrics_b["review_burden"]["proposals"] == 1
        assert ps.aggregate_metrics(A, ticks=1, db_path=db)["profile_id"] == A

    def test_decisions_counted_from_events_even_after_supersede(self, db):
        created = ps.create_proposal(A, **_kwargs(), created_at=100.0, db_path=db)
        ps.decide(A, created.proposal_id, "accept", decided_at=200.0, db_path=db)
        ps.mark_superseded(
            A, created.proposal_id, superseded_by=999, created_at=300.0, db_path=db
        )
        metrics = ps.aggregate_metrics(A, ticks=1, db_path=db)
        burden = metrics["review_burden"]
        # 提案状态后来变成 superseded，但那次接受仍然是一次已发生的审查决策
        assert burden["accepted"] == 1
        assert burden["decided"] == 1
        assert burden["decision_ratio"]["accepted"] == pytest.approx(1.0)
        assert burden["avg_decision_seconds"] == pytest.approx(100.0)
        assert ps.get_proposal(A, created.proposal_id, db_path=db)["status"] == "superseded"
