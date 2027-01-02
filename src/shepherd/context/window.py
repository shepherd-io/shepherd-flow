"""模型窗口解析 + 上下文预算策略 · Context window & compression policy.

为什么单独一个模块（``docs/design/configuration.md`` §2.3）
------------------------------------------------------------
「窗口」不是**默认值**，是**模型属性**。把它写成全局默认（历史实现：131072）等于用
一只智能体的窗口去套所有智能体 —— 换模型就错，而且错得**没有声音**。所以窗口必须
**解析**出来，并且解析结果必须带**来源**（谁给的数、核没核过）。

解析顺序（唯一实现，运行时与 ``validate`` / ``get`` / ``doctor`` 共用）::

    ① 显式声明  cfg["model"]["context_length"]
    ② 名单        model_catalog.catalog_window(model)      ⇒ source="catalog"
    ③ 族表        model_catalog.family_window(model)       ⇒ source="family"
    ④ 兜底 256_000 + **一次性告警**（按 model+provider 去重）⇒ source="fallback"

🔴 兜底**不等于**「这个值对」。它只保证「不崩」，并把「我不知道」说出来 ——
   沉默的兜底是这类事故的母体（配了一百万窗口，实际按 26 万压缩）。

有效阈值（raise-only · 声明值与生效值必须分开）
------------------------------------------------
- 窗口 ``<= 512K``（``SMALL_WINDOW_MAX = 512_000``，按厂商十进制口径）⇒
  ``effective = max(threshold, 0.70)``：半窗空闲就压缩是纯浪费（一次压缩 = 一次摘要调用 +
  缓存前缀失效），小窗口**只能上调**阈值。边界含本值（512,000 有保底，512,001 起没有）。
- 触发点 = ``(context_length − max_tokens) × effective``：输出预算是从同一个窗口里扣的，
  不先扣就会在「声明了大输出预算」的实例上算早。
- 下限 ``64_000``；下限绑定时封顶 ``85%``（否则小窗口的触发点会等于整个窗口，永远压不了）。

三个数都要能查：``threshold``（声明）/ ``effective_threshold``（生效）/
``threshold_tokens``（绝对触发点）。只显示 ``0.5`` 而实际 ``0.70``，就是在制造下一个
「看起来对、其实不对」的配置。
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ..providers.model_catalog import catalog_window, family_window
from ..providers.provider_dialect import requires_reasoning_history_preserved

# ── 常量 · Constants ─────────────────────────────────────────

#: 最小可用窗口 · Minimum usable window（低于它 ⇒ 配置校验报 error）。
WINDOW_MIN = 64_000

#: 未知模型的兜底窗口 · Fallback window for unknown models（**会告警**）。
WINDOW_FALLBACK = 256_000

#: 小窗口上限（**含本值**）· Small-window ceiling, inclusive: 512K = 512,000 tokens.
#: 按模型厂商的十进制口径（512K = 512,000，同 128K=128,000 / 200K=200,000）；
#: 512,000 有保底、512,001 起没有；524,288（512 KiB）属大窗口（#617）。
SMALL_WINDOW_MAX = 512_000

#: 小窗口的有效阈值下界（只上调，不下调）· Raise-only floor for small windows.
SMALL_WINDOW_THRESHOLD = 0.70

#: 触发点下限 · Absolute trigger floor (tokens).
TRIGGER_FLOOR = 64_000

#: 下限绑定时的封顶比例（相对「窗口 − 输出预算」）· Cap when the floor binds.
TRIGGER_CEIL_RATIO = 0.85

#: 窗口来源 · Provenance of a resolved window.
SOURCE_EXPLICIT = "explicit"
SOURCE_CATALOG = "catalog"
SOURCE_FAMILY = "family"
SOURCE_FALLBACK = "fallback"

#: 压缩块的「声明了才算冲突」的键 · Keys that conflict with ``enabled: false``.
#: ``context.compression.target_ratio`` 已退役（#616）：谁都不读，也就不算调参键。
COMPRESSION_TUNING_KEYS: tuple[str, ...] = (
    "context.compression.threshold",
    "context.compression.protect_last_n",
)

#: 已弃用的旧键 · The deprecated alias for the compression threshold.
DEPRECATED_THRESHOLD_KEY = "model.compress_threshold"

#: ``context.compression.enabled`` 的点分键（显式声明判据）· The enabled key path.
COMPRESSION_ENABLED_KEY = "context.compression.enabled"

#: 压缩因「reasoning replay 保护」被跳过的原因码 · Disabled reason code.
DISABLED_REASON_REASONING_REPLAY = "reasoning_replay"


# ── 小工具 · Helpers ─────────────────────────────────────────


def _as_int(value: Any) -> int | None:
    """宽容读一个正整数（``bool`` 不算整数）· Tolerant positive-int read."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _as_float(value: Any, default: float) -> float:
    """宽容读一个浮点 · Tolerant float read."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)


def _as_enabled(value: Any, default: bool) -> bool:
    """宽容读一个开关 · Tolerant bool read."""
    return value if isinstance(value, bool) else default


def _flag(value: Any) -> bool:
    """只认显式 ``True``（``"true"`` / 1 不算）· Only literal True counts."""
    return value is True


# ── 子树选择器 · Block selectors ─────────────────────────────
#
# 🔴 这两个函数是有意写成「单参数 ⇒ 返回某配置子树」的形态：事实表/`get` 的
#    消费者扫描（config_consumers._find_selectors）能顺着它们把 `block.get("x")`
#    解析回 `context.compression.x` / `model.x`。**不要**把它们换成 ``_at(cfg, …)``
#    这种 helper —— 那样扫描看不见，键就会被误报成死键（事实表说谎比没有更糟）。


def _model_block(cfg: Mapping[str, Any]) -> Mapping[str, Any]:
    """``cfg["model"]`` 子树 · The ``model`` subtree."""
    return cfg.get("model") or {}


def _compression_block(cfg: Mapping[str, Any]) -> Mapping[str, Any]:
    """``cfg["context"]["compression"]`` 子树 · The compression subtree."""
    return (cfg.get("context") or {}).get("compression") or {}


def _budget_tokens(context_length: int, max_tokens: int, ratio: float) -> int:
    """``(窗口 − 输出预算) × ratio`` 的整数化（先消浮点噪声，再截断）."""
    budget = max(0, context_length - max_tokens)
    return math.floor(round(budget * float(ratio), 6))


# ── 窗口解析 · Window resolution ─────────────────────────────

#: 一次性告警的去重集合（``(model, provider)``）· One-shot warning de-dupe.
_WARNED: set[tuple[str, str]] = set()

#: 「reasoning replay 保护 ⇒ 压缩关闭」的一次性日志去重（按模型名）· One-shot log de-dupe.
_REASONING_SKIP_LOGGED: set[str] = set()


def reset_window_warnings() -> None:
    """清空「一次性告警」的去重状态（测试与长驻进程重载用）· Reset warning de-dupe."""
    _WARNED.clear()
    _REASONING_SKIP_LOGGED.clear()


@dataclass(frozen=True)
class WindowResolution:
    """一次窗口解析的结论 · One resolved context window.

    Attributes:
        context_length: 生效窗口（token）。
        source: ``explicit`` / ``catalog`` / ``family`` / ``fallback``。
        declared: 是否来自显式声明（``cfg["model"]["context_length"]``）。
        verified: ``model.context_length_verified`` 是否为显式 ``true``。
        known_window: 名单 / 族表给出的**已知**窗口（未知 ⇒ ``None``）。
        model: 参与解析的模型名（可能为空串）。
        provider: 参与解析的 provider 名（可能为空串）。
        detail: 来源的人话说明（``get`` / ``doctor`` 直接打印）。
    """

    context_length: int
    source: str
    declared: bool
    verified: bool
    known_window: int | None
    model: str
    provider: str
    detail: str = ""

    @property
    def is_guess(self) -> bool:
        """是否属于「猜的」（族表 / 兜底）· Is the number a guess?"""
        return self.source in (SOURCE_FAMILY, SOURCE_FALLBACK)

    def describe(self) -> str:
        """一行来源说明 · One-line provenance."""
        if self.detail:
            return self.detail
        return f"{self.source} → {self.context_length:,}"

    def to_json(self) -> dict[str, Any]:
        """``--json`` 用 · JSON-friendly view."""
        return {
            "context_length": self.context_length,
            "source": self.source,
            "declared": self.declared,
            "verified": self.verified,
            "known_window": self.known_window,
            "model": self.model,
            "provider": self.provider,
            "detail": self.describe(),
        }


def known_window(model: str) -> tuple[int, str] | None:
    """名单优先、族表兜底的「已知窗口」· Known window: catalog first, family second.

    Returns:
        ``(context_window, source)``；两处都没有 ⇒ ``None``。
    """
    hit = catalog_window(model)
    if hit is not None:
        window, _source, verified_at = hit
        stamp = f"（{verified_at} 核验）" if verified_at else ""
        return window, f"catalog{stamp}"
    family = family_window(model)
    if family is not None:
        window, tag = family
        return window, tag
    return None


def resolve_context_window(
    cfg: Mapping[str, Any] | None,
    *,
    model: str | None = None,
    provider: str | None = None,
    warn: Any = None,
) -> WindowResolution:
    """解析生效的上下文窗口 · Resolve the effective context window.

    Args:
        cfg: 合并后的配置（``load_profile_config()`` 的结果）。
        model: 覆盖模型名（缺省取 ``cfg["model"]["default"]``）。
        provider: 覆盖 provider（缺省取 ``cfg["model"]["provider"]``）。
        warn: 告警回调（``warn(message)``）；缺省走模块 logger。**只在兜底时调用一次**
            （按 ``model+provider`` 去重）。

    Returns:
        :class:`WindowResolution`。**永不抛异常**：配置坏了就走到兜底并把来源说清楚。
    """
    config: Mapping[str, Any] = cfg or {}
    model_block = _model_block(config)
    model_name = str(model if model is not None else (model_block.get("default") or "")).strip()
    provider_name = str(
        provider if provider is not None else (model_block.get("provider") or "")
    ).strip()

    verified = _flag(model_block.get("context_length_verified"))
    declared = _as_int(model_block.get("context_length"))
    known = known_window(model_name)
    known_value = known[0] if known else None

    if declared is not None:
        return WindowResolution(
            context_length=declared,
            source=SOURCE_EXPLICIT,
            declared=True,
            verified=verified,
            known_window=known_value,
            model=model_name,
            provider=provider_name,
            detail=f"显式声明 {declared:,}（人工声明）" if verified else f"显式声明 {declared:,}",
        )

    if known is not None:
        window, tag = known
        return WindowResolution(
            context_length=int(window),
            source=SOURCE_CATALOG if tag.startswith("catalog") else SOURCE_FAMILY,
            declared=False,
            verified=verified,
            known_window=known_value,
            model=model_name,
            provider=provider_name,
            detail=f"{tag} → {int(window):,}",
        )

    key = (model_name, provider_name)
    if key not in _WARNED:
        _WARNED.add(key)
        _emit_warning(
            warn,
            f"模型 {model_name or '(未声明)'} 的上下文窗口未核验 ⇒ 按兜底 "
            f"{WINDOW_FALLBACK:,} 计（provider={provider_name or '-'}）；"
            f"要压掉此告警请在配置里显式声明 model.context_length 并置 "
            f"model.context_length_verified: true",
        )
    return WindowResolution(
        context_length=WINDOW_FALLBACK,
        source=SOURCE_FALLBACK,
        declared=False,
        verified=verified,
        known_window=None,
        model=model_name,
        provider=provider_name,
        detail=f"未核验 ⇒ 兜底 {WINDOW_FALLBACK:,}（一次性告警）",
    )


def _emit_warning(warn: Any, message: str) -> None:
    """发一条告警：优先回调，其次 logger（**不 stderr 直写**，免污染机器可读输出）."""
    if callable(warn):
        warn(message)
        return
    import logging

    logging.getLogger("shepherd.context.window").warning(message)


# ── 压缩策略 · Compression policy ───────────────────────────


@dataclass(frozen=True)
class CompressionPolicy:
    """压缩的全部生效参数 · Everything the compressor needs, resolved.

    Attributes:
        enabled: 是否压缩（``false`` ⇒ **完全不压缩**，不是「换个阈值」）。
        threshold: 声明的阈值（配置里写的那个数）。
        effective_threshold: 生效阈值（小窗口 raise-only 上调后的值）。
        threshold_tokens: 绝对触发点（扣掉输出预算后算出的 token 数）。
        protect_last_n: 至少保留的近期消息条数。
        max_tokens: 输出预算（从窗口里先扣掉的那部分）。
        context_length: 生效窗口。
        window: 窗口解析结论（来源 / 是否核验）。
        conservative: ``enabled: false`` 但声明了调参键 ⇒ 运行时**保守地保持开**，
            ``validate`` 报 ``COMPRESSION_CONFLICT`` 等人拍（改了不生效比改了生效更安全）。
        reasoning_history_preserved: 当前策略为了保护 reasoning replay（reasoning 项 /
            prefix cache）而**保持压缩关闭**。
        disabled_reason: 关闭原因码（目前仅 ``reasoning_replay``；用户显式关闭 / 未关 ⇒
            ``None``）。只有显式 opt-in
            ``context.compression.preserve_reasoning_history: true`` 才会产生
            ``reasoning_replay``。
    """

    enabled: bool
    threshold: float
    effective_threshold: float
    threshold_tokens: int
    protect_last_n: int
    max_tokens: int
    context_length: int
    window: WindowResolution
    conservative: bool = False
    reasoning_history_preserved: bool = False
    disabled_reason: str | None = None

    @property
    def declared_threshold(self) -> float:
        """声明阈值（``effective_threshold`` 的对照值）· Declared threshold."""
        return self.threshold

    def describe(self) -> str:
        """三行说明（``doctor`` / ``get`` 用）· Three-line summary."""
        state = "开" if self.enabled else "关"
        if self.conservative:
            state += "（enabled:false 与调参键并存 ⇒ 保守保持开，等人工裁定）"
        elif self.disabled_reason == DISABLED_REASON_REASONING_REPLAY:
            state += (
                "（已显式开启 context.compression.preserve_reasoning_history："
                "reasoning replay 模型跳过历史重写，保护 reasoning 项 / "
                "prefix cache；显式 context.compression.enabled: true 可启用）"
            )
        return (
            f"压缩 {state} · 阈值 声明 {self.threshold:.2f} / 生效 "
            f"{self.effective_threshold:.2f} · 触发点 {self.threshold_tokens:,} tokens"
        )

    def to_json(self) -> dict[str, Any]:
        """``--json`` 用 · JSON-friendly view."""
        return {
            "enabled": self.enabled,
            "threshold": self.threshold,
            "effective_threshold": self.effective_threshold,
            "threshold_tokens": self.threshold_tokens,
            "protect_last_n": self.protect_last_n,
            "max_tokens": self.max_tokens,
            "context_length": self.context_length,
            "conservative": self.conservative,
            "reasoning_history_preserved": self.reasoning_history_preserved,
            "disabled_reason": self.disabled_reason,
        }


def effective_threshold(threshold: float, context_length: int) -> float:
    """生效阈值：小窗口（≤512K = 512,000）raise-only 上调到 0.70 · Effective threshold (raise-only)."""
    value = _as_float(threshold, 0.70)
    if context_length <= SMALL_WINDOW_MAX:
        value = max(value, SMALL_WINDOW_THRESHOLD)
    return value


def trigger_tokens(context_length: int, max_tokens: int, effective: float) -> int:
    """绝对触发点（含 64_000 下限 + 85% 封顶）· Absolute trigger point."""
    raw = _budget_tokens(context_length, max_tokens, effective)
    floor = TRIGGER_FLOOR
    ceil = _budget_tokens(context_length, max_tokens, TRIGGER_CEIL_RATIO)
    value = max(raw, floor)
    value = min(value, ceil)
    return max(0, value)


def compression_policy(
    cfg: Mapping[str, Any] | None,
    *,
    window: WindowResolution | None = None,
    declared_paths: Iterable[str] | None = None,
    max_tokens: int | None = None,
    warn: Any = None,
) -> CompressionPolicy:
    """从合并配置算出压缩策略 · Resolve the compression policy from merged config.

    Args:
        cfg: 合并后的配置。
        window: 已解析的窗口（缺省现算）。
        declared_paths: **配置文件里真的写了的键**（不含 L0 默认）。只有拿到这份
            集合才能判 ``COMPRESSION_CONFLICT`` 与「旧键别名是否真的在用」；
            缺省（``None``）= 不知道 ⇒ 不判冲突、只用新键。
        max_tokens: 覆盖输出预算（缺省取 ``cfg["model"]["max_tokens"]``，再缺省 4096）。
        warn: 透传给窗口解析。
    """
    config: Mapping[str, Any] = cfg or {}
    resolved = window if window is not None else resolve_context_window(config, warn=warn)
    declared = set(declared_paths or ())

    model_block = _model_block(config)
    compression_block = _compression_block(config)
    enabled_raw = _as_enabled(compression_block.get("enabled"), True)
    threshold = _as_float(compression_block.get("threshold"), 0.70)
    protect_last_n = _as_int(compression_block.get("protect_last_n")) or 20
    output_budget = (
        max_tokens
        if max_tokens is not None
        else (_as_int(model_block.get("max_tokens")) or 4096)
    )

    # 旧键是**只读别名**：新的阈值键没被显式写过时，才回头看它（迁移期兼容）。
    legacy = model_block.get("compress_threshold")
    if legacy is not None and "context.compression.threshold" not in declared:
        threshold = _as_float(legacy, threshold)

    tuning_declared = [key for key in COMPRESSION_TUNING_KEYS if key in declared]
    conservative = (not enabled_raw) and bool(tuning_declared)
    enabled = True if conservative else enabled_raw

    # ── reasoning replay 保护（#151e · 0.2.3 改为显式 opt-in，#167）────────
    # 需要回放 reasoning 项的模型族（DeepSeek V4.1 / GPT-6.x）在破坏性历史重写时
    # 会丢 reasoning 项并打破 prefix cache（issue §5）。但**压缩是默认标配** ——
    # 不能因为模型族就悄悄关掉默认行为：只有用户显式设置
    # ``context.compression.preserve_reasoning_history: true`` 才跳过。
    # - flag 缺省 / false ⇒ 完全沿用 v0.2.2 逻辑（含 conservative，默认 enabled=True）；
    # - flag true + reasoning 模型族 + 未显式声明 ``enabled: true``：
    #   - 当前原本会启用（含「enabled: false 与调参键并存 ⇒ 保守保持开」）⇒ 关闭，
    #     ``disabled_reason="reasoning_replay"`` + 一次性日志；
    #   - 显式 ``enabled: false`` 已是关 ⇒ 照旧关，``disabled_reason=None``
    #     （是用户自己关的，不是 replay 保护压掉的）；
    # - flag true + 显式 ``enabled: true`` ⇒ 用户明确要压缩，优先于 flag；
    # - flag true + 非 reasoning 模型族 ⇒ 该 flag 不适用，保持默认压缩开。
    preserve_reasoning = _flag(compression_block.get("preserve_reasoning_history"))
    model_raw = config.get("model")
    model_name = (
        model_raw.strip()
        if isinstance(model_raw, str)
        else str(model_block.get("default") or "").strip()
    )
    reasoning_family = requires_reasoning_history_preserved(model_name)
    enabled_declared_true = (
        COMPRESSION_ENABLED_KEY in declared and compression_block.get("enabled") is True
    )
    disabled_reason: str | None = None
    if (
        preserve_reasoning
        and reasoning_family
        and not enabled_declared_true
        and enabled
    ):
        # opt-in 已明确要求保护 reasoning 历史 ⇒ 跳过破坏性压缩
        # （连带压掉「保守保持开」，否则等于偷偷重写历史）。
        enabled = False
        conservative = False
        disabled_reason = DISABLED_REASON_REASONING_REPLAY
        if model_name not in _REASONING_SKIP_LOGGED:
            _REASONING_SKIP_LOGGED.add(model_name)
            import logging

            logging.getLogger("shepherd.context.window").info(
                "模型 %s 需要 reasoning replay，且已显式设置 "
                "context.compression.preserve_reasoning_history: true ⇒ "
                "跳过破坏性历史压缩（保护 reasoning 项 / prefix cache）；"
                "要恢复压缩请移除该 flag 或显式设置 "
                "context.compression.enabled: true",
                model_name or "(未声明)",
            )
    reasoning_history_preserved = reasoning_family and not enabled

    effective = effective_threshold(threshold, resolved.context_length)
    return CompressionPolicy(
        enabled=enabled,
        threshold=threshold,
        effective_threshold=effective,
        threshold_tokens=trigger_tokens(resolved.context_length, output_budget, effective),
        protect_last_n=protect_last_n,
        max_tokens=output_budget,
        context_length=resolved.context_length,
        window=resolved,
        conservative=conservative,
        reasoning_history_preserved=reasoning_history_preserved,
        disabled_reason=disabled_reason,
    )


def declared_config_paths(origins: Mapping[str, Any] | None) -> set[str]:
    """从 origin 表里取**非 L0** 的键（即「配置文件真的写了」）· Declared keys.

    ``load_profile_config_with_origin()`` 的 ``origins[dotted]`` 是
    ``[(layer, label, value), ...]``，低层在前 ⇒ **最后一组**是生效来源；
    但「写没写过」要看**任意一层非 L0**的记录（写了又被上层覆盖，仍然算写过 ——
    冲突判据关心的正是「人以为它生效」）。
    """
    declared: set[str] = set()
    for dotted, entries in (origins or {}).items():
        for entry in entries or ():
            layer = entry[0] if isinstance(entry, (tuple, list)) and entry else None
            if layer and layer != "L0":
                declared.add(dotted)
                break
    return declared


__all__ = [
    "COMPRESSION_ENABLED_KEY",
    "COMPRESSION_TUNING_KEYS",
    "DEPRECATED_THRESHOLD_KEY",
    "DISABLED_REASON_REASONING_REPLAY",
    "SMALL_WINDOW_MAX",
    "SMALL_WINDOW_THRESHOLD",
    "SOURCE_CATALOG",
    "SOURCE_EXPLICIT",
    "SOURCE_FALLBACK",
    "SOURCE_FAMILY",
    "TRIGGER_CEIL_RATIO",
    "TRIGGER_FLOOR",
    "WINDOW_FALLBACK",
    "WINDOW_MIN",
    "CompressionPolicy",
    "WindowResolution",
    "compression_policy",
    "declared_config_paths",
    "effective_threshold",
    "known_window",
    "reset_window_warnings",
    "resolve_context_window",
    "trigger_tokens",
]
