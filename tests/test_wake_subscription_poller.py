"""wake 订阅宿主侧消费（0.5.0 · #317 4D）· Host-side wake subscription consumer.

覆盖卡片验收：

* 只消费本宿主 uid 的 ``mode=wake AND state=active`` 订阅；notify 订阅与别人的订阅不消费；
* glob（``event_types``）与 ``filters`` 匹配；
* ``paused`` 不醒且恢复追平；epoch reset 不重放；新订阅不从 0 重放（含 created_at 兜底）；
* 自触发（``actor_uid == subscriber_uid``）跳过；同一事件同一订阅只入队一次（``wake_seen``）；
* 忙时不唤醒不推进游标、空闲后合并成一次唤醒；``max_batch`` 上限；每次唤醒后冷却；
* 无落点告警重试且不降级；无 uid 时不启动（fail closed）；单轮异常不杀线程；
* 唤醒走**合成人类通道入站**进串行队列（id-only；不打汇总模式、不带 ``_flute_original``）；
* 联动：4B owner 授权创建的 wake 订阅被 4D 消费；4C 通知桥仍忽略 wake；
  非人类 Flute chat 带未知 ``wake`` 字段仍 context-only。
"""

from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import _flow_foundation_db as fx  # noqa: F401  (与其它 API 测试同一引导)
import pytest
from _api_world import World

import shepherd.flow.db as flow_db
from shepherd.gateway import wake_subscription_poller as wsp
from shepherd.gateway.wake_subscription_poller import (
    WakeSubscriptionPoller,
    build_wake_batch,
    render_wake_message,
    run_wake_subscription_poller,
)

FRAMEWORK_ROOT = Path(__file__).resolve().parents[1]
RUN_FEISHU_PY = FRAMEWORK_ROOT / "src" / "shepherd" / "gateway" / "run_feishu.py"
ADAPTER_PY = FRAMEWORK_ROOT / "src" / "shepherd" / "plugins" / "platforms" / "flute" / "adapter.py"

HOST = "agent-host"
OTHER = "agent-other"
PEER = "human-peer"
HUMAN = "ou_human_probe"
HOME = "chat-home-probe"
PROJECT = "P-1"
SUB_ID = "sub-1"


def _run(coro):
    return asyncio.run(coro)


class _Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def flow_db_file(tmp_path, monkeypatch):
    path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()
    return path


# ── 造数 ────────────────────────────────────────────────────────────────────


