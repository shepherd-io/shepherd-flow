"""飞书入口统一身份（P2-B1）· Feishu ingress identity: claims → uid.

真源：``docs/design/unified-uid.md`` §五（解析流程）/ §六（渠道接入契约）/ §八（双读期）

本卡验收（看板卡「飞书入口改 uid」）：
1. 同一 ``union_id``、不同 ``open_id`` 的两条事件 ⇒ **同一个 uid**
2. 只有 ``open_id``（无 union_id）⇒ 仍能解析 / 铸号，绑定记在 ``app`` 级
3. 缺 claim ⇒ 不崩溃；解析不出 ⇒ 进 ``identity_unresolved``，消息不丢（回落 open_id）
4. 会话键 / 记忆键确实写 uid；旧键（``ou_…``）双读仍命中历史会话

纪律：判据是**调用点行为**（适配器 / 会话管理器 / 刻印闸门实际收到的值），
不是「函数存在」。
"""

from __future__ import annotations

import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

from shepherd import identity
from shepherd.gateway import feishu_identity
from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import ContextAssembler, GatewayCore, SessionManager
from shepherd.gateway.delivery import DeliveryEngine
from shepherd.gateway.feishu_adapter import FeishuAdapter
from shepherd.gateway.router import AgentRouter
from shepherd.identity_store import IdentityStore, claim_scope

CHAT_ID = "oc_identity_chat"


# ── fixtures ──────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def identity_db(tmp_path, monkeypatch):
    """每个用例一个独立身份库 —— 绝不落进真实 ``~/.shepherd/data/identity.db``.

    ``feishu_identity`` 进程内复用解析链（按库路径重建）⇒ 用例之间还要清缓存。
    """
    path = tmp_path / "identity" / "identity.db"
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(profiles))
    monkeypatch.delenv(feishu_identity.LEGACY_ENV, raising=False)
    feishu_identity.reset_cache()
    yield str(path)
    feishu_identity.reset_cache()


@pytest.fixture
def feishu_adapter():
    return FeishuAdapter(app_id="cli_test_app", app_secret="secret")


def _sender(*, union_id: str = "", open_id: str = "", user_id: str = "", name: str = "Alice"):
    """``event.sender`` 形状 —— 与飞书事件实测一致（三个标识可同时出现）。"""
    sender_id: dict[str, str] = {}
    if union_id:
        sender_id["union_id"] = union_id
    if open_id:
        sender_id["open_id"] = open_id
    if user_id:
        sender_id["user_id"] = user_id
    if name:
        sender_id["name"] = name
    return {"sender_id": sender_id, "sender_type": "user", "name": name}


def _event(*, union_id: str = "", open_id: str = "", user_id: str = "", text: str = "hello"):
    """完整消息事件（适配器 extract_message 的入参形状）。"""
    import json as _json

    return {
        "event": {
            "message": {
                "message_id": "om_identity_001",
                "chat_id": CHAT_ID,
                "chat_type": "dm",
                "message_type": "text",
                "content": _json.dumps({"text": text}),
                "create_time": "1700000000000",
            },
            "sender": _sender(
                union_id=union_id, open_id=open_id, user_id=user_id
            ),
        }
    }


# ── 1. claims 解析：union_id 做身份 ───────────────────────────────────


