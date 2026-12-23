"""0.5.0 · #317 4B —— 内核事件订阅定义（迁移 059 + 命令层 + HTTP API）。

真源：
- ``docs/design/api-and-state-integrity.md`` §10.2（订阅定义）
- ``docs/contracts/api-v1.yaml``（``Subscription`` / ``/v1/projects/{projectId}/subscriptions*``）
- ``src/shepherd/migrations/059_event_subscriptions.sql``（表契约）
- ``src/shepherd/flow/subscriptions.py``（校验 / 投影）
- ``src/shepherd/flow/commands.py``（create / update / pause / resume / reset-cursor / delete）

本文件只做**定向**覆盖（不跑全量）：

1. 迁移 059：新库基线（列 / 索引 / 不得有游标或目标列）、老库升级（先 58 再全量）、
   缺表降级（旧库读面 200 + 空 items / 详情 404）；
2. 创建 / 列表 / 详情：只投影策略字段，``created_by`` / ``state`` / ``epoch`` / ``updated_at_ms``
   初值，``event_types`` 去重保序，事件账本 ``subscription.created``；
3. 更新：只允许 ``event_types`` / ``filters``；不可变字段（含显式 null）400
   ``subscription_mode_immutable``；空改动 400；未知字段 400；事件 ``subscription.updated``；
4. 暂停 / 恢复：幂等（已处于目标态不再写事件、不动 ``updated_at_ms``）；不碰 epoch；
   两者都不收请求体字段（空对象 / 缺省）；
5. 重置游标：``epoch += 1``、``after_event_id`` = 写事件**之前**本项目事件水位、状态不变；
6. 删除：回执（id / project_id / deleted）、事件账本保留、删后读 / 写一律
   404 ``subscription_not_found``；项目删除时清理订阅行（事件保留）；
7. 校验：非法 ``event_types`` / ``filters`` 逐条 400 且带稳定码 / reason（**不静默丢弃**）；
8. 权限矩阵：成员自建 notify、maintainer 代建 notify、非成员 404、订户非成员 403
   ``subscription_access_denied``、agent 自建 wake 403、maintainer 代开 wake 403、
   owner 开 wake 201、人类订户 wake 400 ``wake_requires_agent``、owner 非 human 403；
   wake 的管理（pause / patch / delete）同样只认 owner；
9. 幂等：同一 Idempotency-Key 重放不重复建行 / 不重复写事件；缺键 400；
10. 读面权限：非成员 / 项目不存在同 404；未知参数 400；只读（不写业务表）。
"""

from __future__ import annotations

import itertools
import json
import sqlite3
import time
import uuid
from typing import Any

import _flow_foundation_db as fx  # noqa: F401  (与其它 API 测试同一引导)
import pytest
from _api_world import World

from shepherd.flow import subscriptions as subscription_policy
from shepherd.migration_runner import MigrationRunner

PRJ = "prj-1"
PRJ2 = "prj-2"
PRJ_EMPTY = "prj-empty"
OWNER = "human-owner"
MAINT = "human-maint"
DEV = "human-dev"
OUTSIDER = "human-outsider"
WORKER = "agent-worker"
OTHER_AGENT = "agent-other"

_IDEM = itertools.count(1)

EXPECTED_COLUMNS = (
    "id",
    "project_id",
    "subscriber_uid",
    "event_types",
    "filters_json",
    "mode",
    "state",
    "epoch",
    "created_by",
    "created_at_ms",
    "updated_at_ms",
)

#: 4C（通知桥）自己的东西：内核库**不得**出现这些列 / 字段。
FORBIDDEN_COLUMNS = (
    "target",
    "target_kind",
    "channel",
    "channel_id",
    "cursor",
    "cursor_id",
    "last_event_id",
    "delivered_at_ms",
    "delivered_event_id",
    "failure_count",
    "last_failure_at_ms",
)


# ── 夹具 ─────────────────────────────────────────────────────────────────


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        w.add_project(PRJ, name="subs-test", project_key="SUBS")
        w.add_project(PRJ2, name="other-test", project_key="OTHR")
        w.add_project(PRJ_EMPTY, name="empty-test", project_key="EMPT")
        for pid in (PRJ, PRJ2, PRJ_EMPTY):
            w.add_member(OWNER, "owner", project_id=pid)
        w.add_member(MAINT, "maintainer", project_id=PRJ)
        w.add_member(DEV, "developer", project_id=PRJ)
        for uid in (OWNER, MAINT, DEV, OUTSIDER):
            w.mint(uid, kind="human", label=uid)
        # 智能体订户：绑定 owner 都是人类，且是项目成员
        w.mint(WORKER, kind="agent", label=WORKER, owner_uid=OWNER)
        w.add_account(WORKER, kind="agent", status="active", owner_uid=OWNER)
        w.add_member(WORKER, "developer", project_id=PRJ)
        w.mint(OTHER_AGENT, kind="agent", label=OTHER_AGENT, owner_uid=MAINT)
        w.add_account(OTHER_AGENT, kind="agent", status="active", owner_uid=MAINT)
        w.add_member(OTHER_AGENT, "developer", project_id=PRJ)
        yield w
    finally:
        w.close()


def _tok(world: World, uid: str, *, kind: str = "human") -> str:
    return world.mint(uid, kind=kind, label=uid)


def _idem(prefix: str = "sub") -> str:
    return f"{prefix}-{next(_IDEM):04d}-{uuid.uuid4().hex[:8]}"


def _call(
    world: World,
    method: str,
    path: str,
    *,
    token: str,
    body: dict[str, Any] | None = None,
    idem: str | None = None,
):
    headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
    payload = b""
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if idem is not None:
        headers["Idempotency-Key"] = idem
    return world.app.handle(method, path, headers, payload)


