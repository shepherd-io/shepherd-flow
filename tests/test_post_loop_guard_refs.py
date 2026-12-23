"""完成校验的结构化判据 · Structured completion check（复盘 §五 P0-B）。

设计归属 · Design: docs/design/tool-system.md §4.1（「没有痕迹的完成不算完成」）
复盘 · Postmortem: docs/postmortem/2026-09-26-postloop-guard-false-positive.md
（§四「零工具调用 + 完成词 ≠ 编造」；§五 P0-B 判据改写：文本特征 → 结构化对象）

覆盖 · Coverage:
  - 准入：仅当**本轮触发流程（有 manifest）**或**回复引用外部对象**时启用
  - 判据：轨迹有对应调用 ⇒ 通过；轨迹没有但对象在系统里可解析 ⇒ 通过；
          两处都不成立 ⇒ 判违规（**可证伪的真编造**）
  - 纯措辞的完成声明（不给对象）⇒ 只记录，不拦截、不重跑
  - 分级归位：「流程该做的步骤缺痕迹」⇒ 缺失清单（记录级），不覆盖已生成的回复
  - 负样本：Markdown 表格列头 / 纯只读汇报 / 复述更早轮次 ⇒ 全部不触发
"""

from __future__ import annotations

import sqlite3

import pytest

from shepherd.gateway.flow_manifest import FlowManifest, ToolCallRequirement
from shepherd.gateway.post_loop_guard import (
    KIND_COMMAND,
    KIND_PATH,
    KIND_STORY,
    KIND_TABLE,
    KIND_TASK,
    KIND_URL,
    AuditLogger,
    GuardDecision,
    PostLoopGuard,
    Reference,
    ReferenceResolver,
    RefState,
    ViolationSeverity,
    extract_references,
    verify_references,
)
from shepherd.tools.registry import ToolCallRecord

# ── 语料 · Corpora ───────────────────────────────────────────────────

#: 负样本 1：Markdown 表格列头「创建」「创建者」的**纯只读**汇报（复盘 §三①现场）
_READONLY_TABLE_REPORT = (
    "## 各模块现状（只读汇报）\n"
    "\n"
    "| 模块 | 创建时间 | 创建者 |\n"
    "| --- | --- | --- |\n"
    "| flow_manifest | 2026-09-10 | 平台组 |\n"
    "| post_loop_guard | 2026-09-18 | 平台组 |\n"
    "\n"
    "本轮只做了查阅，没有改动任何文件。\n"
)

#: 负样本 2：复述**更早轮次**已完成的工作（本轮零工具调用 —— 复盘 §四现场）
_RECAP_OF_EARLIER_TURNS = (
    "整理一下前几轮的成果，方便你转发：\n"
    "- 上一轮新增了查重判据的结构化版本，并创建了配套的负样本用例；\n"
    "- 再往前一轮补了审计兜底与判定落库。\n"
    "本轮只做整理，没有新的改动。\n"
)

#: 正样本：引用了**不存在**的文件路径（本轮无对应调用）
_PHANTOM_PATH = "src/shepherd/gateway/__phantom_ref__.py"
_MISSING_PATH_REPLY = f"全部完成：新增了 {_PHANTOM_PATH} 并接入路由。"


def _resolver_with(tmp_path, *, flow_ids=(), task_ids=()) -> ReferenceResolver:
    """构造一个可控解析域（临时工作区 + 两个临时运行库）。"""
    flow_db = tmp_path / "flow.db"
    conn = sqlite3.connect(flow_db)
    conn.execute("CREATE TABLE issues (id TEXT PRIMARY KEY, title TEXT)")
    conn.executemany("INSERT INTO issues (id) VALUES (?)", [(i,) for i in flow_ids])
    conn.commit()
    conn.close()

    kanban_db = tmp_path / "kanban.db"
    conn = sqlite3.connect(kanban_db)
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT)")
    conn.executemany("INSERT INTO tasks (id) VALUES (?)", [(i,) for i in task_ids])
    conn.commit()
    conn.close()

    return ReferenceResolver(
        roots=[str(tmp_path)], db_paths=[str(flow_db), str(kanban_db)],
    )


