"""0.7.2 · #425 · 项目范围身份枚举（``GET /v1/projects/{projectId}/identities``，HTTP 路由级）。

真源：``docs/contracts/api-v1.yaml``（``/v1/projects/{projectId}/identities`` /
``ProjectIdentity`` / ``ProjectIdentityPage``）、``docs/design/account-identity.md``
（集合读面与授权边界）、``docs/design/access-and-membership.md`` §三.

断言逐条：

1. **成员列表分页 / 稳定游标**：以 ``project_members`` 既有 keyset（``granted_at_ms, id``）
   为主游标，逐页翻完 = 有效成员全集（无重复、无漏行），``next_cursor`` 走完为 ``null``；
   每项 = 与 ``GET /v1/identities/{uid}`` 同形状的投影（含可见 ``attributes``）+
   ``project_role``；**不返回** ``last_seen_at``。
2. **``kind`` / ``status`` 过滤**：过滤在投影上判，翻页不重复不漏行；``kind`` 只认
   ``human`` / ``agent``（``app`` 等 400 ``invalid_kind``），``status`` 只认 identity
   账本合法枚举（``active`` / ``disabled``，其余 400 ``invalid_status``）；空值 = 不过滤。
3. **扫描有上限**：过滤命中率低时页可不足 ``limit``（可为空）且带 ``next_cursor``，
   下一页从上次最后一条已检查成员行之后继续；单次请求绝不无界续扫。
4. **权限 = ``project:read``**：非成员 / 项目不存在 ⇒ 404 ``project_not_found``，
   两者响应逐字相同（不泄露存在性）；跨项目严格隔离。
5. **已撤销成员不出现**；游标派生的跨项目 / 跨主体 / 换过滤复用 ⇒ 400 ``invalid_cursor``。
6. **未知参数 / ``offset`` / 重复参数 / 身份自报参数** ⇒ 400。
7. **``attributes`` 可见性复用**（§9.2 三档，与点读逐项一致）。
8. **批量取值**：一次请求只做一次批量投影（``read_identities`` 1 次、``field_values``
   1 条 SQL），不随命中条数 / ``limit`` 增长。
9. 契约账本一致：新 operation 在契约 / 实现位 / 路由表里，写方法 405 ``read_only``。
"""

from __future__ import annotations

import json
from itertools import count
from typing import Any

import pytest
import yaml
from _api_world import World

from shepherd import identity_store
from shepherd.identity_store import IdentityStore

PRJ = "prj-pi"
PRJ2 = "prj-pi-other"
PRJ_BIG = "prj-pi-big"

#: 主体（16 位 Crockford Base32：0-9 与 A-Z 去掉 I L O U）。
OWNER = "MASTER0000000001"  # human · active · PRJ owner（也是 PRJ2 成员）
MEMBER = "PERSNA0000000001"  # human · active · PRJ developer
AGENT = "AGENTA0000000001"  # agent · active · PRJ reporter（owner = OWNER）
AGENT2 = "AGENTB0000000001"  # agent · **disabled** · PRJ maintainer
OTHER = "PERSNB0000000001"  # human · **disabled** · PRJ developer
GHOST = "GHSTYA0000000001"  # PRJ 成员，但身份账本里**没有**行（exists:false）
PARTED = "PERSNC0000000001"  # human · active，但 PRJ 成员行**已撤销**
OUTSIDER = "RANGER0000000001"  # human · active · 只在 PRJ2（PRJ 的非成员）

#: PRJ 的有效成员按 (granted_at_ms, id) 升序 —— 就是接口的期望顺序。
EXPECTED_ORDER = [OWNER, MEMBER, AGENT, AGENT2, OTHER, GHOST]

_SEQ = count(1)

ROUTE = "/v1/projects/{projectId}/identities"


