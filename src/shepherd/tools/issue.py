"""story — 需求工具（单工具六动作）· The story tool (one tool, six actions).

合并史 · Merge history: ``story_create`` + ``story_list`` + ``story_view`` +
``story_bind`` + ``story_flow_bind`` + ``story_owner`` 六工具合并为 ``story``
（依据 docs/design/tool-system.md §3.4 判据 4：同一对象、同风险、动作数 ≤ 8 ⇒ 合）。
**旧名不保留别名**：模型侧只暴露 ``story``。

Actions:
  - create    — 建 Story / Phase / Task（含可选项目上下文绑定）
  - list      — 列出 Story（status / 排序 / 精简口径）
  - view      — 查看一条 Story 的详情（含 project_scope）
  - bind      — 绑定 / 解绑当前会话焦点到某条 Story
  - flow_bind — 把 Story **显式**绑定到某个已知流程并按模板建 Phase
  - owner     — 查看 / 转让 Story 所有权
  - assign    — 指派 / 撤销工作项负责人
  - update    — 编辑 title / content / type（与 HTTP ``PATCH /v1/issues/{issueId}`` 同一条命令）

审批类三兄弟**不进这个工具**（§3.4 判据 1：审批粒度不能粗化到整个工具）⇒
``story_delete`` / ``story_archive`` / ``story_approval`` 保持独立。

动作名沿用旧工具名的后缀（``story_list`` → ``story(action="list")``）⇒ 迁移是
机械映射，老文档 / 技能里的语义一一对得上。

⚠️ 子动作（旧工具自带的第二层 action）：
  - ``bind`` 的解绑通道走布尔参数 ``unbind=True``（旧 ``story_bind(action="unbind")``）
  - ``owner`` 的转让通道走 ``owner_action="transfer"``（旧 ``story_owner(action="transfer")``）

设计 · Design: docs/design/tool-system.md §3.4（合并判据）· §5.2（动作级文案与图标）
"""

from __future__ import annotations

from .tool_policy import CLASS_EXECUTE, CLASS_READ, RISK_READ_ONLY, RISK_RISKY_WRITE, declare

import json
import logging
from typing import Any, Optional

from ..flow import projects as project_store
from ..flow import trigger as story_trigger
from ..flow.issues import TITLE_MAX as ISSUE_TITLE_MAX
from ..flow.db import (
    create_phase,
    create_task,
    ensure_schema,
    FlowBindingError,
    get_phase,
    get_phase_tasks,
    get_issue,
    get_issue_opt,
    get_story_phases,
    list_flow_bindings,
    list_issues,
)
from ..flow.project_context import context_dict, resolve_context
from ..locales import LocaleManager

logger = logging.getLogger(__name__)

#: 动作集合 · The actions (八动作；``≤ 8`` 是合并判据的上限 —— 已到顶，再加动作
#: 就要先按 docs/design/tool-system.md §3.4 重新分工具，不能硬塞第九个).
STORY_ACTIONS: tuple[str, ...] = (
    "create", "list", "view", "bind", "flow_bind", "owner", "assign", "update",
)


# ── 身份维度 · Identity dimension（#398 · ``acting_as``）─────────────────
#
# HTTP 的 ``X-Shepherd-Acting-As: self|owner``（#51 P5a）是**凭据随行**的身份维度：
# 决定授权查哪一组（``:owner`` 作用域 / ``owner:delegate`` 开关）、项目角色按谁算。
# 内建工具过去恒以 ``self`` 构造凭据 ⇒ 拿到 ``owner:delegate`` 的智能体在对话里用不上
# 它。这里给工具加同名可选参数，把同一个维度递进**同一套**六级 gate：
#
#   * 取 ``self``（默认）⇒ 逐字走原有路径（构造、判定、审计一个字不变）；
#   * 取 ``owner`` ⇒ 凭据带 ``acting_as=owner`` 进 ``flow.commands``（grant / 角色 /
#     owner 天花板照旧判 —— 授权级、项目级、永不授予清单全部不跳过）；
#   * 取值非法（空 / 未知 / ``agent:<uid>`` 这类多余格式）⇒ **结构化工具错误**，
#     不静默回落 ``self``（回落会让调用方以为它声明的维度生效了）。

#: 身份维度缺省值（与 ``grant_policy.ACTING_AS_SELF`` / HTTP header 缺省同源）。
ACTING_AS_DEFAULT: str = "self"

#: **真的走凭据 / 命令层**的动作才支持 ``owner``：判据是「这条路径有没有把维度交给
#: 命令层的授权级」，不是「这个动作想不想以 owner 身份做」。其余动作（create /
#: list / view / bind / flow_bind / owner）没有凭据层可判 ⇒ 显式拒绝并给出支持清单，
#: 而不是「参数收了但什么也没变」。
ACTING_AS_OWNER_ACTIONS: tuple[str, ...] = ("assign", "update")


def normalize_acting_as(
    raw: Any,
    *,
    action: str = "",
    supported: tuple[str, ...] = ACTING_AS_OWNER_ACTIONS,
) -> tuple[str, str]:
    """解析工具的 ``acting_as`` 入参 ⇒ ``(dimension, "")`` / ``("", 拒绝 JSON)``.

    取值只认 ``self`` / ``owner``（去空白、大小写不敏感，与 HTTP header 同一口径）；
    空 / 未知 / ``agent:<uid>`` 一律 400 语义的结构化工具错误（``invalid_acting_as``）。
    ``action`` 给了且该动作没有凭据层可判 ⇒ ``acting_as=owner`` 返回
    ``acting_as_not_supported``（附可用动作清单，便于模型自纠）。``supported`` 是
    「本工具里真的走凭据层的动作」—— 两个工具各自的清单不同，所以由调用方传入。

    ⚠️ 这个函数是**唯一**的维度校验点（``story`` 与 ``story_flow`` 共用）：两个工具
    校验口径必须一致，否则同一个参数在两个工具上语义不同。
    """
    from ..flow import subjects as flow_subjects

    value = str(raw or "").strip().lower()
    if value not in flow_subjects.grant_policy.ACTING_AS_VALUES:
        return "", json.dumps(
            {
                "ok": False,
                "error": flow_subjects.CODE_INVALID_ACTING_AS,
                "message": (
                    f"acting_as 只接受 'self' | 'owner'（收到 {raw!r}）——"
                    "不回落 self，本次**未执行** · invalid acting_as; nothing was executed"
                ),
                "acting_as": raw,
                "allowed": list(flow_subjects.grant_policy.ACTING_AS_VALUES),
                "hint": (
                    "省略 acting_as 就是 'self'；只有要以 owner（责任主体）身份行动时"
                    "才显式传 acting_as='owner' · omit acting_as for 'self'."
                ),
            },
            ensure_ascii=False,
        )
    if (
        value == flow_subjects.grant_policy.ACTING_AS_OWNER
        and action
        and action not in supported
    ):
        return "", json.dumps(
            {
                "ok": False,
                "rejected": True,
                "error": flow_subjects.CODE_ACTING_AS_NOT_SUPPORTED,
                "action": action,
                "message": (
                    f"action='{action}' 没有凭据 / 命令层可判身份维度 ⇒ "
                    "acting_as=owner 不支持（不静默当 self）· this action has no "
                    "credential/command path, so acting_as=owner cannot take effect"
                ),
                "supported_actions": list(supported),
                "hint": (
                    f"acting_as=owner 只在这些动作上生效：{', '.join(supported)}；"
                    "其余动作省略 acting_as（= self）即可 · omit acting_as for other actions."
                ),
            },
            ensure_ascii=False,
        )
    return value, ""


# ── action=create ────────────────────────────────────────────────
# ── P-Story · 项目上下文（设计 §4.2 P3）· Project context at creation ──

def _create_caller() -> str:
    """当前调用者 profile · Caller profile id（身份取自框架，**不取**工具参数）.

    与 ``flow.trigger.bind_flow`` 的审计口径同款：绑定历史里的 ``bound_by`` 必须是**可核对**的调用方，
    而不是模型自述。身份不可得 ⇒ 留空（审计侧体现），不阻断创建。
    """
    try:
        from ..security.roles import current_profile_id

        return current_profile_id()
    except Exception as exc:  # noqa: BLE001 - 身份不可得不得连累创建
        logger.debug("story(create): caller identity unavailable: %s", exc)
        return ""


