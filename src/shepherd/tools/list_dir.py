"""list_dir — 只读目录清单 · Read-only directory listing

用来看「一个目录里有什么」—— 替代 ``ls`` / ``ls -la`` / ``find``（单动作 · 只读 · 无审批）。
Use this instead of ``ls`` / ``ls -la`` / ``find`` in terminal — one read-only
action, no approval, no command text (so it never enters the SelfGuard command gate).

设计 · Design: docs/design/terminal-alternatives.md §4.1 / §7 M2 / §8.2

## 契约（逐条对齐设计 §4.1）

参数 · Parameters（全部可选）：

  ``path``        目录；省略 ⇒ 当前 Project 主路径（未绑定 ⇒ 进程 cwd）；支持 ``@别名/子路径``。
                  **统一走** ``flow.project_context.resolve_paths``（与 read_file / search_files
                  同一入口：越界照常列 + 结果标注 + 审计，**不硬拒**）。
  ``depth``       0–3（默认 1）。0 = 只列 ``path`` 自身一层；1 = 再列直接子目录一层；依此类推。
                  超 3 **明确拒绝**（不静默截断）。
  ``kind``        ``all`` | ``files`` | ``dirs``（默认 all）。``files`` = 普通文件 + 符号链接。
  ``sort``        ``name`` | ``mtime`` | ``size``（默认 name）。name = 字节序升序；
                  mtime / size = 新 / 大在前（目录无 size ⇒ size 排序时排末尾）。
                  排序在**所有条目取回后**做（稳定：同名 / 同时间 / 同大小按路径升序破平）。
  ``limit``       1–500（默认 200）。超过上限**明确拒绝**（不静默截断）。
  ``show_hidden`` 是否列出点开头条目（默认 false）。

输出 · Output（有界 · 可判别）：

  第一行是头：显示路径（相对化）· depth · sort · 目录/文件计数 · 是否截断（truncated=yes/no）。
  其后每行一条：``<t|d|l> <size|-> <mtime> <name>``
    - ``t`` = 普通文件（regular file）、``d`` = 目录、``l`` = 符号链接（**不跟随**，
      ``os.stat(..., follow_symlinks=False)`` / ``dirent.stat(follow_symlinks=False)``）；
    - 目录名带尾 ``/``；size 列只报 stat 大小，**目录记 ``-``**（不做递归汇总）；
    - 嵌套层（depth ≥ 1）的 ``name`` 是相对 ``path`` 的路径（如 ``sub/inner.py``）。
  末尾：截断时说明「showing N of M」并给下一步（加 ``limit`` / 缩 ``depth`` / 缩 ``path``）；
  另有剪枝 / 不可读 / 遍历上限 / 时间预算的可见尾注（**静默跳过 = 正确性缺陷**）。

错误 · Errors（首行 ``Error:`` 开头 ⇒ ``registry.detect_failure_text`` 记失败）：

  - ``Error: no such directory: <path>``     + 指路 ``list_dir(path=父目录)`` / ``search_files(target="files", …)``
  - ``Error: not a directory: <path>``        + 指路 ``read_file(path=…)``
  - ``Error: permission denied: <path>``
  - 参数超上限 / 非法枚举 ⇒ 执行前拒绝，并写明可用上限（``**本条未执行**``）。

边界 · Bounds（**全部登记在** ``tools/tool_limits.py`` —— 一处登记，别处引用）：
``LIST_DIR_DEFAULT_LIMIT`` / ``LIST_DIR_MAX_LIMIT`` / ``LIST_DIR_MAX_DEPTH`` /
``LIST_DIR_MAX_OUTPUT_BYTES`` / ``LIST_DIR_MAX_VISIT`` / ``LIST_DIR_TIMEOUT``。

不做的 · Not done：shell 展开（无通配符 / 花括号 / 变量 / 管道）、内容读取、递归写、
跟随符号链接、递归大小汇总。硬拒之外的越界 = 照常列 + 标注 + 审计（与 read_file 同口径）。

隐藏 / 剪枝与 ``search_files`` **同源**（单一真源 = ``search_tool.EXCLUDED_DIRS`` +
``search_tool._relaxed_filters``）：点开头条目由 ``show_hidden`` 决定（默认不列）；
重目录（``.git`` / ``node_modules`` / ``venv`` / ``site-packages`` …）默认剪枝，
**显式路径优先** —— ``path`` 落在被剪枝目录内部（或其祖先）时自动放宽
（只取 ``_relaxed_filters`` 的 ``relaxed`` 集合；**隐藏开关只认 ``show_hidden``** ——
否则凡落在点开头目录下的工作区（如进程 cwd 处于隐藏目录中）都会把
``show_hidden=false`` 变成空操作）。

All output is bilingual: 中文 · English.
"""

