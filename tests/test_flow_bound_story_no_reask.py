"""已绑 flow 的 Story 不再反问「走哪条 Flow」（P0.5 · 来源闸 + 绑定闸）。

事故形态（真机取证，2026-10-06 10:40:49 · `runtime.db → messages`）：会话焦点 Story 已
``flow_status=bound``（``coding-flow``）且 ``status=in_progress``，人类发来一句
「S0 不对，迁移这件事先放一放…（PRD 草稿也写错位置了）」，框架**照旧注入**
「⚠️ 检测到多个可能的 Flow — 请先澄清用户意图」——模型被逼着先反问，真事搁浅。

根因（读源码即得，非推测）—— ``gateway/run_feishu.py::_process_message``：
Flow 匹配只看**本条消息正文**（``enforcer.scan_with_manifest(text)``），既不看
「这条消息从哪来」，也不看「它所属 Story 早已绑了哪条 Flow」；而派单 / 回报 / 澄清 /
回执这类回话正文**天然富含触发词**（测试 / 验证 / 评审 / 实现 / 修复 / 回归…）
⇒ 每轮多命中 ⇒ 每轮反问。

两把闸门（唯一决策入口 ``_flow_gate_plan``，都在 ``multi_hit`` 判定**之前**）：

  ① **来源闸** ``_inbound_skips_flow_matching``：入站**可确证**不是人类的新需求
     （协议回话 / 分身唤醒 / 对端消息）⇒ 不跑 Flow 匹配、不反问。
  ② **绑定闸** ``_bound_story_flow``：本条消息所属 Story 已 ``flow_status=bound``
     ⇒ 沿用绑定，不反问。

本文件四层证据（缺一层就不叫验收）：

  A. **前提成立**：事故里那 4 条消息正文**确实多命中**（真 ``FlowEnforcer`` 扫）
     ⇒ 「不修就会反问」不是推测。
  B. **判定矩阵**：两把闸门真函数 + 真 ``flow.db``（临时库）+ 真扫描结果。
  C. **接线断言**（行号从源码现场解析）：闸门调用点在 ``multi_hit`` /
     ``_resolve_auto_story`` 之前；两处反问注入都带 ``_suppress_flow_ask`` 闸门，
     且 ``_process_message`` 内**没有第三条**未加闸门的反问注入。
  D. **端到端**：AST 提取**真** ``_process_message`` 跑一遍，断言模型实际拿到的
     注入块里**没有**澄清提示；对照组（人类新需求 + 未绑定）**有**（逐字不变）；
     再把闸门换成接线前的直通实现 ⇒ 澄清提示必现（反证：测试真能抓住这个 bug）。

语料纪律：下面 4 条是**真机消息正文**，**只**把实例名 / 任务号 / 主机路径换成占位符
（红线要求），触发词与句法结构**逐字保留** —— 回归价值就在「原句复现」。

背景：``run_feishu.py`` 模块级有重依赖（WS Client / LLM / MemoryGate），import 会真起
连接，因此一律 AST 提取被测函数（与 tests/test_run_feishu_auto_story.py 同法）。
"""

from __future__ import annotations

import ast
import concurrent.futures
import json
import os
import random
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from shepherd.flow import db as flow_db
from shepherd.flow import summary_mode as sm
from shepherd.gateway.adapter_base import PROCESSING_FAILURE
from shepherd.gateway.delivery import (
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    KIND_TOOL_PROGRESS,
)
from shepherd.gateway.feishu_adapter import (
    _build_mentions_map as feishu_build_mentions_map,
)
from shepherd.gateway.feishu_adapter import (
    _extract_text_from_content as feishu_extract_text,
)
from shepherd.gateway.flow_enforcer import Action, FlowEnforcer
from shepherd.locales import LocaleManager

ROOT = Path(__file__).resolve().parents[1]
RUN_FEISHU = ROOT / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

#: 反问注入的指纹（逐字取自 `_build_flow_selection_prompt` 首行）
CLARIFY_MARKER = "检测到多个可能的 Flow — 请先澄清用户意图"

#: 绑定闸用的占位 Story id（红线白名单形态，不是真 id）
PLACEHOLDER_STORY = "story-a1b2c3d4"
PLACEHOLDER_FLOW = "coding-flow"

ENF = FlowEnforcer()


# ═══════════════════════════════════════════════════════════
# 语料 · 事故里那 4 条消息正文（真机 messages；仅实例名 / id / 路径占位化）
# ═══════════════════════════════════════════════════════════

