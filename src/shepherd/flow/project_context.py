"""P-Tools · 「项目上下文」统一解析入口 · The ONE resolution entry for path tools.

设计依据 · Design:
  ``设计文档「项目路径与搜索工具重构」v1.0``
  —— §4.2 P2（工具侧行为：默认落 primary / 越界标注 + 审计 / **不硬拦**）
     §十   多路径策略（搜索类搜全部路径；单文件类默认 primary；terminal workdir 默认 primary）
     验收：§六「结构级断言 —— 所有路径类工具都走同一套 Project 上下文解析」

🔴 本模块是**工具侧唯一入口** · Single entry point
    ``read_file`` / ``write_file`` / ``patch`` / ``search_files`` / ``terminal``
    一律调用 :func:`resolve_paths`。

    **不允许**任何路径类工具
      - 自己拼 SQL 查 ``issues.project_id`` / ``project_paths``
      - 自己判断「哪个是主路径」「这个路径算不算越界」
    数据层只认 :mod:`shepherd.flow.projects`；工具层只认本模块 —— 中间没有第二条路。
    Tools never touch the project tables directly; they call :func:`resolve_paths`.

三条行为铁律 · Three behavioural invariants：

  1. **未绑定 Project ⇒ 作用域不设限**（§13.2 裁定 3，2026-09-17）——
     没有 Project 就**没有「范围」可言** ⇒ **不判越界、不拦、不标「超出项目路径范围」**。
     解析结果（``targets``）与工具原有写法**逐字符相同**；结果只在目标**落在相对路径锚点
     之外**时追加一条**可见性提示**：「未绑定项目 ⇒ 范围未限定」（照常执行，不拦截）。
     兜底两层仍然是 **SelfGuard**（写保护目录 / 保护文件）＋ **审计留痕**（§13.2）。
  2. **有 Project ⇒ 默认落 primary**（单文件类 / ``terminal`` 的 workdir），
     **搜索类默认搜全部路径**（多路径 ⇒ 多次子进程 + 合并，见搜索工具）。
  3. **有 Project 且目标不在项目路径集合内 ⇒ 允许 + 标注 + 审计（绝不硬拦）**
     照样执行，只在结果尾部追加 :func:`scope_suffix` 的标注，并落一条审计
     （:func:`list_scope_events` 可查）。「硬拦会修成干不了活」（§P2 / §十三 核心取舍）。

🔴 ``anchor`` 的语义 —— **必须按此理解，否则会把锚点当边界用**：
  ``anchor`` = **相对路径的起点**（「相对路径以谁为基准拼」）。
  它**不是**边界、**不是**沙箱、**不是**「允许 / 拒绝」的判据 —— §13.2 之后
  「无 Project ⇒ 不设范围限制」，锚点剩下的**唯一**用途是**可见性**：
  目标落在锚点之外 ⇒ 提示「未绑定项目 ⇒ 范围未限定」（照常执行，不拦截）。
  判据口径只有一处（:func:`_anchor_root` + :func:`_outside_anchor`），标注与审计不会漂移。

「当前 Story」从哪来 · Where "current Story" comes from：
  :func:`set_story_id_provider` —— 与 ``story`` / ``story_archive`` 同款的**注入**模式，
  Gateway 启动时把「本会话焦点 Story」的取用方式注进来（见 ``gateway/run_feishu.py``）。
  没有注入时回退环境变量 ``SHEPHERD_STORY_ID``（cron / CLI 场景）。
  **两者都没有 ⇒ 返回 None**（未绑定 ⇒ 走铁律 1）。

边界（不做 · Out of scope，§P5）：
  - 不做项目树 / 权限（不是 GitLab，不做 ACL）
  - **不做路径硬沙箱** —— 见下面「与工具原有沙箱的关系」
  - 不替代任务执行目录（workspace）：那是「在哪儿干活」，Project 是「为谁干」

与「工具原有沙箱」的关系 · Relation to the legacy workspace sandbox：
  改动前 ``read_file`` / ``write_file`` 用 ``SHEPHERD_WORKSPACE`` 做**单一路径**沙箱
  （§二「粒度太粗」），后来升成「项目路径集合 + 越界标注」，§十三 又删掉了调用层的硬拒
  （原 ``Error: path escapes workspace``）。**§13.2 再推进一步**：未绑定 Project ⇒
  **撤掉 workspace 默认范围** —— 既没有「边界」，也就没有「越界」；
  ``SHEPHERD_WORKSPACE`` 退回它本来的身份：**相对路径的起点**（``anchor``），
  不再是判据。有 Project 时基准 = 项目路径集合，越界 = 允许 + 标注 + 审计。
  这不是新增安全边界，也不是撤掉安全 —— 真正兜底的是 SelfGuard（``security/self_guard.py``
  写保护目录 / 保护文件，**这一层一字未动**）与 ``terminal`` 的可审计留痕。
"""

