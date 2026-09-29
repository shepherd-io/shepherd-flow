"""刻印前置规则筛 · Zero-LLM imprint prefilter.

Design: docs/design/session-and-memory.md

为什么有这一层 · Why this layer exists
-------------------------------------
刻印（闸门）在**每次**会话结束都会被唤醒，而一次 LLM 提取的成本与「这一轮
到底有没有新东西值得记」完全无关 —— 寒暄、确认、纯状态回报同样会触发一次
完整提取。本模块用一个纯 Python 的规则门先回答一个问题：

    「这次会话，值不值得调 LLM？」

原则 · Principle
---------------
**规则是「门」，LLM 是「筛」**：门只决定要不要调 LLM；真正提取什么、记不记，
仍然全部由 LLM 闸门（``memory/gate.py``）决定。
⇒ **门宁可放过，不可错杀**：任何拿不准的情形一律放行（过门 ⇒ 调 LLM）。

三层 + 兜底 · Three layers + floor
----------------------------------
- **Layer 0 · 硬跳过**（零成本，不进打分）：轮数 < 2 / 纯寒暄 / 距上次刻印
  过近且无新信号。
- **Layer 1 · 打分**：A +10 · B +5 · C +1 · D +3 · E −5，阈值 8。
  A 类是「近似直接过门」：命中即放行（负分项不得否决显式记忆指令）。
- **Layer 2**：只有过门的会话才调 LLM。
- **兜底**：连续 ``floor_every`` 次评估至少抽取 1 次 —— 不允许永远跳过。

可观测 · Observability
---------------------
- 每次**跳过 / 进入**都记原因（层级 + 得分 + 命中项），一行进 stderr；
- ``stats()`` 给出真实指标：评估数 / 放行数 / **拦截数** / 兜底数 / 命中分布；
- ``recent_decisions()`` 给出最近若干次决定（含完整原因），可被查看。

可开关 / 可摘除 · Toggle & removable
-----------------------------------
``enabled=False`` ⇒ 每次评估直接放行（``layer="disabled"``）＝ 回落「每次都抽」；
``MemoryGate(prefilter_enabled=False)`` ⇒ 闸门完全不调用本层（逐字回落原行为）。
"""

from __future__ import annotations

import json
import re
import sys
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

__all__ = [
    "CLASS_WEIGHTS",
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_FLOOR_EVERY",
    "DEFAULT_MIN_TURNS",
    "DEFAULT_THRESHOLD",
    "IMPRINT_RULES",
    "ImprintPrefilter",
    "PrefilterDecision",
    "PrefilterStats",
    "Rule",
    "is_pure_pleasantry",
]

# ═══════════════════════════════════════════════════════
# 常量（唯一真源）· Constants (single source of truth)
# ═══════════════════════════════════════════════════════

#: 过门阈值 · Pass threshold.
DEFAULT_THRESHOLD = 8

#: 兜底：连续多少次评估至少抽取 1 次 · Floor: at least 1 pass per N evaluations.
DEFAULT_FLOOR_EVERY = 5

#: 距上次刻印「过近」的秒数 · Cooldown after a real imprint.
DEFAULT_COOLDOWN_SECONDS = 60.0

#: 轮数下限（低于此值硬跳过）· Minimum conversation turns.
DEFAULT_MIN_TURNS = 2

#: 保留最近多少条决定（可被查看）· Ring buffer size for the decision log.
MAX_RECENT_DECISIONS = 20

#: 类别权重 · Class weights（A 另有直通规则，见 evaluate）.
CLASS_WEIGHTS: dict[str, int] = {"A": 10, "B": 5, "C": 1, "D": 3, "E": -5}


# ═══════════════════════════════════════════════════════
# 规则表（中英对等）· Rule table (bilingual, parity required)
# ═══════════════════════════════════════════════════════


@dataclass(frozen=True)
class Rule:
    """一条前置规则 · One prefilter rule.

    ``kind``:
      · ``"phrase"``     — 关键词/短语命中（中文子串、英文词边界）
      · ``"regex"``      — 形状匹配（路径 / URL / 数字+单位 / 时间）
      · ``"structural"`` — 结构信号（重试 / 审批 / Story / 纯寒暄 / 纯代码块…）

    中英必须对等：同一语义的两种语言写法都要在表里（``zh`` / ``en``）。
    """

    name: str
    cls: str
    kind: str = "phrase"
    zh: tuple[str, ...] = ()
    en: tuple[str, ...] = ()

    def label(self) -> str:
        return f"{self.cls}.{self.name}"


