"""工具空转守卫 · Tool-loop guard.

现场（2026-11-23）：同一个工具用同样的参数被反复调用，一路跑到 ``max_turns``
（60 轮）才退出，烧掉几十万 tokens 却没有任何进展。

判据参考两家实现，取各自的强项：

- **DeepSeek Harness**（``@deepseek-ai/dsh-repeat-tool-reminder``）：按
  ``(工具名, 规范化参数)`` 建立**连续**链，在 3 / 5 / 8 次注入**分级提醒**，
  提醒追加在工具结果之后，不阻断调用；记账类工具对链条透明（不让它「洗白」循环）。
- **Hermes**（``agent/tool_guardrails.py``）：判断是**回给模型的 tool_result 文本**，
  不是直接杀 run；并且按签名在整个 turn 内累计，**非连续**重复也算。

两家都有缺口：dsh 只提醒不阻断（模型不理就一路跑到预算耗尽），且超过最高阈值
彻底沉默；Hermes 的硬停默认只在无人值守场景打开。

这里的取舍是**三级梯度 + 双计数**：

1. 第 3 / 5 次（连续）：照常执行，结果后追加提醒 —— 让模型有机会自己纠正；
2. 第 8 次（连续）或第 10 次（同签名累计，**不论连不连续**）：**不执行**，
   回一条合成结果「已阻止」+ 该怎么办 —— 阻断而不是杀 run，模型仍可收尾；
3. 第 12 次（连续）或第 14 次（累计）：真的收手，以 ``tool_loop_repeated`` 结束。

为什么要双计数：``A, B, A, B`` 这种交替永远到不了「连续 3 次」，dsh 的社区插件
（``dsh-loop-brake``）也明说自己抓不到。累计计数补的就是这个洞。

**进展即清零**：同一签名这次的结果与上次不同 ⇒ 说明拿到了新信息，累计计数回到 1。
纯轮询（结果会变）不会被误伤，真正的空转（结果一字不差）才累积。
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from typing import Any, Mapping

#: 连续重复到这些次数时各追加一条提醒（对齐 dsh 的默认 ``[3, 5, 8]`` 前两档；
#: 第三档在本实现里升级为阻断，见 :data:`BLOCK_AFTER_CONSECUTIVE`）。
REMIND_AT_CONSECUTIVE: tuple[int, ...] = (3, 5)

#: 连续多少次后**不再执行**该调用（回一条合成结果，让模型自己改路）。
BLOCK_AFTER_CONSECUTIVE: int = 8

#: 同一签名在本次 run 内累计多少次后不再执行（补「交替调用」的洞）。
BLOCK_AFTER_TOTAL: int = 10

#: 连续多少次后彻底收手（结束本次 run）。
HALT_AFTER_CONSECUTIVE: int = 12

#: 累计多少次后彻底收手。
HALT_AFTER_TOTAL: int = 14

#: 参数预览长度（进提醒与阻止文案，避免把整段参数抄进上下文）。
ARGS_PREVIEW_CHARS: int = 300


@dataclass(frozen=True)
class ToolLoopLimits:
    """一套阈值（默认值见模块常量，可按 profile 覆盖）。"""

    remind_at: tuple[int, ...] = REMIND_AT_CONSECUTIVE
    block_after_consecutive: int = BLOCK_AFTER_CONSECUTIVE
    block_after_total: int = BLOCK_AFTER_TOTAL
    halt_after_consecutive: int = HALT_AFTER_CONSECUTIVE
    halt_after_total: int = HALT_AFTER_TOTAL
    args_preview_chars: int = ARGS_PREVIEW_CHARS

    def as_dict(self) -> dict[str, Any]:
        return {
            "remind_at": tuple(self.remind_at),
            "block_after_consecutive": self.block_after_consecutive,
            "block_after_total": self.block_after_total,
            "halt_after_consecutive": self.halt_after_consecutive,
            "halt_after_total": self.halt_after_total,
            "args_preview_chars": self.args_preview_chars,
        }


def _as_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def limits_from_config(config: Mapping[str, Any] | None) -> ToolLoopLimits:
    """从 profile 配置读阈值 · Read thresholds from the profile config.

    位置：``runtime.tool_loop_guardrails``（四层合并后的正式位置），兼容顶层
    ``tool_loop_guardrails``（手工构造的配置 / 测试夹具）。

    ```yaml
    runtime:
      tool_loop_guardrails:
        remind_at: [3, 5]
        block_after_consecutive: 8
        block_after_total: 10
        halt_after_consecutive: 12
        halt_after_total: 14
        args_preview_chars: 300
    ```

    **坏值只影响自己那一项**：非法值回落默认并打一行警告，不让一个写错的阈值
    把整条链路带下来（守卫是兜底设施，不能成为新的故障点）。
    """
    cfg = config or {}
    runtime = cfg.get("runtime") if isinstance(cfg.get("runtime"), dict) else {}
    raw = runtime.get("tool_loop_guardrails")
    if not isinstance(raw, dict):
        raw = cfg.get("tool_loop_guardrails")
    if not isinstance(raw, dict) or not raw:
        return ToolLoopLimits()

    defaults = ToolLoopLimits()
    limits = defaults.as_dict()
    problems: list[str] = []

    remind = raw.get("remind_at")
    if remind is not None:
        if isinstance(remind, (list, tuple)) and all(
            isinstance(v, int) and not isinstance(v, bool) and v >= 2 for v in remind
        ):
            limits["remind_at"] = tuple(sorted(set(remind)))
        else:
            problems.append("remind_at 需要 ≥2 的整数列表")

    for key in (
        "block_after_consecutive",
        "block_after_total",
        "halt_after_consecutive",
        "halt_after_total",
    ):
        if key in raw:
            value = _as_int(raw.get(key))
            if value is not None and value >= 2:
                limits[key] = value
            else:
                problems.append(f"{key} 需要 ≥2 的整数")

    if "args_preview_chars" in raw:
        value = _as_int(raw.get("args_preview_chars"))
        if value is not None and 50 <= value <= 4000:
            limits["args_preview_chars"] = value
        else:
            problems.append("args_preview_chars 需要在 50-4000 之间")

    # 顺序约束：提醒 < 阻断 < 收手（连续与累计各自成立）
    if limits["block_after_consecutive"] >= limits["halt_after_consecutive"]:
        problems.append("block_after_consecutive 必须小于 halt_after_consecutive")
        limits["block_after_consecutive"] = defaults.block_after_consecutive
        limits["halt_after_consecutive"] = defaults.halt_after_consecutive
    if limits["block_after_total"] >= limits["halt_after_total"]:
        problems.append("block_after_total 必须小于 halt_after_total")
        limits["block_after_total"] = defaults.block_after_total
        limits["halt_after_total"] = defaults.halt_after_total

    if problems:
        print(
            "[tool-loop-guard] ⚠️ 配置有问题，相关项回落默认值: " + "；".join(problems),
            file=sys.stderr,
            flush=True,
        )
    return ToolLoopLimits(**limits)


def canonical_args(args: Any) -> str:
    """参数规范化：深排序 + JSON，属性顺序不同算同一次调用。

    与 dsh 的判据一致（``deep key-sort + JSON.stringify``）。排序保证
    ``{"a":1,"b":2}`` 与 ``{"b":2,"a":1}`` 同签名；值本身不同（多的一个空格、
    改一个路径）就是不同的调用 —— 这是**有意的**：只抓精确重复，不做语义猜测。
    """
    try:
        return json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        return repr(args)


@dataclass(frozen=True)
class ToolLoopVerdict:
    """一次调用的判定。``action`` ∈ ``allow`` / ``deny`` / ``halt``。"""

    action: str
    count: int
    reminder: str = ""
    total: int = 0

    @property
    def denied(self) -> bool:
        return self.action == "deny"

    @property
    def halted(self) -> bool:
        return self.action == "halt"


def _reminder_text(tool_name: str, count: int, args_preview: str, total: int) -> str:
    """给模型看的一句话（追加在工具结果之后，不替换结果）。"""
    if count in REMIND_AT_CONSECUTIVE:
        head = (
            f"[framework-note] 这是第 {count} 次用完全相同的参数调用 `{tool_name}`"
            f"（本次 run 内同一调用累计 {total} 次）。"
        )
    else:
        head = (
            f"[framework-note] `{tool_name}` 的相同调用已累计 {total} 次"
            f"（连续 {count} 次）。"
        )
    return (
        f"{head}先回看上一次的结果：如果信息已经够了，就直接推进或收尾；"
        f"如果不够，说明还缺什么，然后换工具或把参数收窄到那一点。"
        f"参数：{args_preview}"
    )


def _blocked_text(tool_name: str, count: int, total: int, args_preview: str) -> str:
    """被阻止时回给模型的合成结果（不是错误栈，是行动指引）。"""
    return (
        f"BLOCKED: `{tool_name}` 用相同参数已经调用了 {count} 次"
        f"（本次 run 内累计 {total} 次），这次**没有执行**。\n"
        f"重复同一次调用不会带来新信息。请二选一：\n"
        f"1) 用已有结果继续推进或收尾；\n"
        f"2) 如果确实缺信息，先用一句话说明缺的是什么，再换工具或把参数收窄到那一点。\n"
        f"参数：{args_preview}"
    )


class ToolLoopGuard:
    """本次 run 内的空转守卫（有状态，一次 run 一个实例）。

    - ``observe()``：每次**尝试**调用前调一次（被拒绝的调用也计数）；
    - ``note_result()``：调用真的执行完后把结果交给它 —— 结果变了就清零累计。
    """

    def __init__(self, limits: ToolLoopLimits | None = None) -> None:
        self.limits = limits or ToolLoopLimits()
        self._chain_sig: str | None = None
        self._chain: int = 0
        self._total: dict[str, int] = {}
        self._last_result: dict[str, str] = {}
        # 最近一次被阻止/熔断的签名与次数（出口文案用）
        self.last_blocked: tuple[str, int, int] | None = None

    # ── 计数 ──────────────────────────────────────────────

    def observe(self, tool_name: str, args: Any) -> ToolLoopVerdict:
        sig = f"{tool_name}\n{canonical_args(args)}"
        if sig == self._chain_sig:
            self._chain += 1
        else:
            self._chain_sig, self._chain = sig, 1
        total = self._total[sig] = self._total.get(sig, 0) + 1

        lim = self.limits
        preview = canonical_args(args)[:lim.args_preview_chars]
        if self._chain >= lim.halt_after_consecutive or total >= lim.halt_after_total:
            self.last_blocked = (tool_name, self._chain, total)
            return ToolLoopVerdict("halt", self._chain, total=total)
        if self._chain >= lim.block_after_consecutive or total >= lim.block_after_total:
            self.last_blocked = (tool_name, self._chain, total)
            return ToolLoopVerdict(
                "deny", self._chain,
                reminder=_blocked_text(tool_name, self._chain, total, preview),
                total=total,
            )
        reminder = ""
        if self._chain in lim.remind_at:
            reminder = _reminder_text(tool_name, self._chain, preview, total)
        return ToolLoopVerdict("allow", self._chain, reminder=reminder, total=total)

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> "ToolLoopGuard":
        """按 profile 配置建一个守卫（阈值见 :func:`limits_from_config`）。"""
        return cls(limits_from_config(config))

    def note_result(self, tool_name: str, args: Any, result: Any) -> None:
        """结果和上次不一样 ⇒ 拿到了新信息 ⇒ 该签名的累计清零。

        纯轮询（结果会变）因此永远不会被累计计数误伤；真正空转（结果一字不差）
        才会一路累到阻断阈值。
        """
        sig = f"{tool_name}\n{canonical_args(args)}"
        text = result if isinstance(result, str) else repr(result)
        prev = self._last_result.get(sig)
        self._last_result[sig] = text
        if prev is not None and prev != text:
            # 拿到了新信息 ⇒ 双计数都清零：累计回到 1，连续链也断掉。
            # 合法轮询（同参数、结果在变）因此永远不会被连续计数拦住。
            self._total[sig] = 1
            if sig == self._chain_sig:
                self._chain = 1
