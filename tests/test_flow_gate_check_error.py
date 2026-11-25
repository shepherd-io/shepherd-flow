"""门禁 fail-closed：**policy 模式下 blocker 求值异常不得跳过**。

回归的病（批次 4 遗留）：``release_gate`` 里 ``strict = not gated``，于是 policy
模式 ``gated=True`` 时 ``strict=False``，``_collect`` 捕获异常后只
``logger.warning`` 并**跳过该项** —— 表缺失 / SQL 报错 / 结构漂移时那条检查静默
通过，Story 可能被放行。「完成门禁」唯一会静默放行的地方就是这里。

现在口径（本文件锁住）：

1. **判不了 = 不放行**：求值失败 ⇒ ``check_error`` blocker + ``ok=False``，
   明细进 ``snapshot.errors``（``[{check, error_type}]``），日志 ``logger.error``。
2. ``check_error`` **不进** ``BLOCKER_CODES``（与 ``gate_unavailable`` 同款：
   它不是业务检查项，进枚举会改 ``checked`` 计数与返回顺序）。
3. **关闭态零行为改变**：policy 未启用 ⇒ 连求值都不发生，同一注入下仍 ``ok=True``。
4. **显式 ``checks=`` 零行为改变**：老硬门照旧**抛异常**（不吞）。
"""

from __future__ import annotations

import logging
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

EVIDENCE_CODES = (
    gate.B_MISSING_EVIDENCE,
    gate.B_UNVERIFIED_DELIVERY,
    gate.B_SUPERSEDED_DELIVERY,
)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """临时 flow.db：存量 schema（``ensure_schema``）+ 023/024（与 test_flow_gate 同构）。"""
    db_path = tmp_path / "flow.db"
    monkeypatch.setattr(flow_db, "DB_PATH", str(db_path), raising=False)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(db_path), raising=False)
    flow_db.ensure_schema()

    mig_dir = tmp_path / "gate-migrations"
    mig_dir.mkdir(exist_ok=True)
    for name in SQL_FILES:
        shutil.copy(MIGRATIONS_DIR / name, mig_dir / name)
    MigrationRunner(db_path=str(db_path), migrations_dir=str(mig_dir)).run_all()

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        yield SimpleNamespace(path=str(db_path), conn=conn, db=flow_db)
    finally:
        conn.close()


def _story(env, sid: str = "s1", *, status: str = "in_progress") -> None:
    env.conn.execute(
        "INSERT INTO flow_stories (id, title, status, owner) VALUES (?, ?, ?, 'agent-a')",
        (sid, f"story-{sid}", status),
    )
    env.conn.commit()


def _phase(env, sid: str, pid: str = "p1", *, status: str = "open") -> None:
    env.conn.execute(
        "INSERT INTO flow_phases (id, story_id, title, sequence, status) VALUES (?,?,?,1,?)",
        (pid, sid, f"phase-{pid}", status),
    )
    env.conn.commit()


def _task(env, sid: str, tid: str = "t1", *, status: str = "open") -> None:
    env.conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, story_id, title, sequence, status) "
        "VALUES (?,?,?,?,1,?)",
        (tid, "p1", sid, f"task-{tid}", status),
    )
    env.conn.commit()


def _log(env, sid: str, tid: str, rid: str = "r1") -> None:
    env.conn.execute(
        "INSERT INTO flow_progress_log (report_id, story_id, task_id, status) "
        "VALUES (?,?,?,'done')",
        (rid, sid, tid),
    )
    env.conn.commit()


def _enforce(env, project_id: str = "") -> None:
    env.conn.execute(
        "INSERT OR REPLACE INTO gate_policy (project_id, enforce, updated_at_ms, updated_by) "
        "VALUES (?, 1, 1, 'tester')",
        (project_id,),
    )
    env.conn.commit()


def _boom(*_args, **_kwargs):
    raise RuntimeError("schema drift: no such column")


def _inject(monkeypatch, code: str):
    """把 ``_CHECKS[code]`` 换成必抛异常的检查（monkeypatch 自动还原）。"""
    monkeypatch.setitem(gate._CHECKS, code, lambda *a, **k: _boom())


