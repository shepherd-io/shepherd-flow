"""工具调用摘要 · Tool-call digest —— 话题回复**不得只有最后结论**。

设计 §八「非本体消息的投递形态」（**本次补正**）:

    🔴 **必含「工具调用摘要」**

    - 话题回复**不得只有最后结论** ⚠️
    - ⇒ 必须**一并收束**：
      1. **工具调用摘要**（做了什么 / 查了什么 —— 精简清单，非逐条流水）
      2. **结论**
    - **理由**：人类若不看过程，**无法判断结论的可信度**
      （尤其「实读源码 / 实查库」这类**取证型**汇报）
    - **形态**：**精简列表**（工具名 ＋ 一句话做了什么）⇒ **不贴原始输出**
    - **边界**：仍属「概要」，不是完整日志 ⇒ 人类要细节 ⇒ **再展开**

为什么由**框架**收束（而不是让模型自己写）· Why the framework gathers it:

  「这一轮**实际调用了哪些工具**」是**事实**，不是文案 —— 与出站身份
  (:mod:`shepherd.gateway.outbound_identity`)、报表正文
  (:func:`shepherd.flow.avatar_handoff.build_summary`) 同一条纪律：
  **模型写的会漏、会变**。摘要的来源是
  :class:`~shepherd.tools.registry.ToolRegistry` 的**审计链**（真实发生的调用）
  ⇒ 人类凭它才能判断结论的可信度；模型自述的清单不具备这个性质。

形态 · Shape:

  一条话题回复 = 本体的**结论** + 框架**追加**在其后的摘要块。追加只加正文，
  不动其它任何东西：``kind`` / 卡片化 / 话题锚点（``card_topic``）/ 署名
  (``outbound_identity``) 全部与接线前一致；摘要是**末尾补充说明**，
  本体自己的话（含 ``✅`` 完成前缀）仍在最前面、逐字不变。

  每一条的**措辞**不在这里另写一套 —— 复用
  :meth:`shepherd.gateway.status.StatusReporter.tool_digest_line`
  ⇒ 摘要里的一行与运行期进度播报里的一行**逐字相同**（同一份事实，同一种说法）。

进程级寄存器（不是按参数一路透传）· Why a register:

  「这一轮本体调用了哪些工具」是**这一轮的事实**，不是某个调用点的局部知识：
  记录在工具执行处（registry），消费在投递层（delivery）—— 中间隔着核心循环。
  与 :mod:`shepherd.gateway.card_topic` / ``outbound_identity`` **同一形态**：
  **执行处置位 → 投递层只读**，模型改不了它。
  A1「单上下文单线程」（一个网关进程同时只处理一条入站）是这里成立的前提，
  不新造假设。

生命周期 · Lifecycle:

    begin()   ← 每个 agent run 的起点（:func:`shepherd.core.loop.agent_loop`）
      …本轮的工具调用逐条 note()…
    渲染 / 追加 ← 投递层（本轮的回复要进话题时）
    下一轮 begin() ⇒ 自然作废（**不需要**在投递后清 —— 清早了会丢掉「先记后投」
      之间的事实；不清也不会串味，因为下一轮的起点一定会重置）

失败语义 · Fail-soft but loud:

  开关关 / 未接线渲染器 / 拼装炸了 / 没有调用 ⇒ **原正文照发**。
  摘要层坏掉 = 少一段**补充说明**，绝不是「消息丢了」（与卡片化的回落链同一纪律）。
  但**不静默**：渲染器未接线这类「可发现的缺失」会打印一行（排错用）。

Design: docs/design/story-authority.md §八（非本体消息的投递形态 · 本次补正）
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ── 配置（默认值**只**写在 ``config_loader.DEFAULT_CONFIG``）────────────────
#: 开关路径。关掉 ⇒ 话题回复**逐字回到接线前**（只有结论，没有摘要块）。
CONFIG_FLAG = "gateway.non_self_card.tool_digest"

#: 摘要条**上限**（超出 ⇒ 只报总数 + 省略提示）—— 「精简列表」是硬要求：
#: 摘要是**概要**，不是完整日志（设计 §八「形态」「边界」两条）。
MAX_ITEMS = 12

#: 记录条**上限**（防病态工具循环把内存撑爆；超出的只计数不存）
MAX_TRACKED = 200

#: 单条参数预览上限（防「一句话」变成「一大段」—— 只截预览，不截结论）
MAX_ARG_CHARS = 80

#: 结果词表（**真源**）· Outcome vocabulary.
#:   ``ok``       正常执行完（成功 / 工具自己返回的业务错误都在内）
#:   ``failed``   执行抛异常（框架侧捕获的那一类）
#:   ``refused``  被工具策略拦下（汇总回合收窄）——**未执行**
#:   ``unknown``  工具名不存在（模型幻觉）——**未执行**
OUTCOME_OK = "ok"
OUTCOME_FAILED = "failed"
OUTCOME_REFUSED = "refused"
OUTCOME_UNKNOWN = "unknown"
OUTCOMES = (OUTCOME_OK, OUTCOME_FAILED, OUTCOME_REFUSED, OUTCOME_UNKNOWN)

#: 「渲染器未接线」的提醒只打一次（每轮都刷屏 = 噪音²）
_warned_no_renderer = False

# ── 进程级寄存器 · Process-level register ────────────────────────────────
#: ``[tool_name, args, outcome]``（**真实发生过的**调用，按发生顺序）
_records: list[list[Any]] = []
#: 超出 ``MAX_TRACKED`` 之后的条数（只计数，防内存无界）
_dropped = 0
#: 渲染器（由网关注入：拿得到 ⇒ 「一句话做了什么」；拿不到 ⇒ 只剩工具名）
_renderer: Optional[Any] = None
_lock = threading.Lock()


def set_renderer(renderer: Optional[Any]) -> None:
    """接线渲染器（与 ``set_*_sink`` 同一形态）· Wire the renderer.

    Args:
        renderer: 任何提供 ``tool_digest_line(tool_name, args) -> str`` 的对象
            （生产上是 :class:`~shepherd.gateway.status.StatusReporter`，
            文案与运行期进度播报**同源**）。``None`` ⇒ 摘除（只给工具名）。

    为什么是**注入**而不是自己去建一个报告器：语言 / 图标（``tool.label.*`` /
    ``TOOL_ICONS``）的真源在报告器那一侧，这里再抄一份就是第二条真源
    （与「文案不硬编码在代码里」同一条纪律）。
    """
    global _renderer
    with _lock:
        _renderer = renderer


def renderer() -> Optional[Any]:
    """当前渲染器（测试 / 排错用）· The wired renderer, if any."""
    with _lock:
        return _renderer


# ══════════════════════════════════════════════════════════════════════
# 记录 · Record（run 起点 begin，工具执行处 note）
# ══════════════════════════════════════════════════════════════════════

def begin() -> None:
    """**本轮开始** ⇒ 清空。

    🔴 不重置的后果是**串味**：上一轮的工具清单会挂到这一轮的回复上
       —— 那是最难查的一类 bug（与 ``outbound_identity`` 每轮重置同源）。
    """
    global _dropped
    with _lock:
        _records.clear()
        _dropped = 0


def clear() -> None:
    """清空（= 本轮事实作废）· Reset the register（与 :func:`begin` 同义）。"""
    begin()


def note(
    tool_name: str,
    args: Optional[dict] = None,
    *,
    outcome: str = OUTCOME_OK,
) -> None:
    """记一条工具调用 · Record one tool call.

    🔴 只在**确实发生过**的调用上记（= 审计链落痕的那一条）：
       - 正常执行 ⇒ ``OUTCOME_OK`` / ``OUTCOME_FAILED``
       - 被策略拦下 / 工具名不存在 ⇒ ``OUTCOME_REFUSED`` / ``OUTCOME_UNKNOWN``
         （**未执行**也要记 —— 「我想做但做不了」同样是过程事实，
          静默掉它等于让摘要替模型遮掩）
       而「只是被提议、没被采纳」的调用**不记**。

    Never raises: 摘要层是旁路，绝不影响工具执行 / 审计链。
    """
    global _dropped
    try:
        name = str(tool_name or "").strip()
        if not name:
            return
        value = outcome if outcome in OUTCOMES else OUTCOME_OK
        safe_args = args if isinstance(args, dict) else {}
        with _lock:
            if len(_records) >= MAX_TRACKED:
                _dropped += 1
                return
            _records.append([name, safe_args, value])
    except Exception as exc:  # noqa: BLE001 - 旁路绝不冒泡
        logger.debug("tool_digest: note failed (ignored): %s", exc)


def records() -> list[tuple[str, dict, str]]:
    """本轮已记的调用（快照）· Snapshot of this turn's tool calls."""
    with _lock:
        return [
            (str(item[0]), dict(item[1] or {}), str(item[2]))
            for item in _records
        ]


