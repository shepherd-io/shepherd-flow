#!/usr/bin/env python3
"""离线重放巡检 — 上下文完整性不变量（P1 model-visible means logged）+ Turn/Step 配对（P2）。

对已结束会话做重放校验：读 runtime.db（messages）+ audit.db
（compression_batches / context_check），模拟构建上下文并检查异常。

P2 扩展：扫描 messages 中 block 形态 content（tool_use / tool_result）
做 call ↔ result 配对校验（孤儿 call / 孤儿 result / id 错配 / 时序），
并汇总历史 turn_step_pairing 记录。

用途（离线重放巡检）：
- 发现历史会话中的上下文异常（/new 清理失败、重复注入、消息丢失）
- 发现工具调用配对异常（有 call 无 result → 幻觉风险）
- 在接入实时校验前先用历史数据验证思路

用法：
    python scripts/context_check_replay.py                    # 全部会话
    python scripts/context_check_replay.py --session <id>     # 单个会话
    python scripts/context_check_replay.py --json             # JSON 输出

环境变量：
    SHEPHERD_RUNTIME_DB_PATH   runtime.db 路径（默认 ~/.shepherd/data/runtime.db）
    SHEPHERD_AUDIT_DB_PATH     audit.db 路径（默认 ~/.shepherd/data/audit.db）
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from typing import Any, Optional

# 允许从 src 直接 import（脚本位于 shepherd-flow/scripts/）
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from shepherd.context.comparator import (  # noqa: E402
    _split_last_turns,
    check_turn_step_pairing,
    fingerprint,
    is_tool_chain_msg,
    normalize_content,
)
from shepherd.context.builder import _keep_head_tail_turns  # noqa: E402


def _default_db(name: str, env: str) -> str:
    return os.environ.get(env, os.path.expanduser(f"~/.shepherd/data/{name}"))


class ReplayReport:
    """单个会话的重放报告。"""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.issues: list[dict[str, str]] = []   # severity: info / warn / error
        self.stats: dict[str, Any] = {}

    def add(self, severity: str, code: str, message: str) -> None:
        self.issues.append(
            {"severity": severity, "code": code, "message": message}
        )

    @property
    def has_errors(self) -> bool:
        return any(i["severity"] == "error" for i in self.issues)


def _load_messages(runtime_db: str, session_id: str) -> list[dict[str, Any]]:
    if not os.path.exists(runtime_db):
        return []
    conn = sqlite3.connect(runtime_db)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT id, session_id, role, content, turn_number,
                      is_compressed, compression_id
               FROM messages WHERE session_id = ? ORDER BY id ASC""",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _load_compression_batches(audit_db: str, session_id: str) -> list[dict]:
    if not os.path.exists(audit_db):
        return []
    conn = sqlite3.connect(audit_db)
    try:
        # 表可能不存在（旧库未初始化 P1 schema）→ 容错返回空
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='compression_batches'"
        ).fetchone()
        if not row:
            return []
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT * FROM compression_batches
               WHERE session_id = ? ORDER BY created_at ASC""",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _load_context_checks(audit_db: str, session_id: str) -> list[dict]:
    if not os.path.exists(audit_db):
        return []
    conn = sqlite3.connect(audit_db)
    try:
        # 表可能不存在（旧库未初始化 P1 schema）→ 容错返回空
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='context_check'"
        ).fetchone()
        if not row:
            return []
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT * FROM context_check
               WHERE session_id = ? ORDER BY created_at ASC""",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _load_turn_step_pairing_checks(audit_db: str, session_id: str) -> list[dict]:
    """读取 audit.db context_check 表中 check_type='turn_step_pairing' 的记录。

    P2 之后每次 LLM 请求都会单独落一条 pairing 记录（与 capture 并存）。
    旧库无该表/无该类型 → 容错返回空。
    """
    if not os.path.exists(audit_db):
        return []
    conn = sqlite3.connect(audit_db)
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='context_check'"
        ).fetchone()
        if not row:
            return []
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT * FROM context_check
               WHERE session_id = ? AND check_type = 'turn_step_pairing'
               ORDER BY created_at ASC""",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _parse_blocks_content(content: Any) -> Optional[list[dict]]:
    """把消息 content 解析为 block 列表；非 block 形态返回 None。

    runtime.db messages 表的 content 通常是纯文本（P1 设计：tool 链不落库）。
    但某些路径（调试快照 / 未来落库策略变更）可能存 JSON 数组形态
    （含 tool_use / tool_result block）——重放时按此解析并跑配对校验。
    """
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    if isinstance(content, str):
        stripped = content.strip()
        if stripped.startswith("["):
            try:
                import json

                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    return [b for b in parsed if isinstance(b, dict)]
            except Exception:
                return None
    return None


def replay_session(
    session_id: str,
    runtime_db: str,
    audit_db: str,
) -> ReplayReport:
    """对单个会话做重放校验。"""
    report = ReplayReport(session_id)
    messages = _load_messages(runtime_db, session_id)

    if not messages:
        report.add("warn", "no_messages", "会话无消息记录")
        return report

    report.stats["message_count"] = len(messages)
    report.stats["role_counts"] = dict(Counter(m["role"] for m in messages))

    # ── 1. role 序列完整性：user/assistant 交替 ──
    # 连续两条 user（中间无 assistant）→ 可疑（重复注入 / 工具链未落库的痕迹）
    prev_role = None
    for m in messages:
        role = m.get("role", "")
        if role not in ("user", "assistant"):
            report.add(
                "error", "bad_role",
                f"异常 role={role!r} (id={m.get('id')})",
            )
        if role == "user" and prev_role == "user":
            report.add(
                "warn", "consecutive_user",
                f"连续 user 消息 (id={m.get('id')}) — 可能是重复注入或工具链",
            )
        prev_role = role

    # ── 2. 空内容检查 ──
    for m in messages:
        content = m.get("content", "")
        if not content or content.strip() == "" or content.strip() == "(empty)":
            report.add(
                "warn", "empty_content",
                f"空 content (id={m.get('id')}, role={m.get('role')})",
            )

    # ── 3. 重复注入嫌疑：同 role + 同 content 连续出现 ──
    for i in range(1, len(messages)):
        a, b = messages[i - 1], messages[i]
        if (
            a.get("role") == b.get("role")
            and normalize_content(a.get("content")) == normalize_content(b.get("content"))
            and normalize_content(a.get("content"))
        ):
            report.add(
                "warn", "dup_content",
                f"连续相同 content (id={a.get('id')}→{b.get('id')}, role={a.get('role')}) — 重复注入嫌疑",
            )

    # ── 4. 压缩合法性：被裁剪轮次必须有压缩批次记录 ──
    batches = _load_compression_batches(audit_db, session_id)
    report.stats["compression_batches"] = len(batches)
    report.stats["compression_ids"] = [b.get("compression_id") for b in batches]

    # 模拟 builder 的上下文构建：_keep_head_tail_turns(head=3, tail=5)
    # 若会话轮次超过 8 轮且无压缩批次记录 → 模型视角会缺失中间轮 → 提示
    # （注意：P1 前压缩不落库是已知现状，报 warn 不报 error）
    turns = _split_turn_count(messages)
    report.stats["turn_count"] = turns
    if turns > 8:
        kept = _keep_head_tail_turns(messages, head=3, tail=5)
        dropped = len(messages) - len(kept)
        report.stats["simulated_kept"] = len(kept)
        report.stats["simulated_dropped"] = dropped
        if dropped > 0 and not batches:
            report.add(
                "warn", "compression_no_ledger",
                f"模拟上下文裁剪 {dropped} 条消息但无压缩批次记录"
                f"（P1 前历史数据已知现状；P1 后应见 compression_batches）",
            )
        elif dropped > 0 and batches:
            report.add("info", "compression_ok", f"裁剪 {dropped} 条有压缩批次覆盖")

    # ── 5. is_compressed 标记一致性（P1 后数据）──
    compressed_msgs = [m for m in messages if m.get("is_compressed")]
    report.stats["is_compressed_count"] = len(compressed_msgs)
    for m in compressed_msgs:
        if not m.get("compression_id"):
            report.add(
                "error", "compressed_no_id",
                f"is_compressed=1 但无 compression_id (id={m.get('id')})",
            )
    if compressed_msgs and not batches:
        report.add(
            "warn", "compressed_flag_no_ledger",
            f"{len(compressed_msgs)} 条消息标记 is_compressed 但无批次记录",
        )

    # ── 6. 保护区消息不应被压缩 ──
    protected = _split_last_turns(messages, 5)
    protected_compressed = [m for m in protected if m.get("is_compressed")]
    if protected_compressed:
        report.add(
            "error", "protected_compressed",
            f"保护区（最近 5 轮）内 {len(protected_compressed)} 条消息被压缩 — 异常",
        )

    # ── 7. 历史 context_check 记录统计（P1 后）──
    checks = _load_context_checks(audit_db, session_id)
    if checks:
        report.stats["context_check_count"] = len(checks)
        report.stats["context_check_mismatches"] = sum(
            1 for c in checks if c.get("status") == "mismatch"
        )
        mism = [c for c in checks if c.get("status") == "mismatch"]
        for c in mism[:5]:
            report.add(
                "error", "historical_mismatch",
                f"历史 context_check mismatch (turn={c.get('turn_number')}): "
                f"{c.get('detail', '')[:200]}",
            )

    # ── 8. Turn/Step 配对校验（P2）：messages 中 block 形态 content 扫描 ──
    # 历史会话 tool 链通常不落库（纯文本）→ 无 blocks 属正常，报 info；
    # 若存在 block 形态（调试快照/未来落库变更）→ 真实跑配对校验。
    block_msgs = [
        m for m in messages if _parse_blocks_content(m.get("content")) is not None
    ]
    report.stats["block_content_msgs"] = len(block_msgs)
    if block_msgs:
        # 把 DB 行还原为模型消息形态（role + content blocks）
        model_msgs: list[dict[str, Any]] = []
        for m in messages:
            blocks = _parse_blocks_content(m.get("content"))
            if blocks is not None:
                model_msgs.append({"role": m.get("role", ""), "content": blocks})
            else:
                model_msgs.append({"role": m.get("role", ""), "content": m.get("content", "")})
        pairing = check_turn_step_pairing(model_msgs)
        report.stats["pairing_calls"] = len(
            [x for x in ([] if pairing.is_ok else pairing.mismatches) if x.get("kind") == "orphan_call"]
        ) if not pairing.is_ok else 0
        report.stats["pairing_status"] = pairing.status
        if not pairing.is_ok:
            for m in pairing.mismatches:
                if m["kind"] == "orphan_call":
                    report.add(
                        "error", "orphan_call",
                        f"孤儿 call: id={m.get('id')} tool={m.get('name')} "
                        f"(msg_index={m.get('msg_index')}) — 有调用无结果",
                    )
                elif m["kind"] == "orphan_result":
                    report.add(
                        "error", "orphan_result",
                        f"孤儿 result: tool_use_id={m.get('tool_use_id')} "
                        f"(msg_index={m.get('msg_index')}) — 有结果无调用",
                    )
                elif m["kind"] == "duplicate_call":
                    report.add(
                        "error", "duplicate_call",
                        f"重复 call id={m.get('id')} (msg_index={m.get('msg_index')})",
                    )
                elif m["kind"] == "duplicate_result":
                    report.add(
                        "error", "duplicate_result",
                        f"重复 result tool_use_id={m.get('tool_use_id')} "
                        f"(msg_index={m.get('msg_index')})",
                    )
                elif m["kind"] == "order_mismatch":
                    report.add(
                        "error", "order_mismatch",
                        f"时序异常: tool_use_id={m.get('tool_use_id')} "
                        f"call@msg{m.get('call_msg_index')} 在 "
                        f"result@msg{m.get('result_msg_index')} 之后",
                    )
                elif m["kind"] in ("missing_id", "missing_tool_use_id"):
                    report.add(
                        "error", m["kind"],
                        f"block 缺 id (msg_index={m.get('msg_index')})",
                    )
        else:
            report.add(
                "info", "pairing_ok",
                f"{len(block_msgs)} 条 block 消息配对校验通过",
            )
    else:
        report.add(
            "info", "pairing_no_blocks",
            "messages 无 tool block（P1 设计：tool 链不落库）— 跳过配对扫描",
        )

    # ── 9. 历史 turn_step_pairing 记录（P2 后）──
    pairing_checks = _load_turn_step_pairing_checks(audit_db, session_id)
    if pairing_checks:
        report.stats["turn_step_pairing_count"] = len(pairing_checks)
        report.stats["turn_step_pairing_mismatches"] = sum(
            1 for c in pairing_checks if c.get("status") == "mismatch"
        )
        for c in pairing_checks:
            if c.get("status") == "mismatch":
                report.add(
                    "error", "historical_pairing_mismatch",
                    f"历史 turn_step_pairing mismatch (turn={c.get('turn_number')}): "
                    f"{c.get('detail', '')[:200]}",
                )

    return report


def _split_turn_count(messages: list[dict[str, Any]]) -> int:
    """统计轮次（每次 user 消息开始新轮，与 compressor 逻辑一致）。"""
    turns = 0
    for m in messages:
        if m.get("role") == "user" and not is_tool_chain_msg(m):
            turns += 1
    return turns


def _list_sessions(runtime_db: str) -> list[dict]:
    if not os.path.exists(runtime_db):
        return []
    conn = sqlite3.connect(runtime_db)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT s.id, s.profile_id, s.user_id, s.message_count,
                      s.created_at, s.updated_at, s.ended_at,
                      COUNT(m.id) as msg_count
               FROM sessions s
               LEFT JOIN messages m ON m.session_id = s.id
               GROUP BY s.id
               ORDER BY s.updated_at DESC"""
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="上下文完整性离线重放巡检")
    parser.add_argument("--session", help="只重放指定 session_id")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    parser.add_argument(
        "--runtime-db", default=None, help="runtime.db 路径（覆盖环境变量/默认）"
    )
    parser.add_argument(
        "--audit-db", default=None, help="audit.db 路径（覆盖环境变量/默认）"
    )
    args = parser.parse_args()

    runtime_db = args.runtime_db or _default_db(
        "runtime.db", "SHEPHERD_RUNTIME_DB_PATH"
    )
    audit_db = args.audit_db or _default_db("audit.db", "SHEPHERD_AUDIT_DB_PATH")

    if not os.path.exists(runtime_db):
        print(f"❌ runtime.db 不存在: {runtime_db}", file=sys.stderr)
        return 1

    if args.session:
        session_ids = [args.session]
    else:
        sessions = _list_sessions(runtime_db)
        session_ids = [s["id"] for s in sessions]
        if not session_ids:
            print("无会话可重放")
            return 0

    reports = []
    for sid in session_ids:
        reports.append(replay_session(sid, runtime_db, audit_db))

    if args.json:
        print(
            json.dumps(
                [
                    {
                        "session_id": r.session_id,
                        "stats": r.stats,
                        "issues": r.issues,
                    }
                    for r in reports
                ],
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    # 文本报告
    n_error = sum(1 for r in reports if r.has_errors)
    n_warn = sum(1 for r in reports if any(i["severity"] == "warn" for i in r.issues))
    print("=" * 70)
    print("上下文完整性离线重放巡检报告")
    print(f"runtime.db: {runtime_db}")
    print(f"audit.db:   {audit_db}")
    print(f"会话数: {len(reports)}  |  error: {n_error}  |  warn: {n_warn}")
    print("=" * 70)

    for r in reports:
        flag = "❌" if r.has_errors else ("⚠️" if any(
            i["severity"] == "warn" for i in r.issues
        ) else "✅")
        print(
            f"\n{flag} {r.session_id}"
            f"  msgs={r.stats.get('message_count', 0)}"
            f" turns={r.stats.get('turn_count', 0)}"
            f" comp={r.stats.get('compression_batches', 0)}"
            f" checks={r.stats.get('context_check_count', 0)}"
        )
        for issue in r.issues:
            print(f"   [{issue['severity']}] {issue['code']}: {issue['message']}")

    print("\n" + "=" * 70)
    print("完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
