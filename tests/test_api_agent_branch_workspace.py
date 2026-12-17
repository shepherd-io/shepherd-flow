"""0.3.0 · S2b2 —— 分支创建（Git 快照 + worktree）+ file_scope 冲突检测。

真源：``docs/contracts/api-v1.yaml``（``POST /v1/agent-branches``、``GET /v1/agent-branches/{branchId}``）
+ 设计 ``docs/design/agent-branches.md`` §10（Workspace / file_scope）。

覆盖判据：
1. **快照不改源仓库**：临时 index + commit-tree；创建前后源 ``.git/index`` 字节一致、
   工作区仍脏；快照提交含已跟踪改动 + 未跟踪（未忽略）文件。
2. **worktree 独立**：分支起点 = snapshot_commit；``head_commit`` 初始化；
   ``state=open`` / ``acceptance_state=pending``；``git diff snapshot..head`` 为空
   （后续 patch 不夹带源未提交改动）。
3. **worktree 不可用 fail closed**：探测失败 ⇒ 409 ``git_worktree_unsupported``，
   无降级、不落半条分支。
4. **file_scope**：归一化（去重/排序）；拒绝绝对路径 / 反斜杠 / ``..`` / 空项 /
   符号链接逃逸（fail closed）；非 Git / 非工程项目拒绝。
5. **claim 冲突**：重叠 scope 后 claim ⇒ 409 ``file_scope_conflict``；不重叠并行；
   空 scope 独占；只读角色（reviewer）不占写 scope；``merged`` / ``discarded`` 释放。
6. **非工程任务**：无 branch / worktree，``acceptance_state=not_required``。
7. **owner 隔离**：他人分支 404 ``agent_branch_not_found``。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import agent_branch_workspace as ws

PRJ = "prj-branch"
OWNER_UID = "uid-branch-owner"
OTHER_UID = "uid-branch-other"


# ══════════════════════════════════════════════════════════════════════════
# 纯函数：file_scope 归一化 / 重叠 / 占用
# ══════════════════════════════════════════════════════════════════════════


def test_normalize_file_scope_sorts_dedupes_and_normalizes():
    assert ws.normalize_file_scope(None) == []
    assert ws.normalize_file_scope([]) == []
    assert ws.normalize_file_scope(
        ["src/b.py", "./src/a.py", "src//a.py", " src/b.py ", "docs/"]
    ) == ["docs", "src/a.py", "src/b.py"]


@pytest.mark.parametrize(
    "raw, code",
    [
        ("src/a.py", ws.CODE_FILE_SCOPE_INVALID),
        ([1], ws.CODE_FILE_SCOPE_INVALID),
        ([""], ws.CODE_FILE_SCOPE_INVALID),
        (["."], ws.CODE_FILE_SCOPE_INVALID),
        (["/etc/passwd"], ws.CODE_FILE_SCOPE_ABSOLUTE_PATH),
        (["C:src/a.py"], ws.CODE_FILE_SCOPE_ABSOLUTE_PATH),
        (["src\\a.py"], ws.CODE_FILE_SCOPE_ABSOLUTE_PATH),
        (["src/../etc/passwd"], ws.CODE_FILE_SCOPE_TRAVERSAL),
        ([".."], ws.CODE_FILE_SCOPE_TRAVERSAL),
    ],
)
def test_normalize_file_scope_rejects_bad_input(raw, code):
    with pytest.raises(ws.WorkspaceError) as exc:
        ws.normalize_file_scope(raw)
    assert exc.value.code == code


def test_normalize_file_scope_rejects_symlink_escape(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "link").symlink_to(outside)
    with pytest.raises(ws.WorkspaceError) as exc:
        ws.normalize_file_scope(["link/secret.txt"], repo_root=str(repo))
    assert exc.value.code == ws.CODE_FILE_SCOPE_SYMLINK_ESCAPE
    # 仓库内正常相对路径通过
    assert ws.normalize_file_scope(["link2/x"], repo_root=str(repo)) == ["link2/x"]


def test_scope_overlap_and_occupancy_rules():
    assert ws.file_scopes_overlap(["src"], ["src/a.py"]) is True
    assert ws.file_scopes_overlap(["src"], ["srcx"]) is False
    assert ws.file_scopes_overlap(["docs"], ["src"]) is False
    # 空 scope = 独占整个项目
    assert ws.file_scopes_overlap([], ["docs"]) is True
    assert ws.file_scopes_overlap(["docs"], []) is True
    assert ws.file_scopes_overlap([], []) is True
    # 终态释放
    assert ws.branch_occupies_scope({"state": "open"}) is True
    assert ws.branch_occupies_scope({"state": "merged"}) is False
    assert ws.branch_occupies_scope({"state": "discarded"}) is False
    # 只读角色不占写 scope
    assert ws.run_occupies_write_scope("reviewer") is False
    assert ws.run_occupies_write_scope("merger") is False
    assert ws.run_occupies_write_scope("executor") is True
    assert ws.run_occupies_write_scope("") is True
    assert ws.run_occupies_write_scope("some-new-role") is True


# ══════════════════════════════════════════════════════════════════════════
# 世界夹具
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


def _make_repo(root: Path) -> tuple[Path, str]:
    """建一个带一次提交的 git 仓库；返回 (repo, head_commit)。"""
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('v1')\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "readme.md").write_text("doc\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, head


def _index_digest(repo: Path) -> str:
    return hashlib.sha256((repo / ".git" / "index").read_bytes()).hexdigest()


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


def _setup_project(world: World, repo: Path | None, *, workspace_mode: str = "integrated") -> str:
    world.add_project(PRJ)
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE projects SET workspace_mode = ? WHERE id = ?", (workspace_mode, PRJ)
        )
        if repo is not None:
            conn.execute(
                "INSERT INTO project_paths (project_id, name, path, role) VALUES (?, 'repo', ?, 'primary')",
                (PRJ, str(repo)),
            )
        conn.commit()
    finally:
        conn.close()
    return PRJ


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


def _create_branch(world: World, token: str, **body: Any):
    body.setdefault("project_id", PRJ)
    return _call(world, "POST", "/v1/agent-branches", token=token, body=body)


def _create_run(world: World, token: str, **body: Any):
    body.setdefault("request_id", f"req-{os.urandom(4).hex()}")
    return _call(world, "POST", "/v1/agent-runs", token=token, body=body)


def _claim(world: World, token: str, run_id: str, **extra: Any):
    return _call(
        world,
        "POST",
        f"/v1/agent-runs/{run_id}/claim",
        token=token,
        body={"worker_id": "worker-1", **extra},
    )


def _branch_rows(world: World) -> int:
    conn = world.writer()
    try:
        return int(conn.execute("SELECT COUNT(*) FROM agent_branches").fetchone()[0])
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════
# ① 创建分支：快照 / worktree / 源仓库零改动
# ══════════════════════════════════════════════════════════════════════════


def test_create_branch_snapshot_and_worktree_without_touching_source(world, tmp_path):
    repo, head = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)

    # 源仓库有未提交改动（tracked 修改 + untracked 新文件）
    (repo / "src" / "app.py").write_text("print('dirty')\n", encoding="utf-8")
    (repo / "src" / "new.py").write_text("NEW = 1\n", encoding="utf-8")
    index_before = _index_digest(repo)
    status_before = _git(repo, "status", "--porcelain").stdout
    head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()

    res = _create_branch(
        world,
        token,
        name="feature-a",
        file_scope=["src/new.py", "src/app.py", "./src/app.py"],
    )
    assert res.status == 201, res.payload
    branch = res.payload
    assert branch["state"] == "open"
    assert branch["acceptance_state"] == "pending"
    assert branch["file_scope"] == ["src/app.py", "src/new.py"]
    assert branch["base_commit"] == head
    snapshot = branch["base_snapshot_commit"]
    assert snapshot and snapshot != head
    assert branch["head_commit"] == snapshot
    assert branch["created_by_uid"] == OWNER_UID

    # 源仓库：index 字节不变、HEAD 不动、工作区仍脏
    assert _index_digest(repo) == index_before
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert _git(repo, "status", "--porcelain").stdout == status_before

    # 快照提交：父 = base；含已跟踪改动 + 未跟踪（未忽略）文件
    parent = _git(repo, "rev-parse", f"{snapshot}^").stdout.strip()
    assert parent == head
    changed = set(_git(repo, "show", "--name-only", "--format=", snapshot).stdout.split())
    assert {"src/app.py", "src/new.py"} <= changed
    assert _git(repo, "show", f"{snapshot}:src/app.py").stdout.strip() == "print('dirty')"

    # worktree 独立、分支起点 = snapshot、后续 patch 基准正确
    ref = Path(branch["workspace_ref"])
    assert ref.is_dir()
    assert _git(ref, "rev-parse", "HEAD").stdout.strip() == snapshot
    assert _git(ref, "branch", "--show-current").stdout.strip() == f"agent-branch/{branch['branch_id']}"
    assert _git(repo, "diff", snapshot, branch["head_commit"]).stdout == ""
    assert (ref / "src" / "app.py").read_text(encoding="utf-8") == "print('dirty')\n"
    assert (ref / "src" / "new.py").read_text(encoding="utf-8") == "NEW = 1\n"
    # 之后在 worktree 里提交，diff snapshot..head 只含分支改动（不夹带源改动）
    (ref / "src" / "app.py").write_text("print('branch')\n", encoding="utf-8")
    _git(ref, "add", "-A")
    _git(ref, "commit", "-q", "-m", "branch change")
    new_head = _git(ref, "rev-parse", "HEAD").stdout.strip()
    diff_files = _git(repo, "diff", "--name-only", snapshot, new_head).stdout.split()
    assert diff_files == ["src/app.py"]


def test_create_branch_requires_worktree_support_fail_closed(world, tmp_path, monkeypatch):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    monkeypatch.setattr(ws, "probe_worktree", lambda repo_root: False)
    res = _create_branch(world, token, file_scope=["src"])
    assert res.status == 409, res.payload
    assert res.payload["code"] == "git_worktree_unsupported"
    assert _branch_rows(world) == 0
    assert not (tmp_path / "workspace" / "agent-branches").exists()


def test_create_branch_rejects_non_git_non_engineering_and_bad_base(world, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    _setup_project(world, plain)
    token = _human(world, OWNER_UID)

    res = _create_branch(world, token, file_scope=["src"])
    assert res.status == 400, res.payload
    assert res.payload["code"] == "agent_branch_not_git_repository"
    assert _branch_rows(world) == 0

    repo, _ = _make_repo(tmp_path)
    world.add_project("prj-none")
    world.add_member(OWNER_UID, "owner", project_id="prj-none")
    conn = world.writer()
    try:
        conn.execute("UPDATE projects SET workspace_mode = 'none' WHERE id = 'prj-none'")
        conn.commit()
    finally:
        conn.close()
    res = _create_branch(world, token, project_id="prj-none")
    assert res.status == 400, res.payload
    assert res.payload["code"] == "workspace_mode_not_engineering"

    # 换回真 Git 仓库工程路径，再验 base_commit 无效
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE project_paths SET path = ? WHERE project_id = ?", (str(repo), PRJ)
        )
        conn.commit()
    finally:
        conn.close()
    res = _create_branch(world, token, base_commit="deadbeef")
    assert res.status == 400, res.payload
    assert res.payload["code"] == "agent_branch_base_commit_invalid"
    assert _branch_rows(world) == 0


def test_create_branch_rejects_bad_file_scope_via_api(world, tmp_path):
    repo, _ = _make_repo(tmp_path)
    (repo / "escape").symlink_to(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)

    cases = [
        (["/etc/passwd"], 400, "file_scope_absolute_path"),
        (["../outside"], 400, "file_scope_path_traversal"),
        (["escape/x"], 400, "file_scope_symlink_escape"),
        ([""], 400, "file_scope_invalid"),
        ("src", 400, "invalid_argument"),
    ]
    for scope, status, code in cases:
        res = _create_branch(world, token, file_scope=scope)
        assert res.status == status, (scope, res.payload)
        assert res.payload["code"] == code, (scope, res.payload)
    assert _branch_rows(world) == 0


# ══════════════════════════════════════════════════════════════════════════
# ② 读侧 owner 隔离 + run 挂分支
# ══════════════════════════════════════════════════════════════════════════


def test_branch_detail_owner_isolation_and_run_link(world, tmp_path):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    other = _human(world, OTHER_UID)

    created = _create_branch(world, token, name="b1", file_scope=["src"])
    assert created.status == 201, created.payload
    branch = created.payload

    own = _call(world, "GET", f"/v1/agent-branches/{branch['branch_id']}", token=token)
    assert own.status == 200, own.payload
    assert own.payload["branch"]["branch_id"] == branch["branch_id"]

    # 他人不可见 ≡ 404（不泄露存在性）
    hidden = _call(world, "GET", f"/v1/agent-branches/{branch['branch_id']}", token=other)
    assert hidden.status == 404
    assert hidden.payload["code"] == "agent_branch_not_found"

    # run 挂分支：继承项目、current_run_id 指向该 run、写 branch.linked 事件
    run_res = _create_run(world, token, branch_id=branch["branch_id"])
    assert run_res.status == 201, run_res.payload
    run = run_res.payload
    assert run["branch_id"] == branch["branch_id"]
    assert run["project_id"] == PRJ
    after = _call(world, "GET", f"/v1/agent-branches/{branch['branch_id']}", token=token)
    assert after.status == 200
    assert after.payload["branch"]["current_run_id"] == run["run_id"]
    audit = _call(
        world, "GET", f"/v1/agent-branches/{branch['branch_id']}/audit", token=token
    )
    assert audit.status == 200, audit.payload
    events = [e["event_type"] for e in audit.payload["runs"][0].get("events", [])]
    assert "branch.linked" in events

    # 不可见分支 / 不存在的分支 ⇒ 404；项目不一致 ⇒ 400
    other_run = _create_run(world, other, branch_id=branch["branch_id"])
    assert other_run.status == 404
    assert other_run.payload["code"] == "agent_run_not_found" or (
        other_run.payload["code"] == "agent_branch_not_found"
    )
    mismatch = _create_run(
        world, token, branch_id=branch["branch_id"], project_id="prj-other"
    )
    assert mismatch.status == 400


def test_branch_created_by_run_emits_event_and_idempotent_replay(world, tmp_path):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    run_res = _create_run(world, token, project_id=PRJ)
    assert run_res.status == 201, run_res.payload
    run_id = run_res.payload["run_id"]

    headers = {"Idempotency-Key": "idem-branch-1"}
    body = {
        "project_id": PRJ,
        "name": "from-run",
        "file_scope": ["src/app.py"],
        "created_by_run_id": run_id,
    }
    first = _call(world, "POST", "/v1/agent-branches", token=token, body=body, headers=headers)
    assert first.status == 201, first.payload
    replay = _call(world, "POST", "/v1/agent-branches", token=token, body=body, headers=headers)
    assert replay.status == 200, replay.payload
    assert replay.payload["branch_id"] == first.payload["branch_id"]
    assert _branch_rows(world) == 1

    detail = _call(world, "GET", f"/v1/agent-runs/{run_id}", token=token)
    assert detail.status == 200, detail.payload
    events = {e["event_type"] for e in detail.payload.get("events", [])}
    assert "branch.created" in events


def test_non_engineering_run_has_no_branch_and_not_required(world):
    world.add_project("prj-plain")
    world.add_member(OWNER_UID, "owner", project_id="prj-plain")
    token = _human(world, OWNER_UID)
    res = _create_run(world, token, project_id="prj-plain")
    assert res.status == 201, res.payload
    run = res.payload
    assert run.get("branch_id") is None
    assert run["acceptance_state"] == "not_required"


# ══════════════════════════════════════════════════════════════════════════
# ③ claim 时 file_scope 冲突
# ══════════════════════════════════════════════════════════════════════════


def _branch_with_run(world: World, token: str, scope, *, role: str = "executor"):
    created = _create_branch(world, token, file_scope=scope)
    assert created.status == 201, created.payload
    branch = created.payload
    run_res = _create_run(world, token, branch_id=branch["branch_id"], role=role)
    assert run_res.status == 201, run_res.payload
    return branch, run_res.payload


def _set_branch_state(world: World, branch_id: str, state: str) -> None:
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE agent_branches SET state = ?, version = version + 1 WHERE branch_id = ?",
            (state, branch_id),
        )
        conn.commit()
    finally:
        conn.close()


def test_claim_conflicts_on_overlapping_scope_and_allows_disjoint(world, tmp_path):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)

    b_a, run_a = _branch_with_run(world, token, ["src/app.py"])
    ok = _claim(world, token, run_a["run_id"])
    assert ok.status == 200, ok.payload

    _, run_b = _branch_with_run(world, token, ["src/app.py"])  # 与活动分支 A 重叠
    conflict = _claim(world, token, run_b["run_id"])
    assert conflict.status == 409, conflict.payload
    assert conflict.payload["code"] == "file_scope_conflict"
    details = conflict.payload.get("details") or {}
    assert b_a["branch_id"] in (details.get("conflicting_branch_ids") or [])

    _, run_c = _branch_with_run(world, token, ["docs"])  # 不重叠
    disjoint = _claim(world, token, run_c["run_id"])
    assert disjoint.status == 200, disjoint.payload


def test_claim_empty_scope_exclusive_conflicts_with_any_active_branch(world, tmp_path):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)

    _, run_any = _branch_with_run(world, token, ["docs"])
    assert _claim(world, token, run_any["run_id"]).status == 200

    _, run_excl = _branch_with_run(world, token, [])  # 空 scope 独占整个项目
    res = _claim(world, token, run_excl["run_id"])
    assert res.status == 409, res.payload
    assert res.payload["code"] == "file_scope_conflict"


def test_readonly_role_does_not_claim_write_scope(world, tmp_path):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)

    _, run_exec = _branch_with_run(world, token, ["src/app.py"])
    assert _claim(world, token, run_exec["run_id"]).status == 200

    _, run_rev = _branch_with_run(world, token, ["src/app.py"], role="reviewer")
    res = _claim(world, token, run_rev["run_id"])
    assert res.status == 200, res.payload


def test_terminal_branch_releases_scope(world, tmp_path):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)

    b_a, run_a = _branch_with_run(world, token, ["src/app.py"])
    assert _claim(world, token, run_a["run_id"]).status == 200

    _, run_b = _branch_with_run(world, token, ["src/app.py"])
    assert _claim(world, token, run_b["run_id"]).status == 409

    # merged 之后不再占用写 scope
    _set_branch_state(world, b_a["branch_id"], "merged")
    assert _claim(world, token, run_b["run_id"]).status == 200
