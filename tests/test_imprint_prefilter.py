"""刻印前置规则筛测试 · Imprint prefilter tests（中英双语 · 零 LLM 门 + LLM 筛）.

覆盖：
- 规则命中（A/B/D 类正例，中文 ≥10 + 英文 ≥10）
- 规则不命中（反例，中文 ≥10 + 英文 ≥10）
- 打分与阈值（A 直通 / B+D 过门 / B+C 不过 / E 负分 / 单类权重）
- Layer 0 硬跳过（轮数 < 2 / 纯寒暄 / 冷却窗口）
- 兜底：连续 N 次评估至少抽取 1 次（不允许永远跳过）
- 可观测：每次跳过/进入都有原因（含命中项与得分）+ 拦截数成真实指标
- 可开关/可摘除：关掉规则筛 ⇒ 回落「每次都抽」
- 闸门整合：跳过 ⇒ 不调 LLM；写入/去重行为不回归
- 阈值统一：prompt 与代码同一数值
"""

from __future__ import annotations

import tempfile

import pytest

from shepherd.memory import gate as gate_mod
from shepherd.memory.gate import GATE_SYSTEM_PROMPT, MIN_CONFIDENCE, MemoryGate
from shepherd.memory.prefilter import (
    A_RULES,
    B_RULES,
    C_RULES,
    CLASS_WEIGHTS,
    D_RULES,
    E_RULES,
    IMPRINT_RULES,
    ImprintPrefilter,
    is_pure_pleasantry,
)
from shepherd.memory_backend import ImprintBackend, MemoryRecord


# ═══════════════════════════════════════════════
# 夹具 · Fixtures
# ═══════════════════════════════════════════════


@pytest.fixture
def backend():
    """临时库（ImprintBackend 自建表）· Temp DB with schema."""
    path = tempfile.mkdtemp() + "/mem.db"
    return ImprintBackend(db_path=path)


def _turn(user: str, assistant: str = "好的 · ok") -> list[dict]:
    """一轮问答 · One user/assistant turn."""
    return [
        {"role": "user", "content": user},
        {"role": "assistant", "content": assistant},
    ]


def _bg() -> list[dict]:
    """两轮背景（让会话轮数 ≥ 2，贴近闸门真实调用形态）.

    Two background turns so the conversation has >= 2 turns, matching how the
    gate is actually called after each response.
    """
    return _turn("我有个问题") + _turn("想请你帮我看一段脚本")


def _say(text: str, session: str = "s_case") -> "object":
    """单条用户消息的评估（每个用例一个全新筛，避免兜底串味）.

    Evaluate one user message on a brand-new prefilter.
    """
    pf = ImprintPrefilter(echo=False)
    return pf.evaluate(session_id=session, messages=_bg() + _turn(text))


def _say_msgs(text: str) -> list[dict]:
    """「两句背景 + 一句正文」的消息流 · Background turns plus the message under test."""
    return _bg() + _turn(text)


def _convo(*user_texts: str) -> list[dict]:
    """纯用户轮次的会话（助手只回寒暄）· Conversation of the given user turns."""
    msgs: list[dict] = []
    for text in user_texts:
        msgs += _turn(text)
    return msgs


# ═══════════════════════════════════════════════
# 规则表：中英对等 · Rule table parity
# ═══════════════════════════════════════════════


class TestRuleTable:
    def test_every_phrase_rule_is_bilingual(self):
        """每条词表规则必须中英对等（不能只有一种语言）。"""
        phrase_rules = [r for r in IMPRINT_RULES if r.kind in ("phrase", "regex")]
        assert phrase_rules, "规则表不应为空"
        for rule in phrase_rules:
            assert rule.zh, f"{rule.label()} 缺中文模式"
            assert rule.en, f"{rule.label()} 缺英文模式"

    def test_class_weights_match_card(self):
        assert CLASS_WEIGHTS == {"A": 10, "B": 5, "C": 1, "D": 3, "E": -5}

    def test_all_five_classes_present(self):
        classes = {r.cls for r in IMPRINT_RULES}
        assert classes == {"A", "B", "C", "D", "E"}
        assert A_RULES and B_RULES and C_RULES and D_RULES and E_RULES

    @pytest.mark.parametrize(
        "text",
        ["好的", "嗯嗯", "收到", "谢谢", "ok", "got it", "thanks", "alright",
         "嗯，收到啦", "好的，谢谢", "okay, thanks"],
    )
    def test_pure_pleasantry_positive(self, text):
        assert is_pure_pleasantry(text) is True

    @pytest.mark.parametrize(
        "text",
        ["好的，明天继续推进迁移", "ok but that's wrong", "谢谢，不过路径是 /srv/app/x.py",
         "记住我喜欢深色主题"],
    )
    def test_pure_pleasantry_negative(self, text):
        """带信息的消息不得被判成纯寒暄（门宁可放过）。"""
        assert is_pure_pleasantry(text) is False


