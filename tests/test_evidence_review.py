"""信号识别与主张验证 · Evidence signals and claim verification (#134 · M2).

覆盖 ``docs/design/learning-review-evidence.md`` §3–§5 / §十一 M2 的全部验收点：

  - 六类信号闭集、``observation_key`` 纯函数、门槛与安静复盘（未达门槛无提案）
  - claim 拆分（intent vs behavioral）、``evidence_ref`` 校验（kind 闭集 + authoritative
    + digest）、反例 / 版本 / ``recheck_condition`` 必填、``verification`` 四值推导
  - 价值五维评分 + 确定性检查优先 + ``provisional`` 不得排在 ``verified`` 之前
  - #134 验收 1：intent 与实现证据矛盾 ⇒ 保留意图 + 标差异，**不得升为现状事实**
  - #134 验收 2：只有 ``--version`` 不算 ``verified``；孤立高代价失败 ⇒ 出 ``check``
    建议；例行无教训任务 ⇒ 零提案（安静）
  - #134 验收 3：只有重复摘要、无权威证据 ⇒ ``provisional``，观测次数多也不升级

Design: docs/design/learning-review-evidence.md
"""

from __future__ import annotations

import pytest

from shepherd.learning import evidence_review as er
from shepherd.learning import evidence_signals as es
from shepherd.learning.profile_scope import ProfileScopeError
from shepherd.learning.skill_candidates import session_digest

A = "agent-a"
B = "agent-b"
NOW = 1_800_000_000.0


def _command_ref(**overrides):
    ref = {
        "kind": "command",
        "ref": "deploy --dry-run",
        "operation": "deploy --dry-run",
        "exit_code": 0,
        "result": "supports",
        "authoritative": True,
        "digest": "exit=0;stdout-digest=abc",
        "observed_at": "2026-12-28T10:00:00+00:00",
    }
    ref.update(overrides)
    return ref


def _summary_ref(**overrides):
    """没有任何权威性的「重复摘要」证据 · Repeated summary, never authoritative."""
    ref = {
        "kind": "conversation",
        "ref": "session digest:abc123",
        "result": "supports",
        "authoritative": True,  # 生产方标了也不算 —— 会话摘要不是权威证据
        "digest": "summary-digest",
        "observed_at": "2026-12-28T10:00:00+00:00",
    }
    ref.update(overrides)
    return ref


# ═══════════════════════════════════════════════════════════════
# 信号：闭集 / 指纹 / 门槛 / 安静复盘
# ═══════════════════════════════════════════════════════════════


