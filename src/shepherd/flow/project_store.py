"""项目角色 × 智能体 + 项目知识库元数据 · 数据层（不接工具）.

设计依据 · Design:
  Obsidian《群聊项目归属与话题增量同步》§26.4–26.6（角色 / 配置优先级 / 数据模型）
  Obsidian《项目归属与知识库 推进方案》C1（本模块的验收口径）

本模块只做**数据层**（**不接工具、不做权限判定**）· Scope:

  1. 角色指派：``set_role`` / ``remove_role`` / ``list_roles`` —— 一个项目可以挂
     多只智能体，一只智能体也可以在同一项目里承担多个角色。
  2. 角色解析：``resolve_role`` —— **只回答「谁来干这件事」**，不执行任何动作。
     - ``answer`` 为空 ⇒ 回落 ``conversation``（设计 §26.4 明文）
     - ``curator`` 为空 ⇒ ``None``（提交只进不出，停在 proposed；**不猜**一个默认整理者）
  3. 知识库绑定：``set_kb`` / ``get_kb`` —— 一个项目最多一个**独立**知识库仓库。

三条口径（与 DDL 一起读）:

  1. **同一 (project, agent, role) 只有一行** ⇒ 重复指派是更新 priority，
     不是长出重复行（``PRIMARY KEY(project_id, agent_profile, role)`` 兜底）。
  2. **priority 数值越大越优先**，同值按 ``agent_profile`` 字典序 ⇒ 解析结果
     稳定可复现（不依赖插入顺序，也不依赖 SQLite 的隐式 rowid 顺序）。
  3. **没有这一行 ≠ 有一个空值**：没登记角色 ⇒ ``resolve_role`` 返回 ``None``；
     没建知识库 ⇒ ``get_kb`` 返回 ``None``。不伪造默认值。

落库 · Store: ``flow.db``（与 ``projects`` / ``issues`` 同库）。表由
``flow/db.py::ensure_schema()`` 幂等自愈（flow.db 不跑 MigrationRunner）；
``migrations/039_project_roles.sql`` 是同一份 DDL 的可审阅契约与 repair 基线 ——
**改一处要改两处**（``tests/test_flow_schema_selfheal.py`` 逐字比对）。

边界（**不做** · Out of scope）:
  - 不做权限判定（谁能改角色是命令层 / 工具层的事，C2 的 bind_project 才管归属）；
  - 不做知识库脚手架与检索（C7 ``knowledge/scaffold.py`` / C8 ``knowledge/search.py``）；
  - 不建项目：项目不存在时**明确报错**，不静默补一条 ``projects`` 行。
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass

from . import db as _flow_db

# ── 角色 · Roles ─────────────────────────────────────────────────────
#: 在项目群里接消息、做增量拉取、决定是否进入回答
ROLE_CONVERSATION = "conversation"
#: 真正生成回答（为空 ⇒ 回落 conversation）
ROLE_ANSWER = "answer"
#: 整理知识库（为空 ⇒ 提交只进不出）
ROLE_CURATOR = "curator"

VALID_ROLES: tuple[str, ...] = (ROLE_CONVERSATION, ROLE_ANSWER, ROLE_CURATOR)

#: 角色为空时的回落目标（``None`` = 不回落到任何角色，解析结果为 ``None``）。
#: 🔴 只回落**一层**：conversation 也不存在 ⇒ None，不做 conversation→curator 之类的猜测。
_ROLE_FALLBACK: dict[str, str | None] = {
    ROLE_CONVERSATION: None,
    ROLE_ANSWER: ROLE_CONVERSATION,
    ROLE_CURATOR: None,
}

# ── 知识库状态 · Knowledge-base status ───────────────────────────────
#: 常规值（**当前不做枚举校验**：C7 scaffold 落地前状态集合还会变，
#: 提前钉死 CHECK 只会让新状态写不进去 —— 但空串永远非法）
KB_STATUS_ACTIVE = "active"


class ProjectStoreError(ValueError):
    """数据层校验失败（非法角色 / 空智能体名 / 项目不存在 / 相对路径 ...）.

    继承 ``ValueError``：调用方**尽力捕获**这一层就能给出可读的失败原因，
    无需依赖 sqlite3 的 ``IntegrityError`` 文案。
    """


@dataclass(frozen=True)
class AgentRole:
    """一行角色指派 · One role assignment."""

    project_id: str
    agent_profile: str
    role: str
    priority: int


@dataclass(frozen=True)
class ProjectKnowledgeBase:
    """一个项目的知识库元数据 · KB metadata of one project."""

    project_id: str
    repo_path: str
    git_remote: str
    vault_name: str
    status: str
    created_at: str


# ── 连接 · Connection ────────────────────────────────────────────────

def _connect() -> sqlite3.Connection:
    """打开 flow.db（**运行时**读 ``flow.db.DB_PATH`` ⇒ 测试 monkeypatch 即生效）."""
    conn = sqlite3.connect(_flow_db.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    # FK 真生效：项目不存在时由**库**拒绝写入（不是「先查后写」的应用层时序）
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _ensure_schema() -> None:
    """确保 flow.db 里本模块的两张表就绪（幂等；老库自愈）."""
    _flow_db.ensure_schema()


# ── 校验 · Validation ────────────────────────────────────────────────

def normalize_role(role: str) -> str:
    """写入 / 解析用的角色名：只接受 ``conversation`` / ``answer`` / ``curator``.

    大小写敏感（``"Answer"`` 不是 ``answer``）：宽进会让「写错的角色」静默变成
    一个永远解析不到的行，而调用方拿到 200 以为已生效。
    """
    value = (role or "").strip()
    if value not in VALID_ROLES:
        raise ProjectStoreError(
            f"role 只能是 {' / '.join(VALID_ROLES)}: {role!r}"
        )
    return value


def _normalize_profile(agent_profile: str) -> str:
    value = (agent_profile or "").strip()
    if not value:
        raise ProjectStoreError("agent_profile 不能为空")
    return value


def _normalize_priority(priority: int) -> int:
    if isinstance(priority, bool) or not isinstance(priority, int):
        raise ProjectStoreError(f"priority 必须是整数: {priority!r}")
    return priority


def _normalize_repo_path(repo_path: str) -> str:
    """知识库仓库路径：空（尚未落盘）或**绝对**路径。

    相对路径随 cwd 变化、不可审计（与 ``projects.normalize_path`` 同款理由）；
    这里**不做**存在性检查 —— 元数据可以先于目录落库（C7 scaffold 才是建目录的地方）。
    """
    raw = (repo_path or "").strip()
    if not raw:
        return ""
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        raise ProjectStoreError(f"知识库 repo_path 必须是**绝对**路径: {repo_path!r}")
    return os.path.normpath(expanded)


def _require_project(conn: sqlite3.Connection, project_id: str) -> str:
    """项目必须已存在（不静默建项目 —— 归属是 C2 的事）."""
    pid = (project_id or "").strip()
    if not pid:
        raise ProjectStoreError("project_id 不能为空")
    row = conn.execute("SELECT 1 FROM projects WHERE id = ?", (pid,)).fetchone()
    if row is None:
        raise ProjectStoreError(f"项目不存在: {project_id!r}")
    return pid


# ── 角色 · Roles ─────────────────────────────────────────────────────

def set_role(
    project_id: str,
    agent_profile: str,
    role: str,
    *,
    priority: int = 0,
) -> AgentRole:
    """指派角色（幂等 upsert）· Assign a role, updating priority on conflict.

    同一 ``(project_id, agent_profile, role)`` 重复调用**不会**长出第二行，
    只更新 ``priority``。一只智能体可以同时持有多个角色（一次调一个）。
    """
    pid = (project_id or "").strip()
    profile = _normalize_profile(agent_profile)
    wanted = normalize_role(role)
    prio = _normalize_priority(priority)

    _ensure_schema()
    conn = _connect()
    try:
        pid = _require_project(conn, pid)
        conn.execute(
            "INSERT INTO project_agent_roles (project_id, agent_profile, role, priority) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(project_id, agent_profile, role) "
            "DO UPDATE SET priority = excluded.priority",
            (pid, profile, wanted, prio),
        )
        conn.commit()
    finally:
        conn.close()
    return AgentRole(
        project_id=pid, agent_profile=profile, role=wanted, priority=prio
    )


def remove_role(project_id: str, agent_profile: str, role: str) -> bool:
    """撤销指派（只有真的删掉了行才返回 True）· Revoke one assignment."""
    pid = (project_id or "").strip()
    profile = _normalize_profile(agent_profile)
    wanted = normalize_role(role)

    _ensure_schema()
    conn = _connect()
    try:
        cursor = conn.execute(
            "DELETE FROM project_agent_roles "
            "WHERE project_id = ? AND agent_profile = ? AND role = ?",
            (pid, profile, wanted),
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def list_roles(project_id: str, *, role: str | None = None) -> list[AgentRole]:
    """列角色指派：``priority`` 降序、``agent_profile`` 升序（稳定排序）.

    Args:
        project_id: 项目 id。
        role: 只列某一个角色；``None`` ⇒ 列全部。

    Returns:
        :class:`AgentRole` 列表；项目没登记任何角色 ⇒ 空列表（不是 None）。
    """
    pid = (project_id or "").strip()
    wanted = normalize_role(role) if role is not None else None

    _ensure_schema()
    conn = _connect()
    try:
        if wanted is None:
            rows = conn.execute(
                "SELECT project_id, agent_profile, role, priority "
                "FROM project_agent_roles WHERE project_id = ? "
                "ORDER BY priority DESC, agent_profile ASC, role ASC",
                (pid,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT project_id, agent_profile, role, priority "
                "FROM project_agent_roles WHERE project_id = ? AND role = ? "
                "ORDER BY priority DESC, agent_profile ASC",
                (pid, wanted),
            ).fetchall()
        return [
            AgentRole(
                project_id=str(row["project_id"]),
                agent_profile=str(row["agent_profile"]),
                role=str(row["role"]),
                priority=int(row["priority"]),
            )
            for row in rows
        ]
    finally:
        conn.close()


def resolve_role(project_id: str, role: str = ROLE_ANSWER) -> str | None:
    """解析「这件事谁来干」⇒ agent_profile（解析不到返回 ``None``）.

    规则（设计 §26.4，只回落一层）:
      * ``answer`` 没有指派 ⇒ 用 ``conversation`` 的解析结果（同一只兼答）
      * ``conversation`` / ``curator`` 没有指派 ⇒ ``None``（不猜、不造默认值）

    未指派 / 项目不存在都返回 ``None`` —— 这是**查询结论**，不是异常；
    调用方（C6 接线）据此决定降级，而不是被一个 KeyError 打断消息处理。
    """
    wanted = normalize_role(role)
    holders = list_roles(project_id, role=wanted)
    if holders:
        return holders[0].agent_profile
    fallback = _ROLE_FALLBACK[wanted]
    if fallback is not None:
        holders = list_roles(project_id, role=fallback)
        if holders:
            return holders[0].agent_profile
    return None


# ── 知识库 · Knowledge base ──────────────────────────────────────────

def set_kb(
    project_id: str,
    *,
    repo_path: str = "",
    git_remote: str = "",
    vault_name: str = "",
    status: str = KB_STATUS_ACTIVE,
) -> ProjectKnowledgeBase:
    """登记 / 更新项目知识库（幂等 upsert；``created_at`` 只在首次写入时落）."""
    pid = (project_id or "").strip()
    normalized_path = _normalize_repo_path(repo_path)
    kb_status = (status or "").strip()
    if not kb_status:
        raise ProjectStoreError("知识库 status 不能为空")

    _ensure_schema()
    conn = _connect()
    try:
        pid = _require_project(conn, pid)
        conn.execute(
            "INSERT INTO project_kb "
            "(project_id, repo_path, git_remote, vault_name, status) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(project_id) DO UPDATE SET "
            "repo_path = excluded.repo_path, "
            "git_remote = excluded.git_remote, "
            "vault_name = excluded.vault_name, "
            "status = excluded.status",
            (pid, normalized_path, (git_remote or "").strip(),
             (vault_name or "").strip(), kb_status),
        )
        conn.commit()
        row = conn.execute(
            "SELECT project_id, repo_path, git_remote, vault_name, status, created_at "
            "FROM project_kb WHERE project_id = ?",
            (pid,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:  # 理论上不可能（刚 upsert 过）；宁可炸也不要返回假对象
        raise ProjectStoreError(f"知识库写入后读不回: {pid!r}")
    return ProjectKnowledgeBase(
        project_id=str(row["project_id"]),
        repo_path=str(row["repo_path"]),
        git_remote=str(row["git_remote"]),
        vault_name=str(row["vault_name"]),
        status=str(row["status"]),
        created_at=str(row["created_at"]),
    )


def get_kb(project_id: str) -> ProjectKnowledgeBase | None:
    """读项目知识库元数据；**没登记 ⇒ None**（不是空对象）."""
    pid = (project_id or "").strip()

    _ensure_schema()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT project_id, repo_path, git_remote, vault_name, status, created_at "
            "FROM project_kb WHERE project_id = ?",
            (pid,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return ProjectKnowledgeBase(
        project_id=str(row["project_id"]),
        repo_path=str(row["repo_path"]),
        git_remote=str(row["git_remote"]),
        vault_name=str(row["vault_name"]),
        status=str(row["status"]),
        created_at=str(row["created_at"]),
    )
