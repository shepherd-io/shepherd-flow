"""路径解析 · Path resolution — 框架根目录与运行时数据目录统一解析。

开源适配：禁止硬编码 `/home/<user>/...` 绝对路径。所有框架路径通过本模块解析。

环境变量（未设置时使用默认值，行为与现有部署完全一致）:
  SHEPHERD_FLOW_HOME       — 框架根目录（默认: 由代码位置自动推导，即仓库根）
  SHEPHERD_HOME            — 运行时数据目录（默认 ~/.shepherd）
  SHEPHERD_PROFILES_DIR    — Profile 目录根（默认 $SHEPHERD_HOME/profiles）
  SHEPHERD_DB_PATH         — 记忆库路径（默认 $SHEPHERD_HOME/data/memory.db）
  SHEPHERD_RUNTIME_DB_PATH — 运行时库路径（默认 $SHEPHERD_HOME/data/runtime.db）
  SHEPHERD_FLUTE_DB        — 牧笛数据库路径（默认 ~/.shepherd-flute/data/flute.db）
  SHEPHERD_WORKSPACE       — 默认工作区根（非空即覆盖；未设 / 空串 ⇒ 按 workspace.mode 解析）

原则 · Principles:
  - 默认值 = 现有部署路径，未设置环境变量时行为不变
  - 路径解析集中在本模块，调用方禁止拼接硬编码路径

Design: docs/architecture.md
"""

from __future__ import annotations

import contextvars
import os
from pathlib import Path

# ── 执行作用域的工作区覆盖 · Execution-scope workspace override ──────────────
# 单次执行（如 subagent 的 worktree run）需要把路径类工具的「相对路径起点」钉在
# 一个与进程级 ``SHEPHERD_WORKSPACE`` 不同的目录里，而**不能**改进程环境变量 ——
# gateway 内多个后台 worker 并发跑在同一进程/线程里，env 是进程全局量，改它必串号。
# ContextVar 随 asyncio 任务 / 线程上下文传播（``asyncio.to_thread`` 亦复制），
# 因此同一进程里并发的多个执行作用域各看各的覆盖值，互不干扰。
# 未设置（默认空串）⇒ 行为与改动前逐字一致。
_RUN_WORKSPACE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "shepherd_run_workspace", default=""
)


def set_run_workspace_override(path: str) -> contextvars.Token:
    """在当前执行上下文里覆盖 :func:`get_workspace_path` 的返回值。

    Returns:
        :meth:`contextvars.ContextVar.set` 返回的 token；由
        :func:`reset_run_workspace_override` 还原（**必须**成对，否则覆盖泄漏到后续执行）。
    """
    return _RUN_WORKSPACE.set(str(path or "").strip())


def reset_run_workspace_override(token: contextvars.Token) -> None:
    """还原 :func:`set_run_workspace_override` 的设置（测试 / 作用域退出用）。"""
    _RUN_WORKSPACE.reset(token)


def get_run_workspace_override() -> str:
    """当前执行上下文的覆盖工作区（未设置 ⇒ 空串）。"""
    return str(_RUN_WORKSPACE.get() or "").strip()

# 框架根目录: 本文件位于 <root>/src/shepherd/paths.py → 上三级即仓库根
_FRAMEWORK_ROOT = Path(__file__).resolve().parent.parent.parent


def get_framework_root() -> str:
    """框架根目录 · Framework root (SHEPHERD_FLOW_HOME env override)."""
    return os.environ.get("SHEPHERD_FLOW_HOME") or str(_FRAMEWORK_ROOT)


def get_shepherd_home() -> str:
    """运行时数据目录 · Runtime data home (SHEPHERD_HOME env override, default ~/.shepherd)."""
    return os.path.expanduser(os.environ.get("SHEPHERD_HOME", "~/.shepherd"))


def get_user_skills_dir() -> str:
    """用户级技能目录 · User-level skills dir ($SHEPHERD_HOME/skills)."""
    return os.path.join(get_shepherd_home(), "skills")


def get_skills_dir() -> str:
    """框架内置技能目录 · Framework built-in skills dir."""
    return os.path.join(get_framework_root(), "src", "shepherd", "skills")


def get_builtin_skills_dir() -> str:
    """框架内置 builtin 技能目录 · Framework builtin skills dir."""
    return os.path.join(get_skills_dir(), "builtin")