# ── fixtures ──────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def identity_db(tmp_path, monkeypatch):
    """每个用例一个独立身份账本（绝不落进真实 ``~/.shepherd``）。"""
    path = tmp_path / "identity" / "identity.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    with IdentityStore(str(path)):
        pass  # 建表：账本必须先存在
    return str(path)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path / "world")
    try:
        w.add_project(PRJ, name="身份枚举项目", project_key="IDEN")
        w.add_project(PRJ2, name="另一个项目", project_key="IDEN2")
        w.add_project(PRJ_BIG, name="大项目", project_key="IDEB")
        for offset, (uid, role) in enumerate(
            (
                (OWNER, "owner"),
                (MEMBER, "developer"),
                (AGENT, "reporter"),
                (AGENT2, "maintainer"),
                (OTHER, "developer"),
                (GHOST, "reporter"),
            )
        ):
            w.add_member(uid, role, project_id=PRJ, granted_at_ms=1_700_000_000_000 + offset)
        w.add_member(
            PARTED, "developer", project_id=PRJ, granted_at_ms=1_700_000_000_100, revoked=True
        )
        w.add_member(OWNER, "owner", project_id=PRJ2, granted_at_ms=1_700_000_000_000)
        w.add_member(OUTSIDER, "owner", project_id=PRJ2, granted_at_ms=1_700_000_000_001)
        yield w
    finally:
        w.close()


# ── helpers ───────────────────────────────────────────────────────────


def _ensure_identity(uid: str, kind: str, *, status: str = "active") -> None:
    with IdentityStore() as store:
        if store.get_identity(uid) is None:
            store.create_identity(kind, uid=uid, status=status)
        elif status != "active":
            store.set_status(uid, status)


def _seed(world: World) -> dict[str, str]:
    """铸凭据 + 建身份行（人类 / agent / 已停用 / 账本缺行各一）。"""
    tokens = {
        "owner": world.mint(OWNER, kind="human", label="pi-owner"),
        "member": world.mint(MEMBER, kind="human", label="pi-member"),
        "other": world.mint(OTHER, kind="human", label="pi-other"),
        "agent": world.mint(AGENT, kind="agent", binding_owner=OWNER, label="pi-agent"),
        "agent2": world.mint(AGENT2, kind="agent", binding_owner=OWNER, label="pi-agent2"),
        "outsider": world.mint(OUTSIDER, kind="human", label="pi-outsider"),
    }
    world.add_account(PARTED, kind="human")
    _ensure_identity(OWNER, "human")
    _ensure_identity(MEMBER, "human")
    _ensure_identity(AGENT, "agent")
    _ensure_identity(AGENT2, "agent", status="disabled")
    _ensure_identity(OTHER, "human", status="disabled")
    _ensure_identity(PARTED, "human")
    _ensure_identity(OUTSIDER, "human")
    # GHOST 故意不建身份行（成员在 project_members 里但账本没有）
    return tokens


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    rev: int | None = None,
    key: str | None = None,
):
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if rev is not None:
        headers["If-Match"] = f'"rev={rev}"'
    if key is not None:
        headers["Idempotency-Key"] = key
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        headers["Content-Type"] = "application/json"
    return world.app.handle(method, target, headers, payload)


def _list(world: World, token: str, query: str = "", *, project_id: str = PRJ):
    target = f"/v1/projects/{project_id}/identities" + (f"?{query}" if query else "")
    return world.get(target, token=token)


def _ids(response) -> list[str]:
    assert response.status == 200, response.payload
    return [item["uid"] for item in response.payload["items"]]


def _create_field(
    world: World,
    token: str,
    *,
    key: str,
    visibility: str = "project",
    value_type: str = "string",
):
    return _call(
        world,
        "POST",
        "/v1/custom-fields",
        token=token,
        body={
            "key": key,
            "label": f"label-{key}",
            "value_type": value_type,
            "applies_to": "identity",
            "required_at": "none",
            "visibility": visibility,
            "reason": "test identity field",
        },
        rev=0,
        key=f"pi-field-{next(_SEQ)}",
    )


