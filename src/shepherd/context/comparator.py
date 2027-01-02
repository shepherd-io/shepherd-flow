"""上下文完整性对比器 — P1 `model-visible means logged`（纯函数）。

设计文档 · Design: docs/design/core-loop.md（上下文完整性不变量 P1 — model-visible means logged）

校验规则：
- 规则 A（消息完备性）: 模型请求中的每条 user/assistant 消息，必须能在
  runtime.db messages 中找到对应记录（按 role + content 匹配）。
  白名单例外：
    1. 当前轮新追加的 user 消息（日志写入在模型请求之后，时序允许）
    2. 工具链消息（content 含 tool_use / tool_result block）——P0 设计决定
       tool 链不进 messages 表，属合法例外
    3. 压缩产生的摘要（位于 system prompt，不在 messages 中）
    4. 框架注入消息（带 :data:`FRAMEWORK_INJECTION_PREFIXES` 之一文本前缀：
       末段提醒 ``[framework-reminder]`` / 后台任务通知）——
       见下方「框架注入标记」
- 规则 B（压缩合法性）: 日志中「模型请求没有」的消息（被裁剪轮次）必须有
  压缩批次记录（compression_batches 表），否则视为异常丢失。
- 规则 C（反向完备性）: 保护区（最近 N 轮）内 is_compressed=0 的消息，
  模型请求中必须存在（用于发现「模型看到的比日志少」类 bug）。

本模块只含纯函数 + dataclass，不触碰任何 DB —— 便于单元测试。
"""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Optional


# ── 框架注入标记 ─────────────────────────────────────────
#
# 框架注入 = 由框架（而非用户）追加进 messages 的消息，例如 loop.py 的
# 「末段提醒」（见 docs/design 的预算末段提醒方案 3.3）。
#
# 牧羊人的消息模型是 text-only（没有独立的 ``source`` 字段可以承载来源），
# 所以来源改用**文本前缀**标注 —— 前缀本身是设计需求，标明「这不是用户
# 输入」。若将来有别的框架注入消息，改这里的判断即可，**不要改前缀**。
#
# 为什么必须识别：这些消息**不落 runtime.db messages 表**（与工具链同理），
# 若不跳过，规则 A 会把每一条提醒都报成「模型看到但日志没有」的上下文泄漏
# （误报）。生产侧见 ``shepherd.core.loop.reminder_text``。
FRAMEWORK_INJECTION_PREFIX = "[framework-reminder]"

#: 后台任务通知的文本前缀（`core.loop.sweep_background_notifications` 每轮边界注入）。
#:
#: 该 user 消息同样**不落** messages 表（只注入给模型看当前轮），属框架注入
#: （#620）—— 规则 A 必须跳过，否则每轮多报一条「模型看到但日志没有」。生产
#: 文本前缀的唯一真源在 ``shepherd.core.loop.sweep_background_notifications``；
#: 两侧一致由单测钉住。
BACKGROUND_TASK_NOTIFICATION_PREFIX = "🔔 后台任务通知"

#: 识别为框架注入的文本前缀集合（新增此类例外只改这里）。
FRAMEWORK_INJECTION_PREFIXES: tuple[str, ...] = (
    FRAMEWORK_INJECTION_PREFIX,
    BACKGROUND_TASK_NOTIFICATION_PREFIX,
)


# ── 结果模型 ─────────────────────────────────────────────

@dataclass
class CheckResult:
    """一条规则的校验结果。"""

    check_type: str          # completeness | compression_legality | reverse_completeness
    status: str              # ok | mismatch
    detail: str = ""         # 人类可读说明
    mismatches: list[dict] = field(default_factory=list)  # 具体不匹配项

    @property
    def is_ok(self) -> bool:
        return self.status == "ok"


# ── 归一化工具 ───────────────────────────────────────────