def get_data_dir() -> str:
    """运行时数据目录 · Runtime data dir ($SHEPHERD_HOME/data)."""
    return os.path.join(get_shepherd_home(), "data")


def get_memory_db_path() -> str:
    """记忆库路径 · Memory DB path (SHEPHERD_DB_PATH env override)."""
    return os.environ.get("SHEPHERD_DB_PATH", os.path.join(get_data_dir(), "memory.db"))


def get_runtime_db_path() -> str:
    """运行时库路径 · Runtime DB path (SHEPHERD_RUNTIME_DB_PATH env override)."""
    return os.environ.get("SHEPHERD_RUNTIME_DB_PATH", os.path.join(get_data_dir(), "runtime.db"))


def get_flow_db_path() -> str:
    """流程库路径 · Flow DB path (SHEPHERD_FLOW_DB_PATH env override).

    与 memory / runtime **同一出口**：默认值从 `SHEPHERD_HOME` 推导，不再各自手拼
    `~/.shepherd/...` —— 否则设了 `SHEPHERD_HOME` 时会出现「记忆库/运行时库搬了、
    flow.db 没搬」的半迁移状态（§三「路径解析集中、调用方禁拼路径」）。
    """
    return os.environ.get("SHEPHERD_FLOW_DB_PATH", os.path.join(get_data_dir(), "flow.db"))


def get_profiles_dir() -> str:
    """Profile 目录根 · Profiles root (SHEPHERD_PROFILES_DIR env override, default $SHEPHERD_HOME/profiles)."""
    return os.path.expanduser(
        os.environ.get("SHEPHERD_PROFILES_DIR", os.path.join(get_shepherd_home(), "profiles"))
    )


def get_profile_dir(profile_id: str) -> str:
    """Profile 目录 · Profile dir ($SHEPHERD_PROFILES_DIR/<id>)."""
    return os.path.join(get_profiles_dir(), profile_id)


def get_profile_config_path(profile_id: str) -> str:
    """Profile 配置文件路径 · Profile config path ($SHEPHERD_HOME/profiles/<id>/profile.yaml)."""
    return os.path.join(get_profile_dir(profile_id), "profile.yaml")


def get_projects_dir() -> str:
    """项目目录根 · Projects root (default ``$SHEPHERD_HOME/projects``).

    覆盖 · Override: ``SHEPHERD_PROJECTS_DIR``。

    一个项目一处：``projects/<project_id>/project.yaml``（父仓库跟踪）+
    ``projects/<project_id>/knowledge/``（独立 git 仓库，见 ``knowledge/scaffold.py``）。
    项目不归任何实例所有，所以与 ``profiles/`` 同级、各占一个目录。

    环境变量覆盖与 :func:`get_profiles_dir` 同款（``SHEPHERD_PROFILES_DIR`` 的先例）：
    部署要把项目树挪到别的卷、测试要把项目家摘到临时目录时，**不必**搬整个
    ``SHEPHERD_HOME``（那会把真 profile 配置一起搬走）。
    """
    return os.path.expanduser(
        os.environ.get("SHEPHERD_PROJECTS_DIR", os.path.join(get_shepherd_home(), "projects"))
    )


def get_instance_agents_path() -> str:
    """实例级团队规范路径 · Instance-level team conventions ($SHEPHERD_HOME/AGENTS.md).

    这是本实例**所有**智能体都要遵守的团队规范，与项目无关、与单个 profile 无关。
    只给路径，**不建目录也不建文件** —— 有没有这份文件由管理员决定（见
    ``context/agents_md.py`` 与 design/agents-md.md）。
    """
    return os.path.join(get_shepherd_home(), "AGENTS.md")


def get_profile_agents_path(profile_id: str) -> str:
    """Profile 级团队规范路径 · Profile-level AGENTS.md ($SHEPHERD_HOME/profiles/<id>/AGENTS.md).

    只给路径，不建目录/文件。
    """
    return os.path.join(get_profile_dir(profile_id), "AGENTS.md")


def get_project_agents_path(project_id: str) -> str:
    """项目级团队规范路径 · Project-level AGENTS.md ($SHEPHERD_HOME/projects/<id>/AGENTS.md).

    只给路径，不建目录/文件。
    """
    return os.path.join(get_projects_dir(), project_id, "AGENTS.md")


