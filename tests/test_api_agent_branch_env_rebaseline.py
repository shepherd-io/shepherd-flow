"""0.3.0 · F1 · #208 —— 分支 env 基线推进（rebaseline）+ rework 自动 rebaseline。

真源：``docs/contracts/api-v1.yaml``（``POST /v1/agent-branches/{branchId}/env:rebaseline``、
``POST /v1/agent-branches/{branchId}/rework``）+ ``docs/design/agent-branches.md`` §11。

覆盖判据：
1. **自动 rebaseline**：返工建新 run **前**按当前 worktree head 重算指纹（有 recipe ⇒
   ``prepare`` → ``verify``），新 run claim 直接通过；``request_id`` 重放不重复
   rebaseline、不新建 run。
2. **失败 fail closed**：rebaseline 失败 ⇒ 409 ``env_drift``，不创建 run、不改指纹 /
   状态 / 版本、不降级 baseline；恢复配置后可再次返工。
3. **显式端点**：owner / 父 run / 授权控制器可调用；producer run 与未授权 run ⇒ 403
   ``env_rebaseline_not_allowed``；他人分支 ⇒ 404；非返工态 ⇒ 409
   ``env_rebaseline_not_applicable``；重复调用幂等（指纹一致）。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_run_handoff as handoff

PRJ = "prj-env-rs"
OWNER_UID = "uid-env-rs-owner"
OTHER_UID = "uid-env-rs-other"
REVIEWER_UID = "uid-env-rs-reviewer"
RECIPE_REF = "py-basic"

RECIPE_BODY = {
    "version": 1,
    "prepare": ["sh", "-c", "echo prepared > .env-prepared"],
    "verify": ["sh", "-c", "test -f .env-prepared"],
    "cleanup": ["sh", "-c", "rm -f .env-prepared"],
    "timeout_seconds": 30,
    "env_allowlist": ["APP_MODE"],
}

FAILING_RECIPE_BODY = {
    **RECIPE_BODY,
    "verify": ["sh", "-c", "exit 1"],
}


# ══════════════════════════════════════════════════════════════════════════
# 夹具
# ══════════════════════════════════════════════════════════════════════════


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


def _make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("SHEPHERD_ENV_RECIPES_PATH", str(tmp_path / "env-recipes.json"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _human(world: World, uid: str) -> str:
    return world.mint(uid, kind="human", label=f"key-{uid}")


def _setup_project(world: World, repo: Path) -> None:
    world.add_project(PRJ)
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    world.add_member(OTHER_UID, "developer", project_id=PRJ)
    conn = world.writer()
    try:
        conn.execute("UPDATE projects SET workspace_mode = 'integrated' WHERE id = ?", (PRJ,))
        conn.execute(
            "INSERT INTO project_paths (project_id, name, path, role)"
            " VALUES (?, 'repo', ?, 'primary')",
            (PRJ, str(repo)),
        )
        conn.commit()
    finally:
        conn.close()


def _write_catalog(tmp_path: Path, recipes: dict[str, Any] | None = None) -> Path:
    path = tmp_path / "env-recipes.json"
    document = {
        "projects": {
            PRJ: {"recipes": recipes if recipes is not None else {RECIPE_REF: RECIPE_BODY}}
        }
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
):
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    headers.setdefault("Content-Type", "application/json")
    raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle(method, target, headers, raw)


def _create_branch(world: World, token: str, **body: Any):
    body.setdefault("project_id", PRJ)
    return _call(world, "POST", "/v1/agent-branches", token=token, body=body)


def _verify(world: World, token: str, branch_id: str):
    return _call(world, "POST", f"/v1/agent-branches/{branch_id}/env:verify", token=token, body={})


def _rebaseline(world: World, token: str, branch_id: str, **body: Any):
    return _call(
        world,
        "POST",
        f"/v1/agent-branches/{branch_id}/env:rebaseline",
        token=token,
        body=body,
    )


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


def _finish(world: World, token: str, run_id: str, attempt_id: str):
    return _call(
        world,
        "POST",
        f"/v1/agent-runs/{run_id}/attempts/{attempt_id}/finish",
        token=token,
        body={"status": "succeeded"},
    )


def _succeeded_run(world: World, token: str, **body: Any) -> dict[str, Any]:
    created = _create_run(world, token, **body)
    assert created.status == 201, created.payload
    run = created.payload
    claim = _claim(world, token, run["run_id"])
    assert claim.status == 200, claim.payload
    done = _finish(world, token, run["run_id"], claim.payload["attempt"]["attempt_id"])
    assert done.status == 200, done.payload
    return done.payload["run"]


def _commit_in_worktree(branch: dict[str, Any]) -> str:
    ref = Path(branch["workspace_ref"])
    (ref / "src" / "app.py").write_text("print('branch')\n", encoding="utf-8")
    _git(ref, "add", "-A")
    _git(ref, "commit", "-q", "-m", "branch change")
    return _git(ref, "rev-parse", "HEAD").stdout.strip()


def _eng_manifest(branch: dict[str, Any], run_id: str, head: str) -> dict[str, Any]:
    digest = handoff.compute_patch_digest(
        branch["workspace_ref"], branch["base_snapshot_commit"], head
    )
    return {
        "version": 1,
        "run_id": run_id,
        "summary": "implemented handoff",
        "changed_files": ["./src//app.py"],
        "commands": ["pytest -q"],
        "tests": [{"command": "pytest -q", "result": "1 passed", "passed": True}],
        "blockers": [],
        "branch_id": branch["branch_id"],
        "base_commit": branch["base_commit"],
        "snapshot_commit": branch["base_snapshot_commit"],
        "head_commit": head,
        "patch_digest": digest,
        "env_fingerprint": branch["env_fingerprint"],
    }


def _create_acceptance(world: World, token: str, branch_id: str, **body: Any):
    payload: dict[str, Any] = {
        "assignee_kind": "human",
        "assignee_ref": REVIEWER_UID,
        "criteria_version": "v1",
    }
    payload.update(body)
    return _call(
        world, "POST", f"/v1/agent-branches/{branch_id}/acceptance-tasks", token=token, body=payload
    )


def _review(world: World, token: str, branch_id: str, **body: Any):
    return _call(world, "POST", f"/v1/agent-branches/{branch_id}/review", token=token, body=body)


def _rework(world: World, token: str, branch_id: str, **body: Any):
    return _call(world, "POST", f"/v1/agent-branches/{branch_id}/rework", token=token, body=body)


def _branch_row(world: World, branch_id: str) -> dict[str, Any]:
    conn = world.writer()
    conn.row_factory = __import__("sqlite3").Row
    try:
        row = conn.execute(
            "SELECT * FROM agent_branches WHERE branch_id = ?", (branch_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _fp_of(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("env_fingerprint_json") or row.get("env_fingerprint") or "{}"
    return json.loads(raw) if isinstance(raw, str) else dict(raw)


def _run_count(world: World, branch_id: str) -> int:
    conn = world.writer()
    try:
        return len(store.list_runs(conn, branch_id=branch_id, limit=1000))
    finally:
        conn.close()


def _domain_event_count(world: World, branch_id: str, event_type: str) -> int:
    conn = world.writer()
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM domain_events WHERE action = ? AND resource_id = ?",
            (event_type, branch_id),
        ).fetchone()
        return int(row[0])
    finally:
        conn.close()


def _changes_requested_branch(
    world: World, tmp_path: Path, *, with_recipe: bool = False
) -> tuple[dict[str, Any], dict[str, Any], str, str]:
    """建分支 + 首 run 提交 + handoff + reject ⇒ changes_requested；返回 branch/run/head/token。"""
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    if with_recipe:
        _write_catalog(tmp_path)
    token = _human(world, OWNER_UID)
    create_body: dict[str, Any] = {"name": "b-rebaseline", "file_scope": ["src"]}
    if with_recipe:
        create_body["env_recipe_ref"] = RECIPE_REF
    created = _create_branch(world, token, **create_body)
    assert created.status == 201, created.payload
    branch = created.payload
    branch_id = branch["branch_id"]
    if with_recipe:
        verified = _verify(world, token, branch_id)
        assert verified.status == 200, verified.payload
        assert verified.payload["env_state"] == "verified"

    run = _succeeded_run(world, token, branch_id=branch_id)
    head = _commit_in_worktree(branch)
    posted = _call(
        world,
        "POST",
        f"/v1/agent-runs/{run['run_id']}/handoff",
        token=token,
        body=_eng_manifest(branch, run["run_id"], head),
    )
    assert posted.status == 201, posted.payload
    acceptance = _create_acceptance(world, token, branch_id)
    assert acceptance.status == 201, acceptance.payload
    accepted = acceptance.payload["acceptance"]["acceptance_id"]
    rejected = _review(
        world, token, branch_id, acceptance_id=accepted, verdict="reject", reasons=["redo"]
    )
    assert rejected.status == 200, rejected.payload
    assert rejected.payload["branch_state"] == "changes_requested"
    return branch, run, head, token


# ══════════════════════════════════════════════════════════════════════════
# ① rework 自动 rebaseline（无 recipe / 有 recipe）
# ══════════════════════════════════════════════════════════════════════════


def test_rework_auto_rebaselines_without_recipe_and_new_run_claims(world, tmp_path):
    branch, run, head, token = _changes_requested_branch(world, tmp_path)
    branch_id = branch["branch_id"]
    old_digest = branch["env_fingerprint"]["digest"]
    old_head = branch["env_fingerprint"]["head_commit"]
    assert old_head != head  # 分支提交已推进 worktree head：冻结指纹必然 drift

    rework = _rework(world, token, branch_id, reason="redo", request_id="rw-auto-1")
    assert rework.status == 201, rework.payload
    payload = rework.payload
    assert payload["created"] is True
    assert payload["branch_state"] == "open"
    assert payload["env_state"] == "baseline"
    assert payload["env_rebaselined"] is True
    new_run_id = payload["run_id"]

    after = _branch_row(world, branch_id)
    assert after["state"] == "open"
    assert after["env_state"] == "baseline"
    assert after["env_verified_at_ms"] is not None
    fp = _fp_of(after)
    assert fp["head_commit"] == head
    assert fp["digest"] != old_digest

    # 新 run 事件里落 branch.env_rebaselined / branch.rework_requested
    detail = _call(world, "GET", f"/v1/agent-runs/{new_run_id}", token=token)
    assert detail.status == 200, detail.payload
    event_types = [e["event_type"] for e in detail.payload["events"]]
    assert event_types.count("branch.env_rebaselined") == 1
    assert event_types.count("branch.rework_requested") == 1
    assert _domain_event_count(world, branch_id, "agent_branch.env_rebaselined") == 1

    # 新 run claim 通过（自动 rebaseline 的产物）
    claim = _claim(world, token, new_run_id)
    assert claim.status == 200, claim.payload

    # request_id 重放：不重复 rebaseline、不新建 run，返回原 run
    version_before = _branch_row(world, branch_id)["version"]
    replay = _rework(world, token, branch_id, reason="dup", request_id="rw-auto-1")
    assert replay.status == 200, replay.payload
    assert replay.payload["created"] is False
    assert replay.payload["run_id"] == new_run_id
    assert replay.payload["env_rebaselined"] is False
    assert _branch_row(world, branch_id)["version"] == version_before
    assert _run_count(world, branch_id) == 2
    assert _domain_event_count(world, branch_id, "agent_branch.env_rebaselined") == 1


def test_rework_auto_rebaseline_with_recipe_runs_prepare_verify(world, tmp_path):
    branch, _run, head, token = _changes_requested_branch(world, tmp_path, with_recipe=True)
    branch_id = branch["branch_id"]
    old_digest = branch["env_fingerprint"]["digest"]

    rework = _rework(world, token, branch_id, reason="redo", request_id="rw-recipe-1")
    assert rework.status == 201, rework.payload
    assert rework.payload["env_state"] == "verified"
    assert rework.payload["env_rebaselined"] is True
    new_run_id = rework.payload["run_id"]

    after = _branch_row(world, branch_id)
    assert after["env_state"] == "verified"
    assert after["env_verified_at_ms"] is not None
    fp = _fp_of(after)
    assert fp["head_commit"] == head
    assert fp["digest"] != old_digest
    assert fp["recipe_ref"] == RECIPE_REF

    detail = _call(world, "GET", f"/v1/agent-runs/{new_run_id}", token=token)
    env_events = [e for e in detail.payload["events"] if e["event_type"] == "branch.env_rebaselined"]
    assert len(env_events) == 1
    steps = env_events[0]["payload"]["steps"]
    assert [step["step"] for step in steps] == ["prepare", "verify"]
    assert all(step["status"] == "ok" for step in steps)

    claim = _claim(world, token, new_run_id)
    assert claim.status == 200, claim.payload


# ══════════════════════════════════════════════════════════════════════════
# ② 失败 fail closed（不建 run / 不改指纹 / 不降级）
# ══════════════════════════════════════════════════════════════════════════


def test_rework_rebaseline_failure_fails_closed_then_recovers(world, tmp_path):
    branch, _run, head, token = _changes_requested_branch(world, tmp_path, with_recipe=True)
    branch_id = branch["branch_id"]
    before = _branch_row(world, branch_id)
    assert before["state"] == "changes_requested"
    assert before["env_state"] == "verified"
    runs_before = _run_count(world, branch_id)

    # recipe 校验失败（verify 非零）
    _write_catalog(tmp_path, {RECIPE_REF: FAILING_RECIPE_BODY})
    failed = _rework(world, token, branch_id, reason="redo", request_id="rw-fail-1")
    assert failed.status == 409, failed.payload
    assert failed.payload["code"] == "env_drift"
    details = failed.payload["details"]
    assert details["reason"] == "env_rebaseline_failed"
    assert details["rebaseline_code"] == "env_failed"

    after = _branch_row(world, branch_id)
    assert after["version"] == before["version"]
    assert after["state"] == "changes_requested"
    assert after["env_state"] == "verified"  # 不降级 baseline、不写 drift
    assert after["env_verified_at_ms"] == before["env_verified_at_ms"]
    assert after["current_run_id"] == before["current_run_id"]
    fp_before = _fp_of(before)
    fp_after = _fp_of(after)
    assert fp_after["digest"] == fp_before["digest"]
    assert _run_count(world, branch_id) == runs_before
    assert _domain_event_count(world, branch_id, "agent_branch.env_rebaselined") == 0

    # 修复 recipe 后用新 request_id 重试 ⇒ 成功（失败没有留下半成品/卡死状态）
    _write_catalog(tmp_path)
    recovered = _rework(world, token, branch_id, reason="redo", request_id="rw-fail-2")
    assert recovered.status == 201, recovered.payload
    assert recovered.payload["env_state"] == "verified"
    assert recovered.payload["env_rebaselined"] is True
    fp_new = _fp_of(_branch_row(world, branch_id))
    assert fp_new["head_commit"] == head
    assert _branch_row(world, branch_id)["state"] == "open"
    assert _claim(world, token, recovered.payload["run_id"]).status == 200


# ══════════════════════════════════════════════════════════════════════════
# ③ 显式端点：权限 / 状态 / 幂等
# ══════════════════════════════════════════════════════════════════════════


def test_env_rebaseline_endpoint_permissions_and_state_guards(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    other = _human(world, OTHER_UID)

    parent_run = _create_run(world, token)
    assert parent_run.status == 201, parent_run.payload
    parent_run_id = parent_run.payload["run_id"]

    created = _create_branch(
        world,
        token,
        name="b-auth",
        file_scope=["src"],
        created_by_run_id=parent_run_id,
    )
    assert created.status == 201, created.payload
    branch = created.payload
    branch_id = branch["branch_id"]
    assert branch["state"] == "open"

    # 非返工态 ⇒ 409 env_rebaseline_not_applicable
    not_applicable = _rebaseline(world, token, branch_id, reason="too early")
    assert not_applicable.status == 409, not_applicable.payload
    assert not_applicable.payload["code"] == "env_rebaseline_not_applicable"
    assert not_applicable.payload["details"]["state"] == "open"
    assert _fp_of(_branch_row(world, branch_id)) == branch["env_fingerprint"]

    # 他人分支 ⇒ 404（owner 隔离）
    foreign = _rebaseline(world, other, branch_id)
    assert foreign.status == 404, foreign.payload
    assert foreign.payload["code"] == "agent_branch_not_found"

    # actor_run 不存在 / 不可见 ⇒ 404
    missing = _rebaseline(world, token, branch_id, actor_run_id="run-does-not-exist")
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "agent_run_not_found"

    # 非父 run、无 grant ⇒ 403 not_authorized（还没到状态检查）
    plain_run = _create_run(world, token)
    assert plain_run.status == 201, plain_run.payload
    denied = _rebaseline(world, token, branch_id, actor_run_id=plain_run.payload["run_id"])
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "env_rebaseline_not_allowed"
    assert denied.payload["details"]["reason"] == "not_authorized"

    # 父 run（branch.created_by_run_id）放行到状态判定 ⇒ 409 而非 403
    as_parent = _rebaseline(world, token, branch_id, actor_run_id=parent_run_id)
    assert as_parent.status == 409, as_parent.payload
    assert as_parent.payload["code"] == "env_rebaseline_not_applicable"

    # 走到 changes_requested：建分支上的 producer run + 提交 + handoff + reject
    producer = _succeeded_run(world, token, branch_id=branch_id)
    head = _commit_in_worktree(branch)
    posted = _call(
        world,
        "POST",
        f"/v1/agent-runs/{producer['run_id']}/handoff",
        token=token,
        body=_eng_manifest(branch, producer["run_id"], head),
    )
    assert posted.status == 201, posted.payload
    acceptance = _create_acceptance(
        world, token, branch_id, grant_json={"rebaseline": True}
    )
    assert acceptance.status == 201, acceptance.payload
    acceptance_id = acceptance.payload["acceptance"]["acceptance_id"]
    rejected = _review(
        world, token, branch_id, acceptance_id=acceptance_id, verdict="reject", reasons=["redo"]
    )
    assert rejected.status == 200, rejected.payload
    assert rejected.payload["branch_state"] == "changes_requested"

    # producer run 不能自行 rebaseline ⇒ 403 producer_run
    producer_try = _rebaseline(world, token, branch_id, actor_run_id=producer["run_id"])
    assert producer_try.status == 403, producer_try.payload
    assert producer_try.payload["code"] == "env_rebaseline_not_allowed"
    assert producer_try.payload["details"]["reason"] == "producer_run"

    # 父 run 可调用 ⇒ 200（重算指纹并落库）
    as_parent_ok = _rebaseline(
        world, token, branch_id, actor_run_id=parent_run_id, reason="rebaseline by parent"
    )
    assert as_parent_ok.status == 200, as_parent_ok.payload
    payload = as_parent_ok.payload
    assert payload["branch_id"] == branch_id
    assert payload["env_state"] == "baseline"
    assert payload["previous_env_state"] == "baseline"
    assert payload["env_recipe_ref"] == ""
    assert payload["head_commit"] == head
    assert payload["fingerprint_matches"] is True
    assert payload["rebaselined"] is True
    assert payload["env_verified_at_ms"] is not None
    assert payload["fingerprint_digest"]
    after = _branch_row(world, branch_id)
    fp = _fp_of(after)
    assert fp["head_commit"] == head
    assert fp["digest"] == payload["fingerprint_digest"]
    assert after["state"] == "changes_requested"  # 只推进基线，不改分支状态

    detail = _call(world, "GET", f"/v1/agent-runs/{producer['run_id']}", token=token)
    assert detail.status == 200, detail.payload
    event_types = [e["event_type"] for e in detail.payload["events"]]
    assert event_types.count("branch.env_rebaselined") == 1
    assert _domain_event_count(world, branch_id, "agent_branch.env_rebaselined") == 1

    # 再次调用（owner 无 actor_run_id）：200 且指纹一致（同 head 重算幂等）
    again = _rebaseline(world, token, branch_id, reason="idempotent")
    assert again.status == 200, again.payload
    assert again.payload["fingerprint_digest"] == payload["fingerprint_digest"]
    assert again.payload["head_commit"] == head
    assert _fp_of(_branch_row(world, branch_id))["digest"] == payload["fingerprint_digest"]

    # 授权控制器（role=merger 且 acceptance grant 允许）可调用 ⇒ 200
    merger = _create_run(world, token, role="merger")
    assert merger.status == 201, merger.payload
    as_controller = _rebaseline(
        world, token, branch_id, actor_run_id=merger.payload["run_id"], reason="controller"
    )
    assert as_controller.status == 200, as_controller.payload
    assert as_controller.payload["fingerprint_digest"] == payload["fingerprint_digest"]


def test_env_rebaseline_endpoint_with_recipe_runs_prepare_verify(world, tmp_path):
    branch, _run, head, token = _changes_requested_branch(world, tmp_path, with_recipe=True)
    branch_id = branch["branch_id"]
    had_head = branch["env_fingerprint"]["head_commit"]
    assert had_head != head

    res = _rebaseline(world, token, branch_id, reason="explicit rebaseline")
    assert res.status == 200, res.payload
    payload = res.payload
    assert payload["env_state"] == "verified"
    assert payload["env_recipe_ref"] == RECIPE_REF
    assert payload["head_commit"] == head
    assert payload["previous_env_state"] == "verified"
    assert payload["rebaselined"] is True
    assert payload["fingerprint_matches"] is True
    assert [step["step"] for step in payload["steps"]] == ["prepare", "verify"]
    assert all(step["status"] == "ok" for step in payload["steps"])

    after = _branch_row(world, branch_id)
    fp = _fp_of(after)
    assert after["env_state"] == "verified"
    assert after["env_verified_at_ms"] is not None
    assert fp["head_commit"] == head
    assert fp["digest"] != branch["env_fingerprint"]["digest"]

    # 推进后的基线可被 claim 使用
    new_run = _create_run(world, token, branch_id=branch_id)
    assert new_run.status == 201, new_run.payload
    assert _claim(world, token, new_run.payload["run_id"]).status == 200


def test_env_rebaseline_endpoint_recipe_failure_fails_closed(world, tmp_path):
    branch, _run, head, token = _changes_requested_branch(world, tmp_path, with_recipe=True)
    branch_id = branch["branch_id"]
    before = _branch_row(world, branch_id)
    _write_catalog(tmp_path, {RECIPE_REF: FAILING_RECIPE_BODY})

    failed = _rebaseline(world, token, branch_id, reason="bad recipe")
    assert failed.status == 409, failed.payload
    assert failed.payload["code"] == "env_failed"

    after = _branch_row(world, branch_id)
    assert after["version"] == before["version"]
    assert after["env_state"] == "verified"
    assert after["env_verified_at_ms"] == before["env_verified_at_ms"]
    fp_before = _fp_of(before)
    fp_after = _fp_of(after)
    assert fp_after["digest"] == fp_before["digest"]
    assert fp_after["head_commit"] != head
    assert _domain_event_count(world, branch_id, "agent_branch.env_rebaselined") == 0
