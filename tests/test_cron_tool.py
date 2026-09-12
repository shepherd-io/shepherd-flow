"""cron 工具通道行为测试 · cron tool channel behaviour tests.

设计文档 · Design: docs/design/scheduling.md §九（任务的定义与操作 —— 双通道并存）

覆盖 · Coverage:
  - 智能体侧六条边界（归属 = 调用者 / 执行体白名单 / 投递目标白名单 / 上限 /
    递归防护 / 表达式校验不落库）
  - 归属门禁：只能管理自己名下的任务（读操作放行）
  - 双通道协同：`terminal` 直调 `shepherd cron create/update/remove` 被 SelfGuard 拦截，
    只读子命令与叙述形态不误伤
  - 递归防护的执行前提：`cron/executor.py` 拉起归属智能体时注入 SHEPHERD_CRON_CONTEXT
  - 注册与可见性：core/loop.py 注册进 registry

Design: docs/design/scheduling.md §九
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml

from shepherd.cron import executor as _executor
from shepherd.cron import scheduler as S
from shepherd.migration_runner import MigrationRunner
from shepherd.security.self_guard import check_command
from shepherd.tools import cron_tool as C
from shepherd.tools.terminal import terminal as terminal_tool

FRAMEWORK_ROOT = Path(S.__file__).resolve().parents[3]
CALLER = "test-owner"
OTHER = "other-owner"
CONTRACT = "* * * * *"


# ── fixtures ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """每例独立 runtime.db / memory.db + 两个可解析的归属 profile（绝不碰生产数据）。"""
    runtime = tmp_path / "runtime.db"
    memory = tmp_path / "memory.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(memory))
    monkeypatch.setenv("SHEPHERD_PROFILE", CALLER)
    monkeypatch.delenv(_executor.CRON_CONTEXT_ENV, raising=False)
    _make_profile(tmp_path, CALLER, chat_id="oc_owner")
    _make_profile(tmp_path, OTHER, chat_id="oc_other")
    MigrationRunner(
        db_path=str(memory),
        migrations_dir=str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations"),
    ).run_all()
    conn = sqlite3.connect(str(runtime))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS sessions (
               id TEXT PRIMARY KEY,
               profile_id TEXT NOT NULL,
               user_id TEXT,
               platform TEXT DEFAULT 'feishu',
               mode TEXT DEFAULT 'daily',
               title TEXT,
               message_count INTEGER DEFAULT 0,
               token_count INTEGER DEFAULT 0,
               compression_count INTEGER DEFAULT 0,
               created_at TEXT DEFAULT (datetime('now', 'localtime')),
               updated_at TEXT DEFAULT (datetime('now', 'localtime')),
               ended_at TEXT
           )"""
    )
    conn.commit()
    conn.close()
    S.ensure_schema()
    yield


