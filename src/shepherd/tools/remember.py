"""remember — Agent 自有长期记忆写入 · Agent self-authored long-term memory.

主 Agent 用 ``remember`` 把「自己已经下过结论的经验」直接写进**自有长期记忆**
（``scope='agent'`` · ``tier='long_term'`` · 锁衰减）。

与既有两条写入通道的分工（docs/design/memory-write-channel.md §1）：

- **闸门**（``memory/gate.py``）负责「从对话里提取」，写出的默认是短期记忆；
- **``memory`` 工具**只挂独立审查智能体（注册表里没有它）；
- **``write_signal``** 是**广播**（进共享层，供其他 Agent 感知）。

``remember`` 补的是第三条：**Agent 主动声明自己的经验**，只写给自己看。

归属锁定（§3.2）：``agent_profile`` **不在** ``input_schema`` 里，由装配时注入、
handler 闭包持有 —— 模型不能指定「替谁写」。

两个动作（§3.1）：``add``（写入 / 同 predicate 替换旧条）与 ``forget``（归档本 profile
同 predicate 的 active 条 —— 只归档、不物理删除；幂等）。
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from typing import Any, Callable, Optional

from ._memory_backend import (
    _BACKENDS_BY_PATH,  # noqa: F401 - 测试隔离口径（清进程内后端缓存）
    default_backend_getter as _shared_backend_getter,
)
from .tool_policy import CLASS_EXECUTE, RISK_SAFE_WRITE, declare

from ..config_loader import load_config_value
from ..memory_backend import (
    MemoryBackend,
    MemoryRecord,
    keyword_policy_defaults,
    normalize_expires_at,
    validate_entities,
    validate_keywords,
)

#: content 长度上限（超长截断，且把「已截断」写进返回值 —— 不静默）
CONTENT_LIMIT = 500

logger = logging.getLogger(__name__)

#: 本工具的动作面（``input_schema`` 的 enum 与 policy 的 actions 必须同增同减）
_ADD = "add"
_FORGET = "forget"
_ACTIONS = (_ADD, _FORGET)


def _now() -> str:
    """写入时刻字符串（与 ``promote_tier`` / ``confirm_memory`` 同格式）。"""
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _keyword_limit(agent_profile: str) -> int:
    """显式 ``keywords`` 的条数上限 —— 唯一真源 ``memory.keywords.max``（默认 12）。"""
    try:
        value = int(load_config_value("memory.keywords.max", agent=agent_profile))
    except (ValueError, TypeError):
        value = keyword_policy_defaults()[1]
    return max(1, value)


async def _forget_active(
    backend: MemoryBackend, predicate: str, agent_profile: str,
) -> str:
    """归档本 profile 同（归一化）predicate 的全部 active 条 · Archive own active rows.

    - 覆盖 ``scope='agent'`` 与 ``scope='user'`` 中归属该 profile 的行（§3.1）
    - 比对走与去重同一份 ``norm``（见 ``memory_backend.norm``）：大小写 / 空白变体同样命中
    - **只归档、不物理删除**：行仍在库里（``status='archived'``），可检索 / 可回滚
    - **幂等**：没有可归档的行 ⇒ 归档 0 条、``ids=[]``，不报错
    """
    hits = await backend.find_active_by_agent_predicate(
        predicate, agent_profile, limit=None,
    )
    archived_ids: list[int] = []
    for record in hits:
        if record.id is not None:
            await backend.archive(record.id)
            archived_ids.append(record.id)
    if not archived_ids:
        return (
            f"[remember] ✅ 已归档 0 条 (ids=[]) · predicate={predicate}"
            "（本 profile 没有同 predicate 的 active 记忆）"
        )
    return (
        f"[remember] ✅ 已归档 {len(archived_ids)} 条 (ids={archived_ids})"
        f" · predicate={predicate}"
    )


async def _cascade_superseded(backend: MemoryBackend, archived_ids: list[int]) -> int:
    """同 predicate 替换后的 lineage 级联（0.9.0 M8 · #538-c）。

    旧条已 ``status='archived'`` + 新条写上 ``supersedes`` 边 ⇒ 沿边向下找 active 子行：
    仅 ``category='pattern'`` 且全部 ``derived_from`` 父行非 active 的子行被级联归档
    （reason=``parent_superseded``）。失败只 warning，返回被级联归档的条数。
    """
    db_path = getattr(backend, "db_path", None)
    if not db_path:
        return 0
    try:
        from ..memory.lineage import cascade_from_parents

        result = await cascade_from_parents(
            str(db_path), archived_ids, parent_reason="superseded", backend=backend,
        )
    except Exception as exc:  # noqa: BLE001 — 级联失败不影响 remember 的写入结果
        logger.warning(
            "remember: lineage cascade failed: %s: %s", type(exc).__name__, exc,
        )
        return 0
    for err in result.errors:
        logger.warning("remember: lineage cascade error: %s", err)
    return result.archived


def _build_handler(
    backend_getter: Callable[[], Optional[MemoryBackend]],
    agent_profile: str,
):
    """Return an async handler bound to *backend_getter* and *agent_profile*.

    * ``backend_getter`` 是**回调范式**（对照 ``tools/memory.py``）：工具不持有
      全局状态，测试可注入替身；未接线（返回 ``None``）时**吭声**，不静默。
    * *agent_profile* 在装配时注入，闭包持有 —— 归属不可被模型指定。
    """

    async def _handler(
        action: str,
        predicate: str,
        content: str = "",
        confidence: float = 0.9,
        entities: Optional[list[str]] = None,
        keywords: Optional[list[str]] = None,
        expires_at: Optional[str] = None,
    ) -> str:
        """写一条自有长期记忆，或按 predicate 遗忘（归档）。

        Args:
            action: ``add``（写入 / 替换旧条）| ``forget``（归档本 profile 同 predicate 的 active 条）
            predicate: 蛇形短标签 —— 去重键 + 注入块标题（比对走 ``norm``）
            content: 记忆内容（``add`` 必填；``forget`` 不需要）· ≤ 500 字符，超长截断
            confidence: 0.9（默认）；越界直接拒绝，不夹取（仅 ``add`` 使用）
            entities: 可选 —— 这条事实「关于谁 / 什么」（身份）。解析 / 创建本 profile 的
                实体并写 ``memory_entity_links``；1–12 个、单个 ≤ 100 字符。
            keywords: 可选 —— 显式确认的检索词（用户可能的其他说法 / 同义词 / 场景词）。
                **立即生效**（直接写 ``memories.keywords``，候选行标 explicit + promoted）；
                1–12 个（上限 ``memory.keywords.max``）、单个 ≤ 64 字符、不含空白。
            expires_at: 可选 —— ISO-8601 时间且**晚于当前时刻**（非法直接拒绝）；
                不传 = 不过期。落库归一化为本地 ``%Y-%m-%d %H:%M:%S``。
        """
        backend = backend_getter()
        if backend is None:
            return "[remember] ❌ 后端不可用 · backend not initialized"

        action = (action or "").strip().lower()
        predicate = (predicate or "").strip()

        if action not in _ACTIONS:
            return (
                f"[remember] ❌ 无效 action: '{action}' · 本版本仅支持 "
                f"{' / '.join(_ACTIONS)}"
            )

        if not predicate:
            return "[remember] ❌ predicate 不能为空 · predicate is required"

        # ── forget：按归一化 predicate 归档本 profile 的 active 条（不物理删除）──
        if action == _FORGET:
            return await _forget_active(backend, predicate, agent_profile)

        content = content or ""
        if not content.strip():
            return "[remember] ❌ content 不能为空 · content is required"

        # ── confidence：越界**直接拒绝**，不静默夹取 ──────────────────
        try:
            confidence = float(confidence)
        except (TypeError, ValueError):
            return (
                f"[remember] ❌ confidence 必须是数字，得到 {confidence!r} · "
                "rejected"
            )
        if confidence < 0.0 or confidence > 1.0:
            return (
                f"[remember] ❌ confidence 越界（{confidence}）—— 必须在 [0, 1] 之间，"
                "已拒绝，未写入 · out of range, rejected"
            )

        # ── keywords / entities / expires_at（0.9.0 M2）：非法**直接拒绝**，未写入 ──
        kw_terms: list[str] = []
        if keywords is not None:
            try:
                kw_terms = validate_keywords(
                    keywords, max_keywords=_keyword_limit(agent_profile),
                )
            except ValueError as exc:
                return f"[remember] ❌ keywords 非法: {exc} · rejected, not written"

        entity_terms: list[str] = []
        if entities is not None:
            try:
                entity_terms = validate_entities(entities)
            except ValueError as exc:
                return f"[remember] ❌ entities 非法: {exc} · rejected, not written"

        expires_stored: Optional[str] = None
        if expires_at is not None:
            try:
                expires_stored = normalize_expires_at(expires_at)
            except ValueError as exc:
                return f"[remember] ❌ expires_at 非法: {exc} · rejected, not written"

        # ── content：超长截断，且把「已截断」写进返回值（不静默）──────
        truncated = len(content) > CONTENT_LIMIT
        stored_content = content[:CONTENT_LIMIT]

        # ── 幂等：按归一化 predicate 查本 profile 的 active 旧条 ────────
        #    比对键与去重 / 冲突同一份 norm（大小写 / 空白变体同样命中），原文不改写。
        existing = await backend.find_active_by_agent_predicate(
            predicate, agent_profile,
        )
        replaced_id: Optional[int] = None
        archived_ids: list[int] = []
        if existing:
            for old in existing:
                if old.id is not None:
                    await backend.archive(old.id)
                    archived_ids.append(old.id)
            replaced_id = existing[0].id

        # ── 落库契约（逐项固定 · 见设计文档 §3.3）─────────────────────
        record = MemoryRecord(
            scope="agent",
            user_id=None,
            agent_profile=agent_profile,
            source="agent",
            category="lesson",
            tier="long_term",
            decay_stopped_at=_now(),
            is_shared=False,
            predicate=predicate,
            object=stored_content,
            confidence=confidence,
            keywords=" ".join(kw_terms),
            expires_at=expires_stored,
        )
        rid = await backend.store(record)

        # 显式关键词立即确认：候选行标 explicit + promoted=1（不等观察阈值）
        if kw_terms:
            await backend.confirm_explicit_keywords(
                rid, add=kw_terms, max_keywords=_keyword_limit(agent_profile),
            )
        # 实体：解析 / 创建（本 profile 命名空间）+ memory_entity_links
        if entity_terms:
            await backend.link_memory_entities(rid, entity_terms, agent_profile)
        # 替换旧条：写 supersedes 边（child = 新条 → parent = 被替换的旧条）
        for old_id in archived_ids:
            await backend.add_memory_link(rid, old_id, "supersedes")
        # 父行因 superseded 归档 ⇒ lineage 级联（0.9.0 M8 · #538-c）：只归档「全部
        # derived_from 父行都非 active 的 pattern 子行」（reason=parent_superseded），
        # 用户经验不级联；失败只 warning，不影响本条写入结果。
        cascade_archived = (
            await _cascade_superseded(backend, archived_ids) if archived_ids else 0
        )

        extras: list[str] = []
        if kw_terms:
            extras.append(f"keywords={kw_terms}")
        if entity_terms:
            extras.append(f"entities={entity_terms}")
        if expires_stored:
            extras.append(f"expires_at={expires_stored}")
        if cascade_archived:
            extras.append(f"cascade_archived={cascade_archived}")
        suffix = (" · " + " · ".join(extras)) if extras else ""

        note = (
            f"（content 超长，已截断至 {CONTENT_LIMIT} 字符）" if truncated else ""
        )
        if replaced_id is not None:
            return (
                f"[remember] ✅ 已替换 (id={rid}, 旧条 id={replaced_id} 已归档) "
                f"· predicate={predicate}{suffix}{note}"
            )
        return f"[remember] ✅ 已新增 (id={rid}) · predicate={predicate}{suffix}{note}"

    return _handler


REMEMBER_TOOL_DEF_TEMPLATE: dict[str, Any] = {
    "name": "remember",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 双动作（add / forget）· 写 / 归档自己的长期记忆 ⇒ 安全写 · 汇总回合不给。
    # forget 只归档（status='archived'）不物理删除，可回滚 ⇒ 与 add 同档，不新增权限档；
    # 两个动作都走 ``capabilities.remember`` 这一个授予开关。
    # 防漂移守卫（tool_policy.validate）要求声明与 input_schema 的 enum 同增同减 ——
    # 声明 add + forget 与 enum 逐字一致（tests/test_remember_forget.py 钉住）。
    # 🔴 条件工具（``conditional=True``）：本工具**不是**所有 Profile 的基座能力，
    #    而是按 Profile 授予的通道（``capabilities.remember``）—— 授予开关是**灰度**：
    #    先给一个实例开，跑稳再全量。⇒「声明先于注册出现在进程里」是设计，不是漂移，
    #    防漂移守卫（``tool_policy.validate`` 判据 ④）对条件工具不作违规判定。
    #    为什么必须有这个标记：装配注册表（``_build_registry``）在同一条消息里会被
    #    走**多次**（每次 run 一遍），第一次 run 里启用时 import 了本模块 ⇒ 声明进了
    #    进程级表；第二次 run 的基座装配没有它 ⇒ 不加标记就是每轮一条漂移告警。
    #    同理，审查侧自己的一套注册表（``gateway/review_agent.py``）也不会因此报漂移。
    #    声明与注册仍**同批落地**（``core/loop.py::_register_opt_in_tools`` 先判授予、
    #    再 import）—— 标记不是「声明了却不装」的遮羞布，见 tests/test_remember_wiring.py。
    "policy": declare(
        tool="remember",
        actions={
            "add": {
                "risk": RISK_SAFE_WRITE,
                "summary_turn": False,
                "class": CLASS_EXECUTE,
                "hint": "write-memory",
            },
            "forget": {
                "risk": RISK_SAFE_WRITE,
                "summary_turn": False,
                "class": CLASS_EXECUTE,
                "hint": "write-memory",
            },
        },
        conditional=True,
    ),
    "description": (
        "写一条属于你自己的长期记忆（锁衰减，只你可见），或按 predicate 遗忘。\n\n"
        "WHEN TO USE:\n"
        "- 你凭自己的判断得出了可复用的结论 / 教训（action=add）\n"
        "- 你想在往后的回合里把这条经验当作前提（action=add）\n"
        "- 某条经验已经不再成立、要忘掉它（action=forget）\n\n"
        "NOT FOR：\n"
        "- 用户偏好 / 环境事实 —— 那是会话闸门的活\n"
        "- 要通知其他 Agent —— 用 write_signal（那会进共享层）\n\n"
        "ACTIONS：\n"
        "- add：写一条（content 必填；≤ 500 字符，超长会截断并在返回值里说明）。"
        "可选 entities（关于谁/什么）· keywords（检索词，立即生效）· expires_at（ISO-8601，"
        "必须晚于现在）\n"
        "- forget：按 predicate 归档你自己的 active 记忆（本 profile 的 agent / user "
        "两 scope 都算；只归档不物理删除；幂等，重复调用返回 0 条）\n\n"
        "PREDICATE：蛇形短标签，比如 deploy_target。它同时是**去重键**与注入块里的"
        "**标题** —— 同一 predicate 再写一次 = 替换旧条（旧条归档、新条 active，"
        "并记一条 supersedes 关系边）；"
        "比对按归一化键（去空白、不区分大小写），原文照原样存。"
        "键一变，去重就失效，请用稳定的短标签而不是整句话。\n"
        "CONFIDENCE：0~1，缺省 0.9；越界直接拒绝（仅 add 用）。\n"
        "KEYWORDS：显式确认的检索词（用户可能的其他说法 / 同义词 / 场景词），1~12 个、"
        "单个 ≤ 64 字符、不含空白；写入即生效（不等观察阈值）。非法直接拒绝。\n"
        "ENTITIES：这条事实关于谁 / 什么（人、项目、系统名），1~12 个；按本 profile 建实体。\n"
        "EXPIRES_AT：ISO-8601 时间且晚于当前时刻；不传 = 不过期；非法直接拒绝。\n\n"
        "注意：这条记忆只属于你自己，不会写进共享层；forget 不能跨 profile。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["add", "forget"],
                "description": (
                    "操作类型 · Action type：add（写入 / 同 predicate 替换旧条）| "
                    "forget（归档本 profile 同 predicate 的 active 条）"
                ),
            },
            "predicate": {
                "type": "string",
                "description": (
                    "蛇形短标签 —— 去重键 + 注入块标题（如 deploy_target）· "
                    "snake_case dedup key / injection heading"
                ),
            },
            "content": {
                "type": "string",
                "description": (
                    "记忆内容（add 必填，forget 不需要；≤ 500 字符，超长截断）· "
                    "Memory content (required for add)"
                ),
            },
            "confidence": {
                "type": "number",
                "default": 0.9,
                "description": "置信度 0~1（缺省 0.9，越界拒绝；仅 add 用）· Confidence",
            },
            "entities": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "可选（add）：这条事实关于谁 / 什么（身份：人、项目、系统名）· "
                    "1~12 个、单个 ≤ 100 字符；解析 / 创建本 profile 的实体并关联"
                ),
            },
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "可选（add）：显式确认的检索词（其他说法 / 同义词 / 场景词），"
                    "1~12 个、单个 ≤ 64 字符、不含空白；写入即生效（不等观察阈值）"
                ),
            },
            "expires_at": {
                "type": "string",
                "description": (
                    "可选（add）：ISO-8601 过期时间，必须晚于当前时刻；不传 = 不过期；"
                    "非法直接拒绝"
                ),
            },
        },
        "required": ["action", "predicate"],
    },
}


def create_remember_tool(
    backend_getter: Callable[[], Optional[MemoryBackend]],
    agent_profile: str,
) -> dict[str, Any]:
    """Create a remember tool definition bound to *backend_getter* / *agent_profile*.

    Args:
        backend_getter: 返回当前 ``MemoryBackend``（或 ``None`` = 未接线）的可调用。
        agent_profile: 归属 Agent（装配时注入，**不进** input_schema）。
    """
    tool = dict(REMEMBER_TOOL_DEF_TEMPLATE)
    tool["handler"] = _build_handler(backend_getter, agent_profile)
    return tool


def default_backend_getter() -> Callable[[], MemoryBackend | None]:
    """装配处用的后端 getter（回调范式，见设计文档 §四）· Default backend getter.

    实现已抽到共享 helper ``tools/_memory_backend.py``（``memory_search`` 与
    ``remember`` 共用同一份 getter / 同一个按路径复用的后端缓存 —— 禁止各抄一份）。
    这里保留本名是为了旧调用点与 ``_BACKENDS_BY_PATH`` 的测试隔离口径不变。
    """
    return _shared_backend_getter("remember")
