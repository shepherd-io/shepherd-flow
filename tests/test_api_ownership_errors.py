"""写/读端点 · 归属级拒绝一律 **403**（不是 500，也不是 404）

真源：#28 P1b 卡片 C 段 —— ``OwnershipError`` 及其子类在 API 层统一映射 403，
body 带稳定 ``code``。

为什么单独一个文件：上一轮已经复现过 ``DELETE /v1/projects/{id}`` 在**未绑定**的
智能体下返回 **500**（命令层给出 ``agent_not_bound``，接口层的 ``_command_error``
没登记这个码 ⇒ 落进 ``unmapped_command_code`` 兜底）。这类缺陷不会在单元测试里
暴露 —— 它只在「认证过了、但归属不成立」的真实请求上出现，所以必须按端点逐条钉死：

* ``DELETE /v1/projects/{id}``（曾经的 500）
* ``POST /v1/projects/{id}/issues``
* ``POST /v1/tasks/{taskId}/claims``
* ``GET /v1/projects``（读侧「我的项目 / 我的任务」这个面；契约里没有独立的
  ``GET /v1/tasks``，读侧的同一判据就在这里）

另外钉两条回归：人类主体零回归（同一端点 200）、legacy 旧 key 不因本次升级失效
（放行 → 绑定后同一把 key 判 ``authz_stale``）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping

import pytest
from _api_world import World, envelope_of

from shepherd.api import errors as api_errors
from shepherd.api.app import _command_error
from shepherd.flow import commands as flow_commands
from shepherd.flow import subjects

PRJ = "prj-gate"
STORY = "story-gate"
PHASE = "phase-gate"
TASK = "task-gate"
AGENT = "uid-gated-agent"
OWNER = "uid-owner"


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _seed(world: World) -> None:
    world.add_project(PRJ, name="归属 gate 项目")
    world.add_account(OWNER, kind="human")
    world.add_member(OWNER, "owner", project_id=PRJ)
    world.add_story(STORY, PRJ, status="active")
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str,
    body: Mapping[str, object] | None = None,
):
    headers = {"Authorization": f"Bearer {token}"}
    raw = None if body is None else json.dumps(dict(body)).encode()
    return world.app.handle(method, target, headers, raw)


def _unbound_agent(world: World) -> str:
    """造一把**签发过、但账本里已经没有归属**的凭据（未绑定 agent 的真实形态）。"""
    token = world.mint(AGENT, owner_uid=OWNER)
    world.add_member(AGENT, "owner", project_id=PRJ)
    world.drop_binding(AGENT)
    return token


# ── 四个端点：403 + 稳定 code（不是 500）─────────────────────────────────


def test_delete_project_is_403_not_500_for_an_unbound_agent(world):
    """上一轮复现过的 500：``DELETE /v1/projects/{id}`` 在未绑定 agent 下。"""
    _seed(world)
    token = _unbound_agent(world)

    response = _call(world, "DELETE", f"/v1/projects/{PRJ}", token=token, body={"reason": "x"})

    assert response.status == 403, response.payload
    body = envelope_of(response)
    assert body["code"] == subjects.CODE_AGENT_NOT_BOUND
    assert body["details"]["failed_level"] == "ownership"
    assert response.status != 500


def test_create_issue_is_403_for_an_unbound_agent(world):
    _seed(world)
    token = _unbound_agent(world)

    response = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=token,
        body={"title": "不该建出来的工作项"},
    )

    assert response.status == 403, response.payload
    assert envelope_of(response)["code"] == subjects.CODE_AGENT_NOT_BOUND
    # 拒绝要「不落数据」：Issue 一条都不该多出来
    row = world.writer()
    try:
        count = row.execute("SELECT COUNT(*) FROM issues").fetchone()[0]
    finally:
        row.close()
    assert count == 1  # 只有夹具里那条 STORY


def test_claim_task_is_403_for_an_unbound_agent(world):
    _seed(world)
    token = _unbound_agent(world)

    response = _call(world, "POST", f"/v1/tasks/{TASK}/claims", token=token, body={})

    assert response.status == 403, response.payload
    assert envelope_of(response)["code"] == subjects.CODE_AGENT_NOT_BOUND


def test_list_own_projects_is_403_for_an_unbound_agent(world):
    """读侧同一判据：未绑定的 agent 连「我的项目」都不该看得见。"""
    _seed(world)
    token = _unbound_agent(world)

    response = world.get("/v1/projects", token=token)

    assert response.status == 403, response.payload
    assert envelope_of(response)["code"] == subjects.CODE_AGENT_NOT_BOUND
    assert envelope_of(response)["details"]["reason"] == subjects.CODE_AGENT_NOT_BOUND


# ── 命令层返回归属码时，接口层也必须 403（不是 unmapped_command_code/500）──


@pytest.mark.parametrize("code", sorted(subjects.OWNERSHIP_CODES))
def test_command_layer_ownership_codes_map_to_403(code):
    """``_command_error`` 是写侧唯一的翻译点 —— 没登记的码会变成 500。

    这条用例直接钉住上一轮的成因：命令层（``_verify`` → ``_from_subject``）给出
    ``agent_not_bound``/``authz_stale`` 时，接口层必须认它，而不是回
    ``internal_error("unmapped_command_code:...")``。
    """
    result = flow_commands.CommandResult(
        ok=False,
        code=code,
        http_status=flow_commands.http_status_for(code),
        data={"message": "detail", "failed_level": "ownership", "project_id": PRJ},
    )

    error = _command_error(result)

    assert isinstance(error, api_errors.ApiError)
    assert error.http_status == 403
    assert error.code == code
    assert error.details["failed_level"] == "ownership"


def test_command_status_table_agrees_with_the_api_mapping():
    """命令层的 ``_HTTP_STATUS`` 与接口层映射必须同口径（403），否则 CLI 会对不上。"""
    for code in subjects.OWNERSHIP_CODES:
        assert flow_commands.http_status_for(code) == 403


# ── 回归：人类主体零回归 / legacy 旧 key 不因本次升级失效 ────────────────


def test_human_subject_is_unaffected(world):
    """人类凭据没有归属这回事：同一端点照样 200（卡片硬边界）。"""
    _seed(world)
    token = world.mint(OWNER, kind="human")

    response = world.get("/v1/projects", token=token)

    assert response.status == 200, response.payload
    assert [item["id"] for item in response.payload["items"]] == [PRJ]


def test_legacy_key_survives_the_upgrade_and_turns_stale_once_bound(world):
    """存量 key（``authz_revision=0`` + 登记过 owner，账本里没有绑定）先放行；
    一旦这个 agent 有了 active 绑定（版本 ≥1），同一把 key 立刻判 ``authz_stale``。"""
    _seed(world)
    token = world.mint(AGENT, owner_uid=OWNER, legacy_revision_zero=True)
    world.add_member(AGENT, "owner", project_id=PRJ)
    world.drop_binding(AGENT)

    legacy = world.get("/v1/projects", token=token)
    assert legacy.status == 200, legacy.payload  # 升级当天不能把存量集群按在地上

    world.bind_agent(AGENT, OWNER, revision=1)

    stale = world.get("/v1/projects", token=token)
    assert stale.status == 403, stale.payload
    assert envelope_of(stale)["code"] == subjects.CODE_AUTHZ_STALE


def test_revoked_binding_is_403_binding_revoked(world):
    """绑定被撤 ⇒ ``binding_revoked``（与「从来没绑定」分开报）。"""
    _seed(world)
    token = world.mint(AGENT, owner_uid=OWNER)
    world.add_member(AGENT, "owner", project_id=PRJ)
    world.bind_agent(AGENT, OWNER, status="revoked", revision=2)

    response = world.get("/v1/projects", token=token)

    assert response.status == 403, response.payload
    assert envelope_of(response)["code"] == subjects.CODE_BINDING_REVOKED


# ── #28 P3 · 条件更新冲突（revision_conflict）⇒ 409，三处一张表 ─────────────


def test_revision_conflict_maps_to_409_everywhere() -> None:
    """领域码 → 接口层 409 / 命令层状态表 409：一处真源，两张表不许各写一份。

    ``revision_conflict`` 不是 403（人是对的）也不是 400（参数是对的）—— 客户端
    的下一步是「重新读绑定再试」，所以只能落在 409（当前状态与读到的不一致）。
    """
    from shepherd import identity_ownership as ownership

    assert ownership.CODE_REVISION_CONFLICT == "revision_conflict"
    assert api_errors.CODE_REVISION_CONFLICT == ownership.CODE_REVISION_CONFLICT

    error = api_errors.from_ownership_store_error(
        ownership.OwnershipError(ownership.CODE_REVISION_CONFLICT, "内部文案（不搬运）")
    )
    assert isinstance(error, api_errors.ApiError)
    assert error.http_status == 409
    assert error.code == ownership.CODE_REVISION_CONFLICT
    assert error.details["reason"] == ownership.CODE_REVISION_CONFLICT
    assert "内部文案" not in error.message

    assert flow_commands.http_status_for(ownership.CODE_REVISION_CONFLICT) == 409
    # 契约 enum 里必须登记（``api-v1.yaml`` 的 Error.code），否则信封构造就会拒
    assert ownership.CODE_REVISION_CONFLICT in api_errors.ENVELOPE_CODES
