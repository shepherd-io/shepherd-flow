"""036 · 绑定主次模型 —— schema / 迁移 / DAO 底座（阶段 1）。

设计依据
--------
- ``docs/design/lifecycle-and-execution-flow.md`` §3.3「绑定：唯一主 Flow + 子 Flow」
- ``docs/design/work-item-status-and-roles.md`` §3.0.1 / §8.2
- ``docs/ADR.md``「Issue 必须有唯一主 Flow，Sub Flow 按作用域补充」

本阶段只交付**模型与迁移底座**（列 / 回填 / 部分唯一索引 / DAO 原语）。
``create_issue`` 行为、启动守卫、``flow_phases`` / ``flow_tasks`` 结构都不在这里改 ——
那些属于阶段 2。

覆盖
----
1. 新库：绑定模型六列 + 两条部分唯一索引就位；``ensure_schema()`` 重复执行幂等。
2. 索引真的拦得住：直写第二条 active 主 Flow / 同作用域第二条 active 子 Flow 撞 IntegrityError。
3. 老库回填：pre-036 的行 → ``primary`` / ``issue`` / ``active`` / ``origin=legacy``，
   ``scope_id=issue_id``，模板快照原样保留；无绑定 Issue 保持 unbound。
4. 歧义**不自动选**：同一 Issue 多条候选 → ``ensure_schema()`` 不崩、留作未分类；
   ``migrate_flow_binding_roles(strict=True)`` 明确报错并列出候选；人工消歧后自动收口。
5. DAO：默认主 Flow / 唯一性错误码 / 子 Flow 作用域 / superseded 放行 /
   ``list_flow_bindings`` 新字段 / ``get_primary_flow`` 投影。
"""

from __future__ import annotations

import sqlite3

import pytest

from shepherd.flow import db as flow_db

#: pre-036 的表形态（**刻意手写**：这是「老库」这个历史事实的夹具，
#: 不是生产 DDL 的副本；它连 031 的 flow_version / flow_digest 都还没有）。
_LEGACY_DDL = """
CREATE TABLE issue_flow_bindings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id    TEXT NOT NULL,
    flow        TEXT NOT NULL,
    bound_by    TEXT NOT NULL DEFAULT '',
    reason      TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
"""

#: 031 之后、036 之前的表形态（生产库当前就是这个形状）。
_LEGACY_DDL_WITH_SNAPSHOT = """
CREATE TABLE issue_flow_bindings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id     TEXT NOT NULL,
    flow         TEXT NOT NULL,
    bound_by     TEXT NOT NULL DEFAULT '',
    reason       TEXT NOT NULL DEFAULT '',
    source       TEXT NOT NULL DEFAULT '',
    flow_version TEXT NOT NULL DEFAULT '',
    flow_digest  TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
"""


# ── 夹具 ────────────────────────────────────────────────────────────────


@pytest.fixture()
def db_path(tmp_path, monkeypatch) -> str:
    """隔离的临时 flow.db（``ensure_schema()`` 用的是模块级 DB_PATH）。"""
    path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()
    return path


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _add_issue(conn: sqlite3.Connection, issue_id: str) -> None:
    conn.execute("INSERT INTO issues (id, title) VALUES (?, ?)", (issue_id, f"需求 {issue_id}"))


def _rebuild_legacy_bindings(conn: sqlite3.Connection, ddl: str) -> None:
    conn.executescript("DROP TABLE issue_flow_bindings;" + ddl)


def _insert_legacy_row(
    conn: sqlite3.Connection,
    issue_id: str,
    flow: str,
    *,
    source: str = "auto",
    with_snapshot: bool = False,
    version: str = "",
    digest: str = "",
) -> int:
    if with_snapshot:
        cur = conn.execute(
            "INSERT INTO issue_flow_bindings"
            " (issue_id, flow, bound_by, reason, source, flow_version, flow_digest)"
            " VALUES (?, ?, 'framework', '唯一命中，机械绑定', ?, ?, ?)",
            (issue_id, flow, source, version, digest),
        )
    else:
        cur = conn.execute(
            "INSERT INTO issue_flow_bindings (issue_id, flow, bound_by, reason, source)"
            " VALUES (?, ?, 'framework', '唯一命中，机械绑定', ?)",
            (issue_id, flow, source),
        )
    return int(cur.lastrowid)


def _index_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
            " AND tbl_name = 'issue_flow_bindings'"
        )
    }


# ══ 1 · 新库：列与索引 ═════════════════════════════════════════════════


