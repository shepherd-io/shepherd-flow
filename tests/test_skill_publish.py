"""skill_publish 单测 · Shared-skill publishing (L2) tool unit tests.

Coverage:
  - role gate: standard denied with no writes; admin allowed
  - create: frontmatter validation, name validation, cross-layer conflict,
    builtin-shadow warning, duplicate-in-L2 handling
  - patch: append semantics, not-found handling
  - archive: move to _archived, not-found handling
  - audit rows: ok / denied / error recorded with operator + role
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from shepherd.security.self_guard import audit_db_path
from shepherd.tools.skill_publish import SKILL_PUBLISH_TOOL_DEF

SAMPLE_SKILL = """---
name: sample-skill
description: "A sample shared skill for testing the publish channel."
version: 1.0.0
shepherd_category: capability
capability_contract: {}
---

# Sample Skill

Body text.
"""


@pytest.fixture
def _pub_env(tmp_path, monkeypatch):
    """发布测试环境 · SHEPHERD_HOME/AUDIT_DB 指向临时目录。

    admin-a → skill-admin；bob → standard（无发布权）。
    """
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "shepherd-home"))
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit" / "audit.db"))
    home = tmp_path / "shepherd-home"
    for pid, role in (("admin-a", "skill-admin"), ("bob", "standard")):
        prof = home / "profiles" / pid
        prof.mkdir(parents=True)
        (prof / "profile.yaml").write_text(f"role: {role}\n", encoding="utf-8")
    return home


def _handler():
    return SKILL_PUBLISH_TOOL_DEF["handler"]


def _audit_rows() -> list[dict]:
    conn = sqlite3.connect(audit_db_path())
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM skill_publish_events ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _l2(home: Path, name: str) -> Path:
    return home / "skills" / name / "SKILL.md"


async def test_standard_profile_denied_without_writes(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "bob")
    result = await _handler()(action="create", name="sample-skill", content=SAMPLE_SKILL)
    assert "permission denied" in result.lower() and "无发布权限" in result
    assert not _l2(_pub_env, "sample-skill").exists()  # 无任何写操作
    rows = _audit_rows()
    assert rows and rows[-1]["operator_profile"] == "bob"
    assert rows[-1]["role"] == "standard"
    assert rows[-1]["result"] == "denied"
    assert rows[-1]["action"] == "create"
    assert rows[-1]["name"] == "sample-skill"


async def test_create_publishes_skill(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    result = await _handler()(action="create", name="sample-skill", content=SAMPLE_SKILL)
    assert "Published to shared layer" in result
    assert _l2(_pub_env, "sample-skill").exists()
    written = _l2(_pub_env, "sample-skill").read_text(encoding="utf-8")
    assert "name: sample-skill" in written
    assert "Body text." in written
    rows = _audit_rows()
    assert rows and rows[-1]["result"] == "ok"
    assert rows[-1]["operator_profile"] == "admin-a"
    assert rows[-1]["role"] == "skill-admin"


async def test_create_requires_frontmatter(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    result = await _handler()(action="create", name="sample-skill",
                              content="# No Frontmatter\nbody")
    assert "frontmatter" in result.lower()
    assert not _l2(_pub_env, "sample-skill").exists()


async def test_create_frontmatter_name_mismatch(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    content = SAMPLE_SKILL.replace("name: sample-skill", "name: other-skill")
    result = await _handler()(action="create", name="sample-skill", content=content)
    assert "does not match" in result
    assert not _l2(_pub_env, "sample-skill").exists()


async def test_create_requires_description(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    content = SAMPLE_SKILL.replace(
        'description: "A sample shared skill for testing the publish channel."',
        "",
    )
    result = await _handler()(action="create", name="sample-skill", content=content)
    assert "description" in result.lower()
    assert not _l2(_pub_env, "sample-skill").exists()


async def test_create_invalid_name_rejected(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    result = await _handler()(action="create", name="bad_name", content=SAMPLE_SKILL)
    assert "Invalid skill name" in result
    assert not (Path(_pub_env) / "skills" / "bad_name").exists()


async def test_create_duplicate_in_l3_conflicts(_pub_env, monkeypatch):
    """L3（profile 私有层）已有同名 → 冲突拒绝（避免 L2 被自己 L3 遮蔽）。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    l3 = Path(_pub_env) / "profiles" / "admin-a" / "skills" / "dup-skill"
    l3.mkdir(parents=True)
    (l3 / "SKILL.md").write_text("---\nname: dup-skill\ndescription: x\n---\n", encoding="utf-8")
    content = SAMPLE_SKILL.replace("sample-skill", "dup-skill")
    result = await _handler()(action="create", name="dup-skill", content=content)
    assert "collision" in result or "冲突" in result
    assert not _l2(_pub_env, "dup-skill").exists()
    rows = _audit_rows()
    assert rows and rows[-1]["name"] == "dup-skill"


