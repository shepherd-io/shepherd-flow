"""``target_ratio`` 已退役（#616）：压缩器不再接受/保存该参数，配置值不影响行为.

设计：``docs/design/configuration.md`` §2.3（压缩键与退役口径）。
"""

from __future__ import annotations

import inspect

import pytest

from shepherd.context.compressor import ContextCompressor


async def _llm(messages, system=None):  # pragma: no cover - 仅构造期用
    return "summary"


def test_compressor_has_no_target_ratio_parameter():
    """参数从签名里删掉，实例也不再保存 ``self.target_ratio``."""
    params = inspect.signature(ContextCompressor.__init__).parameters
    assert "target_ratio" not in params

    comp = ContextCompressor(_llm, protected_recent_turns=3)
    assert comp.protected_recent_turns == 3
    assert not hasattr(comp, "target_ratio")


def test_compressor_rejects_target_ratio_argument():
    """旧调用方传 ``target_ratio=`` ⇒ ``TypeError``（静默忽略等于留下假旋钮）."""
    with pytest.raises(TypeError):
        ContextCompressor(_llm, target_ratio=0.2)  # type: ignore[call-arg]


def test_policy_budget_identical_for_01_vs_04():
    """``target_ratio: 0.1`` 与 ``0.4`` 的预算/策略结论逐字段一致（已退役 = 无效果）."""
    from shepherd.core.loop import resolve_run_context_budget

    def _budget(ratio: float):
        return resolve_run_context_budget(
            {
                "model": {"default": "deepseek-flash"},
                "context": {
                    "compression": {
                        "threshold": 0.5,
                        "target_ratio": ratio,
                        "protect_last_n": 7,
                    }
                },
            }
        )

    low, high = _budget(0.1), _budget(0.4)
    assert low == high
    assert low.ok is True