from __future__ import annotations

from .tool_policy import CLASS_READ, RISK_READ_ONLY, declare

import asyncio
import logging
import os
import stat as stat_module
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..flow import project_context
from . import tool_limits
from .concurrency import list_dir_is_concurrency_safe
from .search_tool import EXCLUDED_DIRS, _relaxed_filters

logger = logging.getLogger(__name__)

#: 合法枚举（与 input_schema 的 enum 逐字一致）
_KINDS: tuple[str, ...] = ("all", "files", "dirs")
_SORTS: tuple[str, ...] = ("name", "mtime", "size")

#: 墙钟预算的检查粒度（每 N 个条目看一次时钟）· deadline check stride
_DEADLINE_STRIDE = 256


# ── 参数校验（执行前拒绝 · 不静默截断）──────────────────────────────────


def _as_int(value: Any) -> int | None:
    """宽松取整（数字字符串也认），排除 bool · lenient int coercion, bools excluded."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in "+-" and text[1:].isdigit():
            return int(text)
        if text.isdigit():
            return int(text)
    return None


def _as_bool(value: Any) -> bool | None:
    """宽松取布尔（True/False 或 'true'/'false'/'1'/'0'）· lenient bool coercion."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    return None


def _normalise_params(
    depth: Any, kind: Any, sort: Any, limit: Any, show_hidden: Any
) -> tuple[int, str, str, int, bool] | str:
    """归一化并校验参数 ⇒ 合法返回五元组，非法返回 ``Error: …`` 文本（**本条未执行**）."""
    max_depth = int(tool_limits.LIST_DIR_MAX_DEPTH)
    max_limit = int(tool_limits.LIST_DIR_MAX_LIMIT)

    norm_depth = 1 if depth is None else _as_int(depth)
    if norm_depth is None or norm_depth < 0 or norm_depth > max_depth:
        return (
            f"Error: invalid 'depth': {depth!r} — allowed 0..{max_depth}"
            f"（0 = 只列 path 本层；{max_depth} = 最多向下 {max_depth} 层）。"
            f"**本条未执行** · nothing was listed — pass an integer in 0..{max_depth}."
        )

    norm_kind = "all" if kind is None else kind
    if not isinstance(norm_kind, str) or norm_kind.strip() not in _KINDS:
        return (
            f"Error: invalid 'kind': {kind!r} — allowed one of {list(_KINDS)}。"
            "**本条未执行** · nothing was listed."
        )
    norm_kind = norm_kind.strip()

    norm_sort = "name" if sort is None else sort
    if not isinstance(norm_sort, str) or norm_sort.strip() not in _SORTS:
        return (
            f"Error: invalid 'sort': {sort!r} — allowed one of {list(_SORTS)}。"
            "**本条未执行** · nothing was listed."
        )
    norm_sort = norm_sort.strip()

    norm_limit = int(tool_limits.LIST_DIR_DEFAULT_LIMIT) if limit is None else _as_int(limit)
    if norm_limit is None or norm_limit < 1 or norm_limit > max_limit:
        return (
            f"Error: invalid 'limit': {limit!r} — allowed 1..{max_limit}。"
            f"**本条未执行** · nothing was listed — pass limit in 1..{max_limit}"
            "（超上限明确拒绝，不静默截断）. Use a smaller depth/path to see more per page."
        )

    norm_hidden = False if show_hidden is None else _as_bool(show_hidden)
    if norm_hidden is None:
        return (
            f"Error: invalid 'show_hidden': {show_hidden!r} — allowed true | false。"
            "**本条未执行** · nothing was listed."
        )

    return norm_depth, norm_kind, norm_sort, norm_limit, norm_hidden


# ── 遍历 · scan ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Entry:
    """一条目录条目；``rel`` 相对 ``path``（目录带尾 ``/``）."""
    rel: str
    kind: str            # "t" 普通文件 · "d" 目录 · "l" 符号链接（不跟随）
    size: int | None     # 目录 None（只报 stat 大小，不做递归汇总）
    mtime: float


