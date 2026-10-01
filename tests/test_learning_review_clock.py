"""学习复盘后台任务 — 时钟持久化 / 实质产出门控 / avg_turns 口径（定向测试）.

覆盖同一张卡的三项修复：

① **复盘时钟持久化在 DB** —— 进程重启后「接着算」，不把 6h 计时归零；
   到点仍触发（`seconds_until_due` / `record_review_tick` / `load_last_review_at`）。
② **「有实质内容才发」判据** —— 只有会话统计行（stat）时**不发**；有见解
   （insight：技能 / 矛盾 / 过时 / 建议 / 候选）才发，且 stat 行一并展示。
③ **`avg_turns` 走真实口径** —— `messages` 表 `role='user'` 行数按会话取平均，
   不再写死 0.0（写入点一直在 `messages`，此前缺的是读取点）。

注：循环侧另有**触发判据**（有新会话 ≥ 3 且距上次复盘 ≥ 一个周期才跑）——
本文件里「要走完整轮次」的用例都造 ≥3 个新会话，以免被触发判据挡住；
触发判据本身的定向测试见 `tests/test_learning_review_trigger.py`。
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from shepherd.gateway import learning_task as lt
from shepherd.learning import curator_reflector as cr
from shepherd.learning.curator_reflector import (
    CuratorReflector,
    ReflectionReport,
    SessionPattern,
    SkillEvaluation,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
INTERVAL_HOURS = lt.LEARNING_INTERVAL_HOURS


# ═══════════════════════════════════════════════════════
# Helpers / Fixtures
# ═══════════════════════════════════════════════════════

def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _make_runtime_db(path: str, *, watermark_days_ago: int | None = 7,
                     curator_log_days_ago: int | None = 7) -> str:
    """最小 runtime.db：sessions / messages / learning_events / cron_run_log.

    会话窗口起点 = **持久化复盘时钟**（``learning_events`` 的 ``reflection_run``）
    —— 与生产同源（``learning_task.review_watermark_at``）。
    ``watermark_days_ago=None`` ⇒ 没有水位线（首次运行）。

    ``curator_log_days_ago`` 刻意保留：生产里那行 ``sys-curator`` 是**旧 cron 回路
    的遗迹**（实测停在 2026-09-27），窗口若还从它取，用例就会露出马脚 —— 这一行
    就是给「不许再依赖它」当反证的。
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


def _add_session(path: str, sid: str, *, profile_id: str = "agent-a",
                 created_at: datetime | None = None, user_turns: int = 0,
                 assistant_msgs: int = 0) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO sessions(id, profile_id, created_at) VALUES (?, ?, ?)",
        (sid, profile_id, _fmt(created_at or datetime.now())),
    )
    for i in range(user_turns):
        conn.execute(
            "INSERT INTO messages(session_id, role, content) VALUES (?, 'user', ?)",
            (sid, f"u{i}"),
        )
    for i in range(assistant_msgs):
        conn.execute(
            "INSERT INTO messages(session_id, role, content) VALUES (?, 'assistant', ?)",
            (sid, f"a{i}"),
        )
    conn.commit()
    conn.close()


def _seed_tick(path: str, profile_id: str, when: datetime) -> None:
    """直接写一条时钟记录（模拟「上一轮」留下的痕迹）。"""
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
def stub_report(monkeypatch):
    """把 CuratorReflector 换成返回指定报告的桩（控制「产出」形状）。"""
    holder: dict[str, ReflectionReport] = {}

    class _StubCurator:
        def __init__(self, **kwargs):
            pass

        async def reflect(self, **kwargs):
            return holder["report"]

    monkeypatch.setattr(cr, "CuratorReflector", _StubCurator)
    return holder


@pytest.fixture
def fake_backend():
    """无 get_recent ⇒ SkillAutoCreator 跳过（与生产 ImprintBackend 同态）。"""
    return MagicMock(spec=[])