REASSIGNMENT = (
    "[派单 · S1] remember 工具核心（add + 幂等替换 + 落库契约）\n"
    "\n"
    "- 任务：task-placeholder（Story story-a1b2c3d4 · coding-flow Phase 4）\n"
    "- 仓库：<repo>（main，当前 <sha>）\n"
    "- 先读定稿：docs/design/memory-write-channel.md（含契约与理由）+ 最新 ADR 一条\n"
    "\n"
    "== 交付物 ==\n"
    "1. src/shepherd/tools/remember.py（新增）\n"
    "2. tests/test_remember_tool.py（新增）\n"
    "3. 本片不改注册表与启动接线，但 handler 必须能被测试直调\n"
    "\n"
    "4. 若发现旧用例回归，先修复再提交；改动完成后交评审。\n"
    "== 冻结契约（改动须先找我）=="
)

REPORT = (
    "对端·35号\n"
    "✅ 回报：S1 remember 工具核心 — 主体完成，一处需你裁定\n"
    "\n"
    "交付物\n"
    "- src/shepherd/tools/remember.py 新增 · 工具定义 + handler（回调范式）\n"
    "- tests/test_remember_tool.py 新增 · 7 条契约测试（第 4 条参数化）\n"
    "- src/shepherd/memory_backend.py 改了抽象层：加只读方法 + 实现\n"
    "\n"
    "handler 可被测试直调；未动注册表 / 启动接线。\n"
    "\n"
    "若发现旧用例回归，先修复再提交；改动完成后交评审。"
)

CLARIFY_REPLY = (
    "对端·3号\n"
    "✅ 收到 35号 的 S1 回报。开工前有两处卡住我，先澄清，请勿跳过：\n"
    "\n"
    "1. 请指定 Flow（当前消息同时命中两条，不能并行执行）\n"
    "- coding-flow — 若要推进 remember 工具的后续开发 / 评审 / 补测（改码、TDD、交接）\n"
    "- ops-flow — 若只是运维收尾（如接口登记、启动接线、清理）\n"
    "\n"
    "2. 回报被截断 —— 待裁定项没传过来"
)

RECEIPT = (
    "✅ 回执已发回对端·3号。两点结论：\n"
    "\n"
    "① Flow：coding-flow\n"
    "排除 ops-flow。依据：这轮是实现→评审→补测→交接，开发主线；任务正处该阶段进行中。\n"
    "\n"
    "② 被截断的待裁定项 —— 已据产物复原\n"
    "先说清事实：不是转述丢的，是出站长度上限。原回报存于 runtime.db，"
    "长度 1008 字符，止于第 4 条。"
)

CORPUS = [
    ("派单 S1", REASSIGNMENT),
    ("回话 · 回报", REPORT),
    ("回话 · 澄清", CLARIFY_REPLY),
    ("回话 · 回执", RECEIPT),
]


# ═══════════════════════════════════════════════════════════
# AST 提取辅助（run_feishu 不能 import）
# ═══════════════════════════════════════════════════════════

def _extract_function(name: str, extra_ns: dict | None = None):
    """提取模块级函数定义（真源码，不 stub —— 写错就该红）。"""
    node = next(
        (n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name),
        None,
    )
    assert node is not None, f"{name} 不在 run_feishu.py"
    module = ast.Module(body=[node], type_ignores=[])
    ns = {"print": lambda *a, **k: None, **(extra_ns or {})}
    # 依赖注入：Flow 摘要 helper 与目标函数同文件，AST 抽取不会自动带上。
    helper = next(
        (n for n in TREE.body
         if isinstance(n, ast.FunctionDef) and n.name == "_flow_summary_for_hook"),
        None,
    )
    if helper is not None and name != "_flow_summary_for_hook":
        exec(compile(ast.Module(body=[helper], type_ignores=[]),
                     "<rf:_flow_summary_for_hook>", "exec"), ns)
    exec(compile(module, f"<rf:{name}>", "exec"), ns)
    return ns[name]


def _extract_assign(name: str):
    """提取模块级赋值（正则 / 常量）。"""
    for node in TREE.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == name:
                    ns = {"re": __import__("re")}
                    try:
                        return ast.literal_eval(node.value)
                    except (ValueError, SyntaxError):
                        exec(
                            compile(ast.Module(body=[node], type_ignores=[]),
                                    f"<rf:{name}>", "exec"),
                            ns,
                        )
                        return ns[name]
    raise NameError(f"assignment {name} not found in run_feishu")


