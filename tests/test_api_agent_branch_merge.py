"""0.3.0 · S2e1 —— rebase 合回（merge record + post-rebase 验证）。

真源：``docs/contracts/api-v1.yaml``（``POST /v1/agent-branches/{branchId}/merge``、
``GET /v1/agent-branches/{branchId}/merges``）+ 设计 ``docs/design/agent-branches.md``
§16（Merge）。

覆盖判据：

1. **成功合回**：accepted 分支 rebase 到目标主干、目标只线性前进（无 merge commit）、
   只含 ``snapshot..head``、源 worktree 未提交改动不进目标；branch ``merged`` +
   ``merged_head_commit`` / ``merge_target_ref``；merge record 全字段；事件落库。
2. **权限**：producer run 一律 403 ``merge_not_allowed``；父 run / ``role=merger`` +
   grant 授权 / 人类 owner 成功；无 grant 的 merger run 拒绝。
3. **前置**：非 accepted / acceptance 非 pass ⇒ 409 ``acceptance_required``；
   accepted 后分支头 / patch_digest 变了 ⇒ 409 ``acceptance_stale``；
   owner 隔离（跨 owner 404）；未知字段 400。
4. **冲突**：目标 SHA 不变、branch 转 ``conflicted``、记录 conflict files、无半成品
   integration worktree；``/rework`` 后可继续重试并成功。
5. **目标移动**：post-rebase 验证未提供 / 失败 ⇒ 409 ``revalidation_required``，目标不动；
   验证通过（verify_commands / verify_evidence）才 fast-forward；
   项目 ``rebase_revalidation=off`` 则豁免并记 waived。
6. **幂等**：重复 merge / 同 ``request_id`` 返回同一 merge record，不产生第二个提交。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import agent_branch_env as branch_env
from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_run_handoff as handoff

PRJ = "prj-merge"
OWNER_UID = "uid-merge-owner"
OTHER_UID = "uid-merge-other"
REVIEWER_UID = "uid-merge-reviewer"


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


def _head(repo: str | Path, ref: str = "HEAD") -> str:
    return _git(repo, "rev-parse", ref).stdout.strip()


def _make_repo(root: Path) -> tuple[Path, str]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo, _head(repo)


def _commit_on_main(repo: Path, name: str, text: str, message: str = "main change") -> str:
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _head(repo)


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
):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if isinstance(body, str):
        raw = body.encode("utf-8")
    else:
        raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle(method, target, headers, raw)


def _setup_project(world: World, repo: Path) -> None:
    world.add_project(PRJ)
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    world.add_member(REVIEWER_UID, "developer", project_id=PRJ)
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


def _commit_in_worktree(
    branch: dict[str, Any], name: str = "src/app.py", text: str = "print('branch')\n"
) -> str:
    ref = Path(branch["workspace_ref"])
    target = ref / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(ref, "add", "-A")
    _git(ref, "commit", "-q", "-m", "branch change")
    return _head(ref)


def _eng_manifest(branch: dict[str, Any], run_id: str, head: str) -> dict[str, Any]:
    digest = handoff.compute_patch_digest(
        branch["workspace_ref"], branch["base_snapshot_commit"], head
    )
    return {
        "version": 1,
        "run_id": run_id,
        "summary": "implemented handoff",
        "branch_id": branch["branch_id"],
        "base_commit": branch["base_commit"],
        "snapshot_commit": branch["base_snapshot_commit"],
        "head_commit": head,
        "patch_digest": digest,
        "env_fingerprint": branch["env_fingerprint"],
        "changed_files": ["./src//app.py"],
        "commands": ["pytest -q"],
        "tests": [{"command": "pytest -q", "result": "1 passed", "passed": True}],
        "blockers": [],
    }


def _submitted_branch(
    world: World,
    tmp_path: Path,
    *,
    mode: str = "solo",
    file_name: str = "src/app.py",
    text: str = "print('branch')\n",
):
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
            "name": "b-merge",
            "file_scope": ["src"],
            "coordination_mode": mode,
        },
    )
    assert branch_res.status == 201, branch_res.payload
    branch = branch_res.payload
    run = _succeeded_run(world, token, branch_id=branch["branch_id"])
    head = _commit_in_worktree(branch, file_name, text)
    res = _call(
        world,
        "POST",
        f"/v1/agent-runs/{run['run_id']}/handoff",
        token=token,
        body=_eng_manifest(branch, run["run_id"], head),
    )
    assert res.status == 201, res.payload
    return repo, token, branch, run, head


def _accepted_branch(world: World, tmp_path: Path, *, grant: dict[str, Any] | None = None, **kwargs: Any):
    repo, token, branch, run, head = _submitted_branch(world, tmp_path, **kwargs)
    branch_id = branch["branch_id"]
    mode = kwargs.get("mode", "solo")
    payload: dict[str, Any] = {
        "assignee_kind": "human",
        "assignee_ref": REVIEWER_UID,
        "criteria_version": "v1",
    }
    review_body: dict[str, Any] = {
        "verdict": "pass",
        "reasons": ["looks good"],
    }
    if mode == "team":
        # team 模式：独立 reviewer run 作为 assignee（owner 可见性下只能由自有 run 复核）
        reviewer_run = _create_run(world, token, role="reviewer")
        assert reviewer_run.status == 201, reviewer_run.payload
        review_run_id = reviewer_run.payload["run_id"]
        payload = {
            "assignee_kind": "agent",
            "assignee_ref": review_run_id,
            "criteria_version": "v1",
        }
        review_body["reviewer_run_id"] = review_run_id
    if grant is not None:
        payload["grant_json"] = grant
    created = _call(
        world, "POST", f"/v1/agent-branches/{branch_id}/acceptance-tasks", token=token, body=payload
    )
    assert created.status == 201, created.payload
    acceptance_id = created.payload["acceptance"]["acceptance_id"]
    review_body["acceptance_id"] = acceptance_id
    reviewed = _call(
        world,
        "POST",
        f"/v1/agent-branches/{branch_id}/review",
        token=token,
        body=review_body,
    )
    assert reviewed.status == 200, reviewed.payload
    return repo, token, branch, run, head, acceptance_id


def _merge(world: World, token: str, branch_id: str, **body: Any):
    return _call(world, "POST", f"/v1/agent-branches/{branch_id}/merge", token=token, body=body)


def _branch(world: World, branch_id: str) -> dict[str, Any]:
    conn = world.writer()
    try:
        row = store.get_branch(conn, branch_id)
        assert row is not None
        return row
    finally:
        conn.close()


def _merges(world: World, token: str, branch_id: str):
    return world.get(f"/v1/agent-branches/{branch_id}/merges", token=token)


def _worktree_paths(repo: Path) -> list[str]:
    return [
        line[len("worktree ") :]
        for line in _git(repo, "worktree", "list", "--porcelain").stdout.splitlines()
        if line.startswith("worktree ")
    ]


# ══════════════════════════════════════════════════════════════════════════
# ① 成功合回 + 幂等 + 范围
# ══════════════════════════════════════════════════════════════════════════


def test_merge_accepted_branch_rebases_linear_and_is_idempotent(world, tmp_path):
    repo, token, branch, run, head, acceptance_id = _accepted_branch(world, tmp_path)
    branch_id = branch["branch_id"]
    main_before = _head(repo, "refs/heads/main")
    assert main_before == branch["base_commit"]

    # 源 worktree 未提交改动：不得进入目标分支
    (Path(branch["workspace_ref"]) / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")
    (Path(branch["workspace_ref"]) / "src" / "app.py").write_text(
        "print('uncommitted edit')\n", encoding="utf-8"
    )

    res = _merge(world, token, branch_id, acceptance_id=acceptance_id, request_id="merge-1")
    assert res.status == 200, res.payload
    payload = res.payload
    assert payload["status"] == "applied"
    assert payload["deduplicated"] is False
    assert payload["branch_state"] == "merged"
    merge = payload["merge"]
    assert merge["merge_id"].startswith("abm_") or merge["merge_id"].startswith("merge-")
    assert merge["strategy"] == "rebase"
    assert merge["status"] == "applied"
    assert merge["target_ref"] == "main"
    assert merge["target_old_commit"] == main_before
    assert merge["target_new_commit"] == merge["rebased_head"]
    assert merge["rebased_head"] != head  # rebased onto base (snapshot parent) → new sha
    assert merge["pre_rebase_head"] == head
    assert merge["acceptance_id"] == acceptance_id
    assert merge["actor_uid"] == OWNER_UID
    assert merge["request_id"] == "merge-1"

    # 目标只线性前进：无 merge commit、恰好一个新提交、只含 snapshot..head
    target_head = _head(repo, "refs/heads/main")
    assert target_head == merge["rebased_head"]
    merges_in_range = _git(
        repo, "rev-list", "--merges", f"{main_before}..{target_head}"
    ).stdout.strip()
    assert merges_in_range == ""
    count = int(_git(repo, "rev-list", "--count", f"{main_before}..{target_head}").stdout)
    assert count == 1
    assert _git(repo, "rev-parse", f"{target_head}^").stdout.strip() == main_before
    tree = _git(repo, "ls-tree", "-r", "--name-only", target_head).stdout.splitlines()
    assert "src/app.py" in tree
    assert "uncommitted.txt" not in tree
    assert "print('branch')" in _git(repo, "show", f"{target_head}:src/app.py").stdout
    assert "uncommitted edit" not in _git(repo, "show", f"{target_head}:src/app.py").stdout

    # 分支终态 + 合回字段
    after = _branch(world, branch_id)
    assert after["state"] == "merged"
    assert after["merged_head_commit"] == merge["rebased_head"]
    assert after["merge_target_ref"] == "main"

    # 事件
    detail = world.get(f"/v1/agent-runs/{run['run_id']}", token=token)
    assert detail.status == 200, detail.payload
    event_types = [e["event_type"] for e in detail.payload["events"]]
    assert event_types.count("branch.merged") == 1

    # 读取合回记录（owner 隔离）
    listed = _merges(world, token, branch_id)
    assert listed.status == 200, listed.payload
    assert listed.payload["branch_id"] == branch_id
    assert [item["merge_id"] for item in listed.payload["items"]] == [merge["merge_id"]]

    # 重复 merge（同 request_id / 无 request_id）幂等：同一 record、不产生第二个提交
    replay = _merge(world, token, branch_id, acceptance_id=acceptance_id, request_id="merge-1")
    assert replay.status == 200, replay.payload
    assert replay.payload["deduplicated"] is True
    assert replay.payload["merge_id"] == merge["merge_id"]
    again = _merge(world, token, branch_id, acceptance_id=acceptance_id)
    assert again.status == 200, again.payload
    assert again.payload["deduplicated"] is True
    assert again.payload["merge_id"] == merge["merge_id"]
    assert _head(repo, "refs/heads/main") == target_head
    assert _merges(world, token, branch_id).payload["items"].__len__() == 1

    # 无半成品 integration worktree
    assert len(_worktree_paths(repo)) == 2  # repo + branch worktree


def test_merge_rejects_non_accepted_and_stale_acceptance(world, tmp_path):
    repo, token, branch, run, head, acceptance_id = _accepted_branch(world, tmp_path)
    branch_id = branch["branch_id"]
    other = _human(world, OTHER_UID)

    # 未知字段 ⇒ 400；缺 acceptance_id ⇒ 400
    bad = _merge(world, token, branch_id, acceptance_id=acceptance_id, surprise=1)
    assert bad.status == 400, bad.payload
    missing = _merge(world, token, branch_id, request_id="x")
    assert missing.status == 400, missing.payload

    # 不存在的 acceptance ⇒ 404
    unknown = _merge(world, token, branch_id, acceptance_id="acc-missing")
    assert unknown.status == 404, unknown.payload
    assert unknown.payload["code"] == "acceptance_not_found"

    # 跨 owner 不可见 ⇒ 404
    hidden = _merge(world, other, branch_id, acceptance_id=acceptance_id)
    assert hidden.status == 404, hidden.payload
    assert hidden.payload["code"] == "agent_branch_not_found"
    hidden_get = _merges(world, other, branch_id)
    assert hidden_get.status == 404, hidden_get.payload

    # accepted 后分支 head 又变了 ⇒ 409 acceptance_stale（目标不动）
    _commit_in_worktree(branch, "src/app.py", "print('moved')\n")
    stale = _merge(world, token, branch_id, acceptance_id=acceptance_id)
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "acceptance_stale"
    assert _head(repo, "refs/heads/main") == branch["base_commit"]
    # 还原分支 head 到 accept 的那一版 —— 用新分支验证状态类拒绝
    head_after = _worktree_paths(repo)
    assert len(head_after) == 2


def test_merge_requires_accepted_state_and_pass_verdict(world, tmp_path):
    repo, token, branch, run, head = _submitted_branch(world, tmp_path)
    branch_id = branch["branch_id"]
    # submitted（还没验收）⇒ 409 acceptance_required
    created = _call(
        world,
        "POST",
        f"/v1/agent-branches/{branch_id}/acceptance-tasks",
        token=token,
        body={"assignee_kind": "human", "assignee_ref": REVIEWER_UID, "criteria_version": "v1"},
    )
    assert created.status == 201, created.payload
    acceptance_id = created.payload["acceptance"]["acceptance_id"]
    not_yet = _merge(world, token, branch_id, acceptance_id=acceptance_id)
    assert not_yet.status == 409, not_yet.payload
    assert not_yet.payload["code"] == "acceptance_required"

    # reject ⇒ changes_requested ⇒ acceptance_required
    rejected = _call(
        world,
        "POST",
        f"/v1/agent-branches/{branch_id}/review",
        token=token,
        body={"acceptance_id": acceptance_id, "verdict": "reject", "reasons": ["nope"]},
    )
    assert rejected.status == 200, rejected.payload
    after_reject = _merge(world, token, branch_id, acceptance_id=acceptance_id)
    assert after_reject.status == 409, after_reject.payload
    assert after_reject.payload["code"] == "acceptance_required"
    assert _head(repo, "refs/heads/main") == branch["base_commit"]


# ══════════════════════════════════════════════════════════════════════════
# ② 合并权限
# ══════════════════════════════════════════════════════════════════════════


def test_merge_producer_run_forbidden_parent_and_merger_allowed(world, tmp_path):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    # 父 run（先于分支存在）
    parent = _succeeded_run(world, token)
    branch_res = _call(
        world,
        "POST",
        "/v1/agent-branches",
        token=token,
        body={
            "project_id": PRJ,
            "name": "b-perm",
            "file_scope": ["src"],
            "coordination_mode": "team",
            "created_by_run_id": parent["run_id"],
        },
    )
    assert branch_res.status == 201, branch_res.payload
    branch = branch_res.payload
    branch_id = branch["branch_id"]
    # producer child run（父 run 委派）
    producer = _succeeded_run(world, token, branch_id=branch_id, parent_run_id=parent["run_id"])
    head = _commit_in_worktree(branch)
    post = _call(
        world,
        "POST",
        f"/v1/agent-runs/{producer['run_id']}/handoff",
        token=token,
        body=_eng_manifest(branch, producer["run_id"], head),
    )
    assert post.status == 201, post.payload
    reviewer_run = _create_run(world, token, role="reviewer")
    assert reviewer_run.status == 201, reviewer_run.payload
    reviewer_run_id = reviewer_run.payload["run_id"]
    created = _call(
        world,
        "POST",
        f"/v1/agent-branches/{branch_id}/acceptance-tasks",
        token=token,
        body={
            "assignee_kind": "agent",
            "assignee_ref": reviewer_run_id,
            "criteria_version": "v1",
            "grant_json": {"merge": True},
        },
    )
    assert created.status == 201, created.payload
    acceptance_id = created.payload["acceptance"]["acceptance_id"]
    reviewed = _call(
        world,
        "POST",
        f"/v1/agent-branches/{branch_id}/review",
        token=token,
        body={
            "acceptance_id": acceptance_id,
            "verdict": "pass",
            "reasons": ["ok"],
            "reviewer_run_id": reviewer_run_id,
        },
    )
    assert reviewed.status == 200, reviewed.payload

    # producer run（branch 当前 run / handoff 来源 run）⇒ 403 merge_not_allowed
    producer_try = _merge(
        world, token, branch_id, acceptance_id=acceptance_id, actor_run_id=producer["run_id"]
    )
    assert producer_try.status == 403, producer_try.payload
    assert producer_try.payload["code"] == "merge_not_allowed"
    assert _head(repo, "refs/heads/main") == branch["base_commit"]

    # 未授权 merger run ⇒ 403
    plain_merger = _create_run(world, token, role="merger")
    assert plain_merger.status == 201, plain_merger.payload
    # 该分支 acceptance 的 grant 允许 merge：role=merger 的 run 通过
    merger_try = _create_run(world, token, role="merger")
    assert merger_try.status == 201, merger_try.payload
    ok = _merge(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        actor_run_id=merger_try.payload["run_id"],
        request_id="merge-by-merger",
    )
    assert ok.status == 200, ok.payload
    assert ok.payload["status"] == "applied"
    assert ok.payload["merge"]["actor_uid"] == OWNER_UID
    assert _head(repo, "refs/heads/main") == ok.payload["rebased_head"]


def test_merge_parent_run_allowed_and_merger_without_grant_forbidden(world, tmp_path):
    repo, token, branch, run, head, acceptance_id = _accepted_branch(
        world, tmp_path, mode="team"
    )
    branch_id = branch["branch_id"]
    # 无 grant 的 merger run ⇒ 403 merge_not_allowed
    merger = _create_run(world, token, role="merger")
    assert merger.status == 201, merger.payload
    denied = _merge(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        actor_run_id=merger.payload["run_id"],
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "merge_not_allowed"

    # 父 run（生产 run 的 parent；不挂 branch_id 以免改动 branch.current_run_id）⇒ 允许
    parent = _create_run(world, token)
    assert parent.status == 201, parent.payload
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE agent_runs SET parent_run_id = ? WHERE run_id = ?",
            (parent.payload["run_id"], run["run_id"]),
        )
        conn.commit()
    finally:
        conn.close()
    ok = _merge(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        actor_run_id=parent.payload["run_id"],
    )
    assert ok.status == 200, ok.payload
    assert ok.payload["status"] == "applied"


# ══════════════════════════════════════════════════════════════════════════
# ③ 冲突 + 重试
# ══════════════════════════════════════════════════════════════════════════


def test_merge_conflict_keeps_target_and_allows_rework_retry(world, tmp_path):
    repo, token, branch, run, head, acceptance_id = _accepted_branch(world, tmp_path)
    branch_id = branch["branch_id"]
    # 验收后主干改了同一个文件 ⇒ rebase 冲突
    main_moved = _commit_on_main(repo, "src/app.py", "print('main v2')\n", "main edits app")
    res = _merge(world, token, branch_id, acceptance_id=acceptance_id, request_id="merge-conflict")
    assert res.status == 409, res.payload
    assert res.payload["code"] == "merge_conflict"
    assert res.payload["details"]["conflict_files"] == ["src/app.py"]

    # 目标不变；分支转 conflicted；merge record 落库；无半成品 worktree
    assert _head(repo, "refs/heads/main") == main_moved
    after = _branch(world, branch_id)
    assert after["state"] == "conflicted"
    assert after["merged_head_commit"] == ""
    listed = _merges(world, token, branch_id).payload["items"]
    assert len(listed) == 1
    conflict = listed[0]
    assert conflict["status"] == "conflict"
    assert conflict["conflict_files"] == ["src/app.py"]
    assert conflict["target_old_commit"] == main_moved
    assert conflict["pre_rebase_head"] == head
    assert _merges(world, token, branch_id).status == 200
    assert len(_worktree_paths(repo)) == 2  # 无 integration worktree 残留

    # 冲突后允许返工；新 run 在同一 branch 上
    rework = _call(
        world,
        "POST",
        f"/v1/agent-branches/{branch_id}/rework",
        token=token,
        body={"reason": "rebase conflict", "request_id": "rework-after-conflict"},
    )
    assert rework.status == 201, rework.payload
    retry_run = rework.payload["run_id"]
    assert retry_run != run["run_id"]
    assert _branch(world, branch_id)["state"] == "open"

    # 返工后的新 run：把分支改动改成不冲突的实现（reset 回 snapshot 重新提交）
    wt = Path(branch["workspace_ref"])
    _git(wt, "reset", "--hard", branch["base_snapshot_commit"])
    (wt / "src" / "feature.py").write_text("print('resolved')\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "branch change (resolved)")
    new_head = _head(wt)
    # S2b3 的 env 指纹把 head_commit 计入，且没有 re-baseline 接口：测试里直接
    # 重算并回写指纹 / baseline（等价于将来 rework 后的 re-baseline）。
    branch = _branch(world, branch_id)
    recomputed = branch_env._recompute(branch, None)
    conn = world.writer()
    try:
        row = store.get_branch(conn, branch_id)
        assert row is not None
        store.update_branch(
            conn,
            branch_id,
            expected_version=int(row["version"]),
            env_fingerprint=recomputed,
            env_state="baseline",
        )
    finally:
        conn.close()
    branch = _branch(world, branch_id)
    status = _call(world, "POST", f"/v1/agent-runs/{retry_run}/claim", token=token, body={"worker_id": "w2"})
    assert status.status == 200, status.payload
    done = _finish(world, token, retry_run, status.payload["attempt"]["attempt_id"])
    assert done.status == 200, done.payload
    # 新 handoff（patch_digest 按 snapshot..head 计算）
    new_manifest = _eng_manifest(branch, retry_run, new_head)
    post = _call(
        world, "POST", f"/v1/agent-runs/{retry_run}/handoff", token=token, body=new_manifest
    )
    assert post.status == 201, post.payload
    new_accept = _call(
        world,
        "POST",
        f"/v1/agent-branches/{branch_id}/acceptance-tasks",
        token=token,
        body={"assignee_kind": "human", "assignee_ref": REVIEWER_UID, "criteria_version": "v2"},
    )
    assert new_accept.status == 201, new_accept.payload
    new_acceptance_id = new_accept.payload["acceptance"]["acceptance_id"]
    reviewed = _call(
        world,
        "POST",
        f"/v1/agent-branches/{branch_id}/review",
        token=token,
        body={"acceptance_id": new_acceptance_id, "verdict": "pass", "reasons": ["resolved"]},
    )
    assert reviewed.status == 200, reviewed.payload
    ok = _merge(
        world,
        token,
        branch_id,
        acceptance_id=new_acceptance_id,
        request_id="merge-retry",
        verify_commands=[["true"]],
    )
    assert ok.status == 200, ok.payload
    assert ok.payload["status"] == "applied"
    assert _head(repo, "refs/heads/main") == ok.payload["rebased_head"]
    tree = _git(repo, "ls-tree", "-r", "--name-only", "main").stdout.splitlines()
    assert "src/feature.py" in tree
    assert "print('resolved')" in _git(repo, "show", "main:src/feature.py").stdout
    assert len(_worktree_paths(repo)) == 2


# ══════════════════════════════════════════════════════════════════════════
# ④ 目标移动 ⇒ post-rebase 验证
# ══════════════════════════════════════════════════════════════════════════


def test_merge_target_moved_requires_revalidation(world, tmp_path):
    repo, token, branch, run, head, acceptance_id = _accepted_branch(
        world, tmp_path, file_name="src/feature.py", text="print('feature')\n"
    )
    branch_id = branch["branch_id"]
    main_moved = _commit_on_main(repo, "src/main_only.py", "print('main')\n", "main moved")

    # 未提供验证 ⇒ 409 revalidation_required，目标不动
    res = _merge(world, token, branch_id, acceptance_id=acceptance_id, request_id="reval-1")
    assert res.status == 409, res.payload
    assert res.payload["code"] == "revalidation_required"
    assert _head(repo, "refs/heads/main") == main_moved
    after = _branch(world, branch_id)
    assert after["state"] == "changes_requested"
    listed = _merges(world, token, branch_id).payload["items"]
    assert [item["status"] for item in listed] == ["revalidation_required"]
    assert listed[0]["target_old_commit"] == main_moved
    assert listed[0]["rebased_head"]
    assert len(_worktree_paths(repo)) == 2

    # 同 request_id 重放 ⇒ 同一失败 record（不重新执行、不产生第二个 record）
    replay = _merge(world, token, branch_id, acceptance_id=acceptance_id, request_id="reval-1")
    assert replay.status == 409, replay.payload
    assert replay.payload["code"] == "revalidation_required"
    assert len(_merges(world, token, branch_id).payload["items"]) == 1

    # 请求 ID 不同也没用：分支已非 accepted ⇒ acceptance_required
    again = _merge(world, token, branch_id, acceptance_id=acceptance_id, request_id="reval-2")
    assert again.status == 409, again.payload
    assert again.payload["code"] == "acceptance_required"


def test_merge_target_moved_with_passing_verify_commands_fast_forwards(world, tmp_path):
    repo, token, branch, run, head, acceptance_id = _accepted_branch(
        world, tmp_path, file_name="src/feature.py", text="print('feature')\n"
    )
    branch_id = branch["branch_id"]
    main_moved = _commit_on_main(repo, "src/main_only.py", "print('main')\n", "main moved")

    res = _merge(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        request_id="verify-ok",
        verify_commands=[["git", "rev-parse", "HEAD"]],
    )
    assert res.status == 200, res.payload
    payload = res.payload
    assert payload["status"] == "applied"
    assert payload["target_old_commit"] == main_moved
    assert payload["target_new_commit"] == payload["rebased_head"]
    assert payload["post_rebase_verify_ref"].startswith("commands:sha256:")
    assert _head(repo, "refs/heads/main") == payload["rebased_head"]
    tree = _git(repo, "ls-tree", "-r", "--name-only", payload["rebased_head"]).stdout.splitlines()
    assert "src/feature.py" in tree and "src/main_only.py" in tree
    assert _branch(world, branch_id)["state"] == "merged"


def test_merge_target_moved_with_failing_verify_command_rejected(world, tmp_path):
    repo, token, branch, run, head, acceptance_id = _accepted_branch(
        world, tmp_path, file_name="src/feature.py", text="print('feature')\n"
    )
    branch_id = branch["branch_id"]
    main_moved = _commit_on_main(repo, "src/main_only.py", "print('main')\n", "main moved")

    res = _merge(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        request_id="verify-fail",
        verify_commands=[["sh", "-c", "exit 3"]],
    )
    assert res.status == 409, res.payload
    assert res.payload["code"] == "revalidation_required"
    assert _head(repo, "refs/heads/main") == main_moved
    assert _branch(world, branch_id)["state"] == "changes_requested"


def test_merge_target_moved_with_evidence_proves_pass(world, tmp_path):
    # evidence 显式 passed=true ⇒ 视为证明通过
    repo, token, branch, run, head, acceptance_id = _accepted_branch(
        world, tmp_path, file_name="src/feature.py", text="print('feature')\n"
    )
    branch_id = branch["branch_id"]
    main_moved = _commit_on_main(repo, "src/main_only.py", "print('main')\n", "main moved")
    res = _merge(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        verify_evidence={"passed": True, "ref": "review-cycle-7"},
    )
    assert res.status == 200, res.payload
    assert res.payload["post_rebase_verify_ref"] == "review-cycle-7"
    assert _head(repo, "refs/heads/main") == res.payload["rebased_head"]
    assert res.payload["target_old_commit"] == main_moved


def test_merge_target_moved_with_weak_evidence_rejected(world, tmp_path):
    repo, token, branch, run, head, acceptance_id = _accepted_branch(
        world, tmp_path, file_name="src/feature.py", text="print('feature')\n"
    )
    branch_id = branch["branch_id"]
    main_moved = _commit_on_main(repo, "src/main_only.py", "print('main')\n", "main moved")
    weak = _merge(
        world,
        token,
        branch_id,
        acceptance_id=acceptance_id,
        verify_evidence={"summary": "looks fine"},
    )
    assert weak.status == 409, weak.payload
    assert weak.payload["code"] == "revalidation_required"
    assert _head(repo, "refs/heads/main") == main_moved
    assert _branch(world, branch_id)["state"] == "changes_requested"


def test_merge_target_moved_with_waived_policy(world, tmp_path):
    repo, token, branch, run, head, acceptance_id = _accepted_branch(
        world, tmp_path, file_name="src/feature.py", text="print('feature')\n"
    )
    conn = world.writer()
    try:
        conn.execute("UPDATE projects SET rebase_revalidation = 'off' WHERE id = ?", (PRJ,))
        conn.commit()
    finally:
        conn.close()
    branch_id = branch["branch_id"]
    main_moved = _commit_on_main(repo, "src/main_only.py", "print('main')\n", "main moved")
    waived = _merge(world, token, branch_id, acceptance_id=acceptance_id)
    assert waived.status == 200, waived.payload
    assert waived.payload["post_rebase_verify_ref"] == "waived:rebase_revalidation=off"
    assert _head(repo, "refs/heads/main") == waived.payload["rebased_head"]
    assert waived.payload["target_old_commit"] == main_moved


# ══════════════════════════════════════════════════════════════════════════
# ⑤ merge_target_ref 解析
# ══════════════════════════════════════════════════════════════════════════


def test_merge_target_ref_resolution_fast_forwards_requested_branch(world, tmp_path):
    repo, token, branch, run, head, acceptance_id = _accepted_branch(world, tmp_path)
    branch_id = branch["branch_id"]
    # 建一个 release 分支并让 branch 指向它
    _git(repo, "branch", "release", "main")
    conn = world.writer()
    try:
        row = store.get_branch(conn, branch_id)
        assert row is not None
        store.update_branch(
            conn,
            branch_id,
            expected_version=int(row["version"]),
            merge_target_ref="refs/heads/release",
        )
    finally:
        conn.close()
    main_before = _head(repo, "refs/heads/main")
    res = _merge(world, token, branch_id, acceptance_id=acceptance_id)
    assert res.status == 200, res.payload
    assert res.payload["merge"]["target_ref"] == "release"
    assert _head(repo, "refs/heads/release") == res.payload["rebased_head"]
    assert _head(repo, "refs/heads/main") == main_before
    assert _branch(world, branch_id)["merge_target_ref"] == "release"