from __future__ import annotations

import contextvars
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .projects import ProjectError, StoryProjectContext, resolve_story_project

logger = logging.getLogger(__name__)

#: 注入通道回退：cron / CLI 场景可用环境变量直接声明当前 Story
PROJECT_STORY_ENV = "SHEPHERD_STORY_ID"

#: 路径别名前缀（§十 强化建议：``@flute/src/x.py``）
ALIAS_PREFIX = "@"

#: 别名形状：``@<name>`` 或 ``@<name>/<rest>``
_ALIAS_RE = re.compile(r"^@(?P<name>[A-Za-z0-9._-]+)(?P<rest>(?:/.*)?)$")

#: 标注前缀 · Annotation prefix（结果里**一眼可见**，不淹没在正文里）
#: —— 仅用于**有 Project**的那一档（真的是「越界」）
_SCOPE_MARK = "⚠️ 超出项目路径范围 · Out of project scope"

#: 未绑定 Project 的**可见性提示**前缀（§13.2 裁定 3）——
#: 措辞刻意**不含**「越界」：没有 Project 就没有范围，这一档是**声明**，不是**违规**
_UNBOUNDED_MARK = "ℹ️ 未绑定项目 ⇒ 范围未限定 · No Project bound ⇒ scope unbounded"

# ── 「当前 Story」注入 · Current-story injection ──────────────────────

_story_id_provider: Optional[Callable[[], Optional[str]]] = None

#: 项目作用域暂停开关（**执行作用域**，ContextVar）· Project-scope suspension.
#: 子智能体（subagent）的上下文是 fresh 的：它不属于父会话的 Story，也不该把
#: 相对路径锚到父会话当前绑定的项目主路径上（worktree 隔离的 run 更不行 ——
#: 那等于「以为隔离，实则写回主仓库」）。执行侧在驱动子 run 前
#: :func:`suspend_project_scope`，结束时 :func:`restore_project_scope`。
#: 暂停期间 :func:`resolve_context` 的**隐式**取用（当前 Story）返回 ``None``；
#: 调用方显式传 ``story_id=`` 的仍照常解析（那是明确选择，不是上下文泄漏）。
_PROJECT_SCOPE_SUSPENDED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "shepherd_project_scope_suspended", default=False
)


def suspend_project_scope() -> contextvars.Token:
    """在当前执行上下文里暂停「当前 Story」的隐式项目上下文（子智能体 fresh 作用域）。"""
    return _PROJECT_SCOPE_SUSPENDED.set(True)


def restore_project_scope(token: contextvars.Token) -> None:
    """还原 :func:`suspend_project_scope`（成对使用，否则暂停泄漏到后续执行）。"""
    _PROJECT_SCOPE_SUSPENDED.reset(token)


def project_scope_suspended() -> bool:
    """当前执行上下文是否暂停了隐式项目上下文。"""
    return bool(_PROJECT_SCOPE_SUSPENDED.get())


def set_story_id_provider(provider: Optional[Callable[[], Optional[str]]]) -> None:
    """注入「当前 Story」的取用方式（Gateway 调用）· Inject the current-story getter.

    与 ``story`` / ``story_archive`` 的 ``set_*_callbacks`` 同模式：
    模块**不知道**会话如何保存焦点（chat_id/user_id 映射在 Gateway 里），
    只要求一个「问它就能拿到 story_id」的函数。传 ``None`` ⇒ 撤销注入。
    """
    global _story_id_provider
    _story_id_provider = provider


def current_story_id() -> str:
    """当前 Story id（注入优先，其次 ``SHEPHERD_STORY_ID``）；都没有 ⇒ 空串.

    Returns:
        story_id；空串 = 「当前没有 Story 上下文」⇒ 调用方走通用行为。
    """
    if _story_id_provider is not None:
        try:
            value = _story_id_provider()
        except Exception as exc:  # noqa: BLE001 - 取用失败不得连累工具执行
            logger.warning("project_context: story provider failed: %s", exc)
            value = ""
        if (value or "").strip():
            return str(value).strip()
    return (os.environ.get(PROJECT_STORY_ENV) or "").strip()


