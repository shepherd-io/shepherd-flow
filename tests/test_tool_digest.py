"""工具调用摘要落地测试（设计 §八 补正 · P2.7）。

四条验收（每条都有**实跑证据**，不是「看起来对」）:

  ① **缺一不可**：贴实际话题回复正文 ⇒ **同时**含「工具调用摘要」与「结论」
  ② **摘要形态**：工具名 ＋ 一句话做了什么，**不是逐条流水 / 不贴原始输出**
  ③ **不污染主线**：摘要只出现在**卡片话题**里的回复上（主线 / 卡片 / 框架事件不受影响）
  ④ **不回归**：卡片化 / 本体消息形态 / 投递层**逐字不变**（关掉开关即回到接线前）

设计约束（本测试守护的性质）:

  - 「这一轮调用了哪些工具」是**事实** ⇒ 来源 = 工具审计链（registry），
    不是模型自述（因此记录点在工具执行处，消费点在投递层）
  - 摘要层是**旁路**：它坏掉不得影响工具执行 / 审计 / 投递（fail-soft）
  - 开关**独立可关**：关掉 ⇒ 话题回复逐字回到接线前
"""

from __future__ import annotations

import asyncio

import pytest

from shepherd.gateway import card_topic
from shepherd.gateway import tool_digest
from shepherd.gateway.adapter_base import SendResult
from shepherd.gateway.delivery import (
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    DeliveryEngine,
)
from shepherd.gateway.status import NullStatusReporter
from shepherd.locales import LocaleManager
from shepherd.tools.registry import ToolRegistry
from tool_fixtures import probe_policy

T = LocaleManager("zh").t
#: 中性测试署名（**不写任何真实实例名**）
BYLINE = "Host·3号"
CHAT = "oc_demo_chat"
CARD_ID = "om_card_1"
CONCLUSION = "✅ 总结：三条都已核对。"


# ══════════════════════════════════════════════════════════════════════
# 夹具 · Fixtures
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def _clean_digest():
    """每条用例前后清摘要寄存器 + 复位渲染器（进程级寄存器不串味）。"""
    tool_digest.begin()
    tool_digest.set_renderer(NullStatusReporter("zh"))
    yield
    tool_digest.begin()
    tool_digest.set_renderer(None)


@pytest.fixture(autouse=True)
def _clean_anchor():
    """每条用例前后清话题锚点。"""
    card_topic.clear()
    yield
    card_topic.clear()


class _CardAdapter:
    """支持卡片 + 话题回复的假适配器（平台边界观察点）。"""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.replies: list[dict] = []

    async def send_message(self, target, content, msg_type="text", card_template=None):
        self.sent.append({
            "target": target,
            "content": content,
            "msg_type": msg_type,
            "card_template": card_template,
        })
        return SendResult(success=True, message_id=f"om_{len(self.sent)}")

    async def reply_message(
        self, message_id, content, msg_type="text", *,
        card_template=None, reply_in_thread=True,
    ):
        self.replies.append({
            "message_id": message_id,
            "content": content,
            "msg_type": msg_type,
            "card_template": card_template,
            "reply_in_thread": reply_in_thread,
        })
        return SendResult(success=True, message_id=f"om_rep_{len(self.replies)}")


def _engine(**kw) -> DeliveryEngine:
    """带渲染函数的引擎（= 网关接线后的形态）。"""
    kw.setdefault("translator", T)
    return DeliveryEngine(**kw)


def _run(coro):
    return asyncio.run(coro)


def _registry_with(*tools: dict) -> ToolRegistry:
    reg = ToolRegistry()
    for tool in tools:
        reg.register(tool)
    return reg


def _fake_tool(name: str, *, fail: bool = False) -> dict:
    async def _handler(**kwargs) -> str:
        if fail:
            raise RuntimeError("simulated failure")
        return "ok"

    return {
        "name": name,
        "description": f"fake {name}",
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "handler": _handler,
        # 注册入口 fail-closed：夹具也要带策略声明（标 conditional 以免假漂移）
        "policy": probe_policy(name),
    }


# ══════════════════════════════════════════════════════════════════════
# ① 缺一不可：同一条话题回复里既有摘要、也有结论
# ══════════════════════════════════════════════════════════════════════


