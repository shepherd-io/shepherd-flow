"""工具飞书出站统一走投递层（``docs/design/gateway.md §8.1`` ①）· Tool egress shares the exit.

**现状（本卡要修的东西）**：同一次来回产生**两条**消息，出口不同 ——

    A = 模型主动调 ``send_message`` 工具直发   ⇒ 无署名 ⚠️ ＋ **不进登记表** ⚠️
    B = 网关投递层出口（同一次来回收到的另一条）⇒ 有署名 ✅ ＋ 已登记 ✅

根因：``src/shepherd/tools/send_message.py`` 对 ``feishu:`` 前缀**裸调**
``shepherd.feishu.send_message`` —— **绕过** ``gateway.delivery.DeliveryEngine``
⇒ 连带破坏「人类引用系统消息 ⇒ 打标」的一致性（A 不在表里 ⇒ 引用时不标）。

**本卡**：工具飞书出站 = **同一条**投递层路径（网关注入的出口）⇒
**署名 / 登记 / 形态 / 回落四项与网关出口完全一致**；对外语义不变
（还是发到同一目标）。未接线（CLI / 定时进程 / 单测）⇒ 原有直发路径
**逐字不变** ⇒ 新增层**可摘除**。

**真件口径**（不是「函数存在」）：

* 驱动 **真** ``tools/send_message._handler``（不是抄一份形状）；
* 出口用 **AST 提取的真函数** ``run_feishu._tool_feishu_delivery`` ＋
  ``run_feishu._deliver_out_async``（同一份源码，不重写）；
* 落到 **真** ``DeliveryEngine`` ＋ **真** ``FeishuAdapter``（只桩 HTTP 与 token）
  ⇒ 证据在**飞书请求体**（``receive_id`` / ``msg_type`` / 人类真正看到的那段字）
  与 **``system_message_log`` 行**上。
"""

from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import shepherd.flow.db as flow_db
from shepherd.gateway import group_topic
from shepherd.gateway import outbound_identity as OI
from shepherd.gateway import system_message_log as SML
from shepherd.gateway.delivery import KIND_RESPONSE, KIND_TOOL_PROGRESS, DeliveryEngine
from shepherd.migration_runner import MigrationRunner

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = ROOT / "src/shepherd/gateway"
RUN_FEISHU_PY = GATEWAY / "run_feishu.py"
SEND_MESSAGE_PY = ROOT / "src/shepherd/tools/send_message.py"
MIGRATIONS_DIR = str(ROOT / "src" / "shepherd" / "migrations")

HOST = "muyangren"           # 本体 agent（profile id）
HOST_NAME = "牧羊人"          # 本体显示名（既有 profile_registry.name）
TOOL_CHAT = "oc_tool_target"  # 工具直发的目标（假 id）
GW_CHAT = "oc_gateway_exit"   # 网关出口的对照目标（假 id）
BYLINE = "牧羊人·8号"          # 分身署名（号数由本用例显式置位）
MD_BODY = (
    "# 复核结论\n"
    "- 第 1 项：数据一致\n"
    "- 第 2 项：无异常\n"
    "\n"
    "| 项 | 值 |\n"
    "|---|---|\n"
    "| a | 1 |"
)


