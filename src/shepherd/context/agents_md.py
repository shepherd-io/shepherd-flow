"""团队规范加载器 · Instance / Profile / Repo / Project ``AGENTS.md`` loader.

五份文件，从宽到窄 · Five files, broadest to narrowest:

  1. **instance** — ``$SHEPHERD_HOME/AGENTS.md``            本实例所有智能体都遵守
  2. **profile**  — ``$SHEPHERD_HOME/profiles/<id>/AGENTS.md`` 这个智能体的专属规范
  3. **repo**     — ``<工程路径>/AGENTS.md``（``repo_paths``，primary 在前）
  4. **nested**   — ``<工程路径>/<子目录>/…/AGENTS.md``（BFS、深度 ≤3、目录 ≤200）
  5. **project**  — ``$SHEPHERD_HOME/projects/<id>/AGENTS.md`` 这个项目的专属规范

读取顺序（= 输出顺序，由宽到窄）固定为 instance → profile → repo → nested → project；
优先级是**两档**（design §五）：**管理员层**（instance / profile / project）高于**仓库层**
（repo / nested），同层内越靠后越具体（管理员层 project > profile > instance；仓库层目录越深
越具体 nested > repo）。注入文案（:data:`_ORDER_NOTE`）明写这两条，与
``gateway/tool_use_enforcer.py`` 的冲突顺序句同口径。

规则 · Rules:

- **缺失 / 非普通文件 / 读失败 ⇒ 跳过并继续**（一份坏文件不该让整个上下文构建失败）；
  读失败打一条 ``logger.warning``，**不打文件内容**。
- **空白文件跳过**：不产生空标题。
- **不缓存**：每次 build 现读，文件改动下一轮生效（用户明确要求的语义）。
- **单文件 64 KiB / 总注入 128 KiB**：单份超出截断并追加 ``…（已截断，原文 N 字节）``；
  **分配顺序 ≠ 读序**（design §八）：先读所有候选各一次，再按优先级从高到低发配额
  ``project → profile → instance → nested（深层先）→ repo 根（primary 在前）``；
  剩余不够整份时把该份截断并附 ``…（已截断：总注入上限 128 KiB）``，配额随之耗尽，
  更低优先级的候选整份跳过并进「未注入」清单（最多列 8 条，超出写 ``…等 N 份``）；
  输出仍按读序 instance → profile → repo → nested → project。
  同一棵树连读两轮 ⇒ 逐字节相同（分配/排序都是确定的，不写时间戳/文件大小）。
- **只认大写 ``AGENTS.md``**：不做 ``agents.md`` 小写兜底 —— 小写同名文件可能是
  私有笔记，静默当成团队规范会误导所有智能体。
- **非法 id 跳过该层**：``profile_id`` / ``project_id`` 先过路径段校验（空串 / ``.`` /
  ``..`` / 含 ``/`` ``\\`` 或 NUL ⇒ 拼不出目录之外的路径），非法 ⇒ 该层跳过 +
  ``logger.warning``（与 ``flow/projects.get_project_home`` 同一套判据）。
- **内容即信任**：与 SOUL 同级（本地管理员写的）。本模块**不解析、不执行**，
  也不把内容当成工具指令 —— 它只是被注入的文本。

仓库根层（``repo``，design §3.2）：对 ``repo_paths`` 的每条工程路径只读
``<path>/AGENTS.md`` 这一层（不向上找 ``.git``；向下由嵌套层做有界扫描）；候选必须是
**绝对路径 + 存在的目录**，文件必须是 ``os.lstat`` 的**普通文件**且 ``realpath`` 仍在
工程路径之内；每项目最多发现 ``REPO_MAX_ROOTS`` 条工程路径，超出部分记入未注入清单
（不静默丢弃，页脚声明发现上限）。仓库层（含嵌套层）只在 ``project_id`` 合法非空时读取。

嵌套层（``nested``，design §3.3）：对每条**已接受**的工程路径做有界 BFS —— 相对根
最多下探 :data:`NESTED_MAX_DEPTH` 层、最多检查 :data:`NESTED_MAX_DIRS` 个目录；每层按名字
排序（读序 = 浅→深、同层相对路径字典序）；不进入符号链接目录、跳过隐藏目录与噪音目录
（``node_modules`` / ``__pycache__`` / ``dist`` / ``build`` / ``target`` / ``coverage``）；
候选文件 ``os.lstat`` 必须是普通文件且 ``realpath`` 落在工程路径之内；标签
``nested:<AGENTS.md 绝对路径>``。发现上限触发时在页脚声明（与外层未注入清单同一格式）。

Design: docs/design/agents-md.md
"""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Sequence
from typing import NamedTuple

