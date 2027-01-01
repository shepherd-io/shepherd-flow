"""用户可见的「上下文已压缩」提示（0.9.2 · M4 · GitHub #601）—— 定向测试.

设计 docs: 0.9.2 §3.7 的口径，逐条钉死：

1. **仅成功应用时发一次**：in-loop 压缩**确认应用**（messages / 摘要 / 账本 / 批次
   已提交）后才发；``no-gain`` / 摘要失败 / 账本构造异常 / 跳过 / 未达阈值一律不发。
   每次 applied 批次恰好一条。
2. **走既有 StatusReporter**：新增专用方法 ``context_compressed`` —— 飞书走
   ``framework_event=True``（投递层 post+md，可见、不受节流、不占 messages）；
   CLI / journald 走状态行；无 reporter / 无人类受众（A2A、牧笛）/ 无会话 /
   不支持的通道 = no-op，**不回落**成模型消息。
3. **提示内容**：只有结构化计数（compression_id / before_tokens / after_tokens /
   dropped_messages / dropped_tool_calls / accounted_tool_calls / ledger_entries /
   turn_range）—— 不含摘要正文、账本正文、工具参数或结果原文。
4. **不污染模型**：不 append 到 messages、不改 system prompt / 摘要 / 账本；
   reporter 抛异常被吞掉，压缩结果与回合不受影响；``maybe_compress`` 返回契约不变。
5. **文案**：``locales/zh.yaml`` + ``locales/en.yaml`` 的 ``gateway.context_compressed``。
"""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from test_in_loop_compression import (
    _cfg,
    _check,
    _InlineLLM,
    _run,
    _stream,
)

from shepherd.core.loop import (
    EXIT_COMPLETED,
    ContextBudgetCheck,
    RunContextBudget,
    _compose_history_summary,
    _InLoopCompressor,
    set_locale,
)
from shepherd.gateway.delivery import KIND_FRAMEWORK_EVENT, DeliveryEngine
from shepherd.gateway.status import (
    CLIStatusReporter,
    FeishuStatusReporter,
    FluteStatusReporter,
    JournaldStatusReporter,
    NullStatusReporter,
    clear_turn_origin,
    get_framework_event_sink,
    note_turn_origin,
    set_framework_event_sink,
)
from shepherd.locales import LocaleManager

#: 「每次确认应用」发出去的提示字段（多一个少一个都不行 —— 尤其不许有摘要/账本正文）.
_NOTICE_KEYS = frozenset({
    "compression_id",
    "before_tokens",
    "after_tokens",
    "dropped_messages",
    "dropped_tool_calls",
    "accounted_tool_calls",
    "ledger_entries",
    "turn_range",
})

_BUDGET = RunContextBudget(
    ok=True,
    context_length=600000,
    max_tokens=4096,
    window_source="explicit",
    threshold_tokens=64000,
    compression_enabled=True,
    protect_last_n=3,
    target_ratio=0.2,
)


@pytest.fixture(autouse=True)
def _en_locale():
    set_locale("en")
    yield
    set_locale("en")


class _RecordingReporter(NullStatusReporter):
    """最小汇报器替身：继承静默报告器（其余 convenience 方法全是 no-op），
    只记 ``context_compressed`` 的调用参数."""

    def __init__(self, locale: str = "en") -> None:
        super().__init__(locale)
        self.calls: list[dict] = []

    def context_compressed(self, **kwargs) -> bool:
        self.calls.append(dict(kwargs))
        return True


class _ExplodingReporter:
    """每次调用都抛异常的 reporter（旁路纪律：绝不影响压缩结果 / 回合）."""

    def __init__(self) -> None:
        self.calls = 0

    def context_compressed(self, **kwargs) -> bool:
        self.calls += 1
        raise RuntimeError("reporter down")


class _LegacyReporter:
    """旧 / 自定义报告器：**没有** ``context_compressed`` 方法."""


class _RaisingCompressor:
    """摘要调用失败（历史候选路径）."""

    async def compress_turns(self, turns, latest_message, **kwargs):
        raise RuntimeError("summary backend down")


