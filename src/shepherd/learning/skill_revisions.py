"""技能校准与追加式版本记录 · Skill calibration and append-only revisions.

L1 / #105 的后半段：个人 L3 自动生成技能之后，复盘可以按**四个动作**校准它：

  - ``keep``    保留（留一条版本记录，内容不变）
  - ``rewrite`` 改写（重新校验技能仍在本 profile L3，写回**仅限该目录**）
  - ``archive`` 归档（移入本 profile L3 的 ``_archived/``，**不物理删除**）
  - ``merge``   合并（**只能合并本 profile 内的 L3 技能**，保留来源轨迹）

三条不可动摇的边界：

1. 🔴 **每次动作追加一条版本记录**（``skill_revisions`` 表，只增不减、不覆盖历史），
   记录动作 / 时间 / profile / skill / 触发来源 / 复盘 run / 来源候选与证据摘要 /
   变更前后内容摘要（digest）/ 内容快照（回滚用）/ 归档或合并来源轨迹。
2. 🔴 **profile 作用域 fail closed**：所有入口都要显式 ``profile_id``；空 profile
   的读返回空、写与校准抛 :class:`ProfileScopeError`。目标技能只在本 profile 的
   私有 L3 目录里找 —— 别的 profile / L2 共享 / L1 内置的同名技能一律不可见、不可改。
3. 🔴 **不做 L2 团队复盘、不做 L2 晋升审批、不改 handoff（L3）** —— 留待后续卡。
   本模块不删除任何技能文件：归档只是移到 ``_archived/``，回滚本身也追加一条记录。

存储：``memory.db`` 自愈建表（``CREATE TABLE IF NOT EXISTS``，只加不删），
不改 ``memory_schema_max``、不改 ``flow.db`` schema。

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .profile_scope import ProfileScopeError, clean_profile_id

logger = logging.getLogger(__name__)

#: 复盘校准的四个动作 · The only four calibration actions.
CALIBRATION_ACTIONS: tuple[str, ...] = ("keep", "rewrite", "archive", "merge")

#: 版本表允许的全部动作（生成与回滚也各留一条追加记录）.
REVISION_ACTIONS: tuple[str, ...] = ("generate", *CALIBRATION_ACTIONS, "rollback")

#: 归档目录名（与技能装载器 ``_ARCHIVED_SEGMENT`` 同源含义：永不被扫描）.
ARCHIVED_DIR_NAME = "_archived"

#: 技能名规则（与 ``SkillLoader._validate_name`` 同源）.
_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*[a-z0-9]$")

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", re.DOTALL)
_FRONTMATTER_NAME_RE = re.compile(r"^name:\s*(\S+)\s*$", re.MULTILINE)

# ── 自愈 DDL（只加不删）─────────────────────────────────────────────

_SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_revisions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id       TEXT    NOT NULL DEFAULT '',
    skill_name       TEXT    NOT NULL DEFAULT '',
    action           TEXT    NOT NULL,
    source           TEXT    NOT NULL DEFAULT '',
    review_run       TEXT    NOT NULL DEFAULT '',
    candidate_pattern TEXT   NOT NULL DEFAULT '',
    evidence_digest  TEXT    NOT NULL DEFAULT '',
    before_digest    TEXT    NOT NULL DEFAULT '',
    after_digest     TEXT    NOT NULL DEFAULT '',
    content_snapshot TEXT    NOT NULL DEFAULT '',
    detail_json      TEXT    NOT NULL DEFAULT '{}',
    created_at       TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_skill_revisions_profile_skill
    ON skill_revisions(profile_id, skill_name, id);
CREATE TABLE IF NOT EXISTS skill_promotions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id      TEXT    NOT NULL DEFAULT '',
    pattern         TEXT    NOT NULL DEFAULT '',
    skill_name      TEXT    NOT NULL DEFAULT '',
    status          TEXT    NOT NULL DEFAULT '',
    reason          TEXT    NOT NULL DEFAULT '',
    evidence_digest TEXT    NOT NULL DEFAULT '',
    revision_id     INTEGER,
    detail_json     TEXT    NOT NULL DEFAULT '{}',
    created_at      TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_skill_promotions_profile_pattern
    ON skill_promotions(profile_id, pattern, id);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """建表（幂等）· Create revision / promotion tables if missing."""
    conn.executescript(_SCHEMA)


def _connect(db_path: str) -> sqlite3.Connection:
    """Short-lived connection with the repo's usual write-lock tolerance."""
    path = os.path.expanduser(db_path) if db_path else _default_db_path()
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        ensure_schema(conn)
        conn.commit()
    except Exception:  # noqa: BLE001 — 读路径也能先跑；写路径会再次触发建表
        pass
    return conn