def get_flute_db_path() -> str:
    """牧笛数据库路径 · Flute DB path (SHEPHERD_FLUTE_DB env override, default ~/.shepherd-flute/data/flute.db)."""
    return os.path.expanduser(
        os.environ.get("SHEPHERD_FLUTE_DB", "~/.shepherd-flute/data/flute.db")
    )


#: 工作区模式 · Workspace modes（**实例级**配置 ``workspace.mode``）.
#:
#: - ``team``（默认）—— 单团队模式：所有智能体落在**同一个**团队根
#:   ``$SHEPHERD_HOME/workspaces/team``（团队知识库在 ``…/team/knowledge``）
#: - ``solo`` —— 单人安装：仍按 profile 分目录 ``$SHEPHERD_HOME/workspaces/<profile>``
#:
#: 🔴 单团队 = **固定一个**团队，不做自定义团队名 / ``team_id`` / 多团队注册表。
WORKSPACE_MODE_TEAM = "team"
WORKSPACE_MODE_SOLO = "solo"
WORKSPACE_MODES: tuple[str, ...] = (WORKSPACE_MODE_TEAM, WORKSPACE_MODE_SOLO)
DEFAULT_WORKSPACE_MODE = WORKSPACE_MODE_TEAM

#: 单团队模式下固定的团队名（目录名，不是可配置的 team_id）· The fixed team name.
TEAM_NAME = "team"


def get_workspace_mode() -> str:
    """实例级工作区模式 · Instance-level workspace mode（``workspace.mode``）.

    取值见 :data:`WORKSPACE_MODES`；默认值只在
    ``config_loader.DEFAULT_CONFIG["workspace"]["mode"]``（单一真源），本函数不另抄一份。

    Raises:
        ValueError: 值不在闭集内 —— **报错而不静默回退**：拼错的模式若被默默当成
            ``team``，实际生效的就是**另一套目录布局**（团队根 vs 按 profile 分家），
            那种静默正是「数据看起来不见了」的来源。
    """
    # 🔴 延迟导入：``config_loader`` 在 import 期就要 :func:`get_shepherd_home`
    #    （本模块）—— 模块级互相导入会形成环。
    from .config_loader import load_config_value

    raw = load_config_value("workspace.mode")
    mode = str(raw if raw is not None else DEFAULT_WORKSPACE_MODE).strip().lower()
    if mode not in WORKSPACE_MODES:
        raise ValueError(
            f"workspace.mode must be one of {', '.join(WORKSPACE_MODES)}, got {raw!r}"
        )
    return mode


def get_team_workspace_path() -> str:
    """团队工作区根 · Team workspace root（``$SHEPHERD_HOME/workspaces/team``）.

    与 :func:`get_workspace_path` 分开：需要**明确**要团队根（如知识库
    ``…/workspaces/team/knowledge``）的调用方，不必先问模式；而模式 = ``solo``
    时也能拿到团队根（知识库布局与工作区布局解耦）。
    """
    return os.path.join(get_shepherd_home(), "workspaces", TEAM_NAME)


def resolve_workspace_profile(profile_id: str | None = None) -> str:
    """``solo`` 模式的目录名 · Profile id for the per-profile layout.

    解析顺序（保持历史行为）· Resolution order: 传入 > ``SHEPHERD_PROFILE`` > ``default``.
    """
    return (profile_id or os.environ.get("SHEPHERD_PROFILE") or "default").strip() or "default"


def get_workspace_path(profile_id: str | None = None) -> str:
    """默认工作区路径 · Default workspace.

    解析顺序 · Resolution order:

    0. **执行作用域覆盖**（:func:`set_run_workspace_override`，如 subagent 的 worktree
       run）非空 ⇒ 原样返回 —— 只在当前 asyncio 任务 / 线程上下文内生效，不改 env。
    1. ``SHEPHERD_WORKSPACE`` **非空** ⇒ 原样返回（部署 / 测试覆盖）。
       **空串 / 纯空白按未设置处理**（env 渲染器会写 ``KEY=`` 占位，
       ``os.environ.get(k, default)`` 会把空串当成有效值，导致锚点变成进程 CWD）。
    2. ``workspace.mode=team``（默认）⇒ :func:`get_team_workspace_path`
       —— 单团队模式：团队内所有智能体共用**同一个**工作区根。
    3. ``workspace.mode=solo`` ⇒ ``$SHEPHERD_HOME/workspaces/<profile>``
       （profile 解析见 :func:`resolve_workspace_profile`）。

    🔴 **本函数不建目录**：解析 ≠ 落盘。团队模式下也就不会凭空出现
    ``workspaces/<profile>`` 这种按实例分家的持久目录。
    """
    scoped = get_run_workspace_override()
    if scoped:
        return os.path.expanduser(scoped)
    raw = os.environ.get("SHEPHERD_WORKSPACE")
    if raw and raw.strip():
        return os.path.expanduser(raw)
    if get_workspace_mode() == WORKSPACE_MODE_TEAM:
        return get_team_workspace_path()
    return os.path.join(
        get_shepherd_home(), "workspaces", resolve_workspace_profile(profile_id)
    )