# ══════════════════════════════════════════════════════════════════════
# 1. applied ⇒ 恰好一条，字段齐全且只有结构化计数
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_applied_compression_emits_exactly_one_notice():
    ctx = SimpleNamespace()
    rec = _RecordingReporter()
    messages = _stream(["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"])
    comp = _InLoopCompressor(
        llm=None, budget=_BUDGET, ctx=ctx, protected_ids=set(),
        current_turn_msg=messages[0], reporter=rec,
    )

    out_messages, _summary, post = await comp.maybe_compress(
        turn=1, messages=messages, system_base="sys", turn_tools=None,
        check=_check(120000),
    )
    assert post is not None, "本用例必须真的压过"
    batch = ctx.compression
    assert batch is ctx.compression

    assert len(rec.calls) == 1, "一次 applied 批次恰好一条提示"
    call = rec.calls[0]
    assert set(call) == _NOTICE_KEYS, f"字段集合必须恰好是结构化计数: {sorted(call)}"
    assert isinstance(call["compression_id"], str) and call["compression_id"] == batch.compression_id
    assert call["compression_id"].startswith("cmp_")
    assert call["before_tokens"] == 120000
    assert call["after_tokens"] == int(post.estimated_tokens)
    assert call["after_tokens"] < call["before_tokens"], "前后 token 必须是真实估算"
    assert call["dropped_messages"] == len(messages) - len(out_messages) == 4
    assert call["dropped_tool_calls"] == batch.dropped_tool_calls == 2
    assert call["accounted_tool_calls"] == batch.accounted_tool_calls == 2
    assert call["ledger_entries"] == len(comp.ledger_entries) == 2
    assert call["turn_range"] == batch.turn_range and call["turn_range"]
    for key in ("before_tokens", "after_tokens", "dropped_messages",
                "dropped_tool_calls", "accounted_tool_calls", "ledger_entries"):
        assert isinstance(call[key], int), f"{key} 必须是 int"


@pytest.mark.asyncio
async def test_second_applied_compression_emits_its_own_single_notice():
    ctx = SimpleNamespace()
    rec = _RecordingReporter()
    anchor = {"role": "user", "content": [{"type": "text", "text": "go"}]}
    messages = _stream(["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"], anchor=anchor)
    comp = _InLoopCompressor(
        llm=None, budget=_BUDGET, ctx=ctx, protected_ids=set(),
        current_turn_msg=anchor, reporter=rec,
    )

    _o1, _s1, post1 = await comp.maybe_compress(
        turn=1, messages=messages, system_base="sys", turn_tools=None,
        check=_check(120000),
    )
    assert post1 is not None and len(rec.calls) == 1
    assert rec.calls[0]["ledger_entries"] == 2

    messages2 = _stream(["c1", "c2", "c3", "c4", "c9", "c10", "c11", "c12"], anchor=anchor)
    _o2, _s2, post2 = await comp.maybe_compress(
        turn=2, messages=messages2, system_base="sys", turn_tools=None,
        check=_check(500000),
    )
    assert post2 is not None and len(rec.calls) == 2, "第二次 applied ⇒ 再一条（不重发上一条）"
    second = rec.calls[1]
    assert set(second) == _NOTICE_KEYS
    assert second["compression_id"] != rec.calls[0]["compression_id"]
    assert second["ledger_entries"] == 3, "账本累计条目（去重后 3 条）"
    assert second["dropped_tool_calls"] == 2 and second["accounted_tool_calls"] == 2


