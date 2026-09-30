"""skill — 技能工具（单工具五动作）· The skill tool (one tool, five actions).

合并史 · Merge history: ``skill_view`` + ``skills_list`` + ``skill_publish`` 三工具
合并为 ``skill``（依据 docs/design/tool-system.md §3.4 判据 1：五动作**全部非审批**
⇒ 风险同档 ⇒ 合）。**旧名不保留别名**：模型侧只暴露 ``skill``。

Actions:
  - view    — 加载某个技能的 SKILL.md 全文（L3 实例 → L2 共享 → L1 内置）
  - list    — 列出技能集（按 L3 → L2 → L1 全层发现，**按目录名**跨层同名去重），
              只给 name + description + triggers，不加载全文
  - create  — 发布新技能到共享层（L2）
  - patch   — 向已有共享技能追加一节（非破坏）
  - archive — 归档共享技能到 ``_archived/``（回滚通道）

Layers: L3 (profile-specific) → L2 (shared, ``$SHEPHERD_HOME/skills``) → L1 (builtin
+ engine main). Empty / non-existent directories are skipped; the first layer that
contains the skill wins.

Role gate (design: SelfGuard role model) — ``create`` / ``patch`` / ``archive`` only:
  - Only profiles with role platform-admin / skill-admin may publish.
  - Standard profiles are denied before any file or audit-write happens.
  - Every publishing operation (and every denial) is recorded in audit.db's
    ``skill_publish_events`` table（表名保留原名：审计数据连续性，不随工具改名而迁移）.
  - Reads (``view`` / ``list``) have no gate.

设计 · Design: docs/design/tool-system.md §3.4（合并判据）· §5.2（动作级文案与图标）
"""

from __future__ import annotations

from .tool_policy import CLASS_EXECUTE, CLASS_READ, RISK_READ_ONLY, RISK_RISKY_WRITE, declare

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

#: 统一回执前缀（旧三工具各有一套前缀，合并后收口成一个）· One prefix, not three.
_PREFIX = "[skill]"

#: 动作集合 · The five actions.
SKILL_ACTIONS: tuple[str, ...] = ("view", "list", "create", "patch", "archive")

#: 发布类动作（角色门禁覆盖它们）· Publishing actions (role-gated).
PUBLISH_ACTIONS: frozenset[str] = frozenset({"create", "patch", "archive"})

#: 读取类动作（无门禁）· Read actions (ungated).
READ_ACTIONS: frozenset[str] = frozenset({"view", "list"})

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


# ── 读：view / list ─────────────────────────────────────────────────

# 当前运行身份 profile · Current runtime profile id.
# 收敛到 roles.py 的**单一出口**：``SHEPHERD_PROFILE`` 只在 roles 层读一次，
# 其余模块一律转调（原先本模块自己 ``os.environ.get("SHEPHERD_PROFILE", "muyangren")``，
# 与 gateway / 归因口径各写一份 —— 显式声明空串时两处行为还会漂移）。
def _current_profile() -> str:
    return current_profile_id()


def _skill_search_candidates(profile_id: str) -> list[str]:
    """非空候选技能目录（L3 → L2 → L1 builtin → L1 main）。

    Non-empty candidate skill dirs (L3 → L2 → L1 builtin → L1 main).
    空目录 / 不存在目录直接跳过 · Skip empty or missing directories.
    """
    return [
        d for d in resolve_skill_dirs(profile_id)
        if d and os.path.isdir(d) and any(os.scandir(d))
    ]


async def _view(
    name: str,
    *,
    skills_dir_override: str = "",
) -> str:
    """加载某个技能的 SKILL.md 全文 · Load the full SKILL.md content for a skill.

    Args:
        name: The skill name (must match the skill directory name).
        skills_dir_override: 测试专用 · Test-only candidate-dir override.
    """
    if not name:
        return f"{_PREFIX} Missing required parameter: name"

    # 显式 override 用于测试 · Explicit override for tests
    if skills_dir_override:
        candidates = [skills_dir_override]
    else:
        candidates = _skill_search_candidates(_current_profile())

    skill_md: Optional[Path] = None
    for directory in candidates:
        if not directory:
            continue
        path = Path(directory).expanduser().resolve()
        if not path.is_dir():
            continue

        # 直接子目录命中 · Direct child dir match
        skill_dir = path / name
        if skill_dir.is_dir():
            candidate_md = skill_dir / "SKILL.md"
            if candidate_md.is_file():
                skill_md = candidate_md
                break

        # 递归搜索嵌套技能 · Recursive search for nested skills
        if skill_md is None:
            for root, dirs, files in os.walk(str(path)):
                if name in dirs:
                    candidate = Path(root) / name / "SKILL.md"
                    if candidate.is_file():
                        skill_md = candidate
                        break
            if skill_md:
                break

    if skill_md is None:
        return f"{_PREFIX} Skill not found: {name}"

    try:
        content = skill_md.read_text(encoding="utf-8")
    except Exception as e:
        return f"{_PREFIX} Error reading {skill_md}: {e}"

    # Truncate very long skills to ~8000 chars to avoid blowing context
    if len(content) > 10000:
        content = content[:8000] + "\n\n...(truncated, use read_file for full content)"

    return f"# Skill: {name}\n\n{content}"


