"""群话题上下文验收 · Group-topic context: 回填接线 / 缺口标注 / 2 秒降级.

设计依据：``docs/design/topic-sync.md``（§六 开关与接线）。

本文件断言的验收（卡片「接线：lane 入口同步 + 【发言人】上下文 + 2s 降级」）：

  1. ⭐ 话题内 10 条（其中 3 条 @）：处理到第 4 次 @ 时，上下文里**十条一条不少**、
     且**一条不重**（回填不重写管线已经写过的 @ 消息）；
  2. ⭐ 上下文渲染带发言人：``【张三】内容``（assistant 行不加）；
  3. ⭐ 同步超时（2 秒预算）**不阻塞**：返回「更早消息未纳入」提示，用库内已有历史；
  4. ⭐ 同步失败同样降级：``ok=False`` 的分类进提示，一条都不落库、游标不动；
  5. ⭐ ``truncated=1`` 时上下文如实标注「更早消息未纳入」；进程重启后仍从库里读到；
  6. ⭐ 开关关 ⇒ **回到现状**：不拉历史、不写库、不加任何标注；
  7. 私聊 / 无话题 ⇒ 零动作（``''`` 话题直接返回）。

边界：fake client 注入 **零网络**；临时 ``runtime.db``（``SHEPHERD_RUNTIME_DB_PATH``），
不接生产网关、不碰生产库。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from shepherd.gateway import group_context as GC
from shepherd.gateway import project_binding
from shepherd.gateway import topic_sync as TS
from shepherd.gateway.core import SessionManager, _with_speaker
from shepherd.gateway.feishu_thread import (
    ThreadMessagePage,
    ThreadPermissionError,
)

PROFILE = "agent-under-test"
CHAT_ID = "chat-group-1"
TOPIC_ID = "omt-topic-1"
PROJECT_ID = "project-1"


# ── fixtures / helpers ───────────────────────────────────────────────


@pytest.fixture()
def runtime(tmp_path, monkeypatch):
    """临时 runtime.db（真实会话/消息表）+ 群 → 项目绑定。"""
    path = tmp_path / "runtime.db"
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(path))
    manager = SessionManager(db_path=str(path), ttl=3600)
    manager.ensure_schema()
    project_binding.ensure_schema(str(path))
    project_binding.bind(CHAT_ID, PROJECT_ID, bound_by="tester")
    GC.reset()
    yield path, manager
    GC.reset()


@pytest.fixture()
def enabled(monkeypatch):
    """打开 ``gateway.topic_sync.enabled``（默认值与真实读取都要能覆盖）。"""
    monkeypatch.setattr(TS, "enabled", lambda agent="": True)
    return True


def _msg(
    mid: str,
    ts: int,
    text: str,
    *,
    sender: str = "ou_alice",
    name: str = "张三",
    sender_type: str = "user",
) -> dict:
    """归一化后的消息视图（与 ``feishu_thread.normalize_thread_message`` 同形）。"""
    return {
        "message_id": mid,
        "thread_id": TOPIC_ID,
        "root_id": mid,
        "create_time": ts,
        "text": text,
        "deleted": False,
        "msg_type": "text",
        "sender": {"id": sender, "sender_type": sender_type, "name": name},
        "body": {"content": "{}"},
    }


def _topic(n: int, *, start_ts: int = 1_700_000_000) -> list[dict]:
    """``n`` 条消息，**新 → 旧**（与 ``sort=ByCreateTimeDesc`` 一致）。"""
    return [
        _msg(
            f"om_{n - i}",
            start_ts + (n - i),
            f"第 {n - i} 条",
            sender="ou_alice" if (n - i) % 2 else "ou_bob",
            name="张三" if (n - i) % 2 else "李四",
        )
        for i in range(n)
    ]


class FakeThreadClient:
    """``list_thread_messages`` 的 fake：按 ``page_token`` 切页，可延迟 / 可失败。"""

    def __init__(self, messages: list[dict], *, delay: float = 0.0, exc=None):
        self.messages = list(messages)
        self.calls: list[dict] = []
        self.delay = delay
        self.exc = exc

    async def list_thread_messages(
        self, thread_id, page_size=50, sort="ByCreateTimeDesc", page_token=None
    ) -> ThreadMessagePage:
        self.calls.append(
            {
                "thread_id": thread_id,
                "page_size": page_size,
                "sort": sort,
                "page_token": page_token,
            }
        )
        if self.delay:
            import asyncio

            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        start = int(str(page_token).split(":")[1]) if page_token else 0
        size = max(1, min(int(page_size), 50))
        chunk = self.messages[start : start + size]
        has_more = start + size < len(self.messages)
        return ThreadMessagePage(
            messages=chunk,
            has_more=has_more,
            next_page_token=f"p:{start + size}" if has_more else "",
            requested_page_token=str(page_token or ""),
        )


def _rows(path: Path) -> list[dict]:
    """按 ``(created_at, id)`` 正序回读会话消息（= 上下文组装看到的顺序）。

    ``origin`` / 发言人列由写入路径惰性补（老库缺列时不该让断言失败）⇒
    按列存在性取值；空库没有 ``messages`` 表时返回空列表。
    """
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
        except sqlite3.Error:
            return []
        if not cols:
            return []

        def col(name: str) -> str:
            return name if name in cols else f"'' AS {name}"

        rows = conn.execute(
            "SELECT session_id, role, content, "
            f"{col('sender_id')}, {col('sender_name')}, {col('origin')} "
            "FROM messages ORDER BY created_at ASC, id ASC"
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _save(path: Path, manager: SessionManager, session_id: str, text: str) -> None:
    """模拟管线自己落库一条 @ 消息（带发言人）。"""
    manager.save_message(
        session_id,
        "user",
        text,
        origin="feishu",
        sender_id="ou_alice",
        sender_name="张三",
        sender_type="user",
    )


# ── 1. 验收主线：10 条话题（3 条 @）→ 第 4 次 @ 上下文齐全 ──────────────


def test_thread_id_reaches_the_client(runtime, enabled):
    """根消息的会话键是 ``om_…``，但传给 thread 客户端的必须是原生 ``omt_…``。"""
    path, manager = runtime
    session_id = manager.get_or_create(
        user_id="user-1",
        chat_id=CHAT_ID,
        chat_type="group",
        profile_id=PROFILE,
        topic_id=TOPIC_ID,
        project_id=PROJECT_ID,
    )
    _save(path, manager, session_id, "话题根消息")
    client = FakeThreadClient(_topic(2))

    GC.sync_for_lane(
        TOPIC_ID,
        chat_id=CHAT_ID,
        thread_id="omt_native_thread",
        profile_id=PROFILE,
        session_manager=manager,
        exclude_message_ids=("om_2",),
        client=client,
    )

    assert client.calls[0]["thread_id"] == "omt_native_thread"


def test_fourth_mention_sees_whole_topic_once(runtime, enabled):
    """前三轮 @ 已处理（一条 @ 建会话，两条回填），第 4 轮看到整段话题且不重复。

    时间线按**真实到达顺序**摆：每轮 @ 到达时话题只长到那一刻 —— 回填看到的是
    「当时已经说过的话」，不是把未来的消息提前塞进来。
    """
    path, manager = runtime
    # 话题里的 3 条 @：om_3 / om_6 / om_9；本轮是第 4 次 @（om_11，刚刚到达）

    # ── 第 1 次 @（om_3）：会话还不存在 ⇒ 不拉历史（也没有可落库的会话） ──
    client1 = FakeThreadClient(_topic(3))
    assert (
        GC.sync_for_lane(
            TOPIC_ID,
            chat_id=CHAT_ID,
            profile_id=PROFILE,
            session_manager=manager,
            exclude_message_ids=("om_3",),
            client=client1,
        )
        == ""
    )
    assert client1.calls == []
    session_id = manager.get_or_create(
        user_id="user-1",
        chat_id=CHAT_ID,
        chat_type="group",
        profile_id=PROFILE,
        topic_id=TOPIC_ID,
        project_id=PROJECT_ID,
    )
    _save(path, manager, session_id, "第 3 条")

    # ── 第 2 次 @（om_6）：首次同步把 om_1..om_6 补进来，跳过管线写过的 om_3/om_6 ──
    client2 = FakeThreadClient(_topic(6))
    assert (
        GC.sync_for_lane(
            TOPIC_ID,
            chat_id=CHAT_ID,
            profile_id=PROFILE,
            session_manager=manager,
            exclude_message_ids=("om_6",),
            client=client2,
        )
        == ""
    )
    assert len(client2.calls) == 1
    _save(path, manager, session_id, "第 6 条")

    # ── 第 3 次 @（om_9）：已有游标 ⇒ 增量，命中 om_6 即停（只多 7/8 两条） ──
    client3 = FakeThreadClient(_topic(9))
    assert (
        GC.sync_for_lane(
            TOPIC_ID,
            chat_id=CHAT_ID,
            profile_id=PROFILE,
            session_manager=manager,
            exclude_message_ids=("om_9",),
            client=client3,
        )
        == ""
    )
    _save(path, manager, session_id, "第 9 条")

    # ── 第 4 次 @（om_11）：此时上下文应包含整段话题（om_1..om_10） ──
    newer = _msg("om_11", 1_700_000_011, "第 11 条")  # 本轮这条（管线自己写）
    client4 = FakeThreadClient([newer, *_topic(10)])
    notice = GC.sync_for_lane(
        TOPIC_ID,
        chat_id=CHAT_ID,
        profile_id=PROFILE,
        session_manager=manager,
        exclude_message_ids=("om_11",),
        client=client4,
    )
    assert notice == ""
    _save(path, manager, session_id, "第 11 条")

    rows = _rows(path)
    contents = [r["content"] for r in rows]
    # 十条话题消息一条不少……
    for i in range(1, 11):
        assert f"第 {i} 条" in contents, f"缺第 {i} 条"
    # ……且一条不重（回填没有把管线写过的 @ 再写一遍），本轮 om_11 也在
    assert len(contents) == len(set(contents)) == 11

    history_rows = manager.load_messages(session_id)
    rendered = [_with_speaker(row)["content"] for row in history_rows]
    assert "【张三 · ou_alice】第 1 条" in rendered
    assert "【李四 · ou_bob】第 2 条" in rendered


# ── 2. 缺口标注：超时 / 失败 / 截断 ───────────────────────────────────


def test_timeout_degrades_to_existing_history(runtime, enabled):
    """同步超过 2 秒预算 ⇒ 中止、提示如实、已有历史照常用（不阻塞）。"""
    path, manager = runtime
    session_id = manager.get_or_create(
        user_id="user-1",
        chat_id=CHAT_ID,
        chat_type="group",
        profile_id=PROFILE,
        topic_id=TOPIC_ID,
        project_id=PROJECT_ID,
    )
    _save(path, manager, session_id, "已入库的一句")
    client = FakeThreadClient(_topic(10), delay=0.5)

    started = time.monotonic()
    notice = GC.sync_for_lane(
        TOPIC_ID,
        chat_id=CHAT_ID,
        profile_id=PROFILE,
        session_manager=manager,
        exclude_message_ids=("om_x",),
        timeout=0.05,
        client=client,
    )
    elapsed = time.monotonic() - started

    assert "更早消息未纳入" in notice
    assert "秒" in notice
    assert elapsed < 0.4, f"超时预算没生效（{elapsed:.3f}s）"
    # 超时 ⇒ 一条都没写（整批不落），库内已有历史继续用
    assert [r["content"] for r in _rows(path)] == ["已入库的一句"]
    state = TS.get_state(TOPIC_ID)
    assert state is None or state.last_message_id == ""



def test_failure_degrades_with_classified_notice(runtime, enabled):
    """权限失败（230027 一类）⇒ ``ok=False`` 的分类进提示，不抛、不写、不动游标。"""
    path, manager = runtime
    manager.get_or_create(
        user_id="user-1",
        chat_id=CHAT_ID,
        chat_type="group",
        profile_id=PROFILE,
        topic_id=TOPIC_ID,
        project_id=PROJECT_ID,
    )
    client = FakeThreadClient([], exc=ThreadPermissionError("mock 230027"))

    notice = GC.sync_for_lane(
        TOPIC_ID,
        chat_id=CHAT_ID,
        profile_id=PROFILE,
        session_manager=manager,
        exclude_message_ids=("om_1",),
        client=client,
    )

    assert "更早消息未纳入" in notice
    assert "permission" in notice
    assert _rows(path) == []
    state = TS.get_state(TOPIC_ID)
    assert state is None or state.last_message_id == ""


def test_truncated_budget_is_annotated_and_survives_restart(runtime, enabled):
    """页数用尽 ⇒ 提示「更早消息未纳入」；进程内记忆清空后仍能从库里读回。"""
    path, manager = runtime
    manager.get_or_create(
        user_id="user-1",
        chat_id=CHAT_ID,
        chat_type="group",
        profile_id=PROFILE,
        topic_id=TOPIC_ID,
        project_id=PROJECT_ID,
    )
    client = FakeThreadClient(_topic(260))  # 首次预算 4 页 = 200 条

    notice = GC.sync_for_lane(
        TOPIC_ID,
        chat_id=CHAT_ID,
        profile_id=PROFILE,
        session_manager=manager,
        exclude_message_ids=("om_260",),
        client=client,
    )

    assert "更早消息未纳入" in notice
    assert len(_rows(path)) == 199  # 200 条里 om_260 被排除
    state = TS.get_state(TOPIC_ID)
    assert state is not None and state.truncated is True


    GC.reset()  # ≈ 进程重启：进程内记忆没了
    assert "更早消息未纳入" in GC.notice_for(TOPIC_ID, agent=PROFILE)


# ── 3. 开关关 / 无话题 ⇒ 回到现状 ────────────────────────────────────


def test_disabled_flag_is_a_no_op(runtime, monkeypatch):
    """开关关 ⇒ 不拉历史、不写库、不加标注（连提示文本也不加）。"""
    path, manager = runtime
    manager.get_or_create(
        user_id="user-1",
        chat_id=CHAT_ID,
        chat_type="group",
        profile_id=PROFILE,
        topic_id=TOPIC_ID,
        project_id=PROJECT_ID,
    )
    monkeypatch.setattr(TS, "enabled", lambda agent="": False)
    client = FakeThreadClient(_topic(10))

    notice = GC.sync_for_lane(
        TOPIC_ID,
        chat_id=CHAT_ID,
        profile_id=PROFILE,
        session_manager=manager,
        exclude_message_ids=("om_10",),
        client=client,
    )

    assert notice == ""
    assert client.calls == []
    assert _rows(path) == []
    assert GC.notice_for(TOPIC_ID, agent=PROFILE) == ""


def test_empty_topic_and_unbound_group_are_no_ops(runtime, enabled):
    """无话题（私聊口径）/ 未绑定项目的群话题：零动作、零标注。"""
    path, manager = runtime
    client = FakeThreadClient(_topic(10))

    assert (
        GC.sync_for_lane(
            "",
            chat_id=CHAT_ID,
            profile_id=PROFILE,
            session_manager=manager,
            client=client,
        )
        == ""
    )
    # 未绑定项目：per-user 会话不是回填目标（把整个话题写进某人的私聊是错的）
    assert (
        GC.sync_for_lane(
            TOPIC_ID,
            chat_id="chat-unbound",
            profile_id=PROFILE,
            session_manager=manager,
            client=client,
        )
        == ""
    )
    assert client.calls == []
    assert _rows(path) == []


def test_notice_for_without_any_sync_is_silent(runtime, enabled):
    """没同步过、库里也没有 truncated 标记 ⇒ 不标注（不假装不完整）。"""
    assert GC.notice_for(TOPIC_ID, agent=PROFILE) == ""
    assert GC.notice_for("", agent=PROFILE) == ""


# ── 4. 会话查找只读（不建会话）─────────────────────────────────────────


def test_find_shared_session_is_read_only(runtime):
    """只查不建：没有会话时返回空；建好后返回它；会话结束后立刻失效。"""
    path, manager = runtime

    assert (
        manager.find_shared_session(
            profile_id=PROFILE, project_id=PROJECT_ID, topic_id=TOPIC_ID
        )
        == ""
    )
    session_id = manager.get_or_create(
        user_id="user-1",
        chat_id=CHAT_ID,
        chat_type="group",
        profile_id=PROFILE,
        topic_id=TOPIC_ID,
        project_id=PROJECT_ID,
    )
    assert (
        manager.find_shared_session(
            profile_id=PROFILE, project_id=PROJECT_ID, topic_id=TOPIC_ID
        )
        == session_id
    )
    # 另一个话题 / 另一个项目 ⇒ 各自隔离
    assert manager.find_shared_session(
        profile_id=PROFILE, project_id=PROJECT_ID, topic_id="omt-other"
    ) == ""
    assert manager.find_shared_session(
        profile_id=PROFILE, project_id="project-2", topic_id=TOPIC_ID
    ) == ""

    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "UPDATE sessions SET ended_at = datetime('now','localtime') WHERE id = ?",
            (session_id,),
        )
        conn.commit()
    finally:
        conn.close()
    assert (
        manager.find_shared_session(
            profile_id=PROFILE, project_id=PROJECT_ID, topic_id=TOPIC_ID
        )
        == ""
    )


# ── 5. 提示文本拼接 ─────────────────────────────────────────────────


def test_annotate_turn_prefixes_notice_only_when_needed():
    assert GC.annotate_turn("正文", "") == "正文"
    annotated = GC.annotate_turn("【张三】正文", "（更早消息未纳入：x）")
    assert annotated == "（更早消息未纳入：x）\n【张三】正文"
    assert annotated.endswith("正文")
