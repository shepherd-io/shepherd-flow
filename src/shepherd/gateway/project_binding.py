"""群 → 项目绑定 · Group-chat → project binding (runtime.db).

为什么需要这张表
    会话/记忆说的都是「谁在哪儿说话」，说不出「这个群在为哪个项目干活」。
    项目归属是**数据隔离**的命名空间（项目删档、权限、统计都挂在它上面），
    所以它必须落库、可解析（``chat_id → project_id``）、可审计（谁绑的、什么时候）。

三条硬约束（都在本文件内强制）
    1. **一群一项目**（v1）—— ``chat_id`` 是主键，重复绑定不会长出第二行。
       将来放开多项目只需把主键改成联合唯一，读侧口径不变。
    2. **不允许匿名绑定** —— ``bound_by`` 为空直接 ``ValueError``。审计里出现
       「谁绑的：空」等于没有审计；宁可拒绝，也不写一条查不到责任人的行。
    3. **解析失败不抛异常** —— :func:`resolve` 未绑定、库不存在、表不存在、
       库损坏一律返回 ``None``。调用方（网关会话键解析）在每条群消息上都会问它，
       解析路径抛异常等于「一个坏库把整群消息打死」；未绑定是**正常状态**，不是故障。

表结构（runtime.db · 只加表）
    ``project_groups(chat_id PK, project_id, bound_by, bound_at, note)``
    DDL 双写：本模块 ``SCHEMA_SQL``（运行时自愈，runtime.db 不走 MigrationRunner）
    ＋ ``migrations-runtime/029_project_groups.sql``（可审阅契约 / repair 基线）。
    两处逐字一致由 ``tests/test_project_binding.py`` 比对。

审计（复用现有 audit 通道）
    每次**真实变更**（bound / rebound / unbound）写一条 ``audit.db`` 的
    ``decision_audit``（``decision_type='project_binding'``），含群、项目、操作人、
    时间；重复绑定是 no-op，不产生审计噪音。拒绝调用由工具层用同一个
    :func:`audit_event` 记 ``outcome='denied'``。审计失败只 warning，绝不阻断绑定。

Design: docs/design/project-binding.md
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from typing import Any

from ..paths import get_runtime_db_path

logger = logging.getLogger(__name__)

#: 连接超时（秒）· Busy timeout for the shared runtime.db.
CONNECT_TIMEOUT = 5.0

#: 绑定状态词（可断言；也进审计 ``outcome``）·
#: ``bound`` = 首次绑定；``rebound`` = 换绑到另一个项目（仍是一行）。
STATUS_BOUND = "bound"
STATUS_REBOUND = "rebound"
STATUS_ALREADY_BOUND = "already_bound"
STATUS_UNBOUND = "unbound"

#: 🔴 运行时自愈 DDL —— 与 ``migrations-runtime/029_project_groups.sql`` **逐字一致**
#: （去注释与空白后比较，测试守护）。runtime.db 不在启动时跑 MigrationRunner，
#: 写入路径必须自己把表补出来；迁移文件是可审阅契约与 repair 基线。
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS project_groups (
    chat_id    TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    bound_by   TEXT NOT NULL,
    bound_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    note       TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_project_groups_project
    ON project_groups(project_id);
"""


@dataclass(frozen=True)
class Binding:
    """一行群 → 项目绑定 · One binding row.

    ``status`` 是**本次调用**的结果（``bound`` / ``already_bound`` / ``rebound``），
    不是表里的列 —— 读路径（:func:`get_binding`）给空串。
    """

    chat_id: str
    project_id: str
    bound_by: str
    bound_at: str
    note: str = ""
    status: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "chat_id": self.chat_id,
            "project_id": self.project_id,
            "bound_by": self.bound_by,
            "bound_at": self.bound_at,
            "note": self.note,
            "status": self.status,
        }


# ── 连接 · Connection ────────────────────────────────────────────────

