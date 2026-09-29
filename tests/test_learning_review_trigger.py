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


def _make_runtime_db(path: str, *, watermark_days_ago: int | None = 7,
                     curator_log_days_ago: int | None = 7) -> str:
    """最小 runtime.db：sessions / messages / learning_events / cron_run_log.

    会话窗口起点 = **持久化复盘时钟**（``learning_events.reflection_run``）——与生产
    同源。``cron_run_log`` 那一行 ``sys-curator`` 是**旧 cron 回路的遗迹**，刻意留着：
    窗口若还从它取，用例就会露马脚（它刻意比水位线更早，两条口径会数出不同的数）。
    """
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
        CREATE TABLE learning_events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type    TEXT NOT NULL,
            profile_id    TEXT,
            summary_json  TEXT,
            created_at    TEXT DEFAULT (datetime('now', 'localtime'))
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
    if watermark_days_ago is not None:
        conn.execute(
            "INSERT INTO learning_events(event_type, profile_id, summary_json, created_at) "
            "VALUES (?, 'agent-a', '', ?)",
            (
                lt.REVIEW_CLOCK_EVENT,
                _fmt(datetime.now() - timedelta(days=watermark_days_ago)),
            ),
        )
    conn.commit()
    conn.close()
    return path


def _add_sessions(path: str, count: int, *, prefix: str = "s") -> None:
    """造 count 个新会话（窗口起点 = 复盘水位线，与生产同源）。"""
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
        """无新会话 ⇒ 不跑、不发，日志留下 `review skipped (no-new-sessions)`。

        `no-new-sessions` 是判据自己的取值（`decide_review` 四条按序判定的第一条），
        日志形态与其余三条跳过原因**完全一致** —— 无新会话不再走一条旁路分支。
        """
        _due_clock(runtime_db)
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, fake_backend, str(tmp_path))

        assert spy_curator["calls"]["reflected"] == 0
        assert adapter.send_message.await_count == 0
        assert any(
            "review skipped" in line
            and lt.TRIGGER_NO_SESSIONS in line
            and "new_sessions=0" in line
            for line in log_lines
        ), log_lines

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


# ═══════════════════════════════════════════════════════
# ③ 会话水位线单源 + 计数口径（本卡核心）
# ═══════════════════════════════════════════════════════
#
# 现象：水位线接了**死掉的来源**（``cron_run_log.sys-curator`` 停在 2026-09-27，
# 旧 cron 回路停摆后再没人写它）⇒「新会话数」恒为同一个数（实测生产恒 9）
# ⇒ 判定 ① 永远通过 ⇒ 每 6h 必复盘，与有没有新会话无关。
#
# 判据：水位线 = **与节流同源的持久化复盘时钟**；来源不在了就宁可静默（0），
# 也不许退回「最近 6 小时」滑动窗口（那会让同一个 bug 原样复发）。

def _add_session_with_lineage(path: str, sid: str, *, created_at: datetime,
                              root: str | None = None,
                              parent: str | None = None) -> None:
    """带血缘的会话行（口径要用 ``parent_session_id`` / ``root_session_id``）。"""
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO sessions"
        "(id, profile_id, created_at, root_session_id, parent_session_id) "
        "VALUES (?, 'agent-a', ?, ?, ?)",
        (sid, _fmt(created_at), root or sid, parent),
    )
    conn.commit()
    conn.close()


