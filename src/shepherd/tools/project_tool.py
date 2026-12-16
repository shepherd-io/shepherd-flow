"""项目创建入口（智能体侧）· Project creation entry — agent side.

设计依据 · Design:
  ``设计文档「项目路径与搜索工具重构」v1.0``
  —— §十三 裁定 2（运营裁定 · 2026-09-17）：
     **智能体可以创建项目 —— 但必须由人类授权**（走审批链路）
     §13.5（缺口的记录）：CLI 入口给**人**用，智能体侧在此补齐

两件工具 · Two tools:
  ① ``project_create`` 🔴 **审批工具（P0）** —— 人类授权才执行
     参数：``name`` / ``description`` / ``paths``（**必须给**，不建空项目）
  ② ``project_list``   ✅ **只读** —— 智能体日常够用（看有哪些项目 + 路径）

三条边界（**都在本文件内强制** · all enforced here）:

  1. **无审批通道 ⇒ 即时拒绝** —— 不等、也不放过
     「等待必须有等待对象」（先例 · ``docs/design/tool-system.md``）：引擎 / 适配器未注入，
     或**没有会话**（授权卡不知道发哪里）⇒ 立即返回 ``denied``，
     **不落任何项目行**、**不挂 600s**。静默放过 = 越权建项目；无限等待 = 卡死会话。
  2. **先校验后申请** —— 参数不合法（无 name / 无 paths / 相对路径 / 重名）
     ⇒ **连审批卡都不发**，直接 ``rejected``（不拿人类的时间换一次必然失败的申请）。
  3. **授权后才落库** —— ``projects`` 表只在 ``approved`` 分支被写。
     拒绝 / 超时 / 无通道 ⇒ **projects 行数不变**（不留半成品）。

审计 · Audit:
  审批记录落 ``approval_requests``（action='project.create' / P0 / 谁批的 + 何时），
  项目行 ``projects.created_by`` 填**授权人**（``human:<open_id>``）——
  「谁授权的」与「谁建的」在授权链路里是同一件事（设计侧 §13.5 的运维口径）。

落库 · Store: ``flow.db``（与 CLI 入口同一数据层 —— 只调 ``flow/projects.py``，
**不自己建 SQL**）。

Design: docs/design/flow-engine.md（Story 的上下文约束）
"""

from __future__ import annotations

from . import tool_policy

from .tool_policy import (
    CLASS_EXECUTE,
    CLASS_READ,
    RISK_READ_ONLY,
    RISK_RISKY_WRITE,
    declare,
)

import json
import logging
from typing import Any, Optional

from ..approval.guard import approval_guard
from ..flow import projects as project_store

logger = logging.getLogger(__name__)

# ── Gateway 注入 · Injected by Gateway at init ──
# 与 tools/story_delete.py / tools/cron_tool.py 同一条链路（审批引擎 + 所在会话上下文）
_engine = None    # ApprovalEngine instance
_adapter = None   # FeishuApprovalAdapter (or any ApprovalAdapter)
_chat_id: str = ""
_agent_profile: str = ""

#: 审批超时 TTL（秒）· Approval timeout TTL，与 story_delete / cron 同一档（秒级危险动作）
APPROVAL_TTL_SECONDS = 600

#: 审批动作名 · Approval action name（审计按它检索）
ACTION_CREATE = "project.create"

#: 授权人前缀 —— 与 ``agent:<profile>`` / ``cli:<user>`` 同一套身份口径
HUMAN_PREFIX = "human:"


def set_approval_deps(engine, adapter) -> None:
    """注入审批引擎 + 适配器 · Inject approval engine + adapter from Gateway."""
    global _engine, _adapter
    _engine = engine
    _adapter = adapter


def set_project_context(chat_id: str, agent_profile: str) -> None:
    """设置当前会话上下文 · Set current session context (where the approval card goes)."""
    global _chat_id, _agent_profile
    _chat_id = chat_id
    _agent_profile = agent_profile


def _caller() -> str:
    """当前调用者 profile · Caller profile id（身份取自框架，**不取**工具参数）.

    与 ``story`` 工具（create / flow_bind 动作）同款：审计里的发起方必须**可核对**，
    而不是模型自述。身份不可得 ⇒ 留空（审计侧体现），不阻断申请。
    """
    try:
        from ..security.roles import current_profile_id

        return current_profile_id()
    except Exception as exc:  # noqa: BLE001 - 身份不可得不得连累申请
        logger.debug("project_create: caller identity unavailable: %s", exc)
        return ""


