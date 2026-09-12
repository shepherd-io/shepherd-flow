"""Cron 第二批行为测试 — 执行体分级 / 智能体归属 / 结果交付与反应 / 兜底升级。

覆盖 ``docs/design/scheduling.md``：

- §二 执行体模型 —— 三种参与程度各自按**声明的环节**执行，交接物格式正确
- §三 智能体归属与权限边界 —— 归属环境加载（不用调度器环境）、越权拒绝、
  归属停用/归档不留孤儿、审计区分 created_by 与 owner
- §十 结果交付与智能体反应 —— 平台适配 + 能力不足降级留痕、反应三态、唤醒投递
- §十一 兜底与升级 —— 三层上限、达上限 → 停止自主重试 + 需人工介入消息、变更审计

手工路径对应 ``docs/design/scheduling.md`` §十四 的「执行体分级 / 归属验证 /
结果形态与降级 / 反应通道 / 上限与升级」。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from shepherd.cron import delivery as D
from shepherd.cron import executor as E
from shepherd.cron import scheduler as S
from shepherd.migration_runner import MigrationRunner

TS = "%Y-%m-%d %H:%M:%S"
FRAMEWORK_ROOT = Path(S.__file__).resolve().parents[3]

OWNER_A = "agent-a"
OWNER_B = "agent-b"
SCHEDULER_PROFILE = "scheduler-host"


# ── fixtures ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_dbs(monkeypatch, tmp_path):
    """每例一个独立的 runtime.db / memory.db，并造好归属智能体 A / B 的 profile。"""
    runtime = tmp_path / "runtime.db"
    memory = tmp_path / "memory.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(memory))
    # 调度器自身的身份（≠ 任务归属）—— 验证执行时用的是归属环境
    monkeypatch.setenv("SHEPHERD_PROFILE", SCHEDULER_PROFILE)
    _make_profile(tmp_path, OWNER_A, chat_id="oc_owner_a")
    _make_profile(tmp_path, OWNER_B, chat_id="oc_owner_b")
    MigrationRunner(
        db_path=str(memory),
        migrations_dir=str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations"),
    ).run_all()
    S.ensure_schema()
    return {"runtime": runtime, "memory": memory, "home": tmp_path}


def _make_profile(home, profile_id: str, *, chat_id: str = "") -> Path:
    """在 ``<home>/profiles/<id>/`` 造一个可被归属解析加载的 profile。"""
    import yaml

    pdir = Path(home) / "profiles" / profile_id
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    cfg = {
        "deployment": {"home_channel": {"feishu_chat_id": chat_id}} if chat_id else {},
        "model": {"default": f"{profile_id}-model"},
    }
    (pdir / "profile.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (pdir / "profile.env").write_text(
        f"{_env_key(profile_id)}=key-for-{profile_id}\n", encoding="utf-8"
    )
    return pdir


def _env_key(profile_id: str) -> str:
    return profile_id.upper().replace("-", "_") + "_API_KEY"


def _set_due(job_id: str, when: str = "2020-01-01 00:00:00") -> None:
    with S._tx() as conn:
        conn.execute("UPDATE cron_jobs SET next_run_at = ? WHERE id = ?", (when, job_id))


def _run_log(job_id: str) -> list[dict]:
    with S._tx() as conn:
        rows = conn.execute(
            "SELECT * FROM cron_run_log WHERE job_id = ? ORDER BY id", (job_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def _wakes(job_id: str | None = None, *, escalation: bool | None = None) -> list[dict]:
    with S._tx() as conn:
        sql = "SELECT * FROM cron_wake_inbox"
        params: list = []
        clauses = []
        if job_id:
            clauses.append("job_id = ?")
            params.append(job_id)
        if escalation is not None:
            clauses.append("escalation = ?")
            params.append(1 if escalation else 0)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def _create(job_id: str, *, job_type: str = "script", owner: str = OWNER_A,
            created_by: str = "cli:tester", **kw) -> dict:
    return S.create_job(
        job_id=job_id, name=f"测试 {job_id}", schedule="* * * * *",
        job_type=job_type, owner=owner, created_by=created_by, **kw,
    )


def _cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "shepherd.cli", "cron", *args],
        capture_output=True, text=True, cwd=str(FRAMEWORK_ROOT),
    )


class _FakeTransport:
    """可编排的投递通道替身：富形态可成功 / 可抛权限错 / 平台不支持富形态。"""

    def __init__(self, platform="feishu", supports_rich=True, rich_error=None):
        self.platform = platform
        self.supports_rich = supports_rich
        self.rich_error = rich_error
        self.rich: list = []
        self.texts: list = []

    async def send_rich(self, ident, card):
        if self.rich_error:
            raise RuntimeError(self.rich_error)
        self.rich.append((ident, card))
        return {"ok": True}

    async def send_text(self, ident, text):
        self.texts.append((ident, text))
        return {"ok": True}


# ── §二 执行体分级 ────────────────────────────────────────────

class TestParticipationTiers:

    def test_script_participation_declares_no_agent_boundary(self):
        """纯脚本：参与程度 script，且不声明接管环节与交接物。"""
        job = _create("s1", command="echo hi")
        assert job["participation"] == "script"
        assert job["agent_segment"] is None
        assert job["handoff_format"] is None

    @pytest.mark.parametrize("extra", [
        {"agent_segment": "随便"},
        {"handoff_format": "json"},
    ])
    def test_script_participation_rejects_agent_boundary(self, extra):
        """纯脚本声明了接管环节/交接物 → 拒绝且不入库。"""
        with pytest.raises(S.CronError):
            _create("s2", command="echo hi", **extra)
        assert S.get_job("s2") is None

    def test_hybrid_requires_segment_command_and_handoff(self):
        """hybrid 三件套必须显式声明（§二 2.2 边界不清的两类问题）。"""
        with pytest.raises(S.CronError):
            _create("h1", job_type="hybrid", command="echo {}", handoff_format="json")  # 缺 segment
        with pytest.raises(S.CronError):
            _create("h2", job_type="hybrid", agent_segment="归纳", handoff_format="json")  # 缺 command
        with pytest.raises(S.CronError):
            _create("h3", job_type="hybrid", command="echo {}", agent_segment="归纳")  # 缺格式
        with pytest.raises(S.CronError):
            _create("h4", job_type="hybrid", command="echo {}",
                    agent_segment="归纳", handoff_format="xml")  # 未知格式
        for jid in ("h1", "h2", "h3", "h4"):
            assert S.get_job(jid) is None

    def test_agent_participation_requires_prompt_and_segment(self):
        with pytest.raises(S.CronError):
            _create("a1", job_type="agent", agent_segment="全流程")  # 缺 prompt
        with pytest.raises(S.CronError):
            _create("a2", job_type="agent", prompt="做事")  # 缺 segment
        with pytest.raises(S.CronError):
            _create("a3", job_type="agent", prompt="做事", agent_segment="全流程",
                    handoff_format="json")  # agent 无脚本段 → 不得声明交接物
        assert S.get_job("a1") is None and S.get_job("a2") is None

    @pytest.mark.parametrize("job_type,participation", [
        ("script", "hybrid"), ("hybrid", "script"), ("agent", "script"),
        ("curator", "hybrid"), ("backup", "agent"),
    ])
    def test_participation_must_match_job_type(self, job_type, participation):
        """参与程度与执行体不匹配 → 拒绝。"""
        with pytest.raises(S.CronError):
            _create("m1", job_type=job_type, participation=participation,
                    command="echo x", prompt="p", agent_segment="s", handoff_format="json")
        assert S.get_job("m1") is None

    async def test_hybrid_handoff_json_is_written_and_consumed(self, tmp_path):
        """hybrid：脚本段产出结构化中间结果 → 落盘交接物 → 智能体段按声明格式读取。"""
        _create(
            "hy", job_type="hybrid", command="printf '{\"found\": 3}'",
            agent_segment="读取交接物并归纳成文", handoff_format="json",
        )
        seen: dict = {}

        async def _runner(job, handoff=None):
            seen["job"] = job
            seen["handoff"] = handoff
            return "归纳完成：找到 3 条"

        _set_due("hy")
        await S.CronScheduler(owner="host:1", agent_runner=_runner).tick()

        # 交接物：位置可预期、格式与声明一致、内容 = 脚本段 stdout
        handoff_path = seen["handoff"]["path"]
        assert Path(handoff_path).is_file()
        assert Path(handoff_path).suffix == ".json"
        assert f"/cron_handoff/hy/" in handoff_path
        payload = json.loads(Path(handoff_path).read_text(encoding="utf-8"))
        assert payload["stdout"].strip() == '{"found": 3}'
        assert payload["job_id"] == "hy" and payload["status"] == "ok"
        # 智能体段拿到的是自己声明的环节
        assert seen["job"]["agent_segment"] == "读取交接物并归纳成文"

        log = _run_log("hy")[0]
        assert log["status"] == "ok"
        assert "归纳完成" in log["output"]

    async def test_hybrid_text_handoff_uses_declared_format(self):
        """hybrid 声明 text → 交接物落 .txt 且内容为脚本段原始 stdout。"""
        _create("hyt", job_type="hybrid", command="echo 原始输出",
                agent_segment="成文", handoff_format="text")
        seen: dict = {}

        async def _runner(job, handoff=None):
            seen["handoff"] = handoff
            return "ok"

        _set_due("hyt")
        await S.CronScheduler(owner="host:1", agent_runner=_runner).tick()
        assert seen["handoff"]["format"] == "text"
        assert Path(seen["handoff"]["path"]).suffix == ".txt"
        assert "原始输出" in seen["handoff"]["content"]

    async def test_hybrid_script_failure_does_not_enter_agent_segment(self):
        """脚本段失败 → 不进入智能体段（把不确定性限制在必要环节内）。"""
        _create("hyf", job_type="hybrid", command="echo boom >&2; exit 2",
                agent_segment="成文", handoff_format="json")
        called = []

        async def _runner(job, handoff=None):
            called.append(job["id"])
            return "不该被调用"

        _set_due("hyf")
        await S.CronScheduler(owner="host:1", agent_runner=_runner).tick()
        assert called == []
        log = _run_log("hyf")[0]
        assert log["status"] == "error"
        assert "[脚本段失败，未进入智能体段]" in log["error"]

    async def test_agent_participation_hands_whole_flow_to_owner_agent(self):
        """agent：整个流程交给智能体段，脚本段不参与。"""
        _create("ag", job_type="agent", prompt="去推进这件事", agent_segment="全流程")
        seen: dict = {}

        async def _runner(job, handoff=None):
            seen["handoff_is_none"] = handoff is None
            seen["segment"] = job["agent_segment"]
            return "已推进"

        _set_due("ag")
        await S.CronScheduler(owner="host:1", agent_runner=_runner).tick()
        assert seen == {"handoff_is_none": True, "segment": "全流程"}
        assert _run_log("ag")[0]["status"] == "ok"


# ── §三 智能体归属与权限边界 ───────────────────────────────────

class TestOwnership:

    def test_every_job_must_bind_an_owner(self, monkeypatch):
        """纯脚本同样必须绑定归属（§三 3.1）—— 未声明且环境无 profile → 拒绝。"""
        monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
        with pytest.raises(S.CronError):
            S.create_job(job_id="no-owner", name="无归属", schedule="* * * * *",
                         job_type="script", command="echo x", created_by="cli:t")
        assert S.get_job("no-owner") is None

    def test_agent_cannot_register_job_owned_by_another_agent(self):
        """以 A 身份登记「归属 B」的任务 → 越权拒绝（不得借用他人权限）。"""
        with pytest.raises(S.CronError) as exc:
            _create("steal", owner=OWNER_B, created_by=f"agent:{OWNER_A}",
                    command="echo x")
        assert "越权" in str(exc.value)
        assert S.get_job("steal") is None

    def test_audit_distinguishes_created_by_and_owner(self):
        """审计两个维度可区分：由谁创建（created_by）与以谁身份执行（owner）。"""
        job = _create("dual", owner=OWNER_A, created_by=f"agent:{OWNER_A}",
                      command="echo x")
        assert job["owner"] == OWNER_A
        assert job["created_by"] == f"agent:{OWNER_A}"
        row = S.audit_trail("dual")[0]
        assert row["changed_by"] == f"agent:{OWNER_A}"

    def test_owner_environment_is_loaded_from_owner_profile(self):
        """归属环境 = 该 agent 的配置 + 凭据 + 技能目录（不是调度器环境）。"""
        env = E.load_owner_environment(OWNER_A)
        assert env.owner == OWNER_A
        assert env.config["model"]["default"] == f"{OWNER_A}-model"
        assert env.credentials[_env_key(OWNER_A)] == f"key-for-{OWNER_A}"
        assert env.sandbox_env()["SHEPHERD_PROFILE"] == OWNER_A
        assert E.load_owner_environment(OWNER_B).credentials[_env_key(OWNER_B)] \
            == f"key-for-{OWNER_B}"

    def test_missing_owner_profile_is_explicit_not_fallback(self):
        """归属 profile 不存在 → 明确失败，不回退调度器环境。"""
        with pytest.raises(E.OwnerNotFound):
            E.load_owner_environment("nobody-here")
        # 空归属同样明确失败
        with pytest.raises(E.OwnerNotFound):
            E.load_owner_environment("")

    def test_owner_env_scope_overrides_then_restores(self, monkeypatch):
        """以某身份执行期间临时挂载归属环境，退出后原样还原（不污染调度器）。"""
        monkeypatch.setenv("SHEPHERD_PROFILE", SCHEDULER_PROFILE)
        monkeypatch.delenv(_env_key(OWNER_A), raising=False)
        env = E.load_owner_environment(OWNER_A)
        with E.owner_env_scope(env):
            assert os.environ["SHEPHERD_PROFILE"] == OWNER_A
            assert os.environ[_env_key(OWNER_A)] == f"key-for-{OWNER_A}"
        assert os.environ["SHEPHERD_PROFILE"] == SCHEDULER_PROFILE
        assert _env_key(OWNER_A) not in os.environ

    async def test_script_executes_with_owner_credentials_not_scheduler_env(self):
        """以 A 登记的任务 → 脚本执行时用的是 A 的 profile 与凭据（非调度器环境）。"""
        _create(
            "creds", owner=OWNER_A, created_by=f"agent:{OWNER_A}",
            command=f'printf "%s|%s" "$SHEPHERD_PROFILE" "${_env_key(OWNER_A)}"',
        )
        _set_due("creds")
        await S.CronScheduler(owner="host:1").tick()
        log = _run_log("creds")[0]
        assert log["status"] == "ok"
        assert f"{OWNER_A}|key-for-{OWNER_A}" in log["output"]
        assert SCHEDULER_PROFILE not in log["output"]

    async def test_missing_owner_env_fails_job_explicitly(self, monkeypatch, tmp_path):
        """归属 profile 被删 → 任务明确失败（不用调度器身份干活）。"""
        import shutil

        shutil.rmtree(tmp_path / "profiles" / OWNER_A)
        _create("gone", owner=OWNER_A, created_by=f"agent:{OWNER_A}", command="echo x")
        _set_due("gone")
        await S.CronScheduler(owner="host:1").tick()
        log = _run_log("gone")[0]
        assert log["status"] == "error"
        assert "归属环境不可用" in log["error"]

    def test_agent_cannot_modify_another_owners_job(self):
        _create("mine", owner=OWNER_A, created_by=f"agent:{OWNER_A}", command="echo x")
        with pytest.raises(S.CronError):
            S.update_job("mine", {"name": "改名"}, changed_by=f"agent:{OWNER_B}",
                         reason="越权尝试")

    def test_owner_suspended_archived_activated_leave_no_orphans(self):
        """归属停用/归档 → 名下任务被显式处理；恢复 → 回到 active（不留孤儿）。"""
        _create("o1", owner=OWNER_A, created_by=f"agent:{OWNER_A}", command="echo x")
        _create("o2", owner=OWNER_A, created_by=f"agent:{OWNER_A}", command="echo x")
        _create("other", owner=OWNER_B, created_by=f"agent:{OWNER_B}", command="echo x")
        sched = S.CronScheduler()

        sched.on_profile_suspended(OWNER_A)
        assert S.get_job("o1")["status"] == "suspended"
        assert S.get_job("o2")["status"] == "suspended"
        assert S.get_job("other")["status"] == "active"  # 别人的任务不受影响

        sched.on_profile_archived(OWNER_A)
        assert S.get_job("o1")["status"] == "disabled"
        assert S.get_job("other")["status"] == "active"

        sched.on_profile_activated(OWNER_A)
        assert S.get_job("o1")["status"] == "active"
        assert S.get_job("o1")["next_run_at"] > S._fmt(S._now())

        trail = [t for t in S.audit_trail("o1") if t["field"] == "status"]
        assert [t["new_value"] for t in trail] == ["active", "disabled", "suspended"]

    async def test_resolve_owner_home_target(self):
        """home channel 由归属自己解析（投递目标是归属的属性）。"""
        assert D.owner_home_target(OWNER_A) == "feishu:oc_owner_a"
        assert D.owner_home_target("nobody-here") == ""


# ── §十 结果交付与智能体反应 ───────────────────────────────────

class TestDeliveryAndReaction:

    def test_declared_delivery_target_is_permission_checked(self):
        """显式目标必须等于归属主频道或在其 allowlist 中；否则拒绝。"""
        assert D.validate_delivery_target(OWNER_A, "home") == "home"
        assert D.validate_delivery_target(OWNER_A, "origin") == "origin"
        assert D.validate_delivery_target(OWNER_A, "feishu:oc_owner_a") == "feishu:oc_owner_a"
        with pytest.raises(S.CronError):
            D.validate_delivery_target(OWNER_A, "feishu:oc_someone_else")
        with pytest.raises(S.CronError):
            D.validate_delivery_target(OWNER_A, "sms:+10086")
        with pytest.raises(S.CronError):
            _create("bad-target", command="echo x", delivery_target="feishu:oc_elsewhere")

    def test_reaction_and_wake_budget_are_validated(self):
        with pytest.raises(S.CronError):
            _create("bad-reaction", command="echo x", reaction="sometimes")
        with pytest.raises(S.CronError):
            _create("bad-budget", command="echo x", wake_budget_per_hour=-1)
        ok = _create("good", command="echo x", reaction="never", wake_budget_per_hour=2)
        assert ok["reaction"] == "never" and ok["wake_budget_per_hour"] == 2

    async def test_rich_form_used_when_platform_supports_it(self):
        """支持富形态的平台发富形态（卡片），无降级。"""
        tr = _FakeTransport()
        res = await D.CronDelivery(transport_factory=lambda t: tr).deliver(
            "feishu:oc_owner_a", title="标题", markdown="正文", fields={"k": "v"}, status="ok",
        )
        assert res.ok and res.form == "card" and res.degrade_reason == ""
        assert len(tr.rich) == 1 and tr.texts == []

    async def test_platform_without_rich_form_degrades_and_records_reason(self):
        """平台不支持富形态 → 降级为 Markdown 且**记录降级原因**（降级不静默）。"""
        tr = _FakeTransport(platform="flute", supports_rich=False)
        res = await D.CronDelivery(transport_factory=lambda t: tr).deliver(
            "flute:agent-b", title="标题", markdown="正文", status="ok",
        )
        assert res.ok and res.form == "markdown"
        assert res.degrade_reason.startswith(D.DEGRADE_PLATFORM)
        assert tr.rich == [] and len(tr.texts) == 1

    async def test_permission_denied_rich_form_degrades_and_records_reason(self):
        """富形态发送权限不足 → 降级为文本且原因标注「权限不足」（不硬失败）。"""
        tr = _FakeTransport(rich_error="403 permission denied: no card scope")
        res = await D.CronDelivery(transport_factory=lambda t: tr).deliver(
            "feishu:oc_owner_a", title="标题", markdown="正文", status="ok",
        )
        assert res.ok and res.form == "markdown"
        assert res.degrade_reason.startswith(D.DEGRADE_PERMISSION)
        assert "403" in res.degrade_reason

    async def test_degrade_recorded_in_run_log_and_wake(self):
        """降级原因随结果留痕：运行日志与唤醒记录都能查到。"""
        tr = _FakeTransport(rich_error="403 permission denied")
        _create("deg", command="echo x", reaction="always")
        _set_due("deg")
        await S.CronScheduler(owner="host:1",
                              delivery=D.CronDelivery(transport_factory=lambda t: tr)).tick()
        wake = _wakes("deg")[0]
        assert wake["form"] == "markdown"
        assert D.DEGRADE_PERMISSION in wake["degrade_reason"]
        assert wake["delivery_target"] == "feishu:oc_owner_a"

    async def test_delivery_proceeds_when_trace_db_unavailable(self, monkeypatch, tmp_path):
        """留痕是交付的**下游**：flow.db 打不开时投递照做，降级原因照记。

        回归背景：统一交付入口曾把「写库留痕」放在投递**之前**且不设防，
        于是 DB 不可用 → 整次交付被吞 → ``form="none"``、``degrade_reason`` 为空。
        交付本是「富形态不可用时的兜底」，兜底自己成了更前置的失败点 —— 因果颠倒。
        """
        import shepherd.flow.db as fdb

        monkeypatch.setattr(fdb, "DB_PATH", str(tmp_path / "no-such-dir" / "flow.db"))
        with pytest.raises(sqlite3.OperationalError):
            fdb._connect()  # 前提成立：DB 确实不可用

        tr = _FakeTransport(rich_error="403 permission denied")
        _create("deg-nodb", command="echo x", reaction="always")
        _set_due("deg-nodb")
        await S.CronScheduler(owner="host:1",
                              delivery=D.CronDelivery(transport_factory=lambda t: tr)).tick()

        wake = _wakes("deg-nodb")[0]
        assert wake["form"] == "markdown"                 # 富形态失败 → 降级
        assert D.DEGRADE_PERMISSION in wake["degrade_reason"]   # 降级原因照记
        assert wake["delivery_error"] == ""               # 交付本身没出错
        assert tr.texts and not tr.rich                   # 文本真的发出去了

    async def test_normal_completion_does_not_wake_owner(self):
        """正常完成 → 默认不唤醒（避免淹没在成功噪声里）。"""
        _create("quiet", command="echo ok")
        _set_due("quiet")
        await S.CronScheduler(owner="host:1").tick()
        assert _run_log("quiet")[0]["status"] == "ok"
        assert _wakes("quiet") == []

    async def test_abnormal_completion_wakes_owner_with_result(self):
        """非正常结束 → 归属智能体被唤醒并收到结果（按常规流程处理）。"""
        handled: list = []
        _create("loud", command="echo nope >&2; exit 3")
        _set_due("loud")
        await S.CronScheduler(owner="host:1", wake_handler=handled.append).tick()

        wakes = _wakes("loud")
        assert len(wakes) == 1
        wake = wakes[0]
        assert wake["owner"] == OWNER_A and wake["status"] == "error"
        assert "loud" in wake["body"] and "exit_code=3" in wake["reason"]
        assert wake["delivery_target"] == "feishu:oc_owner_a"
        # 内联处理器（同进程 = 归属进程）当场收到这条结果
        assert handled and handled[0]["job_id"] == "loud"
        assert handled[0]["owner"] == OWNER_A

    async def test_reaction_never_silences_even_on_failure(self):
        _create("silent", command="exit 1", reaction="never")
        _set_due("silent")
        await S.CronScheduler(owner="host:1").tick()
        assert _run_log("silent")[0]["status"] == "error"
        assert _wakes("silent") == []

    async def test_reaction_always_reports_success(self):
        _create("noisy", command="echo ok", reaction="always")
        _set_due("noisy")
        await S.CronScheduler(owner="host:1").tick()
        wakes = _wakes("noisy")
        assert len(wakes) == 1 and wakes[0]["status"] == "ok"

    async def test_manual_run_once_does_not_trigger_reaction(self):
        """人工 run-once 不产生「需要唤醒」的语义（唤醒针对自动调度）。"""
        _create("manual", command="exit 1")
        sched = S.CronScheduler(owner="host:1")
        result = await sched.run_job_once("manual")
        assert result["status"] == "error"
        assert _wakes("manual") == []
        assert _run_log("manual")[0]["status"] == "error"

    async def test_wake_poller_consumes_once(self):
        """唤醒消费循环：认领一次，重复轮询不再处理（原子认领）。"""
        _create("poll", command="exit 1")
        _set_due("poll")
        await S.CronScheduler(owner="host:1").tick()

        got: list = []
        poller = D.CronWakePoller(OWNER_A, got.append)
        assert await poller.poll_once() == 1
        assert got[0]["job_id"] == "poll" and got[0]["message"]
        assert await poller.poll_once() == 0
        # 只认领投给本归属的记录
        assert await D.CronWakePoller(OWNER_B, lambda r: None).poll_once() == 0

    def test_wake_count_last_hour_and_claim_atomicity(self):
        _create("cnt", command="exit 1")
        S._tx()
        for _ in range(2):
            D.record_wake({"id": "cnt", "owner": OWNER_A}, status="error", reason="boom",
                          title="t", body="b")
        assert D.wake_count_last_hour("cnt") == 2
        wid = _wakes("cnt")[0]["id"]
        assert D.claim_wake(wid, by="agent:" + OWNER_A) is True
        assert D.claim_wake(wid, by="agent:" + OWNER_A) is False


# ── §十一 兜底与升级 ──────────────────────────────────────────

class TestEscalationAndAudit:

    async def test_consecutive_failures_escalate_with_failure_history(self):
        """连续失败达阈值 → 自动暂停 + 停止自主重试 + 产出「需人工介入」消息（含历史）。"""
        _create("esc", command="exit 7")
        sched = S.CronScheduler(owner="host:1", max_consecutive_failures=3)
        for _ in range(3):
            _set_due("esc")
            await sched.tick()

        job = S.get_job("esc")
        assert job["status"] == "suspended"
        assert int(job["attention_required"]) == 1
        assert job["retry_closed_at"]
        assert int(job["fail_count"]) == 3

        esc = _wakes("esc", escalation=True)
        assert len(esc) == 1
        msg = esc[0]["body"]
        assert "需要人工介入" in msg
        assert "exit_code=7" in msg                      # 失败历史：什么原因
        assert msg.count("→ `error`") >= 2               # 失败历史：哪几次
        assert "已停止自主重试" in msg                    # 自主通道关闭
        assert json.loads(esc[0]["payload"])["history"]

        # 变更审计留痕：谁改的（系统）/ 改了什么（status → suspended）
        trail = [t for t in S.audit_trail("esc") if t["field"] == "status"]
        assert trail and trail[0]["new_value"] == "suspended"
        assert trail[0]["changed_by"] == "system:cron"

    async def test_escalated_job_stops_autonomous_retry_until_human(self):
        """达上限后不再自主重试；人处理后（enable）自主通道重新打开。"""
        _create("stop", command="exit 1")
        sched = S.CronScheduler(owner="host:1", max_consecutive_failures=2)
        for _ in range(2):
            _set_due("stop")
            await sched.tick()
        assert S.get_job("stop")["status"] == "suspended"

        # 再到期也不会执行（自主重试通道已关闭）
        before = len(_run_log("stop"))
        _set_due("stop")
        await sched.tick()
        assert len(_run_log("stop")) == before

        S.set_job_status("stop", "active", changed_by="cli:human", reason="人工处理完")
        job = S.get_job("stop")
        assert job["status"] == "active"
        assert int(job["attention_required"]) == 0
        assert job["retry_closed_at"] is None
        assert int(job["fail_count"]) == 0

    async def test_wake_rate_budget_escalates_instead_of_looping(self):
        """唤醒频率超上限 → 直接升级，不再继续「失败→唤醒」高频循环（§十一 11.1）。"""
        _create("budget", command="exit 1", wake_budget_per_hour=1)
        D.record_wake({"id": "budget", "owner": OWNER_A}, status="error", reason="prior",
                      title="t", body="b")
        _set_due("budget")
        await S.CronScheduler(owner="host:1").tick()
        esc = _wakes("budget", escalation=True)
        assert len(esc) == 1
        assert "唤醒频率超上限" in esc[0]["reason"]
        assert S.get_job("budget")["status"] == "suspended"

    def test_update_job_records_full_audit_trail(self):
        """任务定义变更审计：谁改的 / 何时 / 改了什么 / 为什么。"""
        _create("aud", command="echo x")
        S.update_job("aud", {"schedule": "*/5 * * * *"},
                     changed_by=f"agent:{OWNER_A}", reason="周期太密，改成 5 分钟")
        job = S.get_job("aud")
        assert job["schedule"] == "*/5 * * * *"

        trail = S.audit_trail("aud")
        entry = [t for t in trail if t["field"] == "schedule"][0]
        assert entry["changed_by"] == f"agent:{OWNER_A}"
        assert entry["old_value"] == "* * * * *"
        assert entry["new_value"] == "*/5 * * * *"
        assert entry["reason"] == "周期太密，改成 5 分钟"
        assert entry["changed_at"]

    def test_update_rejects_unknown_field_and_keeps_definition(self):
        _create("aud2", command="echo x")
        with pytest.raises(S.CronError):
            S.update_job("aud2", {"owner": OWNER_B}, changed_by="cli:t", reason="偷改归属")
        assert S.get_job("aud2")["owner"] == OWNER_A

    def test_update_with_no_real_change_records_nothing(self):
        _create("aud3", command="echo x")
        S.update_job("aud3", {"name": "测试 aud3"}, changed_by="cli:t", reason="同值")
        assert all(t["field"] != "name" for t in S.audit_trail("aud3"))

    def test_escalation_message_helper_contains_history(self):
        _create("msg", command="echo x")
        msg = D.build_escalation_message(
            S.get_job("msg"), reason="测试原因",
            history=[{"started_at": "2026-01-01 00:00:00", "status": "error",
                      "duration_ms": 12, "error": "exit_code=1"}],
        )
        assert "需要人工介入" in msg and "测试原因" in msg
        assert "exit_code=1" in msg and "12ms" in msg


# ── CLI 入口（audit / update / wakes）───────────────────────────

class TestCronCliSecondBatch:

    def test_create_records_owner_and_participation(self):
        r = _cli("create", "--id", "cli1", "--name", "命令行任务", "--schedule", "* * * * *",
                 "--owner", OWNER_A, "--created-by", "cli:tester",
                 "--participation", "script", "--command", "echo x")
        assert r.returncode == 0, r.stderr
        assert f"owner={OWNER_A}" in r.stdout
        assert S.get_job("cli1")["created_by"] == "cli:tester"

    def test_create_with_cross_owner_is_rejected_exit_2(self):
        r = _cli("create", "--id", "cli2", "--name", "越权", "--schedule", "* * * * *",
                 "--owner", OWNER_B, "--created-by", f"agent:{OWNER_A}",
                 "--command", "echo x")
        assert r.returncode == 2
        assert "越权" in r.stderr
        assert S.get_job("cli2") is None

    def test_update_requires_reason_and_writes_audit(self):
        _create("cli3", command="echo x")
        bad = _cli("update", "cli3", "--schedule", "*/9 * * * *")
        assert bad.returncode == 2  # --reason 必填
        ok = _cli("update", "cli3", "--schedule", "*/9 * * * *",
                  "--by", f"agent:{OWNER_A}", "--reason", "CLI 调整")
        assert ok.returncode == 0, ok.stderr

        shown = _cli("audit", "cli3")
        assert shown.returncode == 0
        assert "*/9 * * * *" in shown.stdout and "CLI 调整" in shown.stdout
        assert f"agent:{OWNER_A}" in shown.stdout

    def test_wakes_lists_owner_inbox(self):
        D.record_wake({"id": "cli4", "owner": OWNER_A}, status="error", reason="r",
                      title="t", body="b")
        r = _cli("wakes", "--owner", OWNER_A, "--pending")
        assert r.returncode == 0
        assert "cli4" in r.stdout and OWNER_A in r.stdout
        assert _cli("wakes", "--owner", OWNER_B, "--pending").stdout.strip() == "(no wakes)"
