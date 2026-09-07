"""自动创建 Story 支持所有 Flow + Flow Selector 补全测试。

修复「维护类 Story 被误绑 coding-flow，ops-flow 不可达」
验证三个证据：
1. run_feishu.py 自动创建分支写死只认 coding-flow → ops-flow 唯一命中不自动建 Story
2. Flow Selector 可选列表遗漏 ops-flow/create-flow → Agent 看不到维护选项
3. 多命中反问列表按命中动态生成（含 ops-flow 即可选）→ 保持反问 + 列表完整

覆盖：
- AUTO_STORY_FLOWS 集合（6 个流程型 Flow；不含工具型 RUN_FLOW / INJECT_SKILL）
- _resolve_auto_story：唯一命中 ops-flow/coding-flow → 自动创建 + 绑定会话
- _resolve_auto_story：唯一命中工具型 Flow / 多命中 / 已有会话 Story → 不重复创建
- FLOW_SELECTOR_OPTIONS：含 ops-flow/create-flow 完整列表
- _build_flow_selection_prompt：多命中含 ops-flow → 反问列表含 ops-flow
- _process_message 源码断言：自动创建走 _resolve_auto_story + 注入条件用 AUTO_STORY_FLOWS
  + Flow Selector 用 FLOW_SELECTOR_OPTIONS

背景: run_feishu.py 模块级有重依赖（LLM / MemoryGate / WS Client），import 会超时，
因此这里用 AST 只提取被测函数/常量，避免触发网关启动。
"""
import ast
from pathlib import Path

from shepherd.gateway.flow_enforcer import Action, FlowEnforcer, FlowMatch, FlowRule

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


# ── AST 提取辅助 · AST extraction helpers ─────────────────────────────

def _extract_function(name: str, extra_ns: dict | None = None):
    """从 run_feishu.py 源码提取指定函数定义，返回可调用的函数对象。"""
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


def _extract_const(name: str):
    """从 run_feishu.py 源码提取模块级常量值。

    自 triggers 自声明 + 技能索引机制落地后 AUTO_STORY_FLOWS / FLOW_SELECTOR_OPTIONS 由
    ``enforcer``（模块级 FlowEnforcer 实例）派生——exec 求值时注入真实
    FlowEnforcer，保证「派生一致（无手工同步）」可被断言。
    """
    for node in TREE.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == name:
                    try:
                        return ast.literal_eval(node.value)
                    except (ValueError, SyntaxError):
                        # 派生表达式（frozenset(enforcer.auto_story_flows) /
                        # enforcer.build_flow_selector_options()）：exec 求值
                        ns = {"frozenset": frozenset, "enforcer": FlowEnforcer()}
                        exec(compile(ast.Module(body=[node], type_ignores=[]), f"<rf:{name}>", "exec"), ns)
                        return ns[name]
    raise NameError(f"constant {name} not found in {RUN_FEISHU}")


def _make_match(target: str, action: Action = Action.RUN_FLOW, desc: str = "") -> FlowMatch:
    rule = FlowRule(
        pattern=__import__("re").compile(r"x"),
        action=action,
        target=target,
        description=desc or f"{action.name}: {target}",
    )
    return FlowMatch(rule=rule, matched_text="x")


# ── AUTO_STORY_FLOWS 集合 · Auto-Story flow set ───────────────────────

class TestAutoStoryFlows:
    def test_contains_all_process_flows(self):
        """6 个流程型 Flow 全在集合内（coding-flow 回归 + ops-flow/create-flow 可达）。

        派生一致（无手工同步）：模块常量 == 默认 enforcer 的 auto_story 投影。
        """
        flows = _extract_const("AUTO_STORY_FLOWS")
        for flow in [
            "coding-flow",
            "ops-flow",
            "create-flow",
            "bug-fix-flow",
            "test-flow",
            "prototype-flow",
        ]:
            assert flow in flows, f"missing {flow} in AUTO_STORY_FLOWS"
        assert flows == frozenset(FlowEnforcer().auto_story_flows)

    def test_excludes_tool_type_run_flows(self):
        """工具型 RUN_FLOW（一次性动作，无 Story 跟踪）不在集合内。"""
        flows = _extract_const("AUTO_STORY_FLOWS")
        for tool_flow in [
            "shared-memory-write-flow",
            "shared-memory-read-flow",
            "memory-confirm-flow",
            "create-feishu-doc-flow",
            "kanban-create-task-flow",
            "code-review-flow",
            "architecture-review-flow",
        ]:
            assert tool_flow not in flows, f"{tool_flow} should not auto-create Story"

    def test_excludes_inject_skills(self):
        """INJECT_SKILL 目标不在此集合（shepherd-story/example-wiki-guide 等）。"""
        flows = _extract_const("AUTO_STORY_FLOWS")
        assert "shepherd-story" not in flows
        assert "example-wiki-guide" not in flows


