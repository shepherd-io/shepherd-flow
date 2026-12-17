"""0.3.0 · S2c2 —— run 指令消息（checkpoint 边界投递 + ack）与分支干预。

真源：``docs/contracts/api-v1.yaml``（``/v1/agent-runs/{runId}/messages*``、
``/v1/agent-branches/{branchId}/{pause,resume,cancel,messages}``）+ 设计
``docs/design/agent-branches.md`` §18.2（消息只在 checkpoint 边界投递，绝不并发推送）。

覆盖判据：

1. 入队：``queued``，默认 GET 只返回 queued + delivered；``status`` 可过滤；
   跨 owner 404；``request_id`` 幂等；空白 / 超长 / 密钥 / 非法 kind ⇒ 400（不落库）；
   终态 run ⇒ 409 ``run_not_active``。
2. 边界投递：step / effect / manual checkpoint 携带并标记 delivered（写
   ``delivered_checkpoint_id`` / ``delivered_at_ms``）；``dry_run`` 不投递；
   同一 checkpoint 幂等不重复投递；pause 边界照常投递。
3. resume 投递：新入队消息随 resume 响应返回并标 delivered。
4. ack：当前 active attempt 才能 ack；queued 不可 ack（409 ``message_not_delivered``）；
   重复 ack 幂等（保留首次时间）；旧 / 过期 attempt ⇒ 409 ``stale_attempt``。
5. 分支干预：pause（不级联）→ resume（返回待投递消息）→ cancel（级联子树 + 影响范围）；
   分支终态 ⇒ 409 ``branch_not_active``；无活动 run ⇒ 409 ``branch_no_active_run``；
   分支消息转投当前 run；owner 隔离 404。
"""

from __future__ import annotations

import json
import os
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_run_messages as run_messages

_FAKE_TOKEN = "s" + "k-" + "abc" + "x" * 20 + "wxyz"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _human(world: World, uid: str) -> str:
    return world.mint(uid, kind="human", label=f"key-{uid}")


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
    merged.setdefault("Content-Type", "application/json")
    raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle(method, target, merged, raw)


def _create(world: World, token: str, **body: Any):
    body.setdefault("request_id", f"req-{os.urandom(4).hex()}")
    return _call(world, "POST", "/v1/agent-runs", token=token, body=body)


def _claim(world: World, token: str, run_id: str, worker_id: str = "worker-1"):
    return _call(
        world,
        "POST",
        f"/v1/agent-runs/{run_id}/claim",
        token=token,
        body={"worker_id": worker_id},
    )


def _post_message(world: World, token: str, run_id: str, **body: Any):
    return _call(world, "POST", f"/v1/agent-runs/{run_id}/messages", token=token, body=body)


def _ack_messages(world: World, token: str, run_id: str, **body: Any):
    return _call(
        world,
        "POST",
        f"/v1/agent-runs/{run_id}/messages:ack",
        token=token,
        body=body,
    )


def _list_messages(world: World, token: str, run_id: str, query: str = ""):
    suffix = f"?{query}" if query else ""
    return world.get(f"/v1/agent-runs/{run_id}/messages{suffix}", token=token)


def _checkpoint(world: World, token: str, run_id: str, **body: Any):
    body.setdefault("kind", "step")
    body.setdefault("state", {"step": "s1"})
    return _call(
        world, "POST", f"/v1/agent-runs/{run_id}/checkpoints", token=token, body=body
    )


def _verify_checkpoint(world: World, token: str, run_id: str, checkpoint_id: str):
    return _call(
        world,
        "POST",
        f"/v1/agent-runs/{run_id}/checkpoints/{checkpoint_id}/verify",
        token=token,
        body={},
    )


