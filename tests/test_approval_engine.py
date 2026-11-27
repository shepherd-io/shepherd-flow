"""审批引擎单测 · Unit tests for ApprovalEngine (approval/engine.py).

覆盖 · Coverage:
- request→resolve 全流程（approve/reject）
- 超时 fail-closed（TTL 到未决策 → timeout）
- 并发多审批独立解锁
- 防重复申请（has_pending）
- resolve 边界（不存在 / 重复 resolve / 非法 decision）
- get / list_pending
- issue_approvals → approval_requests 迁移
"""

import asyncio
import json
import os
import sqlite3

import pytest

from src.shepherd.approval.engine import (
    ApprovalEngine,
    ApprovalRequest,
    ApprovalStorageError,
    default_db_path,
    migrate_story_approvals,
    ensure_schema,
)


@pytest.fixture
def engine(tmp_path):
    return ApprovalEngine(db_path=str(tmp_path / "approval.db"))


# ── 全流程 · Full flow ──

class TestRequestResolve:
    @pytest.mark.asyncio
    async def test_request_approve_full_flow(self, engine):
        """request 挂起 → resolve approve → request 返回 approved，resolve 返回 True."""
        task = asyncio.create_task(
            engine.request(
                "story.delete", "Story abc", risk_level="P0",
                requester="agent:muyangren", chat_id="oc_1",
                context={"story_id": "abc", "reason": "test"},
                timeout=30,
            )
        )
        await asyncio.sleep(0.05)  # 让 request 落库并挂起

        pending = engine.list_pending()
        assert len(pending) == 1
        approval_id = pending[0].id

        ok = await engine.resolve(approval_id, "approve", decided_by="ou_user")
        assert ok is True

        req = await task
        assert req.status == "approved"
        assert req.decision == "approve"
        assert req.decided_by == "ou_user"
        assert req.resolved_at

        # 落库可审计
        fresh = engine.get(approval_id)
        assert fresh.status == "approved"
        assert fresh.action == "story.delete"
        assert fresh.risk_level == "P0"
        assert fresh.context_dict() == {"story_id": "abc", "reason": "test"}
        assert fresh.chat_id == "oc_1"
        assert fresh.requester == "agent:muyangren"

    @pytest.mark.asyncio
    async def test_request_reject_full_flow(self, engine):
        """request 挂起 → resolve reject → request 返回 rejected，resolve 返回 False."""
        task = asyncio.create_task(
            engine.request("config.modify", "config.yaml", timeout=30)
        )
        await asyncio.sleep(0.05)
        approval_id = engine.list_pending()[0].id

        ok = await engine.resolve(approval_id, "reject", decided_by="ou_user")
        assert ok is False

        req = await task
        assert req.status == "rejected"
        assert req.decision == "reject"
        assert req.decided_by == "ou_user"

    @pytest.mark.asyncio
    async def test_request_without_adapter_still_works(self, engine):
        """无 adapter 时 request 正常落库挂起（由外部 resolve 解锁）. """
        task = asyncio.create_task(engine.request("skill.delete", "Skill x", timeout=30))
        await asyncio.sleep(0.05)
        approval_id = engine.list_pending()[0].id
        await engine.resolve(approval_id, "approve")
        req = await task
        assert req.status == "approved"

    @pytest.mark.asyncio
    async def test_request_returns_final_db_state(self, engine):
        """request 返回的是 DB 最新状态（非内存对象）."""
        task = asyncio.create_task(engine.request("a", "t", timeout=30))
        await asyncio.sleep(0.05)
        approval_id = engine.list_pending()[0].id
        await engine.resolve(approval_id, "approve", decided_by="ou")
        req = await task
        assert req.id == approval_id
        assert req.status == "approved"


# ── 超时 fail-closed · Timeout fail-closed ──

class TestTimeout:
    @pytest.mark.asyncio
    async def test_timeout_fail_closed(self, engine):
        """TTL 到未决策 → status=timeout（fail-closed），不通过."""
        req = await engine.request("data.batch", "clear-all", timeout=0.2)
        assert req.status == "timeout"
        assert engine.get(req.id).status == "timeout"
        assert not req.approved()

    @pytest.mark.asyncio
    async def test_resolve_after_timeout_is_rejected(self, engine):
        """超时后 resolve 到达 → 校验非 pending → 返回 False，状态不变."""
        req = await engine.request("a", "t", timeout=0.2)
        assert req.status == "timeout"
        ok = await engine.resolve(req.id, "approve", decided_by="ou_late")
        assert ok is False
        assert engine.get(req.id).status == "timeout"
        assert engine.get(req.id).decided_by == ""


