"""Context manifest（0.3.0 · S2b1）：spawn / fork / verified checkpoint 前缀 / digest。

Design: docs/design/agent-branches.md §9（Context & Workspace Protocol 前半）

职责边界：

- **纯函数层**：无 SQL、无写库、无时钟。输入 = 请求的 ``context`` 块 + 父 run 行
  （:func:`shepherd.flow.agent_branch_store.run_to_dict` 形状）+ 父 run 的 checkpoint
  列表（``checkpoint_to_dict`` 形状），输出 :class:`ContextResolution`
  （``mode`` + 冻结 ``manifest``）。落库由 ``flow/commands.py`` 的 ``BEGIN IMMEDIATE``
  事务内调用 ``agent_run_lifecycle`` 完成。
- **两种上下文模式**（docs/design/agent-branches.md §18.4）：

  - ``spawn``（默认 · fresh）：**不复制父会话**。manifest 只带调用方显式给的任务说明 /
    项目规则 / 相关文件 / 验收要求（``included_refs``），``base_checkpoint_id`` 为空、
    ``cut_index = 0``。即使 run 有 ``parent_run_id`` 也不从父 run 取任何上下文。
  - ``fork``：**只能从父 run 的 verified checkpoint 前缀**截取。记录
    ``base_checkpoint_id`` 与 ``cut_index``（= 截点 checkpoint 在父 run 里的 ``seq``，
    前缀 = ``seq <= cut_index`` 的全部 checkpoint，且必须全部 ``verified``）。
    checkpoint 以 ``kind=checkpoint`` 的 ref 记进 ``included_refs``（只带摘要，
    不带正文）。父 run 缺失 / 无 checkpoint / checkpoint 非 verified → **明确错误码
    拒绝，不静默降级为 spawn**。
- **manifest 形状**（必带）：``version`` / ``mode`` / ``base_checkpoint_id`` /
  ``cut_index`` / ``included_refs`` / ``digest``（+ 诊断用的 ``parent_run_id``）。
  规范序列化（排序键、无空格、UTF-8）后计算 SHA-256 作为 ``digest``；**同输入同
  digest**，改任何 ref 或字段 digest 即变。不含时间戳（否则同输入无法同 digest）。
- **拒绝**：``included_refs`` 的每个条目必须是白名单 ``kind``（task / rule / file /
  acceptance）+ 必填 ``ref`` 与非空 ``digest``；拒绝 path traversal（绝对路径、
  ``..`` 段、反斜杠、percent-encoded 遍历）与明显密钥 / 凭据模式；拒绝「完整对话」
  类 kind（不在白名单即拒）。校验失败一律抛 :class:`ContextError`（稳定错误码）。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NoReturn

# ── 稳定错误码（与 ``flow/commands.py`` / ``api/errors.py`` 同一字面量）─────────
#
# checkpoint 族的三个拒绝码与 ``flow/agent_run_lifecycle.py`` 的 S1b 码**同字面量**
# （checkpoint 不由父 run 持有 / 非 verified / 根本没有 verified checkpoint —— 同一
# 语义不另起名字）。下面只新增 context 专属的 6 个码。

#: fork 但没有父 run（``parent_run_id`` 缺失或不可见）。
CODE_FORK_REQUIRES_PARENT = "context_fork_requires_parent"
#: 截点 checkpoint 不存在或不属于父 run（与 S1b ``checkpoint_not_found`` 同字面量）。
CODE_CHECKPOINT_NOT_FOUND = "checkpoint_not_found"
#: 截点 / 前缀里的 checkpoint 不是 ``verified``（与 S1b 同字面量）。
CODE_CHECKPOINT_NOT_VERIFIED = "checkpoint_not_verified"
#: 父 run 没有任何可用的 verified checkpoint（与 S1b 同字面量）。
CODE_NO_VERIFIED_CHECKPOINT = "no_verified_checkpoint"
#: ``cut_index`` 越界（< 1 或大于父 run 最大 ``seq``）。
CODE_CUT_INDEX_OUT_OF_RANGE = "context_cut_index_out_of_range"
#: 同时给了 ``base_checkpoint_id`` 与 ``cut_index`` 但两者不一致。
CODE_CUT_INDEX_MISMATCH = "context_cut_index_mismatch"
#: ref 里出现明显密钥 / 凭据模式。
CODE_SECRET_DETECTED = "context_secret_detected"
#: ref 的 path / ref 含路径穿越或绝对路径。
CODE_PATH_TRAVERSAL = "context_path_traversal"
#: 已落库 manifest 的 ``digest`` 对不上 / 形状被篡改 / 与 ``context_mode`` 不一致。
CODE_MANIFEST_TAMPERED = "context_manifest_tampered"
#: 已有 manifest 的 run 不能再次 attach（创建 / attach 写入后不可变）。
CODE_MANIFEST_IMMUTABLE = "context_manifest_immutable"
#: 请求形状非法（沿用全局 ``invalid_argument`` 字面量）。
CODE_INVALID_ARGUMENT = "invalid_argument"

# ── manifest 常量 ────────────────────────────────────────────────────────────

#: manifest schema 版本（结构变更才 +1）。
MANIFEST_VERSION = 1

MODE_SPAWN = "spawn"
MODE_FORK = "fork"
CONTEXT_MODES: tuple[str, ...] = (MODE_SPAWN, MODE_FORK)

#: 调用方可以在 ``included_refs`` 里声明的 kind（**不含** ``checkpoint``：那由
#: 服务端在 fork 时按 verified 前缀生成；也不含 conversation / transcript ——
#: 完整对话不在 manifest 允许的内容范围内）。
REF_KINDS: tuple[str, ...] = ("task", "rule", "file", "acceptance")
#: fork 时服务端为前缀 checkpoint 生成的 ref kind。
CHECKPOINT_REF_KIND = "checkpoint"
ALL_REF_KINDS: tuple[str, ...] = REF_KINDS + (CHECKPOINT_REF_KIND,)

#: ``context`` 请求块允许的键（白名单；其它键 400，fail closed 不静默忽略）。
CONTEXT_REQUEST_KEYS: tuple[str, ...] = (
    "mode",
    "included_refs",
    "base_checkpoint_id",
    "cut_index",
)
#: ref 条目允许的键。
REF_KEYS: tuple[str, ...] = ("kind", "path", "ref", "digest")

MAX_REFS = 128
MAX_REF_LEN = 1024
MAX_PATH_LEN = 512
MAX_DIGEST_LEN = 80
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]{0,15}$")

#: 明显密钥 / 凭据模式（ref / path 里出现即拒；不做语义推断，只打确定的形态）。
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("provider_secret_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("bearer_token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{16,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.")),
    (
        "credential_assignment",
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?key|secret|password|passwd|token)\b"
            r"\s*[:=]\s*[^\s\"']{6,}"
        ),
    ),
)


@dataclass(frozen=True)
class ContextError(ValueError):
    """上下文校验失败（``code`` 稳定；``details`` 进错误信封 details）。"""

    code: str
    message: str = ""
    details: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.details is None:
            object.__setattr__(self, "details", {})

    def __str__(self) -> str:  # pragma: no cover - 仅调试可读
        return f"{self.code}: {self.message or self.code}"


def _fail(code: str, message: str = "", **details: Any) -> NoReturn:
    raise ContextError(code, message or code, dict(details))


# ── 规范序列化 / digest ──────────────────────────────────────────────────────


def canonical_json(value: Any) -> str:
    """规范 JSON：排序键、无多余空格、UTF-8 可读字符（跨进程逐字节稳定）。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def compute_digest(manifest: Mapping[str, Any]) -> str:
    """manifest 的 SHA-256（排除 ``digest`` 自身，规范序列化后计算）。"""
    payload = {k: v for k, v in manifest.items() if k != "digest"}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_ref_digest(value: Any) -> str:
    """ref 的内容摘要 ⇒ ``sha256:<64 hex>``（接受裸 64 hex 或带 ``sha256:`` 前缀）。

    其它形状（空串 / 太短 / 非 hex / 带密钥特征）一律 400。
    """
    if not isinstance(value, str):
        _fail(CODE_INVALID_ARGUMENT, "ref_digest_not_string", field="digest")
    text = value.strip()
    if len(text) > MAX_DIGEST_LEN:
        _fail(CODE_INVALID_ARGUMENT, "ref_digest_invalid", field="digest")
    body = text[7:] if text.lower().startswith("sha256:") else text
    if not _HEX64.fullmatch(body.lower()):
        _fail(CODE_INVALID_ARGUMENT, "ref_digest_invalid", field="digest")
    return "sha256:" + body.lower()


