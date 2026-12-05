"""项目知识库脚手架 · Project KB scaffold — 一键为项目建独立知识库.

设计依据 · Design: ``docs/design/project-kb-scaffold.md``
上游数据层 · Upstream: ``flow/project_store.py``（``project_kb`` 单值绑定）

一次成功的创建 = 四件事，缺一不可：

  1. 目录 ``$SHEPHERD_HOME/projects/<project_id>/knowledge/``（项目与智能体同级，
     一个项目一处）；
  2. **独立** git 仓库（``git init`` + 首次 commit）—— 知识库不是父仓库的一部分；
  3. 脚手架：``PROJECT.md`` / ``facts.yaml`` / ``views/`` / ``decisions/`` /
     ``pitfalls/`` / ``issues/`` / ``glossary.md`` / ``templates/`` / ``inbox/``；
  4. ``project_kb`` 绑定（``repo_path`` = 绝对路径），读侧据此判断「有没有库」。

三条不变量（落在代码里，不靠调用方自觉）:

  * **不自动创建**：``confirmed=True`` 是显式入参 —— 目录与 git 仓库是有副作用的
    操作，必须先问人；未确认时抛 :class:`KbConfirmationRequired` 且**零副作用**。
  * **幂等**：重复调用只补缺失的文件（``O_CREAT|O_EXCL``，绝不覆盖已有内容），
    已经是 git 仓库就不再 init，没有新文件就不 commit。
  * **失败回滚**：本次创建的**目录 / 文件 / 父仓库 ``.gitignore`` 改动**全部撤回；
    调用前就存在的内容一个都不动。

边界（**不做** · Out of scope）:

  * 不建项目（项目不存在 ⇒ 报错，不静默补 ``projects`` 行）；
  * 不检索 / 不加载（C8 ``knowledge/search.py``）；
  * 不处理 inbox 提交与整理（C9）；
  * 不推 remote（``git_remote`` 只登记到 ``project_kb``，推送是人的决定）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .. import paths
from ..flow import project_store
from ..flow import projects as _projects
from ..locales import LocaleManager

# ── 常量 · Constants ────────────────────────────────────────────────

#: 项目目录根下的目录名（``$SHEPHERD_HOME/projects``）。`paths` 是唯一出口。
PROJECTS_DIRNAME = "projects"
#: 知识库目录名（项目目录下）· Knowledge-base dir under the project dir.
KNOWLEDGE_DIRNAME = "knowledge"

#: 未建库时的回执文案 key（en.yaml / zh.yaml 双基准）。
MISSING_NOTICE_KEY = "knowledge.missing_notice"

#: 父仓库忽略行（相对父仓库根；实际按 ``<projects 相对路径>/*/knowledge/`` 计算）。
GITIGNORE_KNOWLEDGE_GLOB = "*/knowledge/"

#: 知识库仓库首次 commit 的身份：与宿主机用户全局配置解耦，任何机器上都能提交。
#: （知识库是独立仓库，不属于代码库的提交者约束。）
_GIT_AUTHOR_NAME = "Shepherd KB"
_GIT_AUTHOR_EMAIL = "shepherd-kb@shepherd.local"

#: 子进程 git 的超时（秒）。本地操作，超时即视为环境异常。
_GIT_TIMEOUT = 60


class ScaffoldError(RuntimeError):
    """建库失败（项目不存在 / 已绑到别处 / git 失败 / gitignore 不可写 …）."""


class KbConfirmationRequired(ScaffoldError):
    """未确认就调用（**不自动创建**）—— 调用方应先问人，确认后再传 ``confirmed=True``."""


@dataclass(frozen=True)
class KbScaffoldResult:
    """一次创建的结果 · Outcome of one scaffold call.

    ``created_files`` 只含**本次真正写入**的文件（相对知识库根，posix 形式）；
    重复调用的结果为空元组 —— 幂等不等于「又写了一遍」。
    """

    project_id: str
    repo_path: str
    vault_name: str
    git_remote: str
    status: str
    created_dir: bool
    created_files: tuple[str, ...]
    git_initialized: bool
    committed: bool
    gitignore_updated: bool


@dataclass(frozen=True)
class _GitignoreChange:
    """父仓库 ``.gitignore`` 的改动（回滚用）."""

    path: Path
    original: str
    existed: bool


# ── 路径与校验 · Paths & validation ─────────────────────────────────

def _normalize_project_id(project_id: str) -> str:
    """项目 id 必须是**单个**路径段（拒绝分隔符 / 空 / ``.`` / ``..``）."""
    pid = (project_id or "").strip()
    if not pid:
        raise ScaffoldError("project_id 不能为空")
    if pid in (".", "..") or "/" in pid or "\\" in pid or "\x00" in pid:
        raise ScaffoldError(f"project_id 不是合法目录名: {project_id!r}")
    return pid


def projects_root(*, home: str | os.PathLike[str] | None = None) -> Path:
    """项目目录根（绝对路径）· Projects root.

    ``home`` = ``SHEPHERD_HOME`` 覆盖（测试用）；不传则走 ``paths.get_projects_dir()``。
    """
    if home is None:
        return Path(paths.get_projects_dir()).expanduser().resolve()
    return (Path(os.path.expanduser(str(home))) / PROJECTS_DIRNAME).resolve()


def project_knowledge_dir(
    project_id: str, *, home: str | os.PathLike[str] | None = None
) -> Path:
    """``<projects root>/<project_id>/knowledge``（绝对路径）."""
    return projects_root(home=home) / _normalize_project_id(project_id) / KNOWLEDGE_DIRNAME


def _guard_not_in_framework_root(target: Path) -> None:
    """约束：**不在代码仓库内建库**（代码库的 git 历史不该吞下项目数据）."""
    framework_root = Path(paths.get_framework_root()).expanduser().resolve()
    if target == framework_root or framework_root in target.parents:
        raise ScaffoldError(
            f"拒绝在代码仓库内创建知识库: {target}（应落在 $SHEPHERD_HOME/projects/ 下）"
        )


def _require_project(project_id: str):
    """项目必须已存在（按 **id** 精确匹配；不静默建项目）."""
    project = _projects.get_project_opt(project_id)
    if project is None or getattr(project, "id", None) != project_id:
        raise ScaffoldError(f"项目不存在: {project_id!r}（先建项目，再建知识库）")
    return project


# ── 脚手架内容 · Scaffold contents ──────────────────────────────────

def _yaml_scalar(value: str) -> str:
    """把任意字符串写成合法的 YAML 双引号标量（中文保持原样）."""
    return json.dumps(value, ensure_ascii=False)


def _project_md(project_id: str, project_name: str) -> str:
    return f"""# 项目知识库 · {project_name}

