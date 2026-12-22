"""0.5.0 · #317 4A —— ``GET /v1/projects/{projectId}/events`` 项目级事件流读面。

真源：``docs/contracts/api-v1.yaml``（path + EventPage/Event）+ ``docs/design/api-and-state-integrity.md`` §10.1。

本文件只做定向覆盖（不跑全量）：

1. 跨 Issue 顺序 / 游标：``id > after`` 升序、``next_after`` = 本页末条 id、空结果回 ``after``；
2. 项目隔离：别的项目事件不出现；同一 id 游标跨项目照常工作；
3. ``types``：精确值 / ``issue.*`` / ``task.?`` / ``*`` / 逗号多模式 / 空 / 未知，且
   ``%`` / ``_`` / 反斜杠按字面转义；过滤在 SQL 里完成，分页不丢事件；
4. 参数校验：``after`` 非整数 / 负数 400，未知 / 重复参数 400，``limit`` 默认 100、上限 200；
5. 权限：项目成员可读；非成员 / 项目不存在同 404（与既有项目读同口径）；
6. 旧库缺 ``domain_events`` 表降级 200 + 空 items；只读（零写表、不调 ``_expire_claims``）；
7. 索引：实际 SQL 的 ``EXPLAIN QUERY PLAN`` 走既有 ``idx_de_project``；
8. 契约一致性与现有 story / member events 不回归。
"""

from __future__ import annotations

import sqlite3
from typing import Any
from urllib.parse import quote

import _flow_foundation_db as fx  # noqa: F401  (与其它 API 测试同一引导)
import pytest
import yaml
from _api_world import World

from shepherd.api import app as app_module
from shepherd.flow import events

PRJ = "prj-1"
PRJ2 = "prj-2"
OWNER = "human-owner"
DEV = "human-dev"
OUTSIDER = "human-outsider"


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        w.add_project(PRJ, name="events-test", project_key="EVTS")
        w.add_project(PRJ2, name="other-test", project_key="OTHR")
        for pid in (PRJ, PRJ2):
            w.add_member(OWNER, "owner", project_id=pid)
        w.add_member(DEV, "developer", project_id=PRJ)
        for uid in (OWNER, DEV, OUTSIDER):
            w.mint(uid, kind="human", label=uid)
        yield w
    finally:
        w.close()


def _token(world: World, uid: str) -> str:
    return world.mint(uid, kind="human", label=uid)


def _q(**params: str) -> str:
    return "?" + "&".join(f"{key}={quote(str(value), safe='')}" for key, value in params.items())


def _get(
    world: World,
    token: str,
    *,
    project_id: str = PRJ,
    query: str = "",
):
    return world.get(f"/v1/projects/{project_id}/events{query}", token=token)


def _ev(
    world: World,
    action: str,
    *,
    project_id: str = PRJ,
    resource_type: str = "issue",
    resource_id: str = "issue-1",
) -> int:
    return world.add_event(
        action,
        resource_type=resource_type,
        resource_id=resource_id,
        project_id=project_id,
    )


def _actions(payload: dict[str, Any]) -> list[str]:
    return [item["action"] for item in payload["items"]]


# ── 1. 跨 Issue 顺序 / 游标 ──────────────────────────────────────────────


