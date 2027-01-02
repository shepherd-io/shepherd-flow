"""0.10.0 · #121 —— cron 预检（validate）/ 静态计划（dry_run）/ 受控立即执行（run_once）。

设计：docs/design/scheduling.md §九（预检、dry_run 与受控 run-once）

覆盖 · Coverage:
  - preflight 单测：缺 skill / 命令不存在 / 复合命令 warning / 坏 schedule /
    无 home_channel / 未授权 target / draft 数值边界 / 凭据不回显；
  - validate：草稿与现有任务两条路径、二选一拒绝、非本人 not_owned、零写库零审批；
  - dry_run：静态 plan + 3 个 next_runs + 固定 unsupported（script/agent/hybrid）、
    不建 run、不写 agent_runs、不发送；
  - run_once：无审批上下文 fail-closed；拒绝 / 超时都不执行；审批通过后执行一次，
    run_count / fail_count / status / next_run_at / stop_reason / last_error 都不变；
    额度（quota_effect="none"）；幂等（同 request_id 不重复执行 / in_progress）；
    并发占用 job_running；cron 唤起 recursion_denied；
  - SelfGuard：`run-once` / `delivery-retry` / `delivery-reconcile` 被拦。
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import shepherd.flow.db as flow_db
from shepherd.approval.engine import ApprovalEngine
from shepherd.cron import agent_run_link as LINK
from shepherd.cron import executor as _executor
from shepherd.cron import preflight as P
from shepherd.cron import resource_locks as RL
from shepherd.cron import scheduler as S
from shepherd.migration_runner import MigrationRunner
from shepherd.security.self_guard import check_command
from shepherd.tools import cron_tool as C

FRAMEWORK_ROOT = Path(S.__file__).resolve().parents[3]
CALLER = "test-owner"
OTHER = "other-owner"
CONTRACT = "* * * * *"
ALLOWED_CHAT = "feishu:oc_allowed"
SENTINEL = "SUPERSECRET-SENTINEL-9f3a7c"
VALID_RID = "req-0001-abcd"


# ── fixtures ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    runtime = tmp_path / "runtime.db"
    memory = tmp_path / "memory.db"
    flow = tmp_path / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(memory))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow))
    monkeypatch.setenv("SHEPHERD_PROFILE", CALLER)
    monkeypatch.delenv(_executor.CRON_CONTEXT_ENV, raising=False)
    _make_profile(tmp_path, CALLER, chat_id="oc_owner", allowlist=[ALLOWED_CHAT],
                  skills=["known-skill"])
    _make_profile(tmp_path, OTHER, chat_id="")
    MigrationRunner(
        db_path=str(memory),
        migrations_dir=str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations"),
    ).run_all()
    conn = sqlite3.connect(str(runtime))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS sessions (
               id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, user_id TEXT,
               platform TEXT DEFAULT 'feishu', mode TEXT DEFAULT 'daily', title TEXT,
               message_count INTEGER DEFAULT 0, token_count INTEGER DEFAULT 0,
               compression_count INTEGER DEFAULT 0,
               created_at TEXT DEFAULT (datetime('now', 'localtime')),
               updated_at TEXT DEFAULT (datetime('now', 'localtime')), ended_at TEXT)"""
    )
    conn.commit()
    conn.close()
    S.ensure_schema()
    flow_db.ensure_schema(str(flow))
    yield {"home": tmp_path, "runtime": runtime, "flow": flow}


