"""复盘触发判据 — 定向测试（有新会话 ≥ 3 才复盘 / 最多 6h 一次 / 无会话不跑）.

覆盖同一张卡的三条：

① **触发判据**：`decide_review` 是纯函数，四个分支逐一覆盖 ——
   无新会话（`no-new-sessions`）/ 未达阈值（`below-threshold`）/
   距上次复盘不足一个周期（`throttled`）/ 命中（`triggered`）。
② **判据接的是持久化时钟**：节流用的「上次复盘时间」来自 DB，
   进程内时钟清空（模拟重启）后判定结果不变。
③ **不满足 ⇒ 不跑、不发**：循环里不构造复盘器、不发消息，但要**落库**
   （时钟前进 ⇒ 不会 `delay=0` 空转热循环），并留下按原因的跳过日志。

另覆盖「可摘除」：`new_session_threshold <= 0` ⇒ 关掉阈值层，回到
「有新会话就复盘」；非法值退回缺省 3（配置写错不会打断学习线程）。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta

import pytest
from unittest.mock import AsyncMock, MagicMock

from shepherd.gateway import learning_task as lt
from shepherd.learning import curator_reflector as cr
from shepherd.learning.curator_reflector import (
    ReflectionReport,
    SessionPattern,
    SkillEvaluation,
)

INTERVAL_HOURS = lt.LEARNING_INTERVAL_HOURS
INTERVAL_SECONDS = INTERVAL_HOURS * 3600
THRESHOLD = lt.NEW_SESSION_THRESHOLD


# ═══════════════════════════════════════════════════════
# Helpers / Fixtures
# ═══════════════════════════════════════════════════════

def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _make_runtime_db(path: str, *, curator_log_days_ago: int = 7) -> str:
    """最小 runtime.db：sessions / messages / cron_run_log（与生产同路径）。"""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id            TEXT PRIMARY KEY,
            profile_id    TEXT,
            created_at    TEXT,
            message_count INTEGER DEFAULT 0
        );
        CREATE TABLE messages (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id  TEXT,
            role        TEXT,
            content     TEXT,
            turn_number INTEGER,
            created_at  TEXT DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE cron_run_log (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id       TEXT,
            status       TEXT,
            started_at   TEXT,
            completed_at TEXT
        );
        """
    )
    if curator_log_days_ago is not None:
        conn.execute(
            "INSERT INTO cron_run_log(job_id, status, started_at, completed_at) "
            "VALUES ('sys-curator', 'ok', ?, ?)",
            (
                _fmt(datetime.now() - timedelta(days=curator_log_days_ago)),
                _fmt(datetime.now() - timedelta(days=curator_log_days_ago)),
            ),
        )
    conn.commit()
    conn.close()
    return path


def _add_sessions(path: str, count: int, *, prefix: str = "s") -> None:
    """造 count 个新会话（窗口起点取自 cron_run_log，与生产同路径）。"""
    conn = sqlite3.connect(path)
    for i in range(count):
        conn.execute(
            "INSERT INTO sessions(id, profile_id, created_at) VALUES (?, ?, ?)",
            (f"{prefix}-{i}", "agent-a", _fmt(datetime.now())),
        )
    conn.commit()
    conn.close()


