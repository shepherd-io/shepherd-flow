"""发布门禁：``flow/gate.py`` + 迁移 023/024（批次 4 · **阻断态**）。

覆盖三件事：

1. **默认不生效**：``gate_policy`` 空表 ⇒ 归档/完成照旧、门禁一键返回 ok、
   不算 blockers、不写任何表。
2. **开关有效**：插一行 ``enforce=1`` ⇒ 同一句 ``UPDATE`` 被触发器 ``RAISE(ABORT)``；
   ``release_gate`` 通过时签发的一次性 token 能被消费且不能复用。
3. **接线会阻断**：四条归档路径走唯一入口 ``archive_story``，不通过 ⇒ 抛
   ``GateBlocked``（**一行状态都不写**）；``check_story_complete`` 保持老签名/老返回形状。
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import gate
from shepherd.migration_runner import MigrationRunner

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPO_ROOT / "src" / "shepherd" / "migrations"
SQL_FILES = ("023_state_integrity.sql", "024_release_gate.sql")

#: 023 建的 12 张表 + 024 建的 2 张 = 14
NEW_TABLES = (
    "project_members",
    "pending_grants",
    "project_field_defs",
    "task_dependencies",
    "task_claims",
    "runs",
    "git_identities",
    "pushed_commits",
    "delivery_manifests",
    "acceptance_tasks",
    "domain_events",
    "idempotency_keys",
    "gate_policy",
    "gate_tokens",
)


def _apply_gate_migrations(tmp_path: Path, db_path: Path) -> None:
    """只跑 023 / 024（真实文件，不手抄 DDL）—— 模拟「在既有库上装门禁层」。"""
    mig_dir = tmp_path / "gate-migrations"
    mig_dir.mkdir(exist_ok=True)
    for name in SQL_FILES:
        shutil.copy(MIGRATIONS_DIR / name, mig_dir / name)
    MigrationRunner(db_path=str(db_path), migrations_dir=str(mig_dir)).run_all()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """临时 flow.db：存量 schema（ensure_schema）+ 023/024。"""
    db_path = tmp_path / "flow.db"
    monkeypatch.setattr(flow_db, "DB_PATH", str(db_path), raising=False)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(db_path), raising=False)
    flow_db.ensure_schema()
    _apply_gate_migrations(tmp_path, db_path)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield SimpleNamespace(path=str(db_path), conn=conn, db=flow_db, tmp=tmp_path)
    finally:
        conn.close()


@pytest.fixture()
def legacy_env(tmp_path, monkeypatch):
    """**只有**存量 schema 的库（023/024 还没装）—— 降级路径用。"""
    db_path = tmp_path / "flow.db"
    monkeypatch.setattr(flow_db, "DB_PATH", str(db_path), raising=False)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(db_path), raising=False)
    flow_db.ensure_schema()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        yield SimpleNamespace(path=str(db_path), conn=conn, db=flow_db)
    finally:
        conn.close()


def _story(env, sid: str = "s1", *, status: str = "in_progress") -> None:
    env.conn.execute(
        "INSERT INTO issues (id, title, status, owner) VALUES (?, ?, ?, 'agent-a')",
        (sid, f"story-{sid}", status),
    )
    env.conn.commit()


def _phase(env, sid: str, pid: str = "p1", *, status: str = "open", seq: int = 1) -> None:
    env.conn.execute(
        "INSERT INTO flow_phases (id, issue_id, title, sequence, status) VALUES (?,?,?,?,?)",
        (pid, sid, f"phase-{pid}", seq, status),
    )
    env.conn.commit()


def _task(env, sid: str, tid: str = "t1", *, phase: str = "p1", status: str = "open") -> None:
    env.conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status) "
        "VALUES (?,?,?,?,1,?)",
        (tid, phase, sid, f"task-{tid}", status),
    )
    env.conn.commit()


def _log(env, sid: str, tid: str, rid: str = "r1") -> None:
    env.conn.execute(
        "INSERT INTO flow_progress_log (report_id, issue_id, task_id, status) VALUES (?,?,?,'done')",
        (rid, sid, tid),
    )
    env.conn.commit()


def _delivery(env, sid: str, tid: str, did: str, *, state: str, verified: bool = False) -> None:
    env.conn.execute(
        "INSERT INTO delivery_manifests (delivery_id, task_id, run_id, claim_id, fence, "
        "artifacts_json, manifest_digest, submitted_by_uid, submitted_at_ms, state) "
        "VALUES (?,?,'r','c',1,'[]',?, 'agent-a', 1, ?)",
        (did, tid, f"digest-{did}", state),
    )
    if verified:
        env.conn.execute(
            "UPDATE flow_tasks SET verified_delivery_id = ? WHERE id = ?", (did, tid)
        )
    env.conn.commit()


def _enforce(env, project_id: str = "", enforce: int = 1) -> None:
    env.conn.execute(
        "INSERT OR REPLACE INTO gate_policy (project_id, enforce, updated_at_ms, updated_by) "
        "VALUES (?, ?, 1, 'tester')",
        (project_id, enforce),
    )
    env.conn.commit()


def _count(env, table: str) -> int:
    return int(env.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


# ══════════════════════════════════════════════════════════════════════
# 一、安装后默认不生效
# ══════════════════════════════════════════════════════════════════════


class TestInstallIsInert:
    def test_gate_policy_is_empty_after_install(self, env):
        assert _count(env, "gate_policy") == 0

    def test_14_new_tables_present(self, env):
        names = {
            r[0]
            for r in env.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert set(NEW_TABLES) <= names

    def test_five_columns_added(self, env):
        story_cols = {r[1] for r in env.conn.execute("PRAGMA table_info(issues)")}
        task_cols = {r[1] for r in env.conn.execute("PRAGMA table_info(flow_tasks)")}
        assert {"revision", "project_id"} <= story_cols
        assert {"revision", "metadata", "verified_delivery_id"} <= task_cols

    def test_archive_update_still_allowed(self, env):
        _story(env, status="in_progress")
        env.conn.execute("UPDATE issues SET status='archived' WHERE id='s1'")
        env.conn.commit()
        row = env.conn.execute("SELECT status FROM issues WHERE id='s1'").fetchone()
        assert row["status"] == "archived"

    def test_complete_update_still_allowed(self, env):
        _story(env, status="in_progress")
        env.conn.execute("UPDATE issues SET status='done' WHERE id='s1'")
        env.conn.commit()
        row = env.conn.execute("SELECT status FROM issues WHERE id='s1'").fetchone()
        assert row["status"] == "done"

    def test_closed_gate_returns_ok_and_writes_nothing(self, env):
        _story(env)
        _phase(env, "s1", status="open")
        _task(env, "s1", status="open")

        before_events = _count(env, "domain_events")
        result = gate.release_gate("s1", gate.ACTION_ARCHIVE)

        assert result.ok is True
        assert result.enabled is False
        assert result.codes == ()
        assert result.token == ""
        assert result.snapshot["policy"] == "disabled"
        assert _count(env, "domain_events") == before_events
        assert _count(env, "gate_tokens") == 0

    def test_closed_gate_does_not_compute_blockers(self, env, monkeypatch):
        """关闭态必须**第一时间**返回 —— 连 blocker 求值都不该发生。"""
        _story(env)

        def _boom(*args, **kwargs):  # pragma: no cover - 走到就说明顺序错了
            raise AssertionError("policy 关闭时不得计算 blockers")

        monkeypatch.setattr(gate, "_collect", _boom)
        result = gate.release_gate("s1", gate.ACTION_ARCHIVE)
        assert result.ok is True

    def test_rollback_to_zero_unblocks(self, env):
        _story(env)
        _enforce(env, enforce=1)
        with pytest.raises(sqlite3.DatabaseError):
            env.conn.execute("UPDATE issues SET status='archived' WHERE id='s1'")
        env.conn.rollback()

        env.conn.execute("UPDATE gate_policy SET enforce=0")
        env.conn.commit()
        env.conn.execute("UPDATE issues SET status='archived' WHERE id='s1'")
        env.conn.commit()
        assert gate.policy_enabled(conn=env.conn) is False


# ══════════════════════════════════════════════════════════════════════
# 二、开关有效（触发器 + token）
# ══════════════════════════════════════════════════════════════════════


class TestEnforcedLayer:
    def test_archive_blocked_without_token(self, env):
        _story(env)
        _enforce(env)
        with pytest.raises(sqlite3.DatabaseError) as exc:
            env.conn.execute("UPDATE issues SET status='archived' WHERE id='s1'")
        env.conn.rollback()
        assert "gate_blocked" in str(exc.value)

    def test_complete_blocked_without_token(self, env):
        _story(env)
        _enforce(env)
        with pytest.raises(sqlite3.DatabaseError) as exc:
            env.conn.execute("UPDATE issues SET status='done' WHERE id='s1'")
        env.conn.rollback()
        assert "gate_blocked" in str(exc.value)

    def test_project_scoped_policy_leaves_other_projects_alone(self, env):
        _story(env)
        env.conn.execute(
            "INSERT INTO projects (id, name) VALUES ('prj-1', 'p1')"
        )
        _enforce(env, project_id="prj-1")
        env.conn.execute("UPDATE issues SET status='archived' WHERE id='s1'")
        env.conn.commit()
        assert gate.policy_enabled("", conn=env.conn) is False
        assert gate.policy_enabled("prj-1", conn=env.conn) is True

    def test_token_issued_consumed_and_not_reusable(self, env):
        _story(env)
        _phase(env, "s1", status="done")
        _task(env, "s1", status="done")
        _log(env, "s1", "t1")
        _enforce(env)

        result = gate.release_gate("s1", gate.ACTION_ARCHIVE, issued_by="tester")
        assert result.ok is True
        assert result.token.startswith(gate.TOKEN_PREFIX)

        env.conn.execute("UPDATE issues SET status='archived' WHERE id='s1'")
        env.conn.commit()
        consumed = env.conn.execute("SELECT consumed_at_ms FROM gate_tokens").fetchone()[0]
        assert consumed

        env.conn.execute("UPDATE issues SET status='in_progress' WHERE id='s1'")
        env.conn.commit()
        with pytest.raises(sqlite3.DatabaseError):
            env.conn.execute("UPDATE issues SET status='archived' WHERE id='s1'")
        env.conn.rollback()

    def test_token_expiry_is_five_minutes(self, env):
        _story(env)
        _phase(env, "s1", status="done")
        _task(env, "s1", status="done")
        _log(env, "s1", "t1")
        _enforce(env)
        gate.release_gate("s1", gate.ACTION_ARCHIVE, issued_by="tester", now_ms=1_000_000)
        row = env.conn.execute(
            "SELECT issued_at_ms, expires_at_ms FROM gate_tokens"
        ).fetchone()
        assert row["expires_at_ms"] - row["issued_at_ms"] == gate.TOKEN_TTL_MS


# ══════════════════════════════════════════════════════════════════════
# 三、blocker 枚举与全量返回
# ══════════════════════════════════════════════════════════════════════


class TestBlockers:
    def test_codes_are_ten_and_stable(self):
        assert gate.BLOCKER_CODES == (
            "unfinished_phase",
            "unfinished_task",
            "open_bug",
            "missing_evidence",
            "unverified_delivery",
            "superseded_delivery",
            "pending_human_approval",
            "self_acceptance",
            "revocation_incomplete",
            "dependency_unmet",
        )

    def test_returns_all_blockers_not_first(self, env):
        env.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
              uid TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'agent',
              owner_uid TEXT NOT NULL DEFAULT ''
            );
            """
        )
        _story(env)
        # 阶段/任务未完成
        _phase(env, "s1", "p1", status="open")
        _task(env, "s1", "t-open", status="open")
        _phase(env, "s1", "p2", status="done", seq=2)
        # 已完成但没有证据
        _task(env, "s1", "t-noevidence", phase="p2", status="done")
        # 已完成、有交付但未验收
        _task(env, "s1", "t-unverified", phase="p2", status="done")
        _delivery(env, "s1", "t-unverified", "d-unverified", state="submitted")
        # 已完成、曾通过已被顶替
        _task(env, "s1", "t-superseded", phase="p2", status="done")
        _delivery(env, "s1", "t-superseded", "d-old", state="superseded")
        # 已完成、证据齐全
        _task(env, "s1", "t-ok", phase="p2", status="done")
        _log(env, "s1", "t-ok", "r-ok")
        _delivery(env, "s1", "t-ok", "d-ok", state="accepted", verified=True)
        # 未关闭缺陷（LEGACY 表：新库不再建，本用例手工造）
        env.conn.execute(
            "CREATE TABLE IF NOT EXISTS flow_bugs (id TEXT PRIMARY KEY, "
            "issue_id TEXT NOT NULL, title TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'open')"
        )
        env.conn.execute(
            "INSERT INTO flow_bugs (id, issue_id, title, status) VALUES ('b1','s1','bug','open')"
        )
        # 两类待决策审批
        env.conn.execute(
            "INSERT INTO issue_approvals (approval_id, issue_id, status) "
            "VALUES ('sa1','s1','pending')"
        )
        env.conn.execute(
            "INSERT INTO issue_phase_approvals (approval_id, issue_id, phase, status) "
            "VALUES ('spa1','s1','p1','pending')"
        )
        # 自验：验收人与交付人同 uid
        env.conn.execute("INSERT INTO accounts (uid, kind, owner_uid) VALUES ('agent-a','agent','human-a')")
        env.conn.execute(
            "INSERT INTO acceptance_tasks (acceptance_id, delivery_id, criteria_version, "
            "assignee_uid, verdict, evidence_json, created_at_ms) "
            "VALUES ('acc1','d-ok','v1','agent-a','pass','{}',1)"
        )
        # 撤权未完成
        env.conn.execute(
            "INSERT INTO task_claims (claim_id, task_id, uid, fence, state, lease_expires_at_ms, created_at_ms) "
            "VALUES ('c1','t-ok','agent-b',1,'revoked',1,1)"
        )
        # 前置未完成
        env.conn.execute(
            "INSERT INTO task_dependencies (task_id, depends_on, created_at_ms) "
            "VALUES ('t-ok','t-open',1)"
        )
        env.conn.commit()
        _enforce(env)

        result = gate.release_gate("s1", gate.ACTION_ARCHIVE)
        assert result.ok is False
        assert result.codes == gate.BLOCKER_CODES
        for blocker in result.blockers:
            assert blocker.items, f"{blocker.code} 应有明细行"

    def test_verified_delivery_clears_delivery_blockers(self, env):
        _story(env)
        _phase(env, "s1", status="done")
        _task(env, "s1", status="done")
        _log(env, "s1", "t1")
        _delivery(env, "s1", "t1", "d1", state="accepted", verified=True)
        _enforce(env)
        result = gate.release_gate("s1", gate.ACTION_ARCHIVE)
        assert result.ok is True, result.to_dict()

    def test_closed_bug_does_not_block(self, env):
        _story(env)
        _phase(env, "s1", status="done")
        _task(env, "s1", status="done")
        _log(env, "s1", "t1")
        env.conn.execute(
            "CREATE TABLE IF NOT EXISTS flow_bugs (id TEXT PRIMARY KEY, "
            "issue_id TEXT NOT NULL, title TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'open')"
        )
        env.conn.execute(
            "INSERT INTO flow_bugs (id, issue_id, title, status) VALUES ('b1','s1','bug','closed')"
        )
        env.conn.commit()
        _enforce(env)
        assert gate.release_gate("s1", gate.ACTION_ARCHIVE).codes == ()


