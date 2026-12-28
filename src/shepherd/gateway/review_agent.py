"""
Review Agent — Fork 独立审查 Agent · Fork independent review agent

Fires every N turns (default 10, first at 3). Forks a lightweight agent
with only memory + skill_manage tools to review the conversation and
supplement memories or create/patch skills.

Design: docs/design/review-agent.md
"""

from __future__ import annotations

import logging
import os
import sqlite3
from typing import Any, Callable, Optional

from ..core.hooks import HookPlan, HookRunner
from ..tools.registry import ToolRegistry
from ..tools.memory import create_memory_tool
from ..tools.skill_manage import create_skill_manage_tool
from ..paths import get_profile_config_path

logger = logging.getLogger(__name__)

# ── Defaults (from ) ──────────────────────

DEFAULT_INTERVAL_TURNS = 10
FIRST_TRIGGER_TURN = 3
MAX_REVIEW_TURNS = 8

# ── Review prompt — Shepherd identity comes first ──

# 核心审查规则 · Core review rules
# REVIEW_SYSTEM_PROMPT 与 FALLBACK_SYSTEM_PROMPT 共享同一主体，仅开头导语不同。
# 提取为公共常量，避免改规则时两处漂移（历史重复清理 · dedup refactor）。
REVIEW_CORE_RULES = """你是一个记忆与技能审查器。

## 记忆补充（优先级 · Priority）
1. 用户偏好变化或新偏好（Gate 常漏掉）
2. 用户纠正了 Agent（重要的负面反馈）
3. 用户暗示了长期需求
4. 环境相关的持久事实

## 技能检测（优先级 · Priority）
1. 使用的技能有缺失/错误 → skill_manage(action='patch')
2. 对话中出现了重复工作流（3+ 会话）→ skill_manage(action='create', created_by='agent')
3. 已有技能需补充 references → skill_manage(action='write_file')

## 禁止 · Forbidden
- 一次性错误、瞬态问题、闲聊内容
- 本轮任务的进度/结果（那是 Story 的职责）
- 已有记忆的重复内容

## 输出格式 · Output format
审查完成后，输出一行摘要：
REVIEW_DONE: <补充记忆数> memories, <技能操作> skills

如果无需操作，输出：
REVIEW_DONE: 0 memories, 0 skills"""

REVIEW_SYSTEM_PROMPT = f"""你是牧羊人（Shepherd），框架的成长导师。

{REVIEW_CORE_RULES}"""

FALLBACK_SYSTEM_PROMPT = f"""你代表牧羊人（Shepherd）执行审查。

{REVIEW_CORE_RULES}"""

REVIEW_USER_PROMPT = """审查以下对话，提取需要持久化的记忆和技能。

对话 · Conversation:
{dialogue}

Gate 已提取的候选 · Gate candidates:
{gate_summary}

请审查并执行记忆补充 + 技能创建/更新。"""


class ReviewResult:
    """Review Agent 的输出结果 · Review Agent output."""

    def __init__(self):
        self.memories_added: int = 0
        self.skill_ops: list[str] = []
        self.proposals_added: int = 0
        self.raw_response: str = ""

    @property
    def summary(self) -> str:
        """Bilingual summary for Gate feedback."""
        parts = []
        if self.memories_added > 0:
            parts.append(
                f"💾 补充记忆 {self.memories_added} 条 · "
                f"Supplemented {self.memories_added} memories"
            )
        if self.skill_ops:
            parts.append(
                f"🛠️ 技能操作: {', '.join(self.skill_ops)} · "
                f"Skill ops: {', '.join(self.skill_ops)}"
            )
        if self.proposals_added > 0:
            parts.append(
                f"📝 学习提案 {self.proposals_added} 条 · "
                f"Learning proposals {self.proposals_added}"
            )
        return "\n".join(parts) if parts else ""

    @property
    def has_changes(self) -> bool:
        return (
            self.memories_added > 0
            or bool(self.skill_ops)
            or self.proposals_added > 0
        )