def total() -> int:
    """本轮调用**总数**（含超上限被丢弃的那些）· Total calls this turn."""
    with _lock:
        return len(_records) + _dropped


# ══════════════════════════════════════════════════════════════════════
# 开关 · Toggle
# ══════════════════════════════════════════════════════════════════════

def enabled(agent: str = "") -> bool:
    """摘要是否启用 · Is the tool-call digest enabled?（现读，不缓存）

    关掉 ⇒ 话题回复**逐字回到接线前**（只有结论）—— 与 ``topic_reply`` 同一条
    「可单独关，不必回退代码」的纪律。

    读取失败 ⇒ ``True``：默认值是**单一真源**（``DEFAULT_CONFIG``），
    「开关自己坏掉」不该静默地把设计要求的这一段去掉（另一种静默失败）。
    """
    try:
        from shepherd.config_loader import load_feature_flag

        return bool(load_feature_flag(CONFIG_FLAG, agent=agent or ""))
    except Exception as exc:  # noqa: BLE001 - 开关读取绝不拖垮投递
        logger.warning(
            "工具调用摘要开关读取失败（%s agent=%s）⇒ 按默认「开」处理: %s",
            CONFIG_FLAG, agent or "-", exc,
        )
        return True


# ══════════════════════════════════════════════════════════════════════
# 渲染 · Render（精简列表：工具名 ＋ 一句话做了什么）
# ══════════════════════════════════════════════════════════════════════

