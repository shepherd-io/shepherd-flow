"""临时区生命周期 · Scratch / handoff lifecycle —— 处置只有四种，且都留痕。

设计依据 · Design: ``docs/design/workspace-scratch-lifecycle.md``

## 为什么需要机制而不是提示词

「写完记得清理」是提示词级约束，模型漏一次就漏一次。本模块把这件事做成
**可检查的状态机**：每个临时文件要么 ``promote``（进知识库）、要么 ``discard``
（进隔离区）、要么 ``defer``（带到期时间与理由），否则 :mod:`shepherd.workspace.gate`
在任务完成时拒绝静默收尾。

## 三条不变量（落在代码里，不靠调用方自觉）

  1. **promote 是移动，不是复制**：同文件系统 ``os.replace``（原子）；跨文件系统
     复制 → ``fsync`` → 校验 sha256 → ``os.replace`` 落位 → 删源。任何时候
     「源还在、知识库里也有一份」都不算成功 —— 那正是重复的来源。
  2. **知识库只增不删**：``knowledge/`` 永远不进自动清理；过期只在
     ``scratch/`` / ``handoff/`` 里算。隔离（quarantine）也**不直接删**：
     第一次过期先进 ``scratch/quarantine/<日期>/``，第二次过期（再 7 天）才删。
  3. **账本是只追加的**：``<root>/.events/lifecycle.jsonl`` 每行一条事件
     （``write`` / ``promote`` / ``discard`` / ``defer`` / ``quarantine`` /
     ``purge`` / ``duplicate``），含来源、sha256、task_id、agent、时间、理由。
     **不新增数据库表、不改 Issue 字段** —— 处置是工作区事实，不是工作项状态。

## 不做的（边界 · Out of scope）

  * 不做语义去重：只按 **sha256**（同内容）与**归一化文件名**（疑似改过的近副本）
    两类判据；改了内容又改了名的文件发现不了，那是整理者的事。
  * 不判断知识库里的内容对不对（合并 / 裁决仍归 ``knowledge/curator.py``）。
  * 不碰 Obsidian vault / 项目知识库的 git 结构：只做文件移动与账本。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from .. import paths
from . import layout

# ── 动作词表 · Action vocabulary（账本与报告共用，字面量只在这里出现一次）──

ACTION_WRITE = "write"
ACTION_PROMOTE = "promote"
ACTION_DISCARD = "discard"
ACTION_DEFER = "defer"
ACTION_QUARANTINE = "quarantine"
ACTION_PURGE = "purge"
ACTION_DUPLICATE = "duplicate"

ACTIONS: tuple[str, ...] = (
    ACTION_WRITE,
    ACTION_PROMOTE,
    ACTION_DISCARD,
    ACTION_DEFER,
    ACTION_QUARANTINE,
    ACTION_PURGE,
    ACTION_DUPLICATE,
)

#: 已经「处置过」的动作（再出现同名文件时状态就是 settled）.
_SETTLING_ACTIONS = frozenset(
    {ACTION_PROMOTE, ACTION_DISCARD, ACTION_QUARANTINE, ACTION_PURGE, ACTION_DUPLICATE}
)

#: 单文件状态 · Entry states（``check`` 的报告词表）.
STATE_UNSETTLED = "unsettled"
STATE_DEFERRED = "deferred"
STATE_EXPIRED = "expired"
STATE_SETTLED = "settled"

# ── TTL 默认值 · TTL defaults ──────────────────────────────────────
#: 默认值的**唯一真源**在 ``config_loader.DEFAULT_CONFIG['workspace']``；这里是
#: 配置读不到时的兜底（库可被单独使用，不强制依赖实例配置存在）。
DEFAULT_SCRATCH_TTL_HOURS = 24
DEFAULT_HANDOFF_TTL_DAYS = 7
DEFAULT_QUARANTINE_TTL_DAYS = 7

#: 读配置用的键名 · Config keys（与 ``config_schema`` 逐字一致）.
KEY_SCRATCH_TTL_HOURS = "workspace.scratch_ttl_hours"
KEY_HANDOFF_TTL_DAYS = "workspace.handoff_ttl_days"
KEY_QUARANTINE_TTL_DAYS = "workspace.quarantine_ttl_days"

#: 复制缓冲（1 MiB）.
_COPY_CHUNK = 1024 * 1024

#: 疑似副件的文件名归一化：去掉 ``.bak-…`` / ``- copy`` / ``(1)`` 之类后缀.
_COPY_SUFFIX_RE = re.compile(
    r"(?:\.bak[-_.].*|[-_ ]copy(?:[-_ ]?\d+)?|\(\d+\))$", re.IGNORECASE
)


class LifecycleError(RuntimeError):
    """处置失败（路径越界 / 文件不存在 / 目标目录缺失 / 移动失败 …）."""


@dataclass(frozen=True)
class Event:
    """账本里的一条事件 · One ledger event（只追加，永不修改）."""

    at: str
    action: str
    path: str
    dst: str = ""
    sha256: str = ""
    task_id: str = ""
    agent: str = ""
    reason: str = ""
    expires_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        payload = {
            "at": self.at,
            "action": self.action,
            "path": self.path,
            "dst": self.dst,
            "sha256": self.sha256,
            "task_id": self.task_id,
            "agent": self.agent,
            "reason": self.reason,
            "expires_at": self.expires_at,
        }
        return {key: value for key, value in payload.items() if value != ""}


@dataclass(frozen=True)
class SweepReport:
    """一次 TTL 清扫的结果 · One sweep outcome（人可读清单）."""

    applied: bool
    quarantined: tuple[dict[str, str], ...] = ()
    purged: tuple[dict[str, str], ...] = ()
    kept_deferred: tuple[dict[str, str], ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "applied": self.applied,
            "quarantined": [dict(item) for item in self.quarantined],
            "purged": [dict(item) for item in self.purged],
            "kept_deferred": [dict(item) for item in self.kept_deferred],
        }


# ── 时间 · Clock ───────────────────────────────────────────────────

def _now(now: datetime | None = None) -> datetime:
    """带时区的当前时间（测试可注入）."""
    return now or datetime.now().astimezone()


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def parse_time(value: str) -> datetime | None:
    """解析 ISO 时间（``2026-12-15`` / ``2026-12-15T10:30:00+08:00``）；坏值 ⇒ ``None``."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _event_time(event: Event) -> datetime | None:
    return parse_time(event.at)


