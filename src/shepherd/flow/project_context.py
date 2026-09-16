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
      - 自己拼 SQL 查 ``story_project_bindings`` / ``project_paths``
      - 自己判断「哪个是主路径」「这个路径算不算越界」
    数据层只认 :mod:`shepherd.flow.projects`；工具层只认本模块 —— 中间没有第二条路。
    Tools never touch the project tables directly; they call :func:`resolve_paths`.

三条行为铁律 · Three behavioural invariants：

  1. **未绑定 Project ⇒ 作用域基准 = ``workspace``**（``SHEPHERD_WORKSPACE``，**历史默认值** §十三）
     解析结果（``targets``）与工具原有写法**逐字符相同**（见 ``resolve`` / ``anchor`` 参数）；
     仍在基准内 ⇒ 标注为空串 ⇒ 结果字符串**逐字符不变**（这是「不回归」的落点）。
     ⚠️ 变的只有**越界处理**：原来由调用层硬拒（``Error: path escapes workspace``），
     现在一律「**允许 + 标注 + 审计**」（见铁律 3）—— 基准本身**一字未改**。
  2. **有 Project ⇒ 默认落 primary**（单文件类 / ``terminal`` 的 workdir），
     **搜索类默认搜全部路径**（多路径 ⇒ 多次子进程 + 合并，见搜索工具）。
  3. **越界 ⇒ 允许 + 标注 + 审计（绝不硬拦）**
     「越界」= 有 Project 时不在项目路径集合内，无 Project 时在工作区基准外。
     两种情况**行为完全一致**：照样执行，只在结果尾部追加 :func:`scope_suffix`
     的标注，并落一条审计（:func:`list_scope_events` 可查）。
     「硬拦会修成干不了活」（§P2 / §十三 核心取舍）。

「当前 Story」从哪来 · Where "current Story" comes from：
  :func:`set_story_id_provider` —— 与 ``story_bind`` / ``story_archive`` 同款的**注入**模式，
  Gateway 启动时把「本会话焦点 Story」的取用方式注进来（见 ``gateway/run_feishu.py``）。
  没有注入时回退环境变量 ``SHEPHERD_STORY_ID``（cron / CLI 场景）。
  **两者都没有 ⇒ 返回 None**（未绑定 ⇒ 走铁律 1）。

边界（不做 · Out of scope，§P5）：
  - 不做项目树 / 权限（不是 GitLab，不做 ACL）
  - **不做路径硬沙箱** —— 见下面「与工具原有沙箱的关系」
  - 不替代 kanban 的 workspace（那是任务执行目录，Project 是业务范围）

与工具原有沙箱的关系 · Relation to the legacy workspace sandbox：
  改动前 ``read_file`` / ``write_file`` 用 ``SHEPHERD_WORKSPACE`` 做**单一路径**沙箱
  （§二「粒度太粗」）。本模块把它的**范围语义升级**为项目路径集合：无 Project ⇒ 基准仍是
  workspace（:meth:`Resolution.allowed_in` 在无 Project 时与改动前**逐字同判** —— 判据不变），
  有 Project ⇒ 基准是项目路径集合；两种情况下**都不做硬沙箱**
  （§P5 明写「不做路径硬沙箱」：默认窄范围 + 越界可见，而不是拒绝执行）。
  §十三 统一后更进一步：**调用层的硬拒已删除**（原 ``read_file`` / ``write_file`` 的
  ``Error: path escapes workspace``）⇒ 「判越界」只留在 :meth:`Resolution.allowed_in`
  与 ``out_of_scope`` 里，「拦截」一环已无 —— 越界只标注 + 审计。
  这不是新增安全边界，而是**把原本已存在的边界升级为非阻断语义** —— 真正兜底的是
  SelfGuard 的保护目录判定（``security/self_guard.py``）与 ``terminal`` 的可审计留痕。