# ── 解析 · Resolve ──────────────────────────────────────────────────

def resolve_context(story_id: Optional[str] = None) -> Optional[StoryProjectContext]:
    """按 Story 解析项目上下文 · Resolve the project context of a Story.

    （注意：本函数不能叫 ``resolve`` —— :func:`resolve_paths` 有一个同名
    ``resolve: bool`` 参数，会遮蔽模块级函数。）
    
    - 有有效绑定 ⇒ :class:`~shepherd.flow.projects.StoryProjectContext`
    - **未绑定 / 没有 Story ⇒ ``None``**（不报错 —— 调用方据此走通用行为）
    - 数据层异常（库缺失 / 损坏 / 锁）⇒ ``None`` + 日志

    异常一律**降级为 None**：路径工具不该因为「项目表读不出来」而干不了活。
    """
    if not (story_id or "").strip() and project_scope_suspended():
        # 子智能体 fresh 作用域：不借用父会话「当前 Story」的项目上下文。
        return None
    sid = (story_id or "").strip() or current_story_id()
    if not sid:
        return None
    try:
        return resolve_story_project(sid)
    except Exception as exc:  # noqa: BLE001 - 降级：解析失败 = 没有上下文，不阻断工具
        logger.warning("project_context: resolve failed for story=%s: %s", sid, exc)
        return None


def context_dict(ctx: Optional[StoryProjectContext]) -> Optional[dict]:
    """上下文 → 平铺字典 ``{project, paths[{name, path, role}], primary}``（展示用）.

    形状照抄验收单 §①，供 ``story`` 的 view 动作一类展示面直接消费（本卡不改展示面）。
    """
    if ctx is None:
        return None
    return {
        "project": ctx.project_name,
        "project_id": ctx.project_id,
        "primary": ctx.primary,
        "paths": [
            {"name": p.name, "path": p.path, "role": p.role} for p in ctx.paths
        ],
    }


# ── 一次路径解析的结果 · Resolution ──────────────────────────────────

@dataclass
class Resolution:
    """**工具侧唯一消费物** —— 一次路径解析的全部结论.

    ``targets`` 是工具真正要操作的路径（单文件类恒 1 条；搜索类为 N 条 root）。
    其余字段只为**标注 / 审计 / 测试**服务，工具不需要自己再判断任何东西。
    """

    #: 要访问的路径（已按调用方的 ``resolve`` / ``anchor`` 口径算好）
    targets: list = field(default_factory=list)
    #: 项目上下文；``None`` = 未绑定（此时其余字段除 targets 外恒为空/空串）
    context: Optional[StoryProjectContext] = None
    #: 命中的路径别名（``@flute/...`` ⇒ ``flute``）
    alias: str = ""
    #: 调用方**省略**了 path ⇒ 落到了默认（primary / 全部路径）
    omitted: bool = False
    #: **越界**的目标 —— 仅当**绑定了 Project**（= 不在项目路径集合内）。
    #: **允许执行**，但要标注 + 审计（§13.2 铁律 3）。未绑定 ⇒ 恒为空（没有范围可言）
    out_of_scope: list = field(default_factory=list)
    #: **落在相对路径锚点之外**的目标 —— 仅当**未绑定 Project**（= 没有范围限制）。
    #: ⚠️ **这不是越界**：只是「锚点之外」这一事实，用于结果里的可见性提示 + 审计留痕
    beyond_anchor: list = field(default_factory=list)
    #: 未绑定 Project 时的**相对路径锚点**（``SHEPHERD_WORKSPACE`` 解析后的绝对路径）。
    #: 🔴 **不是边界、不是判据** —— 只是「相对路径以谁为起点」；空串 = 调用方没给锚点
    #: （``patch`` / ``search_files`` 改动前就没有工作区概念，语义保持不变）
    anchor_root: str = ""
    #: 写了 ``@name`` 但项目里没有这个别名
    unknown_alias: str = ""

    @property
    def target(self) -> str:
        """单文件类的目标路径（``targets[0]``；空 ⇒ 空串）."""
        return self.targets[0] if self.targets else ""

    @property
    def in_scope(self) -> bool:
        """全部目标都在**项目路径集合**内（**未绑定 ⇒ 恒 True**：没有范围限制）· In project scope?"""
        return not self.out_of_scope

    @property
    def scope_unbounded(self) -> bool:
        """是否处于「未绑定 Project ⇒ 范围未限定」状态 · Scope unbounded?"""
        return self.context is None