def _conn(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _add_sub(
    flow_path: str,
    sid: str = SUB_ID,
    *,
    subscriber: str = HOST,
    mode: str = "wake",
    state: str = "active",
    event_types: tuple[str, ...] = ("task.dispatched",),
    filters: dict | None = None,
    epoch: int = 1,
    created_at_ms: int = 1000,
    project: str = PROJECT,
) -> None:
    conn = _conn(flow_path)
    try:
        conn.execute(
            "INSERT INTO event_subscriptions (id, project_id, subscriber_uid, event_types,"
            " filters_json, mode, state, epoch, created_by, created_at_ms, updated_at_ms)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                sid,
                project,
                subscriber,
                json.dumps(list(event_types)),
                json.dumps(filters or {}, ensure_ascii=False),
                mode,
                state,
                epoch,
                "human-owner",
                created_at_ms,
                created_at_ms,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _add_event(
    flow_path: str,
    eid: int,
    action: str,
    *,
    project: str = PROJECT,
    actor: str = PEER,
    resource_type: str = "task",
    resource_id: str = "T-1",
    payload: dict | None = None,
    occurred_at_ms: int | None = None,
) -> int:
    conn = _conn(flow_path)
    try:
        conn.execute(
            "INSERT INTO domain_events (id, occurred_at_ms, actor_uid, action,"
            " resource_type, resource_id, project_id, payload_json)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                eid,
                occurred_at_ms if occurred_at_ms is not None else 1_700_000_000_000 + eid,
                actor,
                action,
                resource_type,
                resource_id,
                project,
                json.dumps(payload or {}, ensure_ascii=False),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return eid


def _add_created_event(
    flow_path: str, eid: int, sid: str, *, project: str = PROJECT, mode: str = "wake"
) -> int:
    return _add_event(
        flow_path,
        eid,
        "subscription.created",
        project=project,
        actor="human-owner",
        resource_type="subscription",
        resource_id=sid,
        payload={"subscriber_uid": HOST, "mode": mode, "state": "active", "epoch": 1},
    )


def _set_state(flow_path: str, sid: str, state: str) -> None:
    conn = _conn(flow_path)
    try:
        conn.execute("UPDATE event_subscriptions SET state=? WHERE id=?", (state, sid))
        conn.commit()
    finally:
        conn.close()


def _set_epoch(flow_path: str, sid: str, epoch: int) -> None:
    conn = _conn(flow_path)
    try:
        conn.execute("UPDATE event_subscriptions SET epoch=? WHERE id=?", (epoch, sid))
        conn.commit()
    finally:
        conn.close()


def _cursor_rows(flow_path: str) -> list[sqlite3.Row]:
    """读宿主状态库（与 flow.db 同目录的 wake.db）的游标行."""
    wake_path = wsp.default_wake_db_path(flow_path)
    if not Path(wake_path).exists():
        return []
    conn = _conn(wake_path)
    try:
        return list(conn.execute("SELECT * FROM wake_cursors ORDER BY subscription_id"))
    finally:
        conn.close()


def _seen_rows(flow_path: str) -> list[sqlite3.Row]:
    wake_path = wsp.default_wake_db_path(flow_path)
    conn = _conn(wake_path)
    try:
        return list(
            conn.execute(
                "SELECT * FROM wake_seen ORDER BY subscription_id, event_id"
            )
        )
    finally:
        conn.close()


def _rewind_cursor(flow_path: str, sid: str, cursor: int) -> None:
    wake_path = wsp.default_wake_db_path(flow_path)
    conn = _conn(wake_path)
    try:
        conn.execute(
            "UPDATE wake_cursors SET cursor_event_id=? WHERE subscription_id=?",
            (int(cursor), sid),
        )
        conn.commit()
    finally:
        conn.close()


def _drop_cursors(flow_path: str) -> None:
    wake_path = wsp.default_wake_db_path(flow_path)
    conn = _conn(wake_path)
    try:
        conn.execute("DELETE FROM wake_cursors")
        conn.commit()
    finally:
        conn.close()


def _poller(flow_path: str, *, subscriber: str = HOST, busy=False, clock=None, **kw):
    batches: list[dict] = []
    poller = WakeSubscriptionPoller(
        profile=subscriber,
        subscriber_uid=subscriber,
        flow_db_path=flow_path,
        wake=kw.pop("wake", batches.append),
        is_busy=(busy if callable(busy) else (lambda: busy)),
        cooldown=kw.pop("cooldown", 0.0),
        clock=clock or time.time,
        **kw,
    )
    return poller, batches


# ══════════════════════════════════════════════════════════════════════
# ① 只消费本宿主的 active wake 订阅 · 匹配 · 自触发 · 去重
# ══════════════════════════════════════════════════════════════════════


class TestScopeAndMatching:
    def test_only_own_active_wake_subscriptions_are_consumed(self, flow_db_file):
        """只消费本宿主 uid 的 wake 订阅：notify 订阅与别人的订阅一行都不碰."""
        # 本宿主的 wake 订阅（P-1）
        _add_sub(flow_db_file, "sub-own", subscriber=HOST, project="P-1")
        _add_created_event(flow_db_file, 1, "sub-own", project="P-1")
        _add_event(flow_db_file, 2, "task.dispatched", project="P-1")
        # 别人的 wake 订阅（P-2）
        _add_sub(flow_db_file, "sub-other", subscriber=OTHER, project="P-2")
        _add_created_event(flow_db_file, 3, "sub-other", project="P-2")
        _add_event(flow_db_file, 4, "task.dispatched", project="P-2", actor="human-x")
        # 本宿主的 notify 订阅（P-3）
        _add_sub(flow_db_file, "sub-notify", subscriber=HOST, mode="notify", project="P-3")
        _add_created_event(flow_db_file, 5, "sub-notify", project="P-3", mode="notify")
        _add_event(flow_db_file, 6, "task.dispatched", project="P-3")

        poller, batches = _poller(flow_db_file)
        assert _run(poller.poll_once()) == 1
        assert len(batches) == 1
        assert batches[0]["subscription_id"] == "sub-own"
        assert batches[0]["event_ids"] == [2]

        # 状态库只为 sub-own 建游标；notify / 别人的订阅没有行
        assert [r["subscription_id"] for r in _cursor_rows(flow_db_file)] == ["sub-own"]

    def test_event_types_glob_matches_actions(self, flow_db_file):
        _add_sub(flow_db_file, event_types=("task.*",))
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(flow_db_file, 2, "task.dispatched")
        _add_event(flow_db_file, 3, "story.updated", resource_type="story", resource_id="S-1")
        _add_event(flow_db_file, 4, "task.reassigned")

        poller, batches = _poller(flow_db_file)
        assert _run(poller.poll_once()) == 1
        assert batches[0]["event_ids"] == [2, 4]
        assert [item["event"] for item in batches[0]["events"]] == [
            "task.dispatched",
            "task.reassigned",
        ]

    def test_filters_resource_types_and_payload_exact_match(self, flow_db_file):
        _add_sub(
            flow_db_file,
            event_types=("task.*", "delivery.*"),
            filters={"resource_types": ["task"], "payload": {"to_uid": HOST}},
        )
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(flow_db_file, 2, "task.dispatched", payload={"to_uid": OTHER})
        _add_event(
            flow_db_file,
            3,
            "delivery.submitted",
            resource_type="delivery",
            resource_id="D-1",
            payload={"to_uid": HOST},
        )
        _add_event(flow_db_file, 4, "task.dispatched", payload={"to_uid": HOST})

        poller, batches = _poller(flow_db_file)
        assert _run(poller.poll_once()) == 1
        assert batches[0]["event_ids"] == [4]

    def test_self_trigger_events_are_skipped(self, flow_db_file):
        """``actor_uid == subscriber_uid`` 的状态变化不再叫醒自己；游标照常越过."""
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(flow_db_file, 2, "task.dispatched", actor=HOST)  # 自触发
        _add_event(flow_db_file, 3, "task.dispatched", actor=PEER)  # 别人触发

        poller, batches = _poller(flow_db_file)
        assert _run(poller.poll_once()) == 1
        assert [b["event_ids"] for b in batches] == [[3]]

    def test_duplicate_event_is_enqueued_only_once(self, flow_db_file):
        """``wake_seen`` + 确定性入队 key：重扫（甚至丢游标）也不重复入队."""
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(flow_db_file, 2, "task.dispatched")

        poller, batches = _poller(flow_db_file)
        assert _run(poller.poll_once()) == 1
        assert [r["event_id"] for r in _seen_rows(flow_db_file)] == [2]
        assert batches[0]["enqueue_key"] == f"wake-sub:{SUB_ID}:2"

        # 游标被回拨（模拟重放）⇒ wake_seen 挡住，不二次入队
        _rewind_cursor(flow_db_file, SUB_ID, 1)
        assert _run(poller.poll_once()) == 0
        assert len(batches) == 1

        # 连游标行都丢了 ⇒ 从 created 起重扫，同样被 wake_seen 挡住
        _drop_cursors(flow_db_file)
        assert _run(poller.poll_once()) == 0
        assert len(batches) == 1

    def test_id_only_batch_carries_no_state_body(self, flow_db_file):
        """唤醒内容 id-only：不带状态正文、不带可执行指令（醒来后重读权威状态）."""
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(
            flow_db_file,
            2,
            "task.dispatched",
            resource_id="T-7",
            payload={"note": "SENTINEL_BODY_请立刻执行", "to_uid": HOST},
        )

        poller, batches = _poller(flow_db_file)
        assert _run(poller.poll_once()) == 1
        batch = batches[0]
        dumped = json.dumps(batch, ensure_ascii=False)
        assert "SENTINEL_BODY" not in dumped
        allowed = {
            "event_id",
            "event",
            "project_id",
            "subscription_id",
            "issue_id",
            "task_id",
        }
        for item in batch["events"]:
            assert set(item) <= allowed
        assert batch["events"][0] == {
            "event_id": 2,
            "event": "task.dispatched",
            "project_id": PROJECT,
            "subscription_id": SUB_ID,
            "task_id": "T-7",
        }
        text = render_wake_message(batch)
        assert "SENTINEL_BODY" not in text
        assert "event_id=2" in text and "T-7" in text
        # 渲染文案明确告知「只带 id，醒来后重读权威状态」
        assert "重读权威状态" in text and "ids only" in text.lower()


# ══════════════════════════════════════════════════════════════════════
# ② 游标语义（对齐 4C）
# ══════════════════════════════════════════════════════════════════════


class TestCursorSemantics:
    def test_new_subscription_does_not_replay_from_zero(self, flow_db_file):
        """新订阅游标从 ``subscription.created`` 事件 id 起，不从 0 重放历史."""
        _add_event(flow_db_file, 1, "task.dispatched")  # 订阅之前
        _add_event(flow_db_file, 2, "task.dispatched")  # 订阅之前
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 3, SUB_ID)
        _add_event(flow_db_file, 4, "task.dispatched")

        poller, batches = _poller(flow_db_file)
        assert _run(poller.poll_once()) == 1
        assert [b["event_ids"] for b in batches] == [[4]]

    def test_new_subscription_falls_back_to_created_at_watermark(self, flow_db_file):
        """找不到 created 事件 ⇒ 用 ``created_at_ms`` 时刻项目水位（不漏旧事件）."""
        _add_event(flow_db_file, 1, "task.dispatched", occurred_at_ms=1000)
        _add_event(flow_db_file, 2, "task.dispatched", occurred_at_ms=3000)
        _add_sub(flow_db_file, created_at_ms=1500)

        poller, batches = _poller(flow_db_file)
        assert _run(poller.poll_once()) == 1
        assert [b["event_ids"] for b in batches] == [[2]]

    def test_paused_does_not_wake_and_resume_catches_up(self, flow_db_file):
        _add_sub(flow_db_file, state="paused")
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(flow_db_file, 2, "task.dispatched")

        poller, batches = _poller(flow_db_file)
        assert _run(poller.poll_once()) == 0
        assert batches == []
        row = _cursor_rows(flow_db_file)[0]
        assert int(row["cursor_event_id"]) == 1  # paused：游标不动

        _set_state(flow_db_file, SUB_ID, "active")
        assert _run(poller.poll_once()) == 1
        assert [b["event_ids"] for b in batches] == [[2]]  # 恢复后追平

    def test_epoch_reset_does_not_replay(self, flow_db_file):
        """epoch 变化按同 epoch ``subscription.cursor_reset`` 的 after_event_id 重置."""
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(flow_db_file, 2, "task.dispatched")
        poller, batches = _poller(flow_db_file)
        assert _run(poller.poll_once()) == 1
        assert batches[0]["event_ids"] == [2]

        _set_epoch(flow_db_file, SUB_ID, 2)
        _add_event(
            flow_db_file,
            3,
            "subscription.cursor_reset",
            resource_type="subscription",
            resource_id=SUB_ID,
            payload={"epoch": 2, "after_event_id": 3},
        )
        _add_event(flow_db_file, 4, "task.dispatched")

        assert _run(poller.poll_once()) == 1
        assert [b["event_ids"] for b in batches] == [[2], [4]]  # 不重放 reset 之前
        row = _cursor_rows(flow_db_file)[0]
        assert (int(row["epoch"]), int(row["cursor_event_id"])) == (2, 4)

    def test_epoch_bump_without_reset_event_keeps_cursor(self, flow_db_file):
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(flow_db_file, 2, "task.dispatched")
        poller, batches = _poller(flow_db_file)
        assert _run(poller.poll_once()) == 1

        _set_epoch(flow_db_file, SUB_ID, 2)
        _add_event(flow_db_file, 3, "task.dispatched")
        assert _run(poller.poll_once()) == 1
        assert [b["event_ids"] for b in batches] == [[2], [3]]
        row = _cursor_rows(flow_db_file)[0]
        assert (int(row["epoch"]), int(row["cursor_event_id"])) == (2, 3)


# ══════════════════════════════════════════════════════════════════════
# ③ 忙 / 合并 / 上限 / 冷却 / 无落点 / 无 uid / 异常不杀线程
# ══════════════════════════════════════════════════════════════════════


class TestBusyMergeCooldown:
    def test_busy_defers_then_merges_backlog_into_one_wake(self, flow_db_file):
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(flow_db_file, 2, "task.dispatched")
        _add_event(flow_db_file, 3, "task.dispatched")
        _add_event(flow_db_file, 4, "task.dispatched")

        poller, batches = _poller(flow_db_file, busy=True)
        assert _run(poller.poll_once()) == 0
        assert batches == [] and poller.deferred == 1
        assert int(_cursor_rows(flow_db_file)[0]["cursor_event_id"]) == 1  # 游标不推进

        poller.is_busy = lambda: False
        assert _run(poller.poll_once()) == 1
        assert len(batches) == 1
        assert batches[0]["event_ids"] == [2, 3, 4]  # 积压合并成一次
        assert batches[0]["count"] == 3
        assert batches[0]["enqueue_key"] == f"wake-sub:{SUB_ID}:4"
        assert poller.woken == 1

    def test_max_batch_splits_large_backlog(self, flow_db_file):
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 1, SUB_ID)
        for eid in range(2, 7):
            _add_event(flow_db_file, eid, "task.dispatched")

        poller, batches = _poller(flow_db_file, max_batch=2)
        assert _run(poller.poll_once()) == 1
        assert batches[-1]["event_ids"] == [2, 3]
        assert _run(poller.poll_once()) == 1
        assert batches[-1]["event_ids"] == [4, 5]
        assert _run(poller.poll_once()) == 1
        assert batches[-1]["event_ids"] == [6]
        assert _run(poller.poll_once()) == 0
        assert len(batches) == 3

    def test_cooldown_blocks_wake_until_window_passes(self, flow_db_file):
        clock = _Clock()
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(flow_db_file, 2, "task.dispatched")
        poller, batches = _poller(flow_db_file, clock=clock, cooldown=60)

        assert _run(poller.poll_once()) == 1
        _add_event(flow_db_file, 3, "task.dispatched")

        clock.advance(10)
        assert _run(poller.poll_once()) == 0
        assert len(batches) == 1
        assert int(_cursor_rows(flow_db_file)[0]["cursor_event_id"]) == 2  # 冷却：游标不动

        clock.advance(55)
        assert _run(poller.poll_once()) == 1
        assert batches[-1]["event_ids"] == [3]

    def test_wake_failure_keeps_cursor_and_retries(self, flow_db_file, capsys):
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(flow_db_file, 2, "task.dispatched")

        calls: list[dict] = []
        state = {"fail": True}

        def _wake(batch: dict) -> bool:
            calls.append(batch)
            if state["fail"]:
                raise RuntimeError("no landing chat")
            return True

        poller, _ = _poller(flow_db_file, wake=_wake)
        assert _run(poller.poll_once()) == 0
        assert poller.errors == 1 and len(calls) == 1
        out = capsys.readouterr().out
        assert "保留游标重试" in out and "no landing chat" in out
        assert int(_cursor_rows(flow_db_file)[0]["cursor_event_id"]) == 1  # 游标保留
        assert _seen_rows(flow_db_file) == []  # 没记 seen ⇒ 可以重试

        state["fail"] = False
        assert _run(poller.poll_once()) == 1
        assert len(calls) == 2 and poller.woken == 1
        assert [r["event_id"] for r in _seen_rows(flow_db_file)] == [2]

    def test_wake_returning_false_is_treated_as_not_delivered(self, flow_db_file):
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(flow_db_file, 2, "task.dispatched")

        poller, _ = _poller(flow_db_file, wake=lambda batch: False)
        assert _run(poller.poll_once()) == 0
        assert poller.errors == 1
        assert int(_cursor_rows(flow_db_file)[0]["cursor_event_id"]) == 1
        assert _seen_rows(flow_db_file) == []

    def test_no_uid_fails_closed(self, flow_db_file, capsys):
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(flow_db_file, 2, "task.dispatched")

        poller, batches = _poller(flow_db_file, subscriber="")
        assert _run(poller.poll_once()) == 0
        assert batches == [] and poller.alerts == 1
        out = capsys.readouterr().out
        assert "fail closed" in out and "不消费 wake 订阅" in out
        # 连状态库都不碰（不建 wake.db）
        assert not Path(wsp.default_wake_db_path(flow_db_file)).exists()
        # 告警只打一次（不刷屏），但每次跳过都计数
        assert _run(poller.poll_once()) == 0
        assert poller.alerts == 2
        assert capsys.readouterr().out.count("fail closed") == 0

    def test_run_loop_survives_a_failed_round(self, flow_db_file):
        """单轮异常不杀线程：异常被记录后循环继续下一轮."""
        poller, _ = _poller(flow_db_file, interval=0.01)
        stop = asyncio.Event()
        calls = {"n": 0}

        async def _flaky() -> int:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            stop.set()
            return 0

        poller.poll_once = _flaky  # type: ignore[method-assign]
        _run(asyncio.wait_for(poller.run(stop=stop), timeout=5))
        assert calls["n"] == 2
        assert poller.errors == 1

    def test_run_wake_subscription_poller_entry_runs_and_stops(self, flow_db_file):
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 1, SUB_ID)
        batches: list[dict] = []
        stop = asyncio.Event()

        async def _main() -> None:
            task = asyncio.create_task(
                run_wake_subscription_poller(
                    profile=HOST,
                    subscriber_uid=HOST,
                    flow_db_path=flow_db_file,
                    wake=batches.append,
                    is_busy=lambda: False,
                    interval=0.01,
                    cooldown=0,
                    stop=stop,
                )
            )
            await asyncio.sleep(0.05)
            _add_event(flow_db_file, 2, "task.dispatched")
            # 循环的 sleep 下限是 1s（与 knock poller 同一口径）⇒ 等它醒一次再停
            await asyncio.sleep(1.3)
            stop.set()
            await asyncio.wait_for(task, timeout=5)

        _run(_main())
        assert [b["event_ids"] for b in batches] == [[2]]