def _run_flow_matches(text: str):
    """真 FlowEnforcer 扫出的 RUN_FLOW 命中（网关 `_process_message` 的同一入口）。"""
    return [fm for fm in ENF.scan(text) if fm.rule.action == Action.RUN_FLOW]


@pytest.fixture(scope="module")
def gates():
    """两把闸门的真实现（真函数 + 真判据，只有外部读库走临时库）。"""
    action_gate = _extract_function(
        "_is_action_instruction",
        {
            "_ACTION_VERB_PREFIX_RE": _extract_assign("_ACTION_VERB_PREFIX_RE"),
            "_CREATE_SEMANTIC_RE": _extract_assign("_CREATE_SEMANTIC_RE"),
            "_EXPLICIT_FLOW_REQUEST_RE": _extract_assign("_EXPLICIT_FLOW_REQUEST_RE"),
        },
    )
    drop_action = _extract_function(
        "_drop_action_instruction_matches", {"_is_action_instruction": action_gate}
    )
    inbound_skips = _extract_function("_inbound_skips_flow_matching")
    bound_flow = _extract_function("_bound_story_flow")
    plan = _extract_function(
        "_flow_gate_plan",
        {
            "_inbound_skips_flow_matching": inbound_skips,
            "_bound_story_flow": bound_flow,
        },
    )
    return SimpleNamespace(
        plan=plan,
        inbound_skips=inbound_skips,
        bound_flow=bound_flow,
        drop_action=drop_action,
    )


@pytest.fixture()
def isolated_flow_db(tmp_path, monkeypatch):
    """隔离 flow 库（`_bound_story_flow` 与真网关读同一个模块级路径）。"""
    db_path = tmp_path / "flow.db"
    monkeypatch.setattr(flow_db, "DB_PATH", str(db_path), raising=False)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(db_path), raising=False)
    flow_db.ensure_schema()
    return flow_db


def _make_bound_story(status: str = "in_progress") -> str:
    story = flow_db.create_story(title="探测用需求", user_id="u-probe")
    flow_db.set_story_flow(story.id, PLACEHOLDER_FLOW, "bound")
    # 036：投影（issues.flow）不等于绑定行 —— 「已绑定的 Story」必须有 active 主 Flow，
    # 否则启动守卫（assigned / in_progress）会按裸 Issue 拒绝。
    flow_db.record_flow_binding(
        story.id,
        PLACEHOLDER_FLOW,
        bound_by="test",
        reason="fixture",
        source="test",
        binding_role=flow_db.FLOW_BINDING_PRIMARY,
        scope_kind=flow_db.FLOW_BINDING_SCOPE_ISSUE,
        scope_id=story.id,
    )
    if status != flow_db.get_story_opt(story.id).status:
        # 本夹具只验「绑定闸」，不验生命周期；直接落状态，避免依赖 start 的
        # 前置条件（#46 起 done 只能从 in_progress 收口）。
        conn = flow_db._connect()
        conn.execute("UPDATE issues SET status = ? WHERE id = ?", (status, story.id))
        conn.commit()
        conn.close()
    return story.id


def _make_unbound_story() -> str:
    story = flow_db.create_story(title="未绑定需求", user_id="u-probe")
    flow_db.set_story_flow(story.id, "", "")
    return story.id


# ── 入站载荷构造（四种形态，与真网关一致）─────────────────────────────

def feishu_raw(
    text: str,
    *,
    chat_id: str = "chat-placeholder",
    open_id: str = "ou_user",
    with_sender: bool = True,
    flute_original: dict | None = None,
    wake: dict | None = None,
) -> dict:
    raw: dict = {
        "event": {
            "message": {
                "chat_id": chat_id,
                "message_id": "mid-1",
                "message_type": "text",
                "content": json.dumps({"text": text}),
            }
        }
    }
    if with_sender:
        raw["event"]["sender"] = {
            "sender_id": {"open_id": open_id},
            "sender_type": "user",
        }
    if flute_original is not None:
        raw["_flute_original"] = flute_original
    if wake is not None:
        raw[sm.WAKE_KEY] = wake
    return raw


def _human_raw(text: str) -> dict:
    """人类发言形态（`inbound_kind` ⇒ human）。"""
    return feishu_raw(text)


def _peer_raw(text: str) -> dict:
    """牧笛桥接形态（`_flute_original` + `flute:` 会话前缀 ⇒ peer）。"""
    return feishu_raw(
        text,
        chat_id="flute:peer-conv",
        flute_original={"type": "task", "conversation_id": "peer-conv"},
    )


