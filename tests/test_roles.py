"""角色模型单测 · Profile role model unit tests.

Coverage:
  - declared role read from profile.yaml top-level role field
  - defaults: framework default profile → platform-admin; others → standard
  - unknown / broken role values fall back (never grant by accident)
  - can_publish_skills gate
  - admin profile scan for Layer B (list_admin_profile_ids)
  - revocation is instant (no caching)
"""

from __future__ import annotations

import os

import pytest

from shepherd.security.roles import (
    ROLE_PLATFORM_ADMIN,
    ROLE_SKILL_ADMIN,
    ROLE_STANDARD,
    can_publish_skills,
    get_profile_role,
    is_admin_role,
    list_admin_profile_ids,
)
from shepherd.paths import get_profile_dir


@pytest.fixture
def _roles_env(tmp_path, monkeypatch):
    """角色测试环境 · SHEPHERD_HOME 指向临时目录并预置 profiles。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "shepherd-home"))
    home = tmp_path / "shepherd-home"
    spec = {
        "admin-a": "skill-admin",
        "admin-b": "platform-admin",
        "bob": "standard",
        "broken": "not-a-real-role",
        "weird-yaml": "",   # 无效 YAML 文件 · invalid yaml
    }
    for pid, role in spec.items():
        prof = home / "profiles" / pid
        prof.mkdir(parents=True)
        if role:
            (prof / "profile.yaml").write_text(f"role: {role}\n", encoding="utf-8")
        else:
            (prof / "profile.yaml").write_text("role: [unclosed\n", encoding="utf-8")
    return home


def test_get_profile_role_declared(_roles_env):
    assert get_profile_role("admin-a") == ROLE_SKILL_ADMIN
    assert get_profile_role("admin-b") == ROLE_PLATFORM_ADMIN
    assert get_profile_role("bob") == ROLE_STANDARD


def test_get_profile_role_missing_yaml_defaults(_roles_env):
    # 无 profile.yaml → 默认：框架默认 profile → platform-admin，其他 → standard
    assert get_profile_role("alice") == ROLE_STANDARD


def test_get_profile_role_framework_default_profile(_roles_env):
    # 无显式 role 的框架默认 profile → platform-admin
    assert get_profile_role("muyangren") == ROLE_PLATFORM_ADMIN


def test_get_profile_role_unknown_role_falls_back(_roles_env):
    # 未知角色值 → 不授予任何发布权（等于未声明）
    assert get_profile_role("broken") == ROLE_STANDARD


def test_get_profile_role_broken_yaml_falls_back(_roles_env):
    assert get_profile_role("weird-yaml") == ROLE_STANDARD


def test_can_publish_skills(_roles_env):
    assert can_publish_skills("admin-a") is True
    assert can_publish_skills("admin-b") is True
    assert can_publish_skills("bob") is False
    assert can_publish_skills("alice") is False
    assert can_publish_skills("muyangren") is True  # 框架默认 profile


def test_is_admin_role():
    assert is_admin_role(ROLE_SKILL_ADMIN) is True
    assert is_admin_role(ROLE_PLATFORM_ADMIN) is True
    assert is_admin_role(ROLE_STANDARD) is False
    assert is_admin_role("") is False
    assert is_admin_role("superadmin") is False


def test_list_admin_profile_ids(_roles_env):
    ids = list_admin_profile_ids()
    assert "admin-a" in ids
    assert "admin-b" in ids
    assert "bob" not in ids
    assert "broken" not in ids      # 未知角色不扩权
    assert "weird-yaml" not in ids  # 损坏 YAML 不扩权


def test_list_admin_profile_ids_no_home(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "nonexistent"))
    assert list_admin_profile_ids() == []


def test_revocation_is_instant(_roles_env, monkeypatch):
    assert get_profile_role("admin-a") == ROLE_SKILL_ADMIN
    # 撤销 → 即时生效（无缓存）
    cfg = os.path.join(get_profile_dir("admin-a"), "profile.yaml")
    with open(cfg, "w", encoding="utf-8") as f:
        f.write("role: standard\n")
    assert get_profile_role("admin-a") == ROLE_STANDARD
    assert "admin-a" not in list_admin_profile_ids()