async def _drive_one_cycle(adapter, backend, skills_dir, *, profile_id="agent-a",
                           timeout: float = 1.0):
    """跑到点、跑完一轮、取消循环（返回已取消的 task）。"""
    task = asyncio.create_task(
        lt.run_learning_loop(
            adapter=adapter,
            chat_id="oc_fake_chat",
            backend=backend,
            skills_dir=skills_dir,
            profile_id=profile_id,
            interval_hours=INTERVAL_HOURS,
        )
    )
    await asyncio.sleep(timeout)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    return task


# ═══════════════════════════════════════════════════════
# ① 复盘时钟：持久化 / 重启不重置 / 到点仍触发
# ═══════════════════════════════════════════════════════

class TestReviewClock:

    def test_first_run_waits_full_interval(self, tmp_path, monkeypatch):
        """首次运行（无历史）等满一个 interval —— 触发间隔不回归。"""
        path = _make_runtime_db(
            str(tmp_path / "runtime.db"), watermark_days_ago=None
        )
        monkeypatch.setattr(lt, "RUNTIME_DB_PATH", path)
        lt._LAST_TICK_IN_PROCESS.clear()
        interval = INTERVAL_HOURS * 3600
        assert lt.review_watermark_at("agent-a") is None
        assert lt.load_last_review_at("agent-a") is None
        assert lt.seconds_until_due("agent-a", interval) == pytest.approx(interval)
        lt._LAST_TICK_IN_PROCESS.clear()

    def test_tick_is_persisted_to_db(self, runtime_db):
        """一轮跑完 → 时钟落库（DB 可查到，非仅内存）。"""
        lt.record_review_tick("agent-a", detail={"interval_hours": INTERVAL_HOURS})
        conn = sqlite3.connect(runtime_db)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT event_type, profile_id, summary_json FROM learning_events"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
        conn.close()
        assert row["event_type"] == lt.REVIEW_CLOCK_EVENT
        assert row["profile_id"] == "agent-a"
        assert row["summary_json"] == f'{{"interval_hours": {INTERVAL_HOURS}}}'

    def test_restart_keeps_counting_instead_of_resetting(self, runtime_db):
        """🔴 核心：重启后**接着算**（旧实现每次都从 0 重新睡满 interval）。"""
        interval = INTERVAL_HOURS * 3600
        t0 = datetime.now()
        lt.record_review_tick("agent-a")

        # 模拟重启：清空进程内兜底时钟 ⇒ 只剩 DB 这一层
        lt._LAST_TICK_IN_PROCESS.clear()
        assert lt.load_last_review_at("agent-a") is not None  # 从 DB 读回

        # 已过去 1h ⇒ 还剩 5h（旧实现：重新等满 6h）
        assert lt.seconds_until_due(
            "agent-a", interval, now=t0 + timedelta(hours=1)
        ) == pytest.approx(5 * 3600, abs=5)

        # 再次重启（连续重启也不累积归零）
        lt._LAST_TICK_IN_PROCESS.clear()
        assert lt.seconds_until_due(
            "agent-a", interval, now=t0 + timedelta(hours=5)
        ) == pytest.approx(3600, abs=5)

        # 到点 ⇒ delay 0 ⇒ **仍然会触发**（不是「永不到点」）
        # 用容差而非精确相等：DB 侧复盘时钟是**秒级**（``datetime('now','localtime')``），
        # 而本用例的 t0 是微秒级 ⇒ 秒边界落在 (t0, 落库时刻] 之间时残余 = 1-frac(t0) > 0，
        # 严格 `== 0.0` 会偶发红（线上样本 +0.005581s）。允许微秒级漂移，避免墙钟竞态。
        lt._LAST_TICK_IN_PROCESS.clear()
        assert lt.seconds_until_due(
            "agent-a", interval, now=t0 + timedelta(hours=6)
        ) == pytest.approx(0, abs=0.05)

    def test_clock_is_per_profile(self, runtime_db):
        """时钟按 profile 隔离 —— 一个 Agent 的复盘不会推着别人走。"""
        lt.record_review_tick("agent-a")
        assert lt.load_last_review_at("agent-a") is not None
        assert lt.load_last_review_at("agent-b") is None

    def test_future_timestamp_is_clamped(self, runtime_db):
        """时钟被未来时间戳污染 ⇒ 上限仍是一个 interval（不会长时间卡死）。"""
        _seed_tick(runtime_db, "agent-a", datetime.now() + timedelta(days=3))
        interval = INTERVAL_HOURS * 3600
        assert lt.seconds_until_due("agent-a", interval) == pytest.approx(interval)

    def test_db_failure_falls_back_to_in_process_clock(self, tmp_path, monkeypatch):
        """DB 不可用时进程内时钟仍前进 ⇒ 不会 delay=0 空转热循环。"""
        monkeypatch.setattr(
            lt, "RUNTIME_DB_PATH", str(tmp_path / "gone" / "runtime.db")
        )
        lt._LAST_TICK_IN_PROCESS.clear()
        lt.record_review_tick("agent-a")
        assert lt.seconds_until_due("agent-a", 3600.0) > 0

    def test_tick_persists_on_legacy_table_without_default(self, tmp_path, monkeypatch):
        """🔴 真机形态（实测踩到）：表**已存在且 schema 漂移** ——
        ``id INT`` / ``created_at TEXT`` **无 DEFAULT**。这种表上
        ``CREATE TABLE IF NOT EXISTS`` 是空操作，若 INSERT 依赖列默认值，
        时间戳就落成 NULL ⇒ 时钟永远读不回来、修复形同没做。
        """
        path = str(tmp_path / "legacy-runtime.db")
        conn = sqlite3.connect(path)
        conn.execute(
            """CREATE TABLE learning_events(
                id INT, event_type TEXT, profile_id TEXT,
                summary_json TEXT, created_at TEXT)"""
        )
        conn.commit()
        conn.close()
        monkeypatch.setattr(lt, "RUNTIME_DB_PATH", path)
        lt._LAST_TICK_IN_PROCESS.clear()
        try:
            lt.record_review_tick("agent-legacy")
            lt._LAST_TICK_IN_PROCESS.clear()  # 模拟重启：只信 DB
            assert lt.load_last_review_at("agent-legacy") is not None
            assert lt.seconds_until_due(
                "agent-legacy", INTERVAL_HOURS * 3600
            ) < INTERVAL_HOURS * 3600
        finally:
            lt._LAST_TICK_IN_PROCESS.clear()

    def test_self_heal_ddl_matches_migration(self, runtime_db):
        """自愈建表与版本化迁移**同构**（列名逐一相等）—— 新鲜安装与老库不分叉。"""
        lt.load_last_review_at("agent-a")  # 触发自愈
        conn = sqlite3.connect(runtime_db)
        live_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='learning_events'"
        ).fetchone()[0]
        conn.close()

        migration = (REPO_ROOT / "src/shepherd/migrations/012_learning_loop.sql").read_text(
            encoding="utf-8"
        )
        match = re.search(
            r"CREATE TABLE IF NOT EXISTS learning_events\s*\((.*?)\);", migration, re.S
        )
        assert match is not None, "migrations/012 里找不到 learning_events 建表语句"
        mig_sql = match.group(1)

        def _columns(body: str) -> list[str]:
            cols = []
            for line in body.splitlines():
                line = line.strip().rstrip(",")
                if not line or line.startswith("--"):
                    continue
                if line == ")":
                    break  # 表体结束（sqlite_master 存的是带右括号的原始语句）
                cols.append(line.split()[0])
            return cols

        assert _columns(live_sql.split("(", 1)[1]) == _columns(mig_sql)


