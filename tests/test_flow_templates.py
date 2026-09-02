"""flow.templates — Flow 模板 → Phase 生成测试。

自动创建 Story 按 Flow 模板建 Phase（消除裸 Story 无法推进问题）。
覆盖：
- resolve_flow_phases：6 个流程型 Flow 都能从 SKILL.md PROCESS_STEPS 解析出阶段模板
  （coding=5 / ops=3 / test=4 / create=6 / bug-fix=4 / prototype=3）
- clean_phase_title：剥掉 "Step N: " 前缀 + 尾部 "（...）" 设计注解
- create_phases_for_flow：真实落库（临时 DB），sequence 升序、标题正确
- 未知 Flow / 空 Flow → []（不建 Phase，不报错）
- _ensure_story(flow_name=...)（AST 提取）：flow_name 非空 → 调 create_phases_for_flow；
  title 截断 ≤50 + content 存原文（Title/Content 分离约束保持）
"""
import ast
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

import src.shepherd.flow.db as flow_db
from src.shepherd.flow.templates import clean_phase_title, create_phases_for_flow, resolve_flow_phases

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def _extract_function(name: str, extra_ns: dict | None = None):
    """从 run_feishu.py 源码提取指定函数定义（AST，避免触发网关重依赖 import）。"""
    fn = next(
        (n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name),
        None,
    )
    if fn is None:
        raise NameError(f"function {name} not found in {RUN_FEISHU}")
    mod = ast.Module(body=[fn], type_ignores=[])
    ns = {"print": print, **(extra_ns or {})}
    exec(compile(mod, f"<rf:{name}>", "exec"), ns)
    return ns[name]


@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    """临时 flow.db：隔离 DB_PATH + 建 schema."""
    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()

    def _conn():
        c = sqlite3.connect(db_path)
        c.row_factory = sqlite3.Row
        return c

    return SimpleNamespace(db_path=db_path, conn=_conn)


# ── clean_phase_title · 标题清理 ─────────────────────────────────────

class TestCleanPhaseTitle:
    def test_strips_step_number_prefix(self):
        assert clean_phase_title("Step 1: 准备 Prepare — 对齐范围") == "准备 Prepare — 对齐范围"

    def test_strips_trailing_parenthetical_annotation(self):
        assert clean_phase_title("Phase 1 — 对齐 · Align（grill-with-docs）") == "Phase 1 — 对齐 · Align"

    def test_strips_both(self):
        assert clean_phase_title("Step 4: Phase 4 — 实现 · Implement（TDD 循环）") == "Phase 4 — 实现 · Implement"

    def test_no_annotation_kept(self):
        assert clean_phase_title("明确测试目标与范围 · Align") == "明确测试目标与范围 · Align"

    def test_handles_empty(self):
        assert clean_phase_title("") == ""


# ── resolve_flow_phases · Flow 模板解析 ──────────────────────────────

class TestResolveFlowPhases:
    @pytest.mark.parametrize("flow_name,expected_count", [
        ("coding-flow", 5),
        ("ops-flow", 3),
        ("test-flow", 4),
        ("create-flow", 6),
        ("bug-fix-flow", 4),
        ("prototype-flow", 3),
    ])
    def test_flow_phase_counts(self, flow_name, expected_count):
        """6 个 AUTO_STORY_FLOWS 都能从 SKILL.md 解析出阶段模板（不再只有 coding-flow）。"""
        phases = resolve_flow_phases(flow_name)
        assert len(phases) == expected_count, f"{flow_name}: {phases}"

    def test_coding_flow_titles_cleaned(self):
        """coding-flow 标题与硬编码规范一致（无 Step N 前缀、无（...）注解）。"""
        phases = resolve_flow_phases("coding-flow")
        titles = [t for t, _ in phases]
        assert titles[0] == "Phase 1 — 对齐 · Align"
        assert titles[4] == "Phase 5 — 交接 · Handoff"
        assert all(not t.startswith("Step") for t in titles)
        assert all("（" not in t for t in titles)

    def test_ops_flow_titles(self):
        phases = resolve_flow_phases("ops-flow")
        titles = [t for t, _ in phases]
        assert titles[0] == "准备 Prepare — 对齐范围"
        assert titles[2] == "汇报 Report — 汇总结果与复盘"

    def test_test_flow_titles(self):
        phases = resolve_flow_phases("test-flow")
        titles = [t for t, _ in phases]
        assert titles[0] == "明确测试目标与范围 · Align"
        assert len(titles) == 4

    def test_descriptions_present(self):
        """描述来自 SKILL.md Step 的 动作 字段，非空。"""
        for flow_name in ["coding-flow", "ops-flow", "test-flow"]:
            for title, desc in resolve_flow_phases(flow_name):
                assert title, f"{flow_name} empty title"
                assert desc, f"{flow_name} empty description for {title}"

    def test_unknown_flow_returns_empty(self):
        assert resolve_flow_phases("no-such-flow") == []

    def test_empty_flow_returns_empty(self):
        assert resolve_flow_phases("") == []
        assert resolve_flow_phases(None) == []

    def test_case_insensitive(self):
        assert resolve_flow_phases("CODING-FLOW") == resolve_flow_phases("coding-flow")