async def _list(*, directory: str = "") -> str:
    """列出技能集 · Index every available skill across the layer stack.

    Each entry includes:
      - name        — frontmatter ``name``（**展示名** · display name）
      - description — from SKILL.md frontmatter; YAML folded blocks included
      - triggers    — 触发条件，取**声明**而非叙述：优先结构化
        ``process_contract.triggers.patterns``（引擎注册的那份），
        无声明时回落正文 ``Use when`` / ``When to use`` 老式写法
        · trigger conditions, from the declared contract first, legacy body prose second

    去重键 = **目录名**（判据 A）· Dedupe key is the **directory** name: 技能在系统
    里的身份就是目录 —— ``view`` 按 ``path / name`` + 递归 ``name in dirs`` 寻址，
    ``create`` / ``patch`` / ``archive`` 同样落目录。frontmatter ``name`` 只是展示名，
    **不参与去重**（混用会让「A 的展示名恰好等于 B 的目录名」把 B 整条吞掉）。

    - **同层**内目录名不会重名（文件系统保证）⇒ 同层无需去重；
    - **跨层**同名 ⇒ **先见者胜**（高优先层胜出：L3 遮蔽 L2，L2 遮蔽 L1），
      与 ``view`` 的逐层查找语义一致；
    - 展示名 ≠ 目录名 ⇒ 索引补标目录名 ``- **name** (dir: foo-bar): …``，
      否则会出现「列得出来、``view`` 不到」的假条目。

    Args:
        directory: 显式单目录覆盖（测试 / 明确只要一个目录时用）。
            缺省 ⇒ 扫**全层** L3 → L2 → L1（``resolve_skill_dirs``），
            空目录 / 不存在目录跳过。
    """
    if directory:
        only = Path(directory).expanduser()
        if not only.is_dir():
            return f"{_PREFIX} Directory not found: {only}"
        candidates = [directory]
    else:
        candidates = _skill_search_candidates(_current_profile())

    if not candidates:
        return f"{_PREFIX} No SKILL.md files found in skill layers"

    entries: list[dict[str, str]] = []
    seen: set[str] = set()  # 已出过的技能标识 = **目录名**（唯一稳定键）
    for layer in candidates:
        path = Path(layer).expanduser()
        if not path.is_dir():
            continue
        for skill_dir in sorted(path.iterdir(), key=lambda p: p.name):
            dir_name = skill_dir.name
            if not skill_dir.is_dir() or dir_name in seen:
                continue
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.is_file():
                continue

            try:
                display_name, desc, triggers = _parse_skill_md(skill_md)
            except Exception:
                display_name = dir_name
                desc = "(parse error)"
                triggers = ""

            seen.add(dir_name)
            entries.append({
                "dir": dir_name,
                "name": display_name,
                "description": desc,
                "triggers": triggers,
            })

    if not entries:
        return f"{_PREFIX} No SKILL.md files found in skill layers"

    lines = ["# Skills Index", ""]
    for e in sorted(entries, key=lambda x: (x["dir"], x["name"])):
        label = f"- **{e['name']}**"
        if e["name"] != e["dir"]:
            # 展示名 ≠ 目录名：补标寻址键，否则列出来的条目 `view` 不到
            label += f" (dir: {e['dir']})"
        lines.append(f"{label}: {e['description']}")
        if e["triggers"]:
            lines.append(f"  Triggers: {e['triggers']}")

    return "\n".join(lines)


def _collapse(text: str) -> str:
    """折叠空白 · Collapse all whitespace runs into single spaces."""
    return " ".join(text.split())


