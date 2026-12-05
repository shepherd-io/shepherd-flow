"""群聊止血验收 · Group-chat triage: admission / quiet / topic / isolation / lanes.

覆盖（一张卡五件事，逐件给**证据**）::

  ① @ 门禁与过滤：群聊无 @ 丢弃、只有 @所有人 丢弃、@所有人+@本bot 通过、
     sticker 丢弃、直接 @ 通过、DM 不受影响、身份拿不到 ⇒ fail-closed
  ② 群聊工具静默：群聊 ``kind=tool_progress`` 一条都不发；私聊逐字不变
  ③ 话题投递：无话题 ⇒ 以入站消息为锚点开话题；已有话题 ⇒ 回原话题；
     分段出站全部落在**同一**锚点
  ④ 话题会话隔离：两个话题 session id 不同；同话题复用；DM 不变
  ⑤ 多话题并行：同话题串行、不同话题时间重叠（并发证据）、上限生效

run_feishu.py 模块级有重依赖（WS Client / LLM / MemoryGate），因此涉及它的
断言沿用 AST 提取函数本体的既有测试模式（见 tests/test_run_feishu_msg_worker.py）。
"""

from __future__ import annotations

import ast
import asyncio
import json
import queue
import threading
import time
from pathlib import Path

import pytest

from shepherd.gateway import chat_policy, group_admission, group_topic
from shepherd.gateway.adapter_base import InboundMessage, SendResult
from shepherd.gateway.core import GatewayCore, SessionManager
from shepherd.gateway.delivery import (
    KIND_RESPONSE,
    KIND_TOOL_PROGRESS,
    DeliveryEngine,
)
from shepherd.gateway.topic_lanes import TopicLanes

ROOT = Path(__file__).resolve().parents[1]
RUN_FEISHU = ROOT / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


class _FakeQueueAck:
    """``queue_ack`` 的桩（AST 提取的函数在独立命名空间里跑，不碰真模块）."""

    def __init__(self) -> None:
        self.queued: list[tuple[str, object, str]] = []
        self.started: list[str] = []
        self.finished: list[str] = []

    def note_queued(self, message_id, adapter, chat_id=""):
        self.queued.append((message_id, adapter, chat_id))

    def note_started(self, message_id):
        self.started.append(message_id)

    def note_finished(self, message_id):
        self.finished.append(message_id)