def _default_db_path() -> str:
    try:
        from ..paths import get_memory_db_path

        return get_memory_db_path()
    except Exception:  # noqa: BLE001
        return os.path.expanduser("~/.shepherd/data/memory.db")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ── 路径与内容校验 ──────────────────────────────────────────────────


def content_digest(text: str) -> str:
    """内容摘要（sha256 前 16 位）· Short digest of skill content."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def is_valid_skill_name(name: str) -> bool:
    """技能名是否合法（与装载器同一套规则）."""
    if not name or len(name) > 64:
        return False
    if name.startswith("-") or name.endswith("-") or "--" in name:
        return False
    return bool(_SKILL_NAME_RE.match(name))


def resolve_profile_skills_dir(profile_id: str) -> str:
    """本 profile 的私有 L3 技能目录（唯一落点）· The profile's private L3 dir."""
    from ..paths import get_profile_dir

    return os.path.join(get_profile_dir(clean_profile_id(profile_id)), "skills")


def _resolve_l3_dir(profile_id: str, profile_skills_dir: str = "") -> Path:
    """校验落点必须是本 profile 的私有 L3 目录（不接受 L2/共享/别人的目录）.

    Raises:
        ProfileScopeError: 传入的目录不是当前 profile 的 L3 目录。
    """
    canonical = os.path.normpath(os.path.abspath(resolve_profile_skills_dir(profile_id)))
    if not (profile_skills_dir or "").strip():
        return Path(canonical)
    given = os.path.normpath(os.path.abspath(os.path.expanduser(profile_skills_dir)))
    if os.path.realpath(given) != os.path.realpath(canonical):
        raise ProfileScopeError(
            "profile_skills_dir must be the profile's private L3 skills dir"
        )
    return Path(canonical)


def _skill_dir(l3: Path, skill_name: str) -> Path:
    """L3 内的技能目录（名字已校验，再验一次路径不越界）."""
    if not is_valid_skill_name(skill_name):
        raise ValueError(f"invalid skill name: {skill_name!r}")
    target = (l3 / skill_name).resolve()
    root = l3.resolve()
    if os.path.commonpath([str(root), str(target)]) != str(root):
        raise ProfileScopeError(f"skill path escapes profile L3: {skill_name!r}")
    return l3 / skill_name


def _require_profile(profile_id: Any) -> str:
    pid = clean_profile_id(profile_id)
    if not pid:
        raise ProfileScopeError("profile_id is required for skill calibration")
    return pid


def validate_skill_content(content: str, skill_name: str) -> str:
    """校验 SKILL.md 内容能安全写回 · Validate content before write-back.

    Returns:
        空串 = 合法；非空 = 拒绝原因（调用方据此拒绝写回）。
    """
    text = content or ""
    if not text.strip():
        return "empty-content"
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        return "missing-frontmatter"
    name_match = _FRONTMATTER_NAME_RE.search(match.group(1))
    if name_match is None:
        return "missing-name"
    if name_match.group(1).strip().strip("'\"") != skill_name:
        return "name-mismatch"
    return ""


def atomic_write_text(path: Path, content: str) -> None:
    """原子写：同目录临时文件 + fsync + rename · Atomic write in place.

    失败 ⇒ 删掉临时文件、原文件不变（不留半截技能）。
    """
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(parent), prefix=f".{path.name}.tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _strip_frontmatter(text: str) -> str:
    match = _FRONTMATTER_RE.match(text or "")
    if match is None:
        return (text or "").strip()
    return text[match.end():].strip()


# ── 结果类型 ────────────────────────────────────────────────────────


@dataclass
class CalibrationResult:
    """一次校准 / 回滚动作的结果 · Outcome of one calibration action."""

    profile_id: str
    skill_name: str
    action: str
    applied: bool
    revision_id: Optional[int] = None
    reason: str = ""
    before_digest: str = ""
    after_digest: str = ""
    archived_to: str = ""
    merged_sources: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "skill_name": self.skill_name,
            "action": self.action,
            "applied": self.applied,
            "revision_id": self.revision_id,
            "reason": self.reason,
            "before_digest": self.before_digest,
            "after_digest": self.after_digest,
            "archived_to": self.archived_to,
            "merged_sources": list(self.merged_sources),
        }


