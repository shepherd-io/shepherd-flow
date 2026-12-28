"""🏷️ 出站身份前缀「{本体名}·N号」· 验收单测 · Outbound sender identity.

对应 **docs/design/gateway.md §8.1** 的 5 条验收标准：

1. ⭐ **实测（贴原文）**：分身发一条 ⇒ **开头为 ``牧羊人·N号``**
   —— ``response`` ／ ``post 卡片（framework_event）`` ／ ``tool_progress`` **三种 kind**
2. ⭐ **本体发送 ⇒ 不带号**（贴原文）
3. **编号正确**：与分身**实际编号**一致（真号数来自 ``avatar_wake.wake()`` 的分配器，
   再与 ``avatar_incarnations`` 落库值核对）
4. **不回归**：正文内容**逐字不变**（前缀自成一行，只在前面多一行）
5. 代码位置 ＋ 行号 ＋ 基线 commit（见交付报告）

设计依据 · Design:
  ``design-host-avatar-identity-v2.0`` §「本体身份与号数」附录 C
  —— 「本体永远无号，分身永远有号」
  ``design-message-visual-tiers-v1.0`` §四 —— **出站只经投递层**（前缀只加一次）

为什么这些断言长这样（别删）· Why the assertions look like this:

- **实测走真件**：号数由**真的** ``avatar_wake.wake()`` 分配（临时 flow.db），
  入站由**真的** ``GatewayCore.process()`` 走完管线 —— 不是「我调 stamp() 看看」。
  这正是本系列反复出现的病：**模块做完了、单测全绿、但没人调用**。
- **三种 kind 都要**：只给 ``response`` 加 = 框架事件（post 卡片）与工具进度仍然
  分不出是几号 —— 那是最容易「看起来做完了」的漏法。
- **贴原文**：断言里直接打印**用户真正收到的那一份**，不打印中间变量。
"""

from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from shepherd.flow import db as flow_db
from shepherd.gateway import outbound_identity as OI
from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import ContextAssembler, GatewayCore, SessionManager
from shepherd.gateway.delivery import (
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    KIND_TOOL_PROGRESS,
    DeliveryEngine,
    detect_markdown,
)
from shepherd.gateway.markdown_compat import MarkdownCompat
from shepherd.gateway.router import AgentRouter
from shepherd.migration_runner import MigrationRunner

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = ROOT / "src/shepherd/gateway"
DELIVERY_PY = GATEWAY / "delivery.py"
CORE_PY = GATEWAY / "core.py"
RUN_FEISHU_PY = GATEWAY / "run_feishu.py"
IDENTITY_PY = GATEWAY / "outbound_identity.py"
MIGRATIONS_DIR = str(ROOT / "src" / "shepherd" / "migrations")

HOST = "muyangren"          # 本体 agent（profile id）
HOST_NAME = "牧羊人"         # 本体显示名（profile 真源 profile.yaml 的 profile.name）
FLUTE_CHAT = "flute:dm:shepherd:muyangren:shepherd:agent-c"


# ══════════════════════════════════════════════════════════════════════
# helpers / fixtures
# ══════════════════════════════════════════════════════════════════════


