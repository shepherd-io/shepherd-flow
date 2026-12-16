"""模型族 prompt pack 拆分测试 — Model-family prompt pack splitting.

覆盖 #151a：
- 旧 GPT（gpt-4o）保持 ENFORCEMENT_OPENAI 4 条 + Self-Audit
- GPT-6.x（gpt-6.3-astra）走 ENFORCEMENT_OPENAI_GPT6，无 Self-Audit，无 stop-and-wait
- DeepSeek V4.1（deepseek-flash / deepseek-v4.1*）走 ENFORCEMENT_DEEPSEEK_V41，无 Self-Audit
- deepseek-chat 行为不变（通用层 + Self-Audit，无 V41 pack）
- mode=never/always/custom 与 inject_base/inject_openai 开关兼容
- 子串边界：gpt-60 不命中 GPT-6.x，deepseek-v4.10 不命中 V4.1
"""

from __future__ import annotations

import pytest

from shepherd.gateway.tool_use_enforcer import (
    ENFORCEMENT_BASE,
    ENFORCEMENT_DEEPSEEK_V41,
    ENFORCEMENT_GOOGLE,
    ENFORCEMENT_OPENAI,
    ENFORCEMENT_OPENAI_GPT6,
    ENFORCEMENT_SELF_AUDIT,
    PACK_DEEPSEEK_V41,
    PACK_OPENAI_GPT6,
    EnforcerConfig,
    EnforcementMode,
    ToolUseEnforcer,
    detect_prompt_pack,
)


def _enforcer(**kwargs) -> ToolUseEnforcer:
    return ToolUseEnforcer(EnforcerConfig(**kwargs))


# ── 旧 GPT：不回归 · Legacy GPT unchanged ──────────────────────────────────

class TestLegacyGpt:
    def test_gpt4o_keeps_old_openai_pack_and_self_audit(self):
        text = _enforcer().build_injection("gpt-4o")
        assert ENFORCEMENT_OPENAI in text
        assert ENFORCEMENT_OPENAI_GPT6 not in text
        assert ENFORCEMENT_SELF_AUDIT in text
        for marker in ("模式 1", "模式 2", "模式 3", "模式 4"):
            assert marker in text

    def test_old_gpt_family_and_pack(self):
        e = _enforcer()
        assert e._detect_family("gpt-4o") == "openai"
        assert detect_prompt_pack("gpt-4o") is None


# ── GPT-6.x pack ───────────────────────────────────────────────────────────

class TestGpt6Pack:
    def test_gpt_6_3_astra_uses_gpt6_pack(self):
        text = _enforcer().build_injection("gpt-6.3-astra")
        assert ENFORCEMENT_OPENAI_GPT6 in text
        assert ENFORCEMENT_OPENAI not in text
        assert ENFORCEMENT_DEEPSEEK_V41 not in text

    def test_gpt6_has_no_self_audit(self):
        text = _enforcer().build_injection("gpt-6.3-astra")
        assert "Self-Audit Protocol" not in text
        assert ENFORCEMENT_SELF_AUDIT not in text

    def test_gpt6_pack_has_done_decision_blocker_keywords(self):
        for kw in ("完成定义", "Decision Boundaries", "blocker", "阻塞", "部分完成"):
            assert kw in ENFORCEMENT_OPENAI_GPT6

    @pytest.mark.parametrize(
        "phrase",
        ["stop and wait", "停止并等待", "停下等", "等待用户指示", "等待用户"],
    )
    def test_gpt6_injection_has_no_stop_and_wait_wording(self, phrase):
        text = _enforcer().build_injection("gpt-6.3-astra")
        assert phrase.lower() not in text.lower()

    def test_gpt6_pack_has_no_blanket_style_rules(self):
        for phrase in ("保持简洁", "be concise", "structured output", "输出结构化"):
            assert phrase.lower() not in ENFORCEMENT_OPENAI_GPT6.lower()

    def test_gpt6_pack_keeps_anti_hallucination_floor(self):
        assert "不虚构验证" in ENFORCEMENT_OPENAI_GPT6
        assert "没有调用工具" in ENFORCEMENT_OPENAI_GPT6
        assert "不得声称完成" in ENFORCEMENT_OPENAI_GPT6

    def test_gpt6_family_unchanged(self):
        e = _enforcer()
        assert e._detect_family("gpt-6.3-astra") == "openai"
        assert detect_prompt_pack("gpt-6.3-astra") == PACK_OPENAI_GPT6