@pytest.fixture
def lineage_db(tmp_path, monkeypatch):
    """带血缘分栏的最小 runtime.db（= 生产的列形态）+ 水位线停在 2 小时前。"""
    path = str(tmp_path / "runtime.db")
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id                TEXT PRIMARY KEY,
            profile_id        TEXT,
            platform          TEXT DEFAULT 'feishu',
            mode              TEXT DEFAULT 'daily',
            created_at        TEXT,
            root_session_id   TEXT,
            parent_session_id TEXT,
            end_reason        TEXT
        );
        CREATE TABLE learning_events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type    TEXT NOT NULL,
            profile_id    TEXT,
            summary_json  TEXT,
            created_at    TEXT DEFAULT (datetime('now', 'localtime'))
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
    # 水位线 = 2 小时前；**旧回路的遗迹** = 3 天前（比水位线更早 ⇒ 两条口径数出不同的数）
    conn.execute(
        "INSERT INTO learning_events(event_type, profile_id, summary_json, created_at) "
        "VALUES (?, 'agent-a', '', ?)",
        (lt.REVIEW_CLOCK_EVENT, _fmt(datetime.now() - timedelta(hours=2))),
    )
    conn.execute(
        "INSERT INTO cron_run_log(job_id, status, started_at, completed_at) "
        "VALUES ('sys-curator', 'ok', ?, ?)",
        (
            _fmt(datetime.now() - timedelta(days=3)),
            _fmt(datetime.now() - timedelta(days=3)),
        ),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(lt, "RUNTIME_DB_PATH", path)
    lt._LAST_TICK_IN_PROCESS.clear()
    yield path
    lt._LAST_TICK_IN_PROCESS.clear()


class TestSessionWatermark:
    """水位线单源（与节流时钟同源）+ 计数口径 + 兜底语义。"""

    def test_watermark_comes_from_the_review_clock_not_the_legacy_log(self, lineage_db):
        """🔴 核心：窗口取**复盘时钟**，不取 ``cron_run_log.sys-curator``。

        数据刻意让两条口径数出**不同的数**：水位线（2h 前）之后只有 1 个会话；
        旧回路遗迹（3 天前）之后有 3 个。计数 == 1 才算真的换了来源。
        """
        now = datetime.now()
        _add_session_with_lineage(lineage_db, "s-now", created_at=now)
        for sid in ("s-old-1", "s-old-2"):
            _add_session_with_lineage(
                lineage_db, sid, created_at=now - timedelta(days=1)
            )

        clock_count = lt._count_new_sessions("agent-a")
        conn = sqlite3.connect(lineage_db)
        legacy_count = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE created_at > ?",
            (_fmt(now - timedelta(days=2, hours=1)),),
        ).fetchone()[0]
        conn.close()

        assert clock_count == 1, f"clock={clock_count}"
        assert legacy_count == 3, f"legacy={legacy_count}"   # 旧口径会数成这样

    def test_legacy_cron_row_is_ignored_when_it_is_newer(self, tmp_path, monkeypatch):
        """旧回路那一行**更新**时也不许抢戏：水位线（3 天前）⇒ 5 个新会话；
        旧行（1 天前）⇒ 0 个。取旧行就当 0、跳过一轮。"""
        path = _make_runtime_db(
            str(tmp_path / "runtime.db"),
            watermark_days_ago=3,
            curator_log_days_ago=1,
        )
        monkeypatch.setattr(lt, "RUNTIME_DB_PATH", path)
        lt._LAST_TICK_IN_PROCESS.clear()

        conn = sqlite3.connect(path)
        two_days_ago = _fmt(datetime.now() - timedelta(days=2))
        for i in range(5):
            conn.execute(
                "INSERT INTO sessions(id, profile_id, created_at) VALUES (?, 'agent-a', ?)",
                (f"s-{i}", two_days_ago),
            )
        conn.commit()
        conn.close()

        assert lt._count_new_sessions("agent-a") == 5

    def test_child_sessions_are_not_new_material(self, lineage_db):
        """只数**根会话**：派生 / 续写会话是已有素材的分支，不是新素材。"""
        now = datetime.now()
        _add_session_with_lineage(lineage_db, "root-1", created_at=now)
        _add_session_with_lineage(
            lineage_db, "child-1", created_at=now, root="root-1", parent="root-1"
        )
        assert lt._count_new_sessions("agent-a") == 1

    def test_execution_body_sessions_are_excluded(self, lineage_db):
        """🔴 执行体（刻印者 / 复盘者）自己的会话前缀 ``body:`` 不算新素材 ——
        不排掉就是**自证循环**：复盘造会话 ⇒ 下一轮把自己算成新素材、越跑越勤。"""
        now = datetime.now()
        _add_session_with_lineage(
            lineage_db, "body:review:20260930120000", created_at=now
        )
        assert lt._count_new_sessions("agent-a") == 0

        _add_session_with_lineage(lineage_db, "root-2", created_at=now)
        assert lt._count_new_sessions("agent-a") == 1

    def test_no_watermark_is_silent_even_with_recent_sessions(self, tmp_path, monkeypatch):
        """🔴 首次运行（无任何历史水位线）⇒ **0**，不用「最近 6 小时」滑动窗口。

        滑动窗口每轮都会看见同一批会话 ⇒ 同一个 bug 立刻复发。
        """
        path = str(tmp_path / "runtime.db")
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, profile_id TEXT, created_at TEXT,
                root_session_id TEXT, parent_session_id TEXT
            );
            CREATE TABLE learning_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL,
                profile_id TEXT, summary_json TEXT, created_at TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO sessions(id, profile_id, created_at, root_session_id) "
            "VALUES ('s-just-now', 'agent-a', ?, 's-just-now')",
            (_fmt(datetime.now() - timedelta(minutes=5)),),
        )
        conn.commit()
        conn.close()
        monkeypatch.setattr(lt, "RUNTIME_DB_PATH", path)
        lt._LAST_TICK_IN_PROCESS.clear()

        assert lt.review_watermark_at("agent-a") is None
        assert lt._count_new_sessions("agent-a") == 0

    def test_legacy_schema_without_lineage_still_counts(self, tmp_path, monkeypatch):
        """老库（migrations/016 之前）没有血缘分栏 ⇒ **不炸、不编数**：
        少一条排除，但 ``body:`` 前缀照样排掉。"""
        path = str(tmp_path / "runtime.db")
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, profile_id TEXT, created_at TEXT
            );
            CREATE TABLE learning_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL,
                profile_id TEXT, summary_json TEXT, created_at TEXT
            );
            """
        )
        now = datetime.now()
        conn.execute(
            "INSERT INTO learning_events(event_type, profile_id, summary_json, created_at) "
            "VALUES (?, 'agent-a', '', ?)",
            (lt.REVIEW_CLOCK_EVENT, _fmt(now - timedelta(hours=2))),
        )
        for sid in ("a", "b", "body:imprint:20260930120000"):
            conn.execute(
                "INSERT INTO sessions(id, profile_id, created_at) VALUES (?, 'agent-a', ?)",
                (sid, _fmt(now)),
            )
        conn.commit()
        conn.close()
        monkeypatch.setattr(lt, "RUNTIME_DB_PATH", path)
        lt._LAST_TICK_IN_PROCESS.clear()

        assert lt.session_count_clause(sqlite3.connect(path)) == "id NOT LIKE 'body:%'"
        assert lt._count_new_sessions("agent-a") == 2

    def test_count_matches_independent_sql(self, lineage_db):
        """判据 4 的取证口径：``new_sessions`` 与**独立 SQL** 数出来的真实新增一致。

        独立 SQL 手写口径（根会话 + 非执行体），不调用被测实现。
        """
        now = datetime.now()
        for i in range(3):
            _add_session_with_lineage(lineage_db, f"s-live-{i}", created_at=now)
        _add_session_with_lineage(
            lineage_db, "child-x", created_at=now, root="s-live-0", parent="s-live-0"
        )
        _add_session_with_lineage(
            lineage_db, "body:review:20260930130000", created_at=now
        )

        conn = sqlite3.connect(lineage_db)
        independent = conn.execute(
            "SELECT COUNT(*) FROM sessions "
            "WHERE created_at > ? AND parent_session_id IS NULL "
            "AND id NOT LIKE 'body:%'",
            (_fmt(now - timedelta(hours=2)),),
        ).fetchone()[0]
        conn.close()

        assert lt._count_new_sessions("agent-a") == independent == 3

    def test_watermark_is_per_profile(self, lineage_db):
        """水位线按 profile 隔离（与节流时钟同一份数据）—— 别人的复盘不推着自己走。"""
        assert lt.review_watermark_at("agent-a") is not None
        assert lt.review_watermark_at("agent-b") is None
        assert lt._count_new_sessions("agent-b") == 0