def _make_profile(home, profile_id: str, *, chat_id: str = "") -> None:
    pdir = Path(home) / "profiles" / profile_id
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    cfg = {"deployment": {}, "model": {"default": f"{profile_id}-model"}}
    if chat_id:
        cfg["deployment"]["home_channel"] = {"feishu_chat_id": chat_id}
    (pdir / "profile.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (pdir / "profile.env").write_text("FAKE_API_KEY=key-for-tests\n", encoding="utf-8")


# ── helpers ───────────────────────────────────────────────────

async def _call(**kwargs) -> dict:
    return json.loads(await C.handler(**kwargs))


def _jobs() -> list[dict]:
    with S._tx() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM cron_jobs").fetchall()]


def _audit() -> list[dict]:
    with S._tx() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM cron_job_audit").fetchall()]


def _script_owner_job(job_id: str = "foreign-1", owner: str = OTHER) -> dict:
    """以 CLI 身份给**他人**登记一条任务（工具侧不得改动它）。"""
    return S.create_job(
        job_id=job_id, name="foreign job", schedule=CONTRACT, job_type="script",
        command="echo hi", owner=owner, created_by="cli:root", max_runs=5,
    )


# ── 边界 1：归属强制 = 调用者 ─────────────────────────────────

class TestOwnerIsCaller:

    async def test_create_persists_caller_as_owner(self):
        out = await _call(
            action="create", name="daily digest", schedule=CONTRACT, job_type="script",
            command="echo digest", max_runs=10,
        )
        assert out["status"] == "created"
        job = _jobs()[0]
        assert job["owner"] == CALLER
        assert job["created_by"] == f"agent:{CALLER}"
        assert out["owner"] == CALLER and out["created_by"] == f"agent:{CALLER}"

    async def test_audit_trail_records_agent_identity(self):
        await _call(
            action="create", name="audited", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=3, reason="unit test",
        )
        rows = [r for r in _audit() if r["field"] == "(created)"]
        assert rows and rows[0]["changed_by"] == f"agent:{CALLER}"
        assert rows[0]["reason"] == "unit test"

    def test_owner_and_created_by_not_exposed_as_params(self):
        props = C.CRON_TOOL_DEF["input_schema"]["properties"]
        assert "owner" not in props
        assert "created_by" not in props

    async def test_caller_comes_from_security_roles(self, monkeypatch):
        monkeypatch.setenv("SHEPHERD_PROFILE", OTHER)
        out = await _call(
            action="create", name="other agent job", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=2,
        )
        assert out["status"] == "created"
        assert _jobs()[0]["owner"] == OTHER


# ── 边界 2：执行体白名单 ──────────────────────────────────────

class TestJobTypeWhitelist:

    @pytest.mark.parametrize("job_type", ["backup", "cleanup", "curator"])
    async def test_maintenance_types_rejected(self, job_type):
        out = await _call(
            action="create", name="maintenance", schedule=CONTRACT, job_type=job_type,
            command="rm -rf /tmp/x", max_runs=1,
        )
        assert out["status"] == "rejected"
        assert out["error"] == "job_type_forbidden"
        assert job_type in out["message"]
        assert _jobs() == []  # 未落库

    @pytest.mark.parametrize("job_type,extra", [
        ("script", {"command": "echo hi"}),
        ("agent", {"prompt": "summarise", "agent_segment": "summarise"}),
        ("hybrid", {"command": "echo hi", "agent_segment": "summarise",
                    "handoff_format": "json"}),
    ])
    async def test_allowed_types_accepted(self, job_type, extra):
        out = await _call(
            action="create", name=f"job {job_type}", schedule=CONTRACT,
            job_type=job_type, max_runs=4, **extra,
        )
        assert out["status"] == "created"
        assert _jobs()[0]["job_type"] == job_type


# ── 边界 3：投递目标白名单 ────────────────────────────────────

class TestDeliveryTargetWhitelist:

    async def test_explicit_feishu_chat_rejected(self):
        out = await _call(
            action="create", name="leak", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, delivery_target="feishu:oc_other_chat",
        )
        assert out["status"] == "rejected"
        assert out["error"] == "delivery_target_forbidden"
        assert "feishu:oc_other_chat" in out["message"]
        assert _jobs() == []

    async def test_flute_agent_target_rejected(self):
        out = await _call(
            action="create", name="leak", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, delivery_target="flute:other-owner",
        )
        assert out["status"] == "rejected"
        assert out["error"] == "delivery_target_forbidden"

    @pytest.mark.parametrize("target", ["home", "origin"])
    async def test_home_and_origin_allowed(self, target, monkeypatch):
        monkeypatch.setenv("SHEPHERD_ORIGIN", "feishu:oc_origin")
        out = await _call(
            action="create", name=f"target {target}", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, delivery_target=target,
        )
        assert out["status"] == "created"
        assert _jobs()[0]["delivery_target"] == target


# ── 边界 4：上限强制 ──────────────────────────────────────────

class TestCaps:

    async def test_max_runs_required_for_agents(self):
        out = await _call(
            action="create", name="unbounded", schedule=CONTRACT, job_type="script",
            command="echo hi",
        )
        assert out["status"] == "rejected"
        assert out["error"] == "max_runs_required"
        assert str(C.MAX_RUNS_LIMIT) in out["message"]
        assert _jobs() == []

    @pytest.mark.parametrize("max_runs", [0, -1, C.MAX_RUNS_LIMIT + 1, 9999])
    async def test_max_runs_out_of_range(self, max_runs):
        out = await _call(
            action="create", name="bad cap", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=max_runs,
        )
        assert out["status"] == "rejected"
        assert out["error"] == "max_runs_out_of_range"
        assert _jobs() == []

    async def test_timeout_default_and_cap(self):
        ok = await _call(
            action="create", name="default timeout", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1,
        )
        assert ok["status"] == "created"
        assert _jobs()[0]["timeout_seconds"] == C.DEFAULT_TIMEOUT_SECONDS

        bad = await _call(
            action="create", name="too long", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, timeout_seconds=C.TIMEOUT_LIMIT + 1,
        )
        assert bad["status"] == "rejected"
        assert bad["error"] == "timeout_out_of_range"
        assert len(_jobs()) == 1  # 只有第一条落库了

    async def test_timeout_at_cap_allowed(self):
        out = await _call(
            action="create", name="at cap", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, timeout_seconds=C.TIMEOUT_LIMIT,
        )
        assert out["status"] == "created"
        assert _jobs()[0]["timeout_seconds"] == C.TIMEOUT_LIMIT


# ── 边界 6：表达式校验（复用 validate_schedule）───────────────

class TestScheduleValidation:

    @pytest.mark.parametrize("expr", ["", "not a cron", "* * *", "99 99 99 99 99"])
    async def test_invalid_schedule_rejected_and_not_stored(self, expr):
        out = await _call(
            action="create", name="bad expr", schedule=expr, job_type="script",
            command="echo hi", max_runs=1,
        )
        assert out["status"] == "rejected"
        assert out["error"] == "invalid_schedule"
        assert _jobs() == []  # 明确报错 + 不落库

    async def test_valid_expression_stored(self):
        out = await _call(
            action="create", name="good expr", schedule="0 9 * * *", job_type="script",
            command="echo hi", max_runs=1,
        )
        assert out["status"] == "created"
        assert _jobs()[0]["schedule"] == "0 9 * * *"


# ── 边界 5：递归防护（+ 执行前提）──────────────────────────────

class TestRecursionGuard:

    async def test_create_denied_when_launched_by_scheduled_job(self, monkeypatch):
        monkeypatch.setenv(_executor.CRON_CONTEXT_ENV, "job-abc123")
        out = await _call(
            action="create", name="recursive", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1,
        )
        assert out["status"] == "rejected"
        assert out["error"] == "recursion_denied"
        assert out["invoked_by"] == "job-abc123"
        assert _jobs() == []

    async def test_no_marker_no_denial(self):
        out = await _call(
            action="create", name="normal", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1,
        )
        assert out["status"] == "created"


class TestExecutorInjectsMarker:

    def test_owner_env_scope_injects_and_restores(self, monkeypatch):
        monkeypatch.delenv(_executor.CRON_CONTEXT_ENV, raising=False)
        env = _executor.OwnerEnvironment(owner=CALLER)
        with _executor.owner_env_scope(env, cron_context="job-42"):
            assert os.environ[_executor.CRON_CONTEXT_ENV] == "job-42"
        assert _executor.CRON_CONTEXT_ENV not in os.environ

    def test_owner_env_scope_restores_previous_value(self, monkeypatch):
        monkeypatch.setenv(_executor.CRON_CONTEXT_ENV, "outer-job")
        env = _executor.OwnerEnvironment(owner=CALLER)
        with _executor.owner_env_scope(env, cron_context="job-99"):
            assert os.environ[_executor.CRON_CONTEXT_ENV] == "job-99"
        assert os.environ[_executor.CRON_CONTEXT_ENV] == "outer-job"

    def test_without_cron_context_marker_untouched(self, monkeypatch):
        monkeypatch.delenv(_executor.CRON_CONTEXT_ENV, raising=False)
        env = _executor.OwnerEnvironment(owner=CALLER)
        with _executor.owner_env_scope(env):
            assert _executor.CRON_CONTEXT_ENV not in os.environ

    async def test_agent_runner_sets_marker_during_run(self, monkeypatch):
        seen: dict[str, str] = {}

        async def _fake_agent_loop(prompt, config, **kwargs):
            seen["marker"] = os.environ.get(_executor.CRON_CONTEXT_ENV, "")
            seen["profile"] = os.environ.get("SHEPHERD_PROFILE", "")
            return "done"

        import shepherd.core.loop as loop_mod

        monkeypatch.setattr(loop_mod, "agent_loop", _fake_agent_loop)
        env = _executor.OwnerEnvironment(owner=CALLER, config={"max_turns": 3})
        text = await _executor.default_agent_runner(
            {"id": "job-777", "owner": CALLER, "prompt": "hi"}, None, env=env,
        )
        assert text == "done"
        assert seen["marker"] == "job-777"
        assert seen["profile"] == CALLER
        assert _executor.CRON_CONTEXT_ENV not in os.environ

    async def test_scheduled_agent_cannot_register_end_to_end(self, monkeypatch):
        """端到端：定时任务唤起 → 执行体注入标记 → 智能体调 cron 工具 → 递归拒绝。"""
        observed: dict[str, Any] = {}

        async def _fake_agent_loop(prompt, config, **kwargs):
            # 模拟「被唤起的智能体在运行中调用 cron 工具登记新任务」
            observed["result"] = json.loads(await C.handler(
                action="create", name="child job", schedule=CONTRACT, job_type="script",
                command="echo hi", max_runs=1,
            ))
            return "ok"

        import shepherd.core.loop as loop_mod

        monkeypatch.setattr(loop_mod, "agent_loop", _fake_agent_loop)
        env = _executor.OwnerEnvironment(owner=CALLER, config={"max_turns": 3})
        await _executor.default_agent_runner(
            {"id": "job-parent", "owner": CALLER, "prompt": "go"}, None, env=env,
        )
        assert observed["result"]["status"] == "rejected"
        assert observed["result"]["error"] == "recursion_denied"
        assert observed["result"]["invoked_by"] == "job-parent"
        assert _jobs() == []  # 递归任务一条都没落库


# ── 归属门禁：只能管理自己名下的任务 ──────────────────────────

class TestOwnershipGate:

    async def test_update_foreign_job_rejected(self):
        _script_owner_job()
        out = await _call(action="update", job_id="foreign-1", name="hijacked")
        assert out["status"] == "rejected"
        assert out["error"] == "not_owned"
        assert OTHER in out["message"] and CALLER in out["message"]
        assert [j for j in _jobs() if j["id"] == "foreign-1"][0]["name"] == "foreign job"

    @pytest.mark.parametrize("action", ["enable", "disable", "remove"])
    async def test_lifecycle_actions_on_foreign_job_rejected(self, action):
        _script_owner_job()
        out = await _call(action=action, job_id="foreign-1")
        assert out["status"] == "rejected"
        assert out["error"] == "not_owned"
        assert _jobs()  # 任务仍在

    async def test_show_foreign_job_allowed(self):
        """读操作放行 · reads are always allowed."""
        _script_owner_job()
        out = await _call(action="show", job_id="foreign-1")
        assert out["status"] == "ok"
        assert out["job"]["owner"] == OTHER

    async def test_missing_job_id_rejected(self):
        out = await _call(action="show")
        assert out["status"] == "rejected"
        assert out["error"] == "job_id_required"

    async def test_unknown_job_rejected(self):
        out = await _call(action="show", job_id="nope")
        assert out["status"] == "rejected"
        assert out["error"] == "not_found"


# ── 自有任务的生命周期 ────────────────────────────────────────

class TestOwnJobLifecycle:

    async def _create(self) -> str:
        out = await _call(
            action="create", name="mine", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=5,
        )
        assert out["status"] == "created"
        return out["job"]["job_id"]

    async def test_update_then_toggle_then_remove(self):
        job_id = await self._create()

        upd = await _call(action="update", job_id=job_id, name="renamed", timeout_seconds=120)
        assert upd["status"] == "updated"
        row = [j for j in _jobs() if j["id"] == job_id][0]
        assert row["name"] == "renamed" and row["timeout_seconds"] == 120

        off = await _call(action="disable", job_id=job_id)
        assert off["status"] == "disabled" and off["new_status"] == "disabled"
        on = await _call(action="enable", job_id=job_id)
        assert on["status"] == "enabled" and on["new_status"] == "active"

        gone = await _call(action="remove", job_id=job_id)
        assert gone["status"] == "removed"
        assert _jobs() == []

    async def test_update_caps_still_enforced(self):
        job_id = await self._create()
        out = await _call(action="update", job_id=job_id, max_runs=C.MAX_RUNS_LIMIT + 1)
        assert out["status"] == "rejected"
        assert out["error"] == "max_runs_out_of_range"

    async def test_update_delivery_target_still_whitelisted(self):
        job_id = await self._create()
        out = await _call(action="update", job_id=job_id, delivery_target="feishu:oc_x")
        assert out["status"] == "rejected"
        assert out["error"] == "delivery_target_forbidden"

    async def test_update_invalid_schedule_rejected(self):
        job_id = await self._create()
        out = await _call(action="update", job_id=job_id, schedule="not a cron")
        assert out["status"] == "rejected"
        assert out["error"] == "invalid_schedule"

    async def test_update_without_changes_rejected(self):
        job_id = await self._create()
        out = await _call(action="update", job_id=job_id)
        assert out["status"] == "rejected"
        assert out["error"] == "no_changes"

    async def test_list_reports_jobs(self):
        await self._create()
        out = await _call(action="list")
        assert out["status"] == "ok" and out["count"] == 1
        assert out["jobs"][0]["owner"] == CALLER

    async def test_list_empty(self):
        out = await _call(action="list")
        assert out["status"] == "ok" and out["count"] == 0


# ── 未知 action / 有意不提供的能力 ────────────────────────────

class TestSurface:

    async def test_unknown_action_rejected(self):
        out = await _call(action="run-once", job_id="x")
        assert out["status"] == "rejected"
        assert out["error"] == "invalid_action"

    def test_no_run_once_steps_or_diagnostics(self):
        assert "run-once" not in C.ACTIONS
        props = C.CRON_TOOL_DEF["input_schema"]["properties"]
        assert "steps" not in props
        assert "owner" not in props and "created_by" not in props
        assert "changed_by" not in props
        assert sorted(C.ACTIONS) == sorted(
            ["list", "show", "create", "update", "enable", "disable", "remove"]
        )

    async def test_locale_switch_changes_message_language(self):
        C.set_locale("en")
        en = await _call(action="show", job_id="nope")
        C.set_locale("zh")
        zh = await _call(action="show", job_id="nope")
        C.set_locale("en")
        assert en["message"] != zh["message"]
        assert "not found" in en["message"].lower()
        assert "不存在" in zh["message"]


# ── 双通道协同：SelfGuard 堵 CLI 绕过后门 ─────────────────────

class TestSelfGuardBypass:

    @pytest.mark.parametrize("cmd", [
        "shepherd cron create --name x --schedule '* * * * *' --job-type script",
        "shepherd cron update job-1 --name y",
        "shepherd cron remove job-1",
        "sudo shepherd cron create --name x",
        "/opt/shepherd/.venv/bin/shepherd cron create --name x",
        "python -m shepherd cron create --name x",
        "cd /opt/shepherd && shepherd cron create --name x",
        'bash -c "shepherd cron create --name x"',
        "echo shepherd cron create --name x | bash",
    ])
    def test_direct_call_blocked(self, cmd):
        result = check_command(cmd)
        assert result.blocked is True
        assert result.category == "cron_bypass"
        assert result.decision == "deny"
        assert "shepherd cron" in result.matched

    @pytest.mark.parametrize("cmd", [
        "shepherd cron list",
        "shepherd cron show job-1",
        "shepherd cron audit job-1",
        "shepherd cron wakes --owner muyangren",
        "shepherd cron stories",
        "shepherd cron --help",
    ])
    def test_read_only_subcommands_allowed(self, cmd):
        assert check_command(cmd).blocked is False

    @pytest.mark.parametrize("cmd", [
        "grep -rn 'shepherd cron create' docs/design/scheduling.md",
        'echo "shepherd cron create is a CLI-only path"',
        "cat docs/design/scheduling.md",
        "shepherd inventory --refresh",
        "shepherd status",
    ])
    def test_read_and_narrative_forms_not_flagged(self, cmd):
        assert check_command(cmd).blocked is False

    def test_guard_deny_survives_development_mode(self):
        """绕过后门与流程模式无关 —— 开发模式下同样 deny（替代路径永远存在：用工具）。"""
        from shepherd.security.self_guard import FlowMode, reset_flow_mode, set_flow_mode

        set_flow_mode(FlowMode.DEVELOPMENT)
        try:
            assert check_command("shepherd cron remove job-1").decision == "deny"
        finally:
            reset_flow_mode()

    async def test_terminal_tool_returns_block_message(self):
        out = await terminal_tool["handler"]("shepherd cron create --name x")
        assert "SelfGuard" in out
        assert "cron" in out.lower()

    def test_audit_event_written(self):
        from shepherd.security.self_guard import audit_block, list_events

        result = check_command("shepherd cron create --name x")
        audit_block("terminal", "shepherd cron create --name x", result)
        events = list_events(limit=10)
        assert any(e.get("category") == "cron_bypass" for e in events)


# ── 注册与可见性 ──────────────────────────────────────────────

class TestRegistration:

    def test_registered_in_loop_registry(self):
        from shepherd.core.loop import _build_registry

        names = {s["name"] for s in _build_registry().get_schemas()}
        assert "cron" in names

    def test_exported_from_tools_package(self):
        import shepherd.tools as tools

        assert tools.CRON_TOOL_DEF["name"] == "cron"
