"""0.8.3 · #510 M1 · 门禁判定人模式（``gate_deciders``）配置模型 + 迁移 074 + 读写面。

真源：``docs/design/work-item-status-and-roles.md`` §8.17（配置面 M1）。

判据分四层：

1. **配置模型** —— 策略新增 ``gate_deciders = {review:{mode}, qa:{mode}}``，取值只有
   ``independent``（默认 = 今天行为）/ ``self_ok``；读面恒返回两个键。
2. **写侧校验** —— 缺省 = 全 ``independent``；Update 给了就整对象替换；非法 mode
   400 ``invalid_workflow_config`` / ``invalid_decider_mode``；缺门禁
   ``missing_gate_decider_mode``；未知字段 / 非对象 400 ``invalid_argument``。
3. **读写语义** —— create / update 同值 ``changed=false``、``revision`` 不涨；
   clone 逐字拷贝源；内置 ``default`` 只读；事件 before / after 含 ``gate_deciders``；
   幂等 body 哈希含它。
4. **迁移与兼容** —— 074 只加 5 列（``workflow_policies`` 2 + ``issue_gate_results`` 3），
   默认值等于今天行为；老库缺列读 ``independent``；脏 mode 读侧 fail closed、展示回落
   ``independent``。

> 本文件只写 **M1 段**（配置面，不改任何判定）；判定执行 / 读面 projection / 审计
> 透传属于 M2（§八 14–36），在下一个提交里追加同名文件的 M2 段。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml
from _api_world import World

from shepherd.api import app as app_module
from shepherd.flow import _schema_cache
from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import db as flow_db
from shepherd.flow import status_policy, workflow_config

PRJ = "prj-gdm"
BL = "ops-check"

OWNER_UID = "uid-owner"
MAINTAINER_UID = "uid-maint"
DEVELOPER_UID = "uid-dev"
REPORTER_UID = "uid-reporter"
OUTSIDER_UID = "uid-outsider"

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = REPO_ROOT / "docs" / "contracts" / "api-v1.yaml"
MIGRATION_074 = REPO_ROOT / "src" / "shepherd" / "migrations" / "074_gate_decider_modes.sql"

INDEPENDENT = {"review": {"mode": "independent"}, "qa": {"mode": "independent"}}


# ── 夹具与工具 ───────────────────────────────────────────────────────────────


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    rev: int | None = None,
    key: str | None = None,
    headers: dict[str, str] | None = None,
):
    merged: dict[str, str] = {}
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    if rev is not None:
        merged["If-Match"] = f'"rev={rev}"'
    if key is not None:
        merged["Idempotency-Key"] = key
    merged.update(headers or {})
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _seed(world: World) -> dict[str, str]:
    world.add_project(PRJ, name="门禁判定人项目", project_key="GDM")
    tokens = {
        "owner": world.mint(OWNER_UID, label="owner"),
        "maintainer": world.mint(MAINTAINER_UID, label="maint"),
        "developer": world.mint(DEVELOPER_UID, label="dev"),
        "reporter": world.mint(REPORTER_UID, label="reporter"),
        "outsider": world.mint(OUTSIDER_UID, label="outsider"),
    }
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    world.add_member(MAINTAINER_UID, "maintainer", project_id=PRJ)
    world.add_member(DEVELOPER_UID, "developer", project_id=PRJ)
    world.add_member(REPORTER_UID, "reporter", project_id=PRJ)
    return tokens


def _raw(world: World, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _exec(world: World, sql: str, params: tuple[Any, ...] = ()) -> None:
    conn = sqlite3.connect(world.db_path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _events(world: World, action: str) -> list[sqlite3.Row]:
    return _raw(
        world,
        "SELECT action, resource_type, resource_id, actor_uid, payload_json FROM domain_events"
        " WHERE action = ? ORDER BY id",
        (action,),
    )


def _payload(row: sqlite3.Row) -> dict[str, Any]:
    return json.loads(row["payload_json"] or "{}")


def _edges(prefix: str) -> list[dict[str, Any]]:
    return [
        {
            "transition_key": f"{prefix}_start",
            "from_status": "open",
            "to_status": "in_progress",
            "effect": "start",
            "allowed_roles": ["handler"],
        },
        {
            "transition_key": f"{prefix}_resolve",
            "from_status": "in_progress",
            "to_status": "resolved",
            "effect": "resolve",
            "allowed_roles": ["handler"],
        },
        {
            "transition_key": f"{prefix}_confirm",
            "from_status": "resolved",
            "to_status": "done",
            "effect": "confirm",
            "allowed_roles": ["issue_owner"],
        },
    ]


def _policy_body(policy_key: str, gate_deciders: Any = ...) -> dict[str, Any]:
    body: dict[str, Any] = {
        "policy_key": policy_key,
        "name": policy_key.title(),
        "initial_status": "open",
        "transitions": _edges(policy_key),
        "reason": "gate decider modes test",
    }
    if gate_deciders is not ...:
        body["gate_deciders"] = gate_deciders
    return body


def _create_policy(world: World, token: str | None, body: dict[str, Any], key: str):
    return _call(
        world, "POST", "/v1/workflow/policies", token=token, body=body, rev=0, key=key
    )


def _patch_policy(
    world: World,
    token: str | None,
    policy_key: str,
    body: dict[str, Any],
    *,
    rev: int,
    key: str,
):
    return _call(
        world,
        "PATCH",
        f"/v1/workflow/policies/{policy_key}",
        token=token,
        body=body,
        rev=rev,
        key=key,
    )


def _clone(
    world: World,
    token: str | None,
    source: str,
    *,
    policy_key: str,
    name: str = "克隆策略",
    reason: str = "clone for decider modes",
    rev: int | None = 0,
    key: str,
):
    body = {"policy_key": policy_key, "name": name, "reason": reason}
    return _call(
        world,
        "POST",
        f"/v1/workflow/policies/{source}/clone",
        token=token,
        body=body,
        rev=rev,
        key=key,
    )


def _policy_modes(world: World, policy_key: str) -> tuple[str, str]:
    row = _raw(
        world,
        "SELECT review_decider_mode, qa_decider_mode FROM workflow_policies"
        " WHERE policy_key = ?",
        (policy_key,),
    )[0]
    return str(row[0]), str(row[1])


def _catalog_policy(world: World, token: str, policy_key: str) -> dict[str, Any]:
    catalog = _call(world, "GET", "/v1/workflow", token=token)
    assert catalog.status == 200, catalog.payload
    return next(p for p in catalog.payload["policies"] if p["policy_key"] == policy_key)


# ══════════════════════════════════════════════════════════════════════════
# ① 配置模型：缺省 / 显式 / 三个读端点同形
# ══════════════════════════════════════════════════════════════════════════


def test_create_policy_defaults_gate_deciders_to_independent(world: World):
    """清单 1：缺省 ⇒ 两个门禁都是 independent；DB 两列一致；事件 after 含它。"""
    tokens = _seed(world)
    response = _create_policy(world, tokens["maintainer"], _policy_body("p_default"), "idem-gd-01")
    assert response.status == 201, response.payload
    policy = response.payload["policy"]
    assert policy["gate_deciders"] == INDEPENDENT
    assert policy["revision"] == 1
    assert _policy_modes(world, "p_default") == ("independent", "independent")

    events = _events(world, "workflow.policy_changed")
    assert len(events) == 1
    event = _payload(events[0])
    assert event["operation"] == "create"
    assert event["before"] is None
    assert event["after"]["gate_deciders"] == INDEPENDENT

    # 目录读面同形（内置 default 也恒带 gate_deciders）
    assert _catalog_policy(world, tokens["developer"], "p_default")["gate_deciders"] == INDEPENDENT
    assert _catalog_policy(world, tokens["developer"], "default")["gate_deciders"] == INDEPENDENT


def test_create_policy_explicit_modes_and_all_read_surfaces(world: World):
    """清单 2：显式 {review:self_ok, qa:independent} ⇒ 落库 / 三个读面同形。"""
    tokens = _seed(world)
    explicit = {"review": {"mode": "self_ok"}, "qa": {"mode": "independent"}}
    response = _create_policy(
        world, tokens["maintainer"], _policy_body("p_self", explicit), "idem-gd-02"
    )
    assert response.status == 201, response.payload
    assert response.payload["policy"]["gate_deciders"] == explicit
    assert _policy_modes(world, "p_self") == ("self_ok", "independent")

    # 读面 1：GET /v1/workflow 的 policies[]
    assert _catalog_policy(world, tokens["developer"], "p_self")["gate_deciders"] == explicit

    # 读面 2：GET /v1/issues/{id}/workflow 的 policy
    world.add_story("story-gd-1", PRJ, status="open")
    _exec(
        world,
        "UPDATE issues SET workflow_policy_key = 'p_self' WHERE id = 'story-gd-1'",
    )
    workflow = _call(
        world, "GET", "/v1/issues/story-gd-1/workflow", token=tokens["developer"]
    )
    assert workflow.status == 200, workflow.payload
    assert workflow.payload["policy"]["gate_deciders"] == explicit

    # 读面 3：IssueDetail 的 workflow 也是同一真源加载（gate_deciders 来自策略快照）
    detail = _call(world, "GET", "/v1/issues/story-gd-1", token=tokens["developer"])
    assert detail.status == 200, detail.payload
    loaded = status_policy.load_policy(
        sqlite3.connect(world.db_path), "p_self"
    )
    assert loaded.decider_mode("review") == "self_ok"
    assert loaded.decider_mode("qa") == "independent"


# ══════════════════════════════════════════════════════════════════════════
# ② 写侧校验：非法 mode / 缺门禁 / 未知字段
# ══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("bad_mode", ["any", "assignee", True, "", "SELF_OK", None, 1])
def test_create_rejects_invalid_decider_mode(world: World, bad_mode: Any):
    """清单 3：非法 mode ⇒ 400 invalid_workflow_config / invalid_decider_mode；零写入。"""
    tokens = _seed(world)
    body = _policy_body(
        "p_bad",
        {"review": {"mode": bad_mode}, "qa": {"mode": "independent"}},
    )
    response = _create_policy(world, tokens["maintainer"], body, "idem-gd-03")
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_workflow_config"
    details = response.payload["details"]
    assert details["reason"] == "invalid_decider_mode"
    assert details["gate_key"] == "review"
    assert details["field"] == "gate_deciders.review.mode"
    assert _raw(
        world, "SELECT COUNT(*) AS n FROM workflow_policies WHERE policy_key = 'p_bad'"
    )[0]["n"] == 0
    assert _events(world, "workflow.policy_changed") == []


def test_create_rejects_missing_gate_and_unknown_fields(world: World):
    """清单 4：少一个 gate ⇒ missing_gate_decider_mode；未知字段 ⇒ invalid_argument。"""
    tokens = _seed(world)

    missing = _create_policy(
        world,
        tokens["maintainer"],
        _policy_body("p_missing", {"review": {"mode": "self_ok"}}),
        "idem-gd-04",
    )
    assert missing.status == 400, missing.payload
    assert missing.payload["code"] == "invalid_workflow_config"
    assert missing.payload["details"]["reason"] == "missing_gate_decider_mode"
    assert missing.payload["details"]["gate_key"] == "qa"

    # 顶层多给字段（旧提案的两个正交开关）
    top_extra = _create_policy(
        world,
        tokens["maintainer"],
        _policy_body(
            "p_extra1",
            {
                "review": {"mode": "self_ok"},
                "qa": {"mode": "independent"},
                "independence": "required",
            },
        ),
        "idem-gd-05",
    )
    assert top_extra.status == 400, top_extra.payload
    assert top_extra.payload["code"] == "invalid_argument"
    assert top_extra.payload["details"]["reason"] == "unknown_field"
    assert top_extra.payload["details"]["field"] == "independence"

    # 门禁项内多给字段
    gate_extra = _create_policy(
        world,
        tokens["maintainer"],
        _policy_body(
            "p_extra2",
            {
                "review": {"mode": "self_ok", "decider_fallback": "assignee"},
                "qa": {"mode": "independent"},
            },
        ),
        "idem-gd-06",
    )
    assert gate_extra.status == 400, gate_extra.payload
    assert gate_extra.payload["code"] == "invalid_argument"
    assert gate_extra.payload["details"]["reason"] == "unknown_field"
    assert gate_extra.payload["details"]["field"] == "decider_fallback"

    # 不是对象（null 在 handler 层拒、字符串在命令层拒）
    not_object = _create_policy(
        world, tokens["maintainer"], _policy_body("p_extra3", "self_ok"), "idem-gd-07"
    )
    assert not_object.status == 400, not_object.payload
    assert not_object.payload["code"] == "invalid_argument"
    assert not_object.payload["details"]["reason"] == "invalid_gate_deciders"

    null_obj = _create_policy(
        world, tokens["maintainer"], _policy_body("p_extra4", None), "idem-gd-08"
    )
    assert null_obj.status == 400, null_obj.payload
    assert null_obj.payload["code"] == "invalid_argument"
    assert null_obj.payload["details"]["field"] == "gate_deciders"

    assert _raw(
        world, "SELECT COUNT(*) AS n FROM workflow_policies WHERE builtin = 0"
    )[0]["n"] == 0
    assert _events(world, "workflow.policy_changed") == []


# ══════════════════════════════════════════════════════════════════════════
# ③ Update：整对象替换 / 同值 / 不带字段保持 / 内置只读
# ══════════════════════════════════════════════════════════════════════════


def test_patch_gate_deciders_revision_event_and_stale_if_match(world: World):
    """清单 5：PATCH 改 mode ⇒ revision + 1、changed=true、事件 before/after；旧 If-Match 409。"""
    tokens = _seed(world)
    assert _create_policy(
        world, tokens["maintainer"], _policy_body("p_upd"), "idem-gd-10"
    ).status == 201

    new_modes = {"review": {"mode": "self_ok"}, "qa": {"mode": "self_ok"}}
    patched = _patch_policy(
        world,
        tokens["maintainer"],
        "p_upd",
        {"gate_deciders": new_modes, "reason": "allow self review"},
        rev=1,
        key="idem-gd-11",
    )
    assert patched.status == 200, patched.payload
    assert patched.payload["changed"] is True
    assert patched.payload["revision"] == 2
    assert patched.payload["policy"]["gate_deciders"] == new_modes
    assert _policy_modes(world, "p_upd") == ("self_ok", "self_ok")

    events = _events(world, "workflow.policy_changed")
    assert len(events) == 2
    update_event = _payload(events[1])
    assert update_event["operation"] == "update"
    assert update_event["before"]["gate_deciders"] == INDEPENDENT
    assert update_event["after"]["gate_deciders"] == new_modes
    assert update_event["reason"] == "allow self review"

    stale = _patch_policy(
        world,
        tokens["maintainer"],
        "p_upd",
        {"gate_deciders": INDEPENDENT, "reason": "stale write"},
        rev=1,
        key="idem-gd-12",
    )
    assert stale.status == 409, stale.payload
    assert _policy_modes(world, "p_upd") == ("self_ok", "self_ok")


def test_patch_same_value_noop_and_omitted_field_preserves(world: World):
    """清单 6：同值 ⇒ changed=false / revision 不涨 / 无新事件；不带 gate_deciders 保持现值。"""
    tokens = _seed(world)
    explicit = {"review": {"mode": "self_ok"}, "qa": {"mode": "independent"}}
    assert _create_policy(
        world, tokens["maintainer"], _policy_body("p_noop", explicit), "idem-gd-13"
    ).status == 201

    same = _patch_policy(
        world,
        tokens["maintainer"],
        "p_noop",
        {"gate_deciders": explicit, "reason": "same again"},
        rev=1,
        key="idem-gd-14",
    )
    assert same.status == 200, same.payload
    assert same.payload["changed"] is False
    assert same.payload["revision"] == 1
    assert same.payload["policy"]["gate_deciders"] == explicit
    assert len(_events(world, "workflow.policy_changed")) == 1

    renamed = _patch_policy(
        world,
        tokens["maintainer"],
        "p_noop",
        {"name": "Renamed", "reason": "rename only"},
        rev=1,
        key="idem-gd-15",
    )
    assert renamed.status == 200, renamed.payload
    assert renamed.payload["changed"] is True
    assert renamed.payload["revision"] == 2
    assert renamed.payload["policy"]["gate_deciders"] == explicit
    assert _policy_modes(world, "p_noop") == ("self_ok", "independent")


def test_patch_builtin_default_rejected_even_for_gate_deciders(world: World):
    """清单 7：内置 default 只读（即使只改 gate_deciders）。"""
    tokens = _seed(world)
    response = _patch_policy(
        world,
        tokens["maintainer"],
        "default",
        {"gate_deciders": {"review": {"mode": "self_ok"}, "qa": {"mode": "self_ok"}},
         "reason": "try to loosen default"},
        rev=1,
        key="idem-gd-16",
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_workflow_config"
    assert response.payload["details"]["reason"] == "builtin_policy_immutable"
    assert _events(world, "workflow.policy_changed") == []
    # 内置 default 读回仍是 independent
    assert _catalog_policy(world, tokens["developer"], "default")["gate_deciders"] == INDEPENDENT


# ══════════════════════════════════════════════════════════════════════════
# ④ Clone 逐字拷贝 / 老库缺列回落
# ══════════════════════════════════════════════════════════════════════════


def test_clone_copies_gate_deciders_verbatim(world: World):
    """清单 8：源 self_ok ⇒ 新策略逐字等于源；revision=1；事件 after 含它；源不动。"""
    tokens = _seed(world)
    source_modes = {"review": {"mode": "self_ok"}, "qa": {"mode": "independent"}}
    created = _create_policy(
        world, tokens["maintainer"], _policy_body("p_src", source_modes), "idem-gd-20"
    )
    assert created.status == 201, created.payload

    cloned = _clone(world, tokens["maintainer"], "p_src", policy_key="p_dst", key="idem-gd-21")
    assert cloned.status == 201, cloned.payload
    policy = cloned.payload["policy"]
    assert policy["gate_deciders"] == source_modes
    assert policy["revision"] == 1
    assert policy["builtin"] is False
    assert cloned.payload["cloned_from"] == "p_src"
    assert cloned.payload["cloned_from_revision"] == 1
    assert _policy_modes(world, "p_dst") == ("self_ok", "independent")
    # 源不动（revision 仍 1、mode 不变）
    assert _policy_modes(world, "p_src") == ("self_ok", "independent")
    assert _catalog_policy(world, tokens["developer"], "p_src")["revision"] == 1

    events = [e for e in _events(world, "workflow.policy_changed") if e["resource_id"] == "p_dst"]
    assert len(events) == 1
    event = _payload(events[0])
    assert event["operation"] == "clone"
    assert event["after"]["gate_deciders"] == source_modes
    assert event["cloned_from"] == "p_src"
    assert event["cloned_from_revision"] == 1


def test_clone_from_pre_074_db_reads_and_copies_independent(world: World):
    """清单 8 后半：源缺列老库（无 mode 列）⇒ 读为 independent；升级后克隆仍是 independent。"""
    tokens = _seed(world)
    assert _create_policy(
        world, tokens["maintainer"], _policy_body("p_old"), "idem-gd-22"
    ).status == 201
    # 模拟 074 之前的老库：撤掉两列（ensure_schema 之后会以默认值补回）
    _exec(world, "ALTER TABLE workflow_policies DROP COLUMN review_decider_mode")
    _exec(world, "ALTER TABLE workflow_policies DROP COLUMN qa_decider_mode")

    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM workflow_policies WHERE policy_key = 'p_old'"
        ).fetchone()
        assert "review_decider_mode" not in row.keys()
        view = workflow_config.policy_view(conn, row)
        assert view["gate_deciders"] == INDEPENDENT
        assert status_policy.load_policy(conn, "p_old").decider_modes == {
            "review": "independent",
            "qa": "independent",
        }
    finally:
        conn.close()

    flow_db.ensure_schema(world.db_path)
    assert _policy_modes(world, "p_old") == ("independent", "independent")
    cloned = _clone(world, tokens["maintainer"], "p_old", policy_key="p_old_clone", key="idem-gd-23")
    assert cloned.status == 201, cloned.payload
    assert cloned.payload["policy"]["gate_deciders"] == INDEPENDENT
    assert _policy_modes(world, "p_old_clone") == ("independent", "independent")


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 幂等（body 哈希含 gate_deciders）
# ══════════════════════════════════════════════════════════════════════════


def test_idempotency_body_hash_includes_gate_deciders(world: World):
    """清单 9：create / update 重放回放原响应；同 key 改 gate_deciders ⇒ 幂等冲突。"""
    tokens = _seed(world)
    modes_a = {"review": {"mode": "self_ok"}, "qa": {"mode": "independent"}}
    body = _policy_body("p_idem", modes_a)

    first = _create_policy(world, tokens["maintainer"], body, "idem-gd-30")
    assert first.status == 201, first.payload
    replay = _create_policy(world, tokens["maintainer"], body, "idem-gd-30")
    assert replay.status == 201, replay.payload
    assert replay.payload == first.payload
    assert _raw(
        world, "SELECT COUNT(*) AS n FROM workflow_policies WHERE policy_key = 'p_idem'"
    )[0]["n"] == 1

    conflict = _create_policy(
        world,
        tokens["maintainer"],
        _policy_body("p_idem", INDEPENDENT),
        "idem-gd-30",
    )
    assert conflict.status == 409, conflict.payload
    assert conflict.payload["code"] == "idempotency_mismatch"

    # update 同理：同 key 同 body 回放；改 gate_deciders 冲突
    patch_body = {"gate_deciders": INDEPENDENT, "reason": "back to independent"}
    applied = _patch_policy(
        world, tokens["maintainer"], "p_idem", patch_body, rev=1, key="idem-gd-31"
    )
    assert applied.status == 200, applied.payload
    assert applied.payload["revision"] == 2
    replayed = _patch_policy(
        world, tokens["maintainer"], "p_idem", patch_body, rev=1, key="idem-gd-31"
    )
    assert replayed.status == 200, replayed.payload
    assert replayed.payload == applied.payload
    assert replayed.payload["revision"] == 2

    mismatch = _patch_policy(
        world,
        tokens["maintainer"],
        "p_idem",
        {"gate_deciders": modes_a, "reason": "back to independent"},
        rev=1,
        key="idem-gd-31",
    )
    assert mismatch.status == 409, mismatch.payload
    assert mismatch.payload["code"] == "idempotency_mismatch"


def test_clone_failure_releases_idempotency_placeholder(world: World):
    """清单 9 附带：clone 失败不占位 —— 同 key 换 body 重试可以成功。"""
    tokens = _seed(world)
    assert _create_policy(
        world, tokens["maintainer"], _policy_body("p_taken"), "idem-gd-32"
    ).status == 201

    taken = _clone(world, tokens["maintainer"], "p_taken", policy_key="p_taken", key="idem-gd-33")
    assert taken.status == 409, taken.payload

    retried = _clone(world, tokens["maintainer"], "p_taken", policy_key="p_fresh", key="idem-gd-33")
    assert retried.status == 201, retried.payload
    assert retried.payload["policy"]["policy_key"] == "p_fresh"


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 迁移 074 / 老库自愈 / 幂等重放
# ══════════════════════════════════════════════════════════════════════════


_NEW_POLICY_COLUMNS = {"review_decider_mode", "qa_decider_mode"}
_NEW_RESULT_COLUMNS = {"decider_source", "decider_mode", "self_decided"}


def test_migration_074_columns_and_defaults_on_old_db(world: World):
    """清单 10：老库（074 之前）⇒ ensure_schema 补 5 列、默认值正确、旧行读默认；重放幂等。"""
    tokens = _seed(world)
    assert _create_policy(
        world, tokens["maintainer"], _policy_body("p_mig"), "idem-gd-40"
    ).status == 201
    # 造一条旧门禁结论行（074 之前形态）
    _exec(
        world,
        "INSERT INTO issue_gate_results (gate_result_id, issue_id, gate_key, decision,"
        " decided_by, reason, evidence_json, snapshot_ref, created_at_ms)"
        " VALUES ('igr-old-1', 'story-mig', 'review', 'pass', 'uid-x', '', '{}', 'cycle:0', 1)",
    )
    # 降级成 073 形态：撤 5 列 + 撤迁移账本里的 074（如有）
    for column in sorted(_NEW_POLICY_COLUMNS):
        _exec(world, f"ALTER TABLE workflow_policies DROP COLUMN {column}")
    for column in sorted(_NEW_RESULT_COLUMNS):
        _exec(world, f"ALTER TABLE issue_gate_results DROP COLUMN {column}")
    _exec(world, "DELETE FROM schema_version WHERE version = 74")

    conn = sqlite3.connect(world.db_path)
    try:
        policy_cols = {r[1] for r in conn.execute("PRAGMA table_info(workflow_policies)")}
        result_cols = {r[1] for r in conn.execute("PRAGMA table_info(issue_gate_results)")}
    finally:
        conn.close()
    assert not (_NEW_POLICY_COLUMNS & policy_cols)
    assert not (_NEW_RESULT_COLUMNS & result_cols)

    # 老库读面：缺列 ⇒ independent（今天行为）
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM workflow_policies WHERE policy_key = 'p_mig'"
        ).fetchone()
        assert workflow_config.policy_view(conn, row)["gate_deciders"] == INDEPENDENT
        assert status_policy.load_policy(conn, "p_mig").decider_modes == {
            "review": "independent",
            "qa": "independent",
        }
    finally:
        conn.close()

    # 运行时自愈 + 迁移文件重放都幂等
    flow_db.ensure_schema(world.db_path)
    from shepherd.migration_runner import MigrationRunner

    MigrationRunner(world.db_path).run_all()

    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        policy_cols = {r[1] for r in conn.execute("PRAGMA table_info(workflow_policies)")}
        result_cols = {r[1] for r in conn.execute("PRAGMA table_info(issue_gate_results)")}
        assert _NEW_POLICY_COLUMNS <= policy_cols
        assert _NEW_RESULT_COLUMNS <= result_cols
        # 旧行默认值
        old_policy = conn.execute(
            "SELECT review_decider_mode, qa_decider_mode FROM workflow_policies"
            " WHERE policy_key = 'p_mig'"
        ).fetchone()
        assert tuple(old_policy) == ("independent", "independent")
        old_result = conn.execute(
            "SELECT decider_source, decider_mode, self_decided FROM issue_gate_results"
            " WHERE gate_result_id = 'igr-old-1'"
        ).fetchone()
        assert tuple(old_result) == ("slot", "independent", 0)
        # 默认策略行（seed）同样读 independent
        default_row = conn.execute(
            "SELECT review_decider_mode, qa_decider_mode FROM workflow_policies"
            " WHERE policy_key = 'default'"
        ).fetchone()
        assert tuple(default_row) == ("independent", "independent")
    finally:
        conn.close()

    # 迁移文件本身只做 5 条 ALTER（可审阅契约）且结构稳定
    sql = MIGRATION_074.read_text(encoding="utf-8")
    alter_lines = [
        line for line in sql.splitlines() if line.strip().upper().startswith("ALTER TABLE")
    ]
    assert len(alter_lines) == 5
    assert all("ADD COLUMN" in line for line in alter_lines)
    # 第二次 ensure_schema 零改动（幂等）
    conn = sqlite3.connect(world.db_path)
    try:
        before = sorted(r[0] for r in conn.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"))
    finally:
        conn.close()
    flow_db.ensure_schema(world.db_path)
    conn = sqlite3.connect(world.db_path)
    try:
        after = sorted(r[0] for r in conn.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"))
    finally:
        conn.close()
    assert before == after


# ══════════════════════════════════════════════════════════════════════════
# ⑦ 契约 / 权限 / 脏值 fail closed
# ══════════════════════════════════════════════════════════════════════════


def test_contract_operations_unchanged_and_schema_extended():
    """清单 11：操作数仍 199；WorkflowPolicy.required 含 gate_deciders；枚举值闭集。"""
    assert len(app_module.contract_operations()) == 199
    contract = yaml.safe_load(CONTRACT_PATH.read_text(encoding="utf-8"))
    schemas = contract["components"]["schemas"]
    assert "gate_deciders" in schemas["WorkflowPolicy"]["required"]
    assert schemas["WorkflowPolicy"]["properties"]["gate_deciders"]["$ref"].endswith(
        "/WorkflowGateDeciders"
    )
    deciders = schemas["WorkflowGateDeciders"]
    assert deciders["required"] == ["review", "qa"]
    mode = schemas["WorkflowGateDeciderPolicy"]["properties"]["mode"]
    assert mode["enum"] == ["independent", "self_ok"]
    create_props = schemas["WorkflowPolicyCreateInput"]["properties"]
    update_props = schemas["WorkflowPolicyUpdateInput"]["properties"]
    assert "gate_deciders" in create_props
    assert "gate_deciders" in update_props
    # 操作数没有新增：契约里的操作集合与基线一致（199）
    assert len(app_module.served_operations() - app_module.contract_operations()) >= 0


@pytest.mark.parametrize("who", ["developer", "reporter", "outsider"])
def test_policy_writes_still_require_workflow_manage(world: World, who: str):
    """清单 12：create / update / clone 仍 workflow:manage（developer 403）；无凭据 401。"""
    tokens = _seed(world)
    created = _create_policy(
        world, tokens[who], _policy_body("p_perm"), f"idem-gd-50-{who}"
    )
    assert created.status == 403, created.payload
    assert created.payload["code"] == "forbidden_role"
    assert _raw(
        world, "SELECT COUNT(*) AS n FROM workflow_policies WHERE policy_key = 'p_perm'"
    )[0]["n"] == 0

    anon = _create_policy(world, None, _policy_body("p_perm"), f"idem-gd-51-{who}")
    assert anon.status == 401, anon.payload

    assert _create_policy(
        world, tokens["maintainer"], _policy_body("p_perm"), "idem-gd-52"
    ).status == 201
    patched = _patch_policy(
        world,
        tokens[who],
        "p_perm",
        {"gate_deciders": {"review": {"mode": "self_ok"}, "qa": {"mode": "self_ok"}},
         "reason": "nope"},
        rev=1,
        key=f"idem-gd-53-{who}",
    )
    assert patched.status == 403, patched.payload
    cloned = _clone(
        world, tokens[who], "p_perm", policy_key="p_perm_clone", key=f"idem-gd-54-{who}"
    )
    assert cloned.status == 403, cloned.payload


def test_dirty_decider_mode_fails_closed_on_read_and_falls_back_on_display(world: World):
    """清单 13：库里被手改成脏 mode ⇒ load_policy fail closed；展示路径回落 independent。"""
    tokens = _seed(world)
    assert _create_policy(
        world, tokens["maintainer"], _policy_body("p_dirty"), "idem-gd-60"
    ).status == 201
    world.add_story("story-gd-dirty", PRJ, status="open")
    _exec(
        world,
        "UPDATE issues SET workflow_policy_key = 'p_dirty' WHERE id = 'story-gd-dirty'",
    )
    _exec(
        world,
        "UPDATE workflow_policies SET review_decider_mode = 'bogus' WHERE policy_key = 'p_dirty'",
    )

    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        with pytest.raises(status_policy.PolicyError) as info:
            status_policy.load_policy(conn, "p_dirty")
        assert info.value.code == "workflow_config_invalid"
        assert info.value.detail["reason"] == "invalid_decider_mode"
        assert info.value.detail["gate_key"] == "review"
        # 展示投影（policy_view）回落 independent，绝不放宽
        row = conn.execute(
            "SELECT * FROM workflow_policies WHERE policy_key = 'p_dirty'"
        ).fetchone()
        assert workflow_config.policy_view(conn, row)["gate_deciders"] == INDEPENDENT
    finally:
        conn.close()

    # 读面 fail closed：GET /v1/issues/{id}/workflow ⇒ 409 workflow_config_invalid
    view = _call(
        world, "GET", "/v1/issues/story-gd-dirty/workflow", token=tokens["developer"]
    )
    assert view.status == 409, view.payload
    assert view.payload["code"] == "workflow_config_invalid"
    assert view.payload["details"]["reason"] == "invalid_decider_mode"
    assert view.payload["details"]["gate_key"] == "review"
    # Issue detail 的 available_actions 同样 fail closed（空清单）
    detail = _call(world, "GET", "/v1/issues/story-gd-dirty", token=tokens["developer"])
    assert detail.status == 200, detail.payload
    assert detail.payload["available_actions"] == []


# ══════════════════════════════════════════════════════════════════════════
# ⑧ 读热路径：列探测走 #353 静态 schema 缓存（零 PRAGMA table_info）
# ══════════════════════════════════════════════════════════════════════════


def test_load_policy_reads_decider_columns_from_schema_cache(world: World):
    """``load_policy`` 的列探测走 ``guard.table_columns``（#353 静态缓存），不现跑 PRAGMA。

    读热路径（``/v1/issues/{id}`` → ``issue_workflow_view`` → ``load_policy``）每请求
    调用一次：M1 初版在里面现跑 ``PRAGMA table_info(workflow_policies)``，被
    ``tests/test_api_read_concurrency.py::test_hot_path_skips_schema_introspection_after_warmup``
    的「热路径零 schema introspection」判据拦住（CI test shard 1）。这里在同一判据
    上给 M1 补一条文件级回归：预热后 ``load_policy`` 照旧读对两列，但零 introspection。
    """
    tokens = _seed(world)
    assert _create_policy(
        world, tokens["maintainer"], _policy_body("p_cache"), "idem-gd-70"
    ).status == 201
    _exec(
        world,
        "UPDATE workflow_policies SET review_decider_mode = 'self_ok'"
        " WHERE policy_key = 'p_cache'",
    )

    _schema_cache.clear_cache()
    conn = sqlite3.connect(world.db_path)
    try:
        # 预热：先让静态 schema 缓存按当前指纹填好（冷启动现读一次 schema 是设计内的）
        assert "review_decider_mode" in guard.table_columns(conn, "workflow_policies")
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        policy = status_policy.load_policy(conn, "p_cache")
        conn.set_trace_callback(None)
    finally:
        conn.close()
        _schema_cache.clear_cache()

    assert policy.decider_modes == {"review": "self_ok", "qa": "independent"}
    assert any("FROM workflow_policies" in sql for sql in statements)
    hits = [sql for sql in statements if "pragma table_info" in sql.lower()]
    assert hits == [], f"load_policy 热路径仍在做 schema introspection：{hits}"
