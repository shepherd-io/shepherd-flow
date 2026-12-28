"""git — 只读 git 检查 · Read-only git inspection

替代 ``cd <repo> && git status|log|diff|show|rev-parse|branch``（六动作 · 只读 · 无审批）。
Use this instead of ``cd <repo> && git status|log|diff|show|rev-parse|branch`` in terminal —
six read-only actions, no write action, no command text (so it never enters the SelfGuard
command gate).

设计 · Design: docs/design/terminal-alternatives.md §4.3 / §7 M4 / §8.4

## 契约（逐条对齐设计 §4.3）

公共参数 · Common parameters：

  ``action``   必填，enum 六值：status / log / diff / show / branch_list / rev_parse。
  ``repo``     可选；省略 ⇒ 当前 Project 主路径（未绑定 ⇒ 进程 cwd）；支持 ``@别名/子路径``。
               **统一走** ``flow.project_context.resolve_paths``（与 read_file / search_files /
               list_dir 同一入口：越界照常执行 + 结果标注 + 审计，**不硬拒**）。
  ``timeout``  可选；默认 ``GIT_TIMEOUT_DEFAULT``（15s），上限 ``GIT_TIMEOUT_MAX``（60s），
               超上限**执行前明确拒绝**（不静默截断）。

动作面 · Actions（六个，全部只读）：

  ``status``       ``short``（bool，默认 true ⇒ ``--short --branch``）、``path``。
  ``log``          ``limit`` 1–200（默认 20）、``ref``、``path``、``stat``。
                   每行 ``--date=short --format=%h %ad %an %s``；``stat=true`` 附 ``--stat``。
  ``diff``         ``staged``、``range``（``A..B`` / ``A...B``）、``path``、``stat``、
                   ``context`` 0–10（默认 3 ⇒ ``-U<N>``）。
  ``show``         ``ref``（默认 HEAD）、``stat``、``path``。
  ``branch_list``  ``all``（``-a``，含远端）、``verbose``（``-v``，上游 / 领先落后）。
  ``rev_parse``    ``ref``（默认 HEAD）、``short``（``--short``）。

硬化 · Hardening（不能靠「反正好人」，设计 §4.3.3）：

  - **无 shell**：``asyncio.create_subprocess_exec``（argv 数组），绝不拼字符串。
  - **固定 argv 前缀**（不暴露给模型）：``--no-pager`` / ``--literal-pathspecs`` /
    ``--no-optional-locks`` / ``-c core.fsmonitor=false`` / ``-c core.quotepath=false`` /
    ``-c diff.external=``；diff / show 另加 ``--no-ext-diff`` / ``--no-textconv``
    （这两个是 diff 系选项 —— 放在**子命令之后**；放在子命令之前 git 自己会拒：
    ``unknown option: --no-ext-diff``）。
  - **环境**：``GIT_OPTIONAL_LOCKS=0`` / ``GIT_TERMINAL_PROMPT=0`` / ``GIT_PAGER=cat`` /
    ``PAGER=cat`` / ``GIT_EXTERNAL_DIFF=`` / ``LC_ALL=C.UTF-8``。
  - **ref / range 校验**（唯一的外部字符串入口）：``^[A-Za-z0-9._/@^{}~:+-]{1,200}$``
    且**不以 ``-`` 开头**；``range`` 还须含 ``..``。
  - **path 校验**：不含 NUL / 换行（含 ``\\r``），不以 ``-`` 开头，≤ 500 字符，
    **一律放在 ``--`` 之后**。
  - **只读不变量**：``--no-optional-locks`` + ``GIT_OPTIONAL_LOCKS=0`` ⇒ ``status`` 不抢
    index 锁、不写 index；六个动作调用前后仓库状态与工作树文件摘要不变。
  - **写动作一律不进**：``add`` / ``commit`` / ``push`` / ``pull`` / ``fetch`` /
    ``checkout`` / ``switch`` / ``reset`` / ``rebase`` / ``merge`` / ``stash`` /
    ``worktree`` / ``apply`` / ``clean`` / ``restore`` / ``rm`` / ``mv`` / ``tag`` /
    ``config`` / ``remote`` —— 写路径只走 terminal（SelfGuard 的 git 三层判据）。

输出 · Output：

  首行 ``repo: <display> · git <action> …``；随后是 git 的输出。
  非零退出 ⇒ ``Error: git <action> failed (exit N): <stderr 尾>``；
  超时 ⇒ ``Error: git timed out after Ns``；``git`` 不存在 ⇒ ``Error: git is not installed``；
  输出硬上限 ``GIT_MAX_OUTPUT_BYTES``（截断保头 + 尾标）。

边界 · Bounds（**全部登记在** ``tools/tool_limits.py`` —— 一处登记，别处引用）：
``GIT_TIMEOUT_DEFAULT`` / ``GIT_TIMEOUT_MAX`` / ``GIT_MAX_OUTPUT_BYTES`` /
``GIT_LOG_DEFAULT_LIMIT`` / ``GIT_LOG_MAX_LIMIT`` / ``GIT_DIFF_CONTEXT_MAX``。

All output is bilingual: 中文 · English.
"""

