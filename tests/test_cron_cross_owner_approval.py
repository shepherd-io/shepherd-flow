"""跨 profile cron 注册的审批门禁（#173）· Approval-gated cross-profile cron registration.

验收范围（对齐 docs/design/scheduling.md §3.3 / §九 边界 8）:

  1. **工具层**：``cron(create)`` 的 ``owner`` 省略 / 等于调用者 ⇒ 原路径（无审批，
     边界 1 不变）；``owner != caller`` ⇒ 既有 P0 人类审批卡（``cron.create.cross_owner``），
     拒绝 / 超时 fail-closed 不落库，批准后才 ``owner=<他人> created_by=agent:<caller>``
  2. **调度层**：没有审批证明 / 未批准 / 自批（agent 或 audit 身份）/ 目标不一致 /
     重放 ⇒ 一律拒绝；有有效证明才放行（一次性消费，与任务落库同一事务）
  3. **审计**：批准后的创建在 cron 变更审计里留下 approval id（``(created)`` 行带
     ``/approval=<id>``；一次性消费行记录 actor / effective / approved_by / reason）
  4. **原始 CLI 后门不被放宽**：SelfGuard ``cron_bypass`` 仍然硬拒绝

Design: docs/design/scheduling.md §3.3 / §九
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest
import yaml

from shepherd.approval.engine import ApprovalEngine
from shepherd.cron import cross_owner as X
from shepherd.cron import executor as _executor
from shepherd.cron import scheduler as S
from shepherd.security.self_guard import check_command
from shepherd.tools import cron_tool as C

CALLER = "test-owner"
OTHER = "other-owner"
THIRD = "third-owner"
CONTRACT = "* * * * *"
CROSS_ACTION = X.CROSS_OWNER_APPROVAL_ACTION


# ── fixtures ──────────────────────────────────────────────────

async def _call(**kwargs) -> dict:
    return json.loads(await C.handler(**kwargs))


def _make_profile(home, profile_id: str, *, chat_id: str = "") -> None:
    pdir = home / "profiles" / profile_id
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    cfg: dict = {"deployment": {}, "model": {"default": f"{profile_id}-model"}}
    if chat_id:
        cfg["deployment"]["home_channel"] = {"feishu_chat_id": chat_id}
    (pdir / "profile.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (pdir / "profile.env").write_text("FAKE_API_KEY=key-for-tests\n", encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """每例独立 runtime.db / flow.db + 三个可解析的归属 profile（绝不碰生产数据）。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(tmp_path / "runtime.db"))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(tmp_path / "memory.db"))
    # 审批库与流程库同一文件（路径单一路径出口）—— 调度层校验读的就是它
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(tmp_path / "data" / "flow.db"))
    monkeypatch.setenv("SHEPHERD_PROFILE", CALLER)
    monkeypatch.delenv(_executor.CRON_CONTEXT_ENV, raising=False)
    _make_profile(tmp_path, CALLER, chat_id="oc_owner")
    _make_profile(tmp_path, OTHER, chat_id="oc_other")
    _make_profile(tmp_path, THIRD, chat_id="oc_third")
    S.ensure_schema()
    yield


def _jobs() -> list[dict]:
    with S._tx() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM cron_jobs").fetchall()]


def _audit() -> list[dict]:
    with S._tx() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM cron_job_audit").fetchall()]


class FakeAdapter:
    """记录发送的审批卡；不自动决策（由测试 resolve）。"""

    def __init__(self):
        self.sent: list[tuple[str, object]] = []

    async def send_approval_request(self, chat_id, req):
        self.sent.append((chat_id, req))
        return True

    async def send_approval_resolved(self, chat_id, req):
        pass


@pytest.fixture
def approval(tmp_path, monkeypatch):
    """注入隔离的审批引擎（= flow.db，与调度层校验同库）+ 适配器 + 会话上下文。"""
    engine = ApprovalEngine(db_path=os.environ["SHEPHERD_FLOW_DB_PATH"])
    adapter = FakeAdapter()
    monkeypatch.setattr(C, "_engine", engine)
    monkeypatch.setattr(C, "_adapter", adapter)
    monkeypatch.setattr(C, "_chat_id", "oc_owner")
    monkeypatch.setattr(C, "_agent_profile", CALLER)
    return type("Approval", (), {"engine": engine, "adapter": adapter})()