# ── DeepSeek V4.1 pack ─────────────────────────────────────────────────────

class TestDeepSeekV41Pack:
    @pytest.mark.parametrize(
        "model",
        ["deepseek-flash", "deepseek-v4.1", "deepseek-v4.1-pro", "openai/deepseek-flash"],
    )
    def test_v41_models_use_v41_pack(self, model):
        text = _enforcer().build_injection(model)
        assert ENFORCEMENT_DEEPSEEK_V41 in text
        assert "Self-Audit Protocol" not in text
        assert ENFORCEMENT_OPENAI not in text

    def test_v41_pack_covers_issue_guidance(self):
        for kw in ("先想清楚再动手", "调用前确认参数", "真实输出", "部分完成"):
            assert kw in ENFORCEMENT_DEEPSEEK_V41
        assert "Self-Audit" not in ENFORCEMENT_DEEPSEEK_V41
        assert "自我审查" not in ENFORCEMENT_DEEPSEEK_V41

    def test_v41_pack_does_not_claim_thinking_toggle(self):
        text = ENFORCEMENT_DEEPSEEK_V41.lower()
        for phrase in ("关闭 thinking", "关闭thinking", "turn off thinking", "disable thinking"):
            assert phrase not in text

    def test_deepseek_chat_keeps_generic_behavior(self):
        text = _enforcer().build_injection("deepseek-chat")
        assert ENFORCEMENT_BASE in text
        assert ENFORCEMENT_SELF_AUDIT in text
        assert ENFORCEMENT_DEEPSEEK_V41 not in text
        assert detect_prompt_pack("deepseek-chat") is None

    def test_deepseek_v41_family_unchanged(self):
        e = _enforcer()
        assert e._detect_family("deepseek-flash") == "deepseek"
        assert e._detect_family("deepseek-v4.1") == "deepseek"
        assert detect_prompt_pack("deepseek-flash") == PACK_DEEPSEEK_V41


# ── 子串边界 · Substring boundaries ────────────────────────────────────────

class TestPackBoundaries:
    @pytest.mark.parametrize(
        "model",
        ["gpt-60", "gpt-60-mini", "agpt-6", "x-gpt-60", "gpt-61"],
    )
    def test_gpt6_prefix_does_not_match_longer_numbers(self, model):
        assert detect_prompt_pack(model) != PACK_OPENAI_GPT6

    @pytest.mark.parametrize(
        "model", ["deepseek-v4.10", "deepseek-v4.11", "deepseek-flashlight", "notdeepseek-flash"]
    )
    def test_v41_does_not_match_lookalikes(self, model):
        assert detect_prompt_pack(model) != PACK_DEEPSEEK_V41

    @pytest.mark.parametrize("model", ["gpt-6", "gpt-6.3-astra", "openai/gpt-6-mini"])
    def test_gpt6_valid_names(self, model):
        assert detect_prompt_pack(model) == PACK_OPENAI_GPT6

    @pytest.mark.parametrize("model", ["deepseek-v4.1", "deepseek-v4.1-flash", "deepseek-flash"])
    def test_v41_valid_names(self, model):
        assert detect_prompt_pack(model) == PACK_DEEPSEEK_V41

    def test_unrelated_models_not_misassigned(self):
        assert detect_prompt_pack("claude-sonnet-4") is None
        assert detect_prompt_pack("gemini-2.5-pro") is None
        assert detect_prompt_pack("qwen3-max") is None
        assert detect_prompt_pack("") is None
        # gpt-60 仍归 openai family，但拿旧 pack，不会被误当 GPT6
        text = _enforcer().build_injection("gpt-60")
        assert ENFORCEMENT_OPENAI in text
        assert ENFORCEMENT_OPENAI_GPT6 not in text