# ── 唯一入口 · The single entry point ───────────────────────────────

def resolve_paths(
    path: Optional[str] = None,
    *,
    tool: str = "",
    multiple: bool = False,
    anchor: Optional[str] = None,
    resolve: bool = True,
    story_id: Optional[str] = None,
) -> Resolution:
    """**路径类工具的唯一入口** · The single resolution entry for path tools.

    Args:
        path: 工具收到的 ``path`` 参数（可省略 / ``None`` / 空串 = 省略）。
        tool: 工具名（审计留痕用，如 ``"read_file"``）。
        multiple: 搜索类 ⇒ ``True``（省略时展开为**全部路径**）；单文件类 ⇒ ``False``。
        anchor: **相对路径的起点**（未绑定 Project 时）—— 🔴 **不是边界、不是判据**，
            只决定「相对路径以谁为基准拼」（``read_file`` / ``write_file`` / ``terminal``
            传 workspace）。
            ``None`` ⇒ 相对路径按进程 cwd（``patch`` / ``search_files`` 改动前就是如此）。
        resolve: 是否返回 ``resolve()`` 后的绝对路径。
            ``True`` 对齐 ``read_file`` / ``write_file`` / ``search_files`` 改动前的写法；
            ``False`` 对齐 ``patch``（改动前就是裸 ``Path(path)``，不做解析）。
        story_id: 显式指定 Story（默认取 :func:`current_story_id`）。

    Returns:
        :class:`Resolution` —— 无 Project 时 ``targets`` 与工具改动前的写法**逐字符相同**。

    解析顺序：
        1. 别名 ``@name/rest`` ⇒ 项目里该别名的路径 + ``rest``
        2. ``path`` 省略 ⇒ primary（``multiple=True`` ⇒ 全部路径）
        3. ``path`` 给定 ⇒ 有 Project 时相对路径锚在 **primary**（范围语义升级），
           否则锚在 ``anchor``（改动前行为）
        4. **有 Project**：逐条判越界 ⇒ ``out_of_scope`` + 审计 + 标注；
           **未绑定**：**不判越界**（没有范围可言），只在目标落在相对路径锚点之外时
           记 ``beyond_anchor``（可见性提示 + 审计）

    作用域（§13.2 裁定 3）：**有 Project ⇒ 项目路径集合；未绑定 ⇒ 不设范围限制**。
    有 Project 时越界 = 允许执行 + 标注 + 审计，**没有任何硬拒**；
    未绑定 ⇒ 无「越界」概念，兜底靠 SelfGuard + 审计。
    """
    ctx = resolve_context(story_id)
    if ctx is None:
        result = _resolve_without_context(path, anchor=anchor, resolve=resolve)
    else:
        alias = ""
        unknown_alias = ""
        raw = (path or "").strip()
        omitted = not raw

        if omitted:
            roots = [p for p in ctx.all_paths]
            if multiple:
                targets = roots or [_default_target(anchor, resolve)]
            else:
                primary = ctx.primary
                targets = [primary] if primary else [_default_target(anchor, resolve)]
        else:
            raw, alias, unknown_alias = _expand_alias(raw, ctx)
            base = ctx.primary or anchor
            given = Path(raw)
            if given.is_absolute():
                targets = [str(given.resolve()) if resolve else str(given)]
            else:
                targets = [_join(base, raw, resolve)]

        result = Resolution(
            targets=targets,
            context=ctx,
            alias=alias,
            omitted=omitted,
            out_of_scope=[t for t in targets if not _in_scope(ctx, t)],
            unknown_alias=unknown_alias,
        )
    if result.out_of_scope or result.beyond_anchor:
        _audit_scope_events(result, tool=tool)
    return result


