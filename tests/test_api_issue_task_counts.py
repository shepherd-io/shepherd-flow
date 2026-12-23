"""0.5.2 · #384 —— 批量 Issue 任务计数聚合读面（消除列表页 N+1）。

真源：``docs/contracts/api-v1.yaml``（``GET /v1/projects/{projectId}/issue-task-counts``、
``IssueTaskCount`` / ``IssueTaskCountsPage``）+ ``docs/design/api-and-state-integrity.md`` §7.8
+ ``docs/ADR.md``（2026-12-23 · #384）。

本文件覆盖（定向，不跑全量）：

1. 单页多 Issue 一次调用一次返回（不再每行一次 detail GET）；
2. 状态计数与 done 语义：``task_done`` 复用 ``phase_graph.TASK_COMPLETE_STATES``
   （resolved / legacy_done / done），``task_cancelled`` = cancelled，``task_total``
   为全部状态计数，``task_by_status`` 只含实际出现的状态；
3. 可见但无任务 ⇒ ``task_total: 0`` 且 ``task_by_status: {}``；
4. 不存在 / 不可见（别的项目 / 非成员 / 角色不足）统一进 ``missing_ids``，不区分；
5. 缺 / 空 / 空项 / 超 200 / 重复或未知 query 参数 ⇒ 400；
6. 非成员 / 项目不存在 ⇒ 404 不泄露存在性，且与既有项目读同口径；
7. 顺序与去重：重复 id 去重并保留首次出现顺序，items / missing_ids 按该顺序；
8. N+1 检查：SQL 查询次数不随 issue 数增加，且可见性过滤与计数在同一条 SQL 里；
9. 只读：请求前后 flow.db 文件摘要不变。
"""

from __future__ import annotations

import hashlib
import inspect
import sqlite3
from typing import Any

import pytest
import yaml
from _api_world import World

from shepherd.api import app as app_module
from shepherd.api import reads
from shepherd.flow import phase_graph

PRJ = "prj-1"
PRJ2 = "prj-2"
PRJ_GHOST = "prj-ghost"
MAX = app_module.ISSUE_TASK_COUNTS_MAX


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _token(world: World, uid: str = "uid-a", *, role: str = "developer") -> str:
    token = world.mint(uid, label="box-a")
    world.add_member(uid, role, project_id=PRJ)
    return token


def _seed_issue(world: World, issue_id: str, project_id: str, statuses: tuple[str, ...] = ()) -> str:
    world.add_story(issue_id, project_id)
    phase_id = f"ph-{issue_id}"
    world.add_phase(phase_id, issue_id)
    for index, status in enumerate(statuses, start=1):
        world.add_task(
            f"t-{issue_id}-{index}",
            phase_id=phase_id,
            story_id=issue_id,
            sequence=index,
            status=status,
        )
    return issue_id


def _url(issue_ids: str, project_id: str = PRJ) -> str:
    return f"/v1/projects/{project_id}/issue-task-counts?issueIds={issue_ids}"


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ── 1. 单页多 Issue：一次调用一次返回 ─────────────────────────────────────


def test_one_call_returns_counts_for_a_whole_page(world: World) -> None:
    token = _token(world)
    _seed_issue(world, "iss-1", PRJ, ("open", "resolved"))
    _seed_issue(world, "iss-2", PRJ, ("open", "in_progress", "cancelled"))
    _seed_issue(world, "iss-3", PRJ)

    response = world.get(_url("iss-1,iss-2,iss-3"), token=token)

    assert response.status == 200, response.payload
    assert response.payload == {
        "items": [
            {
                "issue_id": "iss-1",
                "task_total": 2,
                "task_done": 1,
                "task_cancelled": 0,
                "task_by_status": {"open": 1, "resolved": 1},
            },
            {
                "issue_id": "iss-2",
                "task_total": 3,
                "task_done": 0,
                "task_cancelled": 1,
                "task_by_status": {"cancelled": 1, "in_progress": 1, "open": 1},
            },
            {
                "issue_id": "iss-3",
                "task_total": 0,
                "task_done": 0,
                "task_cancelled": 0,
                "task_by_status": {},
            },
        ],
        "missing_ids": [],
    }


