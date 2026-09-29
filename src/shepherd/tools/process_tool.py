"""``process`` 工具 —— 跟进 ``terminal(background=True)`` 起的后台任务（设计 §5.2）。

五个动作，**不加更多**：``list`` / ``poll`` / ``log`` / ``wait`` / ``kill``。
暂不做 ``write`` / ``submit`` / ``close``（交互式 stdin 当前无需求）——
先只做需要的那一半，避免工具面变玩具。

为什么恰好是这五个：它们一一对应「人肉轮询」被手工拼出来的那几件事 ——

  ``list``  取代「翻 shell 历史 / 到处找 pid」
  ``poll``  取代 ``pgrep -f <cmd>`` 探活（``pgrep`` 命中 ≠ 完成：刚起、僵尸、
            命中自己都会骗人）
  ``log``   取代 ``tail`` —— 但要**有界**（``offset`` + ``limit`` + 字节上限），
            否则一次超长输出就把模型上下文打爆
  ``wait``  取代 ``sleep N`` 赌时间（**等它真结束**，不是等满 timeout）
  ``kill``  取代手搓 ``pkill -f``，而且**杀整个进程组**（孙进程一起收）

边界全部取自 :mod:`shepherd.tools.tool_limits`（一处登记，别处引用）。

## 定位：只给智能体自己管自己的进程（**范围受限** ⇒ 处理自己的进程免审批）

这个工具**不是**给人用的进程管理器，而是把「起长任务 / 杀进程」收口到一个
**可审计、范围受限**的入口 —— 目的是**限定使用范围**，不是提供更强的能力：

  · **只管自己的进程**：句柄只能由本会话的 ``terminal(background=True)`` 产生
  · **看进程不必审批**：``list`` / ``poll`` / ``log`` / ``wait`` 都是只读动作
  · **处理自己的进程**（含 ``kill``）**也不需人类审批** —— 它动的是**自己控制的东西**，
    风险已被「范围」限住。**审批只留在终端侧**（``self_guard`` 的 kill 闸门）：
    那条路没有范围限制，同一 OS 用户下的任何进程都可能被误杀。
  · 既然不给人类过目，范围就必须硬 —— 三道防线全在句柄层
    （:mod:`shepherd.tools.proc_registry`）：**句柄格式白名单** /
    **归属校验**（只认本化身登记表）/ **杀前身份核对**（防 PID 复用）。
    任何一条不过 ⇒ **拒绝执行**，并在返回里说清原因。

Design: docs/design/tool-system.md §5.2
"""

from __future__ import annotations

from .tool_policy import CLASS_EXECUTE, RISK_DANGEROUS, RISK_READ_ONLY, declare

from typing import Any

from . import proc_registry
from . import proc_notify
from .proc_registry import (
    STATE_EXITED,
    STATE_LOST,
    STATE_RUNNING,
    ProcRecord,
)
from .tool_limits import (
    PROC_HANDLE_TTL_ENV,
    PROC_HIT_COOLDOWN_ENV,
    PROC_HIT_DEGRADE_AFTER_ENV,
    PROC_LOG_DEFAULT_LIMIT,
    PROC_MAX_CONCURRENT_ENV,
    PROC_OUTPUT_LIMIT_ENV,
    PROC_TAIL_LINES,
    PROC_WAIT_MAX_ENV,
    proc_handle_ttl,
    proc_hit_cooldown,
    proc_hit_degrade_after,
    proc_max_concurrent,
    proc_output_limit,
    proc_wait_max,
)

_ACTIONS = ("list", "poll", "log", "wait", "kill")

_STATE_LABEL = {
    STATE_RUNNING: "running（在跑）",
    STATE_EXITED: "exited（已结束）",
    STATE_LOST: "lost（已消失 · 无退出码）",
}


def _state_label(record: ProcRecord) -> str:
    return _STATE_LABEL.get(record.state, record.state)


def _headline(record: ProcRecord, now: float | None = None) -> str:
    """一行状态行（五个动作共用）· Shared one-line headline."""
    bits = [f"`{record.proc_id}`", _state_label(record)]
    if record.exit_code is not None:
        bits.append(f"rc={record.exit_code}")
    bits.append(f"pid={record.pid}")
    bits.append(record.duration_text(now))
    return " · ".join(bits)