from __future__ import annotations

from .tool_policy import CLASS_READ, RISK_READ_ONLY, declare

import asyncio
import os
import re
import shutil
from pathlib import Path
from typing import Any

from ..flow import project_context
from . import tool_limits
from .concurrency import git_is_concurrency_safe
from .search_tool import _as_bool, _as_int

#: 合法动作（与 input_schema 的 enum 逐字一致；写动作一律不在其中）
_ACTIONS: tuple[str, ...] = ("status", "log", "diff", "show", "branch_list", "rev_parse")

#: ref / range 的唯一允许形状（设计 §4.3.3）
_REF_RE = re.compile(r"[A-Za-z0-9._/@^{}~:+-]{1,200}")

#: path 上限（字符数）
_PATH_MAX_CHARS = 500

#: 固定 argv 前缀（子命令之前；不暴露给模型）
_GLOBAL_PREFIX: tuple[str, ...] = (
    "--no-pager",
    "--literal-pathspecs",
    "--no-optional-locks",
    "-c", "core.fsmonitor=false",
    "-c", "core.quotepath=false",
    "-c", "diff.external=",
)

#: diff 系选项（子命令之后；只有 diff / show 接受）
_DIFF_OPTIONS: tuple[str, ...] = ("--no-ext-diff", "--no-textconv")

#: 子进程环境覆盖（只读 + 不弹交互 + 英文输出稳定）
_ENV_OVERRIDES: dict[str, str] = {
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "GIT_EXTERNAL_DIFF": "",
    "LC_ALL": "C.UTF-8",
}


# ── 参数校验（执行前拒绝 · 不静默截断）──────────────────────────────────
#
# 参数取整 / 取布尔与 ``search_files`` **同源**（单一真源 =
# ``search_tool._as_int`` / ``search_tool._as_bool``，见上面的 import）——
# 非法值一律返回 ``None``（调用方转成 ``Error: …`` 文案）。


def _ref_error(name: str, value: Any) -> str | None:
    """ref / range 形状校验 ⇒ 合法返回 None，否则返回 ``Error: …`` 文本."""
    if not isinstance(value, str) or not value or not _REF_RE.fullmatch(value):
        return (
            f"Error: invalid '{name}': {value!r} — must match "
            "[A-Za-z0-9._/@^{}~:+-]{1,200} and must not start with '-'。"
            f"**本条未执行** · nothing was run — pass a plain ref ({name}=HEAD, main, v1.0, HEAD~2 …)."
        )
    if value.startswith("-"):
        return (
            f"Error: invalid '{name}': {value!r} — 不能以 '-' 开头（选项注入防护）· "
            f"must not start with '-'。**本条未执行** · nothing was run."
        )
    return None


def _path_error(value: Any) -> str | None:
    """pathspec 形状校验 ⇒ 合法返回 None，否则返回 ``Error: …`` 文本."""
    if not isinstance(value, str):
        return (
            f"Error: invalid 'path': {value!r} — must be a string。"
            "**本条未执行** · nothing was run."
        )
    if value == "":
        return None
    if len(value) > _PATH_MAX_CHARS:
        return (
            f"Error: invalid 'path': too long ({len(value)} chars > {_PATH_MAX_CHARS})。"
            "**本条未执行** · nothing was run."
        )
    if value.startswith("-"):
        return (
            f"Error: invalid 'path': {value!r} — 不能以 '-' 开头（路径会被当作选项）· "
            "must not start with '-'。**本条未执行** · nothing was run."
        )
    if any(ch in value for ch in ("\x00", "\n", "\r")):
        return (
            f"Error: invalid 'path': {value!r} — 不能含 NUL / 换行 · "
            "must not contain NUL or a newline。**本条未执行** · nothing was run."
        )
    return None