def _caller_credential(profile_id: str, acting_as: str = ACTING_AS_DEFAULT):
    """调用方 profile id ⇒ **完整**凭据（uid 走 identity，归属字段取自 ledger · #74）。

    ``_create_caller()`` 返回的是 profile id（审计/日志用），**不是** uid：拿它当
    ``Credential.uid`` 既查不到归属绑定，也拿不到 ``owner_uid`` / ``authz_revision``
    ⇒ 工具层写操作在归属级被判 ``agent_not_bound``。这里统一走
    :func:`shepherd.flow.subjects.credential_for_profile`，与 HTTP 路径同一套构造。
    身份解析失败（如 agent.json 损坏）⇒ ``None``（调用方 fail closed）。

    ``acting_as`` 原样交给凭据（``self`` / ``owner``，#398）：维度是**凭据随行**的
    事实，与 uid / 归属字段一起进判定链 —— 这一层不判它是否合法（那是
    :func:`normalize_acting_as` 在工具入口做的事），也不在这里猜 owner。
    """
    from ..flow import subjects as flow_subjects

    try:
        return flow_subjects.credential_for_profile(profile_id, acting_as=acting_as)
    except Exception as exc:  # noqa: BLE001 - 身份不可得 ⇒ 不猜
        logger.warning("story: caller credential unavailable for %s: %s", profile_id, exc)
        return None


#: ``caller_unknown`` 的两种结构化原因（update / assign 共用）· The two reasons.
REASON_CALLER_PROFILE_MISSING = "caller_profile_missing"
REASON_IDENTITY_UNRESOLVED = "identity_unresolved"

_NEXT_ACTION_CALLER_PROFILE_MISSING = (
    "在运行环境显式声明 SHEPHERD_PROFILE=<profile>（并确认该 profile 目录存在）后重试 · "
    "Set SHEPHERD_PROFILE=<profile> in the runtime environment and retry."
)
_NEXT_ACTION_IDENTITY_UNRESOLVED = (
    "任选其一：① 在 profile 配置里设置 deployment.flute.endpoint，并把注册口令放到 "
    "$SHEPHERD_HOME/agent-invite（0600），让 identity.ensure_registered() 首次启动注册；"
    "② 运行 `shepherd ownership import-agents` 导入已有的 agent.json。"
    "0.4.1 不提供 local mint CLI，也不放宽 fail-closed。"
)


def _caller_identity_detail(profile_id: str) -> dict:
    """调用者 profile 的身份解析诊断 —— **只**取 ``resolve_identity`` 的 status/detail。

    绝不把 agent.json 里的凭据 / 密钥带进错误信封（诊断 ≠ 泄密）。
    """
    from ..flow import subjects as flow_subjects

    try:
        resolution = flow_subjects.resolve_identity(profile_id)
    except Exception as exc:  # noqa: BLE001 - 诊断失败不得把拒绝变成异常
        return {"status": "failed", "detail": f"resolve_identity error: {type(exc).__name__}"}
    return {"status": resolution.status, "detail": resolution.detail}


def _caller_unknown_error(
    verb: str,
    *,
    reason: str,
    profile: str = "",
    detail: Optional[dict] = None,
) -> str:
    """调用者身份不可得 ⇒ fail closed + **结构化诊断**（update / assign 共用这一个 helper）。

    ``error`` 仍是 ``caller_unknown``（旧调用方兼容）；``reason`` 区分两种原因（#175）：

    - ``caller_profile_missing``: ``_create_caller()`` 为空 ⇒ SHEPHERD_PROFILE / 当前
      profile 拿不到；
    - ``identity_unresolved``: profile 已知但 ``_caller_credential()`` 解析不出 uid ⇒
      带 ``profile`` / ``detail``（``resolve_identity`` 的 status/detail，**不含**凭据材料）/
      ``next_action``。

    Args:
        verb: 动作动词（"指派" / "修改"），只用于让 message 说清被拒的是哪件事
        reason: 两种原因之一
        profile: 已知的调用者 profile（``identity_unresolved`` 分支才带）
        detail: 身份解析诊断（``identity_unresolved`` 分支才带）
    """
    if reason == REASON_CALLER_PROFILE_MISSING:
        payload = {
            "error": "caller_unknown",
            "reason": REASON_CALLER_PROFILE_MISSING,
            "message": (
                "当前调用者的 profile 未设置（SHEPHERD_PROFILE 未显式声明，运行身份不可得）"
                f" ⇒ 不猜、不{verb}"
            ),
            "next_action": _NEXT_ACTION_CALLER_PROFILE_MISSING,
        }
    else:
        payload = {
            "error": "caller_unknown",
            "reason": REASON_IDENTITY_UNRESOLVED,
            "profile": profile,
            "detail": dict(detail or {}),
            "message": (
                f"当前调用者 profile={profile} 解析不到身份（无 agent.json / 未注册 uid）"
                f" ⇒ 不猜、不{verb}"
            ),
            "next_action": _NEXT_ACTION_IDENTITY_UNRESOLVED,
        }
    return json.dumps(payload, ensure_ascii=False)


def _resolve_caller(verb: str) -> tuple[Any, str]:
    """update / assign 共用的调用者解析：成功 ⇒ ``(credential, "")``；失败 ⇒ ``(None, JSON)``."""
    caller = _create_caller()
    if not caller:
        return None, _caller_unknown_error(
            verb, reason=REASON_CALLER_PROFILE_MISSING
        )
    credential = _caller_credential(caller)
    if credential is None or not credential.normalized_uid:
        return None, _caller_unknown_error(
            verb,
            reason=REASON_IDENTITY_UNRESOLVED,
            profile=caller,
            detail=_caller_identity_detail(caller),
        )
    return credential, ""


def _resolve_caller_for(verb: str, acting_as: str = ACTING_AS_DEFAULT) -> tuple[Any, str]:
    """按**身份维度**解析调用者（#398）· Caller credential in the requested dimension.

    ``self``（默认）⇒ 逐字走 :func:`_resolve_caller`（既有调用点 / 桩的形状不变）；
    ``owner`` ⇒ 同一条构造入口，只是凭据带 ``acting_as=owner`` —— 维度不是「另一套
    鉴权」，它随凭据进同一套六级 gate（授权查 ``:owner`` 组、项目角色按 owner 算、
    审计 ``on_behalf`` 记 owner）。

    ``owner`` 维度下「责任主体可得」由**门自己**判：``verified_subject`` 的归属级
    （``agent_not_bound`` / ``owner_inactive``）与授权级会给出规范码 —— 这里不另造
    一个新错误码去抢在门前面判同一个问题。
    """
    from ..flow import grant_policy

    if grant_policy.normalize_acting_as(acting_as) != grant_policy.ACTING_AS_OWNER:
        return _resolve_caller(verb)
    caller = _create_caller()
    if not caller:
        return None, _caller_unknown_error(verb, reason=REASON_CALLER_PROFILE_MISSING)
    credential = _caller_credential(caller, acting_as=acting_as)
    if credential is None or not credential.normalized_uid:
        return None, _caller_unknown_error(
            verb,
            reason=REASON_IDENTITY_UNRESOLVED,
            profile=caller,
            detail=_caller_identity_detail(caller),
        )
    return credential, ""


def _create_available_projects() -> list:
    """可用项目清单（名 + id）—— 交给模型**自纠** · Available projects, for correction.

    读不出来 ⇒ 空列表 + 日志（不清单 ≠ 不报错：调用方仍会明确告诉我们「项目不存在」）。
    """
    try:
        return [{"name": p.name, "id": p.id} for p in project_store.list_projects()]
    except Exception as exc:  # noqa: BLE001 - 清单拿不到不阻断报错本身
        logger.warning("story(create): list_projects failed: %s", exc)
        return []


def _create_unknown_project_error(ref: str) -> str:
    """指定了项目但**不存在** ⇒ 明确报错 + 可用清单（**不静默**、**不建 Story**）.

    学 D8 先例（未知工具名 ⇒ 「不存在 + 可用清单」给模型自纠）：把**可用清单**交出去，
    模型下一次调用就能自己改对；而 Story **不创建** —— 否则「以为绑上了、其实没绑」，
    重试一次即多出一张重复单。
    """
    options = _create_available_projects()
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