# ── 返回体 · Result helpers ──────────────────────────────────────────

def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _reject(code: str, message: str, **extra: Any) -> str:
    """参数 / 状态拒绝 —— **明确可读，且没有任何落库**（审批卡也不发）."""
    return _dumps({"status": "rejected", "error": code, "message": message, **extra})


def _denied(code: str, message: str, **extra: Any) -> str:
    """无审批通道 ⇒ 即时拒绝 · No approval channel ⇒ immediate deny.

    与「人类点了拒绝」区分开：本状态**从未发出授权卡**（``card_sent=False``），
    所以它不是「用户不同意」，而是「**没有可授权的对象**」—— 机器判据不同，
    修复动作也不同（补通道 vs 换个说法再问人）。
    """
    return _dumps({
        "status": "denied",
        "error": code,
        "message": message,
        "card_sent": False,
        "waited": False,
        **extra,
    })


def _available_projects() -> list:
    """可用项目清单（名 + id）—— 交给模型**自纠** · Available projects, for correction."""
    try:
        return [{"name": p.name, "id": p.id} for p in project_store.list_projects()]
    except Exception as exc:  # noqa: BLE001 - 清单拿不到不阻断报错本身
        logger.warning("project_create: list_projects failed: %s", exc)
        return []


# ── 参数校验 · Argument validation ───────────────────────────────────

def _clean_paths(paths: Any) -> tuple[list, Optional[str]]:
    """规范化路径列表 · Normalize the path list.

    返回 ``(绝对路径列表, 错误消息)`` —— 错误消息非空即**不应申请审批**。
    判据全部来自数据层 ``normalize_path``（相对路径不可审计 ⇒ 它自己就拒），
    本函数只负责**汇总成人能读的一句话**。
    """
    if paths is None:
        return [], None
    if not isinstance(paths, (list, tuple)):
        return [], f"paths 必须是字符串数组 · paths must be a list of strings: {paths!r}"
    cleaned, seen = [], []
    for raw in paths:
        if raw is None or not str(raw).strip():
            continue
        try:
            absolute = project_store.normalize_path(str(raw))
        except project_store.ProjectError as exc:
            return [], str(exc)
        if absolute in seen:
            return [], (
                f"同一次请求里有重复路径 · duplicate path in one request: {absolute}"
            )
        seen.append(absolute)
        cleaned.append(absolute)
    return cleaned, None


# ── ① 建项目（🔴 需人类授权）· create (approval-gated) ────────────────

