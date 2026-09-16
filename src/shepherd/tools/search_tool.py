"""search_files — 文件搜索 · File Search

按内容搜索文件，或按文件名模式查找文件。
Search file contents by regex, or find files by glob pattern.

target='content' → 正则搜索文件内容（rg 回退 Python re）
target='files'   → glob 模式查找文件名（按修改时间排序）

All output is bilingual: Chinese · English.
"""

from __future__ import annotations

import fnmatch
import functools
import logging
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger(__name__)

# ── 内容搜索硬保护 · Content-search hard limits ──────────────
#
# 事故 · Incident (2026-09-16 18:33:57)：全机 OOM（global_oom）。
#   shepherd-listener.service 的 python3 进程 anon-rss 3.22 GB 被内核击杀
#   —— 全机仅 3.6 GiB，且当时 swap 已用 88% ⇒ 无换页余量 ⇒ 直接 global OOM，
#   同机其他 Agent 一起受牵连。
#
# 触发链 · Trigger chain：
#   ① 本机无 rg ⇒ 内容搜索静默回退到 _search_with_python_re()；
#   ② 回退路径此前无任何上限 ⇒ read_text() 全量读入 + splitlines() 再复制一份；
#   ③ $HOME 下有 321,879 个文件，其中有 738 MB 的 profile state.db
#      ⇒ 单次命中即约 1.5–3 GB ⇒ 一次就够把整机打崩。
#
# 因此内容搜索强制三重硬保护（缺一不可）· Three hard guards, all mandatory：
#   ① 文件大小上限 —— 超过 MAX_CONTENT_FILE_BYTES 直接跳过并计数
#      (oversized files are skipped and counted, never opened)；
#   ② 二进制 / 非文本排除 —— 扩展名黑名单 + NUL 字节嗅探双重判定
#      (suffix blacklist + NUL-byte sniff)；
#   ③ 大目录剪枝 + 流式遍历 —— 不再 sorted() 全量物化，边遍历边提前退出
#      (prune heavy dirs, stream candidates, early-exit)。
#
# 数字论证 · Why the peak stays bounded：单文件上限 5 MB ⇒ 任一单文件处理的
#   峰值增量 ≲ 20 MB（bytes + str + 单行），且**与文件总数无关**（不再全量物化）
#   ⇒ 对照验收「峰值 RSS 增量 ≤ 200 MB」。
MAX_CONTENT_FILE_BYTES = 5 * 1024 * 1024   # 5 MB · 超过即跳过（skipped_large）
MAX_CONTENT_FILE_MB = MAX_CONTENT_FILE_BYTES // (1024 * 1024)
_BINARY_SNIFF_BYTES = 8192                 # 嗅探窗口 · NUL-byte sniff window
_MAX_MATCH_LINE_CHARS = 1000               # 单条结果行上限 · per-match line cap
                                           # （防 minified 单行把结果撑成 MB 级）

# 明确的二进制扩展名黑名单 · Explicitly binary extensions
_BINARY_SUFFIXES = frozenset({
    # 数据库 / 索引 / 包 · databases, indexes, packs
    ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".mdb",
    ".pack", ".idx", ".rev", ".bitmap",
    # 镜像 / 归档 / 压缩 · disk images, archives
    ".img", ".iso", ".dmg", ".zip", ".gz", ".bz2", ".xz", ".tar", ".tgz",
    ".7z", ".rar", ".whl", ".jar", ".war",
    # 可执行 / 目标 / 字节码 · binaries
    ".so", ".dylib", ".dll", ".exe", ".o", ".a", ".pyc", ".pyo",
    ".class", ".node", ".wasm",
    # 媒体 / 字体 · media, fonts
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff",
    ".mp3", ".mp4", ".wav", ".mov", ".avi", ".webm", ".ogg", ".flac",
    ".ttf", ".otf", ".woff", ".woff2", ".eot",
    # 文档（压缩容器）· packaged documents
    ".pdf", ".docx", ".xlsx", ".pptx", ".odt", ".ods",
})

