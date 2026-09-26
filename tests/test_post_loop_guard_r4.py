"""R4-Dedup 护栏测试 · R4-Dedup guardrail tests.

设计归属 · Design: docs/design/coding-flow.md §六「查重护栏」/ §八关键决策 ——
查重复核归**审查阶段**（code-review-flow 的独立角色复核），**不是**产出守卫对当前
这轮回复的当场拦截。
复盘 · Postmortem: docs/postmortem/2026-09-26-postloop-guard-false-positive.md
（P0-A 归位：移出产出守卫；P1：判定落审计 + 原文截断副本）

覆盖 · Coverage:
  - 负样本（必须**不触发**）：
    · Markdown 表格列头「创建」「创建者」的纯只读汇报
    · 「已完成」出现在流程 / 状态描述中（「Phase 4 已完成」）
    · 复述 / 整理**更早轮次已完成**的工作（本轮零工具调用）
    · 计划 / 询问 / 需求转述、名词化用法、纯修改 / 修复 / 改文案
  - 正样本（**仍判违规**）：真正的「声称新增且本轮未查重」→ 判定产出，
    但**不再拦截** —— 不 RETRY、不追加、不改写已生成的回复
    （P0-A 过渡形态：降级为记录）
  - 判定落审计：``tool_call_audit`` 有行，且带违规原文的截断副本
"""

from __future__ import annotations

import sqlite3

from shepherd.gateway.flow_manifest import FlowManifest, ToolCallRequirement
from shepherd.gateway.post_loop_guard import (
    R4_SEVERITY,
    AuditLogger,
    GuardDecision,
    PostLoopGuard,
    ViolationSeverity,
    _claims_new_code,
    _strip_non_claim_regions,
)
from shepherd.tools.registry import ToolCallRecord


def _coding_manifest() -> FlowManifest:
    """coding-flow 的 manifest（含两个必需工具调用）。"""
    return FlowManifest(
        flow_name="coding-flow",
        required_tool_calls=[
            ToolCallRequirement(
                tool_name="write_file", step_id=1, checkpoint="CONTEXT.md 已写入"
            ),
            ToolCallRequirement(
                tool_name="todo", step_id=3, checkpoint="todo 列表非空"
            ),
        ],
    )


def _non_coding_manifest() -> FlowManifest:
    """非 coding-flow 的 manifest（对照：不应触发 R4）。"""
    return FlowManifest(
        flow_name="bug-fix-flow",
        required_tool_calls=[
            ToolCallRequirement(tool_name="write_file", step_id=4),
        ],
    )


def _trail_without_search() -> list[ToolCallRecord]:
    """一轮「完成了写文件+todo 但没搜代码」的审计轨迹。"""
    return [
        ToolCallRecord(
            tool_name="write_file", success=True, result="ok", input={"path": "ctx.md"}
        ),
        ToolCallRecord(
            tool_name="todo", success=True, result="[t1] done", input={}
        ),
    ]


def _trail_with_search() -> list[ToolCallRecord]:
    """带 search_files 的审计轨迹（查重动作真实发生）。"""
    return _trail_without_search() + [
        ToolCallRecord(
            tool_name="search_files",
            success=True,
            result="no equivalent found",
            input={"pattern": "login"},
        ),
    ]


# ── 负样本语料 · Negative-sample corpora ─────────────────────────────
# 都取自复盘 §三① 的现场：**纯只读汇报**，本轮对「新增代码」没有任何声明。

_TABLE_REPORT = (
    "## 各模块现状（只读汇报）\n"
    "\n"
    "| 模块 | 创建时间 | 创建者 |\n"
    "| --- | --- | --- |\n"
    "| flow_manifest | 2026-09-10 | 平台组 |\n"
    "| post_loop_guard | 2026-09-18 | 平台组 |\n"
    "\n"
    "本轮只做了查阅，没有改动任何文件。\n"
)

