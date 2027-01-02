"""cron 工具通道行为测试 · cron tool channel behaviour tests.

设计文档 · Design: docs/design/scheduling.md §九（任务的定义与操作 —— 双通道并存）

覆盖 · Coverage:
  - 智能体侧七条边界（归属 = 调用者 / 执行体白名单 / 投递目标复用既有闸门 /
    上限 / 递归防护 / 表达式校验不落库 / 移除需审批）
  - 归属门禁：只能管理自己名下的任务（读操作放行）
  - 移除审批：引擎未注入 fail-loud；approve 才删；reject / 超时 fail-closed；
    防重复申请；他人任务在弹卡前就被归属门禁拒绝
  - 双通道协同：`terminal` 直调 `shepherd cron create/update/remove` 被 SelfGuard 拦截，
    只读子命令与叙述形态不误伤
  - 递归防护的执行前提：`cron/executor.py` 拉起归属智能体时注入 SHEPHERD_CRON_CONTEXT
  - 注册与可见性：core/loop.py 注册进 registry

Design: docs/design/scheduling.md §九
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from shepherd.approval.engine import ApprovalEngine
from shepherd.cron import executor as _executor
from shepherd.cron import resource_locks as RL
from shepherd.cron import scheduler as S
from shepherd.migration_runner import MigrationRunner
from shepherd.security.self_guard import check_command
from shepherd.tools import cron_tool as C
from shepherd.tools.terminal import terminal as terminal_tool

FRAMEWORK_ROOT = Path(S.__file__).resolve().parents[3]
CALLER = "test-owner"
OTHER = "other-owner"
CONTRACT = "* * * * *"
# 归属已声明可投递的群（deployment.delivery_allowlist）· owner-declared allowed group
ALLOWED_CHAT = "feishu:oc_allowed"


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
    # 归属主频道 oc_owner + 已声明可投递的群 oc_allowed（授权判定复用既有闸门）
    _make_profile(tmp_path, CALLER, chat_id="oc_owner", allowlist=[ALLOWED_CHAT])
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


def _make_profile(
    home, profile_id: str, *, chat_id: str = "", allowlist: list[str] | None = None
) -> None:
    pdir = Path(home) / "profiles" / profile_id
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    cfg = {"deployment": {}, "model": {"default": f"{profile_id}-model"}}
    if chat_id:
        cfg["deployment"]["home_channel"] = {"feishu_chat_id": chat_id}
    if allowlist:
        cfg["deployment"]["delivery_allowlist"] = list(allowlist)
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


# ── 审批 fixtures（镜像 tests/test_story_delete_approval.py）──────

class FakeAdapter:
    """记录发送的审批卡；不自动决策（由测试 resolve）。"""

    def __init__(self):
        self.sent = []

    async def send_approval_request(self, chat_id, req):
        self.sent.append((chat_id, req))
        return True

    async def send_approval_resolved(self, chat_id, req):
        pass


@pytest.fixture
def approval(tmp_path, monkeypatch):
    """注入隔离的审批引擎 + 适配器 + 会话上下文。"""
    engine = ApprovalEngine(db_path=str(tmp_path / "approval.db"))
    adapter = FakeAdapter()
    monkeypatch.setattr(C, "_engine", engine)
    monkeypatch.setattr(C, "_adapter", adapter)
    monkeypatch.setattr(C, "_chat_id", "oc_owner")
    monkeypatch.setattr(C, "_agent_profile", CALLER)
    return SimpleNamespace(engine=engine, adapter=adapter)


async def _wait_card(adapter) -> str:
    """等 handler 发出审批卡 · Wait until the approval card is sent."""
    for _ in range(200):
        if adapter.sent:
            return adapter.sent[0][1].id
        await asyncio.sleep(0.01)
    raise AssertionError("approval card was not sent")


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

    def test_owner_is_approval_gated_and_created_by_not_exposed(self):
        """#173：``owner`` 现在可选暴露（跨归属需人类审批）；``created_by`` 仍不可伪造."""
        props = C.CRON_TOOL_DEF["input_schema"]["properties"]
        assert "owner" in props
        assert "approval" in props["owner"]["description"].lower()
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