def db_path() -> str:
    """运行时库路径（``SHEPHERD_RUNTIME_DB_PATH`` 可覆盖）· Runtime DB path."""
    return get_runtime_db_path()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=CONNECT_TIMEOUT)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={int(CONNECT_TIMEOUT * 1000)}")
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """幂等建表（写入路径调用；读路径不创建任何东西）."""
    conn.executescript(SCHEMA_SQL)


def ensure_schema(path: str | None = None) -> None:
    """给运维 / 部署显式建表用（幂等）· Idempotent schema bootstrap.

    生产写入路径本来就会自愈；这个入口给 doctor / 部署脚本一条不写业务数据的
    建表通道。``path`` 省略 ⇒ :func:`db_path`。
    """
    target = path or db_path()
    conn = sqlite3.connect(target, timeout=CONNECT_TIMEOUT)
    try:
        _ensure_schema(conn)
        conn.commit()
    finally:
        conn.close()


# ── 读 · Read ────────────────────────────────────────────────────────

def _row_to_binding(row: sqlite3.Row, *, status: str = "") -> Binding:
    return Binding(
        chat_id=str(row["chat_id"] or ""),
        project_id=str(row["project_id"] or ""),
        bound_by=str(row["bound_by"] or ""),
        bound_at=str(row["bound_at"] or ""),
        note=str(row["note"] or ""),
        status=status,
    )


def get_binding(chat_id: str) -> Binding | None:
    """读整行绑定；未绑定 / 表不存在 / 库打不开 ⇒ ``None``（不抛）."""
    cid = str(chat_id or "").strip()
    if not cid:
        return None
    try:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT chat_id, project_id, bound_by, bound_at, note "
                "FROM project_groups WHERE chat_id = ?",
                (cid,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("project_binding: read failed (chat=%s): %s", cid, exc)
        return None
    except Exception as exc:  # noqa: BLE001 - 解析路径绝不因意外异常炸掉调用方
        logger.warning("project_binding: read crashed (chat=%s): %s", cid, exc)
        return None
    return _row_to_binding(row) if row is not None else None


def resolve(chat_id: str) -> str | None:
    """``chat_id → project_id``；未绑定 / 解析失败 ⇒ ``None``（**绝不抛异常**）.

    这是网关会话键解析（``profile × project × topic``）的入口：解析失败
    「没有项目」是正常状态，调用方按「未绑定」继续，不拦消息。
    """
    binding = get_binding(chat_id)
    if binding is None:
        return None
    pid = binding.project_id.strip()
    return pid or None


# ── 写 · Write ───────────────────────────────────────────────────────

def _require(value: str, field: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        raise ValueError(
            f"project_binding: {field} 不能为空 —— 绑定必须可追溯"
            f" (empty {field}: binding must be traceable)"
        )
    return cleaned


def bind(chat_id: str, project_id: str, *, bound_by: str, note: str = "") -> Binding:
    """绑定 / 换绑（幂等）· Bind or rebind a group to a project.

    语义：
      - 该群未绑定 ⇒ 插入一行，``status='bound'``；
      - 已绑到**同一个项目** ⇒ 一个字都不改（连 ``note`` 也不改），
        ``status='already_bound'`` —— 重复调用是安全的 no-op；
      - 已绑到**另一个项目** ⇒ 原地换绑（仍是一行），``status='rebound'``。

    Raises:
        ValueError: ``chat_id`` / ``project_id`` / ``bound_by`` 任一为空。
            匿名绑定（``bound_by`` 空）**不允许**：审计要能回答「谁绑的」。
    """
    cid = _require(chat_id, "chat_id")
    pid = _require(project_id, "project_id")
    actor = _require(bound_by, "bound_by")
    clean_note = str(note or "").strip()

    if cid == pid:
        # 只有一种情况能走到这里：调用方把 chat_id 填进了 project_id。
        # 不猜它想绑哪个项目 —— 直接拒绝，避免把「群 id」写进 project_id。
        raise ValueError(
            "project_binding: project_id 不能等于 chat_id（看起来是参数填错了）"
            " (project_id equals chat_id: check the arguments)"
        )

    conn = _connect()
    try:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT project_id FROM project_groups WHERE chat_id = ?", (cid,)
        ).fetchone()
        if row is not None and str(row["project_id"] or "").strip() == pid:
            status = STATUS_ALREADY_BOUND
        elif row is None:
            conn.execute(
                "INSERT INTO project_groups (chat_id, project_id, bound_by, note) "
                "VALUES (?, ?, ?, ?)",
                (cid, pid, actor, clean_note),
            )
            status = STATUS_BOUND
        else:
            conn.execute(
                "UPDATE project_groups SET project_id = ?, bound_by = ?, "
                "bound_at = datetime('now','localtime'), note = ? WHERE chat_id = ?",
                (pid, actor, clean_note, cid),
            )
            status = STATUS_REBOUND
        conn.commit()
        fresh = conn.execute(
            "SELECT chat_id, project_id, bound_by, bound_at, note "
            "FROM project_groups WHERE chat_id = ?",
            (cid,),
        ).fetchone()
    finally:
        conn.close()

    binding = _row_to_binding(fresh, status=status)
    if status != STATUS_ALREADY_BOUND:
        audit_event(
            "bind",
            chat_id=cid,
            project_id=pid,
            actor=actor,
            outcome=status,
            detail=clean_note,
        )
    return binding


def unbind(chat_id: str) -> bool:
    """解绑；**真的删掉了行**才返回 ``True``（未绑 / 库错 ⇒ ``False``，不抛）."""
    cid = str(chat_id or "").strip()
    if not cid:
        return False
    project_id = ""
    try:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT project_id FROM project_groups WHERE chat_id = ?", (cid,)
            ).fetchone()
            if row is None:
                return False
            project_id = str(row["project_id"] or "")
            conn.execute("DELETE FROM project_groups WHERE chat_id = ?", (cid,))
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("project_binding: unbind failed (chat=%s): %s", cid, exc)
        return False

    audit_event("unbind", chat_id=cid, project_id=project_id, outcome=STATUS_UNBOUND)
    return True