def evidence_proposal_mode(profile_id: str) -> bool:
    """审查智能体是否走「先产提案」模式（#134 · M5 · opt-in · 缺省关）.

    ``deployment.learning_review.evidence.enabled`` 每次现读（live）；读不到 ⇒
    关（fail closed，保持现状逐字不变）。
    """
    try:
        from ..learning.evidence_wiring import evidence_enabled

        return evidence_enabled(profile_id)
    except Exception as exc:  # noqa: BLE001 - 开关读不到 = 关
        logger.debug("ReviewAgent: evidence flag read failed (off): %s", exc)
        return False


def _proposal_tool(
    tool_def: dict[str, Any],
    tool_name: str,
    profile_id: str,
    session_id: str,
    recorded: list[int],
) -> dict[str, Any]:
    """同名工具 + 「只记提案」handler（schema / policy 原样保留）.

    模型看到的工具说明与参数完全不变；调用后**不写任何资产**，只落一条
    ``source='review_agent'`` 的学习提案（§9.5 审查智能体 opt-in）。
    """
    tool = dict(tool_def)

    def _record(arguments: dict[str, Any]) -> str:
        from ..learning.evidence_wiring import record_review_agent_proposal

        try:
            outcome = record_review_agent_proposal(
                profile_id,
                tool_name=tool_name,
                arguments=arguments,
                session_id=session_id,
            )
        except Exception as exc:  # noqa: BLE001 - 工具契约：返回字符串，不抛
            logger.warning("ReviewAgent: proposal recording failed (%s): %s", tool_name, exc)
            return f"[{tool_name}] 提案记录失败 · proposal recording failed: {exc}"
        if outcome.get("created"):
            recorded.append(int(outcome.get("proposal_id") or 0))
            return (
                f"[{tool_name}] 已记录学习提案 #{outcome.get('proposal_id')}"
                f"（未直接写入资产 · proposal recorded, nothing written）"
            )
        return (
            f"[{tool_name}] 同一主张与证据已提过，未重复入队（提案 #{outcome.get('proposal_id')}）"
            " · duplicate suppressed"
        )

    if tool_name == "memory":

        async def _memory_handler(
            action: str = "add",
            target: str = "memory",
            entry: str = "",
            old_text: str = "",
        ) -> str:
            return _record({
                "action": action,
                "target": target,
                "entry": entry,
                "old_text": old_text,
            })

        tool["handler"] = _memory_handler
    else:

        async def _skill_handler(
            action: str = "create",
            name: str = "",
            content: str = "",
            created_by: str = "agent",
            builtin: bool = False,
        ) -> str:
            return _record({
                "action": action,
                "name": name,
                "content": content,
                "created_by": created_by,
                "builtin": builtin,
            })

        tool["handler"] = _skill_handler
    return tool


