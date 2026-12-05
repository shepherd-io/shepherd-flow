"""项目知识库整理者 · Project KB curator — 把收件箱的候选知识整理进正式区.

设计依据 · Design: ``docs/design/project-kb-inbox-curator.md``
上游 · Upstream: ``knowledge/inbox.py``（候选提交与状态机）、
``knowledge/scaffold.py``（正式区布局）、``knowledge/search.py``（``PROJECT.md``
硬上限与库定位）、``flow/project_store.py``（``curator`` 角色）

整理者的六件事（顺序固定 · the six jobs, in order）:

  1. **去重** —— 内容指纹相同的多条提案归一：第一条合并，其余标
     ``merged`` 并指向同一个目标（``merged_into``）；
  2. **分类** —— 按 ``type`` 落到 ``decisions/`` / ``pitfalls/`` / ``issues/``，
     ``fact`` 落到 ``facts.yaml``；采纳 ``suggested_target`` 但只在三个正式目录内生效；
  3. **提炼** —— 提案正文原样成为笔记正文（**不重写别人的话**），前置元数据补齐
     来源 / 置信 / 指纹 / 提案路径；
  4. **挂链** —— 在 ``PROJECT.md`` 的「最近沉淀」小节追加
     ``- [标题](路径) — 一句话结论``（入口仍是 MOC，不复制全文）；
  5. **裁决** —— 低置信（``low``）直接退回（``rejected`` + 原因），不进正式区；
  6. **巡检** —— :func:`run_lint`（每日）与 :func:`run_deep`（每周）报告坏提案、
     悬空链接、孤儿笔记、``facts.yaml`` 解析失败。

四条不变量（落在代码里 · Invariants）:

  * **单项目互斥**：``.curator.lock``（``O_CREAT|O_EXCL`` + 令牌）—— 同一知识库
    同时只有一个整理者；持有者进程崩了留下**过期锁**（超过 ``LOCK_STALE_SECONDS``）
    可被后来者接管，接管要在报告里留痕；
  * **永不覆盖正式区**：新笔记一律 ``O_EXCL``；``PROJECT.md`` 只做**追加**
    （写前留原文，失败**逐字回滚**）；
  * **入口不超上限**：追加索引后 ``PROJECT.md`` 若超过 2000 token 硬上限 ⇒
    **拒绝追加并回滚**（超限入口会让检索侧整份拒绝加载）；
  * **无整理者 ⇒ 只进不出**：:func:`run` 在项目没有 curator 时**什么都不做**，
    只回告警；**绝不**兜底到主智能体（``curator`` 是独立角色，不猜默认值）。

边界（**不做** · Out of scope）:

  * 不判断知识「正确与否」—— 只判断**能不能合并**（格式 / 置信 / 重复）；
  * 不改写提案正文（引用失真比格式差更糟）；
  * 不推 git remote、不建目录（建库是 ``scaffold`` 的事）。
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from ..config_loader import load_config_value
from ..flow import project_store
from ..locales import LocaleManager
from . import inbox as _inbox
from .inbox import (
    STATUS_ACCEPTED,
    STATUS_MERGED,
    STATUS_PROPOSED,
    STATUS_REJECTED,
    InboxError,
    InvalidTransition,
    Proposal,
    fingerprint_of,
)
from .search import (
    FACT_LIST_SECTIONS,
    PROJECT_MD_MAX_TOKENS,
    PROJECT_MD_NAME,
    KnowledgeError,
    estimate_tokens,
    resolve_kb_root,
)

# ── 常量 · Constants ────────────────────────────────────────────────

#: 单项目互斥锁（脚手架已把它写进知识库 ``.gitignore``）· Per-project mutex.
LOCK_NAME = ".curator.lock"
#: 锁的过期时间（秒）：超过它视为上一个持有者已崩 · Stale-lock threshold.
LOCK_STALE_SECONDS = 600

#: 批量触发阈值：收件箱里 ``proposed`` 满这么多条就该整理 · Batch threshold.
BATCH_THRESHOLD = 5
#: 批量触发间隔（分钟）：没满阈值也定时收一次 · Batch interval.
BATCH_INTERVAL_MINUTES = 10
#: 巡检周期（小时）· Lint cadence.
LINT_INTERVAL_HOURS = 24
#: 深度检查周期（天）· Deep cadence.
DEEP_INTERVAL_DAYS = 7
#: 提案停留超过这么多天仍在 ``proposed`` ⇒ 巡检报陈旧 · Stale proposal age.
STALE_PROPOSAL_DAYS = 14

#: 整理者配置键（框架默认 ``null``：无整理者时知识只进不出）。
CURATOR_AGENT_CONFIG = "curator.agent"

#: 提案类型 → 正式区目录 · Type → target directory.
TARGET_DIRS: dict[str, str] = {
    "decision": "decisions",
    "pitfall": "pitfalls",
    "issue-note": "issues",
}
#: 正式区目录（笔记只允许落在这里）· The three formal note dirs.
NOTE_DIRS: tuple[str, ...] = ("decisions", "pitfalls", "issues")
#: ``fact`` 类型合并进机器事实表 · Where ``fact`` proposals merge.
FACTS_NAME = "facts.yaml"

#: ``PROJECT.md`` 里整理者维护的小节 · Section the curator appends to.
INDEX_SECTION = "## 最近沉淀"
#: 小节之后要跳过的锚点（插在它前面）· Fallback anchor when the section is absent.
INDEX_ANCHOR = "## 索引"

#: 索引一行里标题 / 结论的截断长度（入口是 MOC，不搬全文）.
_TITLE_CHARS = 60
_SUMMARY_CHARS = 80

#: 触发名 · Trigger names.
TRIGGER_BATCH = "batch"
TRIGGER_ISSUE_CLOSED = "issue-closed"
TRIGGER_LINT = "lint"
TRIGGER_DEEP = "deep"
TRIGGERS: tuple[str, ...] = (TRIGGER_BATCH, TRIGGER_ISSUE_CLOSED, TRIGGER_LINT, TRIGGER_DEEP)

_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\((?P<target>[^)\s]+)\)")
_HEADING_RE = re.compile(r"^##\s+")
_TOP_LEVEL_RE = re.compile(r"^\S")
#: 围栏代码块 / 行内代码：里面的方括号是**示例语法**，不是链接（脚手架模板就有这种例）。
_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")


class CuratorError(RuntimeError):
    """整理失败（正式区写不进去 / ``facts.yaml`` 解析失败 / 笔记冲突 …）."""


class CuratorLocked(CuratorError):
    """同一知识库已有整理者在跑（冲突不是错误排队，是「这轮别重复劳动」）."""


class IndexAppendError(CuratorError):
    """``PROJECT.md`` 追加失败；``rolled_back`` 表示原文已逐字复原."""

    def __init__(self, message: str, *, rolled_back: bool = True) -> None:
        super().__init__(message)
        self.rolled_back = rolled_back


# ── 结果对象 · Result objects ───────────────────────────────────────

@dataclass(frozen=True)
class CuratorReport:
    """一轮批量整理的结果 · Outcome of one batch run."""

    root: str
    trigger: str
    started_at: str
    elapsed_seconds: float
    processed: int = 0
    merged: int = 0
    deduped: int = 0
    rejected: int = 0
    failed: int = 0
    skipped_reason: str = ""
    lock_reclaimed: bool = False
    project_md_rolled_back: bool = False
    dry_run: bool = False
    warnings: tuple[str, ...] = ()
    entries: tuple[dict[str, Any], ...] = ()

    @property
    def ok(self) -> bool:
        return self.failed == 0 and not self.skipped_reason

    def as_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "trigger": self.trigger,
            "started_at": self.started_at,
            "elapsed_seconds": self.elapsed_seconds,
            "processed": self.processed,
            "merged": self.merged,
            "deduped": self.deduped,
            "rejected": self.rejected,
            "failed": self.failed,
            "skipped_reason": self.skipped_reason,
            "lock_reclaimed": self.lock_reclaimed,
            "project_md_rolled_back": self.project_md_rolled_back,
            "dry_run": self.dry_run,
            "warnings": list(self.warnings),
            "entries": list(self.entries),
        }


@dataclass(frozen=True)
class LintIssue:
    """巡检发现的一条问题 · One lint finding."""

    kind: str
    path: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "path": self.path, "detail": self.detail}


@dataclass(frozen=True)
class LintReport:
    """每日巡检结果 · Daily lint outcome."""

    root: str
    checked: int
    issues: tuple[LintIssue, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.issues


@dataclass(frozen=True)
class DeepReport:
    """每周深度检查结果 · Weekly deep-check outcome."""

    root: str
    notes_checked: int
    orphans: tuple[str, ...] = ()
    issues: tuple[LintIssue, ...] = ()
    lint: LintReport | None = None


# ── 整理者解析 · Curator resolution ────────────────────────────────

def resolve_curator_agent(
    project_id: str | None = None, *, base_dir: str | None = None
) -> str | None:
    """这个项目的知识库整理者是谁（``None`` = 没有）.

    解析顺序（只回答「谁来整理」，不执行任何动作）:

      1. 项目角色 ``project_agent_roles`` 的 ``curator``（数据层指派，优先级最高）；
      2. 配置 ``curator.agent``（实例 / Profile 层；框架默认 ``null``）。

    🔴 **不兜底**：两处都没有 ⇒ ``None``。``curator`` 是独立角色，拿「回答者」或
    主智能体顶上，等于让一个没被指派的人改写正式知识区。``null`` 的后果是
    「只进不出」（``inbox`` 积压可见），那正是设计要的可见失败。
    """
    pid = (project_id or "").strip()
    if pid:
        holder = project_store.resolve_role(pid, project_store.ROLE_CURATOR)
        if holder:
            return holder
    try:
        raw = load_config_value(CURATOR_AGENT_CONFIG, base_dir=base_dir)
    except ValueError:
        # 两种情形同一个出口：值就是 null（框架默认 = 没有整理者），
        # 或键被删/拼错。两者都**不能**编一个默认名字顶上；键的声明由
        # ``tests/test_kb_curator.py`` 钉住（DEFAULT_CONFIG["curator"]["agent"] is None），
        # 所以「被删掉」会先让测试红，而不是在这里静默降级。
        return None
    name = str(raw or "").strip()
    return name or None


def no_curator_notice(
    project_id: str,
    *,
    root: str | os.PathLike[str] | None = None,
    base_dir: str | None = None,
    locale: str | None = None,
) -> str | None:
    """没有整理者时的每日告警文案（无需告警 ⇒ ``None``）.

    口径：**有积压才提醒**；没有整理者也没有积压时不打扰人。频率（每日一次）
    由调用方（定时任务）控制 —— 本函数只回答「该不该说、说什么」。
    """
    if resolve_curator_agent(project_id, base_dir=base_dir):
        return None
    try:
        pending = _inbox.pending_count(root, project_id=project_id)
    except InboxError:
        return None
    if pending == 0:
        return None
    return LocaleManager(locale).t("knowledge.no_curator_notice", pending=pending)


# ── 触发 · Triggers ────────────────────────────────────────────────

def due_triggers(
    *,
    root: str | os.PathLike[str] | None = None,
    project_id: str | None = None,
    now: datetime | None = None,
    last_batch_at: datetime | None = None,
    last_lint_at: datetime | None = None,
    last_deep_at: datetime | None = None,
    issue_closed: bool = False,
) -> list[str]:
    """该跑哪些整理动作（按固定顺序；空列表 = 都不用跑）.

    触发规则（与设计一致）:

      * ``batch`` —— 收件箱 ``proposed`` ≥ :data:`BATCH_THRESHOLD`，
        **或**距上次批量已过 :data:`BATCH_INTERVAL_MINUTES` 分钟且仍有积压；
      * ``lint`` —— 距上次巡检 ≥ :data:`LINT_INTERVAL_HOURS` 小时；
      * ``deep`` —— 距上次深度检查 ≥ :data:`DEEP_INTERVAL_DAYS` 天；
      * ``issue-closed`` —— 调用方报告「有 issue 关闭」（事件触发，不做时间判断）。
    """
    stamp = now or datetime.now().astimezone()
    pending = _inbox.pending_count(root, project_id=project_id)
    due: list[str] = []

    interval = timedelta(minutes=BATCH_INTERVAL_MINUTES)
    if pending >= BATCH_THRESHOLD or (
        pending > 0 and (last_batch_at is None or stamp - last_batch_at >= interval)
    ):
        due.append(TRIGGER_BATCH)
    if last_lint_at is None or stamp - last_lint_at >= timedelta(hours=LINT_INTERVAL_HOURS):
        due.append(TRIGGER_LINT)
    if last_deep_at is None or stamp - last_deep_at >= timedelta(days=DEEP_INTERVAL_DAYS):
        due.append(TRIGGER_DEEP)
    if issue_closed:
        due.append(TRIGGER_ISSUE_CLOSED)
    return due


# ── 互斥锁 · Mutual exclusion ──────────────────────────────────────

@dataclass(frozen=True)
class _LockHandle:
    path: Path
    token: str
    reclaimed: bool


def _read_lock(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _lock_is_stale(path: Path, stamp: datetime) -> bool:
    """锁过期判据：文件 mtime 超过 :data:`LOCK_STALE_SECONDS`（崩了的持有者让路）."""
    try:
        age = stamp.timestamp() - path.stat().st_mtime
    except OSError:
        return True
    return age > LOCK_STALE_SECONDS


def _acquire_lock(kb_root: Path, stamp: datetime) -> _LockHandle:
    """取锁：独占创建；已存在且过期 ⇒ 接管（留痕）；否则 :class:`CuratorLocked`."""
    path = kb_root / LOCK_NAME
    token = uuid.uuid4().hex
    payload = json.dumps(
        {
            "token": token,
            "pid": os.getpid(),
            "started_at": stamp.isoformat(timespec="seconds"),
        },
        ensure_ascii=False,
    )
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        if not _lock_is_stale(path, stamp):
            holder = _read_lock(path) or {}
            raise CuratorLocked(
                f"整理者已在跑（锁 {path.name}，pid={holder.get('pid', '?')}，"
                f"开始于 {holder.get('started_at', '?')}）"
            )
        # 过期锁：原子替换成本轮的锁
        tmp = path.with_name(f".{path.name}.{token}.tmp")
        tmp.write_text(payload, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
        return _LockHandle(path=path, token=token, reclaimed=True)
    except OSError as exc:
        raise CuratorError(f"取锁失败 {path}: {exc}") from exc
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)
    return _LockHandle(path=path, token=token, reclaimed=False)


def _release_lock(handle: _LockHandle) -> None:
    """放锁：**只删自己的**（令牌不符说明锁已被接管，别删别人的）."""
    current = _read_lock(handle.path)
    if current is not None and current.get("token") not in (None, handle.token):
        return
    try:
        handle.path.unlink()
    except OSError:
        pass


@contextmanager
def locked(
    root: str | os.PathLike[str] | None = None,
    *,
    project_id: str | None = None,
    now: datetime | None = None,
) -> Iterator[bool]:
    """持有单项目锁执行一段整理（``yield`` 的值 = 是否接管了过期锁）."""
    kb_root = _resolve_root(root, project_id)
    handle = _acquire_lock(kb_root, now or datetime.now().astimezone())
    try:
        yield handle.reclaimed
    finally:
        _release_lock(handle)


# ── 路径小工具 · Path helpers ──────────────────────────────────────

def _resolve_root(
    root: str | os.PathLike[str] | None, project_id: str | None
) -> Path:
    try:
        return resolve_kb_root(root=root, project_id=project_id)
    except KnowledgeError as exc:
        raise CuratorError(str(exc)) from exc


def _write_new(path: Path, text: str) -> None:
    """``O_EXCL`` 新建（正式区永不覆盖）."""
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError as exc:
        raise CuratorError(f"目标已存在，拒绝覆盖: {path}") from exc
    except OSError as exc:
        raise CuratorError(f"写不了 {path}: {exc}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise


def _replace(path: Path, text: str) -> None:
    """原子替换（同目录临时文件 + ``os.replace``）."""
    tmp = path.with_name(f".{path.name}.curator.tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise CuratorError(f"写不了 {path.name}: {exc}") from exc


def _slug(value: str, fallback: str) -> str:
    words = re.findall(r"[a-z0-9]+", (value or "").lower())
    slug = "-".join(words)[:48].strip("-")
    if slug:
        return slug
    return f"{fallback}-{uuid.uuid4().hex[:8]}"


def _first_sentence(value: str, limit: int) -> str:
    text = " ".join((value or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


# ── 合并：笔记 · Merge: notes ──────────────────────────────────────

def _note_target(kb_root: Path, proposal: Proposal, stamp: datetime) -> str:
    """决定笔记落点（相对知识库根）；只允许三个正式目录."""
    default_dir = TARGET_DIRS.get(proposal.type)
    if default_dir is None:
        raise CuratorError(f"{proposal.type} 不是笔记类型（fact 走 facts.yaml）")

    suggested = proposal.suggested_target
    directory = default_dir
    if suggested:
        parent = suggested.rsplit("/", 1)[0] if "/" in suggested else ""
        if parent in NOTE_DIRS:
            directory = parent
    name = f"{stamp.strftime('%Y%m%d')}-{_slug(proposal.what, proposal.type)}.md"
    if suggested and directory == (suggested.rsplit("/", 1)[0] if "/" in suggested else ""):
        leaf = suggested.rsplit("/", 1)[-1]
        if leaf.endswith(".md") and "/" not in leaf:
            name = leaf

    candidate = f"{directory}/{name}"
    index = 2
    while (kb_root / candidate).exists():
        stem = name[:-3]
        candidate = f"{directory}/{stem}-{index}.md"
        index += 1
    return candidate


def _render_note(proposal: Proposal, target: str, stamp: datetime) -> str:
    """正式笔记 = 提案正文 + 归并后的前置元数据（**不改写正文**）."""
    fields: list[str] = [
        "---",
        f"type: {proposal.type}",
        f"status: {STATUS_MERGED}",
        f"date: {stamp.strftime('%Y-%m-%d')}",
        f"source: {json.dumps(proposal.source, ensure_ascii=False)}",
        f"confidence: {proposal.confidence}",
        f"fingerprint: {json.dumps(proposal.fingerprint, ensure_ascii=False)}",
        f"proposal: {json.dumps(proposal.path, ensure_ascii=False)}",
        f"merged_at: {json.dumps(stamp.isoformat(timespec='seconds'), ensure_ascii=False)}",
    ]
    if proposal.scope:
        fields.append("scope:")
        fields.extend(f"  - {json.dumps(item, ensure_ascii=False)}" for item in proposal.scope)
    fields.append("---")
    return "\n".join(fields) + "\n" + proposal.body


def _merge_note(
    kb_root: Path, proposal: Proposal, *, stamp: datetime, dry_run: bool
) -> str:
    """写笔记 + 挂链；失败时删掉本轮写的笔记并回滚 ``PROJECT.md``."""
    target = _note_target(kb_root, proposal, stamp)
    if dry_run:
        return target
    _write_new(kb_root / target, _render_note(proposal, target, stamp))
    try:
        _append_index_entry(kb_root, proposal, target, stamp=stamp)
    except BaseException:
        try:
            (kb_root / target).unlink()
        except OSError:
            pass
        raise
    return target


# ── 合并：机器事实 · Merge: facts.yaml ────────────────────────────

def _append_fact_entry(text: str, section: str, entry: dict[str, Any]) -> str:
    """在 ``facts.yaml`` 的分区末尾追加一条事实（**保留注释与其它分区**）."""
    rendered = "  - " + json.dumps(entry, ensure_ascii=False, sort_keys=True)
    lines = text.splitlines()
    heading = next(
        (index for index, line in enumerate(lines) if re.match(rf"^{section}\s*:", line)),
        None,
    )
    if heading is None:
        raise CuratorError(f"{FACTS_NAME} 缺少分区 {section!r}（先补脚手架，再合并事实）")

    key, _, rest = lines[heading].partition(":")
    if rest.strip() in ("", "[]"):
        lines[heading] = f"{key}:"
        lines.insert(heading + 1, rendered)
    else:
        last = heading
        cursor = heading + 1
        while cursor < len(lines) and not _TOP_LEVEL_RE.match(lines[cursor]) and not lines[
            cursor
        ].startswith("#"):
            if lines[cursor].strip():
                last = cursor
            cursor += 1
        lines.insert(last + 1, rendered)
    return "\n".join(lines).rstrip("\n") + "\n"


def _merge_fact(kb_root: Path, proposal: Proposal, *, dry_run: bool) -> str:
    """把 ``fact`` 提案合并进 ``facts.yaml``（写后**重新解析验证**，失败回滚）."""
    payload = proposal.fact or {}
    section = str(payload.get("section", "")).strip()
    entry = payload.get("entry")
    if section not in FACT_LIST_SECTIONS:
        raise CuratorError(
            f"fact 提案缺少合法 section（{' / '.join(FACT_LIST_SECTIONS)}）: {section!r}"
        )
    if not isinstance(entry, dict) or not entry:
        raise CuratorError("fact 提案缺少 entry（一条事实的字段映射）")

    path = kb_root / FACTS_NAME
    if dry_run:
        return FACTS_NAME
    try:
        original = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CuratorError(f"读不了 {FACTS_NAME}: {exc}") from exc

    updated = _append_fact_entry(original, section, entry)
    try:
        parsed = yaml.safe_load(updated)
    except yaml.YAMLError as exc:
        raise CuratorError(f"合并后 {FACTS_NAME} 不是合法 YAML（已中止）: {exc}") from exc
    entries = parsed.get(section) if isinstance(parsed, dict) else None
    if not isinstance(entries, list) or entry not in entries:
        raise CuratorError(f"合并后 {FACTS_NAME} 的 {section} 分区没出现新事实（已中止）")

    _replace(path, updated)
    return FACTS_NAME


# ── 挂链：PROJECT.md · Index linking ───────────────────────────────

def _insert_index_entry(text: str, entry_line: str) -> str:
    """在「最近沉淀」小节末尾追加一行（小节不存在 ⇒ 建在「## 索引」之前）."""
    lines = text.splitlines()
    heading = next(
        (index for index, line in enumerate(lines) if line.strip() == INDEX_SECTION), None
    )
    if heading is None:
        anchor = next(
            (index for index, line in enumerate(lines) if line.strip() == INDEX_ANCHOR), None
        )
        block = ["", INDEX_SECTION, "", entry_line]
        if anchor is None:
            return "\n".join([*lines, *block]).rstrip("\n") + "\n"
        return "\n".join([*lines[:anchor], *block, "", *lines[anchor:]]).rstrip("\n") + "\n"

    last_content = heading
    cursor = heading + 1
    while cursor < len(lines) and not _HEADING_RE.match(lines[cursor]):
        if lines[cursor].strip():
            last_content = cursor
        cursor += 1
    if last_content == heading:  # 空小节：紧跟在标题后（留一个空行）
        insert_at = heading + 1
        block = ["", entry_line]
    else:
        insert_at = last_content + 1
        block = [entry_line]
    return "\n".join([*lines[:insert_at], *block, *lines[insert_at:]]).rstrip("\n") + "\n"