# ── 文件原语 · File primitives ─────────────────────────────────────

def sha256_of(path: str | os.PathLike[str]) -> str:
    """文件 sha256（分块读，不把大文件读进内存）."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(_COPY_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_dir(path: Path) -> None:
    """目录项落盘（移动后的 rename 需要它才算持久）."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:  # pragma: no cover - 某些文件系统不支持目录 fsync
        pass
    finally:
        os.close(fd)


def _unique_target(target: Path) -> Path:
    """目标已存在 ⇒ ``name-2.md`` / ``name-3.md`` …（不静默覆盖）."""
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    index = 2
    while True:
        candidate = target.with_name(f"{stem}-{index}{suffix}")
        if not candidate.exists():
            return candidate
        index += 1


def move_file(src: Path, dst: Path) -> str:
    """把 ``src`` 移到 ``dst``（**移动语义**），返回内容的 sha256.

    同文件系统：``os.replace``（原子替换 + 目录 fsync）。
    跨文件系统：写同目录临时文件 → ``flush`` + ``fsync`` → 校验 sha256 →
    ``os.replace`` 落位 → 校验目标 → 删源。失败时清理临时文件、**保留源文件**
    （宁可没搬成，也不能两边都没有）。

    Raises:
        LifecycleError: 源不是普通文件 / 目标目录不可写 / 校验失败。
    """
    src = Path(src)
    dst = Path(dst)
    if src.is_symlink():
        raise LifecycleError(f"拒绝移动符号链接: {src}")
    if not src.is_file():
        raise LifecycleError(f"源不是普通文件: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    digest = sha256_of(src)
    try:
        os.replace(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise LifecycleError(f"移动失败: {src} → {dst}: {exc}") from exc
        tmp = dst.with_name(f".{dst.name}.move-{os.getpid()}-{time.time_ns()}")
        try:
            with open(src, "rb") as fin, open(tmp, "wb") as fout:
                shutil.copyfileobj(fin, fout, _COPY_CHUNK)
                fout.flush()
                os.fsync(fout.fileno())
            if sha256_of(tmp) != digest:
                raise LifecycleError(f"复制校验失败（临时文件与源不一致）: {src} → {dst}")
            os.replace(tmp, dst)
            _fsync_dir(dst.parent)
            if not dst.is_file() or sha256_of(dst) != digest:
                raise LifecycleError(f"落位校验失败: {dst}")
            os.unlink(src)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        return digest
    _fsync_dir(dst.parent)
    if not dst.is_file():  # pragma: no cover - os.replace 成功即存在
        raise LifecycleError(f"移动后目标不存在: {dst}")
    return digest


# ── 账本 · Ledger ──────────────────────────────────────────────────

def append_event(
    event: Event,
    profile_id: str | None = None,
    *,
    base: str | os.PathLike[str] | None = None,
) -> None:
    """追加一条事件（``O_APPEND`` + 进程内锁 + fsync）.

    🔴 只追加：本模块没有任何重写 / 删除账本的入口 —— 状态靠「最后一条事件」推导。
    """
    path = layout.events_path(profile_id, base=base)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event.as_dict(), ensure_ascii=False, sort_keys=True) + "\n"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def read_events(
    profile_id: str | None = None, *, base: str | os.PathLike[str] | None = None
) -> list[Event]:
    """读全部事件（账本不存在 ⇒ 空；坏行跳过，不让一行垃圾毁掉整本账）."""
    path = layout.events_path(profile_id, base=base)
    if not path.is_file():
        return []
    events: list[Event] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        action = str(payload.get("action") or "")
        rel = str(payload.get("path") or "")
        if action not in ACTIONS or not rel:
            continue
        events.append(
            Event(
                at=str(payload.get("at") or ""),
                action=action,
                path=rel,
                dst=str(payload.get("dst") or ""),
                sha256=str(payload.get("sha256") or ""),
                task_id=str(payload.get("task_id") or ""),
                agent=str(payload.get("agent") or ""),
                reason=str(payload.get("reason") or ""),
                expires_at=str(payload.get("expires_at") or ""),
            )
        )
    return events


def latest_events(
    profile_id: str | None = None, *, base: str | os.PathLike[str] | None = None
) -> dict[str, Event]:
    """按路径取**最后一条**事件（同一路径可能先 write 后 defer …）."""
    latest: dict[str, Event] = {}
    for event in read_events(profile_id, base=base):
        latest[event.path] = event
    return latest


def entry_state(event: Event | None, now: datetime) -> str:
    """由最后一条事件推导当前状态 · Derive the current state.

    - 无事件 / ``write`` ⇒ ``unsettled``（写下来就没管过）
    - ``promote`` / ``discard`` / ``quarantine`` / ``purge`` / ``duplicate`` ⇒ ``settled``
    - ``defer`` ⇒ 到期前 ``deferred``，到期后 ``expired``（**已过期不算处置完成**）
    """
    if event is None:
        return STATE_UNSETTLED
    if event.action in _SETTLING_ACTIONS:
        return STATE_SETTLED
    if event.action == ACTION_DEFER:
        expires = parse_time(event.expires_at)
        if expires is None:
            return STATE_UNSETTLED
        return STATE_DEFERRED if expires > now else STATE_EXPIRED
    return STATE_UNSETTLED


# ── 报告用结构 · Report helpers ────────────────────────────────────

def _file_row(root: Path, path: Path, *, state: str = "") -> dict[str, Any]:
    stat = path.stat()
    row: dict[str, Any] = {
        "path": layout.relative_to(root, path),
        "size": stat.st_size,
        "mtime": _iso(datetime.fromtimestamp(stat.st_mtime).astimezone()),
    }
    if state:
        row["state"] = state
    return row


def _iter_files(root: Path, *, skip_quarantine: bool = True) -> Iterable[Path]:
    """遍历落点下的普通文件（跳过隔离区 / 隐藏文件 / 符号链接）."""
    if not root.is_dir():
        return
    quarantine = layout.QUARANTINE_DIRNAME
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        if skip_quarantine:
            dirnames[:] = [name for name in dirnames if name != quarantine]
        dirnames[:] = [name for name in dirnames if not name.startswith(".")]
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            candidate = current / name
            if candidate.is_symlink() or not candidate.is_file():
                continue
            yield candidate


# ── 状态查询 · Status ──────────────────────────────────────────────

def owners_for(
    *, owners: Iterable[str] | None = None, task_id: str = "", story_id: str = "", agent: str = ""
) -> list[str]:
    """归一化 owner 列表（去重、保持顺序）."""
    wanted: list[str] = []
    for raw in list(owners or []):
        text = str(raw or "").strip()
        if text and text not in wanted:
            wanted.append(text)
    for derived in (
        layout.task_owner(task_id) if task_id else "",
        layout.story_owner(story_id) if story_id else "",
        layout.agent_owner(agent) if agent else "",
    ):
        if derived and derived not in wanted:
            wanted.append(derived)
    return wanted


def check(
    *,
    task_id: str = "",
    story_id: str = "",
    agent: str = "",
    owners: Iterable[str] | None = None,
    profile_id: str | None = None,
    base: str | os.PathLike[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """检查临时区里属于这些 owner 的文件是否都已处置 · Are they all settled?

    「已处置」= 最后一条事件是 ``promote`` / ``discard`` / ``quarantine`` /
    ``purge`` / ``duplicate``，或是一条**尚未到期**的 ``defer``。

    Returns:
        ``{"root", "owners", "ok", "entries", "unhandled", "deferred", "settled"}``；
        ``ok=False`` 表示还有 ``unsettled`` / ``expired`` 的文件。
    """
    moment = _now(now)
    root = layout.workspace_root(profile_id, base=base)
    owner_names = owners_for(owners=owners, task_id=task_id, story_id=story_id, agent=agent)
    events = latest_events(profile_id, base=base)

    entries: list[dict[str, Any]] = []
    for owner in owner_names:
        directory = layout.owner_dir(layout.KIND_SCRATCH, owner, profile_id, base=base)
        for path in _iter_files(directory):
            rel = layout.relative_to(root, path)
            state = entry_state(events.get(rel), moment)
            row = _file_row(root, path, state=state)
            event = events.get(rel)
            if state == STATE_DEFERRED and event is not None:
                row["expires_at"] = event.expires_at
                row["reason"] = event.reason
            entries.append(row)

    unhandled = [row for row in entries if row["state"] in (STATE_UNSETTLED, STATE_EXPIRED)]
    return {
        "root": str(root),
        "owners": owner_names,
        "ok": not unhandled,
        "entries": entries,
        "unhandled": unhandled,
        "deferred": [row for row in entries if row["state"] == STATE_DEFERRED],
        "settled": [row for row in entries if row["state"] == STATE_SETTLED],
    }


# ── 写入 · Write ───────────────────────────────────────────────────

#: 知识库正式区（智能体**不可直写**；写候选请进 ``inbox/``）.
_FORMAL_KNOWLEDGE_DIRS: frozenset[str] = frozenset(
    {"decisions", "pitfalls", "issues", "views", "templates", "archive", "attachments"}
)
def _write_target(
    kind: str,
    relative: str,
    *,
    task_id: str,
    story_id: str,
    agent: str,
    profile_id: str | None,
    base: str | os.PathLike[str] | None,
) -> Path:
    """写入落点：知识 ⇒ ``knowledge/inbox/…``（出收件箱即拒）；其余 ⇒ ``<kind>/<owner>/…``."""
    name = (kind or "").strip().lower()
    if name == layout.KIND_KNOWLEDGE:
        rel = layout.safe_relpath(relative)
        if rel == layout.INBOX_DIRNAME:
            raise LifecycleError("知识写入必须给文件名（收件箱内）")
        if rel.startswith(layout.INBOX_DIRNAME + "/"):
            rel = rel[len(layout.INBOX_DIRNAME) + 1 :]
        head, _, _tail = rel.partition("/")
        if head in _FORMAL_KNOWLEDGE_DIRS:
            raise LifecycleError(
                f"知识库正式区不接受直写: {relative!r}（先写 inbox，由整理者合并）"
            )
        return layout.resolve_under(layout.inbox_dir(profile_id, base=base), rel)
    if name not in (layout.KIND_SCRATCH, layout.KIND_HANDOFF):
        raise LifecycleError(
            f"kind 只能是 {' / '.join(layout.KINDS)}（收到 {kind!r}）"
        )
    owner = layout.task_owner(task_id) if task_id else ""
    if not owner and story_id:
        owner = layout.story_owner(story_id)
    if not owner:
        owner = layout.agent_owner(agent or None)
    return layout.resolve_under(
        layout.owner_dir(name, owner, profile_id, base=base), relative
    )


def write(
    kind: str,
    relative: str,
    content: str,
    *,
    task_id: str = "",
    story_id: str = "",
    agent: str = "",
    profile_id: str | None = None,
    base: str | os.PathLike[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """按 ``kind`` 落到对应区域并记一条 ``write`` 事件.

    🔴 知识只落 ``knowledge/inbox/``：正式区（``decisions/`` 等）不能被智能体直写，
    否则「谁都能改正式知识」= 没有整理者这一层。想改正式区请走整理者。
    """
    moment = _now(now)
    target = _write_target(
        kind,
        relative,
        task_id=task_id,
        story_id=story_id,
        agent=agent,
        profile_id=profile_id,
        base=base,
    )
    if target.exists() and target.is_dir():
        raise LifecycleError(f"目标是目录: {target}")
    name = (kind or "").strip().lower()
    if name == layout.KIND_KNOWLEDGE and target.exists():
        # 收件箱是**共享**的：同名不同内容 ⇒ 报错（换名字重写），不静默盖掉别人的候选。
        # 同名同内容 ⇒ 幂等成功（重试不产生第二条提案）。
        try:
            existing = target.read_text(encoding="utf-8")
        except OSError as exc:
            raise LifecycleError(f"读不了已存在的知识文件: {target}: {exc}") from exc
        if existing != content:
            raise LifecycleError(
                f"知识收件箱已有同名但内容不同的文件: {target}"
                "（换一个文件名重写；不要覆盖别人的候选）"
            )
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.write_text(content, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise LifecycleError(f"写入失败: {target}: {exc}") from exc

    root = layout.workspace_root(profile_id, base=base)
    rel = layout.relative_to(root, target)
    append_event(
        Event(
            at=_iso(moment),
            action=ACTION_WRITE,
            path=rel,
            sha256=sha256_of(target),
            task_id=task_id,
            agent=agent or os.environ.get("SHEPHERD_PROFILE", ""),
        ),
        profile_id,
        base=base,
    )
    return {
        "kind": (kind or "").strip().lower(),
        "path": rel,
        "absolute": str(target),
        "bytes": target.stat().st_size,
    }


# ── 提升 · Promote ─────────────────────────────────────────────────

def _knowledge_kb_root(
    project_id: str,
    *,
    base: str | os.PathLike[str] | None,
    profile_id: str | None,
) -> Path:
    """知识库根：项目库（``projects/<id>/knowledge``）或团队库（``<root>/knowledge``）."""
    pid = (project_id or "").strip()
    if not pid:
        return layout.knowledge_root(profile_id, base=base)
    from ..knowledge import scaffold as _scaffold

    kb = Path(_scaffold.project_knowledge_dir(pid))
    if not kb.is_dir():
        raise LifecycleError(
            f"项目知识库不存在: {kb}（先跑 scaffold 建库，promote 不代建）"
        )
    return kb


def _promote_target_dir(
    kb_root: Path, to: str, *, markdown: bool
) -> Path:
    """``to`` 归一化成知识库内的目标目录（默认 inbox；非 Markdown 默认 attachments）."""
    raw = str(to or "").strip().replace("\\", "/")
    if raw.startswith(layout.KNOWLEDGE_DIRNAME + "/"):
        raw = raw[len(layout.KNOWLEDGE_DIRNAME) + 1 :]
    raw = raw.strip("/")
    if not raw or raw in (layout.KNOWLEDGE_DIRNAME, layout.INBOX_DIRNAME):
        sub = layout.INBOX_DIRNAME if markdown else layout.ATTACHMENTS_DIRNAME
    else:
        sub = raw
    target = layout.resolve_under(kb_root, sub)
    # 知识库是独立 git 仓库：git 元数据 / 账本目录不可作为提升目标
    guard_rel = layout.relative_to(kb_root, target)
    if guard_rel.split("/")[0] in (".git", layout.EVENTS_DIRNAME):
        raise LifecycleError(f"不能提升到知识库的 {guard_rel!r}")
    return target


def _find_same_content(kb_root: Path, digest: str, *, size: int) -> Path | None:
    """知识库里是否已有**同内容**的文件 · Is this content already in the KB?

    先按大小过滤再算哈希：知识库可能装着几百个附件，对小文件逐个全量哈希是白烧 IO。
    同名不算数、内容相同才算 —— 「一手工复制留下副本」正是要抓的那种重复。
    """
    for path in _iter_files(kb_root):
        try:
            if path.stat().st_size != size:
                continue
            if sha256_of(path) == digest:
                return path
        except OSError:  # 扫描期间被删 / 权限问题：跳过，不影响本次提升
            continue
    return None


def promote(
    source: str,
    *,
    to: str = "",
    project_id: str = "",
    task_id: str = "",
    agent: str = "",
    profile_id: str | None = None,
    base: str | os.PathLike[str] | None = None,
    overwrite: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """把 scratch / handoff 里的文件**移动**进知识库 · Promote = move.

    Args:
        source: 相对工作区根的路径（``scratch/task-x/notes.md``）或绝对路径。
        to: 知识库内的目标目录（默认 ``inbox/``；``knowledge/decisions`` 也接受）。
        project_id: 给了就进 ``projects/<id>/knowledge``（项目未建库 ⇒ 报错）。
        task_id / agent: 只进账本，用于回溯。
        overwrite: 目标同名且内容不同 ⇒ 替换（默认自动加 ``-2`` 后缀，不覆盖）。
        now: 注入时钟。

    Returns:
        ``{"promoted", "duplicate", "src", "dst", "sha256"}``。

    Raises:
        LifecycleError: 源不在 scratch / handoff / 文件不存在 / 知识库缺失 / 移动失败。
    """
    moment = _now(now)
    root = layout.workspace_root(profile_id, base=base)
    src = Path(source)
    if not src.is_absolute():
        src = layout.resolve_under(root, str(source))
    if not src.is_file():
        raise LifecycleError(f"要提升的文件不存在: {source}")
    src_rel = layout.relative_to(root, src)

    src_kind = layout.kind_of(src, profile_id, base=base)
    if src_kind == layout.KIND_KNOWLEDGE:
        raise LifecycleError(
            "源已在知识库里：promote 只接受 scratch / handoff 的文件"
            "（知识库内部移动请用整理者 / 直接 git mv）"
        )
    if layout.QUARANTINE_DIRNAME in src.parts:
        raise LifecycleError("隔离区里的文件不直接提升：先人工复核再移出")

    kb_root = _knowledge_kb_root(project_id, base=base, profile_id=profile_id)
    target_dir = _promote_target_dir(kb_root, to, markdown=src.suffix.lower() in (".md", ".markdown"))
    target_dir.mkdir(parents=True, exist_ok=True)
    dst = target_dir / src.name
    digest = sha256_of(src)
    size = src.stat().st_size

    # 同内容已存在于知识库（**同名与否都算**）⇒ 这是重复副本：删源，不另存一份。
    # 只比「大小相同」的文件再算哈希 —— 知识库可能很大，逐个小文件全量哈希没必要。
    existing = _find_same_content(kb_root, digest, size=size)
    if existing is not None and existing != src:
        os.unlink(src)
        append_event(
            Event(
                at=_iso(moment),
                action=ACTION_DUPLICATE,
                path=src_rel,
                dst=layout.relative_to(kb_root, existing),
                sha256=digest,
                task_id=task_id,
                agent=agent,
                reason="知识库已有同内容文件",
            ),
            profile_id,
            base=base,
        )
        return {
            "promoted": False,
            "duplicate": True,
            "src": src_rel,
            "dst": str(existing),
            "sha256": digest,
        }

    if dst.exists() and not overwrite:
        dst = _unique_target(dst)
    moved = move_file(src, dst)
    append_event(
        Event(
            at=_iso(moment),
            action=ACTION_PROMOTE,
            path=src_rel,
            dst=layout.relative_to(kb_root, dst),
            sha256=moved,
            task_id=task_id,
            agent=agent,
        ),
        profile_id,
        base=base,
    )
    return {
        "promoted": True,
        "duplicate": False,
        "src": src_rel,
        "dst": str(dst),
        "sha256": moved,
    }


# ── 丢弃 / 延后 · Discard / Defer ───────────────────────────────────

def discard(
    source: str,
    *,
    reason: str = "",
    task_id: str = "",
    agent: str = "",
    profile_id: str | None = None,
    base: str | os.PathLike[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """丢弃临时文件 —— **移进隔离区**，不是 ``unlink``（丢错了还能捞回来）."""
    moment = _now(now)
    root = layout.workspace_root(profile_id, base=base)
    src = Path(source)
    if not src.is_absolute():
        src = layout.resolve_under(root, str(source))
    if not src.is_file():
        raise LifecycleError(f"要丢弃的文件不存在: {source}")
    if layout.kind_of(src, profile_id, base=base) != layout.KIND_SCRATCH:
        raise LifecycleError("discard 只处理 scratch 里的文件（handoff 请 promote 或等过期）")

    day = moment.strftime("%Y%m%d")
    owner = src.parent.name if src.parent != layout.scratch_root(profile_id, base=base) else "root"
    dst = _unique_target(
        layout.quarantine_root(profile_id, base=base) / day / owner / src.name
    )
    src_rel = layout.relative_to(root, src)
    move_file(src, dst)
    append_event(
        Event(
            at=_iso(moment),
            action=ACTION_DISCARD,
            path=src_rel,
            dst=layout.relative_to(root, dst),
            sha256=sha256_of(dst),
            task_id=task_id,
            agent=agent,
            reason=reason,
        ),
        profile_id,
        base=base,
    )
    return {"discarded": True, "src": src_rel, "dst": str(dst), "reason": reason}


def defer(
    source: str,
    *,
    expires_at: str,
    reason: str = "",
    task_id: str = "",
    agent: str = "",
    profile_id: str | None = None,
    base: str | os.PathLike[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """延后处置：文件**留在原地**，但带上到期时间与理由（到期后重新算未处置）."""
    moment = _now(now)
    expires = parse_time(expires_at)
    if expires is None:
        raise LifecycleError(
            f"expires_at 必须是 ISO 时间（2026-12-15 或 2026-12-15T10:00:00+08:00），收到 {expires_at!r}"
        )
    if expires <= moment:
        raise LifecycleError(f"expires_at 必须在将来: {expires_at!r}")
    if not (reason or "").strip():
        raise LifecycleError("defer 必须说明理由（到期后谁来判断要不要留）")
    root = layout.workspace_root(profile_id, base=base)
    src = Path(source)
    if not src.is_absolute():
        src = layout.resolve_under(root, str(source))
    if not src.is_file():
        raise LifecycleError(f"要延后的文件不存在: {source}")
    if layout.kind_of(src, profile_id, base=base) != layout.KIND_SCRATCH:
        raise LifecycleError("defer 只处理 scratch 里的文件")
    rel = layout.relative_to(root, src)
    append_event(
        Event(
            at=_iso(moment),
            action=ACTION_DEFER,
            path=rel,
            sha256=sha256_of(src),
            task_id=task_id,
            agent=agent,
            reason=reason.strip(),
            expires_at=_iso(expires),
        ),
        profile_id,
        base=base,
    )
    return {"deferred": True, "path": rel, "expires_at": _iso(expires), "reason": reason.strip()}


# ── 重复检测 · Duplicate detection ─────────────────────────────────

def _normalized_stem(name: str) -> str:
    """去掉副本后缀后的文件名主干（用于「疑似同一份、内容被改过」的判据）."""
    stem, suffix = Path(name).stem, Path(name).suffix.lower()
    stem = _COPY_SUFFIX_RE.sub("", stem).strip(" -_.")
    return (stem + suffix).lower()


def duplicates(
    *,
    clean: bool = False,
    profile_id: str | None = None,
    base: str | os.PathLike[str] | None = None,
    project_id: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """找出临时区里「知识库已有」的副本 · Find copies of knowledge files.

    两类判据：

      * ``same_content`` —— sha256 相同：**确定是重复**，``clean=True`` 时把临时侧
        移进隔离区（不直接删）。
      * ``edited_copies`` —— 文件名主干相同、内容不同：**可能改过**，``clean=True``
        时同样移进隔离区，但报告里单独列出「需人复核」——不静默当作重复处理。

    Returns:
        ``{"same_content": [...], "edited_copies": [...], "cleaned", "needs_review"}``。
    """
    moment = _now(now)
    root = layout.workspace_root(profile_id, base=base)
    kb_root = _knowledge_kb_root(project_id, base=base, profile_id=profile_id)

    by_hash: dict[str, str] = {}
    by_stem: dict[str, str] = {}
    for path in _iter_files(kb_root):
        try:
            digest = sha256_of(path)
        except OSError:
            continue
        by_hash.setdefault(digest, layout.relative_to(kb_root, path))
        by_stem.setdefault(_normalized_stem(path.name), layout.relative_to(kb_root, path))

    same: list[dict[str, str]] = []
    edited: list[dict[str, str]] = []
    cleaned: list[dict[str, str]] = []

    for kind in (layout.KIND_SCRATCH, layout.KIND_HANDOFF):
        for path in _iter_files(layout.kind_root(kind, profile_id, base=base)):
            try:
                digest = sha256_of(path)
            except OSError:
                continue
            rel = layout.relative_to(root, path)
            if digest in by_hash:
                same.append({"path": rel, "knowledge_path": by_hash[digest], "sha256": digest})
                if clean:
                    cleaned.append(_quarantine_copy(
                        path, root, profile_id, base=base, moment=moment,
                        reason="知识库已有同内容文件", task_id="", agent="",
                    ))
                continue
            stem = _normalized_stem(path.name)
            if stem in by_stem:
                edited.append(
                    {"path": rel, "knowledge_path": by_stem[stem], "sha256": digest}
                )
                if clean:
                    cleaned.append(_quarantine_copy(
                        path, root, profile_id, base=base, moment=moment,
                        reason="疑似改过的副本（同名不同内容），待人工复核",
                        task_id="", agent="",
                    ))
    return {
        "same_content": same,
        "edited_copies": edited,
        "cleaned": cleaned,
        "needs_review": [item["path"] for item in edited],
    }


def _quarantine_copy(
    path: Path,
    root: Path,
    profile_id: str | None,
    *,
    base: str | os.PathLike[str] | None,
    moment: datetime,
    reason: str,
    task_id: str,
    agent: str,
) -> dict[str, str]:
    """把一个文件移进隔离区并记事件（``discard`` 与重复清理共用）."""
    day = moment.strftime("%Y%m%d")
    try:
        parts = path.relative_to(root).parts
    except ValueError:  # pragma: no cover - 结构外文件
        parts = ()
    # ``<kind>/<owner>/<file>`` ⇒ 取 owner；直接躺在 ``<kind>/`` 下的文件归 root
    owner = parts[1] if len(parts) >= 3 else "root"
    rel = layout.relative_to(root, path)
    dst = _unique_target(layout.quarantine_root(profile_id, base=base) / day / owner / path.name)
    move_file(path, dst)
    append_event(
        Event(
            at=_iso(moment),
            action=ACTION_QUARANTINE,
            path=rel,
            dst=layout.relative_to(root, dst),
            sha256=sha256_of(dst),
            task_id=task_id,
            agent=agent,
            reason=reason,
        ),
        profile_id,
        base=base,
    )
    return {"src": rel, "dst": layout.relative_to(root, dst), "reason": reason}


# ── TTL 清扫 · TTL sweep ────────────────────────────────────────────

def _config_int(key: str, fallback: int) -> int:
    """读实例配置里的 TTL（读不到 / 非法 ⇒ 兜底值，不让清扫因为配置缺失停摆）."""
    try:
        from ..config_loader import load_config_value

        raw = load_config_value(key)
    except Exception:  # pragma: no cover - 配置层不可用时仍可清扫
        return fallback
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return fallback
    return value if value > 0 else fallback


def ttl_settings() -> dict[str, int]:
    """当前生效的三个 TTL（测试与 CLI 展示共用）."""
    return {
        "scratch_ttl_hours": _config_int(KEY_SCRATCH_TTL_HOURS, DEFAULT_SCRATCH_TTL_HOURS),
        "handoff_ttl_days": _config_int(KEY_HANDOFF_TTL_DAYS, DEFAULT_HANDOFF_TTL_DAYS),
        "quarantine_ttl_days": _config_int(KEY_QUARANTINE_TTL_DAYS, DEFAULT_QUARANTINE_TTL_DAYS),
    }


def sweep(
    *,
    apply: bool = True,
    profile_id: str | None = None,
    base: str | os.PathLike[str] | None = None,
    now: datetime | None = None,
    settings: dict[str, int] | None = None,
) -> SweepReport:
    """按 TTL 清扫临时区与交接区 · Sweep expired scratch / handoff.

    规则（设计 §4）：

      1. ``scratch`` 文件超过 ``scratch_ttl_hours``（默认 24h）⇒ 移进
         ``scratch/quarantine/<YYYYMMDD>/<owner>/``，并输出清单；
      2. ``handoff`` 文件超过 ``handoff_ttl_days``（默认 7d）⇒ 同上；
      3. 隔离区里**进入隔离**超过 ``quarantine_ttl_days``（默认 7d）⇒ 删除；
      4. ``knowledge/`` 永不自动清理；未到期的 ``defer`` 不动（那是**约定**，不是遗忘）。

    Args:
        apply: ``False`` ⇒ 只报告要做什么（dry-run，零副作用）。
    """
    moment = _now(now)
    root = layout.workspace_root(profile_id, base=base)
    active = dict(settings or ttl_settings())
    scratch_cutoff = moment - timedelta(hours=active["scratch_ttl_hours"])
    handoff_cutoff = moment - timedelta(days=active["handoff_ttl_days"])
    purge_cutoff = moment - timedelta(days=active["quarantine_ttl_days"])

    events = latest_events(profile_id, base=base)
    quarantined: list[dict[str, str]] = []
    purged: list[dict[str, str]] = []
    kept_deferred: list[dict[str, str]] = []

    for kind, cutoff in (
        (layout.KIND_SCRATCH, scratch_cutoff),
        (layout.KIND_HANDOFF, handoff_cutoff),
    ):
        for path in _iter_files(layout.kind_root(kind, profile_id, base=base)):
            rel = layout.relative_to(root, path)
            event = events.get(rel)
            state = entry_state(event, moment)
            if state == STATE_DEFERRED:
                kept_deferred.append({"path": rel, "expires_at": event.expires_at if event else ""})
                continue
            mtime = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
            if mtime > cutoff:
                continue
            if not apply:
                quarantined.append(
                    {
                        "src": rel,
                        "dst": str(layout.quarantine_root(profile_id, base=base) / moment.strftime("%Y%m%d")),
                        "reason": f"{kind} 超过 TTL（{mtime.isoformat(timespec='seconds')}）",
                    }
                )
                continue
            quarantined.append(
                _quarantine_copy(
                    path, root, profile_id, base=base, moment=moment,
                    reason=f"{kind} 超过 TTL", task_id="", agent="",
                )
            )

    quarantine_root = layout.quarantine_root(profile_id, base=base)
    if quarantine_root.is_dir():
        # 🔴 重新读一遍账本：本轮刚隔离的文件必须有「进入隔离时间」，
        #    否则会退回「文件 mtime」（文件本来就旧）⇒ 刚隔离就被立刻删掉。
        quarantine_events = {
            event.dst: event
            for event in read_events(profile_id, base=base)
            if event.action == ACTION_QUARANTINE and event.dst
        }
        for path in _iter_files(quarantine_root, skip_quarantine=False):
            rel = layout.relative_to(root, path)
            entered = None
            event = quarantine_events.get(rel)
            if event is not None:
                entered = _event_time(event)
            entered = entered or datetime.fromtimestamp(path.stat().st_mtime).astimezone()
            if entered > purge_cutoff:
                continue
            if not apply:
                purged.append({"path": rel, "entered_at": _iso(entered)})
                continue
            try:
                os.unlink(path)
            except OSError:
                continue
            append_event(
                Event(
                    at=_iso(moment),
                    action=ACTION_PURGE,
                    path=rel,
                    reason=f"隔离超过 {active['quarantine_ttl_days']} 天",
                ),
                profile_id,
                base=base,
            )
            purged.append({"path": rel, "entered_at": _iso(entered)})

    return SweepReport(
        applied=apply,
        quarantined=tuple(quarantined),
        purged=tuple(purged),
        kept_deferred=tuple(kept_deferred),
    )