class TestSignals:

    def test_signal_closed_set(self):
        assert es.SIGNAL_KINDS == (
            "correction",
            "repeated_failure",
            "high_impact_incident",
            "contradictory_guidance",
            "obsolete_assumption",
            "successful_method",
        )
        assert set(es.ONE_SHOT_SIGNAL_KINDS) | set(es.THRESHOLDED_SIGNAL_KINDS) == set(
            es.SIGNAL_KINDS
        )
        with pytest.raises(ValueError):
            es.normalize_signal_kind("chitchat")
        assert es.normalize_signal_kind("Correction") == "correction"

    def test_subject_closed_set(self):
        with pytest.raises(ValueError):
            es.normalize_subject_kind("planet")
        assert es.normalize_subject_kind("tool") == "tool"

    def test_observation_key_is_a_pure_function(self):
        anchor = es.evidence_anchor_digest("bash", "exit=127")
        first = es.observation_key(A, "repeated_failure", "tool", "bash", anchor)
        second = es.observation_key(A, "repeated_failure", "tool", "bash", anchor)
        assert first == second
        assert len(first) == 16
        # 主体 / 信号 / profile / 锚任一变化 ⇒ 新观测指纹
        assert es.observation_key(B, "repeated_failure", "tool", "bash", anchor) != first
        assert es.observation_key(A, "correction", "tool", "bash", anchor) != first
        assert es.observation_key(A, "repeated_failure", "command", "bash", anchor) != first
        other_anchor = es.evidence_anchor_digest("bash", "exit=1")
        assert es.observation_key(A, "repeated_failure", "tool", "bash", other_anchor) != first
        # 一步派生与两步等价
        assert (
            es.observation_key_for(A, "repeated_failure", "tool", "bash", "bash", "exit=127")
            == first
        )

    def test_observation_key_fails_closed(self):
        anchor = es.evidence_anchor_digest("bash")
        with pytest.raises(ProfileScopeError):
            es.observation_key("", "repeated_failure", "tool", "bash", anchor)
        with pytest.raises(ValueError):
            es.observation_key(A, "repeated_failure", "tool", "", anchor)
        with pytest.raises(ValueError):
            es.observation_key(A, "repeated_failure", "tool", "bash", "")

    def test_thresholds(self):
        assert es.threshold_for("correction") == 1
        assert es.threshold_for("high_impact_incident") == 1
        assert es.threshold_for("contradictory_guidance") == 1
        assert es.threshold_for("obsolete_assumption") == 1
        assert es.threshold_for("repeated_failure") == es.DEFAULT_MIN_OBSERVATIONS == 2
        assert es.threshold_for("successful_method") == es.DEFAULT_MIN_SESSIONS == 3
        # 门槛可在配置里调，但**不设零门槛**
        assert es.threshold_for("repeated_failure", min_observations=0) == 1
        assert es.threshold_for("successful_method", min_observations=5, min_sessions=3) == 5
        assert es.threshold_for("successful_method", min_observations=1, min_sessions=4) == 4

    def test_assess_below_threshold_is_quiet(self):
        verdict = es.assess("repeated_failure", 1)
        assert verdict.eligible is False
        assert verdict.quiet is True
        assert verdict.reason == "below_threshold"
        assert (verdict.count, verdict.threshold) == (1, 2)
        # 不同会话摘要的序列按去重后的条数计
        assert es.assess("repeated_failure", ["s1", "s1"]).eligible is False
        assert es.assess("repeated_failure", ["s1", "s2"]).eligible is True

    def test_assess_successful_method_needs_min_sessions(self):
        assert es.assess("successful_method", 2).eligible is False
        assert es.assess("successful_method", 3).eligible is True

    def test_assess_one_shot_signals(self):
        for kind in es.ONE_SHOT_SIGNAL_KINDS:
            verdict = es.assess(kind, 1)
            assert verdict.eligible is True
            assert verdict.reason == "eligible"
        assert es.assess("high_impact_incident", 0).eligible is False

    def test_unrecognized_signal_is_ignored_not_raised(self):
        verdict = es.assess("chitchat", 10)
        assert verdict.eligible is False
        assert verdict.quiet is True
        assert verdict.reason == "unrecognized"
        assert es.assess("", 1).reason == "unrecognized"

    def test_observe_signal_dedupes_same_session_and_counts_sessions(self, tmp_path):
        db = str(tmp_path / "memory.db")
        anchor = es.evidence_anchor_digest("bash", "exit=127")
        first = es.observe_signal(
            A,
            signal_kind="repeated_failure",
            subject_kind="tool",
            subject_key="bash",
            session_digest=session_digest("session-1", A),
            evidence_anchor=anchor,
            db_path=db,
        )
        assert first.is_new is True
        assert first.count == 1
        assert first.eligible is False and first.quiet is True
        # 同一会话重复摘要只算一次观测
        again = es.observe_signal(
            A,
            signal_kind="repeated_failure",
            subject_kind="tool",
            subject_key="bash",
            session_digest=session_digest("session-1", A),
            evidence_anchor=anchor,
            db_path=db,
        )
        assert again.is_new is False
        assert again.count == 1
        assert again.eligible is False
        # 第二个独立会话 ⇒ 达标
        second = es.observe_signal(
            A,
            signal_kind="repeated_failure",
            subject_kind="tool",
            subject_key="bash",
            session_digest=session_digest("session-2", A),
            evidence_anchor=anchor,
            db_path=db,
        )
        assert second.is_new is True
        assert second.count == 2
        assert second.eligible is True and second.quiet is False
        assert second.observation_key == first.observation_key
        # 另一个 profile 的同名观测不串号
        other = es.observe_signal(
            B,
            signal_kind="repeated_failure",
            subject_kind="tool",
            subject_key="bash",
            session_digest=session_digest("session-2", B),
            evidence_anchor=anchor,
            db_path=db,
        )
        assert other.count == 1
        assert other.observation_key != first.observation_key

    def test_observe_signal_dry_run_and_fail_closed(self, tmp_path):
        db = str(tmp_path / "memory.db")
        anchor = es.evidence_anchor_digest("bash", "exit=127")
        dry = es.observe_signal(
            A,
            signal_kind="repeated_failure",
            subject_kind="tool",
            subject_key="bash",
            session_digest=session_digest("session-1", A),
            evidence_anchor=anchor,
            persist=False,
            db_path=db,
        )
        assert dry.is_new is False and dry.count == 0 and dry.eligible is False
        with pytest.raises(ProfileScopeError):
            es.observe_signal(
                "",
                signal_kind="repeated_failure",
                subject_kind="tool",
                subject_key="bash",
                session_digest="s",
                evidence_anchor=anchor,
                persist=False,
                db_path=db,
            )
        with pytest.raises(ValueError):
            es.observe_signal(
                A,
                signal_kind="repeated_failure",
                subject_kind="tool",
                subject_key="bash",
                session_digest="",
                evidence_anchor=anchor,
                persist=False,
                db_path=db,
            )

    def test_outcome_dicts(self):
        verdict = es.SignalVerdict("correction", 1, 1, True)
        assert verdict.to_dict()["quiet"] is False
        obs = es.SignalObservation("key", True, verdict)
        payload = es.outcome_dicts([obs, {"signal_kind": "correction"}])
        assert payload[0]["observation_key"] == "key"
        assert payload[0]["is_new"] is True
        assert payload[1] == {"signal_kind": "correction"}


# ═══════════════════════════════════════════════════════════════
# 证据引用 / 反例 / 版本 / 复查条件
# ═══════════════════════════════════════════════════════════════


