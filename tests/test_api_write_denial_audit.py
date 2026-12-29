"""写侧项目级拒绝**必须落审计**（api_audit.db 一行），响应仍是不泄露存在性的 404。

背景（C7 收口时发现）：非成员用「账号正常」的凭据调写接口，对外 404
``project_not_found``，但 ``api_audit.db`` 零行 —— ``errors.project_hidden()``
只负责响应，``record_denial()`` 的调用点全在**读侧**
（``_authenticate_project`` / ``_ensure_project_visible`` / ``_deny_story``）。
后果：设计 §4.3「每次拒绝都要说明是哪一级失败」在写侧不成立，命令层的真实原因
（``forbidden_project`` / ``forbidden_role`` / ``project_not_found``）丢失，
运维分不清「打错 id」与「在探别人的项目」。

本文件锁住五条判据：

1. 非成员写操作 ⇒ **404 且审计恰好一行**，``code`` / ``failed_level`` / ``project_id`` 正确；
2. 参数化覆盖四类写入入口（claim / delivery / verdict / reassign）—— 不是只补 claim 一处；
3. 读侧拒绝行为不变，**不重复记两次**（读一条 + 写一条 = 两行，各一条）；
4. 业务冲突（409）与「资源不存在」（404 ``task_not_found``）**不进 ``domain_events``**，
   而进**另一张表** ``api_rejections``（0.8.2 · #541 契约变更：身份 / 角色族仍只写
   ``write.denied``，业务 4xx 由新表留痕，用 ``X-Request-Id`` 反查）；
5. **成员但角色不足** ⇒ 403 ``forbidden_role``（不是 404）且也进拒绝账本 ——
   ``project_id`` 在任务归属确定时非空，按项目聚合拒绝事件不会漏掉写侧。

机器约束：定向测试，不起 gateway、不跑全量。
"""

from __future__ import annotations

import inspect
import json
import sqlite3
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-w"
STORY = "story-w"
PHASE = "phase-w1"
TASK = "task-w1"

UID_INSIDER = "uid-insider"
UID_OUTSIDER = "uid-outsider"
#: 归属分开：内人建交付/验收，外人来撞门。
OWNER_INSIDER, OWNER_ACCEPTOR, OWNER_OUTSIDER = "human-h1", "human-h2", "human-h3"
UID_ACCEPTOR = "uid-acceptor"

ARTIFACT = {"kind": "git_commit", "uri": "repo@deadbeef", "sha256": "a" * 64}