def _resolve_without_context(
    path: Optional[str], *, anchor: Optional[str], resolve: bool
) -> Resolution:
    """未绑定 Project 的分支 —— **改动前行为**（逐字符对齐）+ 可见性提示.

    ``anchor`` 给了 ⇒ ``(anchor / path).resolve()``（read_file / write_file / terminal 原写法）；
    没给 ⇒ ``Path(path).resolve()``（search_files 原写法）或 ``Path(path)``（patch 原写法）。

    🔴 作用域（§13.2 裁定 3）：**未绑定 ⇒ 不设范围限制** —— 这里**不判越界**，
    ``out_of_scope`` **恒为空**（没有「范围」就没有「越界」）。
    ``anchor`` 只是**相对路径的起点**；唯一的附带动作是**可见性**：
    目标落在锚点之外 ⇒ 记进 ``beyond_anchor``，由调用方 ``annotate()`` 提示
    「未绑定项目 ⇒ 范围未限定」（⚠️ **不是**「超出项目路径范围」—— 那句属于有 Project 的那一档）。
    ``anchor`` 没给（``search_files`` / ``patch`` 改动前本就没有工作区概念）⇒
    没有锚点，也就没有提示，与改动前完全一致。
    """
    raw = (path or "").strip()
    if raw:
        targets = [_join(anchor, raw, resolve)]
    else:
        targets = [_default_target(anchor, resolve)]
    anchor_root = _anchor_root(anchor)
    beyond_anchor = [t for t in targets if _outside_anchor(t, anchor_root)]
    return Resolution(
        targets=targets,
        context=None,
        omitted=not raw,
        beyond_anchor=beyond_anchor,
        anchor_root=anchor_root,
    )


def _anchor_root(anchor: Optional[str]) -> str:
    """相对路径锚点的绝对路径 · The relative-path anchor, resolved.

    🔴 **不是边界、不是判据** —— 只回答「相对路径以谁为起点」。
    空串 = 调用方没给锚点（``patch`` / ``search_files``）。
    """
    if not anchor:
        return ""
    try:
        return str(Path(anchor).resolve())
    except OSError:  # pragma: no cover - resolve 失败（路径非法）⇒ 视为没有锚点
        return ""


def _outside_anchor(target: str, anchor_root: str) -> bool:
    """目标是否落在**相对路径锚点之外** —— 仅用于可见性提示，**不是边界判定**.

    与已作废的裸 ``startswith`` 判据的区别（**有意**）：这里是**路径级**比较
    （``Path.relative_to``），不会被同名前缀的兄弟目录骗到
    （``/a/bc`` 不属于 ``/a/b``；裸 ``startswith("/a/b")`` 会误判为「在内」），
    锚点自身（``/a/b``）仍算在锚点之内。
    """
    if not anchor_root:
        return False
    probe = Path(target)
    if not probe.is_absolute():
        probe = Path(os.path.abspath(probe))
    try:
        probe.relative_to(anchor_root)
    except ValueError:
        return True
    return False


def _join(anchor: Optional[str], raw: str, resolve: bool) -> str:
    """``anchor / raw``（anchor 为空 ⇒ 相对 cwd），按 ``resolve`` 决定是否解析绝对路径."""
    base = Path(anchor) if anchor else Path(".")
    joined = base / raw
    return str(joined.resolve()) if resolve else str(joined)


def _default_target(anchor: Optional[str], resolve: bool) -> str:
    """``path`` 彻底省略且**没有**可用默认时的落点（= 改动前的目录口径）."""
    base = Path(anchor) if anchor else Path(".")
    return str(base.resolve()) if resolve else str(base)


def _expand_alias(raw: str, ctx: StoryProjectContext) -> tuple:
    """``@name/rest`` → ``(<路径+rest>, name, "")``；别名查无 ⇒ ``(原样, "", name)``.

    别名查不到**不报错**（不硬拦）：路径原样交回，调用方多半得到「文件不存在」，
    同时结果里标注「未知别名 + 可用别名清单」—— 引导优于拒绝。
    """
    if not raw.startswith(ALIAS_PREFIX):
        return raw, "", ""
    m = _ALIAS_RE.match(raw)
    if m is None:
        return raw, "", ""
    name = m.group("name")
    root = ctx.path_for(name)
    if not root:
        return raw, "", name
    rest = (m.group("rest") or "").lstrip("/")
    return (f"{root.rstrip('/')}/{rest}" if rest else root), name, ""


