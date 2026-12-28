"""归属判定与「比较后再写」 · Destination resolution and compare-then-write (#134 · M3).

覆盖 ``docs/design/learning-review-evidence.md`` §6 / §7 / §8.2 / §十一 M3 的全部验收点：

  - 稳定引用 ``ref`` 六种形态的解析 / 校验 / 归一化（``memory:`` / ``skill:`` / ``kb:`` /
    ``task:`` / ``check:`` / ``proposal:``）
  - ``destination`` 判定顺序（§6）+ 归属表每行各一例：memory / skill / kb / task_record /
    check / none；**瞬时进度永不进记忆 / 技能**
  - 可见搜索：本 profile 记忆、技能 L3/L2/L1、已绑定项目 KB、task record、已有检查；
    空 profile / 无项目绑定 ⇒ 不搜不写；跨 profile / 跨项目材料读不到（过滤 + fail closed）
  - 六动作：两个技能同程序不同措辞 ⇒ ``merge`` 挑 canonical + 另一处 ``reference``，
    版本特例带 ``applicable_versions`` 不扩散；显式「记住 X」但已有等价 ⇒ ``decline`` + ``reference``
  - ``scope_limited`` 时**不出 create**；``requires_approval``（L3→L2 / 私有→项目 KB）；
    共享目的地只带**脱敏摘要 + 稳定引用**（私有证据降级成 ``private:<digest8>``）
  - ``proposed_change`` 有界；``review(index=...)`` 接线后走比较路径

Design: docs/design/learning-review-evidence.md
"""

from __future__ import annotations

import pytest

from shepherd.learning import evidence_review as er
from shepherd.learning.profile_scope import ProfileScopeError
from shepherd.learning.proposal_store import LIMIT_PROPOSED_CHANGE, LIMIT_REF

A = "agent-a"
B = "agent-b"
PROJECT = "proj-alpha"
NOW = 1_800_000_000.0

# 假凭据：拼接构造，避免仓库红线把测试样本当成硬编码密钥
_FAKE_SECRET = "s" + "k-" + "sec" + "retvalue123456"
_FAKE_KEY2 = "s" + "k-" + "abc" + "def1234567890"

DIGEST_A = "a" * 16
DIGEST_B = "b" * 16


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


def _memory_ref(**overrides):
    ref = {
        "kind": "memory",
        "ref": "session digest:abc123",
        "result": "supports",
        "authoritative": False,
        "digest": "summary-digest",
        "observed_at": "2026-12-28T10:00:00+00:00",
    }
    ref.update(overrides)
    return ref


def _skill_row(
    name,
    *,
    layer="L3-profile",
    summary="",
    digest=DIGEST_A,
    versions=None,
    triggers=(),
    steps=(),
    profile_id=None,
):
    row = {
        "name": name,
        "layer": layer,
        "summary": summary,
        "revision_digest": digest,
        "triggers": list(triggers),
        "steps": list(steps),
    }
    if versions:
        row["versions"] = versions
    if profile_id is not None:
        row["profile_id"] = profile_id
    return row


def _deploy_text():
    return "部署前先跑最小代表操作，再核对版本号"


def _deploy_skill_a():
    return _skill_row(
        "deploy-preflight",
        layer="L2-shared",
        summary="部署前先跑最小代表操作再核对版本号",
        digest=DIGEST_A,
    )


def _deploy_skill_b():
    return _skill_row(
        "release-guard",
        layer="L3-profile",
        summary="发布前运行最小代表操作并核对版本号",
        digest=DIGEST_B,
        versions={"framework": ">=0.7.0,<0.8.0"},
    )


# ═══════════════════════════════════════════════════════════════
# 稳定引用：解析 / 校验 / 归一化（§6）
# ═══════════════════════════════════════════════════════════════


class TestStableRefs:

    def test_ref_kind_closed_set(self):
        assert er.REF_KINDS == ("memory", "skill", "kb", "task", "check", "proposal")

    def test_round_trip_all_six_kinds(self):
        assert er.memory_ref(42) == "memory:42"
        assert er.skill_ref("deploy-preflight", DIGEST_A) == f"skill:deploy-preflight@{DIGEST_A}"
        assert er.kb_ref(PROJECT, "decisions/x.md", 12) == f"kb:{PROJECT}:decisions/x.md:12"
        assert er.kb_ref(PROJECT, "decisions/x.md") == f"kb:{PROJECT}:decisions/x.md"
        assert er.task_ref("ISSUE-12") == "task:ISSUE-12"
        assert er.task_ref("123") == "task:123"
        assert er.check_ref_for("tests/test_deploy.py", "test_preflight") == (
            "check:tests/test_deploy.py::test_preflight"
        )
        assert er.proposal_ref(7) == "proposal:7"
        for raw in (
            "memory:42",
            f"skill:deploy-preflight@{DIGEST_A}",
            f"kb:{PROJECT}:decisions/x.md:12",
            "task:ISSUE-12",
            "check:tests/test_deploy.py::test_preflight",
            "proposal:7",
        ):
            parsed = er.parse_ref(raw)
            assert parsed.raw == raw
            assert er.validate_ref(raw) == raw

    def test_parse_shapes(self):
        mem = er.parse_ref("memory:42")
        assert mem.kind == "memory" and mem.id == "42"
        skill = er.parse_ref(f"skill:deploy-preflight@{DIGEST_A}")
        assert skill.name == "deploy-preflight" and skill.revision == DIGEST_A
        kb = er.parse_ref(f"kb:{PROJECT}:decisions/x.md:12")
        assert kb.project_id == PROJECT and kb.path == "decisions/x.md" and kb.line == 12
        bare_kb = er.parse_ref(f"kb:{PROJECT}:decisions/x.md")
        assert bare_kb.line is None
        check = er.parse_ref("check:scripts/preflight.sh::deploy_check")
        assert check.path == "scripts/preflight.sh" and check.name == "deploy_check"
        task = er.parse_ref("task:123")
        assert task.id == "123"

    def test_validate_ref_normalises_whitespace_and_case(self):
        assert er.validate_ref("  skill:deploy-preflight@ABCDEF1234567890 ") == (
            "skill:deploy-preflight@abcdef1234567890"
        )
        assert er.validate_ref(" Memory:42 ") == "memory:42"
        assert er.validate_ref(f"kb:{PROJECT}:decisions/x.md:012") == f"kb:{PROJECT}:decisions/x.md:12"

    def test_invalid_refs_raise(self):
        bad = [
            "",
            "nocolon",
            "planet:1",
            "memory:abc",
            "memory:",
            "proposal:-1",
            "task:/etc/passwd",
            "skill:deploy-preflight",  # 缺 @revision
            "skill:deploy-preflight@",
            "skill:Bad_Name@abcdef1234567890",
            "skill:deploy-preflight@zzz",
            f"kb:{PROJECT}",  # 缺 path
            f"kb:{PROJECT}:",
            f"kb:{PROJECT}:decisions/x.md:0",
            "check:tests/test_deploy.py",  # 缺 ::
            "check:tests/test_deploy.py::",
            "check: ::name",
            "x" * (LIMIT_REF + 1) + ":1",
        ]
        for raw in bad:
            with pytest.raises(ValueError):
                er.validate_ref(raw)

    def test_ref_length_capped(self):
        long_path = "a/" * 200 + "x.md"
        assert len(er.kb_ref(PROJECT, long_path[:100])) <= LIMIT_REF
        with pytest.raises(ValueError):
            er.validate_ref(f"kb:{PROJECT}:" + "a" * LIMIT_REF)