# ── 并发 · Concurrency ──

class TestConcurrency:
    @pytest.mark.asyncio
    async def test_concurrent_approvals_independent(self, engine):
        """多个审批同时 pending，各自独立解锁."""
        t1 = asyncio.create_task(engine.request("story.delete", "Story A", timeout=30))
        t2 = asyncio.create_task(engine.request("story.delete", "Story B", timeout=30))
        await asyncio.sleep(0.05)

        pending = engine.list_pending()
        assert len(pending) == 2
        id_a = next(p.id for p in pending if p.target == "Story A")
        id_b = next(p.id for p in pending if p.target == "Story B")

        # 只解锁 A
        ok_a = await engine.resolve(id_a, "approve", decided_by="ou")
        assert ok_a is True
        req_a = await t1

        assert req_a.status == "approved"
        # B 未被误解锁：DB 中仍是 pending（t2 仍在等待）
        assert engine.get(id_b).status == "pending"

        # 再解锁 B（reject → resolve 返回 False = 未通过，符合语义）
        ok_b = await engine.resolve(id_b, "reject", decided_by="ou")
        assert ok_b is False
        req_b = await t2
        assert req_b.status == "rejected"

    @pytest.mark.asyncio
    async def test_two_requests_same_action_target_dedup(self, engine):
        """has_pending 防重复申请：同 action+target 未决时返回 True."""
        task = asyncio.create_task(engine.request("story.delete", "Story X", timeout=30))
        await asyncio.sleep(0.05)
        assert engine.has_pending("story.delete", "Story X") is True
        assert engine.has_pending("story.delete", "Story Y") is False
        assert engine.has_pending("config.modify", "Story X") is False

        approval_id = engine.list_pending()[0].id
        await engine.resolve(approval_id, "approve")
        await task
        assert engine.has_pending("story.delete", "Story X") is False  # 解决后不再 pending


# ── 查询边界 · Query edge cases ──

class TestQueries:
    def test_get_nonexistent_returns_none(self, engine):
        assert engine.get("apv-nope") is None

    def test_list_pending_filter_by_action(self, engine, tmp_path):
        # 直接落两条不同 action 的 pending
        conn = sqlite3.connect(str(tmp_path / "approval.db"))
        conn.execute(
            "INSERT INTO approval_requests (id, action, target) VALUES ('apv-1', 'story.delete', 'S1')"
        )
        conn.execute(
            "INSERT INTO approval_requests (id, action, target) VALUES ('apv-2', 'config.modify', 'cfg')"
        )
        conn.commit()
        conn.close()

        all_pending = engine.list_pending()
        assert len(all_pending) == 2
        filtered = engine.list_pending(action="config.modify")
        assert len(filtered) == 1
        assert filtered[0].action == "config.modify"

    def test_request_dataclass_helpers(self):
        r = ApprovalRequest(id="apv-1", action="a", target="t", context='{"k": 1}')
        assert r.is_pending()
        assert not r.approved()
        assert r.context_dict() == {"k": 1}
        r2 = ApprovalRequest(id="apv-2", action="a", target="t", status="approved", decision="approve")
        assert r2.approved()
        assert not r2.is_pending()


class TestResolveEdge:
    @pytest.mark.asyncio
    async def test_resolve_nonexistent_returns_false(self, engine):
        assert await engine.resolve("apv-ghost", "approve") is False

    @pytest.mark.asyncio
    async def test_double_resolve_second_returns_false(self, engine):
        task = asyncio.create_task(engine.request("a", "t", timeout=30))
        await asyncio.sleep(0.05)
        approval_id = engine.list_pending()[0].id
        assert await engine.resolve(approval_id, "approve") is True
        assert await engine.resolve(approval_id, "reject") is False  # 已非 pending
        req = await task
        assert req.status == "approved"

    @pytest.mark.asyncio
    async def test_resolve_invalid_decision_raises(self, engine):
        task = asyncio.create_task(engine.request("a", "t", timeout=30))
        await asyncio.sleep(0.05)
        approval_id = engine.list_pending()[0].id
        with pytest.raises(ValueError):
            await engine.resolve(approval_id, "maybe")
        # 审批未被破坏
        assert engine.get(approval_id).status == "pending"
        await engine.resolve(approval_id, "approve")
        await task

    @pytest.mark.asyncio
    async def test_request_invalid_risk_level_raises(self, engine):
        with pytest.raises(ValueError):
            await engine.request("a", "t", risk_level="P9")


# ── 迁移 · Migration ──