from ..paths import (
    get_instance_agents_path,
    get_profile_agents_path,
    get_project_agents_path,
)

logger = logging.getLogger("shepherd.context.agents_md")

#: 单份文件正文上限 · Per-file body cap (64 KiB).
MAX_FILE_BYTES = 64 * 1024

#: 一次注入的总上限 · Total injection cap (128 KiB).
MAX_TOTAL_BYTES = 128 * 1024

#: 每项目最多发现的工程路径数（硬上限，不是配置项）· Max repo roots per project (design §3.2).
REPO_MAX_ROOTS = 8

#: 嵌套下探深度上限：相对工程路径的目录层数（根自身是 repo 层，不算）· Max nested depth.
NESTED_MAX_DEPTH = 3

#: 每个工程路径的嵌套扫描目录数上限（含工程路径根目录）· Max dirs scanned per repo root.
NESTED_MAX_DIRS = 200

#: 嵌套扫描跳过的噪音目录（隐藏目录另按 ``.`` 前缀跳过）· Nested scan skip names.
_NESTED_SKIP_DIRS = frozenset(
    {"node_modules", "__pycache__", "dist", "build", "target", "coverage"}
)

#: 「未注入」清单最多列出的标签数；超出写 ``…等 N 份``（design §八.4）。
MAX_UNINJECTED_LISTED = 8

#: 顶层说明：两档优先级 · Preamble — two-tier precedence (design §五).
#: 顺序由宽到窄，但**冲突判定看档位**：管理员层（instance / profile / project）高于
#: 仓库层（repo / nested）；同层内越靠后越具体（与 ``tool_use_enforcer`` 的冲突句同口径）。
_ORDER_NOTE = (
    "> 以下是本实例加载的团队规范（`AGENTS.md`）。顺序由宽到窄："
    "instance → profile → repo → nested → project。\n"
    "> **管理员层**（instance / profile / project）由本实例管理员撰写，"
    "优先级高于**仓库层**（repo / nested，内容随仓库走）。\n"
    "> 同层内越靠后越具体，冲突时以靠后者为准："
    "管理员层 project > profile > instance；仓库层目录越深越具体（nested > repo）。\n"
)

#: 总量吃满时的截断标记 · Marker when the total cap cuts a section short.
_TOTAL_CUT_MARKER = f"\n\n…（已截断：总注入上限 {MAX_TOTAL_BYTES // 1024} KiB）"

#: 配额分配档位（design §八）：project → profile → instance → nested（深层先）→ repo 根。
#: 同一档内保持读序（稳定排序）：nested 同深度按读序、repo 根 primary 在前。
_TIER_PROJECT = 0
_TIER_PROFILE = 1
_TIER_INSTANCE = 2
_TIER_NESTED = 3
_TIER_REPO = 4


def _format_uninjected(labels: Sequence[str]) -> str:
    """未注入清单文案：最多列 :data:`MAX_UNINJECTED_LISTED` 条，超出写 ``…等 N 份``.

    *N* 是**全部**未注入份数（不是只算超出部分）—— 页脚一眼看全规模。
    """
    items = [str(label) for label in labels]
    if len(items) <= MAX_UNINJECTED_LISTED:
        return "、".join(items)
    shown = "、".join(items[:MAX_UNINJECTED_LISTED])
    return f"{shown}…等 {len(items)} 份"