# ══════════════════════════════════════════════════════════════════════
# 四、显式 checks（L3 老口径）与 check_story_complete 兼容
# ══════════════════════════════════════════════════════════════════════


class TestLegacyL3:
    def test_explicit_checks_ignore_policy_and_sign_no_token(self, env):
        _story(env)
        _phase(env, "s1", status="open")
        result = gate.release_gate(
            "s1", gate.ACTION_COMPLETE, checks=(gate.B_UNFINISHED_PHASE,)
        )
        assert result.ok is False
        assert result.codes == ("unfinished_phase",)
        assert result.token == ""
        assert _count(env, "gate_tokens") == 0

    def test_unknown_check_code_rejected(self, env):
        with pytest.raises(ValueError):
            gate.release_gate("s1", gate.ACTION_COMPLETE, checks=("nope",))

    def test_unknown_action_rejected(self, env):
        with pytest.raises(ValueError):
            gate.release_gate("s1", "delete")

    def test_check_story_complete_messages(self, env):
        _story(env)
        _phase(env, "s1", "p1", status="open")
        _task(env, "s1", "t1", status="open")

        ok, reason, missing = env.db.check_story_complete("s1")
        assert ok is False
        assert reason == "1 phase(s) not done"
        assert missing == ["Phase 'phase-p1' — open"]

        env.conn.execute("UPDATE flow_phases SET status='done' WHERE id='p1'")
        env.conn.commit()
        ok, reason, missing = env.db.check_story_complete("s1")
        assert (ok, reason, missing) == (False, "1 task(s) not done", ["Task 'task-t1' — open"])

        env.conn.execute("UPDATE flow_tasks SET status='done' WHERE id='t1'")
        env.conn.commit()
        assert env.db.check_story_complete("s1") == (True, "All phases and tasks done", [])

    def test_check_story_complete_does_not_depend_on_policy(self, env):
        _story(env)
        _phase(env, "s1", status="done")
        _task(env, "s1", status="done")
        _log(env, "s1", "t1")
        _enforce(env, enforce=0)
        assert env.db.check_story_complete("s1")[0] is True