# ══════════════════════════════════════════════════════════════════════
# ④ 网关宿主胶水（run_feishu · 真函数 AST 提取）
# ══════════════════════════════════════════════════════════════════════

WAKE_GLUE_NAMES = (
    "_handoff_home_channel",
    "_handoff_human_user",
    "_handoff_landing",
    "_synthetic_wake_subscription_event",
    "_consume_wake_subscription",
)


def _wired_wake_glue():
    """AST 提取 run_feishu 的 wake 宿主胶水（**真函数**，落点解析链一起提）."""
    tree = ast.parse(RUN_FEISHU_PY.read_text(encoding="utf-8"))
    picked = [
        n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in WAKE_GLUE_NAMES
    ]
    assert [n.name for n in picked] == list(WAKE_GLUE_NAMES), (
        f"run_feishu 里少了 wake 胶水：{[n.name for n in picked]}"
    )
    module = ast.Module(body=picked, type_ignores=[])
    ast.fix_missing_locations(module)
    ns: dict = {"json": json, "_render_wake_message": render_wake_message}
    exec(compile(module, str(RUN_FEISHU_PY), "exec"), ns)  # noqa: S102 - 只执行本仓源码
    return ns


def _glue_ns(*, home: str = HOME, allowed: list[str] | None = None):
    ns = _wired_wake_glue()
    sent: list = []
    started: list = []
    ns.update(
        {
            "PROFILE": HOST,
            "_profile_config": {"deployment": {"home_channel": {"feishu_chat_id": home}}},
            "_get_allowed_users": lambda: list(allowed if allowed is not None else [HUMAN]),
            "_start_msg_worker": lambda: started.append(True),
            "_MSG_QUEUE": SimpleNamespace(put=lambda item: sent.append(item)),
        }
    )
    return ns, sent, started