def normalize_content(content: Any) -> str:
    """把消息 content（str 或 blocks 列表）归一化为纯文本。

    - str → 原样返回
    - list（model 消息的 blocks）→ 只取 type=="text" 的文本拼接
    - 其他 → str() 兜底
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    parts.append(b.get("text", ""))
                # tool_use / tool_result 不参与文本对比（工具链例外）
        return "\n".join(parts)
    return str(content)


def is_tool_chain_msg(msg: dict[str, Any]) -> bool:
    """判断消息是否为工具链消息（含 tool_use / tool_result block）。

    工具链消息不落 messages 表（P0 设计决定），对比时跳过。
    """
    content = msg.get("content")
    if isinstance(content, list):
        return any(
            isinstance(b, dict) and b.get("type") in ("tool_use", "tool_result")
            for b in content
        )
    return False


def is_framework_injection(msg: dict[str, Any]) -> bool:
    """判断消息是否为框架注入（带 :data:`FRAMEWORK_INJECTION_PREFIXES` 之一前缀）。

    框架注入消息（末段提醒 / 后台任务通知）同样不落 messages 表，规则 A 对比时
    必须跳过，否则会被误报为「模型看到但日志没有」的上下文泄漏。兼容两种
    content 形态：纯字符串，或 ``[{"type": "text", "text": ...}]`` block 列表。
    """
    content = msg.get("content")
    if isinstance(content, str):
        return content.startswith(FRAMEWORK_INJECTION_PREFIXES)
    if isinstance(content, list):
        return any(
            isinstance(b, dict)
            and b.get("type") == "text"
            and str(b.get("text", "")).startswith(FRAMEWORK_INJECTION_PREFIXES)
            for b in content
        )
    return False


def is_non_logged_msg(msg: dict[str, Any]) -> bool:
    """消息是否属于「合法不落库」类别（工具链 or 框架注入）。

    规则 A / B 的唯一判定入口 —— 新增此类例外时只改这里。
    """
    return is_tool_chain_msg(msg) or is_framework_injection(msg)


def fingerprint(msg: dict[str, Any]) -> tuple[str, str]:
    """消息指纹：(role, 归一化文本)。用于匹配。"""
    return (msg.get("role", ""), normalize_content(msg.get("content", "")))


def hash_system_prompt(system_prompt: str) -> str:
    """system prompt 签名（取稳定部分哈希）。"""
    if not system_prompt:
        return ""
    return hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()[:16]


def _split_last_turns(
    messages: list[dict[str, Any]],
    protected_turns: int,
) -> list[dict[str, Any]]:
    """取最后 protected_turns 轮的消息（每次 user 消息开始新轮）。

    与 builder._keep_head_tail_turns / compressor._split_by_turns 逻辑一致。
    """
    if not messages:
        return []
    turns: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for msg in messages:
        if msg.get("role") == "user" and current:
            turns.append(current)
            current = []
        current.append(msg)
    if current:
        turns.append(current)

    if len(turns) <= protected_turns:
        return list(messages)

    kept: list[dict[str, Any]] = []
    for turn in turns[-protected_turns:]:
        kept.extend(turn)
    return kept


# ── 规则 A：消息完备性 ───────────────────────────────────

def check_rule_a(
    model_messages: list[dict[str, Any]],
    log_messages: list[dict[str, Any]],
    *,
    current_user_text: Optional[str] = None,
    protected_recent_turns: int = 5,
) -> CheckResult:
    """模型消息 ⊆ 日志消息 ∪ 白名单例外。

    Args:
        model_messages: 即将发给 LLM 的 messages 列表。
        log_messages: runtime.db messages 表读出的 user/assistant 消息。
        current_user_text: 当前轮新 user 消息文本（白名单，时序允许）。
        protected_recent_turns: 保护区轮数（规则 C 用，A 不需要但保持签名一致）。
    """
    log_counter = Counter(fingerprint(m) for m in log_messages)
    mismatches: list[dict] = []

    for msg in model_messages:
        # 工具链 / 框架注入不落库 → 跳过（设计决定）
        if is_non_logged_msg(msg):
            continue

        role, text = fingerprint(msg)

        # 当前轮新 user 消息（时序允许：日志写入在模型请求之后）
        if (
            current_user_text is not None
            and role == "user"
            and text == current_user_text
        ):
            continue

        key = (role, text)
        if log_counter.get(key, 0) > 0:
            log_counter[key] -= 1
        else:
            mismatches.append({"role": role, "content_preview": text[:200]})

    if mismatches:
        preview = "; ".join(
            f"{m['role']}: {m['content_preview']!r}" for m in mismatches[:5]
        )
        return CheckResult(
            check_type="completeness",
            status="mismatch",
            detail=f"模型请求含 {len(mismatches)} 条日志中没有的消息: {preview}",
            mismatches=mismatches,
        )
    return CheckResult(
        check_type="completeness",
        status="ok",
        detail=f"模型消息 {len(model_messages)} 条全部在日志中（含白名单例外）",
    )


# ── 规则 B：压缩合法性 ───────────────────────────────────

def check_rule_b(
    model_messages: list[dict[str, Any]],
    log_messages: list[dict[str, Any]],
    compression_batches: list[dict[str, Any]],
    *,
    current_user_text: Optional[str] = None,
) -> CheckResult:
    """日志中「模型请求没有」的消息必须有压缩批次记录。

    压缩是唯一合法的裁剪途径：builder 压缩后中间轮被摘要取代，
    其证据是 audit.db 的 compression_batches 记录。若日志消息缺失
    但没有任何压缩批次 → 异常丢失（工具结果丢失 / 裁剪 bug 类）。

    Args:
        compression_batches: audit.db compression_batches 表记录列表。
    """
    # 模型侧可用集合（排除工具链 / 框架注入 + 当前 user 白名单）
    model_keys = Counter()
    for msg in model_messages:
        if is_non_logged_msg(msg):
            continue
        role, text = fingerprint(msg)
        if (
            current_user_text is not None
            and role == "user"
            and text == current_user_text
        ):
            continue
        model_keys[(role, text)] += 1

    dropped: list[dict] = []
    for lm in log_messages:
        key = fingerprint(lm)
        if model_keys.get(key, 0) > 0:
            model_keys[key] -= 1
        else:
            dropped.append(lm)

    if not dropped:
        return CheckResult(
            check_type="compression_legality",
            status="ok",
            detail=f"日志消息 {len(log_messages)} 条全部在模型请求中（无裁剪）",
        )

    if not compression_batches:
        preview = "; ".join(
            f"{m.get('role')}: {normalize_content(m.get('content', ''))[:100]!r}"
            for m in dropped[:3]
        )
        return CheckResult(
            check_type="compression_legality",
            status="mismatch",
            detail=(
                f"日志中 {len(dropped)} 条消息不在模型请求中，"
                f"但无任何压缩批次记录: {preview}"
            ),
            mismatches=dropped[:10],
        )

    return CheckResult(
        check_type="compression_legality",
        status="ok",
        detail=(
            f"日志中 {len(dropped)} 条消息不在模型请求中，"
            f"已由 {len(compression_batches)} 个压缩批次覆盖（合法）"
        ),
    )


# ── Turn/Step 配对校验（P2 工具调用完整性）────────────────

def _iter_content_blocks(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """提取消息的 content block 列表（兼容 str / list / 其他）。"""
    content = msg.get("content")
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


def check_turn_step_pairing(
    messages: list[dict[str, Any]],
) -> CheckResult:
    """校验工具调用 call ↔ result 配对完整性（纯函数，不触碰 DB）。

    设计文档：Turn/Step 配对 P2（tool call ↔ result 完整性）

    规则：
    - 检查 1（成对性）: 每个 assistant tool_use block 的 id 必须在
      user tool_result block 中有匹配（否则孤儿 call —— 工具失败但
      模型不自知 → 幻觉）。
    - 检查 2（无孤儿 result）: 每个 tool_result 的 tool_use_id 必须
      匹配某个 call 的 id（否则孤儿 result —— 消息链断裂）。
    - 检查 3（id 一致性）: tool_use_id == id 精确匹配；同一 id 只允许
      一次 call + 一次 result（重复 = 异常）。
    - 检查 4（顺序合法性）: result 必须出现在对应 call 之后。

    Args:
        messages: 模型消息列表（assistant 带 tool_use block、
            user 带 tool_result block —— 即 loop.py 中的 messages）。

    Returns:
        CheckResult(check_type='turn_step_pairing')。mismatches 元素:
        - {"kind": "orphan_call", "id", "name", "msg_index"}
        - {"kind": "orphan_result", "tool_use_id", "msg_index"}
        - {"kind": "duplicate_call", "id", "msg_index"}
        - {"kind": "duplicate_result", "tool_use_id", "msg_index"}
        - {"kind": "order_mismatch", "tool_use_id", "call_msg_index",
           "result_msg_index"}
    """
    calls: dict[str, dict[str, Any]] = {}       # id → {name, msg_index}
    results: dict[str, dict[str, Any]] = {}     # tool_use_id → {msg_index}
    call_order: list[str] = []                  # 按出现顺序记录 call id
    mismatches: list[dict] = []

    # ── 第一遍：收集 call / result（同时发现重复 id）──
    for msg_index, msg in enumerate(messages):
        role = msg.get("role", "")
        for block in _iter_content_blocks(msg):
            btype = block.get("type")
            if role == "assistant" and btype == "tool_use":
                bid = block.get("id")
                if bid is None:
                    mismatches.append({
                        "kind": "missing_id",
                        "name": block.get("name", ""),
                        "msg_index": msg_index,
                    })
                    continue
                if bid in calls:
                    mismatches.append({
                        "kind": "duplicate_call",
                        "id": bid,
                        "msg_index": msg_index,
                    })
                    continue
                calls[bid] = {"name": block.get("name", ""), "msg_index": msg_index}
                call_order.append(bid)
            elif role == "user" and btype == "tool_result":
                rid = block.get("tool_use_id")
                if rid is None:
                    mismatches.append({
                        "kind": "missing_tool_use_id",
                        "msg_index": msg_index,
                    })
                    continue
                if rid in results:
                    mismatches.append({
                        "kind": "duplicate_result",
                        "tool_use_id": rid,
                        "msg_index": msg_index,
                    })
                    continue
                results[rid] = {"msg_index": msg_index}

    # 无任何工具调用 → 无需配对校验
    if not calls and not results and not mismatches:
        return CheckResult(
            check_type="turn_step_pairing",
            status="ok",
            detail="无工具调用（0 call / 0 result）",
        )

    # ── 检查 1：孤儿 call（有 call 无 result）──
    orphan_calls: list[dict] = []
    for bid in call_order:
        if bid not in results:
            orphan_calls.append({
                "kind": "orphan_call",
                "id": bid,
                "name": calls[bid]["name"],
                "msg_index": calls[bid]["msg_index"],
            })
    mismatches.extend(orphan_calls)

    # ── 检查 2：孤儿 result（有 result 无 call）──
    orphan_results: list[dict] = []
    for rid, rinfo in results.items():
        if rid not in calls:
            orphan_results.append({
                "kind": "orphan_result",
                "tool_use_id": rid,
                "msg_index": rinfo["msg_index"],
            })
    mismatches.extend(orphan_results)

    # ── 检查 4：顺序合法性（result 必须在 call 之后）──
    for rid, rinfo in results.items():
        cinfo = calls.get(rid)
        if cinfo is None:
            continue  # 已在孤儿 result 中报告
        if rinfo["msg_index"] < cinfo["msg_index"]:
            mismatches.append({
                "kind": "order_mismatch",
                "tool_use_id": rid,
                "call_msg_index": cinfo["msg_index"],
                "result_msg_index": rinfo["msg_index"],
            })

    if mismatches:
        kinds = sorted({m["kind"] for m in mismatches})
        detail = (
            f"{len(calls)} call / {len(results)} result: "
            f"{len(mismatches)} 处配对异常 "
            f"[{', '.join(kinds)}]"
        )
        return CheckResult(
            check_type="turn_step_pairing",
            status="mismatch",
            detail=detail,
            mismatches=mismatches,
        )
    return CheckResult(
        check_type="turn_step_pairing",
        status="ok",
        detail=(
            f"{len(calls)} call ↔ {len(results)} result 全部精确配对"
            f"（顺序合法）"
        ),
    )


# ── 当前回合工具调用守恒（0.9.2 · #582）──────────────────
#
# #582 的现场：单个用户回合里 86 次工具调用被压缩裁掉 80 次，剩下的 6 对仍
# 配对完整，于是 ``turn_step_pairing`` 给的是**假绿**（它只数剩余 messages 里
# 的 call/result 配对，看不见「已经消失的 80 次」）。0.9.2 用确定性**动作账本**
# （``context.compressor.build_in_turn_action_ledger``）逐条记录被裁的回合内调用，
# 并在这里加一道**独立**不变量：被裁的回合内调用必须在账本里有交代。
#
# 本校验**不改** ``turn_step_pairing`` 的原职责（它继续只看 messages 内的配对）。

#: 动作账本区块的稳定标记（必须在 system 提示里找到它）。
#: 唯一真源是 ``shepherd.context.compressor.ACTION_LEDGER_HEADER``；comparator 是
#: 纯函数模块，而 compressor 反向依赖本模块的 ``normalize_content``，所以这里只
#: 保留标题的稳定标记子串（不整段复写）；两者一致由单测钉住。
ACTION_LEDGER_MARKER = "本轮已执行动作 · Current-turn action ledger"

#: 历史摘要区块的稳定标记（用于判断「本次请求是否真的带着压缩产物」）。
#: 与 ``shepherd.core.loop._HISTORY_SUMMARY_HEADER`` 同一字面量。
HISTORY_SUMMARY_MARKER = "## 历史摘要 · History summary"

#: 校验 detail 里的两个 mismatch 标识（对外契约，勿改字面量）。
IN_TURN_DROPPED_KIND = "in_turn_tool_history_dropped"
IN_TURN_LEDGER_MISSING_KIND = "in_turn_ledger_missing"


def _batch_count(value: Any) -> int:
    """把批次计数归一成非负整数（缺列 / NULL / 脏值 ⇒ 0）· Non-negative int."""
    if value is None or isinstance(value, bool):
        return int(value) if isinstance(value, bool) else 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def check_in_turn_tool_accounting(
    compression_batches: list[dict[str, Any]] | None,
    *,
    system_prompt: str | None = None,
    current_compression_id: str | None = None,
) -> CheckResult:
    """当前回合工具调用守恒：被裁的回合内调用必须在动作账本里有交代。

    纯函数，不触碰 DB。判定（0.9.2 · #582 设计 §3.5）：

    1. 批次 ``dropped_tool_calls > 0`` 且 ``accounted_tool_calls < dropped_tool_calls``
       ⇒ ``mismatch``，mismatch kind / detail 标识 ``in_turn_tool_history_dropped``
       （回合内动作被裁却没进账本 = #582 的病根，不许再假绿）。**所有批次**（含
       旧 run 的旧批次）都照查计数守恒。
    2. **当前批次**有回合内丢弃、但本次请求的 system 提示里找不到动作账本区块
       标记（:data:`ACTION_LEDGER_MARKER`）⇒ ``mismatch``，标识
       ``in_turn_ledger_missing``。「当前批次」由 ``current_compression_id``
       （本次 run 的 ``ctx.compression`` 的 ``compression_id``）指定：账本只活在
       当前 run（设计 §9.3），只有**当前批次** ``dropped_tool_calls > 0`` 时才
       要求账本标记 —— 旧批次留在 ``compression_batches`` 里（跨 run 累积），
       拿它要求当前 run 的账本标记会在「run A 回合内压缩 + run B 纯历史压缩」
       时常驻误报（run B 的新批次 dropped=0，当前 run 根本没有账本）。
       ``current_compression_id=None``（调用方未声明当前批次，历史调用形态）⇒
       沿用「任一 in-turn 批次都算当前批次」的旧口径；``""``（本次 run 没有
       压缩批次）⇒ 不判账本缺失。判定同样要求该请求**确实带着压缩产物**
       （system 提示里有历史摘要区块或动作账本区块）；``system_prompt=None``
       （调用方没传）不判账本区块。
    3. ``dropped_tool_calls = 0`` 的纯历史批次、以及旧审计行（缺列 ⇒ 按 0）不新增
       告警 —— forward-compatible。
    """
    batches = [b for b in (compression_batches or []) if isinstance(b, dict)]
    in_turn: list[tuple[dict[str, Any], int, int]] = []
    for batch in batches:
        dropped = _batch_count(batch.get("dropped_tool_calls"))
        if dropped <= 0:
            continue  # 纯历史批次 / 旧审计行（缺列按 0）→ 不新增告警
        accounted = _batch_count(batch.get("accounted_tool_calls"))
        in_turn.append((batch, dropped, accounted))

    if not in_turn:
        return CheckResult(
            check_type="in_turn_tool_accounting",
            status="ok",
            detail=(
                f"无回合内工具调用被裁（{len(batches)} 个批次均为纯历史 / 缺列按 0）"
            ),
        )

    total_dropped = sum(d for _b, d, _a in in_turn)
    total_accounted = sum(a for _b, _d, a in in_turn)
    mismatches: list[dict[str, Any]] = []

    # ── 检查 1：计数守恒（被裁的回合内调用 ≤ 实际入账条目）──
    for batch, dropped, accounted in in_turn:
        if accounted < dropped:
            mismatches.append({
                "kind": IN_TURN_DROPPED_KIND,
                "compression_id": batch.get("compression_id", ""),
                "turn_range": batch.get("turn_range", ""),
                "dropped_tool_calls": dropped,
                "accounted_tool_calls": accounted,
                "missing": dropped - accounted,
            })

    # ── 检查 2：**当前批次**的账本区块必须出现在本次请求的 system 提示里 ──
    # 当前批次范围：明确给了 current_compression_id ⇒ 只认它；None（历史调用
    # 形态）⇒ 沿用旧口径（任一 in-turn 批次都算当前批次）。
    if current_compression_id is None:
        current_scope = list(in_turn)
    else:
        current_id = str(current_compression_id)
        current_scope = [
            item for item in in_turn
            if str(item[0].get("compression_id") or "") == current_id
        ]
    scope_dropped = sum(d for _b, d, _a in current_scope)
    scope_accounted = sum(a for _b, _d, a in current_scope)

    prompt = system_prompt or ""
    ledger_present = ACTION_LEDGER_MARKER in prompt
    compression_injected = ledger_present or (HISTORY_SUMMARY_MARKER in prompt)
    ledger_missing = False
    if (
        system_prompt is not None
        and not ledger_present
        and compression_injected
        and current_scope
    ):
        ledger_missing = True
        mismatches.append({
            "kind": IN_TURN_LEDGER_MISSING_KIND,
            "compression_id": str(
                current_scope[0][0].get("compression_id", "") or ""
            ),
            "dropped_tool_calls": scope_dropped,
            "accounted_tool_calls": scope_accounted,
            "batches": len(current_scope),
            "system_prompt_has_summary": HISTORY_SUMMARY_MARKER in prompt,
        })

    if mismatches:
        kinds = sorted({m["kind"] for m in mismatches})
        parts: list[str] = []
        if any(m["kind"] == IN_TURN_DROPPED_KIND for m in mismatches):
            parts.append(
                f"{IN_TURN_DROPPED_KIND}: 回合内被裁 {total_dropped} 次工具调用，"
                f"动作账本只交代 {total_accounted} 条"
            )
        if ledger_missing:
            parts.append(
                f"{IN_TURN_LEDGER_MISSING_KIND}: system 提示缺少动作账本区块标记"
                f"「{ACTION_LEDGER_MARKER}」（当前批次回合内被裁 {scope_dropped} 次）"
            )
        return CheckResult(
            check_type="in_turn_tool_accounting",
            status="mismatch",
            detail=f"{'；'.join(parts)} [{', '.join(kinds)}]",
            mismatches=mismatches,
        )

    return CheckResult(
        check_type="in_turn_tool_accounting",
        status="ok",
        detail=(
            f"回合内被裁 {total_dropped} 次工具调用全部入账"
            f"（accounted={total_accounted}，"
            f"{'账本区块可见' if ledger_present else '当前批次无需账本区块'}）"
        ),
    )


# ── 规则 C：反向完备性（可选）────────────────────────────

def check_rule_c(
    model_messages: list[dict[str, Any]],
    log_messages: list[dict[str, Any]],
    *,
    protected_recent_turns: int = 5,
) -> CheckResult:
    """保护区（最近 N 轮）内 is_compressed=0 的消息，模型请求必须存在。

    用于发现「模型看到的比日志少」（工具结果丢失 / 保护轮被误裁剪）。
    """
    protected = _split_last_turns(log_messages, protected_recent_turns)
    if not protected:
        return CheckResult(
            check_type="reverse_completeness",
            status="ok",
            detail="日志为空（新会话或 /new 后），无保护区校验",
        )

    model_keys = Counter()
    for msg in model_messages:
        if is_tool_chain_msg(msg):
            continue
        model_keys[fingerprint(msg)] += 1

    missing: list[dict] = []
    for lm in protected:
        if lm.get("is_compressed"):
            continue  # 已压缩的消息不要求存在
        key = fingerprint(lm)
        if model_keys.get(key, 0) > 0:
            model_keys[key] -= 1
        else:
            missing.append(lm)

    if missing:
        preview = "; ".join(
            f"{m.get('role')}: {normalize_content(m.get('content', ''))[:100]!r}"
            for m in missing[:3]
        )
        return CheckResult(
            check_type="reverse_completeness",
            status="mismatch",
            detail=(
                f"保护区（最近 {protected_recent_turns} 轮）内 "
                f"{len(missing)} 条消息在模型请求中缺失: {preview}"
            ),
            mismatches=missing[:10],
        )
    return CheckResult(
        check_type="reverse_completeness",
        status="ok",
        detail=(
            f"保护区 {len(protected)} 条消息全部在模型请求中"
        ),
    )


# ── 汇总入口 ─────────────────────────────────────────────

def run_all_checks(
    model_messages: list[dict[str, Any]],
    log_messages: list[dict[str, Any]],
    *,
    current_user_text: Optional[str] = None,
    compression_batches: Optional[list[dict[str, Any]]] = None,
    protected_recent_turns: int = 5,
    enable_rule_c: bool = True,
    enable_turn_step_pairing: bool = True,
    system_prompt: str | None = None,
    enable_in_turn_tool_accounting: bool = True,
    current_compression_id: str | None = None,
) -> list[CheckResult]:
    """运行规则 A + B（+ 可选 C / Turn-Step 配对 / 回合内动作账本守恒）。

    Args:
        system_prompt: 本次请求的 system 提示全文 —— 供
            :func:`check_in_turn_tool_accounting` 判定「动作账本区块是否可见」。
            必须传原文，不能只靠 ``summary_preview`` 的截断文本（设计 §3.5）。
        enable_in_turn_tool_accounting: 是否启用 0.9.2 · #582 的回合内工具调用
            守恒校验（默认开；与 ``turn_step_pairing`` 是两个独立职责）。
        current_compression_id: 本次 run 的当前压缩批次 id（``ctx.compression``
            的 ``compression_id``）—— 供 :func:`check_in_turn_tool_accounting`
            判定「是不是当前批次」；``None`` 表示调用方未声明（历史口径：任一
            in-turn 批次都算当前批次），``""`` 表示本次 run 没有压缩批次。
    """
    results = [
        check_rule_a(
            model_messages,
            log_messages,
            current_user_text=current_user_text,
        ),
        check_rule_b(
            model_messages,
            log_messages,
            compression_batches or [],
            current_user_text=current_user_text,
        ),
    ]
    if enable_rule_c:
        results.append(
            check_rule_c(
                model_messages,
                log_messages,
                protected_recent_turns=protected_recent_turns,
            )
        )
    if enable_turn_step_pairing:
        results.append(check_turn_step_pairing(model_messages))
    if enable_in_turn_tool_accounting:
        results.append(
            check_in_turn_tool_accounting(
                compression_batches or [],
                system_prompt=system_prompt,
                current_compression_id=current_compression_id,
            )
        )
    return results


def summarize(results: list[CheckResult]) -> tuple[str, str]:
    """汇总：返回 (status, detail)。任一 mismatch → mismatch。"""
    mismatches = [r for r in results if not r.is_ok]
    if mismatches:
        parts = [f"{r.check_type}={r.status}" for r in results]
        detail = " | ".join(
            f"{r.check_type}: {r.detail}" for r in mismatches
        )
        return "mismatch", f"[{', '.join(parts)}] {detail}"
    return "ok", " | ".join(f"{r.check_type}: ok" for r in results)