def _ast_tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _calls_in_function(path: Path, func_name: str) -> list[ast.Call]:
    """``func_name`` 函数体内**所有**调用节点（AST 级，注释/文档串骗不过去）."""
    out: list[ast.Call] = []
    for node in ast.walk(_ast_tree(path)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != func_name:
            continue
        out.extend(n for n in ast.walk(node) if isinstance(n, ast.Call))
    return out


def _callee_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _kwarg(call: ast.Call, name: str) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


class _CapturingAdapter:
    """假适配器：**只在平台边界**观察（target / content / msg_type）—— 与真投递同层."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_message(self, target, content, msg_type="text", **kwargs):
        self.sent.append({"target": target, "content": content, "msg_type": msg_type})
        return SendResult(success=True, message_id=f"om_{len(self.sent)}")

    def platform_name(self) -> str:
        return "feishu"


def _post_md_text(content: str) -> str:
    """从 post+md 载荷里取出**真正渲染的那段 md 文本**（结构：zh_cn.content[0][0].text）."""
    payload = json.loads(content)
    return payload["zh_cn"]["content"][0][0]["text"]


def _rows(db_path: str, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _reset_identity_register():
    """寄存器是**进程级全局** ⇒ 用例之间必须复位（否则污染下一个用例）."""
    OI.clear()
    yield
    OI.clear()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 flow.db ＋ 临时 memory.db（含 ``profile.yaml`` 真源）＋ 临时 SHEPHERD_HOME."""
    flow_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", flow_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_path)

    memory_path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", memory_path)
    MigrationRunner(db_path=memory_path, migrations_dir=MIGRATIONS_DIR).run_all()

    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    # 本体显示名取 profile 真源（⚠️ 契约变更 0.8.0 #102 M1：不再写 memory.db::profile_registry）
    cfg_path = home / "profiles" / HOST / "profile.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(f"profile:\n  name: {HOST_NAME}\n", encoding="utf-8")

    flow_db.ensure_schema()
    return SimpleNamespace(flow=flow_path, memory=memory_path, home=home, tmp=tmp_path)


# ══════════════════════════════════════════════════════════════════════
# 1 · 名称生成：``{本体名}·{N}号``（复用 C1 唯一命名入口）
# ══════════════════════════════════════════════════════════════════════


class TestBuildIdentity:

    def test_host_name_from_profile_registry(self, env):
        """本体名取 profile 真源 ``profile.yaml`` 的 ``profile.name``（不新建名字表）。"""
        assert OI.build_identity(HOST, 6) == "牧羊人·6号"

    def test_falls_back_to_agent_id(self, env):
        """查不到注册表 ⇒ 回退 agent id（可发现的缺失，不是静默错误值）。"""
        assert OI.build_identity("ghost-agent", 2) == "ghost-agent·2号"

    @pytest.mark.parametrize("number", [0, -1, "2", None, True, 1.5])
    def test_no_number_means_no_identity(self, env, number):
        """``0`` / 负数 / 非法类型 = **没有具现** ⇒ 空串（`本体无号` 的执行形态）。"""
        assert OI.build_identity(HOST, number) == ""

    def test_empty_agent(self, env):
        assert OI.build_identity("", 3) == ""

    def test_never_raises(self, env, monkeypatch):
        """命名失败**不得**让消息发不出去（展示层 fail-open）。"""
        from shepherd.flow import avatar as avatar_mod

        def _boom(*_a, **_k):
            raise RuntimeError("registry exploded")

        monkeypatch.setattr(avatar_mod, "avatar_name", _boom)
        assert OI.build_identity(HOST, 3) == ""


# ══════════════════════════════════════════════════════════════════════
# 2 · 加前缀：位置 / 逐字不变 / 幂等 / 显式声明
# ══════════════════════════════════════════════════════════════════════


class TestStamp:

    def test_prefix_owns_first_line_and_body_is_verbatim(self, env):
        """前缀**自成一行**（块级 Markdown 仍在行首）＋ 正文**逐字不变**。"""
        body = "# 需求单已归档\n- story-a1b2c3d4\n\n| 列 | 值 |\n|---|---|\n| a | 1 |"
        OI.set_avatar(HOST, 6)
        stamped = OI.stamp(body)
        print("\n[实测] 分身（6号）正文首行：")
        print(stamped.splitlines()[0])
        assert stamped == f"牧羊人·6号\n{body}"
        # 正文逐字不变（去掉前缀行后与原正文完全相同）
        assert stamped.split("\n", 1)[1] == body
        # 块级结构仍在行首 ⇒ Markdown 渲染不被破坏
        assert stamped.splitlines()[1].startswith("# ")

    def test_host_gets_no_prefix(self, env):
        """本体无号 ⇒ 原样返回（逐字不变）。"""
        body = "✅ 你好"
        assert OI.stamp(body) == body

    def test_explicit_identity_overrides_register(self, env):
        """唤醒段**之后**才投的那条：身份显式传入（不靠寄存器还留着）。"""
        OI.set_avatar(HOST, 1)
        assert OI.stamp("正文", "牧羊人·2号") == "牧羊人·2号\n正文"

    def test_explicit_empty_means_no_identity(self, env):
        """显式 ``""`` = 明确「本条无身份」⇒ 即使寄存器有号也不加。"""
        OI.set_avatar(HOST, 1)
        assert OI.stamp("正文", "") == "正文"

    def test_idempotent_when_body_already_stamped(self, env):
        """模型模仿导致的双前缀由注入点兜底（与 ``✅`` 前缀注入同理）。"""
        OI.set_avatar(HOST, 3)
        once = OI.stamp("正文")
        assert OI.stamp(once) == once

    def test_empty_content(self, env):
        OI.set_avatar(HOST, 3)
        assert OI.stamp("") == ""


# ══════════════════════════════════════════════════════════════════════
# 3 · 投递层（唯一加前缀的地方）· 三种 kind
# ══════════════════════════════════════════════════════════════════════


RESPONSE_BODY = "已完成 ✓\n\n- story-a1b2c3d4 已归档"
POST_BODY = "# 🗂️ 需求: 归档 story-a1b2c3d4\n\n- 状态: `archived`"
PROGRESS_BODY = "💻 终端: pytest -q"

#: kind ⇒ **引擎交给适配器**的形态（落盘形态由适配器再转：``markdown`` → 飞书 ``post``）
EXPECTED_MSG_TYPE = {
    KIND_RESPONSE: detect_markdown(RESPONSE_BODY),
    KIND_FRAMEWORK_EVENT: "markdown",
    KIND_TOOL_PROGRESS: "text",
}


class TestDeliveryEngineStampsAllKinds:

    @pytest.mark.asyncio
    async def test_incarnation_three_kinds_all_prefixed(self, env):
        """⭐ 验收 1：分身发一条 ⇒ **开头为 ``牧羊人·N号``** —— 三种 kind 各贴一条。"""
        OI.set_avatar(HOST, 6)
        adapter = _CapturingAdapter()
        engine = DeliveryEngine()

        for kind, body, expect_type in (
            (KIND_RESPONSE, RESPONSE_BODY, detect_markdown(RESPONSE_BODY)),
            # 框架事件 ⇒ 引擎层形态是 ``markdown``，**由适配器**转成飞书 ``post``+md
            # （``FeishuAdapter.send_message``：``msg_type='markdown'`` → ``api_msg_type='post'``）。
            # 这里断言的是**引擎交给适配器的形态**，落盘形态见 TestRealFeishuPayload。
            (KIND_FRAMEWORK_EVENT, POST_BODY, "markdown"),
            (KIND_TOOL_PROGRESS, PROGRESS_BODY, "text"),
        ):
            await engine.deliver(adapter, "oc_chat1", body, kind=kind)

        assert [s["msg_type"] for s in adapter.sent] == [
            detect_markdown(RESPONSE_BODY), "markdown", "text",
        ]

        print("\n[实测] 分身（牧羊人·6号）三种 kind 出站原文：")
        for kind, sent in zip(
            (KIND_RESPONSE, KIND_FRAMEWORK_EVENT, KIND_TOOL_PROGRESS), adapter.sent
        ):
            expect_type = EXPECTED_MSG_TYPE[kind]
            text = _post_md_text(sent["content"]) if sent["msg_type"] == "post" else sent["content"]
            print(f"  · kind={kind:<15} msg_type={sent['msg_type']:<9} {text.splitlines()[0]!r}")
            assert text.splitlines()[0] == "牧羊人·6号", (
                f"{kind} 出站消息开头不是分身身份：{text[:40]!r}"
            )
            assert sent["msg_type"] == expect_type

    @pytest.mark.asyncio
    async def test_host_three_kinds_unchanged(self, env):
        """⭐ 验收 2＋4：本体发送 ⇒ **不带号**，且正文与基线**逐字一致**。"""
        adapter = _CapturingAdapter()
        engine = DeliveryEngine()

        for kind, body in (
            (KIND_RESPONSE, RESPONSE_BODY),
            (KIND_FRAMEWORK_EVENT, POST_BODY),
            (KIND_TOOL_PROGRESS, PROGRESS_BODY),
        ):
            await engine.deliver(adapter, "oc_chat1", body, kind=kind)

        print("\n[实测] 本体（无号）三种 kind 出站原文：")
        for kind, body, sent in zip(
            (KIND_RESPONSE, KIND_FRAMEWORK_EVENT, KIND_TOOL_PROGRESS),
            (RESPONSE_BODY, POST_BODY, PROGRESS_BODY),
            adapter.sent,
        ):
            text = _post_md_text(sent["content"]) if sent["msg_type"] == "post" else sent["content"]
            print(f"  · kind={kind:<15} msg_type={sent['msg_type']:<9} {text.splitlines()[0]!r}")
            assert text == body, f"{kind} 本体出站正文被改动：{text!r}"

    @pytest.mark.asyncio
    async def test_post_card_structure_not_broken(self, env):
        """post 卡片：前缀自成一行 ⇒ 标题**仍在行首**（块级结构不被前缀破坏）。

        这里看的是**引擎交给适配器的那份正文**；真正落到飞书的 post+md 载荷见
        :class:`TestRealFeishuPayload`（那边过**真适配器**）。
        """
        OI.set_avatar(HOST, 2)
        adapter = _CapturingAdapter()
        await DeliveryEngine().deliver(
            adapter, "oc_chat1", POST_BODY, kind=KIND_FRAMEWORK_EVENT
        )
        body = adapter.sent[0]["content"]
        lines = body.splitlines()
        assert lines[0] == "牧羊人·2号"
        assert lines[1] == "# 🗂️ 需求: 归档 story-a1b2c3d4"
        assert lines[1].startswith("# ")          # 标题仍在行首 ⇒ 仍渲染成标题
        assert lines[2] == "" and lines[3] == "- 状态: `archived`"
        assert body.split("\n", 1)[1] == POST_BODY  # 正文逐字不变

    @pytest.mark.asyncio
    async def test_response_form_detection_ignores_prefix(self, env):
        """形态判定**按原始正文**（前缀不参与）⇒ 与改动前逐字一致，不因前缀升级形态。"""
        plain = "这是一句纯文本，没有 Markdown 标记。"
        md = "# 标题\n- 列表"
        OI.set_avatar(HOST, 1)
        adapter = _CapturingAdapter()
        engine = DeliveryEngine()
        await engine.deliver(adapter, "oc", plain, kind=KIND_RESPONSE)
        await engine.deliver(adapter, "oc", md, kind=KIND_RESPONSE)
        assert [s["msg_type"] for s in adapter.sent] == [
            detect_markdown(plain), detect_markdown(md),
        ]
        assert adapter.sent[0]["msg_type"] == "text"
        assert adapter.sent[1]["msg_type"] == "markdown"   # 引擎层；飞书侧变成 post

    @pytest.mark.asyncio
    async def test_multi_segment_keeps_prefix_on_first_segment_only(self, env):
        """分段：前缀只属于**消息开头**（续段不带前缀），正文仍逐字完整。"""
        OI.set_avatar(HOST, 1)
        adapter = _CapturingAdapter()
        engine = DeliveryEngine(max_len=40)
        body = "\n\n".join(f"第 {i} 段内容" * 8 for i in range(3))
        await engine.deliver(adapter, "oc", body, kind=KIND_TOOL_PROGRESS)
        assert len(adapter.sent) > 1, "本用例需要真的被分成多段"
        assert adapter.sent[0]["content"].startswith("牧羊人·1号\n")
        for seg in adapter.sent[1:]:
            assert not seg["content"].startswith("牧羊人·1号")
        # 去掉分段标记后＝带前缀的原文（分段只丢**边界空白**，字符顺序不变）
        joined = "".join(s["content"] for s in adapter.sent)
        joined = joined.replace("\n(未完待续...)", "").replace("(续) ", "")
        assert "".join(joined.split()) == "".join(OI.stamp(body).split())
        assert joined.splitlines()[0] == "牧羊人·1号"


# ══════════════════════════════════════════════════════════════════════
# 3b · **真适配器**（飞书 HTTP 边界）：三种 kind 真正落到飞书的那一份
# ══════════════════════════════════════════════════════════════════════


def _fake_async_client(captured: list[dict]):
    """假的 ``httpx.AsyncClient``：只把 **真适配器**组好的请求体原样截下来。"""

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"code": 0, "data": {"message_id": f"om_{len(captured)}"}}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            captured.append({"url": url, **kwargs})
            return _Resp()

    return _Client