# ── 追加式写入 ──────────────────────────────────────────────────────


def append_revision(
    *,
    profile_id: str,
    skill_name: str,
    action: str,
    source: str,
    review_run: str = "",
    candidate_pattern: str = "",
    evidence_digest: str = "",
    before_digest: str = "",
    after_digest: str = "",
    content_snapshot: str = "",
    detail: Optional[dict] = None,
    db_path: str = "",
) -> int:
    """追加一条版本记录（只增不改）· Append one revision row.

    Raises:
        ProfileScopeError: 空 profile。
        ValueError: 未知动作 / 空来源。
    """
    pid = _require_profile(profile_id)
    if action not in REVISION_ACTIONS:
        raise ValueError(f"unknown revision action: {action!r}")
    if not (source or "").strip():
        raise ValueError("source is required for a revision record")
    conn = _connect(db_path)
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        cur = conn.execute(
            "INSERT INTO skill_revisions(profile_id, skill_name, action, source,"
            " review_run, candidate_pattern, evidence_digest, before_digest,"
            " after_digest, content_snapshot, detail_json, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                pid,
                str(skill_name or ""),
                action,
                str(source or ""),
                str(review_run or ""),
                str(candidate_pattern or ""),
                str(evidence_digest or ""),
                str(before_digest or ""),
                str(after_digest or ""),
                str(content_snapshot or ""),
                json.dumps(detail or {}, ensure_ascii=False),
                _now(),
            ),
        )
        row_id = cur.lastrowid
        conn.commit()
        return int(row_id) if row_id is not None else 0
    finally:
        conn.close()


def record_promotion_attempt(
    *,
    profile_id: str,
    pattern: str,
    skill_name: str,
    status: str,
    reason: str = "",
    evidence_digest: str = "",
    revision_id: Optional[int] = None,
    detail: Optional[dict] = None,
    db_path: str = "",
) -> int:
    """记录一次候选消费尝试（生成 / 跳过 / 失败）· Append a promotion attempt."""
    pid = clean_profile_id(profile_id)
    if not pid:
        logger.warning("record_promotion_attempt: empty profile_id — refusing write")
        return 0
    conn = _connect(db_path)
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        cur = conn.execute(
            "INSERT INTO skill_promotions(profile_id, pattern, skill_name, status,"
            " reason, evidence_digest, revision_id, detail_json, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (
                pid,
                str(pattern or ""),
                str(skill_name or ""),
                str(status or ""),
                str(reason or ""),
                str(evidence_digest or ""),
                int(revision_id) if revision_id is not None else None,
                json.dumps(detail or {}, ensure_ascii=False),
                _now(),
            ),
        )
        row_id = cur.lastrowid
        conn.commit()
        return int(row_id) if row_id is not None else 0
    finally:
        conn.close()


def pattern_already_generated(
    profile_id: str, pattern: str, *, db_path: str = ""
) -> bool:
    """同一 ``(profile_id, pattern)`` 是否已经生成过技能（幂等台账）."""
    pid = clean_profile_id(profile_id)
    if not pid or not (pattern or "").strip():
        return False
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM skill_promotions WHERE profile_id=? AND pattern=?"
            " AND status='generated' LIMIT 1",
            (pid, str(pattern)),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def list_promotion_attempts(
    profile_id: str, pattern: str = "", *, db_path: str = ""
) -> list[dict[str, Any]]:
    """读候选消费台账（空 profile ⇒ 空列表，fail closed）."""
    pid = clean_profile_id(profile_id)
    if not pid:
        return []
    sql = "SELECT * FROM skill_promotions WHERE profile_id=?"
    args: list[Any] = [pid]
    if pattern:
        sql += " AND pattern=?"
        args.append(pattern)
    sql += " ORDER BY id ASC"
    conn = _connect(db_path)
    try:
        rows = conn.execute(sql, args).fetchall()
    except Exception as exc:  # noqa: BLE001 — 老库缺表等 ⇒ 空
        logger.debug("list_promotion_attempts failed: %s", exc)
        return []
    finally:
        conn.close()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            detail = json.loads(row["detail_json"] or "{}")
        except Exception:  # noqa: BLE001
            detail = {}
        out.append(
            {
                "id": int(row["id"]),
                "profile_id": row["profile_id"],
                "pattern": row["pattern"],
                "skill_name": row["skill_name"],
                "status": row["status"],
                "reason": row["reason"],
                "evidence_digest": row["evidence_digest"],
                "revision_id": row["revision_id"],
                "detail": detail,
                "created_at": row["created_at"],
            }
        )
    return out