# ═══════════════════════════════════════════════════════════════
# 归属判定：§6 判定顺序 + 归属表每行各一例
# ═══════════════════════════════════════════════════════════════


class TestDestinationResolution:

    def test_destination_order_constant(self):
        assert er.DESTINATION_ORDER == ("check", "task_record", "skill", "memory", "kb", "none")

    def test_check_row_priority_and_explicit_check_ref(self):
        # ① 可可靠防住 ⇒ check（即使文本像程序 / 前提）
        assert (
            er.infer_destination(
                claim_kind="behavioral",
                signal_kind="high_impact_incident",
                verification="verified",
                text=_deploy_text(),
            )
            == "check"
        )
        # 显式 check_ref ⇒ check
        assert (
            er.infer_destination(
                claim_kind="preference",
                signal_kind="correction",
                verification="intent",
                check_ref="check:tests/test_deploy.py::test_preflight",
                text="我更喜欢在部署前先跑一条检查",
            )
            == "check"
        )

    def test_skill_row_needs_reusable_procedure(self):
        assert (
            er.infer_destination(
                claim_kind="behavioral",
                signal_kind="correction",
                verification="verified",
                text=_deploy_text(),
            )
            == "skill"
        )
        # 没有分支 / 停止条件 / 验证步骤的纯事实断言 ⇒ 不是 skill
        assert (
            er.infer_destination(
                claim_kind="behavioral",
                signal_kind="correction",
                verification="verified",
                text="发布脚本在 0.7.4 上会跳过冒烟测试",
            )
            == "kb"
        )

    def test_memory_row_for_intent_and_premise(self):
        # 偏好 / 设计意图 ⇒ memory
        assert (
            er.infer_destination(
                claim_kind="preference",
                signal_kind="correction",
                verification="intent",
                text="我更喜欢用 pytest 而不是 unittest",
            )
            == "memory"
        )
        # 稳定决策前提（约定 / 一律）⇒ memory
        assert (
            er.infer_destination(
                claim_kind="behavioral",
                signal_kind="correction",
                verification="verified",
                text="以后都不要再提交 .venv 目录，这是长期约定",
            )
            == "memory"
        )

    def test_kb_row_for_case_and_evidence(self):
        assert (
            er.infer_destination(
                claim_kind="behavioral",
                signal_kind="correction",
                verification="verified",
                text="事故复盘：切换项目时丢字段，被否决的方案是整表拷贝",
            )
            == "kb"
        )

    def test_task_record_row_for_transient_progress(self):
        assert (
            er.infer_destination(
                claim_kind="behavioral",
                signal_kind="correction",
                verification="verified",
                text="本轮任务进度 60%，下一步补测试",
            )
            == "task_record"
        )
        # 瞬时进度不进记忆 / 技能：即使主张写成 intent / 程序也不行
        assert (
            er.infer_destination(
                claim_kind="design_intent",
                signal_kind="correction",
                verification="intent",
                text="本轮已完成接口改造，剩余 2 个用例",
            )
            == "task_record"
        )
        assert (
            er.infer_destination(
                claim_kind="behavioral",
                signal_kind="correction",
                verification="verified",
                procedure=True,
                transient=True,
                text=_deploy_text(),
            )
            == "task_record"
        )

    def test_none_row_and_empty_text(self):
        assert (
            er.infer_destination(
                claim_kind="behavioral",
                signal_kind="correction",
                verification="verified",
                case_based=False,
                text="今天天气不错",
            )
            == "none"
        )
        assert (
            er.infer_destination(
                claim_kind="behavioral",
                signal_kind="correction",
                verification="verified",
                text="   ",
            )
            == "none"
        )

    def test_invalid_closed_sets_raise(self):
        with pytest.raises(ValueError):
            er.infer_destination(claim_kind="rumour", signal_kind="correction")
        with pytest.raises(ValueError):
            er.infer_destination(claim_kind="behavioral", signal_kind="chitchat")
        with pytest.raises(ValueError):
            er.infer_destination(
                claim_kind="behavioral", signal_kind="correction", verification="maybe"
            )


