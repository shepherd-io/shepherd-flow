"""0.3.0 · S2b3 —— 分支环境配方 / 指纹 API（POST env:verify / env:cleanup）。

真源：``docs/contracts/api-v1.yaml``（``POST /v1/agent-branches`` 的
``env_recipe_ref``、``.../env:verify``、``.../env:cleanup``）+
``docs/design/agent-branches.md`` §11（环境配方与指纹）。

覆盖判据：
1. **创建即冻结**：无 recipe ⇒ ``env_state=baseline`` + 指纹已写；有 recipe ⇒
   ``pending``；未知 ref / 坏配置 ⇒ 400 fail closed（不落半条分支）。
2. **env:verify**：无 recipe ⇒ baseline；有 recipe ⇒ 跑 prepare + verify；
   成功 ``verified``（可 claim）；非零 / 超时 ⇒ ``failed``（claim 409 ``env_failed``）；
   未验证的 pending ⇒ claim 409 ``env_not_verified``。
3. **drift**：worktree lockfile 变化 ⇒ 重算指纹不一致 ⇒ ``env_state=drift``，
   env:verify 返回 drift，claim/resume 409 ``env_drift``。
4. **env:cleanup**：无 recipe ⇒ ``skipped``；有 recipe ⇒ 跑 cleanup（成功转
   ``pending``）；**worktree 不删**。
5. **owner 隔离 / 输入收敛**：他人分支 404；请求体只收空对象。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-env"
OWNER_UID = "uid-env-owner"
OTHER_UID = "uid-env-other"
RECIPE_REF = "py-basic"

RECIPE_BODY = {
    "version": 1,
    "prepare": ["sh", "-c", "echo prepared > .env-prepared"],
    "verify": ["sh", "-c", "test -f .env-prepared"],
    "cleanup": ["sh", "-c", "rm -f .env-prepared .env-prepared-fail"],
    "timeout_seconds": 30,
    "env_allowlist": ["APP_MODE"],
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


def _verify(world: World, token: str, branch_id: str, **body: Any):
    return _call(
        world, "POST", f"/v1/agent-branches/{branch_id}/env:verify", token=token, body=body
    )


def _cleanup(world: World, token: str, branch_id: str, **body: Any):
    return _call(
        world, "POST", f"/v1/agent-branches/{branch_id}/env:cleanup", token=token, body=body
    )


def _create_run(world: World, token: str, **body: Any):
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


def _branch_count(world: World) -> int:
    conn = world.writer()
    try:
        return int(conn.execute("SELECT COUNT(*) FROM agent_branches").fetchone()[0])
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════
# ① 创建时冻结 env 指纹 / 状态
# ══════════════════════════════════════════════════════════════════════════


def test_create_branch_without_recipe_is_baseline_with_fingerprint(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)

    res = _create_branch(world, token, name="feature-baseline")
    assert res.status == 201, res.payload
    branch = res.payload
    assert branch["env_recipe_ref"] == ""
    assert branch["env_state"] == "baseline"
    assert branch["env_verified_at_ms"] is None
    fingerprint = branch["env_fingerprint"]
    assert isinstance(fingerprint, dict) and fingerprint.get("digest")
    assert fingerprint["recipe_ref"] == ""
    assert fingerprint["snapshot_commit"] == branch["base_snapshot_commit"]

    # 详情接口同形
    detail = _call(world, "GET", f"/v1/agent-branches/{branch['branch_id']}", token=token)
    assert detail.status == 200, detail.payload
    assert detail.payload["branch"]["env_state"] == "baseline"
    assert detail.payload["branch"]["env_fingerprint"]["digest"] == fingerprint["digest"]


def test_create_branch_with_recipe_is_pending(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    _write_catalog(tmp_path)
    token = _human(world, OWNER_UID)

    res = _create_branch(world, token, name="feature-recipe", env_recipe_ref=RECIPE_REF)
    assert res.status == 201, res.payload
    branch = res.payload
    assert branch["env_recipe_ref"] == RECIPE_REF
    assert branch["env_state"] == "pending"
    assert branch["env_verified_at_ms"] is None
    fingerprint = branch["env_fingerprint"]
    assert fingerprint["recipe_ref"] == RECIPE_REF
    assert fingerprint["recipe_version"] == 1
    # 声明了 allowlist 变量：只记存在性（bool），不记值
    assert set(fingerprint["env_present"]) == {"APP_MODE"}
    assert isinstance(fingerprint["env_present"]["APP_MODE"], bool)


def test_create_branch_with_unknown_recipe_fails_closed_without_side_effects(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)

    res = _create_branch(world, token, name="bad", env_recipe_ref="nope")
    assert res.status == 400, res.payload
    assert res.payload["code"] == "env_recipe_not_found"
    assert res.payload["details"]["recipe_ref"] == "nope"
    assert _branch_count(world) == 0
    # worktree 也没建（workspace 目录下无 agent-branches 子目录）
    assert not (tmp_path / "workspace" / "agent-branches").exists()


def test_create_branch_with_invalid_recipe_catalog_fails_closed(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    _write_catalog(tmp_path, {"bad": {"version": 1, "prepare": "sh -c true"}})
    token = _human(world, OWNER_UID)

    res = _create_branch(world, token, name="bad", env_recipe_ref="bad")
    assert res.status == 400, res.payload
    assert res.payload["code"] == "env_recipe_invalid"
    assert _branch_count(world) == 0


# ══════════════════════════════════════════════════════════════════════════
# ② env:verify 与 claim 闸门
# ══════════════════════════════════════════════════════════════════════════


def test_pending_branch_blocks_claim_until_env_verified(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    _write_catalog(tmp_path)
    token = _human(world, OWNER_UID)

    created = _create_branch(world, token, name="feature", env_recipe_ref=RECIPE_REF)
    assert created.status == 201, created.payload
    branch = created.payload
    run_res = _create_run(world, token, branch_id=branch["branch_id"])
    assert run_res.status == 201, run_res.payload
    run = run_res.payload

    blocked = _claim(world, token, run["run_id"])
    assert blocked.status == 409, blocked.payload
    assert blocked.payload["code"] == "env_not_verified"
    assert blocked.payload["details"]["env_state"] == "pending"

    verified = _verify(world, token, branch["branch_id"])
    assert verified.status == 200, verified.payload
    payload = verified.payload
    assert payload["branch_id"] == branch["branch_id"]
    assert payload["env_state"] == "verified"
    assert payload["env_recipe_ref"] == RECIPE_REF
    assert payload["fingerprint_matches"] is True
    assert payload["fingerprint_digest"] == branch["env_fingerprint"]["digest"]
    assert payload["env_verified_at_ms"] is not None
    assert [step["step"] for step in payload["steps"]] == ["prepare", "verify"]
    assert all(step["status"] == "ok" for step in payload["steps"])
    # 响应不含 argv（脱敏）
    assert "sh" not in json.dumps(payload["steps"])

    # worktree 里真的跑过 prepare
    assert (Path(branch["workspace_ref"]) / ".env-prepared").exists()

    claimed = _claim(world, token, run["run_id"])
    assert claimed.status == 200, claimed.payload

    # 落库状态
    row = _branch_row(world, branch["branch_id"])
    assert row["env_state"] == "verified"
    assert row["env_verified_at_ms"] == payload["env_verified_at_ms"]


def test_verify_baseline_branch_confirms_baseline(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)

    created = _create_branch(world, token, name="no-recipe")
    assert created.status == 201, created.payload
    branch = created.payload

    res = _verify(world, token, branch["branch_id"])
    assert res.status == 200, res.payload
    assert res.payload["env_state"] == "baseline"
    assert res.payload["fingerprint_matches"] is True
    assert res.payload["steps"] == []
    assert res.payload["env_verified_at_ms"] is not None


def test_failed_recipe_marks_env_failed_and_blocks_claim(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    _write_catalog(
        tmp_path,
        {
            "broken": {
                "version": 1,
                "prepare": ["sh", "-c", "exit 3"],
                "verify": ["sh", "-c", "true"],
                "env_allowlist": [],
            }
        },
    )
    token = _human(world, OWNER_UID)
    created = _create_branch(world, token, name="broken", env_recipe_ref="broken")
    assert created.status == 201, created.payload
    branch = created.payload
    run_res = _create_run(world, token, branch_id=branch["branch_id"])
    assert run_res.status == 201, run_res.payload

    res = _verify(world, token, branch["branch_id"])
    assert res.status == 200, res.payload
    assert res.payload["env_state"] == "failed"
    assert res.payload["steps"][0]["status"] == "failed"
    assert res.payload["steps"][0]["exit_code"] == 3
    assert res.payload["env_verified_at_ms"] is None

    blocked = _claim(world, token, run_res.payload["run_id"])
    assert blocked.status == 409, blocked.payload
    assert blocked.payload["code"] == "env_failed"
    assert blocked.payload["details"]["env_state"] == "failed"


def test_verify_timeout_marks_env_failed(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    _write_catalog(
        tmp_path,
        {
            "slow": {
                "version": 1,
                "prepare": ["sh", "-c", "sleep 5"],
                "verify": ["sh", "-c", "true"],
                "timeout_seconds": 0.2,
                "env_allowlist": [],
            }
        },
    )
    token = _human(world, OWNER_UID)
    branch = _create_branch(world, token, name="slow", env_recipe_ref="slow").payload

    res = _verify(world, token, branch["branch_id"])
    assert res.status == 200, res.payload
    assert res.payload["env_state"] == "failed"
    assert res.payload["steps"][0]["status"] == "timeout"
    assert res.payload["steps"][0]["timed_out"] is True


def test_verify_unknown_branch_is_404(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)

    res = _verify(world, token, "ab-missing")
    assert res.status == 404, res.payload
    assert res.payload["code"] == "agent_branch_not_found"


def test_env_endpoints_are_owner_scoped(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    other = _human(world, OTHER_UID)
    branch = _create_branch(world, token, name="mine").payload

    hidden = _verify(world, other, branch["branch_id"])
    assert hidden.status == 404, hidden.payload
    assert hidden.payload["code"] == "agent_branch_not_found"

    hidden_cleanup = _cleanup(world, other, branch["branch_id"])
    assert hidden_cleanup.status == 404, hidden_cleanup.payload


def test_env_endpoints_reject_unknown_body_fields(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    branch = _create_branch(world, token, name="strict").payload

    for call in (_verify, _cleanup):
        res = call(world, token, branch["branch_id"], command="rm -rf /")
        assert res.status == 400, res.payload
        assert res.payload["code"] == "invalid_argument"
        assert res.payload["details"]["field"] == "command"


# ══════════════════════════════════════════════════════════════════════════
# ③ drift：指纹重算不一致 ⇒ env_state=drift + 拒绝 claim
# ══════════════════════════════════════════════════════════════════════════


def test_lockfile_change_causes_verify_drift_and_blocks_claim(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)

    created = _create_branch(world, token, name="drift")
    assert created.status == 201, created.payload
    branch = created.payload
    worktree = Path(branch["workspace_ref"])

    # 指纹冻结之后，worktree 里多了 lockfile ⇒ 重算不一致
    (worktree / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    res = _verify(world, token, branch["branch_id"])
    assert res.status == 200, res.payload
    assert res.payload["env_state"] == "drift"
    assert res.payload["fingerprint_matches"] is False
    assert res.payload["env_verified_at_ms"] is None
    assert "drift" in res.payload["summary"]

    run_res = _create_run(world, token, branch_id=branch["branch_id"])
    assert run_res.status == 201, run_res.payload
    blocked = _claim(world, token, run_res.payload["run_id"])
    assert blocked.status == 409, blocked.payload
    assert blocked.payload["code"] == "env_drift"
    assert _branch_row(world, branch["branch_id"])["env_state"] == "drift"


def test_claim_recomputes_fingerprint_and_marks_drift_when_changed(world, tmp_path):
    """即使没调过 env:verify，claim 也会重算指纹；不一致 ⇒ 标 drift 并 409。"""
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    _write_catalog(tmp_path)
    token = _human(world, OWNER_UID)

    created = _create_branch(world, token, name="drift-on-claim", env_recipe_ref=RECIPE_REF)
    branch = created.payload
    assert _verify(world, token, branch["branch_id"]).payload["env_state"] == "verified"
    run_res = _create_run(world, token, branch_id=branch["branch_id"])
    assert run_res.status == 201, run_res.payload

    # verify 通过后 worktree 环境变了（lockfile 出现）
    (Path(branch["workspace_ref"]) / "package-lock.json").write_text("{}", encoding="utf-8")

    blocked = _claim(world, token, run_res.payload["run_id"])
    assert blocked.status == 409, blocked.payload
    assert blocked.payload["code"] == "env_drift"
    assert blocked.payload["details"].get("reason") == "fingerprint_mismatch"
    assert _branch_row(world, branch["branch_id"])["env_state"] == "drift"


# ══════════════════════════════════════════════════════════════════════════
# ④ env:cleanup
# ══════════════════════════════════════════════════════════════════════════


def test_cleanup_without_recipe_is_skipped(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    branch = _create_branch(world, token, name="no-cleanup").payload

    res = _cleanup(world, token, branch["branch_id"])
    assert res.status == 200, res.payload
    assert res.payload["cleanup_status"] == "skipped"
    assert res.payload["env_state"] == "baseline"
    assert res.payload["steps"] == []
    # worktree 仍在
    assert Path(branch["workspace_ref"]).is_dir()


def test_cleanup_runs_recipe_and_keeps_worktree(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    _write_catalog(tmp_path)
    token = _human(world, OWNER_UID)
    branch = _create_branch(world, token, name="cleanup", env_recipe_ref=RECIPE_REF).payload
    assert _verify(world, token, branch["branch_id"]).payload["env_state"] == "verified"
    worktree = Path(branch["workspace_ref"])
    assert (worktree / ".env-prepared").exists()

    res = _cleanup(world, token, branch["branch_id"])
    assert res.status == 200, res.payload
    assert res.payload["cleanup_status"] == "ok"
    assert res.payload["env_state"] == "pending"  # 清完需重新 verify
    assert res.payload["env_verified_at_ms"] is None
    assert not (worktree / ".env-prepared").exists()
    # 绝不删 worktree
    assert worktree.is_dir()
    assert _branch_row(world, branch["branch_id"])["env_state"] == "pending"


def test_cleanup_failure_marks_env_failed(world, tmp_path):
    repo = _make_repo(tmp_path)
    _setup_project(world, repo)
    _write_catalog(
        tmp_path,
        {
            "bad-cleanup": {
                "version": 1,
                "prepare": ["sh", "-c", "true"],
                "verify": ["sh", "-c", "true"],
                "cleanup": ["sh", "-c", "exit 9"],
                "env_allowlist": [],
            }
        },
    )
    token = _human(world, OWNER_UID)
    branch = _create_branch(world, token, name="bc", env_recipe_ref="bad-cleanup").payload
    assert _verify(world, token, branch["branch_id"]).payload["env_state"] == "verified"

    res = _cleanup(world, token, branch["branch_id"])
    assert res.status == 200, res.payload
    assert res.payload["cleanup_status"] == "failed"
    assert res.payload["env_state"] == "failed"
    assert Path(branch["workspace_ref"]).is_dir()