#: YAML 块标量指示符 · Block scalar indicator characters.
#: ``description:`` 后面若写的是 ``>`` / ``|`` / ``>-`` / ``|-`` / ``>+`` / ``|+`` /
#: ``>2`` / ``|2-`` …（首个字符 ``>`` / ``|``，其余只由指示符字符组成），逐行正则
#: 拿到的就是**指示符本身** —— 那不是描述。判据取「整串只由指示符字符组成」而**不是**
#: 「首字符是 ``>``」：``description: > 2 年经验`` 这类正常单行描述不能被误伤。
_BLOCK_SCALAR_RE = re.compile(r"[>|][>|+\-0-9]*")


def _legacy_description(text: str) -> str:
    """无 frontmatter 描述时的逐行回落 · Legacy single-line description fallback.

    块标量指示符不算描述 ⇒ 回落为 ``(no description)``（判据 B）。否则索引里会出现
    「这个技能是干什么的」= ``>`` 的退化条目 —— 技能契约恰好普遍使用折叠块。
    """
    m = re.search(r"^description:\s*(.+)$", text, re.MULTILINE)
    if not m:
        return "(no description)"
    value = m.group(1).strip()
    if _BLOCK_SCALAR_RE.fullmatch(value):
        return "(no description)"
    return value


#: 行首装饰 · leading markdown decoration (heading / list / quote markers, bold).
#: 用于判定「这一行本身就是触发行」——句中提及不算。
_LEGACY_LINE_PREFIX = (
    r"^[ \t]*(?:(?:#{1,6}|[>*+-]|\d+[.)])[ \t]+)*[ \t]*(?:\*\*)?"
)

#: 正文老式触发词写法 · Legacy in-body trigger line.
#: 只对**没有**结构化 ``process_contract.triggers`` 声明的技能生效，且要求关键字
#: **位于行首**（允许标题/列表/引用/粗体前缀）—— 判据是「这行是声明」而不是
#: 「这行提到过这个词」：叙述句（``Old format with `triggers`, …``、
#: ``… and when to use it.``）里的提及不是触发条件。
#: 分隔符只吃**同行**空白（``[ \t]``）—— 用 ``\s*`` 会跨行吞掉下一行的
#: ``- id: main``，把 YAML 结构当触发词渲染出来。
_LEGACY_TRIGGER_RE = re.compile(
    _LEGACY_LINE_PREFIX
    + r"(?:Use when|When to use|Triggers)(?:\*\*)?[ \t]*:?[ \t]*(.+)$",
    re.MULTILINE | re.IGNORECASE,
)

#: 触发组缺省优先级 · Default priority for a trigger group that omits ``priority``.
_TRIGGER_PRIORITY_DEFAULT = 0


def _contract_triggers(fm: dict) -> list[str]:
    """结构化触发词 · Authoritative triggers from ``process_contract.triggers``.

    **语义判据**：``process_contract.triggers`` 才是引擎真正注册的触发来源
    （``FlowScanner.validate`` 读的就是它，见 ``skills/flow_scanner.py``）——
    技能索引要答「什么话能触发这个技能」，就该读这份声明，而不是在正文里
    模糊匹配 ``triggers`` 这个词（正文里的同名词是**叙述**，不是**声明**）。

    每组 ``{id, patterns, priority}`` 的 ``patterns`` 即触发词；组间按
    ``priority`` **降序**（高优先级先匹配 ⇒ 先展示），同优先级保持声明顺序，
    pattern 去重保序。

    Returns:
        触发词列表；未声明结构化 triggers ⇒ ``[]``（调用方回落正文老式写法）。
    """
    contract = fm.get("process_contract")
    if not isinstance(contract, dict):
        return []
    groups = contract.get("triggers")
    if isinstance(groups, dict):  # 单组速记 · single-group shorthand
        groups = [groups]
    if not isinstance(groups, list):
        return []

    ordered: list[tuple[int, int, list[str]]] = []
    for idx, group in enumerate(groups):
        if isinstance(group, dict):
            patterns, priority = group.get("patterns"), group.get("priority")
        else:  # 裸列表速记 · bare-list shorthand
            patterns, priority = group, None
        if isinstance(patterns, str):
            patterns = [patterns]
        if not isinstance(patterns, list):
            continue
        cleaned = [str(p).strip() for p in patterns if str(p).strip()]
        if not cleaned:
            continue
        if isinstance(priority, bool) or not isinstance(priority, int):
            priority = _TRIGGER_PRIORITY_DEFAULT
        ordered.append((-priority, idx, cleaned))

    ordered.sort(key=lambda item: (item[0], item[1]))

    triggers: list[str] = []
    seen: set[str] = set()
    for _neg_priority, _idx, patterns in ordered:
        for pattern in patterns:
            if pattern not in seen:
                seen.add(pattern)
                triggers.append(pattern)
    return triggers


