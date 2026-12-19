"""技能校准与追加式版本记录 · Skill calibration and revisions (#105 / L1).

覆盖四动作（keep / rewrite / archive / merge）+ 回滚 + 版本不可覆盖 +
跨 profile / 空 profile fail closed + 写回仅限本 profile L3。

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shepherd.learning.profile_scope import ProfileScopeError
from shepherd.learning.skill_candidates import (
    SkillCandidateDraft,
    SkillCandidateQueue,
    session_digest,
)
from shepherd.learning.skill_promoter import SkillPromoter
from shepherd.learning.skill_revisions import (
    CALIBRATION_ACTIONS,
    apply_calibration_decisions,
    calibrate,
    content_digest,
    list_revisions,
    rollback,
)
from shepherd.skills.loader import skill_names_by_layer

A = "agent-a"
B = "agent-b"


def _setup_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for pid in (A, B):
        (home / "profiles" / pid / "skills").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
    return home


def _l3(home: Path, profile_id: str = A) -> Path:
    return home / "profiles" / profile_id / "skills"


def _skill_text(name: str, body: str = "original body", source_type: str = "generated") -> str:
    return (
        f"---\nname: {name}\ndescription: test skill {name}\n"
        f"metadata:\n  shepherd_category: capability\n  source_type: {source_type}\n"
        f"---\n# {name}\n\n{body}\n"
    )


def _make_skill(root: Path, name: str, body: str = "original body") -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    md = d / "SKILL.md"
    md.write_text(_skill_text(name, body), encoding="utf-8")
    return md


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = _setup_home(tmp_path, monkeypatch)
    return {
        "home": home,
        "db": str(tmp_path / "memory.db"),
        "a_l3": _l3(home, A),
        "b_l3": _l3(home, B),
    }


class TestFourActions:

    def test_actions_are_exactly_the_four_calibration_actions(self):
        assert CALIBRATION_ACTIONS == ("keep", "rewrite", "archive", "merge")

    def test_keep_appends_revision_and_leaves_content(self, env):
        md = _make_skill(env["a_l3"], "skill-a")
        before = md.read_text(encoding="utf-8")

        result = calibrate(
            A, "skill-a", "keep", source="owner", review_run="run-1",
            db_path=env["db"],
        )

        assert result.applied is True and result.revision_id
        assert md.read_text(encoding="utf-8") == before
        revs = list_revisions(A, "skill-a", db_path=env["db"])
        assert [r["action"] for r in revs] == ["keep"]
        assert revs[0]["source"] == "owner"
        assert revs[0]["review_run"] == "run-1"
        assert revs[0]["before_digest"] == revs[0]["after_digest"]
        assert revs[0]["before_digest"] == content_digest(before)

    def test_rewrite_writes_only_to_profile_l3_and_records_digests(self, env):
        md = _make_skill(env["a_l3"], "skill-a", body="old body")
        l2_md = _make_skill(env["home"] / "skills", "skill-a", body="shared body")
        l2_before = l2_md.read_text(encoding="utf-8")

        new_text = _skill_text("skill-a", body="new body")
        result = calibrate(
            A, "skill-a", "rewrite", source="review:run-2", review_run="run-2",
            content=new_text, db_path=env["db"],
        )

        assert result.applied is True
        assert md.read_text(encoding="utf-8") == new_text
        assert l2_md.read_text(encoding="utf-8") == l2_before, "L2 共享层不被写"
        revs = list_revisions(A, "skill-a", db_path=env["db"])
        assert [r["action"] for r in revs] == ["rewrite"]
        assert revs[0]["before_digest"] == content_digest(_skill_text("skill-a", "old body"))
        assert revs[0]["after_digest"] == content_digest(new_text)
        assert revs[0]["before_digest"] != revs[0]["after_digest"]
        assert revs[0]["content_snapshot"] == new_text

    def test_rewrite_rejects_mismatched_name_identity(self, env):
        md = _make_skill(env["a_l3"], "skill-a", body="old body")
        before = md.read_text(encoding="utf-8")

        result = calibrate(
            A, "skill-a", "rewrite", source="owner",
            content=_skill_text("other-skill", body="renamed"),
            db_path=env["db"],
        )

        assert result.applied is False
        assert result.reason == "name-mismatch"
        assert md.read_text(encoding="utf-8") == before
        assert list_revisions(A, "skill-a", db_path=env["db"]) == []

    def test_archive_moves_file_out_of_active_view_without_deleting(self, env):
        md = _make_skill(env["a_l3"], "skill-a", body="keep me")
        original = md.read_text(encoding="utf-8")

        result = calibrate(A, "skill-a", "archive", source="owner", db_path=env["db"])

        assert result.applied is True
        assert not (env["a_l3"] / "skill-a").exists(), "活跃视图里消失"
        archived_md = env["a_l3"] / "_archived" / "skill-a" / "SKILL.md"
        assert archived_md.is_file(), "文件仍在（归档，不是删除）"
        assert archived_md.read_text(encoding="utf-8") == original

        layers = dict(skill_names_by_layer(A))
        assert "skill-a" not in layers["L3-profile"]

        revs = list_revisions(A, "skill-a", db_path=env["db"])
        assert [r["action"] for r in revs] == ["archive"]
        assert revs[0]["detail"]["archived_to"].endswith("_archived/skill-a")
        assert revs[0]["content_snapshot"] == original

    def test_merge_combines_same_profile_l3_skills_and_keeps_trace(self, env):
        _make_skill(env["a_l3"], "target-skill", body="target body")
        _make_skill(env["a_l3"], "source-skill", body="source body")

        result = calibrate(
            A, "target-skill", "merge", source="review:run-3", review_run="run-3",
            merged_sources=["source-skill"], db_path=env["db"],
        )

        assert result.applied is True
        assert result.merged_sources == ["source-skill"]
        merged_text = (env["a_l3"] / "target-skill" / "SKILL.md").read_text(encoding="utf-8")
        assert "target body" in merged_text
        assert "source body" in merged_text
        assert "合并来源" in merged_text and "source-skill" in merged_text

        # 来源技能被归档保留（不删除）
        assert not (env["a_l3"] / "source-skill").exists()
        assert (env["a_l3"] / "_archived" / "source-skill" / "SKILL.md").is_file()

        target_revs = list_revisions(A, "target-skill", db_path=env["db"])
        assert [r["action"] for r in target_revs] == ["merge"]
        trace = target_revs[0]["detail"]["merged_sources"]
        assert trace[0]["name"] == "source-skill"
        assert trace[0]["digest"] == content_digest(
            _skill_text("source-skill", "source body")
        )

        # 来源技能自身也留下「并入何处」的归档记录
        source_revs = list_revisions(A, "source-skill", db_path=env["db"])
        assert [r["action"] for r in source_revs] == ["archive"]
        assert source_revs[0]["detail"]["merged_into"] == "target-skill"
        assert source_revs[0]["detail"]["merged_into_revision"] == target_revs[0]["id"]

    def test_merge_refuses_source_outside_own_profile_l3(self, env):
        _make_skill(env["a_l3"], "target-skill", body="target body")
        _make_skill(env["b_l3"], "foreign-skill", body="foreign")
        _make_skill(env["home"] / "skills", "shared-skill", body="shared")
        target_before = (env["a_l3"] / "target-skill" / "SKILL.md").read_text(
            encoding="utf-8"
        )

        for bad in ("foreign-skill", "shared-skill"):
            result = calibrate(
                A, "target-skill", "merge", source="owner",
                merged_sources=[bad], db_path=env["db"],
            )
            assert result.applied is False
            assert "merge-source-not-in-profile-l3" in result.reason
        assert (env["a_l3"] / "target-skill" / "SKILL.md").read_text(
            encoding="utf-8"
        ) == target_before
        assert list_revisions(A, "target-skill", db_path=env["db"]) == []


class TestRollbackAndAppendOnly:

    @pytest.mark.asyncio
    async def test_rollback_restores_previous_and_appends_record(self, env):
        # 端到端：候选生成 v1 → rewrite v2 → rollback 回 v1（追加，不删历史）
        queue = SkillCandidateQueue(env["db"], min_sessions=3)
        draft = [SkillCandidateDraft("verify-before-commit", "提交前验证", "提交前", 0.9)]
        for i in range(3):
            queue.record(
                draft, digest=session_digest(f"s-{i}", A), profile_id=A, user_id="u1",
            )
        promoter = SkillPromoter(
            profile_id=A, db_path=env["db"], profile_skills_dir=str(env["a_l3"]),
        )
        assert (await promoter.promote_pending()).counts["generated"] == 1

        md = env["a_l3"] / "verify-before-commit" / "SKILL.md"
        v1 = md.read_text(encoding="utf-8")

        v2 = _skill_text("verify-before-commit", body="v2 rewritten body")
        assert calibrate(
            A, "verify-before-commit", "rewrite", source="review:run-4",
            review_run="run-4", content=v2, db_path=env["db"],
        ).applied
        assert md.read_text(encoding="utf-8") == v2

        result = rollback(
            A, "verify-before-commit", source="owner", review_run="run-5",
            db_path=env["db"],
        )
        assert result.applied is True
        assert md.read_text(encoding="utf-8") == v1, "回滚到上一版内容"

        revs = list_revisions(A, "verify-before-commit", db_path=env["db"])
        assert [r["action"] for r in revs] == ["generate", "rewrite", "rollback"]
        assert revs[-1]["detail"]["restored_from_revision"] == revs[0]["id"]
        assert [r["id"] for r in revs] == sorted(r["id"] for r in revs)

        # 再回滚一次：恢复到上一次 rewrite 版本（历史从未被覆盖）
        result2 = rollback(
            A, "verify-before-commit", source="owner", db_path=env["db"],
        )
        assert result2.applied is True
        assert md.read_text(encoding="utf-8") == v2
        revs2 = list_revisions(A, "verify-before-commit", db_path=env["db"])
        assert [r["action"] for r in revs2] == [
            "generate", "rewrite", "rollback", "rollback",
        ]
        # 历史行内容未被修改
        assert revs2[0]["content_snapshot"] == v1
        assert revs2[1]["content_snapshot"] == v2

    def test_rollback_after_archive_restores_active_file(self, env):
        md = _make_skill(env["a_l3"], "skill-a", body="archived body")
        original = md.read_text(encoding="utf-8")
        assert calibrate(
            A, "skill-a", "archive", source="owner", db_path=env["db"]
        ).applied
        assert not (env["a_l3"] / "skill-a").exists()

        result = rollback(A, "skill-a", source="owner", db_path=env["db"])

        assert result.applied is True
        assert (env["a_l3"] / "skill-a" / "SKILL.md").read_text(
            encoding="utf-8"
        ) == original
        # 归档副本未被删除（不物理删除）
        assert (env["a_l3"] / "_archived" / "skill-a" / "SKILL.md").is_file()
        revs = list_revisions(A, "skill-a", db_path=env["db"])
        assert [r["action"] for r in revs] == ["archive", "rollback"]

    def test_rollback_without_previous_revision_is_refused(self, env):
        _make_skill(env["a_l3"], "skill-a")
        result = rollback(A, "skill-a", source="owner", db_path=env["db"])
        assert result.applied is False
        assert result.reason == "no-revisions"

        calibrate(A, "skill-a", "keep", source="owner", db_path=env["db"])
        result = rollback(A, "skill-a", source="owner", db_path=env["db"])
        assert result.applied is False
        assert result.reason == "no-previous-revision"

    def test_rollback_can_target_explicit_revision(self, env):
        md = _make_skill(env["a_l3"], "skill-a", body="v1 body")
        v1 = md.read_text(encoding="utf-8")
        calibrate(A, "skill-a", "keep", source="owner", db_path=env["db"])
        calibrate(
            A, "skill-a", "rewrite", source="owner",
            content=_skill_text("skill-a", body="v2 body"), db_path=env["db"],
        )
        calibrate(
            A, "skill-a", "rewrite", source="owner",
            content=_skill_text("skill-a", body="v3 body"), db_path=env["db"],
        )
        revs = list_revisions(A, "skill-a", db_path=env["db"])
        first_id = revs[0]["id"]
        result = rollback(
            A, "skill-a", source="owner", target_revision_id=first_id,
            db_path=env["db"],
        )
        assert result.applied is True
        assert md.read_text(encoding="utf-8") == v1


class TestCalibrationScope:

    def test_empty_profile_and_cross_profile_fail_closed(self, env):
        _make_skill(env["a_l3"], "skill-a")

        with pytest.raises(ProfileScopeError):
            calibrate("", "skill-a", "keep", source="owner", db_path=env["db"])

        # B 看不到也改不了 A 的 L3 技能（按 profile_id 定位）
        result = calibrate(B, "skill-a", "keep", source="owner", db_path=env["db"])
        assert result.applied is False
        assert result.reason == "skill-not-found-in-profile-l3"
        assert list_revisions(B, "skill-a", db_path=env["db"]) == []
        assert list_revisions(A, "skill-a", db_path=env["db"]) == []

        # 传别的 profile 的目录作落点 ⇒ 拒绝
        with pytest.raises(ProfileScopeError):
            calibrate(
                A, "skill-a", "keep", source="owner", db_path=env["db"],
                profile_skills_dir=str(env["b_l3"]),
            )

    def test_unknown_action_and_missing_source_rejected(self, env):
        _make_skill(env["a_l3"], "skill-a")
        with pytest.raises(ValueError):
            calibrate(A, "skill-a", "delete", source="owner", db_path=env["db"])
        with pytest.raises(ValueError):
            calibrate(A, "skill-a", "keep", source="", db_path=env["db"])

    def test_missing_skill_returns_not_applied(self, env):
        result = calibrate(A, "nope-skill", "keep", source="owner", db_path=env["db"])
        assert result.applied is False
        assert result.reason == "skill-not-found-in-profile-l3"

    def test_batch_calibration_entry_isolates_failures(self, env):
        _make_skill(env["a_l3"], "skill-a")
        _make_skill(env["a_l3"], "skill-b")

        results = apply_calibration_decisions(
            A,
            [
                {"skill_name": "skill-a", "action": "keep"},
                {"skill_name": "missing", "action": "keep"},
                {"skill_name": "skill-b", "action": "bogus"},
                {"skill_name": "skill-b", "action": "archive"},
            ],
            source="review:batch",
            review_run="run-batch",
            db_path=env["db"],
        )

        assert [r.applied for r in results] == [True, False, False, True]
        assert results[1].reason == "skill-not-found-in-profile-l3"
        assert "unsupported calibration action" in results[2].reason
        assert [r["action"] for r in list_revisions(
            A, "skill-a", db_path=env["db"]
        )] == ["keep"]
        assert [r["action"] for r in list_revisions(
            A, "skill-b", db_path=env["db"]
        )] == ["archive"]

    def test_revisions_live_in_memory_db_without_touching_flow_db(self, env, tmp_path):
        _make_skill(env["a_l3"], "skill-a")
        SkillCandidateQueue(env["db"]).pending(profile_id=A)
        calibrate(A, "skill-a", "keep", source="owner", db_path=env["db"])

        conn = sqlite3.connect(env["db"])
        try:
            tables = {
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        finally:
            conn.close()
        assert "skill_revisions" in tables
        assert "skill_promotions" in tables
        assert "skill_candidates" in tables
        assert list(list_revisions(A, "skill-a", db_path=env["db"]))
        assert not (tmp_path / "flow.db").exists()