def _wake_raw(text: str) -> dict:
    """分身唤醒形态（框架写在载荷上的唤醒标记 ⇒ wake）。"""
    return feishu_raw(
        text,
        chat_id="flute:peer-conv",
        flute_original={"type": "handoff"},
        wake={"source": "handoff", "by": "probe", "id": "wake-1"},
    )


def _unrecognized_raw(text: str) -> dict:
    """载荷认不出来（无 sender / 无牧笛信封 / 无唤醒标记 ⇒ other）。"""
    return feishu_raw(text, with_sender=False)


# ═══════════════════════════════════════════════════════════
# A. 前提成立：事故语料确实多命中
# ═══════════════════════════════════════════════════════════

class TestCorpusStillMultiHits:
    """事故语料（真机正文）经真 FlowEnforcer 扫描 ⇒ RUN_FLOW 多命中。

    这才是「不修就会反问」的前提：单命中从来不反问，多命中才注入澄清提示。
    """

    @pytest.mark.parametrize("label,text", CORPUS, ids=[c[0] for c in CORPUS])
    def test_corpus_is_multi_hit(self, label, text):
        targets = [fm.rule.target for fm in _run_flow_matches(text)]
        assert len(targets) > 1, f"{label}：{targets} 单命中，语料已失去回归价值"

    def test_corpus_targets_match_incident_report(self):
        """逐条与事故记录的目标集合一致（派单/回报 3 条、澄清/回执 2 条）。"""
        by_label = {
            label: [fm.rule.target for fm in _run_flow_matches(text)]
            for label, text in CORPUS
        }
        assert set(by_label["派单 S1"]) == {"test-flow", "bug-fix-flow", "coding-flow"}
        assert set(by_label["回话 · 回报"]) == {"test-flow", "bug-fix-flow", "coding-flow"}
        assert set(by_label["回话 · 澄清"]) == {"ops-flow", "coding-flow"}
        assert set(by_label["回话 · 回执"]) == {"ops-flow", "coding-flow"}

    def test_baseline_still_asks_when_nothing_is_known(self):
        """接线前的行为基线：多命中 + 认不出的入站 ⇒ 澄清提示字面出现在选择 prompt 里。"""
        prompt = _extract_function("_build_flow_selection_prompt")(_run_flow_matches(RECEIPT))
        assert CLARIFY_MARKER in prompt


# ═══════════════════════════════════════════════════════════
# B. 两把闸门的判定矩阵
# ═══════════════════════════════════════════════════════════

class TestSourceGate:
    """来源闸：只有「可确证不是人类的新需求」才跳过 Flow 匹配。"""

    @pytest.mark.parametrize(
        "label,raw",
        [
            ("协议回话（牧笛桥接·派单）", _peer_raw(REASSIGNMENT)),
            ("协议回话（牧笛桥接·回执）", _peer_raw(RECEIPT)),
            ("分身唤醒（handoff）", _wake_raw(RECEIPT)),
        ],
    )
    def test_non_human_inbound_skips_matching(self, gates, label, raw):
        matches = _run_flow_matches(RECEIPT)
        candidates, manifests, suppress = gates.plan(
            matches, ["manifest-sentinel"], raw, PLACEHOLDER_STORY
        )
        assert candidates == [], f"{label}：不得再跑 Flow 匹配"
        assert manifests == [], f"{label}：manifests 必须一并清空（不得留着强制检查）"
        assert suppress is True

    def test_human_inbound_still_runs_matching(self, gates):
        """人类发言 ⇒ 候选与 manifests 原样保留（`suppress` 由绑定闸决定）。"""
        matches = _run_flow_matches(RECEIPT)
        manifests = ["manifest-sentinel"]
        candidates, out_manifests, _ = gates.plan(
            matches, manifests, _human_raw(RECEIPT), PLACEHOLDER_STORY
        )
        assert [fm.rule.target for fm in candidates] == [fm.rule.target for fm in matches]
        assert out_manifests is manifests

    def test_unrecognized_payload_fails_open(self, gates):
        """载荷认不出来 ⇒ **照旧跑**（回到接线前）：不因判据认不出就吞掉可能的人类需求。"""
        matches = _run_flow_matches(RECEIPT)
        candidates, _, _ = gates.plan(
            matches, ["m"], _unrecognized_raw(RECEIPT), PLACEHOLDER_STORY
        )
        assert [fm.rule.target for fm in candidates] == [
            fm.rule.target for fm in matches
        ]

    def test_criterion_reuses_shared_classifier(self, gates):
        """判据 == 共享分类的 wake / peer（不另造一套）。"""
        for raw, expect_skip in [
            (_human_raw("x"), False),
            (_peer_raw("x"), True),
            (_wake_raw("x"), True),
            (_unrecognized_raw("x"), False),
        ]:
            assert gates.inbound_skips(raw) is expect_skip