def list_revisions(
    profile_id: str,
    skill_name: str = "",
    *,
    db_path: str = "",
) -> list[dict[str, Any]]:
    """读取（本 profile 的）追加式版本记录 · Read revision history.

    空 profile / 空 skill ⇒ 空列表（读路径 fail closed，不返回跨 profile 历史）。
    """
    pid = clean_profile_id(profile_id)
    if not pid or not (skill_name or "").strip():
        return []
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM skill_revisions WHERE profile_id=? AND skill_name=?"
            " ORDER BY id ASC",
            (pid, skill_name),
        ).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("list_revisions failed: %s", exc)
        return []
    finally:
        conn.close()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            detail = json.loads(row["detail_json"] or "{}")
        except Exception:  # noqa: BLE001
            detail = {}
        out.append(
            {
                "id": int(row["id"]),
                "profile_id": row["profile_id"],
                "skill_name": row["skill_name"],
                "action": row["action"],
                "source": row["source"],
                "review_run": row["review_run"],
                "candidate_pattern": row["candidate_pattern"],
                "evidence_digest": row["evidence_digest"],
                "before_digest": row["before_digest"],
                "after_digest": row["after_digest"],
                "content_snapshot": row["content_snapshot"],
                "detail": detail,
                "created_at": row["created_at"],
            }
        )
    return out


# ── 归档辅助 ────────────────────────────────────────────────────────


def _archive_skill_dir(l3: Path, skill_dir: Path, name: str) -> Path:
    """把技能目录移入 ``<l3>/_archived/``（不删除文件；同名旧归档加时间戳）."""
    archived_root = l3 / ARCHIVED_DIR_NAME
    archived_root.mkdir(parents=True, exist_ok=True)
    target = archived_root / name
    if target.exists():
        target = archived_root / f"{name}.{datetime.now():%Y%m%d-%H%M%S}"
    shutil.move(str(skill_dir), str(target))
    return target


def _active_skill_md(l3: Path, skill_name: str) -> Optional[Path]:
    """本 profile L3 的活跃技能 SKILL.md（不存在 / 越界 ⇒ None）."""
    try:
        skill_dir = _skill_dir(l3, skill_name)
    except (ValueError, ProfileScopeError):
        return None
    skill_md = skill_dir / "SKILL.md"
    if not skill_dir.is_dir() or not skill_md.is_file():
        return None
    return skill_md


# ── 复盘校准入口（四动作）───────────────────────────────────────────