def _make_profile(home, profile_id: str, *, chat_id: str = "",
                  allowlist: list[str] | None = None,
                  skills: list[str] | None = None,
                  cron_enabled: bool | None = None,
                  env_text: str | None = None) -> Path:
    pdir = Path(home) / "profiles" / profile_id
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    # 归属 home —— 脚本段 HOME 的落点；不存在即 home_missing（阻断）
    (pdir / "home").mkdir(exist_ok=True)
    cfg: dict = {"deployment": {}, "model": {"default": f"{profile_id}-model"}}
    if chat_id:
        cfg["deployment"]["home_channel"] = {"feishu_chat_id": chat_id}
    if allowlist:
        cfg["deployment"]["delivery_allowlist"] = list(allowlist)
    if cron_enabled is not None:
        cfg["deployment"]["cron_enabled"] = cron_enabled
    (pdir / "profile.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (pdir / "profile.env").write_text(
        env_text if env_text is not None else f"FAKE_API_KEY=key-for-{profile_id}\n",
        encoding="utf-8",
    )
    for name in skills or []:
        sdir = pdir / "skills" / name
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")
    return pdir


async def _call(**kwargs) -> dict:
    return json.loads(await C.handler(**kwargs))


def _jobs() -> list[dict]:
    with S._tx() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM cron_jobs ORDER BY id").fetchall()]


def _audit() -> list[dict]:
    with S._tx() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM cron_job_audit").fetchall()]


def _run_log(job_id: str) -> list[dict]:
    with S._tx() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM cron_run_log WHERE job_id = ? ORDER BY id", (job_id,)
        ).fetchall()]


def _agent_runs() -> list[dict]:
    conn = sqlite3.connect(os.environ["SHEPHERD_FLOW_DB_PATH"])
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM agent_runs ORDER BY created_at_ms, run_id"
        ).fetchall()]
    finally:
        conn.close()


def _codes(entries: list[dict]) -> list[str]:
    return [e["code"] for e in entries]


def _draft_job(**kw) -> dict:
    """一条能过预检的 script 草稿（调用方按需改字段）。"""
    job = {
        "id": P.DRAFT_ID,
        "_draft": True,
        "name": "draft job",
        "schedule": CONTRACT,
        "job_type": "script",
        "participation": "script",
        "command": "echo hi",
        "owner": CALLER,
        "delivery_target": "home",
        "reaction": "on_failure",
        "max_runs": 5,
        "timeout_seconds": 60,
    }
    job.update(kw)
    return job


class FakeAdapter:
    def __init__(self):
        self.sent: list = []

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


async def _wait_card(adapter) -> str:
    for _ in range(300):
        if adapter.sent:
            return adapter.sent[0][1].id
        await asyncio.sleep(0.01)
    raise AssertionError("approval card was not sent")


def _direct_job(job_id: str = "job-1", **kw) -> dict:
    params = dict(
        name="direct job", schedule=CONTRACT, job_type="script",
        command="echo hi", owner=CALLER, created_by="cli:tester", max_runs=2,
    )
    params.update(kw)
    return S.create_job(job_id=job_id, **params)


# ── 1. preflight 单测 ─────────────────────────────────────────

