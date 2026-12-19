"""团队复盘 scope · Team-scope learning review（同一 review 执行体）。

0.3.1 / L2：学习复盘分为两类作用域，**同一个 review 执行体、同一套复盘配置真源**：

  - ``scope=personal`` —— 既有个人复盘（per-profile，逐字不变）；
  - ``scope=team``     —— 团队复盘：**只在显式配置的 controller profile 上执行**，
    按天最多一次，产出团队级报告（共享资产盘点 / 共享技能异常 / 团队级建议 /
    待审批晋升提名摘要）。

硬边界（docs/design/learning-loop.md §6.6）:

1. 🔴 **仅 controller 可执行**：非主控 profile 调用 team scope ⇒
   :class:`TeamScopeError`（fail closed）并留一条拒痕
   （``learning_events`` 的 ``team_review_scope_audit`` 行）。
2. 🔴 **只读团队级共享资产 / 聚合 / 显式提名**：共享 L2 技能目录、团队审计
   （本模块自己的 ``team_review`` 行）、显式晋升提名元数据（``skill_promotion``）。
   **绝不读取**任何 profile 的私有记忆、私有会话、私有 L3 技能或私有复盘收件箱。
3. 🔴 **结论只进 controller 的 review-insight 收件箱 + 团队审计记录**：
   不群发给其他 profile，不修改其他 profile 的收件箱/记忆/技能。
4. 🔴 **按天最多一次**：同一自然日重复 tick 不重复执行 / 不重复投递；跨日可补一次
   （不按漏跑天数补多轮）；``deployment.learning_review.team.interval_hours`` 为
   最小间隔约束（缺省 24）。
5. 🔴 **无实质发现明确输出「无」并静默不投递**（避免定时噪音）。
6. 🔴 **关闭即回到 personal-only**：``team.enabled: false`` ⇒ 不执行、不写入。
7. 🔴 **永不自动晋升**：本模块只读待审批提名摘要，不创建晋升、不审批。

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .profile_scope import clean_profile_id

logger = logging.getLogger(__name__)

# ── 作用域取值 · Review scope values ─────────────────────────────────
REVIEW_SCOPE_PERSONAL = "personal"
REVIEW_SCOPE_TEAM = "team"
VALID_REVIEW_SCOPES = (REVIEW_SCOPE_PERSONAL, REVIEW_SCOPE_TEAM)

# ── 审计事件名（写在 learning_events.event_type）────────────────────
TEAM_REVIEW_EVENT = "team_review"
TEAM_SCOPE_AUDIT_EVENT = "team_review_scope_audit"

#: 拒绝原因取值 · Denial reason codes.
DENY_NOT_CONTROLLER = "not-controller"
DENY_CONTROLLER_NOT_CONFIGURED = "controller-not-configured"
DENY_DISABLED = "team-review-disabled"

#: 团队复盘无实质发现时的显式输出 · Explicit "none" output.
NO_FINDINGS_TEXT = "无"

#: 单条团队级建议上限（与收件箱 FIELD_LIMIT 同口径）· Suggestion text cap.
SUGGESTION_LIMIT = 300

#: 审计里保留的技能清单上限 · Cap on inventory entries in the audit row.
MAX_AUDIT_SKILLS = 200

_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*[a-z0-9]$")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", re.DOTALL)

DEFAULT_INTERVAL_HOURS = 24

#: 配置路径常量（单一真源 = ``config_loader.DEFAULT_CONFIG``；模块常量供扫描器识别）.
_TEAM_ENABLED_PATH = "deployment.learning_review.team.enabled"
_TEAM_CONTROLLER_PATH = "deployment.learning_review.team.controller_profile"
_TEAM_INTERVAL_PATH = "deployment.learning_review.team.interval_hours"
_TEAM_MIN_EVIDENCE_PATH = "deployment.learning_review.team.min_evidence"


class TeamScopeError(PermissionError):
    """团队复盘作用域拒绝（fail closed）· Team scope refused."""

    def __init__(self, reason: str, message: str = ""):
        self.reason = reason
        super().__init__(message or f"team review scope denied: {reason}")


def normalize_review_scope(scope: Any) -> str:
    """规范化 review scope 取值；未知取值抛 ValueError（不静默降级）."""
    value = str(scope or REVIEW_SCOPE_PERSONAL).strip().lower() or REVIEW_SCOPE_PERSONAL
    if value not in VALID_REVIEW_SCOPES:
        raise ValueError(
            f"unknown review scope: {scope!r} (valid: {', '.join(VALID_REVIEW_SCOPES)})"
        )
    return value


# ═══════════════════════════════════════════════════════════════
# 配置 · Configuration（单一真源 DEFAULT_CONFIG）
# ═══════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class TeamReviewConfig:
    """团队复盘生效配置（单一真源 = ``config_loader.DEFAULT_CONFIG``）."""

    enabled: bool = False
    controller_profile: str = ""
    interval_hours: float = float(DEFAULT_INTERVAL_HOURS)
    min_evidence: int = 2


def _read_flag(path: str, profile_id: str) -> bool:
    try:
        from ..config_loader import load_feature_flag

        return bool(load_feature_flag(path, agent=profile_id))
    except Exception:  # noqa: BLE001 — 配置读不到 ⇒ 关闭（fail closed）
        return False


def _read_value(path: str, profile_id: str, default: Any) -> Any:
    try:
        from ..config_loader import load_config_value

        return load_config_value(path, agent=profile_id)
    except Exception:  # noqa: BLE001
        return default


def configured_controller_profile(profile_id: str = "") -> str:
    """读 controller profile：**实例层优先**（跨 profile 同一事实），再 profile 覆盖."""
    try:
        from ..config_loader import load_config_value

        value = load_config_value(_TEAM_CONTROLLER_PATH, agent="")
        if str(value or "").strip():
            return str(value).strip()
    except Exception:  # noqa: BLE001
        pass
    if profile_id:
        try:
            from ..config_loader import load_config_value

            return str(load_config_value(_TEAM_CONTROLLER_PATH, agent=profile_id) or "").strip()
        except Exception:  # noqa: BLE001
            return ""
    return ""


def team_review_config(profile_id: str = "") -> TeamReviewConfig:
    """解析当前 team 复盘配置（每次现读 ⇒ 改配置即时生效）."""
    enabled = _read_flag(_TEAM_ENABLED_PATH, profile_id)
    controller = configured_controller_profile(profile_id)
    try:
        interval = float(_read_value(_TEAM_INTERVAL_PATH, profile_id, DEFAULT_INTERVAL_HOURS))
    except (TypeError, ValueError):
        interval = float(DEFAULT_INTERVAL_HOURS)
    if interval <= 0:
        interval = float(DEFAULT_INTERVAL_HOURS)
    try:
        min_evidence = int(_read_value(_TEAM_MIN_EVIDENCE_PATH, profile_id, 2))
    except (TypeError, ValueError):
        min_evidence = 2
    if min_evidence < 1:
        min_evidence = 2
    return TeamReviewConfig(
        enabled=enabled,
        controller_profile=controller,
        interval_hours=interval,
        min_evidence=min_evidence,
    )


def available_review_scopes(
    profile_id: str, *, config: Optional[TeamReviewConfig] = None
) -> list[str]:
    """本 profile 本轮应执行的作用域列表.

    缺省 / 团队复盘关闭 / 非 controller ⇒ ``["personal"]``（既有 personal-only
    路径逐字不变）；controller 且已启用 ⇒ ``["personal", "team"]``（同一执行体内
    controller 完成个人复盘后执行 team 步骤）。
    """
    pid = clean_profile_id(profile_id)
    cfg = config or team_review_config(pid)
    if cfg.enabled and pid and cfg.controller_profile and pid == cfg.controller_profile:
        return [REVIEW_SCOPE_PERSONAL, REVIEW_SCOPE_TEAM]
    return [REVIEW_SCOPE_PERSONAL]


# ═══════════════════════════════════════════════════════════════
# 存储辅助 · Runtime DB helpers
# ═══════════════════════════════════════════════════════════════


def _runtime_db_path(db_path: str = "") -> str:
    if db_path:
        return os.path.expanduser(db_path)
    try:
        from ..paths import get_runtime_db_path

        return get_runtime_db_path()
    except Exception:  # noqa: BLE001
        return os.path.expanduser("~/.shepherd/data/runtime.db")


def _runtime_connect(db_path: str = "") -> sqlite3.Connection:
    path = _runtime_db_path(db_path)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS learning_events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type    TEXT NOT NULL,
            profile_id    TEXT,
            summary_json  TEXT,
            created_at    TEXT DEFAULT (datetime('now', 'localtime'))
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_learning_events_profile "
        "ON learning_events(profile_id, event_type)"
    )
    return conn


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    text = str(value)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _fmt_ts(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%d %H:%M:%S")


def record_scope_denied(
    *,
    caller: str,
    reason: str,
    controller_profile: str = "",
    db_path: str = "",
    now: Optional[datetime] = None,
) -> None:
    """留一条 team scope 拒痕（非 controller 调用必须留痕）."""
    pid = clean_profile_id(caller)
    payload = {
        "scope": REVIEW_SCOPE_TEAM,
        "outcome": "denied",
        "reason": reason,
        "controller_profile": controller_profile,
    }
    try:
        conn = _runtime_connect(db_path)
        try:
            conn.execute(
                "INSERT INTO learning_events(event_type, profile_id, summary_json, created_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    TEAM_SCOPE_AUDIT_EVENT,
                    pid,
                    json.dumps(payload, ensure_ascii=False),
                    _fmt_ts(now or datetime.now()),
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("team_review: denied trace write failed: %s", exc)


def list_team_scope_audits(
    *, profile_id: Optional[str] = None, db_path: str = ""
) -> list[dict]:
    """读 team scope 审计行（运维 / 测试用）."""
    path = _runtime_db_path(db_path)
    if not os.path.isfile(path):
        return []
    try:
        conn = _runtime_connect(db_path)
        try:
            sql = (
                "SELECT id, profile_id, summary_json, created_at FROM learning_events "
                "WHERE event_type = ?"
            )
            args: list[Any] = [TEAM_SCOPE_AUDIT_EVENT]
            if profile_id is not None:
                sql += " AND profile_id = ?"
                args.append(clean_profile_id(profile_id))
            sql += " ORDER BY id ASC"
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return []
    out: list[dict] = []
    for row in rows:
        try:
            summary = json.loads(row["summary_json"] or "{}")
        except Exception:  # noqa: BLE001
            summary = {}
        entry = dict(summary) if isinstance(summary, dict) else {}
        entry.update(
            {
                "id": int(row["id"]),
                "profile_id": row["profile_id"] or "",
                "created_at": row["created_at"] or "",
            }
        )
        out.append(entry)
    return out


def list_team_reviews(*, db_path: str = "") -> list[dict]:
    """读团队复盘审计记录（``team_review`` 行，按时间升序）."""
    path = _runtime_db_path(db_path)
    if not os.path.isfile(path):
        return []
    try:
        conn = _runtime_connect(db_path)
        try:
            rows = conn.execute(
                "SELECT id, profile_id, summary_json, created_at FROM learning_events "
                "WHERE event_type = ? ORDER BY id ASC",
                (TEAM_REVIEW_EVENT,),
            ).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return []
    out: list[dict] = []
    for row in rows:
        try:
            summary = json.loads(row["summary_json"] or "{}")
        except Exception:  # noqa: BLE001
            summary = {}
        out.append(
            {
                "id": int(row["id"]),
                "profile_id": row["profile_id"] or "",
                "created_at": row["created_at"] or "",
                "summary": summary if isinstance(summary, dict) else {},
            }
        )
    return out


def last_team_review_at(controller: str, *, db_path: str = "") -> Optional[datetime]:
    """controller 最近一次团队复盘时间（持久化在 ``learning_events``）."""
    rows = list_team_reviews(db_path=db_path)
    controller = clean_profile_id(controller)
    for row in reversed(rows):
        if row.get("profile_id") == controller:
            return _parse_ts(row.get("created_at"))
    return None


def should_run_team_review(
    profile_id: str,
    *,
    now: Optional[datetime] = None,
    db_path: str = "",
    config: Optional[TeamReviewConfig] = None,
) -> tuple[bool, str]:
    """每日闸门（纯判据 + 持久化时钟）· Daily gate.

    Returns ``(should_run, reason)``；reason ∈ ``due`` / ``disabled`` /
    ``not-controller`` / ``controller-not-configured`` / ``same-day`` / ``throttled``。
    """
    pid = clean_profile_id(profile_id)
    cfg = config or team_review_config(pid)
    if not cfg.enabled:
        return False, DENY_DISABLED
    if not cfg.controller_profile:
        return False, DENY_CONTROLLER_NOT_CONFIGURED
    if pid != cfg.controller_profile:
        return False, DENY_NOT_CONTROLLER
    now = now or datetime.now()
    last = last_team_review_at(pid, db_path=db_path)
    if last is not None:
        if last.date() == now.date():
            return False, "same-day"
        elapsed = (now - last).total_seconds()
        if elapsed < float(cfg.interval_hours) * 3600.0:
            return False, "throttled"
    return True, "due"


# ═══════════════════════════════════════════════════════════════
# 团队级输入 · Team-scope inputs（只读共享资产 / 显式提名元数据）
# ═══════════════════════════════════════════════════════════════


def _parse_frontmatter(text: str) -> dict[str, str]:
    match = _FRONTMATTER_RE.match(text or "")
    if not match:
        return {}
    out: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def _shared_l2_dir(l2_dir: str = "") -> Path:
    if l2_dir:
        return Path(os.path.expanduser(l2_dir))
    try:
        from ..paths import get_user_skills_dir

        return Path(get_user_skills_dir())
    except Exception:  # noqa: BLE001
        return Path(os.path.expanduser("~/.shepherd/skills"))


def collect_shared_assets(l2_dir: str = "") -> dict[str, Any]:
    """盘点共享 L2 技能目录（**只读共享层**，不碰任何 profile 私有目录）.

    Returns:
        ``{"dir": str, "skills": [{"name","digest","source_type","usage_count"}],
        "anomalies": [str], "inventory_digest": str, "total": int}``
    """
    root = _shared_l2_dir(l2_dir)
    skills: list[dict[str, Any]] = []
    anomalies: list[str] = []
    seen_names: dict[str, int] = {}
    if root.is_dir():
        try:
            entries = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError as exc:
            entries = []
            anomalies.append(f"shared-dir-unreadable:{exc}")
        for entry in entries:
            name = entry.name
            if name.startswith(".") or name == "_archived" or name.startswith("_"):
                continue
            skill_md = entry / "SKILL.md"
            if not skill_md.is_file():
                anomalies.append(f"missing-skill-md:{name}")
                continue
            if not _SKILL_NAME_RE.match(name):
                anomalies.append(f"invalid-name:{name}")
            try:
                content = skill_md.read_text(encoding="utf-8")
            except OSError:
                anomalies.append(f"unreadable-skill-md:{name}")
                continue
            meta = _parse_frontmatter(content)
            declared = str(meta.get("name") or name)
            if declared != name:
                anomalies.append(f"name-mismatch:{name}->{declared}")
            seen_names[name] = seen_names.get(name, 0) + 1
            usage = 0
            usage_path = entry / ".usage.json"
            if usage_path.is_file():
                try:
                    data = json.loads(usage_path.read_text(encoding="utf-8"))
                    usage = int(data.get("load_count", 0) or 0)
                except Exception:  # noqa: BLE001
                    anomalies.append(f"bad-usage-file:{name}")
            skills.append(
                {
                    "name": name,
                    "digest": hashlib.sha256(content.encode("utf-8")).hexdigest()[:16],
                    "source_type": str(meta.get("source_type") or "unknown"),
                    "usage_count": usage,
                }
            )
    for name, count in sorted(seen_names.items()):
        if count > 1:
            anomalies.append(f"duplicate-name:{name}")

    canonical = json.dumps(
        [
            {"name": s["name"], "digest": s["digest"]}
            for s in sorted(skills, key=lambda item: item["name"])
        ],
        ensure_ascii=False,
        sort_keys=True,
    )
    return {
        "dir": str(root),
        "skills": skills[:MAX_AUDIT_SKILLS],
        "anomalies": anomalies,
        "inventory_digest": hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16],
        "total": len(skills),
        "usage_total": sum(int(s.get("usage_count", 0) or 0) for s in skills),
        "source_counts": _count_sources(skills),
    }


def _count_sources(skills: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for skill in skills:
        key = str(skill.get("source_type") or "unknown")
        counts[key] = counts.get(key, 0) + 1
    return counts


def _previous_team_summary(controller: str, *, db_path: str = "") -> Optional[dict]:
    rows = list_team_reviews(db_path=db_path)
    controller = clean_profile_id(controller)
    for row in reversed(rows):
        if row.get("profile_id") == controller:
            return row.get("summary") or {}
    return None


def _build_findings(
    *,
    inventory: dict[str, Any],
    pending: list[dict],
    previous: Optional[dict],
    controller: str,
) -> dict[str, Any]:
    """构建团队级发现（无实质发现 ⇒ ``findings=[]`` 且 ``findings_summary="无"``）."""
    findings: list[dict[str, Any]] = []
    suggestions: list[str] = []
    anomalies = list(inventory.get("anomalies") or [])
    if anomalies:
        findings.append({"kind": "shared_anomaly", "count": len(anomalies)})
        suggestions.append(
            f"共享技能异常 {len(anomalies)} 处: " + "; ".join(anomalies[:5])
        )

    prev_skills = {
        str(s.get("name")): str(s.get("digest"))
        for s in ((previous or {}).get("inventory", {}) or {}).get("skills", []) or []
        if isinstance(s, dict)
    }
    cur_skills = {str(s["name"]): str(s["digest"]) for s in inventory.get("skills", [])}
    added = sorted(set(cur_skills) - set(prev_skills))
    removed = sorted(set(prev_skills) - set(cur_skills))
    changed = sorted(
        n for n in (set(cur_skills) & set(prev_skills)) if cur_skills[n] != prev_skills[n]
    )
    first_baseline = previous is None and bool(cur_skills)
    if added or removed or changed or first_baseline:
        if added:
            findings.append({"kind": "shared_added", "count": len(added), "names": added})
        if changed:
            findings.append({"kind": "shared_changed", "count": len(changed), "names": changed})
        if removed:
            findings.append({"kind": "shared_removed", "count": len(removed), "names": removed})
        if first_baseline:
            findings.append({"kind": "shared_baseline", "count": len(cur_skills)})
        bits: list[str] = []
        if added:
            bits.append("新增 " + ", ".join(added[:5]))
        if changed:
            bits.append("变更 " + ", ".join(changed[:5]))
        if removed:
            bits.append("移除 " + ", ".join(removed[:5]))
        if first_baseline and not bits:
            bits.append(f"首次盘点 {len(cur_skills)} 个共享技能")
        suggestions.append("共享 L2 变更: " + " / ".join(bits))

    if pending:
        findings.append({"kind": "pending_promotions", "count": len(pending)})
        names = ", ".join(
            f"{p.get('skill_name')}({p.get('source_profile')})" for p in pending[:5]
        )
        suggestions.append(f"待审批晋升提名 {len(pending)} 条: {names}")

    return {
        "findings": findings,
        "suggestions": [s[:SUGGESTION_LIMIT] for s in suggestions],
        "substantive": bool(findings),
        "findings_summary": suggestions[0][:SUGGESTION_LIMIT] if suggestions else NO_FINDINGS_TEXT,
        "controller": controller,
    }


def _write_team_review_row(
    *,
    controller: str,
    payload: dict[str, Any],
    db_path: str = "",
    now: Optional[datetime] = None,
) -> Optional[int]:
    try:
        conn = _runtime_connect(db_path)
        try:
            cur = conn.execute(
                "INSERT INTO learning_events(event_type, profile_id, summary_json, created_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    TEAM_REVIEW_EVENT,
                    controller,
                    json.dumps(payload, ensure_ascii=False)[:16000],
                    _fmt_ts(now or datetime.now()),
                ),
            )
            rid = int(cur.lastrowid or 0)
            conn.commit()
            return rid
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("team_review: audit row write failed: %s", exc)
        return None


# ═══════════════════════════════════════════════════════════════
# 入口 · Entry point
# ═══════════════════════════════════════════════════════════════


async def run_team_review(
    profile_id: str,
    *,
    now: Optional[datetime] = None,
    db_path: str = "",
    memory_db_path: str = "",
    inbox_db_path: Optional[str] = None,
    l2_dir: str = "",
    config: Optional[TeamReviewConfig] = None,
) -> dict[str, Any]:
    """执行一轮团队复盘（scope=team · 仅 controller · 按天最多一次）.

    Raises:
        TeamScopeError: 非 controller / controller 未配置 / 显式调用但团队复盘关闭。
            非 controller 拒绝前已写拒痕（``team_review_scope_audit``）。
    """
    pid = clean_profile_id(profile_id)
    cfg = config or team_review_config(pid)
    now = now or datetime.now()

    # ── 1. 作用域授权（fail closed + 留痕）────────────────────────
    if not cfg.enabled:
        if cfg.controller_profile and pid != cfg.controller_profile:
            record_scope_denied(
                caller=pid, reason=DENY_NOT_CONTROLLER,
                controller_profile=cfg.controller_profile, db_path=db_path, now=now,
            )
            raise TeamScopeError(DENY_NOT_CONTROLLER)
        raise TeamScopeError(DENY_DISABLED, "team review is disabled")
    if not cfg.controller_profile:
        record_scope_denied(
            caller=pid, reason=DENY_CONTROLLER_NOT_CONFIGURED,
            controller_profile="", db_path=db_path, now=now,
        )
        raise TeamScopeError(DENY_CONTROLLER_NOT_CONFIGURED)
    if pid != cfg.controller_profile:
        record_scope_denied(
            caller=pid, reason=DENY_NOT_CONTROLLER,
            controller_profile=cfg.controller_profile, db_path=db_path, now=now,
        )
        raise TeamScopeError(DENY_NOT_CONTROLLER)

    # ── 2. 每日闸门（同一自然日不重复执行 / 不重复投递）──────────
    due, reason = should_run_team_review(
        pid, now=now, db_path=db_path, config=cfg
    )
    if not due:
        return {
            "scope": REVIEW_SCOPE_TEAM,
            "status": "skipped",
            "reason": reason,
            "controller": pid,
            "ran": False,
            "delivered": False,
        }

    # ── 3. 只读团队级共享资产 + 显式提名元数据 ───────────────────
    inventory = collect_shared_assets(l2_dir)
    try:
        from .skill_promotion import pending_promotions

        pending = pending_promotions(db_path=memory_db_path)
    except Exception as exc:  # noqa: BLE001 — 旁路：读不到提名不影响团队复盘
        logger.warning("team_review: pending promotions read failed: %s", exc)
        pending = []
    previous = _previous_team_summary(pid, db_path=db_path)

    built = _build_findings(
        inventory=inventory, pending=pending, previous=previous, controller=pid
    )
    substantive = bool(built["substantive"])
    suggestions = list(built["suggestions"])

    # ── 4. 投递：仅 controller 的 review-insight 收件箱 ──────────
    delivered = False
    inbox_row = 0
    deliver_error = ""
    if substantive and suggestions:
        try:
            from ..gateway import review_insight_inbox as inbox

            items = [{"kind": "suggestion", "text": text} for text in suggestions]
            inbox_row = int(
                inbox.deliver(
                    pid, items,
                    source=f"team-review:{now.strftime('%Y-%m-%d')}",
                    db_path=inbox_db_path,
                )
                or 0
            )
            delivered = inbox_row > 0
        except Exception as exc:  # noqa: BLE001
            deliver_error = f"{type(exc).__name__}: {exc}"
            logger.warning("team_review: inbox delivery failed: %s", exc)

    # ── 5. 团队审计 / 知识记录（区分 scope）───────────────────────
    report_text = (
        "团队复盘（scope=team）: " + " | ".join(suggestions)
        if substantive
        else f"团队复盘（scope=team）: {NO_FINDINGS_TEXT}"
    )
    payload: dict[str, Any] = {
        "scope": REVIEW_SCOPE_TEAM,
        "controller": pid,
        "date": now.strftime("%Y-%m-%d"),
        "substantive": substantive,
        "findings_summary": built["findings_summary"],
        "findings": built["findings"],
        "suggestions": suggestions,
        "report_text": report_text[:2000],
        "inventory": {
            "total": inventory["total"],
            "usage_total": inventory["usage_total"],
            "source_counts": inventory["source_counts"],
            "anomalies": inventory["anomalies"],
            "inventory_digest": inventory["inventory_digest"],
            "skills": inventory["skills"],
        },
        "pending_promotions": pending[:20],
        "delivered": delivered,
        "inbox_row": inbox_row or None,
        "deliver_error": deliver_error,
        "no_findings_text": NO_FINDINGS_TEXT if not substantive else "",
    }
    audit_row = _write_team_review_row(
        controller=pid, payload=payload, db_path=db_path, now=now
    )

    return {
        "scope": REVIEW_SCOPE_TEAM,
        "status": "ok",
        "reason": "due",
        "controller": pid,
        "ran": True,
        "substantive": substantive,
        "findings": built["findings"],
        "findings_summary": built["findings_summary"],
        "suggestions": suggestions,
        "delivered": delivered,
        "inbox_row": inbox_row or None,
        "audit_row": audit_row,
        "inventory": payload["inventory"],
        "pending_promotions": payload["pending_promotions"],
        "report_text": report_text,
    }


__all__ = [
    "DENY_CONTROLLER_NOT_CONFIGURED",
    "DENY_DISABLED",
    "DENY_NOT_CONTROLLER",
    "NO_FINDINGS_TEXT",
    "REVIEW_SCOPE_PERSONAL",
    "REVIEW_SCOPE_TEAM",
    "TEAM_REVIEW_EVENT",
    "TEAM_SCOPE_AUDIT_EVENT",
    "TeamReviewConfig",
    "TeamScopeError",
    "available_review_scopes",
    "collect_shared_assets",
    "configured_controller_profile",
    "last_team_review_at",
    "list_team_reviews",
    "list_team_scope_audits",
    "normalize_review_scope",
    "record_scope_denied",
    "run_team_review",
    "should_run_team_review",
    "team_review_config",
]