# ═══════════════════════════════════════════════════════════════
# 可见搜索：只搜调用者可见材料（§7.1）
# ═══════════════════════════════════════════════════════════════


class TestVisibleSearch:

    def test_same_program_two_skills_different_wording_match(self):
        index = er.make_visible_index(
            A, skills=[_deploy_skill_a(), _deploy_skill_b()]
        )
        matches = er.find_matches(index, claim_text=_deploy_text(), kinds=("skill",))
        assert {m.ref for m in matches} == {
            f"skill:deploy-preflight@{DIGEST_A}",
            f"skill:release-guard@{DIGEST_B}",
        }

    def test_skill_layers_l3_l2_l1_all_visible(self):
        rows = [
            _skill_row("alpha-l3", layer="L3-profile", summary="部署前先跑最小代表操作", digest="1" * 16),
            _skill_row("alpha-l2", layer="L2-shared", summary="部署前先跑最小代表操作", digest="2" * 16),
            _skill_row("alpha-l1", layer="L1-builtin", summary="部署前先跑最小代表操作", digest="3" * 16),
            _skill_row("alpha-engine", layer="L1-engine", summary="部署前先跑最小代表操作", digest="4" * 16),
        ]
        index = er.make_visible_index(A, skills=rows)
        assert {s["layer"] for s in index.skills} == set(er.SKILL_LAYERS)
        assert index.scope_limited is False

    def test_foreign_memory_row_is_unreadable_and_marks_scope_limited(self):
        rows = [
            {"id": 1, "profile_id": A, "predicate": "p", "object": "own"},
            {"id": 2, "profile_id": B, "predicate": "p", "object": "other-profile-secret"},
            {"id": 3, "agent_profile": B, "predicate": "p", "object": "other-profile-secret"},
        ]
        index = er.make_visible_index(A, memories=rows)
        assert [m["id"] for m in index.memories] == ["1"]
        assert index.scope_limited is True
        assert all("other-profile-secret" not in m["object"] for m in index.memories)

    def test_foreign_l3_skill_and_kb_hit_are_filtered(self):
        rows = [
            _skill_row("mine", layer="L3-profile", summary="x", digest="5" * 16, profile_id=A),
            _skill_row("theirs", layer="L3-profile", summary="x", digest="6" * 16, profile_id=B),
            # L2 共享层即使记着发布者 profile 也照常可见（只读比较面）
            _skill_row("shared", layer="L2-shared", summary="x", digest="8" * 16, profile_id=B),
        ]
        index = er.make_visible_index(A, skills=rows)
        assert [s["name"] for s in index.skills] == ["mine", "shared"]
        assert index.scope_limited is True

        kb_hits = [
            {"project_id": PROJECT, "path": "decisions/x.md", "line": 3, "text": "bound"},
            {"project_id": "other-proj", "path": "decisions/y.md", "line": 9, "text": "unbound"},
        ]
        index = er.make_visible_index(A, project_ids=[PROJECT], kb_hits=kb_hits)
        assert [h["path"] for h in index.kb_hits] == ["decisions/x.md"]
        assert index.scope_limited is True

    def test_task_records_only_current_profile_or_bound_project(self):
        tasks = [
            {"task_id": "1", "profile_id": A, "summary": "own"},
            {"task_id": "2", "project_id": PROJECT, "summary": "bound project"},
            {"task_id": "3", "profile_id": B, "project_id": "other-proj", "summary": "foreign"},
        ]
        index = er.make_visible_index(A, project_ids=[PROJECT], tasks=tasks)
        assert {t["ref"] for t in index.tasks} == {"task:1", "task:2"}
        assert index.scope_limited is True

    def test_empty_profile_fails_closed_and_calls_no_searcher(self):
        calls: list[str] = []

        def spy(name):
            def run(query):
                calls.append(name)
                return []

            return run

        index = er.collect_visible(
            "",
            query="x",
            project_ids=[PROJECT],
            searchers={
                "memory": spy("memory"),
                "skills": spy("skills"),
                "kb": spy("kb"),
                "tasks": spy("tasks"),
                "checks": spy("checks"),
            },
        )
        assert index.profile_id == ""
        assert index.scope_limited is True
        assert (index.memories, index.skills, index.kb_hits, index.tasks, index.checks) == (
            (),
            (),
            (),
            (),
            (),
        )
        assert calls == []

    def test_no_project_binding_skips_kb_task_check_searchers(self):
        calls: list[str] = []

        def spy(name):
            def run(query):
                calls.append(name)
                return []

            return run

        er.collect_visible(
            A,
            query="deploy",
            project_ids=(),
            searchers={
                "memory": spy("memory"),
                "skills": spy("skills"),
                "kb": spy("kb"),
                "tasks": spy("tasks"),
                "checks": spy("checks"),
            },
        )
        assert calls == ["memory", "skills"]

    def test_bound_project_runs_project_searchers(self):
        calls: list[str] = []

        def spy(name, rows):
            def run(query):
                calls.append(name)
                return rows

            return run

        index = er.collect_visible(
            A,
            query="deploy",
            project_ids=[PROJECT],
            searchers={
                "kb": spy(
                    "kb",
                    [{"project_id": PROJECT, "path": "decisions/x.md", "line": 4, "text": "部署前先跑最小代表操作"}],
                ),
                "checks": spy(
                    "checks",
                    [{"path": "tests/test_deploy.py", "name": "test_preflight", "summary": "部署前先跑最小代表操作"}],
                ),
            },
        )
        assert calls == ["kb", "checks"]
        assert [h["ref"] for h in index.kb_hits] == [f"kb:{PROJECT}:decisions/x.md:4"]
        assert [c["ref"] for c in index.checks] == ["check:tests/test_deploy.py::test_preflight"]

    def test_unknown_searcher_raises(self):
        with pytest.raises(ValueError):
            er.collect_visible(A, searchers={"vectors": lambda q: []})

    def test_skill_row_requires_revision_digest_and_known_layer(self):
        with pytest.raises(ValueError):
            er.make_visible_index(A, skills=[{"name": "x", "layer": "L3-profile"}])
        with pytest.raises(ValueError):
            er.make_visible_index(A, skills=[{"name": "x", "layer": "L9", "revision_digest": DIGEST_A}])


