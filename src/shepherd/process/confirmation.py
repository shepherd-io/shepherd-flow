"""确认闸门 · 统计档驱动确认强度 —— 骨架与业务线的接缝。

为什么需要这一层：``process/engine.py`` 的确认闸门原本只看**模板静态档位**
（``draft`` / ``beta`` / ``stable`` / ``mature``），而「该不该逐步确认」在业务线侧
已经有统计答案（``track_level``，由 ``learning/business_line_analyzer.py::
recommend_track_level`` 从事件语料推导）。**只写不读 = 哑数据**：统计必须能改变
下一次的判断（设计 §6.7 埋点纪律）。本模块就是那次「改变」的落点。

两个档位词汇的分工（设计 §七 命名一致性）：

- **确认档 ``confirmation_level``**（步骤侧，本模块）：模板静态声明的**兜底**档位。
  ``draft`` 逐步确认（首步直通）· ``beta`` 前两步直通 · ``stable`` / ``mature`` 直通。
- **统计档 ``track_level``**（业务线侧，``flow/business_line.py``）：由统计推导。
  低档 ⇒ 每次反问（裸容器）· 高档 ⇒ 直通。

折叠表（设计 §6.6）：

=====================  ==========================  ==========================
``track_level``        ``confirmation_level``      行为
``low``                ``draft``                   逐步确认（每次反问）
``high``               ``stable``                  直通
（未定 / 空 / 未知）    —— 回退模板静态档            逐字保持旧行为
=====================  ==========================  ==========================

**统计优先、静态兜底**：业务线有统计档 ⇒ 覆盖模板静态档（设计 §6.6「把静态档位换成
由统计推导的档位」）；查不到即回退静态档，**不因统计缺位而中断流程执行**。

关联把手是**模板名 = 骨架流程技能名 = 业务线 ``skeleton``**：模板由骨架技能解析而来
（``process/template.py::parse_template_from_skill_md``，设计 §3.1），装配解析
（``flow/business_line.py::resolve``）产出的骨架就是同一条链路 —— 不需要第二张映射表。

设计依据 · Design: docs/design/business-line.md §6.6（回写、验证与置信档）·
        §七（命名一致性）；docs/design/flow-engine.md §4.6（确认闸门）
"""

from __future__ import annotations

import logging
from typing import Callable, Iterable, Optional

logger = logging.getLogger(__name__)

# ── 确认档（模板静态档位）· Confirmation levels ─────────────────────────

CONFIRMATION_DRAFT = "draft"
CONFIRMATION_BETA = "beta"
CONFIRMATION_STABLE = "stable"
CONFIRMATION_MATURE = "mature"

#: 合法确认档（**单一真源**：``process/template.py`` 的校验复用此常量）。
CONFIRMATION_LEVELS = (
    CONFIRMATION_DRAFT,
    CONFIRMATION_BETA,
    CONFIRMATION_STABLE,
    CONFIRMATION_MATURE,
)

#: 直通档：不再逐步确认。
STRAIGHT_THROUGH_LEVELS = frozenset({CONFIRMATION_STABLE, CONFIRMATION_MATURE})

# ── 统计档 → 确认档（设计 §6.6）· Track level → confirmation level ──────

TRACK_LEVEL_LOW = "low"
TRACK_LEVEL_HIGH = "high"

#: 折算表：低档 ⇒ 每次反问（等价 ``draft``）；高档 ⇒ 直通（等价 ``stable``）。
TRACK_LEVEL_TO_CONFIRMATION = {
    TRACK_LEVEL_LOW: CONFIRMATION_DRAFT,
    TRACK_LEVEL_HIGH: CONFIRMATION_STABLE,
}


def confirmation_level_for_track_level(track_level: str) -> str:
    """统计档折算确认档；**未定（空 / 未知值）⇒ 空串**（交由调用方回退静态档）。

    未知值不当成高档 —— 拿不准时走保守（``draft`` 由调用方的回退路径给出）。
    """
    return TRACK_LEVEL_TO_CONFIRMATION.get((track_level or "").strip().lower(), "")


def track_level_for_skeleton(
    skeleton: str,
    *,
    definitions: Optional[dict] = None,
    dirs: Optional[Iterable[str]] = None,
) -> str:
    """按**骨架名**找业务线的统计档（``key × host → 装配单``的同一把手）。

    多条业务线共享同一骨架时**取最保守**：只要有一条低档 ⇒ 低档（安全的自动回退，
    设计 §6.6）；只有全部高档才高档。任何非 ``high`` 的取值（含未知值）都算低档。

    定义集加载失败或无匹配 ⇒ 空串（调用方回退模板静态档）：**统计缺位不得中断执行**。
    """
    name = (skeleton or "").strip()
    if not name:
        return ""
    try:
        from ..flow import business_line as BL

        lines = definitions if definitions is not None else BL.load_all(dirs=dirs)
    except Exception as exc:  # noqa: BLE001 - 统计缺位 ⇒ 回退静态档，不阻断流程
        logger.warning("业务线定义加载失败，确认档回退模板静态档 · fall back to static level: %s", exc)
        return ""

    levels = [
        (line.track_level or "").strip().lower()
        for line in lines.values()
        if (line.skeleton or "").strip() == name and (line.track_level or "").strip()
    ]
    if not levels:
        return ""
    return TRACK_LEVEL_HIGH if all(level == TRACK_LEVEL_HIGH for level in levels) else TRACK_LEVEL_LOW


def confirmation_level_for_skeleton(
    skeleton: str,
    *,
    definitions: Optional[dict] = None,
    dirs: Optional[Iterable[str]] = None,
) -> str:
    """骨架 → 确认档（统计优先）；无统计 ⇒ 空串（调用方回退静态档）。"""
    return confirmation_level_for_track_level(
        track_level_for_skeleton(skeleton, definitions=definitions, dirs=dirs)
    )


def business_line_confirmation_resolver(
    *, dirs: Optional[Iterable[str]] = None
) -> Callable[[str], str]:
    """给 :class:`~shepherd.process.engine.ProcessEngine` 用的解析器。

    按模板名（= 骨架名）记忆，避免逐步重复读定义；返回值语义：确认档，或空串 =
    「无统计 ⇒ 用模板静态档」。
    """
    cache: dict[str, str] = {}

    def resolve(template_name: str) -> str:
        key = (template_name or "").strip()
        if key not in cache:
            cache[key] = confirmation_level_for_skeleton(key, dirs=dirs)
        return cache[key]

    return resolve