# ── 安全检查（path traversal / 密钥模式）─────────────────────────────────────


def _segment_has_traversal(text: str) -> bool:
    """``text`` 是否含路径穿越 / 绝对路径形态。"""
    if "\x00" in text or "\\" in text:
        return True
    lowered = text.lower()
    if "%2e" in lowered or "%2f" in lowered:
        return True
    candidate = text
    if ":" in text and "://" not in text:
        scheme, _, rest = text.partition(":")
        if _SCHEME.fullmatch(scheme):
            candidate = rest
    if candidate.startswith("/") or candidate.startswith("~"):
        return True
    if re.match(r"^[A-Za-z]:", candidate):
        return True
    parts = [p for p in candidate.split("/") if p not in ("", ".")]
    return any(p == ".." for p in parts)


def detect_secret_pattern(text: str) -> str:
    """返回命中的密钥 / 凭据模式名（空串 = 没命中）。"""
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            return label
    return ""


def _check_text_safety(value: str, *, field_name: str) -> None:
    if _segment_has_traversal(value):
        _fail(
            CODE_PATH_TRAVERSAL,
            f"{field_name} 含路径穿越 / 绝对路径形态",
            field=field_name,
        )
    hit = detect_secret_pattern(value)
    if hit:
        _fail(
            CODE_SECRET_DETECTED,
            f"{field_name} 命中密钥 / 凭据模式：{hit}",
            field=field_name,
            pattern=hit,
        )


