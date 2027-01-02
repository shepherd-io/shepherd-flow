"""上下文完整性运行时检查器 — P1 `model-visible means logged`（装配层）。

ContextChecker 是 loop.py 捕获点与 comparator 纯函数之间的桥：
1. 每次 llm.chat() 前由 agent_loop 调用 check_before_chat()
2. 从 runtime.db 重读该 session 的日志消息（只读，不动写入逻辑）
3. 从 audit.db 读压缩批次记录；若本次请求发生压缩（ctx.compression），先落 compression_batches
4. 调 comparator.run_all_checks() 执行规则 A/B/C
5. 结果写入 audit.db context_check 表（每次 LLM 请求 1 条主记录）
6. mismatch → stderr `[context-check] ❌ mismatch: ...`（不阻断主流程）

所有异常都被吞掉：上下文校验绝不影响正常对话（先积累数据，评估误报率）。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
import time
from typing import Any, Optional

from .comparator import (
    CheckResult,
    hash_system_prompt,
    run_all_checks,
    summarize,
)
from .history_marker import normalize_history_content

logger = logging.getLogger("shepherd.context.checker")

# 校验失败连续 N 次后提示升级（看板任务暂不做，先观察误报率）
MISMATCH_ESCALATION_THRESHOLD = 3


class ContextChecker:
    """运行时上下文校验器。

    Args:
        audit_logger: AuditLogger 实例（写 context_check / compression_batches）。
        runtime_db_path: runtime.db 路径（默认 ~/.shepherd/data/runtime.db，
            可用 SHEPHERD_RUNTIME_DB_PATH 覆盖——与 SHEPHERD_AUDIT_DB_PATH 一致）。
        protected_recent_turns: 保护区轮数（规则 C）。
        enable_rule_c: 是否启用反向完备性（默认开）。
        enable_turn_step_pairing: 是否启用 Turn/Step 配对校验（P2，默认开）。
        enable_in_turn_tool_accounting: 是否启用回合内工具调用守恒校验
            （0.9.2 · #582，默认开；与 ``turn_step_pairing`` 相互独立）。
    """

    def __init__(
        self,
        audit_logger: Any = None,
        runtime_db_path: Optional[str] = None,
        *,
        protected_recent_turns: int = 5,
        enable_rule_c: bool = True,
        enable_turn_step_pairing: bool = True,
        enable_in_turn_tool_accounting: bool = True,
    ) -> None:
        self._audit = audit_logger
        if runtime_db_path is None:
            runtime_db_path = os.environ.get(
                "SHEPHERD_RUNTIME_DB_PATH",
                os.path.expanduser("~/.shepherd/data/runtime.db"),
            )
        self._runtime_db_path = runtime_db_path
        self.protected_recent_turns = protected_recent_turns
        self.enable_rule_c = enable_rule_c
        self.enable_turn_step_pairing = enable_turn_step_pairing
        self.enable_in_turn_tool_accounting = enable_in_turn_tool_accounting

    # ── 主入口（loop.py 捕获点调用）────────────────────

    def check_before_chat(
        self,
        *,
        session_id: str,
        turn: int,
        messages: list[dict[str, Any]],
        system_prompt: Optional[str] = None,
        tools: Optional[list[dict[str, Any]]] = None,
        user_message: str = "",
        ctx: Any = None,
    ) -> CheckResult:
        """执行一次上下文完整性校验（非阻断）。

        Args:
            session_id: 当前会话 ID。
            turn: 当前 turn 号（1-based）。
            messages: 即将发给 LLM 的 messages 列表。
            system_prompt: system prompt 全文（用于哈希签名）。
            tools: 工具 schema 列表（用于签名）。
            user_message: 当前轮 user 消息文本（白名单例外）。
            ctx: AgentContext（若压缩发生，其 compression 字段会被记录）。
        """
        if not self._audit:
            return CheckResult(
                check_type="capture", status="error", detail="no audit logger"
            )

        # 0. 记录压缩批次（若本次请求发生压缩）——先落账再校验
        compression_batches: list[dict[str, Any]] = []
        try:
            compression_batches = self._audit.get_compression_batches(session_id)
        except Exception as exc:  # pragma: no cover
            logger.debug("get_compression_batches failed: %s", exc)

        if ctx is not None:
            try:
                comp = getattr(ctx, "compression", None)
                if comp and getattr(comp, "compression_id", ""):
                    # 避免重复记录同一批次（loop 内多次 llm.chat 同一次压缩）
                    existing_ids = {b.get("compression_id") for b in compression_batches}
                    if comp.compression_id not in existing_ids:
                        # 0.9.2 · #582：两个守恒计数与批次**同一次落账**，不能只写
                        # 计数到内存（否则检查器有记录却没计数 = 遗漏）。
                        dropped_calls = int(
                            getattr(comp, "dropped_tool_calls", 0) or 0
                        )
                        accounted_calls = int(
                            getattr(comp, "accounted_tool_calls", 0) or 0
                        )
                        self._audit.log_compression_batch(
                            session_id=session_id,
                            compression_id=comp.compression_id,
                            turn_range=getattr(comp, "turn_range", ""),
                            summary_preview=(
                                getattr(comp, "summary", "") or ""
                            )[:200],
                            dropped_tool_calls=dropped_calls,
                            accounted_tool_calls=accounted_calls,
                        )
                        compression_batches.append(
                            {
                                "compression_id": comp.compression_id,
                                "turn_range": getattr(comp, "turn_range", ""),
                                "dropped_tool_calls": dropped_calls,
                                "accounted_tool_calls": accounted_calls,
                            }
                        )
            except Exception as exc:  # pragma: no cover
                logger.debug("compression batch record failed: %s", exc)

        # 0.9.2 · #582-fix：本次 run 的「当前批次」id（ctx.compression）
        # —— 动作账本只活当前 run：只有**当前批次**有回合内丢弃才要求 system
        # 提示带账本区块；旧批次（前几个 run 留在 compression_batches 里）只
        # 查计数守恒，不得拿它要求当前 run 的账本（防跨 run 误报）。
        # ctx 由调用方传了但没有压缩 ⇒ ""（本次 run 没有压缩批次）。
        current_compression_id: str | None = None
        if ctx is not None:
            _cur_comp = getattr(ctx, "compression", None)
            current_compression_id = (
                str(getattr(_cur_comp, "compression_id", "") or "")
                if _cur_comp is not None else ""
            )

        # 1. 读 runtime.db 日志消息（只读）
        log_messages: list[dict[str, Any]] = []
        db_error = ""
        # runtime.db 不存在（测试隔离 / 未启用持久化）→ 跳过，不算 mismatch
        if not os.path.exists(self._runtime_db_path):
            try:
                self._audit.log_context_check(
                    session_id=session_id,
                    turn_number=turn,
                    check_type="capture",
                    status="skipped",
                    detail=f"runtime.db not found: {self._runtime_db_path}",
                )
            except Exception:  # pragma: no cover
                pass
            return CheckResult(
                check_type="capture",
                status="skipped",
                detail=f"runtime.db not found: {self._runtime_db_path}",
            )
        try:
            log_messages = self._load_log_messages(session_id)
        except Exception as exc:
            db_error = str(exc)
            logger.warning(
                "[context-check] runtime.db read failed (session=%s): %s",
                session_id, exc,
            )

        # 2. 执行对比
        try:
            results = run_all_checks(
                messages,
                log_messages,
                current_user_text=user_message or None,
                compression_batches=compression_batches,
                protected_recent_turns=self.protected_recent_turns,
                enable_rule_c=self.enable_rule_c,
                enable_turn_step_pairing=self.enable_turn_step_pairing,
                # 0.9.2 · #582：动作账本区块是否可见只能看 system 提示原文，
                # 不能靠 summary_preview 的截断文本（设计 §3.5）。
                system_prompt=system_prompt,
                enable_in_turn_tool_accounting=self.enable_in_turn_tool_accounting,
                current_compression_id=current_compression_id,
            )
        except Exception as exc:  # pragma: no cover
            # 对比逻辑自身异常 → 记录 error，不阻断
            self._audit.log_context_check(
                session_id=session_id,
                turn_number=turn,
                check_type="capture",
                status="error",
                detail=f"comparator failed: {exc}",
            )
            return CheckResult(
                check_type="capture", status="error", detail=str(exc)
            )

        # 3. 写 context_check 表（每次 LLM 请求 1 条主记录）
        status, detail = summarize(results)
        detail_extra = f" | db_error={db_error}" if db_error else ""
        try:
            self._audit.log_context_check(
                session_id=session_id,
                turn_number=turn,
                check_type="capture",
                status=status,
                detail=(
                    f"system={hash_system_prompt(system_prompt or '') or '-'} "
                    f"tools={len(tools or [])} "
                    f"msgs={len(messages)} log={len(log_messages)} | {detail}"
                    f"{detail_extra}"
                ),
            )
        except Exception as exc:  # pragma: no cover
            logger.warning("[context-check] write failed: %s", exc)

        # 3b. P2：Turn/Step 配对校验单独落账（check_type='turn_step_pairing'）
        # 与主 capture 记录并存：每次 LLM 请求各 1 条，便于按类型检索。
        pairing_results = [
            r for r in results if r.check_type == "turn_step_pairing"
        ]
        if self.enable_turn_step_pairing and pairing_results:
            for pr in pairing_results:
                try:
                    self._audit.log_context_check(
                        session_id=session_id,
                        turn_number=turn,
                        check_type=pr.check_type,
                        status=pr.status,
                        detail=pr.detail,
                    )
                except Exception as exc:  # pragma: no cover
                    logger.warning(
                        "[context-check] pairing record failed: %s", exc
                    )

        # 3c. 0.9.2 · #582：回合内工具调用守恒单独落账（check_type='in_turn_tool_accounting'）
        # 与 turn_step_pairing 相互独立（不改它的原职责）：每次 LLM 请求各 1 条。
        accounting_results = [
            r for r in results if r.check_type == "in_turn_tool_accounting"
        ]
        if self.enable_in_turn_tool_accounting and accounting_results:
            for ar in accounting_results:
                try:
                    self._audit.log_context_check(
                        session_id=session_id,
                        turn_number=turn,
                        check_type=ar.check_type,
                        status=ar.status,
                        detail=ar.detail,
                    )
                except Exception as exc:  # noqa: BLE001 - 落账失败不影响校验
                    logger.warning(
                        "[context-check] in-turn accounting record failed: %s", exc
                    )

        # 4. 告警（不阻断）
        if status == "mismatch":
            recent = 0
            try:
                recent = self._audit.count_recent_mismatches(
                    session_id, window_seconds=3600.0
                )
            except Exception:  # pragma: no cover
                pass
            print(
                f"[context-check] ❌ mismatch (session={session_id} turn={turn} "
                f"recent={recent}h): {detail}",
                file=sys.stderr, flush=True,
            )
            if recent >= MISMATCH_ESCALATION_THRESHOLD:
                print(
                    f"[context-check] ⚠️ 连续 {recent} 次 mismatch — 建议人工排查"
                    f"（上下文泄漏/重复注入/工具结果丢失）",
                    file=sys.stderr, flush=True,
                )

        # 汇总 CheckResult 返回（供调用方/测试断言）
        mismatches = [r for r in results if not r.is_ok]
        return CheckResult(
            check_type="capture",
            status=status,
            detail=detail,
            mismatches=[m for r in mismatches for m in r.mismatches],
        )

    # ── 内部：runtime.db 读取 ──────────────────────────

    def _load_log_messages(self, session_id: str) -> list[dict[str, Any]]:
        """从 runtime.db messages 表读取该 session 的 user/assistant 消息。

        只读：不改 messages 表。tool 链（P0 设计决定）不在 messages 表中，
        因此这里读到的就是「日志中的完整会话文本」。

        读视图与 ``gateway.core.SessionManager.load_messages`` 同源（#620）：
        每行 ``content`` 走 :func:`normalize_history_content` —— 存量原始
        ``(Agent error: …)`` 行归一成 ``AGENT_ERROR_HISTORY_MARKER``，与模型
        请求里的标记可比；普通正文逐字不变。
        """
        if not os.path.exists(self._runtime_db_path):
            return []
        conn = sqlite3.connect(self._runtime_db_path)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """SELECT id, session_id, role, content, is_compressed, compression_id
                   FROM messages
                   WHERE session_id = ?
                   ORDER BY id ASC""",
                (session_id,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                row = dict(r)
                row["content"] = normalize_history_content(row["role"], row["content"])
                out.append(row)
            return out
        finally:
            conn.close()


# ── 工厂 ────────────────────────────────────────────────

def create_context_checker(
    audit_logger: Any = None,
    runtime_db_path: Optional[str] = None,
) -> ContextChecker:
    """创建 ContextChecker（默认路径与 audit/runtime 环境变量约定一致）。"""
    return ContextChecker(
        audit_logger=audit_logger,
        runtime_db_path=runtime_db_path,
    )