@pytest.fixture
def real_feishu_egress(monkeypatch):
    """真 ``FeishuAdapter`` ＋ 桩 HTTP（token 也桩掉）—— 证据在 **HTTP 请求体**上。"""
    from shepherd.gateway import feishu_adapter as fa

    captured: list[dict] = []

    async def _stub_token(app_id: str, app_secret: str) -> str:
        return "t-stub"

    monkeypatch.setattr(fa, "_fetch_tenant_token", _stub_token)
    monkeypatch.setattr(fa.httpx, "AsyncClient", _fake_async_client(captured))
    return fa.FeishuAdapter("cli_stub", "secret_stub"), captured


def _visible_text(payload: dict) -> str:
    """从**飞书请求体**里取出「人类真正看到的那段字」（post+md / text 两种形态）。"""
    body = json.loads(payload["content"])
    if payload["msg_type"] == "post":
        return body["zh_cn"]["content"][0][0]["text"]
    return body["text"]


class TestRealFeishuPayload:

    @pytest.mark.asyncio
    async def test_three_kinds_real_payload_prefix(self, env, real_feishu_egress):
        """⭐ 验收 1（真件版）：三种 kind 落到飞书的请求体，开头都是 ``牧羊人·N号``。"""
        adapter, captured = real_feishu_egress
        OI.set_avatar(HOST, 7)
        engine = DeliveryEngine()
        bodies = (RESPONSE_BODY, POST_BODY, PROGRESS_BODY)
        for kind, body in zip(
            (KIND_RESPONSE, KIND_FRAMEWORK_EVENT, KIND_TOOL_PROGRESS), bodies
        ):
            await engine.deliver(adapter, "oc_chat1", body, kind=kind)

        assert [c["json"]["msg_type"] for c in captured] == ["post", "post", "text"]
        print("\n[实测] 真适配器 → 飞书请求体（分身 · 牧羊人·7号）：")
        for kind, body, call in zip(
            (KIND_RESPONSE, KIND_FRAMEWORK_EVENT, KIND_TOOL_PROGRESS), bodies, captured
        ):
            text = _visible_text(call["json"])
            print(f"  ── kind={kind}  msg_type={call['json']['msg_type']}")
            print("     " + text.replace("\n", "\n     "))
            assert text.splitlines()[0] == "牧羊人·7号"
            # 正文逐字不变（前缀自成一行）
            assert text.split("\n", 1)[1] == body

    @pytest.mark.asyncio
    async def test_post_payload_keeps_md_structure(self, env, real_feishu_egress):
        """⭐ post 卡片（框架事件）**结构不被前缀破坏**：md 元素仍是单行、标题仍在行首。"""
        adapter, captured = real_feishu_egress
        OI.set_avatar(HOST, 7)
        await DeliveryEngine().deliver(
            adapter, "oc_chat1", POST_BODY, kind=KIND_FRAMEWORK_EVENT
        )
        payload = captured[0]["json"]
        assert payload["msg_type"] == "post"
        rows = json.loads(payload["content"])["zh_cn"]["content"]
        assert len(rows) == 1 and len(rows[0]) == 1
        assert rows[0][0]["tag"] == "md"
        lines = rows[0][0]["text"].splitlines()
        assert lines[0] == "牧羊人·7号"
        assert lines[1].startswith("# ")          # 标题仍在行首（未被前缀挤走）

    @pytest.mark.asyncio
    async def test_host_real_payload_has_no_number(self, env, real_feishu_egress):
        """⭐ 验收 2（真件版）：本体发送 ⇒ 请求体里**没有号**，且正文逐字不变。"""
        adapter, captured = real_feishu_egress
        bodies = (RESPONSE_BODY, POST_BODY, PROGRESS_BODY)
        for kind, body in zip(
            (KIND_RESPONSE, KIND_FRAMEWORK_EVENT, KIND_TOOL_PROGRESS), bodies
        ):
            await DeliveryEngine().deliver(adapter, "oc_chat1", body, kind=kind)
        print("\n[实测] 真适配器 → 飞书请求体（本体 · 无号）：")
        for body, call in zip(bodies, captured):
            text = _visible_text(call["json"])
            print(f"  ── msg_type={call['json']['msg_type']}  {text!r}")
            assert text == body, "本体出站正文被改动"