# 整棵剪掉的大目录 · Whole subtrees pruned during traversal
#
# 注意 · Note：刻意**不**排除 .hermes —— Agent 需要搜自己的配置与技能；
#   .hermes 下的重文件（state.db / *.pack）由扩展名黑名单逐文件拦下，
#   而不是把整个 .hermes 从搜索结果里抹掉（那会修成「搜不到」）。
_SKIP_DIR_NAMES = frozenset({
    ".git", ".hg", ".svn",
    "node_modules", "bower_components",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
    ".venv", "venv", "virtualenv", "site-packages", "dist-packages",
    ".cache", ".npm", ".yarn", ".pnpm-store", ".cargo", ".rustup", ".gradle",
    ".idea", ".vscode",
})


def _ignore_walk_error(_exc: OSError) -> None:
    """os.walk 遇无权目录时静默跳过（不改语义，只是不让它抛）· Swallow walk errors."""
    return None


# ── Suppress stderr from rg when no matches ──────────────────
@functools.lru_cache(maxsize=1)
def _has_rg() -> bool:
    """Check if ripgrep is available on the system (cached per process)."""
    try:
        subprocess.run(
            ["rg", "--version"],
            capture_output=True, text=True, timeout=2,
        )
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def _rg_missing_hint() -> str:
    """rg 缺失时的**可发现**提示 —— 绝不静默降级。
    Discoverable hint when ripgrep is absent — never degrade silently.

    背景 · Why：本机曾长期无 rg，于是每一次内容搜索都静默走「又慢又危险」的
    Python 回退路径，直到 2026-09-16 把整机打 OOM 才有人发现。
    Silent fallback = invisible risk. 提示必须出现在返回值里（模型/人都能看到），
    同时落一条 logger.warning（网关日志可查）。
    """
    return (
        "⚠️ 未检测到 ripgrep(rg)：内容搜索已回退到 Python 引擎（更慢、且受大小/二进制"
        f"上限保护，单文件 > {MAX_CONTENT_FILE_MB} MB 会被跳过）\n"
        "   ripgrep (rg) not found — falling back to the Python engine "
        f"(slower, size-capped: files > {MAX_CONTENT_FILE_MB} MB are skipped)\n"
        "   建议安装 · Install: sudo apt-get install -y ripgrep   "
        "(或 · or: cargo install ripgrep)"
    )


