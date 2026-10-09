"""牧笛出站回话判据 · Flute reply disposition（docs/contracts/a2a-contract.md §四之二 · 判据 B）。

**事故**：某智能体 B 对牧羊人 `query` 的 `answer` 在收件方**整个消失** —— 收件方把
「是否要求回话」当成了唯一的判据，连带砍掉了「是否进上下文」。

**拆开的判据**（本文件只测判据 B 的**投递侧**）：

- 判据 A「是否进上下文」→ `plugins/platforms/flute/adapter.py` 的 `_CONTEXT_TYPES`（= 入站白名单同集合），
  由 `tests/test_flute_inbound_receipt.py` 覆盖（answer/chat 照样派发）。
- 判据 B「是否回话」→ 本文件覆盖：`run_feishu.py::_flute_reply_disposition`。

**判据换轴（v4.12）**：回合末响应自动回传（下称**回投**）的判据从「按入站**类型**」换成
「按入站 **`origin`** 分**角度**」：

- `origin` 以 `flute:` 开头（**对端是另一个智能体**）⇒ 回投**无条件不适用**：没有人类在
  旁等回合末文本，回合末文本是**产出物**（deliverable）而不是**回执**；对端的回执只由
  **显式协议消息**承担。**不**叠加「本回合是否已发终态」之类的次级条件。
- `origin` 以 `feishu:` 开头（**人类会话**）⇒ 既有规则**逐字保留**（终态报人不报对端 /
  适配器标位的静默类型不回话）。
- **归属未知**（空 / 两者都不是）⇒ **不发明角度**，保持旧行为 —— 与「归属未知不替旧键
  体系裁决」同一条既有纪律。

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

#: A2A 角度（对端是另一个智能体）与人类角度的 `origin` 形状（协议词表，见 a2a 契约）。
A2A_ORIGIN = "flute:shepherd:muyangren"
HUMAN_ORIGIN = "feishu:oc_deadbeef"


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


# ── ① 角度判据（v4.12 · 唯一的新轴） ───────────────────────────────────
# 枚举必须**齐全**（教训：枚举齐全 ≠ 取值可达）—— 九类全部逐一取值。
_ALL_TYPES = ["task", "request", "feedback", "reply", "deliver", "done", "answer", "query", "chat"]


@pytest.mark.parametrize("msg_type", _ALL_TYPES)
@pytest.mark.parametrize("suppress_reply", [False, True])
def test_a2a_origin_never_returns(disposition, msg_type, suppress_reply):
    """``origin = flute:*`` ⇒ 回投**零发送**，且与入站类型 / 适配器标位**无关**。

    这就是本卡修的那条腿：对端是另一个智能体，回合末文本是产出物而不是回执。
    判据**只认角度** —— 既不按类型放行，也不叠加「本回合是否已发终态」。
    """
    assert disposition(msg_type, A2A_ORIGIN, suppress_reply) == (True, "no-a2a-auto-return"), (
        f"origin=flute 的回投没有被拦：type={msg_type} suppress={suppress_reply}"
    )


# ── ② 人类角度：既有规则逐字保留 ──────────────────────────────────────

@pytest.mark.parametrize("msg_type", ["deliver", "done", "answer"])
def test_return_to_origin_still_wins(disposition, msg_type):
    """终态消息 + 飞书人类 origin ⇒ 报人不报对端（v2.1 既有行为，逐字保留）。"""
    assert disposition(msg_type, HUMAN_ORIGIN, False) == (True, "return-to-origin")
    # answer 同时满足两条例 ⇒ ② 先命中（两种理由都指向「不回对端」，不歧义）
    assert disposition(msg_type, HUMAN_ORIGIN, True) == (True, "return-to-origin")


@pytest.mark.parametrize("msg_type", ["task", "request", "feedback", "reply", "query", "chat"])
def test_human_origin_non_terminal_types_are_unchanged(disposition, msg_type):
    """人类角度的非终态类型**逐字不变**：适配器没标位就照旧回传。"""
    assert disposition(msg_type, HUMAN_ORIGIN, False) == (False, "")


@pytest.mark.parametrize("msg_type,origin", [("answer", ""), ("chat", ""), ("chat", HUMAN_ORIGIN)])
def test_silent_types_reply_to_nobody(disposition, msg_type, origin):
    """适配器标位 ``suppress_reply`` ⇒ 进上下文但不回话（判据 B 的第三条例）。"""
    assert disposition(msg_type, origin, True) == (True, "no-reply-type")


def test_silent_types_without_the_flag_still_return(disposition):
    """判据 B 的输入**只有一个来源**（适配器置位的 ``suppress_reply``）。

    这里**不复制**一份类型表（避免判据分裂成两处）—— 所以未标位的 ``chat``
    照旧回传；「answer/chat 一定会被标位」由适配器侧用例守着。
    """
    assert disposition("chat", HUMAN_ORIGIN, False) == (False, "")
    assert disposition("answer", "", False) == (False, "")


# ── ③ 归属未知：不发明角度（保持旧行为） ──────────────────────────────

@pytest.mark.parametrize("origin", ["", "shepherd:someone", "cron"])
def test_unknown_origin_keeps_legacy_behaviour(disposition, origin):
    """``origin`` 缺失 / 既不是 feishu 也不是 flute ⇒ **不发明角度**，走旧判据。

    与既有纪律同源：归属未知不替旧键体系裁决（cron / 单机发送这类**无入站语境**的
    出站也落在这里，它们本来就**不是回投**）。
    """
    assert disposition("deliver", origin, False) == (False, "")
    assert disposition("task", origin, False) == (False, "")


def test_non_login_origin_is_not_return_to_origin(disposition):
    """前缀判据不得放大：只有 ``feishu:`` 才算人类角度。"""
    assert disposition("deliver", HUMAN_ORIGIN, False) == (True, "return-to-origin")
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
    """判据**只有一处**：``_on_flute_message`` 里不得再内联写死类型 / 角度条件。"""
    segment = _source_of("_on_flute_message")
    assert 'if _ftype in ("deliver", "done", "answer")' not in segment
    assert 'startswith("feishu:")' not in segment
    assert 'startswith("flute:")' not in segment


def test_a2a_suppression_is_visible_in_the_log():
    """跳过 ≠ 静默：A2A 角度的抑制必须有一条**说清原因**的日志行（不能与其它理由混用）。"""
    segment = _source_of("_on_flute_message")
    assert '"no-a2a-auto-return"' in segment, "A2A 角度没有自己的抑制分支"
    head, sep, tail = segment.partition('_why == "no-a2a-auto-return"')
    assert sep, "A2A 角度的抑制分支必须显式命名判据（不得落进兜底 else）"
    branch = tail.split("elif", 1)[0]
    assert "print(" in branch, "抑制必须留痕（人可查）"
    assert "auto-return" in branch


# ══════════════════════════════════════════════════════════════════════
# 验收④（Flute-4）：回传日志**如实** —— 被拒时不得打印「已发送」
# ══════════════════════════════════════════════════════════════════════
#
# 设计依据：docs/design/story-authority.md §「被拒即失败（返回语义）」。
#
# 实测（2026-09-24）：投给对端的那一条被对端 409 拒（对话已终态）的**同一刻**，
# 下一行就是「Response sent … ✅」—— 假成功：发送方据此以为送达，于是**反复重试**。
# 本用例是**接线守卫**：成功行必须落在「投递成功」判据**之内**（无条件打印 = 假成功），
# 被拒必须另有一条**明确的失败行**（不得静默 —— 静默的「没投出去」才是真事故）。


def test_the_response_log_reports_the_real_result():
    """🔴 「已发送」必须在**成功判据之内**；被拒另有一条说清「没送出去」的失败行。"""
    segment = _source_of("_on_flute_message")

    assert "Response sent to #" in segment, "回传成功行不见了（删掉 ≠ 修好）"
    before, sep, after = segment.partition("if _sent:")
    assert sep, "成功行必须被「投递成功」判据守住（无条件打印 = 假成功）"
    assert "Response sent to #" not in before, "「已发送」漏出了成功判据"

    ok_branch, sep2, fail_branch = after.partition("else:")
    assert sep2, "被拒必须走独立分支（不得与成功共用一个出口）"
    assert "Response sent to #" in ok_branch, "成功分支里必须有那条 ✅ 成功行"
    assert "Response sent to #" not in fail_branch, "失败分支里不得出现「已发送」"
    assert "⛔ Response REFUSED by #" in fail_branch, "被拒必须有一条醒目的失败行"
    assert "NOT delivered" in fail_branch, "失败行必须说清「没送出去」（不得静默）"