def _seed_branch(
    world: World,
    *,
    owner: str = "u1",
    state: str = "open",
    with_run: bool = True,
    run_status: str = "running",
    workspace_ref: str = "",
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """直插分支（及可选 run）；run 挂分支且 branch.current_run_id 指向它。"""
    conn = world.writer()
    try:
        branch = store.create_branch(
            conn,
            name=f"b-{os.urandom(3).hex()}",
            created_by_uid=owner,
            state=state,
            workspace_ref=workspace_ref,
            now_ms=1_700_000_000_000,
        )
        if not with_run:
            return branch, None
        run = store.create_run(
            conn,
            kind="subagent",
            trigger_kind="subagent",
            branch_id=branch["branch_id"],
            owner_uid=owner,
            owner_profile="profile-alpha",
            role="executor",
            llm_provider="deepseek",
            llm_model="deepseek-v4-pro",
            status=run_status,
            now_ms=1_700_000_001_000,
        )
        store.update_branch(
            conn,
            branch["branch_id"],
            current_run_id=run["run_id"],
            now_ms=1_700_000_001_050,
        )
        conn.commit()
        return branch, run
    finally:
        conn.close()


def _run_row(world: World, run_id: str) -> dict[str, Any]:
    conn = world.writer()
    try:
        return store.get_run(conn, run_id) or {}
    finally:
        conn.close()


def _git_workspace(world: World) -> str:
    """造一个真实 git worktree（resume 前的 env 指纹闸门要求目录存在且有 HEAD）。"""
    import subprocess

    path = world.root / "wt-branch"
    path.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(world.root),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }
    subprocess.run(["git", "init", "-q"], cwd=path, env=env, check=True)
    (path / "README.md").write_text("branch\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, env=env, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        cwd=path,
        env=env,
        check=True,
    )
    return str(path)


# ── 1. 入队 / 读取 / 校验 / 隔离 ─────────────────────────────────────────


def test_message_enqueue_defaults_and_visibility(world: World) -> None:
    token = _human(world, "u1")
    other = _human(world, "u2")
    run = _create(world, token, request_id="m-run").payload
    run_id = run["run_id"]

    created = _post_message(world, token, run_id, body="先看测试失败日志", kind="instruction")
    assert created.status == 201, created.payload
    assert created.payload["status"] == "queued"
    assert created.payload["created"] is True
    message = created.payload["message"]
    assert message["message_id"].startswith("arm_")
    assert message["run_id"] == run_id
    assert message["kind"] == "instruction"
    assert message["body"] == "先看测试失败日志"
    assert message["status"] == "queued"
    assert message["delivered_at_ms"] is None
    assert message["delivered_checkpoint_id"] is None

    listed = _list_messages(world, token, run_id)
    assert listed.status == 200, listed.payload
    payload = listed.payload
    assert payload["run_id"] == run_id
    assert [item["message_id"] for item in payload["items"]] == [message["message_id"]]
    assert payload["counts"] == {"queued": 1, "delivered": 0, "acked": 0}
    assert payload["pending_count"] == 1

    # 跨 owner：读写都 404（不泄露存在性）
    hidden_post = _post_message(world, other, run_id, body="越权指令")
    assert hidden_post.status == 404, hidden_post.payload
    assert hidden_post.payload["code"] == "agent_run_not_found"
    hidden_list = _list_messages(world, other, run_id)
    assert hidden_list.status == 404, hidden_list.payload
    assert hidden_list.payload["code"] == "agent_run_not_found"

    # 未认证 401 / 未知参数 400 / 非法 status 400
    unauth = world.get(f"/v1/agent-runs/{run_id}/messages")
    assert unauth.status == 401
    bogus = _list_messages(world, token, run_id, "bogus=1")
    assert bogus.status == 400, bogus.payload
    bad_status = _list_messages(world, token, run_id, "status=weird")
    assert bad_status.status == 400, bad_status.payload

    # 同 run 非空 request_id 幂等：重复返回原行 created=false
    again = _post_message(world, token, run_id, body="先看测试失败日志", request_id="m-rid-1")
    assert again.status == 201
    again_same = _post_message(world, token, run_id, body="先看测试失败日志", request_id="m-rid-1")
    assert again_same.status == 200, again_same.payload
    assert again_same.payload["created"] is False
    assert again_same.payload["message_id"] == again.payload["message_id"]
    listed2 = _list_messages(world, token, run_id)
    assert len(listed2.payload["items"]) == 2


def test_message_body_validation_rejects_without_persisting(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="m-val").payload
    run_id = run["run_id"]

    empty = _post_message(world, token, run_id, body="   \n ")
    assert empty.status == 400, empty.payload
    assert empty.payload["code"] == "invalid_argument"

    too_long = _post_message(world, token, run_id, body="字" * (run_messages.MAX_MESSAGE_BODY_LEN + 1))
    assert too_long.status == 400, too_long.payload
    assert too_long.payload["code"] == "invalid_argument"
    assert too_long.payload["details"]["reason"] == "message_body_too_long"

    secret = _post_message(world, token, run_id, body="token = " + _FAKE_TOKEN)
    assert secret.status == 400, secret.payload
    assert secret.payload["code"] == "message_secret_detected"

    bad_kind = _post_message(world, token, run_id, body="ok", kind="command")
    assert bad_kind.status == 400, bad_kind.payload
    assert bad_kind.payload["code"] == "invalid_argument"

    missing_body = _post_message(world, token, run_id, kind="note")
    assert missing_body.status == 400, missing_body.payload

    listed = _list_messages(world, token, run_id)
    assert listed.status == 200
    assert listed.payload["items"] == []


