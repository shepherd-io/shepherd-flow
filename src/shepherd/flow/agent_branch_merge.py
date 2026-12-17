"""分支 rebase 合回（0.3.0 · S2e1）。

Design: docs/design/agent-branches.md §16（Merge）
Contract: docs/contracts/api-v1.yaml（``POST /v1/agent-branches/{branchId}/merge``、
``GET /v1/agent-branches/{branchId}/merges``）

职责边界（S2e1）：

- **只做合回**：分支必须 ``accepted``、acceptance task ``pass``、
  ``acceptance_state=accepted``，且 ``accepted_head_commit`` /
  ``accepted_patch_digest`` 与当前 handoff 一致；否则 ``acceptance_required`` /
  ``acceptance_stale``。
- **合并权限**：producer run（branch 当前 run / handoff 来源 run）调用一律 403
  ``merge_not_allowed``；允许 branch owner（人类）、父 run、或 ``role=merger`` 且被
  acceptance ``grant_json`` 授予 merge 权限的合并 run。不修改 producer 代码。
- **范围固定** ``snapshot_commit..head_commit``：只用对象库里的提交（源工作区未提交
  改动天然不进）；在独立 integration worktree 里 ``git rebase --onto``（线性历史，
  不产生 merge commit）；目标分支只做 fast-forward；冲突 / 失败一律 abort + 清理，
  目标旧 SHA 不变。
- **目标移动 ⇒ post-rebase 验证**：按项目配置 ``rebase_revalidation``（默认
  ``required``）执行 —— 请求里的 ``verify_commands`` > 分支 ``env_recipe`` 的
  verify 步骤 > 外部 ``verify_evidence``；未提供或无法证明通过 ⇒
  ``revalidation_required``（目标不动，分支转 ``changes_requested``）。
- **幂等**：同一 ``request_id`` 返回同一 merge record；已 ``merged`` 的重复调用返回
  同一 record；目标已包含 rebased head 时不再产生第二个提交。
- **不做**：discard / worktree cleanup 接口（S2e2）、``GET /audit`` 完整导出（S2e2）、
  Story 解绑（S2f）、MCP 工具。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NoReturn

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import agent_branch_acceptance as acceptance_mod
from shepherd.flow import agent_branch_env as branch_env
from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_branch_workspace as workspace
from shepherd.flow import projects as project_store

# ── 稳定错误码（与 ``flow/commands.py`` / ``api/errors.py`` 同一字面量）───────

CODE_AGENT_BRANCH_NOT_FOUND = acceptance_mod.CODE_AGENT_BRANCH_NOT_FOUND
CODE_AGENT_RUN_NOT_FOUND = acceptance_mod.CODE_AGENT_RUN_NOT_FOUND
CODE_ACCEPTANCE_NOT_FOUND = acceptance_mod.CODE_ACCEPTANCE_NOT_FOUND
CODE_ACCEPTANCE_STALE = acceptance_mod.CODE_ACCEPTANCE_STALE
CODE_ACCEPTANCE_REQUIRED = "acceptance_required"
CODE_MERGE_NOT_ALLOWED = "merge_not_allowed"
CODE_MERGE_CONFLICT = "merge_conflict"
CODE_MERGE_FAILED = "merge_failed"
CODE_REVALIDATION_REQUIRED = "revalidation_required"
CODE_INVALID_ARGUMENT = acceptance_mod.CODE_INVALID_ARGUMENT
CODE_VERSION_CONFLICT = acceptance_mod.CODE_VERSION_CONFLICT

#: agent_events 事件类型（合并成功 / 冲突 / 失败 / 需要复核）。
EVENT_BRANCH_MERGED = "branch.merged"
EVENT_BRANCH_MERGE_CONFLICT = "branch.merge_conflict"
EVENT_BRANCH_MERGE_FAILED = "branch.merge_failed"
EVENT_BRANCH_MERGE_REVALIDATION_REQUIRED = "branch.merge_revalidation_required"

#: 失败状态 ⇒ 稳定错误码（merge record status → 命令错误码）。
_CODE_BY_MERGE_STATUS: dict[str, str] = {
    "conflict": CODE_MERGE_CONFLICT,
    "failed": CODE_MERGE_FAILED,
    "revalidation_required": CODE_REVALIDATION_REQUIRED,
}

#: 失败状态 ⇒ 事件类型。
_EVENT_BY_MERGE_STATUS: dict[str, str] = {
    "conflict": EVENT_BRANCH_MERGE_CONFLICT,
    "failed": EVENT_BRANCH_MERGE_FAILED,
    "revalidation_required": EVENT_BRANCH_MERGE_REVALIDATION_REQUIRED,
}

#: integration worktree 目录名（在分支 worktree 根下，与分支 worktree 隔开）。
INTEGRATION_DIRNAME = ".integration"
#: Git 子进程超时（秒）—— rebase 可能比普通命令慢。
GIT_TIMEOUT_SECONDS = 120.0
#: 单条 verify 命令超时（秒）；请求可用 ``verify_timeout_seconds`` 覆盖（有上限）。
DEFAULT_VERIFY_TIMEOUT_SECONDS = 60.0
MAX_VERIFY_TIMEOUT_SECONDS = 600.0

#: 请求字段上限（超限整条拒绝，不截断）。
MAX_TARGET_REF_LEN = 200
MAX_REQUEST_ID_LEN = 200
MAX_VERIFY_COMMANDS = 20
MAX_VERIFY_ARGV = 64
MAX_VERIFY_ARG_LEN = 2000
MAX_EVIDENCE_BYTES = 32768

#: 分支名（目标 ref 短名）形状：保守白名单，禁 ``-`` 前缀 / 空白 / NUL。
_TARGET_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
#: 允许的 merge grant 权限字面量。
_MERGE_SCOPE_NAMES = frozenset({"merge", "*", "agent_branch.merge", "agent_branch:merge"})
#: 表示「验证通过」的 evidence 状态字面量。
_PASSED_STATUS = frozenset({"passed", "pass", "ok", "success"})
#: 默认主干候选（按顺序探测）。
_DEFAULT_TARGET_CANDIDATES = ("main", "master")

_MERGE_IDENTITY = {
    "GIT_AUTHOR_NAME": "Shepherd Merge",
    "GIT_AUTHOR_EMAIL": "shepherd-merge@localhost",
    "GIT_COMMITTER_NAME": "Shepherd Merge",
    "GIT_COMMITTER_EMAIL": "shepherd-merge@localhost",
}


@dataclass(frozen=True)
class MergeError(ValueError):
    """合回领域拒绝（``code`` 稳定；``details`` 进错误信封）。"""

    code: str
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - 仅调试可读
        return f"{self.code}: {self.message or self.code}"


def _raise(code: str, message: str = "", **details: Any) -> NoReturn:
    raise MergeError(code, message or code, dict(details))


# ═══════════════════════════════════════════════════════════════════════
# 参数解析
# ═══════════════════════════════════════════════════════════════════════


def _text_field(raw: Any, name: str, *, required: bool = False, max_len: int = 200) -> str:
    """Validate a text field using the acceptance parser, preserving merge errors."""
    try:
        return acceptance_mod._text_field(
            raw, name, required=required, max_len=max_len
        )
    except acceptance_mod.AcceptanceError as exc:
        raise MergeError(exc.code, exc.message, dict(exc.details)) from None


def _parse_verify_commands(raw: Any) -> list[tuple[str, ...]]:
    """``verify_commands``：argv 数组列表（或单个 argv 数组，用字符串列表表示）。

    一律 ``shell=False``：每个命令是**字符串数组**，拒绝空数组、空项、NUL、超限。
    """
    if raw is None:
        return []
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        _raise(
            CODE_INVALID_ARGUMENT,
            "verify_commands 必须是 argv 数组的数组",
            field="verify_commands",
            reason="invalid_type",
        )
    items = list(raw)
    if not items:
        return []
    # 单个 argv 数组（["pytest", "-q"]）的友好写法：全部项都是字符串。
    if all(isinstance(item, str) for item in items):
        items = [items]
    if len(items) > MAX_VERIFY_COMMANDS:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"verify_commands 超过条目上限（{MAX_VERIFY_COMMANDS}）",
            field="verify_commands",
            reason="too_many",
            max_items=MAX_VERIFY_COMMANDS,
            count=len(items),
        )
    out: list[tuple[str, ...]] = []
    for index, item in enumerate(items):
        fname = f"verify_commands[{index}]"
        if isinstance(item, (str, bytes)) or not isinstance(item, Sequence):
            _raise(
                CODE_INVALID_ARGUMENT,
                f"{fname} 必须是字符串数组（argv，shell=False）",
                field=fname,
                reason="invalid_type",
            )
        argv = list(item)
        if not argv:
            _raise(
                CODE_INVALID_ARGUMENT,
                f"{fname} 不能为空",
                field=fname,
                reason="missing_field",
            )
        if len(argv) > MAX_VERIFY_ARGV:
            _raise(
                CODE_INVALID_ARGUMENT,
                f"{fname} 参数个数超过上限（{MAX_VERIFY_ARGV}）",
                field=fname,
                reason="too_many",
                max_items=MAX_VERIFY_ARGV,
                count=len(argv),
            )
        cleaned: list[str] = []
        for j, arg in enumerate(argv):
            if not isinstance(arg, str):
                _raise(
                    CODE_INVALID_ARGUMENT,
                    f"{fname}[{j}] 必须是字符串",
                    field=f"{fname}[{j}]",
                    reason="invalid_type",
                )
            text = arg.strip()
            if not text or "\x00" in text:
                _raise(
                    CODE_INVALID_ARGUMENT,
                    f"{fname}[{j}] 不能为空或含 NUL",
                    field=f"{fname}[{j}]",
                    reason="invalid_value",
                )
            if len(text) > MAX_VERIFY_ARG_LEN:
                _raise(
                    CODE_INVALID_ARGUMENT,
                    f"{fname}[{j}] 超过长度上限（{MAX_VERIFY_ARG_LEN}）",
                    field=f"{fname}[{j}]",
                    reason="too_long",
                )
            cleaned.append(text)
        out.append(tuple(cleaned))
    return out


def _parse_verify_evidence(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        _raise(
            CODE_INVALID_ARGUMENT,
            "verify_evidence 必须是对象",
            field="verify_evidence",
            reason="invalid_type",
        )
    value = dict(raw)
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    if len(encoded) > MAX_EVIDENCE_BYTES:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"verify_evidence 超过大小上限（{MAX_EVIDENCE_BYTES} 字节）",
            field="verify_evidence",
            reason="too_long",
            max_bytes=MAX_EVIDENCE_BYTES,
            length=len(encoded),
        )
    return value


def _parse_timeout(raw: Any) -> float:
    if raw is None or raw == "":
        return DEFAULT_VERIFY_TIMEOUT_SECONDS
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        _raise(
            CODE_INVALID_ARGUMENT,
            "verify_timeout_seconds 必须是数字",
            field="verify_timeout_seconds",
            reason="invalid_type",
        )
    value = float(raw)
    if value <= 0 or value > MAX_VERIFY_TIMEOUT_SECONDS:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"verify_timeout_seconds 必须在 (0, {MAX_VERIFY_TIMEOUT_SECONDS}] 内",
            field="verify_timeout_seconds",
            reason="invalid_value",
            max_seconds=MAX_VERIFY_TIMEOUT_SECONDS,
        )
    return value


# ═══════════════════════════════════════════════════════════════════════
# 权限 / 策略
# ═══════════════════════════════════════════════════════════════════════


def grant_allows_merge(grant: Any) -> bool:
    """acceptance ``grant_json`` 是否授予 merge 权限。

    支持：``{"merge": true}``，或 ``permissions`` / ``scopes`` / ``grants``
    数组里含 ``merge`` / ``*`` / ``agent_branch.merge`` / ``agent_branch:merge``。
    """
    if not isinstance(grant, Mapping):
        return False
    if grant.get("merge") is True:
        return True
    for key in ("permissions", "scopes", "grants"):
        value = grant.get(key)
        if isinstance(value, (list, tuple)) and any(
            str(item or "").strip().lower() in _MERGE_SCOPE_NAMES for item in value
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


def authorize_merge(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    branch: Mapping[str, Any],
    handoff: Mapping[str, Any],
    acceptance: Mapping[str, Any],
    producers: set[str],
    actor_run_id: str,
) -> dict[str, Any] | None:
    """合并主体判定：producer 一律 403；父 run / 被授权 merger run / 分支 owner 放行。"""
    branch_id_s = str(branch.get("branch_id") or "")
    actor = str(actor_run_id or "").strip()
    if actor:
        if actor in producers:
            _raise(
                CODE_MERGE_NOT_ALLOWED,
                "producer run 不能合并自己的分支（禁止自合并）",
                branch_id=branch_id_s,
                actor_run_id=actor,
                reason="producer_run",
            )
        run = store.get_run(conn, actor)
        if run is None or not _run_visible(run, str(viewer_uid or ""), branch_id_s):
            _raise(
                CODE_AGENT_RUN_NOT_FOUND,
                f"run={actor} 不存在或不可见",
                run_id=actor,
                branch_id=branch_id_s,
            )
        parent_ids: set[str] = set()
        created_by = str(branch.get("created_by_run_id") or "").strip()
        if created_by:
            parent_ids.add(created_by)
        producer_id = str(
            handoff.get("agent_run_id") or branch.get("current_run_id") or ""
        ).strip()
        if producer_id:
            producer_run = store.get_run(conn, producer_id)
            if producer_run is not None:
                parent_id = str(producer_run.get("parent_run_id") or "").strip()
                if parent_id:
                    parent_ids.add(parent_id)
        if actor in parent_ids:
            return run
        granted = grant_allows_merge(acceptance.get("grant") or {})
        role = str(run.get("role") or "").strip()
        if role == "merger" and granted:
            return run
        if (
            str(acceptance.get("assignee_kind") or "") == "agent"
            and str(acceptance.get("assignee_ref") or "") == actor
            and granted
        ):
            return run
        _raise(
            CODE_MERGE_NOT_ALLOWED,
            "该 run 没有合并权限（需要父 run，或 role=merger 且被 acceptance grant 授权）",
            branch_id=branch_id_s,
            actor_run_id=actor,
            role=role,
            reason="not_authorized",
        )
    return None


def project_rebase_revalidation(conn: sqlite3.Connection, project_id: str) -> str:
    """项目级 post-rebase 复核策略（默认 ``required``，missing / 非法 fail closed）。"""
    pid = str(project_id or "").strip()
    if not pid or not guard.has_table(conn, "projects"):
        return project_store.DEFAULT_REBASE_REVALIDATION
    row = conn.execute(
        "SELECT * FROM projects WHERE id = ? LIMIT 1", (pid,)
    ).fetchone()
    if row is None:
        return project_store.DEFAULT_REBASE_REVALIDATION
    try:
        return project_store.rebase_revalidation_of(row)  # type: ignore[arg-type]
    except (KeyError, TypeError, ValueError, sqlite3.Error):  # pragma: no cover
        return project_store.DEFAULT_REBASE_REVALIDATION


def _evidence_proves_pass(evidence: Mapping[str, Any]) -> bool:
    if not evidence:
        return False
    passed = evidence.get("passed")
    if passed is True:
        return True
    status = str(evidence.get("status") or "").strip().lower()
    if status in _PASSED_STATUS:
        return True
    result = str(evidence.get("result") or "").strip().lower()
    return result in _PASSED_STATUS


def _evidence_ref(evidence: Mapping[str, Any]) -> str:
    for key in ("ref", "verify_ref", "post_rebase_verify_ref", "id", "command", "summary"):
        value = str(evidence.get(key) or "").strip()
        if value:
            return value[:200]
    encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return "evidence:" + hashlib.sha256(encoded).hexdigest()[:32]


# ═══════════════════════════════════════════════════════════════════════
# Git：integration worktree / rebase / fast-forward
# ═══════════════════════════════════════════════════════════════════════


def _run_git(
    args: Sequence[str],
    *,
    cwd: str,
    env: Mapping[str, str] | None = None,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    full_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    full_env["GIT_TERMINAL_PROMPT"] = "0"
    full_env["LC_ALL"] = "C"
    full_env.update(_MERGE_IDENTITY)
    if env:
        full_env.update({str(key): str(value) for key, value in env.items()})
    return subprocess.run(
        ["git", *[str(arg) for arg in args]],
        cwd=str(cwd),
        env=full_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _rev_parse(cwd: str, ref: str) -> str:
    try:
        result = _run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def _is_ancestor(cwd: str, ancestor: str, descendant: str) -> bool:
    if not ancestor or not descendant:
        return False
    try:
        result = _run_git(["merge-base", "--is-ancestor", ancestor, descendant], cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _commit_count(cwd: str, base: str, head: str) -> int:
    try:
        result = _run_git(["rev-list", "--count", f"{base}..{head}"], cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return 0
    if result.returncode != 0:
        return 0
    try:
        return int(result.stdout.strip() or "0")
    except ValueError:
        return 0


def resolve_target_ref(repo: str, requested: str) -> str:
    """解析目标分支 ref（短名，``refs/heads/<name>`` 必须存在）。

    给了 ``merge_target_ref`` 就用它；没给 ⇒ 项目主干（``main`` / ``master``，否则
    仓库当前分支）。拒绝 ``-`` 前缀 / 空白 / 非分支 ref（fail closed）。
    """
    raw = str(requested or "").strip()
    raw = raw.removeprefix("refs/heads/")
    candidates: list[str] = []
    if raw:
        if (
            len(raw) > MAX_TARGET_REF_LEN
            or not _TARGET_REF_RE.fullmatch(raw)
            or ".." in raw
            or raw.endswith("/")
        ):
            _raise(
                CODE_MERGE_FAILED,
                "merge_target_ref 不是合法的分支名",
                reason="invalid_target_ref",
                target_ref=raw[:MAX_TARGET_REF_LEN],
            )
        candidates = [raw]
        explicit = True
    else:
        candidates = list(_DEFAULT_TARGET_CANDIDATES)
        explicit = False
        try:
            current = _run_git(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=repo)
        except (OSError, subprocess.SubprocessError):
            current = None
        if current is not None and current.returncode == 0 and current.stdout.strip():
            name = current.stdout.strip()
            if name not in candidates and _TARGET_REF_RE.fullmatch(name):
                candidates.append(name)
    for name in candidates:
        try:
            result = _run_git(
                ["show-ref", "--verify", "--quiet", f"refs/heads/{name}"], cwd=repo
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _raise(
                CODE_MERGE_FAILED,
                f"git 不可用: {type(exc).__name__}",
                reason="git_unavailable",
            )
        if result.returncode == 0:
            return name
    if explicit:
        _raise(
            CODE_MERGE_FAILED,
            f"目标分支不存在: {raw}",
            reason="target_ref_not_found",
            target_ref=raw,
        )
    _raise(
        CODE_MERGE_FAILED,
        "找不到项目主干分支（main / master 都不存在）",
        reason="target_ref_not_found",
        target_ref="",
    )


def _integration_root(workspace_root: str | None) -> str:
    root = workspace_root or workspace.default_workspace_root()
    return os.path.join(os.path.abspath(root), INTEGRATION_DIRNAME)


def _create_integration_worktree(
    repo: str, target_head: str, *, workspace_root: str | None, branch_id: str
) -> str:
    root = _integration_root(workspace_root)
    try:
        os.makedirs(root, exist_ok=True)
    except OSError as exc:
        _raise(
            CODE_MERGE_FAILED,
            f"无法创建 integration 目录: {type(exc).__name__}",
            reason="integration_dir_unavailable",
        )
    path = os.path.join(
        root, f"merge-{str(branch_id).strip()}-{uuid.uuid4().hex[:12]}"
    )
    try:
        result = _run_git(
            ["worktree", "add", "--detach", path, target_head], cwd=repo
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _cleanup_worktree(repo, path)
        _raise(
            CODE_MERGE_FAILED,
            f"git worktree add 执行失败: {type(exc).__name__}",
            reason="integration_worktree_failed",
        )
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()[:400]
        _cleanup_worktree(repo, path)
        _raise(
            CODE_MERGE_FAILED,
            "无法创建 integration worktree",
            reason="integration_worktree_failed",
            stderr=stderr,
        )
    head = _rev_parse(path, "HEAD")
    if head != target_head:
        _cleanup_worktree(repo, path)
        _raise(
            CODE_MERGE_FAILED,
            "integration worktree HEAD 与目标提交不一致",
            reason="integration_worktree_mismatch",
        )
    return path


def _cleanup_worktree(repo: str, path: str) -> None:
    """清理半成品 integration worktree（失败路径；尽量不抛）。"""
    try:
        _run_git(["worktree", "remove", "--force", path], cwd=repo)
    except (OSError, subprocess.SubprocessError):
        pass
    shutil.rmtree(path, ignore_errors=True)
    try:
        _run_git(["worktree", "prune"], cwd=repo)
    except (OSError, subprocess.SubprocessError):
        pass


def _conflict_files(worktree: str) -> list[str]:
    try:
        result = _run_git(
            ["diff", "--name-only", "--diff-filter=U"], cwd=worktree
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return sorted(set(names))


def _rebase_range(
    worktree: str, *, onto: str, snapshot: str, head: str
) -> tuple[bool, str, list[str], str]:
    """在 integration worktree 里把 ``snapshot..head`` rebase 到 ``onto``。

    返回 ``(ok, rebased_head, conflict_files, stderr)``；失败时已 ``--abort``。
    """
    if _commit_count(worktree, snapshot, head) == 0:
        # 区间为空：重放到目标上就是目标自己（不产生新提交）。
        return True, onto, [], ""
    try:
        result = _run_git(
            ["rebase", "--onto", onto, snapshot, head], cwd=worktree
        )
    except (OSError, subprocess.SubprocessError) as exc:
        try:
            _run_git(["rebase", "--abort"], cwd=worktree)
        except (OSError, subprocess.SubprocessError):
            pass
        return False, "", [], f"{type(exc).__name__}"
    if result.returncode == 0:
        rebased = _rev_parse(worktree, "HEAD")
        if not rebased:
            return False, "", [], "rebased_head_unresolved"
        return True, rebased, [], ""
    conflicts = _conflict_files(worktree)
    try:
        _run_git(["rebase", "--abort"], cwd=worktree)
    except (OSError, subprocess.SubprocessError):
        pass
    stderr = (result.stderr or "").strip()[:400]
    return False, "", conflicts, stderr


def _fast_forward_target(repo: str, target_ref: str, new_commit: str, old_commit: str) -> bool:
    """CAS 更新目标分支 ref（只允许 fast-forward：new 必须是 old 的后代）。"""
    if new_commit == old_commit:
        return True
    try:
        result = _run_git(
            [
                "update-ref",
                f"refs/heads/{target_ref}",
                new_commit,
                old_commit,
            ],
            cwd=repo,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _compute_patch_digest(repo: str, snapshot: str, head: str) -> str:
    """与 handoff 同口径的 patch 摘要（``snapshot..head`` 的 git diff sha256）。"""
    try:
        result = subprocess.run(
            [
                "git",
                "-c",
                "core.autocrlf=false",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                "--binary",
                "--full-index",
                "--no-renames",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                snapshot,
                head,
            ],
            cwd=str(repo),
            env={
                **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                "GIT_TERMINAL_PROMPT": "0",
                "LC_ALL": "C",
            },
            capture_output=True,
            text=False,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return hashlib.sha256(result.stdout or b"").hexdigest()


# ═══════════════════════════════════════════════════════════════════════
# Post-rebase 验证
# ═══════════════════════════════════════════════════════════════════════


def _run_verify_commands(
    commands: Sequence[Sequence[str]], *, worktree: str, timeout_seconds: float
) -> tuple[bool, str, list[dict[str, Any]]]:
    """在 integration worktree 里顺序执行请求给的 verify 命令（shell=False）。"""
    child_env = branch_env.build_child_env([])
    summaries: list[dict[str, Any]] = []
    ok = True
    for index, argv in enumerate(commands):
        step = branch_env.run_step(
            f"verify[{index}]",
            argv,
            worktree=worktree,
            timeout_seconds=timeout_seconds,
            child_env=child_env,
        )
        summaries.append(step.to_dict())
        if step.status != "ok":
            ok = False
            break
    encoded = json.dumps(summaries, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ref = "commands:sha256:" + hashlib.sha256(encoded).hexdigest()[:32]
    return ok, ref, summaries


def _run_recipe_verify(
    recipe: branch_env.EnvRecipe, *, worktree: str
) -> tuple[bool, str, list[dict[str, Any]]]:
    """跑分支 ``env_recipe`` 的 verify 步骤（服务端声明，shell=False）。"""
    results, ok = branch_env.run_recipe_steps(
        recipe, worktree=worktree, steps=("verify",)
    )
    summaries = [item.to_dict() for item in results]
    encoded = json.dumps(summaries, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ref = (
        f"recipe:{recipe.ref}:sha256:"
        + hashlib.sha256(encoded).hexdigest()[:32]
    )
    return ok, ref, summaries


# ═══════════════════════════════════════════════════════════════════════
# 前置条件
# ═══════════════════════════════════════════════════════════════════════


def _require_accepted(
    conn: sqlite3.Connection,
    *,
    branch: Mapping[str, Any],
    acceptance_id: str,
    repo_root: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """校验 accepted 前置：acceptance task pass + accepted head/patch 与 handoff 一致。"""
    branch_id_s = str(branch.get("branch_id") or "")
    acceptance = store.get_acceptance(conn, acceptance_id)
    if acceptance is None:
        _raise(
            CODE_ACCEPTANCE_NOT_FOUND,
            f"acceptance={acceptance_id} 不存在",
            acceptance_id=acceptance_id,
            branch_id=branch_id_s,
        )
    handoff = store.get_handoff(conn, str(acceptance.get("delivery_id") or ""))
    if handoff is None or str(handoff.get("branch_id") or "") != branch_id_s:
        _raise(
            CODE_ACCEPTANCE_NOT_FOUND,
            f"acceptance={acceptance_id} 不属于 branch={branch_id_s}",
            acceptance_id=acceptance_id,
            branch_id=branch_id_s,
        )
    state = str(branch.get("state") or "")
    if state != "accepted":
        _raise(
            CODE_ACCEPTANCE_REQUIRED,
            f"branch={branch_id_s} 状态为 {state}，只有 accepted 才能合并",
            branch_id=branch_id_s,
            state=state,
            reason="branch_not_accepted",
        )
    if str(branch.get("acceptance_state") or "") != "accepted":
        _raise(
            CODE_ACCEPTANCE_REQUIRED,
            "分支 acceptance_state 不是 accepted",
            branch_id=branch_id_s,
            acceptance_state=str(branch.get("acceptance_state") or ""),
            reason="acceptance_not_accepted",
        )
    if (
        str(acceptance.get("state") or "") != "done"
        or str(acceptance.get("verdict") or "") != "pass"
    ):
        _raise(
            CODE_ACCEPTANCE_REQUIRED,
            "验收任务不是 pass 结论，不能合入",
            branch_id=branch_id_s,
            acceptance_id=acceptance_id,
            acceptance_state=str(acceptance.get("state") or ""),
            verdict=acceptance.get("verdict"),
            reason="verdict_not_pass",
        )
    handoff_head = str(handoff.get("head_commit") or "").strip()
    handoff_digest = str(handoff.get("patch_digest") or "").strip()
    snapshot = str(handoff.get("snapshot_commit") or "").strip()
    accepted_head = str(branch.get("accepted_head_commit") or "").strip()
    accepted_digest = str(branch.get("accepted_patch_digest") or "").strip()
    if not handoff_head or not handoff_digest or not snapshot:
        _raise(
            CODE_ACCEPTANCE_STALE,
            "handoff 缺少提交或摘要字段，验收已失效",
            branch_id=branch_id_s,
            reason="handoff_incomplete",
        )
    if accepted_head != handoff_head or accepted_digest != handoff_digest:
        _raise(
            CODE_ACCEPTANCE_STALE,
            "accepted_head / accepted_patch_digest 与当前 handoff 不一致，验收已失效",
            branch_id=branch_id_s,
            reason="acceptance_binding_mismatch",
            accepted_head_commit=accepted_head,
            handoff_head_commit=handoff_head,
        )
    branch_head = str(branch.get("head_commit") or "").strip()
    if branch_head and branch_head != handoff_head:
        _raise(
            CODE_ACCEPTANCE_STALE,
            "branch head_commit 已变化，验收结论失效",
            branch_id=branch_id_s,
            reason="branch_head_mismatch",
            head_commit_expected=handoff_head,
            head_commit_actual=branch_head,
        )
    worktree = str(branch.get("workspace_ref") or "").strip()
    if worktree and os.path.isdir(worktree):
        actual = workspace.current_head(worktree)
        if actual != handoff_head:
            _raise(
                CODE_ACCEPTANCE_STALE,
                "分支 worktree 当前提交已变化，验收结论失效",
                branch_id=branch_id_s,
                reason="worktree_head_mismatch",
                head_commit_expected=handoff_head,
                head_commit_actual=actual or None,
            )
    if not _is_ancestor(repo_root, snapshot, handoff_head):
        _raise(
            CODE_ACCEPTANCE_STALE,
            "handoff head_commit 不是 snapshot_commit 的后代，无法确定合并范围",
            branch_id=branch_id_s,
            reason="head_not_descendant",
        )
    computed = _compute_patch_digest(repo_root, snapshot, handoff_head)
    if not computed or computed != accepted_digest:
        _raise(
            CODE_ACCEPTANCE_STALE,
            "patch_digest 与当前提交区间不一致，验收结论失效",
            branch_id=branch_id_s,
            reason="patch_digest_mismatch",
            patch_digest_expected=accepted_digest,
            patch_digest_actual=computed or None,
        )
    return acceptance, handoff


# ═══════════════════════════════════════════════════════════════════════
# 主流程
# ═══════════════════════════════════════════════════════════════════════


def _result_payload(
    branch: Mapping[str, Any], merge: Mapping[str, Any], *, deduplicated: bool
) -> dict[str, Any]:
    return {
        "branch": branch,
        "branch_id": str(branch.get("branch_id") or ""),
        "merge": merge,
        "merge_id": str(merge.get("merge_id") or ""),
        "status": str(merge.get("status") or ""),
        "deduplicated": bool(deduplicated),
        "branch_state": str(branch.get("state") or ""),
    }


def _record_failure(
    conn: sqlite3.Connection,
    *,
    branch: Mapping[str, Any],
    status: str,
    target_ref: str,
    target_old_commit: str,
    pre_rebase_head: str,
    rebased_head: str = "",
    conflict_files: Sequence[str] = (),
    post_rebase_verify_ref: str = "",
    acceptance_id: str,
    actor_uid: str,
    actor_run_id: str,
    request_id: str,
    branch_state: str | None,
    now_ms: int,
    extra_payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """写失败 merge record（+ 可选分支状态迁移 + 事件），返回 record。"""
    branch_id_s = str(branch.get("branch_id") or "")
    stamp = int(now_ms)
    record = store.record_merge(
        conn,
        branch_id=branch_id_s,
        status=status,
        target_ref=target_ref,
        target_old_commit=target_old_commit,
        target_new_commit="",
        base_commit=str(branch.get("base_commit") or ""),
        pre_rebase_head=pre_rebase_head,
        rebased_head=rebased_head,
        conflict_files=conflict_files,
        post_rebase_verify_ref=post_rebase_verify_ref,
        acceptance_id=acceptance_id,
        actor_uid=actor_uid,
        request_id=request_id,
        now_ms=stamp,
        commit=False,
    )
    branch_after = dict(branch)
    if branch_state and branch_state != str(branch.get("state") or ""):
        try:
            branch_after = store.update_branch(
                conn,
                branch_id_s,
                expected_version=int(branch["version"]),
                state=branch_state,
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
    _append_event(
        conn,
        branch_id_s,
        _EVENT_BY_MERGE_STATUS.get(status, EVENT_BRANCH_MERGE_FAILED),
        actor_uid=actor_uid,
        payload={
            "branch_id": branch_id_s,
            "merge_id": record["merge_id"],
            "status": status,
            "target_ref": target_ref,
            "target_old_commit": target_old_commit,
            "pre_rebase_head": pre_rebase_head,
            "rebased_head": rebased_head,
            "conflict_files": list(conflict_files),
            "post_rebase_verify_ref": post_rebase_verify_ref,
            "acceptance_id": acceptance_id,
            "actor_run_id": actor_run_id,
            "request_id": request_id,
            "branch_state": str(branch_after.get("state") or ""),
            **dict(extra_payload or {}),
        },
        now_ms=stamp,
    )
    return {"branch": branch_after, "merge": record}


def _append_event(
    conn: sqlite3.Connection,
    branch_id: str,
    event_type: str,
    *,
    actor_uid: str,
    payload: Mapping[str, Any],
    now_ms: int,
) -> None:
    """``agent_events``：挂在该分支当前 / 最新 run 上（没有 run 时跳过）。"""
    run_id = ""
    branch = store.get_branch(conn, branch_id)
    if branch is not None:
        run_id = str(branch.get("current_run_id") or "").strip()
    if not run_id:
        runs = store.list_runs(conn, branch_id=branch_id, limit=1)
        if runs:
            run_id = str(runs[0].get("run_id") or "")
    if not run_id:
        return
    store.append_event(
        conn,
        run_id,
        event_type,
        actor_uid=actor_uid,
        payload=dict(payload),
        now_ms=int(now_ms),
        commit=False,
    )


def _raise_for_record(record: Mapping[str, Any], branch_after: Mapping[str, Any]) -> NoReturn:
    status = str(record.get("status") or "failed")
    _raise(
        _CODE_BY_MERGE_STATUS.get(status, CODE_MERGE_FAILED),
        f"merge {status}",
        branch_id=str(branch_after.get("branch_id") or ""),
        merge=record,
        merge_id=str(record.get("merge_id") or ""),
        status=status,
        conflict_files=list(record.get("conflict_files") or []),
        rebased_head=str(record.get("rebased_head") or ""),
        branch_state=str(branch_after.get("state") or ""),
    )


def merge_branch(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    branch_id: str,
    acceptance_id: str = "",
    request_id: str = "",
    actor_run_id: str = "",
    verify_commands: Any = None,
    verify_evidence: Any = None,
    verify_timeout_seconds: Any = None,
    workspace_root: str | None = None,
    recipes_path: str | None = None,
    now_ms: int,
) -> dict[str, Any]:
    """``POST /v1/agent-branches/{branchId}/merge`` 的主体（rebase 合回）。"""
    try:
        branch_early = acceptance_mod.resolve_branch(
            conn, viewer_uid=str(viewer_uid or ""), branch_id=branch_id
        )
    except acceptance_mod.AcceptanceError as exc:
        _raise(exc.code, exc.message, **dict(exc.details or {}))
    branch_id_s = str(branch_early["branch_id"])
    acceptance_id_s = _text_field(
        acceptance_id, "acceptance_id", required=True, max_len=200
    )
    request_text = _text_field(request_id, "request_id", required=False, max_len=MAX_REQUEST_ID_LEN)
    actor_text = _text_field(actor_run_id, "actor_run_id", required=False, max_len=200)
    commands = _parse_verify_commands(verify_commands)
    evidence = _parse_verify_evidence(verify_evidence)
    timeout_seconds = _parse_timeout(verify_timeout_seconds)
    uid = str(viewer_uid or "")

    # ── acceptance + handoff 归属（404 先于 403）──────────────────────────
    acceptance = store.get_acceptance(conn, acceptance_id_s)
    if acceptance is None:
        _raise(
            CODE_ACCEPTANCE_NOT_FOUND,
            f"acceptance={acceptance_id_s} 不存在",
            acceptance_id=acceptance_id_s,
            branch_id=branch_id_s,
        )
    handoff = store.get_handoff(conn, str(acceptance.get("delivery_id") or ""))
    if handoff is None or str(handoff.get("branch_id") or "") != branch_id_s:
        _raise(
            CODE_ACCEPTANCE_NOT_FOUND,
            f"acceptance={acceptance_id_s} 不属于 branch={branch_id_s}",
            acceptance_id=acceptance_id_s,
            branch_id=branch_id_s,
        )

    # ── 合并权限（403）：producer 一律拒绝 ───────────────────────────────
    producers = acceptance_mod.producer_run_ids(conn, branch_early)
    authorize_merge(
        conn,
        viewer_uid=uid,
        branch=branch_early,
        handoff=handoff,
        acceptance=acceptance,
        producers=producers,
        actor_run_id=actor_text,
    )

    # ── 幂等 1：同 request_id 返回同一 merge record ──────────────────────
    if request_text:
        existing = store.find_merge_by_request_id(conn, branch_id_s, request_text)
        if existing is not None:
            if str(existing.get("status") or "") == "applied":
                return _result_payload(branch_early, existing, deduplicated=True)
            branch_now = store.get_branch(conn, branch_id_s) or branch_early
            _raise_for_record(existing, branch_now)

    # ── 幂等 2：已 merged ⇒ 返回最近一条 applied 记录（不产生第二个提交）──
    if str(branch_early.get("state") or "") == "merged":
        applied = [
            item
            for item in store.list_merges(conn, branch_id_s)
            if str(item.get("status") or "") == "applied"
        ]
        if applied:
            return _result_payload(branch_early, applied[-1], deduplicated=True)
        _raise(
            CODE_ACCEPTANCE_REQUIRED,
            f"branch={branch_id_s} 已 merged 但没有 applied merge record",
            branch_id=branch_id_s,
            state="merged",
            reason="branch_not_accepted",
        )

    if str(branch_early.get("state") or "") != "accepted":
        _raise(
            CODE_ACCEPTANCE_REQUIRED,
            f"branch={branch_id_s} 状态为 {branch_early.get('state')}，只有 accepted 才能合并",
            branch_id=branch_id_s,
            state=str(branch_early.get("state") or ""),
            reason="branch_not_accepted",
        )

    # ── 仓库 / 前置条件 ──────────────────────────────────────────────────
    try:
        project_path = workspace.resolve_project_repo(conn, branch_early.get("project_id"))
        repo_root = workspace.git_repo_root(project_path)
    except workspace.WorkspaceError as exc:
        _raise(exc.code, exc.message, **dict(exc.details or {}))

    _, handoff_row = _require_accepted(
        conn,
        branch=branch_early,
        acceptance_id=acceptance_id_s,
        repo_root=repo_root,
    )
    branch = branch_early
    pre_rebase_head = str(handoff_row.get("head_commit") or "").strip()
    snapshot = str(handoff_row.get("snapshot_commit") or "").strip()
    stamp = int(now_ms)

    # ── 目标分支 ────────────────────────────────────────────────────────
    target_ref = resolve_target_ref(repo_root, str(branch.get("merge_target_ref") or ""))
    target_old = _rev_parse(repo_root, f"refs/heads/{target_ref}")
    if not target_old:
        _raise(
            CODE_MERGE_FAILED,
            f"目标分支 {target_ref} 的 head 无法解析",
            branch_id=branch_id_s,
            target_ref=target_ref,
            reason="target_ref_unresolved",
        )

    # ── 目标已包含分支 head ⇒ 幂等（不再产生第二个提交）──────────────────
    if _is_ancestor(repo_root, pre_rebase_head, target_old):
        existing_applied = [
            item
            for item in store.list_merges(conn, branch_id_s)
            if str(item.get("status") or "") == "applied"
        ]
        if existing_applied:
            return _result_payload(branch, existing_applied[-1], deduplicated=True)
        record = store.record_merge(
            conn,
            branch_id=branch_id_s,
            status="applied",
            target_ref=target_ref,
            target_old_commit=target_old,
            target_new_commit=target_old,
            base_commit=str(branch.get("base_commit") or ""),
            pre_rebase_head=pre_rebase_head,
            rebased_head=pre_rebase_head,
            post_rebase_verify_ref="already_contained",
            acceptance_id=acceptance_id_s,
            actor_uid=uid,
            request_id=request_text,
            now_ms=stamp,
            commit=False,
        )
        branch_after = _mark_merged(
            conn,
            branch,
            target_ref=target_ref,
            merged_head=pre_rebase_head,
            now_ms=stamp,
        )
        _append_event(
            conn,
            branch_id_s,
            EVENT_BRANCH_MERGED,
            actor_uid=uid,
            payload={
                "branch_id": branch_id_s,
                "merge_id": record["merge_id"],
                "status": "applied",
                "target_ref": target_ref,
                "target_old_commit": target_old,
                "target_new_commit": target_old,
                "pre_rebase_head": pre_rebase_head,
                "rebased_head": pre_rebase_head,
                "post_rebase_verify_ref": "already_contained",
                "acceptance_id": acceptance_id_s,
                "actor_run_id": actor_text,
                "request_id": request_text,
                "already_contained": True,
                "branch_state": str(branch_after.get("state") or ""),
            },
            now_ms=stamp,
        )
        return _result_payload(branch_after, record, deduplicated=True)

    # ── integration worktree + rebase（失败/冲突一律清理，目标不变）────────
    worktree = _create_integration_worktree(
        repo_root, target_old, workspace_root=workspace_root, branch_id=branch_id_s
    )
    try:
        ok, rebased_head, conflicts, stderr = _rebase_range(
            worktree,
            onto=target_old,
            snapshot=snapshot,
            head=pre_rebase_head,
        )
        if not ok:
            if conflicts:
                outcome = _record_failure(
                    conn,
                    branch=branch,
                    status="conflict",
                    target_ref=target_ref,
                    target_old_commit=target_old,
                    pre_rebase_head=pre_rebase_head,
                    rebased_head="",
                    conflict_files=conflicts,
                    acceptance_id=acceptance_id_s,
                    actor_uid=uid,
                    actor_run_id=actor_text,
                    request_id=request_text,
                    branch_state="conflicted",
                    now_ms=stamp,
                    extra_payload={"stderr": stderr},
                )
            else:
                outcome = _record_failure(
                    conn,
                    branch=branch,
                    status="failed",
                    target_ref=target_ref,
                    target_old_commit=target_old,
                    pre_rebase_head=pre_rebase_head,
                    acceptance_id=acceptance_id_s,
                    actor_uid=uid,
                    actor_run_id=actor_text,
                    request_id=request_text,
                    branch_state=None,
                    now_ms=stamp,
                    extra_payload={"stderr": stderr, "reason": "rebase_failed"},
                )
            _raise_for_record(outcome["merge"], outcome["branch"])

        # ── post-rebase 验证（目标在验收后移动过时）────────────────────
        post_rebase_verify_ref = ""
        verify_info: dict[str, Any] = {}
        target_moved = target_old != str(branch.get("base_commit") or "")
        if target_moved:
            mode = project_rebase_revalidation(conn, str(branch.get("project_id") or ""))
            if mode == project_store.REBASE_REVALIDATION_OFF:
                post_rebase_verify_ref = "waived:rebase_revalidation=off"
                verify_info = {"revalidation": "waived", "policy": mode}
            else:
                passed = False
                verify_ref = ""
                reason = "verification_not_provided"
                if commands:
                    passed, verify_ref, summaries = _run_verify_commands(
                        commands, worktree=worktree, timeout_seconds=timeout_seconds
                    )
                    verify_info = {
                        "revalidation": "commands",
                        "steps": summaries,
                        "passed": passed,
                    }
                    reason = "verify_command_failed" if not passed else ""
                elif str(branch.get("env_recipe_ref") or "").strip():
                    recipe, err = branch_env.branch_recipe(branch, recipes_path=recipes_path)
                    if err is not None or recipe is None:
                        verify_info = {
                            "revalidation": "recipe",
                            "error": err.code if err is not None else "recipe_missing",
                        }
                        reason = "env_recipe_unavailable"
                    elif not recipe.verify:
                        verify_info = {
                            "revalidation": "recipe",
                            "recipe_ref": recipe.ref,
                            "error": "verify_step_missing",
                        }
                        reason = "env_recipe_verify_missing"
                    else:
                        passed, verify_ref, summaries = _run_recipe_verify(
                            recipe, worktree=worktree
                        )
                        verify_info = {
                            "revalidation": "recipe",
                            "recipe_ref": recipe.ref,
                            "steps": summaries,
                            "passed": passed,
                        }
                        reason = "verify_command_failed" if not passed else ""
                elif evidence and _evidence_proves_pass(evidence):
                    passed = True
                    verify_ref = _evidence_ref(evidence)
                    verify_info = {
                        "revalidation": "evidence",
                        "ref": verify_ref,
                        "passed": True,
                    }
                if not passed:
                    outcome = _record_failure(
                        conn,
                        branch=branch,
                        status="revalidation_required",
                        target_ref=target_ref,
                        target_old_commit=target_old,
                        pre_rebase_head=pre_rebase_head,
                        rebased_head=rebased_head,
                        post_rebase_verify_ref="",
                        acceptance_id=acceptance_id_s,
                        actor_uid=uid,
                        actor_run_id=actor_text,
                        request_id=request_text,
                        branch_state="changes_requested",
                        now_ms=stamp,
                        extra_payload={
                            "reason": reason,
                            "revalidation": mode,
                            "verify": verify_info,
                        },
                    )
                    _raise_for_record(outcome["merge"], outcome["branch"])
                post_rebase_verify_ref = verify_ref
                verify_info["policy"] = mode

        # ── fast-forward 目标分支（CAS；失败 ⇒ 中止，目标不变）───────────
        if not _fast_forward_target(repo_root, target_ref, rebased_head, target_old):
            outcome = _record_failure(
                conn,
                branch=branch,
                status="failed",
                target_ref=target_ref,
                target_old_commit=target_old,
                pre_rebase_head=pre_rebase_head,
                rebased_head=rebased_head,
                acceptance_id=acceptance_id_s,
                actor_uid=uid,
                actor_run_id=actor_text,
                request_id=request_text,
                branch_state=None,
                now_ms=stamp,
                extra_payload={"reason": "target_ref_cas_failed"},
            )
            _raise_for_record(outcome["merge"], outcome["branch"])

        # ── 落库：merge record + 分支 merged + 事件 ──────────────────────
        record = store.record_merge(
            conn,
            branch_id=branch_id_s,
            status="applied",
            target_ref=target_ref,
            target_old_commit=target_old,
            target_new_commit=rebased_head,
            base_commit=str(branch.get("base_commit") or ""),
            pre_rebase_head=pre_rebase_head,
            rebased_head=rebased_head,
            post_rebase_verify_ref=post_rebase_verify_ref,
            acceptance_id=acceptance_id_s,
            actor_uid=uid,
            request_id=request_text,
            now_ms=stamp,
            commit=False,
        )
        branch_after = _mark_merged(
            conn,
            branch,
            target_ref=target_ref,
            merged_head=rebased_head,
            now_ms=stamp,
        )
        _append_event(
            conn,
            branch_id_s,
            EVENT_BRANCH_MERGED,
            actor_uid=uid,
            payload={
                "branch_id": branch_id_s,
                "merge_id": record["merge_id"],
                "status": "applied",
                "target_ref": target_ref,
                "target_old_commit": target_old,
                "target_new_commit": rebased_head,
                "pre_rebase_head": pre_rebase_head,
                "rebased_head": rebased_head,
                "post_rebase_verify_ref": post_rebase_verify_ref,
                "acceptance_id": acceptance_id_s,
                "actor_run_id": actor_text,
                "request_id": request_text,
                "target_moved": target_moved,
                "verify": verify_info,
                "branch_state": str(branch_after.get("state") or ""),
            },
            now_ms=stamp,
        )
        return _result_payload(branch_after, record, deduplicated=False)
    finally:
        _cleanup_worktree(repo_root, worktree)


def _mark_merged(
    conn: sqlite3.Connection,
    branch: Mapping[str, Any],
    *,
    target_ref: str,
    merged_head: str,
    now_ms: int,
) -> dict[str, Any]:
    """分支转 ``merged``（终态）：写 ``merged_head_commit`` / ``merge_target_ref``。"""
    branch_id_s = str(branch.get("branch_id") or "")
    try:
        return store.update_branch(
            conn,
            branch_id_s,
            expected_version=int(branch["version"]),
            state="merged",
            merged_head_commit=merged_head,
            merge_target_ref=target_ref,
            now_ms=int(now_ms),
            commit=False,
        )
    except store.VersionConflict:
        _raise(
            CODE_VERSION_CONFLICT,
            "branch 版本冲突（并发修改）；请重读后重试",
            branch_id=branch_id_s,
            reason="branch_version_conflict",
        )


__all__ = [
    "CODE_ACCEPTANCE_NOT_FOUND",
    "CODE_ACCEPTANCE_REQUIRED",
    "CODE_ACCEPTANCE_STALE",
    "CODE_AGENT_BRANCH_NOT_FOUND",
    "CODE_AGENT_RUN_NOT_FOUND",
    "CODE_INVALID_ARGUMENT",
    "CODE_MERGE_CONFLICT",
    "CODE_MERGE_FAILED",
    "CODE_MERGE_NOT_ALLOWED",
    "CODE_REVALIDATION_REQUIRED",
    "CODE_VERSION_CONFLICT",
    "DEFAULT_VERIFY_TIMEOUT_SECONDS",
    "EVENT_BRANCH_MERGED",
    "EVENT_BRANCH_MERGE_CONFLICT",
    "EVENT_BRANCH_MERGE_FAILED",
    "EVENT_BRANCH_MERGE_REVALIDATION_REQUIRED",
    "MergeError",
    "authorize_merge",
    "grant_allows_merge",
    "merge_branch",
    "project_rebase_revalidation",
    "resolve_target_ref",
]
