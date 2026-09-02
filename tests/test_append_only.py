"""Unit tests for AppendOnlyPrefix."""

from __future__ import annotations

import pytest

from shepherd.context.append_only import AppendOnlyPrefix


class TestAppendOnlyPrefix:
    def test_initial_state(self):
        guard = AppendOnlyPrefix()
        assert not guard.is_frozen
        assert guard.verify("anything")  # before freeze, always passes
        assert guard.warn_if_changed("anything") is None

    def test_freeze_and_verify_identical(self):
        guard = AppendOnlyPrefix()
        guard.freeze("Hello, world!")
        assert guard.is_frozen
        assert guard.verify("Hello, world!")
        assert guard.warn_if_changed("Hello, world!") is None

    def test_verify_changed(self):
        guard = AppendOnlyPrefix()
        guard.freeze("Hello, world!")
        assert not guard.verify("Hello, World!")  # capital W

    def test_warn_if_changed_same_length(self):
        guard = AppendOnlyPrefix()
        guard.freeze("abcxyz")
        warning = guard.warn_if_changed("abcXYZ")
        assert warning is not None
        assert "⚠️" in warning
        assert "byte 3" in warning

    def test_warn_if_changed_different_length(self):
        guard = AppendOnlyPrefix()
        guard.freeze("short")
        warning = guard.warn_if_changed("short and longer")
        assert "length changed" in warning

    def test_freeze_twice(self):
        guard = AppendOnlyPrefix()
        guard.freeze("first")
        guard.freeze("second")
        assert guard.verify("second")
        assert not guard.verify("first")