class TestFreshSchema:
    def test_binding_model_columns_present(self, db_path: str) -> None:
        conn = _connect(db_path)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(issue_flow_bindings)")}
        conn.close()
        assert {
            "binding_role",
            "scope_kind",
            "scope_id",
            "state",
            "origin",
            "superseded_at_ms",
        } <= columns

    def test_partial_unique_indexes_present(self, db_path: str) -> None:
        conn = _connect(db_path)
        names = _index_names(conn)
        sql = {
            str(row[0]): str(row[1] or "")
            for row in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index'"
                " AND tbl_name = 'issue_flow_bindings'"
            )
        }
        conn.close()
        assert {"idx_ifb_primary_active", "idx_ifb_sub_scope_active"} <= names
        # 索引必须是**部分**唯一索引（全表唯一会把 superseded 的历史行也挤掉）
        assert "UNIQUE INDEX" in sql["idx_ifb_primary_active"].upper()
        assert "binding_role = 'primary'" in sql["idx_ifb_primary_active"]
        assert "state = 'active'" in sql["idx_ifb_primary_active"]
        assert "UNIQUE INDEX" in sql["idx_ifb_sub_scope_active"].upper()
        assert "binding_role = 'sub'" in sql["idx_ifb_sub_scope_active"]
        assert "state = 'active'" in sql["idx_ifb_sub_scope_active"]

    def test_ensure_schema_is_idempotent(self, db_path: str) -> None:
        for _ in range(3):
            flow_db.ensure_schema()
        conn = _connect(db_path)
        assert conn.execute("SELECT COUNT(*) FROM issue_flow_bindings").fetchone()[0] == 0
        assert {"idx_ifb_primary_active", "idx_ifb_sub_scope_active"} <= _index_names(conn)
        conn.close()

    def test_index_rejects_second_active_primary(self, db_path: str) -> None:
        """绕过 DAO 直写也拦得住 —— 唯一性在**索引**上，不靠调用方自觉。"""
        conn = _connect(db_path)
        _add_issue(conn, "issue-1")
        with pytest.raises(sqlite3.IntegrityError):
            for flow in ("coding-flow", "ops-flow"):
                conn.execute(
                    "INSERT INTO issue_flow_bindings"
                    " (issue_id, flow, binding_role, scope_kind, scope_id, state, origin)"
                    " VALUES ('issue-1', ?, 'primary', 'issue', 'issue-1', 'active', 'native')",
                    (flow,),
                )
        conn.rollback()
        conn.close()

    def test_index_rejects_second_active_sub_on_same_scope(self, db_path: str) -> None:
        conn = _connect(db_path)
        _add_issue(conn, "issue-1")
        with pytest.raises(sqlite3.IntegrityError):
            for flow in ("a-flow", "b-flow"):
                conn.execute(
                    "INSERT INTO issue_flow_bindings"
                    " (issue_id, flow, binding_role, scope_kind, scope_id, state, origin)"
                    " VALUES ('issue-1', ?, 'sub', 'phase', 'phase-1', 'active', 'native')",
                    (flow,),
                )
        conn.rollback()
        conn.close()

    def test_superseded_primary_does_not_occupy_the_slot(self, db_path: str) -> None:
        """部分索引只索引 active ⇒ 历史行（superseded）可以与新主 Flow 并存。"""
        conn = _connect(db_path)
        _add_issue(conn, "issue-1")
        conn.execute(
            "INSERT INTO issue_flow_bindings"
            " (issue_id, flow, binding_role, scope_kind, scope_id, state, origin,"
            "  superseded_at_ms) VALUES"
            " ('issue-1', 'old-flow', 'primary', 'issue', 'issue-1', 'superseded', 'legacy', 1)"
        )
        conn.execute(
            "INSERT INTO issue_flow_bindings"
            " (issue_id, flow, binding_role, scope_kind, scope_id, state, origin)"
            " VALUES ('issue-1', 'new-flow', 'primary', 'issue', 'issue-1', 'active', 'native')"
        )
        conn.commit()
        rows = conn.execute(
            "SELECT flow, state FROM issue_flow_bindings ORDER BY id"
        ).fetchall()
        conn.close()
        assert [(r["flow"], r["state"]) for r in rows] == [
            ("old-flow", "superseded"),
            ("new-flow", "active"),
        ]


# ══ 2 · 老库回填 ═══════════════════════════════════════════════════════


