"""0.3.0 · S2d1 —— 结构化 handoff manifest 校验、提交、读取与分支状态联动。

真源：``docs/contracts/api-v1.yaml``（``/v1/agent-runs/{runId}/handoff``）
+ 设计 ``docs/design/agent-branches.md`` §14（handoff manifest）。

覆盖判据：

1. **纯校验**：版本化 JSON manifest（非 Markdown）必填 / 类型 / 上限；拒绝完整对话
   键；拒绝密钥 / 凭据模式（fail closed 明确错误码）；拒绝未知字段。
2. **非工程 run**：claim → finish succeeded → 提交成功（201）；manifest 规范化落
   ``delivery_manifests``（``source_kind=agent_run``，``manifest_json``）；
   ``acceptance_state=not_required``、无 branch；同 digest 重放幂等（200，
   ``created=false``，同 delivery_id，不重复写事件）；GET 读回；跨 owner 404。
3. **工程分支**：worktree 真实提交 → finish succeeded → 有效 manifest ⇒ 201，
   branch ``open`` → ``submitted``，写 ``handoff.submitted`` 事件，branch manifest
   可读；``base_commit`` / ``snapshot_commit`` / ``head_commit`` / ``patch_digest`` /
   ``env_fingerprint`` 任一不一致 ⇒ 409 且不落库、不改 branch；非当前 run ⇒
   ``handoff_not_current_run``；run 未成功 ⇒ ``handoff_run_not_succeeded``；
   unknown effect ⇒ 409 ``unknown_effect``。
4. **读取 / 隔离**：未提交 ⇒ ``handoff=None``、空 digest；他人 ⇒ 404
   ``agent_run_not_found``；未知 query ⇒ 400。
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

PRJ = "prj-handoff"
OWNER_UID = "uid-handoff-owner"
OTHER_UID = "uid-handoff-other"
TOKEN_LEAK = "s" + "k-" + "abc" + "x" * 20 + "wxyz"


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


def _setup_project(world: World, repo: Path | None) -> None:
    world.add_project(PRJ)
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    conn = world.writer()
    try:
        conn.execute("UPDATE projects SET workspace_mode = 'integrated' WHERE id = ?", (PRJ,))
        if repo is not None:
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


def _post_handoff(world: World, token: str, run_id: str, body: Any, **headers: str):
    return _call(
        world,
        "POST",
        f"/v1/agent-runs/{run_id}/handoff",
        token=token,
        body=body,
        headers=headers or None,
    )


def _count_manifests(world: World) -> int:
    conn = world.writer()
    try:
        return int(conn.execute("SELECT COUNT(*) FROM delivery_manifests").fetchone()[0])
    finally:
        conn.close()


def _branch(world: World, branch_id: str) -> dict[str, Any]:
    conn = world.writer()
    try:
        row = store.get_branch(conn, branch_id)
        assert row is not None
        return row
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════
# ① 纯函数：schema / 对话 / 密钥拒绝
# ══════════════════════════════════════════════════════════════════════════


def test_validate_manifest_normalizes_non_engineering():
    normalized = handoff.validate_manifest(
        _minimal_manifest("ar_1"),
        expected_run_id="ar_1",
        expected_branch_id=None,
        engineering=False,
    )
    assert normalized["version"] == 1
    assert normalized["branch_id"] is None
    assert normalized["commands"] == [{"command": "pytest -q", "exit_code": None, "summary": ""}]
    assert normalized["tests"][0]["passed"] is True
    assert "base_commit" not in normalized
    digest = handoff.compute_manifest_digest(normalized)
    assert len(digest) == 64
    assert digest == handoff.compute_manifest_digest(dict(normalized))


@pytest.mark.parametrize(
    "mutator, reason",
    [
        (lambda m: "some markdown", "markdown_only"),
        (lambda m: {"markdown": "# hi"}, "markdown_only"),
        (lambda m: {**m, "messages": [{"role": "user"}]}, "full_conversation_forbidden"),
        (lambda m: {**m, "unknown_key": 1}, "unknown_field"),
        (lambda m: {k: v for k, v in m.items() if k != "summary"}, "missing_field"),
        (lambda m: {**m, "version": 2}, "unsupported_version"),
        (lambda m: {**m, "run_id": "ar_other"}, "run_id_mismatch"),
        (lambda m: {**m, "changed_files": ["/etc/passwd"]}, None),
        (lambda m: {**m, "tests": [{"command": "pytest"}]}, "missing_field"),
    ],
)
def test_validate_manifest_rejects_bad_input(mutator, reason):
    base = _minimal_manifest("ar_1")
    raw = mutator(base)
    with pytest.raises(handoff.HandoffError) as exc:
        handoff.validate_manifest(
            raw,
            expected_run_id="ar_1",
            expected_branch_id=None,
            engineering=False,
        )
    assert exc.value.code == handoff.CODE_MANIFEST_INVALID
    if reason is not None:
        assert exc.value.details.get("reason") == reason


def test_validate_manifest_rejects_secret_pattern_fail_closed():
    raw = _minimal_manifest("ar_1", summary=f"token is {TOKEN_LEAK}")
    with pytest.raises(handoff.HandoffError) as exc:
        handoff.validate_manifest(
            raw,
            expected_run_id="ar_1",
            expected_branch_id=None,
            engineering=False,
        )
    assert exc.value.code == handoff.CODE_SECRET_DETECTED


# ══════════════════════════════════════════════════════════════════════════
# ② 非工程 run：提交 / 幂等 / 读回 / 隔离
# ══════════════════════════════════════════════════════════════════════════


def test_non_engineering_handoff_submit_idempotent_and_readable(world, tmp_path):
    world.add_project(PRJ)
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    token = _human(world, OWNER_UID)
    other = _human(world, OTHER_UID)
    run = _succeeded_run(world, token)
    run_id = run["run_id"]

    empty = world.get(f"/v1/agent-runs/{run_id}/handoff", token=token)
    assert empty.status == 200, empty.payload
    assert empty.payload["handoff"] is None
    assert empty.payload["manifest_digest"] == ""

    manifest = _minimal_manifest(
        run_id,
        changed_files=["src/app.py"],
        commands=[{"command": "pytest -q", "exit_code": 0, "summary": "ok"}],
    )
    first = _post_handoff(world, token, run_id, manifest)
    assert first.status == 201, first.payload
    payload = first.payload
    assert payload["created"] is True
    assert payload["run_id"] == run_id
    assert payload["branch_state"] is None
    assert payload["acceptance_state"] == "not_required"
    digest = payload["manifest_digest"]
    assert len(digest) == 64
    assert payload["handoff"]["manifest_digest"] == digest
    assert payload["handoff"]["manifest"]["summary"] == "implemented handoff"
    assert payload["handoff"]["manifest"]["changed_files"] == ["src/app.py"]
    assert payload["handoff"]["source_kind"] == "agent_run"

    # 幂等重放：同 digest ⇒ 200 created=false，同 delivery_id，不重复写行
    replay = _post_handoff(world, token, run_id, manifest)
    assert replay.status == 200, replay.payload
    assert replay.payload["created"] is False
    assert replay.payload["handoff"]["delivery_id"] == payload["handoff"]["delivery_id"]
    assert _count_manifests(world) == 1

    # 读回 + 事件
    view = world.get(f"/v1/agent-runs/{run_id}/handoff", token=token)
    assert view.status == 200, view.payload
    assert view.payload["manifest_digest"] == digest
    assert view.payload["handoff"]["delivery_id"] == payload["handoff"]["delivery_id"]
    detail = world.get(f"/v1/agent-runs/{run_id}", token=token)
    assert detail.status == 200, detail.payload
    event_types = [e["event_type"] for e in detail.payload["events"]]
    assert event_types.count("handoff.submitted") == 1

    # 跨 owner 隔离（读写都 404）
    hidden_view = world.get(f"/v1/agent-runs/{run_id}/handoff", token=other)
    assert hidden_view.status == 404
    assert hidden_view.payload["code"] == "agent_run_not_found"
    hidden_post = _post_handoff(world, other, run_id, manifest)
    assert hidden_post.status == 404

    # 未知 query ⇒ 400
    bad_query = world.get(f"/v1/agent-runs/{run_id}/handoff?x=1", token=token)
    assert bad_query.status == 400


def test_handoff_rejects_markdown_conversation_and_secret_without_writing(world):
    world.add_project(PRJ)
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    token = _human(world, OWNER_UID)
    run = _succeeded_run(world, token)
    run_id = run["run_id"]

    cases = [
        ({"markdown": "# 交付说明"}, handoff.CODE_MANIFEST_INVALID),
        (
            _minimal_manifest(run_id, messages=[{"role": "user", "content": "hi"}]),
            handoff.CODE_MANIFEST_INVALID,
        ),
        (_minimal_manifest(run_id, summary=f"key {TOKEN_LEAK}"), handoff.CODE_SECRET_DETECTED),
    ]
    for body, code in cases:
        res = _post_handoff(world, token, run_id, body)
        assert res.status == 400, res.payload
        assert res.payload["code"] == code
    assert _count_manifests(world) == 0


def test_handoff_requires_succeeded_run(world):
    world.add_project(PRJ)
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    token = _human(world, OWNER_UID)
    created = _create_run(world, token)
    assert created.status == 201
    run_id = created.payload["run_id"]
    res = _post_handoff(world, token, run_id, _minimal_manifest(run_id))
    assert res.status == 409, res.payload
    assert res.payload["code"] == "handoff_run_not_succeeded"
    assert _count_manifests(world) == 0


# ══════════════════════════════════════════════════════════════════════════
# ③ 工程分支：校验绑定 + branch open → submitted
# ══════════════════════════════════════════════════════════════════════════


def _engineering_setup(world: World, tmp_path: Path):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    branch_res = _call(
        world,
        "POST",
        "/v1/agent-branches",
        token=token,
        body={"project_id": PRJ, "name": "b-handoff", "file_scope": ["src"]},
    )
    assert branch_res.status == 201, branch_res.payload
    branch = branch_res.payload
    run = _succeeded_run(world, token, branch_id=branch["branch_id"])
    return repo, token, branch, run


def _commit_in_worktree(branch: dict[str, Any], name: str = "src/app.py", text: str = "print('branch')\n") -> str:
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


def test_engineering_handoff_submits_and_transitions_branch(world, tmp_path):
    repo, token, branch, run = _engineering_setup(world, tmp_path)
    head = _commit_in_worktree(branch)
    # 源仓库未提交改动不得混进 patch_digest
    (repo / "src" / "app.py").write_text("print('dirty source')\n", encoding="utf-8")
    manifest = _eng_manifest(branch, run["run_id"], head)

    res = _post_handoff(world, token, run["run_id"], manifest)
    assert res.status == 201, res.payload
    payload = res.payload
    assert payload["branch_state"] == "submitted"
    assert payload["acceptance_state"] == "pending"
    assert payload["handoff"]["head_commit"] == head
    assert payload["handoff"]["base_commit"] == branch["base_commit"]
    assert payload["handoff"]["snapshot_commit"] == branch["base_snapshot_commit"]
    assert payload["handoff"]["env_fingerprint"] == branch["env_fingerprint"]
    assert payload["handoff"]["manifest"]["changed_files"] == ["src/app.py"]

    after = _branch(world, branch["branch_id"])
    assert after["state"] == "submitted"
    assert after["head_commit"] == head
    view = world.get(f"/v1/agent-runs/{run['run_id']}/handoff", token=token)
    assert view.status == 200, view.payload
    assert view.payload["handoff"]["manifest"]["summary"] == "implemented handoff"

    detail = world.get(f"/v1/agent-runs/{run['run_id']}", token=token)
    assert detail.status == 200, detail.payload
    events = [e for e in detail.payload["events"] if e["event_type"] == "handoff.submitted"]
    assert len(events) == 1

    # 同 digest 重放：不重复推进 / 不重复写事件
    replay = _post_handoff(world, token, run["run_id"], manifest)
    assert replay.status == 200, replay.payload
    assert replay.payload["created"] is False
    detail2 = world.get(f"/v1/agent-runs/{run['run_id']}", token=token)
    types = [e["event_type"] for e in detail2.payload["events"]]
    assert types.count("handoff.submitted") == 1


@pytest.mark.parametrize(
    "mutate, code",
    [
        (lambda m: {**m, "base_commit": "0" * 40}, "handoff_commit_mismatch"),
        (lambda m: {**m, "snapshot_commit": "0" * 40}, "handoff_commit_mismatch"),
        (lambda m: {**m, "head_commit": "0" * 40}, "handoff_head_commit_mismatch"),
        (lambda m: {**m, "patch_digest": "0" * 64}, "handoff_patch_digest_mismatch"),
        (lambda m: {**m, "env_fingerprint": {"digest": "nope"}}, "env_drift"),
        (lambda m: {**m, "branch_id": "ab_other"}, "handoff_manifest_invalid"),
    ],
)
def test_engineering_handoff_rejects_mismatch_fail_closed(world, tmp_path, mutate, code):
    _, token, branch, run = _engineering_setup(world, tmp_path)
    head = _commit_in_worktree(branch)
    manifest = _eng_manifest(branch, run["run_id"], head)
    broken = mutate(manifest)
    res = _post_handoff(world, token, run["run_id"], broken)
    assert res.status in (400, 409), res.payload
    assert res.payload["code"] == code
    assert _count_manifests(world) == 0
    after = _branch(world, branch["branch_id"])
    assert after["state"] == "open"


def test_engineering_handoff_rejects_stale_run(world, tmp_path):
    _, token, branch, first_run = _engineering_setup(world, tmp_path)
    head = _commit_in_worktree(branch)

    # 新 run 挂到同分支 ⇒ first_run 不再是 current_run
    second = _create_run(world, token, branch_id=branch["branch_id"])
    assert second.status == 201, second.payload
    stale = _post_handoff(
        world, token, first_run["run_id"], _eng_manifest(branch, first_run["run_id"], head)
    )
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "handoff_not_current_run"
    assert _count_manifests(world) == 0


def test_handoff_rejects_unknown_effect(world):
    world.add_project(PRJ)
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    token = _human(world, OWNER_UID)
    run = _succeeded_run(world, token)
    conn = world.writer()
    try:
        conn.execute(
            "INSERT INTO agent_effects (effect_id, run_id, effect_key, status, created_at_ms, updated_at_ms) "
            "VALUES ('aef_unknown', ?, 'k1', 'unknown', 1, 1)",
            (run["run_id"],),
        )
        conn.commit()
    finally:
        conn.close()
    res = _post_handoff(world, token, run["run_id"], _minimal_manifest(run["run_id"]))
    assert res.status == 409, res.payload
    assert res.payload["code"] == "unknown_effect"
    assert _count_manifests(world) == 0
