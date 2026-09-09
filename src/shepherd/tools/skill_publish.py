"""skill_publish — 共享技能发布 · Shared-skill publishing (L2 channel).

The sanctioned publishing channel for the shared skills layer (L2,
$SHEPHERD_HOME/skills). Tool-layer writes (write_file / patch / terminal)
to L2 are blocked by SelfGuard; this in-process tool is the trusted channel
for role-gated, fully-audited L2 writes — the same mechanism by which the
review agent's skill_manage writes L3.

Role gate (design: SelfGuard role model):
  - Only profiles with role platform-admin / skill-admin may publish.
  - Standard profiles are denied before any file or audit-write happens.
  - Every operation (and every denial) is recorded in audit.db's
    skill_publish_events table.

Actions (aligned with skill_manage semantics):
  - create  — publish a new skill dir with a full SKILL.md into L2
  - patch   — append a section to an existing L2 SKILL.md (non-destructive)
  - archive — move an L2 skill dir into <L2>/_archived/ (rollback path)

Reads are not provided: the main agent already has skill_view / skills_list.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import yaml

from ..paths import (
    get_builtin_skills_dir,
    get_profile_dir,
    get_user_skills_dir,
    resolve_skill_dirs,
)
from ..security.roles import (
    ROLE_SKILL_ADMIN,
    ROLE_PLATFORM_ADMIN,
    can_publish_skills,
    current_profile_id,
    get_profile_role,
)
from ..security.self_guard import audit_db_path

logger = logging.getLogger(__name__)

# ── 校验 · Validation ───────────────────────────────────────────────

_RE_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_MAX_NAME_LEN = 64

_FRONTMATTER_RE = re.compile(
    r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL
)


def _valid_name(name: str) -> bool:
    """技能名合法性 · Valid skill name (lowercase/hyphen, ≤64 chars)."""
    return bool(name) and len(name) <= _MAX_NAME_LEN and bool(_RE_NAME.fullmatch(name))


def _split_skill_doc(content: str) -> tuple[Optional[dict], str]:
    """解析 SKILL.md：frontmatter dict + 正文 · Split SKILL.md frontmatter + body.

    Returns (frontmatter|None, body). frontmatter is None when the content
    does not start with a well-formed YAML block.
    """
    if not content or not content.startswith("---"):
        return None, content
    m = _FRONTMATTER_RE.match(content)
    if not m:
        return None, content
    try:
        fm = yaml.safe_load(m.group(1))
    except Exception:
        return None, content
    if not isinstance(fm, dict):
        return None, content
    return fm, m.group(2).strip()


def _describe_role(role: str) -> str:
    """人类可读角色 · Human-readable role name."""
    if role == ROLE_PLATFORM_ADMIN:
        return "platform-admin"
    if role == ROLE_SKILL_ADMIN:
        return "skill-admin"
    return role or "standard"


# ── 审计 · Audit (skill_publish_events) ─────────────────────────────

def _ensure_audit_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS skill_publish_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operator_profile TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT '',
            action TEXT NOT NULL,
            name TEXT NOT NULL,
            target_path TEXT NOT NULL DEFAULT '',
            result TEXT NOT NULL DEFAULT 'ok',
            detail TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_skill_publish_events_time
            ON skill_publish_events(created_at);
        """
    )


