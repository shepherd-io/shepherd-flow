"""``shepherd profile registry rebuild`` —— 派生索引的重建命令.

口径（``docs/design/profile-registry.md`` §4.4）：

- **真源是 ``profiles/<id>/profile.yaml``**，``memory.db::profile_registry`` 只是**派生
  索引**。rebuild 的方向只有一个：文件 → 索引（不「合并」旧行、不保留旧值）。
- **``--dry-run`` 是缺省**：只读、零写入（不建库、不建表、不写一字节），打印
  ``insert/update/delete/capability_purge`` 与逐条 id；``unreadable`` 非空照样列出并
  **exit 2**。
- **``--apply``** 是唯一写手：``derive`` → 归档快照 → 单事务（先删 ``capability_matrix``
  的孤儿行，再删 ``profile_registry`` 的孤儿行，再逐行 upsert）→ COMMIT。任何一步失败都
  **不落盘**（归档写不了 / ``memory.db`` 未初始化 / 拿不到写锁 ⇒ exit 2）。
- **不建库、不建表**：建表是迁移 006 的事，rebuild 不兼职迁移；不碰其它表。
- **不删旧文件**：``$SHEPHERD_HOME/registry.db`` 等退役文件的清理是显式步骤（工具不代劳）；
  ``--apply`` 发现它们还在时打一条退役提示（行数 / 归档快照 / 待确认的 ``rm -f`` 命令，§7.4）。

本模块只负责**命令面**（参数 → 调用 :mod:`shepherd.profile_index` → 渲染）；投影 /
比对 / 落盘的唯一实现都在 :mod:`shepherd.profile_index`。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .. import profile_files as fs
from .. import profile_index

EXIT_OK = 0
EXIT_BAD = 2


def _print_plan(result: profile_index.RebuildResult, home: str) -> None:
    """``--dry-run`` 的计划输出 · Render the plan (no writes)."""
    plan = result.plan
    print(
        f"profile registry rebuild --dry-run（只读 · 不写入）—— {os.path.expanduser(home)}"
    )
    print(
        f"  insert={len(plan.inserts)} update={len(plan.updates)}"
        f" delete={len(plan.deletes)} capability_purge={len(plan.capability_purge)}"
        f" unreadable={len(plan.derived.unreadable)}"
    )
    print(f"  索引现有记录: {plan.index_total} · 文件身份: {len(plan.derived.identities)}")
    print()

    if plan.inserts:
        print(f"  + 将插入 {len(plan.inserts)} 条（文件有、索引没有）：")
        for row in plan.inserts:
            print(
                f"    + id={row.id} name={row.name or '-'}"
                f" model={row.model or '-'}"
                f" gateway_mode={row.gateway_mode or '-'}"
            )
    if plan.updates:
        print(f"  ~ 将更新 {len(plan.updates)} 条（两边都有、内容列不全等 ⇒ drifted）：")
        records = {str(item.get("id")): item for item in plan.index_rows}
        for row in plan.updates:
            record = records.get(row.id) or {}
            changed = [
                column for column, value in row.content().items()
                if record.get(column) != value
            ]
            print(f"    ~ {row.id}（{', '.join(changed)}）")
    if plan.deletes:
        print(f"  - 将删除 {len(plan.deletes)} 条（索引有、文件没有 —— orphan）：")
        for rid in plan.deletes:
            print(f"    - {rid}")
    if plan.capability_purge:
        purged = sorted(
            {f"{row.get('profile_id')}/{row.get('domain')}" for row in plan.capability_purge}
        )
        print(
            f"  x 将清理 capability_matrix {len(plan.capability_purge)} 行"
            "（指向不存在的身份）："
        )
        for item in purged:
            print(f"    x {item}")
    if plan.derived.unreadable:
        print(f"  ! 读不了的 profile.yaml {len(plan.derived.unreadable)} 个 —— 不会落盘：")
        for pid, reason in plan.derived.unreadable:
            print(f"    ! {pid}: {reason}")


def _print_retired(
    files: list[profile_index.RetiredFile], home: str, archive: str | None
) -> None:
    """退役旧文件的提示（**不删、不改**；设计 §7.4）· Hint for retired legacy files."""
    if not files:
        return
    print()
    print("! 已退役的旧文件仍在（无代码读取）：")
    for item in files:
        if item.relative == "registry.db":
            if item.rows is None:
                print(f"  $SHEPHERD_HOME/registry.db（读不出行数：{item.detail or '-'}）")
            else:
                where = f"归档快照：{archive}" if archive else "本次无变化 ⇒ 未写新快照"
                print(f"  $SHEPHERD_HOME/registry.db（{item.rows} 行）→ {where}")
        else:
            print(f"  $SHEPHERD_HOME/{item.relative}（{item.size} 字节）")
    targets = " ".join(str(Path(home) / rel) for rel in profile_index.RETIRED_FILES)
    print(f"  确认后删除：rm -f {targets}")


def _print_applied(result: profile_index.RebuildResult, home: str) -> None:
    """``--apply`` 的结果输出（计数 + 归档路径 + 退役提示）· Render the apply outcome."""
    print(f"profile registry rebuild --apply —— {os.path.expanduser(home)}")
    print(
        f"  inserted={result.inserted} updated={result.updated}"
        f" deleted={result.deleted} capability_purged={result.capability_purged}"
    )
    if result.archive_path:
        print(f"  归档快照: {result.archive_path}")
    else:
        print("  归档快照: （索引已等于文件，本次无变化 ⇒ 不写归档）")
    _print_retired(profile_index.retired_legacy_files(home), home, result.archive_path)


def run(args) -> int:
    """``profile registry rebuild [--dry-run|--apply]`` 的入口."""
    home = str(fs.resolve_home(getattr(args, "base_dir", None)))
    apply = bool(getattr(args, "apply", False))
    result = profile_index.rebuild_index(home, apply=apply)

    if apply:
        if result.error is not None:
            # 失败时不打半套计数（会让人以为已经落盘了）
            print(f"Error: {result.error}", file=sys.stderr)
            return EXIT_BAD
        _print_applied(result, home)
        return EXIT_OK

    _print_plan(result, home)
    if result.error is not None:
        print(f"Error: {result.error}", file=sys.stderr)
        return EXIT_BAD
    return EXIT_OK
