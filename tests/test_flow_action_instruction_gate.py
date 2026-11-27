"""动作指令闸门 + 弱 pattern · Action-instruction gate & weak patterns（R5）。

事故复盘（2026-09-19 07:48，实测取证）：

    用户：「归档这个 story fallback 的那个需求看下，我记得已经改了，看下 flow 是不是不对」

    ① 句中含「归档」⇒ 命中 ops-flow 的**孤立词** pattern（`归档`）
    ② 唯一命中 ⇒ 机制层替用户建了**新需求 Story**，还把它机械绑到 ops-flow
       （`story_flow_bindings` source=scanner / reason=唯一命中，机械绑定）
    ③ 模型醒过来第一件事就是 `story_archive` 把它归档掉 —— 补救动作，不是 bug

    根因：「归档」是**动作**，不是**新需求**；而孤立词 pattern 无法区分
    「提到了这件事」与「要求我开工」。

三层修复（每层各有独立证据）：

    A. 引擎层 · 弱 pattern：语境无关的孤立词（归档/清理/维护/运维/备份/磁盘/告警/
       巡检/OOM/ops）从 `patterns` 移入 `weak_patterns` ⇒ 命中依旧返回（能力不丢），
       但标记 `FlowMatch.low_confidence=True`，且绑定层 `match_flows` 不再据此
       「唯一命中机械绑定」。
    B. 网关层 · 动作指令闸门：消息**以动作动词开头** ∧ **全句无创建语义**
       ⇒ 命中从 RUN_FLOW 候选中剔除（不建 Story、不注入流程；INJECT_SKILL 不受影响）。
    C. 绑定层 · 闸门权威：调用方判定「不绑流程」时必须把判定传给绑定层
       （`flow_matcher` 空候选 + `create_phases=False`），否则绑定层会二次扫描
       绕过闸门照样绑定（事故里发生的就是这件事）。

真实语料来自事故原句本身，不做同义改写 —— 回归用例的价值就在「原句复现」。

背景: run_feishu.py 模块级有重依赖（LLM / MemoryGate / WS Client），import 会超时，
因此这里用 AST 只提取被测函数/常量（与 tests/test_run_feishu_auto_story.py 同法）。
"""
import ast
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from shepherd.flow import trigger as st
from shepherd.flow import db as flow_db
from shepherd.gateway.flow_enforcer import Action, FlowEnforcer

ROOT = Path(__file__).resolve().parents[1]
RUN_FEISHU = ROOT / "src/shepherd/gateway/run_feishu.py"
OPS_SKILL = ROOT / "src/shepherd/skills/ops-flow/SKILL.md"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")

# ── 事故语料 · Incident corpus ────────────────────────────────────────
# 原句（Story title = 用户原话，逐字不动）
INCIDENT = "归档这个story fallback的那个需求看下，我记得已经改了，看下flow是不是不对"
# 阳性对照（运维请求必须照旧命中 —— 卡里点名的对照句）
POSITIVE = "帮我清理一下磁盘缓存"

FAIL_SENTENCES = [
    INCIDENT,
    "归档这个 story",
    "归档旧文档",                      # 弱词单独出现：只是「提到了」
    "归档",                            # 极简：只有动作词
    "先归档那个需求，看下 flow 对不对",  # 「先」也是动作前缀
]

KEEP_SENTENCES = [
    POSITIVE,                                  # 阳性对照（帮我… ⇒ 不是句首动作动词）
    "删除废弃的 Story",                         # 强 pattern：自带对象搭配 = 明确请求
    "清理遗留数据",                             # 强 pattern（清理.*遗留）
    "检查服务状态",                             # 强 pattern（检查.*服务）
    "我记得已经改了，归档那个需求",             # 非句首 ⇒ 不剔除，只降级为反问
    "先归档这个 story，然后新建一个需求",       # 含创建语义 ⇒ 让位给确认闸门
    "按 ops-flow 流程归档这批 story",           # 显式点名流程 ⇒ 效率补偿
]