class TestPreflight:

    def test_valid_draft_passes_with_next_runs(self):
        out = P.validate_job(_draft_job())
        assert out["ok"] is True
        assert out["errors"] == []
        assert len(out["resolved"]["next_runs"]) == 3
        assert out["resolved"]["home_exists"] is True
        assert out["resolved"]["credentials_loaded"] is True
        assert out["resolved"]["delivery_target_resolved"] == "feishu:oc_owner"
        assert out["unsupported"] == []

    def test_missing_skill_reported(self):
        out = P.validate_job(_draft_job(skills="known-skill, ghost-skill"))
        assert out["ok"] is False
        assert "skill_not_found" in _codes(out["errors"])
        found = {s["name"]: s["found"] for s in out["resolved"]["skills"]}
        assert found == {"known-skill": True, "ghost-skill": False}

    def test_missing_binary_is_blocking(self):
        out = P.validate_job(_draft_job(command="no-such-binary-xyz-121 --flag"))
        assert out["ok"] is False
        assert "command_not_found" in _codes(out["errors"])
        assert out["resolved"]["command"]["verified"] is False

    def test_compound_command_is_warning_only(self):
        out = P.validate_job(_draft_job(command="echo hi && echo bye"))
        assert out["ok"] is True
        assert "command_not_fully_verified" in _codes(out["warnings"])
        assert out["resolved"]["command"]["verified"] is False

    def test_bad_schedule_is_blocking(self):
        out = P.validate_job(_draft_job(schedule="not a cron"))
        assert out["ok"] is False
        assert "schedule_invalid" in _codes(out["errors"])
        assert out["resolved"]["next_runs"] == []

    def test_missing_home_channel_is_blocking(self):
        # OTHER 没有 home_channel ⇒ home 目标解析不出来
        out = P.validate_job(_draft_job(owner=OTHER))
        assert out["ok"] is False
        assert "delivery_target_unresolved" in _codes(out["errors"])

    def test_unauthorized_target_is_blocking(self):
        out = P.validate_job(_draft_job(delivery_target="feishu:oc_not_allowed"))
        assert out["ok"] is False
        assert "delivery_target_not_allowed" in _codes(out["errors"])

    def test_allowed_target_passes(self):
        out = P.validate_job(_draft_job(delivery_target=ALLOWED_CHAT))
        assert out["ok"] is True
        assert out["resolved"]["delivery_target"] == ALLOWED_CHAT

    def test_reaction_never_skips_target_check(self):
        out = P.validate_job(_draft_job(reaction="never", delivery_target="feishu:oc_bad"))
        assert out["ok"] is True
        assert "delivery_disabled" in _codes(out["warnings"])

    def test_owner_missing_and_not_found(self):
        assert "owner_missing" in _codes(P.validate_job(_draft_job(owner=""))["errors"])
        ghost = P.validate_job(_draft_job(owner="no-such-owner"))
        assert "owner_not_found" in _codes(ghost["errors"])

    def test_home_missing_is_blocking(self):
        import shutil

        shutil.rmtree(Path(os.environ["SHEPHERD_HOME"]) / "profiles" / CALLER / "home")
        out = P.validate_job(_draft_job())
        assert "home_missing" in _codes(out["errors"])
        assert out["resolved"]["home_exists"] is False

    def test_credentials_absent_is_warning_only(self):
        pdir = Path(os.environ["SHEPHERD_HOME"]) / "profiles" / CALLER
        (pdir / "profile.env").write_text("", encoding="utf-8")
        out = P.validate_job(_draft_job())
        assert out["ok"] is True
        assert "credentials_absent" in _codes(out["warnings"])
        assert out["resolved"]["credentials_loaded"] is False

    def test_cron_disabled_is_warning_only(self):
        _make_profile(Path(os.environ["SHEPHERD_HOME"]), CALLER, chat_id="oc_owner",
                      allowlist=[ALLOWED_CHAT], skills=["known-skill"], cron_enabled=False)
        out = P.validate_job(_draft_job())
        assert out["ok"] is True
        assert "cron_disabled" in _codes(out["warnings"])

    @pytest.mark.parametrize("kw,code", [
        ({"max_runs": 0}, "max_runs_invalid"),
        ({"max_runs": None}, "max_runs_invalid"),
        ({"timeout_seconds": 0}, "timeout_invalid"),
        ({"timeout_seconds": P.TIMEOUT_LIMIT + 1}, "timeout_invalid"),
        ({"until": "2020-01-01"}, "until_invalid"),
        ({"until": "not-a-date"}, "until_invalid"),
    ])
    def test_draft_bounds(self, kw, code):
        assert code in _codes(P.validate_job(_draft_job(**kw))["errors"])

    @pytest.mark.parametrize("job_type,kw,expect", [
        ("script", {"command": ""}, "command_missing"),
        ("agent", {"job_type": "agent", "participation": "agent", "prompt": ""},
         "prompt_missing"),
        ("agent", {"job_type": "agent", "participation": "agent", "prompt": "p",
                   "agent_segment": ""}, "agent_segment_missing"),
        ("hybrid", {"job_type": "hybrid", "participation": "hybrid", "command": "echo hi",
                    "agent_segment": "s", "handoff_format": ""}, "handoff_format_missing"),
        ("bogus", {"job_type": "bogus"}, "job_type_invalid"),
    ])
    def test_participation_required_fields(self, job_type, kw, expect):
        assert expect in _codes(P.validate_job(_draft_job(**kw))["errors"])

    def test_secret_never_echoed(self):
        pdir = Path(os.environ["SHEPHERD_HOME"]) / "profiles" / CALLER
        (pdir / "profile.env").write_text(f"FAKE_TOKEN={SENTINEL}\n", encoding="utf-8")
        out = P.validate_job(_draft_job(command=f"echo {SENTINEL}"))
        blob = json.dumps(out, ensure_ascii=False)
        assert SENTINEL not in blob

    def test_validate_is_read_only(self):
        before_jobs = _jobs()
        before_audit = _audit()
        P.validate_job(_draft_job())
        P.validate_job(_draft_job(schedule="bad", command="nope-nope-nope"))
        assert _jobs() == before_jobs
        assert _audit() == before_audit
        assert _run_log("draft") == []
        assert _agent_runs() == []