def _rule(name: str, cls: str, zh: Sequence[str], en: Sequence[str]) -> Rule:
    assert zh and en, f"规则 {name} 必须中英对等（不能只有一种语言）"
    return Rule(name=name, cls=cls, kind="phrase", zh=tuple(zh), en=tuple(en))


#: A 类 —— 近似直接过门 · Class A (near-direct pass).
A_RULES: tuple[Rule, ...] = (
    _rule(
        "memory_directive", "A",
        ["记住", "记一下", "记下来", "记着", "别忘"],
        ["remember", "note that", "note this", "keep in mind",
         "don't forget", "don’t forget", "make a note"],
    ),
    _rule(
        "time_extension", "A",
        ["以后", "下次", "从现在起", "每次", "往后", "今后"],
        ["from now on", "next time", "going forward", "every time", "in the future"],
    ),
    _rule(
        "correction", "A",
        ["不对", "不是这样", "应该是", "我说的是", "我不是说", "搞错", "改成"],
        ["that's wrong", "that’s wrong", "not correct", "it should be",
         "i meant", "actually it's", "actually it’s"],
    ),
    _rule(
        "preference", "A",
        ["我喜欢", "我不喜欢", "我习惯", "我倾向", "我的偏好", "我更愿意", "我更喜欢"],
        ["i prefer", "i like", "i don't like", "i don’t like", "i usually",
         "my preference", "i'd rather", "i’d rather"],
    ),
    _rule(
        "identity", "A",
        ["我是", "我在", "我们团队", "我们公司", "我的名字"],
        ["my name is", "i work", "we use", "our team", "we're using", "we’re using"],
    ),
)

#: B 类 —— 异常 / 纠错 / 重试 / 事件 · Class B.
B_RULES: tuple[Rule, ...] = (
    _rule(
        "error", "B",
        ["报错", "异常", "失败", "超时", "崩了"],
        ["error", "exception", "traceback", "failed", "timeout", "crashed"],
    ),
    _rule(
        "approval_rejected", "B",
        ["被拒绝", "已拒绝", "拒绝", "驳回"],
        ["rejected", "denied", "declined"],
    ),
    Rule(name="tool_retry", cls="B", kind="structural"),
    Rule(name="story_event", cls="B", kind="structural"),
    Rule(name="repeated_intent", cls="B", kind="structural"),
)

#: C 类 —— 短会话 / 寒暄 / 距上次过近 · Class C.
C_RULES: tuple[Rule, ...] = (
    Rule(name="short_conversation", cls="C", kind="structural"),
    Rule(name="pleasantry", cls="C", kind="structural"),
    Rule(name="close_to_last_imprint", cls="C", kind="structural"),
)

