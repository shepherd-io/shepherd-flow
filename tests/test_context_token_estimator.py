"""CJK 感知的 token 估算（GitHub #615 · 0.10.1 M2）。

钉住 D1（0.10.1-615 CJK token 估算修正）§二 的口径：

1. ``TokenBudget.estimate_tokens`` 是唯一估算真源：ASCII 快路径
   ``max(1, (len + 3) // 4)``（旧 ``len // 4`` 向上取整），非 ASCII 用 CJK 区
   正则逐字 1 token + 其余 UTF-8 字节 / 4 向上取整；空串仍 1；孤立代理项不抛。
2. 旧口径（``ensure_ascii=True`` + ``len // 4``）把中文抬高到约 1.5 token/字，
   v0.9.3 报告实测 est/real = 1.288；修正后同一文本 est/real ≤ 1.05，
   且落在 ``[0.5 * len, 1.5 * len]`` 校准区间内（既不虚高也不低估）。
3. 两处序列化（``core/loop.py::_estimate_serialized_tokens`` /
   ``context/compressor.py::_message_estimate_tokens``）改
   ``ensure_ascii=False``，同输入同值；``check_context_budget`` 对中文不再
   提前判 overflow。
"""

from __future__ import annotations

import json

import pytest

from shepherd.context.budget import TokenBudget
from shepherd.context.compressor import _message_estimate_tokens
from shepherd.core.loop import _estimate_serialized_tokens, check_context_budget

#: 冻结基线：v0.9.3 报告里同一段中文的旧口径 est/real（不依赖外部 tokenizer）。
LEGACY_EST_REAL_RATIO = 1.288

#: 固定中文样例（混合少量英文术语/数字，贴近真实对话）。
SAMPLE_TEXT = (
    "上下文预算的估算口径决定了压缩何时触发。旧的实现把每个汉字转义成六个 ASCII 字符，"
    "再按四个字符折算一个 token，于是每个汉字被算成一点五个 token，比真实分词结果高出一大截。"
    "修正之后，CJK 区字符按一字一个 token 计，其余字符按 UTF-8 字节数除以四向上取整，"
    "既不引入新的分词依赖，也不会把窗口预算低估到危险的程度（详见 issue 615 的复测记录）。"
)