# ═══════════════════════════════════════════════
# 正例：中英各 ≥10 · Positive cases (zh ≥10, en ≥10)
# ═══════════════════════════════════════════════


ZH_POSITIVES = [
    "记住我喜欢深色主题",                 # A.memory_directive + A.preference
    "记一下，我通常在晚上工作",           # A.memory_directive
    "以后都用中文回复我",                 # A.time_extension
    "下次注意先说结论",                   # A.time_extension
    "不对，不是这样的，应该是先跑测试",   # A.correction（最高价值）
    "我说的是默认分支，不是这个",         # A.correction
    "我习惯用 vim 键位",                  # A.preference
    "我的偏好是简洁的输出",               # A.preference
    "我是后端开发",                       # A.identity
    "我们团队用飞书沟通",                 # A.identity
    "别忘了我讨厌重复造轮子",             # A.memory_directive
    "这个脚本报错了，日志在 /srv/app/logs/run.log",  # B + D
]

EN_POSITIVES = [
    "Remember that I prefer dark mode",           # A
    "Note that deploys happen on Friday",         # A
    "From now on, always answer in Chinese",      # A
    "Next time, lead with the conclusion",        # A
    "That's wrong, it should be the default branch",  # A.correction
    "That’s wrong, it should be the default branch",  # A（弯引号）
    "I meant the staging environment",            # A.correction
    "I usually work late",                        # A.preference
    "My preference is concise output",            # A.preference
    "I work on the backend team",                 # A.identity
    "We use Feishu for chat",                     # A.identity
    "Don't forget I hate reinventing the wheel",  # A.memory_directive
    "The build failed with a traceback, log at /srv/app/build.log",  # B + D
]


class TestPositive:
    @pytest.mark.parametrize("text", ZH_POSITIVES)
    def test_zh_hits(self, text):
        d = _say(text)
        assert d.passed is True, f"{text} → {d.reason}"
        assert d.layer in ("layer1", "floor")
        assert d.matched, "过门必须给出命中项"
        assert d.score >= 8 or any(m.startswith("A.") for m in d.matched)

    @pytest.mark.parametrize("text", EN_POSITIVES)
    def test_en_hits(self, text):
        d = _say(text)
        assert d.passed is True, f"{text} → {d.reason}"
        assert d.matched, "过门必须给出命中项"

    def test_zh_positive_count_at_least_ten(self):
        assert len(ZH_POSITIVES) >= 10

    def test_en_positive_count_at_least_ten(self):
        assert len(EN_POSITIVES) >= 10


# ═══════════════════════════════════════════════
# 反例：中英各 ≥10 · Negative cases (zh ≥10, en ≥10)
# ═══════════════════════════════════════════════


ZH_NEGATIVES = [
    "好的",              # 纯寒暄
    "嗯嗯",
    "收到",
    "继续",
    "谢谢",
    "可以",
    "明白了",
    "好的，谢谢",
    "谢谢啦",
    "辛苦了",
    "已完成",            # E 纯状态回报
    "搞定了",
    "我来看看",
    "这个功能挺有意思的",  # 无信号闲聊
    "先这样吧",
]

EN_NEGATIVES = [
    "ok",                # pleasantry
    "okay",
    "got it",
    "thanks",
    "continue",
    "sure",
    "yes",
    "alright",
    "noted",
    "thank you",
    "done",              # E 纯状态回报
    "completed",
    "let me check",
    "That sounds interesting",   # 无信号闲聊
    "The weather is nice today",
]