# ══════════════════════════════════════════════════════════════════════
# 2. 不发的情形：no-gain / 摘要失败 / 账本构造异常 / 跳过 / 未达阈值
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_no_gain_emits_nothing(capsys):
    rec = _RecordingReporter()
    messages = _stream(["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"])
    comp = _InLoopCompressor(
        llm=None, budget=_BUDGET, ctx=None, protected_ids=set(),
        current_turn_msg=messages[0], reporter=rec,
    )

    out_messages, _summary, post = await comp.maybe_compress(
        turn=1, messages=messages, system_base="S" * 600000, turn_tools=None,
        check=_check(64001),
    )
    assert post is None and out_messages is messages and _summary == ""
    assert comp.blocked is True
    assert rec.calls == [], "no-gain 不得发提示"
    assert "yielded no gain" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_summary_failure_emits_nothing(capsys):
    rec = _RecordingReporter()
    history: list[dict] = []
    for i in range(12):
        history.append({"role": "user", "content": f"hist-u{i}"})
        history.append({"role": "assistant", "content": f"hist-a{i}"})
    anchor = {"role": "user", "content": [{"type": "text", "text": "go"}]}
    messages = history + [anchor]

    comp = _InLoopCompressor(
        llm=None, budget=_BUDGET, ctx=None, protected_ids=set(),
        current_turn_msg=anchor, reporter=rec,
    )
    comp._compressor = _RaisingCompressor()

    out_messages, _summary, post = await comp.maybe_compress(
        turn=1, messages=messages, system_base="sys", turn_tools=None,
        check=_check(120000),
    )
    assert post is None and out_messages is messages
    assert comp.blocked is True, "摘要失败 ⇒ 封口"
    assert rec.calls == [], "摘要失败不得发提示"
    assert "in-loop compression failed" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_ledger_build_failure_emits_nothing(capsys):
    rec = _RecordingReporter()
    messages = _stream(["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"])
    messages[7]["content"][0]["name"] = ""  # 畸形 tool_use ⇒ 账本构造必抛
    comp = _InLoopCompressor(
        llm=None, budget=_BUDGET, ctx=None, protected_ids=set(),
        current_turn_msg=messages[0], reporter=rec,
    )

    out_messages, _summary, post = await comp.maybe_compress(
        turn=1, messages=messages, system_base="sys", turn_tools=None,
        check=_check(120000),
    )
    assert post is None and out_messages is messages and _summary == ""
    assert rec.calls == [], "账本构造异常不得发提示"
    assert "ledger build failed" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_below_threshold_emits_nothing():
    rec = _RecordingReporter()
    messages = _stream(["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"])
    comp = _InLoopCompressor(
        llm=None, budget=_BUDGET, ctx=None, protected_ids=set(),
        current_turn_msg=messages[0], reporter=rec,
    )

    out_messages, _summary, post = await comp.maybe_compress(
        turn=1, messages=messages, system_base="sys", turn_tools=None,
        check=_check(1000),
    )
    assert post is None and out_messages is messages and _summary == ""
    assert comp.attempts == 0, "未达阈值 ⇒ 连尝试都不算"
    assert rec.calls == [], "未达阈值不得发提示"


@pytest.mark.asyncio
async def test_skipped_when_no_candidate_emits_nothing():
    """轮次不足 head+tail（无可裁候选）⇒ 跳过，不发提示."""
    rec = _RecordingReporter()
    messages = _stream(["c1", "c2"])
    comp = _InLoopCompressor(
        llm=None, budget=_BUDGET, ctx=None, protected_ids=set(),
        current_turn_msg=messages[0], reporter=rec,
    )

    out_messages, _summary, post = await comp.maybe_compress(
        turn=1, messages=messages, system_base="sys", turn_tools=None,
        check=_check(120000),
    )
    assert post is None and out_messages is messages
    assert rec.calls == [], "没有可裁候选 ⇒ 跳过，不发提示"


# ══════════════════════════════════════════════════════════════════════
# 3. 不污染模型：messages / system / 摘要 / 账本；reporter 异常被吞
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_notice_never_enters_messages_system_summary_or_ledger():
    ctx = SimpleNamespace()
    rec = _RecordingReporter()
    messages = _stream(["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"])
    comp = _InLoopCompressor(
        llm=None, budget=_BUDGET, ctx=ctx, protected_ids=set(),
        current_turn_msg=messages[0], reporter=rec,
    )

    out_messages, summary, post = await comp.maybe_compress(
        turn=1, messages=messages, system_base="sys", turn_tools=None,
        check=_check(120000),
    )
    assert post is not None and len(rec.calls) == 1

    notice_text = LocaleManager("en").t("gateway.context_compressed")
    assert "Context compressed" in notice_text  # 前提：文案确实是这句
    system = _compose_history_summary("sys", summary, comp.ledger_text)

    # ① messages 里没有多出提示消息，也没有任何提示文字
    assert len(out_messages) == len(messages) - 4
    assert all(m["role"] in ("user", "assistant") for m in out_messages)
    assert not any(
        "Context compressed" in json.dumps(m, ensure_ascii=False) for m in out_messages
    )
    # ② 摘要 / 账本 / system 提示都没被改写
    assert "Context compressed" not in (summary or "")
    assert "Context compressed" not in comp.ledger_text
    assert "Context compressed" not in (system or "")
    assert comp.ledger_text.startswith("## 本轮已执行动作")
    # ③ 压缩结果字段不被提示污染（返回值契约不变）
    assert isinstance(post, ContextBudgetCheck)
    assert ctx.compression.compression_id == rec.calls[0]["compression_id"]