# ── 2. 工具动作 validate ──────────────────────────────────────

class TestValidateAction:

    async def test_draft_path_ok(self):
        out = await _call(
            action="validate", name="d", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=5,
        )
        assert out["status"] == "ok"
        assert out["valid"] is True
        assert out["errors"] == []
        assert out["resolved"]["next_runs"]
        assert _jobs() == []          # 不落库

    async def test_draft_path_invalid_still_status_ok(self):
        out = await _call(
            action="validate", name="d", schedule="bogus", job_type="script",
            command="echo hi", max_runs=5,
        )
        assert out["status"] == "ok"        # 设计 §4.1：不伪装成 tool rejection
        assert out["valid"] is False
        assert "schedule_invalid" in _codes(out["errors"])

    async def test_job_id_path_ok(self):
        _direct_job("job-a")
        out = await _call(action="validate", job_id="job-a")
        assert out["status"] == "ok" and out["valid"] is True
        assert out["job_id"] == "job-a"

    async def test_job_id_path_invalid_job(self):
        _direct_job("job-b", skills="ghost-skill")
        out = await _call(action="validate", job_id="job-b")
        assert out["status"] == "ok" and out["valid"] is False
        assert "skill_not_found" in _codes(out["errors"])

    async def test_both_job_id_and_draft_rejected(self):
        out = await _call(action="validate", job_id="job-a", name="d", schedule=CONTRACT)
        assert out["status"] == "rejected"
        assert out["error"] == "job_id_or_draft"

    async def test_neither_rejected(self):
        out = await _call(action="validate")
        assert out["status"] == "rejected"
        assert out["error"] == "job_id_required"

    async def test_other_owner_job_not_owned(self):
        _direct_job("job-other", owner=OTHER)
        out = await _call(action="validate", job_id="job-other")
        assert out["status"] == "rejected"
        assert out["error"] == "not_owned"

    async def test_missing_job_not_found(self):
        out = await _call(action="validate", job_id="ghost")
        assert out["status"] == "rejected"
        assert out["error"] == "not_found"

    async def test_no_side_effects(self, approval):
        out = await _call(
            action="validate", name="d", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=5,
        )
        assert out["valid"] is True
        assert approval.adapter.sent == []       # 不弹审批
        assert _jobs() == [] and _audit() == []
        assert _agent_runs() == []


# ── 3. 工具动作 dry_run ───────────────────────────────────────

