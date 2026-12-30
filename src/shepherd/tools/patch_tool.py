"""patch — targeted file edit with fuzzy matching.

Finds and replaces text in a file without reading the entire file.
Uses a 4-strategy chain (from Hermes fuzzy_match, MIT-licensed):

1. Exact — direct string match
2. Line-trimmed — strip leading/trailing whitespace per line
3. Whitespace-collapsed — collapse multiple spaces/tabs to single space
4. Indentation-flexible — ignore indentation differences entirely

When replace_all=False (default), old_string must match exactly once.
When replace_all=True, all occurrences are replaced.

All output is bilingual: Chinese · English.
"""

from __future__ import annotations

from .tool_policy import CLASS_EXECUTE, RISK_RISKY_WRITE, declare

import os
import re
from pathlib import Path
from typing import Any, Optional, Callable

from ..flow import project_context
from ..security.self_guard import (
    audit_block,
    check_path,
    format_block_message,
    prepend_approval_note,
    request_code_modify_approval,
)
from .syntax_check import check_syntax, error_fingerprints

# ── helpers ──────────────────────────────────────────────────


def _leading_whitespace(line: str) -> str:
    i = 0
    while i < len(line) and line[i] in (" ", "\t"):
        i += 1
    return line[:i]


def _first_meaningful_line(text: str) -> Optional[str]:
    for line in text.split("\n"):
        if line.strip():
            return line
    return None


def _reindent_replacement(file_region: str, old_string: str, new_string: str) -> str:
    """Adjust new_string indentation to match file_region."""
    if not new_string:
        return new_string
    old_first = _first_meaningful_line(old_string)
    file_first = _first_meaningful_line(file_region)
    if old_first is None or file_first is None:
        return new_string
    old_indent = _leading_whitespace(old_first)
    file_indent = _leading_whitespace(file_first)
    if old_indent == file_indent:
        return new_string

    out_lines: list[str] = []
    for line in new_string.split("\n"):
        if not line.strip():
            out_lines.append(line)
            continue
        line_indent = _leading_whitespace(line)
        if line_indent.startswith(old_indent):
            remainder = line[len(old_indent):]
            out_lines.append(file_indent + remainder)
        else:
            out_lines.append(file_indent + line.lstrip(" \t"))
    return "\n".join(out_lines)


def _calculate_line_positions(
    content_lines: list[str], start_line: int, end_line: int, content_length: int
) -> tuple[int, int]:
    start_pos = sum(len(line) + 1 for line in content_lines[:start_line])
    end_pos = sum(len(line) + 1 for line in content_lines[:end_line]) - 1
    return start_pos, min(content_length, end_pos)


def _find_normalized_matches(
    content: str,
    content_lines: list[str],
    content_normalized_lines: list[str],
    pattern_normalized: str,
) -> list[tuple[int, int]]:
    pattern_norm_lines = pattern_normalized.split("\n")
    num_pattern_lines = len(pattern_norm_lines)
    matches: list[tuple[int, int]] = []
    for i in range(len(content_normalized_lines) - num_pattern_lines + 1):
        block = "\n".join(content_normalized_lines[i:i + num_pattern_lines])
        if block == pattern_normalized:
            start, end = _calculate_line_positions(
                content_lines, i, i + num_pattern_lines, len(content)
            )
            matches.append((start, end))
    return matches