class TestTopicReplyCarriesBoth:
    def test_topic_reply_has_digest_and_conclusion(self):
        """🔴 锚点已置位 + 本轮有工具调用 ⇒ 话题回复**同时**含摘要与结论。"""
        tool_digest.note("read_file", {"path": "src/shepherd/gateway/delivery.py"})
        tool_digest.note("search_files", {"query": "card_topic"})
        card_topic.bind(CARD_ID, CHAT)

        adapter = _CardAdapter()
        _run(_engine().deliver(adapter, CHAT, CONCLUSION, kind=KIND_RESPONSE))

        assert adapter.sent == [], "进了话题就不该再往主线发一条"
        body = adapter.replies[-1]["content"]
        # ① 缺一不可
        assert T("tool_digest.word") in body, "话题回复缺「工具调用摘要」"
        assert CONCLUSION in body, "话题回复缺「结论」"
        # 结论**逐字**在最前（摘要是末尾补充，不是替换）
        assert body.splitlines()[0] == CONCLUSION
        assert adapter.replies[-1]["reply_in_thread"] is True
        print(f"\n[① 话题回复]\n{body}")

    def test_no_calls_says_so(self):
        """本轮**没有**工具调用 ⇒ 明说「未取证」（静默掉它 = 摘要失去意义）。"""
        card_topic.bind(CARD_ID, CHAT)
        adapter = _CardAdapter()
        _run(_engine().deliver(adapter, CHAT, CONCLUSION, kind=KIND_RESPONSE))
        body = adapter.replies[-1]["content"]
        assert T("tool_digest.heading_none", word=T("tool_digest.word")) in body
        assert CONCLUSION in body

    def test_apply_is_idempotent(self):
        """模型自己写了摘要 / 同一段被追加两次 ⇒ 不重复追加。"""
        tool_digest.note("read_file", {"path": "a.py"})
        once = tool_digest.apply(CONCLUSION)
        twice = tool_digest.apply(once)
        assert once == twice
        assert once.count(T("tool_digest.word")) == 1

    def test_switch_off_is_verbatim(self, monkeypatch):
        """🔴 开关关 ⇒ 话题回复**逐字回到接线前**（只有结论）。"""
        monkeypatch.setattr(tool_digest, "enabled", lambda agent="": False)
        tool_digest.note("read_file", {"path": "a.py"})
        card_topic.bind(CARD_ID, CHAT)
        adapter = _CardAdapter()
        _run(_engine().deliver(adapter, CHAT, CONCLUSION, kind=KIND_RESPONSE))
        assert adapter.replies[-1]["content"] == CONCLUSION


# ══════════════════════════════════════════════════════════════════════
# ② 摘要形态：工具名 ＋ 一句话；不是流水、不是原始输出
# ══════════════════════════════════════════════════════════════════════