def calibrate(
    profile_id: str,
    skill_name: str,
    action: str,
    *,
    source: str,
    review_run: str = "",
    content: str = "",
    merged_sources: Optional[list[str]] = None,
    candidate_pattern: str = "",
    evidence_digest: str = "",
    db_path: str = "",
    profile_skills_dir: str = "",
) -> CalibrationResult:
    """复盘校准的唯一入口（仅四动作：keep/rewrite/archive/merge）.

    Args:
        profile_id: 必填；空 ⇒ :class:`ProfileScopeError`。
        skill_name: 目标技能名（必须在本 profile 私有 L3 中活跃存在）。
        action: ``keep`` | ``rewrite`` | ``archive`` | ``merge``。
        source: 触发来源（复盘 run / owner 显式调用）—— 必填。
        review_run: 复盘 run 标识（可选，写进版本记录）。
        content: ``rewrite`` 的新内容 / ``merge`` 的合并后内容（可选）。
        merged_sources: ``merge`` 的来源技能名列表（必须都在本 profile L3）。
        profile_skills_dir: 可选覆盖，但必须等于本 profile 的 L3 目录，否则拒绝。

    Returns:
        :class:`CalibrationResult`；未落盘（未找到 / 校验失败）时 ``applied=False``。
    """
    pid = _require_profile(profile_id)
    if action not in CALIBRATION_ACTIONS:
        raise ValueError(
            f"unsupported calibration action: {action!r} "
            f"(allowed: {', '.join(CALIBRATION_ACTIONS)})"
        )
    if not (source or "").strip():
        raise ValueError("source is required for skill calibration")
    if not skill_name or not is_valid_skill_name(skill_name):
        return CalibrationResult(
            profile_id=pid, skill_name=str(skill_name or ""), action=action,
            applied=False, reason="invalid-skill-name",
        )
    l3 = _resolve_l3_dir(pid, profile_skills_dir)
    skill_md = _active_skill_md(l3, skill_name)
    if skill_md is None:
        # 只认本 profile L3 的活跃技能：别的 profile / L2 / L1 的同名技能不可见。
        return CalibrationResult(
            profile_id=pid, skill_name=skill_name, action=action,
            applied=False, reason="skill-not-found-in-profile-l3",
        )
    before_content = _read_text(skill_md)
    before_digest = content_digest(before_content)

    if action == "keep":
        rev_id = append_revision(
            profile_id=pid, skill_name=skill_name, action="keep", source=source,
            review_run=review_run, candidate_pattern=candidate_pattern,
            evidence_digest=evidence_digest, before_digest=before_digest,
            after_digest=before_digest, content_snapshot=before_content,
            db_path=db_path,
        )
        return CalibrationResult(
            profile_id=pid, skill_name=skill_name, action=action, applied=True,
            revision_id=rev_id, before_digest=before_digest,
            after_digest=before_digest,
        )

    if action == "rewrite":
        problem = validate_skill_content(content, skill_name)
        if problem:
            return CalibrationResult(
                profile_id=pid, skill_name=skill_name, action=action,
                applied=False, reason=problem, before_digest=before_digest,
            )
        # 重新校验：技能仍在本 profile L3 且写回仅限该目录。
        skill_md = _active_skill_md(l3, skill_name)
        if skill_md is None:
            return CalibrationResult(
                profile_id=pid, skill_name=skill_name, action=action,
                applied=False, reason="skill-not-found-in-profile-l3",
                before_digest=before_digest,
            )
        try:
            atomic_write_text(skill_md, content)
        except OSError as exc:
            return CalibrationResult(
                profile_id=pid, skill_name=skill_name, action=action,
                applied=False, reason=f"write-failed:{exc}",
                before_digest=before_digest,
            )
        after_digest = content_digest(content)
        rev_id = append_revision(
            profile_id=pid, skill_name=skill_name, action="rewrite", source=source,
            review_run=review_run, candidate_pattern=candidate_pattern,
            evidence_digest=evidence_digest, before_digest=before_digest,
            after_digest=after_digest, content_snapshot=content, db_path=db_path,
        )
        return CalibrationResult(
            profile_id=pid, skill_name=skill_name, action=action, applied=True,
            revision_id=rev_id, before_digest=before_digest,
            after_digest=after_digest,
        )

    if action == "archive":
        skill_dir = skill_md.parent
        try:
            archived_to = _archive_skill_dir(l3, skill_dir, skill_name)
        except OSError as exc:
            return CalibrationResult(
                profile_id=pid, skill_name=skill_name, action=action,
                applied=False, reason=f"archive-failed:{exc}",
                before_digest=before_digest,
            )
        rev_id = append_revision(
            profile_id=pid, skill_name=skill_name, action="archive", source=source,
            review_run=review_run, candidate_pattern=candidate_pattern,
            evidence_digest=evidence_digest, before_digest=before_digest,
            after_digest=before_digest, content_snapshot=before_content,
            detail={"archived_to": str(archived_to)}, db_path=db_path,
        )
        return CalibrationResult(
            profile_id=pid, skill_name=skill_name, action=action, applied=True,
            revision_id=rev_id, before_digest=before_digest,
            after_digest=before_digest, archived_to=str(archived_to),
        )

    # action == "merge"
    src_names = [str(s) for s in (merged_sources or []) if str(s).strip()]
    if not src_names:
        return CalibrationResult(
            profile_id=pid, skill_name=skill_name, action=action,
            applied=False, reason="merge-sources-required",
            before_digest=before_digest,
        )
    if skill_name in src_names or len(set(src_names)) != len(src_names):
        return CalibrationResult(
            profile_id=pid, skill_name=skill_name, action=action,
            applied=False, reason="invalid-merge-sources",
            before_digest=before_digest,
        )
    src_mds: dict[str, Path] = {}
    for src in src_names:
        src_md = _active_skill_md(l3, src)
        if src_md is None:
            return CalibrationResult(
                profile_id=pid, skill_name=skill_name, action=action,
                applied=False, reason=f"merge-source-not-in-profile-l3:{src}",
                before_digest=before_digest,
            )
        src_mds[src] = src_md

    src_contents = {name: _read_text(md) for name, md in src_mds.items()}
    if (content or "").strip():
        merged_content = content
        problem = validate_skill_content(merged_content, skill_name)
        if problem:
            return CalibrationResult(
                profile_id=pid, skill_name=skill_name, action=action,
                applied=False, reason=problem, before_digest=before_digest,
            )
    else:
        merged_content = _build_merged_content(
            skill_name, before_content, src_contents,
        )
    # 重新校验目标仍在本 profile L3（与 rewrite 同一条约束）。
    target_md = _active_skill_md(l3, skill_name)
    if target_md is None:
        return CalibrationResult(
            profile_id=pid, skill_name=skill_name, action=action,
            applied=False, reason="skill-not-found-in-profile-l3",
            before_digest=before_digest,
        )
    try:
        atomic_write_text(target_md, merged_content)
    except OSError as exc:
        return CalibrationResult(
            profile_id=pid, skill_name=skill_name, action=action,
            applied=False, reason=f"write-failed:{exc}",
            before_digest=before_digest,
        )

    source_trace: list[dict[str, Any]] = []
    for src in src_names:
        archived_to = _archive_skill_dir(l3, src_mds[src].parent, src)
        source_trace.append(
            {
                "name": src,
                "digest": content_digest(src_contents[src]),
                "archived_to": str(archived_to),
            }
        )
    after_digest = content_digest(merged_content)
    merge_rev = append_revision(
        profile_id=pid, skill_name=skill_name, action="merge", source=source,
        review_run=review_run, candidate_pattern=candidate_pattern,
        evidence_digest=evidence_digest, before_digest=before_digest,
        after_digest=after_digest, content_snapshot=merged_content,
        detail={"merged_sources": source_trace}, db_path=db_path,
    )
    for entry in source_trace:
        append_revision(
            profile_id=pid, skill_name=entry["name"], action="archive",
            source=source, review_run=review_run, candidate_pattern=candidate_pattern,
            evidence_digest=evidence_digest,
            before_digest=entry["digest"], after_digest=entry["digest"],
            content_snapshot=src_contents[entry["name"]],
            detail={
                "merged_into": skill_name,
                "merged_into_revision": merge_rev,
                "archived_to": entry["archived_to"],
            },
            db_path=db_path,
        )
    return CalibrationResult(
        profile_id=pid, skill_name=skill_name, action=action, applied=True,
        revision_id=merge_rev, before_digest=before_digest,
        after_digest=after_digest, merged_sources=src_names,
    )