def _truncate_to_bytes(text: str, limit: int) -> tuple[str, bool]:
    """把 *text* 截到 UTF-8 字节数 ≤ *limit*，不切碎多字节字符。

    返回 ``(截断后文本, 是否发生截断)``。
    """
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text, False
    # errors="ignore" 只丢掉被切断的尾部残字节，正常 UTF-8 文本不会因此失真。
    return raw[:limit].decode("utf-8", errors="ignore"), True


def _read_one(path: str, label: str) -> str:
    """读取一份 AGENTS.md，返回**正文**；不可用则返回空串（跳过并继续）。

    *label* 只用于日志/注入标题（``instance`` / ``profile:<id>`` / ``project:<id>``）。
    """
    if not os.path.isfile(path):
        # 文件不存在 / 是目录 / 是断链 —— 三种情况一律静默跳过：没有团队规范是常态。
        return ""

    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            raw = fh.read(MAX_FILE_BYTES + 1)
    except OSError as exc:  # 权限 / IO / 竞态删除
        logger.warning("AGENTS.md read failed (%s, %s): %s", label, path, exc)
        return ""

    truncated = len(raw) > MAX_FILE_BYTES or size > MAX_FILE_BYTES
    body = raw[:MAX_FILE_BYTES].decode("utf-8", errors="replace")
    if not body.strip():
        # 空白文件：不产生空标题，也不占总量配额。
        return ""

    if truncated:
        body = body.rstrip() + f"\n\n…（已截断，原文 {size} 字节）"
        logger.info("AGENTS.md truncated (%s): %d bytes > %d", label, size, MAX_FILE_BYTES)
    return body


class _Candidate(NamedTuple):
    """一份候选规范 · One candidate file before reading.

    ``root_real`` 非空 ⇒ 仓库层（``repo`` / ``nested``）候选：读取前还要过
    「``os.lstat`` 普通文件」+「``realpath`` 仍在工程路径之内」两道检查（design §七）。
    固定路径层（instance / profile / project）留空串。
    """

    label: str
    path: str
    root_real: str = ""
    #: 嵌套层候选的相对目录深度（1..NESTED_MAX_DEPTH）；其余层为 0。
    #: 预算分配时 nested 档**深层先**（design §八），输出仍按读序（浅→深）。
    depth: int = 0


def _is_regular_file(path: str) -> bool:
    """``os.lstat`` 判定为**普通文件**（符号链接 / 目录 / FIFO 一律 False）。

    ``os.path.isfile`` 会跟随符号链接 —— 仓库里一个指向仓库外的软链
    ``AGENTS.md`` 就能把凭据文件读进提示，所以仓库层必须用 ``lstat``。
    """
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:  # 不存在 / 权限 / 竞态删除
        return False


def _is_within(root_real: str, target_real: str) -> bool:
    """``target_real`` 是否落在 ``root_real`` 之内（纵深防御，design §七.3）。

    ``os.path.commonpath`` 按路径段比较 —— 同名前缀的兄弟目录（``/srv/app2``
    对 ``/srv/app``）**不算**在内。
    """
    try:
        return os.path.commonpath([root_real, target_real]) == root_real
    except ValueError:  # 跨盘符 / 绝对与相对混用
        return False