async def _wait_card(adapter) -> str:
    for _ in range(300):
        if adapter.sent:
            return adapter.sent[0][1].id
        await asyncio.sleep(0.01)
    raise AssertionError("approval card was not sent")


async def _human_approved(
    engine,
    *,
    owner: str,
    caller: str,
    name: str = "inherited job",
    approve: bool = True,
    decided_by: str = "ou_human",
    decided_by_name: str = "Humon",
) -> str:
    """走真实的人类审批路径：open_request（pending）→ resolve（approve / reject）。"""
    req = await engine.open_request(
        CROSS_ACTION,
        X.approval_target(name, owner),
        risk_level="P0",
        requester=f"agent:{caller}",
        context={"owner": owner, "caller": caller, "job_name": name},
        adapter=None,
        timeout=0,
    )
    await engine.resolve(
        req.id, "approve" if approve else "reject",
        decided_by=decided_by, decided_by_name=decided_by_name,
    )
    return req.id


def _script_job_kwargs(**over):
    kw = dict(
        name="inherited job", schedule=CONTRACT, job_type="script",
        command="echo hi", max_runs=10,
    )
    kw.update(over)
    return kw


# ── 1. owner==caller 原路径不变（无审批）──────────────────────


class TestSameOwnerPathUnchanged:

    async def test_owner_omitted_no_card_no_approval(self, approval):
        out = await _call(action="create", **_script_job_kwargs())
        assert out["status"] == "created"
        assert approval.adapter.sent == []
        assert out["owner"] == CALLER and out["created_by"] == f"agent:{CALLER}"
        assert [a for a in _audit() if a["field"] == X.CROSS_OWNER_AUDIT_FIELD] == []

    async def test_owner_equals_caller_is_normal_path(self, approval):
        out = await _call(action="create", owner=CALLER, **_script_job_kwargs())
        assert out["status"] == "created"
        assert approval.adapter.sent == []          # 没弹卡
        job = _jobs()[0]
        assert job["owner"] == CALLER and job["created_by"] == f"agent:{CALLER}"
        assert "cross_owner_approval_id" not in out

    @pytest.mark.parametrize("action,kwargs", [
        ("update", {"job_id": "job-1"}),
        ("enable", {"job_id": "job-1"}),
        ("disable", {"job_id": "job-1"}),
        ("remove", {"job_id": "job-1"}),
        ("list", {}),
    ])
    async def test_owner_only_allowed_for_create(self, approval, action, kwargs):
        out = await _call(action=action, owner=OTHER, **kwargs)
        assert out["status"] == "rejected"
        assert out["error"] == "owner_only_for_create"
        assert approval.adapter.sent == []
        assert _jobs() == []


# ── 2. 跨归属有审批；拒绝 / 超时 fail-closed ─────────────────────


