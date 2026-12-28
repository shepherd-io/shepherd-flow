"""``parent_issue_id`` 重挂（PATCH）与列表过滤（GET）—— 0.7.3 · #268。

#268 的事实：``parent_issue_id`` 自建单起就能写，但**改不了也查不了** ——
``create_issue`` 收它、``update_issue`` 不收、``GET /v1/projects/{id}/issues`` 不能按它过滤
⇒ 这个字段是一次性批注（写一次，之后再也读不回来）。本文件钉死的判据：

1. **能挂、能清、能换**：``PATCH`` / ``update_issue`` 的 ``parent_issue_id`` 缺省 = 不改；
   **空串 = 清回顶层**；非空 = 挂到该父项（内部 id 或 ``KEY-123``，落库/回复/事件都是
   **规范化内部 id**）。有变化 ⇒ ``revision + 1`` + ``issue.parent_changed``（from / to /
   reason / actor；清空时 to 为空串）；同值 ⇒ ``changed=false``（不涨 revision、不写事件）。
2. **与创建同一套校验**：父项不存在 / 已软删 ⇒ 400 ``invalid_argument``
   （``details.reason=parent_issue_id_not_found``，文案与创建逐字一致）；父项在别的项目
   ⇒ 400（``parent_issue_id_other_project``）；不落库、不写事件、不涨 revision。
3. **明显非法关系**（现有模型只有 ``issues.parent_issue_id`` 一列，没有树约束）：
   指向自己 ⇒ 400 ``parent_issue_id_self``；指向自己的后代（多跳成环）
   ⇒ 400 ``parent_issue_id_cycle``。
4. **列表过滤**：``GET /v1/projects/{projectId}/issues?parent_issue_id=<id>`` 精确匹配
   ``issues.parent_issue_id``；空值 = 不过滤；未知 / 跨项目 id ⇒ 空页（不 404）；条件进
   cursor scope（``:parent=``）⇒ 换过滤条件旧游标 400 ``invalid_cursor``；为空时
   scope 字符串一字不改（旧游标继续有效）；参数是**端点级**白名单（别的列表不吞它）。
5. **传输层**：``parent_issue_id`` 进 PATCH 的 body 白名单；显式 ``null`` ⇒ 400
   ``null_not_allowed``（清空用空串，与 content / 责任槽位 / 业务线同一约定）。

定向测试（不跑全量、不起网关、不碰生产库）。
"""

from __future__ import annotations

import json
import sqlite3

import _flow_foundation_db as fx
import pytest

from shepherd.flow import commands
from shepherd.flow import subjects as flow_subjects

PRJ = "prj-parent"
OTHER_PRJ = "prj-alt"
OWNER = "human-h1"
DEV = "agent-dev"
REP = "agent-rep"

#: 本条命令的审计事件（创建时的 ``story.created`` 不算）
PARENT_EVENT = "issue.parent_changed"


def _cred(uid: str) -> flow_subjects.Credential:
    return flow_subjects.Credential(
        uid=uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=OWNER
    )


def _acct(uid: str) -> flow_subjects.Account:
    return flow_subjects.Account(uid=uid, kind="agent", status="active", source="tool")


