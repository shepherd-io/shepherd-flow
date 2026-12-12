"""路径解析 · Path resolution — 框架根目录与运行时数据目录统一解析。

开源适配：禁止硬编码 `/home/<user>/...` 绝对路径。所有框架路径通过本模块解析。

环境变量（未设置时使用默认值，行为与现有部署完全一致）:
  SHEPHERD_FLOW_HOME       — 框架根目录（默认: 由代码位置自动推导，即仓库根）
  SHEPHERD_HOME            — 运行时数据目录（默认 ~/.shepherd）
  SHEPHERD_PROFILES_DIR    — Profile 目录根（默认 $SHEPHERD_HOME/profiles）
  SHEPHERD_DB_PATH         — 记忆库路径（默认 $SHEPHERD_HOME/data/memory.db）
  SHEPHERD_RUNTIME_DB_PATH — 运行时库路径（默认 $SHEPHERD_HOME/data/runtime.db）
  SHEPHERD_FLUTE_DB        — 牧笛数据库路径（默认 ~/.shepherd-flute/data/flute.db）
  SHEPHERD_WORKSPACE       — 默认工作区根路径

原则 · Principles:
  - 默认值 = 现有部署路径，未设置环境变量时行为不变
  - 路径解析集中在本模块，调用方禁止拼接硬编码路径

Design: docs/architecture.md
"""

from __future__ import annotations

import os
from pathlib import Path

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


def get_workspace_path(profile_id: str | None = None) -> str:
    """默认工作区路径 · Default workspace.

    ``SHEPHERD_WORKSPACE`` 覆盖；**空串按未设置处理**（env 渲染器会写
    ``KEY=`` 占位，``os.environ.get(k, default)`` 会把空串当成有效值，
    导致锚点变成进程 CWD）。未指定 profile 时取 ``SHEPHERD_PROFILE``，
    再退回 ``default``。
    """
    raw = os.environ.get("SHEPHERD_WORKSPACE")
    if raw and raw.strip():
        return os.path.expanduser(raw)
    profile = profile_id or os.environ.get("SHEPHERD_PROFILE") or "default"
    return os.path.join(get_shepherd_home(), "workspaces", profile)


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
