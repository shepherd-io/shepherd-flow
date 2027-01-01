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


def add_project(
    conn: sqlite3.Connection,
    project_id: str = "prj-1",
    *,
    task_required: bool = False,
    auto_resolve_on_last_task: bool = False,
) -> str:
    """造一个项目行。``task_required`` / ``auto_resolve_on_last_task`` 默认都 **False**。

    生产默认：``task_required`` = true（新 Issue 必须至少一个 Task）、
    ``auto_resolve_on_last_task`` = true（053 · 0.4.0：最后一个 Task 收口时由系统
    触发 Issue 收口）。但夹具的职责是把「与用例无关的门槛」关掉 —— 绝大多数存量
    用例建 Issue 不关心 Task 必填，也不希望「顺手验收一个 Task」就把 Issue 推成
    resolved。两个开关的默认 ON 行为分别由 ``tests/test_task_key.py`` 与
    ``tests/test_task_lifecycle.py`` 直接钉（那里显式造 true 项目）。
    """
    key = re.sub(r"[^A-Z0-9]", "", project_id.upper())[:6] or "PRJ"
    conn.execute(
        "INSERT OR IGNORE INTO projects (id, name, description, created_by, project_key,"
        " task_required, auto_resolve_on_last_task) VALUES (?, ?, '', 'tester', ?, ?, ?)",
        (
            project_id,
            f"name-{project_id}",
            key,
            1 if task_required else 0,
            1 if auto_resolve_on_last_task else 0,
        ),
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
    # #51 P5a：给「已绑定、刚进项目」的智能体补上全部 self 授权。
    # 夹具的职责是把**授权这一层**铺平，让用例验到它本来要验的那一层（项目角色 /
    # 任务责任）；授权级本身由 ``test_subjects_ownership_gate`` /
    # ``test_api_ownership_errors`` 专门验，那里用 ``bind_agent(grants=…)`` 精确控制。
    # 只在**绑定已经存在**时补（先 bind 后 add_member 的顺序），因此不影响「先 add_member
    # 再 bind」的用例 —— 那些用例自己决定授权集合。
    if not revoked:
        _top_up_self_grants(uid)


def _top_up_self_grants(uid: str) -> None:
    """按「全部 self 作用域」补授权（幂等；人类 / app / 未绑定 ⇒ 什么都不做）。"""
    from shepherd import identity_ownership as ownership

    binding = ownership.binding_of(uid)
    if binding is None or binding.status != "active":
        return
    with ownership.OwnershipStore() as store:
        conn = store.store.connection
        # 身份库与 flow 库可能是两个文件：``accounts`` 不在本库时按 agent 处理
        # （有 active 绑定本身就是 agent 的充分证据），查不到表不算错。
        try:
            kind = conn.execute("SELECT kind FROM accounts WHERE uid = ?", (uid,)).fetchone()
        except sqlite3.OperationalError:
            kind = None
        if kind is not None and str(kind["kind"]) != "agent":
            return
        for scope in ownership.SELF_SCOPES:
            conn.execute(
                "INSERT OR IGNORE INTO agent_permission_grants"
                " (agent_uid, scope, acting_as, granted_by, granted_at)"
                " VALUES (?, ?, 'self', 'test-member-topup', ?)",
                (uid, scope, "2026-01-01 00:00:00"),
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


def bind_agent(
    uid: str,
    owner_uid: str = "",
    *,
    status: str = "active",
    revision: int = 1,
    credential_revision: int | None = None,
    owner_kind: str = "human",
    owner_status: str = "active",
    grants: tuple[str, ...] | None = None,
) -> int:
    """在**测试身份账本**里落一条归属绑定，返回绑定版本（= 凭据该记的 ``authz_revision``）。

    #28 P1a 起 ``kind=agent`` 的凭据**必须有 active 归属绑定**才铸得出来
    （``mint_key`` 会拒），P1b 起**每次核验**都要过归属级（绑定有效 + 凭据版本一致 +
    owner 还活着），所以夹具必须显式造出这套事实 —— 否则既有用例会因为「agent 没主」
    而全红，而那并不是这些用例要验的东西。

    #51 P5a 起还要过**授权级**：``confirm`` 落下的那一行本来就带默认 self 七项
    （``DEFAULT_SELF_GRANTS``），夹具照抄这个语义 —— 否则每个用例都会先撞
    ``grant_missing``。要造「有绑定但没授权」的负例，显式传 ``grants=()``。

    四条刻意的取舍：

    1. **不走 ``OwnershipStore.request/confirm``**：那两个方法会 ``normalize_uid``，
       而本仓测试里大量 uid 是 ``uid-dev`` / ``human-h1`` 这类可读短名（不是 16 位
       Crockford）。夹具直接写表，语义与 ``confirm`` 落下的那一行等价。
    2. **表结构仍由真源建**：构造一次 ``OwnershipStore`` 让 ``identity.db`` 自愈，
       再往里写 —— 不手抄 DDL。
    3. **幂等**：``INSERT OR REPLACE``，同一 uid 在多个用例里重复绑定不会互相打脸。
    4. **owner 一并写进身份账本**：P1b 的归属级要判「owner 在不在账上 / 还活着吗」
       （``owner_inactive``）。绑定的语义本来就蕴含「这个人存在」——不给它补一行
       只会让每条用例先撞 ``owner_inactive``。``owner_kind`` / ``owner_status``
       留给负例（owner 被停用 / 不是人类）。

    Args:
        uid: 智能体 uid（可以是短名）。
        owner_uid: owner uid；空 ⇒ ``<uid>-owner``。
        status: 绑定状态（``active`` / ``revoked``）。
        revision: 绑定版本（撤销后重新绑定要 +1，模拟真源的状态机）。
        credential_revision: 凭据纪元；缺省 = ``revision``（老库回填后的等价形态，
            0.9.1 · B1 起与授权 CAS 版本分两轴）。
        owner_kind: owner 的主体类型（``human`` / ``app`` / ``agent``）。
        owner_status: owner 的状态（``active`` / ``disabled`` …）。
        grants: 授权集合（缺省 ``DEFAULT_SELF_GRANTS`` = ``confirm`` 的基线；
            ``()`` = 有绑定但零授权，用于 ``grant_missing`` 负例）。
    """
    from shepherd.identity_ownership import DEFAULT_SELF_GRANTS, OwnershipStore

    agent = str(uid or "").strip()
    owner = str(owner_uid or "").strip() or f"{agent}-owner"
    now = "2026-01-01 00:00:00"

    store = OwnershipStore()
    try:
        with store.store.transaction() as conn:
            for subject, kind, subject_status in (
                (agent, "agent", "active"),
                (owner, owner_kind, owner_status),
            ):
                conn.execute(
                    "INSERT OR REPLACE INTO identities"
                    " (uid, kind, handle, display_name, status, framework, created_at, updated_at)"
                    " VALUES (?, ?, NULL, '', ?, 'test', ?, ?)",
                    (subject, kind, subject_status, now, now),
                )
            conn.execute(
                "INSERT OR REPLACE INTO agent_ownership"
                " (agent_uid, owner_uid, status, revision, credential_revision,"
                "  created_at, confirmed_at, revoked_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, '', ?)",
                (
                    agent,
                    owner,
                    status,
                    int(revision),
                    int(credential_revision if credential_revision is not None else revision),
                    now,
                    now if status == "active" else "",
                    now,
                ),
            )
            # 授权行与绑定同事务（真源 ``confirm`` 就是这个语义）：默认 self 七项。
            # 先清后插 —— 同一个 uid 在不同用例里换授权集合时不会留下上一轮的残渣。
            conn.execute(
                "DELETE FROM agent_permission_grants WHERE agent_uid = ?", (agent,)
            )
            for scope in DEFAULT_SELF_GRANTS if grants is None else grants:
                conn.execute(
                    "INSERT OR IGNORE INTO agent_permission_grants"
                    " (agent_uid, scope, acting_as, granted_by, granted_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (agent, str(scope), _acting_as_of(scope), "test-fixture", now),
                )
    finally:
        store.close()
    return int(revision)


def _acting_as_of(scope: str) -> str:
    """作用域自带身份维度（``:owner`` 后缀 ⇒ ``owner``，其余 ⇒ ``self``）。

    #395：维度判据以 ``identity_ownership.scope_acting_as`` 为真源 —— 开关型作用域
    ``owner:delegate`` 不带 ``:owner`` 后缀却属于 ``owner`` 维度，按后缀猜会把它写成
    ``self`` 行，夹具就造不出「默认授权已开」的状态。
    """
    from shepherd.identity_ownership import scope_acting_as

    dimension = scope_acting_as(str(scope))
    if dimension:
        return dimension
    return "owner" if str(scope).endswith(":owner") else "self"


class Subject:
    """最小主体替身（``uid`` + ``owner_uid``），与未来 ``flow/subjects.py`` 同形。"""

    def __init__(self, uid: str, owner_uid: str = "") -> None:
        self.uid = uid
        self.owner_uid = owner_uid