def _in_scope(ctx: StoryProjectContext, target: str) -> bool:
    """目标是否落在项目路径集合内（纯词法，见 ``projects.StoryProjectContext.contains``）."""
    try:
        return ctx.contains(target)
    except ProjectError:  # pragma: no cover - contains 内部已吞词法异常
        return False


# ── 标注 · Annotation ───────────────────────────────────────────────

def scope_suffix(res: Resolution) -> str:
    """给工具结果追加的标注（无话可说 ⇒ **空串** ⇒ 结果逐字符不变）.

    四种情况各自可见 · Four cases, each visible：
      - **有 Project + 越界**（不在项目路径集合内）⇒ 列出路径 + 项目路径集合
        + 「已照常执行（允许越界，不拦截）」（§13.2 铁律 3：允许 + 标注 + 审计）
      - **未绑定 + 目标落在相对路径锚点之外** ⇒ 「**未绑定项目 ⇒ 范围未限定**」+ 锚点
        —— ⚠️ **措辞刻意不是「超出项目路径范围」**：没有 Project 就没有范围，也就没有越界；
        这一档是**声明**，不是**违规**（§13.2 裁定 3）
      - 未知别名 ⇒ 列出可用别名
      - 别名命中 ⇒ 一行说明（正向对照：让 ``@flow/...`` 的解析结果可见）

    「未绑定 + 锚点**之内**」⇒ 空串 ⇒ 结果与改动前**逐字符一致**（「不回归」的落点）。
    """
    if res.context is None and not res.beyond_anchor:
        return ""
    lines: list[str] = []
    if res.context is not None:
        if res.unknown_alias:
            available = ", ".join(p.name for p in res.context.paths if p.name) or "（无 · none）"
            lines.append(
                f"⚠️ 未知路径别名 · unknown path alias: @{res.unknown_alias}"
                f"  (项目 · project={res.context.project_name}; 可用别名 · available: {available})"
            )
        if res.alias:
            lines.append(
                f"🧭 路径别名解析 · alias resolved: @{res.alias} ⇒ {res.targets[0]}"
            )
    if res.out_of_scope and res.context is not None:
        # 有 Project：措辞与 §P2 原样一致（这一档**一字未改**）
        lines.append(
            f"{_SCOPE_MARK}: {', '.join(res.out_of_scope)}"
            f"  (项目 · project={res.context.project_name})"
        )
        roots = ", ".join(
            (f"{p.name}={p.path}" if p.name else p.path) for p in res.context.paths
        )
        lines.append(f"   项目路径 · project paths: {roots or '（无 · none）'}")
        lines.append("   ⚠️ 已照常执行（允许越界，不拦截）· executed anyway (not blocked)")
    elif res.beyond_anchor:
        # 未绑定：**没有范围 ⇒ 没有越界**。这只是「范围未限定」的可见性提示
        # （锚点 = 相对路径的起点，不是边界 —— 见模块 docstring 的 🔴 说明）
        lines.append(
            f"{_UNBOUNDED_MARK}: {', '.join(res.beyond_anchor)}"
            f"  (相对路径锚点 · anchor={res.anchor_root or '（无 · none）'})"
        )
        lines.append(
            "   未绑定项目 ⇒ 不做范围限制（该路径在锚点之外，不是越界）· "
            "no Project bound ⇒ scope unbounded"
        )
        lines.append(
            "   ⚠️ 已照常执行（未做范围限制，不拦截）· "
            "executed anyway (scope unbounded, not blocked)"
        )
    return "\n".join(lines)


def annotate(text: str, res: Optional[Resolution]) -> str:
    """把标注**追加**到工具输出尾部（空标注 ⇒ ``text`` 原样返回）."""
    if res is None:
        return text
    suffix = scope_suffix(res)
    if not suffix:
        return text
    return f"{text}\n\n{suffix}"


# ── 审计 · Audit ────────────────────────────────────────────────────

def audit_db_path() -> str:
    """审计库路径 —— 与 SelfGuard **同一个库**（``SHEPHERD_AUDIT_DB_PATH`` 可覆盖）."""
    return os.environ.get(
        "SHEPHERD_AUDIT_DB_PATH",
        os.path.expanduser("~/.shepherd/data/audit.db"),
    )


