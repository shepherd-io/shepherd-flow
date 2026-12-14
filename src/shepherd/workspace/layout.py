"""工作区落点 · Workspace landing zones —— 一份文件属于哪一类，由**调用方显式**说明。

设计依据 · Design: ``docs/design/workspace-scratch-lifecycle.md``

单个工作区根（``paths.get_workspace_path()``：团队模式 = ``…/workspaces/team``，
``SHEPHERD_WORKSPACE`` 非空时以它为准）下有三类落点，**语义不同、生命周期不同**：

  * ``knowledge/`` —— 持久知识。**永不自动清理**，才是知识检索 / 备份的范围。
    智能体只往 ``knowledge/inbox/`` 写候选（正式区由整理者合并）。
  * ``scratch/``   —— 临时产物（日志、下载、生成图片、一次性脚本、临时导出）。
    默认 24 小时过期 ⇒ 进 ``scratch/quarantine/<日期>/``，再过期才删。
  * ``handoff/``   —— 交给下一个智能体 / 下一个阶段的中间产物。默认 7 天过期。

为什么不用「按内容智能猜测」（本模块的边界 · Out of scope）：

  * 猜错的代价是**单向**的 —— 把持久文档猜成临时 = 24 小时后被隔离；
    把临时垃圾猜成持久 = 知识库里混进垃圾、还会跟着备份一起走。
  * 所以判据只有一条：**调用方显式给 ``kind``**（``layout.KINDS``）。
    工具侧 ``workspace(action='write', kind=...)`` 把这一点暴露给模型。

命名空间（``scratch/<owner>/…``、``handoff/<owner>/…``）：

  ``owner`` 是「谁的东西」，用于完成闸门按任务 / 智能体逐目录检查 ——
  没有归属的文件无法判定「这次完成该不该拦」：

  ==============  ==========================  ==========================
  owner          生成方式                    典型用途
  ==============  ==========================  ==========================
  ``task-<id>``  :func:`task_owner`          看板 / Flow 任务执行期间的临时产物
  ``story-<id>`` :func:`story_owner`         需求单级别的临时产物
  ``agent-<p>``  :func:`agent_owner`         智能体自己的草稿区（不属于某个任务）
  ==============  ==========================  ==========================

本模块只做**路径解析**（不建目录、不读写文件）：解析 ≠ 落盘。建目录由
:mod:`shepherd.workspace.lifecycle` 在真正写入 / 移动时做。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .. import paths

# ── 三类落点 · The three landing kinds ─────────────────────────────

#: 持久知识 · Durable knowledge（``knowledge/``）.
KIND_KNOWLEDGE = "knowledge"
#: 临时产物 · Ephemeral scratch（``scratch/``）.
KIND_SCRATCH = "scratch"
#: 交接产物 · Handoff artifacts（``handoff/``）.
KIND_HANDOFF = "handoff"

KINDS: tuple[str, ...] = (KIND_KNOWLEDGE, KIND_SCRATCH, KIND_HANDOFF)

#: 目录名（与 ``kind`` 逐字相同 —— 少一层映射，少一处漂移）.
KNOWLEDGE_DIRNAME = KIND_KNOWLEDGE
SCRATCH_DIRNAME = KIND_SCRATCH
HANDOFF_DIRNAME = KIND_HANDOFF

#: 知识库收件箱（智能体唯一可直写的知识区）.
INBOX_DIRNAME = "inbox"
#: 非 Markdown 附件的去处（图片 / PDF 等，仍属持久知识）.
ATTACHMENTS_DIRNAME = "attachments"
#: 临时区隔离目录（过期 / 重复 / 主动丢弃都先来这里，**不直接删**）.
QUARANTINE_DIRNAME = "quarantine"

#: 追加写事件账本的目录 / 文件名（在工作区根下，**不在**知识库里 ——
#: 知识库是独立 git 仓库，账本不该混进它的提交历史）.
EVENTS_DIRNAME = ".events"
EVENTS_FILENAME = "lifecycle.jsonl"

#: owner 前缀 · Owner prefixes.
OWNER_TASK_PREFIX = "task-"
OWNER_STORY_PREFIX = "story-"
OWNER_AGENT_PREFIX = "agent-"

#: owner 没给出来时的兜底（仍然可被阻塞检查看见，不会凭空消失）.
UNKNOWN_AGENT = "unknown"

#: 路径段清洗：只留大小写字母 / 数字 / ``.`` / ``_`` / ``-``。
#: 中文 id 也走这条（替换成 ``-``）—— 目录名不参与语义，只做唯一化。
_UNSAFE_SEGMENT_RE = re.compile(r"[^0-9A-Za-z._-]+")


class WorkspaceError(RuntimeError):
    """工作区落点非法（kind 未知 / 路径越界 / 目录缺失 …）."""


# ── 根解析 · Root resolution ───────────────────────────────────────

def workspace_root(
    profile_id: str | None = None, *, base: str | os.PathLike[str] | None = None
) -> Path:
    """工作区根 · Workspace root.

    Args:
        profile_id: ``solo`` 模式下决定目录名；团队模式忽略（单一团队根）。
        base: 显式覆盖（测试 / CLI）。给了就**原样**用它，不再读环境变量。
    """
    if base is not None:
        return Path(os.path.expanduser(str(base)))
    return Path(paths.get_workspace_path(profile_id))


def kind_root(
    kind: str,
    profile_id: str | None = None,
    *,
    base: str | os.PathLike[str] | None = None,
) -> Path:
    """三类落点各自的根（不建目录）· Root of one landing kind."""
    name = (kind or "").strip().lower()
    if name not in KINDS:
        raise WorkspaceError(
            f"kind 只能是 {' / '.join(KINDS)}（收到 {kind!r}）"
        )
    return workspace_root(profile_id, base=base) / name


def knowledge_root(profile_id: str | None = None, **kwargs) -> Path:
    """``<root>/knowledge``（持久知识根）."""
    return kind_root(KIND_KNOWLEDGE, profile_id, **kwargs)


def inbox_dir(profile_id: str | None = None, **kwargs) -> Path:
    """``<root>/knowledge/inbox``（智能体唯一可直写的知识区）."""
    return knowledge_root(profile_id, **kwargs) / INBOX_DIRNAME


def attachments_dir(profile_id: str | None = None, **kwargs) -> Path:
    """``<root>/knowledge/attachments``（非 Markdown 的持久附件）."""
    return knowledge_root(profile_id, **kwargs) / ATTACHMENTS_DIRNAME


def scratch_root(profile_id: str | None = None, **kwargs) -> Path:
    """``<root>/scratch``（临时区根）."""
    return kind_root(KIND_SCRATCH, profile_id, **kwargs)


def handoff_root(profile_id: str | None = None, **kwargs) -> Path:
    """``<root>/handoff``（交接区根）."""
    return kind_root(KIND_HANDOFF, profile_id, **kwargs)


def quarantine_root(profile_id: str | None = None, **kwargs) -> Path:
    """``<root>/scratch/quarantine``（隔离区；过期文件在这里等第二次过期）."""
    return scratch_root(profile_id, **kwargs) / QUARANTINE_DIRNAME


def events_path(
    profile_id: str | None = None, *, base: str | os.PathLike[str] | None = None
) -> Path:
    """``<root>/.events/lifecycle.jsonl``（只追加的处置账本）."""
    return workspace_root(profile_id, base=base) / EVENTS_DIRNAME / EVENTS_FILENAME


# ── owner · Ownership segments ─────────────────────────────────────

def sanitize_segment(value: str, *, fallback: str = "unnamed") -> str:
    """把 id / 名字清洗成**单个**路径段（拒绝 ``..``，替换分隔符）."""
    raw = str(value or "").strip()
    if not raw:
        return fallback
    cleaned = _UNSAFE_SEGMENT_RE.sub("-", raw).strip("-._")
    return cleaned or fallback


def agent_owner(profile: str | None) -> str:
    """``agent-<profile>``（缺 profile ⇒ ``agent-unknown``）."""
    return OWNER_AGENT_PREFIX + sanitize_segment(
        profile or os.environ.get("SHEPHERD_PROFILE") or "", fallback=UNKNOWN_AGENT
    )


def task_owner(task_id: str) -> str:
    """``task-<id>``."""
    return OWNER_TASK_PREFIX + sanitize_segment(task_id)


def story_owner(story_id: str) -> str:
    """``story-<id>``."""
    return OWNER_STORY_PREFIX + sanitize_segment(story_id)


def owner_dir(
    kind: str,
    owner: str,
    profile_id: str | None = None,
    *,
    base: str | os.PathLike[str] | None = None,
) -> Path:
    """``<scratch|handoff>/<owner>``（**不**接受 knowledge —— 知识区没有 owner 分叉）."""
    name = (kind or "").strip().lower()
    if name not in (KIND_SCRATCH, KIND_HANDOFF):
        raise WorkspaceError(
            f"owner 只适用于 scratch / handoff（收到 kind={kind!r}）"
        )
    if not (owner or "").strip():
        raise WorkspaceError("owner 不能为空")
    if owner in (".", "..") or "/" in owner or "\\" in owner:
        raise WorkspaceError(f"owner 不是合法单段名: {owner!r}")
    return kind_root(name, profile_id, base=base) / owner


# ── 相对路径 · Relative paths ──────────────────────────────────────

def safe_relpath(value: str) -> str:
    """校验并归一化**工作区内**相对路径（posix 形式，拒绝绝对路径与 ``..``）.

    与 ``accept normalized`` 的边界：这里不做「规整后仍然合法」的让步 ——
    出现 ``..`` 即拒（越界检查不靠 resolve 后比对，那种写法在 symlink 下会漏）。
    """
    raw = str(value or "").strip().replace("\\", "/")
    if not raw:
        raise WorkspaceError("路径不能为空")
    if raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
        raise WorkspaceError(f"必须给工作区内的**相对**路径: {value!r}")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if any(part in ("..", "") for part in parts):
        raise WorkspaceError(f"路径不能越出工作区: {value!r}")
    if not parts:
        raise WorkspaceError(f"路径非法: {value!r}")
    return "/".join(parts)


def resolve_under(root: Path, relative: str) -> Path:
    """``root`` + 归一化相对路径，并再确认一次结果仍在 ``root`` 内."""
    rel = safe_relpath(relative)
    target = Path(root) / rel
    try:
        root_resolved = Path(root).resolve()
        target_resolved = target.resolve()
    except OSError:  # pragma: no cover - 仅当路径不可解析（极少数文件系统）
        return target
    if target_resolved != root_resolved and root_resolved not in target_resolved.parents:
        raise WorkspaceError(f"路径越出根目录: {relative!r}")
    return target


def relative_to(root: Path, path: Path) -> str:
    """``path`` 相对 ``root`` 的 posix 路径（用于账本与报告）."""
    return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()


def kind_of(path: Path | str, profile_id: str | None = None, **kwargs) -> str:
    """``path`` 属于哪一类落点（不在任何一类里 ⇒ :class:`WorkspaceError`) ."""
    target = Path(path).resolve()
    for kind in KINDS:
        root = kind_root(kind, profile_id, **kwargs).resolve()
        if target == root or root in target.parents:
            return kind
    raise WorkspaceError(f"路径不在工作区任何落点内: {path}")