def _create_project_scope(story_id: str) -> Optional[dict]:
    """本次范围（**与 ``story_view`` 同一形状**）· The scope, same shape as story_view.

    统一走 ``project_context.context_dict`` —— 展示面不为「项目」自造第二种形状
    （只调它，不改它的解析逻辑）。未绑定 ⇒ ``None``。
    """
    return context_dict(resolve_context(story_id))


def _create_owner_gate(entity: str, story_id: str) -> Optional[str]:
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
        judge = owner_model.may_dispatch(_canonical_story_id(story_id))
        if judge.allowed:
            return None
        return owner_model.refusal_payload(judge, hint=(
            "派发（拆解 / 推进）只随 Story 所有权 —— 只有这条 Story 的所有者可以拆 "
            "Phase / Task。分身只对「派给它的那一条」负责（feedback / deliver）· "
            "Dispatch follows Story ownership; an incarnation only reports back."
        ))
    return None


def _canonical_story_id(story_id: str) -> str:
    """``story_id`` / ``issue_key`` ⇒ 规范内部 id（解析不到 / 歧义 ⇒ 原样返回）。

    统一解析点见 :func:`flow.db.resolve_issue_ref`（内部 id 优先、issue_key 兜底、
    歧义 fail closed）；这里只服务「不需要 row、只要规范 id」的入口。
    """
    sid = str(story_id or "").strip()
    if not sid:
        return sid
    try:
        story = get_issue_opt(sid)
    except Exception:  # noqa: BLE001 - schema 未装等 ⇒ 交给后续既有路径报错
        return sid
    return str(getattr(story, "id", "") or sid) if story is not None else sid