class TestToolApprovalGate:

    async def test_validation_precedes_card(self, approval):
        """参数不合法 ⇒ 先明确拒绝，**不弹卡**（不给不可能成功的申请发授权卡）。"""
        bad_schedule = await _call(action="create", owner=OTHER,
                                   **_script_job_kwargs(schedule="not a cron"))
        assert bad_schedule["status"] == "rejected"
        assert bad_schedule["error"] == "invalid_schedule"

        bad_type = await _call(action="create", owner=OTHER,
                               **_script_job_kwargs(job_type="cleanup"))
        assert bad_type["status"] == "rejected"
        assert bad_type["error"] == "job_type_forbidden"

        no_runs = await _call(action="create", owner=OTHER,
                              **_script_job_kwargs(max_runs=None))
        assert no_runs["status"] == "rejected"
        assert no_runs["error"] == "max_runs_required"

        assert approval.adapter.sent == []
        assert _jobs() == []

    async def test_approve_creates_job_for_other_owner(self, approval):
        task = asyncio.create_task(_call(action="create", owner=OTHER, reason="migration",
                                         **_script_job_kwargs()))
        approval_id = await _wait_card(approval.adapter)

        # 卡上信息：动作 / P0 / 发起方 / 目标归属 + 发起者
        chat_id, req = approval.adapter.sent[0]
        assert chat_id == "oc_owner"
        assert req.action == CROSS_ACTION
        assert req.target == X.approval_target("inherited job", OTHER)
        assert req.risk_level == X.CROSS_OWNER_RISK_LEVEL == "P0"
        assert req.requester == f"agent:{CALLER}"
        ctx = req.context_dict()
        assert ctx["owner"] == OTHER and ctx["caller"] == CALLER
        assert ctx["job_name"] == "inherited job" and ctx["schedule"] == CONTRACT

        assert await approval.engine.resolve(
            approval_id, "approve", decided_by="ou_human", decided_by_name="Humon"
        )
        out = await task

        assert out["status"] == "created"
        assert out["cross_owner_approval_id"] == approval_id
        assert out["owner"] == OTHER
        job = _jobs()[0]
        assert job["owner"] == OTHER
        assert job["created_by"] == f"agent:{CALLER}"   # 身份仍是调用者自己
        assert job["schedule"] == CONTRACT

    async def test_audit_records_actor_effective_reason_approval(self, approval):
        task = asyncio.create_task(_call(action="create", owner=OTHER, reason="migration",
                                         **_script_job_kwargs()))
        approval_id = await _wait_card(approval.adapter)
        await approval.engine.resolve(
            approval_id, "approve", decided_by="ou_human", decided_by_name="Humon"
        )
        out = await task
        assert out["status"] == "created"
        job_id = out["job"]["job_id"]

        rows = [a for a in _audit() if a["job_id"] == job_id]
        created = [r for r in rows if r["field"] == "(created)"]
        consumed = [r for r in rows if r["field"] == X.CROSS_OWNER_AUDIT_FIELD]

        assert len(created) == 1
        assert created[0]["changed_by"] == f"agent:{CALLER}"
        assert created[0]["new_value"].endswith(f"/approval={approval_id}")

        assert len(consumed) == 1
        row = consumed[0]
        assert row["changed_by"] == f"agent:{CALLER}"          # actor
        assert row["new_value"] == approval_id                 # 一次性凭据
        assert "effective=owner:" + OTHER in row["reason"]
        assert "actor=" + f"agent:{CALLER}" in row["reason"]
        assert "approved_by=Humon" in row["reason"]
        assert f"approval={approval_id}" in row["reason"]
        assert "reason=migration" in row["reason"]

    async def test_reject_creates_nothing(self, approval):
        task = asyncio.create_task(_call(action="create", owner=OTHER, **_script_job_kwargs()))
        approval_id = await _wait_card(approval.adapter)
        assert not await approval.engine.resolve(approval_id, "reject", decided_by="ou_human")
        out = await task

        assert out["status"] == "cross_owner_rejected"
        assert out["approval_id"] == approval_id
        assert out["owner"] == OTHER
        assert _jobs() == []                      # fail-closed：不落库
        assert _audit() == []                     # 审计也没有半截记录
        assert approval.engine.get(approval_id).status == "rejected"

    async def test_timeout_creates_nothing(self, approval, monkeypatch):
        monkeypatch.setattr(C, "APPROVAL_TTL_SECONDS", 0.2)
        out = await _call(action="create", owner=OTHER, **_script_job_kwargs())
        assert out["status"] == "cross_owner_timeout"
        assert _jobs() == []
        assert _audit() == []
        assert approval.adapter.sent, "card was sent but nobody decided"

    @pytest.mark.parametrize("bad_owner", [
        "../other-owner", "other owner", "-bad", "a/b", "ow..ner", "x" * 65,
    ])
    async def test_invalid_owner_rejected_before_any_card(self, approval, bad_owner):
        out = await _call(action="create", owner=bad_owner, **_script_job_kwargs())
        assert out["status"] == "rejected"
        assert out["error"] == "owner_invalid"
        assert approval.adapter.sent == []
        assert _jobs() == []

    async def test_engine_not_configured_fails_loud(self, approval, monkeypatch):
        monkeypatch.setattr(C, "_engine", None)
        out = await _call(action="create", owner=OTHER, **_script_job_kwargs())
        assert out["status"] == "rejected"
        assert out["error"] == "approval_engine_missing"
        assert approval.adapter.sent == []
        assert _jobs() == []

    async def test_adapter_not_configured_fails_loud(self, approval, monkeypatch):
        monkeypatch.setattr(C, "_adapter", None)
        out = await _call(action="create", owner=OTHER, **_script_job_kwargs())
        assert out["status"] == "rejected"
        assert out["error"] == "approval_adapter_missing"
        assert _jobs() == []

    async def test_duplicate_pending_rejected(self, approval):
        first = asyncio.create_task(_call(action="create", owner=OTHER, **_script_job_kwargs()))
        approval_id = await _wait_card(approval.adapter)
        try:
            dup = await _call(action="create", owner=OTHER, **_script_job_kwargs())
            assert dup["status"] == "rejected"
            assert dup["error"] == "duplicate_pending"
            assert len(approval.adapter.sent) == 1
            assert _jobs() == []
        finally:
            await approval.engine.resolve(approval_id, "approve", decided_by="ou_human")
            first_out = await first
        assert first_out["status"] == "created" and len(_jobs()) == 1


