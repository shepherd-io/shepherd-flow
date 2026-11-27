"""批 3 硬验收之一 · 跨项目探测：非成员对别人的任何 id 全 404，且推断不出存在性。

判据（卡片原文）：A 项目成员对 B 项目任意 id 全部 404，**无法从 404/403 差异推断
存在性**。因此本文件对每一类资源都做「双盲对照」：

    B 里真实存在的东西  vs  B 里根本不存在的东西

两者的响应必须**除 request_id 外逐字相同**（状态码、code、details、头），
差别只能出现在**服务端审计**里（真实原因 403 落 api_audit.db）——
审计不对客户端可见，所以「不泄露」与「查得到」两件事同时成立。
"""

from __future__ import annotations

import json

import pytest
from _api_world import World, envelope_of

PROJECT_B = "prj-b"
STORY_B = "story-b"
PROJECT_GHOST = "prj-ghost"
STORY_GHOST = "story-ghost"

#: 探测面：每个 plot 都取「真实存在但无权」与「根本不存在」两条做对照。
PROBES = (
    ("/v1/projects/{}/stories", "project"),
    ("/v1/stories/{}", "story"),
    ("/v1/stories/{}/events", "story"),
    ("/v1/stories/{}/flow", "story"),
)
PROBE_IDS = {"project": (PROJECT_B, PROJECT_GHOST), "story": (STORY_B, STORY_GHOST)}


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _seed(world: World) -> str:
    """A/B 两个项目结构完全对称；B 里该有的东西一样不少（否则 404 可能只是「没数据」）。"""
    world.add_project("prj-a", name="A 项目")
    world.add_project(PROJECT_B, name="B 项目")

    token_a = world.mint("uid-a")
    world.add_member("uid-a", "developer", project_id="prj-a")
    # B 里另有一个真实成员：证明 B 不是空壳，也不是「谁都不在」
    world.mint("uid-b")
    world.add_member("uid-b", "owner", project_id=PROJECT_B)

    for project_id, story_id, phase_id, task_id in (
        ("prj-a", "story-a", "phase-a1", "task-a1"),
        (PROJECT_B, STORY_B, "phase-b1", "task-b1"),
    ):
        world.add_story(story_id, project_id, title=f"{story_id} 标题", status="active")
        world.add_phase(phase_id, story_id, sequence=1)
        world.add_task(task_id, phase_id=phase_id, story_id=story_id)
        world.add_flow_binding(story_id, "coding-flow")
        world.add_event("story.created", resource_id=story_id, project_id=project_id)
        world.add_event(
            "task.completed",
            resource_type="task",
            resource_id=task_id,
            project_id=project_id,
        )
    return token_a


# ── 1. 列表面：别人的项目不出现在「我的项目」里 ──────────────────────────


def test_project_list_only_contains_authorized_projects(world: World) -> None:
    token_a = _seed(world)
    response = world.get("/v1/projects", token=token_a)

    assert response.status == 200, response.payload
    ids = [item["id"] for item in response.payload["items"]]
    assert ids == ["prj-a"], f"只应看到自己参与的项目，实际 {ids}"
    assert PROJECT_B not in ids


# ── 2. 项目面：存在但无权 ≡ 不存在 ────────────────────────────────────────


def test_other_project_stories_is_404_indistinguishable_from_missing(world: World) -> None:
    token_a = _seed(world)
    hidden = world.get(f"/v1/projects/{PROJECT_B}/stories", token=token_a)
    ghost = world.get(f"/v1/projects/{PROJECT_GHOST}/stories", token=token_a)

    for response in (hidden, ghost):
        assert response.status == 404, response.payload
        assert "ETag" not in response.headers
    assert envelope_of(hidden) == envelope_of(ghost), (
        "存在但无权 与 不存在 的信封必须一致，否则可推断存在性："
        f"{envelope_of(hidden)} vs {envelope_of(ghost)}"
    )
    assert envelope_of(hidden)["code"] == "project_not_found"
    assert envelope_of(hidden)["details"] == {"reason": "not_visible"}


# ── 3. Story 面：详情 / 事件 / flow 三条路径全 404 且不可分辨 ──────────────


@pytest.mark.parametrize("template,kind", PROBES)
def test_story_surfaces_are_404_and_indistinguishable(world: World, template: str, kind: str) -> None:
    token_a = _seed(world)
    hidden_id, ghost_id = PROBE_IDS[kind]

    hidden = world.get(template.format(hidden_id), token=token_a)
    ghost = world.get(template.format(ghost_id), token=token_a)

    assert hidden.status == 404, hidden.payload
    assert ghost.status == 404, ghost.payload
    assert hidden.status != 403, "对外绝不能出现 403（403 本身就说明资源存在）"
    assert envelope_of(hidden) == envelope_of(ghost)
    assert "ETag" not in hidden.headers
    assert "ETag" not in ghost.headers


# ── 4. 对照：同样的 URL 换成自己的 Story 就是 200（证明 404 是鉴权不是坏路由）