class TestLegacyBackfill:
    def test_legacy_rows_become_active_primary_of_their_issue(self, db_path: str) -> None:
        conn = _connect(db_path)
        _rebuild_legacy_bindings(conn, _LEGACY_DDL)
        for issue_id in ("issue-a", "issue-b"):
            _add_issue(conn, issue_id)
        _add_issue(conn, "issue-unbound")
        first = _insert_legacy_row(conn, "issue-a", "coding-flow")
        second = _insert_legacy_row(conn, "issue-b", "ops-flow", source="scanner")
        conn.commit()
        conn.close()

        flow_db.ensure_schema()

        conn = _connect(db_path)
        rows = conn.execute(
            "SELECT id, issue_id, binding_role, scope_kind, scope_id, state, origin,"
            " superseded_at_ms, flow_version, flow_digest FROM issue_flow_bindings ORDER BY id"
        ).fetchall()
        unbound = conn.execute(
            "SELECT COUNT(*) FROM issue_flow_bindings WHERE issue_id = 'issue-unbound'"
        ).fetchone()[0]
        conn.close()

        assert [r["id"] for r in rows] == [first, second]
        for row in rows:
            assert row["binding_role"] == "primary"
            assert row["scope_kind"] == "issue"
            assert row["scope_id"] == row["issue_id"]
            assert row["state"] == "active"
            assert row["origin"] == "legacy"
            assert row["superseded_at_ms"] is None
            # 不伪造版本：031 之前的行两列都还是空串
            assert (row["flow_version"], row["flow_digest"]) == ("", "")
        # 无绑定 Issue 保持 unbound —— 迁移不造行
        assert unbound == 0

    def test_snapshot_columns_are_preserved(self, db_path: str) -> None:
        conn = _connect(db_path)
        _rebuild_legacy_bindings(conn, _LEGACY_DDL_WITH_SNAPSHOT)
        _add_issue(conn, "issue-a")
        _insert_legacy_row(
            conn,
            "issue-a",
            "coding-flow",
            with_snapshot=True,
            version="1.2.0",
            digest="a" * 64,
        )
        conn.commit()
        conn.close()

        flow_db.ensure_schema()

        conn = _connect(db_path)
        row = conn.execute(
            "SELECT flow_version, flow_digest, binding_role, origin FROM issue_flow_bindings"
        ).fetchone()
        conn.close()
        # 快照是当时的**事实**，迁移一个字都不改
        assert (row["flow_version"], row["flow_digest"]) == ("1.2.0", "a" * 64)
        assert (row["binding_role"], row["origin"]) == ("primary", "legacy")

    def test_backfill_is_idempotent(self, db_path: str) -> None:
        conn = _connect(db_path)
        _rebuild_legacy_bindings(conn, _LEGACY_DDL)
        _add_issue(conn, "issue-a")
        _insert_legacy_row(conn, "issue-a", "coding-flow")
        conn.commit()
        conn.close()

        flow_db.ensure_schema()
        flow_db.ensure_schema()
        report = flow_db.migrate_flow_binding_roles(strict=True)

        conn = _connect(db_path)
        rows = conn.execute(
            "SELECT binding_role, state, origin FROM issue_flow_bindings"
        ).fetchall()
        conn.close()
        assert [(r["binding_role"], r["state"], r["origin"]) for r in rows] == [
            ("primary", "active", "legacy")
        ]
        assert report["pending"] == 0
        assert report["backfilled"] == 0
        assert report["conflicts"] == []

    def test_unbound_issue_stays_unbound(self, db_path: str) -> None:
        conn = _connect(db_path)
        _add_issue(conn, "issue-bare")
        conn.commit()
        conn.close()
        flow_db.ensure_schema()
        assert flow_db.get_primary_flow("issue-bare") is None
        assert flow_db.list_flow_bindings("issue-bare") == []


# ══ 3 · 歧义：不自动选一条 ═════════════════════════════════════════════


