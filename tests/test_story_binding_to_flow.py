"""``story(action="flow_bind")`` — Story↔Flow **显式绑定通道** 验收测试。

背景 · Background
-----------------
``flow/trigger.py`` 的 ``bind_flow()`` 是「机械写入」原语，但生产代码零调用点：
「回复流程名 → 框架机械写入」这条承诺只由飞书人类消息路径的
``run_feishu._resolve_auto_story`` 兑现。于是 ``flute-request`` 建出来的 Story
（``flow_status = pending_selection / unbound``）没有任何正常路径可绑 ——
智能体只能手工 ``story(action="create", entity="phase")`` 搭阶段。

本工具把 ``bind_flow()`` 接到**显式通道**上（可审计 / 可幂等 / 可被智能体主动调用）。

覆盖 · Coverage
---------------
1. 验收 1 —— ``flute-request`` 建出的裸 Story 经**正常路径**（工具）绑上 flow，
   阶段按模板自动建立，**不再需要手工建 Phase**。
2. 验收 2 —— 幂等：重复绑定同一流程不产生第二套 Phase/结构，且不重复记绑定历史。
3. 验收 3 —— 绑定后的 Phase 结构与流程模板逐条一致（顺序 / 标题）。
4. 验收 4 —— 回归：飞书人类消息路径行为不变（``_resolve_auto_story`` 未被接入
   ``bind_flow``，人类路径没有新增隐式写入）。
5. 四条边界 —— 显式（缺 flow 拒绝）/ 已知（未知流程拒绝 + 附清单）/ 幂等 /
   不静默改绑（已有阶段 + 已绑另一流程 → 拒绝）。
6. 契约与接线 —— 工具注册进 ToolRegistry 后经 ``registry.execute`` 可调用；
   ``core/loop.py`` 注册点存在；``SKILL.md`` 提示 + 双语 locale 齐备。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
RUN_FEISHU = SRC / "shepherd" / "gateway" / "run_feishu.py"
LOOP = SRC / "shepherd" / "core" / "loop.py"
SKILL_MD = SRC / "shepherd" / "skills" / "shepherd-story" / "SKILL.md"

# 模块收集期捕获真实模块：防御其它测试模块把 sys.modules['shepherd.flow.db']
# 换成 fake（历史上有 fake_db fixture 直接赋值不恢复 → 「单文件跑通、全量
# setup error」）。本文件每个用例先把真实模块放回 sys.modules 再隔离 DB 路径。
_REAL_MODULES = {
    name: sys.modules.get(name)
    for name in ("shepherd", "shepherd.flow", "shepherd.flow.db")
}

# 工具返回文案使用的全部 locale key（tools/story.py 的 flow_bind 动作 · 命名空间沿用 story_flow_bind.*）
_LOCALE_KEYS = (
    "story_id_required",
    "flow_required",
    "not_found",
    "rules_unavailable",
    "flow_unknown",
    "unchanged",
    "flow_conflict",
    "bound",
    "no_template",
    "reason_default",
)

_TEXT_TOOLS = ("zh", "en")


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    """临时 flow.db（隔离 ``shepherd.flow.db``，即工具与 trigger 真正使用的模块）。"""
    for name, real in _REAL_MODULES.items():
        if real is not None and sys.modules.get(name) is not real:
            monkeypatch.setitem(sys.modules, name, real)
    import shepherd.flow.db as fdb

    path = str(tmp_path / "flow-bind.db")
    monkeypatch.setattr(fdb, "DB_PATH", path)
    monkeypatch.setattr(fdb, "FLOW_DB_PATH", path)
    fdb.ensure_schema()
    return fdb


@pytest.fixture
def sfb():
    """被测工具模块。"""
    from shepherd.tools import story as _story_mod

    return _story_mod


def _intake_flow(matcher=None):
    """模拟牧笛 request 吸入：建裸 Story（默认无候选 → ``unbound``）。

    走的是**唯一入口** ``trigger_story``（与实际网关同一条路径），
    不是直接 ``create_story`` 造数据。
    """
    from shepherd.flow import trigger as st

    return st.trigger_story(
        st.StoryTrigger(
            source_type=st.SOURCE_FLUTE_REQUEST,
            source_ref="agent-b|conv-1",
            title="跨羊协作需求",
            content="需要把 X 做成 Y",
            flow_matcher=matcher if matcher is not None else (lambda _t: []),
        )
    )


def _bind(story_id, flow, reason="提出方回复流程名"):
    from shepherd.tools import story as _story_mod

    return json.loads(_run(_story_mod.handler("flow_bind", story_id=story_id, flow=flow, reason=reason)))


# ══ 验收 1 · flute-request Story 经正常路径绑上 flow ══════════════════


class TestCreateIssueWithFlowInOneCall:
    """``issue(action="create", flow=...)`` 一次创建需求单 + Flow 阶段。"""

    def test_create_with_flow_creates_story_and_phases(self, flow_env, sfb):
        from shepherd.flow import trigger as st

        out = json.loads(_run(sfb.handler(
            "create", entity="story", title="一次创建需求与流程", flow="ops-flow"
        )))

        assert out["created"] == "story"
        assert out["flow"] == "ops-flow"
        assert out["phases_created"] > 0
        assert len(out["phases"]) == out["phases_created"]
        # 不能反手提示模型再建一套 phase（否则 issue 与 flow 会被拆成两次创建）
        assert "不要重复创建 phase" in out["hint"]
        story = flow_env.get_story(out["id"])
        assert story.flow == "ops-flow"
        assert story.flow_status == st.FLOW_STATUS_BOUND
        assert len(flow_env.get_story_phases(out["id"])) == out["phases_created"]


class TestFluteRequestStoryBindsExplicitly:
    def test_bare_request_story_can_bind_via_tool(self, flow_env):
        """裸 Story（unbound）→ ``story(action="flow_bind")`` → flow 落地 + 阶段按模板建立。"""
        from shepherd.flow import trigger as st

        result = _intake_flow()
        story_id = result.story_id

        assert result.flow_status == st.FLOW_STATUS_UNBOUND
        assert flow_env.get_story_phases(story_id) == []  # 裸 Story：无阶段可用

        out = _bind(story_id, "ops-flow")

        assert out["status"] == "bound"
        assert out["story_id"] == story_id
        assert out["flow"] == "ops-flow"
        assert out["flow_status"] == st.FLOW_STATUS_BOUND
        assert out["phases_created"] > 0
        assert len(out["phases"]) == out["phases_created"]
        assert [p["sequence"] for p in out["phases"]] == list(
            range(1, out["phases_created"] + 1)
        )

        story = flow_env.get_story(story_id)
        assert story.flow == "ops-flow"
        assert story.flow_status == st.FLOW_STATUS_BOUND
        # 阶段真的在库里（不是只在返回值里）
        assert len(flow_env.get_story_phases(story_id)) == out["phases_created"]

    def test_binding_history_is_auditable(self, flow_env):
        """绑定历史落库：谁绑的 / 为什么 / 怎么来的（``source=scanner``）。

        契约变更（R4/B3 来源口径）：本工具是**智能体工具通道**（代选/转述），不是
        人类在界面上直接指定 ⇒ 记 ``scanner``；``explicit`` 只留给人类/操作者
        显式指定的来源（如 CLI 配置的 cron job flow）。
        """
        from shepherd.flow import trigger as st

        story_id = _intake_flow().story_id
        _bind(story_id, "ops-flow", reason="人类选定")

        history = flow_env.list_flow_bindings(story_id)
        assert len(history) == 1
        last = history[-1]
        assert last["story_id"] == story_id
        assert last["flow"] == "ops-flow"
        assert last["reason"] == "人类选定"
        assert last["source"] == st.BIND_SOURCE_SCANNER

    def test_pending_story_can_bind_the_chosen_flow(self, flow_env):
        """多候选（``pending_selection``）→ 选定后同样经工具绑定。"""
        from shepherd.flow import trigger as st

        result = _intake_flow(matcher=lambda _t: ["coding-flow", "test-flow"])
        assert result.pending_flow_selection is True
        assert flow_env.get_story(result.story_id).flow == ""

        out = _bind(result.story_id, "test-flow")

        assert out["status"] == "bound"
        assert flow_env.get_story(result.story_id).flow == "test-flow"
        assert flow_env.get_story(result.story_id).flow_status == st.FLOW_STATUS_BOUND

    def test_no_manual_phase_creation_needed(self, flow_env):
        """验收 1 的否定式断言：绑定后阶段结构**当场可用**，不需要手工建 Phase。"""
        story_id = _intake_flow().story_id
        _bind(story_id, "coding-flow")

        phases = flow_env.get_story_phases(story_id)
        assert phases, "绑定后应已有阶段，『不再需要手工建 Phase』才算兑现"

        # 结构可推进：当前阶段可定位、可挂任务、可判定完成度
        current = flow_env.current_phase(story_id)
        assert current is not None and current.id == phases[0].id

        task = flow_env.create_task(phases[0].id, story_id, "执行第一步", sequence=1)
        assert [t.id for t in flow_env.get_phase_tasks(phases[0].id)] == [task.id]
        done, _missing = flow_env.check_phase_done(phases[0].id)
        assert done is False  # 结构已就位但未完成 —— 可以推进，不是空壳


# ══ 验收 2 · 幂等 ════════════════════════════════════════════════════


class TestIdempotency:
    def test_repeat_bind_creates_no_second_structure(self, flow_env):
        story_id = _intake_flow().story_id

        first = _bind(story_id, "ops-flow")
        assert first["status"] == "bound"
        count = first["phases_created"]

        second = _bind(story_id, "ops-flow")

        assert second["status"] == "unchanged"
        assert second["phases_created"] == 0
        assert second["flow"] == "ops-flow"
        # 库里仍然只有一套结构
        assert len(flow_env.get_story_phases(story_id)) == count

    def test_repeat_bind_does_not_duplicate_history(self, flow_env):
        """幂等命中不是新绑定 → 不重复写绑定历史（历史即审计，不能被稀释）。"""
        story_id = _intake_flow().story_id
        _bind(story_id, "ops-flow")
        assert len(flow_env.list_flow_bindings(story_id)) == 1

        out = _bind(story_id, "ops-flow")

        assert out["status"] == "unchanged"
        assert len(flow_env.list_flow_bindings(story_id)) == 1

    def test_phases_returned_on_idempotent_hit_are_live(self, flow_env):
        """幂等命中返回的是**库里现有**结构（不是空数组、不是模板副本）。"""
        story_id = _intake_flow().story_id
        _bind(story_id, "test-flow")

        out = _bind(story_id, "test-flow")

        live = flow_env.get_story_phases(story_id)
        assert [p["id"] for p in out["phases"]] == [p.id for p in live]
        assert [p["title"] for p in out["phases"]] == [p.title for p in live]


# ══ 验收 3 · 结构与流程模板一致 ══════════════════════════════════════


class TestPhaseStructureMatchesTemplate:
    @pytest.mark.parametrize("flow_name", ["coding-flow", "ops-flow", "test-flow"])
    def test_phases_match_flow_template(self, flow_env, flow_name):
        from shepherd.flow.templates import resolve_flow_phases

        expected = [title for title, _desc in resolve_flow_phases(flow_name)]
        assert expected, f"{flow_name} 应有阶段模板（测试前提）"

        story_id = _intake_flow().story_id
        out = _bind(story_id, flow_name)

        assert out["status"] == "bound"
        phases = flow_env.get_story_phases(story_id)
        assert [p.title for p in phases] == expected
        assert [p.sequence for p in phases] == list(range(1, len(expected) + 1))

    def test_known_flow_without_template_reports_honestly(self, flow_env, monkeypatch, sfb):
        """已知流程但无阶段模板 → 绑定成立并**显式说明**（不假装结构已就位）。"""
        from shepherd.flow import trigger as st

        monkeypatch.setattr(st, "known_flows", lambda: ["no-template-flow"])
        story_id = _intake_flow().story_id

        out = _bind(story_id, "no-template-flow")

        assert out["status"] == "bound_no_template"
        assert out["phases_created"] == 0
        assert out["phases"] == []
        # 绑定本身成立（流程名落地），只是没有模板可建
        assert flow_env.get_story(story_id).flow == "no-template-flow"
        assert flow_env.get_story(story_id).flow_status == st.FLOW_STATUS_BOUND


# ══ 四条边界 ═════════════════════════════════════════════════════════


class TestBoundaries:
    def test_missing_flow_is_rejected_and_nothing_written(self, flow_env, sfb):
        """边界 1 · 显式：不代替匹配 —— 缺 flow 直接拒绝，绝不「帮它挑一个」。"""
        story_id = _intake_flow().story_id

        out = json.loads(_run(sfb.handler("flow_bind", story_id=story_id, flow="   ")))

        assert out["status"] == "rejected"
        assert out["error"] == "flow_required"
        assert flow_env.get_story(story_id).flow == ""
        assert flow_env.list_flow_bindings(story_id) == []

    def test_missing_story_id_is_rejected(self, flow_env, sfb):
        out = json.loads(_run(sfb.handler("flow_bind", story_id="", flow="ops-flow")))

        assert out["status"] == "rejected"
        assert out["error"] == "story_id_required"

    def test_unknown_story_is_rejected(self, flow_env, sfb):
        out = json.loads(_run(sfb.handler("flow_bind", story_id="story-does-not-exist", flow="ops-flow")))

        assert out["status"] == "rejected"
        assert out["error"] == "not_found"

    def test_unknown_flow_is_rejected_with_candidates(self, flow_env, sfb):
        """边界 2 · 已知：未知流程名 → 拒绝 + 附可选清单（禁止凭空生成流程名）。"""
        story_id = _intake_flow().story_id

        out = json.loads(_run(sfb.handler("flow_bind", story_id=story_id, flow="made-up-flow")))

        assert out["status"] == "rejected"
        assert out["error"] == "flow_unknown"
        assert out["flow"] == "made-up-flow"
        assert "ops-flow" in out["known_flows"]
        assert flow_env.get_story(story_id).flow == ""
        assert flow_env.list_flow_bindings(story_id) == []

    def test_rules_unavailable_fails_closed(self, flow_env, monkeypatch, sfb):
        """边界 2 · fail-closed：规则集不可用 → 拒绝，而不是放行任意流程名。"""
        from shepherd.flow import trigger as st

        monkeypatch.setattr(st, "known_flows", lambda: [])
        story_id = _intake_flow().story_id

        out = json.loads(_run(sfb.handler("flow_bind", story_id=story_id, flow="ops-flow")))

        assert out["status"] == "rejected"
        assert out["error"] == "rules_unavailable"
        assert flow_env.get_story(story_id).flow == ""

    def test_conflicting_rebind_is_rejected(self, flow_env, sfb):
        """边界 4 · 不静默改绑：已有阶段 + 已绑另一流程 → 拒绝。"""
        from shepherd.flow import trigger as st

        story_id = _intake_flow().story_id
        _bind(story_id, "ops-flow")
        before = flow_env.get_story_phases(story_id)

        out = _bind(story_id, "coding-flow")

        assert out["status"] == "rejected"
        assert out["error"] == "flow_conflict"
        assert out["current_flow"] == "ops-flow"
        assert out["requested_flow"] == "coding-flow"
        # 原绑定与结构原封不动
        story = flow_env.get_story(story_id)
        assert story.flow == "ops-flow"
        assert story.flow_status == st.FLOW_STATUS_BOUND
        assert [p.id for p in flow_env.get_story_phases(story_id)] == [p.id for p in before]

    def test_unbound_story_without_phases_can_still_bind_other_flow(self, flow_env):
        """边界 4 的边界：只是「未绑定」（没有阶段）时，正常绑定不应被误判为冲突。"""
        story_id = _intake_flow().story_id
        out = _bind(story_id, "coding-flow")

        assert out["status"] == "bound"
        assert out["phases_created"] > 0

    def test_tool_never_accepts_auto_or_candidates(self, sfb):
        """有意不提供 · 工具只接受**确定值**：schema 里没有 auto/candidates/flow_matcher。"""
        props = sfb.STORY_TOOL_DEF["input_schema"]["properties"]
        # 合并后（§3.4）schema 承载六个动作的全部参数 ⇒ 只钉「flow_bind 三件套在场」
        # 与「模糊输入**不在场**」两面。
        assert {"story_id", "flow", "reason"} <= set(props)
        for forbidden in ("auto", "candidates", "flow_matcher"):
            assert forbidden not in props
        assert sfb.STORY_TOOL_DEF["input_schema"]["required"] == ["action"]
        # ↑ 契约变更（§3.4 合并）：schema 只能声明**选择器** ``action`` 为必填；
        #   「flow_bind 必须显式给 story_id + flow」由 handler 逐动作强制
        #   （见本文件上面两条 ``error == "flow_required"`` / ``"story_id_required"`` 用例）
        #   —— 判据没丢，只是入口从 schema 下移到 handler。


# ══ 验收 4 · 回归：飞书人类消息路径不变 ═══════════════════════════════


class TestHumanPathRegression:
    """人类路径（``_resolve_auto_story``）行为不变 —— 本工具不得接入它。"""

    def test_human_path_not_wired_to_bind_flow(self):
        """人类路径**没有**新增对机械写入原语的调用（否则就是隐式写入的第二条路）。"""
        src = RUN_FEISHU.read_text(encoding="utf-8")
        assert "bind_flow(" not in src, (
            "run_feishu 不应直接调用 bind_flow —— 人类路径保持既有行为，"
            '显式绑定走 story(action="flow_bind") 工具'
        )

    def test_resolve_auto_story_signature_unchanged(self):
        src = RUN_FEISHU.read_text(encoding="utf-8")
        assert "def _resolve_auto_story(run_flow_matches, text, user_id, chat_id)" in src
        assert (
            "story_id, story_confirm, story_is_new = _resolve_auto_story("
            "run_flow_matches, text, user_id, chat_id)"
        ) in src

    def test_tool_does_not_touch_human_path(self, sfb):
        """工具模块与人类路径**零耦合**：代码里不引用 ``_resolve_auto_story``。

        用 AST 判定而非文本匹配 —— 文档字符串里提到「问题出在
        ``run_feishu._resolve_auto_story``」是**说明**，不是耦合。
        """
        import ast as _ast

        tree = _ast.parse(Path(sfb.__file__).read_text(encoding="utf-8"))

        referenced: set[str] = set()
        imported: set[str] = set()
        for node in _ast.walk(tree):
            if isinstance(node, _ast.Name):
                referenced.add(node.id)
            elif isinstance(node, _ast.Attribute):
                referenced.add(node.attr)
            elif isinstance(node, _ast.ImportFrom):
                imported.add(node.module or "")
                imported.update(a.name for a in node.names)
            elif isinstance(node, _ast.Import):
                imported.update(a.name for a in node.names)

        assert "_resolve_auto_story" not in referenced
        assert not any("run_feishu" in m for m in imported)

    def test_gateway_only_aligns_locale(self):
        """网关对工具的引用限于「语言对齐」，不改变绑定行为。"""
        src = RUN_FEISHU.read_text(encoding="utf-8")
        assert "set_locale as story_set_locale" in src
        assert "story_set_locale(" in src


# ══ 契约与接线 ═══════════════════════════════════════════════════════


class TestWiring:
    def test_tool_registered_in_loop(self):
        src = LOOP.read_text(encoding="utf-8")
        assert "registry.register(STORY_TOOL_DEF)" in src

    def test_tool_def_shape(self, sfb):
        tool = sfb.STORY_TOOL_DEF
        assert tool["name"] == "story"
        assert callable(tool["handler"])
        assert tool["input_schema"]["type"] == "object"

    def test_tool_exported_from_tools_package(self):
        import shepherd.tools as tools

        assert "STORY_TOOL_DEF" in tools.__all__
        assert "story_set_locale" in tools.__all__
        assert tools.STORY_TOOL_DEF is not None

    def test_executable_through_registry(self, flow_env, registry):
        """可被智能体主动调用：经 ToolRegistry 走一遍真实调用链。"""
        from shepherd.flow import trigger as st
        from shepherd.tools import STORY_TOOL_DEF

        registry.register(STORY_TOOL_DEF)
        assert "story" in registry._tools

        story_id = _intake_flow().story_id
        raw = _run(registry.execute("story", {"action": "flow_bind", "story_id": story_id, "flow": "ops-flow"}))
        out = json.loads(raw)

        assert out["status"] == "bound"
        assert flow_env.get_story(story_id).flow == "ops-flow"
        assert flow_env.get_story(story_id).flow_status == st.FLOW_STATUS_BOUND

    def test_story_skill_documents_the_tool(self):
        """技能文档提到显式绑定工具 —— 智能体据此知道「不要手工建 Phase」。"""
        text = SKILL_MD.read_text(encoding="utf-8")
        assert 'issue(action="flow_bind"' in text

    def test_request_intake_prompt_points_at_tool(self):
        """流程待选时，吸入提示把智能体指向本工具（而不是手工建 Phase）。"""
        from shepherd.flow import trigger as st

        result = _intake_flow(matcher=lambda _t: ["coding-flow", "test-flow"])
        prompt = st.build_request_intake_prompt(result, title="多候选需求")

        assert "story(action='flow_bind')" in prompt
        assert "手工建 Phase" in prompt

    def test_unbound_intake_prompt_points_at_tool(self):
        """无候选（unbound，牧笛 request 最常见的形态）时同样指向本工具。

        否则「不要臆造流程名」会被读成「只能手工建 Phase」—— 这正是本次要堵的洞。
        """
        from shepherd.flow import trigger as st

        result = _intake_flow()  # 无候选 → unbound
        assert result.flow_status == st.FLOW_STATUS_UNBOUND
        prompt = st.build_request_intake_prompt(result, title="无匹配需求")

        assert "story(action='flow_bind')" in prompt
        assert "不要手工建 Phase" in prompt

    @pytest.mark.parametrize("lang", _TEXT_TOOLS)
    @pytest.mark.parametrize("key", _LOCALE_KEYS)
    def test_locale_keys_present(self, lang, key):
        """双语齐备：缺 key 时 ``LocaleManager.t`` 会返回 key 名本身（视为缺失）。"""
        from shepherd.locales import LocaleManager

        text = LocaleManager(lang).t(f"story_flow_bind.{key}", flow="f", story_id="s", count=1, current="c", known="k")
        assert text and text != f"story_flow_bind.{key}"

    def test_reject_payloads_are_json(self, flow_env, sfb):
        """拒绝路径同样返回结构化 JSON（可被调用方机械判定，不用解析自然语言）。"""
        out = json.loads(_run(sfb.handler("flow_bind", story_id="", flow="")))
        assert set(out) >= {"status", "error", "message"}
        assert out["status"] == "rejected"