def test_message_rejected_on_terminal_run(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="m-term").payload
    run_id = run["run_id"]
    cancelled = _call(world, "POST", f"/v1/agent-runs/{run_id}/cancel", token=token, body={})
    assert cancelled.status == 200, cancelled.payload

    late = _post_message(world, token, run_id, body="太晚了")
    assert late.status == 409, late.payload
    assert late.payload["code"] == "run_not_active"


def test_parent_run_owner_may_send_child_owner_isolation_is_domain_rule(world: World) -> None:
    """父 run owner 可向子 run 发（域层）；陌生 uid 一律 404。"""
    conn = world.writer()
    try:
        parent = store.create_run(
            conn,
            kind="manual",
            trigger_kind="manual",
            owner_uid="parent-owner",
            owner_profile="profile-alpha",
            created_by_uid="parent-owner",
            now_ms=1_700_000_000_000,
        )
        child = store.create_run(
            conn,
            kind="subagent",
            trigger_kind="subagent",
            parent_run_id=parent["run_id"],
            owner_uid="child-owner",
            created_by_uid="child-owner",
            now_ms=1_700_000_001_000,
        )
        ok = run_messages.create_message(
            conn,
            viewer_uid="parent-owner",
            run_id=child["run_id"],
            body="父 run 的补充指令",
            now_ms=1_700_000_002_000,
        )
        assert ok["created"] is True
        assert ok["message"]["sender_uid"] == "parent-owner"
        with pytest.raises(run_messages.MessageError) as exc:
            run_messages.create_message(
                conn,
                viewer_uid="stranger",
                run_id=child["run_id"],
                body="看看",
                now_ms=1_700_000_003_000,
            )
        assert exc.value.code == "agent_run_not_found"
    finally:
        conn.close()


# ── 2. checkpoint 边界投递 ────────────────────────────────────────────────


def test_checkpoint_boundary_delivers_queued_messages_once(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="m-cp").payload
    run_id = run["run_id"]
    attempt = _claim(world, token, run_id).payload["attempt"]

    posted = _post_message(world, token, run_id, body="在 checkpoint 处读取我", kind="note")
    assert posted.status == 201
    message_id = posted.payload["message_id"]

    # 入队后仍未投递（不会并发推送）
    before = _list_messages(world, token, run_id).payload
    assert before["counts"] == {"queued": 1, "delivered": 0, "acked": 0}

    cp = _checkpoint(
        world, token, run_id, idempotency_key="cp-deliver-1", attempt_id=attempt["attempt_id"]
    )
    assert cp.status == 201, cp.payload
    checkpoint_id = cp.payload["checkpoint"]["checkpoint_id"]
    delivered = cp.payload["messages"]
    assert [item["message_id"] for item in delivered] == [message_id]
    assert delivered[0]["status"] == "delivered"
    assert delivered[0]["delivered_checkpoint_id"] == checkpoint_id
    assert delivered[0]["delivered_at_ms"] is not None

    # GET 默认仍可见（delivered 未 ack）
    listed = _list_messages(world, token, run_id).payload
    assert listed["counts"]["queued"] == 0
    assert listed["counts"]["delivered"] == 1
    assert listed["items"][0]["status"] == "delivered"

    # 同一 checkpoint 幂等重放：created=false 且不重复投递
    replay = _checkpoint(
        world, token, run_id, idempotency_key="cp-deliver-1", attempt_id=attempt["attempt_id"]
    )
    assert replay.status == 200, replay.payload
    assert replay.payload["created"] is False
    assert replay.payload["messages"] == []
    still_one = _list_messages(world, token, run_id).payload
    assert still_one["counts"]["delivered"] == 1