def _ensure_scope_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS project_scope_events (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            tool_name    TEXT NOT NULL DEFAULT '',
            issue_id     TEXT NOT NULL DEFAULT '',
            project_id   TEXT NOT NULL DEFAULT '',
            project_name TEXT NOT NULL DEFAULT '',
            path         TEXT NOT NULL DEFAULT '',
            reason       TEXT NOT NULL DEFAULT '',
            created_at   REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_pse_time
            ON project_scope_events(created_at);
        """
    )
    # 幂等迁移：老库的列仍是 story_id（``CREATE TABLE IF NOT EXISTS`` **不补列 / 不改列**）
    # 而 INSERT 一侧已写 issue_id ⇒ 生产库每次写审计都静默失败（journal 只有一条
    # ``scope audit write failed``，事件停在切换那一刻）。只在「旧列在、新列不在」时改名，
    # SQLite ≥ 3.25 的 RENAME COLUMN 会同步改写索引里的列引用。
    cols = {
        str(r[1]) for r in conn.execute("PRAGMA table_info(project_scope_events)")
    }
    if "story_" + "id" in cols and "issue_id" not in cols:
        conn.execute(
            "ALTER TABLE project_scope_events RENAME COLUMN story_id TO issue_id"
        )


def _audit_scope_events(res: Resolution, *, tool: str) -> None:
    """作用域留痕：**日志 + 审计库**双通道（都失败也不影响工具执行）.

    「落一条审计（可观测）」（§P2）：日志给运维在网关 journal 里看，
    审计库给 ``list_scope_events`` / SQL 查询看（跨进程、可持久）。

    🔴 两档**各自命名**（混用等于把「声明」写成「违规」）：

      - ``out_of_scope``  · **有 Project**：目标不在项目路径集合内 —— **越界**
      - ``beyond_anchor`` · **未绑定**：目标在相对路径锚点之外 —— ⚠️ **不是越界**
        （没有范围可言）；这一档的兜底本来就是 SelfGuard + 审计（§13.2 推论）

    ``project_id`` / ``project_name`` 只在有 Project 时有值，``story_id`` 记当前 Story。
    """
    ctx = res.context
    project_id = ctx.project_id if ctx is not None else ""
    project_name = ctx.project_name if ctx is not None else ""
    bound_story = ctx.binding.story_id if (ctx is not None and ctx.binding) else ""
    story_id = bound_story or current_story_id()
    events = [(t, "out_of_scope") for t in res.out_of_scope]
    events += [(t, "beyond_anchor") for t in res.beyond_anchor]
    for target, reason in events:
        logger.warning(
            "project_context: %s %s: %s (project=%s, story=%s, anchor=%s)",
            tool or "?",
            "访问越界路径 · out of project scope"
            if reason == "out_of_scope"
            else "访问相对路径锚点之外的路径 · beyond relative-path anchor",
            target,
            project_name or "（无 · none）",
            story_id or "（无 · none）",
            res.anchor_root or "（无 · none）",
        )
    try:
        db_path = audit_db_path()
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            _ensure_scope_schema(conn)
            conn.executemany(
                "INSERT INTO project_scope_events "
                "(tool_name, issue_id, project_id, project_name, path, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        tool or "",
                        story_id,
                        project_id,
                        project_name,
                        target[:2000],
                        reason,
                        time.time(),
                    )
                    for target, reason in events
                ],
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 审计失败绝不阻断工具
        logger.warning("project_context: scope audit write failed: %s", exc)


def list_scope_events(limit: int = 50) -> list:
    """最近的作用域事件（**最新在前**）· Recent scope events, newest first.

    含两档（``reason`` 区分，见 :func:`_audit_scope_events`）：
    ``out_of_scope``（有 Project · 越界）/ ``beyond_anchor``（未绑定 · 锚点之外）。

    给验收与运维用：``sqlite3 <audit.db> "SELECT * FROM project_scope_events"`` 等价。
    库不存在 / 无表 ⇒ 空列表（不报错）。
    """
    try:
        conn = sqlite3.connect(audit_db_path(), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM project_scope_events ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        finally:
            conn.close()
        out = []
        for r in rows:
            d = dict(r)
            # 对外字段名保持 story_id（DB 列已改 issue_id）
            d.setdefault("story_id", d.get("issue_id", ""))
            out.append(d)
        return out
    except Exception as exc:  # noqa: BLE001 - 查询失败 = 没有事件，不是错误
        logger.warning("project_context: scope audit read failed: %s", exc)
        return []
    return [dict(r) for r in rows]