class TestDigestShape:
    def test_line_is_tool_plus_what(self):
        """一条 = 工具名 ＋ 一句话做了什么（与运行期进度行**同源**）。"""
        tool_digest.note("read_file", {"path": "src/shepherd/gateway/delivery.py"})
        block = tool_digest.render()
        line = [ln for ln in block.splitlines() if ln.startswith("- ")][0]
        expected = NullStatusReporter("zh").tool_digest_line(
            "read_file", {"path": "src/shepherd/gateway/delivery.py"}
        )
        assert line == T("tool_digest.item", line=expected)
        assert "读取" in line and "delivery.py" in line
        print(f"\n[② 摘要行] {line}")
        print(f"[② 进度行] {expected}（**逐字相同** ⇒ 同一份事实、同一种说法）")

    def test_same_call_collapsed(self):
        """同名同参 ⇒ **合并**（×N）：摘要不是逐条流水。"""
        for _ in range(3):
            tool_digest.note("read_file", {"path": "a.py"})
        block = tool_digest.render()
        assert block.count("- ") == 1
        assert "×3" in block
        assert "3 次调用" in block

    def test_distinct_args_not_collapsed(self):
        """同名**不同参** ⇒ 不合并（「查了什么」不同就是两件事）。"""
        tool_digest.note("read_file", {"path": "a.py"})
        tool_digest.note("read_file", {"path": "b.py"})
        assert tool_digest.render().count("- ") == 2

    def test_outcome_markers(self):
        """未执行 / 失败**如实标出**（不替模型遮掩，也不冒充成功）。"""
        tool_digest.note("write_file", {"path": "x.md"}, outcome=tool_digest.OUTCOME_REFUSED)
        tool_digest.note("bogus", {}, outcome=tool_digest.OUTCOME_UNKNOWN)
        tool_digest.note("terminal", {"command": "ls"}, outcome=tool_digest.OUTCOME_FAILED)
        block = tool_digest.render()
        assert "⛔" in block and "（未执行：被工具策略拦下）" in block
        assert "（未执行：工具不存在）" in block
        assert "⚠️" in block and "（执行失败）" in block

    def test_no_raw_output(self):
        """⛔ 不贴原始输出：超长参数**截断**（摘要是概要，不是日志）。"""
        long_arg = "x" * 500
        tool_digest.note("read_file", {"path": long_arg})
        block = tool_digest.render()
        assert long_arg not in block, "原文照搬 = 违反「不贴原始输出」"
        assert max(len(ln) for ln in block.splitlines()) < 200
        print(f"\n[② 截断] {block.splitlines()[-1][:80]}")

    def test_capped_with_omission_note(self):
        """超过上限 ⇒ 只列前 N 条 + **明说省略了多少**（不静默丢）。"""
        for i in range(tool_digest.MAX_ITEMS + 5):
            tool_digest.note("read_file", {"path": f"f{i}.py"})
        block = tool_digest.render()
        assert block.count("- ") == tool_digest.MAX_ITEMS + 1  # +1 = 省略提示那一行
        assert "另有 5 次调用未列出" in block

    def test_renderer_unwired_degrades_loudly(self, capsys, monkeypatch):
        """渲染器未接线 ⇒ 只给工具名（可发现的降级，不静默）。"""
        # 提醒是**每进程一次**的闩（故意的：每轮都刷屏 = 噪音²）⇒ 这条用例要独立
        # 复现「它确实说话了」，就必须自己拿住那个闩：否则同进程里先跑过的别处
        # 一旦触发过（任何一次「渲染器没接线」的调用），这里读到的输出永远是空的
        # ⇒ 用例结果取决于**跑在它前面的别的文件**（进程级状态不隔离）。
        monkeypatch.setattr(tool_digest, "_warned_no_renderer", False)
        tool_digest.set_renderer(None)
        tool_digest.note("read_file", {"path": "a.py"})
        block = tool_digest.render()
        assert "read_file" in block
        assert "a.py" not in block, "没渲染器 ⇒ 不编「做了什么」"
        assert "渲染器未接线" in capsys.readouterr().out

    def test_render_failure_is_soft(self, monkeypatch, capsys):
        """渲染炸了 ⇒ 原正文照发（旁路绝不丢消息）。"""
        tool_digest.note("read_file", {"path": "a.py"})

        def _boom(*a, **kw):
            raise RuntimeError("render exploded")

        monkeypatch.setattr(tool_digest, "_one_line", _boom)
        assert tool_digest.apply(CONCLUSION) == CONCLUSION
        assert "摘要渲染失败" in capsys.readouterr().out

    def test_apply_on_empty_content(self):
        """空正文 ⇒ 原样返回（不给一条空消息补摘要）。"""
        tool_digest.note("read_file", {"path": "a.py"})
        assert tool_digest.apply("") == ""
        assert tool_digest.apply("   ") == "   "


# ══════════════════════════════════════════════════════════════════════
# ③ 不污染主线：摘要只出现在「卡片话题」里的那条回复上
# ══════════════════════════════════════════════════════════════════════


