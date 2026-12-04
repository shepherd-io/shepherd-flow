"""
skill_manage — 管理持久技能 · Skill management tool

Used by Review Agent (not exposed to the main agent). Supports
create / patch / write_file / archive actions.

created_by: 'agent' (autonomous) or 'user' (requested), defaults to 'agent'.
Skills are written to the skills directory with YAML frontmatter.
"""

from __future__ import annotations

import logging
import os
import yaml
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from ..paths import get_skills_dir, resolve_skill_dirs
from .tool_policy import CLASS_EXECUTE, RISK_RISKY_WRITE, declare

logger = logging.getLogger(__name__)

# ── YAML frontmatter template ────────────────────────

SKILL_TEMPLATE = """---
name: {name}
description: "{description}"
shepherd_category: capability
created_by: {created_by}
auto_created: true
created_at: "{created_at}"
---

{body}
"""


def _build_handler(
    skills_dir_getter: Callable[[], str],
):
    """Return an async handler that writes skills to the skills directory."""

    def _locate_skill_md(name: str) -> Path | None:
        """Search L3 → L2 → L1 for an existing skill (legacy L1 compatibility)."""
        _profile = os.environ.get("SHEPHERD_PROFILE", "muyangren")
        for _d in resolve_skill_dirs(_profile):
            _candidate = Path(_d) / name / "SKILL.md"
            if _candidate.is_file():
                return _candidate
        return None

    def _locate_skill_dir(name: str) -> Path | None:
        """Search L3 → L2 → L1 for an existing skill directory."""
        _profile = os.environ.get("SHEPHERD_PROFILE", "muyangren")
        for _d in resolve_skill_dirs(_profile):
            _candidate = Path(_d) / name
            if _candidate.is_dir():
                return _candidate
        return None

    async def _handler(
        action: str,
        name: str,
        content: str = "",
        created_by: str = "agent",
        builtin: bool = False,
    ) -> str:
        """Manage a skill.

        Args:
            action: create | patch | write_file | archive
            name: Skill name (lowercase, hyphens, max 64 chars)
            content: Skill body (for create) or patch content (for patch)
            created_by: agent (autonomous) | user (requested)
            builtin: Explicitly write to L1 engine skills dir (only when True)
        """
        # L1 主目录仅显式 builtin=True 才写 · L1 engine dir only on explicit builtin
        if builtin:
            skills_dir = get_skills_dir()
        else:
            skills_dir = skills_dir_getter()
        if not skills_dir:
            return "[skill_manage] 技能目录不可用 · Skills directory unavailable"

        action = (action or "").strip().lower()
        name = (name or "").strip().lower()
        created_by = (created_by or "agent").strip().lower()

        if not name:
            return "[skill_manage] name 不能为空 · name is required"

        if created_by not in ("agent", "user"):
            created_by = "agent"

        skill_dir = Path(skills_dir) / name
        skill_md = skill_dir / "SKILL.md"

        if action == "create":
            if skill_dir.exists():
                return (
                    f"[skill_manage] ⚠️ 技能已存在 · Already exists: {name}\n"
                    f"使用 action='patch' 更新 · Use action='patch' to update"
                )

            if not content:
                return "[skill_manage] create 需要 content · content required for create"

            # ── 跨层查重 · Cross-layer duplicate check (L1/L2/L3) ──
            _profile = os.environ.get("SHEPHERD_PROFILE", "muyangren")
            for _d in resolve_skill_dirs(_profile):
                if (Path(_d) / name / "SKILL.md").is_file():
                    return (
                        f"[skill_manage] ❌ 技能重名 · Duplicate name: {name}\n"
                        f"该名称已存在于其他技能层 · Already exists in: {_d}\n"
                        f"禁止创建同名技能 · Name collisions are forbidden — "
                        f"请用不同名称或 patch 更新 · use another name or patch"
                    )

            # Split content into description + body
            lines = content.strip().split("\n", 1)
            description = lines[0][:200]
            body = lines[1] if len(lines) > 1 else ""

            skill_dir.mkdir(parents=True, exist_ok=True)
            skill_text = SKILL_TEMPLATE.format(
                name=name,
                description=description,
                created_by=created_by,
                created_at=datetime.now().strftime("%Y-%m-%d"),
                body=body,
            )
            skill_md.write_text(skill_text, encoding="utf-8")
            logger.info(
                "skill_manage: created skill '%s' (created_by=%s, dir=%s)",
                name, created_by, skills_dir,
            )
            return (
                f"[skill_manage] ✅ 技能已创建 · Skill created: {name}\n"
                f"created_by: {created_by}\n"
                f"路径 · Path: {skill_md}"
            )

        elif action == "patch":
            if not skill_md.is_file():
                # 兼容旧位置 · Fall back to existing skill in any layer (L1 legacy)
                skill_md = _locate_skill_md(name)
                if skill_md is None:
                    return f"[skill_manage] ⚠️ 技能不存在 · Not found: {name}"
            if not content:
                return "[skill_manage] patch 需要 content · content required for patch"

            existing = skill_md.read_text(encoding="utf-8")
            updated = existing + "\n\n" + content.strip()
            skill_md.write_text(updated, encoding="utf-8")
            return f"[skill_manage] ✅ 技能已更新 · Skill patched: {name}"

        elif action == "write_file":
            if not skill_dir.exists():
                # 兼容旧位置 · Fall back to existing skill in any layer (L1 legacy)
                skill_dir = _locate_skill_dir(name)
                if skill_dir is None:
                    return f"[skill_manage] ⚠️ 技能不存在 · Not found: {name}"
            if not content:
                return "[skill_manage] write_file 需要 content · content required"

            # Write as a reference file
            refs_dir = skill_dir / "references"
            refs_dir.mkdir(exist_ok=True)
            ref_file = refs_dir / "notes.md"
            ref_file.write_text(content.strip(), encoding="utf-8")
            return (
                f"[skill_manage] ✅ 参考文件已写入 · Reference written: "
                f"{ref_file}"
            )

        elif action == "archive":
            if not skill_md.is_file():
                # 兼容旧位置 · Fall back to existing skill in any layer (L1 legacy)
                skill_md = _locate_skill_md(name)
                if skill_md is None:
                    return f"[skill_manage] ⚠️ 技能不存在 · Not found: {name}"
                skill_dir = skill_md.parent

            archived_dir = skill_dir.parent / "_archived"
            archived_dir.mkdir(exist_ok=True)
            target = archived_dir / name
            skill_dir.rename(target)
            return f"[skill_manage] ✅ 技能已归档 · Skill archived: {name}"

        else:
            return f"[skill_manage] ❌ 无效 action: '{action}'"

    return _handler


