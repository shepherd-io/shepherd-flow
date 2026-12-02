"""Hook 模式测试：关键词命中不自动创建需求。

背景（用户裁定 2026-12-02）：语义识别不可能穷尽，关键词命中只应作为线索，
由大模型结合上下文判断是否真的创建需求。旧的「唯一命中即自动建 Story」路径
（含归档焦点/多命中容器保险/业务线漏命中裸建）已全部改为 hook 提醒。
"""
import ast
import re
from pathlib import Path

from shepherd.gateway.flow_enforcer import Action, FlowEnforcer, FlowMatch, FlowRule

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def _extract_function(name: str, extra_ns: dict | None = None):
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
    for node in TREE.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == name:
                    try:
                        return ast.literal_eval(node.value)
                    except (ValueError, SyntaxError):
                        ns = {"frozenset": frozenset, "enforcer": FlowEnforcer()}
                        exec(compile(ast.Module(body=[node], type_ignores=[]),
                                     f"<rf:{name}>", "exec"), ns)
                        return ns[name]
    raise NameError(f"constant {name} not found")


def _match(target: str, matched_text: str = "x", desc: str = "") -> FlowMatch:
    rule = FlowRule(
        pattern=re.compile(r"x"),
        action=Action.RUN_FLOW,
        target=target,
        description=desc or target,
    )
    return FlowMatch(rule=rule, matched_text=matched_text, span=(0, len(matched_text)))


def _resolver(session_story: str = "", session_status: str | None = None):
    from types import SimpleNamespace

    calls = {"unbind": 0}

    def _get_session_story(chat_id, user_id):
        return session_story

    def _get_story_opt(story_id):
        if not session_story or session_status is None:
            return None
        return SimpleNamespace(id=story_id, status=session_status)

    def _unbind(chat_id, user_id):
        calls["unbind"] += 1
        return session_story

    fn = _extract_function("_resolve_auto_story", {
        "Action": Action,
        "AUTO_STORY_FLOWS": _extract_const("AUTO_STORY_FLOWS"),
        "_get_session_story": _get_session_story,
        "_unbind_session_story": _unbind,
        "flow_db": SimpleNamespace(
            get_story_opt=_get_story_opt, get_issue_opt=_get_story_opt
        ),
    })
    return fn, calls


class TestResolveNoAutoCreate:
    def test_no_focus_no_create(self):
        fn, calls = _resolver()
        assert fn([_match("ops-flow")], "帮我归档这个需求", "u1", "c1") == ("", False, False)
        assert calls["unbind"] == 0

    def test_open_focus_reused(self):
        fn, calls = _resolver("story-OPEN", "in_progress")
        assert fn([_match("ops-flow")], "清理", "u1", "c1") == ("story-OPEN", False, False)

    def test_resolved_focus_only_confirm(self):
        fn, _ = _resolver("story-RES", "resolved")
        assert fn([_match("ops-flow")], "清理", "u1", "c1") == ("", True, False)

    def test_resolved_focus_multi_hit_does_not_confirm_first(self):
        """完成态焦点 + 多流程命中：不能替用户选第一个去确认开新。"""
        fn, _ = _resolver("story-RES", "resolved")
        matches = [_match("coding-flow"), _match("ops-flow")]
        assert fn(matches, "开新任务", "u1", "c1") == ("", False, False)

    def test_done_focus_only_confirm(self):
        fn, _ = _resolver("story-DONE", "done")
        assert fn([_match("ops-flow")], "清理", "u1", "c1") == ("", True, False)

    def test_archived_focus_unbind_no_create(self):
        fn, calls = _resolver("story-ARCH", "archived")
        assert fn([_match("ops-flow")], "归档", "u1", "c1") == ("", False, False)
        assert calls["unbind"] == 1

    def test_dangling_focus_unbind_no_create(self):
        fn, calls = _resolver("story-GONE")
        assert fn([_match("ops-flow")], "归档", "u1", "c1") == ("", False, False)
        assert calls["unbind"] == 1

    def test_multi_hit_no_container(self):
        fn, _ = _resolver()
        matches = [_match("coding-flow"), _match("ops-flow"), _match("test-flow")]
        assert fn(matches, "创建并测试", "u1", "c1") == ("", False, False)

    def test_tool_flow_untouched(self):
        fn, _ = _resolver()
        assert fn([_match("shared-memory-write-flow")], "写记忆", "u1", "c1") == ("", False, False)


