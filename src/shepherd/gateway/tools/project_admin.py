"""``bind_project`` —— 群 → 项目绑定的智能体入口 · Agent-facing binding tool.

从哪里来 · Why a tool
    绑定**不由群内指令触发**（指令要处理权限、拼写、误触发）：人类在群里或私聊里
    用自然语言说「把本群绑到 shepherd 项目」，智能体据此调用本工具完成绑定，
    回执里说清「哪个群、哪个项目、生效范围」。设计 §四（绑定流程）。

三条边界（都在本文件内强制 · enforced here）
    1. **不匿名** —— 操作人由网关注入的**当前消息上下文**给出（``human:<open_id>``），
       **不取模型自述**。没有上下文 / 认不出人 ⇒ 直接 ``denied``，不落库。
    2. **仅 owner 或 allowlist** —— 项目 owner（``projects.created_by`` 或
       ``project_members`` 角色 owner）或 ``deployment.feishu.allowed_users``
       白名单里的人可绑定；其余 ``forbidden``。白名单里的 ``*`` = 任何已识别的人。
       这是工具层的权限判定（本仓没有原生多用户 ACL，见设计 §八）。
    3. **参数先校验** —— 项目不存在 / 空 chat_id / 空 project_id ⇒ 明确拒绝
       （``rejected``），**不写绑定表**；失败不阻塞会话。

数据层 · Store：:mod:`shepherd.gateway.project_binding`（唯一写点，含审计）。
本工具**不碰 SQL**：绑定 / 换绑 / 解绑 / 幂等语义都在数据层。

Design: docs/design/project-binding.md
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ...flow import authz as flow_authz
from ...flow import projects as project_store
from ...tools.tool_policy import (
    CLASS_EXECUTE,
    RISK_RISKY_WRITE,
    declare,
)
from .. import project_binding

logger = logging.getLogger(__name__)

ACTION_BIND = "bind"
ACTION_UNBIND = "unbind"
_ACTIONS = (ACTION_BIND, ACTION_UNBIND)

#: 身份前缀 —— 与 ``tools/project_tool.py``（``human:<open_id>``）同一套口径，
#: 这样 ``projects.created_by`` / ``project_members.uid`` 与 ``bound_by`` 可直接对账。
HUMAN_PREFIX = "human:"

# ── 网关注入的会话上下文 · Injected per message by the gateway ──────────
# 与 ``tools/project_tool.set_project_context`` / ``tools/issue.set_bind_context``
# 同款：工具层不自己解析 chat_id ↔ 用户，网关在每条消息处理前注进来。
_context: dict[str, str] = {
    "chat_id": "",
    "open_id": "",
    "user_id": "",
    "agent_profile": "",
}

#: ``deployment.feishu.allowed_users`` 的白名单（空 = 只有 owner 可以）；``*`` = 任意已识别的人。
_allowlist: frozenset[str] = frozenset()


def set_project_admin_context(
    *,
    chat_id: str = "",
    open_id: str = "",
    user_id: str = "",
    agent_profile: str = "",
) -> None:
    """设置当前消息上下文（网关调用）· Set the current message context (gateway).

    ``chat_id``：群 id —— 人类说「本群」时它就是目标；
    ``open_id`` / ``user_id``：发言人身份（union uid 解析成功时两者都有）；
    ``agent_profile``：哪个智能体在执行（只进审计，不参与授权）。
    """
    _context["chat_id"] = str(chat_id or "")
    _context["open_id"] = str(open_id or "")
    _context["user_id"] = str(user_id or "")
    _context["agent_profile"] = str(agent_profile or "")


def set_project_admin_allowlist(open_ids: Iterable[str]) -> None:
    """注入绑定白名单（``deployment.feishu.allowed_users``，网关启动时调用）.

    空集 ⇒ 只有项目 owner 能绑定（**不是**「所有人」）；含 ``*`` ⇒ 任意已识别的人。
    与审批卡操作白名单（``run_feishu._get_allowed_users``）同一个配置源，不另造开关。
    """
    global _allowlist
    _allowlist = frozenset(
        str(item).strip() for item in (open_ids or ()) if str(item).strip()
    )


def reset_project_admin_context() -> None:
    """清空上下文与白名单（测试 / 进程生命周期用）· Reset injected state."""
    global _allowlist
    _context.update({"chat_id": "", "open_id": "", "user_id": "", "agent_profile": ""})
    _allowlist = frozenset()


# ── 身份与授权 · Identity & authorization ─────────────────────────────


@dataclass(frozen=True)
class _Caller:
    """当前发言人 · The human behind this message."""

    open_id: str = ""
    user_id: str = ""
    agent_profile: str = ""

    @property
    def uid(self) -> str:
        """审计 / 绑定表用的操作人（``human:<open_id>``，无 open_id 时退 union uid）."""
        raw = self.open_id or self.user_id
        return f"{HUMAN_PREFIX}{raw}" if raw else ""

    @property
    def known(self) -> bool:
        return bool(self.open_id or self.user_id)

    def identity_candidates(self) -> frozenset[str]:
        """可与 ``created_by`` / 成员 uid 对账的写法（去空）."""
        raw = {self.open_id, self.user_id}
        prefixed = {f"{HUMAN_PREFIX}{v}" for v in raw if v}
        return frozenset(v for v in raw | prefixed if v)


def _caller() -> _Caller:
    return _Caller(
        open_id=_context.get("open_id", "").strip(),
        user_id=_context.get("user_id", "").strip(),
        agent_profile=_context.get("agent_profile", "").strip(),
    )


def _is_project_owner(project: Any, caller: _Caller) -> bool:
    """项目 owner：``created_by`` 对账，或 ``project_members`` 里角色为 owner.

    ``authz.has_role`` 是 fail-closed 的只读判定（表缺失 / 库错 ⇒ ``False``），
    本函数吞掉它的异常：判定不了就是「不是 owner」，不放行。
    """
    created_by = str(getattr(project, "created_by", "") or "").strip()
    candidates = caller.identity_candidates()
    if created_by and created_by in candidates:
        return True
    for uid in candidates:
        try:
            if flow_authz.has_role(uid, str(getattr(project, "id", "")), "owner"):
                return True
        except Exception as exc:  # noqa: BLE001 - 判定不可用 ⇒ 不放行
            logger.debug("bind_project: owner probe failed for %s: %s", uid, exc)
    return False


def _authorize(project: Any, caller: _Caller) -> str:
    """→ 空串 = 允许；否则拒绝码（``unauthenticated`` / ``forbidden``）."""
    if not caller.uid:
        return "unauthenticated"
    if _is_project_owner(project, caller):
        return ""
    if "*" in _allowlist:
        return ""
    if caller.open_id and caller.open_id in _allowlist:
        return ""
    if caller.user_id and caller.user_id in _allowlist:
        return ""
    return "forbidden"


# ── 返回体 · Result helpers ──────────────────────────────────────────


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _deny(
    code: str,
    message: str,
    *,
    action: str,
    chat_id: str,
    project_id: str = "",
    caller: _Caller,
) -> str:
    """拒绝一条调用：**不落库**，但留下审计（防越权留痕）· Deny + audit."""
    project_binding.audit_event(
        action,
        chat_id=chat_id,
        project_id=project_id,
        actor=caller.uid,
        outcome="denied",
        detail=code,
    )
    return _dumps(
        {
            "status": "denied",
            "error": code,
            "message": message,
            "chat_id": chat_id,
            "project_id": project_id,
        }
    )


def _reject(code: str, message: str, **extra: Any) -> str:
    """参数 / 状态拒绝（可读、可改，不落库）· Param/state rejection, nothing written."""
    return _dumps({"status": "rejected", "error": code, "message": message, **extra})


# ── 工具处理 · Handlers ──────────────────────────────────────────────


async def bind_project_handler(
    action: str = ACTION_BIND,
    chat_id: str = "",
    project_id: str = "",
    note: str = "",
) -> str:
    """绑定 / 解绑「群 → 项目」 · Bind or unbind a group to/from a project.

    Args:
        action: ``bind``（默认）或 ``unbind``。
        chat_id: 群 id；省略 ⇒ 用当前消息上下文（人类说「本群」的情形）。
        project_id: 项目 id **或项目名**（``project_list`` 可查）；``bind`` 必填。
        note: 人类原话摘要 / 备注（可选，绑定时记录）。

    Returns:
        JSON 字符串：``status`` ∈ ``ok`` / ``denied`` / ``rejected``。
    """
    act = str(action or ACTION_BIND).strip().lower()
    if act not in _ACTIONS:
        return _reject(
            "unknown_action",
            f"action 只能是 {list(_ACTIONS)}，收到 {action!r} · "
            f"unknown action; expected one of {list(_ACTIONS)}",
            action=action,
        )

    caller = _caller()
    target_chat = str(chat_id or "").strip() or _context.get("chat_id", "").strip()
    if not target_chat:
        return _reject(
            "missing_chat_id",
            "缺少 chat_id，且当前会话没有群上下文 · missing chat_id and no "
            "session chat context (the agent must call this from the target group "
            "or pass chat_id explicitly)",
        )

    # ── 解绑 · Unbind ──
    if act == ACTION_UNBIND:
        existing = project_binding.get_binding(target_chat)
        if existing is None:
            return _dumps(
                {
                    "status": "ok",
                    "action": ACTION_UNBIND,
                    "result": "not_bound",
                    "chat_id": target_chat,
                    "message": "该群当前未绑定任何项目（无事可做）· "
                    "this group is not bound to any project",
                }
            )
        project = project_store.get_project_opt(existing.project_id)
        if project is not None:
            denial = _authorize(project, caller)
            if denial:
                return _deny(
                    denial,
                    "只有该项目的 owner 或白名单里的人可以解绑 · only a project owner or "
                    "an allow-listed operator may unbind this group",
                    action=ACTION_UNBIND,
                    chat_id=target_chat,
                    project_id=existing.project_id,
                    caller=caller,
                )
        wanted = str(project_id or "").strip()
        if wanted and project is not None and wanted not in (
            project.id,
            project.name,
        ):
            return _reject(
                "project_mismatch",
                f"该群绑定的是 {project.name}（{project.id}），与请求的 {wanted} 不一致 · "
                f"group is bound to {project.id}, not {wanted}",
                chat_id=target_chat,
                project_id=existing.project_id,
            )
        removed = project_binding.unbind(target_chat)
        return _dumps(
            {
                "status": "ok",
                "action": ACTION_UNBIND,
                "result": "unbound" if removed else "not_bound",
                "chat_id": target_chat,
                "project_id": existing.project_id,
                "project_name": project.name if project is not None else "",
                "message": "已解绑 · group unbound from the project",
            }
        )

    # ── 绑定 · Bind ──
    wanted = str(project_id or "").strip()
    if not wanted:
        return _reject(
            "missing_project_id",
            "bind 需要 project_id（项目 id 或项目名；可先用 project_list 查）· "
            "project_id is required for bind (use project_list to look it up)",
            chat_id=target_chat,
        )
    project = project_store.get_project_opt(wanted)
    if project is None:
        return _reject(
            "project_not_found",
            f"项目不存在：{wanted}（可先用 project_list 查现有项目）· "
            f"no such project: {wanted}",
            chat_id=target_chat,
            project_id=wanted,
        )

    denial = _authorize(project, caller)
    if denial:
        return _deny(
            denial,
            "只有该项目的 owner 或白名单里的人可以把群绑定到项目 · only a project "
            "owner or an allow-listed operator may bind a group to this project",
            action=ACTION_BIND,
            chat_id=target_chat,
            project_id=wanted,
            caller=caller,
        )

    try:
        binding = project_binding.bind(
            target_chat,
            project.id,
            bound_by=caller.uid,
            note=note,
        )
    except ValueError as exc:
        return _reject("invalid_arguments", str(exc), chat_id=target_chat)
    except Exception as exc:  # noqa: BLE001 - 库错要如实说，不能装作「绑定成功」
        logger.warning("bind_project: bind failed (chat=%s): %s", target_chat, exc)
        return _dumps(
            {
                "status": "error",
                "error": "bind_failed",
                "chat_id": target_chat,
                "project_id": project.id,
                "message": f"绑定写入失败 · failed to persist the binding: {exc}",
            }
        )

    return _dumps(
        {
            "status": "ok",
            "action": ACTION_BIND,
            "result": binding.status,
            "chat_id": binding.chat_id,
            "project_id": binding.project_id,
            "project_name": project.name,
            "bound_by": binding.bound_by,
            "bound_at": binding.bound_at,
            "note": binding.note,
            "message": (
                f"该群已绑定到项目「{project.name}」· group bound to project "
                f"{project.name}"
                if binding.status != project_binding.STATUS_ALREADY_BOUND
                else f"该群本来就绑在项目「{project.name}」上（未做改动）· "
                f"group was already bound to {project.name} (no change)"
            ),
        }
    )


# ── 工具定义 · Tool definition ───────────────────────────────────────

BIND_PROJECT_TOOL_DEF: dict[str, Any] = {
    "name": "bind_project",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 绑定 / 解绑都改归属（影响数据隔离与后续上下文），按 risky_write 记；
    # 授权由工具内的 owner/allowlist 判定 + 审批引擎（若接线）共同把关。
    "policy": declare(
        tool="bind_project",
        actions={
            ACTION_BIND: {
                "risk": RISK_RISKY_WRITE,
                "summary_turn": False,
                "class": CLASS_EXECUTE,
                "hint": "bind-group-to-project",
            },
            ACTION_UNBIND: {
                "risk": RISK_RISKY_WRITE,
                "summary_turn": False,
                "class": CLASS_EXECUTE,
                "hint": "unbind-group-from-project",
            },
        },
    ),
    "description": (
        "把「群」绑定到「项目」（或解绑）· Bind a group chat to a project (or unbind).\\n"
        "触发方式：人类用自然语言说「把本群绑到 X 项目」/「把本群从 X 解绑」，"
        "你据此调用本工具 —— **不要**要求人类敲指令。\\n"
        "参数：action（bind / unbind，默认 bind）/ chat_id（群 id；省略 = 当前会话所在群）"
        "/ project_id（**项目 id 或项目名**，可先用 project_list 查）/ note（人类原话摘要，可选）。\\n"
        "权限：只有项目 owner 或配置白名单里的人能绑定；未识别身份直接拒绝。"
        "重复绑定同一项目是幂等的（不改任何字段）；换绑另一个项目会原地更新。\\n"
        "Use this when a human asks (in plain language) to bind this group to a "
        "project. `project_id` accepts the project id or name. Only project owners "
        "or allow-listed operators may bind. Rebinding the same project is a no-op."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(_ACTIONS),
                "default": ACTION_BIND,
                "description": "bind（绑定/换绑，默认）或 unbind（解绑）",
            },
            "chat_id": {
                "type": "string",
                "description": (
                    "群 id（如 oc_xxx）。省略 ⇒ 用当前消息所在群 · group chat id; "
                    "omit to use the current chat"
                ),
            },
            "project_id": {
                "type": "string",
                "description": (
                    "项目 id 或项目名（bind 必填）· project id or name (required for bind)"
                ),
            },
            "note": {
                "type": "string",
                "description": "人类原话摘要 / 备注（可选）· optional note",
            },
        },
    },
    "handler": bind_project_handler,
}


__all__ = [
    "ACTION_BIND",
    "ACTION_UNBIND",
    "BIND_PROJECT_TOOL_DEF",
    "bind_project_handler",
    "reset_project_admin_context",
    "set_project_admin_allowlist",
    "set_project_admin_context",
]
