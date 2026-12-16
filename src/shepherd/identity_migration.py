"""身份卫生迁移 · Identity hygiene migrations for ``project_members``.

背景（0.1.4 / #74 相邻缺口）：

- 存量 ``project_members.uid`` 可能直接存旧 profile 名（不是身份账本里的
  uid）。授权层**不做** profile 名解析（#74 定调），因此清理必须是显式的
  一次性迁移，而不是运行时偷偷转译。
- 别名真源是 ``identity_legacy_aliases``（``profile`` → ``uid``）：旧 profile
  名命中**唯一** uid 才是候选；多个不同 uid 是 ``ambiguous``，没有匹配是
  ``unresolved``，都跳过 —— **绝不猜**。
- 迁移只在 flow.db 的同一个事务里改成员行并追加 ``domain_events``：

  * 目标项目没有 canonical uid 的 active 行 ⇒ 原地改 ``uid``（rename）；
  * 已有 active 行 ⇒ 保留较高角色（按 ``ROLE_ORDER``），必要时提升目标行
    角色，再撤销 alias 行（merge）；
  * 事件写失败不阻断成员迁移（沿用 ``flow.events.append`` 降级口径）；
  * 不碰 revoked 行、不碰 ``pending_grants``、不新增表/列/迁移。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import events as flow_events
from shepherd.flow.authz import EVENT_MEMBER_ROLE_CHANGED, ROLE_ORDER
from shepherd.identity_store import get_identity_db_path

#: 每个迁移行写一条的事件名 · Event per migrated member row.
EVENT_MEMBER_ALIAS_MIGRATED = "member.alias_migrated"

#: 稳定错误码（CLI 打到 stderr）· Stable error codes.
CODE_INVALID_ACTOR = "invalid_actor"
CODE_DB_UNAVAILABLE = "db_unavailable"

#: 跳过原因（分类统计与明细共用）· Skip reasons.
SKIP_ALREADY_IDENTITY = "already_identity"
SKIP_CLI = "cli_uid"
SKIP_AMBIGUOUS = "ambiguous"
SKIP_UNRESOLVED = "unresolved"
SKIP_REASONS = (SKIP_ALREADY_IDENTITY, SKIP_CLI, SKIP_AMBIGUOUS, SKIP_UNRESOLVED)

#: 迁移动作 · Migration actions.
ACTION_RENAME = "rename"
ACTION_MERGE = "merge"


class MigrationError(RuntimeError):
    """显式失败（带稳定 code 与建议退出码）· Explicit migration failure."""

    def __init__(self, code: str, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.exit_code = exit_code


def _resolve_paths(flow_db: str | None, identity_db: str | None) -> tuple[str, str]:
    flow_value = flow_db or guard.flow_db_path() or ""
    resolved_flow = (
        os.path.abspath(os.path.expanduser(flow_value)) if flow_value else ""
    )
    resolved_identity = os.path.abspath(
        os.path.expanduser(identity_db or get_identity_db_path())
    )
    return resolved_flow, resolved_identity


def _connect_existing(path: str) -> sqlite3.Connection | None:
    """打开**已存在**的库（绝不创建空库）；失败 ⇒ ``None``。"""
    if not path or not os.path.exists(path):
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=rw", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn
    except Exception:
        return None


def _load_identity_facts(
    conn: sqlite3.Connection,
) -> tuple[set[str], dict[str, set[str]], dict[str, set[str]]]:
    """读 (identities uid 集合, profile → distinct uid 集合, external_id → uid 集合)。

    ``bindings`` 来自 active ``account_bindings``（``revoked_at`` 空 / NULL 才是活行）：
    legacy ``human:<external_id>`` 成员行按它解析成 canonical UID（#149）。
    只用传入的 ``conn``，不碰全局路径。
    """
    identity_uids: set[str] = set()
    if guard.has_table(conn, "identities"):
        for row in conn.execute("SELECT uid FROM identities"):
            value = str(row[0] or "").strip()
            if value:
                identity_uids.add(value)
    aliases: dict[str, set[str]] = {}
    if guard.has_table(conn, "identity_legacy_aliases"):
        for row in conn.execute("SELECT profile, uid FROM identity_legacy_aliases"):
            profile = str(row[0] or "").strip()
            uid = str(row[1] or "").strip()
            if profile and uid:
                aliases.setdefault(profile, set()).add(uid)
    bindings: dict[str, set[str]] = {}
    if guard.has_table(conn, "account_bindings"):
        columns = guard.table_columns(conn, "account_bindings")
        sql = "SELECT external_id, uid FROM account_bindings"
        if "revoked_at" in columns:
            sql += " WHERE revoked_at IS NULL OR revoked_at = ''"
        for row in conn.execute(sql):
            external = str(row[0] or "").strip()
            uid = str(row[1] or "").strip()
            if external and uid:
                bindings.setdefault(external, set()).add(uid)
    return identity_uids, aliases, bindings


def _validate_active_human(conn: sqlite3.Connection, by: str) -> None:
    """``--apply`` 时 ``--by`` 必须是身份账本里的 active human。"""
    actor = str(by or "").strip()
    if not actor:
        raise MigrationError(
            CODE_INVALID_ACTOR,
            "--by 必填：apply 必须由身份账本中的 active human 执行",
            exit_code=2,
        )
    if not guard.has_table(conn, "identities"):
        raise MigrationError(
            CODE_INVALID_ACTOR,
            "身份账本缺少 identities 表，无法校验 --by",
            exit_code=2,
        )
    row = conn.execute(
        "SELECT kind, status FROM identities WHERE uid = ?", (actor,)
    ).fetchone()
    kind = str(row[0] or "").strip().lower() if row is not None else ""
    status = str(row[1] or "").strip().lower() if row is not None else ""
    if row is None or kind != "human" or status != "active":
        raise MigrationError(
            CODE_INVALID_ACTOR,
            f"--by 必须是身份账本中的 active human（收到 {actor!r}："
            "kind=human 且 status=active）",
            exit_code=2,
        )


def _pending_grants_count(conn: sqlite3.Connection) -> int:
    """``pending_grants`` 里待处理行数（只用于提示；0.1.4 不迁移）。"""
    if not guard.has_table(conn, "pending_grants"):
        return 0
    try:
        columns = guard.table_columns(conn, "pending_grants")
        if "state" in columns:
            row = conn.execute(
                "SELECT COUNT(*) FROM pending_grants WHERE state = 'pending'"
            ).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) FROM pending_grants").fetchone()
        return int(row[0] or 0) if row is not None else 0
    except Exception:
        return 0


def _scan(
    flow_conn: sqlite3.Connection,
    identity_uids: set[str],
    aliases: dict[str, set[str]],
    bindings: dict[str, set[str]] | None = None,
) -> tuple[int, list[dict[str, Any]], list[dict[str, Any]]]:
    """扫描 active 成员行并分类（不改库）。"""
    bindings = bindings or {}
    rows = flow_conn.execute(
        "SELECT id, project_id, uid, role FROM project_members"
        " WHERE revoked_at_ms IS NULL ORDER BY project_id, id"
    ).fetchall()
    skipped: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []

    for row in rows:
        member_id = int(row["id"])
        project_id = str(row["project_id"] or "")
        uid = str(row["uid"] or "").strip()
        role = str(row["role"] or "").strip().lower()
        base = {
            "member_id": member_id,
            "project_id": project_id,
            "uid": uid,
            "role": role,
        }
        if uid in identity_uids:
            skipped.append({**base, "reason": SKIP_ALREADY_IDENTITY})
            continue
        if uid.startswith("cli:"):
            skipped.append({**base, "reason": SKIP_CLI})
            continue
        if uid.lower().startswith("human:"):
            # #149：legacy ``human:<external_id>`` 按 active account_bindings 解析
            # （1 个 → 候选；多个 → ambiguous；0 个 → unresolved，绝不猜）
            external = uid.split(":", 1)[1].strip()
            matched = sorted(bindings.get(external, set())) if external else []
        else:
            matched = sorted(aliases.get(uid, set()))
        if not matched:
            skipped.append({**base, "reason": SKIP_UNRESOLVED})
            continue
        if len(matched) > 1:
            skipped.append({**base, "reason": SKIP_AMBIGUOUS, "aliases": matched})
            continue

        to_uid = matched[0]
        target = flow_conn.execute(
            "SELECT id, role FROM project_members"
            " WHERE project_id = ? AND uid = ? AND revoked_at_ms IS NULL"
            " ORDER BY granted_at_ms DESC LIMIT 1",
            (project_id, to_uid),
        ).fetchone()
        alias_rank = ROLE_ORDER.get(role, 0)
        if target is None:
            candidates.append(
                {
                    **base,
                    "from_uid": uid,
                    "to_uid": to_uid,
                    "alias_role": role,
                    "action": ACTION_RENAME,
                    "target_id": None,
                    "target_role": "",
                    "role_before": role,
                    "role_after": role,
                    "promoted": False,
                    "merged": False,
                }
            )
            continue

        target_id = int(target["id"])
        target_role = str(target["role"] or "").strip().lower()
        target_rank = ROLE_ORDER.get(target_role, 0)
        promoted = alias_rank > target_rank
        role_after = role if promoted else target_role
        candidates.append(
            {
                **base,
                "from_uid": uid,
                "to_uid": to_uid,
                "alias_role": role,
                "action": ACTION_MERGE,
                "target_id": target_id,
                "target_role": target_role,
                "role_before": target_role,
                "role_after": role_after,
                "promoted": promoted,
                "merged": True,
            }
        )
    return len(rows), skipped, candidates


def _emit_event(
    conn: sqlite3.Connection,
    action: str,
    project_id: str,
    *,
    actor: str,
    payload: dict[str, Any],
) -> None:
    """同事务追加一条项目事件（append 自带降级，不抛异常）。"""
    flow_events.append(
        flow_events.DomainEvent(
            action=action,
            resource_type="project",
            resource_id=str(project_id),
            project_id=str(project_id),
            actor_uid=str(actor or ""),
            payload=dict(payload),
        ),
        conn=conn,
    )


def _apply_candidate(
    conn: sqlite3.Connection, candidate: dict[str, Any], *, actor: str, now: int
) -> None:
    project_id = str(candidate["project_id"])
    to_uid = str(candidate["to_uid"])
    from_uid = str(candidate["from_uid"])
    action = str(candidate["action"])
    member_id = int(candidate["member_id"])

    if action == ACTION_RENAME:
        conn.execute(
            "UPDATE project_members SET uid = ? WHERE id = ?", (to_uid, member_id)
        )
    else:
        target_id = int(candidate["target_id"])
        if candidate.get("promoted"):
            conn.execute(
                "UPDATE project_members SET role = ? WHERE id = ?",
                (candidate["role_after"], target_id),
            )
        conn.execute(
            "UPDATE project_members SET revoked_at_ms = ?, revoked_by = ? WHERE id = ?",
            (now, actor, member_id),
        )

    _emit_event(
        conn,
        EVENT_MEMBER_ALIAS_MIGRATED,
        project_id,
        actor=actor,
        payload={
            "subject_uid": to_uid,
            "uid": to_uid,
            "from_uid": from_uid,
            "role": candidate["role_after"],
            "role_before": candidate["role_before"],
            "role_after": candidate["role_after"],
            "alias_role": candidate["alias_role"],
            "merged": bool(candidate["merged"]),
            "action": action,
        },
    )
    if action == ACTION_MERGE and candidate.get("promoted"):
        _emit_event(
            conn,
            EVENT_MEMBER_ROLE_CHANGED,
            project_id,
            actor=actor,
            payload={
                "subject_uid": to_uid,
                "uid": to_uid,
                "from_role": candidate["role_before"],
                "to_role": candidate["role_after"],
                "source": "member_alias_migration",
            },
        )


def migrate_member_aliases(
    *,
    flow_db: str | None = None,
    identity_db: str | None = None,
    by: str = "",
    apply: bool = False,
) -> dict[str, Any]:
    """扫描并（可选）迁移 ``project_members`` 里的旧 profile 名别名。

    缺省 dry-run：只读扫描并返回计划；``apply=True`` 才写 flow.db。
    ``apply`` 时先校验 ``by`` 是身份账本里的 active human。

    Returns:
        ``{"flow_db", "identity_db", "apply", "actor", "scanned",
        "skipped": [...], "skipped_counts": {...}, "candidates": [...],
        "done": [...], "pending_grants": int}``
    """
    resolved_flow, resolved_identity = _resolve_paths(flow_db, identity_db)
    actor = str(by or "").strip()

    id_conn = _connect_existing(resolved_identity)
    if id_conn is None:
        raise MigrationError(
            CODE_DB_UNAVAILABLE, f"身份账本不存在或打不开：{resolved_identity}"
        )
    flow_conn = _connect_existing(resolved_flow)
    if flow_conn is None:
        guard.close_quietly(id_conn)
        raise MigrationError(
            CODE_DB_UNAVAILABLE,
            f"flow 数据库不存在或打不开（本命令不建库）：{resolved_flow or '?'}",
        )

    in_tx = False
    try:
        if not guard.has_table(flow_conn, "project_members"):
            raise MigrationError(CODE_DB_UNAVAILABLE, "project_members 表不存在")

        if apply:
            _validate_active_human(id_conn, actor)
            flow_conn.execute("BEGIN IMMEDIATE")
            in_tx = True

        identity_uids, aliases, bindings = _load_identity_facts(id_conn)
        scanned, skipped, candidates = _scan(
            flow_conn, identity_uids, aliases, bindings
        )
        skipped_counts = {reason: 0 for reason in SKIP_REASONS}
        for item in skipped:
            skipped_counts[item["reason"]] = skipped_counts.get(item["reason"], 0) + 1

        done: list[dict[str, Any]] = []
        if apply:
            now = guard.now_ms()
            for candidate in candidates:
                _apply_candidate(flow_conn, candidate, actor=actor, now=now)
                done.append(dict(candidate))
            flow_conn.commit()
            in_tx = False

        return {
            "flow_db": resolved_flow,
            "identity_db": resolved_identity,
            "apply": bool(apply),
            "actor": actor,
            "scanned": scanned,
            "skipped": skipped,
            "skipped_counts": skipped_counts,
            "candidates": candidates,
            "done": done,
            "pending_grants": _pending_grants_count(flow_conn),
        }
    except MigrationError:
        if in_tx:
            try:
                flow_conn.rollback()
            except Exception:
                pass
        raise
    except Exception as exc:  # noqa: BLE001 - CLI 统一按显式失败收口
        if in_tx:
            try:
                flow_conn.rollback()
            except Exception:
                pass
        raise MigrationError(CODE_DB_UNAVAILABLE, f"迁移失败：{exc}") from exc
    finally:
        guard.close_quietly(flow_conn)
        guard.close_quietly(id_conn)


__all__ = [
    "ACTION_MERGE",
    "ACTION_RENAME",
    "CODE_DB_UNAVAILABLE",
    "CODE_INVALID_ACTOR",
    "EVENT_MEMBER_ALIAS_MIGRATED",
    "SKIP_AMBIGUOUS",
    "SKIP_ALREADY_IDENTITY",
    "SKIP_CLI",
    "SKIP_REASONS",
    "SKIP_UNRESOLVED",
    "MigrationError",
    "migrate_member_aliases",
]
