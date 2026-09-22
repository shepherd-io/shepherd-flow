"""story_create tool — LLM 创建 Story/Phase/Task 结构.

LLM 自行规划工作结构，通过此工具创建：
- Story（需求单）
- Phase（阶段，属于 Story）
- Task（任务，属于 Phase）

P-Story · 项目上下文（设计 §4.2 P3 · 与 Story 生命周期结合）：
  ``entity='story'`` 支持**可选** ``project`` 参数（项目名或 id）⇒ **创建时即绑定上下文**
  （这条 Story「在哪儿干活」）。三条口径：

    - **给了且存在** ⇒ 创建后立即绑定，返回值带 ``project_scope``（本次范围）
    - **未给** ⇒ **不绑**（**刻意不强制** —— 强制等于逼人干活前先建项目）
    - **给了但不存在** ⇒ **明确报错 + 可用清单**（学 D8 的先例：不静默），
      且 **Story 不创建** —— 否则模型会拿到一张「以为绑上了、实际没绑」的单，重试即重复

Design: Flow 流程引擎优化方案
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from ..flow import projects as project_store
from ..flow.db import (
    ensure_schema,
    create_phase,
    create_task,
    get_story,
    get_phase,
    get_story_phases,
)
from ..flow.project_context import context_dict, resolve_context

logger = logging.getLogger(__name__)


# ── P-Story · 项目上下文（设计 §4.2 P3）· Project context at creation ──

def _caller() -> str:
    """当前调用者 profile · Caller profile id（身份取自框架，**不取**工具参数）.

    与 ``story_flow_bind`` 同款：绑定历史里的 ``bound_by`` 必须是**可核对**的调用方，
    而不是模型自述。身份不可得 ⇒ 留空（审计侧体现），不阻断创建。
    """
    try:
        from ..security.roles import current_profile_id

        return current_profile_id()
    except Exception as exc:  # noqa: BLE001 - 身份不可得不得连累创建
        logger.debug("story_create: caller identity unavailable: %s", exc)
        return ""


def _available_projects() -> list:
    """可用项目清单（名 + id）—— 交给模型**自纠** · Available projects, for correction.

    读不出来 ⇒ 空列表 + 日志（不清单 ≠ 不报错：调用方仍会明确告诉我们「项目不存在」）。
    """
    try:
        return [{"name": p.name, "id": p.id} for p in project_store.list_projects()]
    except Exception as exc:  # noqa: BLE001 - 清单拿不到不阻断报错本身
        logger.warning("story_create: list_projects failed: %s", exc)
        return []


def _unknown_project_error(ref: str) -> str:
    """指定了项目但**不存在** ⇒ 明确报错 + 可用清单（**不静默**、**不建 Story**）.

    学 D8 先例（未知工具名 ⇒ 「不存在 + 可用清单」给模型自纠）：把**可用清单**交出去，
    模型下一次调用就能自己改对；而 Story **不创建** —— 否则「以为绑上了、其实没绑」，
    重试一次即多出一张重复单。
    """
    options = _available_projects()
    return json.dumps({
        "error": f"Project not found: {ref}",
        "message": (
            f"项目不存在 · Project does not exist: {ref}"
            " —— Story **未创建** · the Story was NOT created"
        ),
        "available_projects": options,
        "available_project_names": [p["name"] for p in options],
        "hint": (
            "用已存在的项目名 / id 重试（project=\"<name>\"，清单见 available_projects），"
            "或去掉 project 参数创建（不绑项目）· Retry with an existing project name/id, "
            "or drop `project` to create the Story without a binding."
        ),
    }, ensure_ascii=False)


def _project_scope(story_id: str) -> Optional[dict]:
    """本次范围（**与 ``story_view`` 同一形状**）· The scope, same shape as story_view.

    统一走 ``project_context.context_dict`` —— 展示面不为「项目」自造第二种形状
    （只调它，不改它的解析逻辑）。未绑定 ⇒ ``None``。
    """
    return context_dict(resolve_context(story_id))


def _owner_gate(entity: str, story_id: str) -> Optional[str]:
    """所有权闸（P0 · 设计 §L2.5）· Ownership gate for the story_create tool.

    两个实体各管一条判据（**都在任何写操作之前** —— 拒绝的语义是「什么都没发生」，
    不许出现「建了一半才说不许」）:

      - ``entity='story'``        ⇒ **创建权**：只有本体能创建新 Story（根治点）
      - ``entity='phase'/'task'`` ⇒ **派发权**：拆解 = 派发，只有**所有者**可以

    Returns:
        拒绝时的 JSON 回话；放行 / 不适用 ⇒ ``None``。
    """
    from ..flow import story_owner as owner_model

    if entity == "story":
        judge = owner_model.may_create_story()
        if judge.allowed:
            return None
        return owner_model.refusal_payload(judge, hint=(
            "新 Story / 新会话只能由「本体」创建（与人类确认是所有者的独占职责）。"
            "分身请把结果**交付回派发者**（deliver），由本体决定要不要开新活 · "
            "Only the host may open a new Story; an incarnation reports back instead."
        ))
    if entity in ("phase", "task") and story_id:
        judge = owner_model.may_dispatch(story_id)
        if judge.allowed:
            return None
        return owner_model.refusal_payload(judge, hint=(
            "派发（拆解 / 推进）只随 Story 所有权 —— 只有这条 Story 的所有者可以拆 "
            "Phase / Task。分身只对「派给它的那一条」负责（feedback / deliver）· "
            "Dispatch follows Story ownership; an incarnation only reports back."
        ))
    return None


async def handler(
    entity: str,
    title: str,
    flow: str = "",
    content: str = "",
    story_id: str = "",
    phase_id: str = "",
    sequence: int = 1,
    assignee: str = "",
    project: str = "",
) -> str:
    """创建 Story 结构 · Create Story entity (Story/Phase/Task).

    LLM 自行规划工作结构，通过此工具创建。
    必须先创建 Story → Phase → Task，按层级顺序。

    Args:
        entity: 'story' | 'phase' | 'task'
        title: 实体标题。entity='story' 时 = 需求的一句话摘要（建议 ≤50 字），超 50 字自动截断
        content: 完整需求描述（可选，仅 entity='story' 时使用，title/content 分开落库）
        flow: Flow 模板名（如 "coding-flow"），仅 entity="story" 时有效
        story_id: 所属 Story ID（创建 phase/task 时必填）
        phase_id: 所属 Phase ID（创建 task 时必填）
        sequence: 排序序号（默认 1）
        assignee: 任务负责人 Agent profile ID（创建 task 时可选，用于多 Agent 协作 knock）
        project: 项目名或 id（可选，仅 entity='story' 时有效）⇒ 创建时即绑定「项目上下文」
                 （这次在哪儿干活）；未给 ⇒ 不绑；给了但项目不存在 ⇒ 报错 + 可用清单

    Returns:
        JSON: 创建的实体信息（绑定了项目时附 ``project_scope``）；
        被所有权闸拒绝时返回 ``{"error": "Ownership refused", "reason": …}``
    """
    try:
        ensure_schema()
    except Exception:
        pass

    entity = entity.lower().strip()

    # ── 🚫 所有权闸（P0 · 设计 §L2.5）· Ownership gates ─────────────────
    refusal = _owner_gate(entity, story_id)
    if refusal is not None:
        return refusal

    if entity == "story":
        from ..flow import trigger as story_trigger

        # ── §① 先解析项目再创建：不存在的项目**不建 Story**（见 _unknown_project_error）──
        project_ref = (project or "").strip()
        target_project = None
        if project_ref:
            try:
                target_project = project_store.get_project_opt(project_ref)
            except Exception as exc:  # noqa: BLE001 - 项目表读不出来 ⇒ 按「不存在」明确报错
                logger.warning("story_create: project lookup failed: %s", exc)
                target_project = None
            if target_project is None:
                return _unknown_project_error(project_ref)

        # 统一触发源（source_type=agent-tool）：工具调用不引入外部回程通道
        # （reply_channel=none，结果就在同一个会话里）。
        # flow 只能由本工具显式指定 —— 显式为空时不做机械匹配（保持裸 Story 行为，
        # 匹配/绑定由 trigger_story 的人类消息与 cron 路径各自决定）。
        result_trigger = story_trigger.trigger_story(story_trigger.StoryTrigger(
            source_type=story_trigger.SOURCE_AGENT_TOOL,
            title=title,
            content=content,
            source_ref=story_id or "",
            reply_channel="none",
            flow=flow or "",
            flow_matcher=lambda _text: [],
        ))
        s = result_trigger.story
        truncated = bool(s.title != (title or "").strip())

        # ── flow 参数：按 Flow 模板创建 Phase（共用 flow.templates 逻辑，
        #    支持 coding-flow / ops-flow / test-flow 等）──
        created_phases = [
            {"id": p.id, "title": p.title, "sequence": p.sequence, "status": p.status}
            for p in get_story_phases(s.id)
        ] if flow else []

        result: dict[str, Any] = {
            "created": "story",
            "id": s.id,
            "title": s.title,
            "status": s.status,
            "source_type": s.source_type,
            "flow_status": s.flow_status,
        }
        if content:
            result["content"] = s.content
        if truncated:
            result["title_truncated"] = True
            result["hint_title"] = (
                "title 超 50 字已截断为摘要；完整需求应放 content 参数，"
                "title 只保留一句话摘要（建议 ≤50 字）"
            )
        if created_phases:
            result["flow"] = flow
            result["phases_created"] = len(created_phases)
            result["phases"] = created_phases

        # ── §① 创建后**立即**绑定（「创建时即绑定上下文」）· Bind right after creation ──
        if target_project is not None:
            try:
                project_store.bind_story(
                    s.id,
                    target_project.id,
                    bound_by=_caller(),
                    reason=f"story_create(project={project_ref})",
                    # "explicit"（触发源显式指定）—— 与 Flow 绑定同一套来源口径
                    source=story_trigger.BIND_SOURCE_EXPLICIT,
                )
            except Exception as exc:  # noqa: BLE001 - Story 已建，绑定失败必须**可见**
                logger.warning(
                    "story_create: bind failed story=%s project=%s: %s",
                    s.id, project_ref, exc,
                )
                result["project_scope_error"] = (
                    "Story 已创建，但绑定项目失败 · Story created but project binding failed"
                    f" (project={project_ref}): {exc}"
                )
            else:
                scope = _project_scope(s.id)
                if scope is None:  # pragma: no cover - 绑定刚写入，读回即命中
                    scope = {
                        "project": target_project.name,
                        "project_id": target_project.id,
                        "primary": None,
                        "paths": [],
                    }
                scope["bound"] = True
                result["project_scope"] = scope

        result["hint"] = "Now create phases with entity='phase' and this story_id"

        return json.dumps(result, ensure_ascii=False)

    elif entity == "phase":
        if not story_id:
            return json.dumps({"error": "story_id is required when creating a phase"})
        try:
            get_story(story_id)
        except KeyError:
            return json.dumps({"error": f"Story not found: {story_id}"})

        p = create_phase(story_id=story_id, title=title, sequence=sequence)
        return json.dumps({
            "created": "phase",
            "id": p.id,
            "story_id": p.story_id,
            "title": p.title,
            "sequence": p.sequence,
            "status": p.status,
            "hint": "Now create tasks with entity='task' and this phase_id",
        }, ensure_ascii=False)

    elif entity == "task":
        if not story_id:
            return json.dumps({"error": "story_id is required when creating a task"})
        if not phase_id:
            return json.dumps({"error": "phase_id is required when creating a task"})
        try:
            get_phase(phase_id)
        except KeyError:
            return json.dumps({"error": f"Phase not found: {phase_id}"})

        t = create_task(phase_id=phase_id, story_id=story_id, title=title, sequence=sequence, assignee=assignee)
        return json.dumps({
            "created": "task",
            "id": t.id,
            "phase_id": t.phase_id,
            "story_id": t.story_id,
            "title": t.title,
            "assignee": t.assignee or "(unassigned)",
            "sequence": t.sequence,
            "status": t.status,
        }, ensure_ascii=False)

    else:
        return json.dumps({
            "error": f"Unknown entity: '{entity}'. Must be 'story', 'phase', or 'task'.",
        })


STORY_CREATE_TOOL_DEF: dict[str, Any] = {
    "name": "story_create",
    "description": (
        "创建 Story 结构 · Create Story entity (Story/Phase/Task).\\n"
        "必须先创建 Story → Phase → Task，按层级顺序。\\n"
        "entity='story': title = 需求的一句话摘要（建议 ≤50 字，超 50 自动截断），"
        "完整需求描述放 content 参数（可选）；可选 flow 参数自动创建 Phase；"
        "可选 project 参数（项目名或 id）⇒ 创建时即绑定「项目上下文」（这次在哪儿干活）"
        "—— 未给 ⇒ 不绑（不强制）；给了但项目不存在 ⇒ 报错 + 返回可用项目清单，Story 不会创建\\n"
        "entity='phase': 需要 story_id + title\\n"
        "entity='task': 需要 story_id + phase_id + title"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "entity": {
                "type": "string",
                "enum": ["story", "phase", "task"],
                "description": "实体类型：story → phase → task（按层级创建）",
            },
            "title": {
                "type": "string",
                "description": "实体标题。entity='story' 时 = 需求的一句话摘要（建议 ≤50 字，超 50 自动截断）；完整需求描述放 content",
            },
            "content": {
                "type": "string",
                "description": "完整需求描述（可选，仅 entity='story' 时使用；title/content 分开落库，列表/详情展示时 list 只回 title、view 回 content）",
            },
            "flow": {
                "type": "string",
                "description": "Flow 模板名（如 coding-flow），仅 entity='story' 时使用，自动按模板创建 Phase",
            },
            "story_id": {
                "type": "string",
                "description": "所属 Story ID（创建 phase/task 时必填）",
            },
            "phase_id": {
                "type": "string",
                "description": "所属 Phase ID（创建 task 时必填）",
            },
            "sequence": {
                "type": "integer",
                "description": "排序序号（默认 1）",
                "default": 1,
            },
            "assignee": {
                "type": "string",
                "description": "任务负责 Agent profile ID（仅 entity='task' 时使用，用于多 Agent 协作 knock）",
            },
            "project": {
                "type": "string",
                "description": (
                    "项目名或 id（可选，仅 entity='story' 时使用）⇒ 创建时即绑定「项目上下文」"
                    "（这条 Story 的工作范围）。未给 ⇒ 不绑项目；"
                    "给了但项目不存在 ⇒ 报错并返回 available_projects 清单，Story 不会创建"
                ),
            },
        },
        "required": ["entity", "title"],
    },
    "handler": handler,
}