# ── 3. 调度层：没有有效证明一律拒绝 ────────────────────────────


class TestSchedulerLayer:

    async def test_cross_owner_without_proof_denied(self, approval):
        with pytest.raises(S.CronError) as exc:
            S.create_job(owner=OTHER, created_by=f"agent:{CALLER}", **_script_job_kwargs())
        assert "cross-owner registration denied" in str(exc.value)
        assert _jobs() == []

    async def test_cross_owner_with_proof_allowed_and_audited(self, approval):
        aid = await _human_approved(approval.engine, owner=OTHER, caller=CALLER)
        job = S.create_job(
            owner=OTHER, created_by=f"agent:{CALLER}", cross_owner_approval=aid,
            reason="migration", **_script_job_kwargs(),
        )
        assert job["owner"] == OTHER and job["created_by"] == f"agent:{CALLER}"
        rows = [a for a in _audit() if a["job_id"] == job["id"]]
        assert any(r["field"] == X.CROSS_OWNER_AUDIT_FIELD and r["new_value"] == aid for r in rows)
        assert any(r["field"] == "(created)" and r["new_value"].endswith(f"/approval={aid}") for r in rows)

    async def test_name_only_stranger_id_denied(self, approval):
        with pytest.raises(S.CronError) as exc:
            S.create_job(owner=OTHER, created_by=f"agent:{CALLER}",
                         cross_owner_approval="apv-doesnotexist", **_script_job_kwargs())
        assert "not found" in str(exc.value)
        assert _jobs() == []

    async def test_pending_approval_denied(self, approval):
        req = await approval.engine.open_request(
            CROSS_ACTION, X.approval_target("inherited job", OTHER), risk_level="P0",
            requester=f"agent:{CALLER}",
            context={"owner": OTHER, "caller": CALLER}, adapter=None, timeout=0,
        )
        with pytest.raises(S.CronError) as exc:
            S.create_job(owner=OTHER, created_by=f"agent:{CALLER}",
                         cross_owner_approval=req.id, **_script_job_kwargs())
        assert "not approved" in str(exc.value)
        assert _jobs() == []

    async def test_rejected_approval_denied(self, approval):
        aid = await _human_approved(approval.engine, owner=OTHER, caller=CALLER, approve=False)
        with pytest.raises(S.CronError) as exc:
            S.create_job(owner=OTHER, created_by=f"agent:{CALLER}",
                         cross_owner_approval=aid, **_script_job_kwargs())
        assert "not approved" in str(exc.value)
        assert _jobs() == []

    async def test_self_approved_identity_denied(self, approval):
        """不能自批：决策人是 agent 身份 ⇒ 即使状态 approved 也拒绝。"""
        aid = await _human_approved(
            approval.engine, owner=OTHER, caller=CALLER, decided_by=f"agent:{CALLER}"
        )
        with pytest.raises(S.CronError) as exc:
            S.create_job(owner=OTHER, created_by=f"agent:{CALLER}",
                         cross_owner_approval=aid, **_script_job_kwargs())
        assert "not decided by a human" in str(exc.value)
        assert _jobs() == []

    async def test_audit_only_record_denied(self, approval):
        """审批引擎的 P2 审计直放（decision='audit' / decided_by='audit:P2'）不算批准."""
        rec = approval.engine.record_audit(
            CROSS_ACTION, X.approval_target("inherited job", OTHER),
            requester=f"agent:{CALLER}", context={"owner": OTHER, "caller": CALLER},
        )
        with pytest.raises(S.CronError):
            S.create_job(owner=OTHER, created_by=f"agent:{CALLER}",
                         cross_owner_approval=rec.id, **_script_job_kwargs())
        assert _jobs() == []

    async def test_wrong_action_denied(self, approval):
        req = await approval.engine.open_request(
            "cron.remove", "cron job job-1", risk_level="P0",
            requester=f"agent:{CALLER}",
            context={"owner": OTHER, "caller": CALLER}, adapter=None, timeout=0,
        )
        await approval.engine.resolve(req.id, "approve", decided_by="ou_human")
        with pytest.raises(S.CronError) as exc:
            S.create_job(owner=OTHER, created_by=f"agent:{CALLER}",
                         cross_owner_approval=req.id, **_script_job_kwargs())
        assert "action=" in str(exc.value)
        assert _jobs() == []

    async def test_non_owner_approval_denied(self, approval):
        """审批单的目标归属 / 发起者与本次登记不一致 ⇒ 拒绝（不能拿 A 的批去登 B）."""
        aid = await _human_approved(approval.engine, owner=OTHER, caller=CALLER)
        with pytest.raises(S.CronError) as exc:
            S.create_job(owner=THIRD, created_by=f"agent:{CALLER}",
                         cross_owner_approval=aid, **_script_job_kwargs())
        assert "mismatch" in str(exc.value) or "not" in str(exc.value).lower()
        with pytest.raises(S.CronError):
            S.create_job(owner=OTHER, created_by=f"agent:{THIRD}",
                         cross_owner_approval=aid, **_script_job_kwargs())
        assert _jobs() == []

    async def test_replay_denied(self, approval):
        aid = await _human_approved(approval.engine, owner=OTHER, caller=CALLER)
        first = S.create_job(owner=OTHER, created_by=f"agent:{CALLER}",
                             cross_owner_approval=aid, **_script_job_kwargs())
        assert first["id"]
        with pytest.raises(S.CronError) as exc:
            S.create_job(owner=OTHER, created_by=f"agent:{CALLER}",
                         cross_owner_approval=aid, **_script_job_kwargs(name="second job"))
        assert "already" in str(exc.value)
        assert len(_jobs()) == 1

    async def test_failed_create_does_not_consume_proof(self, approval):
        """落库失败（如投递目标越权）⇒ 事务回滚，审批单**没被消费**，可再次使用."""
        aid = await _human_approved(approval.engine, owner=OTHER, caller=CALLER)
        with pytest.raises(S.CronError):
            S.create_job(owner=OTHER, created_by=f"agent:{CALLER}",
                         cross_owner_approval=aid, delivery_target="feishu:oc_not_allowed",
                         **_script_job_kwargs())
        assert _jobs() == []
        assert X.is_consumed(aid) is None

        job = S.create_job(owner=OTHER, created_by=f"agent:{CALLER}",
                           cross_owner_approval=aid, **_script_job_kwargs())
        assert job["owner"] == OTHER
        assert X.is_consumed(aid) == job["id"]

    async def test_human_cli_path_not_affected(self, approval):
        """CLI（created_by=cli:<user>）跨归属登记不需要审批 —— 行为不变."""
        job = S.create_job(owner=OTHER, created_by="cli:root", **_script_job_kwargs())
        assert job["owner"] == OTHER and job["created_by"] == "cli:root"
        assert approval.adapter.sent == []


# ── 4. 后门不被放宽 ──────────────────────────────────────────


class TestSelfGuardNotLoosened:

    @pytest.mark.parametrize("cmd", [
        "shepherd cron create --name x --schedule '* * * * *' --job-type script --owner other",
        "shepherd cron create --name x --owner other",
        "shepherd cron update job-1 --owner other",
        "shepherd cron remove job-1",
    ])
    def test_cli_form_still_denied(self, cmd):
        result = check_command(cmd)
        assert result.blocked is True
        assert result.category == "cron_bypass"
        assert result.decision == "deny"

    def test_tool_is_still_the_only_sanctioned_path(self):
        assert "cron" in check_command("shepherd cron create --name x").replacement