class TestReviewClockInLoop:

    async def test_loop_fires_immediately_when_clock_says_due(
        self, runtime_db, stub_report, fake_backend, tmp_path
    ):
        """🔴 重启后到点 ⇒ 立刻跑，而不是再等 6h；跑完时钟前进。"""
        _seed_tick(runtime_db, "agent-a", datetime.now() - timedelta(hours=INTERVAL_HOURS, minutes=1))
        # ≥ 触发阈值（3）的新会话 ⇒ 触发判据放行，走完整个循环
        for sid in ("s-due-1", "s-due-2", "s-due-3"):
            _add_session(runtime_db, sid)
        stub_report["report"] = ReflectionReport(
            profile_id="agent-a",
            session_patterns=SessionPattern(total_sessions=1, avg_turns=2.0),
            contradictions_detected=2,
        )
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        before = lt.load_last_review_at("agent-a")
        await _drive_one_cycle(adapter, fake_backend, str(tmp_path))
        after = lt.load_last_review_at("agent-a")

        assert adapter.send_message.await_count == 1
        assert before is not None and after is not None
        assert after > before  # 时钟前进 ⇒ 下一轮从新时间点算

    async def test_loop_waits_when_clock_says_not_due(
        self, runtime_db, stub_report, fake_backend, tmp_path
    ):
        """刚复盘过 ⇒ 不重复打扰（仍在 6h 窗口内）。"""
        _seed_tick(runtime_db, "agent-a", datetime.now() - timedelta(minutes=1))
        stub_report["report"] = ReflectionReport(
            profile_id="agent-a",
            session_patterns=SessionPattern(total_sessions=1, avg_turns=2.0),
            contradictions_detected=9,
        )
        adapter = MagicMock()
        adapter.send_message = AsyncMock()
        await _drive_one_cycle(adapter, fake_backend, str(tmp_path), timeout=0.6)
        assert adapter.send_message.await_count == 0