# ═══════════════════════════════════════════════════════════════
# 六动作：merge / update / reference / supersede / create / decline
# ═══════════════════════════════════════════════════════════════


class TestCompareActions:

    def _behavioral(self, text=None, *, verified=True, **kwargs):
        """行为断言：权威命令证据 → verified。"""
        text = text or _deploy_text()
        evidence = kwargs.pop("evidence", [_command_ref()])
        return er.review_claim(
            {"claim_kind": "behavioral", "text": text},
            evidence=evidence,
            now=NOW,
            **kwargs,
        )

    def test_same_program_two_skills_merge_picks_canonical_and_keeps_version_limit(self):
        index = er.make_visible_index(A, skills=[_deploy_skill_a(), _deploy_skill_b()])
        comparison = er.compare(
            profile_id=A,
            review=self._behavioral(),
            signal_kind="correction",
            index=index,
            procedure=True,
        )
        assert comparison.destination == "skill"
        assert comparison.action == "merge"
        # canonical = 共享层通用技能（无版本限定）
        assert comparison.target_ref == f"skill:deploy-preflight@{DIGEST_A}"
        # 另一处改成 reference
        assert comparison.references == (f"skill:release-guard@{DIGEST_B}",)
        assert set(comparison.target_refs) == {
            f"skill:deploy-preflight@{DIGEST_A}",
            f"skill:release-guard@{DIGEST_B}",
        }
        # 版本特例保留限定，不扩散为通用规则
        assert comparison.versions == {"framework": ">=0.7.0,<0.8.0"}
        assert "release-guard" in comparison.proposed_change
        assert "deploy-preflight" in comparison.proposed_change

    def test_choose_canonical_prefers_general_shared_skill(self):
        index = er.make_visible_index(A, skills=[_deploy_skill_a(), _deploy_skill_b()])
        matches = er.find_matches(index, claim_text=_deploy_text(), kinds=("skill",))
        canonical, others = er.choose_canonical(matches)
        assert canonical.name == "deploy-preflight"
        assert [m.name for m in others] == ["release-guard"]

    def test_single_skill_equivalent_is_reference_without_new_proposal(self):
        index = er.make_visible_index(A, skills=[_deploy_skill_a()])
        comparison = er.compare(
            profile_id=A,
            review=self._behavioral(),
            signal_kind="correction",
            index=index,
            procedure=True,
        )
        assert comparison.action == "reference"
        assert comparison.target_ref == f"skill:deploy-preflight@{DIGEST_A}"
        assert comparison.references == (f"skill:deploy-preflight@{DIGEST_A}",)
        assert comparison.proposed_change == ""

    def test_single_skill_with_explicit_change_is_update(self):
        index = er.make_visible_index(A, skills=[_deploy_skill_a()])
        comparison = er.compare(
            profile_id=A,
            review=self._behavioral(),
            signal_kind="correction",
            index=index,
            procedure=True,
            proposed_change="补充停止条件：版本查询通过后仍需跑最小代表操作",
        )
        assert comparison.action == "update"
        assert comparison.target_ref == f"skill:deploy-preflight@{DIGEST_A}"
        assert "停止条件" in comparison.proposed_change

    def test_contradicted_skill_is_superseded(self):
        index = er.make_visible_index(A, skills=[_deploy_skill_a()])
        review = er.review_claim(
            {"claim_kind": "behavioral", "text": _deploy_text()},
            evidence=[_command_ref(result="contradicts", exit_code=1)],
            now=NOW,
        )
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="obsolete_assumption",
            index=index,
            procedure=True,
        )
        assert comparison.action == "supersede"
        assert comparison.target_ref == f"skill:deploy-preflight@{DIGEST_A}"

    def test_two_skills_never_create_a_second_program(self):
        index = er.make_visible_index(A, skills=[_deploy_skill_a(), _deploy_skill_b()])
        comparison = er.compare(
            profile_id=A,
            review=self._behavioral(),
            signal_kind="correction",
            index=index,
            procedure=True,
        )
        assert comparison.action not in ("create",)
        assert comparison.destination == "skill"

    def test_explicit_remember_with_equivalent_check_declines_and_references(self):
        index = er.make_visible_index(
            A,
            checks=[
                {
                    "path": "tests/test_deploy.py",
                    "name": "test_preflight",
                    "summary": _deploy_text(),
                }
            ],
        )
        review = er.review_claim(
            {"claim_kind": "preference", "text": "记住：" + _deploy_text()},
            evidence=[_command_ref()],
            now=NOW,
        )
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
            explicit_remember=True,
        )
        assert comparison.action == "decline"
        assert comparison.reason == "equivalent_exists"
        assert comparison.references == ("check:tests/test_deploy.py::test_preflight",)
        assert comparison.target_ref == "check:tests/test_deploy.py::test_preflight"
        assert "不新建" in comparison.rationale
        assert comparison.proposed_change == ""

    def test_explicit_remember_with_equivalent_kb_entry_declines_and_references(self):
        index = er.make_visible_index(
            A,
            project_ids=[PROJECT],
            kb_hits=[
                {
                    "project_id": PROJECT,
                    "path": "decisions/deploy-preflight.md",
                    "line": 7,
                    "text": _deploy_text(),
                }
            ],
        )
        review = er.review_claim(
            {"claim_kind": "preference", "text": "记住：" + _deploy_text()},
            evidence=[_command_ref()],
            now=NOW,
        )
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
            explicit_remember=True,
        )
        assert comparison.action == "decline"
        assert comparison.reason == "equivalent_exists"
        assert comparison.references == (f"kb:{PROJECT}:decisions/deploy-preflight.md:7",)
        assert comparison.scope_limited is False

    def test_explicit_remember_without_equivalence_creates_memory(self):
        index = er.make_visible_index(A)
        review = er.review_claim(
            {"claim_kind": "preference", "text": "我更喜欢在部署前先跑一条检查"},
            evidence=[_command_ref()],
            now=NOW,
        )
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
            explicit_remember=True,
        )
        assert comparison.destination == "memory"
        assert comparison.action == "create"
        assert comparison.references == ()

    def test_existing_equivalent_check_is_referenced_not_recreated(self):
        index = er.make_visible_index(
            A,
            checks=[
                {
                    "path": "tests/test_deploy.py",
                    "name": "test_preflight",
                    "summary": _deploy_text(),
                }
            ],
        )
        comparison = er.compare(
            profile_id=A,
            review=self._behavioral(),
            signal_kind="high_impact_incident",
            index=index,
        )
        assert comparison.destination == "check"
        assert comparison.action == "reference"
        assert comparison.target_ref == "check:tests/test_deploy.py::test_preflight"

    def test_new_check_is_created_when_none_exists(self):
        index = er.make_visible_index(A, checks=[])
        comparison = er.compare(
            profile_id=A,
            review=self._behavioral(),
            signal_kind="high_impact_incident",
            index=index,
            check_ref="check:scripts/preflight.sh::deploy_smoke",
        )
        assert comparison.destination == "check"
        assert comparison.action == "create"
        assert comparison.target_ref == "check:scripts/preflight.sh::deploy_smoke"
        assert comparison.proposed_change.startswith("add a deterministic check")

    def test_existing_check_plus_explicit_check_ref_is_referenced(self):
        index = er.make_visible_index(
            A,
            checks=[
                {
                    "path": "scripts/preflight.sh",
                    "name": "deploy_smoke",
                    "summary": _deploy_text(),
                }
            ],
        )
        comparison = er.compare(
            profile_id=A,
            review=self._behavioral(),
            signal_kind="high_impact_incident",
            index=index,
            check_ref="check:scripts/preflight.sh::deploy_smoke",
        )
        assert comparison.action == "reference"
        assert comparison.target_ref == "check:scripts/preflight.sh::deploy_smoke"
        assert comparison.references == ("check:scripts/preflight.sh::deploy_smoke",)

    def test_memory_equivalent_is_referenced(self):
        index = er.make_visible_index(
            A,
            memories=[
                {
                    "id": 11,
                    "profile_id": A,
                    "predicate": "user_prefers_tool",
                    "object": "pytest 而不是 unittest",
                }
            ],
        )
        review = er.review_claim(
            {"claim_kind": "preference", "text": "我更喜欢用 pytest 而不是 unittest"},
            evidence=[_command_ref()],
            now=NOW,
        )
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
        )
        assert comparison.destination == "memory"
        assert comparison.action == "reference"
        assert comparison.target_ref == "memory:11"

    def test_memory_with_change_is_updated(self):
        index = er.make_visible_index(
            A,
            memories=[
                {
                    "id": 11,
                    "profile_id": A,
                    "predicate": "user_prefers_tool",
                    "object": "pytest 而不是 unittest",
                }
            ],
        )
        review = er.review_claim(
            {"claim_kind": "preference", "text": "我更喜欢用 pytest 而不是 unittest"},
            evidence=[_command_ref()],
            now=NOW,
        )
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
            proposed_change="补充：CI 用 -q 模式",
        )
        assert comparison.action == "update"
        assert comparison.target_ref == "memory:11"

    def test_memory_is_created_when_nothing_equivalent(self):
        index = er.make_visible_index(A)
        review = er.review_claim(
            {"claim_kind": "preference", "text": "我更喜欢用 pytest 而不是 unittest"},
            evidence=[_command_ref()],
            now=NOW,
        )
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
        )
        assert comparison.destination == "memory"
        assert comparison.action == "create"
        assert comparison.proposed_change

    def test_kb_without_project_binding_declines(self):
        index = er.make_visible_index(A)  # 无 project_ids
        review = self._behavioral("事故复盘：切换项目时丢字段，被否决的方案是整表拷贝")
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
        )
        assert comparison.destination == "kb"
        assert comparison.action == "decline"
        assert comparison.reason == "no_project_binding"
        assert comparison.scope_limited is True
        assert comparison.proposed_change == ""
        # 拒绝不产生写入 ⇒ 不挂审批标记，也不带共享材料
        assert comparison.requires_approval is False
        assert comparison.shared == {}

    def test_kb_with_bound_project_creates_entry(self):
        index = er.make_visible_index(A, project_ids=[PROJECT])
        review = self._behavioral("事故复盘：切换项目时丢字段，被否决的方案是整表拷贝")
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
        )
        assert comparison.destination == "kb"
        assert comparison.action == "create"
        assert comparison.scope_limited is False
        # 写进项目 KB 是「私有 → 项目」的扩权面 ⇒ 标 KB 收件箱审批，且只带脱敏摘要
        assert comparison.requires_approval is True
        assert comparison.approval_kind == "kb_inbox"
        assert comparison.sanitized is True
        assert comparison.shared["refs"] == []
        assert comparison.shared["summary"]

    def test_kb_equivalent_hit_is_referenced(self):
        case = "事故复盘：切换项目时丢字段，被否决的方案是整表拷贝"
        index = er.make_visible_index(
            A,
            project_ids=[PROJECT],
            kb_hits=[{"project_id": PROJECT, "path": "issues/drop-columns.md", "line": 2, "text": case}],
        )
        review = self._behavioral(case)
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
        )
        assert comparison.action == "reference"
        assert comparison.target_ref == f"kb:{PROJECT}:issues/drop-columns.md:2"

    def test_transient_progress_goes_to_task_record_only(self):
        index = er.make_visible_index(A, skills=[_deploy_skill_a()])
        review = self._behavioral("本轮任务进度 60%，下一步补测试")
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
        )
        assert comparison.destination == "task_record"
        assert comparison.action == "create"
        assert comparison.destination not in ("memory", "skill")
        assert "task record" in comparison.rationale

    def test_none_destination_declines_with_reason(self):
        index = er.make_visible_index(A)
        review = self._behavioral("今天天气不错")
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
            case_based=False,
        )
        assert comparison.destination == "none"
        assert comparison.action == "decline"
        assert comparison.reason == "no_value"

    def test_behavioral_claim_without_evidence_declines(self):
        index = er.make_visible_index(A)
        review = er.review_claim(
            {"claim_kind": "behavioral", "text": _deploy_text()}, evidence=[], now=NOW
        )
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
            procedure=True,
        )
        assert comparison.action == "decline"
        assert comparison.reason == "no_evidence"

    def test_scope_limited_never_creates(self):
        # 可能有对调用者不可见的资产（scope_limited）⇒ 不出 create
        index = er.make_visible_index(
            A,
            memories=[{"id": 1, "profile_id": B, "predicate": "p", "object": "q"}],
            skills=[_skill_row("hidden", layer="L3-profile", summary="x", digest="7" * 16, profile_id=B)],
        )
        assert index.scope_limited is True
        for review, kwargs in (
            (self._behavioral(), {"procedure": True}),
            (
                er.review_claim(
                    {"claim_kind": "preference", "text": "我更喜欢用 pytest 而不是 unittest"},
                    evidence=[_command_ref()],
                    now=NOW,
                ),
                {},
            ),
            (self._behavioral(), {"signal_kind": "high_impact_incident"}),
        ):
            signal_kind = kwargs.pop("signal_kind", "correction")
            comparison = er.compare(
                profile_id=A,
                review=review,
                signal_kind=signal_kind,
                index=index,
                **kwargs,
            )
            assert comparison.action == "decline"
            assert comparison.reason == "scope_limited"
            assert comparison.scope_limited is True
            assert comparison.proposed_change == ""

    def test_action_override_is_respected(self):
        index = er.make_visible_index(A)
        comparison = er.compare(
            profile_id=A,
            review=self._behavioral(),
            signal_kind="correction",
            index=index,
            procedure=True,
            action="decline",
        )
        assert comparison.action == "decline"
        assert comparison.destination == "skill"