async def create_handler(
    name: str = "",
    description: str = "",
    paths: Any = None,
    project_key: str = "",
    workspace_mode: str = "integrated",
) -> str:
    """建项目（人类授权后执行）· Create a project (human authorization required).

    Args:
        name: 项目名（调用方按名引用的键，全局唯一）
        description: 项目描述（可选）
        paths: 项目路径列表（``integrated`` **必须非空**；``none`` **必须为空**）
        project_key: Issue 编号前缀（**必填**，2–6 位大写字母/数字，创建后不可改）
        workspace_mode: ``integrated``（默认，项目有工程路径）/ ``none``（管理型项目，
            没有工程 —— 计划 / 文档 / 讨论类项目不需要假路径）

    Returns:
        JSON —— ``created`` / ``rejected`` / ``denied`` / ``timeout`` /
        ``create_failed``（每个分支都自带可读 message）
    """
    # ── 1. 参数校验（先校验后申请：不拿人类的时间换一次必然失败的申请）──
    clean_name = (name or "").strip()
    if not clean_name:
        return _reject(
            "name_required",
            "项目名不能为空 · project name is required"
            "（调用方按名引用，如 project=\"shepherd\"）",
        )

    try:
        clean_key = project_store.normalize_project_key(project_key)
    except project_store.ProjectKeyInvalid as exc:
        return _reject("project_key_invalid", str(exc), name=clean_name)

    try:
        clean_mode = project_store.normalize_workspace_mode(workspace_mode)
    except project_store.ProjectError as exc:
        return _reject("workspace_mode_invalid", str(exc), name=clean_name)

    clean_paths, path_error = _clean_paths(paths)
    if path_error:
        return _reject("invalid_path", path_error, name=clean_name)
    if clean_mode == project_store.WORKSPACE_MODE_NONE:
        # 意图自相矛盾：要工作区就该用 integrated（不静默丢弃给出的路径）
        if clean_paths:
            return _reject(
                "workspace_mode_conflict",
                "workspace_mode=none 的项目不接受 paths · a workspace-less project "
                "takes no paths（管理型项目没有工作区；要挂路径请用 "
                "workspace_mode=integrated）",
                name=clean_name,
                paths=clean_paths,
            )
    elif not clean_paths:
        return _reject(
            "paths_required",
            "integrated 项目必须至少给一条项目路径 · at least one path is required"
            " —— **不建空项目** · an empty project is NOT created"
            "（没有工程的项目请显式用 workspace_mode=\"none\"）",
            name=clean_name,
            hint="用 paths=[\"/abs/path\"] 重试（必须是**绝对**路径），"
                 "或 workspace_mode=\"none\" 建管理型项目 · retry with absolute paths, "
                 "or use workspace_mode=\"none\"",
        )

    try:
        existing = project_store.get_project_opt(clean_name)
    except Exception as exc:  # noqa: BLE001 - 查重失败不得静默放过重名
        return _reject("lookup_failed", f"项目查重失败 · lookup failed: {exc}", name=clean_name)
    if existing is not None:
        options = _available_projects()
        return _reject(
            "project_exists",
            f"项目名已存在 · project already exists: {clean_name}（id={existing.id}）"
            " —— 未重复创建 · nothing was created",
            name=clean_name,
            project_id=existing.id,
            available_project_names=[p["name"] for p in options],
        )

    # ── 2. 无审批通道 ⇒ 即时拒绝（不等、也不放过）──
    # 「等待必须有等待对象」：没有可发卡的会话 ⇒ 立刻拒绝，绝不挂满 TTL。
    if _engine is None:
        return _denied(
            "no_approval_channel",
            "无审批通道，拒绝建项目 · no approval channel — creation denied"
            "（审批引擎未注入 · approval engine is not configured）",
            name=clean_name,
        )
    if _adapter is None:
        return _denied(
            "no_approval_channel",
            "无审批通道，拒绝建项目 · no approval channel — creation denied"
            "（审批适配器未注入 · approval adapter is not configured）",
            name=clean_name,
        )
    if not (_chat_id or "").strip():
        return _denied(
            "no_approval_channel",
            "无审批通道，拒绝建项目 · no approval channel — creation denied"
            "（当前无飞书会话，授权卡无处可发 · no session to deliver the approval card）",
            name=clean_name,
        )

    # ── 3. 防重复申请（同名项目的一次申请在等决策 ⇒ 不叠卡）──
    target = f"Project {clean_name}"
    try:
        if _engine.has_pending(ACTION_CREATE, target):
            return _reject(
                "duplicate_pending",
                f"已有待决策的建项目申请 · a pending approval already exists: {target}",
                name=clean_name,
            )
    except Exception as exc:  # noqa: BLE001 - 探测失败按「无重复」继续（有库约束兜底）
        logger.debug("project_create: has_pending probe failed: %s", exc)

    # ── 4. 申请审批（P0 人类授权）· Request human authorization ──
    async with approval_guard(
        action=ACTION_CREATE,
        target=target,
        # 🔴 人类授权（P0）由**动作级声明**给出（project_create.sole ⇒ P0）。
        risk_level=tool_policy.approval_level("project_create"),
        requester=_agent_profile or f"agent:{_caller() or 'unknown'}",
        chat_id=_chat_id,
        context={
            "name": clean_name,
            "description": description,
            "paths": clean_paths,
            "project_key": clean_key,
            "workspace_mode": clean_mode,
        },
        timeout=APPROVAL_TTL_SECONDS,
        engine=_engine,
        adapter=_adapter,
    ) as req:
        if req.approved():
            return _create_now(req, clean_name, description, clean_paths, clean_key, clean_mode)
        if req.rejected():
            return _dumps({
                "status": "rejected",
                "error": "user_rejected",
                "name": clean_name,
                "approval_id": req.id,
                "message": "用户拒绝建项目 · the user rejected the project creation"
                           " —— 未创建 · nothing was created",
            })
        return _dumps({
            "status": "timeout",
            "error": "approval_timeout",
            "name": clean_name,
            "approval_id": req.id,
            "message": "授权超时，未建项目 · approval timed out — nothing was created",
        })

    # 不可达 · Unreachable — defensive fallback（所有分支已返回）
    return _dumps({
        "status": "error",
        "error": "unexpected_state",
        "message": "审批状态机出现意外状态 · unexpected approval state",
    })


