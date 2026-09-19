"""角色模型单测 · Profile role model unit tests.

Coverage:
  - declared role read from profile.yaml top-level role field
  - defaults: **every** undeclared profile → standard (no implicit privilege,
    neither for the framework default profile nor for a profile named `default`)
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
    # 存在 profile.yaml 但**没有 role 字段**的档案（v2.3 收紧对象）：
    # 框架默认 profile（muyangren）与字面名为 default 的普通档案。
    for pid in ("default", "muyangren"):
        prof = home / "profiles" / pid
        prof.mkdir(parents=True)
        (prof / "profile.yaml").write_text(
            f"profile:\n  id: {pid}\n  name: {pid}\n", encoding="utf-8")
    return home


def test_get_profile_role_declared(_roles_env):
    assert get_profile_role("admin-a") == ROLE_SKILL_ADMIN
    assert get_profile_role("admin-b") == ROLE_PLATFORM_ADMIN
    assert get_profile_role("bob") == ROLE_STANDARD


def test_get_profile_role_missing_yaml_defaults(_roles_env):
    # 无 profile.yaml → 一律 standard（无兜底特权）
    assert get_profile_role("alice") == ROLE_STANDARD


def test_get_profile_role_no_implicit_privilege(_roles_env):
    """契约变更（v2.3）：不存在「框架默认 profile 自带特权」。

    未显式声明 ``role`` 的框架默认 profile（muyangren）与字面名为 ``default``
    的档案都 → ``standard``；权限只看 profile.yaml 顶层 role 字段。
    """
    assert get_profile_role("muyangren") == ROLE_STANDARD
    assert get_profile_role("default") == ROLE_STANDARD
    assert can_publish_skills("muyangren") is False
    assert can_publish_skills("default") is False


def test_get_profile_role_explicit_declaration_is_the_only_route(_roles_env):
    """显式声明是可获权的唯一途径：给 muyangren 写上 role 后即为管理员。"""
    assert get_profile_role("muyangren") == ROLE_STANDARD
    cfg = os.path.join(get_profile_dir("muyangren"), "profile.yaml")
    with open(cfg, "a", encoding="utf-8") as f:
        f.write("role: platform-admin\n")
    assert get_profile_role("muyangren") == ROLE_PLATFORM_ADMIN
    assert can_publish_skills("muyangren") is True
    assert "muyangren" in list_admin_profile_ids()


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
    assert can_publish_skills("muyangren") is False  # 未声明 role ⇒ 不再兜底（v2.3）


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
    assert "muyangren" not in ids   # 未声明 role 的框架默认 profile 不扩权（v2.3）
    assert "default" not in ids     # 字面名 default 不扩权（v2.3）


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