def _discover_repo_candidates(
    repo_paths: Sequence[str],
) -> tuple[list[_Candidate], list[str]]:
    """从 ``repo_paths`` 发现仓库根层候选 ``<path>/AGENTS.md``（design §3.2）。

    返回 ``(候选列表, 未注入标签列表)``：

    - **只读路径本身那一层**：不向上找 ``.git``、不读父目录、不向下扫（向下属于 M3 嵌套层）。
    - 只认**绝对路径 + 存在的目录**；空串 / 相对路径 / 不存在 / 是文件 ⇒ 跳过并 ``logger.debug``。
    - 顺序 = ``repo_paths`` 传入顺序（``project_paths``，primary 在前）。
    - 每个项目最多发现 :data:`REPO_MAX_ROOTS` 条**有效工程路径**；超出部分记入
      「未注入」清单（``repo:<路径>``）并 ``logger.info`` —— 不静默丢弃。
      发现上限声明页脚由 0.8.0 M3 / M4 统一渲染；本步先把清单交还给调用方。

    本函数不抛异常、不创建任何目录或文件。
    """
    candidates: list[_Candidate] = []
    overflow: list[str] = []
    discovered = 0
    for raw in repo_paths or ():
        raw_path = str(raw or "")
        if not raw_path or not os.path.isabs(raw_path):
            logger.debug("AGENTS.md: 跳过非绝对工程路径: %r", raw)
            continue
        path = os.path.normpath(raw_path)
        if not os.path.isdir(path):
            logger.debug("AGENTS.md: 跳过不存在或非目录的工程路径: %s", path)
            continue
        label = f"repo:{path}"
        if discovered >= REPO_MAX_ROOTS:
            overflow.append(label)
            logger.info(
                "AGENTS.md repo roots cap reached (%d), not injected (%s)", REPO_MAX_ROOTS, label
            )
            continue
        discovered += 1
        candidates.append(
            _Candidate(
                label=label,
                path=os.path.join(path, "AGENTS.md"),
                root_real=os.path.realpath(path),
            )
        )
    if overflow:
        logger.info(
            "AGENTS.md repo roots cap reached (%d): %d path(s) not injected",
            REPO_MAX_ROOTS,
            len(overflow),
        )
    return candidates, overflow


