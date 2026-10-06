"""PerceptionLens 四级过滤管道。

L1 显式目标匹配 → L2 能力领域匹配 → L3 语义相关性 → L4 时效性。

Design: docs/design/perception.md
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from .signals import (
    PerceptionSignal,
    NewSkillSignal,
)

logger = logging.getLogger(__name__)


# ── 领域关键词 → 能力领域映射 ─────────────────────────
# 与 CapabilityMatrix 保持一致的映射表。
# 用于 L2：从信号文本中提取关键词以匹配 Agent 的能力领域。

DOMAIN_KEYWORD_MAP: dict[str, str] = {
    # Feishu/Lark
    "飞书":     "feishu-operations",  "feishu":     "feishu-operations",
    "lark":     "feishu-operations",  "bot":        "feishu-operations",
    "消息":     "feishu-operations",  "应用":       "feishu-operations",
    "权限":     "feishu-operations",  "scope":      "feishu-operations",
    "api":      "feishu-operations",
    # Code / dev
    "代码":     "code-review",   "code":       "code-review",
    "review":   "code-review",   "bug":        "code-review",
    "fix":      "code-review",   "测试":       "code-review",
    "test":     "code-review",   "重构":       "code-review",
    "refactor": "code-review",
    # Architecture
    "架构":     "architecture-design",  "architecture": "architecture-design",
    "设计":     "architecture-design",  "design":        "architecture-design",
    "方案":     "architecture-design",  "系统":          "architecture-design",
    # Process
    "流程":     "process-design",  "process":     "process-design",
    "workflow": "process-design",  "编排":        "process-design",
    "orchestration": "process-design",
    # ── 看板域已移除 · Kanban domain removed ──
    # 本框架**没有**可用的看板能力：`src/shepherd/kanban/` 从未接线到工具注册表，
    # 数据表恒为空。曾把「看板/kanban/任务/task」映射到 `kanban-protocol`，
    # 后果是**每次出现「任务」二字都可能把看板技能注入上下文**，教模型调用
    # 一个调不通的工具。同理不要把它映射到别的域：`任务` 是通用词，不足以判定
    # 任何专业域，映射本身就是过度解读。
    # 团队既定的任务推进方式见 `shepherd-story`（Story → Task → 牧笛派单）。
    #
    # Removed: the Kanban domain. The framework has no wired kanban capability,
    # and mapping the generic word "task" to it caused constant mis-injection.
    # Do not re-add; task routing lives in the Story/Flute path.
    # API tooling
    "工具":     "api-tooling",  "tool":     "api-tooling",
    "封装":     "api-tooling",  "wrap":     "api-tooling",
    "cli":      "api-tooling",  "command":  "api-tooling",
    "技能":     "api-tooling",
    # Teaching
    "教学":     "teaching",  "teach":    "teaching",
    "学习":     "teaching",  "learn":    "teaching",
    "课程":     "teaching",  "course":   "teaching",
    # Content
    "文章":     "content-creation",  "article":   "content-creation",
    "宣传":     "content-creation",  "promotion": "content-creation",
    "文案":     "content-creation",  "copy":      "content-creation",
    "视频":     "content-creation",  "video":     "content-creation",
    "内容":     "content-creation",  "content":   "content-creation",
    "创作":     "content-creation",  "create":    "content-creation",
    # DevOps
    "服务器":   "devops",  "server":  "devops",
    "部署":     "devops",  "deploy":  "devops",
    "安全":     "devops",  "security":"devops",
    "配置":     "devops",  "config":  "devops",
    "运维":     "devops",  "ops":     "devops",
    "监控":     "devops",  "monitor": "devops",
}


# ── PerceptionLens ────────────────────────────────────

class PerceptionLens:
    """Agent 的感知镜片。对共享层信号执行四级过滤，只保留相关的。

    Args:
        agent_profile: 本 Agent 的 profile_id
        capability_domains: 本 Agent 的能力领域列表

    Design: §4
    """

    # ── 时效性阈值 ────────────────────────────────

    FRESH_FULL_HOURS: int = 24      # 24h 内全量通过
    STALE_DISCARD_DAYS: int = 7     # 7 天后丢弃
    # 中间状态：通过但标记降优先级（由调用方处理）

    def __init__(self, agent_profile: str, capability_domains: list[str]):
        self.profile = agent_profile
        self.domains = capability_domains[:]  # defensive copy

    # ── 主入口 ───────────────────────────────────

    def filter(self, signals: list[PerceptionSignal]) -> list[PerceptionSignal]:
        """四级过滤管道。

        按 L1 → L2 → (L3 异步) → L4 顺序执行。
        注意：L3 是异步语义匹配，在此处返回需要 L3 评估的信号列表，
        调用方负责执行 LLM 评估后合并结果。

        L1 过滤规则：
        - target_agent == self.profile → explicit_target=True, 通过
        - target_agent != self.profile → 丢弃（给别人的信号）
        - target_agent is None → 通过（广播信号）

        Args:
            signals: 原始信号列表

        Returns:
            通过 L1/L2/L4 的信号列表（L3 需要额外处理）
        """
        if not signals:
            return []

        result = list(signals)

        # L1: 显式目标匹配 — 丢弃明确指定给别人的信号
        result = self._filter_l1(result)

        # L2: 能力领域匹配
        result = self._filter_l2(result)

        # L4: 时效性
        result = self._filter_l4(result)

        return result

    # ── L1: 显式目标匹配 ─────────────────────────

    def _filter_l1(
        self, signals: list[PerceptionSignal],
    ) -> list[PerceptionSignal]:
        """L1 过滤：丢弃明确指定给别人的信号，保留广播和匹配的信号。

        - target_agent == self.profile → explicit_target=True, 通过
        - assignee == self.profile → explicit_target=True, 通过
        - review_by == self.profile → explicit_target=True, 通过
        - target_agent 明确指定给别人 → 丢弃
        - target_agent is None → 通过（广播）
        """
        passed: list[PerceptionSignal] = []

        for s in signals:
            target = getattr(s, "target_agent", None)

            # Check explicit target match
            if target is not None and target == self.profile:
                s.explicit_target = True
                passed.append(s)
                continue

            # Check ProcessStepSignal.assignee
            assignee = getattr(s, "assignee", None)
            if assignee and assignee == self.profile:
                s.explicit_target = True
                passed.append(s)
                continue

            # Check DeliverableSignal.review_by
            review_by = getattr(s, "review_by", None)
            if review_by and review_by == self.profile:
                s.explicit_target = True
                passed.append(s)
                continue

            # target_agent is explicitly set to someone else → drop
            if target is not None and target != self.profile:
                logger.debug("L1: dropping signal with target='%s' (not us)", target)
                continue

            # target_agent is None → broadcast, pass through
            passed.append(s)

        logger.debug("L1: %d/%d signals passed explicit target filter",
                     len(passed), len(signals))
        return passed

    # ── L2: 能力领域匹配 ─────────────────────────

    def _filter_l2(self, signals: list[PerceptionSignal]) -> list[PerceptionSignal]:
        """L2 过滤：信号领域 ∈ 本 Agent 能力领域？

        通过关键词提取判断信号是否属于本 Agent 的能力范围。
        NewSkillSignal 直接使用其 relevant_domains 字段。
        """
        if not self.domains or not signals:
            return signals

        passed: list[PerceptionSignal] = []
        for s in signals:
            if s.explicit_target:
                # Already passed L1, don't modify
                s.domain_matched = True
                passed.append(s)
                continue

            signal_domains = self._extract_domains(s)
            if any(d in self.domains for d in signal_domains):
                s.domain_matched = True
                passed.append(s)
            else:
                # Don't drop yet — may be recovered by L3 semantic matching
                # But mark as not domain-matched
                passed.append(s)

        logger.debug("L2: %d signals after domain matching", len(passed))
        return passed

    def _extract_domains(self, signal: PerceptionSignal) -> set[str]:
        """从信号文本中提取领域关键词。"""
        # NewSkillSignal 有显式 relevant_domains
        if isinstance(signal, NewSkillSignal) and signal.relevant_domains:
            return set(signal.relevant_domains)

        text = signal.text_for_matching().lower()
        if not text:
            return set()

        domains: set[str] = set()
        for keyword, domain in DOMAIN_KEYWORD_MAP.items():
            if keyword in text:
                domains.add(domain)

        return domains

    # ── L3: 语义相关性（占位 — 由调用方异步执行）───

    def needs_l3(self, signal: PerceptionSignal) -> bool:
        """判断信号是否需要 L3 语义评估。

        L3 仅用于前两级都无法确定的信号：
        - 没有 explicit_target
        - 没有 domain_matched
        """
        return not signal.explicit_target and not signal.domain_matched

    def get_l3_candidates(
        self, signals: list[PerceptionSignal],
    ) -> list[PerceptionSignal]:
        """提取需要 L3 语义评估的信号子集。

        调用方应：1) 从原结果中移除这些信号；2) 异步调用 LLM；
        3) 将 LLM 判定为相关的信号合并回结果。
        """
        return [s for s in signals if self.needs_l3(s)]

    async def evaluate_l3(
        self,
        signals: list[PerceptionSignal],
        llm_call,
    ) -> list[PerceptionSignal]:
        """L3 语义相关性评估（异步，LLM 驱动）。

        对前两级无法确定的信号，用 LLM 做语义评估。

        Args:
            signals: 需要评估的信号列表
            llm_call: async callable(prompt: str) -> str — LLM 调用函数

        Returns:
            LLM 判定为相关的信号子集
        """
        if not signals:
            return []

        prompt = self._build_l3_prompt(signals)
        try:
            response = await llm_call(prompt)
            relevant_indices = self._parse_l3_response(response, len(signals))
        except Exception as exc:
            logger.warning("L3 semantic evaluation failed: %s", exc)
            return []  # Degrade gracefully — no signals pass L3 on error

        result = [signals[i] for i in relevant_indices if 0 <= i < len(signals)]
        logger.debug("L3: %d/%d signals passed semantic matching",
                     len(result), len(signals))
        return result

    def _build_l3_prompt(self, signals: list[PerceptionSignal]) -> str:
        """构建 L3 语义评估 prompt。"""
        lines = [
            f"Agent Profile: {self.profile}",
            f"Agent Domains: {', '.join(self.domains)}",
            "",
            "Evaluate each signal below. Return only the indices of signals",
            "that are potentially relevant to this agent.",
            "",
            "Relevance criteria:",
            "- The signal describes work this agent can do",
            "- The signal mentions tools or domains this agent uses",
            "- The signal is about a deliverable this agent should review",
            "",
            "Signals:",
        ]
        for i, s in enumerate(signals):
            lines.append(f"[{i}] {s.text_for_matching()[:300]}")

        lines.append("")
        lines.append("Return ONLY the relevant indices, one per line. Example:")
        lines.append("0")
        lines.append("3")
        return "\n".join(lines)

    def _parse_l3_response(self, response: str, max_count: int) -> list[int]:
        """解析 LLM 返回的索引列表。"""
        indices: list[int] = []
        for line in response.strip().splitlines():
            line = line.strip()
            try:
                idx = int(line)
                if 0 <= idx < max_count:
                    indices.append(idx)
            except ValueError:
                continue
        return indices

    # ── L4: 时效性 ───────────────────────────────

    def _filter_l4(self, signals: list[PerceptionSignal]) -> list[PerceptionSignal]:
        """L4 时效性过滤：< 24h 全量，> 7d 丢弃，中间降优先级。

        注意：降优先级通过设置信号的时间戳标记实现，
        调用方根据此信息决定是否优先展示。
        """
        now = datetime.now(timezone.utc)
        fresh_threshold = now - timedelta(hours=self.FRESH_FULL_HOURS)
        stale_threshold = now - timedelta(days=self.STALE_DISCARD_DAYS)

        passed: list[PerceptionSignal] = []
        for s in signals:
            age = s.created_at
            # Naive datetimes are treated as UTC
            if age.tzinfo is None:
                age = age.replace(tzinfo=timezone.utc)

            if age < stale_threshold:
                logger.debug("L4: dropping stale signal from %s age=%s", 
                             s.source_agent, age.isoformat())
                continue

            # Mark non-fresh signals for lower priority
            if age < fresh_threshold:
                # Fresh — keep as-is
                pass
            # else: stale but not discarded — caller handles priority

            passed.append(s)

        logger.debug("L4: %d/%d signals passed freshness check",
                     len(passed), len(signals))
        return passed

    def signal_priority(self, signal: PerceptionSignal) -> str:
        """判断信号优先级（供调度器使用）。

        Returns:
            'high' — < 24h, 'medium' — 24h~7d, 'low' — ≥ 7d (已被 L4 丢弃)
        """
        now = datetime.now(timezone.utc)
        age = signal.created_at
        if age.tzinfo is None:
            age = age.replace(tzinfo=timezone.utc)

        delta = now - age
        if delta < timedelta(hours=self.FRESH_FULL_HOURS):
            return "high"
        elif delta < timedelta(days=self.STALE_DISCARD_DAYS):
            return "medium"
        return "low"