class TestClaimsResolution:
    def test_same_union_id_different_open_id_same_uid(self):
        """同一个人在**两个自建应用**里（open_id 不同）⇒ 同一个 uid。"""
        union_id = "on_shared_person"

        first = feishu_identity.resolve_sender(
            _sender(union_id=union_id, open_id="ou_app_a")
        )
        second = feishu_identity.resolve_sender(
            _sender(union_id=union_id, open_id="ou_app_b")
        )

        assert identity.is_uid(first.uid), f"uid 形状不合格：{first.uid!r}"
        assert len(first.uid) == 16
        assert first.uid == second.uid
        # 首次 appearance ⇒ 铸号；第二个应用按 union_id 绑定命中
        assert first.created is True
        assert second.created is False
        assert second.matched_by == "binding"
        # open_id 只做路由 —— 各自保留，不参与身份
        assert (first.open_id, second.open_id) == ("ou_app_a", "ou_app_b")

    def test_claim_order_union_before_open(self):
        """申报顺序固定 union_id → open_id → user_id（强 → 弱）。"""
        pairs = feishu_identity.claims_from_sender_id(
            {"user_id": "u_1", "open_id": "ou_1", "union_id": "on_1"}
        )
        assert pairs == [
            ("union_id", "on_1"),
            ("open_id", "ou_1"),
            ("user_id", "u_1"),
        ]

    def test_open_id_only_creates_app_scope_binding(self):
        """无 union_id ⇒ 仍能解析/铸号，绑定落在 ``app`` 级。"""
        open_id = "ou_only_open_id"
        result = feishu_identity.resolve_sender(_sender(open_id=open_id))

        assert identity.is_uid(result.uid)
        assert result.created is True
        assert result.user_id == result.uid

        with IdentityStore() as store:
            bound = store.lookup_binding("feishu", "open_id", open_id)
        assert bound is not None
        assert bound.uid == result.uid
        assert bound.scope == "app"
        assert claim_scope("open_id") == "app"
        assert claim_scope("union_id") == "tenant"

    def test_empty_sender_does_not_crash(self):
        """缺全部 claim ⇒ 不崩溃、返回空身份（无键可记，不写账本）。"""
        empty = feishu_identity.resolve_sender({"sender_id": {}})
        assert empty.uid == ""
        assert empty.user_id == ""
        assert empty.anonymous is True

        no_sender = feishu_identity.resolve_sender(None)
        assert no_sender.uid == ""
        assert no_sender.user_id == ""

    def test_unresolved_logged_and_message_not_dropped(self):
        """解析不出 ⇒ 进 ``identity_unresolved`` + user_id 回落 open_id（不丢消息）。"""
        open_id = "ou_unknown_person"
        result = feishu_identity.resolve_sender_id(
            {"open_id": open_id}, allow_create=False
        )

        assert result.uid == ""
        assert result.anonymous is True
        # 回落路由键：消息照常能路由、能回发
        assert result.user_id == open_id

        with IdentityStore() as store:
            rows = [
                r
                for r in store.list_unresolved()
                if r["channel"] == "feishu" and r["external_id"] == open_id
            ]
        assert rows, "未识别必须留审计行（identity_unresolved）"
        assert rows[0]["claim"] == "open_id"

    def test_resolver_failure_falls_back_to_open_id(self, monkeypatch):
        """解析链坏掉 ⇒ 回落 open_id，不抛给入站路径（消息不丢）。"""

        def _boom():
            raise RuntimeError("identity db unavailable")

        monkeypatch.setattr(feishu_identity, "_get_resolver", _boom)
        result = feishu_identity.resolve_sender(
            _sender(union_id="on_boom", open_id="ou_boom")
        )
        assert result.uid == ""
        assert result.user_id == "ou_boom"

    def test_legacy_kill_switch(self, monkeypatch):
        """``SHEPHERD_IDENTITY_LEGACY_FEISHU=1`` ⇒ 旧行为（身份 = open_id，不铸号）。"""
        monkeypatch.setenv(feishu_identity.LEGACY_ENV, "1")
        result = feishu_identity.resolve_sender(
            _sender(union_id="on_legacy", open_id="ou_legacy")
        )
        assert result.uid == ""
        assert result.user_id == "ou_legacy"
        with IdentityStore() as store:
            assert store.lookup_binding("feishu", "union_id", "on_legacy") is None


# ── 2. 适配器：user_id = uid，open_id 留在路由/别名 ───────────────────


class TestFeishuAdapterUsesUid:
    def test_extract_message_user_id_is_uid(self, feishu_adapter):
        raw = _event(union_id="on_adapter", open_id="ou_adapter")

        msg = __import__("asyncio").run(feishu_adapter.extract_message(raw))

        assert identity.is_uid(msg.user_id), f"会话 / 记忆键必须是 uid：{msg.user_id!r}"
        assert msg.identity_aliases == ["ou_adapter"], "旧键必须带下来（只读）"
        assert msg.chat_id == CHAT_ID

    def test_extract_user_and_message_agree(self, feishu_adapter):
        raw = _event(union_id="on_agree", open_id="ou_agree")

        user = __import__("asyncio").run(feishu_adapter.extract_user(raw))
        msg = __import__("asyncio").run(feishu_adapter.extract_message(raw))

        assert user.user_id == msg.user_id
        assert identity.is_uid(user.user_id)
        assert user.display_name == "Alice"

    def test_same_person_two_apps_one_user_id(self, feishu_adapter):
        """两个应用（open_id 不同）的同一人 ⇒ 适配器给出的 user_id 相同。"""
        import asyncio

        a = asyncio.run(
            feishu_adapter.extract_message(_event(union_id="on_two", open_id="ou_two_a"))
        )
        b = asyncio.run(
            feishu_adapter.extract_message(_event(union_id="on_two", open_id="ou_two_b"))
        )
        assert a.user_id == b.user_id
        assert identity.is_uid(a.user_id)


# ── 3. 会话键 / 记忆键写 uid ＋ 双读期 ────────────────────────────────


def _binding_rows(db_path: str) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        return {row[0] for row in conn.execute("SELECT user_id FROM session_bindings")}


def _session_user_ids(db_path: str) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        return {row[0] for row in conn.execute("SELECT user_id FROM sessions")}