class TestOnlyTopicReplies:
    def test_main_line_untouched(self):
        """**没有**锚点（走主线）⇒ 逐字不变（不追加摘要）。"""
        tool_digest.note("read_file", {"path": "a.py"})
        adapter = _CardAdapter()
        _run(_engine().deliver(adapter, CHAT, CONCLUSION, kind=KIND_RESPONSE))
        assert adapter.replies == []
        assert adapter.sent[-1]["content"] == CONCLUSION

    def test_explicit_empty_reply_to_untouched(self):
        """显式 ``reply_to=""``（明确不进话题）⇒ 逐字不变。"""
        tool_digest.note("read_file", {"path": "a.py"})
        card_topic.bind(CARD_ID, CHAT)
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, CONCLUSION, kind=KIND_RESPONSE, reply_to="",
        ))
        assert adapter.sent[-1]["content"] == CONCLUSION

    def test_framework_event_untouched(self):
        """框架事件：**进话题**（分身唤醒整轮进话题）但**不追加摘要**（内容逐字不变）。

        「投递」与「摘要追加」是两件事：② 的话题投递按锚点对**所有** kind 生效；
        ②.5 的摘要追加仍只对结论 —— 过程已以工具行实时进话题，再给每条框架事件
        拖一个摘要尾巴只是噪声。用户裁定 2026-09-27。
        """
        tool_digest.note("read_file", {"path": "a.py"})
        card_topic.bind(CARD_ID, CHAT)
        adapter = _CardAdapter()
        _run(_engine().deliver(adapter, CHAT, "🗂️ 已归档", kind=KIND_FRAMEWORK_EVENT))
        assert adapter.sent == [], "进话题后**不该**再往主线发一条"
        assert adapter.replies[-1]["content"] == "🗂️ 已归档", "框架事件内容**逐字不变**"

    def test_card_message_untouched(self):
        """卡片**本身**（非本体消息）即便带锚点 ⇒ 不追加（摘要说的是**本体**做了什么）。"""
        tool_digest.note("read_file", {"path": "a.py"})
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, "分身回报正文", kind=KIND_RESPONSE,
            sender=BYLINE, reply_to=CARD_ID,
        ))
        # 卡片消息走的是「引用/话题回复」通道（形态仍是卡片）
        assert adapter.sent == []
        assert adapter.replies[-1]["msg_type"] == "card"
        assert adapter.replies[-1]["content"] == f"{BYLINE}\n分身回报正文"
        assert T("tool_digest.word") not in str(adapter.replies[-1]["card_template"])

    def test_topic_toggle_off_no_digest(self, monkeypatch):
        """话题回复关掉（回主线）⇒ 摘要自然也不出现（逐字回到接线前）。"""
        from shepherd.gateway import non_self_card

        monkeypatch.setattr(non_self_card, "topic_reply_enabled", lambda agent="": False)
        tool_digest.note("read_file", {"path": "a.py"})
        card_topic.bind(CARD_ID, CHAT)
        adapter = _CardAdapter()
        _run(_engine().deliver(adapter, CHAT, CONCLUSION, kind=KIND_RESPONSE))
        assert adapter.replies == []
        assert adapter.sent[-1]["content"] == CONCLUSION


# ══════════════════════════════════════════════════════════════════════
# ④ 不回归：形态 / 署名逐字不变（只在必要时重新判定形态）
# ══════════════════════════════════════════════════════════════════════


