"""空转守卫判据 · tool_loop_guard.

分级与双计数（连续 + 累计）是关键：只数连续会被 `A, B, A, B` 这种交替绕过去，
只数累计会误伤正常轮询（结果会变的调用）。这里把两条判据都钉住。
"""

from __future__ import annotations

from shepherd.core.tool_loop_guard import (
    BLOCK_AFTER_CONSECUTIVE,
    BLOCK_AFTER_TOTAL,
    HALT_AFTER_CONSECUTIVE,
    REMIND_AT_CONSECUTIVE,
    ToolLoopGuard,
    canonical_args,
)


def test_canonical_args_ignores_key_order():
    assert canonical_args({"a": 1, "b": 2}) == canonical_args({"b": 2, "a": 1})
    # 值不同就是不同的调用（不做模糊匹配）
    assert canonical_args({"q": "x"}) != canonical_args({"q": "x "})


def test_reminders_fire_at_configured_counts_only():
    guard = ToolLoopGuard()
    actions = [guard.observe("echo", {"t": "x"}).action for _ in range(7)]
    assert actions[:2] == ["allow", "allow"]
    # 3 与 5 是提醒档，仍然是 allow（照常执行）
    assert REMIND_AT_CONSECUTIVE == (3, 5)
    assert actions.count("deny") == 0


def test_reminder_text_only_on_remind_counts():
    guard = ToolLoopGuard()
    verdicts = [guard.observe("echo", {"t": "x"}) for _ in range(6)]
    assert verdicts[2].reminder and "[framework-note]" in verdicts[2].reminder  # 第 3 次
    assert verdicts[1].reminder == ""                                          # 第 2 次
    assert verdicts[3].reminder == ""                                          # 第 4 次
    assert verdicts[4].reminder                                             # 第 5 次


def test_block_then_halt_for_pure_loop():
    guard = ToolLoopGuard()
    verdicts = [guard.observe("echo", {"t": "x"}) for _ in range(HALT_AFTER_CONSECUTIVE)]
    assert verdicts[BLOCK_AFTER_CONSECUTIVE - 1].action == "deny"
    assert "BLOCKED" in verdicts[BLOCK_AFTER_CONSECUTIVE - 1].reminder
    assert verdicts[HALT_AFTER_CONSECUTIVE - 1].action == "halt"


def test_alternating_calls_hit_the_total_counter():
    """A, B, A, B …：连续计数永远是 1，但累计计数照样能把它抓住。"""
    guard = ToolLoopGuard()
    a_calls = 0
    hit = None
    for i in range(BLOCK_AFTER_TOTAL * 2):
        tool, args = ("a", {"i": 1}) if i % 2 == 0 else ("b", {"i": 2})
        verdict = guard.observe(tool, args)
        if tool == "a":
            a_calls += 1
            if verdict.denied:
                hit = a_calls
                break
    assert hit == BLOCK_AFTER_TOTAL, f"第 {BLOCK_AFTER_TOTAL} 次 A 应被阻止，实际 {hit}"


def test_changed_result_resets_the_total():
    """结果变了 ⇒ 拿到新信息 ⇒ 累计清零（正常轮询不被误伤）。"""
    guard = ToolLoopGuard()
    for i in range(BLOCK_AFTER_TOTAL - 1):
        guard.observe("poll", {"job": "x"})
        guard.note_result("poll", {"job": "x"}, f"status=run#{i}")
    # 累计已接近阈值，但结果一直在变 ⇒ 再来一次仍应放行
    verdict = guard.observe("poll", {"job": "x"})
    assert verdict.action == "allow"


def test_identical_result_keeps_counting():
    guard = ToolLoopGuard()
    for _ in range(BLOCK_AFTER_TOTAL - 1):
        guard.observe("poll", {"job": "x"})
        guard.note_result("poll", {"job": "x"}, "status=running")
    verdict = guard.observe("poll", {"job": "x"})
    assert verdict.denied


# ── 配置覆盖（runtime.tool_loop_guardrails）────────────────────────────

from shepherd.core.tool_loop_guard import ToolLoopLimits, limits_from_config


def test_defaults_when_absent():
    assert limits_from_config({}) == ToolLoopLimits()
    assert limits_from_config({"runtime": {}}) == ToolLoopLimits()


def test_custom_thresholds_applied():
    cfg = {"runtime": {"tool_loop_guardrails": {
        "remind_at": [2, 4],
        "block_after_consecutive": 5,
        "block_after_total": 6,
        "halt_after_consecutive": 7,
        "halt_after_total": 8,
        "args_preview_chars": 120,
    }}}
    lim = limits_from_config(cfg)
    assert lim.remind_at == (2, 4)
    assert lim.block_after_consecutive == 5
    assert lim.args_preview_chars == 120


def test_top_level_section_also_accepted():
    """手工构造的配置（测试夹具）常把段放在顶层 —— 也要认。"""
    lim = limits_from_config({"tool_loop_guardrails": {"halt_after_consecutive": 20}})
    assert lim.halt_after_consecutive == 20


def test_custom_limits_drive_behaviour():
    guard = ToolLoopGuard(limits=ToolLoopLimits(
        remind_at=(2,), block_after_consecutive=4, block_after_total=6,
        halt_after_consecutive=5, halt_after_total=8,
    ))
    verdicts = [guard.observe("echo", {"t": "x"}) for _ in range(5)]
    assert verdicts[1].reminder, "第 2 次应提醒（自定义档位）"
    assert verdicts[3].action == "deny", "第 4 次应阻断（自定义档位）"
    assert verdicts[4].action == "halt", "第 5 次应收手（自定义档位）"


def test_invalid_values_fall_back_and_warn(capsys):
    """坏值只回落那一项，不拖垮整条链路。"""
    lim = limits_from_config({"runtime": {"tool_loop_guardrails": {
        "remind_at": "3,5",
        "block_after_consecutive": 0,
    }}})
    assert lim.remind_at == ToolLoopLimits().remind_at
    assert lim.block_after_consecutive == ToolLoopLimits().block_after_consecutive
    assert "配置有问题" in capsys.readouterr().err


def test_order_violation_falls_back_to_defaults():
    lim = limits_from_config({"runtime": {"tool_loop_guardrails": {
        "block_after_consecutive": 12, "halt_after_consecutive": 8,
    }}})
    assert lim.block_after_consecutive < lim.halt_after_consecutive