# ── _resolve_auto_story · 自动创建决策（v2: 返回 (story_id, confirm)）───────────────

class TestResolveAutoStory:
    def _make_resolver(self, session_story="", session_status=None, ensure_result="story-X"):
        """构造 _resolve_auto_story 可调用对象（AST 提取 + fake 依赖）。

        session_status: None + session_story 非空 → Story 不存在（悬空绑定）；
                        指定 → 该状态的 Story；默认无 session_story → 无绑定。
        """
        from types import SimpleNamespace
        calls = {"ensure": 0, "bind": [], "unbind": 0, "flow_names": []}

        def _fake_get_session_story(chat_id, user_id):
            return session_story

        def _fake_get_story_opt(story_id):
            if not session_story:
                return None
            if session_status is None:
                # 悬空绑定：DB 里没有该 Story
                return None
            return SimpleNamespace(id=story_id, status=session_status)

        def _fake_ensure_story(title_hint, user_id, chat_id, flow_name=""):
            calls["ensure"] += 1
            calls["flow_names"].append(flow_name)
            return ensure_result

        def _fake_bind_session_story(chat_id, user_id, story_id):
            calls["bind"].append((chat_id, user_id, story_id))

        def _fake_unbind_session_story(chat_id, user_id):
            calls["unbind"] += 1
            return session_story

        def _fake_ensure_and_bind(text, user_id, chat_id, flow_name=""):
            sid = _fake_ensure_story(text, user_id, chat_id, flow_name=flow_name)
            if sid:
                _fake_bind_session_story(chat_id, user_id, sid)
            return sid

        flow_db_ns = SimpleNamespace(get_story_opt=_fake_get_story_opt)

        fn = _extract_function("_resolve_auto_story", {
            "Action": Action,
            "AUTO_STORY_FLOWS": _extract_const("AUTO_STORY_FLOWS"),
            "_get_session_story": _fake_get_session_story,
            "_ensure_story": _fake_ensure_story,
            "_bind_session_story": _fake_bind_session_story,
            "_unbind_session_story": _fake_unbind_session_story,
            "_ensure_and_bind": _fake_ensure_and_bind,
            "flow_db": flow_db_ns,
        })
        return fn, calls

    def test_unique_ops_flow_auto_creates_story(self):
        """唯一命中 ops-flow（如「帮我清理一下遗留数据」）→ 自动创建 Story 并绑定会话。"""
        fn, calls = self._make_resolver()
        story_id, confirm, is_new = fn([_make_match("ops-flow")], "帮我清理一下遗留数据", "u1", "c1")
        assert story_id == "story-X"
        assert confirm is False
        assert is_new is True
        assert calls["ensure"] == 1
        assert calls["bind"] == [("c1", "u1", "story-X")]

    def test_auto_create_passes_flow_name(self):
        """自动创建时把 fm0.rule.target 作为 flow_name 传给 _ensure_and_bind（建 Phase）。"""
        fn, calls = self._make_resolver()
        fn([_make_match("test-flow")], "我们来做一下测试", "u1", "c1")
        assert calls["flow_names"] == ["test-flow"]
        fn([_make_match("ops-flow")], "清理一下", "u1", "c1")
        assert calls["flow_names"] == ["test-flow", "ops-flow"]

    def test_unique_coding_flow_auto_creates_story(self):
        """唯一命中 coding-flow → 自动创建 Story（回归：原有行为保持）。"""
        fn, calls = self._make_resolver()
        story_id, confirm, is_new = fn([_make_match("coding-flow")], "开发一个功能", "u1", "c1")
        assert story_id == "story-X"
        assert confirm is False
        assert is_new is True
        assert calls["ensure"] == 1
        assert calls["bind"] == [("c1", "u1", "story-X")]

    def test_unique_create_flow_auto_creates_story(self):
        """唯一命中 create-flow → 自动创建 Story。"""
        fn, calls = self._make_resolver()
        story_id, confirm, is_new = fn([_make_match("create-flow")], "新建一个流程", "u1", "c1")
        assert story_id == "story-X"
        assert confirm is False
        assert is_new is True
        assert calls["ensure"] == 1

    def test_unique_tool_flow_no_auto_story(self):
        """唯一命中工具型 RUN_FLOW（shared-memory-write-flow）→ 不自动创建。"""
        fn, calls = self._make_resolver()
        story_id, confirm, is_new = fn([_make_match("shared-memory-write-flow")], "写入共享记忆", "u1", "c1")
        assert story_id == ""
        assert confirm is False
        assert is_new is False
        assert calls["ensure"] == 0
        assert calls["bind"] == []

    def test_unique_architecture_review_no_auto_story(self):
        """唯一命中 architecture-review-flow（只分析不修改）→ 不自动创建。"""
        fn, calls = self._make_resolver()
        story_id, confirm, is_new = fn([_make_match("architecture-review-flow")], "架构巡检一下", "u1", "c1")
        assert story_id == ""
        assert confirm is False
        assert is_new is False
        assert calls["ensure"] == 0

    def test_multi_flow_no_auto_story(self):
        """多 RUN_FLOW 命中（如「创建一个Story+维护+删除」命中 test/ops/coding）→ 不自动创建，交反问。"""
        fn, calls = self._make_resolver()
        matches = [
            _make_match("test-flow"),
            _make_match("ops-flow"),
            _make_match("coding-flow"),
        ]
        story_id, confirm, is_new = fn(matches, "创建一个Story 维护 删除", "u1", "c1")
        assert story_id == ""
        assert confirm is False
        assert is_new is False
        assert calls["ensure"] == 0

    def test_inject_skill_only_no_auto_story(self):
        """仅 INJECT_SKILL 命中（无 RUN_FLOW）→ 不自动创建。"""
        fn, calls = self._make_resolver()
        matches = [_make_match("shepherd-story", Action.INJECT_SKILL)]
        story_id, confirm, is_new = fn(matches, "查看我的 Story", "u1", "c1")
        assert story_id == ""
        assert confirm is False
        assert is_new is False
        assert calls["ensure"] == 0

    def test_existing_session_story_reused(self):
        """会话已绑定未完成 Story（open/in_progress）→ 复用，不重复创建。"""
        fn, calls = self._make_resolver(session_story="story-OLD", session_status="in_progress")
        story_id, confirm, is_new = fn([_make_match("ops-flow")], "清理遗留数据", "u1", "c1")
        assert story_id == "story-OLD"
        assert confirm is False
        assert is_new is False
        assert calls["ensure"] == 0
        assert calls["bind"] == []

    def test_done_focus_new_flow_returns_confirm_signal(self):
        """核心：焦点 Story done + 新 Flow 唯一命中 → 不自动建/不复用，返回确认信号。"""
        fn, calls = self._make_resolver(session_story="story-DONE", session_status="done")
        story_id, confirm, is_new = fn([_make_match("coding-flow")], "写一个新功能", "u1", "c1")
        assert story_id == ""
        assert confirm is True
        assert is_new is False
        assert calls["ensure"] == 0
        assert calls["bind"] == []
        assert calls["unbind"] == 0

    def test_done_focus_no_new_flow_no_confirm(self):
        """焦点 done 但消息不是新 Flow 命中 → 无确认信号（继续讨论场景，_resolve 直接放行）。"""
        fn, calls = self._make_resolver(session_story="story-DONE", session_status="done")
        # 非流程型 Flow（INJECT_SKILL）命中
        matches = [_make_match("shepherd-story", Action.INJECT_SKILL)]
        story_id, confirm, is_new = fn(matches, "复盘一下", "u1", "c1")
        assert story_id == ""
        assert confirm is False
        assert is_new is False
        assert calls["ensure"] == 0

    def test_archived_focus_unbinds_and_creates_new(self):
        """焦点 archived（防御路径）→ 解绑 + 自动创建新 Story。"""
        fn, calls = self._make_resolver(session_story="story-ARCH", session_status="archived")
        story_id, confirm, is_new = fn([_make_match("ops-flow")], "清理数据", "u1", "c1")
        assert story_id == "story-X"
        assert confirm is False
        assert is_new is True
        assert calls["unbind"] == 1
        assert calls["ensure"] == 1
        assert calls["bind"] == [("c1", "u1", "story-X")]

    def test_dangling_binding_creates_new(self):
        """绑定悬空（DB 无此 Story）→ 解绑 + 自动创建新 Story。"""
        fn, calls = self._make_resolver(session_story="story-GONE")
        story_id, confirm, is_new = fn([_make_match("ops-flow")], "清理数据", "u1", "c1")
        assert story_id == "story-X"
        assert confirm is False
        assert is_new is True
        assert calls["unbind"] == 1
        assert calls["ensure"] == 1
        assert calls["bind"] == [("c1", "u1", "story-X")]

    def test_ensure_failure_returns_empty(self):
        """_ensure_story 返回空 → 返回空且不绑定。"""
        fn, calls = self._make_resolver(ensure_result="")
        story_id, confirm, is_new = fn([_make_match("ops-flow")], "清理遗留数据", "u1", "c1")
        assert story_id == ""
        assert confirm is False
        assert is_new is False
        assert calls["ensure"] == 1
        assert calls["bind"] == []


