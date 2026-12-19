"""C3 · 分身持久队列与活性 · 验收单测 · Persistent avatar queue + liveness.

对应看板卡 ``t_xxxxxxxx`` 的 6 条验收标准：

1. **队列持久** —— 进程重启后队列项仍在（不只在内存里）
2. **FIFO 顺序** —— 先来的先被提升
3. ⭐ **分身结束 → 队列头被提升**（这就是**防饿死**的断言）
4. ⭐ **提升事件丢失时队列项不丢，且下次入口仍能提升**
   （做法对照 ``tests/test_phase_approval.py`` 的「knock 丢失时游标仍读到 approved」：
   把「加速通路」打死，断言**队列自己的路径**仍然可达）
5. **幂等** —— 同一项不会被提升两次
6. **回归** —— 未排队（未超限）时行为完全不变

设计依据 · Design:
  ``设计文档「本体身份与号数」``
  —— 附录 C.2（超限行为 = 持久队列 + 结束即提升）

⚠️ 本文件的核心断言全部落在 **「延后但不丢」+「结束即拉起」** 上：
队列有 **waiting / promoted / cancelled** 三个状态（promoted / cancelled 是终态），
**没有 "rejected" 这种结局** —— 上限造成的延后永远走 waiting。
"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from shepherd.flow import avatar as AV
from shepherd.flow import avatar_queue as AQ
from shepherd.flow import db as flow_db
from shepherd.memory.shared import SharedMemoryManager
from shepherd.migration_runner import MigrationRunner
from shepherd.perception.signals import SIGNAL_KNOCK

FRAMEWORK_ROOT = Path(AV.__file__).resolve().parents[3]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")
LOCALES_DIR = FRAMEWORK_ROOT / "locales"

HOST = "agent-a"        # 本体 A
OTHER_HOST = "promo-sheep"   # 本体 B（全局上限要跨本体才测得出）

# 子进程读取队列的脚本（**真·进程重启**：没有内存态可用）
_RESTART_READER = (
    "import json, sys\n"
    "from shepherd.flow import avatar_queue as AQ\n"
    "print(json.dumps([e.id for e in AQ.pending(sys.argv[1])]))\n"
)


# ── helpers ──────────────────────────────────────────────────────────

def _raw(db_path: str, sql: str, params: tuple = ()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _limits(per_agent: int = 3, global_cap: int = 12, suspended: int = 20) -> AV.AvatarLimits:
    """显式上限（单测不依赖真实实例配置 · tests never touch the real instance）."""
    return AV.AvatarLimits(
        max_active_per_agent=per_agent,
        max_active_global=global_cap,
        max_suspended=suspended,
    )


def _unread(env, agent: str = HOST):
    """游标未读信号（等价于下一轮 context 注入读到的内容）."""
    return SharedMemoryManager(env.memory).get_unread(agent, "1970-01-01 00:00:00", limit=50)


def _knocks(env, agent: str = HOST):
    return [m for m in _unread(env, agent) if m.predicate == SIGNAL_KNOCK]


def _payload_of(memory) -> dict:
    """``object`` → 载荷 dict（**纯 JSON 信封**）.

    ⚠️ 契约变更（#243）：此前是两段式 ``"<summary> | <json>"``，现在统一 knock store
    的 ``object`` 一律纯 JSON 信封（``summary`` 已是信封的一个键，不再重复写在
    JSON 之前）。见 ``src/shepherd/memory/knock.py`` 模块头。
    """
    return json.loads(memory.object)


def _source_strings(path: Path) -> set[str]:
    """源码**可执行部分**的字符串常量（排除 docstring）."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                doc_ids.add(id(body[0].value))
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and id(node) not in doc_ids
    }


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 flow.db + 临时 memory.db + 临时**配置根**（不碰生产实例）."""
    flow_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", flow_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_path)

    memory_path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", memory_path)
    MigrationRunner(db_path=memory_path, migrations_dir=MIGRATIONS_DIR).run_all()

    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))

    flow_db.ensure_schema()
    return SimpleNamespace(flow=flow_path, memory=memory_path, home=home, tmp=tmp_path)


def _fill_host_quota(env, lim, sessions=("s1", "s2", "s3")):
    """把本体 A 的活跃额度占满，返回第 4 次（必被推迟）的判断."""
    for i, sid in enumerate(sessions):
        admitted = AV.acquire(HOST, session_id=sid, limits=lim, emit=False)
        assert admitted.outcome == AV.OUTCOME_APPLIED
    deferred = AV.acquire(HOST, session_id="overflow", story_id="story-overflow",
                          limits=lim, emit=False)
    assert deferred.outcome == AV.OUTCOME_DEFERRED
    return deferred


# ══════════════════════════════════════════════════════════════════════
# 验收 1 · 队列持久（进程重启后仍在）+ FIFO + 状态机
# ══════════════════════════════════════════════════════════════════════

class TestCriterion1DurableQueue:
    def test_queue_entry_is_persisted_not_in_memory(self, env):
        """落库：队列项在 flow.db 里，而不是进程内存里."""
        entry = AQ.enqueue(agent=HOST, story_id="story-1", session_id="sess-1",
                           reason=AV.DEFER_ACTIVE_PER_AGENT)

        assert entry.state == AQ.QUEUE_WAITING
        assert AQ.QUEUE_WAITING in AQ.VALID_QUEUE_STATES
        rows = _raw(env.flow, "SELECT * FROM avatar_queue WHERE id = ?", (entry.id,))
        assert len(rows) == 1
        assert rows[0]["state"] == AQ.QUEUE_WAITING
        assert rows[0]["issue_id"] == "story-1"
        assert rows[0]["deferred_reason"] == AV.DEFER_ACTIVE_PER_AGENT

    def test_queue_survives_process_restart(self, env):
        """⭐ 进程重启后队列项仍在（新进程里读得到 —— 重启丢队列 = 同一个病）."""
        first = AQ.enqueue(agent=HOST, story_id="story-A")
        second = AQ.enqueue(agent=HOST, story_id="story-B")

        child_env = dict(os.environ)
        child_env.update({
            "SHEPHERD_FLOW_DB_PATH": env.flow,
            "SHEPHERD_DB_PATH": env.memory,
            "SHEPHERD_HOME": str(env.home),
        })
        proc = subprocess.run(
            [sys.executable, "-c", _RESTART_READER, HOST],
            capture_output=True, text=True, cwd=str(FRAMEWORK_ROOT), env=child_env,
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout.strip()) == [first.id, second.id]

    def test_fifo_order_first_in_first_promoted(self, env):
        """FIFO：先来的先被提升（顺序口径 = id 递增，不依赖时钟）."""
        a = AQ.enqueue(agent=HOST, story_id="A")
        b = AQ.enqueue(agent=HOST, story_id="B")
        c = AQ.enqueue(agent=HOST, story_id="C")

        assert [e.id for e in AQ.pending(HOST)] == [a.id, b.id, c.id]
        assert AQ.head(HOST).id == a.id

        promoted = [AQ.promote_next(HOST, start=False, emit=False).entry.id for _ in range(3)]
        assert promoted == [a.id, b.id, c.id]
        assert AQ.count_waiting(HOST) == 0

    def test_state_machine_cancel_is_terminal(self, env):
        """状态机第三态：cancel 是显式放弃（**不是**上限造成的拒绝），且终态不可再迁移."""
        first = AQ.enqueue(agent=HOST, story_id="dead")
        second = AQ.enqueue(agent=HOST, story_id="next")

        assert AQ.cancel(first.id, reason="人类放弃") is True
        assert AQ.cancel(first.id, reason="再来一次") is False   # 终态不可再迁移
        assert [e.id for e in AQ.pending(HOST)] == [second.id]  # 取消的不再占队列头

        result = AQ.promote_next(HOST, start=False, emit=False)
        assert result.entry.id == second.id
        assert AQ.get(first.id).state == AQ.QUEUE_CANCELLED

    def test_over_limit_never_lands_in_cancelled(self, env):
        """上限造成的延后**永远**是 waiting，绝不落 cancelled（拒绝 = 丢任务）."""
        entry = AQ.enqueue_deferred(_fill_host_quota(env, _limits(per_agent=3)))
        assert entry.state == AQ.QUEUE_WAITING
        assert entry.state not in AQ.TERMINAL_QUEUE_STATES
        assert all(e.state != AQ.QUEUE_CANCELLED for e in AQ.list_entries(HOST))


# ══════════════════════════════════════════════════════════════════════
# 验收 2 + 3 · 活性：分身结束 → 立即拉起队列头（防饿死）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion2Liveness:
    def test_avatar_end_promotes_queue_head(self, env):
        """⭐ 防饿死断言：一个分身结束（失败回收）→ 队列头**被提升**并真的起来."""
        lim = _limits(per_agent=1)
        AV.acquire(HOST, session_id="s1", limits=lim, emit=False)
        deferred = AV.acquire(HOST, session_id="s2", story_id="story-2",
                              limits=lim, emit=False)
        entry = AQ.enqueue_deferred(deferred)
        assert AQ.count_waiting(HOST) == 1

        out = AQ.end_incarnation(HOST, 1, mode=AQ.MODE_RELEASE, reason="failed",
                                 limits=lim, emit=False)

        assert out.released is True and out.mode == AQ.MODE_RELEASE
        promotion = out.promotion
        assert promotion is not None and promotion.started is True
        assert promotion.entry.id == entry.id
        assert promotion.entry.state == AQ.QUEUE_PROMOTED
        assert promotion.entry.incarnation_number == 2
        # 队列里携带的脉络 / 具现被**原样**带进了这次启动（任务没变形、没丢）
        assert promotion.incarnation.session_id == "s2"
        assert promotion.incarnation.story_id == "story-2"
        assert AQ.count_waiting(HOST) == 0
        assert AV.count_active(HOST) == 1

    def test_suspend_also_releases_quota_and_promotes(self, env):
        """挂起 = 「额度释放」事件（挂起不占额度）→ 同样拉起队列头."""
        lim = _limits(per_agent=1)
        AV.acquire(HOST, session_id="s1", limits=lim, emit=False)
        entry = AQ.enqueue_deferred(
            AV.acquire(HOST, session_id="s2", limits=lim, emit=False)
        )

        out = AQ.end_incarnation(HOST, 1, mode=AQ.MODE_SUSPEND, note="等审批",
                                 limits=lim, emit=False)

        assert out.released is True and out.decision.outcome == AV.OUTCOME_APPLIED
        assert out.promotion.started is True
        assert out.promotion.entry.id == entry.id
        assert out.promotion.entry.incarnation_number == 2
        assert AV.count_active(HOST) == 1      # 新分身起来
        assert AV.count_suspended(HOST) == 1   # 挂起的那条仍在（不是丢弃）

    def test_no_promotion_when_end_did_not_take_effect(self, env):
        """结束未生效（已释放）→ 本次没有额度释放，不硬拉；队列项仍在（下次入口可提升）."""
        lim = _limits(per_agent=1)
        AV.acquire(HOST, session_id="s1", limits=lim, emit=False)
        entry = AQ.enqueue_deferred(AV.acquire(HOST, session_id="s2", limits=lim,
                                               emit=False))
        assert AV.release(HOST, 1) is not None        # 第一次结束：生效
        # 第二次：已经结束了 → released=False → 不提升
        again = AQ.end_incarnation(HOST, 1, limits=lim, emit=False)
        assert again.released is False and again.promotion is None
        # 队列项没丢，下次从任一入口仍能提升
        assert [e.id for e in AQ.pending(HOST)] == [entry.id]
        assert AQ.promote_next(HOST, limits=lim, emit=False).started is True

    def test_avatar_end_missing_record_fails_loudly(self, env):
        """结束一个不存在的分身 → ValueError（fail loudly，不静默吞掉）."""
        with pytest.raises(ValueError):
            AQ.end_incarnation(HOST, 42, mode=AQ.MODE_SUSPEND, emit=False)
        with pytest.raises(ValueError):
            AQ.end_incarnation(HOST, 1, mode="explode")

    def test_promotion_writes_knock_signal(self, env):
        """④ 激活复用现成 ``knock`` 原语（``SIGNAL_KNOCK``）——不新造原语."""
        lim = _limits(per_agent=1)
        AV.acquire(HOST, session_id="s1", limits=lim, emit=False)
        AQ.enqueue_deferred(AV.acquire(HOST, session_id="s2", story_id="story-2",
                                       limits=lim, emit=False))

        out = AQ.end_incarnation(HOST, 1, limits=lim, emit=True)

        assert out.promotion.knock_written is True
        knocks = _knocks(env, HOST)
        assert len(knocks) == 1
        payload = _payload_of(knocks[0])
        assert payload["type"] == SIGNAL_KNOCK == "knock"
        assert payload["event"] == "avatar_promoted"
        assert payload["agent"] == HOST
        assert payload["number"] == 2
        assert payload["queue_id"] == out.promotion.entry.id
        assert payload["story_id"] == "story-2"
        assert payload["session_id"] == "s2"


# ══════════════════════════════════════════════════════════════════════
# 验收 4 · ⭐ 提升事件丢失时队列项不丢，且下次入口仍能提升（防丢底线）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion3LostPromotionEvent:
    def test_knock_path_dead_still_promotes(self, env, monkeypatch):
        """把**加速通路**（knock 写）整条打死：提升照样成立，队列项不丢.

        对照 ``test_phase_approval.py`` 的「knock 丢失时游标仍读到 approved」：
        **通路是队列，不是 knock。**
        """
        def _dead(*_a, **_k):
            raise RuntimeError("knock path dead")

        monkeypatch.setattr(SharedMemoryManager, "write", _dead)

        lim = _limits(per_agent=1)
        AV.acquire(HOST, session_id="s1", limits=lim, emit=False)
        entry = AQ.enqueue_deferred(AV.acquire(HOST, session_id="s2", limits=lim,
                                               emit=False))

        out = AQ.end_incarnation(HOST, 1, limits=lim, emit=True)

        assert out.released is True
        promotion = out.promotion
        assert promotion is not None and promotion.started is True
        assert promotion.knock_written is False          # 加速失败（只记日志）
        assert AQ.count_waiting(HOST) == 0               # 队列项没丢：已被提升
        stored = AQ.get(entry.id)
        assert stored.state == AQ.QUEUE_PROMOTED
        assert stored.incarnation_number == 2
        assert AV.count_active(HOST) == 1

    def test_promotion_event_lost_item_survives_and_next_entry_promotes(self, env):
        """⭐ 提升事件整条丢失（进程重启 / 没有任何入口被触发）→

        1) 队列项**必须仍在**（依据是队列，不是事件）
        2) 下次从**任一入口**（``promote_next``）进来 → **仍能被提升**
        """
        lim = _limits(per_agent=1)
        AV.acquire(HOST, session_id="s1", limits=lim, emit=False)
        entry = AQ.enqueue_deferred(AV.acquire(HOST, session_id="s2", limits=lim,
                                               emit=False))

        # 额度以「非 C3 提升入口」的方式被释放 —— 模拟提升事件丢失
        assert AV.release(HOST, 1) is not None

        # 1) 队列项仍在，状态仍是 waiting（没有静默消失）
        assert [e.id for e in AQ.pending(HOST)] == [entry.id]
        assert AQ.get(entry.id).state == AQ.QUEUE_WAITING

        # 2) 下次任一入口 → 仍能被提升（队列自己的路径可达）
        promotion = AQ.promote_next(HOST, limits=lim, emit=False)
        assert promotion is not None and promotion.started is True
        assert promotion.entry.id == entry.id
        assert promotion.incarnation.number == 2

    def test_promotion_returns_to_waiting_when_quota_still_full(self, env):
        """拉起时额度仍满（全局被别的本体占住）→ 回 waiting：**延后但不丢**."""
        lim = _limits(per_agent=3, global_cap=1)
        AV.acquire(OTHER_HOST, session_id="x1", limits=lim, emit=False)   # 占满全局
        deferred = AV.acquire(HOST, session_id="h1", limits=lim, emit=False)
        assert deferred.reason == AV.DEFER_ACTIVE_GLOBAL
        entry = AQ.enqueue_deferred(deferred)

        result = AQ.promote_next(HOST, limits=lim, emit=False)

        assert result is not None
        assert result.started is False                        # 没起来
        assert result.entry.id == entry.id                    # 也没丢
        assert result.entry.state == AQ.QUEUE_WAITING
        assert result.entry.attempts == 1                     # 记录「试过几次」
        assert result.note == AV.DEFER_ACTIVE_GLOBAL

        # 全局空出后 → 同一条仍能被提升（队列才是依据）
        AV.release(OTHER_HOST, 1)
        again = AQ.promote_next(HOST, limits=lim, emit=False)
        assert again.started is True and again.incarnation.number == 1


# ══════════════════════════════════════════════════════════════════════
# 验收 5 · 幂等：同一项不会被提升两次
# ══════════════════════════════════════════════════════════════════════

class TestCriterion4IdempotentPromotion:
    def test_second_promotion_of_the_same_entry_returns_none(self, env):
        """带条件 UPDATE + rowcount：同一项只能被提升一次."""
        entry = AQ.enqueue(agent=HOST, story_id="once")

        first = AQ.promote_next(HOST, start=False, emit=False)
        second = AQ.promote_next(HOST, start=False, emit=False)

        assert first is not None and first.entry.id == entry.id
        assert second is None
        stored = AQ.get(entry.id)
        assert stored.state == AQ.QUEUE_PROMOTED
        assert stored.attempts == 1

    def test_promotion_claims_once_under_concurrency(self, env):
        """并发提升：只有一个调用者拿到 rowcount=1，其余 None（不会重复施工）."""
        entry = AQ.enqueue(agent=HOST, story_id="race")
        n_threads = 6
        barrier = threading.Barrier(n_threads)
        results: list[AQ.PromotionResult | None] = []
        errors: list[Exception] = []
        lock = threading.Lock()

        def worker() -> None:
            try:
                barrier.wait(timeout=30)
                got = AQ.promote_next(HOST, start=False, emit=False)
                with lock:
                    results.append(got)
            except Exception as exc:  # noqa: BLE001 - 汇总后统一断言
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)

        assert not errors, f"并发提升报错（锁等待/事务失效）：{errors}"
        claimed = [r for r in results if r is not None]
        assert len(claimed) == 1, f"同一项被提升 {len(claimed)} 次：{claimed}"
        assert claimed[0].entry.id == entry.id
        row = _raw(env.flow, "SELECT state, attempts FROM avatar_queue WHERE id = ?",
                   (entry.id,))[0]
        assert row["state"] == AQ.QUEUE_PROMOTED
        assert int(row["attempts"]) == 1

    def test_promotion_uses_conditional_update(self):
        """做法对齐审批卡 ``consume_phase_approval``：条件 UPDATE + rowcount."""
        src = Path(AQ.__file__).read_text(encoding="utf-8")
        assert "WHERE id = ? AND state = ?" in src
        assert "rowcount" in src
        # 不在应用层做「先查后写」的竞态判断
        assert "BEGIN IMMEDIATE" in src


# ══════════════════════════════════════════════════════════════════════
# 验收 6 · 回归：未排队（未超限）时行为完全不变
# ══════════════════════════════════════════════════════════════════════

class TestCriterion5Regression:
    def test_below_limit_behaviour_unchanged(self, env):
        """未超限：准入照旧 applied，**不入队、不落库**、结束时不提升也不报错."""
        lim = _limits(per_agent=3)

        admitted = AV.acquire(HOST, session_id="s1", limits=lim, emit=False)
        assert admitted.outcome == AV.OUTCOME_APPLIED
        assert not admitted.queue_entry               # C2 只在推迟时给载荷
        assert AQ.enqueue_deferred(admitted) is None
        assert AQ.count_waiting(HOST) == 0
        assert AQ.pending(HOST) == []
        assert _raw(env.flow, "SELECT id FROM avatar_queue") == []

        out = AQ.end_incarnation(HOST, 1, limits=lim, emit=False)
        assert out.released is True
        assert out.promotion is None                  # 队列空 → 没有可提升的
        assert AQ.promote_next(HOST, emit=False) is None
        assert AV.count_active(HOST) == 0

    def test_enqueue_deferred_ignores_applied_and_noop(self, env):
        """只有 ``deferred`` 才排队：``applied`` / ``noop`` 一律 None."""
        lim = _limits(per_agent=1)

        applied = AV.acquire(HOST, session_id="s1", limits=lim, emit=False)
        assert applied.outcome == AV.OUTCOME_APPLIED
        assert AQ.enqueue_deferred(applied) is None

        suspended = AV.suspend(HOST, 1, limits=lim, emit=False)
        assert suspended.outcome == AV.OUTCOME_APPLIED
        assert AQ.enqueue_deferred(suspended) is None

        noop = AV.suspend(HOST, 1, limits=lim, emit=False)   # 已挂起 → 幂等 noop
        assert noop.outcome == AV.OUTCOME_NOOP
        assert AQ.enqueue_deferred(noop) is None

        assert AQ.count_waiting() == 0

    def test_deferred_without_payload_fails_loudly(self, env):
        """推迟却没有载荷 = 任务会静默消失 → fail loudly（绝不静默）."""
        class _Broken:
            outcome = AV.OUTCOME_DEFERRED
            queue_entry = None

        with pytest.raises(RuntimeError):
            AQ.enqueue_deferred(_Broken())

    def test_deferred_suspend_payload_round_trips(self, env):
        """C2 载荷 → 队列行，字段一一对应（suspend 的推迟也能落队列，不在挂起上限上丢任务）."""
        lim = _limits(per_agent=2, suspended=1)
        AV.acquire(HOST, session_id="s1", limits=lim, emit=False)
        AV.acquire(HOST, session_id="s2", story_id="story-2", limits=lim, emit=False)
        AV.suspend(HOST, 1, limits=lim, emit=False)              # 挂起 1 号（1/1）

        deferred = AV.suspend(HOST, 2, limits=lim, emit=False)   # 挂起上限满 → 推迟
        assert deferred.outcome == AV.OUTCOME_DEFERRED
        assert deferred.reason == AV.DEFER_SUSPENDED

        entry = AQ.enqueue_deferred(deferred)
        assert entry.kind == AV.QUEUE_KIND_SUSPEND
        assert entry.number == 2
        assert entry.story_id == "story-2"
        assert entry.session_id == "s2"
        assert entry.deferred_reason == AV.DEFER_SUSPENDED

        # 挂起上限放宽（配置驱动）→ 条目仍能被提升（任务没丢）
        promotion = AQ.promote_next(HOST, limits=_limits(per_agent=2, suspended=5),
                                    emit=False)
        assert promotion.started is True
        assert promotion.entry.incarnation_number == 2
        assert promotion.entry.state == AQ.QUEUE_PROMOTED
        assert AV.count_suspended(HOST) == 2

    def test_c3_does_not_touch_the_approval_path(self, env):
        """边界：C3 不碰 ``core/loop.py`` 的审批挂起路径，也不碰他人的桥接模块."""
        strings = _source_strings(Path(AQ.__file__))
        for forbidden in ("approval_requests", "core.loop", "_feishu_bridge",
                          "issue_phase_approvals"):
            for s in strings:
                assert forbidden not in s, f"C3 越界（命中 {forbidden!r}：{s!r}）"

    def test_locale_keys_exist_in_both_languages(self, env):
        """提升文案中英双语齐备，且文案里不出现「拒绝」（超限 = 回队列等待）."""
        def flatten(node, prefix=""):
            out: set[str] = set()
            if isinstance(node, dict):
                for k, v in node.items():
                    out |= flatten(v, f"{prefix}{k}.")
            else:
                out.add(prefix.rstrip("."))
            return out

        zh_text = (LOCALES_DIR / "zh.yaml").read_text(encoding="utf-8")
        en_text = (LOCALES_DIR / "en.yaml").read_text(encoding="utf-8")
        zh_data = yaml.safe_load(zh_text)
        zh, en = flatten(zh_data), flatten(yaml.safe_load(en_text))
        assert "avatar_queue.knock_reason" in zh and "avatar_queue.knock_reason" in en

        # 只看 avatar_queue 自己的文案；不要扫到文件后面的知识库等其他分组。
        section = json.dumps(zh_data["avatar_queue"], ensure_ascii=False)
        assert "拒绝" not in section, "上限/队列的文案里不许出现「拒绝」"
