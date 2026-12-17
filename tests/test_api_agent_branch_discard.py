"""0.3.0 · S2e2 —— 分支放弃（discard 清理）与审计还原（脱敏 + 分页）。

真源：``docs/contracts/api-v1.yaml``（``POST /v1/agent-branches/{branchId}/discard``、
``GET /v1/agent-branches/{branchId}/audit``）+ 设计 ``docs/design/agent-branches.md`` §17。

覆盖判据：

1. **成功放弃**：worktree 被移除（git worktree 登记与目录都不在）、残留 integration
   worktree 被清理、分支 ``state=discarded``、活动 run 级联取消、终态 run 不变、
   git 分支 ref 与 branch / run 记录保留、写 ``branch.discarded`` 事件 +
   ``agent_branch.discarded`` 审计；审计视图返回同一 discard record。
2. **幂等**：重复调用（已 discarded）返回同一 record（``deduplicated=true``），
   不产生第二次清理 / 第二条审计。
3. **终态拒绝**：已 ``merged`` 分支不可 discard ⇒ 409 ``branch_already_merged``。
4. **权限**：producer run 放弃已验收分支 ⇒ 403 ``discard_not_allowed``；父 run /
   ``role=merger`` + grant 授权 / 人类 owner 放行；跨 owner ⇒ 404。未知字段 400。
5. **清理失败 fail closed**：worktree 删不掉 ⇒ 409 ``worktree_cleanup_failed``，
   分支状态不变、活动 run 不取消、不写审计。
6. **env cleanup**：cleanup 步骤失败只记录在 ``env_cleanup``（不阻断放弃）。
7. **审计**：脱敏（密钥 / endpoint / 对话正文 ⇒ ``[redacted]``）、事件流 keyset 分页
   （limit / cursor / 无重复无遗漏）、handoff 只给元数据不展开 manifest 正文。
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

PRJ = "prj-discard"
OWNER_UID = "uid-discard-owner"
OTHER_UID = "uid-discard-other"
REVIEWER_UID = "uid-discard-reviewer"
RECIPE_REF = "cleanup-demo"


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
    raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle(method, target, headers, raw)


def _setup_project(world: World, repo: Path) -> None:
    world.add_project(PRJ)
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    world.add_member(OTHER_UID, "developer", project_id=PRJ)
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
        world, "POST", f"/v1/agent-runs/{run_id}/claim", token=token,
        body={"worker_id": "worker-1"},
    )


def _finish(world: World, token: str, run_id: str, attempt_id: str, status: str = "succeeded"):
    return _call(
        world, "POST", f"/v1/agent-runs/{run_id}/attempts/{attempt_id}/finish", token=token,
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


def _branch(world: World, branch_id: str) -> dict[str, Any]:
    conn = world.writer()
    try:
        row = store.get_branch(conn, branch_id)
        assert row is not None
        return row
    finally:
        conn.close()


def _run(world: World, run_id: str) -> dict[str, Any]:
    conn = world.writer()
    try:
        row = store.get_run(conn, run_id)
        assert row is not None
        return row
    finally:
        conn.close()


def _worktree_paths(repo: Path) -> list[str]:
    return [
        os.path.abspath(line[len("worktree ") :])
        for line in _git(repo, "worktree", "list", "--porcelain").stdout.splitlines()
        if line.startswith("worktree ")
    ]


def _branch_fixture(world: World, tmp_path: Path, **branch_body: Any):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    body: dict[str, Any] = {
        "project_id": PRJ,
        "name": "b-discard",
        "file_scope": ["src"],
        "coordination_mode": "solo",
    }
    body.update(branch_body)
    res = _call(world, "POST", "/v1/agent-branches", token=token, body=body)
    assert res.status == 201, res.payload
    return repo, token, res.payload


def _discard(world: World, token: str, branch_id: str, **body: Any):
    return _call(
        world, "POST", f"/v1/agent-branches/{branch_id}/discard", token=token, body=body
    )


def _count_domain_discard_events(world: World, branch_id: str) -> int:
    conn = world.writer()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM domain_events WHERE action = 'agent_branch.discarded'"
            " AND resource_type = 'agent_branch' AND resource_id = ?",
            (branch_id,),
        ).fetchone()
        return int(row["n"] or 0)
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════
# ① 成功放弃 + 清理 + 取消 + 幂等 + 审计还原
# ══════════════════════════════════════════════════════════════════════════


def test_discard_removes_worktree_cancels_runs_and_is_idempotent(world, tmp_path):
    repo, token, branch = _branch_fixture(world, tmp_path)
    branch_id = branch["branch_id"]
    workspace_ref = Path(branch["workspace_ref"])

    done = _succeeded_run(world, token, branch_id=branch_id)
    head = _commit_in_worktree(branch)
    manifest = {
        "version": 1,
        "run_id": done["run_id"],
        "summary": "handoff before discard",
        "branch_id": branch_id,
        "base_commit": branch["base_commit"],
        "snapshot_commit": branch["base_snapshot_commit"],
        "head_commit": head,
        "patch_digest": handoff.compute_patch_digest(
            branch["workspace_ref"], branch["base_snapshot_commit"], head
        ),
        "env_fingerprint": branch["env_fingerprint"],
        "changed_files": ["src/app.py"],
        "commands": [],
        "tests": [],
        "blockers": [],
    }
    submitted = _call(
        world, "POST", f"/v1/agent-runs/{done['run_id']}/handoff", token=token, body=manifest
    )
    assert submitted.status == 201, submitted.payload

    active = _create_run(world, token, branch_id=branch_id, role="executor")
    assert active.status == 201, active.payload
    active_id = active.payload["run_id"]

    # 残留 integration worktree（模拟崩溃遗留）
    residue = workspace_ref.parent / ".integration" / f"merge-{branch_id}-stale"
    residue.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "--detach", str(residue), branch["base_commit"])
    assert residue.exists()

    git_branch_before = _git(
        repo, "rev-parse", "--verify", f"refs/heads/agent-branch/{branch_id}"
    ).stdout.strip()
    assert git_branch_before

    version_before = int(_branch(world, branch_id)["version"])
    res = _discard(
        world, token, branch_id, reason="no longer needed", request_id="disc-1"
    )
    assert res.status == 200, res.payload
    payload = res.payload
    assert payload["branch_id"] == branch_id
    assert payload["branch_state"] == "discarded"
    assert payload["discarded"] is True
    assert payload["deduplicated"] is False
    assert payload["reason"] == "no longer needed"
    assert payload["worktree"]["status"] == "removed"
    assert payload["worktree"]["removed"] is True
    assert payload["worktree_removed"] is True
    assert payload["worktree"]["workspace_ref"] == str(workspace_ref)
    assert active_id in payload["cancelled_run_ids"]
    assert done["run_id"] in payload["unchanged_run_ids"]
    assert payload["integration_cleanup"]["removed"] == [str(residue)]
    assert payload["env_cleanup"]["status"] in ("skipped", "unavailable")

    # 文件系统：worktree / integration 残留都没了
    assert not workspace_ref.exists()
    assert not residue.exists()
    assert str(workspace_ref) not in _worktree_paths(repo)

    # git 分支 ref 保留（证据不删）
    assert (
        _git(repo, "rev-parse", "--verify", f"refs/heads/agent-branch/{branch_id}").stdout.strip()
        == git_branch_before
    )

    # DB：分支终态 + version +1；run 级联取消；终态 run 不变；事件写入
    branch_after = _branch(world, branch_id)
    assert branch_after["state"] == "discarded"
    assert int(branch_after["version"]) == version_before + 1
    assert branch_after["merged_head_commit"] == ""
    assert _run(world, active_id)["status"] == "cancelled"
    assert _run(world, done["run_id"])["status"] == "succeeded"
    conn = world.writer()
    try:
        event_types = [
            item["event_type"] for item in store.list_events(conn, done["run_id"], limit=200)
        ] + [
            item["event_type"] for item in store.list_events(conn, active_id, limit=200)
        ]
    finally:
        conn.close()
    assert "branch.discarded" in event_types
    assert _count_domain_discard_events(world, branch_id) == 1

    # 审计视图还原 discard 链
    audit = world.get(f"/v1/agent-branches/{branch_id}/audit", token=token)
    assert audit.status == 200, audit.payload
    body = audit.payload
    assert body["discard"]["branch_id"] == branch_id
    assert body["discard"]["reason"] == "no longer needed"
    assert body["discard"]["event_id"] == payload["event_id"]
    assert body["discard"]["cancelled_run_ids"] == payload["cancelled_run_ids"]
    assert body["branch"]["state"] == "discarded"
    assert any(ev["event_type"] == "branch.discarded" for ev in body["events"])
    # handoff 只给元数据，不展开 manifest 正文
    assert body["handoffs"] and "manifest" not in body["handoffs"][0]
    assert body["handoffs"][0]["manifest_digest"] == submitted.payload.get(
        "manifest_digest", body["handoffs"][0]["manifest_digest"]
    )

    # 幂等：重复调用返回同一 record，不再清理、不再写审计
    again = _discard(
        world, token, branch_id, reason="second try", request_id="disc-1"
    )
    assert again.status == 200, again.payload
    again_payload = again.payload
    assert again_payload["deduplicated"] is True
    assert again_payload["event_id"] == payload["event_id"]
    assert again_payload["reason"] == "no longer needed"
    assert again_payload["discard"] == payload["discard"]
    assert _count_domain_discard_events(world, branch_id) == 1
    assert _branch(world, branch_id)["state"] == "discarded"


# ══════════════════════════════════════════════════════════════════════════
# ② 终态拒绝：merged 不可 discard
# ══════════════════════════════════════════════════════════════════════════


def test_discard_rejects_merged_branch(world, tmp_path):
    repo, token, branch = _branch_fixture(world, tmp_path)
    branch_id = branch["branch_id"]
    conn = world.writer()
    try:
        store.update_branch(
            conn,
            branch_id,
            state="merged",
            merged_head_commit="abc123",
            merge_target_ref="refs/heads/main",
            now_ms=1_700_000_000_000,
        )
    finally:
        conn.close()

    res = _discard(world, token, branch_id, reason="try discard")
    assert res.status == 409, res.payload
    assert res.payload["code"] == "branch_already_merged"
    assert res.payload["details"]["branch_id"] == branch_id
    assert _branch(world, branch_id)["state"] == "merged"
    assert Path(branch["workspace_ref"]).exists()


# ══════════════════════════════════════════════════════════════════════════
# ③ 权限
# ══════════════════════════════════════════════════════════════════════════


def _accepted_branch(world: World, tmp_path: Path, *, grant: dict[str, Any] | None = None):
    repo, token, branch = _branch_fixture(world, tmp_path)
    branch_id = branch["branch_id"]
    run = _succeeded_run(world, token, branch_id=branch_id)
    head = _commit_in_worktree(branch)
    manifest = {
        "version": 1,
        "run_id": run["run_id"],
        "summary": "accepted handoff",
        "branch_id": branch_id,
        "base_commit": branch["base_commit"],
        "snapshot_commit": branch["base_snapshot_commit"],
        "head_commit": head,
        "patch_digest": handoff.compute_patch_digest(
            branch["workspace_ref"], branch["base_snapshot_commit"], head
        ),
        "env_fingerprint": branch["env_fingerprint"],
        "changed_files": ["src/app.py"],
        "commands": [],
        "tests": [],
        "blockers": [],
    }
    submitted = _call(
        world, "POST", f"/v1/agent-runs/{run['run_id']}/handoff", token=token, body=manifest
    )
    assert submitted.status == 201, submitted.payload
    payload: dict[str, Any] = {
        "assignee_kind": "human",
        "assignee_ref": REVIEWER_UID,
        "criteria_version": "v1",
    }
    if grant is not None:
        payload["grant_json"] = grant
    created = _call(
        world, "POST", f"/v1/agent-branches/{branch_id}/acceptance-tasks",
        token=token, body=payload,
    )
    assert created.status == 201, created.payload
    acceptance_id = created.payload["acceptance"]["acceptance_id"]
    reviewed = _call(
        world, "POST", f"/v1/agent-branches/{branch_id}/review", token=token,
        body={"acceptance_id": acceptance_id, "verdict": "pass", "reasons": ["ok"]},
    )
    assert reviewed.status == 200, reviewed.payload
    return repo, token, branch, run, acceptance_id


def test_discard_permissions_producer_blocked_controller_allowed(world, tmp_path):
    repo, token, branch, run, _acceptance_id = _accepted_branch(
        world, tmp_path, grant={"merge": True}
    )
    branch_id = branch["branch_id"]

    # producer run 不能放弃已验收分支
    denied = _discard(
        world, token, branch_id, reason="self discard", actor_run_id=run["run_id"]
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "discard_not_allowed"
    assert Path(branch["workspace_ref"]).exists()
    assert _branch(world, branch_id)["state"] != "discarded"

    # 不存在的 actor_run_id ⇒ 404
    missing = _discard(world, token, branch_id, actor_run_id="ar_missing")
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "agent_run_not_found"

    # 跨 owner ⇒ 404（不泄露存在性）
    other = _human(world, OTHER_UID)
    hidden = _discard(world, other, branch_id, reason="not mine")
    assert hidden.status == 404, hidden.payload
    assert hidden.payload["code"] == "agent_branch_not_found"

    # role=merger 且 grant 授予 merge ⇒ 放行
    merger = _create_run(world, token, role="merger")
    assert merger.status == 201, merger.payload
    allowed = _discard(
        world, token, branch_id, reason="controller discard",
        actor_run_id=merger.payload["run_id"],
    )
    assert allowed.status == 200, allowed.payload
    assert allowed.payload["branch_state"] == "discarded"
    assert not Path(branch["workspace_ref"]).exists()


def test_discard_unknown_field_rejected(world, tmp_path):
    _repo, token, branch = _branch_fixture(world, tmp_path)
    res = _discard(world, token, branch["branch_id"], reason="ok", bogus=1)
    assert res.status == 400, res.payload
    assert res.payload["code"] == "invalid_argument"


# ══════════════════════════════════════════════════════════════════════════
# ④ 清理失败 fail closed
# ══════════════════════════════════════════════════════════════════════════


def test_discard_worktree_failure_fails_closed_without_state_change(world, tmp_path):
    repo, token, branch = _branch_fixture(world, tmp_path)
    branch_id = branch["branch_id"]
    workspace_ref = Path(branch["workspace_ref"])

    active = _create_run(world, token, branch_id=branch_id, role="executor")
    assert active.status == 201, active.payload
    active_id = active.payload["run_id"]

    # 把 worktree 摘掉，换成一个父目录只读的普通目录 ⇒ shutil.rmtree 必失败
    _git(repo, "worktree", "remove", "--force", str(workspace_ref))
    _git(repo, "worktree", "prune")
    workspace_ref.mkdir(parents=True, exist_ok=True)
    (workspace_ref / "blocker.txt").write_text("x\n", encoding="utf-8")
    parent = workspace_ref.parent
    os.chmod(parent, 0o500)
    try:
        res = _discard(world, token, branch_id, reason="cannot cleanup")
        assert res.status == 409, res.payload
        assert res.payload["code"] == "worktree_cleanup_failed"
        assert _branch(world, branch_id)["state"] != "discarded"
        assert _run(world, active_id)["status"] != "cancelled"
        assert _count_domain_discard_events(world, branch_id) == 0
    finally:
        os.chmod(parent, 0o700)
        (workspace_ref / "blocker.txt").unlink(missing_ok=True)
        workspace_ref.rmdir()


# ══════════════════════════════════════════════════════════════════════════
# ⑤ env cleanup 失败只记录、不阻断
# ══════════════════════════════════════════════════════════════════════════


def _write_cleanup_recipe(tmp_path: Path, *, cleanup_exit: int) -> None:
    document = {
        "projects": {
            PRJ: {
                "recipes": {
                    RECIPE_REF: {
                        "version": 1,
                        "prepare": ["sh", "-c", "true"],
                        "verify": ["sh", "-c", "true"],
                        "cleanup": ["sh", "-c", f"exit {cleanup_exit}"],
                        "timeout_seconds": 10,
                        "env_allowlist": [],
                    }
                }
            }
        }
    }
    (tmp_path / "env-recipes.json").write_text(json.dumps(document), encoding="utf-8")


def test_discard_env_cleanup_failure_is_recorded_but_not_blocking(world, tmp_path):
    _write_cleanup_recipe(tmp_path, cleanup_exit=7)
    repo, token, branch = _branch_fixture(world, tmp_path, env_recipe_ref=RECIPE_REF)
    branch_id = branch["branch_id"]

    res = _discard(world, token, branch_id, reason="cleanup fails")
    assert res.status == 200, res.payload
    payload = res.payload
    assert payload["branch_state"] == "discarded"
    assert payload["env_cleanup"]["status"] == "failed"
    assert payload["env_cleanup"]["recipe_ref"] == RECIPE_REF
    assert payload["env_cleanup"]["steps"][0]["step"] == "cleanup"
    assert payload["env_cleanup"]["steps"][0]["exit_code"] == 7
    assert payload["worktree"]["status"] == "removed"
    assert not Path(branch["workspace_ref"]).exists()
    # 审计 record 完整保留 env_cleanup 失败事实
    audit = world.get(f"/v1/agent-branches/{branch_id}/audit", token=token)
    assert audit.status == 200, audit.payload
    assert audit.payload["discard"]["env_cleanup"]["status"] == "failed"


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 审计：脱敏 + 事件流分页
# ══════════════════════════════════════════════════════════════════════════


def test_audit_redacts_secrets_and_paginates_events(world, tmp_path):
    repo, token, branch = _branch_fixture(world, tmp_path)
    branch_id = branch["branch_id"]
    run = _succeeded_run(world, token, branch_id=branch_id)

    conn = world.writer()
    try:
        for index in range(5):
            store.append_event(
                conn,
                run["run_id"],
                f"test.event_{index}",
                actor_uid=OWNER_UID,
                payload={"index": index},
                now_ms=1_700_000_100_000 + index,
            )
        store.append_event(
            conn,
            run["run_id"],
            "test.sensitive",
            actor_uid=OWNER_UID,
            payload={
                "api_key": "sk-should-not-leak",
                "note": "call https://internal.example.local/v1 now",
                "messages": [{"role": "user", "content": "secret chat"}],
                "command": "echo ok",
                "nested": {"token": "abc", "safe": "value"},
            },
            now_ms=1_700_000_100_099,
        )
    finally:
        conn.close()

    seen: list[str] = []
    cursor: str | None = None
    first_cursor: str | None = None
    pages = 0
    last_body: dict[str, Any] = {}
    while True:
        url = f"/v1/agent-branches/{branch_id}/audit?limit=2"
        if cursor:
            url += f"&cursor={cursor}"
        res = world.get(url, token=token)
        assert res.status == 200, res.payload
        body = res.payload
        last_body = body
        assert body["limit"] == 2
        assert len(body["events"]) <= 2
        seen.extend(ev["event_id"] for ev in body["events"])
        pages += 1
        cursor = body.get("events_next_cursor")
        if cursor and first_cursor is None:
            first_cursor = cursor
        if not cursor:
            break
        assert pages < 50
    total_events = len(
        store.list_events(world.writer(), run["run_id"], limit=200)
    )
    assert len(seen) == total_events
    assert len(set(seen)) == total_events
    assert pages >= 2

    # 脱敏：密钥 / URL / 对话正文都被 redact，安全字段保留
    full = world.get(f"/v1/agent-branches/{branch_id}/audit?limit=200", token=token)
    assert full.status == 200, full.payload
    events = full.payload["events"]
    sensitive = next(ev for ev in events if ev["event_type"] == "test.sensitive")
    payload = sensitive["payload"]
    assert payload["api_key"] == "[redacted]"
    assert "internal.example.local" not in payload["note"]
    assert "[redacted]" in payload["note"]
    assert payload["messages"] == "[redacted]"
    assert payload["command"] == "echo ok"
    assert payload["nested"]["token"] == "[redacted]"
    assert payload["nested"]["safe"] == "value"

    # 游标绑定分支：拿本分支游标去别的分支 ⇒ 400 invalid_cursor
    other_branch_res = _call(
        world, "POST", "/v1/agent-branches", token=token,
        body={
            "project_id": PRJ,
            "name": "b-other",
            "file_scope": ["src"],
            "coordination_mode": "solo",
        },
    )
    assert other_branch_res.status == 201, other_branch_res.payload
    cross = world.get(
        f"/v1/agent-branches/{other_branch_res.payload['branch_id']}/audit"
        f"?cursor={first_cursor or 'garbage'}",
        token=token,
    )
    assert cross.status == 400, cross.payload
    assert cross.payload["code"] == "invalid_cursor"

    # 审计其它投影：attempts / context_manifests / env_fingerprint / file_scope 都在
    assert "attempts" in full.payload
    assert isinstance(full.payload["context_manifests"], list)
    assert "env_fingerprint" in full.payload
    assert full.payload["file_scope"] == ["src"]
