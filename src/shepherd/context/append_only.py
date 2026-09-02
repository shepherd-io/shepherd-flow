"""AppendOnlyPrefix — guarantee that the system-prompt prefix is never modified.

In a DeepSeek (byte-stable prefix cache) session, the leading bytes of every
request must be **exactly identical** to the first request.  Any change —
including a single space — invalidates the entire prefix cache for subsequent
turns.

AppendOnlyPrefix:
  1. freeze()   — snapshots the initial system-prompt prefix.
  2. verify()   — checks whether the current prefix still matches.
  3. warn_if_changed() — returns a warning string if the prefix has drifted.

Integration point: ContextBuilder calls ``freeze()`` on the first build and
``verify()`` on every subsequent build.
"""

from __future__ import annotations

import hashlib
from typing import Optional


class AppendOnlyPrefix:
    """Guard that the system-prompt prefix never changes after the first turn.

    Usage::

        prefix_guard = AppendOnlyPrefix()

        # First call — freeze the prefix
        system_text = "You are a helpful assistant.\\nTools: [...]"
        prefix_guard.freeze(system_text)

        # Subsequent calls — verify
        if not prefix_guard.verify(latest_system_text):
            print(prefix_guard.warn_if_changed(latest_system_text))
    """

    def __init__(self):
        self._frozen_prefix_hash: Optional[str] = None
        self._frozen: bool = False
        self._original_prefix: Optional[str] = None

    # ── freeze ─────────────────────────────────────────

    def freeze(self, prefix: str) -> None:
        """Freeze the system-prompt prefix.

        After this call the prefix MUST NOT change — any modification will
        invalidate byte-stable prefix caching.

        Args:
            prefix: The full system prompt text used in the first LLM call
                    of the session.
        """
        self._frozen_prefix_hash = self._hash(prefix)
        self._original_prefix = prefix
        self._frozen = True

    # ── verify ─────────────────────────────────────────

    def verify(self, prefix: str) -> bool:
        """Check whether *prefix* is byte-identical to the frozen one.

        Returns:
            ``True`` if the prefix hasn't changed (or hasn't been frozen yet).
            ``False`` if the prefix has changed since ``freeze()``.
        """
        if not self._frozen:
            return True
        return self._hash(prefix) == self._frozen_prefix_hash

    # ── warn ───────────────────────────────────────────

    def warn_if_changed(self, prefix: str) -> Optional[str]:
        """Return a warning message if the prefix has changed, or ``None``.

        Useful for logging or sending a notification when the cache is about
        to be invalidated.
        """
        if self.verify(prefix):
            return None

        # Compute a simple diff hint
        original = self._original_prefix or "(empty)"
        if len(prefix) != len(original):
            diff_hint = (
                f"length changed: {len(original)} → {len(prefix)} chars"
            )
        else:
            # find first differing position
            pos = 0
            for i, (a, b) in enumerate(zip(original, prefix)):
                if a != b:
                    pos = i
                    break
            diff_hint = (
                f"first difference at byte {pos}: "
                f"'{original[max(0, pos - 5):pos + 5]}' "
                f"→ '{prefix[max(0, pos - 5):pos + 5]}'"
            )

        return (
            f"⚠️ System prompt prefix changed — byte-stable prefix cache "
            f"invalidated! {diff_hint}"
        )

    # ── helpers ────────────────────────────────────────

    @staticmethod
    def _hash(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @property
    def is_frozen(self) -> bool:
        return self._frozen