SKILL_MANAGE_TOOL_DEF_TEMPLATE: dict[str, Any] = {
    "name": "skill_manage",
    # ── 动作级策略 · Per-action policy ────────────────────────────────────
    # 四个动作全是**写技能目录**（create / patch / write_file / archive）：落盘、
    # 可能覆盖共享层技能 ⇒ ``risky_write``（新装工具必须声明风险档，别再靠
    # 「没声明 = 当只读」这种静默放行）。
    #
    # 🔴 ``conditional=True`` 而不是「刻意不声明」：本工具**只**进 review agent
    #    自己的注册表（``gateway/review_agent.py`` 的 ``create_skill_manage_tool``
    #    → ``registry.register``），**不在**主注册表里。改了注册期硬校验之后，
    #    「不声明」= 拒绝注册（fail-closed）⇒ review 侧直接装不上。而声明了又不标
    #    conditional，防漂移守卫④会把「声明存在、基座注册表没它」报成假漂移
    #    （守卫只吃 ``_build_registry`` 那一份定义）。
    #    两个方向的约束同时指向同一个答案：**必须声明，且必须标 conditional**。
    #    review 注册表从不 ``set_policy``，故 ``summary_turn`` 只影响汇总回合的判据
    #    （``False`` = 不在汇总回合里给 —— 它是写盘工具，与 write_file 同语义）。
    # Declared with conditional=True: this tool lives only in the review agent's own
    # registry, so the drift guard must not treat its absence from the base registry
    # as drift — but the registration gate still requires a risk declaration.
    "policy": declare(
        tool="skill_manage",
        actions={
            action: {
                "risk": RISK_RISKY_WRITE,
                "summary_turn": False,
                "class": CLASS_EXECUTE,
                "hint": "write-skill",
            }
            for action in ("create", "patch", "write_file", "archive")
        },
        conditional=True,
    ),
    "description": (
        "管理技能（持久化的流程知识）。\n\n"
        "CREATE WHEN (主动，不要等被要求):\n"
        "- 复杂任务成功（5+工具调用）\n"
        "- 克服了错误/踩了坑\n"
        "- 用户纠正后找到了正确做法\n"
        "- 发现了非平凡的工作流\n"
        "- 同一工具组合在多次会话中出现\n\n"
        "UPDATE WHEN:\n"
        "- 技能指南过时或错误\n"
        "- 使用了技能但发现缺失步骤\n\n"
        "SKIP: 简单一次性操作、已覆盖的内容\n\n"
        "created_by=agent 表示智能体自主创建, created_by=user 表示用户要求创建"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "patch", "write_file", "archive"],
                "description": "操作类型 · Action type",
            },
            "name": {
                "type": "string",
                "description": "技能名称 · Skill name (lowercase, hyphens)",
            },
            "content": {
                "type": "string",
                "description": "技能内容 · Skill content (create/patch/write_file 时必填)",
            },
            "created_by": {
                "type": "string",
                "enum": ["agent", "user"],
                "description": "创建来源 · agent=自主创建, user=用户要求",
                "default": "agent",
            },
            "builtin": {
                "type": "boolean",
                "description": (
                    "显式写入 L1 框架内置目录（默认 false=写 L3 profile 专属）。"
                    "仅特殊情况使用 · Explicitly write to L1 engine dir "
                    "(default false → L3 profile-specific). Rarely used."
                ),
                "default": False,
            },
        },
        "required": ["action", "name"],
    },
}


def create_skill_manage_tool(
    skills_dir_getter: Callable[[], str],
) -> dict[str, Any]:
    """Create a skill_manage tool definition bound to *skills_dir_getter*.

    Args:
        skills_dir_getter: A callable that returns the current skills
            directory path.
    """
    tool = dict(SKILL_MANAGE_TOOL_DEF_TEMPLATE)
    tool["handler"] = _build_handler(skills_dir_getter)
    return tool
