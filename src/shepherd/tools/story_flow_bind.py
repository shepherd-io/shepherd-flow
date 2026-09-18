"""story_flow_bind tool — Story ↔ 流程的**显式绑定通道** · Explicit Story↔Flow binding.

问题 · Problem（本次链路复盘暴露）
--------------------------------
``flow/trigger.py`` 的 ``bind_flow()`` 是「机械写入」原语，但**生产代码零调用点** ——
「回复流程名 → 框架机械写入」这条承诺只由飞书人类消息路径的
``run_feishu._resolve_auto_story`` 兑现。于是：

- ``flute-request`` 建出来的 Story（``flow_status = pending_selection / unbound``）
  **没有任何正常路径可绑**，智能体只能手工 ``story_create(entity="phase")`` 搭阶段；
- 流程选择留在了「回复流程名」这个**会话动作**里，没有写进 Story ——
  与「审批状态留在会话里」是同一类病：**该持久化的东西留在了会话里**。

本工具把 ``bind_flow()`` 接到**显式通道**上：可审计、可幂等、可被智能体主动调用。
与智能体侧周期任务通道（``tools/cron_tool.py``）同一个思路 —— 状态落到显式调用，
而不是藏在会话动作里。

四条边界（逐条可测 · each testable）
----------------------------------
1. **显式** —— ``flow`` 必须由调用方给出；缺失 → 拒绝。本工具**不代替匹配**
   （唯一命中 / 多候选判定属于 ``trigger_story`` 的两阶段绑定，见
   ``flow/trigger.py``）。「让工具自己挑一个」正是要避免的隐式路径。
2. **已知** —— ``flow`` 必须 ∈ ``flow.trigger.known_flows()``（唯一真源 =
   FlowEnforcer 规则集的 RUN_FLOW + auto_story 集合，与机械匹配同源）。
   未知 → 拒绝并附可选清单 —— 禁止凭空生成流程名。
   规则集不可用 → 同样拒绝（fail-closed，不放行任意流程名）。
3. **幂等** —— 已绑定同一 flow → 不改写、不重复建 Phase/Task
   （``bind_flow`` 按「Story 已有阶段」跳过重建）；重复调用不产生第二套结构。
4. **不静默改绑** —— 已有阶段且已绑定**另一个** flow → 拒绝。
   悄悄换掉流程名会让「流程名 ↔ 阶段结构」对不上，宁可显式报错。

有意不提供 · Deliberately absent
--------------------------------
- ``candidates`` / ``auto`` —— 候选由机械匹配给出（``trigger_story`` 的
  ``format_flow_pending_question``）；本工具只接受**确定值**。
- ``unbind`` / ``rebuild`` —— 解绑是会话动作（``story_bind``）；
  「拆掉已有阶段重建」是破坏性动作，不该藏在绑定通道里。

审计 · Audit
-----------
写入走 ``flow.trigger.bind_flow`` → ``flow.db.record_flow_binding``，
``bound_by`` / ``reason`` / ``source`` 三者一起落库（谁绑的、为什么、怎么来的）。
``source=scanner``：本通道是智能体工具代选/转述，不是人类在界面上直接指定
（``explicit`` 只留给人类/操作者显式指定的来源，见 ``flow.trigger`` 来源口径）。

Design: docs/design/flow-engine.md
"""

from __future__ import annotations

import json
import logging
from typing import Any

from ..flow import trigger as story_trigger
from ..flow.db import ensure_schema, get_story_opt, get_story_phases, list_flow_bindings
from ..locales import LocaleManager

logger = logging.getLogger(__name__)

# ── Gateway 注入 · Injected by Gateway at init ──
_locales = LocaleManager()


def set_locale(lang: str) -> None:
    """设置返回消息语言 · Set locale (Gateway aligns it with the status reporter)."""
    global _locales
    _locales = LocaleManager(lang)


def _t(key: str, **kwargs: Any) -> str:
    return _locales.t(f"story_flow_bind.{key}", **kwargs)


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _reject(code: str, message: str, **extra: Any) -> str:
    """边界拒绝 / 校验失败 —— 明确可读，且**没有任何落库**。"""
    return _dumps({"status": "rejected", "error": code, "message": message, **extra})


def _ok(status: str, message: str, **extra: Any) -> str:
    return _dumps({"status": status, "message": message, **extra})


def _caller() -> str:
    """当前调用者 profile · Caller profile id (identity source: security/roles)。

    身份取自框架（``SHEPHERD_PROFILE``），**不取**工具参数 —— 绑定历史里的
    ``bound_by`` 必须是可核对的调用方，而不是模型自述。
    """
    try:
        from ..security.roles import current_profile_id

        return current_profile_id()
    except Exception as exc:  # noqa: BLE001 - 身份不可得 → 留空由审计侧体现
        logger.debug("story_flow_bind: caller identity unavailable: %s", exc)
        return ""


def _phase_view(phases: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": p.id,
            "title": p.title,
            "sequence": p.sequence,
            "status": p.status,
        }
        for p in phases
    ]