#: D 类 —— 具体形状（路径 / URL / 数字+单位 / 时间）· Class D.
D_RULES: tuple[Rule, ...] = (
    Rule(
        name="path", cls="D", kind="regex",
        zh=(r"(?:^|\s)(?:\.{0,2}/[\w.\-]+){2,}", r"[A-Za-z]:\\[\w\\.\-]+"),
        en=(r"(?:^|\s)(?:\.{0,2}/[\w.\-]+){2,}", r"[A-Za-z]:\\[\w\\.\-]+"),
    ),
    Rule(
        name="url", cls="D", kind="regex",
        zh=(r"https?://\S+",), en=(r"https?://\S+",),
    ),
    Rule(
        name="api", cls="D", kind="regex",
        zh=(r"\b(?:GET|POST|PUT|PATCH|DELETE)\s+/\S+", r"/open-apis/\S+"),
        en=(r"\b(?:GET|POST|PUT|PATCH|DELETE)\s+/\S+", r"/open-apis/\S+"),
    ),
    Rule(
        name="number_unit", cls="D", kind="regex",
        zh=(r"\d+(?:\.\d+)?\s*(?:ms|秒|分钟|小时|天|次|条|行|个|页|MB|GB|KB|%)",
            r"\d+(?:\.\d+)?\s*(?:ms|s|m|h)\b"),
        en=(r"\d+(?:\.\d+)?\s*(?:ms|seconds?|minutes?|hours?|days?|times?|rows?|items?|MB|GB|KB|%)",
            r"\d+(?:\.\d+)?\s*%"),
    ),
    Rule(
        name="time_expr", cls="D", kind="regex",
        zh=(r"\d{1,2}[:：]\d{2}", r"\d{4}-\d{2}-\d{2}",
            "今天|明天|昨天|后天|本周|这周|下周|上周|本月|下月|周一|周二|周三|周四|周五|周六|周日"),
        en=(r"\d{1,2}:\d{2}", r"\d{4}-\d{2}-\d{2}",
            r"\b(?:today|tomorrow|yesterday|this week|last week|next week|"
            r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"),
    ),
)

#: E 类 —— 负分：纯状态回报 / 纯代码块 / 工具输出回声 · Class E (penalty).
E_RULES: tuple[Rule, ...] = (
    _rule(
        "status_report", "E",
        ["已完成", "搞定了", "我来看看", "我看看", "正在处理"],
        ["done", "completed", "let me check", "looking into it"],
    ),
    Rule(name="code_block_only", cls="E", kind="structural"),
    Rule(name="tool_output_echo", cls="E", kind="structural"),
)

#: 全部规则（按 A → B → C → D → E 顺序）· All rules, in class order.
IMPRINT_RULES: tuple[Rule, ...] = A_RULES + B_RULES + C_RULES + D_RULES + E_RULES


# ── 纯寒暄词表（用于「整句只有寒暄」判定）· Pure-pleasantry vocabulary ──

ZH_PLEASANTRY = (
    "好的", "好吧", "好呀", "好的呀", "好的呢", "嗯嗯", "嗯", "收到", "继续", "谢谢",
    "谢谢啦", "谢谢你", "可以", "没问题", "明白", "明白了", "知道了", "晓得",
    "是的", "对", "对的", "行", "辛苦了", "麻烦你了", "你好", "好",
    "啦", "吧", "呀", "呢",
)
EN_PLEASANTRY = (
    "ok", "okay", "got it", "gotit", "thanks", "thank you", "continue", "sure",
    "yes", "yep", "yeah", "alright", "all right", "fine", "noted", "good",
    "great", "cool", "understood", "roger",
)

_PLEASANTRY_STRIP_RE = re.compile(r"[\s,，。.!！?？~～、：:；;\-—_·・‧（）()\[\]【】\"'’“”]+")
_TOOL_ECHO_LINE_RE = re.compile(r"^\[调用工具\s.*\]$")
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)


def _normalize(text: str) -> str:
    """归一化（小写 + 去标点空白）· Normalize for token stripping."""
    return _PLEASANTRY_STRIP_RE.sub("", str(text or "").lower())


def is_pure_pleasantry(text: str, *, max_len: int = 16) -> bool:
    """整条消息是否**只有**寒暄（可被重复词块耗尽）· Whole-text pleasantry check.

    只会对「短且完全由寒暄词块组成」的文本返回 True —— 「好的，明天继续」这类
    带信息的消息**不会**被判成纯寒暄（宁可放过，不可错杀）。
    """
    norm = _normalize(text)
    if not norm or len(norm) > max_len:
        return False
    tokens = sorted((*ZH_PLEASANTRY, *EN_PLEASANTRY), key=len, reverse=True)
    norm_tokens = [_normalize(t) for t in tokens]
    remaining = norm
    guard = 0
    while remaining:
        guard += 1
        if guard > 20:
            return False
        for tok in norm_tokens:
            if tok and remaining.startswith(tok):
                remaining = remaining[len(tok):]
                break
        else:
            return False
    return True


# ── 英文短语 → 词边界正则 · English phrases → word-boundary regex ──

def _en_pattern(phrases: Sequence[str]) -> Optional[re.Pattern[str]]:
    if not phrases:
        return None
    parts = [re.escape(p) for p in phrases]
    return re.compile(r"(?<![A-Za-z])(?:" + "|".join(parts) + r")(?![A-Za-z])", re.IGNORECASE)


def _zh_pattern(phrases: Sequence[str]) -> Optional[re.Pattern[str]]:
    if not phrases:
        return None
    return re.compile("|".join(re.escape(p) for p in phrases))


