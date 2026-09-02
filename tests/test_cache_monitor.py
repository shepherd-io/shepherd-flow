"""Unit tests for CacheMonitor."""

from __future__ import annotations

import pytest

from shepherd.providers.cache_monitor import CacheMetrics, CacheMonitor


class TestCacheMetrics:
    def test_defaults(self):
        m = CacheMetrics()
        assert m.input_tokens == 0
        assert m.cached_tokens == 0
        assert m.cache_hit_rate == 0.0

    def test_with_values(self):
        m = CacheMetrics(input_tokens=100, cached_tokens=80, cache_hit_rate=0.8)
        assert m.input_tokens == 100
        assert m.cached_tokens == 80
        assert m.cache_hit_rate == 0.8


class TestCacheMonitor:
    def test_initial_state(self):
        monitor = CacheMonitor()
        assert monitor.hit_rate == 0.0
        assert monitor.call_count == 0
        assert not monitor.should_warn()

    def test_single_record(self):
        monitor = CacheMonitor()
        m = CacheMetrics(
            input_tokens=100,
            cached_tokens=80,
            raw={"prompt_cache_hit_tokens": 80, "prompt_cache_miss_tokens": 20},
        )
        monitor.record(m)
        assert monitor.call_count == 1
        # Only warns after 2+ calls
        assert not monitor.should_warn()

    def test_high_hit_rate_no_warning(self):
        monitor = CacheMonitor(warn_threshold=0.50)
        for _ in range(3):
            m = CacheMetrics(
                input_tokens=100,
                cached_tokens=90,
                raw={"prompt_cache_hit_tokens": 90, "prompt_cache_miss_tokens": 10},
            )
            monitor.record(m)
        assert monitor.hit_rate == 0.9
        assert not monitor.should_warn()

    def test_low_hit_rate_triggers_warning(self):
        monitor = CacheMonitor(warn_threshold=0.50)
        for _ in range(3):
            m = CacheMetrics(
                input_tokens=100,
                cached_tokens=20,
                raw={"prompt_cache_hit_tokens": 20, "prompt_cache_miss_tokens": 80},
            )
            monitor.record(m)
        assert monitor.hit_rate < 0.50
        assert monitor.should_warn()

    def test_warn_message(self):
        monitor = CacheMonitor(warn_threshold=0.50)
        for _ in range(2):
            m = CacheMetrics(
                input_tokens=100,
                cached_tokens=10,
                raw={"prompt_cache_hit_tokens": 10, "prompt_cache_miss_tokens": 90},
            )
            monitor.record(m)
        msg = monitor.warn_message()
        assert "⚠️" in msg
        assert "10%" in msg

    def test_snapshot(self):
        monitor = CacheMonitor()
        m = CacheMetrics(
            input_tokens=200,
            cached_tokens=150,
            raw={"prompt_cache_hit_tokens": 150, "prompt_cache_miss_tokens": 50},
        )
        monitor.record(m)
        snap = monitor.snapshot()
        assert snap.input_tokens == 200
        assert snap.cached_tokens == 150
        assert snap.cache_hit_rate == 0.75

    def test_single_call_no_warning_even_low(self):
        """Single-call noise should not trigger warnings."""
        monitor = CacheMonitor()
        m = CacheMetrics(
            input_tokens=10, cached_tokens=1,
            raw={"prompt_cache_hit_tokens": 1, "prompt_cache_miss_tokens": 9},
        )
        monitor.record(m)
        assert not monitor.should_warn()

    def test_reset(self):
        monitor = CacheMonitor()
        m = CacheMetrics(input_tokens=100, cached_tokens=50,
                         raw={"prompt_cache_hit_tokens": 50, "prompt_cache_miss_tokens": 50})
        monitor.record(m)
        monitor.record(m)
        assert monitor.call_count == 2
        monitor.reset()
        assert monitor.call_count == 0
        assert monitor.hit_rate == 0.0
