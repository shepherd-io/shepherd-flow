"""子智能体分支 · workspace 层（0.3.0 · S2b2）：file_scope + Git 快照 + worktree。

Design: docs/design/agent-branches.md §10
Contract: docs/contracts/api-v1.yaml（``/v1/agent-branches`` 创建 / ``AgentBranch``）

职责边界（S2b2）：

- **file_scope 归一化与冲突判定**（纯函数 + 只读查询）：
  - 只接受 POSIX 相对路径；拒绝绝对路径、``..`` 段、反斜杠 / NUL / 空项；
    带 ``repo_root`` 时再判符号链接逃逸（``realpath`` 必须仍在仓库根内）。
  - 空 scope = 独占整个项目：与任何活动分支（含另一个空 scope）都重叠。
  - 冲突查询只看**活动分支**（``state`` 非 ``merged`` / ``discarded``）；
    ``merged`` / ``discarded`` 之后不再占用写 scope。
  - 只读角色（``reviewer`` / ``merger`` / ``researcher``）不占写 scope；
    未知角色按「写角色」处理（fail closed）。
- **Git 操作**（一律子进程参数数组，``shell=False``，不接受任意命令字符串）：
  - 能力探测：``git worktree list --porcelain``；失败 ⇒ ``git_worktree_unsupported``
    （不做共享目录 / 复制目录降级）。
  - **快照提交**：用**临时 index**（``GIT_INDEX_FILE`` 指到临时目录）``read-tree``
    → ``add -A`` → ``write-tree`` → ``commit-tree``；**绝不修改源仓库的真实
    index 与工作区**，也不移动任何 ref。快照包含已跟踪改动 + 未跟踪（未被
    ``.gitignore`` 忽略的）文件；合并范围后续固定为 ``snapshot_commit..head_commit``。
  - **worktree**：``git worktree add -b agent-branch/<branch_id> <path> <snapshot>``，
    唯一路径在 workspace 根的 ``agent-branches/<branch_id>``；失败清理半成品。
- **不做**：env recipe / env_fingerprint / drift（S2b3）、handoff、rebase 合并、
  discard 终态（S2e）、状态机迁移（分支终态流转后续卡）。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NoReturn

from shepherd import paths
from shepherd.flow import _sqlite_guard as guard

# ── 稳定错误码（与 flow/commands.py / api/errors.py 同一字面量）──────────────

CODE_FILE_SCOPE_INVALID = "file_scope_invalid"
CODE_FILE_SCOPE_ABSOLUTE_PATH = "file_scope_absolute_path"
CODE_FILE_SCOPE_TRAVERSAL = "file_scope_path_traversal"
CODE_FILE_SCOPE_SYMLINK_ESCAPE = "file_scope_symlink_escape"
CODE_FILE_SCOPE_CONFLICT = "file_scope_conflict"
CODE_GIT_WORKTREE_UNSUPPORTED = "git_worktree_unsupported"
CODE_WORKSPACE_MODE_NOT_ENGINEERING = "workspace_mode_not_engineering"
CODE_NOT_GIT_REPOSITORY = "agent_branch_not_git_repository"
CODE_BASE_COMMIT_INVALID = "agent_branch_base_commit_invalid"
CODE_SNAPSHOT_FAILED = "agent_branch_snapshot_failed"
CODE_WORKSPACE_FAILED = "agent_branch_workspace_failed"

# ── 策略常量 ──────────────────────────────────────────────────────────────

#: 分支终态：进入后不再占用写 scope（``merged`` / ``discarded``）。
BRANCH_TERMINAL_STATES: tuple[str, ...] = ("merged", "discarded")
#: 只读角色：claim 时不做写 scope 占用判定（不阻塞、也不被阻塞）。
READ_ONLY_ROLES: frozenset[str] = frozenset({"reviewer", "merger", "researcher"})
#: worktree 检出分支名前缀（唯一 = ``<prefix><branch_id>``）。
WORKTREE_BRANCH_PREFIX = "agent-branch/"
#: Git 可执行文件名（不在代码里拼 shell 命令）。
GIT_BIN = "git"
#: Git 子进程超时（秒）——避免仓库异常时把请求线程挂死。
GIT_TIMEOUT_SECONDS = 60.0


@dataclass(frozen=True)
class WorkspaceError(ValueError):
    """workspace 判定失败（``code`` 是稳定错误码；``details`` 进错误信封 details）。"""

    code: str
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - 仅调试可读
        return f"{self.code}: {self.message or self.code}"


def _fail(code: str, message: str = "", **details: Any) -> NoReturn:
    raise WorkspaceError(code, message or code, dict(details))


# ═══════════════════════════════════════════════════════════════════════
# file_scope：归一化 / 重叠判定 / 冲突查询
# ═══════════════════════════════════════════════════════════════════════


def _require_no_symlink_escape(repo_root: str, rel_path: str) -> None:
    """词法已合法；再判 ``realpath`` 是否仍在仓库根内（符号链接逃逸）。"""
    root_real = os.path.realpath(repo_root)
    candidate = os.path.realpath(os.path.join(root_real, rel_path))
    if candidate != root_real and not candidate.startswith(root_real + os.sep):
        _fail(
            CODE_FILE_SCOPE_SYMLINK_ESCAPE,
            "file_scope 路径经符号链接逃逸出仓库根",
            path=rel_path,
        )


def normalize_file_scope(raw: Any, *, repo_root: str | None = None) -> list[str]:
    """归一化 ``file_scope`` 为去重、排序后的 POSIX 相对路径列表。

    - ``None`` / 空列表 ⇒ ``[]``（独占整个项目的写 scope）。
    - 拒绝：非数组 / 非字符串项 / 空项 / NUL / 反斜杠 / 绝对路径 / ``..`` /
      只指向项目根的 ``.``；非法输入一律 **fail closed**（抛 :class:`WorkspaceError`）。
    - 给了 ``repo_root`` 时，任一已存在前缀经符号链接解析后跑出仓库根 ⇒ 拒绝。
    """
    if raw is None:
        return []
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Iterable):
        _fail(CODE_FILE_SCOPE_INVALID, "file_scope 必须是相对路径字符串数组")
    normalized: list[str] = []
    for index, item in enumerate(raw):
        if not isinstance(item, str):
            _fail(CODE_FILE_SCOPE_INVALID, "file_scope 项必须是字符串", index=index)
        text = item.strip()
        if not text or "\x00" in text:
            _fail(CODE_FILE_SCOPE_INVALID, "file_scope 项不能为空或含 NUL", index=index)
        if "\\" in text:
            _fail(
                CODE_FILE_SCOPE_ABSOLUTE_PATH,
                "file_scope 只接受 POSIX 相对路径（拒绝反斜杠 / 盘符）",
                index=index,
                path=text,
            )
        if text.startswith("/") or (
            len(text) >= 2 and text[1] == ":" and text[0].isalpha()
        ):
            _fail(
                CODE_FILE_SCOPE_ABSOLUTE_PATH,
                "file_scope 拒绝绝对路径",
                index=index,
                path=text,
            )
        parts: list[str] = []
        for segment in text.split("/"):
            if segment in ("", "."):
                continue
            if segment == "..":
                _fail(
                    CODE_FILE_SCOPE_TRAVERSAL,
                    "file_scope 拒绝 .. 路径穿越",
                    index=index,
                    path=text,
                )
            parts.append(segment)
        if not parts:
            _fail(
                CODE_FILE_SCOPE_INVALID,
                "file_scope 项不能指向项目根（整个项目用空 scope 表示）",
                index=index,
                path=text,
            )
        relative = "/".join(parts)
        if repo_root:
            _require_no_symlink_escape(repo_root, relative)
        normalized.append(relative)
    return sorted(set(normalized))


def paths_overlap(left: str, right: str) -> bool:
    """两条相对路径是否重叠（相等，或一条是另一条的祖先目录）。"""
    return (
        left == right
        or right.startswith(left + "/")
        or left.startswith(right + "/")
    )


def file_scopes_overlap(
    scope_a: Iterable[str] | None, scope_b: Iterable[str] | None
) -> bool:
    """两个写 scope 是否重叠。空 scope = 独占整个项目 ⇒ 与任何 scope 都重叠。"""
    left = [str(item) for item in (scope_a or []) if str(item)]
    right = [str(item) for item in (scope_b or []) if str(item)]
    if not left or not right:
        return True
    return any(paths_overlap(a, b) for a in left for b in right)


def branch_occupies_scope(branch: Mapping[str, Any] | None) -> bool:
    """活动分支（``state`` 非终态）占用写 scope；``merged`` / ``discarded`` 释放。"""
    if not branch:
        return False
    state = str(branch.get("state") or "open").strip() or "open"
    return state not in BRANCH_TERMINAL_STATES


def run_occupies_write_scope(role: Any) -> bool:
    """写角色占写 scope；只读角色（reviewer / merger / researcher）不占。"""
    normalized = str(role or "").strip().lower() or "executor"
    return normalized not in READ_ONLY_ROLES


def active_scope_branches(
    conn: Any, *, project_id: str, exclude_branch_id: str | None = None
) -> list[dict[str, Any]]:
    """同项目仍在占用写 scope 的分支（``state`` 非终态），按 branch_id 排序。"""
    project_s = str(project_id or "").strip()
    if not project_s or not guard.has_table(conn, "agent_branches"):
        return []
    placeholders = ",".join("?" for _ in BRANCH_TERMINAL_STATES)
    rows = conn.execute(
        "SELECT branch_id, name, state, file_scope_json, workspace_ref"
        " FROM agent_branches"
        f" WHERE project_id = ? AND state NOT IN ({placeholders})",
        (project_s, *BRANCH_TERMINAL_STATES),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        branch_id = str(row["branch_id"])
        if exclude_branch_id and branch_id == str(exclude_branch_id):
            continue
        scope = guard.loads(row["file_scope_json"], [])
        out.append(
            {
                "branch_id": branch_id,
                "name": str(row["name"] or ""),
                "state": str(row["state"] or ""),
                "file_scope": scope if isinstance(scope, list) else [],
                "workspace_ref": str(row["workspace_ref"] or ""),
            }
        )
    out.sort(key=lambda item: item["branch_id"])
    return out


def find_scope_conflicts(
    conn: Any,
    *,
    project_id: str,
    file_scope: Iterable[str] | None,
    exclude_branch_id: str | None = None,
) -> list[dict[str, Any]]:
    """同项目活动分支中与 ``file_scope`` 重叠的分支（含空 scope 独占）。

    ``merged`` / ``discarded`` 不参与（释放判定）；自身分支由 ``exclude_branch_id`` 排除。
    """
    conflicts: list[dict[str, Any]] = []
    for other in active_scope_branches(
        conn, project_id=project_id, exclude_branch_id=exclude_branch_id
    ):
        if file_scopes_overlap(file_scope, other["file_scope"]):
            conflicts.append(other)
    return conflicts


# ═══════════════════════════════════════════════════════════════════════
# Git：子进程执行（shell=False） / 探测 / 快照 / worktree
# ═══════════════════════════════════════════════════════════════════════


def _run_git(
    args: Sequence[str],
    *,
    cwd: str,
    env: Mapping[str, str] | None = None,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """执行一条 git 命令（参数数组，不经过 shell）。继承环境里的 ``GIT_*`` 一律剥掉。"""
    full_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    full_env["GIT_TERMINAL_PROMPT"] = "0"
    full_env["LC_ALL"] = "C"
    if env:
        full_env.update({str(key): str(value) for key, value in env.items()})
    return subprocess.run(
        [GIT_BIN, *[str(arg) for arg in args]],
        cwd=str(cwd),
        env=full_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def probe_worktree(repo: str) -> bool:
    """探测 ``git worktree`` 能力（子命令可用即视为支持）。"""
    try:
        result = _run_git(["worktree", "list", "--porcelain"], cwd=repo)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def resolve_project_repo(conn: Any, project_id: Any) -> str:
    """项目 → 工程路径（primary 优先）。非工程项目 / 无路径 ⇒ 明确拒绝。"""
    pid = str(project_id or "").strip()
    if not pid:
        _fail(CODE_WORKSPACE_MODE_NOT_ENGINEERING, "project_id_required", field="project_id")
    if not guard.has_table(conn, "projects"):
        _fail("project_not_found", f"project={pid}")
    row = conn.execute(
        "SELECT * FROM projects WHERE id = ? LIMIT 1", (pid,)
    ).fetchone()
    if row is None:
        _fail("project_not_found", f"project={pid}", project_id=pid)
    columns = guard.table_columns(conn, "projects")
    mode = (
        str(row["workspace_mode"] or "").strip()
        if "workspace_mode" in columns and row["workspace_mode"] is not None
        else "integrated"
    ) or "integrated"
    if mode != "integrated":
        _fail(
            CODE_WORKSPACE_MODE_NOT_ENGINEERING,
            "项目是管理型（workspace_mode=none），不创建工程分支",
            project_id=pid,
            workspace_mode=mode,
        )
    if not guard.has_table(conn, "project_paths"):
        _fail(
            CODE_WORKSPACE_MODE_NOT_ENGINEERING,
            "项目没有工程路径（先挂 primary 路径）",
            project_id=pid,
        )
    path_row = conn.execute(
        "SELECT path FROM project_paths WHERE project_id = ?"
        " ORDER BY CASE role WHEN 'primary' THEN 0 ELSE 1 END, id LIMIT 1",
        (pid,),
    ).fetchone()
    path = str(path_row["path"] or "") if path_row is not None else ""
    if not path or not os.path.isdir(path):
        _fail(
            CODE_WORKSPACE_MODE_NOT_ENGINEERING,
            "项目没有可用的工程路径",
            project_id=pid,
            path=path,
        )
    return path


def git_repo_root(path: str) -> str:
    """工程路径 → Git 仓库根（``rev-parse --show-toplevel``）；不是仓库 ⇒ 拒绝。"""
    try:
        result = _run_git(["rev-parse", "--show-toplevel"], cwd=path)
    except (OSError, subprocess.SubprocessError) as exc:
        _fail(CODE_NOT_GIT_REPOSITORY, f"git 不可用: {type(exc).__name__}", path=path)
    if result.returncode != 0 or not result.stdout.strip():
        _fail(CODE_NOT_GIT_REPOSITORY, "项目工程路径不是 Git 仓库", path=path)
    return os.path.realpath(result.stdout.strip())


def resolve_base_commit(repo: str, requested: str = "") -> str:
    """解析 ``base_commit``：缺省 = HEAD；显式给则必须能解析成 commit。"""
    raw = str(requested or "").strip()
    if raw:
        if raw.startswith("-") or any(ch.isspace() for ch in raw) or "\x00" in raw:
            _fail(
                CODE_BASE_COMMIT_INVALID,
                "base_commit 非法",
                base_commit=raw,
            )
        target = f"{raw}^{{commit}}"
    else:
        target = "HEAD^{commit}"
    try:
        result = _run_git(["rev-parse", "--verify", target], cwd=repo)
    except (OSError, subprocess.SubprocessError) as exc:
        _fail(CODE_BASE_COMMIT_INVALID, f"git 不可用: {type(exc).__name__}")
    commit = result.stdout.strip()
    if result.returncode != 0 or not commit:
        _fail(
            CODE_BASE_COMMIT_INVALID,
            "base_commit 不是有效的 commit" if raw else "仓库没有 HEAD（还没有提交）",
            base_commit=raw,
        )
    return commit


def create_snapshot_commit(repo: str, base_commit: str) -> str:
    """用临时 index 生成快照提交，**不触碰源仓库真实 index / 工作区**。

    步骤（全部在 ``GIT_INDEX_FILE=<tmp>/index`` 作用域内）：
    ``read-tree <base_commit>`` → ``add -A -- .`` → ``write-tree`` →
    ``commit-tree <tree> -p <base_commit>``。
    返回快照提交 sha（只写对象库与临时 index；不改任何 ref）。
    """
    with tempfile.TemporaryDirectory(prefix="shepherd-branch-snapshot-") as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        try:
            for args in (
                ["read-tree", base_commit],
                ["add", "-A", "--", "."],
                ["write-tree"],
            ):
                result = _run_git(args, cwd=repo, env=env)
                if result.returncode != 0:
                    _fail(
                        CODE_SNAPSHOT_FAILED,
                        f"git {args[0]} 失败",
                        step=args[0],
                        stderr=(result.stderr or "").strip()[:400],
                    )
            tree = result.stdout.strip()
            if not tree:
                _fail(CODE_SNAPSHOT_FAILED, "git write-tree 返回空 tree")
            author = {
                "GIT_AUTHOR_NAME": "Shepherd Snapshot",
                "GIT_AUTHOR_EMAIL": "shepherd-snapshot@localhost",
                "GIT_COMMITTER_NAME": "Shepherd Snapshot",
                "GIT_COMMITTER_EMAIL": "shepherd-snapshot@localhost",
            }
            commit_env = dict(env)
            commit_env.update(author)
            commit = _run_git(
                [
                    "commit-tree",
                    tree,
                    "-p",
                    base_commit,
                    "-m",
                    "shepherd: branch snapshot",
                ],
                cwd=repo,
                env=commit_env,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _fail(CODE_SNAPSHOT_FAILED, f"git 执行失败: {type(exc).__name__}")
        if commit.returncode != 0:
            _fail(
                CODE_SNAPSHOT_FAILED,
                "git commit-tree 失败",
                step="commit-tree",
                stderr=(commit.stderr or "").strip()[:400],
            )
        sha = commit.stdout.strip()
        if not sha:
            _fail(CODE_SNAPSHOT_FAILED, "git commit-tree 返回空提交")
        return sha


def current_head(repo: str) -> str:
    """读取工作树当前 HEAD commit（``rev-parse HEAD``）；失败 ⇒ 空串。"""
    try:
        result = _run_git(["rev-parse", "HEAD"], cwd=repo)
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def default_workspace_root() -> str:
    """分支 worktree 根目录（``<workspace>/agent-branches``）。"""
    return os.path.join(paths.get_workspace_path(), "agent-branches")


def worktree_branch_name(branch_id: str) -> str:
    """分支检出用的 git 分支名（唯一 = 前缀 + branch_id）。"""
    return f"{WORKTREE_BRANCH_PREFIX}{str(branch_id).strip()}"


def worktree_path_for(branch_id: str, *, workspace_root: str | None = None) -> str:
    root = workspace_root or default_workspace_root()
    return os.path.join(os.path.abspath(root), str(branch_id))


def remove_worktree(
    repo: str,
    worktree_path: str,
    *,
    branch_id: str | None = None,
) -> None:
    """清理半成品 worktree（失败路径；尽量不抛）。"""
    try:
        _run_git(["worktree", "remove", "--force", worktree_path], cwd=repo)
    except (OSError, subprocess.SubprocessError):
        pass
    if branch_id:
        try:
            _run_git(["branch", "-D", worktree_branch_name(branch_id)], cwd=repo)
        except (OSError, subprocess.SubprocessError):
            pass
    shutil.rmtree(worktree_path, ignore_errors=True)
    try:
        _run_git(["worktree", "prune"], cwd=repo)
    except (OSError, subprocess.SubprocessError):
        pass


def create_worktree(
    repo: str,
    branch_id: str,
    snapshot_commit: str,
    *,
    workspace_root: str | None = None,
) -> str:
    """创建独立 worktree（分支从 ``snapshot_commit`` 起步），返回 worktree 路径。"""
    path = worktree_path_for(branch_id, workspace_root=workspace_root)
    if os.path.exists(path):
        _fail(
            CODE_WORKSPACE_FAILED,
            "worktree 路径已存在（唯一路径约束）",
            branch_id=branch_id,
            workspace_ref=path,
        )
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except OSError as exc:
        _fail(
            CODE_WORKSPACE_FAILED,
            f"无法创建 worktree 根目录: {type(exc).__name__}",
            branch_id=branch_id,
        )
    try:
        result = _run_git(
            [
                "worktree",
                "add",
                "-b",
                worktree_branch_name(branch_id),
                path,
                snapshot_commit,
            ],
            cwd=repo,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        remove_worktree(repo, path, branch_id=branch_id)
        _fail(
            CODE_WORKSPACE_FAILED,
            f"git worktree add 执行失败: {type(exc).__name__}",
            branch_id=branch_id,
        )
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()[:400]
        remove_worktree(repo, path, branch_id=branch_id)
        _fail(
            CODE_WORKSPACE_FAILED,
            "git worktree add 失败",
            branch_id=branch_id,
            stderr=stderr,
        )
    head = _run_git(["rev-parse", "HEAD"], cwd=path)
    if head.returncode != 0 or head.stdout.strip() != snapshot_commit:
        remove_worktree(repo, path, branch_id=branch_id)
        _fail(
            CODE_WORKSPACE_FAILED,
            "worktree HEAD 与 snapshot_commit 不一致",
            branch_id=branch_id,
        )
    return os.path.realpath(path)