class World:
    """命令层世界：一个项目 + 一个别的项目 + developer / reporter。"""

    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path

    def create(self, uid: str = REP, *, project_id: str = PRJ, **kwargs):
        return commands.create_issue(
            _cred(uid),
            project_id=project_id,
            title=kwargs.pop("title", "工作项"),
            content="c",
            path=self.path,
            **kwargs,
        )

    def issue(self, issue_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        assert row is not None, issue_id
        return row

    def parent_of(self, issue_id: str) -> str:
        return str(self.issue(issue_id)["parent_issue_id"] or "")

    def revision_of(self, issue_id: str) -> int:
        return int(self.issue(issue_id)["revision"] or 0)

    def events(self, issue_id: str, action: str = PARENT_EVENT) -> list[dict]:
        rows = self.conn.execute(
            "SELECT payload_json, after_rev FROM domain_events WHERE resource_type = 'issue'"
            " AND resource_id = ? AND action = ? ORDER BY id",
            (issue_id, action),
        ).fetchall()
        return [json.loads(str(r[0])) for r in rows]


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
    path = tmp_path / "parent.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_project(conn, OTHER_PRJ)
    for uid in (DEV, REP):
        fx.add_account(conn, uid, owner_uid=OWNER)
        fx.bind_agent(uid, OWNER)
    fx.add_account(conn, OWNER, kind="human")
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    fx.add_member(conn, REP, "reporter", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    fx.add_member(conn, DEV, "developer", project_id=OTHER_PRJ)
    try:
        yield World(conn, str(path))
    finally:
        conn.close()


def _patch(world: World, issue_id: str, uid: str = DEV, **kwargs):
    return commands.update_issue(
        _cred(uid), issue_id=issue_id, account=_acct(uid), path=world.path, **kwargs
    )


# ══════════════════════════════════════════════════════════════════════════
# 1 · 命令层：挂 / 清 / 换 / 同值
# ══════════════════════════════════════════════════════════════════════════


def test_set_parent_writes_column_event_and_bumps_revision(world: World):
    parent_id = world.create(title="支付失败").data["issue_id"]
    child_id = world.create(title="支付回调重试", type="bug").data["issue_id"]
    before = world.revision_of(child_id)
    assert world.parent_of(child_id) == ""

    result = _patch(world, child_id, parent_issue_id=parent_id, reason="挂回原需求")
    assert result.ok, result.to_dict()
    assert result.data["changed"] is True
    assert result.data["parent_issue_id"] == parent_id
    assert result.data["revision"] == before + 1

    assert world.parent_of(child_id) == parent_id
    assert world.revision_of(child_id) == before + 1

    events = world.events(child_id)
    assert len(events) == 1
    assert events[0]["from"] == ""
    assert events[0]["to"] == parent_id
    assert events[0]["reason"] == "挂回原需求"
    assert events[0]["actor"] == DEV


def test_set_parent_accepts_issue_key_and_stores_internal_id(world: World):
    parent = world.create(title="需求").data
    child_id = world.create(title="缺陷", type="bug").data["issue_id"]

    result = _patch(world, child_id, parent_issue_id=parent["issue_key"])
    assert result.ok, result.to_dict()
    # 入参是 KEY-123，落库 / 回显 / 事件都是规范化内部 id（与 create 同一口径）
    assert result.data["parent_issue_id"] == parent["issue_id"]
    assert world.parent_of(child_id) == parent["issue_id"]
    assert world.events(child_id)[0]["to"] == parent["issue_id"]


def test_same_parent_is_noop(world: World):
    parent = world.create(title="需求").data
    child_id = world.create(title="缺陷", type="bug").data["issue_id"]
    assert _patch(world, child_id, parent_issue_id=parent["issue_id"]).ok
    rev = world.revision_of(child_id)

    for value in (parent["issue_id"], parent["issue_key"]):
        result = _patch(world, child_id, parent_issue_id=value)
        assert result.ok, result.to_dict()
        assert result.data["changed"] is False
        assert result.data["revision"] == rev
        assert result.data["parent_issue_id"] == parent["issue_id"]
    assert len(world.events(child_id)) == 1          # 还是只有第一次那条
    assert world.revision_of(child_id) == rev


def test_empty_string_clears_parent_and_emits_old_new(world: World):
    parent_id = world.create(title="需求").data["issue_id"]
    child_id = world.create(title="缺陷", type="bug").data["issue_id"]
    assert _patch(world, child_id, parent_issue_id=parent_id).ok
    rev = world.revision_of(child_id)

    cleared = _patch(world, child_id, parent_issue_id="", reason="挂错了，回到顶层")
    assert cleared.ok, cleared.to_dict()
    assert cleared.data["changed"] is True
    assert cleared.data["parent_issue_id"] == ""
    assert cleared.data["revision"] == rev + 1
    assert world.parent_of(child_id) == ""

    events = world.events(child_id)
    assert len(events) == 2
    assert (events[1]["from"], events[1]["to"]) == (parent_id, "")
    assert events[1]["reason"] == "挂错了，回到顶层"

    # 已经是顶层再清一次 ⇒ 同值 no-op
    again = _patch(world, child_id, parent_issue_id="")
    assert again.ok and again.data["changed"] is False
    assert len(world.events(child_id)) == 2


def test_omitting_parent_leaves_column_untouched(world: World):
    parent_id = world.create(title="需求").data["issue_id"]
    child_id = world.create(title="缺陷", type="bug").data["issue_id"]
    assert _patch(world, child_id, parent_issue_id=parent_id).ok

    result = _patch(world, child_id, title="改个标题")
    assert result.ok, result.to_dict()
    assert result.data["parent_issue_id"] == parent_id
    assert world.parent_of(child_id) == parent_id
    assert len(world.events(child_id)) == 1


def test_parent_change_shares_one_revision_with_title(world: World):
    parent_id = world.create(title="需求").data["issue_id"]
    child_id = world.create(title="缺陷", type="bug").data["issue_id"]
    rev = world.revision_of(child_id)

    result = _patch(world, child_id, title="新标题", parent_issue_id=parent_id, reason="一起改")
    assert result.ok, result.to_dict()
    assert result.data["revision"] == rev + 1
    assert world.revision_of(child_id) == rev + 1

    rows = world.conn.execute(
        "SELECT action, after_rev FROM domain_events WHERE resource_type = 'issue'"
        " AND resource_id = ? AND action IN ('issue.updated', ?) ORDER BY id",
        (child_id, PARENT_EVENT),
    ).fetchall()
    assert [(str(r[0]), int(r[1])) for r in rows] == [
        ("issue.updated", rev + 1),
        (PARENT_EVENT, rev + 1),
    ]


# ══════════════════════════════════════════════════════════════════════════
# 2 · 非法父项（与创建同一套校验 + 自引用 / 成环）
# ══════════════════════════════════════════════════════════════════════════


def test_self_parent_is_rejected(world: World):
    issue_id = world.create(title="单").data["issue_id"]
    rev = world.revision_of(issue_id)

    result = _patch(world, issue_id, parent_issue_id=issue_id)
    assert not result.ok
    assert result.http_status == 400
    assert result.code == "invalid_argument"
    assert result.data["reason"] == "parent_issue_id_self"
    assert result.data["field"] == "parent_issue_id"
    # 什么都没落：仍是顶层、版本不动、没有事件
    assert world.parent_of(issue_id) == ""
    assert world.revision_of(issue_id) == rev
    assert world.events(issue_id) == []


def test_parent_cycle_multi_hop_is_rejected(world: World):
    """G ← P ← C；把 G 挂到 C 上会让祖先链成环（要走过 2 跳才看得见）。"""
    grand_id = world.create(title="祖父").data["issue_id"]
    parent_id = world.create(title="父", type="bug", parent_issue_id=grand_id).data["issue_id"]
    child_id = world.create(title="子", type="bug", parent_issue_id=parent_id).data["issue_id"]

    result = _patch(world, grand_id, parent_issue_id=child_id)
    assert not result.ok, result.to_dict()
    assert result.http_status == 400
    assert result.code == "invalid_argument"
    assert result.data["reason"] == "parent_issue_id_cycle"
    assert result.data["field"] == "parent_issue_id"
    assert world.parent_of(grand_id) == ""
    assert world.events(grand_id) == []

    # 直接挂到儿子也一样拒（一跳）
    direct = _patch(world, grand_id, parent_issue_id=parent_id)
    assert not direct.ok and direct.data["reason"] == "parent_issue_id_cycle"

    # 反向对照：把子挂到祖父上不是环（祖先 → 后代方向合法），要能过
    ok = _patch(world, child_id, parent_issue_id=grand_id)
    assert ok.ok, ok.to_dict()
    assert world.parent_of(child_id) == grand_id


def test_unknown_parent_is_400_with_create_message(world: World):
    issue_id = world.create(title="单").data["issue_id"]
    result = _patch(world, issue_id, parent_issue_id="story-nope")
    assert not result.ok
    assert result.http_status == 400
    assert result.code == "invalid_argument"
    assert result.data["reason"] == "parent_issue_id_not_found"
    assert result.data["message"].startswith("parent_issue_id 不存在：")

    # 与创建同一文案 / 同一码（判据同源）
    created = world.create(title="另一单", parent_issue_id="story-nope")
    assert not created.ok
    assert created.http_status == result.http_status
    assert created.code == result.code
    assert created.data["reason"] == result.data["reason"]
    assert created.data["message"] == result.data["message"]


def test_other_project_parent_is_rejected(world: World):
    issue_id = world.create(title="单").data["issue_id"]
    foreign = world.create(uid=DEV, project_id=OTHER_PRJ, title="别的项目").data["issue_id"]

    result = _patch(world, issue_id, parent_issue_id=foreign)
    assert not result.ok
    assert result.http_status == 400
    assert result.code == "invalid_argument"
    assert result.data["reason"] == "parent_issue_id_other_project"
    assert result.data["message"] == "parent_issue_id 必须属于同一项目"
    assert world.parent_of(issue_id) == ""

    created = world.create(title="另一单", parent_issue_id=foreign)
    assert not created.ok and created.data["reason"] == result.data["reason"]


def test_soft_deleted_parent_is_not_found(world: World):
    parent_id = world.create(title="已删").data["issue_id"]
    world.conn.execute("UPDATE issues SET deleted_at_ms = 1 WHERE id = ?", (parent_id,))
    world.conn.commit()
    child_id = world.create(title="缺陷", type="bug").data["issue_id"]

    result = _patch(world, child_id, parent_issue_id=parent_id)
    assert not result.ok
    assert result.http_status == 400
    assert result.code == "invalid_argument"
    assert result.data["reason"] == "parent_issue_id_not_found"


def test_reporter_cannot_reparent_someone_elses_issue(world: World):
    """重挂走的是同一条 ``issue:update`` 权限：reporter 只能改自己创建的单。"""
    parent_id = world.create(uid=DEV, title="需求").data["issue_id"]
    theirs = world.create(uid=DEV, title="别人的单").data["issue_id"]

    result = _patch(world, theirs, uid=REP, parent_issue_id=parent_id)
    assert not result.ok
    assert result.http_status == 403
    assert world.parent_of(theirs) == ""


# ══════════════════════════════════════════════════════════════════════════
# 3 · HTTP 层：白名单 / null 约定 / 回显 / 列表过滤 / 游标 scope
# ══════════════════════════════════════════════════════════════════════════


HTTP_PRJ = "prj-parent-http"


def _http(world, method, target, *, token=None, body=None, headers=None):
    merged = dict(headers or {})
    if token:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode()
    if body is not None:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


@pytest.fixture()
def api(tmp_path, monkeypatch):
    from _api_world import World as ApiWorld

    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = ApiWorld(tmp_path)
    w.add_project(HTTP_PRJ)
    w.add_project("prj-parent-other")
    for uid in ("uid-dev", "uid-rep"):
        w.mint(uid, label=uid)
        w.add_account(uid, owner_uid=f"{uid}-owner")
        w.add_member(uid, "developer", project_id=HTTP_PRJ)
    tokens = {uid: w.mint(uid, label=f"{uid}-2") for uid in ("uid-dev", "uid-rep")}

    class A:
        world: object
        tokens: dict

    A.world = w
    A.tokens = tokens
    try:
        yield A
    finally:
        w.close()


def _mk_issue(api, token: str, **body):
    made = _http(
        api.world, "POST", f"/v1/projects/{HTTP_PRJ}/issues", token=token, body=body
    )
    assert made.status == 201, made.payload
    return made


def _rev_headers(api, token: str, issue_id: str, key: str) -> dict[str, str]:
    detail = _http(api.world, "GET", f"/v1/issues/{issue_id}", token=token)
    assert detail.status == 200, detail.payload
    return {
        "If-Match": f'"rev={detail.payload["revision"]}"',
        "Idempotency-Key": key,
    }


def test_http_patch_sets_then_clears_parent(api):
    token = api.tokens["uid-dev"]
    parent = _mk_issue(api, token, title="需求").payload
    child = _mk_issue(api, token, title="缺陷", type="bug").payload

    set_res = _http(
        api.world, "PATCH", f"/v1/issues/{child['issue_id']}",
        token=token,
        body={"parent_issue_id": parent["issue_id"], "reason": "挂回需求"},
        headers=_rev_headers(api, token, child["issue_id"], "K-set"),
    )
    assert set_res.status == 200, set_res.payload
    assert set_res.payload["parent_issue_id"] == parent["issue_id"]
    assert set_res.payload["changed"] is True
    assert set_res.payload["revision"] == 1

    detail = _http(api.world, "GET", f"/v1/issues/{child['issue_id']}", token=token)
    assert detail.status == 200, detail.payload
    assert detail.payload["parent_issue_id"] == parent["issue_id"]

    clear_res = _http(
        api.world, "PATCH", f"/v1/issues/{child['issue_id']}",
        token=token,
        body={"parent_issue_id": ""},
        headers=_rev_headers(api, token, child["issue_id"], "K-clear"),
    )
    assert clear_res.status == 200, clear_res.payload
    assert clear_res.payload["parent_issue_id"] == ""
    assert clear_res.payload["changed"] is True

    detail = _http(api.world, "GET", f"/v1/issues/{child['issue_id']}", token=token)
    assert detail.payload["parent_issue_id"] == ""


def test_http_patch_parent_null_is_rejected(api):
    token = api.tokens["uid-dev"]
    parent = _mk_issue(api, token, title="需求").payload
    child = _mk_issue(api, token, title="缺陷", type="bug").payload

    got = _http(
        api.world, "PATCH", f"/v1/issues/{child['issue_id']}",
        token=token,
        body={"parent_issue_id": None},
        headers=_rev_headers(api, token, child["issue_id"], "K-null"),
    )
    assert got.status == 400, got.payload
    assert got.payload["code"] == "invalid_argument"
    assert got.payload["details"]["reason"] == "null_not_allowed"
    assert got.payload["details"]["field"] == "parent_issue_id"

    # 被拒时没动过：仍是顶层、版本不动
    detail = _http(api.world, "GET", f"/v1/issues/{child['issue_id']}", token=token)
    assert detail.payload["parent_issue_id"] == ""
    assert int(detail.payload["revision"]) == 0
    assert parent["issue_id"] != detail.payload["parent_issue_id"]


def test_http_patch_parent_self_and_unknown_are_400(api):
    token = api.tokens["uid-dev"]
    issue = _mk_issue(api, token, title="单").payload

    for value, reason in (
        (issue["issue_id"], "parent_issue_id_self"),
        ("story-nope", "parent_issue_id_not_found"),
    ):
        got = _http(
            api.world, "PATCH", f"/v1/issues/{issue['issue_id']}",
            token=token,
            body={"parent_issue_id": value},
            headers=_rev_headers(api, token, issue["issue_id"], f"K-{reason}"),
        )
        assert got.status == 400, got.payload
        assert got.payload["code"] == "invalid_argument"
        assert got.payload["details"]["reason"] == reason
        assert got.payload["details"]["field"] == "parent_issue_id"


def test_issue_list_parent_filter_and_cursor_scope(api):
    token = api.tokens["uid-dev"]
    parent = _mk_issue(api, token, title="父需求").payload["issue_id"]
    other_parent = _mk_issue(api, token, title="另一个父需求").payload["issue_id"]
    children = []
    for idx in range(3):
        children.append(
            _mk_issue(
                api, token, title=f"子 {idx}", type="bug", parent_issue_id=parent
            ).payload["issue_id"]
        )
    other_child = _mk_issue(
        api, token, title="别的子", type="bug", parent_issue_id=other_parent
    ).payload["issue_id"]

    listed = _http(api.world, "GET", f"/v1/projects/{HTTP_PRJ}/issues?parent_issue_id={parent}", token=token)
    assert listed.status == 200, listed.payload
    assert {i["issue_id"] for i in listed.payload["items"]} == set(children)
    assert all(i["parent_issue_id"] == parent for i in listed.payload["items"])
    assert other_child not in {i["issue_id"] for i in listed.payload["items"]}

    # 空值 = 不过滤（顶层与所有孩子都在）
    empty = _http(api.world, "GET", f"/v1/projects/{HTTP_PRJ}/issues?parent_issue_id=", token=token)
    assert empty.status == 200, empty.payload
    assert {parent, other_parent, other_child, *children} <= {
        i["issue_id"] for i in empty.payload["items"]
    }

    # 未知 / 别的项目的 id ⇒ 空页（不 404）
    unknown = _http(
        api.world, "GET", f"/v1/projects/{HTTP_PRJ}/issues?parent_issue_id=story-nope", token=token
    )
    assert unknown.status == 200, unknown.payload
    assert unknown.payload["items"] == []

    # 同过滤翻页：两页并集 == 三个孩子，不重不漏
    page1 = _http(
        api.world, "GET", f"/v1/projects/{HTTP_PRJ}/issues?parent_issue_id={parent}&limit=2", token=token
    )
    assert page1.status == 200, page1.payload
    cursor = page1.payload["next_cursor"]
    assert cursor and len(page1.payload["items"]) == 2
    page2 = _http(
        api.world,
        "GET",
        f"/v1/projects/{HTTP_PRJ}/issues?parent_issue_id={parent}&limit=2&cursor={cursor}",
        token=token,
    )
    assert page2.status == 200, page2.payload
    assert len(page2.payload["items"]) == 1
    assert {i["issue_id"] for i in page1.payload["items"]} | {
        i["issue_id"] for i in page2.payload["items"]
    } == set(children)

    # 换过滤条件（去掉 / 换另一个父项）⇒ 旧游标 400 invalid_cursor（条件进了 scope）
    dropped = _http(api.world, "GET", f"/v1/projects/{HTTP_PRJ}/issues?limit=2&cursor={cursor}", token=token)
    assert dropped.status == 400, dropped.payload
    assert dropped.payload["code"] == "invalid_cursor"

    swapped = _http(
        api.world,
        "GET",
        f"/v1/projects/{HTTP_PRJ}/issues?parent_issue_id={other_parent}&limit=2&cursor={cursor}",
        token=token,
    )
    assert swapped.status == 400, swapped.payload
    assert swapped.payload["code"] == "invalid_cursor"

    # 不带过滤的游标照旧有效（scope 字符串一字不改）
    plain1 = _http(api.world, "GET", f"/v1/projects/{HTTP_PRJ}/issues?limit=2", token=token)
    assert plain1.status == 200 and plain1.payload["next_cursor"]
    plain2 = _http(
        api.world,
        "GET",
        f"/v1/projects/{HTTP_PRJ}/issues?limit=2&cursor={plain1.payload['next_cursor']}",
        token=token,
    )
    assert plain2.status == 200, plain2.payload
    assert len(plain2.payload["items"]) >= 1

    # 与 status 过滤组合
    combo = _http(
        api.world,
        "GET",
        f"/v1/projects/{HTTP_PRJ}/issues?parent_issue_id={parent}&status=open",
        token=token,
    )
    assert combo.status == 200 and len(combo.payload["items"]) == 3


def test_parent_filter_is_endpoint_scoped_not_shared(api):
    """``parent_issue_id`` 只属于 Issue 列表：别的列表（项目 / 成员）不静默吞它。"""
    token = api.tokens["uid-dev"]
    for target in (
        "/v1/projects?parent_issue_id=story-1",
        f"/v1/projects/{HTTP_PRJ}/members?parent_issue_id=story-1",
    ):
        got = _http(api.world, "GET", target, token=token)
        assert got.status == 400, (target, got.payload)
        assert got.payload["code"] == "invalid_argument"
        assert got.payload["details"]["param"] == "parent_issue_id"