# ── 边界 3：投递目标 —— 只补默认值，授权判定复用既有闸门 ──────
# 唯一实现：cron/delivery.validate_delivery_target（归属主频道 / deployment.delivery_allowlist）

class TestDeliveryTargetGate:

    async def test_default_is_home(self):
        out = await _call(
            action="create", name="default target", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1,
        )
        assert out["status"] == "created"
        assert _jobs()[0]["delivery_target"] == "home"

    def test_no_local_whitelist_implementation_left(self):
        """边界只留一个实现 —— 工具层不得再自建投递白名单（防重复造轮子）。

        旧标识符故意拆开写：全仓 grep 必须零命中（彻底删，不留别名）。
        """
        assert not hasattr(C, "AGENT_DELIVERY" + "_TARGETS")
        assert not hasattr(C, "_check_delivery" + "_target")

    async def test_allowlisted_group_allowed(self):
        """归属 delivery_allowlist 里声明的群 → 放行（用户裁定的新能力）。"""
        out = await _call(
            action="create", name="sync to group", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, delivery_target=ALLOWED_CHAT,
        )
        assert out["status"] == "created"
        assert _jobs()[0]["delivery_target"] == ALLOWED_CHAT

    async def test_owner_home_channel_allowed(self):
        out = await _call(
            action="create", name="own home", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, delivery_target="feishu:oc_owner",
        )
        assert out["status"] == "created"

    async def test_unauthorized_chat_rejected_with_hint(self):
        out = await _call(
            action="create", name="leak", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, delivery_target="feishu:oc_other_chat",
        )
        assert out["status"] == "rejected"
        assert out["error"] == "cron_error"
        assert "feishu:oc_other_chat" in out["message"]
        assert "delivery_allowlist" in out["message"]   # 可读提示：去哪声明
        assert _jobs() == []                            # 未落库

    async def test_flute_agent_target_rejected(self):
        out = await _call(
            action="create", name="leak", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, delivery_target="flute:other-owner",
        )
        assert out["status"] == "rejected"
        assert out["error"] == "cron_error"
        assert "delivery_allowlist" in out["message"]
        assert _jobs() == []

    async def test_malformed_target_rejected(self):
        out = await _call(
            action="create", name="bad target", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, delivery_target="telegram:oc_x",
        )
        assert out["status"] == "rejected"
        assert out["error"] == "cron_error"
        assert _jobs() == []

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
        assert str(C.max_runs_limit()) in out["message"]
        assert _jobs() == []

    @pytest.mark.parametrize("max_runs", [0, -1, C.max_runs_limit() + 1, 9999])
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

    def test_limits_are_the_user_confirmed_values(self):
        """用户拍板的确认值：1800s / 60 次（不再是任务书里的旧默认 3600/100）。

        次数上限自 #521 起是**配置键** ``tools.cron.max_runs_limit``（默认 60，
        与旧模块常量同值 ⇒ 缺省行为不变）；模块常量 ``MAX_RUNS_LIMIT`` 已去掉。
        """
        assert C.TIMEOUT_LIMIT == 1800
        assert C.max_runs_limit() == 60
        assert not hasattr(C, "MAX_RUNS_LIMIT")  # 配置键是唯一事实源

    async def test_max_runs_at_cap_allowed(self):
        out = await _call(
            action="create", name="max runs at cap", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=60,
        )
        assert out["status"] == "created"
        assert _jobs()[0]["max_runs"] == 60

    async def test_max_runs_one_over_cap_rejected(self):
        out = await _call(
            action="create", name="too many runs", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=61,
        )
        assert out["status"] == "rejected"
        assert out["error"] == "max_runs_out_of_range"
        assert _jobs() == []

    async def test_timeout_one_over_cap_rejected(self):
        out = await _call(
            action="create", name="too long", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, timeout_seconds=1801,
        )
        assert out["status"] == "rejected"
        assert out["error"] == "timeout_out_of_range"
        assert _jobs() == []

    def test_docs_mention_the_confirmed_limits(self):
        """文案必须与生效值同轨（否则文档与行为脱节）。

        次数上限是可配置的（``tools.cron.max_runs_limit``）⇒ 文案说的是「默认 N」
        而不是写死 ``<= 60``；测试按**当前生效值**断言。
        """
        cap = C.max_runs_limit()
        description = C.CRON_TOOL_DEF["description"]
        props = C.CRON_TOOL_DEF["input_schema"]["properties"]
        assert "<= 1800" in description
        assert str(cap) in description
        assert str(cap) in props["max_runs"]["description"]
        assert "<= 1800" in props["timeout_seconds"]["description"]
        assert "100" not in props["max_runs"]["description"]
        assert "3600" not in props["timeout_seconds"]["description"]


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

    async def test_update_then_toggle_then_remove(self, approval):
        job_id = await self._create()

        upd = await _call(action="update", job_id=job_id, name="renamed", timeout_seconds=120)
        assert upd["status"] == "updated"
        row = [j for j in _jobs() if j["id"] == job_id][0]
        assert row["name"] == "renamed" and row["timeout_seconds"] == 120

        off = await _call(action="disable", job_id=job_id)
        assert off["status"] == "disabled" and off["new_status"] == "disabled"
        on = await _call(action="enable", job_id=job_id)
        assert on["status"] == "enabled" and on["new_status"] == "active"

        # remove 需审批 → 走授权卡（approve 才删）
        task = asyncio.create_task(_call(action="remove", job_id=job_id))
        approval_id = await _wait_card(approval.adapter)
        await approval.engine.resolve(approval_id, "approve", decided_by="ou")
        gone = await task
        assert gone["status"] == "removed"
        assert _jobs() == []

    async def test_update_caps_still_enforced(self):
        job_id = await self._create()
        out = await _call(action="update", job_id=job_id, max_runs=C.max_runs_limit() + 1)
        assert out["status"] == "rejected"
        assert out["error"] == "max_runs_out_of_range"

    async def test_update_delivery_target_still_gated(self):
        """update 同样只下传 —— 越权由 scheduler 侧既有闸门拒绝。"""
        job_id = await self._create()
        out = await _call(action="update", job_id=job_id, delivery_target="feishu:oc_x")
        assert out["status"] == "rejected"
        assert out["error"] == "cron_error"
        assert "delivery_allowlist" in out["message"]
        row = [j for j in _jobs() if j["id"] == job_id][0]
        assert row["delivery_target"] == "home"   # 变更未生效

    async def test_update_delivery_target_to_allowlisted_group(self):
        job_id = await self._create()
        out = await _call(action="update", job_id=job_id, delivery_target=ALLOWED_CHAT)
        assert out["status"] == "updated"
        row = [j for j in _jobs() if j["id"] == job_id][0]
        assert row["delivery_target"] == ALLOWED_CHAT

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