def _translator() -> Any:
    """取文案函数（``LocaleManager.t`` 同形）· Locale lookup.

    渲染器在 ⇒ 借它的 locales（语言与出站一致）；不在 ⇒ 用实例默认语言。
    """
    view = renderer()
    if view is not None:
        locales = getattr(view, "locales", None)
        if locales is not None and hasattr(locales, "t"):
            return locales.t
    from shepherd.locales import LocaleManager

    return LocaleManager().t


def _clip(text: str) -> str:
    """截断预览（只用于**参数预览**，不碰结论）· Clip one arg preview."""
    value = (text or "").strip()
    if len(value) <= MAX_ARG_CHARS:
        return value
    return value[: MAX_ARG_CHARS - 1] + "…"


def _key(args: dict) -> str:
    """参数的**归一化指纹**（同类合并用）· Canonical key for de-duplication.

    序列化失败（不可 JSON 化的对象）⇒ 退化成「无法归一」的随机性最小形态：
    返回空串 ⇒ 同一工具的空指纹会合并（宁可合并过度，也不因一个怪参数把
    整段摘要搞没）。
    """
    try:
        return json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001 - 归一失败 ⇒ 退化（不冒泡）
        return ""


def _one_call(tool_name: str, args: dict, t: Any) -> str:
    """「工具名 ＋ 一句话做了什么」· Tool name + what it did.

    渲染**复用报告器**（``tool_digest_line``）⇒ 与运行期进度行逐字相同；
    报告器没接线 ⇒ 退回工具名本身（宁缺细节，不编细节）。
    """
    view = renderer()
    if view is not None and hasattr(view, "tool_digest_line"):
        try:
            line = str(view.tool_digest_line(tool_name, args) or "").strip()
            if line:
                return line
        except Exception as exc:  # noqa: BLE001 - 渲染坏掉 ⇒ 只说工具名
            logger.debug("tool_digest: renderer failed for %s: %s", tool_name, exc)
    global _warned_no_renderer
    if not _warned_no_renderer:
        # 可发现的缺失（不是「静默地什么都不做」）：摘要只剩工具名，没有「做了什么」
        _warned_no_renderer = True
        print(
            "[tool-digest] ⚠️ 渲染器未接线 ⇒ 摘要只给工具名"
            "（「一句话做了什么」缺失；接线上 ``tool_digest.set_renderer``）",
            flush=True,
        )
    return tool_name