def _subs_path(project_id: str = PRJ) -> str:
    return f"/v1/projects/{project_id}/subscriptions"


def _one_path(subscription_id: str, project_id: str = PRJ) -> str:
    return f"{_subs_path(project_id)}/{subscription_id}"


def _create(
    world: World,
    token: str,
    body: dict[str, Any],
    *,
    project_id: str = PRJ,
    idem: str | None = None,
):
    return _call(
        world,
        "POST",
        _subs_path(project_id),
        token=token,
        body=body,
        idem=_idem("create") if idem is None else idem,
    )


def _create_ok(world: World, token: str, body: dict[str, Any], *, project_id: str = PRJ) -> dict:
    response = _create(world, token, body, project_id=project_id)
    assert response.status == 201, response.payload
    return dict(response.payload)


def _db(world: World) -> sqlite3.Connection:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _sub_rows(world: World, project_id: str | None = None) -> list[sqlite3.Row]:
    conn = _db(world)
    try:
        if project_id is None:
            return conn.execute(
                "SELECT * FROM event_subscriptions ORDER BY created_at_ms, id"
            ).fetchall()
        return conn.execute(
            "SELECT * FROM event_subscriptions WHERE project_id = ? ORDER BY created_at_ms, id",
            (project_id,),
        ).fetchall()
    finally:
        conn.close()


def _sub_events(world: World, action: str | None = None) -> list[sqlite3.Row]:
    conn = _db(world)
    try:
        if action is None:
            return conn.execute(
                "SELECT * FROM domain_events WHERE resource_type = 'subscription' ORDER BY id"
            ).fetchall()
        return conn.execute(
            "SELECT * FROM domain_events WHERE resource_type = 'subscription'"
            " AND action = ? ORDER BY id",
            (action,),
        ).fetchall()
    finally:
        conn.close()


def _payload_of(row: sqlite3.Row) -> dict[str, Any]:
    return json.loads(row["payload_json"] or "{}")


def _project_head(world: World, project_id: str = PRJ) -> int:
    conn = _db(world)
    try:
        row = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM domain_events WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        return int(row[0] or 0)
    finally:
        conn.close()


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")]


def _index_names(conn: sqlite3.Connection, table: str) -> list[str]:
    return sorted(
        str(row[1])
        for row in conn.execute(f"PRAGMA index_list({table})")
        if str(row[1]) != "" and not str(row[1]).startswith("sqlite_autoindex")
    )


# ── 1. 迁移 059 / schema 基线 ────────────────────────────────────────────


def test_new_db_has_expected_subscription_schema_and_no_bridge_columns(world: World):
    conn = _db(world)
    try:
        assert _columns(conn, "event_subscriptions") == list(EXPECTED_COLUMNS)
        assert sorted(_index_names(conn, "event_subscriptions")) == [
            "idx_event_sub_project",
            "idx_event_sub_subscriber",
        ]
        # 桥的游标 / 目标不进内核库
        columns = set(_columns(conn, "event_subscriptions"))
        assert columns.isdisjoint(set(FORBIDDEN_COLUMNS))
        # 索引列顺序与契约一致（桥按 (project_id, state, mode) 取 active 订阅）
        project_idx = [
            str(row[2]) for row in conn.execute("PRAGMA index_info(idx_event_sub_project)")
        ]
        assert project_idx == ["project_id", "state", "mode"]
        subscriber_idx = [
            str(row[2]) for row in conn.execute("PRAGMA index_info(idx_event_sub_subscriber)")
        ]
        assert subscriber_idx == ["project_id", "subscriber_uid"]
        # CHECK 约束真的在（写坏 mode 直接拒）
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO event_subscriptions (id, project_id, subscriber_uid,"
                " event_types, filters_json, mode, state, epoch, created_by,"
                " created_at_ms, updated_at_ms)"
                " VALUES ('sub_bad', ?, 'u', '[\"*\"]', '{}', 'email', 'active', 1, 'u', 1, 1)",
                (PRJ,),
            )
    finally:
        conn.close()