# ── included_refs 规范化 ─────────────────────────────────────────────────────


def normalize_ref(raw: Any, *, index: int = 0) -> dict[str, str]:
    """单个 ref 条目 → 规范化 dict（白名单键 + 必填校验 + 安全检查）。"""
    if not isinstance(raw, Mapping):
        _fail(CODE_INVALID_ARGUMENT, "ref_not_object", field=f"included_refs[{index}]")
    unknown = sorted(str(k) for k in raw if str(k) not in REF_KEYS)
    if unknown:
        _fail(
            CODE_INVALID_ARGUMENT,
            f"unknown_ref_key:{unknown[0]}",
            field=f"included_refs[{index}]",
            key=unknown[0],
        )
    if "kind" not in raw:
        _fail(CODE_INVALID_ARGUMENT, "ref_kind_required", field=f"included_refs[{index}]")
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind.strip() not in REF_KINDS:
        _fail(
            CODE_INVALID_ARGUMENT,
            "ref_kind_invalid",
            field=f"included_refs[{index}].kind",
            allowed=list(REF_KINDS),
        )
    kind_s = kind.strip()
    path_raw = raw.get("path", "")
    if path_raw is None:
        path_raw = ""
    if not isinstance(path_raw, str):
        _fail(CODE_INVALID_ARGUMENT, "ref_path_not_string", field=f"included_refs[{index}].path")
    path_s = path_raw.strip()
    if len(path_s) > MAX_PATH_LEN:
        _fail(CODE_INVALID_ARGUMENT, "ref_path_too_long", field=f"included_refs[{index}].path")
    ref_raw = raw.get("ref")
    if not isinstance(ref_raw, str) or not ref_raw.strip():
        _fail(CODE_INVALID_ARGUMENT, "ref_required", field=f"included_refs[{index}].ref")
    ref_s = ref_raw.strip()
    if len(ref_s) > MAX_REF_LEN:
        _fail(CODE_INVALID_ARGUMENT, "ref_too_long", field=f"included_refs[{index}].ref")
    if "digest" not in raw:
        _fail(CODE_INVALID_ARGUMENT, "ref_digest_required", field=f"included_refs[{index}].digest")
    digest_s = normalize_ref_digest(raw.get("digest"))
    # 安全判据作用在 path 与 ref 两处（ref 里也可能粘着路径 / 凭据）。
    _check_text_safety(path_s, field_name=f"included_refs[{index}].path")
    _check_text_safety(ref_s, field_name=f"included_refs[{index}].ref")
    return {"kind": kind_s, "path": path_s, "ref": ref_s, "digest": digest_s}