def test_checkpoint_failure_does_not_deliver_then_success_does(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="m-cpfail").payload
    run_id = run["run_id"]
    _claim(world, token, run_id)
    message_id = _post_message(world, token, run_id, body="失败边界不能丢也不能提前投").payload[
        "message_id"
    ]

    # 旧 / 过期 attempt 触发 checkpoint 拒绝：事务失败 ⇒ 消息仍 queued
    failed = _checkpoint(
        world, token, run_id, attempt_id="ara_stale", idempotency_key="cp-fail-1"
    )
    assert failed.status == 409, failed.payload
    assert failed.payload["code"] == "stale_attempt"
    still = _list_messages(world, token, run_id).payload
    assert still["counts"] == {"queued": 1, "delivered": 0, "acked": 0}
    assert still["items"][0]["delivered_checkpoint_id"] is None

    delivered = _checkpoint(world, token, run_id, idempotency_key="cp-fail-1")
    assert delivered.status == 201, delivered.payload
    assert [item["message_id"] for item in delivered.payload["messages"]] == [message_id]
    after = _list_messages(world, token, run_id).payload
    assert after["counts"] == {"queued": 0, "delivered": 1, "acked": 0}


def test_enqueue_does_not_touch_run_status_or_version(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="m-norun").payload
    run_id = run["run_id"]
    before = _run_row(world, run_id)
    posted = _post_message(world, token, run_id, body="只入队")
    assert posted.status == 201
    after = _run_row(world, run_id)
    assert after["status"] == before["status"]
    assert after["version"] == before["version"]
    assert after == before


def test_dry_run_checkpoint_does_not_deliver(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="m-dry").payload
    run_id = run["run_id"]
    _claim(world, token, run_id)
    _post_message(world, token, run_id, body="dry_run 不该拿到我")

    cp = _checkpoint(
        world, token, run_id, kind="dry_run", step_key="dry-1", idempotency_key="cp-dry-1"
    )
    assert cp.status == 201, cp.payload
    assert cp.payload["messages"] == []
    listed = _list_messages(world, token, run_id).payload
    assert listed["counts"] == {"queued": 1, "delivered": 0, "acked": 0}


def test_pause_boundary_checkpoint_delivers_then_resume_delivers_new_messages(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="m-resume").payload
    run_id = run["run_id"]
    attempt = _claim(world, token, run_id).payload["attempt"]
    first = _post_message(world, token, run_id, body="暂停前入队").payload["message_id"]

    paused_req = _call(
        world, "POST", f"/v1/agent-runs/{run_id}/pause", token=token, body={"reason": "check"}
    )
    assert paused_req.status == 200, paused_req.payload

    cp = _checkpoint(
        world, token, run_id, idempotency_key="cp-pause-1", attempt_id=attempt["attempt_id"]
    )
    assert cp.status == 201, cp.payload
    assert cp.payload["paused"] is True
    assert cp.payload["run"]["status"] == "interrupted"
    checkpoint_id = cp.payload["checkpoint"]["checkpoint_id"]
    assert [item["message_id"] for item in cp.payload["messages"]] == [first]

    verified = _verify_checkpoint(world, token, run_id, checkpoint_id)
    assert verified.status == 200, verified.payload

    second = _post_message(world, token, run_id, body="恢复时交给我").payload["message_id"]
    resumed = _call(world, "POST", f"/v1/agent-runs/{run_id}/resume", token=token, body={})
    assert resumed.status == 200, resumed.payload
    assert resumed.payload["run"]["status"] == "running"
    delivered = resumed.payload["messages"]
    assert [item["message_id"] for item in delivered] == [second]
    assert delivered[0]["status"] == "delivered"
    assert delivered[0]["delivered_checkpoint_id"] == checkpoint_id

    listed = _list_messages(world, token, run_id).payload
    assert listed["counts"] == {"queued": 0, "delivered": 2, "acked": 0}


# ── 3. ack ────────────────────────────────────────────────────────────────