def test_cross_issue_pagination_is_ordered_without_gaps_or_duplicates(world: World):
    token = _token(world, OWNER)
    world.add_story("issue-1", PRJ)
    world.add_story("issue-2", PRJ)
    expected = [
        _ev(world, "project.created", resource_type="project", resource_id=PRJ),
        _ev(world, "member.granted", resource_type="project", resource_id=PRJ),
        _ev(world, "issue.created", resource_id="issue-1"),
        _ev(world, "task.claimed", resource_type="task", resource_id="task-1"),
        _ev(world, "issue.updated", resource_id="issue-2"),
        _ev(world, "run.started", resource_type="run", resource_id="run-1"),
    ]
    # 别的项目事件插在中间：既不该出现，也不能打乱本项目的游标
    other_id = _ev(world, "issue.created", project_id=PRJ2, resource_id="issue-9")
    expected.append(_ev(world, "run.stopped", resource_type="run", resource_id="run-1"))

    seen: list[int] = []
    after = 0
    pages = 0
    while True:
        response = _get(world, token, query=_q(after=str(after), limit="2"))
        assert response.status == 200, response.payload
        items = response.payload["items"]
        pages += 1
        assert [int(item["id"]) for item in items] == sorted(int(item["id"]) for item in items)
        assert other_id not in {int(item["id"]) for item in items}
        seen.extend(int(item["id"]) for item in items)
        if items:
            assert response.payload["next_after"] == int(items[-1]["id"])
            after = response.payload["next_after"]
        else:
            assert response.payload["next_after"] == after
            break
    assert pages >= 4
    assert seen == expected
    assert len(seen) == len(set(seen))
    assert other_id not in seen

    # 事件形状与 story events 同形（Event 字段，不多不少）
    first = _get(world, token, query=_q(limit="1")).payload["items"][0]
    assert set(first) == {
        "id",
        "occurred_at_ms",
        "actor_uid",
        "actor_agent",
        "on_behalf",
        "action",
        "resource_type",
        "resource_id",
        "project_id",
        "before_rev",
        "after_rev",
        "fence",
        "request_id",
        "idempotency_key",
        "payload",
    }

    # 已到末尾：空结果回 after（不前进）
    tail = _get(world, token, query=_q(after=str(expected[-1])))
    assert tail.status == 200
    assert tail.payload == {"items": [], "next_after": expected[-1]}


def test_project_isolation_and_global_id_cursor(world: World):
    token = _token(world, OWNER)  # 两个项目都是成员
    a1 = _ev(world, "issue.created", resource_id="issue-1")
    a2 = _ev(world, "issue.updated", resource_id="issue-1")
    b1 = _ev(world, "issue.created", project_id=PRJ2, resource_id="issue-9")
    a3 = _ev(world, "task.claimed", resource_type="task", resource_id="task-1")

    mine = _get(world, token)
    assert [int(item["id"]) for item in mine.payload["items"]] == [a1, a2, a3]

    theirs = _get(world, token, project_id=PRJ2)
    assert [int(item["id"]) for item in theirs.payload["items"]] == [b1]

    # 同一个 id 游标跨项目照常工作：它只是「全局事件 id 水位」，不是项目绑定游标
    after_other = _get(world, token, query=_q(after=str(b1)))
    assert [int(item["id"]) for item in after_other.payload["items"]] == [a3]
    after_mine = _get(world, token, project_id=PRJ2, query=_q(after=str(a1)))
    assert [int(item["id"]) for item in after_mine.payload["items"]] == [b1]

    # 只是 PRJ 成员的 DEV 看 PRJ2 ⇒ 404（非成员与不存在同口径）
    dev_tok = _token(world, DEV)
    denied = _get(world, dev_tok, project_id=PRJ2)
    assert denied.status == 404
    assert _get(world, dev_tok, project_id=PRJ).status == 200


# ── 2. types：精确 / glob / 多模式 / 空 / 未知 / 转义 ─────────────────────


def _seed_actions(world: World) -> None:
    for action in (
        "issue.created",
        "issue.updated",
        "issue.commented",
        "task.a",
        "task.ab",
        "task.claim",
        "run.started",
        "member.granted",
    ):
        _ev(world, action)


def test_types_exact_glob_and_multiple_patterns(world: World):
    token = _token(world, DEV)
    _seed_actions(world)
    total = len(_get(world, token).payload["items"])
    assert total == 8

    assert _actions(_get(world, token, query=_q(types="issue.created")).payload) == [
        "issue.created"
    ]
    assert _actions(_get(world, token, query=_q(types="issue.*")).payload) == [
        "issue.created",
        "issue.updated",
        "issue.commented",
    ]
    # ? 只吃单字符：task.? 命中 task.a，不命中 task.ab / task.claim
    assert _actions(_get(world, token, query=_q(types="task.?")).payload) == ["task.a"]
    assert _actions(_get(world, token, query=_q(types="*")).payload) == [
        "issue.created",
        "issue.updated",
        "issue.commented",
        "task.a",
        "task.ab",
        "task.claim",
        "run.started",
        "member.granted",
    ]
    assert _actions(
        _get(world, token, query=_q(types="issue.*,task.claim")).payload
    ) == ["issue.created", "issue.updated", "issue.commented", "task.claim"]
    assert _actions(_get(world, token, query=_q(types="task.a*")).payload) == [
        "task.a",
        "task.ab",
    ]

    # 空 / 空项：等同不过滤（去掉空项）
    for raw in ("", ",", ",, ,", " , "):
        response = _get(world, token, query=_q(types=raw))
        assert response.status == 200, response.payload
        assert len(response.payload["items"]) == total, raw
    # 只有空项的列表 + 一个真模式 ⇒ 只按真模式过滤
    comma = _get(world, token, query=_q(types=", issue.created ,"))
    assert _actions(comma.payload) == ["issue.created"]

    # 未知模式：空 items，next_after 回 after（不改成别的游标）
    unknown = _get(world, token, query=_q(types="does.not.exist", after="3"))
    assert unknown.status == 200
    assert unknown.payload == {"items": [], "next_after": 3}