@dataclass
class _Scan:
    """一次遍历的产物与**可见**的截断/跳过计数."""
    entries: list[_Entry]
    relaxed: frozenset[str] = frozenset()
    hidden_skipped: int = 0
    pruned_skipped: int = 0
    unreadable: int = 0
    visit_capped: bool = False
    timed_out: bool = False


def _kind_matches(kind: str, kind_code: str) -> bool:
    if kind == "all":
        return True
    if kind == "dirs":
        return kind_code == "d"
    return kind_code != "d"          # files ⇒ 普通文件 + 符号链接


def _scan(root: Path, *, depth: int, kind: str, show_hidden: bool) -> _Scan:
    """按层 BFS 遍历目录（**不跟随符号链接**；有界：visit 上限 + 墙钟预算）.

    根目录自身不可读 ⇒ ``OSError`` 向上抛（调用方转成 ``Error: permission denied``）。
    子目录 / 条目不可读 ⇒ 记 ``unreadable`` 并在尾注里说明（不静默）。
    """
    _hidden_root, relaxed = _relaxed_filters(root)
    visit_cap = int(tool_limits.LIST_DIR_MAX_VISIT)
    deadline = time.monotonic() + float(tool_limits.LIST_DIR_TIMEOUT)
    out = _Scan(entries=[], relaxed=relaxed)

    visited = 0
    queue: list[tuple[Path, str, int]] = [(root, "", 0)]
    index = 0
    while index < len(queue):
        current, prefix, level = queue[index]
        index += 1
        is_root = level == 0 and not prefix
        try:
            iterator = os.scandir(current)
        except OSError:
            if is_root:
                raise
            out.unreadable += 1
            continue
        with iterator:
            for dirent in iterator:
                if visited % _DEADLINE_STRIDE == 0 and time.monotonic() >= deadline:
                    out.timed_out = True
                    return out
                visited += 1
                if visited > visit_cap:
                    out.visit_capped = True
                    return out

                name = dirent.name
                try:
                    is_dir = dirent.is_dir(follow_symlinks=False)
                    is_link = dirent.is_symlink()
                except OSError:
                    out.unreadable += 1
                    continue

                # 隐藏条目（点开头）：默认不列 —— 只认 show_hidden（显式 path 落在隐藏
                # 目录下时，列的是它的子项，子项的点开头条目仍按本开关决定）
                if name.startswith(".") and not show_hidden:
                    out.hidden_skipped += 1
                    continue
                # 重目录默认剪枝；显式路径命中该名字时放宽（与 search_files 同源）
                if is_dir and name in EXCLUDED_DIRS and name not in relaxed:
                    out.pruned_skipped += 1
                    continue

                code = "d" if is_dir else ("l" if is_link else "t")
                if _kind_matches(kind, code):
                    try:
                        st = dirent.stat(follow_symlinks=False)
                    except OSError:
                        out.unreadable += 1
                        st = None
                    if st is not None:
                        out.entries.append(
                            _Entry(
                                rel=f"{prefix}{name}{'/' if is_dir else ''}",
                                kind=code,
                                size=None if is_dir else int(st.st_size),
                                mtime=float(st.st_mtime),
                            )
                        )
                if is_dir and level < depth:
                    queue.append((Path(dirent.path), f"{prefix}{name}/", level + 1))
    return out


def _name_key(entry: _Entry) -> tuple[str, str]:
    """name 排序键：目录按去掉尾 ``/`` 的名字参与比较（``x/`` 排在 ``x.txt`` 前）."""
    return (entry.rel.rstrip("/"), entry.rel)


def _sort_entries(entries: list[_Entry], sort: str) -> list[_Entry]:
    """排序（在所有条目取回后做；平手按路径升序 ⇒ 结果确定、可复现）."""
    if sort == "mtime":
        return sorted(entries, key=lambda e: (-e.mtime, _name_key(e)))
    if sort == "size":
        # 目录没有 size ⇒ 排末尾；同大小按路径升序
        return sorted(entries, key=lambda e: (e.size is None, -(e.size or 0), _name_key(e)))
    return sorted(entries, key=_name_key)


# ── 输出组装 · render ───────────────────────────────────────────────────


