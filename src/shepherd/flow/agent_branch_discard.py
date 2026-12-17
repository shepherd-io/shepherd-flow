"""分支放弃、worktree / integration 清理（0.3.0 · S2e2）。

Design: docs/design/agent-branches.md §17（Discard / cleanup）
Contract: docs/contracts/api-v1.yaml（``POST /v1/agent-branches/{branchId}/discard``）

职责边界（S2e2）：

- **只做放弃**：分支必须存在且可见（owner 隔离，404 ``agent_branch_not_found``）；
  已 ``merged`` 的分支不可再 discard（409 ``branch_already_merged``）；已 ``discarded``
  的分支重复调用幂等返回同一结果（``deduplicated=true``）。
- **权限**：producer run 不能自行 discard 已验收（``accepted`` / 已固化验收绑定）的分支
  （403 ``discard_not_allowed``）；branch owner（人类）、父 run、被 acceptance grant
  授权的控制器 run 可以放弃未合并分支。
- **活动 run 级联取消**：分支上非终态 run 由 discard 级联取消并记录影响范围
  （``cancelled_run_ids`` / ``unchanged_run_ids``）；已终态 run 保持原样。
- **清理顺序**：env_recipe ``cleanup`` 步骤（若声明；失败只记录、不阻断）→ integration
  残留（``<workspace>/.integration/merge-<branchId>-*``）→ ``git worktree remove --force``
  （**失败 fail closed**：409 ``worktree_cleanup_failed``，分支状态不变，不假装成功）→
  分支 ``state=discarded``（``merged_head_commit`` 不变、验收绑定字段不变）。
- **保留证据**：不删除 branch / run / handoff / acceptance / merge 记录与 git 分支 ref；
  worktree 只是被移除。写 ``agent_events``（挂 branch 的 run；无 run 时跳过）+ 命令层
  ``domain_events`` 审计（``agent_branch.discarded``，含完整 discard record）。
- **不改目标分支**：discard 不碰目标分支 ref（只操作 branch worktree 与 integration 残留）。
- 不做：非工程 run（``branch_id`` 为 null）的 discard（它们本就没有 branch）；
  Story 解绑 / 归档守卫（S2f）；MCP 工具。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NoReturn

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import agent_branch_acceptance as acceptance_mod
from shepherd.flow import agent_branch_env as branch_env
from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_branch_workspace as workspace

# ── 稳定错误码（与 ``flow/commands.py`` / ``api/errors.py`` 同一字面量）───────

CODE_AGENT_BRANCH_NOT_FOUND = acceptance_mod.CODE_AGENT_BRANCH_NOT_FOUND
CODE_AGENT_RUN_NOT_FOUND = acceptance_mod.CODE_AGENT_RUN_NOT_FOUND
CODE_INVALID_ARGUMENT = acceptance_mod.CODE_INVALID_ARGUMENT
CODE_VERSION_CONFLICT = acceptance_mod.CODE_VERSION_CONFLICT
CODE_BRANCH_ALREADY_MERGED = "branch_already_merged"
CODE_DISCARD_NOT_ALLOWED = "discard_not_allowed"
CODE_WORKTREE_CLEANUP_FAILED = "worktree_cleanup_failed"

#: 命令层 ``domain_events`` 审计动作（与 ``commands._emit`` 对应）。
ACTION_BRANCH_DISCARDED = "agent_branch.discarded"
#: run 级 ``agent_events`` 事件类型（append-only）。
EVENT_BRANCH_DISCARDED = "branch.discarded"
#: integration worktree 根目录名（与 ``agent_branch_merge.INTEGRATION_DIRNAME`` 同值）。
INTEGRATION_DIRNAME = ".integration"
#: integration worktree 名前缀（``merge-<branchId>-<rand>``）。
INTEGRATION_PREFIX = "merge-"
#: 非终态 run（discard 级联取消的对象）。
RUN_ACTIVE_STATUSES: tuple[str, ...] = ("queued", "running", "waiting", "interrupted")
#: Git 子进程超时（秒）。
GIT_TIMEOUT_SECONDS = 60.0
#: 请求字段上限（超限整条拒绝，不截断）。
MAX_REASON_LEN = 1000
MAX_REQUEST_ID_LEN = 200
#: 授权控制器 grant 允许的权限字面量（discard / merge / 通配）。
_DISCARD_SCOPE_NAMES = frozenset(
    {
        "discard",
        "merge",
        "*",
        "agent_branch.discard",
        "agent_branch:discard",
        "agent_branch.merge",
        "agent_branch:merge",
    }
)
#: 控制器角色（被 grant 授权时可放弃分支）。
_CONTROLLER_ROLES = frozenset({"merger", "controller"})


@dataclass(frozen=True)
class DiscardError(ValueError):
    """放弃领域拒绝（``code`` 稳定；``details`` 进错误信封）。"""

    code: str
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - 仅调试可读
        return f"{self.code}: {self.message or self.code}"


def _raise(code: str, message: str = "", **details: Any) -> NoReturn:
    raise DiscardError(code, message or code, dict(details))


# ═══════════════════════════════════════════════════════════════════════
# 参数解析
# ═══════════════════════════════════════════════════════════════════════


def _text_field(raw: Any, name: str, *, max_len: int = 200) -> str:
    """Validate an optional text field using the acceptance parser."""
    try:
        return acceptance_mod._text_field(raw, name, required=False, max_len=max_len)
    except acceptance_mod.AcceptanceError as exc:
        raise DiscardError(exc.code, exc.message, dict(exc.details)) from None


# ═══════════════════════════════════════════════════════════════════════
# 权限 / 策略
# ═══════════════════════════════════════════════════════════════════════


def grant_allows_discard(grant: Any) -> bool:
    """acceptance ``grant_json`` 是否授予 discard（或控制器 merge）权限。"""
    if not isinstance(grant, Mapping):
        return False
    if grant.get("discard") is True or grant.get("merge") is True:
        return True
    for key in ("permissions", "scopes", "grants"):
        value = grant.get(key)
        if isinstance(value, (list, tuple)) and any(
            str(item or "").strip().lower() in _DISCARD_SCOPE_NAMES for item in value
        ):
            return True
    return False


def _run_visible(run: Mapping[str, Any], viewer_uid: str, branch_id: str) -> bool:
    uid = str(viewer_uid or "")
    if uid and uid in (
        str(run.get("owner_uid") or ""),
        str(run.get("created_by_uid") or ""),
    ):
        return True
    return str(run.get("branch_id") or "") == str(branch_id)


def _is_accepted_binding(branch: Mapping[str, Any]) -> bool:
    """分支是否已验收（producer 不可自行 discard 已验收分支）。"""
    return (
        str(branch.get("state") or "") == "accepted"
        or str(branch.get("acceptance_state") or "") == "accepted"
        or bool(str(branch.get("accepted_head_commit") or "").strip())
    )


def _grant_controllers(conn: sqlite3.Connection, branch_id: str) -> list[dict[str, Any]]:
    """该分支上的验收任务（grant 授权来源）。"""
    try:
        return store.list_acceptances(conn, branch_id=branch_id)
    except sqlite3.Error:  # pragma: no cover - 老库 / 坏数据降级
        return []


def authorize_discard(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    branch: Mapping[str, Any],
    actor_run_id: str,
) -> dict[str, Any] | None:
    """放弃主体判定：producer 不能放弃已验收分支；owner（人类）/ 父 run / 授权控制器放行。"""
    branch_id_s = str(branch.get("branch_id") or "")
    actor = str(actor_run_id or "").strip()
    if not actor:
        return None
    run = store.get_run(conn, actor)
    if run is None or not _run_visible(run, str(viewer_uid or ""), branch_id_s):
        _raise(
            CODE_AGENT_RUN_NOT_FOUND,
            f"run={actor} 不存在或不可见",
            run_id=actor,
            branch_id=branch_id_s,
        )
    producers = acceptance_mod.producer_run_ids(conn, dict(branch))
    if actor in producers:
        if _is_accepted_binding(branch):
            _raise(
                CODE_DISCARD_NOT_ALLOWED,
                "producer run 不能自行 discard 已验收的分支",
                branch_id=branch_id_s,
                actor_run_id=actor,
                reason="producer_accepted_branch",
            )
        return run
    # 父 run：created_by_run_id，或 producer 当前 run 的 parent_run_id
    parent_ids: set[str] = set()
    created_by = str(branch.get("created_by_run_id") or "").strip()
    if created_by:
        parent_ids.add(created_by)
    for candidate in (
        str(branch.get("current_run_id") or "").strip(),
        *(str(item.get("run_id") or "").strip() for item in store.list_runs(conn, branch_id=branch_id_s, limit=200)),
    ):
        if not candidate:
            continue
        candidate_run = store.get_run(conn, candidate)
        if candidate_run is None:
            continue
        parent = str(candidate_run.get("parent_run_id") or "").strip()
        if parent:
            parent_ids.add(parent)
    if actor in parent_ids:
        return run
    # 授权控制器：role=merger/controller 且 grant 授予 discard（或 agent acceptance assignee）
    acceptances = _grant_controllers(conn, branch_id_s)
    any_grant = any(grant_allows_discard(item.get("grant") or {}) for item in acceptances)
    role = str(run.get("role") or "").strip()
    if role in _CONTROLLER_ROLES and any_grant:
        return run
    for item in acceptances:
        if (
            str(item.get("assignee_kind") or "") == "agent"
            and str(item.get("assignee_ref") or "") == actor
            and grant_allows_discard(item.get("grant") or {})
        ):
            return run
    _raise(
        CODE_DISCARD_NOT_ALLOWED,
        "该 run 没有放弃分支的权限（需要父 run，或 role=merger/controller 且被 grant 授权）",
        branch_id=branch_id_s,
        actor_run_id=actor,
        role=role,
        reason="not_authorized",
    )


# ═══════════════════════════════════════════════════════════════════════
# Git：worktree 移除 / integration 残留清理
# ═══════════════════════════════════════════════════════════════════════


def _run_git(
    args: Sequence[str], *, cwd: str, timeout: float = GIT_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    full_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    full_env["GIT_TERMINAL_PROMPT"] = "0"
    full_env["LC_ALL"] = "C"
    return subprocess.run(
        ["git", *[str(arg) for arg in args]],
        cwd=str(cwd),
        env=full_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _worktree_paths(repo: str) -> set[str]:
    """``git worktree list --porcelain`` 里登记的 worktree 绝对路径集合。"""
    try:
        result = _run_git(["worktree", "list", "--porcelain"], cwd=repo)
    except (OSError, subprocess.SubprocessError):
        return set()
    if result.returncode != 0:
        return set()
    paths: set[str] = set()
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            value = line[len("worktree ") :].strip()
            if value:
                paths.add(os.path.abspath(value))
    return paths


def _prune_worktrees(repo: str) -> None:
    try:
        _run_git(["worktree", "prune"], cwd=repo)
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - 清理尽力而为
        pass


def _integration_root(workspace_root: str | None) -> str:
    root = workspace_root or workspace.default_workspace_root()
    return os.path.join(os.path.abspath(root), INTEGRATION_DIRNAME)


def _cleanup_integration_residue(
    repo: str, branch_id: str, *, workspace_root: str | None
) -> dict[str, Any]:
    """清理该分支遗留的 integration worktree（``merge-<branchId>-*``），返回摘要。

    任何删不掉的残留 ⇒ fail closed ``worktree_cleanup_failed``（不假装清理成功）。
    """
    root = _integration_root(workspace_root)
    prefix = f"{INTEGRATION_PREFIX}{branch_id}-"
    removed: list[str] = []
    if os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            if not name.startswith(prefix):
                continue
            path = os.path.abspath(os.path.join(root, name))
            registered = _worktree_paths(repo)
            if path in registered:
                try:
                    result = _run_git(["worktree", "remove", "--force", path], cwd=repo)
                except (OSError, subprocess.SubprocessError) as exc:
                    _raise(
                        CODE_WORKTREE_CLEANUP_FAILED,
                        f"无法移除 integration worktree: {type(exc).__name__}",
                        reason="integration_cleanup_failed",
                        path=path,
                        branch_id=branch_id,
                    )
                if result.returncode != 0 and (path in _worktree_paths(repo) or os.path.exists(path)):
                    _raise(
                        CODE_WORKTREE_CLEANUP_FAILED,
                        "git worktree remove 失败（integration 残留）",
                        reason="integration_cleanup_failed",
                        path=path,
                        branch_id=branch_id,
                        stderr=(result.stderr or "").strip()[:400],
                    )
                removed.append(path)
            if os.path.exists(path):
                try:
                    shutil.rmtree(path)
                except OSError as exc:
                    _raise(
                        CODE_WORKTREE_CLEANUP_FAILED,
                        f"无法删除 integration 残留目录: {type(exc).__name__}",
                        reason="integration_cleanup_failed",
                        path=path,
                        branch_id=branch_id,
                    )
                if path not in removed:
                    removed.append(path)
    # 已登记但目录已丢的残留（例如崩溃后只剩 registration）：一并摘掉
    for path in sorted(_worktree_paths(repo)):
        if os.path.dirname(path) != os.path.abspath(root):
            continue
        if os.path.basename(path).startswith(prefix) and path not in removed:
            try:
                result = _run_git(["worktree", "remove", "--force", path], cwd=repo)
            except (OSError, subprocess.SubprocessError) as exc:
                _raise(
                    CODE_WORKTREE_CLEANUP_FAILED,
                    f"无法移除 integration worktree: {type(exc).__name__}",
                    reason="integration_cleanup_failed",
                    path=path,
                    branch_id=branch_id,
                )
            if result.returncode != 0 and path in _worktree_paths(repo):
                _raise(
                    CODE_WORKTREE_CLEANUP_FAILED,
                    "git worktree remove 失败（integration 残留）",
                    reason="integration_cleanup_failed",
                    path=path,
                    branch_id=branch_id,
                    stderr=(result.stderr or "").strip()[:400],
                )
            removed.append(path)
    _prune_worktrees(repo)
    return {"status": "clean", "root": root, "removed": removed}


def _remove_branch_worktree(
    repo: str, branch: Mapping[str, Any]
) -> dict[str, Any]:
    """移除分支 git worktree（**严格**：失败 fail closed，不假装成功）。"""
    workspace_ref = str(branch.get("workspace_ref") or "").strip()
    if not workspace_ref:
        return {"status": "no_worktree", "removed": False, "workspace_ref": ""}
    path = os.path.abspath(workspace_ref)
    main_root = os.path.abspath(repo)
    if path == main_root:
        _raise(
            CODE_WORKTREE_CLEANUP_FAILED,
            "workspace_ref 指向主仓库，拒绝移除",
            reason="workspace_ref_is_main_worktree",
            workspace_ref=path,
        )
    registered = _worktree_paths(repo)
    exists = os.path.exists(path)
    if path not in registered and not exists:
        _prune_worktrees(repo)
        return {"status": "already_absent", "removed": False, "workspace_ref": path}
    if path in registered:
        try:
            result = _run_git(["worktree", "remove", "--force", path], cwd=repo)
        except (OSError, subprocess.SubprocessError) as exc:
            _raise(
                CODE_WORKTREE_CLEANUP_FAILED,
                f"git worktree remove 执行失败: {type(exc).__name__}",
                reason="worktree_remove_failed",
                workspace_ref=path,
            )
        _prune_worktrees(repo)
        remaining = _worktree_paths(repo)
        if result.returncode != 0 and (path in remaining or os.path.exists(path)):
            _raise(
                CODE_WORKTREE_CLEANUP_FAILED,
                "git worktree remove 失败，分支保持原状态",
                reason="worktree_remove_failed",
                workspace_ref=path,
                returncode=int(result.returncode),
                stderr=(result.stderr or "").strip()[:400],
            )
        if path in remaining or os.path.exists(path):
            _raise(
                CODE_WORKTREE_CLEANUP_FAILED,
                "worktree 清理未完成（路径仍存在或仍被登记）",
                reason="worktree_still_present",
                workspace_ref=path,
            )
        return {"status": "removed", "removed": True, "workspace_ref": path}
    # 目录在、但不在 git worktree 登记里（脱离登记的历史残留）：直接删目录（失败报错）
    try:
        shutil.rmtree(path)
    except OSError as exc:
        _raise(
            CODE_WORKTREE_CLEANUP_FAILED,
            f"无法删除 worktree 目录: {type(exc).__name__}",
            reason="worktree_directory_remove_failed",
            workspace_ref=path,
        )
    _prune_worktrees(repo)
    if os.path.exists(path):
        _raise(
            CODE_WORKTREE_CLEANUP_FAILED,
            "worktree 目录清理未完成",
            reason="worktree_still_present",
            workspace_ref=path,
        )
    return {"status": "removed", "removed": True, "workspace_ref": path}


# ═══════════════════════════════════════════════════════════════════════
# env_recipe cleanup（失败只记录，不阻断）
# ═══════════════════════════════════════════════════════════════════════


def _run_env_cleanup(
    branch: Mapping[str, Any], *, recipes_path: str | None
) -> dict[str, Any]:
    ref = str(branch.get("env_recipe_ref") or "").strip()
    recipe, problem = branch_env.branch_recipe(branch, recipes_path=recipes_path)
    if problem is not None:
        return {
            "status": "unavailable",
            "recipe_ref": ref,
            "error": problem.code,
            "steps": [],
            "summary": "env recipe unavailable",
        }
    if recipe is None:
        return {
            "status": "skipped",
            "recipe_ref": "",
            "steps": [],
            "summary": "no env recipe",
        }
    if not recipe.cleanup:
        return {
            "status": "skipped",
            "recipe_ref": ref,
            "steps": [],
            "summary": "recipe has no cleanup",
        }
    worktree = str(branch.get("workspace_ref") or "")
    if not worktree or not os.path.isdir(worktree):
        return {
            "status": "skipped",
            "recipe_ref": ref,
            "steps": [],
            "summary": "worktree absent",
        }
    try:
        results, ok = branch_env.run_recipe_steps(
            recipe, worktree=worktree, steps=(branch_env.CLEANUP_STEP,)
        )
    except Exception as exc:  # noqa: BLE001 - 清理失败只记录，不阻断 discard
        return {
            "status": "failed",
            "recipe_ref": ref,
            "steps": [],
            "error": type(exc).__name__,
            "summary": "env cleanup raised",
        }
    return {
        "status": "ok" if ok else "failed",
        "recipe_ref": ref,
        "steps": [item.to_dict() for item in results],
        "summary": branch_env.steps_summary(results),
    }


# ═══════════════════════════════════════════════════════════════════════
# 活动 run 级联取消
# ═══════════════════════════════════════════════════════════════════════


def _cancel_active_runs(
    conn: sqlite3.Connection,
    *,
    branch_id: str,
    runs: Sequence[Mapping[str, Any]],
    reason: str,
    now_ms: int,
) -> tuple[list[str], list[str]]:
    """把分支上非终态 run 级联取消；返回 ``(cancelled_run_ids, unchanged_run_ids)``。"""
    from shepherd.flow import agent_run_lifecycle as lifecycle_mod

    cancelled: list[str] = []
    unchanged: list[str] = []
    for run in runs:
        run_id = str(run.get("run_id") or "")
        status = str(run.get("status") or "")
        if not run_id:
            continue
        if status in store.RUN_TERMINAL_STATUSES:
            unchanged.append(run_id)
            continue
        viewer = str(run.get("owner_uid") or run.get("created_by_uid") or "")
        outcome = lifecycle_mod.cancel_run(
            conn,
            viewer_uid=viewer,
            run_id=run_id,
            cascade=True,
            reason=reason or "branch_discarded",
            now_ms=int(now_ms),
        )
        for item in outcome.get("cancelled_run_ids") or []:
            rid = str(item)
            if rid and rid not in cancelled:
                cancelled.append(rid)
        for item in outcome.get("unchanged_run_ids") or []:
            rid = str(item)
            if rid and rid not in unchanged:
                unchanged.append(rid)
    return cancelled, unchanged


# ═══════════════════════════════════════════════════════════════════════
# 幂等重放记录（domain_events / agent_events）
# ═══════════════════════════════════════════════════════════════════════


def _record_from_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    record = payload.get("discard")
    if isinstance(record, Mapping):
        return dict(record)
    return None


def _find_discard_record(
    conn: sqlite3.Connection, branch_id: str, request_id: str = ""
) -> dict[str, Any] | None:
    """找该分支此前的 discard record（优先 domain_events，其次 agent_events）。"""
    rid = str(request_id or "").strip()
    records: list[dict[str, Any]] = []
    if guard.has_table(conn, "domain_events"):
        try:
            rows = conn.execute(
                "SELECT payload_json, request_id FROM domain_events"
                " WHERE action = ? AND resource_type = 'agent_branch' AND resource_id = ?"
                " ORDER BY id DESC LIMIT 50",
                (ACTION_BRANCH_DISCARDED, str(branch_id)),
            ).fetchall()
        except sqlite3.Error:  # pragma: no cover
            rows = []
        for row in rows:
            payload = guard.loads(row["payload_json"], None)
            record = _record_from_payload(payload)
            if record is None:
                continue
            if rid and str(payload.get("request_id") or row["request_id"] or "") != rid:
                continue
            records.append(record)
        if records:
            return records[0]
    # 回退：从 run 事件流里找最近一条 branch.discarded
    try:
        runs = store.list_runs(conn, branch_id=str(branch_id), limit=500)
    except sqlite3.Error:  # pragma: no cover
        runs = []
    for run in runs:
        for event in reversed(store.list_events(conn, str(run.get("run_id") or ""), limit=500)):
            if str(event.get("event_type") or "") != EVENT_BRANCH_DISCARDED:
                continue
            record = _record_from_payload(event.get("payload"))
            if record is None:
                continue
            if rid and str(record.get("request_id") or "") != rid and str(event.get("payload", {}).get("request_id") or "") != rid:
                continue
            out = dict(record)
            out["event_id"] = str(event.get("event_id") or out.get("event_id") or "")
            return out
    return None


def _event_run_id(
    conn: sqlite3.Connection, branch: Mapping[str, Any], runs: Sequence[Mapping[str, Any]]
) -> str:
    """把分支级事件挂到哪条 run 上（优先 current_run_id → created_by_run_id → 最新 run）。"""
    run_ids = {str(run.get("run_id") or "") for run in runs}
    current = str(branch.get("current_run_id") or "").strip()
    if current and current in run_ids:
        return current
    created_by = str(branch.get("created_by_run_id") or "").strip()
    if created_by and store.get_run(conn, created_by) is not None:
        return created_by
    if runs:
        return str(runs[0].get("run_id") or "")
    return ""


# ═══════════════════════════════════════════════════════════════════════
# 结果投影
# ═══════════════════════════════════════════════════════════════════════


def _result_payload(
    branch: Mapping[str, Any], record: Mapping[str, Any], *, deduplicated: bool
) -> dict[str, Any]:
    worktree = dict(record.get("worktree") or {})
    env_cleanup = dict(record.get("env_cleanup") or {})
    integration = dict(record.get("integration_cleanup") or {})
    return {
        "branch": branch,
        "branch_id": str(branch.get("branch_id") or ""),
        "branch_state": str(branch.get("state") or ""),
        "discarded": str(branch.get("state") or "") == "discarded",
        "deduplicated": bool(deduplicated),
        "discard": dict(record),
        "event_id": str(record.get("event_id") or ""),
        "reason": str(record.get("reason") or ""),
        "worktree": worktree,
        "worktree_status": str(worktree.get("status") or ""),
        "worktree_removed": bool(worktree.get("removed")),
        "env_cleanup": env_cleanup,
        "integration_cleanup": integration,
        "cancelled_run_ids": list(record.get("cancelled_run_ids") or []),
        "unchanged_run_ids": list(record.get("unchanged_run_ids") or []),
    }


def _synthetic_record(
    branch: Mapping[str, Any],
    *,
    actor_uid: str,
    request_id: str,
) -> dict[str, Any]:
    """无历史 record（例如无 run 的老分支）时的最小重放记录。"""
    workspace_ref = str(branch.get("workspace_ref") or "").strip()
    return {
        "branch_id": str(branch.get("branch_id") or ""),
        "reason": "",
        "actor_uid": actor_uid,
        "actor_run_id": "",
        "request_id": request_id,
        "event_id": "",
        "discarded_at_ms": int(branch.get("updated_at_ms") or 0),
        "merged_head_commit": str(branch.get("merged_head_commit") or ""),
        "worktree": {
            "status": "already_absent" if workspace_ref else "no_worktree",
            "removed": False,
            "workspace_ref": workspace_ref,
        },
        "env_cleanup": {"status": "skipped", "recipe_ref": "", "steps": [], "summary": "already discarded"},
        "integration_cleanup": {"status": "clean", "removed": []},
        "cancelled_run_ids": [],
        "unchanged_run_ids": [],
    }


# ═══════════════════════════════════════════════════════════════════════
# 主流程
# ═══════════════════════════════════════════════════════════════════════


def discard_branch(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    branch_id: str,
    reason: str = "",
    request_id: str = "",
    actor_run_id: str = "",
    workspace_root: str | None = None,
    recipes_path: str | None = None,
    now_ms: int,
) -> dict[str, Any]:
    """``POST /v1/agent-branches/{branchId}/discard`` 的主体（放弃 + 清理）。"""
    try:
        branch_early = acceptance_mod.resolve_branch(
            conn, viewer_uid=str(viewer_uid or ""), branch_id=branch_id
        )
    except acceptance_mod.AcceptanceError as exc:
        _raise(exc.code, exc.message, **dict(exc.details or {}))
    branch_id_s = str(branch_early["branch_id"])
    reason_s = _text_field(reason, "reason", max_len=MAX_REASON_LEN)
    request_s = _text_field(request_id, "request_id", max_len=MAX_REQUEST_ID_LEN)
    actor_s = _text_field(actor_run_id, "actor_run_id", max_len=200)
    uid = str(viewer_uid or "")

    # ── 终态：已 merged 拒绝（discard 不可逆；merged 不可再 discard）────────
    if str(branch_early.get("state") or "") == "merged":
        _raise(
            CODE_BRANCH_ALREADY_MERGED,
            f"branch={branch_id_s} 已 merged，不能再 discard",
            branch_id=branch_id_s,
            state="merged",
            merged_head_commit=str(branch_early.get("merged_head_commit") or ""),
            merge_target_ref=str(branch_early.get("merge_target_ref") or ""),
        )

    # ── 权限（403 / 404）───────────────────────────────────────────────
    authorize_discard(
        conn,
        viewer_uid=uid,
        branch=branch_early,
        actor_run_id=actor_s,
    )

    # ── 幂等：已 discarded 返回同一结果 ────────────────────────────────
    if str(branch_early.get("state") or "") == "discarded":
        replayed = _find_discard_record(conn, branch_id_s, request_s)
        if replayed is None:
            replayed = _synthetic_record(
                branch_early, actor_uid=uid, request_id=request_s
            )
        return _result_payload(branch_early, replayed, deduplicated=True)

    stamp = int(now_ms)
    runs = store.list_runs(conn, branch_id=branch_id_s, limit=1000)
    workspace_ref = str(branch_early.get("workspace_ref") or "").strip()

    # ── 仓库解析（只有真的需要动 git 时才要求项目仓库可解析）────────────
    integration_root = _integration_root(workspace_root)
    residue_prefix = f"{INTEGRATION_PREFIX}{branch_id_s}-"
    has_residue = False
    if os.path.isdir(integration_root):
        try:
            has_residue = any(
                name.startswith(residue_prefix) for name in os.listdir(integration_root)
            )
        except OSError:  # pragma: no cover - 目录不可读交给后续清理报错
            has_residue = True
    repo_root = ""
    if workspace_ref or has_residue:
        try:
            project_path = workspace.resolve_project_repo(
                conn, branch_early.get("project_id")
            )
            repo_root = workspace.git_repo_root(project_path)
        except workspace.WorkspaceError as exc:
            _raise(
                CODE_WORKTREE_CLEANUP_FAILED,
                f"无法定位项目仓库以清理 worktree: {exc.code}",
                branch_id=branch_id_s,
                reason="repository_unavailable",
                workspace_error=exc.code,
            )

    # ── ① env_recipe cleanup（失败记录但不阻断）────────────────────────
    env_cleanup = _run_env_cleanup(branch_early, recipes_path=recipes_path)

    # ── ② integration 残留 + ③ 分支 worktree（严格 fail closed）─────────
    if repo_root:
        integration_cleanup = _cleanup_integration_residue(
            repo_root, branch_id_s, workspace_root=workspace_root
        )
        worktree = _remove_branch_worktree(repo_root, branch_early)
    else:
        integration_cleanup = {"status": "clean", "removed": []}
        worktree = {"status": "no_worktree", "removed": False, "workspace_ref": ""}

    # ── ④ DB 变更（同一 SAVEPOINT：CAS 失败不留半成品）─────────────────
    conn.execute("SAVEPOINT branch_discard")
    try:
        try:
            branch_after = store.update_branch(
                conn,
                branch_id_s,
                expected_version=int(branch_early["version"]),
                state="discarded",
                now_ms=stamp,
                commit=False,
            )
        except store.VersionConflict:
            _raise(
                CODE_VERSION_CONFLICT,
                "branch 版本冲突（并发修改）；请重读后重试",
                branch_id=branch_id_s,
                reason="branch_version_conflict",
            )
        except store.StoreError as exc:
            _raise(
                CODE_INVALID_ARGUMENT,
                f"无法写入分支状态: {exc}",
                branch_id=branch_id_s,
                reason="store_error",
            )
        cancelled_ids, unchanged_ids = _cancel_active_runs(
            conn,
            branch_id=branch_id_s,
            runs=runs,
            reason=reason_s or "branch_discarded",
            now_ms=stamp,
        )
        record: dict[str, Any] = {
            "branch_id": branch_id_s,
            "reason": reason_s,
            "actor_uid": uid,
            "actor_run_id": actor_s,
            "request_id": request_s,
            "event_id": "",
            "discarded_at_ms": stamp,
            "merged_head_commit": str(branch_after.get("merged_head_commit") or ""),
            "worktree": worktree,
            "env_cleanup": env_cleanup,
            "integration_cleanup": integration_cleanup,
            "cancelled_run_ids": cancelled_ids,
            "unchanged_run_ids": unchanged_ids,
        }
        event_run = _event_run_id(conn, branch_after, runs)
        if event_run:
            event = store.append_event(
                conn,
                event_run,
                EVENT_BRANCH_DISCARDED,
                actor_uid=uid,
                payload={
                    "branch_id": branch_id_s,
                    "branch_state": str(branch_after.get("state") or ""),
                    "discard": dict(record),
                },
                now_ms=stamp,
                commit=False,
            )
            record["event_id"] = str(event.get("event_id") or "")
        conn.execute("RELEASE branch_discard")
    except BaseException:
        try:
            conn.execute("ROLLBACK TO branch_discard")
            conn.execute("RELEASE branch_discard")
        except sqlite3.Error:  # pragma: no cover - 最坏情况交给外层回滚
            pass
        raise
    return _result_payload(branch_after, record, deduplicated=False)


__all__ = [
    "ACTION_BRANCH_DISCARDED",
    "CODE_AGENT_BRANCH_NOT_FOUND",
    "CODE_AGENT_RUN_NOT_FOUND",
    "CODE_BRANCH_ALREADY_MERGED",
    "CODE_DISCARD_NOT_ALLOWED",
    "CODE_INVALID_ARGUMENT",
    "CODE_VERSION_CONFLICT",
    "CODE_WORKTREE_CLEANUP_FAILED",
    "EVENT_BRANCH_DISCARDED",
    "DiscardError",
    "authorize_discard",
    "discard_branch",
    "grant_allows_discard",
]