# ═══════════════════════════════════════════════════════════════
# 审批标记 / 共享脱敏 / 有界字段（§7.2 / §8.2）
# ═══════════════════════════════════════════════════════════════


class TestApprovalAndSanitisation:

    def _behavioral(self, text=None, *, evidence=None):
        return er.review_claim(
            {"claim_kind": "behavioral", "text": text or _deploy_text()},
            evidence=evidence if evidence is not None else [_command_ref()],
            now=NOW,
        )

    def test_l3_to_l2_skill_requires_promotion_approval(self):
        index = er.make_visible_index(A, skills=[_deploy_skill_a()])
        comparison = er.compare(
            profile_id=A,
            review=self._behavioral(),
            signal_kind="correction",
            index=index,
            procedure=True,
            requested_scope="shared",
        )
        assert comparison.requires_approval is True
        assert comparison.approval_kind == "skill_promotion"
        assert comparison.requested_scope == "shared"
        assert comparison.sanitized is True

    def test_private_scope_memory_needs_no_approval(self):
        index = er.make_visible_index(A)
        review = er.review_claim(
            {"claim_kind": "preference", "text": "我更喜欢用 pytest 而不是 unittest"},
            evidence=[_command_ref()],
            now=NOW,
        )
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
        )
        assert comparison.requires_approval is False
        assert comparison.approval_kind == ""
        assert comparison.requested_scope == "private"
        assert comparison.sanitized is False

    def test_private_to_kb_marks_kb_inbox_approval_and_redacts(self):
        index = er.make_visible_index(A, project_ids=[PROJECT])
        secret_text = "事故复盘：切换项目时丢字段；私有会话里说 " + _FAKE_SECRET + " 与 " + "f" * 32
        review = self._behavioral(secret_text, evidence=[_memory_ref(), _command_ref()])
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
        )
        assert comparison.destination == "kb"
        assert comparison.requires_approval is True
        assert comparison.approval_kind == "kb_inbox"
        assert comparison.requested_scope == "project"
        assert comparison.sanitized is True
        assert comparison.shared["summary"]
        assert "_FAKE_SECRET" not in comparison.shared["summary"]
        assert "f" * 32 not in comparison.shared["summary"]
        assert "_FAKE_SECRET" not in comparison.proposed_change
        assert "_FAKE_SECRET" not in comparison.rationale
        # 私有证据降级成 private:<digest8>，别的 profile 解析不到
        evidence = comparison.shared["evidence"]
        private_items = [item for item in evidence if item["kind"] == "private"]
        assert private_items and private_items[0]["ref"].startswith("private:")
        assert "session digest" not in private_items[0]["ref"]
        # 命令证据保留引用 + 最小代表操作
        commands = [item for item in evidence if item["kind"] == "command"]
        assert commands and commands[0]["ref"] == "deploy --dry-run"
        assert commands[0]["operation"] == "deploy --dry-run"
        # 共享部分的证据条只带引用 + 摘要
        for item in evidence:
            assert "snippet" not in item and "text" not in item and "excerpt" not in item

    def test_shared_redaction_strips_code_fences_and_long_excerpts(self):
        fenced = "事故复盘：\n```python\nprint('private conversation body')\n```\n" + "长引用：" + "「" + "会话原文" * 30 + "」"
        redacted = er.redact_for_shared(fenced)
        assert "```" not in redacted
        assert "print('private conversation body')" not in redacted
        assert "会话原文" * 30 not in redacted
        assert er.redact_for_shared("token=abcdef123456") == "token=<redacted>"
        assert er.redact_for_shared(_FAKE_KEY2) == "<secret>"

    def test_proposed_change_is_bounded(self):
        index = er.make_visible_index(A, project_ids=[PROJECT])
        review = self._behavioral("x" * 50, evidence=[_command_ref()])
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
            proposed_change="长" * (LIMIT_PROPOSED_CHANGE + 500),
        )
        assert len(comparison.proposed_change) <= LIMIT_PROPOSED_CHANGE
        assert len(comparison.shared["summary"]) <= LIMIT_PROPOSED_CHANGE

    def test_public_evidence_item_whitelists_keys(self):
        item = er.public_evidence_item(
            {
                "kind": "command",
                "ref": "deploy --dry-run",
                "operation": "deploy --dry-run",
                "exit_code": 0,
                "result": "supports",
                "authoritative": True,
                "digest": "d1",
                "snippet": "raw output that must not leak",
                "text": "raw text",
            }
        )
        assert set(item) == {
            "kind",
            "ref",
            "operation",
            "exit_code",
            "result",
            "authoritative",
            "digest",
        }
        assert "snippet" not in item and "text" not in item


