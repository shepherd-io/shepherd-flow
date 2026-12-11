"""批 0 地基模块测试共用的临时库（**不是** test_*.py，pytest 不收集）。

做法：先用**真实**的 ``flow_db.ensure_schema()`` 建库（不手抄 DDL，避免测试与
生产 schema 漂移）。``ensure_schema()`` 现在自己就落地 023/024/025/026 的
表与新增列，所以 ``docs/contracts/state-integrity-schema.sql`` 只作**兜底**：
列已齐就一条都不执行（再跑一遍 ``ALTER TABLE ... ADD COLUMN`` 会 duplicate column）。

``accounts`` / ``agent_relations`` 不在契约文件里（设计文档假设它们已存在，
但仓库内目前没有这两张表）—— 这里按设计语义最小化建出来，只用于验证
「子 agent 授予」「owner 级自验」两条判定的取数路径。
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACT_SQL = REPO_ROOT / "docs" / "contracts" / "state-integrity-schema.sql"

IDENTITY_DDL = """
CREATE TABLE IF NOT EXISTS accounts (
  uid         TEXT PRIMARY KEY,
  kind        TEXT NOT NULL DEFAULT 'agent',   -- human | agent
  status      TEXT NOT NULL DEFAULT 'active',  -- active | disabled（设计 §4.4 账号级撤权）
  owner_uid   TEXT NOT NULL DEFAULT '',        -- 归属关系：agent 归哪个人类
  authz_epoch INTEGER NOT NULL DEFAULT 0       -- 授权纪元：账号侧抬高 ⇒ 旧凭据作废
);
CREATE TABLE IF NOT EXISTS agent_relations (
  parent_uid TEXT NOT NULL,
  child_uid  TEXT NOT NULL,
  PRIMARY KEY (parent_uid, child_uid)
);
"""


def make_db(path: str | Path, *, with_contract: bool = True) -> sqlite3.Connection:
    """在 ``path`` 建库：存量 schema（+ 可选契约新表），返回可用的连接。"""
    from shepherd.flow import db as flow_db

    db_path = str(path)
    flow_db.DB_PATH = db_path
    flow_db.FLOW_DB_PATH = db_path
    flow_db.ensure_schema()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    if with_contract:
        # 🔴 契约层已由 ``ensure_schema()`` 自己落地（023/025/026 的部署缺口修复：
        #    生产 flow.db 不跑 MigrationRunner，表必须在运行时自愈）。这里的契约文件
        #    因此从「必装的第二步」降级为**兜底**：列已齐就一条都不执行 ——
        #    再跑一遍 ``ALTER TABLE ... ADD COLUMN`` 会 ``duplicate column name``。
        story_cols = {row[1] for row in conn.execute("PRAGMA table_info(issues)")}
        if "revision" not in story_cols or "deleted_at_ms" not in story_cols:
            conn.executescript(CONTRACT_SQL.read_text(encoding="utf-8"))
    conn.executescript(IDENTITY_DDL)
    conn.commit()
    return conn


def add_project(conn: sqlite3.Connection, project_id: str = "prj-1") -> str:
    key = re.sub(r"[^A-Z0-9]", "", project_id.upper())[:6] or "PRJ"
    conn.execute(
        "INSERT OR IGNORE INTO projects (id, name, description, created_by, project_key) "
        "VALUES (?, ?, '', 'tester', ?)",
        (project_id, f"name-{project_id}", key),
    )
    conn.commit()
    return project_id


def add_member(
    conn: sqlite3.Connection,
    uid: str,
    role: str,
    *,
    project_id: str = "prj-1",
    granted_by: str = "human-admin",
    revoked: bool = False,
) -> None:
    conn.execute(
        "INSERT INTO project_members (project_id, uid, role, granted_by, granted_at_ms, "
        "revoked_at_ms, revoked_by) VALUES (?, ?, ?, ?, ?, ?, '')",
        (
            project_id,
            uid,
            role,
            granted_by,
            1_700_000_000_000,
            1_700_000_001_000 if revoked else None,
        ),
    )
    conn.commit()


def add_account(
    conn: sqlite3.Connection, uid: str, *, kind: str = "agent", owner_uid: str = ""
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO accounts (uid, kind, owner_uid) VALUES (?, ?, ?)",
        (uid, kind, owner_uid),
    )
    conn.commit()


def add_relation(conn: sqlite3.Connection, parent_uid: str, child_uid: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO agent_relations (parent_uid, child_uid) VALUES (?, ?)",
        (parent_uid, child_uid),
    )
    conn.commit()


#: 绑定默认授予的 self 作用域：**全量 11 项**。
#:
#: 为什么不是默认七项：这批测试验的是「项目 ACL / 生命周期 / 交付」这些既有判定，
#: 不是 P1 的授权天花板。给全量 self 授权，既有用例的期望（403 只来自角色 / 状态）
#: 才与今天一致；授权判定本身由 ``tests/test_flow_ownership_gate.py`` 单独覆盖。
ALL_SELF_GRANTS: tuple[str, ...] = (
    "issue:read",
    "issue:write",
    "task:read_own",
    "task:work",
    "project:read",
    "file:read",
    "file:write",
    "task:manage",
    "version:manage",
    "project:write",
    "issue:archive",
)


def bind_agent(
    uid: str,
    owner_uid: str = "",
    *,
    grants: tuple[str, ...] | list[str] | None = None,
    status: str = "active",
    revision: int = 1,
    owner_kind: str = "human",
    owner_status: str = "active",
) -> int:
    """在**测试身份账本**里落一条归属绑定，返回绑定版本（喂给 ``Credential``）。

    #28 P1 之后 ``kind=agent`` 的每次核验都要有 active 绑定，所以夹具必须显式
    造出这条事实 —— 否则用例会因为「agent 没主」而全红（那不是这些用例要验的东西）。

    三条刻意的取舍：

    1. **不走 ``OwnershipStore.request/confirm``**：那两个方法会 ``normalize_uid``，
       而本仓测试里大量 uid 是 ``uid-dev`` / ``human-h1`` 这类可读短名（不是 16 位
       Crockford）。夹具直接写表，语义与 ``confirm`` 落下的那一行等价。
    2. **表结构仍由真源建**：先构造一次 ``OwnershipStore`` 让 ``identity.db`` 自愈，
       再往里写 —— 不手抄 DDL。
    3. **幂等**：``INSERT OR REPLACE``，同一 uid 在多个用例里重复绑定不会互相打脸。

    Args:
        uid: 智能体 uid（可以是短名）。
        owner_uid: owner uid；空 ⇒ ``<uid>-owner``。
        grants: 授予的 self 作用域；``None`` ⇒ :data:`ALL_SELF_GRANTS`。
        status: 绑定状态（``active`` / ``revoked``）。
        revision: 绑定版本；测试凭据要把同一个值当 ``authz_revision`` 传进去。
        owner_kind / owner_status: 归属链上那个人是什么、还活着吗（负例用）。
    """
    from shepherd.identity_ownership import OwnershipStore

    agent = str(uid or "").strip()
    owner = str(owner_uid or "").strip() or f"{agent}-owner"
    scopes = list(ALL_SELF_GRANTS if grants is None else grants)
    now = "2026-01-01 00:00:00"

    store = OwnershipStore()
    try:
        with store.store.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO identities"
                " (uid, kind, handle, display_name, status, framework, created_at, updated_at)"
                " VALUES (?, 'agent', NULL, '', 'active', 'test', ?, ?)",
                (agent, now, now),
            )
            conn.execute(
                "INSERT OR REPLACE INTO identities"
                " (uid, kind, handle, display_name, status, framework, created_at, updated_at)"
                " VALUES (?, ?, NULL, '', ?, 'test', ?, ?)",
                (owner, owner_kind, owner_status, now, now),
            )
            conn.execute(
                "INSERT OR REPLACE INTO agent_ownership"
                " (agent_uid, owner_uid, status, revision, created_at, confirmed_at,"
                "  revoked_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, '', ?)",
                (
                    agent,
                    owner,
                    status,
                    int(revision),
                    now,
                    now if status == "active" else "",
                    now,
                ),
            )
            conn.execute(
                "DELETE FROM agent_permission_grants WHERE agent_uid = ?", (agent,)
            )
            for scope in scopes:
                conn.execute(
                    "INSERT INTO agent_permission_grants"
                    " (agent_uid, scope, acting_as, granted_by, granted_at)"
                    " VALUES (?, ?, 'self', ?, ?)",
                    (agent, scope, owner, now),
                )
    finally:
        store.close()
    return int(revision)


class Subject:
    """最小主体替身（``uid`` + ``owner_uid``），与未来 ``flow/subjects.py`` 同形。"""

    def __init__(self, uid: str, owner_uid: str = "") -> None:
        self.uid = uid
        self.owner_uid = owner_uid