class TestNegative:
    @pytest.mark.parametrize("text", ZH_NEGATIVES)
    def test_zh_misses(self, text):
        d = _say(text)
        assert d.passed is False, f"{text} 不该过门 → {d.reason}"
        assert d.score < 8
        assert d.reason and d.reason_en, "跳过也必须记原因（双语）"

    @pytest.mark.parametrize("text", EN_NEGATIVES)
    def test_en_misses(self, text):
        d = _say(text)
        assert d.passed is False, f"{text} 不该过门 → {d.reason}"
        assert d.score < 8

    def test_zh_negative_count_at_least_ten(self):
        assert len(ZH_NEGATIVES) >= 10

    def test_en_negative_count_at_least_ten(self):
        assert len(EN_NEGATIVES) >= 10


# ═══════════════════════════════════════════════
# 打分与阈值 · Scoring & threshold
# ═══════════════════════════════════════════════


class TestScoring:
    def test_b_plus_d_reaches_threshold(self):
        """B(5) + D(3) = 8 ⇒ 恰好过门。"""
        d = _say("报错了，日志在 /srv/app/logs/run.log")
        assert d.score >= 8
        assert d.passed is True

    def test_b_plus_c_below_threshold(self):
        """B(5) + C(1) = 6 < 8 ⇒ 不过门（短会话只有一条报错）。"""
        pf = ImprintPrefilter(echo=False)
        d = pf.evaluate(
            session_id="s_bc",
            messages=[{"role": "user", "content": "报错了"}],
        )
        assert d.passed is False
        assert d.score == 6

    def test_d_plus_c_below_threshold(self):
        pf = ImprintPrefilter(echo=False)
        d = pf.evaluate(
            session_id="s_dc",
            messages=_turn("我去看看 /srv/app/config.yaml"),
        )
        assert d.passed is False

    def test_e_only_is_penalised(self):
        d = _say("已完成")
        assert d.score < 0 and d.passed is False

    def test_class_a_never_vetoed_by_negative_class(self):
        """A 类直通：负分项不得否决显式记忆指令（宁可放过，不可错杀）。"""
        d = _say("记住：这个任务已完成，我喜欢先说结论")
        assert d.passed is True
        assert any(m.startswith("A.") for m in d.matched)
        assert any(m.startswith("E.") for m in d.matched), "E 类命中应当被记录"

    def test_structural_tool_retry(self):
        """同工具同参数重试 ≥2 次 ⇒ B 类。"""
        messages = [
            {"role": "user", "content": "再试一次"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "name": "shell", "input": {"cmd": "ls"}},
                {"type": "tool_use", "name": "shell", "input": {"cmd": "ls"}},
            ]},
        ]
        d = ImprintPrefilter(echo=False).evaluate(session_id="s_retry", messages=messages)
        assert "B.tool_retry" in d.matched

    def test_structural_story_event(self):
        messages = [
            {"role": "user", "content": "这个进展记一下"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "name": "story", "input": {}},
            ]},
        ]
        d = ImprintPrefilter(echo=False).evaluate(session_id="s_story", messages=messages)
        assert "B.story_event" in d.matched

    def test_structural_story_family_names_all_recognized(self):
        """§3.4 合并后：**裸名** ``story`` 与 ``story_*`` 前缀都要认。

        合并前九个逐动词工具全带 ``story_`` 前缀，只按前缀判是够的；合并后最常用的
        主工具叫**裸名** ``story`` ⇒ 只认前缀会**安静地**漏掉「建 / 看 / 绑需求」
        这些事件（印记预过滤不再置位），而这条用例就是那份静默的守卫。
        """
        for name in ("story", "story_flow", "story_delete",
                     "story_archive", "story_approval"):
            messages = [
                {"role": "user", "content": "这个进展记一下"},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "name": name, "input": {}},
                ]},
            ]
            d = ImprintPrefilter(echo=False).evaluate(
                session_id=f"s_story_{name}", messages=messages)
            assert "B.story_event" in d.matched, f"{name} 未被识别为需求事件"
        # 反面：非需求工具**不得**置位（否则信号就成了噪音）
        messages = [
            {"role": "user", "content": "这个进展记一下"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "name": "read_file", "input": {}},
            ]},
        ]
        d = ImprintPrefilter(echo=False).evaluate(session_id="s_story_neg", messages=messages)
        assert "B.story_event" not in d.matched

    def test_structural_repeated_intent(self):
        messages = _turn("再跑一遍") + _turn("再跑一遍")
        d = ImprintPrefilter(echo=False).evaluate(session_id="s_rep", messages=messages)
        assert "B.repeated_intent" in d.matched

    def test_structural_code_block_only(self):
        d = ImprintPrefilter(echo=False).evaluate(
            session_id="s_code",
            messages=_convo("```\nprint(1)\n```"),
        )
        assert "E.code_block_only" in d.matched
        assert d.passed is False