def _put_attrs(world: World, uid: str, token: str, attributes: dict[str, Any]):
    return _call(
        world,
        "PUT",
        f"/v1/identities/{uid}/attributes",
        token=token,
        body={"attributes": attributes},
        key=f"pi-put-{next(_SEQ)}",
    )


def _walk_all(world: World, token: str, query: str = "", *, project_id: str = PRJ):
    """按 ``next_cursor`` 翻完整个列表；断言每页不重复。"""
    seen: list[dict[str, Any]] = []
    cursor: str | None = None
    pages = 0
    while True:
        params = (query + "&" if query else "") + (f"cursor={cursor}" if cursor else "")
        response = _list(world, token, params, project_id=project_id)
        assert response.status == 200, response.payload
        page = response.payload["items"]
        pages += 1
        assert pages <= 30, "翻页未收敛（可能漏推进）"
        seen.extend(page)
        cursor = response.payload["next_cursor"]
        if cursor is None:
            break
    uids = [item["uid"] for item in seen]
    assert len(uids) == len(set(uids)), f"翻页出现重复行：{uids}"
    return uids, pages


# ── 1. 分页 / 稳定游标 / 条目形状 ──────────────────────────────────────


def test_pagination_walks_all_effective_members_in_keyset_order(world):
    tokens = _seed(world)
    first = _list(world, tokens["owner"], "limit=2")
    assert first.status == 200, first.payload
    assert _ids(first) == [OWNER, MEMBER]
    assert first.payload["next_cursor"]

    second = _list(world, tokens["owner"], f"limit=2&cursor={first.payload['next_cursor']}")
    assert second.status == 200 and _ids(second) == [AGENT, AGENT2]
    third = _list(world, tokens["owner"], f"limit=2&cursor={second.payload['next_cursor']}")
    assert third.status == 200 and _ids(third) == [OTHER, GHOST]
    assert third.payload["next_cursor"] is None

    # 同一个游标重复请求结果一致（稳定游标）
    again = _list(world, tokens["owner"], f"limit=2&cursor={first.payload['next_cursor']}")
    assert _ids(again) == [AGENT, AGENT2]

    # limit 很大时一页拿完，next_cursor 为 null
    whole = _list(world, tokens["owner"])
    assert whole.status == 200 and _ids(whole) == EXPECTED_ORDER
    assert whole.payload["next_cursor"] is None

    # 默认 limit（50）一次拿完
    assert _ids(_list(world, tokens["member"])) == EXPECTED_ORDER


def test_item_shape_is_the_identity_projection_plus_project_role(world):
    tokens = _seed(world)
    detail_agent = world.get(f"/v1/identities/{AGENT}", token=tokens["member"])
    assert detail_agent.status == 200, detail_agent.payload
    detail_ghost = world.get(f"/v1/identities/{GHOST}", token=tokens["member"])
    assert detail_ghost.status == 200, detail_ghost.payload

    response = _list(world, tokens["member"])
    assert response.status == 200
    by_uid = {item["uid"]: item for item in response.payload["items"]}

    for uid, role in (
        (OWNER, "owner"),
        (MEMBER, "developer"),
        (AGENT, "reporter"),
        (AGENT2, "maintainer"),
        (OTHER, "developer"),
        (GHOST, "reporter"),
    ):
        item = by_uid[uid]
        assert item["project_role"] == role
        # 0.7.3 · #425：投影恒带 last_seen_at_ms（不再是「恒不带」的年代）
        assert "last_seen_at_ms" in item
        assert "last_seen_at" not in item

    # 已开通的 agent：与点读投影逐键相同（+ project_role）
    agent_item = dict(by_uid[AGENT])
    assert agent_item.pop("project_role") == "reporter"
    assert agent_item == detail_agent.payload

    # 账本缺行的成员：最小投影（exists:false）+ project_role
    ghost_item = dict(by_uid[GHOST])
    assert ghost_item.pop("project_role") == "reporter"
    assert ghost_item == detail_ghost.payload
    assert ghost_item["exists"] is False
    assert ghost_item["status"] == "never_provisioned"
    assert ghost_item["attributes"] == {}