class TestGatewayWiring:
    def test_start_consumer_has_a_real_call_site_and_wires_the_poller(self):
        src = RUN_FEISHU_PY.read_text(encoding="utf-8")
        tree = ast.parse(src)
        top_calls = [
            node.value.func.id
            for node in tree.body
            if isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
        ]
        assert "_start_wake_subscription_consumer" in top_calls, (
            "run_feishu 顶层必须调用 _start_wake_subscription_consumer()"
        )
        start = next(
            n
            for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_start_wake_subscription_consumer"
        )
        names = {n.id for n in ast.walk(start) if isinstance(n, ast.Name)}
        attrs = {n.attr for n in ast.walk(start) if isinstance(n, ast.Attribute)}
        assert "_run_wake_subscription_poller" in names
        assert "_consume_wake_subscription" in names and "_human_turn_pending" in names
        assert "_resolve_wake_host_uid" in names and "_default_wake_db_path" in names
        assert "Thread" in attrs and "daemon" in {n.arg for n in ast.walk(start) if isinstance(n, ast.keyword)}
        assert "from shepherd.gateway.wake_subscription_poller import" in src

    def test_consume_enqueues_synthetic_human_channel_inbound(self):
        """宿主胶水：合成入站进**串行队列**；打人类通道（本体）、id-only、不打 WAKE_KEY."""
        from shepherd.flow import summary_mode
        from shepherd.gateway.core import _inbound_channel, _system_waker

        ns, sent, started = _glue_ns()
        batch = build_wake_batch(
            SUB_ID,
            PROJECT,
            1,
            [
                {
                    "event_id": 2,
                    "event": "task.dispatched",
                    "project_id": PROJECT,
                    "subscription_id": SUB_ID,
                    "task_id": "T-1",
                }
            ],
        )
        assert ns["_consume_wake_subscription"](batch) is True
        assert started == [True], "必须先确保串行 worker 起着"
        assert len(sent) == 1
        raw, message_id, chat_id, sender = sent[0]
        assert chat_id == HOME
        assert message_id == f"wake-sub:{SUB_ID}:2"
        assert sender == {"sender_id": {"open_id": HUMAN}}

        msg = raw["event"]["message"]
        assert msg["message_id"] == f"wake-sub:{SUB_ID}:2"
        assert msg["chat_type"] == "p2p"
        text = json.loads(msg["content"])["text"]
        assert "event_id=2" in text and "task.dispatched" in text and SUB_ID in text

        # 唤醒的是本体：不打汇总模式标记；不带系统调度载荷（牧笛）
        assert summary_mode.WAKE_KEY not in raw
        assert "_flute_original" not in raw
        stub = SimpleNamespace(raw_payload=raw, chat_id=msg["chat_id"], platform="feishu")
        from shepherd.flow import avatar_lifecycle, avatar_wake

        assert _inbound_channel(stub) == avatar_lifecycle.CHANNEL_HUMAN
        assert _system_waker(stub) == "", "唤醒目标必须是本体，不得走分身通道"
        # 唤醒源白名单不变：没有订阅唤醒源（不得借订阅唤醒造分身）
        assert set(avatar_wake.VALID_WAKERS) == {
            avatar_wake.WAKER_THREAD,
            avatar_wake.WAKER_CRON,
            avatar_wake.WAKER_DELEGATION,
            avatar_wake.WAKER_FLUTE,
        }

    def test_consume_without_landing_warns_and_raises_for_retry(self):
        ns, sent, _ = _glue_ns(home="", allowed=[])
        batch = build_wake_batch(
            SUB_ID,
            PROJECT,
            1,
            [{"event_id": 5, "event": "task.dispatched", "project_id": PROJECT,
              "subscription_id": SUB_ID}],
        )
        with pytest.raises(RuntimeError):
            ns["_consume_wake_subscription"](batch)
        assert sent == []

    def test_no_landing_warns_retries_and_never_downgrades(self, flow_db_file, capsys):
        """无落点 ⇒ 告警 + 保留游标重试；配好落点后同一事件仍被唤醒（不丢弃）."""
        _add_sub(flow_db_file)
        _add_created_event(flow_db_file, 1, SUB_ID)
        _add_event(flow_db_file, 2, "task.dispatched")

        ns, sent, _ = _glue_ns(home="", allowed=[])
        poller, _ = _poller(flow_db_file, wake=ns["_consume_wake_subscription"])
        assert _run(poller.poll_once()) == 0
        out = capsys.readouterr().out
        assert "无法唤醒" in out and "保留游标重试" in out
        assert int(_cursor_rows(flow_db_file)[0]["cursor_event_id"]) == 1
        assert _seen_rows(flow_db_file) == []
        assert sent == []

        # 落点恢复 ⇒ 重试成功（事务没被静默丢弃、没降级成分身）
        ns["_profile_config"] = {"deployment": {"home_channel": {"feishu_chat_id": HOME}}}
        ns["_get_allowed_users"] = lambda: [HUMAN]
        assert _run(poller.poll_once()) == 1
        assert len(sent) == 1
        assert sent[0][1] == f"wake-sub:{SUB_ID}:2"

    def test_start_consumer_disabled_by_config(self, tmp_path, capsys):
        ns = _start_ns(tmp_path, deployment={"wake_subscriptions": {"enabled": False}})
        ns["_start_wake_subscription_consumer"]()
        assert ns["started"] == []
        assert "消费已关闭" in capsys.readouterr().out

    def test_knock_disabled_does_not_disable_wake_consumer(self, tmp_path):
        """``deployment.knock.enabled=false`` 不连带关闭 wake 订阅消费."""
        ns = _start_ns(tmp_path, deployment={"knock": {"enabled": False}})
        ns["_start_wake_subscription_consumer"]()
        assert len(ns["started"]) == 1
        assert ns["started"][0]["name"] == "wake-sub-consumer"
        assert ns["started"][0]["daemon"] is True

    def test_start_consumer_without_uid_does_not_start(self, tmp_path, capsys):
        ns = _start_ns(tmp_path, uid="")
        ns["_start_wake_subscription_consumer"]()
        assert ns["started"] == []
        out = capsys.readouterr().out
        assert "fail closed" in out and "不启动 wake 订阅消费" in out

    def test_start_consumer_reads_config_and_paths(self, tmp_path, capsys):
        """配置项与两条库路径被读进消费线程（替身 Thread 不跑 target ⇒ 以启动行取证）."""
        ns = _start_ns(
            tmp_path,
            uid=HOST,
            deployment={
                "wake_subscriptions": {
                    "enabled": True,
                    "poll_interval": 7,
                    "cooldown": 12,
                    "max_batch": 3,
                }
            },
        )
        ns["_start_wake_subscription_consumer"]()
        assert len(ns["started"]) == 1
        assert ns["started"][0]["name"] == "wake-sub-consumer"
        out = capsys.readouterr().out
        assert f"interval={7.0}s cooldown={12.0}s max_batch=3" in out
        assert f"flow_db={tmp_path / 'flow.db'}" in out
        assert f"wake_db={tmp_path / 'wake.db'}" in out

    def test_consumer_thread_target_is_the_loop(self, tmp_path):
        """threading.Thread(target=...) 收到的是那个会调 poller 的闭包（daemon=True）."""
        ns = _start_ns(tmp_path, uid=HOST)
        ns["_start_wake_subscription_consumer"]()
        started = ns["started"][0]
        assert callable(started["target"])
        assert started["daemon"] is True
        assert started["name"] == "wake-sub-consumer"
        # 真跑一次线程体：替身 poller 记录收到的形参，随后正常收尾
        started["target"]()
        cfg = ns["seen_cfg"]
        assert cfg["flow_db"] == str(tmp_path / "flow.db")
        assert cfg["wake_db"] == str(tmp_path / "wake.db")
        assert cfg["interval"] == 30.0 and cfg["cooldown"] == 60.0 and cfg["max_batch"] == 20

    def test_resolve_host_uid_uses_identity_authz_uid(self, monkeypatch):
        from shepherd import identity

        monkeypatch.setattr(identity, "authz_uid", lambda profile=None: "uid-from-authz")
        assert wsp.resolve_host_uid("any-profile") == "uid-from-authz"

        def _boom(profile=None):
            raise RuntimeError("identity db broken")

        monkeypatch.setattr(identity, "authz_uid", _boom)
        assert wsp.resolve_host_uid("any-profile") == ""  # fail closed