def _discover_nested(root: str) -> tuple[list[_Candidate], list[str]]:
    """在 ``root``（一条已接受的工程路径）之下有界发现嵌套层候选（design §3.3）。

    返回 ``(候选列表, 未注入标签列表)``：

    - **BFS，逐层按相对路径字典序**：读序 = (相对深度升序, 相对路径字典序) ——
      浅的在前、深的在后（越靠后越具体）。根自身那一层是 ``repo``（③），不重复算；
      ``root/<d>/AGENTS.md`` = 1 层，最多下探 :data:`NESTED_MAX_DEPTH` 层。
    - **每个工程路径最多检查 :data:`NESTED_MAX_DIRS` 个目录**（含根目录）；到顶即停，
      并把该根记为 ``nested:<root>`` 进未注入清单（页脚会声明，不静默丢失）。
    - **不进入符号链接目录**（``DirEntry.is_dir(follow_symlinks=False)``）；跳过任何
      ``.`` 开头的目录（``.git`` / ``.venv`` / ``.github`` …）与 :data:`_NESTED_SKIP_DIRS`。
    - **文件判定**：``os.lstat`` 为普通文件才成为候选（符号链接 / 同名目录 / FIFO
      跳过并 ``logger.debug``）；候选或子目录的 ``realpath`` 必须仍落在该工程路径的
      ``realpath`` 之内（纵深防御）。
    - 标签 ``nested:<AGENTS.md 绝对路径>``。

    本函数不抛异常、不创建任何目录或文件，也不读取文件内容（读在后续统一进行）。
    """
    raw_path = str(root or "")
    if not raw_path or not os.path.isabs(raw_path):
        logger.debug("AGENTS.md: 跳过非绝对嵌套根路径: %r", root)
        return [], []
    root_path = os.path.normpath(raw_path)
    if not os.path.isdir(root_path):
        logger.debug("AGENTS.md: 跳过不存在或非目录的嵌套根路径: %s", root_path)
        return [], []
    root_real = os.path.realpath(root_path)

    candidates: list[_Candidate] = []
    checked = 0
    truncated = False
    frontier: list[tuple[str, str]] = [(root_path, "")]
    depth = 0
    while frontier and depth <= NESTED_MAX_DEPTH:
        next_frontier: list[tuple[str, str]] = []
        for dir_path, rel_dir in sorted(frontier, key=lambda item: item[1]):
            if checked >= NESTED_MAX_DIRS:
                truncated = True
                break
            checked += 1
            if depth:
                candidate_path = os.path.join(dir_path, "AGENTS.md")
                if os.path.lexists(candidate_path):
                    if not _is_regular_file(candidate_path):
                        logger.debug(
                            "AGENTS.md: 嵌套候选不是普通文件，跳过 (%s)", candidate_path
                        )
                    elif not _is_within(root_real, os.path.realpath(candidate_path)):
                        logger.debug(
                            "AGENTS.md: 嵌套候选越出工程路径，跳过 (%s)", candidate_path
                        )
                    else:
                        candidates.append(
                            _Candidate(
                                label=f"nested:{candidate_path}",
                                path=candidate_path,
                                root_real=root_real,
                                depth=depth,
                            )
                        )
            if depth >= NESTED_MAX_DEPTH:
                continue
            try:
                with os.scandir(dir_path) as iterator:
                    entries = sorted(iterator, key=lambda entry: entry.name)
                    for entry in entries:
                        name = entry.name
                        child_path = os.path.join(dir_path, name)
                        try:
                            if entry.is_symlink():
                                logger.debug(
                                    "AGENTS.md: 不进入符号链接目录，跳过 (%s)", child_path
                                )
                                continue
                            if not entry.is_dir(follow_symlinks=False):
                                continue
                        except OSError:  # 竞态删除 / 权限
                            continue
                        if name.startswith(".") or name in _NESTED_SKIP_DIRS:
                            continue
                        if not _is_within(root_real, os.path.realpath(child_path)):
                            logger.debug(
                                "AGENTS.md: 嵌套目录越出工程路径，跳过 (%s)", child_path
                            )
                            continue
                        rel = f"{rel_dir}/{name}" if rel_dir else name
                        next_frontier.append((child_path, rel))
            except OSError as exc:  # 权限 / 竞态删除
                logger.debug("AGENTS.md: 嵌套目录扫描失败 (%s): %s", dir_path, exc)
        if truncated:
            break
        frontier = next_frontier
        depth += 1

    overflow: list[str] = []
    if truncated:
        overflow.append(f"nested:{root_path}")
        logger.info(
            "AGENTS.md nested scan cap reached (%d dirs) at %s: remaining dirs not scanned",
            NESTED_MAX_DIRS,
            root_path,
        )
    return candidates, overflow


def _read_candidate(candidate: _Candidate) -> str:
    """读取一份候选：仓库层先过「普通文件 + realpath 含于工程路径」两道关。"""
    if candidate.root_real:
        if not _is_regular_file(candidate.path):
            logger.debug(
                "AGENTS.md: 仓库层候选不是普通文件，跳过 (%s, %s)",
                candidate.label,
                candidate.path,
            )
            return ""
        if not _is_within(candidate.root_real, os.path.realpath(candidate.path)):
            logger.debug(
                "AGENTS.md: 仓库层候选越出工程路径，跳过 (%s, %s)",
                candidate.label,
                candidate.path,
            )
            return ""
    return _read_one(candidate.path, candidate.label)


def _is_safe_scope_id(value: object) -> bool:
    """``profile_id`` / ``project_id`` 能否安全拼进 ``$SHEPHERD_HOME`` 下的路径。

    判据与 :func:`shepherd.flow.projects.get_project_home` 同款（**同一套**，
    不另立规矩）：空串 / ``.`` / ``..`` / 含 ``/`` ``\\`` 或 NUL ⇒ 非法
    （``..`` 能拼出 ``projects/`` 之外的路径，例如 ``projects/../AGENTS.md``
    正好是实例级那份文件 —— 同一份文件被当成项目规范读第二遍）。
    """
    raw = str(value or "")
    if raw in ("", ".", ".."):
        return False
    if "/" in raw or "\\" in raw or "\x00" in raw:
        return False
    return not (os.sep in raw or (os.altsep and os.altsep in raw))