class TestEvidenceRefs:

    def test_kind_closed_set(self):
        with pytest.raises(ValueError):
            er.validate_evidence_ref(_command_ref(kind="vibes"))
        for kind in er.EVIDENCE_KINDS:
            ref = {"kind": kind, "ref": "x", "result": "supports", "digest": "d"}
            if kind == "command":
                ref.update(operation="tool run", exit_code=0, authoritative=True)
            er.validate_evidence_ref(ref)

    def test_digest_and_ref_required(self):
        with pytest.raises(ValueError):
            er.validate_evidence_ref(_command_ref(digest=""))
        with pytest.raises(ValueError):
            er.validate_evidence_ref(_command_ref(ref="  "))
        with pytest.raises(ValueError):
            er.validate_evidence_ref({"kind": "file", "ref": "a.py:1", "result": "maybe"})
        with pytest.raises(ValueError):
            er.validate_evidence_ref("not-a-mapping")  # type: ignore[arg-type]

    def test_observed_at_normalised_and_validated(self):
        ref = er.validate_evidence_ref(_command_ref(observed_at=1_800_000_000))
        assert ref["observed_at"].startswith("2027-01-15T08:00:00")
        assert er.validate_evidence_ref(_file_ref(observed_at=""))["observed_at"] == ""
        with pytest.raises(ValueError):
            er.validate_evidence_ref(_file_ref(observed_at="not-a-time"))

    def test_command_requires_minimal_representative_operation(self):
        with pytest.raises(ValueError, match="minimal representative operation"):
            er.validate_evidence_ref(_command_ref(operation=""))
        with pytest.raises(ValueError):
            er.validate_evidence_ref(_command_ref(operation="   "))

    def test_version_only_command_is_not_authoritative(self):
        ref = er.validate_evidence_ref(
            _command_ref(ref="tool --version", operation="tool --version")
        )
        assert ref["version_only"] is True
        assert ref["authoritative"] is False
        assert ref["authoritative_downgraded"] is True
        assert "version_query_only" in ref["downgrade_reasons"]
        # 没说 version_only 但 operation 本身就是版本查询 ⇒ 照样降级
        assert er.validate_evidence_ref(
            _command_ref(operation="python3 -V")
        )["authoritative"] is False
        # 缺退出码 ⇒ 降级
        missing_exit = er.validate_evidence_ref(_command_ref(exit_code=None))
        assert missing_exit["authoritative"] is False
        assert "missing_exit_code" in missing_exit["downgrade_reasons"]

    def test_representative_operation_keeps_authority(self):
        ref = er.validate_evidence_ref(_command_ref())
        assert ref["authoritative"] is True
        assert ref["authoritative_downgraded"] is False
        assert ref["version_only"] is False
        assert ref["exit_code"] == 0
        assert ref["operation"] == "deploy --dry-run"

    def test_conversation_summary_is_never_authoritative(self):
        ref = er.validate_evidence_ref(_summary_ref())
        assert ref["authoritative"] is False
        assert ref["authoritative_downgraded"] is True
        assert ref["downgrade_reasons"] == ["conversation_is_not_authoritative"]

    def test_other_kinds_honour_the_authoritative_flag(self):
        file_ref = er.validate_evidence_ref(_file_ref())
        assert file_ref["authoritative"] is True
        test_ref = er.validate_evidence_ref(
            _file_ref(kind="test", ref="tests/test_x.py::test_y")
        )
        assert test_ref["authoritative"] is True
        assert er.validate_evidence_ref(_file_ref(authoritative=False))["authoritative"] is False

    def test_normalize_evidence_rejects_bad_shapes(self):
        assert er.normalize_evidence(None) == []
        assert len(er.normalize_evidence(_command_ref())) == 1
        with pytest.raises(ValueError):
            er.normalize_evidence("nope")
        with pytest.raises(ValueError):
            er.normalize_evidence([{"kind": "file"}])

    def test_counterexample_must_contradict(self):
        cex = er.validate_counterexample(_file_ref(result="contradicts"))
        assert cex["resolved"] is False
        assert er.validate_counterexample(
            _file_ref(result="contradicts", resolved=True)
        )["resolved"] is True
        with pytest.raises(ValueError, match="contradicts"):
            er.validate_counterexample(_file_ref(result="supports"))

    def test_versions(self):
        assert er.normalize_versions(None) == {}
        assert er.normalize_versions({}) == {}
        versions = er.normalize_versions({"framework": ">=0.8.0,<0.9.0", "tool": "  "})
        assert versions == {"framework": ">=0.8.0,<0.9.0"}
        with pytest.raises(ValueError):
            er.normalize_versions({"browser": ">=1"})
        with pytest.raises(ValueError):
            er.normalize_versions({"framework": ">=0.8.0; rm -rf"})
        with pytest.raises(ValueError):
            er.normalize_versions(["framework"])

    def test_recheck_missing_is_auto_filled_manual_plus_ttl(self):
        cond = er.normalize_recheck_condition(None, now=NOW, ttl_days=30)
        assert cond["types"] == ["manual", "expires_at"]
        assert cond["auto_filled"] is True
        assert cond["expires_at"] == NOW + 30 * 86400
        assert cond["conditions"][-1] == {
            "type": "expires_at",
            "expires_at": NOW + 30 * 86400,
        }

    def test_recheck_explicit_conditions_kept(self):
        cond = er.normalize_recheck_condition(
            ["version_changed", "before_apply"], now=NOW, ttl_days=7
        )
        assert cond["types"] == ["version_changed", "before_apply", "expires_at"]
        assert cond["auto_filled"] is False
        assert cond["expires_at"] == NOW + 7 * 86400
        explicit = er.normalize_recheck_condition(
            {"type": "expires_at", "expires_at": NOW + 3600}, now=NOW, ttl_days=30
        )
        assert explicit["expires_at"] == NOW + 3600
        assert explicit["types"] == ["expires_at"]

    def test_recheck_accepts_dict_and_conditions_wrapper(self):
        cond = er.normalize_recheck_condition(
            {"conditions": [{"type": "content_changed", "path": "src/a.py", "digest": "abc"}]},
            now=NOW,
        )
        assert cond["types"] == ["content_changed", "expires_at"]
        assert cond["conditions"][0]["path"] == "src/a.py"
        assert cond["conditions"][0]["digest"] == "abc"
        typed = er.normalize_recheck_condition(
            {"type": "content_changed", "path": "src/a.py"}, now=NOW
        )
        assert typed["types"] == ["content_changed", "expires_at"]

    def test_recheck_intent_may_be_empty(self):
        cond = er.normalize_recheck_condition(None, now=NOW, required=False)
        assert cond["types"] == []
        assert cond["expires_at"] is None
        assert cond["auto_filled"] is False

    def test_recheck_rejects_unknown_type(self):
        with pytest.raises(ValueError):
            er.normalize_recheck_condition("someday", now=NOW)
        with pytest.raises(ValueError):
            er.normalize_recheck_condition({"no_type": True}, now=NOW)


def _file_ref(**overrides):
    ref = {
        "kind": "file",
        "ref": "src/shepherd/learning/evidence_review.py:1",
        "result": "supports",
        "authoritative": True,
        "digest": "sha256:abcdef",
        "observed_at": "2026-12-28T10:00:00+00:00",
    }
    ref.update(overrides)
    return ref


# ═══════════════════════════════════════════════════════════════
# 主张拆分 · claim split
# ═══════════════════════════════════════════════════════════════