def _normalise_params(
    action: Any,
    short: Any,
    limit: Any,
    ref: Any,
    stat: Any,
    staged: Any,
    range_: Any,
    path: Any,
    context: Any,
    all_: Any,
    verbose: Any,
    timeout: Any,
) -> dict[str, Any] | str:
    """归一化并校验参数 ⇒ 合法返回 dict，非法返回 ``Error: …`` 文本（**本条未执行**）."""
    if not isinstance(action, str) or action.strip() not in _ACTIONS:
        return (
            f"Error: invalid 'action': {action!r} — allowed one of {list(_ACTIONS)}。"
            "写动作（add / commit / push / checkout / reset / stash …）不在本工具内 —— "
            "它们只能用 terminal（走 SelfGuard git 闸门）。"
            f"**本条未执行** · nothing was run."
        )
    act = action.strip()

    max_limit = int(tool_limits.GIT_LOG_MAX_LIMIT)
    norm_limit = int(tool_limits.GIT_LOG_DEFAULT_LIMIT) if limit is None else _as_int(limit)
    if norm_limit is None or norm_limit < 1 or norm_limit > max_limit:
        return (
            f"Error: invalid 'limit': {limit!r} — allowed 1..{max_limit}。"
            f"**本条未执行** · nothing was run — pass limit in 1..{max_limit}."
        )

    max_context = int(tool_limits.GIT_DIFF_CONTEXT_MAX)
    norm_context = 3 if context is None else _as_int(context)
    if norm_context is None or norm_context < 0 or norm_context > max_context:
        return (
            f"Error: invalid 'context': {context!r} — allowed 0..{max_context}。"
            f"**本条未执行** · nothing was run — pass context in 0..{max_context}."
        )

    max_timeout = int(tool_limits.GIT_TIMEOUT_MAX)
    norm_timeout = int(tool_limits.GIT_TIMEOUT_DEFAULT) if timeout is None else _as_int(timeout)
    if norm_timeout is None or norm_timeout < 1 or norm_timeout > max_timeout:
        return (
            f"Error: invalid 'timeout': {timeout!r} — allowed 1..{max_timeout}s。"
            f"**本条未执行** · nothing was run — pass timeout in 1..{max_timeout}s."
        )

    # 布尔参数（缺省随动作：status 的 short 默认 True，其余默认 False）
    def bool_param(name: str, value: Any, default: bool) -> bool | str:
        if value is None:
            return default
        parsed = _as_bool(value)
        if parsed is None:
            return (
                f"Error: invalid '{name}': {value!r} — allowed true | false。"
                "**本条未执行** · nothing was run."
            )
        return parsed

    short_default = act == "status"
    norm_short = bool_param("short", short, short_default)
    if isinstance(norm_short, str):
        return norm_short
    norm_stat = bool_param("stat", stat, False)
    if isinstance(norm_stat, str):
        return norm_stat
    norm_staged = bool_param("staged", staged, False)
    if isinstance(norm_staged, str):
        return norm_staged
    norm_all = bool_param("all", all_, False)
    if isinstance(norm_all, str):
        return norm_all
    norm_verbose = bool_param("verbose", verbose, False)
    if isinstance(norm_verbose, str):
        return norm_verbose

    # ref（log 可省；show / rev_parse 缺省 HEAD）
    norm_ref: str | None = None
    if ref is not None and ref != "":
        err = _ref_error("ref", ref)
        if err:
            return err
        norm_ref = ref
    elif act in ("show", "rev_parse"):
        norm_ref = "HEAD"

    # range（仅 diff；形如 A..B / A...B）
    norm_range: str | None = None
    if range_ is not None and range_ != "":
        err = _ref_error("range", range_)
        if err:
            return err
        if ".." not in range_:
            return (
                f"Error: invalid 'range': {range_!r} — 需要形如 A..B 或 A...B 的范围 · "
                "expected a range like A..B or A...B。**本条未执行** · nothing was run."
            )
        norm_range = range_

    norm_path: str | None = None
    if path is not None and path != "":
        err = _path_error(path)
        if err:
            return err
        norm_path = path

    return {
        "action": act,
        "short": norm_short,
        "limit": norm_limit,
        "ref": norm_ref,
        "stat": norm_stat,
        "staged": norm_staged,
        "range": norm_range,
        "path": norm_path,
        "context": norm_context,
        "all": norm_all,
        "verbose": norm_verbose,
        "timeout": norm_timeout,
    }


