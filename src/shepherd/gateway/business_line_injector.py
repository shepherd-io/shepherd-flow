"""业务线注入渲染 —— 四段式装配块 + 可见回执（一条消息**至多一块**装配内容）。

机制（设计 §4.2 注入 / §5.3 可见回执）：

- **一次注入**：装配是确定性查表（判断只在定义期做一次），执行期零推理 ⇒ 结果确定、不漂移。
- **代价**：模型不再二次分析，也就**不再自我纠错** ⇒ **可见回执不是可选项**，而是本机制
  能安全运行的前提 —— 回执把「命中哪条业务线、依据哪个词、装了哪些件、host 是什么」
  摆到台面上，由**用户**成为纠错回路。
- **一源两用**：回执字段与采集字段同源（``BusinessLineHit`` 逐字段对齐设计 §6.2），
  批次 2 直接落这一份，不另造一份。

Design: docs/design/business-line.md
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional

from ..flow.business_line import (
    Assembly,
    BusinessLineHit,
    build_hit,
    load_all,
    resolve,
)

# 四段式标题（设计 §4.2 固定文本）。
SEGMENT_SKELETON = "▌一、骨架（按序执行，检查点未过不得推进）"
SEGMENT_CHECKLISTS = "▌二、本环境清单（逐项勾选）"
SEGMENT_CAPABILITIES = "▌三、本业务能力（按需调用）"
SEGMENT_TOOLS = "▌四、工具与边界"

_EMPTY_ITEM = "- （无）"


def _format_list(items: Iterable[str]) -> str:
    """把件名列表渲染成 ``[a, b]``（空 → ``[]``）—— 稳定、可 diff。"""
    seq = list(items)
    return "[" + ", ".join(seq) + "]" if seq else "[]"


def _format_pieces(assembly: Assembly) -> str:
    """「装了哪些件」—— 回执与装配标题共用的一段。"""
    return (
        f"骨架={assembly.skeleton}；"
        f"清单={_format_list(assembly.checklists)}；"
        f"能力={_format_list(assembly.capabilities)}；"
        f"知识={_format_list(assembly.knowledge)}；"
        f"工具={_format_list(assembly.tools)}"
    )


def render_receipt(hit: BusinessLineHit, assembly: Optional[Assembly] = None) -> str:
    """可见回执一行：**命中哪条业务线 · 依据哪个词 · 装了哪些件 · host 是什么**。

    Args:
        hit: 命中事件（回执字段 = 采集字段，同一份）。
        assembly: 已解析的装配单（提供时补上「装了哪些件」）。
    """
    chosen = hit.chosen or "（未定）"
    by_word = ""
    confidence = ""
    for cand in hit.candidates:
        if cand.get("line") == hit.chosen:
            by_word = str(cand.get("matched_by", ""))
            confidence = str(cand.get("confidence", ""))
            break

    parts = [f"命中业务线 {chosen}"]
    if by_word:
        parts.append(f"依据「{by_word}」")
    if confidence:
        parts.append(f"置信 {confidence}")
    parts.append(f"host={hit.host or '（未判定）'}")
    if assembly is not None:
        parts.append(f"装配 {_format_pieces(assembly)}")
    return " · ".join(parts)


def render_assembly(assembly: Assembly, hit: Optional[BusinessLineHit] = None) -> str:
    """渲染**一块**四段式装配内容（骨架 / 本环境清单 / 本业务能力 / 工具与边界）。

    业务线只持引用、不持正文 ⇒ 本块给出**件名与走向**（正文由流程/清单技能各自提供），
    并附可见回执。同一消息调用一次 ⇒ 只注入一块，不重复。
    """
    lines: list[str] = [f"【业务线：{assembly.name} · host={assembly.host}】"]
    if hit is not None:
        lines.append(f"> 🧾 回执 · receipt：{render_receipt(hit, assembly)}")
    lines.append("")

    lines.append(SEGMENT_SKELETON)
    lines.append(f"- {assembly.skeleton}（流程技能 · 按序执行，正文见其 SKILL.md 的 PROCESS_STEPS）")
    lines.append("")

    lines.append(SEGMENT_CHECKLISTS)
    if assembly.checklists:
        for name in assembly.checklists:
            lines.append(f"- {name}（清单技能 · 逐项勾选，正文见其 SKILL.md）")
    else:
        lines.append(_EMPTY_ITEM)
    lines.append("")

    lines.append(SEGMENT_CAPABILITIES)
    if assembly.capabilities or assembly.knowledge:
        for name in assembly.capabilities:
            lines.append(f"- {name}（能力技能 · 按需调用）")
        for name in assembly.knowledge:
            lines.append(f"- {name}（知识技能 · 按需参考）")
    else:
        lines.append(_EMPTY_ITEM)
    lines.append("")

    lines.append(SEGMENT_TOOLS)
    if assembly.tools:
        lines.append("- 工具：" + "、".join(assembly.tools))
    else:
        lines.append("- 工具：（无声明）")
    lines.append(
        "- 边界：本装配为**确定性查表**（业务线只持引用、不持正文）；"
        "若与实际需要不符，请直接指出 —— 回执即纠错回路。"
    )
    return "\n".join(lines)


def render_candidates(hit: BusinessLineHit) -> str:
    """多命中 ⇒ **不出装配单**，列候选反问用户（设计 §5.2：出错代价高，宁可让用户点一下）。"""
    lines = [
        "【业务线命中多个候选 — 请确认】",
        "本次消息命中多条业务线，**不出装配单**（装错清单会带着错的要点执行）。",
    ]
    for idx, cand in enumerate(hit.candidates, start=1):
        lines.append(
            f"{idx}. {cand.get('line', '')}"
            f"（依据「{cand.get('matched_by', '')}」 · 置信 {cand.get('confidence', '')}）"
        )
    lines.append("请回复要使用哪一条（或说明都不需要）。")
    return "\n".join(lines)


@dataclass
class InjectionPlan:
    """一次命中路径的完整产物：**事件与注入同源**。

    Attributes:
        hit: 命中事件（批次 2 采集直接落这份，设计 §6.2）。
        assembly: 单命中时的装配单；未命中 / 多命中为 ``None``。
        text: 注入内容 —— 单命中 = 四段式装配块；多命中 = 候选反问块；未命中 = 空串。
            **恒为「至多一块」**，不重复注入。
    """

    hit: BusinessLineHit
    assembly: Optional[Assembly] = None
    text: str = ""


def plan_injection(
    text: str,
    host: str = "",
    *,
    definitions: Optional[dict[str, Any]] = None,
    dirs: Optional[Iterable[str]] = None,
    profile: str = "",
    chat_id: str = "",
    ts: str = "",
) -> InjectionPlan:
    """命中路径单一入口：``消息 × host → (命中事件, 至多一块注入内容)``。

    - 单命中 ⇒ 解析装配单 + 渲四段式（含回执）
    - 多命中 ⇒ 候选反问块（**不装配**）
    - 未命中 ⇒ 空块（漏命中走「弱信号反问」，由上层按同策处理，设计 §5.6）

    装配出错（host 不受支持）⇒ 显式 ``BusinessLineError`` 冒泡，不静默退化。
    """
    hit = build_hit(
        text,
        host,
        definitions=definitions,
        dirs=dirs,
        profile=profile,
        chat_id=chat_id,
        ts=ts,
    )
    if hit.decision == "auto":
        # 用**与命中同一份**定义集解析装配单（同源 ⇒ 不会出现「命中 A、装配到 B」）。
        lines = definitions if definitions is not None else load_all(dirs=dirs)
        assembly = resolve(hit.chosen, host, definition=lines[hit.chosen])
        return InjectionPlan(hit=hit, assembly=assembly, text=render_assembly(assembly, hit))
    if hit.decision == "asked":
        return InjectionPlan(hit=hit, assembly=None, text=render_candidates(hit))
    return InjectionPlan(hit=hit, assembly=None, text="")
