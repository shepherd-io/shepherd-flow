"""专名遮蔽 · Proper-noun masking（R1 回归）— 流程误命中修复。

背景（看板卡「流程误命中修复」，事故 2026-09-18）：
    原 pattern 用**无界** ``.*`` —— 只要同一句里「新建/创建」与「智能体」共存就命中。
    团队高频专名「牧羊人智能体框架」内部正好含「智能体」⇒
    「新建一个我们牧羊人智能体框架的**项目**」被判成「新建**智能体**」，
    框架当场建 Story + 按 create-agent-flow 建 6 个阶段 + 抢走会话焦点。

修法（两道**结构**规则，不用距离数字 —— 「新**建**」到「智**能体**」相隔 7 字，
``.{0,6}`` 这类数字方案根本挡不住本句）：
    ① **专名整体遮蔽**（本文件主测）：扫描前把技能目录 sibling 文件
       ``proper-nouns.txt`` 里的专名替换成**等长**占位符，再跑 pattern。
    ② **短语边界**（frontmatter 侧）：``.*`` → 不跨分句/标点
       ``[^，。！？、；：,.!?;:（）\\n]{0,16}``。

验收（阴性/阳性成对）：
    - 阴性：本句 ⇒ **零命中**（不再建 Story / 不建 Phase / 不抢焦点）
    - 阳性：正常「新建一个智能体」⇒ **仍然命中**
"""

from __future__ import annotations

from pathlib import Path

from shepherd.gateway.flow_enforcer import (
    Action,
    FlowEnforcer,
    mask_proper_nouns,
)
from shepherd.paths import get_skills_dir
from shepherd.skills import flow_scanner

# 事故原句（阴性回归用例 —— 卡片验收第 2 条点名的那一句）
ACCIDENT_TEXT = "新建一个我们牧羊人智能体框架的项目"
# 阳性对照（正常造 agent 的请求，修完仍须命中）
POSITIVE_TEXT = "新建一个智能体"


def _run_flows(text: str) -> list[str]:
    """返回文本命中的所有 RUN_FLOW 目标（按规则定义顺序）。"""
    enforcer = FlowEnforcer()
    return [fm.rule.target for fm in enforcer.scan(text) if fm.rule.action == Action.RUN_FLOW]


def _auto_story_flows(text: str) -> list[str]:
    """命中的**流程型** RUN_FLOW（auto_story，即会当场建 Story 的那一类）。"""
    enforcer = FlowEnforcer()
    return [
        fm.rule.target
        for fm in enforcer.scan(text)
        if fm.rule.action == Action.RUN_FLOW and fm.rule.target in enforcer.auto_story_flows
    ]


def _skill_dir() -> Path:
    """create-agent-flow 技能目录（proper-nouns.txt 的所在地）。"""
    return Path(get_skills_dir()) / "create-agent-flow"


# ── ① 事故原句零命中 · Accident sentence: zero hits ────────────────────────

class TestAccidentSentenceZeroHit:
    def test_sentence_yields_no_run_flow(self):
        """🔴 验收第 2 条：本句 ⇒ 零命中。

        修法前：`新建.*(?:智能体|…)` 命中 create-agent-flow（唯一命中 ⇒ 建 Story
        + 6 个 Phase + 抢焦点）。修法后：专名被整体遮蔽 + 短语边界收紧 ⇒ 无 RUN_FLOW。
        """
        assert _run_flows(ACCIDENT_TEXT) == []

    def test_sentence_yields_no_auto_story_flow(self):
        """同一句不会命中任何**流程型** Flow ⇒ 机制层不会建 Story。"""
        assert _auto_story_flows(ACCIDENT_TEXT) == []

    def test_create_variant_also_zero(self):
        """「创建」动词的同一句式同样零命中（`:16` 与 `:17` 是成对的，只修一条 = 没修）。"""
        assert _run_flows("创建一个我们牧羊人智能体框架的项目") == []

    def test_bare_framework_object_zero(self):
        """裸专名作宾语：「新建一个智能体框架」⇒ 零命中（专名内部无触发词）。"""
        assert _run_flows("新建一个智能体框架") == []

    def test_english_framework_variant_zero(self):
        """英文专名同样遮蔽（`agent framework` / `agent 框架`）。"""
        assert _run_flows("new project for our agent framework") == []


# ── ② 阳性对照：正常请求仍命中 · Positive control ─────────────────────────