def _legacy_triggers(text: str) -> list[str]:
    """正文老式触发词 · Legacy in-body trigger lines (``Use when`` / ``When to use``).

    供**未声明**结构化 triggers 的技能回落（老式技能把触发说明写在正文里）。
    两条判据：
      - 关键字须在**行首**（允许 ``##`` / ``-`` / ``>`` / ``**`` 前缀）——句中
        提及``triggers``的那种句子是叙述，不是触发条件；
      - 冒号后必须有内容（``## Triggers`` 这类空标题行不算触发词）。
    """
    return [
        m.group(1).strip()
        for m in _LEGACY_TRIGGER_RE.finditer(text)
        if m.group(1).strip()
    ]


def _parse_skill_md(filepath: Path) -> tuple[str, str, str]:
    """Extract name, description, and triggers from a SKILL.md file.

    解析走 :func:`_split_skill_doc`（YAML）而不是逐行正则 —— ``description: >`` /
    ``|`` 这类**折叠块**用 ``^description:\\s*(.+)$`` 只能拿到 ``>`` 本身
    （或首行），YAML 解析才拿得到完整文本；技能索引里「这个技能是干什么的」
    正是靠这段描述。

    triggers 同理取**声明**而非**叙述**（两级）：
      1. 结构化 ``process_contract.triggers.patterns`` —— 引擎注册的那份；
      2. 无声明时回落正文老式写法，且扫描范围限正文（不含 frontmatter）。

    Returns:
        (name, description, triggers_string)
    """
    text = filepath.read_text(encoding="utf-8")
    frontmatter, body = _split_skill_doc(text)
    fm = frontmatter or {}

    # name：frontmatter 优先，缺失回落目录名
    name = str(fm.get("name") or "").strip() or filepath.parent.name

    # description：frontmatter（含折叠块）优先，缺失回落老式单行写法
    description = _collapse(str(fm.get("description") or "")) or _legacy_description(text)

    # triggers：结构化声明优先；无声明才回落正文老式写法。
    # 扫描范围用 body（无 frontmatter 时 _split_skill_doc 原样返回全文）——
    # 否则 frontmatter 的 `triggers:` 键名本身就会被当成触发词。
    triggers = _contract_triggers(fm) or _legacy_triggers(body)

    return name, description, "; ".join(triggers)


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
    """记录一次发布操作 · Record one publishing operation.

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


# ── 写：create / patch / archive（角色门禁）─────────────────────────

async def _publish(
    action: str,
    name: str,
    content: str,
    *,
    l2_override: str = "",
) -> str:
    """发布 / 更新共享层技能 · Publish or update a shared (L2) skill.

    Args:
        action: create | patch | archive
        name: Skill name (lowercase, hyphens, ≤64 chars)
        content: Skill content:
            - create: full SKILL.md (YAML frontmatter + body)
            - patch:  section text appended to the existing SKILL.md
        l2_override: 测试专用 · Test-only override of the L2 dir.
    """
    operator = current_profile_id()
    role = get_profile_role(operator)
    l2_dir = l2_override or get_user_skills_dir()

    action = (action or "").strip().lower()
    name = (name or "").strip().lower()

    # ── 角色门禁 · Role gate（deny 前不写任何文件，审计留痕）──
    if not can_publish_skills(operator):
        _audit_event(
            operator, role, action or "unknown", name, l2_dir,
            result="denied", detail="role gate: no publish permission",
        )
        return (
            f"{_PREFIX} ❌ 无发布权限 · Publish permission denied\n"
            f"requires {ROLE_SKILL_ADMIN} or {ROLE_PLATFORM_ADMIN} role · "
            f"当前 role: {_describe_role(role)}\n"
            f"未执行任何写操作 · No writes performed"
        )

    if not name:
        return f"{_PREFIX} name 不能为空 · name is required"
    if not _valid_name(name):
        return (
            f"{_PREFIX} ❌ 非法技能名 · Invalid skill name: {name}\n"
            f"要求小写字母/数字/连字符，≤{_MAX_NAME_LEN} 字符 · "
            f"lowercase letters/digits/hyphens, ≤{_MAX_NAME_LEN} chars"
        )
    if action not in PUBLISH_ACTIONS:
        return f"{_PREFIX} ❌ 无效 action · Invalid action: '{action}'"

    if not l2_dir:
        return f"{_PREFIX} 技能目录不可用 · Skills directory unavailable"

    skill_dir = Path(l2_dir) / name
    skill_md = skill_dir / "SKILL.md"

    # ── create ────────────────────────────────────────────────
    if action == "create":
        if _l2_exists(name, l2_dir):
            _audit_event(operator, role, action, name, str(skill_md),
                         result="error", detail="already exists in L2")
            return (
                f"{_PREFIX} ⚠️ 共享层已有同名技能 · Already published: {name}\n"
                f"使用 action='patch' 更新 · Use action='patch' to update"
            )
        if not content:
            return f"{_PREFIX} create 需要 content · content required for create"

        fm, body = _split_skill_doc(content)
        if fm is None:
            return (
                f"{_PREFIX} ❌ content 需含 YAML frontmatter · content must "
                f"start with a YAML frontmatter block (---\\nname: ...\\n---)"
            )
        fm_name = str(fm.get("name", "")).strip().lower()
        if fm_name != name:
            return (
                f"{_PREFIX} ❌ frontmatter name 与参数不一致 · frontmatter name "
                f"'{fm_name}' does not match '{name}'"
            )
        if not fm.get("description"):
            return (
                f"{_PREFIX} ❌ frontmatter 缺少 description · "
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
                f"{_PREFIX} ❌ 技能重名冲突 · Name collision: {name}\n"
                f"该名称已存在于其他技能层 · Already exists in: {layer_dir}\n"
                f"请用不同名称，或更新原层技能 · use another name or patch "
                f"the existing layer's skill"
            )

        try:
            skill_dir.mkdir(parents=True, exist_ok=True)
            skill_md.write_text(content.strip() + "\n", encoding="utf-8")
        except OSError as exc:
            return f"{_PREFIX} ❌ 写入失败 · Write failed: {exc}"

        detail = shadow_note or "published to L2"
        _audit_event(operator, role, action, name, str(skill_md),
                     result="ok", detail=detail)
        msg = f"{_PREFIX} ✅ 已发布到共享层 · Published to shared layer (L2): {name}"
        if shadow_note:
            msg += f"\n⚠️ 注意 · Note: {shadow_note}"
        return msg

    # ── patch ─────────────────────────────────────────────────
    if action == "patch":
        if not _l2_exists(name, l2_dir):
            _audit_event(operator, role, action, name, str(skill_md),
                         result="error", detail="not found in L2")
            return (
                f"{_PREFIX} ⚠️ 共享层无此技能 · Not published in L2: {name}\n"
                f"使用 action='create' 发布 · Use action='create' to publish"
            )
        if not content:
            return f"{_PREFIX} patch 需要 content · content required for patch"

        existing = skill_md.read_text(encoding="utf-8")
        updated = existing.rstrip() + "\n\n" + content.strip() + "\n"
        try:
            skill_md.write_text(updated, encoding="utf-8")
        except OSError as exc:
            return f"{_PREFIX} ❌ 写入失败 · Write failed: {exc}"

        _audit_event(operator, role, action, name, str(skill_md),
                     result="ok", detail="patched (appended)")
        return f"{_PREFIX} ✅ 共享技能已更新 · Shared skill patched: {name}"

    # ── archive ───────────────────────────────────────────────
    if action == "archive":
        if not skill_dir.is_dir():
            _audit_event(operator, role, action, name, str(skill_dir),
                         result="error", detail="not found in L2")
            return (
                f"{_PREFIX} ⚠️ 共享层无此技能 · Not published in L2: {name}"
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
            return f"{_PREFIX} ❌ 归档失败 · Archive failed: {exc}"

        _audit_event(operator, role, action, name, str(target),
                     result="ok", detail="archived")
        return (
            f"{_PREFIX} ✅ 共享技能已归档 · Skill archived: {name}\n"
            f"归档位置 · Archived to: {target}"
        )

    return f"{_PREFIX} ❌ 未实现 · Unreachable action: {action}"


# ── 工具面：一个 handler 按 args["action"] 分支 ─────────────────────

async def skill_handler(
    action: str = "",
    name: str = "",
    content: str = "",
    *,
    _skills_dir_override: str = "",
    _l2_override: str = "",
    **kwargs: Any,
) -> str:
    """技能工具入口 · The single entry point of the ``skill`` tool.

    Args:
        action: view | list | create | patch | archive
        name: Skill name (view / create / patch / archive 必填 · required)
        content: create 需完整 SKILL.md（含 YAML frontmatter）；patch 为追加节
        _skills_dir_override: 测试专用 · Test-only candidate-dir override
            （view 的候选目录 / list 的单目录）。
        _l2_override: 测试专用 · Test-only L2 dir override (create/patch/archive)
    """
    action = (action or "").strip().lower()

    if action == "view":
        return await _view(name, skills_dir_override=_skills_dir_override)
    if action == "list":
        # 默认**不**再落相对路径 "skills"（旧 skills_list 的残留参数 → cwd 下必失败）：
        # 缺省扫 resolve_skill_dirs 全层，见 _list。
        return await _list(directory=_skills_dir_override)
    if action in PUBLISH_ACTIONS:
        return await _publish(action, name, content, l2_override=_l2_override)

    if not action:
        return (
            f"{_PREFIX} ❌ 缺少 action · action is required"
            f"（{' / '.join(SKILL_ACTIONS)}）"
        )
    return (
        f"{_PREFIX} ❌ 无效 action · Invalid action: '{action}'"
        f"（{' / '.join(SKILL_ACTIONS)}）"
    )


# ── tool definition for ToolRegistry ────────────────────────────────

SKILL_TOOL_DEF: dict[str, Any] = {
    "name": "skill",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 五个动作风险**不同档**（读 view/list vs 共享层发布 create/patch/archive）。
    # 🔴 汇总回合里五个**都不给** —— 读动作一并失去是**刻意的保守口径**
    #    （收窄回合的工作是收敛 + 汇报，不需要读技能；要放开读另说，见 §5.2）。
    #    合并工具**能**按动作分档，靠的就是本声明看得见动作。
    "policy": declare(
        tool="skill",
        action_param="action",
        hint="read-or-publish-skill",
        actions={
            "view": {"risk": RISK_READ_ONLY, "summary_turn": False, "class": CLASS_READ},
            "list": {"risk": RISK_READ_ONLY, "summary_turn": False, "class": CLASS_READ},
            "create": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "patch": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "archive": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
        },
    ),
    "description": (
        "读写技能集 · Read and write the skill set (one tool, five actions).\n\n"
        "ACTIONS:\n"
        "- view: 加载某个技能的 SKILL.md 全文（按 L3 实例 → L2 共享 → L1 内置"
        " 逐层查找）· load one skill's full text\n"
        "- list: 列出技能集（按 L3 实例 → L2 共享 → L1 内置全层发现，**按目录名**"
        " 跨层同名去重：高优先层胜出；展示名与目录名不同时补标 (dir: …)，只给名称"
        " + 描述 + 触发条件），不加载全文 · "
        "index every available skill\n"
        "- create: 新建技能并发布到共享层（content = 完整 SKILL.md，含 "
        "name/description 等 YAML frontmatter）· publish a new shared skill\n"
        "- patch: 向已有共享技能 SKILL.md 追加一节（非破坏）· append a section "
        "to an existing shared skill\n"
        "- archive: 归档共享技能到 _archived/（回滚通道）· archive a shared skill\n\n"
        "create / patch / archive 仅限 skill-admin / platform-admin 角色，"
        "standard 调用会被拒绝且不产生写操作；view / list 无门禁。\n"
        "create / patch / archive are restricted to skill-admin / platform-admin; "
        "unauthorized calls are denied with no writes performed. "
        "Every publishing operation (including denials) is audited."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(SKILL_ACTIONS),
                "description": (
                    "操作类型 · Action: view / list / create / patch / archive"
                ),
            },
            "name": {
                "type": "string",
                "description": (
                    "技能名称 · Skill name (lowercase letters/digits/hyphens, ≤64)。"
                    "view / create / patch / archive 必填 · required unless list"
                ),
            },
            "content": {
                "type": "string",
                "description": (
                    "技能内容 · Skill content（create 需完整 SKILL.md 含 frontmatter；"
                    "patch 为追加节 · create: full SKILL.md; patch: section to append）"
                ),
            },
        },
        "required": ["action"],
    },
    "handler": skill_handler,
}


def create_skill_tool() -> dict[str, Any]:
    """Create the skill tool definition · 返回 skill 工具定义（副本）."""
    return dict(SKILL_TOOL_DEF)