# ── 2. done 语义复用 TASK_COMPLETE_STATES（不硬编码）─────────────────────


def test_done_counts_every_complete_state_and_nothing_else(world: World) -> None:
    token = _token(world)
    statuses = (*phase_graph.TASK_COMPLETE_STATES, "open", "in_progress", "cancelled")
    _seed_issue(world, "iss-all", PRJ, statuses)

    response = world.get(_url("iss-all"), token=token)
    assert response.status == 200, response.payload
    item = response.payload["items"][0]
    assert item["task_total"] == len(statuses)
    assert item["task_done"] == len(phase_graph.TASK_COMPLETE_STATES)
    assert item["task_cancelled"] == 1
    assert item["task_by_status"] == {
        status: statuses.count(status) for status in sorted(set(statuses))
    }
    # 只含实际出现的状态：没出现过的状态不会以 0 值混进来
    assert set(item["task_by_status"]) == set(statuses)


def test_done_semantics_read_the_shared_constant(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """判据不是「我们抄对了状态名」：把真源常量换掉，计数必须跟着变。"""
    token = _token(world)
    _seed_issue(world, "iss-1", PRJ, ("open", "in_progress", "resolved"))

    baseline = world.get(_url("iss-1"), token=token)
    assert baseline.payload["items"][0]["task_done"] == 1

    monkeypatch.setattr(phase_graph, "TASK_COMPLETE_STATES", ("in_progress",))
    shifted = world.get(_url("iss-1"), token=token)
    assert shifted.status == 200, shifted.payload
    assert shifted.payload["items"][0]["task_done"] == 1
    # 同一份数据、同一个实现：只换常量，done 的口径立即跟着换
    assert shifted.payload["items"][0]["task_by_status"] == {
        "in_progress": 1,
        "open": 1,
        "resolved": 1,
    }

    monkeypatch.setattr(phase_graph, "TASK_COMPLETE_STATES", ("open", "in_progress"))
    widened = world.get(_url("iss-1"), token=token)
    assert widened.payload["items"][0]["task_done"] == 2


def test_read_action_is_the_same_as_list_issues(world: World) -> None:
    """action 与 ``list_issues`` 同一个 read action（同一道授权门）。"""
    assert (
        inspect.signature(reads.issue_task_counts).parameters["action"].default
        == reads.ACTION_ISSUE_READ
    )
    assert (
        inspect.signature(reads.list_issues).parameters["action"].default
        == reads.ACTION_ISSUE_READ
    )
    world.add_project(PRJ)
    world.add_story("iss-1", PRJ)
    conn = world.writer()
    try:
        # 非成员：同一条 SQL 的 EXISTS(project_members) 直接拦掉（不靠 HTTP 层）
        assert reads.issue_task_counts(conn, PRJ, "not-a-member", ["iss-1"]) == {
            "items": [],
            "missing_ids": ["iss-1"],
        }
        # 角色不足（issue:delete 需要 owner，这里是 developer）同样拦在 SQL 里
        world.add_member("uid-dev", "developer", project_id=PRJ)
        assert reads.issue_task_counts(
            conn, PRJ, "uid-dev", ["iss-1"], action="issue:delete"
        ) == {"items": [], "missing_ids": ["iss-1"]}
        # 同一 uid、同一 issue：换成 issue:read 就可见（证明前面拦的是角色门）
        assert reads.issue_task_counts(conn, PRJ, "uid-dev", ["iss-1"]) == {
            "items": [
                {
                    "issue_id": "iss-1",
                    "task_total": 0,
                    "task_done": 0,
                    "task_cancelled": 0,
                    "task_by_status": {},
                }
            ],
            "missing_ids": [],
        }
    finally:
        conn.close()


# ── 3. 可见但无任务 ⇒ 0；不可见 / 不存在统一 missing ──────────────────────


def test_visible_without_tasks_is_zero_and_unknown_is_missing(world: World) -> None:
    token = _token(world)
    _seed_issue(world, "iss-empty", PRJ)
    _seed_issue(world, "iss-other", PRJ2, ("open", "open"))
    world.add_project(PRJ2)

    response = world.get(_url("iss-empty,iss-other,iss-ghost"), token=token)

    assert response.status == 200, response.payload
    assert [item["issue_id"] for item in response.payload["items"]] == ["iss-empty"]
    assert response.payload["items"][0] == {
        "issue_id": "iss-empty",
        "task_total": 0,
        "task_done": 0,
        "task_cancelled": 0,
        "task_by_status": {},
    }
    # 别的项目的 Issue 与根本不存在的 id 同一桶，不区分
    assert response.payload["missing_ids"] == ["iss-other", "iss-ghost"]


def test_missing_shape_does_not_distinguish_invisible_from_unknown(world: World) -> None:
    token = _token(world)
    world.add_project(PRJ2)
    world.add_story("iss-other", PRJ2)
    world.add_phase("ph-other", "iss-other")
    world.add_task("t-other", phase_id="ph-other", story_id="iss-other", status="open")

    invisible = world.get(_url("iss-other"), token=token)
    unknown = world.get(_url("iss-ghost"), token=token)

    for response in (invisible, unknown):
        assert response.status == 200, response.payload
        assert response.payload["items"] == []
        assert len(response.payload["missing_ids"]) == 1
        assert response.payload == {"items": [], "missing_ids": response.payload["missing_ids"]}


def test_revoked_membership_is_treated_as_not_a_member(world: World) -> None:
    world.add_project(PRJ)
    world.add_story("iss-1", PRJ)
    token = world.mint("uid-revoked", label="box-a")
    world.add_member("uid-revoked", "maintainer", project_id=PRJ, revoked=True)

    response = world.get(_url("iss-1"), token=token)

    assert response.status == 404, response.payload
    assert response.payload["code"] == "project_not_found"
    assert response.payload["details"] == {"reason": "not_visible"}


# ── 4. 鉴权：非成员 / 项目不存在 ⇒ 404（不泄露存在性）─────────────────────


def test_non_member_and_ghost_project_are_indistinguishable_404(world: World) -> None:
    token = _token(world)
    world.add_project(PRJ2)
    world.add_story("iss-other", PRJ2)

    hidden = world.get(_url("iss-other", project_id=PRJ2), token=token)
    ghost = world.get(_url("iss-other", project_id=PRJ_GHOST), token=token)

    for response in (hidden, ghost):
        assert response.status == 404, response.payload
        assert response.payload["code"] == "project_not_found"
        assert response.payload["details"] == {"reason": "not_visible"}
        assert "items" not in response.payload
    assert hidden.payload["code"] == ghost.payload["code"]
    assert hidden.payload["details"] == ghost.payload["details"]


def test_unauthenticated_request_is_401(world: World) -> None:
    world.add_project(PRJ)
    world.add_story("iss-1", PRJ)

    response = world.get(_url("iss-1"))

    assert response.status == 401, response.payload


# ── 5. 参数校验：400 ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "target,reason",
    [
        (f"/v1/projects/{PRJ}/issue-task-counts", "issue_ids_required"),
        (f"/v1/projects/{PRJ}/issue-task-counts?issueIds=", "issue_ids_required"),
        (f"/v1/projects/{PRJ}/issue-task-counts?issueIds=%20", "issue_ids_required"),
        (f"/v1/projects/{PRJ}/issue-task-counts?issueIds=iss-1,,iss-2", "issue_id_invalid"),
        (f"/v1/projects/{PRJ}/issue-task-counts?issueIds=iss-1,", "issue_id_invalid"),
        (f"/v1/projects/{PRJ}/issue-task-counts?issueIds=,iss-1", "issue_id_invalid"),
    ],
)
def test_missing_empty_or_blank_items_are_400(world: World, target: str, reason: str) -> None:
    token = _token(world)
    response = world.get(target, token=token)
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == reason
    assert response.payload["details"]["param"] == "issueIds"


