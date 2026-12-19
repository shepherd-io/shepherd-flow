"""write_signal tool — 向共享层写入信号供其他 Agent 感知。

API: MemoryBackend.write_signal(ContextSignal) → memory_id
source_profile 由后端根据信号结构自动设置。

接线（#15 第 1 条：本工具曾**从未通电**）
----------------------------------------
``_backend`` / ``_source_profile`` 是模块级注入槽，靠「启动时有人记得调一下」。
此前**全仓没有任何生产调用**，唯一调用在测试里 ⇒ 生产路径必然返回
``Error: write_signal backend not initialized``。

现在：每条真实装配路径（飞书网关 ``gateway/run_feishu.py``、网页通道
``plugins/platforms/web/runner.py``、CLI ``cli.py``）在**启动时**调用
:func:`set_backend`，并紧接着调用 :func:`require_bound` ——
**绑定缺失即启动失败（fail fast）**，而不是等到第一次工具调用才报错。

进程模型（这段前提决定「模块级全局」是否成立）：飞书是**每 profile 一进程**；
网页是**单 profile 一进程，但进程内并发跑多个轮次**；CLI 是一次性单轮。
⇒ 后端与 profile 在进程生命周期内**恒定**，模块级全局在这里是安全的：
并发轮次读的是同一个 (backend, profile)，谁也改不了它。
⚠️ 若将来演化为「多 profile 同进程」，模块级全局不再成立 —— 那时要把它换成
per-run 的上下文（与 ``core/loop.py`` 的 exit-reason 同样的理由）。
"""

from __future__ import annotations

from .tool_policy import CLASS_REPORT, RISK_SAFE_WRITE, declare

import json
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

_backend: Any = None
_source_profile: str = ""


class WriteSignalNotBound(RuntimeError):
    """绑定缺失 / 非法 —— 装配期错误，必须在启动时就响亮。"""


def set_backend(backend: Any, source_profile: str = "") -> None:
    """绑定 MemoryBackend 与当前 Agent profile。**装配期调用**。

    Args:
        backend: ``MemoryBackend`` 实例（必须实现 ``write_signal``）。
            ``None`` = 解绑（仅供测试拆除；生产装配传 None 会被拒绝）。
        source_profile: 当前 Agent 的 profile id。写入的信号以它作为
            ``source_profile``（共享层的「谁说的」）。

    Raises:
        WriteSignalNotBound: backend 没实现 ``write_signal``，或 profile 为空。
            **故意在启动期抛**：一个接线错误的共享层不应该等到模型第一次
            调用工具才暴露（那时用户已经在等回复了）。
    """
    global _backend, _source_profile

    if backend is None:
        if source_profile:
            raise WriteSignalNotBound(
                "write_signal: backend=None 却给了 source_profile —— 解绑请两者都清空"
            )
        _backend = None
        _source_profile = ""
        return

    if not callable(getattr(backend, "write_signal", None)):
        raise WriteSignalNotBound(
            f"write_signal: {type(backend).__name__} 未实现 write_signal() —— "
            "无法作为共享层后端"
        )
    if not source_profile:
        raise WriteSignalNotBound(
            "write_signal: source_profile 为空 —— 共享层无法记录「谁写的」"
        )

    _backend = backend
    _source_profile = source_profile


def is_bound() -> bool:
    """当前进程是否已完成绑定（诊断 / 测试用）。"""
    return _backend is not None and bool(_source_profile)


def require_bound(context: str = "startup") -> tuple[Any, str]:
    """确认已完成绑定；未绑定 ⇒ 抛 :class:`WriteSignalNotBound`。

    装配路径在 :func:`set_backend` 之后立刻调用它 —— 这条断言的价值在于：
    将来谁把 ``set_backend`` 那行删了，进程会在**启动时**炸，
    而不是让 ``write_signal`` 悄悄退回「Error: backend not initialized」。
    """
    if not is_bound():
        raise WriteSignalNotBound(
            f"write_signal 未接入共享层（{context}）· backend not initialized — "
            "装配路径必须调用 write_signal.set_backend(backend, profile)"
            "（见 src/shepherd/gateway/run_feishu.py 启动段）"
        )
    return _backend, _source_profile


async def _handler(
    signal_type: str,
    summary: str,
    target_agent: str = "",
    payload: Optional[dict] = None,
) -> str:
    """写共享信号到 memories 表，返回 memory_id。"""
    if _backend is None:
        return "Error: write_signal backend not initialized — 工具未正确接入共享层"

    # ── knock：**统一 knock store**（#243）──
    # 与框架发出的 knock（issue_flow / phase_approval / avatar_queue）落同一个
    # 可消费位置（``shared_memories`` · predicate='knock'），并由网关侧的 knock
    # 消费者在目标**空闲**时唤醒本体。不再写 ``memories(layer='shared')``：
    # 同一 knock 两个读源各投一次 = 重复投递（见 memory/knock.py 模块头）。
    if signal_type == "knock":
        return _write_knock_signal(
            summary=summary, target_agent=target_agent, payload=payload
        )

    from shepherd.memory.signal_store import ContextSignal

    signal = ContextSignal(
        type=signal_type,
        source_profile=_source_profile,
        summary=summary,
        target_profile=target_agent if target_agent else None,
        payload=json.dumps(payload, ensure_ascii=False) if payload else None,
    )

    try:
        memory_id = await _backend.write_signal(signal)

        # 如果是 shared_memory 类型，同步写入 shared_memories 表（v1.2 游标感知）
        if signal_type == "shared_memory":
            synced = _sync_to_shared_memories(
                scope=f"agent:{target_agent}" if target_agent else "team",
                predicate=signal_type,
                object=summary,
                source_agent=_source_profile,
            )
            if synced is None:
                # 信号本体已进 memories（共享层），但游标表没落 ⇒ 其他 Agent 感知不到。
                # 如实回报，不能让调用方以为「整条链路都成功了」。
                return (
                    f"⚠️ 信号已写入共享层 (id={memory_id}, type={signal_type})，"
                    "但 shared_memories 游标同步失败（详见网关日志）——"
                    "其他 Agent 可能感知不到这条共享记忆"
                )

        return f"✅ 信号已写入共享层 (id={memory_id}, type={signal_type})"
    except Exception as exc:
        return f"Error writing signal: {exc}"