class TestNoRegression:
    def test_msg_type_recomputed_only_when_digest_added(self):
        """追加改变了正文 ⇒ 形态按**内容**重判（Markdown 列表不该当 ``text`` 发）。"""
        tool_digest.note("read_file", {"path": "a.py"})
        card_topic.bind(CARD_ID, CHAT)
        adapter = _CardAdapter()
        _run(_engine().deliver(adapter, CHAT, "纯文本结论", kind=KIND_RESPONSE))
        assert adapter.replies[-1]["msg_type"] == "markdown"

    def test_msg_type_unchanged_without_digest(self):
        """没追加 ⇒ 形态判定**与接线前逐字相同**（纯文本仍是 text）。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(adapter, CHAT, "纯文本结论", kind=KIND_RESPONSE))
        assert adapter.sent[-1]["msg_type"] == "text"

    def test_byline_still_first_line(self):
        """署名仍在**第一行**（摘要追加不改既有身份前缀行为）。"""
        tool_digest.note("read_file", {"path": "a.py"})
        card_topic.bind(CARD_ID, CHAT)
        adapter = _CardAdapter()
        _run(_engine().deliver(adapter, CHAT, CONCLUSION, kind=KIND_RESPONSE, sender=BYLINE))
        body = adapter.replies[-1]["content"]
        assert body.splitlines()[0] == BYLINE
        assert body.splitlines()[1] == CONCLUSION

    def test_digest_is_appended_at_the_end(self):
        """摘要在**末尾**：本体的结论（含 ✅ 前缀）仍在最前，逐字不变。"""
        tool_digest.note("search_files", {"query": "x"})
        body = tool_digest.apply("✅ 结论先说完")
        assert body.splitlines()[0] == "✅ 结论先说完"
        assert body.splitlines()[2].startswith("🧰")


# ══════════════════════════════════════════════════════════════════════
# 事实来源：记录点在**工具执行处**（审计链同源），不是模型自述
# ══════════════════════════════════════════════════════════════════════


class TestDigestComesFromAuditChain:
    def test_executed_tool_is_recorded(self):
        """工具**真的执行了** ⇒ 摘要里就有它（与审计链同源）。"""
        reg = _registry_with(_fake_tool("read_file"))
        _run(reg.execute("read_file", {"path": "a.py"}))
        assert tool_digest.records() == [("read_file", {"path": "a.py"}, "ok")]
        # 审计链与摘要**逐条对应**（同一次调用，不是两份记录）
        assert reg.get_tool_call_records()[0].tool_name == "read_file"

    def test_failed_tool_marked(self):
        """工具抛异常 ⇒ 标 ``failed``（不冒充成功）。"""
        reg = _registry_with(_fake_tool("read_file", fail=True))
        _run(reg.execute("read_file", {"path": "a.py"}))
        assert tool_digest.records()[0][2] == tool_digest.OUTCOME_FAILED

    def test_refused_tool_marked_unexecuted(self):
        """被策略拦下 ⇒ 标 ``refused``（**未执行**，但过程事实要留）。"""
        reg = _registry_with(_fake_tool("write_file"))

        class _DenyAll:
            def allows(self, name: str) -> bool:
                return False

            def deny_message(self, name: str) -> str:
                return f"denied {name}"

        reg.set_policy(_DenyAll())
        _run(reg.execute("write_file", {"path": "x.md"}))
        outcome = tool_digest.records()[0][2]
        assert outcome == tool_digest.OUTCOME_REFUSED
        assert outcome in tool_digest.OUTCOMES

    def test_unknown_tool_marked_unexecuted(self):
        """工具名不存在（模型幻觉）⇒ 标 ``unknown``（**未执行**）。"""
        reg = _registry_with(_fake_tool("read_file"))
        _run(reg.execute("no_such_tool", {}))
        assert tool_digest.records()[0][2] == tool_digest.OUTCOME_UNKNOWN

    def test_digest_layer_failure_never_breaks_tools(self, monkeypatch):
        """🔴 摘要层炸了 ⇒ 工具照常执行、审计链照常落（旁路纪律）。"""
        def _boom(*a, **kw):
            raise RuntimeError("digest exploded")

        monkeypatch.setattr(tool_digest, "note", _boom)
        reg = _registry_with(_fake_tool("read_file"))
        assert _run(reg.execute("read_file", {"path": "a.py"})) == "ok"
        assert len(reg.get_tool_call_records()) == 1

    def test_begin_resets_turn(self):
        """run 起点 ``begin()`` ⇒ 上一轮的调用**绝不**串到这一轮。"""
        tool_digest.note("read_file", {"path": "last-turn.py"})
        tool_digest.begin()
        assert tool_digest.records() == []
        assert tool_digest.total() == 0

    def test_record_cap_keeps_memory_bounded(self):
        """记录数上限：超出只计数不存（防病态工具循环撑爆内存）。"""
        for i in range(tool_digest.MAX_TRACKED + 7):
            tool_digest.note("t", {"i": i})
        assert len(tool_digest.records()) == tool_digest.MAX_TRACKED
        assert tool_digest.total() == tool_digest.MAX_TRACKED + 7


# ══════════════════════════════════════════════════════════════════════
# 配置：默认值在单一真源 · Flags declared in DEFAULT_CONFIG
# ══════════════════════════════════════════════════════════════════════


class TestConfigSingleSource:
    def test_flag_declared_in_default_config(self):
        from shepherd.config_loader import DEFAULT_CONFIG, load_feature_flag

        block = DEFAULT_CONFIG["gateway"]["non_self_card"]
        assert block["tool_digest"] is True, "默认必须声明在单一真源里"
        assert load_feature_flag(tool_digest.CONFIG_FLAG) is True
        assert tool_digest.enabled() is True

    def test_outcome_vocabulary_matches_registry(self):
        """结果词表**只**有一份（registry 侧的字面量必须与这里一致）。"""
        from shepherd.tools import registry as reg_mod

        assert {
            reg_mod._OUTCOME_OK,
            reg_mod._OUTCOME_FAILED,
            reg_mod._OUTCOME_REFUSED,
            reg_mod._OUTCOME_UNKNOWN,
        } == set(tool_digest.OUTCOMES)

    def test_locales_have_digest_block(self):
        """文案在 locales（不硬编码在代码里），中英各一份。"""
        for lang, expects in (("zh", "工具调用摘要"), ("en", "Tool calls")):
            assert LocaleManager(lang).t("tool_digest.word") == expects
            assert "{count}" in LocaleManager(lang).t("tool_digest.heading")