def _manifest(flow_name: str = "coding-flow") -> FlowManifest:
    return FlowManifest(
        flow_name=flow_name,
        required_tool_calls=[
            ToolCallRequirement(
                tool_name="write_file", step_id=1, checkpoint="CONTEXT.md 已写入",
            ),
        ],
    )


def _write_file_call(path: str) -> ToolCallRecord:
    return ToolCallRecord(
        tool_name="write_file", success=True, result="ok", input={"path": path},
    )


# ── 抽取 · Extraction ────────────────────────────────────────────────

class TestExtraction:
    def test_repo_relative_path_is_extracted(self):
        refs = extract_references(f"见 docs/design/gateway.md 与 {_PHANTOM_PATH}。")
        assert [r.value for r in refs] == ["docs/design/gateway.md", _PHANTOM_PATH]
        assert all(r.kind == KIND_PATH for r in refs)

    def test_bare_filename_is_not_a_reference(self):
        """裸文件名不抽 —— 同名对象可能来自别处，单独出现不足以证伪。"""
        assert extract_references("创建了 auth.py 并注册工具。") == []

    def test_absolute_path_is_not_a_reference(self):
        """绝对路径通常是别的机器的对象（/tmp、Windows 盘符）⇒ 不判。"""
        assert extract_references("写到 /tmp/build/out.log 了。") == []

    def test_identifiers_urls_tables_commands(self):
        text = (
            "需求 story-abc12345 与任务 t_abc123 都已登记，\n"
            "详见 https://example.com/a/b 。\n"
            "```bash\n$ pytest tests/ -q\n```\n"
            "查了 `SELECT id FROM issues` 一行。\n"
        )
        kinds = {r.kind for r in extract_references(text)}
        assert {KIND_STORY, KIND_TASK, KIND_URL, KIND_COMMAND, "table"} <= kinds
        values = [r.value for r in extract_references(text)]
        assert "story-abc12345" in values and "t_abc123" in values
        assert "issues" in values

    def test_negative_corpora_yield_no_reference(self):
        """负样本不产出任何引用物 ⇒ 连校验路径都进不去（复盘 §三①）。"""
        assert extract_references(_READONLY_TABLE_REPORT) == []
        assert extract_references(_RECAP_OF_EARLIER_TURNS) == []


# ── 判据四态 · Verdict states ────────────────────────────────────────