# ── create_phases_for_flow · 落库建 Phase ────────────────────────────

class TestCreatePhasesForFlow:
    def test_creates_phases_for_test_flow(self, flow_env):
        s = flow_db.create_story(title="测试需求", content="完整描述")
        phases = create_phases_for_flow(s.id, "test-flow")
        assert len(phases) == 4
        # 落库验证
        stored = flow_db.get_story_phases(s.id)
        assert len(stored) == 4
        assert [p.sequence for p in stored] == [1, 2, 3, 4]
        assert stored[0].title == "明确测试目标与范围 · Align"
        assert all(p.status == "open" for p in stored)

    def test_creates_phases_for_ops_flow(self, flow_env):
        s = flow_db.create_story(title="清理数据", content="删除废弃 Story")
        phases = create_phases_for_flow(s.id, "ops-flow")
        assert len(phases) == 3
        assert [p.title for p in phases] == [
            "准备 Prepare — 对齐范围",
            "执行 Execute — 逐个处理并验证",
            "汇报 Report — 汇总结果与复盘",
        ]

    def test_creates_phases_for_coding_flow(self, flow_env):
        s = flow_db.create_story(title="开发功能", content="做一个新功能")
        phases = create_phases_for_flow(s.id, "coding-flow")
        assert len(phases) == 5
        assert phases[0].title == "Phase 1 — 对齐 · Align"

    def test_unknown_flow_creates_none(self, flow_env):
        s = flow_db.create_story(title="无模板", content="x")
        phases = create_phases_for_flow(s.id, "no-such-flow")
        assert phases == []
        assert flow_db.get_story_phases(s.id) == []

    def test_empty_flow_creates_none(self, flow_env):
        s = flow_db.create_story(title="无模板", content="x")
        assert create_phases_for_flow(s.id, "") == []
        assert flow_db.get_story_phases(s.id) == []


# ── _ensure_story(flow_name=...) · 自动创建建 Phase（AST 提取）────────

class TestEnsureStoryWithFlow:
    def _make_ensure_story(self, flow_db_ns, create_fn, profile="test-profile"):
        return _extract_function("_ensure_story", {
            "flow_db": flow_db_ns,
            "create_phases_for_flow": create_fn,
            "PROFILE": profile,
        })

    def test_flow_name_passed_to_phase_creation(self):
        """flow_name 非空 → 创建 Story 后按 Flow 模板建 Phase。"""
        calls = []
        flow_db_ns = SimpleNamespace(
            ensure_schema=lambda: None,
            create_story=lambda title, content, assignee, user_id: SimpleNamespace(id="story-1", title=title, content=content),
        )
        fn = self._make_ensure_story(flow_db_ns, lambda sid, flow: calls.append((sid, flow)))
        story_id = fn("我们来做一个测试需求吧，这是一个比较长的描述", "u1", "c1", flow_name="test-flow")
        assert story_id == "story-1"
        assert calls == [("story-1", "test-flow")]

    def test_no_flow_no_phase_creation(self):
        """flow_name 空 → 不调 create_phases_for_flow（保持裸 Story 行为）。"""
        calls = []
        flow_db_ns = SimpleNamespace(
            ensure_schema=lambda: None,
            create_story=lambda title, content, assignee, user_id: SimpleNamespace(id="story-2", title=title, content=content),
        )
        fn = self._make_ensure_story(flow_db_ns, lambda sid, flow: calls.append((sid, flow)))
        story_id = fn("没有流程的普通消息", "u1", "c1")
        assert story_id == "story-2"
        assert calls == []

    def test_title_content_separation_kept(self):
        """Title/Content 分离约束保持：title ≤50 截断 + content 存原文。"""
        created = {}
        flow_db_ns = SimpleNamespace(
            ensure_schema=lambda: None,
            create_story=lambda title, content, assignee, user_id: (
                created.update(title=title, content=content)
                or SimpleNamespace(id="story-3", title=title, content=content)
            ),
        )
        fn = self._make_ensure_story(flow_db_ns, lambda sid, flow: None)
        long_text = "我们来做一下测试，我们要继续删除之前测试的Story，这是一条超过五十个字符的完整需求描述内容用于验证标题截断行为是否正确"
        fn(long_text, "u1", "c1", flow_name="test-flow")
        assert created["title"] == long_text[:50]
        assert len(created["title"]) <= 50
        assert created["content"] == long_text  # content 原文完整

    def test_phase_creation_error_not_fatal(self):
        """建 Phase 抛异常 → 不阻断 Story 创建（打印后返回 story_id）。"""
        flow_db_ns = SimpleNamespace(
            ensure_schema=lambda: None,
            create_story=lambda title, content, assignee, user_id: SimpleNamespace(id="story-4", title=title, content=content),
        )
        def _boom(sid, flow):
            raise RuntimeError("db locked")
        fn = self._make_ensure_story(flow_db_ns, _boom)
        story_id = fn("测试", "u1", "c1", flow_name="test-flow")
        assert story_id == "story-4"  # 即使建 Phase 失败，Story 仍创建