def _tail_block(record: ProcRecord, lines: int = PROC_TAIL_LINES) -> str:
    """尾部输出块（明确标出「没有输出」而不是留白）· Tail block, never blank."""
    registry = proc_registry.get_registry()
    body = registry.tail(record.proc_id, lines)
    if not body.strip():
        body = "(还没有输出)"
    return f"── 尾部 {lines} 行 · last {lines} lines ──\n{body}"


# ── 五个动作的渲染 · Renderers ───────────────────────────────────────────────


def _render_list(registry: proc_registry.ProcRegistry) -> str:
    records = registry.list_records()
    if not records:
        return (
            "后台进程 · background processes：本会话没有后台进程。\n"
            f"起一个：`terminal(command=…, background=True)`（不占前台时间预算，"
            f"并发上限 {proc_max_concurrent()}）。"
        )
    running = sum(1 for r in records if r.state == STATE_RUNNING)
    lines = [
        f"后台进程 · background processes（本会话 {len(records)} 个 · 在跑 {running} 个）"
    ]
    lines.extend(f"- {r.describe()}" for r in records)
    lines.append(
        f"（句柄 TTL {proc_handle_ttl()}s · `{PROC_HANDLE_TTL_ENV}`；"
        f"已结束的句柄仍在表里 —— 消失必须留痕，不许静默）"
    )
    return "\n".join(lines)


def _watch_block(record: ProcRecord) -> str:
    """关键字监听与命中账本（无监听 ⇒ 空串）· Watch list + hit ledger.

    账本**如实**呈现被限速的条数：限速是「不逐条报」，不是「没发生」——
    假装一次没发生，排障时会失真（「我明明看到它跑了 50 次」）。
    """
    if not record.watch:
        return ""
    states = proc_notify.get_notifier().states_for(record.proc_id)
    lines = [
        f"关键字监听 · watch: {list(record.watch)}（字面子串；命中通知限速："
        f"同一条 {proc_hit_cooldown()}s 只报一次 / 累计 {proc_hit_degrade_after()} 次"
        f"降级为仅在结束时通知）"
    ]
    for pattern in record.watch:
        st = states.get(pattern)
        lines.append(f"   ↳ `{pattern}`：{st.describe() if st and st.total else '尚无命中'}")
    return "\n".join(lines)


def _render_poll(registry: proc_registry.ProcRegistry, proc_id: str) -> str:
    record = registry.get(proc_id)
    lines = [
        _headline(record),
        f"命令 · command: `{record.command}`",
        f"日志 · log: {registry.log_path(record.proc_id)}",
    ]
    watch = _watch_block(record)
    if watch:
        lines.append(watch)
    lines.append(_tail_block(record))
    return "\n".join(lines)


def _render_log(
    registry: proc_registry.ProcRegistry,
    proc_id: str,
    offset: int,
    limit: int | None,
) -> str:
    slice_ = registry.read_log(proc_id, offset, limit)
    shown_from = offset
    shown_to = max(offset, slice_.next_offset - 1)
    lines = [
        f"`{proc_id}` · 日志第 {shown_from}-{shown_to} 行（共 {slice_.total_lines} 行）"
    ]
    if slice_.dropped_bytes:
        lines.append(
            f"⚠️ 文本超过返回上限 {proc_output_limit()} 字节"
            f"（`{PROC_OUTPUT_LIMIT_ENV}`）⇒ 已**保尾**截断 {slice_.dropped_bytes} 字节"
        )
    lines.append("──")
    lines.append(slice_.body if slice_.body.strip() else "(该区间没有内容)")
    lines.append("──")
    if slice_.next_offset < slice_.total_lines:
        remaining = slice_.total_lines - slice_.next_offset
        lines.append(
            f"还有 {remaining} 行："
            f"`process(action=\"log\", proc_id=\"{proc_id}\", offset={slice_.next_offset},"
            f" limit={PROC_LOG_DEFAULT_LIMIT})`"
        )
    return "\n".join(lines)


async def _render_wait(
    registry: proc_registry.ProcRegistry, proc_id: str, timeout: int | None
) -> str:
    record, finished, waited = await registry.wait(proc_id, timeout)
    if finished:
        lines = [f"{_headline(record)} · 用时 {waited:.1f}s 等到结束"]
    else:
        budget = proc_wait_max() if timeout is None else min(timeout, proc_wait_max())
        lines = [
            f"{_headline(record)} · **仍在跑**（等了 {waited:.1f}s / 上限 {budget}s，未结束）",
            "不是「没结果」—— 看下面的尾部判断它跑到哪了；继续等用同一个动作加 timeout，"
            "确认卡死再用 `kill`。",
        ]
    lines.append(_tail_block(record))
    return "\n".join(lines)


