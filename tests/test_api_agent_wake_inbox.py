"""0.3.0 · S2c1 —— observability：wake inbox / run.progress / tree / wait。

真源：``docs/contracts/api-v1.yaml``（``/v1/agent-runs/{runId}/wake-inbox*``、
``.../progress``、``.../tree``、``.../wait``、``/v1/agent-branches/{branchId}/tree``）
+ 设计 ``docs/design/agent-branches.md`` §18.2（状态是唯一真相：终态 / 可操作 waiting
写 event，按 ``parent_run_id`` 投递父 run wake inbox；可重放、可去重）。

覆盖判据：

1. 子 run 终态（succeeded / failed）与可操作 waiting（needs_input / approval /
   budget_exhausted）投递父 run wake inbox；根 run 不投递；去重幂等。
2. 取消级联：被取消的子 run 也投递父 run；父 run 自身无父 ⇒ 无自唤醒。
3. 父崩溃恢复：claim / resume 按 parent 扫子 run 补齐缺失 inbox 行，并消费收件箱
   （``consumed_at_ms``）。
4. progress：append-only ``run.progress``；不改 ``run.status`` / ``version``；
   只允许当前 active attempt 写；截断 + 密钥模式 400 ``progress_secret_detected``。
5. 读侧：tree 节点 name（树内路径）/ 同 role 兄弟后缀 / latest_progress；
   wait 终态立即返回、超时 timed_out；wake-inbox 默认只返未 ack。
6. ack：按 wake_id / wake_ids / all；幂等；missing；owner 隔离 404。
7. 迁移 046：表在两个真源（迁移文件 + db.py 自愈）都存在；唯一键去重。
8. 老库缺表降级：finish 不报错、inbox 空列表。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import agent_run_lifecycle as lifecycle
from shepherd.flow import agent_wake_inbox as wake_inbox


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


def _finish(
    world: World, token: str, run_id: str, attempt_id: str, status: str, **extra: Any
):
    return _call(
        world,
        "POST",
        f"/v1/agent-runs/{run_id}/attempts/{attempt_id}/finish",
        token=token,
        body={"status": status, **extra},
    )


def _cancel(world: World, token: str, run_id: str, **body: Any):
    return _call(
        world, "POST", f"/v1/agent-runs/{run_id}/cancel", token=token, body=body or None
    )


def _progress(
    world: World,
    token: str,
    run_id: str,
    *,
    attempt_id: str,
    step: str = "step-1",
    summary: str = "doing things",
    percent: Any = None,
    **extra: Any,
):
    body: dict[str, Any] = {"attempt_id": attempt_id, "step": step, "summary": summary, **extra}
    if percent is not None:
        body["percent"] = percent
    return _call(world, "POST", f"/v1/agent-runs/{run_id}/progress", token=token, body=body)


def _inbox(world: World, token: str, run_id: str, query: str = ""):
    suffix = f"?{query}" if query else ""
    return world.get(f"/v1/agent-runs/{run_id}/wake-inbox{suffix}", token=token)


def _ack(world: World, token: str, run_id: str, body: dict[str, Any] | None = None):
    return _call(
        world,
        "POST",
        f"/v1/agent-runs/{run_id}/wake-inbox:ack",
        token=token,
        body=body if body is not None else {},
    )


def _child_succeeded(world: World, token: str, parent_id: str, **extra: Any) -> dict[str, Any]:
    child = _create(world, token, parent_run_id=parent_id, **extra).payload
    attempt = _claim(world, token, child["run_id"]).payload["attempt"]
    done = _finish(world, token, child["run_id"], attempt["attempt_id"], "succeeded")
    assert done.status == 200, done.payload
    return child


# ── 1. 投递 / 去重 ────────────────────────────────────────────────────────


_FAKE_TOKEN = "s" + "k-" + "abc" + "x" * 20 + "wxyz"
_FAKE_KEY = "s" + "k-" + "key" + "a" * 20 + "3456"


def test_child_succeeded_delivers_wake_to_parent_inbox(world: World) -> None:
    token = _human(world, "u1")
    parent = _create(world, token, request_id="p1").payload
    child = _child_succeeded(world, token, parent["run_id"], role="executor")

    inbox = _inbox(world, token, parent["run_id"])
    assert inbox.status == 200, inbox.payload
    assert inbox.payload["run_id"] == parent["run_id"]
    assert inbox.payload["pending_count"] == 1
    items = inbox.payload["items"]
    assert len(items) == 1
    wake = items[0]
    assert wake["kind"] == "run.succeeded"
    assert wake["source_run_id"] == child["run_id"]
    assert wake["event_id"]
    assert wake["payload"]["status"] == "succeeded"
    assert wake["acked_at_ms"] is None
    assert wake["wake_id"].startswith("awi_")

    # 根 run 本身没有父 ⇒ 自己名下的 inbox 是空的
    assert _inbox(world, token, child["run_id"]).payload["items"] == []

    # 补齐可重放：再扫一次不产生重复（唯一键去重）
    conn = world.writer()
    try:
        assert wake_inbox.backfill_for_parent(conn, parent["run_id"], now_ms=1) == 0
        conn.commit()
    finally:
        conn.close()
    assert len(_inbox(world, token, parent["run_id"]).payload["items"]) == 1


def test_child_waiting_actionable_delivers_wake_with_reason(world: World) -> None:
    token = _human(world, "u1")
    parent = _create(world, token, request_id="p2").payload
    child = _create(world, token, request_id="c2", parent_run_id=parent["run_id"]).payload
    attempt = _claim(world, token, child["run_id"]).payload["attempt"]
    waiting = _finish(
        world, token, child["run_id"], attempt["attempt_id"], "waiting",
        waiting_reason="needs_input",
    )
    assert waiting.status == 200, waiting.payload

    items = _inbox(world, token, parent["run_id"]).payload["items"]
    assert len(items) == 1
    assert items[0]["kind"] == "run.waiting"
    assert items[0]["payload"]["waiting_reason"] == "needs_input"


def test_payload_is_scrubbed_of_secret_patterns(world: World) -> None:
    sanitized = wake_inbox.sanitize_payload(
        {
            "status": "failed",
            "reason": "token = " + _FAKE_TOKEN,
            "unknown_key": "should be dropped",
            "status_note": "x" * 500,
        }
    )
    assert _FAKE_TOKEN not in json.dumps(sanitized)
    assert sanitized["reason"] == "[redacted]"
    assert "unknown_key" not in sanitized


def test_cancel_cascade_delivers_wake_for_cancelled_children(world: World) -> None:
    token = _human(world, "u1")
    parent = _create(world, token, request_id="p3").payload
    child = _create(world, token, request_id="c3", parent_run_id=parent["run_id"]).payload
    response = _cancel(world, token, parent["run_id"], reason="stop")
    assert response.status == 200, response.payload

    items = _inbox(world, token, parent["run_id"]).payload["items"]
    assert len(items) == 1
    assert items[0]["kind"] == "run.cancelled"
    assert items[0]["source_run_id"] == child["run_id"]


# ── 2. 父崩溃补齐 + 消费 ──────────────────────────────────────────────────


def test_claim_backfills_missing_wake_and_marks_consumed(world: World) -> None:
    token = _human(world, "u1")
    parent = _create(world, token, request_id="p4").payload
    child = _child_succeeded(world, token, parent["run_id"])

    # 模拟父崩溃时投递丢失：直接删掉 inbox 行
    conn = world.writer()
    try:
        conn.execute("DELETE FROM agent_wake_inbox WHERE run_id = ?", (parent["run_id"],))
        conn.commit()
    finally:
        conn.close()
    assert _inbox(world, token, parent["run_id"]).payload["items"] == []

    # 父 run 重新 claim ⇒ 按 parent 扫子 run 补齐 + 消费收件箱
    claimed = _claim(world, token, parent["run_id"], worker_id="w-parent")
    assert claimed.status == 200, claimed.payload

    inbox = _inbox(world, token, parent["run_id"], "include_consumed=true")
    assert inbox.status == 200, inbox.payload
    items = inbox.payload["items"]
    assert len(items) == 1
    assert items[0]["source_run_id"] == child["run_id"]
    assert items[0]["consumed_at_ms"] is not None
    assert items[0]["acked_at_ms"] is None
    assert inbox.payload["pending_count"] == 1


def test_resume_backfills_missing_wake_for_parent(world: World) -> None:
    token = _human(world, "u1")
    parent = _create(world, token, request_id="p5").payload
    attempt = _claim(world, token, parent["run_id"]).payload["attempt"]
    # 父跑起来并落一个 verified checkpoint + pause，才能 resume
    cp = _call(
        world,
        "POST",
        f"/v1/agent-runs/{parent['run_id']}/checkpoints",
        token=token,
        body={"attempt_id": attempt["attempt_id"], "step_key": "step-1"},
    )
    assert cp.status in (200, 201), cp.payload
    checkpoint = cp.payload["checkpoint"]
    verified = _call(
        world,
        "POST",
        f"/v1/agent-runs/{parent['run_id']}/checkpoints/{checkpoint['checkpoint_id']}/verify",
        token=token,
        body={},
    )
    assert verified.status == 200, verified.payload
    paused = _call(
        world, "POST", f"/v1/agent-runs/{parent['run_id']}/pause", token=token, body={}
    )
    assert paused.status == 200, paused.payload

    # 父 run 处于 interrupted / waiting 才能 resume；这里直接把 run 置 interrupted
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE agent_runs SET status = 'interrupted', active_attempt_id = NULL WHERE run_id = ?",
            (parent["run_id"],),
        )
        conn.execute(
            "UPDATE agent_attempts SET status = 'interrupted' WHERE attempt_id = ?",
            (attempt["attempt_id"],),
        )
        conn.commit()
    finally:
        conn.close()

    # 子 run 在父之外跑完 → 投递一条 wake；随后删掉模拟父崩溃丢投递
    child = _child_succeeded(world, token, parent["run_id"])
    conn = world.writer()
    try:
        conn.execute("DELETE FROM agent_wake_inbox WHERE run_id = ?", (parent["run_id"],))
        conn.commit()
    finally:
        conn.close()

    resumed = _call(
        world,
        "POST",
        f"/v1/agent-runs/{parent['run_id']}/resume",
        token=token,
        body={"checkpoint_id": checkpoint["checkpoint_id"], "worker_id": "w-resume"},
    )
    assert resumed.status == 200, resumed.payload

    items = _inbox(world, token, parent["run_id"], "include_consumed=true").payload["items"]
    assert len(items) == 1
    assert items[0]["source_run_id"] == child["run_id"]
    assert items[0]["consumed_at_ms"] is not None


# ── 3. progress ──────────────────────────────────────────────────────────


def test_progress_appends_event_and_keeps_run_status_unchanged(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="prog-1").payload
    attempt = _claim(world, token, run["run_id"]).payload["attempt"]
    before = world.get(f"/v1/agent-runs/{run['run_id']}", token=token).payload["run"]

    response = _progress(
        world,
        token,
        run["run_id"],
        attempt_id=attempt["attempt_id"],
        step="analyze",
        summary="已读取 3 个文件",
        percent=40,
    )
    assert response.status == 201, response.payload
    body = response.payload
    assert body["run_id"] == run["run_id"]
    assert body["step"] == "analyze"
    assert body["percent"] == 40
    assert body["summary"] == "已读取 3 个文件"
    assert body["truncated"] is False
    assert body["event"]["event_type"] == "run.progress"
    assert body["event"]["payload"]["attempt_no"] == 1

    after_detail = world.get(f"/v1/agent-runs/{run['run_id']}", token=token).payload
    after = after_detail["run"]
    assert after["status"] == "running"
    assert after["version"] == before["version"]
    assert [ev["event_type"] for ev in after_detail["events"]].count("run.progress") == 1


def test_progress_truncates_and_rejects_secret_and_stale_attempt(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="prog-2").payload
    attempt = _claim(world, token, run["run_id"]).payload["attempt"]

    long = _progress(
        world,
        token,
        run["run_id"],
        attempt_id=attempt["attempt_id"],
        step="s" * 200,
        summary="x" * 600,
    )
    assert long.status == 201, long.payload
    assert long.payload["truncated"] is True
    assert len(long.payload["step"]) == lifecycle.MAX_PROGRESS_STEP_LEN
    assert len(long.payload["summary"]) == lifecycle.MAX_PROGRESS_SUMMARY_LEN

    secret = _progress(
        world,
        token,
        run["run_id"],
        attempt_id=attempt["attempt_id"],
        step="ok",
        summary="my key is " + _FAKE_KEY,
    )
    assert secret.status == 400, secret.payload
    assert secret.payload["code"] == "progress_secret_detected"

    stale = _progress(
        world, token, run["run_id"], attempt_id="ara_does_not_exist", step="x", summary="y"
    )
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "stale_attempt"

    bad_pct = _progress(
        world, token, run["run_id"], attempt_id=attempt["attempt_id"], percent=150
    )
    assert bad_pct.status == 400, bad_pct.payload
    assert bad_pct.payload["code"] == "invalid_argument"

    unknown = _progress(
        world, token, run["run_id"], attempt_id=attempt["attempt_id"], bogus="1"
    )
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["code"] == "invalid_argument"

    # 密钥尝试不落库（事件数只算成功的两条：截断 1 条）
    events = world.get(f"/v1/agent-runs/{run['run_id']}", token=token).payload["events"]
    progress_events = [ev for ev in events if ev["event_type"] == "run.progress"]
    assert len(progress_events) == 1
    assert _FAKE_KEY not in json.dumps(events)


def test_progress_is_owner_isolated(world: World) -> None:
    owner = _human(world, "u1")
    other = _human(world, "u2")
    run = _create(world, owner, request_id="prog-iso").payload
    attempt = _claim(world, owner, run["run_id"]).payload["attempt"]
    hidden = _progress(
        world, other, run["run_id"], attempt_id=attempt["attempt_id"], step="s", summary="x"
    )
    assert hidden.status == 404, hidden.payload
    assert hidden.payload["code"] == "agent_run_not_found"


# ── 4. wake inbox 读 / ack ───────────────────────────────────────────────


def test_wake_inbox_ack_semantics_and_idempotency(world: World) -> None:
    token = _human(world, "u1")
    parent = _create(world, token, request_id="p-ack").payload
    first = _child_succeeded(world, token, parent["run_id"], role="executor")
    second = _child_succeeded(world, token, parent["run_id"], role="executor")

    items = _inbox(world, token, parent["run_id"]).payload["items"]
    assert len(items) == 2
    first_wake = next(it for it in items if it["source_run_id"] == first["run_id"])
    second_wake = next(it for it in items if it["source_run_id"] == second["run_id"])

    ack_one = _ack(world, token, parent["run_id"], {"wake_id": first_wake["wake_id"]})
    assert ack_one.status == 200, ack_one.payload
    assert ack_one.payload["acked_wake_ids"] == [first_wake["wake_id"]]
    assert ack_one.payload["pending_count"] == 1

    again = _ack(world, token, parent["run_id"], {"wake_ids": [first_wake["wake_id"]]})
    assert again.status == 200, again.payload
    assert again.payload["already_acked_wake_ids"] == [first_wake["wake_id"]]
    assert again.payload["acked_wake_ids"] == []

    missing = _ack(
        world,
        token,
        parent["run_id"],
        {"wake_ids": ["awi_missing", second_wake["wake_id"]]},
    )
    assert missing.status == 200, missing.payload
    assert missing.payload["missing_wake_ids"] == ["awi_missing"]
    assert missing.payload["acked_wake_ids"] == [second_wake["wake_id"]]
    assert missing.payload["pending_count"] == 0

    # 默认只返未 ack；include_consumed=true 看到全部（含 acked_at_ms）
    assert _inbox(world, token, parent["run_id"]).payload["items"] == []
    all_items = _inbox(world, token, parent["run_id"], "include_consumed=true").payload["items"]
    assert len(all_items) == 2
    assert all(it["acked_at_ms"] is not None for it in all_items)

    bad = _ack(world, token, parent["run_id"], {"bogus": 1})
    assert bad.status == 400, bad.payload
    empty = _ack(world, token, parent["run_id"], {})
    assert empty.status == 400, empty.payload
    assert empty.payload["code"] == "invalid_argument"


def test_wake_inbox_routes_require_auth_and_owner_visibility(world: World) -> None:
    owner = _human(world, "u1")
    other = _human(world, "u2")
    parent = _create(world, owner, request_id="p-iso").payload
    _child_succeeded(world, owner, parent["run_id"])

    hidden = _inbox(world, other, parent["run_id"])
    assert hidden.status == 404, hidden.payload
    assert hidden.payload["code"] == "agent_run_not_found"
    hidden_ack = _ack(world, other, parent["run_id"], {"all": True})
    assert hidden_ack.status == 404, hidden_ack.payload

    assert world.get(f"/v1/agent-runs/{parent['run_id']}/wake-inbox").status == 401
    unknown = _inbox(world, owner, parent["run_id"], "bogus=1")
    assert unknown.status == 400, unknown.payload
    bad_flag = _inbox(world, owner, parent["run_id"], "include_consumed=maybe")
    assert bad_flag.status == 400, bad_flag.payload


# ── 5. tree / wait ───────────────────────────────────────────────────────


def test_run_tree_names_depths_and_progress_projection(world: World) -> None:
    token = _human(world, "u1")
    parent = _create(world, token, request_id="t-parent", role="executor").payload
    child_a = _create(
        world, token, request_id="t-a", parent_run_id=parent["run_id"], role="reviewer"
    ).payload
    child_b = _create(
        world, token, request_id="t-b", parent_run_id=parent["run_id"], role="reviewer"
    ).payload
    grandchild = _create(
        world, token, request_id="t-gc", parent_run_id=child_a["run_id"], role="executor"
    ).payload

    # 给子 run 写一条进度
    attempt = _claim(world, token, child_a["run_id"]).payload["attempt"]
    _progress(
        world, token, child_a["run_id"], attempt_id=attempt["attempt_id"],
        step="review", summary="检查完毕", percent=80,
    )

    tree = world.get(f"/v1/agent-runs/{parent['run_id']}/tree", token=token)
    assert tree.status == 200, tree.payload
    body = tree.payload
    assert body["root_run_id"] == parent["run_id"]
    assert body["count"] == 4
    by_id = {node["run_id"]: node for node in body["nodes"]}
    assert by_id[parent["run_id"]]["name"] == "executor"
    assert by_id[parent["run_id"]]["depth"] == 0
    assert by_id[child_a["run_id"]]["name"] == "executor/reviewer"
    assert by_id[child_b["run_id"]]["name"] == "executor/reviewer#2"
    assert by_id[grandchild["run_id"]]["name"] == "executor/reviewer/executor"
    assert by_id[grandchild["run_id"]]["depth"] == 2
    node = by_id[child_a["run_id"]]
    assert node["latest_step"] == "review"
    assert node["latest_progress"]["summary"] == "检查完毕"
    assert node["latest_progress"]["percent"] == 80

    # owner 隔离 & 未知参数
    other = _human(world, "u2")
    assert world.get(f"/v1/agent-runs/{parent['run_id']}/tree", token=other).status == 404
    assert world.get(
        f"/v1/agent-runs/{parent['run_id']}/tree?bogus=1", token=token
    ).status == 400


def test_wait_returns_on_terminal_and_times_out_on_queued(world: World) -> None:
    token = _human(world, "u1")
    done = _create(world, token, request_id="w-done").payload
    attempt = _claim(world, token, done["run_id"]).payload["attempt"]
    _finish(world, token, done["run_id"], attempt["attempt_id"], "succeeded")

    immediate = world.get(
        f"/v1/agent-runs/{done['run_id']}/wait?timeout_ms=1000&poll_ms=20", token=token
    )
    assert immediate.status == 200, immediate.payload
    assert immediate.payload["terminal"] is True
    assert immediate.payload["timed_out"] is False
    assert immediate.payload["status"] == "succeeded"

    queued = _create(world, token, request_id="w-queued").payload
    timed = world.get(
        f"/v1/agent-runs/{queued['run_id']}/wait?timeout_ms=30&poll_ms=20", token=token
    )
    assert timed.status == 200, timed.payload
    assert timed.payload["terminal"] is False
    assert timed.payload["actionable"] is False
    assert timed.payload["timed_out"] is True

    bad = world.get(
        f"/v1/agent-runs/{queued['run_id']}/wait?timeout_ms=abc", token=token
    )
    assert bad.status == 400, bad.payload


def test_branch_tree_lists_branch_runs(world: World, tmp_path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=env, check=True)
    (repo / "a.py").write_text("print(1)\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, env=env, check=True)

    world.add_project("prj-tree")
    world.add_member("u1", "owner", project_id="prj-tree")
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE projects SET workspace_mode = 'integrated' WHERE id = 'prj-tree'"
        )
        conn.execute(
            "INSERT INTO project_paths (project_id, name, path, role) VALUES (?, 'repo', ?, 'primary')",
            ("prj-tree", str(repo)),
        )
        conn.commit()
    finally:
        conn.close()

    token = _human(world, "u1")
    branch_res = _call(
        world,
        "POST",
        "/v1/agent-branches",
        token=token,
        body={"project_id": "prj-tree", "name": "feature-x", "file_scope": ["a.py"]},
    )
    assert branch_res.status == 201, branch_res.payload
    branch = branch_res.payload

    root = _create(
        world, token, request_id="bt-root", project_id="prj-tree",
        branch_id=branch["branch_id"], role="executor",
    ).payload
    child = _create(
        world, token, request_id="bt-child", parent_run_id=root["run_id"], role="reviewer"
    ).payload

    tree = world.get(f"/v1/agent-branches/{branch['branch_id']}/tree", token=token)
    assert tree.status == 200, tree.payload
    body = tree.payload
    assert body["branch"]["branch_id"] == branch["branch_id"]
    by_id = {node["run_id"]: node for node in body["nodes"]}
    assert by_id[root["run_id"]]["name"] == "executor"
    assert by_id[child["run_id"]]["name"] == "executor/reviewer"

    missing = world.get("/v1/agent-branches/ab_missing/tree", token=token)
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "agent_branch_not_found"
    other = _human(world, "u2")
    assert world.get(
        f"/v1/agent-branches/{branch['branch_id']}/tree", token=other
    ).status == 404


# ── 6. 迁移 / 老库降级 ───────────────────────────────────────────────────


def test_migration_046_and_runtime_ddl_define_wake_inbox(world: World) -> None:
    conn = world.writer()
    try:
        cols = {
            row[1] for row in conn.execute("PRAGMA table_info(agent_wake_inbox)").fetchall()
        }
        assert {
            "wake_id",
            "run_id",
            "source_run_id",
            "event_id",
            "kind",
            "payload_json",
            "created_at_ms",
            "consumed_at_ms",
            "acked_at_ms",
        } <= cols
        indexes = conn.execute("PRAGMA index_list(agent_wake_inbox)").fetchall()
        unique_cols = set()
        for idx in indexes:
            if int(idx[2]) == 1:
                names = tuple(
                    r[2]
                    for r in conn.execute(
                        f"PRAGMA index_info({idx[1]})"
                    ).fetchall()
                )
                unique_cols.add(names)
        assert ("run_id", "source_run_id", "event_id") in unique_cols
    finally:
        conn.close()

    migration = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "shepherd"
        / "migrations"
        / "046_agent_wake_inbox.sql"
    )
    text = migration.read_text(encoding="utf-8")
    assert "-- requires-table: agent_runs" in text
    assert "CREATE TABLE IF NOT EXISTS agent_wake_inbox" in text


def test_pre_046_db_degrades_without_500(world: World) -> None:
    token = _human(world, "u1")
    parent = _create(world, token, request_id="old-parent").payload
    child = _create(world, token, request_id="old-child", parent_run_id=parent["run_id"]).payload
    attempt = _claim(world, token, child["run_id"]).payload["attempt"]

    conn = world.writer()
    try:
        conn.execute("DROP TABLE IF EXISTS agent_wake_inbox")
        conn.commit()
    finally:
        conn.close()

    done = _finish(world, token, child["run_id"], attempt["attempt_id"], "succeeded")
    assert done.status == 200, done.payload

    inbox = _inbox(world, token, parent["run_id"])
    assert inbox.status == 200, inbox.payload
    assert inbox.payload["items"] == []
    assert inbox.payload["pending_count"] == 0
