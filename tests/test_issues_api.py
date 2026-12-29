"""Issue 术语与项目级编号：/v1/issues + KEY-123 + 旧路径兼容。"""

from __future__ import annotations

import json
import re

import pytest
from _api_world import World

PRJ = "prj-1"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    w.add_project(PRJ)
    w.add_member("uid-r", "developer", project_id=PRJ)
    try:
        yield w
    finally:
        w.close()


def _token(world: World) -> str:
    token = world.mint("uid-r", label="reporter")
    world.add_account("uid-r", owner_uid="owner-r")
    return token


def _call(world, method, target, *, token=None, body=None, headers=None):
    merged = dict(headers or {})
    if token:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode()
    if body is not None:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def test_create_issue_returns_project_scoped_key(world):
    token = _token(world)
    first = _call(world, "POST", f"/v1/projects/{PRJ}/issues",
                  token=token, body={"title": "导出按钮崩溃", "type": "bug"})
    assert first.status == 201, first.payload
    assert first.payload["type"] == "bug"
    assert first.payload["issue_id"] == first.payload["story_id"]  # 兼容字段
    assert re.fullmatch(r"[A-Z0-9]+-1", first.payload["issue_key"]), first.payload

    second = _call(world, "POST", f"/v1/projects/{PRJ}/issues",
                   token=token, body={"title": "新增导出筛选", "type": "story"})
    assert second.status == 201, second.payload
    prefix = first.payload["issue_key"].rsplit("-", 1)[0]
    assert second.payload["issue_key"] == f"{prefix}-2"
    assert second.payload["type"] == "story"


def test_get_issue_by_key_and_by_id(world):
    token = _token(world)
    created = _call(world, "POST", f"/v1/projects/{PRJ}/issues",
                    token=token, body={"title": "空指针", "type": "bug"}).payload

    by_key = _call(world, "GET", f"/v1/issues/{created['issue_key']}", token=token)
    by_id = _call(world, "GET", f"/v1/issues/{created['issue_id']}", token=token)
    assert by_key.status == by_id.status == 200
    assert by_key.payload["issue_id"] == by_id.payload["issue_id"] == created["issue_id"]
    assert by_key.payload["issue_key"] == created["issue_key"]

    events = _call(world, "GET", f"/v1/issues/{created['issue_key']}/events", token=token)
    assert events.status == 200


def test_list_issues_filters_by_type(world):
    token = _token(world)
    _call(world, "POST", f"/v1/projects/{PRJ}/issues",
          token=token, body={"title": "需求一", "type": "story"})
    _call(world, "POST", f"/v1/projects/{PRJ}/issues",
          token=token, body={"title": "缺陷一", "type": "bug"})

    all_items = _call(world, "GET", f"/v1/projects/{PRJ}/issues", token=token).payload["items"]
    bugs = _call(world, "GET", f"/v1/projects/{PRJ}/issues?type=bug", token=token).payload[
        "items"
    ]
    assert {item["type"] for item in all_items} == {"story", "bug"}
    assert len(bugs) == 1 and bugs[0]["title"] == "缺陷一"


def test_create_issue_with_assigned_task_is_born_assigned(world):
    """0.8.2 · #540（§5.1 15）：带 `assignee` 任务的 POST /issues ⇒ 201 体 `status='assigned'`。

    契约变更：0.8.1 及之前 Issue 永远生来 `open`（任务行也不写 status，落库默认 `open`）；
    #540 起带已指派任务的新 Issue 按任务聚合直接落 `assigned`（任务行同落 `assigned`），
    无已指派任务才留 `open`。
    """
    token = _token(world)
    created = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=token,
        body={
            "title": "生来已分配",
            "type": "bug",
            "phases": [
                {"title": "执行", "tasks": [{"title": "修", "assignee": "uid-r"}]}
            ],
        },
    )
    assert created.status == 201, created.payload
    assert created.payload["status"] == "assigned"
    assert [t["status"] for t in created.payload["tasks"]] == ["assigned"]

    detail = _call(world, "GET", f"/v1/issues/{created.payload['issue_id']}", token=token)
    assert detail.status == 200, detail.payload
    assert detail.payload["status"] == "assigned"

    plain = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=token,
        body={
            "title": "还没人接",
            "type": "story",
            "phases": [{"title": "执行", "tasks": [{"title": "等"}]}],
        },
    )
    assert plain.status == 201, plain.payload
    assert plain.payload["status"] == "open"
    assert [t["status"] for t in plain.payload["tasks"]] == ["open"]


