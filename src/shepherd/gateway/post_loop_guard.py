"""Post-Loop Guard — 响应拦截器 + 工具调用审计 · Response Interceptor.

在 LLM 响应送达用户前进行交叉验证。Cross-validates LLM response against
the flow manifest and actual tool call audit trail before delivery.

Design: 防幻觉守卫 (Hallucination Guard) §三
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from shepherd.gateway.flow_manifest import FlowManifest

# ═══════════════════════════════════════════════════════
# Data Models
# ═══════════════════════════════════════════════════════

class ViolationSeverity(Enum):
    CRITICAL = "critical"   # 必须拦截 · Must block
    WARNING = "warning"     # 追加标记 · Append warning
    INFO = "info"           # 仅记录日志 · Log only


class GuardDecision(Enum):
    PASS = "pass"           # 通过，直接送达 · Pass through
    APPEND = "append"       # 通过，但追加修正信息 · Append reminder
    RETRY = "retry"         # 拦截，触发一次自查重试（仅一次）· Trigger one retry
    BLOCKED = "blocked"     # 硬拦截，重试后仍违规 · Hard block after retry exhausted


@dataclass
class GuardViolation:
    severity: ViolationSeverity
    rule_id: str            # R1 | R2 | R3 | R4-Dedup
    step_id: int            # 对应流程步骤号
    tool_name: str           # 涉及的工具名
    detail: str              # 人类可读描述
    evidence: str = ""       # 触发检测的具体文本片段


@dataclass
class GuardResult:
    decision: GuardDecision
    violations: list[GuardViolation] = field(default_factory=list)
    audit_message: str = ""       # 展示给用户的审计消息（工具调用形式）
    retry_context: str = ""       # 注入给 Agent 的重试上下文
    appendix: str = ""            # APPEND 时的追加文本

    @property
    def passed(self) -> bool:
        return self.decision == GuardDecision.PASS


# ═══════════════════════════════════════════════════════
# 声称检测 · Claim Detection (Heuristic)
# ═══════════════════════════════════════════════════════

# 完成声明模式 — 正则匹配 LLM 回复中声称完成某操作的文本
# 注意：这些模式必须精确，避免误判
# 原则：只匹配「确定性的完成声明」，不匹配「进行中的描述」

_COMPLETION_PATTERNS = [
    # 中文：明确的完成/成功声明
    r"已(成功)?写入(共享记忆|共享层|数据库)",
    r"已(成功)?保存(到|至)(共享|记忆|数据库)",
    r"已(成功)?发送(共享信号|通知)",
    r"已(成功)?记录(到|至)(共享层|数据库)",
    r"共享记忆.*已(更新|写入|保存)",
    r"已完成.*(写入|保存|步骤)",
    r"(写入|保存|记录)已完成",
    r"操作(已)?成功",
    r"✅.*(写入|保存|完成)",
    # 英文：明确的完成/成功声明
    r"(successfully|has been)\s+(written|saved|stored|sent)",
    r"shared memory.*(updated|written|saved)",
    r"signal.*(sent|written)\s+(to|successfully)",
    r"operation\s+(completed|succeeded)",
]
_COMPLETION_RE = [re.compile(p, re.IGNORECASE) for p in _COMPLETION_PATTERNS]

# 成功声明模式（更窄，只匹配明确的成功断言）
_SUCCESS_PATTERNS = [
    r"成功",
    r"success(fully)?",
    r"ok\b",
    r"没问题",
    r"no\s+error",
    r"一切正常",
    r"all\s+good",
]
_SUCCESS_RE = [re.compile(p, re.IGNORECASE) for p in _SUCCESS_PATTERNS]

# 排除模式：不算是「声称完成」
_NOT_COMPLETION_PATTERNS = [
    # 进行中/计划中的表述
    r"(正在|即将|准备|需要).*(写入|保存|发送)",
    r"(让我|我来|我会).*(写入|保存|发送)",
    r"(需要|应该|可以).*(写入|保存|发送)",
    r"(going to|will|need to|should)\s+(write|save|send)",
    # 否定表述
    r"(未能|无法|不能|失败).*(写入|保存|发送)",
    r"(failed|unable|cannot|could not)\s+(write|save|send)",
    # 条件表述
    r"如果.*就.*(写入|保存)",
    r"if.*then\s+(write|save)",
]
_NOT_COMPLETION_RE = [re.compile(p, re.IGNORECASE) for p in _NOT_COMPLETION_PATTERNS]


def _claims_completion(response_text: str, step_description: str) -> tuple[bool, str]:
    """检测 LLM 是否声称完成某步骤。

    返回 (是否声称完成, 匹配到的文本片段)。

    算法：
    1. 用完成模式匹配
    2. 检查该匹配是否被排除模式覆盖
    3. 返回第一个未被排除的匹配
    """
    for pattern in _COMPLETION_RE:
        m = pattern.search(response_text)
        if m:
            matched_text = m.group(0)
            # 检查是否被排除模式覆盖
            excluded = False
            for ex_pattern in _NOT_COMPLETION_RE:
                ex_m = ex_pattern.search(response_text)
                if ex_m and ex_m.start() <= m.start() <= ex_m.end():
                    excluded = True
                    break
            if not excluded:
                return True, matched_text
    return False, ""


def _claims_success(response_text: str) -> tuple[bool, str]:
    """检测 LLM 是否声称操作成功。"""
    for pattern in _SUCCESS_RE:
        m = pattern.search(response_text)
        if m:
            return True, m.group(0)
    return False, ""


# ═══════════════════════════════════════════════════════
# R4-Dedup · 新增代码声明检测 (New-code Claim Detection)
# ═══════════════════════════════════════════════════════
# 设计: docs/design/coding-flow.md（护栏二：R4 审计拦截）
# 触发条件：manifest 为 coding-flow
# 判定：LLM 响应含「新增/创建/实现/新函数/新模块」等确定性新增声明，
#       但本轮审计轨迹（audit_trail）无 search_files 调用记录 → 违规（CRITICAL）
# 防误伤：纯修改/修复/改文案的表述不含新增声明词 → 不触发。
#         计划/询问/需求转述（需要/将/是否/建议…新增）同样不触发。

# 新增声明模式 — 匹配「确定性的新增/创建/实现已完成」类表述
_NEW_CODE_CLAIM_PATTERNS = [
    # 中文：新增/创建 的确定式（了/一个/的 紧跟）
    r"新增(了|一个|了?一个)?",
    r"创建(了|一个|了?一个)?",
    # 实现 的完成式（实现X → 匹配；「实现思路/需要实现」由排除模式去除）
    r"实现(了|完成|出)",
    # 新函数/新模块/新工具/新功能 等明确的新增对象
    r"新(函数|模块|工具|功能|文件|接口)",
    # 已/已经 + 完成动词 的强声明
    r"(?:已|已经)(?:新增|创建|实现|写好|完成|搭建)",
    # 写/编写 + 完成助词 + 新增对象
    r"(?:写|编写)(?:好|完|了).{0,6}(?:函数|模块|工具|功能|文件|类)",
]
_NEW_CODE_CLAIM_RE = [re.compile(p) for p in _NEW_CODE_CLAIM_PATTERNS]

# 排除模式：计划/询问/需求转述等非「已完成新增」语境
_NEW_CODE_NOT_CLAIM_PATTERNS = [
    # 未然/义务/建议类
    r"(?:正在|即将|准备|打算|计划|需要|应该|可以|希望|建议|考虑|要).{0,8}(?:新增|创建|实现)",
    r"(?:让我|我来|我会|我将|下一步).{0,10}(?:新增|创建|实现)",
    # 需求转述 / 询问
    r"(?:用户|需求|目标|要求|任务|对方).{0,12}(?:新增|创建|实现)",
    r"(?:是否|要不要|需不需要|能不能|是否需要).{0,10}(?:新增|创建|实现)",
    # 名词化用法（实现思路/新增需求/创建方案 等）
    r"(?:新增|创建|实现).{0,12}(?:的思路|的方式|的方案|需求|目标|任务|计划)",
    # 英文：未然/义务类
    r"(?:going to|will|need to|plan to|would like to|about to)\s+(?:add|create|implement)",
    r"(?:should|can|could|may)\s+(?:add|create|implement)",
]
_NEW_CODE_NOT_CLAIM_RE = [re.compile(p) for p in _NEW_CODE_NOT_CLAIM_PATTERNS]


def _claims_new_code(response_text: str) -> tuple[bool, str]:
    """检测 LLM 是否声称本轮「新增/创建/实现了代码」。

    返回 (是否声称新增, 匹配到的文本片段)。
    只匹配确定性的新增声明；计划/询问/需求转述由排除模式过滤。
    """
    for pattern in _NEW_CODE_CLAIM_RE:
        m = pattern.search(response_text)
        if m:
            matched_text = m.group(0)
            excluded = False
            for ex_pattern in _NEW_CODE_NOT_CLAIM_RE:
                ex_m = ex_pattern.search(response_text)
                if ex_m and ex_m.start() <= m.start() < ex_m.end():
                    excluded = True
                    break
            if not excluded:
                return True, matched_text
    return False, ""


def _has_search_call(audit_trail: list) -> bool:
    """本轮审计轨迹中是否出现过代码搜索类工具调用。

    查重动作的可靠证据 = search_files 真实调用记录（模型无法伪造）。
    设计 §3.2：审计轨迹（Audit Trail）是工具调用记录，比口头声明可靠。
    """
    for call in audit_trail:
        tool_name = getattr(call, "tool_name", "")
        if tool_name == "search_files":
            return True
    return False


# ═══════════════════════════════════════════════════════
# PostLoopGuard
# ═══════════════════════════════════════════════════════

class PostLoopGuard:
    """Post-Loop 响应拦截器 · Response Interceptor.

    在 LLM 响应生成后、送达飞书前执行交叉验证。
    Cross-validates LLM response against flow manifest and audit trail.

    Audit logging: results are persisted to SQLite via AuditLogger for diagnostics.
    """

    def __init__(self, audit_logger: Optional["AuditLogger"] = None):
        self._audit_logger = audit_logger

    def check(
        self,
        response_text: str,
        manifest: Optional[FlowManifest],
        audit_trail: list[Any],
        session_id: str = "",
    ) -> GuardResult:
        """主入口：交叉验证 LLM 响应。

        Args:
            response_text: LLM 生成的最终回复
            manifest: Flow Enforcer 生成的工具调用需求清单
            audit_trail: 本轮对话中实际发生的工具调用记录
            session_id: 会话 ID（用于审计日志）

        Returns:
            GuardResult: 包含决策、违规列表、附加文本
        """
        # 无 manifest → 无需验证
        if manifest is None or not manifest.required_tool_calls:
            return GuardResult(decision=GuardDecision.PASS)

        violations: list[GuardViolation] = []
        required = manifest.required_tool_calls
        flow_name = manifest.flow_name

        for req in required:
            # ── R1: 工具是否被调用？ ──
            actual_call = self._find_in_trail(audit_trail, req.tool_name)

            if actual_call is None:
                # 工具根本没被调用
                claimed, evidence = _claims_completion(response_text, req.checkpoint or "")
                if claimed:
                    violations.append(GuardViolation(
                        severity=ViolationSeverity.CRITICAL,
                        rule_id="R1",
                        step_id=req.step_id,
                        tool_name=req.tool_name,
                        detail=(
                            f"声称完成了 step_{req.step_id}（工具: {req.tool_name}），"
                            f"但该工具在本轮对话中未被调用。"
                        ),
                        evidence=evidence,
                    ))
                continue

            # ── R2: 工具调用是否成功？ ──
            if not getattr(actual_call, 'success', False):
                claimed_success, evidence = _claims_success(response_text)
                if claimed_success:
                    error_msg = getattr(actual_call, 'error', 'unknown')
                    violations.append(GuardViolation(
                        severity=ViolationSeverity.CRITICAL,
                        rule_id="R2",
                        step_id=req.step_id,
                        tool_name=req.tool_name,
                        detail=(
                            f"声称 {req.tool_name} 操作成功，"
                            f"但实际调用失败: {error_msg}"
                        ),
                        evidence=evidence,
                    ))
                continue

            # ── R3: 检查点是否满足？ ──
            if req.checkpoint:
                checkpoint_met = self._evaluate_checkpoint(
                    getattr(actual_call, 'result', None),
                    req.checkpoint,
                )
                if not checkpoint_met:
                    violations.append(GuardViolation(
                        severity=ViolationSeverity.WARNING,
                        rule_id="R3",
                        step_id=req.step_id,
                        tool_name=req.tool_name,
                        detail=(
                            f"{req.tool_name} 调用完成，"
                            f"但检查点不满足: {req.checkpoint}"
                        ),
                    ))

        # ── R4-Dedup: coding-flow 声称新增但无查重动作 ──
        # 设计: docs/design/coding-flow.md（护栏二）
        # 判定: coding-flow 响应含「新增/创建/实现/新函数/新模块」确定性声明词，
        #       但本轮审计轨迹无 search_files 调用记录 → 违规（CRITICAL，与 R1 同级）
        # 防误伤: 纯修改/修复/改文案不触发（不含新增声明词）；
        #         计划/询问/需求转述（需要/将/是否新增）也不触发。
        if flow_name == "coding-flow":
            claimed_new, evidence = _claims_new_code(response_text)
            if claimed_new and not _has_search_call(audit_trail):
                violations.append(GuardViolation(
                    severity=ViolationSeverity.CRITICAL,
                    rule_id="R4-Dedup",
                    step_id=1,
                    tool_name="search_files",
                    detail=(
                        "coding-flow 响应声称「新增/创建/实现了代码」，但本轮审计轨迹中"
                        "没有 search_files 调用记录——无法确认已查过现有代码是否已有等价实现。"
                        "请先实际调用 search_files 搜索确认无等价实现，再声称新增。"
                    ),
                    evidence=evidence,
                ))

        # ── 决策 · Decision ──
        criticals = [v for v in violations if v.severity == ViolationSeverity.CRITICAL]
        warnings = [v for v in violations if v.severity == ViolationSeverity.WARNING]

        # ── 审计日志 · Audit Log ──
        self._log_audit(session_id, flow_name, required, audit_trail, violations)

        if criticals:
            return GuardResult(
                decision=GuardDecision.RETRY,
                violations=violations,
                audit_message=self._build_audit_message(criticals),
                retry_context=self._build_retry_context(criticals, manifest.flow_name),
            )
        elif warnings:
            return GuardResult(
                decision=GuardDecision.APPEND,
                violations=violations,
                appendix=self._build_appendix(warnings),
            )
        else:
            return GuardResult(decision=GuardDecision.PASS)

    # ── 辅助方法 · Helpers ──

    def _find_in_trail(self, audit_trail: list, tool_name: str) -> Any:
        """在审计追踪中查找指定工具的调用记录。从最近开始。"""
        for call in reversed(audit_trail):
            if getattr(call, 'tool_name', '') == tool_name:
                return call
        return None

    def _evaluate_checkpoint(self, result: Any, checkpoint: str) -> bool:
        """粗略评估检查点条件（简单字符串匹配）。"""
        if result is None:
            return False
        result_str = str(result).lower()
        checkpoint_lower = checkpoint.lower()

        if "status: ok" in checkpoint_lower or "status:ok" in checkpoint_lower:
            return "ok" in result_str or '"status":"ok"' in result_str.replace(" ", "")
        if "status: success" in checkpoint_lower:
            return "success" in result_str
        if "非空" in checkpoint or "non-empty" in checkpoint_lower:
            return bool(result_str.strip())
        if "返回" in checkpoint or "return" in checkpoint_lower:
            keywords = re.findall(r'["\']?(\w+)["\']?', checkpoint)
            return any(kw.lower() in result_str for kw in keywords if len(kw) > 2)

        return True  # 无法评估 → 默认通过（避免误判）

    def _build_audit_message(self, criticals: list[GuardViolation]) -> str:
        """构建展示给用户的审计消息 · Audit message for user."""
        violations_desc = "；".join(
            f"{v.tool_name}: {v.detail[:80]}" for v in criticals
        )
        return (
            f"⚠️ **自查：工具调用日志未通过** · Audit Failed\n"
            f"{violations_desc}\n"
            f"正在重新检查… · Re-checking…"
        )

    def _build_retry_context(
        self, criticals: list[GuardViolation], flow_name: str
    ) -> str:
        """构建注入给 Agent 的重试上下文 · Retry feedback for Agent."""
        lines = [
            "## ⚠️ 工具调用审计结果 · Tool Call Audit Result",
            "",
            f"你在执行「{flow_name}」流程时，以下工具调用的审计未通过：",
            "",
        ]
        for v in criticals:
            lines.append(f"- **{v.rule_id}** — {v.detail}")
            if v.evidence:
                lines.append(f"  > 你的回复中声称: 「{v.evidence}」")
        lines.extend([
            "",
            "**请重新处理，确保：**",
            "1. 实际调用所有要求的工具（不是描述你会调用，是真正调用）",
            "2. 验证工具返回结果后再在回复中声称完成",
            "3. 如果工具调用失败，如实报告失败，不要编造成功结果",
            "",
            "这是你的第二次（也是最后一次）机会。请如实处理。",
        ])
        return "\n".join(lines)

    def _build_appendix(self, warnings: list[GuardViolation]) -> str:
        """构建 WARN 时的追加文本。"""
        lines = [
            "---",
            "## ⚠️ 流程提醒 · Flow Reminder",
        ]
        for v in warnings:
            lines.append(f"- {v.detail}")
        return "\n".join(lines)

    def _log_audit(
        self,
        session_id: str,
        flow_name: str,
        required: list,
        audit_trail: list,
        violations: list[GuardViolation],
    ) -> None:
        """Write audit log for each required tool call · 为每个必需工具调用写审计日志。

        Non-blocking — failures are silently ignored.
        """
        if not self._audit_logger or not session_id:
            return

        # Build a set of tool names with violations for quick lookup
        violated_tools: dict[str, list[GuardViolation]] = {}
        for v in violations:
            violated_tools.setdefault(v.tool_name, []).append(v)

        try:
            for req in required:
                tool_name = req.tool_name
                tool_violations = violated_tools.get(tool_name, [])

                if tool_violations:
                    # Has violations → log with details
                    for v in tool_violations:
                        self._audit_logger.log(
                            session_id=session_id,
                            flow_name=flow_name,
                            tool_name=tool_name,
                            success=False,
                            error=v.detail,
                            violations=[{
                                "rule_id": v.rule_id,
                                "severity": v.severity.value,
                                "detail": v.detail,
                                "evidence": v.evidence,
                            }],
                        )
                else:
                    # No violations → check if tool was called successfully
                    actual_call = self._find_in_trail(audit_trail, tool_name)
                    if actual_call and getattr(actual_call, 'success', False):
                        self._audit_logger.log(
                            session_id=session_id,
                            flow_name=flow_name,
                            tool_name=tool_name,
                            success=True,
                            error="",
                            violations=[],
                        )
                    elif actual_call:
                        # Tool called but failed (no R2 claim detected)
                        error_msg = getattr(actual_call, 'error', 'unknown')
                        self._audit_logger.log(
                            session_id=session_id,
                            flow_name=flow_name,
                            tool_name=tool_name,
                            success=False,
                            error=str(error_msg),
                            violations=[],
                        )

            # ── R4-Dedup 等非 manifest 工具违规：单独落审计 ──
            # 违规涉及的工具不在 required 列表时（如 R4 的 search_files），
            # 上面的 required 循环不会写到 → 这里兜底补一条。
            required_names = {req.tool_name for req in required}
            for v in violations:
                if v.tool_name in required_names:
                    continue  # 已由 required 循环记录
                self._audit_logger.log(
                    session_id=session_id,
                    flow_name=flow_name,
                    tool_name=v.tool_name,
                    success=False,
                    error=v.detail,
                    violations=[{
                        "rule_id": v.rule_id,
                        "severity": v.severity.value,
                        "detail": v.detail,
                        "evidence": v.evidence,
                    }],
                )
        except Exception:
            pass  # 审计日志写入失败不阻塞主流程 · Audit log failure is non-blocking


# ═══════════════════════════════════════════════════════
# 审计日志持久化器 · Audit Log Persistence
# ═══════════════════════════════════════════════════════

class AuditLogger:
    """审计日志持久化器 · Audit Log Persistence.

    Writes Guard check results to SQLite for diagnostics and traceability.
    Non-blocking — failures do not affect the main flow.
    Auto-cleans records older than 30 days on log() calls.

    Table: tool_call_audit
      session_id  TEXT     — 会话 ID · Session identifier
      flow_name   TEXT     — 流程名称 · Flow name from FlowManifest
      tool_name   TEXT     — 工具名称 · Tool name
      success     INTEGER  — 0/1 — 工具调用是否成功 · Whether the tool call succeeded
      error       TEXT     — 错误信息 · Error message (empty if success)
      violations  TEXT     — JSON array of GuardViolation dicts
      created_at  TEXT     — ISO 8601 timestamp
    """

    TABLE_NAME = "tool_call_audit"
    RETENTION_DAYS = 30

    def __init__(self, db_path: str):
        self._db_path = os.path.expanduser(db_path)
        self._ensure_table()
        self._last_cleanup = 0.0  # 上次清理时间戳 · Last cleanup timestamp

    def _ensure_table(self) -> None:
        """Create the audit table if it doesn't exist · 创建审计表（如不存在）。"""
        try:
            conn = sqlite3.connect(self._db_path)
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS {self.TABLE_NAME} (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    flow_name TEXT NOT NULL DEFAULT '',
                    tool_name TEXT NOT NULL,
                    success INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',
                    violations TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
            """)
            conn.execute(f"""
                CREATE INDEX IF NOT EXISTS idx_audit_session
                ON {self.TABLE_NAME}(session_id)
            """)
            conn.execute(f"""
                CREATE INDEX IF NOT EXISTS idx_audit_created
                ON {self.TABLE_NAME}(created_at)
            """)
            conn.commit()
            conn.close()
        except Exception:
            pass  # 表创建失败不阻塞 · Table creation failure is non-blocking

    def log(
        self,
        session_id: str,
        flow_name: str,
        tool_name: str,
        success: bool,
        error: str = "",
        violations: list[dict] | None = None,
    ) -> None:
        """Write one audit record · 写入一条审计记录。

        Non-blocking — silently ignores all errors.
        """
        try:
            conn = sqlite3.connect(self._db_path)
            conn.execute(
                f"""INSERT INTO {self.TABLE_NAME}
                    (session_id, flow_name, tool_name, success, error, violations)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    session_id,
                    flow_name,
                    tool_name,
                    1 if success else 0,
                    error,
                    json.dumps(violations or [], ensure_ascii=False),
                ),
            )
            conn.commit()
            conn.close()
        except Exception:
            pass  # 写入失败不阻塞主流程 · Write failure is non-blocking

        # Periodic cleanup — once per hour
        now = time.time()
        if now - self._last_cleanup > 3600:
            self._last_cleanup = now
            self.cleanup()

    def cleanup(self, retention_days: int = RETENTION_DAYS) -> int:
        """Delete records older than retention_days · 清理过期记录。

        Returns number of deleted rows.
        """
        try:
            conn = sqlite3.connect(self._db_path)
            cursor = conn.execute(
                f"""DELETE FROM {self.TABLE_NAME}
                    WHERE created_at < datetime('now', ?)""",
                (f"-{retention_days} days",),
            )
            deleted = cursor.rowcount
            conn.commit()
            conn.close()
            return deleted
        except Exception:
            return 0
