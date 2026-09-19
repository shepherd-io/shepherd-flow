"""角色模型 · Profile role model — capability gating for shared resources.

Role-based access control for framework-shared capabilities:

  - platform-admin: framework/platform administrator. May publish shared
    skills and initiate framework changes. Granted **only** by an explicit
    ``role:`` declaration in that profile's profile.yaml.
  - skill-admin: authorized to publish shared (L2) skills.
  - standard: default for every profile that does not declare a role —
    business execution plus private (L3) skill growth.

Roles are declared in <profile_dir>/profile.yaml as the top-level ``role:``
field. Reads are uncached so a config edit takes effect immediately
(revocation is instant). Missing files, a missing field and unknown values
all fall back to ``standard`` — publishing rights are never granted by
accident, and **no profile id (including the framework default profile and
any profile literally named ``default``) carries implicit privilege**.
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

# 框架默认 profile id · Framework default profile id — 仅作为 ``SHEPHERD_PROFILE``
# 未设置时的**运行身份**回落（the code default for SHEPHERD_PROFILE elsewhere）。
# ⚠️ 它**不携带任何权限含义**：角色一律只看 profile.yaml 顶层 ``role:`` 字段。
DEFAULT_PROFILE_ID = "muyangren"

# 已告警过的文件（避免每次扫描重复刷日志）· Files already warned about.
_warned_paths: set[str] = set()


def current_profile_id() -> str:
    """当前运行 profile · Current profile id (SHEPHERD_PROFILE, default muyangren)."""
    return os.environ.get("SHEPHERD_PROFILE", DEFAULT_PROFILE_ID)


def _read_declared_role(profile_id: str) -> str | None:
    """读取 profile.yaml 顶层 role 字段 · Read the top-level role field.

    Returns None when the field is absent, the value is unknown, or the
    file is missing/unreadable. Never raises.
    """
    cfg = get_profile_config_path(profile_id)
    if not os.path.isfile(cfg):
        return None
    try:
        with open(cfg, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception as exc:
        if cfg not in _warned_paths:
            _warned_paths.add(cfg)
            logger.warning("roles: failed to read %s: %s", cfg, exc)
        return None
    role = data.get("role")
    if not isinstance(role, str):
        return None
    role = role.strip()
    return role if role in _ROLE_VALUES else None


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
