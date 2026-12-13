"""Issue 编辑（#43 改 title/content）+ type 可改（#47）—— 命令层与 HTTP 层同一套边界。

钉住的判据（每条都是「错了就会悄悄丢数据 / 悄悄放权」的那一类）：

1. ``title`` / ``content`` / ``type`` 各自可改；有变化 ⇒ ``revision + 1`` + 正确事件；
   编号（``issue_key``）与 ``domain_events`` 历史**不丢** —— 这是「编辑」而不是
   「删了重建」的唯一证据。
2. ``title`` 上限 **200** 字符，``create_issue`` 与 ``update_issue`` **同一口径**
   （200 过、201 拒）—— 不能让「创建接受、编辑拒绝」长出第二套标准。
3. 同值 ⇒ ``changed=false``：``revision`` 不涨、``updated_at`` 不动、不写事件。
4. 400 家族（**都在落库之前**）：未知字段 / 显式 ``null`` / 空 ``title`` /
   超长 ``title`` / 非法 ``type`` / ``type`` 变了却没 ``reason``。
5. 乐观锁：stale ``expected_revision`` ⇒ 409 ``version_conflict``。
6. 权限（2026-12-13 补充裁定）：**创建者本人可改**（reporter 也行），
   改别人的仍要 developer；非成员 / 不存在 / 已软删 ⇒ 404 同一口径。
7. HTTP 传输层：``Idempotency-Key`` 与 ``If-Match`` 两个头都必填，
   同一把幂等键重放不落第二条事件。
"""

from __future__ import annotations

import json
import sqlite3
import uuid

import pytest

import _flow_foundation_db as fx
from shepherd.flow import commands
from shepherd.flow import lifecycle_actions as flow_lifecycle
from shepherd.flow import subjects as flow_subjects


PRJ = "prj-edit"
OWNER = "human-h1"
DEV = "agent-dev"      # developer（能改任何人的）
REP = "agent-rep"      # reporter（只能改自己的）
OUT = "agent-out"      # 非本项目成员


def _cred(uid: str) -> flow_subjects.Credential:
    # ``authz_revision`` 必须与 ``bind_agent`` 默认签出的绑定版本（1）对齐 ——
    # 对不上就是「存量凭据」，五级判定会停在归属级（``authz_stale``），
    # 那是身份的问题，会盖住本用例要证的权限问题。
    return flow_subjects.Credential(
        uid=uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=OWNER
    )


def _acct(uid: str) -> flow_subjects.Account:
    return flow_subjects.Account(uid=uid, kind="agent", status="active", source="tool")


#: 编辑类事件（创建时的 ``issue.created`` 不算 —— 本文件关心的是「这次 PATCH 落了什么」）
EDIT_EVENTS = ("issue.updated", "issue.type_changed")


def _edit_events(conn: sqlite3.Connection, issue_id: str) -> list[sqlite3.Row]:
    placeholders = ", ".join("?" for _ in EDIT_EVENTS)
    return list(
        conn.execute(
            "SELECT action, payload_json, after_rev, request_id FROM domain_events "
            f"WHERE resource_type = 'issue' AND resource_id = ? "
            f"AND action IN ({placeholders}) ORDER BY id",
            (issue_id, *EDIT_EVENTS),
        ).fetchall()
    )