# ── 模式与开关兼容 · Mode & toggle compatibility ───────────────────────────

class TestModeAndToggles:
    def test_mode_never_injects_nothing(self):
        e = _enforcer(mode=EnforcementMode.NEVER)
        for model in ("gpt-6.3-astra", "deepseek-flash", "gpt-4o", "gemini-2.5-pro"):
            assert e.build_injection(model) == ""

    def test_mode_always_injects_gpt6_for_unknown_family(self):
        e = _enforcer(mode=EnforcementMode.ALWAYS)
        text = e.build_injection("mystery-model")
        assert ENFORCEMENT_BASE in text
        assert ENFORCEMENT_SELF_AUDIT in text

    def test_mode_custom_selects_gpt6_pack(self):
        e = _enforcer(mode=EnforcementMode.CUSTOM, custom_models=["gpt"])
        text = e.build_injection("gpt-6.3-astra")
        assert ENFORCEMENT_OPENAI_GPT6 in text
        assert "Self-Audit" not in text
        assert e.build_injection("deepseek-flash") == ""

    def test_from_profile_config_list_is_custom(self):
        cfg = {"agent": {"tool_use_enforcement": ["gpt", "deepseek"]}}
        e = ToolUseEnforcer.from_profile_config(cfg)
        assert e.config.mode == EnforcementMode.CUSTOM
        assert ENFORCEMENT_OPENAI_GPT6 in e.build_injection("gpt-6.3-astra")
        assert ENFORCEMENT_DEEPSEEK_V41 in e.build_injection("deepseek-flash")

    def test_inject_base_false_keeps_model_layer(self):
        e = _enforcer(inject_base=False)
        gpt6 = e.build_injection("gpt-6.3-astra")
        assert ENFORCEMENT_BASE not in gpt6
        assert ENFORCEMENT_SELF_AUDIT not in gpt6
        assert ENFORCEMENT_OPENAI_GPT6 in gpt6
        v41 = e.build_injection("deepseek-flash")
        assert ENFORCEMENT_BASE not in v41
        assert ENFORCEMENT_DEEPSEEK_V41 in v41
        old = e.build_injection("gpt-4o")
        assert ENFORCEMENT_OPENAI in old
        assert ENFORCEMENT_SELF_AUDIT not in old

    def test_inject_openai_false_blocks_gpt6_layer(self):
        e = _enforcer(inject_openai=False)
        text = e.build_injection("gpt-6.3-astra")
        assert ENFORCEMENT_OPENAI_GPT6 not in text
        assert ENFORCEMENT_OPENAI not in text
        assert ENFORCEMENT_BASE in text
        # 推理族不追加 self-audit（与 inject_openai 无关）
        assert ENFORCEMENT_SELF_AUDIT not in text
        old = e.build_injection("gpt-4o")
        assert ENFORCEMENT_OPENAI not in old
        assert ENFORCEMENT_SELF_AUDIT in old

    def test_inject_google_false_blocks_google_layer(self):
        e = _enforcer(inject_google=False)
        text = e.build_injection("gemini-2.5-pro")
        assert ENFORCEMENT_GOOGLE not in text
        assert ENFORCEMENT_BASE in text
        assert ENFORCEMENT_SELF_AUDIT in text

    def test_google_keeps_self_audit(self):
        text = _enforcer().build_injection("gemini-2.5-pro")
        assert ENFORCEMENT_GOOGLE in text
        assert ENFORCEMENT_SELF_AUDIT in text

    def test_anthropic_not_injected_in_auto(self):
        assert _enforcer().build_injection("claude-opus-4") == ""