#: 编译后的命中表 · Compiled matchers, keyed by rule label.
_COMPILED: dict[str, tuple[Optional[re.Pattern[str]], Optional[re.Pattern[str]]]] = {}
for _r in IMPRINT_RULES:
    if _r.kind == "regex":
        _COMPILED[_r.label()] = (
            re.compile("|".join(_r.zh)) if _r.zh else None,
            re.compile("|".join(_r.en), re.IGNORECASE) if _r.en else None,
        )
    elif _r.kind == "phrase":
        _COMPILED[_r.label()] = (_zh_pattern(_r.zh), _en_pattern(_r.en))


# ═══════════════════════════════════════════════════════
# 结果数据结构 · Result structures
# ═══════════════════════════════════════════════════════


@dataclass
class PrefilterDecision:
    """一次前置筛的判定 · One prefilter verdict."""

    passed: bool
    layer: str                                    # layer0 | layer1 | floor | disabled
    score: int = 0
    matched: tuple[str, ...] = ()                 # 命中项，如 ("A.memory_directive",)
    reason: str = ""                              # 中文原因（含命中项与得分）
    reason_en: str = ""                           # 英文原因
    session_id: str = ""
    at: str = ""                                  # 决定时刻（秒级时间戳）

    def log_line(self) -> str:
        """一行可观测输出（双语）· One bilingual, greppable log line."""
        verdict = "🚪 进入 · Pass" if self.passed else "⏭️ 跳过 · Skip"
        hits = ",".join(self.matched) if self.matched else "-"
        return (
            f"[memory:prefilter] {verdict} layer={self.layer} score={self.score} "
            f"matched={hits} session={self.session_id} "
            f"原因/Reason: {self.reason} · {self.reason_en}"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "layer": self.layer,
            "score": self.score,
            "matched": list(self.matched),
            "reason": self.reason,
            "reason_en": self.reason_en,
            "session_id": self.session_id,
            "at": self.at,
        }


@dataclass
class PrefilterStats:
    """前置筛的真实指标 · Real metrics of the prefilter."""

    evaluated: int = 0        # 评估次数
    passed: int = 0           # 放行次数（= 会调 LLM 的次数）
    skipped: int = 0          # **拦截数**（省下的 LLM 调用次数）
    forced: int = 0           # 兜底放行次数
    disabled: int = 0         # 开关关闭导致的放行次数
    matched: Counter = field(default_factory=Counter)
    layers: Counter = field(default_factory=Counter)

    def as_dict(self) -> dict[str, Any]:
        return {
            "evaluated": self.evaluated,
            "passed": self.passed,
            "skipped": self.skipped,
            "forced": self.forced,
            "disabled": self.disabled,
            "matched": dict(self.matched),
            "layers": dict(self.layers),
        }


@dataclass
class _SessionState:
    """单会话的增量状态 · Per-session incremental state."""

    seen_count: int = 0
    last_imprint_at: float = 0.0   # 只有真正刻印（过门）才更新


# ═══════════════════════════════════════════════════════
# 结构化信号 · Structural signals
# ═══════════════════════════════════════════════════════


@dataclass
class _Signals:
    user_turns_total: int = 0
    has_fresh: bool = False
    all_pleasantry: bool = False
    tool_retry: bool = False
    story_event: bool = False
    repeated_intent: bool = False
    code_block_only: bool = False
    tool_output_echo: bool = False


def _human_messages(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in messages if m.get("role") in ("user", "assistant")]


def _message_text(msg: dict[str, Any]) -> str:
    """把一条消息压成文本（含工具调用占位）· Flatten one message to text."""
    content = msg.get("content", "")
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                parts.append(str(block))
            elif block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif block.get("type") == "tool_use":
                parts.append(f"[调用工具 {block.get('name', '?')}]")
        return " ".join(parts)
    return str(content)


#: Story 工具名判定 · Story-tool name test.
#:
#: §3.4 合并后，需求工具叫**裸名** ``story``（六动作：create / list / view / bind /
#: flow_bind / owner），另有 ``story_flow``（三动作）与三个审批工具
#: （``story_delete`` / ``story_archive`` / ``story_approval``）。
#:
#: ⚠️ 只按前缀 ``story_`` 判会**静默漏掉**裸名 ``story`` —— 而那恰恰是合并后最常用
#:    的一个（建 / 看 / 绑需求）。失败方向是安静的：``story_event`` 信号不再置位，
#:    印记预过滤就悄悄不再识别「需求事件」了。所以这里**两种形态都要认**。
#: （历史坑同源：曾经把文件名 ``story_phase`` 当成注册名写进白名单。）
def _is_story_tool(name: str) -> bool:
    """工具名是否属于需求家族 · Whether the tool name belongs to the story family."""
    return name == "story" or name.startswith("story_")