# ── 2. kind / status 过滤 ─────────────────────────────────────────────


def test_kind_filter_returns_only_matching_identities(world):
    tokens = _seed(world)
    humans = _list(world, tokens["owner"], "kind=human")
    assert humans.status == 200
    assert _ids(humans) == [OWNER, MEMBER, OTHER]  # GHOST 无 kind ⇒ 不命中
    agents = _list(world, tokens["owner"], "kind=agent")
    assert agents.status == 200 and _ids(agents) == [AGENT, AGENT2]
    assert all(item["kind"] == "agent" for item in agents.payload["items"])

    # 大小写不敏感 + 空值 = 不过滤
    assert _ids(_list(world, tokens["owner"], "kind=AGENT")) == [AGENT, AGENT2]
    assert _ids(_list(world, tokens["owner"], "kind=")) == EXPECTED_ORDER


def test_status_filter_uses_identity_ledger_statuses(world):
    tokens = _seed(world)
    active = _list(world, tokens["owner"], "status=active")
    assert active.status == 200 and _ids(active) == [OWNER, MEMBER, AGENT]
    disabled = _list(world, tokens["owner"], "status=disabled")
    assert disabled.status == 200 and _ids(disabled) == [AGENT2, OTHER]
    assert _ids(_list(world, tokens["owner"], "kind=human&status=active")) == [OWNER, MEMBER]
    assert _ids(_list(world, tokens["owner"], "kind=agent&status=active")) == [AGENT]
    assert _ids(_list(world, tokens["owner"], "kind=agent&status=disabled")) == [AGENT2]
    assert _ids(_list(world, tokens["owner"], "kind=human&status=disabled")) == [OTHER]
    # 组合过滤无命中 ⇒ 空页、无 next_cursor
    empty = _list(world, tokens["owner"], "kind=agent&status=disabled&limit=1")
    assert empty.status == 200 and _ids(empty) == [AGENT2]
    assert _list(world, tokens["owner"], "kind=human&status=disabled&limit=1").payload[
        "next_cursor"
    ] is None


def test_filtered_pagination_has_no_duplicates_or_gaps(world):
    tokens = _seed(world)
    # kind=human&limit=1 ⇒ 跨页；翻完 = 全部人中成员，无重复无漏行
    uids, pages = _walk_all(world, tokens["owner"], "kind=human&limit=1")
    assert uids == [OWNER, MEMBER, OTHER]
    assert pages == 3
    # 无过滤翻完 = 全集
    all_uids, _ = _walk_all(world, tokens["owner"], "limit=1")
    assert all_uids == EXPECTED_ORDER
    # status=disabled 翻完
    disabled_uids, _ = _walk_all(world, tokens["owner"], "status=disabled&limit=1")
    assert disabled_uids == [AGENT2, OTHER]


def test_invalid_kind_and_status_are_400_with_stable_reasons(world):
    tokens = _seed(world)
    for value in ("app", "robot"):
        response = _list(world, tokens["owner"], f"kind={value}")
        assert response.status == 400, response.payload
        assert response.payload["code"] == "invalid_argument"
        assert response.payload["details"]["reason"] == "invalid_kind"
        assert response.payload["details"]["param"] == "kind"

    for value in ("never_provisioned", "bogus", "revoked"):
        response = _list(world, tokens["owner"], f"status={value}")
        assert response.status == 400, response.payload
        assert response.payload["code"] == "invalid_argument"
        assert response.payload["details"]["reason"] == "invalid_status"
        assert response.payload["details"]["param"] == "status"


# ── 3. 扫描上限：页可不足 limit，但 next_cursor 接着走 ──────────────────