class TestDryRunAction:

    async def test_script_job_plan_and_unsupported(self):
        _direct_job("job-s")
        out = await _call(action="dry_run", job_id="job-s")
        assert out["status"] == "ok"
        assert out["dry_run"] is True
        assert out["valid"] is True
        plan = out["plan"]
        assert plan["job_id"] == "job-s"
        assert len(plan["next_runs"]) == 3
        assert plan["command"] == "echo hi"
        assert out["unsupported"] == [{"step": "script", "reason": "dry_run_static_only"}]

    async def test_agent_job_unsupported_agent(self):
        _direct_job("job-a", job_type="agent", command=None, prompt="summarise",
                    agent_segment="summarise")
        out = await _call(action="dry_run", job_id="job-a")
        assert out["unsupported"] == [{"step": "agent", "reason": "dry_run_static_only"}]

    async def test_hybrid_job_unsupported_both(self):
        _direct_job("job-h", job_type="hybrid", command="echo hi", agent_segment="s",
                    handoff_format="json")
        out = await _call(action="dry_run", job_id="job-h")
        assert out["unsupported"] == [
            {"step": "script", "reason": "dry_run_static_only"},
            {"step": "agent", "reason": "dry_run_static_only"},
        ]

    async def test_invalid_job_reports_errors(self):
        _direct_job("job-bad", skills="ghost-skill")
        out = await _call(action="dry_run", job_id="job-bad")
        assert out["status"] == "ok"
        assert out["valid"] is False
        assert "skill_not_found" in _codes(out["errors"])

    async def test_other_owner_job_not_owned(self):
        _direct_job("job-other", owner=OTHER)
        out = await _call(action="dry_run", job_id="job-other")
        assert out["status"] == "rejected"
        assert out["error"] == "not_owned"

    async def test_missing_job_id_rejected(self):
        out = await _call(action="dry_run")
        assert out["status"] == "rejected"
        assert out["error"] == "job_id_required"

    async def test_dry_run_does_not_execute_or_record(self, approval):
        _direct_job("job-s", command="echo hi > /tmp/should_not_exist_121")
        out = await _call(action="dry_run", job_id="job-s")
        assert out["valid"] is True
        assert not Path("/tmp/should_not_exist_121").exists()
        assert _run_log("job-s") == []
        assert _agent_runs() == []
        assert approval.adapter.sent == []


# ── 4. 工具动作 run_once ──────────────────────────────────────

