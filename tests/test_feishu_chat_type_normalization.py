"""Feishu inbound ``chat_type`` vocabulary normalization (#137).

Feishu reports one-to-one chats as ``p2p`` while the rest of the framework
(``sessions.mode``, ``session_bindings.chat_type``, CLI / Web / Flute adapters)
speaks ``dm`` / ``group``. The adapter boundary normalizes ``p2p`` (and any
other non-``group`` value) to ``dm`` so downstream consumers share one key.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

from shepherd.gateway.adapter_base import SendResult
from shepherd.gateway.cli_adapter import CLIAdapter
from shepherd.gateway.core import (
    ContextAssembler,
    GatewayCore,
    SessionManager,
)
from shepherd.gateway.delivery import DeliveryEngine
from shepherd.gateway.feishu_adapter import FeishuAdapter, normalize_chat_type

APP_ID = "cli_test_137"
APP_SECRET = "secret_test_137"
PROFILE = "agent-a"


class _QuietFeishuAdapter(FeishuAdapter):
    """Real ``FeishuAdapter`` with egress stubbed (no HTTP in tests)."""

    def __init__(self) -> None:
        super().__init__(app_id=APP_ID, app_secret=APP_SECRET)
        self.sent: list[tuple[str, str]] = []

    async def send_message(self, target, content, msg_type="text", card_template=None):
        self.sent.append((target, content))
        return SendResult(success=True, message_id="om_out")

    async def reply_message(
        self,
        message_id,
        content,
        msg_type="text",
        *,
        card_template=None,
        reply_in_thread=True,
    ):
        self.sent.append((message_id, content))
        return SendResult(success=True, message_id="om_reply")

    async def send_reaction(self, message_id, emoji):
        return SendResult(success=False, error="stubbed")

    async def remove_reaction(self, message_id, reaction_id):
        return True


def _event(
    chat_type: str | None,
    *,
    chat_id: str = "oc_dm_1",
    message_id: str = "om_1",
    text: str = "hello",
    open_id: str = "ou_user_137",
    extra_message: dict | None = None,
) -> dict:
    message = {
        "message_id": message_id,
        "chat_id": chat_id,
        "message_type": "text",
        "content": json.dumps({"text": text}, ensure_ascii=False),
        "create_time": "1700000000000",
    }
    if chat_type is not None:
        message["chat_type"] = chat_type
    if extra_message:
        message.update(extra_message)
    return {
        "event": {
            "type": "im.message.receive_v1",
            "sender": {"sender_id": {"open_id": open_id}, "sender_type": "user"},
            "message": message,
        }
    }


@pytest.fixture
def adapter() -> _QuietFeishuAdapter:
    return _QuietFeishuAdapter()


class TestNormalizeChatType:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("p2p", "dm"),
            ("group", "group"),
            ("topic_group", "dm"),
            ("dm", "dm"),
            ("", "dm"),
            (None, "dm"),
            ("GROUP", "group"),
            ("  group  ", "group"),
        ],
    )
    def test_vocabulary(self, raw, expected):
        assert normalize_chat_type(raw) == expected

    def test_extract_message_p2p_becomes_dm(self, adapter):
        msg = asyncio.run(adapter.extract_message(_event("p2p")))
        assert msg.chat_type == "dm"

    def test_extract_message_group_stays_group(self, adapter):
        raw = _event("group", chat_id="oc_group_1")
        raw["event"]["message"]["mentions"] = [{"id": {"open_id": "ou_m1"}}]
        msg = asyncio.run(adapter.extract_message(raw))
        assert msg.chat_type == "group"

    def test_extract_message_missing_chat_type_is_dm(self, adapter):
        msg = asyncio.run(adapter.extract_message(_event(None)))
        assert msg.chat_type == "dm"

    def test_extract_message_topic_group_is_dm_not_group(self, adapter):
        """``topic_group`` has no dedicated support yet ⇒ not a supported group."""
        msg = asyncio.run(adapter.extract_message(_event("topic_group")))
        assert msg.chat_type == "dm"
        assert msg.topic_id == ""

    def test_p2p_with_mentions_does_not_get_group_mentions(self, adapter):
        raw = _event("p2p")
        raw["event"]["message"]["mentions"] = [{"id": {"open_id": "ou_m1"}}]
        msg = asyncio.run(adapter.extract_message(raw))
        assert msg.chat_type == "dm"
        assert msg.mentions == []

    def test_raw_payload_keeps_platform_value(self, adapter):
        """Normalization happens on the parsed field, raw payload stays intact."""
        raw = _event("p2p")
        msg = asyncio.run(adapter.extract_message(raw))
        assert msg.raw_payload["event"]["message"]["chat_type"] == "p2p"


class TestFeishuDmPipeline:
    """End-to-end (temp DB): p2p inbound lands as a DM session + DM binding."""

    def _core(self, adapter, tmp_path):
        db = str(tmp_path / "runtime.db")
        sm = SessionManager(db_path=db, ttl=3600)
        sm.ensure_schema()

        class _FixedRouter:
            async def route(self, msg):
                return [PROFILE]

        async def fake_agent(user_message, config, **kwargs):
            return f"reply: {user_message}"

        def fake_config_loader(profile_id):
            return {
                "model": {"default": "test"},
                "base_url": "http://localhost",
                "max_turns": 1,
            }

        core = GatewayCore(
            adapter=adapter,
            router=_FixedRouter(),
            delivery=DeliveryEngine(),
            session_manager=sm,
            context_assembler=ContextAssembler(),
            agent_fn=fake_agent,
            profile_config_loader=fake_config_loader,
        )
        return SimpleNamespace(core=core, sm=sm, db=db)

    def test_p2p_inbound_is_dm_session_and_dm_binding(self, adapter, tmp_path):
        h = self._core(adapter, tmp_path)
        results = asyncio.run(h.core.process(_event("p2p")))

        assert len(results) == 1
        session_id = results[0]["session_id"]

        conn = sqlite3.connect(h.db)
        mode = conn.execute(
            "SELECT mode FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()[0]
        bindings = conn.execute(
            "SELECT profile_id, chat_type, session_id FROM session_bindings "
            "WHERE profile_id = ?",
            (PROFILE,),
        ).fetchall()
        conn.close()

        assert mode == "daily", "p2p 入站落成了 group 会话"
        assert len(bindings) == 1
        assert bindings[0][0] == PROFILE
        assert bindings[0][1] == "dm", "binding 主键里留下了 p2p"
        assert bindings[0][2] == session_id

    def test_feishu_dm_binding_reused_by_cli_dm(self, adapter, tmp_path):
        h = self._core(adapter, tmp_path)
        raw = _event("p2p")
        results = asyncio.run(h.core.process(raw))
        session_id = results[0]["session_id"]

        # 入站的 user_id 与 CLI 的 dm 语境同键 ⇒ (profile_id, user_id, chat_type='dm')
        msg = asyncio.run(adapter.extract_message(raw))
        cli_msg = asyncio.run(CLIAdapter().extract_message({"content": "hi"}))
        assert cli_msg.chat_type == "dm"

        reused = h.sm.get_or_create(
            user_id=msg.user_id,
            chat_id=cli_msg.chat_id,
            chat_type=cli_msg.chat_type,
            profile_id=PROFILE,
        )
        assert reused == session_id, "飞书 DM 与 CLI DM 没命中同一条 binding"

        conn = sqlite3.connect(h.db)
        rows = conn.execute(
            "SELECT chat_type, session_id FROM session_bindings "
            "WHERE profile_id = ? AND user_id = ?",
            (PROFILE, msg.user_id),
        ).fetchall()
        conn.close()
        assert rows == [("dm", session_id)]

    def test_group_inbound_stays_group_and_isolated(self, adapter, tmp_path):
        h = self._core(adapter, tmp_path)
        dm_results = asyncio.run(h.core.process(_event("p2p", chat_id="oc_dm_1")))
        group_results = asyncio.run(
            h.core.process(_event("group", chat_id="oc_group_1", message_id="om_2"))
        )

        dm_session = dm_results[0]["session_id"]
        group_session = group_results[0]["session_id"]
        assert dm_session != group_session

        conn = sqlite3.connect(h.db)
        group_mode = conn.execute(
            "SELECT mode FROM sessions WHERE id = ?", (group_session,)
        ).fetchone()[0]
        dm_mode = conn.execute(
            "SELECT mode FROM sessions WHERE id = ?", (dm_session,)
        ).fetchone()[0]
        bound_chat_types = sorted(
            r[0]
            for r in conn.execute(
                "SELECT chat_type FROM session_bindings WHERE profile_id = ?",
                (PROFILE,),
            )
        )
        # 群聊带话题维度 ⇒ 绑定落在 session_topic_bindings（chat_type 仍为 group）
        topic_bindings = conn.execute(
            "SELECT chat_type, session_id FROM session_topic_bindings "
            "WHERE profile_id = ?",
            (PROFILE,),
        ).fetchall()
        conn.close()

        assert dm_mode == "daily"
        assert group_mode == "group"
        assert bound_chat_types == ["dm"]
        assert topic_bindings == [("group", group_session)]