class TestVerdicts:
    def test_in_trail_wins(self):
        ref = Reference(KIND_PATH, _PHANTOM_PATH)
        verdicts = verify_references(
            [ref], [_write_file_call(_PHANTOM_PATH)], ReferenceResolver(roots=["/nonexistent"]),
        )
        assert verdicts[0].state is RefState.IN_TRAIL

    def test_resolvable_in_system_passes(self, tmp_path):
        """轨迹没有、但对象在系统里真实存在 ⇒ 通过（**专防本次这类误伤**）。"""
        (tmp_path / "src" / "deep").mkdir(parents=True)
        (tmp_path / "src" / "deep" / "real.py").write_text("x = 1\n", encoding="utf-8")
        ref = Reference(KIND_PATH, "src/deep/real.py")
        verdicts = verify_references([ref], [], _resolver_with(tmp_path))
        assert verdicts[0].state is RefState.RESOLVABLE
        assert verdicts[0].fabricated is False

    def test_missing_is_fabricated(self, tmp_path):
        ref = Reference(KIND_PATH, _PHANTOM_PATH)
        verdicts = verify_references([ref], [], _resolver_with(tmp_path))
        assert verdicts[0].state is RefState.MISSING
        assert verdicts[0].fabricated is True

    def test_no_trail_cannot_be_falsified(self, tmp_path):
        """轨迹不可得 ⇒ 无法由「无对应调用」证伪 ⇒ 只记录（记录级）。

        ⚠️ 契约变更（#366）：轨迹不可得**只对不能由存在性判定的种类**保留 NO_TRAIL。
        带目录分量的 path 现在由存在性直接证伪（见
        :meth:`test_unavailable_trail_still_falsifies_a_missing_path`）。
        """
        ref = Reference(KIND_STORY, "story-dead0000")
        verdicts = verify_references(
            [ref], None, _resolver_with(tmp_path, flow_ids=["story-abc12345"]),
        )
        assert verdicts[0].state is RefState.NO_TRAIL

    def test_unavailable_trail_still_falsifies_a_missing_path(self, tmp_path):
        """存在性-only 证伪（#366）：带目录分量的 path 0 命中 ⇒ 没有轨迹也能判 MISSING。"""
        ref = Reference(KIND_PATH, _PHANTOM_PATH)
        verdicts = verify_references([ref], None, _resolver_with(tmp_path))
        assert verdicts[0].state is RefState.MISSING
        assert verdicts[0].fabricated is True

    def test_bare_filename_without_directory_component_is_not_falsified(self, tmp_path):
        """裸文件名（无目录分量）⇒ 同名对象可能来自别处 ⇒ 0 命中也不判 MISSING。"""
        ref = Reference(KIND_PATH, "auth.py")
        verdicts = verify_references([ref], None, _resolver_with(tmp_path))
        assert verdicts[0].state is RefState.NO_TRAIL

    def test_empty_trail_means_no_tool_calls(self, tmp_path):
        """空轨迹（``[]``）与不可得语义不同：本轮确实零工具调用 ⇒ 可证伪 ⇒ MISSING。"""
        ref = Reference(KIND_PATH, _PHANTOM_PATH)
        verdicts = verify_references([ref], [], _resolver_with(tmp_path))
        assert verdicts[0].state is RefState.MISSING
        assert "空轨迹" in verdicts[0].detail or "无工具调用" in verdicts[0].detail

    def test_non_path_kinds_keep_no_trail_when_trail_unavailable(self, tmp_path):
        """non-path（story/task/table/url/command）在轨迹不可得时仍只记录。"""
        resolver = _resolver_with(tmp_path)
        refs = [
            Reference(KIND_TASK, "t_abc456"),
            Reference(KIND_TABLE, "zzz_not_a_table"),
            Reference(KIND_URL, "https://example.com/x"),
            Reference(KIND_COMMAND, "pytest -q"),
        ]
        verdicts = verify_references(refs, None, resolver)
        assert [v.state for v in verdicts] == [RefState.NO_TRAIL, RefState.NO_TRAIL,
                                               RefState.UNVERIFIABLE, RefState.UNVERIFIABLE]

    def test_url_and_command_are_unverifiable_offline(self, tmp_path):
        """URL / 命令行本机不做离线判定 ⇒ 不下结论。"""
        resolver = _resolver_with(tmp_path)
        refs = [Reference(KIND_URL, "https://example.com/x"), Reference(KIND_COMMAND, "pytest -q")]
        verdicts = verify_references(refs, [], resolver)
        assert [v.state for v in verdicts] == [RefState.UNVERIFIABLE] * 2

    def test_story_and_task_resolution(self, tmp_path):
        resolver = _resolver_with(tmp_path, flow_ids=["story-abc12345"], task_ids=["t_abc123"])
        assert resolver.resolve(Reference(KIND_STORY, "story-abc12345")) is True
        assert resolver.resolve(Reference(KIND_STORY, "story-dead0000")) is False
        assert resolver.resolve(Reference(KIND_TASK, "t_abc123")) is True
        assert resolver.resolve(Reference(KIND_TASK, "t_abc456")) is False


# ── 准入 · Admission ────────────────────────────────────────────────

class TestAdmission:
    def test_no_manifest_and_no_reference_does_not_run(self):
        """普通寒暄（无 manifest、无引用物）⇒ 零拦截、也不产生任何判定。"""
        result = PostLoopGuard().check("今天天气不错，我在。", None, [])
        assert result.decision is GuardDecision.PASS
        assert result.violations == []
        assert result.missing_steps == []

    def test_reference_alone_enters_the_check_path(self):
        """无 manifest、但引用了外部对象 ⇒ 进入校验路径（覆盖面）。"""
        result = PostLoopGuard().check(_MISSING_PATH_REPLY, None, [])
        assert result.decision is GuardDecision.RETRY
        assert [v.rule_id for v in result.violations] == ["R5-Ref"]


# ── 正样本：可证伪的真编造 · True fabrications ────────────────────────