"""

from __future__ import annotations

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
_SCOPE_MARK = "⚠️ 超出项目路径范围 · Out of project scope"

# ── 「当前 Story」注入 · Current-story injection ──────────────────────

_story_id_provider: Optional[Callable[[], Optional[str]]] = None


def set_story_id_provider(provider: Optional[Callable[[], Optional[str]]]) -> None:
    """注入「当前 Story」的取用方式（Gateway 调用）· Inject the current-story getter.

    与 ``story_bind`` / ``story_archive`` 的 ``set_*_callbacks`` 同模式：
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

    形状照抄验收单 §①，供 ``story_view`` 一类展示面直接消费（本卡不改展示面）。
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
    #: 越界的目标（不在作用域基准内）—— **允许执行**，但要标注 + 审计
    #: 有 Project ⇒ 「不在项目路径集合内」；无 Project ⇒ 「在工作区基准外」（§十三）
    out_of_scope: list = field(default_factory=list)
    #: 无 Project 时的**作用域基准**（``SHEPHERD_WORKSPACE`` 解析后的绝对路径）；
    #: 空串 = 没有基准（未绑定且调用方没给工作区锚：``patch`` / ``search_files`` 改动前
    #: 就没有工作区沙箱，语义保持不变）
    scope_root: str = ""
    #: 写了 ``@name`` 但项目里没有这个别名
    unknown_alias: str = ""

    @property
    def target(self) -> str:
        """单文件类的目标路径（``targets[0]``；空 ⇒ 空串）."""
        return self.targets[0] if self.targets else ""

    @property
    def in_scope(self) -> bool:
        """全部目标都在项目范围内（**无 Project ⇒ 恒 True**）· In project scope?"""
        return not self.out_of_scope

    def allowed_in(self, workspace_root: str) -> bool:
        """工具**原有沙箱**判定 · Legacy workspace guard, upgraded.

        - **无 Project** ⇒ 与改动前**逐字同判**：``target.startswith(root)``
          （不是 ``root + "/"`` —— 改动前就是裸 ``startswith``，这里**刻意沿用**，
          保证「零行为变化」可用字符串对照证明）
        - **有 Project** ⇒ ``True``：范围已由调用方显式声明，§P5「不做路径硬沙箱」，
          越界由标注 + 审计承担（不新增拦截）

        ⚠️ §十三 统一后：**本方法不再是闸门**（调用层的 ``Error: path escapes workspace``
        已删除）。它现在的用途是**判据**：:func:`_resolve_without_context` 用同一口径
        （:func:`_legacy_scope_root`）把「工作区之外的路径」记进 ``Resolution.out_of_scope``，
        由 :func:`scope_suffix` 标注 + :func:`_audit_out_of_scope` 留痕。
        判定口径**只有一处**，判据与标注不会漂移。
        """
        if self.context is not None:
            return True
        root = str(Path(workspace_root).resolve())
        return all(t.startswith(root) for t in self.targets)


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
        anchor: 无 Project 时的相对路径锚（``read_file`` / ``write_file`` 传 workspace）。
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
        4. 逐条判越界 ⇒ 记 ``out_of_scope`` + 审计 + 标注（有 Project 判集合；
           无 Project 判 ``anchor`` 那个工作区基准 —— §十三 统一）

    作用域基准（§十三）：**有 Project ⇒ 项目路径集合；无 Project ⇒ 工作区（``anchor``）**。
    两条分支的**越界处理完全一致**：允许执行 + 标注 + 审计，**没有任何硬拒**。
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
    if result.out_of_scope:
        _audit_out_of_scope(result, tool=tool)
    return result


def _resolve_without_context(
    path: Optional[str], *, anchor: Optional[str], resolve: bool
) -> Resolution:
    """未绑定 Project 的分支 —— **改动前行为**（逐字符对齐）+ 统一后的越界标注.

    ``anchor`` 给了 ⇒ ``(anchor / path).resolve()``（read_file / write_file / terminal 原写法）；
    没给 ⇒ ``Path(path).resolve()``（search_files 原写法）或 ``Path(path)``（patch 原写法）。

    作用域基准（§十三）：``anchor`` 就是**未绑定时的基准**（= ``SHEPHERD_WORKSPACE``，
    历史默认值）—— 落在它外面的目标记进 ``out_of_scope``，由调用方 ``annotate()`` 标注。
    ⚠️ 判据与 :meth:`Resolution.allowed_in` **逐字同判**（:func:`_legacy_scope_root`
    用的是同一个 ``Path(root).resolve()`` + 裸 ``startswith``）—— 只判、不拦。
    ``anchor`` 没给（``search_files`` / ``patch`` 改动前本就没有工作区沙箱）⇒ 基准为空，
    与改动前完全一致（不新增标注）。
    """
    raw = (path or "").strip()
    if raw:
        targets = [_join(anchor, raw, resolve)]
    else:
        targets = [_default_target(anchor, resolve)]
    scope_root = _legacy_scope_root(anchor)
    out_of_scope = (
        [t for t in targets if not t.startswith(scope_root)] if scope_root else []
    )
    return Resolution(
        targets=targets,
        context=None,
        omitted=not raw,
        out_of_scope=out_of_scope,
        scope_root=scope_root,
    )


