"""036 · 绑定主次模型 —— **行为层**（阶段 2/5）。

设计依据
--------
- ``docs/design/flow-binding-roles.md`` §3.3 / §6（阶段 2 交接清单）
- ``docs/design/lifecycle-and-execution-flow.md`` §3.3「绑定：唯一主 Flow + 子 Flow」
- ``docs/ADR.md``「Issue 必须有唯一主 Flow，Sub Flow 按作用域补充」

覆盖（阶段 2 逐条）
------------------
1. 绑定命令：``primary`` 只能 ``scope_kind=issue``、``sub`` 只能 ``phase|task``；
   同一 Issue 第二条 active 主 Flow ⇒ ``primary_flow_conflict``；同作用域第二条
   active 子 Flow ⇒ ``sub_flow_conflict``。
2. ``supersede_flow_binding``：写 ``state='superseded'`` + ``superseded_at_ms``，
   ``flow_version`` / ``flow_digest`` 不动；停用后再写回 ``flow_binding_superseded``。
3. ``create_issue`` 传 ``flow``：**同一事务**原子写恰好一条 ``primary`` 绑定 +
   保留 ``issues.flow`` 投影；失败整笔回滚（不留「有 flow 没主绑定」）。
4. 读模型：``GET /v1/issues/{id}`` 带 ``flow_bindings``（角色/作用域/状态/来源）+
   ``primary_flow`` 投影；列表同样有 ``primary_flow``；``GET .../flow`` 只认
   active 主 Flow（sub / superseded 行顶不掉它）；未分类行（``binding_role=''``）
   一律不算主 Flow。
5. 启动守卫：裸 Issue（108 条 unbound 同形）不得进入 ``assigned`` / ``in_progress``
   ⇒ ``primary_flow_required``；legacy（31 条已分类为 primary/active）照常放行。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest
from _api_world import World

from shepherd.flow import db as flow_db
from shepherd.flow.db import FlowBindingError
from shepherd.tools import story_flow as story_flow_tool

PRJ = "prj-1"


# ── 夹具 ────────────────────────────────────────────────────────────────


@pytest.fixture()
def flow_env(tmp_path, monkeypatch):
    """隔离的临时 flow.db（``flow_db`` 模块级 DB_PATH 指过去）。"""
    path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()
    return path


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """真 schema + 真凭据 + 真 app（``World`` 自带，不手抄 DDL）。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    w.add_project(PRJ)
    w.add_member("uid-r", "developer", project_id=PRJ)
    w.add_account("uid-r", owner_uid="owner-r")
    try:
        yield w
    finally:
        w.close()


def _token(world: World) -> str:
    return world.mint("uid-r", label="reporter")


def _call(world, method, target, *, token=None, body=None):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode()
    if body is not None:
        headers["Content-Type"] = "application/json"
    return world.app.handle(method, target, headers, payload)