def _build_merged_content(
    skill_name: str, base_content: str, sources: dict[str, str],
) -> str:
    """把来源技能的正文附到目标技能末尾，并留下来源轨迹."""
    parts = [base_content.rstrip()]
    for src_name, src_content in sources.items():
        digest = content_digest(src_content)
        body = _strip_frontmatter(src_content)
        parts.append(
            f"\n\n---\n\n## 合并来源 · Merged from `{src_name}`\n\n"
            f"> 来源技能 `{src_name}`（内容摘要 `{digest}`）已归档保留，"
            f"本处保留其正文以便继续使用。\n\n{body}\n"
        )
    return "".join(parts).rstrip() + "\n"


def apply_calibration_decisions(
    profile_id: str,
    decisions: list[dict[str, Any]],
    *,
    source: str,
    review_run: str = "",
    db_path: str = "",
    profile_skills_dir: str = "",
) -> list[CalibrationResult]:
    """供复盘批量调用的校准入口 · Batch calibration entry for a review run.

    每条 decision 形如 ``{"skill_name": ..., "action": ..., "content": ...,
    "merged_sources": [...]}``。单条失败不影响其余条目（错误写进结果 reason）。
    """
    pid = _require_profile(profile_id)
    results: list[CalibrationResult] = []
    for item in decisions or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("skill_name") or item.get("skill") or "")
        action = str(item.get("action") or "")
        try:
            result = calibrate(
                pid,
                name,
                action,
                source=source,
                review_run=review_run,
                content=str(item.get("content") or ""),
                merged_sources=item.get("merged_sources"),
                candidate_pattern=str(item.get("candidate_pattern") or ""),
                evidence_digest=str(item.get("evidence_digest") or ""),
                db_path=db_path,
                profile_skills_dir=profile_skills_dir,
            )
        except Exception as exc:  # noqa: BLE001 — 单条拒绝不拖垮整批
            result = CalibrationResult(
                profile_id=pid, skill_name=name, action=action,
                applied=False, reason=f"{type(exc).__name__}: {exc}",
            )
        results.append(result)
    return results


