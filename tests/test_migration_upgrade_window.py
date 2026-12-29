"""0.3.1 / B0-c 验收 · 迁移支持窗口的升级路径（043 / 049 → latest）。

这些用例就是 **PR 门禁** `migration-window` 跑的核心（见
`.github/workflows/tests.yml` 的 `migration-window` job 与
`docs/design/migration-baseline.md` §四）：

- 从冻结快照 `tests/fixtures/flow_schema/v0.2.0_043.sql`（0.2.0 基线 = 043）与
  `v0.3.0_049.sql`（上一发布 = 049）各建一个临时库，写入存量业务行；
- 跑当前 `flow/db.py::ensure_schema()` → 升级到 latest（当前 053）；
- 校验当前必需对象（`agent_branches` / `agent_runs` / `agent_attempts` /
  `idx_ar_source_job` / `projects.rebase_revalidation` 等）与全新 latest 库结构一致
  （表列 / 索引 / 触发器同一集合）；
- 存量行不丢（含 044 重建的 `delivery_manifests` / `acceptance_tasks` 两张泛化表）；
- 第二次 `ensure_schema()` 幂等：`sqlite_master` 逐字不变、存量行不变；
- 低于基线的库（去掉 043 标记的 043 快照；0.2.0 之前形态的旧库）必须被拒
  （`schema_unsupported`）且不落任何部分 DDL；
- 043 / 049 自身不会被误判成 unsupported。

`001 → latest` 的全量迁移链审计不再放进 PR 门禁：见
`scripts/flow-db-migration-audit-001.py` 与 `.github/workflows/migration-audit.yml`
（夜间 / 手动）。本文件只覆盖 `043 / 049 → latest` 这条**升级支持窗口**路径。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shepherd import schema_baseline as sb
from shepherd.flow import db as flow_db

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "flow_schema"
SNAPSHOT_043 = FIXTURE_DIR / "v0.2.0_043.sql"
SNAPSHOT_049 = FIXTURE_DIR / "v0.3.0_049.sql"

#: latest 必须具备的表（0.3.0 的 agent-branch 系列 + 0.3.1 的补列/表语义）。
REQUIRED_LATEST_TABLES = {
    "issues",
    "flow_phases",
    "flow_tasks",
    "projects",
    "approval_requests",
    "delivery_manifests",
    "acceptance_tasks",
    "agent_branches",
    "agent_runs",
    "agent_attempts",
    "agent_checkpoints",
    "agent_effects",
    "agent_events",
    "agent_branch_merges",
    "agent_wake_inbox",
    "agent_run_messages",
    "project_task_seq",
    # 062 · 0.6.0 / #407 M1a · 全局状态 / 角色 / 迁移策略数据模型
    "workflow_statuses",
    "workflow_roles",
    "workflow_role_presets",
    "workflow_policies",
    "workflow_transitions",
    "workflow_transition_roles",
    "project_workflow_bindings",
    "issue_roles",
    # 066 · 0.6.0 / #419 · 项目 × 自定义角色启用选择
    "project_role_selections",
    "project_role_selection_items",
    # 067 · 0.7.0 / #432 M0 · 事件自动化基础层（规则 / run log / runner 游标与租约）
    "automation_rules",
    "automation_runs",
    "automation_runner_state",
    "automation_runner_lease",
    # 068 · 0.7.1 / #260 M1 · 自定义字段 v3（全局定义 / 值 / append-only 事件 / 项目选择两表）
    "field_defs",
    "field_values",
    "field_events",
    "project_field_selections",
    "project_field_selection_items",
    # 070 · 0.7.2 · Sprint（时间承诺轴）：Sprint 实体 + Issue ↔ Sprint 成员关系
    "project_sprints",
    "issue_sprints",
    # 072 · 0.8.0 · #213 M2 · 审批作用域 always 授权表（30 天 TTL、可撤销、不跨 profile）
    "approval_grants",
}

#: latest 必须具备的列（迁移 045/048/049/050/051/052/053 等的落点）。
REQUIRED_LATEST_COLUMNS = {
    ("agent_branches", "env_state"),
    ("agent_branches", "env_fingerprint_json"),
    ("agent_runs", "source_job_id"),
    ("agent_runs", "created_at_ms"),
    ("delivery_manifests", "manifest_json"),
    ("projects", "rebase_revalidation"),
    ("issues", "first_owner_uid"),
    ("issues", "first_owner_at_ms"),
    # 052 · Task 标识：task_key + project_id；项目级 Task 设置四列
    ("flow_tasks", "task_key"),
    ("flow_tasks", "project_id"),
    ("projects", "task_key_mode"),
    ("projects", "task_key_prefix"),
    ("projects", "task_key_padding"),
    ("projects", "task_required"),
    # 053 · Task 生命周期：项目开关 auto_resolve_on_last_task（默认 1 = ON）
    ("projects", "auto_resolve_on_last_task"),
    # 056 · Issue 业务线分类 + 绑定时刻定义摘要（0.4.0 · 卡 8 / #267，默认空串 = 未分类）
    ("issues", "business_line_key"),
    ("issues", "business_line_digest"),
    # 057 · Task 编号批次段开关（0.4.4 · #359，默认 1 = ON = 旧格式）
    ("projects", "task_key_batch_segment"),
    # 055 · 项目级 Review / QA 门禁开关（0.4.0 · 卡 7，默认 0 = OFF）
    ("projects", "review_required"),
    ("projects", "qa_required"),
    # 054 · Issue 级门禁策略覆盖与判定人槽位（0.4.0）
    ("issues", "review_policy"),
    ("issues", "qa_policy"),
    ("issues", "reviewer_uid"),
    ("issues", "qa_uid"),
    # 058 · runs 终态结果字段（0.5.0 · #314 / #315，默认 unknown / 空串）
    ("runs", "outcome"),
    ("runs", "result_summary"),
    ("runs", "error_code"),
    # 062 · 0.6.0 / #407 M1a：Issue 策略 key（默认 default）/ Task 角色 key（默认 handler）
    ("issues", "workflow_policy_key"),
    ("flow_tasks", "role_key"),
    # 063 · 0.6.0 / #408：项目级 claim 租约过期开关（默认 off = claim 不隐式过期）
    ("projects", "claim_lease_expiry"),
    # 064 · 0.6.0 / #269：版本发布守卫留痕（默认空串 = 尚未通过 release 动作发布）
    ("project_versions", "released_by"),
    ("project_versions", "release_forced_by"),
    ("project_versions", "release_reason"),
    ("project_versions", "release_snapshot_json"),
    # 069 · 0.7.2 / #461-A：分身具现 ↔ 真实 runtime 会话（默认空串 = 未知，历史行不回填）
    ("avatar_incarnations", "gateway_session_id"),
    # 070 · 0.7.2 · Sprint：项目开关列（off 默认；Sprint 写面 403 sprint_disabled）
    ("projects", "sprint_mode"),
    # 071 · 0.8.0 · #405 M1：审批决策人规范人类 uid 快照（'' = 未解析 / 机器键 / 歧义）
    ("approval_requests", "decided_by_uid"),
    # 072 · 0.8.0 · #213 M2：审批作用域（once / session / always；老行默认 once、不回填）
    ("approval_requests", "scope"),
    # 074 · 0.8.3 · #510 M1：门禁判定人模式（策略级两列，默认 independent）+ 门禁结论
    # 审计快照三列（来源 / 当时模式 / 是否同一责任主体；默认 slot / independent / 0）
    ("workflow_policies", "review_decider_mode"),
    ("workflow_policies", "qa_decider_mode"),
    ("issue_gate_results", "decider_source"),
    ("issue_gate_results", "decider_mode"),
    ("issue_gate_results", "self_decided"),
    # 075 · 0.8.3 · #434 M1：门禁结论 provenance（gate | late；默认 gate = 老行仍是
    # 真实门禁结论，绝不当成 late）
    ("issue_gate_results", "verdict_origin"),
}

#: latest 必须具备的索引（含 050 的 `idx_ar_source_job`、052 的 `idx_ft_task_key`）。
REQUIRED_LATEST_INDEXES = {
    "idx_ar_source_job",
    "idx_ar_branch",
    "idx_ar_owner",
    "idx_arm_run_request",
    "idx_awi_run_acked",
    "idx_ft_task_key",
    # 067 · 0.7.0 / #432 M0 · 事件自动化基础层
    "idx_automation_rules_project",
    "idx_automation_runs_project",
    # 068 · 0.7.1 / #260 M1 · 自定义字段（活跃 key 部分唯一索引 + 活跃 label 部分唯一索引 +
    # 类型化索引 + 选择明细索引）
    "idx_field_defs_key_active",
    "idx_field_defs_label_active",
    "idx_field_values_num",
    "idx_field_values_text",
    "idx_field_values_entity",
    "idx_field_events_entity",
    "idx_field_events_field",
    "idx_pfsi_field",
    # 069 · 0.7.2 / #461-A：按真实 runtime 会话反查具现
    "idx_av_gateway_session",
    # 070 · 0.7.2 · Sprint：项目名唯一 / 唯一 active 部分唯一索引 / 列表顺序 /
    # Issue 唯一有效成员关系 / 按 Sprint 取成员 / 按 Issue 读历史
    "idx_ps_project_name",
    "idx_ps_one_active",
    "idx_ps_project_order",
    "idx_is_one_active",
    "idx_is_sprint_active",
    "idx_is_issue_history",
    # 072 · 0.8.0 · #213 M2 · 审批作用域 always 授权的唯一键
    "idx_approval_grants_key",
}

#: 存量业务行——写进两个历史快照，升级后必须原样可读。
_SEED_SQL = """
INSERT INTO projects (id, name, project_key, display_name)
VALUES ('prj-upgrade', 'Upgrade Project', 'UPG', 'Upgrade Project');