# ── 边界 7：移除需审批（approve 才删；reject / 超时 fail-closed）──

class TestRemoveApproval:

    async def _create(self) -> str:
        out = await _call(
            action="create", name="mine", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=5,
        )
        assert out["status"] == "created"
        return out["job"]["job_id"]

    async def test_engine_not_configured_fails_loud(self, monkeypatch):
        """引擎未注入 → 明确报错，不静默、不删除。"""
        job_id = await self._create()
        monkeypatch.setattr(C, "_engine", None)
        out = await _call(action="remove", job_id=job_id)
        assert out["status"] == "rejected"
        assert out["error"] == "approval_engine_missing"
        assert _jobs()                      # 任务还在
        assert [j["id"] for j in _jobs()] == [job_id]

    async def test_adapter_not_configured_fails_loud(self, approval, monkeypatch):
        job_id = await self._create()
        monkeypatch.setattr(C, "_adapter", None)
        out = await _call(action="remove", job_id=job_id)
        assert out["status"] == "rejected"
        assert out["error"] == "approval_adapter_missing"
        assert [j["id"] for j in _jobs()] == [job_id]

    async def test_approve_removes_job(self, approval):
        job_id = await self._create()
        task = asyncio.create_task(_call(action="remove", job_id=job_id))
        approval_id = await _wait_card(approval.adapter)
        assert await approval.engine.resolve(approval_id, "approve", decided_by="ou_user")
        out = await task

        assert out["status"] == "removed"
        assert out["approval_id"] == approval_id
        assert _jobs() == []                # 真的删了

        req = approval.engine.get(approval_id)
        assert req is not None
        assert req.action == "cron.remove"
        assert req.risk_level == "P0"
        assert req.status == "approved"
        assert req.decision == "approve"
        assert req.decided_by == "ou_user"
        assert req.chat_id == "oc_owner"
        assert req.requester == CALLER
        assert req.context_dict()["job_id"] == job_id
        assert req.context_dict()["job_name"] == "mine"
        assert req.context_dict()["owner"] == CALLER

    async def test_reject_keeps_job(self, approval):
        job_id = await self._create()
        task = asyncio.create_task(_call(action="remove", job_id=job_id))
        approval_id = await _wait_card(approval.adapter)
        assert not await approval.engine.resolve(approval_id, "reject", decided_by="ou_user")
        out = await task

        assert out["status"] == "remove_rejected"
        assert out["approval_id"] == approval_id
        assert [j["id"] for j in _jobs()] == [job_id]   # fail-closed：保留
        assert approval.engine.get(approval_id).status == "rejected"

    async def test_timeout_keeps_job(self, approval, monkeypatch):
        monkeypatch.setattr(C, "APPROVAL_TTL_SECONDS", 0.2)
        job_id = await self._create()
        out = await _call(action="remove", job_id=job_id)

        assert out["status"] == "remove_timeout"
        assert [j["id"] for j in _jobs()] == [job_id]   # fail-closed：保留
        assert approval.adapter.sent, "card was sent but nobody decided"

    async def test_duplicate_pending_rejected(self, approval):
        job_id = await self._create()
        t1 = asyncio.create_task(_call(action="remove", job_id=job_id))
        approval_id = await _wait_card(approval.adapter)
        try:
            dup = await _call(action="remove", job_id=job_id)
            assert dup["status"] == "rejected"
            assert dup["error"] == "duplicate_pending"
            assert _jobs()                              # 尚未删除
            assert len(approval.adapter.sent) == 1       # 没有第二张卡
        finally:
            # 总是决策第一个，避免断言失败时悬挂任务
            await approval.engine.resolve(approval_id, "approve", decided_by="ou")
            first = await t1
        assert first["status"] == "removed"
        assert _jobs() == []

    async def test_foreign_job_denied_before_any_card(self, approval):
        """归属门禁先于审批 —— 不给他人任务弹用户的卡。"""
        _script_owner_job()
        out = await _call(action="remove", job_id="foreign-1")
        assert out["status"] == "rejected"
        assert out["error"] == "not_owned"
        assert approval.adapter.sent == []               # 没有弹卡
        assert [j["id"] for j in _jobs()] == ["foreign-1"]

    async def test_remove_uses_injected_session_context(self, approval, monkeypatch):
        """会话上下文来自 Gateway 注入的 set_cron_remove_context。"""
        C.set_cron_remove_context("oc_from_message", "profile-from-message")
        try:
            job_id = await self._create()
            task = asyncio.create_task(_call(action="remove", job_id=job_id))
            approval_id = await _wait_card(approval.adapter)
            assert await approval.engine.resolve(approval_id, "approve", decided_by="ou")
            await task
            req = approval.engine.get(approval_id)
            assert req.chat_id == "oc_from_message"
            assert req.requester == "profile-from-message"
        finally:
            C.set_cron_remove_context("oc_owner", CALLER)

    async def test_removed_message_from_locales(self, approval):
        job_id = await self._create()
        task = asyncio.create_task(_call(action="remove", job_id=job_id))
        approval_id = await _wait_card(approval.adapter)
        await approval.engine.resolve(approval_id, "approve", decided_by="ou")
        out = await task
        assert out["message"] == C._locales.t("cron.removed", job_id=job_id)