def test_more_than_the_limit_is_400_and_the_limit_is_accepted(world: World) -> None:
    token = _token(world)
    _seed_issue(world, "iss-1", PRJ)

    too_many = ",".join(f"iss-{index}" for index in range(MAX + 1))
    response = world.get(_url(too_many), token=token)
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "issue_ids_too_many"
    assert response.payload["details"]["max"] == MAX
    assert response.payload["details"]["count"] == MAX + 1

    # 上限本身可用（199 个 unknown + 1 个真实，正好 MAX 项）
    at_limit = ",".join([*(f"iss-{i}" for i in range(2, MAX + 1)), "iss-1"])
    ok = world.get(_url(at_limit), token=token)
    assert ok.status == 200, ok.payload
    assert [item["issue_id"] for item in ok.payload["items"]] == ["iss-1"]
    assert len(ok.payload["missing_ids"]) == MAX - 1


def test_unknown_and_repeated_query_parameters_are_400(world: World) -> None:
    token = _token(world)
    _seed_issue(world, "iss-1", PRJ)

    unknown = world.get(f"{_url('iss-1')}&uids=x", token=token)
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["details"]["reason"] == "unknown_parameter"
    assert unknown.payload["details"]["param"] == "uids"

    repeated = world.get(f"{_url('iss-1')}&issueIds=iss-2", token=token)
    assert repeated.status == 400, repeated.payload
    assert repeated.payload["details"]["reason"] == "repeated_parameter"

    offset = world.get(f"{_url('iss-1')}&offset=10", token=token)
    assert offset.status == 400, offset.payload
    assert offset.payload["code"] == "offset_not_supported"