def test_member_story_surfaces_are_200(world: World) -> None:
    token_a = _seed(world)

    detail = world.get("/v1/stories/story-a", token=token_a)
    assert detail.status == 200, detail.payload
    assert detail.payload["id"] == "story-a"
    assert [phase["id"] for phase in detail.payload["phases"]] == ["phase-a1"]
    assert [task["id"] for task in detail.payload["tasks"]] == ["task-a1"]
    assert detail.headers.get("ETag", "").startswith('"rev=')

    events = world.get("/v1/stories/story-a/events", token=token_a)
    assert events.status == 200, events.payload
    actions = {item["action"] for item in events.payload["items"]}
    assert actions == {"story.created", "task.completed"}, actions

    flow = world.get("/v1/stories/story-a/flow", token=token_a)
    assert flow.status == 200, flow.payload
    assert flow.payload["flow"] == "coding-flow"
    assert [phase["id"] for phase in flow.payload["phases"]] == ["phase-a1"]


# ── 5. 差异只允许出现在审计里：真实原因记 403，且不记「根本不存在」 ────────


def test_audit_records_403_for_hidden_but_not_for_missing(world: World) -> None:
    token_a = _seed(world)
    world.get(f"/v1/projects/{PROJECT_B}/stories", token=token_a)
    world.get(f"/v1/stories/{STORY_B}", token=token_a)
    world.get(f"/v1/projects/{PROJECT_GHOST}/stories", token=token_a)
    world.get(f"/v1/stories/{STORY_GHOST}", token=token_a)

    events = world.audit_events()
    assert events, "拒绝审计一条都没落账"

    def parsed(row) -> dict:
        return json.loads(row["payload_json"] or "{}")

    hidden_rows = [row for row in events if row["resource_id"] in {PROJECT_B, STORY_B}]
    assert hidden_rows, f"无权访问没有记审计：{[dict(r) for r in events]}"
    for row in hidden_rows:
        payload = parsed(row)
        assert payload["response_status"] == 404, payload
        assert payload["audit_status"] == 403, payload
        assert payload["level"] == "project_authorized"
    # Story 级拒绝必须能追到人（uid 来自凭据，不是请求里的任何字段）。
    issue_rows = [row for row in hidden_rows if row["resource_type"] == "issue"]
    assert issue_rows, "Issue 级拒绝未落审计"
    assert {row["actor_uid"] for row in issue_rows} == {"uid-a"}, [dict(r) for r in story_rows]
    # 已知缺口（记入后续卡）：项目级拒绝在认证阶段就失败，app._authenticate_project
    # 拿不到 uid ⇒ actor_uid 为空。这里如实断言「为空也可以」，不假装已经记全。
    project_rows = [row for row in hidden_rows if row["resource_type"] == "project"]
    assert project_rows, "项目级拒绝未落审计"
    assert {row["actor_uid"] for row in project_rows} <= {"", "uid-a"}

    ghost_rows = [row for row in events if row["resource_id"] in {PROJECT_GHOST, STORY_GHOST}]
    # Story 级：「不存在」不产生拒绝（没有拒绝发生，只是没有东西）。
    assert [row for row in ghost_rows if row["resource_type"] == "issue"] == []
    # 项目级：探测不存在的项目也会被记一条 —— 且 reason 与「存在但无权」**完全相同**
    # （`forbidden_project`），所以审计即便泄漏也不构成存在性 oracle。
    # 已知缺口（记入后续卡）：这也意味着账本上分不清「打错了项目名」与「在探别人的项目」。
    project_ghost = [row for row in ghost_rows if row["resource_type"] == "project"]
    assert project_ghost, "项目级探测未落审计"
    assert {parsed(row)["code"] for row in project_ghost} == {"forbidden_project"}
    assert {parsed(row)["audit_status"] for row in project_ghost} == {403}


# ── 6. 身份只来自 Authorization ──────────────────────────────────────────


def test_identity_comes_only_from_authorization_header(world: World) -> None:
    token_a = _seed(world)

    # 6.1 无凭据 ⇒ 401，且不是 404（未认证与不可见是两回事，但都不泄露资源）
    anonymous = world.get("/v1/projects")
    assert anonymous.status == 401, anonymous.payload
    assert anonymous.payload["code"] == "unauthorized"

    # 6.2 凭据放在 query / body 里一律不认：query 里的 token 不被采信 ⇒ 等同未认证
    for sneaky in (
        f"/v1/projects?access_token={token_a}",
        f"/v1/projects?token={token_a}",
    ):
        response = world.get(sneaky)
        assert response.status == 401, response.payload
        assert response.payload["code"] == "unauthorized"

    body_only = world.app.handle(
        "GET",
        "/v1/projects",
        {},
        json.dumps({"uid": "uid-b", "token": token_a}).encode(),
    )
    assert body_only.status == 401, body_only.payload

    # 6.3 客户端自称身份（query / 普通 Header）不被采纳：要么拒，要么仍是 uid-a 的视图
    for target in ("/v1/projects?uid=uid-b", "/v1/projects?as=uid-b", "/v1/projects?project_ids=prj-b"):
        response = world.get(target, token=token_a)
        assert response.status == 400, response.payload
        assert response.payload["code"] == "invalid_argument"
        assert response.payload["details"]["reason"] == "client_supplied_identity"

    spoofed = world.get(
        "/v1/projects",
        token=token_a,
        headers={"X-User-Id": "uid-b", "X-Uid": "uid-b", "X-On-Behalf": "uid-b"},
    )
    assert spoofed.status == 200, spoofed.payload
    assert [item["id"] for item in spoofed.payload["items"]] == ["prj-a"], (
        "普通 Header 里的 uid 不得影响身份判定"
    )
