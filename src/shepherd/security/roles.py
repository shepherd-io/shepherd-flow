"""角色模型 · Profile role model — capability gating for shared resources.

Role-based access control for framework-shared capabilities:

  - platform-admin: framework/platform administrator. May publish shared
    skills and perform **management-level** operations (profile config,
    protected dirs) after explicit authorization. Granted **only** by an
    explicit ``role:`` declaration in that profile's profile.yaml.
    ⚠️ It does **not** by itself grant framework-source (``src/``) writes —
    those are gated by ``developer_mode`` alone (orthogonal dimensions:
    "can I change code" × "can I administer"), see
    docs/security/developer-mode.md §三·补.
  - skill-admin: authorized to publish shared (L2) skills.
  - standard: default for every profile that does not declare a role —
    business execution plus private (L3) skill growth.

Roles are declared in <profile_dir>/profile.yaml as the top-level ``role:``
field. Reads are uncached so a config edit takes effect immediately
(revocation is instant). Missing files, a missing field and unknown values
all fall back to ``standard`` — publishing rights are never granted by
accident, and **no profile id (including the framework default profile and
any profile literally named ``default``) carries implicit privilege**.

The same file carries the **developer-mode switch** (top-level
``developer_mode: true``) — the single, explicit source of "am I in
developer mode?" (docs/security/developer-mode.md). It is read here for the
same reason roles are: both are identity-level declarations that must take
effect immediately and must fail closed when absent.
"""

from __future__ import annotations

import logging
import os

import yaml

from ..paths import get_profile_config_path, get_shepherd_home

logger = logging.getLogger(__name__)

ROLE_PLATFORM_ADMIN = "platform-admin"
ROLE_SKILL_ADMIN = "skill-admin"
ROLE_STANDARD = "standard"

_ROLE_VALUES = frozenset({ROLE_PLATFORM_ADMIN, ROLE_SKILL_ADMIN, ROLE_STANDARD})
_ADMIN_ROLES = frozenset({ROLE_PLATFORM_ADMIN, ROLE_SKILL_ADMIN})

# 框架默认 profile id · Framework default profile id — **只**用于「运行身份」回落：
# 结构性场合（路径 / 凭据 / 配置查找 / 权限判据 / 出站路由）必须有个实例名，
# 未显式声明时用它（the code default for SHEPHERD_PROFILE elsewhere）。
# ⚠️ 它**不携带任何权限含义**：角色一律只看 profile.yaml 顶层 ``role:`` 字段。
# ⚠️ 它**不是归因值**：留痕 / 审计 / 审批 requester 要的是「谁**声明**了自己」
#    ⇒ 用 :func:`env_profile_id`（未声明 ⇒ 空串 ⇒ 如实记未知），绝不把框架默认名
#    写成「就是它干的」（多实例共用同一进程环境时审计追溯会失真）。
#    判据与用法见 docs/security/self-guard.md（会话上下文与归因）。
DEFAULT_PROFILE_ID = "muyangren"

# 已告警过的文件（避免每次扫描重复刷日志）· Files already warned about.
_warned_paths: set[str] = set()


def env_profile_id() -> str:
    """**显式**声明的运行 profile（未声明 / 空 ⇒ 空串）· Explicitly declared profile id.

    ``SHEPHERD_PROFILE`` 的**唯一读取点**：读取与默认值策略只在 roles.py 收敛，
    其余模块（``gateway.card_trace`` / ``_feishu_bridge`` / ``gateway.run_feishu``）
    一律调这里 —— 避免「有的默认 muyangren、有的默认空串」的漂移。

    用途（两处，语义都不含糊）：
      - **归因**（留痕 ``agent=`` / 审计 ``operator_profile`` / 审批 ``requester``）
        ⇒ 未声明必须如实呈现为「未知」，**不得伪造**默认实例名；
      - **无会话上下文时的回落目标**（审批卡送人类）⇒ 见
        :func:`shepherd._feishu_bridge.profile_home_channel`。

    本函数**绝不抛**、**绝不回落默认值**。
    """
    return (os.environ.get("SHEPHERD_PROFILE") or "").strip()


def current_profile_id() -> str:
    """当前**运行身份** profile · Runtime identity (explicit env, else the framework default).

    与 :func:`env_profile_id` 的分工见其文档：本函数供**结构性**场合使用
    （路径 / 凭据 / 配置查找 / 权限与开发者模式判据 / 出站路由）——
    这些地方必须有个实例名，未显式声明时回落 :data:`DEFAULT_PROFILE_ID`
    （未声明时的取值与改动前逐字一致；显式声明时空串不再被当成一个实例名）。
    """
    return env_profile_id() or DEFAULT_PROFILE_ID


def profile_id_is_explicit() -> bool:
    """运行身份是否由环境**显式**声明 · Whether SHEPHERD_PROFILE was declared.

    供启动自检：未声明 ⇒ 运行身份是框架默认回落，归因字段会如实记为「未知」
    ⇒ 应补上 ``SHEPHERD_PROFILE``（多实例共用同一环境时尤其重要）。
    """
    return bool(env_profile_id())


