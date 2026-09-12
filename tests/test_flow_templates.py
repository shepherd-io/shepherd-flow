"""flow.templates — Flow 模板 → Phase 生成测试。

自动创建 Story 按 Flow 模板建 Phase（消除裸 Story 无法推进问题）。
覆盖：
- resolve_flow_phases：6 个流程型 Flow 都能从 SKILL.md PROCESS_STEPS 解析出阶段模板
  （coding=5 / ops=3 / test=4 / create=6 / bug-fix=4 / prototype=3）
- clean_phase_title：剥掉 "Step N: " 前缀 + 尾部 "（...）" 设计注解
- create_phases_for_flow：真实落库（临时 DB），sequence 升序、标题正确
- 未知 Flow / 空 Flow → []（不建 Phase，不报错）
- _ensure_story（AST 提取）：已改走统一触发源 flow.trigger.trigger_story（唯一入口）；
  本组测试观察它交给统一入口的数据，真实入口上的行为见 test_unified_story_trigger_delivery.py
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


# ── _ensure_story · 自动创建改走统一触发源（AST 提取）────────────────


@pytest.fixture
def unified_flow_db(tmp_path, monkeypatch):
    """真实统一入口用的临时 flow.db。

    注意：``shepherd.flow.db``（run_feishu 里 `from shepherd.flow import trigger`
    链条用的那个）与 ``src.shepherd.flow.db``（本文件顶层导入）是**两个不同的模块
    对象**，各自的 DB_PATH 必须分别隔离 —— 这里隔离的是前者。
    """
    import shepherd.flow.db as unified_db

    db_path = str(tmp_path / "unified-flow.db")
    monkeypatch.setattr(unified_db, "DB_PATH", db_path)
    monkeypatch.setattr(unified_db, "FLOW_DB_PATH", db_path)
    unified_db.ensure_schema()
    return unified_db


class TestEnsureStoryWithFlow:
    """`_ensure_story` 已委托 `flow.trigger.trigger_story`（唯一入口）。

    口径升级：这里观察它**交给统一入口的数据**（来源 / 回程 / flow 显式指定），
    而「Title 截断 ≤50 / flow → 建 Phase / 建 Phase 失败不致命」这些行为由
    tests/test_unified_story_trigger_delivery.py 在真实入口上端到端验证。
    """

    def _make_ensure_story(self, monkeypatch, captured, profile="test-profile", story_id="story-1"):
        import shepherd.flow.trigger as story_trigger

        def _fake_trigger(t):
            captured["trigger"] = t
            story = SimpleNamespace(id=story_id, title=t.title, content=t.content, flow=t.flow)
            return story_trigger.StoryTriggerResult(
                story=story, created=True, flow_status=story_trigger.FLOW_STATUS_BOUND,
            )

        monkeypatch.setattr(story_trigger, "trigger_story", _fake_trigger)
        return _extract_function("_ensure_story", {"PROFILE": profile})

    def test_flow_name_passed_to_phase_creation(self, monkeypatch):
        """flow_name 非空 → 作为**显式 flow** 交给统一入口（由它按模板建 Phase）。"""
        captured = {}
        fn = self._make_ensure_story(monkeypatch, captured)
        story_id = fn("我们来做一个测试需求吧，这是一个比较长的描述", "u1", "c1", flow_name="test-flow")
        assert story_id == "story-1"
        t = captured["trigger"]
        assert t.flow == "test-flow"
        assert t.create_phases is True

    def test_no_flow_no_phase_creation(self, monkeypatch):
        """flow_name 空 → 不显式指定 flow（是否绑定由统一入口机械判定，不猜）。"""
        captured = {}
        fn = self._make_ensure_story(monkeypatch, captured)
        assert fn("没有流程的普通消息", "u1", "c1") == "story-1"
        assert captured["trigger"].flow == ""

    def test_title_content_separation_kept(self, monkeypatch):
        """Title/Content 分离：原文透传（截断由统一入口负责，见新文件）。"""
        captured = {}
        fn = self._make_ensure_story(monkeypatch, captured)
        long_text = (
            "我们来做一下测试，我们要继续删除之前测试的Story，"
            "这是一条超过五十个字符的完整需求描述内容用于验证标题截断行为是否正确"
        )
        fn(long_text, "u1", "c1", flow_name="test-flow")
        t = captured["trigger"]
        assert t.content == long_text          # content 原文完整
        assert t.title == long_text.strip()    # 标题摘要 ≤50 截断在 trigger_story 内完成

    def test_phase_creation_error_not_fatal(self, monkeypatch, unified_flow_db):
        """建 Phase 抛异常 → 统一入口吞掉异常，Story 仍创建（返回 story_id）。"""
        import shepherd.flow.templates as templates

        def _boom(_sid, _flow):
            raise RuntimeError("db locked")

        monkeypatch.setattr(templates, "create_phases_for_flow", _boom)
        fn = _extract_function("_ensure_story", {"PROFILE": "test-profile"})
        story_id = fn("测试建阶段失败不致命", "u1", "c1", flow_name="test-flow")
        assert story_id.startswith("story-")
        assert unified_flow_db.get_story(story_id) is not None