def _display_path(root: Path) -> str:
    """显示路径（相对化）：在 cwd 之下给相对路径，否则给绝对路径."""
    try:
        return str(root.relative_to(Path.cwd().resolve()))
    except (OSError, ValueError):
        return str(root)


def _format_entry(entry: _Entry) -> str:
    size = "-" if entry.size is None else str(entry.size)
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(entry.mtime))
    return f"{entry.kind} {size} {stamp} {entry.rel}"


def _notes(scan: _Scan) -> list[str]:
    """尾注（截断 / 跳过 / 放宽都要说出来 —— 静默 = 看不见的错）."""
    notes: list[str] = []
    if scan.relaxed:
        notes.append(
            f"ℹ️ 显式路径命中排除规则 ⇒ 已放宽：{'、'.join(sorted(scan.relaxed))}（显式路径优先）"
            " · explicit path wins over the default pruning"
        )
    if scan.hidden_skipped or scan.pruned_skipped:
        bits: list[str] = []
        if scan.hidden_skipped:
            bits.append(f"隐藏条目 {scan.hidden_skipped} 个")
        if scan.pruned_skipped:
            bits.append(f"重目录 {scan.pruned_skipped} 个")
        notes.append(
            f"🛡️ 已跳过 {'、'.join(bits)}（点开头默认隐藏 / 重目录默认剪枝：.git·node_modules·venv·…）"
            " · pass show_hidden=true or the directory itself as `path` to list inside"
        )
    if scan.unreadable:
        notes.append(f"⚠️ {scan.unreadable} 个条目/目录不可读（permission denied），已跳过")
    if scan.visit_capped:
        notes.append(
            f"⚠️ 已达遍历访问上限 {int(tool_limits.LIST_DIR_MAX_VISIT):,} 条 —— 结果不完整"
            "（缩小 depth 或 path）· visit cap reached; narrow depth/path"
        )
    if scan.timed_out:
        notes.append(
            f"⚠️ 遍历超过 {int(tool_limits.LIST_DIR_TIMEOUT)}s 墙钟预算 —— 结果不完整"
            "（缩小 depth 或 path）· time budget exceeded; narrow depth/path"
        )
    return notes


def _render(
    display: str,
    *,
    depth: int,
    sort: str,
    dirs: int,
    files: int,
    total: int,
    page_lines: list[str],
    notes: list[str],
) -> str:
    """组装最终输出：头 + 条目行 + 尾注，严格 ≤ ``LIST_DIR_MAX_OUTPUT_BYTES``.

    「截断」有两种（条数上限 / 输出字节上限）—— **两种都写进输出**（``truncated=yes``
    与尾标），因为静默截断与「就只有这么多」在文本上不可区分。
    """
    max_bytes = int(tool_limits.LIST_DIR_MAX_OUTPUT_BYTES)
    shown = len(page_lines)
    limit_truncated = total > shown

    def header(truncated: bool) -> str:
        return (
            f"📂 list_dir · {display} · depth={depth} · sort={sort}"
            f" · dirs={dirs} · files={files} · truncated={'yes' if truncated else 'no'}"
        )

    def size_of(parts: list[str]) -> int:
        return sum(len(part.encode("utf-8")) + 1 for part in parts)

    all_notes = list(notes)
    if limit_truncated:
        all_notes.append(
            f"⚠️ showing {shown} of {total} —— 还有 {total - shown} 条未列出"
            f"（加 limit（≤ {int(tool_limits.LIST_DIR_MAX_LIMIT)}）/ 缩小 depth / 缩小 path）"
            " · raise limit, reduce depth or narrow path"
        )

    parts = [header(limit_truncated), *page_lines, *all_notes]
    if size_of(parts) <= max_bytes:
        return "\n".join(parts)

    # 字节上限：丢尾部条目 + 尾标；truncated 翻成 yes（头与尾一致）
    kept = list(page_lines)
    dropped = 0
    while kept:
        kept.pop()
        dropped += 1
        tail = (
            f"✂️ 已达输出上限 {max_bytes:,} 字节 —— 丢弃后 {dropped} 条"
            " · output capped at max_bytes; narrow path / depth"
        )
        parts = [header(True), *kept, *all_notes, tail]
        if size_of(parts) <= max_bytes:
            return "\n".join(parts)
    tail = f"✂️ 已达输出上限 {max_bytes:,} 字节 · output capped at max_bytes"
    return "\n".join([header(True), *all_notes, tail])