# ── AST 提取辅助 · AST extraction helpers ─────────────────────────────
def _extract_function(name: str, extra_ns: dict | None = None):
    """从 run_feishu.py 源码提取指定函数定义，返回可调用的函数对象。"""
    tree = ast.parse(SOURCE)
    fn = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name),
        None,
    )
    if fn is None:
        raise NameError(f"function {name} not found in {RUN_FEISHU}")
    ns = {"print": print, **(extra_ns or {})}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), f"<rf:{name}>", "exec"), ns)
    return ns[name]


def _extract_assign(name: str):
    """提取模块级赋值（正则常量等）。"""
    tree = ast.parse(SOURCE)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == name:
                    ns = {"re": re}
                    try:
                        return ast.literal_eval(node.value)
                    except (ValueError, SyntaxError):
                        exec(compile(ast.Module(body=[node], type_ignores=[]),
                                     f"<rf:{name}>", "exec"), ns)
                        return ns[name]
    raise NameError(f"assignment {name} not found in {RUN_FEISHU}")


@pytest.fixture(scope="module")
def gate():
    """动作指令闸门（真函数 + 真常量 —— 不 stub，写错就该红）。"""
    is_action = _extract_function("_is_action_instruction", {
        "_ACTION_VERB_PREFIX_RE": _extract_assign("_ACTION_VERB_PREFIX_RE"),
        "_CREATE_SEMANTIC_RE": _extract_assign("_CREATE_SEMANTIC_RE"),
        "_EXPLICIT_FLOW_REQUEST_RE": _extract_assign("_EXPLICIT_FLOW_REQUEST_RE"),
    })
    return _extract_function("_drop_action_instruction_matches", {
        "_is_action_instruction": is_action,
    })


def _run_flow_matches(text: str):
    """真实 FlowEnforcer 扫出的 RUN_FLOW 命中（网关 _process_message 的同一入口）。"""
    return [fm for fm in FlowEnforcer().scan(text) if fm.rule.action == Action.RUN_FLOW]


# ── A. 引擎层 · 弱 pattern ───────────────────────────────────────────
class TestWeakPatterns:
    def test_incident_hit_is_weak(self):
        """事故原句：ops-flow 仍被命中（能力不丢），但明确标记为**弱信号**。"""
        matches = _run_flow_matches(INCIDENT)
        assert [fm.rule.target for fm in matches] == ["ops-flow"]
        fm = matches[0]
        assert fm.low_confidence is True
        assert fm.matched_text == "归档"           # 命中的就是那个孤立词
        assert fm.span == (0, 2)

    def test_ops_flow_isolated_words_are_declared_weak(self):
        """『归档』等孤立词在 ops-flow frontmatter 里归属于 weak_patterns。"""
        frontmatter = OPS_SKILL.read_text(encoding="utf-8").split("---")[1]
        import yaml
        contract = yaml.safe_load(frontmatter)["process_contract"]
        trig = contract["triggers"][0]
        for weak in ["归档", "清理", "维护", "运维", "备份", "磁盘", "告警", "巡检", "OOM"]:
            assert weak in trig["weak_patterns"], f"{weak} 应为弱 pattern"
            assert weak not in trig["patterns"], f"{weak} 不应再是强 pattern"
        # 强 pattern 必须仍在（能力不丢：自带对象搭配的明确请求）
        assert "删除废弃" in trig["patterns"]
        assert "清理.*遗留" in trig["patterns"]

    @pytest.mark.parametrize("text", ["归档旧文档", "备份数据库", "巡检一下系统", "跑个 ops 任务"])
    def test_weak_words_still_match_flow(self, text):
        """弱词照旧被识别（能力保留）—— 只是带 low_confidence 标记。"""
        matches = _run_flow_matches(text)
        assert [fm.rule.target for fm in matches] == ["ops-flow"]
        assert matches[0].low_confidence is True

    def test_binding_layer_ignores_weak_match(self):
        """绑定层（阶段 2 唯一命中 ⇒ 机械绑定）**不认**弱信号 —— 事故的直接肇因。"""
        assert st.match_flows(INCIDENT) == []
        assert st.resolve_flow_candidates(f"{INCIDENT}\n{INCIDENT}") == []

    def test_positive_control_is_strong(self):
        """阳性对照：运维请求命中强 pattern（`清理.*磁盘`），照旧可自动绑定。"""
        matches = _run_flow_matches(POSITIVE)
        assert [fm.rule.target for fm in matches] == ["ops-flow"]
        assert matches[0].low_confidence is False
        assert matches[0].matched_text == "清理一下磁盘"
        assert st.match_flows(POSITIVE) == ["ops-flow"]