#: 每个写入口一条：``(名字, 方法, 路径模板, 请求体, 期望的审计资源类型)``。
#: 路径里的 ``{task}`` / ``{acceptance}`` 在用例里替换。
WRITE_PROBES: tuple[tuple[str, str, str, dict[str, Any] | None, str], ...] = (
    (
        "claim",
        "POST",
        "/v1/tasks/{task}/claims",
        {"lease_seconds": 120},
        "task",
    ),
    (
        "delivery",
        "POST",
        "/v1/tasks/{task}/deliveries",
        {"fence": 1, "artifacts": [dict(ARTIFACT)]},
        "task",
    ),
    (
        "verdict",
        "POST",
        "/v1/acceptances/{acceptance}/verdict",
        {"verdict": "pass"},
        "acceptance",
    ),
    (
        "reassign",
        "POST",
        "/v1/tasks/{task}/reassign",
        {"to_uid": "uid-new"},
        "task",
    ),
)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """真 schema + 真凭据 + 真 app（``World`` 自带，不手抄 DDL）。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


# ── 请求 / 造数 ────────────────────────────────────────────────────────────

def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
):
    merged = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _project(world: World) -> None:
    world.add_project(PRJ)
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)


def _mint(world: World, uid: str, *, owner: str, role: str | None = None) -> str:
    token = world.mint(uid, label=uid)
    world.add_account(uid, owner_uid=owner)
    if role is not None:
        world.add_member(uid, role, project_id=PRJ)
    return token


def _audit(world: World) -> list[dict[str, Any]]:
    """审计账本 ⇒ 行字典列表（``payload_json`` 解析开，便于断言）。"""
    rows: list[dict[str, Any]] = []
    try:
        events = world.audit_events()
    except sqlite3.OperationalError:
        return []  # 只建了拒绝表（``api_rejections``）还没建 ``domain_events``
    for row in events:
        item = dict(row)
        item["payload"] = json.loads(item.get("payload_json") or "{}")
        rows.append(item)
    return rows


def _rejections(world: World) -> list[dict[str, Any]]:
    """业务 4xx 拒绝账本（``api_rejections``）⇒ 行字典列表（``details_json`` 解析开）。"""
    conn = sqlite3.connect(world.audit_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM api_rejections ORDER BY id").fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()
    items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["details"] = json.loads(item.pop("details_json") or "{}")
        items.append(item)
    return items


def _seed_acceptance(world: World) -> tuple[str, str]:
    """内人走完 claim → delivery → acceptance，返回 ``(内人令牌, acceptance_id)``。"""
    insider = _mint(world, UID_INSIDER, owner=OWNER_INSIDER, role="developer")
    claim = _call(
        world, "POST", f"/v1/tasks/{TASK}/claims", token=insider, body={"lease_seconds": 120}
    )
    assert claim.status == 201, claim.payload
    delivered = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/deliveries",
        token=insider,
        body={"fence": int(claim.payload["fence"]), "artifacts": [dict(ARTIFACT)]},
    )
    assert delivered.status == 201, delivered.payload
    acceptor = _mint(world, UID_ACCEPTOR, owner=OWNER_ACCEPTOR, role="maintainer")
    created = _call(
        world,
        "POST",
        f"/v1/deliveries/{delivered.payload['delivery_id']}/acceptances",
        token=acceptor,
        body={"assignee_uid": UID_ACCEPTOR, "criteria_version": "v1"},
    )
    assert created.status == 201, created.payload
    return insider, str(created.payload["acceptance_id"])


# ── ① 四类写入口：非成员 ⇒ 404 + 恰好一行审计 ────────────────────────────

@pytest.mark.parametrize("name,method,template,body,resource_type", WRITE_PROBES)
def test_non_member_write_is_404_and_audited_once(
    world: World,
    name: str,
    method: str,
    template: str,
    body: dict[str, Any] | None,
    resource_type: str,
) -> None:
    _project(world)
    _, acceptance_id = _seed_acceptance(world)
    outsider = _mint(world, UID_OUTSIDER, owner=OWNER_OUTSIDER)  # 账号正常，但**不是成员**

    target = template.format(task=TASK, acceptance=acceptance_id)
    request_id = f"req-{name}-001"
    response = _call(
        world,
        method,
        target,
        token=outsider,
        body=body,
        headers={"X-Request-Id": request_id},
    )

    # 1.1 对外：404 + 逐字不泄露存在性的信封
    assert response.status == 404, response.payload
    assert response.payload["code"] == "project_not_found", response.payload
    assert response.payload["details"] == {"reason": "not_visible"}, response.payload
    assert response.payload["request_id"] == request_id

    # 1.2 对内：账本里**恰好一行**，且原因/层级/资源/请求号全在
    rows = _audit(world)
    assert len(rows) == 1, f"{name}: 期望一行拒绝审计，实际 {rows}"
    row = rows[0]
    expected_resource_id = acceptance_id if resource_type == "acceptance" else TASK
    assert row["action"] == "write.denied", row
    assert row["resource_type"] == resource_type, row
    assert row["resource_id"] == expected_resource_id, row
    assert row["actor_uid"] == UID_OUTSIDER, row
    assert row["request_id"] == request_id, row
    # 拒绝账本按项目聚合时靠这一格；非成员也解得出来（任务归属在拒绝前就定了）
    assert row["project_id"] == PRJ, row

    payload = row["payload"]
    assert payload["code"] == "forbidden_project", payload
    assert payload["level"] == "project_authorized", payload
    assert payload["method"] == method, payload
    assert payload["endpoint"] == target, payload
    assert payload["response_status"] == 404, payload
    # 审计上记的是真实拒绝（403 语义），不是对外那个 404
    assert payload["audit_status"] == 403, payload


# ── ② 成员但角色不足：403 forbidden_role，也进拒绝账本 ────────────────────

def test_member_with_low_role_is_403_and_audited_with_project_id(world: World) -> None:
    """成员但角色不足 ⇒ **403 forbidden_role**（不是 404），账本一行且 ``project_id`` 非空。

    404 保护的是「项目存不存在」这条信息；调用方本来就是 p1 的成员，项目存在他早就
    知道 —— 再回 404 只会让他以为打错了 task id。这一族进账本的目的是「按项目聚合
    拒绝事件时不能漏掉写侧」，所以 ``project_id`` 必须是真项目 id 而不是空串。
    """
    _project(world)
    developer = _mint(world, UID_INSIDER, owner=OWNER_INSIDER, role="developer")
    request_id = "req-role-001"

    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/reassign",  # task:reassign 要 maintainer
        token=developer,
        body={"to_uid": "uid-new"},
        headers={"X-Request-Id": request_id},
    )

    # 2.1 对外：403 + 他自己的角色这一级失败（不是「项目不存在」）
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role", response.payload
    assert response.payload["details"]["failed_level"] == "project_authorized"
    assert response.payload["request_id"] == request_id

    # 2.2 对内：同一族拒绝也落一行，project_id 解得出来
    rows = _audit(world)
    assert len(rows) == 1, f"期望一行拒绝审计，实际 {rows}"
    row = rows[0]
    assert row["action"] == "write.denied", row
    assert row["resource_type"] == "task", row
    assert row["resource_id"] == TASK, row
    assert row["actor_uid"] == UID_INSIDER, row
    assert row["project_id"] == PRJ, row
    assert row["payload"]["code"] == "forbidden_role", row
    assert row["payload"]["level"] == "project_authorized", row
    assert row["payload"]["response_status"] == 403, row
    assert row["payload"]["audit_status"] == 403, row
    # 身份 / 角色族只进 domain_events：新表零行（不重复记）
    assert _rejections(world) == []


# ── ③ 读侧拒绝行为不变，且不与写侧重复记两次 ──────────────────────────────

def test_read_and_write_denials_do_not_double_record(world: World) -> None:
    _project(world)
    _mint(world, UID_INSIDER, owner=OWNER_INSIDER, role="developer")
    outsider = _mint(world, UID_OUTSIDER, owner=OWNER_OUTSIDER)

    read = _call(world, "GET", f"/v1/stories/{STORY}", token=outsider)
    assert read.status == 404, read.payload
    after_read = _audit(world)
    assert [row["action"] for row in after_read] == ["read.denied"], after_read

    write = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/claims",
        token=outsider,
        body={"lease_seconds": 120},
    )
    assert write.status == 404, write.payload
    after_write = _audit(world)
    assert [row["action"] for row in after_write] == ["read.denied", "write.denied"], after_write
    assert len(after_write) == 2, after_write


# ── ④ 业务冲突 4xx ⇒ api_rejections 一行（0.8.2 · #541 契约变更）────────────

def test_business_conflict_is_recorded_in_rejections(world: World) -> None:
    """**契约变更（0.8.2 · #541）**：成员二次领取 ⇒ 409 ``already_claimed``。

    旧契约（0.8.1）：业务冲突不记任何拒绝账本。
    新契约（0.8.2）：身份 / 角色族仍只进 ``domain_events``（``write.denied``）；
    业务冲突 4xx 进 ``api_rejections``（同一个 ``api_audit.db`` 的另一张表，可按
    TTL / 行上限清理）—— ``domain_events`` 零行、``api_rejections`` **一行**。
    """
    _project(world)
    insider = _mint(world, UID_INSIDER, owner=OWNER_INSIDER, role="developer")

    first = _call(
        world, "POST", f"/v1/tasks/{TASK}/claims", token=insider, body={"lease_seconds": 120}
    )
    assert first.status == 201, first.payload
    second = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/claims",
        token=insider,
        body={"lease_seconds": 120},
        headers={"X-Request-Id": "req-409-001"},
    )
    assert second.status == 409, second.payload
    assert _audit(world) == []  # domain_events：零行
    rows = _rejections(world)
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["request_id"] == "req-409-001"
    assert row["code"] == "already_claimed"
    assert row["actor_uid"] == UID_INSIDER
    assert row["actor_agent"] == "agent"
    assert row["method"] == "POST"
    assert row["resource_type"] == "task"
    assert row["resource_id"] == TASK
    assert row["project_id"] == PRJ  # 任务归属在拒绝时解得出来（读面按项目过滤）
    assert row["endpoint"] == "/v1/tasks/{taskId}/claims"
    assert row["operation"] == "claim_task"
    assert row["response_status"] == 409


def test_unknown_task_is_recorded_as_rejection_not_domain_event(world: World) -> None:
    """任务不存在 ⇒ 404 ``task_not_found``：调用方打错 id 也要查得到 ⇒ 新表一行。"""
    _project(world)
    insider = _mint(world, UID_INSIDER, owner=OWNER_INSIDER, role="developer")

    response = _call(
        world,
        "POST",
        "/v1/tasks/task-ghost/claims",
        token=insider,
        body={"lease_seconds": 120},
        headers={"X-Request-Id": "req-404-001"},
    )
    assert response.status == 404, response.payload
    assert response.payload["code"] == "task_not_found", response.payload
    assert _audit(world) == []
    rows = _rejections(world)
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["code"] == "task_not_found"
    assert row["response_status"] == 404
    assert row["resource_type"] == "task"
    assert row["resource_id"] == "task-ghost"
    assert row["project_id"] == ""  # 不存在的任务解不出归属
    assert row["request_id"] == "req-404-001"


def test_version_conflict_records_one_rejection_row(world: World) -> None:
    """``If-Match`` 过期 ⇒ 409 ``version_conflict`` ⇒ 新表一行（细节走白名单）。"""
    _project(world)
    insider = _mint(world, UID_INSIDER, owner=OWNER_INSIDER, role="developer")
    claim = _call(
        world, "POST", f"/v1/tasks/{TASK}/claims", token=insider, body={"lease_seconds": 120}
    )
    assert claim.status == 201, claim.payload

    stale = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/complete",
        token=insider,
        body={"summary": "done"},
        headers={
            "If-Match": '"rev=999"',
            "Idempotency-Key": "idem-541-vc-01",
            "X-Request-Id": "req-412-001",
        },
    )
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "version_conflict", stale.payload
    rows = _rejections(world)
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["request_id"] == "req-412-001"
    assert row["code"] == "version_conflict"
    assert row["response_status"] == 409
    assert row["resource_type"] == "task"
    assert row["resource_id"] == TASK
    assert row["endpoint"] == "/v1/tasks/{taskId}/complete"
    assert row["project_id"] == PRJ
    # 白名单细节：current_revision 是标量，留；非白名单字段（如 claim 细节）丢弃
    assert "current_revision" in row["details"]


def test_transport_failure_before_body_parse_is_recorded(world: World) -> None:
    """415 ``Content-Type``（body 还没解析，``request`` 为 None）⇒ 仍记一行。"""
    _project(world)
    insider = _mint(world, UID_INSIDER, owner=OWNER_INSIDER, role="developer")

    response = world.app.handle(
        "POST",
        f"/v1/tasks/{TASK}/claims",
        {
            "Authorization": f"Bearer {insider}",
            "Content-Type": "text/plain",
            "X-Request-Id": "req-415-001",
        },
        b'{"lease_seconds": 120}',
    )
    assert response.status == 415, response.payload
    rows = _rejections(world)
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["code"] == "invalid_argument"
    assert row["response_status"] == 415
    assert row["request_id"] == "req-415-001"
    assert row["actor_uid"] == UID_INSIDER
    assert row["endpoint"] == "/v1/tasks/{taskId}/claims"
    assert row["resource_type"] == "task"
    assert row["resource_id"] == TASK
    assert row["project_id"] == PRJ


def test_unauthorized_and_unrouted_do_not_write_rejections(world: World) -> None:
    """401（无主体）与未路由的 404 / 405 ⇒ 闭集之外 ⇒ ``api_rejections`` 零行。"""
    _project(world)
    insider = _mint(world, UID_INSIDER, owner=OWNER_INSIDER, role="developer")

    unauth = _call(
        world, "POST", f"/v1/tasks/{TASK}/claims", token=None, body={"lease_seconds": 120}
    )
    assert unauth.status == 401, unauth.payload

    unknown = _call(world, "POST", "/v1/no-such-route", token=insider, body={})
    assert unknown.status == 404, unknown.payload

    wrong_method = _call(world, "GET", f"/v1/tasks/{TASK}/claims", token=insider)
    assert wrong_method.status == 405, wrong_method.payload

    assert _rejections(world) == []
    assert _audit(world) == []


def test_unwritable_audit_db_does_not_break_the_409(world: World, tmp_path, caplog) -> None:
    """审计库打不开 ⇒ 响应仍是原 409（不变成 500），只留 WARNING。"""
    import logging

    _project(world)
    insider = _mint(world, UID_INSIDER, owner=OWNER_INSIDER, role="developer")
    first = _call(
        world, "POST", f"/v1/tasks/{TASK}/claims", token=insider, body={"lease_seconds": 120}
    )
    assert first.status == 201, first.payload

    blocked = tmp_path / "not-a-db"
    blocked.mkdir()
    import dataclasses

    world.app.config = dataclasses.replace(world.app.config, audit_path=str(blocked))

    with caplog.at_level(logging.WARNING):
        second = _call(
            world, "POST", f"/v1/tasks/{TASK}/claims", token=insider, body={"lease_seconds": 120}
        )
    assert second.status == 409, second.payload
    assert second.payload["code"] == "already_claimed"
    assert any("拒绝记录未能落账" in record.message for record in caplog.records)


def test_rejected_request_replays_with_the_same_idempotency_key(world: World) -> None:
    """§5.2-8 · 审计只是旁路写：被拒请求**不留幂等占位**，同 key 重放仍能成功。

    走 ``_idem_guard`` 的命令（全局自定义字段新建）：首次带过期 ``If-Match`` ⇒
    409 ``version_conflict``（记一行拒绝）；随后同 body、同 ``Idempotency-Key``
    带 ``rev=0`` 重放 ⇒ 201；成功面**不**进 ``api_rejections``（只记拒绝）。
    """
    _project(world)
    maint = _mint(world, "uid-cf-maint", owner="human-cf", role="maintainer")
    body = {
        "key": "impact_541",
        "label": "影响面",
        "value_type": "string",
        "applies_to": "issue",
        "reason": "测试新增字段",
    }
    key = {"Idempotency-Key": "idem-541-replay-01"}

    rejected = _call(
        world,
        "POST",
        "/v1/custom-fields",
        token=maint,
        body=body,
        headers={**key, "If-Match": '"rev=3"', "X-Request-Id": "req-idem-409"},
    )
    assert rejected.status == 409, rejected.payload
    assert rejected.payload["code"] == "version_conflict", rejected.payload
    rows = _rejections(world)
    assert len(rows) == 1, rows
    assert rows[0]["request_id"] == "req-idem-409"

    replayed = _call(
        world,
        "POST",
        "/v1/custom-fields",
        token=maint,
        body=body,
        headers={**key, "If-Match": '"rev=0"', "X-Request-Id": "req-idem-201"},
    )
    assert replayed.status == 201, replayed.payload
    # 成功不记拒绝：仍是那一条
    assert len(_rejections(world)) == 1


# ── ④ 结构性不变量：每个写 handler 都必须走记账那条路 ──────────────────────

def test_every_registered_write_handler_goes_through_the_audited_path() -> None:
    """``_WRITE_HANDLERS`` 里的每个 handler 都必须调 ``self._command_result``。

    这是「避免只补一处」的机械保证：新加一个写 handler 却直接调模块级
    ``_command_response`` 时，它不会落审计，而本用例会立刻点名。断言的是
    「是否经过唯一记账点」这条不变量，不是 handler 的数量 —— 增删 handler 不会让它失效。
    """
    from shepherd.api import app as app_module

    offenders = sorted(
        name
        for name, handler in app_module._WRITE_HANDLERS.items()
        if "self._command_result(" not in inspect.getsource(handler)
    )
    assert offenders == [], (
        "这些写 handler 没走 ApiApp._command_result ⇒ 项目级拒绝不会落审计："
        f"{offenders}"
    )