# ═══════════════════════════════════════════════════════
# ② 实质产出门控：只有统计行 ⇒ 不发；有见解 ⇒ 全量展示
# ═══════════════════════════════════════════════════════

class TestSubstantiveGate:

    async def test_stats_only_is_not_sent(
        self, runtime_db, stub_report, fake_backend, tmp_path
    ):
        """🔴 只有「会话 N 次, 平均 X 轮/次」⇒ **不发**（定时噪音的根源）。"""
        _seed_tick(runtime_db, "agent-a", datetime.now() - timedelta(hours=INTERVAL_HOURS, minutes=1))
        # 造满触发阈值：本用例要证的是**产物门控**（只有统计行不发），
        # 不是触发判据 —— 别让阈值把用例挡在门外。
        for sid in ("s-quiet-1", "s-quiet-2", "s-quiet-3"):
            _add_session(runtime_db, sid)
        stub_report["report"] = ReflectionReport(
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

        assert adapter.send_message.await_count == 0

    async def test_insights_are_sent_and_stats_kept(
        self, runtime_db, stub_report, fake_backend, tmp_path
    ):
        """🔴 有产出 ⇒ 必须发；且每条见解 + 统计行都在正文里（不吞）。"""
        _seed_tick(runtime_db, "agent-a", datetime.now() - timedelta(hours=INTERVAL_HOURS, minutes=1))
        # 同上：先过触发判据（≥3 个新会话），才轮得到产物门控
        for sid in ("s-loud-1", "s-loud-2", "s-loud-3"):
            _add_session(runtime_db, sid)
        stub_report["report"] = ReflectionReport(
            profile_id="agent-a",
            session_patterns=SessionPattern(total_sessions=3, avg_turns=2.0),
            skill_evaluations=[
                SkillEvaluation(skill_name="skill-a", recommendation="keep"),
                SkillEvaluation(skill_name="skill-b", recommendation="idle"),
            ],
            contradictions_detected=2,
            stale_items=1,
            suggestions=["建议归档闲置技能"],
        )
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, fake_backend, str(tmp_path))

        assert adapter.send_message.await_count == 1
        _, body = adapter.send_message.await_args.args
        assert "💡 学习复盘" in body
        assert "📊 会话 3 次" in body and "2.0 轮/次" in body
        assert "🛠️ 技能 1 正常, 1 需关注" in body
        assert "🔄 记忆矛盾 2 处" in body
        assert "📦 标记过时 1 条" in body
        assert "💡 建议归档闲置技能" in body

    async def test_no_new_sessions_is_silent_but_clock_advances(
        self, runtime_db, stub_report, fake_backend, tmp_path
    ):
        """无新会话 ⇒ 不发；但「本轮已跑」仍要落库（否则时钟停摆）。"""
        _seed_tick(runtime_db, "agent-a", datetime.now() - timedelta(hours=INTERVAL_HOURS, minutes=1))
        stub_report["report"] = ReflectionReport(profile_id="agent-a")
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        before = lt.load_last_review_at("agent-a")
        await _drive_one_cycle(adapter, fake_backend, str(tmp_path))
        after = lt.load_last_review_at("agent-a")

        assert adapter.send_message.await_count == 0
        assert before is not None and after is not None
        assert after > before


