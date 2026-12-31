"""Context Builder — 三区框架 · Three-Zone Architecture.

三区注入管线（按稳定度递减）：
  Zone 1 · Identity（★★★★★）: soul → tool_use_enforcement → output_rules → 边界 → agents_md
  Zone 2 · Environment（★★★☆☆）: skill_index → tool_defs → db_map → memories → user_profile → shared_memory
  Zone 3 · Task（★☆☆☆☆）: date_anchor → semantic_prefetch → perceived_signals

``semantic_prefetch`` 是逐轮变化的事实预取块（0.9.0 M5 · ``memory/prefetch.py``）——
只落易变区 Zone 3；空串（关闭 / 无命中 / 跳过）⇒ 一个字节都不加。
（``flow_instructions`` 仍在 Zone 2 的既有位置：关掉预取时组装结果要与 0.8.3 逐字节一致。）

设计文档 · Design: 三区框架 (Three-Zone Architecture)

## 日期锚为什么在 Zone 3

模型没有任何「今天几号」的来源（#459）：Zone 1/2 全是稳定前缀，放进去会在跨日时
击穿 prompt-cache；放分钟级时间戳更糟（每分钟一次）。所以日期锚落在**易变区 Zone 3**，
**日粒度**（`Today: YYYY-MM-DD (ddd) · <tz> (UTC±HH:MM)`），同一天内逐字节稳定、
只在日期翻转时变化。时钟可注入（`ContextBuilder(clock=...)`），测试据此验跨日切换。

Usage:
    builder = ContextBuilder(backend=backend, db_path=db_path, llm_callable=llm_fn)
    ctx = await builder.build(
        soul_md=soul,
        tool_defs=tools,
        history=messages,
        user_id="ou_xxx",
        agent_profile="<agent-profile>",
        event=event,
    )
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

from ..memory_backend import MemoryBackend
from .budget import BudgetSnapshot, TokenBudget
from .compressor import (
    _is_tool_result_msg,
    split_message_turns,
    tail_token_budget,
    tail_turn_count,
)
from .group_aware import GroupAwareInjector
from .injection_config import MemoryInjectionLimits, resolve_injection_limits
from .injector import MemoryInjector
from .skill_index import SkillIndexBuilder
from .window import (
    DISABLED_REASON_REASONING_REPLAY,
    CompressionPolicy,
    compression_policy,
)

if TYPE_CHECKING:
    from ..gateway.tool_use_enforcer import ToolUseEnforcer


# ── 共享层「第二读源」的行视图 ────────────────────────────────
@dataclass(frozen=True)
class LegacySignal:
    """``memories`` 表 ``layer='shared'`` 的一行，注入用视图。

    ``id`` / ``created_at`` 是 keyset 游标的两元组真源 —— 缺了它们游标永远
    推不动，同一批信号每轮重复注入（#15 评审 §2.1 第 4 条）。
    """

    source_agent: str
    predicate: str
    object: str
    id: int = 0
    created_at: str = ""


# ── 边界规则常量（根据 mode 动态注入）──────────────────
# Boundary rules injected dynamically based on mode
# mode 的唯一来源 = profile.yaml 顶层 developer_mode 显式开关（v2.5，
# docs/security/developer-mode.md）—— 文案必须与 SelfGuard 的实际判据表一致，
# 否则提示词会教唆越权（语义漂移）。

PRODUCTION_BOUNDARIES = """## 边界 · Boundaries（生产模式）

以下规则由框架在**工具层**强制执行（读操作永远放行）：

- ⚠️ 修改框架源码（`src/`）⇒ 需明确授权（审批卡）；非管理员身份一律拒绝
- ❌ 修改人格定义 SOUL（框架内置 `souls/` 与实例自有 `SOUL.md`）⇒ 不放行，需明确授权
- ❌ 修改凭据 / 密钥 / 审计库 ⇒ 铁底线，任何身份都不可碰
- ✅ 修改自己的 profile 配置（仅 platform-admin 身份；放行必留痕）
- ✅ 可以自创技能（写入 `profiles/{name}/skills/`）
- ✅ 可以提取和更新记忆
"""

DEVELOPER_BOUNDARIES = """## 边界 · Boundaries（开发者模式）

⚠️ 你当前处于**开发者模式**（`profile.yaml`: `developer_mode: true`）。
放宽的**只有一处**，其余边界原样生效：

