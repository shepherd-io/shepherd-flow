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
    """

    def __init__(
        self,
        audit_logger: Any = None,
        runtime_db_path: Optional[str] = None,
        *,
        protected_recent_turns: int = 5,
        enable_rule_c: bool = True,
        enable_turn_step_pairing: bool = True,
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
                        self._audit.log_compression_batch(
                            session_id=session_id,
                            compression_id=comp.compression_id,
                            turn_range=getattr(comp, "turn_range", ""),
                            summary_preview=(
                                getattr(comp, "summary", "") or ""
                            )[:200],
                        )
                        compression_batches.append(
                            {
                                "compression_id": comp.compression_id,
                                "turn_range": getattr(comp, "turn_range", ""),
                            }
                        )
            except Exception as exc:  # pragma: no cover
                logger.debug("compression batch record failed: %s", exc)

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
            return [dict(r) for r in rows]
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