async def test_create_shadow_builtin_warns(_pub_env, monkeypatch, tmp_path):
    """L1 builtin 同名 → 允许发布但审计注明遮蔽（L2 加载优先于 L1）。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    # 用 SHEPHERD_FLOW_HOME 重定向 fake 引擎目录，避免触碰真实仓库
    flow_home = tmp_path / "flow"
    monkeypatch.setenv("SHEPHERD_FLOW_HOME", str(flow_home))
    builtin = flow_home / "src" / "shepherd" / "skills" / "builtin" / "shadow-skill"
    builtin.mkdir(parents=True)
    (builtin / "SKILL.md").write_text("---\nname: shadow-skill\ndescription: builtin\n---\n", encoding="utf-8")

    content = SAMPLE_SKILL.replace("sample-skill", "shadow-skill")
    result = await _handler()(action="create", name="shadow-skill", content=content)
    assert "Published to shared layer" in result
    assert "shadows builtin" in result
    assert _l2(_pub_env, "shadow-skill").exists()
    rows = _audit_rows()
    assert rows and rows[-1]["result"] == "ok"
    assert "shadows builtin" in rows[-1]["detail"]


async def test_create_duplicate_in_l2_uses_patch(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    await _handler()(action="create", name="sample-skill", content=SAMPLE_SKILL)
    result = await _handler()(action="create", name="sample-skill", content=SAMPLE_SKILL)
    assert "Already published" in result
    assert "patch" in result


async def test_patch_appends_to_existing(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    await _handler()(action="create", name="sample-skill", content=SAMPLE_SKILL)
    result = await _handler()(action="patch", name="sample-skill",
                              content="## Update\nExtra notes.")
    assert "patched" in result
    written = _l2(_pub_env, "sample-skill").read_text(encoding="utf-8")
    assert "Extra notes." in written
    rows = _audit_rows()
    assert rows and rows[-1]["result"] == "ok" and rows[-1]["action"] == "patch"


async def test_patch_missing_skill_errors(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    result = await _handler()(action="patch", name="ghost-skill", content="x")
    assert "Not published" in result
    rows = _audit_rows()
    assert rows and rows[-1]["result"] == "error"


async def test_archive_moves_to_archived(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    await _handler()(action="create", name="sample-skill", content=SAMPLE_SKILL)
    result = await _handler()(action="archive", name="sample-skill")
    assert "archived" in result.lower()
    assert not (Path(_pub_env) / "skills" / "sample-skill").exists()
    archived = Path(_pub_env) / "skills" / "_archived" / "sample-skill"
    assert (archived / "SKILL.md").is_file()
    rows = _audit_rows()
    assert rows and rows[-1]["result"] == "ok" and rows[-1]["action"] == "archive"


async def test_archive_missing_skill_errors(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    result = await _handler()(action="archive", name="ghost-skill")
    assert "Not published" in result
    rows = _audit_rows()
    assert rows and rows[-1]["result"] == "error"


async def test_invalid_action_rejected(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    result = await _handler()(action="delete", name="sample-skill")
    assert "Invalid action" in result


async def test_empty_name_rejected(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    result = await _handler()(action="create", name="  ", content=SAMPLE_SKILL)
    assert "required" in result.lower()