class TestMigration:
    def _make_legacy_table(self, db_path):
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE issue_approvals (
                approval_id   TEXT PRIMARY KEY,
                issue_id      TEXT NOT NULL,
                action        TEXT NOT NULL DEFAULT 'delete',
                chat_id       TEXT NOT NULL DEFAULT '',
                agent_profile TEXT NOT NULL DEFAULT '',
                created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                status        TEXT NOT NULL DEFAULT 'pending'
            );
            """
        )
        conn.execute(
            "INSERT INTO issue_approvals (approval_id, issue_id, action, chat_id, agent_profile, status) "
            "VALUES ('apv-legacy-1', 'story-001', 'delete', 'oc_1', 'muyangren', 'pending')"
        )
        conn.execute(
            "INSERT INTO issue_approvals (approval_id, issue_id, action, chat_id, agent_profile, status) "
            "VALUES ('apv-legacy-2', 'story-002', 'delete', 'oc_2', '', 'approved')"
        )
        conn.commit()
        conn.close()

    def test_migrate_legacy_story_approvals(self, tmp_path):
        """issue_approvals 旧数据迁移为 action='story.delete'，幂等."""
        db_path = str(tmp_path / "migrate.db")
        self._make_legacy_table(db_path)

        n = migrate_story_approvals(db_path)
        assert n == 2

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM approval_requests ORDER BY id"
        ).fetchall()
        conn.close()
        assert len(rows) == 2
        r1 = rows[0]
        assert r1["id"] == "apv-legacy-1"
        assert r1["action"] == "story.delete"
        assert r1["target"] == "Story story-001"
        assert r1["risk_level"] == "P0"
        assert r1["requester"] == "agent:muyangren"
        assert r1["chat_id"] == "oc_1"
        assert r1["status"] == "pending"
        r2 = rows[1]
        assert r2["id"] == "apv-legacy-2"
        assert r2["requester"] == ""  # 空 agent_profile → 空 requester
        assert r2["status"] == "approved"

    def test_migrate_is_idempotent(self, tmp_path):
        """重复迁移不产生重复记录."""
        db_path = str(tmp_path / "migrate.db")
        self._make_legacy_table(db_path)
        assert migrate_story_approvals(db_path) == 2
        assert migrate_story_approvals(db_path) == 0  # 第二次全部跳过

    def test_migrate_no_legacy_table(self, tmp_path):
        """无 issue_approvals 表时返回 0 不报错."""
        db_path = str(tmp_path / "empty.db")
        ensure_schema(db_path)
        assert migrate_story_approvals(db_path) == 0

    def test_migrate_preserves_legacy_table(self, tmp_path):
        """迁移后旧表保留（兼容读，迁移前旧流程可用）."""
        db_path = str(tmp_path / "migrate.db")
        self._make_legacy_table(db_path)
        migrate_story_approvals(db_path)
        conn = sqlite3.connect(db_path)
        row = conn.execute(
            "SELECT COUNT(*) FROM issue_approvals"
        ).fetchone()
        conn.close()
        assert row[0] == 2


# ── 审计记录 · Audit-only record (P2) ──

class TestRecordAudit:
    def test_record_audit_creates_auditable_row(self, engine):
        """P2 仅审计：落库即放行（status='approved', decision='audit'），不阻塞."""
        req = engine.record_audit(
            "tool.call", "read-stats", risk_level="P2",
            requester="agent:muyangren", chat_id="oc_1",
            context={"op": "stats"},
        )
        assert req.status == "approved"
        assert req.decision == "audit"
        assert req.risk_level == "P2"
        assert req.decided_by == "audit:P2"
        assert req.resolved_at

        fresh = engine.get(req.id)
        assert fresh is not None
        assert fresh.status == "approved"
        assert fresh.decision == "audit"
        assert fresh.context_dict() == {"op": "stats"}
        # 不产生 pending（不阻塞任何等待方）
        assert engine.list_pending() == []

    def test_record_audit_invalid_risk_level_raises(self, engine):
        with pytest.raises(ValueError):
            engine.record_audit("a", "t", risk_level="P9")


# ── 库路径单一真源 + 父目录自建 · Single-source DB path & parent dir ──
#
# 现场形态（全新机器首次启动即崩）：审批库默认路径曾**手拼** `~/.shepherd/data/flow.db`，
# 且 `sqlite3.connect` 之前没人建父目录 => `sqlite3.OperationalError: unable to open
# database file` -> systemd `Restart=always` 反复重启。下面这组用例钉住四条：
#   (1) 路径只从 `paths` 出口取（跟着 `SHEPHERD_HOME` 搬）
#   (2) 父目录在连接前被建（700）
#   (3) `SHEPHERD_FLOW_DB_PATH` 仍优先
#   (4) 老实例不被改动


def test_default_db_path_comes_from_the_single_outlet(monkeypatch, tmp_path):
    """(1) 默认库路径 = `paths.get_flow_db_path()`（不再自己拼 `~/.shepherd/...`）。"""
    from shepherd import paths

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "x"))
    monkeypatch.delenv("SHEPHERD_FLOW_DB_PATH", raising=False)

    assert default_db_path() == paths.get_flow_db_path()
    assert default_db_path() == str(tmp_path / "x" / "data" / "flow.db")


def test_empty_instance_bootstraps_missing_data_dir_as_700(monkeypatch, tmp_path):
    """(2) 空实例（没有 data/）=> 初始化成功，且目录被建为 700（真实首次启动形态）。"""
    home = tmp_path / "home"
    shepherd_home = home / ".shepherd"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHEPHERD_HOME", str(shepherd_home))
    monkeypatch.delenv("SHEPHERD_FLOW_DB_PATH", raising=False)
    assert not (shepherd_home / "data").exists(), "前置：data/ 必须不存在"

    eng = ApprovalEngine()                       # 崩溃点（原实现这里是 OperationalError）

    data_dir = shepherd_home / "data"
    assert data_dir.is_dir()
    assert (data_dir / "flow.db").is_file()
    assert os.stat(data_dir).st_mode & 0o777 == 0o700
    assert eng._db_path == str(data_dir / "flow.db")
    # 表真的建出来了（不是只连上）
    assert eng.list_pending() == []


def test_custom_shepherd_home_moves_the_db(monkeypatch, tmp_path):
    """(1) `SHEPHERD_HOME=<tmp>/x` => 库落在 `x/data/flow.db`，不落 `~/.shepherd`。"""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "x"))
    monkeypatch.delenv("SHEPHERD_FLOW_DB_PATH", raising=False)

    ApprovalEngine()

    assert (tmp_path / "x" / "data" / "flow.db").is_file()
    assert not (tmp_path / "home" / ".shepherd").exists()


def test_flow_db_path_env_still_wins(monkeypatch, tmp_path):
    """(3) `SHEPHERD_FLOW_DB_PATH` 仍优先生效（且不去碰 SHEPHERD_HOME/data）。"""
    target = tmp_path / "y" / "f.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "x"))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(target))

    ApprovalEngine()

    assert target.is_file()
    assert not (tmp_path / "x" / "data").exists()


def test_existing_instance_keeps_rows_and_permissions(monkeypatch, tmp_path):
    """(4) 老实例（目录已存在、有数据）：不报错、行数不变、权限不被改动。"""
    data_dir = tmp_path / "old" / "data"
    data_dir.mkdir(parents=True)
    os.chmod(data_dir, 0o755)                    # 刻意不是 700：不能被「顺手修」成 700
    db_path = data_dir / "flow.db"
    ensure_schema(str(db_path))
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO approval_requests (id, action, target, status) "
            "VALUES ('keep-me', 'story.delete', 'Story old', 'approved')"
        )
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "old"))
    monkeypatch.delenv("SHEPHERD_FLOW_DB_PATH", raising=False)

    eng = ApprovalEngine()

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT count(*) FROM approval_requests").fetchone()[0] == 1
    finally:
        conn.close()
    assert os.stat(data_dir).st_mode & 0o777 == 0o755, "既有目录权限被改了"
    assert eng.get("keep-me") is not None


def test_undirectoryable_path_raises_human_error(monkeypatch, tmp_path):
    """父目录建不出来 => 人话错误（路径 + `mkdir -p`），不是裸 OperationalError。"""
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")                      # 用它当父目录 => makedirs 必失败
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SHEPHERD_FLOW_DB_PATH", raising=False)

    with pytest.raises(ApprovalStorageError) as excinfo:
        ApprovalEngine(db_path=str(blocker / "data" / "flow.db"))

    msg = str(excinfo.value)
    assert "审批库不可用" in msg
    assert str(blocker / "data") in msg, msg      # 说清路径
    assert "mkdir -p" in msg, msg                 # 给一行修法
    assert not isinstance(excinfo.value, sqlite3.OperationalError)


def test_connect_failure_is_translated_to_human_error(monkeypatch, tmp_path):
    """连接阶段失败（目录在但打不开）同样翻译成人话 —— 不把英文原文抛给上层。"""
    def _boom(*_a, **_kw):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sqlite3, "connect", _boom)

    with pytest.raises(ApprovalStorageError) as excinfo:
        ApprovalEngine(db_path=str(tmp_path / "home" / "data" / "flow.db"))

    assert "审批库不可用" in str(excinfo.value)
    assert "mkdir -p" in str(excinfo.value)