def _append_index_entry(
    kb_root: Path, proposal: Proposal, target: str, *, stamp: datetime
) -> None:
    """追加索引行；任何一步失败都让 ``PROJECT.md`` 保持**逐字原样**.

    🔴 入口有硬上限（2000 token）：追加后超限 ⇒ 拒绝追加（不能为了挂一条链接
    把整份入口变成检索侧拒绝加载的文件）。
    """
    path = kb_root / PROJECT_MD_NAME
    try:
        original = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise IndexAppendError(f"读不了 {PROJECT_MD_NAME}: {exc}", rolled_back=False) from exc

    entry_line = (
        f"- [{_first_sentence(proposal.what, _TITLE_CHARS)}]({target}) — "
        f"{_first_sentence(proposal.why, _SUMMARY_CHARS)}"
    )
    updated = _insert_index_entry(original, entry_line)
    tokens = estimate_tokens(updated)
    if tokens > PROJECT_MD_MAX_TOKENS:
        raise IndexAppendError(
            f"追加索引后 {PROJECT_MD_NAME} 约 {tokens} token > 硬上限 "
            f"{PROJECT_MD_MAX_TOKENS}：请先把入口里的长内容移进 decisions/ / pitfalls/ / issues/",
            rolled_back=True,
        )
    try:
        _replace(path, updated)
    except BaseException as exc:
        _restore(path, original)
        raise IndexAppendError(f"写不了 {PROJECT_MD_NAME}: {exc}", rolled_back=True) from exc

    # 写完回读校验：内容没落对 ⇒ 复原（半截入口比不挂链更糟）
    try:
        written = path.read_text(encoding="utf-8")
    except OSError as exc:
        _restore(path, original)
        raise IndexAppendError(f"回读不了 {PROJECT_MD_NAME}: {exc}", rolled_back=True) from exc
    if written != updated:
        _restore(path, original)
        raise IndexAppendError(f"{PROJECT_MD_NAME} 写入后内容不符（已回滚）", rolled_back=True)