# ══════════════════════════════════════════════════════════════════════
# 一、开闸态：判不了 ⇒ 不放行
# ══════════════════════════════════════════════════════════════════════


class TestEnforcedFailsClosed:
    def test_single_check_error_blocks_and_is_recorded(self, env, monkeypatch):
        _story(env)
        _phase(env, "s1", status="done")
        _task(env, "s1", status="done")
        _log(env, "s1", "t1")
        _enforce(env)
        _inject(monkeypatch, gate.B_OPEN_BUG)

        result = gate.release_gate("s1", gate.ACTION_ARCHIVE)

        assert result.ok is False, result.to_dict()
        assert result.codes == (gate.B_CHECK_ERROR,)
        assert result.token == "", "判不了绝不能签 token"
        assert result.snapshot["errors"] == [
            {"check": gate.B_OPEN_BUG, "error_type": "RuntimeError"}
        ]
        blocker = result.blockers[0]
        assert blocker.items and gate.B_OPEN_BUG in blocker.items[0]
        assert blocker.refs == (gate.B_OPEN_BUG,)

    def test_error_is_logged_at_error_level(self, env, monkeypatch, caplog):
        _story(env)
        _enforce(env)
        _inject(monkeypatch, gate.B_OPEN_BUG)

        with caplog.at_level(logging.ERROR, logger="shepherd.flow.gate"):
            gate.release_gate("s1", gate.ACTION_ARCHIVE)

        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors, "求值失败必须以 logger.error 留痕（不是 warning）"
        assert any("check_error" in r.getMessage() for r in errors)

    def test_business_blockers_keep_order_and_check_error_is_appended(self, env, monkeypatch):
        """``BLOCKER_CODES`` 的排序语义不变：业务项按枚举顺序，``check_error`` 追加在后。"""
        _story(env)
        _phase(env, "s1", status="open")     # 真 blocker
        _enforce(env)
        _inject(monkeypatch, gate.B_OPEN_BUG)  # 求值失败

        result = gate.release_gate("s1", gate.ACTION_ARCHIVE)

        assert result.codes == (gate.B_UNFINISHED_PHASE, gate.B_CHECK_ERROR)
        assert result.snapshot["blocker_codes"] == [
            gate.B_UNFINISHED_PHASE,
            gate.B_CHECK_ERROR,
        ]
        assert result.can_override is True, "判不了仍可由人类显式覆盖（写原因 + 审计）"

    def test_evidence_scan_failure_records_three_checks(self, env, monkeypatch):
        """证据面一次扫描出三条 ⇒ 三条都算没判出来（不挑一条假装判过了）。"""
        _story(env)
        _enforce(env)
        monkeypatch.setattr(gate, "_evidence_gaps", _boom)

        result = gate.release_gate("s1", gate.ACTION_ARCHIVE)

        assert result.ok is False
        assert result.codes == (gate.B_CHECK_ERROR,)
        assert {e["check"] for e in result.snapshot["errors"]} == set(EVIDENCE_CODES)
        assert {e["error_type"] for e in result.snapshot["errors"]} == {"RuntimeError"}

    def test_task_load_failure_blocks_every_check(self, env, monkeypatch):
        """连任务清单都读不出来 ⇒ 默认口径下每一项都判不了（宁可全拦，不猜）。"""
        _story(env)
        _enforce(env)
        monkeypatch.setattr(gate, "_load_tasks", _boom)

        result = gate.release_gate("s1", gate.ACTION_ARCHIVE)

        assert result.ok is False
        assert result.codes == (gate.B_CHECK_ERROR,)
        assert {e["check"] for e in result.snapshot["errors"]} == set(gate.BLOCKER_CODES)

    def test_archive_path_raises_with_check_error(self, env, monkeypatch):
        """端到端：已开闸 + 求值失败 ⇒ 归档入口抛 ``GateBlocked``，状态一行不改。"""
        _story(env)
        _phase(env, "s1", status="done")
        _task(env, "s1", status="done")
        _log(env, "s1", "t1")
        _enforce(env)
        _inject(monkeypatch, gate.B_DEPENDENCY_UNMET)

        with pytest.raises(gate.GateBlocked) as caught:
            env.db.archive_story("s1", surface="test")
        assert gate.B_CHECK_ERROR in caught.value.result.codes
        assert env.db.get_story_opt("s1").status == "in_progress"

    def test_human_override_still_works_with_check_error(self, env, monkeypatch):
        """判不了时人类覆盖口子仍在：要写原因，token 带 ``override_reason``，审计可查。"""
        _story(env)
        _enforce(env)
        _inject(monkeypatch, gate.B_OPEN_BUG)

        result = gate.override_gate(
            "s1", gate.ACTION_ARCHIVE, reason="人工确认 schema 漂移，先归档", issued_by="human"
        )
        assert result.ok is True
        assert result.token.startswith(gate.TOKEN_PREFIX)
        row = env.conn.execute(
            "SELECT override_reason FROM gate_tokens WHERE token = ?", (result.token,)
        ).fetchone()
        assert row["override_reason"] == "人工确认 schema 漂移，先归档"
        event = env.conn.execute(
            "SELECT payload_json FROM domain_events WHERE action = 'gate.override'"
        ).fetchone()
        assert gate.B_CHECK_ERROR in event["payload_json"]