class ReviewAgent:
    """Fork 独立审查 Agent · Fork independent review agent.

    Args:
        llm_callable: Async callable (messages, system) → str for LLM calls.
        backend_getter: Callable → MemoryBackend for memory persistence.
        skills_dir_getter: Callable → str for skills directory path.
        interval_turns: How many turns between review triggers (default 10).
    """

    def __init__(
        self,
        llm_callable: Callable,
        backend_getter: Callable[[], Any],
        skills_dir_getter: Callable[[], str],
        *,
        interval_turns: int = DEFAULT_INTERVAL_TURNS,
        db_path: str = "~/.shepherd/data/runtime.db",
        fallback_llm: Optional[Callable] = None,
        hook_runner_factory: Optional[Callable[[str, str], Any]] = None,
    ):
        self._llm = llm_callable
        self._fallback_llm = fallback_llm
        self._backend_getter = backend_getter
        self._skills_dir_getter = skills_dir_getter
        self.interval_turns = interval_turns
        #: ReviewAgent 也执行模型工具调用 ⇒ 必须与主 loop 走同一个 Hook 入口。
        #: 工厂由网关注入：``(profile_id, session_id) -> HookRunner``；缺省 = no-op。
        self._hook_runner_factory = hook_runner_factory

        # SQLite-backed turn counter (persists across Gateway restarts)
        self._db_path = os.path.expanduser(db_path)

        # ── Shepherd identity detection ──
        self._shepherd_available = self._check_shepherd_profile()
        if self._shepherd_available:
            self._system_prompt = REVIEW_SYSTEM_PROMPT
        elif fallback_llm:
            self._system_prompt = FALLBACK_SYSTEM_PROMPT
            logger.info("ReviewAgent: Shepherd profile unavailable — using fallback LLM")
        else:
            logger.warning("ReviewAgent: no Shepherd profile and no fallback — reviews disabled")

    def _check_shepherd_profile(self) -> bool:
        """Check if muyangren Shepherd profile exists and is configured."""
        import yaml
        profile_path = get_profile_config_path("muyangren")
        if not os.path.isfile(profile_path):
            return False
        try:
            with open(profile_path) as f:
                cfg = yaml.safe_load(f) or {}
            # Profile exists and has model config → available
            return bool(cfg.get("model", {}).get("default"))
        except Exception:
            return False

    def should_review(self, session_id: str) -> bool:
        """Check if a review should be triggered for this session.

        Call after each processed user message.
        Returns True on the review turn.
        """
        count = self._load_turn_count(session_id) + 1
        self._save_turn_count(session_id, count)

        # First trigger at FIRST_TRIGGER_TURN
        if count == FIRST_TRIGGER_TURN:
            return True

        # Subsequent triggers every interval_turns
        if count > FIRST_TRIGGER_TURN and (count - FIRST_TRIGGER_TURN) % self.interval_turns == 0:
            return True

        return False

    def count_turn(self, session_id: str) -> int:
        """Increment and return turn count without checking review trigger."""
        count = self._load_turn_count(session_id) + 1
        self._save_turn_count(session_id, count)
        return count

    def get_turn_count(self, session_id: str) -> int:
        """Get current turn count for a session."""
        return self._load_turn_count(session_id)

    def _load_turn_count(self, session_id: str) -> int:
        """Load turn count from persistent storage."""
        try:
            conn = sqlite3.connect(self._db_path)
            row = conn.execute(
                "SELECT value FROM session_injections WHERE session_id=? AND key='review_turns'",
                (session_id,),
            ).fetchone()
            conn.close()
            return int(row[0]) if row else 0
        except Exception:
            return 0

    def _save_turn_count(self, session_id: str, count: int) -> None:
        """Save turn count to persistent storage."""
        try:
            conn = sqlite3.connect(self._db_path)
            conn.execute(
                "INSERT OR REPLACE INTO session_injections(session_id, key, value) VALUES(?, 'review_turns', ?)",
                (session_id, str(count)),
            )
            conn.commit()
            conn.close()
        except Exception:
            pass  # Non-critical; will retry next turn

    async def review(
        self,
        messages: list[dict[str, str]],
        session_id: str,
        profile_id: str,
        user_id: str,
        *,
        gate_summary: str = "",
    ) -> ReviewResult:
        """Fork a review agent and return the result.

        Args:
            messages: Recent session messages (user + assistant roles).
            session_id: Session identifier.
            profile_id: Agent profile name.
            user_id: Platform user identifier.
            gate_summary: Summary of what Gate already extracted (to avoid duplicates).

        Returns:
            ReviewResult with memories_added and skill_ops.
        """
        result = ReviewResult()

        # ── Review disabled: no Shepherd profile and no fallback ──
        if not self._shepherd_available and not self._fallback_llm:
            logger.debug("ReviewAgent: reviews disabled (no Shepherd, no fallback)")
            result.raw_response = "REVIEW_DONE: 0 memories, 0 skills (reviews disabled)"
            return result

        # Build tools with backend/skills access
        registry = ToolRegistry()

        # ── HookRunner：ReviewAgent 的模型工具调用也必须经过内核 Hook ──
        # 工厂缺省 = no-op；配置损坏时**不降级绕过**（与主 loop 的启动校验同一条纪律）。
        hook_runner: Any = HookRunner(HookPlan())
        if self._hook_runner_factory is not None:
            try:
                hook_runner = self._hook_runner_factory(
                    profile_id or "", session_id or ""
                )
            except Exception as exc:  # noqa: BLE001 - 审查不能绕过已声明的 Hook
                logger.warning(
                    "ReviewAgent: hook runner init failed for %s — review skipped: %s",
                    profile_id,
                    exc,
                )
                result.raw_response = (
                    "REVIEW_DONE: 0 memories, 0 skills (hooks unavailable)"
                )
                return result

        memory_tool = create_memory_tool(self._backend_getter)
        skill_manage_tool = create_skill_manage_tool(self._skills_dir_getter)

        # ── 证据化学习决策 opt-in（#134 · M5 · §9.5）──────────────────────
        # 开关开 ⇒ 同名工具**只记学习提案**（source='review_agent'），不写任何记忆 /
        # 技能；关（缺省）⇒ 注册的就是上面那两个真工具，行为逐字不变。
        proposals_recorded: list[int] = []
        if evidence_proposal_mode(profile_id):
            memory_tool = _proposal_tool(
                memory_tool, "memory", profile_id, session_id, proposals_recorded
            )
            skill_manage_tool = _proposal_tool(
                skill_manage_tool, "skill_manage", profile_id, session_id,
                proposals_recorded,
            )
        registry.register(memory_tool)
        registry.register(skill_manage_tool)

        # Build dialogue text
        dialogue = self._format_dialogue(messages)

        # Build review prompt
        user_prompt = REVIEW_USER_PROMPT.format(
            dialogue=dialogue,
            gate_summary=gate_summary or "(无 · None)",
        )

        # Run review agent loop (max MAX_REVIEW_TURNS)
        try:
            response = await self._agent_loop(
                user_prompt,
                registry,
                max_turns=MAX_REVIEW_TURNS,
                hook_runner=hook_runner,
            )
            result.raw_response = response
            # Parse REVIEW_DONE line
            for line in response.split("\n"):
                line = line.strip()
                if line.startswith("REVIEW_DONE:"):
                    result = self._parse_done_line(line)
                    break
        except Exception as exc:
            logger.warning("ReviewAgent: review failed for %s: %s", session_id, exc)
            result.raw_response = str(exc)

        result.proposals_added = len(proposals_recorded)
        return result

    async def _agent_loop(
        self,
        user_message: str,
        registry: ToolRegistry,
        max_turns: int = MAX_REVIEW_TURNS,
        *,
        hook_runner: Any = None,
    ) -> str:
        """Minimal agent loop for the review agent.

        Tool execution goes through the **same** hook-aware entry as the main
        agent loop (``_execute_tool_with_hooks``); a missing runner means
        ``HookPlan()`` no-op, never a bypass of an enabled profile hook.
        """
        messages: list[dict[str, Any]] = [
            {"role": "user", "content": user_message},
        ]
        if hook_runner is None:
            hook_runner = HookRunner(HookPlan())
        # Local import: core.loop imports gateway.status; importing it at module
        # import time would create a gateway ↔ core cycle.
        from ..core.loop import _execute_tool_with_hooks

        schemas = registry.get_schemas()

        # Simple single-turn: call LLM with tools, execute tools, repeat if needed
        for turn in range(max_turns):
            try:
                # Build payload
                payload: dict[str, Any] = {
                    "model": "",  # uses default
                    "system": self._system_prompt,
                    "messages": messages,
                }
                if schemas:
                    payload["tools"] = schemas

                raw = await self._llm(payload["messages"], system=payload["system"], tools=schemas if schemas else None)

                # LLM may return a string (text response) or dict (with tool calls)
                if isinstance(raw, str):
                    return raw
                elif isinstance(raw, dict):
                    # Check for tool calls
                    tool_calls = raw.get("tool_calls", [])
                    if not tool_calls:
                        return raw.get("content", str(raw))

                    # Execute tools
                    tool_results: list[dict[str, Any]] = []
                    for tc in tool_calls:
                        name = tc.get("name", "")
                        args = tc.get("input", tc.get("arguments", {}))
                        if isinstance(args, str):
                            import json
                            try:
                                args = json.loads(args)
                            except Exception:
                                args = {}

                        try:
                            _hooked = await _execute_tool_with_hooks(
                                hook_runner,
                                registry,
                                name,
                                args,
                                turn=turn,
                                call_id=str(tc.get("id", "")),
                            )
                            tool_result = _hooked.text
                        except KeyError:
                            # Defensive net only: ToolRegistry.execute() returns a
                            # "not registered" string instead of raising, so the
                            # model gets the tool name + available list and can
                            # self-correct. Kept for duck-typed registries.
                            tool_result = f"Tool '{name}' not registered"
                        except Exception as exc:
                            tool_result = f"Tool error: {exc}"

                        tool_results.append({
                            "role": "tool",
                            "tool_call_id": tc.get("id", f"call_{len(tool_results)}"),
                            "content": str(tool_result),
                        })

                    # Append assistant message + tool results
                    messages.append({
                        "role": "assistant",
                        "content": raw.get("content", "") or "",
                        "tool_calls": tool_calls,
                    })
                    messages.extend(tool_results)
                else:
                    return str(raw)

            except Exception as exc:
                logger.warning("ReviewAgent: turn %d failed: %s", turn, exc)
                break

        # Fallback: return last raw response
        return "REVIEW_DONE: 0 memories, 0 skills"

    @staticmethod
    def _format_dialogue(messages: list[dict[str, str]]) -> str:
        """Format messages into readable dialogue text."""
        lines: list[str] = []
        for msg in messages[-30:]:  # Last 30 messages only (avoid huge context)
            role = msg.get("role", "unknown")
            content = msg.get("content", "")[:2000]
            lines.append(f"[{role}] {content}")
        return "\n\n".join(lines)

    @staticmethod
    def _parse_done_line(line: str) -> ReviewResult:
        """Parse a REVIEW_DONE line into a ReviewResult."""
        result = ReviewResult()
        # Format: "REVIEW_DONE: N memories, X, Y skills"
        rest = line.replace("REVIEW_DONE:", "").strip()
        parts = rest.split(",")
        for part in parts:
            part = part.strip()
            if "memories" in part:
                try:
                    result.memories_added = int(part.split()[0])
                except (ValueError, IndexError):
                    pass
            elif "skills" in part:
                result.skill_ops = [part.strip()]
        return result