def _normalize_refs(raw: Any) -> list[dict[str, str]]:
    """``included_refs`` → 排序去重后的规范化列表（顺序无关 ⇒ 同集合同 digest）。"""
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        _fail(CODE_INVALID_ARGUMENT, "included_refs_not_list", field="included_refs")
    if len(raw) > MAX_REFS:
        _fail(CODE_INVALID_ARGUMENT, "included_refs_too_many", field="included_refs", max=MAX_REFS)
    refs = [normalize_ref(item, index=idx) for idx, item in enumerate(raw)]
    return _sort_refs(refs)


def _sort_refs(refs: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    """按 (kind, path, ref, digest) 排序并去重 —— 规范序，digest 与输入顺序无关。"""
    seen: set[tuple[str, str, str, str]] = set()
    out: list[dict[str, str]] = []
    for item in sorted(
        refs,
        key=lambda r: (str(r.get("kind", "")), str(r.get("path", "")), str(r.get("ref", "")), str(r.get("digest", ""))),
    ):
        key = (
            str(item.get("kind", "")),
            str(item.get("path", "")),
            str(item.get("ref", "")),
            str(item.get("digest", "")),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "kind": key[0],
                "path": key[1],
                "ref": key[2],
                "digest": key[3],
            }
        )
    return out


# ── manifest 构造 / 校验 ─────────────────────────────────────────────────────


def build_manifest(
    *,
    mode: str,
    included_refs: Sequence[Mapping[str, str]],
    base_checkpoint_id: str = "",
    cut_index: int = 0,
    parent_run_id: str = "",
) -> dict[str, Any]:
    """构造带规范 ``digest`` 的 manifest（不含时间戳 —— 同输入同 digest）。"""
    manifest: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "mode": mode,
        "base_checkpoint_id": str(base_checkpoint_id or ""),
        "cut_index": int(cut_index),
        "parent_run_id": str(parent_run_id or ""),
        "included_refs": [dict(item) for item in included_refs],
    }
    manifest["digest"] = compute_digest(manifest)
    return manifest


def _refs_shape_ok(refs: Any) -> bool:
    if not isinstance(refs, list):
        return False
    for item in refs:
        if not isinstance(item, Mapping):
            return False
        if set(item.keys()) != set(REF_KEYS):
            return False
        if item.get("kind") not in ALL_REF_KINDS:
            return False
        if not all(isinstance(item.get(k), str) for k in REF_KEYS):
            return False
        if not item.get("ref") or not item.get("digest"):
            return False
    return True


