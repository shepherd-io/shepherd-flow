#!/usr/bin/env python3
"""flow.db 迁移演练 — 在生产库的**只读副本**上跑 ``ensure_schema()`` 并对账。

为什么需要它
------------
``flow.db`` 的表由 ``flow/db.py::ensure_schema()`` 幂等自愈，**没有**「启动时跑迁移文件」
这一步 ⇒ 新代码被首个读写路径调用时，就会在生产库上一次性执行加列 / 回填 / 建表，
且没有自动回滚。这份脚本把「这次上线会改生产库什么」变成可复现的证据：

1. 用 SQLite backup API 只读复制源库到副本（``mode=ro``，不取写锁）；
2. 在副本上连跑两次 ``ensure_schema()``；
3. 对账：四组行数（Issue / Task / 绑定 / 无绑定 Issue）、Issue 状态分布、
   绑定行**原有列**的内容摘要、逐表行摘要；
4. 判据：第二次跑完逐表零变化（幂等），源库 size / mtime / sha256 完全未变。

用法::

    python scripts/flow-db-migration-rehearsal.py                 # 默认源库 + 临时副本
    python scripts/flow-db-migration-rehearsal.py --dst /tmp/x.db
    python scripts/flow-db-migration-rehearsal.py --json          # 机读输出（CI / 报告）

退出码: 0 = 全部断言通过；1 = 有不一致（逐条打印）；2 = 用法/环境错误。

⚠️ 本脚本**只写副本**。源库以 ``mode=ro`` 打开，且前后用 size / mtime / sha256 自证未写。
⚠️ 副本是**一次性**产物：产物里已含迁移结果（``done -> legacy_done`` 等），不要拿来回灌生产库。

Design: docs/design/lifecycle-and-execution-flow.md §7.1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile

#: 只取「036 之前就存在」的绑定列 ⇒ 迁移只允许补新列，不许改旧列内容
_BINDING_LEGACY_COLUMNS: tuple[str, ...] = (
    "id",
    "issue_id",
    "flow",
    "bound_by",
    "reason",
    "source",
    "created_at",
    "flow_version",
    "flow_digest",
)

#: 回填列的期望值（legacy 行）
_EXPECTED_BACKFILL: dict[str, str] = {
    "binding_role": "primary",
    "scope_kind": "issue",
    "state": "active",
    "origin": "legacy",
}

#: 允许出现的 Task 状态机械改写（其余一览即失败）
_ALLOWED_TASK_TRANSITIONS: frozenset[tuple[str, str]] = frozenset(
    {("done", "legacy_done"), ("open", "assigned")}
)

#: 0.8.2 · #540 · 允许出现的 Issue 状态机械改写（迁移 073 回填：open → assigned；
#: 其余一览即失败）。只做 open → assigned，不做 open → in_progress（执行态，迁移不猜）。
_ALLOWED_ISSUE_STATUS_TRANSITIONS: frozenset[tuple[str, str]] = frozenset({("open", "assigned")})


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _file_fingerprint(path: str) -> dict[str, object]:
    st = os.stat(path)
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": _sha256(path)}


def _ro(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def snapshot(path: str) -> dict:
    """副本的迁移前/后快照（只读）。"""
    conn = _ro(path)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        counts = {
            t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables
        }

        def dist(table: str, column: str) -> dict[str, int]:
            if table not in tables:
                return {}
            cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
            if column not in cols:
                return {}
            return {
                str(r[0]): r[1]
                for r in conn.execute(
                    f'SELECT "{column}", COUNT(*) FROM "{table}" GROUP BY 1 ORDER BY 2 DESC'
                )
            }

        bind_cols = (
            {r[1] for r in conn.execute("PRAGMA table_info(issue_flow_bindings)")}
            if "issue_flow_bindings" in tables
            else set()
        )

        digest = hashlib.sha256()
        legacy_cols = [c for c in _BINDING_LEGACY_COLUMNS if c in bind_cols]
        if legacy_cols:
            sel = ",".join(f'"{c}"' for c in legacy_cols)
            for row in conn.execute(f"SELECT {sel} FROM issue_flow_bindings ORDER BY rowid"):
                digest.update(repr(tuple(row)).encode("utf-8", "replace"))

        # 逐表整行摘要：幂等判据（第二次跑完必须逐表一致）
        row_digests: dict[str, str] = {}
        for t in tables:
            cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')]
            if not cols:
                continue
            order = ",".join(f'"{c}"' for c in cols)
            h = hashlib.sha256()
            for row in conn.execute(f'SELECT {order} FROM "{t}" ORDER BY 1'):
                h.update(repr(tuple(row)).encode("utf-8", "replace"))
            row_digests[t] = h.hexdigest()[:16]

        unbound = None
        if "issue_id" in bind_cols and "issues" in tables:
            unbound = conn.execute(
                "SELECT COUNT(*) FROM issues i WHERE NOT EXISTS "
                "(SELECT 1 FROM issue_flow_bindings b WHERE b.issue_id = i.id)"
            ).fetchone()[0]

        return {
            "tables": tables,
            "counts": counts,
            "issues_status": dist("issues", "status"),
            "tasks_status": dist("flow_tasks", "status"),
            "bindings_backfill": {
                c: dist("issue_flow_bindings", c) for c in _EXPECTED_BACKFILL
            },
            "bindings_digest": digest.hexdigest()[:16],
            "task_states": (
                {r[0]: r[1] for r in conn.execute("SELECT id, status FROM flow_tasks")}
                if "flow_tasks" in tables
                else {}
            ),
            "issue_states": (
                {r[0]: r[1] for r in conn.execute("SELECT id, status FROM issues")}
                if "issues" in tables
                else {}
            ),
            "unbound_issues": unbound,
            "row_digests": row_digests,
            "schema_flags": (
                [r[0] for r in conn.execute("SELECT name FROM schema_flags ORDER BY 1")]
                if "schema_flags" in tables
                else []
            ),
        }
    finally:
        conn.close()


def copy_readonly(src: str, dst: str) -> None:
    """SQLite backup API：一致性快照 + 源库只读（不取写锁）。"""
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        target = sqlite3.connect(dst)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def reconcile(before: dict, after: dict, after2: dict) -> list[str]:
    """对账。返回问题清单（空 = 通过）。"""
    problems: list[str] = []

    # 1) 四组计数必须不变
    for table in ("issues", "flow_tasks", "issue_flow_bindings"):
        b, a = before["counts"].get(table), after["counts"].get(table)
        if b != a:
            problems.append(f"行数变化 {table}: {b} -> {a}")
    if after["unbound_issues"] != before["unbound_issues"]:
        problems.append(
            f"无绑定 Issue 数变化: {before['unbound_issues']} -> {after['unbound_issues']}"
        )
    # 0.8.2 · #540：Issue 状态只允许声明过的机械改写（迁移 073 回填 open → assigned）；
    # 其余逐条列为问题（分布变化由状态迁移逐条解释，不再单看分布）。
    for issue_id, state in after.get("issue_states", {}).items():
        prev = before.get("issue_states", {}).get(issue_id)
        if prev == state:
            continue
        if (prev, state) not in _ALLOWED_ISSUE_STATUS_TRANSITIONS:
            problems.append(f"规则外 Issue 状态迁移: {issue_id} {prev} -> {state}")

    # 2) 除目标表与迁移标记表外，其它表行数不变
    for table, b in before["counts"].items():
        if table in ("issues", "flow_tasks", "issue_flow_bindings", "schema_flags"):
            continue
        a = after["counts"].get(table)
        if b != a:
            problems.append(f"非目标表行数变化 {table}: {b} -> {a}")

    # 3) 迁移标记只允许追加，不允许改写既有标记
    added = sorted(set(after["schema_flags"]) - set(before["schema_flags"]))
    # 标记表按 name 排序读回 ⇒ 新标记可能插在中间：判据必须是「既有标记仍在」，
    # 不是「前缀逐字相同」（后者会把任何新 flag 误报成删除）。
    if not set(before["schema_flags"]) <= set(after["schema_flags"]):
        problems.append("schema_flags 既有标记被改动/删除")
    if "flow_tasks" in before["counts"] and "task_four_state_v1" not in after["schema_flags"]:
        problems.append(f"缺少 Task 四态迁移标记，新增标记={added}")

    # 4) 绑定行原有列内容不动 + 四列回填正确
    if before["bindings_digest"] != after["bindings_digest"]:
        problems.append("issue_flow_bindings 原有列内容被改动")
    total = before["counts"].get("issue_flow_bindings") or 0
    if total:
        for column, want in _EXPECTED_BACKFILL.items():
            got = after["bindings_backfill"].get(column) or {}
            if list(got) != [want] or got[want] != total:
                problems.append(f"legacy 绑定 {column} 回填异常: {got}（期望 {want}={total}）")

    # 5) Task 状态只允许声明过的机械改写
    for task_id, state in after["task_states"].items():
        prev = before["task_states"].get(task_id)
        if prev == state:
            continue
        if (prev, state) not in _ALLOWED_TASK_TRANSITIONS:
            problems.append(f"规则外 Task 状态迁移: {task_id} {prev} -> {state}")

    # 6) 幂等：第二次 ensure_schema() 必须零变化
    changed = [
        t
        for t, d in after["row_digests"].items()
        if after2["row_digests"].get(t) != d
    ]
    if changed:
        problems.append(f"第二次 ensure_schema() 改动了表: {changed}")
    if after["counts"] != after2["counts"]:
        problems.append("第二次 ensure_schema() 改变了行数")

    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="flow.db 迁移演练（只读源 + 副本写）")
    parser.add_argument("--src", help="源 flow.db（默认按 paths.get_flow_db_path()）")
    parser.add_argument(
        "--dst",
        help="副本路径（默认：临时目录下 flow-migration-rehearsal.db）",
    )
    parser.add_argument("--json", action="store_true", help="输出机读 JSON")
    parser.add_argument(
        "--keep", action="store_true", help="保留副本（默认保留，--no-keep 删除）"
    )
    parser.add_argument("--no-keep", action="store_true", help="演练结束后删除副本")
    args = parser.parse_args(argv)

    if args.src:
        src = os.path.abspath(args.src)
    else:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
        from shepherd.paths import get_flow_db_path

        src = get_flow_db_path()

    if not os.path.exists(src):
        print(f"[error] 源库不存在: {src}", file=sys.stderr)
        return 2

    dst = os.path.abspath(args.dst) if args.dst else os.path.join(
        tempfile.gettempdir(), "flow-migration-rehearsal.db"
    )
    if os.path.abspath(src) == dst:
        print("[error] 副本不能与源库同一路径（本脚本只写副本）", file=sys.stderr)
        return 2

    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(dst + suffix):
            os.remove(dst + suffix)

    src_before = _file_fingerprint(src)
    copy_readonly(src, dst)

    # ensure_schema 走 import（脚本同仓，src 已在 sys.path 上）
    if "shepherd.paths" not in sys.modules:
        sys.path.insert(
            0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
        )
    from shepherd.flow.db import ensure_schema

    before = snapshot(dst)
    ensure_schema(dst)
    after = snapshot(dst)
    ensure_schema(dst)
    after2 = snapshot(dst)

    problems = reconcile(before, after, after2)
    src_after = _file_fingerprint(src)
    if src_before != src_after:
        problems.append(
            f"源库被改动: {src_before} -> {src_after}"
        )

    transitions: dict[str, int] = {}
    for task_id, state in after["task_states"].items():
        prev = before["task_states"].get(task_id)
        if prev != state:
            transitions[f"{prev} -> {state}"] = transitions.get(f"{prev} -> {state}", 0) + 1

    issue_transitions: dict[str, int] = {}
    for issue_id, state in after.get("issue_states", {}).items():
        prev = before.get("issue_states", {}).get(issue_id)
        if prev != state:
            key = f"{prev} -> {state}"
            issue_transitions[key] = issue_transitions.get(key, 0) + 1

    report = {
        "src": src,
        "dst": dst,
        "ok": not problems,
        "problems": problems,
        "before": {
            "issues": before["counts"].get("issues"),
            "flow_tasks": before["counts"].get("flow_tasks"),
            "issue_flow_bindings": before["counts"].get("issue_flow_bindings"),
            "unbound_issues": before["unbound_issues"],
            "issues_status": before["issues_status"],
            "tasks_status": before["tasks_status"],
            "schema_flags": before["schema_flags"],
        },
        "after": {
            "issues": after["counts"].get("issues"),
            "flow_tasks": after["counts"].get("flow_tasks"),
            "issue_flow_bindings": after["counts"].get("issue_flow_bindings"),
            "unbound_issues": after["unbound_issues"],
            "issues_status": after["issues_status"],
            "tasks_status": after["tasks_status"],
            "bindings_backfill": after["bindings_backfill"],
            "schema_flags": after["schema_flags"],
            "new_tables": sorted(set(after["tables"]) - set(before["tables"])),
        },
        "task_transitions": transitions,
        "issue_transitions": issue_transitions,
        "idempotent": not [
            t for t, d in after["row_digests"].items() if after2["row_digests"].get(t) != d
        ],
        "src_untouched": src_before == src_after,
        "src_fingerprint": src_before,
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"源库: {src}")
        print(f"副本: {dst}")
        print("\n-- 迁移前 --")
        print(json.dumps(report["before"], ensure_ascii=False, indent=2))
        print("\n-- 迁移后 --")
        print(json.dumps(report["after"], ensure_ascii=False, indent=2))
        print("\n-- Task 状态迁移 --")
        print(json.dumps(transitions, ensure_ascii=False))
        print(f"\n幂等（第二次零变化）: {report['idempotent']}")
        print(f"源库未写（size/mtime/sha256）: {report['src_untouched']}")
        print("\n-- 结论 --")
        if problems:
            for p in problems:
                print(f"  ❌ {p}")
        else:
            print("  ✅ 全部断言通过")

    if args.no_keep and not args.keep:
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(dst + suffix):
                os.remove(dst + suffix)

    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