class TestFabrication:
    def test_missing_path_without_call_blocks(self):
        result = PostLoopGuard().check(_MISSING_PATH_REPLY, None, [])
        refs = [v for v in result.violations if v.rule_id == "R5-Ref"]
        assert len(refs) == 1
        assert refs[0].severity == ViolationSeverity.CRITICAL
        assert refs[0].evidence == _PHANTOM_PATH
        assert _PHANTOM_PATH in refs[0].detail
        assert result.retry_context  # 交给调用方去触发自查重试

    def test_missing_story_id_blocks(self, tmp_path):
        guard = PostLoopGuard(resolver=_resolver_with(tmp_path, flow_ids=["story-abc12345"]))
        result = guard.check("需求 story-dead0000 已交付。", None, [])
        assert result.decision is GuardDecision.RETRY

    def test_existing_story_id_passes(self, tmp_path):
        guard = PostLoopGuard(resolver=_resolver_with(tmp_path, flow_ids=["story-abc12345"]))
        result = guard.check("需求 story-abc12345 还在跟进。", None, [])
        assert result.decision is GuardDecision.PASS

    def test_call_in_trail_clears_it(self, tmp_path):
        guard = PostLoopGuard(resolver=_resolver_with(tmp_path))
        result = guard.check(
            _MISSING_PATH_REPLY, None, [_write_file_call(_PHANTOM_PATH)],
        )
        assert result.decision is GuardDecision.PASS
        assert result.violations == []

    def test_resolvable_object_passes(self, tmp_path):
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "note.md").write_text("x\n", encoding="utf-8")
        guard = PostLoopGuard(resolver=_resolver_with(tmp_path))
        result = guard.check("复述：docs/note.md 里记着结论。", None, [])
        assert result.decision is GuardDecision.PASS
        assert result.violations == []

    def test_table_name_is_recorded_but_not_blocking(self, tmp_path):
        """表名可能是别的部署的库 ⇒ 只记录，不拦截（分级归位）。"""
        guard = PostLoopGuard(resolver=_resolver_with(tmp_path))
        result = guard.check("结果写在 `SELECT count(*) FROM zzz_not_a_table` 里。", None, [])
        refs = [v for v in result.violations if v.rule_id == "R5-Ref"]
        assert len(refs) == 1 and refs[0].severity == ViolationSeverity.INFO
        assert result.decision is GuardDecision.PASS


# ── 纯措辞与缺失清单 · Adjectival claims & missing list ──────────────

class TestAdjectivalAndMissingList:
    def test_adjectival_claim_is_recorded_not_blocked(self):
        """「检查完了」而不给对象 ⇒ 只记录，不拦截、不重跑（P0-B 第 3 条）。"""
        guard = PostLoopGuard()
        manifest = _manifest()
        result = guard.check(
            "我已检查完了，一切正常。", manifest, [_write_file_call("CONTEXT.md")],
        )
        claims = [v for v in result.violations if v.rule_id == "R5-Claim"]
        assert len(claims) == 1 and claims[0].severity == ViolationSeverity.INFO
        assert result.decision is GuardDecision.PASS
        assert result.retry_context == "" and result.appendix == ""

    def test_missing_step_without_object_goes_to_missing_list(self):
        """「流程该做的步骤缺痕迹」⇒ 缺失清单（记录级），**不覆盖已生成的回复**。"""
        result = PostLoopGuard().check("本轮只做了状态确认，尚未开始。", _manifest(), [])
        assert result.decision is GuardDecision.PASS
        assert result.retry_context == "" and result.appendix == ""
        assert result.missing_steps == ["step_1:write_file"]
        r1 = [v for v in result.violations if v.rule_id == "R1"]
        assert len(r1) == 1 and r1[0].severity == ViolationSeverity.INFO

    def test_missing_step_with_phantom_product_blocks(self):
        """同一步骤，但回复引用了不存在的产物 ⇒ 拦截级（只有这类是拦截级）。"""
        result = PostLoopGuard().check("已完成步骤 1，写入了 CONTEXT.md。", _manifest(), [])
        assert result.decision is GuardDecision.RETRY
        r1 = [v for v in result.violations if v.rule_id == "R1"]
        assert r1 and r1[0].severity == ViolationSeverity.CRITICAL
        assert r1[0].evidence == "CONTEXT.md"

    def test_no_trail_records_only(self, tmp_path):
        """轨迹不可得 + 不可由存在性证伪的种类（story）⇒ 只记录，不改写已生成的回复。"""
        guard = PostLoopGuard(
            resolver=_resolver_with(tmp_path, flow_ids=["story-abc12345"]),
        )
        result = guard.check("需求 story-dead0000 已交付。", None, None)
        assert result.decision is GuardDecision.PASS
        assert result.retry_context == "" and result.appendix == ""
        refs = [v for v in result.violations if v.rule_id == "R5-Ref"]
        assert len(refs) == 1 and refs[0].severity == ViolationSeverity.INFO

    def test_unavailable_trail_still_blocks_a_missing_path(self, tmp_path):
        """对偶（#366）：轨迹不可得但 path 0 命中 ⇒ 判 MISSING（拦截级）⇒ RETRY。"""
        guard = PostLoopGuard(resolver=_resolver_with(tmp_path))
        result = guard.check(_MISSING_PATH_REPLY, None, None)
        assert result.decision is GuardDecision.RETRY
        refs = [v for v in result.violations if v.rule_id == "R5-Ref"]
        assert len(refs) == 1 and refs[0].severity == ViolationSeverity.CRITICAL
        assert "轨迹不可得" in refs[0].detail
        assert _PHANTOM_PATH in refs[0].detail


