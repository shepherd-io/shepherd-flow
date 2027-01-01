"""GatewayCore — 6-step message processing pipeline.

Ties together all gateway modules:
  ① Authenticate   (PlatformAdapter.verify_request)
  ② Extract        (message + user parsing)
  ③ Route          (shared / standalone dual mode — **before** any session)
  ④ Session        (per routed profile: TTL reuse, key = profile × user × chat)
  ⑤ Agent          (LLM reasoning via agent_loop/ContextBuilder)
  ⑥ Deliver        (DeliveryEngine with retry + per-session finalize)

Design: docs/design/gateway.md
Design: docs/design/message-reliability.md
Design: docs/design/ack-and-status.md
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
import unicodedata
import re
import uuid
from typing import Any, Callable, Optional

from shepherd.gateway.adapter_base import (
    PROCESSING_FAILURE,
    PROCESSING_SUCCESS,
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
)
from shepherd.gateway.router import AgentRouter
from shepherd.gateway.delivery import (
    DeliveryEngine,
    KIND_RESPONSE,
    KIND_TOOL_PROGRESS,
    detect_markdown as _detect_markdown,
)
from shepherd.gateway.markdown_compat import MarkdownCompat
from shepherd.gateway import chat_policy
from shepherd.gateway import group_topic
from shepherd.gateway import outbound_identity
from shepherd.gateway import turn_root_run as _turn_root_run
from shepherd.gateway.turn_journal import (
    TURN_JOURNAL_DDL,
    TurnJournal,
    format_interrupted_notice,
)
from shepherd import flute_closure
from shepherd import flute_target
from shepherd.gateway.status import (
    StatusReporter,
    NullStatusReporter,
    get_reporter,
    origin_is_agent,
)
from shepherd.origin import set_origin, resolve_origin, build_origin_injection
from shepherd import rollout as rollout_flags

logger = logging.getLogger(__name__)

# 24-hour session TTL (seconds) — was 30 min
SESSION_TTL = 24 * 60 * 60

# Interrupted-session recovery window (seconds). After a gateway restart we
# recover the previous session — but only if it's younger than this. Older
# unsealed sessions are treated as stale (should have been sealed) and a new
# session is opened instead. 48h gives a generous margin over the 24h TTL.
INTERRUPTED_MAX_AGE = 48 * 60 * 60

# ── Session 封存原因 · Sealing reasons (docs/design/session-and-memory.md) ──
END_REASON_TTL = "ttl"
END_REASON_TOKEN = "token"
END_REASON_MANUAL_NEW = "manual_new"
END_REASON_STORY_SWITCH = "story_switch"
END_REASON_MODEL_SUGGESTED = "model_suggested"
#: 会话**作用域键变更**（群话题从「按人」改成「按项目 × 话题」）⇒ 旧会话就地封存。
#: 「可读不可续」：历史消息一条不删，只是不再被解析命中（见 docs/design/session-and-memory.md §2.1.2）。
#: Session scope changed (group topic key gains the project dimension): the old
#: session is sealed, never deleted — readable by id, no longer reusable.
END_REASON_SCOPE_CHANGE = "scope_change"

# 继承 root 的封存原因（自然延续）；其余为「主动割裂」→ 开新 root
# Reasons that inherit the root (natural continuation). All others start a new root.
_INHERIT_ROOT_REASONS = frozenset(
    {None, "", END_REASON_TTL, END_REASON_TOKEN}
)
_NEW_ROOT_REASONS = frozenset(
    {END_REASON_MANUAL_NEW, END_REASON_STORY_SWITCH, END_REASON_MODEL_SUGGESTED}
)


# ── 运行时表 · Runtime self-heal DDL ────────────────────────────────────────
#: 消息去重台账的 DDL —— 运行时自愈，与 ``migrations-runtime/033_seen_message_ids.sql``
#: 同形（去注释/空白后逐句比较，`tests/test_runtime_seen_message_ids_schema.py` 守护）。
#:
#: 为什么必须是**启动期**建表：``gateway/run_feishu.py`` 在**模块导入时**就把整张表
#: 读进内存（``_dedup_load_from_db``），那一刻早于「首次处理消息」，晚于
#: ``create_gateway`` → ``SessionManager.ensure_schema()``。表原先全仓没有 DDL ⇒
#: 首启即 ``no such table``，重启后的去重持久化整层静默失效。
_SEEN_MESSAGE_IDS_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS seen_message_ids (
        message_id  TEXT NOT NULL,
        platform    TEXT NOT NULL DEFAULT 'feishu',
        seen_at     REAL NOT NULL,
        PRIMARY KEY (message_id, platform)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_seen_at ON seen_message_ids(seen_at)",
)

# ── Markdown detection ──
# Auto-select msg_type "markdown" (post+md) vs "text" based on content.
# 🔴 形态判定已**下沉到投递层**（shepherd.gateway.delivery.resolve_msg_type /
# detect_markdown，规范 design-message-visual-tiers-v1.0 §四）。此处保留同名
# 别名：正则与判定行为**逐字不变**（Agent 回复正文路径零回归），既有引用照旧可用。


# ── ✅ 完成前缀（v1.2：工具代码层是唯一注入来源；v1.3：首字符为符号即跳过）──
# 不通过任何系统提示要求模型自加 ✅（模型来源 + 工具来源 = 双打勾）。
# 注入点幂等去重兜底模型自发前缀。
#
# v1.3 泛化规则：回复开头只要已有任何表情/图形符号（Unicode 类别 So =
# Symbol, other），就认定模型自带视觉标记，不再追加 ✅。一条规则替代原先
# 的六变体穷举（_DONE_MARK_RE），并顺带修掉「⚠️ 流程验证失败…」被补 ✅
# 的语义矛盾。中文/字母/数字不受影响；数学与键盘符号（+ = ^ ~ 属 Sm/Sk，
# 非 So）也不算表情，仍会正常补 ✅。


def _leading_visual_mark(text: str) -> tuple[str, str]:
    """拆出开头的表情/图形符号串（含 VS16 / ZWJ），返回 ``(符号, 余下)``."""
    t = text.lstrip()
    i = 0
    while i < len(t):
        ch = t[i]
        if unicodedata.category(ch) == "So" or ch in ("\ufe0f", "\u200d"):
            i += 1
            continue
        break
    return t[:i], t[i:]


#: 行首语法（必须顶格才生效）：标题 / 引用 / 列表 / 围栏 / 表格
_BLOCK_START_RE = re.compile(r"^(#{1,6}\s|>\s?|[-*+]\s|\d{1,3}\.\s|```|\|)")

#: 能把 ✅ **塞进行内**的块级前缀（标题 / 引用 / 列表）—— 保留顶格语法，
#: 又不用让 ✅ 单独占一行（用户口径：`## ✅ 标题` 比 `✅` 独占一行自然）。
_BLOCK_INLINE_PREFIX_RE = re.compile(
    r"^(#{1,6}\s+|(?:>\s*)+|[-*+]\s+|\d{1,3}\.\s+)"
)


def _inject_mark_into_block(text: str, mark: str) -> str | None:
    """把 ``mark`` 塞到第一行块级前缀右侧（``## 标题`` → ``## ✅ 标题``）.

    围栏代码 / 表格不能塞（会破坏结构）⇒ 返回 ``None``，由调用方改用独占行。
    """
    line, sep, rest = text.partition("\n")
    match = _BLOCK_INLINE_PREFIX_RE.match(line)
    if not match:
        return None
    prefix = match.group(1)
    body = line[len(prefix):].strip()
    # 前缀与 ✅ 两侧都**归一到恰好一个空格**：原文 `##  标题` / `## ✅  标题`
    # 里的多余空格不保留（用户口径：右侧空格太多）。
    prefix = prefix.rstrip()
    existing, tail = _leading_visual_mark(body)
    if existing:
        # 已经带表情（含上一轮注入的 ✅）⇒ 只归一化空格，不重复加
        body = tail.strip()
        line_out = f"{prefix} {existing} {body}".rstrip() if body else f"{prefix} {existing}"
    else:
        line_out = f"{prefix} {mark} {body}".rstrip() if body else f"{prefix} {mark}"
    return line_out + sep + rest


def _ensure_done_prefix(text: str) -> str:
    """幂等加 ✅，并保证**行首语法仍然顶格**（标题/列表/引用）。

    为什么不能只加空格：
        ``## 标题`` / ``- 条目`` / ``> 引用`` 是**块级语法**，解析器只认行首。
        ``✅ ## 标题`` 无论中间有没有空格，都不是行首 ⇒ 渲染成纯文本。

    为什么也不让 ✅ 独占一行：
        ``✅`` 单独一行在视觉上很突兀。优先把 ✅ 塞到块级前缀右侧
        （``## ✅ 标题`` / ``- ✅ 条目`` / ``> ✅ 引用``），语法顶格、观感自然。
        只有围栏代码块和表格塞不进去，才退回独占一行。

    规则：
        - 开头已有表情 ⇒ 不再追加；紧跟块级语法 ⇒ 塞到前缀右侧；
        - 开头没有表情 ⇒ 块级语法同上，行内语法/纯文本用 ``✅ ``；
        - 已是正确形态 ⇒ 原样返回（幂等）。
    """
    if not text:
        return text
    mark, rest = _leading_visual_mark(text)
    body = rest.lstrip()
    if mark:
        if not rest:
            return text
        injected = _inject_mark_into_block(body, mark)
        if injected is not None:
            return injected
        if _BLOCK_START_RE.match(body):
            # 围栏 / 表格：塞进去会破坏结构，只能独占一行
            return f"{mark}\n\n{body}"
        if rest[0].isspace():
            if rest[0] == " ":
                # 空格归一：`✅  内容` ⇒ `✅ 内容`（不碰换行）
                return f"{mark} {rest.lstrip(' ')}"
            return text
        return f"{mark} {rest}"
    injected = _inject_mark_into_block(body, "✅")
    if injected is not None:
        return injected
    if _BLOCK_START_RE.match(body):
        return f"✅\n\n{body}"
    return "✅ " + body


def _coerce_outcome(value: Any, *, from_loop: bool = False) -> Any:
    """把 agent_fn 的返回值归一成 :class:`RunOutcome` · Normalise an agent result.

    🔴 **只用于「返回值不是 RunOutcome」的路径**：默认装配路径
    （``core.loop.agent_loop_outcome``）本来就返回 ``RunOutcome``，不经过这里。

    两个来源，优先级从高到低：

    1. ``from_loop=True`` 时读 :func:`shepherd.core.loop.current_outcome` ——
       真实 loop 刚跑完、结局存在**当前上下文**（ContextVar）里，读它不串台。
       只在「取到的结局正文 == 这个字符串」时才采信：注入的替身返回的正文
       与上一轮真实 run 的正文不一致，就不会误取陈旧结局。
    2. 都没有 ⇒ 按模块级 ``last_interrupt_reason()`` / ``last_exit_reason()``
       还原 —— **旧签名兼容通道**（测试替身 / 定制执行体会 patch 它们）。
       未知取值一律归一到 ``completed``：宁可当正常收尾，也不给一条正常回复盖错信封。

    设计：docs/design/core-loop.md §十一「轮次预算与异常出口」。
    """
    from shepherd.core.loop import (
        EXIT_COMPLETED,
        EXIT_CONTEXT_OVERFLOW,
        EXIT_EMPTY_CONTENT,
        EXIT_INTERRUPTED,
        EXIT_MAX_TURNS_EXHAUSTED,
        EXIT_TOOL_LOOP_REPEATED,
        RunOutcome,
        current_outcome,
        last_exit_reason,
        last_interrupt_reason,
    )

    if isinstance(value, RunOutcome):
        return value
    text = "" if value is None else str(value)
    if from_loop:
        _ctx_outcome = current_outcome()
        if _ctx_outcome is not None and _ctx_outcome.text == text:
            return _ctx_outcome
    _interrupt = last_interrupt_reason()
    if _interrupt:
        return RunOutcome(
            text=text, exit_reason=EXIT_INTERRUPTED, interrupted_reason=_interrupt,
        )
    _known = {
        EXIT_COMPLETED,
        EXIT_CONTEXT_OVERFLOW,
        EXIT_EMPTY_CONTENT,
        EXIT_INTERRUPTED,
        EXIT_MAX_TURNS_EXHAUSTED,
        EXIT_TOOL_LOOP_REPEATED,
    }
    _reason = last_exit_reason()
    return RunOutcome(
        text=text,
        exit_reason=_reason if _reason in _known else EXIT_COMPLETED,
    )


def _outcome_text(value: Any) -> str:
    """取结局正文 —— 兼容「把 ``_run_agent`` 替身成返回裸字符串」的旧桩。
    Text of a run outcome, tolerating legacy stubs that return a bare string.

    为什么需要它：``_run_agent`` 在测试里常被整体替换（``core._run_agent = fake``），
    替身只返回字符串。投递层若直接 ``_outcome.text`` 会炸成
    ``'str' object has no attribute 'text'`` —— 那是**替身的形状**，不是真实契约，
    不该让整条消息投不出去。
    """
    if value is None:
        return ""
    return str(getattr(value, "text", value))


def _is_agent_error_text(text: str) -> bool:
    """Agent 异常 fallback 判定：异常回复不加 ✅（错误消息带打勾是语义错误）。"""
    t = (text or "").lstrip()
    return t.startswith("(Agent error:") or t.startswith("(Agent retry error:")


#: 失败回合写入会话历史的**规范化标记**（GitHub #555 P2）· Normalized history marker.
#:
#: 原始 ``(Agent error: …)`` 文本**不再**进 ``messages``：那段原始异常带着 provider
#: 的 JSON、不是给模型看的对话，回灌下一轮只会给它一个「错误文本当回答」的样本，
#: 还会跟着压缩 / 摘要一路传下去。标记是短的、稳定的，且保留 ``(Agent error:`` 前缀
#: ⇒ :func:`_is_agent_error_text` 的既有判据（不补 ✅ / 不再发回落）对它照旧成立
#: —— 库里**存量**的原始错误行（#555 之前落库的）读出来也映射成它（见
#: :meth:`SessionManager.load_messages`）。
AGENT_ERROR_HISTORY_MARKER = "(Agent error: turn aborted; details were not kept)"


def _assistant_history_text(result: dict[str, Any]) -> str:
    """本轮 assistant 消息的**落库正文**（GitHub #555 P2）.

    正常回复 ⇒ 原文；异常回落文本 / 提示已由 status 层送达（``response`` 为空）
    ⇒ 规范化标记（:data:`AGENT_ERROR_HISTORY_MARKER`）。
    """
    text = str(result.get("response") or "")
    if text and not _is_agent_error_text(text):
        return text
    return AGENT_ERROR_HISTORY_MARKER


def _extract_flute_story_id(msg) -> str | None:
    """Extract story_id from a Flute InboundMessage's raw_payload.

    Flute messages carry ``story_id`` in the raw payload (stored by the
    Flute server from the original ``send_flute`` call).  This helper
    surfaces it so the Gateway can inject it into the Agent context,
    ensuring ``kanban_create`` calls include the story_id for traceability.

    🔴 **两个位置都要认**（本卡缺陷 3 · 唤醒路径丢锚点）：
    牧笛帧经 ``run_feishu._on_flute_message`` **桥成飞书形态**后再进管线
    （``chat_id = "flute:…"`` + 顶层 ``_flute_original``）—— 那时 ``story_id``
    在 ``_flute_original`` **里面**，顶层没有。此前只读顶层 ⇒
    桥接入站一律取不到 story_id ⇒ 三处连锁失效：

      ① 注入给智能体的 Story 上下文缺失（执行方只能从正文猜脉络 / 猜 Flow）
      ② ``story_session_bindings``（``scope='flute'`` + ``flute_conv_id``）从未落行
      ③ 具现唤醒拿不到 story_id ⇒ ``avatar_handoff.metadata.anchor.story_id`` 全空

    Returns:
        The story_id string, or ``None`` if not present / not a Flute message.
    """
    raw = getattr(msg, 'raw_payload', None)
    if not raw or not isinstance(raw, dict):
        return None
    # Only Flute messages carry story_id in raw_payload
    pid = raw.get('story_id', '')
    if not (pid and isinstance(pid, str) and pid.strip()):
        # 桥接形态（飞书形态 + 顶层 `_flute_original`）：信封在里层
        orig = raw.get('_flute_original')
        pid = orig.get('story_id', '') if isinstance(orig, dict) else ''
    if pid and isinstance(pid, str) and pid.strip():
        return pid.strip()
    return None


# ── 牧笛 request 吸入 · Flute request intake ─────────────────────
# 建 Story 的**唯一条件**：入站类型 = request（request 语义上就是开新会话）。
# 回复类类型（deliver/done/feedback/reply/answer）一律绑到**既有** Story，绝不新建 ——
# 否则「交付消息被当成新需求 → 建 Story → 又交付」会无限膨胀。
_REQUEST_INTAKE_TYPE = "request"
_REPLY_TYPES = ("deliver", "done", "feedback", "reply", "answer")


#: 牧笛通道在网关里的 chat_id 前缀（``run_feishu._on_flute_message`` 桥接时加：
#: ``chat_id = f"flute:{inbound_msg.chat_id}"``）。用途见 ``_adapter_owns_channel``：
#: 桥接进来的牧笛帧自报 ``platform="feishu"``，只能靠载荷 / 这个前缀认出它的真实平台。
_FLUTE_CHAT_PREFIX = "flute:"


def _flute_original(msg) -> dict:
    """Flute 入站消息的原始负载（``_flute_original``），非 Flute 消息返回 {}。"""
    raw = getattr(msg, "raw_payload", None)
    if not isinstance(raw, dict):
        return {}
    orig = raw.get("_flute_original")
    return orig if isinstance(orig, dict) else {}


def _flute_msg_type(msg) -> str:
    orig = _flute_original(msg)
    if orig:
        return str(orig.get("type") or orig.get("msg_type") or "")
    raw = getattr(msg, "raw_payload", None) or {}
    return str(raw.get("type") or raw.get("msg_type") or "") if isinstance(raw, dict) else ""


def _flute_conv_id(msg, orig: dict | None = None) -> str:
    """状态机会话号（legacy 字段优先）—— 统一的 `conversation_id`（`cv_…`）不是它。

    统一 WS 帧（Flute 9cdb747+）的 ``conversation_id`` 是统一会话号，状态机会话号
    在 ``legacy_conversation_id``（`flute_target.state_conversation_id` 是唯一读口）；
    旧帧只有 ``conversation_id`` ⇒ 原样退回。这里取的用途（Story 触发去重 / 绑定、
    会话风暴熔断、唤醒 / 回注锚点）全部是状态机 / 协议键，统一号不适用。
    """
    orig = orig if orig is not None else _flute_original(msg)
    raw = getattr(msg, "raw_payload", None)
    raw = raw if isinstance(raw, dict) else {}
    return (
        flute_target.state_conversation_id(orig)
        or flute_target.state_conversation_id(raw)
    )


def _inbound_platform(msg) -> str:
    """入站**真实**平台 · True platform of an inbound message.

    **认载荷，不认「谁解析的它」**：牧笛帧经 ``run_feishu._on_flute_message``
    桥接成飞书形态后再交给 ``FeishuAdapter.extract_message`` 解析，因此
    ``InboundMessage.platform`` 恒为 ``"feishu"``（解析者自报）—— 拿它判通道归属
    会把牧笛通道判成「本层拥有」⇒ 拿牧笛 channel id 当飞书 ``receive_id``::

        HTTP 400 / code=230001 ext=invalid receive_id    ← 2026-09-20 事故 / 07:38 复发

    判据（与 :func:`_inbound_channel` 同源 —— 载荷是真源）：

    - 带 ``_flute_original`` 载荷 / ``chat_id`` 带 ``flute:`` 前缀 ⇒ ``"flute"``
    - 否则取 ``msg.platform``；**非字符串**（测试替身 / 异常对象）⇒ ``""`` = 判不出

    返回 ``""`` 表示「判不出平台」⇒ 调用方一律 fail-open（照旧投，绝不因判据故障丢正文）。
    """
    if _flute_original(msg):
        return "flute"
    chat_id = getattr(msg, "chat_id", "") or ""
    if isinstance(chat_id, str) and chat_id.startswith(_FLUTE_CHAT_PREFIX):
        return "flute"
    platform = getattr(msg, "platform", "") or ""
    return platform if isinstance(platform, str) else ""


def _inbound_is_a2a(msg) -> bool:
    """这条入站是不是 **A2A 回合**（对端是另一个智能体）· Is this inbound A2A?

    issue #107 的**唯一**闸门判据（跨平台回落 / CoT / memory-gate feedback 共用；
    不按调用点各写一套）：

    - 入站**真实平台** :func:`_inbound_platform` 为 ``"flute"`` ⇒ 牧笛总线
      （agent-to-agent）来的消息。验收 ③：即使帧里的 ``origin`` 不以 ``flute:``
      开头，也不得把 agent-response 改道给人类（角度取自入站平台/对端，不只靠
      ``origin`` 字符串）；
    - 或 ``origin`` 命中 A2A 角度 :func:`shepherd.gateway.status.origin_is_agent`
      （与 ``run_feishu._flute_origin_is_agent`` 同一个轴 / 同一个实现）。

    判据故障 ⇒ ``False``（保持接线前行为：绝不因探针故障拦掉人类入站）。
    """
    try:
        if _inbound_platform(msg) == "flute":
            return True
        origin = _flute_original(msg).get("origin", "")
        if not origin:
            raw = getattr(msg, "raw_payload", None)
            if isinstance(raw, dict):
                origin = raw.get("origin", "")
        return origin_is_agent(str(origin or ""))
    except Exception:  # noqa: BLE001 - 判据故障按非 A2A 处理
        return False


# ── 跨平台回落：来源标记 · Cross-platform fallback: source mark ─────────────
# docs/design/gateway.md §8.2：非本适配器平台的入站（如牧笛 → 飞书网关）不再「只跳过」，
# 而是**回落到该 profile 的飞书 home channel**（人类看得见的那个聊天）。回落
# 正文必须**自带来源标记** —— 否则人类收到一条无头消息，不知道它从哪儿来的。
#
# ⚠️ 与出站身份前缀（docs/design/gateway.md §8.1「本体名·N号」）是**两件事**，都要有：
#   · 身份前缀 = **发送者身份**（这一条是哪一号在说）—— 投递层唯一生成，不动正文；
#   · 来源标记 = **来源平台 / 对端**（这一条从哪儿来）—— 正文首行，本模块生成。
# 两者顺序（实测）：身份前缀自成一行在最上，来源标记紧随其后，正文逐字不变。
_FALLBACK_MARK = "📨 来自"

#: 平台 → 人类看得懂的名字（回落来源标记用；未知平台照抄平台名）
_PLATFORM_LABELS = {
    "flute": "牧笛",
    "feishu": "飞书",
    "wechat": "微信",
    "cli": "CLI",
}


def _flute_peer(msg) -> str:
    """牧笛对端的 agent_id（回落来源标记用）· Flute peer agent id.

    牧笛帧由 ``flute_adapter`` **原样**放进 ``raw_payload``（``sender`` 字段），
    桥接成飞书形态后在顶层 ``_flute_original`` 里仍是同一份 ⇒ 两处都认。
    ``user_id`` 是最后兜底（``flute_adapter.extract_user`` 用同一个字段）。
    """
    orig = _flute_original(msg)
    for key in ("sender", "from", "agent_id"):
        val = orig.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    uid = getattr(msg, "user_id", "")
    return uid.strip() if isinstance(uid, str) else ""


def _fallback_source_mark(msg) -> str:
    """回落正文的来源标记 · Source banner for a fallback message.

    ``📨 来自牧笛（来自 shepherd:example-agent）`` —— 平台名 + 对端 agent_id；
    对端判不出来时退化为 ``📨 来自牧笛``（标记本身绝不因缺字段而消失）。
    """
    src = _inbound_platform(msg) or "?"
    label = _PLATFORM_LABELS.get(src, src)
    peer = _flute_peer(msg)
    if peer:
        return f"{_FALLBACK_MARK}{label}（来自 {peer}）"
    return f"{_FALLBACK_MARK}{label}"


# ── 入站属于哪条通道 · Which channel does this inbound belong to ─────────
# 依据：设计文档「具现线程模型」§二（**两条平行通道，不交叉**）
#      + v1.6 §二（长期具现 vs 一次性具现）+ v1.9 §三 **D2**（C4 接线收窄）。
#
# 网关是**多平台**的，而两个平台恰好各占一条通道：
#   · 牧笛入站（另一只智能体发来的 request/task/…）→ **系统调度通道**：系统有调度权
#   · 其余（飞书人类 / CLI / 测试 mock）        → **人类通道**：系统**无权**调度
# ⇒ 人类通道**不产生具现**（本体无号），这不是一句约定，而是「唤醒源封闭取值」
#   的直接后果（术语表 §7：``thread | cron | delegation | flute``，人类不在其中）。

def _inbound_channel(msg) -> str:
    """入站属于哪条通道（``human`` | ``system``）· Classify the inbound channel.

    **双信号**，与 :func:`_inbound_platform` **同源**（同一个事实的两次判读，
    不许各写一套）：牧笛帧经 ``run_feishu.py::_on_flute_message`` 桥接成飞书
    形态进入管线时**同时**落下两样东西 —— ``_flute_original`` 载荷 **和**
    ``chat_id = f"flute:{...}"``。只认载荷就会漏掉「载荷丢了、前缀还在」那一条
    （卡片 t_xxxxxxxx F3 实测：投递层靠前缀认得出是牧笛，通道层却判成 ``human``）。

    信号（任一命中 ⇒ ``system``）:

    - 带 ``_flute_original`` 载荷
    - ``chat_id`` 以 ``flute:`` 开头（:data:`_FLUTE_CHAT_PREFIX`）
    - ``msg.platform`` 明确是 ``flute``（适配器直连、未经桥接时的自报）

    ── 方向纪律 · Which way to fall when it cannot be told ─────────────

    两层判据的「判不出」方向**天然相反**，这不是两套口径，而是两条判据的
    代价不一样 —— 两边都必须把方向写死，**不许默默 fail-open**：

    - :func:`_inbound_platform`（**投递层**）：「判不出」⇒ **fail-open**，
      照旧投递 —— **绝不因判据故障丢正文**（丢内容比投错更贵）。
    - 本函数（**权限层**）：「判不出」⇒ **fail-closed**，按 ``system`` 处理
      + 告警。判成 ``human`` 等于把「人类通道 = 本体」这条身份送出去
      （``may_create_story`` 对本体**放行**创建权）⇒ 一条丢了载荷的牧笛帧
      就拿到了创建权。宁可错当系统调度（多记一个分身、多一次署名），
      也不降级成 ``human`` 去放行创建权。

    ⇒ 取值只有三种走向：两信号命中 ⇒ ``system``；**判不出**（没有可用平台
      字段）⇒ ``system`` + 告警；只有平台字段**明确**指向人类侧（飞书 / CLI …）
      才判 ``human``。
    """
    from shepherd.flow import avatar_lifecycle as avatar_lifecycle

    if _flute_original(msg):
        return avatar_lifecycle.CHANNEL_SYSTEM
    chat_id = getattr(msg, "chat_id", "") or ""
    if isinstance(chat_id, str) and chat_id.startswith(_FLUTE_CHAT_PREFIX):
        # 第二信号：载荷丢了也认得出（与 ``_inbound_platform`` 逐字同源）
        return avatar_lifecycle.CHANNEL_SYSTEM
    platform = getattr(msg, "platform", "") or ""
    if isinstance(platform, str) and platform.strip():
        if platform.strip().lower() == "flute":
            return avatar_lifecycle.CHANNEL_SYSTEM
        return avatar_lifecycle.CHANNEL_HUMAN
    # 判不出 ⇒ 保守分支（fail-closed）：按 system + 告警，绝不降级成 human
    logger.warning(
        "GatewayCore: 入站通道判不出（无 _flute_original 载荷 / chat_id 无 flute: "
        "前缀 / platform=%r 不可用）⇒ 保守按 system 处理 · unclassifiable inbound "
        "treated as system (fail-closed: never grant host identity by default)",
        platform,
    )
    return avatar_lifecycle.CHANNEL_SYSTEM


def _system_waker(msg) -> str:
    """该入站的**唤醒源**；人类通道返回空串 = **不唤醒** · Waker for a system inbound.

    返回空串意味着：入站所属通道**不在管理范围**（:func:`~shepherd.flow.
    avatar_lifecycle.is_managed_channel` 为 False）⇒ 不记 incarnation、
    不占额度、不入队、不发号 —— 「本体无号」的执行形态。
    """
    from shepherd.flow import avatar_lifecycle as avatar_lifecycle

    if not avatar_lifecycle.is_managed_channel(_inbound_channel(msg)):
        return ""
    from shepherd.flow import avatar_wake as avatar_wake

    # 目前网关侧唯一的系统唤醒源 = 牧笛（跨体系协作）。新增通道在此登记。
    return avatar_wake.WAKER_FLUTE


def _lookup_story_for_conversation(sender: str, conversation_id: str) -> str:
    """回复类类型 → 绑到既有 Story（按 request 的触发键反查；找不到返回空串）。"""
    if not (sender and conversation_id):
        return ""
    try:
        from shepherd.flow import db as flow_db
        from shepherd.flow import trigger as story_trigger

        story = flow_db.find_issue_by_trigger(
            story_trigger.flute_request_dedup_key(sender, conversation_id)
        )
    except Exception as exc:  # noqa: BLE001 - 反查失败 → 不注入（不阻断消息处理）
        logger.debug("GatewayCore: flute request story lookup failed: %s", exc)
        return ""
    return getattr(story, "id", "") or ""


async def _flute_request_intake(msg) -> str:
    """入站 ``request`` → 走统一触发源建 Story，返回注入到用户消息的提示。

    - 仅 ``request`` 触发（回复类类型绝不新建 Story）
    - 幂等：同一 ``conversation_id`` 重复 request 只建一条 Story（重连补发场景）
    - 多候选 flow：处于「等待 flow 选择」显式状态，**该状态本身交付出去**
      （否则就是「卡住但不说话」），同时告诉智能体不要自行臆造流程名
    """
    orig = _flute_original(msg)
    if not orig or _flute_msg_type(msg) != _REQUEST_INTAKE_TYPE:
        return ""
    try:
        from shepherd.flow import trigger as story_trigger
    except Exception as exc:  # noqa: BLE001 - 触发源不可用 → 不拦截消息处理
        logger.warning("GatewayCore: story trigger unavailable for request: %s", exc)
        return ""

    sender = str(orig.get("sender") or getattr(msg, "user_id", "") or "")
    conv_id = _flute_conv_id(msg, orig)
    content = getattr(msg, "content", "") or ""
    # 🔴 F1② 顺手收账（卡片 t_xxxxxxxx）：入站 ``request`` 是「本体收口型 Story」的
    #    天然节拍点 —— 每次新 request 落地**之前**，把本本体名下**待收口超时**的
    #    Story 归档（不留永久 open）。sweep 只扫**自己名下**、永不阻断本条处理。
    try:
        from shepherd.flow import issue_owner as issue_owner

        issue_owner.expire_awaiting_closure(owner=issue_owner.current_actor().host)
    except Exception as exc:  # noqa: BLE001 - 收账坏掉不得连累本条 request
        logger.warning("GatewayCore: awaiting-closure sweep failed: %s", exc)
    try:
        result = story_trigger.trigger_issue(story_trigger.IssueTrigger(
            source_type=story_trigger.SOURCE_FLUTE_REQUEST,
            title=content,
            content=content,
            source_ref=story_trigger.flute_conv_ref(sender, conv_id),
            reply_channel="flute",
            dedup=True,
        ))
    except Exception as exc:  # noqa: BLE001 - 建 Story 失败 → 记日志，消息照常处理
        logger.warning("GatewayCore: trigger_issue failed for flute request: %s", exc)
        return ""

    if not result.created:
        # 幂等命中：同一会话重复投递 → 不重复建、不重复执行
        return (
            f"[📋 需求已建 Story · duplicate request] story_id={result.story_id}\n"
            "同一会话的重复需求投递：**不要重复建 Story，也不要重复执行**；"
            f"如需继续请沿用 story_id=\"{result.story_id}\"。\n\n"
        )

    prompt = story_trigger.build_request_intake_prompt(result, title=content.strip()[:50])

    if result.pending_flow_selection:
        # 「等待 flow 选择」是显式状态 → 交付出去（请求输入），不自己挑一个
        try:
            from shepherd.flow import delivery as story_delivery

            await story_delivery.deliver(story_delivery.flow_pending_delivery(
                result.story,
                result.candidates,
                asker=f"flute:{sender}",
                target=f"flute:{sender}" if sender else "",
            ))
        except Exception as exc:  # noqa: BLE001 - 交付失败不阻断（注入里仍带候选）
            logger.warning("GatewayCore: flow-pending delivery failed: %s", exc)
        prompt += "\n\n" + story_trigger.format_flow_pending_question(result.candidates)
    return prompt + "\n\n"


def _lookup_story_title(story_id: str) -> str:
    """Query flow.db to get the story title for display in Agent context.

    Returns empty string on any failure — injection falls back to story_id.
    """
    try:
        import sqlite3

        from shepherd.paths import get_flow_db_path

        db = sqlite3.connect(get_flow_db_path())
        row = db.execute(
            "SELECT title FROM issues WHERE id = ?", (story_id,)
        ).fetchone()
        db.close()
        if row and row[0]:
            return row[0]
    except Exception:
        pass
    return ""


def _lookup_story_flow(story_id: str) -> str:
    """``(flow, flow_status)`` → 一行可注入的「当前 Flow」文本 · Current flow.

    本卡缺陷 2：**「现在走哪条 flow」不该由任务正文承担声明职责** ——
    执行方此前只能从消息正文字里行间猜（正文里甚至一个 flow 名都没有），
    猜不到就反问对端（问题 4 的权限倒挂）。

    口径（`issues` 表**已有**这两列，无需新数据）：
      - ``flow_status='bound'``     ⇒ ``coding-flow（bound）``
      - 未绑定（``''`` / ``unbound``）⇒ ``未绑定``（如实说，不猜一个）
      - Story 查不到 / 读库失败      ⇒ 空串（不注入，绝不臆造流程名）

    与 :func:`_lookup_story_title` **同一处读法**（flow.db，只读、失败静默回落）：
    注入层坏掉不得阻断消息处理。
    """
    try:
        import sqlite3

        from shepherd.paths import get_flow_db_path

        db = sqlite3.connect(get_flow_db_path())
        row = db.execute(
            "SELECT flow, flow_status FROM issues WHERE id = ?", (story_id,)
        ).fetchone()
        db.close()
    except Exception:
        return ""
    if not row:
        return ""
    flow = str(row[0] or "").strip()
    status = str(row[1] or "").strip()
    if not flow:
        return f"未绑定（flow_status={status or '空'}）"
    return f"{flow}（flow_status={status or '未标'}）"


def _sender_fields(msg: Any, user: Any = None) -> dict[str, str]:
    """一条入站的**发言人三列**（迁移 030）· Sender columns for one inbound.

    ``sender_id`` 缺失 ⇒ 回落统一用户键（``msg.user_id``）；``sender_name`` 缺失 ⇒
    回落平台用户显示名；``sender_type`` 缺失 ⇒ ``user``。共享会话里模型靠它认人，
    所以**能填就填满**，填不出来时宁可留 id 也不留空。
    """
    sender_id = str(getattr(msg, "sender_id", "") or "")
    sender_name = str(getattr(msg, "sender_name", "") or "")
    sender_type = str(getattr(msg, "sender_type", "") or "")
    if not sender_id:
        sender_id = str(getattr(msg, "user_id", "") or "")
    if not sender_name and user is not None:
        sender_name = str(getattr(user, "display_name", "") or "")
    if not sender_name and sender_id:
        # 群消息事件通常不带 name ⇒ 查同步侧沉淀的群成员缓存（只读、失败即空）。
        chat_id = str(getattr(msg, "chat_id", "") or "")
        if chat_id:
            try:
                from .topic_sync import get_member_name

                sender_name = get_member_name(chat_id, sender_id) or ""
            except Exception:  # noqa: BLE001 - 姓名是展示层，不阻断入库
                sender_name = ""
    return {
        "sender_id": sender_id,
        "sender_name": sender_name,
        "sender_type": sender_type or "user",
        # 跨应用稳定的人：飞书入口是 uid（union_id 强 claim）；未识别时
        # identity.user_id 回落 open_id，此时与 sender_id 相同，也不失真。
        "sender_uid": str(getattr(msg, "user_id", "") or ""),
    }


def _with_speaker(message: dict) -> dict:
    """给历史消息补**发言人前缀**（只用于多人共享的群话题会话）.

    共享会话不再按人拆开 ⇒ 模型看到的是一段混着多个人的对话。不加前缀，
    模型会把 A 的话当成 B 说的（"上下文可见" ≠ "身份可辨"）。
    assistant 行（智能体自己的回复）不加：那是本体的声音，不是某个成员。
    """
    if (message.get("role") or "") == "assistant":
        return message
    who = str(message.get("sender_name") or "").strip()
    sid = str(message.get("sender_uid") or message.get("sender_id") or "").strip()
    # 名字给人读，ID 给模型核对（同名不同人 / 改昵称都靠它）—— 两个都给。
    if who and sid and sid != who:
        who = f"{who} · {sid}"
    elif not who:
        who = sid
    if not who:
        return message
    out = dict(message)
    out["content"] = f"【{who}】{message.get('content') or ''}"
    return out


def _final_text_already_sent(chat_id: str, response: str = "", envelope: str = "") -> bool:
    """本回合 ``send_message`` 是否已成功发到这个 chat（GitHub #358）.

    final 文本投递前的**唯一判据**：同一 human 回合里模型既调 ``send_message`` 成功
    发到当前 chat、又产出 final assistant text ⇒ 同一 chat 会连发两条近似回复。
    已发过 ⇒ 抑制 final 文本投递（正文仍留在 ``result["response"]`` 供落库 / 台账）。

    🔴 **异常出口（预算耗尽 / 中断 / agent 异常）不抑制**：那些正文不是「重复的
    回答」，是诊断信息（「跑到一半被切断」必须让人看得见，口径同 ⑥ 的「异常出口
    不加 ✅」）。判据收在这里而不是调用点，免得两处各判一遍。

    真源 = 工具层的回合记录（``tools.send_message.round_feishu_outbound_sent``）——
    网关不另建「本轮发过哪些 chat」的表：写点只有一处（``_feishu_send_id`` 发送
    成功之后），读也只在这里。判据层故障 ⇒ 不抑制（照常投递）：抑制错了会丢模型
    正文，宁可多投一条也不吞答案。
    """
    if envelope or _is_agent_error_text(response):
        return False
    try:
        from shepherd.tools.send_message import round_feishu_outbound_sent

        return bool(round_feishu_outbound_sent(chat_id))
    except Exception as exc:  # noqa: BLE001 - 判据层故障 ⇒ 不抑制
        logger.debug("GatewayCore: final-text suppression probe failed: %s", exc)
        return False


# ═══════════════════════════════════════════════════════
# SessionManager
# ═══════════════════════════════════════════════════════

class SessionManager:
    """Session lifecycle manager with TTL-based reuse + SQLite persistence.

    Sessions are keyed by ``user_id + chat_id``.  Within *ttl* seconds
    of the last activity, the same session is reused.  Otherwise a new
    session is created and the old one is eligible for sealing.

    When *db_path* is provided, sessions and messages are persisted to
    the ``sessions`` / ``messages`` tables in the SQLite database.
    When *db_path* is ``None``, operates in pure in-memory mode
    (backward compatible).

    Sealing (via ``maybe_end``) triggers memory impression when the
    session ends — either explicitly, after TTL expiry, or when token
    usage exceeds 80% of the context budget.

    Args:
        ttl: Session reuse window in seconds (default 1800 = 30 min).
        token_threshold: Fraction of context budget that triggers
            auto-seal (default 0.80).
        db_path: Path to runtime.db for session persistence.  ``None`` = memory-only.
    """

    def __init__(
        self,
        ttl: int = SESSION_TTL,
        token_threshold: float = 0.80,
        db_path: Optional[str] = None,
    ):
        self.ttl = ttl
        self.token_threshold = token_threshold
        self.db_path: Optional[str] = (
            os.path.expanduser(db_path) if db_path else None
        )
        # In-memory session cache: {user_id:chat_id → _SessionRecord}
        self._sessions: dict[str, _SessionRecord] = {}

        # ── Session 血缘状态 · Lineage state (root_session_id v1.2) ──
        # 显式「下一次开新会话 → 新 root」请求（manual_new / story_switch / model_suggested）。
        # user_id → reason。get_or_create 创建新会话时消费；无待处理请求时按最近封存会话继承。
        self._new_root_request: dict[str, str] = {}
        # 内存模式下最近封存会话的 root（TTL/token 自然延续用）。DB 模式下以 DB 查询为准。
        self._last_sealed_root: dict[str, str] = {}

        self._ensure_binding_table()

    # ── DB helpers ──────────────────────────────

    def _db_connect(self) -> sqlite3.Connection:
        """Open a connection to runtime.db (for sessions/messages)."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    # ── 身份级粘性会话 · Identity-sticky session ─────────────
    #
    # 同一个人在飞书 / 网页 / 桌面说的是同一段对话：会话按 (profile, user_id)
    # 绑死，不受 30 分钟 TTL 与进程边界影响。
    # ⚠️ 2026-11-25 起键里**带 profile**：飞书入口的身份键从 open_id 改成跨应用
    #    统一的 uid 后，所有智能体看到同一个 user_id ⇒ 只按 user_id 绑定必然串号
    #    （新建的智能体读到默认智能体的会话）。profile = 哪个智能体，chat = 哪个对话。

    @staticmethod
    def _cache_key(
        profile_id: str, user_id: str, chat_id: str, topic_id: str = ""
    ) -> str:
        """热缓存键：智能体 + 身份 + 对话 + **话题**（四维缺一即串号）。

        ``topic_id`` 是群聊话题（私聊恒为空 ⇒ 键与接线前逐字相同）。
        话题必须进键：群聊里两个人各开一个话题，是本轮要区隔的**不同对话**；
        只按 (智能体, 身份, 对话) 缓存 ⇒ A 话题的上下文被 B 话题读到（串线）。
        """
        base = f"{profile_id}:{user_id}:{chat_id}"
        return f"{base}:{topic_id}" if topic_id else base

    #: session_bindings 现行结构：联合主键 = 智能体 + 身份 + **语境**
    #:
    #: ⚠️ 2026-11-25（会话作用域改造（二））起键里**带 chat_type**：绑定的目的是**跨通道**
    #:    连续（飞书 ↔ 网页 ↔ 桌面），不是跨**语境**连续。私聊和群聊是不同受众
    #:    —— 把群里的话题粘进一对一私聊是**隐私问题**，比丢粘性严重得多。
    #:    ``chat_type`` 恰好是「跨通道稳定、跨语境不同」的那一维；``chat_id``
    #:    不能进主键（同一个人的飞书 DM 和网页会话 chat_id 不同，进主键就
    #:    杀掉跨通道连续性）。
    _BINDINGS_DDL = """CREATE TABLE IF NOT EXISTS session_bindings (
                    profile_id TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL,
                    chat_type TEXT NOT NULL DEFAULT 'dm',
                    session_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                    PRIMARY KEY (profile_id, user_id, chat_type)
                )"""

    #: 群聊**话题**绑定（第四维）· Per-topic sticky bindings.
    #:
    #: 为什么**另起一张表**而不是给 ``session_bindings`` 加列改主键：
    #:   · SQLite 改不了主键 ⇒ 老表只能「DROP + 重建」。上一代换主键时存量行
    #:     **只能作废**（旧结构缺维度，回填等于把串号固化成合法串号）；
    #:     这次不必付这个代价 —— 话题是**新增维度**，私聊/无话题的绑定本来就该
    #:     保持原样，另起一张表可以做到「老数据一个字节都不动」。
    #:   · 回滚成本：老代码只读写 ``session_bindings``，完全看不见这张表；
    #:     回滚时它只是一张没人读的孤儿表（可 DROP，也可留着）。
    #:     ⇒ 这就是本卡要求的「幂等迁移 / 可降级，不丢历史会话」。
    _TOPIC_BINDINGS_DDL = """CREATE TABLE IF NOT EXISTS session_topic_bindings (
                    profile_id TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL,
                    chat_type TEXT NOT NULL DEFAULT 'group',
                    topic_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                    PRIMARY KEY (profile_id, user_id, chat_type, topic_id)
                )"""

    #: 群话题**项目域**绑定（第五维）· Project-scoped group-topic bindings.
    #:
    #: 会话键 = `profile × project × topic`（**不含 user**）：群话题是**多人共享**
    #: 的一段对话，谁在说话由 `messages.sender_*` 逐条记录，而不是靠把人拆进不同会话。
    #: 为什么另起一张表：老表 `session_bindings` / `session_topic_bindings` 的主键里带
    #: `user_id`，共享会话放不进去；改主键只能 DROP + 重建（老数据作废）。
    #: 新表 ⇒ 老库一个字节不动，回滚时它只是没人读的孤儿表（可 DROP，也可留着）。
    #: 为什么**必须**有 project：共享上下文跨人可见，需要一个命名空间界定「哪一群人 /
    #: 哪个项目」；未绑定项目 ⇒ 解析拿不到项目 ⇒ 回落现有键（per-user），
    #: 见 `docs/design/project-binding.md` §七 C3。
    _SHARED_BINDINGS_DDL = """CREATE TABLE IF NOT EXISTS session_shared_bindings (
                    profile_id TEXT NOT NULL DEFAULT '',
                    project_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL DEFAULT '',
                    topic_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                    PRIMARY KEY (profile_id, project_id, topic_id)
                )"""

    #: 话题 → 群 的**唯一**归属 · One topic belongs to exactly one chat.
    #:
    #: 一致性校验表：同一个 `topic_id` 出现在**另一个**群里 = 键冲突（话题是会话边界，
    #: 串群就等于让 A 群读到 B 群的对话）⇒ 拒绝并告警，不建会话、不进模型。
    _TOPIC_CHAT_BINDING_DDL = """CREATE TABLE IF NOT EXISTS topic_chat_binding (
                    topic_id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL,
                    bound_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
                )"""

    #: `messages` 的发言人列（迁移 030）· Sender columns on messages.
    #:
    #: 共享会话**必须**逐条记发言人：会话不再按人拆开，模型只能从这里知道「谁说的」。
    #: `sender_id` = 平台侧 id（飞书 `open_id`，与工具层 `human:<open_id>` 同源）；
    #: `sender_type` = `user` / `bot` / `app`（飞书语义）；`sender_name` 能取到才填。
    _MESSAGE_SENDER_COLUMNS: tuple[tuple[str, str], ...] = (
        ("sender_id", "TEXT NOT NULL DEFAULT ''"),
        ("sender_name", "TEXT NOT NULL DEFAULT ''"),
        ("sender_type", "TEXT NOT NULL DEFAULT ''"),
        # 统一身份 uid（迁移 032）：open_id 是**应用级**的，同一个人在不同
        # 智能体下 open_id 不同；uid（union_id 强 claim）才是跨应用稳定的人。
        # 三列并存 ⇒ 名字给人看、open_id 给接口用、uid 给跨智能体认人用。
        ("sender_uid", "TEXT NOT NULL DEFAULT ''"),
    )

    def _ensure_binding_table(self) -> None:
        """幂等建表 / 换表：``session_bindings`` 主键 = ``(profile_id, user_id, chat_type)``。

        SQLite 改不了主键 ⇒ 老表重建。存量行**一律作废**：旧结构里没有智能体
        维度（更没有语境维度），归属哪个 profile / 哪个语境无从判断，回填默认值
        等于把「串号」固化成「合法的串号」。作废条数写日志（运维需要知道丢了多少条）。
        """
        if not self.db_path:
            return
        with self._db_connect() as conn:
            has_sessions = self._ensure_session_scope_columns(conn)
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(session_bindings)")]
            # 两代旧结构都要换：只有 user_id（首代）/ 有 profile 但无 chat_type（二代）
            needs_rebuild = bool(cols) and (
                "profile_id" not in cols or "chat_type" not in cols
            )
            if not cols:
                conn.execute(self._BINDINGS_DDL)
            elif needs_rebuild:
                dropped = conn.execute(
                    "SELECT COUNT(*) AS n FROM session_bindings"
                ).fetchone()["n"]
                conn.execute("DROP TABLE session_bindings")
                conn.execute(self._BINDINGS_DDL)
                logger.warning(
                    "SessionManager: session_bindings 换主键为 "
                    "(profile_id, user_id, chat_type) —— 作废存量绑定 %d 条"
                    "（旧行缺智能体/语境维度，无法归属，不回填）",
                    dropped,
                )
            # 空 profile + 0 消息 + 未封存 = 旧版本启动路径「先建会话 → 路由 →
            # 回填」没回填成功留下的空壳（每次启动一行）。路由前移后新代码不再
            # 产生这种行；这里清的是历史残留。删掉不损失任何内容；
            # 有消息的空 profile 会话保留（路由失败但消息已存，需要人看）。
            if has_sessions:
                cur = conn.execute(
                    "DELETE FROM sessions WHERE profile_id = '' "
                    "AND COALESCE(message_count, 0) = 0 AND ended_at IS NULL "
                    "AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.session_id = sessions.id)"
                )
                if cur.rowcount:
                    logger.info(
                        "SessionManager: 清理 %d 条空 profile 残留会话（0 消息、未封存）",
                        cur.rowcount,
                    )
            # 群聊话题绑定（新增维度，幂等；老数据不受影响）
            conn.execute(self._TOPIC_BINDINGS_DDL)
            # 群话题 × 项目（共享会话）+ 话题归属校验（迁移 030；同样只加表）
            conn.execute(self._SHARED_BINDINGS_DDL)
            conn.execute(self._TOPIC_CHAT_BINDING_DDL)
            # 发言人列：共享会话只能靠它回答「谁说的」
            self._ensure_message_sender_columns(conn)
            conn.commit()

    def _ensure_message_sender_columns(self, conn: sqlite3.Connection) -> bool:
        """``messages`` 补发言人列（迁移 030）。幂等；表不存在 ⇒ 什么都不做。

        Returns:
            ``messages`` 表在本库是否存在（调用方据此判断能不能写这几列）。
        """
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
        if not cols:
            return False
        for name, ddl in self._MESSAGE_SENDER_COLUMNS:
            if name not in cols:
                conn.execute(f"ALTER TABLE messages ADD COLUMN {name} {ddl}")
        return True

    def _ensure_session_scope_columns(self, conn: sqlite3.Connection) -> bool:
        """``sessions`` 的会话作用域列（迁移 027）：``chat_id`` + 三列复合索引。

        幂等：列已在 ⇒ 跳过；表还不存在（本库没跑过建表迁移）⇒ 什么都不做，
        交给 :meth:`ensure_schema` 的 ``CREATE TABLE`` 一次带齐。

        Returns:
            ``sessions`` 表在本库是否存在（调用方据此决定能不能做数据清理）。
        """
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}
        if not cols:
            return False
        if "chat_id" not in cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN chat_id TEXT DEFAULT ''")
        # 话题列（迁移 · 群聊止损）：老库补列，存量行取默认 '' = 「无话题」——
        # DM 与既有单话题群聊因此**照旧命中**（口径与接线前逐字一致）。
        if "topic_id" not in cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN topic_id TEXT DEFAULT ''")
        # 项目域（迁移 030）：群话题共享会话的键维度；老行取默认 '' = 「无项目」
        # ⇒ 现有键的查询（`project_id = ''` 不参与）逐字不变。
        if "project_id" not in cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN project_id TEXT DEFAULT ''")
        # 世代（迁移 030）：同一作用域下第几段会话。旧会话「可读不可续」靠它数账：
        # 封存只置 ended_at，世代递增让「这是第几段」可查；老行默认 1。
        if "generation" not in cols:
            conn.execute(
                "ALTER TABLE sessions ADD COLUMN generation INTEGER NOT NULL DEFAULT 1"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_scope "
            "ON sessions(profile_id, user_id, chat_id, updated_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_topic_scope "
            "ON sessions(profile_id, user_id, chat_id, topic_id, updated_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_project_scope "
            "ON sessions(profile_id, project_id, topic_id, updated_at)"
        )
        return True

    def bound_session(
        self, user_id: str, profile_id: str = "", chat_type: str = ""
    ) -> str:
        """该身份当前粘住的会话 id（没有 → 空串）。只读查询。

        ``profile_id`` 为空 = 「不限智能体，取最近更新的那条」（网页聊天历史只按
        身份查，不知道 profile）。空 profile 的绑定行**读不回来**（本查询与
        :meth:`_bound_session` 都要求 profile 非空）；网关的路由前路径也不再
        建会话、不写这种行。

        ``chat_type`` 为空 = 「不限语境，取最近更新的那条」；给定时按语境取
        （同一个人的私聊 / 群聊各有一段绑定，互不覆盖）。
        """
        if profile_id:
            return self._bound_session(profile_id, user_id, chat_type) or ""
        if not self.db_path:
            return ""
        sql = (
            "SELECT session_id FROM session_bindings "
            "WHERE user_id = ? AND profile_id <> ''"
        )
        params: list[Any] = [user_id]
        if chat_type:
            sql += " AND chat_type = ?"
            params.append(chat_type)
        sql += " ORDER BY updated_at DESC LIMIT 1"
        with self._db_connect() as conn:
            row = conn.execute(sql, tuple(params)).fetchone()
        return row["session_id"] if row else ""

    def _bound_session(
        self, profile_id: str, user_id: str, chat_type: str
    ) -> Optional[str]:
        """``(profile_id, user_id, chat_type)`` 的粘性会话。**空 profile 一律不命中**。

        空 profile 的入站发生在路由之前：它只知道「谁」，不知道「哪个智能体」。
        允许它命中就是「谁先建谁占坑」—— 新智能体会读到默认智能体的会话。
        ``chat_type`` 缺省空串只用于「不限语境」的只读查询（见 :meth:`bound_session`）。
        """
        if not self.db_path or not profile_id:
            return None
        sql = (
            "SELECT session_id FROM session_bindings "
            "WHERE profile_id = ? AND user_id = ?"
        )
        params: list[Any] = [profile_id, user_id]
        if chat_type:
            sql += " AND chat_type = ?"
            params.append(chat_type)
        with self._db_connect() as conn:
            row = conn.execute(sql, tuple(params)).fetchone()
        return row["session_id"] if row else None

    def _bind_session(
        self, profile_id: str, user_id: str, session_id: str, chat_type: str = "dm"
    ) -> None:
        """写粘性绑定（智能体 + 身份 + 语境）。

        ``chat_type`` 缺省 ``'dm'`` 只为兼容不传语境的调用方（网关内所有调用点
        都显式传 ``msg.chat_type``）。空 profile 的行照写但永远读不回来 ——
        网关正常路径（路由前移后）不会再产生这种行。
        """
        if not self.db_path:
            return
        with self._db_connect() as conn:
            conn.execute(
                "INSERT INTO session_bindings"
                "(profile_id, user_id, chat_type, session_id, updated_at) "
                "VALUES (?,?,?,?,datetime('now','localtime')) "
                "ON CONFLICT(profile_id, user_id, chat_type) DO UPDATE SET "
                "session_id=excluded.session_id, updated_at=excluded.updated_at",
                (profile_id, user_id, chat_type or "dm", session_id),
            )

    def _unbind_session(self, user_id: str, session_id: str) -> None:
        """摘绑定（身份 + 会话）。``session_id`` 全局唯一 ⇒ 不必带 profile。"""
        if not self.db_path:
            return
        with self._db_connect() as conn:
            conn.execute(
                "DELETE FROM session_bindings WHERE user_id = ? AND session_id = ?",
                (user_id, session_id),
            )
            # 话题绑定一并摘（封存一段会话就必须让它从**所有**维度上消失，
            # 否则下一次解析会命中一段已结束的会话 —— 与上面同一条纪律）
            try:
                conn.execute(
                    "DELETE FROM session_topic_bindings "
                    "WHERE user_id = ? AND session_id = ?",
                    (user_id, session_id),
                )
            except sqlite3.OperationalError:
                # 话题表还没建（极老库 / 外部工具备份恢复）⇒ 无可摘，不是错误
                logger.debug("SessionManager: session_topic_bindings absent; skip")
            # 共享绑定（项目域群话题）按**会话**摘：共享会话不带 user 维度
            try:
                conn.execute(
                    "DELETE FROM session_shared_bindings WHERE session_id = ?",
                    (session_id,),
                )
            except sqlite3.OperationalError:
                logger.debug("SessionManager: session_shared_bindings absent; skip")

    # ── 群聊话题绑定 · Per-topic sticky bindings ──────────────────
    # 与 `session_bindings` 同一语义、多一维 topic_id。私聊/无话题的入站**不**写
    # 这张表（走了它就等于把「无话题」当成一个话题，与老口径分叉）。

    def _bound_topic_session(
        self, profile_id: str, user_id: str, chat_type: str, topic_id: str
    ) -> Optional[str]:
        """``(智能体, 身份, 语境, 话题)`` 的粘性会话（没有 → ``None``）."""
        if not self.db_path or not profile_id or not topic_id:
            return None
        with self._db_connect() as conn:
            row = conn.execute(
                "SELECT session_id FROM session_topic_bindings "
                "WHERE profile_id = ? AND user_id = ? AND chat_type = ? "
                "AND topic_id = ?",
                (profile_id, user_id, chat_type or "group", topic_id),
            ).fetchone()
        return row["session_id"] if row else None

    def _bind_topic_session(
        self,
        profile_id: str,
        user_id: str,
        session_id: str,
        chat_type: str = "group",
        topic_id: str = "",
    ) -> None:
        """写话题绑定（智能体 + 身份 + 语境 + 话题 → 会话）."""
        if not self.db_path or not topic_id:
            return
        with self._db_connect() as conn:
            conn.execute(
                "INSERT INTO session_topic_bindings"
                "(profile_id, user_id, chat_type, topic_id, session_id, updated_at) "
                "VALUES (?,?,?,?,?,datetime('now','localtime')) "
                "ON CONFLICT(profile_id, user_id, chat_type, topic_id) DO UPDATE SET "
                "session_id=excluded.session_id, updated_at=excluded.updated_at",
                (profile_id, user_id, chat_type or "group", topic_id, session_id),
            )

    # ── 绑定读写统一出口（按有无话题选表）· Bind/unbind dispatch ─────

    def _read_binding(
        self, profile_id: str, user_id: str, chat_type: str, topic_id: str = ""
    ) -> Optional[str]:
        """读绑定：有话题 ⇒ 话题表；无话题 ⇒ 原表（**私聊口径逐字不变**）."""
        if topic_id:
            return self._bound_topic_session(profile_id, user_id, chat_type, topic_id)
        return self._bound_session(profile_id, user_id, chat_type)

    def _write_binding(
        self,
        profile_id: str,
        user_id: str,
        session_id: str,
        chat_type: str = "dm",
        topic_id: str = "",
    ) -> None:
        """写绑定：有话题 ⇒ 话题表；无话题 ⇒ 原表."""
        if topic_id:
            self._bind_topic_session(
                profile_id, user_id, session_id, chat_type, topic_id
            )
            return
        self._bind_session(profile_id, user_id, session_id, chat_type)

    # ── 群话题 × 项目（多人共享会话）· Project-scoped topic bindings ──────
    #
    # 键 = `profile × project × topic`（**不含 user**）。共享的是**上下文的可见性**，
    # 不是「把所有人当成一个人」：每句话的发言人在 `messages.sender_*` 上，
    # 模型读历史时靠它分辨谁在说话（见 `_process_for_profile`）。

    @staticmethod
    def _shared_cache_key(profile_id: str, project_id: str, topic_id: str) -> str:
        """共享会话的热缓存键（前缀 ``shared:`` 与既有键空间隔开，一眼可辨）."""
        return f"shared:{profile_id}:{project_id}:{topic_id}"

    def resolve_project(self, chat_id: str) -> str:
        """``chat_id → project_id``（**本库**的 ``project_groups``）；未绑定/失败 ⇒ ``''``.

        ⚠️ 为什么不直接调 ``gateway.project_binding.resolve``：那个模块解析的是
        ``paths.get_runtime_db_path()``（进程级路径），而会话表在 ``SessionManager.db_path``
        上。两者在网关里是同一个文件，但在测试 / 多实例 / repair 副本里**可以不同** ——
        「会话按 A 库、项目按 B 库」会解析出不属于本库的项目。所以这里只读**本库**。
        """
        cid = str(chat_id or "").strip()
        if not cid or not self.db_path:
            return ""
        try:
            with self._db_connect() as conn:
                row = conn.execute(
                    "SELECT project_id FROM project_groups WHERE chat_id = ?", (cid,)
                ).fetchone()
        except sqlite3.Error:
            # 表不存在 / 库损坏 = 未绑定（正常状态），绝不因它把群消息打死
            return ""
        return str(row["project_id"] or "").strip() if row else ""

    def ensure_topic_chat(self, topic_id: str, chat_id: str) -> bool:
        """话题 → 群 一致性校验（首次登记）。返回 ``False`` = **同一话题属于别的群**.

        为什么不静默接受：话题是会话边界，键里没有 chat_id（chat 由本表反查）。
        同一个 ``topic_id`` 出现在两个群里 = 两边会争用同一段会话 ⇒ 串群。
        拒绝是**唯一安全**动作：调用方（网关管线）应当**不建会话、不进模型**并告警。

        基础设施失败（表缺 / 库损坏）⇒ 放行并 warning：那是「校验做不了」，
        不是「校验不通过」—— 拿一个坏库把所有群消息拦死，代价远大于一次串群风险。
        """
        tid = str(topic_id or "").strip()
        cid = str(chat_id or "").strip()
        if not tid or not cid or not self.db_path:
            return True
        try:
            with self._db_connect() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO topic_chat_binding (topic_id, chat_id) "
                    "VALUES (?, ?)",
                    (tid, cid),
                )
                row = conn.execute(
                    "SELECT chat_id FROM topic_chat_binding WHERE topic_id = ?", (tid,)
                ).fetchone()
                conn.commit()
        except sqlite3.Error as exc:
            logger.warning(
                "SessionManager: topic_chat_binding 校验失败（放行，不拦消息）: %s", exc
            )
            return True
        owner = str(row["chat_id"] or "") if row else cid
        if owner != cid:
            logger.warning(
                "SessionManager: 话题归属冲突 —— topic=%s 已属于 chat=%s，"
                "本条来自 chat=%s ⇒ 拒绝处理（跨群串线）",
                tid, owner, cid,
            )
            return False
        return True

    def _bound_shared_session(
        self, profile_id: str, project_id: str, topic_id: str
    ) -> Optional[str]:
        """``(智能体, 项目, 话题)`` 的粘性会话（没有 → ``None``）."""
        if not self.db_path or not profile_id or not project_id or not topic_id:
            return None
        try:
            with self._db_connect() as conn:
                row = conn.execute(
                    "SELECT session_id FROM session_shared_bindings "
                    "WHERE profile_id = ? AND project_id = ? AND topic_id = ?",
                    (profile_id, project_id, topic_id),
                ).fetchone()
        except sqlite3.Error:
            return None
        return row["session_id"] if row else None

    def _bind_shared_session(
        self,
        profile_id: str,
        project_id: str,
        chat_id: str,
        topic_id: str,
        session_id: str,
    ) -> None:
        """写共享绑定（智能体 + 项目 + 话题 → 会话）."""
        if not self.db_path or not profile_id or not project_id or not topic_id:
            return
        with self._db_connect() as conn:
            conn.execute(
                "INSERT INTO session_shared_bindings"
                "(profile_id, project_id, chat_id, topic_id, session_id, updated_at) "
                "VALUES (?,?,?,?,?,datetime('now','localtime')) "
                "ON CONFLICT(profile_id, project_id, topic_id) DO UPDATE SET "
                "chat_id=excluded.chat_id, session_id=excluded.session_id, "
                "updated_at=excluded.updated_at",
                (profile_id, project_id, chat_id or "", topic_id, session_id),
            )

    def _unbind_shared_session(self, session_id: str) -> None:
        """按会话摘共享绑定（``session_id`` 全局唯一 ⇒ 不必带 profile）."""
        if not self.db_path:
            return
        with self._db_connect() as conn:
            try:
                conn.execute(
                    "DELETE FROM session_shared_bindings WHERE session_id = ?",
                    (session_id,),
                )
            except sqlite3.OperationalError:
                logger.debug("SessionManager: session_shared_bindings absent; skip")

    def find_shared_session(
        self, *, profile_id: str, project_id: str, topic_id: str
    ) -> str:
        """本作用域**当前**共享会话 id（没有 / 已结束 ⇒ ``''``）· Peek shared session.

        给「消息进处理管线**之前**回填话题历史」用
        （``gateway/group_context.py``）：回填必须有落库目标，而这里**只查不建** ——
        会话由管线按路由结果创建（风暴熔断闸在建会话之前，提前建会留下「被熔断
        也有会话痕迹」的空壳）。没有会话 ⇒ 调用方跳过本轮回填
        （那条消息本身就是这段会话的第一条，下一轮自动补齐）。

        只读：不改任何状态、不封存过期会话（TTL 判定归 ``get_or_create``）。
        """
        if not profile_id or not project_id or not topic_id:
            return ""
        sid = str(self._bound_shared_session(profile_id, project_id, topic_id) or "")
        if not sid or not self.db_path:
            return ""
        try:
            with self._db_connect() as conn:
                row = conn.execute(
                    "SELECT 1 FROM sessions WHERE id = ? AND ended_at IS NULL",
                    (sid,),
                ).fetchone()
        except sqlite3.Error:
            return ""
        return sid if row else ""

    def is_shared_session(self, session_id: str) -> bool:
        """这段会话是否**多人共享**（项目域群话题会话 = 有 project 且有 topic）."""
        if not self.db_path or not session_id:
            return False
        try:
            with self._db_connect() as conn:
                row = conn.execute(
                    "SELECT COALESCE(project_id, '') AS p, "
                    "COALESCE(topic_id, '') AS t FROM sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
        except sqlite3.Error:
            return False
        return bool(row and row["p"] and row["t"])

    def _seal_scope_change(
        self, profile_id: str, project_id: str, chat_id: str, topic_id: str
    ) -> list[str]:
        """把**旧键**（per-user 话题会话，``project_id = ''``）在同一对话/话题下封存。

        「旧会话可读不可续」的落地：只置 ``ended_at`` + ``end_reason='scope_change'``，
        一条消息都不删；解析路径因此不再命中它们，``load_messages`` 照旧可读。

        Returns:
            被封存的会话 id（调用方用于清热缓存 / 收尾具现）。
        """
        if not self.db_path or not topic_id:
            return []
        try:
            with self._db_connect() as conn:
                rows = conn.execute(
                    "SELECT id FROM sessions WHERE chat_id = ? "
                    "AND COALESCE(topic_id, '') = ? AND COALESCE(project_id, '') = '' "
                    "AND ended_at IS NULL",
                    (chat_id or "", topic_id),
                ).fetchall()
                ids = [str(r["id"]) for r in rows]
                if ids:
                    conn.execute(
                        "UPDATE sessions SET ended_at = datetime('now','localtime'), "
                        "end_reason = ? WHERE chat_id = ? AND COALESCE(topic_id, '') = ? "
                        "AND COALESCE(project_id, '') = '' AND ended_at IS NULL",
                        (END_REASON_SCOPE_CHANGE, chat_id or "", topic_id),
                    )
                    conn.commit()
        except sqlite3.Error as exc:
            logger.warning("SessionManager: scope_change 封存失败: %s", exc)
            return []
        if ids:
            logger.info(
                "SessionManager: 旧群话题会话封存 scope_change %d 条（chat=%s topic=%s project=%s）",
                len(ids), chat_id, topic_id, project_id,
            )
        return ids

    def _seal_shared_scope(
        self,
        profile_id: str,
        project_id: str,
        chat_id: str,
        topic_id: str,
        reason: str,
    ) -> list[str]:
        """封存某项目域话题下**全部未封存**的共享会话（只置 ended_at，不删消息）.

        ``profile_id`` 为空 = 不限智能体（``/new`` 在路由前拿不到 profile 的既有语义）。
        Returns: 被封存的会话 id 列表。
        """
        if not self.db_path or not project_id or not topic_id:
            return []
        sql = (
            "SELECT id FROM sessions WHERE project_id = ? AND chat_id = ? "
            "AND COALESCE(topic_id, '') = ? AND ended_at IS NULL"
        )
        params: list[Any] = [project_id, chat_id or "", topic_id]
        if profile_id:
            sql += " AND profile_id = ?"
            params.append(profile_id)
        try:
            with self._db_connect() as conn:
                ids = [str(r["id"]) for r in conn.execute(sql, tuple(params)).fetchall()]
                if not ids:
                    return []
                upd = (
                    "UPDATE sessions SET ended_at = datetime('now','localtime'), "
                    "end_reason = ? WHERE project_id = ? AND chat_id = ? "
                    "AND COALESCE(topic_id, '') = ? AND ended_at IS NULL"
                )
                upd_params: list[Any] = [reason, project_id, chat_id or "", topic_id]
                if profile_id:
                    upd += " AND profile_id = ?"
                    upd_params.append(profile_id)
                conn.execute(upd, tuple(upd_params))
                conn.commit()
        except sqlite3.Error as exc:
            logger.warning("SessionManager: 共享会话封存失败: %s", exc)
            return []
        logger.info(
            "SessionManager: 封存共享会话 %d 条（reason=%s chat=%s topic=%s）",
            len(ids), reason, chat_id, topic_id,
        )
        return ids

    # ── Schema / 血缘辅助 · Lineage helpers ──────

    def ensure_schema(self) -> None:
        """Idempotently ensure runtime schema needed by the lineage feature.

        Mirrors migration 016 (session lineage + story_session_bindings) and
        ``migrations-runtime/033`` (``seen_message_ids``) so a gateway restart
        self-heals production runtime.db — the versioned migration files remain
        canonical for fresh installs and tests.

        ``seen_message_ids`` 是**去重台账**（不是血缘表），但同样必须建在启动期：
        ``run_feishu`` 在模块导入时就整表读进内存，那一刻已晚于 create_gateway。

        No-op when db_path is None (pure in-memory mode).
        """
        if not self.db_path:
            return
        with self._db_connect() as conn:
            # Base tables (migration 001 semantics) — safe on any DB state.
            conn.execute(
                """CREATE TABLE IF NOT EXISTS sessions (
                    id              TEXT PRIMARY KEY,
                    profile_id      TEXT NOT NULL,
                    user_id         TEXT,
                    chat_id         TEXT DEFAULT '',
                    platform        TEXT DEFAULT 'feishu',
                    mode            TEXT DEFAULT 'daily',
                    title           TEXT,
                    message_count   INTEGER DEFAULT 0,
                    token_count     INTEGER DEFAULT 0,
                    compression_count INTEGER DEFAULT 0,
                    created_at      TEXT DEFAULT (datetime('now', 'localtime')),
                    updated_at      TEXT DEFAULT (datetime('now', 'localtime')),
                    ended_at        TEXT
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS messages (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id      TEXT NOT NULL REFERENCES sessions(id),
                    role            TEXT NOT NULL,
                    content         TEXT NOT NULL,
                    tool_call_id    TEXT,
                    tool_name       TEXT,
                    token_count     INTEGER,
                    turn_number     INTEGER,
                    is_compressed   INTEGER DEFAULT 0,
                    compression_id  TEXT,
                    created_at      TEXT DEFAULT (datetime('now', 'localtime'))
                )"""
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}
            if "root_session_id" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN root_session_id TEXT")
            if "parent_session_id" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN parent_session_id TEXT")
            if "end_reason" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN end_reason TEXT")
            # 消息去重台账 —— 建在这里而不是 run_feishu，理由见 _SEEN_MESSAGE_IDS_DDL。
            # 位置也在「首次处理消息之前」：本方法由 create_gateway() 调用，早于
            # run_feishu 模块导入期的 _dedup_load_from_db()。
            for _ddl in _SEEN_MESSAGE_IDS_DDL:
                conn.execute(_ddl)
            # 034：在途回合台账（GitHub #172）—— SIGTERM 中断回合的持久化记录
            for _ddl in TURN_JOURNAL_DDL:
                conn.execute(_ddl)
            # 027：会话作用域列（chat_id）—— 老库补列 + 三维复合索引
            self._ensure_session_scope_columns(conn)
            # 030：消息发言人列 —— 共享会话的「谁说的」只能落在这里
            self._ensure_message_sender_columns(conn)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_root ON sessions(root_session_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(parent_session_id)"
            )
            # story↔session 绑定持久化 · Persistent story↔session bindings
            conn.execute(
                """CREATE TABLE IF NOT EXISTS story_session_bindings (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    issue_id        TEXT NOT NULL,
                    session_id      TEXT NOT NULL,
                    profile_id      TEXT DEFAULT '',
                    user_id         TEXT DEFAULT '',
                    chat_id         TEXT DEFAULT '',
                    scope           TEXT NOT NULL DEFAULT 'internal',
                    flute_conv_id   TEXT DEFAULT '',
                    bound_at        TEXT DEFAULT (datetime('now', 'localtime')),
                    unbound_at      TEXT,
                    UNIQUE(issue_id, session_id, scope)
                )"""
            )
            cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(story_session_bindings)")
            }
            if "story_id" in cols and "issue_id" not in cols:
                conn.execute(
                    "ALTER TABLE story_session_bindings "
                    "RENAME COLUMN story_id TO issue_id"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sb_story ON story_session_bindings(issue_id, unbound_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sb_session ON story_session_bindings(session_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sb_flute ON story_session_bindings(flute_conv_id)"
            )
            # 存量回填 · Backfill: every existing session is its own root
            conn.execute(
                "UPDATE sessions SET root_session_id = id WHERE root_session_id IS NULL"
            )
            conn.commit()

    def request_new_root(self, user_id: str, reason: str = END_REASON_MANUAL_NEW) -> None:
        """Record that the next *created* session for *user_id* must be a new root.

        Used by `/new`, story-switch (A→B) and model-suggested breaks. The marker
        is consumed by the next ``get_or_create()`` that creates a session.
        """
        self._new_root_request[user_id] = reason

    def _db_activity_within_ttl(self, updated_at: Optional[str], now: float) -> bool:
        """会话在 DB 里的最后活跃是否仍在 TTL 内（与 ``_db_find_active`` 同口径：严格 ``>``）.

        ``updated_at`` 由 ``save_message`` 推进，秒级（``datetime('now','localtime')``）；
        缺失 / NULL ⇒ 视为过期（老库的 ``updated_at`` 为 NULL 时同样是「查不到活跃」）。
        """
        if not updated_at:
            return False
        cutoff_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - self.ttl))
        return str(updated_at) > cutoff_str

    def _seal_session_by_id(
        self,
        session_id: str,
        user_id: str,
        key: str,
        root_session_id: str,
        *,
        chat_id: str = "",
        chat_type: str = "dm",
        now: float = 0.0,
        alias_ids: tuple[str, ...] = (),
    ) -> None:
        """按 session id 封存（TTL 到期路径）：解绑 / 血缘 / 分身收尾都复用 ``_seal_record``.

        跨通道粘性下，内存里可能有**别的 chat key** 也指向这段会话 ⇒ 一并摘掉，
        否则那些 key 的热路径会继续复用一段已封存的会话。

        ``alias_ids`` = 双读期旧键：同一段历史会话可能还挂着旧键的绑定行，封存时
        一并摘掉，免得它在下一次解析里反复命中一段已结束的会话。
        """
        cached = [
            (cached_key, record)
            for cached_key, record in list(self._sessions.items())
            if record.session_id == session_id
        ] or [
            (
                key,
                _SessionRecord(
                    session_id=session_id,
                    user_id=user_id,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    last_active=now or time.time(),
                    root_session_id=root_session_id,
                ),
            )
        ]
        for cached_key, record in cached:
            self._seal_record(record, END_REASON_TTL, user_id, cached_key)
        if alias_ids and self.db_path:
            for alias in alias_ids:
                if alias and alias != user_id:
                    self._unbind_session(alias, session_id)

    def _seal_record(
        self, record: _SessionRecord, reason: Optional[str], user_id: str, key: str
    ) -> None:
        """Drop a cached record, mark ended_at (+end_reason) in DB, update lineage maps."""
        self._sessions.pop(key, None)
        if reason is None:
            reason = END_REASON_TTL
        if self.db_path:
            with self._db_connect() as conn:
                self._mark_sealed_in_db(conn, record.session_id, reason)
            # 会话被封存 ⇒ 解绑，下一次开新会话（/new、换 story、TTL 结束都走这里）
            self._unbind_session(user_id, record.session_id)
        if reason in _NEW_ROOT_REASONS:
            self._new_root_request[user_id] = reason
        else:
            self._last_sealed_root[user_id] = record.root_session_id or record.session_id
        logger.info(
            "SessionManager: sealed session %s (reason=%s)", record.session_id, reason
        )
        # 分身结束（① 正常完成 / ② 挂起 / ③ 失败回收 三条结束路径的统一出口）
        # Avatar end — the single exit for all three end paths.
        self._end_avatar_incarnation(record.session_id, reason=reason or "")

    def _mark_sealed_in_db(
        self, conn: sqlite3.Connection, session_id: str, reason: Optional[str]
    ) -> None:
        """Set ended_at (+ end_reason) on one session row."""
        if reason:
            conn.execute(
                "UPDATE sessions SET ended_at = datetime('now','localtime'), end_reason = ? WHERE id = ?",
                (reason, session_id),
            )
        else:
            conn.execute(
                "UPDATE sessions SET ended_at = datetime('now','localtime') WHERE id = ?",
                (session_id,),
            )

    # ── 分身（具现）收尾接线 · Avatar (incarnation) end wiring ────────
    # 🔴 **产生不在这里**（D2）：具现由**唤醒入口**产生（``flow/avatar_wake.py``），
    #    人类会话是**本体**（无号）⇒ 会话创建**不产生**具现、不占额度、不入队。
    #    本类只保留**收尾**：会话封存 → C3 ``end_incarnation``（释放号数额度）。
    #    收尾对「未登记的会话」是**幂等空操作**，绝不凭空造记录；而任何已登记的
    #    记录（历史数据 / 崩溃残留）都必须被闭合 —— 漏一条就是**永久额度泄漏**。
    # ⚠️ 接线层失败**绝不阻断**会话封存：分身额度是治理层，网关是业务层 ——
    #    治理层坏了不能让业务层停摆；但必须记 ERROR（**绝不静默**）。
    # Avatar end wiring must never break session sealing. Failures are logged loudly.

    def session_story_id(self, session_id: str) -> str:
        """该会话当前绑定的 Story（最近一条未解绑；无 → 空串）.

        「脉络」= ``story_id`` —— 分身归属与「挂起判据」都要用它
        （未决 B 类审批挂在 **Story** 上，不在会话上）。
        """
        try:
            rows = self.list_stories_for_session(session_id)
        except Exception:  # noqa: BLE001 - 归属查询失败只降级为「无脉络」
            return ""
        for row in reversed(rows):
            if not row.get("unbound_at"):
                return str(row.get("story_id") or "")
        return ""

    def is_session_open(self, session_id: str) -> bool:
        """会话是否仍未结束（不存在 / 无持久化 → False）· 额度泄漏自检用."""
        if not session_id or not self.db_path:
            return False
        with self._db_connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM sessions WHERE id = ? AND ended_at IS NULL",
                (session_id,),
            ).fetchone()
        return row is not None

    def _end_avatar_incarnation(self, session_id: str, *, reason: str = "") -> None:
        """会话结束 → 分身收尾（三条结束路径都走这里）· End the session's incarnations.

        ⚠️ **收尾层，不是产生层**（D2）：人类会话是**本体**（无号）⇒ 大多数情况下
        这里**没有**任何记录可闭合，本方法是**幂等空操作**。保留它的理由不是
        「会话 = 具现」，而是**额度泄漏自检**：任何以该会话 id 登记过的记录
        （历史数据 / 崩溃残留 / 未来的长期具现登记）都必须被闭合 ——
        漏一条，额度就会被永久占住（整个具现系统静默停摆）。

        挂起判定交给接线层（该会话所属 Story 上有未决 B 类审批 → 挂起，让出活跃额度），
        本方法只负责「拿得到 agent / story」与「失败不阻断」。
        """
        if not session_id:
            return
        try:
            from shepherd.flow import avatar_lifecycle as avatar_lifecycle

            avatar_lifecycle.on_session_end(
                session_id,
                agent=self.get_session_profile_id(session_id) or "",
                story_id=self.session_story_id(session_id),
                reason=reason or "",
                note=reason or "",
            )
        except Exception as exc:  # noqa: BLE001 - 治理层失败不阻断业务层
            logger.error(
                "SessionManager: avatar end wiring failed (session=%s reason=%s): %s",
                session_id, reason or "-", exc,
            )

    # ── API ────────────────────────────────────

    def get_or_create(
        self,
        user_id: str,
        chat_id: str,
        chat_type: str = "dm",
        profile_id: str = "",
        legacy_user_ids: tuple[str, ...] = (),
        topic_id: str = "",
        project_id: str = "",
        platform: str = "",
    ) -> str:
        """Return an existing session id or create a new one.

        Args:
            user_id: 统一用户键（新身份体系下是 16 位 uid）。
            chat_id: Chat/channel identifier.
            chat_type: ``'dm'`` or ``'group'``.
            profile_id: Agent profile id (stored in DB for routing context).
            legacy_user_ids: **双读期旧键**（如飞书 ``open_id``）。按 uid 查不到时
                再按它们读历史会话；**写路径永不写这些键**（设计 §八）。
            topic_id: **群聊话题**（私聊 / 无话题 = 空串）。
                非空 ⇒ 缓存键 / 粘性绑定 / DB 活跃查询都多一维 —— **不同话题
                绝不共用同一段会话**（群聊里两个人各开一个话题，是两段对话）。
                空 ⇒ 与接线前**逐字一致**（老库、私聊、单话题群聊全不受影响）。
            project_id: **项目域**（群 → 项目绑定解析出来的 ``project_id``）。
                非空 + 群聊 + 有话题 ⇒ 会话键改为 ``profile × project × topic``：
                话题是**多人共享**的一段对话（谁在说话记在 ``messages.sender_*``）。
                空 ⇒ **回落现有键**（per-user）—— 未绑定项目不是故障，也不拦消息。

        Returns:
            A session id string (UUID).
        """
        profile_id = (profile_id or "").strip()
        # 语境维度是绑定主键的一部分 ⇒ 空值归一成 'dm'（不留 '' 与 'dm' 两个键）。
        chat_type = (chat_type or "dm").strip() or "dm"
        # 话题维度：空串 = 无话题（老口径）；有值时按话题隔离。
        topic_id = (topic_id or "").strip() if isinstance(topic_id, str) else ""
        project_id = (project_id or "").strip() if isinstance(project_id, str) else ""
        # 共享会话判据：**群聊 + 话题 + 项目域**（键 = 智能体 × 项目 × 话题）。
        # 私聊没有话题、整群共享（session_scope=chat）没有话题、未绑定项目没有项目域
        # ⇒ 一律走**现有键**（逐字不变）。
        is_shared = bool(
            profile_id and project_id and topic_id and chat_type == "group"
        )
        # 四维键：哪个智能体 + 谁 + 哪个对话 + 哪个话题。缺一维就不是「同一段对话」。
        # 共享会话的键里**没有 user**：话题是多人共享的一段对话。
        key = (
            self._shared_cache_key(profile_id, project_id, topic_id)
            if is_shared
            else self._cache_key(profile_id, user_id, chat_id, topic_id)
        )
        now = time.time()
        # fail-closed 安全底线：路由前调用（profile_id=""）时，这条入站只知道
        # 「谁」，不知道「哪个智能体」⇒ **不得复用任何已有会话**，只允许开新会话。
        # 复用判断里带空 profile，等于谁先建谁占坑（新智能体读默认智能体的会话）。
        may_reuse = bool(profile_id)
        # 双读期：读候选键（uid 在前，旧键其后；写入一律只写 uid）
        read_keys = [user_id] + [
            str(alias)
            for alias in (legacy_user_ids or ())
            if alias and alias != user_id
        ]

        # 0. Pending explicit new-root request (manual_new / story_switch / model_suggested)
        #    → always open a brand-new session (even if a reuse candidate exists).
        # 待处理「开新 root」请求 → 跳过复用，直接开新会话。
        pending_reason = self._new_root_request.pop(user_id, None)

        # 0.4 共享会话（群话题 × 项目）：键里没有 user ⇒ 复用判定与身份无关。
        #     「谁在说话」是消息级事实（`messages.sender_*`），不是会话级事实。
        if is_shared:
            shared_id = self._resolve_shared_session(
                profile_id=profile_id,
                project_id=project_id,
                chat_id=chat_id,
                chat_type=chat_type,
                topic_id=topic_id,
                key=key,
                user_id=user_id,
                now=now,
                pending_reason=pending_reason,
            )
            if shared_id:
                return shared_id
            return self._create_shared_session(
                profile_id=profile_id,
                project_id=project_id,
                chat_id=chat_id,
                chat_type=chat_type,
                topic_id=topic_id,
                key=key,
                user_id=user_id,
                now=now,
                platform=platform,
            )

        # 0.5 Identity-sticky session: 同一个人 → 同一段对话（跨通道：飞书 / 网页）。
        #     ⚠️ 身份粘性**让位给 TTL**：绑定只说明「还是同一段对话」，不说明
        #     「这段对话永不结束」。绑定会话的 DB 活跃时间（``sessions.updated_at``，
        #     由 save_message 推进）超出 ttl ⇒ 按 TTL 封存 + 解绑，然后**继续往下走**
        #     开新会话（口径与热路径 TTL 判定 / _db_find_active 一致）。
        if pending_reason is None and may_reuse and self.db_path:
            bound = ""
            bound_key = user_id
            for read_key in read_keys:
                bound = self._read_binding(
                    profile_id, read_key, chat_type, topic_id
                )
                if bound:
                    bound_key = read_key
                    break
            if bound:
                with self._db_connect() as conn:
                    row = conn.execute(
                        "SELECT root_session_id, updated_at FROM sessions "
                        "WHERE id = ? AND ended_at IS NULL",
                        (bound,),
                    ).fetchone()
                if row and self._db_activity_within_ttl(row["updated_at"], now):
                    record = self._sessions.get(key)
                    if record is None or record.session_id != bound:
                        record = _SessionRecord(
                            session_id=bound,
                            user_id=user_id,
                            chat_id=chat_id,
                            chat_type=chat_type,
                            last_active=now,
                            root_session_id=row["root_session_id"] or bound,
                        )
                        self._sessions[key] = record
                    record.last_active = now
                    record.message_count += 1
                    if bound_key != user_id:
                        # 旧键命中的历史会话 ⇒ 补一条 uid 绑定（**只写 uid**）
                        self._write_binding(
                            profile_id, user_id, bound, chat_type, topic_id
                        )
                    return bound
                if row:
                    # TTL 已过 → 封存（解绑 + 分身收尾），不 return：下方流程开新会话。
                    self._seal_session_by_id(
                        bound,
                        user_id,
                        key,
                        row["root_session_id"] or bound,
                        chat_id=chat_id,
                        chat_type=chat_type,
                        now=now,
                        alias_ids=tuple(read_keys[1:]),
                    )

        # 1. Hot path: in-memory cache (skipped when a new-root request is pending)
        if pending_reason is None and may_reuse and key in self._sessions:
            record = self._sessions[key]
            if now - record.last_active < self.ttl:
                record.last_active = now
                record.message_count += 1
                return record.session_id
            # TTL expired — seal (DB + memory maps), then remove.
            self._seal_record(record, END_REASON_TTL, user_id, key)

        # 2. Cold path: check DB for active session (if persistence enabled)
        #    双读期：先按 uid 找，找不到再按旧键（open_id …）找 —— 写路径始终只写 uid。
        #    三维口径（profile, user, chat）由 _db_find_active 保证；空 profile 不查库。
        if pending_reason is None and may_reuse and self.db_path:
            session_id = ""
            for read_key in read_keys:
                session_id = self._db_find_active(
                    profile_id, read_key, chat_id, now, topic_id=topic_id
                )
                if not session_id:
                    # ②b. TTL 外但未结束 → 判定为中断，恢复（仅限 48h 窗口内）
                    session_id = self._db_find_interrupted(
                        profile_id, read_key, chat_id, topic_id=topic_id
                    )
                if session_id:
                    break
            if session_id:
                # Restore to memory cache
                row = None
                if self.db_path:
                    with self._db_connect() as conn:
                        row = conn.execute(
                            "SELECT root_session_id FROM sessions WHERE id = ?",
                            (session_id,),
                        ).fetchone()
                self._sessions[key] = _SessionRecord(
                    session_id=session_id,
                    user_id=user_id,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    last_active=now,
                    root_session_id=row["root_session_id"] if row and row["root_session_id"] else session_id,
                )
                self._write_binding(profile_id, user_id, session_id, chat_type, topic_id)
                return session_id
            # No recoverable session — seal any stale unsealed sessions for
            # this **(profile, user, chat)** so they don't linger forever (and
            # can't be mis-revived).
            # ⚠️ 必须三维限定：只按 user_id 收尾会把同一个人在**别的对话 / 别的
            #    智能体**下正开着的会话一起封掉（串号反噬：封别人的会话）。
            # ③ 失败回收：这些是**崩溃 / OOM 后被遗弃的具现**（没有人走到结束路径）
            # → 它们的分身必须释放，否则额度会被永久占满、整个分身系统静默停摆。
            # Failure recovery: abandoned incarnations must release their quota.
            abandoned: list[str] = []
            with self._db_connect() as conn:
                abandoned = [
                    row["id"]
                    for row in conn.execute(
                        "SELECT id FROM sessions WHERE profile_id = ? AND user_id = ? "
                        "AND chat_id = ? AND COALESCE(topic_id, '') = ? "
                        "AND ended_at IS NULL",
                        (profile_id, user_id, chat_id, topic_id),
                    ).fetchall()
                ]
                conn.execute(
                    "UPDATE sessions SET ended_at = datetime('now','localtime') "
                    "WHERE profile_id = ? AND user_id = ? AND chat_id = ? "
                    "AND COALESCE(topic_id, '') = ? AND ended_at IS NULL",
                    (profile_id, user_id, chat_id, topic_id),
                )
                if topic_id:
                    # 升级前的群聊会话没有话题维度（``topic_id = ''``）⇒ 话题化之后
                    # 它们**再也匹配不到**任何入站。留着 ``ended_at IS NULL`` 会变成
                    # 永远「未封存」的僵尸行，所以第一次按话题收尾时顺手封掉
                    # （只封**同一个对话**里的无话题行；不删数据，历史照样可读）。
                    conn.execute(
                        "UPDATE sessions SET ended_at = datetime('now','localtime') "
                        "WHERE profile_id = ? AND user_id = ? AND chat_id = ? "
                        "AND COALESCE(topic_id, '') = '' AND ended_at IS NULL",
                        (profile_id, user_id, chat_id),
                    )
            for stale_id in abandoned:
                self._end_avatar_incarnation(stale_id, reason="recovered")

        # 3. Create new session
        session_id = str(uuid.uuid4())
        if pending_reason is not None:
            # 主动割裂（/new、story 切换、模型建议）→ 新 root = 自身
            root_id: str = session_id
            parent_id: Optional[str] = None
        else:
            root_id, parent_id = self._resolve_root_for_new(user_id, session_id)
        record = _SessionRecord(
            session_id=session_id,
            user_id=user_id,
            chat_id=chat_id,
            chat_type=chat_type,
            last_active=now,
            root_session_id=root_id,
            parent_session_id=parent_id,
        )
        self._sessions[key] = record

        # Persist to DB
        if self.db_path:
            self._db_insert_session(
                session_id, user_id, chat_id, chat_type, profile_id,
                root_session_id=root_id, parent_session_id=parent_id,
                topic_id=topic_id,
                platform=platform,
            )
            self._write_binding(profile_id, user_id, session_id, chat_type, topic_id)

        return session_id

    def _resolve_shared_session(
        self,
        *,
        profile_id: str,
        project_id: str,
        chat_id: str,
        chat_type: str,
        topic_id: str,
        key: str,
        user_id: str,
        now: float,
        pending_reason: Optional[str],
    ) -> str:
        """共享会话（``profile × project × topic``）的复用判定；无可用 ⇒ ``''``.

        四步与既有路径同构（热缓存 → 绑定表 → DB 活跃 → 遗弃回收），差别只有一条：
        **不按 user 过滤**（共享会话本来就和「谁」无关）。

        ``pending_reason`` 非空（``/new`` / story 切换 / 模型建议）⇒ 显式割裂：
        封存本作用域所有未封存的会话（**含其他人的**：/new 的语义就是「这个话题
        重新开始」），再开新一代。
        """
        if pending_reason is not None:
            sealed = self._seal_shared_scope(
                profile_id, project_id, chat_id, topic_id, pending_reason
            )
            for sid in sealed:
                self._forget_cached_session(sid)
                self._unbind_shared_session(sid)
                self._end_avatar_incarnation(sid, reason=pending_reason)
            self._sessions.pop(key, None)
            return ""

        # 1. 热缓存
        rec = self._sessions.get(key)
        if rec is not None:
            if now - rec.last_active < self.ttl:
                rec.last_active = now
                rec.message_count += 1
                return rec.session_id
            self._seal_record(rec, END_REASON_TTL, rec.user_id or user_id, key)

        if not self.db_path:
            return ""

        # 2. 粘性绑定（智能体 + 项目 + 话题）
        bound = self._bound_shared_session(profile_id, project_id, topic_id)
        if bound:
            with self._db_connect() as conn:
                row = conn.execute(
                    "SELECT root_session_id, updated_at, generation FROM sessions "
                    "WHERE id = ? AND ended_at IS NULL",
                    (bound,),
                ).fetchone()
            if row and self._db_activity_within_ttl(row["updated_at"], now):
                self._sessions[key] = _SessionRecord(
                    session_id=bound,
                    user_id=user_id,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    last_active=now,
                    root_session_id=row["root_session_id"] or bound,
                    project_id=project_id,
                    generation=int(row["generation"] or 1),
                )
                return bound
            if row:
                # 绑定指向的会话还开着但已超 TTL ⇒ 封存（不 return：下面开新一代）
                self._seal_record(
                    _SessionRecord(
                        session_id=bound,
                        user_id=user_id,
                        chat_id=chat_id,
                        chat_type=chat_type,
                        last_active=now,
                        root_session_id=row["root_session_id"] or bound,
                        project_id=project_id,
                    ),
                    END_REASON_TTL,
                    user_id,
                    key,
                )

        # 3. 冷路径：**同一作用域**内最近活跃（不看 user）
        with self._db_connect() as conn:
            row = conn.execute(
                "SELECT id, root_session_id, updated_at, generation FROM sessions "
                "WHERE profile_id = ? AND project_id = ? AND chat_id = ? "
                "AND COALESCE(topic_id, '') = ? AND ended_at IS NULL "
                "ORDER BY updated_at DESC LIMIT 1",
                (profile_id, project_id, chat_id, topic_id),
            ).fetchone()
        if row is not None:
            sid = str(row["id"])
            if self._db_activity_within_ttl(row["updated_at"], now):
                self._sessions[key] = _SessionRecord(
                    session_id=sid,
                    user_id=user_id,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    last_active=now,
                    root_session_id=row["root_session_id"] or sid,
                    project_id=project_id,
                    generation=int(row["generation"] or 1),
                )
                self._bind_shared_session(profile_id, project_id, chat_id, topic_id, sid)
                return sid
            self._seal_shared_scope(profile_id, project_id, chat_id, topic_id, END_REASON_TTL)

        # 4. 旧键会话封存（旧会话可读不可续）—— 没找到可复用会话时做一次，
        #    不删数据、不拦消息；只把「按人拆开的同话题会话」标成 scope_change。
        legacy = self._seal_scope_change(profile_id, project_id, chat_id, topic_id)
        for sid in legacy:
            self._forget_cached_session(sid)
        return ""

    def _create_shared_session(
        self,
        *,
        profile_id: str,
        project_id: str,
        chat_id: str,
        chat_type: str,
        topic_id: str,
        key: str,
        user_id: str,
        now: float,
        platform: str = "",
    ) -> str:
        """开一段新的共享会话（新世代）· Open a new generation of the shared session.

        ``generation`` = 同一作用域下第几段会话（老行默认 1）：封存只置 ``ended_at``，
        世代让「这是第几段」可查、也让运维一眼看出作用域切换过几次。
        血缘（``root_session_id``）= 自身：跨人的 root 继承会把 A 的脉络挂到 B 头上。
        """
        generation = 1
        if self.db_path:
            with self._db_connect() as conn:
                row = conn.execute(
                    "SELECT COALESCE(MAX(generation), 0) AS g FROM sessions "
                    "WHERE profile_id = ? AND project_id = ? AND chat_id = ? "
                    "AND COALESCE(topic_id, '') = ?",
                    (profile_id, project_id, chat_id, topic_id),
                ).fetchone()
                generation = int((row["g"] if row else 0) or 0) + 1
        session_id = str(uuid.uuid4())
        self._sessions[key] = _SessionRecord(
            session_id=session_id,
            user_id=user_id,
            chat_id=chat_id,
            chat_type=chat_type,
            last_active=now,
            root_session_id=session_id,
            project_id=project_id,
            generation=generation,
        )
        if self.db_path:
            self._db_insert_session(
                session_id,
                user_id,
                chat_id,
                chat_type,
                profile_id,
                root_session_id=session_id,
                parent_session_id=None,
                topic_id=topic_id,
                project_id=project_id,
                generation=generation,
                platform=platform,
            )
            self._bind_shared_session(profile_id, project_id, chat_id, topic_id, session_id)
        logger.info(
            "SessionManager: 新共享会话 %s（%s × %s × %s，generation=%d）",
            session_id, profile_id, project_id, topic_id, generation,
        )
        return session_id

    def _forget_cached_session(self, session_id: str) -> None:
        """把指向某会话的热缓存全部摘掉（封存后**不得**再被命中）."""
        for cached_key, rec in list(self._sessions.items()):
            if rec.session_id == session_id:
                self._sessions.pop(cached_key, None)

    def _resolve_root_for_new(
        self, user_id: str, new_session_id: str
    ) -> tuple[str, Optional[str]]:
        """Decide (root_session_id, parent_session_id) for a brand-new session.

        Rule (docs/design/session-and-memory.md):
        - most recent *sealed* session for this user with end_reason
          NULL/ttl/token → inherit its root (natural continuation);
        - otherwise → this session becomes its own root.

        Pending new-root markers are handled by the caller (step 0) before this
        is reached. In pure in-memory mode the DB has no history, so we fall
        back to ``_last_sealed_root`` recorded when a cached session was sealed.
        """
        if self.db_path:
            try:
                with self._db_connect() as conn:
                    row = conn.execute(
                        """SELECT id, root_session_id, end_reason FROM sessions
                           WHERE user_id = ? AND ended_at IS NOT NULL
                           ORDER BY ended_at DESC, rowid DESC LIMIT 1""",
                        (user_id,),
                    ).fetchone()
                if row is not None:
                    reason = row["end_reason"]
                    if reason in _INHERIT_ROOT_REASONS:
                        root = row["root_session_id"] or row["id"]
                        return root, row["id"]
                    # reason is a deliberate break (manual_new / story_switch / …)
                    # but no pending marker was set → safest to start a new root.
                    return new_session_id, None
            except sqlite3.Error:
                logger.warning("SessionManager: lineage root lookup failed", exc_info=True)
        # Memory-only fallback: last sealed root for this user (natural continuation)
        inherit_root = self._last_sealed_root.get(user_id)
        if inherit_root:
            return inherit_root, None
        return new_session_id, None

    def save_message(
        self,
        session_id: str,
        role: str,
        content: str,
        origin: str = "",
        *,
        sender_id: str = "",
        sender_name: str = "",
        sender_type: str = "",
        sender_uid: str = "",
    ) -> None:
        """Persist a message to the DB (no-op when db_path is None).

        ``origin`` = 这条消息从哪个通道来的（feishu / web / flute / cli）。
        跨通道合并会话后，展示层要靠它区分「谁在哪个平台说的」。

        ``sender_id`` / ``sender_name`` / ``sender_type`` = **发言人**
        （迁移 030）。共享的群话题会话不再按人拆开，模型只能从这三列知道
        「这句话是谁说的」；私聊照旧填（多三列，不改任何既有行为）。
        """
        if not self.db_path:
            return
        with self._db_connect() as conn:
            if not getattr(self, "_origin_col_checked", False):
                try:
                    conn.execute("ALTER TABLE messages ADD COLUMN origin TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError:
                    pass
                self._origin_col_checked = True
            if not getattr(self, "_sender_cols_checked", False):
                self._ensure_message_sender_columns(conn)
                self._sender_cols_checked = True
            # Get current turn number
            row = conn.execute(
                "SELECT COALESCE(MAX(turn_number), 0) FROM messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            turn = (row[0] if row else 0) + 1

            conn.execute(
                """INSERT INTO messages
                   (session_id, role, content, turn_number, origin,
                    sender_id, sender_name, sender_type, sender_uid)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    session_id, role, content, turn, origin or "",
                    str(sender_id or ""), str(sender_name or ""),
                    str(sender_type or ""), str(sender_uid or ""),
                ),
            )
            conn.execute(
                "UPDATE sessions SET updated_at = datetime('now','localtime'), "
                "message_count = message_count + 1 WHERE id = ?",
                (session_id,),
            )

    def load_messages(
        self,
        session_id: str,
        limit: int = 500,
    ) -> list[dict[str, str]]:
        """Load session messages from DB, ordered by ``(created_at, id)``.

        Returns the most recent *limit* messages in chronological order
        (oldest first).  ``limit`` is a safety valve, NOT context management
        — compression decides what to keep vs. summarize.

        排序键 = ``(create_time, message_id)``：``created_at`` 是**秒级**，同一秒里的
        多条消息靠自增 ``id``（= 插入序 = 平台消息序）定先后。只按 ``id`` 排会在
        「压缩 / 回填 / 跨通道合并」把行插入顺序打乱时出错，只按时间排则同秒并列。

        每条消息带**发言人**（``sender_id`` / ``sender_name`` / ``sender_type``）：
        共享的群话题会话靠它区分「谁说的」。老库这三列为 ``''``（迁移前写入的消息-
        本来就没有发言人维度，不回填 —— 猜一个等于把脏数据固化）。

        Returns an empty list when db_path is None or session not found.
        """
        if not self.db_path:
            return []
        with self._db_connect() as conn:
            try:
                rows = conn.execute(
                    "SELECT role, content, "
                    "COALESCE(sender_id, '') AS sender_id, "
                    "COALESCE(sender_name, '') AS sender_name, "
                    "COALESCE(sender_type, '') AS sender_type, "
                    "COALESCE(sender_uid, '') AS sender_uid "
                    "FROM messages WHERE session_id = ? "
                    "ORDER BY created_at DESC, id DESC LIMIT ?",
                    (session_id, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                # 老库：先试「有发言人、没 sender_uid」（030 已迁、032 未迁）
                try:
                    rows = conn.execute(
                        "SELECT role, content, "
                        "COALESCE(sender_id, '') AS sender_id, "
                        "COALESCE(sender_name, '') AS sender_name, "
                        "COALESCE(sender_type, '') AS sender_type "
                        "FROM messages WHERE session_id = ? "
                        "ORDER BY created_at DESC, id DESC LIMIT ?",
                        (session_id, limit),
                    ).fetchall()
                except sqlite3.OperationalError:
                    # 极老库 / 外部工具恢复的库：发言人列还没补 ⇒ 退回既有形状
                    rows = conn.execute(
                        "SELECT role, content FROM messages "
                        "WHERE session_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                        (session_id, limit),
                    ).fetchall()
        rows.reverse()  # 取最近 limit 条，再反序为时间正序
        return [
            {
                "role": r["role"],
                # 存量兼容（GitHub #555 P2）：老行里是原始 ``(Agent error: …)`` 文本
                # ⇒ 读出时换成规范化标记 —— 不再把一段 provider 异常 JSON 当答案
                # 回灌进模型上下文（新行落库时就已经规范化，见 ``_finalize_profile_session``）。
                "content": (
                    AGENT_ERROR_HISTORY_MARKER
                    if r["role"] == "assistant" and _is_agent_error_text(r["content"])
                    else r["content"]
                ),
                "sender_id": r["sender_id"] if "sender_id" in r.keys() else "",
                "sender_name": r["sender_name"] if "sender_name" in r.keys() else "",
                "sender_type": r["sender_type"] if "sender_type" in r.keys() else "",
                "sender_uid": r["sender_uid"] if "sender_uid" in r.keys() else "",
            }
            for r in rows
        ]

    def maybe_end(
        self,
        session_id: str,
        *,
        token_usage: int = 0,
        budget: int | None = None,
        end_reason: Optional[str] = None,
    ) -> bool:
        """Check if a session should be sealed.

        Seals if:
        - Token usage exceeds *token_threshold* of *budget*
        - Session is older than TTL

        When sealed, marks ``ended_at`` (+``end_reason``) in the DB
        (if persistence enabled) and updates lineage maps. *end_reason*
        defaults to ``'token'`` / ``'ttl'`` depending on which rule fired.

        Args:
            session_id: The session to evaluate.
            token_usage: Estimated current token count.
            budget: Total context budget in tokens.
            end_reason: Optional explicit sealing reason override.

        Returns:
            ``True`` if the session was sealed, ``False`` otherwise.
        """
        # Find the session record
        record: Optional[_SessionRecord] = None
        record_key: Optional[str] = None
        for key, rec in self._sessions.items():
            if rec.session_id == session_id:
                record = rec
                record_key = key
                break

        if record is None:
            return False

        # 未给预算 ⇒ 走解析器的兜底窗口（**不是**再写一个魔法数字）
        if budget is None:
            from shepherd.context.window import WINDOW_FALLBACK

            budget = WINDOW_FALLBACK

        should_end = False
        fired_reason: Optional[str] = None

        # Token threshold check first — a token-sealed session deserves 'token'
        if budget > 0 and token_usage > budget * self.token_threshold:
            should_end = True
            fired_reason = END_REASON_TOKEN

        # TTL check
        if time.time() - record.last_active > self.ttl:
            should_end = True
            if fired_reason is None:
                fired_reason = END_REASON_TTL

        if should_end and record_key:
            reason = end_reason or fired_reason
            self._seal_record(record, reason, record.user_id, record_key)
            return True

        return False

    def end_session(
        self,
        user_id: str,
        chat_id: str,
        end_reason: str = END_REASON_MANUAL_NEW,
        profile_id: str = "",
        topic_id: str = "",
    ) -> bool:
        """Force-end the active session for a (profile?, user, chat, topic?) scope.

        Seals the most recent unsealed session in the DB directly (not
        relying on the in-memory cache), so ``/new`` works even after an
        OOM restart has cleared the cache.

        ``profile_id`` 为空 = 「这个人在这个对话里的会话」（/new 的语义：人类
        会话与智能体无关，调用点拿不到 profile 时不缩小范围）；给了 profile
        就只在那个智能体的会话里找。

        ``topic_id`` 为空 = 不按话题收窄（口径与接线前逐字一致）；给了话题 ⇒
        只封**这个话题**的会话 —— 群聊里一个话题一段会话，``/new`` 不该顺手把
        同群其他话题的会话也掐掉（那是别人正在进行的对话）。

        Sealing only sets ``ended_at`` (+``end_reason``) — messages are
        retained, so a sealed session can be re-opened later if we add
        that feature.

        For a deliberate break (manual_new / story_switch / model_suggested)
        a new-root marker is recorded so the *next* created session starts
        a fresh lineage.

        Returns True if a session was found and ended, False otherwise.
        """
        topic_id = (topic_id or "").strip()
        # ── 共享会话（群话题 × 项目）：键里没有 user ⇒ 直接按作用域封存 ──
        # `/new` 的语义是「这个话题重新开始」，所以同话题下的共享会话全封（含别人的）；
        # 旧键（per-user）会话由下面的既有路径处理，两条互不干扰。
        shared_sealed: list[str] = []
        # ⚠️ 这里**不**看 ``projects.enabled``：开关关掉之前建的共享会话仍然存在，
        #    ``/new`` 必须封得掉它们（否则旧共享会话永远悬着）。开关关时不会再
        #    建新的共享会话，所以不放行也不会有「偷偷生效」的新行为。
        if topic_id and self.db_path:
            _project = self.resolve_project(chat_id)
            if _project:
                shared_sealed = self._seal_shared_scope(
                    profile_id, _project, chat_id, topic_id, end_reason
                )
        if shared_sealed:
            for sid in shared_sealed:
                self._forget_cached_session(sid)
                self._unbind_shared_session(sid)
                self._end_avatar_incarnation(sid, reason=end_reason)
            if end_reason in _NEW_ROOT_REASONS:
                self._new_root_request[user_id] = end_reason
            else:
                self._last_sealed_root[user_id] = shared_sealed[-1]
            return True

        key = self._cache_key(profile_id, user_id, chat_id, topic_id)
        # Drop the in-memory record if present (cache may be empty after restart).
        record = self._sessions.pop(key, None)
        sealed_id = record.session_id if record is not None else None

        # Cache miss (e.g. after OOM restart): seal the most recent unsealed
        # session for this scope directly in the DB.
        if sealed_id is None and self.db_path:
            sql = (
                "SELECT id FROM sessions "
                "WHERE user_id = ? AND chat_id = ? AND ended_at IS NULL"
            )
            params: list[Any] = [user_id, chat_id]
            if profile_id:
                sql += " AND profile_id = ?"
                params.append(profile_id)
            if topic_id:
                # 只封本话题（老库 NULL 视作无话题，COALESCE 归一）
                sql += " AND COALESCE(topic_id, '') = ?"
                params.append(topic_id)
            sql += " ORDER BY updated_at DESC LIMIT 1"
            with self._db_connect() as conn:
                row = conn.execute(sql, tuple(params)).fetchone()
                if row:
                    sealed_id = row["id"]

        if sealed_id is not None and self.db_path:
            with self._db_connect() as conn:
                conn.execute(
                    "UPDATE sessions SET ended_at = datetime('now','localtime'), end_reason = ? WHERE id = ?",
                    (end_reason, sealed_id),
                )
            logger.info(
                "SessionManager: force-ended session %s (reason=%s)",
                sealed_id, end_reason,
            )

        # 分身结束：`/new`、story 切换、模型建议都是「具现结束」事件
        # Avatar end — explicit session end is also an incarnation end event.
        if sealed_id is not None:
            self._end_avatar_incarnation(sealed_id, reason=end_reason)

        # 血缘标记：主动割裂 → 下次开新 root；自然延续（record 存在）→ 记忆可继承 root。
        # Lineage markers: deliberate break → next session opens a new root;
        # natural continuation → remember the sealed root for inheritance.
        if end_reason in _NEW_ROOT_REASONS:
            self._new_root_request[user_id] = end_reason
        elif record is not None:
            self._last_sealed_root[user_id] = record.root_session_id or record.session_id

        return sealed_id is not None


    def get_session(self, session_id: str) -> Optional[_SessionRecord]:
        """Look up a session record by id."""
        for rec in self._sessions.values():
            if rec.session_id == session_id:
                return rec
        return None

    def current_session_id(self, user_id: str, chat_id: str, profile_id: str = "") -> str:
        """Return the hot-cache session id for a (profile?, user, chat) scope ('' when none).

        Story bindings are recorded against the session that is live when the
        bind happens; the empty string stands for a chat-level focus that has
        no session yet (e.g. /continue before the next message creates one).

        ``profile_id`` 为空时先精确取「空 profile 槽位」，取不到再退化为
        「该 (user, chat) 最近活跃的记录」—— 网页聊天历史只按身份查，不知道 profile。
        """
        rec = self._sessions.get(self._cache_key(profile_id, user_id, chat_id))
        if rec is None and not profile_id:
            suffix = f":{user_id}:{chat_id}"
            for cached_key, candidate in self._sessions.items():
                if not cached_key.endswith(suffix):
                    continue
                if rec is None or candidate.last_active > rec.last_active:
                    rec = candidate
        return rec.session_id if rec is not None else ""

    def get_session_user_id(self, session_id: str) -> Optional[str]:
        """Return the user_id for a session, checking DB if not in memory."""
        for rec in self._sessions.values():
            if rec.session_id == session_id:
                return rec.user_id
        if self.db_path:
            with self._db_connect() as conn:
                row = conn.execute(
                    "SELECT user_id FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
            if row:
                return row["user_id"]
        return None

    def get_session_profile_id(self, session_id: str) -> Optional[str]:
        """Return the profile_id for a session from DB."""
        if self.db_path:
            with self._db_connect() as conn:
                row = conn.execute(
                    "SELECT profile_id FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
            if row:
                return row["profile_id"]
        return None

    def update_session_profile(self, session_id: str, profile_id: str) -> None:
        """Update the profile_id on an existing session row.

        ⚠️ 管线**不再依赖它**：路由已前移到建会话之前（会话创建时就带 profile）。
        保留给数据修复（历史行 / 早期空壳）与需要人为改归属的测试场景。
        """
        if not self.db_path:
            return
        with self._db_connect() as conn:
            conn.execute(
                "UPDATE sessions SET profile_id = ? WHERE id = ?",
                (profile_id, session_id),
            )

    # ── 血缘查询 · Lineage queries (docs/design/session-and-memory.md) ──

    def get_root_session_id(self, session_id: str) -> str:
        """Return the root session id of *session_id* (itself when no root)."""
        for rec in self._sessions.values():
            if rec.session_id == session_id:
                return rec.root_session_id or session_id
        if self.db_path:
            try:
                with self._db_connect() as conn:
                    row = conn.execute(
                        "SELECT root_session_id FROM sessions WHERE id = ?",
                        (session_id,),
                    ).fetchone()
                if row and row["root_session_id"]:
                    return row["root_session_id"]
            except sqlite3.Error:
                logger.warning("get_root_session_id failed for %s", session_id, exc_info=True)
        return session_id

    def list_sessions_by_root(self, root_session_id: str) -> list[dict]:
        """List all sessions under one root lineage (chronological)."""
        if not self.db_path:
            # Memory-only: scan cache for records sharing the root
            out = []
            for rec in self._sessions.values():
                if (rec.root_session_id or rec.session_id) == root_session_id:
                    out.append(
                        {
                            "session_id": rec.session_id,
                            "root_session_id": rec.root_session_id or rec.session_id,
                            "parent_session_id": rec.parent_session_id,
                            "message_count": rec.message_count,
                            "ended": rec.end_reason is not None,
                        }
                    )
            return sorted(out, key=lambda r: r["session_id"])
        with self._db_connect() as conn:
            rows = conn.execute(
                """SELECT id, profile_id, user_id, message_count,
                          root_session_id, parent_session_id, end_reason,
                          created_at, updated_at, ended_at
                   FROM sessions
                   WHERE root_session_id = ?
                   ORDER BY created_at ASC, id ASC""",
                (root_session_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_lineage(self, session_id: str) -> dict:
        """Return the full lineage for *session_id*.

        Shape: ``{"session_id", "root_session_id", "sessions": [...], "chain": [...]}``
        ``sessions`` = every session under the same root (never broken by a
        missing link); ``chain`` = the direct parent chain when available.
        """
        root_id = self.get_root_session_id(session_id)
        sessions = self.list_sessions_by_root(root_id)
        # parent chain from session_id back to root
        chain: list[str] = []
        if self.db_path:
            cur = session_id
            seen: set[str] = set()
            with self._db_connect() as conn:
                for _ in range(64):
                    if cur in seen or not cur:
                        break
                    seen.add(cur)
                    chain.append(cur)
                    if cur == root_id:
                        break
                    row = conn.execute(
                        "SELECT parent_session_id FROM sessions WHERE id = ?",
                        (cur,),
                    ).fetchone()
                    if row is None or not row["parent_session_id"]:
                        break
                    cur = row["parent_session_id"]
        return {
            "session_id": session_id,
            "root_session_id": root_id,
            "sessions": sessions,
            "chain": chain,
        }

    def is_session_sealed(self, session_id: str) -> bool:
        """Return True when *session_id* is already sealed (ended)."""
        for rec in self._sessions.values():
            if rec.session_id == session_id:
                return rec.end_reason is not None
        if self.db_path:
            try:
                with self._db_connect() as conn:
                    row = conn.execute(
                        "SELECT ended_at FROM sessions WHERE id = ?",
                        (session_id,),
                    ).fetchone()
                return bool(row and row["ended_at"])
            except sqlite3.Error:
                return False
        return False

    # ── story↔session 绑定持久化 · Persistent story bindings ──

    def bind_story(
        self,
        story_id: str,
        session_id: str,
        *,
        profile_id: str = "",
        user_id: str = "",
        chat_id: str = "",
        scope: str = "internal",
        flute_conv_id: str = "",
    ) -> bool:
        """Persist one story↔session binding row (idempotent).

        ``scope``: ``'internal'`` = a Shepherd conversation; ``'flute'`` =
        cross-framework collaboration (requires flute_conv_id). Returns True
        when a new row was inserted.
        """
        if not self.db_path or not story_id:
            return False
        session_id = session_id or ""  # '' = chat-level focus (no session yet)
        with self._db_connect() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO story_session_bindings
                   (issue_id, session_id, profile_id, user_id, chat_id, scope, flute_conv_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (story_id, session_id, profile_id, user_id, chat_id, scope, flute_conv_id),
            )
            if cur.rowcount == 0:
                # (story_id, session_id, scope) already exists — reactivate it if
                # it was previously unbound (history row kept, focus resumed).
                # UNIQUE 键已存在：若为历史解绑行则重新激活（保留历史、恢复焦点）
                conn.execute(
                    """UPDATE story_session_bindings
                       SET unbound_at = NULL,
                           bound_at = datetime('now','localtime'),
                           profile_id = ?, user_id = ?, chat_id = ?, flute_conv_id = ?
                       WHERE issue_id = ? AND session_id = ? AND scope = ?
                         AND unbound_at IS NOT NULL""",
                    (profile_id, user_id, chat_id, flute_conv_id,
                     story_id, session_id, scope),
                )
            conn.commit()
            return cur.rowcount > 0

    def unbind_story(
        self,
        chat_id: str,
        user_id: str,
        *,
        scope: str = "internal",
        story_id: Optional[str] = None,
    ) -> int:
        """Mark active binding rows unbound (history preserved via unbound_at)."""
        if not self.db_path:
            return 0
        with self._db_connect() as conn:
            if story_id is not None:
                cur = conn.execute(
                    """UPDATE story_session_bindings
                       SET unbound_at = datetime('now','localtime')
                       WHERE chat_id = ? AND user_id = ? AND issue_id = ?
                         AND scope = ? AND unbound_at IS NULL""",
                    (chat_id, user_id, story_id, scope),
                )
            else:
                cur = conn.execute(
                    """UPDATE story_session_bindings
                       SET unbound_at = datetime('now','localtime')
                       WHERE chat_id = ? AND user_id = ? AND scope = ? AND unbound_at IS NULL""",
                    (chat_id, user_id, scope),
                )
            conn.commit()
            return cur.rowcount

    def restore_active_bindings(self, scope: str = "internal") -> list[dict]:
        """Return active binding rows for startup recovery of the hot map."""
        if not self.db_path:
            return []
        with self._db_connect() as conn:
            rows = conn.execute(
                """SELECT issue_id AS story_id, profile_id, user_id, chat_id, scope, flute_conv_id
                   FROM story_session_bindings
                   WHERE scope = ? AND unbound_at IS NULL
                   ORDER BY bound_at ASC""",
                (scope,),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_sessions_for_story(self, story_id: str) -> list[dict]:
        """List sessions (internal + flute) that processed *story_id*."""
        if not self.db_path:
            return []
        with self._db_connect() as conn:
            rows = conn.execute(
                """SELECT b.issue_id AS story_id, b.session_id, b.profile_id, b.user_id,
                          b.chat_id, b.scope, b.flute_conv_id,
                          b.bound_at, b.unbound_at,
                          s.created_at AS session_created_at,
                          s.message_count AS session_message_count
                   FROM story_session_bindings b
                   LEFT JOIN sessions s ON s.id = b.session_id
                   WHERE b.issue_id = ?
                   ORDER BY b.bound_at ASC""",
                (story_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_story_bindings(
        self, story_id: str, include_unbound: bool = False
    ) -> list[dict]:
        """Return binding records for *story_id* (active only by default)."""
        if not self.db_path:
            return []
        with self._db_connect() as conn:
            if include_unbound:
                rows = conn.execute(
                    """SELECT issue_id, session_id, profile_id, user_id, chat_id,
                              scope, flute_conv_id, bound_at, unbound_at
                       FROM story_session_bindings
                       WHERE issue_id = ?
                       ORDER BY bound_at ASC""",
                    (story_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT issue_id, session_id, profile_id, user_id, chat_id,
                              scope, flute_conv_id, bound_at, unbound_at
                       FROM story_session_bindings
                       WHERE issue_id = ? AND unbound_at IS NULL
                       ORDER BY bound_at ASC""",
                    (story_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    def list_stories_for_session(self, session_id: str) -> list[dict]:
        """Return the stories a session has been bound to (incl. unbound history)."""
        if not self.db_path:
            return []
        with self._db_connect() as conn:
            rows = conn.execute(
                """SELECT issue_id AS story_id, scope, flute_conv_id, bound_at, unbound_at
                   FROM story_session_bindings
                   WHERE session_id = ?
                   ORDER BY bound_at ASC""",
                (session_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    @property
    def active_count(self) -> int:
        """Number of active (unsealed) sessions."""
        return len(self._sessions)

    # ── DB queries ──────────────────────────────

    def _db_find_active(
        self,
        profile_id: str,
        user_id: str,
        chat_id: str,
        now: float,
        *,
        topic_id: str = "",
    ) -> Optional[str]:
        """Find an active session in the DB within TTL window.

        A session is 'active' if **all scope columns match** — ``profile_id``
        (which agent), ``user_id`` (who), ``chat_id`` (which conversation),
        ``topic_id`` (which thread of that conversation; 空 = 无话题) —
        and ``ended_at IS NULL`` and ``updated_at`` is within TTL.

        ``profile_id`` 为空一律不命中（返回 ``None``）：路由前的入站不知道自己是
        哪个智能体，按空 profile 查等于「谁先建谁占坑」。这是本卡的 fail-closed
        安全底线 —— 空 profile 只能开新会话，不能命中旧会话。

        ``topic_id`` 必须比：群聊里不同话题是**不同对话**，放过它就等于让 B 话题
        读到 A 话题的历史（串线）。老库的 ``topic_id`` 为 ``''`` ⇒ DM 与既有
        无话题会话照旧命中（与接线前逐字一致）。
        """
        if not profile_id:
            return None
        cutoff = now - self.ttl
        cutoff_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cutoff))
        with self._db_connect() as conn:
            # Four-column scope (migration 027 + 话题). Use > (strict) so ttl=0
            # correctly creates new sessions.
            row = conn.execute(
                """SELECT id FROM sessions
                   WHERE profile_id = ? AND user_id = ? AND chat_id = ?
                     AND COALESCE(topic_id, '') = ?
                     AND ended_at IS NULL
                     AND updated_at > ?
                   ORDER BY updated_at DESC LIMIT 1""",
                (profile_id, user_id, chat_id, topic_id or "", cutoff_str),
            ).fetchone()
        return row["id"] if row else None

    def _db_find_interrupted(
        self,
        profile_id: str,
        user_id: str,
        chat_id: str,
        *,
        topic_id: str = "",
    ) -> Optional[str]:
        """Find an interrupted session (ended_at IS NULL, within recovery window).

        Fallback after _db_find_active fails — recovers sessions that were
        active when the Gateway went down. Lazy recovery: only triggered
        on the first message arrival after restart, not at startup.

        Only sessions younger than ``INTERRUPTED_MAX_AGE`` are recovered.
        Older unsealed sessions are stale (a sealing bug left them open) and
        should NOT be revived — the caller opens a fresh session instead.

        口径与 ``_db_find_active`` 一致：四维一起过滤（含话题），空 profile 不命中。
        """
        if not self.db_path or not profile_id:
            return None
        cutoff = time.time() - INTERRUPTED_MAX_AGE
        cutoff_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cutoff))
        with self._db_connect() as conn:
            row = conn.execute(
                """SELECT id FROM sessions
                   WHERE profile_id = ? AND user_id = ? AND chat_id = ?
                     AND COALESCE(topic_id, '') = ?
                     AND ended_at IS NULL
                     AND updated_at > ?
                   ORDER BY updated_at DESC LIMIT 1""",
                (profile_id, user_id, chat_id, topic_id or "", cutoff_str),
            ).fetchone()
        return row["id"] if row else None

    def _db_insert_session(
        self,
        session_id: str,
        user_id: str,
        chat_id: str,
        chat_type: str,
        profile_id: str,
        *,
        root_session_id: Optional[str] = None,
        parent_session_id: Optional[str] = None,
        topic_id: str = "",
        project_id: str = "",
        generation: int = 1,
        platform: str = "",
    ) -> None:
        """INSERT a new session row.

        ``platform`` = **入站真实平台**（:func:`_inbound_platform`）—— 牧笛入站建出来的
        会话行必须记 ``flute``（issue #107 验收 ④；此前写死 ``feishu``）。缺省 /
        空串 ⇒ ``feishu``（保持既有行口径）。
        """
        platform = (platform or "").strip() or "feishu"
        mode = "daily" if chat_type == "dm" else "group"
        root = root_session_id or session_id
        with self._db_connect() as conn:
            conn.execute(
                """INSERT INTO sessions
                   (id, profile_id, user_id, chat_id, topic_id, project_id,
                    generation, platform, mode, root_session_id, parent_session_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (session_id, profile_id, user_id, chat_id or "", topic_id or "",
                 project_id or "", int(generation or 1),
                 platform, mode, root, parent_session_id),
            )


class _SessionRecord:
    """Internal record for a single session."""

    __slots__ = (
        "session_id", "user_id", "chat_id", "chat_type",
        "last_active", "message_count",
        "root_session_id", "parent_session_id", "end_reason",
        "project_id", "generation",
    )

    def __init__(
        self,
        session_id: str,
        user_id: str,
        chat_id: str,
        chat_type: str = "dm",
        last_active: float = 0.0,
        root_session_id: Optional[str] = None,
        parent_session_id: Optional[str] = None,
        end_reason: Optional[str] = None,
        project_id: str = "",
        generation: int = 1,
    ):
        self.session_id = session_id
        self.user_id = user_id
        self.chat_id = chat_id
        self.chat_type = chat_type
        self.last_active = last_active
        self.message_count = 0
        # 血缘：默认 root = 自身（每个新会话天然是血缘起点）
        self.root_session_id = root_session_id or session_id
        self.parent_session_id = parent_session_id
        self.end_reason = end_reason
        # 项目域与世代（共享会话用；私聊 / 老键恒 "":1）
        self.project_id = project_id
        self.generation = generation


# ═══════════════════════════════════════════════════════
# Soul 加载辅助 · Soul loading helpers
# ═══════════════════════════════════════════════════════

def _load_soul_file(soul_path: str, profile_id: str) -> str:
    """读取单个 soul 文件；成功返回去空白内容，失败/空内容返回空串。"""
    try:
        with open(soul_path, "r") as f:
            content = f.read().strip()
        logger.debug(
            "ContextAssembler: loaded SOUL for %s from %s (%d chars)",
            profile_id, soul_path, len(content),
        )
        return content
    except Exception as exc:
        logger.warning(
            "ContextAssembler: failed to read SOUL for %s from %s: %s",
            profile_id, soul_path, exc,
        )
        return ""


def _load_profile_soul(profile_id: str) -> str:
    """Profile 层 soul：SOUL.md（大写规范名）优先，soul.md（小写，兼容历史文件）兜底。

    Framework souls (souls/{profile_id}.md) 为框架内置层，由 git 管理且规范即小写
    {profile_id}.md —— 只对 profile 层做大小写兼容。路径经 SHEPHERD_HOME 解析。
    """
    from shepherd.paths import get_profile_dir

    profile_dir = get_profile_dir(profile_id)
    for name in ("SOUL.md", "soul.md"):
        path = os.path.join(profile_dir, name)
        if os.path.isfile(path):
            content = _load_soul_file(path, profile_id)
            if content:
                return content
    return ""


# ═══════════════════════════════════════════════════════
# ContextAssembler
# ═══════════════════════════════════════════════════════

class ContextAssembler:
    """Bridge between Gateway and ContextBuilder.

    Assembles the full AgentContext (SOUL, skills, tools, memories,
    history, budget) for each routed profile.

    Args:
        context_builder: A ``ContextBuilder`` instance (from
            ``shepherd.context.builder``).
        skills_dir: Path to the skills directory (for skill index).
    """

    def __init__(
        self,
        context_builder: Any = None,
        *,
        skills_dir: str = "",
        config_loader: Any = None,
    ):
        self.context_builder = context_builder
        self.skills_dir = skills_dir
        self._config_loader = config_loader

    async def assemble(
        self,
        msg: InboundMessage,
        session_id: str,
        profile_id: str,
        *,
        session_history: Optional[list[dict[str, str]]] = None,
        tool_defs: Optional[list[dict[str, Any]]] = None,
        model_name: str = "",           # 模型名（用于 ToolUseEnforcer）
        project_id: str = "",           # 本回合项目域（focus Story 或群绑定）
        repo_paths: tuple[str, ...] | list[str] = (),  # 项目的工程路径（primary 在前）
    ) -> Any:
        """Build the full agent context for one profile.

        Args:
            msg: The canonical inbound message.
            session_id: Active session identifier.
            profile_id: Agent profile name (e.g. ``'<agent-profile>'``).
            session_history: Previous messages from persistent store.
            tool_defs: Tool schemas to inject.
            model_name: Model name (ToolUseEnforcer pack selection).
            project_id: 本回合项目域（``GatewayCore._turn_project_scope``）——
                空串 ⇒ 不读项目级 / 仓库级 ``AGENTS.md``（与 0.7.x 逐字一致）。
            repo_paths: 上述项目的工程路径（``project_paths``，primary 在前）。

        Returns:
            An ``AgentContext`` instance, or a simple dict fallback if
            ContextBuilder is unavailable.
        """
        if self.context_builder:
            # Use the full ContextBuilder pipeline
            try:
                from shepherd.context.builder import AgentContext

                # Load SOUL — framework directory first, profile directory as fallback
                # 框架目录优先 · Framework souls directory takes priority
                soul_md = ""
                _framework_soul = os.path.abspath(os.path.join(
                    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))),
                    "souls", f"{profile_id}.md",
                ))
                if os.path.isfile(_framework_soul):
                    soul_md = _load_soul_file(_framework_soul, profile_id)
                if not soul_md:
                    # Profile 层 — SOUL.md 大写规范优先，soul.md 小写兜底
                    # Profile layer — uppercase SOUL.md first, lowercase soul.md legacy fallback
                    soul_md = _load_profile_soul(profile_id)

                # 团队规范 · AGENTS.md（实例 → profile → 项目 → 仓库）——
                # 加载器自己吞掉所有异常（缺失 / 非普通文件 / 读失败 ⇒ 跳过），
                # 这里再兜一层：**绝不让** AGENTS.md 的问题把上下文拖进 fallback。
                agents_md = ""
                try:
                    from shepherd.context.agents_md import load_agents_md

                    agents_md = load_agents_md(
                        profile_id, project_id, repo_paths=repo_paths
                    )
                except Exception as exc:  # noqa: BLE001 - 团队规范注入失败不得降级上下文
                    logger.warning(
                        "ContextAssembler: AGENTS.md load failed for %s: %s",
                        profile_id, exc,
                    )

                # ── 逐轮事实预取（0.9.0 M5）─────────────────────────────
                # 用户消息进入后、build() 之前算好（设计《0.9.0 自动事实召回》§一）；
                # 空串 ⇒ build 侧一个字节都不加（关闭时与 0.8.3 逐字节一致）。
                # 失败只 warning，不挡本轮（imprint 写穿失败同一原则）。
                semantic_prefetch = ""
                try:
                    semantic_prefetch = await self._prefetch_block(
                        msg, session_id, profile_id
                    )
                except Exception as exc:  # noqa: BLE001 - 预取失败不得挡回合
                    logger.warning(
                        "ContextAssembler: semantic prefetch failed: %s", exc
                    )

                ctx = await self.context_builder.build(
                    soul_md=soul_md,
                    output_rules="",
                    tool_defs=tool_defs,
                    history=session_history,
                    user_id=msg.user_id,
                    agent_profile=profile_id,
                    skills="",
                    event=_event_proxy(msg),
                    model_name=model_name,
                    language=self._get_language(profile_id),
                    mode=self._get_mode(profile_id),
                    agents_md=agents_md,
                    semantic_prefetch=semantic_prefetch,
                )
                return ctx
            except Exception as exc:
                logger.warning(
                    "ContextAssembler: ContextBuilder.build failed: %s — falling back",
                    exc,
                )

        # Fallback: minimal context dict
        return _FallbackContext(
            user_id=msg.user_id,
            profile_id=profile_id,
            content=msg.content,
            history=session_history or [],
            tool_defs=tool_defs or [],
        )

    async def _prefetch_block(
        self,
        msg: InboundMessage,
        session_id: str,
        profile_id: str,
    ) -> str:
        """逐轮事实预取块（0.9.0 M5）—— 返回空串 = 跳过 / 关闭 / 无命中 / 降级.

        设计《0.9.0 · 自动事实召回（per-turn prefetch）》§一–§三：
        query = 最新用户文本（截断 4000 字符）；空 / 纯 ``/`` 命令 / 寒暄确认词
        跳过；**只用户轮**触发（牧笛等系统调度通道不触发）。检索与渲染都在
        :mod:`shepherd.memory.prefetch`，这里只负责「取 query → 算常驻 id 集 →
        调入口函数」三件事，任何失败都返回空串（调用方再兜一层 try/except）。
        """
        builder = self.context_builder
        db_path = getattr(builder, "db_path", "") if builder is not None else ""
        if not db_path:
            # 无 ContextBuilder（fallback 路径 / 测试替身）⇒ 不预取
            return ""

        from ..memory.prefetch import (
            build_prefetch_query,
            prefetch_facts,
            resolve_prefetch_settings,
        )

        query = build_prefetch_query(getattr(msg, "content", ""))
        if not query:
            return ""

        # 只用户轮：牧笛 / 系统调度通道不触发（工具结果与 cron 本就不过这条管线）
        if _inbound_channel(msg) != "human":
            return ""

        try:
            settings = resolve_prefetch_settings(profile_id)
        except Exception as exc:  # noqa: BLE001 - 配置读失败 ⇒ 跳过（不挡回合）
            logger.warning(
                "ContextAssembler: prefetch settings 解析失败（本轮跳过）: %s", exc
            )
            return ""
        if not settings.enabled:
            return ""

        # 常驻注入块 id 集：按注入器同一查询条件重算（不按文本猜）
        resident: set[int] = set()
        injector = getattr(builder, "injector", None)
        if injector is not None and hasattr(injector, "resident_ids"):
            try:
                resident = set(
                    await injector.resident_ids(msg.user_id, profile_id)
                )
            except Exception as exc:  # noqa: BLE001 - 去重降级成空集，不挡预取
                logger.warning(
                    "ContextAssembler: prefetch 常驻 id 集重算失败（按空集继续）: %s",
                    exc,
                )

        result = await prefetch_facts(
            query,
            agent_profile=profile_id,
            user_id=msg.user_id,
            session_id=session_id,
            db_path=db_path,
            backend=getattr(builder, "backend", None),
            resident_ids=resident,
            settings=settings,
        )
        return result.block

    def estimate_tokens(self, ctx: Any) -> int:
        """Estimate token count for *ctx*."""
        if hasattr(ctx, "estimate_tokens"):
            return ctx.estimate_tokens()
        return 100  # minimal fallback

    def _get_language(self, profile_id: str) -> str:
        """Extract language setting from profile config.

        Loads config via ``_config_loader``, reads ``language`` field.
        Falls back to ``"zh"`` if unavailable.
        """
        if not self._config_loader:
            return "zh"
        try:
            config = self._config_loader(profile_id)
            return config.get("language", "zh")
        except Exception:
            return "zh"

    def _get_mode(self, profile_id: str) -> str:
        """Guard mode for prompt boundaries: ``"developer"`` | ``"production"``.

        **单一判据来源** = profile.yaml 顶层显式开关 ``developer_mode``（v2.5）。
        旧机制（profile.yaml / shared.yaml 的顶层 ``mode:`` 键）已废弃：不再读取 ——
        保留两套并行判据必然语义漂移（docs/security/developer-mode.md §五）。
        读失败 / 开关缺省 → ``"production"``（fail-closed）。
        """
        try:
            from ..security.roles import get_profile_developer_mode

            return "developer" if get_profile_developer_mode(profile_id) else "production"
        except Exception:
            return "production"


class _FallbackContext:
    """Minimal context when ContextBuilder is unavailable."""
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)
    @property
    def full_system(self) -> str:
        return getattr(self, "system_prompt", "") or ""
    def estimate_tokens(self) -> int:
        return len(self.content or "") // 4 + 200


class _EventProxy:
    """Adapter to present InboundMessage as a Feishu-like event object
    for ContextBuilder/ModeClassifier compatibility."""
    def __init__(self, msg: InboundMessage):
        self.content = msg.content
        self.chat_id = msg.chat_id
        self.is_group_chat = msg.chat_type == "group"
        self.mentions = msg.mentions
        self.user_id = msg.user_id


def _event_proxy(msg: InboundMessage) -> _EventProxy:
    return _EventProxy(msg)


# ═══════════════════════════════════════════════════════
# GatewayCore
# ═══════════════════════════════════════════════════════

class GatewayCore:
    """6-step message processing pipeline.

    Orchestrates the full lifecycle of an inbound message:

        ① Authenticate  — verify_request (signature validation)
        ② Extract       — message + user parsing
        ③ Route         — dual-mode agent routing（**在建会话之前**：归属只有路由知道）
        ④ Session       — get_or_create per profile (TTL reuse; key = profile×user×chat)
        ⑤ Agent         — LLM reasoning per profile
        ⑥ Deliver       — send response with retry + per-session finalize

    Args:
        adapter: The platform adapter to use for this message.
        router: ``AgentRouter`` instance.
        delivery: ``DeliveryEngine`` instance.
        session_manager: ``SessionManager`` instance.
        context_assembler: ``ContextAssembler`` instance.
        markdown_compat: ``MarkdownCompat`` instance.
        agent_fn: Async callable ``(user_message, config, registry, ...) -> str``
            for executing the agent loop. Defaults to ``shepherd.core.loop.agent_loop``.
        profile_config_loader: Callable ``(profile_id) -> dict`` to load
            profile configuration. Defaults to ``shepherd.config_loader.load_profile_config``.
    """

    def __init__(
        self,
        adapter: PlatformAdapter,
        router: AgentRouter,
        delivery: DeliveryEngine,
        session_manager: SessionManager,
        context_assembler: ContextAssembler,
        markdown_compat: Optional[MarkdownCompat] = None,
        status_reporter: Optional[StatusReporter] = None,
        *,
        agent_fn: Optional[Callable] = None,
        profile_config_loader: Optional[Callable] = None,
        memory_gate: Any = None,
        capacity_manager: Any = None,
        review_agent: Any = None,
        imprint_dispatcher: Any = None,
        skill_candidates: Any = None,
        turn_journal: Any = None,
    ):
        self.adapter = adapter
        self.router = router
        self.delivery = delivery
        self.session_manager = session_manager
        self.context_assembler = context_assembler
        self.markdown_compat = markdown_compat or MarkdownCompat()
        self.reporter = status_reporter or get_reporter()
        self._memory_gate = memory_gate
        self._capacity_manager = capacity_manager
        self._review_agent = review_agent
        # ➕ 刻印异步派发器（缺省 None ⇒ 同步 await，既有流程逐字不变）
        self._imprint_dispatcher = imprint_dispatcher
        # ➕ 出口 B：技能候选队列（缺省 None ⇒ 不产出候选）
        self._skill_candidates = skill_candidates
        # 在途回合台账（GitHub #172）：SIGTERM 中断回合的持久化记录。
        # 直接构造 GatewayCore 时按 session_manager 的库惰性建一个（不跑启动对账），
        # 生产路径由 create_gateway() 传已对账的实例。
        if turn_journal is None and getattr(session_manager, "db_path", None):
            try:
                turn_journal = TurnJournal(session_manager.db_path)
            except Exception as exc:  # noqa: BLE001 - 台账缺省降级，不挡管线
                logger.warning("GatewayCore: turn journal init failed: %s", exc)
                turn_journal = None
        self.turn_journal = turn_journal

        # Lazy import to avoid circular dependency at module level
        self._agent_fn = agent_fn
        self._config_loader = profile_config_loader

        # 防幻觉: 本次消息的 FlowManifest 列表 · Hallucination guard manifests
        self._flow_manifests: list[Any] = []

    def flush_inflight_turns(self, reason: str = "sigterm") -> int:
        """关停收尾：把本进程在途回合同步落成 interrupted（GitHub #172）。

        由信号处理路径调用（``run_feishu._shutdown_handler``），必须在强制退出
        计时器之前完成。有界（仅本进程活跃回合的 UPDATE）且失败不抛 —— 退出
        路径不得因台账失败被卡住。
        """
        journal = getattr(self, "turn_journal", None)
        if journal is None:
            return 0
        try:
            return int(journal.flush_interrupted(reason=reason) or 0)
        except Exception as exc:  # noqa: BLE001 - 关停路径永不抛
            logger.warning("GatewayCore: flush_inflight_turns failed: %s", exc)
            return 0

    def _adapter_owns_channel(self, msg: InboundMessage) -> bool:
        """入站通道是否属于本网关的默认适配器 · Does this channel belong to us?

        ``GatewayCore`` 只持有**一个**适配器（``self.adapter``，见 ``create_gateway``），
        但管线上会流过多个平台的入站消息（飞书 + 牧笛）。此前步骤⑥ 与记忆/审查回执
        **无条件**用 ``self.adapter`` 投递 —— 牧笛会话的 ``chat_id`` 是
        ``dm:shepherd:a:shepherd:b`` 这类**牧笛通道 id**，把它交给飞书发送 API 就是
        拿它当 ``receive_id``：

            HTTP 400 / code=230001 "invalid receive_id"    ← 2026-09-20 事故（docs/contracts/a2a-contract.md §四之二）

        **两道判据，按序命中**（docs/design/flute-adapter.md 补 ①）：

        ① **载荷判据（真源）**：牧笛帧经 ``run_feishu._on_flute_message`` 桥接成
           **飞书形态**入管线（``chat_id = "flute:dm:…"`` + 顶层 ``_flute_original``），
           再交给 ``FeishuAdapter.extract_message`` 解析 —— 因此
           ``InboundMessage.platform`` 是**解析它的适配器**自报的 ``"feishu"``，
           **证不了**「这条通道属于飞书」。只看 ``platform`` 会把牧笛通道判成
           「本层拥有」⇒ 照旧 400（2026-09-20 07:38 网关实测复发）。
           ⇒ 带 ``_flute_original`` 载荷 / ``flute:`` 前缀的通道 = **牧笛通道**，
           本层只在适配器本身就是牧笛时才投（判据与
           :func:`_inbound_channel` 同源：看载荷，不看平台名字符串）。

        ② **平台自报判据**（飞书人类 / CLI / 测试替身）：``msg.platform`` vs
           ``platform_name()``。**两侧都判得出平台且确实不同** ⇒ 本层不投，
           交给平台调用方用自己的适配器投（牧笛腿：``run_feishu`` 的
           ``_on_flute_message`` 已 ``_deliver_out_async(..., adapter=flute_adapter)``）。

        **人类怎么看到牧笛对端的答话**（判据① 不做隐式投递后的去向）：
        终态消息（``deliver``/``done``/``answer``）的 ``origin`` 若指向人类飞书会话，
        ``build_origin_injection`` 会指示智能体用 ``send_message`` 回人类 ——
        那条路走 ``send_message._send_to_origin()``，用的是 **origin 里的真实
        ``chat_id``**（``feishu:oc_…``），与本节判据无关、也不受本层跳过影响。
        隐式那一路（拿 ``msg.chat_id`` 直接投）对牧笛通道**没有合法收件人**，
        投出去只能是 400 —— 所以**原通道**的正确答案是**不投**，而不是「猜一个 chat_id」。

        🔴 **但不是「就这样算了」**（docs/design/gateway.md §8.2 · 用户裁定 2026-09-20）：
        「不投」只解决了 400，人类**仍然看不见**。判据（通道归谁）与去向（人怎么
        看到）必须**分开**：

            own=True  ⇒ 照旧原通道投（飞书人类 / CLI，逐字不变）
            own=False ⇒ **不投原通道**（会 400），改投本 profile 的
                        ``deployment.home_channel.feishu_chat_id``
                        （:meth:`_deliver_foreign_channel_to_home`），
                        正文带「来源标记」+ 投递层身份前缀，并留痕

        home_channel 也没配（或本层适配器不是飞书）⇒ 才允许 skip，且**必须告警**
        （:meth:`_note_fallback_unavailable`）—— 静默的「没发出去」才是真事故。

        **fail-open 的口子**（都不投 = 可能丢正文，代价高于多投一次）：
        适配器平台为空/非字符串，或判据自身抛错。由 ``_note_foreign_channel_skip``
        留一行痕，保证「不投」不等于「静默」。
        """
        try:
            own = self.adapter.platform_name() or ""
        except Exception as exc:  # noqa: BLE001 - 判不出就按旧行为（不丢正文）
            logger.debug("GatewayCore: channel-ownership probe failed: %s", exc)
            return True
        if not isinstance(own, str) or not own:
            return True  # 判不出适配器平台 ⇒ fail-open

        # ① 载荷判据（真源）：桥接进来的牧笛帧自报 platform="feishu"，只能靠载荷认。
        try:
            src = _inbound_platform(msg)
        except Exception as exc:  # noqa: BLE001 - 判据故障 ⇒ fail-open（不丢正文）
            logger.debug("GatewayCore: inbound-platform probe failed: %s", exc)
            return True
        if not src:
            return True  # 空串 = 判不出平台 ⇒ fail-open（视作同平台，照旧投）
        return src == own

    def _note_foreign_channel_skip(self, msg: InboundMessage, what: str) -> None:
        """非本适配器通道 ⇒ 本层不投递：留一行痕，避免「静默没发出去」。

        痕里报的必须是**入站真实平台**（:func:`_inbound_platform`）—— 桥接牧笛帧
        自报 ``platform='feishu'``，照它打印会得到「belongs to 'feishu', not 'feishu'」
        这种自相矛盾的行（排查时反而误导）。

        ⚠️ docs/design/gateway.md §8.2 之后，本函数**只在回落也不可用**时被调用
        （:meth:`_deliver_foreign_channel_to_home`）—— 正常路径是回落到
        home_channel，那时留下的是 ``fallback …`` 那行痕。
        """
        try:
            src = _inbound_platform(msg) or "?"
            own = self.adapter.platform_name() or "?"
        except Exception:  # noqa: BLE001 - 留痕本身绝不抛
            src, own = "?", "?"
        print(
            f"[gateway] skip {what} delivery: channel {msg.chat_id!r} belongs to "
            f"platform {src!r}, not {own!r} — caller owns delivery",
            flush=True,
        )

    # ── 跨平台回落 · Cross-platform fallback (docs/design/gateway.md §8.2) ────────────

    async def _home_channel_id(self, profile_id: str) -> str:
        """本 profile 的飞书 home channel · This profile's Feishu home channel.

        取值路径 ``deployment.home_channel.feishu_chat_id`` —— 与 ``/homechannel``
        命令、系统通知、learning 任务、牧笛桥接读的是**同一处**（单一真源，
        ``_feishu_bridge._read_profile_home_channel`` 同源）。这里经既有的
        ``profile_config_loader`` 走（不新辟配置入口、不自己解析 YAML）。

        判不出来（未配 / 读不到 / 值非法）⇒ ``""``，由调用方走「skip + 告警」。
        **绝不抛**：回落是兜底路径，兜底自己不能再炸主链路。
        """
        if not profile_id or not isinstance(profile_id, str):
            return ""
        try:
            cfg = await self._load_config(profile_id)
        except Exception as exc:  # noqa: BLE001 - 读不到 = 没配
            logger.debug(
                "GatewayCore: home-channel probe failed for %r: %s", profile_id, exc
            )
            return ""
        if not isinstance(cfg, dict):
            return ""
        deployment = cfg.get("deployment")
        home = deployment.get("home_channel") if isinstance(deployment, dict) else None
        chat_id = home.get("feishu_chat_id", "") if isinstance(home, dict) else ""
        return chat_id.strip() if isinstance(chat_id, str) else ""

    def _note_fallback_unavailable(
        self, msg: InboundMessage, what: str, profile_id: str, own: str
    ) -> None:
        """回落不可用 ⇒ **告警，不得静默** · Warn — never fail silently.

        两种不可用：① 该 profile 没配 ``deployment.home_channel.feishu_chat_id``；
        ② 本层适配器不是飞书（没有能发飞书 ``chat_id`` 的出口）。

        告警必须能直接看出「**哪条**消息没能送到人眼前」—— 否则这条路径的失败
        与「静默跳过」毫无区别，而那正是本卡要修的东西。
        """
        try:
            src = _inbound_platform(msg) or "?"
            mid = getattr(msg, "message_id", "") or "?"
        except Exception:  # noqa: BLE001 - 告警本身绝不抛
            src, mid = "?", "?"
        if own == "feishu":
            reason = (
                f"profile {profile_id!r} has no "
                "deployment.home_channel.feishu_chat_id"
                if profile_id
                else "session has no profile id"
            )
        else:
            reason = (
                f"adapter platform is {own!r}, not 'feishu' — "
                "cannot reach a Feishu chat"
            )
        print(
            f"[gateway] ⚠️ no home_channel fallback for {what}: {reason} — "
            f"message {mid!r} (channel {msg.chat_id!r}, platform {src!r}) "
            f"was NOT delivered to a human",
            flush=True,
        )

    def _summary_reroute_blocked(self, profile_id: str) -> bool:
        """此刻是否处于**汇报回合**（⇒ 不得把对端消息改道给人类）· Reroute blocked?

        🔴 **惰性导入 + 绝不抛**：汇总回合层坏掉 / 被摘除 ⇒ 返回 ``False``
        （= **接线前行为**：照旧回落）。本层是加法，不是替换 —— 主链路的结果
        不因为这个探针而改变。
        """
        try:
            from shepherd.flow import summary_mode

            return bool(summary_mode.reroute_blocked(profile_id or ""))
        except Exception as exc:  # noqa: BLE001 - 探针坏了按接线前处理
            logger.debug("GatewayCore: summary reroute probe failed: %s", exc)
            return False

    def _reroute_refusal_line(self, what: str, profile_id: str) -> str:
        """「已拒绝改道」的一行痕（**不静默**）· One trail line for a refused reroute.

        取不到汇总回合的文案层 ⇒ 用兜底句式（**仍然留痕** —— 静默的「没投出去」
        才是真事故，与 docs/design/gateway.md §8.2 同一纪律）。
        """
        try:
            from shepherd.flow import summary_mode

            return summary_mode.note_reroute_refused(what, profile_id or "")
        except Exception as exc:  # noqa: BLE001 - 留痕本身绝不抛
            logger.debug("GatewayCore: reroute refusal line failed: %s", exc)
            return (
                f"⛔ refused home-channel reroute during the summarise turn for {what or '-'}"
            )

    async def _deliver_foreign_channel_to_home(
        self,
        msg: InboundMessage,
        profile_id: str,
        content: str,
        *,
        what: str,
        kind: str,
    ) -> bool:
        """跨平台入站的正文 ⇒ **回落到本 profile 的飞书 home channel**（本卡①）.

        背景（用户裁定 · 2026-09-20）：牧笛对端发来的消息，智能体的答话此前
        「按通道归属跳过」就**没有下文了** —— 400 是没了，**人类却仍然看不见**。

            [gateway] skip agent response delivery: channel 'flute:dm:…'
                      belongs to platform 'flute', not 'feishu' — caller owns delivery

        ⇒ 判据不变（该通道**不归本层**，拿牧笛 id 当飞书 ``receive_id`` 必 400），
        但**去向**改成：投到该 profile 的 ``home_channel.feishu_chat_id``（人类在
        飞书那边真正看得见的聊天）。判据与去向**分开**：判据问「这条通道归谁」，
        去向答「人怎么看到」。

        复用与不另造：

        - 目标 chat_id 复用 ``deployment.home_channel``（单一真源，见
          :meth:`_home_channel_id`）；
        - 发送复用**投递层** ``self.delivery.deliver(self.adapter, …)`` —— 与
          「网关 → 人类」同一条出口 ⇒ 形态分层、出站身份前缀、系统消息登记、
          审计全部照旧生效。刻意**不走** ``run_feishu._send_home_channel_text``：
          那是**进程退出期**的裸 HTTP 例外（无事件循环、无投递层），在管线里用它
          会**跳过身份前缀**，违反本卡②「身份 + 来源两者都要有」。

        留痕：投出去 ⇒ 一行 ``fallback …``（哪条消息 / 原目标 / 回落点）；
        投不出去 ⇒ :meth:`_note_fallback_unavailable` 的告警（**不静默**）。
        本函数**绝不抛** —— 回落失败只记账，不改动主链路结果。

        Returns:
            ``True`` 表示已投到 home channel；``False`` 表示没投（已留痕/告警）。
        """
        if not content:
            return False
        # ── 🔴 A2A 回合：绝不改道给人类（issue #107）────────────────────────
        # A2A 的产出只以**显式协议 closure**（``declare_closure`` → deliver/answer）
        # 返回给对端；answer 正文 / CoT / memory-gate feedback 都不该落进人类
        # home channel —— 这一轮没有人类在等。判据 = :func:`_inbound_is_a2a`
        # （复用 A2A 角度，不另造一套）；**所有 kind 一律不投**（回执也一样）。
        if _inbound_is_a2a(msg):
            print(
                f"[gateway] ⛔ A2A turn — no home-channel reroute for {what}: "
                f"message {getattr(msg, 'message_id', '?')!r} → {msg.chat_id!r} "
                f"(platform {_inbound_platform(msg) or '?'}, profile {profile_id!r}) "
                f"— A2A output is returned only via explicit protocol closure",
                flush=True,
            )
            return False
        # ── 🔴 被拒不得改道（Flute-4 · 设计 §「对外发送的边界」）──────────
        # 汇报回合内，本体的**回复正文**只面向人类；绑在**对端通道**上的这一条
        # **不得**因为「本层投不出去」就改道给人类 —— 那会把「给其他智能体的消息」
        # 变成「给人类的消息」（污染人类视图 ＋ 让发送方误以为已送达而反复重试）。
        # 实测（2026-09-24）：投给对端的那一条被 409 拒（对话已终态）的同一刻，
        # 本回落**把这同一条正文投给了人类** —— 判据与去向绑在一起太久。
        # ⚠️ 只拦 ``kind == KIND_RESPONSE``（Agent 的回复正文）；框架回执
        #    （记忆闸门 / 审查 / 工具进度）本来就是给人类的告知，**逐字不变**。
        # ⚠️ 非汇报回合 ⇒ 逐字保持接线前行为（docs/design/gateway.md §8.2 的裁定不变）。
        if kind == KIND_RESPONSE and self._summary_reroute_blocked(profile_id):
            # 留痕要能**定位**（与 ``fallback …`` 成功行同一纪律）：哪一条 / 原目标是谁 /
            # 哪个 profile —— 否则「有一条没投出去」在现网上查不出是哪条正文。
            detail = (
                f"{what} · message {getattr(msg, 'message_id', '?')!r} "
                f"→ {msg.chat_id!r} (profile {profile_id!r})"
            )
            print(
                f"[gateway] {self._reroute_refusal_line(detail, profile_id)}",
                flush=True,
            )
            return False
        try:
            own = self.adapter.platform_name() or ""
        except Exception as exc:  # noqa: BLE001 - 判不出平台 ⇒ 回落也没出口
            logger.debug("GatewayCore: adapter platform probe failed: %s", exc)
            own = ""

        # home channel 是**飞书** chat id ⇒ 只有飞书适配器发得出去。
        home = await self._home_channel_id(profile_id) if own == "feishu" else ""
        if not home:
            self._note_foreign_channel_skip(msg, what)
            self._note_fallback_unavailable(msg, what, profile_id, own)
            return False

        try:
            src = _inbound_platform(msg) or "?"
        except Exception:  # noqa: BLE001
            src = "?"
        marked = f"{_fallback_source_mark(msg)}\n{content}"
        try:
            results = await self.delivery.deliver(
                self.adapter, home, marked, kind=kind
            )
        except Exception as exc:  # noqa: BLE001 - 回落失败不掀翻主链路
            print(
                f"[gateway] ⚠️ home_channel fallback failed for {what}: "
                f"message {getattr(msg, 'message_id', '?')!r} → home_channel "
                f"{home!r} (profile {profile_id!r}): {exc}",
                flush=True,
            )
            return False

        sent = sum(1 for r in results if getattr(r, "success", False))
        print(
            f"[gateway] fallback {what} delivery: message "
            f"{getattr(msg, 'message_id', '?')!r} was bound for channel "
            f"{msg.chat_id!r} (platform {src!r}) → home_channel {home!r} "
            f"(profile {profile_id!r}) — sent {sent}/{len(results)}",
            flush=True,
        )
        if sent == 0:
            for r in results:
                logger.warning(
                    "GatewayCore: home-channel fallback send failed: %s",
                    getattr(r, "error", ""),
                )
        return sent > 0

    def set_flow_manifests(self, manifests: list[Any]) -> None:
        """设置本次消息的 FlowManifest 列表（由 run_feishu.py 调用）。

        在 process() 之前调用，用于 Post-Loop Guard 交叉验证。
        Set flow manifests for this message (called by run_feishu.py before process()).
        """
        self._flow_manifests = manifests

    def _consume_flow_manifests(self) -> list[Any]:
        """读取并清除本次消息的 manifests（消费一次）。"""
        manifests = self._flow_manifests
        self._flow_manifests = []
        return manifests

    async def _run_processing_hook(self, hook_name: str, *args) -> None:
        """Run an optional adapter processing-status hook, swallowing failures.

        Mirrors Hermes ``_run_processing_hook`` semantics: adapters that do
        not implement the hook (or raise inside it) must never disturb the
        main message flow — a missing method simply means the platform has
        no visible acknowledgement (flute/cli), i.e. capability negotiation
        by method presence.
        """
        hook = getattr(self.adapter, hook_name, None)
        if hook is None:
            return
        try:
            await hook(*args)
        except Exception as exc:
            logger.debug(
                "GatewayCore: %s.%s hook failed (ignored): %s",
                type(self.adapter).__name__, hook_name, exc,
            )

    async def end_session(
        self,
        user_id: str,
        chat_id: str,
        end_reason: str = END_REASON_MANUAL_NEW,
        topic_id: str = "",
    ) -> bool:
        """Force-end the active session for a user+chat(+topic) pair.

        ``topic_id`` 为空 ⇒ 与接线前逐字一致（不按话题收窄）。
        群聊里给话题 ⇒ 只结束**这个话题**的会话（同群其他话题不受影响）。

        Returns True if a session was ended, False if none was active.
        """
        return self.session_manager.end_session(
            user_id, chat_id, end_reason=end_reason, topic_id=topic_id
        )

    # ── 群聊行为口径 · Group chat scope ───────────────────────────────
    @staticmethod
    def _chat_scope(msg: InboundMessage) -> tuple[str, str]:
        """``(会话话题, 话题锚点)`` —— 群聊行为的**唯一**取数点 · Chat scope.

        两件事都来自同一个开关解析器（:mod:`shepherd.gateway.chat_policy`），
        但语义**独立**：

        * ``session_scope: topic`` ⇒ 话题即会话边界（返回 ``msg.topic_id``）；
          ``chat`` ⇒ 整群一个会话（返回空串 ⇒ 会话维度与接线前逐字一致）。
        * ``reply_in_thread`` ⇒ 回复锚点（返回 ``msg.topic_id``，投递层据此进话题）；
          关闭 ⇒ 空串（回复落主线）。

        私聊恒返回 ``("", "")``：DM 没有话题语义，会话与投递行为**逐字不变**。
        """
        if (msg.chat_type or "") != "group":
            return "", ""
        policy = chat_policy.for_chat(msg.chat_type, msg.chat_id)
        topic = str(getattr(msg, "topic_id", "") or "")
        if not topic:
            return "", ""
        session_topic = topic if policy.session_scope == "topic" else ""
        anchor = topic if policy.reply_in_thread else ""
        return session_topic, anchor

    def _project_for_session(self, msg: InboundMessage, topic_id: str) -> str:
        """群话题会话的**项目域** · Project domain for a group-topic session.

        只有「群聊 + 话题会话」才需要项目维度（私聊 / 整群共享会话的键里没有
        project）。未绑定 / 表缺 / 库坏 ⇒ ``''`` ⇒ ``SessionManager`` 走**现有键**
        （per-user）—— 未绑定是正常状态，绝不因此拒绝消息。

        解析走 ``SessionManager.resolve_project``（读**本库**的 ``project_groups``）：
        会话在哪个库解析项目就在哪个库解析，避免「会话按 A 库、项目按 B 库」。
        """
        if not topic_id or (msg.chat_type or "") != "group":
            return ""
        try:
            return self.session_manager.resolve_project(msg.chat_id)
        except Exception:  # noqa: BLE001 - 解析失败 = 未绑定，不拦消息
            logger.debug("GatewayCore: project resolve failed", exc_info=True)
            return ""

    def _group_project_id(self, msg: InboundMessage, profile_id: str = "") -> str:
        """群 → 项目绑定的**生效**项目域（受 ``projects.enabled`` 门禁）· Group-bound project.

        读 ``SessionManager.resolve_project``（**本库** ``project_groups``，与会话同库），
        再走 :func:`shepherd.rollout.project_domain` —— 与建会话时**同一个**判据
        （开关关 ⇒ ``''`` ⇒ 与 0.7.x 逐字一致）。
        """
        try:
            bound = self.session_manager.resolve_project(msg.chat_id)
        except Exception:  # noqa: BLE001 - 解析失败 = 未绑定，不挡消息
            logger.debug("GatewayCore: group project resolve failed", exc_info=True)
            return ""
        if not bound:
            return ""
        return rollout_flags.project_domain(bound, agent=profile_id)

    def _turn_project_scope(
        self, msg: InboundMessage, session_id: str, profile_id: str = ""
    ) -> tuple[str, list[str]]:
        """本回合的**项目域** ``(project_id, repo_paths)`` · Project scope of this turn.

        与路径工具**同源**（docs/design/agents-md.md §六：唯一解析入口，不做第二套）——
        真源是 ``flow/projects``（flow.db），`read_file` / `patch` / `search_files` /
        `terminal` 经 ``flow/project_context`` 解析出的项目就是这里这一个：

        ① **会话焦点 Story**（优先，无开关）：``session_manager.session_story_id``
           → ``flow.projects.resolve_story_project`` → ``(project.id, all_paths)``。
           有焦点 Story 就**只**看它的项目 —— 未绑定 / 解析失败都返回 ``('', [])``，
           **不**回落群绑定（同一 Story 上工具也解析不到项目，两边不许分叉）。
        ② **群话题 → 项目绑定**（回落，受 ``projects.enabled`` 门禁）：没有焦点 Story
           时才用；开关关 ⇒ :func:`_group_project_id` 返回 ``''`` ⇒ 0.7.x 逐字不变。

        解析失败 / 库打不开 / 表不存在 ⇒ ``('', [])``（「没有项目上下文」）——
        绝不让一条坏库把上下文拖进 fallback。
        """
        story_id = ""
        try:
            story_id = str(
                self.session_manager.session_story_id(session_id) or ""
            ).strip()
        except Exception:  # noqa: BLE001 - 查焦点失败 = 没有焦点
            logger.debug(
                "GatewayCore: session_story_id failed (session=%s)", session_id, exc_info=True
            )

        if story_id:
            try:
                from shepherd.flow import projects as flow_projects

                story_ctx = flow_projects.resolve_story_project(story_id)
            except Exception:  # noqa: BLE001 - 坏库 ⇒ 没有项目上下文（不 fallback）
                logger.debug(
                    "GatewayCore: resolve_story_project failed (story=%s)",
                    story_id, exc_info=True,
                )
                story_ctx = None
            if story_ctx is None:
                logger.debug(
                    "GatewayCore: 焦点 Story %s 未绑定项目 ⇒ 本回合不注入项目/仓库层", story_id
                )
                return "", []
            bound = self._group_project_id(msg, profile_id)
            if bound and bound != story_ctx.project_id:
                logger.debug(
                    "GatewayCore: 焦点 Story 项目 %s 与群绑定项目 %s 不同 ⇒ 以 Story 为准",
                    story_ctx.project_id, bound,
                )
            return story_ctx.project_id, list(story_ctx.all_paths)

        project_id = self._group_project_id(msg, profile_id)
        if not project_id:
            return "", []
        try:
            from shepherd.flow import projects as flow_projects

            repo_paths = [p.path for p in flow_projects.list_paths(project_id)]
        except Exception:  # noqa: BLE001 - 解析失败 ⇒ 没有项目上下文
            logger.debug(
                "GatewayCore: list_paths failed (project=%s)", project_id, exc_info=True
            )
            return "", []
        return project_id, repo_paths

    async def process(
        self,
        raw_request: dict,
        *,
        steer_text: str | None = None,
        steer_provider: Any = None,
        interrupt_provider: Any = None,
    ) -> list[dict[str, Any]]:
        """Run the full 6-step pipeline.

        Args:
            raw_request: Raw platform event payload.
            steer_text: One-shot mid-turn user message for the running turn
                （steering A+B 档，见 core/loop.py）。默认 ``None`` —— 不传
                时行为与改动前逐字一致。
            steer_provider: 每轮轮询的中途消息供给（网关注入，支持多次注入）。
                两者都只作用于**本次调用**，不改变 session / root（同 turn 注入）。
            interrupt_provider: 中断检查点轮询的供给（C 档显式中断）；非空返回
                即让 agent loop 立刻退出并返回部分结果。默认 ``None``。

        Returns:
            A list of result dicts, one per routed agent:
            ``{profile, session_id, response, warnings}``.
        """
        # ── ① Authenticate ──────────────────────────
        if not await self.adapter.verify_request(raw_request):
            logger.warning("GatewayCore: request failed authentication — dropping")
            return []

        # ── ② Extract ───────────────────────────────
        msg = await self.adapter.extract_message(raw_request)
        user = await self.adapter.extract_user(raw_request)

        # ── Processing-status hooks（收到消息回执）──
        # 平台无关编排层只负责调用钩子；各适配器自行决定表现
        # （feishu → Typing reaction；flute/cli → 默认 no-op 零影响）。
        # try/finally 保证任何出口恰好一次 start + 一次 complete。
        await self._run_processing_hook("on_processing_start", msg)

        # ── 群聊事实登记 + 话题锚点（群聊止血 · 设计见 group_topic）──────────
        # ① 群聊登记：出站层靠它判断「这条发给某个群」⇒ 工具进度在群里静默。
        #    在这里也登记一次（`on_msg` 已登记；两处幂等）—— 换通道 / 直接调
        #    pipeline 的部署同样成立。
        # ② 话题锚点：本条入站所在话题 = 后续**全部**出站的落点（结论 / 分段 /
        #    框架事件）。用 ContextVar（随 `_run_async` 的上下文快照进处理线程）
        #    ⇒ 并行 lane 各自一份，A 话题的回复不会挂进 B 话题。
        #    私聊 topic_id 恒为空 ⇒ 锚点为空 ⇒ 投递层行为与接线前**逐字一致**。
        if (msg.chat_type or "") == "group":
            group_topic.note_group_chat(msg.chat_id)

        # 行为开关（单一解析器 chat_policy）：口径集中在 `_chat_scope` ——
        #  ① 会话话题：session_scope=topic ⇒ 话题即会话边界；chat ⇒ 整群一个会话
        #  ② 话题锚点：reply_in_thread ⇒ 后续出站全部落回本条入站所在话题
        #  私聊两者恒为空 ⇒ 会话与投递行为与接线前**逐字一致**。
        _session_topic, _anchor = self._chat_scope(msg)

        outcome = PROCESSING_SUCCESS
        try:
            with group_topic.anchor(_anchor):
                results = await self._run_processing_pipeline(
                    msg, user, steer_text=steer_text, steer_provider=steer_provider,
                    interrupt_provider=interrupt_provider,
                )
        except Exception:
            outcome = PROCESSING_FAILURE
            raise  # 崩溃兜底（补存 user 消息）已在 pipeline 内完成；此处仅定 outcome
        finally:
            try:
                await self._run_processing_hook(
                    "on_processing_complete", msg, outcome
                )
            finally:
                # 回合边界清理（含异常 / 取消路径）：本回合的入站归属与出站记录
                # 一律清空（GitHub #358）—— 牧笛回合不动作（收尾归 finalize_round）。
                flute_closure.end_human_round()
        return results

    # ── 分身（具现）接线 · Avatar (incarnation) wiring ────────────────
    # 依据：设计文档「本体身份与号数」附录 C（C1 号数 / C2 额度 / C3 队列与活性）
    #      + 设计文档「具现线程模型」§二 / v1.6 §五 4 / v1.9 §三 **D2**。
    #
    # 🔴 **D2 收窄（接线点搬家）** —— 旧形态把 ``on_session_start``
    #    接在 ``SessionManager.get_or_create()`` 上：**每一个会话创建都会 acquire**。
    #    三个后果（卡上的原话）：① 人类会话被纳入一次性具现管理（**不该**）
    #    ② 与「**本体无号、分身有号**」冲突 ③ **真正该管的系统调度路径反而没接**。
    #    新形态：
    #      · **产生** = 具现模块的唤醒入口 :func:`~shepherd.flow.avatar_wake.wake`
    #        （现场 id 与号数由**具现模块**生成；网关**只调用**，不直接调 C4、
    #         更不自造现场）—— 「唤醒入口的调用链」就是新的接线点。
    #      · **人类通道**（本体）**根本不进这条链**（拿不到唤醒源 ⇒ 没有具现）。
    #      · **收尾**仍留在网关（:meth:`_end_avatar_incarnation`）：额度泄漏自检
    #        与历史记录的闭合不能丢，对「未登记」的会话是**幂等空操作**。
    #
    # ⚠️ 治理层失败**绝不阻断**消息处理：分身额度是治理层，网关是业务层 ——
    #    治理层坏了不能让业务层停摆；但必须记 ERROR（**绝不静默**）。

    # ── 跨会话风暴闸（P0 · 设计 §L2.5 兜底）· Storm gate ─────────────────
    # 依据：设计文档「本体唤醒的意义 & Story 派发权」§L2.5 / §L3 关键修正。
    #
    # 🔴 判据**不按「单会话回合数」**（用户实测判定）：每轮都开新 conv ⇒ 每轮的分身
    #    都是新的 ⇒ 那个计数器每轮被重置 ⇒ **永远达不到上限**（拦一个不会累积的量）。
    #    改按 **「同一对智能体在时间窗内的新会话总数」** —— 这个量会累积。
    #
    # 位置：**唤醒具现之前**。熔断期间连号数都不发（不占额度、不入队）——
    # 「停止处理这一对的消息」是裁定原文；发号再拦 = 拦了但资源已经花掉。
    #
    # ⚠️ 只作用于**系统调度通道**（牧笛入站）：跨会话风暴是**智能体之间**的现象。
    #    人类通道不参与 —— 人类给智能体发消息是自己的权利，把它算进「智能体风暴」
    #    既会误伤，也不可解释（人类看不见熔断提示，只会觉得「我的羊不回我了」）。

    def _storm_gate(self, msg, profile_id: str):
        """熔断层判定 · Storm gate for one inbound.

        Returns:
            :class:`~shepherd.gateway.storm_fuse.StormDecision`；不适用
            （人类通道 / 无发送者 / 开关关闭）⇒ ``None``。
        """
        try:
            from . import storm_fuse

            orig = _flute_original(msg)
            if not orig:
                return None                      # 人类通道 ⇒ 不参与
            sender = str(orig.get("sender") or getattr(msg, "user_id", "") or "")
            decision = storm_fuse.note_new_conversation(
                profile_id, sender,
                _flute_conv_id(msg, orig),
                agent=profile_id,
            )
            if not decision.allowed:
                logger.error(
                    "GatewayCore: ⛔ 会话风暴熔断 ⇒ 停止处理这一对 —— pair=%s count=%s "
                    "threshold=%s window=%ss（人工解除后恢复）",
                    decision.pair_key, decision.count, decision.threshold,
                    decision.window_seconds,
                )
            return decision
        except Exception as exc:  # noqa: BLE001 - 熔断层坏掉**不得**让入站停摆
            logger.warning("GatewayCore: storm gate failed (inbound proceeds): %s", exc)
            return None

    def _wake_avatar_incarnation(self, msg, session_id: str, agent: str):
        """系统调度入站 → **唤醒一个一次性具现**（人类通道**不唤醒**）.

        返回 :class:`~shepherd.flow.avatar_wake.WakeResult`；人类通道 → ``None``。

        - **系统调度通道**（牧笛入站）：调**唤醒入口** ``avatar_wake.wake()`` ——
          现场 id（``flute:<uuid4>``）与号数由具现模块生成。超限 → C2 ``deferred``
          + C3 持久队列（**延后但不丢**）；治理关闭 → ``disabled``（现场照给，
          不登记）。**消息一律照常处理**（「丢消息」比「超限」更重）。
        - **人类通道**（飞书 / CLI / mock）：**不唤醒** —— 人类会话是**本体**
          （长期具现）：不记 incarnation、不占额度、不入队、不发号。
        """
        waker = _system_waker(msg)
        # 🔴 **通道置位（P0 · 设计 §L2.5）**：转让类判定（``flow/story_owner``）
        #    必须区分「人类显式指定」与「智能体自行决定」—— 这件事**只有网关知道**
        #    （判据 = 入站是否携带唤醒源载荷），模型自述不算。与归属绑定同一处置位：
        #    都是「这条消息从哪来」的进程级事实。
        outbound_identity.bind_channel(_inbound_channel(msg))
        # 🔴 **归属绑定（docs/design/story-authority.md §八 ① · 对外发起者永远是本体）**：
        #    ``profile_id`` 是这条入站真正归属的本体（路由/审计用）。
        #    先绑归属再清署名 ⇒ 后面的出站消息「**有主、无号**」——
        #    归属**绝不**因为「本条不是分身发的」而丢失（丢了 = 回复又悬空）。
        outbound_identity.bind_host(agent)
        # 🔴 出站身份复位（每条入站都从**本体**开始 · docs/design/gateway.md §8.1）：
        #    人类通道 ⇒ 无号；系统通道若**没真的具现**（deferred / disabled /
        #    refused）⇒ 也无号。复位放在这里而不是「唤醒成功后」—— 因为
        #    「本条入站没有分身」这件事必须先断开上一条的身份，否则上一条的
        #    号数会**静默**染到本条的出站消息上（正是这张卡要修的病）。
        outbound_identity.clear()
        if not waker:
            # 人类通道 = 本体（v1.6 §二）：**无号**。这里不是「少做一步」，
            # 而是「本来就不该有」—— 所以连读库都不读（不 acquire、不查队列）。
            logger.debug(
                "GatewayCore: inbound not system-scheduled → no incarnation "
                "(human channel / 本体无号; session=%s agent=%s)", session_id, agent,
            )
            return None
        if not agent or not session_id:
            return None
        try:
            from shepherd.flow import avatar_lifecycle as avatar_lifecycle
            from shepherd.flow import avatar_wake as avatar_wake

            flute_original = _flute_original(msg)
            story_id = _extract_flute_story_id(msg) or ""
            if not story_id:
                story_id = self.session_manager.session_story_id(session_id)
            flute_conv_id = _flute_conv_id(msg, flute_original) if flute_original else ""
            # 🔴 载荷 = 唤醒源提供的那份（可复现原则：现场只从确定输入开始，
            #    不继承上一个现场）。网关会话 id 是**真实 runtime 会话**
            #    （``sessions.id``）：显式传给唤醒入口并落库到
            #    ``avatar_incarnations.gateway_session_id``（不是现场 id）。
            awakening = avatar_wake.wake(
                waker,
                source=flute_conv_id or msg.chat_id or "",
                agent=agent,
                story_id=story_id or "",
                gateway_session_id=session_id,
                payload={
                    "gateway_session_id": session_id,
                    "message_id": msg.message_id,
                    "chat_id": msg.chat_id,
                    "flute_type": _flute_msg_type(msg),
                    "sender": str(flute_original.get("sender") or msg.user_id or ""),
                    "conversation_id": flute_conv_id,
                },
                scope=avatar_lifecycle.SCOPE_FLUTE,
            )
            logger.info(
                "GatewayCore: system inbound woke an incarnation — scene=%s number=%s "
                "outcome=%s (gateway session=%s agent=%s)",
                awakening.session_id, awakening.number or "-", awakening.outcome,
                session_id, agent,
            )
            # 🔴 出站身份置位（docs/design/gateway.md §8.1 ①）：**真的具现出号数**才置位 ——
            #    推迟 / 关闭 / 拒绝（没有号数）时身份保持「本体」（无号）。
            #    置位后，唤醒段内**所有**经投递层出站的消息都自动带
            #    ``{本体名}·{N}号``（三种 kind 一视同仁，调用点不用各自加）。
            if awakening.incarnated:
                _identity = outbound_identity.set_avatar(agent, awakening.number)
                logger.info(
                    "GatewayCore: outbound identity set to %r (agent=%s number=%s)",
                    _identity, agent, awakening.number,
                )
            return awakening
        except Exception as exc:  # noqa: BLE001 - 治理层失败不阻断业务层
            logger.error(
                "GatewayCore: avatar wake wiring failed (session=%s agent=%s): %s",
                session_id, agent, exc,
            )
            return None

    def _deliver_avatar_incarnation(
        self, awakening: Any, *, failed: bool = False, note: str = "",
        summary: str = "", needs_archive: Any = None, bugs: Any = None,
        archive_evidence: str = "",
    ) -> None:
        """交付一次唤醒（唤醒段结束）· Deliver the wake — release number & quota.

        ``wake`` 的**必配另一半**：只唤醒不交付 ⇒ 号数/额度永久被占 ⇒ 具现系统
        **静默停摆**（这正是本系列在修的病）。

        ⚠️ **交付 ≠ 成功**（术语表 §9）：``failed=True`` 也是交付 —— 异常出口同样
        释放额度（走 C4 的 ``on_session_failed``），否则失败的唤醒永不结束。

        🔴 出站身份也在这里**收束**（docs/design/gateway.md §8.1）：唤醒段结束 ⇒ 号数不再属于
        本进程正在发出的任何消息。放在**最先**（早于 ``awakening is None`` 早退）
        —— 未登记的会话（人类通道）本就是幂等空操作，但**复位不能是空操作**。

        ⚠️ ⚠️ **只清署名，不清归属**（docs/design/story-authority.md §八）：段后那条牧笛回包**仍然
        属于同一个本体** —— 归属跟署名一起被清掉 = 那条消息**无主** = 回复悬空。

        ➕ **交付即回注**（docs/design/story-authority.md §八 ②）：``summary``（唤醒段成果）与
        ``needs_archive`` / ``bugs`` / ``archive_evidence`` 一并交给
        :func:`~shepherd.flow.avatar_wake.deliver` —— 回注在**那边**发生
        （唯一调用点 = 交付出口，三条结束路径都经它 ⇒ 没有调用方能漏掉）。
        """
        outbound_identity.clear()
        if awakening is None:
            return
        try:
            from shepherd.flow import avatar_wake as avatar_wake

            avatar_wake.deliver(
                awakening, failed=failed, note=note, summary=summary,
                needs_archive=needs_archive, bugs=bugs,
                archive_evidence=archive_evidence,
            )
        except Exception as exc:  # noqa: BLE001 - 交付层失败不得抛出（否则额度仍在）
            logger.error(
                "GatewayCore: avatar deliver wiring failed (scene=%s failed=%s): %s",
                getattr(awakening, "session_id", "?"), failed, exc,
            )

    def _mark_handoff_verdict(
        self, awakenings: list[Any], *, needs_archive: Any, evidence: str
    ) -> None:
        """交付**之后**才判得出来的结论要素，补写回当时的回注记录 · Late verdict.

        docs/design/story-authority.md §八 结论④「是否需经验归档」的**真正判据只有一处**：
        记忆闸门（``MemoryGate`` 沉淀了几条）。而闸门在**唤醒段结束之后**才跑 ⇒
        交付那一刻只能写「未判」（``None``）；证据到了再补写 ——
        **绝不先写 False**（那等于替本体下了「不用归档」的结论，经验就白丢了）。

        旁路（失败只记日志，绝不影响回执/投递）。
        """
        if not awakenings or needs_archive is None:
            return
        try:
            from shepherd.flow import avatar_handoff as avatar_handoff

            for awakening in awakenings:
                scene_id = str(getattr(awakening, "session_id", "") or "")
                if not scene_id:
                    continue
                record = avatar_handoff.lookup_by_scene(scene_id)
                if not record:
                    continue
                avatar_handoff.set_verdict(
                    int(record["id"]), needs_archive=needs_archive,
                    archive_evidence=evidence,
                )
        except Exception as exc:  # noqa: BLE001 - 补判是旁路
            logger.debug("GatewayCore: handoff verdict backfill failed: %s", exc)

    async def _run_processing_pipeline(
        self, msg: InboundMessage, user: PlatformUser,
        *,
        steer_text: str | None = None,
        steer_provider: Any = None,
        interrupt_provider: Any = None,
    ) -> list[dict[str, Any]]:
        """Route → per-session agent → gate/review side effects for one message.

        🔴 顺序是「**先路由，再建会话**」：归属（哪个智能体）只有路由回答得了。
        一条入站路由给 N 个智能体 ⇒ N 段独立会话；路由无结果 ⇒ 一段都不建。

        Separated from ``process()`` so the processing-status hooks can be
        wrapped in try/finally exactly once per inbound message.

        ``steer_text`` / ``steer_provider`` / ``interrupt_provider`` 原样透传到
        agent 层（steering + 中断）；不传时全链路与改动前逐字一致。
        """
        results: list[dict[str, Any]] = []
        # 唤醒（具现）按**段**收集：一条入站 N 段会话，每段的唤醒归本段收尾
        # （docs/design/story-authority.md §八 结论④「是否需经验归档」要按现场 id
        #  反查回注记录，不能把 A 段的现场算进 B 段的账）。见循环里的
        # ``delivered_awakenings=[awakening]``。

        # 🔴 回合边界 · 投递归属 ──────────────────────────
        # 「本回合有没有收尾写者」是**回合级**的事实：写者只有牧笛回合的回合边界
        # （``run_feishu._on_flute_message``）。牧笛入站进管线**之前**已在自己的回调里
        # 置位（``flute_closure.begin_round``，随 ``_run_async`` 的上下文交接传进来）
        # ⇒ 走到这里还要处理的是**其余一切入站**（飞书人类、合成接续…）：
        # 本轮**没有写者**，如实标成非牧笛回合 —— 收尾声明由此在**当下**被本地拒绝，
        # 而不是登记下来、等一个永远不会来的写者（那正是「声明静默消失、模型却收到
        # 已声明成功」的成因）。回合类型随上下文传播（``contextvars``）⇒ 与并发的
        # 另一条通道互不串号。
        # ⚠️ **无条件**调用：牧笛回合一进这里就**原样返回**（判据在收尾模块里只有
        #    一份，网关不自己判一遍 —— 否则就是「每处各写一套判据」）。
        flute_closure.begin_human_round()

        # Set chat context on reporter (for Feishu tool progress)
        if hasattr(self.reporter, 'set_chat_id'):
            self.reporter.set_chat_id(msg.chat_id)

        # 🔵 收到消息
        self.reporter.message_received(msg.content or "(empty)")

        # ── ③ Route（**先路由，再建会话**）─────────────────────────────
        # 归属 = 「哪个智能体」，这只有路由回答得了。旧形态「先建会话 → 路由 →
        # 回填 profile」留下两个病：
        #   ① 路由没有结果（就绪通知 / 系统消息）⇒ 每次启动多一条 profile='' 的空壳；
        #   ② 一条消息路由给 N 个智能体 ⇒ N 个 profile 共用同一个会话 id ——
        #      各自的回复写进同一段对话（``load_messages`` 互相可见）＝ 串号。
        # ⇒ 路由在前；会话按 profile **各建一段**（一条入站 ⇒ N 段独立会话）。
        profiles = await self.router.route(msg)
        if not profiles:
            logger.debug("GatewayCore: no profile matched for message %s", msg.message_id)
            return results

        sealed_any = False
        current_session_id = ""
        # 群聊话题 = 会话维度（见 `_chat_scope`：私聊 / session_scope=chat ⇒ 空串）。
        # 🔴 必须在这里算：建会话在**本函数**，`process()` 算的那份是给锚点用的
        #    —— 两处同源同判据（同一个 helper），不会各算一套。
        _topic_for_session, _ = self._chat_scope(msg)
        # 话题归属一致性校验（迁移 030）：同一个话题只属于一个群。
        # 冲突 ⇒ **拒绝处理**（不建会话、不进模型、不回复）并告警 —— 这是跨群串线，
        # 静默放行等于让 A 群读到 B 群的对话。基础设施失败不拦（校验做不了 ≠ 不通过）。
        if _topic_for_session and not self.session_manager.ensure_topic_chat(
            _topic_for_session, msg.chat_id
        ):
            logger.warning(
                "GatewayCore: inbound rejected — topic/chat mismatch "
                "（topic=%s chat=%s message=%s）",
                _topic_for_session, msg.chat_id, msg.message_id,
            )
            return results
        # 项目域：群话题会话键 = 智能体 × 项目 × 话题（未绑定 ⇒ '' ⇒ 回落现有键）
        # 🔴 灰度开关 ``projects.enabled`` 在建会话处按 profile 判定，**不能**提前到
        #    ``_project_for_session``：一条入站可能路由给多个智能体，灰度维度就是
        #    「哪只羊」，提前算会把所有人的项目域一起关掉。关 ⇒ 会话键回落 per-user。
        _project_for_session = self._project_for_session(msg, _topic_for_session)
        # 入站真实平台（牧笛帧桥成飞书形态后 ``msg.platform`` 仍是 feishu ⇒ 不能直接用它）
        _session_platform = _inbound_platform(msg) or "feishu"
        try:
            for profile_id in profiles:
                # ── ⓪ 兜底闸：跨会话风暴熔断（P0 · 设计 §L2.5）─────────────
                # 熔断期间**停止处理这一对的消息**：不发号、不进模型、不回复。
                # 位置在唤醒之前 —— 「发号再拦」等于拦了但资源已经花掉；也放在
                # **建会话之前**：被熔断的入站不该在库里留下会话痕迹。
                storm = self._storm_gate(msg, profile_id)
                if storm is not None and not storm.allowed:
                    logger.warning(
                        "GatewayCore: inbound skipped — pair fused · pair=%s "
                        "(人工解除后恢复 · manual release required)",
                        storm.pair_key,
                    )
                    continue

                # ── ③ Session（本 profile 的独立会话）──────────────────
                # 键 = 智能体 + uid + chat_id（设计 §三.3：会话 / 记忆 / 回执一律写 uid）；
                # ``identity_aliases`` = 双读期旧键（如飞书 open_id），**只用于读**历史会话。
                session_id = self.session_manager.get_or_create(
                    user_id=user.user_id,
                    chat_id=msg.chat_id,
                    chat_type=msg.chat_type,
                    profile_id=profile_id,  # 路由已定 ⇒ 直接建成「本智能体的」会话
                    legacy_user_ids=tuple(getattr(msg, "identity_aliases", ()) or ()),
                    # 群聊话题：不同话题 = 不同会话（私聊恒为空 ⇒ 与接线前逐字一致）
                    # session_scope=chat 时 `_topic_for_session` 为空 ⇒ 整群一个会话
                    topic_id=_topic_for_session,
                    # 项目域：非空 ⇒ 会话键 = 智能体 × 项目 × 话题（多人共享一段对话）
                    # 灰度：``projects.enabled`` 关 ⇒ 不带项目域（回落 per-user 键）。
                    project_id=rollout_flags.project_domain(
                        _project_for_session, agent=profile_id
                    ),
                    # 会话行记录**入站真实平台**（牧笛 ⇒ ``flute``，issue #107 ④）
                    platform=_session_platform,
                )
                current_session_id = session_id

                # 🔄 路由到（单 profile 部署时不需要通知）
                # self.reporter.routing_to(", ".join(profiles))

                # ── ① 产生：系统调度入站 → 唤醒一个一次性具现（人类通道不唤醒）──
                # Creation path: a system-scheduled inbound wakes a one-shot incarnation.
                # 接线点 = **具现模块的唤醒入口**（D2）—— 网关只调用，不自造现场。
                awakening = self._wake_avatar_incarnation(msg, session_id, profile_id)
                processed = False
                deliverable = ""
                try:
                    result = await self._process_for_profile(
                        msg, user, session_id, profile_id,
                        steer_text=steer_text, steer_provider=steer_provider,
                        interrupt_provider=interrupt_provider,
                    )
                    # 🔴 出站身份随成果一起交回（docs/design/gateway.md §8.1）：唤醒段
                    #    （``_deliver_avatar_incarnation``）一结束身份就复位，
                    #    而**牧笛回包在 ``process()`` 返回之后才投**——
                    #    那一条不能靠「寄存器里还剩着」，要显式带着走
                    #    （``_on_flute_message`` 用 ``sender=`` 传给投递层）。
                    if isinstance(result, dict):
                        result["outbound_identity"] = outbound_identity.current()
                        # ➕ 归属一并交回（docs/design/story-authority.md §八 ①）：署名给人类看，
                        #    归属给路由/登记用 —— 两者不互相推导。
                        result["outbound_owner"] = outbound_identity.owner()
                        deliverable = str(result.get("response") or "")
                    processed = True
                finally:
                    # ── ② 交付：唤醒段结束（**失败也是交付** · 术语表 §9）──
                    # Deliver the wake — the segment ends either way; quota never leaks.
                    # ➕ 交付即回注（docs/design/story-authority.md §八 ②）：成果随交付一起走，
                    #    回注在 ``avatar_wake.deliver`` 内部发生（唯一调用点）。
                    self._deliver_avatar_incarnation(
                        awakening,
                        failed=not processed,
                        note="" if processed else "gateway processing failed",
                        summary=deliverable,
                    )
                results.append(result)

                # ── ⑥ 收尾（**本段**会话）：落库 → 封存 → 刻印 → 审查 ────
                # 一条入站 N 段会话 ⇒ 收尾也必须 N 次，各自带自己的 session_id。
                if await self._finalize_profile_session(
                    msg, user, session_id, profile_id, result,
                    delivered_awakenings=(
                        [awakening] if awakening is not None else []
                    ),
                ):
                    sealed_any = True
        except Exception:
            # 崩溃兜底：补存 user 消息到**当前**会话，避免消息丢失
            if current_session_id:
                try:
                    self.session_manager.save_message(
                        current_session_id, "user", msg.content or "(empty)",
                        origin=msg.platform, **_sender_fields(msg, user),
                    )
                except Exception:
                    pass
                # 在途回合台账（GitHub #172）：异常退出 ⇒ 标 interrupted（不伪装完成）
                _journal = getattr(self, "turn_journal", None)
                if _journal is not None:
                    try:
                        _journal.interrupt_session(current_session_id, reason="error")
                    except Exception:
                        pass
            raise

        # ── 容量：封存后按**用户**口径检查（一个入站只跑一次，不按 profile 重复）──
        if sealed_any and self._capacity_manager:
            try:
                archived = await self._capacity_manager.check_and_evict(
                    user_id=user.user_id,
                )
                if archived:
                    logger.info(
                        "CapacityManager: archived %d memories for %s",
                        archived, user.user_id,
                    )
            except Exception as exc:
                logger.warning(
                    "CapacityManager.check_and_evict failed for %s: %s",
                    user.user_id, exc,
                )

        return results

    async def _finalize_profile_session(
        self,
        msg: InboundMessage,
        user: PlatformUser,
        session_id: str,
        profile_id: str,
        result: Any,
        *,
        delivered_awakenings: list[Any],
    ) -> bool:
        """一段（智能体 × 会话）的收尾 · Finalize ONE per-agent session.

        「一条消息 ⇒ N 段会话」把原来的「一次收尾」拆成每段一次：落库、封存、
        刻印、审查都必须跟着**本段**的 ``session_id`` 走 —— 共用一次收尾等于把
        A 的回复写进 B 的会话。

        Args:
            result: 本段 ``_process_for_profile`` 的返回值（assistant 回复在里面）。
            delivered_awakenings: 本段交付过的唤醒（结论④补判按现场 id 反查）。

        Returns:
            本段是否在本次收尾被封存（容量检查据此触发，一个入站只跑一次）。
        """
        # Save user message to DB（延后到本段处理结束后，确保 load 历史时当前消息未落库）
        self.session_manager.save_message(
            session_id, "user", msg.content or "(empty)", origin=msg.platform,
            **_sender_fields(msg, user),
        )

        # Save assistant response and trigger Gate on session end
        sealed = self.session_manager.maybe_end(session_id)

        # GitHub #555：失败回合也落一行 assistant（``error_notice_delivered`` ⇒
        # response 为空；或响应回落文本），但正文是**规范化标记**而不是原始异常
        # —— 明细不进历史、不回灌下一轮上下文（见 :func:`_assistant_history_text`）。
        if isinstance(result, dict) and (
            result.get("response") or result.get("error_notice_delivered")
        ):
            # Save assistant response to DB
            # 发言人 = 本 profile（本体）：共享会话里「智能体的话」与「成员的话」
            # 必须一眼可分，否则回读历史时会把回复当成某个成员说的。
            self.session_manager.save_message(
                session_id, "assistant", _assistant_history_text(result),
                origin=msg.platform,
                sender_id=profile_id, sender_name=profile_id, sender_type="bot",
            )
            if result.get("response"):
                self.reporter.response_ready(chars=len(result["response"]))

        # ── Gate: extract memories after each response ────
        # 回执的**回落落点**（docs/design/gateway.md §8.2）：记忆闸门 / 审查回执在跨平台入站时
        # 也要能落到「本 profile 的飞书 home channel」——先取一次会话的 profile_id
        # （步骤④ 已回填），避免两处各取一遍、口径不一。
        feedback_profile_id = ""
        try:
            feedback_profile_id = (
                self.session_manager.get_session_profile_id(session_id) or ""
            )
        except Exception as exc:  # noqa: BLE001 - 取不到 ⇒ 回落走「未配」告警分支
            logger.debug("GatewayCore: feedback profile probe failed: %s", exc)

        # ── A2A 闸门（issue #108）：对端是智能体的回合默认不刻印 ─────────────
        # 判据 = :func:`_inbound_is_a2a`（Flute 入站 / origin 命中 agent 角度
        # —— 与 #107 同一个闸门判据，不另造）。A2A 是别的智能体的请求 / 摘要，
        # 不是本 profile 的长期记忆 ⇒ 出口 A（事实记忆）与出口 B（技能候选）
        # 都不跑，也不发「💾 记住 N 条」回执。开关 ``memory.imprint.on_a2a``
        # （默认 off）；设为 on 恢复接线前行为。人类回合逐字不变。
        skip_a2a_imprint = _inbound_is_a2a(msg) and not self._imprint_on_a2a(
            profile_id or feedback_profile_id
        )

        # ── 刻印：出口 A（事实记忆）＋ 出口 B（技能候选）────────────────────
        # 🔴 「并产出，不并判定」：一次读会话 ⇒ 两个出口 —— 出口 A 落事实记忆
        #    （既有 ``MemoryGate`` 路径），出口 B 落**技能候选队列**。
        #    🔴 出口 B 失败**绝不**影响出口 A（记忆是资产，候选只是线索）。
        # 🔴 异步化：整段刻印经派发器 —— 宽限期内同步（回执时序与改动前一致），
        #    慢/挂 ⇒ 转后台 ＋ 静默降级 ⇒ **绝不阻塞会话**。
        #    （派发器未接线 = ``None`` ⇒ 退回同步 ``await``，既有流程逐字不变。）
        gate_summary = None  # bilingual summary for Feishu feedback

        # 刻印产出计数（**成功留痕**用 · 本卡补的可观测性缺口）：闸门真跑完才有值。
        imprint_counts: dict[str, int] = {}

        def _memory_store_hint() -> str:
            """记忆落盘位置 · Where memories land —— 留痕必须说清「落到哪」。"""
            try:
                from shepherd.paths import get_memory_db_path

                return get_memory_db_path()
            except Exception:  # noqa: BLE001 - 取不到位置不该影响留痕
                return "(位置未知)"

        def _imprint_outcome(_result: Any) -> str:
            """一次刻印的产出 → 一行（``outcome=done`` 的正文）· One-line outcome."""
            if not imprint_counts:
                return "无沉淀（闸门未运行 / 会话未达门槛）"
            return (
                f"沉淀 {imprint_counts.get('stored', 0)} 条 / "
                f"重复 {imprint_counts.get('duplicates', 0)} 条 / "
                f"过滤 {imprint_counts.get('filtered', 0)} 条 · "
                f"落盘 {_memory_store_hint()}"
            )

        async def _imprint() -> Optional[str]:
            """刻印一段：出口 A → 出口 B → 回执 · One imprint pass."""
            summary = None
            try:
                profile_id = self.session_manager.get_session_profile_id(session_id) or ""
                user_id = user.user_id
                messages = self.session_manager.load_messages(session_id)
                logger.info(
                    "MemoryGate: checking — user_id=%s, messages=%d, has_gate=%s",
                    user_id, len(messages) if messages else 0, bool(self._memory_gate),
                )
                if messages and len(messages) >= 2 and user_id:
                    gate_result = None
                    if self._memory_gate:
                        gate_result = await self._memory_gate.extract(
                            session_id=session_id,
                            messages=messages,
                            profile_id=profile_id,
                            user_id=user_id,
                        )
                    if gate_result is not None:
                        # 成功留痕的产出计数（本卡）：**闸门真跑完**才填 ⇒
                        # outcome=done 那一行里的「沉淀 N 条」有据可查。
                        imprint_counts.update(
                            stored=gate_result.stored,
                            duplicates=gate_result.duplicates,
                            filtered=gate_result.filtered,
                        )
                        logger.info(
                            "MemoryGate: session %s → %d candidates, %d stored, %d duplicates",
                            session_id,
                            len(gate_result.candidates),
                            gate_result.stored,
                            gate_result.duplicates,
                        )
                        # Build bilingual feedback summary
                        if gate_result.stored > 0 or gate_result.duplicates > 0:
                            parts = []
                            if gate_result.stored > 0:
                                parts.append(f"💾 记住 {gate_result.stored} 条 · Stored {gate_result.stored}")
                                # Show preview of what was learned
                                previews = []
                                for c in gate_result.candidates[:3]:
                                    previews.append(f"  • {c.predicate} → {c.object}")
                                if previews:
                                    parts.append("\n".join(previews))
                            if gate_result.duplicates > 0:
                                parts.append(f"🔄 重复 {gate_result.duplicates} · Duplicates {gate_result.duplicates}")
                            if gate_result.filtered > 0:
                                parts.append(f"🗑️ 过滤 {gate_result.filtered} · Filtered {gate_result.filtered}")
                            summary = "\n".join(parts)
                        # ➕ 结论④补判（卡片：见看板卡）：记忆闸门是「是否需经验归档」的
                        #    **唯一判据** —— 它刚跑完 ⇒ 现在才有资格替本体回答这一问。
                        #    沉淀 >0 ⇒ 需要归档（经验确实存在）；0 条 ⇒ 不需要
                        #    （**有证据的否定**，不是猜）。闸门未跑 ⇒ 保持「未判」。
                        self._mark_handoff_verdict(
                            delivered_awakenings,
                            needs_archive=(
                                True if gate_result.stored > 0
                                else False if (gate_result.stored == 0 and gate_result.duplicates == 0)
                                else None
                            ),
                            evidence=(
                                f"记忆闸门：沉淀 {gate_result.stored} 条 / 重复 "
                                f"{gate_result.duplicates} 条 / 过滤 {gate_result.filtered} 条"
                            ),
                        )
                    # ➕ 出口 B（技能候选）：同一次读会话的**正交**产出。
                    #    🔴 只**产候选**、进候选队列 —— 不建技能（生成仍走既有
                    #    SkillCreator ＋ 审批路径）；聚合提炼留在复盘（跨 ≥3 次
                    #    独立会话才算模式）。
                    #    🔴 自兜失败 ⇒ 出口 A 已落库，不受影响。
                    if self._skill_candidates is not None:
                        try:
                            await self._skill_candidates.record_from_session(
                                messages,
                                session_id=session_id,
                                profile_id=profile_id,
                                user_id=user_id,
                            )
                        except Exception as exc:  # noqa: BLE001 - 出口 B 自己兜住
                            logger.warning(
                                "SkillCandidate(exit B) failed for %s - exit A unaffected: %s",
                                session_id, exc,
                            )
            except Exception as exc:
                logger.warning("MemoryGate.extract failed for %s: %s", session_id, exc)

            # ── Send Gate feedback to Feishu (always — this is 生长的一部分) ────
            # 📮 通道归属：本层只投**自己平台**的通道。牧笛会话的 chat_id 交给
            # 飞书 API = code 230001 invalid receive_id（白跑 + 无声失败）。
            if summary and self._adapter_owns_channel(msg):
                try:
                    await self.delivery.deliver(
                        self.adapter, msg.chat_id, summary,
                        kind=KIND_TOOL_PROGRESS,  # 过程信息（记了哪几条）⇒ text 灰字
                    )
                except Exception as exc:
                    logger.debug("Gate feedback delivery failed (non-critical): %s", exc)
            elif summary:
                # 跨平台入站 ⇒ 回落到本 profile 的飞书 home channel（见看板卡），
                # 不再「只跳过」把回执丢掉；回落不可用时由该方法告警。
                await self._deliver_foreign_channel_to_home(
                    msg, feedback_profile_id, summary,
                    what="memory-gate feedback", kind=KIND_TOOL_PROGRESS,
                )
            return summary

        # ── 刻印：职责移交自查（缺省关闭 ⇒ 既有行为逐字不变）───────────────
        # 刻印已改为**独立执行体**时（``deployment.execution_bodies.imprint.enabled``），
        # 网关这一侧**不跑同一件事**：两处并行 = 两套排班各写一份状态
        # （docs/design/learning-loop.md §6.3「与网关解耦」）。
        # 缺省（未配 / 读不到 / 自查失败）一律 False ⇒ 既有路径逐字不变。
        if skip_a2a_imprint:
            # ⚠️ print 级（同「职责移交」一行）：生产看 journald，logger 看不见。
            print(
                "[imprint] skipped — A2A angle "
                f"(profile {(profile_id or feedback_profile_id) or '?'}, "
                f"message {getattr(msg, 'message_id', '?')!r})",
                flush=True,
            )
        elif self._imprint_handed_over(
            feedback_profile_id, fallback=feedback_profile_id
        ):
            # ⚠️ print 级而不是 ``logger.*``：本仓网关不调 ``logging.basicConfig``，
            # 只靠 logger 的痕迹在生产（journald）看不见。「谁没跑」必须看得见。
            print(
                "[imprint] 刻印已移交独立执行体，网关这一侧不跑 · duty handed over "
                "to an independent execution body — not running here",
                flush=True,
            )
        elif self._memory_gate or self._skill_candidates is not None:
            if self._imprint_dispatcher is not None:
                # 🔴 绝不阻塞会话：宽限期内同步，超出转后台（失败静默降级）。
                #    🔴 四结局留痕（``outcome=done|cancelled|failed|timeout``）＋
                #    ``ref=会话`` —— 没有它，「刻印到底成没成、成了几条、落到哪」
                #    在生产日志里查不出来，「未产出」也无法据此补跑。
                gate_summary = await self._imprint_dispatcher.run(
                    _imprint,
                    what="imprint",
                    outcome=_imprint_outcome,
                    ref=session_id,
                )
            else:
                gate_summary = await _imprint()

        # ── Review Agent: fork after every N turns ────
        review_summary = None
        if self._review_agent:
            try:
                profile_id = self.session_manager.get_session_profile_id(session_id) or ""
                user_id = user.user_id

                # Check if review should fire for this turn
                should_review = self._review_agent.should_review(session_id)

                if should_review:
                    session_messages = self.session_manager.load_messages(session_id)
                    if session_messages and len(session_messages) >= 2 and user_id:
                        logger.info(
                            "ReviewAgent: triggering — session=%s turn=%d profile=%s",
                            session_id, self._review_agent.get_turn_count(session_id), profile_id,
                        )
                        review_result = await self._review_agent.review(
                            messages=session_messages,
                            session_id=session_id,
                            profile_id=profile_id,
                            user_id=user_id,
                            gate_summary=gate_summary or "",
                        )
                        if review_result.has_changes:
                            review_summary = (
                                f"🔍 审查完成 · Review complete\n"
                                f"{review_result.summary}"
                            )
                            logger.info(
                                "ReviewAgent: session %s → %d memories, %s",
                                session_id,
                                review_result.memories_added,
                                review_result.skill_ops,
                            )
            except Exception as exc:
                logger.warning("ReviewAgent failed for %s: %s", session_id, exc)

        # ── Send Review feedback to Feishu ────
        if review_summary and self._adapter_owns_channel(msg):
            try:
                await self.delivery.deliver(
                    self.adapter, msg.chat_id, review_summary,
                    kind=KIND_TOOL_PROGRESS,  # 过程信息（审查做了什么）⇒ text 灰字
                )
            except Exception as exc:
                logger.debug("Review feedback delivery failed (non-critical): %s", exc)
        elif review_summary:
            # 同上（审查回执）：跨平台入站 ⇒ 回落到飞书 home channel。
            await self._deliver_foreign_channel_to_home(
                msg, feedback_profile_id, review_summary,
                what="review-agent feedback", kind=KIND_TOOL_PROGRESS,
            )

        # 容量检查**不在这里**：封存是每段会话的事实，而额度是**用户级**的 ——
        # 由一个入站触发 N 次检查等于重复归档同一个人。调用方按 sealed 汇总后跑一次。
        return sealed

    async def _process_for_profile(
        self,
        msg: InboundMessage,
        user: PlatformUser,
        session_id: str,
        profile_id: str,
        *,
        steer_text: str | None = None,
        steer_provider: Any = None,
        interrupt_provider: Any = None,
    ) -> dict[str, Any]:
        """Run agent reasoning and delivery for a single profile.

        ``steer_text`` / ``steer_provider``（steering A+B 档）与
        ``interrupt_provider``（中断 C 档）透传给 agent_fn；默认 ``None`` ⇒
        与改动前逐字一致（worker 空闲路径零回归）。
        """
        result = {
            "profile": profile_id,
            "session_id": session_id,
            "response": "",
            "warnings": [],
            # 结构化结局（设计 docs/design/core-loop.md §十一）：投递层按
            # ``exit_reason`` 分流（正常收尾才加 ✅），外部调用方（如
            # run_feishu 的空回复兜底）也不必再去读模块级全局量。
            "exit_reason": "",
            "tool_counts": {},
            "remaining": 0,
            # 停止原因与工具失败观测（GitHub #135）：不改 ``exit_reason`` 语义。
            "stop_reason": "",
            "tool_failures": 0,
            "last_tool_error": "",
        }

        # ── 在途回合台账（GitHub #172）─────────────────────────────────────
        # 回合开始即落一行 in_flight（用户消息先入台账，不提前写 messages ——
        # 正常回合的「收尾落库」时序逐字不变）。关闭时 flush_interrupted 把它
        # 标成 interrupted 并保留已发生的工具轨迹 / 部分输出。
        _journal = getattr(self, "turn_journal", None)
        _turn_id = ""
        if _journal is not None:
            try:
                _turn_id = _journal.begin_turn(
                    session_id=session_id, profile_id=profile_id,
                    user_content=msg.content or "(empty)", origin=msg.platform,
                    **_sender_fields(msg, user),
                )
            except Exception as exc:  # noqa: BLE001 - 台账失败绝不挡消息
                logger.warning("GatewayCore: turn journal begin failed: %s", exc)
                _turn_id = ""

        # 收尾声明持久化（GitHub #306）：把本轮台账信息绑进回合上下文 ——
        # `declare_closure` 只有看到绑定才会把声明写进 outbox（runtime.db），
        # 回合边界前被 SIGTERM / 硬杀时启动补投据此用同一把 msg_id 幂等补发。
        # 绑定失败不挡消息（声明仍在本回合内存里，行为与打分前逐字一致）。
        _turn_binding_token: Any = None
        if _journal is not None and _turn_id and getattr(_journal, "db_path", None):
            try:
                _turn_binding_token = flute_closure.bind_turn(
                    _turn_id, db_path=_journal.db_path, profile_id=profile_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("GatewayCore: flute closure turn binding failed: %s", exc)

        # Build context — load session history from DB
        session_history = self.session_manager.load_messages(session_id)
        # 共享会话（项目域群话题）：一句混着多人的对话 ⇒ 逐条补发言人前缀，
        # 否则模型会把 A 的话当成 B 说的。私聊 / 老键会话 `shared=False` ⇒ 逐字不变。
        shared_session = self.session_manager.is_shared_session(session_id)
        # 话题历史全不全的判据只在 `group_context` 一处（开关 / 游标 truncated /
        # 本轮同步结果）—— 共享会话才可能有回填，故只对它取。失败 ⇒ 不标注。
        history_notice = ""
        if shared_session:
            session_history = [_with_speaker(m) for m in session_history]
            try:
                from . import group_context as _group_context

                _notice_topic, _ = self._chat_scope(msg)
                history_notice = _group_context.notice_for(
                    _notice_topic, agent=profile_id
                )
            except Exception:  # noqa: BLE001 - 标注失败绝不阻断消息
                history_notice = ""

        # Load profile config to extract model_name for ToolUseEnforcer
        profile_config = await self._load_config(profile_id)
        model_name = profile_config.get("model", {}).get("default", "")

        # ── 回合项目域（docs/design/agents-md.md §六）──────────────────────────
        # 焦点 Story 优先、群绑定回落（尊重 ``projects.enabled``）—— 一轮调一次，
        # 同一份 (project_id, repo_paths) 交给 assemble() → load_agents_md()。
        _project_id, _repo_paths = self._turn_project_scope(msg, session_id, profile_id)

        ctx = await self.context_assembler.assemble(
            msg, session_id, profile_id,
            session_history=session_history if session_history else None,
            tool_defs=None,  # loaded by agent_fn from config
            model_name=model_name,
            project_id=_project_id,
            repo_paths=_repo_paths,
        )

        # ── 重启后的中断回合提示（GitHub #172）───────────────────────────────
        # 上一回合被 SIGTERM / 崩溃打断 ⇒ 把台账摘要注入 system prompt（模型
        # 才看得到「上次干到哪、哪些副作用可能已发生」），新回合正常完成后标记
        # 已注入（只提示一次）。摘要只给模型看，不进用户消息历史。
        _interrupted_turn_id = ""
        if _journal is not None:
            try:
                _interrupted_row = _journal.latest_unsurfaced_interrupted(session_id)
                if _interrupted_row is not None:
                    _notice = format_interrupted_notice(_interrupted_row)
                    if _notice:
                        if hasattr(ctx, "system_parts"):
                            ctx.system_parts.append(_notice)
                        else:
                            ctx.system_prompt = (
                                f"{getattr(ctx, 'system_prompt', '')}\n\n{_notice}"
                            ).strip()
                        _interrupted_turn_id = str(_interrupted_row.get("turn_id") or "")
            except Exception as exc:  # noqa: BLE001 - 提示层失败不挡消息
                logger.warning("GatewayCore: interrupted-turn notice failed: %s", exc)

        # 台账记录器交给 loop（工具轨迹 / 部分输出增量落盘）
        if _journal is not None and _turn_id:
            try:
                ctx.turn_recorder = _journal.recorder(_turn_id)
            except Exception as exc:  # noqa: BLE001
                logger.debug("GatewayCore: turn recorder attach failed: %s", exc)

        # Check for Markdown table violations
        warning = self.markdown_compat.check_table(msg.content)
        if warning:
            result["warnings"].append(warning)

        # ── Flute request 吸入（统一触发源）──
        # 仅 request 建 Story；回复类类型绑既有 Story（见 _flute_request_intake）。
        user_message = msg.content
        if shared_session:
            # 共享会话：本条发言人也带上（历史已经带，当前这条不带 = 模型认不出是谁在问）
            _who = (
                str(getattr(msg, "sender_name", "") or "")
                or str(getattr(user, "display_name", "") or "")
                or str(getattr(msg, "sender_id", "") or "")
                or str(getattr(msg, "user_id", "") or "")
            )
            if _who:
                user_message = f"【{_who}】{user_message}"
            if history_notice:
                # 历史不全就如实说（更早的话没纳入），别让模型以为话题刚开始
                from . import group_context as _group_context

                user_message = _group_context.annotate_turn(
                    user_message, history_notice
                )
        _request_intake = await _flute_request_intake(msg)
        if _request_intake:
            user_message = f"{_request_intake}{user_message}"

        # ── Flute story_id injection ──
        # Extract story_id from Flute message raw_payload and prepend to the
        # user message so the Agent can see which Story it is working for
        # (title + current Flow), and can report progress against it.
        _flute_story_id = _extract_flute_story_id(msg)
        if not _flute_story_id and _flute_msg_type(msg) in _REPLY_TYPES:
            # 回复类类型（deliver/done/feedback/reply/answer）→ 绑到**既有** Story：
            # 载荷没带 story_id 时按 request 的会话键反查，**绝不新建** Story
            # （否则「交付 → 建 Story → 又交付」会无限膨胀）。
            _reply_orig = _flute_original(msg)
            _reply_sender = str(
                _reply_orig.get("sender") or getattr(msg, "user_id", "") or ""
            )
            _flute_story_id = _lookup_story_for_conversation(
                _reply_sender, _flute_conv_id(msg, _reply_orig)
            ) or None
        if _flute_story_id:
            _flute_story_title = _lookup_story_title(_flute_story_id) or _flute_story_id
            # 「当前 Flow」也一并注入（本卡缺陷 2）：执行方**不必从正文猜**脉络 ——
            # 框架按 story_id 从 flow.db 取 `flow` / `flow_status`（与标题同一处读法）。
            # 取不到（Story 不存在 / 读库失败）⇒ 只留 Story 行（**不臆造流程名**）。
            _flute_story_flow = _lookup_story_flow(_flute_story_id)
            _flow_suffix = f" · 当前 Flow: {_flute_story_flow}" if _flute_story_flow else ""
            user_message = (
                f"[📋 Story: {_flute_story_title}{_flow_suffix}]\n"
                f"（本条任务归属 Story `{_flute_story_id}`，推进时请按 Story 记录进度）\n\n"
                f"{user_message}"
            )
            logger.debug("GatewayCore: injected flute story_id=%s into user_message", _flute_story_id)

        # ── Flute story binding (scope='flute', persistent) ──
        # Cross-framework collaboration: record which Shepherd session handled a
        # flute-carrying story so the story↔session view spans frameworks.
        # 跨体系协作绑定：flute 消息携带 story_id 时持久化 scope='flute' 行。
        if _flute_story_id:
            try:
                _raw_payload = getattr(msg, "raw_payload", None) or {}
                _flute_orig = _raw_payload.get("_flute_original") or {}
                # 🔴 变量名**不得**叫 `_flute_conv_id`（docs/design/flute-adapter.md）：那会遮蔽模块级
                #    同名函数，而本函数第 2096 行正是**调用**该函数 —— Python 的作用域
                #    以整个函数为单位 ⇒ 2096 行解析到局部变量（未赋值）⇒
                #    `UnboundLocalError: cannot access local variable '_flute_conv_id'`。
                #    实测影响面：回复类类型（deliver/done/feedback/reply/answer）且载荷
                #    无 story_id 的牧笛入站**全部崩掉**（对端收不到回应）。
                #    静态防线：tests/tools/scan_local_shadowing.py。
                _bound_flute_conv_id = _flute_conv_id(msg, _flute_orig)
                self.session_manager.bind_story(
                    story_id=_flute_story_id,
                    session_id=session_id,
                    profile_id=profile_id,
                    user_id=user.user_id,
                    chat_id=msg.chat_id,
                    scope="flute",
                    flute_conv_id=_bound_flute_conv_id,
                )
            except Exception as exc:
                logger.warning(
                    "GatewayCore: flute story binding persist failed (story=%s): %s",
                    _flute_story_id, exc,
                )

        # ── Origin tracking (return-to-origin closed loop) ──
        # Resolve where this conversation started and set it on the current
        # async task so the send_message tool + Flute adapter can read it at
        # outbound (Layer 1: origin 透传, 纯框架层).
        _origin = resolve_origin(msg)
        set_origin(_origin)

        # Layer 2: closed-loop injection for terminal A2A messages (done/answer)
        # whose origin is a human Feishu chat — tell the LLM to report back to
        # the human instead of replying to the sub-agent.
        _inbound_type = ""
        _raw = getattr(msg, "raw_payload", None) or {}
        if isinstance(_raw, dict) and isinstance(_raw.get("_flute_original"), dict):
            _inbound_type = _raw["_flute_original"].get("type", _raw["_flute_original"].get("msg_type", ""))
        _origin_injection = build_origin_injection(_origin, _inbound_type)
        if _origin_injection:
            user_message = f"{_origin_injection}\n\n{user_message}"
            logger.debug("GatewayCore: injected origin closed-loop rule (origin=%s, type=%s)", _origin, _inbound_type)

        # ── 汇总回合 · 判据 + 进出（docs/design/story-authority.md §6.2 / §6.3）─
        # 最锋利的判据：**本体被唤醒，是因为「有结果要处理」，而不是「有活要干」**。
        # ⇒ 唤醒本体的那一次 run 进入**汇总回合**：只收敛 / 汇报 / 决策下一步，
        #   不下场执行（「本体抢活」的机制来源正是把「信息」当成了「新任务」）。
        #
        # 🔴 判据 = 入站载荷里的**框架标记**（``summary_mode.WAKE_KEY``）：
        #    框架在**造这条消息**时写（分身结论回注，见 run_feishu 的合成入站），
        #    与 ``_flute_original`` **同一处置位** —— 都是「这条消息从哪来」的
        #    进程级事实，模型改不了它（不在提示词里，也不在工具参数里）。
        #
        # 🔴 进 / 出都在**一个入口**（``summary_mode.on_inbound``）：回合是**一次性
        #    临时态**，四条退出路径（人类开口 / 超时 / Story 终态 / 新唤醒）必须
        #    全部落在这一处 —— 判据散在调用方迟早漏一条（漏了退出 = 本体被**粘**在
        #    被限制的状态里，那正是本次回声问题的机制之一）。
        _summary_wake: dict = {}
        _summary_inbound: dict = {}
        try:
            from shepherd.flow import summary_mode as _summary_mode

            _inbound_mark = _summary_mode.wake_from_payload(_raw)
            if _inbound_mark:
                logger.info(
                    "GatewayCore: 唤醒本体 ⇒ 进入汇总回合（只总结、不执行）· "
                    "summarise turn: %s", _summary_mode.describe_wake(_inbound_mark),
                )
            # 一条入站 ⇒ 定回合的进出 + 给出**本次 run 该用的策略载荷**：
            #   唤醒 ⇒ 进入 / 刷新（收窄）；人类开口 ⇒ 立即退出（不收窄，人类优先）；
            #   催 / 常规入站落在已开的回合里 ⇒ 续命 + 仍收窄（可调度、不执行）。
            _summary_inbound = _summary_mode.on_inbound(
                agent=profile_id, raw=_raw if isinstance(_raw, dict) else {}, wake=_inbound_mark,
            )
            _summary_wake = dict(_summary_inbound.get("policy_wake") or {})
        except Exception as exc:  # noqa: BLE001 - 判据层坏掉 ⇒ 按「非汇总回合」跑
            logger.warning(
                "GatewayCore: summary-turn routing failed (run as usual): %s", exc
            )
            _summary_wake = {}
            _summary_inbound = {}

        # ── Post-Loop Guard + Audit Trail ──
        # 如果有 FlowManifest → 使用带审计追踪的 agent loop
        # If manifests exist → use audited agent loop for post-loop guard
        manifests = self._consume_flow_manifests()
        audit_trail: list[Any] = []
        #: 本轮的结构化结局（投递层按它的 exit_reason 分流）· Structured run outcome.
        _outcome: Any = None

        # ── 失败回合的**单条**用户可见出口（GitHub #555）─────────────────────
        # 一个失败的回合只发一条用户可见消息：status 层（飞书人类回合）把友好提示
        # 送到会话 ⇒ 本层抑制 ``(Agent error: …)`` 响应回落；status 层没送到
        # （CLI / 牧笛 / A2A 回合 / 发送失败）⇒ 回落照旧（非飞书平台仍有响应）。
        # 同一回合里重复失败（守卫重试后再挂）**不重复发提示**。
        _failure_noticed = False

        def _failure_response(exc: BaseException, *, retry: bool = False) -> str:
            """失败回合的响应回落文本（提示已送达 ⇒ ``""``）· Fallback response text."""
            nonlocal _failure_noticed
            if not _failure_noticed:
                try:
                    # 严格判定 ``is True``：只有状态层明确回「送到了」才抑制回落。
                    # 替身/桩返回真值对象（如 MagicMock）不算送到 —— 宁可多一条回落，
                    # 也不让用户「什么都收不到」。
                    _failure_noticed = self.reporter.turn_failed(exc) is True
                except Exception as notify_exc:  # noqa: BLE001 - 提示层坏掉不得掩盖原错误
                    logger.warning(
                        "GatewayCore: failure notice failed (fallback to response): %s",
                        notify_exc,
                    )
                if _failure_noticed:
                    logger.info(
                        "GatewayCore: failure notice delivered by status layer — "
                        "response fallback suppressed (profile=%s)", profile_id,
                    )
            if _failure_noticed:
                return ""
            return f"(Agent retry error: {exc})" if retry else f"(Agent error: {exc})"

        # ── 回合根 run（GitHub #610 · docs/design/agent-branches.md §22）──────────
        # 每个**真实入站聊天回合**一条 `kind=manual` / `trigger_kind=manual` 根 run：
        # 驱动 agent loop 之前建 / 领（`create_run` → `claim_run`），离开作用域时收尾
        # （`finish_attempt`）。`subagent` 工具据此把子 run 挂在本回合的根 run 下。
        # owner 只取网关校验后的发送者身份（绝不取模型参数 / 工具入参）；建 / 领 /
        # 收尾失败只记 warning —— 普通聊天照常继续，此时没有 run context，
        # `subagent` 仍 fail closed（不会静默成功）。
        async with _turn_root_run.turn_scope(
            owner_uid=_turn_root_run.turn_owner_uid(msg, user),
            owner_profile=profile_id,
            project_id=_project_id or None,
            request_id=_turn_root_run.turn_request_id(
                turn_id=_turn_id,
                session_id=session_id,
                message_id=str(getattr(msg, "message_id", "") or ""),
            ),
            worker_id=f"gateway:{profile_id}:{os.getpid()}",
        ) as _turn:
            if manifests:
                # 使用审计追踪模式 · Audited mode
                try:
                    _outcome, audit_trail = await self._run_agent_with_audit(
                        user_message, profile_id, session_id, ctx=ctx,
                        steer_text=steer_text, steer_provider=steer_provider,
                        interrupt_provider=interrupt_provider,
                        summary_wake=_summary_wake,
                    )
                    response_text = _outcome_text(_outcome)
                except Exception as exc:
                    logger.error(
                        "GatewayCore: audited agent run failed for %s: %s", profile_id, exc
                    )
                    _turn.mark_failed(
                        _turn_root_run.CODE_TURN_AGENT_ERROR,
                        f"agent loop raised {type(exc).__name__}",
                    )
                    response_text = _failure_response(exc)

                # ── ⑤.5 Post-Loop Guard ──
                retry_used = False
                from shepherd.gateway.post_loop_guard import (
                    GuardDecision,
                    PostLoopGuard,
                    get_audit_logger,
                )

                # 🔴 中断（用户显式 /stop）与**预算耗尽**（max_turns 用尽）都是**合法提前退出**，
                #    不是「声称完成却没做」：两者交回来的都是**中间态 / 部分结果**文字，绝不能走
                #    自查重试 / 追加提醒 —— 重试会用第二份输出**整体覆盖**刚生成的回复，等于把
                #    「已按你的要求停下 / 已跑到预算上限」变成「另一份回复」。
                #    判据来自**结构化结局**（``RunOutcome.exit_reason``，设计 docs/design/core-loop.md
                #    §十一）：不再读模块级 ``last_exit_reason()`` —— 那在同进程并发下会串台。
                #    判定照跑（记录进审计），只是**不据此改动回复** = 降级而非跳过。
                from shepherd.core.loop import EXIT_INTERRUPTED, EXIT_MAX_TURNS_EXHAUSTED

                _exit_reason = getattr(_outcome, "exit_reason", "") or ""
                _interrupted_run = _exit_reason == EXIT_INTERRUPTED
                _exhausted_run = _exit_reason == EXIT_MAX_TURNS_EXHAUSTED

                # 审计器：判定必须落 ``tool_call_audit``（复盘 §三③「测得 0 行」/ §七）。
                # 装配失败**不得**让消息流挂掉 —— 退化成「无审计的守卫」。
                try:
                    guard = PostLoopGuard(audit_logger=get_audit_logger())
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "PostLoopGuard: 审计器装配失败（守卫照跑、判定不落库）: %s", exc
                    )
                    guard = PostLoopGuard()
                # 使用第一个 manifest（最常见场景：一条消息触发一个流程）
                manifest = manifests[0] if manifests else None

                guard_result = guard.check(
                    response_text=response_text,
                    manifest=manifest,
                    audit_trail=audit_trail,
                    session_id=session_id,
                )

                if (
                    guard_result.decision == GuardDecision.RETRY
                    and not retry_used
                    and not _interrupted_run
                    and not _exhausted_run
                ):
                    retry_used = True

                    # ── Step A: 发送审计消息 · Send audit message ──
                    # 走**通道协议**的文本形态（``send_text``）—— 形态由平台适配器决定
                    # （调用方只说「这是一段文本」）；不再直调适配器原语 ``send_message``
                    # （用户原则 2026-09-25：所有出站途径必须统一）。形态与接线前一致
                    # （text），失败仍然只告警不抛出。
                    try:
                        await self.adapter.send_text(
                            msg.chat_id, guard_result.audit_message,
                        )
                    except Exception as exc:
                        logger.warning("Failed to send audit message: %s", exc)

                    # ── Step B: 注入 retry_context 到系统提示词 · Inject retry feedback ──
                    retry_ctx = guard_result.retry_context
                    if hasattr(ctx, 'system_parts'):
                        ctx.system_parts.append(retry_ctx)
                        logger.debug("PostLoopGuard: injected retry_context into system_parts")
                    elif hasattr(ctx, 'system_prompt') and ctx.system_prompt:
                        ctx.system_prompt = ctx.system_prompt + "\n\n" + retry_ctx
                    else:
                        logger.warning("PostLoopGuard: ctx has no full_system or system_prompt to inject retry_context")

                    # ── Step C: 重试 · Retry ──
                    try:
                        _retry_outcome, _retry_trail = await self._run_agent_with_audit(
                            user_message, profile_id, session_id, ctx=ctx,
                            steer_text=steer_text, steer_provider=steer_provider,
                            interrupt_provider=interrupt_provider,
                            summary_wake=_summary_wake,
                        )
                        response_text = _outcome_text(_retry_outcome)
                        _turn.clear_failed()
                    except Exception as exc:
                        logger.error(
                            "GatewayCore: agent retry failed for %s: %s", profile_id, exc
                        )
                        response_text = _failure_response(exc, retry=True)
                        _retry_outcome = None
                        _turn.mark_failed(
                            _turn_root_run.CODE_TURN_AGENT_ERROR,
                            f"agent retry raised {type(exc).__name__}",
                        )

                    # 重试轮的结局**接管**本轮结局：投递层按最后一次 run 的退出原因分流，
                    # 否则「首次预算耗尽 → 重试正常收尾」会被错误的信封盖住。
                    if _retry_outcome is not None:
                        _outcome = _retry_outcome

                    # ── Step D: 重试后再次 Guard 检查 · Retry guard check ──
                    retry_guard_result = guard.check(
                        response_text=response_text,
                        manifest=manifest,
                        audit_trail=locals().get('_retry_trail', []),
                        session_id=session_id,
                    )

                    # 重试轮若同样是**预算耗尽**收尾，交回来的还是中间态 ⇒ 不再硬拦截覆盖
                    # （同一条纪律：拿中间态当最终回复判定是范围失配）。
                    _retry_exhausted = (
                        getattr(_retry_outcome, "exit_reason", None) == EXIT_MAX_TURNS_EXHAUSTED
                    )

                    if retry_guard_result.decision == GuardDecision.PASS or _retry_exhausted:
                        pass  # response_text stays as-is · 保持不变
                    elif retry_guard_result.decision == GuardDecision.APPEND:
                        response_text = response_text + "\n" + retry_guard_result.appendix
                    else:
                        # RETRY or BLOCKED after retry → hard intercept · 硬拦截
                        violations_text = "\n".join(
                            f"- {v.rule_id}: {v.detail}" for v in retry_guard_result.violations
                        )
                        response_text = (
                            "⚠️ 流程验证失败（2次重试未通过）· Flow Verification Failed (2 retries)\n\n"
                            f"违规项 · Violations:\n{violations_text}\n\n"
                            f"原回复（截断）· Original reply (truncated):\n{response_text[:500]}\n\n"
                            "请手动判断是否继续 · Please manually determine whether to continue."
                        )

                elif (
                    guard_result.decision == GuardDecision.APPEND
                    and not _interrupted_run
                    and not _exhausted_run
                ):
                    # R3 警告：追加提醒信息 · Append reminder
                    response_text = response_text + "\n" + guard_result.appendix

                result["response"] = response_text
            else:
                # 无 manifest — 标准执行 · Standard execution
                try:
                    _outcome = await self._run_agent(
                        user_message, profile_id, session_id,
                        ctx=ctx,
                        steer_text=steer_text, steer_provider=steer_provider,
                        interrupt_provider=interrupt_provider,
                        summary_wake=_summary_wake,
                    )
                    result["response"] = _outcome_text(_outcome)
                except Exception as exc:
                    logger.error(
                        "GatewayCore: agent run failed for %s: %s", profile_id, exc
                    )
                    result["response"] = _failure_response(exc)
                    _outcome = None
                    _turn.mark_failed(
                        _turn_root_run.CODE_TURN_AGENT_ERROR,
                        f"agent loop raised {type(exc).__name__}",
                    )

                # ── 覆盖面：未命中流程的普通对话也进「引用物核验」（复盘 §五 P0-B 第 1 条）──
                # 本轮**没有 Flow Manifest** ⇒ 只跑**结构化引用核验**（不碰 R1/R2/R3 的
                # 流程声明检查）。**轨迹三态**（GitHub #366）—— 标准执行的循环同样带回
                # 本轮的调用轨迹（``RunOutcome.tool_call_records``）：
                #   · ``[]`` = 本轮确实零工具调用（**空轨迹**，可证伪 ⇒ 未解析引用物判 MISSING）；
                #   · 非空 = 本轮真实轨迹（与引用物做覆盖比对）；
                #   · ``None`` = 轨迹来源不可得（run 抛异常 / 注入的旧签名替身）⇒ 只记录。
                # 判定照落 ``tool_call_audit``（复盘 §三③：判定必须能复盘）；普通对话的
                # 判定**不改写已生成的回复**（复盘 §七「拦截的代价必须被计价」），只留
                # 一条 warning 让「拦截级判定被记录」在现网看得见。
                _std_trail: list[Any] | None = getattr(_outcome, "tool_call_records", None)
                try:
                    from shepherd.gateway.post_loop_guard import (
                        GuardDecision as _StdDecision,
                        PostLoopGuard as _StdGuard,
                        get_audit_logger as _get_audit_logger,
                    )

                    _std_result = _StdGuard(audit_logger=_get_audit_logger()).check(
                        response_text=result["response"],
                        manifest=None,
                        audit_trail=_std_trail,
                        session_id=session_id,
                    )
                    if _std_result.decision is _StdDecision.RETRY:
                        logger.warning(
                            "PostLoopGuard: 普通对话引用核验命中拦截级判定（记录级，不改写回复）"
                            "· intercept-grade verdict on a non-flow turn: %s",
                            "; ".join(
                                f"{v.rule_id}:{v.evidence or v.tool_name}"
                                for v in _std_result.violations
                            )[:300],
                        )
                except Exception as exc:  # noqa: BLE001 - 核验层坏掉不得影响回复
                    logger.warning(
                        "PostLoopGuard: 普通对话引用核验失败（不影响回复）: %s", exc
                    )
            _turn.note_outcome(getattr(_outcome, "exit_reason", "") or "")

        # ── 失败提示已送达 ⇒ 本层不再产出任何响应文本（GitHub #555）────────────
        # 标在 ``result`` 上给下游看（投递层 / run_feishu 的空回复兜底 / 收尾落库）：
        # 「这一轮没有响应」是**失败提示已经说过了**，不是「模型返回了空内容」——
        # 后面不得再补「空返回解释句 / 异常信封 / ✅ 前缀」，否则同一回合又冒出一条。
        if _failure_noticed:
            result["error_notice_delivered"] = True

        # ── 汇总回合收口（docs/design/story-authority.md §6.3）─────────────────────
        # 一次汇总 run 跑完 ⇒ 三条退出路径的落点：
        #   ② 汇报发出 ⇒ 标记「本轮完成」（**不立即退出**：留追问窗口给人类）
        #   ④ 锚点 Story 已归档 / 交付完成 ⇒ 退出
        #   ③ 顺手惰性清扫超时回合（防「永远待机」）
        # 🔴 只在**本次 run 确实在回合里**时才碰回合态（``_summary_wake`` 为空 ⇒ 跳过）
        #    ⇒ 普通消息 / 分身回复 / 定时结论的路径**逐字不变**（设计 §九 第 7 条）。
        if _summary_wake:
            try:
                from shepherd.flow import summary_mode as _summary_mode

                _summary_close = _summary_mode.on_run_finished(
                    agent=profile_id,
                    wake=_summary_wake,
                    response=result.get("response") or "",
                )
                if _summary_close.get("exit_reason"):
                    logger.info(
                        "GatewayCore: 汇总回合退出（agent=%s reason=%s）· "
                        "summarise turn closed", profile_id, _summary_close["exit_reason"],
                    )
            except Exception as exc:  # noqa: BLE001 - 收口层坏掉不得影响返回值
                logger.warning("GatewayCore: summarise-turn close-out failed: %s", exc)

        # ── 结局落地（结构化）· Publish the structured outcome ──────────────
        # 投递层与外部调用方（run_feishu 的空回复兜底）都读这三个字段，
        # **不再回头读模块级 ``last_exit_reason()``**（并发下会串台）。
        from shepherd.core.loop import (
            EXIT_CONTEXT_OVERFLOW,
            abnormal_exit_envelope,
            empty_reply_text,
        )

        _exit_reason = getattr(_outcome, "exit_reason", "") or ""
        _tool_counts = dict(getattr(_outcome, "tool_counts", {}) or {})
        _outcome_max_turns = int(getattr(_outcome, "max_turns", 0) or 0)
        result["exit_reason"] = _exit_reason
        result["tool_counts"] = _tool_counts
        result["remaining"] = int(getattr(_outcome, "remaining", 0) or 0)
        # 停止原因 + 工具失败计数（GitHub #135）：review 据此区分「模型选择收尾 /
        # 工具出错后立刻收尾 / 预算耗尽 / 强制边界拦截」。``last_tool_error`` 已由
        # loop 截成一行摘要；这里只记一行日志（stop_reason + 计数，不记会话内容）。
        result["stop_reason"] = getattr(_outcome, "stop_reason", "") or ""
        result["tool_failures"] = int(getattr(_outcome, "tool_failures", 0) or 0)
        result["last_tool_error"] = getattr(_outcome, "last_tool_error", "") or ""
        logger.info(
            "GatewayCore: run ended stop_reason=%s exit=%s tool_failures=%d "
            "(profile=%s)",
            result["stop_reason"] or "unknown",
            _exit_reason or "unknown",
            result["tool_failures"],
            profile_id,
        )

        # ── 空返回解释句 · Explanation instead of a blank reply ──────────────
        # 「这一轮什么都没有」在用户侧不能是**空白**：空白既说不出病因，也让人没法
        # 决定下一步。文案走**唯一真源** ``empty_reply_text``（三种病因分开说：
        # 轮次预算耗尽 / 输出预算耗尽 / 真·空）—— 症状与病因不得再对不上。
        # ⚠️ 失败提示已由 status 层送达（``error_notice_delivered``）⇒ 空响应是
        #    **预期**（提示已经说过这一轮挂了），不得再补一句「空回复解释」
        #    —— 那就是又一个第二条消息（GitHub #555）。
        if not (result.get("response") or "").strip() and not result.get(
            "error_notice_delivered"
        ):
            _empty_note = empty_reply_text(
                _exit_reason,
                getattr(_outcome, "finish_reason", "") or "",
                # 畸形 content 拒交付（GitHub #191）也走这条替代路径：
                # 带 stop_reason ⇒ 文案说「畸形文本被拒」而不是「模型返回空内容」。
                stop_reason=result.get("stop_reason") or "",
                # GitHub #286：已执行过工具 ⇒ 文案改说「已生效的部分请核对」，
                # 不再说「the intended work did not run」（那是假话）。
                tool_count=sum(int(v) for v in _tool_counts.values()),
            )
            if _empty_note:
                result["response"] = _empty_note

        # ── 异常出口信封 · Abnormal-exit envelope（⏸ 预算耗尽 / ⏹ 已停止）──────
        # 这两种出口交回来的是**中途叙述**，盖上 ✅ 等于对用户撒谎（GitHub #17 的
        # 主结论）。信封自带结局说明 + 已完成工具摘要 + 下一步，正文原样附后。
        # 正常收尾 ⇒ ``abnormal_exit_envelope`` 返回空串 ⇒ 走下面**原来那条**路径
        # （逐字不变，零回归）。
        _envelope = abnormal_exit_envelope(
            _exit_reason,
            result["response"],
            _tool_counts,
            max_turns=_outcome_max_turns,
        )
        if _envelope and not result.get("error_notice_delivered"):
            result["response"] = _envelope
            logger.info(
                "GatewayCore: abnormal exit %s delivered with envelope "
                "(profile=%s, tools=%d)", _exit_reason, profile_id,
                sum(_tool_counts.values()),
            )

        # Check response for table violations too
        resp_warning = self.markdown_compat.check_table(result["response"])
        if resp_warning:
            result["warnings"].append(resp_warning)

        # ── ⑥ Deliver ───────────────────────────────
        if result["response"]:
            # ✅ 完成前缀注入（v1.2：仅工具代码层注入，模型无任何「请加 ✅」prompt）。
            # 幂等去重（模型若自发写了 ✅ 不再加）+ agent 异常 fallback 不加。
            # 🔴 **异常出口不加 ✅**（``_envelope`` 非空）：预算耗尽 / 中断不是完成，
            #    那是「跑到一半被切断」，加完成标识就是假回执。
            _ack_cfg = ((profile_config.get("runtime") or {}).get("ack") or {})
            if (
                not _envelope
                and _ack_cfg.get("done_prefix", True)
                and not _is_agent_error_text(result["response"])
            ):
                result["response"] = _ensure_done_prefix(result["response"])
            # Auto-detect Markdown → use post+md (Hermes-style inline rendering)
            # Card/interactive is reserved for explicit scenarios (approvals, reports)
            # 形态由投递层按 kind 决定（response ⇒ 内容自动判定，行为与改动前逐字一致）
            # 📮 通道归属（docs/contracts/a2a-contract.md §四之二）：非本适配器的通道**本层不投** —— 牧笛会话的
            # chat_id（dm:…）当飞书 receive_id 必 400（code 230001）；正文由平台
            # 调用方用该平台适配器投（牧笛腿已 await `_deliver_out_async(..., adapter=flute_adapter)`）。
            if not self._adapter_owns_channel(msg):
                # 跨平台入站（牧笛 → 飞书网关）：**原通道不投**（牧笛 id 当飞书
                # receive_id 必 400），改为**回落到本 profile 的飞书 home channel**
                # —— 人类必须看得见（docs/design/gateway.md §8.2）。回落也不可用时才 skip
                # + 告警（不静默）。
                await self._deliver_foreign_channel_to_home(
                    msg, profile_id, result["response"],
                    what="agent response", kind=KIND_RESPONSE,
                )
            else:
                # GitHub #358: 同一 human 回合里 ``send_message`` 已成功发到这个
                # chat ⇒ **抑制 final 文本投递**（否则同一 chat 连发两条近似回复：
                # 两条是两次生成，不是重试）。未发送 / 不同 chat / 工具发送失败
                # ⇒ 照常投递（记录只在发送成功后写入，见 ``tools/send_message``）。
                if _final_text_already_sent(
                    msg.chat_id, result["response"], _envelope
                ):
                    result["final_text_suppressed"] = True
                    print(
                        f"[gateway] ⏭️ final text suppressed — 本回合 send_message "
                        f"已成功发到 {msg.chat_id}（GitHub #358）"
                        f" (profile={profile_id}, chars={len(result['response'])})",
                        flush=True,
                    )
                else:
                    send_results = await self.delivery.deliver(
                        self.adapter, msg.chat_id, result["response"], kind=KIND_RESPONSE
                    )
                    failed = [r for r in send_results if not r.success]
                    if failed:
                        for fr in failed:
                            result["warnings"].append(f"Delivery failed: {fr.error}")

        # ── 回合收尾落账（GitHub #172 / #333）───────────────────────────────
        # 放在本函数唯一出口：所有响应整形（空回复解释 / 异常信封 / 完成前缀）
        # 之后，台账里落的是真正交付给用户的文本；正常 turn 的 messages 落库
        # 时序（_finalize_profile_session）完全未变。
        # 🔴 按 ``RunOutcome.exit_reason`` 分流（GitHub #333）：``context_overflow``
        #    是「问题**没被回答**就被上下文预算截断」，记 ``completed`` 是在台账
        #    里对事实撒谎 ⇒ 用现有 ``interrupt_reason`` 字段记 ``context_overflow``
        #    （无 schema 变更）。其他 exit_reason 语义**逐字不变**。
        if _journal is not None and _turn_id:
            try:
                if _exit_reason == EXIT_CONTEXT_OVERFLOW:
                    _journal.interrupt_turn(
                        _turn_id,
                        reason="context_overflow",
                        assistant_content=result.get("response") or "",
                    )
                else:
                    _journal.complete_turn(
                        _turn_id, assistant_content=result.get("response") or ""
                    )
                if _interrupted_turn_id:
                    _journal.mark_surfaced(_interrupted_turn_id)
            except Exception as exc:  # noqa: BLE001 - 台账失败不挡返回
                logger.debug("GatewayCore: turn journal complete failed: %s", exc)

        if _turn_binding_token is not None:
            try:
                flute_closure.reset_turn(_turn_binding_token)
            except Exception:  # noqa: BLE001 - 清绑定失败不影响返回
                pass

        return result

    async def _run_agent(
        self, user_message: str, profile_id: str, session_id: str,
        ctx: Any = None,
        *,
        steer_text: str | None = None,
        steer_provider: Any = None,
        interrupt_provider: Any = None,
        summary_wake: dict | None = None,
    ) -> Any:
        """Execute the agent loop for a profile.

        Returns:
            :class:`~shepherd.core.loop.RunOutcome` —— **结构化结局**（正文 +
            ``exit_reason`` + 工具计数 + 剩余轮次）。投递层按它分流，不再回头读
            模块级 ``last_exit_reason()``（同进程并发下会串台）。

        Uses the injected *agent_fn* if available; otherwise falls
        back to importing ``shepherd.core.loop.agent_loop_outcome``.
        注入的 agent_fn 是旧签名（返回裸字符串）⇒ 经 :func:`_coerce_outcome`
        归一成 ``RunOutcome``。

        🔴 steering / interrupt 参数**仅在启用时**传参：未启用时不多传任何
        kwarg，注入的 agent_fn 与旧签名逐字兼容（零回归）。

        🔴 ``summary_wake`` 同款纪律（docs/design/story-authority.md §6.2）：**只在本条入站确实是
        「唤醒本体」时**才多传这一个 kwarg —— 非汇总模式的消息与改动前**逐字
        相同**（注入的 agent_fn 也照旧收不到它）。
        """
        # Load profile config
        config = await self._load_config(profile_id)

        kwargs: dict[str, Any] = {
            "profile": profile_id,
            "ctx": ctx,
            "reporter": self.reporter,
            "session_id": session_id,
        }
        if steer_text or steer_provider is not None:
            kwargs["steer_text"] = steer_text
            kwargs["steer_provider"] = steer_provider
        if interrupt_provider is not None:
            kwargs["interrupt_provider"] = interrupt_provider
        if summary_wake:
            # 唤醒本体 ⇒ 汇总模式（只总结、不执行）· Summarise-only turn.
            kwargs["summary_wake"] = summary_wake

        # Get agent function
        agent_fn = self._agent_fn
        if agent_fn is None:
            # 默认装配路径：直接拿**结构化结局**（投递层按 exit_reason 分流）
            from shepherd.core.loop import agent_loop_outcome

            return await agent_loop_outcome(user_message, config, **kwargs)

        # Run — pass ctx for memory + group-aware injection
        # 注入的 agent_fn 是旧签名（返回裸字符串）⇒ 归一成 RunOutcome
        return _coerce_outcome(await agent_fn(user_message, config, **kwargs))

    async def _run_agent_with_audit(
        self, user_message: str, profile_id: str, session_id: str,
        ctx: Any = None,
        *,
        steer_text: str | None = None,
        steer_provider: Any = None,
        interrupt_provider: Any = None,
        summary_wake: dict | None = None,
    ) -> tuple[Any, list[Any]]:
        """Execute agent loop with tool call audit trail · 带审计追踪的 Agent Loop。

        steering / interrupt 参数透传给
        :func:`~shepherd.core.loop.agent_loop_with_audit`；注入落 audit trail
        （``steer_injection``），中断落 ``interrupt``。

        ``summary_wake``（docs/design/story-authority.md §6.2）：非空 ⇒ **汇总模式**（唤醒本体），
        与 :meth:`_run_agent` 同一纪律 —— 只在启用时多传一个 kwarg。

        Returns:
            (outcome, audit_trail): LLM 回复（**结构化结局**，非裸字符串）+
            ToolCallRecord 列表。审计循环目前只有字符串出口（其内部实现是
            :func:`~shepherd.core.loop.agent_loop`），故经 :func:`_coerce_outcome`
            归一 —— 它的退出原因来自同一个 loop 的返回值/模块级兜底。
        """
        # Load profile config
        config = await self._load_config(profile_id)

        # Use audited agent_loop
        from shepherd.core.loop import agent_loop_with_audit

        kwargs: dict[str, Any] = {
            "profile": profile_id,
            "ctx": ctx,
            "reporter": self.reporter,
            "session_id": session_id,
        }
        if steer_text or steer_provider is not None:
            kwargs["steer_text"] = steer_text
            kwargs["steer_provider"] = steer_provider
        if interrupt_provider is not None:
            kwargs["interrupt_provider"] = interrupt_provider
        if summary_wake:
            kwargs["summary_wake"] = summary_wake

        _text, _trail = await agent_loop_with_audit(user_message, config, **kwargs)
        # 审计循环只返回字符串 ⇒ 用**当前上下文**里的结局补齐退出原因（不读模块级量）
        return _coerce_outcome(_text, from_loop=True), _trail

    async def _load_config(self, profile_id: str) -> dict[str, Any]:
        """Load configuration for *profile_id*."""
        loader = self._config_loader
        if loader is None:
            from shepherd.config_loader import load_profile_config
            loader = load_profile_config
        return loader(profile_id)

    def _imprint_handed_over(self, profile_id: str, *, fallback: str = "") -> bool:
        """刻印职责是否已移交独立执行体 · Has the imprint duty been handed over?

        网关侧自查（与 ``learning_task`` 复盘侧同一判据、同一实现
        ``process.execution_body.adopted_by_independent_body``）：命中 ⇒ 本进程
        **不跑**刻印，由独立执行体按槽位承担（两处并行 = 两套排班各写一份状态）。

        四条纪律：
        1. 读配置走**网关自己的** loader（不新辟配置入口）；
        2. **profile 必须先落到一个非空值**：路由已前移到建会话之前（会话行创建时
           就带 profile），正常路径取得到；仍保留「本轮实际路由到的 profile」兜底
           —— 数据修复 / 历史行（早期版本的 `profile_id=''` 空壳）仍可能取不到。
           拿不到落到空串时自查恒为 ``False`` —— 那就是**最危险**的形态：网关照旧
           跑刻印，与独立执行体并行，而现场一声不响（卡片要求「同一职责没有并行
           运行」正是要堵死这条）。故不靠 ``$SHEPHERD_PROFILE`` 的环境兜底当唯一退路。
        3. 缺省 / 读不到 / 未知执行体 / 自查异常 ⇒ ``False``（宁可不接管，
           绝不因为一个自查把既有路径改掉）；
        4. 开关是**部署级**的（``deployment.execution_bodies.imprint.enabled``），
           改它需要重启网关才生效 —— 与独立执行体的部署单元同一时机。

        ``fallback`` = 兜底归属（调用点传本轮路由到的 profile）。判据按**归属**
        成立；本部署是「一网关一 profile」（systemd 每 profile 一个进程），故一轮
        入站只有一个归属 profile。
        """
        try:
            target = (profile_id or fallback or "").strip()
            config = (
                self._config_loader(target) if (self._config_loader and target) else None
            )
            from ..process.execution_body import (
                BODY_IMPRINT,
                adopted_by_independent_body,
            )

            return adopted_by_independent_body(
                BODY_IMPRINT, config=config, profile=target or None
            )
        except Exception as exc:  # noqa: BLE001 - 自查失败不得影响既有路径
            logger.debug("GatewayCore: imprint handover self-check failed: %s", exc)
            return False

    def _imprint_on_a2a(self, profile_id: str) -> bool:
        """A2A 回合是否照常刻印 · Does an A2A turn imprint?（issue #108）

        开关 ``memory.imprint.on_a2a``（默认 off，单一真源 ``DEFAULT_CONFIG``）。
        每次现读（``load_feature_flag``）⇒ 改配置即时生效。
        **读不到 / 值非法 ⇒ 取声明缺省（``False`` = 不刻印 A2A）** —— 与默认
        同向：绝不因探针故障把对端智能体的请求 / 摘要写进长期记忆。
        """
        try:
            from .imprint_async import imprint_on_a2a_enabled

            return bool(imprint_on_a2a_enabled(profile_id or ""))
        except Exception as exc:  # noqa: BLE001 - 判据故障 ⇒ 取缺省（off）
            logger.debug("GatewayCore: imprint on_a2a flag probe failed: %s", exc)
            return False


# ═══════════════════════════════════════════════════════
# Convenience factory
# ═══════════════════════════════════════════════════════

def _reclaim_avatar_orphans(session_manager: "SessionManager") -> None:
    """③ 额度泄漏自检 · Release incarnations whose session is already gone.

    「孤儿」= 分身仍活跃，但它所属的会话已结束 / 根本不存在（崩溃、OOM 后的残留）。
    不释放 → 额度被永久占满 → **整个分身系统静默停摆，而没人会发现**。

    判据由网关注入（``SessionManager.is_session_open``）：接线层在 ``flow`` 层，
    **不越层去读 gateway 的 ``sessions`` 表** —— 那是另一层的事实。

    失败只记日志：巡检是自愈动作，不该阻断网关启动。
    """
    try:
        from shepherd.flow import avatar_lifecycle as avatar_lifecycle

        reclaimed = avatar_lifecycle.reclaim_orphans(
            is_session_open=session_manager.is_session_open,
            emit=False,  # 巡检是自愈，不是业务事件 → 不写业务信号
        )
        if reclaimed:
            logger.warning(
                "GatewayCore: reclaimed %s orphan avatar incarnation(s) at startup",
                len(reclaimed),
            )
    except Exception as exc:  # noqa: BLE001 - 巡检失败不阻断启动
        logger.error("GatewayCore: avatar orphan reclaim failed at startup: %s", exc)


def _reconcile_scope_profiles(
    *,
    bound_profile: str | None,
    profile_names: list[str] | None,
    default_profile: str,
) -> tuple[str, ...]:
    """本进程负责对账的 profile 集合（GitHub #301）· Profiles this gateway reconciles.

    - 独立模式（``mode='standalone'``）：``bound_profile`` —— 只对账本进程服务的
      profile；重启任意 gateway / web runner 不再把其他 profile 的在途回合误标中断。
    - 共享模式：``profile_names``（本网关托管的 profile 集合），兜底
      ``default_profile``；都没有 ⇒ 空元组 ⇒ ``TurnJournal`` 不对账任何行
      （fail-closed：N 个网关 + web runner 共享同一个 ``runtime.db``，绝不做
      进程全局扫描）。
    """
    if bound_profile:
        return (str(bound_profile),)
    names = tuple(str(p) for p in (profile_names or []) if str(p).strip())
    if names:
        return names
    if default_profile:
        return (str(default_profile),)
    return ()


def create_gateway(
    adapter: PlatformAdapter,
    *,
    mode: str = "shared",
    bound_profile: Optional[str] = None,
    db_path: str = "~/.shepherd/data/memory.db",
    runtime_db_path: Optional[str] = None,
    profile_names: Optional[list[str]] = None,
    default_profile: str = "",
    context_builder: Any = None,
    skills_dir: str = "",
    agent_fn: Optional[Callable] = None,
    config_loader: Optional[Callable] = None,
    status_reporter: Optional[StatusReporter] = None,
    memory_gate: Any = None,
    capacity_manager: Any = None,
    review_agent: Any = None,
    imprint_dispatcher: Any = None,
    skill_candidates: Any = None,
    ttl: Optional[int] = None,
) -> GatewayCore:
    """Create a fully-wired GatewayCore with sensible defaults.

    Args:
        adapter: Platform adapter instance.
        mode: ``'shared'`` or ``'standalone'``.
        bound_profile: Required for standalone mode.
        db_path: SQLite database path (used for memories, ContextBuilder).
        runtime_db_path: SQLite database for sessions, messages, idempotency,
            user bindings. Defaults to *db_path* if not set.
        profile_names: Known profile names for routing validation.
        default_profile: Fallback profile for shared mode.
        context_builder: ContextBuilder instance.
        skills_dir: Path to skills directory.
        agent_fn: Custom agent loop function.
        config_loader: Custom config loading function.
        memory_gate: Optional MemoryGate for session-end memory extraction.
        capacity_manager: Optional CapacityManager for memory eviction.
        imprint_dispatcher: Optional ImprintDispatcher — runs the imprint pass off
            the session path (grace window + background hand-off + failure
            degradation). ``None`` keeps the synchronous ``await`` path.
        skill_candidates: Optional SkillCandidateQueue — imprint exit B. The queue
            only *records candidates*; skill generation stays on the existing
            SkillCreator + approval path.

    Returns:
        A ready-to-use ``GatewayCore`` instance.
    """
    _runtime_db = runtime_db_path or db_path
    router = AgentRouter(
        mode=mode,
        bound_profile=bound_profile,
        db_path=_runtime_db,
        profile_names=profile_names,
        default_profile=default_profile,
    )

    delivery = DeliveryEngine()
    session_manager = SessionManager(db_path=_runtime_db, ttl=ttl if ttl is not None else SESSION_TTL)
    # 幂等建表（016 血缘字段 + story_session_bindings）——生产 runtime.db 重启自愈
    # Idempotent schema ensure (016 lineage + story bindings) — self-heals on restart.
    session_manager.ensure_schema()
    # ③ 额度泄漏自检：把「会话已结束/不存在，但分身仍活跃」的孤儿记录释放（重启自愈）。
    # 崩溃 / OOM 留下的残留若不释放 → 额度被**永久占满** → 分身系统**静默停摆**。
    # Quota-leak self-check: reclaim orphan incarnations at startup.
    _reclaim_avatar_orphans(session_manager)
    # 在途回合台账（GitHub #172）：启动时把残留 in_flight 行对账成 interrupted
    # （上一进程被硬杀 / 来不及 flush 的回合）—— 下一回合据此提示「可能有半成品」。
    # 作用域与陈旧窗口（GitHub #301）：只对账本进程负责的 profile，且只处理
    # updated_at 超过保守窗口的残行（多进程共享 runtime.db，绝不做全局扫描）。
    turn_journal = TurnJournal(
        _runtime_db,
        reconcile=True,
        reconcile_profiles=_reconcile_scope_profiles(
            bound_profile=bound_profile,
            profile_names=profile_names,
            default_profile=default_profile,
        ),
    )
    markdown_compat = MarkdownCompat()
    assembler = ContextAssembler(
        context_builder=context_builder,
        skills_dir=skills_dir,
        config_loader=config_loader,
    )

    return GatewayCore(
        adapter=adapter,
        router=router,
        delivery=delivery,
        session_manager=session_manager,
        context_assembler=assembler,
        markdown_compat=markdown_compat,
        status_reporter=status_reporter,
        agent_fn=agent_fn,
        profile_config_loader=config_loader,
        memory_gate=memory_gate,
        capacity_manager=capacity_manager,
        review_agent=review_agent,
        imprint_dispatcher=imprint_dispatcher,
        skill_candidates=skill_candidates,
        turn_journal=turn_journal,
    )