def verify_manifest(manifest: Any) -> bool:
    """完整性自检：``digest`` 对得上 **且** 形状 / 模式自洽（被篡改 ⇒ ``False``）。"""
    if not isinstance(manifest, Mapping) or not manifest:
        return False
    given = manifest.get("digest")
    if not isinstance(given, str) or not _HEX64.fullmatch(given):
        return False
    if manifest.get("version") != MANIFEST_VERSION:
        return False
    mode = manifest.get("mode")
    if mode not in CONTEXT_MODES:
        return False
    cut_index = manifest.get("cut_index")
    if isinstance(cut_index, bool) or not isinstance(cut_index, int):
        return False
    base_cp = manifest.get("base_checkpoint_id")
    if not isinstance(base_cp, str):
        return False
    parent_run_id = manifest.get("parent_run_id", "")
    if not isinstance(parent_run_id, str):
        return False
    if not _refs_shape_ok(manifest.get("included_refs")):
        return False
    if mode == MODE_SPAWN and (cut_index != 0 or base_cp != ""):
        return False
    if mode == MODE_FORK and (cut_index < 1 or not base_cp or not parent_run_id):
        return False
    try:
        return given == compute_digest(manifest)
    except Exception:  # pragma: no cover - 极端不可序列化对象
        return False


def require_valid_manifest(manifest: Any) -> dict[str, Any]:
    """校验 manifest；不通过 ⇒ :data:`CODE_MANIFEST_TAMPERED`。"""
    if not verify_manifest(manifest):
        _fail(CODE_MANIFEST_TAMPERED, "context_manifest 被篡改或 digest 不匹配")
    assert isinstance(manifest, Mapping)  # noqa: S101 - verify_manifest 已判
    return dict(manifest)


def verify_run_manifest(run: Mapping[str, Any]) -> None:
    """校验一条 run 行上冻结的 manifest（``context_mode`` 与 ``context_manifest`` 自洽）。

    - 没有 ``context_mode`` 且 manifest 为空 ⇒ 旧 run（S2b1 之前）—— 放行；
    - 有 ``context_mode`` ⇒ manifest 必须存在、可校验、且 ``manifest.mode == context_mode``；
    - 有 manifest 但没 ``context_mode`` ⇒ 篡改。
    失败一律 :data:`CODE_MANIFEST_TAMPERED`。
    """
    mode = str(run.get("context_mode") or "")
    manifest = run.get("context_manifest")
    if not mode:
        if manifest:
            _fail(CODE_MANIFEST_TAMPERED, "context_manifest 无对应 context_mode", reason="mode_missing")
        return
    if mode not in CONTEXT_MODES:
        _fail(CODE_MANIFEST_TAMPERED, f"未知 context_mode={mode}", reason="mode_invalid")
    if not isinstance(manifest, Mapping) or not manifest:
        _fail(CODE_MANIFEST_TAMPERED, "context_manifest 缺失", reason="manifest_missing")
    if not verify_manifest(manifest):
        _fail(CODE_MANIFEST_TAMPERED, "context_manifest 被篡改或 digest 不匹配", reason="digest_mismatch")
    if str(manifest.get("mode") or "") != mode:
        _fail(CODE_MANIFEST_TAMPERED, "context_manifest.mode 与 context_mode 不一致", reason="mode_mismatch")


# ── 解析结果 ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ContextResolution:
    """解析结果：mode + 冻结 manifest。"""

    mode: str
    manifest: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.manifest is None:
            object.__setattr__(self, "manifest", {})

    def to_preview(self) -> dict[str, Any]:
        """preview 响应体（不落库的解析结果；与 ``AgentRun.context_*`` 同形）。"""
        return {"context_mode": self.mode, "context_manifest": dict(self.manifest)}


# ── checkpoint 前缀解析（fork）───────────────────────────────────────────────