# ── 6. 去重与顺序 ─────────────────────────────────────────────────────────


def test_dedupe_keeps_first_order_and_partitions_the_request(world: World) -> None:
    token = _token(world)
    _seed_issue(world, "iss-a", PRJ, ("open",))
    _seed_issue(world, "iss-b", PRJ, ("open", "done"))

    response = world.get(_url("iss-b,iss-a,iss-b,iss-ghost,iss-a,iss-ghost"), token=token)

    assert response.status == 200, response.payload
    assert [item["issue_id"] for item in response.payload["items"]] == ["iss-b", "iss-a"]
    assert response.payload["items"][0]["task_done"] == 1
    assert response.payload["missing_ids"] == ["iss-ghost"]
    # 并集 = 请求去重后的集合、交集为空
    delivered = [item["issue_id"] for item in response.payload["items"]]
    missing = response.payload["missing_ids"]
    assert set(delivered).isdisjoint(missing)
    assert set(delivered) | set(missing) == {"iss-a", "iss-b", "iss-ghost"}


def test_dedupe_can_turn_a_long_request_into_a_short_one(world: World) -> None:
    token = _token(world)
    _seed_issue(world, "iss-1", PRJ, ("open",))

    repeated = ",".join(["iss-1"] * MAX)
    response = world.get(_url(repeated), token=token)

    assert response.status == 200, response.payload
    assert response.payload["items"] == [
        {
            "issue_id": "iss-1",
            "task_total": 1,
            "task_done": 0,
            "task_cancelled": 0,
            "task_by_status": {"open": 1},
        }
    ]
    assert response.payload["missing_ids"] == []

    over = ",".join(["iss-1"] * (MAX + 1))
    rejected = world.get(_url(over), token=token)
    assert rejected.status == 400, rejected.payload
    assert rejected.payload["details"]["reason"] == "issue_ids_too_many"


# ── 7. N+1 检查：一条 SQL 完成可见性 + 计数 ──────────────────────────────