def render(*, agent: str = "") -> str:
    """渲染摘要块（空串 = 这一段不加）· Render the digest block.

    形态（设计 §八）:

        🧰 工具调用摘要（本轮 3 次调用）
        - 📖 读取: src/shepherd/gateway/delivery.py
        - 🔎 搜索: "card_topic"
        - ⛔ 追加写入: notes.md（未执行：被工具策略拦下）

    🔴 **同类合并**（同名同参 ⇒ ``×N``）：摘要是「做了什么 / 查了什么」，
       不是逐条流水（同一个文件读三遍只值一行）。
    🔴 **无调用也说话**：一行「本轮无工具调用（未取证）」—— 正是设计要人类
       看到的那种事实（「结论未经实查」），静默掉它等于让摘要失去意义。

    Returns:
        Markdown 片段；开关关 / 拼装失败 ⇒ ``""``。
    """
    if not enabled(agent):
        return ""
    try:
        t = _translator()
        word = t("tool_digest.word")
        items = records()
        if not items:
            return t("tool_digest.heading_none", word=word)
        # ── 同类合并（保持**首次出现**的顺序 —— 顺序本身就是过程）──
        grouped: dict[tuple[str, str], list[Any]] = {}
        for name, args, outcome in items:
            gkey = (name, _key(args))
            hit = grouped.get(gkey)
            if hit is None:
                grouped[gkey] = [name, args, [outcome], 1]
            else:
                hit[3] += 1
                if outcome not in hit[2]:
                    hit[2].append(outcome)
        entries = list(grouped.values())
        lines: list[str] = []
        shown = 0
        for name, args, _outcomes, count in entries[:MAX_ITEMS]:
            lines.append(_one_line(name, args, _outcomes, count, t))
            shown += count
        head = t("tool_digest.heading", word=word, count=total())
        body = "\n".join(lines)
        omitted = total() - shown
        if omitted > 0:
            body = f"{body}\n{t('tool_digest.omitted', count=omitted, limit=MAX_ITEMS)}"
        return f"{head}\n{body}"
    except Exception as exc:  # noqa: BLE001 - 渲染炸了 ⇒ 少一段补充说明，不丢消息
        logger.warning("tool_digest: render failed (digest skipped): %s", exc)
        print(f"[tool-digest] ⚠️ 摘要渲染失败（本次不加摘要）: {exc}", flush=True)
        return ""


def _one_line(name: str, args: dict, outcomes: list[str], count: int, t: Any) -> str:
    """一条摘要行（结果标记 + 措辞 + 重复次数）· One digest line."""
    line = _one_call(name, args, t)
    if OUTCOME_REFUSED in outcomes:
        line = t("tool_digest.item_refused", line=line)
    elif OUTCOME_UNKNOWN in outcomes:
        line = t("tool_digest.item_unknown", line=line)
    elif OUTCOME_FAILED in outcomes:
        line = t("tool_digest.item_failed", line=line)
    if count > 1:
        line = t("tool_digest.repeat", line=line, count=count)
    return t("tool_digest.item", line=line)


# ══════════════════════════════════════════════════════════════════════
# 追加 · Apply（投递层的唯一入口）
# ══════════════════════════════════════════════════════════════════════

def apply(content: str, *, agent: str = "") -> str:
    """把摘要块**追加**到话题回复正文末尾 · Append the digest to a topic reply.

    幂等：正文里**已经有**摘要（模型自己写了 / 同一段被追加两次）⇒ 原样返回
    （判据 = 摘要的**词**，与文案同源 ⇒ 换语言也成立）。

    Args:
        content: 话题回复正文（本体的结论）
        agent: 开关读取用的 profile（支持按本体灰度）

    Returns:
        追加后的正文；**任何**异常 / 开关关 / 摘要渲染不出 ⇒ **原正文**
        （绝不因补充说明把本体的话弄丢或弄坏）。
    """
    original = content or ""
    if not original.strip():
        return original
    try:
        if not enabled(agent):
            return original
        t = _translator()
        probe = t("tool_digest.word")
        if probe and probe in original:
            return original  # 幂等：已有摘要 ⇒ 不再追加
        block = render(agent=agent)
        if not block:
            return original
        return f"{original.rstrip()}\n\n{block}"
    except Exception as exc:  # noqa: BLE001 - 绝不因摘要层丢消息
        logger.warning("tool_digest: apply failed (content unchanged): %s", exc)
        return original