# ── 未知 action / 有意不提供的能力 ────────────────────────────

class TestSurface:

    async def test_unknown_action_rejected(self):
        out = await _call(action="run-once", job_id="x")
        assert out["status"] == "rejected"
        assert out["error"] == "invalid_action"

    def test_no_run_once_steps_or_diagnostics(self):
        # #121：run_once 已进入工具通道（受控：递归门禁 + preflight + P0 审批 + 幂等）；
        # 仍只在命令行通道的能力：steps（静态编排）与 audit（审计读面）。
        assert "run-once" not in C.ACTIONS       # 连字符形态不是动作名（动作名用下划线）
        props = C.CRON_TOOL_DEF["input_schema"]["properties"]
        assert "steps" not in props
        # ``owner`` 是可选参数（边界 8 / #173：跨归属需人类审批），身份参数仍不可伪造
        assert "created_by" not in props
        assert "changed_by" not in props
        assert sorted(C.ACTIONS) == sorted(
            [
                "list", "show", "create", "update", "enable", "disable", "remove", "renew",
                "validate", "dry_run", "run_once",
            ]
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

    def test_guard_deny_survives_developer_mode(self, tmp_path, monkeypatch):
        """绕过后门与身份 / 模式无关 —— 开发者模式 ＋ 管理员同样 deny。

        （替代路径永远存在：用 ``cron`` 工具，边界在工具层强制。）
        """
        profiles = tmp_path / "profiles"
        (profiles / "admin-agent").mkdir(parents=True)
        (profiles / "admin-agent" / "profile.yaml").write_text(
            "role: platform-admin\ndeveloper_mode: true\n", encoding="utf-8"
        )
        monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(profiles))
        monkeypatch.setenv("SHEPHERD_PROFILE", "admin-agent")
        assert check_command("shepherd cron remove job-1").decision == "deny"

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