class TestClaimSplit:

    def test_classify_is_conservative(self):
        assert er.classify_claim_kind("这个工具已经能正常部署") == "behavioral"
        assert er.classify_claim_kind("我们应该在部署后先跑一组最小操作") == "design_intent"
        assert er.classify_claim_kind("我更喜欢用 A 而不是 B") == "preference"
        assert er.classify_claim_kind("") == "behavioral"

    def test_mixed_sentence_splits_into_intent_and_behavioral(self):
        claims = er.split_claims(
            ["我们应该在部署后先跑一组最小操作，但这个工具已经能正常部署了"]
        )
        assert [c.claim_kind for c in claims] == ["design_intent", "behavioral"]
        assert all(c.origin == "split" for c in claims)
        assert claims[0].text == "我们应该在部署后先跑一组最小操作"
        assert claims[1].text == "这个工具已经能正常部署了"

    def test_explicit_claim_kind_is_trusted(self):
        claims = er.split_claims(
            [{"claim_kind": "behavioral", "text": "should be read as a behavior claim"}]
        )
        assert len(claims) == 1
        assert claims[0].claim_kind == "behavioral"
        assert claims[0].origin == "explicit"

    def test_default_claim_kind_applies_to_plain_strings(self):
        claims = er.split_claims(["工具应该先自检"], default_claim_kind="preference")
        assert claims == [er.Claim("preference", "工具应该先自检", "explicit")]
        with pytest.raises(ValueError):
            er.split_claims(["x"], default_claim_kind="prophecy")

    def test_multi_sentence_and_unstructured_items(self):
        claims = er.split_claims(
            ["我们应该先跑最小操作。部署工具已经能正常工作；它返回 0。"]
        )
        assert [c.claim_kind for c in claims[:3]] == [
            "design_intent",
            "behavioral",
            "behavioral",
        ]
        assert [c.text for c in claims[:3]] == [
            "我们应该先跑最小操作",
            "部署工具已经能正常工作",
            "它返回 0",
        ]
        with pytest.raises(ValueError):
            er.split_claims([42])
        assert er._claim_entries([{"claim_kind": "behavioral", "text": "x"}])[0][0].text == "x"
        assert er._claim_entries([{"text": "   "}]) == []
        with pytest.raises(ValueError):
            er._claim_entries([{"claim_kind": "nope", "text": "x"}])


# ═══════════════════════════════════════════════════════════════
# verification 四值推导
# ═══════════════════════════════════════════════════════════════


class TestVerification:

    def test_verified_needs_authoritative_support(self):
        assert (
            er.derive_verification("behavioral", [_command_ref()]) == "verified"
        )
        assert (
            er.derive_verification("behavioral", [_command_ref(authoritative=False)])
            == "provisional"
        )
        assert er.derive_verification("behavioral", []) == "provisional"

    def test_authoritative_contradiction_wins(self):
        verdict = er.derive_verification(
            "behavioral",
            [_command_ref(), _command_ref(result="contradicts", exit_code=1)],
        )
        assert verdict == "contradicted"
        assert (
            er.derive_verification(
                "behavioral", [_command_ref(result="contradicts", exit_code=1)]
            )
            == "contradicted"
        )

    def test_inconclusive_only_is_provisional(self):
        assert (
            er.derive_verification(
                "behavioral", [_command_ref(result="inconclusive")]
            )
            == "provisional"
        )

    def test_version_query_alone_never_verifies(self):
        # kind=command 的 --version 被降级 ⇒ 无权威证据
        version_cmd = _command_ref(ref="tool --version", operation="tool --version")
        assert er.derive_verification("behavioral", [version_cmd]) == "provisional"
        # kind=version 的版本查询保持权威，但不足以判 verified
        version_ref = _file_ref(kind="version", ref="framework@0.8.0")
        assert er.derive_verification("behavioral", [version_ref]) == "provisional"
        # 加上最小代表操作 ⇒ 才 verified
        assert (
            er.derive_verification("behavioral", [version_ref, _command_ref()])
            == "verified"
        )

    def test_unresolved_counterexample_blocks_verified(self):
        cex = _file_ref(kind="test", ref="tests/test_x.py::test_y", result="contradicts")
        assert (
            er.derive_verification("behavioral", [_command_ref()], [cex]) == "provisional"
        )
        resolved = dict(cex, resolved=True)
        assert (
            er.derive_verification("behavioral", [_command_ref()], [resolved]) == "verified"
        )

    def test_intent_claims_are_intent(self):
        for kind in ("preference", "design_intent"):
            assert er.derive_verification(kind, []) == "intent"
            assert er.derive_verification(kind, [_command_ref(result="contradicts")]) == "intent"
        with pytest.raises(ValueError):
            er.derive_verification("guess", [])

    def test_review_claim_behavioral_records_reason(self):
        review = er.review_claim(
            er.Claim("behavioral", "工具可以正常部署", "explicit"),
            evidence=[_command_ref(exit_code=1, result="contradicts")],
            now=NOW,
        )
        assert review.verification == "contradicted"
        assert review.is_current_fact is False
        assert review.implementation_status == "contradicted"
        assert review.recheck_condition["types"] != []
        assert "authoritative_contradicts" in review.reasons
        payload = review.to_dict()
        assert payload["claim_kind"] == "behavioral"
        assert payload["evidence"][0]["kind"] == "command"

    def test_review_claim_requires_text_and_kind(self):
        with pytest.raises(ValueError):
            er.review_claim(er.Claim("behavioral", "  ", "explicit"))
        with pytest.raises(ValueError):
            er.review_claim(er.Claim("prophecy", "x", "explicit"))
        # 字符串主张走保守分类
        assert er.review_claim("工具已经能正常部署", now=NOW).claim_kind == "behavioral"


