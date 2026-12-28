"""团队规范加载器 · Instance / Profile / Project ``AGENTS.md`` loader.

三份文件，从宽到窄 · Three files, broadest to narrowest:

  1. **instance** — ``$SHEPHERD_HOME/AGENTS.md``            本实例所有智能体都遵守
  2. **profile**  — ``$SHEPHERD_HOME/profiles/<id>/AGENTS.md`` 这个智能体的专属规范
  3. **project**  — ``$SHEPHERD_HOME/projects/<id>/AGENTS.md`` 这个项目的专属规范

读取顺序固定为 instance → profile → project；注入文案里明写「越靠后越具体，
冲突时以靠后者为准」—— 顺序本身就是优先级，不需要另设权重表。

规则 · Rules:

- **缺失 / 非普通文件 / 读失败 ⇒ 跳过并继续**（一份坏文件不该让整个上下文构建失败）；
  读失败打一条 ``logger.warning``，**不打文件内容**。
- **空白文件跳过**：不产生空标题。
- **不缓存**：每次 build 现读，文件改动下一轮生效（用户明确要求的语义）。
- **单文件 64 KiB / 总注入 128 KiB**：超出截断并追加 ``…（已截断，原文 N 字节）``；
  总量按 instance → profile → project 的顺序吃满为止。
- **只认大写 ``AGENTS.md``**：不做 ``agents.md`` 小写兜底 —— 小写同名文件可能是
  私有笔记，静默当成团队规范会误导所有智能体。
- **非法 id 跳过该层**：``profile_id`` / ``project_id`` 先过路径段校验（空串 / ``.`` /
  ``..`` / 含 ``/`` ``\\`` 或 NUL ⇒ 拼不出目录之外的路径），非法 ⇒ 该层跳过 +
  ``logger.warning``（与 ``flow/projects.get_project_home`` 同一套判据）。
- **内容即信任**：与 SOUL 同级（本地管理员写的）。本模块**不解析、不执行**，
  也不把内容当成工具指令 —— 它只是被注入的文本。

仓库层（``repo`` / ``nested``）的候选发现（``repo_paths`` → ``<path>/AGENTS.md``）
在 0.8.0 M2 / M3 落地；本步（M1）先接住 ``repo_paths`` 参数，输出与 0.7.x 逐字一致。

Design: docs/design/agents-md.md
"""

from __future__ import annotations

import logging
import os
from typing import Sequence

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

#: 顶层说明：顺序即优先级 · Preamble — order *is* the priority.
_ORDER_NOTE = (
    "> 以下是本实例加载的团队规范（`AGENTS.md`）。顺序由宽到窄："
    "instance → profile → project；**越靠后越具体，冲突时以靠后者为准**。\n"
)

#: 总量吃满时的截断标记 · Marker when the total cap cuts a section short.
_TOTAL_CUT_MARKER = f"\n\n…（已截断：总注入上限 {MAX_TOTAL_BYTES // 1024} KiB）"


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
    if os.sep in raw or (os.altsep and os.altsep in raw):
        return False
    return True


def load_agents_md(
    profile_id: str,
    project_id: str = "",
    *,
    repo_paths: Sequence[str] = (),
) -> str:
    """按 instance → profile → project 顺序装配团队规范文本。

    Args:
        profile_id: 当前 profile（取 ``profiles/<id>/AGENTS.md``）。
        project_id: 当前项目（取 ``projects/<id>/AGENTS.md``）；空串 ⇒ 不读项目级。
        repo_paths: 项目的工程路径（``project_paths``，primary 在前）。
            **M1 只收下参数**：仓库层候选 ``<path>/AGENTS.md`` 在 0.8.0 M2 落地，
            本步任何取值都不改变输出；``project_id`` 为空时本来也没有仓库层。

    Returns:
        可直接塞进 system prompt 的文本；一份文件都不可用时返回 **空串**
        （调用方据此做到「一个字节都不加」）。

    本函数**不抛异常**：任何一份文件的读取问题都只影响那一份。
    路径全部来自 :mod:`shepherd.paths`，跟随 ``SHEPHERD_HOME`` 走。

    ``profile_id`` / ``project_id`` 非法（见 :func:`_is_safe_scope_id`）⇒ **该层跳过**
    并 ``logger.warning`` —— 不抛异常、不读层外路径、**不打文件内容**。
    """
    # 仓库层候选（③ repo / ④ nested）由 0.8.0 M2 / M3 落地：M1 只收下参数，输出不变。
    _ = repo_paths

    candidates: list[tuple[str, str]] = [
        ("instance", get_instance_agents_path()),
    ]
    if profile_id:
        if _is_safe_scope_id(profile_id):
            candidates.append((f"profile:{profile_id}", get_profile_agents_path(profile_id)))
        else:
            logger.warning("AGENTS.md: 非法 profile_id，跳过 profile 层: %r", profile_id)
    if project_id:
        if _is_safe_scope_id(project_id):
            candidates.append((f"project:{project_id}", get_project_agents_path(project_id)))
        else:
            logger.warning("AGENTS.md: 非法 project_id，跳过 project 层: %r", project_id)

    sections: list[str] = []
    skipped: list[str] = []
    used = 0  # 已用字节（含标题与分隔），按顺序吃总量配额
    budget = MAX_TOTAL_BYTES - len(_ORDER_NOTE.encode("utf-8"))
    marker_cost = len(_TOTAL_CUT_MARKER.encode("utf-8"))

    for label, path in candidates:
        body = _read_one(path, label)
        if not body:
            continue

        heading = f"## 团队规范 · AGENTS.md（{label}）\n"
        # 标题 + 空行 + 正文之间用 "\n\n"，section 之间也留一个空行。
        head_cost = len(heading.encode("utf-8")) + 2
        remaining = budget - used - head_cost - marker_cost
        if remaining <= 0:
            # 配额已吃满：后面的文件一份都不注入，但要**说出来**（静默丢失比截断更糟）。
            skipped.append(label)
            logger.info("AGENTS.md injection cap reached, skipping (%s)", label)
            continue

        body, cut = _truncate_to_bytes(body, remaining)
        if cut:
            body = body.rstrip() + _TOTAL_CUT_MARKER
            logger.info("AGENTS.md truncated by total cap (%s)", label)

        section = f"{heading}\n{body}"
        sections.append(section)
        used += len(section.encode("utf-8")) + 2  # +2 给 section 之间的空行

    if skipped:
        sections.append(
            f"> ⚠️ 团队规范总注入已达 {MAX_TOTAL_BYTES // 1024} KiB 上限，"
            f"以下文件未注入：{'、'.join(skipped)}"
        )

    if not sections:
        return ""

    return _ORDER_NOTE + "\n" + "\n\n".join(sections) + "\n"
