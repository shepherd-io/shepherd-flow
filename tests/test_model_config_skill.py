"""模型 / Provider 配置速查技能测试 · Model-config-guide skill tests.

设计文档 · Design: docs/design/configuration.md（§2.3 窗口 / §2.5 L4 覆盖 / §7.1 端点两键手册）

覆盖 · Coverage:
  - model-config-guide frontmatter：name / shepherd_category=capability / capability_contract
  - description 写清触发条件（model / provider / fallback / api_style / base_url）
  - 正文覆盖常用配置（provider 注册表、model.* 键、端点与方言两键、fallback 链）
  - 指向 docs/design/configuration.md 详细内容（指针可解析、正文不复制全文）
  - 新技能无内部信息（开源合规）
  - 能被 SkillLoader 发现并进入 LLM catalog（capability ⇒ 可见）
  - 能被 skill 工具列出 + view 取全文（按真实 L1 技能目录）
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import yaml

from shepherd.paths import get_framework_root, get_skills_dir
from shepherd.skills.loader import SkillLoader
from shepherd.tools.skill import skill_handler

ROOT = Path(get_framework_root())
SKILLS = ROOT / "src" / "shepherd" / "skills"
SKILL_DIR = SKILLS / "model-config-guide"
SKILL_MD = SKILL_DIR / "SKILL.md"

# 内部信息红线（开源合规）：不得出现在技能正文里
# NOTE: 使用通用示例标识而非真实内部名 —— 仓库开源后所有字符串都公开可见。
_INTERNAL_MARKERS = [
    "internal-agent-alpha",
    "internal-agent-beta",
    "internal-agent-gamma",
    "internal-identity-name",
    "internal-team-brand",
    "internal-user-prefix_",
    "internal-abs-path-home",
    "internal-task-id",
]


def _frontmatter(path: Path) -> dict:
    content = path.read_text(encoding="utf-8")
    parts = content.split("---", 2)
    assert len(parts) >= 3, f"missing frontmatter in {path}"
    fm = yaml.safe_load(parts[1])
    assert isinstance(fm, dict)
    return fm


# ── 技能本体 · Skill content ─────────────────────────────────────────

class TestModelConfigSkill:
    def test_frontmatter_identity(self):
        fm = _frontmatter(SKILL_MD)
        assert fm["name"] == "model-config-guide"
        assert SKILL_MD.parent.name == fm["name"]        # 目录名 == 技能名
        assert fm["shepherd_category"] == "capability"
        assert "capability_contract" in fm

    def test_description_has_trigger_conditions(self):
        """description 进技能索引每轮可见，须写清触发条件与关键词。"""
        fm = _frontmatter(SKILL_MD)
        desc = fm["description"]
        for needle in (
            "model", "provider", "model.fallback", "api_style", "base_url",
            "SHEPHERD_BASE_URL", "SHEPHERD_API_STYLE", "profile.yaml",
        ):
            assert needle in desc, f"description 缺关键词: {needle}"

    def test_metadata_keywords_declared(self):
        """显式 metadata.keywords 进 Skill Graph 轻量索引。"""
        fm = _frontmatter(SKILL_MD)
        meta = fm.get("metadata") or {}
        keywords = meta.get("keywords")
        assert isinstance(keywords, list) and keywords
        for needle in ("模型配置", "provider", "model.fallback", "api_style", "SHEPHERD_API_KEY"):
            assert needle in keywords, f"keywords 缺: {needle}"

    def test_covers_common_model_provider_config(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        for key in (
            "providers", "providers.<provider>.base_url",
            "model.provider", "model.default", "model.api_key_env",
            "model.base_url", "model.api_style", "model.fallback",
            "model.max_tokens", "model.max_retries", "model.timeout",
            "SHEPHERD_API_KEY", "SHEPHERD_BASE_URL", "SHEPHERD_API_STYLE",
            "openai_chat", "openai_responses", "anthropic",
        ):
            assert key in text, f"正文缺常用配置项: {key}"

    def test_points_to_design_docs_instead_of_copying_them(self):
        """速查只给判据 + 指针；详细设计在 docs/design/configuration.md。"""
        text = SKILL_MD.read_text(encoding="utf-8")
        assert "docs/design/configuration.md" in text
        assert "docs/design/provider-endpoint.md" in text
        assert "docs/design/llm-upstream-retry.md" in text
        # 三份被指向的文档都在仓库里（指针可解析）
        for rel in (
            "docs/design/configuration.md",
            "docs/design/provider-endpoint.md",
            "docs/design/llm-upstream-retry.md",
        ):
            assert (ROOT / rel).is_file(), f"指针不可解析: {rel}"
        # 不复制全文：正文显著短于配置设计文档
        from shepherd.config_loader import DEFAULT_CONFIG
        from shepherd.config_schema import CONFIG_SCHEMA
        assert len(text.splitlines()) < 260
        # 技能里出现的 model.* 键必须是真实存在的配置键（schema 或默认值里有）
        known = set(CONFIG_SCHEMA) | {
            f"model.{k}" for k in (DEFAULT_CONFIG.get("model") or {})
        }
        # ⚠️ 存量缺口（非本卡范围）：model.api_style 文档已载且运行时由
        # providers/provider_dialect.py 直接读 profile.yaml，但未登记 CONFIG_SCHEMA；
        # 本卡纯文档/skill，不新增配置键 ⇒ 显式豁免而非默默放过
        known.add("model.api_style")
        referenced = set(re.findall(r"model\.[a-z_]+", text))
        unknown = {k for k in referenced if k not in known}
        assert unknown == set(), f"技能提到的 model.* 键不存在: {sorted(unknown)}"

    def test_no_internal_info(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        for marker in _INTERNAL_MARKERS:
            assert marker not in text, f"internal marker leaked: {marker}"


# ── 可发现 / 可列出 · Discovery & listing ────────────────────────────

class TestModelConfigSkillLoadable:
    def test_skill_dir_matches_resolved_l1_dir(self):
        """真实技能目录解析到仓库 L1 main（技能会被网关装配）。"""
        assert Path(get_skills_dir()).resolve() == SKILLS.resolve()

    def test_skill_loader_discovers_and_catalogs(self):
        loader = SkillLoader(skills_dir=str(SKILLS))
        skills = loader.discover()
        names = {s.name for s in skills}
        assert "model-config-guide" in names
        skill = next(s for s in skills if s.name == "model-config-guide")
        assert skill.shepherd_category == "capability"
        assert skill.in_llm_catalog is True
        catalog_names = {s.name for s in loader.get_catalog()}
        assert "model-config-guide" in catalog_names

    def test_skill_tool_lists_and_views(self):
        listing = asyncio.run(
            skill_handler(action="list", _skills_dir_override=str(SKILLS))
        )
        assert "**model-config-guide**" in listing
        assert "model.fallback" in listing
        view = asyncio.run(
            skill_handler(
                action="view", name="model-config-guide",
                _skills_dir_override=str(SKILLS),
            )
        )
        assert view.startswith("# Skill: model-config-guide")
        assert "model.api_style" in view
        assert "docs/design/configuration.md" in view