- ✅ 框架源码（`src/`）读写免审批（仍逐次留痕：谁 × 什么身份 × 改了哪个文件）
- ❌ 修改人格定义 SOUL（框架内置 `souls/` 与实例自有 `SOUL.md`）⇒ **不放行**，需明确授权
- ❌ 修改凭据 / 密钥 / 审计库 ⇒ 铁底线，任何模式都不可碰
- ⚠️ 其他保护目录（运行时数据等）⇒ 仍需明确授权
- ✅ 修改自己的 profile 配置（仅 platform-admin 身份；放行必留痕）
- ✅ 可以自创技能（写入 `profiles/{name}/skills/`）
- ✅ 可以提取和更新记忆

注意：开发者模式是 `profile.yaml` 的**显式配置**（可审计、可随时撤销），
      与「当前处于什么流程」无关；本轮的修改请及时提交到 Git。
"""


# ── 日期锚 · Date anchor（日粒度 · Zone 3）───────────────────

#: 星期缩写（与 ``strftime("%a")`` 同形，但不依赖 locale / 平台）
_WEEKDAY_ABBR: tuple[str, ...] = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _default_clock() -> datetime:
    """服务器本地时间（tz-aware）· Server-local now."""
    return datetime.now().astimezone()


def _timezone_label(moment: datetime) -> str:
    """时区标签：IANA 名优先，兜底 tzname · Zone label, IANA name first."""
    key = getattr(moment.tzinfo, "key", None)      # zoneinfo.ZoneInfo
    if key:
        return str(key)
    env_tz = os.environ.get("TZ", "").strip()
    if env_tz:
        return env_tz
    try:
        parts = Path("/etc/localtime").resolve().parts
        if "zoneinfo" in parts:
            tail = parts[parts.index("zoneinfo") + 1:]
            if tail:
                return "/".join(tail)
    except OSError:                                # 读不到就退回 tzname，不抛
        pass
    return moment.tzname() or "local"


def _utc_offset_label(moment: datetime) -> str:
    """``UTC+08:00`` 形态的偏移 · UTC offset as ``UTC±HH:MM``."""
    stamp = moment.strftime("%z") or "+0000"
    return f"UTC{stamp[0]}{stamp[1:3]}:{stamp[3:5]}"


def render_date_anchor(moment: datetime | None = None) -> str:
    """渲染日期锚块 · Render the day-granular date anchor.

    一个数：``Today: YYYY-MM-DD (ddd) · <tz> (UTC±HH:MM)``。日粒度 ⇒ 同一天内
    逐字节稳定（prompt-cache 友好），**只在日期翻转时变化**；不放分钟级时间戳。
    朴素时间按服务器本地时区解释；tz-aware 时间按自身时区渲染（测试注入用）。
    """
    current = moment if moment is not None else _default_clock()
    if current.tzinfo is None:
        current = current.astimezone()
    weekday = _WEEKDAY_ABBR[current.weekday()]
    return (
        "## 日期锚 · Date anchor\n\n"
        f"Today: {current.strftime('%Y-%m-%d')} ({weekday})"
        f" · {_timezone_label(current)} ({_utc_offset_label(current)})\n"
        "需要相对时间范围时（如「昨天」「最近 7 天」）直接把 today / yesterday / Nh / Nd / "
        "Nw 传给支持时间参数的工具（例如 session_search 的 since/until），不要自己推算日期。"
    )


# ── context data model ────────────────────────

@dataclass
class AgentContext:
    """一次 Agent 调用的完整上下文。"""

    system_parts: list[str] = field(default_factory=list)
    """system prompt 的各组成部分（soul, rules, tool_defs, skill_index, memories...）"""

    messages: list[dict[str, Any]] = field(default_factory=list)
    """对话历史（user/assistant/tool 消息）"""

    budget: BudgetSnapshot | None = None
    """Token 预算快照"""

    # 关联感知压缩新增
    loaded_skills: set[str] = field(default_factory=set)
    """当前会话已加载的技能名（``skill(action="view")`` 去重）"""

    # P1 context-check 新增：压缩结果（供 ContextChecker 记录 compression_batches）
    compression: Any = None
    """最近一次压缩的 CompressionResult（未压缩则为 None）。"""

    # ── helpers ─────────────────────────────────

    @property
    def full_system(self) -> str:
        return "\n\n".join(p for p in self.system_parts if p)

    def estimate_tokens(self) -> int:
        """估算当前上下文的总 token 数。"""
        total = sum(TokenBudget.estimate_tokens(p) for p in self.system_parts)
        for m in self.messages:
            content = m.get("content", "")
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "text":
                        total += TokenBudget.estimate_tokens(b.get("text", ""))
                    else:
                        total += TokenBudget.estimate_tokens(str(b))
            else:
                total += TokenBudget.estimate_tokens(str(content))
        return max(1, total)


def _keep_head_tail_turns(
    messages: list[dict[str, Any]],
    head: int = 3,
    tail: int = 5,
) -> list[dict[str, Any]]:
    """压缩后删旧：按 turn 切分，保留头部 head 轮 + 尾部 tail 轮原文。

    中间轮次被摘要取代（摘要已由 compressor 写入 system prompt）。
    与 ContextCompressor._split_by_turns 的 turn 切分逻辑一致
    （:func:`split_message_turns`：user 文本消息或 tool_result 之后的 assistant
    消息开始新的一轮 ⇒ 工具回合整轮保留，tool_call/tool_result 不被拆散）。
    """
    turns = split_message_turns(messages)

    # 轮次不足 head+tail，无需删旧
    if len(turns) <= head + tail:
        return messages

    kept: list[dict[str, Any]] = []
    for turn in turns[:head]:
        kept.extend(turn)
    for turn in turns[-tail:]:
        kept.extend(turn)
    return kept


# ── builder ────────────────────────────────────

class ContextBuilder:
    """三区框架上下文构建器 · Three-Zone Context Builder.

    按稳定度递减的三区注入管线构建 Agent 上下文。

    Usage::

        builder = ContextBuilder(
            backend=imprint_backend,
            db_path="~/.shepherd/data/memory.db",
            llm_callable=llm_fn,
        )
        ctx = await builder.build(
            soul_md=soul_content,
            tool_defs=tool_schemas,
            history=session_messages,
            user_id="ou_xxx",
            agent_profile="<agent-profile>",
            event=event,
        )
    """

    def __init__(
        self,
        backend: MemoryBackend,
        *,
        db_path: str = "~/.shepherd/data/memory.db",
        llm_callable: Optional[Callable] = None,
        skills_dir: str = "",
        builtin_dirs: list[str] | None = None,
        context_limit: int | None = None,
        compress_threshold: float | None = None,
        compression: "CompressionPolicy | None" = None,
        tool_use_enforcer: Optional["ToolUseEnforcer"] = None,
        injection_limits: MemoryInjectionLimits | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        import os

        self.backend = backend
        self.db_path: str = os.path.expanduser(db_path)
        self._llm = llm_callable
        self.skills_dir: str = skills_dir
        self.builtin_dirs: list[str] = builtin_dirs or []

        # ── 框架层反幻觉注入器 · Framework-level anti-hallucination injector ──
        self._tool_use_enforcer = tool_use_enforcer

        # ── 压缩策略 · Compression policy ──
        # 🔴 窗口/阈值/触发点/保留条数的唯一算子在 ``context/window.py``；
        #    调用方（网关、网页端、CLI）把自己的合并配置交给它，这里只负责使用。
        #    未给策略时按「无配置」解析（窗口走兜底 **并告警**，不静默编一个数）。
        if compression is None:
            seed: dict = {"context": {"compression": {}}}
            if context_limit is not None:
                seed["model"] = {"context_length": context_limit}
            if compress_threshold is not None:
                seed["context"]["compression"]["threshold"] = compress_threshold
            compression = compression_policy(seed)
        self.compression = compression
        self.budget = TokenBudget(
            context_limit=compression.context_length,
            threshold=compression.threshold,
            max_tokens=compression.max_tokens,
            threshold_tokens=compression.threshold_tokens,
            compression_enabled=compression.enabled,
        )
        # ── 记忆注入上限 · Memory injection limits ──
        # 🔴 数量上限的唯一真源 = ``config_loader.DEFAULT_CONFIG["memory"]["injection"]``；
        #    三个构造点把**已合并的配置**（L0–L4，含 shared.yaml / profile 覆盖）
        #    解析成一份 limits 交给这里。未给 ⇒ 用默认配置解析（同样不硬编码数字）。
        if injection_limits is None:
            injection_limits = resolve_injection_limits()
        self.injection_limits = injection_limits
        self.injector = MemoryInjector(backend, limits=injection_limits)
        self.group_injector = GroupAwareInjector(backend, limits=injection_limits)

        # ── 日期锚时钟（可注入 · 测试据此验跨日切换）──
        #    默认 = 服务器本地时区；注入的 callable 返回 tz-aware / 朴素时间都可。
        self._clock: Callable[[], datetime] = clock or _default_clock

        # ── Perception signals (set by Gateway before each build) ──
        self._perceived_signals_text: str = ""

        # ── Flow Enforcer instructions (set by Gateway before each build) ──
        self._flow_instructions_text: str = ""

        # ContextCompressor 需要 llm_callable；保留条数与尾部比例来自压缩策略
        self._compressor = None
        if llm_callable:
            from .compressor import ContextCompressor
            self._compressor = ContextCompressor(
                llm_callable,
                protected_recent_turns=compression.protect_last_n,
                target_ratio=compression.target_ratio,
            )

    def set_perceived_signals(self, text: str) -> None:
        """Set shared perception signals to inject into next context build.

        Called by Gateway before each message processing.
        The text is formatted as a system_parts entry describing what
        other agents have done that this agent should be aware of.
        """
        self._perceived_signals_text = text

    def set_flow_instructions(self, text: str) -> None:
        """Set Flow Enforcer instructions to inject into next context build.

        Called by Gateway before each message processing.
        These are mandatory process instructions the agent MUST follow,
        e.g. 'call write_signal before claiming shared memory write'.
        Appended after soul but before perceived signals.
        """
        self._flow_instructions_text = text

    def _inject_shared_signals(self, agent_profile: str) -> str:
        """Pull unread shared memories for *agent_profile* via **two keyset cursors**.

        Reads BOTH ``shared_memories`` (v1.2 scope model) and ``memories`` with
        ``layer='shared'`` (the ``write_signal`` path).

        🔴 **Two independent cursors, not one.** The two tables differ in id
        domain (uuid text vs integer autoincrement) *and* in time semantics
        (``shared_memories.created_at`` is ``CURRENT_TIMESTAMP`` = UTC,
        ``memories.created_at`` is ``datetime('now','localtime')`` = local). One
        cursor shared by both meant: (a) with only legacy rows the cursor never
        moved ⇒ the first 20 rows were re-injected every turn while row 21 was
        unreachable forever; (b) as soon as a v1.2 row advanced it, every legacy
        row older than that timestamp was skipped permanently (#15 §2.2).
        Each source now advances only its own cursor, in its own time base.

        Cursor keys: ``<profile>`` for ``shared_memories``,
        ``<profile>|legacy`` for the legacy source (:func:`legacy_cursor_key`).

        ⚠️ Structural endgame (not this task): ``shared_memories`` should become
        the single source of truth, the legacy read path deleted, and three of
        the four defects fixed here disappear structurally. Tracked as the
        follow-up minor.
        """
        import logging
        logger = logging.getLogger("shepherd.context.inject")

        from ..memory.cursor import UnreadCursor, legacy_cursor_key
        from ..memory.shared import SharedMemoryManager

        mgr = SharedMemoryManager(self.db_path)
        cursor_mgr = UnreadCursor(self.db_path)

        # ── 读源 ①：shared_memories（v1.2 作用域模型）──
        v12_ts, v12_id = cursor_mgr.get_state(agent_profile)
        memories = mgr.get_unread(agent_profile, v12_ts, limit=20, after_id=v12_id)

        # ── 读源 ②：memories(layer='shared')（write_signal 的写入侧）──
        # 定向信号必须按收件人过滤；写入侧 memory_backend.write_signal 早已落了
        # target_agent，读侧漏了这条 ⇒ A 写给 B 的信号会进 C 的完整上下文（#15 第 3 条）。
        legacy_key = legacy_cursor_key(agent_profile)
        legacy_ts, legacy_id = cursor_mgr.get_state(legacy_key)
        seen_objects = {m.object for m in memories}
        legacy, legacy_next = self._query_legacy_signals(
            agent_profile, legacy_ts, legacy_id, seen_objects
        )

        all_memories = list(memories) + legacy
        logger.info(
            "inject agent=%s v12_cursor=(%s,%s) v12=%d legacy_cursor=(%s,%s) legacy=%d total=%d",
            agent_profile, v12_ts, v12_id, len(memories),
            legacy_ts, legacy_id, len(legacy), len(all_memories),
        )

        if not all_memories:
            return ""

        lines = ["## 📨 共享记忆（新信号） · Shared Memory (new signals)", ""]
        for m in all_memories:
            lines.append(
                f"- [{m.source_agent}] **{m.predicate}**: {m.object}"
            )

        # ── 分别推进两个游标 ──
        # 只推进「本次真的读到了行」的那个源：另一个源一行动都没读，推进它
        # 等于伪造进度（正是单游标时代丢信号的那类错误）。
        # 行已按 (created_at, id) ASC 排序 ⇒ 最后一行就是新的 keyset。
        # 读满 LIMIT 也安全：下一次从最后一行接着读，第 21 条不会被饿死。
        if memories:
            last = memories[-1]
            cursor_mgr.advance(
                agent_profile,
                created_at=last.created_at or v12_ts,
                # 排序键是 rowid（seq），不是 uuid 形态的 id —— 见 memory/shared.py
                last_id=str(getattr(last, "seq", "") or ""),
            )
        if legacy_next is not None:
            cursor_mgr.advance(
                legacy_key,
                created_at=legacy_next[0] or legacy_ts,
                last_id=str(legacy_next[1]),
            )

        return "\n".join(lines) + "\n"

    def _query_legacy_signals(
        self,
        agent_profile: str,
        cursor_ts: str,
        cursor_id: str,
        seen_objects: set,
    ) -> tuple[list, tuple[str, int] | None]:
        """Query ``memories`` for ``layer='shared'`` signals (the ``write_signal`` path).

        Returns ``(signals, next_cursor)``:

        * ``signals`` — ``LegacySignal`` rows to inject (deduplicated against
          *seen_objects*), in ``(created_at, id)`` ascending order;
        * ``next_cursor`` — ``(created_at, id)`` of the **last row actually read**
          (``None`` when nothing was read). It is deliberately the last *read*
          row, not the last *kept* row: a row dropped as a duplicate still
          consumed a ``LIMIT`` slot, and if all 20 slots were dropped the cursor
          would stand still and rows 21+ would starve forever.

        Two fixes over the previous version, both required for correctness:

        1. **Recipient filter** — ``(target_agent IS NULL OR target_agent = ?)``.
           Without it a directed signal written to agent B lands in agent C's
           full context: the isolation boundary is on the write side
           (``memory_backend.write_signal`` stores ``target_agent``) and was
           simply missing on the read side.
        2. **Keyset** — ``created_at > ? OR (created_at = ? AND id > ?)``, with
           ``ORDER BY created_at, id``. ``memories.id`` is INTEGER, so the id
           half is compared numerically (``CAST`` keeps the parameter from being
           read as text by a numeric-affinity column).
        """
        import json
        import logging
        import os
        import sqlite3

        logger = logging.getLogger("shepherd.context.legacy")

        try:
            conn = sqlite3.connect(os.path.expanduser(self.db_path))
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    """SELECT id, agent_profile, predicate, object, created_at
                       FROM memories
                       WHERE layer = 'shared'
                         AND (target_agent IS NULL OR target_agent = ?)
                         AND (created_at > ? OR (created_at = ? AND id > CAST(? AS INTEGER)))
                       ORDER BY created_at ASC, id ASC
                       LIMIT 20""",
                    (agent_profile, cursor_ts, cursor_ts, str(cursor_id or "0")),
                ).fetchall()
            finally:
                conn.close()
            logger.info(
                "legacy query: agent=%s cursor=(%s,%s) found=%d",
                agent_profile, cursor_ts, cursor_id, len(rows),
            )

            results = []
            for row in rows:
                obj = row["object"]
                # 解包 JSON 包裹：{"s": "summary", "p": "..."} → summary
                try:
                    parsed = json.loads(obj)
                    if isinstance(parsed, dict) and "s" in parsed:
                        obj = parsed["s"]
                except (json.JSONDecodeError, TypeError):
                    pass

                if obj in seen_objects:
                    continue
                seen_objects.add(obj)
                results.append(LegacySignal(
                    source_agent=row["agent_profile"],
                    predicate=row["predicate"],
                    object=obj,
                    id=row["id"],
                    created_at=row["created_at"],
                ))
            next_cursor = (
                (rows[-1]["created_at"], int(rows[-1]["id"])) if rows else None
            )
            return results, next_cursor
        except Exception as exc:  # noqa: BLE001 - 注入失败不得让上下文构建失败
            logger.warning("legacy query failed (agent=%s): %s", agent_profile, exc)
            return [], None

    async def build(
        self,
        *,
        soul_md: str = "",
        output_rules: str = "",
        tool_defs: list[dict[str, Any]] | None = None,
        history: list[dict[str, Any]] | None = None,
        user_id: Optional[str] = None,
        agent_profile: str = "",
        skills: str = "",              # 旧版：全文技能（将忽略，改用索引）
        event: Any = None,              # 飞书事件对象
        loaded_skills: Optional[set[str]] = None,
        model_name: str = "",           # 模型名（用于 ToolUseEnforcer 注入决策）
        language: str = "zh",           # 语言设置（zh=中文, en=英文），从 shared.yaml 读取
        mode: str = "production",       # 自我防护模式（production | developer），影响边界规则注入
                                        # （唯一来源：profile.yaml developer_mode 开关 · v2.5）
        agents_md: str = "",            # 团队规范（instance/profile/project AGENTS.md 已装配好）
                                        # 由 context/agents_md.load_agents_md() 产出，空串 ⇒ 不加
        semantic_prefetch: str = "",    # 逐轮事实预取块（0.9.0 M5）—— 由
                                        # ContextAssembler 在 assemble() 前算好递进来；
                                        # 空串 ⇒ 一个字节都不加（关闭时与 0.8.3 逐字节一致）
    ) -> tuple[AgentContext]:
        """构建完整 Agent 上下文。

        返回 AgentContext。

        三区注入管线（按稳定度递减）：
        Zone 1 · Identity: soul → tool_use_enforcement → output_rules → 边界 → agents_md
        Zone 2 · Environment: skill_index → tool_defs → db_map → memories → user_profile → shared_memory
        Zone 3 · Task: date_anchor → semantic_prefetch → perceived_signals
        非注入区: mode_classify → history → token_budget/compress
        """
        ctx = AgentContext()
        ctx.loaded_skills = loaded_skills or set()

        # ═══════════════════════════════════════════════════════════
        # Zone 1: 你是谁 · Identity（稳定度 ★★★★★）
        # ═══════════════════════════════════════════════════════════

        # [0] SOUL — Agent 人格（永不变化）
        if soul_md:
            ctx.system_parts.append(soul_md)

        # [1-2] 框架强制边界 + Tool-Use Enforcement
        #       注入位置：SOUL 之后、output_rules 之前
        #       不受 SOUL 控制，配置在 profile.yaml 中（永不变化）
        if self._tool_use_enforcer and model_name:
            injection = self._tool_use_enforcer.build_injection(model_name)
            if injection:
                ctx.system_parts.append(injection)

        # [3] output_rules — 输出格式规范（永不变化）
        if output_rules:
            ctx.system_parts.append(output_rules)

        # [3.5] 语言设置（从 shared.yaml 读取，profile.yaml 可覆盖）
        lang_map = {"zh": "请用中文回复。", "en": "Please reply in English."}
        ctx.system_parts.append(
            f"\n## 语言 · Language\n{lang_map.get(language, lang_map['zh'])}\n"
        )

        # [3.6] 边界规则 — 动态注入，根据 mode 切换 ★
        #        Boundary rules: production = tight, developer = framework src relaxed
        #        （mode 的唯一来源 = developer_mode 显式开关 · v2.5）
        if mode == "developer":
            ctx.system_parts.append(DEVELOPER_BOUNDARIES)
        else:
            ctx.system_parts.append(PRODUCTION_BOUNDARIES)

        # [3.7] 团队规范 · AGENTS.md（instance / profile / project 已由加载器装配）★
        #        属于**身份层**（与 SOUL 同级），不是环境层 ⇒ 放在边界规则之后、
        #        Zone 1→2 分隔之前。空串 ⇒ 一个字节都不加（不留空标题）。
        if agents_md and agents_md.strip():
            ctx.system_parts.append(agents_md)

        # Zone 1→2 分隔 · Identity → Environment
        ctx.system_parts.append(
            "\n---\n"
            "## ═══ Zone 2: 你在什么环境 · Environment ═══\n"
            "---\n"
        )

        # ═══════════════════════════════════════════════════════════
        # Zone 2: 你在什么环境 · Environment（稳定度 ★★★☆☆）
        # ═══════════════════════════════════════════════════════════

        # [4] 技能索引（按 zone 分区注入）──────────
        if self.skills_dir and self.skills_dir.strip():
            try:
                from ..skills.loader import SkillLoader
                loader = SkillLoader(self.skills_dir, contract_mode="strict",
                                      builtin_dirs=self.builtin_dirs)
                loader.discover()
                catalog = loader.get_catalog()  # knowledge + capability only, sorted

                if catalog:
                    # Partition by injection zone
                    reference_skills = [s for s in catalog if s.injection_zone == "reference"]
                    enhancement_skills = [s for s in catalog if s.injection_zone == "enhancement"]

                    # reference zone (知识型 — 最先被裁剪)
                    if reference_skills:
                        ref_lines = ["## 参考技能 · Reference Skills", ""]
                        for s in reference_skills:
                            prefix = "✅" if s.name in ctx.loaded_skills else "📖"
                            ref_lines.append(f"{prefix} **{s.name}**")
                            ref_lines.append(f"   {s.description}")
                            if s.name in ctx.loaded_skills:
                                ref_lines.append("   *(已加载)*")
                            ref_lines.append("")
                        ref_lines.append(
                            "> 需要时调用 `skill(action='view', name='<技能名>')` 加载全文。"
                        )
                        ctx.system_parts.append("\n".join(ref_lines))

                    # enhancement zone (能力型 — 优先级高于知识型)
                    if enhancement_skills:
                        enh_lines = ["## 能力技能 · Capability Skills", ""]
                        for s in enhancement_skills:
                            prefix = "✅" if s.name in ctx.loaded_skills else "🛠️"
                            enh_lines.append(f"{prefix} **{s.name}**")
                            enh_lines.append(f"   {s.description}")
                            if s.name in ctx.loaded_skills:
                                enh_lines.append("   *(已加载)*")
                            enh_lines.append("")
                        enh_lines.append(
                            "> 需要时调用 `skill(action='view', name='<技能名>')` 加载全文。"
                        )
                        ctx.system_parts.append("\n".join(enh_lines))
            except Exception:
                # Fallback to old SkillIndexBuilder if SkillLoader unavailable
                index_builder = SkillIndexBuilder(self.skills_dir)
                entries = index_builder.build_index()
                if entries:
                    skill_index_text = index_builder.format_for_context(
                        entries, loaded_skills=ctx.loaded_skills
                    )
                    ctx.system_parts.append(skill_index_text)

        # [5] 工具定义 ────────────────────────
        if tool_defs:
            td_text = "# Tools\n" + "\n".join(
                f"- **{t.get('name', '?')}**: {t.get('description', '')}"
                for t in tool_defs
            )
            ctx.system_parts.append(td_text)

        # [5b] 数据库地图（db_query 白名单 + 用途）──────────────────────
        #      紧贴工具定义之后：说清「哪些库能查、传什么名字、别用 terminal 直连」
        #      —— 这一段的缺席是「只读探针走 terminal sqlite3 → P0 审批卡」的成因之一
        #      （#282 defect 4）。内容渲染自 tools/db_query.py::db_map_block（唯一真源）。
        from ..tools.db_query import db_map_block

        ctx.system_parts.append(db_map_block())

        # [6] 记忆注入（群聊感知 / 私聊）───────
        if user_id or (event and getattr(event, "chat_id", None)):
            is_group = False
            mentions: list[str] = []
            if event:
                is_group = getattr(event, "is_group_chat", False)
                mentions = getattr(event, "mentions", []) or []

            if is_group:
                memory_block = await self.group_injector.inject_for_mentions(
                    mentioned_user_ids=mentions,
                    agent_profile=agent_profile,
                )
            else:
                memory_block = await self.injector.build_injection(
                    user_id, agent_profile
                )

            if memory_block:
                ctx.system_parts.append(memory_block)

        # [7] C3: 辩证用户画像注入——————
        #     Zone 2 位置 7，紧贴 memories 之后
        #     读路径不需要 LLM（ProfileBuilder.get_profile_injection 只读 SQL）——
        #     不因 ``self._llm`` 缺省而跳过：画像接线且默认开启（#537）。
        if user_id and agent_profile:
            try:
                from ..memory.profile_builder import ProfileBuilder
                builder = ProfileBuilder(self._llm, self.backend)
                profile_block = await builder.get_profile_injection(
                    user_id, agent_profile,
                )
                if profile_block:
                    ctx.system_parts.append(profile_block)
            except Exception as e:
                import logging
                logging.getLogger("shepherd.context").debug(
                    f"画像注入跳过 (agent={agent_profile}): {e}"
                )

        # [8] Flow Enforcer 指令（需求单、coding-flow 等）──
        #     Zone 2 位置 8，需求确认后相对稳定
        #     v1.2: 不再消费清空 — Gateway 每次 on_msg 统一 set_flow_instructions()
        #     Not consumed here: Gateway is responsible for re-setting each message.
        if self._flow_instructions_text:
            ctx.system_parts.append(self._flow_instructions_text)

        # [9] 共享记忆游标信号（v1.2）────────────
        if agent_profile and self.db_path:
            try:
                shared_block = self._inject_shared_signals(agent_profile)
                if shared_block:
                    ctx.system_parts.append(shared_block)
            except Exception as e:
                import logging
                logging.getLogger("shepherd.context").warning(
                    f"共享记忆注入失败 (agent={agent_profile}): {e}"
                )

        # Zone 2→3 分隔 · Environment → Task
        ctx.system_parts.append(
            "\n---\n"
            "## ═══ Zone 3: 你要做什么 · Task ═══\n"
            "---\n"
        )

        # ═══════════════════════════════════════════════════════════
        # Zone 3: 你要做什么 · Task（稳定度 ★☆☆☆☆）
        # ═══════════════════════════════════════════════════════════

        # [10] 日期锚 · Date anchor（日粒度 · #459）──────────────
        #      位置即语义：只有易变区可以带「会变的东西」。Zone 1/2 是 prompt-cache
        #      的稳定前缀（跨日不许变），分钟级时间戳更是每轮击穿 ⇒ 都不放。
        #      这里放的是**日**粒度：「今天几号」是模型自己拿不到的那一个数，
        #      同一天内逐字节稳定，跨日翻转。
        ctx.system_parts.append(render_date_anchor(self._clock()))

        # [10.5] 逐轮事实预取 · Semantic prefetch（0.9.0 M5 · Zone 3 易变区）──
        #        位置即语义：每轮按用户这句话变的块只能落易变区；放 Zone 1/2 会
        #        击穿 prompt-cache 的稳定前缀。空串 ⇒ 一个字节都不加（关闭时与
        #        0.8.3 逐字节一致，无空标题、无额外分隔）。不写回 history。
        if semantic_prefetch:
            ctx.system_parts.append(semantic_prefetch)

        # [11] 共享感知信号──────────────
        if self._perceived_signals_text:
            ctx.system_parts.append(self._perceived_signals_text)
            self._perceived_signals_text = ""  # consumed

        # ── 对话历史 ───────────────────────────
        ctx.messages = list(history) if history else []

        # ── Token 预算 + 关联感知压缩 ───────
        usage = ctx.estimate_tokens()
        if self.budget.should_compress(usage) and self._compressor:
            try:
                # 获取最新消息用于关联感知
                latest_msg = ""
                if event:
                    latest_msg = getattr(event, "content", "") or ""
                elif history:
                    last_user = ""
                    for m in reversed(history):
                        if m.get("role") == "user":
                            last_user = m.get("content", "")
                            break
                    latest_msg = last_user

                tail_turns = max(
                    1,
                    tail_turn_count(
                        ctx.messages,
                        min_messages=max(1, int(self.compression.protect_last_n)),
                        max_tail_tokens=tail_token_budget(self.compression.context_length),
                    ),
                )
                compress_result = await self._compressor.compress_with_relevance(
                    messages=ctx.messages,
                    latest_message=str(latest_msg)[:500],
                    protected_turns=tail_turns,
                )
                # 将压缩摘要前置到 system prompt
                if compress_result.summary and compress_result.summary != "(too short to compress)":
                    ctx.system_parts.insert(
                        1,  # 放在 soul 之后
                        f"## 历史摘要\n{compress_result.summary}",
                    )
                    # ② 从 ctx.messages 删除中间轮次，保留头尾原文（中间已由摘要取代）
                    #    尾部保留条数来自压缩策略（protect_last_n），不再写死 5
                    ctx.messages = _keep_head_tail_turns(
                        ctx.messages,
                        head=3,
                        tail=tail_turns,
                    )
                    # ③ 记录压缩结果（P1 context-check 用：checker 会写入 compression_batches）
                    ctx.compression = compress_result
            except Exception:
                pass  # 压缩失败不影响主流程

        # ── 预算快照 ────────────────────────────
        ctx.budget = self.budget.build_snapshot(
            session_id="",
            system_texts=ctx.system_parts,
            tool_defs=tool_defs,
            dialogue=ctx.messages,
            memory_block="",
            skill_texts=None,
        )

        # 📐 上下文状态
        tokens = ctx.estimate_tokens()
        budget = self.budget.context_limit
        pct = (tokens / budget * 100) if budget > 0 else 0
        print(
            f"[context] 📐 上下文: {tokens:,} tokens ({pct:.1f}% 预算)"
            f" · 压缩触发 {self.compression.threshold_tokens:,}"
            f"{self._compression_state_suffix()}",
            file=sys.stderr, flush=True,
        )

        return ctx

    def _compression_state_suffix(self) -> str:
        """压缩状态后缀：关时带原因（reasoning replay 保护 / 显式关闭）· State suffix."""
        if self.compression.enabled:
            return ""
        if self.compression.disabled_reason == DISABLED_REASON_REASONING_REPLAY:
            return (
                " · 压缩已关（preserve_reasoning_history 显式 opt-in："
                "reasoning replay 保护，跳过历史重写）"
            )
        return " · 压缩已关"

    def estimate_system_tokens(self, ctx: AgentContext) -> int:
        """估算 system prompt 部分的 token 数。"""
        return sum(
            self.budget.estimate_tokens(p) for p in ctx.system_parts
        )