def _knowledge_notice(project_id: str) -> Optional[str]:
    """未建库提示 · "no knowledge base yet" notice for a freshly created project.

    口径（设计 §26.2）：**只提示，不创建**。建目录 / ``git init`` 都是有副作用的
    操作，必须由人确认后另行调用 ``scaffold_project_kb(confirmed=True)`` ——
    本函数**只**返回一句话，绝不 ``mkdir`` / ``git init`` / 改 ``project_kb``。

    「已建好」= ``project_kb`` 有绑定且 ``repo_path`` 指向真仓库 ⇒ ``None``。

    为什么要 ``try``：提示是**附加信息**，查不到不能把「项目已建成功」的结论
    改写成失败（那会让调用方以为项目没建）。查不出来 ⇒ ``None``（不作任何断言）。
    """
    try:
        from ..knowledge.scaffold import missing_kb_notice

        return missing_kb_notice(project_id)
    except Exception as exc:  # noqa: BLE001 - 提示失败不连累「已创建」这个事实
        logger.warning("project_create: knowledge notice failed for %s: %s", project_id, exc)
        return None


def _create_now(
    req, name: str, description: str, paths: list, project_key: str, workspace_mode: str
) -> str:
    """授权通过 ⇒ 落库 · Approved ⇒ persist（**先建项目，再逐条挂路径**）.

    ``created_by`` = **授权人**（``human:<open_id>``）；拿不到决策人 ⇒
    ``human:unknown``（**不编造**，审计侧如实体现）。

    ``workspace_mode='none'`` ⇒ **不挂任何路径**（校验阶段已保证 ``paths`` 为空）：
    管理型项目的「没有工作区」是创建时的事实，不是事后补出来的。

    返回体恒带 ``knowledge_notice``：项目**未建知识库**时是可直接回给用户的一句话
    （``knowledge.missing_notice``），已建好时是 ``None``。**只提示，不创建** ——
    本函数不建目录、不 ``git init``、不动 ``project_kb``。
    """
    raw_approved_by = (
        f"{HUMAN_PREFIX}{req.decided_by}" if req.decided_by else f"{HUMAN_PREFIX}unknown"
    )

    def _fail_create(message: str, code: str = "") -> str:
        payload_fail: dict[str, Any] = {
            "status": "create_failed",
            "error": "create_failed",
            "name": name,
            "project_key": project_key,
            "workspace_mode": workspace_mode,
            "approval_id": req.id,
            "message": message,
        }
        if code:
            payload_fail["code"] = code
        return _dumps(payload_fail)

    # #149：成员写边界统一解析（走 #141 resolver）—— 授权人 human:<id> 与调用方
    # profile id 都先归一到 canonical UID 再落库；解析失败显式 create_failed，不静默写 legacy。
    from ..flow import subjects as _subjects

    try:
        approved_res = _subjects.resolve_member_identity(raw_approved_by)
    except Exception as exc:  # noqa: BLE001 - resolver 异常单独成码
        return _fail_create(
            f"授权人身份解析异常 · approver resolution failed: {exc}",
            _subjects.CODE_IDENTITY_RESOLUTION_FAILED,
        )
    if not approved_res.ok:
        return _fail_create(
            f"授权人身份无法解析 · approver identity unresolvable: "
            f"{raw_approved_by} ({approved_res.code}) {approved_res.detail}".strip(),
            approved_res.code,
        )
    approved_by = approved_res.uid

    caller = _caller()
    agent_uid = ""
    if caller:
        try:
            caller_res = _subjects.resolve_member_identity(caller)
        except Exception as exc:  # noqa: BLE001
            return _fail_create(
                f"调用方身份解析异常 · caller resolution failed: {exc}",
                _subjects.CODE_IDENTITY_RESOLUTION_FAILED,
            )
        if not caller_res.ok:
            return _fail_create(
                f"调用方身份无法解析 · caller identity unresolvable: "
                f"{caller} ({caller_res.code}) {caller_res.detail}".strip(),
                caller_res.code,
            )
        agent_uid = caller_res.uid

    try:
        project = project_store.create_project(
            name=name,
            description=description or "",
            created_by=approved_by,
            project_key=project_key,
            workspace_mode=workspace_mode,
            # 项目一出生就「一个人 + 一个 AI」：人是 owner（批准者），AI 是 maintainer
            agent_uid=agent_uid,
        )
    except Exception as exc:  # noqa: BLE001 - 冲突 / 库错都要可见，不吞
        return _dumps({
            "status": "create_failed",
            "error": "create_failed",
            "name": name,
            "project_key": project_key,
            "workspace_mode": workspace_mode,
            "approval_id": req.id,
            "message": f"授权已通过，但建项目失败 · approved, but creation failed: {exc}",
        })

    added, failed = [], []
    for index, path in enumerate([] if workspace_mode == project_store.WORKSPACE_MODE_NONE else paths):
        role = project_store.ROLE_PRIMARY if index == 0 else project_store.ROLE_SECONDARY
        try:
            row = project_store.add_path(project.id, path, role=role)
        except Exception as exc:  # noqa: BLE001 - 逐条汇报，绝不静默丢路径
            failed.append({"path": path, "error": str(exc)})
            continue
        added.append({"path": row.path, "role": row.role, "id": row.id})

    payload: dict[str, Any] = {
        "status": "created" if not failed else "created_partial",
        "id": project.id,
        "name": project.name,
        "project_key": project.project_key,
        "description": project.description,
        "created_by": project.created_by,
        "created_at": project.created_at,
        "workspace_mode": project.workspace_mode,
        "approved_by": approved_by,
        "approval_id": req.id,
        "primary": next((p["path"] for p in added if p["role"] == project_store.ROLE_PRIMARY), ""),
        "paths": added,
        # 未建库提示（**只提示，不创建**）：字段恒在（字符串或 null），语义稳定 ——
        # 调用方据此问人「要不要建知识库」，而不是自己猜或静默建目录。
        "knowledge_notice": _knowledge_notice(project.id),
        "message": (
            (
                f"项目已创建（管理型，无工作区）· project created without a workspace: "
                f"{project.name}"
            )
            if project.workspace_mode == project_store.WORKSPACE_MODE_NONE else
            (
                f"项目已创建 · project created: {project.name}"
                if not failed else
                f"项目已创建，但有 {len(failed)} 条路径未挂上 · project created, "
                f"{len(failed)} path(s) failed"
            )
        ),
    }
    if failed:
        payload["failed_paths"] = failed
    return _dumps(payload)