INSERT INTO issues (id, title, content, status, project_id)
VALUES ('iss-upgrade-1', 'Upgrade row', 'kept across upgrade', 'open', 'prj-upgrade');

INSERT INTO flow_phases (id, issue_id, title, sequence, status)
VALUES ('ph-upgrade-1', 'iss-upgrade-1', 'Phase 1', 1, 'open');

INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status)
VALUES ('tk-upgrade-1', 'ph-upgrade-1', 'iss-upgrade-1', 'Task 1', 1, 'open');

INSERT INTO approval_requests (id, action, target, risk_level, requester, status, decided_by_name)
VALUES ('apr-upgrade-1', 'review', 'iss-upgrade-1', 'P1', 'tester', 'approved', 'Legacy Approver');

INSERT INTO issue_flow_bindings (issue_id, flow, bound_by, state, origin)
VALUES ('iss-upgrade-1', 'coding-flow', 'tester', 'active', 'legacy');

INSERT INTO delivery_manifests
  (delivery_id, task_id, run_id, claim_id, fence, artifacts_json,
   manifest_digest, submitted_by_uid, submitted_at_ms)
VALUES
  ('dm-upgrade-1', 'tk-upgrade-1', 'run-legacy-1', 'claim-legacy-1', 1, '[]',
   'digest-legacy-1', 'uid-tester', 1700000000000);