def test_types_escapes_literal_percent_underscore_and_backslash(world: World):
    token = _token(world, DEV)
    for action in (
        "task.a_b",
        "task.axb",
        "task.100%",
        "task.100abc",
        "task.back\\slash",
        "task.backXslash",
        "issue.x",
    ):
        _ev(world, action)

    # `_` 按字面匹配（不转义会变成单字符通配，命中 task.axb）
    assert _actions(_get(world, token, query=_q(types="task.a_b")).payload) == [
        "task.a_b"
    ]
    # `%` 按字面匹配（不转义会匹配 task.100abc）
    assert _actions(_get(world, token, query=_q(types="task.100%")).payload) == [
        "task.100%"
    ]
    # 反斜杠同样是字面（ESCAPE '\' 的转义符不能吃掉它）
    assert _actions(_get(world, token, query=_q(types="task.back\\slash")).payload) == [
        "task.back\\slash"
    ]
    # 单独的 `%` 不是「全部」：它只匹配字面 action == "%"
    assert _get(world, token, query=_q(types="%")).payload["items"] == []
    # `issue._` 也只是字面下划线：不命中 issue.x
    assert _get(world, token, query=_q(types="issue._")).payload["items"] == []


def test_types_filter_keeps_full_pages_and_loses_nothing(world: World):
    token = _token(world, DEV)
    matching: list[int] = []
    for i in range(9):
        if i % 2 == 1:
            matching.append(_ev(world, "task.claimed", resource_type="task", resource_id=f"task-{i}"))
        else:
            _ev(world, "issue.updated", resource_id=f"issue-{i}")

    seen: list[int] = []
    after = 0
    page_sizes: list[int] = []
    while True:
        response = _get(
            world,
            token,
            query=_q(after=str(after), limit="2", types="task.claimed"),
        )
        assert response.status == 200, response.payload
        items = response.payload["items"]
        page_sizes.append(len(items))
        assert all(item["action"] == "task.claimed" for item in items)
        seen.extend(int(item["id"]) for item in items)
        if not items:
            assert response.payload["next_after"] == after
            break
        after = int(response.payload["next_after"])
    # 过滤在 SQL 里（不是先取 limit 再到 Python 过滤，否则第一页只剩 1 条）
    assert page_sizes[:2] == [2, 2]
    assert seen == matching
    assert len(seen) == len(set(seen))


# ── 3. 参数校验 / limit 默认与上限 ─────────────────────────────────────


def test_after_validation_and_unknown_or_repeated_params(world: World):
    token = _token(world, DEV)
    _seed_actions(world)

    bad_int = _get(world, token, query=_q(after="abc"))
    assert bad_int.status == 400
    assert bad_int.payload["code"] == "invalid_argument"
    assert bad_int.payload["details"]["reason"] == "after_must_be_integer"

    bad_float = _get(world, token, query=_q(after="1.5"))
    assert bad_float.status == 400
    assert bad_float.payload["details"]["reason"] == "after_must_be_integer"

    negative = _get(world, token, query=_q(after="-1"))
    assert negative.status == 400
    assert negative.payload["code"] == "invalid_argument"
    assert negative.payload["details"]["reason"] == "after_must_be_non_negative"

    unknown = _get(world, token, query="?offset=1")
    assert unknown.status == 400

    unknown_name = _get(world, token, query="?uid=human-owner")
    assert unknown_name.status == 400
    assert unknown_name.payload["code"] == "invalid_argument"

    repeated = world.get(
        f"/v1/projects/{PRJ}/events?after=1&after=2", token=token
    )
    assert repeated.status == 400
    assert repeated.payload["details"]["reason"] == "repeated_parameter"


