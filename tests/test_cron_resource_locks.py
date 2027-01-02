"""0.10.0 · #123 —— 命名资源锁（``cron_resource_locks``）单测。

覆盖 docs/design/scheduling.md「命名资源锁」：

- 互斥：同名锁同时只有一个持有者（第二方 ``acquire`` ⇒ ``ResourceLockBusy``）；
- 过期恢复：``expires_at <= now`` 的行可被条件回收（崩溃 / 重启后仍正确）；
- 多锁原子：任一名被活跃持有 ⇒ 事务回滚，全部不获取（全有或全无）；
- 续期 / 绑定 / 释放 / 清理；
- TTL = ``max(120, timeout_seconds + 60)``。

DB 用每例独立的临时 ``runtime.db``（不碰 ``$SHEPHERD_HOME``）。
"""

from __future__ import annotations

import pytest

from shepherd.cron import resource_locks as RL
from shepherd.cron import storage as ST


# ── fixtures ──────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _runtime_db(monkeypatch, tmp_path):
    """每例一份独立 runtime.db（``ensure_schema`` 建表 + 自愈列）。"""
    runtime = tmp_path / "runtime.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    ST.ensure_schema()
    yield runtime


def _rows() -> list[dict]:
    with ST._tx() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM cron_resource_locks").fetchall()]


def _count() -> int:
    with ST._tx() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM cron_resource_locks").fetchone()[0])


# ── TTL ───────────────────────────────────────────────────────


class TestLockTtl:

    def test_ttl_has_floor_of_two_minutes(self):
        assert RL.lock_ttl_seconds(10) == 120
        assert RL.lock_ttl_seconds(0) == 120
        assert RL.lock_ttl_seconds(-5) == 120

    def test_ttl_is_timeout_plus_margin(self):
        assert RL.lock_ttl_seconds(600) == 660
        assert RL.lock_ttl_seconds("300") == 360

    def test_ttl_defaults_when_timeout_missing_or_bad(self):
        assert RL.lock_ttl_seconds(None) == 660
        assert RL.lock_ttl_seconds("nope") == 660


# ── 获取 / 互斥 ───────────────────────────────────────────────


class TestAcquire:

    def test_acquire_inserts_rows_and_returns_sorted_names(self):
        now = 1_000_000.0
        got = RL.acquire("job-a", ["gpu", "db", "db"], "lock:a:1", 300, now=now)
        assert got == ["db", "gpu"]
        rows = {r["name"]: r for r in _rows()}
        assert set(rows) == {"db", "gpu"}
        assert rows["db"]["holder"] == "lock:a:1"
        assert rows["db"]["job_id"] == "job-a"
        assert rows["db"]["holder_run_id"] is None
        assert rows["db"]["expires_at"] == now + 300

    def test_acquire_without_names_is_noop(self):
        assert RL.acquire("job-a", [], "lock:a:1", 300, now=1.0) == []
        assert _count() == 0

    def test_second_holder_gets_busy_with_conflict_details(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["db"], "lock:a:1", 300, now=now)
        RL.bind_holder("lock:a:1", "run-a")

        with pytest.raises(RL.ResourceLockBusy) as exc:
            RL.acquire("job-b", ["db"], "lock:b:1", 300, now=now + 10)
        conflicts = exc.value.conflicts
        assert len(conflicts) == 1
        assert conflicts[0]["name"] == "db"
        assert conflicts[0]["job_id"] == "job-a"
        assert conflicts[0]["holder_run_id"] == "run-a"
        assert conflicts[0]["expires_at"] == now + 300
        # 持有者未被顶替
        assert _rows()[0]["holder"] == "lock:a:1"

    def test_unrelated_names_do_not_conflict(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["db"], "lock:a:1", 300, now=now)
        assert RL.acquire("job-b", ["gpu"], "lock:b:1", 300, now=now) == ["gpu"]
        assert _count() == 2

    def test_expired_lock_is_recovered_by_condition(self):
        """崩溃 / 被 kill 后：TTL 过期即可被另一个任务条件回收（不靠进程内状态）。"""
        now = 1_000_000.0
        RL.acquire("job-a", ["db"], "lock:a:1", 300, now=now)
        with pytest.raises(RL.ResourceLockBusy):
            RL.acquire("job-b", ["db"], "lock:b:1", 300, now=now + 299)

        # expires_at <= now ⇒ 条件回收，新持有者拿到锁
        assert RL.acquire("job-b", ["db"], "lock:b:1", 300, now=now + 300) == ["db"]
        row = _rows()[0]
        assert row["holder"] == "lock:b:1" and row["job_id"] == "job-b"
        assert row["holder_run_id"] is None  # 新持有者还没建 run
        assert row["expires_at"] == now + 600

    def test_multi_lock_is_all_or_nothing(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["db"], "lock:a:1", 300, now=now)

        with pytest.raises(RL.ResourceLockBusy) as exc:
            RL.acquire("job-b", ["api", "db", "gpu"], "lock:b:1", 300, now=now)
        assert {c["name"] for c in exc.value.conflicts} == {"db"}
        # 事务回滚：api / gpu 这一半没有留下
        assert {r["name"] for r in _rows()} == {"db"}
        assert RL.active_for(["api", "gpu"], now=now) == []

    def test_partial_conflict_reports_every_held_name(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["a1"], "lock:a:1", 300, now=now)
        RL.acquire("job-c", ["c1"], "lock:c:1", 300, now=now)
        with pytest.raises(RL.ResourceLockBusy) as exc:
            RL.acquire("job-b", ["a1", "b1", "c1"], "lock:b:1", 300, now=now)
        assert {c["name"] for c in exc.value.conflicts} == {"a1", "c1"}
        assert "b1" not in {r["name"] for r in _rows()}

    def test_no_deadlock_when_two_jobs_want_same_pair_in_different_order(self):
        """按名排序获取 ⇒ 同对锁不存在交叉半持的死锁。"""
        now = 1_000_000.0
        RL.acquire("job-a", ["x", "y"], "lock:a:1", 300, now=now)
        with pytest.raises(RL.ResourceLockBusy):
            RL.acquire("job-b", ["y", "x"], "lock:b:1", 300, now=now)
        assert {r["name"]: r["holder"] for r in _rows()} == {"x": "lock:a:1", "y": "lock:a:1"}


