#!/usr/bin/env python3
"""真实 tag 升级复验：用历史 tag 的代码建 flow.db，再用当前代码升级到 latest。

与 `dump-flow-schema-snapshot.py` 的区别：快照脚本导出**纯 DDL** 供测试当固定
输入；本脚本跑的是**真实升级**：`git archive <tag> src` → 用该 tag 自己的
`flow/db.py::ensure_schema()` 建一个空库 → 用当前工作区的 `ensure_schema()`
升级 → 连跑两次校验幂等 → 与全新 latest 库对比结构（表列 / 索引 / 触发器）。

用法::

    python3 scripts/flow-db-upgrade-reverify.py --tag v0.2.0 --tag v0.3.0
    python3 scripts/flow-db-upgrade-reverify.py --tag v0.2.0 --json

退出码: 0 = 全部通过；1 = 有不一致；2 = 用法 / 环境错误。

口径：0.3.x 支持线从 0.2.0（schema 043）起；0.3.1 的 latest 以
`src/shepherd/migrations/` 最大编号为准（当前 050）。

Design: docs/design/migration-baseline.md
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_MIGRATION_RE = re.compile(r"^(\d+)_.*\.sql$")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _max_migration_version(migrations_dir: Path) -> int:
    versions = [
        int(match.group(1))
        for path in migrations_dir.glob("*.sql")
        if (match := _MIGRATION_RE.match(path.name))
    ]
    if not versions:
        raise RuntimeError(f"no numbered migrations under {migrations_dir}")
    return max(versions)


def _tag_python(repo: Path) -> str:
    candidate = repo / ".venv" / "bin" / "python"
    if candidate.exists():
        return str(candidate)
    return sys.executable


def _build_from_tag(repo: Path, tag: str, tmp: Path) -> tuple[str, str, int]:
    """用 tag 自己的代码建空 flow.db，返回 (commit, db_path, tag 产品 schema 号)。"""
    commit = _git(repo, "rev-parse", f"refs/tags/{tag}^{{commit}}")
    archive = subprocess.run(
        ["git", "-C", str(repo), "archive", tag, "src"],
        capture_output=True,
        check=True,
    ).stdout
    src_dir = tmp / "src"
    with tarfile.open(fileobj=io.BytesIO(archive)) as tf:
        tf.extractall(tmp, filter="data")
    schema_version = _max_migration_version(src_dir / "shepherd" / "migrations")

    db_path = str(tmp / "flow.db")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(src_dir)
    env["SHEPHERD_HOME"] = str(tmp / "shepherd-home")
    code = (
        "import os, sys\n"
        "import shepherd.flow.db as db\n"
        "assert os.path.realpath(db.__file__).startswith(os.path.realpath(sys.argv[1])), db.__file__\n"
        "db.ensure_schema(sys.argv[2])\n"
    )
    subprocess.run(
        [_tag_python(repo), "-c", code, str(src_dir), db_path],
        env=env,
        cwd=tmp,
        check=True,
    )
    return commit, db_path, schema_version


def _table_shape(db_path: str) -> dict[str, list[tuple]]:
    conn = sqlite3.connect(db_path)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {
            table: [
                (row[1], row[2], int(row[3]), row[4], int(row[5]))
                for row in conn.execute(f'PRAGMA table_info("{table}")')
            ]
            for table in tables
        }
    finally:
        conn.close()


def _object_names(db_path: str) -> dict[str, set[str]]:
    conn = sqlite3.connect(db_path)
    try:
        out: dict[str, set[str]] = {"table": set(), "index": set(), "trigger": set(), "view": set()}
        for kind, name in conn.execute(
            "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        ):
            out.setdefault(kind, set()).add(name)
        return out
    finally:
        conn.close()


def _schema_dump(db_path: str) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
    finally:
        conn.close()


def _object_count(db_path: str) -> int:
    return len(_schema_dump(db_path))


def reverify(repo: Path, tag: str) -> dict:
    sys.path.insert(0, str(repo / "src"))
    from shepherd.flow import db as flow_db

    problems: list[str] = []
    with tempfile.TemporaryDirectory(prefix=f"flow-tag-reverify-{tag}-") as tmp_name:
        tmp = Path(tmp_name)
        commit, db_path, tag_schema = _build_from_tag(repo, tag, tmp)
        before_count = _object_count(db_path)

        flow_db.ensure_schema(db_path)
        after_first = _schema_dump(db_path)
        flow_db.ensure_schema(db_path)
        after_second = _schema_dump(db_path)

        if after_first != after_second:
            problems.append("第二次 ensure_schema() 不是幂等的（sqlite_master 有变化）")

        fresh_path = str(tmp / "fresh-latest.db")
        flow_db.ensure_schema(fresh_path)
        upgraded_shape = _table_shape(db_path)
        fresh_shape = _table_shape(fresh_path)
        if upgraded_shape != fresh_shape:
            missing_cols = {
                table: [c for c in fresh_shape.get(table, []) if c not in upgraded_shape.get(table, [])]
                for table in fresh_shape
                if fresh_shape.get(table) != upgraded_shape.get(table)
            }
            problems.append(f"升级后表结构与全新 latest 不一致: {missing_cols}")
        upgraded_names = _object_names(db_path)
        fresh_names = _object_names(fresh_path)
        if upgraded_names != fresh_names:
            problems.append(
                "升级后对象集合与全新 latest 不一致: "
                f"missing={ {k: sorted(fresh_names[k] - upgraded_names.get(k, set())) for k in fresh_names if fresh_names[k] - upgraded_names.get(k, set())} }"
            )

        return {
            "tag": tag,
            "tag_commit": commit,
            "tag_code_schema": tag_schema,
            "latest_schema": _max_migration_version(repo / "src" / "shepherd" / "migrations"),
            "objects_before": before_count,
            "objects_after": _object_count(db_path),
            "new_objects": _object_count(db_path) - before_count,
            "idempotent": after_first == after_second,
            "structure_parity_with_fresh_latest": not problems,
            "problems": problems,
            "ok": not problems,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="真实 tag 升级复验（tag → current latest）")
    parser.add_argument("--tag", action="append", dest="tags", help="要复验的 git tag（可多次）")
    parser.add_argument("--json", action="store_true", help="输出机读 JSON")
    args = parser.parse_args(argv)

    tags = args.tags or ["v0.2.0", "v0.3.0"]
    reports = []
    for tag in tags:
        try:
            reports.append(reverify(REPO_ROOT, tag))
        except subprocess.CalledProcessError as exc:
            print(f"[error] 复验 {tag} 失败: {exc}", file=sys.stderr)
            return 2

    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))
    else:
        for report in reports:
            print(
                f"{report['tag']} ({report['tag_commit'][:12]}): "
                f"schema {report['tag_code_schema']} → latest {report['latest_schema']} | "
                f"objects {report['objects_before']} → {report['objects_after']} (+{report['new_objects']}) | "
                f"idempotent={report['idempotent']} | parity={report['structure_parity_with_fresh_latest']}"
            )
            for problem in report["problems"]:
                print(f"  FAIL: {problem}")

    return 0 if all(report["ok"] for report in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