def _legacy_scope_root(anchor: Optional[str]) -> str:
    """未绑定时的作用域基准 · Legacy workspace baseline (resolved absolute path).

    与 :meth:`Resolution.allowed_in` 的算法**逐字相同**（``Path(anchor).resolve()``）：
    「判越界」与「判是否允许」只有一处口径，标注不会漂移。
    空串 = 没有基准（调用方没给工作区锚）。
    """
    if not anchor:
        return ""
    try:
        return str(Path(anchor).resolve())
    except OSError:  # pragma: no cover - resolve 失败（路径非法）⇒ 视为无基准
        return ""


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
      - 越界路径 · **有 Project**（不在项目路径集合内）⇒ 列出路径 + 项目路径集合
      - 越界路径 · **无 Project**（在工作区基准外，§十三 统一）⇒ 列出路径 + 作用域基准
        （两种情况**都**带「已照常执行（允许越界，不拦截）」—— 行为一致，措辞一致）
      - 未知别名 ⇒ 列出可用别名
      - 别名命中 ⇒ 一行说明（正向对照：让 ``@flow/...`` 的解析结果可见）
    """
    if res.context is None and not res.out_of_scope:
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
    if res.out_of_scope:
        if res.context is not None:
            # 有 Project：措辞与 §P2 原样一致（不动既有输出，只加未绑定那一支）
            lines.append(
                f"{_SCOPE_MARK}: {', '.join(res.out_of_scope)}"
                f"  (项目 · project={res.context.project_name})"
            )
            roots = ", ".join(
                (f"{p.name}={p.path}" if p.name else p.path) for p in res.context.paths
            )
            lines.append(f"   项目路径 · project paths: {roots or '（无 · none）'}")
        else:
            # 无 Project：基准 = workspace（§十三 统一后同样「允许 + 标注 + 审计」）
            lines.append(
                f"{_SCOPE_MARK}: {', '.join(res.out_of_scope)}"
                f"  (作用域基准 · baseline={res.scope_root or '（未知 · unknown）'})"
            )
            lines.append(
                "   未绑定 Project ⇒ 作用域基准 = SHEPHERD_WORKSPACE（历史默认值）· "
                "no Project bound ⇒ legacy workspace default"
            )
        lines.append("   ⚠️ 已照常执行（允许越界，不拦截）· executed anyway (not blocked)")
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
            story_id     TEXT NOT NULL DEFAULT '',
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


def _audit_out_of_scope(res: Resolution, *, tool: str) -> None:
    """越界留痕：**日志 + 审计库**双通道（都失败也不影响工具执行）.

    「落一条审计（可观测）」（§P2）：日志给运维在网关 journal 里看，
    审计库给 ``list_scope_events`` / SQL 查询看（跨进程、可持久）。

    §十三 统一后**两支都留痕**：有 Project ⇒ 记项目/Story；无 Project（工作区基准外）
    ⇒ ``project_id`` / ``project_name`` 留空，``story_id`` 记当前 Story（可能为空）。
    """
    ctx = res.context
    project_id = ctx.project_id if ctx is not None else ""
    project_name = ctx.project_name if ctx is not None else ""
    bound_story = ctx.binding.story_id if (ctx is not None and ctx.binding) else ""
    story_id = bound_story or current_story_id()
    for target in res.out_of_scope:
        logger.warning(
            "project_context: %s 访问越界路径 · out of project scope: %s "
            "(project=%s, story=%s, baseline=%s)",
            tool or "?",
            target,
            project_name or "（无 · none）",
            story_id or "（无 · none）",
            res.scope_root or "（无 · none）",
        )
    try:
        db_path = audit_db_path()
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            _ensure_scope_schema(conn)
            conn.executemany(
                "INSERT INTO project_scope_events "
                "(tool_name, story_id, project_id, project_name, path, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        tool or "",
                        story_id,
                        project_id,
                        project_name,
                        target[:2000],
                        "out_of_scope",
                        time.time(),
                    )
                    for target in res.out_of_scope
                ],
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 审计失败绝不阻断工具
        logger.warning("project_context: scope audit write failed: %s", exc)


def list_scope_events(limit: int = 50) -> list:
    """最近的越界事件（**最新在前**）· Recent out-of-scope events, newest first.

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
    except Exception as exc:  # noqa: BLE001 - 查询失败 = 没有事件，不是错误
        logger.warning("project_context: scope audit read failed: %s", exc)
        return []
    return [dict(r) for r in rows]