# ── B. 网关层 · 动作指令闸门 ─────────────────────────────────────────
class TestActionInstructionGate:
    @pytest.mark.parametrize("text", FAIL_SENTENCES)
    def test_action_instruction_dropped(self, gate, text):
        """句首动作动词 + 无创建语义 ⇒ 命中从候选中剔除（不建 Story、不注入流程）。"""
        assert _run_flow_matches(text), f"{text!r} 应命中 ops-flow（弱）"
        assert gate(_run_flow_matches(text), text) == []

    @pytest.mark.parametrize("text", KEEP_SENTENCES)
    def test_legit_requests_kept(self, gate, text):
        """合法请求不被闸门挡掉（阳性对照 / 强 pattern / 创建语义 / 显式点名流程）。"""
        matches = _run_flow_matches(text)
        assert matches, f"{text!r} 应命中 ops-flow"
        assert gate(matches, text) == matches

    def test_incident_ends_with_no_run_flow_candidate(self, gate):
        """事故原句全链路：scan → 闸门 ⇒ 零 RUN_FLOW 候选（INJECT_SKILL 不受影响）。"""
        raw = FlowEnforcer().scan(INCIDENT)
        run_flow = [fm for fm in raw if fm.rule.action == Action.RUN_FLOW]
        inject = [fm.rule.target for fm in raw if fm.rule.action == Action.INJECT_SKILL]
        assert run_flow and gate(run_flow, INCIDENT) == []
        # 知识注入照旧：模型仍拿得到 shepherd-story（事故里它正是靠这个正确调 story_archive）
        assert "shepherd-story" in inject

    def test_zero_candidates_create_no_story(self):
        """零候选 ⇒ _resolve_auto_story 不建 Story（既有契约，事故后的实际落点）。"""
        fn = _extract_function("_resolve_auto_story", {"Action": Action})
        assert fn([], INCIDENT, "u1", "c1") == ("", False, False)

    def test_gate_applied_before_story_decision(self):
        """源码顺序：闸门必须在 _resolve_auto_story 之前生效（否则等于没加）。"""
        assert "run_flow_matches = _drop_action_instruction_matches(run_flow_matches, text)" in SOURCE
        gate_at = SOURCE.index("_drop_action_instruction_matches(run_flow_matches, text)")
        resolve_at = SOURCE.index(
            "story_id, story_confirm, story_is_new = _resolve_auto_story("
        )
        assert gate_at < resolve_at
        # 且下游（SelfGuard 会话装配 / Story）都在闸门之后生效。
        # v2.5：自我防护模式**不再按流程推断**（旧 sg_determine_flow_mode 已废弃移除，
        # 豁免只看 profile.yaml 的 developer_mode 显式开关）⇒ 这里只钉「SelfGuard 会话
        # 装配在闸门之后」，并反向钉死旧调用不得复活（无并行判据）
        # · docs/security/developer-mode.md §五
        # 归因身份改传 ATTRIBUTION_PROFILE（显式声明的那一个；未声明 ⇒ 如实记未知）：
        # 与「运行身份 PROFILE」是两轨，见 docs/security/self-guard.md（身份两轨与归因）。
        assert SOURCE.index("sg_set_session(chat_id, ATTRIBUTION_PROFILE)") > gate_at
        assert "sg_set_session(chat_id, PROFILE)" not in SOURCE
        assert "sg_determine_flow_mode" not in SOURCE

    def test_weak_match_never_passes_confirm_gate(self):
        """弱信号即使没被动作闸门剔除（句中提及），也**永不直通全套 Phase**。"""
        high_conf = _extract_function("_is_high_confidence_auto_match", {
            "_OBJECT_CONTINUATION_WORDS": _extract_assign("_OBJECT_CONTINUATION_WORDS"),
            "_OBJECT_TAIL_WINDOW": _extract_assign("_OBJECT_TAIL_WINDOW"),
            "_CREATE_VERB_PREFIX_RE": _extract_assign("_CREATE_VERB_PREFIX_RE"),
            "_EXPLICIT_FLOW_REQUEST_RE": _extract_assign("_EXPLICIT_FLOW_REQUEST_RE"),
        })
        text = "我记得已经改了，归档那个需求"      # 非句首 ⇒ 闸门不剔除
        fm = _run_flow_matches(text)[0]
        assert fm.low_confidence is True
        assert high_conf(fm, text) is False        # ⇒ 裸容器 + 反问，不建 Phase