def test_migration_059_upgrades_pre_058_db(tmp_path):
    """老库：退回 058 形态（表不在、版本未记），再跑全量迁移 ⇒ 表出现；重复跑幂等；既有数据不丢。"""
    db_path = str(tmp_path / "old.db")
    conn = fx.make_db(db_path)
    conn.close()
    runner = MigrationRunner(db_path)
    runner.run_all()

    # 退回 058 形态：删表 + 抹掉 059 的版本记录（模拟「还没跑 059 的老库」）
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("DROP TABLE event_subscriptions")
        conn.execute("DELETE FROM schema_version WHERE version = 59")
        conn.execute(
            "INSERT INTO projects (id, name, description, created_by, project_key)"
            " VALUES ('legacy-1', 'legacy', '', 'tester', 'LEGA')"
        )
        conn.commit()
        assert "event_subscriptions" not in {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        conn.close()

    runner.run_all()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert _columns(conn, "event_subscriptions") == list(EXPECTED_COLUMNS)
        assert sorted(_index_names(conn, "event_subscriptions")) == [
            "idx_event_sub_project",
            "idx_event_sub_subscriber",
        ]
        # 既有行保留
        assert conn.execute(
            "SELECT name FROM projects WHERE id = 'legacy-1'"
        ).fetchone()["name"] == "legacy"
        # 版本账本记下 059
        assert conn.execute(
            "SELECT version FROM schema_version WHERE version = 59"
        ).fetchone() is not None
    finally:
        conn.close()
    # 重复跑迁移幂等（不重复建表 / 不报错）
    MigrationRunner(db_path).run_all()
    conn = sqlite3.connect(db_path)
    try:
        assert _columns(conn, "event_subscriptions") == list(EXPECTED_COLUMNS)
    finally:
        conn.close()


def test_old_db_without_table_degrades_to_empty_list_and_404_detail(world: World):
    token = _tok(world, OWNER)
    conn = _db(world)
    try:
        conn.execute("DROP TABLE event_subscriptions")
        conn.commit()
    finally:
        conn.close()

    listing = _call(world, "GET", _subs_path(), token=token)
    assert listing.status == 200, listing.payload
    assert listing.payload == {"items": []}
    detail = _call(world, "GET", _one_path("sub_missing"), token=token)
    assert detail.status == 404, detail.payload
    assert detail.payload["code"] == "subscription_not_found"


# ── 2. 创建 / 列表 / 详情 ────────────────────────────────────────────────


def test_create_projects_policy_fields_and_writes_created_event(world: World):
    token = _tok(world, DEV)
    filters = {
        "resource_types": ["issue"],
        "payload": {"to_uid": WORKER, "retry": 2, "urgent": True},
    }
    before = int(time.time() * 1000)
    created = _create(
        world,
        token,
        {
            "subscriber_uid": DEV,
            # 重复项去重保序；glob 模式原样保存
            "event_types": ["issue.*", "issue.*", "task.claimed", "*"],
            "filters": filters,
        },
    )
    assert created.status == 201, created.payload
    data = created.payload
    assert tuple(data) == subscription_policy.SUBSCRIPTION_FIELDS
    assert data["id"].startswith("sub_")
    assert data["project_id"] == PRJ
    assert data["subscriber_uid"] == DEV
    assert data["event_types"] == ["issue.*", "task.claimed", "*"]
    assert data["filters"] == filters
    assert data["mode"] == subscription_policy.DEFAULT_MODE == "notify"
    assert data["state"] == subscription_policy.STATE_ACTIVE == "active"
    assert data["epoch"] == subscription_policy.INITIAL_EPOCH == 1
    assert data["created_by"] == DEV
    assert data["created_at_ms"] == data["updated_at_ms"]
    assert data["created_at_ms"] >= before
    # 桥的字段一律不出现
    for absent in FORBIDDEN_COLUMNS + ("cursor", "target"):
        assert absent not in data

    # 落库行：列集合 == 契约；filters_json 确定性键序
    rows = _sub_rows(world)
    assert len(rows) == 1
    assert list(rows[0].keys()) == list(EXPECTED_COLUMNS)
    assert json.loads(rows[0]["filters_json"]) == filters
    assert json.loads(rows[0]["event_types"]) == data["event_types"]

    # 列表 / 详情一致（同一个投影）
    listing = _call(world, "GET", _subs_path(), token=token)
    assert listing.status == 200, listing.payload
    assert listing.payload == {"items": [data]}
    detail = _call(world, "GET", _one_path(data["id"]), token=token)
    assert detail.status == 200, detail.payload
    assert detail.payload == data

    # subscription.created 事件
    events = _sub_events(world, subscription_policy.ACTION_CREATED)
    assert len(events) == 1
    event = events[0]
    assert event["project_id"] == PRJ
    assert event["resource_id"] == data["id"]
    assert event["actor_uid"] == DEV
    assert _payload_of(event) == {
        "subscriber_uid": DEV,
        "mode": "notify",
        "state": "active",
        "epoch": 1,
        "event_types": ["issue.*", "task.claimed", "*"],
        "filters": filters,
    }
    # 订阅事件在 4A 的项目事件流里可见（同源）
    stream = world.get(
        f"/v1/projects/{PRJ}/events?types=subscription.*", token=token
    )
    assert stream.status == 200, stream.payload
    assert [item["action"] for item in stream.payload["items"]] == [
        "subscription.created"
    ]
    assert stream.payload["items"][0]["resource_id"] == data["id"]


def test_list_is_ordered_by_creation_and_project_scoped(world: World):
    dev = _tok(world, DEV)
    owner = _tok(world, OWNER)
    first = _create_ok(world, dev, {"subscriber_uid": DEV, "event_types": ["issue.*"]})
    second = _create_ok(world, dev, {"subscriber_uid": DEV, "event_types": ["task.*"]})
    other = _create_ok(
        world,
        owner,
        {"subscriber_uid": OWNER, "event_types": ["*"]},
        project_id=PRJ2,
    )

    listing = _call(world, "GET", _subs_path(), token=dev)
    assert listing.status == 200, listing.payload
    assert [item["id"] for item in listing.payload["items"]] == [
        first["id"],
        second["id"],
    ]
    # 别的项目的订阅不出现，也不能用本项目路径读到
    other_listing = _call(world, "GET", _subs_path(PRJ2), token=owner)
    assert [item["id"] for item in other_listing.payload["items"]] == [other["id"]]
    cross = _call(world, "GET", _one_path(other["id"], PRJ), token=owner)
    assert cross.status == 404, cross.payload
    assert cross.payload["code"] == "subscription_not_found"


# ── 3. 更新（只 event_types / filters；不可变字段 400）────────────────────


def test_patch_updates_types_or_filters_and_emits_updated_event(world: World):
    token = _tok(world, DEV)
    sub = _create_ok(
        world,
        token,
        {
            "subscriber_uid": DEV,
            "event_types": ["issue.*"],
            "filters": {"resource_types": ["issue"]},
        },
    )
    patched = _call(
        world,
        "PATCH",
        _one_path(sub["id"]),
        token=token,
        body={"event_types": ["task.*", "task.*"]},
        idem=_idem("patch"),
    )
    assert patched.status == 200, patched.payload
    assert patched.payload["event_types"] == ["task.*"]  # 去重保序
    assert patched.payload["filters"] == {"resource_types": ["issue"]}  # 未给的保持
    assert patched.payload["epoch"] == 1
    assert patched.payload["state"] == "active"
    assert patched.payload["created_by"] == DEV
    assert patched.payload["created_at_ms"] == sub["created_at_ms"]
    assert patched.payload["updated_at_ms"] >= sub["updated_at_ms"]

    filters_patched = _call(
        world,
        "PATCH",
        _one_path(sub["id"]),
        token=token,
        body={"filters": {"payload": {"to_uid": WORKER}}},
        idem=_idem("patch"),
    )
    assert filters_patched.status == 200, filters_patched.payload
    assert filters_patched.payload["event_types"] == ["task.*"]
    assert filters_patched.payload["filters"] == {"payload": {"to_uid": WORKER}}
    # 清空过滤用 {}
    cleared = _call(
        world,
        "PATCH",
        _one_path(sub["id"]),
        token=token,
        body={"filters": {}},
        idem=_idem("patch"),
    )
    assert cleared.status == 200, cleared.payload
    assert cleared.payload["filters"] == {}

    events = _sub_events(world, subscription_policy.ACTION_UPDATED)
    assert len(events) == 3
    last = _payload_of(events[-1])
    assert last["event_types"] == ["task.*"]
    assert last["filters"] == {}
    assert last["subscriber_uid"] == DEV
    assert last["mode"] == "notify"
    assert last["state"] == "active"
    assert last["epoch"] == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("mode", "wake"),
        ("mode", "notify"),
        ("mode", None),
        ("subscriber_uid", WORKER),
        ("project_id", PRJ2),
    ],
)
def test_patch_rejects_immutable_fields(world: World, field: str, value: Any):
    token = _tok(world, DEV)
    sub = _create_ok(world, token, {"subscriber_uid": DEV, "event_types": ["issue.*"]})

    response = _call(
        world,
        "PATCH",
        _one_path(sub["id"]),
        token=token,
        body={field: value},
        idem=_idem("patch-immutable"),
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "subscription_mode_immutable"
    assert response.payload["details"]["reason"] == "immutable_field"
    assert response.payload["details"]["field"] == field
    # 不可变字段与合法字段同现也拒（不部分生效）
    mixed = _call(
        world,
        "PATCH",
        _one_path(sub["id"]),
        token=token,
        body={"event_types": ["task.*"], field: value},
        idem=_idem("patch-immutable"),
    )
    assert mixed.status == 400, mixed.payload
    assert mixed.payload["code"] == "subscription_mode_immutable"
    detail = _call(world, "GET", _one_path(sub["id"]), token=token)
    assert detail.payload["event_types"] == ["issue.*"]  # 没被改掉
    assert detail.payload["mode"] == "notify"
    assert _sub_events(world, subscription_policy.ACTION_UPDATED) == []


def test_patch_requires_at_least_one_field_and_rejects_unknown(world: World):
    token = _tok(world, DEV)
    sub = _create_ok(world, token, {"subscriber_uid": DEV, "event_types": ["issue.*"]})

    empty = _call(
        world,
        "PATCH",
        _one_path(sub["id"]),
        token=token,
        body={},
        idem=_idem("patch-empty"),
    )
    assert empty.status == 400, empty.payload
    assert empty.payload["code"] == "invalid_argument"
    assert empty.payload["details"]["reason"] == "no_update_fields"

    unknown = _call(
        world,
        "PATCH",
        _one_path(sub["id"]),
        token=token,
        body={"state": "paused"},
        idem=_idem("patch-unknown"),
    )
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["code"] == "invalid_argument"
    assert unknown.payload["details"]["reason"] == "unknown_body_field"
    assert unknown.payload["details"]["field"] == "state"


# ── 4. 暂停 / 恢复（幂等）────────────────────────────────────────────────


def test_pause_and_resume_are_idempotent_and_keep_epoch(world: World):
    token = _tok(world, DEV)
    sub = _create_ok(
        world,
        token,
        {"subscriber_uid": DEV, "event_types": ["task.*"], "filters": {"resource_types": ["task"]}},
    )

    paused = _call(
        world,
        "POST",
        f"{_one_path(sub['id'])}/pause",
        token=token,
        idem=_idem("pause"),
    )
    assert paused.status == 200, paused.payload
    assert paused.payload["state"] == "paused"
    assert paused.payload["epoch"] == 1
    assert paused.payload["updated_at_ms"] >= sub["updated_at_ms"]
    assert len(_sub_events(world, subscription_policy.ACTION_PAUSED)) == 1

    # 幂等：已 paused 再 pause ⇒ 200、同 payload、不重复写事件
    again = _call(
        world,
        "POST",
        f"{_one_path(sub['id'])}/pause",
        token=token,
        idem=_idem("pause-again"),
    )
    assert again.status == 200, again.payload
    assert again.payload == paused.payload
    assert len(_sub_events(world, subscription_policy.ACTION_PAUSED)) == 1

    resumed = _call(
        world,
        "POST",
        f"{_one_path(sub['id'])}/resume",
        token=token,
        idem=_idem("resume"),
    )
    assert resumed.status == 200, resumed.payload
    assert resumed.payload["state"] == "active"
    assert resumed.payload["epoch"] == 1
    assert resumed.payload["event_types"] == ["task.*"]
    assert resumed.payload["filters"] == {"resource_types": ["task"]}
    assert len(_sub_events(world, subscription_policy.ACTION_RESUMED)) == 1

    again_resume = _call(
        world,
        "POST",
        f"{_one_path(sub['id'])}/resume",
        token=token,
        idem=_idem("resume-again"),
    )
    assert again_resume.status == 200, again_resume.payload
    assert again_resume.payload == resumed.payload
    assert len(_sub_events(world, subscription_policy.ACTION_RESUMED)) == 1
    # 全过程 epoch 不因 pause / resume 改变
    assert len(_sub_events(world, subscription_policy.ACTION_CURSOR_RESET)) == 0


def test_state_actions_reject_body_fields(world: World):
    token = _tok(world, DEV)
    sub = _create_ok(world, token, {"subscriber_uid": DEV, "event_types": ["*"]})
    for action in ("pause", "resume", "reset-cursor"):
        response = _call(
            world,
            "POST",
            f"{_one_path(sub['id'])}/{action}",
            token=token,
            body={"reason": "x"},
            idem=_idem("state-body"),
        )
        assert response.status == 400, (action, response.payload)
        assert response.payload["code"] == "invalid_argument"
        assert response.payload["details"]["reason"] == "unknown_body_field"
    # 空对象 = 缺省，照常通过
    ok = _call(
        world,
        "POST",
        f"{_one_path(sub['id'])}/pause",
        token=token,
        body={},
        idem=_idem("pause-empty"),
    )
    assert ok.status == 200, ok.payload


# ── 5. 重置游标（epoch += 1 + after_event_id 水位）─────────────────────────


def test_reset_cursor_bumps_epoch_and_reports_pre_event_head(world: World):
    token = _tok(world, DEV)
    world.add_story("issue-1", PRJ)
    world.add_event("issue.created", resource_type="issue", resource_id="issue-1", project_id=PRJ)
    world.add_event(
        "issue.created", resource_type="issue", resource_id="issue-9", project_id=PRJ2
    )
    sub = _create_ok(world, token, {"subscriber_uid": DEV, "event_types": ["*"]})

    head_before = _project_head(world, PRJ)
    reset = _call(
        world,
        "POST",
        f"{_one_path(sub['id'])}/reset-cursor",
        token=token,
        idem=_idem("reset"),
    )
    assert reset.status == 200, reset.payload
    assert reset.payload["epoch"] == 2
    assert reset.payload["state"] == "active"  # 不改 state
    assert reset.payload["event_types"] == ["*"]
    assert reset.payload["updated_at_ms"] >= sub["updated_at_ms"]

    events = _sub_events(world, subscription_policy.ACTION_CURSOR_RESET)
    assert len(events) == 1
    payload = _payload_of(events[0])
    assert payload["after_event_id"] == head_before  # 写本事件**之前**的水位
    assert payload["epoch"] == 2
    assert payload["state"] == "active"
    assert int(events[0]["id"]) == head_before + 1  # 水位之后的下一跳就是本事件

    # 第二次 reset：水位推进到上一事件（含 cursor_reset 自身）
    head2 = _project_head(world, PRJ)
    assert head2 > head_before
    second = _call(
        world,
        "POST",
        f"{_one_path(sub['id'])}/reset-cursor",
        token=token,
        idem=_idem("reset2"),
    )
    assert second.status == 200, second.payload
    assert second.payload["epoch"] == 3
    assert _payload_of(_sub_events(world, subscription_policy.ACTION_CURSOR_RESET)[-1])[
        "after_event_id"
    ] == head2

    # paused 状态下 reset：epoch 照样 +1，state 保持 paused
    _call(world, "POST", f"{_one_path(sub['id'])}/pause", token=token, idem=_idem("pause"))
    third = _call(
        world,
        "POST",
        f"{_one_path(sub['id'])}/reset-cursor",
        token=token,
        idem=_idem("reset3"),
    )
    assert third.status == 200, third.payload
    assert third.payload["epoch"] == 4
    assert third.payload["state"] == "paused"


# ── 6. 删除 ──────────────────────────────────────────────────────────────


def test_delete_returns_receipt_keeps_ledger_and_hides_definition(world: World):
    token = _tok(world, DEV)
    sub = _create_ok(world, token, {"subscriber_uid": DEV, "event_types": ["issue.*"]})

    gone = _call(
        world,
        "DELETE",
        _one_path(sub["id"]),
        token=token,
        idem=_idem("delete"),
    )
    assert gone.status == 200, gone.payload
    assert gone.payload == {"id": sub["id"], "project_id": PRJ, "deleted": True}
    assert _sub_rows(world) == []

    deleted_events = _sub_events(world, subscription_policy.ACTION_DELETED)
    assert len(deleted_events) == 1
    assert _payload_of(deleted_events[0]) == {
        "subscriber_uid": DEV,
        "mode": "notify",
        "state": "active",
        "epoch": 1,
    }
    # 事件账本不随删除丢失
    assert [row["action"] for row in _sub_events(world)] == [
        subscription_policy.ACTION_CREATED,
        subscription_policy.ACTION_DELETED,
    ]

    detail = _call(world, "GET", _one_path(sub["id"]), token=token)
    assert detail.status == 404, detail.payload
    assert detail.payload["code"] == "subscription_not_found"
    assert detail.payload["details"]["reason"] == "subscription_not_found"
    assert _call(world, "GET", _subs_path(), token=token).payload == {"items": []}

    for method, suffix, body in (
        ("PATCH", "", {"event_types": ["task.*"]}),
        ("POST", "/pause", None),
        ("POST", "/resume", None),
        ("POST", "/reset-cursor", None),
        ("DELETE", "", None),
    ):
        response = _call(
            world,
            method,
            f"{_one_path(sub['id'])}{suffix}",
            token=token,
            body=body,
            idem=_idem("gone"),
        )
        assert response.status == 404, (method, suffix, response.payload)
        assert response.payload["code"] == "subscription_not_found"


def test_delete_project_cleans_subscription_rows_and_keeps_events(world: World):
    owner = _tok(world, OWNER)
    dev = _tok(world, DEV)
    doomed = _create_ok(
        world,
        owner,
        {"subscriber_uid": OWNER, "event_types": ["*"]},
        project_id=PRJ_EMPTY,
    )
    kept = _create_ok(world, dev, {"subscriber_uid": DEV, "event_types": ["*"]})

    response = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ_EMPTY}",
        token=owner,
        body={"reason": "清理空项目"},
        idem=_idem("delprj"),
    )
    assert response.status == 200, response.payload
    assert _sub_rows(world, PRJ_EMPTY) == []
    assert [row["id"] for row in _sub_rows(world, PRJ)] == [kept["id"]]
    conn = _db(world)
    try:
        still_there = conn.execute(
            "SELECT COUNT(*) FROM domain_events WHERE resource_type = 'subscription'"
            " AND resource_id = ? AND project_id = ?",
            (doomed["id"], PRJ_EMPTY),
        ).fetchone()[0]
    finally:
        conn.close()
    assert still_there == 1  # 事件账本保留