# ══════════════════════════════════════════════════════════════════════
# 夹具：临时库 + 真 FeishuAdapter（只桩 HTTP / token）
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _reset_identity_register():
    """出站身份寄存器是**进程级全局** ⇒ 用例之间必须复位."""
    OI.clear()
    yield
    OI.clear()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 flow.db ＋ 临时 memory.db（含 ``profile_registry``）＋ 隔离的登记库."""
    flow_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", flow_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_path)

    memory_path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", memory_path)
    MigrationRunner(db_path=memory_path, migrations_dir=MIGRATIONS_DIR).run_all()
    conn = sqlite3.connect(memory_path)
    try:
        conn.execute(
            "INSERT INTO profile_registry (id, name, model, status) "
            "VALUES (?, ?, 'stub-model', 'active')",
            (HOST, HOST_NAME),
        )
        conn.commit()
    finally:
        conn.close()

    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))

    # 登记表**绝不**写运行库（否则污染生产：这条纪律同 tests/test_outbound_identity.py）
    registry_path = str(tmp_path / "system_messages.db")
    monkeypatch.setenv(SML.ENV_DB_PATH, registry_path)
    SML.ensure_schema(registry_path)

    flow_db.ensure_schema()
    return SimpleNamespace(
        flow=flow_path, memory=memory_path, home=home,
        registry=registry_path, tmp=tmp_path,
    )


def _fake_async_client(captured: list[dict]):
    """假的 ``httpx.AsyncClient``：只把**真适配器**组好的请求原样截下来."""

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
def feishu_egress(monkeypatch):
    """真 ``FeishuAdapter`` ＋ 桩 HTTP ⇒ 证据在飞书请求体上."""
    from shepherd.gateway import feishu_adapter as fa

    captured: list[dict] = []

    async def _stub_token(app_id: str, app_secret: str) -> str:
        return "t-stub"

    monkeypatch.setattr(fa, "_fetch_tenant_token", _stub_token)
    monkeypatch.setattr(fa.httpx, "AsyncClient", _fake_async_client(captured))
    return fa.FeishuAdapter("cli_stub", "secret_stub"), captured


def _visible_text(payload: dict) -> str:
    """从飞书请求体里取出「人类真正看到的那段字」（post+md / text 两种形态）."""
    body = json.loads(payload["json"]["content"])
    if payload["json"]["msg_type"] == "post":
        return body["zh_cn"]["content"][0][0]["text"]
    return body["text"]


class _GWExitFixture:
    """把 ``run_feishu`` 的**真** 出口函数提取出来，接到真投递层 ＋ 真适配器上.

    ⚠️ ``run_feishu.py`` 顶层有 WS client 等重依赖（import 会真起连接）⇒ 只能
    AST 提取被测函数进**同一个**命名空间（与 ``tests/test_avatar_handoff.py``
    同法）—— 提取的是**同一份源码**，不是抄一份形状。
    """

    #: 按源码顺序（顺序敏感 = 改名/删掉立刻红，而不是静默少跑）
    WANTED = ("_deliver_out_async", "_tool_feishu_delivery")

    def __init__(self, adapter):
        self.adapter = adapter
        self.engine = DeliveryEngine()
        self.ns: dict[str, Any] = {}

    def wire(self) -> dict[str, Any]:
        tree = ast.parse(RUN_FEISHU_PY.read_text(encoding="utf-8"))
        picked = [
            n for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in self.WANTED
        ]
        assert [n.name for n in picked] == list(self.WANTED), \
            f"run_feishu 里少了出口接线：{[n.name for n in picked]}"
        module = ast.Module(body=picked, type_ignores=[])
        ast.fix_missing_locations(module)
        # 默认实参 / 注解在**定义时**求值 ⇒ 这些名字必须在 exec 之前就位
        ns: dict[str, Any] = {
            "Any": Any,
            "KIND_RESPONSE": KIND_RESPONSE,
            # 群聊静默（群聊止血）：``_deliver_out_async`` 现在按 kind 判「群聊工具
            # 进度不发」——真模块里这两个名字都是模块级 import，提取命名空间须一并给。
            "KIND_TOOL_PROGRESS": KIND_TOOL_PROGRESS,
            "group_topic": group_topic,
            "_ADAPTER_UNSET": object(),
        }
        exec(compile(module, str(RUN_FEISHU_PY), "exec"), ns)
        # ``globals()["adapter"]`` 走的就是这个 ns ⇒ 真适配器在这里
        ns.update({"_DELIVERY_ENGINE": self.engine, "adapter": self.adapter})
        self.ns = ns
        return ns

    @property
    def tool_egress(self):
        """网关注入给工具的那个出口（**真函数**）."""
        return self.ns["_tool_feishu_delivery"]

    @property
    def gateway_exit(self):
        """网关自己出站用的那个异步入口（**真函数**）."""
        return self.ns["_deliver_out_async"]


def _tool_module():
    """工具模块（``from shepherd.tools import send_message`` 拿到的是工具 dict ⇒ 用 importlib）."""
    import importlib

    return importlib.import_module("shepherd.tools.send_message")


def _tool_handler():
    return _tool_module().send_message["handler"]


def _rows(registry_path: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(registry_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT message_id, chat_id, kind, snippet, owner, by FROM system_message_log"
            " ORDER BY message_id"
        ).fetchall()
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════
# ① 源码级：出口**只有一条**（防绕通 —— 不是「函数存在」）
# ══════════════════════════════════════════════════════════════════════

class TestSourceLevelWiring:

    def test_tool_has_exactly_one_feishu_egress_helper(self):
        """工具里 ``feishu`` 出站**只有一条**路径：``_feishu_send_id``（含两条分支）."""
        tree = ast.parse(SEND_MESSAGE_PY.read_text(encoding="utf-8"))
        funcs = {
            n.name: n for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert "set_delivery_sink" in funcs, "缺少网关注入点（工具自己造出口 = 必漏）"
        assert "delivery_sink" in funcs, "缺少注入点查询（接线是否生效要可查）"

        src = ast.unparse(funcs["_feishu_send_id"])
        assert "_delivery_sink" in src, "出口没读注入的 sink ⇒ 仍会绕过投递层"
        assert "from ..feishu import" in src, "未接线时的原有直发路径必须保留（可摘除）"

        # 直发调用点**只在** ``_feishu_send_id`` 的未接线分支里
        direct_calls = [
            (call.lineno, _enclosing(tree, call))
            for call in ast.walk(tree)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "send_message"
        ]
        assert direct_calls == [], f"仍有裸调 send_message：{direct_calls}"
        print("\n[结构级] 工具出站：注入 sink ⇒ 投递层；未注入 ⇒ 原有直发（两条分支）")

    def test_run_feishu_wires_the_tool_egress_to_the_delivery_layer(self):
        """网关侧：接线到 ``_deliver_out_async``（**同一**投递层），且声明 kind."""
        src = RUN_FEISHU_PY.read_text(encoding="utf-8")
        assert "set_send_message_delivery_sink(_tool_feishu_delivery)" in src, \
            "网关没有把工具出站接到投递层"
        tree = ast.parse(src)
        funcs = {
            n.name: n for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert "_tool_feishu_delivery" in funcs
        body = ast.unparse(funcs["_tool_feishu_delivery"])
        assert "_deliver_out_async" in body, "工具出口必须复用网关的出站入口"
        assert "kind=KIND_RESPONSE" in body, "形态必须由投递层按 kind 决定"
        # 网关文件里**不得**出现裸调（AST 级：文档串里的举例不算，与
        # tests/test_message_visual_tiers.py 同一口径）
        naked = [
            c.lineno for c in ast.walk(tree)
            if isinstance(c, ast.Call)
            and isinstance(c.func, ast.Attribute) and c.func.attr == "send_message"
        ]
        assert naked == [], f"网关里出现了裸调（run_feishu.py:{naked}）"
        print("[结构级] 网关接线：工具出站 ⇒ _deliver_out_async(kind=KIND_RESPONSE)")


def _enclosing(tree: ast.AST, node: ast.AST) -> str:
    """``node`` 所在的函数名（找不到 ⇒ 空串）."""
    for parent in ast.walk(tree):
        if not isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for child in ast.walk(parent):
            if child is node:
                return parent.name
    return ""


# ══════════════════════════════════════════════════════════════════════
# ② 实测：工具直发一条 ⇒ **有署名 ＋ 进登记表**（贴原文）
# ══════════════════════════════════════════════════════════════════════

class TestToolEgressThroughDelivery:

    def _deliver(self, handler, target, message):
        return asyncio.run(handler(target=target, message=message))

    def test_tool_direct_send_gets_byline_and_registration(self, env, feishu_egress):
        """⭐ 工具直发（走投递层）⇒ 飞书请求体带署名 ＋ 登记表有行."""
        adapter, captured = feishu_egress
        wiring = _GWExitFixture(adapter)
        wiring.wire()
        tool = _tool_module()
        tool.set_delivery_sink(wiring.tool_egress)
        try:
            OI.set_avatar(HOST, 8)  # 分身段内的出站 ⇒ 署名 = 牧羊人·8号
            result = self._deliver(_tool_handler(), f"feishu:{TOOL_CHAT}", MD_BODY)
        finally:
            tool.set_delivery_sink(None)

        assert len(captured) == 1, f"投递次数不对：{captured}"
        payload = captured[0]
        assert payload["json"]["receive_id"] == TOOL_CHAT, "目标变了（对外语义必须不变）"
        text = _visible_text(payload)
        print(f"\n[实测] 飞书请求体 msg_type={payload['json']['msg_type']!r}")
        print(f"[实测] 人类真正看到的原文：\n{text}")

        # ① 有署名（前缀自成一行，正文逐字不变）
        assert text.splitlines()[0] == BYLINE, "工具直发仍无署名 ⇒ 本卡没修好"
        assert text.split("\n", 1)[1] == MD_BODY, "正文被改了（只能多一行）"

        # ② 进登记表（+ 归属=本体 / 署名=分身，两列分列）
        rows = _rows(env.registry)
        print(f"[实测] system_message_log 行：{dict(rows[0])}")
        assert len(rows) == 1, f"登记表行数不对：{[dict(r) for r in rows]}"
        assert rows[0]["message_id"] == "om_1"
        assert rows[0]["chat_id"] == TOOL_CHAT
        assert rows[0]["kind"] == KIND_RESPONSE
        assert rows[0]["owner"] == HOST, "归属必须是本体（路由用）"
        assert rows[0]["by"] == BYLINE, "署名必须是本体名·N号（展示用）"
        assert BYLINE in rows[0]["snippet"]

        # ③ 工具回话文案与改动前逐字一致
        assert result == "Message sent successfully. message_id=om_1"

        # ④ 人类引用这条消息 ⇒ 会被判定为「系统消息」（这正是 A 此前丢的一致性）
        assert SML.is_system_message("om_1", db_path=env.registry) is True

    def test_tool_form_matches_the_gateway_exit_byte_for_byte(self, env, feishu_egress):
        """⭐ 对照：同内容走**工具出口**与走**网关出口** ⇒ 飞书请求体逐字节一致."""
        adapter, captured = feishu_egress
        wiring = _GWExitFixture(adapter)
        wiring.wire()
        tool = _tool_module()
        tool.set_delivery_sink(wiring.tool_egress)
        try:
            OI.set_avatar(HOST, 8)
            self._deliver(_tool_handler(), f"feishu:{TOOL_CHAT}", MD_BODY)
            # 网关出口（Agent 回复走的就是它）
            asyncio.run(wiring.gateway_exit(GW_CHAT, MD_BODY, kind=KIND_RESPONSE))
        finally:
            tool.set_delivery_sink(None)

        assert len(captured) == 2, f"应有两条投递：{captured}"
        tool_payload, gw_payload = captured
        assert tool_payload["json"]["receive_id"] == TOOL_CHAT
        assert gw_payload["json"]["receive_id"] == GW_CHAT
        print("\n[对照] 工具出口 :", tool_payload["json"]["msg_type"],
              repr(_visible_text(tool_payload).splitlines()[0]))
        print("[对照] 网关出口 :", gw_payload["json"]["msg_type"],
              repr(_visible_text(gw_payload).splitlines()[0]))
        assert tool_payload["json"]["msg_type"] == gw_payload["json"]["msg_type"], \
            "形态与网关出口不一致"
        assert tool_payload["json"]["content"] == gw_payload["json"]["content"], \
            "载荷与网关出口不一致（署名 / 正文 / 形态任一处不同）"

    def test_host_send_registers_without_byline(self, env, feishu_egress):
        """本体（无号）出站：**不加前缀**，但**照样登记**（署名与登记分列）."""
        adapter, captured = feishu_egress
        wiring = _GWExitFixture(adapter)
        wiring.wire()
        tool = _tool_module()
        tool.set_delivery_sink(wiring.tool_egress)
        try:
            OI.clear()  # 本体：无号
            self._deliver(_tool_handler(), f"feishu:{TOOL_CHAT}", "已按你的要求处理完毕。")
        finally:
            tool.set_delivery_sink(None)

        text = _visible_text(captured[0])
        assert text == "已按你的要求处理完毕。", "本体出站被加了前缀"
        rows = _rows(env.registry)
        assert rows and rows[0]["by"] == "" and rows[0]["owner"] == HOST
        print(f"\n[实测] 本体出站：正文={text!r} · 登记={dict(rows[0])}")

    def test_origin_fallback_uses_the_same_exit(self, env, feishu_egress, monkeypatch):
        """回落分支（``target='origin'``）同一条出口：去向不变 ＋ 有署名 ＋ 已登记."""
        adapter, captured = feishu_egress
        wiring = _GWExitFixture(adapter)
        wiring.wire()
        tool = _tool_module()
        tool.set_delivery_sink(wiring.tool_egress)
        origin_chat = "oc_origin_fake"
        monkeypatch.setattr(tool, "get_origin", lambda: f"feishu:{origin_chat}")
        try:
            OI.set_avatar(HOST, 8)
            result = self._deliver(_tool_handler(), "origin", "结论已复核。")
        finally:
            tool.set_delivery_sink(None)

        assert captured[0]["json"]["receive_id"] == origin_chat
        assert _visible_text(captured[0]).splitlines()[0] == BYLINE
        assert result == "Message sent to origin feishu. message_id=om_1"
        assert SML.is_system_message("om_1", db_path=env.registry) is True


# ══════════════════════════════════════════════════════════════════════
# ③ 未接线 ⇒ 原有直发路径（逐字不变）＋ **可摘除**
# ══════════════════════════════════════════════════════════════════════

class TestUnwiredFallsBackToLegacy:

    def test_unwired_tool_uses_the_original_direct_path(self, env, monkeypatch):
        """未注入 sink（CLI / 定时进程 / 单测）⇒ 直发 + 文案逐字不变，且**不登记**."""
        import shepherd.feishu as feishu_mod

        calls: list[tuple[str, str]] = []

        async def _fake_send(chat_id: str, text: str) -> dict:
            calls.append((chat_id, text))
            return {"code": 0, "data": {"message_id": "om_legacy"}}

        monkeypatch.setattr(feishu_mod, "send_message", _fake_send)
        tool = _tool_module()
        assert tool.delivery_sink() is None, "上一个用例没复位 sink"
        result = asyncio.run(_tool_handler()(target=f"feishu:{TOOL_CHAT}", message=MD_BODY))

        assert calls == [(TOOL_CHAT, MD_BODY)], f"直发参数不对：{calls}"
        assert result == "Message sent successfully. message_id=om_legacy"
        assert _rows(env.registry) == [], "未接线时不该有登记（那是投递层的事）"
        print(f"\n[实测] 未接线：直发 {calls!r}\n[实测] 工具回话：{result}")

    def test_missing_feishu_module_keeps_the_original_wording(self, env, monkeypatch):
        """原有「feishu 模块不可用」文案逐字保持（别顺手统一前缀）."""
        import sys

        tool = _tool_module()
        # ``sys.modules[name] = None`` ⇒ ``import`` 直接抛 ImportError（官方语义）
        monkeypatch.setitem(sys.modules, "shepherd.feishu", None)
        result = asyncio.run(tool._feishu_out(TOOL_CHAT, "x"))
        assert result == "Error: feishu module not available"
        print(f"\n[实测] 模块不可用文案：{result}")

    def test_error_path_speaks_the_original_wording(self, env):
        """投递失败 ⇒ 仍是 ``Error sending message: …``（成功路径与改动前同形）."""

        async def _failing_sink(chat_id: str, text: str):
            from shepherd.gateway.adapter_base import SendResult

            return [SendResult(success=False, error="code=230001 invalid receive_id")]

        tool = _tool_module()
        tool.set_delivery_sink(_failing_sink)
        try:
            result = asyncio.run(tool._feishu_out(TOOL_CHAT, "x"))
        finally:
            tool.set_delivery_sink(None)
        assert result == "Error sending message: code=230001 invalid receive_id"
        print(f"\n[实测] 失败文案：{result}")


# ══════════════════════════════════════════════════════════════════════
# 工具组封组信号：投递点回传「某条消息已投出」这一**事实**（设计 §2.8.2 ③）
# ══════════════════════════════════════════════════════════════════════

class TestToolGroupBreakSignal:
    """投递层只回传事实（``kind`` / ``target``），**不解释**用途 —— 状态层据此封组.

    「聊天里出现了一条独立的消息」本身就是中断事件 ⇒ 工具组分段（组内演进、
    组间分隔）。钩子是**体验增强**：不得成为投递通路的新故障点。
    """

    def test_delivery_reports_kind_and_target(self, env, feishu_egress):
        """每条投递完成 ⇒ 回传 ``(kind, target)``（心跳 / 回复正文都算）."""
        adapter, captured = feishu_egress
        seen: list[tuple[str, str]] = []
        engine = DeliveryEngine(on_delivered=lambda kind, target: seen.append((kind, target)))

        asyncio.run(engine.deliver(adapter, GW_CHAT, "正文", kind=KIND_RESPONSE))
        asyncio.run(engine.deliver(adapter, GW_CHAT, "⏳ 处理中…", kind=KIND_TOOL_PROGRESS))

        assert seen == [(KIND_RESPONSE, GW_CHAT), (KIND_TOOL_PROGRESS, GW_CHAT)]
        assert len(captured) == 2, "回传不得改变投递次数"

    def test_configure_injects_and_can_be_removed(self, env, feishu_egress):
        """``configure`` 按需注入；摘除（置 ``None``）⇒ 不再回传，**消息照发**."""
        adapter, captured = feishu_egress
        seen: list[tuple[str, str]] = []
        engine = DeliveryEngine()
        engine.configure(on_delivered=lambda kind, target: seen.append((kind, target)))
        asyncio.run(engine.deliver(adapter, GW_CHAT, "正文", kind=KIND_RESPONSE))
        assert seen == [(KIND_RESPONSE, GW_CHAT)]

        engine.on_delivered = None
        asyncio.run(engine.deliver(adapter, GW_CHAT, "正文2", kind=KIND_RESPONSE))
        assert seen == [(KIND_RESPONSE, GW_CHAT)], "摘除后不得再回传（可摘除性）"
        assert len(captured) == 2, "摘除钩子不影响投递"

    def test_sink_exception_never_breaks_delivery(self, env, feishu_egress):
        """钩子抛异常 ⇒ 静默（分组是增强，绝不能反噬投递）."""
        adapter, captured = feishu_egress

        def _boom(kind: str, target: str) -> None:
            raise RuntimeError("sink boom")

        engine = DeliveryEngine(on_delivered=_boom)
        results = asyncio.run(engine.deliver(adapter, GW_CHAT, "正文", kind=KIND_RESPONSE))

        assert results, "投递结果必须照旧返回"
        assert len(captured) == 1, "消息照发 —— 钩子不是投递通路的前提"
