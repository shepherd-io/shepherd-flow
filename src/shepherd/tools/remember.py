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

本片（S1）只暴露 ``action='add'``；``forget`` 与容量闸由后续片加入。
"""

from __future__ import annotations

import sys
from datetime import datetime
from typing import Any, Callable, Optional

from .tool_policy import CLASS_EXECUTE, RISK_SAFE_WRITE, declare

from ..memory_backend import MemoryBackend, MemoryRecord

#: content 长度上限（超长截断，且把「已截断」写进返回值 —— 不静默）
CONTENT_LIMIT = 500

#: 本片唯一开放的动作（forget 由后续片加入）
_ADD = "add"


def _now() -> str:
    """写入时刻字符串（与 ``promote_tier`` / ``confirm_memory`` 同格式）。"""
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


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
        content: str,
        confidence: float = 0.9,
    ) -> str:
        """写一条自有长期记忆。

        Args:
            action: 本版本仅支持 ``add``
            predicate: 蛇形短标签 —— 去重键 + 注入块标题
            content: 记忆内容（≤ 500 字符，超长截断）
            confidence: 0.9（默认）；越界直接拒绝，不夹取
        """
        backend = backend_getter()
        if backend is None:
            return "[remember] ❌ 后端不可用 · backend not initialized"

        action = (action or "").strip().lower()
        predicate = (predicate or "").strip()
        content = content or ""

        if action != _ADD:
            return (
                f"[remember] ❌ 无效 action: '{action}' · 本版本仅支持 add"
                "（forget 尚未开放）"
            )

        if not predicate:
            return "[remember] ❌ predicate 不能为空 · predicate is required"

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

        # ── content：超长截断，且把「已截断」写进返回值（不静默）──────
        truncated = len(content) > CONTENT_LIMIT
        stored_content = content[:CONTENT_LIMIT]

        # ── 幂等：先按 (agent_profile, predicate) 查 active 旧条 ──────
        existing = await backend.find_active_by_agent_predicate(
            predicate, agent_profile,
        )
        replaced_id: Optional[int] = None
        if existing:
            for old in existing:
                if old.id is not None:
                    await backend.archive(old.id)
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
        )
        rid = await backend.store(record)

        note = (
            f"（content 超长，已截断至 {CONTENT_LIMIT} 字符）" if truncated else ""
        )
        if replaced_id is not None:
            return (
                f"[remember] ✅ 已替换 (id={rid}, 旧条 id={replaced_id} 已归档) "
                f"· predicate={predicate}{note}"
            )
        return f"[remember] ✅ 已新增 (id={rid}) · predicate={predicate}{note}"

    return _handler


REMEMBER_TOOL_DEF_TEMPLATE: dict[str, Any] = {
    "name": "remember",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作（本片只有 add）· 写自己的长期记忆 ⇒ 安全写 · 汇总回合不给。
    # S2 注册进 registry 时，防漂移守卫（tool_policy.validate）要求声明与
    # input_schema 的 enum 同增同减 —— 本片先声明 add，S4 加 forget 时同步补。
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
        },
        conditional=True,
    ),
    "description": (
        "写一条属于你自己的长期记忆（锁衰减，只你可见）。\n\n"
        "WHEN TO USE:\n"
        "- 你凭自己的判断得出了可复用的结论 / 教训\n"
        "- 你想在往后的回合里把这条经验当作前提\n\n"
        "NOT FOR：\n"
        "- 用户偏好 / 环境事实 —— 那是会话闸门的活\n"
        "- 要通知其他 Agent —— 用 write_signal（那会进共享层）\n\n"
        "PREDICATE：蛇形短标签，比如 deploy_target。它同时是**去重键**与注入块里的"
        "**标题** —— 同一 predicate 再写一次 = 替换旧条（旧条归档、新条 active）。"
        "键一变，去重就失效，请用稳定的短标签而不是整句话。\n"
        "CONTENT：≤ 500 字符，超长会截断并在返回值里说明。\n"
        "CONFIDENCE：0~1，缺省 0.9；越界直接拒绝。\n\n"
        "注意：这条记忆只属于你自己，不会写进共享层。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["add"],
                "description": "操作类型 · Action type（本版本仅 add）",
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
                "description": "记忆内容（≤ 500 字符，超长截断）· Memory content",
            },
            "confidence": {
                "type": "number",
                "default": 0.9,
                "description": "置信度 0~1（缺省 0.9，越界拒绝）· Confidence",
            },
        },
        "required": ["action", "predicate", "content"],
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


#: 进程内按库路径复用的后端（装配处注入的 getter 用它）·
#: Backends reused per DB path inside one process.
#:
#: 为什么缓存：装配注册表是**每轮消息**一次（``core/loop.py::_apply_allowed_tools``），
#: 每次 new 一个 ``ImprintBackend`` 会把首启迁移 + DDL（``bootstrap_memory_db`` 带
#: flock）搬到每条消息的路径上。键用**解析后的库路径**：测试用
#: ``SHEPHERD_DB_PATH`` 钉临时库 ⇒ 路径一变自然换实例，不串库。
#:
#: 注意这**不是**「工具持有全局状态」：缓存的是后端资源（与网关自己那份同源），
#: 归属（``agent_profile``）仍然逐实例闭包持有。
_BACKENDS_BY_PATH: dict[str, MemoryBackend] = {}


def default_backend_getter() -> Callable[[], MemoryBackend | None]:
    """装配处用的后端 getter（回调范式，见设计文档 §四）· Default backend getter.

    库路径走**统一出口** ``paths.get_memory_db_path()``（与网关、上下文注入、
    刻印闸门同一个真源），不在这里手拼 ``~/.shepherd``。

    失败形态是**吭声**：初始化炸掉 ⇒ 打一行 stderr 并返回 ``None``（handler 会
    把「后端不可用」原样回给模型），绝不静默变成「看起来写了、其实没写」。
    """

    def _get() -> MemoryBackend | None:
        try:
            from ..paths import get_memory_db_path

            path = get_memory_db_path()
            backend = _BACKENDS_BY_PATH.get(path)
            if backend is None:
                from ..memory_backend import ImprintBackend

                backend = ImprintBackend(db_path=path)
                _BACKENDS_BY_PATH[path] = backend
            return backend
        except Exception as exc:  # noqa: BLE001 - 未接线/建库失败都要吭声且不抛
            print(
                f"[remember] ⚠️ 记忆后端不可用（remember 已接线但没有后端）: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return None

    return _get
