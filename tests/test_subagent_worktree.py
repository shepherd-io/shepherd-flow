"""#231-c · executor route + ``worktree_isolation`` 开关（定向测试）。

钉住的核心不变量（docs/design/agent-branches.md §21）：

1. **默认 false**：``worktree_isolation`` 默认关闭 ⇒ 不建分支 / worktree，executor 子 run
   在共享工作区（项目工程路径）执行，``branch_id`` 为空；不因缺分支而拒绝。
2. **true**：复用 ``create_branch()`` 建分支 + worktree，spawn 返回 ``branch_id``，
   run 绑定 ``branch_id``，worker 在 ``branch.workspace_ref`` 里执行；**不自动合并**。
3. **成功后的处置**：无新 commit 且工作树干净 ⇒ 回收 worktree（分支 ``discarded``）；
   有改动 ⇒ 保留分支并返回 ``branch_id``（``run.branch_outcome`` 记 ``kept``）。
4. **fail closed**：缺项目 ⇒ ``subagent_worktree_project_required``；建 worktree 失败 ⇒
   ``worktree_create_failed``（不静默降级到共享工作区）；跑的时候 worktree 不见了 ⇒
   ``subagent_branch_workspace_missing``；分支建好但 run 没建成 ⇒ 孤儿 worktree 被清理。
5. **只读 route 不受影响**：``reviewer`` / ``researcher`` 带 ``worktree_isolation=true``
   也不建分支。
6. **审批默认拒绝**：子智能体执行作用域里交互式审批直接拒（可恢复失败），不等人点头；
   作用域里的工作区锚点 = worktree；退出作用域后全部还原。
7. **工作区围栏**：绑了 worktree 的 run，写类工具写到 worktree 外 ⇒ 被拒；
   ``dangerous`` 命令 ⇒ 被拒（都不阻塞 run）。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_branch_workspace as ws
from shepherd.flow import agent_run_lifecycle as lifecycle
from shepherd.flow import db as flow_db
from shepherd.gateway import subagent_worker as sw
from shepherd.gateway.subagent_worker import (
    CODE_BRANCH_WORKSPACE_MISSING,
    RunnerResult,
    RunHooks,
    SubagentJob,
    SubagentWorker,
    build_route_registry,
)
from shepherd.tools import subagent
from shepherd.tools.subagent import handler as subagent_handler

PROFILE = "test-profile"
PRJ = "prj-wt"
UID = "u1"
EXEC_PERMS = ("exec", "read", "write")


# ── 夹具 ──────────────────────────────────────────────────────────────────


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
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """独立 flow.db + 独立工作区 + 一个真 git 仓库（注册成工程项目）。"""
    path = tmp_path / "flow.db"
    flow_db.ensure_schema(str(path))
    monkeypatch.setattr(flow_db, "DB_PATH", str(path), raising=False)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(path), raising=False)
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(workspace_dir))
    repo = _make_repo(tmp_path)
    conn = sqlite3.connect(str(path))
    conn.execute(
        "INSERT OR IGNORE INTO projects (id, name, description, created_by, project_key)"
        " VALUES (?, 'wt', '', 'test', 'WT')",
        (PRJ,),
    )
    conn.execute(
        "INSERT INTO project_paths (project_id, name, path, role) VALUES (?, 'repo', ?, 'primary')",
        (PRJ, str(repo)),
    )
    conn.commit()
    conn.close()
    subagent.reset_run_context()
    try:
        yield {"flow": str(path), "repo": str(repo), "workspace": str(workspace_dir)}
    finally:
        subagent.reset_run_context()


# ── 小工具 ────────────────────────────────────────────────────────────────


def _conn(flow: str) -> sqlite3.Connection:
    conn = sqlite3.connect(flow)
    conn.row_factory = sqlite3.Row
    return conn


def _parent_run(flow: str, *, project_id: str | None = PRJ, now_ms: int = 1000) -> dict:
    conn = sqlite3.connect(flow)
    conn.row_factory = sqlite3.Row
    conn.execute("BEGIN IMMEDIATE")
    created = lifecycle.create_run(
        conn,
        viewer_uid=UID,
        owner_profile=PROFILE,
        project_id=project_id,
        now_ms=now_ms,
    )
    run = created["run"]
    run = lifecycle.claim_run(
        conn, viewer_uid=UID, run_id=run["run_id"], worker_id="w-parent", now_ms=now_ms + 100
    )["run"]
    conn.commit()
    conn.close()
    return run


def _spawn(parent: dict, **kwargs: Any) -> dict:
    params: dict[str, Any] = {
        "action": "spawn",
        "route": "executor",
        "prompt": "edit src/app.py",
    }
    params.update(kwargs)
    subagent.set_run_context(
        run_id=parent["run_id"], owner_uid=UID, owner_profile=PROFILE
    )
    return json.loads(asyncio.run(subagent_handler(**params)))


def _branches(flow: str) -> list[dict]:
    conn = _conn(flow)
    try:
        rows = conn.execute("SELECT * FROM agent_branches").fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _runs(flow: str) -> list[dict]:
    conn = _conn(flow)
    try:
        rows = conn.execute("SELECT * FROM agent_runs").fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _events(flow: str, run_id: str, event_type: str) -> list[dict]:
    conn = _conn(flow)
    try:
        rows = conn.execute(
            "SELECT * FROM agent_events WHERE run_id = ? AND event_type = ? ORDER BY seq",
            (run_id, event_type),
        ).fetchall()
    finally:
        conn.close()
    return [{**dict(r), "payload": json.loads(r["payload_json"] or "{}")} for r in rows]


def _runner(write_file: str = "", *, record: dict[str, Any] | None = None):
    """假 runner：可选在 worktree 里写一个文件（模拟子智能体改动）；可记录作用域事实。"""
    seen: list[SubagentJob] = []

    async def runner(job: SubagentJob, hooks: RunHooks) -> RunnerResult:
        seen.append(job)
        if record is not None:
            from shepherd.flow.project_context import project_scope_suspended
            from shepherd.paths import get_run_workspace_override, get_workspace_path
            from shepherd.security.self_guard import approval_requests_suppressed

            record["anchor"] = get_workspace_path()
            record["override"] = get_run_workspace_override()
            record["project_suspended"] = project_scope_suspended()
            record["approval_suppressed"] = approval_requests_suppressed()
        if write_file:
            target = Path(job.workspace_root or "") / write_file
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("changed by subagent\n", encoding="utf-8")
        return RunnerResult(text="done: updated src/app.py", exit_reason="completed")

    return runner, seen


# ── 1. 默认 false：共享工作区，不建分支 ────────────────────────────────────


def test_default_false_runs_in_shared_workspace_without_branch(world: dict[str, str]):
    parent = _parent_run(world["flow"])
    out = _spawn(parent)
    assert out["status"] == "queued"
    assert "branch_id" not in out
    assert _branches(world["flow"]) == []

    run = next(r for r in _runs(world["flow"]) if r["run_id"] == out["run_id"])
    assert run["branch_id"] is None

    record: dict[str, Any] = {}
    runner, seen = _runner(record=record)
    worker = SubagentWorker(PROFILE, worker_id="w-test", runner=runner)
    results = asyncio.run(worker.run_once())
    assert results[0]["outcome"] == "succeeded"
    assert "branch_id" not in results[0]
    job = seen[0]
    assert job.branch_id == ""
    # 共享工作区锚点 = 项目工程路径（父 agent 在该项目的真实工作目录）
    assert job.workspace_root == world["repo"]
    assert record["anchor"] == world["repo"]
    # 没有分支 ⇒ 也没有分支处置事件
    assert _events(world["flow"], out["run_id"], lifecycle.EVENT_RUN_BRANCH_OUTCOME) == []


# ── 2. true：建分支 + worktree，在 worktree 里执行，不自动合并 ─────────────


def test_worktree_isolation_true_creates_branch_and_keeps_changes(world: dict[str, str]):
    parent = _parent_run(world["flow"])
    out = _spawn(parent, worktree_isolation=True, file_scope=["src/app.py"])
    assert out["status"] == "queued"
    branch_id = out["branch_id"]
    branches = _branches(world["flow"])
    assert [b["branch_id"] for b in branches] == [branch_id]
    branch = branches[0]
    assert branch["state"] == "open"
    worktree = Path(branch["workspace_ref"])
    assert worktree.is_dir()
    assert json.loads(branch["file_scope_json"]) == ["src/app.py"]

    run_row = next(r for r in _runs(world["flow"]) if r["run_id"] == out["run_id"])
    assert run_row["branch_id"] == branch_id

    repo_before = _git(world["repo"], "rev-parse", "HEAD").stdout.strip()

    record: dict[str, Any] = {}
    runner, seen = _runner("src/app.py", record=record)  # 子 run 在 worktree 里改文件
    worker = SubagentWorker(PROFILE, worker_id="w-test", runner=runner)
    results = asyncio.run(worker.run_once())

    assert results[0]["outcome"] == "succeeded"
    assert results[0]["branch_id"] == branch_id
    # 有改动 ⇒ 保留分支（不自动合并、不回收）
    assert results[0]["branch_outcome"] == "kept"
    job = seen[0]
    assert job.branch_id == branch_id
    assert job.workspace_root == str(worktree)
    # 执行作用域：锚点在 worktree，退出后还原
    assert Path(record["anchor"]) == worktree
    assert record["override"] == str(worktree)
    from shepherd.flow.project_context import project_scope_suspended
    from shepherd.paths import get_run_workspace_override

    assert get_run_workspace_override() == ""
    assert project_scope_suspended() is False

    # 改动只在 worktree 里；主仓库工作树干净、HEAD 没动（不自动合并）
    assert (worktree / "src" / "app.py").read_text(encoding="utf-8") == "changed by subagent\n"
    assert (Path(world["repo"]) / "src" / "app.py").read_text(encoding="utf-8") == "print('v1')\n"
    assert _git(world["repo"], "status", "--porcelain").stdout.strip() == ""
    assert _git(world["repo"], "rev-parse", "HEAD").stdout.strip() == repo_before
    # 分支仍在（open），worktree 也还在
    branch_after = _branches(world["flow"])[0]
    assert branch_after["state"] == "open"
    assert worktree.is_dir()

    outcome = _events(world["flow"], out["run_id"], lifecycle.EVENT_RUN_BRANCH_OUTCOME)
    assert len(outcome) == 1
    assert outcome[0]["payload"]["outcome"] == "kept"
    assert outcome[0]["payload"]["dirty"] is True
    assert outcome[0]["payload"]["branch_id"] == branch_id

    # 父工具侧：result 把 branch_id 带回给父 agent
    subagent.set_run_context(run_id=parent["run_id"], owner_uid=UID, owner_profile=PROFILE)
    payload = json.loads(
        asyncio.run(subagent_handler(action="result", run_id=out["run_id"]))
    )
    assert payload["status"] == "succeeded"
    assert payload["branch_id"] == branch_id
    assert payload["summary"].startswith("done")


# ── 3. 干净且无新 commit ⇒ 回收 ────────────────────────────────────────────


def test_clean_worktree_is_reclaimed_after_success(world: dict[str, str]):
    parent = _parent_run(world["flow"])
    out = _spawn(parent, worktree_isolation=True)
    assert out["branch_id"]
    worktree = Path(_branches(world["flow"])[0]["workspace_ref"])
    assert worktree.is_dir()

    runner, _seen = _runner()  # 不改任何文件
    worker = SubagentWorker(PROFILE, worker_id="w-test", runner=runner)
    results = asyncio.run(worker.run_once())

    assert results[0]["outcome"] == "succeeded"
    assert results[0]["branch_outcome"] == "reclaimed"
    assert not worktree.exists()
    branch_after = _branches(world["flow"])[0]
    assert branch_after["state"] == "discarded"
    outcome = _events(world["flow"], out["run_id"], lifecycle.EVENT_RUN_BRANCH_OUTCOME)
    assert outcome[-1]["payload"]["outcome"] == "reclaimed"
    assert outcome[-1]["payload"]["dirty"] is False


# ── 4. fail closed：缺项目 / 建 worktree 失败 ──────────────────────────────


def test_worktree_isolation_requires_project(world: dict[str, str]):
    parent = _parent_run(world["flow"], project_id=None)
    before = len(_runs(world["flow"]))
    out = _spawn(parent, worktree_isolation=True)
    assert out["error"] == lifecycle.CODE_SUBAGENT_WORKTREE_PROJECT_REQUIRED
    assert len(_runs(world["flow"])) == before
    assert _branches(world["flow"]) == []


def test_worktree_create_failed_fails_closed(world: dict[str, str]):
    # 项目路径不是 git 仓库 ⇒ create_branch fail closed
    plain = Path(world["workspace"]) / "not-a-repo"
    plain.mkdir()
    conn = _conn(world["flow"])
    conn.execute(
        "UPDATE project_paths SET path = ? WHERE project_id = ?", (str(plain), PRJ)
    )
    conn.commit()
    conn.close()

    parent = _parent_run(world["flow"], now_ms=2000)
    before = len(_runs(world["flow"]))
    out = _spawn(parent, worktree_isolation=True)
    assert out["error"] == "worktree_create_failed"
    assert out.get("reason") == ws.CODE_NOT_GIT_REPOSITORY
    # 不留 queued run，不建分支，也不静默降级到共享工作区
    assert len(_runs(world["flow"])) == before
    assert _branches(world["flow"]) == []


def test_branch_created_but_run_creation_failed_cleans_up_worktree(
    world: dict[str, str], monkeypatch: pytest.MonkeyPatch
):
    parent = _parent_run(world["flow"])
    observed: dict[str, Any] = {}
    real_create_run = lifecycle.create_run

    def failing_create_run(conn, *args: Any, **kwargs: Any):
        # 分支已经建好（DB 行 + 磁盘 worktree 都在）⇒ 这时让 run 创建失败
        branch_rows = conn.execute("SELECT * FROM agent_branches").fetchall()
        observed["branches"] = [dict(r) for r in branch_rows]
        if observed["branches"]:
            observed["worktree"] = observed["branches"][0]["workspace_ref"]
            raise RuntimeError("boom: run creation failed")
        return real_create_run(conn, *args, **kwargs)

    monkeypatch.setattr(lifecycle, "create_run", failing_create_run)

    subagent.set_run_context(run_id=parent["run_id"], owner_uid=UID, owner_profile=PROFILE)
    out = json.loads(
        asyncio.run(
            subagent_handler(
                action="spawn",
                route="executor",
                prompt="edit src/app.py",
                worktree_isolation=True,
            )
        )
    )
    assert "error" in out
    # 分支确实建过（否则这个用例没意义），但孤儿 worktree 已被清理
    assert observed.get("branches")
    worktree = Path(observed["worktree"])
    assert not worktree.exists(), "孤儿 worktree 必须被清理"
    # 事务回滚 ⇒ 没有残留分支行 / 子 run 行（父 run 还在，不在断言范围）
    assert _branches(world["flow"]) == []
    assert [r for r in _runs(world["flow"]) if r["kind"] == lifecycle.SUBAGENT_KIND] == []


# ── 5. 跑的时候 worktree 不见了 ⇒ fail closed ─────────────────────────────


def test_missing_branch_workspace_fails_closed(world: dict[str, str]):
    parent = _parent_run(world["flow"])
    out = _spawn(parent, worktree_isolation=True)
    branch = _branches(world["flow"])[0]

    runner, seen = _runner()
    worker = SubagentWorker(PROFILE, worker_id="w-test", runner=runner)
    job = worker.claim(out["run_id"])
    assert job is not None and job.branch_id == branch["branch_id"]
    # claim 之后 worktree 没了（挂载丢了 / 被别人清掉）⇒ execute 必须 fail closed
    shutil.rmtree(branch["workspace_ref"])

    results = asyncio.run(worker.execute(job))

    assert results["outcome"] == "failed"
    assert results["error_code"] == CODE_BRANCH_WORKSPACE_MISSING
    assert seen == []  # 执行体一次都没跑
    run_row = next(r for r in _runs(world["flow"]) if r["run_id"] == out["run_id"])
    assert run_row["status"] == "failed"
    assert run_row["error_code"] == CODE_BRANCH_WORKSPACE_MISSING
    assert _events(world["flow"], out["run_id"], lifecycle.EVENT_RUN_RESULT) == []


# ── 6. 只读 route 不受该开关影响 ──────────────────────────────────────────


def test_read_only_route_ignores_worktree_isolation(world: dict[str, str]):
    parent = _parent_run(world["flow"])
    out = _spawn(
        parent, route="reviewer", prompt="review src/app.py", worktree_isolation=True
    )
    assert out["status"] == "queued"
    assert "branch_id" not in out
    assert _branches(world["flow"]) == []
    run_row = next(r for r in _runs(world["flow"]) if r["run_id"] == out["run_id"])
    assert run_row["branch_id"] is None


# ── 7. 审批默认拒绝（可恢复失败，不阻塞）─────────────────────────────────


def test_approval_requires_human_is_denied_fast_in_subagent_scope(world: dict[str, str]):
    parent = _parent_run(world["flow"])
    out = _spawn(parent, worktree_isolation=True)
    verdicts: list[bool] = []
    suppressed_flags: list[bool] = []

    async def runner(job: SubagentJob, hooks: RunHooks) -> RunnerResult:
        from shepherd.security.self_guard import (
            approval_requests_suppressed,
            request_code_modify_approval,
        )

        suppressed_flags.append(approval_requests_suppressed())
        done = await asyncio.wait_for(
            request_code_modify_approval("write_file", "/etc/passwd", None),  # type: ignore[arg-type]
            timeout=2.0,
        )
        verdicts.append(done)
        return RunnerResult(text="approval denied; skipped that step", exit_reason="completed")

    worker = SubagentWorker(PROFILE, worker_id="w-test", runner=runner)
    results = asyncio.run(worker.run_once())

    assert results[0]["outcome"] == "succeeded"  # 拒绝 = 可恢复失败，run 没被卡住
    assert suppressed_flags == [True]
    assert verdicts == [False]
    from shepherd.security.self_guard import approval_requests_suppressed

    assert approval_requests_suppressed() is False  # 作用域退出后还原

    # run 正常收尾（不是永久 running / waiting）
    run_row = next(r for r in _runs(world["flow"]) if r["run_id"] == out["run_id"])
    assert run_row["status"] == "succeeded"


# ── 8. 工作区围栏：写到 worktree 外 / 危险命令 ⇒ 被拒 ───────────────────────


def test_fenced_registry_blocks_outside_paths_and_dangerous_commands(world: dict[str, str]):
    parent = _parent_run(world["flow"])
    out = _spawn(parent, worktree_isolation=True)
    worktree = _branches(world["flow"])[0]["workspace_ref"]

    registry = build_route_registry("executor", EXEC_PERMS, workspace_root=worktree)
    assert [s["name"] for s in registry.get_schemas()] == [
        "read_file",
        "search_files",
        "web_search",
        "write_file",
        "patch",
        "terminal",
        "process",
    ]

    async def _run(name: str, params: dict[str, Any]) -> str:
        return await registry.execute(name, params)

    # 写到父仓库（worktree 外）⇒ 拒绝
    blocked_write = asyncio.run(
        _run(
            "write_file",
            {
                "path": os.path.join(world["repo"], "src", "app.py"),
                "content": "hacked\n",
            },
        )
    )
    assert "[blocked]" in blocked_write
    assert (Path(world["repo"]) / "src" / "app.py").read_text(encoding="utf-8") == "print('v1')\n"

    # patch 到 worktree 外 ⇒ 拒绝
    blocked_patch = asyncio.run(
        _run(
            "patch",
            {
                "path": os.path.join(world["repo"], "src", "app.py"),
                "old_string": "v1",
                "new_string": "v2",
            },
        )
    )
    assert "[blocked]" in blocked_patch

    # terminal 的 workdir 在 worktree 外 ⇒ 拒绝
    blocked_cwd = asyncio.run(
        _run("terminal", {"command": "ls", "workdir": world["repo"]})
    )
    assert "[blocked]" in blocked_cwd

    # 危险命令（rm -rf）⇒ 审批默认拒绝的执行面
    dangerous = asyncio.run(
        _run("terminal", {"command": "rm -rf /tmp/whatever", "workdir": worktree})
    )
    assert "[blocked]" in dangerous
    assert "approval" in dangerous

    # 拒绝是可恢复的：run 仍然成功收尾
    runner, _seen = _runner()
    worker = SubagentWorker(PROFILE, worker_id="w-test", runner=runner)
    results = asyncio.run(worker.run_once())
    assert results[0]["outcome"] == "succeeded"
    run_row = next(r for r in _runs(world["flow"]) if r["run_id"] == out["run_id"])
    assert run_row["status"] == "succeeded"


def test_fenced_registry_allows_writes_inside_worktree(world: dict[str, str]):
    parent = _parent_run(world["flow"])
    _spawn(parent, worktree_isolation=True)
    worktree = _branches(world["flow"])[0]["workspace_ref"]
    registry = build_route_registry("executor", EXEC_PERMS, workspace_root=worktree)

    from shepherd.paths import reset_run_workspace_override, set_run_workspace_override

    token = set_run_workspace_override(worktree)
    try:
        rel = asyncio.run(
            registry.execute(
                "write_file", {"path": "notes/inside.txt", "content": "inside worktree\n"}
            )
        )
    finally:
        reset_run_workspace_override(token)
    assert "[blocked]" not in rel
    written = Path(worktree) / "notes" / "inside.txt"
    assert written.is_file()
    assert written.read_text(encoding="utf-8") == "inside worktree\n"


# ── 9. 执行体异常 ⇒ 不回收 worktree（保守保留）─────────────────────────────


def test_failed_run_keeps_worktree(world: dict[str, str]):
    parent = _parent_run(world["flow"])
    out = _spawn(parent, worktree_isolation=True)
    worktree = Path(_branches(world["flow"])[0]["workspace_ref"])

    async def runner(job: SubagentJob, hooks: RunHooks) -> RunnerResult:
        raise RuntimeError("model blew up")

    worker = SubagentWorker(PROFILE, worker_id="w-test", runner=runner)
    results = asyncio.run(worker.run_once())

    assert results[0]["outcome"] == "failed"
    assert worktree.is_dir()
    assert _branches(world["flow"])[0]["state"] == "open"
    assert _events(world["flow"], out["run_id"], lifecycle.EVENT_RUN_BRANCH_OUTCOME) == []