def test_scan_window_is_bounded_and_short_page_carries_cursor(world):
    """51 个人类成员在前、1 个 agent 在末尾：第一次请求（扫描窗口 50 行）拿空页 +
    cursor（证明没有无界续扫），第二次请求才拿到 agent（证明不丢行）。"""
    tokens = _seed(world)
    base_ms = 1_700_000_010_000
    for index in range(50):
        uid = f"PRS{index:05d}AA000000"
        world.add_account(uid, kind="human")
        _ensure_identity(uid, "human")
        world.add_member(uid, "developer", project_id=PRJ_BIG, granted_at_ms=base_ms + index)
    world.add_member(
        AGENT, "reporter", project_id=PRJ_BIG, granted_at_ms=base_ms + 100
    )
    world.add_member(OWNER, "owner", project_id=PRJ_BIG, granted_at_ms=base_ms - 1)

    first = _list(world, tokens["owner"], "kind=agent&limit=10", project_id=PRJ_BIG)
    assert first.status == 200, first.payload
    assert first.payload["items"] == []
    assert first.payload["next_cursor"], "还有未扫成员 ⇒ 必须带 next_cursor"

    second = _list(
        world,
        tokens["owner"],
        f"kind=agent&limit=10&cursor={first.payload['next_cursor']}",
        project_id=PRJ_BIG,
    )
    assert second.status == 200, second.payload
    assert _ids(second) == [AGENT]
    assert second.payload["next_cursor"] is None

    # 无过滤时翻页仍能拿全 52 个成员（无重复、无漏行）
    all_uids, _ = _walk_all(world, tokens["owner"], "limit=50", project_id=PRJ_BIG)
    assert len(all_uids) == 52
    assert all_uids[0] == OWNER and all_uids[-1] == AGENT


# ── 4. 权限 / 可见性 ───────────────────────────────────────────────────


def test_non_member_and_missing_project_are_indistinguishable_404(world):
    tokens = _seed(world)
    outsider = _list(world, tokens["outsider"], project_id=PRJ)
    assert outsider.status == 404, outsider.payload
    assert outsider.payload["code"] == "project_not_found"
    assert outsider.payload["details"] == {"reason": "not_visible"}

    missing = _list(world, tokens["owner"], project_id="prj-does-not-exist")
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "project_not_found"
    # 逐字相同（code / message / details）—— 不泄露存在性
    assert missing.payload["code"] == outsider.payload["code"]
    assert missing.payload["message"] == outsider.payload["message"]
    assert missing.payload["details"] == outsider.payload["details"]

    # 未认证 ⇒ 401
    unauth = world.get(f"/v1/projects/{PRJ}/identities")
    assert unauth.status == 401, unauth.payload


def test_cross_project_isolation(world):
    tokens = _seed(world)
    only_prj2 = _list(world, tokens["outsider"], project_id=PRJ2)
    assert only_prj2.status == 200
    assert _ids(only_prj2) == [OWNER, OUTSIDER]
    assert all(item["uid"] not in (MEMBER, AGENT, AGENT2, OTHER, GHOST, PARTED)
               for item in only_prj2.payload["items"])

    # PRJ 的游标不能拿到 PRJ2 上用（400 invalid_cursor，而不是串数据）
    page = _list(world, tokens["owner"], "limit=1")
    assert page.status == 200 and page.payload["next_cursor"]
    crossed = _list(
        world,
        tokens["owner"],
        f"limit=1&cursor={page.payload['next_cursor']}",
        project_id=PRJ2,
    )
    assert crossed.status == 400, crossed.payload
    assert crossed.payload["code"] == "invalid_cursor"
    assert crossed.payload["details"]["reason"] == "scope_mismatch"


def test_revoked_member_never_appears(world):
    tokens = _seed(world)
    unfiltered = _list(world, tokens["owner"])
    assert unfiltered.status == 200
    assert PARTED not in _ids(unfiltered)
    assert _ids(unfiltered) == EXPECTED_ORDER
    # 与 /members（同一有效成员口径）一致
    members = world.get(f"/v1/projects/{PRJ}/members", token=tokens["owner"])
    assert members.status == 200
    assert [item["uid"] for item in members.payload["items"]] == EXPECTED_ORDER