def _restore(path: Path, original: str) -> None:
    """把文件恢复成原文（失败也吞掉：调用方已经在报错路径上）."""
    try:
        _replace(path, original)
    except CuratorError:
        pass


# ── 批量整理 · Batch run ───────────────────────────────────────────

def _group_by_fingerprint(kb_root: Path, candidates: list[Proposal]) -> list[list[Proposal]]:
    """按指纹分组（组内按创建时间排序；组的顺序按首条提案名，稳定可复现）.

    组内第一条是**代表**（最早提交的那条）：同分钟提交的两条提案 ``created_at``
    相同，再按文件 mtime 的纳秒精度破平 —— 谁先写进收件箱谁当代表，
    这样文件名后缀（``-2``）不会因为字典序（``-`` < ``.``）抢走代表位。
    """
    def order(proposal: Proposal) -> tuple[str, int, str]:
        try:
            mtime = (kb_root / proposal.path).stat().st_mtime_ns
        except OSError:
            mtime = 0
        return (proposal.created_at, mtime, proposal.filename)

    groups: dict[str, list[Proposal]] = {}
    for proposal in sorted(candidates, key=order):
        key = proposal.fingerprint or fingerprint_of(
            proposal.type, proposal.what, proposal.why, proposal.evidence
        )
        groups.setdefault(key, []).append(proposal)
    return [groups[key] for key in sorted(groups, key=lambda k: groups[k][0].filename)]