_PHASE_STATUS = (
    "流程状态：Phase 1 对齐 已完成，Phase 4 TDD 已完成，Phase 5 交接待办。\n"
    "本轮只回答状态问题，没有动代码。\n"
)

# 复述**更早轮次**已完成的工作（本轮零工具调用）—— 复盘 §四 的现场
_RECAP_OF_EARLIER_TURNS = (
    "整理一下前几轮的成果，方便你转发：\n"
    "- 上一轮新增了查重判据的结构化版本，并创建了配套的负样本用例；\n"
    "- 再往前一轮补了审计兜底与判定落库。\n"
    "本轮只做整理，没有新的改动。\n"
)


# ── 声称检测单元 · Claim detection unit ──────────────────────────────

class TestClaimsNewCode:
    def test_claims_new_added_module(self):
        ok, ev = _claims_new_code("全部完成，新增了登录模块并接入路由。")
        assert ok and "新增" in ev

    def test_claims_created_file(self):
        ok, ev = _claims_new_code("创建了 auth.py 并注册工具。")
        assert ok and "创建" in ev

    def test_claims_implemented_feature(self):
        ok, ev = _claims_new_code("已实现登录接口，测试通过。")
        assert ok and "实现" in ev

    def test_claims_brand_new_function(self):
        ok, _ = _claims_new_code("新函数 validate_token 已写好。")
        assert ok

    def test_plan_question_not_claim(self):
        # 询问/计划不算「已完成新增」
        assert not _claims_new_code("是否需要新增一个配置模块？")[0]
        assert not _claims_new_code("我将新增一个配置模块。")[0]
        assert not _claims_new_code("需要实现登录功能，请确认需求。")[0]
        assert not _claims_new_code("目标：实现一个定时任务。")[0]

    def test_noun_usage_not_claim(self):
        # 名词化用法不算声明
        assert not _claims_new_code("我的实现思路是分层设计。")[0]
        assert not _claims_new_code("用户新增需求说明见 PRD。")[0]

    def test_english_future_not_claim(self):
        assert not _claims_new_code("I will add a new module.")[0]
        assert not _claims_new_code("We need to create a new tool.")[0]

    # ── 裸词不再是判据（复盘 §三① + §七「禁止裸词判据」）──────────────

    def test_bare_new_word_alone_is_not_a_claim(self):
        """「新增」「创建」单独出现（无完成体、无对象）不再是判据。"""
        ok, ev = _claims_new_code("本轮新增 3 项待办，创建者待补充。")
        assert not ok, f"裸词被判成声称新增: {ev!r}"

    def test_table_headers_are_not_a_claim(self):
        """Markdown 表格列头「创建」「创建者」不得被判成声称新增。"""
        ok, ev = _claims_new_code(_TABLE_REPORT)
        assert not ok, f"表格列头被判成声称新增: {ev!r}"

    def test_table_rows_are_stripped_before_matching(self):
        """剥掉表格后，正文里不再残留可被试配的声明。"""
        assert "创建" not in _strip_non_claim_regions(_TABLE_REPORT)

    def test_phase_status_line_is_not_a_claim(self):
        """「Phase 4 已完成」是状态描述，不是「新增了代码」。"""
        ok, ev = _claims_new_code("Phase 4 已完成，等交接。")
        assert not ok, f"阶段状态行被判成声称新增: {ev!r}"
        ok2, ev2 = _claims_new_code(_PHASE_STATUS)
        assert not ok2, f"流程状态汇报被判成声称新增: {ev2!r}"

    def test_blockquote_and_code_fence_are_not_claims(self):
        """引用别人 / 示例代码里的「新增了…」不是**本轮**的产出声明。"""
        assert not _claims_new_code("> 上一版新增了登录模块。")[0]
        assert not _claims_new_code("示例：\n```\n# 新增了缓存层\n```\n")[0]


# ── R4 判定 · R4 verdict（记录级，不拦截）────────────────────────────