def _seed_tick(path: str, profile_id: str, when: datetime) -> None:
    """直接写一条时钟记录（模拟「上一轮」留下的痕迹），表形态与迁移同构。"""
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS learning_events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type    TEXT NOT NULL,
            profile_id    TEXT,
            summary_json  TEXT,
            created_at    TEXT DEFAULT (datetime('now', 'localtime'))
        )"""
    )
    conn.execute(
        "INSERT INTO learning_events(event_type, profile_id, summary_json, created_at) "
        "VALUES (?, ?, '', ?)",
        (lt.REVIEW_CLOCK_EVENT, profile_id, _fmt(when)),
    )
    conn.commit()
    conn.close()


@pytest.fixture
def runtime_db(tmp_path, monkeypatch):
    """把时钟指向独立 runtime.db，并清空进程内兜底时钟。"""
    path = _make_runtime_db(str(tmp_path / "runtime.db"))
    monkeypatch.setattr(lt, "RUNTIME_DB_PATH", path)
    lt._LAST_TICK_IN_PROCESS.clear()
    yield path
    lt._LAST_TICK_IN_PROCESS.clear()


@pytest.fixture
def spy_curator(monkeypatch):
    """替换 CuratorReflector：记录构造/调用次数（用来证明「没跑」）+ 可换报告。"""
    calls = {"constructed": 0, "reflected": 0}
    holder: dict[str, ReflectionReport] = {
        "report": ReflectionReport(profile_id="agent-a")
    }

    class _SpyCurator:
        def __init__(self, **kwargs):
            calls["constructed"] += 1

        async def reflect(self, **kwargs):
            calls["reflected"] += 1
            return holder["report"]

    monkeypatch.setattr(cr, "CuratorReflector", _SpyCurator)
    return {"calls": calls, "report": holder}


@pytest.fixture
def fake_backend():
    """无 get_recent ⇒ SkillAutoCreator 跳过（与生产 ImprintBackend 同态）。"""
    return MagicMock(spec=[])


@pytest.fixture
def log_lines():
    """直接挂 handler 到模块 logger —— 不依赖 caplog / propagate 配置。"""
    records: list[str] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = _Collect()
    handler.setLevel(logging.INFO)
    target = logging.getLogger("shepherd.gateway.learning_task")
    previous_level = target.level
    target.setLevel(logging.INFO)
    target.addHandler(handler)
    yield records
    target.removeHandler(handler)
    target.setLevel(previous_level)


async def _drive_one_cycle(adapter, backend, skills_dir, *, profile_id="agent-a",
                           threshold=THRESHOLD, timeout: float = 1.0) -> None:
    """跑到点、跑完一轮、取消循环。"""
    task = asyncio.create_task(
        lt.run_learning_loop(
            adapter=adapter,
            chat_id="oc_fake_chat",
            backend=backend,
            skills_dir=skills_dir,
            profile_id=profile_id,
            interval_hours=INTERVAL_HOURS,
            new_session_threshold=threshold,
        )
    )
    await asyncio.sleep(timeout)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _due_clock(runtime_db: str, profile_id: str = "agent-a") -> None:
    """时钟停在「刚过周期」的位置 ⇒ 节流一定已放行（只留阈值这一条判据）。"""
    _seed_tick(
        runtime_db, profile_id,
        datetime.now() - timedelta(hours=INTERVAL_HOURS, minutes=1),
    )


def _insight_report() -> ReflectionReport:
    return ReflectionReport(
        profile_id="agent-a",
        session_patterns=SessionPattern(total_sessions=3, avg_turns=2.0),
        skill_evaluations=[SkillEvaluation(skill_name="skill-a", recommendation="keep")],
        contradictions_detected=2,
    )


# ═══════════════════════════════════════════════════════
# ① 触发判据：纯函数四分支
# ═══════════════════════════════════════════════════════

class TestDecideReview:

    def test_no_new_sessions_never_runs(self):
        """无新会话 ⇒ 不跑（无论时钟/阈值如何）—— 沉默即无事。"""
        fresh = datetime.now()
        for last in (None, fresh - timedelta(minutes=1), fresh - timedelta(days=3)):
            decision = lt.decide_review(0, last, now=fresh)
            assert decision.should_run is False
            assert decision.reason == lt.TRIGGER_NO_SESSIONS
            assert decision.new_sessions == 0

    def test_threshold_met_triggers(self):
        """🔴 有新会话 ≥ 3 且已过周期 ⇒ 触发复盘。"""
        now = datetime.now()
        decision = lt.decide_review(
            3, now - timedelta(hours=INTERVAL_HOURS + 1), now=now
        )
        assert decision.should_run is True
        assert decision.reason == lt.TRIGGER_TRIGGERED
        assert decision.threshold == THRESHOLD
        assert decision.seconds_since_last_review == pytest.approx(
            INTERVAL_SECONDS + 3600, abs=5
        )

    def test_below_threshold_does_not_trigger(self):
        """1-2 条会话未达阈值 ⇒ 不跑（攒着，留给后面的轮次）。"""
        now = datetime.now()
        for count in (1, 2):
            decision = lt.decide_review(
                count, now - timedelta(hours=INTERVAL_HOURS + 1), now=now
            )
            assert decision.should_run is False
            assert decision.reason == lt.TRIGGER_BELOW_THRESHOLD
            assert decision.new_sessions == count

    def test_threshold_is_configurable(self):
        """阈值可调：调到 5 ⇒ 4 条也算未达。"""
        now = datetime.now()
        last = now - timedelta(hours=INTERVAL_HOURS + 1)
        assert lt.decide_review(4, last, threshold=5, now=now).should_run is False
        assert lt.decide_review(5, last, threshold=5, now=now).should_run is True

    def test_within_interval_is_throttled(self):
        """🔴 距上次复盘不足一个周期 ⇒ 不跑（最多 6h 一次）。"""
        now = datetime.now()
        decision = lt.decide_review(
            9, now - timedelta(hours=INTERVAL_HOURS - 1), now=now
        )
        assert decision.should_run is False
        assert decision.reason == lt.TRIGGER_THROTTLED
        assert decision.new_sessions == 9  # 判定不丢信息，日志里能看到攒了多少

    def test_never_reviewed_is_not_throttled(self):
        """从未复盘过 ⇒ 不命中节流（首次运行的节流由外层睡眠保证）。"""
        decision = lt.decide_review(THRESHOLD, None)
        assert decision.should_run is True
        assert decision.seconds_since_last_review is None

    def test_threshold_layer_can_be_switched_off(self):
        """可摘除：阈值为 0 / 负数 ⇒ 回到旧行为（有新会话即可复盘）。"""
        now = datetime.now()
        last = now - timedelta(hours=INTERVAL_HOURS + 1)
        for disabled in (0, -1):
            decision = lt.decide_review(1, last, threshold=disabled, now=now)
            assert decision.should_run is True, disabled
            assert decision.threshold == 0
        # 关掉阈值层**不代表**其余判据失效：无会话照样不跑、周期内照样节流
        assert lt.decide_review(0, last, threshold=0, now=now).should_run is False
        assert lt.decide_review(
            5, now - timedelta(minutes=1), threshold=0, now=now
        ).reason == lt.TRIGGER_THROTTLED

    def test_missing_threshold_keeps_the_default(self):
        """配置里**没写**这个键（None）⇒ 用缺省阈值 —— 与「关掉」区分开。"""
        now = datetime.now()
        last = now - timedelta(hours=INTERVAL_HOURS + 1)
        decision = lt.decide_review(1, last, threshold=None, now=now)
        assert decision.should_run is False
        assert decision.reason == lt.TRIGGER_BELOW_THRESHOLD
        assert decision.threshold == THRESHOLD

    def test_invalid_threshold_falls_back_to_default(self):
        """配置写错 ⇒ 退回缺省阈值，不抛异常（不能打断学习线程）。"""
        now = datetime.now()
        last = now - timedelta(hours=INTERVAL_HOURS + 1)
        assert lt._normalize_threshold("not-a-number") == THRESHOLD
        assert lt._normalize_threshold(3.9) == 3
        assert lt.decide_review(3, last, threshold="junk", now=now).should_run is True

    def test_reason_codes_are_distinct(self):
        """四种原因值互不相同 —— 日志/告警按原因分流的前提。"""
        reasons = {
            lt.TRIGGER_TRIGGERED,
            lt.TRIGGER_NO_SESSIONS,
            lt.TRIGGER_BELOW_THRESHOLD,
            lt.TRIGGER_THROTTLED,
        }
        assert len(reasons) == 4


class TestDecisionUsesPersistedClock:

    def test_should_review_now_reads_the_db_clock(self, runtime_db):
        """判据接的是 DB 里的时钟：刚复盘过 ⇒ 节流；隔了一个周期 ⇒ 放行。"""
        _seed_tick(runtime_db, "agent-a", datetime.now() - timedelta(minutes=1))
        assert lt.should_review_now("agent-a", 5).reason == lt.TRIGGER_THROTTLED

        _seed_tick(
            runtime_db, "agent-b",
            datetime.now() - timedelta(hours=INTERVAL_HOURS + 1),
        )
        assert lt.should_review_now("agent-b", 5).should_run is True

    def test_clock_survives_process_restart(self, runtime_db):
        """🔴 模拟重启（清空进程内时钟）后判定结果不变 —— 节流不会被重启绕过。"""
        _seed_tick(runtime_db, "agent-a", datetime.now() - timedelta(minutes=5))
        assert lt.should_review_now("agent-a", 5).reason == lt.TRIGGER_THROTTLED

        lt._LAST_TICK_IN_PROCESS.clear()  # 重启
        assert lt.should_review_now("agent-a", 5).reason == lt.TRIGGER_THROTTLED


# ═══════════════════════════════════════════════════════
# ② 循环集成：满足 ⇒ 跑；不满足 ⇒ 不跑不发（但时钟前进）
# ═══════════════════════════════════════════════════════

class TestTriggerInLoop:

    async def test_enough_new_sessions_runs_the_review(
        self, runtime_db, spy_curator, fake_backend, tmp_path
    ):
        """🔴 满足条件 ⇒ 触发：复盘器真的跑了，有见解就发出去。"""
        _due_clock(runtime_db)
        _add_sessions(runtime_db, 3, prefix="s-enough")
        spy_curator["report"]["report"] = _insight_report()
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        before = lt.load_last_review_at("agent-a")
        await _drive_one_cycle(adapter, fake_backend, str(tmp_path))
        after = lt.load_last_review_at("agent-a")

        assert spy_curator["calls"]["reflected"] == 1
        assert adapter.send_message.await_count == 1
        assert before is not None and after is not None and after > before

    async def test_below_threshold_skips_without_running_or_sending(
        self, runtime_db, spy_curator, fake_backend, tmp_path, log_lines
    ):
        """🔴 只有 2 条新会话 ⇒ 不跑、不发；但时钟前进（否则会空转热循环）。"""
        _due_clock(runtime_db)
        _add_sessions(runtime_db, 2, prefix="s-thin")
        spy_curator["report"]["report"] = _insight_report()  # 就算有见解也不该跑到
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        before = lt.load_last_review_at("agent-a")
        await _drive_one_cycle(adapter, fake_backend, str(tmp_path))
        after = lt.load_last_review_at("agent-a")

        assert spy_curator["calls"]["constructed"] == 0
        assert spy_curator["calls"]["reflected"] == 0
        assert adapter.send_message.await_count == 0
        assert before is not None and after is not None and after > before
        assert any(
            "review skipped" in line
            and lt.TRIGGER_BELOW_THRESHOLD in line
            and "new_sessions=2" in line
            for line in log_lines
        ), log_lines

    async def test_no_new_sessions_skips_with_log(
        self, runtime_db, spy_curator, fake_backend, tmp_path, log_lines
    ):
        """无新会话 ⇒ 不跑、不发，日志留下「no new sessions」。"""
        _due_clock(runtime_db)
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, fake_backend, str(tmp_path))

        assert spy_curator["calls"]["reflected"] == 0
        assert adapter.send_message.await_count == 0
        assert any("no new sessions" in line for line in log_lines), log_lines

    async def test_threshold_switched_off_restores_old_behaviour(
        self, runtime_db, spy_curator, fake_backend, tmp_path
    ):
        """🔴 可摘除：阈值层关掉（0）⇒ 1 条新会话也复盘（回到旧行为）。"""
        _due_clock(runtime_db)
        _add_sessions(runtime_db, 1, prefix="s-one")
        spy_curator["report"]["report"] = _insight_report()
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, fake_backend, str(tmp_path), threshold=0)

        assert spy_curator["calls"]["reflected"] == 1
        assert adapter.send_message.await_count == 1

    async def test_stats_only_still_not_sent(
        self, runtime_db, spy_curator, fake_backend, tmp_path, log_lines
    ):
        """触发判据放行 ≠ 一定发：只有统计行（无见解）时仍静默跳过。"""
        _due_clock(runtime_db)
        _add_sessions(runtime_db, 3, prefix="s-stats")
        spy_curator["report"]["report"] = ReflectionReport(
            profile_id="agent-a",
            session_patterns=SessionPattern(total_sessions=3, avg_turns=2.0),
            skill_evaluations=[],
            contradictions_detected=0,
            stale_items=0,
            suggestions=[],
        )
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, fake_backend, str(tmp_path))

        assert spy_curator["calls"]["reflected"] == 1   # 跑了
        assert adapter.send_message.await_count == 0    # 但没发
        assert any(
            "no substantive output" in line for line in log_lines
        ), log_lines