def _map_normalized_positions(
    original: str, normalized: str, normalized_matches: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    if not normalized_matches:
        return []
    orig_to_norm: list[int] = []
    orig_idx = 0
    norm_idx = 0
    while orig_idx < len(original) and norm_idx < len(normalized):
        if original[orig_idx] == normalized[norm_idx]:
            orig_to_norm.append(norm_idx)
            orig_idx += 1
            norm_idx += 1
        elif original[orig_idx] in " \t" and normalized[norm_idx] == " ":
            orig_to_norm.append(norm_idx)
            orig_idx += 1
            if orig_idx < len(original) and original[orig_idx] not in " \t":
                norm_idx += 1
        elif original[orig_idx] in " \t":
            orig_to_norm.append(norm_idx)
            orig_idx += 1
        else:
            orig_to_norm.append(norm_idx)
            orig_idx += 1
    while orig_idx < len(original):
        orig_to_norm.append(len(normalized))
        orig_idx += 1

    norm_to_orig_start: dict[int, int] = {}
    norm_to_orig_end: dict[int, int] = {}
    for o_pos, n_pos in enumerate(orig_to_norm):
        if n_pos not in norm_to_orig_start:
            norm_to_orig_start[n_pos] = o_pos
        norm_to_orig_end[n_pos] = o_pos

    original_matches: list[tuple[int, int]] = []
    for n_start, n_end in normalized_matches:
        o_start = norm_to_orig_start.get(n_start, min(
            i for i, n in enumerate(orig_to_norm) if n >= n_start
        ))
        o_end = norm_to_orig_end.get(n_end - 1, o_start) + 1
        while o_end < len(original) and original[o_end] in " \t":
            o_end += 1
        original_matches.append((o_start, min(o_end, len(original))))
    return original_matches


# ── matching strategies ──────────────────────────────────────


def _strategy_exact(content: str, pattern: str) -> list[tuple[int, int]]:
    matches: list[tuple[int, int]] = []
    start = 0
    while True:
        pos = content.find(pattern, start)
        if pos == -1:
            break
        matches.append((pos, pos + len(pattern)))
        start = pos + 1
    return matches


def _strategy_line_trimmed(content: str, pattern: str) -> list[tuple[int, int]]:
    pattern_lines = [line.strip() for line in pattern.split("\n")]
    pattern_normalized = "\n".join(pattern_lines)
    content_lines = content.split("\n")
    content_normalized_lines = [line.strip() for line in content_lines]
    return _find_normalized_matches(content, content_lines, content_normalized_lines, pattern_normalized)


def _strategy_whitespace_normalized(content: str, pattern: str) -> list[tuple[int, int]]:
    def normalize(s: str) -> str:
        return re.sub(r"[ \t]+", " ", s)

    pattern_norm = normalize(pattern)
    content_norm = normalize(content)
    matches_in_norm = _strategy_exact(content_norm, pattern_norm)
    if not matches_in_norm:
        return []
    return _map_normalized_positions(content, content_norm, matches_in_norm)


def _strategy_indentation_flexible(content: str, pattern: str) -> list[tuple[int, int]]:
    content_lines = content.split("\n")
    content_stripped_lines = [line.lstrip() for line in content_lines]
    pattern_lines = [line.lstrip() for line in pattern.split("\n")]
    return _find_normalized_matches(
        content, content_lines, content_stripped_lines, "\n".join(pattern_lines)
    )


# ── strategy chain ───────────────────────────────────────────

STRATEGIES: list[tuple[str, Callable[[str, str], list[tuple[int, int]]]]] = [
    ("exact", _strategy_exact),
    ("line-trimmed", _strategy_line_trimmed),
    ("whitespace-collapsed", _strategy_whitespace_normalized),
    ("indent-flexible", _strategy_indentation_flexible),
]


async def patch(
    path: str = "",
    old_string: str = "",
    new_string: str = "",
    replace_all: bool = False,
) -> str:
    """Find and replace text in a file using fuzzy matching.

    Args:
        path: File path to edit. 省略 ⇒ 落项目主路径（无 Project 时 = 进程 cwd，与改动前一致）。
        old_string: Text to find.
        new_string: Replacement text.
        replace_all: If True, replace all occurrences (default: False, requires unique match).

    Returns:
        Bilingual status message.

    P-Tools：路径解析**统一走** ``project_context.resolve_paths``（唯一入口）——
    有 Project ⇒ ``path`` 可省略 / ``@别名`` 可用 / 越界照常编辑 + 标注 + 审计。
    """
    if not old_string:
        return "❌ 错误 · Error: old_string 不能为空 · old_string cannot be empty"

    if old_string == new_string:
        return "⚠️ 未修改 · No change: old_string 和 new_string 相同 · old_string and new_string are identical"

    # ── P-Tools · 项目上下文解析（唯一入口）──
    # resolve=False：无 Project 时与改动前的裸 ``Path(path)`` **逐字符一致**（不做 resolve）
    res = project_context.resolve_paths(path, tool="patch", resolve=False)
    target = res.target

    # ── SelfGuard 路径保护 · SelfGuard protected-dir check ──
    guard = check_path(target, "patch")
    # 批准提示（#572）：批准后 prepend 到**本次调用的最终结果**（修改成功 / 文件不存在 /
    # 读失败 / 匹配不唯一 / 写失败 / 未找到 都拼）。以前批准分支什么都不说。
    approval_note = ""
    if guard.blocked:
        audit_block("patch", target, guard)
        if guard.decision == "approval":
            approved = await request_code_modify_approval("patch", target, guard)
            if not approved:
                return format_block_message(guard, approved=False)
            # 审批通过 → 继续编辑；批准提示随结果带回给模型
            approval_note = format_block_message(guard, approved=True)
        else:
            return format_block_message(guard)

    p = Path(target)
    if not p.exists():
        return prepend_approval_note(
            approval_note,
            project_context.annotate(f"❌ 文件不存在 · File not found: {path}", res),
        )

    try:
        content = p.read_text(encoding="utf-8")
    except Exception as exc:
        return prepend_approval_note(
            approval_note,
            project_context.annotate(f"❌ 读取失败 · Read error: {exc}", res),
        )

    # Record pre-existing syntax errors
    old_errors = error_fingerprints(check_syntax(target)["errors"])

    # Try strategies in order
    tried: list[str] = []
    for strategy_name, strategy_fn in STRATEGIES:
        tried.append(strategy_name)
        matches = strategy_fn(content, old_string)

        if matches:
            if len(matches) > 1 and not replace_all:
                return prepend_approval_note(
                    approval_note,
                    f"❌ 匹配不唯一（{len(matches)} 处）· Multiple matches ({len(matches)})\n"
                    f"   请使用 replace_all=True 或提供更多上下文 · Use replace_all=True or add more context",
                )

            # Apply replacements (descending order to preserve positions)
            sorted_matches = sorted(matches, key=lambda x: x[0], reverse=True)
            new_content = content
            for start, end in sorted_matches:
                if strategy_name != "exact":
                    file_region = content[start:end]
                    adjusted = _reindent_replacement(file_region, old_string, new_string)
                else:
                    adjusted = new_string
                new_content = new_content[:start] + adjusted + new_content[end:]

            try:
                p.write_text(new_content, encoding="utf-8")
            except Exception as exc:
                return prepend_approval_note(
                    approval_note,
                    project_context.annotate(f"❌ 写入失败 · Write error: {exc}", res),
                )

            # Syntax check: only report NEW errors
            new_errors = error_fingerprints(check_syntax(target)["errors"])
            new_only = new_errors - old_errors

            result_lines = [
                f"✅ 已修改 {path} · Modified {path}",
                f"   替换 {len(matches)} 处 · {len(matches)} replacement(s)",
                f"   策略 · Strategy: {strategy_name}",
            ]
            if new_only:
                result_lines.append(
                    f"⚠️ 语法检查未通过 · Syntax check failed\n"
                    + "\n".join(f"   {e}" for e in sorted(new_only))
                )
            # 越界 / 别名标注（无话可说 ⇒ 原样返回）；批准提示拼在最前
            return prepend_approval_note(
                approval_note, project_context.annotate("\n".join(result_lines), res)
            )

    # No strategy matched
    return prepend_approval_note(
        approval_note,
        project_context.annotate(
            f"❌ 未找到匹配文本 · No match found\n"
            f"   已尝试策略 · Strategies tried: {' → '.join(tried)}\n"
            f"   提示 · Hint: 请使用 read_file 确认文件内容 · Use read_file to verify file content",
            res,
        ),
    )


patch_tool: dict[str, Any] = {
    "name": "patch",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 改代码：汇总回合**不给**。改代码自身的闸门在 self_guard
    # （``decision="approval"``，命令级）—— 本声明只答「本轮给不给」。
    "policy": declare(
        tool="patch",
        sole={
            "risk": RISK_RISKY_WRITE,
            "summary_turn": False,
            "class": CLASS_EXECUTE,
            "hint": "write-to-disk",
        },
    ),
    "description": (
        "Use this instead of sed/awk in terminal. "
        "Targeted find-and-replace edits in files. Uses fuzzy matching (4 strategies) "
        "so minor whitespace/indentation differences won't break it. "
        "项目上下文 · Project context: with a Project bound, `path` may be omitted "
        "(defaults to the project's primary path) and `@<name>/...` aliases resolve to "
        "that project path; paths outside the project path set are still edited and "
        "marked「⚠️ 超出项目路径范围」. "
        "Returns a bilingual status message."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "File path to edit (relative to cwd, or to the project primary path "
                    "when a Project is bound). 可省略 ⇒ 项目主路径。支持别名 @<name>/路径。"
                ),
            },
            "old_string": {
                "type": "string",
                "description": (
                    "Text to find in the file. Must be unique in the file unless "
                    "replace_all=True. Include surrounding context lines to ensure uniqueness."
                ),
            },
            "new_string": {
                "type": "string",
                "description": "Replacement text. Pass empty string '' to delete the matched text.",
            },
            "replace_all": {
                "type": "boolean",
                "description": "Replace all occurrences instead of requiring a unique match (default: false)",
                "default": False,
            },
        },
        "required": ["old_string", "new_string"],
    },
    "handler": patch,
}
