"""并发安全分类器 · Per-call concurrency classifiers for tool declarations.

设计 · Design: docs/design/tool-call-scheduling.md

## 契约（一元分类器）

每个工具可以在自己的声明 dict 里带一个可选的 ``is_concurrency_safe(args) -> bool``：

- 必须是**同步纯函数**：只看本次调用已解析的参数，不做 I/O、不改任何状态；
- ``True`` = 工具承诺「**本次调用**可与任何同样返回 ``True`` 的并列调用任意重叠」；
  调度器不比较两个调用、不证明资源相容 —— 工具自己保证（不直接改父会话状态、
  共享状态自己支持并发）；
- 缺省 / 参数非法 / 抛异常 / 未知工具 ⇒ 一律**独占**（fail-closed）。

## Phase 1 的 opt-in 清单

只读且真正可并发（或已把阻塞段 offload 到线程）的四个工具：

  - ``read_file``       —— 阻塞文件 IO 在 handler 内走 ``asyncio.to_thread``
  - ``search_files``    —— 阻塞子进程在 handler 内走 ``asyncio.to_thread``
  - ``list_dir``        —— 阻塞目录遍历在 handler 内走 ``asyncio.to_thread``
  - ``git``             —— 只读 git 检查（真 async 子进程 ``create_subprocess_exec``）
  - ``web_search``      —— 真 async httpx（页面抓取工具，历史上的名字）
  - ``session_search``  —— 查询已在专用线程池里执行

**不做 opt-in**（无 classifier ⇒ 独占屏障）：``terminal``（命令可写可读，不做
命令启发式）、``write_file``、``write_signal``、``write_doc``、PTC / ``run_code``、
MCP 工具（``mcp__*``）。写类工具一律独占 —— 没有路径级冲突检测（不在本阶段范围）。

## 为什么在 classifier 里校验参数形状

调度器在**执行之前**就要决定调用属于并发组还是独占组。参数形状不对（未知键 /
类型错 / 非法枚举）时，不能乐观地把它放进并行组 —— 非法调用由 ``registry.execute``
按原样拒绝，但它的「拒绝」也要占模型顺序位，独占即可保证顺序语义最简单。
"""

from __future__ import annotations

import os
from typing import Any

from . import tool_limits

__all__ = [
    "read_file_is_concurrency_safe",
    "search_files_is_concurrency_safe",
    "list_dir_is_concurrency_safe",
    "git_is_concurrency_safe",
    "web_search_is_concurrency_safe",
    "session_search_is_concurrency_safe",
]