@pytest.mark.asyncio
async def test_reporter_exception_is_swallowed_and_compression_still_applies(capsys):
    ctx = SimpleNamespace()
    bad = _ExplodingReporter()
    messages = _stream(["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"])
    comp = _InLoopCompressor(
        llm=None, budget=_BUDGET, ctx=ctx, protected_ids=set(),
        current_turn_msg=messages[0], reporter=bad,
    )

    out_messages, _summary, post = await comp.maybe_compress(
        turn=1, messages=messages, system_base="sys", turn_tools=None,
        check=_check(120000),
    )
    assert bad.calls == 1, "确实尝试发过一次"
    assert post is not None, "reporter 抛异常不得影响压缩结果"
    assert comp.count == 1 and comp.blocked is False
    assert len(out_messages) == len(messages) - 4
    assert [e.tool_use_id for e in comp.ledger_entries] == ["c4", "c5"]
    assert ctx.compression.dropped_tool_calls == 2
    out = capsys.readouterr().out
    assert "compression notice not delivered" in out
    assert "[loop] 🗜️ in-loop compression #1" in out


@pytest.mark.asyncio
async def test_reporter_none_and_legacy_reporter_are_safe():
    """无 reporter / 没有该方法的老报告器 ⇒ 不发也不崩（0.9.1 行为）."""
    for reporter in (None, _LegacyReporter()):
        messages = _stream(["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"])
        comp = _InLoopCompressor(
            llm=None, budget=_BUDGET, ctx=None, protected_ids=set(),
            current_turn_msg=messages[0], reporter=reporter,
        )
        out_messages, _summary, post = await comp.maybe_compress(
            turn=1, messages=messages, system_base="sys", turn_tools=None,
            check=_check(120000),
        )
        assert post is not None, f"reporter={reporter!r} 不得影响压缩"
        assert len(out_messages) == len(messages) - 4
        assert comp.count == 1


# ══════════════════════════════════════════════════════════════════════
# 4. 端到端：core/loop.py 构造时注入既有 reporter ⇒ 恰好一条
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_agent_loop_injects_reporter_and_emits_once_per_batch(capsys):
    """core/loop.py 构造 ``_InLoopCompressor`` 时注入既有 reporter ⇒ 每次 applied 批次恰好一条."""
    rec = _RecordingReporter()
    llm = _InlineLLM(n_tool_turns=12)
    outcome = await _run(_cfg(max_turns=16), llm, reporter=rec)

    assert outcome.exit_reason == EXIT_COMPLETED
    assert llm.summary_calls == 0, "纯回合内候选 ⇒ 不走文本摘要"
    out = capsys.readouterr().out
    batches = out.count("[loop] 🗜️ in-loop compression #")
    assert batches == 3, f"这条用例依赖真的压了 3 次: {out[-1200:]}"
    assert len(rec.calls) == batches, "每个 applied 批次恰好一条提示（不多不少）"
    assert len({c["compression_id"] for c in rec.calls}) == batches, "每条提示的批次 id 各异"

    ledger_total = 0
    for call in rec.calls:
        assert set(call) == _NOTICE_KEYS
        assert call["compression_id"].startswith("cmp_")
        assert call["dropped_messages"] > 0
        assert call["dropped_tool_calls"] == call["accounted_tool_calls"] > 0
        assert call["before_tokens"] > call["after_tokens"] > 0
        assert call["turn_range"]
        ledger_total += call["accounted_tool_calls"]
        assert call["ledger_entries"] == ledger_total, "ledger_entries 是累计账本条目数"

    # 提示没进模型上下文：所有主调用（system / messages）里都找不到提示文案
    for c in llm.main_calls:
        assert "Context compressed" not in (c["system"] or "")
        assert "Context compressed" not in json.dumps(c["messages"], ensure_ascii=False)


