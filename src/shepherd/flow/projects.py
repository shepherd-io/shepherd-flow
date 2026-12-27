"""P-Core · 「项目路径（Project Paths）」数据层 · Data layer (no tools).

设计依据 · Design:
  ``设计文档「项目路径与搜索工具重构」v1.0``
  —— §4.2 P0-P5（概念 / 数据模型 / 工具侧行为 / 生命周期 / 边界）
     §十   多路径的默认路径策略（**唯一默认 primary** + 多路径在搜索侧聚合 + 路径别名）
     §十一 访问分层（路径语义由 P-Tools / S 系列消费；本模块不做任何工具层判断）

本模块只做**数据层**（**不接工具**）· Scope = 3 件事:
  1. 建 / 查 / 改项目；增 / 删路径
  2. 绑定 / 解绑 Story <-> Project
  3. 按 ``issue_id`` 查**有效** Project + **全部路径集合**（含 primary）

三条不变式**落在数据库结构上**（不靠调用方自觉）· Structural invariants:

  1. **一个 Story 最多一条有效绑定 —— 绑定就是 ``issues.project_id``**（单值列）。
     归属判定只读这一列；旧绑定表 ``legacy_story_project_bindings`` 已退役删除。
  2. **已编号 ⇒ 归属不可换** —— 触发器 ``trg_issue_project_immutable`` 在库上拒绝
     （编号前缀含项目 KEY，换项目要换号）。
  3. **一个项目至多一条 primary** —— 部分唯一索引 ``idx_pp_primary``（§十「唯一默认」）。
     单文件类工具默认走 primary，搜索类走全部路径 —— 两种口径都由 :class:`StoryProjectContext`
     的 ``primary`` / ``all_paths`` 供料。

⚠️ 边界（**不做** · Out of scope，见 §P5）:
  - 不做项目树 / 权限（不是 GitLab，不做 ACL）
  - 不做**路径硬沙箱** —— 「越界允许但标注 + 审计」的**判定与留痕在 P-Tools 层**
    （本模块只提供范围与 :meth:`StoryProjectContext.contains` 的纯词法判定）
  - 不替代任务执行目录（workspace）：那是**在哪儿干活**，Project 是**业务范围**，两者并存

落库 · Store: ``flow.db``（与 ``issues`` / ``issue_flow_bindings`` 同库）。
表结构由 ``flow/db.py::ensure_schema()`` 幂等自愈 —— flow.db 的表**不走版本化迁移**
（本仓既有先例，与 avatar_incarnations / issue_flow_bindings 同款）。

Design: docs/design/flow-engine.md（Story 实体模型 —— Project 是它的**上下文约束**）
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Optional

from .. import paths as _paths
from . import db as _flow_db
from . import claim_identity as _claim_identity
from . import claim_lease_expiry as _claim_lease_expiry
from . import task_keys as _task_keys
from . import task_lifecycle as _task_lifecycle

logger = logging.getLogger(__name__)

#: 路径角色（§十）：**唯一默认** primary，其余 secondary
ROLE_PRIMARY = "primary"
ROLE_SECONDARY = "secondary"
VALID_ROLES = (ROLE_PRIMARY, ROLE_SECONDARY)

#: 项目运行模式：solo 个人 / team 协作（docs/design/work-item-status-and-roles.md）。
#: 本层只做**值校验与落库**，不消费模式语义（完成策略执行是后续批次的事）。
OPERATING_MODE_SOLO = "solo"
OPERATING_MODE_TEAM = "team"
VALID_OPERATING_MODES = (OPERATING_MODE_SOLO, OPERATING_MODE_TEAM)
DEFAULT_OPERATING_MODE = OPERATING_MODE_SOLO

#: 项目工作区模式（041 · docs/design/glossary.md「项目与工作区」）:
#: ``integrated`` = 项目挂了工程路径（既有行为，入口必须给路径）；
#: ``none`` = **管理型项目** —— 没有工程，一条路径都没有也不违规（计划 / 文档 /
#: 讨论类项目）。语义只由**显式列**表达，**不从「有没有路径」推断**：
#: 一条 ``integrated`` 项目在路径被删光之后仍然是 integrated（它只是在等新路径）。
WORKSPACE_MODE_INTEGRATED = "integrated"
WORKSPACE_MODE_NONE = "none"
VALID_WORKSPACE_MODES = (WORKSPACE_MODE_INTEGRATED, WORKSPACE_MODE_NONE)
DEFAULT_WORKSPACE_MODE = WORKSPACE_MODE_INTEGRATED

#: post-rebase 复核策略（049 · 0.3.0 S2e1）：目标分支在验收后移动过时，合并前
#: 是否必须执行 post-rebase 验证。``required`` = 默认（fail closed：没配置就必须验证）；
#: ``off`` = 显式豁免（仍写审计 waived）。
REBASE_REVALIDATION_REQUIRED = "required"
REBASE_REVALIDATION_OFF = "off"
VALID_REBASE_REVALIDATION_MODES = (REBASE_REVALIDATION_REQUIRED, REBASE_REVALIDATION_OFF)
DEFAULT_REBASE_REVALIDATION = REBASE_REVALIDATION_REQUIRED

#: 项目 id 前缀（与 ``story-<hex8>`` 同款的短 id 风格）
_ID_PREFIX = "project-"

#: 项目 KEY：创建时**必须显式提供**，之后不可改（Issue 编号前缀）。
#: 口径：2–6 个字符，只含大写字母 A-Z 与数字 0-9。
PROJECT_KEY_RE = re.compile(r"^[A-Z0-9]{2,6}$")

#: 项目显示名（042）的长度上限（**字符**，strip 之后计数）。
#: 显示名可变、**不唯一**、**不参与查找/路由**；空串 = 没设（显示回落 ``name``）。
#: 与 ``flow/commands.py::DISPLAY_NAME_MAX`` 同一判据 —— 命令层独立写一份是既有
#: 纪律（不把数据层模块拖进写事务），**两处都必须改**。
DISPLAY_NAME_MAX = 80

#: 项目家清单文件名与 schema 版本（#26c · docs/design/project-home.md）。
#: 清单是 **DB 事实的生成物**：``schema`` 只是给读这份文件的工具一个版本锚点，
#: 没有任何「按版本迁移」的路径 —— 真源始终是 flow.db。
PROJECT_MANIFEST_NAME = "project.yaml"
PROJECT_MANIFEST_SCHEMA = 1


# ── 异常 · Errors ─────────────────────────────────────────────────────
# 调用方**尽力捕获基类** :class:`ProjectError` 即可；细化类型只为给出可读的失败原因。

class ProjectError(Exception):
    """项目路径数据层的基类异常 · Base error of the project-paths data layer."""


class ProjectNotFound(ProjectError):
    """按 id / name 找不到项目（:func:`get_project`）· Project does not exist."""


class StoryNotFound(ProjectError):
    """绑定目标 Story 不存在（``issues`` 无此行；由 FK 拒绝）· Story does not exist."""


class ProjectConflict(ProjectError):
    """命名 / 路径 / primary 冲突（唯一约束拒绝）· Structural conflict."""


class ProjectKeyInvalid(ProjectError):
    """项目 KEY 缺失或不符合 ``2–6 位大写字母/数字`` 的口径。"""


class ProjectOwnerUnknown(ProjectError):
    """建项目时 owner 不在身份账本里，或不是 active 账号。

    CLI 的 ``cli:<OS user>`` 只是审计归属，不是可认证主体；它不能当 owner。
    """


class BindingConflict(ProjectConflict):
    """Story 已有**有效**绑定 —— 一个 Story 最多绑一个项目（§九 1）· Already bound."""


# ── 数据类 · Data classes ─────────────────────────────────────────────

@dataclass
class Project:
    """一个项目 = 名字 + 一组路径（§P0）。

    🔴 **两个名字，别混**（042 · docs/design/glossary.md「项目名与稳定键」）:

    - ``name`` —— **稳定引用键**：``story(action='create', ..., project="shepherd")``
      按名引用，``idx_prj_name`` 全局唯一，**永不改**。
    - ``display_name`` —— **显示名**：可变、**不唯一**、**不参与查找/路由**；
      空串 = 没设 ⇒ 显示侧回落 ``name``（:attr:`label`）。

    改 ``name`` 的入口已关闭（命令层 / API / CLI 都没有这条路）；改 ``display_name``
    走命令层 :func:`shepherd.flow.commands.set_project_display_name`。
    """
    id: str
    name: str
    description: str = ""
    created_by: str = ""
    created_at: str = ""
    #: Issue 编号前缀（如 ``PAY``）。创建时显式提供，之后不可改。
    project_key: str = ""
    #: ``solo`` 个人 / ``team`` 协作。老行 / 非法值 ⇒ ``solo``（读侧兜底）。
    operating_mode: str = DEFAULT_OPERATING_MODE
    #: ``integrated`` 有工程路径 / ``none`` 管理型项目（无工程）。老行 / 非法值 ⇒
    #: ``integrated``（读侧兜底 = 补列之前的老行为）。
    workspace_mode: str = DEFAULT_WORKSPACE_MODE
    #: 显示名（042）。空串 = 没设 ⇒ 显示回落 ``name``（读侧兜底，老行即空串）。
    display_name: str = ""
    #: Task 编号设置（052 · 0.4.0 #246/#283）。默认 ON：``auto`` 每次建 Task 发号；
    #: ``off`` 只不发号、不建 sequence 行（仍可建 Task）。老行 / 非法值走读侧兜底。
    task_key_mode: str = _task_keys.DEFAULT_TASK_KEY_MODE
    task_key_prefix: str = _task_keys.DEFAULT_TASK_KEY_PREFIX
    task_key_padding: int = _task_keys.DEFAULT_TASK_KEY_PADDING
    #: 057 · #359：编号是否带批次段（默认 ON = 旧格式 ``T-00-001``；OFF ⇒ ``OR-483``）
    task_key_batch_segment: bool = _task_keys.DEFAULT_TASK_KEY_BATCH_SEGMENT
    task_required: bool = True
    #: 0.4.0 · #284：最后一个 Task 收口时自动把 Issue 从 ``in_progress`` 推到
    #: ``resolved``（默认 **ON**；仍只在 ``require_resolution_ready()`` 通过时触发，
    #: 被 gate 阻塞则保持 ``in_progress``）。老行 / 非法值走读侧兜底。
    auto_resolve_on_last_task: bool = _task_lifecycle.DEFAULT_AUTO_RESOLVE_ON_LAST_TASK
    #: 0.5.1 · #378：项目级 claim 身份策略 —— ``agent``（默认，旧行为）/ ``owner`` 代领。
    #: 老行 / 缺列 / 非法值读侧兜底为 ``agent``。
    claim_identity: str = "agent"
    #: 0.6.0 · #408：项目级 claim 租约过期开关 —— ``off``（默认，租约到期不作为隐式过期
    #: 依据，claim 只由显式命令释放）/ ``lazy``（保留 0.6.0 之前的懒清理行为）。老行 /
    #: 缺列 / 非法值读侧兜底为 ``off``。
    claim_lease_expiry: str = _claim_lease_expiry.DEFAULT_CLAIM_LEASE_EXPIRY

    @property
    def label(self) -> str:
        """**显示用**名字：``display_name`` 为空 ⇒ ``name``（唯一的回落口径）。"""
        return self.display_name or self.name


@dataclass
class ProjectPath:
    """项目下的一条路径（含别名与会话角色，§十）。"""
    id: int
    project_id: str
    name: str = ""
    path: str = ""
    role: str = ROLE_PRIMARY
    created_at: str = ""

    @property
    def is_primary(self) -> bool:
        return self.role == ROLE_PRIMARY


@dataclass
class StoryProjectBinding:
    """Story <-> Project 的归属**值对象**（不落表：归属就是 ``issues.project_id``）。"""
    id: int
    story_id: str
    project_id: str
    bound_by: str = ""
    reason: str = ""
    source: str = ""
    created_at: str = ""
    unbound_at: Optional[str] = None
    unbound_by: str = ""

    @property
    def is_active(self) -> bool:
        """是否**有效**绑定（``unbound_at`` 为空 = 仍生效）。"""
        return not (self.unbound_at or "").strip()


@dataclass
class StoryProjectContext:
    """按 Story 解析出的项目上下文 —— P-Tools 的**唯一供料口**。

    两种口径都从这里取（§十）:
      - ``primary``   —— 单文件类工具 / ``terminal`` workdir 的默认（唯一默认）
      - ``all_paths`` —— 搜索类工具的默认范围（多路径 ⇒ 多个子进程 + 合并）
    """
    project: Project
    paths: list
    binding: StoryProjectBinding

    @property
    def project_id(self) -> str:
        return self.project.id

    @property
    def project_name(self) -> str:
        return self.project.name

    @property
    def primary(self) -> Optional[str]:
        """默认主路径；``None`` = 该项目没有 primary（调用方**退化**到通用行为，不报错）。"""
        for p in self.paths:
            if p.is_primary:
                return p.path
        return None

    @property
    def all_paths(self) -> list:
        """全部路径（primary 在前）· All paths, primary first."""
        return [p.path for p in self.paths]

    def path_for(self, alias: str) -> Optional[str]:
        """按**别名**取路径（``flow`` / ``flute``；§十 强化建议）；查无 ⇒ ``None``。"""
        key = (alias or "").strip()
        if not key:
            return None
        for p in self.paths:
            if p.name == key:
                return p.path
        return None

    def contains(self, path: str) -> bool:
        """``path`` 是否落在项目路径集合内（**纯词法**，不碰文件系统）· In scope?

        供 P-Tools 做「越界**可见**」判定（§P2：允许但标注 + 审计，**不硬拦**）。
        ``False`` 只说明"不在集合内"，**不是**"不许访问"。
        """
        try:
            target = normalize_path(path)
        except ProjectError:
            return False
        for root in self.all_paths:
            if target == root or target.startswith(root.rstrip("/") + "/"):
                return True
        return False


# ── 路径规范化 · Path normalization ───────────────────────────────────

def normalize_path(path: str) -> str:
    """路径规范化 + **必须是绝对路径** · Lexical, absolute-only.

    - ``~`` 展开（``expanduser``）
    - ``normpath``：**纯词法**（去尾斜杠 / 折叠 ``..``），**不解析软链、不碰文件系统**
      —— 与工具侧 ``Path.resolve()`` 的结果可能不同（软链），故比较前一律先过本函数
    - 相对路径 ⇒ :class:`ProjectError`：相对路径随 cwd 变化，**不可审计**（§P1「可审计」）
    """
    raw = (path or "").strip()
    if not raw:
        raise ProjectError("路径不能为空")
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        raise ProjectError(
            f"项目路径必须是**绝对**路径（相对路径随 cwd 变化，不可审计）: {path!r}"
        )
    return os.path.normpath(expanded)


# ── 连接 · Connection ────────────────────────────────────────────────

def _connect() -> sqlite3.Connection:
    """打开 flow.db（**运行时**读 ``flow.db.DB_PATH`` ⇒ 测试 monkeypatch 即生效）."""
    conn = sqlite3.connect(_flow_db.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    # FK 真生效：Story / Project 的存在性由**库**保证（不是「先查后写」的应用层时序）
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _ensure_schema() -> None:
    """确保 flow.db（projects / project_paths 等表）就绪."""
    try:
        _flow_db.ensure_schema()
    except Exception as exc:  # noqa: BLE001 - schema 失败不静默：调用方据此报错
        logger.warning("projects: ensure_schema failed: %s", exc)


# ── 行 -> 数据类 · Row mapping ───────────────────────────────────────

def normalize_operating_mode(value: str) -> str:
    """**写入值**规范化：只接受（去首尾空白后**逐字**）``solo`` / ``team``；非法 ⇒ :class:`ProjectError`.

    大小写敏感：``"Team"`` 不是 ``team`` —— 读侧兜底会把这种值折成 ``solo``，
    写入侧若也「宽容」就会让两边对同一个值给出不同答案。
    不静默回落到 ``solo`` —— 客户端写错一个值却拿到 200，等于告诉它「已生效」。
    读侧兜底是另一件事（见 :func:`operating_mode_of`）：那里保的是**老行**能读，
    不是把新写入的错值吞掉。
    """
    mode = (value or "").strip()
    if mode not in VALID_OPERATING_MODES:
        raise ProjectError(
            f"operating_mode 只能是 {' / '.join(VALID_OPERATING_MODES)}: {value!r}"
        )
    return mode


def operating_mode_of(row: sqlite3.Row) -> str:
    """**读侧兜底**：列缺失（老库 ALTER 前）/ 空 / 非法值 ⇒ ``solo``.

    合法值原样返回。这条与新建库上的 CHECK 是同一判据的两端：库约束保新写入，
    这里保「读得出来」，中间那一格（老库无 CHECK）由 :func:`normalize_operating_mode`
    在写入时守住。
    """
    keys = row.keys()
    raw = str(row["operating_mode"] or "").strip() if "operating_mode" in keys else ""
    return raw if raw in VALID_OPERATING_MODES else DEFAULT_OPERATING_MODE


def normalize_workspace_mode(value: object) -> str:
    """**写入值**规范化：只接受（去首尾空白后**逐字**）``integrated`` / ``none``.

    非法值 ⇒ :class:`ProjectError`，**不静默回落** ``integrated``：写错一个值却拿到
    200，等于告诉调用方「已生效」。读侧兜底是另一件事（见 :func:`workspace_mode_of`）
    —— 那里保的是**老行**读得出来，不是把新写入的错值吞掉。
    """
    mode = str(value or "").strip()
    if mode not in VALID_WORKSPACE_MODES:
        raise ProjectError(
            f"workspace_mode 只能是 {' / '.join(VALID_WORKSPACE_MODES)}: {value!r}"
        )
    return mode


def workspace_mode_of(row: sqlite3.Row) -> str:
    """**读侧兜底**：列缺失（老库 ALTER 前）/ 空 / 非法值 ⇒ ``integrated``.

    等于「补列之前的世界」（老行为就是有路径才建项目），所以老行不会因为升级而
    改变语义。合法值原样返回。与 :func:`normalize_workspace_mode` 是同一判据的两端。
    """
    keys = row.keys()
    raw = str(row["workspace_mode"] or "").strip() if "workspace_mode" in keys else ""
    return raw if raw in VALID_WORKSPACE_MODES else DEFAULT_WORKSPACE_MODE


def normalize_rebase_revalidation(value: object) -> str:
    """**写入值**规范化：只接受 ``required`` / ``off``（非法 ⇒ :class:`ProjectError`）。

    与 :func:`normalize_workspace_mode` 同一纪律：写侧不静默回落默认值，
    读侧兜底另算（见 :func:`rebase_revalidation_of`）。
    """
    mode = str(value or "").strip()
    if mode not in VALID_REBASE_REVALIDATION_MODES:
        raise ProjectError(
            f"rebase_revalidation 只能是 {' / '.join(VALID_REBASE_REVALIDATION_MODES)}: {value!r}"
        )
    return mode


def rebase_revalidation_of(row: sqlite3.Row) -> str:
    """**读侧兜底**：列缺失（老库 ALTER 前）/ 空 / 非法值 ⇒ ``required``（fail closed）。"""
    keys = row.keys()
    raw = (
        str(row["rebase_revalidation"] or "").strip()
        if "rebase_revalidation" in keys
        else ""
    )
    return raw if raw in VALID_REBASE_REVALIDATION_MODES else DEFAULT_REBASE_REVALIDATION


def display_name_of(row: sqlite3.Row) -> str:
    """**读侧兜底**：列缺失（老库 ALTER 前）⇒ 空串（= 没设显示名，显示回落 ``name``）。

    为什么不像 ``operating_mode`` 那样兜一个默认值：显示名的「未设置」本身就是
    **合法状态**（回落 ``name``），没有第二个合理取值。这里只保证「读得出来」，
    不把老行的显示名凭空写成一个和 ``name`` 一样的值 —— 那会让「从没设过」
    与「显式设成和 name 一样」在库里长得一样，无法区分。

    形状（长度 / strip）由写侧（命令层 :func:`shepherd.flow.commands.
    set_project_display_name`）把关；读侧**不改写**存量值，只在缺列时给空串。
    """
    keys = row.keys()
    return str(row["display_name"] or "") if "display_name" in keys else ""


def normalize_project_key(value: object) -> str:
    """校验并归一项目 KEY。

    KEY 是 Issue 编号前缀，**创建时必须显式提供**，之后由数据库触发器锁定：
    2–6 个字符，只允许大写字母 ``A-Z`` 与数字 ``0-9``。
    空值/非法值一律报 :class:`ProjectKeyInvalid`，不静默生成 ``PRJ``。
    """
    raw = str(value or "").strip()
    if not raw:
        raise ProjectKeyInvalid(
            "project_key 必填：项目 KEY 是 Issue 编号前缀，创建时必须显式提供"
            "（2–6 位大写字母或数字，如 PAY / GAME01）"
        )
    if not PROJECT_KEY_RE.fullmatch(raw):
        raise ProjectKeyInvalid(
            f"project_key 不合法: {raw!r}；只能是 2–6 位大写字母或数字"
            "（如 PAY / GAME01）"
        )
    return raw


def _row_to_project(row: sqlite3.Row) -> Project:
    keys = row.keys()
    return Project(
        id=row["id"], name=row["name"], description=row["description"],
        created_by=row["created_by"], created_at=row["created_at"],
        project_key=str(row["project_key"] or "") if "project_key" in keys else "",
        operating_mode=operating_mode_of(row),
        workspace_mode=workspace_mode_of(row),
        display_name=display_name_of(row),
        task_key_mode=_task_keys.task_key_mode_of(row),
        task_key_prefix=_task_keys.task_key_prefix_of(row),
        task_key_padding=_task_keys.task_key_padding_of(
            row, batch_segment=_task_keys.task_key_batch_segment_of(row)
        ),
        task_key_batch_segment=_task_keys.task_key_batch_segment_of(row),
        task_required=_task_keys.task_required_of(row),
        auto_resolve_on_last_task=_task_lifecycle.auto_resolve_on_last_task_of(row),
        claim_identity=_claim_identity.claim_identity_of(row),
        claim_lease_expiry=_claim_lease_expiry.claim_lease_expiry_of(row),
    )


def _row_to_path(row: sqlite3.Row) -> ProjectPath:
    return ProjectPath(
        id=row["id"], project_id=row["project_id"], name=row["name"],
        path=row["path"], role=row["role"], created_at=row["created_at"],
    )


def _fetch_path(path_id: int) -> ProjectPath:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM project_paths WHERE id = ?", (path_id,)).fetchone()
    finally:
        conn.close()
    if row is None:  # pragma: no cover - 刚插入必在（并发删除走这里）
        raise ProjectNotFound(f"路径不存在: id={path_id}")
    return _row_to_path(row)


# ── 项目 · Projects ─────────────────────────────────────────────────

def _resolve_create_member(
    identifier: str, conn: sqlite3.Connection, *, field: str, error_cls
) -> str:
    """建项目时 owner/agent 成员标识 → canonical UID（#149，走 #141 resolver）。

    解析失败 ⇒ 指定错误类型（``owner`` 用 ProjectOwnerUnknown，``agent`` 用
    ProjectError），不静默写 legacy。
    """
    from . import subjects as _subjects

    raw = str(identifier or "").strip()
    if not raw:
        return ""
    try:
        resolution = _subjects.resolve_member_identity(raw, conn=conn)
    except Exception as exc:  # noqa: BLE001 - 解析异常不降级
        raise error_cls(f"{field} 身份解析失败: {raw}") from exc
    if not resolution.ok:
        raise error_cls(
            f"{field} 无法解析成成员身份: {raw}（{resolution.code}）"
        )
    return resolution.uid


def _require_active_account(
    uid: str, conn: sqlite3.Connection | None = None
) -> None:
    """owner 必须在身份账本里且是 active 账号；否则建项目回滚."""
    from .subjects import resolve_account

    try:
        account = resolve_account(uid, conn=conn)
    except Exception as exc:  # noqa: BLE001 - 账本读不动按 fail closed
        raise ProjectOwnerUnknown(f"owner 身份账本不可读: {uid}") from exc
    if account is None or not account.status_known or not account.active:
        raise ProjectOwnerUnknown(
            f"owner 不在身份账本里或不是 active 账号: {uid}"
            "（CLI 的 cli:<OS user> 不是可认证主体，请用 --owner 指定人类 uid）"
        )


def create_project(
    name: str,
    description: str = "",
    created_by: str = "",
    operating_mode: str = DEFAULT_OPERATING_MODE,
    project_key: str = "",
    agent_uid: str = "",
    workspace_mode: str = DEFAULT_WORKSPACE_MODE,
    owner_uid: str = "",
    require_owner: bool = False,
    task_key_mode: str = _task_keys.DEFAULT_TASK_KEY_MODE,
    task_key_prefix: str = _task_keys.DEFAULT_TASK_KEY_PREFIX,
    task_key_padding: int = _task_keys.DEFAULT_TASK_KEY_PADDING,
    task_key_batch_segment: bool = _task_keys.DEFAULT_TASK_KEY_BATCH_SEGMENT,
    task_required: bool = True,
    auto_resolve_on_last_task: bool = _task_lifecycle.DEFAULT_AUTO_RESOLVE_ON_LAST_TASK,
) -> Project:
    """建项目 · Create a project.

    ``name`` 是**调用方按名引用的键**（``story(action='create', ..., project="shepherd")``，§P3）
    ⇒ 全局唯一（``idx_prj_name``）；重复报 :class:`ProjectConflict`。

    ``created_by`` 记**归属**（谁建的），与 issues 的创建归属同一意图（可审计）。
    API 路径的 ``created_by`` 是已认证 uid，仍默认落成 owner；CLI 路径必须显式给
    ``owner_uid``（一个身份账本里的 active 账号），``cli:<OS user>`` 只作审计归属，
    不再被升级成 owner。

    ``agent_uid`` = 代替人建项目的 AI（大多数情况是 AI 建）。给了就同时落成
    ``maintainer``：项目一出生就是「一个人 + 一个 AI」。人类仍是 owner
    （管成员 / 归档 / 项目设置），AI 拿到派发级权限。

    ``owner_uid`` = 显式 owner。给了就先校验账本，再写入成员；校验失败抛
    :class:`ProjectOwnerUnknown`，整个建项目事务回滚。

    ``require_owner`` = 调用方要求必须显式给 owner（CLI 用）。为 True 而
    ``owner_uid`` 为空 ⇒ 直接拒绝，不再回落到 ``created_by``。

    ``operating_mode`` = ``solo``（默认，个人模式）/ ``team``（协作模式）；
    非法值报 :class:`ProjectError`（**不**静默回落 solo）。

    ``project_key`` **必填**：Issue 编号前缀，2–6 位大写字母/数字；创建后由触发器
    锁定，不能再改。缺失/非法 ⇒ :class:`ProjectKeyInvalid`，**不**自动生成 ``PRJ``。

    ``workspace_mode`` = ``integrated``（默认，项目有工程路径）/ ``none``（管理型
    项目，没有工程）。非法值报 :class:`ProjectError`（**不**静默回落）。

    🔴 本函数**不接收路径**（路径由调用方在创建后 :func:`add_path` 挂上），所以
    「``none`` 不给路径 / ``integrated`` 必须给路径」的入口约束由调用方（CLI /
    ``project_create`` 工具）在**申请之前**校验；本层只保证写进库里的 mode 合法。
    ``none`` 项目之后第一次 :func:`add_path` 会把 mode 翻成 ``integrated``。
    """
    clean = (name or "").strip()
    if not clean:
        raise ProjectError("项目名不能为空（调用方按名引用，如 project='shepherd'）")
    key = normalize_project_key(project_key)
    mode = normalize_operating_mode(operating_mode)
    workspace = normalize_workspace_mode(workspace_mode)
    # 052 · Task 编号设置（默认 ON）：值域由 task_keys 统一校验（不静默回落默认值）
    try:
        key_mode = _task_keys.normalize_task_key_mode(task_key_mode)
        key_prefix = _task_keys.normalize_task_key_prefix(task_key_prefix)
        key_batch_segment = _task_keys.normalize_task_key_batch_segment(
            task_key_batch_segment
        )
        key_padding = _task_keys.normalize_task_key_padding(
            task_key_padding, batch_segment=key_batch_segment
        )
        key_required = _task_keys.normalize_task_required(task_required)
        auto_resolve = _task_lifecycle.normalize_auto_resolve_on_last_task(
            auto_resolve_on_last_task
        )
    except _task_keys.TaskKeyError as exc:
        raise ProjectError(str(exc)) from exc
    except _task_lifecycle.TaskLifecycleError as exc:
        raise ProjectError(str(exc)) from exc
    creator = (created_by or "").strip()
    agent = (agent_uid or "").strip()
    owner = (owner_uid or "").strip()
    if require_owner and not owner:
        raise ProjectOwnerUnknown(
            "CLI 建项目必须显式给 --owner <uid>；cli:<OS user> 不是可认证主体"
        )
    if not owner and creator.startswith("cli:"):
        raise ProjectOwnerUnknown(
            "CLI 建项目不能把 cli:<OS user> 当 owner；请给 --owner <uid>"
        )
    _ensure_schema()
    pid = _ID_PREFIX + uuid.uuid4().hex[:8]
    conn = _connect()
    try:
        # #149：owner / 代建 AI 都是 project_members 的 subject ⇒ 写入前归一到
        # canonical UID（profile ID / human:<external_id> 绑定 / 别名 / uid）。
        if owner:
            owner = _resolve_create_member(
                owner, conn, field="owner_uid", error_cls=ProjectOwnerUnknown
            )
            _require_active_account(owner, conn=conn)
        agent = _resolve_create_member(
            agent, conn, field="agent_uid", error_cls=ProjectError
        )
        if not owner and creator:
            # created_by 回落 owner：同一条写边界解析 —— 未绑定 human 一律拒绝
            # （不落 legacy 原形；存量 legacy UID 由 owner repair 处置）
            owner = _resolve_create_member(
                creator, conn, field="created_by", error_cls=ProjectOwnerUnknown
            )
        conn.execute(
            "INSERT INTO projects"
            " (id, name, description, created_by, project_key, operating_mode, workspace_mode,"
            "  task_key_mode, task_key_prefix, task_key_padding, task_key_batch_segment,"
            "  task_required, auto_resolve_on_last_task)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                pid,
                clean,
                (description or "").strip(),
                creator,
                key,
                mode,
                workspace,
                key_mode,
                key_prefix,
                key_padding,
                1 if key_batch_segment else 0,
                1 if key_required else 0,
                1 if auto_resolve else 0,
            ),
        )
        effective_owner = owner
        if effective_owner:
            # 同一事务：项目与首个 owner 一起成立（此后再加人必须走 grant）
            from . import authz as _authz

            members = [(effective_owner, "owner")]
            if agent and agent != effective_owner:
                members.append((agent, "maintainer"))
            _authz.bootstrap_members(
                pid, members, granted_by=creator or effective_owner, conn=conn
            )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        message = str(exc)
        if "project_key" in message:
            raise ProjectConflict(f"项目 KEY 已存在: {key}") from exc
        raise ProjectConflict(f"项目名已存在: {clean}") from exc
    except Exception:
        conn.rollback()  # 成员写不进去 ⇒ 项目也别留下（不会出现无人能管的孤儿项目）
        raise
    finally:
        conn.close()
    # 创建事件（审计口径：**mode 是创建时的事实**，不是事后按路径反推出来的）
    logger.info(
        "project.created id=%s name=%s key=%s operating_mode=%s workspace_mode=%s by=%s owner=%s",
        pid, clean, key, mode, workspace, creator or "-", owner or creator or "-",
    )
    return get_project(pid)


#: 项目引用解析结果 · How a project reference resolved (see :func:`resolve_project_ref`).
PROJECT_REF_ID = "id"
PROJECT_REF_PROJECT_KEY = "project_key"
PROJECT_REF_NAME = "name"
PROJECT_REF_AMBIGUOUS = "ambiguous"
PROJECT_REF_NOT_FOUND = "not_found"


@dataclass(frozen=True)
class ProjectRefResolution:
    """一次「项目引用」解析的结果 · Resolution of one project reference.

    - ``project is not None`` ⇒ 唯一命中；``outcome`` 说明命中形态（``id`` / ``project_key`` /
      ``name``）；
    - ``outcome == "ambiguous"`` ⇒ 同时命中多个不同项目，``candidates`` 给出全部候选 ——
      **绝不**替调用方挑一个；
    - ``outcome == "not_found"`` ⇒ 三种形态都没命中（``project`` is None）。
    """

    project: Optional[Project]
    outcome: str
    candidates: tuple[Project, ...] = ()


def _row_to_project_safe(row: sqlite3.Row) -> Project:
    """把一行 ``projects`` 映射成 :class:`Project`；缺基础列的最小 / 老表按默认值兜底.

    只读路径（``gate.resolve_project_id`` / API 短路径）会拿到「只有 id、name」的
    老式 / 合成表 —— 那里只需要 id / name，不该因为缺 ``description`` 等列而查不到。
    """
    keys = set(row.keys())
    if {"description", "created_by", "created_at"} <= keys:
        return _row_to_project(row)
    return Project(
        id=str(row["id"] or ""),
        name=str(row["name"] or ""),
        project_key=str(row["project_key"] or "") if "project_key" in keys else "",
    )


def resolve_project_ref(
    ref: str, *, conn: Optional[sqlite3.Connection] = None
) -> ProjectRefResolution:
    """把项目引用（内部 id / ``project_key`` / ``name``）解析成**唯一**项目.

    全仓**唯一**的项目引用解析点（``get_project_opt`` / knowledge 工具 / gate /
    API 短路径都走这里）：三种形态**同时**比对，不按优先级偷偷挑一个 ——

    1. 命中恰好一个项目 ⇒ ``project`` 非空，``outcome`` 为命中形态（同一项目被两种
       形态同时命中按项目 id 去重，不算歧义）；
    2. 命中多个**不同**项目（例：A 的 ``project_key`` 与 B 的 ``name`` 同串，或脏数据
       重名）⇒ ``outcome="ambiguous"`` + ``candidates``，**fail closed**，不挑第一条；
    3. 三种形态都没命中（含空串）⇒ ``outcome="not_found"``。

    ``project_key`` 按大写比对（KEY 只能是大写字母 / 数字；人手输 ``xl`` 也应命中
    ``XL``）。``conn`` 由调用方给时**不** ``ensure_schema``（只读路径不该建库；表不存在
    ⇒ 当作 ``not_found``）；没给 ⇒ 照常确保 schema 并自开自关连接。
    """
    raw = (ref or "").strip()
    if not raw:
        return ProjectRefResolution(None, PROJECT_REF_NOT_FOUND)
    own = conn is None
    if own:
        _ensure_schema()
        conn = _connect()
    try:
        try:
            cols = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(projects)").fetchall()
            }
            if not cols:
                return ProjectRefResolution(None, PROJECT_REF_NOT_FOUND)
            if "project_key" in cols:
                rows = conn.execute(
                    "SELECT * FROM projects WHERE id = ? OR name = ? OR project_key = ?",
                    (raw, raw, raw.upper()),
                ).fetchall()
            else:
                # 老库（没有 project_key 列）：只能按 id / name 解析，不报错
                rows = conn.execute(
                    "SELECT * FROM projects WHERE id = ? OR name = ?", (raw, raw)
                ).fetchall()
        except sqlite3.Error:
            # 只读调用方给的旧库 / 没有 projects 表 ⇒ 当作没命中（不替它建表）
            return ProjectRefResolution(None, PROJECT_REF_NOT_FOUND)
    finally:
        if own:
            conn.close()
    by_id: dict[str, Project] = {}
    for row in rows:
        project = _row_to_project_safe(row)
        by_id.setdefault(project.id, project)
    if not by_id:
        return ProjectRefResolution(None, PROJECT_REF_NOT_FOUND)
    if len(by_id) > 1:
        return ProjectRefResolution(
            None, PROJECT_REF_AMBIGUOUS, tuple(by_id.values())
        )
    project = next(iter(by_id.values()))
    if project.id == raw:
        outcome = PROJECT_REF_ID
    elif project.project_key and project.project_key == raw.upper():
        outcome = PROJECT_REF_PROJECT_KEY
    else:
        outcome = PROJECT_REF_NAME
    return ProjectRefResolution(project, outcome)


def get_project_opt(ref: str) -> Optional[Project]:
    """按 **id / project_key / name** 查项目；查无或歧义 ⇒ ``None``（正向对照：不报错）.

    解析统一走 :func:`resolve_project_ref`（全仓唯一解析点）；歧义时 fail closed 返回
    ``None`` —— 需要区分「不存在 / 歧义」的调用方请直接用 :func:`resolve_project_ref`。
    """
    return resolve_project_ref(ref).project


def get_project(ref: str) -> Project:
    """同 :func:`get_project_opt`，查无 ⇒ :class:`ProjectNotFound`."""
    project = get_project_opt(ref)
    if project is None:
        raise ProjectNotFound(f"项目不存在: {ref!r}")
    return project


def list_projects() -> list:
    """全部项目（按创建顺序）· All projects in creation order."""
    _ensure_schema()
    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM projects ORDER BY created_at, rowid").fetchall()
    finally:
        conn.close()
    return [_row_to_project(r) for r in rows]


def update_project(
    ref: str,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    operating_mode: str | None = None,
    task_key_mode: str | None = None,
    task_key_prefix: str | None = None,
    task_key_padding: int | None = None,
    task_key_batch_segment: bool | None = None,
    task_required: bool | None = None,
    auto_resolve_on_last_task: bool | None = None,
) -> Project:
    """改项目（改名 / 改描述 / 改运行模式）· Update a project. 未给出的字段**不动**.

    ``operating_mode`` 只接受 ``solo`` / ``team``（非法 ⇒ :class:`ProjectError`）。

    🔴 **本函数不是 ``name`` 的对外入口**（042）：``name`` 是稳定引用键，命令层
    （``flow.commands``）/ API / CLI 都**不得**经由它改 ``name`` —— 唯一的人用改名
    入口是 ``shepherd project rename --display-name``（改的是 ``display_name``）。
    保留 ``name=`` 形参只为兼容框架内部与历史调用方（数据层不替调用方判意图），
    新代码不要用它改名。

    ``display_name`` **不在**本函数里改：它只有一条写路径（命令层
    :func:`shepherd.flow.commands.set_project_display_name`），那里才有鉴权、
    幂等与 ``project.display_name_changed`` 审计事件。两条写路径会让「谁改的、
    什么时候改的」出现两个口径。
    """
    project = get_project(ref)
    sets, params = [], []
    if name is not None:
        clean = (name or "").strip()
        if not clean:
            raise ProjectError("项目名不能为空")
        sets.append("name = ?")
        params.append(clean)
    if description is not None:
        sets.append("description = ?")
        params.append((description or "").strip())
    if operating_mode is not None:
        sets.append("operating_mode = ?")
        params.append(normalize_operating_mode(operating_mode))
    try:
        if task_key_mode is not None:
            sets.append("task_key_mode = ?")
            params.append(_task_keys.normalize_task_key_mode(task_key_mode))
        if task_key_prefix is not None:
            sets.append("task_key_prefix = ?")
            params.append(_task_keys.normalize_task_key_prefix(task_key_prefix))
        effective_batch_segment = (
            _task_keys.normalize_task_key_batch_segment(task_key_batch_segment)
            if task_key_batch_segment is not None
            else project.task_key_batch_segment
        )
        effective_padding = (
            task_key_padding
            if task_key_padding is not None
            else project.task_key_padding
        )
        _task_keys.validate_task_key_format_combo(
            effective_batch_segment, effective_padding
        )
        if task_key_batch_segment is not None:
            sets.append("task_key_batch_segment = ?")
            params.append(1 if effective_batch_segment else 0)
        if task_key_padding is not None:
            sets.append("task_key_padding = ?")
            params.append(
                _task_keys.normalize_task_key_padding(
                    task_key_padding, batch_segment=effective_batch_segment
                )
            )
        if task_required is not None:
            sets.append("task_required = ?")
            params.append(1 if _task_keys.normalize_task_required(task_required) else 0)
        if auto_resolve_on_last_task is not None:
            sets.append("auto_resolve_on_last_task = ?")
            params.append(
                1
                if _task_lifecycle.normalize_auto_resolve_on_last_task(auto_resolve_on_last_task)
                else 0
            )
    except _task_keys.TaskKeyError as exc:
        raise ProjectError(str(exc)) from exc
    except _task_lifecycle.TaskLifecycleError as exc:
        raise ProjectError(str(exc)) from exc
    if not sets:
        return project
    conn = _connect()
    try:
        conn.execute(
            f"UPDATE projects SET {', '.join(sets)} WHERE id = ?", (*params, project.id)
        )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        raise ProjectConflict(f"项目名已存在: {name}") from exc
    finally:
        conn.close()
    return get_project(project.id)


# ── 项目家 · Project home ───────────────────────────────────────────
# 一个项目一处元数据目录：``$SHEPHERD_HOME/projects/<id>/project.yaml``
# （#26c · docs/design/project-home.md）。
#
# 三条纪律（顺序即优先级）：
#   1. **惰性** —— ``create_project`` 不碰文件系统；「首次使用」= 第一次挂路径
#      （:func:`add_path`）或第一次建 issue（``flow/commands.create_issue``）才落盘。
#   2. **DB 是唯一真源** —— 清单是**生成物**，不反向读回数据库、不做迁移；
#      内容与当前事实不一致就整体重写，一致就一个字节都不写。
#   3. **失败不反噬业务** —— 建目录 / 写文件失败只 ``logger.warning``：项目、路径、
#      issue 都已经在库里生效；下次访问自动重试（幂等）。

def _valid_project_home_id(project_id: object) -> str:
    """能安全拼进路径的 project_id；空 / 含分隔符 / ``.`` / ``..`` ⇒ 空串。

    **不**做「非法就清洗成合法」的静默修补：拼出一个别的目录比不落盘危险得多
    （``../`` 会把项目家写到 ``projects/`` 之外）。
    """
    raw = str(project_id or "").strip()
    if not raw:
        return ""
    if raw in (".", ".."):
        return ""
    if "/" in raw or "\\" in raw or os.sep in raw or (os.altsep and os.altsep in raw):
        return ""
    return raw


def get_project_home(project_id: str) -> str:
    """``$SHEPHERD_HOME/projects/<id>`` —— **只给路径，不建**（返回空串 = id 非法）.

    目录根经 :func:`shepherd.paths.get_projects_dir` 解析（改 ``SHEPHERD_HOME``
    就整组跟着走），调用方不得自己拼。
    """
    pid = _valid_project_home_id(project_id)
    if not pid:
        logger.warning("projects: 非法 project_id，拒绝解析项目家: %r", project_id)
        return ""
    return os.path.join(_paths.get_projects_dir(), pid)


def get_project_manifest_path(project_id: str) -> str:
    """``projects/<id>/project.yaml`` —— **只给路径，不建**（id 非法 ⇒ 空串）."""
    home = get_project_home(project_id)
    return os.path.join(home, PROJECT_MANIFEST_NAME) if home else ""


def project_manifest(project: Project) -> dict:
    """清单内容（**字段固定**）：DB 事实的只读投影。

    ``name`` 是不可变引用键、``display_name`` 是显示名 —— 两个都带上，
    因为读这份文件的工具（编辑器 / 外部脚本）需要「按哪个名字引用」与
    「给人看哪个名字」两件事。这里**不**做 ``display_name`` 回落 ``name``：
    空串就是空串，回落口径只有 :attr:`Project.label` 一处。
    """
    return {
        "schema": PROJECT_MANIFEST_SCHEMA,
        "id": project.id,
        "name": project.name,
        "display_name": project.display_name,
        "workspace_mode": project.workspace_mode,
        "created_at": project.created_at,
    }


#: 清单抬头（注释行，不影响 YAML 解析）：一句话说清「别在这儿改」。
_MANIFEST_HEADER = (
    "# 项目清单 · 由 flow.db 生成，真源是数据库；改这里不会回流，下次访问会被覆盖\n"
)


def _render_manifest(data: dict) -> str:
    """把事实投影渲染成 YAML 文本（**确定性**：同样的事实逐字相同）。"""
    import yaml  # 延迟导入：数据层绝大多数路径用不到 YAML

    return _MANIFEST_HEADER + yaml.safe_dump(
        data, allow_unicode=True, sort_keys=False, default_flow_style=False
    )


def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except FileNotFoundError:
        return ""
    except OSError as exc:  # 权限 / 是目录：当作「读不出来」，下面按需重写
        logger.warning("projects: 读项目清单失败 path=%s err=%s", path, exc)
        return ""


def _write_manifest_atomic(path: str, text: str) -> bool:
    """tmp + ``os.replace`` 原子落盘；内容已一致 ⇒ 不写（返回 False）.

    tmp 名带 pid + 随机后缀：两个进程同时 ensure 时各写各的临时文件，
    唯一可见的目标文件永远是一次完整的 replace（不会有半截文件）。
    """
    if _read_text(path) == text:
        return False
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        return True
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:  # pragma: no cover - 清理失败不该盖住真实错误
                pass


def ensure_project_home(project_id: str) -> str:
    """幂等：建 ``projects/<id>/`` + 写 ``project.yaml``，返回目录；**失败不抛**.

    规则（见 docs/design/project-home.md）：

    - 只建 ``projects/<id>/``，**不建** ``knowledge/``（那是
      ``knowledge/scaffold.py`` 的职责）、**不建**任何 workspace 子目录。
    - 清单只由 DB 事实生成；已有文件内容不一致 ⇒ 原子重写，一致 ⇒ 不写。
    - 目录/文件操作失败（权限 / 磁盘 / 竞态）⇒ 只 ``logger.warning``：
      库里的项目、路径、issue **都照旧生效**，下次访问自动重试。
    - ``project_id`` 为空 / 非法 ⇒ 返回空串（**不拼路径**）；项目不存在同样返回空串。
    """
    try:
        home = get_project_home(project_id)
        if not home:
            return ""
        project = get_project_opt(project_id)
        if project is None:
            logger.warning("projects: 项目不存在，跳过项目家落盘: %r", project_id)
            return ""
        os.makedirs(home, exist_ok=True)
        try:
            _write_manifest_atomic(
                os.path.join(home, PROJECT_MANIFEST_NAME),
                _render_manifest(project_manifest(project)),
            )
        except Exception as exc:  # noqa: BLE001 - 落盘失败不反噬业务（下面还有重试）
            logger.warning(
                "projects: project.yaml 写入失败 id=%s err=%s（下次访问重试）",
                project.id, exc,
            )
        return home
    except Exception as exc:  # noqa: BLE001 - 见 docstring「失败不抛」
        logger.warning("projects: 项目家落盘失败 id=%r err=%s", project_id, exc)
        return ""


def sync_project_home(project_id: str) -> str:
    """**项目家已存在**时把清单刷新成当前 DB 事实；不存在 ⇒ 什么都不做（保持惰性）.

    用于 ``set_project_display_name``：改名要跟着改已落盘的清单，但**不能**因为一次
    改名就把一个从没用过的项目目录造出来 —— 那会把「惰性」变成「改个名就落盘」。
    """
    try:
        home = get_project_home(project_id)
        if not home or not os.path.isdir(home):
            return ""
        return ensure_project_home(project_id)
    except Exception as exc:  # noqa: BLE001 - 同 :func:`ensure_project_home`
        logger.warning("projects: 项目清单同步失败 id=%r err=%s", project_id, exc)
        return ""


# ── 路径 · Project paths ────────────────────────────────────────────

def _paths_of(project_id: str) -> list:
    """项目全部路径（primary 在前，其余按创建顺序）· Paths, primary first."""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM project_paths WHERE project_id = ? "
            "ORDER BY CASE role WHEN 'primary' THEN 0 ELSE 1 END, id",
            (project_id,),
        ).fetchall()
    finally:
        conn.close()
    return [_row_to_path(r) for r in rows]


def list_paths(ref: str) -> list:
    """项目全部路径（**primary 在前**）· All paths of a project."""
    return _paths_of(get_project(ref).id)


def add_path(ref: str, path: str, *, name: str = "", role: str = ROLE_PRIMARY) -> ProjectPath:
    """增路径 · Add a path（**首次添加默认 primary**，§十「唯一默认」）.

    - ``path`` 一律规范化为**绝对**路径（:func:`normalize_path`）
    - ``name`` = 路径**别名**（``flow`` / ``flute``），同项目内唯一；空别名可多条
    - ``role`` = ``primary`` / ``secondary``；一个项目至多一条 primary ⇒ 已有则
      :class:`ProjectConflict`（**不静默降级别人**：让调用方显式表达意图）

    🔴 ``workspace_mode='none'``（管理型项目）的**第一次**挂路径是**同一个事务**里
    的两件事：插入这条路径（primary）+ 把项目翻成 ``integrated``。所以:
      - 显式要 ``secondary`` ⇒ :class:`ProjectError`（还没有 primary，先有 primary
        才能加 secondary —— 不要靠"自动挑一条当 primary"猜意图）；
      - 任何一步失败 ⇒ **整体回滚**，绝不留下「mode=integrated 但一条路径都没有」
        的半状态（那正是「按路径猜 mode」会制造出来的脏数据）。
    """
    project = get_project(ref)
    clean_role = (role or ROLE_PRIMARY).strip()
    if clean_role not in VALID_ROLES:
        raise ProjectError(f"role 只能是 {' / '.join(VALID_ROLES)}: {role!r}")
    target = normalize_path(path)
    alias = (name or "").strip()
    promotes = project.workspace_mode == WORKSPACE_MODE_NONE
    if promotes and clean_role != ROLE_PRIMARY:
        raise ProjectError(
            f"项目 {project.name} 是管理型项目（workspace_mode=none，还没有工作区）"
            f"；第一条路径必须是 primary（先有 primary 才能加 secondary）"
            f" —— 不静默把它降级成 primary · first path of a workspace-less project"
            f" must be primary"
        )
    conn = _connect()
    try:
        cur = conn.execute(
            "INSERT INTO project_paths (project_id, name, path, role) VALUES (?, ?, ?, ?)",
            (project.id, alias, target, clean_role),
        )
        if promotes:
            # 同一事务：路径挂上了，项目才「有工作区」（失败一起回滚，不留半状态）
            conn.execute(
                "UPDATE projects SET workspace_mode = ? WHERE id = ? AND workspace_mode = ?",
                (WORKSPACE_MODE_INTEGRATED, project.id, WORKSPACE_MODE_NONE),
            )
            logger.info(
                "project.workspace_mode_changed id=%s from=none to=integrated path=%s",
                project.id, target,
            )
        conn.commit()
        path_id = int(cur.lastrowid or 0)
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise ProjectConflict(_explain_path_conflict(str(exc), project, target, alias)) from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if not path_id:  # pragma: no cover - INSERT 成功必有 rowid
        raise ProjectError(f"路径写入未返回 rowid: {target}")
    # 首次使用（第一次挂路径）⇒ 惰性落项目家。文件 IO **不进事务**：路径已经提交，
    # 落盘失败只 warning（下次 add_path / create_issue 自动重试），不影响这次写入。
    ensure_project_home(project.id)
    return _fetch_path(path_id)


def _explain_path_conflict(msg: str, project: Project, path: str, alias: str) -> str:
    """把库约束的原文翻成可读原因（判据**始终在库上**，这里只负责措辞）."""
    if "project_paths.path" in msg:
        return f"项目 {project.name} 已有该路径: {path}"
    if "project_paths.name" in msg:
        return f"项目 {project.name} 已有别名 {alias!r}（别名必须唯一）"
    if "project_paths.project_id" in msg:
        return f"项目 {project.name} 已有 primary 路径（primary 唯一，§十）；第二条请用 secondary"
    if "CHECK" in msg:
        return f"role 只能是 {' / '.join(VALID_ROLES)}"
    return f"路径写入冲突: {msg}"


def remove_path(ref: str, *, path: Optional[str] = None, name: Optional[str] = None) -> bool:
    """删路径（按 ``path`` 或 ``name``，二选一）· Remove a path.

    返回是否**真的删了一行**（查无 ⇒ ``False``，不报错）。
    删 primary 是允许的 —— 项目可以只剩 secondary；此时 ``primary`` 为 ``None``，
    调用方**退化**到通用行为（与"无 Project"同一分支）。
    """
    project = get_project(ref)
    target = normalize_path(path) if path else ""
    alias = (name or "").strip()
    if not target and not alias:
        raise ProjectError("remove_path 需要 path 或 name（二选一）")
    conn = _connect()
    try:
        if target:
            cur = conn.execute(
                "DELETE FROM project_paths WHERE project_id = ? AND path = ?",
                (project.id, target),
            )
        else:
            cur = conn.execute(
                "DELETE FROM project_paths WHERE project_id = ? AND name = ? AND name != ''",
                (project.id, alias),
            )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def primary_path(ref: str) -> Optional[str]:
    """项目主路径（**唯一默认**，§十）；无 primary ⇒ ``None``."""
    project = get_project(ref)
    for p in _paths_of(project.id):
        if p.is_primary:
            return p.path
    return None


# ── 绑定 · Story <-> Project bindings ────────────────────────────────

def bind_story(
    story_id: str,
    ref: str,
    *,
    bound_by: str = "",
    reason: str = "",
    source: str = "",
) -> StoryProjectBinding:
    """把 Issue 归到项目下 · Assign project.

    🔴 ``issues.project_id`` 是唯一真相（旧绑定表 ``legacy_story_project_bindings`` 已退役）。
    - 未归属 ⇒ 写入 + 分配项目级编号（同一事务，失败一起回滚）
    - 已属同一项目 ⇒ 幂等（只补编号，若还没有）
    - 已属其它项目 ⇒ :class:`BindingConflict`：编号前缀含项目 KEY，**不支持跨项目移动**
    """
    sid = (story_id or "").strip()
    if not sid:
        raise ProjectError("story_id 不能为空")
    project = get_project(ref)
    _ensure_schema()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT project_id, issue_key FROM issues WHERE id = ?", (sid,)
        ).fetchone()
        if row is None:
            raise StoryNotFound(f"Story 不存在: {sid!r}（project={project.name}）")
        current = str(row["project_id"] or "").strip()
        if current and current != project.id:
            raise BindingConflict(
                f"Issue {sid} 已属于项目 {current}；编号含项目前缀，暂不支持跨项目移动"
            )
        if not current:
            cur = conn.execute(
                "UPDATE issues SET project_id = ? WHERE id = ? AND project_id = ''",
                (project.id, sid),
            )
            if cur.rowcount == 0:  # 并发下被别人先绑了：重读后再判
                latest = conn.execute(
                    "SELECT project_id FROM issues WHERE id = ?", (sid,)
                ).fetchone()
                latest_pid = str(latest["project_id"] or "").strip() if latest else ""
                if latest_pid != project.id:
                    raise BindingConflict(f"Issue {sid} 的项目归属已被并发改写: {latest_pid!r}")
        from . import issues as issue_store

        issue_store.assign_issue_key(conn, sid, project.id)
        conn.commit()
    finally:
        conn.close()
    return StoryProjectBinding(
        id=0,
        story_id=sid,
        project_id=project.id,
        bound_by=(bound_by or "").strip(),
        reason=(reason or "").strip(),
        source=(source or "").strip(),
        created_at="",
        unbound_at=None,
        unbound_by="",
    )


def unbind_story(story_id: str, *, unbound_by: str = "") -> bool:
    """清空**尚未编号**的 Issue 的项目归属 · Clear project (legacy only).

    已分配编号 ⇒ :class:`ProjectConflict`：编号前缀含项目 KEY，解绑会让编号失去意义。
    返回是否真的清了一条（本来就没有项目 ⇒ ``False``，幂等）。
    """
    sid = (story_id or "").strip()
    if not sid:
        raise ProjectError("story_id 不能为空")
    _ensure_schema()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT project_id, issue_key FROM issues WHERE id = ?", (sid,)
        ).fetchone()
        if row is None:
            return False
        if not str(row["project_id"] or "").strip():
            return False
        if str(row["issue_key"] or "").strip():
            raise ProjectConflict(
                f"Issue {sid} 已分配编号 {row['issue_key']}，不能解绑项目"
                "（编号前缀含项目 KEY；跨项目移动暂不支持）"
            )
        cur = conn.execute(
            "UPDATE issues SET project_id = '' WHERE id = ? AND project_id != ''", (sid,)
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def active_binding(story_id: str) -> Optional[StoryProjectBinding]:
    """Issue 当前所属项目（行上的 ``project_id``）；无 ⇒ ``None``."""
    sid = (story_id or "").strip()
    if not sid:
        return None
    _ensure_schema()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT project_id FROM issues WHERE id = ?", (sid,)
        ).fetchone()
    finally:
        conn.close()
    project_id = str(row["project_id"] or "").strip() if row is not None else ""
    if not project_id:
        return None
    return StoryProjectBinding(
        id=0, story_id=sid, project_id=project_id, source="issue.project_id"
    )


def list_bindings(story_id: str) -> list:
    """**Deprecated** —— 绑定历史表已退役（``legacy_story_project_bindings`` 已删除）。

    归属唯一真相是 ``issues.project_id``；要看当前归属请用 :func:`active_binding`。
    保留本函数只为不打断既有调用方：**恒返回 ``[]``**，不再查任何表。
    """
    return []


def resolve_story_project(story_id: str) -> Optional[StoryProjectContext]:
    """按 ``story_id`` 解析项目上下文（**P-Tools 的唯一入口**）· Resolve context.

    - 有有效绑定 ⇒ :class:`StoryProjectContext`（Project + **全部路径** + primary）
    - **无 Project 的 Story** ⇒ ``None``（**返回空、不报错** —— §P0「0 个 ⇒ 退化到通用行为
      + 温和提示」，提示由 P-Tools / P-Story 负责，本模块只如实回答"没有"）
    """
    binding = active_binding(story_id)
    if binding is None:
        return None
    project = get_project_opt(binding.project_id)
    if project is None:  # pragma: no cover - FK 保证不会发生；真发生是数据损坏，不静默
        raise ProjectError(
            f"数据不一致：绑定 id={binding.id} 指向不存在的项目 {binding.project_id}"
        )
    return StoryProjectContext(
        project=project, paths=_paths_of(project.id), binding=binding
    )