# ── argv 组装（纯函数 · 可断言）──────────────────────────────────────────


def _build_argv(action: str, params: dict[str, Any]) -> list[str]:
    """组装 git 的 argv（**不含** git 可执行路径本身；固定前缀已在内）.

    顺序纪律：``<全局前缀> <子命令> <子命令选项> [ref / range] [--] [path]``。
    ``path`` **永远**在 ``--`` 之后；diff / show 的 ``--no-ext-diff`` / ``--no-textconv``
    必须落在子命令之后（放前面 git 会报 ``unknown option``）。
    """
    argv: list[str] = list(_GLOBAL_PREFIX)

    if action == "status":
        argv.append("status")
        if params["short"]:
            argv += ["--short", "--branch"]
        if params["path"]:
            argv += ["--", params["path"]]
    elif action == "log":
        argv.append("log")
        argv += [
            "-n", str(params["limit"]),
            "--date=short",
            "--format=%h %ad %an %s",
        ]
        if params["stat"]:
            argv.append("--stat")
        if params["ref"]:
            argv.append(params["ref"])
        if params["path"]:
            argv += ["--", params["path"]]
    elif action == "diff":
        argv.append("diff")
        argv += list(_DIFF_OPTIONS)
        argv.append(f"-U{params['context']}")
        if params["stat"]:
            argv.append("--stat")
        if params["staged"]:
            argv.append("--cached")
        if params["range"]:
            argv.append(params["range"])
        if params["path"]:
            argv += ["--", params["path"]]
    elif action == "show":
        argv.append("show")
        argv += list(_DIFF_OPTIONS)
        if params["stat"]:
            argv.append("--stat")
        argv.append(params["ref"])
        if params["path"]:
            argv += ["--", params["path"]]
    elif action == "branch_list":
        argv += ["branch", "--list"]
        if params["all"]:
            argv.append("-a")
        if params["verbose"]:
            argv.append("-v")
    elif action == "rev_parse":
        argv.append("rev-parse")
        if params["short"]:
            argv.append("--short")
        argv.append(params["ref"])

    return argv


# ── 输出组装 · render ───────────────────────────────────────────────────


def _display_path(root: Path) -> str:
    """显示路径（相对化）：在 cwd 之下给相对路径，否则给绝对路径."""
    try:
        return str(root.relative_to(Path.cwd().resolve()))
    except (OSError, ValueError):
        return str(root)


def _header(display: str, action: str, params: dict[str, Any]) -> str:
    """首行：``repo: <display> · git <action> …``（把关键生效参数一并说清）."""
    bits = [f"repo: {display}", f"git {action}"]
    if action == "status":
        bits.append(f"short={'yes' if params['short'] else 'no'}")
    elif action == "log":
        bits.append(f"limit={params['limit']}")
        if params["ref"]:
            bits.append(f"ref={params['ref']}")
        if params["stat"]:
            bits.append("stat")
    elif action == "diff":
        if params["staged"]:
            bits.append("staged")
        if params["range"]:
            bits.append(f"range={params['range']}")
        bits.append(f"context={params['context']}")
        if params["stat"]:
            bits.append("stat")
    elif action == "show":
        bits.append(f"ref={params['ref']}")
        if params["stat"]:
            bits.append("stat")
    elif action == "branch_list":
        if params["all"]:
            bits.append("all")
        if params["verbose"]:
            bits.append("verbose")
    elif action == "rev_parse":
        bits.append(f"ref={params['ref']}")
        if params["short"]:
            bits.append("short")
    if params["path"]:
        bits.append(f"path={params['path']}")
    return " · ".join(bits)