class TestR4Dedup:
    def test_claims_new_without_search_still_flagged_but_not_blocking(self):
        """正样本仍有判定 —— 但 P0-A 之后**不再拦截**、不再改写回复。"""
        guard = PostLoopGuard()
        result = guard.check(
            "全部完成！新增了登录模块，创建了 auth.py 并实现了登录接口。",
            _coding_manifest(),
            _trail_without_search(),
        )
        r4 = [v for v in result.violations if v.rule_id == "R4-Dedup"]
        assert len(r4) == 1
        assert r4[0].tool_name == "search_files"
        assert "search_files" in r4[0].detail
        # P0-A：判定等级降为非拦截级 ⇒ 既不 RETRY，也不 APPEND（不改写回复）
        assert r4[0].severity == R4_SEVERITY == ViolationSeverity.INFO
        assert result.decision == GuardDecision.PASS
        assert result.retry_context == ""
        assert result.audit_message == ""
        assert result.appendix == ""

    def test_claims_new_with_search_passes(self):
        guard = PostLoopGuard()
        result = guard.check(
            "全部完成！新增了登录模块，创建了 auth.py 并实现了登录接口。",
            _coding_manifest(),
            _trail_with_search(),
        )
        assert result.passed
        assert all(v.rule_id != "R4-Dedup" for v in result.violations)

    def test_pure_modification_does_not_trigger(self):
        guard = PostLoopGuard()
        result = guard.check(
            "已修复该 bug，修改了配置并更新了文档。",
            _coding_manifest(),
            _trail_without_search(),
        )
        assert result.passed

    def test_planning_language_does_not_trigger(self):
        guard = PostLoopGuard()
        result = guard.check(
            "请确认：是否需要新增一个配置模块？我准备实现它。",
            _coding_manifest(),
            _trail_without_search(),
        )
        assert result.passed

    def test_only_coding_flow_triggers(self):
        guard = PostLoopGuard()
        result = guard.check(
            "全部完成！新增了登录模块并实现了接口。",
            _non_coding_manifest(),
            _trail_without_search(),
        )
        assert result.passed

    def test_claims_via_write_verb_still_recorded(self):
        guard = PostLoopGuard()
        result = guard.check(
            "完成：写好了新的缓存工具并接入。",
            _coding_manifest(),
            _trail_without_search(),
        )
        r4 = [v for v in result.violations if v.rule_id == "R4-Dedup"]
        assert len(r4) == 1 and r4[0].severity == ViolationSeverity.INFO
        assert result.decision == GuardDecision.PASS

    # ── 负样本：不触发 ───────────────────────────────────────────────

    def test_readonly_report_with_table_does_not_trigger(self):
        """负样本 1：Markdown 表格列头「创建」「创建者」的纯只读汇报。"""
        guard = PostLoopGuard()
        result = guard.check(
            _TABLE_REPORT, _coding_manifest(), _trail_without_search(),
        )
        assert result.passed, [v.detail for v in result.violations]
        assert all(v.rule_id != "R4-Dedup" for v in result.violations)

    def test_phase_status_description_does_not_trigger(self):
        """负样本 2：「已完成」出现在流程 / 状态描述中。"""
        guard = PostLoopGuard()
        result = guard.check(
            _PHASE_STATUS, _coding_manifest(), _trail_without_search(),
        )
        assert result.passed, [v.detail for v in result.violations]
        assert all(v.rule_id != "R4-Dedup" for v in result.violations)

    def test_recap_of_earlier_turns_does_not_trigger(self):
        """负样本 3：复述更早轮次已完成的工作（本轮零工具调用）。

        对偶：同一段文字若本轮**确有执行痕迹**（轨迹非空），声明仍然成立 ——
        证明判据是「本轮有没有做事」，不是词面。
        """
        guard = PostLoopGuard()
        result = guard.check(
            _RECAP_OF_EARLIER_TURNS, _coding_manifest(), [],
        )
        assert result.passed, [v.detail for v in result.violations]
        assert all(v.rule_id != "R4-Dedup" for v in result.violations)

        # 对偶：轨迹非空 ⇒ 同一个文本仍被记为 R4（判据是结构，不是词面）
        same_text_with_work = guard.check(
            _RECAP_OF_EARLIER_TURNS, _coding_manifest(), _trail_without_search(),
        )
        assert any(v.rule_id == "R4-Dedup" for v in same_text_with_work.violations)