def _search_with_rg(
    pattern: str,
    search_path: Path,
    file_glob: str | None = None,
    limit: int = 50,
) -> list[str]:
    """Run ripgrep and return matches as formatted lines."""
    args: list[str] = [
        "rg", "--line-number", "--no-heading",
        "--max-count", str(limit),
    ]
    if file_glob:
        args.extend(["--glob", file_glob])
    args.extend([pattern, str(search_path)])

    try:
        result = subprocess.run(
            args,
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode == 1:
            return []  # no matches (rg exits 1 for no matches)
        lines = result.stdout.strip().split("\n")
        return [l for l in lines if l]
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []


def _is_binary_suffix(fpath: Path) -> bool:
    """扩展名黑名单判定（零 IO）· Suffix-blacklist check (no IO)."""
    name = fpath.name.lower()
    return any(name.endswith(suffix) for suffix in _BINARY_SUFFIXES)


def _read_text_bounded(fpath: Path) -> str | None:
    """有界读取 + NUL 字节嗅探 · Bounded read with NUL-byte sniff.

    与旧实现的关键差别 · vs the old ``read_text()``：
      先嗅探前 8 KB，命中 NUL 立即判定二进制并放弃（不读全文）；
      再去读**上限之内**的剩余内容 ⇒ 峰值内存始终被 MAX_CONTENT_FILE_BYTES 封顶，
      与文件真实大小无关（旧实现在这里对 738 MB 的 state.db 读全文 + splitlines）。

    Returns:
        文本（含替换字符）；判定为二进制则 None。
        Decoded text, or None when the file looks binary.
    """
    with fpath.open("rb") as fh:
        head = fh.read(_BINARY_SNIFF_BYTES)
        if b"\x00" in head:
            return None
        rest = fh.read(MAX_CONTENT_FILE_BYTES)
    return (head + rest).decode("utf-8", errors="replace")


def _iter_lines(text: str) -> Iterator[str]:
    """惰性按行切分 · Lazy line split (no full list of lines).

    旧实现把全文按 "\\n" 一次性切开 —— 对 5 MB 文本会再物化一份「所有行」的列表。
    The old code split the whole text in one go, materialising a list of every line.
    这里改成 str.find 游标推进，每次只产出一行 ⇒ 额外内存 ≲ 最长单行。
    行号语义与旧实现一致（含结尾空行）· Line numbering matches the old behaviour.
    """
    start = 0
    while True:
        idx = text.find("\n", start)
        if idx < 0:
            yield text[start:]
            return
        yield text[start:idx]
        start = idx + 1


def _match_glob(fpath: Path, root: Path, glob_pattern: str) -> bool:
    """文件名 glob 过滤（等价旧 rglob 的名字语义）· Filename glob filter."""
    if glob_pattern in ("", "*", "**", "**/*"):
        return True
    if fnmatch.fnmatch(fpath.name, glob_pattern):
        return True
    try:
        rel = fpath.relative_to(root).as_posix()
    except ValueError:
        return False
    return fnmatch.fnmatch(rel, glob_pattern)


def _iter_candidate_files(
    root: Path,
    glob_pattern: str,
    stats: dict[str, int],
) -> Iterator[Path]:
    """流式产出候选文件 —— **不物化全量路径列表** · Stream candidates, never materialise.

    与旧实现的差别 · vs the old ``for fpath in sorted(root.rglob(glob))``：
      - 旧：先把 321,879 个路径全部物化、再全量排序，然后才开始逐个判断
        ⇒ 内存与「文件总数」成正比（这就是 OOM 的第一个乘数）；
      - 新：os.walk 边遍历边产出，``dirnames[:]`` 原地剪枝（大目录整棵不进），
        调用方一旦拿够结果即可 break ⇒ 内存与文件总数**解耦**。
    """
    for dirpath, dirnames, filenames in os.walk(
        root, onerror=_ignore_walk_error, followlinks=False
    ):
        pruned: list[str] = []
        for name in dirnames:
            if name in _SKIP_DIR_NAMES:
                stats["skipped_dirs"] += 1
            else:
                pruned.append(name)
        dirnames[:] = sorted(pruned)   # 原地剪枝 · prune in place
        for filename in sorted(filenames):
            fpath = Path(dirpath, filename)
            if _match_glob(fpath, root, glob_pattern):
                yield fpath


def _search_with_python_re(
    pattern: str,
    search_path: Path,
    file_glob_str: str | None = None,
    limit: int = 50,
) -> tuple[list[str], dict[str, int]]:
    """回退引擎：Python re 内容搜索（带三重硬保护）。

    Fallback engine: regex content search with three hard guards.

    ⚠️ 此函数是在 2026-09-16 全机 OOM 事故后加固的 —— 任何改动都必须保持：
      ① 单文件大小上限；② 二进制排除；③ 流式遍历 + 提前退出。
      Any change MUST keep all three guards (see module docstring).

    Returns:
        (matches, stats)。stats 键 · keys：``skipped_large`` / ``skipped_binary``
        / ``skipped_dirs`` / ``skipped_unreadable`` / ``scanned_files``。
    """
    stats: dict[str, int] = {
        "scanned_files": 0,
        "skipped_large": 0,
        "skipped_binary": 0,
        "skipped_dirs": 0,
        "skipped_unreadable": 0,
    }
    try:
        compiled = re.compile(pattern)
    except re.error:
        return [], stats

    results: list[str] = []
    glob_pattern = file_glob_str or "*"

    for fpath in _iter_candidate_files(search_path, glob_pattern, stats):
        if len(results) >= limit:            # ① 提前退出 · early exit
            break
        if _is_binary_suffix(fpath):         # ② 扩展名黑名单 · suffix blacklist
            stats["skipped_binary"] += 1
            continue
        try:
            st = fpath.stat()
        except OSError:
            stats["skipped_unreadable"] += 1
            continue
        if not stat.S_ISREG(st.st_mode):     # fifo / socket / 断裂软链
            stats["skipped_unreadable"] += 1
            continue
        if st.st_size > MAX_CONTENT_FILE_BYTES:   # ① 大小上限 · size cap
            stats["skipped_large"] += 1
            continue
        try:
            text = _read_text_bounded(fpath)      # ② NUL 嗅探 · binary sniff
        except (PermissionError, OSError):
            stats["skipped_unreadable"] += 1
            continue
        if text is None:
            stats["skipped_binary"] += 1
            continue
        stats["scanned_files"] += 1
        rel = fpath.relative_to(search_path)
        for lineno, line in enumerate(_iter_lines(text), start=1):
            if compiled.search(line):
                snippet = line.rstrip()
                if len(snippet) > _MAX_MATCH_LINE_CHARS:
                    snippet = snippet[:_MAX_MATCH_LINE_CHARS] + " …[截断 · truncated]"
                results.append(f"{rel}:{lineno}:{snippet}")
                if len(results) >= limit:
                    break

    return results, stats


def _format_guard_note(stats: dict[str, int]) -> str | None:
    """把「跳过了什么」讲清楚 · Report what the guards skipped.

    保护必须**可观测**：静默跳过等于「修成搜不到」，所以只要跳过任何东西，
    就在结果里带一行计数（模型能据此判断是否需要换目录/换工具）。
    """
    parts: list[str] = []
    if stats.get("skipped_large"):
        parts.append(
            f"跳过 {stats['skipped_large']} 个超大文件(> {MAX_CONTENT_FILE_MB} MB)"
            f" · skipped {stats['skipped_large']} oversized files"
        )
    if stats.get("skipped_binary"):
        parts.append(
            f"跳过 {stats['skipped_binary']} 个二进制/非文本文件"
            f" · skipped {stats['skipped_binary']} binary files"
        )
    if stats.get("skipped_dirs"):
        parts.append(
            f"剪枝 {stats['skipped_dirs']} 个大目录(.git/node_modules/venv/.cache 等)"
            f" · pruned {stats['skipped_dirs']} heavy dirs"
        )
    if stats.get("skipped_unreadable"):
        parts.append(
            f"跳过 {stats['skipped_unreadable']} 个不可读/非常规文件"
            f" · skipped {stats['skipped_unreadable']} unreadable files"
        )
    if not parts:
        return None
    return "🛡️ 硬保护生效 · Guards: " + "；".join(parts)


def _search_files_by_glob(
    pattern: str,
    search_path: Path,
    limit: int = 50,
) -> list[str]:
    """Find files by glob pattern, sorted by modification time (newest first)."""
    matches: list[tuple[Path, float]] = []
    for fpath in search_path.rglob(pattern):
        if fpath.is_file():
            mtime = fpath.stat().st_mtime
            matches.append((fpath, mtime))

    # Sort by mtime descending (newest first)
    matches.sort(key=lambda x: x[1], reverse=True)

    results: list[str] = []
    for fpath, _ in matches[:limit]:
        rel = fpath.relative_to(search_path)
        results.append(str(rel))
    return results


# ── main handler ─────────────────────────────────────────────


async def search_files(
    pattern: str,
    path: str = ".",
    target: str = "content",
    file_glob: str | None = None,
    output_mode: str = "content",
    limit: int = 50,
) -> str:
    """搜索文件内容或文件名 · Search file contents or filenames.

    Args:
        pattern: 搜索模式（内容搜索用正则，文件搜索用 glob）
                 Search pattern (regex for content, glob for files).
        path: 搜索目录 · Search directory (default: current working dir).
        target: 'content'（搜索文件内容）| 'files'（搜索文件名）.
        file_glob: 内容搜索时的文件名过滤 · Filter by filename glob.
        output_mode: 'content'（全文+行号）| 'files_only'（仅路径）| 'count'（计数）.
        limit: 最大结果数 · Max results (default: 50).

    Returns:
        Bilingual search results.
    """
    search_path = Path(path).resolve()

    if not search_path.exists():
        return f"❌ 目录不存在 · Directory not found: {path}"

    if not search_path.is_dir():
        return f"❌ 路径不是目录 · Path is not a directory: {path}"

    if target == "files":
        # ── File name search ──
        matches = _search_files_by_glob(pattern, search_path, limit)

        if not matches:
            return (
                f"❌ 未找到匹配 · No matches found\n"
                f"   模式 · Pattern: {pattern}\n"
                f"   目录 · Directory: {path}"
            )

        if output_mode == "count":
            return f"🔍 找到 {len(matches)} 个文件 · Found {len(matches)} files"

        lines = [f"🔍 找到 {len(matches)} 个文件 · Found {len(matches)} files"]
        lines.extend(f"   {m}" for m in matches)
        return "\n".join(lines)

    else:
        # ── Content search ──
        stats: dict[str, int] = {}
        if _has_rg():
            matches = _search_with_rg(pattern, search_path, file_glob, limit)
            engine = "rg"
        else:
            # ⚠️ 绝不静默降级 · never degrade silently —— rg 缺失必须可发现
            # （2026-09-16 OOM 事故的根因之一就是这条回退路径静默存在）
            matches, stats = _search_with_python_re(
                pattern, search_path, file_glob, limit
            )
            engine = "re"
            logger.warning(
                "search_files 内容搜索回退 Python 引擎（ripgrep 不可用）"
                " · fell back to Python engine (rg unavailable): pattern=%r path=%s stats=%s",
                pattern, search_path, stats,
            )

        # 保护与降级都必须**可观测** · both the fallback and the guards are visible
        notes: list[str] = []
        if engine == "re":
            notes.append(_rg_missing_hint())
        guard_note = _format_guard_note(stats)
        if guard_note:
            notes.append(guard_note)

        if not matches:
            return "\n".join(
                [
                    *notes,
                    "❌ 未找到匹配 · No matches found",
                    f"   模式 · Pattern: {pattern}",
                    f"   目录 · Directory: {path}",
                    f"   引擎 · Engine: {engine}",
                ]
            )

        if output_mode == "count":
            return "\n".join(
                [
                    *notes,
                    f"🔍 找到 {len(matches)} 个匹配 · Found {len(matches)} matches"
                    f"  (引擎 · Engine: {engine})",
                ]
            )

        if output_mode == "files_only":
            files = sorted(set(m.split(":")[0] for m in matches))
            lines = [
                *notes,
                f"🔍 涉及 {len(files)} 个文件 · {len(files)} files matched"
                f"  (引擎 · Engine: {engine})",
            ]
            lines.extend(f"   {f}" for f in files)
            return "\n".join(lines)

        # default: content mode (full line + line number)
        lines = [
            *notes,
            f"🔍 找到 {len(matches)} 个匹配 · Found {len(matches)} matches"
            f"  (引擎 · Engine: {engine})",
        ]
        lines.extend(f"   {m}" for m in matches)
        return "\n".join(lines)


# ── tool definition ──────────────────────────────────────────

search_files_tool: dict[str, Any] = {
    "name": "search_files",
    "description": (
        "Use this instead of grep/rg/find in terminal. "
        "搜索文件内容或文件名 · Search file contents or find files by name. "
        "Uses ripgrep (rg) for content search with Python re as fallback. "
        "For filename search, uses glob patterns sorted by modification time. "
        "Returns bilingual (中文 · English) results. "
        "Supports output modes: content (full match with line number), "
        "files_only (matched file paths), count (match count)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": (
                    "搜索模式 · Search pattern. "
                    "For target='content': regex pattern. "
                    "For target='files': glob pattern (e.g., '*.py', '*config*')."
                ),
            },
            "path": {
                "type": "string",
                "description": "搜索目录 · Directory to search (default: current dir).",
                "default": ".",
            },
            "target": {
                "type": "string",
                "enum": ["content", "files"],
                "description": (
                    "'content' 搜索文件内容（正则）· search inside files (regex). "
                    "'files' 搜索文件名（glob）· find files by name (glob)."
                ),
                "default": "content",
            },
            "file_glob": {
                "type": "string",
                "description": (
                    "文件名过滤（仅 target='content' 时生效）· "
                    "Filter by filename glob when searching content (e.g., '*.py')."
                ),
            },
            "output_mode": {
                "type": "string",
                "enum": ["content", "files_only", "count"],
                "description": (
                    "输出模式 · Output mode: "
                    "'content' 全文+行号 · full match with line number (default), "
                    "'files_only' 仅文件路径 · matched file paths, "
                    "'count' 匹配计数 · match count."
                ),
                "default": "content",
            },
            "limit": {
                "type": "integer",
                "description": "最大结果数 · Maximum number of results (default: 50).",
                "default": 50,
            },
        },
        "required": ["pattern"],
    },
    "handler": search_files,
}