def _bulk_seed(world: World, count: int) -> None:
    conn = world.writer()
    try:
        conn.executemany(
            "INSERT INTO domain_events (occurred_at_ms, actor_uid, action, resource_type,"
            " resource_id, project_id, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1_700_000_000_000, "actor", "task.claimed", "task", f"task-{i}", PRJ, "{}")
                for i in range(count)
            ],
        )
        conn.commit()
    finally:
        conn.close()


def test_limit_defaults_to_100_and_caps_at_200(world: World):
    token = _token(world, DEV)
    _bulk_seed(world, 205)

    default_page = _get(world, token)
    assert default_page.status == 200
    assert len(default_page.payload["items"]) == 100

    explicit = _get(world, token, query=_q(limit="200"))
    assert len(explicit.payload["items"]) == 200

    over = _get(world, token, query=_q(limit="5000"))
    assert over.status == 200
    assert len(over.payload["items"]) == 200

    zero = _get(world, token, query=_q(limit="0"))
    assert zero.status == 200
    assert len(zero.payload["items"]) == 1

    garbage = _get(world, token, query=_q(limit="lots"))
    assert garbage.status == 200
    assert len(garbage.payload["items"]) == 100


# ── 4. 权限 / 可见性 ───────────────────────────────────────────────────


def test_member_reads_and_non_member_or_missing_project_are_the_same_404(world: World):
    token_dev = _token(world, DEV)
    token_out = _token(world, OUTSIDER)
    _seed_actions(world)

    assert _get(world, token_dev).status == 200
    assert _get(world, _token(world, OWNER)).status == 200

    hidden = _get(world, token_out)
    missing = _get(world, token_out, project_id="prj-missing")
    assert hidden.status == 404
    assert missing.status == 404
    assert hidden.payload["code"] == missing.payload["code"]
    assert hidden.payload.get("details") == missing.payload.get("details")

    # 与既有项目读同口径（同一状态码、同一错误码）
    baseline = world.get(f"/v1/projects/{PRJ}/issues", token=token_out)
    assert baseline.status == hidden.status == 404
    assert baseline.payload["code"] == hidden.payload["code"]


# ── 5. 旧库缺表降级 / 只读 ───────────────────────────────────────────────


def test_missing_domain_events_table_degrades_to_empty_page(world: World):
    token = _token(world, DEV)
    _seed_actions(world)
    conn = world.writer()
    try:
        conn.execute("DROP TABLE domain_events")
        conn.commit()
    finally:
        conn.close()

    response = _get(world, token, query=_q(after="7"))
    assert response.status == 200, response.payload
    assert response.payload == {"items": [], "next_after": 7}


def _table_counts(world: World) -> dict[str, int]:
    conn = sqlite3.connect(world.db_path)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        return {
            name: int(conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0])
            for name in tables
        }
    finally:
        conn.close()


def test_read_is_readonly_and_never_calls_expire_claims(world: World, monkeypatch):
    token = _token(world, DEV)
    _seed_actions(world)

    import shepherd.flow.commands as flow_commands

    def _boom(*args: Any, **kwargs: Any):
        raise AssertionError("read path must not call _expire_claims")

    monkeypatch.setattr(flow_commands, "_expire_claims", _boom)

    before = _table_counts(world)
    first = _get(world, token)
    filtered = _get(world, token, query=_q(types="issue.*", limit="3"))
    after = _table_counts(world)

    assert first.status == 200 and filtered.status == 200
    assert before == after


# ── 6. 索引：实际 SQL 走 idx_de_project ──────────────────────────────────