# ═══════════════════════════════════════════════
# Layer 0 硬跳过 · Hard skips
# ═══════════════════════════════════════════════


class TestLayerZero:
    def test_single_turn_hard_skips(self):
        d = ImprintPrefilter(echo=False).evaluate(
            session_id="s_one",
            messages=[{"role": "user", "content": "随便说说"}],
        )
        assert d.passed is False
        assert d.layer == "layer0"
        assert "轮数" in d.reason or "turns" in d.reason_en

    def test_pure_pleasantry_hard_skips(self):
        d = ImprintPrefilter(echo=False).evaluate(
            session_id="s_pl", messages=_convo("好的", "谢谢"),
        )
        assert d.passed is False
        assert d.layer == "layer0"
        assert "寒暄" in d.reason

    def test_no_new_messages_hard_skips(self):
        pf = ImprintPrefilter(echo=False)
        msgs = _turn("记住我喜欢深色主题")
        first = pf.evaluate(session_id="s_same", messages=msgs)
        assert first.passed is True
        second = pf.evaluate(session_id="s_same", messages=msgs)
        assert second.passed is False
        assert second.layer == "layer0"
        assert "新消息" in second.reason

    def test_cooldown_hard_skips_until_new_signal(self):
        pf = ImprintPrefilter(echo=False, cooldown_seconds=600.0)
        msgs = _turn("记住我喜欢深色主题")
        assert pf.evaluate(session_id="s_cd", messages=msgs).passed is True
        # 紧接着来一轮无信号内容：距上次刻印过近 ⇒ 硬跳过
        msgs = msgs + _turn("这个功能挺有意思的")
        d = pf.evaluate(session_id="s_cd", messages=msgs)
        assert d.passed is False
        assert d.layer == "layer0"
        assert "上次刻印" in d.reason
        # 但带新信号的下一轮照样过门（门不封死）
        msgs = msgs + _turn("不对，应该是先跑测试")
        assert pf.evaluate(session_id="s_cd", messages=msgs).passed is True


# ═══════════════════════════════════════════════
# 兜底 · Floor（每 N 次至少抽 1 次）
# ═══════════════════════════════════════════════


class TestFloor:
    def test_every_five_evaluations_at_least_one_pass(self):
        pf = ImprintPrefilter(echo=False, floor_every=5)
        decisions = []
        for i in range(5):
            d = pf.evaluate(
                session_id=f"s_floor_{i}", messages=_turn("这个功能挺有意思的"),
            )
            decisions.append(d)
        passes = [d for d in decisions if d.passed]
        assert len(passes) == 1, "5 次评估应恰好抽 1 次"
        assert passes[0].layer == "floor"
        assert passes[0] is decisions[-1]
        assert pf.stats()["forced"] == 1

    def test_never_stuck_across_many_rounds(self):
        """跨多轮：任意连续 5 次评估里至少 1 次抽取。"""
        pf = ImprintPrefilter(echo=False, floor_every=5)
        seq = [
            pf.evaluate(session_id=f"s_many_{i}", messages=_turn("先这样吧")).passed
            for i in range(20)
        ]
        assert len(seq) == 20
        assert sum(seq) == 4, f"20 次评估应抽 4 次，实际 {sum(seq)}"
        for start in range(0, 16):
            assert any(seq[start:start + 5]), f"窗口 {start} 内一次都没抽"

    def test_floor_can_be_disabled_by_config(self):
        """floor_every=1 ⇒ 每次都抽（兜底即关闭）。"""
        pf = ImprintPrefilter(echo=False, floor_every=1)
        assert pf.evaluate(session_id="s_all", messages=_turn("先这样吧")).passed is True


# ═══════════════════════════════════════════════
# 可观测 · Observability
# ═══════════════════════════════════════════════