# ═══════════════════════════════════════════════════════════════
# #134 验收 1：intent 与实现证据矛盾 ⇒ 保留意图 + 标差异，不当现状事实
# ═══════════════════════════════════════════════════════════════


class TestAcceptanceIntentVsImplementation:

    def test_intent_is_kept_and_difference_marked(self):
        claims = er.split_claims(
            ["我们应该在部署后先跑一组最小操作，但这个工具已经能正常部署了"]
        )
        assert [c.claim_kind for c in claims] == ["design_intent", "behavioral"]
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "contradictory_guidance",
                    "observations": 1,
                    "claims": [
                        {"claim_kind": claims[0].claim_kind, "text": claims[0].text},
                        {"claim_kind": claims[1].claim_kind, "text": claims[1].text},
                    ],
                    "evidence": [
                        _command_ref(
                            ref="deploy --dry-run",
                            operation="deploy --dry-run",
                            exit_code=1,
                            result="contradicts",
                            digest="exit=1;stderr-digest=denied",
                        )
                    ],
                }
            ],
            now=NOW,
        )
        assert result.quiet is False
        by_kind = {item["claim_kind"]: item for item in result.proposals}
        intent = by_kind["design_intent"]
        behavioral = by_kind["behavioral"]
        # 意图保留，原样不改写成现状
        assert intent["verification"] == "intent"
        assert intent["claim_text"] == "我们应该在部署后先跑一组最小操作"
        assert intent["is_current_fact"] is False
        assert intent["implementation_status"] == "contradicted"
        assert "差异" in intent["difference"]
        assert "command:deploy --dry-run" in intent["difference"]
        assert intent["destination"] == "memory"
        assert intent["recheck_condition"]["types"] == []
        # 行为断言按权威证据判 contradicted，不被 intent 污染
        assert behavioral["verification"] == "contradicted"
        assert behavioral["is_current_fact"] is False
        assert behavioral["destination"] == "kb"

    def test_pipeline_expands_mixed_sentence_into_two_proposals(self):
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "contradictory_guidance",
                    "observations": 1,
                    "claims": ["我们应该在部署后先跑一组最小操作，但这个工具已经能正常部署了"],
                    "evidence": [
                        _command_ref(
                            ref="deploy --dry-run",
                            operation="deploy --dry-run",
                            exit_code=1,
                            result="contradicts",
                            digest="exit=1;stderr-digest=denied",
                        )
                    ],
                }
            ],
            now=NOW,
        )
        kinds = sorted(item["claim_kind"] for item in result.proposals)
        assert kinds == ["behavioral", "design_intent"]
        intent = next(
            item for item in result.proposals if item["claim_kind"] == "design_intent"
        )
        assert intent["verification"] == "intent"
        assert intent["is_current_fact"] is False
        assert "差异" in intent["difference"]

    def test_intent_never_becomes_fact_even_without_evidence(self):
        reviewed = er.review_claim(
            er.Claim("design_intent", "部署后应该先跑一组最小操作", "explicit"), now=NOW
        )
        assert reviewed.verification == "intent"
        assert reviewed.is_current_fact is False
        assert reviewed.implementation_status == "unverified"
        assert reviewed.difference == ""

    def test_intent_consistent_with_implementation_marks_no_difference(self):
        reviewed = er.review_claim(
            er.Claim("design_intent", "部署后应该先跑一组最小操作", "explicit"),
            evidence=[_command_ref()],
            now=NOW,
        )
        assert reviewed.verification == "intent"
        assert reviewed.implementation_status == "consistent"
        assert reviewed.difference == ""
        assert reviewed.is_current_fact is False

    def test_intent_with_provisional_implementation_evidence(self):
        reviewed = er.review_claim(
            er.Claim("design_intent", "部署后应该先跑一组最小操作", "explicit"),
            evidence=[_summary_ref()],
            now=NOW,
        )
        assert reviewed.verification == "intent"
        assert reviewed.implementation_status == "provisional"
        assert reviewed.difference == ""
        assert reviewed.is_current_fact is False


# ═══════════════════════════════════════════════════════════════
# #134 验收 2：--version 不算 verified / 孤立高代价失败出 check / 例行安静
# ═══════════════════════════════════════════════════════════════


