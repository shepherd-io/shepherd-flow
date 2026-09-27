"""框架 SOUL 执行体 · 独立进程 ＋ 只读人格 ＋ 漏跑补执行 —— 验收测试。

覆盖五道验收：
  ① profile ＋ 只读 SOUL 接线（人格/身份都就位，且人格**只能**来自框架层）
  ② SOUL 只读（执行体不读 profile 层 SOUL；人格缺失 ⇒ 不跑）
  ③ 独立进程（CLI 入口可作独立进程启动；排班时钟跨进程持久）
  ④ 漏跑补执行（判据：首次即跑 / 网格锚定 / 停机补跑有上限且留痕）
  ⑤ 不回归（缺省关闭 ⇒ 既有网关路径逐字不变；网关侧自查缺省为 False）
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from shepherd.process import execution_body as eb

REPO = Path(__file__).resolve().parent.parent
SOULS = REPO / "souls"


# ── 夹具 · Fixtures ──────────────────────────────────────────


def _write_profile(home: Path, profile_id: str, body_block: dict | None, *, model: str = "m-1"):
    """在临时 SHEPHERD_HOME 里造一个 profile（配置 + 凭据）。"""
    pdir = home / "profiles" / profile_id
    pdir.mkdir(parents=True, exist_ok=True)
    lines = [f"profile:\n  id: {profile_id}", "model:", f"  default: {model}",
             "  provider: deepseek"]
    if body_block is not None:
        lines += ["deployment:", "  execution_bodies:", "    review:"]
        for key, value in body_block.items():
            lines.append(f"      {key}: {json.dumps(value)}")
    (pdir / "profile.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (pdir / "profile.env").write_text("SHEPHERD_API_KEY=stub\n", encoding="utf-8")
    return pdir


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """隔离的 SHEPHERD_HOME + 运行时库（绝不碰生产库）。"""
    home = tmp_path / "shepherd-home"
    home.mkdir()
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(tmp_path / "runtime.db"))
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    return home


def _review_interval() -> float:
    return eb.BODY_SPECS[eb.BODY_REVIEW].interval_hours * 3600.0


# ── ① 清单与配置 · Registry & config ─────────────────────────


def test_two_bodies_registered_and_bound_to_readonly_framework_souls():
    assert set(eb.BODY_NAMES) == {"imprint", "review"}
    for name in eb.BODY_NAMES:
        spec = eb.BODY_SPECS[name]
        assert spec.soul == name, "名字即人格名 —— 不做映射表（否则三者会悄悄漂移）"
        assert (SOULS / f"{name}.md").is_file()
        assert (SOULS / f"{name}.en.md").is_file(), "中英双语镜像必须齐"
        assert spec.catch_up_max >= 1


def test_disabled_by_default_so_existing_flows_are_untouched():
    for name in eb.BODY_NAMES:
        cfg = eb.resolve_body(name, config={})
        assert cfg.enabled is False
        assert eb.independent_body_enabled(name, {}) is False
        assert eb.adopted_by_independent_body(name, config={}) is False


def test_config_enables_each_body_independently():
    config = {
        "deployment": {
            "execution_bodies": {
                "review": {"enabled": True, "profile": "reviewer", "catch_up_max": 2}
            }
        }
    }
    review = eb.resolve_body("review", config=config)
    assert review.enabled is True
    assert review.profile == "reviewer"
    assert review.catch_up_max == 2
    assert eb.adopted_by_independent_body("review", config=config) is True

    imprint = eb.resolve_body("imprint", config=config)
    assert imprint.enabled is False, "两个执行体的开关互不影响（可单独停用）"
    assert eb.adopted_by_independent_body("imprint", config=config) is False


def test_unknown_body_is_a_clear_error():
    with pytest.raises(eb.BodyUnknown):
        eb.resolve_body("nope", config={})


def test_interval_and_catch_up_normalisation():
    config = {"deployment": {"execution_bodies": {"review": {
        "enabled": True, "interval_hours": -5, "catch_up_max": 0}}}}
    cfg = eb.resolve_body("review", config=config)
    assert cfg.interval_hours == eb.BODY_SPECS["review"].interval_hours
    assert cfg.catch_up_max == 1


def test_language_normalisation():
    config = {"deployment": {"execution_bodies": {"review": {
        "enabled": True, "language": "fr"}}}}
    assert eb.resolve_body("review", config=config).language == "zh"


# ── ② 只读人格 · Read-only persona ───────────────────────────


def test_persona_comes_from_framework_souls_only():
    cfg = eb.resolve_body("imprint", config={"deployment": {"execution_bodies": {
        "imprint": {"enabled": True, "profile": "someone"}}}})
    persona = eb.load_persona(cfg)
    on_disk = (SOULS / "imprint.md").read_text(encoding="utf-8").strip()
    assert persona.text == on_disk, "人格必须逐字来自只读框架 SOUL"
    assert persona.path.endswith("souls/imprint.md")
    assert persona.chars == len(on_disk)
    assert persona.digest == __import__("hashlib").sha256(
        on_disk.encode("utf-8")).hexdigest()[:12]


def test_persona_english_mirror_then_zh_fallback(sandbox, monkeypatch, tmp_path):
    cfg_en = eb.resolve_body("review", config={"deployment": {"execution_bodies": {
        "review": {"enabled": True, "language": "en"}}}})
    assert eb.load_persona(cfg_en).text == (SOULS / "review.en.md").read_text(
        encoding="utf-8").strip()

    # 英文镜像缺失 ⇒ 回落中文版（任何一份缺失都不让人格消失）。
    # 用 SHEPHERD_FLOW_HOME 指到只有中文版的一棵「框架树」。
    tree = tmp_path / "framework"
    (tree / "souls").mkdir(parents=True)
    (tree / "souls" / "imprint.md").write_text("# 刻印者（仅中文）\n", encoding="utf-8")
    monkeypatch.setenv("SHEPHERD_FLOW_HOME", str(tree))

    cfg_fallback = eb.resolve_body("imprint", config={"deployment": {"execution_bodies": {
        "imprint": {"enabled": True, "language": "en"}}}})
    persona = eb.load_persona(cfg_fallback)
    assert "刻印者" in persona.text
    assert persona.path.endswith("souls/imprint.md"), "回落时报告的是**实际**读到的文件"


def test_missing_soul_refuses_to_run_instead_of_faking_a_persona():
    cfg = eb.resolve_body("imprint", config={"deployment": {"execution_bodies": {
        "imprint": {"enabled": True, "soul": "no-such-soul"}}}})
    with pytest.raises(eb.PersonaUnavailable):
        eb.load_persona(cfg)


def test_body_never_reads_profile_level_soul(sandbox, monkeypatch):
    """profile 层 SOUL.md 存在也不被采用 —— 人格只能来自框架层。"""
    pdir = _write_profile(sandbox, "imprint-agent", {"enabled": True})
    (pdir / "SOUL.md").write_text("我是被改过的人格", encoding="utf-8")
    monkeypatch.setenv("SHEPHERD_PROFILE", "imprint-agent")

    cfg = eb.resolve_body("imprint")
    assert "被改过的人格" not in eb.load_persona(cfg).text
    assert "刻印者" in eb.load_persona(cfg).text


# ── ① 身份接线 · Identity wiring（profile 提供模型/凭据/技能）──


def test_identity_requires_an_owner_profile():
    cfg = eb.resolve_body("review", config={})
    with pytest.raises(eb.IdentityUnavailable):
        eb.load_identity(cfg)


def test_identity_loads_model_credentials_and_home_from_profile(sandbox, monkeypatch):
    _write_profile(sandbox, "review-agent", {"enabled": True}, model="m-review")
    monkeypatch.setenv("SHEPHERD_PROFILE", "review-agent")

    cfg = eb.resolve_body("review")
    assert cfg.enabled is True and cfg.profile == "review-agent"
    identity = eb.load_identity(cfg)
    assert identity.profile == "review-agent"
    assert identity.model == "m-review"
    assert identity.provider == "deepseek"
    assert identity.home == str(sandbox / "profiles" / "review-agent" / "home")
    assert "SHEPHERD_API_KEY" in identity.credential_keys


def test_identity_missing_profile_is_a_clear_error(sandbox, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "ghost")
    cfg = eb.resolve_body("review", config={"deployment": {"execution_bodies": {
        "review": {"enabled": True, "profile": "ghost"}}}})
    with pytest.raises(eb.IdentityUnavailable):
        eb.load_identity(cfg)


def test_startup_lines_are_the_wiring_evidence(sandbox, monkeypatch):
    _write_profile(sandbox, "review-agent", {"enabled": True}, model="m-review")
    monkeypatch.setenv("SHEPHERD_PROFILE", "review-agent")
    cfg = eb.resolve_body("review")
    lines = eb.startup_lines(cfg, plan=eb.plan_body_run(
        interval_seconds=cfg.interval_seconds, catch_up_max=cfg.catch_up_max))
    joined = "\n".join(lines)
    assert "souls/review.md" in joined and "sha=" in joined      # 人格
    assert "profile=review-agent" in joined and "model=m-review" in joined  # 身份
    assert "interval=" in joined and "catch_up_max=" in joined   # 排班


# ── ④ 漏跑补执行 · Catch-up planning（纯函数）─────────────────


def test_first_run_executes_immediately():
    now = datetime(2026, 9, 22, 10, 0, 0)
    plan = eb.plan_body_run(now=now, interval_seconds=3600, catch_up_max=3, last_slot=None)
    assert plan.reason == eb.REASON_FIRST_RUN
    assert plan.slots == (now,)
    assert plan.next_due_at == now + timedelta(seconds=3600)


def test_idle_before_the_next_slot():
    last = datetime(2026, 9, 22, 10, 0, 0)
    plan = eb.plan_body_run(now=last + timedelta(minutes=30), interval_seconds=3600,
                            catch_up_max=3, last_slot=last)
    assert plan.reason == eb.REASON_IDLE
    assert plan.slots == ()
    assert plan.next_due_at == last + timedelta(seconds=3600)


def test_on_time_slot_runs_once():
    last = datetime(2026, 9, 22, 10, 0, 0)
    plan = eb.plan_body_run(now=last + timedelta(seconds=3600), interval_seconds=3600,
                            catch_up_max=3, last_slot=last)
    assert plan.reason == eb.REASON_ON_TIME
    assert len(plan.slots) == 1
    assert plan.missed == 0 and plan.dropped == 0


def test_catch_up_after_downtime_is_bounded_and_leaves_a_trace():
    last = datetime(2026, 9, 22, 0, 0, 0)
    # 进程停了 5 个周期（最后一次记录在 00:00，现在 05:00）
    plan = eb.plan_body_run(now=last + timedelta(hours=5), interval_seconds=3600,
                            catch_up_max=3, last_slot=last)
    assert plan.reason == eb.REASON_CATCH_UP
    assert plan.due == 5
    assert plan.missed == 4, "停机期间错过的槽位要数得出来"
    assert len(plan.slots) == 3, "补跑有上限"
    assert plan.dropped == 2, "被放弃的槽位必须留痕（不是没发生）"
    # 保留的是**最近**的几个槽位：旧的复盘早被新的覆盖
    assert plan.slots == (last + timedelta(hours=3), last + timedelta(hours=4),
                          last + timedelta(hours=5))


def test_next_due_is_anchored_to_the_grid_not_to_now():
    last = datetime(2026, 9, 22, 0, 0, 0)
    now = last + timedelta(hours=2, minutes=17)
    plan = eb.plan_body_run(now=now, interval_seconds=3600, catch_up_max=3, last_slot=last)
    assert plan.next_due_at == last + timedelta(hours=3), "锚在网格上，节律不会漂"


# ── ③ 排班时钟跨进程持久 · Durable clock across processes ──────


def test_slot_ledger_round_trip(sandbox):
    slot = datetime(2026, 9, 22, 6, 0, 0)
    eb.record_slot("review", "review-agent", slot, status="ok", detail={"a": 1})
    assert eb.load_last_slot("review", "review-agent") == slot
    rows = eb.load_slots("review", "review-agent", limit=5)
    assert rows[0]["slot_at"] == "2026-09-22 06:00:00"
    assert rows[0]["status"] == "ok" and rows[0]["detail"]["a"] == 1


def test_slot_clock_survives_a_brand_new_interpreter(sandbox):
    """新解释器读回同一时刻 —— 这就是「网关重启不影响排班」的持久面。"""
    slot = datetime(2026, 9, 22, 7, 30, 0)
    eb.record_slot("imprint", "imprint-agent", slot, status="ok")

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src") + os.pathsep + env.get("PYTHONPATH", "")
    code = (
        "from shepherd.process import execution_body as eb;"
        "print(eb.load_last_slot('imprint','imprint-agent').isoformat())"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True, env=env, timeout=90)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == slot.isoformat()


# ── 执行 · Running one cycle / one process ───────────────────


async def _stub_driver(calls: list, *, status: str = "ok"):
    async def driver(ctx):
        calls.append(ctx.slot_at)
        return {"status": status, "driver": "stub"}
    return driver


@pytest.mark.asyncio
async def test_cycle_is_a_no_op_when_disabled(sandbox, tmp_path):
    out = await eb.run_body_cycle("review", config={}, emit=False)
    assert out["status"] == "disabled" and out["ran"] == 0
    assert eb.load_slots("review", "") == [], "关着的执行体不写任何状态"


@pytest.mark.asyncio
async def test_cycle_first_run_uses_persona_identity_and_records_slot(sandbox, monkeypatch):
    _write_profile(sandbox, "review-agent", {"enabled": True}, model="m-review")
    monkeypatch.setenv("SHEPHERD_PROFILE", "review-agent")
    calls: list = []
    now = datetime(2026, 9, 22, 9, 0, 0)

    out = await eb.run_body_cycle("review", driver=await _stub_driver(calls),
                                  now=now, emit=False)
    assert out["status"] == "ok" and out["ran"] == 1 and out["reason"] == "first-run"
    assert calls == [now]
    assert eb.load_last_slot("review", "review-agent") == now


@pytest.mark.asyncio
async def test_cycle_catches_up_after_downtime_and_writes_every_slot(sandbox, monkeypatch):
    _write_profile(sandbox, "review-agent", {"enabled": True, "catch_up_max": 3})
    monkeypatch.setenv("SHEPHERD_PROFILE", "review-agent")
    interval = _review_interval()
    start = datetime(2026, 9, 21, 0, 0, 0)
    eb.record_slot("review", "review-agent", start, status="ok")

    calls: list = []
    out = await eb.run_body_cycle(
        "review", driver=await _stub_driver(calls),
        now=start + timedelta(seconds=interval * 5), emit=False)

    assert out["ran"] == 3 and out["dropped"] == 2 and out["missed"] == 4
    assert len(calls) == 3
    assert eb.load_last_slot("review", "review-agent") == start + timedelta(
        seconds=interval * 5)


@pytest.mark.asyncio
async def test_driver_failure_is_recorded_not_swallowed(sandbox, monkeypatch):
    _write_profile(sandbox, "review-agent", {"enabled": True})
    monkeypatch.setenv("SHEPHERD_PROFILE", "review-agent")

    async def boom(ctx):
        raise RuntimeError("driver exploded")

    out = await eb.run_body_cycle("review", driver=boom, emit=False)
    assert out["status"] == "ok" and out["ran"] == 1
    assert out["results"][0]["status"] == "error"
    assert "driver exploded" in out["results"][0]["reason"]
    rows = eb.load_slots("review", "review-agent")
    assert rows and rows[0]["status"] == "error", "失败也落库 —— 不静默"


@pytest.mark.asyncio
async def test_missing_persona_stops_the_run(sandbox, monkeypatch):
    _write_profile(sandbox, "review-agent", {"enabled": True})
    monkeypatch.setenv("SHEPHERD_PROFILE", "review-agent")
    cfg = eb.resolve_body("review", config={"deployment": {"execution_bodies": {
        "review": {"enabled": True, "profile": "review-agent", "soul": "ghost"}}}})

    async def driver(ctx):  # pragma: no cover - 不该被调到
        raise AssertionError("无人格时不得调用驱动器")

    out = await eb.run_slot(cfg, datetime(2026, 9, 22, 9, 0, 0), driver=driver)
    assert out["status"] == "error" and "PersonaUnavailable" in out["reason"]


@pytest.mark.asyncio
async def test_loop_once_exits_and_stops_when_disabled(sandbox, monkeypatch):
    _write_profile(sandbox, "review-agent", {"enabled": True})
    monkeypatch.setenv("SHEPHERD_PROFILE", "review-agent")

    async def driver(ctx):
        return {"status": "ok", "driver": "stub"}

    out = await eb.run_body_loop("review", driver=driver, once=True)
    assert out["status"] == "ok" and out["cycles"] == 1

    disabled = await eb.run_body_loop("review", config={}, once=True)
    assert disabled["status"] == "disabled" and disabled["cycles"] == 0


@pytest.mark.asyncio
async def test_cycle_hands_the_loop_an_exact_due_moment(sandbox, monkeypatch):
    """循环必须拿到**精确**的到点时刻（``datetime``，不截断）。

    秒精度字符串会把「3.6 秒后」截成「3.0 秒后」，循环据此提前醒来 ⇒ 那一轮
    elapsed < 周期 ⇒ 判为 idle ⇒ 白空转一轮（实测 3.6s 周期下第二轮直接空转）。
    """
    _write_profile(sandbox, "review-agent", {"enabled": True, "interval_hours": 0.001})
    monkeypatch.setenv("SHEPHERD_PROFILE", "review-agent")

    async def driver(ctx):  # pragma: no cover - 槽位执行与本断言无关
        return {"status": "ok"}

    started = datetime(2026, 9, 22, 9, 0, 0, 300000)
    out = await eb.run_body_cycle("review", driver=driver, now=started, emit=False)
    due = out["next_due_at_dt"]
    assert isinstance(due, datetime)
    assert due - started == timedelta(seconds=3.6), "到点时刻不得被截断到整秒"
    assert due.microsecond == 900000
    # 日志用的字符串版只到秒 —— 循环**不得**用它算睡眠（只留给人看）
    assert out["next_due_at"] == "2026-09-22 09:00:03"


@pytest.mark.asyncio
async def test_loop_does_not_waste_a_cycle_on_sub_second_grid_drift(sandbox, monkeypatch):
    """下一槽位必须**精确**交给循环 —— 秒精度往返会让它提前醒来、白空转一轮。

    反证：把 ``run_body_cycle`` 返回值里的 ``next_due_at_dt`` 去掉（只留字符串版），
    第二轮就会判为 idle（``ran=0``）—— 本断言正是为那个缺陷写的。
    """
    _write_profile(sandbox, "review-agent", {"enabled": True, "interval_hours": 0.001})
    monkeypatch.setenv("SHEPHERD_PROFILE", "review-agent")
    clock = [datetime(2026, 9, 22, 9, 0, 0, 300000)]   # 带微秒的半秒偏移

    async def fake_sleep(seconds):
        clock[0] = clock[0] + timedelta(seconds=seconds)

    async def driver(ctx):
        return {"status": "ok", "driver": "stub"}

    out = await eb.run_body_loop(
        "review", driver=driver, max_cycles=3, block_seconds=1.0,
        now_fn=lambda: clock[0], sleep=fake_sleep)

    assert out["cycles"] == 3
    assert [r["ran"] for r in out["runs"]] == [1, 1, 1], [r["reason"] for r in out["runs"]]
    assert [r["reason"] for r in out["runs"]] == ["first-run", "on-time", "on-time"]


# ── ③ CLI：独立进程入口 ──────────────────────────────────────


def test_cli_list_and_show_and_plan(sandbox, monkeypatch, capsys):
    _write_profile(sandbox, "review-agent", {"enabled": True}, model="m-review")
    monkeypatch.setenv("SHEPHERD_PROFILE", "review-agent")

    assert eb.main(["list", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {r["name"] for r in rows} == {"imprint", "review"}
    assert [r["enabled"] for r in rows if r["name"] == "review"] == [True]

    assert eb.main(["show", "review", "--print-soul"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["config"]["enabled"] is True
    assert payload["persona"]["sha"] and "复盘者" in payload["persona"]["text"]
    assert payload["identity"]["model"] == "m-review"

    assert eb.main(["plan", "review", "--now", "2026-09-22 09:00:00"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["reason"] == "first-run" and len(plan["slots"]) == 1


def test_cli_run_exit_codes(sandbox, monkeypatch):
    # 配置读不到（profile 不存在）⇒ 明确报错，不是 traceback
    assert eb.main(["run", "review", "--once", "--config-profile", "absent"]) == 2
    # 执行体没开 ⇒ 3（可开关：关着的时候进程立刻退出，不空转）
    _write_profile(sandbox, "steward", None)
    assert eb.main(["run", "review", "--once", "--config-profile", "steward"]) == 3


def test_cli_unknown_body_is_rejected():
    with pytest.raises(SystemExit):
        eb.main(["show", "nope"])


def test_module_is_runnable_as_a_standalone_process(sandbox, monkeypatch):
    """``python -m shepherd.process.execution_body list`` —— 独立进程入口可用。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src") + os.pathsep + env.get("PYTHONPATH", "")
    done = subprocess.run(
        [sys.executable, "-m", "shepherd.process.execution_body", "list"],
        capture_output=True, text=True, env=env, timeout=90)
    assert done.returncode == 0, done.stderr
    assert "imprint" in done.stdout and "review" in done.stdout


