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
import json
from pathlib import Path

import pytest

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
    # 依赖注入：Flow 摘要 helper 与目标函数同文件，AST 抽取不会自动带上。
    helper = next(
        (n for n in TREE.body
         if isinstance(n, ast.FunctionDef) and n.name == "_flow_summary_for_hook"),
        None,
    )
    if helper is not None and name != "_flow_summary_for_hook":
        exec(compile(ast.Module(body=[helper], type_ignores=[]),
                     "<rf:_flow_summary_for_hook>", "exec"), ns)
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


def _extract_assign(name: str):
    """提取模块级赋值（含正则常量等非字面量）—— R2/R3 确认闸门常量用。"""
    for node in TREE.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == name:
                    ns = {"re": __import__("re")}
                    try:
                        return ast.literal_eval(node.value)
                    except (ValueError, SyntaxError):
                        exec(compile(ast.Module(body=[node], type_ignores=[]),
                                     f"<rf:{name}>", "exec"), ns)
                        return ns[name]
    raise NameError(f"assignment {name} not found in {RUN_FEISHU}")


def _make_match(
    target: str,
    action: Action = Action.RUN_FLOW,
    desc: str = "",
    matched_text: str = "x",
    span: tuple[int, int] = (0, 0),
    masked: bool = False,
) -> FlowMatch:
    """构造 FlowMatch。

    R2/R3 确认闸门读 ``matched_text`` / ``span`` / ``proper_noun_masked``：
    默认值（"x" / (0,0) / False）代表**无法判定置信** ⇒ 走「裸容器 + 反问」；
    要测高置信直通，就传**真实形状**（原文切片 + 区间）。
    """
    rule = FlowRule(
        pattern=__import__("re").compile(r"x"),
        action=action,
        target=target,
        description=desc or f"{action.name}: {target}",
    )
    return FlowMatch(rule=rule, matched_text=matched_text, span=span,
                     proper_noun_masked=masked)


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