# ═══════════════════════════════════════════════════════════════
# 门：空 profile / 跨 profile / 索引归属（§7.1 / §8.2）
# ═══════════════════════════════════════════════════════════════


class TestProfileBoundaries:

    def _review(self):
        return er.review_claim(
            {"claim_kind": "preference", "text": "我更喜欢用 pytest 而不是 unittest"},
            evidence=[_command_ref()],
            now=NOW,
        )

    def test_empty_profile_compare_is_refused(self):
        with pytest.raises(ProfileScopeError):
            er.compare(profile_id="", review=self._review(), signal_kind="correction")

    def test_empty_profile_index_is_empty_and_scope_limited(self):
        index = er.make_visible_index(
            "",
            project_ids=[PROJECT],
            memories=[{"id": 1, "profile_id": A, "predicate": "p", "object": "q"}],
            skills=[_deploy_skill_a()],
            kb_hits=[{"project_id": PROJECT, "path": "decisions/x.md", "line": 1, "text": "t"}],
            tasks=[{"task_id": "1", "profile_id": A, "summary": "t"}],
        )
        assert index.profile_id == ""
        assert index.scope_limited is True
        assert index.memories == () and index.skills == () and index.kb_hits == ()
        assert index.tasks == () and index.checks == ()

    def test_cross_profile_index_is_refused(self):
        other_index = er.make_visible_index(B, memories=[{"id": 1, "profile_id": B, "predicate": "p", "object": "q"}])
        with pytest.raises(ProfileScopeError):
            er.compare(
                profile_id=A,
                review=self._review(),
                signal_kind="correction",
                index=other_index,
            )

    def test_cross_profile_private_material_is_not_searchable(self):
        other = er.make_visible_index(
            B,
            memories=[
                {
                    "id": 9,
                    "profile_id": B,
                    "predicate": "user_prefers_tool",
                    "object": "pytest 而不是 unittest",
                }
            ],
        )
        # A 建索引时只给自己的身体材料 ⇒ 看不到 B 的私有记忆
        mine = er.make_visible_index(
            A,
            memories=[{"id": 10, "profile_id": A, "predicate": "unrelated", "object": "别的偏好"}],
        )
        assert mine.memories == (
            {
                "id": "10",
                "ref": "memory:10",
                "predicate": "unrelated",
                "object": "别的偏好",
                "text": "",
                "scope": "agent",
                "status": "active",
            },
        )
        comparison = er.compare(
            profile_id=A,
            review=self._review(),
            signal_kind="correction",
            index=mine,
        )
        # 搜不到 B 的记忆 ⇒ 不会 reference "memory:9"
        assert comparison.action == "create"
        assert all("memory:9" not in ref for ref in comparison.references)
        # B 自己的索引里确实有这条记忆（证明「看不到」是过滤，不是不存在）
        assert [m["ref"] for m in other.memories] == ["memory:9"]
        assert er.find_matches(mine, claim_text=self._review().claim_text, kinds=("memory",)) == []
        # 拿 B 的索引给 A 用 ⇒ 跨 profile 读被拒
        with pytest.raises(ProfileScopeError):
            er.compare(
                profile_id=A,
                review=self._review(),
                signal_kind="correction",
                index=other,
            )


