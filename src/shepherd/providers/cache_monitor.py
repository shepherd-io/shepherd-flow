"""CacheMonitor — real-time cache-hit visibility.

Tracks per-session cache metrics extracted by ProviderAdapters and
surfaces warnings when cache efficiency drops.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class CacheMetrics:
    """Snapshot of cache performance for a single LLM call.

    The fields populated depend on the provider — see
    :meth:`ProviderAdapter.extract_cache_metrics`.
    """

    input_tokens: int = 0
    cached_tokens: int = 0          # tokens served from cache (DeepSeek / OpenAI)
    cache_hit_rate: float = 0.0     # 0.0 – 1.0
    cache_write_tokens: int = 0     # tokens newly written to cache (Anthropic)
    cost_saved: float = 0.0         # estimated $ saved this call

    # raw provider-specific data (for debugging)
    raw: dict[str, int] = field(default_factory=dict)


class CacheMonitor:
    """Accumulates cache metrics across a session and emits warnings.

    Usage::

        monitor = CacheMonitor(warn_threshold=0.50)
        monitor.record(metrics)           # after each LLM call
        if monitor.should_warn():
            print(monitor.warn_message())
        snap = monitor.snapshot()          # cumulative view
    """

    def __init__(self, warn_threshold: float = 0.50):
        self.warn_threshold = warn_threshold
        self._hits: int = 0
        self._misses: int = 0
        self._total_input: int = 0
        self._total_cached: int = 0
        self._total_write: int = 0
        self._call_count: int = 0
        self._last_metrics: Optional[CacheMetrics] = None

    # ── recording ──────────────────────────────────────

    def record(self, metrics: CacheMetrics) -> None:
        """Record metrics from one LLM call."""
        self._call_count += 1
        self._total_input += metrics.input_tokens
        cached = metrics.cached_tokens

        if metrics.raw:
            # Provider-specific: try to extract hits/misses from raw data
            hit = metrics.raw.get("prompt_cache_hit_tokens", 0)
            miss = metrics.raw.get("prompt_cache_miss_tokens", 0)
            if hit or miss:
                self._hits += hit
                self._misses += miss
                cached = hit
            else:
                # Fall back to cached_tokens field
                self._hits += cached
                miss_est = max(0, metrics.input_tokens - cached)
                self._misses += miss_est

        self._total_cached += cached
        self._total_write += metrics.cache_write_tokens
        self._last_metrics = metrics

    # ── query ──────────────────────────────────────────

    def snapshot(self) -> CacheMetrics:
        """Return cumulative metrics for the session so far."""
        total = self._hits + self._misses
        rate = (self._hits / total) if total > 0 else 0.0
        return CacheMetrics(
            input_tokens=self._total_input,
            cached_tokens=self._total_cached,
            cache_hit_rate=rate,
            cache_write_tokens=self._total_write,
            cost_saved=0.0,  # cost model TBD
            raw={
                "hits": self._hits,
                "misses": self._misses,
                "calls": self._call_count,
            },
        )

    @property
    def hit_rate(self) -> float:
        """Current cumulative cache hit rate (0.0 – 1.0)."""
        return self.snapshot().cache_hit_rate

    @property
    def call_count(self) -> int:
        return self._call_count

    # ── warnings ───────────────────────────────────────

    def should_warn(self) -> bool:
        """Return True if the cache hit rate has dropped below the threshold.

        Only fires after at least 2 calls (single-call noise ignored).
        """
        if self._call_count < 2:
            return False
        return self.hit_rate < self.warn_threshold

    def warn_message(self) -> str:
        """Human-readable warning about low cache efficiency."""
        snap = self.snapshot()
        return (
            f"⚠️ Cache hit rate {snap.cache_hit_rate:.0%} "
            f"below threshold {self.warn_threshold:.0%} "
            f"({self._hits} hits / {self._hits + self._misses} total tokens). "
            f"System prompt or tools may have changed mid-session."
        )

    # ── reset ──────────────────────────────────────────

    def reset(self) -> None:
        """Clear all accumulated metrics (e.g. for a new session)."""
        self._hits = 0
        self._misses = 0
        self._total_input = 0
        self._total_cached = 0
        self._total_write = 0
        self._call_count = 0
        self._last_metrics = None