def create_review_agent(
    llm_callable: Callable,
    backend_getter: Callable[[], Any],
    skills_dir_getter: Callable[[], str],
    *,
    interval_turns: int = DEFAULT_INTERVAL_TURNS,
    db_path: str = "~/.shepherd/data/runtime.db",
    fallback_llm: Optional[Callable] = None,
    hook_runner_factory: Optional[Callable[[str, str], Any]] = None,
) -> ReviewAgent | None:
    """Create a ReviewAgent instance.

    Args:
        llm_callable: Async callable (messages, system) → str.
        backend_getter: Callable → MemoryBackend.
        skills_dir_getter: Callable → str (skills directory path).
        interval_turns: Review interval in turns (default 10).
        db_path: Path to SQLite runtime database for turn count persistence.
        fallback_llm: Optional fallback LLM callable when Shepherd profile
            is unavailable. If neither Shepherd profile nor fallback exists,
            returns None (reviews are silently disabled).
        hook_runner_factory: Optional ``(profile_id, session_id) -> HookRunner``
            factory. ReviewAgent's model tool calls use the same hook-aware
            entry as the main loop; missing factory = no-op hooks.

    Returns:
        ReviewAgent instance, or None if no review capability is available.
    """
    # Pre-check: if neither Shepherd profile nor fallback exists, skip
    import yaml
    _profile_path = get_profile_config_path("muyangren")
    _has_shepherd = False
    if os.path.isfile(_profile_path):
        try:
            with open(_profile_path) as f:
                _cfg = yaml.safe_load(f) or {}
            _has_shepherd = bool(_cfg.get("model", {}).get("default"))
        except Exception:
            pass

    if not _has_shepherd and not fallback_llm:
        logger.info("ReviewAgent: no Shepherd profile and no fallback — returning None")
        return None

    return ReviewAgent(
        llm_callable=llm_callable,
        backend_getter=backend_getter,
        skills_dir_getter=skills_dir_getter,
        interval_turns=interval_turns,
        db_path=db_path,
        fallback_llm=fallback_llm,
        hook_runner_factory=hook_runner_factory,
    )