def test_queries_do_not_grow_with_page_size_and_visibility_is_in_the_same_sql(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _token(world)
    _seed_issue(world, "iss-one", PRJ, ("open",))
    big = [f"iss-big-{index}" for index in range(5)]
    for issue_id in big:
        _seed_issue(world, issue_id, PRJ, ("open", "resolved"))

    calls: list[str] = []

    class _CountingConn:
        def __init__(self, real: sqlite3.Connection) -> None:
            self._real = real

        def execute(self, sql: str, *args: Any, **kwargs: Any):
            calls.append(str(sql))
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str):
            return getattr(self._real, name)

    real_connect = app_module.db_access.connect_readonly

    def fake_connect(path: str | None):
        conn, readonly = real_connect(path)
        return (_CountingConn(conn) if conn is not None else None), readonly

    monkeypatch.setattr(app_module.db_access, "connect_readonly", fake_connect)

    # 预热（首个请求可能把静态内省 / 凭据缓存填上），之后再计数
    assert world.get(_url("iss-one"), token=token).status == 200
    assert world.get(_url(",".join(big)), token=token).status == 200

    calls.clear()
    one = world.get(_url("iss-one"), token=token)
    assert one.status == 200, one.payload
    one_calls = list(calls)

    calls.clear()
    five = world.get(_url(",".join(big)), token=token)
    assert five.status == 200, five.payload
    five_calls = list(calls)

    # 查询次数不随 issue 数线性增长（1 个 vs 5 个同一批 SQL）
    assert len(one_calls) == len(five_calls), (one_calls, five_calls)

    # 只有一条 flow_tasks 查询，且可见性过滤（project_members EXISTS）就在这条 SQL 里
    task_sql = [sql for sql in five_calls if "flow_tasks" in sql]
    assert len(task_sql) == 1, task_sql
    assert "project_members" in task_sql[0]
    assert "GROUP BY" in task_sql[0]
    assert "s.id IN (" in task_sql[0]
    # 没有任何「按单条 issue 查一次」的形状
    assert all("issue_id = ?" not in sql for sql in task_sql)
    # id 走绑定参数（占位符个数 = issue 数），不是拼进 SQL 字面量
    one_task_sql = [sql for sql in one_calls if "flow_tasks" in sql][0]
    assert "s.id IN (?)" in one_task_sql
    assert "s.id IN (?,?,?,?,?)" in task_sql[0]
    assert "iss-big-0" not in task_sql[0]


# ── 8. 只读：不写库 ───────────────────────────────────────────────────────


def test_read_does_not_change_the_database(world: World) -> None:
    token = _token(world)
    _seed_issue(world, "iss-1", PRJ, ("open", "resolved"))

    before = _sha256(world.db_path)
    response = world.get(_url("iss-1,iss-ghost"), token=token)
    after = _sha256(world.db_path)

    assert response.status == 200, response.payload
    assert before == after


# ── 9. 契约：新操作登记在契约与实现位 ─────────────────────────────────────


def test_contract_and_implementation_agree_on_the_new_operation(world: World) -> None:
    operation = "GET /v1/projects/{projectId}/issue-task-counts"
    assert operation in app_module.contract_operations()
    assert operation in app_module.served_operations()
    assert operation in app_module.routed_operations()
    assert operation not in app_module.pending_operations()
    assert operation not in app_module.implemented_write_operations()

    document = yaml.safe_load(app_module.contract_path().read_text(encoding="utf-8"))
    operation_spec = document["paths"][
        "/v1/projects/{projectId}/issue-task-counts"
    ]["get"]
    params = {item["name"] for item in operation_spec["parameters"]}
    assert params == {"projectId", "issueIds"}
    required = {item["name"] for item in operation_spec["parameters"] if item.get("required")}
    assert required == {"projectId", "issueIds"}
    page_schema = document["components"]["schemas"]["IssueTaskCountsPage"]
    assert set(page_schema["required"]) == {"items", "missing_ids"}
    item_schema = document["components"]["schemas"]["IssueTaskCount"]
    assert set(item_schema["required"]) == {
        "issue_id",
        "task_total",
        "task_done",
        "task_cancelled",
        "task_by_status",
    }