# ── C. 绑定层 · 闸门权威 ─────────────────────────────────────────────
class TestBindingGateAuthority:
    """调用方判定「不绑流程」⇒ 绑定层不得二次决策（否则闸门被绕过）。"""

    def test_empty_flow_forbids_scanner_bind(self, monkeypatch):
        captured = {}

        def _fake_trigger(t):
            captured["t"] = t
            return SimpleNamespace(story_id="story-Z")

        monkeypatch.setattr(st, "trigger_issue", _fake_trigger)
        fn = _extract_function("_ensure_story", {"PROFILE": "agent-a"})

        assert fn(INCIDENT, "u1", "c1") == "story-Z"        # flow_name 默认空
        t = captured["t"]
        assert t.flow == "" and t.flow_source == ""
        assert t.create_phases is False
        assert t.flow_matcher is not None
        assert t.flow_matcher(INCIDENT) == []               # 显式「不绑」：空候选

    def test_confirmed_flow_is_passed_through(self, monkeypatch):
        captured = {}

        def _fake_trigger(t):
            captured["t"] = t
            return SimpleNamespace(story_id="story-Z")

        monkeypatch.setattr(st, "trigger_issue", _fake_trigger)
        fn = _extract_function("_ensure_story", {"PROFILE": "agent-a"})

        fn(POSITIVE, "u1", "c1", flow_name="ops-flow")
        t = captured["t"]
        assert t.flow == "ops-flow"
        assert t.flow_source == st.BIND_SOURCE_SCANNER         # 扫描器结论，不是 human 指定
        assert t.create_phases is True
        assert t.flow_matcher is None                          # 有确定流程 ⇒ 无需再匹配

    def test_binding_layer_obeys_authoritative_decision(self):
        """同一段文本：带「空候选」= 不绑；不给候选（其他触发源）= 照旧机械绑定。"""
        gated = st.trigger_issue(st.IssueTrigger(
            source_type=st.SOURCE_HUMAN, title=POSITIVE, content=POSITIVE,
            assignee="agent-a", flow="", flow_matcher=lambda _t: [],
            create_phases=False,
        ))
        assert gated.flow_status == st.FLOW_STATUS_UNBOUND
        assert flow_db.get_story_phases(gated.story_id) == []
        assert flow_db.list_flow_bindings(gated.story_id) == []

        # 反证：绑定层自己的扫描器对同一文本**本来会**绑（事故路径照旧存在，
        # 只是现在被调用方的判定挡住）—— 说明修复点在「判定传递」，不是删能力。
        ungated = st.trigger_issue(st.IssueTrigger(
            source_type=st.SOURCE_HUMAN, title=POSITIVE, content=POSITIVE,
            assignee="agent-a",
        ))
        assert ungated.flow_status == st.FLOW_STATUS_BOUND
        assert flow_db.get_story_phases(ungated.story_id) != []

    def test_incident_story_is_not_auto_bound(self):
        """事故原句：走完整绑定链路后，Story 既不绑流程也不建阶段。"""
        result = st.trigger_issue(st.IssueTrigger(
            source_type=st.SOURCE_HUMAN, title=INCIDENT, content=INCIDENT,
            assignee="agent-a", flow="", flow_matcher=lambda _t: [],
            create_phases=False,
        ))
        assert result.created is True
        assert result.flow_status == st.FLOW_STATUS_UNBOUND
        assert result.candidates == []
        assert flow_db.get_story_phases(result.story_id) == []
        assert flow_db.list_flow_bindings(result.story_id) == []