# ── 回滚 ────────────────────────────────────────────────────────────


def rollback(
    profile_id: str,
    skill_name: str,
    *,
    source: str,
    review_run: str = "",
    target_revision_id: Optional[int] = None,
    db_path: str = "",
    profile_skills_dir: str = "",
) -> CalibrationResult:
    """回滚到上一版（追加记录，不物理删除）· Roll back to the previous revision.

    默认回滚到「最新一条版本记录的前一条」（按 id 顺序）；也可用
    *target_revision_id* 显式指定要恢复的历史版本。回滚只写回本 profile L3 目录，
    并且本身追加一条 ``action='rollback'`` 的版本记录（不修改、不删除历史行）。
    """
    pid = _require_profile(profile_id)
    if not (source or "").strip():
        raise ValueError("source is required for skill rollback")
    if not skill_name or not is_valid_skill_name(skill_name):
        return CalibrationResult(
            profile_id=pid, skill_name=str(skill_name or ""), action="rollback",
            applied=False, reason="invalid-skill-name",
        )
    l3 = _resolve_l3_dir(pid, profile_skills_dir)
    revisions = list_revisions(pid, skill_name, db_path=db_path)
    if not revisions:
        return CalibrationResult(
            profile_id=pid, skill_name=skill_name, action="rollback",
            applied=False, reason="no-revisions",
        )

    if target_revision_id is not None:
        prev = next(
            (r for r in revisions if r["id"] == int(target_revision_id)), None
        )
        if prev is None:
            return CalibrationResult(
                profile_id=pid, skill_name=skill_name, action="rollback",
                applied=False, reason="revision-not-found",
            )
    else:
        # 「上一版」= 最近一条与**当前磁盘内容不同**的版本快照：
        #   - generate C1 → rewrite C2：当前 C2 ⇒ 恢复到 C1
        #   - archive（当前文件不在活跃目录）：恢复归档前的快照
        #   - 只有 keep / 快照与当前一致：没有可回滚的上一版
        skill_md_probe = _skill_dir(l3, skill_name) / "SKILL.md"
        current_digest = content_digest(_read_text(skill_md_probe))
        prev = None
        for candidate_rev in reversed(revisions):
            snapshot = candidate_rev.get("content_snapshot") or ""
            if not snapshot.strip():
                continue
            if content_digest(snapshot) != current_digest:
                prev = candidate_rev
                break
        if prev is None:
            return CalibrationResult(
                profile_id=pid, skill_name=skill_name, action="rollback",
                applied=False, reason="no-previous-revision",
            )

    restore_content = prev.get("content_snapshot") or ""
    if not restore_content.strip():
        return CalibrationResult(
            profile_id=pid, skill_name=skill_name, action="rollback",
            applied=False, reason="revision-has-no-snapshot",
        )
    try:
        skill_dir = _skill_dir(l3, skill_name)
        skill_md = skill_dir / "SKILL.md"
    except (ValueError, ProfileScopeError) as exc:
        return CalibrationResult(
            profile_id=pid, skill_name=skill_name, action="rollback",
            applied=False, reason=str(exc),
        )
    before_digest = content_digest(_read_text(skill_md))
    try:
        atomic_write_text(skill_md, restore_content)
    except OSError as exc:
        return CalibrationResult(
            profile_id=pid, skill_name=skill_name, action="rollback",
            applied=False, reason=f"write-failed:{exc}", before_digest=before_digest,
        )
    after_digest = content_digest(restore_content)
    rev_id = append_revision(
        profile_id=pid, skill_name=skill_name, action="rollback", source=source,
        review_run=review_run, before_digest=before_digest,
        after_digest=after_digest, content_snapshot=restore_content,
        detail={
            "restored_from_revision": prev["id"],
            "restored_from_action": prev["action"],
        },
        db_path=db_path,
    )
    return CalibrationResult(
        profile_id=pid, skill_name=skill_name, action="rollback", applied=True,
        revision_id=rev_id, before_digest=before_digest, after_digest=after_digest,
    )