# ── ② 只读清单 · read-only list ──────────────────────────────────────

def _project_view(project) -> dict:
    """单个项目的展示形状（名 / 描述 / 路径 + primary）· One project as a dict."""
    paths = []
    try:
        for row in project_store.list_paths(project.id):
            item = {"path": row.path, "role": row.role, "id": row.id}
            if row.name:
                item["name"] = row.name
            paths.append(item)
    except Exception as exc:  # noqa: BLE001 - 路径读不出来不影响项目本身可见
        logger.warning("project_list: list_paths failed for %s: %s", project.id, exc)
    return {
        "id": project.id,
        "name": project.name,
        "project_key": project.project_key,
        "description": project.description,
        "created_by": project.created_by,
        "created_at": project.created_at,
        # 读面同口径：管理型项目 paths 为空**不是**异常，调用方看 mode 就知道为什么
        "workspace_mode": project.workspace_mode,
        "primary": next((p["path"] for p in paths if p["role"] == project_store.ROLE_PRIMARY), ""),
        "paths": paths,
    }


async def list_handler() -> str:
    """列项目（**只读，无需授权**）· List projects (read-only, no approval).

    智能体最常需要的那一问：「现在有哪些项目？路径是什么？」
    —— 只读所以不设门禁（与 §13 裁定 3「只读 ⇒ 一律放行 + 审计」同一口径）。
    """
    try:
        projects = [_project_view(p) for p in project_store.list_projects()]
    except Exception as exc:  # noqa: BLE001 - 读失败要如实说，不能装作"没有项目"
        return _dumps({
            "status": "error",
            "error": "list_failed",
            "message": f"项目清单读取失败 · failed to list projects: {exc}",
        })
    return _dumps({
        "status": "ok",
        "count": len(projects),
        "projects": projects,
        "names": [p["name"] for p in projects],
    })