def test_ack_requires_delivery_and_active_attempt_and_is_idempotent(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="m-ack").payload
    run_id = run["run_id"]
    attempt = _claim(world, token, run_id).payload["attempt"]
    attempt_id = attempt["attempt_id"]

    pending = _post_message(world, token, run_id, body="还没投递").payload["message_id"]
    early = _ack_messages(world, token, run_id, attempt_id=attempt_id, message_ids=[pending])
    assert early.status == 409, early.payload
    assert early.payload["code"] == "message_not_delivered"

    _checkpoint(world, token, run_id, idempotency_key="cp-ack-1")
    queued_later = _post_message(world, token, run_id, body="之后才入队").payload["message_id"]

    acked = _ack_messages(world, token, run_id, attempt_id=attempt_id, message_ids=[pending])
    assert acked.status == 200, acked.payload
    assert acked.payload["acked_message_ids"] == [pending]
    assert acked.payload["counts"] == {"queued": 1, "delivered": 0, "acked": 1}
    assert acked.payload["pending_count"] == 1

    acked_row = _list_messages(world, token, run_id, "status=acked").payload["items"]
    assert [item["message_id"] for item in acked_row] == [pending]
    first_acked_at = acked_row[0]["acked_at_ms"]
    assert first_acked_at is not None

    # 幂等：已 ack 的保留首次时间
    again = _ack_messages(world, token, run_id, attempt_id=attempt_id, message_ids=[pending])
    assert again.status == 200, again.payload
    assert again.payload["acked_message_ids"] == []
    assert again.payload["already_acked_message_ids"] == [pending]
    after = _list_messages(world, token, run_id, "status=acked").payload["items"]
    assert after[0]["acked_at_ms"] == first_acked_at

    # 仍 queued 的消息不会被 all=true 顺手 ack；missing 照常回报
    all_ack = _ack_messages(
        world, token, run_id, attempt_id=attempt_id, message_ids=[queued_later, "arm_missing"]
    )
    assert all_ack.status == 409, all_ack.payload
    assert all_ack.payload["code"] == "message_not_delivered"

    missing = _ack_messages(world, token, run_id, attempt_id=attempt_id, message_ids=["arm_missing"])
    assert missing.status == 200, missing.payload
    assert missing.payload["missing_message_ids"] == ["arm_missing"]

    # 非当前 active attempt ⇒ stale_attempt
    stale = _ack_messages(world, token, run_id, attempt_id="ara_stale", message_ids=[pending])
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "stale_attempt"

    # 缺 id 且无 all ⇒ 400
    nothing = _ack_messages(world, token, run_id, attempt_id=attempt_id)
    assert nothing.status == 400, nothing.payload

    # 非 owner ⇒ 404
    other = _human(world, "u2")
    hidden = _ack_messages(world, other, run_id, attempt_id=attempt_id, message_ids=[pending])
    assert hidden.status == 404, hidden.payload
    assert hidden.payload["code"] == "agent_run_not_found"


# ── 4. 分支干预 ───────────────────────────────────────────────────────────


def test_branch_pause_is_idempotent_and_targets_current_run_only(world: World) -> None:
    token = _human(world, "u1")
    branch, run = _seed_branch(world)
    assert run is not None
    branch_id = branch["branch_id"]
    run_id = run["run_id"]

    pause = _call(
        world, "POST", f"/v1/agent-branches/{branch_id}/pause", token=token, body={"reason": "检查"}
    )
    assert pause.status == 200, pause.payload
    assert pause.payload["branch_id"] == branch_id
    assert pause.payload["newly_paused"] is True
    assert pause.payload["run"]["run_id"] == run_id
    assert pause.payload["run"]["paused_at_ms"] is not None
    assert pause.payload["affected_run_ids"] == [run_id]

    again = _call(world, "POST", f"/v1/agent-branches/{branch_id}/pause", token=token, body={})
    assert again.status == 200, again.payload
    assert again.payload["newly_paused"] is False


def test_branch_resume_returns_pending_messages(world: World) -> None:
    token = _human(world, "u1")
    branch, run = _seed_branch(
        world, run_status="interrupted", workspace_ref=_git_workspace(world)
    )
    assert run is not None
    branch_id = branch["branch_id"]
    run_id = run["run_id"]

    conn = world.writer()
    try:
        cp = store.create_checkpoint(
            conn,
            run_id,
            kind="step",
            step_key="s1",
            state={"k": 1},
            state_digest="sha256:state",
            idempotency_key="cp-branch-resume",
            now_ms=1_700_000_002_000,
        )
        store.mark_checkpoint_verified(conn, cp["checkpoint_id"])
        current = store.get_run(conn, run_id) or run
        store.update_run(
            conn,
            run_id,
            expected_version=int(current["version"]),
            status="interrupted",
            active_attempt_id=None,
            current_checkpoint_id=cp["checkpoint_id"],
            now_ms=1_700_000_002_100,
        )
        conn.commit()
    finally:
        conn.close()

    sent = _call(
        world,
        "POST",
        f"/v1/agent-branches/{branch_id}/messages",
        token=token,
        body={"body": "恢复后先跑回归"},
    )
    assert sent.status == 201, sent.payload
    assert sent.payload["branch_id"] == branch_id
    assert sent.payload["run_id"] == run_id
    assert sent.payload["status"] == "queued"

    resumed = _call(world, "POST", f"/v1/agent-branches/{branch_id}/resume", token=token, body={})
    assert resumed.status == 200, resumed.payload
    assert resumed.payload["branch_id"] == branch_id
    assert resumed.payload["run"]["status"] == "running"
    messages = resumed.payload["messages"]
    assert [item["message_id"] for item in messages] == [sent.payload["message_id"]]
    assert messages[0]["status"] == "delivered"