# ── main handler ─────────────────────────────────────────────────────────

_NOT_A_DIR_HINT = (
    "Error: not a directory: {shown}\n"
    "   💡 读单个文件用 read_file(path=\"<文件>\")；看所在目录用 list_dir(path=\"<父目录>\")"
    " · use read_file(path=\"<file>\") for a single file, or list_dir(path=\"<parent>\") "
    "for its directory"
)


def _list_dir_sync(
    path: str = "",
    depth: Any = 1,
    kind: Any = "all",
    sort: Any = "name",
    limit: Any = tool_limits.LIST_DIR_DEFAULT_LIMIT,
    show_hidden: Any = False,
) -> str:
    """``list_dir`` 的同步主体（在 ``asyncio.to_thread`` 里跑）.

    本工具声明了 ``is_concurrency_safe`` ⇒ 并行组里必须真的重叠：``os.scandir`` /
    ``stat`` 都是阻塞调用，留在事件循环上是「假并发」（docs/design/tool-call-scheduling.md）。
    """
    normalised = _normalise_params(depth, kind, sort, limit, show_hidden)
    if isinstance(normalised, str):
        return normalised                    # 参数非法 ⇒ 执行前拒绝（本条未执行）
    norm_depth, norm_kind, norm_sort, norm_limit, norm_hidden = normalised

    # 唯一入口：项目上下文解析（省略 ⇒ Project 主路径；未绑定 ⇒ 进程 cwd）
    res = project_context.resolve_paths(path or None, tool="list_dir", multiple=False)
    root = Path(res.target)
    shown = (path or "").strip() or _display_path(root)

    def fail(message: str) -> str:
        return project_context.annotate(message, res)

    try:
        root_stat = root.stat()
    except FileNotFoundError:
        return fail(
            f"Error: no such directory: {shown}\n"
            "   💡 看上级目录：list_dir(path=\"<父目录>\")；按名字找："
            "search_files(target=\"files\", pattern=\"<名字>\")"
            " · list_dir(path=\"<parent>\") for the parent, or find by name with "
            "search_files(target=\"files\", pattern=\"<name>\")"
        )
    except PermissionError:
        return fail(f"Error: permission denied: {shown}")
    except NotADirectoryError:
        return fail(_NOT_A_DIR_HINT.format(shown=shown))
    except OSError as exc:
        return fail(f"Error: cannot read directory: {shown}: {exc}")
    if not stat_module.S_ISDIR(root_stat.st_mode):
        return fail(_NOT_A_DIR_HINT.format(shown=shown))

    try:
        scan = _scan(root, depth=norm_depth, kind=norm_kind, show_hidden=norm_hidden)
    except PermissionError:
        return fail(f"Error: permission denied: {shown}")
    except OSError as exc:
        return fail(f"Error: cannot read directory: {shown}: {exc}")

    entries = _sort_entries(scan.entries, norm_sort)
    total = len(entries)
    dirs = sum(1 for entry in entries if entry.kind == "d")
    files = total - dirs
    page_lines = [_format_entry(entry) for entry in entries[:norm_limit]]
    text = _render(
        _display_path(root),
        depth=norm_depth,
        sort=norm_sort,
        dirs=dirs,
        files=files,
        total=total,
        page_lines=page_lines,
        notes=_notes(scan),
    )
    return fail(text)


async def list_dir(
    path: str = "",
    depth: int = 1,
    kind: str = "all",
    sort: str = "name",
    limit: int = tool_limits.LIST_DIR_DEFAULT_LIMIT,
    show_hidden: bool = False,
) -> str:
    """列出一个目录里有什么 · List what is in a directory (read-only).

    替代 ``ls`` / ``ls -la`` / ``find``；单动作、只读、无命令文本（因此不进 SelfGuard
    的命令闸门，见 docs/design/terminal-alternatives.md §5.2）。

    Args:
        path: 目录；省略 ⇒ 当前 Project 主路径（未绑定 ⇒ 进程 cwd）；支持 ``@别名/子路径``。
        depth: 0–3（默认 1）。0 = 只列本层；1 = 再列直接子目录一层；超 3 拒绝。
        kind: ``all`` | ``files`` | ``dirs``（默认 all）。
        sort: ``name`` | ``mtime`` | ``size``（默认 name）。
        limit: 最多返回条目（默认 200，上限 500；超限拒绝）。
        show_hidden: 是否列出点开头条目（默认 False）。

    Returns:
        头部行 + ``<t|d|l> <size|-> <mtime> <name>`` 条目行 + 尾注（截断 / 跳过 / 放宽）。
        错误路径以 ``Error:`` 开头（可判别为失败）+ 下一步指路。
    """
    return await asyncio.to_thread(
        _list_dir_sync, path, depth, kind, sort, limit, show_hidden
    )