# ═══════════════════════════════════════════════════════
# ③ avg_turns 真实口径
# ═══════════════════════════════════════════════════════

class TestAvgTurns:

    def _reflector(self, db_path: str) -> CuratorReflector:
        return CuratorReflector(
            backend=MagicMock(spec=[]),
            skills_dir="/nonexistent-skills",
            profile_id="agent-a",
            runtime_db_path=db_path,
        )

    async def test_avg_turns_counts_user_turns_per_session(self, tmp_path):
        """🔴 修复前恒 0.0；修复后 = 窗口内各会话用户轮数的平均（3+1 ⇒ 2.0）。"""
        db = _make_runtime_db(str(tmp_path / "rt.db"))
        _add_session(db, "s1", user_turns=3, assistant_msgs=3)
        _add_session(db, "s2", user_turns=1, assistant_msgs=1)

        sp = await self._reflector(db)._analyze_sessions()

        assert sp.total_sessions == 2
        assert sp.avg_turns == pytest.approx(2.0)

    async def test_sessions_without_user_turns_count_as_zero(self, tmp_path):
        """窗口内**每个**会话都参与平均；无用户消息的会话记 0 轮（不是被剔掉）。"""
        db = _make_runtime_db(str(tmp_path / "rt.db"))
        _add_session(db, "s1", user_turns=2, assistant_msgs=2)
        _add_session(db, "s2", user_turns=0, assistant_msgs=4)

        sp = await self._reflector(db)._analyze_sessions()

        assert sp.total_sessions == 2
        assert sp.avg_turns == pytest.approx(1.0)

    async def test_sessions_outside_window_are_excluded(self, tmp_path):
        """窗口外（早于复盘水位线）的会话不计入 —— 与 total_sessions 同一窗口。"""
        db = _make_runtime_db(str(tmp_path / "rt.db"), watermark_days_ago=1)
        _add_session(db, "s-in", user_turns=4)
        _add_session(db, "s-old", user_turns=99,
                     created_at=datetime.now() - timedelta(days=3))

        sp = await self._reflector(db)._analyze_sessions()

        assert sp.total_sessions == 1
        assert sp.avg_turns == pytest.approx(4.0)

    async def test_no_new_sessions_keeps_zero(self, tmp_path):
        """无新会话 ⇒ 0/0.0（不报错、不编数）。"""
        db = _make_runtime_db(str(tmp_path / "rt.db"))
        sp = await self._reflector(db)._analyze_sessions()
        assert sp.total_sessions == 0
        assert sp.avg_turns == 0.0

    async def test_missing_tables_degrade_to_zero(self, tmp_path):
        """老库缺 messages 表 ⇒ 降级为 0 而不是抛异常（复盘不能整轮挂掉）。"""
        path = str(tmp_path / "bare.db")
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, profile_id TEXT, created_at TEXT)"
        )
        conn.commit()
        conn.close()

        sp = await self._reflector(path)._analyze_sessions()

        assert sp.total_sessions == 0
        assert sp.avg_turns == 0.0

    async def test_report_line_is_not_constant(self, tmp_path, runtime_db):
        """回归护栏：同一份真实数据下 avg_turns 不再是恒 0.0。"""
        _add_session(runtime_db, "s-live", user_turns=5, assistant_msgs=5)
        refl = CuratorReflector(
            backend=MagicMock(spec=[]),
            skills_dir=str(tmp_path / "skills"),
            profile_id="agent-a",
            runtime_db_path=runtime_db,
        )
        sp = await refl._analyze_sessions()
        assert sp.total_sessions == 1
        assert sp.avg_turns > 0.0
        assert "0.0 轮/次" not in f"{sp.avg_turns:.1f} 轮/次"