# ── 时间上限 until 的边界（#521）──────────────────────────────
#
# M1 的完整用例在 tests/test_cron_time_bounds.py；这里只补工具通道上最容易
# 回退的三条：非法不落库 / 只能收紧 / 不能清除。

class TestUntilBoundaries:

    async def test_invalid_until_rejected_and_not_stored(self):
        out = await _call(
            action="create", name="bad until", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, until="3d",
        )
        assert out["status"] == "rejected"
        assert out["error"] == "until_invalid"
        assert _jobs() == []

    async def test_agent_update_can_only_tighten_until(self):
        created = await _call(
            action="create", name="bounded", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, until="2027-06-30",
        )
        job_id = created["job"]["job_id"]
        assert created["status"] == "created", created
        assert _jobs()[0]["until"] == "2027-06-30 23:59:59"

        tight = await _call(action="update", job_id=job_id, until="2027-03-31")
        assert tight["status"] == "updated", tight
        wider = await _call(action="update", job_id=job_id, until="2027-12-31")
        assert wider["status"] == "rejected"
        assert wider["error"] == "until_raise_denied"
        assert _jobs()[0]["until"] == "2027-03-31 23:59:59"

    async def test_agent_cannot_clear_until(self):
        created = await _call(
            action="create", name="bounded", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=1, until="2027-06-30",
        )
        out = await _call(action="update", job_id=created["job"]["job_id"], clear_until=True)
        assert out["status"] == "rejected"
        assert out["error"] == "until_clear_denied"


# ── 边界 9：调度策略（#123）—— 配置面 / 可观测性 ──────────────