# ══════════════════════════════════════════════════════════════════════
# 二、关闭态 / 显式 checks：零行为改变
# ══════════════════════════════════════════════════════════════════════


class TestZeroBehaviourChange:
    def test_closed_gate_still_passes_with_same_injection(self, env, monkeypatch):
        """policy 未启用 ⇒ 连求值都不发生：同一注入下仍 ``ok=True``（不拦人）。"""
        _story(env)
        _phase(env, "s1", status="open")
        _inject(monkeypatch, gate.B_UNFINISHED_PHASE)

        result = gate.release_gate("s1", gate.ACTION_ARCHIVE)

        assert result.ok is True
        assert result.enabled is False
        assert result.codes == ()
        assert result.snapshot["policy"] == "disabled"
        assert "errors" not in result.snapshot

    def test_explicit_checks_still_raise(self, env, monkeypatch):
        """显式 ``checks=`` 是老硬门：不吞异常，原样抛出。"""
        _story(env)
        _inject(monkeypatch, gate.B_UNFINISHED_PHASE)

        with pytest.raises(RuntimeError, match="schema drift"):
            gate.release_gate(
                "s1", gate.ACTION_COMPLETE, checks=(gate.B_UNFINISHED_PHASE,)
            )

    def test_check_story_complete_still_raises(self, env, monkeypatch):
        _story(env)
        _inject(monkeypatch, gate.B_UNFINISHED_TASK)

        with pytest.raises(RuntimeError, match="schema drift"):
            env.db.check_story_complete("s1")


# ══════════════════════════════════════════════════════════════════════
# 三、契约：新编码非枚举、名字稳定
# ══════════════════════════════════════════════════════════════════════


class TestContract:
    def test_check_error_code_is_stable_and_not_enumerated(self):
        assert gate.B_CHECK_ERROR == "check_error"
        assert gate.B_CHECK_ERROR not in gate.BLOCKER_CODES
        assert len(gate.BLOCKER_CODES) == 10, "业务枚举数量与顺序不得因本改动漂移"
        assert gate.BLOCKER_CODES[0] == gate.B_UNFINISHED_PHASE
        assert gate.BLOCKER_CODES[-1] == gate.B_DEPENDENCY_UNMET

    def test_policy_snapshot_states(self, env):
        assert gate.policy_snapshot(path=env.path)["state"] == "closed"
        _enforce(env)
        snap = gate.policy_snapshot(path=env.path)
        assert snap["state"] == "enforced"
        assert snap["enforced_projects"] == ["(全局)"]

    def test_policy_snapshot_absent_and_not_installed(self, tmp_path):
        absent = str(tmp_path / "nope.db")
        assert gate.policy_snapshot(path=absent)["state"] == "absent"
        assert not Path(absent).exists(), "只读探测绝不能创建库"

        bare = tmp_path / "bare.db"
        conn = sqlite3.connect(str(bare))
        conn.close()
        assert gate.policy_snapshot(path=str(bare))["state"] == "not_installed"