def _cap_output(text: str, max_bytes: int) -> str:
    """输出硬上限：截断**保头** + 尾标（静默截断不可接受）· head-keeping byte cap."""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    note = (
        f"\n✂️ 已达输出上限 {max_bytes:,} 字节 —— 已截断（保头）"
        " · output capped at max_bytes; narrow the ref/path or raise limit"
    )
    if len(note.encode("utf-8")) + 1 >= max_bytes:
        note = "\n✂️ truncated"
    budget = max_bytes - len(note.encode("utf-8")) - 1
    head = data[: max(0, budget)].decode("utf-8", errors="ignore")
    return f"{head}\n{note.lstrip(chr(10))}"


def _stderr_tail(raw: bytes, limit: int = 800) -> str:
    """stderr 尾（失败文案用）· tail of stderr for failure text."""
    text = raw.decode("utf-8", errors="replace").strip()
    if len(text) <= limit:
        return text
    return "…" + text[-limit:]


# ── 子进程 · run ─────────────────────────────────────────────────────────


async def _run_git(
    argv: list[str], *, cwd: str, timeout: int
) -> tuple[int, bytes, bytes] | str:
    """跑 git（argv 数组、无 shell）⇒ ``(rc, stdout, stderr)`` 或 ``Error: …`` 文本."""
    git_bin = shutil.which("git")
    if not git_bin:
        return "Error: git is not installed"

    env = os.environ.copy()
    env.update(_ENV_OVERRIDES)

    try:
        proc = await asyncio.create_subprocess_exec(
            git_bin,
            *argv,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except FileNotFoundError:
        return "Error: git is not installed"
    except OSError as exc:
        return f"Error: cannot run git: {exc}"

    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception:  # noqa: BLE001 - 收尾失败不掩盖超时本身
            pass
        return f"Error: git timed out after {timeout}s"

    return int(proc.returncode or 0), out, err


# ── main handler ─────────────────────────────────────────────────────────

_REPO_MISSING_HINT = (
    "Error: no such directory: {shown}\n"
    "   💡 repo 是本地 git 仓库目录；先 list_dir(path=\"<父目录>\") 确认路径，"
    "或省略 repo 用当前项目 / 进程 cwd"
    " · pass an existing repository directory, or omit `repo` to use the project / cwd"
)


async def git(
    action: str = "",
    repo: str = "",
    short: Any = None,
    limit: Any = None,
    ref: Any = None,
    stat: Any = None,
    staged: Any = None,
    range: Any = None,
    path: Any = None,
    context: Any = None,
    all: Any = None,
    verbose: Any = None,
    timeout: Any = None,
) -> str:
    """只读 git 检查 · Read-only git inspection (six actions, no writes).

    替代 ``cd <repo> && git status|log|diff|show|rev-parse|branch``。没有写动作 ——
    写路径只能走 terminal（SelfGuard 的 git 闸门不变，见
    docs/design/terminal-alternatives.md §5.4）。

    Args:
        action: ``status`` | ``log`` | ``diff`` | ``show`` | ``branch_list`` | ``rev_parse``。
        repo: 仓库目录；省略 ⇒ 当前 Project 主路径（无 Project ⇒ 进程 cwd）；支持 ``@别名/子路径``。
        short: ``status``（默认 True ⇒ ``--short --branch``）/ ``rev_parse``（默认 False）。
        limit: ``log`` 条数 1–200（默认 20；超上限拒绝）。
        ref: ``log`` / ``show`` / ``rev_parse`` 的修订；``show`` / ``rev_parse`` 默认 HEAD。
        stat: ``log`` / ``diff`` / ``show`` 附 ``--stat``。
        staged: ``diff`` 只看索引（``--cached``）。
        range: ``diff`` 的范围 ``A..B`` / ``A...B``。
        path: pathspec（放在 ``--`` 之后；不以 ``-`` 开头）。
        context: ``diff`` 上下文行数 0–10（默认 3）。
        all: ``branch_list`` 含远端（``-a``）。
        verbose: ``branch_list`` 带上游 / 领先落后（``-v``）。
        timeout: 子进程超时秒数（默认 15，上限 60；超上限拒绝）。

    Returns:
        首行 ``repo: <display> · git <action> …`` + git 输出；错误路径以 ``Error:`` 开头
        （可判别为失败）。输出受 ``GIT_MAX_OUTPUT_BYTES`` 约束。
    """
    normalised = _normalise_params(
        action, short, limit, ref, stat, staged, range, path, context, all, verbose, timeout
    )
    if isinstance(normalised, str):
        return normalised                    # 参数非法 ⇒ 执行前拒绝（本条未执行）
    params = normalised

    # 唯一入口：项目上下文解析（省略 ⇒ Project 主路径；未绑定 ⇒ 进程 cwd）
    res = project_context.resolve_paths(repo or None, tool="git", multiple=False)
    root = Path(res.target)
    shown = (repo or "").strip() or _display_path(root)

    def annotate(message: str) -> str:
        return project_context.annotate(message, res)

    if not root.exists():
        return annotate(_REPO_MISSING_HINT.format(shown=shown))
    if not root.is_dir():
        return annotate(
            f"Error: not a directory: {shown}\n"
            "   💡 `repo` 要指向仓库目录（不是文件）· `repo` must be a repository directory"
        )

    argv = _build_argv(params["action"], params)
    result = await _run_git(argv, cwd=str(root), timeout=params["timeout"])
    if isinstance(result, str):
        return annotate(result)
    returncode, out, err = result

    if returncode != 0:
        tail = _stderr_tail(err) or _stderr_tail(out) or "(no stderr)"
        return annotate(
            f"Error: git {params['action']} failed (exit {returncode}): {tail}"
        )

    body = out.decode("utf-8", errors="replace").rstrip("\n")
    if not body:
        body = "(no output)"
    err_text = err.decode("utf-8", errors="replace").strip()
    parts = [_header(_display_path(root), params["action"], params), body]
    if err_text:
        parts.append(f"stderr: {err_text}")

    text = _cap_output("\n".join(parts), int(tool_limits.GIT_MAX_OUTPUT_BYTES))
    return annotate(text)


# ── tool definition ──────────────────────────────────────────────────────

_LIMITS_HINT = (
    f"Bounds: `timeout` default {int(tool_limits.GIT_TIMEOUT_DEFAULT)}s / "
    f"max {int(tool_limits.GIT_TIMEOUT_MAX)}s, `log` `limit` "
    f"{int(tool_limits.GIT_LOG_DEFAULT_LIMIT)}–{int(tool_limits.GIT_LOG_MAX_LIMIT)}, "
    f"`diff` `context` 0–{int(tool_limits.GIT_DIFF_CONTEXT_MAX)}, output hard-capped at "
    f"{int(tool_limits.GIT_MAX_OUTPUT_BYTES):,} bytes (head kept + tail note) — "
    "values above a max are refused up front (never silently truncated)."
)

git_tool: dict[str, Any] = {
    "name": "git",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 六动作**全部只读**（汇总回合可用；与 read_file / search_files / list_dir 同一档）。
    # 写动作不在本工具内 —— 写判据只有一份（terminal + SelfGuard 的三层 git 判据）。
    "policy": declare(
        tool="git",
        action_param="action",
        actions={
            act: {"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ}
            for act in _ACTIONS
        },
    ),
    "description": (
        "Read-only git inspection. Use this instead of cd <repo> && "
        "git status|log|diff|show|rev-parse|branch in terminal. "
        "只读 git 检查（六动作 · 全部只读 · 无审批）。"
        "Actions: "
        "`status` (branch + changed files; short=true ⇒ --short --branch, `path` limits to a "
        "pathspec); "
        "`log` (limit 1–200 default 20, optional `ref` / `path`, `stat=true` adds --stat; "
        "lines are `%h %ad %an %s` with --date=short); "
        "`diff` (working tree vs index; `staged=true` ⇒ --cached, `range` like A..B / A...B, "
        "`path`, `stat=true`, `context` 0–10 default 3 ⇒ -U<N>); "
        "`show` (commit object, `ref` default HEAD, `stat=true`, `path`); "
        "`branch_list` (`all=true` ⇒ -a, `verbose=true` ⇒ -v); "
        "`rev_parse` (resolve `ref` default HEAD, `short=true` ⇒ --short). "
        f"{_LIMITS_HINT} "
        "repo: omitted ⇒ current Project primary path (process cwd when unbound); "
        "`@<alias>/sub` works; paths outside the project are still inspected and marked. "
        "Hardened: fixed argv prefix (--no-pager --literal-pathspecs --no-optional-locks "
        "-c core.fsmonitor=false -c core.quotepath=false -c diff.external=; diff/show add "
        "--no-ext-diff --no-textconv), no shell, ref/range/path validated up front, pathspec "
        "always after `--`. "
        "Write actions (add / commit / push / pull / fetch / checkout / switch / reset / "
        "rebase / merge / stash / worktree / apply / clean / restore / rm / mv / tag / "
        "config / remote) are NOT in this tool — use terminal instead (it stays behind the "
        "SelfGuard git gates)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(_ACTIONS),
                "description": (
                    "要做的动作 · One of: status / log / diff / show / branch_list / rev_parse "
                    "(all read-only; write actions are refused)."
                ),
            },
            "repo": {
                "type": "string",
                "description": (
                    "仓库目录 · Repository directory. 省略 ⇒ 当前 Project 主路径"
                    "（无 Project ⇒ 进程 cwd）；支持别名 @<name>/路径。"
                ),
            },
            "short": {
                "type": "boolean",
                "description": (
                    "`status` 用：默认 true ⇒ `--short --branch`（false ⇒ 普通长格式）；"
                    "`rev_parse` 用：默认 false（true ⇒ `--short`）。"
                ),
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": tool_limits.GIT_LOG_MAX_LIMIT,
                "default": tool_limits.GIT_LOG_DEFAULT_LIMIT,
                "description": (
                    "`log` 条数 · Number of commits (default 20, max 200; "
                    "above the max is refused, not silently truncated)."
                ),
            },
            "ref": {
                "type": "string",
                "description": (
                    "修订 · Ref for `log` (optional) / `show` (default HEAD) / "
                    "`rev_parse` (default HEAD). Must match "
                    "[A-Za-z0-9._/@^{}~:+-]{1,200} and must not start with '-'."
                ),
            },
            "stat": {
                "type": "boolean",
                "default": False,
                "description": "`log` / `diff` / `show` 用：附 `--stat` 统计。",
            },
            "staged": {
                "type": "boolean",
                "default": False,
                "description": "`diff` 用：只看索引（`--cached`）。",
            },
            "range": {
                "type": "string",
                "description": (
                    "`diff` 用：范围，形如 `A..B` 或 `A...B`（必须含 `..`；不以 '-' 开头）。"
                ),
            },
            "path": {
                "type": "string",
                "description": (
                    "pathspec 限定路径 · Optional pathspec placed after `--` "
                    "(no newline/NUL, must not start with '-', max 500 chars)."
                ),
            },
            "context": {
                "type": "integer",
                "minimum": 0,
                "maximum": tool_limits.GIT_DIFF_CONTEXT_MAX,
                "default": 3,
                "description": (
                    f"`diff` 用：上下文行数 0–{tool_limits.GIT_DIFF_CONTEXT_MAX}（默认 3 ⇒ `-U<N>`）。"
                ),
            },
            "all": {
                "type": "boolean",
                "default": False,
                "description": "`branch_list` 用：含远端分支（`-a`）。",
            },
            "verbose": {
                "type": "boolean",
                "default": False,
                "description": "`branch_list` 用：带上游 / 领先落后（`-v`）。",
            },
            "timeout": {
                "type": "integer",
                "minimum": 1,
                "maximum": tool_limits.GIT_TIMEOUT_MAX,
                "default": tool_limits.GIT_TIMEOUT_DEFAULT,
                "description": (
                    f"子进程超时秒数 · Subprocess timeout (default "
                    f"{tool_limits.GIT_TIMEOUT_DEFAULT}s, max {tool_limits.GIT_TIMEOUT_MAX}s)."
                ),
            },
        },
        "required": ["action"],
    },
    "handler": git,
    # 并发安全分类器（可选声明 · docs/design/tool-call-scheduling.md）
    "is_concurrency_safe": git_is_concurrency_safe,
}
