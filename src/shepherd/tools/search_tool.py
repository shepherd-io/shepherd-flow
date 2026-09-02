"""search_files — 文件搜索 · File Search

按内容搜索文件，或按文件名模式查找文件。
Search file contents by regex, or find files by glob pattern.

target='content' → 正则搜索文件内容（rg 回退 Python re）
target='files'   → glob 模式查找文件名（按修改时间排序）

All output is bilingual: Chinese · English.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

# ── Suppress stderr from rg when no matches ──────────────────
def _has_rg() -> bool:
    """Check if ripgrep is available on the system."""
    try:
        subprocess.run(
            ["rg", "--version"],
            capture_output=True, text=True, timeout=2,
        )
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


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


def _search_with_python_re(
    pattern: str,
    search_path: Path,
    file_glob_str: str | None = None,
    limit: int = 50,
) -> list[str]:
    """Fallback: regex search using Python re, with glob filter."""
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        return []

    results: list[str] = []
    glob_pattern = file_glob_str or "*"

    for fpath in sorted(search_path.rglob(glob_pattern)):
        if not fpath.is_file():
            continue
        if results and len(results) >= limit:
            break
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except (PermissionError, OSError):
            continue
        for lineno, line in enumerate(text.split("\n"), start=1):
            if compiled.search(line):
                rel = fpath.relative_to(search_path)
                results.append(f"{rel}:{lineno}:{line.rstrip()}")
                if len(results) >= limit:
                    break

    return results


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
        if _has_rg():
            matches = _search_with_rg(pattern, search_path, file_glob, limit)
            engine = "rg"
        else:
            matches = _search_with_python_re(pattern, search_path, file_glob, limit)
            engine = "re"

        if not matches:
            return (
                f"❌ 未找到匹配 · No matches found\n"
                f"   模式 · Pattern: {pattern}\n"
                f"   目录 · Directory: {path}\n"
                f"   引擎 · Engine: {engine}"
            )

        if output_mode == "count":
            return f"🔍 找到 {len(matches)} 个匹配 · Found {len(matches)} matches  (引擎 · Engine: {engine})"

        if output_mode == "files_only":
            files = sorted(set(m.split(":")[0] for m in matches))
            lines = [f"🔍 涉及 {len(files)} 个文件 · {len(files)} files matched  (引擎 · Engine: {engine})"]
            lines.extend(f"   {f}" for f in files)
            return "\n".join(lines)

        # default: content mode (full line + line number)
        lines = [f"🔍 找到 {len(matches)} 个匹配 · Found {len(matches)} matches  (引擎 · Engine: {engine})"]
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