def _tool_uses(messages: Sequence[dict[str, Any]]) -> list[tuple[str, str]]:
    """抽取 (工具名, 参数指纹) · Extract (tool name, args fingerprint) pairs."""
    out: list[tuple[str, str]] = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            try:
                args = json.dumps(block.get("input", {}), sort_keys=True, ensure_ascii=False)
            except (TypeError, ValueError):
                args = str(block.get("input", ""))
            out.append((str(block.get("name", "")), args))
    return out


def _collect_signals(
    fresh: Sequence[dict[str, Any]],
    user_turns_total: int,
) -> _Signals:
    """从**新增**消息算结构化信号 · Structural signals from fresh messages only."""
    texts = [_message_text(m) for m in fresh if _message_text(m).strip()]
    user_texts_raw = [
        _message_text(m) for m in fresh
        if m.get("role") == "user" and _message_text(m).strip()
    ]
    sig = _Signals(user_turns_total=user_turns_total, has_fresh=bool(texts))

    if texts:
        sig.all_pleasantry = all(is_pure_pleasantry(t) for t in texts)

    uses = _tool_uses(fresh)
    if uses:
        counts = Counter(uses)
        sig.tool_retry = any(n >= 2 for n in counts.values())
        sig.story_event = any(_is_story_tool(name) for name, _ in uses)

    normalized = [_normalize(t) for t in user_texts_raw]
    normalized = [t for t in normalized if t]
    if normalized and max(Counter(normalized).values()) >= 2:
        sig.repeated_intent = True

    # 「纯代码块 / 工具输出回声」只看**人类**那一侧：助手的话不该替人类改判 E 类。
    if user_texts_raw:
        joined = "\n".join(user_texts_raw)
        stripped = _FENCE_RE.sub("", joined).strip()
        sig.code_block_only = bool(_FENCE_RE.search(joined)) and not stripped
        sig.tool_output_echo = all(
            _TOOL_ECHO_LINE_RE.match(line) for line in joined.splitlines() if line.strip()
        )
    return sig


# ═══════════════════════════════════════════════════════
# 分类 · Classification
# ═══════════════════════════════════════════════════════


def _classify(texts: Sequence[str], sig: _Signals) -> tuple[set[str], tuple[str, ...]]:
    """文本 + 信号 → 命中的类别集合与命中项 · Match classes & rule labels."""
    classes: set[str] = set()
    matched: list[str] = []

    for rule in IMPRINT_RULES:
        if rule.kind == "structural":
            hit = {
                "B.tool_retry": sig.tool_retry,
                "B.story_event": sig.story_event,
                "B.repeated_intent": sig.repeated_intent,
                "C.short_conversation": sig.user_turns_total < DEFAULT_MIN_TURNS,
                "C.pleasantry": sig.all_pleasantry,
                "C.close_to_last_imprint": False,   # 由 evaluate 依冷却窗口判定
                "E.code_block_only": sig.code_block_only,
                "E.tool_output_echo": sig.tool_output_echo,
            }.get(rule.label(), False)
        else:
            zh_re, en_re = _COMPILED.get(rule.label(), (None, None))
            hit = any(
                (zh_re is not None and zh_re.search(t))
                or (en_re is not None and en_re.search(t.lower()))
                for t in texts
            )
        if hit:
            classes.add(rule.cls)
            matched.append(rule.label())

    return classes, tuple(matched)


# ═══════════════════════════════════════════════════════
# 前置筛本体 · The prefilter
# ═══════════════════════════════════════════════════════