def _legacy_estimate_tokens(text: str) -> int:
    """旧口径的估算（``json.dumps(..., ensure_ascii=True)`` 后 ``len // 4``）。"""
    return max(1, len(json.dumps(text, ensure_ascii=True)) // 4)


# ══════════════════════════════════════════════════════════════════════
# 1. 基本口径
# ══════════════════════════════════════════════════════════════════════

def test_empty_string_stays_one():
    assert TokenBudget.estimate_tokens("") == 1


@pytest.mark.parametrize(
    "text",
    ["a", "hello", "hello world", "def foo(x): return x + 1", "x" * 1000],
)
def test_ascii_matches_legacy_or_rounds_up_by_one(text: str):
    legacy = max(1, len(text) // 4)
    current = TokenBudget.estimate_tokens(text)
    assert current == max(1, (len(text) + 3) // 4)
    assert 0 <= current - legacy <= 1, "ASCII 只允许向上取整差 1"


def test_four_chinese_chars_are_about_four_tokens():
    assert TokenBudget.estimate_tokens("你好世界") == 4
    assert TokenBudget.estimate_tokens("测试中文") == 4
    # 旧口径下这 4 字是 6 token（每个转义成 6 字符 / 4）
    assert _legacy_estimate_tokens("你好世界") > 4


def test_mixed_cjk_and_ascii():
    # 2 个汉字 + " world 123"（10 字节 ASCII ⇒ ceil(10/4)=3）⇒ 5
    assert TokenBudget.estimate_tokens("你好 world 123") == 5


def test_emoji_counts_by_utf8_bytes():
    # emoji 不在 CJK 区，4 字节 ⇒ 1 token
    assert TokenBudget.estimate_tokens("\U0001f600") == 1
    assert TokenBudget.estimate_tokens("\U0001f600\U0001f600") == 2
    assert TokenBudget.estimate_tokens("完成\U0001f600") == 3  # 2 汉字 + 1 emoji


def test_cyrillic_uses_utf8_byte_budget():
    # 6 个西里尔字母 = 12 字节 ⇒ ceil(12/4) = 3
    assert TokenBudget.estimate_tokens("Привет") == 3


def test_lone_surrogate_does_not_raise():
    assert TokenBudget.estimate_tokens("\ud800") >= 1
    assert TokenBudget.estimate_tokens("中文\ud800abc") >= 1
    assert TokenBudget.estimate_tokens("\ud800" * 10) >= 1


def test_cjk_ranges_cover_kana_hangul_and_fullwidth():
    # 假名 / 谚文 / 全角标点都落在 CJK 区，同样 1 字 1 token
    assert TokenBudget.estimate_tokens("こんにちは") == 5
    assert TokenBudget.estimate_tokens("안녕하세요") == 5
    assert TokenBudget.estimate_tokens("，。！？") == 4


# ══════════════════════════════════════════════════════════════════════
# 2. 校准：不再虚高，也不低估
# ══════════════════════════════════════════════════════════════════════

def test_chinese_sample_within_calibration_band():
    text = SAMPLE_TEXT
    current = TokenBudget.estimate_tokens(text)
    legacy = _legacy_estimate_tokens(text)
    length = len(text)

    # 不虚高：不超过旧的 1.5 倍口径；不低估：不低于 0.5 token/字
    assert current <= length * 1.5
    assert current >= int(length * 0.5)
    assert current < legacy


def test_sample_est_over_real_drops_below_one_point_zero_five():
    text = SAMPLE_TEXT
    legacy = _legacy_estimate_tokens(text)
    real_tokens = round(legacy / LEGACY_EST_REAL_RATIO)

    # 基线本身：旧口径 est/real ≈ 1.288
    assert legacy / real_tokens == pytest.approx(LEGACY_EST_REAL_RATIO, abs=0.02)

    current = TokenBudget.estimate_tokens(text)
    assert current / real_tokens <= 1.05, "修正后 est/real 必须降到 ≤ 1.05"
    assert current / real_tokens >= 0.5, "上界近似也不得低到离谱"


# ══════════════════════════════════════════════════════════════════════
# 3. 两处序列化同源同值
# ══════════════════════════════════════════════════════════════════════

def test_two_serializers_agree_on_chinese_payload():
    msg = {
        "role": "user",
        "content": "请把这段中文上下文估算一下：预算、压缩、阈值",
    }
    loop_est = _estimate_serialized_tokens(msg)
    comp_est = _message_estimate_tokens(msg)
    assert loop_est == comp_est
    # 中文不再被转义成 \uXXXX 抬高估算
    assert "\\u" not in json.dumps(msg, ensure_ascii=False, sort_keys=True)
    escaped = max(
        1,
        len(
            json.dumps(msg, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        )
        // 4,
    )
    assert loop_est < escaped


def test_serialized_estimator_counts_plain_system_prompt():
    text = "你是牧羊人。" * 10  # 6 字 × 10 = 60 汉字 ⇒ 约 60 token
    est = _estimate_serialized_tokens(text)
    assert 60 <= est <= 70
    assert _estimate_serialized_tokens("") == 0
    assert _estimate_serialized_tokens(None) == 0
    assert _estimate_serialized_tokens([]) == 0


def test_serializer_fallback_uses_same_estimator():
    class _Unserializable:
        def __str__(self) -> str:
            return "无法序列化对象" * 4

    est = _estimate_serialized_tokens({"bad": _Unserializable()})
    assert est > 0

    msg = {"role": "user", "content": "回退路径中文消息"}
    assert _message_estimate_tokens({"bad": _Unserializable()}) >= 1
    assert _message_estimate_tokens(msg) == _estimate_serialized_tokens(msg)


# ══════════════════════════════════════════════════════════════════════
# 4. 预算闸：中文不再提前触发 overflow
# ══════════════════════════════════════════════════════════════════════

def test_check_context_budget_chinese_does_not_overflow_early():
    content = "中" * 2000
    messages = [{"role": "user", "content": content}]

    check = check_context_budget(
        messages,
        None,
        None,
        context_length=2500,
        max_tokens=100,
        window_source="explicit",
    )
    # 新口径：2000 汉字 ≈ 2000 token + 少量 JSON 结构 ⇒ +100 仍 < 2500
    assert check.messages_tokens == pytest.approx(2000, abs=20)
    assert not check.overflow

    # 旧口径（ensure_ascii=True + len//4）会把同一份中文算成约 3000 ⇒ 误报 overflow
    legacy_serialized = json.dumps(
        messages, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    )
    assert max(1, len(legacy_serialized) // 4) + 100 > 2500

    # 窗口确实不够时仍然拒绝（安全断言不放宽）
    tight = check_context_budget(
        messages,
        None,
        None,
        context_length=1500,
        max_tokens=100,
    )
    assert tight.overflow


def test_check_context_budget_counts_chinese_system_prompt_once():
    system = "系统提示词" * 100  # 500 汉字
    check = check_context_budget(
        [{"role": "user", "content": "你好"}],
        system,
        None,
        context_length=100_000,
        max_tokens=100,
    )
    assert 500 <= check.system_tokens <= 520
    assert check.estimated_tokens == check.system_tokens + check.messages_tokens