class TestBindingGate:
    """绑定闸：所属 Story 已 `flow_status=bound` ⇒ 沿用绑定、不反问。"""

    def test_bound_story_suppresses_ask(self, gates, isolated_flow_db):
        sid = _make_bound_story()
        assert gates.bound_flow(sid) == PLACEHOLDER_FLOW
        matches = _run_flow_matches(RECEIPT)
        candidates, _, suppress = gates.plan(matches, ["m"], _human_raw(RECEIPT), sid)
        assert suppress is True
        # 候选保留：唯一命中仍照旧注入那条流程指令，只是**不重选**
        assert [fm.rule.target for fm in candidates] == [fm.rule.target for fm in matches]

    @pytest.mark.parametrize(
        "label,status,flow,flow_status",
        [
            ("未绑定（flow_status 空）", "in_progress", "", ""),
            ("待选择（pending_selection）", "in_progress", PLACEHOLDER_FLOW, "pending_selection"),
            ("等人类（awaiting_human）", "in_progress", PLACEHOLDER_FLOW, "awaiting_human"),
            ("已解绑（unbound）", "in_progress", PLACEHOLDER_FLOW, "unbound"),
        ],
    )
    def test_not_bound_does_not_suppress(self, gates, isolated_flow_db, label, status, flow, flow_status):
        sid = _make_unbound_story()
        if flow or flow_status:
            flow_db.set_story_flow(sid, flow, flow_status)
        assert gates.bound_flow(sid) == "", label
        _, _, suppress = gates.plan(
            _run_flow_matches(RECEIPT), ["m"], _human_raw(RECEIPT), sid
        )
        assert suppress is False, label

    def test_done_focus_still_bound_is_not_a_reask_trigger(self, gates, isolated_flow_db):
        """done 焦点但 flow 仍 bound ⇒ 闸门只看 `flow_status`（口径逐字按卡面）。"""
        sid = _make_bound_story(status="done")
        assert gates.bound_flow(sid) == PLACEHOLDER_FLOW

    def test_unknown_or_missing_story_falls_back_to_no_binding(self, gates, isolated_flow_db):
        """查不到 / 读库失败 ⇒ 空串（不报错、也不反问）—— 注入层不得阻断消息处理。"""
        assert gates.bound_flow("story-00000000") == ""
        assert gates.bound_flow("") == ""
        _, _, suppress = gates.plan(
            _run_flow_matches(RECEIPT), ["m"], _human_raw(RECEIPT), ""
        )
        assert suppress is False

    def test_flow_db_read_failure_is_swallowed(self, gates, tmp_path, monkeypatch):
        """读库整体失败（路径指向不存在的目录）⇒ 空串，不抛。"""
        monkeypatch.setattr(flow_db, "DB_PATH", str(tmp_path / "nope" / "flow.db"), raising=False)
        assert gates.bound_flow(PLACEHOLDER_STORY) == ""


# ═══════════════════════════════════════════════════════════
# C. 接线断言（行号从源码现场解析，不硬编码）
# ═══════════════════════════════════════════════════════════

def _process_message_node() -> ast.FunctionDef:
    node = next(
        (n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == "_process_message"),
        None,
    )
    assert node is not None, "_process_message 不在 run_feishu.py"
    return node


def _calls(node, name: str):
    return [
        n
        for n in ast.walk(node)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == name
    ]


def _calls_in(stmts, name: str):
    out = []
    for stmt in stmts:
        out.extend(_calls(stmt, name))
    return out