def _is_int(value: Any) -> bool:
    """严格整数（排除 bool —— ``bool`` 是 ``int`` 的子类）· Strict int, no bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def _only_known_keys(args: dict[str, Any], allowed: frozenset[str]) -> bool:
    """未知参数名 ⇒ 分类器判 False（参数非法视同独占）· Unknown keys ⇒ unsafe."""
    return all(key in allowed for key in args)


# ── read_file ────────────────────────────────────────────────────────────

_READ_FILE_KEYS: frozenset[str] = frozenset({"path", "offset", "limit"})


def read_file_is_concurrency_safe(args: Any) -> bool:
    """``read_file``：纯只读；三类参数类型合法即安全。"""
    if not isinstance(args, dict) or not _only_known_keys(args, _READ_FILE_KEYS):
        return False
    path = args.get("path")
    if path is not None and not isinstance(path, str):
        return False
    offset = args.get("offset")
    if offset is not None and (not _is_int(offset) or offset < 1):
        return False
    limit = args.get("limit")
    if limit is not None and (not _is_int(limit) or limit < 1):
        return False
    return True


# ── search_files ─────────────────────────────────────────────────────────

_SEARCH_FILES_KEYS: frozenset[str] = frozenset(
    {
        "pattern", "path", "target", "file_glob", "output_mode", "limit", "offset", "timeout",
        # 0.8.0 · #232 M3（设计 §4.2）：三个 grep 开关
        "ignore_case", "literal", "context",
    }
)


def search_files_is_concurrency_safe(args: Any) -> bool:
    """``search_files``：只读、进程外子进程执行；参数形状合法即安全。

    三个新开关（``ignore_case`` / ``literal`` / ``context``）同批进来
    （[terminal 的分类与替代工具](../design/terminal-alternatives.md) §4.2）：
    类型/范围不对、或给了**本来就无意义的组合**（``context > 0`` 配 ``target='files'`` /
    ``output_mode != 'content'``）⇒ 判 False（回落独占；非法调用由 handler 按原样拒绝）。
    ``context`` 的上限从 :mod:`tool_limits` 取（**一处登记，别处引用**）。
    """
    if not isinstance(args, dict) or not _only_known_keys(args, _SEARCH_FILES_KEYS):
        return False
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        return False
    path = args.get("path")
    if path is not None and not isinstance(path, str):
        return False
    target = args.get("target", "content")
    if target not in ("content", "files"):
        return False
    file_glob = args.get("file_glob")
    if file_glob is not None and not isinstance(file_glob, str):
        return False
    output_mode = args.get("output_mode", "content")
    if output_mode not in ("content", "files_only", "count"):
        return False
    limit = args.get("limit")
    if limit is not None and (not _is_int(limit) or limit < 1):
        return False
    offset = args.get("offset")
    if offset is not None and (not _is_int(offset) or offset < 0):
        return False
    timeout = args.get("timeout")
    if timeout is not None and (not _is_int(timeout) or timeout < 1):
        return False
    ignore_case = args.get("ignore_case")
    if ignore_case is not None and not isinstance(ignore_case, bool):
        return False
    literal = args.get("literal")
    if literal is not None and not isinstance(literal, bool):
        return False
    context = args.get("context")
    if context is not None and (
        not _is_int(context) or context < 0 or context > tool_limits.SEARCH_CONTEXT_MAX
    ):
        return False
    if target == "files" and (ignore_case or literal):
        return False
    if context and (target == "files" or output_mode != "content"):
        return False
    return True


# ── list_dir ─────────────────────────────────────────────────────────────

_LIST_DIR_KEYS: frozenset[str] = frozenset(
    {"path", "depth", "kind", "sort", "limit", "show_hidden"}
)
_LIST_DIR_KINDS: frozenset[str] = frozenset({"all", "files", "dirs"})
_LIST_DIR_SORTS: frozenset[str] = frozenset({"name", "mtime", "size"})


def list_dir_is_concurrency_safe(args: Any) -> bool:
    """``list_dir``：纯只读目录清单（阻塞遍历在 handler 内走 to_thread）；参数形状合法即安全.

    上界从 :mod:`tool_limits` 取（**一处登记，别处引用**）：超上限的调用判 False
    ⇒ 回落独占（非法调用由 ``registry`` / handler 按原样拒绝）。
    """
    if not isinstance(args, dict) or not _only_known_keys(args, _LIST_DIR_KEYS):
        return False
    path = args.get("path")
    if path is not None and not isinstance(path, str):
        return False
    depth = args.get("depth")
    if depth is not None and (
        not _is_int(depth) or depth < 0 or depth > tool_limits.LIST_DIR_MAX_DEPTH
    ):
        return False
    kind = args.get("kind")
    if kind is not None and kind not in _LIST_DIR_KINDS:
        return False
    sort = args.get("sort")
    if sort is not None and sort not in _LIST_DIR_SORTS:
        return False
    limit = args.get("limit")
    if limit is not None and (
        not _is_int(limit) or limit < 1 or limit > tool_limits.LIST_DIR_MAX_LIMIT
    ):
        return False
    show_hidden = args.get("show_hidden")
    if show_hidden is not None and not isinstance(show_hidden, bool):
        return False
    return True


# ── git ──────────────────────────────────────────────────────────────────

_GIT_KEYS: frozenset[str] = frozenset(
    {
        "action", "repo", "short", "limit", "ref", "stat", "staged", "range",
        "path", "context", "all", "verbose", "timeout",
    }
)
_GIT_ACTIONS: frozenset[str] = frozenset(
    {"status", "log", "diff", "show", "branch_list", "rev_parse"}
)


def git_is_concurrency_safe(args: Any) -> bool:
    """``git``：只读 git 检查（真 async 子进程）；参数形状合法且仓库目录存在即安全.

    设计 §4.3.5：只读 + 参数合法 ⇒ True；**``repo`` 不存在也先判 False** 回落独占
    （路径不存在是廉价 ``stat``，不改状态；``@别名`` 交给 handler 解析，不在此判）。
    上界从 :mod:`tool_limits` 取（**一处登记，别处引用**）：超上限 / 非法枚举 ⇒ False
    （非法调用由 handler / registry 按原样拒绝）。
    """
    if not isinstance(args, dict) or not _only_known_keys(args, _GIT_KEYS):
        return False
    action = args.get("action")
    if action not in _GIT_ACTIONS:
        return False
    repo = args.get("repo")
    if repo is not None:
        if not isinstance(repo, str) or not repo.strip():
            return False
        raw = repo.strip()
        if not raw.startswith("@") and not os.path.isdir(os.path.expanduser(raw)):
            return False
    for key in ("short", "stat", "staged", "all", "verbose"):
        value = args.get(key)
        if value is not None and not isinstance(value, bool):
            return False
    for key in ("ref", "range", "path"):
        value = args.get(key)
        if value is not None and not isinstance(value, str):
            return False
    limit = args.get("limit")
    if limit is not None and (
        not _is_int(limit) or limit < 1 or limit > tool_limits.GIT_LOG_MAX_LIMIT
    ):
        return False
    context = args.get("context")
    if context is not None and (
        not _is_int(context) or context < 0 or context > tool_limits.GIT_DIFF_CONTEXT_MAX
    ):
        return False
    timeout = args.get("timeout")
    if timeout is not None and (
        not _is_int(timeout) or timeout < 1 or timeout > tool_limits.GIT_TIMEOUT_MAX
    ):
        return False
    # 形状与 handler 同源（以 '-' 开头的 ref/path/range 是注入形态 ⇒ 独占）
    ref = args.get("ref")
    if isinstance(ref, str) and ref.startswith("-"):
        return False
    rng = args.get("range")
    if isinstance(rng, str) and (rng.startswith("-") or ".." not in rng):
        return False
    path = args.get("path")
    if isinstance(path, str) and (
        path.startswith("-") or any(ch in path for ch in ("\x00", "\n", "\r"))
    ):
        return False
    return True


# ── web_search（页面抓取，历史名）─────────────────────────────────────────

_WEB_SEARCH_KEYS: frozenset[str] = frozenset({"url", "timeout"})


def web_search_is_concurrency_safe(args: Any) -> bool:
    """``web_search``：纯网络读（真 async httpx）；url 非空、timeout 正整数。"""
    if not isinstance(args, dict) or not _only_known_keys(args, _WEB_SEARCH_KEYS):
        return False
    url = args.get("url")
    if not isinstance(url, str) or not url.strip():
        return False
    timeout = args.get("timeout")
    if timeout is not None and (not _is_int(timeout) or timeout < 1):
        return False
    return True


# ── session_search ───────────────────────────────────────────────────────

_SESSION_SEARCH_KEYS: frozenset[str] = frozenset(
    {"query", "profile", "role", "since", "until", "limit", "session_id", "mode"}
)
_SESSION_ROLES: frozenset[str] = frozenset({"user", "assistant", "tool", "system"})
_SESSION_MODES: frozenset[str] = frozenset({"messages", "sessions"})


def session_search_is_concurrency_safe(args: Any) -> bool:
    """``session_search``：只读会话检索（查询在线程池执行）；参数形状合法即安全。"""
    if not isinstance(args, dict) or not _only_known_keys(args, _SESSION_SEARCH_KEYS):
        return False
    for key in ("query", "profile", "role", "since", "until", "session_id", "mode"):
        value = args.get(key)
        if value is not None and not isinstance(value, str):
            return False
    role = args.get("role")
    if isinstance(role, str) and role.strip() and role.strip().lower() not in _SESSION_ROLES:
        return False
    mode = args.get("mode")
    if isinstance(mode, str) and mode.strip() and mode.strip().lower() not in _SESSION_MODES:
        return False
    limit = args.get("limit")
    if limit is not None and (not _is_int(limit) or limit < 1):
        return False
    return True