def _load_profile_mapping(config_path: str) -> dict:
    """读取任意 profile.yaml 顶层映射 · Parse a profile.yaml top-level mapping.

    Returns ``{}`` when the file is missing, unreadable, or not a mapping.
    Never raises. **Uncached** — a config edit takes effect on the next call
    (revocation / grant is instant).

    This is the **single parse point** shared by the env-based reader
    (:func:`_read_profile_config`) and the explicit-path reader
    (:func:`read_declared_role_at`), so the "missing / broken ⇒ fail closed"
    rules cannot drift between the two call shapes.
    """
    if not os.path.isfile(config_path):
        return {}
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception as exc:
        if config_path not in _warned_paths:
            _warned_paths.add(config_path)
            logger.warning("roles: failed to read %s: %s", config_path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _read_profile_config(profile_id: str) -> dict:
    """读取 profile.yaml 顶层映射 · Read the profile.yaml top-level mapping."""
    return _load_profile_mapping(get_profile_config_path(profile_id))


def _declared_role_in(config: dict) -> str | None:
    """从已解析的顶层映射取合法 role · Declared role from a parsed mapping.

    Returns None when the field is absent, not a string, or unknown — an
    unrecognized value must never be treated as a role (fail closed).
    """
    role = config.get("role")
    if not isinstance(role, str):
        return None
    role = role.strip()
    return role if role in _ROLE_VALUES else None


def _read_declared_role(profile_id: str) -> str | None:
    """读取 profile.yaml 顶层 role 字段 · Read the top-level role field.

    Returns None when the field is absent, the value is unknown, or the
    file is missing/unreadable. Never raises.
    """
    return _declared_role_in(_read_profile_config(profile_id))


def read_declared_role_at(config_path: str) -> str | None:
    """显式路径版读取 role · Read the top-level ``role`` from an explicit path.

    给**已经自己解析过数据目录**的调用方用（例如服务定义生成器在
    ``--shepherd-home`` 被重定向时不能走 ``$SHEPHERD_HOME`` 的环境版读取）。
    语义与 :func:`get_profile_role` 的判据同源：未知取值 / 解析失败 ⇒ ``None``
    （**绝不**因此扩权，调用方按 standard 处置）。Uncached，never raises。
    """
    return _declared_role_in(_load_profile_mapping(config_path))


def read_profile_name_at(config_path: str) -> str | None:
    """显式路径版读取**显示名** · Read the ``profile.name`` display name.

    给已经自己解析过数据目录的调用方用（服务定义生成器在 ``--shepherd-home``
    被重定向时不能走 ``$SHEPHERD_HOME`` 的环境版读取）。取值 = 顶层
    ``profile.name``；缺失 / 非字符串 / 空串 / 解析失败 ⇒ ``None``
    （调用方回落 profile id —— 「没有名字」不该变成「名字是 None」）。
    Uncached, never raises。
    """
    profile = _load_profile_mapping(config_path).get("profile")
    if not isinstance(profile, dict):
        return None
    name = profile.get("name")
    if not isinstance(name, str):
        return None
    name = name.strip()
    return name or None


def get_profile_role(profile_id: str) -> str:
    """返回 profile 角色 · Role of a profile (declared field or default).

    默认逻辑 · Fallback: **一律** ``standard`` —— 未声明 / 未知 / 文件缺失都不扩权。
    不存在「框架默认 profile 自带特权」这条规则：``muyangren`` 与任何字面名为
    ``default`` 的档案都必须**显式**声明 ``role:`` 才能成为管理员。
    """
    declared = _read_declared_role(profile_id)
    if declared is not None:
        return declared
    return ROLE_STANDARD


def can_publish_skills(profile_id: str) -> bool:
    """是否可发布共享技能 · May this profile publish shared (L2) skills?"""
    return get_profile_role(profile_id) in _ADMIN_ROLES


def get_profile_developer_mode(profile_id: str) -> bool:
    """开发者模式开关 · Developer-mode switch (top-level ``developer_mode``).

    设计 · Design: docs/security/developer-mode.md §2.2

    **唯一判据来源** —— 开发者模式只看这个显式开关，不从流程、命令文本或任何
    运行时上下文推断（豁免是安全决策 ⇒ 必须显式、可审计、可预期）。

    取值 · Values: **严格布尔** —— 只有 YAML 布尔 ``true`` 视为开启；
    ``false`` / 字段缺省 / 文件缺失 / 任何其他类型（含字符串 ``"true"``）
    ⇒ **生产模式**（fail-closed）。

    ⚠️ 注意与 ``role`` 的分工：``developer_mode`` 只回答「是不是开发模式」；
    「是不是管理员」由 :func:`get_profile_role` 回答。两者正交，缺一不可。
    """
    return _read_profile_config(profile_id).get("developer_mode") is True


def is_admin_role(role: str) -> bool:
    """角色是否为管理员角色 · Is the role an admin role?"""
    return role in _ADMIN_ROLES


def list_admin_profile_ids() -> list[str]:
    """扫描显式声明管理员角色的 profile · Scan for explicitly-admin profiles.

    Layer B identity protection: profiles that explicitly declare
    platform-admin / skill-admin in profile.yaml are protected against
    writes by every agent (including lower-privilege ones). Profiles
    without an admin declaration are not included — a broken/missing
    role field must never expand the protected set by accident.
    """
    profiles_root = os.path.join(get_shepherd_home(), "profiles")
    if not os.path.isdir(profiles_root):
        return []
    try:
        entries = sorted(os.listdir(profiles_root))
    except OSError:
        return []
    ids: list[str] = []
    for entry in entries:
        role = _read_declared_role(entry)
        if role in _ADMIN_ROLES:
            ids.append(entry)
    return ids