# ══════════════════════════════════════════════════════════════════════
# 五、阻断态接线：不通过就**不写**（批次 4 把影子换成阻断）
# ══════════════════════════════════════════════════════════════════════


class TestBlockingWiring:
    def test_closed_gate_archives_as_before(self, env):
        """关闭态 ⇒ 归档照旧成功（未开闸项目行为与改动前一致）。"""
        _story(env)
        _phase(env, "s1", status="open")
        assert env.db.archive_story("s1") is True
        assert env.db.get_story_opt("s1").status == "archived"

    def test_enforced_gate_raises_and_leaves_status_alone(self, env):
        _story(env)
        _phase(env, "s1", status="open")
        _enforce(env)
        with pytest.raises(gate.GateBlocked) as caught:
            env.db.archive_story("s1", surface="test")
        assert caught.value.surface == "test"
        assert "unfinished_phase" in caught.value.result.codes
        assert env.db.get_story_opt("s1").status == "in_progress"

    def test_auto_archive_path_returns_empty_and_keeps_story(self, env):
        """交付后自动归档：已开闸项目被拦 ⇒ 返回 ""、Story 不动（不向上抛）。"""
        _story(env)
        env.conn.execute(
            "UPDATE issues SET created_by_incarnation='agent-a#1' WHERE id='s1'"
        )
        env.conn.commit()
        _phase(env, "s1", status="open")  # 未完成 ⇒ 门禁（启用态）会报 blockers
        _enforce(env)

        assert env.db.auto_archive_delivered_story("s1", recurring=False) == ""
        assert env.db.get_story_opt("s1").status == "in_progress"

    def test_four_archive_paths_are_wired(self):
        """四条归档路径都必须把「发起面」传进唯一归档入口。

        批次 1 的写法是「每个调用点各自 ``_gate.observe``」，第 5 个调用者一定漏；
        批次 2 收进 ``flow.db.archive_story``；批次 4 删除 ``observe``（改为阻断）。
        断言：四条路径都传了 surface + 没有任何调用点自己 observe。
        """
        surfaces = {
            "flow/db.py": "db.auto_archive_delivered_story",
            "flow/issue_owner.py": "issue_owner.expire_awaiting_closure",
            "tools/issue_archive.py": "tools.issue_archive",
            "gateway/run_feishu.py": "gateway.feishu.archive",
        }
        for rel, surface in surfaces.items():
            text = (REPO_ROOT / "src" / "shepherd" / rel).read_text(encoding="utf-8")
            assert f'surface="{surface}"' in text, f"{rel} 的归档路径没把发起面传下去"
            assert "gate.observe" not in text, f"{rel} 还在用已删除的 observe"


