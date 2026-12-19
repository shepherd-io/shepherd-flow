"""L2 晋升提名 + owner 显式审批 · Skill promotion nomination & approval (0.3.1 / L2).

多 profile 夹具（controller=C + 普通 profile A/B）锁死保守闭环：

- 默认**不自动晋升**：提名达标只生成待审批请求，不复制任何文件；
- 证据门槛：1 个 profile / 同 profile 重复证据不够；2 个独立 profile 或 2 条独立
  验收证据通过；存在未解决反例阻止；证据不足明确拒绝并留审计；
- 审批人仅 owner/管理员（admin 角色或显式 controller），被提名 profile 不能自批；
- 通过后才复制到共享 L2（保留来源元数据 / 证据引用 / 版本摘要），L3 原件保留；
- 同名冲突不覆盖、拒绝不改动 L2/L3、任何路径都不删除技能；
- 审计全链路可查（nomination / approval / published / conflict / unauthorized）。

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
import yaml

from shepherd.learning import skill_promotion as sp
from shepherd.learning.profile_scope import ProfileScopeError

A = "agent-a"
B = "agent-b"
C = "controller-c"


def _setup_home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    for pid in (A, B, C):
        (home / "profiles" / pid / "skills").mkdir(parents=True, exist_ok=True)
    (home / "data").mkdir(parents=True, exist_ok=True)
    (home / "skills").mkdir(parents=True, exist_ok=True)
    shared = {
        "deployment": {
            "learning_review": {
                "team": {
                    "enabled": True,
                    "controller_profile": C,
                    "interval_hours": 24,
                    "min_evidence": 2,
                }
            }
        }
    }
    (home / "shared.yaml").write_text(yaml.safe_dump(shared), encoding="utf-8")
    for pid in (A, B):
        (home / "profiles" / pid / "profile.yaml").write_text(
            yaml.safe_dump({"profile": {"id": pid, "name": pid}}), encoding="utf-8"
        )
    (home / "profiles" / C / "profile.yaml").write_text(
        yaml.safe_dump(
            {"profile": {"id": C, "name": C}, "role": "platform-admin"}
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
    monkeypatch.delenv("SHEPHERD_FLOW_DB_PATH", raising=False)
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(home / "data" / "memory.db"))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(home / "data" / "flow.db"))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(home / "data" / "runtime.db"))
    return home


def _l3(home: Path, pid: str) -> Path:
    return home / "profiles" / pid / "skills"


def _seed_skill(profile: str, name: str, body: str = "Do the thing.") -> Path:
    d = _l3(Path(__import__("os").environ["SHEPHERD_HOME"]), profile) / name
    d.mkdir(parents=True, exist_ok=True)
    content = (
        "---\n"
        f"name: {name}\n"
        "description: demo skill\n"
        "shepherd_category: capability\n"
        "source_type: generated\n"
        "---\n\n"
        f"# {name}\n\n{body}\n"
    )
    (d / "SKILL.md").write_text(content, encoding="utf-8")
    return d


def _ev(profile: str, *, outcome: str = "success", counterexample: bool = False,
        resolved: bool = False, verification_id: str = "", note: str = "") -> dict:
    item = {
        "profile": profile,
        "recorded_at": "2026-12-19 10:00:00",
        "outcome": outcome,
        "is_counterexample": counterexample,
        "resolved": resolved,
    }
    if verification_id:
        item["verification_id"] = verification_id
    if note:
        item["note"] = note
    return item


def _approval_rows() -> list[dict]:
    import os

    path = os.environ["SHEPHERD_FLOW_DB_PATH"]
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM approval_requests ORDER BY created_at ASC, id ASC"
        ).fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    return [dict(r) for r in rows]


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = _setup_home(tmp_path, monkeypatch)
    return {"home": home}


# ═══════════════════════════════════════════════════════
# 1. 证据门槛（纯函数 + 提名拒绝）
# ═══════════════════════════════════════════════════════


class TestEvidenceGate:

    def test_one_profile_is_not_enough(self):
        verdict = sp.validate_promotion_evidence([_ev(A), _ev(A)], min_evidence=2)
        assert not verdict.ok
        assert verdict.reason == "insufficient-evidence"
        assert verdict.independent_profiles == 1

    def test_same_profile_duplicate_evidence_counts_once(self):
        verdict = sp.validate_promotion_evidence(
            [_ev(A), _ev(A), _ev(A)], min_evidence=2
        )
        assert not verdict.ok
        assert verdict.independent_profiles == 1

    def test_two_independent_profiles_pass(self):
        verdict = sp.validate_promotion_evidence([_ev(A), _ev(B)], min_evidence=2)
        assert verdict.ok
        assert verdict.independent_profiles == 2

    def test_two_independent_verifications_pass(self):
        ev = [
            {**_ev(A, verification_id="v-1"), "profile": ""},
            {**_ev(A, verification_id="v-2"), "profile": ""},
        ]
        verdict = sp.validate_promotion_evidence(ev, min_evidence=2)
        assert verdict.ok
        assert verdict.independent_verifications == 2

    def test_duplicate_verification_id_counts_once(self):
        ev = [
            {**_ev(A, verification_id="v-1"), "profile": ""},
            {**_ev(A, verification_id="v-1"), "profile": ""},
        ]
        verdict = sp.validate_promotion_evidence(ev, min_evidence=2)
        assert not verdict.ok

    def test_unresolved_counterexample_blocks(self):
        ev = [
            _ev(A),
            _ev(B),
            _ev(C, outcome="failure", counterexample=True, resolved=False),
        ]
        verdict = sp.validate_promotion_evidence(ev, min_evidence=2)
        assert not verdict.ok
        assert verdict.reason == "unresolved-counterexample"

    def test_resolved_counterexample_does_not_block(self):
        ev = [
            _ev(A),
            _ev(B),
            _ev(C, outcome="failure", counterexample=True, resolved=True),
        ]
        verdict = sp.validate_promotion_evidence(ev, min_evidence=2)
        assert verdict.ok

    def test_invalid_or_empty_evidence_rejected(self):
        assert not sp.validate_promotion_evidence([], min_evidence=2).ok
        bad = [{"profile": A}]  # 缺时间/结果
        verdict = sp.validate_promotion_evidence(bad, min_evidence=2)
        assert not verdict.ok
        assert verdict.reason == "invalid-evidence"

    def test_threshold_configurable(self):
        ev = [_ev(A)]
        assert sp.validate_promotion_evidence(ev, min_evidence=1).ok
        assert not sp.validate_promotion_evidence(ev, min_evidence=2).ok


class TestNominationGate:

    @pytest.mark.asyncio
    async def test_insufficient_evidence_rejected_with_audit_and_no_approval(self, env):
        _seed_skill(A, "demo-skill")
        out = await sp.nominate_promotion(
            "demo-skill", A, [_ev(A), _ev(A)], nomination_source="team_review"
        )
        assert out.state == sp.STATE_REJECTED_EVIDENCE
        assert out.reason == "insufficient-evidence"
        assert sp.pending_promotions() == []
        assert _approval_rows() == []
        events = sp.list_events(request_id=out.request_id)
        assert [e["event"] for e in events] == [sp.EVENT_NOMINATION_REJECTED]
        # L2 没有任何变化
        assert list((env["home"] / "skills").iterdir()) == []

    @pytest.mark.asyncio
    async def test_unresolved_counterexample_rejected_with_audit(self, env):
        _seed_skill(A, "demo-skill")
        ev = [
            _ev(A),
            _ev(B),
            _ev(C, outcome="failure", counterexample=True, resolved=False),
        ]
        out = await sp.nominate_promotion("demo-skill", A, ev)
        assert out.state == sp.STATE_REJECTED_EVIDENCE
        assert out.reason == "unresolved-counterexample"
        assert _approval_rows() == []
        assert sp.list_events(request_id=out.request_id)[0]["event"] == (
            sp.EVENT_NOMINATION_REJECTED
        )

    @pytest.mark.asyncio
    async def test_missing_source_skill_rejected(self, env):
        out = await sp.nominate_promotion("ghost-skill", A, [_ev(A), _ev(B)])
        assert out.state == sp.STATE_REJECTED_EVIDENCE
        assert out.reason == "source-skill-missing"
        assert sp.list_events(request_id=out.request_id)

    @pytest.mark.asyncio
    async def test_revision_mismatch_rejected(self, env):
        _seed_skill(A, "demo-skill")
        out = await sp.nominate_promotion(
            "demo-skill", A, [_ev(A), _ev(B)], source_revision="deadbeefdeadbeef"
        )
        assert out.state == sp.STATE_REJECTED_EVIDENCE
        assert out.reason == "source-revision-mismatch"

    @pytest.mark.asyncio
    async def test_empty_profile_rejected(self, env):
        with pytest.raises(ProfileScopeError):
            await sp.nominate_promotion("demo-skill", "", [_ev(A), _ev(B)])

    @pytest.mark.asyncio
    async def test_nomination_does_not_auto_promote(self, env):
        _seed_skill(A, "demo-skill")
        out = await sp.nominate_promotion("demo-skill", A, [_ev(A), _ev(B)])
        assert out.state == sp.STATE_PENDING_APPROVAL
        assert out.approval_id
        # 待审批请求已生成（复用 approval 引擎）
        rows = _approval_rows()
        assert len(rows) == 1
        assert rows[0]["action"] == sp.APPROVAL_ACTION
        assert rows[0]["target"] == "L2:demo-skill"
        assert rows[0]["status"] == "pending"
        # 未审批 ⇒ L2 不存在任何技能
        assert list((env["home"] / "skills").iterdir()) == []
        # 第二次提名幂等：不重复生成请求
        again = await sp.nominate_promotion("demo-skill", A, [_ev(A), _ev(B)])
        assert again.request_id == out.request_id
        assert again.reason == "already-pending"
        assert len(_approval_rows()) == 1

    @pytest.mark.asyncio
    async def test_pending_summary_is_metadata_only(self, env):
        _seed_skill(A, "demo-skill")
        await sp.nominate_promotion(
            "demo-skill", A, [_ev(A, note="PRIVATE-NOTE-SENTINEL"), _ev(B)]
        )
        pending = sp.pending_promotions()
        assert len(pending) == 1
        assert set(pending[0]) == {
            "request_id", "skill_name", "source_profile", "evidence_digest",
            "source_revision_digest", "independent_profiles",
            "independent_verifications", "approval_id", "nomination_source",
            "created_at",
        }
        assert "PRIVATE-NOTE-SENTINEL" not in json.dumps(pending)


# ═══════════════════════════════════════════════════════
# 2. 审批闭环（通过 / 拒绝 / 越权 / 冲突）
# ═══════════════════════════════════════════════════════


class TestApproval:

    @pytest.mark.asyncio
    async def test_self_approval_by_source_profile_rejected(self, env):
        _seed_skill(A, "demo-skill")
        nom = await sp.nominate_promotion("demo-skill", A, [_ev(A), _ev(B)])
        out = await sp.decide_promotion(
            nom.request_id, "approve", decided_by=A
        )
        assert out.state == sp.STATE_REJECTED
        assert out.reason == "unauthorized-approver"
        # L2 没出现技能、请求仍是待审批（owner 之后可以正常处理）
        assert list((env["home"] / "skills").iterdir()) == []
        req = sp.get_promotion_request(nom.request_id)
        assert req["state"] == sp.STATE_PENDING_APPROVAL
        events = [e["event"] for e in sp.list_events(request_id=nom.request_id)]
        assert sp.EVENT_UNAUTHORIZED_APPROVAL in events
        assert _approval_rows()[0]["status"] == "pending"

    @pytest.mark.asyncio
    async def test_approve_publishes_to_l2_and_keeps_l3(self, env):
        src = _seed_skill(A, "demo-skill", body="ORIGINAL-L3-BODY")
        nom = await sp.nominate_promotion("demo-skill", A, [_ev(A), _ev(B)])
        out = await sp.decide_promotion(
            nom.request_id, "approve", decided_by=C, decided_by_name="Controller"
        )
        assert out.state == sp.STATE_APPROVED
        assert out.reason == "published"
        l2 = env["home"] / "skills" / "demo-skill"
        assert (l2 / "SKILL.md").is_file()
        meta = json.loads((l2 / sp.PROMOTION_META_FILENAME).read_text(encoding="utf-8"))
        assert meta["source_profile"] == A
        assert meta["approved_by"] == C
        assert meta["approval_id"] == nom.approval_id
        assert meta["evidence_digest"]
        assert meta["source_revision_digest"]
        assert "independent_profiles" in json.dumps(meta["evidence_summary"])
        # L3 原件保留（内容不变）
        assert (src / "SKILL.md").is_file()
        assert "ORIGINAL-L3-BODY" in (src / "SKILL.md").read_text(encoding="utf-8")
        # 审计链：requested → approved → published
        events = [e["event"] for e in sp.list_events(request_id=nom.request_id)]
        assert events == [
            sp.EVENT_NOMINATION_CREATED,
            sp.EVENT_APPROVAL_REQUESTED,
            sp.EVENT_APPROVED,
            sp.EVENT_PUBLISHED,
        ]
        rows = _approval_rows()
        assert len(rows) == 1
        assert rows[0]["status"] == "approved"
        assert rows[0]["decision"] == "approve"
        assert rows[0]["decided_by"] == C
        # 已审批请求不能再被二次决策
        again = await sp.decide_promotion(nom.request_id, "approve", decided_by=C)
        assert again.reason == "not-pending"

    @pytest.mark.asyncio
    async def test_reject_keeps_everything_untouched(self, env):
        src = _seed_skill(A, "demo-skill")
        before = (src / "SKILL.md").read_text(encoding="utf-8")
        nom = await sp.nominate_promotion("demo-skill", A, [_ev(A), _ev(B)])
        out = await sp.decide_promotion(nom.request_id, "reject", decided_by=C)
        assert out.state == sp.STATE_REJECTED
        assert out.reason == "rejected"
        assert list((env["home"] / "skills").iterdir()) == []
        assert (src / "SKILL.md").read_text(encoding="utf-8") == before
        assert sp.get_promotion_request(nom.request_id)["state"] == sp.STATE_REJECTED
        events = [e["event"] for e in sp.list_events(request_id=nom.request_id)]
        assert sp.EVENT_REJECTED in events
        assert _approval_rows()[0]["status"] == "rejected"

    @pytest.mark.asyncio
    async def test_l2_name_conflict_does_not_overwrite(self, env):
        _seed_skill(A, "demo-skill")
        existing = env["home"] / "skills" / "demo-skill"
        existing.mkdir(parents=True, exist_ok=True)
        original = "---\nname: demo-skill\n---\nEXISTING-L2-CONTENT\n"
        (existing / "SKILL.md").write_text(original, encoding="utf-8")

        nom = await sp.nominate_promotion("demo-skill", A, [_ev(A), _ev(B)])
        out = await sp.decide_promotion(nom.request_id, "approve", decided_by=C)
        assert out.state == sp.STATE_CONFLICT
        assert out.reason == "l2-skill-exists"
        assert (existing / "SKILL.md").read_text(encoding="utf-8") == original
        assert not (existing / sp.PROMOTION_META_FILENAME).exists()
        assert sp.get_promotion_request(nom.request_id)["state"] == sp.STATE_CONFLICT
        events = [e["event"] for e in sp.list_events(request_id=nom.request_id)]
        assert sp.EVENT_CONFLICT in events
        assert _approval_rows()[0]["status"] == "rejected"

    @pytest.mark.asyncio
    async def test_owner_explicit_nomination_source_recorded(self, env):
        _seed_skill(A, "demo-skill")
        nom = await sp.nominate_promotion(
            "demo-skill", A, [_ev(A), _ev(B)], nomination_source="owner_explicit"
        )
        req = sp.get_promotion_request(nom.request_id)
        assert req["nomination_source"] == "owner_explicit"

    @pytest.mark.asyncio
    async def test_standard_profile_cannot_approve_even_with_verification(self, env):
        _seed_skill(A, "demo-skill")
        nom = await sp.nominate_promotion("demo-skill", A, [_ev(A), _ev(B)])
        out = await sp.decide_promotion(nom.request_id, "approve", decided_by=B)
        assert out.state == sp.STATE_REJECTED
        assert out.reason == "unauthorized-approver"
        assert list((env["home"] / "skills").iterdir()) == []

    @pytest.mark.asyncio
    async def test_no_path_deletes_skills(self, env):
        src = _seed_skill(A, "demo-skill")
        nom = await sp.nominate_promotion("demo-skill", A, [_ev(A), _ev(B)])
        await sp.decide_promotion(nom.request_id, "reject", decided_by=C)
        assert (src / "SKILL.md").is_file()
        # 再提名一条并批准 → L2 + L3 都在
        nom2 = await sp.nominate_promotion("demo-skill", A, [_ev(A), _ev(B)])
        out = await sp.decide_promotion(nom2.request_id, "approve", decided_by=C)
        assert out.state == sp.STATE_APPROVED
        assert (src / "SKILL.md").is_file()
        assert (env["home"] / "skills" / "demo-skill" / "SKILL.md").is_file()