@pytest.mark.skip(reason="auto-create 已改为 hook 模式；新契约见 tests/test_story_hook_mode.py")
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

        flow_db_ns = SimpleNamespace(get_story_opt=_fake_get_story_opt, get_issue_opt=_fake_get_story_opt)

        # R2/R3 确认闸门：注入**真函数 + 真常量**（不 stub —— stub 会让
        # 「闸门实现写错」这种情况测试仍然全绿）
        gate_fn = _extract_function("_is_high_confidence_auto_match", {
            "_OBJECT_CONTINUATION_WORDS": _extract_assign("_OBJECT_CONTINUATION_WORDS"),
            "_OBJECT_TAIL_WINDOW": _extract_assign("_OBJECT_TAIL_WINDOW"),
            "_CREATE_VERB_PREFIX_RE": _extract_assign("_CREATE_VERB_PREFIX_RE"),
            "_EXPLICIT_FLOW_REQUEST_RE": _extract_assign("_EXPLICIT_FLOW_REQUEST_RE"),
        })

        fn = _extract_function("_resolve_auto_story", {
            "Action": Action,
            "_is_high_confidence_auto_match": gate_fn,
            "AUTO_STORY_FLOWS": _extract_const("AUTO_STORY_FLOWS"),
            "_get_session_story": _fake_get_session_story,
            "_ensure_story": _fake_ensure_story,
            "_bind_session_story": _fake_bind_session_story,
            "_unbind_session_story": _fake_unbind_session_story,
            "_ensure_and_bind": _fake_ensure_and_bind,
            "flow_db": flow_db_ns,
        })
        return fn, calls

    def test_unique_flow_low_confidence_creates_bare_container(self):
        """唯一命中但**无法判定置信** → 裸容器 + 反问（R2/R3 确认闸门默认档）。

        契约变更（旧行为）：唯一命中一律按模板建全套 Phase + 直接注入流程指令。
        现在默认只建**裸 Story 容器**（flow_name=""）+ confirm=True 反问 ——
        「越确信越自动」成立，但模式匹配本身只是猜测，零确认路径正是误判成本最高的路径。
        """
        fn, calls = self._make_resolver()
        story_id, confirm, is_new = fn([_make_match("ops-flow")], "帮我清理一下遗留数据", "u1", "c1")
        assert story_id == "story-X"
        assert confirm is True                      # 本轮只反问，不注入流程指令
        assert is_new is True
        assert calls["ensure"] == 1
        assert calls["flow_names"] == [""]           # 裸容器：不建 Phase
        assert calls["bind"] == [("c1", "u1", "story-X")]

    def test_high_confidence_unique_flow_passes_flow_name(self):
        """高置信（明确动词＋明确宾语、无专名遮蔽）→ 直通全套：flow_name=target（建 Phase）。"""
        fn, calls = self._make_resolver()
        text = "帮我新建一个智能体"
        story_id, confirm, is_new = fn(
            [_make_match("create-agent-flow", matched_text="新建一个智能体", span=(2, 9))],
            text, "u1", "c1",
        )
        assert story_id == "story-X"
        assert confirm is False                     # 高置信：不需要反问
        assert is_new is True
        assert calls["flow_names"] == ["create-agent-flow"]
        # 用户**显式**说「创建 X 流程」⇒ 效率补偿，同样直通
        text2 = "按 create-agent-flow 流程创建一只智能体"
        hit = "创建一只智能体"
        fn(
            [_make_match("create-agent-flow", matched_text=hit,
                         span=(text2.index(hit), text2.index(hit) + len(hit)))],
            text2, "u1", "c1",
        )
        assert calls["flow_names"] == ["create-agent-flow", "create-agent-flow"]

    def test_low_confidence_attributive_object_stays_bare(self):
        """② 明确名词宾语不成立（目标词只是定语）→ 裸容器 + 反问，不建 Phase。

        「新建一个智能体**项目**」的宾语是「项目」，不是智能体 ⇒ 不直通全套。
        """
        fn, calls = self._make_resolver()
        text = "新建一个智能体项目"
        story_id, confirm, is_new = fn(
            [_make_match("create-agent-flow", matched_text="新建一个智能体", span=(0, 7))],
            text, "u1", "c1",
        )
        assert story_id == "story-X"
        assert confirm is True
        assert is_new is True
        assert calls["flow_names"] == [""]

    def test_low_confidence_masked_proper_noun_stays_bare(self):
        """① 专名遮蔽参与判定（消息里有团队专名）→ 裸容器 + 反问。"""
        fn, calls = self._make_resolver()
        text = "牧羊人智能体框架上线了，帮我新建一个智能体"
        story_id, confirm, is_new = fn(
            [_make_match("create-agent-flow",
                         matched_text="新建一个智能体", span=(14, 21), masked=True)],
            text, "u1", "c1",
        )
        assert story_id == "story-X"
        assert confirm is True
        assert calls["flow_names"] == [""]

    def test_unique_coding_flow_respects_gate(self):
        """coding-flow 唯一命中同样先过闸门（无法判定置信 → 裸容器 + 反问）。"""
        fn, calls = self._make_resolver()
        story_id, confirm, is_new = fn([_make_match("coding-flow")], "开发一个功能", "u1", "c1")
        assert story_id == "story-X"
        assert confirm is True
        assert is_new is True
        assert calls["ensure"] == 1
        assert calls["flow_names"] == [""]
        assert calls["bind"] == [("c1", "u1", "story-X")]

    def test_unique_create_flow_respects_gate(self):
        """create-flow 唯一命中同样先过闸门（回归：容器仍照建，只是不建 Phase）。

        注意「新建一个流程」这类**显式点名流程**的措辞走的是效率补偿（直通），
        故此处用不含「…流程」显式请求的措辞以覆盖默认档。
        """
        fn, calls = self._make_resolver()
        story_id, confirm, is_new = fn([_make_match("create-flow")], "把流程固化下来", "u1", "c1")
        assert story_id == "story-X"
        assert confirm is True
        assert is_new is True
        assert calls["ensure"] == 1
        assert calls["flow_names"] == [""]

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

    def test_multi_flow_creates_bare_story(self):
        """多 RUN_FLOW 命中（容器保险）→ 机制层裸建 Story。

        多命中（如「创建一个 agent」命中 coding/create-agent，或 test/ops/coding 三命中）
        → 不再交反问裸奔：先建 flow_name=\"\" 的裸 Story（无 Flow 模板 Phase）并绑定会话焦点，
        返回 story_id。Flow 选择由 flow-selector / user 前缀选择 prompt 引导。
        """
        fn, calls = self._make_resolver()
        matches = [
            _make_match("test-flow"),
            _make_match("ops-flow"),
            _make_match("coding-flow"),
        ]
        story_id, confirm, is_new = fn(matches, "创建一个Story 维护 删除", "u1", "c1")
        assert story_id == "story-X"
        assert confirm is False
        assert is_new is True
        assert calls["ensure"] == 1
        # 裸建：flow_name 为空（不按任何 Flow 模板建 Phase）
        assert calls["flow_names"] == [""]
        assert calls["bind"] == [("c1", "u1", "story-X")]

    def test_multi_flow_auto_and_tool_creates_bare(self):
        """多命中 = 流程型 + 工具型混合 → 仍裸建容器（有流程型候选 = 执行任务）。"""
        fn, calls = self._make_resolver()
        matches = [
            _make_match("coding-flow"),
            _make_match("shared-memory-write-flow"),
        ]
        story_id, confirm, is_new = fn(matches, "写一个创建 agent 的工具", "u1", "c1")
        assert story_id == "story-X"
        assert is_new is True
        assert calls["flow_names"] == [""]

    def test_multi_tool_only_no_story(self):
        """多命中全部为工具型 RUN_FLOW（auto_story=False）→ 不建 Story（一次性动作，无跟踪）。"""
        fn, calls = self._make_resolver()
        matches = [
            _make_match("shared-memory-write-flow"),
            _make_match("shared-memory-read-flow"),
        ]
        story_id, confirm, is_new = fn(matches, "记录到共享记忆并读取", "u1", "c1")
        assert story_id == ""
        assert confirm is False
        assert is_new is False
        assert calls["ensure"] == 0
        assert calls["bind"] == []

    def test_zero_hit_no_story(self):
        """零命中（闲聊「你好」）→ 不建 Story（本次范围：防闲聊泛滥，任务意图词表后续再说）。"""
        fn, calls = self._make_resolver()
        story_id, confirm, is_new = fn([], "你好", "u1", "c1")
        assert story_id == ""
        assert confirm is False
        assert is_new is False
        assert calls["ensure"] == 0

    def test_multi_existing_open_reused(self):
        """多命中 + 会话已有未完成 Story（open/in_progress）→ 复用，不裸建新容器。"""
        fn, calls = self._make_resolver(session_story="story-OLD", session_status="in_progress")
        matches = [
            _make_match("test-flow"),
            _make_match("ops-flow"),
        ]
        story_id, confirm, is_new = fn(matches, "清理并测试", "u1", "c1")
        assert story_id == "story-OLD"
        assert confirm is False
        assert is_new is False
        assert calls["ensure"] == 0
        assert calls["bind"] == []

    def test_multi_existing_done_no_create(self):
        """多命中 + 焦点 done → 不自动建/不复用（容器不可覆盖 done 焦点）；选择反问走 user 前缀。

        done 确认式切换（①归档开新 ②继续讨论）保留给唯一命中路径触发——多命中连
        「哪个 Flow」都还没确定，先由选择 prompt 引导，下一轮唯一命中再走生命周期确认。
        """
        fn, calls = self._make_resolver(session_story="story-DONE", session_status="done")
        matches = [
            _make_match("coding-flow"),
            _make_match("create-agent-flow"),
        ]
        story_id, confirm, is_new = fn(matches, "创建一个 agent", "u1", "c1")
        assert story_id == ""
        assert confirm is False
        assert is_new is False
        assert calls["ensure"] == 0
        assert calls["unbind"] == 0

    def test_multi_existing_archived_unbind_bare_create(self):
        """多命中 + 焦点 archived（防御路径）→ 解绑 + 裸建新 Story。"""
        fn, calls = self._make_resolver(session_story="story-ARCH", session_status="archived")
        matches = [
            _make_match("coding-flow"),
            _make_match("ops-flow"),
        ]
        story_id, confirm, is_new = fn(matches, "清理数据", "u1", "c1")
        assert story_id == "story-X"
        assert confirm is False
        assert is_new is True
        assert calls["unbind"] == 1
        assert calls["ensure"] == 1
        assert calls["flow_names"] == [""]
        assert calls["bind"] == [("c1", "u1", "story-X")]

    def test_multi_dangling_binding_bare_create(self):
        """多命中 + 绑定悬空（DB 无此 Story）→ 解绑 + 裸建新 Story。"""
        fn, calls = self._make_resolver(session_story="story-GONE")
        matches = [
            _make_match("test-flow"),
            _make_match("ops-flow"),
        ]
        story_id, confirm, is_new = fn(matches, "清理并测试", "u1", "c1")
        assert story_id == "story-X"
        assert confirm is False
        assert is_new is True
        assert calls["unbind"] == 1
        assert calls["ensure"] == 1
        assert calls["flow_names"] == [""]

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
        assert confirm is True          # R2/R3：低置信 → 裸容器 + 反问
        assert is_new is True
        assert calls["unbind"] == 1
        assert calls["ensure"] == 1
        assert calls["flow_names"] == [""]
        assert calls["bind"] == [("c1", "u1", "story-X")]

    def test_dangling_binding_creates_new(self):
        """绑定悬空（DB 无此 Story）→ 解绑 + 自动创建新 Story。"""
        fn, calls = self._make_resolver(session_story="story-GONE")
        story_id, confirm, is_new = fn([_make_match("ops-flow")], "清理数据", "u1", "c1")
        assert story_id == "story-X"
        assert confirm is True          # R2/R3：低置信 → 裸容器 + 反问
        assert is_new is True
        assert calls["unbind"] == 1
        assert calls["ensure"] == 1
        assert calls["flow_names"] == [""]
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
        assert prompt.index("1. `test-flow`") < prompt.index("2. `ops-flow`")


