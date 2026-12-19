#!/usr/bin/env python3
"""001 → latest 全量迁移链审计（夜间 / 手动路径，不是 PR 门禁）。

为什么单独有这一份
------------------
PR 的迁移门禁只跑**升级支持窗口**：`043 → latest` 与 `049 → latest`
（`tests/test_migration_upgrade_window.py`，CI job `migration-window`）。
从 `001` 起把全部迁移文件串起来跑一遍属于**历史链路审计**——它覆盖的是
"更早的迁移文件本身还能不能按序执行"，对日常 PR 来说又慢又不属于受支持
升级路径（`< 043` 的 flow.db 会被启动闸门以 `schema_unsupported` 拒绝）。

这条审计保留为可手动触发的夜间任务：
`.github/workflows/migration-audit.yml`（`workflow_dispatch` + `schedule`）。

审计内容
--------
1. 空数据库 → `MigrationRunner(migrations_dir).run_all()`：按序应用全部编号迁移；
2. 重跑 `run_all()` 必须 `[]`（幂等），`schema_version` 账本与迁移目录一致；
3. 迁移链产出的关键对象存在（`schema_version` / `sessions` / `messages` /
   `cron_jobs` / `cron_run_log` / `business_lines` / `flow_gate_results` 等）；
4. 输出机读/人读摘要；退出码 0 = 通过，1 = 审计不通过，2 = 用法/环境错误。

注意：默认迁移目录（`src/shepherd/migrations/`）是多载体混合目录，空库上缺
flow / runtime 载体表的文件会按 `-- requires-table:` / `-- carrier-db:` 声明
整文件跳过并照记账本 —— 这是预期行为，审计只断言链本身可执行、幂等、账本完整。

用法::

    python3 scripts/flow-db-migration-audit-001.py
    python3 scripts/flow-db-migration-audit-001.py --json
    python3 scripts/flow-db-migration-audit-001.py --keep

Design: docs/design/migration-baseline.md
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = REPO_ROOT / "src" / "shepherd" / "migrations"

_MIGRATION_RE = re.compile(r"^(\d+)_.*\.sql$")

#: 迁移链必须产出的关键对象（缺一个就说明 001 → latest 链路断了）。
REQUIRED_TABLES = (
    "schema_version",
    "sessions",
    "messages",
    "memories",
    "cron_jobs",
    "cron_run_log",
    "business_lines",
    "flow_gate_results",
)

#: 迁移链必须落到账本里的全部版本号（由目录动态推导，不写死）。
def expected_versions(migrations_dir: Path) -> list[int]:
    versions = sorted(
        int(match.group(1))
        for path in migrations_dir.glob("*.sql")
        if (match := _MIGRATION_RE.match(path.name))
    )
    if not versions:
        raise SystemExit(f"[error] 迁移目录没有编号迁移文件: {migrations_dir}")
    return versions


def _tables(db_path: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%'"
            )
        }
    finally:
        conn.close()


def _ledger_versions(db_path: str) -> list[int]:
    conn = sqlite3.connect(db_path)
    try:
        return sorted(int(row[0]) for row in conn.execute("SELECT version FROM schema_version"))
    finally:
        conn.close()


def audit(migrations_dir: Path, db_path: str) -> dict:
    """跑 001 → latest 审计；返回报告 dict（`problems` 为空 = 通过）。"""
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from shepherd.migration_runner import MigrationRunner

    expected = expected_versions(migrations_dir)
    runner = MigrationRunner(db_path=db_path, migrations_dir=str(migrations_dir))

    first = runner.run_all()
    first_versions = [m.version for m in first]
    second = runner.run_all()
    second_versions = [m.version for m in second]

    tables = _tables(db_path)
    ledger = _ledger_versions(db_path)

    problems: list[str] = []
    if first_versions != expected:
        problems.append(
            f"首轮 applied 与迁移目录不一致: applied={first_versions} expected={expected}"
        )
    if second_versions:
        problems.append(f"第二次 run_all() 不幂等，仍应用了: {second_versions}")
    if ledger != expected:
        problems.append(f"schema_version 账本与迁移目录不一致: ledger={ledger}")
    missing = [table for table in REQUIRED_TABLES if table not in tables]
    if missing:
        problems.append(f"迁移链缺少关键表: {missing}")

    return {
        "ok": not problems,
        "problems": problems,
        "migrations_dir": str(migrations_dir),
        "expected_versions": expected,
        "first_run_versions": first_versions,
        "second_run_versions": second_versions,
        "ledger_versions": ledger,
        "tables": sorted(tables),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="001 → latest 全量迁移链审计（审计路径，非 PR 门禁）")
    parser.add_argument(
        "--migrations-dir",
        default=str(MIGRATIONS_DIR),
        help="迁移目录（默认 src/shepherd/migrations）",
    )
    parser.add_argument("--json", action="store_true", help="输出机读 JSON")
    parser.add_argument("--keep", action="store_true", help="保留临时数据库（默认删除）")
    args = parser.parse_args(argv)

    migrations_dir = Path(args.migrations_dir).expanduser().resolve()
    if not migrations_dir.is_dir():
        print(f"[error] 迁移目录不存在: {migrations_dir}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="flow-migration-audit-001-") as tmp:
        db_path = os.path.join(tmp, "migration-audit.db")
        report = audit(migrations_dir, db_path)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"迁移目录: {report['migrations_dir']}")
            print(
                f"迁移链: 001 → latest（{len(report['expected_versions'])} 个文件，"
                f"latest = {report['expected_versions'][-1]:03d}）"
            )
            print(f"首轮 applied: {len(report['first_run_versions'])} 个")
            print(f"第二次 run_all(): {report['second_run_versions'] or '[]'}（幂等）")
            print(f"账本版本数: {len(report['ledger_versions'])}")
            print(f"产出表数: {len(report['tables'])}")
            print("\n-- 结论 --")
            if report["problems"]:
                for problem in report["problems"]:
                    print(f"  FAIL: {problem}")
            else:
                print("  PASS: 001 → latest 迁移链可执行、幂等、账本完整")
        ok = report["ok"]
        if args.keep:
            keep_path = os.path.join(os.getcwd(), "flow-migration-audit-001.db")
            if os.path.exists(keep_path):
                os.remove(keep_path)
            conn = sqlite3.connect(db_path)
            try:
                target = sqlite3.connect(keep_path)
                try:
                    conn.backup(target)
                finally:
                    target.close()
            finally:
                conn.close()
            print(f"已保留审计库: {keep_path}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