class TestObservability:
    def test_skip_reason_carries_hits_and_score(self):
        d = _say("我去看看 /srv/app/config.yaml")
        assert d.score > 0
        assert d.matched, "命中项必须被记录"
        assert str(d.score) in d.reason
        line = d.log_line()
        assert "跳过" in line and "Skip" in line
        assert "score=" in line and "matched=" in line

    def test_stats_report_real_skip_count(self):
        pf = ImprintPrefilter(echo=False)
        for i in range(3):
            pf.evaluate(session_id=f"s_stat_{i}", messages=_say_msgs("这个功能挺有意思的"))
        pf.evaluate(session_id="s_stat_hit", messages=_say_msgs("记住我喜欢深色主题"))
        stats = pf.stats()
        assert stats["evaluated"] == 4
        assert stats["skipped"] == 3          # 拦截数是真实指标
        assert stats["passed"] == 1
        assert stats["layers"]["layer1"] >= 1

    def test_recent_decisions_keep_full_reasons(self):
        pf = ImprintPrefilter(echo=False)
        pf.evaluate(session_id="s_rec", messages=_say_msgs("这个功能挺有意思的"))
        recent = pf.recent_decisions()
        assert len(recent) == 1
        assert recent[0]["reason"] and recent[0]["reason_en"]
        assert recent[0]["session_id"] == "s_rec"

    def test_log_line_goes_to_stderr(self, capsys):
        pf = ImprintPrefilter()  # echo=True
        pf.evaluate(session_id="s_log", messages=_say_msgs("这个功能挺有意思的"))
        err = capsys.readouterr().err
        assert "[memory:prefilter]" in err
        assert "跳过" in err


# ═══════════════════════════════════════════════
# 可开关 / 可摘除 · Toggle & removable
# ═══════════════════════════════════════════════


class TestToggle:
    def test_disabled_prefilter_always_passes(self):
        pf = ImprintPrefilter(enabled=False, echo=False)
        d = pf.evaluate(session_id="s_off", messages=_turn("先这样吧"))
        assert d.passed is True
        assert d.layer == "disabled"
        assert pf.stats()["skipped"] == 0

    def test_from_profile_config_reads_memory_prefilter(self):
        pf = ImprintPrefilter.from_profile_config(
            {"memory": {"prefilter": {"threshold": 12, "floor_every": 3}}}
        )
        assert pf.threshold == 12 and pf.floor_every == 3
        assert pf.enabled is True

    def test_from_profile_config_enabled_false(self):
        pf = ImprintPrefilter.from_profile_config(
            {"memory": {"prefilter": {"enabled": False}}}
        )
        assert pf.enabled is False

    def test_from_profile_config_defaults_when_missing(self):
        pf = ImprintPrefilter.from_profile_config({})
        assert pf.enabled is True and pf.threshold == 8

    @pytest.mark.asyncio
    async def test_gate_prefilter_enabled_false_falls_back_to_always(self, backend):
        """闸门上关掉规则筛 ⇒ 逐字回落「每次都抽」。"""
        calls = []

        async def mock_llm(messages, system=None):
            calls.append(1)
            return ""

        gate = MemoryGate(mock_llm, backend, prefilter_enabled=False)
        result = await gate.extract(
            session_id="s_fallback",
            messages=_say_msgs("先这样吧"),
            profile_id="agent-a",
            user_id="ou_a",
        )
        assert calls == [1], "关掉规则筛后必须仍然调 LLM"
        assert result.skipped is False
        assert gate.prefilter_stats()["enabled"] is False

    def test_gate_from_profile_config_disables_prefilter(self, backend):
        gate = MemoryGate.from_profile_config(
            None, backend, {"memory": {"prefilter": {"enabled": False}}}
        )
        assert gate.prefilter_enabled is False
        assert gate.from_profile_config(
            None, backend, {}
        ).prefilter_enabled is True


# ═══════════════════════════════════════════════
# 闸门整合 · Gate integration
# ═══════════════════════════════════════════════