async def handler(
    story_id: str,
    flow: str = "",
    reason: str = "",
) -> str:
    """把 Story 显式绑定到某个流程，并按模板机械建立阶段 · Bind Story to a flow.

    Args:
        story_id: Story ID（需求单 ID）
        flow: 流程名（必须 ∈ 已知流程型 Flow，见 ``flow.trigger.known_flows()``）
        reason: 绑定原因（可选，落进绑定历史：人类选定 / 提出方回复 / 触发源判定…）

    Returns:
        JSON: ``{status, message, story_id, flow, flow_status, phases_created, phases}``
        —— ``status='bound'`` 本次新绑定；``'unchanged'`` 幂等命中（无重复结构）；
        拒绝时 ``{status: 'rejected', error, message}``。
    """
    story_id = (story_id or "").strip()
    flow_name = (flow or "").strip()

    try:
        ensure_schema()
    except Exception as exc:  # noqa: BLE001 - schema 已存在 / 不可建 → 交由后续读取暴露
        logger.warning("story_flow_bind: ensure_schema failed: %s", exc)

    if not story_id:
        return _reject("story_id_required", _t("story_id_required"))
    if not flow_name:
        # 边界 1：不代替匹配 —— 缺 flow 直接拒绝，绝不「帮它挑一个」
        return _reject("flow_required", _t("flow_required"))

    story = get_story_opt(story_id)
    if story is None:
        return _reject("not_found", _t("not_found", story_id=story_id))

    known = story_trigger.known_flows()
    if not known:
        # 边界 2（fail-closed）：规则集不可用 → 不能判定「已知」，拒绝而不是放行
        return _reject("rules_unavailable", _t("rules_unavailable"))
    if flow_name not in known:
        return _reject(
            "flow_unknown",
            _t("flow_unknown", flow=flow_name, known=", ".join(known)),
            flow=flow_name,
            known_flows=known,
        )

    current = (story.flow or "").strip()
    phases = get_story_phases(story_id)

    # 边界 3：幂等 —— 已绑定同一流程，结构已就位 → 不改写、不重复建
    if current == flow_name:
        return _ok(
            "unchanged",
            _t("unchanged", flow=flow_name, count=len(phases)),
            story_id=story_id,
            flow=flow_name,
            flow_status=story.flow_status,
            phases_created=0,
            phases=_phase_view(phases),
            binding=list_flow_bindings(story_id),
        )

    # 边界 4：已有阶段 + 已绑定别的流程 → 不静默改绑
    if phases and current:
        return _reject(
            "flow_conflict",
            _t("flow_conflict", story_id=story_id, current=current, flow=flow_name,
               count=len(phases)),
            story_id=story_id,
            current_flow=current,
            requested_flow=flow_name,
            phases=_phase_view(phases),
        )

    created = story_trigger.bind_flow(
        story_id,
        flow_name,
        by=_caller(),
        reason=(reason or "").strip() or _t("reason_default"),
        # 来源口径（R4/B3）：本工具是**智能体工具通道**（代选/转述），不是人类在
        # 界面上直接指定 ⇒ 记 `scanner`（机械来源），别冒充「人类显式指定」。
        # 人类选定的语义由 `reason` + ``BIND_SOURCE_HUMAN``（bind_flow 默认）承担。
        source=story_trigger.BIND_SOURCE_SCANNER,
    )

    phases_after = get_story_phases(story_id)
    payload: dict[str, Any] = {
        "story_id": story_id,
        "flow": flow_name,
        "flow_status": story_trigger.FLOW_STATUS_BOUND,
        "phases_created": len(created),
        "phases": _phase_view(phases_after),
        "binding": list_flow_bindings(story_id),
    }

    if not phases_after:
        # 已知流程但无阶段模板：绑定成立，但「不再需要手工建 Phase」这一条不成立 ——
        # 显式说出来（留痕），不让调用方以为结构已经就位。
        return _ok("bound_no_template", _t("no_template", flow=flow_name), **payload)

    return _ok("bound", _t("bound", flow=flow_name, count=len(created)), **payload)


STORY_FLOW_BIND_TOOL_DEF: dict[str, Any] = {
    "name": "story_flow_bind",
    "description": (
        "把 Story 显式绑定到某个流程并按其模板建立阶段 · Bind a Story to a flow.\n"
        "用途：Story 处于「流程待选 / 未绑定流程」状态（如牧笛 request 吸入的需求）时，\n"
        "由智能体在流程确定后机械绑定 —— 可审计、可幂等，不再需要手工建 Phase。\n"
        "flow 必须是**已知流程型流程**（未知名称会被拒绝并返回可选清单）——\n"
        "不要臆造流程名、不要让本工具代替匹配；重复绑定同一流程不会再建一套阶段。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "story_id": {
                "type": "string",
                "description": "Story ID（需求单 ID）",
            },
            "flow": {
                "type": "string",
                "description": (
                    "流程名（如 ops-flow / coding-flow / test-flow），"
                    "必须 ∈ 已知流程型流程"
                ),
            },
            "reason": {
                "type": "string",
                "description": "绑定原因（可选，写入绑定历史：人类选定 / 提出方回复 / 触发源判定）",
            },
        },
        "required": ["story_id", "flow"],
    },
    "handler": handler,
}