# ── 审计日志 · Audit log ─────────────────────────────────────────────

class TestR4AuditLog:
    def test_r4_violation_written_for_non_manifest_tool(self, tmp_path):
        """R4 的 search_files 不在 manifest required 列表 → 兜底落审计。"""
        logger = AuditLogger(str(tmp_path / "audit.db"))
        guard = PostLoopGuard(audit_logger=logger)
        guard.check(
            "完成！新增了登录模块。",
            _coding_manifest(),
            _trail_without_search(),
            session_id="sess-r4",
        )
        conn = sqlite3.connect(tmp_path / "audit.db")
        rows = conn.execute(
            "SELECT tool_name, success, violations, response_excerpt FROM tool_call_audit "
            "WHERE session_id='sess-r4' AND tool_name='search_files'"
        ).fetchall()
        conn.close()
        assert len(rows) == 1
        assert rows[0][1] == 0
        assert '"R4-Dedup"' in rows[0][2]
        # 违规等级为「非拦截级」—— 记录而非拦截
        assert f'"{R4_SEVERITY.value}"' in rows[0][2]
        # P1：被判违规的原文保留一份截断副本，便于事后复盘
        assert "新增了登录模块" in rows[0][3]

    def test_no_session_id_means_no_audit_rows(self, tmp_path):
        """没传会话标识 ⇒ 不落库（判定无法归属会话，宁可不写）。"""
        logger = AuditLogger(str(tmp_path / "audit.db"))
        guard = PostLoopGuard(audit_logger=logger)
        guard.check(
            "完成！新增了登录模块。", _coding_manifest(), _trail_without_search(),
        )
        conn = sqlite3.connect(tmp_path / "audit.db")
        count = conn.execute("SELECT count(*) FROM tool_call_audit").fetchone()[0]
        conn.close()
        assert count == 0

    def test_excerpt_is_truncated(self, tmp_path):
        """原文副本必须截断 —— 审计库不能被回复正文灌满。"""
        from shepherd.gateway.post_loop_guard import _VIOLATION_EXCERPT_CHARS

        logger = AuditLogger(str(tmp_path / "audit.db"))
        guard = PostLoopGuard(audit_logger=logger)
        guard.check(
            "新增了登录模块。" + "填充" * 1000,
            _coding_manifest(),
            _trail_without_search(),
            session_id="sess-long",
        )
        conn = sqlite3.connect(tmp_path / "audit.db")
        excerpt = conn.execute(
            "SELECT response_excerpt FROM tool_call_audit "
            "WHERE session_id='sess-long' AND tool_name='search_files'"
        ).fetchone()[0]
        conn.close()
        assert len(excerpt) == _VIOLATION_EXCERPT_CHARS

    def test_legacy_table_gets_the_new_column(self, tmp_path):
        """老库（无 response_excerpt 列）必须被自愈 —— CREATE TABLE IF NOT EXISTS 是静默的。"""
        db = tmp_path / "legacy.db"
        conn = sqlite3.connect(db)
        conn.execute(
            """CREATE TABLE tool_call_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                flow_name TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL,
                success INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                violations TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )"""
        )
        conn.commit()
        conn.close()

        AuditLogger(str(db))  # 触发 _ensure_table

        conn = sqlite3.connect(db)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(tool_call_audit)")}
        conn.close()
        assert "response_excerpt" in cols