class _RecordingConn:
    """包住真连接：记录 ``execute(sql, params)`` 的**原文与绑定参数**（不展开）。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, sql: str, *args: Any):
        params = tuple(args[0]) if len(args) == 1 and isinstance(args[0], (tuple, list)) else tuple(args)
        self.calls.append((sql, params))
        return self._conn.execute(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def test_query_plan_uses_idx_de_project(world: World):
    _ev(world, "issue.created", resource_id="issue-1")
    _ev(world, "task.claimed", resource_type="task", resource_id="task-1")

    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    recorder = _RecordingConn(conn)
    try:
        found = events.list_for_project(
            PRJ, after_id=0, action_patterns=["issue.*"], limit=5, conn=recorder
        )
    finally:
        conn.close()

    assert [event.action for event in found] == ["issue.created"]
    calls = [(sql, params) for sql, params in recorder.calls if "FROM domain_events" in sql]
    assert len(calls) == 1, recorder.calls
    sql, params = calls[0]
    # 用户模式只作为绑定参数传入（绝不拼进 SQL 文本）
    assert "issue.%" not in sql
    assert "action LIKE ? ESCAPE '\\'" in sql
    assert params == (PRJ, 0, "issue.%", 5)

    plan_conn = sqlite3.connect(world.db_path)
    try:
        rows = plan_conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    finally:
        plan_conn.close()
    detail = " | ".join(str(row[-1]) for row in rows)
    assert "idx_de_project" in detail, detail


# ── 7. 契约一致性 + 现有事件流不回归 ────────────────────────────────────


def test_contract_declares_project_events_operation_and_reuses_event_schema():
    op = "GET /v1/projects/{projectId}/events"
    assert op in app_module.contract_operations()
    assert op in app_module.served_operations()
    assert op in app_module.routed_operations()

    document = yaml.safe_load(app_module.contract_path().read_text(encoding="utf-8"))
    operation = document["paths"]["/v1/projects/{projectId}/events"]["get"]
    params = operation["parameters"]
    assert params[0] == {
        "name": "projectId",
        "in": "path",
        "required": True,
        "schema": {"type": "string"},
    }
    refs = [entry.get("$ref") for entry in params[1:]]
    assert refs == [
        "#/components/parameters/After",
        "#/components/parameters/EventLimit",
        "#/components/parameters/EventTypes",
    ]
    components = document["components"]
    assert components["parameters"]["EventTypes"]["name"] == "types"
    event_limit = components["parameters"]["EventLimit"]
    assert event_limit["name"] == "limit"
    assert event_limit["schema"]["default"] == 100
    assert event_limit["schema"]["maximum"] == 200

    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/EventPage"
    }
    assert set(operation["responses"]) >= {"200", "400", "404"}
    # 响应复用现有 Event / EventPage（不新增字段）
    assert set(components["schemas"]["EventPage"]["properties"]) == {
        "items",
        "next_after",
    }
    assert set(components["schemas"]["Event"]["properties"]) == {
        "id",
        "occurred_at_ms",
        "action",
        "actor_uid",
        "actor_agent",
        "resource_type",
        "resource_id",
        "fence",
        "payload",
    }


def test_openapi_publishes_the_project_events_path(world: World):
    token = _token(world, DEV)
    response = world.get("/openapi.json", token=token)
    assert response.status == 200
    assert "/v1/projects/{projectId}/events" in response.payload["paths"]


def test_existing_story_and_member_event_streams_are_unchanged(world: World):
    token = _token(world, OWNER)
    world.add_story("issue-1", PRJ)
    world.add_phase("phase-1", "issue-1")
    world.add_task("task-1", phase_id="phase-1", story_id="issue-1")

    member_id = _ev(world, "member.granted", resource_type="project", resource_id=PRJ)
    issue_id = _ev(world, "issue.created", resource_id="issue-1")
    task_id = _ev(world, "task.claimed", resource_type="task", resource_id="task-1")

    member_events = world.get(f"/v1/projects/{PRJ}/members/events", token=token)
    assert member_events.status == 200
    assert [int(item["id"]) for item in member_events.payload["items"]] == [member_id]

    story_events = world.get("/v1/issues/issue-1/events", token=token)
    assert story_events.status == 200
    assert [int(item["id"]) for item in story_events.payload["items"]] == [
        issue_id,
        task_id,
    ]
    assert story_events.payload["next_after"] == task_id

    project_events = _get(world, token)
    assert project_events.status == 200
    assert [int(item["id"]) for item in project_events.payload["items"]] == [
        member_id,
        issue_id,
        task_id,
    ]
    assert project_events.payload["next_after"] == task_id
