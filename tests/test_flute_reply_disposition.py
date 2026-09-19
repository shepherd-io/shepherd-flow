"""牧笛出站回话判据 · Flute reply disposition（卡片 TASK-0008 · 判据 B）。

**事故**：某智能体 B 对牧羊人 `query` 的 `answer` 在收件方**整个消失** —— 收件方把
「是否要求回话」当成了唯一的判据，连带砍掉了「是否进上下文」。

**拆开的判据**（本文件只测判据 B 的**投递侧**）：

- 判据 A「是否进上下文」→ `flute_adapter.py` 的 `_CONTEXT_TYPES`（= 入站白名单同集合），
  由 `tests/test_flute_inbound_receipt.py` 覆盖（answer/chat 照样派发）。
- 判据 B「是否回话」→ 本文件覆盖：`run_feishu.py::_flute_reply_disposition`。

背景：`run_feishu.py` 模块级有重依赖（LLM / MemoryGate / WS Client），import 会挂，
因此用 AST 只提取被测函数（与 `tests/test_flow_action_instruction_gate.py` 同法），
**提取的是真函数、真源码** —— 删掉/改坏那段判据，本文件必须报红。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RUN_FEISHU = ROOT / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")


# ── AST 提取 · AST extraction ─────────────────────────────────────────


def _extract_function(name: str):
    """从 run_feishu.py 源码提取指定**顶层**函数定义，返回可调用的函数对象。"""
    tree = ast.parse(SOURCE)
    fn = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name),
        None,
    )
    if fn is None:
        raise NameError(f"function {name} not found in {RUN_FEISHU}")
    ns: dict = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), f"<rf:{name}>", "exec"), ns)
    return ns[name]


def _source_of(name: str) -> str:
    """任意层级函数（含嵌套 / async）的源码片段 —— 用于「接线是否还在」的源码级守卫。"""
    _defs = (ast.FunctionDef, ast.AsyncFunctionDef)
    tree = ast.parse(SOURCE)
    node = next(
        (n for n in ast.walk(tree) if isinstance(n, _defs) and n.name == name),
        None,
    )
    if node is None:
        raise NameError(f"function {name} not found in {RUN_FEISHU}")
    return ast.get_source_segment(SOURCE, node) or ""


@pytest.fixture(scope="module")
def disposition():
    """真判据函数（不 stub —— 写错就该红）。"""
    return _extract_function("_flute_reply_disposition")


# ── 逐类成对取值 · Pairwise cases ─────────────────────────────────────
# 「A 映射到 B」的验收必须逐类各一例（教训：枚举齐全 ≠ 取值可达）。
_SILENT_BY_PROTOCOL = [("answer", "flute:shepherd:agent-b"), ("chat", "flute:shepherd:agent-b")]
_REPLY_EXPECTED = ["task", "request", "feedback", "reply", "deliver", "done", "query"]


@pytest.mark.parametrize("msg_type,origin", _SILENT_BY_PROTOCOL)
def test_context_only_types_do_not_reply(disposition, msg_type, origin):
    """``answer`` / ``chat``：进上下文（已派发）⇒ 投递侧**不回话**。"""
    assert disposition(msg_type, origin, True) == (True, "no-reply-type")


@pytest.mark.parametrize("msg_type", _REPLY_EXPECTED)
def test_reply_expected_types_are_unchanged(disposition, msg_type):
    """其余 7 类的回话行为**逐字不变**：照旧回传。"""
    assert disposition(msg_type, "flute:shepherd:muyangren", False) == (False, "")


@pytest.mark.parametrize("msg_type", ["deliver", "done", "answer"])
def test_return_to_origin_still_wins(disposition, msg_type):
    """终态消息 + 飞书人类 origin ⇒ 报人不报对端（v2.1 既有行为，逐字保留）。"""
    assert disposition(msg_type, "feishu:oc_deadbeef", False) == (True, "return-to-origin")
    # answer 同时满足两条例 ⇒ ① 先命中（两种理由都指向「不回对端」，不歧义）
    assert disposition(msg_type, "feishu:oc_deadbeef", True) == (True, "return-to-origin")


def test_flag_is_the_single_source_for_rule_two(disposition):
    """判据 B 的输入**只有一个来源**（适配器置位的 ``suppress_reply``）。

    这里**不复制**一份类型表（避免判据分裂成两处）—— 所以未标位的 ``chat``
    在投递侧照旧回传；「answer/chat 一定会被标位」由适配器侧用例守着。
    """
    assert disposition("chat", "flute:shepherd:x", False) == (False, "")
    assert disposition("answer", "flute:shepherd:x", False) == (False, "")


def test_non_feishu_origin_is_not_return_to_origin(disposition):
    """前缀判据不得放大：``flute:`` / 空 origin 的 deliver 走正常回传。"""
    assert disposition("deliver", "flute:shepherd:muyangren", False) == (False, "")
    assert disposition("deliver", "", False) == (False, "")


# ── 接线守卫 · Wiring guards ──────────────────────────────────────────


def test_on_flute_message_uses_the_disposition():
    """投递侧必须**调用**判据函数并据此 ``continue``（被绕开 ⇒ 本用例报红）。"""
    segment = _source_of("_on_flute_message")
    assert "_flute_reply_disposition(" in segment, "响应回传前必须过判据函数"
    assert "if _suppress:" in segment
    assert "_suppress, _why = _flute_reply_disposition(" in segment
    # 抑制分支里必须是 continue（跳过回传），不能只是记日志
    tail = segment.split("if _suppress:", 1)[1]
    assert "continue" in tail.split("await _deliver_out_async", 1)[0]


def test_judgement_is_not_duplicated_inline():
    """判据**只有一处**：``_on_flute_message`` 里不得再内联写死类型条件。"""
    segment = _source_of("_on_flute_message")
    assert 'if _ftype in ("deliver", "done", "answer")' not in segment
    assert "startswith(\"feishu:\")" not in segment
