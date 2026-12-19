"""技能候选队列（刻印出口 B）· Skill candidate queue — 单测.

边界（用户裁定）：

1. 🔴 出口 B 失败**绝不影响**出口 A ⇒ 本模块公开入口**绝不抛**
2. 🔴 **候选 ≠ 技能** ⇒ 只入队，不建技能、不写文件
3. 🔴 **聚合提炼留在复盘** ⇒ 跨 ≥N 次**独立会话**才算模式（队列如实记账）

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import asyncio
import ast
import logging
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from shepherd.config_loader import DEFAULT_CONFIG  # noqa: E402
from shepherd.learning.skill_candidates import (  # noqa: E402
    DEFAULT_MAX_CANDIDATES,
    DEFAULT_MIN_CONFIDENCE,
    DEFAULT_MIN_SESSIONS,
    SkillCandidateDraft,
    SkillCandidateQueue,
    SkillPatternExtractor,
    _normalize_pattern,
    session_digest,
)

IMPRINT_BLOCK = DEFAULT_CONFIG["memory"]["imprint"]
MSGS = [
    {"role": "user", "content": "改完代码先跑测试再提交"},
    {"role": "assistant", "content": "好，我跑一遍"},
]


def _llm_returning(*payloads: str, record: list | None = None):
    """假 LLM：按调用次序返回（可记下收到的 prompt）."""

    async def _fake(messages, system=None, tools=None):
        if record is not None:
            record.append({"messages": messages, "system": system})
        text = payloads[min(len(record or []) - 1, len(payloads) - 1)] if payloads else ""
        return text

    return _fake


def _queue(tmp_path, *payloads: str, **kw) -> SkillCandidateQueue:
    return SkillCandidateQueue(
        tmp_path / "mem.db", llm_callable=_llm_returning(*payloads), **kw
    )


# ══════════════════════════════════════════════════════════════════════
# 默认值单一真源
# ══════════════════════════════════════════════════════════════════════


class TestDefaults:

    def test_defaults_come_from_the_single_source(self):
        """三个默认值**只写在** ``DEFAULT_CONFIG['memory']['imprint']``."""
        assert DEFAULT_MIN_SESSIONS == IMPRINT_BLOCK["min_sessions"]
        assert DEFAULT_MIN_CONFIDENCE == IMPRINT_BLOCK["min_confidence"]
        assert DEFAULT_MAX_CANDIDATES == IMPRINT_BLOCK["max_candidates"]

    def test_no_literal_thresholds_in_the_module(self):
        """治「两处各自漂移」：模块里不再出现手抄的阈值数字."""
        src = Path(
            Path(__file__).resolve().parents[1]
            / "src" / "shepherd" / "learning" / "skill_candidates.py"
        ).read_text(encoding="utf-8")
        for literal in ("= 3 ", "= 0.6", "= 3\n"):
            assert literal not in src, f"模块里又手抄了一份默认值：{literal!r}"


# ══════════════════════════════════════════════════════════════════════
# 模式识别 · 解析
# ══════════════════════════════════════════════════════════════════════


class TestPatternParsing:

    def test_parses_line_format(self):
        drafts = SkillPatternExtractor._parse_response(
            "verify-before-commit | 提交前先验证 | 改完代码要提交时 | 0.9\n"
            "\n"
            "batch-test | 分批跑测试 | 全量太重时 | 0.75"
        )
        assert [d.pattern for d in drafts] == ["verify-before-commit", "batch-test"]
        assert drafts[0].title == "提交前先验证"
        assert drafts[0].confidence == 0.9

    def test_empty_markers_mean_no_candidate(self):
        for text in ("无", "none", "None", "-", "", "   "):
            assert SkillPatternExtractor._parse_response(text) == []

    def test_malformed_and_out_of_range_lines_are_dropped(self):
        drafts = SkillPatternExtractor._parse_response(
            "只有三段 | 缺置信度\n"
            "置信度不是数字 | t | g | high\n"
            "越界 | t | g | 1.4\n"
            "正常 | t | g | 0.7\n"
            " | t | g | 0.7\n"
        )
        assert [d.pattern for d in drafts] == ["正常"]

    def test_same_pattern_appears_once(self):
        drafts = SkillPatternExtractor._parse_response(
            "same-one | a | b | 0.8\n"
            "Same_One | a2 | b2 | 0.7\n"     # 归一化后同一条
        )
        assert [d.pattern for d in drafts] == ["same-one"]

    def test_normalize_makes_fingerprints_comparable(self):
        """同一套做法换个人写 / 多点空格大小写不同 ⇒ 仍算**同一条**."""
        variants = ["Verify-Before-Commit", "verify_before_commit", " verify  before commit "]
        assert len({_normalize_pattern(v) for v in variants}) == 1
        assert _normalize_pattern("") == ""

    def test_too_short_conversation_does_not_call_the_llm(self):
        seen: list = []
        ex = SkillPatternExtractor(_llm_returning("x | y | z | 0.9", record=seen))
        assert asyncio.run(ex.extract([{"role": "user", "content": "嗨"}])) == []
        assert seen == [], "单条消息不值得调 LLM（与闸门同口径）"

    def test_confidence_and_cap_are_applied(self):
        ex = SkillPatternExtractor(
            _llm_returning(
                "low | t | g | 0.3\n"
                "a | t | g | 0.9\n"
                "b | t | g | 0.9\n"
                "c | t | g | 0.9\n"
            ),
            min_confidence=0.6,
            max_candidates=2,
        )
        drafts = asyncio.run(ex.extract(MSGS))
        assert [d.pattern for d in drafts] == ["a", "b"], "低置信 / 超上限都该拦下"

    def test_llm_failure_yields_no_candidates_and_never_raises(self, caplog):
        async def boom(messages, system=None, tools=None):
            raise RuntimeError("模型挂了")

        ex = SkillPatternExtractor(boom)
        with caplog.at_level(logging.WARNING):
            assert asyncio.run(ex.extract(MSGS)) == []
        assert "LLM 调用失败" in caplog.text

    def test_reuses_the_gate_dialogue_format(self):
        """⚠️ 两个出口读**同一份**对话格式（单一真源 = 闸门的 ``_format_dialogue``）."""
        from shepherd.memory.gate import MemoryGate

        seen: list = []
        ex = SkillPatternExtractor(_llm_returning("a | t | g | 0.9", record=seen))
        asyncio.run(ex.extract(MSGS))
        expected = MemoryGate._format_dialogue(
            [m for m in MSGS if m.get("role") in ("user", "assistant")]
        )
        assert expected in seen[0]["messages"][0]["content"]


# ══════════════════════════════════════════════════════════════════════
# 候选队列 · 记账
# ══════════════════════════════════════════════════════════════════════


class TestQueueAccounting:

    def test_first_sighting_queues_one_row(self, tmp_path):
        q = _queue(tmp_path, "a-pattern | 标题 | 触发场景 | 0.9")
        added = asyncio.run(
            q.record_from_session(MSGS, session_id="s1", profile_id="p1", user_id="u1")
        )
        assert added == 1
        rows = q.pending(profile_id="p1")
        assert len(rows) == 1
        assert (rows[0].pattern, rows[0].title, rows[0].session_count) == ("a-pattern", "标题", 1)
        assert rows[0].status == "pending"

    def test_same_session_does_not_inflate_the_count(self, tmp_path):
        """同一会话重复刻印 ⇒ 计数**不涨**（独立会话才计数，否则门槛形同虚设）."""
        q = _queue(tmp_path, "a-pattern | t | g | 0.9")
        for _ in range(3):
            asyncio.run(
                q.record_from_session(MSGS, session_id="s1", profile_id="p1", user_id="u1")
            )
        assert q.pending(profile_id="p1")[0].session_count == 1

    def test_independent_sessions_accumulate(self, tmp_path):
        q = _queue(tmp_path, "a-pattern | t | g | 0.9")
        for sid in ("s1", "s2", "s3"):
            asyncio.run(
                q.record_from_session(MSGS, session_id=sid, profile_id="p1", user_id="u1")
            )
        row = q.pending(profile_id="p1")[0]
        assert row.session_count == 3
        assert len(set(row.session_digests)) == 3
        assert row.is_eligible(3) and row.is_eligible()

    def test_threshold_is_configurable_not_hardcoded(self, tmp_path):
        q = _queue(tmp_path, "a-pattern | t | g | 0.9", min_sessions=2)
        for sid in ("s1", "s2"):
            asyncio.run(
                q.record_from_session(MSGS, session_id=sid, profile_id="p1", user_id="u1")
            )
        assert q.stats(profile_id="p1") == {"pending": 1, "eligible": 1, "min_sessions": 2}
        assert q.aggregate(profile_id="p1")[0].session_count == 2
        assert q.aggregate(min_sessions=3, profile_id="p1") == [], "取用时也可换门槛"

    def test_single_session_stays_below_the_pattern_threshold(self, tmp_path):
        """铁律：**单次会话里的一时做法不算模式**（聚合提炼留在复盘）."""
        q = _queue(tmp_path, "one-off | t | g | 0.9")
        asyncio.run(
            q.record_from_session(MSGS, session_id="s1", profile_id="p1", user_id="u1")
        )
        assert q.aggregate(profile_id="p1") == []
        assert [r.pattern for r in q.pending(profile_id="p1")] == ["one-off"]

    def test_keeps_the_higher_confidence(self, tmp_path):
        q = _queue(tmp_path)
        q.record([SkillCandidateDraft("p", "t", "g", 0.9)], digest=session_digest("s1"),
                 profile_id="p1")
        q.record([SkillCandidateDraft("p", "t", "g", 0.5)], digest=session_digest("s2"),
                 profile_id="p1")
        row = q.pending(profile_id="p1")[0]
        assert row.confidence == 0.9 and row.session_count == 2

    def test_scoped_per_profile_and_user(self, tmp_path):
        """同一 pattern 在不同 profile / 用户下**各记一条**（不跨身份合并）."""
        q = _queue(tmp_path)
        draft = [SkillCandidateDraft("p", "t", "g", 0.9)]
        assert q.record(draft, digest=session_digest("s1"), profile_id="p1", user_id="u1") == 1
        assert q.record(draft, digest=session_digest("s1"), profile_id="p2", user_id="u1") == 1
        assert q.record(draft, digest=session_digest("s1"), profile_id="p1", user_id="u2") == 1
        # 读路径按 profile 限域：p1 两条（u1/u2），p2 一条；不传 profile 不返回全员聚合
        assert len(q.pending(profile_id="p1")) == 2
        assert len(q.pending(profile_id="p2")) == 1
        assert q.pending() == []

    def test_mark_status_promotes_out_of_pending(self, tmp_path):
        q = _queue(tmp_path, "a-pattern | t | g | 0.9")
        asyncio.run(
            q.record_from_session(MSGS, session_id="s1", profile_id="p1", user_id="u1")
        )
        assert q.mark_status("A_Pattern", "promoted", profile_id="p1", user_id="u1") == 1
        assert q.pending(profile_id="p1") == []
        assert q.stats(profile_id="p1")["pending"] == 0

    def test_session_digest_is_a_fingerprint_not_an_id(self):
        """红线纪律：队列里**不存**真实会话 id（只留不可反查的指纹）."""
        sid = "oc_REAL_LOOKING_SESSION_ID"
        digest = session_digest(sid, "p1")
        assert sid not in digest and len(digest) == 16
        assert digest == session_digest(sid, "p1")
        assert digest != session_digest(sid, "p2"), "跨 profile 不该撞车"


# ══════════════════════════════════════════════════════════════════════
# 失败隔离 · 候选 ≠ 技能
# ══════════════════════════════════════════════════════════════════════


class TestFailureIsolation:

    def test_llm_failure_returns_zero_and_never_raises(self, tmp_path, caplog):
        async def boom(messages, system=None, tools=None):
            raise RuntimeError("出口 B 挂了")

        q = SkillCandidateQueue(tmp_path / "mem.db", llm_callable=boom)
        with caplog.at_level(logging.WARNING):
            added = asyncio.run(
                q.record_from_session(MSGS, session_id="s1", profile_id="p1", user_id="u1")
            )
        assert added == 0
        assert "LLM 调用失败" in caplog.text, "失败必须留痕（不静默咽下去）"

    def test_broken_db_is_swallowed(self, tmp_path, caplog):
        """存储层炸了也只能返回 0 —— 绝不把异常抛回刻印路径."""
        blocked = tmp_path / "not-a-db"
        blocked.mkdir()
        q = SkillCandidateQueue(blocked, llm_callable=_llm_returning("a | t | g | 0.9"))
        with caplog.at_level(logging.WARNING):
            assert asyncio.run(
                q.record_from_session(MSGS, session_id="s1", profile_id="p1", user_id="u1")
            ) == 0
        assert "出口 B 失败" in caplog.text

    def test_disabled_queue_does_nothing(self, tmp_path):
        q = _queue(tmp_path, "a | t | g | 0.9", enabled=False)
        assert asyncio.run(
            q.record_from_session(MSGS, session_id="s1", profile_id="p1", user_id="u1")
        ) == 0

    def test_no_extractor_means_no_work(self, tmp_path):
        q = SkillCandidateQueue(tmp_path / "mem.db")
        assert asyncio.run(
            q.record_from_session(MSGS, session_id="s1", profile_id="p1", user_id="u1")
        ) == 0

    def test_own_table_and_own_connection(self, tmp_path):
        """独立落库：自建表、自开连接 —— 不与记忆后端共用（存储层的失败隔离）."""
        q = _queue(tmp_path, "a | t | g | 0.9")
        asyncio.run(
            q.record_from_session(MSGS, session_id="s1", profile_id="p1", user_id="u1")
        )
        conn = sqlite3.connect(tmp_path / "mem.db")
        try:
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            assert "skill_candidates" in tables
            assert "memories" not in tables, "候选队列不该动记忆的表"
        finally:
            conn.close()

    def test_queue_never_touches_the_skill_generator(self):
        """候选 ≠ 技能：模块**不引用**生成器（生成仍走既有生成 + 审批路径）."""
        src = Path(
            Path(__file__).resolve().parents[1]
            / "src" / "shepherd" / "learning" / "skill_candidates.py"
        ).read_text(encoding="utf-8")
        tree = ast.parse(src)
        called = {
            n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
        } | {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        assert "SkillAutoCreator" not in called
        assert "generate_skill" not in called