async def create_handler(
    entity: str,
    title: str,
    flow: str = "",
    content: str = "",
    story_id: str = "",
    phase_id: str = "",
    sequence: int = 1,
    assignee: str = "",
    project: str = "",
    type: str = "story",
    business_line_key: str = "",
) -> str:
    """创建 Story 结构 · Create Story entity (Story/Phase/Task).

    LLM 自行规划工作结构，通过此工具创建。
    必须先创建 Story → Phase → Task，按层级顺序。

    Args:
        entity: 'story' | 'phase' | 'task'
        title: 实体标题。entity='story' 时 = 需求的一句话摘要（上限 200 字符，
               与 ``POST /v1/projects/{id}/issues`` / ``PATCH /v1/issues/{id}`` 同一口径；
               超 200 直接拒绝建单，不截断；空 title 回落为 content 摘要）
        content: 完整需求描述（可选，仅 entity='story' 时使用，title/content 分开落库）
        flow: Flow 模板名（如 "coding-flow"），仅 entity="story" 时有效
        story_id: 所属 Story ID（创建 phase/task 时必填）
        phase_id: 所属 Phase ID（创建 task 时必填）
        sequence: 排序序号（默认 1）
        assignee: 任务负责人 Agent profile ID（创建 task 时可选，用于多 Agent 协作 knock）
        project: 项目名或 id（可选，仅 entity='story' 时有效）⇒ 创建时即绑定「项目上下文」
                 （这次在哪儿干活）；未给 ⇒ 不绑；给了但项目不存在 ⇒ 报错 + 可用清单
        type: 'story'（默认，需求）| 'bug'（缺陷），仅 entity='story' 时有效。
              **只是分类**：bug 与需求走同一套 claim / delivery / acceptance，
              不会因为 type 少一步或换一套状态；"步骤少"由你少建 phase/task 表达

    Returns:
        JSON: 创建的实体信息（绑定了项目时附 ``project_scope``）；
        被所有权闸拒绝时返回 ``{"error": "Ownership refused", "reason": …}``
    """
    try:
        ensure_schema()
    except Exception:
        pass

    entity = entity.lower().strip()
    type_clean = (type or "story").strip().lower()
    if type_clean not in ("story", "bug"):
        return json.dumps({"error": "无效的 type", "allowed": ["story", "bug"]}, ensure_ascii=False)

    # 🔴 标题长度**先于落库**判（#43 follow-up）：工具是创建入口，与
    #    ``flow.commands.create_issue`` / ``PATCH /v1/issues/{id}`` 同一口径（``TITLE_MAX``）。
    #    ``trigger_issue`` 只会**截断**不会拒绝 —— 201 字若放它进去会被静默截成 200，
    #    与 API 的 400 ``title_too_long`` 长出第二套标准。这里拦在前头：干脆不建单。
    #    ⚠️ 空 title **不在这里拒**：``trigger_issue`` 的 ``t.title or t.content``
    #    回落是存量语义（标题为空时用正文摘要），保持不变。
    title_s = str(title or "").strip()
    if entity == "story" and len(title_s) > ISSUE_TITLE_MAX:
        return json.dumps({
            "error": "title too long",
            "message": (
                f"title 超过 {ISSUE_TITLE_MAX} 字符（收到 {len(title_s)}）"
                f" —— Story **未创建** · the Story was NOT created"
            ),
            "code": "invalid_argument",
            "reason": "title_too_long",
            "max_length": ISSUE_TITLE_MAX,
            "hint": (
                f"把 title 收到 {ISSUE_TITLE_MAX} 字符以内（一句话摘要），"
                "完整需求放 content 参数 · keep `title` within "
                f"{ISSUE_TITLE_MAX} characters and put the full text in `content`."
            ),
        }, ensure_ascii=False)

    # ── 🚫 所有权闸（P0 · 设计 §L2.5）· Ownership gates ─────────────────
    refusal = _create_owner_gate(entity, story_id)
    if refusal is not None:
        return refusal

    if entity == "story":
        from ..flow import trigger as story_trigger

        # ── §① 先解析项目再创建：不存在的项目**不建 Story**（见 _create_unknown_project_error）──
        project_ref = (project or "").strip()
        target_project = None
        if project_ref:
            try:
                target_project = project_store.get_project_opt(project_ref)
            except Exception as exc:  # noqa: BLE001 - 项目表读不出来 ⇒ 按「不存在」明确报错
                logger.warning("story(create): project lookup failed: %s", exc)
                target_project = None
            if target_project is None:
                return _create_unknown_project_error(project_ref)

        # 统一触发源（source_type=agent-tool）：工具调用不引入外部回程通道
        # （reply_channel=none，结果就在同一个会话里）。
        # flow 只能由本工具显式指定 —— 显式为空时不做机械匹配（保持裸 Story 行为，
        # 匹配/绑定由 trigger_issue 的人类消息与 cron 路径各自决定）。
        result_trigger = story_trigger.trigger_issue(story_trigger.IssueTrigger(
            source_type=story_trigger.SOURCE_AGENT_TOOL,
            title=title,
            content=content,
            source_ref=story_id or "",
            reply_channel="none",
            # 人类提出者：工具由谁触发就记谁。个人模式的完成确认人从这里取
            # （owner 永远是执行责任方 agent，不是验收人）。
            user_id=_user_id or "",
            flow=flow or "",
            type=type_clean if entity == "story" else "story",
            business_line_key=(business_line_key or "").strip() if entity == "story" else "",
            # 037：把项目模式带进创建 —— 完成策略在**创建时**快照，事后再绑项目
            # （或项目模式被改）都不能改写它。项目未指定 ⇒ 空串 ⇒ 保守策略。
            operating_mode=(target_project.operating_mode if target_project else ""),
            flow_matcher=lambda _text: [],
        ))
        s = result_trigger.story
        truncated = bool(s.title != (title or "").strip())

        # ── flow 参数：按 Flow 模板创建 Phase（共用 flow.templates 逻辑，
        #    支持 coding-flow / ops-flow / test-flow 等）──
        created_phases = [
            {
                "id": p.id,
                "title": p.title,
                "sequence": p.sequence,
                "status": p.status,
                "parallel_group": p.parallel_group,
                "join_policy": p.join_policy,
            }
            for p in get_story_phases(s.id)
        ] if flow else []

        result: dict[str, Any] = {
            "created": "story",
            "id": s.id,
            "title": s.title,
            "status": s.status,
            "source_type": s.source_type,
            "flow_status": s.flow_status,
            # 0.4.0 · 卡 8 / #267：业务线分类（空串 = 未分类）
            "business_line_key": getattr(s, "business_line_key", "") or "",
        }
        if content:
            result["content"] = s.content
        if truncated:
            result["title_truncated"] = True
            result["hint_title"] = (
                f"title 超 {ISSUE_TITLE_MAX} 字已截断为摘要；完整需求应放 content 参数，"
                "title 只保留一句话摘要"
            )
        if created_phases:
            result["flow"] = flow
            result["phases_created"] = len(created_phases)
            result["phases"] = created_phases
            # 一次调用已经创建了 Story + Flow 阶段 ⇒ 不能再提示「去建 phase」，
            # 否则模型会重复建一套阶段（用户裁定：issue 与 flow 一起创建）。
            result["hint"] = (
                "Flow 已绑定、阶段已创建；直接按阶段执行，不要重复创建 phase。"
            )
        else:
            result["hint"] = "Now create phases with entity='phase' and this story_id"
        if target_project is not None:
            try:
                project_store.bind_story(
                    s.id,
                    target_project.id,
                    bound_by=_create_caller(),
                    reason=f"story(action='create', project={project_ref})",
                    # "explicit"（触发源显式指定）—— 与 Flow 绑定同一套来源口径
                    source=story_trigger.BIND_SOURCE_EXPLICIT,
                )
            except Exception as exc:  # noqa: BLE001 - Story 已建，绑定失败必须**可见**
                logger.warning(
                    "story(create): bind failed story=%s project=%s: %s",
                    s.id, project_ref, exc,
                )
                result["project_scope_error"] = (
                    "Story 已创建，但绑定项目失败 · Story created but project binding failed"
                    f" (project={project_ref}): {exc}"
                )
            else:
                scope = _create_project_scope(s.id)
                if scope is None:  # pragma: no cover - 绑定刚写入，读回即命中
                    scope = {
                        "project": target_project.name,
                        "project_id": target_project.id,
                        "primary": None,
                        "paths": [],
                    }
                scope["bound"] = True
                result["project_scope"] = scope

        return json.dumps(result, ensure_ascii=False)

    elif entity == "phase":
        if not story_id:
            return json.dumps({"error": "story_id is required when creating a phase"})
        try:
            story = get_issue(story_id)
        except KeyError as exc:
            return json.dumps(
                {"error": str(exc.args[0]) if exc.args else f"Story not found: {story_id}"},
                ensure_ascii=False,
            )
        story_id = str(getattr(story, "id", "") or story_id)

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

        # 统一解析：task 也要挂在规范内部 issue id 上（否则会落出一个 id 是 KEY 的孤儿行）。
        try:
            story = get_issue(story_id)
            story_id = str(getattr(story, "id", "") or story_id)
        except KeyError:
            pass

        t = create_task(phase_id=phase_id, story_id=story_id, title=title, sequence=sequence, assignee=assignee)
        return json.dumps({
            "created": "task",
            "id": t.id,
            # 052（0.4.0 · #246/#283）：项目内可读编号（空串 = task_key_mode off / 存量行）
            "task_key": t.task_key,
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


# ── action=list ────────────────────────────────────────────────
async def list_handler(
    status: str = "",
    limit: int = 20,
    order_by: str = "updated_at",
    order_dir: str = "desc",
    verbose: bool = False,
    business_line_key: str = "",
) -> str:
    """列出 Story · List Stories.

    Args:
        status: 过滤状态（空=所有，open/in_progress/done/archived）
        limit: 返回数量上限（默认 20）
        order_by: 排序字段（created_at | updated_at，默认 updated_at）
        order_dir: 排序方向（asc | desc，默认 desc；牧羊人要找最老的可传 asc）
        verbose: true=完整 title；false=精简（title 截断 40 字，控上下文）

    Returns:
        JSON: stories 列表（不含 content）+ 总数
    """
    try:
        ensure_schema()
    except Exception:
        pass

    stories, total = list_issues(
        status=status,
        limit=limit,
        order_by=order_by,
        order_dir=order_dir,
        # 0.4.0 · 卡 8 / #267：按业务线分类过滤（空 = 不过滤）
        business_line_key=business_line_key,
    )

    items = []
    # #318：项目 key 投影 —— 一次查询建映射（不是每条 N+1）；查不到 ⇒ 空串（如实，不伪造）
    project_ids = {
        (getattr(s, "project_id", "") or "").strip() for s in stories
    } - {""}
    project_keys: dict[str, str] = {}
    if project_ids:
        try:
            project_keys = {
                p.id: (getattr(p, "project_key", "") or "")
                for p in project_store.list_projects()
                if p.id in project_ids
            }
        except Exception:  # noqa: BLE001 - 列表展示不因项目表读取失败而不可用
            project_keys = {}
    for s in stories:
        title = s.title
        truncated = False
        if not verbose and len(title) > 40:
            title = title[:40]
            truncated = True
        pid = getattr(s, "project_id", "") or ""
        items.append({
            "id": s.id,
            "title": title,
            "title_truncated": truncated,
            "status": s.status,
            "created_at": s.created_at,
            "updated_at": s.updated_at,
            "assignee": s.assignee or "",
            # 0.4.0 · 卡 8 / #267：业务线分类（空串 = 未分类）
            "business_line_key": getattr(s, "business_line_key", "") or "",
            # #318：项目身份与人类可读编号（空串 = 未绑定 / 未发号）
            "project_id": pid,
            "project_key": project_keys.get(pid, "") if pid else "",
            "issue_key": getattr(s, "issue_key", "") or "",
        })

    result = {
        "count": total,
        "stories": items,
    }
    if total > len(items):
        result["hint"] = f"共 {total} 条，仅显示前 {limit} 条"

    return json.dumps(result, ensure_ascii=False)


# ── action=view ────────────────────────────────────────────────
#: 未绑定时的**明确**说法（不静默：空范围也必须是可见的一句话）
_VIEW_UNBOUND_NOTE = "未绑定项目（搜索范围 = 未限定）· No project bound (search scope unbounded)"


def _view_project_scope(story_id: str) -> dict:
    """「本次范围」· This Story's project scope（**永远有话说**，不给空对象）."""
    scope = context_dict(resolve_context(story_id))
    if scope is None:
        return {
            "bound": False,
            "project": None,
            "project_id": None,
            "primary": None,
            "paths": [],
            "note": _VIEW_UNBOUND_NOTE,
        }
    scope["bound"] = True
    return scope


async def view_handler(story_id: str) -> str:
    """查看 Story 详情 · View Story detail with Phases and Tasks.

    Args:
        story_id: Story ID 或 ``KEY-123``（内部 id 优先；统一解析见 ``flow.db.resolve_issue_ref``）

    Returns:
        JSON: Story 详情含 Phases + Tasks + ``project_scope``（本次范围）
    """
    try:
        ensure_schema()
    except Exception:
        pass

    try:
        story = get_issue(story_id)
    except KeyError as exc:
        return json.dumps(
            {"error": str(exc.args[0]) if exc.args else f"Story not found: {story_id}"},
            ensure_ascii=False,
        )

    # 统一解析：``story_id`` 可以是内部 id 或 ``KEY-123`` ⇒ 后续查询一律用规范内部 id。
    story_id = str(getattr(story, "id", "") or story_id)
    phases = get_story_phases(story_id)

    phase_list = []
    for p in phases:
        tasks = get_phase_tasks(p.id)
        task_list = []
        for t in tasks:
            task_list.append({
                "id": t.id,
                "task_key": t.task_key,
                "title": t.title,
                "status": t.status,
                "assignee": t.assignee or "",
                "sequence": t.sequence,
            })
        phase_list.append({
            "id": p.id,
            "title": p.title,
            "status": p.status,
            "sequence": p.sequence,
            "tasks": task_list,
        })

    return json.dumps({
        "id": story.id,
        "title": story.title,
        "content": story.content or "",
        "status": story.status,
        "assignee": story.assignee or "",
        "user_id": story.user_id or "",
        "created_at": story.created_at,
        "updated_at": story.updated_at,
        # #318：人类可读编号（空串 = 未绑项目 / 未发号；Issue 行已有字段，仅投影）
        "issue_key": getattr(story, "issue_key", "") or "",
        # 本次范围（已绑定：project/paths/primary；未绑定：明确的一句话）
        "project_scope": _view_project_scope(story.id),
        "phases": phase_list,
    }, ensure_ascii=False)


# ── action=bind ────────────────────────────────────────────────
# ── Gateway 注入 · Injected by Gateway at init ──
_bind_fn = None
_unbind_fn = None
_chat_id: str = ""
_user_id: str = ""


def set_bind_callbacks(bind_fn, unbind_fn) -> None:
    """注入会话绑定回调 · Inject session binding callbacks from Gateway."""
    global _bind_fn, _unbind_fn
    _bind_fn = bind_fn
    _unbind_fn = unbind_fn


def set_bind_context(chat_id: str, user_id: str) -> None:
    """设置当前会话上下文 · Set current session context for bindings."""
    global _chat_id, _user_id
    _chat_id = chat_id
    _user_id = user_id


async def bind_handler(
    story_id: str = "",
    unbind: bool = False,
) -> str:
    """绑定/解绑会话到 Story · Bind/unbind session to/from Story.

    旧 ``story_bind`` 自带第二层 ``action``（bind / unbind）—— 合并后顶层 ``action``
    已被 ``story`` 占用 ⇒ 解绑走布尔参数 ``unbind=True``（机械映射：
    ``story_bind(action="unbind")`` → ``story(action="bind", unbind=True)``）。

    Args:
        story_id: Story ID 或 ``KEY-123``（``unbind=True`` 时可为空）
        unbind: ``True`` = 解除绑定；``False``（默认）= 绑定到 ``story_id``

    Returns:
        JSON: 绑定结果
    """
    if unbind:
        if _unbind_fn is None:
            return json.dumps({"error": "bind unavailable — Gateway callbacks not injected"})
        old = _unbind_fn()
        return json.dumps({
            "unbound": True,
            "previous_story_id": old or "(none)",
        })

    if not story_id:
        return json.dumps({"error": "story_id is required for the bind action"})

    if _bind_fn is None:
        return json.dumps({"error": "bind unavailable — Gateway callbacks not injected"})

    story_id = _canonical_story_id(story_id)
    _bind_fn(story_id)
    return json.dumps({
        "bound": True,
        "story_id": story_id,
        "message": "✅ 会话已绑定到此 Story · Session bound to Story",
    }, ensure_ascii=False)


# ── action=flow_bind ────────────────────────────────────────────────
# ── Gateway 注入 · Injected by Gateway at init ──
_fb_locales = LocaleManager()


def set_locale(lang: str) -> None:
    """设置返回消息语言 · Set locale (Gateway aligns it with the status reporter)."""
    global _fb_locales
    _fb_locales = LocaleManager(lang)


def _fb_t(key: str, **kwargs: Any) -> str:
    return _fb_locales.t(f"story_flow_bind.{key}", **kwargs)


def _fb_dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _fb_reject(code: str, message: str, **extra: Any) -> str:
    """边界拒绝 / 校验失败 —— 明确可读，且**没有任何落库**。"""
    return _fb_dumps({"status": "rejected", "error": code, "message": message, **extra})


def _fb_ok(status: str, message: str, **extra: Any) -> str:
    return _fb_dumps({"status": status, "message": message, **extra})


def _fb_caller() -> str:
    """当前调用者 profile · Caller profile id (identity source: security/roles)。

    身份取自框架（``SHEPHERD_PROFILE``），**不取**工具参数 —— 绑定历史里的
    ``bound_by`` 必须是可核对的调用方，而不是模型自述。
    """
    try:
        from ..security.roles import current_profile_id

        return current_profile_id()
    except Exception as exc:  # noqa: BLE001 - 身份不可得 → 留空由审计侧体现
        logger.debug("story(flow_bind): caller identity unavailable: %s", exc)
        return ""


def _fb_phase_view(phases: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": p.id,
            "title": p.title,
            "sequence": p.sequence,
            "status": p.status,
        }
        for p in phases
    ]


async def flow_bind_handler(
    story_id: str,
    flow: str = "",
    reason: str = "",
) -> str:
    """把 Story 显式绑定到某个流程，并按模板机械建立阶段 · Bind Story to a flow.

    Args:
        story_id: Story ID 或 ``KEY-123``（需求单 ID；统一解析成内部 id）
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
        logger.warning("story(flow_bind): ensure_schema failed: %s", exc)

    if not story_id:
        return _fb_reject("story_id_required", _fb_t("story_id_required"))
    if not flow_name:
        # 边界 1：不代替匹配 —— 缺 flow 直接拒绝，绝不「帮它挑一个」
        return _fb_reject("flow_required", _fb_t("flow_required"))

    story = get_issue_opt(story_id)
    if story is None:
        return _fb_reject("not_found", _fb_t("not_found", story_id=story_id))

    # 统一解析：之后一律用规范内部 id（key 也照常查阶段 / 写绑定）。
    story_id = str(getattr(story, "id", "") or story_id)

    known = story_trigger.known_flows()
    if not known:
        # 边界 2（fail-closed）：规则集不可用 → 不能判定「已知」，拒绝而不是放行
        return _fb_reject("rules_unavailable", _fb_t("rules_unavailable"))
    if flow_name not in known:
        return _fb_reject(
            "flow_unknown",
            _fb_t("flow_unknown", flow=flow_name, known=", ".join(known)),
            flow=flow_name,
            known_flows=known,
        )

    current = (story.flow or "").strip()
    phases = get_story_phases(story_id)

    # 边界 3：幂等 —— 已绑定同一流程，结构已就位 → 不改写、不重复建
    if current == flow_name:
        return _fb_ok(
            "unchanged",
            _fb_t("unchanged", flow=flow_name, count=len(phases)),
            story_id=story_id,
            flow=flow_name,
            flow_status=story.flow_status,
            phases_created=0,
            phases=_fb_phase_view(phases),
            binding=list_flow_bindings(story_id),
        )

    # 边界 4：已有阶段 + 已绑定别的流程 → 不静默改绑
    if phases and current:
        return _fb_reject(
            "flow_conflict",
            _fb_t("flow_conflict", story_id=story_id, current=current, flow=flow_name,
               count=len(phases)),
            story_id=story_id,
            current_flow=current,
            requested_flow=flow_name,
            phases=_fb_phase_view(phases),
        )

    try:
        created = story_trigger.bind_flow(
            story_id,
            flow_name,
            by=_fb_caller(),
            reason=(reason or "").strip() or _fb_t("reason_default"),
            # 来源口径（R4/B3）：本工具是**智能体工具通道**（代选/转述），不是人类在
            # 界面上直接指定 ⇒ 记 `scanner`（机械来源），别冒充「人类显式指定」。
            # 人类选定的语义由 `reason` + ``BIND_SOURCE_HUMAN``（bind_flow 默认）承担。
            source=story_trigger.BIND_SOURCE_SCANNER,
        )
    except FlowBindingError as exc:
        # 036 绑定模型拒绝（如已有 active 主 Flow ⇒ primary_flow_conflict）：
        # 错误码原样交出去，不做「改绑」的静默兜底 —— 换主必须显式 supersede。
        return _fb_reject(exc.code, str(exc), **exc.detail)

    phases_after = get_story_phases(story_id)
    payload: dict[str, Any] = {
        "story_id": story_id,
        "flow": flow_name,
        "flow_status": story_trigger.FLOW_STATUS_BOUND,
        "phases_created": len(created),
        "phases": _fb_phase_view(phases_after),
        "binding": list_flow_bindings(story_id),
    }

    if not phases_after:
        # 已知流程但无阶段模板：绑定成立，但「不再需要手工建 Phase」这一条不成立 ——
        # 显式说出来（留痕），不让调用方以为结构已经就位。
        return _fb_ok("bound_no_template", _fb_t("no_template", flow=flow_name), **payload)

    return _fb_ok("bound", _fb_t("bound", flow=flow_name, count=len(created)), **payload)


# ── action=owner ────────────────────────────────────────────────
def _owner_trigger_for(actor) -> str:
    """把「入站通道」翻成「转让触发来源」· Channel → transfer trigger.

    ⚠️ 通道未知 ⇒ ``agent``（**不**当成人类指定）：见模块头的判据。
    """
    from ..flow import story_owner as owner_model

    if actor.is_human_channel:
        return owner_model.TRIGGER_HUMAN
    if actor.channel == owner_model.CHANNEL_SYSTEM:
        return owner_model.TRIGGER_AGENT
    return owner_model.TRIGGER_AGENT


async def owner_handler(
    owner_action: str = "view",
    story_id: str = "",
    new_owner: str = "",
) -> str:
    """查看 / 转让 Story 所有权 · Inspect or transfer Story ownership.

    ⚠️ 内层参数名是 ``owner_action``（**不是** ``action``）：与工具级 ``action`` 同名不同义，
    动作级策略层（工具 × 动作）必须能区分 ``owner.view``（读）与 ``owner.transfer``（写）。
    若两者都叫 ``action``，策略只能「整条 owner 一起放行/拒绝」⇒ ``transfer`` 会被静默放行。

    Args:
        owner_action: ``view``（只读）| ``transfer``（转让，仅人类显式指定可生效）
        story_id: 目标 Story ID 或 ``KEY-123``（两个动作都必填；统一解析成内部 id）
        new_owner: 新所有者的 **本体 agent id**（仅 ``transfer`` 用；分身形态会被拒）

    Returns:
        JSON 结果；被拒时 ``{"allowed": false, "reason": …}``（**被拒也留痕**）。
    """
    from ..flow import story_owner as owner_model

    act = owner_action.lower().strip() or "view"
    sid = _canonical_story_id((story_id or "").strip()) if (story_id or "").strip() else ""

    if act == "view":
        if not sid:
            return json.dumps(
                {"error": "story_id is required"}, ensure_ascii=False
            )
        data = owner_model.status(sid)
        data["recent_events"] = owner_model.events(sid, limit=10)
        return json.dumps(data, ensure_ascii=False)

    if act != "transfer":
        return json.dumps({
            "error": (
                f"Unknown owner_action: '{owner_action}'."
                " Must be 'view' or 'transfer'."
            ),
        }, ensure_ascii=False)

    if not sid or not new_owner:
        return json.dumps({
            "error": "story_id and new_owner are required for transfer",
        }, ensure_ascii=False)

    actor = owner_model.current_actor()
    decision = owner_model.transfer_owner(
        sid, new_owner, trigger=_owner_trigger_for(actor), actor=actor,
    )
    payload = decision.to_dict()
    payload["trigger_source"] = _owner_trigger_for(actor)
    payload["channel"] = actor.channel or "(unknown)"
    if not decision.allowed:
        payload["hint"] = (
            "转让**只由人类显式指定**触发（设计 §L2.5 约束 ④）。"
            "本体自行转让一律不生效；若确需转让，请让人类在人类通道（飞书 / CLI）"
            "明确指定新所有者 · Transfers only take effect on an explicit human "
            "instruction; ask the human to say so on the human channel."
        )
    else:
        payload["hint"] = "所有权已转让（单值覆盖 ⇒ 原所有者不再有调度权）"
    return json.dumps(payload, ensure_ascii=False)


# ── action=assign（负责人 —— 与 HTTP 接口同一条命令，同一套角色判据）──────────

async def assign_handler(
    story_id: str = "",
    assignee: str = "",
    reason: str = "",
    acting_as: str = ACTING_AS_DEFAULT,
) -> str:
    """指派 / 撤销需求或缺陷的负责人 · Assign the issue owner-of-work.

    控制口径与 ``POST /v1/issues/{issueId}/assign`` **完全一致**：``issue:assign``
    = 项目 ``maintainer`` 档（用户 2026-12-03 裁定：统一按项目角色，避免两套判据）。
    这里不另造一套归属检查，直接调 :func:`flow.commands.assign_issue`。

    ``assignee=""`` = 撤销指派（明确定义的动作，不是缺字段）。

    Args:
        story_id: 目标 Issue（需求 / 缺陷同一张表；内部 id 或 ``KEY-123``，内部 id 优先）
        assignee: 新负责人 profile id；空串 = 撤销
        reason: 可选原因（进事件 payload）
        acting_as: ``self``（默认）| ``owner`` —— 身份维度（#398）：``owner`` 时凭据带
            ``acting_as=owner`` 进同一条命令（授权查 ``:owner`` 组、项目角色按 owner
            算、审计 ``on_behalf`` 记 owner）；非法取值 ⇒ 结构化错误、不回落 self。

    Returns:
        JSON 结果；被拒时带 ``code``（命令层的机器可读码，如 ``forbidden_role``）。
    """
    from ..flow import commands as flow_commands
    from ..flow import subjects as flow_subjects

    dimension, acting_as_error = normalize_acting_as(acting_as, action="assign")
    if acting_as_error:
        return acting_as_error

    sid = (story_id or "").strip()
    if not sid:
        return json.dumps({"error": "story_id is required"}, ensure_ascii=False)

    # 身份不可得 ⇒ 不猜（与 owner 转让同一条纪律：拿不到主体就 fail closed）；
    # 诊断带结构化 reason / profile / detail / next_action（update 共用同一 helper）。
    credential, caller_error = _resolve_caller_for("指派", dimension)
    if caller_error:
        return caller_error

    result = flow_commands.assign_issue(
        credential,
        issue_id=sid,
        assignee_uid=(assignee or "").strip(),
        reason=(reason or "").strip(),
        # 工具层身份由框架给出（不是模型自述）⇒ 账号事实可直接断言，免一次取数
        account=flow_subjects.Account(
            uid=credential.normalized_uid, kind="agent", status="active", source="tool"
        ),
    )
    if not result.ok:
        return json.dumps(
            {
                "error": result.code,
                "http_status": result.http_status,
                "details": result.data,
            },
            ensure_ascii=False,
        )
    payload = dict(result.data)
    payload["ok"] = True
    return json.dumps(payload, ensure_ascii=False)


# ── action=update（编辑标题 / 描述 / 类型 —— 与 HTTP PATCH 同一条命令）──────


async def update_handler(
    story_id: str = "",
    title: Optional[str] = None,
    content: Optional[str] = None,
    type: Optional[str] = None,
    reason: str = "",
    expected_revision: Optional[int] = None,
    acting_as: str = ACTING_AS_DEFAULT,
) -> str:
    """编辑 Issue 的标题 / 描述 / 类型 · Edit an issue's title / content / type.

    与 ``PATCH /v1/issues/{issueId}`` **完全一致**：同一条命令
    (:func:`flow.commands.update_issue`)、同一套角色判据 (``issue:update`` = developer)、
    同一套审计事件。工具层不另造一套「改单」逻辑 —— 两套判据是这一层最容易长出来的债。

    🔴 为什么要有它（#43）：``title`` / ``content`` 以前**创建后不可改**，写错了只能删了
    重建，而删了会丢编号 / 事件 / 绑定。编辑是改一个字，不该等价于换一张单。

    ``None`` = **不改**（参数缺省）。要清空描述传空串 ``content=""`` ——
    空串是一个明确定义的动作，``null`` 不是（HTTP 层直接拒成 400）。

    Args:
        story_id: 目标 Issue（内部 id 或 ``KEY-123``）
        title: 新标题（trim 后 1–200 字符）；不传 = 不改
        content: 新描述（空串 = 清空正文）；不传 = 不改
        type: ``story`` | ``bug``；不传 = 不改。**改类型必须同时给 reason**
        reason: 变更原因（写进事件；``type`` 变更时必填）
        expected_revision: 期望的当前版本（乐观锁）。给了且不符 ⇒ ``version_conflict``；
            不给 = 不校验（但要清楚：不校验就可能覆盖别人的改动）
        acting_as: ``self``（默认）| ``owner`` —— 身份维度（#398）：``owner`` 时凭据带
            ``acting_as=owner`` 进同一条命令（授权查 ``:owner`` 组、项目角色按 owner
            算、审计 ``on_behalf`` 记 owner）；非法取值 ⇒ 结构化错误、不回落 self。

    Returns:
        JSON 结果（``changed=false`` = 同值 no-op，版本不涨）；被拒时带 ``code``。
    """
    from ..flow import commands as flow_commands
    from ..flow import subjects as flow_subjects

    dimension, acting_as_error = normalize_acting_as(acting_as, action="update")
    if acting_as_error:
        return acting_as_error

    sid = (story_id or "").strip()
    if not sid:
        return json.dumps({"error": "story_id is required"}, ensure_ascii=False)

    # 身份不可得 ⇒ 不猜（与 assign / owner 转让同一条纪律：拿不到主体就 fail closed）；
    # 诊断带结构化 reason / profile / detail / next_action（与 assign 共用同一 helper）。
    credential, caller_error = _resolve_caller_for("修改", dimension)
    if caller_error:
        return caller_error

    result = flow_commands.update_issue(
        credential,
        issue_id=sid,
        title=title,
        content=content,
        type=type,
        reason=(reason or "").strip(),
        expected_revision=expected_revision,
        # 工具层身份由框架给出（不是模型自述）⇒ 账号事实可直接断言，免一次取数
        account=flow_subjects.Account(
            uid=credential.normalized_uid, kind="agent", status="active", source="tool"
        ),
    )
    if not result.ok:
        return json.dumps(
            {
                "error": result.code,
                "http_status": result.http_status,
                "details": result.data,
            },
            ensure_ascii=False,
        )
    payload = dict(result.data)
    payload["ok"] = True
    return json.dumps(payload, ensure_ascii=False)


# ── 工具入口（单 handler · 按 args["action"] 分支）· Single entry point ──────

async def handler(
    action: str,
    entity: str = "story",
    title: Optional[str] = None,
    flow: str = "",
    content: Optional[str] = None,
    story_id: str = "",
    phase_id: str = "",
    sequence: int = 1,
    assignee: str = "",
    project: str = "",
    status: str = "",
    limit: int = 20,
    order_by: str = "updated_at",
    order_dir: str = "desc",
    verbose: bool = False,
    unbind: bool = False,
    reason: str = "",
    new_owner: str = "",
    owner_action: str = "view",
    type: Optional[str] = None,
    expected_revision: Optional[int] = None,
    business_line_key: str = "",
    acting_as: str = ACTING_AS_DEFAULT,
) -> str:
    """需求工具入口 · The single entry point of the ``story`` tool.

    Args:
        action: create | list | view | bind | flow_bind | owner | assign | update
        entity: create —— 'story'（默认）| 'phase' | 'task'（省略 = story）
        title: create —— 实体标题（entity='story' 时 = 需求一句话摘要）；
            update —— 新标题（缺省 = 不改）
        flow: create / flow_bind —— 流程名
        content: create —— 完整需求描述（仅 entity='story'）；
            update —— 新描述（缺省 = 不改；空串 = 清空正文）
        story_id: view / bind / flow_bind / owner / assign / update / create(phase|task)
            —— 内部 id 或 ``KEY-123``（内部 id 优先，找不到才按 issue_key 解析）
        phase_id: create(task) —— 所属 Phase
        sequence: create —— 排序序号
        assignee: create(task) —— 任务负责 Agent profile ID；assign —— 新负责人
        project: create(story) —— 项目名或 id（创建时即绑定上下文）
        status: list —— 过滤状态；flow_bind 的返回值里也有同名字段
        limit / order_by / order_dir / verbose: list —— 分页与口径
        unbind: bind —— True = 解绑（旧 ``story_bind(action="unbind")``）
        reason: flow_bind —— 绑定原因；update —— 变更原因（改 type 时必填）
        new_owner: owner —— 新所有者本体 agent id（仅 transfer 用）
        owner_action: owner —— 'view'（默认）| 'transfer'
        type: create / update —— 'story'（默认）| 'bug'。**仅 create 的 entity='story'
            与 update 有效**；create 的 entity='phase'/'task' 传了也回落 story
        expected_revision: update —— 期望的当前版本（乐观锁；缺省 = 不校验）
        acting_as: ``self``（默认）| ``owner`` —— 身份维度（#398）：``owner`` 时把
            effective dimension 递进凭据 / 命令层（授权查 ``:owner`` 组、项目角色按
            owner 算、审计 ``on_behalf`` 记 owner）。只对走凭据层的动作生效
            （``assign`` / ``update``）；其余动作传 ``owner`` ⇒ 结构化错误
            （``acting_as_not_supported``），非法值 ⇒ ``invalid_acting_as``。
    """
    act = (action or "").strip().lower()

    # ── 🚫 身份维度校验（#398）：先判再动 —— 非法取值 / 不支持的动作都**不执行**
    #    任何写入，也不静默回落 ``self``（回落会让调用方以为维度生效了）。
    dimension, acting_as_error = normalize_acting_as(acting_as, action=act)
    if acting_as_error:
        return acting_as_error

    if act == "create":
        return await create_handler(
            entity=entity, title=title or "", flow=flow or "", content=content or "",
            story_id=story_id or "", phase_id=phase_id or "", sequence=sequence,
            assignee=assignee or "", project=project or "",
            # 🔴 type 必须一路传到 trigger：CREATE 传对了、UPDATE 才改得动（#47）
            type=type or "story",
            # 0.4.0 · 卡 8 / #267：业务线分类（单值）
            business_line_key=business_line_key or "",
        )
    if act == "list":
        return await list_handler(
            status=status, limit=limit, order_by=order_by,
            order_dir=order_dir, verbose=verbose,
            business_line_key=business_line_key,
        )
    if act == "view":
        return await view_handler(story_id=story_id)
    if act == "bind":
        return await bind_handler(story_id=story_id, unbind=unbind)
    if act == "flow_bind":
        return await flow_bind_handler(story_id=story_id, flow=flow, reason=reason)
    if act == "owner":
        return await owner_handler(
            owner_action=owner_action, story_id=story_id, new_owner=new_owner,
        )
    if act == "assign":
        return await assign_handler(
            story_id=story_id, assignee=assignee, reason=reason, acting_as=dimension,
        )
    if act == "update":
        return await update_handler(
            story_id=story_id, title=title, content=content, type=type,
            reason=reason, expected_revision=expected_revision, acting_as=dimension,
        )

    if not act:
        return f"[story] ❌ 缺少 action · action is required（{' / '.join(STORY_ACTIONS)}）"
    return f"[story] ❌ 无效 action · Invalid action: '{act}'（{' / '.join(STORY_ACTIONS)}）"


# ── tool definition for ToolRegistry ────────────────────────────────

STORY_TOOL_DEF: dict[str, Any] = {
    "name": "story",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 六动作风险不同档：
    #   读（list / view）⇒ 汇总回合可读；写（create / bind / flow_bind）⇒ 不给。
    # 🔴 ``owner`` 是**二级动作**：``owner.view``（读归属）与 ``owner.transfer``
    #    （改归属）风险不同档 ⇒ 必须分开声明。只按外层 ``owner`` 判，两个方向都错：
    #    一起放行 = ``transfer`` 被**静默放行**；一起拒绝 = 连读归属都不给。
    #    ``default="view"`` 与 ``owner_handler(owner_action="view")`` 的签名默认值、
    #    以及 ``input_schema`` 里 ``owner_action`` 的 default 同源（守卫会校后者）。
    "policy": declare(
        tool="story",
        action_param="action",
        hint="read-or-write-story",
        actions={
            "create": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "list": {"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
            "view": {"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
            "bind": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "flow_bind": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "owner": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            # 指派负责人：与「派发」同档（换人 = 调度动作）；角色判据在命令层
            "assign": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            # 编辑标题 / 描述 / 类型：改的是工作项本体（写），角色判据在命令层（developer）
            "update": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
        },
        sub_actions={
            "owner": {
                "action_param": "owner_action",
                "default": "view",
                "actions": {
                    "view": {
                        "risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ,
                    },
                    "transfer": {
                        "risk": RISK_RISKY_WRITE, "summary_turn": False,
                        "class": CLASS_EXECUTE,
                    },
                },
            },
        },
    ),
    "description": (
        "需求工具 · The story tool (one tool, eight actions).\n\n"
        "ACTIONS:\n"
        "- create: 建 Story / Phase / Task（entity='story'|'phase'|'task'，按层级顺序）"
        "—— entity='story' 时 title = 一句话摘要、content = 完整需求、"
        "可选 flow 按模板建 Phase、可选 project 创建时即绑定项目上下文、"
        "可选 type='story'|'bug' 分类 · create a Story / Phase / Task\n"
        "- list: 列出 Story（状态过滤 + 排序 + 精简/完整标题口径）· list Stories\n"
        "- view: 查看一条 Story 的详情（含全部 Phase / Task 与 project_scope）· "
        "view one Story\n"
        "- bind: 绑定 / 解绑**当前会话焦点**到某条 Story（解绑用 unbind=true）· "
        "bind or unbind the session focus\n"
        "- flow_bind: 把 Story **显式**绑定到某个**已知**流程并按模板机械建 Phase"
        "（未知流程名会被拒绝并返回可选清单）· bind a Story to a known flow\n"
        "- owner: 查看 / 转让 Story 所有权（owner_action='view'|'transfer'；"
        "转让**只由人类显式指定**生效）· inspect or transfer Story ownership\n\n"
        "- assign: 指派 / 撤销需求或缺陷的**负责人**（assignee=profile id；空串 = 撤销；"
        "判据与 HTTP 接口同源 = 项目 maintainer 档）· assign or unassign the person doing it\n"
        "- update: 编辑 Issue 的 title / content / type（写错了不用删了重建 —— "
        "删了会丢编号 / 事件 / 绑定）。字段缺省 = 不改，content 空串 = 清空正文；"
        "改 type 必须给 reason；带 expected_revision 可做乐观锁（不符 ⇒ version_conflict）· "
        "edit an issue's title / content / type\n"
        "acting_as（可选，缺省 'self'）：身份维度 —— 'self' 以智能体自己行动；"
        "'owner' 代表责任主体（项目的 owner）行动（授权查 :owner 组 / owner:delegate 开关、"
        "项目角色按 owner 算、审计 on_behalf=owner）。目前只有 assign / update 真的走凭据层，"
        "其余动作传 'owner' 会返回 acting_as_not_supported；取值不认识 ⇒ invalid_acting_as"
        "（不回落 self）。· identity dimension: self (default) | owner\n"
        "审批类动作（删除 / 归档 / 审批放行）不在本工具内："
        "story_delete / story_archive / story_approval 各自独立，风险不同档。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(STORY_ACTIONS),
                "description": (
                    "操作类型 · Action: create / list / view / bind / flow_bind / owner /"
                    " assign / update"
                ),
            },
            "entity": {
                "type": "string",
                "enum": ["story", "phase", "task"],
                "description": (
                    "create 的实体类型：story（**省略时的默认值**）→ phase → task"
                    "（按层级创建）· entity to create (default: story)"
                ),
                "default": "story",
            },
            "title": {
                "type": "string",
                "description": (
                    "create 的实体标题；entity='story' 时 = 需求一句话摘要"
                    "（≤200 字符，与 API 创建/编辑同一口径；超 200 直接拒绝、不截断）；"
                    "update = 新标题"
                    "（trim 后 1–200 字符，缺省 = 不改）· title"
                ),
            },
            "content": {
                "type": "string",
                "description": (
                    "create：完整需求描述（可选，仅 entity='story' 用；"
                    "title/content 分开落库）；update：新描述（缺省 = 不改，"
                    "空串 = 清空正文）· full requirement text"
                ),
            },
            "type": {
                "type": "string",
                "enum": ["story", "bug"],
                "default": "story",
                "description": (
                    "Issue 类型：story（需求，默认）| bug（缺陷）。"
                    "**仅 create 的 entity='story' 与 update 有效** —— "
                    "create 的 entity='phase'/'task' 不属于 Issue，传了也回落 story。"
                    "只是分类：bug 与需求走同一套 claim / delivery / acceptance，"
                    "不会因为类型少一步或换一套状态。update 改类型必须同时给 reason"
                    "（审计要回答「为什么改判」）· issue type"
                ),
            },
            "flow": {
                "type": "string",
                "description": (
                    "流程名（create：按模板建 Phase；flow_bind：要绑定的已知流程）· "
                    "flow name"
                ),
            },
            "business_line_key": {
                "type": "string",
                "description": (
                    "业务线分类（0.4.0）：create(story) 落 Issue 的业务线 key（须为已定义业务线；"
                    "未给 flow 时用该业务线的骨架当默认流程）；list 按该分类过滤。"
                    "空 = 未指定/未分类 · business line classification"
                ),
            },
            "story_id": {
                "type": "string",
                "description": (
                    "Story ID（create 建 phase/task、view、bind、flow_bind、owner、"
                    "assign、update 用；内部 id 或 KEY-123 —— 内部 id 优先，"
                    "找不到才按 issue_key 解析；歧义 fail closed）· Story id"
                ),
            },
            "phase_id": {
                "type": "string",
                "description": "所属 Phase ID（仅 create 的 entity='task'）· phase id",
            },
            "sequence": {
                "type": "integer",
                "description": "排序序号（create，默认 1）· sequence",
                "default": 1,
            },
            "assignee": {
                "type": "string",
                "description": (
                    "负责人 profile ID：create 的 entity='task' 用它建任务；"
                    "assign 用它指定新负责人（空串 = 撤销指派）· assignee"
                ),
            },
            "project": {
                "type": "string",
                "description": (
                    "项目名或 id（可选，仅 create 的 entity='story'）⇒ 创建时即绑定"
                    "「项目上下文」；未给 ⇒ 不绑；给了但不存在 ⇒ 报错 + 可用清单，"
                    "Story 不会创建 · project scope at creation"
                ),
            },
            "status": {
                "type": "string",
                "description": (
                    "list 的过滤状态：open / in_progress / done / archived"
                    "（空=所有）· status filter"
                ),
            },
            "limit": {
                "type": "integer",
                "description": "list 返回数量上限（默认 20）· page size",
                "default": 20,
            },
            "order_by": {
                "type": "string",
                "enum": ["created_at", "updated_at"],
                "description": "list 排序字段（默认 updated_at；找最老的用 created_at）",
                "default": "updated_at",
            },
            "order_dir": {
                "type": "string",
                "enum": ["asc", "desc"],
                "description": "list 排序方向（默认 desc）",
                "default": "desc",
            },
            "verbose": {
                "type": "boolean",
                "description": (
                    "list：false（默认）= title 截断 40 字、不含 content；"
                    "true = 完整 title"
                ),
                "default": False,
            },
            "unbind": {
                "type": "boolean",
                "description": (
                    "bind：true = 解除当前会话的 Story 绑定（不需要 story_id）；"
                    "false（默认）= 绑定到 story_id"
                ),
                "default": False,
            },
            "reason": {
                "type": "string",
                "description": (
                    "flow_bind 的绑定原因（写入绑定历史）；update 的变更原因"
                    "（**改 type 时必填**，写进事件）· binding / edit reason"
                ),
            },
            "expected_revision": {
                "type": "integer",
                "description": (
                    "update：期望的当前 revision（乐观锁）。给了且与库里不一致 ⇒ "
                    "version_conflict（不覆盖别人的改动）；省略 = 不校验 · expected revision"
                ),
            },
            "new_owner": {
                "type": "string",
                "description": (
                    "owner：新所有者的**本体 agent id**（仅 owner_action='transfer' 用）；"
                    "分身形态（如 'X#3'）会被拒绝 · new owner host id"
                ),
            },
            "owner_action": {
                "type": "string",
                "enum": ["view", "transfer"],
                "description": (
                    "owner 的子动作：view（默认，只读查看归属）/ transfer"
                    "（转让，仅人类显式指定生效）"
                ),
                "default": "view",
            },
            "acting_as": {
                "type": "string",
                "enum": ["self", "owner"],
                "description": (
                    "身份维度（#398，可选，缺省 self）：self = 以智能体自己行动；"
                    "owner = 代表责任主体（owner）行动（授权查 :owner 组 / owner:delegate、"
                    "项目角色按 owner 算、审计 on_behalf=owner）。只有 assign / update 真的走"
                    "凭据层，其余动作传 owner 会返回 acting_as_not_supported；"
                    "取值不认识 ⇒ invalid_acting_as（不回落 self）· identity dimension"
                ),
                "default": "self",
            },
        },
        "required": ["action"],
    },
    "handler": handler,
}


def create_story_tool() -> dict[str, Any]:
    """返回 story 工具定义（副本）· Return a copy of the story tool definition."""
    return dict(STORY_TOOL_DEF)