# ══════════════════════════════════════════════════════════════════════
# 六、降级：库/表缺失时绝不炸
# ══════════════════════════════════════════════════════════════════════


class TestDegrade:
    def test_gate_without_gate_tables_returns_ok(self, legacy_env):
        legacy_env.conn.execute(
            "INSERT INTO issues (id, title, status) VALUES ('s1','t','in_progress')"
        )
        legacy_env.conn.commit()
        result = gate.release_gate("s1", gate.ACTION_ARCHIVE)
        assert result.ok is True
        assert result.enabled is False

    def test_gate_with_missing_db_fails_closed(self, tmp_path, monkeypatch):
        """库打不开 ⇒ **判不了就不许放行**（默认 fail-closed）。

        风险不在「返回不 ok」，而在**判库 ≠ 写库**：门禁打不开库 A、写入落在库 B
        （路径配错 / 传了别的 conn）时，旧行为会在空库上判「关闭态」而放行一次本该
        被拦的写入。
        """
        missing = str(tmp_path / "nope.db")
        monkeypatch.setattr(flow_db, "DB_PATH", missing, raising=False)
        monkeypatch.setattr(flow_db, "FLOW_DB_PATH", missing, raising=False)
        result = gate.release_gate("s1", gate.ACTION_ARCHIVE, path=missing)
        assert result.ok is False
        assert result.enabled is False
        assert result.codes == (gate.B_GATE_UNAVAILABLE,)
        assert result.can_override is False      # 判不了不该给人开覆盖口子
        assert result.snapshot["policy"] == "unavailable"
        assert not (tmp_path / "nope.db").exists(), "门禁绝不能创建库"

    def test_missing_db_may_be_allowed_explicitly(self, tmp_path, monkeypatch):
        """要放行必须**显式**说 ``allow_unavailable=True``（一次性运维脚本场景）。"""
        missing = str(tmp_path / "nope.db")
        monkeypatch.setattr(flow_db, "DB_PATH", missing, raising=False)
        monkeypatch.setattr(flow_db, "FLOW_DB_PATH", missing, raising=False)
        result = gate.release_gate(
            "s1", gate.ACTION_ARCHIVE, path=missing, allow_unavailable=True
        )
        assert result.ok is True
        assert result.enabled is False
        assert result.snapshot["policy"] == "unavailable"
        assert not (tmp_path / "nope.db").exists(), "门禁绝不能创建库"

    def test_check_story_complete_without_gate_tables(self, legacy_env):
        legacy_env.conn.execute(
            "INSERT INTO issues (id, title, status) VALUES ('s1','t','in_progress')"
        )
        legacy_env.conn.execute(
            "INSERT INTO flow_phases (id, issue_id, title, sequence, status) VALUES ('p1','s1','阶段',1,'done')"
        )
        legacy_env.conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, status) VALUES ('t1','p1','s1','任务','done')"
        )
        legacy_env.conn.commit()
        assert legacy_env.db.check_story_complete("s1") == (
            True, "All phases and tasks done", []
        )