class TestSessionKeys:
    def test_new_session_written_with_uid(self, tmp_path):
        db = str(tmp_path / "sessions.db")
        sm = SessionManager(db_path=db)
        sm.ensure_schema()
        uid = feishu_identity.resolve_sender(
            _sender(union_id="on_session", open_id="ou_session")
        ).uid
        assert identity.is_uid(uid)

        sid = sm.get_or_create(
            user_id=uid, chat_id=CHAT_ID, chat_type="dm", legacy_user_ids=("ou_session",)
        )
        assert sid

        assert _session_user_ids(db) == {uid}, "sessions.user_id 必须是 uid"
        assert _binding_rows(db) == {uid}, "新写入只写 uid（不写 open_id）"

    def test_legacy_session_still_readable(self, tmp_path):
        """双读期：历史会话按 ``ou_…`` 存 ⇒ 按 uid 查不到时仍能命中，不重复开新会话。

        复用要求「同一智能体」（空 profile 一律开新会话，fail-closed）⇒ 两次调用
        都带同一个 profile：被测的是**旧键双读**，不是跨 profile 的命中。
        """
        db = str(tmp_path / "legacy.db")
        sm = SessionManager(db_path=db)
        sm.ensure_schema()
        legacy_sid = sm.get_or_create(
            user_id="ou_legacy_key", chat_id=CHAT_ID, chat_type="dm",
            profile_id="agent-a",
        )
        sm.save_message(legacy_sid, "user", "old turn")

        uid = feishu_identity.resolve_sender(
            _sender(union_id="on_legacy_read", open_id="ou_legacy_key")
        ).uid
        assert identity.is_uid(uid)

        sid = sm.get_or_create(
            user_id=uid,
            chat_id=CHAT_ID,
            chat_type="dm",
            profile_id="agent-a",
            legacy_user_ids=("ou_legacy_key",),
        )

        assert sid == legacy_sid, "旧键命中的历史会话必须复用（双读生效）"
        # 命中旧键 ⇒ 补一条 uid 绑定；旧键绑定保留（历史行不动）
        assert uid in _binding_rows(db)

    def test_router_reads_legacy_user_binding(self, tmp_path):
        """路由绑定双读：历史 user_bindings 按 open_id 存 ⇒ uid 也能路由到同一 profile。"""
        router = AgentRouter(
            mode="shared",
            db_path=str(tmp_path / "router.db"),
            profile_names=["agent-a", "agent-b"],
            default_profile="agent-b",
        )
        import asyncio

        asyncio.run(router.set_binding("ou_router_legacy", "agent-a"))

        msg = InboundMessage(
            platform="feishu",
            message_id="om_router",
            user_id="7ZZZZZZZZZZZZZZZ",
            chat_id=CHAT_ID,
            chat_type="dm",
            content="hi",
            identity_aliases=["ou_router_legacy"],
        )
        assert asyncio.run(router.route(msg)) == ["agent-a"]


class TestMemoryKeys:
    @pytest.mark.asyncio
    async def test_memory_gate_receives_uid(self, tmp_path):
        """刻印闸门收到的 ``user_id`` 必须是 uid（memories.user_id 的唯一来源）。"""
        uid = feishu_identity.resolve_sender(
            _sender(union_id="on_memory", open_id="ou_memory")
        ).uid
        assert identity.is_uid(uid)

        extracted: list[str] = []

        class _Gate:
            async def extract(self, **kwargs):
                extracted.append(kwargs["user_id"])
                return None

        db = str(tmp_path / "core.db")
        sm = SessionManager(db_path=db)
        sm.ensure_schema()
        sid = sm.get_or_create(user_id=uid, chat_id=CHAT_ID, chat_type="dm")
        sm.save_message(sid, "user", "hi")
        sm.save_message(sid, "assistant", "hello")

        adapter = MagicMock(spec=PlatformAdapter)
        adapter.platform_name.return_value = "feishu"
        adapter.verify_request = AsyncMock(return_value=True)
        adapter.extract_user = AsyncMock(
            return_value=PlatformUser(user_id=uid, platform="feishu")
        )
        adapter.extract_message = AsyncMock(
            return_value=InboundMessage(
                platform="feishu",
                message_id="om_mem",
                user_id=uid,
                chat_id=CHAT_ID,
                chat_type="dm",
                content="hello",
                identity_aliases=["ou_memory"],
            )
        )
        adapter.send_message = AsyncMock(
            return_value=SendResult(success=True, message_id="om_reply")
        )
        adapter.send_reaction = AsyncMock()

        router = AgentRouter(
            mode="shared",
            db_path=str(tmp_path / "router_mem.db"),
            profile_names=["agent-a"],
            default_profile="agent-a",
        )

        async def fake_agent(user_message, config, **kwargs):
            return "OK"

        core = GatewayCore(
            adapter=adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=sm,
            context_assembler=ContextAssembler(),
            agent_fn=fake_agent,
            profile_config_loader=lambda profile_id: {
                "model": {"default": "test"},
                "max_turns": 1,
            },
            memory_gate=_Gate(),
        )

        await core.process({"event": {"message": {"message_id": "om_mem"}}})

        assert extracted, "刻印闸门没跑 ⇒ 本用例没验证到记忆键"
        assert extracted == [uid], f"记忆键必须是 uid：{extracted!r}"
        assert _session_user_ids(db) == {uid}
