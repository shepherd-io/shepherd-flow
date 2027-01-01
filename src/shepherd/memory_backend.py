"""
印记后端 — MemoryBackend 抽象接口 + ImprintBackend SQLite 实现。

用法:
    backend = ImprintBackend("~/.shepherd/data/memory.db")
    record = MemoryRecord(scope="user", user_id="ou_xxx", ...)
    rid = await backend.store(record)
    results = await backend.retrieve("ou_xxx", "user", limit=5)

Design: docs/design/session-and-memory.md
"""

from __future__ import annotations

import json as _json
import logging
import os
import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: 归档原因里会触发 lineage 级联的两个取值（0.9.0 M8 · #538-c）——
#: 与 ``shepherd.memory.lineage.CASCADE_REASON_FOR`` 同一集合。
_CASCADE_ARCHIVE_REASONS: tuple[str, ...] = ("expired", "superseded")


# ═══════════════════════════════════════════════
# Data model
# ═══════════════════════════════════════════════

#: 记忆检索/注入的**唯一**排序键（置信度 → 证据数 → 最近被用 → id 兜底）·
#: Single source of the memory ranking order: confidence, evidence, recency, id.
#:
#: 注入器（``retrieve_by_tier`` / 共享长期段）与 ``tools/memory_search.py`` 都引用
#: 这一个常量 —— 两处各写一份 ``ORDER BY`` 就是下一次「注入块顺序 ≠ 召回顺序」的
#: 漂移（docs/design/memory-retrieval-governance.md §2.2.3）。改排序时两边一起变。
#:
#: ``COALESCE(last_accessed, updated_at)`` 是**回退键**（#535）：同 confidence、同
#: evidence_count 时才看「最近被显式用过」，从未被用过（NULL）就退回 ``updated_at``；
#: ``id`` 兜底保证确定性。排序**不读** ``now`` —— 同一记忆集合两次构建必须逐字节相等。
MEMORY_ORDER_BY = (
    "confidence DESC, evidence_count DESC, COALESCE(last_accessed, updated_at) DESC, id DESC"
)


def norm(text: Optional[str]) -> str:
    """记忆比对用的**保守归一化** · Conservative comparison key.

    只做三件事：``strip`` + ``casefold`` + 空白折叠（``" ".join(s.split())``）。

    - **只用于比较**，不改写落库原文（库里存什么就是什么）。
    - 不做标点 / 同义词归一（语义风险：把「喜欢 A」和「不喜欢 A」归成同一条是事故）。
    - 去重键 / 冲突键（predicate + object）都走这一个函数；两处各写一份归一化就是下一次
      「大小写变体判不重」的漂移。

    docs/design/memory-retrieval-governance.md §3.4.2；docs/design/memory-write-channel.md §6。
    """
    return " ".join((text or "").split()).casefold()


# ═══════════════════════════════════════════════
# 0.9.0 M2 · 关键词 / 实体 / 过期时间的校验与归一化
# ═══════════════════════════════════════════════
#
# Design: docs/design/memory-retrieval-governance.md §7.8（事实关键词双通道 / expires_at）。写入层（``ImprintBackend``）与
# 两条入口（``remember`` 显式 / ``MemoryGate`` 刻印）共用这里的**唯一**校验与归一化实现。

#: 单个关键词的字符上限（设计：单个 ≤64 字符）· Max chars of one keyword term.
KEYWORD_MAX_CHARS = 64

#: 单个实体名的字符上限 · Max chars of one entity name.
ENTITY_MAX_CHARS = 100

#: 单次显式写入的实体条数上限 · Max entities per explicit write.
ENTITY_MAX_COUNT = 12


def keyword_policy_defaults() -> tuple[int, int]:
    """关键词策略的**代码默认值**：``(auto_promote_after, max)``。

    🔴 单一真源 = ``config_loader.DEFAULT_CONFIG['memory']['keywords']`` —— 本函数不在
    这里另写数字，只负责取（函数内 import：本模块顶层不引 shepherd 包内模块，避免导入环）。
    """
    from .config_loader import DEFAULT_CONFIG

    block = ((DEFAULT_CONFIG.get("memory") or {}).get("keywords") or {})
    return int(block.get("auto_promote_after", 2)), int(block.get("max", 12))


def parse_keywords(text: Optional[str]) -> list[str]:
    """``memories.keywords`` 列（空格分隔）→ 词表 · Parse the space-separated column."""
    return [term for term in (text or "").split() if term]


def _coerce_keyword_term(raw: Any) -> Optional[str]:
    """单个关键词的**宽松**归一化（非法返回 ``None``，由调用方决定丢还是拒）。

    合法 = 非空字符串、去空白后 ≤ :data:`KEYWORD_MAX_CHARS`、**不含空白**（列是空格分隔
    词表：带空格的词存进去会被读回成两个词，静默变形 ⇒ 一律不认）。
    """
    if not isinstance(raw, str):
        return None
    term = raw.strip()
    if not term or len(term) > KEYWORD_MAX_CHARS:
        return None
    if any(ch.isspace() for ch in term):
        return None
    return term


def normalize_keywords(
    terms: Optional[Iterable[Any]], *, limit: Optional[int] = None,
) -> list[str]:
    """宽松归一化：丢弃非法项，去重（按 ``norm``，忽略大小写），保留首次出现的原文形态。

    用于**观测**路径（刻印 LLM 输出的第 5 段 / 已有列读回）：一个坏词不该让整条候选作废。
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in terms or ():
        term = _coerce_keyword_term(raw)
        if term is None:
            continue
        key = norm(term)
        if key in seen:
            continue
        seen.add(key)
        out.append(term)
        if limit is not None and len(out) >= limit:
            break
    return out


def validate_keywords(
    terms: Any, *, max_keywords: Optional[int] = None,
) -> list[str]:
    """显式 ``keywords`` 参数校验 —— **非法直接拒绝**（``ValueError``），不静默夹取。

    规则（设计 §二·补）：必须是字符串列表、每项非空且 ≤ :data:`KEYWORD_MAX_CHARS`、
    不含空白、按 ``norm`` 去重后 1–``max_keywords``（缺省 = ``memory.keywords.max``）个。
    """
    if not isinstance(terms, (list, tuple)):
        raise ValueError("keywords 必须是字符串列表 · must be a list of strings")
    if max_keywords is None:
        max_keywords = keyword_policy_defaults()[1]
    limit = max(1, int(max_keywords))
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in terms:
        if not isinstance(raw, str):
            raise ValueError(f"keywords 每项必须是字符串，得到 {raw!r}")
        term = raw.strip()
        if not term:
            raise ValueError("keywords 不能有空项 · empty keyword")
        if len(term) > KEYWORD_MAX_CHARS:
            raise ValueError(
                f"关键词过长（{len(term)} > {KEYWORD_MAX_CHARS} 字符）: {term[:24]!r}…"
            )
        if any(ch.isspace() for ch in term):
            raise ValueError(
                f"关键词不能含空白（存储为空格分隔词表）: {term!r}"
            )
        key = norm(term)
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(term)
    if not cleaned:
        raise ValueError("keywords 至少 1 个 · at least one keyword required")
    if len(cleaned) > limit:
        raise ValueError(
            f"keywords 最多 {limit} 个，得到 {len(cleaned)} 个 · too many keywords"
        )
    return cleaned


def normalize_entities(terms: Optional[Iterable[Any]]) -> list[str]:
    """宽松归一化实体名：折叠空白、去重（``norm``），保留首次出现的形态。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in terms or ():
        if not isinstance(raw, str):
            continue
        name = " ".join(raw.split())
        if not name or len(name) > ENTITY_MAX_CHARS:
            continue
        key = norm(name)
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


def validate_entities(
    terms: Any, *, max_count: int = ENTITY_MAX_COUNT,
) -> list[str]:
    """显式 ``entities`` 参数校验 —— 非法直接拒绝（``ValueError``）。"""
    if not isinstance(terms, (list, tuple)):
        raise ValueError("entities 必须是字符串列表 · must be a list of strings")
    cleaned = normalize_entities(terms)
    if not cleaned:
        raise ValueError("entities 至少 1 个非空名称 · at least one entity required")
    if len(cleaned) > max_count:
        raise ValueError(
            f"entities 最多 {max_count} 个，得到 {len(cleaned)} 个 · too many entities"
        )
    return cleaned


def normalize_expires_at(raw: Any, *, now: Optional[datetime] = None) -> str:
    """校验并归一化 ``expires_at`` —— 入参必须 ISO-8601 且**晚于当前时间**。

    非法直接拒绝（``ValueError``），不夹取（与 ``confidence`` 越界同风格）。
    返回值统一写成**本地时间** ``%Y-%m-%d %H:%M:%S``：与库内其余时间列同格式，
    ``expires_at`` 的到期判定（sweep）用 ``expires_at <= datetime('now','localtime')``
    字符串比较 —— 带 ``T`` / 时区偏移的 ISO 串在这种比较下会错序，所以落库前归一化。
    """
    if not isinstance(raw, str):
        raise ValueError(f"expires_at 必须是 ISO-8601 字符串，得到 {raw!r}")
    text = raw.strip()
    if not text:
        raise ValueError("expires_at 不能为空串 · empty expires_at")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            f"expires_at 不是合法的 ISO-8601 时间: {raw!r}"
        ) from None
    current = now or datetime.now().astimezone()
    tz = current.tzinfo
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    else:
        parsed = parsed.astimezone(tz)
    if parsed <= current:
        raise ValueError(
            "expires_at 必须晚于当前时间"
            f"（{current.strftime('%Y-%m-%d %H:%M:%S')}）: {raw!r}"
        )
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class MemoryRecord:
    """单条记忆记录 — 三层记忆模型 v1.2。"""

    scope: str              # 'user' | 'agent'
    user_id: Optional[str]  # NULL when scope='agent'
    agent_profile: str
    category: str           # 'fact' | 'preference' | 'lesson' | 'pattern'
    predicate: str
    object: str
    confidence: float = 0.5
    #: 来源：冲突仲裁的输入（``ConflictResolver.SOURCE_RANK`` 必须有档位）。
    #: 已登记取值：stated / agent / observed / inbound / deduced / process_execution / curator。
    source: str = "stated"
    evidence_count: int = 1
    status: str = "active"
    contradiction_flag: bool = False
    superseded_by: Optional[int] = None
    last_accessed: Optional[str] = None
    # ── 三层记忆模型 ──
    tier: str = "short_term"        # 'short_term' | 'decay' | 'long_term'
    decay_started_at: Optional[str] = None
    decay_stopped_at: Optional[str] = None
    confirmed_by_user: bool = False
    confirmed_at: Optional[str] = None
    is_shared: bool = False         # 流程来源的共享标记（gate.extract_process 写入；共享长期 = tier='long_term' AND is_shared=1）
    challenged: bool = False        # 矛盾检测标记
    id: Optional[int] = None
    created_at: str = ""
    updated_at: str = ""
    # ── 0.9.0 M2（迁移 077 的三列；默认值兼容旧调用）· Fact store columns ──
    # keywords：已确认的检索词（空格分隔词表，见 ``parse_keywords``）；
    # trust_score：反馈信任分（与 ``confidence`` 原义分离，不许互相顶替）；
    # expires_at：过期时间（本地时间 "%Y-%m-%d %H:%M:%S"；None = 不过期）。
    keywords: str = ""
    trust_score: float = 0.5
    expires_at: Optional[str] = None