# ═══════════════════════════════════════════════════════════════
# review(index=...) 接线：走比较路径，decline 进 declined
# ═══════════════════════════════════════════════════════════════


class TestReviewIntegration:

    def test_review_with_index_uses_compare_and_produces_proposal(self):
        index = er.make_visible_index(A, project_ids=[PROJECT])
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "correction",
                    "observations": 1,
                    "claims": [
                        {
                            "claim_kind": "preference",
                            "text": "我更喜欢用 pytest 而不是 unittest",
                            "evidence": [_command_ref()],
                        }
                    ],
                }
            ],
            index=index,
            now=NOW,
        )
        assert len(result.proposals) == 1
        proposal = result.proposals[0]
        assert proposal["destination"] == "memory"
        assert proposal["action"] == "create"
        assert proposal["comparison"]["action"] == "create"

    def test_review_with_index_references_existing_memory(self):
        index = er.make_visible_index(
            A,
            memories=[
                {
                    "id": 7,
                    "profile_id": A,
                    "predicate": "user_prefers_tool",
                    "object": "pytest 而不是 unittest",
                }
            ],
        )
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "correction",
                    "observations": 1,
                    "claims": [
                        {
                            "claim_kind": "preference",
                            "text": "我更喜欢用 pytest 而不是 unittest",
                            "evidence": [_command_ref()],
                        }
                    ],
                }
            ],
            index=index,
            now=NOW,
        )
        assert len(result.proposals) == 1
        proposal = result.proposals[0]
        assert proposal["action"] == "reference"
        assert proposal["target_ref"] == "memory:7"
        assert proposal["references"] == ["memory:7"]

    def test_review_with_scope_limited_index_declines_not_creates(self):
        index = er.make_visible_index(
            A,
            memories=[{"id": 1, "profile_id": B, "predicate": "p", "object": "q"}],
        )
        assert index.scope_limited is True
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "correction",
                    "observations": 1,
                    "claims": [
                        {
                            "claim_kind": "preference",
                            "text": "我更喜欢用 pytest 而不是 unittest",
                            "evidence": [_command_ref()],
                        }
                    ],
                }
            ],
            index=index,
            now=NOW,
        )
        assert result.proposals == ()
        assert len(result.declined) == 1
        declined = result.declined[0]
        assert declined["action"] == "decline"
        assert declined["scope_limited"] is True
        assert declined["comparison"]["reason"] == "scope_limited"
        assert result.quiet is False

    def test_review_without_index_keeps_m2_behaviour(self):
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "correction",
                    "observations": 1,
                    "claims": [
                        {
                            "claim_kind": "behavioral",
                            "text": "这个工具的版本查询能通过",
                            "evidence": [_command_ref()],
                        }
                    ],
                }
            ],
            now=NOW,
        )
        assert len(result.proposals) == 1
        assert result.proposals[0]["destination"] == "kb"
        assert result.proposals[0]["action"] == "create"
        assert "comparison" not in result.proposals[0]

    def test_review_with_cross_profile_index_raises(self):
        index = er.make_visible_index(B)
        with pytest.raises(ProfileScopeError):
            er.review(
                profile_id=A,
                signals=[
                    {
                        "signal_kind": "correction",
                        "observations": 1,
                        "claims": [
                            {
                                "claim_kind": "preference",
                                "text": "我更喜欢用 pytest 而不是 unittest",
                                "evidence": [_command_ref()],
                            }
                        ],
                    }
                ],
                index=index,
                now=NOW,
            )

    def test_review_map_coercion_supports_dict_review(self):
        comparison = er.compare(
            profile_id=A,
            review={
                "claim_kind": "preference",
                "claim_text": "我更喜欢用 pytest 而不是 unittest",
                "verification": "intent",
                "evidence": [_command_ref()],
            },
            signal_kind="correction",
            index=er.make_visible_index(A),
        )
        assert comparison.destination == "memory"
        assert comparison.action == "create"

    def test_review_with_invalid_check_ref_is_gated(self):
        result = er.review(
            profile_id=A,
            signals=[
                {
                    "signal_kind": "high_impact_incident",
                    "observations": 1,
                    "claims": [
                        {
                            "claim_kind": "behavioral",
                            "text": "部署前先跑最小代表操作",
                            "evidence": [_command_ref()],
                            "check_ref": "check:not-a-valid-ref",
                        }
                    ],
                }
            ],
            index=er.make_visible_index(A),
            now=NOW,
        )
        assert result.proposals == ()
        assert result.gated and result.gated[0]["reason"] == "invalid_comparison"
        assert result.quiet is True