def test_branch_cancel_cascades_subtree_and_reports_scope(world: World) -> None:
    token = _human(world, "u1")
    branch, root = _seed_branch(world, run_status="running")
    assert root is not None
    branch_id = branch["branch_id"]
    root_id = root["run_id"]

    conn = world.writer()
    try:
        child = store.create_run(
            conn,
            kind="subagent",
            trigger_kind="subagent",
            parent_run_id=root_id,
            owner_uid="u1",
            owner_profile="profile-alpha",
            role="executor",
            status="running",
            now_ms=1_700_000_002_000,
        )
        store.update_run(
            conn,
            child["run_id"],
            expected_version=int(child["version"]),
            status="running",
            now_ms=1_700_000_002_500,
        )
        conn.commit()
    finally:
        conn.close()

    cancelled = _call(
        world,
        "POST",
        f"/v1/agent-branches/{branch_id}/cancel",
        token=token,
        body={"reason": "方向错了"},
    )
    assert cancelled.status == 200, cancelled.payload
    assert cancelled.payload["branch_id"] == branch_id
    assert cancelled.payload["run_id"] == root_id
    assert cancelled.payload["status"] == "cancelled"
    assert cancelled.payload["run"]["status"] == "cancelled"
    assert set(cancelled.payload["cancelled_run_ids"]) == {root_id, child["run_id"]}
    assert cancelled.payload["unchanged_run_ids"] == []
    assert _run_row(world, root_id)["status"] == "cancelled"
    assert _run_row(world, child["run_id"])["status"] == "cancelled"

    # 分支所有 run 已终态 ⇒ 不再可操作
    again = _call(world, "POST", f"/v1/agent-branches/{branch_id}/cancel", token=token, body={})
    assert again.status == 409, again.payload
    assert again.payload["code"] == "branch_no_active_run"


def test_branch_terminal_no_run_and_owner_isolation(world: World) -> None:
    token = _human(world, "u1")
    other = _human(world, "u2")

    merged, _ = _seed_branch(world, state="merged", with_run=False)
    terminal = _call(
        world, "POST", f"/v1/agent-branches/{merged['branch_id']}/pause", token=token, body={}
    )
    assert terminal.status == 409, terminal.payload
    assert terminal.payload["code"] == "branch_not_active"

    empty, _ = _seed_branch(world, with_run=False)
    no_run = _call(
        world,
        "POST",
        f"/v1/agent-branches/{empty['branch_id']}/messages",
        token=token,
        body={"body": "没有 run"},
    )
    assert no_run.status == 409, no_run.payload
    assert no_run.payload["code"] == "branch_no_active_run"

    live, _ = _seed_branch(world)
    hidden_pause = _call(
        world, "POST", f"/v1/agent-branches/{live['branch_id']}/pause", token=other, body={}
    )
    assert hidden_pause.status == 404, hidden_pause.payload
    assert hidden_pause.payload["code"] == "agent_branch_not_found"
    hidden_msg = _call(
        world,
        "POST",
        f"/v1/agent-branches/{live['branch_id']}/messages",
        token=other,
        body={"body": "越权"},
    )
    assert hidden_msg.status == 404, hidden_msg.payload
    unknown = _call(
        world, "POST", "/v1/agent-branches/ab_missing/pause", token=token, body={}
    )
    assert unknown.status == 404, unknown.payload
    assert unknown.payload["code"] == "agent_branch_not_found"


# ── 5. 迁移 047 双真源 ────────────────────────────────────────────────────


def test_migration_047_exists_in_both_sources() -> None:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    migration = os.path.join(root, "src", "shepherd", "migrations", "047_agent_run_messages.sql")
    assert os.path.exists(migration)
    with open(migration, encoding="utf-8") as handle:
        sql = handle.read()
    assert "CREATE TABLE IF NOT EXISTS agent_run_messages" in sql
    db_py = os.path.join(root, "src", "shepherd", "flow", "db.py")
    with open(db_py, encoding="utf-8") as handle:
        db_src = handle.read()
    assert "CREATE TABLE IF NOT EXISTS agent_run_messages" in db_src
