"""Unit tests for PlatformAdapter + FeishuAdapter + CLIAdapter.

Coverage targets:
- PlatformAdapter ABC contract enforcement
- InboundMessage / PlatformUser / SendResult dataclasses
- FeishuAdapter: verify, extract, send, mentions, error handling
- CLIAdapter: stdin/stdout, session, env-sensitivity
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from shepherd import identity
from shepherd.gateway.adapter_base import (
    PROCESSING_FAILURE,
    PROCESSING_SUCCESS,
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
    has_edit_capability,
)
from shepherd.gateway.feishu_adapter import (
    EDIT_MAX_ATTEMPTS,
    EDIT_PERMANENT_CODES,
    FeishuAdapter,
    classify_edit_response,
)
from shepherd.gateway.cli_adapter import CLIAdapter


# ═══════════════════════════════════════════════════════
# Dataclass tests
# ═══════════════════════════════════════════════════════


class TestInboundMessage:
    """InboundMessage dataclass — construction and defaults."""

    def test_minimal_construction(self):
        msg = InboundMessage(
            platform="feishu",
            message_id="msg_001",
            user_id="ou_abc",
            chat_id="oc_xyz",
            chat_type="dm",
            content="hello",
        )
        assert msg.platform == "feishu"
        assert msg.content == "hello"
        assert msg.content_type == "text"  # default
        assert msg.mentions == []
        assert msg.reply_to is None
        assert msg.raw_payload == {}

    def test_full_construction(self):
        msg = InboundMessage(
            platform="feishu",
            message_id="msg_001",
            user_id="ou_abc",
            chat_id="oc_xyz",
            chat_type="group",
            content="hello @user1",
            content_type="text",
            mentions=["ou_user1"],
            reply_to="msg_000",
            raw_payload={"event": {}},
            timestamp=1234567890.0,
        )
        assert msg.chat_type == "group"
        assert msg.mentions == ["ou_user1"]
        assert msg.reply_to == "msg_000"
        assert msg.timestamp == 1234567890.0

    def test_defaults_are_independent(self):
        """Each instance gets its own default collections."""
        a = InboundMessage(
            platform="cli", message_id="1", user_id="u", chat_id="c", chat_type="dm", content="a"
        )
        b = InboundMessage(
            platform="cli", message_id="2", user_id="u", chat_id="c", chat_type="dm", content="b"
        )
        a.mentions.append("x")
        assert b.mentions == []  # not shared


class TestPlatformUser:
    """PlatformUser dataclass."""

    def test_minimal(self):
        u = PlatformUser(user_id="ou_abc")
        assert u.user_id == "ou_abc"
        assert u.display_name == ""
        assert u.platform == ""

    def test_full(self):
        u = PlatformUser(
            user_id="ou_abc",
            display_name="Alice",
            platform="feishu",
            raw={"sender_id": {"open_id": "ou_abc"}},
        )
        assert u.display_name == "Alice"
        assert u.platform == "feishu"
        assert u.raw["sender_id"]["open_id"] == "ou_abc"


class TestSendResult:
    """SendResult dataclass."""

    def test_success(self):
        r = SendResult(success=True, message_id="msg_123")
        assert r.success is True
        assert r.message_id == "msg_123"
        assert r.error is None

    def test_failure(self):
        r = SendResult(success=False, error="timeout")
        assert r.success is False
        assert r.message_id == ""
        assert r.error == "timeout"


# ═══════════════════════════════════════════════════════
# PlatformAdapter ABC — interface contract
# ═══════════════════════════════════════════════════════


class TestPlatformAdapterABC:
    """Ensure the ABC enforces its contract."""

    def test_cannot_instantiate_base(self):
        with pytest.raises(TypeError):
            PlatformAdapter()  # abstract

    def test_concrete_must_implement_all(self):
        """All 6 abstract methods + platform_name must be implemented."""

        class Partial(PlatformAdapter):
            async def verify_request(self, raw): pass
            async def extract_message(self, raw): pass
            async def extract_user(self, raw): pass
            # missing send_message, send_reaction, platform_name

        with pytest.raises(TypeError):
            Partial()

    def test_fully_implemented_works(self):
        class Full(PlatformAdapter):
            async def verify_request(self, raw): return True
            async def extract_message(self, raw): return InboundMessage(platform="t", message_id="m", user_id="u", chat_id="c", chat_type="dm", content="")
            async def extract_user(self, raw): return PlatformUser(user_id="u")
            async def send_message(self, target, content, msg_type="text"): return SendResult(success=True)
            async def send_reaction(self, message_id, emoji): pass
            def platform_name(self): return "test"

        adapter = Full()
        assert adapter.platform_name() == "test"


# ═══════════════════════════════════════════════════════
# FeishuAdapter tests
# ═══════════════════════════════════════════════════════

FAKE_APP_ID = "cli_abc123"
FAKE_APP_SECRET = "secret_xyz"


@pytest.fixture
def feishu_adapter():
    return FeishuAdapter(app_id=FAKE_APP_ID, app_secret=FAKE_APP_SECRET)


class TestFeishuAdapterVerify:
    """Request verification."""

    def test_no_headers_trusted(self, feishu_adapter):
        """WebSocket events have no signature headers → trusted."""
        result = asyncio.run(feishu_adapter.verify_request({}))
        assert result is True

    def test_empty_headers_trusted(self, feishu_adapter):
        result = asyncio.run(feishu_adapter.verify_request({"_headers": {}}))
        assert result is True

    def test_valid_signature(self, feishu_adapter):
        """Signature from Feishu docs: SHA1(timestamp+nonce+secret+body)."""
        import hashlib

        body = {"event": {"type": "message"}}
        body_str = json.dumps(body, separators=(",", ":"))
        timestamp = "1234567890"
        nonce = "abcdef"

        sign_str = f"{timestamp}{nonce}{FAKE_APP_SECRET}{body_str}"
        expected = hashlib.sha1(sign_str.encode()).hexdigest()

        raw = {
            "_headers": {
                "x-lark-request-timestamp": timestamp,
                "x-lark-request-nonce": nonce,
                "x-lark-signature": expected,
            },
            "_body": body_str,
        }
        result = asyncio.run(feishu_adapter.verify_request(raw))
        assert result is True

    def test_tampered_signature(self, feishu_adapter):
        body_str = json.dumps({"event": {}}, separators=(",", ":"))
        timestamp = "1234567890"
        nonce = "abcdef"

        raw = {
            "_headers": {
                "x-lark-request-timestamp": timestamp,
                "x-lark-request-nonce": nonce,
                "x-lark-signature": "bad_signature",
            },
            "_body": body_str,
        }
        result = asyncio.run(feishu_adapter.verify_request(raw))
        assert result is False


class TestFeishuAdapterExtractMessage:
    """Message extraction from P2ImMessageReceiveV1 events."""

    def _make_event(self, **overrides):
        base = {
            "event": {
                "message": {
                    "message_id": "om_001",
                    "chat_id": "oc_chat1",
                    "chat_type": "dm",
                    "message_type": "text",
                    "content": json.dumps({"text": "hello world"}),
                    "create_time": "1700000000000",
                },
                "sender": {
                    "sender_id": {"open_id": "ou_user1", "name": "Alice"}
                },
            }
        }
        # Deep merge overrides
        merged = base
        for key, val in overrides.items():
            if isinstance(val, dict) and isinstance(merged.get(key), dict):
                merged[key].update(val)
            else:
                merged[key] = val
        return merged

    def test_basic_text_message(self, feishu_adapter):
        raw = self._make_event()
        msg = asyncio.run(feishu_adapter.extract_message(raw))
        assert msg.platform == "feishu"
        assert msg.message_id == "om_001"
        assert msg.content == "hello world"
        assert msg.chat_type == "dm"
        assert msg.mentions == []

    def test_group_chat_with_mentions(self, feishu_adapter):
        raw = self._make_event()
        raw["event"]["message"]["chat_type"] = "group"
        raw["event"]["message"]["content"] = json.dumps({"text": "hello @user1 @user2"})
        raw["event"]["mentions"] = [
            {"id": {"open_id": "ou_222"}},
            {"id": {"open_id": "ou_333"}},
        ]
        msg = asyncio.run(feishu_adapter.extract_message(raw))
        assert msg.chat_type == "group"
        assert msg.mentions == ["ou_222", "ou_333"]

    def test_reply_message(self, feishu_adapter):
        raw = self._make_event()
        raw["event"]["message"]["parent_id"] = "om_parent"
        msg = asyncio.run(feishu_adapter.extract_message(raw))
        assert msg.reply_to == "om_parent"

    def test_non_text_content(self, feishu_adapter, monkeypatch):
        """Image/file messages still produce valid InboundMessage.

        ⚠️ 契约变更（#240）：``image`` 消息不再退化成 ``[图片 / Image]`` ——
        保留 ``image_key`` 可操作引用；入站下载失败（这里没有真 token）时
        也必须**保留引用 + 失败原因**，消息本身不能丢。
        """
        from shepherd.gateway import feishu_adapter as fa

        async def _no_token(app_id, app_secret):
            raise RuntimeError("no token in unit test")

        monkeypatch.setattr(fa, "_fetch_tenant_token", _no_token)
        raw = self._make_event()
        raw["event"]["message"]["message_type"] = "image"
        raw["event"]["message"]["content"] = json.dumps({"image_key": "img_abc"})
        msg = asyncio.run(feishu_adapter.extract_message(raw))
        assert msg.content_type == "image"
        assert "[图片 image_key=img_abc]" in msg.content
        assert "获取失败" in msg.content

    def test_missing_fields_graceful(self, feishu_adapter):
        """Degraded event still produces a valid InboundMessage."""
        raw = {"event": {}}
        msg = asyncio.run(feishu_adapter.extract_message(raw))
        assert msg.platform == "feishu"
        assert msg.message_id == ""
        assert msg.content == ""

    def test_content_json_decode_error(self, feishu_adapter):
        """Malformed content JSON falls back to raw string."""
        raw = self._make_event()
        raw["event"]["message"]["content"] = "not valid json {{{"
        msg = asyncio.run(feishu_adapter.extract_message(raw))
        assert msg.content == "not valid json {{{"


class TestFeishuAdapterExtractUser:
    """User extraction."""

    def test_extract_valid_user(self, feishu_adapter):
        raw = {
            "event": {
                "sender": {
                    "sender_id": {
                        "open_id": "ou_user1",
                        "name": "Alice",
                    }
                }
            }
        }
        user = asyncio.run(feishu_adapter.extract_user(raw))
        # 统一身份（P2-B1）：只有 open_id 的事件 ⇒ 首次出现铸号，
        # ``user_id`` 是 16 位 uid；open_id 只做路由 / 显示名（见
        # tests/test_feishu_identity_claims.py 与 docs/design/unified-uid.md §六）。
        assert identity.is_uid(user.user_id)
        assert user.user_id != "ou_user1"
        assert user.display_name == "Alice"
        assert user.platform == "feishu"

    def test_extract_missing_sender(self, feishu_adapter):
        raw = {"event": {}}
        user = asyncio.run(feishu_adapter.extract_user(raw))
        assert user.user_id == ""
        assert user.platform == "feishu"

    def test_extract_empty_sender_id(self, feishu_adapter):
        raw = {"event": {"sender": {"sender_id": {}}}}
        user = asyncio.run(feishu_adapter.extract_user(raw))
        assert user.user_id == ""


class TestFeishuAdapterSendMessage:
    """Message sending."""

    @pytest.fixture(autouse=True)
    def clear_token_cache(self):
        """Clear the module-level token cache between tests."""
        from shepherd.gateway import feishu_adapter as mod
        mod._token_cache["token"] = ""
        mod._token_cache["expires_at"] = 0.0

    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_send_text_success(self, mock_post, feishu_adapter):
        mock_auth_resp = MagicMock()
        mock_auth_resp.json.return_value = {
            "code": 0,
            "tenant_access_token": "tok_xyz",
            "expire": 7200,
        }
        mock_auth_resp.raise_for_status.return_value = None

        mock_im_resp = MagicMock()
        mock_im_resp.json.return_value = {
            "code": 0,
            "data": {"message_id": "om_sent_001"},
        }
        mock_im_resp.raise_for_status.return_value = None

        mock_post.side_effect = [mock_auth_resp, mock_im_resp]

        result = asyncio.run(
            feishu_adapter.send_message("oc_chat1", "hello feishu")
        )
        assert result.success is True
        assert result.message_id == "om_sent_001"

    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_send_auth_failure(self, mock_post, feishu_adapter):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"code": 99991663, "msg": "invalid app secret"}
        mock_resp.raise_for_status.return_value = None
        mock_post.return_value = mock_resp

        result = asyncio.run(
            feishu_adapter.send_message("oc_chat1", "hi")
        )
        assert result.success is False
        assert "Auth failed" in (result.error or "")

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_send_im_error(self, mock_post, mock_token, feishu_adapter):
        mock_token.return_value = "tok_ok"
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "code": 230001,
            "msg": "msg text too long",
        }
        mock_resp.raise_for_status.return_value = None
        mock_post.return_value = mock_resp

        result = asyncio.run(
            feishu_adapter.send_message("oc_chat1", "x" * 50000)
        )
        assert result.success is False
        assert "msg text too long" in (result.error or "")


class TestFeishuAdapterMetadata:
    """Metadata and utility methods."""

    def test_platform_name(self, feishu_adapter):
        assert feishu_adapter.platform_name() == "feishu"


# ═══════════════════════════════════════════════════════
# FeishuAdapter reaction tests
# ═══════════════════════════════════════════════════════


class TestFeishuAdapterReaction:
    """Message reaction create/remove + processing-status hooks."""

    def _inbound(self, message_id="om_react_1", chat_id="oc_chat1"):
        return InboundMessage(
            platform="feishu",
            message_id=message_id,
            user_id="ou_user1",
            chat_id=chat_id,
            chat_type="dm",
            content="hi",
        )

    # ── send_reaction (HTTP layer) ──

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_send_reaction_success(self, mock_post, mock_token, feishu_adapter):
        mock_token.return_value = "tok_ok"
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "code": 0,
            "data": {"reaction_id": "rx_123"},
        }
        mock_resp.raise_for_status.return_value = None
        mock_post.return_value = mock_resp

        result = asyncio.run(
            feishu_adapter.send_reaction("om_react_1", "Typing")
        )
        assert result.success is True
        assert result.message_id == "rx_123"
        # Request path + body shape (emoji_type key, not Unicode char)
        args, kwargs = mock_post.call_args
        assert "/im/v1/messages/om_react_1/reactions" in str(args[0])
        assert kwargs["json"] == {"reaction_type": {"emoji_type": "Typing"}}

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_send_reaction_api_error(self, mock_post, mock_token, feishu_adapter):
        mock_token.return_value = "tok_ok"
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "code": 230006,
            "msg": "reaction not supported for this message",
        }
        mock_resp.raise_for_status.return_value = None
        mock_post.return_value = mock_resp

        result = asyncio.run(
            feishu_adapter.send_reaction("om_react_1", "Typing")
        )
        assert result.success is False
        assert "230006" in (result.error or "")

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_send_reaction_http_error(self, mock_post, mock_token, feishu_adapter):
        mock_token.return_value = "tok_ok"
        mock_post.side_effect = httpx.ConnectError("network down")

        result = asyncio.run(
            feishu_adapter.send_reaction("om_react_1", "Typing")
        )
        assert result.success is False
        assert "HTTP error" in (result.error or "")

    def test_send_reaction_empty_message_id(self, feishu_adapter):
        result = asyncio.run(feishu_adapter.send_reaction("", "Typing"))
        assert result.success is False

    # ── remove_reaction (HTTP layer) ──

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.delete")
    def test_remove_reaction_success(self, mock_delete, mock_token, feishu_adapter):
        mock_token.return_value = "tok_ok"
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"code": 0, "data": {}}
        mock_resp.raise_for_status.return_value = None
        mock_delete.return_value = mock_resp

        ok = asyncio.run(
            feishu_adapter.remove_reaction("om_react_1", "rx_123")
        )
        assert ok is True
        args, _ = mock_delete.call_args
        assert "/im/v1/messages/om_react_1/reactions/rx_123" in str(args[0])

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.delete")
    def test_remove_reaction_api_failure_silent(self, mock_delete, mock_token, feishu_adapter):
        mock_token.return_value = "tok_ok"
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"code": 230007, "msg": "reaction not found"}
        mock_resp.raise_for_status.return_value = None
        mock_delete.return_value = mock_resp

        ok = asyncio.run(
            feishu_adapter.remove_reaction("om_react_1", "rx_123")
        )
        assert ok is False

    def test_remove_reaction_empty_ids(self, feishu_adapter):
        assert asyncio.run(feishu_adapter.remove_reaction("", "rx")) is False
        assert asyncio.run(feishu_adapter.remove_reaction("om_x", "")) is False

    # ── processing-status hooks ──

    def test_start_records_pending_reaction(self, feishu_adapter):
        feishu_adapter.send_reaction = AsyncMock(
            return_value=SendResult(success=True, message_id="rx_1")
        )
        asyncio.run(feishu_adapter.on_processing_start(self._inbound()))
        assert feishu_adapter._pending_reactions["om_react_1"] == "rx_1"
        feishu_adapter.send_reaction.assert_awaited_once_with("om_react_1", "Typing")

    def test_start_dedupes_existing_pending(self, feishu_adapter):
        """探测路径已加过 → 钩子去重，不双触发。"""
        feishu_adapter._pending_reactions["om_react_1"] = "rx_old"
        feishu_adapter.send_reaction = AsyncMock(
            return_value=SendResult(success=True, message_id="rx_new")
        )
        asyncio.run(feishu_adapter.on_processing_start(self._inbound()))
        assert feishu_adapter._pending_reactions["om_react_1"] == "rx_old"
        feishu_adapter.send_reaction.assert_not_awaited()

    def test_start_skips_empty_message_id(self, feishu_adapter):
        feishu_adapter.send_reaction = AsyncMock()
        asyncio.run(feishu_adapter.on_processing_start(self._inbound(message_id="")))
        feishu_adapter.send_reaction.assert_not_awaited()

    def test_start_failure_leaves_no_pending(self, feishu_adapter):
        feishu_adapter.send_reaction = AsyncMock(
            return_value=SendResult(success=False, error="no permission")
        )
        asyncio.run(feishu_adapter.on_processing_start(self._inbound()))
        assert not feishu_adapter._pending_reactions

    def test_complete_success_removes_typing_no_badge(self, feishu_adapter):
        feishu_adapter._pending_reactions["om_react_1"] = "rx_1"
        feishu_adapter.remove_reaction = AsyncMock(return_value=True)
        feishu_adapter.send_reaction = AsyncMock(
            return_value=SendResult(success=True, message_id="badge")
        )
        asyncio.run(
            feishu_adapter.on_processing_complete(
                self._inbound(), PROCESSING_SUCCESS
            )
        )
        feishu_adapter.remove_reaction.assert_awaited_once_with("om_react_1", "rx_1")
        feishu_adapter.send_reaction.assert_not_awaited()
        assert "om_react_1" not in feishu_adapter._pending_reactions

    def test_complete_failure_adds_crossmark(self, feishu_adapter):
        feishu_adapter._pending_reactions["om_react_1"] = "rx_1"
        feishu_adapter.remove_reaction = AsyncMock(return_value=True)
        feishu_adapter.send_reaction = AsyncMock(
            return_value=SendResult(success=True, message_id="badge")
        )
        asyncio.run(
            feishu_adapter.on_processing_complete(
                self._inbound(), PROCESSING_FAILURE
            )
        )
        feishu_adapter.remove_reaction.assert_awaited_once_with("om_react_1", "rx_1")
        feishu_adapter.send_reaction.assert_awaited_once_with(
            "om_react_1", "CrossMark"
        )

    def test_complete_remove_failure_no_crossmark(self, feishu_adapter):
        """Typing 移除失败 → 不叠 CrossMark（避免矛盾状态），且保留 handle。"""
        feishu_adapter._pending_reactions["om_react_1"] = "rx_1"
        feishu_adapter.remove_reaction = AsyncMock(return_value=False)
        feishu_adapter.send_reaction = AsyncMock(
            return_value=SendResult(success=True, message_id="badge")
        )
        asyncio.run(
            feishu_adapter.on_processing_complete(
                self._inbound(), PROCESSING_FAILURE
            )
        )
        feishu_adapter.send_reaction.assert_not_awaited()
        # 移除失败保留 handle → 可重试，不让悬空 Typing 永久残留
        assert feishu_adapter._pending_reactions["om_react_1"] == "rx_1"

    def test_complete_remove_failure_then_retry_succeeds(self, feishu_adapter):
        """可重试路径：首次移除失败保留 handle，二次 complete 成功清除。"""
        feishu_adapter._pending_reactions["om_react_1"] = "rx_1"
        feishu_adapter.remove_reaction = AsyncMock(return_value=False)
        feishu_adapter.send_reaction = AsyncMock(
            return_value=SendResult(success=True, message_id="badge")
        )
        asyncio.run(
            feishu_adapter.on_processing_complete(
                self._inbound(), PROCESSING_FAILURE
            )
        )
        assert feishu_adapter._pending_reactions["om_react_1"] == "rx_1"

        # 重投重试：remove 这次成功 → handle 出队，Typing 徽章得以清理
        feishu_adapter.remove_reaction = AsyncMock(return_value=True)
        asyncio.run(
            feishu_adapter.on_processing_complete(
                self._inbound(), PROCESSING_SUCCESS
            )
        )
        assert "om_react_1" not in feishu_adapter._pending_reactions

    def test_complete_remove_failure_blocks_second_typing(self, feishu_adapter):
        """移除失败保留 handle → 后续 start 幂等命中，不叠第二个 Typing。"""
        feishu_adapter._pending_reactions["om_react_1"] = "rx_1"
        feishu_adapter.remove_reaction = AsyncMock(return_value=False)
        feishu_adapter.send_reaction = AsyncMock(
            return_value=SendResult(success=True, message_id="rx_new")
        )
        asyncio.run(
            feishu_adapter.on_processing_complete(
                self._inbound(), PROCESSING_SUCCESS
            )
        )
        asyncio.run(feishu_adapter.on_processing_start(self._inbound()))
        feishu_adapter.send_reaction.assert_not_awaited()
        assert feishu_adapter._pending_reactions["om_react_1"] == "rx_1"

    def test_complete_failure_no_pending_still_crossmark(self, feishu_adapter):
        """start 从未成功（无 Typing）但处理失败 → 仍补 CrossMark 提示用户。"""
        feishu_adapter.send_reaction = AsyncMock(
            return_value=SendResult(success=True, message_id="badge")
        )
        asyncio.run(
            feishu_adapter.on_processing_complete(
                self._inbound(), PROCESSING_FAILURE
            )
        )
        feishu_adapter.send_reaction.assert_awaited_once_with(
            "om_react_1", "CrossMark"
        )


# ═══════════════════════════════════════════════════════
# CLIAdapter tests
# ═══════════════════════════════════════════════════════


@pytest.fixture
def cli_adapter():
    return CLIAdapter()


class TestCLIAdapterVerify:
    def test_always_trusted(self, cli_adapter):
        assert asyncio.run(cli_adapter.verify_request({})) is True


class TestCLIAdapterExtractMessage:
    """Message extraction from stdin-style input."""

    def test_basic_message(self, cli_adapter):
        raw = {"content": "hello terminal"}
        msg = asyncio.run(cli_adapter.extract_message(raw))
        assert msg.platform == "cli"
        assert msg.content == "hello terminal"
        assert msg.chat_type == "dm"
        assert msg.user_id == os.getenv("USER", "local")

    def test_session_scoped_chat_id(self, cli_adapter):
        raw = {"content": "hi", "session": "mysession"}
        msg = asyncio.run(cli_adapter.extract_message(raw))
        assert msg.chat_id.endswith(":mysession")

    def test_empty_content(self, cli_adapter):
        raw = {}
        msg = asyncio.run(cli_adapter.extract_message(raw))
        assert msg.content == ""

    def test_non_string_content_coerced(self, cli_adapter):
        raw = {"content": 12345}
        msg = asyncio.run(cli_adapter.extract_message(raw))
        assert msg.content == "12345"

    @patch.dict(os.environ, {"USER": "root"}, clear=True)
    def test_user_from_env(self, cli_adapter):
        raw = {"content": "hi"}
        msg = asyncio.run(cli_adapter.extract_message(raw))
        assert msg.user_id == "root"


class TestCLIAdapterExtractUser:
    def test_extract_user(self, cli_adapter):
        user = asyncio.run(cli_adapter.extract_user({}))
        assert user.user_id == os.getenv("USER", "local")
        assert user.platform == "cli"


class TestCLIAdapterSend:
    """Message output."""

    def test_send_message_stdout(self, cli_adapter, capsys):
        result = asyncio.run(cli_adapter.send_message("", "hello stdout"))
        captured = capsys.readouterr()
        assert result.success is True
        assert "hello stdout" in captured.out

    def test_send_message_success_result(self, cli_adapter):
        result = asyncio.run(cli_adapter.send_message("", "test"))
        assert result.success is True
        assert result.message_id.startswith("cli-out-")
        assert result.error is None

    def test_send_reaction_noop(self, cli_adapter):
        """Should not raise; no-op returns failure SendResult."""
        result = asyncio.run(cli_adapter.send_reaction("msg_001", "👍"))
        assert result.success is False


class TestCLIAdapterMetadata:
    def test_platform_name(self, cli_adapter):
        assert cli_adapter.platform_name() == "cli"


# ═══════════════════════════════════════════════════════
# 消息编辑（可选能力）：PUT + 3 次尝试 + 永久/瞬时错误分类
# 设计 docs/design/ack-and-status.md §2.8.2 ②④
# ═══════════════════════════════════════════════════════


class TestEditCapabilityProbe:
    """能力探测判据：``type(adapter).edit_message`` 是否覆写过基类实现."""

    def test_base_adapter_reports_no_capability(self):
        assert PlatformAdapter.edit_message(None, "om_x", "body") is False
        from shepherd.gateway.cli_adapter import CLIAdapter as _CLI

        assert has_edit_capability(_CLI()) is False

    def test_feishu_adapter_reports_capability(self, feishu_adapter):
        assert has_edit_capability(feishu_adapter) is True

    def test_unknown_double_is_treated_as_no_capability(self):
        """测试替身 / 非标准适配器 ⇒ 保守按**无**能力（回落逐条发，内容不丢）."""
        assert has_edit_capability(MagicMock()) is False
        assert has_edit_capability(None) is False


class TestEditResponseClassification:
    """编辑响应 ⇒ ok / transient / permanent（纯函数）."""

    def test_success(self):
        assert classify_edit_response(200, {"code": 0}) == "ok"
        assert classify_edit_response(200, {"code": 0, "msg": "success"}) == "ok"

    def test_permanent_codes_do_not_retry(self):
        for code in ("230072", "230075", "230054", "230071", "230110", "232009", "99992354"):
            assert code in EDIT_PERMANENT_CODES
            assert classify_edit_response(400, {"code": int(code)}) == "permanent"

    def test_rate_limit_is_transient(self):
        # 频控是 HTTP 400 + code 99991400（不是 429、也没有 Retry-After）
        assert classify_edit_response(400, {"code": 99991400, "msg": "rate limit"}) == "transient"

    def test_server_error_is_transient(self):
        assert classify_edit_response(500, {"code": 2200, "msg": "internal"}) == "transient"

    def test_unknown_api_error_is_transient(self):
        assert classify_edit_response(200, {"code": 123456}) == "transient"


class TestFeishuAdapterEditMessage:
    """``PUT /im/v1/messages/:message_id``（**不是** PATCH —— 那是卡片接口）."""

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.put")
    def test_edit_success_sends_full_content(self, mock_put, mock_token, feishu_adapter):
        mock_token.return_value = "tok_ok"
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"code": 0, "data": {"message_id": "om_x"}}
        mock_put.return_value = resp

        assert feishu_adapter.edit_message("om_x", "line-1\nline-2") is True
        assert mock_put.call_count == 1
        assert mock_put.call_args[0][0].endswith("/im/v1/messages/om_x")
        payload = mock_put.call_args.kwargs["json"]
        assert payload["msg_type"] == "text"
        assert json.loads(payload["content"]) == {"text": "line-1\nline-2"}
        assert feishu_adapter.last_edit_error == ""

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.put")
    def test_permanent_error_does_not_retry(self, mock_put, mock_token, feishu_adapter):
        """永久错误（编辑窗口已过）⇒ **首次即放弃**（不白跑 3 次）."""
        mock_token.return_value = "tok_ok"
        resp = MagicMock()
        resp.status_code = 400
        resp.json.return_value = {"code": 230075, "msg": "edit window expired"}
        mock_put.return_value = resp

        assert feishu_adapter.edit_message("om_x", "x") is False
        assert mock_put.call_count == 1
        assert "230075" in feishu_adapter.last_edit_error

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.put")
    def test_transient_error_is_retried_then_succeeds(self, mock_put, mock_token, feishu_adapter):
        mock_token.return_value = "tok_ok"
        limited = MagicMock()
        limited.status_code = 400
        limited.json.return_value = {"code": 99991400, "msg": "rate limit"}
        ok = MagicMock()
        ok.status_code = 200
        ok.json.return_value = {"code": 0}
        mock_put.side_effect = [limited, ok]

        assert feishu_adapter.edit_message("om_x", "x") is True
        assert mock_put.call_count == 2

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.put")
    def test_transient_error_gives_up_after_max_attempts(self, mock_put, mock_token, feishu_adapter):
        mock_token.return_value = "tok_ok"
        resp = MagicMock()
        resp.status_code = 400
        resp.json.return_value = {"code": 99991400, "msg": "rate limit"}
        mock_put.return_value = resp

        assert feishu_adapter.edit_message("om_x", "x") is False
        assert mock_put.call_count == EDIT_MAX_ATTEMPTS

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.put")
    def test_network_error_is_retried_and_never_raises(
        self, mock_put, mock_token, feishu_adapter
    ):
        mock_token.return_value = "tok_ok"
        mock_put.side_effect = httpx.ConnectError("boom")

        assert feishu_adapter.edit_message("om_x", "x") is False
        assert mock_put.call_count == EDIT_MAX_ATTEMPTS
        assert "HTTP error" in feishu_adapter.last_edit_error

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.put")
    def test_auth_failure_degrades_without_retry(self, mock_put, mock_token, feishu_adapter):
        mock_token.side_effect = RuntimeError("invalid app secret")

        assert feishu_adapter.edit_message("om_x", "x") is False
        assert mock_put.call_count == 0
        assert "auth failed" in feishu_adapter.last_edit_error

    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.put")
    def test_empty_message_id_is_refused(self, mock_put, feishu_adapter):
        assert feishu_adapter.edit_message("", "x") is False
        assert mock_put.call_count == 0
