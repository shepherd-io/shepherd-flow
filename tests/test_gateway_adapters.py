"""Unit tests for Phase 2 — PlatformAdapter + FeishuAdapter + CLIAdapter.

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

import pytest

from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.feishu_adapter import FeishuAdapter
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

    def test_non_text_content(self, feishu_adapter):
        """Image/file messages still produce valid InboundMessage."""
        raw = self._make_event()
        raw["event"]["message"]["message_type"] = "image"
        raw["event"]["message"]["content"] = json.dumps({"image_key": "img_abc"})
        msg = asyncio.run(feishu_adapter.extract_message(raw))
        assert msg.content_type == "image"
        assert msg.content == "[图片 / Image]"  # 非文本消息转为占位符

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
        assert user.user_id == "ou_user1"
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

    def test_send_reaction_noop(self, feishu_adapter):
        """send_reaction is currently a no-op; should not raise."""
        asyncio.run(feishu_adapter.send_reaction("msg_001", "👍"))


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
        """Should not raise."""
        asyncio.run(cli_adapter.send_reaction("msg_001", "👍"))


class TestCLIAdapterMetadata:
    def test_platform_name(self, cli_adapter):
        assert cli_adapter.platform_name() == "cli"