# ── FLOW_SELECTOR_OPTIONS · 可选 Flow 列表 ────────────────────────────

class TestFlowSelectorOptions:
    def test_contains_ops_flow(self):
        """列表含 ops-flow（运维维护）— 修复 Agent 看不到维护选项。"""
        opts = _extract_const("FLOW_SELECTOR_OPTIONS")
        assert "ops-flow" in opts
        assert "运维" in opts

    def test_contains_create_flow(self):
        """列表含 create-flow（新建流程）。"""
        opts = _extract_const("FLOW_SELECTOR_OPTIONS")
        assert "create-flow" in opts
        assert ("新建" in opts or "新增" in opts)

    def test_contains_all_flows(self):
        """完整列表：coding/prototype/architecture/test/bug-fix 都在。"""
        opts = _extract_const("FLOW_SELECTOR_OPTIONS")
        for flow in [
            "coding-flow", "ops-flow", "create-flow",
            "prototype-flow", "architecture-review-flow",
            "test-flow", "bug-fix-flow",
        ]:
            assert flow in opts, f"missing {flow} in selector options"


# ── _build_flow_selection_prompt · 多命中反问列表 ─────────────────────

class TestFlowSelectionPrompt:
    def test_prompt_includes_ops_flow(self):
        """多命中含 ops-flow → 反问列表含 ops-flow（Agent 可选择维护）。"""
        fn = _extract_function("_build_flow_selection_prompt")
        matches = [
            _make_match("test-flow", desc="测试验证流程 — 只验证不改"),
            _make_match("ops-flow", desc="运维维护流程 — 准备→执行→汇报"),
            _make_match("coding-flow", desc="编程流程 — 5 阶段"),
        ]
        prompt = fn(matches)
        assert "ops-flow" in prompt
        assert "coding-flow" in prompt
        assert "test-flow" in prompt
        assert "多个可能的 Flow" in prompt
        assert "反问" in prompt

    def test_prompt_order_matches_hits(self):
        """反问列表顺序与命中顺序一致（1. test-flow 2. ops-flow 3. coding-flow）。"""
        fn = _extract_function("_build_flow_selection_prompt")
        matches = [
            _make_match("test-flow", desc="测试"),
            _make_match("ops-flow", desc="运维"),
        ]
        prompt = fn(matches)
        assert prompt.index("1. test-flow") < prompt.index("2. ops-flow")


