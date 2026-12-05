"""项目知识库候选提交 · Project KB inbox — 智能体**只写这里**的候选知识.

设计依据 · Design: ``docs/design/project-kb-inbox-curator.md``
上游 · Upstream: ``knowledge/scaffold.py``（``inbox/`` 与模板）、
``knowledge/search.py``（``resolve_kb_root``，库位置的唯一来源）

为什么要有收件箱（而不是直接写 ``decisions/`` / ``PROJECT.md``）:

  * 正式知识区是**整理后**的结果 —— 谁都能直写，等于没有整理者；
  * 一份提案要能被裁决、被合并、被拒绝，就必须有**状态**（``proposed`` →
    ``accepted`` → ``merged`` / ``rejected``），状态得有个落脚的文件；
  * 知识进来这件事不能阻塞回答 —— 提交是**一次写文件**，整理是另一个智能体的事。

三条不变量（落在代码里，不靠调用方自觉 · Invariants）:

  * **只写 ``inbox/``**：本模块的任何写操作都局限在 ``<kb>/inbox/<name>.md``，
    其它目录只读；路径由 :func:`_proposal_path` 统一计算（拒绝 ``..`` 与绝对路径）；
  * **永不覆盖**：新提案用 ``O_CREAT|O_EXCL``；同名（同一分钟同一 slug）自动加
    ``-2`` / ``-3`` 后缀，而不是盖掉别人的提案；
  * **提交模板固定**：``what / why / evidence / scope / suggested_target /
    confidence`` —— 少一个字段就在**提交时**报错，不留半截提案等人猜。

边界（**不做** · Out of scope）:

  * 不判断提案对不对（裁决是 ``knowledge/curator.py`` 的事）；
  * 不写 ``decisions/`` / ``pitfalls/`` / ``issues/`` / ``PROJECT.md`` / ``facts.yaml``；
  * 不做语义去重（只按**内容指纹**去重：同 what + why + evidence 视为同一条）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from .search import KnowledgeError, resolve_kb_root

# ── 常量 · Constants ────────────────────────────────────────────────

#: 收件箱目录名（脚手架保证存在）· Inbox dir name.
INBOX_DIRNAME = "inbox"
#: 收件箱说明文件（不是提案）· The inbox README, never a proposal.
INBOX_README = "README.md"

#: 提案类型（与脚手架模板 / 视图一致）· Proposal types.
PROPOSAL_TYPES: tuple[str, ...] = ("decision", "pitfall", "issue-note", "fact")
#: 置信档 · Confidence levels.
CONFIDENCE_LEVELS: tuple[str, ...] = ("high", "medium", "low")
#: 默认置信档：缺省不吹高（``high`` 必须自己写）· Default confidence.
DEFAULT_CONFIDENCE = "medium"

#: 状态机 · Status machine（``proposed → accepted → merged / rejected``）.
STATUS_PROPOSED = "proposed"
STATUS_ACCEPTED = "accepted"
STATUS_MERGED = "merged"
STATUS_REJECTED = "rejected"
STATUSES: tuple[str, ...] = (STATUS_PROPOSED, STATUS_ACCEPTED, STATUS_MERGED, STATUS_REJECTED)

#: 允许的迁移（目标终态为空集）· Allowed transitions.
_TRANSITIONS: dict[str, frozenset[str]] = {
    STATUS_PROPOSED: frozenset({STATUS_ACCEPTED, STATUS_REJECTED}),
    STATUS_ACCEPTED: frozenset({STATUS_MERGED, STATUS_REJECTED}),
    STATUS_MERGED: frozenset(),
    STATUS_REJECTED: frozenset(),
}

#: 文件名：``YYYYMMDD-HHMM-slug.md``（slug 只允许小写字母 / 数字 / 连字符）.
FILENAME_RE = re.compile(r"^(?P<date>\d{8})-(?P<time>\d{4})-(?P<slug>[a-z0-9][a-z0-9-]*)\.md$")

#: 指纹长度（内容相同的两条提案共享同一个指纹）.
FINGERPRINT_LEN = 16

#: slug 长度上限（文件名别长过一行）.
MAX_SLUG_CHARS = 48

#: 建议目标必须在库内、且不能指回收件箱（提案不是「写到提案区」）.
_FORBIDDEN_TARGET_PREFIX = INBOX_DIRNAME + "/"

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(?P<meta>.*?)\r?\n---\r?\n?(?P<body>.*)\Z", re.DOTALL)
_SLUG_WORD_RE = re.compile(r"[a-z0-9]+")

#: 前置元数据的渲染顺序（固定 ⇒ 同一提案在任何机器上都是同一份文本）.
_FIELD_ORDER: tuple[str, ...] = (
    "type",
    "status",
    "what",
    "why",
    "confidence",
    "scope",
    "evidence",
    "suggested_target",
    "fact",
    "source",
    "author",
    "created_at",
    "fingerprint",
    "merged_into",
    "reason",
)
#: 列表形态的字段（写成块序列）· Fields rendered as block sequences.
_LIST_FIELDS: frozenset[str] = frozenset({"scope", "evidence"})


class InboxError(RuntimeError):
    """收件箱操作失败（库不存在 / 提案格式非法 / 目录缺失 …）."""


class InvalidProposal(InboxError):
    """提案不合法（类型 / 必填字段 / 置信档 / 建议目标越界 …）."""


class ProposalNotFound(InboxError):
    """提案不存在（文件名或相对路径对不上任何文件）."""


class InvalidTransition(InboxError):
    """状态迁移非法（跳过 ``accepted``、或从终态再迁）."""


@dataclass(frozen=True)
class Proposal:
    """一条候选知识 · One inbox proposal.

    ``path`` 是**相对知识库根**的 posix 路径（``inbox/20261205-1340-x.md``）——
    引用形态与检索命中一致，可以直接 ``path:line`` 回溯。
    """

    path: str
    filename: str
    type: str
    status: str
    what: str
    why: str
    evidence: tuple[str, ...]
    scope: tuple[str, ...]
    suggested_target: str
    confidence: str
    source: str
    author: str
    created_at: str
    fingerprint: str
    merged_into: str
    reason: str
    fact: dict[str, Any] | None
    body: str
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "type": self.type,
            "status": self.status,
            "what": self.what,
            "why": self.why,
            "evidence": list(self.evidence),
            "scope": list(self.scope),
            "suggested_target": self.suggested_target,
            "confidence": self.confidence,
            "source": self.source,
            "author": self.author,
            "created_at": self.created_at,
            "fingerprint": self.fingerprint,
            "merged_into": self.merged_into,
            "reason": self.reason,
            "fact": self.fact,
        }


@dataclass(frozen=True)
class SubmitResult:
    """一次提交的结果 · Outcome of one submit.

    ``created=False`` 表示**命中已有提案**（内容指纹相同）：没有写新文件，
    ``proposal`` 是那条已有提案，``duplicate_of`` 是它的相对路径。
    """

    proposal: Proposal
    created: bool
    duplicate_of: str = ""


@dataclass(frozen=True)
class InboxScan:
    """收件箱扫描结果 · One scan of the inbox.

    ``invalid`` 是**读不懂**的文件（缺 frontmatter / 文件名不合规）——
    不抛错，因为巡检（``curator.run_lint``）要能把它们报出来。
    """

    proposals: tuple[Proposal, ...]
    invalid: tuple[dict[str, str], ...]


# ── 值渲染 · Rendering ─────────────────────────────────────────────

def _yaml_scalar(value: str) -> str:
    """任意字符串写成合法 YAML 双引号标量（中文保持原样）."""
    return json.dumps(str(value), ensure_ascii=False)


def _render_frontmatter(fields: dict[str, Any]) -> str:
    """按固定顺序渲染前置元数据（未知字段排在有名字段之后，按键名排序）."""
    lines = ["---"]
    known = [name for name in _FIELD_ORDER if name in fields]
    unknown = sorted(name for name in fields if name not in _FIELD_ORDER)
    for name in known + unknown:
        value = fields[name]
        if value is None or value == "" or value == () or value == []:
            if isinstance(value, (list, tuple)):
                lines.append(f"{name}: []")
            elif isinstance(value, dict):
                lines.append(f"{name}: {{}}")
            # 标量的空值不写：缺省即「没有」，写一行空串只是噪音
            continue
        if name in _LIST_FIELDS or isinstance(value, (list, tuple)):
            lines.append(f"{name}:")
            for item in value:
                lines.append(f"  - {_yaml_scalar(item)}")
        elif isinstance(value, dict):
            # 结构化载荷（目前只有 fact）写成单行 JSON —— YAML 是 JSON 的超集
            lines.append(f"{name}: {json.dumps(value, ensure_ascii=False, sort_keys=True)}")
        else:
            lines.append(f"{name}: {_yaml_scalar(value)}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _render_body(what: str, why: str, evidence: Iterable[str], scope: Iterable[str]) -> str:
    """提案正文（人读部分）· Human-readable body of a proposal."""
    parts = [f"# {what}", "", "## 背景", "", why.strip() or "（未说明）"]
    evidence = [item for item in evidence if str(item).strip()]
    if evidence:
        parts += ["", "## 证据", ""]
        parts += [f"- {item}" for item in evidence]
    scope = [item for item in scope if str(item).strip()]
    if scope:
        parts += ["", "## 影响范围", ""]
        parts += [f"- {item}" for item in scope]
    return "\n".join(parts).rstrip("\n") + "\n"


# ── 路径与校验 · Paths & validation ────────────────────────────────

def _kb_root(
    root: str | os.PathLike[str] | None, project_id: str | None
) -> Path:
    """知识库根（显式 ``root`` 优先，否则按 ``project_id`` 走绑定）."""
    try:
        return resolve_kb_root(root=root, project_id=project_id)
    except KnowledgeError as exc:  # 统一成收件箱自己的错误类型
        raise InboxError(str(exc)) from exc


def inbox_dir(kb_root: Path) -> Path:
    """``<kb>/inbox`` —— 必须已存在（建库是 scaffold 的事，这里不补目录）."""
    target = Path(kb_root) / INBOX_DIRNAME
    if not target.is_dir():
        raise InboxError(f"知识库没有 inbox/ 目录: {target}（先用 scaffold 建库）")
    return target


def _proposal_path(kb_root: Path, name: str) -> Path:
    """``inbox/<name>`` —— 名字必须是单个路径段（拒绝分隔符与 ``..``）."""
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise InvalidProposal(f"提案文件名不是合法单段名: {name!r}")
    return inbox_dir(kb_root) / name


def _normalize_target(value: str) -> str:
    """建议目标：库内相对路径，不能是绝对路径 / 越界 / 指回 ``inbox/``."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if raw.startswith(("/", "\\")) or (len(raw) > 1 and raw[1] == ":"):
        raise InvalidProposal(f"suggested_target 必须是库内**相对**路径: {value!r}")
    parts = [part for part in raw.replace("\\", "/").split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise InvalidProposal(f"suggested_target 不能越出知识库: {value!r}")
    normalized = "/".join(parts)
    if not normalized:
        return ""
    if normalized == INBOX_DIRNAME or normalized.startswith(_FORBIDDEN_TARGET_PREFIX):
        raise InvalidProposal("suggested_target 不能指回收件箱（提案不该合并到 inbox/）")
    return normalized


def _normalize_type(value: str) -> str:
    raw = (value or "").strip()
    if raw not in PROPOSAL_TYPES:
        raise InvalidProposal(f"type 只能是 {' / '.join(PROPOSAL_TYPES)}: {value!r}")
    return raw


def _normalize_confidence(value: str | None) -> str:
    raw = (value or DEFAULT_CONFIDENCE).strip().lower()
    if raw not in CONFIDENCE_LEVELS:
        raise InvalidProposal(
            f"confidence 只能是 {' / '.join(CONFIDENCE_LEVELS)}: {value!r}"
        )
    return raw


def _normalize_strings(value: Any, name: str) -> tuple[str, ...]:
    """字符串列表字段（``evidence`` / ``scope``）：接受单串或序列，空项丢弃."""
    if value is None:
        return ()
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise InvalidProposal(f"{name} 必须是字符串或字符串列表: {value!r}")
    out: list[str] = []
    for item in items:
        text = str(item).strip()
        if text:
            out.append(text)
    return tuple(out)


def fingerprint_of(
    type: str, what: str, why: str, evidence: Iterable[str] = ()
) -> str:
    """内容指纹 · Content fingerprint.

    口径：``type`` + 归一化空白后的 ``what`` / ``why`` + **排序后**的 ``evidence``。
    ``scope`` / ``source`` / ``author`` 不进指纹 —— 同一件事从两个群提上来，
    仍然是同一件事（那正是需要合并的情形）。
    """
    payload = json.dumps(
        {
            "type": str(type).strip(),
            "what": " ".join(str(what).split()),
            "why": " ".join(str(why).split()),
            "evidence": sorted(" ".join(str(item).split()) for item in evidence),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:FINGERPRINT_LEN]


def _slugify(what: str, kind: str) -> str:
    """从 ``what`` 抽 ASCII slug；中文标题拿不到词 ⇒ 用类型 + 指纹前缀."""
    words = _SLUG_WORD_RE.findall(str(what).lower())
    slug = "-".join(words)
    slug = re.sub(r"-{2,}", "-", slug).strip("-")[:MAX_SLUG_CHARS].strip("-")
    if not slug:
        # 中文等非 ASCII 标题：文件名仍然可读（类型）+ 唯一（指纹）——
        # 不把中文塞进文件名（跨平台编辑器 / 终端对宽度与排序的处理不一致）
        slug = f"{kind}-{hashlib.sha256(str(what).encode('utf-8')).hexdigest()[:8]}"
    return slug


def _timestamp(now: datetime | None) -> datetime:
    """本地时间（带时区）—— 文件名与人读时间用同一份时钟."""
    return now or datetime.now().astimezone()


# ── 解析 · Parsing ─────────────────────────────────────────────────

def _parse(text: str, path: str, filename: str) -> Proposal:
    """把文件文本解析成 :class:`Proposal`（形状不对 ⇒ :class:`InvalidProposal`）."""
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        raise InvalidProposal(f"{path}: 缺少 --- 前置元数据块")
    try:
        meta = yaml.safe_load(match.group("meta")) or {}
    except yaml.YAMLError as exc:
        raise InvalidProposal(f"{path}: 前置元数据不是合法 YAML: {exc}") from exc
    if not isinstance(meta, dict):
        raise InvalidProposal(f"{path}: 前置元数据必须是映射（key: value）")

    proposal_type = _normalize_type(str(meta.get("type", "")))
    status = str(meta.get("status", STATUS_PROPOSED)).strip()
    if status not in STATUSES:
        raise InvalidProposal(f"{path}: status 非法: {status!r}")

    what = str(meta.get("what", "")).strip()
    why = str(meta.get("why", "")).strip()
    if not what:
        raise InvalidProposal(f"{path}: 缺少 what（这条提案在说什么）")
    if not why:
        raise InvalidProposal(f"{path}: 缺少 why（为什么要记下来）")

    fact = meta.get("fact")
    if fact is not None and not isinstance(fact, dict):
        raise InvalidProposal(f"{path}: fact 必须是映射（section + entry）")

    evidence_items = _normalize_strings(meta.get("evidence"), "evidence")
    stored_fingerprint = str(meta.get("fingerprint", "") or "").strip()
    extra = {
        key: value
        for key, value in meta.items()
        if key
        not in {
            "type", "status", "what", "why", "confidence", "scope", "evidence",
            "suggested_target", "fact", "source", "author", "created_at",
            "fingerprint", "merged_into", "reason",
        }
    }
    return Proposal(
        path=path,
        filename=filename,
        type=proposal_type,
        status=status,
        what=what,
        why=why,
        evidence=evidence_items,
        scope=_normalize_strings(meta.get("scope"), "scope"),
        suggested_target=_normalize_target(str(meta.get("suggested_target", "") or "")),
        confidence=_normalize_confidence(str(meta.get("confidence", "") or DEFAULT_CONFIDENCE)),
        source=str(meta.get("source", "") or "").strip(),
        author=str(meta.get("author", "") or "").strip(),
        created_at=str(meta.get("created_at", "") or "").strip(),
        # 手写的提案可能没有指纹：按内容现算（去重不依赖作者记不记得写这一行）
        fingerprint=stored_fingerprint
        or fingerprint_of(proposal_type, what, why, evidence_items),
        merged_into=str(meta.get("merged_into", "") or "").strip(),
        reason=str(meta.get("reason", "") or "").strip(),
        fact=dict(fact) if isinstance(fact, dict) else None,
        body=match.group("body"),
        extra=extra,
    )


def _render(proposal: Proposal) -> str:
    """把提案渲染回文件文本（状态迁移时重写用；正文原样保留）."""
    fields: dict[str, Any] = {
        "type": proposal.type,
        "status": proposal.status,
        "what": proposal.what,
        "why": proposal.why,
        "confidence": proposal.confidence,
        "scope": list(proposal.scope),
        "evidence": list(proposal.evidence),
        "suggested_target": proposal.suggested_target,
        "fact": proposal.fact,
        "source": proposal.source,
        "author": proposal.author,
        "created_at": proposal.created_at,
        "fingerprint": proposal.fingerprint,
        "merged_into": proposal.merged_into,
        "reason": proposal.reason,
    }
    fields.update(proposal.extra)
    return _render_frontmatter(fields) + proposal.body


# ── 读 · Reading ───────────────────────────────────────────────────

def load_proposal(
    root: str | os.PathLike[str] | None = None,
    *,
    project_id: str | None = None,
    path: str | None = None,
) -> Proposal:
    """读一条提案（``path`` = 文件名或 ``inbox/<name>``）."""
    kb_root = _kb_root(root, project_id)
    name = Path(str(path or "")).name
    if not name:
        raise ProposalNotFound("必须给出提案文件名（path）")
    target = _proposal_path(kb_root, name)
    if not target.is_file():
        raise ProposalNotFound(f"提案不存在: {name}")
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise InboxError(f"读不了提案 {name}: {exc}") from exc
    return _parse(text, f"{INBOX_DIRNAME}/{name}", name)


def scan_inbox(
    root: str | os.PathLike[str] | None = None, *, project_id: str | None = None
) -> InboxScan:
    """扫描整个收件箱（按文件名排序；读不懂的进 ``invalid`` 而不是抛错）."""
    kb_root = _kb_root(root, project_id)
    directory = inbox_dir(kb_root)
    proposals: list[Proposal] = []
    invalid: list[dict[str, str]] = []
    for entry in sorted(directory.iterdir(), key=lambda item: item.name):
        if entry.is_dir() or entry.name.startswith(".") or entry.name == INBOX_README:
            continue
        if not entry.name.endswith(".md"):
            continue
        if FILENAME_RE.match(entry.name) is None:
            invalid.append(
                {"path": f"{INBOX_DIRNAME}/{entry.name}", "reason": "文件名不符合 YYYYMMDD-HHMM-slug.md"}
            )
            continue
        try:
            text = entry.read_text(encoding="utf-8")
            proposals.append(_parse(text, f"{INBOX_DIRNAME}/{entry.name}", entry.name))
        except (OSError, InvalidProposal) as exc:
            invalid.append({"path": f"{INBOX_DIRNAME}/{entry.name}", "reason": str(exc)})
    return InboxScan(proposals=tuple(proposals), invalid=tuple(invalid))


def list_proposals(
    root: str | os.PathLike[str] | None = None,
    *,
    project_id: str | None = None,
    status: str | None = None,
) -> list[Proposal]:
    """列提案（可按状态过滤）；不合法文件**不在**结果里（见 :func:`scan_inbox`）."""
    wanted = (status or "").strip()
    if wanted and wanted not in STATUSES:
        raise InvalidProposal(f"status 非法: {status!r}")
    proposals = scan_inbox(root, project_id=project_id).proposals
    if not wanted:
        return list(proposals)
    return [proposal for proposal in proposals if proposal.status == wanted]


def pending_count(
    root: str | os.PathLike[str] | None = None, *, project_id: str | None = None
) -> int:
    """待整理条数（``status: proposed``）—— 批量整理的触发依据."""
    return len(list_proposals(root, project_id=project_id, status=STATUS_PROPOSED))


# ── 写 · Writing ───────────────────────────────────────────────────

def _find_duplicate(kb_root: Path, fingerprint: str) -> Proposal | None:
    """按指纹找已有提案（任何状态：已合并的那条同样算「这事记过了」）."""
    for proposal in scan_inbox(kb_root).proposals:
        if proposal.fingerprint and proposal.fingerprint == fingerprint:
            return proposal
    return None


def _unique_name(directory: Path, stamp: datetime, slug: str) -> str:
    """``YYYYMMDD-HHMM-slug.md``；同名已存在 ⇒ 追加 ``-2`` / ``-3`` …"""
    base = f"{stamp.strftime('%Y%m%d')}-{stamp.strftime('%H%M')}-{slug}"
    candidate = f"{base}.md"
    index = 2
    while (directory / candidate).exists():
        candidate = f"{base}-{index}.md"
        index += 1
    return candidate


def submit(
    *,
    type: str,
    what: str,
    why: str,
    root: str | os.PathLike[str] | None = None,
    project_id: str | None = None,
    evidence: str | Iterable[str] | None = None,
    scope: str | Iterable[str] | None = None,
    suggested_target: str = "",
    confidence: str | None = DEFAULT_CONFIDENCE,
    source: str = "",
    author: str = "",
    slug: str = "",
    fact: dict[str, Any] | None = None,
    now: datetime | None = None,
    dedupe: bool = True,
) -> SubmitResult:
    """提交一条候选知识（**只写** ``inbox/``）.

    Args:
        type: ``decision`` / ``pitfall`` / ``issue-note`` / ``fact``。
        what: 一句话说清这条知识是什么（进文件名与标题）。
        why: 为什么要记下来（缺了它，后人无法判断还成不成立）。
        root / project_id: 二选一，定位知识库。
        evidence: 证据（话题 id / 消息 id / 文件路径 / 命令输出摘要）。
        scope: 影响范围（模块 / 服务 / 人群）。
        suggested_target: 建议合并到哪（相对库内路径，可空）。
        confidence: ``high`` / ``medium`` / ``low``（缺省 ``medium``）。
        source: 来源（话题 / 消息 / 发言人）；与证据互为补充。
        author: 提交者（profile 名）。
        slug: 显式指定文件名 slug（缺省从 ``what`` 推导）。
        fact: ``fact`` 类型的结构化载荷 ``{"section": ..., "entry": {...}}``。
        now: 注入时钟（测试用）。
        dedupe: ``True``（缺省）⇒ 指纹命中已有提案时不写新文件；
            ``False`` ⇒ 仍然写（同一件事从不同来路再说一次，由整理者合并）。

    Returns:
        :class:`SubmitResult`（``created`` 区分「新写了一条」与「命中已有」）。

    Raises:
        InvalidProposal: 字段不合法 / 建议目标越界 / 文件名非法。
        InboxError: 库或 ``inbox/`` 不存在 / 写文件失败。
    """
    proposal_type = _normalize_type(type)
    what_text = (what or "").strip()
    why_text = (why or "").strip()
    if not what_text:
        raise InvalidProposal("what 不能为空（这条提案在说什么）")
    if not why_text:
        raise InvalidProposal("why 不能为空（为什么要记下来）")
    confidence_value = _normalize_confidence(confidence)
    evidence_items = _normalize_strings(evidence, "evidence")
    scope_items = _normalize_strings(scope, "scope")
    target = _normalize_target(suggested_target)
    if fact is not None and not isinstance(fact, dict):
        raise InvalidProposal("fact 必须是映射（section + entry）")

    kb_root = _kb_root(root, project_id)
    directory = inbox_dir(kb_root)
    fingerprint = fingerprint_of(proposal_type, what_text, why_text, evidence_items)
    if dedupe:
        existing = _find_duplicate(kb_root, fingerprint)
        if existing is not None:
            return SubmitResult(
                proposal=existing,
                created=False,
                duplicate_of=existing.path,
            )

    stamp = _timestamp(now)
    raw_slug = (slug or "").strip()
    normal_slug = re.sub(r"[^a-z0-9]+", "-", raw_slug.lower()).strip("-")
    name = _unique_name(directory, stamp, normal_slug or _slugify(what_text, proposal_type))
    body = _render_body(what_text, why_text, evidence_items, scope_items)
    payload: dict[str, Any] = {
        "type": proposal_type,
        "status": STATUS_PROPOSED,
        "what": what_text,
        "why": why_text,
        "confidence": confidence_value,
        "scope": list(scope_items),
        "evidence": list(evidence_items),
        "suggested_target": target,
        "fact": fact,
        "source": (source or "").strip(),
        "author": (author or "").strip(),
        "created_at": stamp.isoformat(timespec="seconds"),
        "fingerprint": fingerprint,
    }
    text = _render_frontmatter(payload) + body
    path = directory / name
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(str(path), flags, 0o644)
    except FileExistsError as exc:  # 并发：别人先写下了同一个名字
        raise InboxError(f"提案文件名已被占用，请重试（{name}）") from exc
    except OSError as exc:
        raise InboxError(f"写不了提案 {name}: {exc}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return SubmitResult(proposal=_parse(text, f"{INBOX_DIRNAME}/{name}", name), created=True)


def set_status(
    status: str,
    *,
    root: str | os.PathLike[str] | None = None,
    project_id: str | None = None,
    path: str | None = None,
    reason: str = "",
    merged_into: str = "",
) -> Proposal:
    """迁移提案状态（严格按 ``proposed → accepted → merged / rejected``）.

    Args:
        status: 目标状态。
        path: 提案文件名（或 ``inbox/<name>``）。
        reason: 拒绝原因（``rejected`` 时写进前置元数据 —— 退回要说明为什么）。
        merged_into: 合并目标（相对库内路径）。

    Raises:
        InvalidTransition: 跳过 ``accepted`` 或从终态再迁。
        ProposalNotFound / InboxError: 文件不存在 / 写不回去。
    """
    wanted = (status or "").strip()
    if wanted not in STATUSES:
        raise InvalidProposal(f"status 非法: {status!r}")
    if wanted == STATUS_MERGED and not (merged_into or "").strip():
        raise InvalidProposal("标记 merged 必须给出 merged_into（合并到哪了）")

    kb_root = _kb_root(root, project_id)
    proposal = load_proposal(kb_root, path=path)
    if wanted not in _TRANSITIONS[proposal.status]:
        raise InvalidTransition(
            f"{proposal.path}: 不能从 {proposal.status} 迁到 {wanted}"
            f"（允许: {' / '.join(sorted(_TRANSITIONS[proposal.status])) or '无（终态）'}）"
        )
    updated = Proposal(
        **{
            **proposal.__dict__,
            "status": wanted,
            "reason": (reason or "").strip() if wanted == STATUS_REJECTED else proposal.reason,
            "merged_into": (merged_into or "").strip() if wanted == STATUS_MERGED else proposal.merged_into,
        }
    )
    target = _proposal_path(kb_root, proposal.filename)
    _write_text(target, _render(updated))
    return _parse(_render(updated), proposal.path, proposal.filename)


# ── 文件原语 · File primitives ─────────────────────────────────────

def _write_text(path: Path, text: str) -> None:
    """原子写（同目录临时文件 + ``os.replace``）—— 半截文件比没写更糟."""
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise InboxError(f"写不了 {path.name}: {exc}") from exc