def test_list_issues_filters_by_assigned_status(world):
    """0.8.2 · #540（§5.1 16）：`?status=assigned` 只返回 assigned Issue；`?status=open` 不含它们。"""
    token = _token(world)
    assigned = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=token,
        body={
            "title": "有主未开工",
            "type": "story",
            "phases": [
                {"title": "执行", "tasks": [{"title": "做", "assignee": "uid-r"}]}
            ],
        },
    ).payload
    opened = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=token,
        body={
            "title": "还没分配",
            "type": "story",
            "phases": [{"title": "执行", "tasks": [{"title": "待领"}]}],
        },
    ).payload
    assert (assigned["status"], opened["status"]) == ("assigned", "open")

    assigned_items = _call(
        world, "GET", f"/v1/projects/{PRJ}/issues?status=assigned", token=token
    ).payload["items"]
    open_items = _call(
        world, "GET", f"/v1/projects/{PRJ}/issues?status=open", token=token
    ).payload["items"]
    assert [item["issue_id"] for item in assigned_items] == [assigned["issue_id"]]
    assert [item["issue_id"] for item in open_items] == [opened["issue_id"]]


def test_legacy_story_paths_still_work(world):
    token = _token(world)
    created = _call(world, "POST", f"/v1/projects/{PRJ}/issues",
                    token=token, body={"title": "旧路径兼容"}).payload
    legacy = _call(world, "GET", f"/v1/stories/{created['issue_id']}", token=token)
    assert legacy.status == 200
    assert legacy.payload["issue_id"] == created["issue_id"]
    assert legacy.payload["story_id"] == created["issue_id"]


def test_project_scoped_short_path(world):
    token = _token(world)
    created = _call(world, "POST", f"/v1/projects/{PRJ}/issues",
                    token=token, body={"title": "短路径", "type": "bug"}).payload
    prefix, number = created["issue_key"].rsplit("-", 1)

    by_id = _call(world, "GET", f"/v1/projects/{PRJ}/issues/{number}", token=token)
    by_key = _call(world, "GET", f"/v1/projects/{prefix}/issues/{number}", token=token)
    assert by_id.status == by_key.status == 200
    assert by_id.payload["issue_id"] == created["issue_id"]
    assert by_key.payload["issue_key"] == created["issue_key"]

    missing = _call(world, "GET", f"/v1/projects/{PRJ}/issues/99999", token=token)
    assert missing.status == 404


def test_detail_by_key_returns_phases_and_tasks(world):
    """按 KEY 取详情时，子查询必须用解析后的内部 id（曾回空数组）。"""
    token = _token(world)
    created = _call(world, "POST", f"/v1/projects/{PRJ}/issues",
                    token=token, body={"title": "带阶段"}).payload
    world.add_phase("ph-1", created["issue_id"], title="实现", sequence=1)
    world.add_task("tk-1", phase_id="ph-1", story_id=created["issue_id"], title="改代码")

    detail = _call(world, "GET", f"/v1/issues/{created['issue_key']}", token=token)
    assert detail.status == 200
    assert [p["id"] for p in detail.payload["phases"]] == ["ph-1"]
    assert [t["id"] for t in detail.payload["tasks"]] == ["tk-1"]