# ══════════════════════════════════════════════════════════════════════
# 5. 文案：zh / en 双基准渲染
# ══════════════════════════════════════════════════════════════════════

_FIELDS = {
    "compression_id": "cmp_abc123",
    "before_tokens": 120000,
    "after_tokens": 30000,
    "dropped_messages": 40,
    "dropped_tool_calls": 12,
    "accounted_tool_calls": 12,
    "ledger_entries": 15,
    "turn_range": "in-turn:12",
}


def test_zh_locale_renders_structured_counters():
    text = LocaleManager("zh").t("gateway.context_compressed", **_FIELDS)
    assert "上下文已压缩" in text
    for needle in ("cmp_abc123", "120000", "30000", "40", "12", "15", "in-turn:12"):
        assert needle in text, f"zh 渲染缺字段: {needle}"
    for label in ("批次", "估算词元", "被裁消息", "本轮工具调用", "动作账本", "轮次范围"):
        assert label in text
    assert text.count("\n") == 5, "标题 + 5 行计数"


def test_en_locale_renders_structured_counters():
    text = LocaleManager("en").t("gateway.context_compressed", **_FIELDS)
    assert "Context compressed" in text
    for needle in ("cmp_abc123", "120000", "30000", "40", "12", "15", "in-turn:12"):
        assert needle in text, f"en 渲染缺字段: {needle}"
    for label in ("Batch", "Estimated tokens", "Dropped messages", "Turn range"):
        assert label in text


def test_locale_key_present_in_both_baselines_and_no_mixed_language():
    from shepherd.locales import check_locales_sync, check_no_mixed_language

    ok, report = check_locales_sync()
    assert ok, report
    ok, report = check_no_mixed_language()
    assert ok, report


# ══════════════════════════════════════════════════════════════════════
# 6. 通道：CLI / journald 状态行；飞书 framework_event → post+md；
#    A2A / 无会话 / 牧笛 / null ⇒ no-op
# ══════════════════════════════════════════════════════════════════════

def test_cli_reporter_prints_status_line():
    stream = io.StringIO()
    r = CLIStatusReporter("zh", enabled=True, stream=stream)
    assert r.context_compressed(**_FIELDS) is True
    out = stream.getvalue()
    assert "上下文已压缩" in out
    assert "cmp_abc123" in out and "120000" in out and "30000" in out


def test_journald_reporter_emits_one_json_status_line():
    stream = io.StringIO()
    r = JournaldStatusReporter("en", enabled=True, stream=stream)
    assert r.context_compressed(**_FIELDS) is True
    lines = stream.getvalue().splitlines()
    assert len(lines) == 1, "journald 一行一条"
    entry = json.loads(lines[0])
    assert entry["LEVEL"] == "gateway"
    assert "Context compressed" in entry["MESSAGE"]
    assert "cmp_abc123" in entry["MESSAGE"]


def _feishu_reporter(adapter=None, chat_id: str = "oc_cc_chat", **kw) -> FeishuStatusReporter:
    return FeishuStatusReporter(
        "zh", adapter=adapter, chat_id=chat_id, throttle_sec=kw.pop("throttle_sec", 5.0), **kw
    )


def test_feishu_reporter_notice_is_framework_event_and_not_throttled():
    """飞书：框架事件（不受 show_tools / 节流窗口影响）."""
    captured: list[tuple[str, str]] = []
    prev = get_framework_event_sink()
    set_framework_event_sink(lambda chat, text: captured.append((chat, text)))
    try:
        r = _feishu_reporter(
            adapter=object(), show_tools=False, throttle_sec=60.0,
        )
        assert r.context_compressed(**_FIELDS) is True
        # 同窗口里再发一次也照样可见（提示不是工具进度，不该被节流吃掉）
        assert r.context_compressed(**_FIELDS) is True
    finally:
        set_framework_event_sink(prev)

    assert len(captured) == 2
    chat, text = captured[0]
    assert chat == "oc_cc_chat"
    assert "上下文已压缩" in text and "cmp_abc123" in text
    assert "120000" in text and "30000" in text


