"""子智能体分支创建生命周期（0.3.0 · S2b2）。

Design: docs/design/agent-branches.md §10（Workspace / file_scope）
Contract: docs/contracts/api-v1.yaml（``POST /v1/agent-branches``）

职责边界（S2b2）：

- 只做**分支创建**：解析项目工程仓库 → 探测 ``git worktree`` 能力（不支持 fail
  closed：``git_worktree_unsupported``，无降级路径）→ 归一化 ``file_scope`` →
  解析 ``base_commit`` → 临时 index 生成 ``snapshot_commit``（不改源 index /
  工作区）→ 冻结 base 字段 → 建独立 worktree → 落 ``agent_branches`` 行
  （``state=open``、``head_commit=snapshot_commit``、``acceptance_state=pending``）
  → 挂着的 run 写 ``agent_events`` ``branch.created``。
- **不开事务、不 commit**：调用方 ``flow/commands.py`` 持 ``BEGIN IMMEDIATE``；
  本模块内用 SAVEPOINT 保证「DB 写失败则回滚该分支行并清理 worktree」。
- 不做：handoff、rebase 合并、discard 终态（S2e）、分支状态机迁移（后续卡）。
  S2b3 已接上：分支创建时解析 **env_recipe**（服务端声明，未知 ref / 非法结构
  fail closed）→ 冻结 env 指纹 → ``env_state`` 初始为 ``pending``（有 recipe）或
  ``baseline``（无 recipe）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any, NoReturn

from shepherd.flow import agent_branch_env as branch_env
from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_branch_workspace as workspace

#: 稳定错误码（与 ``flow/commands.py`` / ``api/errors.py`` 同一字面量）。
CODE_AGENT_BRANCH_NOT_FOUND = "agent_branch_not_found"
CODE_AGENT_RUN_NOT_FOUND = "agent_run_not_found"
CODE_INVALID_ARGUMENT = "invalid_argument"
CODE_ENV_RECIPE_NOT_FOUND = branch_env.CODE_ENV_RECIPE_NOT_FOUND
CODE_ENV_RECIPE_INVALID = branch_env.CODE_ENV_RECIPE_INVALID
CODE_ENV_FINGERPRINT_FAILED = branch_env.CODE_ENV_FINGERPRINT_FAILED
CODE_FILE_SCOPE_CONFLICT = workspace.CODE_FILE_SCOPE_CONFLICT
CODE_GIT_WORKTREE_UNSUPPORTED = workspace.CODE_GIT_WORKTREE_UNSUPPORTED
CODE_WORKSPACE_MODE_NOT_ENGINEERING = workspace.CODE_WORKSPACE_MODE_NOT_ENGINEERING
CODE_NOT_GIT_REPOSITORY = workspace.CODE_NOT_GIT_REPOSITORY
CODE_BASE_COMMIT_INVALID = workspace.CODE_BASE_COMMIT_INVALID
CODE_SNAPSHOT_FAILED = workspace.CODE_SNAPSHOT_FAILED
CODE_WORKSPACE_FAILED = workspace.CODE_WORKSPACE_FAILED
CODE_FILE_SCOPE_INVALID = workspace.CODE_FILE_SCOPE_INVALID
CODE_FILE_SCOPE_ABSOLUTE_PATH = workspace.CODE_FILE_SCOPE_ABSOLUTE_PATH
CODE_FILE_SCOPE_TRAVERSAL = workspace.CODE_FILE_SCOPE_TRAVERSAL
CODE_FILE_SCOPE_SYMLINK_ESCAPE = workspace.CODE_FILE_SCOPE_SYMLINK_ESCAPE

#: 工程分支创建时冻结的初始状态（验收尚未开始）。
BRANCH_INITIAL_ACCEPTANCE_STATE = "pending"
#: 分支创建事件类型（写进 ``agent_events``，挂在 ``created_by_run_id`` 上）。
EVENT_BRANCH_CREATED = "branch.created"


@dataclass(frozen=True)
class BranchError(ValueError):
    """分支创建判定失败（``code`` 稳定；``details`` 进错误信封 details）。"""

    code: str
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - 仅调试可读
        return f"{self.code}: {self.message or self.code}"


def _fail(code: str, message: str = "", **details: Any) -> NoReturn:
    raise BranchError(code, message or code, dict(details))


def _require_visible_run(
    conn: sqlite3.Connection, run_id: str, viewer_uid: str
) -> dict[str, Any]:
    run = store.get_run(conn, str(run_id))
    if run is None:
        _fail(CODE_AGENT_RUN_NOT_FOUND, f"run={run_id} 不存在或不可见", run_id=str(run_id))
    owner = str(run.get("owner_uid") or "")
    creator = str(run.get("created_by_uid") or "")
    if viewer_uid not in (owner, creator):
        _fail(CODE_AGENT_RUN_NOT_FOUND, f"run={run_id} 不存在或不可见", run_id=str(run_id))
    return run


def create_branch(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    project_id: str,
    name: str = "",
    file_scope: Any = None,
    base_commit: str = "",
    base_checkpoint_id: str = "",
    base_context_digest: str = "",
    base_preset_id: str = "",
    preset_generation: int = 0,
    coordination_mode: str = "",
    profile_id: str = "",
    created_by_run_id: str = "",
    issue_id: str = "",
    task_id: str = "",
    env_recipe_ref: str = "",
    workspace_root: str | None = None,
    recipes_path: str | None = None,
    now_ms: int,
) -> dict[str, Any]:
    """创建一个工程分支（快照 + worktree + 冻结 base / file_scope / env 指纹）。"""
    uid = str(viewer_uid or "").strip()
    if not uid:
        _fail(CODE_INVALID_ARGUMENT, "owner_uid_required", field="owner_uid")
    pid = str(project_id or "").strip()
    if not pid:
        _fail(CODE_INVALID_ARGUMENT, "project_id_required", field="project_id")
    mode = str(coordination_mode or "").strip() or "solo"
    if mode not in store.COORDINATION_MODES:
        _fail(
            CODE_INVALID_ARGUMENT,
            "coordination_mode 只能是 solo 或 team",
            field="coordination_mode",
        )
    try:
        generation = int(preset_generation or 0)
    except (TypeError, ValueError):
        _fail(CODE_INVALID_ARGUMENT, "preset_generation 必须是整数", field="preset_generation")
    if generation < 0:
        _fail(CODE_INVALID_ARGUMENT, "preset_generation 不能为负", field="preset_generation")
    recipe_ref_text = str(env_recipe_ref or "").strip()
    if "\x00" in recipe_ref_text:
        _fail(CODE_INVALID_ARGUMENT, "env_recipe_ref 含 NUL", field="env_recipe_ref")

    created_run: dict[str, Any] | None = None
    run_id_text = str(created_by_run_id or "").strip()
    if run_id_text:
        created_run = _require_visible_run(conn, run_id_text, uid)
        run_project = str(created_run.get("project_id") or "")
        if run_project and run_project != pid:
            _fail(
                CODE_INVALID_ARGUMENT,
                "created_by_run_id 的 run 与 project_id 不一致",
                field="created_by_run_id",
                reason="branch_project_mismatch",
            )

    # ── env recipe：服务端声明目录（未知 ref / 非法结构 fail closed，写库之前）──
    try:
        recipe = branch_env.resolve_recipe(pid, recipe_ref_text, recipes_path=recipes_path)
    except branch_env.EnvError as exc:
        raise BranchError(exc.code, exc.message, dict(exc.details)) from exc

    # ── 所有校验与 Git 操作在写库之前（失败不落半条分支）────────────────────
    try:
        project_path = workspace.resolve_project_repo(conn, pid)
        repo_root = workspace.git_repo_root(project_path)
        if not workspace.probe_worktree(repo_root):
            _fail(
                CODE_GIT_WORKTREE_UNSUPPORTED,
                "Git 不支持 worktree（请升级 Git）；不做共享目录 / 复制目录降级",
                repo=repo_root,
            )
        scope = workspace.normalize_file_scope(file_scope, repo_root=repo_root)
        base = workspace.resolve_base_commit(repo_root, base_commit)
        snapshot = workspace.create_snapshot_commit(repo_root, base)
    except workspace.WorkspaceError as exc:
        raise BranchError(exc.code, exc.message, dict(exc.details)) from exc

    stamp = int(now_ms)
    branch_id = store.new_branch_id(stamp)
    try:
        worktree_path = workspace.create_worktree(
            repo_root,
            branch_id,
            snapshot,
            workspace_root=workspace_root,
        )
    except workspace.WorkspaceError as exc:
        raise BranchError(exc.code, exc.message, dict(exc.details)) from exc

    # ── env 指纹：分支创建时写入并只读（无 recipe 也要算 baseline，不静默跳过）──
    try:
        fingerprint = branch_env.compute_fingerprint(
            base_commit=base,
            snapshot_commit=snapshot,
            worktree=worktree_path,
            recipe=recipe,
        )
    except branch_env.EnvError as exc:
        workspace.remove_worktree(repo_root, worktree_path, branch_id=branch_id)
        raise BranchError(exc.code, exc.message, dict(exc.details)) from exc
    env_state = (
        branch_env.ENV_STATE_PENDING if recipe is not None else branch_env.ENV_STATE_BASELINE
    )

    event_payload = {
        "branch_id": branch_id,
        "project_id": pid,
        "base_commit": base,
        "snapshot_commit": snapshot,
        "head_commit": snapshot,
        "workspace_ref": worktree_path,
        "file_scope": list(scope),
        "acceptance_state": BRANCH_INITIAL_ACCEPTANCE_STATE,
        "env_recipe_ref": recipe_ref_text,
        "env_state": env_state,
        "env_fingerprint_digest": str(fingerprint.get("digest") or ""),
    }
    conn.execute("SAVEPOINT agent_branch_create")
    try:
        branch = store.create_branch(
            conn,
            name=str(name or "").strip(),
            project_id=pid,
            base_commit=base,
            base_snapshot_commit=snapshot,
            base_checkpoint_id=(str(base_checkpoint_id or "").strip() or None),
            base_context_digest=str(base_context_digest or "").strip(),
            base_preset_id=str(base_preset_id or "").strip(),
            preset_generation=generation,
            profile_id=(str(profile_id or "").strip() or None),
            file_scope=scope,
            workspace_ref=worktree_path,
            coordination_mode=mode,
            issue_id=(str(issue_id or "").strip() or None),
            task_id=(str(task_id or "").strip() or None),
            env_recipe_ref=recipe_ref_text,
            env_fingerprint=fingerprint,
            env_state=env_state,
            env_verified_at_ms=None,
            created_by_uid=uid,
            created_by_run_id=(run_id_text or None),
            state="open",
            acceptance_state=BRANCH_INITIAL_ACCEPTANCE_STATE,
            head_commit=snapshot,
            branch_id=branch_id,
            now_ms=stamp,
            commit=False,
        )
        if created_run is not None:
            store.append_event(
                conn,
                run_id_text,
                EVENT_BRANCH_CREATED,
                actor_uid=uid,
                payload=event_payload,
                now_ms=stamp,
                commit=False,
            )
    except sqlite3.Error as exc:
        conn.execute("ROLLBACK TO SAVEPOINT agent_branch_create")
        conn.execute("RELEASE SAVEPOINT agent_branch_create")
        workspace.remove_worktree(repo_root, worktree_path, branch_id=branch_id)
        _fail(
            CODE_WORKSPACE_FAILED,
            f"分支落库失败，已清理 worktree: {type(exc).__name__}",
            branch_id=branch_id,
        )
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT agent_branch_create")
        conn.execute("RELEASE SAVEPOINT agent_branch_create")
        workspace.remove_worktree(repo_root, worktree_path, branch_id=branch_id)
        raise
    conn.execute("RELEASE SAVEPOINT agent_branch_create")
    return branch