INSERT INTO acceptance_tasks
  (acceptance_id, delivery_id, criteria_version, assignee_uid, created_at_ms)
VALUES
  ('acc-upgrade-1', 'dm-upgrade-1', 'v1', 'uid-reviewer', 1700000001000);
"""


# ── helpers ────────────────────────────────────────────────────────────────


def _build_from_snapshot(tmp_path: Path, snapshot: Path, *, seed: bool = True) -> str:
    db_path = tmp_path / f"{snapshot.stem}-upgrade.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(snapshot.read_text(encoding="utf-8"))
        if seed:
            conn.executescript(_SEED_SQL)
        conn.commit()
    finally:
        conn.close()
    return str(db_path)


def _fresh_latest_db(tmp_path: Path) -> str:
    db_path = str(tmp_path / "fresh-latest.db")
    flow_db.ensure_schema(db_path)
    return db_path


def _schema_objects(db_path: str) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
    finally:
        conn.close()


def _table_shape(db_path: str) -> dict[str, list[tuple]]:
    """表 → 列定义（名称 / 类型 / NOT NULL / 默认值 / PK 序号），按列序。"""
    conn = sqlite3.connect(db_path)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {
            table: [
                (row[1], row[2], int(row[3]), row[4], int(row[5]))
                for row in conn.execute(f'PRAGMA table_info("{table}")')
            ]
            for table in tables
        }
    finally:
        conn.close()


def _object_names(db_path: str) -> dict[str, set[str]]:
    conn = sqlite3.connect(db_path)
    try:
        out: dict[str, set[str]] = {"table": set(), "index": set(), "trigger": set(), "view": set()}
        for kind, name in conn.execute(
            "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        ):
            out.setdefault(kind, set()).add(name)
        return out
    finally:
        conn.close()


def _columns(db_path: str, table: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    finally:
        conn.close()


def _row(db_path: str, sql: str, params: tuple = ()) -> tuple | None:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchone()
    finally:
        conn.close()


def _exec(db_path: str, sql: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()


def _table_digest(db_path: str) -> dict[str, object]:
    """逐表行内容摘要 + 行数（幂等判据：第二次 ensure_schema 不得改动任何行）。"""
    import hashlib

    conn = sqlite3.connect(db_path)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        out: dict[str, object] = {}
        for table in tables:
            cols = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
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


def _assert_latest_objects(db_path: str) -> None:
    names = _object_names(db_path)
    missing_tables = REQUIRED_LATEST_TABLES - names["table"]
    assert not missing_tables, f"缺 latest 表: {sorted(missing_tables)}"
    missing_indexes = REQUIRED_LATEST_INDEXES - names["index"]
    assert not missing_indexes, f"缺 latest 索引: {sorted(missing_indexes)}"
    for table, column in sorted(REQUIRED_LATEST_COLUMNS):
        assert column in _columns(db_path, table), f"缺 latest 列: {table}.{column}"


def _assert_seeded_rows_preserved(db_path: str) -> None:
    assert _row(db_path, "SELECT name, project_key, display_name FROM projects WHERE id = 'prj-upgrade'") == (
        "Upgrade Project",
        "UPG",
        "Upgrade Project",
    )
    assert _row(db_path, "SELECT title, content, status FROM issues WHERE id = 'iss-upgrade-1'") == (
        "Upgrade row",
        "kept across upgrade",
        "open",
    )
    assert _row(db_path, "SELECT issue_id, title FROM flow_phases WHERE id = 'ph-upgrade-1'") == (
        "iss-upgrade-1",
        "Phase 1",
    )
    assert _row(db_path, "SELECT phase_id, title FROM flow_tasks WHERE id = 'tk-upgrade-1'") == (
        "ph-upgrade-1",
        "Task 1",
    )
    assert _row(
        db_path,
        "SELECT action, decided_by_name FROM approval_requests WHERE id = 'apr-upgrade-1'",
    ) == ("review", "Legacy Approver")
    # 071：存量审批行升级后 decided_by_uid 为空串（不回填；读侧按 decided_by 现解析）。
    assert _row(
        db_path,
        "SELECT decided_by_uid FROM approval_requests WHERE id = 'apr-upgrade-1'",
    ) == ("",)
    # 072：存量审批行升级后 scope='once'（默认 = 当时语义，不回填）；授权表为空。
    assert _row(
        db_path,
        "SELECT scope FROM approval_requests WHERE id = 'apr-upgrade-1'",
    ) == ("once",)
    assert _row(db_path, "SELECT count(*) FROM approval_grants") == (0,)
    assert _row(
        db_path,
        "SELECT flow, state FROM issue_flow_bindings WHERE issue_id = 'iss-upgrade-1'",
    ) == ("coding-flow", "active")
    # 044 会整表重建这两张泛化表 —— 存量行必须按原值搬过去（task_delivery 兼容）。
    assert _row(
        db_path,
        "SELECT task_id, run_id, manifest_digest, submitted_by_uid FROM delivery_manifests "
        "WHERE delivery_id = 'dm-upgrade-1'",
    ) == ("tk-upgrade-1", "run-legacy-1", "digest-legacy-1", "uid-tester")
    assert _row(
        db_path,
        "SELECT delivery_id, assignee_uid, state FROM acceptance_tasks "
        "WHERE acceptance_id = 'acc-upgrade-1'",
    ) == ("dm-upgrade-1", "uid-reviewer", "open")
    # 062：升级路径同样落地 seed（7 状态 / 5 角色 / 14 条默认迁移）并回填默认值；
    # 073（0.8.2 · #540）：再加第 8 个内置状态 assigned + 2 条边（16 条默认迁移）；
    # 存量 Issue 没有责任槽位 ⇒ 不伪造 issue_roles 行。
    assert _row(db_path, "SELECT count(*) FROM workflow_statuses") == (8,)
    assert _row(db_path, "SELECT count(*) FROM workflow_roles") == (5,)
    assert _row(db_path, "SELECT count(*) FROM workflow_transitions") == (16,)
    assert _row(
        db_path, "SELECT workflow_policy_key FROM issues WHERE id = 'iss-upgrade-1'"
    ) == ("default",)
    assert _row(db_path, "SELECT role_key FROM flow_tasks WHERE id = 'tk-upgrade-1'") == (
        "handler",
    )
    assert _row(db_path, "SELECT count(*) FROM issue_roles") == (0,)
    # 074（0.8.3 · #510 M1）：存量策略行升级后两个 mode 列 = 默认 independent（不回填）；
    assert _row(
        db_path,
        "SELECT review_decider_mode, qa_decider_mode FROM workflow_policies"
        " WHERE policy_key = 'default'",
    ) == ("independent", "independent")
    # 063：存量项目升级后 claim_lease_expiry='off'（默认 —— 租约到期不作为隐式过期依据）
    assert _row(
        db_path, "SELECT claim_lease_expiry FROM projects WHERE id = 'prj-upgrade'"
    ) == ("off",)
    # 070：存量项目升级后 sprint_mode='off'（默认 —— 既有 Issue 行为零变化）；
    # 两张 Sprint 表为空（不 seed / 不回填）；issues 上**不**预埋 sprint_id 列。
    assert _row(
        db_path, "SELECT sprint_mode FROM projects WHERE id = 'prj-upgrade'"
    ) == ("off",)
    assert _row(db_path, "SELECT count(*) FROM project_sprints") == (0,)
    assert _row(db_path, "SELECT count(*) FROM issue_sprints") == (0,)
    assert "sprint_id" not in _columns(db_path, "issues")
    assert "sprint_id" not in _columns(db_path, "flow_tasks")


# ── 1. 升级窗口：043 / 049 → latest ────────────────────────────────────────


@pytest.mark.parametrize(
    ("snapshot", "expected_reason"),
    [
        (SNAPSHOT_043, sb.REASON_BASELINE_MARKERS_PRESENT),
        (SNAPSHOT_049, sb.REASON_AGENT_BRANCHES_PRESENT),
    ],
    ids=["043-0.2.0", "049-0.3.0"],
)
def test_upgrade_window_snapshot_is_supported_not_unsupported(tmp_path, snapshot, expected_reason):
    """043 / 049 是受支持起点，不能误判 unsupported / unknown。"""
    db_path = _build_from_snapshot(tmp_path, snapshot, seed=False)
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_SUPPORTED
    assert detection.reason == expected_reason
    assert detection.upgradable is True
    assert detection.missing_markers == ()


@pytest.mark.parametrize(
    "snapshot",
    [SNAPSHOT_043, SNAPSHOT_049],
    ids=["043-0.2.0", "049-0.3.0"],
)
def test_upgrade_window_schema_matches_fresh_latest(tmp_path, snapshot):
    """升级到 latest 后，表 / 列 / 索引 / 触发器与全新 latest 库**结构一致**。"""
    db_path = _build_from_snapshot(tmp_path, snapshot, seed=False)
    flow_db.ensure_schema(db_path)

    _assert_latest_objects(db_path)

    fresh = _fresh_latest_db(tmp_path)
    assert _table_shape(db_path) == _table_shape(fresh)
    assert _object_names(db_path) == _object_names(fresh)
    assert sb.latest_schema_version() >= 50  # 050 的索引已在 REQUIRED_LATEST_INDEXES 里


@pytest.mark.parametrize(
    "snapshot",
    [SNAPSHOT_043, SNAPSHOT_049],
    ids=["043-0.2.0", "049-0.3.0"],
)
def test_upgrade_window_preserves_existing_rows(tmp_path, snapshot):
    """存量业务行升级后不丢（含 044 重建的 delivery_manifests / acceptance_tasks）。"""
    db_path = _build_from_snapshot(tmp_path, snapshot, seed=True)
    flow_db.ensure_schema(db_path)

    _assert_latest_objects(db_path)
    _assert_seeded_rows_preserved(db_path)
    # 新库形态的默认值落在新列上，而不是把旧行改成空/删掉。
    assert _row(
        db_path, "SELECT source_kind FROM delivery_manifests WHERE delivery_id = 'dm-upgrade-1'"
    ) == ("task_delivery",)


@pytest.mark.parametrize(
    "snapshot",
    [SNAPSHOT_043, SNAPSHOT_049],
    ids=["043-0.2.0", "049-0.3.0"],
)
def test_upgrade_window_second_ensure_schema_is_idempotent(tmp_path, snapshot):
    """第二次 `ensure_schema()` 零改动：对象 DDL 不变、行内容不变。"""
    db_path = _build_from_snapshot(tmp_path, snapshot, seed=True)
    flow_db.ensure_schema(db_path)

    schema_after_first = _schema_objects(db_path)
    rows_after_first = _table_digest(db_path)

    flow_db.ensure_schema(db_path)

    assert _schema_objects(db_path) == schema_after_first
    assert _table_digest(db_path) == rows_after_first
    _assert_seeded_rows_preserved(db_path)


# ── 2. 低于基线必须被拒（不落任何部分 DDL）─────────────────────────────────


def test_043_without_043_marker_is_rejected_without_partial_ddl(tmp_path):
    """去掉 043 标记（approval_requests.decided_by_name）的 0.2.0 库 ⇒ 被拒，不建新表。"""
    db_path = _build_from_snapshot(tmp_path, SNAPSHOT_043, seed=True)
    _exec(db_path, "ALTER TABLE approval_requests DROP COLUMN decided_by_name;")
    before = _schema_objects(db_path)

    with pytest.raises(sb.SchemaUnsupportedError) as info:
        flow_db.ensure_schema(db_path)

    exc = info.value
    assert exc.code == "schema_unsupported"
    details = exc.to_details()
    assert details["baseline_version"] == 43
    assert details["detected"] == sb.STATE_UNSUPPORTED
    assert details["reason"] == sb.REASON_BASELINE_MARKERS_MISSING
    assert details["upgrade_hint"]
    # schema 逐字不变，且没有被偷偷建出 latest 的表 / 索引。
    assert _schema_objects(db_path) == before
    names = _object_names(db_path)
    assert "agent_branches" not in names["table"]
    assert "idx_ar_source_job" not in names["index"]


def test_pre_baseline_legacy_shape_is_not_silently_upgraded(tmp_path):
    """0.2.0 之前形态的旧库（只有核心表、无基线标记）不被误升，也不被误判成新库。"""
    db_path = str(tmp_path / "legacy-pre-043.db")
    _exec(
        db_path,
        """
        CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE issues (id TEXT PRIMARY KEY, title TEXT NOT NULL);
        CREATE TABLE flow_phases (id TEXT PRIMARY KEY, issue_id TEXT NOT NULL, title TEXT NOT NULL);
        CREATE TABLE flow_tasks (id TEXT PRIMARY KEY, phase_id TEXT NOT NULL, issue_id TEXT NOT NULL, title TEXT NOT NULL);
        CREATE TABLE approval_requests (id TEXT PRIMARY KEY, action TEXT NOT NULL);
        INSERT INTO projects (id, name) VALUES ('old-prj', 'Old Project');
        INSERT INTO issues (id, title) VALUES ('old-iss', 'Old Issue');
        """,
    )
    before = _schema_objects(db_path)

    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_UNSUPPORTED
    assert detection.upgradable is False

    with pytest.raises(sb.SchemaUnsupportedError) as info:
        flow_db.ensure_schema(db_path)
    assert info.value.code == "schema_unsupported"

    assert _schema_objects(db_path) == before
    assert "agent_branches" not in _object_names(db_path)["table"]
    assert _row(db_path, "SELECT title FROM issues WHERE id = 'old-iss'") == ("Old Issue",)


def test_unknown_partial_db_is_rejected_without_ddl(tmp_path):
    """结构不完整 / 无法判定的库同样拒绝，不落任何 DDL（不是 fresh）。"""
    db_path = str(tmp_path / "partial.db")
    _exec(db_path, "CREATE TABLE issues (id TEXT PRIMARY KEY, title TEXT NOT NULL);")
    before = _schema_objects(db_path)

    with pytest.raises(sb.SchemaUnsupportedError) as info:
        flow_db.ensure_schema(db_path)
    assert info.value.to_details()["detected"] == sb.STATE_UNKNOWN

    assert _schema_objects(db_path) == before
