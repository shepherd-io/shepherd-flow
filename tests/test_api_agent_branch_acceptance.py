"""0.3.0 · S2d2 —— 分支验收任务 / 复核结论 / 返工。

真源：``docs/contracts/api-v1.yaml``（``/v1/agent-branches/{branchId}/acceptance-tasks``、
``/review``、``/rework``）+ 设计 ``docs/design/agent-branches.md`` §15
（Acceptance / Review / Rework）。

覆盖判据：

1. **验收任务**：仅 branch ``submitted`` + 有效 handoff 可建；producer run 不能作为
   assignee（``self_acceptance_forbidden``）；同一 delivery 只允许一个 open 任务
   （``acceptance_already_open``）；owner 隔离（跨 owner 404）；未知字段 400。
2. **复核结论**：pass ⇒ branch ``accepted`` + 固化 accepted_head / patch_digest；
   reject ⇒ ``changes_requested``；undecidable ⇒ 保持 ``submitted``；非 assignee 且
   非 solo owner ⇒ 403 ``not_acceptance_assignee``；producer 自审 ⇒ 403
   ``self_acceptance_forbidden``；handoff 陈旧 / 分支头变了 ⇒ 409 ``acceptance_stale``；
   同 verdict 幂等（``deduplicated=true``）、不同 verdict ⇒ 409 ``acceptance_closed``。
3. **返工**：仅 ``changes_requested`` 可返工（否则 409 ``rework_not_allowed``）；同分支
   起新 executor run、旧 run / handoff / acceptance 保留；重复 ``request_id`` 幂等。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import agent_run_handoff as handoff
from shepherd.flow import agent_branch_store as store

PRJ = "prj-acceptance"
OWNER_UID = "uid-acceptance-owner"
OTHER_UID = "uid-acceptance-other"
REVIEWER_UID = "uid-acceptance-reviewer"


def _git(repo: str | Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "LC_ALL": "C",
        }
    )
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def _make_repo(root: Path) -> tuple[Path, str]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path / "workspace"))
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
    body: Any = None,
    headers: dict[str, str] | None = None,
):
    merged = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    merged.setdefault("Content-Type", "application/json")
    if isinstance(body, str):
        raw = body.encode("utf-8")
    else:
        raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle(method, target, merged, raw)


def _setup_project(world: World, repo: Path) -> None:
    world.add_project(PRJ)
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    conn = world.writer()
    try:
        conn.execute("UPDATE projects SET workspace_mode = 'integrated' WHERE id = ?", (PRJ,))
        conn.execute(
            "INSERT INTO project_paths (project_id, name, path, role) VALUES (?, 'repo', ?, 'primary')",
            (PRJ, str(repo)),
        )
        conn.commit()
    finally:
        conn.close()


def _create_run(world: World, token: str, **body: Any):
    body.setdefault("project_id", PRJ)
    body.setdefault("request_id", f"req-{os.urandom(4).hex()}")
    return _call(world, "POST", "/v1/agent-runs", token=token, body=body)


def _claim(world: World, token: str, run_id: str):
    return _call(
        world,
        "POST",
        f"/v1/agent-runs/{run_id}/claim",
        token=token,
        body={"worker_id": "worker-1"},
    )


def _finish(world: World, token: str, run_id: str, attempt_id: str, status: str = "succeeded"):
    return _call(
        world,
        "POST",
        f"/v1/agent-runs/{run_id}/attempts/{attempt_id}/finish",
        token=token,
        body={"status": status},
    )


def _succeeded_run(world: World, token: str, **body: Any) -> dict[str, Any]:
    created = _create_run(world, token, **body)
    assert created.status == 201, created.payload
    run = created.payload
    claim = _claim(world, token, run["run_id"])
    assert claim.status == 200, claim.payload
    attempt_id = claim.payload["attempt"]["attempt_id"]
    done = _finish(world, token, run["run_id"], attempt_id)
    assert done.status == 200, done.payload
    return done.payload["run"]


def _minimal_manifest(run_id: str, **extra: Any) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "version": 1,
        "run_id": run_id,
        "summary": "implemented handoff",
        "changed_files": [],
        "commands": ["pytest -q"],
        "tests": [{"command": "pytest -q", "result": "1 passed", "passed": True}],
        "blockers": [],
    }
    manifest.update(extra)
    return manifest


def _commit_in_worktree(
    branch: dict[str, Any], name: str = "src/app.py", text: str = "print('branch')\n"
) -> str:
    ref = Path(branch["workspace_ref"])
    (ref / name).write_text(text, encoding="utf-8")
    _git(ref, "add", "-A")
    _git(ref, "commit", "-q", "-m", "branch change")
    return _git(ref, "rev-parse", "HEAD").stdout.strip()


def _eng_manifest(branch: dict[str, Any], run_id: str, head: str, **extra: Any) -> dict[str, Any]:
    digest = handoff.compute_patch_digest(
        branch["workspace_ref"], branch["base_snapshot_commit"], head
    )
    manifest = _minimal_manifest(
        run_id,
        branch_id=branch["branch_id"],
        base_commit=branch["base_commit"],
        snapshot_commit=branch["base_snapshot_commit"],
        head_commit=head,
        patch_digest=digest,
        env_fingerprint=branch["env_fingerprint"],
        changed_files=["./src//app.py"],
    )
    manifest.update(extra)
    return manifest


def _submitted_branch(world: World, tmp_path: Path, *, mode: str = "solo"):
    """建仓库 + 项目 + 分支 + 成功的 run + 有效 handoff（branch 进入 submitted）。"""
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    branch_res = _call(
        world,
        "POST",
        "/v1/agent-branches",
        token=token,
        body={
            "project_id": PRJ,
            "name": "b-accept",
            "file_scope": ["src"],
            "coordination_mode": mode,
        },
    )
    assert branch_res.status == 201, branch_res.payload
    branch = branch_res.payload
    run = _succeeded_run(world, token, branch_id=branch["branch_id"])
    head = _commit_in_worktree(branch)
    manifest = _eng_manifest(branch, run["run_id"], head)
    res = _call(
        world,
        "POST",
        f"/v1/agent-runs/{run['run_id']}/handoff",
        token=token,
        body=manifest,
    )
    assert res.status == 201, res.payload
    return repo, token, branch, run, head


def _create_acceptance(world: World, token: str, branch_id: str, **body: Any):
    payload = {
        "assignee_kind": "human",
        "assignee_ref": REVIEWER_UID,
        "criteria_version": "v1",
    }
    payload.update(body)
    return _call(
        world,
        "POST",
        f"/v1/agent-branches/{branch_id}/acceptance-tasks",
        token=token,
        body=payload,
    )


def _review(world: World, token: str, branch_id: str, **body: Any):
    return _call(
        world, "POST", f"/v1/agent-branches/{branch_id}/review", token=token, body=body
    )


def _rework(world: World, token: str, branch_id: str, **body: Any):
    return _call(
        world, "POST", f"/v1/agent-branches/{branch_id}/rework", token=token, body=body
    )


def _branch(world: World, branch_id: str) -> dict[str, Any]:
    conn = world.writer()
    try:
        row = store.get_branch(conn, branch_id)
        assert row is not None
        return row
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════
# ① 验收任务创建
# ══════════════════════════════════════════════════════════════════════════


def test_create_acceptance_task_and_list(world, tmp_path):
    _, token, branch, run, _ = _submitted_branch(world, tmp_path)
    other = _human(world, OTHER_UID)
    branch_id = branch["branch_id"]

    res = _create_acceptance(world, token, branch_id, grant_json={"scope": "review"})
    assert res.status == 201, res.payload
    payload = res.payload
    acceptance = payload["acceptance"]
    assert acceptance["acceptance_id"].startswith("acc-")
    assert acceptance["state"] == "open"
    assert acceptance["verdict"] is None
    assert acceptance["assignee_kind"] == "human"
    assert acceptance["assignee_ref"] == REVIEWER_UID
    assert acceptance["criteria_version"] == "v1"
    assert acceptance["grant"] == {"scope": "review"}
    assert payload["branch_state"] == "submitted"
    assert payload["acceptance_state"] == "pending"

    listed = world.get(f"/v1/agent-branches/{branch_id}/acceptance-tasks", token=token)
    assert listed.status == 200, listed.payload
    assert listed.payload["branch_id"] == branch_id
    assert [item["acceptance_id"] for item in listed.payload["items"]] == [
        acceptance["acceptance_id"]
    ]

    # 事件落到 producer run 上
    detail = world.get(f"/v1/agent-runs/{run['run_id']}", token=token)
    assert detail.status == 200, detail.payload
    event_types = [e["event_type"] for e in detail.payload["events"]]
    assert event_types.count("acceptance.created") == 1

    # owner 隔离：他人读写都 404
    hidden_get = world.get(f"/v1/agent-branches/{branch_id}/acceptance-tasks", token=other)
    assert hidden_get.status == 404
    assert hidden_get.payload["code"] == "agent_branch_not_found"
    hidden_post = _create_acceptance(world, other, branch_id)
    assert hidden_post.status == 404
    assert hidden_post.payload["code"] == "agent_branch_not_found"

    # 未知字段 ⇒ 400
    bad = _call(
        world,
        "POST",
        f"/v1/agent-branches/{branch_id}/acceptance-tasks",
        token=token,
        body={
            "assignee_kind": "human",
            "assignee_ref": REVIEWER_UID,
            "criteria_version": "v1",
            "surprise": 1,
        },
    )
    assert bad.status == 400, bad.payload


def test_create_acceptance_requires_submitted_and_handoff(world, tmp_path):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    branch_res = _call(
        world,
        "POST",
        "/v1/agent-branches",
        token=token,
        body={"project_id": PRJ, "name": "b-open", "file_scope": ["src"]},
    )
    assert branch_res.status == 201, branch_res.payload
    branch = branch_res.payload
    run = _succeeded_run(world, token, branch_id=branch["branch_id"])

    # branch open → 409 branch_not_active
    not_submitted = _create_acceptance(world, token, branch["branch_id"])
    assert not_submitted.status == 409, not_submitted.payload
    assert not_submitted.payload["code"] == "branch_not_active"

    # branch 被置 submitted 但没有 handoff → handoff_missing
    conn = world.writer()
    try:
        fresh = store.get_branch(conn, branch["branch_id"])
        assert fresh is not None
        store.update_branch(
            conn,
            branch["branch_id"],
            expected_version=int(fresh["version"]),
            state="submitted",
        )
    finally:
        conn.close()
    missing = _create_acceptance(world, token, branch["branch_id"])
    assert missing.status == 409, missing.payload
    assert missing.payload["code"] == "handoff_missing"

    # producer run 作为 assignee ⇒ 403 self_acceptance_forbidden
    head = _commit_in_worktree(branch)
    post = _call(
        world,
        "POST",
        f"/v1/agent-runs/{run['run_id']}/handoff",
        token=token,
        body=_eng_manifest(branch, run["run_id"], head),
    )
    assert post.status == 201, post.payload
    forbidden = _create_acceptance(
        world,
        token,
        branch["branch_id"],
        assignee_kind="agent",
        assignee_ref=run["run_id"],
    )
    assert forbidden.status == 403, forbidden.payload
    assert forbidden.payload["code"] == "self_acceptance_forbidden"


def test_create_acceptance_rejects_duplicate_open_task(world, tmp_path):
    _, token, branch, _, _ = _submitted_branch(world, tmp_path)
    branch_id = branch["branch_id"]
    first = _create_acceptance(world, token, branch_id)
    assert first.status == 201, first.payload
    dup = _create_acceptance(world, token, branch_id)
    assert dup.status == 409, dup.payload
    assert dup.payload["code"] == "acceptance_already_open"


# ══════════════════════════════════════════════════════════════════════════
# ② 复核结论
# ══════════════════════════════════════════════════════════════════════════


def test_review_pass_accepts_branch_and_is_idempotent(world, tmp_path):
    _, token, branch, run, head = _submitted_branch(world, tmp_path)
    branch_id = branch["branch_id"]
    created = _create_acceptance(world, token, branch_id)
    assert created.status == 201, created.payload
    acceptance_id = created.payload["acceptance"]["acceptance_id"]

    res = _review(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        verdict="pass",
        reasons=["diff looks good"],
        evidence_json={"checks": ["pytest"]},
    )
    assert res.status == 200, res.payload
    payload = res.payload
    assert payload["verdict"] == "pass"
    assert payload["deduplicated"] is False
    assert payload["branch_state"] == "accepted"
    assert payload["acceptance_state"] == "accepted"
    assert payload["accepted_head_commit"] == head
    assert payload["accepted_patch_digest"]
    assert payload["acceptance"]["state"] == "done"
    assert payload["acceptance"]["verdict"] == "pass"
    assert payload["acceptance"]["decided_at_ms"] is not None
    after = _branch(world, branch_id)
    assert after["state"] == "accepted"
    assert after["accepted_head_commit"] == head

    # 同 verdict 幂等重放
    replay = _review(
        world, token, branch_id, acceptance_id=acceptance_id, verdict="pass", reasons=["again"]
    )
    assert replay.status == 200, replay.payload
    assert replay.payload["deduplicated"] is True
    assert replay.payload["acceptance"]["acceptance_id"] == acceptance_id

    # 不同 verdict ⇒ 409 acceptance_closed
    conflict = _review(
        world, token, branch_id, acceptance_id=acceptance_id, verdict="reject", reasons=["no"]
    )
    assert conflict.status == 409, conflict.payload
    assert conflict.payload["code"] == "acceptance_closed"

    # 事件只落一次
    detail = world.get(f"/v1/agent-runs/{run['run_id']}", token=token)
    assert detail.status == 200, detail.payload
    event_types = [e["event_type"] for e in detail.payload["events"]]
    assert event_types.count("acceptance.reviewed") == 1


def test_review_reject_then_rework_creates_new_run_on_same_branch(world, tmp_path):
    _, token, branch, run, _ = _submitted_branch(world, tmp_path)
    branch_id = branch["branch_id"]
    acceptance_id = _create_acceptance(world, token, branch_id).payload["acceptance"][
        "acceptance_id"
    ]

    rejected = _review(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        verdict="reject",
        reasons=["tests missing"],
    )
    assert rejected.status == 200, rejected.payload
    assert rejected.payload["branch_state"] == "changes_requested"
    assert rejected.payload["acceptance_state"] == "rejected"
    assert rejected.payload["acceptance"]["verdict"] == "reject"
    after_reject = _branch(world, branch_id)
    assert after_reject["state"] == "changes_requested"
    old_handoff_count = None

    # 同一 delivery 已决定，允许新建验收任务吗？（拒绝后仍 changes_requested，先返工）
    rework = _rework(
        world, token, branch_id, reason="please add tests", request_id="rework-1"
    )
    assert rework.status == 201, rework.payload
    payload = rework.payload
    assert payload["created"] is True
    assert payload["branch_id"] == branch_id
    new_run_id = payload["run_id"]
    assert new_run_id != run["run_id"]
    assert payload["run"]["branch_id"] == branch_id
    assert payload["run"]["role"] == "executor"
    assert payload["parent_run_id"] == run["run_id"]
    assert payload["branch_state"] == "open"
    after_rework = _branch(world, branch_id)
    assert after_rework["state"] == "open"
    assert after_rework["current_run_id"] == new_run_id
    # 旧 run / handoff / acceptance 保留
    old_run = world.get(f"/v1/agent-runs/{run['run_id']}", token=token)
    assert old_run.status == 200
    conn = world.writer()
    try:
        old_handoff_count = len(store.list_handoffs(conn, branch_id=branch_id))
        acceptances = store.list_acceptances(conn, branch_id=branch_id)
    finally:
        conn.close()
    assert old_handoff_count == 1
    assert [item["acceptance_id"] for item in acceptances] == [acceptance_id]

    # 重复 request_id 幂等：同 run，created=false
    replay = _rework(world, token, branch_id, reason="dup", request_id="rework-1")
    assert replay.status == 200, replay.payload
    assert replay.payload["created"] is False
    assert replay.payload["run_id"] == new_run_id

    # branch 已回到 open，再次返工 ⇒ 409 rework_not_allowed
    again = _rework(world, token, branch_id, reason="too soon", request_id="rework-2")
    assert again.status == 409, again.payload
    assert again.payload["code"] == "rework_not_allowed"


def test_review_undecidable_keeps_branch_submitted(world, tmp_path):
    _, token, branch, _, _ = _submitted_branch(world, tmp_path)
    branch_id = branch["branch_id"]
    acceptance_id = _create_acceptance(world, token, branch_id).payload["acceptance"][
        "acceptance_id"
    ]
    res = _review(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        verdict="undecidable",
        reasons=["cannot tell"],
    )
    assert res.status == 200, res.payload
    assert res.payload["branch_state"] == "submitted"
    assert res.payload["acceptance_state"] == "pending"
    assert res.payload["acceptance"]["state"] == "done"
    assert res.payload["acceptance"]["verdict"] == "undecidable"

    # 可以再次新建验收任务复核
    again = _create_acceptance(world, token, branch_id)
    assert again.status == 201, again.payload
    assert again.payload["acceptance"]["acceptance_id"] != acceptance_id


def test_review_by_assigned_agent_run_in_team_mode(world, tmp_path):
    """team 模式：独立 reviewer run 作为 assignee 可验收成功；producer 仍被拒。"""
    _, token, branch, run, _ = _submitted_branch(world, tmp_path, mode="team")
    branch_id = branch["branch_id"]
    # 独立 reviewer run 不挂在该分支上（团队另一实例）：不占用 branch current_run_id
    reviewer_res = _create_run(world, token, role="reviewer")
    assert reviewer_res.status == 201, reviewer_res.payload
    reviewer_run = reviewer_res.payload
    self_run = _create_acceptance(
        world, token, branch_id, assignee_kind="agent", assignee_ref=run["run_id"]
    )
    assert self_run.status == 403, self_run.payload
    assert self_run.payload["code"] == "self_acceptance_forbidden"

    created = _create_acceptance(
        world,
        token,
        branch_id,
        assignee_kind="agent",
        assignee_ref=reviewer_run["run_id"],
    )
    assert created.status == 201, created.payload
    acceptance_id = created.payload["acceptance"]["acceptance_id"]

    res = _review(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        verdict="pass",
        reasons=["independent reviewer ok"],
        reviewer_run_id=reviewer_run["run_id"],
    )
    assert res.status == 200, res.payload
    assert res.payload["branch_state"] == "accepted"
    assert res.payload["acceptance"]["state"] == "done"


def test_review_rejects_non_assignee_and_missing_tools(world, tmp_path):
    _, token, branch, run, head = _submitted_branch(world, tmp_path, mode="team")
    branch_id = branch["branch_id"]
    acceptance_id = _create_acceptance(world, token, branch_id).payload["acceptance"][
        "acceptance_id"
    ]
    # team 模式：owner 也不是「solo owner」，非 assignee 一律 403
    res = _review(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        verdict="pass",
        reasons=["ok"],
    )
    assert res.status == 403, res.payload
    assert res.payload["code"] == "not_acceptance_assignee"

    # producer run 自审 ⇒ 403 self_acceptance_forbidden（即使 owner 也不行）
    self_review = _review(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        verdict="pass",
        reasons=["self"],
        reviewer_run_id=run["run_id"],
    )
    assert self_review.status == 403, self_review.payload
    assert self_review.payload["code"] == "self_acceptance_forbidden"

    # 未知 acceptance / 不存在的 reviewer run
    unknown = _review(
        world,
        token,
        branch_id,
        acceptance_id="acc-missing",
        verdict="pass",
        reasons=["ok"],
    )
    assert unknown.status == 404, unknown.payload
    assert unknown.payload["code"] == "acceptance_not_found"
    missing_run = _review(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        verdict="pass",
        reasons=["ok"],
        reviewer_run_id="ar-missing",
    )
    assert missing_run.status == 404, missing_run.payload
    assert missing_run.payload["code"] == "agent_run_not_found"

    # 非法 verdict ⇒ 400
    bad_verdict = _review(
        world, token, branch_id, acceptance_id=acceptance_id, verdict="maybe", reasons=["x"]
    )
    assert bad_verdict.status == 400, bad_verdict.payload


def test_review_is_stale_when_branch_head_moves(world, tmp_path):
    _, token, branch, _, _ = _submitted_branch(world, tmp_path)
    branch_id = branch["branch_id"]
    acceptance_id = _create_acceptance(world, token, branch_id).payload["acceptance"][
        "acceptance_id"
    ]
    # 提交后 worktree 又多了新提交 ⇒ handoff 不再代表当前状态
    _commit_in_worktree(branch, text="print('branch v2')\n")
    res = _review(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        verdict="pass",
        reasons=["ok"],
    )
    assert res.status == 409, res.payload
    assert res.payload["code"] == "acceptance_stale"