# ══════════════════════════════════════════════════════════════════════
# 七、数据条件触发器：有交付的任务禁止物理删除（不依赖开关）
# ══════════════════════════════════════════════════════════════════════


class TestDeliveryDeleteGuard:
    def test_delete_allowed_without_delivery(self, env):
        _story(env)
        _phase(env, "s1")
        _task(env, "s1")
        env.conn.execute("DELETE FROM flow_tasks WHERE id='t1'")
        env.conn.commit()
        assert _count(env, "flow_tasks") == 0

    def test_delete_aborted_when_delivery_exists(self, env):
        _story(env)
        _phase(env, "s1")
        _task(env, "s1")
        _delivery(env, "s1", "t1", "d1", state="submitted")
        with pytest.raises(sqlite3.DatabaseError) as exc:
            env.conn.execute("DELETE FROM flow_tasks WHERE id='t1'")
        env.conn.rollback()
        assert "task_has_delivery" in str(exc.value)


# ══════════════════════════════════════════════════════════════════════
# 八、迁移执行器：文件头声明式依赖（本库不承载这些表 ⇒ 整文件跳过）
# ══════════════════════════════════════════════════════════════════════


class TestMigrationRunnerRequiresTable:
    def test_file_skipped_when_required_table_missing(self, tmp_path, caplog):
        db_path = tmp_path / "bare.db"
        mig_dir = tmp_path / "m"
        mig_dir.mkdir()
        (mig_dir / "900_needs_ghost.sql").write_text(
            "-- 依赖 ghost 表\n"
            "-- requires-table: ghost\n"
            "CREATE TABLE IF NOT EXISTS side (x TEXT);\n",
            encoding="utf-8",
        )
        runner = MigrationRunner(db_path=str(db_path), migrations_dir=str(mig_dir))
        with caplog.at_level("WARNING", logger="shepherd.migration_runner"):
            applied = runner.run_all()

        assert [m.version for m in applied] == [900]
        assert runner.get_applied_versions() == {900}   # 账本照记
        assert any("required table(s)" in r.getMessage() for r in caplog.records)

        conn = sqlite3.connect(str(db_path))
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        assert "side" not in tables, "整文件跳过 ⇒ 一条语句都不执行"

    def test_file_applied_when_required_table_present(self, tmp_path):
        db_path = tmp_path / "real.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()

        mig_dir = tmp_path / "m"
        mig_dir.mkdir()
        (mig_dir / "901_needs_t.sql").write_text(
            "-- requires-table: t\n"
            "CREATE TRIGGER trg_y AFTER INSERT ON t BEGIN SELECT 1; END;\n",
            encoding="utf-8",
        )
        MigrationRunner(db_path=str(db_path), migrations_dir=str(mig_dir)).run_all()

        conn = sqlite3.connect(str(db_path))
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        conn.close()
        assert "trg_y" in names

    def test_marker_only_counted_in_file_header(self, tmp_path):
        db_path = tmp_path / "real.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()

        mig_dir = tmp_path / "m"
        mig_dir.mkdir()
        # 正文里的同名注释不算依赖（否则说明文字会变成跳过条件）
        (mig_dir / "902_body_comment.sql").write_text(
            "CREATE TABLE IF NOT EXISTS u (x TEXT);\n"
            "-- requires-table: ghost\n",
            encoding="utf-8",
        )
        MigrationRunner(db_path=str(db_path), migrations_dir=str(mig_dir)).run_all()

        conn = sqlite3.connect(str(db_path))
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        assert "u" in tables

    def test_real_migrations_apply_to_bare_memory_db(self, tmp_path):
        """memory.db 场景：flow 表不存在 ⇒ 023/024 整文件跳过，整轮迁移不中断。"""
        db_path = tmp_path / "memory.db"
        applied = MigrationRunner(
            db_path=str(db_path), migrations_dir=str(MIGRATIONS_DIR)
        ).run_all()
        assert {23, 24} <= {m.version for m in applied}

        conn = sqlite3.connect(str(db_path))
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        conn.close()
        # 跳过 = 一条语句都没执行（门禁表也不在本库出现）
        assert "gate_policy" not in tables
        assert "domain_events" not in tables
        assert "trg_story_archive_gate" not in triggers

    def test_flow_db_gets_full_gate_layer(self, env):
        """flow.db（flow 表存在）⇒ 023/024 全部落地。"""
        tables = {r[0] for r in env.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        triggers = {r[0] for r in env.conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        assert set(NEW_TABLES) <= tables
        assert {"trg_story_archive_gate", "trg_story_complete_gate",
                "trg_task_no_delete_with_delivery"} <= triggers


# ══════════════════════════════════════════════════════════════════════
# 九、任务依赖：完成态只认 phase_graph.TASK_COMPLETE_STATES
# ══════════════════════════════════════════════════════════════════════


def _dep(env, task_id: str, depends_on: str) -> None:
    env.conn.execute(
        "INSERT INTO task_dependencies (task_id, depends_on, created_at_ms) VALUES (?, ?, ?)",
        (task_id, depends_on, 1_700_000_000_000),
    )
    env.conn.commit()


class TestDependencyCompletionStates:
    """036 起 Task 完成态是 ``resolved`` —— 依赖检查漏改会让完成路径永久锁死。"""

    @pytest.mark.parametrize("dep_status", ["resolved", "legacy_done", "done"])
    def test_dependency_on_completed_task_is_satisfied(self, env, dep_status: str):
        _story(env)
        _phase(env, "s1", "p1", status="done")
        _task(env, "s1", "t-first", status=dep_status)
        _task(env, "s1", "t-second", status="resolved")
        _log(env, "s1", "t-first", "r-first")
        _log(env, "s1", "t-second", "r-second")
        _dep(env, "t-second", "t-first")
        _enforce(env)

        result = gate.release_gate("s1", gate.ACTION_COMPLETE, conn=env.conn)

        assert "dependency_unmet" not in result.codes, [b.to_dict() for b in result.blockers]
        assert result.ok is True, [b.to_dict() for b in result.blockers]

    @pytest.mark.parametrize("dep_status", ["open", "in_progress", "assigned"])
    def test_dependency_on_unfinished_task_still_unmet(self, env, dep_status: str):
        _story(env)
        _phase(env, "s1", "p1")
        _task(env, "s1", "t-first", status=dep_status)
        _task(env, "s1", "t-second", status="resolved")
        _log(env, "s1", "t-second", "r-second")
        _dep(env, "t-second", "t-first")
        _enforce(env)

        result = gate.release_gate("s1", gate.ACTION_COMPLETE, conn=env.conn)

        assert result.ok is False
        assert "dependency_unmet" in result.codes
        blocker = next(b for b in result.blockers if b.code == "dependency_unmet")
        assert blocker.refs == ("t-first",), blocker.to_dict()
        assert dep_status in " ".join(blocker.items)