@dataclass
class MemoryStats:
    """记忆容量统计。"""

    total: int = 0
    active_count: int = 0
    archived_count: int = 0
    by_category: dict[str, int] = field(default_factory=dict)


# ═══════════════════════════════════════════════
# Abstract backend
# ═══════════════════════════════════════════════

class MemoryBackend(ABC):
    """印记后端抽象接口。"""

    @abstractmethod
    async def store(self, record: MemoryRecord) -> int:
        """存储记忆。返回 id。

        0.9.0 M2 起同时落三列：``keywords``（空格分隔已确认检索词）、``trust_score``
        （反馈信任分，默认 0.5）、``expires_at``（过期时间，默认 ``None`` = 不过期）。
        三者都有默认值 ⇒ **不传这三列的旧调用照常工作**。
        """
        ...

    @abstractmethod
    async def retrieve(
        self,
        user_id: Optional[str],
        scope: str,
        agent_profile: Optional[str] = None,
        limit: int = 5,
    ) -> list[MemoryRecord]:
        """取出 top-N 记忆（``MEMORY_ORDER_BY`` 排序）。**纯读**：不写 ``last_accessed``。"""
        ...

    @abstractmethod
    async def touch_accessed(self, record_ids: Sequence[int]) -> int:
        """使用计量：只更新 ``last_accessed`` 一列，返回更新行数。

        唯一的写手是 ``memory_search`` 命中后的 best-effort 调用（#535）——
        改的是「最近被显式用过」的计量，不是记忆内容（content / evidence /
        status 一律不动），也不进衰减速率计算。
        """
        ...

    @abstractmethod
    async def search(
        self,
        query: str,
        user_id: Optional[str] = None,
        limit: int = 5,
    ) -> list[MemoryRecord]:
        """关键词搜索记忆。"""
        ...

    @abstractmethod
    async def archive(self, record_id: int) -> None:
        """归档单条记忆（status='archived'）。"""
        ...

    @abstractmethod
    async def archive_lowest_confidence(
        self,
        user_id: Optional[str],
        scope: str,
        limit: int,
    ) -> int:
        """归档最低置信度记忆。返回归档数量。"""
        ...

    @abstractmethod
    async def stats(self, user_id: Optional[str] = None) -> MemoryStats:
        """容量统计。"""
        ...

    @abstractmethod
    async def export(
        self,
        user_id: str | None = None,
        *,
        scope: str | None = None,
        agent_profile: str | None = None,
        exclude_category: str | None = None,
    ) -> list[MemoryRecord]:
        """批量导出 active 记忆（可选按 scope / agent_profile / category 收窄）。"""
        ...

    @abstractmethod
    async def update_evidence(
        self,
        predicate: str,
        object: str,
        user_id: Optional[str] = None,
    ) -> int:
        """递增 evidence_count（去重验证）。返回 updated 数量。"""
        ...

    @abstractmethod
    async def update_evidence_by_id(self, record_id: int) -> int:
        """按 id 递增 evidence_count 并重置衰减钟（归一化去重命中时用）。返回 updated 数量。"""
        ...

    @abstractmethod
    async def search_by_predicate(
        self,
        predicate: str,
        user_id: Optional[str] = None,
        agent_profile: Optional[str] = None,
        limit: int = 10,
    ) -> list[MemoryRecord]:
        """精确 predicate 查找 active 记录（可按 ``agent_profile`` 收窄）。"""
        ...

    @abstractmethod
    async def list_active(
        self,
        scope: str,
        user_id: Optional[str] = None,
        agent_profile: Optional[str] = None,
    ) -> list[MemoryRecord]:
        """列出某 scope（+ user_id / agent_profile）下的全部 active 行。

        归一化去重 / 冲突比对要在**内存**里按 ``norm(predicate)`` / ``norm(object)`` 比较
        （大小写 / 空白变体在 SQL 里精确匹配不到）⇒ 闸门一次性取该用户的 active 行。
        ``agent_profile=None`` ⇒ 不按 profile 收窄（跨 profile 分歧只报告用）。
        """
        ...

    @abstractmethod
    async def set_contradiction_flag(
        self, record_id: int, flag: bool = True,
    ) -> None:
        """设置 contradiction_flag。"""
        ...

    @abstractmethod
    async def set_superseded_by(
        self, record_id: int, superseded_by_id: int,
    ) -> None:
        """设置 superseded_by 外键。"""
        ...

    # ── 共享信号层 ─────────────────────

    @abstractmethod
    async def write_signal(self, signal) -> str:
        """写入共享信号到 memories 表（layer='shared'）。返回 memory_id 字符串。

        Args:
            signal: ContextSignal 实例

        Returns:
            memory_id 字符串
        """
        ...

    @abstractmethod
    async def query_signals(
        self, since: str, profile: str, limit: int = 50,
    ) -> list:
        """查询当前 Agent 尚未感知的共享信号。

        Args:
            since: ISO datetime 字符串，只查此时间之后的信号
            profile: 当前 Agent profile ID
            limit: 最大返回条数（默认 50）

        Returns:
            list[ContextSignal]
        """
        ...

    @abstractmethod
    async def mark_perceived(self, memory_id: str, profile: str) -> None:
        """将 profile 追加到信号的 perceived_by JSON 数组。

        防止同一 Agent 重复感知同一条信号。

        Args:
            memory_id: 信号记录在 memories 表中的 id（字符串形式）
            profile: Agent profile ID
        """
        ...

    # ── 三层记忆操作 ──────────────

    @abstractmethod
    async def retrieve_by_tier(
        self, user_id: Optional[str], tier: str,
        agent_profile: Optional[str] = None,
        limit: int = 5,
    ) -> list[MemoryRecord]:
        """按 tier 层级取出 top-N 记忆。

        Args:
            tier: 'short_term' | 'decay' | 'long_term'
            agent_profile: 可选，限定 agent（用于自有长期记忆）
        """
        ...

    async def count_by_tier(
        self, user_id: Optional[str], tier: str,
        agent_profile: Optional[str] = None,
    ) -> int:
        """按 tier 统计 active 总数 —— 过滤条件与 ``retrieve_by_tier`` 必须逐字相同。"""
        raise NotImplementedError

    @abstractmethod
    async def get_decay_candidates(
        self, days_since: int = 7, limit: int = 100,
    ) -> list[MemoryRecord]:
        """获取需要衰减检查的记忆候选。

        Args:
            days_since: 距上次衰减/创建超过此天数的记忆
        """
        ...

    @abstractmethod
    async def promote_tier(
        self, record_id: int, new_tier: str, lock_confidence: bool = False,
    ) -> None:
        """晋升记忆层级。

        Args:
            lock_confidence: True 时停止衰减（晋升为 long_term）
        """
        ...

    @abstractmethod
    async def apply_decay(
        self, record_id: int, multiplier: float,
    ) -> float:
        """对单条记忆应用衰减因子。返回新 confidence。"""
        ...

    @abstractmethod
    async def archive_to_external(
        self, record_id: int, reason: str,
    ) -> Optional[Any]:
        """将记忆归档到 memory_archive 并从 memories 删除。

        Args:
            reason: 'decay_bottom' | 'capacity_overflow' | 'manual' |
                'expired'（M7）| 'superseded'

        Returns:
            ``reason`` 为 ``'expired'`` / ``'superseded'`` 且级联跑过时返回
            ``LineageCascadeResult``（0.9.0 M8 · #538-c；级联整体异常也返回携带
            ``errors`` 的结果，不再返回 ``None``），其余 ``reason`` ⇒ ``None``。
        """
        ...

    @abstractmethod
    async def confirm_memory(self, record_id: int) -> None:
        """人工确认记忆：晋升为长期记忆并锁定衰减。

        UPDATE: tier='long_term', confirmed_by_user=1,
        confirmed_at=NOW, decay_stopped_at=NOW
        """
        ...

    @abstractmethod
    async def mark_challenged(self, record_id: int, flag: bool = True) -> None:
        """标记长期记忆为被挑战（矛盾检测触发）。"""
        ...

    @abstractmethod
    async def find_by_predicate_object(
        self, predicate: str, object: str,
        exclude_agent: Optional[str] = None,
    ) -> list[MemoryRecord]:
        """精确查找 predicate+object 匹配（用于跨 Agent 去重）。"""
        ...

    @abstractmethod
    async def find_active_by_agent_predicate(
        self, predicate: str, agent_profile: str, limit: Optional[int] = 10,
    ) -> list[MemoryRecord]:
        """按 (agent_profile, **归一化** predicate) 查 active 记录（自有长期记忆去重键）。

        只读。供 ``remember`` 的两条路径定位旧条：

        - ``action='add'``：同一 predicate 二次写入时归档旧条 + 写新条；
        - ``action='forget'``：按 predicate 归样本 profile 的 active 条。

        比较键走 ``norm``（strip + casefold + 空白折叠）—— 大小写 / 空白变体同样命中，
        但**不改写落库原文**（docs/design/memory-write-channel.md §3.4 / §3.1）。
        覆盖 ``scope='agent'`` 与 ``scope='user'`` 中归属该 profile 的行；
        ``limit=None`` ⇒ 不截断。返回按 confidence / updated_at 降序。
        """
        ...

    # ── 0.9.0 M2 · 关键词观察层 / 显式确认 / 关系边 / 实体（非抽象，旧实现可不动）──

    async def record_keyword_candidates(
        self,
        memory_id: int,
        terms: Sequence[str],
        *,
        source: str = "imprint",
        auto_promote_after: Optional[int] = None,
        max_keywords: Optional[int] = None,
    ) -> dict[str, Any]:
        """刻印观察：候选词 upsert 进 ``memory_keyword_candidates``（``seen_count`` 累加），
        达 ``auto_promote_after`` 且未超 ``max_keywords`` 时转正进 ``memories.keywords``。

        自动转正只作用于 ``source='imprint'`` 的候选行；``source='explicit'`` 的行
        （显式确认 / 显式删除留下的行）只由 ``confirm_explicit_keywords`` 改写
        ``promoted`` 与 ``memories.keywords`` —— 显式删除是 sticky 的。

        返回 ``{"keywords": [...], "promoted": [...], "candidates": [...]}``。
        """
        raise NotImplementedError

    async def confirm_explicit_keywords(
        self,
        memory_id: int,
        *,
        add: Sequence[str] = (),
        remove: Sequence[str] = (),
        max_keywords: Optional[int] = None,
    ) -> dict[str, Any]:
        """显式确认 / 删除关键词：立即改写 ``memories.keywords``，候选行标
        ``source='explicit'`` + ``promoted=1``（删除后 ``promoted=0``，行保留）。

        返回 ``{"keywords": [...], "added": [...], "removed": [...], "rejected": [...]}``。
        """
        raise NotImplementedError

    async def list_keyword_candidates(
        self, memory_id: int, *, promoted: Optional[bool] = None,
    ) -> list[dict[str, Any]]:
        """读该记忆的关键词候选行（可按 promoted 过滤）。"""
        raise NotImplementedError

    async def record_feedback(
        self,
        memory_id: int,
        *,
        actor_profile: str,
        helpful: bool,
        reason: str = "",
        actor_kind: str = "agent",
    ) -> Optional[dict[str, Any]]:
        """记录一次事实反馈（``memory_feedback`` + 同事务更新 ``trust_score``）。

        只接受本 profile 的 active 行（``agent_profile = actor_profile`` ·
        ``status='active'`` · ``category <> 'signal'``），否则返回 ``None``。
        ``trust_score += 0.1``（helpful）/ ``-= 0.1``，clamp ``[0, 1]``；
        **不改** ``confidence`` / ``evidence_count`` / ``status`` / ``updated_at``。
        返回 ``{"fact_id", "helpful", "trust_before", "trust_after", "feedback_id"}``。
        """
        raise NotImplementedError

    async def list_memory_links(
        self, memory_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """读 ``memory_links`` 边（child → parent）；``memory_id`` 给出时只取相邻边。"""
        raise NotImplementedError

    async def add_memory_link(
        self, child_id: int, parent_id: int, relation: str,
    ) -> bool:
        """写一条 ``memory_links`` 边（child → parent）；拒绝自环、成环与跨 profile。幂等。"""
        raise NotImplementedError

    async def link_memory_entities(
        self,
        memory_id: int,
        entities: Sequence[str],
        agent_profile: str,
        relation: str = "about",
    ) -> list[str]:
        """解析 / 创建本 profile 的实体并写 ``memory_entity_links``。返回实体规范名列表。"""
        raise NotImplementedError


# ═══════════════════════════════════════════════
# 0.9.0 M1 · memory 载体 · 事实检索 / Fact Store 基础结构
# ═══════════════════════════════════════════════
#
# 与 ``src/shepherd/migrations/077_memory_fact_store.sql`` **逐句同构**：
# 迁移文件是「新装 / 测试」的权威，本组常量是「已有账本（生产 memory.db 停在载体基线
# 015，运行期不回跑 016+）」的幂等自愈副本。两处 DDL 出现分叉时以迁移文件为准，
# ``tests/test_memory_fact_store_schema.py`` 逐句比对两处文本（改一处必须改两处）。
#
# Design: docs/design/memory-retrieval-governance.md §2.5.1、§3.5。

#: ``memories`` 上后加的三列 —— ``(列名, ADD COLUMN 片段)``，顺序即迁移里的顺序。
#: keywords：检索词（空格分隔）；trust_score：反馈信任分（与 confidence 原义分离）；
#: expires_at：ISO-8601 过期时间（NULL = 不过期）。
MEMORY_FACT_STORE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("keywords", "keywords TEXT NOT NULL DEFAULT ''"),
    ("trust_score", "trust_score REAL NOT NULL DEFAULT 0.5"),
    ("expires_at", "expires_at TEXT"),
)

