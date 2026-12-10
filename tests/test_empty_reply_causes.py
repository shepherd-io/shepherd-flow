"""空回复的**唯一真源** —— 三种病因分开文案（合并两套旧说法）。

设计：``docs/design/core-loop.md`` §十一「轮次预算与异常出口」。

修的病（GitHub #17 第二节）：同一件事有两套说法 ——
``commands.empty_response``（「模型返回空内容」）与 ``empty_response_explanation()``。
两套并存时，**轮次预算耗尽**会被说成「模型返回空内容」：归因错了，用户据此做的
下一步也错（重发同一条消息，而不是「继续」）。

现在真源只有一个：``shepherd.core.loop.empty_reply_text(exit_reason, finish_reason)``，
三种病因三种文案：

  · ``max_turns_exhausted``            ⇒ 轮次预算耗尽（不是模型空手）；
  · ``empty_content`` + ``length``     ⇒ 输出预算被思考吃满；
  · 其余空返回                          ⇒ 真·空。

``empty_response_explanation()`` 保留为**旧签名薄封装**（模块级状态 → 同一个函数），
``commands.empty_response`` 这个 key 已删除（合并，不再两处各说一份）。
"""

from __future__ import annotations

import os

import pytest

import shepherd.core.loop as loop_mod
from shepherd.core.loop import (
    EXIT_COMPLETED,
    EXIT_EMPTY_CONTENT,
    EXIT_INTERRUPTED,
    EXIT_MAX_TURNS_EXHAUSTED,
    EXIT_TOOL_LOOP_REPEATED,
    empty_reply_text,
    empty_response_explanation,
    set_locale,
)
from shepherd.core.llm import FINISH_LENGTH
from shepherd.locales import LocaleManager, flatten_keys, locales_dir

CAUSES = {
    "max_turns": (EXIT_MAX_TURNS_EXHAUSTED, ""),
    "output_budget": (EXIT_EMPTY_CONTENT, FINISH_LENGTH),
    "genuine": (EXIT_EMPTY_CONTENT, ""),
}


@pytest.fixture(autouse=True)
def _zh_locale():
    set_locale("zh")
    yield
    set_locale("en")


# ══════════════════════════════════════════════════════════════════════
# 1. 三种病因三种文案，且各自能被识别
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("lang", ["zh", "en"])
def test_three_causes_have_three_distinct_texts(lang):
    set_locale(lang)
    lm = LocaleManager(lang)

    texts = {
        name: empty_reply_text(reason, finish) for name, (reason, finish) in CAUSES.items()
    }

    assert all(t.strip() for t in texts.values()), f"{lang}: 每种病因都必须有文案"
    assert len(set(texts.values())) == 3, f"{lang}: 三种病因必须是三句不同的话"
    assert texts["max_turns"] == lm.t("loop.max_turns_no_text")
    assert texts["output_budget"] == lm.t("loop.empty_budget_exhausted")
    assert texts["genuine"] == lm.t("loop.empty_genuine")


def test_zero_text_budget_cause_says_turns_not_empty_model():
    """零文字预算耗尽：说的是「轮次耗尽」，不是「模型返回空内容」。"""
    zh = empty_reply_text(EXIT_MAX_TURNS_EXHAUSTED)
    assert "轮次" in zh
    assert "预算耗尽" in zh
    assert "模型返回空内容" not in zh

    set_locale("en")
    en = empty_reply_text(EXIT_MAX_TURNS_EXHAUSTED)
    assert "Turn budget exhausted" in en
    assert "empty content" not in en.lower()


# ══════════════════════════════════════════════════════════════════════
# 2. 非空返回 / 正常收尾 ⇒ 空串（正常回合投递路径零回归）
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize(
    "reason", [EXIT_COMPLETED, EXIT_INTERRUPTED, EXIT_TOOL_LOOP_REPEATED, "", None],
)
def test_no_text_for_non_empty_exit_paths(reason):
    """正常收尾 / 中断 / 空转熔断 / 未知 ⇒ **不生成**解释句（不替换正文）。"""
    assert empty_reply_text(reason) == ""


# ══════════════════════════════════════════════════════════════════════
# 3. 旧签名薄封装 = 同一个真源
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("lang", ["zh", "en"])
def test_legacy_explanation_delegates_to_single_source(monkeypatch, lang):
    set_locale(lang)
    for reason, finish in CAUSES.values():
        monkeypatch.setattr(loop_mod, "_last_exit_reason", reason)
        monkeypatch.setattr(loop_mod, "_last_empty_finish_reason", finish)
        assert empty_response_explanation() == empty_reply_text(reason, finish)

    # 正常收尾 ⇒ 空串（旧行为不变）
    monkeypatch.setattr(loop_mod, "_last_exit_reason", EXIT_COMPLETED)
    monkeypatch.setattr(loop_mod, "_last_empty_finish_reason", "")
    assert empty_response_explanation() == ""


# ══════════════════════════════════════════════════════════════════════
# 4. 合并：旧的重复 key 已删除，且没有别的代码还在用它
# ══════════════════════════════════════════════════════════════════════

def _locale_keys(path: str) -> set[str]:
    import yaml

    with open(path, "r", encoding="utf-8") as fh:
        return flatten_keys(yaml.safe_load(fh) or {})


def test_duplicate_commands_key_is_gone_from_both_locales():
    d = locales_dir()
    for name in ("zh.yaml", "en.yaml"):
        keys = _locale_keys(os.path.join(d, name))
        assert "commands.empty_response" not in keys, (
            f"{name}: 旧说法必须删除（合并到 loop.* 单一真源）"
        )
        assert {"loop.max_turns_no_text", "loop.empty_budget_exhausted",
                "loop.empty_genuine"} <= keys


def test_no_code_references_the_removed_key():
    """全仓扫一遍：删除的 key 不得再被**调用**（否则线上静默回落成 key 名）。

    用 AST 找 ``xxx.t("commands.empty_response")`` 这类真实调用 —— 注释与 docstring
    里的历史说明不算引用（那里提到它，恰恰是为了讲清「为什么合并」）。
    """
    import ast

    repo = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    removed = "commands.empty_response"
    offenders: list[str] = []

    for root, dirs, files in os.walk(os.path.join(repo, "src")):
        dirs[:] = [x for x in dirs if x != "__pycache__"]
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(root, name)
            with open(path, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=path)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if not (isinstance(func, ast.Attribute) and func.attr == "t"):
                    continue
                if not node.args:
                    continue
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and arg.value == removed:
                    offenders.append(f"{path}:{node.lineno}")

    assert offenders == [], f"仍有代码在取旧 key：{offenders}"


# ══════════════════════════════════════════════════════════════════════
# 5. 出口枚举与文案必须对得上（新增出口时文案不能漏）
# ══════════════════════════════════════════════════════════════════════

def test_every_exit_reason_is_covered_by_the_single_source():
    """每个 ``EXIT_*`` 都有确定行为：要么有文案，要么明确「不生成文案」。

    用模块属性扫描而不是硬编码列表 —— 以后新增出口会被自动纳入，不会漏。
    """
    reasons = [
        value
        for name, value in vars(loop_mod).items()
        if name.startswith("EXIT_") and isinstance(value, str)
    ]
    assert len(reasons) >= 5, f"出口枚举疑似缺失：{reasons}"
    for reason in reasons:
        text = empty_reply_text(reason)
        if reason in (EXIT_MAX_TURNS_EXHAUSTED, EXIT_EMPTY_CONTENT):
            assert text.strip(), f"{reason} 必须有文案"
        else:
            assert text == "", f"{reason} 不该生成空回复文案"
