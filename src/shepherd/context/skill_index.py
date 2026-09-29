"""渐进式技能索引 — 替代全文注入，节省 ~52% token。

从技能目录扫描 SKILL.md，解析 YAML frontmatter，
构建轻量索引。Context Builder 注入索引而非全文。
与 agentskills.io 标准兼容。

Usage:
    from shepherd.context.skill_index import SkillIndexBuilder

    builder = SkillIndexBuilder("/path/to/skills")
    index = builder.build_index()
    formatted = builder.format_for_context(index)
"""

from __future__ import annotations

import re
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


@dataclass
class SkillIndexEntry:
    """单个技能的索引条目（catalog tier）。"""

    name: str               # 技能名（必须匹配目录名）
    description: str        # 一句话描述（LLM 据此决定激活）
    location: str = ""      # 技能目录路径
    loaded: bool = False    # 当前会话是否已加载


class SkillIndexBuilder:
    """从技能目录构建轻量索引。

    Usage::

        builder = SkillIndexBuilder("~/.shepherd/profiles/default/skills")
        entries = builder.build_index()
        text = builder.format_for_context(entries)
        # "## 可用技能（索引）\n📖 code-review-flow\n   代码审查标准流程..."
    """

    def __init__(self, skills_dir: str = "skills/"):
        self.skills_dir: str = os.path.expanduser(skills_dir)

    # ── 构建 ─────────────────────────────────────

    def build_index(self) -> list[SkillIndexEntry]:
        """扫描技能目录，解析每个 SKILL.md 的 frontmatter。

        只找子目录下的 SKILL.md 文件（agentskills.io 标准）。
        返回索引条目列表（按 name 排序）。
        """
        entries: list[SkillIndexEntry] = []

        if not os.path.isdir(self.skills_dir):
            return entries

        for root, _dirs, files in os.walk(self.skills_dir):
            for fname in files:
                if fname != "SKILL.md":
                    continue
                fullpath = os.path.join(root, fname)
                entry = self._parse_skill(fullpath)
                if entry:
                    entries.append(entry)

        entries.sort(key=lambda e: e.name)
        return entries

    def format_for_context(
        self,
        entries: list[SkillIndexEntry],
        loaded_skills: Optional[set[str]] = None,
    ) -> str:
        """格式化技能索引为 context 注入块。

        *loaded_skills* — 当前会话已加载的技能名集合。
        已加载的技能前缀显示 ✅。
        """
        loaded = loaded_skills or set()

        lines = ["## 可用技能（索引）", ""]
        for e in entries:
            prefix = "✅" if e.name in loaded else "📖"
            lines.append(f"{prefix} **{e.name}**")
            lines.append(f"   {e.description}")
            if e.name in loaded:
                lines.append("   *(已加载，无需重复)*")
            lines.append("")

        if entries:
            lines.append("> 需要时调用 `skill(action='view', name='<技能名>')` 加载全文。")

        return "\n".join(lines)

    @staticmethod
    def estimate_tokens(entries: list[SkillIndexEntry]) -> int:
        """估算索引注入的 token 数。"""
        return max(1, (len(entries) * 80 + 100) // 4)

    # ── 解析 ─────────────────────────────────────

    @staticmethod
    def _parse_skill(filepath: str) -> Optional[SkillIndexEntry]:
        """解析单个 SKILL.md 的 YAML frontmatter。

        仅解析 frontmatter — 不加载 body（渐进式披露 tier 1）。
        返回 None 如果格式无效。
        """
        try:
            content = Path(filepath).read_text(encoding="utf-8")
        except Exception:
            return None

        fm = SkillIndexBuilder._parse_frontmatter(content)
        if not fm:
            return None

        name = fm.get("name", "")
        if not name:
            return None

        description = fm.get("description", "")
        if not description:
            return None

        return SkillIndexEntry(
            name=name,
            description=description,
            location=str(Path(filepath).parent),
        )

    @staticmethod
    def _parse_frontmatter(content: str) -> dict:
        """解析 YAML frontmatter。"""
        if not content.startswith("---"):
            return {}

        end_idx = content.find("---", 3)
        if end_idx == -1:
            return {}

        fm_text = content[3:end_idx].strip()
        result: dict[str, str] = {}

        for line in fm_text.split("\n"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue

            colon_idx = line.find(":")
            if colon_idx == -1:
                continue

            key = line[:colon_idx].strip()
            value = line[colon_idx + 1:].strip()

            if value.startswith('"') and value.endswith('"'):
                value = value[1:-1]
            elif value.startswith("'") and value.endswith("'"):
                value = value[1:-1]

            result[key] = value

        return result