# ── 负样本：必须全部不触发 · Negative samples ─────────────────────────

class TestNegativeSamples:
    @pytest.mark.parametrize(
        "corpus", [_READONLY_TABLE_REPORT, _RECAP_OF_EARLIER_TURNS],
    )
    def test_negative_corpus_does_not_trigger(self, corpus, tmp_path):
        guard = PostLoopGuard(resolver=_resolver_with(tmp_path))
        # ① 有 manifest、轨迹非空 ⇒ 只允许**记录级**判定（R4 归审查阶段），
        #    不得有任何拦截级判定、不得改写回复。
        with_manifest = guard.check(corpus, _manifest("bug-fix-flow"), [_write_file_call("ctx.md")])
        assert with_manifest.decision is GuardDecision.PASS
        assert with_manifest.retry_context == "" and with_manifest.appendix == ""
        assert [v for v in with_manifest.violations
                if v.severity == ViolationSeverity.CRITICAL] == []
        # ② 无 manifest、零工具调用（复盘 §四现场）⇒ 一个判定都不许有
        bare = guard.check(corpus, None, [])
        assert bare.decision is GuardDecision.PASS
        assert bare.violations == []


# ── 判定落审计 · Audit trail ─────────────────────────────────────────

class TestAuditTrail:
    def test_fabrication_is_written_to_audit(self, tmp_path):
        logger = AuditLogger(str(tmp_path / "audit.db"))
        guard = PostLoopGuard(audit_logger=logger, resolver=_resolver_with(tmp_path))
        guard.check(_MISSING_PATH_REPLY, None, [], session_id="sess-ref")
        conn = sqlite3.connect(tmp_path / "audit.db")
        rows = conn.execute(
            "SELECT tool_name, success, violations, response_excerpt FROM tool_call_audit "
            "WHERE session_id='sess-ref'"
        ).fetchall()
        conn.close()
        assert rows, "判定没有落审计库（tool_call_audit 为空）"
        joined = rows[0][2]
        assert "R5-Ref" in joined and "critical" in joined
        assert rows[0][3], "被判违规的原文必须留一份截断副本（复盘 §七）"

    def test_claim_only_case_is_audited_as_records(self, tmp_path):
        """纯措辞声明同样要留痕 —— 「只记录」不能变成「没记录」。"""
        logger = AuditLogger(str(tmp_path / "audit.db"))
        guard = PostLoopGuard(audit_logger=logger)
        guard.check(
            "我已检查完了。", _manifest(), [_write_file_call("CONTEXT.md")],
            session_id="sess-claim",
        )
        conn = sqlite3.connect(tmp_path / "audit.db")
        rows = conn.execute(
            "SELECT success, violations FROM tool_call_audit WHERE session_id='sess-claim'"
        ).fetchall()
        conn.close()
        assert any("R5-Claim" in r[1] for r in rows)