class TestPositiveControl:
    def test_bare_agent_request_still_hits(self):
        """✅ 不回归：正常「新建一个智能体」仍然命中 create-agent-flow。"""
        assert "create-agent-flow" in _run_flows(POSITIVE_TEXT)

    def test_create_agent_request_still_hits(self):
        assert "create-agent-flow" in _run_flows("帮我创建一个智能体")

    def test_need_new_profile_still_hits(self):
        assert "create-agent-flow" in _run_flows("需要一个新的 profile")

    def test_english_request_still_hits(self):
        assert "create-agent-flow" in _run_flows("create a new agent")

    def test_hit_span_uses_original_text(self):
        """命中区间是**原文坐标**（遮蔽是等长替换，两个坐标系一一对应）。

        ``matched_text`` 必须是原文切片（专名可读），不是占位符文本。
        """
        enforcer = FlowEnforcer()
        hits = [fm for fm in enforcer.scan("帮我新建一个智能体并上线")
                if fm.rule.target == "create-agent-flow"]
        assert hits, "预期命中 create-agent-flow"
        fm = hits[0]
        start, end = fm.span
        assert "新建一个智能体" in fm.matched_text
        assert "\ufffd" not in fm.matched_text          # 占位符不得外泄
        assert fm.rule is not None


# ── ③ 遮蔽发生时的标记 · Masking flag ─────────────────────────────────────

class TestMaskingFlag:
    def test_flag_false_without_proper_noun(self):
        enforcer = FlowEnforcer()
        hits = [fm for fm in enforcer.scan(POSITIVE_TEXT)
                if fm.rule.target == "create-agent-flow"]
        assert hits and hits[0].proper_noun_masked is False

    def test_flag_true_when_masking_was_involved(self):
        """消息里出现团队专名 ⇒ 标记为真（确认闸门据此降级为「裸容器 + 反问」）。"""
        enforcer = FlowEnforcer()
        hits = [fm for fm in enforcer.scan("create a new agent for the agent framework")
                if fm.rule.target == "create-agent-flow"]
        assert hits, "英文专名 + 明确请求仍应命中（只是不直通全套）"
        assert hits[0].proper_noun_masked is True


# ── ④ mask_proper_nouns 单元 · Unit ───────────────────────────────────────

class TestMaskProperNouns:
    def test_masks_with_equal_length_placeholder(self):
        masked, hit = mask_proper_nouns("新建一个我们牧羊人智能体框架的项目", ["牧羊人智能体框架"])
        assert hit is True
        assert len(masked) == len("新建一个我们牧羊人智能体框架的项目")   # 等长 ⇒ 坐标可映射
        assert "智能体" not in masked
        assert masked.startswith("新建一个我们")
        assert masked.endswith("的项目")

    def test_longest_term_wins(self):
        """长专名优先（短词先替换会切断长词的遮蔽范围）。"""
        text = "牧羊人智能体框架"
        masked, hit = mask_proper_nouns(text, ["智能体框架", "牧羊人智能体框架"])
        assert hit is True
        assert masked == "\ufffd" * len(text)

    def test_no_terms_leaves_text_untouched(self):
        text = "新建一个智能体"
        masked, hit = mask_proper_nouns(text, [])
        assert (masked, hit) == (text, False)

    def test_no_match_leaves_text_untouched(self):
        text = "新建一个智能体"
        masked, hit = mask_proper_nouns(text, ["牧羊人智能体框架"])
        assert (masked, hit) == (text, False)

    def test_blank_and_empty_inputs(self):
        assert mask_proper_nouns("", ["牧羊人智能体框架"]) == ("", False)
        assert mask_proper_nouns("牧羊人智能体框架", [""]) == ("牧羊人智能体框架", False)
        assert mask_proper_nouns("牧羊人智能体框架", ["   "]) == ("牧羊人智能体框架", False)


# ── ⑤ 词表文件与其装配 · Word list & wiring ──────────────────────────────

class TestProperNounListWiring:
    def test_wordlist_file_exists_next_to_skill(self):
        """词表与 SKILL.md **同目录**（可维护、非硬编码进正则）。"""
        path = _skill_dir() / flow_scanner.PROPER_NOUN_FILE
        assert path.is_file(), f"缺少词表文件：{path}"

    def test_load_skips_comments_and_blanks(self):
        terms = flow_scanner.load_proper_nouns(_skill_dir())
        assert "牧羊人智能体框架" in terms
        assert all(not t.startswith("#") for t in terms)
        assert all(t.strip() == t and t for t in terms)

    def test_load_sorted_longest_first(self):
        terms = flow_scanner.load_proper_nouns(_skill_dir())
        assert terms == sorted(terms, key=len, reverse=True)

    def test_load_missing_dir_is_empty(self, tmp_path):
        """目录里没有词表 ⇒ 空表（fail-open 回引入本机制前的行为）。"""
        assert flow_scanner.load_proper_nouns(tmp_path) == []

    def test_scanner_attaches_terms_to_rules(self):
        """扫描器把同目录词表编译进规则（否则遮蔽无从生效）。"""
        report = flow_scanner.FlowScanner(
            skill_dirs=[get_skills_dir()]
        ).scan()
        rules = [r for r in report.rules if r.skill == "create-agent-flow"]
        assert rules
        assert "牧羊人智能体框架" in rules[0].mask_terms

    def test_enforcer_rule_carries_terms(self):
        rules = [r for r in FlowEnforcer().rules if r.target == "create-agent-flow"]
        assert rules and "牧羊人智能体框架" in rules[0].mask_terms
