"""C2 验收 · 群 → 项目绑定（``gateway/project_binding.py`` + ``bind_project`` 工具）.

设计依据：
  Obsidian《项目归属与知识库 推进方案》C2
  Obsidian《群聊项目归属与话题增量同步》§四（绑定流程）/ §八（权限）

本文件断言的六条验收：

  1. ⭐ 绑定 / 解绑 / 解析正确；未绑定 ⇒ ``None``（不抛异常）
  2. ⭐ 重复绑定幂等（同一项目 = no-op，不长第二行、不改 bound_by）
  3. ⭐ 换绑 = 原地更新（一群一项目，仍是一行）
  4. ⭐ 匿名绑定被拒（``bound_by`` 为空 ⇒ ``ValueError``，一行都不写）
  5. ⭐ 审计：真实变更写 ``audit.db`` 的 ``decision_audit``（群 / 项目 / 谁 / 何时）
  6. ⭐ 工具层权限：未识别身份 / 非 owner / 非白名单 ⇒ ``denied`` 且不落库；
     owner 与白名单放行；工具缺上下文时 fail-closed

另有两条结构校验（本仓既定纪律）：
  - ``migrations-runtime/029_project_groups.sql`` 可重放且幂等；
  - 迁移文件 DDL 与运行时自愈 DDL（``project_binding.SCHEMA_SQL``）逐字一致。

边界：只用临时库（``SHEPHERD_RUNTIME_DB_PATH`` / ``SHEPHERD_AUDIT_DB_PATH`` /
monkeypatch ``flow_db.DB_PATH``），不碰生产库、不起网关。
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from shepherd.flow import db as flow_db
from shepherd.gateway import project_binding as PB
from shepherd.gateway.tools import project_admin as admin
from shepherd.migration_runner import Migration, MigrationRunner

MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "shepherd"
    / "migrations-runtime"
    / "029_project_groups.sql"
)


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture()
def dbs(tmp_path, monkeypatch):
    """临时 runtime.db / audit.db / flow.db（真实 DDL），返回路径三元组。"""
    runtime = tmp_path / "runtime.db"
    audit = tmp_path / "audit.db"
    flow = tmp_path / "flow.db"
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(audit))
    monkeypatch.setattr(flow_db, "DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(flow))
    flow_db.ensure_schema()
    return runtime, audit, flow


@pytest.fixture(autouse=True)
def _clean_injected_state():
    """工具模块的上下文 / 白名单是进程级状态 ⇒ 每个用例前后都清空。"""
    admin.reset_project_admin_context()
    yield
    admin.reset_project_admin_context()


def _make_project(flow_path: Path, project_id: str, name: str, created_by: str = "") -> None:
    conn = sqlite3.connect(str(flow_path))
    try:
        conn.execute(
            "INSERT INTO projects (id, name, project_key, created_by) "
            "VALUES (?, ?, ?, ?)",
            (project_id, name, project_id[:6].upper(), created_by),
        )
        conn.commit()
    finally:
        conn.close()


def _rows(runtime_path: Path) -> list[tuple]:
    conn = sqlite3.connect(str(runtime_path))
    try:
        return conn.execute(
            "SELECT chat_id, project_id, bound_by, bound_at, note FROM project_groups"
        ).fetchall()
    finally:
        conn.close()


def _audit_rows(audit_path: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(audit_path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT decision_type, summary, context_snapshot, created_at "
            "FROM decision_audit ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def _norm_sql(sql: str) -> str:
    """去注释 + 压空白（用于比对两处 DDL 是否逐字一致）。"""
    kept = [line for line in sql.splitlines() if not line.strip().startswith("--")]
    return re.sub(r"\s+", " ", " ".join(kept)).strip().rstrip(";").strip()


# ── 1. 绑定 / 解析 / 解绑 ─────────────────────────────────────────────

def test_unbound_chat_resolves_to_none(dbs):
    """未绑定的群 ⇒ ``None``（这是正常状态，不是错误）。"""
    assert PB.resolve("oc_never_bound") is None
    assert PB.get_binding("oc_never_bound") is None


def test_bind_then_resolve_and_unbind(dbs):
    runtime, _, _ = dbs
    binding = PB.bind("oc_group_1", "prj-a", bound_by="human:ou_alice", note="原话：把本群绑到A")

    assert binding.status == PB.STATUS_BOUND
    assert binding.chat_id == "oc_group_1"
    assert binding.project_id == "prj-a"
    assert binding.bound_by == "human:ou_alice"
    assert binding.bound_at  # 由数据库 datetime('now','localtime') 落
    assert binding.note == "原话：把本群绑到A"

    assert PB.resolve("oc_group_1") == "prj-a"
    assert _rows(runtime) == [
        ("oc_group_1", "prj-a", "human:ou_alice", binding.bound_at, "原话：把本群绑到A")
    ]

    assert PB.unbind("oc_group_1") is True
    assert PB.resolve("oc_group_1") is None
    assert PB.unbind("oc_group_1") is False  # 已经是未绑定 ⇒ 没事可做


def test_resolve_returns_none_instead_of_raising_on_broken_db(dbs):
    """库打不开（路径是个目录）⇒ ``None``，绝不把异常抛给调用方。"""
    runtime, _, _ = dbs
    runtime.unlink(missing_ok=True)
    runtime.mkdir()

    assert PB.resolve("oc_group_1") is None
    assert PB.resolve("") is None
    assert PB.unbind("oc_group_1") is False


# ── 2 & 3. 幂等 / 换绑 ───────────────────────────────────────────────

def test_rebinding_same_project_is_noop(dbs):
    """重复绑定同一项目 ⇒ ``already_bound``，**不改任何字段**（含 bound_by）。"""
    runtime, _, _ = dbs
    first = PB.bind("oc_group_1", "prj-a", bound_by="human:ou_alice")

    second = PB.bind("oc_group_1", "prj-a", bound_by="human:ou_bob", note="改个备注")

    assert second.status == PB.STATUS_ALREADY_BOUND
    assert second.bound_by == "human:ou_alice"  # 原绑人保留：不是重新绑定
    assert second.bound_at == first.bound_at
    assert second.note == ""
    assert len(_rows(runtime)) == 1


def test_rebinding_another_project_updates_in_place(dbs):
    """换绑另一个项目 ⇒ 原地更新（一群一项目），仍是一行。"""
    runtime, _, _ = dbs
    PB.bind("oc_group_1", "prj-a", bound_by="human:ou_alice")

    changed = PB.bind("oc_group_1", "prj-b", bound_by="human:ou_bob", note="换到B")

    assert changed.status == PB.STATUS_REBOUND
    rows = _rows(runtime)
    assert len(rows) == 1
    assert rows[0][0] == "oc_group_1"
    assert rows[0][1] == "prj-b"
    assert rows[0][2] == "human:ou_bob"
    assert rows[0][4] == "换到B"
    assert PB.resolve("oc_group_1") == "prj-b"


# ── 4. 必须可追溯（不允许匿名）────────────────────────────────────────

@pytest.mark.parametrize(
    "kwargs",
    [
        {"chat_id": "", "project_id": "prj-a", "bound_by": "human:ou_alice"},
        {"chat_id": "oc_group_1", "project_id": "", "bound_by": "human:ou_alice"},
        {"chat_id": "oc_group_1", "project_id": "prj-a", "bound_by": ""},
        {"chat_id": "oc_group_1", "project_id": "prj-a", "bound_by": "   "},
    ],
)
def test_bind_rejects_missing_or_anonymous_identity(dbs, kwargs):
    with pytest.raises(ValueError):
        PB.bind(**kwargs)
    assert PB.resolve(kwargs["chat_id"]) is None


def test_bind_rejects_project_id_equal_to_chat_id(dbs):
    """参数填错（把群 id 塞进 project_id）⇒ 明确拒绝，不写一行。"""
    with pytest.raises(ValueError):
        PB.bind("oc_group_1", "oc_group_1", bound_by="human:ou_alice")


# ── 5. 审计 ──────────────────────────────────────────────────────────

def test_binding_writes_audit_trail(dbs):
    """真实变更写一条 ``decision_audit``；幂等重复绑定不产生噪音。"""
    _, audit, _ = dbs
    PB.bind("oc_group_1", "prj-a", bound_by="human:ou_alice", note="把本群绑到A")
    PB.bind("oc_group_1", "prj-a", bound_by="human:ou_alice")  # no-op
    PB.bind("oc_group_1", "prj-b", bound_by="human:ou_bob")
    PB.unbind("oc_group_1")

    rows = _audit_rows(audit)
    assert [r["decision_type"] for r in rows] == ["project_binding"] * 3
    summaries = [r["summary"] for r in rows]
    assert "outcome=bound" in summaries[0] and "prj-a" in summaries[0]
    assert "by=human:ou_alice" in summaries[0]
    assert "outcome=rebound" in summaries[1] and "prj-b" in summaries[1]
    assert "outcome=unbound" in summaries[2] and "prj-b" in summaries[2]
    assert all(r["created_at"] for r in rows)


# ── 工具层：权限 / 参数 / 缺上下文 ────────────────────────────────────

async def _call(**payload) -> dict:
    import json

    raw = await admin.bind_project_handler(**payload)
    return json.loads(raw)


@pytest.fixture()
def projects(dbs):
    _, _, flow = dbs
    _make_project(flow, "prj-a", "项目A", created_by="human:ou_owner")
    _make_project(flow, "prj-b", "项目B", created_by="human:ou_other")
    return flow


async def test_tool_denies_without_caller_identity(dbs, projects):
    """没有网关注入的身份 ⇒ 拒绝（即使白名单是 ``*``：仍然不匿名绑定）。"""
    admin.set_project_admin_context(chat_id="oc_group_1")
    admin.set_project_admin_allowlist({"*"})

    out = await _call(action="bind", project_id="prj-a")

    assert out["status"] == "denied"
    assert out["error"] == "unauthenticated"
    assert PB.resolve("oc_group_1") is None


async def test_tool_owner_can_bind(dbs, projects):
    runtime, _, _ = dbs
    admin.set_project_admin_context(
        chat_id="oc_group_1", open_id="ou_owner", user_id="uid-owner", agent_profile="sheep"
    )

    out = await _call(action="bind", project_id="项目A", note="把本群绑到A")

    assert out["status"] == "ok"
    assert out["result"] == PB.STATUS_BOUND
    assert out["project_id"] == "prj-a"
    assert out["bound_by"] == "human:ou_owner"
    assert _rows(runtime)[0][1] == "prj-a"


async def test_tool_denies_non_owner_not_in_allowlist(dbs, projects):
    admin.set_project_admin_context(chat_id="oc_group_1", open_id="ou_stranger")
    admin.set_project_admin_allowlist({"ou_admin"})

    out = await _call(action="bind", project_id="prj-a")

    assert out["status"] == "denied"
    assert out["error"] == "forbidden"
    assert PB.resolve("oc_group_1") is None


async def test_tool_allowlist_grants_non_owner(dbs, projects):
    admin.set_project_admin_context(chat_id="oc_group_1", open_id="ou_admin")
    admin.set_project_admin_allowlist({"ou_admin"})

    out = await _call(action="bind", project_id="prj-b")

    assert out["status"] == "ok"
    assert PB.resolve("oc_group_1") == "prj-b"


async def test_tool_denial_is_audited(dbs, projects):
    _, audit, _ = dbs
    admin.set_project_admin_context(chat_id="oc_group_1", open_id="ou_stranger")

    await _call(action="bind", project_id="prj-a")

    rows = _audit_rows(audit)
    assert len(rows) == 1
    assert "outcome=denied" in rows[0]["summary"]
    assert "by=human:ou_stranger" in rows[0]["summary"]


async def test_tool_rejects_unknown_project(dbs, projects):
    admin.set_project_admin_context(chat_id="oc_group_1", open_id="ou_owner")

    out = await _call(action="bind", project_id="不存在的项目")

    assert out["status"] == "rejected"
    assert out["error"] == "project_not_found"
    assert PB.resolve("oc_group_1") is None


async def test_tool_bind_requires_chat_id(dbs, projects):
    """没有 chat_id 也没有群上下文 ⇒ 拒绝（不猜「哪个群」）。"""
    admin.set_project_admin_context(open_id="ou_owner")

    out = await _call(action="bind", project_id="prj-a")

    assert out["status"] == "rejected"
    assert out["error"] == "missing_chat_id"


async def test_tool_rejects_unknown_action(dbs, projects):
    admin.set_project_admin_context(chat_id="oc_group_1", open_id="ou_owner")

    out = await _call(action="delete", project_id="prj-a")

    assert out["status"] == "rejected"
    assert out["error"] == "unknown_action"


async def test_tool_unbind_by_owner_and_not_bound_is_ok(dbs, projects):
    admin.set_project_admin_context(chat_id="oc_group_1", open_id="ou_owner")

    first = await _call(action="unbind")
    assert first["status"] == "ok" and first["result"] == "not_bound"

    await _call(action="bind", project_id="prj-a")
    second = await _call(action="unbind")
    assert second["status"] == "ok" and second["result"] == "unbound"
    assert PB.resolve("oc_group_1") is None


async def test_tool_unbind_denied_for_non_owner(dbs, projects):
    admin.set_project_admin_context(chat_id="oc_group_1", open_id="ou_owner")
    await _call(action="bind", project_id="prj-a")

    admin.set_project_admin_context(chat_id="oc_group_1", open_id="ou_stranger")
    out = await _call(action="unbind")

    assert out["status"] == "denied"
    assert PB.resolve("oc_group_1") == "prj-a"


async def test_tool_unbind_refuses_mismatched_project(dbs, projects):
    admin.set_project_admin_context(chat_id="oc_group_1", open_id="ou_owner")
    await _call(action="bind", project_id="prj-a")

    out = await _call(action="unbind", project_id="prj-b")

    assert out["status"] == "rejected"
    assert out["error"] == "project_mismatch"
    assert PB.resolve("oc_group_1") == "prj-a"


# ── 结构：迁移文件 ↔ 运行时自愈 DDL ──────────────────────────────────

def test_migration_is_replayable_and_matches_runtime_ddl(tmp_path):
    """029 在空 runtime.db 上可重放（两次幂等），且 DDL 与自愈 DDL 逐字一致。"""
    assert MIGRATION_PATH.is_file()
    migration = Migration(
        version=29,
        name="project_groups",
        path=str(MIGRATION_PATH),
        description="029_project_groups",
    )
    runner = MigrationRunner(str(tmp_path / "runtime.db"), str(MIGRATION_PATH.parent))
    runner.ensure_schema_version_table()
    runner.apply(migration)
    runner.apply(migration)  # 幂等：CREATE TABLE/INDEX IF NOT EXISTS + 账本 replace

    conn = sqlite3.connect(str(tmp_path / "runtime.db"))
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(project_groups)")]
        applied = conn.execute("SELECT version FROM schema_version").fetchall()
    finally:
        conn.close()

    assert cols == ["chat_id", "project_id", "bound_by", "bound_at", "note"]
    assert [v[0] for v in applied] == [29]
    assert _norm_sql(MIGRATION_PATH.read_text(encoding="utf-8")) == _norm_sql(
        PB.SCHEMA_SQL
    )


def test_runtime_selfheal_creates_same_shape(dbs):
    """写入路径自愈出来的表与迁移文件结构一致（PRAGMA 级比对）。"""
    runtime, _, _ = dbs
    PB.bind("oc_group_1", "prj-a", bound_by="human:ou_alice")

    conn = sqlite3.connect(str(runtime))
    try:
        info = [
            (r[1], r[2], r[3], r[4], r[5])
            for r in conn.execute("PRAGMA table_info(project_groups)")
        ]
    finally:
        conn.close()

    assert info == [
        ("chat_id", "TEXT", 0, None, 1),
        ("project_id", "TEXT", 1, None, 0),
        ("bound_by", "TEXT", 1, None, 0),
        ("bound_at", "TEXT", 1, "datetime('now','localtime')", 0),
        ("note", "TEXT", 1, "''", 0),
    ]