# ── _build_flow_selection_prompt 增强 · 容器保险选择 prompt（v2）──────────

class TestFlowSelectionPromptInsurance:
    def _make_fn(self):
        return _extract_function("_build_flow_selection_prompt")

    def test_auto_created_story_injected(self):
        """story_auto_created=True → 告知 story 已自动建好（含 story_id）+ 绑定指令。"""
        fn = self._make_fn()
        matches = [
            _make_match("coding-flow", desc="编程 — 5 阶段"),
            _make_match("create-agent-flow", desc="建 agent"),
        ]
        prompt = fn(matches, story_id="story-BARE", story_auto_created=True)
        assert "story-BARE" in prompt
        assert "已自动建好" in prompt
        assert "issue(action='create'" in prompt
        assert "一次创建" in prompt
        assert "issue(action='bind', story_id='<新 story_id>')" in prompt

    def test_existing_story_not_claimed_auto(self):
        """已有容器（非本轮新建）→ 不谎称自动建好，仅提示容器 id + 绑定方式。"""
        fn = self._make_fn()
        prompt = fn(
            [_make_match("coding-flow"), _make_match("ops-flow")],
            story_id="story-OLD",
            story_auto_created=False,
        )
        assert "story-OLD" in prompt
        assert "已自动建好" not in prompt
        assert "已有 Story 容器" in prompt

    def test_clarify_only_this_round(self):
        """选择 prompt 明确「本轮只澄清不执行」→ 防止 agent 反问前自由发挥。"""
        fn = self._make_fn()
        prompt = fn(
            [_make_match("coding-flow"), _make_match("ops-flow")],
            story_id="story-BARE",
            story_auto_created=True,
        )
        assert "本轮只做澄清" in prompt
        assert "不要开始执行任何流程步骤" in prompt

    def test_without_story_keeps_basic_contract(self):
        """无 story 参数（工具型多命中兜底）→ 维持原契约（反问 + 不擅自执行）。"""
        fn = self._make_fn()
        prompt = fn([_make_match("coding-flow", desc="编程")])
        assert "反问" in prompt
        assert "不要擅自开始任何流程" in prompt
        assert "story(action='create'" not in prompt