> 项目 ID：`{project_id}`
> 本文件是入口（MOC），**硬上限 2000 token**；长内容请落到 `decisions/` / `pitfalls/` /
> `issues/`，这里只留指针。

## 定位

（这个项目解决什么问题、给谁用。一两段就够。）

## 仓库

（代码仓库路径 / 分支约定 / 相关子模块。）

## 服务

（服务名、端口、部署方式、依赖的外部系统。）

## 约定

（命名、目录、提交、评审约定。）

## 关键决策

（指向 `decisions/` 下的笔记：`- [决策标题](decisions/2026-01-标题.md) — 一句话结论`。）

## 索引

- 决策：`decisions/`
- 踩坑：`pitfalls/`
- 结论：`issues/`
- 术语：`glossary.md`
- 机器事实：`facts.yaml`
- 视图：`views/`（Bases，由整理者维护）
- 候选知识：`inbox/`（智能体只写这里）
"""


def _facts_yaml(project_id: str, project_name: str) -> str:
    return f"""# 机器可读的项目事实 · Machine-readable project facts
# 只放**已验证**的事：仓库、服务名、端口、库位置。人可读、git 可 diff。
# 变更时旧值标 `superseded`，不要直接删（保留可追溯性）。
project:
  id: {_yaml_scalar(project_id)}
  name: {_yaml_scalar(project_name)}
repos: []
services: []
ports: []
databases: []
# 每条事实建议带来源与更新时间：
# - key: example
#   value: "..."
#   source: "<话题 id / 消息 id / 文件路径>"
#   updated_at: 2026-01-01
"""


def _glossary_md() -> str:
    return """# 术语表 · Glossary

> 一行一个术语：`术语` — 解释（别名：…）。团队黑话必须登记，否则新人只能猜。

## 业务

## 技术

## 缩写
"""


def _views_readme() -> str:
    return """# 视图 · Views

Obsidian Bases 视图放在这里，用属性做筛选，不复制正文（复制会漂移）。

计划三个视图，由整理者（curator）维护：

- `decisions.base` —— `type: decision`，按 `status` / `date` 分组
- `pitfalls.base` —— `type: pitfall`，按 `module` / `severity` 分组
- `issues.base` —— `type: issue-note`，按 `status` 分组

在视图落地前，直接用全文搜索 + `PROJECT.md` 索引也能检索。
"""


def _inbox_readme() -> str:
    return """# Inbox · 候选知识