def _add_issue(path: str, issue_id: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO issues (id, title) VALUES (?, ?)", (issue_id, issue_id))
    conn.commit()
    conn.close()


def _conn(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _run(coro):
    return asyncio.run(coro)


def _primary_row(issue_id: str) -> list[dict]:
    return [
        row
        for row in flow_db.list_flow_bindings(issue_id)
        if row["binding_role"] == "primary" and row["state"] == "active"
    ]


# ══════════════════════════════════════════════════════════════════════
# ① 绑定命令：角色 / 作用域 / 唯一性
# ══════════════════════════════════════════════════════════════════════


def test_primary_with_phase_scope_is_rejected(flow_env):
    _add_issue(flow_env, "story-scope-1")
    with pytest.raises(FlowBindingError) as exc:
        flow_db.record_flow_binding(
            "story-scope-1",
            "coding-flow",
            binding_role="primary",
            scope_kind="phase",
            scope_id="phase-1",
        )
    assert exc.value.code == flow_db.ERR_PRIMARY_FLOW_SCOPE_INVALID
    assert flow_db.list_flow_bindings("story-scope-1") == []


def test_sub_on_issue_scope_is_rejected(flow_env):
    _add_issue(flow_env, "story-scope-2")
    with pytest.raises(FlowBindingError) as exc:
        flow_db.record_flow_binding(
            "story-scope-2",
            "review-flow",
            binding_role="sub",
            scope_kind="issue",
            scope_id="story-scope-2",
        )
    assert exc.value.code == flow_db.ERR_SUB_FLOW_SCOPE_INVALID
    assert flow_db.list_flow_bindings("story-scope-2") == []


def test_sub_requires_scope_id(flow_env):
    _add_issue(flow_env, "story-scope-3")
    with pytest.raises(FlowBindingError) as exc:
        flow_db.record_flow_binding(
            "story-scope-3", "review-flow", binding_role="sub", scope_kind="phase"
        )
    assert exc.value.code == flow_db.ERR_SUB_FLOW_SCOPE_INVALID


def test_second_active_primary_is_rejected(flow_env):
    _add_issue(flow_env, "story-conflict-1")
    first = flow_db.record_flow_binding("story-conflict-1", "coding-flow")
    assert first["binding_role"] == "primary"
    assert first["scope_kind"] == "issue"
    assert first["scope_id"] == "story-conflict-1"
    assert first["state"] == "active"

    with pytest.raises(FlowBindingError) as exc:
        flow_db.record_flow_binding("story-conflict-1", "ops-flow")
    assert exc.value.code == flow_db.ERR_PRIMARY_FLOW_CONFLICT
    assert exc.value.detail["existing_binding_id"] == first["binding_id"]
    assert len(flow_db.list_flow_bindings("story-conflict-1")) == 1


def test_second_active_sub_on_same_phase_is_rejected(flow_env):
    _add_issue(flow_env, "story-conflict-2")
    flow_db.record_flow_binding(
        "story-conflict-2", "review-flow",
        binding_role="sub", scope_kind="phase", scope_id="phase-1",
    )
    with pytest.raises(FlowBindingError) as exc:
        flow_db.record_flow_binding(
            "story-conflict-2", "test-flow",
            binding_role="sub", scope_kind="phase", scope_id="phase-1",
        )
    assert exc.value.code == flow_db.ERR_SUB_FLOW_CONFLICT
    # 不同作用域（另一个 phase / task）互不影响
    other = flow_db.record_flow_binding(
        "story-conflict-2", "test-flow",
        binding_role="sub", scope_kind="task", scope_id="task-1",
    )
    assert other["scope_kind"] == "task"


def test_partial_unique_index_still_guards_direct_writes(flow_env):
    """绕过 DAO 直写第二条 active 主 Flow ⇒ 部分唯一索引兜住（不靠调用方自觉）。"""
    _add_issue(flow_env, "story-index-1")
    flow_db.record_flow_binding("story-index-1", "coding-flow")
    conn = _conn(flow_env)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO issue_flow_bindings"
                " (issue_id, flow, binding_role, scope_kind, scope_id, state)"
                " VALUES ('story-index-1', 'ops-flow', 'primary', 'issue',"
                "         'story-index-1', 'active')"
            )
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════
# ② supersede：显式停用，旧行不可再写
# ══════════════════════════════════════════════════════════════════════


def test_supersede_marks_state_and_keeps_snapshot(flow_env):
    _add_issue(flow_env, "story-sup-1")
    bound = flow_db.record_flow_binding("story-sup-1", "coding-flow")
    stopped = flow_db.supersede_flow_binding(bound["binding_id"], now_ms=1_800_000_000_000)

    assert stopped["state"] == "superseded"
    assert stopped["superseded_at_ms"] == 1_800_000_000_000
    # 绑定时刻的事实一个字都不动
    assert stopped["flow"] == bound["flow"]
    assert stopped["flow_version"] == bound["flow_version"]
    assert stopped["flow_digest"] == bound["flow_digest"]
    assert stopped["binding_role"] == "primary"
    # 停用后不再算主 Flow
    assert flow_db.get_primary_flow("story-sup-1") is None


def test_superseded_binding_cannot_be_written_again(flow_env):
    _add_issue(flow_env, "story-sup-2")
    bound = flow_db.record_flow_binding("story-sup-2", "coding-flow")
    flow_db.supersede_flow_binding(bound["binding_id"])

    with pytest.raises(FlowBindingError) as exc:
        flow_db.supersede_flow_binding(bound["binding_id"])
    assert exc.value.code == flow_db.ERR_FLOW_BINDING_SUPERSEDED


def test_supersede_by_story_and_flow_then_rebind(flow_env):
    _add_issue(flow_env, "story-sup-3")
    flow_db.record_flow_binding("story-sup-3", "coding-flow")
    flow_db.supersede_flow_binding(story_id="story-sup-3", flow="coding-flow")
    assert flow_db.get_primary_flow("story-sup-3") is None

    # 换主 = 新增一行（唯一索引放行：旧行已不是 active）
    fresh = flow_db.record_flow_binding("story-sup-3", "ops-flow")
    primary = flow_db.get_primary_flow("story-sup-3")
    assert primary is not None
    assert primary["binding_id"] == fresh["binding_id"]
    # 历史两行都在
    rows = flow_db.list_flow_bindings("story-sup-3")
    assert [row["state"] for row in rows] == ["superseded", "active"]


def test_supersede_unknown_binding_does_not_create_rows(flow_env):
    _add_issue(flow_env, "story-sup-4")
    with pytest.raises(KeyError):
        flow_db.supersede_flow_binding(story_id="story-sup-4", flow="nope")
    assert flow_db.list_flow_bindings("story-sup-4") == []


def test_unclassified_row_is_superseded_and_stays_superseded(flow_env):
    """1/5 的迁移不假设所有老行都已分类：未分类行读路径不算主 Flow，停用后也不复活。"""
    _add_issue(flow_env, "story-unclassified-1")
    conn = _conn(flow_env)
    conn.execute(
        "INSERT INTO issue_flow_bindings (issue_id, flow) VALUES (?, 'coding-flow')",
        ("story-unclassified-1",),
    )
    conn.commit()
    row_id = conn.execute(
        "SELECT id FROM issue_flow_bindings WHERE issue_id = 'story-unclassified-1'"
    ).fetchone()["id"]
    conn.close()

    # 未分类 ≠ 主 Flow（fail-closed）
    assert flow_db.get_primary_flow("story-unclassified-1") is None

    stopped = flow_db.supersede_flow_binding(row_id)
    assert stopped["state"] == "superseded"
    assert stopped["binding_role"] == "primary"  # 按迁移同一口径补分类
    assert stopped["scope_id"] == "story-unclassified-1"

    # 再跑一次迁移：不会把这条历史行回填成 active
    flow_db.migrate_flow_binding_roles(strict=True)
    fresh = flow_db.list_flow_bindings("story-unclassified-1")[0]
    assert fresh["state"] == "superseded"
    assert flow_db.get_primary_flow("story-unclassified-1") is None


# ══════════════════════════════════════════════════════════════════════
# ③ create_issue：同一事务原子写主绑定
# ══════════════════════════════════════════════════════════════════════


def test_create_issue_writes_exactly_one_primary_binding(world):
    token = _token(world)
    created = _call(
        world, "POST", f"/v1/projects/{PRJ}/issues",
        token=token, body={"title": "带流程的需求", "flow": "coding-flow"},
    )
    assert created.status == 201, created.payload
    issue_id = created.payload["issue_id"]
    assert created.payload["flow"] == "coding-flow"
    assert created.payload["primary_flow"]["flow"] == "coding-flow"

    conn = world.writer()
    try:
        rows = conn.execute(
            "SELECT flow, binding_role, scope_kind, scope_id, state, origin"
            " FROM issue_flow_bindings WHERE issue_id = ?",
            (issue_id,),
        ).fetchall()
        issue = conn.execute(
            "SELECT flow, flow_status FROM issues WHERE id = ?", (issue_id,)
        ).fetchone()
    finally:
        conn.close()

    assert len(rows) == 1
    assert dict(rows[0]) == {
        "flow": "coding-flow",
        "binding_role": "primary",
        "scope_kind": "issue",
        "scope_id": issue_id,
        "state": "active",
        "origin": "native",
    }
    # 兼容投影仍可读
    assert issue["flow"] == "coding-flow"
    assert issue["flow_status"] == "bound"


def test_create_bare_issue_has_no_primary_flow(world):
    token = _token(world)
    created = _call(
        world, "POST", f"/v1/projects/{PRJ}/issues",
        token=token, body={"title": "裸需求"},
    )
    assert created.status == 201, created.payload
    issue_id = created.payload["issue_id"]
    assert created.payload["status"] == "open"
    assert created.payload["primary_flow"] is None

    detail = _call(world, "GET", f"/v1/issues/{issue_id}", token=token)
    assert detail.status == 200
    assert detail.payload["primary_flow"] is None
    assert detail.payload["flow_bindings"] == []
    # 投影保持空（不伪造主 Flow）
    assert detail.payload["flow"] == ""


def test_create_issue_rolls_back_when_binding_fails(world, monkeypatch):
    """绑定写失败 ⇒ Issue 一行都不许留下（有 flow 字段没主绑定的半成品）。"""
    token = _token(world)

    def _boom(*_args, **_kwargs):
        raise FlowBindingError(
            flow_db.ERR_PRIMARY_FLOW_CONFLICT, "强制失败", issue_id="x"
        )

    monkeypatch.setattr(flow_db, "record_flow_binding", _boom)
    failed = _call(
        world, "POST", f"/v1/projects/{PRJ}/issues",
        token=token, body={"title": "半成品", "flow": "coding-flow", "phases": [{"title": "P1"}]},
    )
    assert failed.status == 409, failed.payload
    assert failed.payload["code"] == flow_db.ERR_PRIMARY_FLOW_CONFLICT

    conn = world.writer()
    try:
        issues = conn.execute(
            "SELECT COUNT(*) FROM issues WHERE title = '半成品'"
        ).fetchone()[0]
        bindings = conn.execute(
            "SELECT COUNT(*) FROM issue_flow_bindings WHERE flow = 'coding-flow'"
        ).fetchone()[0]
        phases = conn.execute(
            "SELECT COUNT(*) FROM flow_phases WHERE title = 'P1'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert (issues, bindings, phases) == (0, 0, 0)


# ══════════════════════════════════════════════════════════════════════
# ④ 读模型：flow_bindings / primary_flow / GET .../flow
# ══════════════════════════════════════════════════════════════════════


def test_issue_detail_projects_bindings_and_primary_flow(world):
    token = _token(world)
    world.add_story("story-read-1", PRJ, flow="coding-flow")
    world.add_flow_binding("story-read-1", "coding-flow", origin="legacy")

    detail = _call(world, "GET", "/v1/issues/story-read-1", token=token)
    assert detail.status == 200, detail.payload
    primary = detail.payload["primary_flow"]
    assert primary["flow"] == "coding-flow"
    assert primary["scope_kind"] == "issue"
    assert primary["origin"] == "legacy"

    bindings = detail.payload["flow_bindings"]
    assert len(bindings) == 1
    row = bindings[0]
    assert row["binding_role"] == "primary"
    assert row["scope_kind"] == "issue"
    assert row["scope_id"] == "story-read-1"
    assert row["state"] == "active"
    assert row["origin"] == "legacy"
    assert row["superseded_at_ms"] is None


def test_issue_detail_unclassified_row_is_not_primary(world):
    token = _token(world)
    world.add_story("story-read-2", PRJ)
    conn = world.writer()
    conn.execute(
        "INSERT INTO issue_flow_bindings (issue_id, flow) VALUES ('story-read-2', 'coding-flow')"
    )
    conn.commit()
    conn.close()

    detail = _call(world, "GET", "/v1/issues/story-read-2", token=token)
    assert detail.payload["primary_flow"] is None
    assert detail.payload["flow_bindings"][0]["binding_role"] == ""


def test_flow_endpoint_ignores_sub_and_superseded_rows(world):
    token = _token(world)
    world.add_story("story-read-3", PRJ, flow="coding-flow")
    world.add_flow_binding("story-read-3", "coding-flow")          # primary / active
    world.add_flow_binding("story-read-3", "old-flow", state="superseded")
    world.add_flow_binding(
        "story-read-3", "phase-review-flow",
        binding_role="sub", scope_kind="phase", scope_id="phase-1",
    )

    flow = _call(world, "GET", "/v1/stories/story-read-3/flow", token=token)
    assert flow.status == 200
    assert flow.payload["flow"] == "coding-flow"
    assert flow.payload["snapshot_source"] == "legacy"
    assert flow.payload["primary_flow"]["flow"] == "coding-flow"


def test_flow_endpoint_is_unbound_when_primary_superseded(world):
    token = _token(world)
    world.add_story("story-read-4", PRJ)
    world.add_flow_binding("story-read-4", "coding-flow", state="superseded")

    flow = _call(world, "GET", "/v1/stories/story-read-4/flow", token=token)
    assert flow.status == 200
    assert flow.payload["snapshot_source"] == "unbound"
    assert flow.payload["primary_flow"] is None


def test_issue_list_projects_primary_flow(world):
    token = _token(world)
    world.add_story("story-list-1", PRJ, flow="coding-flow")
    world.add_flow_binding("story-list-1", "coding-flow")
    world.add_story("story-list-2", PRJ)

    page = _call(world, "GET", f"/v1/projects/{PRJ}/issues", token=token)
    assert page.status == 200, page.payload
    by_id = {item["issue_id"]: item for item in page.payload["items"]}
    assert by_id["story-list-1"]["primary_flow"]["flow"] == "coding-flow"
    assert by_id["story-list-2"]["primary_flow"] is None


# ══════════════════════════════════════════════════════════════════════
# ⑤ 启动守卫：裸 Issue / unbound 不得开始
# ══════════════════════════════════════════════════════════════════════


def test_require_primary_flow_rejects_bare_issue(flow_env):
    _add_issue(flow_env, "story-guard-1")
    with pytest.raises(FlowBindingError) as exc:
        flow_db.require_primary_flow("story-guard-1", surface="test")
    assert exc.value.code == flow_db.ERR_PRIMARY_FLOW_REQUIRED
    assert exc.value.detail["surface"] == "test"


def test_update_story_status_blocks_in_progress_without_primary(flow_env):
    _add_issue(flow_env, "story-guard-2")
    with pytest.raises(FlowBindingError) as exc:
        flow_db.update_story_status("story-guard-2", "in_progress")
    assert exc.value.code == flow_db.ERR_PRIMARY_FLOW_REQUIRED
    assert flow_db.get_issue("story-guard-2").status == "open"


def test_update_story_status_allows_legacy_primary(flow_env):
    """31 条 legacy 绑定：已分类为 primary/active ⇒ 照常可开始。"""
    _add_issue(flow_env, "story-guard-3")
    flow_db.record_flow_binding(
        "story-guard-3", "coding-flow",
        origin=flow_db.FLOW_BINDING_ORIGIN_LEGACY,
    )
    flow_db.update_story_status("story-guard-3", "in_progress")
    assert flow_db.get_issue("story-guard-3").status == "in_progress"


def _story_with_done_phase(story_id: str, *, bound: bool) -> None:
    """一条 open Story + 两个 Phase（第一个 Phase 的任务已完成且有日志）。"""
    _add_issue(flow_db.DB_PATH, story_id)
    if bound:
        flow_db.record_flow_binding(story_id, "coding-flow")
    phase1 = flow_db.create_phase(story_id, "需求分析", 1)
    flow_db.create_phase(story_id, "开发", 2)
    task = flow_db.create_task(phase1.id, story_id, "写需求文档", 1)
    flow_db.write_progress_log(
        story_id=story_id, task_id=task.id, status="done", summary="done",
    )


def test_advance_rejects_bare_issue_primary_flow_required(flow_env, monkeypatch):
    monkeypatch.setattr(flow_db, "DB_PATH", flow_env)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_env)
    _story_with_done_phase("story-guard-4", bound=False)

    result = json.loads(_run(story_flow_tool.advance_handler("story-guard-4")))
    assert result["rejected"] is True
    assert result["error"] == flow_db.ERR_PRIMARY_FLOW_REQUIRED
    # 一行状态都没推进：Issue 仍 open（Phase 状态由 write_progress_log 自行推进）
    assert flow_db.get_issue("story-guard-4").status == "open"


def test_advance_passes_with_legacy_primary(flow_env, monkeypatch):
    monkeypatch.setattr(flow_db, "DB_PATH", flow_env)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_env)
    _story_with_done_phase("story-guard-5", bound=True)

    result = json.loads(_run(story_flow_tool.advance_handler("story-guard-5")))
    assert result.get("advanced") is True, result
    assert flow_db.get_issue("story-guard-5").status == "in_progress"