# ── ⑤ 不回归 · Decoupling without touching existing flows ────


@pytest.mark.asyncio
async def test_learning_loop_self_check_is_off_by_default(sandbox, monkeypatch, caplog):
    """缺省（没有 execution_bodies 配置）⇒ 既有复盘循环照旧往下走。"""
    _write_profile(sandbox, "steward", None)
    monkeypatch.setenv("SHEPHERD_PROFILE", "steward")
    from shepherd.gateway import learning_task

    with caplog.at_level("INFO", logger="shepherd.gateway.learning_task"):
        await learning_task.run_learning_loop(object(), "chat", backend=None)
    assert "no backend, skipping" in caplog.text
    assert "adopted" not in caplog.text


@pytest.mark.asyncio
async def test_learning_loop_steps_aside_when_review_is_adopted(sandbox, monkeypatch, caplog):
    """复盘已交独立执行体 ⇒ 网关内这一侧**不跑**（不留「顺手做」的路径）。"""
    _write_profile(sandbox, "steward", {"enabled": True})
    monkeypatch.setenv("SHEPHERD_PROFILE", "steward")
    from shepherd.gateway import learning_task

    with caplog.at_level("INFO", logger="shepherd.gateway.learning_task"):
        await learning_task.run_learning_loop(object(), "chat", backend=None)
    assert "adopted by an independent execution body" in caplog.text
    assert "no backend, skipping" not in caplog.text, "先于既有分支返回"


def test_nothing_imports_the_bodies_by_default_so_removal_is_safe():
    """可摘除：既有代码里只有**自查**引用本模块 —— 每移交一个职责**一处**。

    契约变更（卡片：启用独立执行体）：从「一处」变为**两处**，因为两个职责各自
    有一侧要自查让路 —— 复盘在 ``gateway/learning_task.py``、刻印在
    ``gateway/core.py``（``_imprint_handed_over``）。两处都是**缺省关闭**的
    自查（未配 ⇒ ``False`` ⇒ 既有路径逐字不变），因此「摘除本模块」依旧是
    删掉这两个自查，不改动任何业务路径。
    """
    expected = ["core.py", "learning_task.py"]
    hits: list[str] = []
    for path in (REPO / "src" / "shepherd").rglob("*.py"):
        if path.name in ("execution_body.py", "__init__.py"):
            continue
        if "__pycache__" in path.parts:
            continue
        if "execution_body" in path.read_text(encoding="utf-8"):
            hits.append(path.name)
    assert sorted(hits) == expected, hits


def test_process_package_exposes_the_module():
    import shepherd.process as process

    assert "execution_body" in process.__all__
    assert process.execution_body.BODY_NAMES == eb.BODY_NAMES