def _render_kill(registry: proc_registry.ProcRegistry, proc_id: str) -> str:
    label = registry.kill(proc_id)
    record = registry.get(proc_id)
    return "\n".join(
        [
            f"{_headline(record)} · 终止结果：{label}（杀**整个进程组**，孙进程一起收）",
            _tail_block(record),
        ]
    )


# ── 参数校验 · Argument validation（执行前说清楚）────────────────────────────


def _bad_int(name: str, value: Any, minimum: int) -> str:
    return f"❌ `{name}` 必须是 ≥ {minimum} 的整数，收到 {value!r}。**本条未执行**。"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


async def _handler(
    action: str,
    proc_id: str = "",
    offset: int = 0,
    limit: int | None = None,
    timeout: int | None = None,
) -> str:
    """后台任务监督入口 · Supervise a background task started by ``terminal``.

    Args:
        action: ``list`` / ``poll`` / ``log`` / ``wait`` / ``kill``。
        proc_id: 句柄（``terminal(background=True)`` 返回的 ``proc_…``）；
            ``list`` 之外的动作都需要。
        offset: ``log`` 用 —— 跳过的行数（从 0 开始）。
        limit: ``log`` 用 —— 最多返回的行数（默认 ``PROC_LOG_DEFAULT_LIMIT``）。
        timeout: ``wait`` 用 —— 最多等多少秒（上限 ``proc_wait_max()``）。

    Returns:
        人类可读的状态 / 输出文本；任何参数或句柄问题都在**执行前**说清楚，
        并且绝不抛异常（与其它工具同一纪律）。
    """
    act = str(action or "").strip().lower()
    if act not in _ACTIONS:
        return (
            f"❌ `action` 只能是 {' / '.join(_ACTIONS)} 之一，收到 {action!r}。"
            "**本条未执行**。"
        )

    registry = proc_registry.get_registry()
    if act == "list":
        return _render_list(registry)

    key = str(proc_id or "").strip()
    if not key:
        return (
            f"❌ `action=\"{act}\"` 需要 `proc_id`（`terminal(background=True)` 返回的 "
            "`proc_…` 句柄）。**本条未执行** —— 先 `process(action=\"list\")` 看现有句柄。"
        )

    if act == "log":
        if not _is_int(offset) or offset < 0:
            return _bad_int("offset", offset, 0)
        if limit is not None and (not _is_int(limit) or limit < 1):
            return _bad_int("limit", limit, 1)

    if act == "wait" and timeout is not None:
        ceiling = proc_wait_max()
        if not _is_int(timeout) or timeout < 1:
            return _bad_int("timeout", timeout, 1)
        if timeout > ceiling:
            return (
                f"❌ `wait` 单次上限 {ceiling}s（`{PROC_WAIT_MAX_ENV}` 可调），"
                f"收到 {timeout}s —— **本条未执行**。\n"
                f"   拆成多次 wait；先 `process(action=\"poll\", proc_id=\"{key}\")` "
                f"看一眼也行。"
            )

    try:
        if act == "poll":
            return _render_poll(registry, key)
        if act == "log":
            return _render_log(registry, key, offset, limit)
        if act == "wait":
            return await _render_wait(registry, key, timeout)
        return _render_kill(registry, key)
    except proc_registry.ProcHandleError as exc:
        return f"❌ {exc}"


#: 给模型看的边界说明（边界必须可见 —— §5.1 同一纪律）
_LIMITS_HINT = (
    f"边界 · Limits: 并发后台进程数默认 {proc_max_concurrent()}"
    f"（`{PROC_MAX_CONCURRENT_ENV}`）· 单任务返回输出上限 {proc_output_limit()} 字节"
    f"（截断**保尾**，`{PROC_OUTPUT_LIMIT_ENV}`）· 句柄 TTL {proc_handle_ttl()}s"
    f"（`{PROC_HANDLE_TTL_ENV}`，**不跨进程重启**）· `wait` 单次上限 {proc_wait_max()}s"
    f"（`{PROC_WAIT_MAX_ENV}`）· 命中通知限速：同一条 {proc_hit_cooldown()}s 只报一次"
    f"（`{PROC_HIT_COOLDOWN_ENV}`）、累计 {proc_hit_degrade_after()} 次降级为"
    f"仅在结束时通知（`{PROC_HIT_DEGRADE_AFTER_ENV}`）。"
)

