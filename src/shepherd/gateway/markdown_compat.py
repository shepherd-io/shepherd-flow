"""MarkdownCompat — Feishu Markdown rendering compatibility.

Detects and warns about Feishu's Markdown rendering limitations:
- Pipeline tables with |---|---| are downgraded to plain text by the Feishu gateway
- Provides to_post_format() to convert Markdown to Feishu post message format

Design: docs/design/gateway.md
"""

from __future__ import annotations

import re
from typing import Optional


class MarkdownCompat:
    """Feishu Markdown rendering compatibility handler.

    Feishu's markdown renderer silently downgrades pipeline tables
    (|---+---|) to plain text, destroying formatting.  This class
    detects tables before they hit the wire and offers a post-format
    alternative that renders correctly.

    Usage::

        compat = MarkdownCompat()
        warning = compat.check_table(content)
        if warning:
            # Route through post format
            post_content = compat.to_post_format(content)
    """

    # Matches a Markdown table: at least one pipe-per-row followed by
    # a separator row (|-+|-+|).
    TABLE_PATTERN: re.Pattern = re.compile(r'\|.*\|.*\n\|[-|\s]+\|')

    def check_table(self, content: str) -> Optional[str]:
        """Detect Markdown tables in *content*.

        Returns a human-readable warning if a table is found, or ``None``
        if the content is table-free.

        Args:
            content: The Markdown text to scan.

        Returns:
            A warning string, or ``None``.
        """
        if not content or not isinstance(content, str):
            return None
        if self.TABLE_PATTERN.search(content):
            return (
                "\u26a0\ufe0f "
                "检测到 Markdown 表格。飞书网关会降级为纯文本。"
                "建议用列表 + 加粗替代，或用 `send_message(msg_type=\"post\")` 直接发富文本。"
            )
        return None

    def to_post_format(self, markdown_content: str) -> dict:
        """Convert Markdown to Feishu post message format.

        Parses *markdown_content* and builds a ``zh_cn``-scoped post
        content structure that renders correctly in Feishu.

        Currently handles:
        - Headings (##, ###) → bold md tag
        - Unordered lists (-, *) → md tag with bullet prefix
        - Code blocks (```) → md tag with inline_code style
        - Regular paragraphs → md tag

        Args:
            markdown_content: Raw Markdown text.

        Returns:
            A dict suitable as the ``content`` field of a Feishu
            ``msg_type=\"post\"`` API call.
        """
        lines = markdown_content.split("\n")
        blocks: list[dict] = []

        in_code_block = False

        for line in lines:
            line_stripped = line.strip()

            # Track code block boundaries
            if line_stripped.startswith("```"):
                in_code_block = not in_code_block
                if in_code_block:
                    blocks.append(self._md_block("```"))
                else:
                    blocks.append(self._md_block("```\n"))
                continue

            if in_code_block:
                blocks.append(self._md_block(line + "\n"))
                continue

            # Empty line → paragraph break
            if not line_stripped:
                continue

            # Heading → bold
            if line_stripped.startswith("##"):
                heading_text = re.sub(r'^#+\s*', '', line_stripped)
                blocks.append(self._md_block(f"**{heading_text}**\n"))
            elif line_stripped.startswith("#"):
                heading_text = re.sub(r'^#+\s*', '', line_stripped)
                blocks.append(self._md_block(f"**{heading_text}**\n"))

            # Unordered list items
            elif line_stripped.startswith(("- ", "* ", "+ ")):
                item_text = re.sub(r'^[-*+]\s+', '', line_stripped)
                blocks.append(self._md_block(f"\u2022 {item_text}\n"))

            # Ordered list items
            elif re.match(r'^\d+[.)]\s', line_stripped):
                blocks.append(self._md_block(f"{line_stripped}\n"))

            # Regular paragraph
            else:
                blocks.append(self._md_block(f"{line_stripped}\n"))

        # Wrap in Feishu post structure
        content: dict = {
            "zh_cn": {
                "content": [blocks] if blocks else [],
            }
        }
        return content

    # ── helpers ──────────────────────────────────────

    @staticmethod
    def _md_block(text: str) -> dict:
        """Create a single ``md`` tag block."""
        return {"tag": "md", "text": text}

    @staticmethod
    def _text_block(text: str) -> dict:
        """Create a single ``text`` tag block."""
        return {"tag": "text", "text": text}