class TestGateIntegration:
    @pytest.mark.asyncio
    async def test_skipped_session_never_calls_llm(self, backend):
        calls = []

        async def mock_llm(messages, system=None):
            calls.append(1)
            return "prefers_language | Python | preference | 0.9"

        gate = MemoryGate(mock_llm, backend, prefilter=ImprintPrefilter(echo=False))
        result = await gate.extract(
            session_id="s_skip",
            messages=_say_msgs("先这样吧"),
            profile_id="agent-a",
            user_id="ou_a",
        )
        assert result.skipped is True
        assert result.skip_reason
        assert result.stored == 0 and result.duplicates == 0
        assert calls == [], "不过门 ⇒ 一次 LLM 都不该调"
        assert gate.prefilter_stats()["skipped"] == 1

    @pytest.mark.asyncio
    async def test_passing_session_still_writes_and_dedupes(self, backend):
        """过门后：写入 / 去重行为逐字不变。"""
        async def mock_llm(messages, system=None):
            return "prefers_language | Python | preference | 0.9"

        gate = MemoryGate(mock_llm, backend, prefilter=ImprintPrefilter(echo=False))
        first = await gate.extract(
            session_id="s_write",
            messages=_say_msgs("记住我喜欢 Python"),
            profile_id="agent-a",
            user_id="ou_a",
        )
        assert first.stored == 1 and first.duplicates == 0
        assert first.skipped is False

        second = await gate.extract(
            session_id="s_write2",
            messages=_say_msgs("记住我喜欢 Python"),
            profile_id="agent-a",
            user_id="ou_a",
        )
        assert second.stored == 0 and second.duplicates == 1
        existing = await backend.retrieve("ou_a", "user", limit=5)
        assert len(existing) == 1

    @pytest.mark.asyncio
    async def test_gate_counts_real_blocked_lines(self, backend):
        """filtered = 低置信 + 格式不合法（真实反映被拦掉的条数）。"""
        async def mock_llm(messages, system=None):
            return (
                "keeps_notes | markdown | preference | 0.9\n"
                "tone | blunt | preference | 0.6\n"          # 低置信 → 拦
                "just two | parts\n"                          # 格式不合法 → 拦
                "bad_category | x | nonsense | 0.95\n"        # 类别非法 → 拦
            )

        gate = MemoryGate(mock_llm, backend, prefilter=ImprintPrefilter(echo=False))
        result = await gate.extract(
            session_id="s_blocked",
            messages=_say_msgs("记住我喜欢用 markdown 记笔记"),
            profile_id="agent-a",
            user_id="ou_a",
        )
        assert result.stored == 1
        assert result.low_confidence == 1
        assert result.malformed == 2
        assert result.filtered == 3
        assert result.candidates and len(result.candidates) == 2

    @pytest.mark.asyncio
    async def test_max_candidates_is_rate_limit_not_quality_gate(self, backend):
        """max_candidates 是**限流**：截断多余候选并如实计数（不按置信度排序）。"""
        rows = "\n".join(
            f"pred_{i} | obj_{i} | fact | 0.9" for i in range(7)
        )

        async def mock_llm(messages, system=None):
            return rows

        gate = MemoryGate(
            mock_llm, backend, max_candidates=5, prefilter=ImprintPrefilter(echo=False),
        )
        result = await gate.extract(
            session_id="s_cap",
            messages=_say_msgs("记住我一次性说了七条事实"),
            profile_id="agent-a",
            user_id="ou_a",
        )
        assert result.stored == 5
        assert result.truncated == 2, "被限流截断的条数必须可见"


# ═══════════════════════════════════════════════
# 阈值统一 · Unified thresholds
# ═══════════════════════════════════════════════


class TestUnifiedThreshold:
    def test_code_default_matches_constant(self):
        assert MIN_CONFIDENCE == 0.7
        assert gate_mod.MIN_CONFIDENCE == 0.7

    def test_prompt_and_code_share_one_number(self):
        """prompt 与代码引用**同一个**数值（不可能再漂移）。"""
        assert f"{MIN_CONFIDENCE:g}" in GATE_SYSTEM_PROMPT
        assert "低于 0.7 的不要输出" in GATE_SYSTEM_PROMPT
        assert MemoryGate(lambda *a, **k: None, None).min_confidence == MIN_CONFIDENCE

    def test_gate_has_no_legacy_half_threshold(self):
        """旧的 0.5 闸门不得回归。"""
        assert "min_confidence: float = 0.5" not in (
            gate_mod.__file__ and open(gate_mod.__file__, encoding="utf-8").read()
        )