class TestRunOnceAction:

    async def test_no_approval_context_fail_closed(self, approval, monkeypatch):
        _direct_job("job-r")
        monkeypatch.setattr(C, "_chat_id", "")
        out = await _call(action="run_once", job_id="job-r", request_id=VALID_RID)
        assert out["status"] == "rejected"
        assert out["error"] == "approval_context_unavailable"
        assert _run_log("job-r") == []

    async def test_recursion_denied(self, approval, monkeypatch):
        _direct_job("job-r")
        monkeypatch.setenv(_executor.CRON_CONTEXT_ENV, "job-x")
        out = await _call(action="run_once", job_id="job-r")
        assert out["status"] == "rejected"
        assert out["error"] == "recursion_denied"
        assert _run_log("job-r") == []

    async def test_recursion_allows_validate_and_dry_run(self, monkeypatch):
        _direct_job("job-r")
        monkeypatch.setenv(_executor.CRON_CONTEXT_ENV, "job-x")
        v = await _call(action="validate", job_id="job-r")
        d = await _call(action="dry_run", job_id="job-r")
        assert v["status"] == "ok" and v["valid"] is True
        assert d["status"] == "ok" and d["dry_run"] is True

    @pytest.mark.parametrize("rid", ["short", "bad id!", "x" * 70, "-starts-with-dash"])
    async def test_invalid_request_id(self, approval, rid):
        _direct_job("job-r")
        out = await _call(action="run_once", job_id="job-r", request_id=rid)
        assert out["status"] == "rejected"
        assert out["error"] == "invalid_request_id"

    async def test_preflight_failure_does_not_ask_approval(self, approval):
        _direct_job("job-bad", skills="ghost-skill")
        out = await _call(action="run_once", job_id="job-bad", request_id=VALID_RID)
        assert out["status"] == "rejected"
        assert out["error"] == "preflight_failed"
        assert "skill_not_found" in _codes(out["errors"])
        assert approval.adapter.sent == []          # 明知不可执行 ⇒ 不打扰人类
        assert _run_log("job-bad") == []

    async def test_rejected_does_not_execute(self, approval):
        _direct_job("job-r")
        task = asyncio.create_task(_call(action="run_once", job_id="job-r",
                                         request_id=VALID_RID))
        approval_id = await _wait_card(approval.adapter)
        await approval.engine.resolve(approval_id, "reject", decided_by="ou")
        out = await task
        assert out["status"] == "run_once_rejected"
        assert out["executed"] is False
        assert _run_log("job-r") == []
        assert _agent_runs() == []

    async def test_approved_executes_once_without_touching_quota(self, approval):
        _direct_job("job-r", max_runs=1)
        before = _jobs()[0]
        task = asyncio.create_task(_call(action="run_once", job_id="job-r",
                                         request_id=VALID_RID))
        approval_id = await _wait_card(approval.adapter)
        # 审批卡只列摘要，不含 command 原文
        card_req = approval.adapter.sent[0][1]
        assert card_req.action == "cron.run_once"
        await approval.engine.resolve(approval_id, "approve", decided_by="ou")
        out = await task

        assert out["status"] == "ok"
        assert out["trigger_kind"] == "manual"
        assert out["quota_effect"] == "none"
        assert out["request_id"] == VALID_RID
        assert out["deduplicated"] is False
        assert out["run_id"]
        assert out["next_run_at"] == before.get("next_run_at")

        after = _jobs()[0]
        for field in ("status", "next_run_at", "run_count", "fail_count", "stop_reason",
                      "last_result", "last_error", "exhaustion_notified_at",
                      "max_runs", "until"):
            assert after.get(field) == before.get(field), field
        assert after["running_since"] is None

        logs = _run_log("job-r")
        assert len(logs) == 1
        assert logs[0]["status"] == "ok"
        assert logs[0]["trigger_kind"] == "manual"
        assert logs[0]["run_id"] == out["run_id"]

        runs = [r for r in _agent_runs() if r["source_job_id"] == "job-r"]
        assert len(runs) == 1
        assert runs[0]["trigger_kind"] == "manual"
        assert runs[0]["request_id"] == f"tool:{VALID_RID}"

    async def test_manual_run_never_exhausts_quota(self, approval):
        """手动连跑多次也不把任务停掉（手动轮不扣 run_count / fail_count）。"""
        _direct_job("job-r", max_runs=1)
        for rid in ("req-0001-aaaa", "req-0002-bbbb", "req-0003-cccc"):
            task = asyncio.create_task(_call(action="run_once", job_id="job-r",
                                             request_id=rid))
            approval_id = await _wait_card(approval.adapter)
            approval.adapter.sent.clear()
            await approval.engine.resolve(approval_id, "approve", decided_by="ou")
            out = await task
            assert out["status"] == "ok", out
        job = _jobs()[0]
        assert job["status"] == "active"
        assert job["run_count"] == 0 and job["fail_count"] == 0
        assert job["stop_reason"] is None
        assert len(_run_log("job-r")) == 3

    async def test_idempotent_replay_does_not_rerun_or_reask(self, approval):
        _direct_job("job-r")
        task = asyncio.create_task(_call(action="run_once", job_id="job-r",
                                         request_id=VALID_RID))
        approval_id = await _wait_card(approval.adapter)
        approval.adapter.sent.clear()
        await approval.engine.resolve(approval_id, "approve", decided_by="ou")
        first = await task
        assert first["status"] == "ok"

        second = await _call(action="run_once", job_id="job-r", request_id=VALID_RID)
        assert second["deduplicated"] is True
        assert second["run_id"] == first["run_id"]
        assert second["status"] == "ok"
        assert approval.adapter.sent == []          # 不再弹卡
        assert len(_run_log("job-r")) == 1
        assert len(_agent_runs()) == 1

    async def test_different_request_id_creates_new_run(self, approval):
        _direct_job("job-r")
        for rid in ("req-0001-aaaa", "req-0002-bbbb"):
            task = asyncio.create_task(_call(action="run_once", job_id="job-r",
                                             request_id=rid))
            approval_id = await _wait_card(approval.adapter)
            approval.adapter.sent.clear()
            await approval.engine.resolve(approval_id, "approve", decided_by="ou")
            out = await task
            assert out["deduplicated"] is False
        assert len(_run_log("job-r")) == 2
        assert len(_agent_runs()) == 2

    async def test_in_progress_run_returns_in_progress(self, approval):
        _direct_job("job-r")
        # 造一个同 request_id 的非终态 run（模拟调度器那边刚建好、还没跑完）
        job = _jobs()[0]
        run = LINK.create_run(
            job_id="job-r", owner_profile=CALLER, trigger_kind="manual",
            run_marker="m1", request_id=f"tool:{VALID_RID}",
        )
        assert run["created"] is True
        out = await _call(action="run_once", job_id="job-r", request_id=VALID_RID)
        assert out["status"] == "in_progress"
        assert out["deduplicated"] is True
        assert out["run_id"] == run["run_id"]
        assert approval.adapter.sent == []
        assert len(_run_log("job-r")) == 0
        assert job["running_since"] is None

    async def test_job_running_rejected_when_occupied(self, approval):
        _direct_job("job-r")
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET running_since = ? WHERE id = ?",
                ("2020-01-01 00:00:00", "job-r"),
            )
        task = asyncio.create_task(_call(action="run_once", job_id="job-r",
                                         request_id=VALID_RID))
        approval_id = await _wait_card(approval.adapter)
        await approval.engine.resolve(approval_id, "approve", decided_by="ou")
        out = await task
        assert out["status"] == "rejected"
        assert out["error"] == "job_running"
        assert _run_log("job-r") == []

    async def test_validate_other_job_rejected(self, approval):
        _direct_job("job-other", owner=OTHER)
        out = await _call(action="run_once", job_id="job-other")
        assert out["status"] == "rejected"
        assert out["error"] == "not_owned"
        assert approval.adapter.sent == []

    def test_policy_levels(self):
        actions = C.CRON_TOOL_DEF["policy"]["actions"]
        assert actions["validate"]["risk"] == "read_only"
        assert actions["dry_run"]["risk"] == "read_only"
        assert actions["validate"].get("approval") is None
        assert actions["dry_run"].get("approval") is None
        assert actions["run_once"]["approval"] == "P0"
        assert C.tool_policy.approval_level("cron", action="run_once") == "P0"
        # 只读动作没有审批档（与 list / show 同级：默认最低档）
        read_level = C.tool_policy.approval_level("cron", action="list")
        assert C.tool_policy.approval_level("cron", action="validate") == read_level
        assert C.tool_policy.approval_level("cron", action="dry_run") == read_level
        assert read_level != "P0"