# ── 工具定义 · Tool definitions ─────────────────────────────────────

PROJECT_CREATE_TOOL_DEF: dict[str, Any] = {
    "name": "project_create",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 建项目（业务范围的声明）⇒ §13 裁定 2：**智能体可以建，但必须人类授权**
    # （P0）。汇总回合不给。
    "policy": declare(
        tool="project_create",
        sole={
            "risk": RISK_RISKY_WRITE,
            "approval": "P0",
            "summary_turn": False,
            "class": CLASS_EXECUTE,
            "hint": "create-project",
        },
    ),
    "description": (
        "创建「项目」（业务范围的声明）· Create a project (a business-scope declaration).\\n"
        "🔴 **本工具需人类授权**：调用后通过审批引擎发送飞书授权卡并等待用户确认，"
        "未批准（含拒绝 / 超时 / 无审批通道）**不创建任何东西**。\\n"
        "项目建好后 `story(action='create', project=\"<name>\")` 即可把 Story 绑到该范围。\\n"
        "参数：name（项目名，全局唯一，调用方按名引用）/ project_key（**必填**，Issue "
        "编号前缀，2–6 位大写字母/数字，创建后不可改）/ description（可选）/ "
        "workspace_mode（默认 integrated）/ paths（integrated **必须 ≥1 条**绝对路径，"
        "**第一条 = primary**；workspace_mode=\"none\" **必须为空** —— 管理型项目"
        "（计划 / 文档 / 讨论）没有工程，不需要假路径）\\n"
        "结果里的 `knowledge_notice`：项目还没有知识库时是一句可直接转述的提示"
        "（**只提示、不自动创建**），已建好时为 null。\\n"
        "Requires human authorization: sends a Feishu approval card and waits; "
        "nothing is created unless approved. `project_key` is mandatory and immutable. "
        "`paths` is required for integrated projects (first one becomes primary) and "
        "must be empty when `workspace_mode` is \"none\"."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "项目名（全局唯一，如 \"shepherd\"；Story 绑定时按名引用）",
            },
            "project_key": {
                "type": "string",
                "pattern": "^[A-Z0-9]{2,6}$",
                "description": (
                    "Issue 编号前缀（**必填**，创建后不可改）· Project key / issue prefix. "
                    "2–6 位大写字母或数字，如 PAY / GAME01"
                ),
            },
            "description": {
                "type": "string",
                "description": "项目描述（可选）· Optional project description",
            },
            "workspace_mode": {
                "type": "string",
                "enum": ["integrated", "none"],
                "default": "integrated",
                "description": (
                    "工作区模式 · Workspace mode. integrated（默认）= 项目有工程路径，"
                    "paths 必填；none = **管理型项目**（没有工程，paths 必须为空）"
                ),
            },
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "项目路径（integrated **必须 ≥1 条**，绝对路径；"
                    "workspace_mode=\"none\" **必须为空**）· Project paths "
                    "(required ≥1 absolute path for integrated; must be empty for none). "
                    "第一条为 primary（单文件类工具的默认落点），其余为 secondary"
                ),
            },
        },
        "required": ["name", "project_key"],
    },
    "handler": create_handler,
}


PROJECT_LIST_TOOL_DEF: dict[str, Any] = {
    "name": "project_list",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 列项目：只读、免审批、汇总回合可用。
    "policy": declare(
        tool="project_list",
        sole={"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
    ),
    "description": (
        "列出全部「项目」及其路径 · List projects and their paths (read-only).\\n"
        "只读、无需授权 —— 用来确认「有哪些项目 / 项目在哪些路径上」，"
        "结果可直接用于 story(action='create', project=...) 与路径类工具的作用域。"
    ),
    "input_schema": {"type": "object", "properties": {}},
    "handler": list_handler,
}