def test_create_issue_for_legacy_project_without_key_fails_cleanly(world):
    """存量空 KEY 项目：建 Issue 必须 400 且整笔回滚，不能偷偷生成 PRJ."""
    token = _token(world)
    legacy = "prj-legacy-no-key"
    world._conn.execute(
        "INSERT INTO projects (id, name, description, created_by, project_key)"
        " VALUES (?, 'legacy', '', 'test', '')",
        (legacy,),
    )
    world._conn.commit()
    world.add_member("uid-r", "developer", project_id=legacy)

    before = world._conn.execute("SELECT COUNT(*) AS n FROM issues").fetchone()["n"]
    response = _call(
        world, "POST", f"/v1/projects/{legacy}/issues",
        token=token, body={"title": "不能编号"},
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    after = world._conn.execute("SELECT COUNT(*) AS n FROM issues").fetchone()["n"]
    assert after == before, "KEY 缺失时不得留下半成品 Issue"


def test_issue_key_is_immutable(world):
    """编号一经分配不再变：改名不改 KEY，重新分配也返回原 KEY。"""
    from shepherd.flow import issues as issue_store
    from shepherd.flow import projects

    token = _token(world)
    created = _call(world, "POST", f"/v1/projects/{PRJ}/issues",
                    token=token, body={"title": "不可变"}).payload
    key = created["issue_key"]

    projects.update_project(PRJ, name="改过的项目名")
    again = _call(world, "GET", f"/v1/issues/{key}", token=token)
    assert again.status == 200
    assert again.payload["issue_key"] == key

    world.add_project("prj-2", name="另一个项目")
    with world._conn:  # 同事务拿连接语义一致
        assert issue_store.assign_issue_key(world._conn, created["issue_id"], "prj-2") == key


def test_issue_key_immutable_is_enforced_by_schema(world):
    """绕过服务层直接 UPDATE 也必须被拒（触发器兜底）。"""
    import sqlite3

    token = _token(world)
    created = _call(world, "POST", f"/v1/projects/{PRJ}/issues",
                    token=token, body={"title": "触发器"}).payload
    try:
        world._conn.execute(
            "UPDATE issues SET issue_key = 'HACK-1' WHERE id = ?",
            (created["issue_id"],),
        )
    except sqlite3.IntegrityError as exc:
        assert "issue_key_immutable" in str(exc)
    else:  # pragma: no cover - 失败路径
        raise AssertionError("issue_key 竟然被改了")


def test_create_issue_with_parent_and_phases_is_atomic(world):
    """一次建 Issue + Phase/Task；父工作项与子项在同一项目。"""
    token = _token(world)
    parent = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=token,
        body={"title": "支付失败", "type": "story"},
    )
    assert parent.status == 201, parent.payload
    parent_id = parent.payload["issue_id"]

    created = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=token,
        body={
            "title": "支付回调重试",
            "type": "bug",
            "parent_issue_id": parent.payload["issue_key"],
            "phases": [
                {
                    "title": "复现",
                    "tasks": [
                        {"title": "抓日志"},
                        {"title": "补失败用例", "assignee": "uid-r"},
                    ],
                },
                {"title": "修复", "tasks": [{"title": "重试幂等"}]},
            ],
        },
    )
    assert created.status == 201, created.payload
    assert created.payload["parent_issue_id"] == parent_id
    assert [p["title"] for p in created.payload["phases"]] == ["复现", "修复"]
    assert [t["title"] for t in created.payload["tasks"]] == [
        "抓日志",
        "补失败用例",
        "重试幂等",
    ]

    detail = _call(
        world, "GET", f"/v1/issues/{created.payload['issue_key']}", token=token
    )
    assert detail.status == 200, detail.payload
    assert detail.payload["parent_issue_id"] == parent_id
    assert [p["title"] for p in detail.payload["phases"]] == ["复现", "修复"]
    assert [t["title"] for t in detail.payload["tasks"]] == [
        "抓日志",
        "补失败用例",
        "重试幂等",
    ]


def test_create_issue_rejects_parent_from_another_project(world):
    token = _token(world)
    world.add_project("prj-2")
    world.add_member("uid-r", "developer", project_id="prj-2")
    other = _call(
        world,
        "POST",
        "/v1/projects/prj-2/issues",
        token=token,
        body={"title": "别的项目"},
    )
    assert other.status == 201, other.payload

    bad = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=token,
        body={"title": "跨项目父子", "parent_issue_id": other.payload["issue_id"]},
    )
    assert bad.status == 400, bad.payload
    assert bad.payload["code"] == "invalid_argument"


def test_create_issue_rejects_bad_phases(world):
    token = _token(world)
    bad = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=token,
        body={"title": "坏阶段", "phases": [{"title": ""}]},
    )
    assert bad.status == 400, bad.payload
    assert bad.payload["code"] == "invalid_argument"