class TestHookPrompt:
    def _prompt(self, matches):
        helper = _extract_function("_flow_summary_for_hook")
        return _extract_function(
            "_build_story_hook_prompt", {"_flow_summary_for_hook": helper}
        )(matches)

    def test_prompt_says_not_created(self):
        prompt = self._prompt([
            _match("ops-flow", matched_text="归档", desc="运维 — 清理"),
        ])
        assert "系统未创建需求" in prompt
        assert "不要因为关键词命中就直接创建需求" in prompt
        assert "issue(action='create'" in prompt
        assert "归档 / 删除 / 查看" in prompt
        assert "ops-flow" in prompt

    def test_prompt_lists_candidates(self):
        prompt = self._prompt([
            _match("coding-flow", desc="编程 — 5 阶段"),
            _match("test-flow", desc="测试"),
        ])
        assert "coding-flow" in prompt and "test-flow" in prompt

    def test_single_candidate_includes_flow_summary(self):
        """唯一且强信号 → 明确匹配，并把 SKILL.md 的流程摘要交给模型。"""
        desc = "5 阶段编程管线 · 对齐→规划→分解→TDD→交接。"
        prompt = self._prompt([
            _match("coding-flow", matched_text="实现", desc=desc),
        ])
        assert "明确匹配" in prompt
        assert "流程摘要" in prompt
        assert desc in prompt
        assert "同时创建需求单与该 Flow 的实例/阶段" in prompt
        assert "不要先建裸需求再 `flow_bind`" in prompt

    def test_multi_candidate_asks_before_create(self):
        """多候选 → 不能视为明确匹配，先与人类核对，不能先建单。"""
        prompt = self._prompt([
            _match("coding-flow", desc="编程 — 5 阶段"),
            _match("ops-flow", desc="运维 — 清理"),
        ])
        assert "不能视为明确匹配" in prompt
        assert "先不要创建任何需求" in prompt
        assert "这次要按哪个 Flow" in prompt
        assert "用户确认后再创建" in prompt

    def test_weak_single_candidate_is_not_clear(self):
        """唯一弱信号（low_confidence）也不算明确匹配，必须先问。"""
        m = _match("ops-flow", matched_text="归档", desc="运维 — 清理")
        m.low_confidence = True
        prompt = self._prompt([m])
        assert "不能视为明确匹配" in prompt
        assert "先不要创建任何需求" in prompt


def _function_source(name: str) -> str:
    node = next(
        (n for n in ast.walk(TREE) if isinstance(n, ast.FunctionDef) and n.name == name),
        None,
    )
    assert node is not None
    return ast.get_source_segment(SOURCE, node) or ""


class TestWiring:
    def test_process_message_uses_hook(self):
        src = _function_source("_process_message")
        assert "story_hook_matches" in src
        assert "_build_story_hook_prompt(story_hook_matches)" in src
        assert "_notify_story_auto_created(chat_id, story_id)" not in src

    def test_business_line_no_bare_container(self):
        src = _function_source("_business_line_path")
        assert '_ensure_story(text, user_id, chat_id, flow_name="")' not in src

    def test_completion_no_delivery_card(self):
        """完成只发验收卡，不再发交付侧「等待验收」生命周期卡。"""
        import inspect

        from shepherd.tools import issue_flow as issue_flow_tool

        src = inspect.getsource(issue_flow_tool.complete_handler)
        assert '_notify("completed"' not in src