def _wait_until(pred, timeout: float = 5.0) -> bool:
    """轮询等待条件成立（lane 起线程是异步的，不能靠固定 sleep 猜）."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.005)
    return bool(pred())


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
    if fn is None:
        raise NameError(f"function {name} not found in {RUN_FEISHU}")
    ns = {"print": print, **(extra_ns or {})}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), f"<rf:{name}>", "exec"), ns)
    return ns[name]


@pytest.fixture(autouse=True)
def _clean_group_state():
    """每个用例前后清空群聊登记 / 锚点 / 身份缓存 / 行为开关（跨用例不串）。"""
    group_topic.reset()
    group_admission.reset_identity_cache()
    chat_policy.reset()
    yield
    group_topic.reset()
    group_admission.reset_identity_cache()
    chat_policy.reset()


# ═══════════════════════════════════════════════════════════
# ① 群聊准入判据 · Admission
# ═══════════════════════════════════════════════════════════

BOT = group_admission.BotIdentity(open_id="ou_bot", source="api")


def _event(
    *,
    chat_type: str = "group",
    message_type: str = "text",
    mentions: list | None = None,
    content: str | None = None,
    message_id: str = "om_1",
    chat_id: str = "oc_group",
    thread_id: str = "",
    root_id: str = "",
) -> dict:
    message = {
        "message_id": message_id,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "message_type": message_type,
        "content": content if content is not None else json.dumps({"text": "hi"}),
    }
    if thread_id:
        message["thread_id"] = thread_id
    if root_id:
        message["root_id"] = root_id
    return {"message": message, "mentions": list(mentions or [])}


def _mention(open_id: str = "", user_id: str = "", name: str = "", key: str = "@_user_1"):
    block = {"key": key, "name": name}
    ident = {}
    if open_id:
        ident["open_id"] = open_id
    if user_id:
        ident["user_id"] = user_id
    if ident:
        block["id"] = ident
    return block


def _raw_event(**kwargs) -> dict:
    """完整事件载荷（``_submit_msg`` / ``on_msg`` 看到的那一层）."""
    return {"event": _event(**kwargs)}


class TestGroupAdmission:
    def test_group_without_mention_is_dropped(self):
        decision = group_admission.admit_group_event(
            _event(mentions=[_mention(open_id="ou_other", name="别人")]), bot=BOT
        )
        assert not decision.allowed
        assert decision.reason == group_admission.REASON_NOT_MENTIONED

    def test_group_with_no_mentions_at_all_is_dropped(self):
        decision = group_admission.admit_group_event(_event(), bot=BOT)
        assert not decision.allowed
        assert decision.reason == group_admission.REASON_NOT_MENTIONED

    def test_mention_all_alone_is_dropped(self):
        """只有 ``@所有人``、没点名本 bot ⇒ 丢弃（广播不是找我）。"""
        decision = group_admission.admit_group_event(
            _event(mentions=[{"key": "@_all"}]), bot=BOT
        )
        assert not decision.allowed
        assert decision.reason == group_admission.REASON_MENTION_ALL

    def test_mentions_under_message_are_also_read(self):
        """飞书官方 schema 把 mentions 放 ``event.message.mentions`` ⇒ 同样要认出 @bot。

        两个位置都读是防御：只认一处，换一版载荷就变成「群里所有消息都没 @ 我」
        —— 表现是 bot 在群里彻底不理人（比不建话题严重得多）。
        """
        event = _event(mentions=[])
        event["message"]["mentions"] = [_mention(open_id="ou_bot", name="牧羊人")]
        decision = group_admission.admit_group_event(event, bot=BOT)
        assert decision.allowed
        assert decision.reason == group_admission.REASON_OK

    def test_mention_all_plus_direct_mention_is_admitted(self):
        """``@所有人`` + 直接 @ 本 bot ⇒ **必须响应**（用户口径 2026-11-30）。

        广播里点名找你，就是找你 —— 不得因为「内容里出现 @_all」一票否决。
        """
        decision = group_admission.admit_group_event(
            _event(
                mentions=[{"key": "@_all"}, _mention(open_id="ou_bot", name="牧羊人")]
            ),
            bot=BOT,
        )
        assert decision.allowed
        assert decision.reason == group_admission.REASON_OK
        assert decision.facts.mention_all is True, "@_all 事实仍要记录（可观测）"

    def test_mention_all_in_content_plus_direct_mention_is_admitted(self):
        """富文本里出现 ``@_all`` 占位符、同时直接 @ 本 bot ⇒ 同样放行。"""
        decision = group_admission.admit_group_event(
            _event(
                content=json.dumps({"text": "@_all 通知：请 @_user_1 看一下"}),
                mentions=[_mention(open_id="ou_bot", name="牧羊人", key="@_user_1")],
            ),
            bot=BOT,
        )
        assert decision.allowed

    def test_sticker_is_dropped(self):
        decision = group_admission.admit_group_event(
            _event(message_type="sticker", mentions=[_mention(open_id="ou_bot")]),
            bot=BOT,
        )
        assert not decision.allowed
        assert decision.reason == group_admission.REASON_STICKER

    def test_emotion_is_dropped(self):
        decision = group_admission.admit_group_event(
            _event(message_type="emotion", mentions=[_mention(open_id="ou_bot")]),
            bot=BOT,
        )
        assert not decision.allowed
        assert decision.reason == group_admission.REASON_STICKER

    def test_direct_mention_of_this_bot_is_admitted(self):
        decision = group_admission.admit_group_event(
            _event(mentions=[_mention(open_id="ou_bot", name="牧羊人")]), bot=BOT
        )
        assert decision.allowed
        assert decision.reason == group_admission.REASON_OK

    def test_mention_matched_by_user_id_or_name(self):
        by_user_id = group_admission.admit_group_event(
            _event(mentions=[_mention(user_id="on_bot")]),
            bot=group_admission.BotIdentity(user_id="on_bot", source="api"),
        )
        assert by_user_id.allowed
        by_name = group_admission.admit_group_event(
            _event(mentions=[_mention(name="牧羊人")]),
            bot=group_admission.BotIdentity(names=("牧羊人",), source="api"),
        )
        assert by_name.allowed

    def test_unknown_bot_identity_fails_closed(self):
        """认不出自己 ⇒ 群消息**全部丢弃**（绝不退化成「群消息都回」）。"""
        decision = group_admission.admit_group_event(
            _event(mentions=[_mention(open_id="ou_anyone")]), bot=None
        )
        assert not decision.allowed
        assert decision.reason == group_admission.REASON_BOT_IDENTITY_UNKNOWN
        unknown = group_admission.admit_group_event(
            _event(mentions=[_mention(open_id="ou_anyone")]),
            bot=group_admission.BotIdentity(),
        )
        assert not unknown.allowed
        assert unknown.reason == group_admission.REASON_BOT_IDENTITY_UNKNOWN

    def test_dm_is_not_affected(self):
        """私聊逐字不变：没有 mentions 也照旧放行（本判据只管群聊）。"""
        for payload in (
            _event(chat_type="dm"),
            _event(chat_type="dm", mentions=[{"key": "@_all"}]),
            _event(chat_type="dm", message_type="sticker"),
        ):
            assert group_admission.admit_group_event(payload, bot=None).allowed


class TestBotIdentityResolution:
    def test_api_identity_is_cached(self):
        calls = []

        def _fetch(app_id, app_secret, base_url):
            calls.append((app_id, base_url))
            return {"open_id": "ou_api", "app_name": "牧羊人"}

        cache: dict = {}
        first = group_admission.resolve_bot_identity(
            "cli_x", "sec", base_url="https://open.feishu.cn/open-apis",
            fetcher=_fetch, cache=cache, now=1000.0,
        )
        second = group_admission.resolve_bot_identity(
            "cli_x", "sec", base_url="https://open.feishu.cn/open-apis",
            fetcher=_fetch, cache=cache, now=1001.0,
        )
        assert first.open_id == "ou_api" and first.source == "api"
        assert first.names == ("牧羊人",)
        assert second.open_id == "ou_api"
        assert len(calls) == 1, "身份应缓存（不得每条消息都请求 API）"

    def test_api_failure_falls_back_to_env(self, monkeypatch):
        monkeypatch.setenv("FEISHU_BOT_OPEN_ID", "ou_env")
        cache: dict = {}
        identity = group_admission.resolve_bot_identity(
            "cli_y", "sec",
            fallback=group_admission.bot_identity_from_env(),
            fetcher=lambda *a: None, cache=cache, now=1000.0,
        )
        assert identity.open_id == "ou_env"
        assert identity.source == "env"

    def test_total_failure_is_unknown_and_retried_soon(self):
        cache: dict = {}
        identity = group_admission.resolve_bot_identity(
            "cli_z", "sec", fetcher=lambda *a: None, cache=cache, now=1000.0
        )
        assert not identity.known
        calls = []

        def _fetch(*a):
            calls.append(1)
            return {"open_id": "ou_recovered"}

        # 失败结果只缓存 60s ⇒ 之后重试（自愈）
        group_admission.resolve_bot_identity(
            "cli_z", "sec", fetcher=_fetch, cache=cache, now=1010.0
        )
        assert calls == [], "失败结果应短期缓存，避免每条消息都打 API"
        healed = group_admission.resolve_bot_identity(
            "cli_z", "sec", fetcher=_fetch, cache=cache, now=1100.0
        )
        assert healed.open_id == "ou_recovered"


# ═══════════════════════════════════════════════════════════
# ② 群聊不输出工具进度 · Quiet tool progress
# ═══════════════════════════════════════════════════════════

class _RecordingAdapter:
    """最简适配器替身：记录 send_message / reply_message 调用。"""

    def __init__(self) -> None:
        self.sent: list[tuple] = []
        self.replied: list[tuple] = []

    def platform_name(self) -> str:
        return "feishu"

    async def send_message(self, target, content, msg_type="text", **kwargs):
        self.sent.append((target, content, msg_type, kwargs))
        return SendResult(success=True, message_id=f"om_sent_{len(self.sent)}")

    async def reply_message(self, message_id, content, msg_type="text", **kwargs):
        self.replied.append((message_id, content, msg_type, kwargs))
        return SendResult(success=True, message_id=f"om_reply_{len(self.replied)}")

    async def send_text(self, target, text, *, form="text"):
        return await self.send_message(target, text, msg_type=form)


def _deliver_out_ns(adapter):
    def _run_async(coro, *args, **kwargs):
        return asyncio.run(coro)

    return _extract_function(
        "_deliver_out",
        {
            "Any": object,
            "_run_async": _run_async,
            "_DELIVERY_ENGINE": DeliveryEngine(),
            "_ADAPTER_UNSET": object(),
            "KIND_TOOL_PROGRESS": KIND_TOOL_PROGRESS,
            "KIND_RESPONSE": KIND_RESPONSE,
            "KIND_FRAMEWORK_EVENT": "framework_event",
            "adapter": adapter,
        },
    )


# ═══════════════════════════════════════════════════════════
# ②.a 行为开关（单一解析器）· Chat policy
# ═══════════════════════════════════════════════════════════

class TestChatPolicy:
    def test_defaults_are_the_safe_ones(self):
        """缺省 = 群聊 mention-only / 无工具进度 / 进话题 / topic 会话 / 并发 2。"""
        group = chat_policy.for_chat("group", "oc_g")
        assert group.enabled is True
        assert group.require_mention is True
        assert group.at_all_counts_as_mention is False
        assert group.ignore_stickers is True
        assert group.show_tool_progress is False
        assert group.reply_in_thread is True
        assert group.session_scope == "topic"
        assert group.max_concurrency == 2

        dm = chat_policy.for_chat("dm")
        assert dm.enabled is True
        assert dm.show_tool_progress is True, "私聊默认照旧输出工具进度"

    def test_profile_section_and_single_chat_rule(self):
        chat_policy.configure_from_profile(
            {
                "gateway": {
                    "chat": {
                        "group": {
                            "max_concurrency": 3,
                            "rules": {"oc_private": {"require_mention": False}},
                        }
                    }
                }
            }
        )
        rule_hit = chat_policy.for_chat("group", "oc_private")
        assert rule_hit.require_mention is False
        assert rule_hit.max_concurrency == 3, "rule 只覆盖写到的键，其余继承 group"
        assert rule_hit.source == "rule"
        other = chat_policy.for_chat("group", "oc_other")
        assert other.require_mention is True
        assert other.source == "group"

    def test_unset_bool_inherits_instead_of_forcing_false(self):
        """未设置 = 继承；显式 False 才是 False（不能把「没配」读成关）。"""
        chat_policy.configure(
            {"group": {"rules": {"oc_x": {"show_tool_progress": False}}}}
        )
        pol = chat_policy.for_chat("group", "oc_x")
        assert pol.show_tool_progress is False
        assert pol.require_mention is True
        assert pol.session_scope == "topic"

    def test_invalid_values_fail_safe(self):
        chat_policy.configure(
            {
                "group": {
                    "require_mention": "maybe",
                    "max_concurrency": 99,
                    "session_scope": "weird",
                }
            }
        )
        pol = chat_policy.for_chat("group", "oc_g")
        assert pol.require_mention is True, "非法 require_mention 应取安全侧（更严）"
        assert pol.max_concurrency == 4, "越界应夹到 1..4"
        assert pol.session_scope == "topic"

        chat_policy.configure({"group": {"max_concurrency": 0}})
        assert chat_policy.for_chat("group", "oc_g").max_concurrency == 1

    def test_dm_ignores_group_rules(self):
        chat_policy.configure(
            {"group": {"show_tool_progress": False, "rules": {"oc_g": {"require_mention": False}}}}
        )
        assert chat_policy.for_chat("dm").show_tool_progress is True
        assert chat_policy.for_chat("dm").require_mention is True

    def test_group_enabled_false_drops_every_group_message(self):
        """``enabled: false`` ⇒ 群聊整类不处理（连 @ 本 bot 也不处理）。"""
        chat_policy.configure({"group": {"enabled": False}})
        decision = group_admission.admit_group_event(
            _event(mentions=[_mention(open_id="ou_bot", name="牧羊人")]), bot=BOT
        )
        assert not decision.allowed
        assert decision.reason == group_admission.REASON_DISABLED

    def test_dm_enabled_switch_is_read(self):
        chat_policy.configure({"dm": {"enabled": False}})
        assert chat_policy.for_chat("p2p").enabled is False
        seg = _func_source("on_msg")
        assert "chat_policy.for_chat(_chat_type" in seg, "私聊开关必须真的被 on_msg 读到"

    def test_group_tool_progress_can_be_reenabled(self):
        """``show_tool_progress: true`` ⇒ 群聊恢复工具进度（开关真的被投递层读到）。"""
        chat_policy.configure({"group": {"show_tool_progress": True}})
        adapter = _RecordingAdapter()
        deliver = _deliver_out_ns(adapter)
        group_topic.note_group_chat("oc_group")

        deliver("oc_group", "🔧 read_file …", kind=KIND_TOOL_PROGRESS)
        assert len(adapter.sent) == 1


class TestChatScope:
    """``GatewayCore._chat_scope`` —— 会话话题与回复锚点同源、语义独立。"""

    @staticmethod
    def _msg(
        *,
        chat_type: str = "group",
        chat_id: str = "oc_group",
        topic_id: str = "om_root",
    ) -> InboundMessage:
        return InboundMessage(
            platform="feishu",
            message_id="om_1",
            user_id="u_1",
            chat_id=chat_id,
            chat_type=chat_type,
            content="hi",
            topic_id=topic_id,
        )

    def test_topic_scope_uses_topic_for_session_and_anchor(self):
        assert GatewayCore._chat_scope(self._msg()) == ("om_root", "om_root")

    def test_session_scope_chat_keeps_thread_but_shares_session(self):
        chat_policy.configure({"group": {"session_scope": "chat"}})
        assert GatewayCore._chat_scope(self._msg()) == ("", "om_root"), (
            "整群一个会话，但回复仍进话题（两个开关独立）"
        )

    def test_reply_in_thread_off_keeps_topic_session(self):
        chat_policy.configure({"group": {"reply_in_thread": False}})
        assert GatewayCore._chat_scope(self._msg()) == ("om_root", ""), (
            "不进话题也必须按话题隔离会话"
        )

    def test_dm_has_no_scope(self):
        assert GatewayCore._chat_scope(self._msg(chat_type="dm", chat_id="ou_1", topic_id="")) == (
            "",
            "",
        )


class TestGroupToolProgressSilent:
    def test_group_tool_progress_sends_nothing(self):
        adapter = _RecordingAdapter()
        deliver = _deliver_out_ns(adapter)
        group_topic.note_group_chat("oc_group")

        deliver("oc_group", "🔧 read_file …", kind=KIND_TOOL_PROGRESS)
        assert adapter.sent == [], "群聊不得输出工具进度"
        assert adapter.replied == []

    def test_group_response_still_sent(self):
        adapter = _RecordingAdapter()
        deliver = _deliver_out_ns(adapter)
        group_topic.note_group_chat("oc_group")

        deliver("oc_group", "结论正文", kind=KIND_RESPONSE)
        assert len(adapter.sent) == 1
        assert adapter.sent[0][0] == "oc_group"

    def test_dm_tool_progress_unchanged(self):
        """私聊逐字不变：工具进度照发。"""
        adapter = _RecordingAdapter()
        deliver = _deliver_out_ns(adapter)

        deliver("ou_dm", "🔧 read_file …", kind=KIND_TOOL_PROGRESS)
        assert len(adapter.sent) == 1


# ═══════════════════════════════════════════════════════════
# ③ 话题投递 · Topic delivery
# ═══════════════════════════════════════════════════════════

class TestTopicDelivery:
    def test_no_topics_opens_topic_on_the_inbound_message(self):
        adapter = _RecordingAdapter()
        engine = DeliveryEngine()

        async def _run():
            with group_topic.anchor("om_inbound"):
                return await engine.deliver(
                    adapter, "oc_group", "结论", kind=KIND_RESPONSE
                )

        asyncio.run(_run())
        assert len(adapter.replied) == 1
        anchor, _content, _msg_type, kwargs = adapter.replied[0]
        assert anchor == "om_inbound"
        assert kwargs.get("reply_in_thread") is True
        assert adapter.sent == [], "进话题就不该同时发主线"

    def test_existing_topic_replies_into_same_topic(self):
        """已有话题（thread 根已知）⇒ 回**原**话题，不再开新话题。"""
        adapter = _RecordingAdapter()
        engine = DeliveryEngine()

        async def _run():
            with group_topic.anchor("om_thread_root"):
                return await engine.deliver(
                    adapter, "oc_group", "第二轮结论", kind=KIND_RESPONSE
                )

        asyncio.run(_run())
        assert adapter.replied[0][0] == "om_thread_root"

    def test_every_segment_goes_into_the_same_topic(self):
        adapter = _RecordingAdapter()
        engine = DeliveryEngine(max_len=20)

        async def _run():
            with group_topic.anchor("om_inbound"):
                return await engine.deliver(
                    adapter,
                    "oc_group",
                    "第一段内容很长需要分段处理。\n\n第二段内容同样很长也要分段。\n\n第三段。",
                    kind=KIND_RESPONSE,
                )

        asyncio.run(_run())
        assert len(adapter.replied) >= 2, "长消息应分段（每段都进话题）"
        assert {call[0] for call in adapter.replied} == {"om_inbound"}
        assert all(call[3].get("reply_in_thread") is True for call in adapter.replied)

    def test_without_anchor_delivery_is_unchanged(self):
        adapter = _RecordingAdapter()
        engine = DeliveryEngine()

        asyncio.run(engine.deliver(adapter, "oc_group", "结论", kind=KIND_RESPONSE))
        assert adapter.replied == [], "没有锚点 ⇒ 不得走话题回复"
        assert len(adapter.sent) == 1

    def test_thread_unsupported_falls_back_without_losing_the_message(self):
        """230071（群未开话题）⇒ 退一步普通引用回复，**消息不丢**。"""

        class _NoThreadAdapter(_RecordingAdapter):
            async def reply_message(self, message_id, content, msg_type="text", **kwargs):
                if kwargs.get("reply_in_thread"):
                    self.replied.append((message_id, content, msg_type, kwargs))
                    return SendResult(
                        success=False, error="Feishu reply error: code=230071 msg=no thread"
                    )
                return await _RecordingAdapter.reply_message(
                    self, message_id, content, msg_type, **kwargs
                )

        adapter = _NoThreadAdapter()
        engine = DeliveryEngine()

        async def _run():
            with group_topic.anchor("om_inbound"):
                return await engine.deliver(
                    adapter, "oc_group", "结论", kind=KIND_RESPONSE
                )

        results = asyncio.run(_run())
        assert any(r.success for r in results)
        assert adapter.replied[-1][3].get("reply_in_thread") is False


# ═══════════════════════════════════════════════════════════
# ④ 话题会话隔离 · Session isolation
# ═══════════════════════════════════════════════════════════

@pytest.fixture
def sm(tmp_path):
    manager = SessionManager(db_path=str(tmp_path / "runtime.db"), ttl=3600)
    manager.ensure_schema()
    return manager


class TestTopicSessionIsolation:
    def test_two_topics_get_different_sessions(self, sm):
        a = sm.get_or_create(
            user_id="u1", chat_id="oc_group", chat_type="group",
            profile_id="p1", topic_id="om_topic_a",
        )
        b = sm.get_or_create(
            user_id="u1", chat_id="oc_group", chat_type="group",
            profile_id="p1", topic_id="om_topic_b",
        )
        assert a != b, "不同话题不得共用同一会话"

    def test_same_topic_reuses_session(self, sm):
        first = sm.get_or_create(
            user_id="u1", chat_id="oc_group", chat_type="group",
            profile_id="p1", topic_id="om_topic_a",
        )
        again = sm.get_or_create(
            user_id="u1", chat_id="oc_group", chat_type="group",
            profile_id="p1", topic_id="om_topic_a",
        )
        assert first == again

    def test_topic_survives_new_manager_instance(self, sm, tmp_path):
        """冷路径：新进程按 (profile, user, chat, topic) 仍命中同一会话。"""
        first = sm.get_or_create(
            user_id="u1", chat_id="oc_group", chat_type="group",
            profile_id="p1", topic_id="om_topic_a",
        )
        other = SessionManager(db_path=sm.db_path, ttl=3600)
        other.ensure_schema()
        again = other.get_or_create(
            user_id="u1", chat_id="oc_group", chat_type="group",
            profile_id="p1", topic_id="om_topic_a",
        )
        assert again == first

    def test_dm_without_topic_is_untouched(self, sm, tmp_path):
        dm1 = sm.get_or_create(
            user_id="u1", chat_id="ou_dm", chat_type="dm", profile_id="p1"
        )
        dm2 = sm.get_or_create(
            user_id="u1", chat_id="ou_dm", chat_type="dm", profile_id="p1"
        )
        assert dm1 == dm2
        # 老口径（无话题）的绑定表照旧在用 —— 回滚时老代码看得见它
        import sqlite3

        conn = sqlite3.connect(sm.db_path)
        rows = conn.execute(
            "SELECT session_id FROM session_bindings WHERE profile_id='p1'"
        ).fetchall()
        conn.close()
        assert [r[0] for r in rows] == [dm1]

    def test_legacy_topiless_rows_are_sealed_when_topics_arrive(self, sm):
        """升级前的群聊会话（无话题）不会被复活，也不会永远是「未封存」僵尸行。"""
        import sqlite3

        legacy = sm.get_or_create(
            user_id="u1", chat_id="oc_group", chat_type="group", profile_id="p1"
        )
        topic_session = sm.get_or_create(
            user_id="u1", chat_id="oc_group", chat_type="group",
            profile_id="p1", topic_id="om_topic_a",
        )
        assert topic_session != legacy

        conn = sqlite3.connect(sm.db_path)
        ended = conn.execute(
            "SELECT ended_at FROM sessions WHERE id = ?", (legacy,)
        ).fetchone()[0]
        conn.close()
        assert ended, "无话题的旧群聊会话应被封存（历史保留，不删数据）"

    def test_topic_sessions_are_tagged_in_db(self, sm):
        a = sm.get_or_create(
            user_id="u1", chat_id="oc_group", chat_type="group",
            profile_id="p1", topic_id="om_topic_a",
        )
        import sqlite3

        conn = sqlite3.connect(sm.db_path)
        topic_col = conn.execute(
            "SELECT topic_id FROM sessions WHERE id = ?", (a,)
        ).fetchone()
        bind_rows = conn.execute(
            "SELECT topic_id, session_id FROM session_topic_bindings "
            "WHERE profile_id='p1' AND user_id='u1'"
        ).fetchall()
        conn.close()
        assert topic_col[0] == "om_topic_a"
        assert bind_rows == [("om_topic_a", a)]

    def test_new_only_ends_the_current_topic(self, sm):
        """`/new` 在话题里只结束**这个话题**的会话（不碰别的会话）。

        判据只看「封存了谁」：`end_session(topic_id=...)` 之后，本话题的会话
        必须 `ended_at` 置位，同群其他话题的会话必须仍是未封存（历史连续）。

        ⚠️ 「下一条消息**在哪个话题**拿到新会话」不在这里断言：`/new` 会登记
        一个 **用户级** 的 new-root 标记（``_new_root_request[user_id]``，接线前
        就有的语义 —— 「显式要求开新对话」对这个人整体生效），因此该用户下一个
        入站无论在哪个话题都会开新会话。那是既有设计，不是话题隔离的判据。
        """
        a = sm.get_or_create(
            user_id="u1", chat_id="oc_group", chat_type="group",
            profile_id="p1", topic_id="om_topic_a",
        )
        b = sm.get_or_create(
            user_id="u1", chat_id="oc_group", chat_type="group",
            profile_id="p1", topic_id="om_topic_b",
        )

        assert sm.end_session("u1", "oc_group", topic_id="om_topic_a") is True

        import sqlite3

        conn = sqlite3.connect(sm.db_path)
        ended_a = conn.execute(
            "SELECT ended_at FROM sessions WHERE id = ?", (a,)
        ).fetchone()[0]
        ended_b = conn.execute(
            "SELECT ended_at FROM sessions WHERE id = ?", (b,)
        ).fetchone()[0]
        conn.close()
        assert ended_a, "本话题的会话必须被封存（历史保留，不删数据）"
        assert not ended_b, "同群其他话题的会话不得被 /new 波及"

        # 缓存也要清：否则下一条消息复用已封存的会话（/new 形同虚设）
        assert sm.get_or_create(
            user_id="u1", chat_id="oc_group", chat_type="group",
            profile_id="p1", topic_id="om_topic_a",
        ) != a


# ═══════════════════════════════════════════════════════════
# ⑤ 多话题并行 · Parallel lanes
# ═══════════════════════════════════════════════════════════

class TestTopicLanes:
    def test_same_topic_is_serial(self):
        spans: list[tuple[str, float, float]] = []
        lock = threading.Lock()

        def _handler(item):
            start = time.monotonic()
            time.sleep(0.12)
            with lock:
                spans.append((item, start, time.monotonic()))

        lanes = TopicLanes(_handler, max_concurrency=2)
        lanes.submit("topic-a", "a1")
        lanes.submit("topic-a", "a2")
        assert lanes.join(timeout=5.0)
        lanes.shutdown(wait=False)

        assert [s[0] for s in spans] == ["a1", "a2"], "同话题必须保序"
        assert spans[1][1] >= spans[0][2], "同话题不得重叠（串行）"

    def test_different_topics_overlap(self):
        spans: list[tuple[str, float, float]] = []
        lock = threading.Lock()

        def _handler(item):
            start = time.monotonic()
            time.sleep(0.25)
            with lock:
                spans.append((item, start, time.monotonic()))

        lanes = TopicLanes(_handler, max_concurrency=2)
        lanes.submit("topic-a", "a1")
        lanes.submit("topic-b", "b1")
        assert lanes.join(timeout=5.0)
        lanes.shutdown(wait=False)

        by_id = {s[0]: s for s in spans}
        a, b = by_id["a1"], by_id["b1"]
        # 并发证据：两条处理区间有重叠
        assert a[1] < b[2] and b[1] < a[2], f"两个话题未并行：{spans}"

    def test_concurrency_limit_is_respected(self):
        active = {"now": 0, "max": 0}
        lock = threading.Lock()

        def _handler(_item):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.1)
            with lock:
                active["now"] -= 1

        lanes = TopicLanes(_handler, max_concurrency=2)
        for i in range(5):
            lanes.submit(f"topic-{i}", i)
        assert lanes.join(timeout=10.0)
        lanes.shutdown(wait=False)
        assert active["max"] <= 2, f"并发超过上限：{active['max']}"
        assert active["max"] >= 2, "上限 2 时应真的并行（否则等于没分 lane）"

    def test_handler_error_does_not_kill_the_lane(self):
        seen: list = []

        def _handler(item):
            seen.append(item)
            if item == "boom":
                raise RuntimeError("simulated")

        lanes = TopicLanes(_handler, max_concurrency=1)
        lanes.submit("topic-a", "boom")
        lanes.submit("topic-a", "after")
        assert lanes.join(timeout=5.0)
        lanes.shutdown(wait=False)
        assert seen == ["boom", "after"]

    # ── 三态返回值（排队可见性，设计 §1.3）──────────────

    def test_submit_returns_three_states(self):
        """上限 2：前两条 started；满了 ⇒ 新话题 waiting；同话题 ⇒ running。"""
        release = threading.Event()

        def _handler(_item):
            release.wait(5.0)

        lanes = TopicLanes(_handler, max_concurrency=2)
        try:
            assert lanes.submit("topic-a", "a1") == "started"
            assert lanes.submit("topic-b", "b1") == "started"
            assert _wait_until(lambda: lanes.active() == 2, timeout=5.0), (
                "两条 lane 应真的跑起来"
            )
            # 同话题（已有 lane 在跑）⇒ running
            assert lanes.submit("topic-a", "a2") == "running"
            # 新话题 + 无空位 ⇒ waiting
            assert lanes.submit("topic-c", "c1") == "waiting"
        finally:
            release.set()
            assert lanes.join(timeout=5.0)
            lanes.shutdown(wait=False)

    def test_second_item_on_pending_topic_is_running(self):
        """话题已排上调度但 lane 还没起 ⇒ 也算 running（后面这条排在它后面）。"""
        release = threading.Event()

        def _handler(_item):
            release.wait(5.0)

        lanes = TopicLanes(_handler, max_concurrency=1)
        try:
            assert lanes.submit("topic-x", 1) == "started"
            assert _wait_until(lambda: lanes.active() == 1, timeout=5.0)
            assert lanes.submit("topic-x", 2) == "running"
            assert lanes.submit("topic-y", 3) == "waiting"
        finally:
            release.set()
            assert lanes.join(timeout=5.0)
            lanes.shutdown(wait=False)

    def test_queued_topic_still_runs_after_a_slot_frees(self):
        """返回值只是「说出来」，调度语义不变：waiting 的话题照样会被跑到。"""
        seen: list = []

        def _handler(item):
            time.sleep(0.05)
            seen.append(item)

        lanes = TopicLanes(_handler, max_concurrency=1)
        try:
            assert lanes.submit("t1", 1) == "started"
            assert _wait_until(lambda: lanes.active() == 1, timeout=5.0)
            assert lanes.submit("t2", 2) == "waiting"
            assert lanes.join(timeout=5.0)
        finally:
            lanes.shutdown(wait=False)
        assert seen == [1, 2]


class TestQueueVisibilityEndToEnd:
    """验收 1+2（设计 §1.7）：4 个话题 / 上限 2 ⇒ 第 3、4 条到点出排队表情."""

    def test_four_topics_limit_two_shows_queue_reaction_only_for_the_backlog(self):
        from shepherd.gateway.queue_ack import QueueAck

        class _Adapter:
            def __init__(self):
                self.sent: list[tuple[str, str]] = []
                self._seq = 0

            async def send_reaction(self, message_id, emoji):
                self._seq += 1
                self.sent.append((message_id, emoji))
                return SendResult(success=True, message_id=f"rid-{self._seq}")

            async def remove_reaction(self, message_id, reaction_id):
                return True

        adapter = _Adapter()
        ack = QueueAck(delay=0.05)
        release = threading.Event()
        handled: list[str] = []
        lock = threading.Lock()

        def _handler(item):
            release.wait(5.0)
            with lock:
                handled.append(item)

        lanes = TopicLanes(_handler, max_concurrency=2)
        try:
            states = [lanes.submit(f"topic-{i}", f"om_{i}") for i in range(2)]
            assert states == ["started", "started"]
            assert _wait_until(lambda: lanes.active() == 2, timeout=5.0)

            backlog = [lanes.submit(f"topic-{i}", f"om_{i}") for i in (2, 3)]
            assert backlog == ["waiting", "waiting"]
            for mid in ("om_2", "om_3"):
                ack.note_queued(mid, adapter, "oc_group")

            assert _wait_until(
                lambda: sorted(m for m, _ in adapter.sent) == ["om_2", "om_3"]
            ), "排队的第 3、4 条到点必须出现排队表情"
            assert {e for _, e in adapter.sent} == {"OneSecond"}
            assert "om_0" not in {m for m, _ in adapter.sent}, "开跑的不该有排队表情"
        finally:
            release.set()
            assert lanes.join(timeout=5.0)
            lanes.shutdown(wait=False)
            ack.reset()
        assert sorted(handled) == ["om_0", "om_1", "om_2", "om_3"]


# ═══════════════════════════════════════════════════════════
# ⑥ 接线断言 · Wiring (SOURCE-level)
# ═══════════════════════════════════════════════════════════

class TestGroupWiring:
    def test_on_msg_admits_before_enqueue(self):
        seg = _func_source("on_msg")
        assert "group_admission.admit_group_event" in seg
        # 判据必须在入队之前（位置即语义：入队后再判，钱已经花了）
        assert seg.index("admit_group_event") < seg.index("_submit_msg(")
        assert "group_topic.note_group_chat(chat_id)" in seg
        assert "REASON_BOT_IDENTITY_UNKNOWN" in seg

    def test_group_messages_go_to_topic_lanes(self):
        seg = _func_source("_submit_msg")
        assert "_group_lanes().submit(" in seg
        assert 'chat_type' in seg
        # 群聊分 lane 必须在「忙碌回执 / steer」之前（那两档是全局单例状态）
        assert seg.index("_group_lanes()") < seg.index("_is_busy()")

    def test_deliver_out_quiets_tool_progress_in_groups(self):
        for name in ("_deliver_out", "_deliver_out_async"):
            seg = _func_source(name)
            assert "KIND_TOOL_PROGRESS" in seg
            assert "group_topic" in seg
            assert "is_group_chat" in seg

    def test_pipeline_carries_topic_into_session(self):
        """建会话必须带话题维度，且话题取值受 policy 开关约束（session_scope）。"""
        core_src = (ROOT / "src/shepherd/gateway/core.py").read_text(encoding="utf-8")
        assert "topic_id=_topic_for_session" in core_src, (
            "建会话必须带话题维度（不同话题 = 不同会话）"
        )
        # 口径只在 `_chat_scope` 一处：session_scope=chat ⇒ 退回整群一个会话
        assert '_chat_policy.session_scope == "topic"' not in core_src, (
            "不要在 process() 里另算一套口径（必须走 _chat_scope）"
        )
        assert 'policy.session_scope == "topic"' in core_src

    def test_core_sets_group_anchor_around_the_pipeline(self):
        core_src = (ROOT / "src/shepherd/gateway/core.py").read_text(encoding="utf-8")
        assert "group_topic.anchor(" in core_src
        assert "group_topic.note_group_chat(" in core_src

    def test_topic_id_ignores_root_id_without_thread(self):
        """引用回复也带 root_id ⇒ 没有原生 thread_id 时不得当话题（会误判成新话题）。"""
        quoted = {"message_id": "om_2", "root_id": "om_quoted"}
        assert group_topic.topic_id_from_message(quoted, "group") == "om_2"
        threaded = {"message_id": "om_3", "thread_id": "omt_1", "root_id": "om_root"}
        assert group_topic.topic_id_from_message(threaded, "group") == "om_root"
        thread_root = {"message_id": "om_root", "thread_id": "omt_1"}
        assert group_topic.topic_id_from_message(thread_root, "group") == "om_root"
        assert group_topic.topic_id_from_message({"message_id": "om_4"}, "dm") == ""

    def test_group_registry_is_bounded(self):
        for i in range(group_topic.GROUP_CHAT_MAX + 20):
            group_topic.note_group_chat(f"oc_{i}")
        assert len(group_topic.known_group_chats()) == group_topic.GROUP_CHAT_MAX
        assert not group_topic.is_group_chat("oc_0"), "最老的应被 LRU 淘汰"


class TestGroupItemAnchor:
    def test_lane_item_sets_topic_anchor_for_the_whole_round(self):
        """lane 线程里置锚点 ⇒ 处理过程中所有出站都落在同一话题（含旁路出站）。"""
        seen: list[tuple[str, str]] = []

        def _process_message(raw, message_id, chat_id, sender):
            seen.append((group_topic.current_anchor(), message_id))

        run_item = _extract_function(
            "_run_group_item",
            {
                "_process_message": _process_message,
                "group_topic": group_topic,
                "chat_policy": chat_policy,
            },
        )
        raw = _raw_event(
            message_id="om_inbound", chat_id="oc_group",
            thread_id="omt_1", root_id="om_thread_root",
        )
        thread = threading.Thread(
            target=run_item, args=((raw, "om_inbound", "oc_group", {}),)
        )
        thread.start()
        thread.join(timeout=5.0)

        assert seen == [("om_thread_root", "om_inbound")]
        # 锚点必须复位：否则同一线程的下一条消息会被挂进上一条的话题
        assert group_topic.current_anchor() == ""


class TestSubmitMsgGroupDispatch:
    def test_group_message_is_routed_to_lane_not_the_serial_queue(self):
        submitted: list[tuple[str, object]] = []

        class _Lanes:
            def submit(self, topic, item):
                submitted.append((topic, item))
                return "started"

        serial_q = queue.Queue()
        submit = _extract_function(
            "_submit_msg",
            {
                "queue": queue,
                "threading": threading,
                "_start_msg_worker": lambda: None,
                "_MSG_QUEUE": serial_q,
                "_is_busy": lambda: False,
                "_group_lanes": lambda: _Lanes(),
                "group_topic": group_topic,
                "chat_policy": chat_policy,
                "adapter": object(),
                "queue_ack": _FakeQueueAck(),
            },
        )

        raw = _raw_event(message_id="om_group_1", chat_id="oc_group")
        submit(raw, "om_group_1", "oc_group", {})

        assert len(submitted) == 1
        assert submitted[0][0] == "om_group_1"
        assert serial_q.empty(), "群聊不得混进串行队列（否则又变回单 lane）"

    def test_dm_message_keeps_the_serial_queue(self):
        submitted: list[tuple[str, object]] = []

        class _Lanes:
            def submit(self, topic, item):  # pragma: no cover - 不该被调用
                submitted.append((topic, item))

        serial_q = queue.Queue()
        submit = _extract_function(
            "_submit_msg",
            {
                "queue": queue,
                "threading": threading,
                "_start_msg_worker": lambda: None,
                "_MSG_QUEUE": serial_q,
                "_is_busy": lambda: False,
                "_group_lanes": lambda: _Lanes(),
                "group_topic": group_topic,
                "chat_policy": chat_policy,
                "adapter": object(),
                "queue_ack": _FakeQueueAck(),
            },
        )
        submit(_raw_event(chat_type="dm", chat_id="ou_dm"), "om_dm_1", "ou_dm", {})

        assert submitted == []
        assert serial_q.qsize() == 1


class TestQueueAckWiring:
    """排队可见性接线（设计 §1）：三态返回值 ⇒ 非 started 才登记排队表情。"""

    def test_non_started_states_register_queue_ack(self):
        queued: list[tuple[str, str]] = []

        class _Lanes:
            def __init__(self, state):
                self._state = state

            def submit(self, topic, item):
                return self._state

        class _Ack(_FakeQueueAck):
            def note_queued(self, message_id, adapter, chat_id=""):
                queued.append((message_id, self._current_state))

        for state in ("running", "waiting"):
            queued.clear()
            ack = _Ack()
            ack._current_state = state
            submit = _extract_function(
                "_submit_msg",
                {
                    "queue": queue,
                    "threading": threading,
                    "_start_msg_worker": lambda: None,
                    "_MSG_QUEUE": queue.Queue(),
                    "_is_busy": lambda: False,
                    "_group_lanes": lambda: _Lanes(state),
                    "group_topic": group_topic,
                    "chat_policy": chat_policy,
                    "adapter": object(),
                    "queue_ack": ack,
                },
            )
            submit(
                _raw_event(message_id=f"om_{state}", chat_id="oc_group"),
                f"om_{state}",
                "oc_group",
                {},
            )
            assert queued == [(f"om_{state}", state)], (
                f"非 started（{state}）必须登记排队表情"
            )

    def test_started_state_skips_queue_ack(self):
        queued: list[str] = []

        class _Lanes:
            def submit(self, topic, item):
                return "started"

        class _Ack(_FakeQueueAck):
            def note_queued(self, message_id, adapter, chat_id=""):
                queued.append(message_id)

        submit = _extract_function(
            "_submit_msg",
            {
                "queue": queue,
                "threading": threading,
                "_start_msg_worker": lambda: None,
                "_MSG_QUEUE": queue.Queue(),
                "_is_busy": lambda: False,
                "_group_lanes": lambda: _Lanes(),
                "group_topic": group_topic,
                "chat_policy": chat_policy,
                "adapter": object(),
                "queue_ack": _Ack(),
            },
        )
        submit(_raw_event(message_id="om_g", chat_id="oc_group"), "om_g", "oc_group", {})

        assert queued == [], "started ⇒ 不登记（防闪烁）"

    def test_lane_item_notes_started_before_the_pipeline(self):
        """开跑先摘排队表情，再进原管线；收尾必须 note_finished（兜底清理）。"""
        order: list[str] = []

        class _Ack(_FakeQueueAck):
            def note_started(self, message_id):
                order.append(f"started:{message_id}")

            def note_finished(self, message_id):
                order.append(f"finished:{message_id}")

        def _process_message(raw, message_id, chat_id, sender):
            order.append(f"process:{message_id}")

        run_item = _extract_function(
            "_run_group_item",
            {
                "_process_message": _process_message,
                "group_topic": group_topic,
                "chat_policy": chat_policy,
                "adapter": object(),
                "queue_ack": _Ack(),
            },
        )
        raw = _raw_event(message_id="om_x", chat_id="oc_group")
        run_item((raw, "om_x", "oc_group", {}))

        assert order == ["started:om_x", "process:om_x", "finished:om_x"]

    def test_finished_is_called_even_when_the_pipeline_raises(self):
        calls: list[str] = []

        class _Ack(_FakeQueueAck):
            def note_finished(self, message_id):
                calls.append(message_id)

        def _process_message(*_a, **_kw):
            raise RuntimeError("simulated")

        run_item = _extract_function(
            "_run_group_item",
            {
                "_process_message": _process_message,
                "group_topic": group_topic,
                "chat_policy": chat_policy,
                "adapter": object(),
                "queue_ack": _Ack(),
            },
        )
        raw = _raw_event(message_id="om_boom", chat_id="oc_group")
        with pytest.raises(RuntimeError):
            run_item((raw, "om_boom", "oc_group", {}))
        assert calls == ["om_boom"]
        assert group_topic.current_anchor() == ""