class TestWiring:
    def test_gate_call_sits_before_multi_hit_and_story_resolution(self):
        """唯一调用点，且在 `multi_hit` / `_resolve_auto_story` **之前**（现场解析行号）。"""
        fn = _process_message_node()
        gate_lines = [c.lineno for c in _calls(fn, "_flow_gate_plan")]
        assert len(gate_lines) == 1, f"闸门调用点应唯一，实际 {gate_lines}"
        multi_lines = [
            n.lineno
            for n in ast.walk(fn)
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "multi_hit" for t in n.targets)
        ]
        resolve_lines = [c.lineno for c in _calls(fn, "_resolve_auto_story")]
        assert multi_lines and resolve_lines
        assert gate_lines[0] < min(multi_lines), "闸门必须早于 multi_hit 判定"
        assert gate_lines[0] < min(resolve_lines), "闸门必须早于 Story 解析"

    def test_every_ask_injection_is_guarded(self):
        """两处反问注入都在 `_suppress_flow_ask` 的放行分支里 —— 没有第三条旁路。"""
        fn = _process_message_node()
        sel_calls = _calls(fn, "_build_flow_selection_prompt")
        assert len(sel_calls) == 2, "反问注入点数量变了，闸门覆盖面需重核"

        guards = [
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.If) and "_suppress_flow_ask" in ast.dump(n.test)
        ]
        assert len(guards) == 2, "`_suppress_flow_ask` 闸门数量变了"

        zone2 = next(
            g for g in guards if isinstance(g.test, ast.Name) and g.test.id == "_suppress_flow_ask"
        )
        prefix_gate = next(g for g in guards if isinstance(g.test, ast.BoolOp))

        assert _calls_in(zone2.body, "_build_flow_selection_prompt") == [], (
            "不反问分支里不得残留澄清注入"
        )
        assert _calls_in(zone2.orelse, "_build_flow_selection_prompt"), "放行分支必须仍注入"
        assert _calls_in(prefix_gate.body, "_build_flow_selection_prompt"), (
            "user 前缀强注入必须仍受 `multi_hit and not _suppress_flow_ask` 约束"
        )

        guarded = {id(c) for c in _calls_in(zone2.orelse, "_build_flow_selection_prompt")}
        guarded |= {id(c) for c in _calls_in(prefix_gate.body, "_build_flow_selection_prompt")}
        assert guarded == {id(c) for c in sel_calls}, "存在未加闸门的反问注入点"

    def test_gate_helpers_are_module_level(self):
        """闸门是模块级函数（两个 helper + 唯一入口），不藏在 `_process_message` 内。"""
        names = {n.name for n in TREE.body if isinstance(n, ast.FunctionDef)}
        assert {"_flow_gate_plan", "_inbound_skips_flow_matching", "_bound_story_flow"} <= names


# ═══════════════════════════════════════════════════════════
# D. 端到端：AST 提取真 `_process_message` 跑一遍
# ═══════════════════════════════════════════════════════════

_ACTION_GATE_CONST_NAMES = (
    "_ACTION_VERB_PREFIX_RE",
    "_CREATE_SEMANTIC_RE",
    "_EXPLICIT_FLOW_REQUEST_RE",
)