# ── 审计 · Audit（复用 audit.db 既有通道）──────────────────────────────

def audit_event(
    action: str,
    *,
    chat_id: str = "",
    project_id: str = "",
    actor: str = "",
    outcome: str = "",
    detail: str = "",
) -> None:
    """把一次绑定动作写进 ``audit.db`` 的 ``decision_audit``（**失败不阻断**）.

    为什么用 ``decision_audit`` 而不是新表：audit.db 已经是「谁做了什么」的既有
    通道（出站投递、中断、注入都走这里），再加一张表等于把审计面拆成两处。
    ``decision_type='project_binding'`` 是检索键；``context_snapshot`` 存结构化
    JSON（群 / 项目 / 操作人 / 结果 / 说明），``created_at`` 就是发生时间。
    """
    payload = {
        "action": str(action or ""),
        "chat_id": str(chat_id or ""),
        "project_id": str(project_id or ""),
        "actor": str(actor or ""),
        "outcome": str(outcome or ""),
        "detail": str(detail or ""),
    }
    summary = (
        f"{payload['action']} chat={payload['chat_id']} "
        f"project={payload['project_id']} by={payload['actor'] or 'unknown'} "
        f"outcome={payload['outcome']}"
    )
    if payload["detail"]:
        summary += f" note={payload['detail']}"
    try:
        from ..security.audit import create_audit_logger

        create_audit_logger().log_decision(
            session_id=payload["chat_id"] or "project_binding",
            decision_type="project_binding",
            summary=summary,
            context_snapshot=json.dumps(payload, ensure_ascii=False),
        )
    except Exception as exc:  # noqa: BLE001 - 审计失败绝不阻断绑定
        logger.warning("project_binding: audit write failed (%s): %s", summary, exc)


__all__ = [
    "CONNECT_TIMEOUT",
    "SCHEMA_SQL",
    "STATUS_ALREADY_BOUND",
    "STATUS_BOUND",
    "STATUS_REBOUND",
    "STATUS_UNBOUND",
    "Binding",
    "audit_event",
    "bind",
    "db_path",
    "ensure_schema",
    "get_binding",
    "resolve",
    "unbind",
]
