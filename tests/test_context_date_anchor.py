"""上下文日期锚（#459）：Zone 3 里的日粒度「今天几号」· Day-granular date anchor.

模型自己拿不到「今天几号」⇒ 它只能猜日期，猜错时 ``session_search`` 返回一个
看起来正常的 0 命中（静默错答）。这里钉四条纪律：

① **形状** —— ``Today: YYYY-MM-DD (ddd) · <tz> (UTC±HH:MM)``（日粒度，不带分钟级时间戳）
② **同日稳定** —— 同一天内多次构建，system_parts 逐字节一致（prompt-cache 友好）
③ **跨日变化** —— 日期翻转后锚点跟着变，且**只有**锚点变
④ **不污染稳定区** —— Zone 1/2（稳定 prompt-cache 前缀）里一个日期字符都没有；
   锚点落在 Zone 3（易变区），且在共享感知信号之前
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from shepherd.context.builder import ContextBuilder, render_date_anchor
from shepherd.memory_backend import ImprintBackend

SHANGHAI = ZoneInfo("Asia/Shanghai")
ANCHOR_MARK = "## 日期锚 · Date anchor"
ZONE3_MARK = "Zone 3: 你要做什么"


def _sh(year: int, month: int, day: int, hour: int = 10, minute: int = 30) -> datetime:
    """一个 Asia/Shanghai 的时刻（测试注入的时钟）。"""
    return datetime(year, month, day, hour, minute, tzinfo=SHANGHAI)


@pytest.fixture
def make_builder(tmp_path):
    """造一个时钟可注入的 ContextBuilder（库路径全在 tmp 下，不碰生产）。"""
    backend = ImprintBackend(str(tmp_path / "memory.db"))

    def _make(clock):
        return ContextBuilder(
            backend,
            skills_dir="",
            db_path=str(tmp_path / "memory.db"),
            clock=clock,
        )

    return _make


# ── ① 形状 ─────────────────────────────────────────────────────────────


def test_anchor_renders_date_weekday_and_zone():
    text = render_date_anchor(_sh(2026, 12, 28))

    assert ANCHOR_MARK in text
    assert "Today: 2026-12-28 (Mon) · Asia/Shanghai (UTC+08:00)" in text
    # 日粒度：不给分钟级时间戳（同日内不许随时间流逝而变）
    assert "10:30" not in text and "2026-12-28 10" not in text


def test_anchor_renders_without_injected_clock_from_server_local_time():
    """不注入时钟也能渲染（默认 = 服务器本地时间），且带 Today: 行。"""
    text = render_date_anchor()
    assert ANCHOR_MARK in text
    assert "Today: 20" in text and "UTC" in text


def test_anchor_is_byte_stable_within_the_same_day():
    """同一天 00:00:01 与 23:59:59 渲染结果逐字节相同。"""
    early = render_date_anchor(_sh(2026, 12, 28, 0, 0).replace(second=1))
    late = render_date_anchor(_sh(2026, 12, 28, 23, 59).replace(second=59))

    assert early == late


def test_anchor_flips_only_when_the_day_flips():
    before = render_date_anchor(_sh(2026, 12, 28, 23, 59))
    after = render_date_anchor(_sh(2026, 12, 29, 0, 0))

    assert before != after
    assert "Today: 2026-12-28 (Mon)" in before
    assert "Today: 2026-12-29 (Tue)" in after


# ── ② ③ ④ 落位：Zone 3 · 同日稳定 · 跨日只动锚点 · 不污染 Zone 1/2 ──────────


@pytest.mark.asyncio
async def test_anchor_lands_in_zone3_and_never_in_the_stable_prefix(make_builder):
    """锚点必须在 Zone 3（易变区），Zone 1/2（稳定 prompt-cache 前缀）里零日期。"""
    builder = make_builder(lambda: _sh(2026, 12, 28))
    ctx = await builder.build(soul_md="soul", agent_profile="test")

    parts = ctx.system_parts
    i_zone3 = next(i for i, p in enumerate(parts) if ZONE3_MARK in p)
    i_anchor = next(i for i, p in enumerate(parts) if "Today: 2026-12-28" in p)

    assert i_zone3 < i_anchor                      # 在 Zone 3 里
    stable_prefix = parts[:i_zone3]
    assert not [p for p in stable_prefix if "Today:" in p or ANCHOR_MARK in p]
    assert not [p for p in stable_prefix if "2026-12-28" in p]


@pytest.mark.asyncio
async def test_anchor_precedes_perceived_signals_in_zone3(make_builder):
    """Zone 3 内部的顺序：日期锚在前、共享感知信号在后（信号每轮消费，锚每轮重算）。"""
    builder = make_builder(lambda: _sh(2026, 12, 28))
    builder.set_perceived_signals("## 共享感知\n- 别的成员刚做了 X")

    ctx = await builder.build(soul_md="soul", agent_profile="test")
    parts = ctx.system_parts
    i_anchor = next(i for i, p in enumerate(parts) if ANCHOR_MARK in p)
    i_signal = next(i for i, p in enumerate(parts) if "共享感知" in p)

    assert i_anchor < i_signal


@pytest.mark.asyncio
async def test_same_day_rebuilds_are_byte_identical(make_builder):
    """同日两次构建（09:00 与 18:00）⇒ system_parts 逐字节一致（缓存前缀不被撕）。"""
    morning = make_builder(lambda: _sh(2026, 12, 28, 9, 0))
    evening = make_builder(lambda: _sh(2026, 12, 28, 18, 0))

    ctx_a = await morning.build(soul_md="soul", agent_profile="test")
    ctx_b = await evening.build(soul_md="soul", agent_profile="test")

    assert ctx_a.system_parts == ctx_b.system_parts
    anchor = next(p for p in ctx_a.system_parts if ANCHOR_MARK in p)
    assert "Today: 2026-12-28 (Mon)" in anchor


@pytest.mark.asyncio
async def test_cross_day_rebuild_changes_only_the_anchor(make_builder):
    """跨日重新构建：唯一差异就是日期锚；Zone 1/2 稳定区逐字节不变。"""
    day1 = make_builder(lambda: _sh(2026, 12, 28, 23, 59))
    day2 = make_builder(lambda: _sh(2026, 12, 29, 0, 1))

    ctx1 = await day1.build(soul_md="soul", agent_profile="test")
    ctx2 = await day2.build(soul_md="soul", agent_profile="test")

    parts1, parts2 = ctx1.system_parts, ctx2.system_parts
    assert len(parts1) == len(parts2)
    diff = [i for i, (a, b) in enumerate(zip(parts1, parts2)) if a != b]

    anchor_idx = [i for i, p in enumerate(parts1) if ANCHOR_MARK in p]
    assert anchor_idx == diff                        # 只有锚点不同
    assert "Today: 2026-12-29 (Tue)" in parts2[anchor_idx[0]]

    i_zone3 = next(i for i, p in enumerate(parts1) if ZONE3_MARK in p)
    assert parts1[:i_zone3] == parts2[:i_zone3]     # 稳定前缀逐字节一致