def _build_process_message(captured: list, *, session_story, plan_override=None):
    """真 `_process_message` + 受控依赖：只有外部 IO 打桩，闸门/注入装配都是真源码。"""
    action_gate = _extract_function(
        "_is_action_instruction",
        {n: _extract_assign(n) for n in _ACTION_GATE_CONST_NAMES},
    )
    drop_action = _extract_function(
        "_drop_action_instruction_matches", {"_is_action_instruction": action_gate}
    )
    inbound_skips = _extract_function("_inbound_skips_flow_matching")
    bound_flow = _extract_function("_bound_story_flow")
    plan = _extract_function(
        "_flow_gate_plan",
        {
            "_inbound_skips_flow_matching": inbound_skips,
            "_bound_story_flow": bound_flow,
        },
    )
    if plan_override is not None:
        plan = plan_override
    inject_markers = _extract_function(
        "_inject_markers",
        {
            "reporter": SimpleNamespace(locales=LocaleManager("zh")),
            "_INJECT_MARKER_OPEN_FALLBACK": _extract_assign("_INJECT_MARKER_OPEN_FALLBACK"),
            "_INJECT_MARKER_CLOSE_FALLBACK": _extract_assign("_INJECT_MARKER_CLOSE_FALLBACK"),
        },
    )
    inject_note = _extract_function(
        "_inject_channel_note", {"reporter": SimpleNamespace(locales=LocaleManager("zh"))}
    )
    build_block = _extract_function(
        "_build_injected_block",
        {"_inject_markers": inject_markers, "_inject_channel_note": inject_note},
    )
    selection_prompt = _extract_function("_build_flow_selection_prompt")

    ns: dict = {
        # 真模块（源码里按模块名用）
        "re": re,
        "os": os,
        "time": time,
        "random": random,
        "threading": threading,
        "concurrent": concurrent,
        "yaml": yaml,
        "json": json,
        # 常量
        "PROFILE": "probe",
        "ATTRIBUTION_PROFILE": "probe",
        "AUTO_STORY_FLOWS": frozenset(
            {"coding-flow", "test-flow", "ops-flow", "bug-fix-flow"}
        ),
        "FLOW_SELECTOR_OPTIONS": "",
        "Action": Action,
        "KIND_RESPONSE": KIND_RESPONSE,
        "KIND_FRAMEWORK_EVENT": KIND_FRAMEWORK_EVENT,
        "KIND_TOOL_PROGRESS": KIND_TOOL_PROGRESS,
        "PROCESSING_FAILURE": PROCESSING_FAILURE,
        "_GW_HARD_CAP_FACTOR": 3.0,
        "_HELP_COMMAND_ENABLED": True,
        # 真函数 / 真判据
        "_flow_gate_plan": plan,
        "_drop_action_instruction_matches": drop_action,
        "_build_injected_block": build_block,
        "_build_flow_selection_prompt": selection_prompt,
        "_build_story_hook_prompt": lambda matches: "【🔔 Flow Hook】" + ",".join(
            fm.rule.target for fm in matches
        ),
        "_feishu_extract_text": feishu_extract_text,
        "_feishu_build_mentions_map": feishu_build_mentions_map,
        "flow_db": flow_db,
        "enforcer": SimpleNamespace(
            scan_with_manifest=lambda text: (ENF.scan(text), ["manifest-sentinel"])
        ),
        "reporter": SimpleNamespace(locales=LocaleManager("zh")),
        # 观察点
        "_prepend_user_message": lambda raw, parts: captured.append("\n".join(p for p in parts if p)),
        # 受控桩：外部 IO / 与本卡无关的旁路
        "_get_session_story": lambda chat_id, user_id: session_story,
        "_resolve_auto_story": lambda *a, **k: ("", False, False),
        "_quoted_system_message_id": lambda raw: "",
        "_review_inject_settings": lambda: (False, 0),
        "_summary_wake_from_raw": lambda raw: sm.wake_from_payload(raw),
        "_build_story_bound_injection": lambda sid: f"inject.story_bound id={sid}",
        "_build_story_context": lambda sid: "inject.story_context",
        "_build_low_confidence_confirm_prompt": lambda *a, **k: "",
        "_build_story_confirm_prompt": lambda *a, **k: "",
        "_build_quoted_system_injection": lambda *a, **k: "",
        "_build_review_insight_injection": lambda *a, **k: "",
        "_build_summary_mode_injection": lambda *a, **k: "",
        "_unfinished_archive_note": lambda *a, **k: "",
        "_inject_flow_context": lambda instr, sid, ws: instr,
        "_consume_pending_losers": lambda *a, **k: set(),
        # 业务线命中路径（本卡不测；桩掉 ⇒ 行为与接线前逐字相同）
        "_business_line_path": lambda *a, **k: ("", ""),
        "_environment_host": lambda: "linux",
        "_record_skill_load": lambda *a, **k: None,
        "_notify_story_auto_created": lambda *a, **k: None,
        "_injection_audit": lambda *a, **k: None,
        "_ack_processing": lambda *a, **k: None,
        "_ack_inbound_from_raw": lambda *a, **k: None,
        "_send_ack_text": lambda *a, **k: None,
        "_send_home_channel_text": lambda *a, **k: None,
        "_mark_processed": lambda *a, **k: None,
        "_deliver_out": lambda *a, **k: None,
        "_unbind_session_story": lambda *a, **k: None,
        "_bind_session_story": lambda *a, **k: None,
        "build_flow_instruction": lambda *a, **k: "",
        "build_checklist_instruction": lambda *a, **k: "",
        "set_delete_context": lambda *a, **k: None,
        "set_cron_remove_context": lambda *a, **k: None,
        "set_project_context": lambda *a, **k: None,
        "set_project_admin_context": lambda *a, **k: None,
        "set_project_admin_allowlist": lambda *a, **k: None,
        "_get_allowed_users": lambda *a, **k: [],
        "story_set_bind_context": lambda *a, **k: None,
        "story_flow_set_approval_context": lambda *a, **k: None,
        "story_archive_set_bind_context": lambda *a, **k: None,
        "story_archive_set_approval_context": lambda *a, **k: None,
        "_run_async": lambda coro, **k: [],
        "_interrupt_outcome": lambda: "",
        "_interrupt_provider": lambda: None,
        "_steer_provider": lambda: None,
        "_progress_stamp": lambda: None,
        "_task_facts": lambda: {"turns": 0, "tools": 0},
        "_timeout_outcome": lambda *a, **k: (KIND_RESPONSE, ""),
        "_current_bind_context": {},
        "_pending_flow_selection": {},
        "_in_flight_message_ids": set(),
        "_usage_tracker": SimpleNamespace(
            record_scan_hits=lambda *a, **k: None, record_adoption=lambda *a, **k: None
        ),
        "_workspace_path": "/tmp/ws",
        "_profile_config": {"runtime": {"gateway_timeout": 5}, "model": {"default": "m"}},
        "context_builder": SimpleNamespace(set_flow_instructions=lambda *a, **k: None),
        "gateway": SimpleNamespace(
            set_flow_manifests=lambda *a, **k: None, process=lambda *a, **k: []
        ),
        "adapter": SimpleNamespace(),
    }
    return _extract_function("_process_message", ns)