# ── _process_message 源码断言 · Source wiring assertions ──────────────

def _process_message_source() -> str:
    proc = next(
        n for n in TREE.body
        if isinstance(n, ast.FunctionDef) and n.name == "_process_message"
    )
    src = ast.get_source_segment(SOURCE, proc)
    assert src is not None, "_process_message source not found"
    return src


class TestProcessMessageWiring:
    def test_auto_create_uses_resolve_auto_story(self):
        """自动创建分支调用 _resolve_auto_story（而非内联只认 coding-flow）。"""
        src = _process_message_source()
        assert "story_id, story_confirm, story_is_new = _resolve_auto_story(run_flow_matches, text, user_id, chat_id)" in src
        # 旧内联分支应已删除：不再有「== \"coding-flow\"」的自动创建判断
        assert 'run_flow_matches[0].rule.target == "coding-flow"' not in src

    def test_auto_created_notification_wired(self):
        """自动新建（is_new=True）→ 框架层第一时间发消息告知用户（不依赖 agent 自觉）。"""
        src = _process_message_source()
        assert "if story_is_new and story_id:" in src
        assert "_notify_story_auto_created(chat_id, story_id)" in src

    def test_inject_context_uses_auto_story_flows(self):
        """_inject_flow_context 注入条件用 AUTO_STORY_FLOWS（coding-flow/ops-flow 都注入）。"""
        src = _process_message_source()
        assert "story_id and fm.rule.target in AUTO_STORY_FLOWS" in src
        # 旧条件只认 coding-flow 应已删除
        assert 'fm.rule.target == "coding-flow" and story_id' not in src

    def test_selector_uses_constant(self):
        """Flow Selector 使用 FLOW_SELECTOR_OPTIONS 常量（不再内联遗漏列表）。"""
        src = _process_message_source()
        assert "{FLOW_SELECTOR_OPTIONS}" in src
        # 旧内联列表（缺 ops-flow/create-flow）应已删除
        assert "可选 Flow：coding-flow（编程）、prototype-flow" not in src