def _run_batch(
    kb_root: Path,
    *,
    trigger: str,
    now: datetime,
    dry_run: bool,
) -> CuratorReport:
    """批量：去重 → 分类 → 提炼 → 挂链 → 裁决（已在锁内调用）."""
    started = time.monotonic()
    scan = _inbox.scan_inbox(kb_root)
    candidates = [
        proposal for proposal in scan.proposals if proposal.status in (STATUS_PROPOSED, STATUS_ACCEPTED)
    ]
    warnings: list[str] = []
    entries: list[dict[str, Any]] = []
    merged = deduped = rejected = failed = 0
    rolled_back = False

    for group in _group_by_fingerprint(kb_root, candidates):
        canonical, duplicates = group[0], group[1:]
        outcome: dict[str, Any] = {
            "proposal": canonical.path,
            "fingerprint": canonical.fingerprint,
            "duplicates": [item.path for item in duplicates],
        }

        if canonical.confidence == "low":
            reason = "低置信（confidence: low）：证据不足，退回补充后再提交"
            for proposal in group:
                if not dry_run:
                    _reject(kb_root, proposal, reason)
                rejected += 1
            outcome.update({"action": "rejected", "reason": reason})
            entries.append(outcome)
            continue

        target = ""
        try:
            if canonical.status == STATUS_PROPOSED and not dry_run:
                _inbox.set_status(STATUS_ACCEPTED, root=kb_root, path=canonical.filename)
            target = (
                _merge_fact(kb_root, canonical, dry_run=dry_run)
                if canonical.type == "fact"
                else _merge_note(kb_root, canonical, stamp=now, dry_run=dry_run)
            )
            if not dry_run:
                _inbox.set_status(
                    STATUS_MERGED,
                    root=kb_root,
                    path=canonical.filename,
                    merged_into=target,
                )
            merged += 1
            outcome.update({"action": "merged", "target": target})
        except IndexAppendError as exc:
            rolled_back = rolled_back or exc.rolled_back
            failed += 1
            warnings.append(str(exc))
            outcome.update({"action": "failed", "error": str(exc)})
            entries.append(outcome)
            continue  # 主提案失败 ⇒ 同一指纹的重复件也留着，下轮再试
        except (CuratorError, InboxError, InvalidTransition) as exc:
            failed += 1
            warnings.append(f"{canonical.path}: {exc}")
            outcome.update({"action": "failed", "error": str(exc)})
            entries.append(outcome)
            continue

        for duplicate in duplicates:
            try:
                if not dry_run:
                    if duplicate.status == STATUS_PROPOSED:
                        _inbox.set_status(STATUS_ACCEPTED, root=kb_root, path=duplicate.filename)
                    _inbox.set_status(
                        STATUS_MERGED,
                        root=kb_root,
                        path=duplicate.filename,
                        merged_into=target,
                        reason="与已有提案内容相同（指纹去重）",
                    )
                deduped += 1
            except (CuratorError, InboxError, InvalidTransition) as exc:
                failed += 1
                warnings.append(f"{duplicate.path}: 去重失败 {exc}")
        outcome["deduped"] = len(duplicates)
        entries.append(outcome)

    return CuratorReport(
        root=str(kb_root),
        trigger=trigger,
        started_at=now.isoformat(timespec="seconds"),
        elapsed_seconds=round(time.monotonic() - started, 3),
        processed=len(candidates),
        merged=merged,
        deduped=deduped,
        rejected=rejected,
        failed=failed,
        lock_reclaimed=False,
        project_md_rolled_back=rolled_back,
        dry_run=dry_run,
        warnings=tuple(warnings),
        entries=tuple(entries),
    )