class TestProcessMessageEndToEnd:
    """注入层验收：模型实际收到的前缀块里有没有澄清提示。"""

    def test_peer_message_no_longer_gets_the_clarify_block(self):
        captured: list[str] = []
        fn = _build_process_message(captured, session_story=None)
        fn(_peer_raw(RECEIPT), "mid-peer", "flute:peer-conv", {"sender_id": {"open_id": "ou_user"}})
        block = "\n".join(captured)
        assert CLARIFY_MARKER not in block, f"协议回话仍被反问：{block[:200]}"

    def test_bound_story_human_message_no_longer_gets_the_clarify_block(
        self, isolated_flow_db
    ):
        sid = _make_bound_story()
        captured: list[str] = []
        fn = _build_process_message(captured, session_story=sid)
        fn(_human_raw(REASSIGNMENT), "mid-bound", "chat-placeholder", {"sender_id": {"open_id": "ou_user"}})
        block = "\n".join(captured)
        assert CLARIFY_MARKER not in block, f"已绑 Story 仍被反问：{block[:200]}"
        # 反向护栏：注入块**不是空的**（Story 上下文照旧注入，只是没有澄清段）
        assert "inject.story_bound" in block

    def test_wake_message_no_longer_gets_the_clarify_block(self):
        captured: list[str] = []
        fn = _build_process_message(captured, session_story=None)
        fn(_wake_raw(RECEIPT), "mid-wake", "flute:peer-conv", {"sender_id": {"open_id": "ou_user"}})
        assert CLARIFY_MARKER not in "\n".join(captured)

    def test_human_new_requirement_gets_hook_not_container(self):
        """人类 + 未绑定：不再替用户建容器，而是注入 hook 提醒。"""
        captured: list[str] = []
        fn = _build_process_message(captured, session_story=None)
        fn(_human_raw(REASSIGNMENT), "mid-human", "chat-placeholder", {"sender_id": {"open_id": "ou_user"}})
        block = "\n".join(captured)
        assert "【🔔 Flow Hook】" in block
        assert CLARIFY_MARKER not in block

    def test_unrecognized_payload_gets_hook(self):
        """认不出来的载荷 ⇒ 仍按人类新需求处理，但只给 hook 提醒。"""
        captured: list[str] = []
        fn = _build_process_message(captured, session_story=None)
        fn(_unrecognized_raw(REASSIGNMENT), "mid-other", "chat-placeholder", {"sender_id": {"open_id": "ou_user"}})
        block = "\n".join(captured)
        assert "【🔔 Flow Hook】" in block
        assert CLARIFY_MARKER not in block

    def test_gate_is_what_suppresses_it(self, isolated_flow_db):
        """反证：把闸门换成接线前的直通实现 ⇒ 澄清提示必现（测试真能抓住这个 bug）。"""
        sid = _make_bound_story()
        captured: list[str] = []

        def _pre_fix_plan(run_flow_matches, flow_manifests, raw, story_id):
            return list(run_flow_matches or []), flow_manifests, False

        fn = _build_process_message(
            captured, session_story=sid, plan_override=_pre_fix_plan
        )
        fn(_human_raw(REASSIGNMENT), "mid-rev", "chat-placeholder", {"sender_id": {"open_id": "ou_user"}})
        block = "\n".join(captured)
        assert "【🔔 Flow Hook】" in block, "闸门拆掉后仍未出现 hook ⇒ 本用例没在验闸门"