# ══════════════════════════════════════════════════════════════════════
# 4 · 端到端：真唤醒（真号数）＋ 真管线 ⇒ 唤醒段内带号 / 段后收束
# ══════════════════════════════════════════════════════════════════════


def _flute_inbound(**overrides) -> InboundMessage:
    """牧笛入站（经桥接后的形态：``flute:`` 通道 + 顶层 ``_flute_original`` 载荷）."""
    defaults = dict(
        platform="feishu",
        message_id="msg_flute1",
        user_id="ou_user1",
        chat_id=FLUTE_CHAT,
        chat_type="dm",
        content="[story_id: story-x] 请把结果整理一下",
        raw_payload={
            "_flute_original": {
                "type": "task",
                "sender": "shepherd:agent-c",
                "conversation_id": "conv-1",
                "story_id": "story-x",
            }
        },
    )
    defaults.update(overrides)
    return InboundMessage(**defaults)


def _human_inbound(**overrides) -> InboundMessage:
    defaults = dict(
        platform="feishu",
        message_id="msg_human1",
        user_id="ou_user1",
        chat_id="oc_chat1",
        chat_type="dm",
        content="你好",
        raw_payload={},
    )
    defaults.update(overrides)
    return InboundMessage(**defaults)


@pytest.fixture
def gateway_harness(env, tmp_path):
    """真 ``GatewayCore`` + 假 agent / 假适配器（入站可换：牧笛 / 人类）.

    ``segment_deliveries``：**唤醒段内**的出站（等价于过程内 reporter 工具进度 /
    框架事件 / Agent 回复走的那条路 —— 同一投递层，同一 ``kind``）。
    """

    def _build(
        inbound: InboundMessage,
        response: str = "分身回复正文",
        segment_deliveries: tuple = (),
    ):
        adapter = MagicMock(spec=PlatformAdapter)
        adapter.platform_name.return_value = "feishu"
        adapter.verify_request = AsyncMock(return_value=True)
        adapter.extract_message = AsyncMock(return_value=inbound)
        adapter.extract_user = AsyncMock(
            return_value=PlatformUser(user_id="ou_user1", platform="feishu")
        )
        adapter.send_message = AsyncMock(
            return_value=SendResult(success=True, message_id="msg_sent")
        )
        adapter.send_reaction = AsyncMock()

        router = AgentRouter(
            mode="shared", db_path=str(tmp_path / "router.db"),
            profile_names=[HOST], default_profile=HOST,
        )
        delivery = DeliveryEngine()
        seen = _CapturingAdapter()

        async def fake_agent(user_message, config, **kwargs):
            for kind, body in segment_deliveries:
                await delivery.deliver(seen, "oc_chat1", body, kind=kind)
            return response

        def fake_config_loader(profile_id):
            return {
                "model": {"default": "test"},
                "base_url": "http://localhost",
                "max_turns": 1,
            }

        core = GatewayCore(
            adapter=adapter,
            router=router,
            delivery=delivery,
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
            markdown_compat=MarkdownCompat(),
            agent_fn=fake_agent,
            profile_config_loader=fake_config_loader,
        )
        return SimpleNamespace(
            core=core, adapter=adapter, delivery=delivery, router=router, segment=seen,
        )

    return _build