def _write_knock_signal(
    *,
    summary: str,
    target_agent: str,
    payload: dict | None,
) -> str:
    """工具发出的 knock → 统一 store（``shared_memories`` · predicate='knock'）.

    ``payload`` 里的字段（除权威五键）原样进信封顶层（不丢数据）；``payload`` 可带
    ``event`` 覆盖默认事件名（缺省 ``"knock"``）。``target_agent`` 留空 = 广播
    （``scope='team'`` · **只投递不唤醒**）。
    """
    from shepherd.memory.knock import write_knock
    from shepherd.memory.shared import DuplicateError

    data = dict(payload) if isinstance(payload, dict) else {}
    event = str(data.pop("event", "") or "")

    try:
        memory_id = write_knock(
            target=target_agent,
            event=event,
            summary=summary,
            source_agent=_source_profile,
            extra=data,
        )
    except DuplicateError:
        # 幂等：同一条 knock 已写过 ⇒ 不算失败（与 shared_memory 的幂等同口径）
        logger.debug("write_signal: knock 已存在，跳过 · %s", summary)
        return "✅ 信号已写入共享层 (type=knock, 幂等重复)"
    except Exception as exc:  # noqa: BLE001 - 返回文案给工具层（不抛），与 shared_memory 同口径
        return f"⚠️ knock 信号未落共享层：{exc}"

    return f"✅ 信号已写入共享层 (id={memory_id}, type=knock)"


def _sync_to_shared_memories(
    scope: str,
    predicate: str,
    object: str,
    source_agent: str,
) -> Optional[str]:
    """将 shared_memory 信号同步写入 shared_memories 表，供 inject_shared_signals 游标查询。

    返回：成功（含「已存在同条记忆」的幂等情形）⇒ 记忆 id / ``"duplicate"``；
    失败 ⇒ ``None``（调用方据此回报，不再默认成功）。

    路径必须走 ``paths.get_memory_db_path()`` 统一出口（认 ``SHEPHERD_DB_PATH`` /
    ``SHEPHERD_HOME``）—— **禁止**手拼 ``~/.shepherd/...``：那会绕过测试隔离，
    在别的 ``SHEPHERD_HOME`` 下指向错误库、并可能直写真实生产记忆库。
    """
    try:
        from shepherd.memory.shared import DuplicateError, SharedMemoryManager
        from ..paths import get_memory_db_path

        mgr = SharedMemoryManager(get_memory_db_path())
        try:
            return mgr.write(
                scope=scope,
                predicate=predicate,
                object=object,
                source_agent=source_agent,
            )
        except DuplicateError:
            # 幂等：同一 source_agent + predicate + object 已存在 ⇒ 视为已同步。
            logger.debug(
                "write_signal: shared_memories 已有同条记忆，跳过 · %s", predicate
            )
            return "duplicate"
    except Exception as exc:
        # 同步失败不阻塞主流程（信号本体已写入 memories 表），但**绝不静默**：
        # 本函数曾因缺 ``import os`` 抛 NameError 被这里吞掉 ⇒ v1.2 的
        # shared_memories 同步长期从未生效，上层却一直收到「写入成功」。
        logger.warning(
            "write_signal: shared_memories 同步失败（信号未落游标表）· %s", exc
        )
        return None


write_signal: dict[str, Any] = {
    "name": "write_signal",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 向共享层写**信号**（信息流，不是动作流）⇒ 汇总回合的「汇报」正是它。
    "policy": declare(
        tool="write_signal",
        sole={"risk": RISK_SAFE_WRITE, "summary_turn": True, "class": CLASS_REPORT},
    ),
    "description": (
        "向共享层写入一条信号，供其他 Agent 通过共享感知发现。用于 Agent 间协作。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "signal_type": {
                "type": "string",
                "enum": ["shared_memory", "process_step", "new_skill", "deliverable", "knock"],
                "description": "信号类型：shared_memory=共享记忆, process_step=流程步骤, new_skill=新技能, deliverable=交付物, knock=敲门信号",
            },
            "summary": {
                "type": "string",
                "description": "信号摘要，一句话描述信号内容",
            },
            "target_agent": {
                "type": "string",
                "description": "目标 Agent 的 profile_id，留空则广播给所有 Agent",
            },
            "payload": {
                "type": "object",
                "description": "附加数据（可选），如文件路径、关键参数等",
            },
        },
        "required": ["signal_type", "summary"],
    },
    "handler": _handler,
}