智能体**只能**在这里写，不直接改 `PROJECT.md` / `decisions/` / `pitfalls/` / `issues/`。
一个提案一个文件，文件名 `<YYYYMMDD-HHMM>-<slug>.md`，frontmatter 至少带：

```yaml
type: decision | pitfall | issue-note | fact
source: "<话题 id / 消息 id / 发言人>"
confidence: high | medium | low
```

整理者（curator）负责去重、分类、合并、挂链；没有整理者时这里只进不出（积压可见）。
"""


def _template_decision() -> str:
    return """---
type: decision
status: proposed
date:
modules: []
supersedes: []
source: ""
---

# 决策：<标题>

## 背景

（要解决什么问题，约束是什么。）

## 决定

（选了什么，一句话说清。）

## 理由

（为什么是它。）

## 替代方案

（考虑过什么，为什么不选。）

## 影响

（改动面、迁移、回滚。）
"""


def _template_pitfall() -> str:
    return """---
type: pitfall
module:
severity: medium
date:
source: ""
---

# 坑：<现象>

## 现象

（看到什么报错 / 什么不符合预期。）

## 根因

（为什么发生，指到具体层：代码 / 配置 / 运行时 / 数据。）

## 规避

（下次怎么做；可执行的判据。）

## 复现

（最小复现步骤。）
"""


def _template_issue_note() -> str:
    return """---
type: issue-note
issue:
status: closed
date:
source: ""
---

# 结论：<标题>

## 做了什么

## 为什么这么做

（决策与替代方案。）

## 下次注意

（沉淀成坑的写进 `pitfalls/`，决策写进 `decisions/`。）
"""


def _knowledge_gitignore() -> str:
    return """# Obsidian 工作区状态是**本机布局**，不进仓库；vault 内容本身照常跟踪
.obsidian/workspace*.json
.obsidian/cache
.DS_Store
# 整理者的单项目互斥锁
.curator.lock
"""


#: 相对知识库根的静态文件（目录由 ``_DIRS`` 保证存在）。
def _scaffold_files(project_id: str, project_name: str) -> dict[str, str]:
    return {
        "PROJECT.md": _project_md(project_id, project_name),
        "facts.yaml": _facts_yaml(project_id, project_name),
        "glossary.md": _glossary_md(),
        "views/README.md": _views_readme(),
        "inbox/README.md": _inbox_readme(),
        "templates/decision.md": _template_decision(),
        "templates/pitfall.md": _template_pitfall(),
        "templates/issue-note.md": _template_issue_note(),
        ".gitignore": _knowledge_gitignore(),
        "decisions/.gitkeep": "",
        "pitfalls/.gitkeep": "",
        "issues/.gitkeep": "",
    }


#: 必须存在的子目录（空目录靠 ``.gitkeep`` 才能被 git 记住）。
_SCAFFOLD_DIRS: tuple[str, ...] = (
    "views",
    "decisions",
    "pitfalls",
    "issues",
    "templates",
    "inbox",
)


# ── 文件系统原语 · Filesystem primitives ────────────────────────────

def _ensure_dir(path: Path, created_dirs: list[Path]) -> None:
    """逐级建目录，记录**本次真正创建**的每一级（回滚按记录删）."""
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        parent = current.parent
        if parent == current:  # pragma: no cover - 文件系统根不可达
            break
        current = parent
    for directory in reversed(missing):
        try:
            directory.mkdir()
        except FileExistsError:  # 并发创建：不算我们建的，不记（也就不会回滚别人的）
            continue
        created_dirs.append(directory)


def _write_new_file(path: Path, content: str, created_files: list[Path]) -> bool:
    """写文件但**永不覆盖**（``O_EXCL``：并发下也只有一个赢家）.

    Returns:
        ``True`` = 本次写入；``False`` = 已存在（幂等，什么都不做）。
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(str(path), flags, 0o644)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    except BaseException:
        # 写了一半：删掉，别留半成品让下一次调用误以为「已存在」
        try:
            path.unlink()
        except OSError:
            pass
        raise
    created_files.append(path)
    return True


def _rollback(
    target: Path,
    *,
    root_existed: bool,
    created_files: list[Path],
    created_dirs: list[Path],
    gitignore_change: _GitignoreChange | None,
) -> None:
    """撤回本次创建的一切（只撤我们建的；调用前就存在的内容不动）."""
    for path in reversed(created_files):
        try:
            path.unlink()
        except OSError:
            pass
    if not root_existed:
        # 整个知识库目录都是这次建的（含 .git）⇒ 直接连根拔，最干净
        shutil.rmtree(target, ignore_errors=True)
    for directory in reversed(created_dirs):
        try:
            directory.rmdir()  # 只删空目录；别人放进去的内容保不住它也保不住
        except OSError:
            pass
    if gitignore_change is not None:
        _restore_gitignore(gitignore_change)