# ── 绑定 / 续期 / 释放 / 清理 ─────────────────────────────────


class TestLifecycle:

    def test_bind_holder_sets_run_id(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["db", "gpu"], "lock:a:1", 300, now=now)
        assert RL.bind_holder("lock:a:1", "run-a") == 2
        assert {r["holder_run_id"] for r in _rows()} == {"run-a"}
        assert RL.bind_holder("lock:a:1", None) == 0
        assert RL.bind_holder("lock:other", "run-x") == 0

    def test_renew_extends_only_unexpired_rows(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["db", "gpu"], "lock:a:1", 300, now=now)
        assert RL.renew("lock:a:1", 600, now=now + 100) == 2
        assert {r["expires_at"] for r in _rows()} == {now + 100 + 600}

        # 过期后不能再续（已被条件回收的语义）
        assert RL.renew("lock:a:1", 600, now=now + 5000) == 0
        # 别人的令牌续不到
        assert RL.renew("lock:other", 600, now=now + 100) == 0

    def test_release_deletes_only_holders_rows(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["db", "gpu"], "lock:a:1", 300, now=now)
        RL.acquire("job-b", ["api"], "lock:b:1", 300, now=now)
        assert RL.release("lock:a:1") == 2
        assert {r["name"] for r in _rows()} == {"api"}
        assert RL.release("lock:a:1") == 0

    def test_cleanup_removes_only_expired(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["old"], "lock:a:1", 60, now=now)
        RL.acquire("job-b", ["fresh"], "lock:b:1", 600, now=now)
        assert RL.cleanup(now=now + 120) == 1
        assert {r["name"] for r in _rows()} == {"fresh"}

    def test_active_for_filters_names_and_expiry(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["db", "gpu"], "lock:a:1", 300, now=now)
        RL.bind_holder("lock:a:1", "run-a")
        active = RL.active_for(["db", "api"], now=now + 10)
        assert [r["name"] for r in active] == ["db"]
        assert active[0]["holder"] == "lock:a:1"
        assert active[0]["holder_run_id"] == "run-a"
        assert active[0]["job_id"] == "job-a"
        assert RL.active_for(["db"], now=now + 999) == []
        assert [r["name"] for r in RL.active_for(now=now)] == ["db", "gpu"]

    def test_active_for_job_returns_holders_locks(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["db"], "lock:a:1", 300, now=now)
        RL.acquire("job-b", ["gpu"], "lock:b:1", 300, now=now)
        assert [r["name"] for r in RL.active_for_job("job-a")] == ["db"]
        assert RL.active_for_job("job-none") == []


# ── 僵尸清理（按 job / run 条件删）───────────────────────────


class TestReleaseForJob:

    def test_releases_unbound_rows_of_that_job(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["db"], "lock:a:1", 300, now=now)
        assert RL.release_for_job("job-a") == 1
        assert _count() == 0

    def test_releases_rows_bound_to_the_zombie_run(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["db"], "lock:a:1", 300, now=now)
        RL.bind_holder("lock:a:1", "run-zombie")
        assert RL.release_for_job("job-a", holder_run_id="run-zombie") == 1
        assert _count() == 0

    def test_does_not_touch_new_holder_or_other_jobs(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["db"], "lock:a:1", 300, now=now)
        RL.bind_holder("lock:a:1", "run-new")
        RL.acquire("job-b", ["gpu"], "lock:b:1", 300, now=now)
        RL.bind_holder("lock:b:1", "run-b")

        assert RL.release_for_job("job-a", holder_run_id="run-old") == 0
        assert RL.release_for_job("job-c", holder_run_id="run-new") == 0
        assert {r["name"]: r["holder"] for r in _rows()} == {"db": "lock:a:1", "gpu": "lock:b:1"}

    def test_without_run_id_only_unbound_rows_are_removed(self):
        now = 1_000_000.0
        RL.acquire("job-a", ["db", "gpu"], "lock:a:1", 300, now=now)
        RL.bind_holder("lock:a:1", "run-a")
        assert RL.release_for_job("job-a") == 0
        assert _count() == 2