# ── 5. 游标 scope 绑定 (projectId, viewer_uid, kind, status) ────────────


def test_cursor_scope_binds_viewer_and_filters(world):
    tokens = _seed(world)
    first = _list(world, tokens["owner"], "limit=1")
    cursor = first.payload["next_cursor"]
    assert cursor

    # 跨主体：同项目另一个成员拿这个游标 ⇒ 400
    other_viewer = _list(world, tokens["member"], f"limit=1&cursor={cursor}")
    assert other_viewer.status == 400, other_viewer.payload
    assert other_viewer.payload["code"] == "invalid_cursor"
    assert other_viewer.payload["details"]["reason"] == "scope_mismatch"

    # 换过滤条件：同一游标带 kind=agent ⇒ 400
    switched = _list(world, tokens["owner"], f"limit=1&kind=agent&cursor={cursor}")
    assert switched.status == 400, switched.payload
    assert switched.payload["code"] == "invalid_cursor"

    # 换 status ⇒ 400
    switched_status = _list(world, tokens["owner"], f"limit=1&status=active&cursor={cursor}")
    assert switched_status.status == 400, switched_status.payload

    # 过滤后的游标：只在该过滤下可用
    agent_page = _list(world, tokens["owner"], "kind=agent&limit=1")
    agent_cursor = agent_page.payload["next_cursor"]
    assert agent_cursor
    ok = _list(world, tokens["owner"], f"kind=agent&limit=1&cursor={agent_cursor}")
    assert ok.status == 200 and _ids(ok) == [AGENT2]
    bad = _list(world, tokens["owner"], f"kind=human&limit=1&cursor={agent_cursor}")
    assert bad.status == 400, bad.payload

    # 伪造 / 乱码游标 ⇒ 400 invalid_cursor
    for junk in ("junk", "v1.abc.def", "x.y"):
        response = _list(world, tokens["owner"], f"limit=1&cursor={junk}")
        assert response.status == 400, response.payload
        assert response.payload["code"] == "invalid_cursor"


# ── 6. 未知参数 / offset / 重复参数 / 自报身份 ──────────────────────────


def test_unknown_and_forbidden_query_params_are_400(world):
    tokens = _seed(world)
    unknown = _list(world, tokens["owner"], "foo=bar")
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["code"] == "invalid_argument"
    assert unknown.payload["details"] == {"reason": "unknown_parameter", "param": "foo"}

    # 本卡不做 project_key / include 之类的别名
    for name in ("project_key", "project", "include", "sort"):
        response = _list(world, tokens["owner"], f"{name}=x")
        assert response.status == 400, response.payload
        assert response.payload["details"]["reason"] == "unknown_parameter"

    offset = _list(world, tokens["owner"], "offset=10")
    assert offset.status == 400, offset.payload
    assert offset.payload["code"] == "offset_not_supported"

    repeated = _list(world, tokens["owner"], "limit=1&limit=2")
    assert repeated.status == 400, repeated.payload
    assert repeated.payload["details"]["reason"] == "repeated_parameter"

    # 客户端不得自报身份（与全局 forbidden 参数同口径）
    for name in ("uid", "as", "owner"):
        response = _list(world, tokens["owner"], f"{name}={OWNER}")
        assert response.status == 400, response.payload
        assert response.payload["details"]["reason"] == "client_supplied_identity"


# ── 7. attributes 可见性复用（§9.2 三档）────────────────────────────────