def get_hooks_dir() -> str:
    """内核钩子目录 · Kernel hook directory (``$SHEPHERD_HOME/hooks``).

    结构 · Layout:
      ``registry.yaml`` —— 管理员维护的 Hook 注册表（命令真源）
      ``bin/``         —— Hook 可执行文件（注册表命令必须落在这里）

    Profile 只能选择注册表里的 Hook id，不能定义命令（见
    ``core/hooks.py`` 的安全边界说明）。
    """
    return os.path.join(get_shepherd_home(), "hooks")


def get_shared_business_lines_dir() -> str:
    """团队共享业务线定义目录 · Team-shared business line definitions ($SHEPHERD_HOME/business_lines).

    与 ``$SHEPHERD_HOME/skills``（L2 共享技能）**平行**，同一套优先级（设计 §三.2）。
    """
    return os.path.join(get_shepherd_home(), "business_lines")


def get_profile_business_lines_dir(profile_id: str) -> str:
    """执行者专有业务线定义目录 · Profile-specific business line definitions.

    与 ``$SHEPHERD_HOME/profiles/<id>/skills``（L3 专属技能）**平行**（设计 §三.2）。
    """
    return os.path.join(get_profile_dir(profile_id), "business_lines")


def resolve_business_line_dirs(profile_id: str) -> list[str]:
    """按优先级返回业务线定义目录列表 · Resolve business-line definition dirs by priority.

    顺序（优先级从高到低）· Order (highest priority first):
      [L3 执行者专有 · Profile-specific]  $SHEPHERD_HOME/profiles/<id>/business_lines
      [L2 团队共享 · Shared]              $SHEPHERD_HOME/business_lines

    L1（引擎内置）**不在此处换算**：`<repo>/src/shepherd/flow/business_lines` 用的是
    **模块相对定位**（同 ``migration_runner`` 的迁移目录先例），在 pip 安装布局下比
    :func:`get_framework_root` 可靠 —— 由 ``flow/business_line.default_definitions_dir()`` 给出，
    与技能侧 L1 主目录由 :func:`get_skills_dir` 给出的分工一致。

    目录可能不存在（L2 / L3 尚未创建）⇒ 调用方自行过滤（与 :func:`resolve_skill_dirs` 同款）。
    """
    return [
        get_profile_business_lines_dir(profile_id),  # L3 执行者专有 · Profile-specific
        get_shared_business_lines_dir(),             # L2 团队共享 · Shared
    ]


def resolve_skill_dirs(profile_id: str) -> list[str]:
    """按优先级返回技能目录列表 · Resolve skill dirs by priority.

    顺序（优先级从高到低）· Order (highest priority first):
      [L3 专属 · Profile-specific]  $SHEPHERD_HOME/profiles/<id>/skills
      [L2 共享 · Shared]            $SHEPHERD_HOME/skills
      [L1 builtin · Builtin]        <repo>/src/shepherd/skills/builtin
      [L1 主目录 · Engine main]     <repo>/src/shepherd/skills

    目录可能不存在（如尚未创建 L2/L3），调用方需自行过滤。
    Directories may not exist yet (e.g. L2/L3 not created); callers filter.
    """
    return [
        os.path.join(get_profile_dir(profile_id), "skills"),  # L3 专属 · Profile-specific
        get_user_skills_dir(),                                # L2 共享 · Shared
        get_builtin_skills_dir(),                             # L1 builtin
        get_skills_dir(),                                     # L1 主目录 · Engine main
    ]