def _checkpoint_ref_digest(checkpoint: Mapping[str, Any]) -> str:
    """checkpoint 的内容摘要：优先 ``state_digest``，缺省对稳定标识字段取 SHA-256。"""
    raw = str(checkpoint.get("state_digest") or "").strip()
    if raw:
        body = raw[7:] if raw.lower().startswith("sha256:") else raw
        if _HEX64.fullmatch(body.lower()):
            return "sha256:" + body.lower()
        return "sha256:" + _sha256_text(raw)
    ident = {
        "checkpoint_id": str(checkpoint.get("checkpoint_id") or ""),
        "step_key": str(checkpoint.get("step_key") or ""),
        "state_ref": str(checkpoint.get("state_ref") or ""),
    }
    return "sha256:" + _sha256_text(canonical_json(ident))


def _checkpoint_ref(checkpoint: Mapping[str, Any]) -> dict[str, str]:
    return {
        "kind": CHECKPOINT_REF_KIND,
        "path": "",
        "ref": str(checkpoint.get("checkpoint_id") or ""),
        "digest": _checkpoint_ref_digest(checkpoint),
    }


def _sorted_checkpoints(
    checkpoints: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    return sorted(
        (cp for cp in checkpoints if str(cp.get("checkpoint_id") or "")),
        key=lambda cp: int(cp.get("seq") or 0),
    )


def _resolve_fork(
    *,
    parent_run: Mapping[str, Any] | None,
    parent_checkpoints: Sequence[Mapping[str, Any]],
    refs: list[dict[str, str]],
    request: Mapping[str, Any],
) -> dict[str, Any]:
    """fork 解析：验证父 run + verified checkpoint 前缀 + ``cut_index`` 不越界。"""
    if parent_run is None:
        _fail(CODE_FORK_REQUIRES_PARENT, "fork 需要父 run（parent_run_id）", reason="parent_required")
    assert parent_run is not None  # noqa: S101
    parent_run_id = str(parent_run.get("run_id") or "").strip()
    if not parent_run_id:
        _fail(CODE_FORK_REQUIRES_PARENT, "fork 需要父 run（parent_run_id）", reason="parent_required")
    checkpoints = _sorted_checkpoints(parent_checkpoints)
    if not checkpoints:
        _fail(
            CODE_NO_VERIFIED_CHECKPOINT,
            f"父 run={parent_run_id} 没有 checkpoint，无法 fork",
            parent_run_id=parent_run_id,
            reason="no_checkpoint",
        )
    by_id = {str(cp.get("checkpoint_id")): cp for cp in checkpoints}
    by_seq = {int(cp.get("seq") or 0): cp for cp in checkpoints}
    max_seq = max(by_seq.keys())

    base_raw = request.get("base_checkpoint_id")
    base_id = str(base_raw or "").strip() if isinstance(base_raw, (str, type(None))) else ""
    if base_raw is not None and not isinstance(base_raw, str):
        _fail(CODE_INVALID_ARGUMENT, "base_checkpoint_id_not_string", field="base_checkpoint_id")
    cut_raw = request.get("cut_index")
    cut_given: int | None = None
    if cut_raw is not None:
        if isinstance(cut_raw, bool) or not isinstance(cut_raw, int):
            _fail(CODE_INVALID_ARGUMENT, "cut_index_not_integer", field="cut_index")
        cut_given = int(cut_raw)

    if base_id:
        cp = by_id.get(base_id)
        if cp is None:
            _fail(
                CODE_CHECKPOINT_NOT_FOUND,
                f"checkpoint={base_id} 不存在或不属于父 run={parent_run_id}",
                parent_run_id=parent_run_id,
                checkpoint_id=base_id,
            )
        assert cp is not None  # noqa: S101
        if str(cp.get("status") or "") != "verified":
            _fail(
                CODE_CHECKPOINT_NOT_VERIFIED,
                f"checkpoint={base_id} 状态 {cp.get('status')} 不可作为 fork 截点（只允许 verified）",
                parent_run_id=parent_run_id,
                checkpoint_id=base_id,
                checkpoint_status=str(cp.get("status") or ""),
                reason="checkpoint_not_verified",
            )
        cut = int(cp.get("seq") or 0)
        if cut_given is not None and cut_given != cut:
            _fail(
                CODE_CUT_INDEX_MISMATCH,
                f"cut_index={cut_given} 与 checkpoint={base_id} 的 seq={cut} 不一致",
                cut_index=cut_given,
                checkpoint_id=base_id,
                checkpoint_seq=cut,
            )
        base_id = str(cp.get("checkpoint_id") or "")
    elif cut_given is not None:
        if cut_given < 1 or cut_given > max_seq or cut_given not in by_seq:
            _fail(
                CODE_CUT_INDEX_OUT_OF_RANGE,
                f"cut_index={cut_given} 越界（父 run 最大 seq={max_seq}）",
                parent_run_id=parent_run_id,
                cut_index=cut_given,
                max_seq=max_seq,
            )
        cp = by_seq[cut_given]
        if str(cp.get("status") or "") != "verified":
            _fail(
                CODE_CHECKPOINT_NOT_VERIFIED,
                f"checkpoint={cp.get('checkpoint_id')} 状态 {cp.get('status')} 不可作为 fork 截点",
                parent_run_id=parent_run_id,
                checkpoint_id=str(cp.get("checkpoint_id") or ""),
                checkpoint_status=str(cp.get("status") or ""),
                reason="checkpoint_not_verified",
            )
        base_id = str(cp.get("checkpoint_id") or "")
        cut = cut_given
    else:
        # 缺省：父 run 最新一个 verified checkpoint。
        verified = [cp for cp in checkpoints if str(cp.get("status") or "") == "verified"]
        if not verified:
            _fail(
                CODE_NO_VERIFIED_CHECKPOINT,
                f"父 run={parent_run_id} 没有 verified checkpoint，无法 fork",
                parent_run_id=parent_run_id,
                reason="no_verified_checkpoint",
            )
        latest = verified[-1]
        base_id = str(latest.get("checkpoint_id") or "")
        cut = int(latest.get("seq") or 0)

    # 边界复核（cut 必须在 [1, max_seq] 且落在一个存在的 checkpoint 上）
    if cut < 1 or cut > max_seq or cut not in by_seq:
        _fail(
            CODE_CUT_INDEX_OUT_OF_RANGE,
            f"cut_index={cut} 越界（父 run 最大 seq={max_seq}）",
            parent_run_id=parent_run_id,
            cut_index=cut,
            max_seq=max_seq,
        )
    # 「verified checkpoint 前缀」：seq <= cut 的全部 checkpoint 必须都是 verified。
    prefix = [cp for cp in checkpoints if int(cp.get("seq") or 0) <= cut]
    for cp in prefix:
        status = str(cp.get("status") or "")
        if status != "verified":
            _fail(
                CODE_CHECKPOINT_NOT_VERIFIED,
                f"前缀 checkpoint={cp.get('checkpoint_id')} 状态 {status} 不是 verified",
                parent_run_id=parent_run_id,
                checkpoint_id=str(cp.get("checkpoint_id") or ""),
                checkpoint_status=status,
                reason="prefix_not_verified",
            )
    generated = [_checkpoint_ref(cp) for cp in prefix]
    included = _sort_refs(list(refs) + generated)
    return build_manifest(
        mode=MODE_FORK,
        included_refs=included,
        base_checkpoint_id=base_id,
        cut_index=cut,
        parent_run_id=parent_run_id,
    )


# ── 公开入口 ─────────────────────────────────────────────────────────────────


def resolve_context(
    request: Any,
    *,
    parent_run: Mapping[str, Any] | None = None,
    parent_checkpoints: Sequence[Mapping[str, Any]] = (),
) -> ContextResolution:
    """解析上下文请求 ⇒ :class:`ContextResolution`（**纯函数**，不落库）。

    ``request`` = ``POST /v1/agent-runs`` body 的 ``context`` 块（``None`` / ``{}``
    ⇒ 默认 ``spawn``，空 refs —— fresh，不复制父会话）。

    ``spawn``：忽略 ``parent_run`` / ``parent_checkpoints``（不继承父上下文）；
    ``base_checkpoint_id`` 必须为空、``cut_index`` 必须为 0。
    ``fork``：只从父 run 的 verified checkpoint 前缀截取（见 :func:`_resolve_fork`）。
    """
    if request is None:
        request = {}
    if not isinstance(request, Mapping):
        _fail(CODE_INVALID_ARGUMENT, "context_not_object", field="context")
    unknown = sorted(str(k) for k in request if str(k) not in CONTEXT_REQUEST_KEYS)
    if unknown:
        _fail(
            CODE_INVALID_ARGUMENT,
            f"unknown_context_key:{unknown[0]}",
            field=f"context.{unknown[0]}",
            key=unknown[0],
        )
    mode_raw = request.get("mode")
    if mode_raw is None:
        mode_raw = ""
    if not isinstance(mode_raw, str):
        _fail(CODE_INVALID_ARGUMENT, "context_mode_not_string", field="context.mode")
    mode = mode_raw.strip() or MODE_SPAWN
    if mode not in CONTEXT_MODES:
        _fail(
            CODE_INVALID_ARGUMENT,
            f"context_mode_invalid:{mode}",
            field="context.mode",
            allowed=list(CONTEXT_MODES),
        )
    refs = _normalize_refs(request.get("included_refs"))

    if mode == MODE_SPAWN:
        base_raw = request.get("base_checkpoint_id")
        if base_raw not in (None, ""):
            _fail(
                CODE_INVALID_ARGUMENT,
                "spawn 不允许 base_checkpoint_id（fresh 不复制父 checkpoint）",
                field="context.base_checkpoint_id",
            )
        cut_raw = request.get("cut_index")
        if cut_raw not in (None, 0):
            if isinstance(cut_raw, bool) or not isinstance(cut_raw, int):
                _fail(CODE_INVALID_ARGUMENT, "cut_index_not_integer", field="context.cut_index")
            _fail(
                CODE_INVALID_ARGUMENT,
                "spawn 不允许非零 cut_index（fresh 不复制父上下文）",
                field="context.cut_index",
            )
        manifest = build_manifest(mode=MODE_SPAWN, included_refs=refs)
        return ContextResolution(mode=MODE_SPAWN, manifest=manifest)

    manifest = _resolve_fork(
        parent_run=parent_run,
        parent_checkpoints=parent_checkpoints,
        refs=refs,
        request=request,
    )
    return ContextResolution(mode=MODE_FORK, manifest=manifest)


__all__ = [
    "ALL_REF_KINDS",
    "CHECKPOINT_REF_KIND",
    "CODE_CHECKPOINT_NOT_FOUND",
    "CODE_CHECKPOINT_NOT_VERIFIED",
    "CODE_CUT_INDEX_MISMATCH",
    "CODE_CUT_INDEX_OUT_OF_RANGE",
    "CODE_FORK_REQUIRES_PARENT",
    "CODE_INVALID_ARGUMENT",
    "CODE_MANIFEST_IMMUTABLE",
    "CODE_MANIFEST_TAMPERED",
    "CODE_NO_VERIFIED_CHECKPOINT",
    "CODE_PATH_TRAVERSAL",
    "CODE_SECRET_DETECTED",
    "CONTEXT_MODES",
    "CONTEXT_REQUEST_KEYS",
    "ContextError",
    "ContextResolution",
    "MANIFEST_VERSION",
    "MODE_FORK",
    "MODE_SPAWN",
    "REF_KINDS",
    "build_manifest",
    "canonical_json",
    "compute_digest",
    "detect_secret_pattern",
    "normalize_ref",
    "normalize_ref_digest",
    "require_valid_manifest",
    "resolve_context",
    "verify_manifest",
    "verify_run_manifest",
]