def _start_ns(tmp_path, *, uid: str = HOST, deployment: dict | None = None) -> dict:
    """执行 ``_start_wake_subscription_consumer`` 的替身命名空间（Thread 不真起）."""
    tree = ast.parse(RUN_FEISHU_PY.read_text(encoding="utf-8"))
    node = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_start_wake_subscription_consumer"
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)

    started: list[dict] = []
    seen_cfg: dict = {}

    class _FakeThread:
        def __init__(self, target=None, daemon=None, name=None):
            self.field = {"target": target, "daemon": daemon, "name": name}

        def start(self):
            started.append(self.field)

    flow_path = str(tmp_path / "flow.db")

    async def _poller(**kwargs):
        seen_cfg.update(
            flow_db=kwargs.get("flow_db_path"),
            wake_db=kwargs.get("wake_db_path"),
            interval=kwargs.get("interval"),
            cooldown=kwargs.get("cooldown"),
            max_batch=kwargs.get("max_batch"),
        )

    ns: dict = {
        "PROFILE": HOST,
        "_profile_config": {"deployment": deployment or {}},
        "_resolve_wake_host_uid": lambda profile: uid,
        "get_flow_db_path": lambda: flow_path,
        "_default_wake_db_path": wsp.default_wake_db_path,
        "_run_wake_subscription_poller": _poller,
        "_consume_wake_subscription": lambda batch: True,
        "_human_turn_pending": lambda: False,
        "asyncio": asyncio,
        # 线程体的 `time.sleep(5)` 不真等（否则这条用例拖 5s）
        "time": SimpleNamespace(sleep=lambda seconds: None),
        "threading": SimpleNamespace(Thread=_FakeThread),
        "started": started,
        "seen_cfg": seen_cfg,
    }
    exec(compile(module, str(RUN_FEISHU_PY), "exec"), ns)  # noqa: S102 - 只执行本仓源码
    return ns