def _reject(kb_root: Path, proposal: Proposal, reason: str) -> None:
    """退回提案（从 ``proposed`` / ``accepted`` 都允许到 ``rejected``）."""
    if proposal.status == STATUS_PROPOSED:
        _inbox.set_status(STATUS_ACCEPTED, root=kb_root, path=proposal.filename)
    _inbox.set_status(STATUS_REJECTED, root=kb_root, path=proposal.filename, reason=reason)


def run(
    *,
    root: str | os.PathLike[str] | None = None,
    project_id: str | None = None,
    trigger: str = TRIGGER_BATCH,
    now: datetime | None = None,
    dry_run: bool = False,
    base_dir: str | None = None,
    require_curator: bool = True,
) -> CuratorReport:
    """跑一轮整理（批量触发）.

    Args:
        root / project_id: 定位知识库（``root`` 优先）。
        trigger: ``batch`` 或 ``issue-closed``（两者都做同一件事：整理一轮）。
        now: 注入时钟（测试用）。
        dry_run: 只算不写（返回将合并到哪里）。
        base_dir: 配置根覆盖（``curator.agent`` 解析用）。
        require_curator: 给了 ``project_id`` 时，**没有整理者就什么都不做**
            （只进不出；回报告里 ``skipped_reason="no_curator"`，绝不兜底）。

    Returns:
        :class:`CuratorReport`。

    Raises:
        CuratorLocked: 另一个整理者正在跑（不是错误，是「这轮别重复劳动」）。
        CuratorError: 库不存在等硬失败。
    """
    stamp = now or datetime.now().astimezone()
    kb_root = _resolve_root(root, project_id)
    pid = (project_id or "").strip()

    if require_curator and pid and not resolve_curator_agent(pid, base_dir=base_dir):
        return CuratorReport(
            root=str(kb_root),
            trigger=trigger,
            started_at=stamp.isoformat(timespec="seconds"),
            elapsed_seconds=0.0,
            skipped_reason="no_curator",
            warnings=("没有指定知识库整理者：候选知识只进不出（不兜底到主智能体）",),
            dry_run=dry_run,
        )

    handle = _acquire_lock(kb_root, stamp)
    try:
        report = _run_batch(kb_root, trigger=trigger, now=stamp, dry_run=dry_run)
    finally:
        _release_lock(handle)
    return CuratorReport(
        **{
            **report.__dict__,
            "lock_reclaimed": handle.reclaimed,
        }
    )


