"""人发的 chat 要回话 —— 嵌入窗/网页对话闭环的回归钉。

**事故**：第三方工作台的嵌入对话窗里，用户发消息（``msg_type=chat``）后永远收不到
回复。原因不在传输：牧笛把消息推到适配器了，是适配器把 ``chat`` 一律当「通知」，
置 ``suppress_reply=True``，投递侧据此抑制回合末回传。判据只看**类型名**，没看
**谁发的** —— 同一个 ``chat``，人发的是对话（人在等回答），智能体发的是通知。

判据现在只有一处：``suppress_reply_for(msg_type, sender_kind)``。
本文件钉住它的四条语义。
"""

import ast
import pathlib

MODULE = (
    pathlib.Path(__file__).resolve().parents[1]
    / "src/shepherd/plugins/platforms/flute/adapter.py"
)


def _load_helper():
    """按 AST 只取被测函数（与 test_flute_reply_disposition 同一手法，轻量、不建适配器）。"""
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "suppress_reply_for":
            mod = ast.Module(body=[node], type_ignores=[])
            ns: dict = {}
            exec(compile(mod, str(MODULE), "exec"), ns)  # noqa: S102 —— 仅执行本仓被测函数
            return ns["suppress_reply_for"]
    raise AssertionError("adapter.py 里找不到 suppress_reply_for")


def test_human_chat_expects_reply():
    """人 ↔ 智能体的 chat 是对话：不许静音，否则嵌入窗只发不收。"""
    assert _load_helper()("chat", "human") is False


def test_agent_chat_is_notification():
    """智能体 ↔ 智能体的 chat 是通知：不回话（保持原语义）。"""
    assert _load_helper()("chat", "agent") is True


def test_unknown_sender_keeps_old_behavior():
    """旧服务端不推 sender_kind ⇒ 退回旧行为（当作不是人），不许因此变成「人人有回」。"""
    assert _load_helper()("chat", "") is True


def test_answer_never_replies():
    """answer 之后对话已闭合，无论谁发的都不回。"""
    assert _load_helper()("answer", "human") is True
    assert _load_helper()("answer", "agent") is True


def test_request_still_replies():
    """非静默类型照旧回话（回归：别把判据改窄成只管 chat）。"""
    assert _load_helper()("request", "human") is False
    assert _load_helper()("query", "human") is False


def test_inbound_uses_the_single_judgement():
    """适配器里不许再有第二份「按类型名判静默」的实现。"""
    src = MODULE.read_text(encoding="utf-8")
    assert "suppress_reply_for(msg_type, sender_kind)" in src
    assert "inbound.suppress_reply = msg_type in _SILENT_TYPES" not in src