def _row(conn: sqlite3.Connection, issue_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
    assert row is not None
    return row


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """一个项目 + 三个主体（developer / reporter / 非成员）+ 一条 reporter 建的单。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
    path = tmp_path / "edit.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    for uid in (DEV, REP, OUT):
        fx.add_account(conn, uid, owner_uid=OWNER)
        fx.bind_agent(uid, OWNER)
    fx.add_account(conn, OWNER, kind="human")
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    fx.add_member(conn, REP, "reporter", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)

    # reporter 自己建的单（后续「改别人的」用例拿它做对照）
    mine = commands.create_story(
        _cred(REP),
        title="旧标题",
        content="旧正文",
        project_id=PRJ,
        path=str(path),
    )
    assert mine.ok, mine
    mine_id = mine.data["issue_id"]

    # developer 建的单（reporter 改它应当 403）
    theirs = commands.create_story(
        _cred(DEV),
        title="别人的标题",
        content="别人的正文",
        project_id=PRJ,
        path=str(path),
    )
    assert theirs.ok, theirs

    class W:
        db = str(path)
        conn: sqlite3.Connection
        rep_id = mine_id
        dev_id = theirs.data["issue_id"]

    # 类体里看不到外层局部变量（Python 作用域规则），属性在类外补
    W.conn = conn

    yield W
    conn.close()


# ── 命令层：改得动、涨版本、留编号、写对事件 ─────────────────────────────


def test_update_title_bumps_revision_and_keeps_key_and_history(world):
    before = _row(world.conn, world.rep_id)
    key = str(before["issue_key"] or "")
    old_rev = int(before["revision"] or 0)

    result = commands.update_issue(
        _cred(REP),
        issue_id=world.rep_id,
        title="新标题",
        reason="写错了",
        account=_acct(REP),
        path=world.db,
    )

    assert result.ok, result
    assert result.data["changed"] is True
    assert result.data["title"] == "新标题"
    assert result.data["content"] == "旧正文"          # 缺省 = 不改
    assert result.data["revision"] == old_rev + 1
    assert result.data["issue_id"] == world.rep_id    # 编号不变（不是新建的一条）
    assert result.data["issue_key"] == key            # 编号不变

    after = _row(world.conn, world.rep_id)
    assert str(after["title"]) == "新标题"
    assert str(after["user_id"]) == REP               # 创建者不变

    events = _edit_events(world.conn, world.rep_id)
    assert [str(e["action"]) for e in events] == ["issue.updated"]
    payload = json.loads(str(events[0]["payload_json"]))
    assert payload["fields_changed"] == ["title"]
    assert payload["old"]["title"] == "旧标题"
    assert payload["new"]["title"] == "新标题"
    assert payload["reason"] == "写错了"


def test_update_content_can_clear_with_empty_string(world):
    result = commands.update_issue(
        _cred(REP), issue_id=world.rep_id, content="", account=_acct(REP), path=world.db,
    )
    assert result.ok, result
    assert result.data["changed"] is True
    assert result.data["content"] == ""
    assert str(_row(world.conn, world.rep_id)["content"]) == ""


def test_update_type_requires_reason_and_writes_type_changed(world):
    missing = commands.update_issue(
        _cred(REP), issue_id=world.rep_id, type="bug", account=_acct(REP), path=world.db,
    )
    assert not missing.ok
    assert missing.http_status == 400
    # 顶层码 ``reason_required``（与 lifecycle 阶段迁移同一个码，不是 invalid_argument）
    assert missing.code == flow_lifecycle.CODE_REASON_REQUIRED
    # 被拒时**不落库**：类型还是 story，也没有事件
    assert str(_row(world.conn, world.rep_id)["type"]) == "story"
    assert _edit_events(world.conn, world.rep_id) == []

    ok = commands.update_issue(
        _cred(REP),
        issue_id=world.rep_id,
        type="bug",
        reason="其实是缺陷",
        account=_acct(REP),
        path=world.db,
    )
    assert ok.ok, ok
    assert ok.data["type"] == "bug"
    events = _edit_events(world.conn, world.rep_id)
    assert [str(e["action"]) for e in events] == ["issue.type_changed"]
    payload = json.loads(str(events[0]["payload_json"]))
    assert (payload["from"], payload["to"]) == ("story", "bug")
    assert payload["reason"] == "其实是缺陷"


def test_type_and_text_in_one_patch_write_two_events_at_same_revision(world):
    before = int(_row(world.conn, world.rep_id)["revision"] or 0)
    result = commands.update_issue(
        _cred(REP),
        issue_id=world.rep_id,
        title="新标题",
        content="新正文",
        type="bug",
        reason="整张单写错了",
        account=_acct(REP),
        path=world.db,
    )
    assert result.ok, result
    assert result.data["revision"] == before + 1
    events = _edit_events(world.conn, world.rep_id)
    assert [str(e["action"]) for e in events] == [
        "issue.type_changed",
        "issue.updated",
    ]
    # 两条事件描述的是**同一次**版本跃迁（before → before+1）
    assert {int(e["after_rev"] or 0) for e in events} == {before + 1}
    assert {str(e["request_id"]) for e in events} == {""}  # 命令层没带 request_id


def test_same_value_is_noop(world):
    before = _row(world.conn, world.rep_id)
    result = commands.update_issue(
        _cred(REP),
        issue_id=world.rep_id,
        title=str(before["title"]),
        content=str(before["content"]),
        type="story",
        account=_acct(REP),
        path=world.db,
    )
    assert result.ok, result
    assert result.data["changed"] is False
    assert result.data["revision"] == int(before["revision"] or 0)
    assert _edit_events(world.conn, world.rep_id) == []
    after = _row(world.conn, world.rep_id)
    assert int(after["revision"] or 0) == int(before["revision"] or 0)
    assert str(after["updated_at"]) == str(before["updated_at"])


# ── 400 家族：形状先于鉴权，且都不落库 ─────────────────────────────────


@pytest.mark.parametrize(
    "kwargs, reason",
    [
        ({"title": ""}, "title_required"),
        ({"title": "   "}, "title_required"),
        ({"title": "x" * 201}, "title_too_long"),
        ({"type": "epic"}, "invalid_type"),
    ],
)
def test_shape_rejections_carry_reason_and_write_nothing(world, kwargs, reason):
    before = _row(world.conn, world.rep_id)
    result = commands.update_issue(
        _cred(REP), issue_id=world.rep_id, account=_acct(REP), path=world.db, **kwargs
    )
    assert not result.ok
    assert result.http_status == 400
    assert result.data.get("reason") == reason
    if reason == "title_too_long":
        assert result.data.get("max_length") == 200
    after = _row(world.conn, world.rep_id)
    assert str(after["title"]) == str(before["title"])
    assert int(after["revision"] or 0) == int(before["revision"] or 0)
    assert _edit_events(world.conn, world.rep_id) == []


def test_title_limit_is_shared_with_create(world):
    exact = "题" * 200
    made = commands.create_story(
        _cred(REP), title=exact, project_id=PRJ, path=world.db
    )
    assert made.ok, made                      # 200 字符：创建接受

    edited = commands.update_issue(
        _cred(REP),
        issue_id=world.rep_id,
        title=exact,
        account=_acct(REP),
        path=world.db,
    )
    assert edited.ok, edited                  # 200 字符：编辑也接受

    too_long = "题" * 201
    rejected_create = commands.create_story(
        _cred(REP), title=too_long, project_id=PRJ, path=world.db
    )
    assert not rejected_create.ok
    assert rejected_create.data.get("reason") == "title_too_long"

    rejected_edit = commands.update_issue(
        _cred(REP),
        issue_id=world.rep_id,
        title=too_long,
        account=_acct(REP),
        path=world.db,
    )
    assert not rejected_edit.ok
    assert rejected_edit.data.get("reason") == "title_too_long"
    assert rejected_edit.data.get("max_length") == 200


@pytest.mark.parametrize("blank", ["", "   "])
def test_explicit_empty_type_is_rejected_not_downgraded_to_story(world, blank):
    """``type=""`` 不是「不改」，更不能被 ``normalize_type`` 静默归一成 story。

    对一条 bug 调 ``PATCH {"type": ""}`` 若能成功，等于**静默改判**（需求 ↔ 缺陷），
    违反「非法 type 400，不静默落 story」。空串 ⇒ 400 ``invalid_type``，
    库里仍是 bug、``revision`` 不变、没有编辑事件。
    """
    made = commands.create_issue(
        _cred(DEV), project_id=PRJ, title="导出按钮崩溃", type="bug", path=world.db,
    )
    assert made.ok, made
    bug_id = made.data["issue_id"]
    before = _row(world.conn, bug_id)
    assert str(before["type"]) == "bug"

    result = commands.update_issue(
        _cred(DEV),
        issue_id=bug_id,
        type=blank,
        reason="想改成需求",
        account=_acct(DEV),
        path=world.db,
    )
    assert not result.ok
    assert result.http_status == 400
    assert result.data.get("reason") == "invalid_type"

    after = _row(world.conn, bug_id)
    assert str(after["type"]) == "bug"                                  # 没被改判
    assert int(after["revision"] or 0) == int(before["revision"] or 0)   # 没涨版本
    assert _edit_events(world.conn, bug_id) == []                        # 没写事件


def test_missing_issue_and_soft_deleted_are_the_same_404(world):
    missing = commands.update_issue(
        _cred(REP), issue_id="story-nope", title="x", account=_acct(REP), path=world.db
    )
    assert not missing.ok
    assert missing.http_status == 404
    assert missing.code == commands.CODE_STORY_NOT_FOUND

    world.conn.execute(
        "UPDATE issues SET deleted_at_ms = 1 WHERE id = ?", (world.rep_id,)
    )
    world.conn.commit()
    deleted = commands.update_issue(
        _cred(REP), issue_id=world.rep_id, title="x", account=_acct(REP), path=world.db
    )
    assert not deleted.ok
    assert deleted.http_status == 404
    assert deleted.code == commands.CODE_STORY_NOT_FOUND
    assert str(_row(world.conn, world.rep_id)["title"]) == "旧标题"   # 没被改


def test_stale_expected_revision_conflicts(world):
    current = int(_row(world.conn, world.rep_id)["revision"] or 0)
    result = commands.update_issue(
        _cred(REP),
        issue_id=world.rep_id,
        title="并发改动",
        expected_revision=current + 7,
        account=_acct(REP),
        path=world.db,
    )
    assert not result.ok
    assert result.http_status == 409
    assert result.code == commands.CODE_VERSION_CONFLICT
    assert result.data.get("current_revision") == current
    assert str(_row(world.conn, world.rep_id)["title"]) == "旧标题"


# ── 权限：创建者并集（补充裁定）────────────────────────────────────────


def test_reporter_can_edit_own_issue(world):
    result = commands.update_issue(
        _cred(REP), issue_id=world.rep_id, title="自己的单自己改",
        account=_acct(REP), path=world.db,
    )
    assert result.ok, result
    assert result.data["changed"] is True


def test_reporter_cannot_edit_someone_elses_issue(world):
    result = commands.update_issue(
        _cred(REP), issue_id=world.dev_id, title="改别人的",
        account=_acct(REP), path=world.db,
    )
    assert not result.ok
    assert result.http_status == 403
    assert result.code == flow_subjects.CODE_FORBIDDEN_ROLE
    assert str(_row(world.conn, world.dev_id)["title"]) == "别人的标题"


def test_developer_can_edit_anyones_issue(world):
    result = commands.update_issue(
        _cred(DEV), issue_id=world.rep_id, title="developer 代改",
        account=_acct(DEV), path=world.db,
    )
    assert result.ok, result


def test_non_member_cannot_probe_existence(world):
    result = commands.update_issue(
        _cred(OUT), issue_id=world.rep_id, title="局外人",
        account=_acct(OUT), path=world.db,
    )
    assert not result.ok
    # 非成员与「不存在」同一口径：404 story_not_found（不泄露项目存在性）
    assert result.http_status == 404
    assert result.code == commands.CODE_STORY_NOT_FOUND
    assert str(_row(world.conn, world.rep_id)["title"]) == "旧标题"


def test_creator_union_does_not_bypass_credential_levels(world):
    # 无凭据：连「是不是创建者」都无从谈起 ⇒ 401 家族，不是「没有角色就放行」
    anonymous = commands.update_issue(
        None, issue_id=world.rep_id, title="匿名改单", path=world.db
    )
    assert not anonymous.ok
    assert anonymous.http_status in (401, 403)
    assert int(_row(world.conn, world.rep_id)["revision"] or 0) == 0


# ── 幂等：同一把键重放只落一次 ─────────────────────────────────────────


def test_idempotent_replay_writes_one_event(world):
    key = f"idem-{uuid.uuid4().hex}"
    first = commands.update_issue(
        _cred(REP),
        issue_id=world.rep_id,
        title="一次",
        idempotency_key=key,
        request_id="req-1",
        account=_acct(REP),
        path=world.db,
    )
    assert first.ok, first
    second = commands.update_issue(
        _cred(REP),
        issue_id=world.rep_id,
        title="一次",
        idempotency_key=key,
        request_id="req-2",
        account=_acct(REP),
        path=world.db,
    )
    assert second.ok, second
    assert second.data["revision"] == first.data["revision"]
    assert len(_edit_events(world.conn, world.rep_id)) == 1


# ── HTTP 层（传输判据 + 状态码 / ETag）───────────────────────────────


HTTP_PRJ = "prj-http"


def _http(world, method, target, *, token=None, body=None, headers=None):
    """打 app（绕开 socket），body 走 json 编码。"""
    merged = dict(headers or {})
    if token:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode()
    if body is not None:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


@pytest.fixture()
def api(tmp_path, monkeypatch):
    """一个项目 + developer / reporter / 别项目成员；单子由 reporter 创建。"""
    from _api_world import World

    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    w.add_project(HTTP_PRJ)
    w.add_project("prj-other")
    for uid in ("uid-dev", "uid-rep", "uid-out"):
        w.mint(uid, label=uid)
        w.add_account(uid, owner_uid=f"{uid}-owner")
    w.add_member("uid-dev", "developer", project_id=HTTP_PRJ)
    w.add_member("uid-rep", "reporter", project_id=HTTP_PRJ)
    w.add_member("uid-out", "developer", project_id="prj-other")

    tokens = {}
    for uid in ("uid-dev", "uid-rep", "uid-out"):
        # 已 mint 过 ⇒ 再铸一把拿 token（同 uid 多把钥匙合法）
        tokens[uid] = w.mint(uid, label=f"{uid}-2")

    made = _http(
        w, "POST", f"/v1/projects/{HTTP_PRJ}/issues",
        token=tokens["uid-rep"], body={"title": "旧标题", "content": "旧正文"},
    )
    assert made.status == 201, made.payload

    class A:
        world: object
        tokens: dict[str, str]
        issue_id: str
        revision: int
        etag: str

    # 类体看不到外层局部变量（Python 作用域规则），属性在类外补
    A.world = w
    A.tokens = tokens
    A.issue_id = made.payload["issue_id"]
    A.etag = made.headers.get("ETag") or '"rev=0"'
    A.revision = int(A.etag.strip('"').split("=")[-1])

    yield A
    w.close()


def _headers(etag: str = "", key: str = "idem-http-1") -> dict[str, str]:
    headers = {}
    if key:
        headers["Idempotency-Key"] = key
    if etag:
        headers["If-Match"] = etag
    return headers


def test_http_patch_requires_idempotency_key(api):
    got = _http(
        api.world, "PATCH", f"/v1/issues/{api.issue_id}",
        token=api.tokens["uid-rep"], body={"title": "x"},
        headers={"If-Match": api.etag},
    )
    assert got.status == 400, got.payload
    assert got.payload["code"] == "invalid_argument"
    assert got.payload["details"]["reason"] == "idempotency_key_required"


def test_http_patch_requires_if_match(api):
    got = _http(
        api.world, "PATCH", f"/v1/issues/{api.issue_id}",
        token=api.tokens["uid-rep"], body={"title": "x"},
        headers=_headers(key="K1"),
    )
    assert got.status == 400, got.payload
    assert got.payload["details"]["reason"] == "if_match_required"


def test_http_patch_rejects_malformed_if_match(api):
    got = _http(
        api.world, "PATCH", f"/v1/issues/{api.issue_id}",
        token=api.tokens["uid-rep"], body={"title": "x"},
        headers=_headers(etag="rev=abc"),
    )
    assert got.status == 400, got.payload
    assert got.payload["details"]["reason"] == "if_match_invalid"


@pytest.mark.parametrize(
    "body, reason",
    [
        ({"title": "x", "status": "done"}, "unknown_body_field"),
        ({"title": None}, "null_not_allowed"),
        ({"content": None}, "null_not_allowed"),
        ({"type": None}, "null_not_allowed"),
        ({"reason": None}, "null_not_allowed"),
    ],
)
def test_http_patch_body_whitelist_and_null(api, body, reason):
    got = _http(
        api.world, "PATCH", f"/v1/issues/{api.issue_id}",
        token=api.tokens["uid-rep"], body=body,
        headers=_headers(etag=api.etag, key=f"K-{reason}"),
    )
    assert got.status == 400, got.payload
    assert got.payload["code"] == "invalid_argument"
    assert got.payload["details"]["reason"] == reason
    # 被拒时没动过：还是原版本
    detail = _http(
        api.world, "GET", f"/v1/issues/{api.issue_id}", token=api.tokens["uid-rep"]
    )
    assert int(detail.payload["revision"]) == api.revision


def test_http_patch_success_then_same_value_noop(api):
    first = _http(
        api.world, "PATCH", f"/v1/issues/{api.issue_id}",
        token=api.tokens["uid-rep"], body={"title": "新标题", "reason": "写错了"},
        headers=_headers(etag=api.etag, key="K-ok"),
    )
    assert first.status == 200, first.payload
    assert first.payload["changed"] is True
    assert first.payload["title"] == "新标题"
    assert first.payload["content"] == "旧正文"
    assert first.payload["revision"] == api.revision + 1
    assert first.headers.get("ETag") == f'"rev={api.revision + 1}"'

    again = _http(
        api.world, "PATCH", f"/v1/issues/{api.issue_id}",
        token=api.tokens["uid-rep"], body={"title": "新标题"},
        headers=_headers(etag=f'"rev={api.revision + 1}"', key="K-same"),
    )
    assert again.status == 200, again.payload
    assert again.payload["changed"] is False
    assert again.payload["revision"] == api.revision + 1


def test_http_patch_stale_if_match_is_409(api):
    got = _http(
        api.world, "PATCH", f"/v1/issues/{api.issue_id}",
        token=api.tokens["uid-rep"], body={"title": "抢跑"},
        headers=_headers(etag=f'"rev={api.revision + 5}"', key="K-stale"),
    )
    assert got.status == 409, got.payload
    assert got.payload["code"] == "version_conflict"
    assert got.payload["details"]["current_revision"] == api.revision


def test_http_patch_reporter_edits_own_but_not_others(api):
    own = _http(
        api.world, "PATCH", f"/v1/issues/{api.issue_id}",
        token=api.tokens["uid-rep"], body={"content": "自己的单自己改"},
        headers=_headers(etag=api.etag, key="K-own"),
    )
    assert own.status == 200, own.payload

    theirs = _http(
        api.world, "POST", f"/v1/projects/{HTTP_PRJ}/issues",
        token=api.tokens["uid-dev"], body={"title": "dev 的单"},
    )
    assert theirs.status == 201, theirs.payload
    # 旧 ETag 已过期 ⇒ 先取新版本
    theirs_etag = theirs.headers.get("ETag") or '"rev=0"'
    blocked = _http(
        api.world, "PATCH", f"/v1/issues/{theirs.payload['issue_id']}",
        token=api.tokens["uid-rep"], body={"title": "改别人的"},
        headers=_headers(etag=theirs_etag, key="K-theirs"),
    )
    assert blocked.status == 403, blocked.payload
    assert blocked.payload["code"] == "forbidden_role"
    # developer 改则放行
    allowed = _http(
        api.world, "PATCH", f"/v1/issues/{theirs.payload['issue_id']}",
        token=api.tokens["uid-dev"], body={"title": "dev 自己改"},
        headers=_headers(etag=theirs_etag, key="K-theirs-dev"),
    )
    assert allowed.status == 200, allowed.payload


def test_http_patch_missing_and_non_member_are_404(api):
    missing = _http(
        api.world, "PATCH", "/v1/issues/story-missing",
        token=api.tokens["uid-dev"], body={"title": "x"},
        headers=_headers(etag='"rev=0"', key="K-missing"),
    )
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "story_not_found"

    outsider = _http(
        api.world, "PATCH", f"/v1/issues/{api.issue_id}",
        token=api.tokens["uid-out"], body={"title": "局外人"},
        headers=_headers(etag=api.etag, key="K-out"),
    )
    assert outsider.status == 404, outsider.payload
    assert outsider.payload["code"] == "story_not_found"


def test_http_patch_type_change_needs_reason(api):
    got = _http(
        api.world, "PATCH", f"/v1/issues/{api.issue_id}",
        token=api.tokens["uid-rep"], body={"type": "bug"},
        headers=_headers(etag=api.etag, key="K-type"),
    )
    assert got.status == 400, got.payload
    assert got.payload["code"] == "reason_required"

    ok = _http(
        api.world, "PATCH", f"/v1/issues/{api.issue_id}",
        token=api.tokens["uid-rep"], body={"type": "bug", "reason": "其实是缺陷"},
        headers=_headers(etag=api.etag, key="K-type-ok"),
    )
    assert ok.status == 200, ok.payload
    assert ok.payload["type"] == "bug"


def test_http_patch_empty_type_is_400_and_does_not_rejudge(api):
    """传输层同样钉住：``{"type": ""}`` ⇒ 400 ``invalid_type``（不是「不改」，
    更不是 story），库里 type / revision 都不动。"""
    to_bug = _http(
        api.world, "PATCH", f"/v1/issues/{api.issue_id}",
        token=api.tokens["uid-rep"], body={"type": "bug", "reason": "其实是缺陷"},
        headers=_headers(etag=api.etag, key="K-empty-type-setup"),
    )
    assert to_bug.status == 200, to_bug.payload
    revision = int(to_bug.payload["revision"])

    got = _http(
        api.world, "PATCH", f"/v1/issues/{api.issue_id}",
        token=api.tokens["uid-rep"], body={"type": "  "},
        headers=_headers(etag=f'"rev={revision}"', key="K-empty-type"),
    )
    assert got.status == 400, got.payload
    assert got.payload["code"] == "invalid_argument"
    assert got.payload["details"]["reason"] == "invalid_type"

    after = _http(api.world, "GET", f"/v1/issues/{api.issue_id}", token=api.tokens["uid-rep"])
    assert after.payload["type"] == "bug"                        # 没被改判成 story
    assert int(after.payload["revision"]) == revision            # 没涨版本
