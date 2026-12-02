"""``shepherd profile registry sync`` —— 让登记跟上文件.

口径：**身份真源是 ``profiles/<id>/profile.yaml``**；registry 是派生索引。
所以 sync 的方向只有一个：文件 → registry。反向（registry 有、文件没有）只能报
orphan，不能凭空造一份配置。

本卡只做**只读面**：``--dry-run`` 打印计划，一个字节都不写。写入面随 ``set`` 卡接线。
"""

from __future__ import annotations

import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

from . import filesystem as fs

EXIT_OK = 0
EXIT_BAD = 2

_REGISTRY_COLUMNS = (
    "id",
    "name",
    "icon",
    "description",
    "status",
    "inherits",
    "model",
    "gateway_mode",
    "created_at",
    "updated_at",
)


def read_registry_records(base_dir: str | None = None) -> dict[str, dict] | None:
    """只读地读 registry（**不建库、不补表**）· Read-only registry snapshot.

    返回 ``{id: row}``；库不存在 / 没有表 ⇒ ``{}``；库坏了 ⇒ ``None``。
    🔴 绝不用 ``Registry`` 类：它的构造会 ``_ensure_schema()``，只读命令不该写盘。
    """
    base = os.path.expanduser(base_dir) if base_dir else os.path.expanduser("~/.shepherd")
    db_path = Path(base) / "registry.db"
    if not db_path.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT {', '.join(_REGISTRY_COLUMNS)} FROM profile_registry"
        ).fetchall()
        return {row["id"]: dict(row) for row in rows}
    except sqlite3.Error:
        # 没有表 ⇒ 还没登记过任何东西（不是损坏）
        return {}
    finally:
        conn.close()


@dataclass(frozen=True)
class PlannedInsert:
    """一条待插入的登记 · One planned registry insert."""

    id: str
    identity: fs.ProfileIdentity | None
    error: str | None = None

    def line(self) -> str:
        if self.error is not None or self.identity is None:
            return f"  ! {self.id}: 配置读不了（{self.error}）—— 不会插入"
        item = self.identity
        return (
            f"  + id={item.id} name={item.name or '-'}"
            f" model={item.model or '-'}"
            f" gateway_mode={item.gateway_mode or '-'}"
            f" status=draft"
        )


def plan(base_dir: str | None = None) -> tuple[list[PlannedInsert], list[str], dict]:
    """算出「该插什么 / 谁是 orphan」· Compute the plan without writing."""
    identities = fs.identity_dirs(base_dir)
    records = read_registry_records(base_dir)
    inserts: list[PlannedInsert] = []
    for item in identities:
        if records is not None and item.id in records:
            continue
        if item.config is None:
            inserts.append(PlannedInsert(id=item.id, identity=None, error=item.error))
            continue
        inserts.append(
            PlannedInsert(
                id=item.id,
                identity=fs.ProfileIdentity.from_config(item.id, item.config),
            )
        )
    identity_ids = {item.id for item in identities}
    orphans = sorted(rid for rid in (records or {}) if rid not in identity_ids)
    return inserts, orphans, records or {}


def run(args) -> int:
    """``profile registry sync`` 的入口（只有 ``--dry-run`` 会成功）."""
    base_dir: str = args.base_dir
    if not getattr(args, "dry_run", False):
        print(
            "Error: sync 的写入面未落地（本卡只做只读面）—— 用 --dry-run 查看计划，"
            "需要真正写入时等 set 卡接线",
            file=sys.stderr,
        )
        return EXIT_BAD

    inserts, orphans, records = plan(base_dir)
    records_available = read_registry_records(base_dir) is not None

    print(f"registry sync（dry-run · 不写入）—— {os.path.expanduser(base_dir)}")
    print(f"  registry 现有记录: {len(records) if records_available else '读不了'}")
    print()
    if inserts:
        print(f"将插入 {len(inserts)} 条（文件有、registry 没有）：")
        for item in inserts:
            print(item.line())
    else:
        print("将插入 0 条（registry 已覆盖全部有配置的 Profile）")
    print()
    if orphans:
        print(f"orphans {len(orphans)} 条（registry 有、文件没有 —— 不自动处理）：")
        for rid in orphans:
            row = records.get(rid) or {}
            print(
                f"  - {rid} ({row.get('name') or '-'}, {row.get('status') or '-'}) "
                f"—— 建议：删登记 或 补 profile.yaml"
            )
    else:
        print("orphans：无")
    return EXIT_OK