def _allocation_key(candidate: _Candidate) -> tuple[int, int]:
    """预算分配键（design §八）：档位升序，nested 档内深度降序（深层先）.

    只对**已读到正文**的候选排序；``sorted`` 稳定 ⇒ 同档同深度保持读序
    （nested 同深度按工程路径顺序 + 相对路径字典序；repo 根 primary 在前）。
    """
    label = candidate.label
    if label.startswith("project:"):
        return (_TIER_PROJECT, 0)
    if label.startswith("profile:"):
        return (_TIER_PROFILE, 0)
    if label == "instance":
        return (_TIER_INSTANCE, 0)
    if label.startswith("nested:"):
        return (_TIER_NESTED, -candidate.depth)
    return (_TIER_REPO, 0)


def load_agents_md(
    profile_id: str,
    project_id: str = "",
    *,
    repo_paths: Sequence[str] = (),
) -> str:
    """按 instance → profile → repo → nested → project 顺序**输出**团队规范文本。

    优先级是两档（design §五）：管理员层（instance / profile / project）高于仓库层
    （repo / nested），同层内越靠后越具体。**预算分配顺序 ≠ 读序**（design §八）：
    先读所有候选各一次，再按 ``project → profile → instance → nested（深层先）→
    repo 根（primary 在前）`` 从高到低发配额；输出仍按读序（由宽到窄）。

    Args:
        profile_id: 当前 profile（取 ``profiles/<id>/AGENTS.md``）。
        project_id: 当前项目（取 ``projects/<id>/AGENTS.md``）；空串 ⇒ 不读项目级，
            也不读仓库层（仓库层只在项目上下文里成立，design §六）。
        repo_paths: 项目的工程路径（``project_paths``，primary 在前）。每条
            ``<path>/AGENTS.md`` 作为 ``repo:<绝对路径>`` 候选（design §3.2）；其子树里的
            ``AGENTS.md`` 由 :func:`_discover_nested` 有界发现，标签
            ``nested:<AGENTS.md 绝对路径>``（design §3.3）。只认绝对路径 + 存在的目录，
            每项目最多 :data:`REPO_MAX_ROOTS` 条。

    Returns:
        可直接塞进 system prompt 的文本；一份文件都不可用时返回 **空串**
        （调用方据此做到「一个字节都不加」）。

    本函数**不抛异常**：任何一份文件的读取问题都只影响那一份。
    路径全部来自 :mod:`shepherd.paths`，跟随 ``SHEPHERD_HOME`` 走。

    ``profile_id`` / ``project_id`` 非法（见 :func:`_is_safe_scope_id`）⇒ **该层跳过**
    并 ``logger.warning`` —— 不抛异常、不读层外路径、**不打文件内容**。
    非法 ``project_id`` 同时意味着「没有项目上下文」⇒ 仓库层也不读。
    """
    candidates: list[_Candidate] = [
        _Candidate("instance", get_instance_agents_path()),
    ]
    discovery_overflow: list[str] = []
    if profile_id:
        if _is_safe_scope_id(profile_id):
            candidates.append(
                _Candidate(f"profile:{profile_id}", get_profile_agents_path(profile_id))
            )
        else:
            logger.warning("AGENTS.md: 非法 profile_id，跳过 profile 层: %r", profile_id)
    if project_id:
        if _is_safe_scope_id(project_id):
            # ③ repo：只在项目上下文里成立（§六）。
            repo_candidates, repo_overflow = _discover_repo_candidates(repo_paths)
            candidates.extend(repo_candidates)
            discovery_overflow.extend(repo_overflow)
            # ④ nested：只对已接受的工程路径做有界 BFS，标签 nested:<绝对路径>。
            for repo_candidate in repo_candidates:
                nested_candidates, nested_overflow = _discover_nested(
                    os.path.dirname(repo_candidate.path)
                )
                candidates.extend(nested_candidates)
                discovery_overflow.extend(nested_overflow)
            candidates.append(
                _Candidate(f"project:{project_id}", get_project_agents_path(project_id))
            )
        else:
            logger.warning("AGENTS.md: 非法 project_id，跳过 project 层: %r", project_id)
    else:
        # 没有项目上下文 ⇒ 仓库层（含嵌套层）同样不成立；repo_paths 明确忽略（design §六）。
        _ = repo_paths

    # 1) 读：所有候选各读一次（design §八.1）。读序 = 最终输出序（由宽到窄）。
    loaded: list[tuple[_Candidate, str]] = []
    for candidate in candidates:
        body = _read_candidate(candidate)
        if body:
            loaded.append((candidate, body))
    if not loaded:
        return ""

    # 2) 分配：预算从高优先级往低发（design §八.2）：project → profile → instance →
    #    nested（深层先）→ repo 根（primary 在前）。前言先扣。
    budget = MAX_TOTAL_BYTES - len(_ORDER_NOTE.encode("utf-8"))
    marker_cost = len(_TOTAL_CUT_MARKER.encode("utf-8"))
    used = 0
    exhausted = False
    sections_by_index: dict[int, str] = {}
    skipped: list[str] = []

    allocation_order = sorted(
        range(len(loaded)), key=lambda i: _allocation_key(loaded[i][0])
    )
    for index in allocation_order:
        candidate, body = loaded[index]
        label = candidate.label
        if exhausted:
            # 配额已耗尽：更低优先级的候选整份跳过，但要**说出来**（静默丢失比截断更糟）。
            skipped.append(label)
            logger.info("AGENTS.md injection cap exhausted, skipping (%s)", label)
            continue

        heading = f"## 团队规范 · AGENTS.md（{label}）\n"
        # 标题 + 空行 + 正文之间用 "\n\n"，section 之间也留一个空行。
        head_cost = len(heading.encode("utf-8")) + 2
        remaining = budget - used - head_cost - marker_cost
        if remaining <= 0:
            skipped.append(label)
            logger.info("AGENTS.md injection cap reached, skipping (%s)", label)
            continue

        body_alloc, cut = _truncate_to_bytes(body, remaining)
        if cut:
            # 剩余不够整份 ⇒ 截断到剩余额度并附标记；配额随之耗尽。
            body_alloc = body_alloc.rstrip() + _TOTAL_CUT_MARKER
            exhausted = True
            logger.info("AGENTS.md truncated by total cap (%s)", label)

        section = f"{heading}\n{body_alloc}"
        sections_by_index[index] = section
        used += len(section.encode("utf-8")) + 2  # +2 给 section 之间的空行

    # 3) 输出：按读序（instance → profile → repo → nested → project）排回原顺序。
    sections = [sections_by_index[i] for i in range(len(loaded)) if i in sections_by_index]

    if sections and discovery_overflow:
        sections.append(
            f"> ⚠️ 团队规范发现上限（每项目 ≤{REPO_MAX_ROOTS} 个仓库路径 / "
            f"嵌套深度 ≤{NESTED_MAX_DEPTH} 层 / ≤{NESTED_MAX_DIRS} 目录）："
            f"以下文件未注入：{_format_uninjected(discovery_overflow)}"
        )

    if skipped:
        sections.append(
            f"> ⚠️ 团队规范总注入已达 {MAX_TOTAL_BYTES // 1024} KiB 上限，"
            f"以下文件未注入：{_format_uninjected(skipped)}"
        )

    if not sections:
        return ""

    return _ORDER_NOTE + "\n" + "\n\n".join(sections) + "\n"
