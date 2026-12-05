"""lane 入口接线验收 · Lane entry wiring: 话题回填 + 零阻塞 + 零回归.

设计依据：``docs/design/topic-sync.md``（§六 开关与接线）。

本文件断言的验收（卡片「接线：lane 入口同步 + 【发言人】上下文 + 2s 降级」）：

  1. ⭐ ``_run_group_item`` **入口**调 ``group_context.sync_for_lane``，且**在**
     ``_process_message`` 之前（上下文组装发生在管线里，晚一步就看不到当轮补的历史）；
  2. ⭐ 传入的事实齐全：话题 id / chat_id / 本 profile / 会话管理器 /
     本轮 @ 消息 id（排除落库，防管线与回填各写一遍）；
  3. ⭐ 同步**抛异常也不影响**消息处理（回填是体验增强，不是通路前提）；
  4. ⭐ 没接线的命名空间（其它测试文件的 AST 提取）⇒ 跳过回填、管线照跑；
  5. 无话题（``reply_in_thread: false``）⇒ 不调用回填（无话题就无「整段话题」可补）。

``run_feishu.py`` 模块级有重依赖（WS Client / LLM / MemoryGate），因此沿用既有
测试的 AST 提取模式（见 ``tests/test_group_chat_triage.py``）。
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from shepherd.gateway import chat_policy, group_topic

ROOT = Path(__file__).resolve().parents[1]
RUN_FEISHU = ROOT / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def _func_source(name: str) -> str:
    fn = next(
        (
            n
            for n in TREE.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
        ),
        None,
    )
    assert fn is not None, f"function {name} not found in run_feishu.py"
    return ast.get_source_segment(SOURCE, fn) or ""


def _extract_function(name: str, extra_ns: dict | None = None):
    fn = next(
        (
            n
            for n in TREE.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
        ),
        None,
    )
    assert fn is not None, f"function {name} not found in {RUN_FEISHU}"
    ns = {"print": print, **(extra_ns or {})}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), f"<rf:{name}>", "exec"), ns)
    return ns[name]


@pytest.fixture(autouse=True)
def _clean_group_state():
    chat_policy.reset()
    group_topic.reset()
    yield
    chat_policy.reset()
    group_topic.reset()


def _raw_event(
    *,
    message_id: str = "om_inbound",
    chat_id: str = "chat-group-1",
    thread_id: str = "omt-1",
    root_id: str = "om_root",
) -> dict:
    message = {
        "message_id": message_id,
        "chat_id": chat_id,
        "chat_type": "group",
        "message_type": "text",
        "content": json.dumps({"text": "hi"}),
    }
    if thread_id:
        message["thread_id"] = thread_id
    if root_id:
        message["root_id"] = root_id
    return {
        "event": {
            "message": message,
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_human"}},
        }
    }


class _SpyGroupContext:
    """``group_context`` 的替身：只记录调用（真模块的行为在另一份测试里验）。"""

    def __init__(self, *, raises: bool = False) -> None:
        self.calls: list[dict] = []
        self.raises = raises

    def sync_for_lane(self, topic_id, **kwargs):
        self.calls.append({"topic_id": topic_id, **kwargs})
        if self.raises:
            raise RuntimeError("simulated sync failure")
        return ""


class _FakeSessionManager:
    """只用来断言「传进去的是活动会话管理器」这一事实。"""

    marker = "active-session-manager"


def _run(extra_ns: dict | None = None):
    """跑一次 ``_run_group_item``，返回 (调用顺序, spy, raw)。"""
    order: list[str] = []
    spy = (extra_ns or {}).get("group_context") or _SpyGroupContext()

    def _process_message(raw, message_id, chat_id, sender):
        order.append(f"process:{message_id}")

    ns = {
        "_process_message": _process_message,
        "group_topic": group_topic,
        "chat_policy": chat_policy,
        "_session_manager": lambda: _FakeSessionManager(),
        "PROFILE": "agent-under-test",
        "group_context": spy,
        **(extra_ns or {}),
    }
    run_item = _extract_function("_run_group_item", ns)
    raw = _raw_event()
    run_item((raw, "om_inbound", "chat-group-1", {}))
    return order, spy, raw


# ── 1. 静态接线：位置与顺序 ─────────────────────────────────────────


def test_sync_is_wired_before_the_pipeline_in_source():
    """入口实调用（不是「函数存在」）：``sync_for_lane`` 必须在 ``_process_message`` 之前。"""
    source = _func_source("_run_group_item")
    assert "sync_for_lane(" in source
    assert source.index("sync_for_lane(") < source.index("_process_message(")


# ── 2. 运行时：事实齐全 + 先回填后处理 ───────────────────────────────


def test_lane_entry_syncs_topic_before_processing():
    order, spy, _raw = _run()

    assert order == ["process:om_inbound"]
    assert len(spy.calls) == 1
    call = spy.calls[0]
    # 话题 id 来自同一个判据函数（不另算一遍）
    assert call["topic_id"] == group_topic.topic_id_from_message(
        _raw["event"]["message"], "group"
    )
    assert call["chat_id"] == "chat-group-1"
    assert call["profile_id"] == "agent-under-test"
    assert call["session_manager"].marker == "active-session-manager"
    # 本轮 @ 消息排除在落库之外（管线随后自己写），否则会重复两条
    assert call["exclude_message_ids"] == ("om_inbound",)


def test_sync_call_happens_before_pipeline_runs():
    """顺序靠**行为**也钉一次：回填返回前，管线一条都还没跑。"""
    seen: list[str] = []

    class _OrderedSpy(_SpyGroupContext):
        def sync_for_lane(self, topic_id, **kwargs):
            seen.append("sync")
            return super().sync_for_lane(topic_id, **kwargs)

    def _process_message(raw, message_id, chat_id, sender):
        seen.append("process")

    ns = {
        "_process_message": _process_message,
        "group_topic": group_topic,
        "chat_policy": chat_policy,
        "_session_manager": lambda: _FakeSessionManager(),
        "PROFILE": "agent-under-test",
        "group_context": _OrderedSpy(),
    }
    _extract_function("_run_group_item", ns)((_raw_event(), "om_inbound", "chat-group-1", {}))

    assert seen == ["sync", "process"]


# ── 3. 零阻塞：回填炸了也照常处理 ──────────────────────────────────


def test_sync_exception_never_blocks_the_pipeline():
    order, spy, _raw = _run({"group_context": _SpyGroupContext(raises=True)})

    assert len(spy.calls) == 1
    assert order == ["process:om_inbound"]


def test_unwired_namespace_skips_sync_but_still_processes():
    """其它测试文件按 AST 提取本函数时没有 ``group_context`` 名字 ⇒ 跳过、不炸。"""
    order: list[str] = []

    def _process_message(raw, message_id, chat_id, sender):
        order.append(f"process:{message_id}")

    ns = {
        "_process_message": _process_message,
        "group_topic": group_topic,
        "chat_policy": chat_policy,
        # 刻意不给 group_context / _session_manager / PROFILE
    }
    _extract_function("_run_group_item", ns)(
        (_raw_event(), "om_inbound", "chat-group-1", {})
    )

    assert order == ["process:om_inbound"]


# ── 4. 无话题 ⇒ 不回填 ─────────────────────────────────────────────


def test_no_topic_means_no_sync(monkeypatch):
    monkeypatch.setattr(
        chat_policy,
        "for_chat",
        lambda *a, **kw: chat_policy.ChatPolicy(reply_in_thread=False),
    )
    order, spy, _raw = _run()

    assert spy.calls == []
    assert order == ["process:om_inbound"]