class TestAmbiguousCandidates:
    def _seed_two_candidates(self, db_path: str) -> tuple[int, int]:
        conn = _connect(db_path)
        _rebuild_legacy_bindings(conn, _LEGACY_DDL)
        _add_issue(conn, "issue-dup")
        first = _insert_legacy_row(conn, "issue-dup", "coding-flow")
        second = _insert_legacy_row(conn, "issue-dup", "ops-flow", source="explicit")
        conn.commit()
        conn.close()
        return first, second

    def test_ensure_schema_leaves_them_unclassified(self, db_path: str) -> None:
        """读路径不能因为一条脏数据起不来 —— 但也不许偷偷挑一条。"""
        self._seed_two_candidates(db_path)
        flow_db.ensure_schema()  # 不抛

        conn = _connect(db_path)
        rows = conn.execute(
            "SELECT binding_role, scope_kind, state FROM issue_flow_bindings ORDER BY id"
        ).fetchall()
        conn.close()
        assert [(r["binding_role"], r["scope_kind"], r["state"]) for r in rows] == [
            ("", "", ""),
            ("", "", ""),
        ]
        assert flow_db.get_primary_flow("issue-dup") is None

    def test_strict_migration_reports_every_candidate(self, db_path: str) -> None:
        first, second = self._seed_two_candidates(db_path)
        with pytest.raises(flow_db.FlowBindingMigrationConflict) as excinfo:
            flow_db.migrate_flow_binding_roles(strict=True)

        conflicts = excinfo.value.conflicts
        assert len(conflicts) == 1
        conflict = conflicts[0]
        assert conflict["issue_id"] == "issue-dup"
        assert conflict["reason"] == "multiple_candidates"
        assert [c["id"] for c in conflict["candidates"]] == [first, second]
        assert [c["flow"] for c in conflict["candidates"]] == ["coding-flow", "ops-flow"]
        # 报错不写库
        conn = _connect(db_path)
        states = [
            r[0] for r in conn.execute("SELECT state FROM issue_flow_bindings ORDER BY id")
        ]
        conn.close()
        assert states == ["", ""]

    def test_manual_disambiguation_completes_the_migration(self, db_path: str) -> None:
        """人工消歧（旧行标 superseded）之后，剩下的唯一候选能被自动收口。"""
        first, _second = self._seed_two_candidates(db_path)
        flow_db.ensure_schema()  # 补列（歧义行仍保持未分类）
        conn = _connect(db_path)
        conn.execute(
            "UPDATE issue_flow_bindings SET binding_role = 'primary', scope_kind = 'issue',"
            " scope_id = issue_id, state = 'superseded', origin = 'legacy',"
            " superseded_at_ms = 1700000000000 WHERE id = ?",
            (first,),
        )
        conn.commit()
        conn.close()

        report = flow_db.migrate_flow_binding_roles(strict=True)
        assert report["conflicts"] == []
        assert report["pending"] == 0

        primary = flow_db.get_primary_flow("issue-dup")
        assert primary is not None
        assert primary["flow"] == "ops-flow"
        assert primary["origin"] == "legacy"

    def test_existing_primary_plus_legacy_row_is_a_conflict(self, db_path: str) -> None:
        """已有 active 主 Flow，却还挂着一批未分类老行 —— 无法判断谁是被换掉的那条。"""
        conn = _connect(db_path)
        _add_issue(conn, "issue-mixed")
        conn.execute(
            "INSERT INTO issue_flow_bindings"
            " (issue_id, flow, binding_role, scope_kind, scope_id, state, origin)"
            " VALUES ('issue-mixed', 'native-flow', 'primary', 'issue', 'issue-mixed',"
            "  'active', 'native')"
        )
        conn.execute(
            "INSERT INTO issue_flow_bindings (issue_id, flow) VALUES ('issue-mixed', 'old-flow')"
        )
        conn.commit()
        conn.close()

        with pytest.raises(flow_db.FlowBindingMigrationConflict) as excinfo:
            flow_db.migrate_flow_binding_roles(strict=True)
        assert excinfo.value.conflicts[0]["reason"] == "already_has_active_primary"
        # 已分类的那条仍是唯一主 Flow（不被未分类行挤掉）
        primary = flow_db.get_primary_flow("issue-mixed")
        assert primary is not None
        assert primary["flow"] == "native-flow"


# ══ 4 · DAO 原语 ═══════════════════════════════════════════════════════