def _audit_event(
    operator: str,
    role: str,
    action: str,
    name: str,
    target_path: str,
    result: str,
    detail: str = "",
) -> int:
    """记录一次 skill_publish 操作 · Record one skill_publish event.

    Written in-process (same pattern as SelfGuard's audit_block); the db is
    protected against tool-layer writes by SelfGuard's protected_files.
    """
    db_path = audit_db_path()
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        _ensure_audit_schema(conn)
        cur = conn.execute(
            """INSERT INTO skill_publish_events
               (operator_profile, role, action, name, target_path, result, detail, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                operator,
                role,
                action,
                name,
                target_path[:500],
                result,
                detail[:1000],
                time.time(),
            ),
        )
        conn.commit()
        return cur.lastrowid or 0
    finally:
        conn.close()


def _l2_exists(name: str, l2_dir: str) -> bool:
    return (Path(l2_dir) / name / "SKILL.md").is_file()


def _duplicate_layers(name: str, profile: str, l2_dir: str) -> list[tuple[str, str]]:
    """返回与 name 同名的非 L2 层目录 · Layers (other than L2 target) holding name.

    Each item: (layer_kind, layer_dir) where layer_kind is
    'profile' (L3), 'builtin' (L1 builtin), or 'engine' (L1 main).
    Direct-child SKILL.md hit only (aligned with skill_manage semantics).
    """
    hits: list[tuple[str, str]] = []
    for d in resolve_skill_dirs(profile):
        if not d or d == l2_dir:
            continue
        if not (Path(d) / name / "SKILL.md").is_file():
            continue
        if d == get_builtin_skills_dir():
            hits.append(("builtin", d))
        elif d == os.path.join(get_profile_dir(profile), "skills"):
            hits.append(("profile", d))
        else:
            hits.append(("engine", d))
    return hits


def _build_handler() -> Any:
    """Return an async handler writing to the L2 shared skills dir."""

    async def _handler(
        action: str = "",
        name: str = "",
        content: str = "",
        *,
        _l2_override: str = "",
    ) -> str:
        """Publish a skill to the shared (L2) skills layer.

        Args:
            action: create | patch | archive
            name: Skill name (lowercase, hyphens, ≤64 chars)
            content: Skill content:
                - create: full SKILL.md (YAML frontmatter + body)
                - patch:  section text appended to the existing SKILL.md
            _l2_override: 测试专用 · Test-only override of the L2 dir.
        """
        operator = current_profile_id()
        role = get_profile_role(operator)
        prefix = "[skill_publish]"
        l2_dir = _l2_override or get_user_skills_dir()

        action = (action or "").strip().lower()
        name = (name or "").strip().lower()

        # ── 角色门禁 · Role gate（deny 前不写任何文件，审计留痕）──
        if not can_publish_skills(operator):
            _audit_event(
                operator, role, action or "unknown", name, l2_dir,
                result="denied", detail="role gate: no publish permission",
            )
            return (
                f"{prefix} ❌ 无发布权限 · Publish permission denied\n"
                f"requires {ROLE_SKILL_ADMIN} or {ROLE_PLATFORM_ADMIN} role · "
                f"当前 role: {_describe_role(role)}\n"
                f"未执行任何写操作 · No writes performed"
            )

        if not name:
            return f"{prefix} name 不能为空 · name is required"
        if not _valid_name(name):
            return (
                f"{prefix} ❌ 非法技能名 · Invalid skill name: {name}\n"
                f"要求小写字母/数字/连字符，≤{_MAX_NAME_LEN} 字符 · "
                f"lowercase letters/digits/hyphens, ≤{_MAX_NAME_LEN} chars"
            )
        if action not in ("create", "patch", "archive"):
            return f"{prefix} ❌ 无效 action · Invalid action: '{action}'"

        if not l2_dir:
            return f"{prefix} 技能目录不可用 · Skills directory unavailable"

        skill_dir = Path(l2_dir) / name
        skill_md = skill_dir / "SKILL.md"

        # ── create ────────────────────────────────────────────────
        if action == "create":
            if _l2_exists(name, l2_dir):
                _audit_event(operator, role, action, name, str(skill_md),
                             result="error", detail="already exists in L2")
                return (
                    f"{prefix} ⚠️ 共享层已有同名技能 · Already published: {name}\n"
                    f"使用 action='patch' 更新 · Use action='patch' to update"
                )
            if not content:
                return f"{prefix} create 需要 content · content required for create"

            fm, body = _split_skill_doc(content)
            if fm is None:
                return (
                    f"{prefix} ❌ content 需含 YAML frontmatter · content must "
                    f"start with a YAML frontmatter block (---\\nname: ...\\n---)"
                )
            fm_name = str(fm.get("name", "")).strip().lower()
            if fm_name != name:
                return (
                    f"{prefix} ❌ frontmatter name 与参数不一致 · frontmatter name "
                    f"'{fm_name}' does not match '{name}'"
                )
            if not fm.get("description"):
                return (
                    f"{prefix} ❌ frontmatter 缺少 description · "
                    f"frontmatter requires a description"
                )

            # 跨层查重 · Cross-layer duplicate check (outside L2 target)
            dup_hits = _duplicate_layers(name, operator, l2_dir)
            shadow_note = ""
            for kind, layer_dir in dup_hits:
                if kind == "builtin":
                    # L1 builtin 同名 → 允许但审计注明遮蔽（L2 优先级高于 L1）
                    shadow_note = (
                        f"shadows builtin skill of the same name: {layer_dir}"
                    )
                    continue
                _audit_event(operator, role, action, name, str(skill_md),
                             result="error",
                             detail=f"name collision in layer: {layer_dir}")
                return (
                    f"{prefix} ❌ 技能重名冲突 · Name collision: {name}\n"
                    f"该名称已存在于其他技能层 · Already exists in: {layer_dir}\n"
                    f"请用不同名称，或更新原层技能 · use another name or patch "
                    f"the existing layer's skill"
                )

            try:
                skill_dir.mkdir(parents=True, exist_ok=True)
                skill_md.write_text(content.strip() + "\n", encoding="utf-8")
            except OSError as exc:
                return f"{prefix} ❌ 写入失败 · Write failed: {exc}"

            detail = shadow_note or "published to L2"
            _audit_event(operator, role, action, name, str(skill_md),
                         result="ok", detail=detail)
            msg = f"{prefix} ✅ 已发布到共享层 · Published to shared layer (L2): {name}"
            if shadow_note:
                msg += f"\n⚠️ 注意 · Note: {shadow_note}"
            return msg

        # ── patch ─────────────────────────────────────────────────
        if action == "patch":
            if not _l2_exists(name, l2_dir):
                _audit_event(operator, role, action, name, str(skill_md),
                             result="error", detail="not found in L2")
                return (
                    f"{prefix} ⚠️ 共享层无此技能 · Not published in L2: {name}\n"
                    f"使用 action='create' 发布 · Use action='create' to publish"
                )
            if not content:
                return f"{prefix} patch 需要 content · content required for patch"

            existing = skill_md.read_text(encoding="utf-8")
            updated = existing.rstrip() + "\n\n" + content.strip() + "\n"
            try:
                skill_md.write_text(updated, encoding="utf-8")
            except OSError as exc:
                return f"{prefix} ❌ 写入失败 · Write failed: {exc}"

            _audit_event(operator, role, action, name, str(skill_md),
                         result="ok", detail="patched (appended)")
            return f"{prefix} ✅ 共享技能已更新 · Shared skill patched: {name}"

        # ── archive ───────────────────────────────────────────────
        if action == "archive":
            if not skill_dir.is_dir():
                _audit_event(operator, role, action, name, str(skill_dir),
                             result="error", detail="not found in L2")
                return (
                    f"{prefix} ⚠️ 共享层无此技能 · Not published in L2: {name}"
                )

            archived_dir = Path(l2_dir) / "_archived"
            archived_dir.mkdir(parents=True, exist_ok=True)
            target = archived_dir / name
            if target.exists():
                # 同名旧归档保留 · Keep prior archive with a timestamp suffix
                target = archived_dir / f"{name}.{datetime.now():%Y%m%d-%H%M%S}"
            try:
                shutil.move(str(skill_dir), str(target))
            except OSError as exc:
                return f"{prefix} ❌ 归档失败 · Archive failed: {exc}"

            _audit_event(operator, role, action, name, str(target),
                         result="ok", detail="archived")
            return (
                f"{prefix} ✅ 共享技能已归档 · Skill archived: {name}\n"
                f"归档位置 · Archived to: {target}"
            )

        return f"{prefix} ❌ 未实现 · Unreachable action: {action}"

    return _handler


# ── tool definition for ToolRegistry ────────────────────────────────

SKILL_PUBLISH_TOOL_DEF: dict[str, Any] = {
    "name": "skill_publish",
    "description": (
        "发布/更新共享层公共技能（L2）· Publish shared skills.\n\n"
        "仅限 skill-admin / platform-admin 角色使用；无权限调用会被拒绝且不产生写操作。\n"
        "Restricted to skill-admin / platform-admin roles; unauthorized calls are denied "
        "with no writes performed.\n\n"
        "ACTIONS:\n"
        "- create: 发布新技能（content = 完整 SKILL.md，含 YAML frontmatter："
        "name/description/version/shepherd_category/capability_contract）\n"
        "- patch: 向已有共享技能 SKILL.md 追加一节（非破坏）· append a section\n"
        "- archive: 归档共享技能到 _archived/（回滚通道）· move to _archived/\n\n"
        "每次操作（含拒绝）都会写入审计 · Every operation (including denials) is audited."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "patch", "archive"],
                "description": "操作类型 · Action type",
            },
            "name": {
                "type": "string",
                "description": "技能名称 · Skill name (lowercase letters/digits/hyphens, ≤64)",
            },
            "content": {
                "type": "string",
                "description": "技能内容 · Skill content (create/patch 必填；create 需完整 SKILL.md 含 frontmatter)",
            },
        },
        "required": ["action", "name"],
    },
    "handler": _build_handler(),
}


def create_skill_publish_tool() -> dict[str, Any]:
    """Create the skill_publish tool definition (L2 shared layer)."""
    return dict(SKILL_PUBLISH_TOOL_DEF)