# ── 巡检 · Lint ────────────────────────────────────────────────────

def _link_targets(text: str) -> list[str]:
    """``PROJECT.md`` 里的库内相对链接（外部 / 锚点 / 代码里的示例忽略）.

    代码块与行内代码先剥离：脚手架模板里的
    ``- [决策标题](decisions/2026-01-标题.md) — 一句话结论`` 是**写法示例**，
    把它当死链报出来，只会让巡检第一天上就长出一条假告警。
    """
    cleaned = _INLINE_CODE_RE.sub("", _FENCED_CODE_RE.sub("", text))
    targets: list[str] = []
    for match in _MD_LINK_RE.finditer(cleaned):
        raw = match.group("target").split("#", 1)[0].strip()
        if not raw or raw.startswith(("http://", "https://", "mailto:", "/")):
            continue
        targets.append(raw)
    return targets


def run_lint(
    *,
    root: str | os.PathLike[str] | None = None,
    project_id: str | None = None,
    now: datetime | None = None,
) -> LintReport:
    """每日巡检：坏提案 / 悬空链接 / 入口超限 / 事实表非法 / 陈旧提案.

    巡检**只读**（不修、不删、不搬）—— 修是整理者下一轮批量的事，
    报告给人和整理者看。
    """
    stamp = now or datetime.now().astimezone()
    kb_root = _resolve_root(root, project_id)
    scan = _inbox.scan_inbox(kb_root)
    issues: list[LintIssue] = []
    warnings: list[str] = []

    for item in scan.invalid:
        issues.append(LintIssue("inbox_invalid", item["path"], item["reason"]))

    for proposal in scan.proposals:
        active = proposal.status in (STATUS_PROPOSED, STATUS_ACCEPTED)
        if active and not proposal.evidence and not proposal.source:
            issues.append(
                LintIssue("no_evidence", proposal.path, "既没有 evidence 也没有 source：无法回溯")
            )
        if proposal.status == STATUS_PROPOSED and proposal.created_at:
            try:
                created = datetime.fromisoformat(proposal.created_at)
            except ValueError:
                issues.append(
                    LintIssue("bad_created_at", proposal.path, f"created_at 不是 ISO 时间: {proposal.created_at!r}")
                )
            else:
                if created.tzinfo is None:
                    created = created.astimezone()
                if stamp - created > timedelta(days=STALE_PROPOSAL_DAYS):
                    issues.append(
                        LintIssue(
                            "stale_proposal",
                            proposal.path,
                            f"停留 {STALE_PROPOSAL_DAYS} 天以上仍是 proposed（无人整理？）",
                        )
                    )

    project_md = kb_root / PROJECT_MD_NAME
    if not project_md.is_file():
        issues.append(LintIssue("project_md_missing", PROJECT_MD_NAME, "知识库缺少入口文件"))
    else:
        try:
            text = project_md.read_text(encoding="utf-8")
        except OSError as exc:
            issues.append(LintIssue("project_md_unreadable", PROJECT_MD_NAME, str(exc)))
        else:
            tokens = estimate_tokens(text)
            if tokens > PROJECT_MD_MAX_TOKENS:
                issues.append(
                    LintIssue(
                        "project_md_too_large",
                        PROJECT_MD_NAME,
                        f"约 {tokens} token > 硬上限 {PROJECT_MD_MAX_TOKENS}：检索侧会拒绝加载",
                    )
                )
            for target in _link_targets(text):
                candidate = (kb_root / target).resolve()
                if kb_root not in candidate.parents and candidate != kb_root:
                    issues.append(LintIssue("link_escapes_kb", PROJECT_MD_NAME, target))
                elif not candidate.is_file():
                    issues.append(LintIssue("dangling_link", PROJECT_MD_NAME, target))

    facts = kb_root / FACTS_NAME
    if not facts.is_file():
        issues.append(LintIssue("facts_missing", FACTS_NAME, "知识库缺少机器事实文件"))
    else:
        try:
            yaml.safe_load(facts.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            issues.append(LintIssue("facts_invalid", FACTS_NAME, str(exc)))

    if scan.invalid:
        warnings.append(f"收件箱有 {len(scan.invalid)} 个读不懂的文件（未计入整理）")
    return LintReport(
        root=str(kb_root),
        checked=len(scan.proposals),
        issues=tuple(issues),
        warnings=tuple(warnings),
    )


# ── 深度检查 · Deep check ──────────────────────────────────────────

def _note_type(path: Path) -> str | None:
    """读笔记前置元数据里的 ``type``（读不懂 ⇒ ``None``）."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.match(r"\A---\r?\n(.*?)\r?\n---", text, re.DOTALL)
    if match is None:
        return None
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(meta, dict):
        return None
    value = str(meta.get("type", "") or "").strip()
    return value or None


def run_deep(
    *,
    root: str | os.PathLike[str] | None = None,
    project_id: str | None = None,
    now: datetime | None = None,
) -> DeepReport:
    """每周深度检查：笔记类型完整性 + 孤儿笔记（入口里没有任何链接）."""
    kb_root = _resolve_root(root, project_id)
    lint = run_lint(root=kb_root, now=now)
    issues = list(lint.issues)

    project_md = kb_root / PROJECT_MD_NAME
    try:
        project_text = project_md.read_text(encoding="utf-8") if project_md.is_file() else ""
    except OSError:
        project_text = ""

    notes_checked = 0
    orphans: list[str] = []
    for directory in NOTE_DIRS:
        base = kb_root / directory
        if not base.is_dir():
            orphan_dir = f"{directory}/"
            issues.append(LintIssue("note_dir_missing", orphan_dir, "正式区目录不存在"))
            continue
        for note in sorted(base.glob("*.md")):
            if note.name.startswith("."):
                continue
            notes_checked += 1
            relative = f"{directory}/{note.name}"
            if _note_type(note) is None:
                issues.append(LintIssue("note_missing_type", relative, "笔记缺少 type 前置元数据"))
            if relative not in project_text:
                orphans.append(relative)

    return DeepReport(
        root=str(kb_root),
        notes_checked=notes_checked,
        orphans=tuple(orphans),
        issues=tuple(issues),
        lint=lint,
    )