# ── 5. 调度器层：手动轮不扣额度 / 幂等 / 并发 ────────────────

class TestSchedulerManualRound:

    async def test_manual_round_touches_nothing_but_running_state(self):
        _direct_job("job-m", max_runs=1)
        before = _jobs()[0]
        sched = S.CronScheduler()
        result = await sched.run_job_once("job-m")
        assert result["status"] == "ok"
        after = _jobs()[0]
        for field in ("status", "next_run_at", "run_count", "fail_count",
                      "stop_reason", "last_result", "last_error"):
            assert after.get(field) == before.get(field), field
        logs = _run_log("job-m")
        assert len(logs) == 1 and logs[0]["trigger_kind"] == "manual"

    async def test_failed_manual_round_does_not_count_failure(self):
        _direct_job("job-f", command="exit 3")
        sched = S.CronScheduler()
        out = await sched.run_job_once("job-f")
        assert out["status"] != "ok"
        job = _jobs()[0]
        assert job["fail_count"] == 0
        assert job["status"] == "active"
        assert job["stop_reason"] is None

    async def test_request_id_dedup_at_scheduler_level(self):
        _direct_job("job-d")
        sched = S.CronScheduler()
        first = await sched.run_job_once("job-d", request_id="tool:dup-1")
        assert first.get("deduplicated") is False
        second = await sched.run_job_once("job-d", request_id="tool:dup-1")
        assert second["deduplicated"] is True
        assert second["run_id"] == first["run_id"]
        assert len(_run_log("job-d")) == 1
        runs = _agent_runs()
        assert len(runs) == 1
        assert runs[0]["request_id"] == "tool:dup-1"

    async def test_running_job_raises_job_running_error(self):
        _direct_job("job-x")
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET running_since = ? WHERE id = ?",
                ("2020-01-01 00:00:00", "job-x"),
            )
        with pytest.raises(S.CronJobRunningError):
            await S.CronScheduler().run_job_once("job-x")
        # CronError 子类：既有按 CronError 捕获的调用方行为不变
        assert issubclass(S.CronJobRunningError, S.CronError)
        assert _run_log("job-x") == []


