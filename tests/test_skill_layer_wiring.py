"""迁移前置：技能分层接线 + 重名硬约束测试 (docs/design/skills.md).

Tests for skill layer wiring (L3/L2/L1 catalog), the merged ``skill`` tool's
``action="view"`` candidate-dir fix, skill_manage L3 default + cross-layer
duplicate rejection, and the startup conflict preflight.

覆盖 · Coverage:
  - resolve_skill_dirs 返回顺序 L3 > L2 > L1 builtin > L1 main
  - skill(action="view") 空 L2/L3 目录下仍命中 L1（回归原 bug）
  - skill(action="view") 命中 L3 profile 专属技能
  - skill_manage create 跨层重名 → 拒绝
  - validate_skill_conflicts L2/L3 同名 → 检出；无重名 → 空
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from shepherd.paths import resolve_skill_dirs
from shepherd.skills.loader import validate_skill_conflicts
from shepherd.tools.skill import skill_handler
from shepherd.tools.skill_manage import _build_handler, create_skill_manage_tool


def _make_skill(parent: Path, name: str, desc: str = "Test skill") -> None:
    """Create a minimal contract-compliant skill at parent/name/SKILL.md."""
    d = parent / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {desc}\nshepherd_category: knowledge\n---\n\n# {name}\n\nBody of {name}.\n",
        encoding="utf-8",
    )


@pytest.fixture
def layered_env(tmp_path, monkeypatch):
    """Build fake L3/L2/L1 directories and point SHEPHERD_HOME at tmp.

    Returns dict with paths for each layer so tests can populate skills.
    """
    # 模拟 $SHEPHERD_HOME/profiles/<id>/skills (L3)
    l3 = tmp_path / "home" / "profiles" / "muyangren" / "skills"
    l2 = tmp_path / "home" / "skills"
    # 模拟仓库 skills 主目录 + builtin（L1）
    l1_main = tmp_path / "repo" / "src" / "shepherd" / "skills"
    l1_builtin = l1_main / "builtin"
    l3.mkdir(parents=True)
    l1_main.mkdir(parents=True)
    l1_builtin.mkdir(parents=True)

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SHEPHERD_PROFILE", "muyangren")
    monkeypatch.setenv("SHEPHERD_FLOW_HOME", str(tmp_path / "repo"))
    return {"l3": l3, "l2": l2, "l1_main": l1_main, "l1_builtin": l1_builtin}


# ── A. resolve_skill_dirs ──────────────────────────────

class TestResolveSkillDirs:
    def test_order_l3_l2_l1(self, layered_env):
        dirs = resolve_skill_dirs("muyangren")
        assert len(dirs) == 4
        assert dirs[0].endswith("profiles/muyangren/skills")      # L3
        assert dirs[1].endswith("/home/skills")                    # L2 (SHEPHERD_HOME/skills)
        assert dirs[2].endswith("skills/builtin")                  # L1 builtin
        assert dirs[3].endswith("src/shepherd/skills")             # L1 main

    def test_layer_dir_with_different_profile(self, layered_env, tmp_path, monkeypatch):
        # L3 dir changes with profile id
        monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "other-home"))
        dirs = resolve_skill_dirs("agent-a")
        assert dirs[0].endswith("profiles/agent-a/skills")


# ── B. skill(action="view") 候选目录 ─────────────────────

class TestSkillViewLayers:
    async def test_hits_l1_when_l2_l3_empty(self, layered_env):
        """空 L3/L2 下仍命中 L1（回归原 bug：空目录遮蔽）。"""
        _make_skill(layered_env["l1_main"], "alpha-skill")
        out = await skill_handler(action="view", name="alpha-skill")
        assert "Skill: alpha-skill" in out
        assert "Body of alpha-skill" in out

    async def test_hits_l3_profile_skill(self, layered_env):
        """L3 专属技能命中（且 L3 优先于 L1）。"""
        _make_skill(layered_env["l3"], "gamma-skill", "L3 version")
        _make_skill(layered_env["l1_main"], "gamma-skill", "L1 version")
        out = await skill_handler(action="view", name="gamma-skill")
        assert "L3 version" in out
        assert "L1 version" not in out

    async def test_empty_l3_dir_skips_to_l1(self, layered_env):
        """L3 存在但为空目录 → 跳过 → 命中 L1。"""
        _make_skill(layered_env["l1_main"], "delta-skill")
        out = await skill_handler(action="view", name="delta-skill")
        assert "Skill: delta-skill" in out

    async def test_missing_skill_returns_not_found(self, layered_env):
        out = await skill_handler(action="view", name="no-such-skill-xyz")
        assert "Skill not found" in out


# ── C. skill_manage 写入目标 + 跨层查重 ──────────────────

class TestSkillManageLayers:
    def _handler(self, layered_env):
        """skill_manage handler bound to L3 as default target."""
        l3 = layered_env["l3"]
        return _build_handler(lambda: str(l3))

    async def test_create_writes_to_l3(self, layered_env):
        h = self._handler(layered_env)
        out = await h("create", "zeta-skill", "Zeta skill body")
        assert "技能已创建" in out
        assert (layered_env["l3"] / "zeta-skill" / "SKILL.md").is_file()
        # 不写 L1 · nothing leaked into L1 repo tree
        assert not (layered_env["l1_main"] / "zeta-skill").exists()

    async def test_create_rejects_cross_layer_duplicate(self, layered_env):
        """L1 已有同名技能 → L3 创建被拒。"""
        _make_skill(layered_env["l1_main"], "dup-skill", "L1 existing")
        h = self._handler(layered_env)
        out = await h("create", "dup-skill", "new body")
        assert "技能重名" in out or "Duplicate" in out
        assert not (layered_env["l3"] / "dup-skill").exists()

    async def test_create_rejects_l2_duplicate(self, layered_env):
        _make_skill(layered_env["l2"], "dup-l2-skill", "L2 existing")
        h = self._handler(layered_env)
        out = await h("create", "dup-l2-skill", "new body")
        assert "技能重名" in out or "Duplicate" in out

    async def test_create_same_dir_still_allowed_after_missing(self, layered_env):
        """L1/L2/L3 均无同名 → 创建成功。"""
        h = self._handler(layered_env)
        out = await h("create", "fresh-skill", "Fresh body")
        assert "技能已创建" in out

    async def test_patch_falls_back_to_l1_legacy(self, layered_env):
        """L1 遗留技能（muyangren 历史自创在 L1）→ patch 找到旧位置更新。"""
        _make_skill(layered_env["l1_main"], "legacy-skill", "Legacy")
        h = self._handler(layered_env)
        out = await h("patch", "legacy-skill", "Extra note")
        assert "技能已更新" in out
        md = layered_env["l1_main"] / "legacy-skill" / "SKILL.md"
        assert "Extra note" in md.read_text(encoding="utf-8")

    async def test_builtin_true_writes_to_l1(self, layered_env):
        """显式 builtin=True → 写 L1 主目录（默认写 L3）。"""
        h = self._handler(layered_env)
        out = await h("create", "explicit-builtin", "Engine skill", builtin=True)
        assert "技能已创建" in out
        assert (layered_env["l1_main"] / "explicit-builtin" / "SKILL.md").is_file()
        assert not (layered_env["l3"] / "explicit-builtin").exists()

    async def test_builtin_duplicate_rejected(self, layered_env):
        """builtin 写 L1 时跨层查重仍生效（L3 已有 → 拒绝）。"""
        _make_skill(layered_env["l3"], "cross-builtin", "L3 version")
        h = self._handler(layered_env)
        out = await h("create", "cross-builtin", "Engine version", builtin=True)
        assert "技能重名" in out or "Duplicate" in out
        assert not (layered_env["l1_main"] / "cross-builtin").exists()


# ── D. validate_skill_conflicts ────────────────────────

class TestValidateSkillConflicts:
    def test_no_conflicts_empty(self, layered_env):
        assert validate_skill_conflicts("muyangren") == []

    def test_detects_l2_l3_duplicate(self, layered_env):
        _make_skill(layered_env["l2"], "shared-dup", "L2")
        _make_skill(layered_env["l3"], "shared-dup", "L3")
        conflicts = validate_skill_conflicts("muyangren")
        assert any("shared-dup" in c for c in conflicts)

    def test_same_name_all_layers_detected(self, layered_env):
        _make_skill(layered_env["l1_main"], "triple-dup", "L1")
        _make_skill(layered_env["l2"], "triple-dup", "L2")
        _make_skill(layered_env["l3"], "triple-dup", "L3")
        conflicts = validate_skill_conflicts("muyangren")
        names = [c for c in conflicts if "triple-dup" in c]
        # L1-L2, L1-L3, L2-L3 — at least 2 conflict entries
        assert len(names) >= 2

    def test_no_false_positive_same_layer_only(self, layered_env):
        _make_skill(layered_env["l1_main"], "only-l1", "L1")
        assert validate_skill_conflicts("muyangren") == []

    def test_builtin_nested_not_self_conflict(self, layered_env):
        """L1 builtin ⊂ L1 main：同一物理技能不因目录嵌套误报。"""
        _make_skill(layered_env["l1_builtin"], "nested-skill", "Builtin")
        assert validate_skill_conflicts("muyangren") == []

    def test_builtin_vs_l3_conflict(self, layered_env):
        _make_skill(layered_env["l1_builtin"], "bi-dup", "Builtin")
        _make_skill(layered_env["l3"], "bi-dup", "L3")
        conflicts = validate_skill_conflicts("muyangren")
        assert any("bi-dup" in c for c in conflicts)
