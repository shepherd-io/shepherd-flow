"""独立执行体的部署接线与实测验收 · Deployment wiring & acceptance for execution bodies.

卡片：启用独立执行体（刻印者 / 复盘者从「已实现未启用」到「真正在跑 ＋ 漏跑可补」）。
设计依据：``docs/design/learning-loop.md`` §6.3、``docs/design/scheduling.md`` §1.3（载体轴）。

五道验收（缺一不可）：

  ① 首次启动即跑一轮（不空等一个周期）
  ② 网格锚定：下一槽位 = 上槽位 ＋ 周期（不是 ``now`` ＋ 周期）
  ③ 漏跑补执行：停机若干周期后重启 ⇒ ``catch-up``、补跑数在上限内、被放弃数写入 ``dropped``
  ④ 网关侧同一职责**没有**并行运行（复盘 / 刻印 两侧自查）
  ⑤ 留痕：每个槽位跑完（含失败、跳过、补跑）落一次可查记录 ＋ 一行人类可读日志

判据不是「函数存在」而是**真进程 / 真落库 / 真日志**：能起独立进程的用例一律起
子进程（``python -m shepherd.process.execution_body``），读回它**真的**写下的槽位 ——
自报不算数。整套用例跑在隔离实例上（``SHEPHERD_HOME`` ＋ ``SHEPHERD_RUNTIME_DB_PATH``
都指向 tmp），绝不碰生产库、绝不打真接口（模型 base_url 指向关闭的本地端口）。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import pytest

from shepherd.process import execution_body as eb

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
BODY_AGENT = "body-agent"

#: 排班日志里那一段（四个计数就落在这里，人类可读 —— 验收 ⑤）
SCHEDULE_RE = re.compile(
    r"reason=(?P<reason>\S+) due=(?P<due>\d+) slots=(?P<slots>\d+) "
    r"missed=(?P<missed>\d+) dropped=(?P<dropped>\d+)"
)


def _ts(dt: datetime) -> str:
    """槽位时间戳口径（``execution_body`` 落库用的是同一格式）。"""
    return dt.strftime("%Y-%m-%d %H:%M:%S")


class _Instance:
    """隔离实例：一个 SHEPHERD_HOME ＋ 一个运行时库（排班槽位表就在这里）。"""

    def __init__(self, home: Path, runtime_db: Path):
        self.home = home
        self.runtime_db = runtime_db

    @property
    def env(self) -> dict:
        env = dict(os.environ)
        env["SHEPHERD_HOME"] = str(self.home)
        env["SHEPHERD_RUNTIME_DB_PATH"] = str(self.runtime_db)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        env.pop("SHEPHERD_PROFILE", None)
        return env

    def write_profile(
        self,
        *,
        name: str,
        enabled: Optional[bool],
        interval_hours: float = 6.0,
        catch_up_max: int = 3,
        profile_id: str = BODY_AGENT,
    ) -> Path:
        """造一个归属 profile（配置 ＋ 凭据）。

        ``toolsets: []`` 与「base_url 指向关闭的本地端口」都只影响**沙箱**：
        本轮真的会去跑驱动器的模型调用，但不出网、不打真接口、不碰生产数据。
        ``enabled=None`` ⇒ **不写** ``deployment.execution_bodies`` 段（缺省关闭形态）。
        """
        pdir = self.home / "profiles" / profile_id
        pdir.mkdir(parents=True, exist_ok=True)
        lines = [
            "profile:",
            f"  id: {profile_id}",
            "model:",
            "  default: body-test-model",
            "  provider: deepseek",
            "  base_url: http://127.0.0.1:9/v1",
            "capabilities:",
            "  toolsets: []",
        ]
        if enabled is not None:
            lines += [
                "deployment:",
                "  execution_bodies:",
                f"    {name}:",
                f"      enabled: {json.dumps(bool(enabled))}",
                f"      interval_hours: {interval_hours}",
                f"      catch_up_max: {catch_up_max}",
                f"      profile: {profile_id}",
            ]
        (pdir / "profile.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
        # 凭据只给一个占位值：沙箱不打真接口，键名凭拼接写出（避免被脱敏层改写）
        (pdir / "profile.env").write_text(
            "SHEPHERD_API_" + "KEY=" + "stub" + "\n", encoding="utf-8"
        )
        return pdir

    def cli(self, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
        """起**独立进程**跑执行体 CLI（``python -m shepherd.process.execution_body``）。"""
        return subprocess.run(
            [sys.executable, "-m", "shepherd.process.execution_body", *args],
            capture_output=True, text=True, env=self.env, cwd=str(REPO), timeout=timeout,
        )

    def run_args(self, name: str, *extra: str, profile_id: str = BODY_AGENT) -> tuple:
        return (name, *extra, "--profile", profile_id, "--config-profile", profile_id)


@pytest.fixture
def instance(tmp_path, monkeypatch) -> _Instance:
    home = tmp_path / "shepherd-home"
    home.mkdir()
    runtime_db = tmp_path / "runtime.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime_db))
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    return _Instance(home, runtime_db)


# ── ① 首次启动即跑一轮 · First start runs a slot immediately ─────────────


def test_first_start_runs_a_slot_immediately_and_leaves_a_trace(instance):
    """真进程：起一次 ⇒ 立刻跑一轮（不是空等一个周期），并留下可查记录 ＋ 一行日志。"""
    name = "review"
    instance.write_profile(name=name, enabled=True)

    before = json.loads(instance.cli("plan", *instance.run_args(name)).stdout)
    assert before["reason"] == eb.REASON_FIRST_RUN
    assert len(before["slots"]) == 1, "首次启动必须**立即**给出一个待跑槽位"

    done = instance.cli("run", *instance.run_args(name, "--once"))
    assert done.returncode == 0, done.stderr
    assert "独立进程启动 · standalone process started" in done.stdout, done.stdout
    assert "reason=first-run" in done.stdout, done.stdout

    rows = eb.load_slots(name, BODY_AGENT, limit=5)
    assert len(rows) == 1, rows
    assert rows[0]["ran_at"], "每个槽位跑完必须落一次可查记录（ran_at 不许空）"
    assert rows[0]["status"], "成功 / 失败都要有状态（失败也落库，不静默）"


# ── ② 网格锚定 · Grid anchoring ─────────────────────────────────────────


def test_next_slot_is_anchored_to_the_grid_not_to_now(instance):
    """晚起 17 分钟 ⇒ 下一槽位仍锚在上槽位 ＋ 周期上（不是 now ＋ 周期）。"""
    name = "review"
    instance.write_profile(name=name, enabled=True)
    last = datetime(2026, 9, 22, 0, 0, 0)
    eb.record_slot(name, BODY_AGENT, last, status="ok")

    now = last + timedelta(hours=6, minutes=17)
    out = json.loads(
        instance.cli("plan", *instance.run_args(name), "--now", _ts(now)).stdout
    )
    assert out["reason"] == "on-time"
    assert out["slots"] == [_ts(last + timedelta(hours=6))]
    assert out["next_due_at"] == _ts(last + timedelta(hours=12)), (
        "锚在网格上：晚起的 17 分钟不会永久顺延（节律不漂）"
    )
    assert out["next_due_at"] != _ts(now + timedelta(hours=6))


# ── ③ 漏跑补执行 · Catch-up after downtime ─────────────────────────────


def test_a_long_downtime_is_caught_up_within_the_cap_inside_the_plan(instance):
    """停机 5 个周期 ⇒ ``catch-up``、补跑数在上限内、被放弃数写进 ``dropped``。"""
    name = "review"
    instance.write_profile(name=name, enabled=True, interval_hours=6.0, catch_up_max=3)
    last = datetime(2026, 9, 21, 0, 0, 0)
    eb.record_slot(name, BODY_AGENT, last, status="ok")

    out = json.loads(
        instance.cli(
            "plan", *instance.run_args(name), "--now", _ts(last + timedelta(hours=30))
        ).stdout
    )
    assert out["reason"] == eb.REASON_CATCH_UP
    assert out["due"] == 5 and out["missed"] == 4
    assert len(out["slots"]) == 3, "补跑有上限"
    assert out["dropped"] == 2, "被放弃的槽位必须留痕（不是没发生）"
    assert out["slots"] == [
        _ts(last + timedelta(hours=18)),
        _ts(last + timedelta(hours=24)),
        _ts(last + timedelta(hours=30)),
    ], "保留**最近**的槽位（旧的复盘早被新的覆盖）"
    assert out["next_due_at"] == _ts(last + timedelta(hours=36))


@pytest.mark.asyncio
async def test_caught_up_slots_are_each_recorded(instance):
    """补跑的**每一个**槽位各落一行（不是「补了一轮」只记一行）。"""
    name = "review"
    instance.write_profile(name=name, enabled=True, catch_up_max=3)
    last = datetime(2026, 9, 21, 0, 0, 0)
    eb.record_slot(name, BODY_AGENT, last, status="ok")

    ran: list[datetime] = []

    async def driver(ctx):
        ran.append(ctx.slot_at)
        return {"status": "ok", "driver": "stub"}

    out = await eb.run_body_cycle(
        name, profile=BODY_AGENT, driver=driver,
        now=last + timedelta(hours=30), emit=False,
    )
    assert out["reason"] == eb.REASON_CATCH_UP
    assert out["ran"] == 3 and out["dropped"] == 2
    assert ran == [last + timedelta(hours=h) for h in (18, 24, 30)]

    rows = eb.load_slots(name, BODY_AGENT, limit=10)
    assert len(rows) == 4, "1 个种子槽位 ＋ 3 个补跑槽位，每个一行"
    assert {r["slot_at"] for r in rows} == {
        _ts(last + timedelta(hours=h)) for h in (0, 18, 24, 30)
    }


def test_stopping_the_body_for_several_cycles_and_restarting_catches_up(instance):
    """**真停真起**：杀掉执行体若干周期后重启 ⇒ 重启那一轮是 ``catch-up``。

    这是「漏跑可补」的现场版 —— 进程内线程做不到的那件事（线程随宿主一起死，
    没人知道刚才那几轮没跑）。周期压到 1.8s，让「停机若干周期」在测试尺度上
    真实发生；除此之外用的是**生产同一套代码路径**（真进程 ＋ 真槽位库）。
    """
    name = "review"
    instance.write_profile(
        name=name, enabled=True, interval_hours=0.0005, catch_up_max=2,   # 1.8s / 上限 2
    )

    proc = subprocess.Popen(
        [sys.executable, "-m", "shepherd.process.execution_body",
         "run", *instance.run_args(name)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=instance.env, cwd=str(REPO),
    )
    try:
        deadline = time.time() + 60
        while time.time() < deadline and not eb.load_slots(name, BODY_AGENT, limit=1):
            time.sleep(0.5)
        assert eb.load_slots(name, BODY_AGENT, limit=1), "起来后必须立刻跑第一轮"
    finally:
        proc.terminate()
        proc.wait(timeout=30)

    # 停机：≥ 2 个周期（1.8s × 2），让「欠的槽位」真实累积
    time.sleep(4.5)
    rows_before = len(eb.load_slots(name, BODY_AGENT, limit=50))

    done = instance.cli("run", *instance.run_args(name, "--once"))
    assert done.returncode == 0, done.stderr
    match = SCHEDULE_RE.search(done.stdout)
    assert match, f"排班日志缺失（验收 ⑤）：{done.stdout}"

    plan = {k: int(v) for k, v in match.groupdict().items() if k != "reason"}
    assert match.group("reason") == "catch-up", done.stdout
    assert plan["due"] >= 2, done.stdout
    assert plan["slots"] == min(plan["due"], 2), "补跑数在上限（catch_up_max=2）之内"
    assert plan["due"] == plan["dropped"] + plan["slots"], (
        "被放弃的槽位要数得出来：due = dropped + slots"
    )

    rows_after = eb.load_slots(name, BODY_AGENT, limit=50)
    assert len(rows_after) == rows_before + plan["slots"], (
        "补跑的每个槽位都要落一行（不是只落「补了一轮」）"
    )
    for row in rows_after[: plan["slots"]]:
        assert row["ran_at"] and row["status"]


# ── ⑤ 留痕 · Failure is a record, not silence ───────────────────────────


@pytest.mark.asyncio
async def test_failure_and_disabled_are_both_traced(instance, capsys):
    """失败落库 ＋ 一行人类可读日志；关着的执行体**一行状态都不写**。"""
    name = "review"
    instance.write_profile(name=name, enabled=True)

    async def boom(ctx):
        raise RuntimeError("driver exploded")

    out = await eb.run_body_cycle(name, profile=BODY_AGENT, driver=boom, emit=True)
    assert out["ran"] == 1 and out["results"][0]["status"] == "error"
    rows = eb.load_slots(name, BODY_AGENT, limit=5)
    assert rows[0]["status"] == "error", "失败也落库 —— 不静默"
    assert "driver exploded" in json.dumps(rows[0]["detail"], ensure_ascii=False)
    printed = capsys.readouterr().out
    assert "reason=first-run" in printed and "due=" in printed, printed

    # 关着的执行体：不启动、不写状态、明确说没开
    disabled = await eb.run_body_cycle("imprint", config={}, emit=False)
    assert disabled["status"] == "disabled" and disabled["ran"] == 0
    assert eb.load_slots("imprint", "") == [], "关着的执行体不写任何状态"


# ── ④ 网关侧不并行 · The gateway steps aside (both duties) ───────────────


@pytest.mark.asyncio
async def test_gateway_review_loop_steps_aside_when_the_duty_is_handed_over(
    instance, monkeypatch, caplog
):
    """复盘已交独立执行体 ⇒ 网关内那一侧**不跑**；未交 ⇒ 既有路径照旧。

    两面都断言（对偶）：只证「移交后不跑」不够 —— 还要证「没移交时照跑」，
    否则自查写成恒真也能过。
    """
    name = "review"
    instance.write_profile(name=name, enabled=True, profile_id="gw-on")
    instance.write_profile(name=name, enabled=None, profile_id="gw-off")

    from shepherd.gateway import learning_task

    monkeypatch.setenv("SHEPHERD_PROFILE", "gw-off")
    with caplog.at_level("INFO", logger="shepherd.gateway.learning_task"):
        await learning_task.run_learning_loop(object(), "chat", backend=None)
    assert "no backend, skipping" in caplog.text
    assert "adopted" not in caplog.text

    caplog.clear()
    monkeypatch.setenv("SHEPHERD_PROFILE", "gw-on")
    with caplog.at_level("INFO", logger="shepherd.gateway.learning_task"):
        await learning_task.run_learning_loop(object(), "chat", backend=None)
    assert "adopted by an independent execution body" in caplog.text
    assert "no backend, skipping" not in caplog.text, "先于既有分支返回"


# ── ⑥ 部署单元本身 · The deployment unit itself ──────────────────────────
#
# 这一节是**静态**检查（不依赖 systemd 是否在场），因为踩过的坑正是静态的：
# `ExecStart=${SHEPHERD_BODY_PYTHON} -m ...` 把解释器放进了**第一个参数**，
# 而 systemd.service(5) 明确「the first argument (i.e. the program to execute)
# may not be a variable」—— `systemd-analyze verify` 报
# 「Command ${SHEPHERD_BODY_PYTHON} is not executable」。那份单元**从来起不来**，
# 而它不会在任何行为测试里露头（行为测试直接跑 python -m）。故在此立桩。

UNIT = REPO / "deploy" / "systemd" / "shepherd-body@.service"
LAUNCHER = REPO / "deploy" / "systemd" / "shepherd-body-launch"


def _exec_start_argv() -> list[str]:
    text = UNIT.read_text(encoding="utf-8")
    lines = [
        ln.strip() for ln in text.splitlines()
        if ln.strip().startswith("ExecStart=")
    ]
    assert len(lines) == 1, f"单元里应恰好一条 ExecStart：{lines}"
    return lines[0][len("ExecStart="):].split()


def test_exec_start_program_is_a_literal_path_not_a_variable():
    """第一个参数（要执行的程序）不能是变量 —— 这是 systemd 的硬规则。"""
    argv = _exec_start_argv()
    program = argv[0]
    assert "$" not in program, (
        "ExecStart 的程序位不能是变量（systemd.service(5)）："
        f"{program!r}。解释器解析要放进启动器脚本里。"
    )
    assert program.endswith("/shepherd-body-launch"), argv


def test_the_launcher_exists_executable_and_forwards_the_cli_arguments():
    """启动器必须在仓库里、可执行，并把 `run <body>` 原样转发下去。"""
    assert LAUNCHER.is_file(), f"缺启动器：{LAUNCHER}"
    assert os.access(LAUNCHER, os.X_OK), f"启动器不可执行：{LAUNCHER}"
    text = LAUNCHER.read_text(encoding="utf-8")
    assert "-m shepherd.process.execution_body" in text
    assert 'exec "$PY"' in text, "启动器必须以 exec 收尾（不额外留一层壳进程）"

    argv = _exec_start_argv()
    assert argv[1:] == ["run", "%i"], (
        "执行体名走 %i：一个单元服务两个执行体，名字与框架 SOUL / 配置键同名"
    )


def test_permanent_config_errors_do_not_become_a_restart_loop():
    """退出码 2 / 3（永久性配置问题）不得进退避重启环 —— 「开关没打开」尤其。"""
    text = UNIT.read_text(encoding="utf-8")
    assert "Restart=always" in text, "长活 + 到点即续：正常态必须自愈重启"
    expanded = {ln.split("=")[1].strip() for ln in text.splitlines()
                if ln.strip().startswith("RestartPreventExitStatus=")}
    assert expanded == {"2 3"}, (
        "RestartPreventExitStatus 必须拦住 2（环境问题）与 3（执行体没开）："
        f"实测得到的 {expanded!r}会让「开关没打开」变成每 30s 一次的退避重启。"
    )


# ── ⑦ 两处 DDL 不许漂移 · The two DDLs must not drift ───────────────────
#
# 槽位表有两份 DDL：迁移 020（**新鲜安装与测试的权威 schema**）与
# `ensure_slot_schema`（**生产 runtime.db 的自愈**，与 cron/storage.py 同一模式）。
# 迁移文件的注释里写着「改一处要改两处」—— 写着不等于守得住：生产库的表由自愈
# 建出来，两列名对不上时**测试全绿而生产写入静默失败**。故在此逐列比对。


def _schema_of(conn, table: str) -> tuple:
    """(列, 索引名) —— 列含类型 / NOT NULL / 默认值 / 主键位，不给漂移留缝。"""
    cols = [
        (r[1], (r[2] or "").upper(), bool(r[3]), r[4], int(r[5]))
        for r in conn.execute(f"PRAGMA table_info({table})")
    ]
    idx = sorted(r[1] for r in conn.execute(f"PRAGMA index_list({table})"))
    return cols, idx


def test_migration_020_and_self_heal_agree_column_for_column(tmp_path):
    """迁移 020 与 ``ensure_slot_schema`` 必须逐列、逐索引一致。"""
    import sqlite3

    mig_db = tmp_path / "mig.db"
    conn = sqlite3.connect(mig_db)
    conn.executescript(
        (SRC / "shepherd" / "migrations" / "020_execution_body_slots.sql").read_text(
            encoding="utf-8"
        )
    )
    from_migration = _schema_of(conn, eb.SLOT_TABLE)
    conn.close()

    heal_db = tmp_path / "heal.db"
    conn = sqlite3.connect(heal_db)
    eb.ensure_slot_schema(conn)          # 生产 runtime.db 走的那条路
    from_self_heal = _schema_of(conn, eb.SLOT_TABLE)
    conn.close()

    assert from_migration[0] == from_self_heal[0], (
        "槽位表两处 DDL 漂移了（迁移 020 vs ensure_slot_schema）——\n"
        f"  迁移侧：{from_migration[0]}\n  自愈侧：{from_self_heal[0]}"
    )
    assert from_migration[1] == from_self_heal[1], (
        f"槽位表索引名漂移：{from_migration[1]} vs {from_self_heal[1]}"
    )


def test_plan_is_pure_so_the_cli_plan_writes_nothing(instance):
    """``plan`` 是纯函数语义：只看时钟，**一行槽位都不落**（落库只在真跑之后）。"""
    name = "review"
    instance.write_profile(name=name, enabled=True)
    before = eb.load_slots(name, BODY_AGENT, limit=10)

    out = instance.cli("plan", *instance.run_args(name))
    assert out.returncode == 0, out.stderr

    assert eb.load_slots(name, BODY_AGENT, limit=10) == before, (
        "`plan` 落了槽位 —— 「排班判据」与「真的跑了」就分不出来了，"
        "而补跑数（dropped / missed）正是靠这个区分算出来的"
    )