# ── #251 · content 公开读路径（写进去的正文必须读得出来）───────────────


def test_create_echoes_content_and_detail_returns_it(world):
    """创建 201 回显 content（与写入逐字一致）；两条详情路径都带 content。

    #251：``content`` 建单时可写、但详情/列表投影都不返回 —— 「写进去了读不出来」。
    判据钉在**真落库的那个字符串**上：写入 ≡ 201 回显 ≡ 详情（id / KEY / 短路径）。
    """
    token = _token(world)
    body_text = "## 背景\n导出按钮 500。\n- 复现：点一次就崩\n- 期望：回 200\n"
    created = _call(
        world, "POST", f"/v1/projects/{PRJ}/issues",
        token=token, body={"title": "导出崩溃", "content": body_text},
    )
    assert created.status == 201, created.payload
    assert created.payload["content"] == body_text

    by_id = _call(world, "GET", f"/v1/issues/{created.payload['issue_id']}", token=token)
    by_key = _call(world, "GET", f"/v1/issues/{created.payload['issue_key']}", token=token)
    _prefix, number = created.payload["issue_key"].rsplit("-", 1)
    short = _call(world, "GET", f"/v1/projects/{PRJ}/issues/{number}", token=token)
    assert by_id.status == by_key.status == short.status == 200
    assert by_id.payload["content"] == body_text
    assert by_key.payload["content"] == body_text
    assert short.payload["content"] == body_text

    row = world._conn.execute(
        "SELECT content FROM issues WHERE id = ?", (created.payload["issue_id"],)
    ).fetchone()
    assert row["content"] == body_text


def test_detail_content_is_empty_string_when_not_given(world):
    """没给 content ⇒ 详情**仍有** content 键，值是空串（不是缺键、不是 null）。"""
    token = _token(world)
    created = _call(
        world, "POST", f"/v1/projects/{PRJ}/issues",
        token=token, body={"title": "没正文"},
    )
    assert created.status == 201, created.payload
    assert created.payload["content"] == ""

    detail = _call(world, "GET", f"/v1/issues/{created.payload['issue_id']}", token=token)
    assert detail.status == 200, detail.payload
    assert "content" in detail.payload
    assert detail.payload["content"] == ""


def test_list_items_omit_content_but_detail_has_it(world):
    """列表是翻页投影 ⇒ 不带 content；同一个单的详情带正文（读得出来）。

    决定与理由写在 ``reads.list_issues`` docstring + 契约 Issue.content 说明里：
    一页默认 50 / 上限 200 条，正文无长度上限 ⇒ 列表带正文会把响应体按条数放大。
    """
    token = _token(world)
    long_text = "很长的需求正文" * 20
    created = _call(
        world, "POST", f"/v1/projects/{PRJ}/issues",
        token=token, body={"title": "有正文", "content": long_text},
    ).payload
    page = _call(world, "GET", f"/v1/projects/{PRJ}/issues", token=token)
    assert page.status == 200, page.payload
    items = page.payload["items"]
    assert [item["issue_id"] for item in items] == [created["issue_id"]]
    assert "content" not in items[0]

    detail = _call(world, "GET", f"/v1/issues/{created['issue_id']}", token=token)
    assert detail.status == 200
    assert detail.payload["content"] == long_text


def test_patch_content_shows_up_in_detail_read(world):
    """PATCH 改了正文 ⇒ 详情读回新正文（写侧行为不变，读侧跟着变）。"""
    token = _token(world)
    created = _call(
        world, "POST", f"/v1/projects/{PRJ}/issues",
        token=token, body={"title": "旧标题", "content": "旧正文"},
    ).payload
    patched = _call(
        world, "PATCH", f"/v1/issues/{created['issue_id']}",
        token=token, body={"content": "新正文"},
        headers={"Idempotency-Key": "K-251-content", "If-Match": '"rev=0"'},
    )
    assert patched.status == 200, patched.payload
    assert patched.payload["content"] == "新正文"

    detail = _call(world, "GET", f"/v1/issues/{created['issue_id']}", token=token)
    assert detail.status == 200
    assert detail.payload["content"] == "新正文"