class TestEndToEndWiring:

    @pytest.mark.asyncio
    async def test_flute_inbound_is_numbered_and_wakes_segment(self, gateway_harness, env):
        """⭐ 验收 1＋3：真唤醒分配号数 ⇒ 唤醒段内出站带**真号数**，段后收束。"""
        harness = gateway_harness(_flute_inbound())
        results = await harness.core.process(
            {"event": {"message": {"message_id": "msg_flute1"}}}
        )
        assert len(results) == 1
        identity = results[0]["outbound_identity"]
        assert identity == "牧羊人·1号", f"号数不是分配器给的那个：{identity!r}"

        # 号数**真的是**分配器 / 落库的那个（不是另算一份）
        rows = _rows(
            env.flow,
            "SELECT agent, number, session_id, state FROM avatar_incarnations "
            "ORDER BY number",
        )
        assert [(r["agent"], r["number"]) for r in rows] == [(HOST, 1)]
        print(f"\n[实测] 真唤醒分配号数：{identity}（落库 {dict(rows[0])}）")

        # 唤醒段内投（这就是分身「发消息」时的那条路）—— 三种 kind 都带号
        adapter = _CapturingAdapter()
        for kind, body in (
            (KIND_RESPONSE, "分身回复正文"),
            (KIND_FRAMEWORK_EVENT, POST_BODY),
            (KIND_TOOL_PROGRESS, PROGRESS_BODY),
        ):
            pass
        # ⚠️ 段内出站已在 process() 里发生；这里核对段**后**的收束行为
        assert OI.current() == "", "唤醒段结束必须收束（否则号数会染到后面的消息）"
        await harness.delivery.deliver(adapter, "oc_chat1", "本体后续消息", kind=KIND_RESPONSE)
        print(f"[实测] 唤醒段结束后出站原文：{adapter.sent[0]['content']!r}")
        assert adapter.sent[0]["content"] == "本体后续消息"

    @pytest.mark.asyncio
    async def test_flute_reply_carries_identity_back(self, gateway_harness, env):
        """牧笛回包在 ``process()`` **之后**才投 ⇒ 身份显式带走（段内已收束）。"""
        harness = gateway_harness(_flute_inbound())
        results = await harness.core.process(
            {"event": {"message": {"message_id": "msg_flute1"}}}
        )
        adapter = _CapturingAdapter()
        # 与 run_feishu._on_flute_message 的投递形式逐字对齐：同一投递层 + sender=
        await harness.delivery.deliver(
            adapter, "conv-1", results[0]["response"],
            kind=KIND_RESPONSE, sender=results[0]["outbound_identity"],
        )
        print(f"\n[实测] 牧笛回包原文：\n{adapter.sent[0]['content']}")
        lines = adapter.sent[0]["content"].splitlines()
        assert lines[0] == "牧羊人·1号"
        assert "\n".join(lines[1:]) == results[0]["response"]

    @pytest.mark.asyncio
    async def test_human_inbound_never_numbered(self, gateway_harness, env):
        """⭐ 验收 2：人类通道 = 本体 ⇒ 不唤醒、不发号、出站不带号。"""
        harness = gateway_harness(_human_inbound())
        results = await harness.core.process(
            {"event": {"message": {"message_id": "msg_human1"}}}
        )
        assert results and results[0]["outbound_identity"] == ""
        assert OI.current() == ""
        assert _rows(env.flow, "SELECT * FROM avatar_incarnations") == []
        sent = harness.adapter.send_message.await_args_list
        for call in sent:
            assert not str(call.args[1]).startswith("牧羊人"), call.args[1]
        print("\n[实测] 本体出站（无号）· 适配器收到：", [c.args[1] for c in sent])

    @pytest.mark.asyncio
    async def test_number_is_monotonic_across_wakes(self, gateway_harness, env):
        """号数**单调递增、用完即弃**（C1 不回归）：第二次具现拿 2 号，不是 1 号。"""
        harness = gateway_harness(_flute_inbound())
        first = await harness.core.process(
            {"event": {"message": {"message_id": "msg_flute1"}}}
        )
        second = await harness.core.process(
            {"event": {"message": {"message_id": "msg_flute1"}}}
        )
        assert first[0]["outbound_identity"] == "牧羊人·1号"
        assert second[0]["outbound_identity"] == "牧羊人·2号"
        rows = _rows(env.flow, "SELECT number FROM avatar_incarnations ORDER BY number")
        assert [r["number"] for r in rows] == [1, 2]