def test_feishu_notice_noop_without_chat_or_adapter():
    captured: list[tuple[str, str]] = []
    prev = get_framework_event_sink()
    set_framework_event_sink(lambda chat, text: captured.append((chat, text)))
    try:
        no_chat = FeishuStatusReporter("zh", adapter=object(), chat_id="")
        assert no_chat.context_compressed(**_FIELDS) is False
        no_adapter = FeishuStatusReporter("zh", adapter=None, chat_id="oc_x")
        assert no_adapter.context_compressed(**_FIELDS) is False
    finally:
        set_framework_event_sink(prev)
    assert captured == [], "无会话 / 无适配器 ⇒ no-op"


def test_feishu_notice_noop_on_a2a_and_flute_turns():
    """无人类受众（A2A）/ 牧笛回合 ⇒ no-op；不回落成模型消息."""
    captured: list[tuple[str, str]] = []
    prev = get_framework_event_sink()
    set_framework_event_sink(lambda chat, text: captured.append((chat, text)))
    r = _feishu_reporter(adapter=object(), chat_id="oc_cc_chat")
    token = None
    try:
        token = note_turn_origin("feishu", chat_id="oc_cc_chat", peer_is_agent=True)
        assert r.context_compressed(**_FIELDS) is False, "A2A ⇒ no-op"
        clear_turn_origin(token)

        token = note_turn_origin(
            "flute", chat_id="user-1", conversation_id="cv_abc",
        )
        assert r.context_compressed(**_FIELDS) is False, "牧笛回合 ⇒ no-op"
        clear_turn_origin(token)

        token = note_turn_origin("")
        assert r.context_compressed(**_FIELDS) is True, "正常人类回合 ⇒ 发"
    finally:
        clear_turn_origin(token)
        set_framework_event_sink(prev)
    assert [c[0] for c in captured] == ["oc_cc_chat"], f"只在人类回合发过一次: {captured}"


def test_flute_and_null_reporters_are_noop():
    class _FluteAdapter:
        def __init__(self):
            self.reported = []

        async def report_tool_progress(self, *a, **kw):  # pragma: no cover - 不应被调用
            self.reported.append((a, kw))

    adapter = _FluteAdapter()
    f = FluteStatusReporter("zh", adapter=adapter)
    assert f.context_compressed(**_FIELDS) is False
    assert adapter.reported == [], "牧笛没有压缩提示形态 ⇒ 不上报、不回落"

    n = NullStatusReporter("en")
    assert n.context_compressed(**_FIELDS) is False


class TestFeishuNoticeLandsAsPostMd:
    """飞书真形态：framework_event → 投递层 → 适配器 post+md（既有断言）."""

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_notice_lands_as_post_md(self, mock_post, mock_token, capsys):
        mock_token.return_value = "tok_ok"
        resp = MagicMock()
        resp.json.return_value = {"code": 0, "data": {"message_id": "om_cc_001"}}
        resp.raise_for_status.return_value = None
        payload_box: dict = {}

        async def _capture(*args, **kwargs):
            payload_box.update(kwargs["json"])
            return resp

        mock_post.side_effect = _capture

        from shepherd.gateway.feishu_adapter import FeishuAdapter

        adapter = FeishuAdapter(app_id="cli_x", app_secret="sec_x")
        engine = DeliveryEngine()
        prev = get_framework_event_sink()
        set_framework_event_sink(
            lambda chat, text: asyncio.run(
                engine.deliver(adapter, chat, text, kind=KIND_FRAMEWORK_EVENT)
            )
        )
        try:
            reporter = FeishuStatusReporter("zh", adapter=adapter, chat_id="oc_cc_chat")
            assert reporter.context_compressed(**_FIELDS) is True
        finally:
            set_framework_event_sink(prev)

        assert payload_box, "压缩提示没有发出去"
        assert payload_box["msg_type"] == "post", "框架事件必须 post（不得是 text 灰字）"
        assert payload_box["receive_id"] == "oc_cc_chat"
        content = payload_box["content"]
        assert '"tag": "md"' in content or '"tag":"md"' in content
        assert "上下文已压缩" in content
        assert "cmp_abc123" in content
        assert "|" not in content, "禁止 Markdown 表格"