#: Fact Store 旁表 + 索引 + ``memories_fts`` 虚拟表与三只同步触发器。
#: **不含** ``INSERT INTO memories_fts(memories_fts) VALUES ('rebuild')`` —— 重建只在
#: 「虚拟表是本次新建的」时做（见 :meth:`ImprintBackend._ensure_memory_fact_store`），
#: 否则每次构造 backend 都要扫一遍整张 ``memories``。
MEMORY_FACT_STORE_DDL: tuple[str, ...] = (
    # ── 实体（profile 内命名空间；唯一键按 (agent_profile, …) 复合，不跨 profile 合并）──
    """CREATE TABLE IF NOT EXISTS memory_entities (
    entity_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_profile   TEXT NOT NULL DEFAULT '',
    canonical_name  TEXT NOT NULL,
    norm_name       TEXT NOT NULL,
    kind            TEXT NOT NULL DEFAULT 'thing',
    created_at      TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at      TEXT DEFAULT (datetime('now', 'localtime'))
)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_me_profile_norm
    ON memory_entities(agent_profile, norm_name)""",
    """CREATE TABLE IF NOT EXISTS memory_entity_aliases (
    entity_id     INTEGER NOT NULL,
    alias         TEXT NOT NULL,
    norm_alias    TEXT NOT NULL,
    agent_profile TEXT NOT NULL DEFAULT '',
    created_at    TEXT DEFAULT (datetime('now', 'localtime')),
    PRIMARY KEY (entity_id, norm_alias)
)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_mea_profile_norm
    ON memory_entity_aliases(agent_profile, norm_alias)""",
    """CREATE TABLE IF NOT EXISTS memory_entity_links (
    memory_id INTEGER NOT NULL,
    entity_id INTEGER NOT NULL,
    relation  TEXT NOT NULL DEFAULT 'about',
    PRIMARY KEY (memory_id, entity_id)
)""",
    "CREATE INDEX IF NOT EXISTS idx_mel_entity ON memory_entity_links(entity_id)",
    # ── 事实关系边（Fact Store 的 related 与 #538 的 lineage 共用）──
    """CREATE TABLE IF NOT EXISTS memory_links (
    child_id   INTEGER NOT NULL,
    parent_id  INTEGER NOT NULL,
    relation   TEXT NOT NULL CHECK (
        relation IN ('derived_from', 'supersedes', 'contradicts', 'relates_to')
    ),
    created_at TEXT DEFAULT (datetime('now', 'localtime')),
    PRIMARY KEY (child_id, parent_id, relation)
)""",
    "CREATE INDEX IF NOT EXISTS idx_ml_parent ON memory_links(parent_id)",
    # ── 反馈（每次反馈留一行；trust_score 由同一事务更新）──
    """CREATE TABLE IF NOT EXISTS memory_feedback (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id     INTEGER NOT NULL,
    actor_profile TEXT NOT NULL DEFAULT '',
    actor_kind    TEXT NOT NULL DEFAULT '',
    helpful       INTEGER NOT NULL DEFAULT 0,
    reason        TEXT NOT NULL DEFAULT '',
    created_at    TEXT DEFAULT (datetime('now', 'localtime'))
)""",
    "CREATE INDEX IF NOT EXISTS idx_mfb_memory ON memory_feedback(memory_id)",
    # ── 关键词观察层（候选未转正不进 memories.keywords，也不进 FTS）──
    """CREATE TABLE IF NOT EXISTS memory_keyword_candidates (
    memory_id     INTEGER NOT NULL,
    term          TEXT NOT NULL,
    term_norm     TEXT NOT NULL,
    seen_count    INTEGER NOT NULL DEFAULT 1,
    source        TEXT NOT NULL DEFAULT 'imprint' CHECK (source IN ('imprint', 'explicit')),
    promoted      INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT DEFAULT (datetime('now', 'localtime')),
    last_seen_at  TEXT DEFAULT (datetime('now', 'localtime')),
    PRIMARY KEY (memory_id, term_norm)
)""",
    "CREATE INDEX IF NOT EXISTS idx_mkc_term ON memory_keyword_candidates(term_norm)",
    # ── 全文检索索引（外部内容表，rowid = memories.id）──
    """CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    predicate, object, keywords, category, agent_profile,
    content='memories',
    content_rowid='id'
)""",
    # 触发器：与 memory_archive_fts（015）同款写入形态，另补 au（UPDATE 先删旧值再插新值，
    # 否则改过的 predicate / object / keywords 会留下陈旧索引项）。
    # au 只随 **可索引列** 变化重建（``UPDATE OF predicate, object, keywords, category,
    # agent_profile``）：``last_accessed`` / ``trust_score`` / ``confidence`` 等
    # 非索引列每次写入都会 UPDATE 整行（memory_search 的 touch_accessed、decay、
    # feedback）—— 不限列就是每次都 delete+insert 一次 FTS，写放大 + 拿写锁。
    """CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, predicate, object, keywords, category, agent_profile)
    VALUES (new.id, new.predicate, new.object, new.keywords, new.category, new.agent_profile);
END""",
    """CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, predicate, object, keywords, category, agent_profile)
    VALUES ('delete', old.id, old.predicate, old.object, old.keywords, old.category, old.agent_profile);
END""",
    """CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF predicate, object, keywords, category, agent_profile ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, predicate, object, keywords, category, agent_profile)
    VALUES ('delete', old.id, old.predicate, old.object, old.keywords, old.category, old.agent_profile);
    INSERT INTO memories_fts(rowid, predicate, object, keywords, category, agent_profile)
    VALUES (new.id, new.predicate, new.object, new.keywords, new.category, new.agent_profile);
END""",
)

#: ``memories_fts`` 的三只同步触发器（老库定义可能与 ``MEMORY_FACT_STORE_DDL`` 不一致 ——
#: ``CREATE TRIGGER IF NOT EXISTS`` 不会更新已存在的定义 ⇒ 见 :meth:`ImprintBackend._ensure_fts_triggers`）。
MEMORY_FTS_TRIGGER_NAMES: tuple[str, ...] = ("memories_ai", "memories_ad", "memories_au")

#: 索引重建语句：**只在** ``memories_fts`` 本次新建时执行（老库里已有存量行 ⇒ 索引为空）。
MEMORY_FTS_REBUILD_SQL = "INSERT INTO memories_fts(memories_fts) VALUES ('rebuild')"


def _trigger_ddl_signature(statement: str) -> str:
    """触发器 DDL 的比对指纹：去 ``IF NOT EXISTS`` + 空白折叠。

    SQLite 把 ``CREATE TRIGGER IF NOT EXISTS x …`` 落进 ``sqlite_master`` 时会去掉
    ``IF NOT EXISTS``（其余文本按原样保留）⇒ 直接字符串比较恒不相等。
    """
    return " ".join((statement or "").replace("IF NOT EXISTS ", "", 1).split())


def _fts_trigger_ddl(name: str) -> str:
    """从 :data:`MEMORY_FACT_STORE_DDL` 取名为 ``name`` 的触发器 DDL（唯一真源）。"""
    prefix = f"CREATE TRIGGER IF NOT EXISTS {name} "
    for statement in MEMORY_FACT_STORE_DDL:
        if statement.startswith(prefix):
            return statement
    raise KeyError(f"unknown FTS trigger: {name}")


# ═══════════════════════════════════════════════
# SQLite implementation
# ═══════════════════════════════════════════════

