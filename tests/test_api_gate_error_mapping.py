"""联调 Gate 拒绝码 → HTTP 错误映射（#298）。

``flow/completion.py`` → ``gate_results.require_resolution_ready()`` 抛出的
``GateDecisionError`` 经命令层翻成 ``CommandResult(code=...)``；接口层
``_command_error`` 必须认这两条码（没登记就落进 ``unmapped_command_code``
兜底 ⇒ 500，调用方以为服务端坏了）：

* ``tasks_not_resolved``（还有 Task 没到 ``resolved``）⇒ **409**
* ``flow_binding_unresolved``（绑定时的 Gate 声明判不出来）⇒ **409**

断言三件事：状态码取自命令层单表（``flow_commands.http_status_for``）并与接口层
映射同口径、稳定 ``code`` 原样回给调用方、``details`` 里的可执行事实
（``issue_id`` / ``pending_tasks`` / ``bindings``）原样透传。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from _api_world import World

from shepherd.api import errors as api_errors
from shepherd.api.app import _command_error
from shepherd.flow import commands as flow_commands
from shepherd.flow import gate_results

PRJ = "prj-298"
STORY = "issue-298"
PHASE = "phase-298"
TASK = "task-298"
MAINTAINER = "uid-298-m"
OWNER_UID = "human-298"
#: 磁盘上没有任何同名模板 ⇒ 绑定时刻的 Gate 声明快照 status=missing。
GHOST_FLOW = "ghost-flow-298"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        w.add_project(PRJ)
        w.add_member(MAINTAINER, "maintainer", project_id=PRJ)
        yield w
    finally:
        w.close()


def _token(world: World) -> str:
    return world.mint(MAINTAINER, label=MAINTAINER, owner_uid=OWNER_UID)


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
) -> Any:
    merged: dict[str, str] = {}
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


# ── ① 接口层映射：两条码都 409，details 原样透传 ───────────────────────────

@pytest.mark.parametrize(
    ("code", "detail"),
    [
        (
            gate_results.CODE_TASKS_NOT_RESOLVED,
            {"issue_id": STORY, "pending_tasks": [TASK]},
        ),
        (
            gate_results.CODE_GATE_UNRESOLVED,
            {
                "issue_id": STORY,
                "bindings": [
                    {"binding_id": 1, "flow": GHOST_FLOW, "reason": "missing"}
                ],
            },
        ),
    ],
)
def test_gate_command_codes_map_to_409_and_keep_details(
    code: str, detail: dict[str, Any]
) -> None:
    result = flow_commands.CommandResult(
        ok=False,
        code=code,
        http_status=flow_commands.http_status_for(code),
        data={"message": "detail", **detail},
    )

    error = _command_error(result)

    assert isinstance(error, api_errors.ApiError)
    assert error.http_status == 409
    assert error.code == code
    assert error.details == detail
    assert flow_commands.http_status_for(code) == 409


def test_gate_codes_are_not_unmapped_fallback() -> None:
    """两条码都不得落进 ``unmapped_command_code`` 兜底（形态：500 internal_error）。"""
    for code in (
        gate_results.CODE_TASKS_NOT_RESOLVED,
        gate_results.CODE_GATE_UNRESOLVED,
    ):
        error = _command_error(
            flow_commands.CommandResult(ok=False, code=code, http_status=409)
        )
        assert error.http_status != 500
        assert error.code == code
        assert "unmapped_command_code" not in str(error.details)


# ── ② HTTP 端到端：两条真实拒绝路径 ──────────────────────────────────────

def test_resolve_with_pending_tasks_is_409_tasks_not_resolved(world: World) -> None:
    """有 Task 没到 ``resolved`` ⇒ resolve 返回 409 + 可执行的 pending 清单。"""
    token = _token(world)
    world.add_story(STORY, PRJ, status="in_progress")
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)

    response = _call(
        world, "POST", f"/v1/issues/{STORY}/transitions/resolve", token=token, body={}
    )

    assert response.status == 409, response.payload
    assert response.payload["code"] == gate_results.CODE_TASKS_NOT_RESOLVED
    details = response.payload["details"]
    assert details["issue_id"] == STORY
    assert details["pending_tasks"] == [TASK]


def test_resolve_with_unresolvable_gate_declaration_is_409(world: World) -> None:
    """绑定时刻的 Gate 声明判不出来（模板缺失）⇒ resolve 409 + 稳定码，不是 500。"""
    token = _token(world)
    created = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=token,
        body={"title": "gate 声明判不出来的工作项", "flow": GHOST_FLOW},
    )
    assert created.status == 201, created.payload
    issue_id = created.payload["issue_id"]

    started = _call(
        world, "POST", f"/v1/issues/{issue_id}/transitions/start", token=token, body={}
    )
    assert started.status == 200, started.payload

    response = _call(
        world, "POST", f"/v1/issues/{issue_id}/transitions/resolve", token=token, body={}
    )

    assert response.status == 409, response.payload
    assert response.payload["code"] == gate_results.CODE_GATE_UNRESOLVED
    details = response.payload["details"]
    assert details["issue_id"] == issue_id
    assert [item["flow"] for item in details["bindings"]] == [GHOST_FLOW]
    assert [item["reason"] for item in details["bindings"]] == ["missing"]


# ── ③ 结构性护栏：gate_results 里的每个 CODE_* 都必须被接口层认领 ──────────

def test_every_gate_results_code_is_recognised_by_the_api_layer() -> None:
    """``flow/gate_results.py`` 的每个 ``CODE_*`` 字符串都不得落进 500 兜底。

    归类常量（``DECISION_*`` / ``GATE_KIND_*`` 等）不是错误码，不参与。
    """
    codes = sorted(
        value
        for name, value in vars(gate_results).items()
        if name.startswith("CODE_") and isinstance(value, str) and value
    )
    assert codes, "gate_results 里应该至少有一条错误码"

    unmapped: list[str] = []
    for code in codes:
        error = _command_error(
            flow_commands.CommandResult(
                ok=False, code=code, http_status=flow_commands.http_status_for(code)
            )
        )
        if error.code == "internal_error" or error.http_status == 500:
            unmapped.append(code)
    assert unmapped == [], f"接口层未登记这些 Gate 码（会变 500）：{unmapped}"
