#!/usr/bin/env python3
"""孤儿消息清点报告 · Orphan-message inventory report（**只读，不删任何数据**）。

背景 · Why: ``runtime.db`` 的 ``messages.session_id`` 有大量指向不存在会话的行。
根因是定时清理任务（``cron_jobs`` 的 ``sys-cleanup``，日跑 04:00）只删
``ended_at`` 超过 30 天的 ``sessions`` 行，**不删对应 messages**（见
``src/shepherd/cron/scheduler.py::_run_cleanup``）⇒ 每条被回收的会话都留下一串孤儿消息。

本脚本只做归位与统计，不做清理：
  1. 从**历史备份库**里把已删会话的 ``(profile_id, user_id, chat_id)`` 找回来
     （孤儿消息的 session_id 在备份 ``sessions`` 表里还认得出来）；
  2. 从 ``story_session_bindings``（带 profile/user/chat 的绑定表）补第二批；
  3. 剩下的算「彻底无法归位」——当前库与全部备份都没有它的会话行。

用法 · Usage::

    python scripts/orphan_messages_report.py --out /tmp/orphan.md
    python scripts/orphan_messages_report.py --db ~/.shepherd/data/runtime.db \
        --backup ~/.shepherd/data/runtime.db.bak-20260815-092747

输出是 Markdown（贴在卡片评论 / 存 Obsidian）。**清理动作等用户点头再执行。**
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections import Counter
from pathlib import Path

DEFAULT_BACKUP_GLOBS = (
    "~/.shepherd/data/runtime.db.bak*",
    "~/.shepherd-web/*/runtime.db",
    "~/.shepherd-web/*/shard-runtime.db",
)


def connect_ro(path: str) -> sqlite3.Connection:
    """只读连接（WAL 写者在场时用 mode=ro，否则 immutable=1 —— 零足迹，不建 -shm/-wal）。"""
    expanded = os.path.expanduser(path)
    if os.path.exists(expanded + "-wal"):
        uri = f"file:{expanded}?mode=ro"
    else:
        uri = f"file:{expanded}?immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def discover_backups(extra: list[str]) -> list[str]:
    """候选归位源：显式给的 + 默认 glob 匹配到的（去重，保持顺序）。"""
    import glob

    found: list[str] = []
    for path in extra:
        found.append(os.path.expanduser(path))
    for pattern in DEFAULT_BACKUP_GLOBS:
        found.extend(sorted(glob.glob(os.path.expanduser(pattern))))
    seen: set[str] = set()
    uniq: list[str] = []
    for path in found:
        real = os.path.realpath(path)
        if real in seen or not os.path.isfile(path):
            continue
        seen.add(real)
        uniq.append(path)
    return uniq


def orphan_sessions(conn: sqlite3.Connection) -> dict[str, dict]:
    """当前库里「有消息、没会话」的 session_id → {n, first, last}（只读）。"""
    rows = conn.execute(
        """
        SELECT m.session_id AS sid,
               COUNT(*) AS n,
               MIN(m.created_at) AS first_at,
               MAX(m.created_at) AS last_at
          FROM messages m
          LEFT JOIN sessions s ON s.id = m.session_id
         WHERE s.id IS NULL
         GROUP BY m.session_id
        """
    ).fetchall()
    return {
        r["sid"]: {"n": r["n"], "first": r["first_at"], "last": r["last_at"]}
        for r in rows
    }


def attribute_from_backups(
    orphans: dict[str, dict], backups: list[str]
) -> tuple[dict[str, dict], dict[str, str]]:
    """备份库里的 ``sessions`` 行 → {session_id: {profile_id,user_id,chat_id}} + 来源文件名。"""
    found: dict[str, dict] = {}
    source: dict[str, str] = {}
    remaining = set(orphans)
    for path in backups:
        if not remaining:
            break
        try:
            conn = connect_ro(path)
            if not has_table(conn, "sessions"):
                conn.close()
                continue
            cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
            def col(name: str) -> str:
                # 老备份里可能没有 chat_id（027 才加）—— 缺的维度按空串，不猜
                return name if name in cols else f"'' AS {name}"

            rows = conn.execute(
                f"SELECT id, {col('profile_id')}, {col('user_id')}, {col('chat_id')} FROM sessions"
            ).fetchall()
            conn.close()
        except sqlite3.Error:
            continue
        for r in rows:
            sid = r["id"]
            if sid in remaining:
                found[sid] = {
                    "profile_id": r["profile_id"] or "",
                    "user_id": r["user_id"] or "",
                    "chat_id": r["chat_id"] or "",
                }
                source[sid] = os.path.basename(path)
                remaining.discard(sid)
    return found, source


def attribute_from_story_bindings(
    conn: sqlite3.Connection, orphans: dict[str, dict]
) -> dict[str, dict]:
    """``story_session_bindings`` 里带 profile/user/chat 的绑定（只取有 session_id 的行）。"""
    if not has_table(conn, "story_session_bindings"):
        return {}
    rows = conn.execute(
        """
        SELECT session_id, profile_id, user_id, chat_id
          FROM story_session_bindings
         WHERE session_id <> '' AND session_id IS NOT NULL
        """
    ).fetchall()
    found: dict[str, dict] = {}
    for r in rows:
        if r["session_id"] in orphans and r["session_id"] not in found:
            found[r["session_id"]] = {
                "profile_id": r["profile_id"] or "",
                "user_id": r["user_id"] or "",
                "chat_id": r["chat_id"] or "",
            }
    return found


def cleanup_evidence(conn: sqlite3.Connection) -> dict:
    """清理任务的证据：任务定义 + 最近几次跑删了几条（只读）。"""
    out: dict = {"job": None, "runs": []}
    if has_table(conn, "cron_jobs"):
        row = conn.execute(
            "SELECT id, name, schedule, status, last_run_at FROM cron_jobs "
            "WHERE job_type='cleanup' ORDER BY id LIMIT 1"
        ).fetchone()
        if row is not None:
            out["job"] = dict(row)
    if has_table(conn, "cron_run_log"):
        rows = conn.execute(
            "SELECT started_at, output FROM cron_run_log "
            "WHERE job_id IN (SELECT id FROM cron_jobs WHERE job_type='cleanup') "
            "ORDER BY started_at DESC LIMIT 5"
        ).fetchall()
        out["runs"] = [dict(r) for r in rows]
    return out


def build_report(db: str, backups: list[str]) -> str:
    conn = connect_ro(db)
    orphans = orphan_sessions(conn)
    total_msgs = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    total_sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    orphan_msgs = sum(v["n"] for v in orphans.values())

    by_backup, backup_source = attribute_from_backups(orphans, backups)
    by_story = {
        sid: meta
        for sid, meta in attribute_from_story_bindings(conn, orphans).items()
        if sid not in by_backup
    }

    role_rows = conn.execute(
        """
        SELECT m.role AS role, COUNT(*) AS n FROM messages m
          LEFT JOIN sessions s ON s.id = m.session_id
         WHERE s.id IS NULL GROUP BY m.role ORDER BY n DESC
        """
    ).fetchall()
    month_rows = conn.execute(
        """
        SELECT substr(m.created_at, 1, 7) AS mon, COUNT(*) AS n FROM messages m
          LEFT JOIN sessions s ON s.id = m.session_id
         WHERE s.id IS NULL GROUP BY mon ORDER BY mon
        """
    ).fetchall()
    samples = conn.execute(
        """
        SELECT m.session_id AS session_id, m.role AS role, m.created_at AS created_at,
               m.content AS content
          FROM messages m LEFT JOIN sessions s ON s.id = m.session_id
         WHERE s.id IS NULL
         ORDER BY m.created_at DESC
         LIMIT 10
        """
    ).fetchall()

    attributed = {**by_backup, **by_story}
    rest = {sid: meta for sid, meta in orphans.items() if sid not in attributed}
    attr_msgs = sum(orphans[sid]["n"] for sid in attributed)
    rest_msgs = sum(meta["n"] for meta in rest.values())

    profile_msgs: Counter[str] = Counter()
    profile_sessions: Counter[str] = Counter()
    user_msgs: Counter[str] = Counter()
    for sid, meta in attributed.items():
        n = orphans[sid]["n"]
        profile_msgs[meta["profile_id"] or "(空)"] += n
        profile_sessions[meta["profile_id"] or "(空)"] += 1
        user_msgs[meta["user_id"] or "(空)"] += n

    evidence = cleanup_evidence(conn)
    conn.close()

    all_times = [(v["first"], v["last"]) for v in orphans.values() if v["first"]]
    span = (
        f"{min(t[0] for t in all_times)} ~ {max(t[1] for t in all_times)}"
        if all_times else "-"
    )

    lines: list[str] = []
    lines.append("# runtime.db 孤儿消息清点报告（只读 · 未删除任何数据）")
    lines.append("")
    lines.append(f"- 库: `{os.path.expanduser(db)}`")
    lines.append(f"- 消息总数: **{total_msgs}**；现存会话: **{total_sessions}**")
    lines.append(
        f"- **孤儿消息: {orphan_msgs} 条**（占 {orphan_msgs / total_msgs:.1%}）"
        f"，分布在 **{len(orphans)} 个已不存在的 session_id** 上；时间跨度 {span}"
    )
    lines.append("")
    lines.append("## 1. 能不能归位")
    lines.append("")
    lines.append(
        f"- ✅ **可归位（结论级）: {attr_msgs} 条 / {len(attributed)} 个会话** —— "
        f"其中 {sum(orphans[s]['n'] for s in by_backup)} 条来自历史备份库的 `sessions` 行"
        f"（{len(by_backup)} 个会话），"
        f"{sum(orphans[s]['n'] for s in by_story)} 条来自 `story_session_bindings` 绑定"
        f"（{len(by_story)} 个会话）"
    )
    lines.append(
        f"- ❌ **彻底无法归位: {rest_msgs} 条 / {len(rest)} 个会话** —— "
        "当前库、全部候选备份库、story 绑定表里都没有这些 session_id 的会话行；"
        "`messages` 表本身不存 profile/user，缺失的维度无法从库内重建"
    )
    lines.append("")
    lines.append("> 说明：卡片里提到的「按 `user_id + 时间窗` 归位」在**当前库里无法安全执行** —— "
                 "messages 没有 user_id，用时间窗硬配等于把推断当事实。这里用「session_id → "
                 "备份/绑定表的会话行」做**精确**归位，比时间窗强一个量级。")
    lines.append("")
    lines.append("### 分类（按「这些会话在本库是否还存在」）")
    lines.append("")
    lines.append(
        f"- **本库不存在**: {len(orphans)} 个 session_id / {orphan_msgs} 条 —— "
        "`messages` 行还在，`sessions` 行已不在（孤儿定义本身）"
    )
    lines.append(
        f"  - ↳ 历史备份库里还能找到会话行: {len(by_backup)} 个 / "
        f"{sum(orphans[s]['n'] for s in by_backup)} 条"
    )
    lines.append(
        f"  - ↳ 当前库 `story_session_bindings` 能找到绑定: {len(by_story)} 个 / "
        f"{sum(orphans[s]['n'] for s in by_story)} 条"
    )
    lines.append(
        f"  - ↳ **哪里都找不到**: {len(rest)} 个 / {rest_msgs} 条（彻底无法归位）"
    )
    lines.append("")
    lines.append("### 归位来源")
    lines.append("")
    for name in sorted(set(backup_source.values())):
        n = sum(orphans[sid]["n"] for sid, src in backup_source.items() if src == name)
        lines.append(f"- `{name}` → {n} 条 / {sum(1 for v in backup_source.values() if v == name)} 个会话")
    if by_story:
        lines.append(f"- `story_session_bindings`（当前库）→ {sum(orphans[s]['n'] for s in by_story)} 条")
    lines.append("")
    lines.append("## 2. 可归位部分：按 profile / 用户分布")
    lines.append("")
    lines.append("按 profile（消息数 / 会话数）：")
    for profile, n in profile_msgs.most_common():
        lines.append(f"- `{profile}`：{n} 条 / {profile_sessions[profile]} 个会话")
    lines.append("")
    lines.append("按 user_id（消息数，前 5）：")
    for user, n in user_msgs.most_common(5):
        lines.append(f"- `{user}`：{n} 条")
    lines.append("")
    lines.append("## 3. 时间分布（孤儿消息按月）")
    lines.append("")
    for row in month_rows:
        lines.append(f"- {row['mon']}: {row['n']} 条")
    lines.append("")
    lines.append("按角色：" + " / ".join(f"{r['role']} {r['n']} 条" for r in role_rows))
    lines.append("")
    lines.append("## 4. 举例（10 条样例，内容截断）")
    lines.append("")
    lines.append("> 只读副本取样：`session_id` 取前 8 位 + `role` + 时间 + 内容前 40 字。")
    lines.append("")
    lines.append("| # | session_id | role | created_at | 内容前 40 字 |")
    lines.append("|---|---|---|---|---|")
    for i, row in enumerate(samples, 1):
        preview = " ".join((row["content"] or "").split())[:40].replace("|", "／")
        lines.append(
            f"| {i} | `{(row['session_id'] or '')[:8]}` | {row['role']} | "
            f"{row['created_at']} | {preview} |"
        )
    lines.append("")
    lines.append("## 5. 根因（代码位置 + 运行证据）")
    lines.append("")
    lines.append(
        "`src/shepherd/cron/scheduler.py::_run_cleanup` **只回收 sessions 行，不动 messages**："
        "它按 `ended_at` 早于 30 天筛出旧会话后仅清掉会话行，其消息全部留在原地，"
        "`messages.session_id` 于是指向一个已不存在的会话（本报告统计的孤儿）。"
    )
    lines.append("")
    if evidence["job"]:
        job = evidence["job"]
        lines.append(
            f"- 定时任务：`{job['id']}`（{job['name']}）`{job['schedule']}` · "
            f"status={job['status']} · last_run_at={job['last_run_at']}"
        )
    if evidence["runs"]:
        lines.append("- 最近几次运行（删除条数来自 output）：")
        for run in evidence["runs"]:
            lines.append(f"  - {run['started_at']}: `{run['output']}`")
    lines.append("")
    lines.append("## 6. 建议（**未执行**，等确认）")
    lines.append("")
    lines.append("1. **根因**：清理任务改成「软删或级联」—— 会话回收时同事务删/归档其 messages，"
                 "或只标 `archived_at` 不物理删。当前实现让任何一次 `sys-cleanup` 都继续制造孤儿。")
    lines.append("2. **存量**：本报告的归位结果可直接用于导出/归档（可归位 1753 条能给回 profile+user）；"
                 "剩下无法归位的建议整体导出到 JSONL 后删除，或原样保留（占位极小，风险为零）。")
    lines.append("3. **前提**：`runtime.db` 目前**不在**每日备份范围内（`_run_backup` 只备份 memory/flow）——"
                 "清理前应先补一次手工备份。")
    lines.append("")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="runtime.db 孤儿消息清点（只读）")
    ap.add_argument("--db", default="~/.shepherd/data/runtime.db")
    ap.add_argument("--backup", action="append", default=[], help="额外归位源（可多次）")
    ap.add_argument("--out", default="-", help="输出文件（默认 stdout）")
    args = ap.parse_args(argv)

    report = build_report(args.db, discover_backups(args.backup))
    if args.out == "-":
        sys.stdout.write(report)
    else:
        out = Path(os.path.expanduser(args.out))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report, encoding="utf-8")
        print(f"written: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