class TestAcceptanceVersionCheckQuiet:

    def test_version_only_evidence_is_provisional(self):
        reviewed = er.review_claim(
            er.Claim("behavioral", "部署工具可以正常部署", "explicit"),
            evidence=[
                _command_ref(ref="tool --version", operation="tool --version", exit_code=0),
                _file_ref(kind="version", ref="framework@0.8.0"),
            ],
            now=NOW,
        )
        assert reviewed.verification == "provisional"
        assert reviewed.is_current_fact is False
        assert reviewed.evidence[0]["authoritative"] is False
        assert reviewed.evidence[0]["version_only"] is True
        # 版本查询 + 首单真实失败 ⇒ 判 contradicted（不是 verified）
        failed = er.review_claim(
            er.Claim("behavioral", "部署工具可以正常部署", "explicit"),
            evidence=[
                _file_ref(kind="version", ref="tool@2.1.0"),
                _command_ref(
                    ref="tool deploy",
                    operation="tool deploy --dry-run",
                    exit_code=1,
                    result="contradicts",
                ),
            ],
            now=NOW,
        )
        assert failed.verification == "contradicted"

    def test_isolated_high_impact_failure_yields_check_suggestion(self):
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "high_impact_incident",
                    "observations": 1,
                    "claims": [
                        {
                            "claim_kind": "behavioral",
                            "text": "部署后不先跑最小代表操作会导致首个真实操作失败",
                        }
                    ],
                    "evidence": [
                        _command_ref(
                            ref="deploy",
                            operation="deploy --dry-run",
                            exit_code=1,
                            result="contradicts",
                            digest="exit=1;stderr-digest=denied",
                        )
                    ],
                }
            ],
            now=NOW,
        )
        assert result.quiet is False
        assert len(result.proposals) == 1
        proposal = result.proposals[0]
        assert proposal["verification"] == "contradicted"
        assert proposal["destination"] == "check"
        assert proposal["action"] == "create"
        assert proposal["proposed_change"].startswith("add a deterministic check")
        assert proposal["check_ref"] == ""
        assert proposal["requires_approval"] is False
        assert proposal["requested_scope"] == "private"

    def test_explicit_check_ref_wins(self):
        dest, action = er.resolve_destination(
            claim_kind="behavioral",
            signal_kind="correction",
            verification="verified",
            check_ref="check:scripts/preflight.sh::deploy-min-op",
        )
        assert (dest, action) == ("check", "create")

    def test_routine_task_without_lesson_is_quiet(self):
        empty = er.review(profile_id=A, signals=[], now=NOW)
        assert empty.quiet is True
        assert empty.proposals == () and empty.declined == ()
        assert empty.counts["proposals"] == 0
        # 关闭集之外（闲聊）⇒ 不识别、不提案
        chatter = er.review(
            profile_id=A,
            signals=[{"signal_kind": "chitchat", "observations": 3, "claims": ["随便聊聊"]}],
            now=NOW,
        )
        assert chatter.quiet is True
        assert chatter.gated[0]["reason"] == "unrecognized_signal"
        # 信号未达门槛 ⇒ 即使有主张也零提案
        below = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "repeated_failure",
                    "observations": ["s1"],
                    "claims": ["部署工具失败"],
                    "evidence": [_command_ref(result="contradicts", exit_code=1)],
                }
            ],
            now=NOW,
        )
        assert below.quiet is True
        assert below.proposals == ()
        assert below.gated[0]["reason"] == "below_threshold"
        assert (below.gated[0]["count"], below.gated[0]["threshold"]) == (1, 2)
        # 达标但没有任何教训 / 主张 ⇒ 安静
        no_claims = er.review(
            profile_id=A,
            signals=[{"signal_kind": "correction", "observations": 1, "claims": []}],
            now=NOW,
        )
        assert no_claims.quiet is True
        assert no_claims.gated[0]["reason"] == "no_claims"

    def test_behavioral_claim_without_any_evidence_is_gated(self):
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "correction",
                    "observations": 1,
                    "claims": [{"claim_kind": "behavioral", "text": "工具应该先自检"}],
                }
            ],
            now=NOW,
        )
        assert result.quiet is True
        assert result.proposals == ()
        assert result.gated[0]["reason"] == "no_evidence"


# ═══════════════════════════════════════════════════════════════
# #134 验收 3：只有重复摘要 ⇒ provisional，次数多也不升级
# ═══════════════════════════════════════════════════════════════


class TestAcceptanceRepeatedSummariesStayProvisional:

    def test_repeated_summaries_never_verify(self):
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "repeated_failure",
                    "observations": 5,  # 5 个独立会话都是摘要
                    "claims": [
                        {"claim_kind": "behavioral", "text": "部署工具可以正常部署"}
                    ],
                    "evidence": [_summary_ref()],
                    "value": {"reuse": 1.0, "cost_of_error": 1.0, "judgment_gain": 1.0},
                }
            ],
            now=NOW,
        )
        assert len(result.proposals) == 1
        proposal = result.proposals[0]
        assert proposal["verification"] == "provisional"
        assert proposal["is_current_fact"] is False
        assert proposal["evidence"][0]["authoritative"] is False
        assert proposal["evidence"][0]["authoritative_downgraded"] is True
        # 观测次数多也不升级：证据质量维度被封顶
        assert proposal["value"]["dims"]["evidence_quality"] <= 0.35
        assert "no_authoritative_evidence" in proposal["reasons"]

    def test_observation_count_does_not_change_derivation(self):
        evidence = [_summary_ref()]
        first = er.review_claim(
            er.Claim("behavioral", "部署工具可以正常部署", "explicit"),
            evidence=evidence,
            now=NOW,
        )
        assert first.verification == "provisional"
        many = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "successful_method",
                    "observations": 50,
                    "claims": [{"claim_kind": "behavioral", "text": "部署工具可以正常部署"}],
                    "evidence": evidence,
                }
            ],
            now=NOW,
        )
        assert many.proposals[0]["verification"] == "provisional"

    def test_provisional_never_ranks_before_verified(self):
        verified = er.build_candidate(
            A,
            signal_kind="correction",
            review=er.review_claim(
                er.Claim("behavioral", "工具已经能正常部署", "explicit"),
                evidence=[_command_ref()],
                now=NOW,
            ),
            destination="kb",
            action="create",
            value=er.score_value({}, verification="verified"),
        )
        provisional = er.build_candidate(
            A,
            signal_kind="repeated_failure",
            review=er.review_claim(
                er.Claim("behavioral", "高分的临时假设", "explicit"),
                evidence=[_summary_ref()],
                now=NOW,
            ),
            destination="kb",
            action="create",
            value=er.score_value(
                {
                    "reuse": 1.0,
                    "cost_of_error": 1.0,
                    "judgment_gain": 1.0,
                    "evidence_quality": 1.0,
                    "stability": 1.0,
                },
                verification="provisional",
            ),
        )
        assert provisional["value_score"] > verified["value_score"]
        ranked = er.rank_proposals([provisional, verified], max_suggestions=3)
        assert [item["verification"] for item in ranked] == ["verified", "provisional"]


# ═══════════════════════════════════════════════════════════════
# 价值评分 / 排序 / Top N / 候选组装
# ═══════════════════════════════════════════════════════════════