process: dict[str, Any] = {
    "name": "process",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 五个动作**风险不同档**（这正是「工具 × 动作」的样板）：
    #   list / poll / log / wait —— 只读（看进程：人类并不关心它调了哪个进程）
    #   kill                     —— 破坏性；但**不需要人类审批**：范围已被限定为
    #                               「只能操作自己创建、自己登记的进程」（§5.2 定位），
    #                               它动的是**自己控制的东西** ⇒ 审批只留在终端侧
    #                               （`self_guard` 的 kill 闸门，那条路没有范围限制）。
    # 汇总回合：五个一律不给（收窄回合的工作是收敛 + 汇报，不是管进程）。
    "policy": declare(
        tool="process",
        action_param="action",
        actions={
            "list": {"risk": RISK_READ_ONLY, "summary_turn": False, "class": CLASS_EXECUTE},
            "poll": {"risk": RISK_READ_ONLY, "summary_turn": False, "class": CLASS_EXECUTE},
            "log": {"risk": RISK_READ_ONLY, "summary_turn": False, "class": CLASS_EXECUTE},
            "wait": {"risk": RISK_READ_ONLY, "summary_turn": False, "class": CLASS_EXECUTE},
            "kill": {"risk": RISK_DANGEROUS, "summary_turn": False, "class": CLASS_EXECUTE},
        },
    ),
    "description": (
        "跟进 `terminal(background=True)` 起的后台任务 —— 句柄化监督："
        "不占前台时间预算、完成 / 失败看得见。\n\n"
        "五个动作 · Actions:\n"
        "  - list：列出本会话的后台进程 + 状态 + 退出码\n"
        "  - poll：看一眼（活着没 + 尾部输出），轻量\n"
        "  - log：**有界**读日志（offset + limit），超长输出不炸上下文\n"
        "  - wait：**等它真结束**（带 timeout）—— 返回退出码 + 尾部，"
        "不是等满 timeout；没结束就如实说「仍在跑 + 尾部」\n"
        "  - kill：终止 —— **杀整个进程组**（孙进程一起收）；只作用于本会话登记的句柄"
        "（别人的 / 上一化身的 / 穿越形态的句柄一律拒绝），且杀前**核对进程身份**"
        "（与登记不符 ⇒ 拒绝，防 pid 复用误杀无关进程）\n\n"
        "任务结束时**会主动推一条**完成 / 失败通知（成功 / 失败 + 退出码 + 尾部），"
        "失败不许静默 —— 所以**不必**盯着轮询。\n\n"
        "不要用 `sleep N` 撑时间，也不要用 `pgrep` / PID 当完成判据：那是在赌时间"
        "（`pgrep` 命中 ≠ 完成 —— 刚起、僵尸、命中自己都会骗人）。"
        "要等就 `wait`，要终止就 `kill`。\n\n"
        + _LIMITS_HINT
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(_ACTIONS),
                "description": "要做的动作 · list / poll / log / wait / kill。",
            },
            "proc_id": {
                "type": "string",
                "description": (
                    "句柄 · handle —— `terminal(background=True)` 返回的 `proc_…`。"
                    "`list` 之外的动作都需要它。"
                ),
            },
            "offset": {
                "type": "integer",
                "description": f"`log` 用：跳过的行数（从 0 开始，默认 0）。",
            },
            "limit": {
                "type": "integer",
                "description": (
                    f"`log` 用：最多返回的行数（默认 {PROC_LOG_DEFAULT_LIMIT}；"
                    f"文本另受 {proc_output_limit()} 字节上限约束，超出**保尾**截断）。"
                ),
            },
            "timeout": {
                "type": "integer",
                "description": (
                    f"`wait` 用：最多等多少秒（上限 {proc_wait_max()}s，"
                    f"`{PROC_WAIT_MAX_ENV}` 可调）。"
                    "时间到仍未结束 ⇒ 返回「仍在跑 + 尾部」，**不是**失败。"
                ),
            },
        },
        "required": ["action"],
    },
    "handler": _handler,
}
