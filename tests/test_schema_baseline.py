"""B0-a 验收 · flow.db 迁移支持基线检测与 043/049 schema 快照.

覆盖口径（见 ``docs/design/migration-baseline.md``）：

- 基线常量 ``MIN_SUPPORTED_SCHEMA == 43`` 与最新产品 schema（migrations 最大号）；
- 四态（fresh / supported / unsupported / unknown）正反用例；
- 检测只读：``sqlite_master`` 在检测前后逐字不变，空库不被建表、缺失路径不被创建；
- 两个冻结快照可从空库建出来，且真实旧快照检测为 supported；
- 去掉 043 标记的旧库 ⇒ unsupported；仅极少表 / 损坏 / 读不了 ⇒ unknown；
- ``memory.db`` 的 ``schema_version`` 账本不参与产品版本判定。

快照生成（真实 tag，不手写）：

    python3 scripts/dump-flow-schema-snapshot.py v0.2.0 tests/fixtures/flow_schema/v0.2.0_043.sql
    python3 scripts/dump-flow-schema-snapshot.py v0.3.0 tests/fixtures/flow_schema/v0.3.0_049.sql
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shepherd import schema_baseline as sb

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "flow_schema"
SNAPSHOT_043 = FIXTURE_DIR / "v0.2.0_043.sql"
SNAPSHOT_049 = FIXTURE_DIR / "v0.3.0_049.sql"
ALL_SNAPSHOTS = (SNAPSHOT_043, SNAPSHOT_049)


def _build_from_snapshot(tmp_path: Path, snapshot: Path) -> str:
    db_path = tmp_path / f"{snapshot.stem}.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(snapshot.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()
    return str(db_path)


def _exec(db_path: str, sql: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()


def _schema_dump(db_path: str) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
    finally:
        conn.close()


def _create_empty_db(path: Path) -> str:
    path.touch()
    return str(path)


# ── 常量与快照口径 ──

def test_min_supported_schema_is_043_and_not_above_latest():
    assert sb.MIN_SUPPORTED_SCHEMA == 43
    latest = sb.latest_schema_version()
    assert latest >= sb.MIN_SUPPORTED_SCHEMA
    # ⚠️ 契约变更（0.5.3 · #401）：061_phase_revision.sql 为 flow_phases 加
    # `revision` 乐观锁列 ⇒ latest 从 60 前进到 61。基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.6.0 · #407 M1a）：062_workflow_foundation.sql 新增 workflow_* /
    # issue_roles 等表与 issues.workflow_policy_key / flow_tasks.role_key 两列
    # ⇒ latest 从 61 前进到 62。基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.6.0 · #408）：063_claim_lease_expiry.sql 为 projects 加
    # `claim_lease_expiry`（off 默认 / lazy 懒清理）⇒ latest 从 62 前进到 63。
    # ⚠️ 契约变更（0.6.0 · #269）：064_version_release_guard.sql 为 project_versions 加
    # released_by / release_forced_by / release_reason / release_snapshot_json ⇒ latest 63 → 64。
    # ⚠️ 契约变更（0.6.0 · #326）：065_task_key_rekey.sql 新增守卫表
    # `task_key_rekey_guard` 并**重建** `trg_task_key_immutable`（守卫行存在才放行）
    # ⇒ latest 从 64 前进到 65。基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.6.0 · #419）：066_project_role_selection.sql 新增项目角色启用选择
    # 两张表 `project_role_selections` / `project_role_selection_items` ⇒ latest 65 → 66。
    # 基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.7.0 · #432 M0）：067_automation_foundation.sql 新增事件自动化基础层
    # 四张表 `automation_rules` / `automation_runs` / `automation_runner_state` /
    # `automation_runner_lease` ⇒ latest 66 → 67。基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.7.1 · #260 M1）：068_custom_fields.sql 新增自定义字段 v3 五张表
    # `field_defs` / `field_values` / `field_events` / `project_field_selections` /
    # `project_field_selection_items` ⇒ latest 67 → 68。基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.7.2 · #461-A）：069_avatar_gateway_session_id.sql 为
    # `avatar_incarnations` 加 `gateway_session_id`（真实 runtime 会话 id）+ 索引
    # `idx_av_gateway_session` ⇒ latest 68 → 69。基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.7.2 · 迁移 070）：070_project_sprints.sql 新增 Sprint 两张表
    # `project_sprints` / `issue_sprints` + 项目开关列 `projects.sprint_mode`
    # ⇒ latest 69 → 70。基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.8.0 · #405 M1 · 迁移 071）：071_approval_decided_by_uid.sql 为
    # `approval_requests` 加 `decided_by_uid`（规范人类 uid 快照，'' = 未解析；纯加列、
    # 无回填）⇒ latest 70 → 71。基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.8.0 · #213 M2 · 迁移 072）：072_approval_grants.sql 新增审批
    # 作用域授权表 `approval_grants`（(profile_id, pattern_key) 唯一索引）并为
    # `approval_requests` 加 `scope`（once / session / always，默认 once、无回填）
    # ⇒ latest 71 → 72。基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.8.2 · #540 · 迁移 073）：073_issue_assigned_status.sql 为
    # `workflow_statuses` 加第 8 个内置状态 `assigned`（seed）+ `workflow_transitions`
    # 新增 start_assigned / resolve_assigned 两条边 + 两条 handler 角色行，并回填存量
    # `open + 有主任务` 的 Issue / 任务行 ⇒ latest 72 → 73。基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.8.3 · #510 M1 · 迁移 074）：074_gate_decider_modes.sql 为
    # `workflow_policies` 加 review_decider_mode / qa_decider_mode（默认 independent）+
    # `issue_gate_results` 加 decider_source / decider_mode / self_decided（默认
    # slot / independent / 0）；纯加列、零回填 ⇒ latest 73 → 74。基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.8.3 · #434 M1 · 迁移 075）：075_gate_late_verdicts.sql 为
    # `issue_gate_results` 加 verdict_origin（gate | late，默认 gate = 老行仍是真实门禁
    # 结论）；纯加列、零回填 ⇒ latest 74 → 75。基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.8.3 · #537 M1 · 迁移 076）：076_user_profiles_origin.sql 为
    # `user_profiles` 加 origin（builder | legacy | manual，默认 legacy = 老行只读）；
    # 纯加列、零回填、零新表 ⇒ latest 75 → 76。基线 MIN_SUPPORTED 不动（仍 043）。
    # ⚠️ 契约变更（0.9.0 · M1 · 迁移 077）：077_memory_fact_store.sql（carrier-db:
    # memory）为 `memories` 加 keywords / trust_score / expires_at，并新建 6 张 Fact Store
    # 旁表 + `memories_fts`（FTS5，content='memories'）+ ai/ad/au 三只触发器和相关索引；
    # 纯加列 / 加表、零回填 ⇒ latest 76 → 77。基线 MIN_SUPPORTED 不动（仍 043）。
    assert latest == 77  # 077_memory_fact_store.sql


def test_snapshot_headers_match_tags_and_baseline():
    header_043 = SNAPSHOT_043.read_text(encoding="utf-8").splitlines()[:8]
    header_049 = SNAPSHOT_049.read_text(encoding="utf-8").splitlines()[:8]
    assert any("git tag v0.2.0 @" in line for line in header_043)
    assert any("git tag v0.3.0 @" in line for line in header_049)
    assert any("product schema: 043" in line for line in header_043)
    assert any("product schema: 049" in line for line in header_049)
    assert "v0.2.0_043.sql" in "\n".join(header_043)
    assert "v0.3.0_049.sql" in "\n".join(header_049)


@pytest.mark.parametrize("snapshot", ALL_SNAPSHOTS)
def test_snapshot_rebuilds_schema_from_empty_db(tmp_path, snapshot):
    db_path = _build_from_snapshot(tmp_path, snapshot)
    tables = {
        row[0]
        for row in sqlite3.connect(db_path).execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert {"issues", "flow_phases", "flow_tasks", "projects", "approval_requests"} <= tables


@pytest.mark.parametrize(
    ("snapshot", "expected_reason"),
    [
        (SNAPSHOT_043, sb.REASON_BASELINE_MARKERS_PRESENT),
        (SNAPSHOT_049, sb.REASON_AGENT_BRANCHES_PRESENT),
    ],
)
def test_real_old_snapshots_detect_supported(tmp_path, snapshot, expected_reason):
    db_path = _build_from_snapshot(tmp_path, snapshot)
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_SUPPORTED
    assert detection.reason == expected_reason
    assert detection.upgradable is True
    assert detection.missing_markers == ()


def test_v030_snapshot_detected_supported_via_agent_branches(tmp_path):
    db_path = _build_from_snapshot(tmp_path, SNAPSHOT_049)
    _exec(
        db_path,
        """
        ALTER TABLE approval_requests DROP COLUMN decided_by_name;
        ALTER TABLE projects DROP COLUMN display_name;
        ALTER TABLE projects DROP COLUMN workspace_mode;
        """,
    )
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_SUPPORTED
    assert detection.reason == sb.REASON_AGENT_BRANCHES_PRESENT


# ── fresh ──

def test_missing_path_is_fresh_and_not_created(tmp_path):
    db_path = tmp_path / "missing-flow.db"
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_FRESH
    assert detection.reason == sb.REASON_DB_MISSING
    assert detection.upgradable is True
    assert not db_path.exists()


def test_empty_file_is_fresh_without_writes(tmp_path):
    db_path = _create_empty_db(tmp_path / "empty-flow.db")
    before = Path(db_path).read_bytes()
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_FRESH
    assert detection.reason == sb.REASON_NO_BUSINESS_TABLES
    assert Path(db_path).read_bytes() == before
    assert _schema_dump(db_path) == []


def test_empty_sqlite_db_is_fresh_and_stays_empty(tmp_path):
    db_path = str(tmp_path / "fresh-flow.db")
    conn = sqlite3.connect(db_path)
    conn.close()
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_FRESH
    assert detection.reason == sb.REASON_NO_BUSINESS_TABLES
    assert _schema_dump(db_path) == []


def test_db_with_only_ledger_table_is_fresh(tmp_path):
    db_path = str(tmp_path / "ledger-only.db")
    _exec(db_path, "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, description TEXT);")
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_FRESH
    assert detection.reason == sb.REASON_NO_BUSINESS_TABLES


# ── unsupported ──

def test_v020_db_without_043_marker_is_unsupported(tmp_path):
    db_path = _build_from_snapshot(tmp_path, SNAPSHOT_043)
    _exec(db_path, "ALTER TABLE approval_requests DROP COLUMN decided_by_name;")
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_UNSUPPORTED
    assert detection.reason == sb.REASON_BASELINE_MARKERS_MISSING
    assert detection.missing_markers == ("approval_requests.decided_by_name",)
    assert detection.upgradable is False


def test_v020_db_missing_all_baseline_markers_is_unsupported(tmp_path):
    db_path = _build_from_snapshot(tmp_path, SNAPSHOT_043)
    _exec(
        db_path,
        """
        ALTER TABLE approval_requests DROP COLUMN decided_by_name;
        ALTER TABLE projects DROP COLUMN display_name;
        ALTER TABLE projects DROP COLUMN workspace_mode;
        """,
    )
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_UNSUPPORTED
    assert set(detection.missing_markers) == {
        "projects.display_name",
        "projects.workspace_mode",
        "approval_requests.decided_by_name",
    }


def test_old_core_tables_without_markers_is_unsupported(tmp_path):
    db_path = str(tmp_path / "legacy-core.db")
    _exec(
        db_path,
        """
        CREATE TABLE issues (id TEXT PRIMARY KEY, title TEXT NOT NULL);
        CREATE TABLE flow_phases (id TEXT PRIMARY KEY, issue_id TEXT NOT NULL);
        CREATE TABLE flow_tasks (id TEXT PRIMARY KEY, phase_id TEXT NOT NULL);
        CREATE TABLE projects (id TEXT PRIMARY KEY);
        CREATE TABLE approval_requests (id TEXT PRIMARY KEY);
        """,
    )
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_UNSUPPORTED
    assert detection.reason == sb.REASON_BASELINE_MARKERS_MISSING
    assert len(detection.missing_markers) == 3


# ── unknown ──

def test_minimal_few_tables_is_unknown(tmp_path):
    db_path = str(tmp_path / "minimal.db")
    _exec(
        db_path,
        """
        CREATE TABLE issues (id TEXT PRIMARY KEY, title TEXT NOT NULL);
        CREATE TABLE flow_phases (id TEXT PRIMARY KEY);
        """,
    )
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_UNKNOWN
    assert detection.reason == sb.REASON_UNDETECTABLE
    assert detection.upgradable is False
    assert "missing_core_tables" in detection.detail


def test_unrelated_single_table_is_unknown_not_fresh(tmp_path):
    db_path = str(tmp_path / "unrelated.db")
    _exec(db_path, "CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT);")
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_UNKNOWN
    assert detection.reason == sb.REASON_UNDETECTABLE


def test_core_tables_with_hollow_shape_is_unknown(tmp_path):
    db_path = str(tmp_path / "hollow-core.db")
    _exec(
        db_path,
        """
        CREATE TABLE issues (id TEXT PRIMARY KEY);
        CREATE TABLE flow_phases (id TEXT PRIMARY KEY);
        CREATE TABLE flow_tasks (id TEXT PRIMARY KEY);
        CREATE TABLE projects (id TEXT PRIMARY KEY);
        CREATE TABLE approval_requests (id TEXT PRIMARY KEY);
        """,
    )
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_UNKNOWN
    assert detection.reason == sb.REASON_UNDETECTABLE
    assert "incomplete_core_shape" in detection.detail


def test_corrupt_file_is_unknown_not_fresh(tmp_path):
    db_path = tmp_path / "corrupt.db"
    db_path.write_bytes(b"this is not a sqlite database file")
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_UNKNOWN
    assert detection.reason == sb.REASON_UNDETECTABLE
    assert detection.upgradable is False


# ── 只读性 ──

@pytest.mark.parametrize("snapshot", ALL_SNAPSHOTS)
def test_detection_does_not_change_schema(tmp_path, snapshot):
    db_path = _build_from_snapshot(tmp_path, snapshot)
    before = _schema_dump(db_path)
    sb.detect_flow_schema(db_path)
    assert _schema_dump(db_path) == before


def test_detection_does_not_create_tables_on_partial_db(tmp_path):
    db_path = str(tmp_path / "partial.db")
    _exec(db_path, "CREATE TABLE issues (id TEXT PRIMARY KEY, title TEXT NOT NULL);")
    before = _schema_dump(db_path)
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_UNKNOWN
    assert _schema_dump(db_path) == before


# ── memory.db 账本不是产品版本 ──

def test_memory_ledger_is_not_used_as_product_schema(tmp_path):
    db_path = _build_from_snapshot(tmp_path, SNAPSHOT_043)
    _exec(
        db_path,
        """
        ALTER TABLE approval_requests DROP COLUMN decided_by_name;
        CREATE TABLE schema_version (version INTEGER PRIMARY KEY, description TEXT);
        INSERT INTO schema_version (version, description) VALUES (43, 'memory carrier ledger');
        """,
    )
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_UNSUPPORTED
    assert detection.reason == sb.REASON_BASELINE_MARKERS_MISSING


def test_memory_shaped_db_is_unknown_not_supported(tmp_path):
    db_path = str(tmp_path / "memory.db")
    _exec(
        db_path,
        """
        CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT);
        CREATE TABLE schema_version (version INTEGER PRIMARY KEY, description TEXT);
        INSERT INTO schema_version (version, description) VALUES (15, 'carrier baseline');
        """,
    )
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_UNKNOWN
    assert detection.state != sb.STATE_SUPPORTED


# ── 默认路径 ──

def test_default_path_uses_flow_db_path(tmp_path, monkeypatch):
    db_path = _build_from_snapshot(tmp_path, SNAPSHOT_043)
    monkeypatch.setattr(sb, "get_flow_db_path", lambda: db_path)
    detection = sb.detect_flow_schema()
    assert detection.state == sb.STATE_SUPPORTED