class TestValueAndRanking:

    def test_weights_are_fixed_and_sum_to_one(self):
        assert set(er.VALUE_WEIGHTS) == set(er.VALUE_DIMENSIONS)
        assert round(sum(er.VALUE_WEIGHTS.values()), 6) == 1.0

    def test_score_value_weighted_sum_and_clamping(self):
        scoring = er.score_value(
            {
                "reuse": 1.0,
                "cost_of_error": 2.0,
                "judgment_gain": -1.0,
                "evidence_quality": 0.5,
                "stability": "bad",
            },
            verification="verified",
        )
        assert scoring.dims["cost_of_error"] == 1.0
        assert scoring.dims["judgment_gain"] == 0.0
        assert scoring.dims["stability"] == 0.0
        expected = round(0.20 * 1.0 + 0.25 * 1.0 + 0.25 * 0.0 + 0.20 * 0.5 + 0.10 * 0.0, 4)
        assert scoring.score == expected
        assert scoring.to_dict()["weights"] == er.VALUE_WEIGHTS

    def test_provisional_caps_evidence_quality(self):
        scoring = er.score_value({"evidence_quality": 1.0}, verification="provisional")
        assert scoring.dims["evidence_quality"] == 0.35
        verified = er.score_value({"evidence_quality": 1.0}, verification="verified")
        assert verified.dims["evidence_quality"] == 1.0

    def test_evidence_quality_score(self):
        assert er.evidence_quality_score("verified", authoritative_evidence=1) == 0.9
        assert er.evidence_quality_score("verified", authoritative_evidence=0) == 0.25
        assert er.evidence_quality_score("contradicted", authoritative_evidence=2) == 0.9
        assert er.evidence_quality_score("intent") == 0.6
        assert er.evidence_quality_score("provisional") == 0.3
        with pytest.raises(ValueError):
            er.evidence_quality_score("maybe")

    def test_default_dims_prefer_check_and_penalise_version_limited(self):
        check_dims = er.default_value_dims(
            signal_kind="high_impact_incident",
            verification="contradicted",
            destination="check",
            authoritative_evidence=1,
        )
        assert check_dims["judgment_gain"] == 0.6
        assert check_dims["cost_of_error"] == 0.9
        assert check_dims["stability"] == 0.55
        limited = er.default_value_dims(
            signal_kind="correction",
            verification="verified",
            destination="kb",
            authoritative_evidence=1,
            version_limited=True,
        )
        assert limited["stability"] == 0.35
        provisional = er.default_value_dims(
            signal_kind="repeated_failure", verification="provisional"
        )
        assert provisional["evidence_quality"] <= 0.35
        assert provisional["judgment_gain"] <= 0.4

    def test_rank_proposals_caps_max_suggestions(self):
        items = [
            {"verification": "verified", "value_score": 0.1, "claim_text": "a"},
            {"verification": "verified", "value_score": 0.9, "claim_text": "b"},
            {"verification": "contradicted", "value_score": 0.5, "claim_text": "c"},
        ]
        ranked = er.rank_proposals(items, max_suggestions=2)
        assert [item["claim_text"] for item in ranked] == ["b", "c"]
        assert er.rank_proposals(items, max_suggestions=0) == []

    def test_prefers_deterministic_check(self):
        assert er.prefers_deterministic_check(
            signal_kind="high_impact_incident", verification="verified"
        )
        assert er.prefers_deterministic_check(
            signal_kind="repeated_failure", verification="provisional"
        )
        assert not er.prefers_deterministic_check(
            signal_kind="correction", verification="verified"
        )
        assert er.prefers_deterministic_check(
            signal_kind="correction", verification="verified", checkable=True
        )
        assert not er.prefers_deterministic_check(
            signal_kind="high_impact_incident",
            verification="verified",
            checkable=False,
        )
        assert er.prefers_deterministic_check(
            signal_kind="correction",
            verification="verified",
            check_ref="check:tests/test_x.py::test_y",
        )

    def test_resolve_destination_order(self):
        assert er.resolve_destination(
            claim_kind="behavioral", signal_kind="repeated_failure", verification="verified"
        ) == ("check", "create")
        assert er.resolve_destination(
            claim_kind="design_intent", signal_kind="correction", verification="intent"
        ) == ("memory", "create")
        assert er.resolve_destination(
            claim_kind="preference", signal_kind="correction", verification="intent"
        ) == ("memory", "create")
        assert er.resolve_destination(
            claim_kind="behavioral", signal_kind="correction", verification="verified"
        ) == ("kb", "create")
        assert er.resolve_destination(
            claim_kind="behavioral",
            signal_kind="correction",
            verification="verified",
            override="none",
        ) == ("none", "decline")
        assert er.resolve_destination(
            claim_kind="behavioral",
            signal_kind="correction",
            verification="verified",
            override="task_record",
        ) == ("task_record", "create")

    def test_build_candidate_bounds_and_fail_closed(self):
        reviewed = er.review_claim(
            er.Claim("behavioral", "x" * 400, "explicit"), evidence=[_command_ref()], now=NOW
        )
        assert len(reviewed.claim_text) == 300
        candidate = er.build_candidate(
            A,
            signal_kind="correction",
            review=reviewed,
            destination="kb",
            action="create",
            rationale="r" * 900,
            proposed_change="p" * 900,
            expected_change="e" * 900,
            project_id="proj",
            source_ref="ref",
            target_ref="kb:proj:x",
            target_refs=["kb:proj:x"],
            requires_approval=True,
            requested_scope="project",
            risk="high",
        )
        assert len(candidate["rationale"]) == 500
        assert len(candidate["proposed_change"]) == 500
        assert len(candidate["expected_change"]) == 500
        assert candidate["requires_approval"] is True
        assert candidate["requested_scope"] == "project"
        assert candidate["risk"] == "high"
        assert candidate["claim_fingerprint"]
        assert candidate["evidence_digest"]
        assert candidate["verification"] == "verified"
        assert candidate["is_current_fact"] is True
        with pytest.raises(ProfileScopeError):
            er.build_candidate(
                "",
                signal_kind="correction",
                review=reviewed,
                destination="kb",
                action="create",
            )