class ImprintPrefilter:
    """刻印前置规则筛 · Zero-LLM imprint prefilter.

    Usage::

        prefilter = ImprintPrefilter()
        decision = prefilter.evaluate(session_id="s_x", messages=session_messages)
        if decision.passed:
            ...  # Layer 2：调 LLM 提取
        print(decision.log_line())
        print(prefilter.stats())          # 拦截数等真实指标
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        threshold: int = DEFAULT_THRESHOLD,
        floor_every: int = DEFAULT_FLOOR_EVERY,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        min_turns: int = DEFAULT_MIN_TURNS,
        echo: bool = True,
    ):
        self.enabled = bool(enabled)
        self.threshold = int(threshold)
        self.floor_every = max(1, int(floor_every))
        self.cooldown_seconds = float(cooldown_seconds)
        self.min_turns = int(min_turns)
        self.echo = bool(echo)                 # 是否把决定打到 stderr（可观测）

        self.stats_ = PrefilterStats()
        self.recent: deque[PrefilterDecision] = deque(maxlen=MAX_RECENT_DECISIONS)
        self._sessions: dict[str, _SessionState] = {}
        self._consecutive_skips = 0

    # ── 工厂 · Factories ────────────────────────────────

    @classmethod
    def from_options(cls, options: Optional[dict[str, Any]] = None) -> "ImprintPrefilter":
        """从配置字典构造（缺项回落到内置默认）· Build from a config mapping."""
        opts = dict(options or {})
        known = {
            k: opts[k] for k in
            ("enabled", "threshold", "floor_every", "cooldown_seconds", "min_turns", "echo")
            if opts.get(k) is not None
        }
        return cls(**known)

    @classmethod
    def from_profile_config(cls, config: Optional[dict[str, Any]] = None) -> "ImprintPrefilter":
        """从 profile 配置构造 ``memory.prefilter.*`` · Build from profile config.

        ``memory.prefilter.enabled: false`` ⇒ 每次都抽（规则筛可单独关掉）。
        """
        opts = ((config or {}).get("memory") or {}).get("prefilter") or {}
        return cls.from_options(opts)

    # ── 主入口 · Entry point ────────────────────────────

    def evaluate(
        self,
        *,
        session_id: str,
        messages: Sequence[dict[str, Any]],
        now: Optional[float] = None,
    ) -> PrefilterDecision:
        """评估一次会话：值不值得调 LLM · Decide whether this session is worth an LLM call."""
        stamp = time.time()
        clock = time.monotonic() if now is None else now
        human = _human_messages(messages)
        user_turns_total = sum(1 for m in human if m.get("role") == "user")

        state = self._sessions.get(session_id)
        if state is None or state.seen_count > len(human):
            # 首次评估 / 会话被压缩重写 ⇒ 从头看（宁可放过）
            state = _SessionState()
            self._sessions[session_id] = state
        fresh = human[state.seen_count:]
        state.seen_count = len(human)

        if not self.enabled:
            decision = PrefilterDecision(
                passed=True, layer="disabled", score=0, matched=(),
                reason="规则筛已关闭（每次都抽）", reason_en="prefilter disabled",
                session_id=session_id, at=self._stamp(stamp),
            )
            self.stats_.disabled += 1
            return self._record(decision)

        sig = _collect_signals(fresh, user_turns_total)
        classes, matched = _classify([_message_text(m) for m in fresh], sig)
        score = sum(CLASS_WEIGHTS[c] for c in classes)

        cooldown_active = (
            self.cooldown_seconds > 0
            and (clock - state.last_imprint_at) < self.cooldown_seconds
            and state.last_imprint_at > 0
        )
        if cooldown_active:
            classes.add("C")
            matched = (*matched, "C.close_to_last_imprint")
            score += CLASS_WEIGHTS["C"]

        hard_skip = ""
        hard_skip_en = ""
        # 🔴 门宁可放过，不可错杀：A 类是**显式记忆指令**（最高价值），
        #    任何 Layer 0 判据都不得把它杀掉 —— 有 A 命中就放行。
        #    A explicit memory directive is the highest-value signal: no Layer 0
        #    rule may veto it (the gate errs towards passing, never towards killing).
        has_directive = "A" in classes
        if not sig.has_fresh:
            # 最具体的原因优先：本会话这一轮没有任何新内容 ⇒ 不必再判轮数
            hard_skip, hard_skip_en = "本会话无新消息", "no new messages"
        elif user_turns_total < self.min_turns and not has_directive:
            hard_skip, hard_skip_en = (
                f"轮数 {user_turns_total} < {self.min_turns}",
                f"turns {user_turns_total} < {self.min_turns}",
            )
        elif sig.all_pleasantry and not (classes & {"A", "B", "D"}):
            hard_skip, hard_skip_en = "纯寒暄", "pure pleasantry"
        elif cooldown_active and not (classes & {"A", "B", "D"}):
            hard_skip, hard_skip_en = (
                f"距上次刻印 < {self.cooldown_seconds:g}s 且无新信号",
                f"too soon after last imprint (< {self.cooldown_seconds:g}s) and no new signal",
            )

        hits = "、".join(matched) if matched else "无 · none"
        floor_due = (self._consecutive_skips + 1) >= self.floor_every

        if hard_skip and not floor_due:
            decision = PrefilterDecision(
                passed=False, layer="layer0", score=score, matched=matched,
                reason=f"{hard_skip}（得分 {score}，命中 {hits}）",
                reason_en=f"{hard_skip_en} (score {score}, matched {hits})",
                session_id=session_id, at=self._stamp(stamp),
            )
        elif hard_skip and floor_due:
            decision = PrefilterDecision(
                passed=True, layer="floor", score=score, matched=matched,
                reason=(f"兜底：连续 {self.floor_every - 1} 次跳过 ⇒ 强制抽取"
                        f"（Layer 0 本会跳过：{hard_skip}）"),
                reason_en=(f"floor: {self.floor_every - 1} consecutive skips => "
                           f"forced extraction (layer0 would skip: {hard_skip_en})"),
                session_id=session_id, at=self._stamp(stamp),
            )
            self.stats_.forced += 1
        elif "A" in classes:
            decision = PrefilterDecision(
                passed=True, layer="layer1", score=score, matched=matched,
                reason=f"A 类命中：近似直接过门（得分 {score}，命中 {hits}）",
                reason_en=f"class A hit: near-direct pass (score {score}, matched {hits})",
                session_id=session_id, at=self._stamp(stamp),
            )
        elif score >= self.threshold:
            decision = PrefilterDecision(
                passed=True, layer="layer1", score=score, matched=matched,
                reason=f"得分 {score} ≥ 阈值 {self.threshold}（命中 {hits}）",
                reason_en=f"score {score} >= threshold {self.threshold} (matched {hits})",
                session_id=session_id, at=self._stamp(stamp),
            )
        elif floor_due:
            decision = PrefilterDecision(
                passed=True, layer="floor", score=score, matched=matched,
                reason=(f"兜底：连续 {self.floor_every - 1} 次跳过 ⇒ 强制抽取"
                        f"（得分 {score} 未过阈值 {self.threshold}）"),
                reason_en=(f"floor: {self.floor_every - 1} consecutive skips => "
                           f"forced extraction (score {score} < threshold {self.threshold})"),
                session_id=session_id, at=self._stamp(stamp),
            )
            self.stats_.forced += 1
        else:
            decision = PrefilterDecision(
                passed=False, layer="layer1", score=score, matched=matched,
                reason=f"得分 {score} < 阈值 {self.threshold}（命中 {hits}）",
                reason_en=f"score {score} < threshold {self.threshold} (matched {hits})",
                session_id=session_id, at=self._stamp(stamp),
            )

        if decision.passed:
            state.last_imprint_at = clock
            self._consecutive_skips = 0
        else:
            self._consecutive_skips += 1
        return self._record(decision)

    # ── 可观测 · Observability ──────────────────────────

    def stats(self) -> dict[str, Any]:
        """真实指标（含**拦截数**）· Real metrics, including the skip count."""
        data = self.stats_.as_dict()
        data["consecutive_skips"] = self._consecutive_skips
        data["sessions_tracked"] = len(self._sessions)
        data["threshold"] = self.threshold
        data["floor_every"] = self.floor_every
        data["enabled"] = self.enabled
        return data

    def recent_decisions(self, limit: int = MAX_RECENT_DECISIONS) -> list[dict[str, Any]]:
        """最近若干次决定（含完整原因）· Recent decisions with full reasons."""
        items = list(self.recent)[-limit:]
        return [d.as_dict() for d in items]

    # ── 内部 · Internals ────────────────────────────────

    def _record(self, decision: PrefilterDecision) -> PrefilterDecision:
        self.stats_.evaluated += 1
        self.stats_.layers[decision.layer] += 1
        if decision.passed:
            self.stats_.passed += 1
        else:
            self.stats_.skipped += 1
        for label in decision.matched:
            self.stats_.matched[label] += 1
        self.recent.append(decision)
        if self.echo:
            print(decision.log_line(), file=sys.stderr, flush=True)
        return decision

    @staticmethod
    def _stamp(ts: float) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def skip_lines(decisions: Sequence[PrefilterDecision]) -> list[str]:
    """便捷：把决定列表压成日志行 · Convenience: decisions → log lines."""
    return [d.log_line() for d in decisions]