# ── 7. 字段校验（400 + 稳定码 / reason，不静默丢弃）───────────────────────


@pytest.mark.parametrize(
    "bad,reason",
    [
        (None, "not_array"),
        ("issue.*", "not_array"),
        ({}, "not_array"),
        ([], "empty_array"),
        ([1], "item_not_string"),
        ([""], "empty_item"),
        (["issue.*", "   "], "empty_item"),
        (["a" * 129], "item_too_long"),
        (["issue.*"] * 51, "too_many_items"),
        (["issue created"], "invalid_pattern"),
        (["issue.\\*"], "invalid_pattern"),
        (["issue.%"], "invalid_pattern"),
    ],
)
def test_create_rejects_bad_event_types(world: World, bad: Any, reason: str):
    token = _tok(world, DEV)
    body: dict[str, Any] = {"subscriber_uid": DEV, "event_types": bad}
    if bad is None:
        body.pop("event_types")  # 缺字段同口径
    response = _create(world, token, body)
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_event_types"
    assert response.payload["details"]["reason"] == reason
    assert _sub_rows(world) == []
    assert _sub_events(world) == []


@pytest.mark.parametrize(
    "bad,reason",
    [
        ("filters", "not_object"),
        ({"channel": "x"}, "unknown_filter_key"),
        ({"resource_types": "issue"}, "resource_types_not_array"),
        ({"resource_types": []}, "resource_types_empty"),
        ({"resource_types": ["r"] * 21}, "resource_types_too_many"),
        ({"resource_types": [1]}, "resource_type_not_string"),
        ({"resource_types": [" "]}, "resource_type_empty"),
        ({"resource_types": ["x" * 257]}, "resource_type_too_long"),
        ({"payload": "x"}, "payload_not_object"),
        ({"payload": {f"k{i}": i for i in range(21)}}, "payload_too_many_keys"),
        ({"payload": {"k" * 65: "v"}}, "payload_key_too_long"),
        ({"payload": {"k": None}}, "payload_value_not_scalar"),
        ({"payload": {"k": [1]}}, "payload_value_not_scalar"),
        ({"payload": {"k": {"nested": 1}}}, "payload_value_not_scalar"),
        ({"payload": {"k": "x" * 257}}, "payload_value_too_long"),
    ],
)
def test_create_rejects_bad_filters(world: World, bad: Any, reason: str):
    token = _tok(world, DEV)
    response = _create(
        world,
        token,
        {"subscriber_uid": DEV, "event_types": ["issue.*"], "filters": bad},
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_filters"
    assert response.payload["details"]["reason"] == reason
    assert _sub_rows(world) == []


def test_create_accepts_edge_values_and_rejects_bad_mode(world: World):
    token = _tok(world, DEV)
    # 合法边界：空 filters / 50 项 / 128 字符 / 三个标量类型
    boundary = {
        "subscriber_uid": DEV,
        "event_types": [f"task.item_{i}" for i in range(50)],
        "filters": {
            "resource_types": ["task", "issue"],
            "payload": {"s": "x" * 256, "n": 1, "b": False},
        },
    }
    sub = _create_ok(world, token, boundary)
    assert len(sub["event_types"]) == 50
    assert sub["filters"]["payload"] == {"s": "x" * 256, "n": 1, "b": False}
    longest = _create_ok(
        world,
        token,
        {"subscriber_uid": DEV, "event_types": ["i" * 128], "filters": {}},
    )
    assert longest["event_types"] == ["i" * 128]
    assert longest["filters"] == {}

    bad_mode = _create(
        world, token, {"subscriber_uid": DEV, "event_types": ["*"], "mode": "email"}
    )
    assert bad_mode.status == 400, bad_mode.payload
    assert bad_mode.payload["code"] == "invalid_argument"
    assert bad_mode.payload["details"]["reason"] == "invalid_subscription_mode"

    null_mode = _create(
        world, token, {"subscriber_uid": DEV, "event_types": ["*"], "mode": None}
    )
    assert null_mode.status == 400, null_mode.payload
    assert null_mode.payload["code"] == "invalid_argument"
    assert null_mode.payload["details"]["reason"] == "null_not_allowed"
    assert null_mode.payload["details"]["field"] == "mode"

    missing_sub = _create(world, token, {"event_types": ["*"]})
    assert missing_sub.status == 400, missing_sub.payload
    assert missing_sub.payload["code"] == "invalid_argument"
    assert missing_sub.payload["details"]["reason"] == "subscriber_uid_required"

    unknown_field = _create(
        world, token, {"subscriber_uid": DEV, "event_types": ["*"], "cursor": 7}
    )
    assert unknown_field.status == 400, unknown_field.payload
    assert unknown_field.payload["code"] == "invalid_argument"
    assert unknown_field.payload["details"]["reason"] == "unknown_body_field"
    assert unknown_field.payload["details"]["field"] == "cursor"


def test_patch_validates_fields_with_same_codes(world: World):
    token = _tok(world, DEV)
    sub = _create_ok(world, token, {"subscriber_uid": DEV, "event_types": ["issue.*"]})
    bad_types = _call(
        world,
        "PATCH",
        _one_path(sub["id"]),
        token=token,
        body={"event_types": []},
        idem=_idem("patch-bad"),
    )
    assert bad_types.status == 400, bad_types.payload
    assert bad_types.payload["code"] == "invalid_event_types"
    assert bad_types.payload["details"]["reason"] == "empty_array"

    bad_filters = _call(
        world,
        "PATCH",
        _one_path(sub["id"]),
        token=token,
        body={"filters": {"payload": {"k": None}}},
        idem=_idem("patch-bad"),
    )
    assert bad_filters.status == 400, bad_filters.payload
    assert bad_filters.payload["code"] == "invalid_filters"
    assert bad_filters.payload["details"]["reason"] == "payload_value_not_scalar"


# ── 8. 幂等键 ────────────────────────────────────────────────────────────


def test_create_requires_idempotency_key_and_replays_same_key(world: World):
    token = _tok(world, DEV)
    body = {"subscriber_uid": DEV, "event_types": ["task.*"]}

    missing = _call(world, "POST", _subs_path(), token=token, body=body)
    assert missing.status == 400, missing.payload
    assert missing.payload["code"] == "invalid_argument"
    assert missing.payload["details"]["reason"] == "idempotency_key_required"
    assert _sub_rows(world) == []

    key = _idem("replay")
    first = _call(world, "POST", _subs_path(), token=token, body=body, idem=key)
    assert first.status == 201, first.payload
    replay = _call(world, "POST", _subs_path(), token=token, body=body, idem=key)
    assert replay.status == 201, replay.payload
    assert replay.payload == first.payload
    assert len(_sub_rows(world)) == 1
    assert len(_sub_events(world, subscription_policy.ACTION_CREATED)) == 1


# ── 9. 权限矩阵 ──────────────────────────────────────────────────────────


def test_member_self_notify_and_maintainer_delegated_notify(world: World):
    dev = _tok(world, DEV)
    maint = _tok(world, MAINT)

    own = _create_ok(world, dev, {"subscriber_uid": DEV, "event_types": ["issue.*"]})
    assert own["created_by"] == DEV

    delegated = _create_ok(
        world, maint, {"subscriber_uid": WORKER, "event_types": ["task.claimed"]}
    )
    assert delegated["subscriber_uid"] == WORKER
    assert delegated["created_by"] == MAINT
    assert delegated["mode"] == "notify"

    # developer 不能代别的成员建 notify（需 maintainer / owner）
    denied = _create(world, dev, {"subscriber_uid": WORKER, "event_types": ["task.*"]})
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "forbidden_role"
    assert denied.payload["details"]["project_id"] == PRJ


def test_non_member_actor_gets_404_and_non_member_subscriber_gets_403(world: World):
    dev = _tok(world, DEV)
    outsider = _tok(world, OUTSIDER)

    # 非成员 actor：不泄露项目存在性 ⇒ 404 project_not_found
    denied = _create(world, outsider, {"subscriber_uid": OUTSIDER, "event_types": ["*"]})
    assert denied.status == 404, denied.payload
    assert denied.payload["code"] == "project_not_found"

    # 成员 actor 把订阅挂到非成员身上 ⇒ 403 subscription_access_denied
    bad_sub = _create(world, dev, {"subscriber_uid": OUTSIDER, "event_types": ["*"]})
    assert bad_sub.status == 403, bad_sub.payload
    assert bad_sub.payload["code"] == "subscription_access_denied"
    assert bad_sub.payload["details"]["reason"] == "subscriber_not_member"
    assert bad_sub.payload["details"]["subscriber_uid"] == OUTSIDER
    assert _sub_rows(world) == []


def test_agent_cannot_self_subscribe_wake_and_maintainer_cannot_open_it(world: World):
    worker = _tok(world, WORKER, kind="agent")
    maint = _tok(world, MAINT)

    # 智能体自订阅 wake ⇒ 403 wake_owner_required（只有它的人类 owner 能开）
    self_wake = _create(
        world, worker, {"subscriber_uid": WORKER, "event_types": ["task.*"], "mode": "wake"}
    )
    assert self_wake.status == 403, self_wake.payload
    assert self_wake.payload["code"] == "wake_owner_required"
    assert self_wake.payload["details"]["reason"] == "actor_not_owner"

    # maintainer 代开 wake ⇒ 同样 403（maintainer 也不能代管 wake）
    by_maint = _create(
        world, maint, {"subscriber_uid": WORKER, "event_types": ["task.*"], "mode": "wake"}
    )
    assert by_maint.status == 403, by_maint.payload
    assert by_maint.payload["code"] == "wake_owner_required"
    assert by_maint.payload["details"]["reason"] == "actor_not_owner"
    assert _sub_rows(world) == []
    assert _sub_events(world) == []


def test_human_owner_can_open_wake_for_its_agent(world: World):
    owner = _tok(world, OWNER)
    created = _create(
        world,
        owner,
        {"subscriber_uid": WORKER, "event_types": ["task.assigned", "*.*"], "mode": "wake"},
    )
    assert created.status == 201, created.payload
    assert created.payload["mode"] == "wake"
    assert created.payload["subscriber_uid"] == WORKER
    assert created.payload["created_by"] == OWNER
    assert created.payload["state"] == "active"
    assert created.payload["epoch"] == 1
    assert created.payload["filters"] == {}

    # wake 的管理同样只认 owner（maintainer / 订户本体都 403）
    maint = _tok(world, MAINT)
    worker = _tok(world, WORKER, kind="agent")
    for token in (maint, worker):
        pause = _call(
            world,
            "POST",
            f"{_one_path(created.payload['id'])}/pause",
            token=token,
            idem=_idem("wake-pause"),
        )
        assert pause.status == 403, (token, pause.payload)
        assert pause.payload["code"] == "wake_owner_required"
        patch = _call(
            world,
            "PATCH",
            _one_path(created.payload["id"]),
            token=token,
            body={"event_types": ["task.*"]},
            idem=_idem("wake-patch"),
        )
        assert patch.status == 403, (token, patch.payload)
        assert patch.payload["code"] == "wake_owner_required"
        delete = _call(
            world,
            "DELETE",
            _one_path(created.payload["id"]),
            token=token,
            idem=_idem("wake-del"),
        )
        assert delete.status == 403, (token, delete.payload)
        assert delete.payload["code"] == "wake_owner_required"

    # owner 自己能管：pause → resume → patch → delete
    paused = _call(
        world,
        "POST",
        f"{_one_path(created.payload['id'])}/pause",
        token=owner,
        idem=_idem("wake-owner-pause"),
    )
    assert paused.status == 200, paused.payload
    assert paused.payload["mode"] == "wake"
    assert paused.payload["state"] == "paused"
    deleted = _call(
        world,
        "DELETE",
        _one_path(created.payload["id"]),
        token=owner,
        idem=_idem("wake-owner-del"),
    )
    assert deleted.status == 200, deleted.payload
    assert deleted.payload["deleted"] is True


def test_wake_for_human_subscriber_is_rejected(world: World):
    owner = _tok(world, OWNER)
    dev = _tok(world, DEV)

    # 人类订户没有本体宿主：owner 给自己开 wake ⇒ 400 wake_requires_agent
    by_owner = _create(
        world, owner, {"subscriber_uid": OWNER, "event_types": ["*"], "mode": "wake"}
    )
    assert by_owner.status == 400, by_owner.payload
    assert by_owner.payload["code"] == "wake_requires_agent"
    assert by_owner.payload["details"]["reason"] == "human_subscriber"

    # 成员给自己开 wake ⇒ 同码（不降级 notify）
    by_dev = _create(
        world, dev, {"subscriber_uid": DEV, "event_types": ["*"], "mode": "wake"}
    )
    assert by_dev.status == 400, by_dev.payload
    assert by_dev.payload["code"] == "wake_requires_agent"
    assert _sub_rows(world) == []


def test_wake_requires_human_owner(world: World):
    """订户的归属 owner 不是 active human ⇒ 403 wake_owner_required。"""
    # 造一个 owner 是智能体的订户（绑定先落好，mint 不会覆盖既有绑定）
    bot_agent = "agent-bot-sub"
    world.bind_agent(bot_agent, "agent-bot-owner", owner_kind="agent")
    world.mint(bot_agent, kind="agent", label=bot_agent, owner_uid="agent-bot-owner")
    world.add_member(bot_agent, "developer", project_id=PRJ)

    owner = _tok(world, OWNER)
    response = _create(
        world,
        owner,
        {"subscriber_uid": bot_agent, "event_types": ["*"], "mode": "wake"},
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == "wake_owner_required"
    assert response.payload["details"]["reason"] == "owner_not_human"
    assert _sub_rows(world) == []


# ── 10. 读面权限 / 参数 / 只读 ───────────────────────────────────────────


def test_read_routes_require_project_membership_and_reject_unknown_params(world: World):
    dev = _tok(world, DEV)
    outsider = _tok(world, OUTSIDER)
    sub = _create_ok(world, dev, {"subscriber_uid": DEV, "event_types": ["*"]})

    # 非成员读列表 / 详情 ⇒ 404（与项目读同口径）
    for path in (_subs_path(), _one_path(sub["id"])):
        denied = _call(world, "GET", path, token=outsider)
        assert denied.status == 404, (path, denied.payload)
        assert denied.payload["code"] == "project_not_found"
    missing_project = _call(
        world, "GET", _subs_path("prj-missing"), token=dev
    )
    assert missing_project.status == 404, missing_project.payload
    assert missing_project.payload["code"] == "project_not_found"

    # 未知 / 游标类参数一律 400（订阅不做分页）
    for query in ("?limit=10", "?after=1", "?mode=wake"):
        response = _call(world, "GET", f"{_subs_path()}{query}", token=dev)
        assert response.status == 400, (query, response.payload)
        assert response.payload["code"] == "invalid_argument"
    offset = _call(world, "GET", f"{_subs_path()}?offset=1", token=dev)
    assert offset.status == 400, offset.payload
    assert offset.payload["code"] == "offset_not_supported"

    # 只读：读面不写业务表 / 不写事件
    before_rows = len(_sub_rows(world))
    before_events = len(_sub_events(world))
    assert _call(world, "GET", _subs_path(), token=dev).status == 200
    assert _call(world, "GET", _one_path(sub["id"]), token=dev).status == 200
    assert len(_sub_rows(world)) == before_rows
    assert len(_sub_events(world)) == before_events
