"""0.6.0 / #407 M1a · 迁移 062：全局状态 / 角色 / 迁移策略数据模型。

真源：0.6.0 设计《可编辑的状态、角色与迁移策略》(issue #407) §3 / §4 / §5 / §7。

口径（每条都是真实建库 / 现跑查询，不是文档复述）：

1. 新增迁移 **062**（flow latest 62；runtime 仍 035；升级支持基线仍 043）。
2. 新鲜库 seed：内置状态 7（open / in_progress / resolved / reviewed / accepted /
   reopen / done）、内置角色 5（handler / reviewer / qa / pm / issue_owner）、
   内置默认策略 `default`（builtin、只读、initial_status=open）与 14 条默认迁移边；
   `any_developer` 全部 0；`confirm_*` 含 `issue_owner` + `pm`；
   `reopen_accepted` 不配置任何角色（固定 Verifier / 人类 Issue owner 原路径）。
3. 新列：`issues.workflow_policy_key`（默认 `default`）、`flow_tasks.role_key`
   （默认 `handler`）—— 新鲜库与老库列序一致（只在 `_RUNTIME_COLUMN_DDL` 声明）。
4. 老库自愈回填：`reviewer_uid -> reviewer`、`qa_uid -> qa`、`owner -> issue_owner`、
   `assignee -> handler`（空值 / 纯空白不建行）；`issues.status` 既有值不改。
5. 幂等：seed `INSERT OR IGNORE`、回填只补空值 / 只插缺行；第二次 `ensure_schema()`
   零行改动；迁移 062 重放不报 duplicate column、不产生重复行；自定义行不被覆盖。
6. 无行为变化：默认列落值 + 既有 Issue 生命周期（create / start / resolve）照旧。

定向测试（不跑全量、不起网关）。
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import _flow_foundation_db as fx

from shepherd import schema_baseline as sb
from shepherd.flow import commands, subjects
from shepherd.flow import db as flow_db
from shepherd.migration_runner import MigrationRunner

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = REPO_ROOT / "src" / "shepherd" / "migrations"
MIGRATION_062 = MIGRATIONS / "062_workflow_foundation.sql"

#: 062 新增的表（依赖倒序：删表时按这个顺序删，最后删状态 / 角色两张父表）。
NEW_TABLES = (
    "issue_roles",
    "project_workflow_bindings",
    "workflow_transition_roles",
    "workflow_transitions",
    "workflow_policies",
    "workflow_role_presets",
    "workflow_roles",
    "workflow_statuses",
)

#: 内置状态：key -> (category, semantic)
BUILTIN_STATUSES = {
    "open": ("todo", "open"),
    "assigned": ("todo", "assigned"),
    "in_progress": ("in_progress", "in_progress"),
    "resolved": ("in_progress", "resolved"),
    "reviewed": ("in_progress", "reviewed"),
    "accepted": ("in_progress", "accepted"),
    "reopen": ("todo", "reopen"),
    "done": ("done", "done"),
}

BUILTIN_ROLES = {"handler", "reviewer", "qa", "pm", "issue_owner"}

#: 默认迁移矩阵（硬编码期望，不从被测代码反推）
#: transition_key -> (from_status, to_status, effect, allow_any_developer, require_reason)
DEFAULT_TRANSITIONS = {
    "start_open": ("open", "in_progress", "start", 0, 0),
    "start_assigned": ("assigned", "in_progress", "start", 0, 0),
    "resolve_open": ("open", "resolved", "resolve", 0, 0),
    "resolve_assigned": ("assigned", "resolved", "resolve", 0, 0),
    "resolve_in_progress": ("in_progress", "resolved", "resolve", 0, 0),
    "start_reopen": ("reopen", "in_progress", "start", 0, 0),
    "resolve_reopen": ("reopen", "resolved", "resolve", 0, 0),
    "review_resolved": ("resolved", "reviewed", "review_pass", 0, 0),
    "qa_resolved": ("resolved", "accepted", "qa_pass", 0, 0),
    "confirm_resolved": ("resolved", "done", "confirm", 0, 0),
    "reopen_resolved": ("resolved", "reopen", "reopen", 0, 1),
    "qa_reviewed": ("reviewed", "accepted", "qa_pass", 0, 0),
    "confirm_reviewed": ("reviewed", "done", "confirm", 0, 0),
    "reopen_reviewed": ("reviewed", "reopen", "reopen", 0, 1),
    "confirm_accepted": ("accepted", "done", "confirm", 0, 0),
    "reopen_accepted": ("accepted", "reopen", "reopen", 0, 1),
}

#: 默认迁移权限矩阵（角色 OR 语义）
DEFAULT_TRANSITION_ROLES = {
    "start_open": {"handler"},
    "start_assigned": {"handler"},
    "resolve_open": {"handler"},
    "resolve_assigned": {"handler"},
    "resolve_in_progress": {"handler"},
    "start_reopen": {"handler"},
    "resolve_reopen": {"handler"},
    "review_resolved": {"reviewer"},
    "qa_resolved": {"qa"},
    "confirm_resolved": {"issue_owner", "pm"},
    "reopen_resolved": {"reviewer"},
    "qa_reviewed": {"qa"},
    "confirm_reviewed": {"issue_owner", "pm"},
    "reopen_reviewed": {"qa"},
    "confirm_accepted": {"issue_owner", "pm"},
    "reopen_accepted": set(),  # 固定 Verifier / 人类 Issue owner 路径，不开放配置
}


# ── helpers ────────────────────────────────────────────────────────────────


def _rows(db_path, sql: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _tables(db_path) -> set[str]:
    return {r[0] for r in _rows(db_path, "SELECT name FROM sqlite_master WHERE type='table'")}


def _table_digest(db_path) -> dict[str, tuple[int, str]]:
    """逐表行内容摘要 + 行数（幂等判据）。"""
    conn = sqlite3.connect(db_path)
    try:
        tables = sorted(
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        )
        out: dict[str, tuple[int, str]] = {}
        for table in tables:
            cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
            order = ", ".join(f'"{c}"' for c in cols)
            h = hashlib.sha256()
            count = 0
            for row in conn.execute(f'SELECT {order} FROM "{table}" ORDER BY 1'):
                h.update(repr(tuple(row)).encode("utf-8", "replace"))
                count += 1
            out[table] = (count, h.hexdigest())
        return out
    finally:
        conn.close()


def _downgrade_to_pre_062(db_path) -> None:
    """把 062 之后的库降回「062 之前」形态（模拟老库 / 迁移前）。"""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("ALTER TABLE issues DROP COLUMN workflow_policy_key")
        conn.execute("ALTER TABLE flow_tasks DROP COLUMN role_key")
        for table in NEW_TABLES:
            conn.execute(f"DROP TABLE {table}")
        conn.execute("DELETE FROM schema_flags WHERE name = 'workflow_foundation_v1'")
        conn.execute("DELETE FROM schema_flags WHERE name = 'issue_assigned_status_v1'")
        conn.commit()
    finally:
        conn.close()


def _seed_legacy_rows(db_path) -> None:
    """写入存量业务行：Issue（责任槽位各种组合）、Phase、Task。"""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO projects (id, name, project_key) VALUES ('prj-wf', 'WF', 'WF')"
        )
        conn.execute(
            "INSERT INTO issues (id, title, status, assignee, owner, project_id,"
            " reviewer_uid, qa_uid)"
            " VALUES ('i-full', 'full', 'in_progress', 'u-hand', 'u-own', 'prj-wf',"
            " 'u-rev', 'u-qa')"
        )
        conn.execute(
            "INSERT INTO issues (id, title, status, project_id, assignee, owner,"
            " reviewer_uid, qa_uid)"
            " VALUES ('i-empty', 'empty', 'open', 'prj-wf', '', '', '', '')"
        )
        conn.execute(
            "INSERT INTO issues (id, title, status, project_id, assignee, owner,"
            " reviewer_uid, qa_uid)"
            " VALUES ('i-blank', 'blank', 'resolved', 'prj-wf', '  ', '   ', '  ', '   ')"
        )
        conn.execute(
            "INSERT INTO issues (id, title, status, project_id, assignee)"
            " VALUES ('i-handler', 'handler only', 'done', 'prj-wf', '  u-hand2  ')"
        )
        conn.execute(
            "INSERT INTO flow_phases (id, issue_id, title, sequence)"
            " VALUES ('ph-wf', 'i-full', 'Phase', 1)"
        )
        conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence)"
            " VALUES ('tk-wf', 'ph-wf', 'i-full', 'Task', 1)"
        )
        conn.commit()
    finally:
        conn.close()


# ── ① 迁移编号与契约 ──────────────────────────────────────────────────────


def test_migration_062_exists_and_is_latest():
    assert MIGRATION_062.is_file()
    # 0.6.0 · #408：063_claim_lease_expiry.sql 起 latest 前进到 63（062 仍在，不是最新）
    # 0.6.0 · #269：064_version_release_guard.sql 起 latest 前进到 64
    # 0.6.0 · #326：065_task_key_rekey.sql 起 latest 前进到 65
    # 0.6.0 · #419：066_project_role_selection.sql 起 latest 前进到 66
    # 0.7.0 · #432 M0：067_automation_foundation.sql 起 latest 前进到 67
    # 0.7.1 · #260 M1：068_custom_fields.sql 起 latest 前进到 68
    # 0.7.2 · #461-A：069_avatar_gateway_session_id.sql 起 latest 前进到 69
    # （后续合法迁移可继续推进 —— 这里只守「062 仍在 + 序号不倒退」。）
    assert sb.latest_schema_version(MIGRATIONS) >= 68
    assert sb.MIN_SUPPORTED_SCHEMA == 43  # 升级支持基线不变


# ── ② 新鲜库：seed 内置状态 / 角色 / 默认策略与迁移矩阵 ──────────────────


def test_fresh_db_seeds_builtin_statuses_roles_policy_and_matrix(tmp_path):
    db_path = str(tmp_path / "fresh.db")
    flow_db.ensure_schema(db_path)

    assert set(NEW_TABLES) <= _tables(db_path)
    assert flow_db.missing_runtime_schema(db_path)["missing_tables"] == []
    assert flow_db.missing_runtime_schema(db_path)["missing_columns"] == []

    # 内置状态 8（含 0.8.2 · #540 的 assigned）：semantic 同名、builtin=1、无删除标记
    statuses = _rows(
        db_path,
        "SELECT key, category, semantic, builtin, deleted_at_ms, revision"
        " FROM workflow_statuses ORDER BY rowid",
    )
    assert {row[0] for row in statuses} == set(BUILTIN_STATUSES)
    assert len(statuses) == 8
    for key, category, semantic, builtin, deleted_at_ms, revision in statuses:
        assert (category, semantic) == BUILTIN_STATUSES[key]
        assert builtin == 1
        assert deleted_at_ms is None
        assert revision == 1

    # 内置角色 5：builtin=1、通用（business_line_key 空串）
    roles = _rows(
        db_path,
        "SELECT key, builtin, business_line_key, deleted_at_ms, revision"
        " FROM workflow_roles ORDER BY rowid",
    )
    assert {row[0] for row in roles} == BUILTIN_ROLES
    assert len(roles) == 5
    assert all(r[1] == 1 and r[2] == "" and r[3] is None and r[4] == 1 for r in roles)

    # 内置默认策略：builtin=1、只读、initial_status=open、唯一一行
    policies = _rows(
        db_path,
        "SELECT policy_key, name, initial_status, builtin, revision FROM workflow_policies",
    )
    assert policies == [("default", "Default", "open", 1, 1)]

    # 默认迁移矩阵：16 条边（含 073 的 start_assigned / resolve_assigned）；any_developer 全部 0；reopen 类 require_reason=1
    transitions = _rows(
        db_path,
        "SELECT transition_key, from_status, to_status, effect,"
        " allow_any_developer, require_reason FROM workflow_transitions"
        " WHERE policy_key = 'default'",
    )
    actual = {row[0]: tuple(row[1:]) for row in transitions}
    assert actual == DEFAULT_TRANSITIONS
    assert len(transitions) == 16
    assert all(row[4] == 0 for row in transitions)  # allow_any_developer 默认全关
    for row in transitions:
        if row[3] == "reopen":
            assert row[5] == 1

    # 默认迁移权限矩阵：confirm 三个入口都含 issue_owner + pm；reopen_accepted 不配置角色
    role_rows = _rows(
        db_path,
        "SELECT transition_key, role_key FROM workflow_transition_roles"
        " WHERE policy_key = 'default'",
    )
    actual_roles: dict[str, set[str]] = {}
    for transition_key, role_key in role_rows:
        actual_roles.setdefault(transition_key, set()).add(role_key)
    # 无角色行的迁移（reopen_accepted）不出现在 transition_roles 里 ⇒ 逐条比"有角色的"
    assert actual_roles == {k: v for k, v in DEFAULT_TRANSITION_ROLES.items() if v}
    for key in ("confirm_resolved", "confirm_reviewed", "confirm_accepted"):
        assert actual_roles[key] == {"issue_owner", "pm"}
    assert "reopen_accepted" not in actual_roles

    # 数据层引用完整（每条边走真实状态 / 角色目录）
    assert {r[0] for r in _rows(db_path, "SELECT key FROM workflow_statuses")} == set(
        BUILTIN_STATUSES
    )
    assert {
        r[0] for r in _rows(db_path, "SELECT from_status FROM workflow_transitions")
    } | {
        r[0] for r in _rows(db_path, "SELECT to_status FROM workflow_transitions")
    } <= set(BUILTIN_STATUSES)
    assert {r[0] for r in _rows(db_path, "SELECT DISTINCT role_key FROM workflow_transition_roles")} <= set(
        BUILTIN_ROLES
    )

    # 全新库：预设 / 绑定 / issue_roles 都是空的（不伪造分配）
    for table in ("workflow_role_presets", "project_workflow_bindings", "issue_roles"):
        assert _rows(db_path, f"SELECT count(*) FROM {table}") == [(0,)]


def test_fresh_db_new_columns_default_to_builtin(tmp_path):
    db_path = str(tmp_path / "fresh-cols.db")
    flow_db.ensure_schema(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-x', 'X', 'X')")
        conn.execute(
            "INSERT INTO issues (id, title, project_id) VALUES ('i-x', 't', 'prj-x')"
        )
        conn.execute(
            "INSERT INTO flow_phases (id, issue_id, title, sequence) VALUES ('p-x', 'i-x', 'p', 1)"
        )
        conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence)"
            " VALUES ('t-x', 'p-x', 'i-x', 't', 1)"
        )
        conn.commit()
    finally:
        conn.close()
    assert _rows(db_path, "SELECT workflow_policy_key FROM issues WHERE id='i-x'") == [("default",)]
    assert _rows(db_path, "SELECT role_key FROM flow_tasks WHERE id='t-x'") == [("handler",)]


# ── ③ 老库：自愈补列 + 回填 issue_roles / 策略 key / 角色 key ─────────────


def test_legacy_db_self_heals_and_backfills_without_touching_status(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    flow_db.ensure_schema(db_path)
    _seed_legacy_rows(db_path)
    _downgrade_to_pre_062(db_path)

    # 降级确认：062 的列与表都不在
    assert "workflow_policy_key" not in {
        r[1] for r in _rows(db_path, "PRAGMA table_info(issues)")
    }
    assert "role_key" not in {r[1] for r in _rows(db_path, "PRAGMA table_info(flow_tasks)")}
    assert not (set(NEW_TABLES) & _tables(db_path))

    flow_db.ensure_schema(db_path)

    # 补列 + seed
    assert "workflow_policy_key" in {r[1] for r in _rows(db_path, "PRAGMA table_info(issues)")}
    assert "role_key" in {r[1] for r in _rows(db_path, "PRAGMA table_info(flow_tasks)")}
    assert _rows(db_path, "SELECT count(*) FROM workflow_statuses") == [(8,)]
    assert _rows(db_path, "SELECT count(*) FROM workflow_roles") == [(5,)]
    assert _rows(db_path, "SELECT count(*) FROM workflow_transitions") == [(16,)]

    # 既有 Issue / Task 回填默认值；issues.status 逐字不变
    assert _rows(
        db_path, "SELECT id, status, workflow_policy_key FROM issues ORDER BY id"
    ) == [
        ("i-blank", "resolved", "default"),
        ("i-empty", "open", "default"),
        ("i-full", "in_progress", "default"),
        ("i-handler", "done", "default"),
    ]
    assert _rows(db_path, "SELECT id, role_key FROM flow_tasks") == [("tk-wf", "handler")]

    # issue_roles 回填：有值才建行、TRIM 掉空白、source='migrated'
    assert _rows(
        db_path,
        "SELECT issue_id, role_key, assignee_uid, source, assigned_by, assigned_at_ms"
        " FROM issue_roles ORDER BY issue_id, role_key",
    ) == [
        ("i-full", "handler", "u-hand", "migrated", "", 0),
        ("i-full", "issue_owner", "u-own", "migrated", "", 0),
        ("i-full", "qa", "u-qa", "migrated", "", 0),
        ("i-full", "reviewer", "u-rev", "migrated", "", 0),
        ("i-handler", "handler", "u-hand2", "migrated", "", 0),
    ]


def test_second_ensure_schema_is_idempotent_and_preserves_custom_rows(tmp_path):
    db_path = str(tmp_path / "idem.db")
    flow_db.ensure_schema(db_path)
    _seed_legacy_rows(db_path)
    _downgrade_to_pre_062(db_path)
    flow_db.ensure_schema(db_path)

    first = _table_digest(db_path)
    flow_db.ensure_schema(db_path)
    assert _table_digest(db_path) == first  # 第二遍零行改动

    # 自定义状态 / 角色 / 策略 + 编辑过的内置 label
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO workflow_statuses (key, label, category, builtin, revision)"
            " VALUES ('triaged', 'Triaged', 'todo', 0, 1)"
        )
        conn.execute(
            "INSERT INTO workflow_roles (key, label, builtin, business_line_key, revision)"
            " VALUES ('tester', 'Tester', 0, 'pay', 1)"
        )
        conn.execute(
            "INSERT INTO workflow_policies (policy_key, name, initial_status, builtin, revision)"
            " VALUES ('pay-flow', 'Pay flow', 'open', 0, 1)"
        )
        conn.execute("UPDATE workflow_statuses SET label = '待处理' WHERE key = 'open'")
        conn.commit()
    finally:
        conn.close()

    # 清掉一次性标记 ⇒ 强制重跑 seed / 回填：自定义行不被覆盖、编辑的 label 不被重置
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM schema_flags WHERE name = 'workflow_foundation_v1'")
        conn.execute("DELETE FROM schema_flags WHERE name = 'issue_assigned_status_v1'")
        conn.commit()
    finally:
        conn.close()
    flow_db.ensure_schema(db_path)

    assert _rows(db_path, "SELECT label FROM workflow_statuses WHERE key='open'") == [("待处理",)]
    assert _rows(db_path, "SELECT count(*) FROM workflow_statuses") == [(9,)]
    assert _rows(db_path, "SELECT business_line_key FROM workflow_roles WHERE key='tester'") == [("pay",)]
    assert _rows(db_path, "SELECT count(*) FROM workflow_roles") == [(6,)]
    assert _rows(db_path, "SELECT count(*) FROM workflow_policies") == [(2,)]
    assert _rows(db_path, "SELECT count(*) FROM issue_roles") == [(5,)]
    assert _rows(db_path, "SELECT count(*) FROM workflow_transitions") == [(16,)]


# ── ④ 迁移 062 自身幂等 / 升级窗口安全 ──────────────────────────────────


def _apply_migration_062(db_path: str) -> None:
    runner = MigrationRunner(db_path)
    runner.ensure_schema_version_table()
    pending = [m for m in runner.get_pending_migrations() if m.version == 62]
    assert len(pending) == 1, pending
    runner.apply(pending[0])


def test_migration_062_seeds_and_backfills_then_reapply_is_idempotent(tmp_path):
    db_path = str(tmp_path / "migrate62.db")
    flow_db.ensure_schema(db_path)
    _seed_legacy_rows(db_path)
    _downgrade_to_pre_062(db_path)

    _apply_migration_062(db_path)
    counts = lambda: [
        _rows(db_path, f"SELECT count(*) FROM {t}")[0][0]
        for t in (
            "workflow_statuses",
            "workflow_roles",
            "workflow_policies",
            "workflow_transitions",
            "workflow_transition_roles",
            "issue_roles",
        )
    ]
    assert counts() == [7, 5, 1, 14, 16, 5]
    assert _rows(db_path, "SELECT workflow_policy_key FROM issues WHERE id='i-empty'") == [("default",)]
    assert _rows(db_path, "SELECT role_key FROM flow_tasks WHERE id='tk-wf'") == [("handler",)]

    # 重放 062（删掉账本行）：ADD COLUMN 被存在性预检跳过，seed / 回填 OR IGNORE
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM schema_version WHERE version = 62")
        conn.commit()
    finally:
        conn.close()
    _apply_migration_062(db_path)

    assert counts() == [7, 5, 1, 14, 16, 5]
    assert [r[1] for r in _rows(db_path, "PRAGMA table_info(issues)")].count("workflow_policy_key") == 1
    assert [r[1] for r in _rows(db_path, "PRAGMA table_info(flow_tasks)")].count("role_key") == 1
    assert _rows(db_path, "SELECT version FROM schema_version WHERE version = 62") == [(62,)]


# ── ⑤ 无行为变化：既有 Issue 生命周期照旧 ────────────────────────────────


def test_existing_issue_lifecycle_is_unchanged_with_seeded_workflow_tables(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    db_path = tmp_path / "behavior.db"
    conn = fx.make_db(db_path)
    prj = "prj-wf-behavior"
    dev = "agent-wf-dev"
    human = "human-wf"
    fx.add_project(conn, prj)
    fx.add_account(conn, human, kind="human")
    fx.add_account(conn, dev, owner_uid=human)
    fx.bind_agent(dev, human)
    fx.add_member(conn, dev, "developer", project_id=prj)

    cred = subjects.Credential(dev, key_label="k-dev", authz_revision=1, owner_uid=human)
    created = commands.create_issue(
        cred,
        project_id=prj,
        title="0.6.0 behavior smoke",
        content="c",
        phases=[{"title": "p1", "tasks": [{"title": "t1"}]}],
    )
    assert created.ok, created.to_dict()
    iid = str(created.data["issue_id"])
    # 把经办人设为该 developer（start 的责任身份判据），再走既有 start 路径
    conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (dev, iid))
    conn.commit()

    started = commands.start(cred, story_id=iid)
    assert started.ok, started.to_dict()
    assert str(conn.execute("SELECT status FROM issues WHERE id = ?", (iid,)).fetchone()[0]) == "in_progress"

    # 新列默认值落在真实命令路径创建的 Issue / Task 上
    assert conn.execute(
        "SELECT workflow_policy_key FROM issues WHERE id = ?", (iid,)
    ).fetchone()[0] == "default"
    task_roles = [
        row[0]
        for row in conn.execute(
            "SELECT role_key FROM flow_tasks WHERE issue_id = ?", (iid,)
        )
    ]
    assert task_roles and set(task_roles) == {"handler"}
    conn.close()


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 0.8.2 · #540 · Issue 层 assigned 状态（迁移 073 + 常量 + 语义字典）
# ══════════════════════════════════════════════════════════════════════════

MIGRATION_073 = MIGRATIONS / "073_issue_assigned_status.sql"


def _apply_migration_073(db_path: str) -> None:
    runner = MigrationRunner(db_path)
    runner.ensure_schema_version_table()
    pending = [m for m in runner.get_pending_migrations() if m.version == 73]
    assert len(pending) == 1, pending
    runner.apply(pending[0])


def _strip_073(db_path: str) -> None:
    """把库降到「073 之前」形态：撤掉 073 的三类 seed 行 + 运行时标记。"""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "DELETE FROM workflow_transition_roles"
            " WHERE transition_key IN ('start_assigned', 'resolve_assigned')"
        )
        conn.execute(
            "DELETE FROM workflow_transitions"
            " WHERE transition_key IN ('start_assigned', 'resolve_assigned')"
        )
        conn.execute("DELETE FROM workflow_statuses WHERE key = 'assigned'")
        conn.execute("DELETE FROM schema_flags WHERE name = 'issue_assigned_status_v1'")
        conn.commit()
    finally:
        conn.close()


def test_073_builtin_catalog_constants_match_seeded_rows(tmp_path):
    """内置常量（不依赖库）与 fresh 库 seed 同一口径：8 状态 / 16 条边 / 2 条 handler 角色行。"""
    from shepherd.flow import status_policy, workflow_config

    assert "assigned" in workflow_config.BUILTIN_STATUS_KEYS
    assert len(workflow_config.BUILTIN_STATUS_KEYS) == 8
    builtin = status_policy._builtin_policy()
    edges = {t.transition_key: (t.from_status, t.to_status, t.effect, t.roles) for t in builtin.transitions}
    assert len(builtin.transitions) == 16
    assert edges["start_assigned"] == ("assigned", "in_progress", "start", ("handler",))
    assert edges["resolve_assigned"] == ("assigned", "resolved", "resolve", ("handler",))

    db_path = str(tmp_path / "fresh-073.db")
    flow_db.ensure_schema(db_path)
    assert _rows(
        db_path,
        "SELECT builtin FROM workflow_statuses WHERE key = 'assigned'",
    ) == [(1,)]
    assert _rows(
        db_path,
        "SELECT transition_key, role_key FROM workflow_transition_roles"
        " WHERE transition_key IN ('start_assigned', 'resolve_assigned') ORDER BY transition_key",
    ) == [("resolve_assigned", "handler"), ("start_assigned", "handler")]


def test_migration_073_backfills_and_is_idempotent(tmp_path):
    db_path = str(tmp_path / "migrate73.db")
    flow_db.ensure_schema(db_path)
    _strip_073(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-73', 'P73', 'P73')")
        # i-open：#539 漏网的 open + assignee 任务 ⇒ 073 把任务扶正 + Issue 变 assigned
        conn.execute(
            "INSERT INTO issues (id, title, status, project_id) VALUES ('i-open', 'o', 'open', 'prj-73')"
        )
        conn.execute(
            "INSERT INTO flow_phases (id, issue_id, title, sequence) VALUES ('ph-73a', 'i-open', 'P', 1)"
        )
        conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee)"
            " VALUES ('tk-open', 'ph-73a', 'i-open', 'a', 1, 'open', 'u-a')"
        )
        # i-prog：open + in_progress 任务 ⇒ 迁移不猜执行态，Issue 保持 open
        conn.execute(
            "INSERT INTO issues (id, title, status, project_id) VALUES ('i-prog', 'p', 'open', 'prj-73')"
        )
        conn.execute(
            "INSERT INTO flow_phases (id, issue_id, title, sequence) VALUES ('ph-73b', 'i-prog', 'P', 1)"
        )
        conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status)"
            " VALUES ('tk-prog', 'ph-73b', 'i-prog', 'b', 1, 'in_progress')"
        )
        # i-plain：open + 无主任务 ⇒ 保持 open
        conn.execute(
            "INSERT INTO issues (id, title, status, project_id) VALUES ('i-plain', 'q', 'open', 'prj-73')"
        )
        conn.execute(
            "INSERT INTO flow_phases (id, issue_id, title, sequence) VALUES ('ph-73c', 'i-plain', 'P', 1)"
        )
        conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status)"
            " VALUES ('tk-plain', 'ph-73c', 'i-plain', 'c', 1, 'open')"
        )
        conn.commit()
    finally:
        conn.close()

    _apply_migration_073(db_path)

    assert _rows(db_path, "SELECT builtin FROM workflow_statuses WHERE key = 'assigned'") == [(1,)]
    assert _rows(
        db_path,
        "SELECT transition_key, from_status, to_status, effect FROM workflow_transitions"
        " WHERE transition_key IN ('start_assigned', 'resolve_assigned') ORDER BY transition_key",
    ) == [
        ("resolve_assigned", "assigned", "resolved", "resolve"),
        ("start_assigned", "assigned", "in_progress", "start"),
    ]
    assert _rows(
        db_path,
        "SELECT transition_key, role_key FROM workflow_transition_roles"
        " WHERE transition_key IN ('start_assigned', 'resolve_assigned') ORDER BY transition_key",
    ) == [("resolve_assigned", "handler"), ("start_assigned", "handler")]
    # 回填结果与 revision
    assert _rows(db_path, "SELECT id, status, revision FROM issues ORDER BY id") == [
        ("i-open", "assigned", 1),
        ("i-plain", "open", 0),
        ("i-prog", "open", 0),
    ]
    assert _rows(db_path, "SELECT id, status FROM flow_tasks ORDER BY id") == [
        ("tk-open", "assigned"),
        ("tk-plain", "open"),
        ("tk-prog", "in_progress"),
    ]
    # 回填不发事件（迁移没有 actor）
    assert _rows(
        db_path, "SELECT count(*) FROM domain_events WHERE action = 'issue.status_projected'"
    ) == [(0,)]

    # 重放 073（删掉账本行）：幂等 —— 行数不变、revision 不再涨
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM schema_version WHERE version = 73")
        conn.commit()
    finally:
        conn.close()
    _apply_migration_073(db_path)
    assert _rows(db_path, "SELECT id, status, revision FROM issues ORDER BY id") == [
        ("i-open", "assigned", 1),
        ("i-plain", "open", 0),
        ("i-prog", "open", 0),
    ]


def test_runtime_self_heal_073_backfills_without_migration_runner(tmp_path):
    """生产 flow.db 不跑 MigrationRunner：ensure_schema 的幂等自愈也要落地 073 的回填。"""
    db_path = str(tmp_path / "selfheal73.db")
    flow_db.ensure_schema(db_path)
    _strip_073(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-73', 'P73', 'P73')")
        conn.execute(
            "INSERT INTO issues (id, title, status, project_id) VALUES ('i-legacy', 'l', 'open', 'prj-73')"
        )
        conn.execute(
            "INSERT INTO flow_phases (id, issue_id, title, sequence) VALUES ('ph-73', 'i-legacy', 'P', 1)"
        )
        conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee)"
            " VALUES ('tk-legacy', 'ph-73', 'i-legacy', 't', 1, 'open', 'u-a')"
        )
        conn.commit()
    finally:
        conn.close()

    flow_db.ensure_schema(db_path)

    assert _rows(db_path, "SELECT status, revision FROM issues WHERE id = 'i-legacy'") == [
        ("assigned", 1)
    ]
    assert _rows(db_path, "SELECT status FROM flow_tasks WHERE id = 'tk-legacy'") == [("assigned",)]
    assert _rows(
        db_path, "SELECT 1 FROM schema_flags WHERE name = 'issue_assigned_status_v1'"
    ) == [(1,)]


def test_status_semantics_story_dictionary_has_assigned():
    from shepherd.api import status_semantics

    story = status_semantics.RESOURCES["story"]["values"]
    assert "assigned" in story
    assert story["assigned"]["terminal"] is False
    assert "assigned" in story["assigned"]["meaning"] or "分配" in story["assigned"]["meaning"]
    assert status_semantics.SEMANTICS_VERSION == "2026-12-29"


def test_540_projection_edge_keeps_default_policy_reachable(tmp_path):
    """0.8.2 · #540：默认策略**没有** open → assigned 的人迁移边（投影写入）⇒
    可达性 / 重绑资格判定必须把 ``status_policy.PROJECTION_EDGES`` 算进图里。

    否则 ``assigned`` 在 default 里永远「不可达」：克隆 default 会 400
    ``unreachable_status``，存量 ``assigned`` Issue 也无法重绑到任何策略
    （``policy_status_nodes`` 不含它）。没引用 ``assigned`` 的策略不受投影边影响。
    """
    from shepherd.flow import status_policy, workflow_config

    db_path = str(tmp_path / "proj-edge.db")
    flow_db.ensure_schema(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        policy = status_policy.load_policy(conn, "default")
        nodes = workflow_config.policy_status_nodes(policy)
        assert "assigned" in nodes
        assert set(workflow_config.BUILTIN_STATUS_KEYS) <= nodes
        # 默认策略矩阵里确实**没有** open → assigned 这条人迁移边
        assert not any(
            t.from_status == "open" and t.to_status == "assigned" for t in policy.transitions
        )
        # 同一支可达性校验对 default 必须放行（克隆 / 改策略前置）
        workflow_config.validate_reachability(
            policy.initial_status, [t.to_dict() for t in policy.transitions]
        )
    finally:
        conn.close()

    # 没引用 assigned 的策略：投影边不生效（节点集不会被偷偷塞进 assigned）
    short = workflow_config.reachable_statuses(
        "open", [{"from_status": "open", "to_status": "in_progress"}]
    )
    assert short == {"open", "in_progress"}