class ImprintBackend(MemoryBackend):
    """SQLite 印记后端 — 默认实现。"""

    def __init__(self, db_path: str = "~/.shepherd/data/memory.db"):
        self.db_path: str = os.path.expanduser(db_path)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        # 运行时首启的唯一迁移入口：014 的 shared_memories / memory_cursors 只有迁移
        # 建得出来（_init_db 只兜底 memories / memory_archive），且多进程首启要 flock 串行。
        # 已全绿的库在这里是 0 变更（账本判空 ⇒ 无 pending）。
        # 函数内 import 沿用本模块惯例：顶层不引 shepherd 包内模块（避免导入环）。
        from shepherd.migration_runner import bootstrap_memory_db

        bootstrap_memory_db(self.db_path)
        self._init_db()

    # ── 连接 ─────────────────────────────────────

    def _init_db(self) -> None:
        """确保 memories 表及索引存在（与 Migration 015 保持同步）。

        迁移（``bootstrap_memory_db``）先跑，本方法只是**兜底**：迁移没覆盖到的老库 /
        迁移目录缺失时仍能建出这两张表。两处 DDL 出现分叉时以迁移文件为准。
        """
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS memories (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope           TEXT NOT NULL,
                    user_id         TEXT,
                    agent_profile   TEXT NOT NULL,
                    category        TEXT NOT NULL,
                    predicate       TEXT NOT NULL,
                    object          TEXT NOT NULL,
                    confidence      REAL DEFAULT 0.5,
                    source          TEXT NOT NULL,
                    evidence_count  INTEGER DEFAULT 1,
                    status          TEXT DEFAULT 'active',
                    contradiction_flag INTEGER DEFAULT 0,
                    superseded_by   INTEGER REFERENCES memories(id),
                    last_accessed   TEXT,
                    -- tiered memory model
                    tier            TEXT DEFAULT 'short_term',
                    decay_started_at TEXT,
                    decay_stopped_at TEXT,
                    confirmed_by_user INTEGER DEFAULT 0,
                    confirmed_at    TEXT,
                    is_shared       INTEGER DEFAULT 0,
                    challenged      INTEGER DEFAULT 0,
                    -- 0.9.0 M1（迁移 077 同构）：检索词 / 反馈信任分 / 过期时间
                    keywords        TEXT NOT NULL DEFAULT '',
                    trust_score     REAL NOT NULL DEFAULT 0.5,
                    expires_at      TEXT,
                    created_at      TEXT DEFAULT (datetime('now', 'localtime')),
                    updated_at      TEXT DEFAULT (datetime('now', 'localtime'))
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_user "
                "ON memories(user_id, scope, status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_predicate "
                "ON memories(predicate, object)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_profile "
                "ON memories(agent_profile)"
            )
            # tiered query indexes
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_tier "
                "ON memories(tier, status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_shared "
                "ON memories(is_shared, tier)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_decay "
                "ON memories(decay_started_at, tier, confidence)"
            )
            # 外存 memory_archive 表
            conn.execute("""
                CREATE TABLE IF NOT EXISTS memory_archive (
                    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    original_id         INTEGER,
                    scope               TEXT NOT NULL,
                    user_id             TEXT,
                    agent_profile       TEXT NOT NULL,
                    category            TEXT,
                    predicate           TEXT NOT NULL,
                    object              TEXT NOT NULL,
                    confidence          REAL,
                    source              TEXT,
                    evidence_count      INTEGER DEFAULT 1,
                    tier                TEXT DEFAULT 'short_term',
                    archived_reason     TEXT NOT NULL,
                    is_shared           INTEGER DEFAULT 0,
                    archived_at         TEXT DEFAULT (datetime('now', 'localtime')),
                    created_at          TEXT DEFAULT (datetime('now', 'localtime'))
                )
            """)
            # ── user_profiles.origin 幂等补列（迁移 076 的运行期同构副本）──
            # 建表由 002 负责（memory 载体基线内），补列由这里负责：生产 memory.db
            # 的账本停在载体基线 015，运行期不回跑 076 ⇒ 由这里按 PRAGMA 判列补齐，
            # 与 migrations/076_user_profiles_origin.sql 列名 / 默认值逐字一致。
            up_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(user_profiles)")
            }
            if up_columns and "origin" not in up_columns:
                conn.execute(
                    "ALTER TABLE user_profiles "
                    "ADD COLUMN origin TEXT NOT NULL DEFAULT 'legacy'"
                )
            # 老库的自愈补列 · Self-heal the missing column on pre-existing tables.
            # 旧版本方法的 DDL 没有 archived_at，而 015 的 idx_ma_agent / idx_ma_user
            # 挂在它上面 ⇒ 「有账本 ⇒ 运行期不跑迁移」的库（生产形态）只能靠这里补。
            # 补列不伪造历史时间：旧记录 archived_at 保持 NULL。
            archive_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(memory_archive)")
            }
            if "archived_at" not in archive_columns:
                conn.execute("ALTER TABLE memory_archive ADD COLUMN archived_at TEXT")
            # 与外存归档查询配套的两个索引（与迁移 015 同形）。
            self._ensure_index(
                conn, "idx_ma_agent", "memory_archive", ("agent_profile", "archived_at")
            )
            self._ensure_index(
                conn, "idx_ma_user", "memory_archive", ("user_id", "archived_at")
            )
            # ── 0.9.0 M1：memories 三列 + memories_fts + 六张旁表（迁移 077 的运行期同构）──
            self._ensure_memory_fact_store(conn)
            conn.commit()

    def _ensure_memory_fact_store(self, conn: sqlite3.Connection) -> None:
        """0.9.0 M1 · 事实检索 / Fact Store 基础结构（迁移 077 的幂等自愈副本）。

        生产 ``memory.db`` 的账本停在载体基线 015，运行期**不回跑** 016+ ⇒ 新列与新表
        只能由这里按实际库状态补齐；新装库同样走这里（``bootstrap_memory_db`` 只建到
        015）。三条纪律：

        1. **补列按 ``PRAGMA table_info`` 判列**（与 076 的 ``origin`` 同口径）：列已在
           就跳过，``ALTER TABLE … ADD COLUMN`` 只跑一次；
        2. **建表 / 索引 / 触发器 / 虚拟表一律 ``IF NOT EXISTS``**，DDL 文本与迁移 077
           逐句一致（``MEMORY_FACT_STORE_DDL``，改一处要改两处）；触发器**另做定义校准**
           （:meth:`_ensure_fts_triggers`）—— ``IF NOT EXISTS`` 不会替换老库里的旧定义；
        3. **索引重建只在 ``memories_fts`` 本次新建时做**：账本停在 015 的老库里已有存量
           行，新建的外部内容表索引是空的 ⇒ 必须 ``rebuild`` 一次；否则每次构造
           backend 都要扫一遍整张 ``memories``（无谓开销）。
        """
        columns = {row[1] for row in conn.execute("PRAGMA table_info(memories)")}
        for column, ddl in MEMORY_FACT_STORE_COLUMNS:
            if column not in columns:
                conn.execute(f"ALTER TABLE memories ADD COLUMN {ddl}")
        fts_existed = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memories_fts'"
            ).fetchone()
            is not None
        )
        for statement in MEMORY_FACT_STORE_DDL:
            conn.execute(statement)
        self._ensure_fts_triggers(conn)
        if not fts_existed:
            conn.execute(MEMORY_FTS_REBUILD_SQL)

    @staticmethod
    def _ensure_fts_triggers(conn: sqlite3.Connection) -> None:
        """按 ``sqlite_master`` 里的**实际定义**校准 ``memories_fts`` 三只同步触发器。

        ``CREATE TRIGGER IF NOT EXISTS`` 遇到同名触发器直接跳过 ⇒ 老库（已带旧定义，例如
        0.9.0 的 ``memories_au AFTER UPDATE ON memories``：任意列 UPDATE 都 delete+insert
        一次 FTS）永远不会被升级。这里逐只比对归一化后的 DDL（SQLite 落盘会丢掉
        ``IF NOT EXISTS``，故按去该串 + 空白折叠比对），不一致就 drop 再建；对得上就
        一条 DDL 都不发（幂等，不触碰任何行）。
        """
        for name in MEMORY_FTS_TRIGGER_NAMES:
            desired = _fts_trigger_ddl(name)
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?",
                (name,),
            ).fetchone()
            if row is not None and (
                _trigger_ddl_signature(row["sql"]) == _trigger_ddl_signature(desired)
            ):
                continue
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            conn.execute(desired)

    @staticmethod
    def _ensure_index(
        conn: sqlite3.Connection, name: str, table: str, columns: tuple[str, ...],
    ) -> None:
        """按**列集合**确保索引存在（与迁移 015 同形，不是「同名就算数」）。

        老版本 `_init_db` 把 ``idx_ma_user`` 建在 ``(user_id, agent_profile)`` 上，
        而 015 建的是 ``(user_id, archived_at)`` —— 同名不同形时 ``CREATE INDEX
        IF NOT EXISTS`` 会静默跳过，索引永远停在旧形状。这里按 ``PRAGMA index_info``
        逐列比对，不一致就重建（幂等；索引重建不触碰任何行）。
        """
        existing = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)
        ).fetchone()
        if existing is not None:
            got = tuple(row[2] for row in conn.execute(f'PRAGMA index_info("{name}")'))
            if got == columns:
                return
            conn.execute(f'DROP INDEX IF EXISTS "{name}"')
        conn.execute(
            f'CREATE INDEX IF NOT EXISTS "{name}" ON {table}('
            + ", ".join(columns)
            + ")"
        )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)  # busy_timeout=5000ms
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    # ── 行解析 ───────────────────────────────────

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> MemoryRecord:
        d = dict(row)
        return MemoryRecord(
            id=d["id"],
            scope=d["scope"],
            user_id=d["user_id"],
            agent_profile=d["agent_profile"],
            category=d["category"],
            predicate=d["predicate"],
            object=d["object"],
            confidence=d["confidence"],
            source=d["source"],
            evidence_count=d.get("evidence_count", 1),
            status=d.get("status", "active"),
            contradiction_flag=bool(d.get("contradiction_flag", 0)),
            superseded_by=d.get("superseded_by"),
            last_accessed=d.get("last_accessed"),
            # tiered memory fields
            tier=d.get("tier", "short_term"),
            decay_started_at=d.get("decay_started_at"),
            decay_stopped_at=d.get("decay_stopped_at"),
            confirmed_by_user=bool(d.get("confirmed_by_user", 0)),
            confirmed_at=d.get("confirmed_at"),
            is_shared=bool(d.get("is_shared", 0)),
            challenged=bool(d.get("challenged", 0)),
            created_at=d.get("created_at", ""),
            updated_at=d.get("updated_at", ""),
            # 0.9.0 M2：三列（旧库缺列时按默认值回落）
            keywords=d.get("keywords") or "",
            trust_score=(
                0.5 if d.get("trust_score") is None else float(d["trust_score"])
            ),
            expires_at=d.get("expires_at"),
        )

    @staticmethod
    def _rows_to_records(rows: list[sqlite3.Row]) -> list[MemoryRecord]:
        return [ImprintBackend._row_to_record(r) for r in rows]

    # ── CRUD ─────────────────────────────────────

    def _write_with_retry(self, sql: str, params: tuple, max_retries: int = 3) -> int:
        """带重试的写入封装，处理 SQLite BUSY 错误。

        Returns: cursor.lastrowid
        """
        import time as _time
        for attempt in range(max_retries):
            try:
                with self._connect() as conn:
                    cur = conn.execute(sql, params)
                    conn.commit()
                    return cur.lastrowid
            except sqlite3.OperationalError as e:
                if "database is locked" in str(e) and attempt < max_retries - 1:
                    _time.sleep(0.1 * (attempt + 1))
                    continue
                raise

    async def store(self, record: MemoryRecord) -> int:
        """INSERT INTO memories。返回 id。写入后检查 short_term 配额（50 条上限）。

        0.9.0 M2：同时落 ``keywords`` / ``trust_score`` / ``expires_at``（``MemoryRecord``
        的默认值 = 旧调用形态：``''`` / ``0.5`` / ``NULL``）。
        """
        now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        record_id = self._write_with_retry(
            """INSERT INTO memories
               (scope, user_id, agent_profile, category,
                predicate, object, confidence, source,
                evidence_count, contradiction_flag, superseded_by, last_accessed,
                tier, decay_started_at, decay_stopped_at, confirmed_by_user,
                confirmed_at, is_shared, challenged,
                keywords, trust_score, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                record.scope, record.user_id, record.agent_profile,
                record.category, record.predicate, record.object,
                record.confidence, record.source,
                record.evidence_count,
                1 if record.contradiction_flag else 0,
                record.superseded_by, record.last_accessed,
                record.tier,
                record.decay_started_at,
                record.decay_stopped_at,
                1 if record.confirmed_by_user else 0,
                record.confirmed_at,
                1 if record.is_shared else 0,
                1 if record.challenged else 0,
                record.keywords or "",
                float(record.trust_score),
                record.expires_at,
            ),
        )

        # P0: 写入后检查 short_term 配额（50 条上限）
        if record.tier == "short_term" and record.user_id:
            await self._enforce_short_term_quota(record.user_id)

        return record_id

    # ── P0 配额：short_term 写时检查 ────────────

    async def _count_by_user_tier(self, user_id: str, tier: str) -> int:
        """统计某用户某 tier 的 active 记忆数。"""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) FROM memories
                   WHERE user_id = ? AND tier = ? AND status = 'active'""",
                (user_id, tier),
            ).fetchone()
            return row[0] if row else 0

    async def _enforce_short_term_quota(self, user_id: str) -> int:
        """检查 short_term 配额（50）。超限则归档最低 confidence 条目到 memory_archive。
        返回归档数量。"""
        count = await self._count_by_user_tier(user_id, "short_term")
        if count <= 50:
            return 0

        overflow = count - 50
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT id FROM memories
                   WHERE user_id = ? AND tier = 'short_term' AND status = 'active'
                   ORDER BY confidence ASC
                   LIMIT ?""",
                (user_id, overflow),
            ).fetchall()

        archived = 0
        for row in rows:
            await self.archive_to_external(row["id"], "capacity_overflow")
            archived += 1
        return archived

    async def retrieve(
        self,
        user_id: Optional[str],
        scope: str,
        agent_profile: Optional[str] = None,
        limit: int = 5,
    ) -> list[MemoryRecord]:
        """取出 top-N 记忆（``MEMORY_ORDER_BY`` 排序）。

        🔴 **纯读**（#535）：不再自动 touch ``last_accessed``。本方法的生产调用方
        （群聊感知注入、curator 溢出扫描）只是「看到/扫到」，不是「被使用」——
        把扫描噪声写进 last_accessed 会让下一轮注入排序被副作用污染
        （docs/design/memory-retrieval-governance.md §2.3）。
        使用计量只由 ``memory_search`` 命中后的 :meth:`touch_accessed` 显式写入。
        """
        order = MEMORY_ORDER_BY
        with self._connect() as conn:
            if scope == "user" and user_id:
                rows = conn.execute(
                    f"""SELECT * FROM memories
                       WHERE scope = 'user' AND user_id = ? AND status = 'active'
                       ORDER BY {order}
                       LIMIT ?""",
                    (user_id, limit),
                ).fetchall()
            elif scope == "agent":
                profile_filter = agent_profile if agent_profile else "%"
                rows = conn.execute(
                    f"""SELECT * FROM memories
                       WHERE scope = 'agent' AND agent_profile LIKE ? AND status = 'active'
                       ORDER BY {order}
                       LIMIT ?""",
                    (profile_filter, limit),
                ).fetchall()
            else:
                rows = []

        return self._rows_to_records(rows)

    async def search(
        self,
        query: str,
        user_id: Optional[str] = None,
        limit: int = 5,
    ) -> list[MemoryRecord]:
        """LIKE 关键词搜索（可升级为 FTS5）。"""
        with self._connect() as conn:
            if user_id:
                rows = conn.execute(
                    """SELECT * FROM memories
                       WHERE status = 'active'
                         AND (predicate LIKE ? OR object LIKE ?)
                         AND (user_id = ? OR scope = 'agent')
                       ORDER BY confidence DESC
                       LIMIT ?""",
                    (f"%{query}%", f"%{query}%", user_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM memories
                       WHERE status = 'active'
                         AND (predicate LIKE ? OR object LIKE ?)
                       ORDER BY confidence DESC
                       LIMIT ?""",
                    (f"%{query}%", f"%{query}%", limit),
                ).fetchall()
        return self._rows_to_records(rows)

    async def archive(self, record_id: int) -> None:
        """单条归档。"""
        with self._connect() as conn:
            conn.execute(
                "UPDATE memories SET status = 'archived', updated_at = datetime('now', 'localtime') WHERE id = ?",
                (record_id,),
            )

    async def archive_lowest_confidence(
        self,
        user_id: Optional[str],
        scope: str,
        limit: int,
    ) -> int:
        """归档最低置信度的 limit 条记录。返回归档数量。"""
        with self._connect() as conn:
            if scope == "user" and user_id:
                ids_to_archive = conn.execute(
                    """SELECT id FROM memories
                       WHERE scope = 'user' AND user_id = ? AND status = 'active'
                       ORDER BY confidence ASC, last_accessed ASC NULLS FIRST
                       LIMIT ?""",
                    (user_id, limit),
                ).fetchall()
            elif scope == "agent":
                ids_to_archive = conn.execute(
                    """SELECT id FROM memories
                       WHERE scope = 'agent' AND status = 'active'
                       ORDER BY confidence ASC, last_accessed ASC NULLS FIRST
                       LIMIT ?""",
                    (limit,),
                ).fetchall()
            else:
                return 0

            count = 0
            for row in ids_to_archive:
                conn.execute(
                    "UPDATE memories SET status = 'archived', updated_at = datetime('now', 'localtime') WHERE id = ?",
                    (row["id"],),
                )
                count += 1
            return count

    async def stats(self, user_id: Optional[str] = None) -> MemoryStats:
        """容量统计。"""
        with self._connect() as conn:
            if user_id:
                total = conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE user_id = ?", (user_id,)
                ).fetchone()[0]
                active = conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE user_id = ? AND status = 'active'",
                    (user_id,),
                ).fetchone()[0]
                archived = conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE user_id = ? AND status = 'archived'",
                    (user_id,),
                ).fetchone()[0]
                by_cat_rows = conn.execute(
                    """SELECT category, COUNT(*) as cnt
                       FROM memories WHERE user_id = ? AND status = 'active'
                       GROUP BY category""",
                    (user_id,),
                ).fetchall()
            else:
                total = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
                active = conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE status = 'active'"
                ).fetchone()[0]
                archived = conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE status = 'archived'"
                ).fetchone()[0]
                by_cat_rows = conn.execute(
                    """SELECT category, COUNT(*) as cnt
                       FROM memories WHERE status = 'active'
                       GROUP BY category"""
                ).fetchall()

        return MemoryStats(
            total=total,
            active_count=active,
            archived_count=archived,
            by_category={r["category"]: r["cnt"] for r in by_cat_rows},
        )

    async def export(
        self,
        user_id: str | None = None,
        *,
        scope: str | None = None,
        agent_profile: str | None = None,
        exclude_category: str | None = None,
    ) -> list[MemoryRecord]:
        """批量导出 active 记忆（可选按 scope / agent_profile / category 收窄）。

        缺省行为与历史一致：只按 ``user_id`` 过滤（``None`` / 空串 ⇒ 不按用户过滤）。
        画像构建（``ProfileBuilder``）用 ``scope="user"`` + ``agent_profile`` +
        ``exclude_category="signal"`` 收窄到「同一 user × 同一 profile 的用户记忆」。
        """
        clauses = ["status = 'active'"]
        params: list = []
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        if scope is not None:
            clauses.append("scope = ?")
            params.append(scope)
        if agent_profile is not None:
            clauses.append("agent_profile = ?")
            params.append(agent_profile)
        if exclude_category is not None:
            clauses.append("category <> ?")
            params.append(exclude_category)
        where = " AND ".join(clauses)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories WHERE {where} ORDER BY updated_at DESC",
                params,
            ).fetchall()
        return self._rows_to_records(rows)

    def _bump_evidence(
        self, where_sql: str, params: tuple,
    ) -> int:
        """``evidence_count + 1`` + ``updated_at`` + 重置 ``decay_started_at`` 的唯一实现。

        命中即「被新的对话证据验证」⇒ 同时把 ``decay_started_at`` 重置为当前时刻
        （docs/design/session-and-memory.md §4.4；docs/design/memory-retrieval-governance.md
        §3.4.1；时间格式与 ``promote_tier`` / ``apply_decay`` 一致）。旧库缺列 ⇒
        跳过该列（no-op），仍递增 evidence_count，不崩。
        """
        with self._connect() as conn:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()
            }
            assignments = (
                "evidence_count = evidence_count + 1,"
                " updated_at = datetime('now', 'localtime')"
            )
            if "decay_started_at" in columns:
                assignments += ", decay_started_at = datetime('now', 'localtime')"
            cur = conn.execute(
                f"UPDATE memories SET {assignments} WHERE {where_sql}", params,
            )
            return cur.rowcount

    async def update_evidence(
        self,
        predicate: str,
        object: str,
        user_id: Optional[str] = None,
    ) -> int:
        """递增 evidence_count（已有相同记录时）。返回 updated 数量。

        精确 (predicate, object) 匹配 —— 大小写 / 空白变体命不中（闸门的归一化去重走
        ``update_evidence_by_id``）。命中即验证 ⇒ 衰减钟重置，见 ``_bump_evidence``。
        """
        if user_id:
            return self._bump_evidence(
                "predicate = ? AND object = ? AND user_id = ? "
                "AND scope = 'user' AND status = 'active'",
                (predicate, object, user_id),
            )
        return self._bump_evidence(
            "predicate = ? AND object = ? AND scope = 'agent' AND status = 'active'",
            (predicate, object),
        )

    async def update_evidence_by_id(self, record_id: int) -> int:
        """按 id 递增 evidence_count 并重置衰减钟（归一化去重命中时用）。

        归一化命中的行，其库内原文可能与候选的大小写 / 空白不同 ⇒ 精确 UPDATE 会打空，
        所以按 id 命中。返回 updated 行数（命中 0 行的唯一情形是该行已不是 active）。
        """
        return self._bump_evidence("id = ? AND status = 'active'", (record_id,))

    async def search_by_predicate(
        self,
        predicate: str,
        user_id: Optional[str] = None,
        agent_profile: Optional[str] = None,
        limit: int = 10,
    ) -> list[MemoryRecord]:
        """查找相同 predicate 的 active 记忆（按 confidence DESC，可取 ``agent_profile`` 收窄）。

        精确 predicate 匹配（SQL 层）；归一化比较（大小写 / 空白变体）由调用方在内存里做
        （见 ``norm`` 与 ``list_active``）。
        """
        where = ["predicate = ?", "status = 'active'"]
        params: list = [predicate]
        if user_id:
            where.append("user_id = ?")
            params.append(user_id)
        if agent_profile:
            where.append("agent_profile = ?")
            params.append(agent_profile)
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT * FROM memories
                    WHERE {' AND '.join(where)}
                    ORDER BY confidence DESC
                    LIMIT ?""",
                tuple(params),
            ).fetchall()
        return self._rows_to_records(rows)

    async def list_active(
        self,
        scope: str,
        user_id: Optional[str] = None,
        agent_profile: Optional[str] = None,
    ) -> list[MemoryRecord]:
        """列出某 scope（+ user_id / agent_profile）下的全部 active 行（按 id 升序）。

        闸门写入前的一次性取数：归一化去重与冲突仲裁都要**在内存里**比较
        ``norm(predicate)`` / ``norm(object)``（SQL 精确匹配抓不到大小写 / 空白变体）。
        当前规模（数百行）不建 norm 列、不加迁移。
        """
        where = ["scope = ?", "status = 'active'"]
        params: list = [scope]
        if user_id is not None:
            where.append("user_id = ?")
            params.append(user_id)
        if agent_profile is not None:
            where.append("agent_profile = ?")
            params.append(agent_profile)
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT * FROM memories
                    WHERE {' AND '.join(where)}
                    ORDER BY id ASC""",
                tuple(params),
            ).fetchall()
        return self._rows_to_records(rows)

    # ── 冲突标记 ─────────────────────

    async def set_contradiction_flag(
        self, record_id: int, flag: bool = True,
    ) -> None:
        """Set contradiction_flag on a memory record.
        
        Safe on older databases — no-op if column doesn't exist.
        """
        with self._connect() as conn:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()]
            if "contradiction_flag" not in cols:
                return  # Pre-migration DB, silently skip
            conn.execute(
                "UPDATE memories SET contradiction_flag = ?, "
                "updated_at = datetime('now', 'localtime') WHERE id = ?",
                (1 if flag else 0, record_id),
            )

    async def set_superseded_by(
        self, record_id: int, superseded_by_id: int,
    ) -> None:
        """Set superseded_by foreign key.
        
        Safe on older databases — no-op if column doesn't exist.
        """
        with self._connect() as conn:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()]
            if "superseded_by" not in cols:
                return  # Pre-migration DB, silently skip
            conn.execute(
                "UPDATE memories SET superseded_by = ?, "
                "updated_at = datetime('now', 'localtime') WHERE id = ?",
                (superseded_by_id, record_id),
            )

    # ── 使用计量（#535）─────────────────────────

    async def touch_accessed(self, record_ids: Sequence[int]) -> int:
        """使用计量写入（#535）—— ``last_accessed`` 的**唯一**显式写手。

        只写 ``last_accessed`` 一列：content / evidence_count / status /
        updated_at 都不动（不是内容写，也不重置衰减钟）。走自己的写连接
        （``_connect()``），与 ``memory_search`` 的 ``mode=ro`` 查询连接分开；
        调用方（``memory_search``）把它当 best-effort —— 失败只记 warning。

        Args:
            record_ids: 要计量的记忆 id（空集合 ⇒ 不连库，返回 0）。

        Returns:
            实际更新的行数。
        """
        ids = [int(rid) for rid in record_ids if rid is not None]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE memories SET last_accessed = datetime('now', 'localtime') "
                f"WHERE id IN ({placeholders})",
                ids,
            )
            conn.commit()
            return int(cur.rowcount or 0)

    # ── 共享信号层 ─────────────────────

    async def write_signal(self, signal) -> str:
        """写入共享信号到 memories 表。返回 memory_id 字符串。"""
        from shepherd.memory.signal_store import ContextSignal

        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO memories
                   (scope, user_id, agent_profile, category,
                    predicate, object, confidence, source,
                    target_agent, signal_type, layer, perceived_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "agent",
                    None,
                    signal.source_profile,
                    "signal",
                    signal.type,
                    signal.to_memory_payload(),
                    1.0,
                    signal.source_profile,
                    signal.target_profile,
                    signal.type,
                    "shared",
                    "[]",
                ),
            )
            return str(cur.lastrowid)

    async def query_signals(
        self, since: str, profile: str, limit: int = 50,
    ) -> list:
        """查询未感知的共享信号。"""
        from shepherd.memory.signal_store import ContextSignal

        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM memories
                   WHERE layer = 'shared'
                     AND created_at > ?
                     AND (target_agent IS NULL OR target_agent = ?)
                     AND (perceived_by IS NULL
                          OR perceived_by = ''
                          OR perceived_by = '[]'
                          OR perceived_by NOT LIKE ?)
                   ORDER BY created_at DESC
                   LIMIT ?""",
                (since, profile, f'%"{profile}"%', limit),
            ).fetchall()

        return [ContextSignal.from_memory_row(dict(r)) for r in rows]

    async def mark_perceived(self, memory_id: str, profile: str) -> None:
        """将 profile 追加到 perceived_by JSON 数组（去重）。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT perceived_by FROM memories WHERE id = ?",
                (int(memory_id),),
            ).fetchone()

            if not row:
                return  # 记录不存在，静默跳过

            raw = row["perceived_by"] or "[]"
            try:
                perceived = _json.loads(raw)
                if not isinstance(perceived, list):
                    perceived = []
            except (_json.JSONDecodeError, TypeError):
                perceived = []

            if profile not in perceived:
                perceived.append(profile)
                conn.execute(
                    "UPDATE memories SET perceived_by = ?, "
                    "updated_at = datetime('now', 'localtime') WHERE id = ?",
                    (_json.dumps(perceived, ensure_ascii=False), int(memory_id)),
                )

    async def get_perceived_signals(
        self, profile: str, limit: int = 5,
    ) -> list:
        """查询已感知的共享信号（perceived_by 包含 profile）。

        与 query_signals 相反：查询已被感知的信号，用于 ContextBuilder
        注入已处理的共享上下文。

        Args:
            profile: Agent profile_id
            limit: 返回数量上限

        Returns:
            ContextSignal 列表（按时间倒序）
        """
        from shepherd.memory.signal_store import ContextSignal

        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM memories
                   WHERE layer = 'shared'
                     AND perceived_by LIKE ?
                   ORDER BY created_at DESC
                   LIMIT ?""",
                (f'%"{profile}"%', limit),
            ).fetchall()

        return [ContextSignal.from_memory_row(dict(r)) for r in rows]

    # ═══════════════════════════════════════════════
    # 三层记忆操作
    # ═══════════════════════════════════════════════

    @staticmethod
    def _tier_filter(
        tier: str, user_id: Optional[str], agent_profile: Optional[str],
    ) -> tuple[str, tuple]:
        """tier 检索 / 计数的**唯一**过滤条件（scope / tier / user_id / agent_profile / status）.

        检索与计数共用它：两处各抄一份 WHERE 就是下一次「显示 3 条、实有 10 条」
        漂移的种子。
        """
        if agent_profile:
            return (
                "WHERE tier = ? AND status = 'active' AND agent_profile = ?",
                (tier, agent_profile),
            )
        if user_id:
            return (
                "WHERE tier = ? AND status = 'active' AND (user_id = ? OR scope = 'agent')",
                (tier, user_id),
            )
        return ("WHERE tier = ? AND status = 'active'", (tier,))

    async def retrieve_by_tier(
        self, user_id: Optional[str], tier: str,
        agent_profile: Optional[str] = None,
        limit: int = 5,
    ) -> list[MemoryRecord]:
        """按 tier 取出 top-N 记忆（``MEMORY_ORDER_BY`` 排序；纯读，不写 last_accessed）。"""
        where, params = self._tier_filter(tier, user_id, agent_profile)
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT * FROM memories
                    {where}
                    ORDER BY {MEMORY_ORDER_BY}
                    LIMIT ?""",
                (*params, limit),
            ).fetchall()
        return self._rows_to_records(rows)

    async def count_by_tier(
        self, user_id: Optional[str], tier: str,
        agent_profile: Optional[str] = None,
    ) -> int:
        """按 tier 统计 active 总数（与 ``retrieve_by_tier`` 同一过滤条件）。"""
        where, params = self._tier_filter(tier, user_id, agent_profile)
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM memories {where}", params,
            ).fetchone()
        return int(row["n"]) if row else 0

    async def get_decay_candidates(
        self, days_since: int = 7, limit: int = 100,
    ) -> list[MemoryRecord]:
        """获取需要衰减检查的记忆候选。"""
        with self._connect() as conn:
            cutoff = f"datetime('now', 'localtime', '-{days_since} days')"
            rows = conn.execute(
                f"""SELECT * FROM memories
                   WHERE status = 'active'
                     AND tier IN ('short_term', 'decay')
                     AND (decay_started_at IS NULL
                          OR decay_started_at < {cutoff}
                          OR created_at < {cutoff})
                   ORDER BY confidence ASC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
        return self._rows_to_records(rows)

    async def promote_tier(
        self, record_id: int, new_tier: str, lock_confidence: bool = False,
    ) -> None:
        """晋升记忆层级。"""
        now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            if lock_confidence:
                conn.execute(
                    """UPDATE memories
                       SET tier = ?, decay_stopped_at = ?, updated_at = ?
                       WHERE id = ?""",
                    (new_tier, now, now, record_id),
                )
            else:
                conn.execute(
                    """UPDATE memories
                       SET tier = ?, decay_started_at = ?, updated_at = ?
                       WHERE id = ?""",
                    (new_tier, now, now, record_id),
                )
            conn.commit()

    async def apply_decay(
        self, record_id: int, multiplier: float,
    ) -> float:
        """对单条记忆应用衰减因子。返回新 confidence。"""
        now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """UPDATE memories
                   SET confidence = ROUND(confidence * ?, 4),
                       decay_started_at = ?, updated_at = ?
                   WHERE id = ?""",
                (multiplier, now, now, record_id),
            )
            row = conn.execute(
                "SELECT confidence FROM memories WHERE id = ?", (record_id,)
            ).fetchone()
            conn.commit()
            return row["confidence"] if row else 0.0

    async def archive_to_external(
        self, record_id: int, reason: str,
    ) -> Optional[Any]:
        """归档到 memory_archive，然后从 memories 删除。

        ``archived_at`` **显式写入**当前时间：老库的表由自愈补列而来，那一列没有
        DEFAULT（补列不伪造历史时间），不写就会落 NULL。

        ``reason`` 为 ``'expired'`` / ``'superseded'`` 时（0.9.0 M8 · #538-c lineage 级联）：
        归档提交后沿 ``memory_links`` 的 ``derived_from`` / ``supersedes`` 向下找 active 子行 ——
        仅 ``category='pattern'`` 且其全部 ``derived_from`` 父行都非 active 的子行被级联归档
        （reason ``parent_expired`` / ``parent_superseded``）；用户经验不级联；边留在
        ``memory_links``。返回 ``LineageCascadeResult``（其余 reason ⇒ ``None``；级联整体
        异常 ⇒ 带 ``errors`` 的 ``LineageCascadeResult``，**不再吞成 ``None``** —— 0.9.3
        快修，级联失败仍然不阻塞本条已提交的归档，调用方也能看到发生了什么）。
        """
        now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ?", (record_id,)
            ).fetchone()
            if not row:
                return None

            d = dict(row)
            conn.execute(
                """INSERT INTO memory_archive
                   (original_id, scope, user_id, agent_profile, category,
                    predicate, object, confidence, source, evidence_count,
                    tier, archived_reason, is_shared, created_at, archived_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    d["id"], d["scope"], d.get("user_id"), d["agent_profile"],
                    d["category"], d["predicate"], d["object"],
                    d["confidence"], d["source"], d.get("evidence_count", 1),
                    d.get("tier", "short_term"), reason,
                    d.get("is_shared", 0), d.get("created_at"), now,
                ),
            )
            conn.execute("DELETE FROM memories WHERE id = ?", (record_id,))
            conn.commit()

        if reason in _CASCADE_ARCHIVE_REASONS:
            return await self._cascade_lineage_children(record_id, reason)
        return None

    async def _cascade_lineage_children(
        self, record_id: int, parent_reason: str,
    ) -> Optional[Any]:
        """lineage 级联（归档提交之后跑）；异常**可观测**，不向上抛、也不吞成 ``None``。

        级联失败不得阻塞已提交的主归档（既有语义），但必须让调用方看得见 —— 返回带
        ``errors`` 的 ``LineageCascadeResult``（消息写明是哪个原因 / 哪类异常）。
        """
        from .memory import lineage

        try:
            return await lineage.cascade_from_parent(
                self.db_path, record_id, parent_reason=parent_reason, backend=self,
            )
        except Exception as exc:  # noqa: BLE001 — 级联失败不影响已提交的归档
            message = (
                f"cascade {parent_reason} failed: {type(exc).__name__}: {exc}"
            )[:300]
            logger.warning(
                "lineage cascade failed for id=%s (%s): %s: %s",
                record_id, parent_reason, type(exc).__name__, exc,
            )
            return lineage.LineageCascadeResult(errors=[message])

    async def confirm_memory(self, record_id: int) -> None:
        """人工确认记忆：晋升为长期记忆并锁定衰减。"""
        now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """UPDATE memories
                   SET tier = 'long_term',
                       confirmed_by_user = 1,
                       confirmed_at = ?,
                       decay_stopped_at = ?,
                       updated_at = ?
                   WHERE id = ?""",
                (now, now, now, record_id),
            )
            conn.commit()

    async def mark_challenged(self, record_id: int, flag: bool = True) -> None:
        """标记长期记忆的 challenged 字段（矛盾检测）。"""
        now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                "UPDATE memories SET challenged = ?, updated_at = ? WHERE id = ?",
                (1 if flag else 0, now, record_id),
            )
            conn.commit()

    async def find_by_predicate_object(
        self, predicate: str, object: str,
        exclude_agent: Optional[str] = None,
    ) -> list[MemoryRecord]:
        """精确查找 predicate+object 匹配的 active 记忆。"""
        with self._connect() as conn:
            if exclude_agent:
                rows = conn.execute(
                    """SELECT * FROM memories
                       WHERE predicate = ? AND object = ? AND status = 'active'
                         AND agent_profile != ?
                       ORDER BY confidence DESC""",
                    (predicate, object, exclude_agent),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM memories
                       WHERE predicate = ? AND object = ? AND status = 'active'
                       ORDER BY confidence DESC""",
                    (predicate, object),
                ).fetchall()
        return self._rows_to_records(rows)

    async def find_active_by_agent_predicate(
        self, predicate: str, agent_profile: str, limit: Optional[int] = 10,
    ) -> list[MemoryRecord]:
        """按 (agent_profile, **归一化** predicate) 查 active 记忆（自有长期记忆去重键）。

        只读查询：限定**同一个 Agent** 的 active 条目，供 ``remember`` 的幂等替换与
        ``forget`` 定位旧条。比对键走 :func:`norm`（大小写 / 空白变体同样命中，原文不改写）；
        SQL 层的精确 ``predicate = ?`` 抓不到变体，所以这里取该 profile 两个 scope 的
        active 行在内存里比较（与 ``list_active`` 同口径，数百行规模）。
        排序：confidence DESC, updated_at DESC；``limit=None`` ⇒ 不截断。
        """
        key = norm(predicate)
        rows: list[MemoryRecord] = []
        for scope in ("agent", "user"):
            rows.extend(await self.list_active(scope, agent_profile=agent_profile))
        hits = [r for r in rows if norm(r.predicate) == key]
        hits.sort(
            key=lambda r: (r.confidence, r.updated_at or "", r.id or 0),
            reverse=True,
        )
        if limit is not None:
            hits = hits[:limit]
        return hits

    # ═══════════════════════════════════════════════
    # 0.9.0 M2 · 关键词双通道 / 关系边 / 实体（迁移 077 的旁表写手）
    # ═══════════════════════════════════════════════

    async def record_keyword_candidates(
        self,
        memory_id: int,
        terms: Sequence[str],
        *,
        source: str = "imprint",
        auto_promote_after: Optional[int] = None,
        max_keywords: Optional[int] = None,
    ) -> dict[str, Any]:
        """刻印观察层写入：候选 upsert + ``seen_count`` 累加 + 达阈值转正。

        - 候选词先落 ``memory_keyword_candidates``（观察层，**不进 FTS**）：一次出现的词
          直接进 ``memories.keywords`` 会污染检索 ⇒ 重复
          ≥ ``memory.keywords.auto_promote_after``（默认 2）次才转正；
        - 转正 = 合并进 ``memories.keywords``（空格分隔，上限 ``memory.keywords.max``
          默认 12）+ 该候选行 ``promoted=1``；已在 ``memories.keywords`` 里的词直接标已转正；
        - 上限满时后续词**留在观察层**（``promoted=0``），不丢、也不溢出；
        - ``source='explicit'`` 的行不被刻印覆盖成 imprint（显式优先）；
        - **自动转正只作用于 ``source='imprint'`` 的候选行**：显式行（含显式删除后留下的
          ``promoted=0`` 行）照旧累加 ``seen_count``，但**不改** ``promoted``、
          **不改** ``memories.keywords`` ⇒ 「显式删除」是 sticky 的，只有智能体再次显式
          ``confirm_explicit_keywords(add=...)`` 才恢复。

        返回 ``{"keywords": [...], "promoted": [...], "candidates": [...]}``。
        """
        default_after, default_max = keyword_policy_defaults()
        threshold = max(
            1, int(auto_promote_after if auto_promote_after is not None else default_after)
        )
        cap = max(1, int(max_keywords if max_keywords is not None else default_max))
        batch = normalize_keywords(terms)
        empty: dict[str, Any] = {"keywords": [], "promoted": [], "candidates": []}
        if not batch:
            return empty
        if source not in ("imprint", "explicit"):
            source = "imprint"

        with self._connect() as conn:
            row = conn.execute(
                "SELECT keywords FROM memories WHERE id = ?", (memory_id,)
            ).fetchone()
            if row is None:
                return empty
            confirmed = parse_keywords(row["keywords"])
            confirmed_keys = {norm(t) for t in confirmed}
            promoted: list[str] = []
            candidates: list[dict[str, Any]] = []
            changed = False
            for term in batch:
                key = norm(term)
                conn.execute(
                    """INSERT INTO memory_keyword_candidates
                       (memory_id, term, term_norm, seen_count, source, promoted,
                        first_seen_at, last_seen_at)
                       VALUES (?, ?, ?, 1, ?, 0,
                               datetime('now', 'localtime'), datetime('now', 'localtime'))
                       ON CONFLICT(memory_id, term_norm) DO UPDATE SET
                         seen_count = memory_keyword_candidates.seen_count + 1,
                         term = excluded.term,
                         source = CASE WHEN memory_keyword_candidates.source = 'explicit'
                                       THEN 'explicit' ELSE excluded.source END,
                         last_seen_at = datetime('now', 'localtime')""",
                    (memory_id, term, key, source),
                )
                cand = conn.execute(
                    "SELECT seen_count, promoted, source FROM memory_keyword_candidates "
                    "WHERE memory_id = ? AND term_norm = ?",
                    (memory_id, key),
                ).fetchone()
                seen_count = int(cand["seen_count"])
                is_promoted = bool(cand["promoted"])
                # 显式行（显式 add / 显式 remove 留下的行）只由 confirm_explicit_keywords
                # 改写 promoted 与 memories.keywords ⇒ 刻印的自动转正对它们一律不生效，
                # 「显式删除」才是 sticky 的；seen_count 照旧累加（观察计量只增不减）。
                if not is_promoted and cand["source"] != "explicit":
                    if key in confirmed_keys:
                        is_promoted = True
                    elif seen_count >= threshold and len(confirmed) < cap:
                        confirmed.append(term)
                        confirmed_keys.add(key)
                        promoted.append(term)
                        is_promoted = True
                        changed = True
                    if is_promoted:
                        conn.execute(
                            "UPDATE memory_keyword_candidates SET promoted = 1 "
                            "WHERE memory_id = ? AND term_norm = ?",
                            (memory_id, key),
                        )
                candidates.append({
                    "term": term,
                    "term_norm": key,
                    "seen_count": seen_count,
                    "source": cand["source"],
                    "promoted": is_promoted,
                })
            if changed:
                conn.execute(
                    "UPDATE memories SET keywords = ?, "
                    "updated_at = datetime('now', 'localtime') WHERE id = ?",
                    (" ".join(confirmed), memory_id),
                )
            conn.commit()
            return {"keywords": confirmed, "promoted": promoted, "candidates": candidates}

    async def confirm_explicit_keywords(
        self,
        memory_id: int,
        *,
        add: Sequence[str] = (),
        remove: Sequence[str] = (),
        max_keywords: Optional[int] = None,
    ) -> dict[str, Any]:
        """显式确认 / 删除关键词 —— 立即生效（不等观察阈值）。

        - ``add``：写入 ``memories.keywords``（按 ``norm`` 去重）并 upsert 候选行为
          ``source='explicit'`` + ``promoted=1``；已到上限 ⇒ 进 ``rejected``，不静默丢；
        - ``remove``：从 ``memories.keywords`` 删除，候选行 ``promoted=0``（行保留，
          ``seen_count`` 不归零 —— 「只增不减」）；**删除是 sticky 的**：候选行留在
          ``source='explicit'``，此后刻印再次看到该词只累加 ``seen_count``，不会自动转正；
        - 改 ``memories.keywords`` 会触发 ``memories_au``（FTS 随之更新）⇒ 显式词立刻可检索；
        - 顺序：先 remove 后 add（同一个词两边都给 ⇒ 以 add 为准）。

        返回 ``{"keywords": [...], "added": [...], "removed": [...], "rejected": [...]}``。
        """
        _, default_max = keyword_policy_defaults()
        cap = max(1, int(max_keywords if max_keywords is not None else default_max))
        to_add = normalize_keywords(add)
        to_remove = normalize_keywords(remove)
        empty: dict[str, Any] = {
            "keywords": [], "added": [], "removed": [], "rejected": [],
        }

        with self._connect() as conn:
            row = conn.execute(
                "SELECT keywords FROM memories WHERE id = ?", (memory_id,)
            ).fetchone()
            if row is None:
                return empty
            current = parse_keywords(row["keywords"])
            index = {norm(t): i for i, t in enumerate(current)}
            removed: list[str] = []
            added: list[str] = []
            rejected: list[str] = []
            changed = False

            for term in to_remove:
                key = norm(term)
                if key in index:
                    removed.append(current[index[key]])
                    current = [t for t in current if norm(t) != key]
                    index = {norm(t): i for i, t in enumerate(current)}
                    changed = True
                conn.execute(
                    """INSERT INTO memory_keyword_candidates
                       (memory_id, term, term_norm, seen_count, source, promoted,
                        first_seen_at, last_seen_at)
                       VALUES (?, ?, ?, 0, 'explicit', 0,
                               datetime('now', 'localtime'), datetime('now', 'localtime'))
                       ON CONFLICT(memory_id, term_norm) DO UPDATE SET
                         promoted = 0,
                         last_seen_at = datetime('now', 'localtime')""",
                    (memory_id, term, key),
                )

            for term in to_add:
                key = norm(term)
                already = key in index
                if not already and len(current) >= cap:
                    rejected.append(term)
                    continue
                if not already:
                    current.append(term)
                    index[key] = len(current) - 1
                    changed = True
                added.append(term)
                conn.execute(
                    """INSERT INTO memory_keyword_candidates
                       (memory_id, term, term_norm, seen_count, source, promoted,
                        first_seen_at, last_seen_at)
                       VALUES (?, ?, ?, 1, 'explicit', 1,
                               datetime('now', 'localtime'), datetime('now', 'localtime'))
                       ON CONFLICT(memory_id, term_norm) DO UPDATE SET
                         seen_count = memory_keyword_candidates.seen_count + 1,
                         term = excluded.term,
                         source = 'explicit',
                         promoted = 1,
                         last_seen_at = datetime('now', 'localtime')""",
                    (memory_id, term, key),
                )

            if changed:
                conn.execute(
                    "UPDATE memories SET keywords = ?, "
                    "updated_at = datetime('now', 'localtime') WHERE id = ?",
                    (" ".join(current), memory_id),
                )
            conn.commit()
            return {
                "keywords": current,
                "added": added,
                "removed": removed,
                "rejected": rejected,
            }

    async def list_keyword_candidates(
        self, memory_id: int, *, promoted: Optional[bool] = None,
    ) -> list[dict[str, Any]]:
        """读该记忆的关键词候选行（``promoted=None`` ⇒ 全部）。"""
        sql = (
            "SELECT memory_id, term, term_norm, seen_count, source, promoted, "
            "first_seen_at, last_seen_at FROM memory_keyword_candidates "
            "WHERE memory_id = ?"
        )
        params: list[Any] = [memory_id]
        if promoted is not None:
            sql += " AND promoted = ?"
            params.append(1 if promoted else 0)
        sql += " ORDER BY seen_count DESC, term_norm ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [
            {
                "memory_id": int(r["memory_id"]),
                "term": r["term"],
                "term_norm": r["term_norm"],
                "seen_count": int(r["seen_count"]),
                "source": r["source"],
                "promoted": bool(r["promoted"]),
                "first_seen_at": r["first_seen_at"],
                "last_seen_at": r["last_seen_at"],
            }
            for r in rows
        ]

    #: ``memory_links.relation`` 合法取值（与迁移 077 的 CHECK 约束一致）
    MEMORY_LINK_RELATIONS: tuple[str, ...] = (
        "derived_from", "supersedes", "contradicts", "relates_to",
    )

    #: 单次 feedback 对 ``trust_score`` 的步长 · Trust step per feedback.
    FEEDBACK_TRUST_STEP = 0.1

    async def record_feedback(
        self,
        memory_id: int,
        *,
        actor_profile: str,
        helpful: bool,
        reason: str = "",
        actor_kind: str = "agent",
    ) -> Optional[dict[str, Any]]:
        """``fact_store(action='feedback')`` 的写入端（同一事务：追加行 + 改 trust）.

        - 归属锁：只接受 ``agent_profile = actor_profile``、``status='active'``、
          ``category <> 'signal'`` 的行 ⇒ 别人的 / 共享的 / 归档的 / 信号行一律
          ``None``（调用方明确报错，不静默改别人的信任分）；
        - ``trust_score`` 步长 ±:data:`FEEDBACK_TRUST_STEP`，clamp ``[0, 1]``
          （四舍五入到 6 位小数，避免 0.1 的浮点漂移）；
        - 只写 ``memory_feedback`` 一行与 ``memories.trust_score`` 一列 ——
          ``confidence`` / ``evidence_count`` / ``status`` / ``updated_at`` 都不动。
        """
        delta = self.FEEDBACK_TRUST_STEP if helpful else -self.FEEDBACK_TRUST_STEP
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, trust_score FROM memories WHERE id = ? AND agent_profile = ?"
                " AND status = 'active' AND category <> 'signal'",
                (memory_id, actor_profile),
            ).fetchone()
            if row is None:
                return None
            raw = row["trust_score"]
            before = 0.5 if raw is None else float(raw)
            after = round(min(1.0, max(0.0, before + delta)), 6)
            cur = conn.execute(
                "INSERT INTO memory_feedback"
                " (memory_id, actor_profile, actor_kind, helpful, reason, created_at)"
                " VALUES (?, ?, ?, ?, ?, datetime('now', 'localtime'))",
                (memory_id, actor_profile, actor_kind, 1 if helpful else 0, reason),
            )
            conn.execute(
                "UPDATE memories SET trust_score = ? WHERE id = ?",
                (after, memory_id),
            )
            conn.commit()
            return {
                "fact_id": int(memory_id),
                "helpful": bool(helpful),
                "trust_before": before,
                "trust_after": after,
                "feedback_id": int(cur.lastrowid or 0),
            }

    @staticmethod
    def _memory_link_path_exists(
        conn: sqlite3.Connection, start: int, target: int,
    ) -> bool:
        """``memory_links`` 里是否存在 start → … → target 的路径（child→parent 方向）。

        用于加边前**防环**：再加 ``target → start`` 就成环了（§四 防环）。
        """
        if start == target:
            return True
        seen: set[int] = {start}
        stack = [start]
        while stack:
            node = stack.pop()
            rows = conn.execute(
                "SELECT parent_id FROM memory_links WHERE child_id = ?", (node,),
            ).fetchall()
            for r in rows:
                nxt = int(r["parent_id"])
                if nxt == target:
                    return True
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return False

    @staticmethod
    def _link_endpoint_profiles(
        conn: sqlite3.Connection, ids: Sequence[int],
    ) -> dict[int, str]:
        """端点的 ``agent_profile`` —— 先查 ``memories``，再查 ``memory_archive.original_id``。

        查不到的端点不入表（调用方据此判「无法确认归属」）。
        """
        out: dict[int, str] = {}
        for mid in ids:
            row = conn.execute(
                "SELECT agent_profile FROM memories WHERE id = ?", (int(mid),),
            ).fetchone()
            if row is None:
                try:
                    row = conn.execute(
                        "SELECT agent_profile FROM memory_archive"
                        " WHERE original_id = ? ORDER BY id DESC LIMIT 1",
                        (int(mid),),
                    ).fetchone()
                except sqlite3.Error:
                    row = None
            if row is not None:
                out[int(mid)] = str(row["agent_profile"] or "")
        return out

    async def list_memory_links(
        self, memory_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """读 ``memory_links`` 边（child → parent）；``memory_id`` 给出时只取相邻边。"""
        with self._connect() as conn:
            if memory_id is None:
                rows = conn.execute(
                    "SELECT child_id, parent_id, relation, created_at"
                    "  FROM memory_links ORDER BY child_id, parent_id, relation",
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT child_id, parent_id, relation, created_at"
                    "  FROM memory_links WHERE child_id = ? OR parent_id = ?"
                    " ORDER BY child_id, parent_id, relation",
                    (int(memory_id), int(memory_id)),
                ).fetchall()
        return [
            {
                "child_id": int(r["child_id"]),
                "parent_id": int(r["parent_id"]),
                "relation": str(r["relation"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    async def add_memory_link(
        self, child_id: int, parent_id: int, relation: str,
    ) -> bool:
        """写一条 ``memory_links`` 边（child → parent）。

        拒绝：``relation`` 非法 / 自环（``child == parent``）/ 成环（parent 已能走到
        child）/ **跨 profile**（两端都存在且 ``agent_profile`` 不同 —— 0.9.0 M8；
        任一端查不到归属时不判定，保持历史调用兼容）。幂等：已存在的边返回 ``True``
        不重复插入。
        """
        if relation not in self.MEMORY_LINK_RELATIONS:
            return False
        if child_id == parent_id:
            return False
        with self._connect() as conn:
            profiles = self._link_endpoint_profiles(conn, (child_id, parent_id))
            if (
                child_id in profiles and parent_id in profiles
                and profiles[child_id] != profiles[parent_id]
            ):
                logger.warning(
                    "memory_links: cross-profile edge refused"
                    " (child=%s profile=%r, parent=%s profile=%r, relation=%s)",
                    child_id, profiles[child_id], parent_id,
                    profiles[parent_id], relation,
                )
                return False
            if self._memory_link_path_exists(conn, parent_id, child_id):
                return False
            conn.execute(
                "INSERT OR IGNORE INTO memory_links (child_id, parent_id, relation) "
                "VALUES (?, ?, ?)",
                (child_id, parent_id, relation),
            )
            conn.commit()
            return True

    async def link_memory_entities(
        self,
        memory_id: int,
        entities: Sequence[str],
        agent_profile: str,
        relation: str = "about",
    ) -> list[str]:
        """解析 / 创建**本 profile** 的实体并写 ``memory_entity_links``。

        - 命名空间按 ``agent_profile`` 隔离（唯一键 ``(agent_profile, norm_name)``），
          不跨 profile 合并实体；
        - 先按 ``norm_name`` 找 canonical，再按 ``norm_alias`` 找别名归属；都没有才新建；
        - 幂等：同一 (memory_id, entity_id) 只一条 link。

        返回本次命中的实体规范名列表（按入参顺序、去重）。
        """
        names = normalize_entities(entities)
        linked: list[str] = []
        seen_ids: set[int] = set()
        if not names:
            return linked
        with self._connect() as conn:
            for name in names:
                key = norm(name)
                row = conn.execute(
                    "SELECT entity_id, canonical_name FROM memory_entities "
                    "WHERE agent_profile = ? AND norm_name = ?",
                    (agent_profile, key),
                ).fetchone()
                if row is None:
                    row = conn.execute(
                        "SELECT e.entity_id, e.canonical_name "
                        "FROM memory_entity_aliases a "
                        "JOIN memory_entities e ON e.entity_id = a.entity_id "
                        "WHERE a.agent_profile = ? AND a.norm_alias = ?",
                        (agent_profile, key),
                    ).fetchone()
                if row is None:
                    cur = conn.execute(
                        "INSERT INTO memory_entities "
                        "(agent_profile, canonical_name, norm_name, kind) "
                        "VALUES (?, ?, ?, 'thing')",
                        (agent_profile, name, key),
                    )
                    entity_id, canonical = int(cur.lastrowid or 0), name
                else:
                    entity_id = int(row["entity_id"])
                    canonical = row["canonical_name"]
                conn.execute(
                    "INSERT OR IGNORE INTO memory_entity_links "
                    "(memory_id, entity_id, relation) VALUES (?, ?, ?)",
                    (memory_id, entity_id, relation),
                )
                if entity_id not in seen_ids:
                    seen_ids.add(entity_id)
                    linked.append(canonical)
            conn.commit()
        return linked