# ═══════════════════════════════════════════════════════════════
# review 管道 · 门槛 / 混合主张 / Top N / override / fail closed
# ═══════════════════════════════════════════════════════════════


class TestReviewPipeline:

    def test_requires_profile(self):
        with pytest.raises(ProfileScopeError):
            er.review(profile_id="", signals=[])
        with pytest.raises(ValueError):
            er.review(profile_id=A, signals=["not-a-mapping"])
        with pytest.raises(ValueError):
            er.review(profile_id=A, signals=[], source="rumour")

    def test_override_destination_and_action_passthrough(self):
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "correction",
                    "observations": 1,
                    "claims": [
                        {
                            "claim_kind": "behavioral",
                            "text": "工具已经能正常部署",
                            "destination": "task_record",
                            "action": "decline",
                            "rationale": "本轮的瞬时进度",
                        }
                    ],
                    "evidence": [_command_ref()],
                }
            ],
            now=NOW,
        )
        assert result.proposals == ()
        assert len(result.declined) == 1
        declined = result.declined[0]
        assert declined["destination"] == "task_record"
        assert declined["action"] == "decline"
        assert declined["rationale"] == "本轮的瞬时进度"
        assert result.quiet is False
        assert result.counts["declined"] == 1

    def test_cap_records_suppressed_count(self):
        claims = [
            {
                "claim_kind": "behavioral",
                "text": f"claim {i}",
                "evidence": [_command_ref(ref=f"cmd-{i}")],
            }
            for i in range(4)
        ]
        result = er.review(
            profile_id=A,
            signals=[{"signal_kind": "correction", "observations": 1, "claims": claims}],
            max_suggestions=2,
            now=NOW,
        )
        assert len(result.proposals) == 2
        assert result.suppressed_by_cap == 2
        assert result.counts["proposals"] == 2
        assert result.counts["suppressed_by_cap"] == 2
        payload = result.to_dict()
        assert payload["counts"]["signals"] == 1
        assert len(payload["proposals"]) == 2

    def test_invalid_claim_is_gated_not_fatal(self):
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "correction",
                    "observations": 1,
                    "claims": [
                        {"claim_kind": "behavioral", "text": "x", "evidence": [{"kind": "nope"}]}
                    ],
                }
            ],
            now=NOW,
        )
        assert result.quiet is True
        assert result.gated[0]["reason"] == "invalid_claim"

    def test_per_claim_evidence_and_value_override(self):
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "correction",
                    "observations": 1,
                    "claims": [
                        {
                            "claim_kind": "behavioral",
                            "text": "文件证据支持的行为断言",
                            "evidence": [_file_ref()],
                            "value": {"reuse": 1.0, "evidence_quality": 1.0},
                            "requires_approval": True,
                            "requested_scope": "shared",
                        },
                        {
                            "claim_kind": "behavioral",
                            "text": "摘要证据下的临时假设",
                            "evidence": [_summary_ref()],
                        },
                    ],
                    "evidence": [_command_ref()],
                }
            ],
            now=NOW,
        )
        assert len(result.proposals) == 2
        first = result.proposals[0]
        assert first["verification"] == "verified"
        assert first["value"]["dims"]["reuse"] == 1.0
        assert first["requires_approval"] is True
        assert first["requested_scope"] == "shared"
        # 没给复查条件 ⇒ 自动补 manual + 缺省 TTL
        assert first["recheck_condition"]["types"] == ["manual", "expires_at"]
        assert first["recheck_condition"]["auto_filled"] is True
        second = result.proposals[1]
        assert second["verification"] == "provisional"
        assert second["value"]["dims"]["reuse"] < 1.0

    def test_recheck_condition_auto_filled_in_proposal(self):
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "obsolete_assumption",
                    "observations": 1,
                    "claims": [{"claim_kind": "behavioral", "text": "旧路径已不存在"}],
                    "evidence": [_file_ref(ref="src/old.py:1", result="contradicts")],
                }
            ],
            now=NOW,
            ttl_days=14,
        )
        assert len(result.proposals) == 1
        cond = result.proposals[0]["recheck_condition"]
        assert cond["types"] == ["manual", "expires_at"]
        assert cond["auto_filled"] is True
        assert cond["expires_at"] == NOW + 14 * 86400

    def test_versions_carried_and_smaller_stability(self):
        base_signal = {
            "signal_kind": "correction",
            "observations": 1,
            "claims": [{"claim_kind": "behavioral", "text": "只在某版本成立的特例"}],
            "evidence": [_command_ref()],
        }
        without = er.review(profile_id=A, signals=[base_signal], now=NOW)
        versioned = er.review(
            profile_id=A,
            signals=[
                {
                    **base_signal,
                    "versions": {"framework": ">=0.7.0,<0.8.0"},
                }
            ],
            now=NOW,
        )
        assert versioned.proposals[0]["versions"] == {"framework": ">=0.7.0,<0.8.0"}
        assert (
            versioned.proposals[0]["value"]["dims"]["stability"]
            < without.proposals[0]["value"]["dims"]["stability"]
        )

    def test_successful_method_threshold_in_pipeline(self):
        signal = {
            "signal_kind": "successful_method",
            "observations": ["s1", "s2"],
            "claims": [{"claim_kind": "behavioral", "text": "顺序 A→B→C 总能成功"}],
            "evidence": [_command_ref()],
        }
        result = er.review(profile_id=A, signals=[signal], now=NOW)
        assert result.quiet is True
        assert result.gated[0]["reason"] == "below_threshold"
        eligible = er.review(
            profile_id=A,
            signals=[{**signal, "observations": ["s1", "s2", "s3"]}],
            now=NOW,
        )
        assert len(eligible.proposals) == 1
        assert eligible.proposals[0]["signal_kind"] == "successful_method"
