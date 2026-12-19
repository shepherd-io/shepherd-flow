"""Agent run 结构化 handoff manifest 校验与提交（0.3.0 · S2d1）。

Design: docs/design/agent-branches.md §14
Contract: docs/contracts/api-v1.yaml（``POST/GET /v1/agent-runs/{runId}/handoff``）

职责边界：

- **校验**：版本化 JSON manifest（不是一段 Markdown），必填 / 类型 / 长度 / 条目数
  上限；拒绝完整对话键与密钥 / 凭据模式（fail closed，明确错误码）。可选
  ``candidate_delta``（0.3.1 · L3）：结构化技能 / 记忆 / 经验候选（随 handoff
  持久化、**提交时不入任何队列**；只有验收通过后由 ``flow/agent_branch_acceptance``
  写入 owner profile 的沉淀队列）。
- **工程分支核对**：``base_commit`` / ``snapshot_commit`` 必须等于 branch 冻结值；
  ``head_commit`` 必须是 worktree 当前真实提交；``patch_digest`` 必须等于
  ``snapshot_commit..head_commit`` 的 git diff 摘要（不夹带源工作区未提交改动）；
  ``env_fingerprint`` 必须匹配 branch 当前指纹；存在 ``unknown`` effect 不得提交。
- **提交**：复用 ``delivery_manifests``（``source_kind='agent_run'``），幂等按
  ``(agent_run_id, manifest_digest)``；只有有效 handoff 才把工程 branch 从
  ``open`` 置为 ``submitted``，并写 ``agent_events``（``handoff.submitted``）。
- **不做**：acceptance task / review verdict / rework / merge / discard（S2d2+）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NoReturn

from shepherd.flow import agent_branch_env as branch_env
from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_branch_workspace as workspace
from shepherd.flow import agent_run_context as context_sel

#: 稳定错误码（与 ``flow/commands.py`` / ``api/errors.py`` / 契约 enum 同一字面量）。
CODE_MANIFEST_INVALID = "handoff_manifest_invalid"
CODE_SECRET_DETECTED = "handoff_secret_detected"
CODE_RUN_NOT_SUCCEEDED = "handoff_run_not_succeeded"
CODE_NOT_CURRENT_RUN = "handoff_not_current_run"
CODE_COMMIT_MISMATCH = "handoff_commit_mismatch"
CODE_HEAD_COMMIT_MISMATCH = "handoff_head_commit_mismatch"
CODE_PATCH_DIGEST_MISMATCH = "handoff_patch_digest_mismatch"
#: 复用既有码（不另起名字）。
CODE_AGENT_RUN_NOT_FOUND = "agent_run_not_found"
CODE_AGENT_BRANCH_NOT_FOUND = "agent_branch_not_found"
CODE_BRANCH_NOT_ACTIVE = "branch_not_active"
CODE_ENV_DRIFT = branch_env.CODE_ENV_DRIFT
CODE_UNKNOWN_EFFECT = "unknown_effect"
CODE_VERSION_CONFLICT = "version_conflict"

MANIFEST_VERSION = 1
EVENT_HANDOFF_SUBMITTED = "handoff.submitted"

#: 条目数 / 长度硬上限（超限整条拒绝，不截断）。
MAX_SUMMARY_LEN = 4000
MAX_BLOCKERS = 50
MAX_BLOCKER_LEN = 500
MAX_CHANGED_FILES = 500
MAX_PATH_LEN = 500
MAX_COMMANDS = 100
MAX_COMMAND_LEN = 1000
MAX_COMMAND_SUMMARY_LEN = 500
MAX_TESTS = 100
MAX_TEST_RESULT_LEN = 2000
MAX_CONTEXT_DELTA_REF_LEN = 500
MAX_COMMIT_LEN = 128
MAX_PATCH_DIGEST_LEN = 80
MAX_MANIFEST_BYTES = 262144
MAX_ENV_FINGERPRINT_BYTES = 32768

#: 0.3.1 · L3 · candidate delta 上限（超限整条拒绝，不截断）。
MAX_CANDIDATE_DELTA_BYTES = 16384
MAX_CANDIDATE_DELTA_ITEMS = 10
MAX_DELTA_PATTERN_LEN = 128
MAX_DELTA_TITLE_LEN = 200
MAX_DELTA_TRIGGER_LEN = 500
MAX_DELTA_KEY_LEN = 200
MAX_DELTA_CONTENT_LEN = 2000
MAX_DELTA_SUMMARY_LEN = 2000
MAX_DELTA_EVIDENCE_LEN = 1000

#: candidate delta 顶层键（三类，全部可选；未知键 fail closed）。
_CANDIDATE_DELTA_KINDS = ("skills", "memories", "experiences")
#: 每类条目的字段白名单（与 L1 ``skill_candidates`` 对齐：pattern / title /
#: trigger / confidence）。
_DELTA_SKILL_KEYS = frozenset({"pattern", "title", "trigger", "confidence", "evidence"})
_DELTA_MEMORY_KEYS = frozenset({"key", "content", "evidence"})
_DELTA_EXPERIENCE_KEYS = frozenset({"title", "summary", "evidence"})
#: 技能 pattern：小写 + 连字符（与 ``skill_candidates._normalize_pattern`` 同形态）。
_DELTA_PATTERN_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

#: manifest 顶层键集合（工程 / 非工程）。未知键一律拒绝（fail closed）。
_COMMON_KEYS = frozenset(
    {
        "version",
        "run_id",
        "branch_id",
        "changed_files",
        "commands",
        "tests",
        "blockers",
        "summary",
        "context_delta_ref",
        "candidate_delta",  # 0.3.1 · L3：可选（旧 manifest 不带该字段照旧通过）
    }
)
_GIT_KEYS = frozenset(
    {"base_commit", "snapshot_commit", "head_commit", "patch_digest", "env_fingerprint"}
)
_ENGINEERING_KEYS = _COMMON_KEYS | _GIT_KEYS
_NON_ENGINEERING_KEYS = _COMMON_KEYS

#: 完整对话 / 会话正文形态的键（出现即拒，不得把整段对话塞进 handoff）。
_CONVERSATION_KEYS = frozenset(
    {
        "messages",
        "conversation",
        "conversations",
        "transcript",
        "transcript_text",
        "history",
        "chat_history",
        "turns",
        "dialogue",
        "raw_messages",
        "full_conversation",
    }
)
#: Markdown-only 请求的常见键（只有它、没有版本化字段时判 markdown_only）。
_MARKDOWN_KEYS = frozenset({"markdown", "content", "text", "body", "note"})

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_GIT_REF_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_SHA256_PREFIX = "sha256:"


@dataclass(frozen=True)
class HandoffError(ValueError):
    """handoff 校验 / 提交判定失败（``code`` 稳定；``details`` 进错误信封）。"""

    code: str
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - 仅调试可读
        return f"{self.code}: {self.message or self.code}"


def _raise(code: str, message: str = "", **details: Any) -> NoReturn:
    raise HandoffError(code, message or code, dict(details))


def canonical_json(value: Any) -> str:
    """规范 JSON：排序键、无多余空格、UTF-8 可读字符（跨进程逐字节稳定）。"""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def compute_manifest_digest(manifest: Mapping[str, Any]) -> str:
    """规范化 manifest 的 SHA-256（裸 64 位小写 hex）。"""
    return hashlib.sha256(canonical_json(dict(manifest)).encode("utf-8")).hexdigest()


# ═══════════════════════════════════════════════════════════════════════
# 密钥 / 对话扫描
# ═══════════════════════════════════════════════════════════════════════


def _scan_value(value: Any, path: str) -> None:
    """递归扫描 manifest 的所有字符串值：命中密钥 / 凭据模式即拒。"""
    if isinstance(value, str):
        hit = context_sel.detect_secret_pattern(value)
        if hit:
            _raise(
                CODE_SECRET_DETECTED,
                f"{path or 'manifest'} 命中密钥 / 凭据模式：{hit}",
                field=path,
                pattern=hit,
            )
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            child = f"{path}.{key}" if path else str(key)
            _scan_value(item, child)
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _scan_value(item, f"{path}[{index}]")


def _check_conversation_keys(raw: Any, *, prefix: str = "") -> None:
    """递归扫描：完整对话形态键出现在**任何层级**（含 candidate delta）都拒绝。"""
    if isinstance(raw, Mapping):
        for key, item in raw.items():
            name = str(key)
            path = f"{prefix}.{name}" if prefix else name
            if name.lower() in _CONVERSATION_KEYS:
                _raise(
                    CODE_MANIFEST_INVALID,
                    f"handoff manifest 不得包含完整对话字段：{name}",
                    reason="full_conversation_forbidden",
                    field=path,
                )
            _check_conversation_keys(item, prefix=path)
    elif isinstance(raw, (list, tuple)):
        for index, item in enumerate(raw):
            _check_conversation_keys(item, prefix=f"{prefix}[{index}]")


def _looks_markdown_only(raw: Mapping[str, Any]) -> bool:
    """只有 Markdown 形态字段（没有 version / 结构化字段）⇒ True。"""
    keys = {str(k) for k in raw}
    if not keys:
        return False
    if keys & {"version", "summary", "changed_files", "tests", "commands"}:
        return False
    return bool(keys & _MARKDOWN_KEYS) or any(
        key.lower() in _MARKDOWN_KEYS for key in keys
    )


# ═══════════════════════════════════════════════════════════════════════
# 字段级校验（纯函数，不碰库 / 不碰 git）
# ═══════════════════════════════════════════════════════════════════════


def _require_text(
    raw: Mapping[str, Any],
    name: str,
    *,
    max_len: int,
    allow_empty: bool = False,
    strip: bool = True,
) -> str:
    if name not in raw:
        _raise(
            CODE_MANIFEST_INVALID,
            f"缺少必填字段：{name}",
            reason="missing_field",
            field=name,
        )
    value = raw[name]
    if not isinstance(value, str):
        _raise(
            CODE_MANIFEST_INVALID,
            f"{name} 必须是字符串",
            reason="invalid_type",
            field=name,
        )
    text = value.strip() if strip else value
    if not allow_empty and not text:
        _raise(
            CODE_MANIFEST_INVALID,
            f"{name} 不能为空",
            reason="missing_field",
            field=name,
        )
    if len(text) > max_len:
        _raise(
            CODE_MANIFEST_INVALID,
            f"{name} 超过长度上限（{max_len}）",
            reason="too_long",
            field=name,
            max_len=max_len,
            length=len(text),
        )
    return text


def _bad_path(text: str) -> bool:
    """changed_files 路径：相对路径、无 NUL / 反斜杠 / 驱动器 / 穿越。"""
    if "\x00" in text or "\\" in text:
        return True
    if text.startswith("/") or text.startswith("~"):
        return True
    if re.match(r"^[A-Za-z]:", text):
        return True
    parts = [part for part in text.split("/") if part not in ("", ".")]
    return any(part == ".." for part in parts)


def _check_changed_files(raw: Mapping[str, Any]) -> list[str]:
    if "changed_files" not in raw:
        _raise(
            CODE_MANIFEST_INVALID,
            "缺少必填字段：changed_files",
            reason="missing_field",
            field="changed_files",
        )
    values = raw["changed_files"]
    if not isinstance(values, (list, tuple)):
        _raise(
            CODE_MANIFEST_INVALID,
            "changed_files 必须是数组",
            reason="invalid_type",
            field="changed_files",
        )
    if len(values) > MAX_CHANGED_FILES:
        _raise(
            CODE_MANIFEST_INVALID,
            f"changed_files 超过条目上限（{MAX_CHANGED_FILES}）",
            reason="too_many",
            field="changed_files",
            max_items=MAX_CHANGED_FILES,
            count=len(values),
        )
    files: set[str] = set()
    for index, item in enumerate(values):
        field_name = f"changed_files[{index}]"
        if not isinstance(item, str):
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name} 必须是字符串",
                reason="invalid_type",
                field=field_name,
            )
        text = item.strip()
        if not text:
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name} 不能为空",
                reason="invalid_type",
                field=field_name,
            )
        if len(text) > MAX_PATH_LEN:
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name} 超过长度上限（{MAX_PATH_LEN}）",
                reason="too_long",
                field=field_name,
                max_len=MAX_PATH_LEN,
                length=len(text),
            )
        if _bad_path(text):
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name} 必须是仓库内相对路径",
                reason="invalid_path",
                field=field_name,
            )
        normalized = "/".join(part for part in text.split("/") if part not in ("", "."))
        if not normalized:
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name} 不能为空",
                reason="invalid_path",
                field=field_name,
            )
        files.add(normalized)
    return sorted(files)


def _item_command(
    field_name: str, item: Mapping[str, Any], allowed: set[str]
) -> str:
    """校验条目对象字段集合 + ``command`` 必填/长度，返回规范化命令串。"""
    unknown = sorted(str(key) for key in item if str(key) not in allowed)
    if unknown:
        _raise(
            CODE_MANIFEST_INVALID,
            f"{field_name} 含未知字段：{unknown[0]}",
            reason="unknown_field",
            field=f"{field_name}.{unknown[0]}",
        )
    command = item.get("command")
    if not isinstance(command, str) or not command.strip():
        _raise(
            CODE_MANIFEST_INVALID,
            f"{field_name}.command 必填且非空",
            reason="missing_field",
            field=f"{field_name}.command",
        )
    command = command.strip()
    if len(command) > MAX_COMMAND_LEN:
        _raise(
            CODE_MANIFEST_INVALID,
            f"{field_name}.command 超过长度上限（{MAX_COMMAND_LEN}）",
            reason="too_long",
            field=f"{field_name}.command",
            max_len=MAX_COMMAND_LEN,
            length=len(command),
        )
    return command


def _normalize_commands(raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    if "commands" not in raw:
        _raise(
            CODE_MANIFEST_INVALID,
            "缺少必填字段：commands",
            reason="missing_field",
            field="commands",
        )
    values = raw["commands"]
    if not isinstance(values, (list, tuple)):
        _raise(
            CODE_MANIFEST_INVALID,
            "commands 必须是数组",
            reason="invalid_type",
            field="commands",
        )
    if len(values) > MAX_COMMANDS:
        _raise(
            CODE_MANIFEST_INVALID,
            f"commands 超过条目上限（{MAX_COMMANDS}）",
            reason="too_many",
            field="commands",
            max_items=MAX_COMMANDS,
            count=len(values),
        )
    out: list[dict[str, Any]] = []
    for index, item in enumerate(values):
        field_name = f"commands[{index}]"
        if isinstance(item, str):
            command = item.strip()
            if not command:
                _raise(
                    CODE_MANIFEST_INVALID,
                    f"{field_name} 不能为空",
                    reason="missing_field",
                    field=field_name,
                )
            if len(command) > MAX_COMMAND_LEN:
                _raise(
                    CODE_MANIFEST_INVALID,
                    f"{field_name} 超过长度上限（{MAX_COMMAND_LEN}）",
                    reason="too_long",
                    field=field_name,
                    max_len=MAX_COMMAND_LEN,
                    length=len(command),
                )
            out.append({"command": command, "exit_code": None, "summary": ""})
            continue
        if not isinstance(item, Mapping):
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name} 必须是字符串或对象",
                reason="invalid_type",
                field=field_name,
            )
        command = _item_command(
            field_name, item, {"command", "exit_code", "summary"}
        )
        exit_code = item.get("exit_code")
        if exit_code is not None:
            if isinstance(exit_code, bool) or not isinstance(exit_code, int):
                _raise(
                    CODE_MANIFEST_INVALID,
                    f"{field_name}.exit_code 必须是整数",
                    reason="invalid_type",
                    field=f"{field_name}.exit_code",
                )
        summary = item.get("summary", "")
        if summary is None:
            summary = ""
        if not isinstance(summary, str):
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name}.summary 必须是字符串",
                reason="invalid_type",
                field=f"{field_name}.summary",
            )
        summary = summary.strip()
        if len(summary) > MAX_COMMAND_SUMMARY_LEN:
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name}.summary 超过长度上限（{MAX_COMMAND_SUMMARY_LEN}）",
                reason="too_long",
                field=f"{field_name}.summary",
                max_len=MAX_COMMAND_SUMMARY_LEN,
                length=len(summary),
            )
        out.append({"command": command, "exit_code": exit_code, "summary": summary})
    return out


def _normalize_tests(raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    if "tests" not in raw:
        _raise(
            CODE_MANIFEST_INVALID,
            "缺少必填字段：tests",
            reason="missing_field",
            field="tests",
        )
    values = raw["tests"]
    if not isinstance(values, (list, tuple)):
        _raise(
            CODE_MANIFEST_INVALID,
            "tests 必须是数组",
            reason="invalid_type",
            field="tests",
        )
    if len(values) > MAX_TESTS:
        _raise(
            CODE_MANIFEST_INVALID,
            f"tests 超过条目上限（{MAX_TESTS}）",
            reason="too_many",
            field="tests",
            max_items=MAX_TESTS,
            count=len(values),
        )
    allowed = {"command", "result", "summary", "exit_code", "passed"}
    out: list[dict[str, Any]] = []
    for index, item in enumerate(values):
        field_name = f"tests[{index}]"
        if not isinstance(item, Mapping):
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name} 必须是对象（命令 + 结果/摘要）",
                reason="invalid_type",
                field=field_name,
            )
        command = _item_command(field_name, item, allowed)
        texts: dict[str, str] = {}
        for key in ("result", "summary"):
            value = item.get(key, "")
            if value is None:
                value = ""
            if not isinstance(value, str):
                _raise(
                    CODE_MANIFEST_INVALID,
                    f"{field_name}.{key} 必须是字符串",
                    reason="invalid_type",
                    field=f"{field_name}.{key}",
                )
            text = value.strip()
            if len(text) > MAX_TEST_RESULT_LEN:
                _raise(
                    CODE_MANIFEST_INVALID,
                    f"{field_name}.{key} 超过长度上限（{MAX_TEST_RESULT_LEN}）",
                    reason="too_long",
                    field=f"{field_name}.{key}",
                    max_len=MAX_TEST_RESULT_LEN,
                    length=len(text),
                )
            texts[key] = text
        if not texts["result"] and not texts["summary"]:
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name} 必须带 result 或 summary",
                reason="missing_field",
                field=f"{field_name}.result",
            )
        exit_code = item.get("exit_code")
        if exit_code is not None and (
            isinstance(exit_code, bool) or not isinstance(exit_code, int)
        ):
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name}.exit_code 必须是整数",
                reason="invalid_type",
                field=f"{field_name}.exit_code",
            )
        passed = item.get("passed")
        if passed is not None and not isinstance(passed, bool):
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name}.passed 必须是布尔值",
                reason="invalid_type",
                field=f"{field_name}.passed",
            )
        out.append(
            {
                "command": command,
                "result": texts["result"],
                "summary": texts["summary"],
                "exit_code": exit_code,
                "passed": passed,
            }
        )
    return out


def _normalize_blockers(raw: Mapping[str, Any]) -> list[str]:
    if "blockers" not in raw:
        _raise(
            CODE_MANIFEST_INVALID,
            "缺少必填字段：blockers",
            reason="missing_field",
            field="blockers",
        )
    values = raw["blockers"]
    if not isinstance(values, (list, tuple)):
        _raise(
            CODE_MANIFEST_INVALID,
            "blockers 必须是数组",
            reason="invalid_type",
            field="blockers",
        )
    if len(values) > MAX_BLOCKERS:
        _raise(
            CODE_MANIFEST_INVALID,
            f"blockers 超过条目上限（{MAX_BLOCKERS}）",
            reason="too_many",
            field="blockers",
            max_items=MAX_BLOCKERS,
            count=len(values),
        )
    out: list[str] = []
    for index, item in enumerate(values):
        field_name = f"blockers[{index}]"
        if not isinstance(item, str):
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name} 必须是字符串",
                reason="invalid_type",
                field=field_name,
            )
        text = item.strip()
        if not text:
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name} 不能为空",
                reason="invalid_type",
                field=field_name,
            )
        if len(text) > MAX_BLOCKER_LEN:
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name} 超过长度上限（{MAX_BLOCKER_LEN}）",
                reason="too_long",
                field=field_name,
                max_len=MAX_BLOCKER_LEN,
                length=len(text),
            )
        out.append(text)
    return out


def _delta_text(
    item: Mapping[str, Any], field_name: str, name: str, *, max_len: int
) -> str:
    """candidate delta 条目的必填文本字段（类型 / 非空 / NUL / 长度，一律拒绝不截断）。"""
    if name not in item:
        _raise(
            CODE_MANIFEST_INVALID,
            f"缺少必填字段：{field_name}.{name}",
            reason="missing_field",
            field=f"{field_name}.{name}",
        )
    value = item[name]
    if not isinstance(value, str):
        _raise(
            CODE_MANIFEST_INVALID,
            f"{field_name}.{name} 必须是字符串",
            reason="invalid_type",
            field=f"{field_name}.{name}",
        )
    text = value.strip()
    if not text:
        _raise(
            CODE_MANIFEST_INVALID,
            f"{field_name}.{name} 不能为空",
            reason="missing_field",
            field=f"{field_name}.{name}",
        )
    if "\x00" in text:
        _raise(
            CODE_MANIFEST_INVALID,
            f"{field_name}.{name} 含 NUL 字符",
            reason="invalid_value",
            field=f"{field_name}.{name}",
        )
    if len(text) > max_len:
        _raise(
            CODE_MANIFEST_INVALID,
            f"{field_name}.{name} 超过长度上限（{max_len}）",
            reason="too_long",
            field=f"{field_name}.{name}",
            max_len=max_len,
            length=len(text),
        )
    return text


def _delta_item(
    kind: str, index: int, item: Any, *, allowed: frozenset[str]
) -> dict[str, Any]:
    """规范化一条 candidate delta 条目（未知字段 / 类型 / 取值一律 4xx）。"""
    field_name = f"candidate_delta.{kind}[{index}]"
    if not isinstance(item, Mapping):
        _raise(
            CODE_MANIFEST_INVALID,
            f"{field_name} 必须是对象",
            reason="invalid_type",
            field=field_name,
        )
    unknown = sorted(str(key) for key in item if str(key) not in allowed)
    if unknown:
        _raise(
            CODE_MANIFEST_INVALID,
            f"{field_name} 含未知字段：{unknown[0]}",
            reason="unknown_field",
            field=f"{field_name}.{unknown[0]}",
        )
    if kind == "skills":
        pattern = _delta_text(item, field_name, "pattern", max_len=MAX_DELTA_PATTERN_LEN)
        if not _DELTA_PATTERN_RE.fullmatch(pattern):
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name}.pattern 必须是小写字母/数字/连字符（如 verify-before-commit）",
                reason="invalid_value",
                field=f"{field_name}.pattern",
            )
        confidence = item.get("confidence")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name}.confidence 必须是 0–1 之间的数字",
                reason="invalid_type",
                field=f"{field_name}.confidence",
            )
        # NaN / inf 也拒（JSON 上不可表达；防御性判据）。
        if confidence != confidence or confidence in (float("inf"), float("-inf")):
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name}.confidence 必须是有限数值",
                reason="invalid_value",
                field=f"{field_name}.confidence",
            )
        if not 0.0 <= float(confidence) <= 1.0:
            _raise(
                CODE_MANIFEST_INVALID,
                f"{field_name}.confidence 必须在 0–1 之间",
                reason="out_of_range",
                field=f"{field_name}.confidence",
                value=float(confidence),
            )
        return {
            "pattern": pattern,
            "title": _delta_text(item, field_name, "title", max_len=MAX_DELTA_TITLE_LEN),
            "trigger": _delta_text(
                item, field_name, "trigger", max_len=MAX_DELTA_TRIGGER_LEN
            ),
            "confidence": float(confidence),
            "evidence": _delta_text(
                item, field_name, "evidence", max_len=MAX_DELTA_EVIDENCE_LEN
            ),
        }
    if kind == "memories":
        return {
            "key": _delta_text(item, field_name, "key", max_len=MAX_DELTA_KEY_LEN),
            "content": _delta_text(
                item, field_name, "content", max_len=MAX_DELTA_CONTENT_LEN
            ),
            "evidence": _delta_text(
                item, field_name, "evidence", max_len=MAX_DELTA_EVIDENCE_LEN
            ),
        }
    return {
        "title": _delta_text(item, field_name, "title", max_len=MAX_DELTA_TITLE_LEN),
        "summary": _delta_text(
            item, field_name, "summary", max_len=MAX_DELTA_SUMMARY_LEN
        ),
        "evidence": _delta_text(
            item, field_name, "evidence", max_len=MAX_DELTA_EVIDENCE_LEN
        ),
    }


def _delta_item_key(kind: str, item: Mapping[str, Any]) -> str:
    """条目去重键（kind 内唯一）：技能=pattern / 记忆=key / 经验=归一化标题。"""
    if kind == "skills":
        return str(item["pattern"])
    if kind == "memories":
        return str(item["key"])
    return " ".join(str(item["title"]).lower().split())


def _normalize_candidate_delta(raw_map: Mapping[str, Any]) -> dict[str, Any] | None:
    """可选 ``candidate_delta``：结构化记忆 / 技能 / 经验候选（0.3.1 · L3）。

    缺省 / ``null`` ⇒ ``None``（旧 manifest 逐字不受影响 —— 不进规范化结果，
    digest 不变）。给了就 fail closed：未知字段 / 非法类型 / 越界一律 4xx 拒绝，不截断。
    """
    if "candidate_delta" not in raw_map:
        return None
    raw = raw_map["candidate_delta"]
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        _raise(
            CODE_MANIFEST_INVALID,
            "candidate_delta 必须是对象",
            reason="invalid_type",
            field="candidate_delta",
        )
    unknown = sorted(str(key) for key in raw if str(key) not in _CANDIDATE_DELTA_KINDS)
    if unknown:
        _raise(
            CODE_MANIFEST_INVALID,
            f"candidate_delta 含未知字段：{unknown[0]}",
            reason="unknown_field",
            field=f"candidate_delta.{unknown[0]}",
        )
    allowed_by_kind = {
        "skills": _DELTA_SKILL_KEYS,
        "memories": _DELTA_MEMORY_KEYS,
        "experiences": _DELTA_EXPERIENCE_KEYS,
    }
    normalized: dict[str, Any] = {}
    for kind in _CANDIDATE_DELTA_KINDS:
        values = raw.get(kind, [])
        if values is None:
            values = []
        if not isinstance(values, (list, tuple)):
            _raise(
                CODE_MANIFEST_INVALID,
                f"candidate_delta.{kind} 必须是数组",
                reason="invalid_type",
                field=f"candidate_delta.{kind}",
            )
        if len(values) > MAX_CANDIDATE_DELTA_ITEMS:
            _raise(
                CODE_MANIFEST_INVALID,
                f"candidate_delta.{kind} 超过条目上限（{MAX_CANDIDATE_DELTA_ITEMS}）",
                reason="too_many",
                field=f"candidate_delta.{kind}",
                max_items=MAX_CANDIDATE_DELTA_ITEMS,
                count=len(values),
            )
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, item in enumerate(values):
            entry = _delta_item(kind, index, item, allowed=allowed_by_kind[kind])
            key = _delta_item_key(kind, entry)
            if key in seen:
                _raise(
                    CODE_MANIFEST_INVALID,
                    f"candidate_delta.{kind}[{index}] 重复条目",
                    reason="duplicate_item",
                    field=f"candidate_delta.{kind}[{index}]",
                )
            seen.add(key)
            items.append(entry)
        normalized[kind] = items
    if not any(normalized[kind] for kind in _CANDIDATE_DELTA_KINDS):
        _raise(
            CODE_MANIFEST_INVALID,
            "candidate_delta 不能为空对象（没有候选就省略该字段）",
            reason="empty_candidate_delta",
            field="candidate_delta",
        )
    encoded = canonical_json(normalized).encode("utf-8")
    if len(encoded) > MAX_CANDIDATE_DELTA_BYTES:
        _raise(
            CODE_MANIFEST_INVALID,
            f"candidate_delta 超过总字节上限（{MAX_CANDIDATE_DELTA_BYTES} 字节）",
            reason="candidate_delta_too_large",
            field="candidate_delta",
            max_bytes=MAX_CANDIDATE_DELTA_BYTES,
            length=len(encoded),
        )
    return normalized


def normalize_patch_digest(value: str) -> str:
    """`patch_digest` → 裸 64 位小写 hex（接受 ``sha256:`` 前缀）。"""
    text = str(value or "").strip()
    if len(text) > MAX_PATCH_DIGEST_LEN:
        _raise(
            CODE_MANIFEST_INVALID,
            "patch_digest 过长",
            reason="invalid_patch_digest",
            field="patch_digest",
        )
    body = text[len(_SHA256_PREFIX):] if text.lower().startswith(_SHA256_PREFIX) else text
    body = body.lower()
    if not _HEX64_RE.fullmatch(body):
        _raise(
            CODE_MANIFEST_INVALID,
            "patch_digest 必须是 sha256 摘要",
            reason="invalid_patch_digest",
            field="patch_digest",
        )
    return body


def validate_manifest(
    raw: Any,
    *,
    expected_run_id: str,
    expected_branch_id: str | None,
    engineering: bool,
) -> dict[str, Any]:
    """校验并规范化 handoff manifest（纯函数，不碰库 / 不碰 git）。

    返回的规范化 dict 是入库与 digest 计算的同一份形状：
    - 工程：包含 ``version`` / ``run_id`` / ``branch_id`` / ``base_commit`` /
      ``snapshot_commit`` / ``head_commit`` / ``patch_digest`` / ``env_fingerprint`` /
      ``changed_files`` / ``commands`` / ``tests`` / ``blockers`` / ``summary`` /
      ``context_delta_ref``；
    - 非工程：不含 git 字段，``branch_id=None``。
    """
    if not isinstance(raw, Mapping):
        if isinstance(raw, str):
            _raise(
                CODE_MANIFEST_INVALID,
                "handoff 必须是结构化 manifest，不接受 Markdown 文本",
                reason="markdown_only",
                field="manifest",
            )
        _raise(
            CODE_MANIFEST_INVALID,
            "handoff manifest 必须是 JSON 对象",
            reason="manifest_not_object",
        )
    if not raw:
        _raise(
            CODE_MANIFEST_INVALID,
            "handoff manifest 不能为空",
            reason="empty_manifest",
        )
    raw_map = dict(raw)
    _check_conversation_keys(raw_map)
    if _looks_markdown_only(raw_map):
        _raise(
            CODE_MANIFEST_INVALID,
            "Markdown-only 交付不得通过；需要结构化 manifest",
            reason="markdown_only",
            field="manifest",
        )
    # 密钥 / 凭据模式扫描（先于其它字段判定：命中即明确的 400 码）。
    _scan_value(raw_map, "")

    allowed = _ENGINEERING_KEYS if engineering else _NON_ENGINEERING_KEYS
    unknown = sorted(str(key) for key in raw_map if str(key) not in allowed)
    if unknown:
        _raise(
            CODE_MANIFEST_INVALID,
            f"handoff manifest 含未知字段：{unknown[0]}",
            reason="unknown_field",
            field=unknown[0],
        )

    if "version" not in raw_map:
        _raise(
            CODE_MANIFEST_INVALID,
            "缺少必填字段：version",
            reason="missing_field",
            field="version",
        )
    version = raw_map["version"]
    if isinstance(version, bool) or not isinstance(version, int):
        _raise(
            CODE_MANIFEST_INVALID,
            "version 必须是整数",
            reason="invalid_type",
            field="version",
        )
    if version != MANIFEST_VERSION:
        _raise(
            CODE_MANIFEST_INVALID,
            f"不支持的 manifest 版本：{version}",
            reason="unsupported_version",
            field="version",
            supported=[MANIFEST_VERSION],
        )

    run_id = _require_text(raw_map, "run_id", max_len=128)
    if run_id != str(expected_run_id or "").strip():
        _raise(
            CODE_MANIFEST_INVALID,
            "run_id 与路径参数不一致",
            reason="run_id_mismatch",
            field="run_id",
        )

    branch_value = raw_map.get("branch_id")
    if engineering:
        if branch_value is None or (isinstance(branch_value, str) and not branch_value.strip()):
            _raise(
                CODE_MANIFEST_INVALID,
                "工程 handoff 必须填写 branch_id",
                reason="missing_field",
                field="branch_id",
            )
        branch_id = _require_text(raw_map, "branch_id", max_len=128)
        if branch_id != str(expected_branch_id or "").strip():
            _raise(
                CODE_MANIFEST_INVALID,
                "branch_id 与 run 所属分支不一致",
                reason="branch_id_mismatch",
                field="branch_id",
            )
    else:
        if branch_value not in (None, "") and not (
            isinstance(branch_value, str) and not branch_value.strip()
        ):
            _raise(
                CODE_MANIFEST_INVALID,
                "非工程 handoff 的 branch_id 必须为空",
                reason="git_fields_not_allowed",
                field="branch_id",
            )
        branch_id = None
        offenders: list[str] = []
        for key in sorted(_GIT_KEYS):
            if key not in raw_map:
                continue
            value = raw_map[key]
            if key == "env_fingerprint":
                if isinstance(value, Mapping) and value:
                    offenders.append(key)
            elif value not in (None, "") and not (isinstance(value, str) and not value.strip()):
                offenders.append(key)
        if offenders:
            _raise(
                CODE_MANIFEST_INVALID,
                f"非工程 handoff 不得包含 git 字段：{offenders[0]}",
                reason="git_fields_not_allowed",
                field=offenders[0],
            )

    summary = _require_text(raw_map, "summary", max_len=MAX_SUMMARY_LEN)
    changed_files = _check_changed_files(raw_map)
    commands = _normalize_commands(raw_map)
    tests = _normalize_tests(raw_map)
    blockers = _normalize_blockers(raw_map)

    candidate_delta = _normalize_candidate_delta(raw_map)

    context_delta_ref = raw_map.get("context_delta_ref", "")
    if context_delta_ref is None:
        context_delta_ref = ""
    if not isinstance(context_delta_ref, str):
        _raise(
            CODE_MANIFEST_INVALID,
            "context_delta_ref 必须是字符串",
            reason="invalid_type",
            field="context_delta_ref",
        )
    context_delta_ref = context_delta_ref.strip()
    if len(context_delta_ref) > MAX_CONTEXT_DELTA_REF_LEN:
        _raise(
            CODE_MANIFEST_INVALID,
            f"context_delta_ref 超过长度上限（{MAX_CONTEXT_DELTA_REF_LEN}）",
            reason="too_long",
            field="context_delta_ref",
            max_len=MAX_CONTEXT_DELTA_REF_LEN,
            length=len(context_delta_ref),
        )

    manifest: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "run_id": run_id,
        "branch_id": branch_id,
        "changed_files": changed_files,
        "commands": commands,
        "tests": tests,
        "blockers": blockers,
        "summary": summary,
        "context_delta_ref": context_delta_ref,
    }
    # 旧 manifest（没有 candidate_delta）不写该键 ⇒ 规范化结果与 digest 逐字不变。
    if candidate_delta is not None:
        manifest["candidate_delta"] = candidate_delta

    if engineering:
        base_commit = _require_text(raw_map, "base_commit", max_len=MAX_COMMIT_LEN)
        snapshot_commit = _require_text(raw_map, "snapshot_commit", max_len=MAX_COMMIT_LEN)
        head_commit = _require_text(raw_map, "head_commit", max_len=MAX_COMMIT_LEN)
        patch_raw = _require_text(raw_map, "patch_digest", max_len=MAX_PATCH_DIGEST_LEN)
        patch_digest = normalize_patch_digest(patch_raw)
        if "env_fingerprint" not in raw_map:
            _raise(
                CODE_MANIFEST_INVALID,
                "缺少必填字段：env_fingerprint",
                reason="missing_field",
                field="env_fingerprint",
            )
        fingerprint = raw_map["env_fingerprint"]
        if not isinstance(fingerprint, Mapping):
            _raise(
                CODE_MANIFEST_INVALID,
                "env_fingerprint 必须是对象",
                reason="invalid_type",
                field="env_fingerprint",
            )
        fingerprint_obj = dict(fingerprint)
        if len(canonical_json(fingerprint_obj).encode("utf-8")) > MAX_ENV_FINGERPRINT_BYTES:
            _raise(
                CODE_MANIFEST_INVALID,
                f"env_fingerprint 超过长度上限（{MAX_ENV_FINGERPRINT_BYTES} 字节）",
                reason="too_long",
                field="env_fingerprint",
            )
        manifest.update(
            {
                "base_commit": base_commit,
                "snapshot_commit": snapshot_commit,
                "head_commit": head_commit,
                "patch_digest": patch_digest,
                "env_fingerprint": fingerprint_obj,
            }
        )

    encoded = canonical_json(manifest).encode("utf-8")
    if len(encoded) > MAX_MANIFEST_BYTES:
        _raise(
            CODE_MANIFEST_INVALID,
            f"handoff manifest 超过总大小上限（{MAX_MANIFEST_BYTES} 字节）",
            reason="manifest_too_large",
            max_bytes=MAX_MANIFEST_BYTES,
            length=len(encoded),
        )
    return manifest


# ═══════════════════════════════════════════════════════════════════════
# Git patch digest（snapshot_commit..head_commit）
# ═══════════════════════════════════════════════════════════════════════


def _run_git_bytes(
    args: Sequence[str], *, cwd: str, timeout: float = 60.0
) -> subprocess.CompletedProcess[bytes]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    return subprocess.run(
        ["git", *[str(arg) for arg in args]],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _resolve_commit(cwd: str, ref: str, *, field_name: str, code: str) -> str:
    if not _GIT_REF_RE.fullmatch(str(ref or "")):
        _raise(
            code,
            f"{field_name} 不是合法提交标识",
            reason="invalid_commit",
            field=field_name,
        )
    try:
        result = _run_git_bytes(["rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        _raise(
            code,
            f"无法解析 {field_name}（git 不可用）",
            reason="git_unavailable",
            field=field_name,
        )
    sha = result.stdout.decode("utf-8", errors="replace").strip()
    if result.returncode != 0 or not sha:
        _raise(
            code,
            f"{field_name} 在当前 worktree 中不可解析",
            reason="not_a_commit",
            field=field_name,
        )
    return sha


def compute_patch_digest(
    workspace_ref: str, snapshot_commit: str, head_commit: str
) -> str:
    """计算 ``snapshot_commit..head_commit`` 的 git diff 摘要（裸 64 hex）。

    - 只读两条已提交提交之间的 diff（``--binary --full-index --no-renames``），
      **不**看工作区 / 索引，所以源仓库未提交改动不会混进 patch；
    - ``head_commit`` 必须是 ``snapshot_commit`` 的后代（否则拒绝）。
    """
    ref = str(workspace_ref or "").strip()
    if not ref or not os.path.isdir(ref):
        _raise(
            CODE_HEAD_COMMIT_MISMATCH,
            "分支 worktree 不存在，无法核对 head_commit",
            reason="worktree_missing",
            field="head_commit",
        )
    snapshot = _resolve_commit(
        ref, snapshot_commit, field_name="snapshot_commit", code=CODE_COMMIT_MISMATCH
    )
    head = _resolve_commit(
        ref, head_commit, field_name="head_commit", code=CODE_HEAD_COMMIT_MISMATCH
    )
    try:
        ancestor = _run_git_bytes(
            ["merge-base", "--is-ancestor", snapshot, head], cwd=ref
        )
    except (OSError, subprocess.SubprocessError):
        _raise(
            CODE_HEAD_COMMIT_MISMATCH,
            "无法校验 head_commit 与 snapshot_commit 的祖先关系",
            reason="git_unavailable",
            field="head_commit",
        )
    if ancestor.returncode != 0:
        _raise(
            CODE_HEAD_COMMIT_MISMATCH,
            "head_commit 不是 snapshot_commit 的后代提交",
            reason="head_not_descendant",
            field="head_commit",
        )
    try:
        diff = _run_git_bytes(
            [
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
            cwd=ref,
        )
    except (OSError, subprocess.SubprocessError):
        _raise(
            CODE_PATCH_DIGEST_MISMATCH,
            "无法计算 patch 摘要（git 不可用）",
            reason="git_unavailable",
            field="patch_digest",
        )
    if diff.returncode != 0:
        _raise(
            CODE_PATCH_DIGEST_MISMATCH,
            "git diff 失败，无法计算 patch 摘要",
            reason="git_failed",
            field="patch_digest",
            exit_code=diff.returncode,
        )
    return hashlib.sha256(diff.stdout).hexdigest()


# ═══════════════════════════════════════════════════════════════════════
# 提交（校验 + 幂等 + 分支状态 + agent_events）
# ═══════════════════════════════════════════════════════════════════════


def _visible_run(conn: Any, run_id: str, viewer_uid: str) -> dict[str, Any]:
    run = store.get_run(conn, str(run_id or ""))
    uid = str(viewer_uid or "")
    if run is None or not uid or uid not in (
        str(run.get("owner_uid") or ""),
        str(run.get("created_by_uid") or ""),
    ):
        _raise(
            CODE_AGENT_RUN_NOT_FOUND,
            f"run={run_id} 不存在或不可见",
            run_id=str(run_id or ""),
        )
    return run


def _find_existing(
    conn: Any, run_id: str, manifest_digest: str
) -> dict[str, Any] | None:
    for item in store.list_handoffs(conn, agent_run_id=run_id, limit=200):
        if item.get("manifest_digest") == manifest_digest:
            return item
    return None


def submit_handoff(
    conn: Any,
    *,
    viewer_uid: str,
    run_id: str,
    manifest: Any,
    now_ms: int,
) -> dict[str, Any]:
    """校验并提交 handoff（调用方持 ``BEGIN IMMEDIATE`` 事务；``commit=False``）。

    返回 ``{run, handoff, created, manifest_digest, branch_state, acceptance_state}``。
    """
    run_id_s = str(run_id or "").strip()
    if not run_id_s:
        _raise(CODE_MANIFEST_INVALID, "run_id_required", reason="missing_field", field="run_id")
    run = _visible_run(conn, run_id_s, viewer_uid)
    run_id_s = str(run["run_id"])
    branch_id = str(run.get("branch_id") or "").strip()
    engineering = bool(branch_id)
    normalized = validate_manifest(
        manifest,
        expected_run_id=run_id_s,
        expected_branch_id=branch_id or None,
        engineering=engineering,
    )
    digest = compute_manifest_digest(normalized)
    stamp = int(now_ms)

    existing = _find_existing(conn, run_id_s, digest)
    if existing is not None:
        branch = store.get_branch(conn, branch_id) if engineering else None
        return {
            "run": run,
            "handoff": existing,
            "created": False,
            "manifest_digest": digest,
            "branch_state": str(branch.get("state") or "") if branch else None,
            "acceptance_state": (
                str(branch.get("acceptance_state") or "pending")
                if branch
                else "not_required"
            ),
        }

    if str(run.get("status") or "") != "succeeded":
        _raise(
            CODE_RUN_NOT_SUCCEEDED,
            f"run={run_id_s} 尚未成功执行（status={run.get('status')}），不得提交 handoff",
            run_id=run_id_s,
            status=str(run.get("status") or ""),
            reason="run_not_succeeded",
        )

    branch: dict[str, Any] | None = None
    if engineering:
        branch = store.get_branch(conn, branch_id)
        uid = str(viewer_uid or "")
        if branch is None or uid not in (
            str(branch.get("created_by_uid") or ""),
            str(run.get("owner_uid") or ""),
            str(run.get("created_by_uid") or ""),
        ):
            _raise(
                CODE_AGENT_BRANCH_NOT_FOUND,
                f"branch={branch_id} 不存在或不可见",
                branch_id=branch_id,
            )
        if str(branch.get("current_run_id") or "") != run_id_s:
            _raise(
                CODE_NOT_CURRENT_RUN,
                f"run={run_id_s} 不是分支 {branch_id} 的当前 run",
                run_id=run_id_s,
                branch_id=branch_id,
                current_run_id=str(branch.get("current_run_id") or "") or None,
            )
        state = str(branch.get("state") or "")
        if state not in ("open", "submitted"):
            _raise(
                CODE_BRANCH_NOT_ACTIVE,
                f"branch={branch_id} 状态为 {state}，不接受 handoff",
                branch_id=branch_id,
                state=state,
            )
        if (
            normalized["base_commit"] != str(branch.get("base_commit") or "")
            or normalized["snapshot_commit"] != str(branch.get("base_snapshot_commit") or "")
        ):
            _raise(
                CODE_COMMIT_MISMATCH,
                "base_commit / snapshot_commit 与分支冻结值不一致",
                reason="branch_commit_mismatch",
                base_commit_expected=str(branch.get("base_commit") or ""),
                base_commit_actual=normalized["base_commit"],
                snapshot_commit_expected=str(branch.get("base_snapshot_commit") or ""),
                snapshot_commit_actual=normalized["snapshot_commit"],
            )
        worktree = str(branch.get("workspace_ref") or "").strip()
        actual_head = workspace.current_head(worktree) if worktree else ""
        if not actual_head or actual_head != normalized["head_commit"]:
            _raise(
                CODE_HEAD_COMMIT_MISMATCH,
                "head_commit 不是 worktree 当前真实提交",
                reason="worktree_head_mismatch",
                head_commit_expected=actual_head or None,
                head_commit_actual=normalized["head_commit"],
            )
        computed_patch = compute_patch_digest(
            worktree, normalized["snapshot_commit"], normalized["head_commit"]
        )
        if computed_patch != normalized["patch_digest"]:
            _raise(
                CODE_PATCH_DIGEST_MISMATCH,
                "patch_digest 与 snapshot_commit..head_commit 摘要不一致",
                reason="patch_digest_mismatch",
                patch_digest_expected=computed_patch,
                patch_digest_actual=normalized["patch_digest"],
            )
        if str(branch.get("env_state") or "") == "drift":
            _raise(
                CODE_ENV_DRIFT,
                "branch 环境已漂移（env_state=drift），不得提交 handoff",
                branch_id=branch_id,
                reason="env_state_drift",
                env_state="drift",
            )
        expected_fp = branch_env.fingerprint_digest(branch.get("env_fingerprint"))
        actual_fp = branch_env.fingerprint_digest(normalized["env_fingerprint"])
        if expected_fp != actual_fp:
            _raise(
                CODE_ENV_DRIFT,
                "env_fingerprint 与分支当前指纹不一致",
                branch_id=branch_id,
                reason="fingerprint_mismatch",
                env_fingerprint_expected=expected_fp,
                env_fingerprint_actual=actual_fp,
            )

    if store.has_unknown_effect(conn, run_id_s):
        _raise(
            CODE_UNKNOWN_EFFECT,
            f"run={run_id_s} 存在 unknown effect，需先 reconcile",
            run_id=run_id_s,
            reason="unknown_effect",
        )

    handoff, dedup = store.submit_handoff(
        conn,
        agent_run_id=run_id_s,
        submitted_by_uid=str(viewer_uid or ""),
        manifest_digest=digest,
        manifest=normalized,
        branch_id=normalized.get("branch_id"),
        base_commit=str(normalized.get("base_commit") or ""),
        snapshot_commit=str(normalized.get("snapshot_commit") or ""),
        head_commit=str(normalized.get("head_commit") or ""),
        patch_digest=str(normalized.get("patch_digest") or ""),
        env_fingerprint=normalized.get("env_fingerprint") or None,
        context_delta_ref=str(normalized.get("context_delta_ref") or ""),
        commands=normalized["commands"],
        now_ms=stamp,
        commit=False,
    )
    created = not dedup
    branch_state: str | None = None
    acceptance_state = "not_required"
    if created and engineering and branch is not None:
        try:
            branch_after = store.update_branch(
                conn,
                branch_id,
                expected_version=int(branch["version"]),
                state="submitted",
                head_commit=normalized["head_commit"],
                now_ms=stamp,
                commit=False,
            )
        except store.VersionConflict:
            _raise(
                CODE_VERSION_CONFLICT,
                "branch 版本冲突（并发修改）；请重读后重试",
                branch_id=branch_id,
                reason="branch_version_conflict",
            )
        branch_state = str(branch_after.get("state") or "submitted")
        acceptance_state = str(branch_after.get("acceptance_state") or "pending")
        store.append_event(
            conn,
            run_id_s,
            EVENT_HANDOFF_SUBMITTED,
            actor_uid=str(viewer_uid or ""),
            payload={
                "delivery_id": handoff["delivery_id"],
                "manifest_digest": digest,
                "branch_id": branch_id,
                "head_commit": normalized["head_commit"],
                "patch_digest": normalized["patch_digest"],
                "changed_files_count": len(normalized["changed_files"]),
                "env_fingerprint_digest": branch_env.fingerprint_digest(
                    normalized["env_fingerprint"]
                ),
                "acceptance_state": acceptance_state,
            },
            now_ms=stamp,
            commit=False,
        )
    elif created:
        branch_state = None
        acceptance_state = "not_required"
        store.append_event(
            conn,
            run_id_s,
            EVENT_HANDOFF_SUBMITTED,
            actor_uid=str(viewer_uid or ""),
            payload={
                "delivery_id": handoff["delivery_id"],
                "manifest_digest": digest,
                "branch_id": None,
                "acceptance_state": "not_required",
                "changed_files_count": len(normalized["changed_files"]),
            },
            now_ms=stamp,
            commit=False,
        )

    return {
        "run": run,
        "handoff": handoff,
        "created": created,
        "manifest_digest": digest,
        "branch_state": branch_state,
        "acceptance_state": acceptance_state,
    }


def handoff_view(conn: Any, *, viewer_uid: str, run_id: str) -> dict[str, Any] | None:
    """``GET /v1/agent-runs/{runId}/handoff`` 读模型（owner 隔离）。

    不可见 / 不存在 ⇒ ``None``（调用方回 404 ``agent_run_not_found``）；
    可见但尚未提交 handoff ⇒ ``{run_id, handoff: None, manifest_digest: \"\"}``。
    """
    run = store.get_run(conn, str(run_id or ""))
    uid = str(viewer_uid or "")
    if run is None or not uid or uid not in (
        str(run.get("owner_uid") or ""),
        str(run.get("created_by_uid") or ""),
    ):
        return None
    items = store.list_handoffs(conn, agent_run_id=str(run_id), limit=1)
    latest = items[0] if items else None
    return {
        "run_id": str(run["run_id"]),
        "handoff": latest,
        "manifest_digest": str(latest.get("manifest_digest") or "") if latest else "",
    }


__all__ = [
    "CODE_AGENT_BRANCH_NOT_FOUND",
    "CODE_AGENT_RUN_NOT_FOUND",
    "CODE_BRANCH_NOT_ACTIVE",
    "CODE_COMMIT_MISMATCH",
    "CODE_ENV_DRIFT",
    "CODE_HEAD_COMMIT_MISMATCH",
    "CODE_MANIFEST_INVALID",
    "CODE_NOT_CURRENT_RUN",
    "CODE_PATCH_DIGEST_MISMATCH",
    "CODE_RUN_NOT_SUCCEEDED",
    "CODE_SECRET_DETECTED",
    "CODE_UNKNOWN_EFFECT",
    "CODE_VERSION_CONFLICT",
    "EVENT_HANDOFF_SUBMITTED",
    "HandoffError",
    "MANIFEST_VERSION",
    "MAX_CANDIDATE_DELTA_BYTES",
    "MAX_CANDIDATE_DELTA_ITEMS",
    "compute_manifest_digest",
    "compute_patch_digest",
    "handoff_view",
    "normalize_patch_digest",
    "submit_handoff",
    "validate_manifest",
]