# ── tool definition ──────────────────────────────────────────────────────

list_dir_tool: dict[str, Any] = {
    "name": "list_dir",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 列目录：只读、汇总回合可用（与 read_file / search_files 同一档）。
    "policy": declare(
        tool="list_dir",
        sole={"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
    ),
    "description": (
        "Use this instead of ls / ls -la / find in terminal. "
        "列目录 · List what is in a directory (single action, read-only, no approval). "
        "Parameter to flag mapping: `show_hidden=true` ↔ `ls -a`; "
        "`kind='dirs'` / `kind='files'` ↔ directory/file filter; "
        "`sort='mtime'` ↔ `ls -t`; `sort='size'` ↔ `ls -S`; "
        "`depth` (0–3, default 1) ↔ `find -maxdepth` (0 = this directory only). "
        "Output: a header line (display path, depth, sort, dirs/files counts, truncated yes/no), "
        "then one line per entry `<t|d|l> <size|-> <mtime> <name>` — t = regular file, "
        "d = directory (name ends with `/`), l = symlink (NOT followed; its target is never read); "
        "size is the stat size, `-` for directories (no recursive totals); nested names are "
        "paths relative to `path`. "
        "Bounds: `limit` default 200 / max 500, `depth` max 3 — values above the max are "
        "rejected up front (never silently truncated); output is hard-capped at 50000 bytes; "
        "at most 20000 entries are visited and the walk has a 5s wall-clock budget. "
        "Heavy dirs (.git/node_modules/venv/site-packages/caches …) are pruned and dot entries "
        "hidden by default — pass the directory itself as `path` (or show_hidden=true) to relax. "
        "Project context: with a Project bound, an omitted `path` means its primary path and "
        "`@<alias>/sub` aliases work; paths outside the project are still listed and marked. "
        "Without a Project an omitted `path` means the process cwd. "
        "No glob/shell expansion, no content reading, no recursion past `depth`. "
        "Use search_files for name/content matching and read_file for a single file."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "目录 · Directory to list (not a file). "
                    "省略 ⇒ 当前 Project 主路径（无 Project ⇒ 进程 cwd）。"
                    "支持别名 @<name>/路径。"
                ),
            },
            "depth": {
                "type": "integer",
                "minimum": 0,
                "maximum": tool_limits.LIST_DIR_MAX_DEPTH,
                "default": 1,
                "description": (
                    "向下层数 0–3（默认 1）· Levels to descend (0 = this directory only, "
                    "1 = plus direct subdirectories, …; max 3 — above that is refused)."
                ),
            },
            "kind": {
                "type": "string",
                "enum": list(_KINDS),
                "default": "all",
                "description": (
                    "条目类型过滤 · Entry kind: 'all' (default), 'files' (regular files + symlinks), "
                    "'dirs' (directories only)."
                ),
            },
            "sort": {
                "type": "string",
                "enum": list(_SORTS),
                "default": "name",
                "description": (
                    "排序 · Order: 'name' (byte order ascending, default), "
                    "'mtime' (newest first), 'size' (largest first; directories last)."
                ),
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": tool_limits.LIST_DIR_MAX_LIMIT,
                "default": tool_limits.LIST_DIR_DEFAULT_LIMIT,
                "description": (
                    "最多返回条目 · Max entries to return (default 200, max 500; "
                    "above the max is refused, not silently truncated)."
                ),
            },
            "show_hidden": {
                "type": "boolean",
                "default": False,
                "description": (
                    "是否列出点开头条目（默认 false）· Include dot-prefixed entries "
                    "(like `ls -a`). Heavy dirs stay pruned unless passed as `path`."
                ),
            },
        },
    },
    "handler": list_dir,
    # 并发安全分类器（可选声明 · docs/design/tool-call-scheduling.md）
    "is_concurrency_safe": list_dir_is_concurrency_safe,
}
