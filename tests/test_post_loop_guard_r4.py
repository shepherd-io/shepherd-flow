"""R4-Dedup 护栏测试 · R4-Dedup guardrail tests.

设计文档 · Design: docs/design/coding-flow.md（护栏二）

覆盖 · Coverage:
  - 声称新增（新增/创建/实现了代码）但本轮无 search_files → CRITICAL R4-Dedup → RETRY
  - 声称新增且有 search_files 调用记录 → PASS
  - 纯修改/修复/改文案（不含新增声明词）→ PASS（防误伤）
  - 计划/询问/需求转述（需要/将/是否新增）→ PASS（防误伤）
  - 非 coding-flow manifest → 不触发（规则仅作用于 coding-flow）
  - 与 R1 同级：CRITICAL 决策进入 RETRY + retry_context 含 R4-Dedup
  - R4 违规写入审计日志（非 manifest 工具违规兜底落库）
"""

from __future__ import annotations

import sqlite3

from shepherd.gateway.flow_manifest import FlowManifest, ToolCallRequirement
from shepherd.gateway.post_loop_guard import (
    AuditLogger,
    GuardDecision,
    PostLoopGuard,
    ViolationSeverity,
    _claims_new_code,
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


# ── R4 拦截 · R4 blocking ────────────────────────────────────────────

class TestR4Dedup:
    def test_claims_new_without_search_is_critical(self):
        guard = PostLoopGuard()
        result = guard.check(
            "全部完成！新增了登录模块，创建了 auth.py 并实现了登录接口。",
            _coding_manifest(),
            _trail_without_search(),
        )
        assert result.decision == GuardDecision.RETRY
        r4 = [v for v in result.violations if v.rule_id == "R4-Dedup"]
        assert len(r4) == 1
        assert r4[0].severity == ViolationSeverity.CRITICAL
        assert r4[0].tool_name == "search_files"
        assert "search_files" in r4[0].detail
        # 与 R1 同级 → retry_context 里能看见 R4-Dedup
        assert "R4-Dedup" in result.retry_context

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

    def test_claims_via_write_verb(self):
        guard = PostLoopGuard()
        result = guard.check(
            "完成：写好了新的缓存工具并接入。",
            _coding_manifest(),
            _trail_without_search(),
        )
        r4 = [v for v in result.violations if v.rule_id == "R4-Dedup"]
        assert len(r4) == 1 and r4[0].severity == ViolationSeverity.CRITICAL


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
            "SELECT tool_name, success, violations FROM tool_call_audit "
            "WHERE session_id='sess-r4' AND tool_name='search_files'"
        ).fetchall()
        conn.close()
        assert len(rows) == 1
        assert rows[0][1] == 0
        assert '"R4-Dedup"' in rows[0][2]