class TestSupersedePaths:

    def _memory_index(self):
        return er.make_visible_index(
            A,
            memories=[
                {
                    "id": 11,
                    "profile_id": A,
                    "predicate": "user_prefers_tool",
                    "object": "pytest 而不是 unittest",
                }
            ],
        )

    def test_obsolete_assumption_supersedes_memory(self):
        review = er.review_claim(
            {"claim_kind": "preference", "text": "我更喜欢用 pytest 而不是 unittest"},
            evidence=[_command_ref()],
            now=NOW,
        )
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="obsolete_assumption",
            index=self._memory_index(),
        )
        assert comparison.destination == "memory"
        assert comparison.action == "supersede"
        assert comparison.target_ref == "memory:11"
        assert "保留旧记录" in comparison.rationale

    def test_obsolete_assumption_supersedes_kb_entry(self):
        case = "事故复盘：切换项目时丢字段，被否决的方案是整表拷贝"
        index = er.make_visible_index(
            A,
            project_ids=[PROJECT],
            kb_hits=[{"project_id": PROJECT, "path": "issues/drop-columns.md", "line": 2, "text": case}],
        )
        review = er.review_claim(
            {"claim_kind": "behavioral", "text": case},
            evidence=[_command_ref()],
            now=NOW,
        )
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="obsolete_assumption",
            index=index,
        )
        assert comparison.action == "supersede"
        assert comparison.target_ref == f"kb:{PROJECT}:issues/drop-columns.md:2"

    def test_retired_memory_lets_a_new_premise_be_created(self):
        index = er.make_visible_index(
            A,
            memories=[
                {
                    "id": 12,
                    "profile_id": A,
                    "predicate": "user_prefers_tool",
                    "object": "pytest 而不是 unittest",
                    "status": "superseded",
                }
            ],
        )
        review = er.review_claim(
            {"claim_kind": "preference", "text": "我更喜欢用 pytest 而不是 unittest"},
            evidence=[_command_ref()],
            now=NOW,
        )
        comparison = er.compare(
            profile_id=A,
            review=review,
            signal_kind="correction",
            index=index,
        )
        assert comparison.action == "create"
        assert "已退役" in comparison.rationale
