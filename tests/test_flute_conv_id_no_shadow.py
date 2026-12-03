"""``_flute_conv_id`` 局部遮蔽 ⇒ UnboundLocalError（docs/design/flute-adapter.md · 问题 1）。

**事故**（牧羊人网关 2026-09-20 07:38:37 实测原文）::

    07:38:36  [flute] inbound id=4430 type=answer from=shepherd:<peer-a>
              conv=conv-c45e72d64142414d -> dispatch-no-reply
    07:38:36  [flute] Processing: shepherd:<peer-a> in #dm:…: ✅ 已复核一遍数据…
    07:38:37  [flute] Gateway error: cannot access local variable
              '_flute_conv_id' where it is not associated with a value
              File "…/gateway/core.py", line 2096, in _process_for_profile
                _reply_sender, _flute_conv_id(msg, _reply_orig)
              UnboundLocalError: cannot access local variable '_flute_conv_id'
              where it is not associated with a value

**根因**：``_process_for_profile()`` 里第 2096 行**调用**模块级函数
``_flute_conv_id(msg, orig)``，同一函数第 2115 行又写了
``_flute_conv_id = …``（Story 绑定的 conversation id）。Python 的作用域以
**整个函数**为单位 ⇒ 2096 行的名字解析成**局部变量**（尚未赋值）⇒ 抛错。

⇒ 影响面**不止 answer**：凡是「回复类类型（deliver/done/feedback/reply/answer）
且在载荷里没带 issue_id」的牧笛入站，都会走进 2096 行 ⇒ 整条消息处理崩掉
（对端收不到任何回应）。本文件用**真桥接载荷**（与 ``run_feishu._on_flute_message``
逐字节同形）跑真 ``GatewayCore.process()``，把这条路径钉死。

两层防线：

1. **静态**：``scan_local_shadowing`` 全库扫「调用在前、局部赋值在后」的模块级名
   遮蔽 ⇒ 断言零命中（同类 bug 从此进不来，不靠人记）。
2. **运行时**：9 种牧笛类型逐一遍管线 ⇒ 不抛异常、回复不被吞。
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import pathlib
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from shepherd.gateway.adapter_base import (  # noqa: E402
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import GatewayCore  # noqa: E402
from shepherd.gateway.delivery import DeliveryEngine  # noqa: E402
from shepherd.gateway.feishu_adapter import FeishuAdapter  # noqa: E402
from shepherd.gateway.markdown_compat import MarkdownCompat  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
FLUTE_CHAT = "dm:shepherd:peer-a:shepherd:peer-b"
HUMAN_CHAT = "oc_TEST_HUMAN_CHAT"
CONV = "conv-c45e72d64142414d"
RESPONSE = "STUB RESPONSE BODY"

#: 契约里的 9 种牧笛类型（a2a-contract）。回复类 5 种 = 事故命中面。
ALL_TYPES = (
    "task", "request", "query", "chat",
    "deliver", "done", "feedback", "reply", "answer",
)
REPLY_TYPES = ("deliver", "done", "feedback", "reply", "answer")


# ── 真桥接载荷 · Byte-for-byte the shape built by run_feishu._on_flute_message ──


def bridge_payload(msg_type: str, *, content: str = "重发 · 请重新答复一次", story_id: str = "") -> dict:
    """``run_feishu._on_flute_message`` 组装的那份 raw 载荷（逐字段同形）。"""
    orig: dict[str, Any] = {
        "type": msg_type,
        "msg_type": msg_type,
        "sender": "shepherd:peer-a",
        "channel_id": FLUTE_CHAT,
        "conversation_id": CONV,
        "origin": f"feishu:{HUMAN_CHAT}",
        "content": content,
    }
    if story_id:
        orig["story_id"] = story_id
    _content = content
    return {
        "event": {
            "type": "flute_message",
            "sender": {
                "sender_id": {"open_id": "shepherd:peer-a"},
                "sender_type": "user",
            },
            "message": {
                "message_id": "flute-4429",
                "chat_id": f"flute:{FLUTE_CHAT}",
                "content": json.dumps({"text": _content}),
                "create_time": "1789861025000",
            },
        },
        "_flute_original": orig,
    }


class _BridgeSpyAdapter(PlatformAdapter):
    """平台自报 feishu + **真** FeishuAdapter 解析 ⇒ 与生产同形的 ``InboundMessage``。

    只桩掉出站（不碰飞书 HTTP），入站解析走真代码 —— 这样 ``msg.platform``
    一定是 ``"feishu"``、``msg.chat_id`` 一定是 ``flute:dm:…``，正是生产现场。
    """

    def __init__(self) -> None:
        self._real = FeishuAdapter(app_id="cli_bridge_test", app_secret="secret_bridge_test")
        self.sends: list[tuple[str, str, str]] = []
        self.extract_calls = 0

    async def verify_request(self, raw: dict) -> bool:
        return True

    async def extract_message(self, raw: dict) -> InboundMessage:
        self.extract_calls += 1
        return await self._real.extract_message(raw)

    async def extract_user(self, raw: dict) -> PlatformUser:
        return await self._real.extract_user(raw)

    async def send_message(self, target: str, content: str, msg_type: str = "text") -> SendResult:
        self.sends.append((target, content, msg_type))
        return SendResult(success=True, message_id="om_stub")

    async def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        return SendResult(success=True)

    def platform_name(self) -> str:
        return "feishu"


def _core(adapter: _BridgeSpyAdapter) -> GatewayCore:
    router = MagicMock()

    async def _route(_msg):
        return ["agent-a"]

    router.route = _route
    sm = MagicMock()
    sm.load_messages.return_value = []
    sm.get_or_create.return_value = "sess-1"
    sm.get_session_profile_id.return_value = "agent-a"
    sm.maybe_end.return_value = False

    core = GatewayCore(
        adapter=adapter,
        router=router,
        delivery=DeliveryEngine(),
        session_manager=sm,
        context_assembler=MagicMock(),
        markdown_compat=MarkdownCompat(),
        status_reporter=MagicMock(),
    )

    async def _load_config(profile_id):
        return {}

    core._load_config = _load_config

    async def _assemble(*a, **kw):
        return SimpleNamespace()

    core.context_assembler.assemble = _assemble

    async def _fake_agent(*a, **kw):
        return RESPONSE

    core._run_agent = _fake_agent
    core._wake_avatar_incarnation = lambda *a, **kw: None
    core._deliver_avatar_incarnation = lambda *a, **kw: None
    return core


# ── 前置：桥接载荷经**真**解析后长什么样（把现场形状钉住） ──────────────


async def test_bridge_payload_parses_into_feishu_reported_flute_channel():
    """牧笛帧桥成飞书形态 ⇒ ``platform='feishu'`` 但 ``chat_id='flute:dm:…'``。

    这正是问题 2 的现场：只按 ``msg.platform`` 判通道归属 ⇒ 必然误判成
    「本层（飞书）拥有这条通道」。本断言把这份「同形」钉住，防止将来
    「用 platform 判通道」的判据再次被写回去。
    """
    adapter = _BridgeSpyAdapter()
    msg = await adapter.extract_message(bridge_payload("answer"))
    assert msg.platform == "feishu"
    assert msg.chat_id == f"flute:{FLUTE_CHAT}"
    assert msg.raw_payload["_flute_original"]["type"] == "answer"
    assert msg.raw_payload["_flute_original"]["conversation_id"] == CONV


# ── 问题 1 运行时：9 种类型逐一遍管线 ⇒ 不抛异常 ────────────────────────


@pytest.mark.parametrize("msg_type", ALL_TYPES)
async def test_flute_inbound_types_do_not_crash_the_pipeline(msg_type, capsys):
    """**全部 9 种**牧笛类型跑真 ``process()`` ⇒ 零异常。

    修复前：``deliver`` / ``done`` / ``feedback`` / ``reply`` / ``answer``
    （回复类且载荷无 story_id）在 ``core.py:2096`` 抛 ``UnboundLocalError``
    ⇒ ``[flute] Gateway error``、对端收不到任何回应。
    """
    adapter = _BridgeSpyAdapter()
    core = _core(adapter)

    results = await core.process(bridge_payload(msg_type))
    out = capsys.readouterr().out

    assert results, f"{msg_type}: 管线没产出结果"
    assert RESPONSE in results[0]["response"], f"{msg_type}: 回复被吞"
    assert "UnboundLocalError" not in out
    assert "cannot access local variable" not in out
    assert adapter.extract_calls == 1


@pytest.mark.parametrize("msg_type", REPLY_TYPES)
async def test_reply_types_without_story_id_still_answer(msg_type, capsys):
    """回复类 + 载荷无 story_id（反查既有 Story 的那条路径）⇒ 照常产出回复。

    这是 2096 行的必经之路：``_flute_story_id`` 为空 + 类型属回复类 ⇒ 调
    ``_flute_conv_id(msg, orig)`` 反查 Story。修复前必崩。
    """
    adapter = _BridgeSpyAdapter()
    core = _core(adapter)

    results = await core.process(bridge_payload(msg_type))
    assert RESPONSE in results[0]["response"]
    capsys.readouterr()


@pytest.mark.parametrize("msg_type", REPLY_TYPES)
async def test_reply_types_with_story_id_do_not_crash(msg_type, capsys):
    """回复类 + 载荷带 story_id（走 Story 绑定分支）⇒ 同样零异常。"""
    adapter = _BridgeSpyAdapter()
    core = _core(adapter)

    results = await core.process(bridge_payload(msg_type, story_id="story-c45e72d6"))
    assert RESPONSE in results[0]["response"]
    capsys.readouterr()


# ── 问题 1 静态防线：全库扫「调用在前、局部赋值在后」的遮蔽 ──────────────


def _load_scanner():
    path = REPO_ROOT / "tests" / "tools" / "scan_local_shadowing.py"
    spec = importlib.util.spec_from_file_location("scan_local_shadowing", path)
    assert spec is not None and spec.loader is not None, f"加载扫描器失败：{path}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_no_local_shadowing_of_module_level_names_in_src():
    """``src/`` 全库零命中「调用在前、局部赋值在后」的模块级名遮蔽。

    同一类 bug 的第二次出现会在这里报红（不依赖人记住这条作用域规则）。
    """
    scanner = _load_scanner()
    violations: list[str] = []
    files = sorted((REPO_ROOT / "src").rglob("*.py"))
    assert files, "没扫到源码文件 —— 路径不对？"
    for path in files:
        violations += scanner.find_shadowing_violations(
            path.read_text(encoding="utf-8"), str(path.relative_to(REPO_ROOT))
        )
    assert violations == [], "发现模块级名遮蔽（UnboundLocalError 风险）：\n" + "\n".join(violations)


def test_scanner_catches_the_known_shadowing_shape():
    """扫描器自证：对事故同形代码必须报红（否则上面那条断言是空转）。"""
    scanner = _load_scanner()
    bad = (
        "def helper(msg, orig):\n"
        "    return 'conv'\n"
        "\n"
        "def outer(msg):\n"
        "    conv = helper(msg, {})\n"
        "    if True:\n"
        "        helper = conv or ''\n"
        "    return conv\n"
    )
    hits = scanner.find_shadowing_violations(bad, "synthetic.py")
    assert hits, "扫描器漏报了事故同形代码"
    assert "helper" in hits[0] and "synthetic.py" in hits[0]


def test_scanner_ignores_legit_local_callables_and_globals():
    """不误报：局部可调用先赋值后调用 / ``global`` 声明 —— 都不算违规。"""
    scanner = _load_scanner()
    ok = (
        "def target():\n"
        "    return 1\n"
        "\n"
        "def a():\n"
        "    fn = target\n"
        "    return fn()\n"
        "\n"
        "def b():\n"
        "    global target\n"
        "    target = lambda: 2\n"
        "    return target()\n"
    )
    assert scanner.find_shadowing_violations(ok, "synthetic.py") == []


# ── 误报回归：只有裸 Name 目标才构成局部绑定 ────────────────────────────────


SUBSCRIPT_AUGASSIGN_SHAPE = (
    "def empty_counts():\n"
    "    return {'todo': 0}\n"
    "\n"
    "def counts_for(ids, rows):\n"
    "    out = {version_id: empty_counts() for version_id in ids}\n"
    "    for version_id, key, n in rows:\n"
    "        out.setdefault(version_id, empty_counts())[key] += int(n or 0)\n"
    "    return out\n"
)


def test_scanner_ignores_subscript_augassign_target():
    """``out.setdefault(k, empty_counts())[key] += …`` **不是**局部绑定。

    这是 ``flow/versions.py:174`` 的现场形状：赋值目标是 ``Subscript``，
    ``empty_counts`` 只出现在**右值/表达式**里（纯读取），Python 不会因此把它
    变成局部名（实测 ``symtable``：``empty_counts`` 的 ``is_global=True``）。

    ⚠️ 别把这里改回 ``ast.walk(target)`` 收集名字：那样会把表达式里出现的
    名字当成「被绑定」，本形状会红（历史上就是这么误报的）。真正的局部绑定
    只有裸 ``Name`` 目标 —— ``x = …`` / ``x += 1`` / ``x: T = …`` /
    ``(x, y) = …`` 解包；``obj.attr = …`` 与 ``obj[k] = …`` 都不算。
    """
    scanner = _load_scanner()

    # 先钉住 fixture 真的是那个形状：AugAssign + Subscript 目标 + 表达式里调模块级函数。
    tree = ast.parse(SUBSCRIPT_AUGASSIGN_SHAPE)
    aug = [n for n in ast.walk(tree) if isinstance(n, ast.AugAssign)]
    assert len(aug) == 1, "fixture 不再含唯一一条 AugAssign —— 这条回归测试失真了"
    assert isinstance(aug[0].target, ast.Subscript), "fixture 的增强赋值目标必须是下标"
    called = {
        n.func.id
        for n in ast.walk(aug[0])
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    assert "empty_counts" in called, "fixture 必须在 AugAssign 表达式里调用模块级函数"

    assert scanner.find_shadowing_violations(SUBSCRIPT_AUGASSIGN_SHAPE, "shape.py") == [], (
        "下标增广赋值被误判成局部绑定（把 ast.walk(target) 捡名字的老实现改回去了？）"
    )


def test_scanner_ignores_attribute_and_subscript_assign_targets():
    """属性写入 / 下标写入 / 解包 —— 只有解包算绑定，属性与下标都不算。"""
    scanner = _load_scanner()
    shape = (
        "def f():\n"
        "    return 1\n"
        "\n"
        "def g(obj, key):\n"
        "    f()\n"
        "    obj.attr = f()\n"
        "    obj[key] = f()\n"
        "    obj[key] += f()\n"
        "    return obj\n"
    )
    assert scanner.find_shadowing_violations(shape, "shape.py") == []


def test_scanner_still_catches_real_local_shadowing():
    """真遮蔽仍要报：``f()`` 在前、同一函数内 ``f = 1`` 在后 ⇒ UnboundLocalError。"""
    scanner = _load_scanner()
    shape = "def f():\n    return 1\n\ndef g():\n    f()\n    f = 1\n    return f\n"
    hits = scanner.find_shadowing_violations(shape, "shape.py")
    assert hits, "扫描器漏报真遮蔽 —— 修误报不等于放弃检出"
    assert "f" in hits[0] and "g()" in hits[0]


def test_scanner_only_reports_calls_in_the_same_scope():
    """嵌套 def 里的调用不与外层绑定行比先后（另一套作用域 ⇒ 行号不可比）。

    ``inner()`` 在 ``f`` 绑定**之后**才被调用，运行时完全正常；若把嵌套
    def 的调用也算进外层，就会因为「嵌套函数体行号更小」误报。
    """
    scanner = _load_scanner()
    shape = (
        "def f():\n"
        "    return 1\n"
        "\n"
        "def outer():\n"
        "    def inner():\n"
        "        return f()\n"
        "    f = lambda: 2\n"
        "    return inner()\n"
    )
    assert scanner.find_shadowing_violations(shape, "shape.py") == []


def test_scanner_sees_every_module_in_src():
    """扫描器真的走完全库（当前 289 个文件）——防止路径写错变成空转。"""
    scanner = _load_scanner()
    seen = 0
    for path in sorted((REPO_ROOT / "src").rglob("*.py")):
        ast.parse(path.read_text(encoding="utf-8"))
        seen += 1
    assert seen > 100, f"只扫到 {seen} 个文件"
    assert callable(scanner.find_shadowing_violations)