# ══════════════════════════════════════════════════════════════════════
# ⑤ 联动：4B 创建 → 4D 消费；4C 仍忽略 wake；Flute 未知 wake 字段仍 context-only
# ══════════════════════════════════════════════════════════════════════

OWNER = "human-owner"
WORKER = "agent-worker"
PRJ = "prj-wake"
IDEM_HEADER = "Idempotency-Key"


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        w.add_project(PRJ, name="wake-link", project_key="WAKE")
        w.add_member(OWNER, "owner", project_id=PRJ)
        w.mint(OWNER, kind="human", label=OWNER)
        w.mint(WORKER, kind="agent", label=WORKER, owner_uid=OWNER)
        w.add_account(WORKER, kind="agent", status="active", owner_uid=OWNER)
        w.add_member(WORKER, "developer", project_id=PRJ)
        yield w
    finally:
        w.close()


class TestLinkage:
    def _owner_token(self, w: World) -> str:
        return w.mint(OWNER, kind="human", label=OWNER)

    def test_4b_owner_authorized_wake_subscription_is_consumed_by_4d(self, world):
        """4B：owner 授权创建 ``mode=wake`` 订阅 ⇒ 4D 宿主侧消费者按该订阅唤醒."""
        token = self._owner_token(world)
        response = world.app.handle(
            "POST",
            f"/v1/projects/{PRJ}/subscriptions",
            {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                IDEM_HEADER: "wake-link-1",
            },
            json.dumps(
                {
                    "subscriber_uid": WORKER,
                    "event_types": ["task.dispatched"],
                    "mode": "wake",
                }
            ).encode("utf-8"),
        )
        assert response.status == 201, response.payload
        sub = dict(response.payload)
        assert sub["mode"] == "wake" and sub["state"] == "active"
        assert sub["subscriber_uid"] == WORKER

        eid = world.add_event(
            "task.dispatched",
            resource_type="task",
            resource_id="T-9",
            project_id=PRJ,
            actor_uid=OWNER,
            payload={"to_uid": WORKER},
        )

        batches: list[dict] = []
        poller = WakeSubscriptionPoller(
            profile=WORKER,
            subscriber_uid=sub["subscriber_uid"],  # 等价 authz_uid(PROFILE) 解析结果
            flow_db_path=world.db_path,
            wake=batches.append,
            is_busy=lambda: False,
            cooldown=0,
        )
        assert _run(poller.poll_once()) == 1
        assert len(batches) == 1
        batch = batches[0]
        assert batch["subscription_id"] == sub["id"]
        assert batch["event_ids"] == [eid]
        assert batch["events"][0]["event"] == "task.dispatched"
        assert batch["events"][0]["task_id"] == "T-9"
        # 宿主状态库在 flow.db 同目录，且 flow.db 里没有被写 wake 表
        assert Path(wsp.default_wake_db_path(world.db_path)).exists()
        conn = _conn(world.db_path)
        try:
            tables = {
                r["name"]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        finally:
            conn.close()
        assert "wake_cursors" not in tables and "wake_seen" not in tables

    def test_4c_notify_bridge_still_ignores_wake_subscription(self, world, tmp_path):
        """4C 通知桥仍忽略 wake：不发消息、不为 wake 订阅建游标."""
        from shepherd.notify.bridge import BridgeConfig, run_once

        token = self._owner_token(world)
        response = world.app.handle(
            "POST",
            f"/v1/projects/{PRJ}/subscriptions",
            {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                IDEM_HEADER: "wake-link-2",
            },
            json.dumps(
                {"subscriber_uid": WORKER, "event_types": ["task.dispatched"], "mode": "wake"}
            ).encode("utf-8"),
        )
        assert response.status == 201, response.payload
        world.add_event(
            "task.dispatched",
            resource_type="task",
            resource_id="T-9",
            project_id=PRJ,
            actor_uid=OWNER,
            payload={"to_uid": WORKER},
        )

        cfg = BridgeConfig(
            flow_db=world.db_path,
            identity_db=str(tmp_path / "identity.db"),
            flute_url="http://127.0.0.1:9",
            flute_token="t",
            state_db=str(tmp_path / "notify.db"),
        )
        report = run_once(cfg)
        assert report.sent == 0 and report.failed == 0
        conn = _conn(cfg.state_db)
        try:
            rows = conn.execute("SELECT * FROM subscription_cursors").fetchall()
        finally:
            conn.close()
        assert rows == [], "通知桥不得为 wake 订阅建游标"

    def test_unknown_wake_field_on_non_human_flute_chat_stays_context_only(
        self, monkeypatch, tmp_path
    ):
        """非人类 Flute chat 带未知 ``wake`` 字段 ⇒ 仍 context-only（进上下文、不回话）."""
        import shepherd.plugins.platforms.flute.adapter as flute_adapter
        from shepherd.plugins.platforms.flute.adapter import FluteAdapter

        # ① 判据 B 唯一出处：chat 看发送方 kind；与未知字段无关
        assert flute_adapter.suppress_reply_for("chat", "agent") is True
        assert flute_adapter.suppress_reply_for("chat", "human") is False
        # ② 适配器源码里不得新增一个按 wake 字段触发回合的入口（D6 边界）
        src = ADAPTER_PY.read_text(encoding="utf-8")
        assert 'data.get("wake")' not in src
        assert "data['wake']" not in src and 'data["wake"]' not in src

        # ③ 驱动真 `_connect_ws`：带未知 wake 字段的 agent chat 仍 dispatched+suppress_reply
        monkeypatch.setattr(flute_adapter, "_INBOUND_AUDIT", None)
        monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit.db"))

        class _FakeWS:
            def __init__(self, frames):
                self._frames = list(frames)
                self.sent = []

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self._frames:
                    raise StopAsyncIteration
                return self._frames.pop(0)

            async def send(self, payload):
                self.sent.append(payload)

        class _FakeConnect:
            def __init__(self, ws):
                self._ws = ws

            def __call__(self, *args, **kwargs):
                return self

            async def __aenter__(self):
                return self._ws

            async def __aexit__(self, *exc):
                return False

        agent = "shepherd:muyangren"
        peer = "shepherd:agent-b"

        async def _main():
            frames = [
                json.dumps(
                    {
                        "id": 7001,
                        "sender": peer,
                        "channel_id": f"dm:{agent}:{peer}",
                        "content": "just fyi",
                        "type": "chat",
                        "sender_kind": "agent",
                        "wake": True,
                        "conversation_id": "conv-wake",
                        "dm": True,
                    }
                )
            ]
            ws = _FakeWS(frames)
            monkeypatch.setattr(
                flute_adapter, "_ws_lib", type("L", (), {"connect": _FakeConnect(ws)})
            )
            adapter = FluteAdapter(
                endpoint="http://127.0.0.1:8999", agent_id=agent, flute_token="t"
            )
            adapter._running = True
            received: list = []

            async def _collect(m):
                received.append(m)

            adapter.on_message(_collect)
            await adapter._connect_ws()
            return received

        received = _run(_main())
        assert len(received) == 1, "chat 必须进上下文（判据 A）"
        assert received[0].suppress_reply is True, "非人类 chat 仍是 context-only（不回话）"
        # ④ 投递侧（真 `_flute_reply_disposition`）据此不回投
        tree = ast.parse(RUN_FEISHU_PY.read_text(encoding="utf-8"))
        node = next(
            n
            for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_flute_reply_disposition"
        )
        mod = ast.Module(body=[node], type_ignores=[])
        ast.fix_missing_locations(mod)
        fns: dict = {}
        exec(compile(mod, str(RUN_FEISHU_PY), "exec"), fns)  # noqa: S102
        suppressed, _why = fns["_flute_reply_disposition"](
            "chat", f"flute:{peer}", received[0].suppress_reply
        )
        assert suppressed is True