def test_attributes_visibility_matches_point_read(world):
    tokens = _seed(world)
    for key, visibility in (
        ("pub_tag", "public"),
        ("proj_tag", "project"),
        ("mgr_tag", "managers"),
    ):
        created = _create_field(world, tokens["owner"], key=key, visibility=visibility)
        assert created.status == 201, created.payload

    wrote = _put_attrs(
        world, AGENT, tokens["agent"], {"pub_tag": "p", "proj_tag": "j", "mgr_tag": "m"}
    )
    assert wrote.status == 200, wrote.payload
    wrote_human = _put_attrs(world, MEMBER, tokens["member"], {"pub_tag": "hp", "mgr_tag": "hm"})
    assert wrote_human.status == 200, wrote_human.payload

    # 项目成员（非 owner、非管控）看 AGENT：public + project，不见 managers
    member_items = {
        item["uid"]: item
        for item in _list(world, tokens["member"]).payload["items"]
    }
    assert member_items[AGENT]["attributes"] == {"pub_tag": "p", "proj_tag": "j"}
    # 本人看自己：三档全见（managers 档含本人）
    assert member_items[MEMBER]["attributes"] == {"pub_tag": "hp", "mgr_tag": "hm"}
    # 已停用身份 ⇒ 一律 {}
    assert member_items[OTHER]["attributes"] == {}

    # owner（agent 的 active owner）额外看得到 managers 档
    owner_items = {
        item["uid"]: item
        for item in _list(world, tokens["owner"]).payload["items"]
    }
    assert owner_items[AGENT]["attributes"] == {
        "pub_tag": "p",
        "proj_tag": "j",
        "mgr_tag": "m",
    }
    assert owner_items[MEMBER]["attributes"] == {"pub_tag": "hp"}
    assert owner_items[OTHER]["attributes"] == {}

    # 与点读逐项一致（同一裁剪函数，不是第二套逻辑）
    for caller in ("member", "owner"):
        for uid in (AGENT, OTHER, OWNER, GHOST):
            detail = world.get(f"/v1/identities/{uid}", token=tokens[caller])
            assert detail.status == 200, detail.payload
            listed = {
                item["uid"]: item for item in _list(world, tokens[caller]).payload["items"]
            }[uid]
            assert listed["attributes"] == detail.payload["attributes"], (caller, uid)


# ── 8. 批量取值：查询次数不随条目数 / limit 增长 ────────────────────────


def test_projection_is_batched_and_does_not_grow_with_item_count(world, monkeypatch):
    tokens = _seed(world)
    created = _create_field(world, tokens["owner"], key="proj_tag", visibility="project")
    assert created.status == 201, created.payload
    wrote = _put_attrs(world, AGENT, tokens["agent"], {"proj_tag": "v"})
    assert wrote.status == 200, wrote.payload

    from shepherd.api import db as db_access

    statements: list[str] = []
    real_connect = db_access.connect_readonly

    def traced(path):
        conn, readonly = real_connect(path)
        if conn is not None:
            conn.set_trace_callback(statements.append)
        return conn, readonly

    batch_calls: list[list[str]] = []
    real_read = identity_store.read_identities

    def counted(conn, uids):
        wanted = list(uids)
        batch_calls.append(wanted)
        return real_read(conn, wanted)

    monkeypatch.setattr(db_access, "connect_readonly", traced)
    monkeypatch.setattr(identity_store, "read_identities", counted)

    def measure(query: str) -> tuple[int, int, int]:
        statements.clear()
        batch_calls.clear()
        response = _list(world, tokens["owner"], query)
        assert response.status == 200, response.payload
        value_selects = [sql for sql in statements if "from field_values" in sql.lower()]
        return len(response.payload["items"]), len(batch_calls), len(value_selects)

    items_one, calls_one, selects_one = measure("limit=1")
    items_all, calls_all, selects_all = measure("limit=6")

    assert items_one == 1 and items_all == 6
    # 一次请求 = 一次批量投影（不是每条一次）
    assert calls_one == 1 and calls_all == 1
    # 且单次批量覆盖整窗（6 个成员一次取完），不随 limit 变化
    assert len(batch_calls[0]) == 6
    # 属性值查询同样恒为 1 条 SQL（不 N+1）
    assert selects_one == 1 and selects_all == 1


