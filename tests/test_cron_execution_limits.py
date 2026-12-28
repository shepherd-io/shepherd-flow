"""执行额度与续期（#120）· Execution limits & human-approved renewal tests.

验收口径（GitHub #120）:
  1. 展示剩余执行次数 + 预计耗尽时间；耗尽前通知 owner；说明「为什么停」（stop_reason）。
  2. 同一 request_id 续期两次 → 只追加一次；保留 job id / 累计计数 / 历史 / 审批轨迹。
  3. 拒绝定时任务里的智能体自续期；既有 bounded 任务保留其上限。

Design: docs/design/scheduling.md §9.1
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from shepherd import cli
from shepherd.approval.engine import ApprovalEngine
from shepherd.cron import delivery as D
from shepherd.cron import limits as L
from shepherd.cron import scheduler as S
from shepherd.cron.executor import CRON_CONTEXT_ENV
from shepherd.security.self_guard import check_command
from shepherd.tools import cron_tool as C

CALLER = "test-owner"
CONTRACT = "* * * * *"
HOME = Path(__file__).resolve().parents[1]

#: 审批卡决策人 ``ou_user`` 在身份账本里的 uid。
#:
#: 契约变更（#405 · 0.8.0）：续期批准人写**规范人类 uid**（``cron_grants.approved_by``
#: + 审计 ``changed_by='human:<uid>'``），不再是原始渠道键 ``ou_user``；解析不到
#: ⇒ fail closed。本文件的夹具因此给 ``ou_user`` 落一条绑定（无链接 ⇒ 保留聊天 uid）。
APPROVER_UID = "0000000000000042"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    import yaml

    runtime = tmp_path / "runtime.db"
    memory = tmp_path / "memory.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(memory))
    monkeypatch.setenv("SHEPHERD_PROFILE", CALLER)
    monkeypatch.delenv(CRON_CONTEXT_ENV, raising=False)
    pdir = tmp_path / "profiles" / CALLER
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    (pdir / "profile.yaml").write_text(
        yaml.safe_dump({"deployment": {"home_channel": {"feishu_chat_id": "oc_owner"}}}),
        encoding="utf-8",
    )
    (pdir / "profile.env").write_text("FAKE_API_KEY=k\n", encoding="utf-8")
    # #405 · 0.8.0：续期批准人解析走身份账本（ou_user → 人类 uid）
    from shepherd.identity_store import IdentityStore

    identity_path = str(tmp_path / "identity.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", identity_path)
    with IdentityStore(identity_path) as store:
        store.create_identity("human", uid=APPROVER_UID, handle="renew-approver")
        store.bind("feishu", "open_id", "ou_user", APPROVER_UID)
    S.ensure_schema()
    yield


class FakeAdapter:
    def __init__(self):
        self.sent = []

    async def send_approval_request(self, chat_id, req):
        self.sent.append((chat_id, req))
        return True

    async def send_approval_resolved(self, chat_id, req):
        pass


@pytest.fixture
def approval(tmp_path, monkeypatch):
    engine = ApprovalEngine(db_path=str(tmp_path / "approval.db"))
    adapter = FakeAdapter()
    monkeypatch.setattr(C, "_engine", engine)
    monkeypatch.setattr(C, "_adapter", adapter)
    monkeypatch.setattr(C, "_chat_id", "oc_owner")
    monkeypatch.setattr(C, "_agent_profile", CALLER)
    return SimpleNamespace(engine=engine, adapter=adapter)


async def _call(**kwargs) -> dict:
    return json.loads(await C.handler(**kwargs))


def _job(job_id: str) -> dict:
    return S.get_job(job_id) or {}


async def _wait_card(adapter) -> str:
    for _ in range(200):
        if adapter.sent:
            return adapter.sent[0][1].id
        await asyncio.sleep(0.01)
    raise AssertionError("approval card was not sent")


async def _create(max_runs: int = 5, **extra) -> str:
    out = await _call(
        action="create", name="mine", schedule=CONTRACT, job_type="script",
        command="echo hi", max_runs=max_runs, **extra,
    )
    assert out["status"] == "created", out
    return out["job"]["job_id"]


async def _approve_renew(task, approval, decision: str = "approve") -> dict:
    approval_id = await _wait_card(approval.adapter)
    approval.adapter.sent.clear()
    await approval.engine.resolve(approval_id, decision, decided_by="ou_user")
    out = await task
    out["approval_id"] = approval_id
    return out


# ── 1. 剩余 runs / 预计耗尽显示 ────────────────────────────────


class TestLimitVisibility:

    async def test_show_reports_remaining_and_estimated_exhaustion(self):
        job_id = await _create(max_runs=5)
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET run_count = 2, next_run_at = ? WHERE id = ?",
                ("2026-01-01 10:00:00", job_id),
            )
        out = await _call(action="show", job_id=job_id)
        job = out["job"]
        assert job["runs_remaining"] == 3
        assert job["estimated_exhaustion_at"] == "2026-01-01 10:02:00"
        assert job["stop_reason"] in (None, "")
        assert job["grants"] == []

    async def test_list_reports_remaining(self):
        await _create(max_runs=4)
        out = await _call(action="list")
        assert out["jobs"][0]["runs_remaining"] == 4
        assert out["jobs"][0]["estimated_exhaustion_at"]

    def test_unbounded_has_no_remaining(self):
        assert L.runs_remaining({"max_runs": None, "run_count": 3}) is None
        assert L.estimated_exhaustion_at({"max_runs": None, "status": "active"}) is None

    def test_exhausted_estimate_is_last_run(self):
        job = {"max_runs": 2, "run_count": 2, "status": "disabled",
               "last_run_at": "2026-01-01 09:00:00"}
        assert L.estimated_exhaustion_at(job) == "2026-01-01 09:00:00"

    def test_inactive_job_has_no_estimate(self):
        job = {"max_runs": 5, "run_count": 0, "status": "disabled", "schedule": CONTRACT,
               "next_run_at": "2026-01-01 10:00:00"}
        assert L.estimated_exhaustion_at(job) is None


# ── 2. 既有 bounded 上限保留；update 只能下调 ─────────────────


class TestBoundedDefaultRetained:

    async def test_update_cannot_raise_max_runs(self):
        job_id = await _create(max_runs=5)
        out = await _call(action="update", job_id=job_id, max_runs=10)
        assert out["status"] == "rejected"
        assert out["error"] == "max_runs_raise_denied"
        assert _job(job_id)["max_runs"] == 5

    async def test_update_can_lower_max_runs(self):
        job_id = await _create(max_runs=5)
        out = await _call(action="update", job_id=job_id, max_runs=3)
        assert out["status"] == "updated"
        assert _job(job_id)["max_runs"] == 3 and _job(job_id)["base_max_runs"] == 3

    def test_create_still_requires_max_runs(self):
        assert "max_runs" in C.CRON_TOOL_DEF["input_schema"]["properties"]


# ── 3. 续期 = 申请；批准才生效（P0 审批卡）────────────────────


class TestRenewApproval:

    async def test_approve_extends_and_keeps_identity(self, approval):
        job_id = await _create(max_runs=5)
        with S._tx() as conn:
            conn.execute("UPDATE cron_jobs SET run_count = 4 WHERE id = ?", (job_id,))
        run_count_before = _job(job_id)["run_count"]

        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="extend", add_runs=10,
            request_id="req-1", reason="quarterly work continues",
        ))
        out = await _approve_renew(task, approval)
        assert out["status"] == "renewed", out

        job = _job(job_id)
        assert job["id"] == job_id
        assert job["max_runs"] == 15 and job["base_max_runs"] == 5
        assert job["run_count"] == run_count_before        # 累计计数保留
        assert out["grant"]["status"] == "active"
        assert out["grant"]["approved_by"] == APPROVER_UID
        assert out["grant"]["request_id"] == "req-1"
        assert out["grant"]["review_at"]
        assert out["grant"]["approval_id"] == out["approval_id"]
        req = approval.engine.get(out["approval_id"])
        assert req.action == "cron.renew" and req.risk_level == "P0"

    async def test_reject_leaves_limit_and_records_denied(self, approval):
        job_id = await _create(max_runs=5)
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="extend", add_runs=5, request_id="req-r",
        ))
        out = await _approve_renew(task, approval, decision="reject")
        assert out["status"] == "renew_rejected"
        assert _job(job_id)["max_runs"] == 5
        grants = L.list_grants(job_id)
        assert [g["status"] for g in grants] == ["denied"]

    async def test_approval_engine_missing_fails_loud(self, monkeypatch):
        job_id = await _create(max_runs=5)
        monkeypatch.setattr(C, "_engine", None)
        out = await _call(action="renew", job_id=job_id, add_runs=5)
        assert out["status"] == "rejected"
        assert out["error"] == "approval_engine_missing"
        assert _job(job_id)["max_runs"] == 5
        assert L.list_grants(job_id) == []


# ── 4. 幂等：同一 request_id 续期两次只落地一次 ────────────────


class TestRenewIdempotency:

    async def test_same_request_id_applies_one_extension(self, approval):
        job_id = await _create(max_runs=5)
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="extend", add_runs=7, request_id="req-dup",
        ))
        first = await _approve_renew(task, approval)
        assert first["status"] == "renewed" and _job(job_id)["max_runs"] == 12

        second = await _call(
            action="renew", job_id=job_id, kind="extend", add_runs=7, request_id="req-dup",
        )
        assert second["status"] == "renewed" and second.get("idempotent") is True
        assert _job(job_id)["max_runs"] == 12               # 没有第二次追加
        assert len(L.list_grants(job_id)) == 1
        assert len(approval.adapter.sent) == 0              # 没有第二张审批卡

    async def test_trail_preserved_across_renewals(self, approval):
        job_id = await _create(max_runs=5)
        for rid, add in (("req-a", 5), ("req-b", 10)):
            task = asyncio.create_task(_call(
                action="renew", job_id=job_id, kind="extend", add_runs=add, request_id=rid,
            ))
            assert (await _approve_renew(task, approval))["status"] == "renewed"
        trail = L.list_grants(job_id)
        assert [g["request_id"] for g in trail] == ["req-a", "req-b"]
        assert [g["added_runs"] for g in trail] == [5, 10]
        assert _job(job_id)["max_runs"] == 20
        audits = [a for a in S.audit_trail(job_id) if a["field"] == "max_runs"]
        assert len(audits) >= 2

    async def test_persistent_kind_removes_limit_with_review_date(self, approval):
        job_id = await _create(max_runs=5)
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="persistent", review_days=14,
            request_id="req-persist",
        ))
        out = await _approve_renew(task, approval)
        assert out["status"] == "renewed"
        assert _job(job_id)["max_runs"] is None
        assert out["grant"]["kind"] == "persistent" and out["grant"]["review_days"] == 14


# ── 5. 自续期拒绝（定时任务里的智能体）───────────────────────


class TestSelfExtensionDenied:

    async def test_scheduled_agent_cannot_renew(self, approval, monkeypatch):
        job_id = await _create(max_runs=5)
        monkeypatch.setenv(CRON_CONTEXT_ENV, job_id)
        out = await _call(action="renew", job_id=job_id, add_runs=5, request_id="req-self")
        assert out["status"] == "rejected"
        assert out["error"] == "self_extension_denied"
        assert _job(job_id)["max_runs"] == 5
        assert L.list_grants(job_id) == [] and approval.adapter.sent == []

    async def test_scheduled_agent_cannot_raise_via_update(self, monkeypatch):
        job_id = await _create(max_runs=5)
        monkeypatch.setenv(CRON_CONTEXT_ENV, job_id)
        out = await _call(action="update", job_id=job_id, max_runs=50)
        assert out["status"] == "rejected"
        assert out["error"] == "max_runs_raise_denied"
        assert _job(job_id)["max_runs"] == 5

    def test_cli_renew_blocked_by_self_guard(self):
        for cmd in ("shepherd cron renew job-1 --add-runs 5",
                    "shepherd cron revoke gr-1 --reason x"):
            res = check_command(cmd)
            assert res.blocked is True, cmd
            assert res.category == "cron_bypass"

    def test_cli_grants_read_allowed_by_self_guard(self):
        assert check_command("shepherd cron grants job-1").blocked is False


# ── 6. 耗尽：stop_reason + 通知；续期复活 ─────────────────────


class TestExhaustion:

    async def test_finish_job_marks_stop_reason_and_notifies(self, monkeypatch):
        job_id = await _create(max_runs=2)
        calls = []
        monkeypatch.setattr(
            S._delivery, "notify_exhausted_now",
            lambda job, **kw: calls.append(("exhausted", kw)) or True,
        )
        monkeypatch.setattr(
            S._delivery, "notify_exhausting_now",
            lambda job, **kw: calls.append(("exhausting", kw)) or True,
        )
        sched = S.CronScheduler()
        job = _job(job_id)
        with S._tx() as conn:
            conn.execute("UPDATE cron_jobs SET run_count = 1 WHERE id = ?", (job_id,))
        job = _job(job_id)
        sched._finish_job(job, {"status": "ok"}, "2026-01-01 10:00:00", 5)
        fresh = _job(job_id)
        assert fresh["status"] == "disabled"
        assert fresh["stop_reason"] == L.STOP_MAX_RUNS
        assert fresh["run_count"] == 2
        assert calls and calls[-1][0] == "exhausted"

    async def test_warns_once_before_exhaustion(self, monkeypatch):
        job_id = await _create(max_runs=8)
        calls = []
        monkeypatch.setattr(
            S._delivery, "notify_exhausting_now",
            lambda job, **kw: calls.append(kw) or True,
        )
        monkeypatch.setattr(
            S._delivery, "notify_exhausted_now", lambda job, **kw: True,
        )
        sched = S.CronScheduler()
        with S._tx() as conn:
            conn.execute("UPDATE cron_jobs SET run_count = 3 WHERE id = ?", (job_id,))
        sched._finish_job(_job(job_id), {"status": "ok"}, "2026-01-01 10:00:00", 5)
        assert _job(job_id)["exhaustion_notified_at"]
        assert len(calls) == 1 and calls[0]["remaining"] == 4
        # 再来一轮：已提醒过 → 不重复
        sched._finish_job(_job(job_id), {"status": "ok"}, "2026-01-01 10:01:00", 5)
        assert len(calls) == 1

    def test_notice_explains_stop_reason(self):
        title, body, fields = D.build_exhausted_notice(
            {"id": "j1", "name": "n", "owner": CALLER, "last_run_at": "2026-01-01 09:00:00"},
            run_count=2, max_runs=2,
        )
        assert "max_runs_exhausted" in body and "stop reason" in body.lower()
        assert fields["停止原因 · Stop reason"] == "max_runs_exhausted"
        assert "shepherd cron renew" in body

    def test_exhausting_notice_has_remaining_and_estimate(self):
        title, body, _ = D.build_exhausting_notice(
            {"id": "j1", "name": "n", "owner": CALLER, "run_count": 4,
             "next_run_at": "2026-01-01 10:00:00"},
            remaining=2, max_runs=6, estimated_exhaustion_at="2026-01-01 10:01:00",
        )
        assert "remaining: 2" in body and "2026-01-01 10:01:00" in body

    async def test_renew_reactivates_exhausted_job(self, approval, monkeypatch):
        job_id = await _create(max_runs=1)
        sched = S.CronScheduler()
        monkeypatch.setattr(S._delivery, "notify_exhausted_now", lambda *a, **k: True)
        job = _job(job_id)
        sched._finish_job(job, {"status": "ok"}, "2026-01-01 10:00:00", 5)
        dead = _job(job_id)
        assert dead["status"] == "disabled" and dead["stop_reason"] == L.STOP_MAX_RUNS

        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="extend", add_runs=3, request_id="req-revive",
        ))
        out = await _approve_renew(task, approval)
        assert out["status"] == "renewed" and out["reactivated"] is True
        fresh = _job(job_id)
        assert fresh["status"] == "active" and fresh["max_runs"] == 4
        assert fresh["run_count"] == 1 and fresh["stop_reason"] is None
        assert fresh["next_run_at"]


# ── 7. 撤销 ──────────────────────────────────────────────────


class TestRevoke:

    async def test_revoke_recaps_and_stops_when_over(self, approval):
        job_id = await _create(max_runs=5)
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="extend", add_runs=10, request_id="req-x",
        ))
        out = await _approve_renew(task, approval)
        grant_id = out["grant"]["id"]
        assert _job(job_id)["max_runs"] == 15
        with S._tx() as conn:
            conn.execute("UPDATE cron_jobs SET run_count = 7 WHERE id = ?", (job_id,))

        res = L.revoke_grant(grant_id, revoked_by="cli:ubuntu", reason="no longer needed")
        assert res["stopped"] is True
        fresh = _job(job_id)
        assert fresh["max_runs"] == 5 and fresh["status"] == "disabled"
        assert fresh["stop_reason"] == L.STOP_GRANT_REVOKED

    async def test_revoke_persistent_restores_base_limit(self, approval):
        job_id = await _create(max_runs=5)
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, kind="persistent", request_id="req-p",
        ))
        out = await _approve_renew(task, approval)
        res = L.revoke_grant(out["grant"]["id"], revoked_by="cli:ubuntu", reason="done")
        assert res["stopped"] is False
        assert _job(job_id)["max_runs"] == 5 and _job(job_id)["status"] == "active"

    async def test_revoke_only_active_grants(self, approval):
        job_id = await _create(max_runs=5)
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, add_runs=1, request_id="req-rj",
        ))
        out = await _approve_renew(task, approval, decision="reject")
        grant = L.list_grants(job_id)[0]
        with pytest.raises(S.CronError):
            L.revoke_grant(grant["id"], revoked_by="cli:ubuntu", reason="x")

    async def test_revoke_cli(self, approval, capsys):
        job_id = await _create(max_runs=5)
        task = asyncio.create_task(_call(
            action="renew", job_id=job_id, add_runs=2, request_id="req-cli",
        ))
        out = await _approve_renew(task, approval)
        rc = cli._handle_cron(SimpleNamespace(
            cron_action="revoke", grant_id=out["grant"]["id"],
            reason="test", revoked_by="cli:ubuntu",
        ))
        assert rc == 0
        assert "Revoked grant" in capsys.readouterr().out
        assert _job(job_id)["max_runs"] == 5


# ── 8. CLI 人用入口（人即批准人）+ 幂等 ───────────────────────


class TestCliRenew:

    async def test_cli_renew_twice_same_request_id(self, capsys):
        job_id = await _create(max_runs=5)
        args = SimpleNamespace(
            cron_action="renew", job_id=job_id, kind="extend", add_runs=5,
            review_days=None, request_id="cli-req-1", reason="top up",
            approved_by="cli:ubuntu", approved_by_name="Ubuntu",
        )
        assert cli._handle_cron(args) == 0
        first = capsys.readouterr().out
        assert "Renewed cron job" in first
        assert _job(job_id)["max_runs"] == 10

        assert cli._handle_cron(args) == 0
        second = capsys.readouterr().out
        assert "Already recorded" in second
        assert _job(job_id)["max_runs"] == 10 and len(L.list_grants(job_id)) == 1

        rc = cli._handle_cron(SimpleNamespace(
            cron_action="grants", job_id=job_id, limit=10,
        ))
        assert rc == 0 and "cli-req-1" in capsys.readouterr().out

    async def test_cli_renew_requires_add_runs_for_extend(self, capsys):
        job_id = await _create(max_runs=5)
        rc = cli._handle_cron(SimpleNamespace(
            cron_action="renew", job_id=job_id, kind="extend", add_runs=None,
            review_days=None, request_id="", reason="", approved_by=None,
            approved_by_name=None,
        ))
        assert rc == 2
        assert _job(job_id)["max_runs"] == 5


# ── 9. 迁移 036 与运行时自愈一致 ─────────────────────────────


class TestMigrationParity:

    def test_migration_file_covers_runtime_schema(self, tmp_path):
        mig = sorted((HOME / "src/shepherd/migrations-runtime").glob("*_cron_execution_limits.sql"))
        assert len(mig) == 1
        sql = mig[0].read_text(encoding="utf-8")
        conn = sqlite3.connect(str(tmp_path / "legacy.db"))
        conn.executescript(
            """
            CREATE TABLE cron_jobs (id TEXT PRIMARY KEY, name TEXT, max_runs INTEGER);
            """
        )
        # migration applies on a legacy store (no base_max_runs / stop_reason / cron_grants)
        conn.executescript(sql)
        conn.execute("INSERT INTO cron_jobs (id, name, max_runs) VALUES ('x', 'n', 4)")
        conn.execute("UPDATE cron_jobs SET base_max_runs = max_runs WHERE base_max_runs IS NULL")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(cron_jobs)")}
        assert {"base_max_runs", "stop_reason", "exhaustion_notified_at"} <= cols
        gcols = {r[1] for r in conn.execute("PRAGMA table_info(cron_grants)")}
        for required in ("request_id", "kind", "approval_id", "approved_by", "review_at",
                         "status", "revoked_at", "revoke_reason"):
            assert required in gcols
        conn.close()

    def test_runtime_schema_has_same_grant_columns(self):
        conn = sqlite3.connect(str(S._get_db_path()))
        try:
            gcols = {r[1] for r in conn.execute("PRAGMA table_info(cron_grants)")}
        finally:
            conn.close()
        assert {"id", "job_id", "request_id", "kind", "added_runs", "review_days",
                "review_at", "requested_by", "requested_reason", "approved_by",
                "approved_at", "status", "revoked_at", "revoked_by",
                "revoke_reason"} <= gcols