# ── 6. SelfGuard：CLI 旁路名单 ────────────────────────────────

class TestSelfGuardCronBypass:

    @pytest.mark.parametrize("cmd", [
        "shepherd cron run-once job-1",
        "shepherd cron delivery-retry run-1",
        "shepherd cron delivery-reconcile job-1 --run-id r1",
        "shepherd cron run-once --job-id job-1",
    ])
    def test_new_cron_writes_blocked(self, cmd):
        result = check_command(cmd)
        assert result.blocked is True
        assert result.category == "cron_bypass"
        assert result.decision == "deny"

    @pytest.mark.parametrize("cmd", [
        "grep -rn 'shepherd cron run-once' docs/",
        "echo 'use shepherd cron run-once to test'",
    ])
    def test_narrative_forms_not_flagged(self, cmd):
        assert check_command(cmd).blocked is False


# ── 7. run_once 撞命名资源锁（041 · #123）────────────────────

class TestRunOnceLockConflict:

    async def test_lock_conflict_maps_to_rejected_without_run(self, approval):
        """#121 工具层映射：锁冲突 ⇒ rejected / lock_conflict（带锁名，不建 run）。"""
        _direct_job("job-lock", resource_locks="gpu")
        RL.acquire("other-job", ["gpu"], "lock:other:1", 300)

        task = asyncio.create_task(
            _call(action="run_once", job_id="job-lock", request_id=VALID_RID)
        )
        approval_id = await _wait_card(approval.adapter)
        await approval.engine.resolve(approval_id, "approve", decided_by="ou")
        out = await task

        assert out["status"] == "rejected"
        assert out["error"] == "lock_conflict"
        assert "gpu" in out["message"]
        assert [c["name"] for c in out["conflicts"]] == ["gpu"]
        assert out["conflicts"][0]["job_id"] == "other-job"
        assert _run_log("job-lock") == []
        assert _agent_runs() == []
        row = [j for j in _jobs() if j["id"] == "job-lock"][0]
        assert row["running_since"] is None
        assert row["run_count"] == 0
        assert row["next_run_at"] is not None

    async def test_lock_conflict_does_not_consume_other_jobs_lock(self, approval):
        _direct_job("job-lock2", resource_locks=["gpu", "db"])
        RL.acquire("other-job", ["gpu"], "lock:other:1", 300)

        task = asyncio.create_task(
            _call(action="run_once", job_id="job-lock2", request_id=VALID_RID)
        )
        approval_id = await _wait_card(approval.adapter)
        await approval.engine.resolve(approval_id, "approve", decided_by="ou")
        out = await task
        assert out["error"] == "lock_conflict"
        # 全有或全无：db 没有被本次请求拿走
        assert RL.active_for(["db", "gpu"])[0]["name"] == "gpu"
        assert RL.active_for_job("job-lock2") == []