# ── 父仓库 .gitignore ──────────────────────────────────────────────

def _ensure_parent_gitignore(projects_root_path: Path) -> _GitignoreChange | None:
    """父仓库忽略知识库目录（幂等追加一行）.

    父仓库 = ``projects`` 的直接父目录（``$SHEPHERD_HOME``）且必须是 git 仓库；
    不是仓库时**静默跳过**（例如自定义 ``home`` 的临时环境）—— 建库本身不依赖它。

    为什么需要：``knowledge/`` 是**独立**仓库，父仓库跟踪它会把两套历史缠在一起，
    而且父仓库备份会顺手复制一份可能带过期状态的知识库。

    Returns:
        本次真的追加了 ⇒ 回滚句柄；已存在 / 无父仓库 ⇒ ``None``。
    """
    home = projects_root_path.parent
    if not (home / ".git").exists():
        return None
    try:
        rel = projects_root_path.relative_to(home).as_posix()
    except ValueError:  # pragma: no cover - projects_root 必在 home 下
        return None
    line = f"{rel}/{GITIGNORE_KNOWLEDGE_GLOB}" if rel != "." else GITIGNORE_KNOWLEDGE_GLOB

    gitignore = home / ".gitignore"
    existed = gitignore.exists()
    try:
        original = gitignore.read_text(encoding="utf-8") if existed else ""
    except OSError as exc:
        raise ScaffoldError(f"读不了父仓库 .gitignore: {gitignore}: {exc}") from exc
    if line in {row.strip() for row in original.splitlines()}:
        return None

    prefix = original
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    try:
        gitignore.write_text(prefix + line + "\n", encoding="utf-8")
    except OSError as exc:
        raise ScaffoldError(f"写不了父仓库 .gitignore: {gitignore}: {exc}") from exc
    return _GitignoreChange(path=gitignore, original=original, existed=existed)


def _restore_gitignore(change: _GitignoreChange) -> None:
    """回滚 ``.gitignore``：只在「内容仍是我们的追加」时恢复，避免覆盖并发改动."""
    try:
        current = change.path.read_text(encoding="utf-8")
    except OSError:
        return
    if not current.startswith(change.original):
        return
    try:
        if change.existed:
            change.path.write_text(change.original, encoding="utf-8")
        else:
            change.path.unlink()
    except OSError:
        pass


# ── git · Git ─────────────────────────────────────────────────────

