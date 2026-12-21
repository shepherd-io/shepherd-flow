"""0.4.2 · #302 第三部分 —— cron 归属化调度与归属化投递。

覆盖 ``docs/design/scheduling.md`` §六（owner-scoped 租约 / 归属过滤）与 §6.4
（归属化投递凭据）:

- **归属化执行**：租约按归属 profile 命名（``scheduler:<profile>``），到期任务按
  ``owner = self.profile`` 过滤 —— A 的网关不会执行 B 的到期任务（租约 / 过滤双证）；
  无 profile（CLI / 测试）保持全局租约与全量到期任务（历史语义不变）。
- **系统维护任务**（``created_by='system'``）任一 profile 实例可原子占位执行；
  **别家到期任务**留在原处、计入 ``deferred``（不静默丢）等归属网关醒来。
- **归属化投递**：结果交付用**归属 profile 自己的 bot** 凭据（从归属 profile 的
  env 文件解析，不读执行进程的 ``os.environ``）：拦截 httpx 断言 token 请求的
  ``app_id`` 是归属 bot ⇒ 修 #302「用错 bot 投到归属 home chat ⇒ 400」。
  卡片（富形态）与降级文本两条路径都覆盖；归属缺凭据时 fail-closed（不回退到执行
  进程的 bot）。
- ``tools/send_message._get_home_channel`` 不再走 ``~/.shepherd``（``owner_env_scope``
  把 ``HOME`` 切到归属 home 后会读不到 ``profile.yaml``）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import shepherd.feishu as feishu_mod
import shepherd.flow.db as flow_db
from shepherd.cron import delivery as D
from shepherd.cron import scheduler as S

ALPHA = "alpha-sheep"
BETA = "beta-sheep"
ALPHA_CHAT = "oc_alpha_home"
BETA_CHAT = "oc_beta_home"
ALPHA_APP = "cli_alpha_bot"
BETA_APP = "cli_beta_bot"


# ── fixtures ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """独立 runtime.db / flow.db + 两个 profile；进程环境故意是 alpha 的 bot。"""
    runtime = tmp_path / "runtime.db"
    flow = tmp_path / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow))
    monkeypatch.setenv("SHEPHERD_PROFILE", ALPHA)
    # 执行进程（alpha 的网关）自己的 bot 凭据 —— 投递若走进程环境就会用错 bot
    monkeypatch.setenv("FEISHU_APP_ID", ALPHA_APP)
    monkeypatch.setenv("FEISHU_APP_SECRET", "alpha-secret")
    monkeypatch.delenv("FEISHU_BASE_URL", raising=False)

    _make_profile(tmp_path, ALPHA, chat=ALPHA_CHAT, app_id=ALPHA_APP, secret="alpha-secret")
    _make_profile(tmp_path, BETA, chat=BETA_CHAT, app_id=BETA_APP, secret="beta-secret")

    monkeypatch.setattr(flow_db, "DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(flow))
    S.ensure_schema()
    flow_db.ensure_schema(str(flow))
    return tmp_path


def _make_profile(home, profile_id: str, *, chat: str, app_id: str, secret: str) -> None:
    """按生产形态造 profile：声明的 env 键名 + profile.env + home_channel。"""
    pdir = Path(home) / "profiles" / profile_id
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    prefix = profile_id.upper().replace("-", "_")
    cfg = {
        "model": {"default": f"{profile_id}-model"},
        "deployment": {
            "home_channel": {"feishu_chat_id": chat},
            "feishu": {
                "app_id_env": f"{prefix}_FEISHU_APP_ID",
                "app_secret_env": f"{prefix}_FEISHU_APP_SECRET",
            },
        },
    }
    (pdir / "profile.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    lines = [f"{prefix}_API_KEY=key-for-{profile_id}"]
    if app_id:
        lines += [
            f"{prefix}_FEISHU_APP_ID={app_id}",
            f"{prefix}_FEISHU_APP_SECRET={secret}",
        ]
    (pdir / "profile.env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _job(job_id: str, owner: str, **kw) -> dict:
    params = {
        "name": f"测试 {job_id}",
        "schedule": "* * * * *",
        "job_type": "script",
        "command": "echo hi",
        "job_id": job_id,
        "owner": owner,
        "created_by": "cli:tester",
    }
    params.update(kw)
    return S.create_job(**params)


def _set_due(job_id: str, when: str = "2020-01-01 00:00:00") -> None:
    with S._tx() as conn:
        conn.execute("UPDATE cron_jobs SET next_run_at = ? WHERE id = ?", (when, job_id))


def _run_log(job_id: str) -> list[dict]:
    with S._tx() as conn:
        rows = conn.execute(
            "SELECT * FROM cron_run_log WHERE job_id = ? ORDER BY id", (job_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def _leases() -> dict[str, str]:
    with S._tx() as conn:
        rows = conn.execute("SELECT name, owner FROM cron_lease").fetchall()
    return {str(r["name"]): str(r["owner"]) for r in rows}


# ── 假 httpx（截获 token / 发消息请求，不真发）────────────────────

class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload
        self.status_code = 200
        self.text = ""

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeAsyncClient:
    def __init__(self, captured: list, *, fail_rich: bool):
        self._captured = captured
        self._fail_rich = fail_rich

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kw):
        payload = kw.get("json") or {}
        self._captured.append((url, payload))
        if "tenant_access_token" in url:
            return _FakeResponse(
                {"code": 0, "tenant_access_token": "tok", "expire": 7200}
            )
        if self._fail_rich and payload.get("msg_type") == "interactive":
            raise feishu_mod.httpx.ConnectError("rich send failed (test)")
        return _FakeResponse({"code": 0, "data": {"message_id": "om_test"}})


def _install_fake_httpx(monkeypatch, captured: list, *, fail_rich: bool = False) -> None:
    monkeypatch.setattr(
        feishu_mod.httpx,
        "AsyncClient",
        lambda *a, **k: _FakeAsyncClient(captured, fail_rich=fail_rich),
    )


def _token_app_ids(captured: list) -> list[str]:
    return [p.get("app_id") for u, p in captured if "tenant_access_token" in u]


def _messages(captured: list) -> list[dict]:
    return [p for u, p in captured if "/im/v1/messages" in u]


# ── §六 owner-scoped 租约 + 归属过滤 ────────────────────────────

class TestOwnerScopedScheduling:

    async def test_two_profile_gateways_only_execute_their_own_due_jobs(self):
        """A/B 两个假 profile 网关并存：A 只执行 A 的到期任务（租约 / 过滤双证）。"""
        _job("alpha-job", ALPHA)
        _job("beta-job", BETA)
        _set_due("alpha-job")
        _set_due("beta-job")

        sched_a = S.CronScheduler(check_interval=1, profile=ALPHA, owner="host:a")
        sched_b = S.CronScheduler(check_interval=1, profile=BETA, owner="host:b")

        r_a = await sched_a.tick()
        assert r_a["lease"] is True and r_a["due"] == 1 and r_a["executed"] == 1
        assert r_a["deferred"] == 1, "别家到期任务必须计入 deferred（不静默）"
        assert _leases() == {f"scheduler:{ALPHA}": "host:a"}
        assert len(_run_log("alpha-job")) == 1
        assert _run_log("beta-job") == [], "A 的网关不得执行 B 的到期任务"
        # B 的任务原样留在原处（没有丢：next_run_at 仍是过期值）
        beta_job = S.get_job("beta-job")
        assert beta_job["running_since"] is None
        assert beta_job["next_run_at"] <= "2020-01-01 00:00:01"

        r_b = await sched_b.tick()
        assert r_b["lease"] is True and r_b["due"] == 1 and r_b["executed"] == 1
        assert r_b["deferred"] == 0
        assert _leases() == {
            f"scheduler:{ALPHA}": "host:a",
            f"scheduler:{BETA}": "host:b",
        }, "每 profile 一个租约：A 持有 scheduler:A 不阻塞 B 拿 scheduler:B"
        assert len(_run_log("beta-job")) == 1

        # B 的任务再次到期：A 的 tick 仍然不会碰它
        _set_due("beta-job")
        r_a2 = await sched_a.tick()
        assert r_a2["executed"] == 0 and r_a2["deferred"] == 1
        assert len(_run_log("beta-job")) == 1

    async def test_profileless_scheduler_keeps_global_lease_and_due_query(self):
        """无 profile（CLI / 测试 / 单机）：沿用全局租约名与全量到期任务（不变）。"""
        _job("alpha-job", ALPHA)
        _job("beta-job", BETA)
        _set_due("alpha-job")
        _set_due("beta-job")

        sched = S.CronScheduler(check_interval=1, owner="host:cli")
        r = await sched.tick()
        assert r["lease"] is True and r["due"] == 2 and r["executed"] == 2
        assert r["deferred"] == 0
        assert _leases() == {S.LEASE_NAME: "host:cli"}
        assert len(_run_log("alpha-job")) == 1 and len(_run_log("beta-job")) == 1

    async def test_system_maintenance_job_is_shared_but_user_jobs_stay_owner_scoped(self):
        """``created_by='system'`` 的维护任务任一 profile 可执行（原子占位防重）。"""
        _job("sys-cleanup", ALPHA, created_by="system")
        _job("alpha-private", ALPHA)
        _set_due("sys-cleanup")
        _set_due("alpha-private")

        sched_b = S.CronScheduler(check_interval=1, profile=BETA, owner="host:b")
        r = await sched_b.tick()
        assert r["executed"] == 1 and r["deferred"] == 1
        assert len(_run_log("sys-cleanup")) == 1
        assert _run_log("alpha-private") == []

    async def test_due_jobs_of_a_down_owner_wait_and_run_once_it_comes_back(self):
        """归属网关停用：任务留在原处等它醒来（不静默丢），醒来后补跑一次。"""
        _job("beta-job", BETA)
        _set_due("beta-job", when="2020-01-01 00:00:00")

        sched_a = S.CronScheduler(check_interval=1, profile=ALPHA, owner="host:a")
        for _ in range(2):
            r = await sched_a.tick()
            assert r["executed"] == 0 and r["deferred"] == 1
        assert S.get_job("beta-job")["next_run_at"] == "2020-01-01 00:00:00"

        sched_b = S.CronScheduler(check_interval=1, profile=BETA, owner="host:b")
        r = await sched_b.tick()
        assert r["executed"] == 1 and r["deferred"] == 0
        assert len(_run_log("beta-job")) == 1

    async def test_two_instances_of_same_profile_still_share_one_lease(self):
        """同一 profile 的两个实例仍互斥（租约按 owner 命名，不是按进程）。"""
        _job("beta-job", BETA)
        _set_due("beta-job")
        s1 = S.CronScheduler(check_interval=1, profile=BETA, owner="host:1")
        s2 = S.CronScheduler(check_interval=1, profile=BETA, owner="host:2")
        r1 = await s1.tick()
        r2 = await s2.tick()
        assert r1["lease"] is True and r1["executed"] == 1
        assert r2["lease"] is False and r2["executed"] == 0
        assert len(_run_log("beta-job")) == 1


# ── §6.4 归属化投递凭据 ─────────────────────────────────────────

class TestOwnerScopedDelivery:

    async def test_owner_bot_credentials_drive_cron_delivery_card(self, monkeypatch):
        """进程环境是 alpha 的 bot；B 的结果卡必须用 **B 的 bot** 发到 B 的 home chat。"""
        captured: list = []
        _install_fake_httpx(monkeypatch, captured)
        job = _job("beta-alert", BETA, reaction="always")

        summary = await D.deliver_result(job, {"status": "ok", "duration_ms": 5})

        assert summary["woken"] is True and summary["form"] == "card"
        assert not summary.get("delivery_error")
        assert _token_app_ids(captured) == [BETA_APP]
        msgs = _messages(captured)
        assert len(msgs) == 1
        assert msgs[0]["receive_id"] == BETA_CHAT and msgs[0]["msg_type"] == "interactive"

    async def test_owner_bot_credentials_cover_degraded_text_path(self, monkeypatch):
        """富形态失败回落文本：两条路径的 token 请求都必须是归属 bot。"""
        captured: list = []
        _install_fake_httpx(monkeypatch, captured, fail_rich=True)
        job = _job("beta-degrade", BETA, reaction="always")

        summary = await D.deliver_result(job, {"status": "error", "reason": "boom"})

        assert summary["woken"] is True
        assert summary["form"] == "markdown" and summary["degrade_reason"]
        assert not summary.get("delivery_error")
        assert _token_app_ids(captured) == [BETA_APP, BETA_APP]
        msgs = _messages(captured)
        assert [m["msg_type"] for m in msgs] == ["interactive", "text"]
        assert all(m["receive_id"] == BETA_CHAT for m in msgs)

    async def test_scheduler_delivers_with_owner_bot_end_to_end(self, monkeypatch):
        """A 的进程里跑 B 的网关调度（profile=BETA）：结果卡的 bot 仍是归属 B 的。"""
        captured: list = []
        _install_fake_httpx(monkeypatch, captured)
        _job("beta-e2e", BETA, reaction="always")
        _set_due("beta-e2e")
        _job("alpha-e2e", ALPHA, reaction="always")
        _set_due("alpha-e2e")

        r = await S.CronScheduler(check_interval=1, profile=BETA, owner="host:b").tick()

        assert r["executed"] == 1 and r["deferred"] == 1
        assert len(_run_log("beta-e2e")) == 1 and _run_log("alpha-e2e") == []
        assert _token_app_ids(captured) == [BETA_APP]
        assert _messages(captured)[0]["receive_id"] == BETA_CHAT

    async def test_missing_owner_credentials_fail_closed_not_process_bot(
        self, monkeypatch, tmp_path
    ):
        """归属 profile 没有飞书凭据 ⇒ 明确失败，绝不回退到执行进程的 bot。"""
        _make_profile(tmp_path, "gamma-sheep", chat="oc_gamma", app_id="", secret="")
        captured: list = []
        _install_fake_httpx(monkeypatch, captured)
        job = _job("gamma-alert", "gamma-sheep", reaction="always")

        summary = await D.deliver_result(job, {"status": "ok"})

        assert captured == [], "缺归属凭据时不得用进程 bot 发任何请求"
        assert "未找到飞书凭据" in (summary.get("delivery_error") or "")

    async def test_flow_delivery_without_owner_keeps_process_env(self, monkeypatch):
        """非归属化交付（owner 为空）行为不变：仍按进程环境凭据。"""
        from shepherd.flow import delivery as hub

        captured: list = []
        _install_fake_httpx(monkeypatch, captured)
        d = hub.Delivery(
            subject_type=hub.SUBJECT_TASK,
            subject_id="manual-1",
            subject_title="manual",
            final_status=hub.STATUS_COMPLETED,
            summary="done",
            targets=[f"feishu:{ALPHA_CHAT}"],
        )
        out = await hub.deliver(d)
        assert out.delivered is True
        assert _token_app_ids(captured) == [ALPHA_APP]


# ── send_message 的 home_channel 解析（同 #303 根因）──────────────

def test_send_message_home_channel_resolves_under_owner_env_scope(monkeypatch, tmp_path):
    """``owner_env_scope`` 把 HOME 切到归属 home 后，主频道仍能解析（不靠 ``~``）。"""
    import importlib

    sm = importlib.import_module("shepherd.tools.send_message")

    fake_home = tmp_path / "profiles" / BETA / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_PROFILE", BETA)
    monkeypatch.setenv("HOME", str(fake_home))
    assert sm._get_home_channel() == BETA_CHAT