# ── 9. 契约账本一致性 ─────────────────────────────────────────────────


def test_contract_declares_the_route_and_write_method_is_405_read_only(world):
    from shepherd.api import app as app_module

    operation = f"GET {ROUTE}"
    assert operation in app_module.contract_operations()
    assert operation in app_module.served_operations()
    assert operation in app_module.routed_operations()
    assert operation not in app_module.pending_operations()
    assert operation not in app_module.implemented_write_operations()

    document = yaml.safe_load(app_module.contract_path().read_text(encoding="utf-8"))
    spec = document["paths"][ROUTE]["get"]
    names = {p.get("name") for p in spec["parameters"] if "name" in p}
    refs = {
        p["$ref"].rsplit("/", 1)[-1] for p in spec["parameters"] if "$ref" in p
    }
    assert names == {"projectId", "kind", "status"}
    assert refs == {"Cursor", "Limit"}

    # 0.7.3 · #425：投影的「最近露面」字段叫 `last_seen_at_ms`（恒定键、进 required）；
    # 旧名（裸 `last_seen_at`）从不在契约里，口径见 §6.4.1
    projection = document["components"]["schemas"]["IdentityProjection"]
    assert "last_seen_at" not in projection["properties"]
    assert "last_seen_at_ms" in projection["properties"]
    assert "last_seen_at_ms" in projection.get("required", [])

    page_schema = document["components"]["schemas"]["ProjectIdentityPage"]
    assert page_schema["properties"]["items"]["items"]["$ref"].endswith("/ProjectIdentity")
    assert "next_cursor" in page_schema["properties"]
    item_schema = document["components"]["schemas"]["ProjectIdentity"]
    extra = [part for part in item_schema["allOf"] if part.get("required")]
    assert extra and extra[0]["required"] == ["project_role"]
    assert "last_seen_at" not in extra[0]["properties"]
    assert "attributes" in projection["required"]
    assert "attributes" in projection["properties"]

    tokens = _seed(world)
    post = _call(world, "POST", f"/v1/projects/{PRJ}/identities", token=tokens["owner"], body={})
    assert post.status == 405, post.payload
    assert post.payload["details"] == {
        "reason": "method_not_allowed",
        "method": "POST",
        "read_only": True,
    }


def test_existing_identity_read_surfaces_are_unchanged(world):
    """本卡只加项目子路径：点读 / 批量 resolve / lookup 的行为一个字都不动。"""
    tokens = _seed(world)
    detail = world.get(f"/v1/identities/{AGENT}", token=tokens["member"])
    assert detail.status == 200, detail.payload
    assert detail.payload["uid"] == AGENT
    assert detail.payload["owner_uid"] == OWNER

    resolved = _call(
        world,
        "POST",
        "/v1/identities/resolve",
        token=tokens["member"],
        body={"uids": [AGENT, GHOST]},
    )
    assert resolved.status == 200, resolved.payload
    assert [item["uid"] for item in resolved.payload["identities"]] == [AGENT, GHOST]
    assert resolved.payload["identities"][1]["exists"] is False

    # 0.7.3 · #425：整库目录路由已存在，但只对持 `identity:directory:read` 的 app 开放
    # —— 人类 owner（非 app）调用 ⇒ 403 forbidden（reason 与「无 scope 的 app」逐字相同）
    whole = world.get("/v1/identities", token=tokens["owner"])
    assert whole.status == 403, whole.payload
    assert whole.payload["code"] == "forbidden"
    assert whole.payload["details"]["reason"] == "identity_directory_scope_required"

    # 空项目（无成员）⇒ 空页
    world.add_project("prj-empty", name="空项目", project_key="IDEE")
    world.add_member(OWNER, "owner", project_id="prj-empty")
    empty = _list(world, tokens["owner"], project_id="prj-empty")
    assert empty.status == 200 and _ids(empty) == [OWNER]