class TestPolicySurface:

    @staticmethod
    def _ensure_owner_home() -> None:
        """预检要求归属 home 存在（脚本段 HOME 的落点）。"""
        pdir = Path(os.environ["SHEPHERD_HOME"]) / "profiles" / CALLER
        (pdir / "home").mkdir(parents=True, exist_ok=True)

    async def _create(self, **kw) -> dict:
        params = dict(
            action="create", name="policy job", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=5,
        )
        params.update(kw)
        return await _call(**params)

    async def test_create_defaults_to_legacy_policy(self):
        out = await self._create()
        assert out["status"] == "created", out
        eff = out["job"]["effective_policy"]
        assert eff["misfire_policy"] == "catch_up_once"
        assert eff["max_lateness_seconds"] is None
        assert eff["overlap_policy"] == "queue"
        assert eff["max_jitter_seconds"] == 0
        assert eff["resource_locks"] == []
        assert out["job"]["next_run_jitter_seconds"] == 0
        row = _jobs()[0]
        assert row["misfire_policy"] == "catch_up_once"
        assert row["overlap_policy"] == "queue"
        assert row["max_lateness_seconds"] is None
        assert row["max_jitter_seconds"] == 0
        assert row["resource_locks"] == "[]"

    async def test_create_persists_policy_fields(self):
        out = await self._create(
            misfire_policy="skip",
            max_lateness_seconds=300,
            overlap_policy="skip",
            max_jitter_seconds=30,
            resource_locks="gpu, db ,gpu",
        )
        assert out["status"] == "created", out
        row = _jobs()[0]
        assert row["misfire_policy"] == "skip"
        assert row["max_lateness_seconds"] == 300
        assert row["overlap_policy"] == "skip"
        assert row["max_jitter_seconds"] == 30
        assert row["resource_locks"] == '["db", "gpu"]'
        assert 0 <= row["next_run_jitter_seconds"] <= 30

        eff = out["job"]["effective_policy"]
        assert eff["resource_locks"] == ["db", "gpu"]
        assert eff["max_jitter_seconds"] == 30
        assert out["job"]["next_run_jitter_seconds"] == row["next_run_jitter_seconds"]

    async def test_create_rejects_invalid_policy_without_persisting(self):
        out = await self._create(misfire_policy="catchup")
        assert out["status"] == "rejected"
        assert out["error"] == "misfire_policy_invalid"
        assert _jobs() == []

        out = await self._create(overlap_policy="replace")
        assert out["error"] == "overlap_policy_invalid"
        assert _jobs() == []

        out = await self._create(max_jitter_seconds=9999)
        assert out["error"] == "max_jitter_invalid"
        assert _jobs() == []

        out = await self._create(max_lateness_seconds=99999999)
        assert out["error"] == "max_lateness_invalid"
        assert _jobs() == []

        out = await self._create(resource_locks="bad name")
        assert out["error"] == "resource_locks_invalid"
        assert _jobs() == []

    async def test_show_reports_effective_policy_and_active_locks(self):
        out = await self._create(resource_locks="gpu")
        job_id = out["job"]["job_id"]

        shown = await _call(action="show", job_id=job_id)
        assert shown["status"] == "ok"
        job = shown["job"]
        assert job["effective_policy"]["resource_locks"] == ["gpu"]
        assert job["effective_policy"]["misfire_policy"] == "catch_up_once"
        assert job["next_run_jitter_seconds"] == 0
        assert job["active_locks"] == []

        RL.acquire("other-job", ["gpu"], "lock:other:1", 300)
        shown = await _call(action="show", job_id=job_id)
        locks = shown["job"]["active_locks"]
        assert [lk["name"] for lk in locks] == ["gpu"]
        assert locks[0]["job_id"] == "other-job"
        assert locks[0]["expires_at"] > 0

    async def test_list_includes_effective_policy_and_jitter(self):
        await self._create(max_jitter_seconds=20)
        out = await _call(action="list")
        assert out["status"] == "ok" and out["count"] == 1
        job = out["jobs"][0]
        assert job["effective_policy"]["max_jitter_seconds"] == 20
        assert job["effective_policy"]["overlap_policy"] == "queue"
        assert 0 <= job["next_run_jitter_seconds"] <= 20

    async def test_update_policy_fields_is_audited(self):
        out = await self._create()
        job_id = out["job"]["job_id"]
        before_count = len(_audit())

        upd = await _call(
            action="update", job_id=job_id,
            misfire_policy="skip", max_jitter_seconds=15, resource_locks="db",
        )
        assert upd["status"] == "updated", upd
        row = [j for j in _jobs() if j["id"] == job_id][0]
        assert row["misfire_policy"] == "skip"
        assert row["max_jitter_seconds"] == 15
        assert row["resource_locks"] == '["db"]'
        assert row["overlap_policy"] == "queue"       # 未给出的字段保持原值
        assert row["max_lateness_seconds"] is None

        audited = {(a["field"], a["new_value"]) for a in _audit()[before_count:]}
        assert ("misfire_policy", "skip") in audited
        assert ("max_jitter_seconds", "15") in audited
        assert ("resource_locks", '["db"]') in audited

    async def test_update_can_clear_policy_fields(self):
        out = await self._create(max_lateness_seconds=120, resource_locks="gpu,db")
        job_id = out["job"]["job_id"]
        upd = await _call(
            action="update", job_id=job_id, max_lateness_seconds=0, resource_locks="[]",
        )
        assert upd["status"] == "updated", upd
        row = [j for j in _jobs() if j["id"] == job_id][0]
        assert row["max_lateness_seconds"] is None
        assert row["resource_locks"] == "[]"

    async def test_update_rejects_invalid_policy_value(self):
        out = await self._create()
        job_id = out["job"]["job_id"]
        upd = await _call(action="update", job_id=job_id, overlap_policy="replace")
        assert upd["status"] == "rejected"
        assert upd["error"] == "overlap_policy_invalid"
        row = [j for j in _jobs() if j["id"] == job_id][0]
        assert row["overlap_policy"] == "queue"

    async def test_validate_draft_reports_policy_and_jittered_next_runs(self):
        self._ensure_owner_home()
        out = await _call(
            action="validate", name="draft", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=5, misfire_policy="skip", max_jitter_seconds=45,
            resource_locks="gpu",
        )
        assert out["status"] == "ok" and out["valid"] is True, out.get("errors")
        eff = out["resolved"]["effective_policy"]
        assert eff["misfire_policy"] == "skip"
        assert eff["max_jitter_seconds"] == 45
        assert eff["resource_locks"] == ["gpu"]
        assert len(out["resolved"]["next_runs"]) == 3

    async def test_validate_rejects_invalid_policy_field(self):
        self._ensure_owner_home()
        out = await _call(
            action="validate", name="draft", schedule=CONTRACT, job_type="script",
            command="echo hi", max_runs=5, misfire_policy="nope",
        )
        assert out["status"] == "ok"
        assert out["valid"] is False
        codes = [e["code"] for e in out["errors"]]
        assert "misfire_policy_invalid" in codes

    async def test_validate_existing_job_exposes_effective_policy(self):
        self._ensure_owner_home()
        out = await self._create(overlap_policy="skip")
        job_id = out["job"]["job_id"]
        res = await _call(action="validate", job_id=job_id)
        assert res["valid"] is True, res.get("errors")
        assert res["resolved"]["effective_policy"]["overlap_policy"] == "skip"

    async def test_dry_run_plan_includes_effective_policy(self):
        out = await self._create(max_jitter_seconds=30, resource_locks="db")
        job_id = out["job"]["job_id"]
        res = await _call(action="dry_run", job_id=job_id)
        assert res["status"] == "ok" and res["dry_run"] is True
        plan = res["plan"]
        assert plan["effective_policy"]["max_jitter_seconds"] == 30
        assert plan["effective_policy"]["resource_locks"] == ["db"]
        assert len(plan["next_runs"]) == 3