# ── _prepend_user_message · user 前缀强注入公共函数 ─────────────────────

# _prepend_user_message 依赖适配器统一提取函数（text/post/... 全类型支持）。
# AST 抽取执行时注入真实函数，保证与 run_feishu 运行时一致。
from shepherd.gateway.feishu_adapter import (
    _build_mentions_map as _feishu_build_mentions_map,
    _extract_text_from_content as _feishu_extract_text,
)

_PREPEND_NS = {
    "json": json,
    "_feishu_build_mentions_map": _feishu_build_mentions_map,
    "_feishu_extract_text": _feishu_extract_text,
}

class TestPrependUserMessage:
    def _make_fn(self):
        return _extract_function("_prepend_user_message", _PREPEND_NS)

    def _make_raw(self, text: str) -> dict:
        return {
            "event": {
                "message": {"content": json.dumps({"text": text})},
            }
        }

    def test_prepends_parts_before_user_text(self):
        """prefix 拼在 user 消息最前，原文保留在后（强注入通道）。"""
        fn = self._make_fn()
        raw = self._make_raw("创建一个 agent")
        fn(raw, ["【选择 A】", "【选择 B】"])
        parsed = json.loads(raw["event"]["message"]["content"])
        assert parsed["text"].startswith("【选择 A】\n\n---\n\n【选择 B】\n---\n创建一个 agent")
        assert parsed["text"].endswith("创建一个 agent")

    def test_single_part_no_separator_double(self):
        """单块 prefix 也正确拼装（--- 分隔在 prefix 与原文之间）。"""
        fn = self._make_fn()
        raw = self._make_raw("hi")
        fn(raw, ["notice"])
        parsed = json.loads(raw["event"]["message"]["content"])
        assert parsed["text"] == "notice\n---\nhi"

    def test_empty_parts_noop(self):
        """prefix_parts 为空 → 不改写原文。"""
        fn = self._make_fn()
        raw = self._make_raw("你好")
        fn(raw, [])
        parsed = json.loads(raw["event"]["message"]["content"])
        assert parsed["text"] == "你好"

    def test_post_format_extracts_and_prepends(self):
        """post 富文本消息 → 先提取原文再拼前缀（回归：post 曾致 text 为空 → flow 不命中）。"""
        fn = self._make_fn()
        post_content = json.dumps({
            "title": "",
            "content": [[{"tag": "text", "text": "牧羊人，帮我新建一个智能体，负责每日健康提醒", "style": []}]],
            "content_v2": [[{"tag": "md", "text": "牧羊人，帮我新建一个智能体，负责每日健康提醒"}]],
        }, ensure_ascii=False)
        raw = {
            "event": {
                "message": {"content": post_content, "message_type": "post"},
                "mentions": [],
            }
        }
        fn(raw, ["【选择 A】", "【选择 B】"])
        parsed = json.loads(raw["event"]["message"]["content"])
        assert parsed["text"].startswith("【选择 A】")
        assert "新建一个智能体" in parsed["text"]
        # 归一化为 text 格式，网关后续 extract_message 能看到同一份文本
        assert raw["event"]["message"]["message_type"] == "text"

    def test_missing_content_silent(self):
        """content 缺失/非 JSON → 静默跳过（不抛异常，不阻塞主流程）。"""
        fn = self._make_fn()
        raw_bad = {"event": {"message": {}}}
        fn(raw_bad, ["notice"])  # 不应抛异常
        raw_garbage = {"event": {"message": {"content": "{not-json"}}}
        fn(raw_garbage, ["notice"])  # 不应抛异常

    @pytest.mark.skip(reason="auto-create 已改为 hook 模式；新契约见 tests/test_story_hook_mode.py")
    def test_selection_prompt_end_to_end(self):
        """集成：模拟多命中消息 → 裸 Story + 选择 prompt 拼进 user 前缀。

        把三块机制串起来（_resolve_auto_story 建裸 → 增强选择 prompt → 前缀注入），
        断言最终喂给模型的消息含选择 prompt + story_id + 原文。
        """
        from types import SimpleNamespace

        # 1. _resolve_auto_story 多命中 → 建裸 Story
        calls = {"flow_names": []}

        def _fake_get_session_story(chat_id, user_id):
            return ""

        def _fake_get_story_opt(story_id):
            return None

        def _fake_ensure_story(title_hint, user_id, chat_id, flow_name=""):
            calls["flow_names"].append(flow_name)
            return "story-BARE"

        def _fake_bind_session_story(chat_id, user_id, story_id):
            pass

        def _fake_unbind_session_story(chat_id, user_id):
            return ""

        def _fake_ensure_and_bind(text, user_id, chat_id, flow_name=""):
            sid = _fake_ensure_story(text, user_id, chat_id, flow_name=flow_name)
            if sid:
                _fake_bind_session_story(chat_id, user_id, sid)
            return sid

        resolver = _extract_function("_resolve_auto_story", {
            "Action": Action,
            "AUTO_STORY_FLOWS": _extract_const("AUTO_STORY_FLOWS"),
            "_get_session_story": _fake_get_session_story,
            "_ensure_story": _fake_ensure_story,
            "_bind_session_story": _fake_bind_session_story,
            "_unbind_session_story": _fake_unbind_session_story,
            "_ensure_and_bind": _fake_ensure_and_bind,
            "flow_db": SimpleNamespace(get_story_opt=_fake_get_story_opt),
        })

        matches = [
            _make_match("coding-flow", desc="编程 — 5 阶段"),
            _make_match("create-agent-flow", desc="建 agent"),
        ]
        story_id, confirm, is_new = resolver(matches, "写一个创建智能体的脚本", "u1", "c1")
        assert story_id == "story-BARE"
        assert is_new is True
        assert calls["flow_names"] == [""]  # 裸建（flow_name=""）

        # 2. 增强选择 prompt（含 story_id + 自动建好告知）
        prompt_fn = _extract_function("_build_flow_selection_prompt")
        sel = prompt_fn(matches, story_id=story_id, story_auto_created=is_new)
        assert "story-BARE" in sel
        assert "已自动建好" in sel

        # 3. 前缀注入
        raw = {"event": {"message": {"content": json.dumps({"text": "写一个创建智能体的脚本"})}}}
        prepend_fn = _extract_function("_prepend_user_message", _PREPEND_NS)
        prepend_fn(raw, [sel])
        final_text = json.loads(raw["event"]["message"]["content"])["text"]
        assert final_text.startswith("【⚠️ 检测到多个可能的 Flow")
        assert "story-BARE" in final_text
        assert final_text.endswith("写一个创建智能体的脚本")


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
        """hook 模式：不再有自动建单通知；改为注入 hook 提醒。"""
        src = _process_message_source()
        assert "if story_is_new and story_id:" not in src
        assert "_notify_story_auto_created(chat_id, story_id)" not in src
        assert "story_hook_matches" in src
        assert "_build_story_hook_prompt(story_hook_matches)" in src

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

    def test_multi_hit_prefix_injection_wired(self):
        """容器保险接线：多命中分支拼装增强选择 prompt 并注入 user 前缀。"""
        src = _process_message_source()
        # 多命中选择 prompt 带 story_id + story_auto_created（本轮裸建告知）
        assert "_build_flow_selection_prompt(" in src
        assert "story_id=story_id or existing_story or \"\"" in src
        assert "story_auto_created=fresh_insured" in src
        # prefix 由公共函数 _prepend_user_message 注入（原 existing_story 内联改写已抽离）
        assert "_prepend_user_message(raw, prefix_parts)" in src
        # 内联改写旧逻辑应删除（不再出现在 if existing_story 内）
        assert 'parsed["text"] = "\\n\\n---\\n\\n".join(prefix_parts) + "\\n---\\n" + user_text' not in src

    def test_multi_hit_bare_story_selector_no_double_inject(self):
        """多命中本轮不注入通用裸 Story flow-selector（避免与选择 prompt 双注入冲突）。"""
        src = _process_message_source()
        # 裸 Story flow-selector 注入被门控到 非多命中（唯一/零命中）且非确认档
        # （R2/R3：低置信命中已建裸容器 + 反问，不再叠一句「不确定就用 coding-flow」）
        assert "if story_id and len(run_flow_matches) <= 1 and not story_confirm:" in src

    def test_zone2_selection_prompt_kept_as_aux(self):
        """Zone 2 保留基础选择 prompt（弱通道·辅助，不再是唯一通道）。"""
        src = _process_message_source()
        assert "flow_instructions_parts.append(_build_flow_selection_prompt(run_flow_matches))" in src

    def test_pending_flow_selection_usage_wired(self):
        """usage 纠偏埋点不回归：多命中候选缓存 + 唯一命中采纳 record_adoption(rejected=...)。"""
        src = _process_message_source()
        assert "_pending_flow_selection[(chat_id, user_id)] = (" in src
        assert "frozenset(fm.rule.target for fm in run_flow_matches)" in src
        assert "record_adoption(" in src
        assert "rejected=_consume_pending_losers(chat_id, user_id, fm.rule.target)" in src


# ── 触发现实（真实 enforcer）· Trigger reality for container insurance ──

class TestInsuranceTriggerReality:
    """容器保险的真实触发面（真实 FlowEnforcer 扫描）。

    真正歧义的短语（编程动作 + 建 agent 同句）会双命中 coding-flow +
    create-agent-flow → 生产环境走「裸建 Story + 选择 prompt」。
    （「创建一个 agent」等纯建 agent 短语在触发词调优后通常唯一命中
    create-agent-flow → 直接建带模板 Story，由 trigger 调优保证，不在本文件锁定。）
    """

    def test_genuine_double_hit_phrase(self):
        """「写一个创建智能体的脚本」→ coding-flow + create-agent-flow 双命中（容器保险触发面）。"""
        enforcer = FlowEnforcer()
        hits = [fm.rule.target for fm in enforcer.scan("写一个创建智能体的脚本") if fm.rule.action == Action.RUN_FLOW]
        assert hits == ["coding-flow", "create-agent-flow"]