def _run_git(args: list[str], cwd: Path, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    """在 ``cwd`` 里跑 git（禁交互提示；超时/缺失都转成可读错误）."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
            env=env,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ScaffoldError("找不到 git 可执行文件，无法初始化知识库仓库") from exc
    except subprocess.TimeoutExpired as exc:
        raise ScaffoldError(f"git {' '.join(args)} 超时（>{_GIT_TIMEOUT}s）") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ScaffoldError(f"git {' '.join(args)} 失败（{proc.returncode}）: {detail}")
    return proc


def _git_init(target: Path) -> bool:
    """需要时 ``git init``（``.git`` 已在 ⇒ 幂等跳过）."""
    if (target / ".git").exists():
        return False
    proc = _run_git(["init", "-q", "-b", "main"], target, check=False)
    if proc.returncode != 0:
        # 老 git 没有 ``-b``：退回默认分支名，不因为一个标志位让建库失败
        _run_git(["init", "-q"], target)
    return True


def _git_commit(target: Path, rel_paths: list[str], project_id: str) -> bool:
    """只提交**本次创建**的文件；没有新内容就不产生 commit."""
    if not rel_paths:
        return False
    _run_git(["add", "--", *rel_paths], target)
    staged = _run_git(["diff", "--cached", "--quiet"], target, check=False)
    if staged.returncode == 0:
        return False
    if staged.returncode != 1:
        detail = (staged.stderr or staged.stdout or "").strip()
        raise ScaffoldError(f"git diff --cached 失败（{staged.returncode}）: {detail}")
    _run_git(
        [
            "-c", f"user.name={_GIT_AUTHOR_NAME}",
            "-c", f"user.email={_GIT_AUTHOR_EMAIL}",
            "commit", "-q", "-m", f"chore(kb): scaffold project knowledge base ({project_id})",
        ],
        target,
    )
    return True


# ── 对外 API · Public API ──────────────────────────────────────────

def missing_kb_notice(project_id: str, *, locale: str | None = None) -> str | None:
    """未建库时的回执提示；已建库 ⇒ ``None``.

    口径（设计 §26.2）：**只提示，不创建**。调用方把这段文字回给用户，
    用户确认后再调 :func:`scaffold_project_kb`。

    「已建库」= ``project_kb`` 有绑定 **且** ``repo_path`` 指向一个 git 仓库；
    只登记了路径但目录/仓库不存在的半成品仍算「未建好」，值得再问一次。
    """
    pid = _normalize_project_id(project_id)
    kb = project_store.get_kb(pid)
    if kb is not None and kb.repo_path:
        repo = Path(kb.repo_path)
        if repo.is_dir() and (repo / ".git").exists():
            return None
    return LocaleManager(locale).t(MISSING_NOTICE_KEY)


def scaffold_project_kb(
    project_id: str,
    *,
    confirmed: bool = False,
    home: str | os.PathLike[str] | None = None,
    git_remote: str | None = None,
    vault_name: str | None = None,
    update_parent_gitignore: bool = True,
) -> KbScaffoldResult:
    """建项目知识库（目录 + git 仓库 + 脚手架 + ``project_kb`` 绑定）.

    Args:
        project_id: 已存在的项目 id（**精确**匹配，不接受项目名）。
        confirmed: 用户确认位。``False`` ⇒ :class:`KbConfirmationRequired`，零副作用。
        home: ``SHEPHERD_HOME`` 覆盖（测试用）；默认走 ``paths`` 出口。
        git_remote: 登记到 ``project_kb.git_remote``；``None`` ⇒ 沿用已有绑定。
            **不推 remote**（推是人的决定）。
        vault_name: Obsidian vault 名；``None`` ⇒ 沿用已有绑定，否则默认项目 id。
        update_parent_gitignore: 是否顺手在父仓库忽略 ``projects/*/knowledge/``。

    Returns:
        :class:`KbScaffoldResult`（本次真正创建了什么，一目了然）。

    Raises:
        KbConfirmationRequired: 未确认。
        ScaffoldError: 项目不存在 / 已绑到别处 / git 失败 / 文件系统错误（已回滚）。
    """
    pid = _normalize_project_id(project_id)
    target = project_knowledge_dir(pid, home=home)
    _guard_not_in_framework_root(target)
    if not confirmed:
        raise KbConfirmationRequired(
            f"建知识库是有副作用的操作，需要显式确认（project_id={pid!r}）"
        )

    project = _require_project(pid)  # 失败在建目录之前：不留空壳
    existing = project_store.get_kb(pid)
    if existing is not None and existing.repo_path:
        bound = Path(os.path.normpath(existing.repo_path)).resolve()
        if bound != target:
            raise ScaffoldError(
                f"项目 {pid!r} 已绑定到另一个知识库: {existing.repo_path}"
                "（不静默改绑；先解绑或显式迁移）"
            )

    if git_remote is None:
        remote = (existing.git_remote if existing is not None else "").strip()
    else:
        remote = git_remote.strip()
    if vault_name is None:
        vault = ((existing.vault_name if existing is not None else "") or pid).strip()
    else:
        vault = vault_name.strip()

    root_existed = target.exists()
    created_files: list[Path] = []
    created_dirs: list[Path] = []
    gitignore_change: _GitignoreChange | None = None
    git_initialized = False
    committed = False

    try:
        _ensure_dir(target, created_dirs)
        for relative in _SCAFFOLD_DIRS:
            _ensure_dir(target / relative, created_dirs)
        if update_parent_gitignore:
            gitignore_change = _ensure_parent_gitignore(target.parent.parent)

        files = _scaffold_files(pid, project.name or pid)
        for relative, content in files.items():
            _write_new_file(target / relative, content, created_files)

        git_initialized = _git_init(target)
        committed = _git_commit(
            target,
            [path.relative_to(target).as_posix() for path in created_files],
            pid,
        )

        kb = project_store.set_kb(
            pid,
            repo_path=str(target),
            git_remote=remote,
            vault_name=vault,
            status=project_store.KB_STATUS_ACTIVE,
        )
    except BaseException:
        _rollback(
            target,
            root_existed=root_existed,
            created_files=created_files,
            created_dirs=created_dirs,
            gitignore_change=gitignore_change,
        )
        raise

    return KbScaffoldResult(
        project_id=pid,
        repo_path=str(target),
        vault_name=kb.vault_name,
        git_remote=kb.git_remote,
        status=kb.status,
        created_dir=not root_existed,
        created_files=tuple(path.relative_to(target).as_posix() for path in created_files),
        git_initialized=git_initialized,
        committed=committed,
        gitignore_updated=gitignore_change is not None,
    )