class TestDao:
    def _issue(self, db_path: str, issue_id: str = "issue-1") -> str:
        conn = _connect(db_path)
        _add_issue(conn, issue_id)
        conn.commit()
        conn.close()
        return issue_id

    def test_default_call_writes_primary_native_issue_scope(self, db_path: str) -> None:
        """旧调用点不传角色 ⇒ 写的就是「这条 Issue 的主 Flow」。"""
        self._issue(db_path)
        row = flow_db.record_flow_binding(
            "issue-1", "coding-flow", bound_by="framework", reason="唯一命中", source="auto"
        )
        assert row["binding_role"] == "primary"
        assert row["scope_kind"] == "issue"
        assert row["scope_id"] == "issue-1"
        assert row["state"] == "active"
        assert row["origin"] == "native"
        assert row["superseded_at_ms"] is None

        primary = flow_db.get_primary_flow("issue-1")
        assert primary is not None and primary["flow"] == "coding-flow"

    def test_second_primary_is_rejected(self, db_path: str) -> None:
        self._issue(db_path)
        first = flow_db.record_flow_binding("issue-1", "coding-flow")
        with pytest.raises(flow_db.FlowBindingError) as excinfo:
            flow_db.record_flow_binding("issue-1", "ops-flow")

        err = excinfo.value
        assert err.code == flow_db.ERR_PRIMARY_FLOW_CONFLICT
        assert err.detail["existing_binding_id"] == first["binding_id"]
        assert err.detail["existing_flow"] == "coding-flow"
        # 被拒的写没有落库
        assert len(flow_db.list_flow_bindings("issue-1")) == 1

    def test_primary_with_non_issue_scope_is_rejected(self, db_path: str) -> None:
        self._issue(db_path)
        with pytest.raises(flow_db.FlowBindingError) as excinfo:
            flow_db.record_flow_binding(
                "issue-1", "coding-flow", binding_role="primary", scope_kind="phase",
                scope_id="phase-1",
            )
        assert excinfo.value.code == flow_db.ERR_PRIMARY_FLOW_SCOPE_INVALID
        assert flow_db.list_flow_bindings("issue-1") == []

    def test_sub_flow_on_phase_is_allowed_once(self, db_path: str) -> None:
        self._issue(db_path)
        row = flow_db.record_flow_binding(
            "issue-1", "test-flow", binding_role="sub", scope_kind="phase", scope_id="phase-1"
        )
        assert (row["binding_role"], row["scope_kind"], row["scope_id"]) == (
            "sub",
            "phase",
            "phase-1",
        )
        # 主 Flow 槽位没被占用
        assert flow_db.get_primary_flow("issue-1") is None

        with pytest.raises(flow_db.FlowBindingError) as excinfo:
            flow_db.record_flow_binding(
                "issue-1", "bug-fix-flow", binding_role="sub", scope_kind="phase",
                scope_id="phase-1",
            )
        assert excinfo.value.code == flow_db.ERR_SUB_FLOW_CONFLICT
        assert excinfo.value.detail["existing_binding_id"] == row["binding_id"]

        # 另一个 phase / task 作用域各自独立
        other = flow_db.record_flow_binding(
            "issue-1", "bug-fix-flow", binding_role="sub", scope_kind="task", scope_id="task-9"
        )
        assert other["scope_kind"] == "task"
        assert len(flow_db.list_flow_bindings("issue-1")) == 2

    def test_sub_flow_scope_must_be_phase_or_task(self, db_path: str) -> None:
        self._issue(db_path)
        for scope_kind, scope_id in (("issue", "issue-1"), ("", "phase-1"), ("phase", "")):
            with pytest.raises(flow_db.FlowBindingError) as excinfo:
                flow_db.record_flow_binding(
                    "issue-1", "test-flow", binding_role="sub",
                    scope_kind=scope_kind, scope_id=scope_id,
                )
            assert excinfo.value.code == flow_db.ERR_SUB_FLOW_SCOPE_INVALID
        assert flow_db.list_flow_bindings("issue-1") == []

    def test_superseded_row_frees_the_primary_slot(self, db_path: str) -> None:
        self._issue(db_path)
        flow_db.record_flow_binding(
            "issue-1", "coding-flow", state=flow_db.FLOW_BINDING_SUPERSEDED,
            origin=flow_db.FLOW_BINDING_ORIGIN_MIGRATED,
        )
        assert flow_db.get_primary_flow("issue-1") is None
        row = flow_db.record_flow_binding("issue-1", "ops-flow")
        assert row["state"] == "active"
        assert [b["flow"] for b in flow_db.list_flow_bindings("issue-1")] == [
            "coding-flow",
            "ops-flow",
        ]

    def test_list_returns_binding_model_fields(self, db_path: str) -> None:
        self._issue(db_path)
        flow_db.record_flow_binding("issue-1", "coding-flow", bound_by="tester", source="test")
        row = flow_db.list_flow_bindings("issue-1")[0]
        assert {
            "binding_id",
            "story_id",
            "issue_id",
            "flow",
            "bound_by",
            "reason",
            "source",
            "flow_version",
            "flow_digest",
            "binding_role",
            "scope_kind",
            "scope_id",
            "state",
            "origin",
            "created_at",
            "superseded_at_ms",
        } <= set(row)
        assert row["story_id"] == "issue-1"
        assert (row["bound_by"], row["source"]) == ("tester", "test")

    def test_unknown_issue_is_not_mistaken_for_a_conflict(self, db_path: str) -> None:
        """外键失败原样抛，不冒充 ``primary_flow_conflict``。"""
        with pytest.raises(sqlite3.IntegrityError):
            flow_db.record_flow_binding("issue-missing", "coding-flow")