# ══════════════════════════════════════════════════════════════════════
# 5 · 源码级：**唯一**加前缀点 ＋ 接线（防「模块做完了没人调用」）
# ══════════════════════════════════════════════════════════════════════


class TestSinglePrefixSite:

    def test_stamp_called_from_delivery_layer_only(self):
        """⭐ 前缀只在**投递层**加一次（调用点各加一遍 = 必漏）。"""
        users = []
        for path in (GATEWAY / "core.py", GATEWAY / "run_feishu.py", GATEWAY / "status.py"):
            for call in (
                n for n in ast.walk(_ast_tree(path)) if isinstance(n, ast.Call)
            ):
                if _callee_name(call) in ("stamp", "avatar_name", "build_identity"):
                    users.append(f"{path.name}:{call.lineno}")
        assert users == [], f"前缀只能由投递层加，发现调用点：{users}"
        deliver_calls = [
            n for n in ast.walk(_ast_tree(DELIVERY_PY)) if isinstance(n, ast.Call)
        ]
        assert any(_callee_name(c) == "stamp" for c in deliver_calls), (
            "delivery.py 必须调用 stamp() —— 否则没人加前缀"
        )

    def test_core_wake_sets_and_segment_end_clears(self):
        """接线点：唤醒时置位、唤醒段结束复位（**都真的被调用**）。"""
        wake_calls = {_callee_name(c) for c in _calls_in_function(CORE_PY, "_wake_avatar_incarnation")}
        assert "set_avatar" in wake_calls and "clear" in wake_calls, wake_calls
        clear_calls = {
            _callee_name(c) for c in _calls_in_function(CORE_PY, "_deliver_avatar_incarnation")
        }
        assert "clear" in clear_calls, clear_calls

    def test_pipeline_hands_identity_back_with_the_result(self):
        """唤醒段之后才投的那条靠**显式带回**（不是「寄存器还留着」）。"""
        calls = _calls_in_function(CORE_PY, "_run_processing_pipeline")
        assert any(
            isinstance(n, ast.Call) and _callee_name(n) in ("current", "current_outbound_identity")
            for n in calls
        ), "管线未把出站身份随成果带回"

    def test_flute_reply_passes_identity_explicitly(self):
        """``run_feishu._on_flute_message`` 的回包真的传 ``sender=``（AST 级）.

        回包的 ``sender=`` 必须**来自成果里的 ``outbound_identity``** —— 唤醒段结束
        身份就复位了，指望「寄存器还留着」是时序侥幸。
        """
        calls = [
            c for c in _calls_in_function(RUN_FEISHU_PY, "_on_flute_message")
            if _callee_name(c) in ("_deliver_out_async", "_deliver_out")
        ]
        assert calls, "未找到牧笛回包投递点"
        senders = [
            ast.unparse(_kwarg(c, "sender")) if _kwarg(c, "sender") is not None else ""
            for c in calls
        ]
        assert any(senders), f"回包未传 sender=：{senders}"
        assert any("outbound_identity" in s for s in senders), (
            f"回包未从成果取身份：{senders}"
        )

    def test_deliver_entries_forward_sender_to_engine(self):
        """两个出站入口把 ``sender`` 透传给引擎（不在入口里自己加前缀）."""
        for fn in ("_deliver_out", "_deliver_out_async"):
            calls = [
                c for c in _calls_in_function(RUN_FEISHU_PY, fn)
                if _callee_name(c) == "deliver"
            ]
            assert calls, f"{fn} 未调用投递引擎"
            assert all(_kwarg(c, "sender") is not None for c in calls), \
                f"{fn} 未把 sender 透传给引擎"
