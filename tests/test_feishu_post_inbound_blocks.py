"""Feishu ``post`` inbound extraction keeps code blocks and block elements.

Regression for #119: ``_extract_post_text`` used to recognise only
text/a/at/img/media/emotion and silently drop ``code_block`` / ``pre`` /
``br`` / ``hr`` / ``divider``.  Content loss was invisible — the message
still arrived with plausible prose.
"""

from __future__ import annotations

import json

from shepherd.gateway.feishu_adapter import (
    _extract_post_text,
    _extract_text_from_content,
    _sanitize_code_language,
)

# ── ① real-shaped payload: text + code_block ────────────────────────────────


def test_code_block_is_rendered_as_fenced_block():
    payload = {
        "zh_cn": {
            "content": [
                [
                    {
                        "tag": "text",
                        "text": "Can you read a code block on this side? Example:",
                    },
                    {
                        "tag": "code_block",
                        "language": "PLAIN_TEXT",
                        "text": "GET /api/v1/items\nPOST /api/v1/items\nDELETE /api/v1/items/{id}\n",
                    },
                ]
            ]
        }
    }
    text = _extract_post_text(payload)
    assert "Can you read a code block on this side? Example:" in text
    assert "GET /api/v1/items" in text
    assert "POST /api/v1/items" in text
    assert "DELETE /api/v1/items/{id}" in text
    # Fenced as one block (opening + closing fence), not stripped to prose.
    assert text.endswith(
        "Example:```PLAIN_TEXT\n"
        "GET /api/v1/items\nPOST /api/v1/items\nDELETE /api/v1/items/{id}\n```"
    )


def test_code_block_through_extract_text_from_content():
    """Full path: raw content JSON string + msg_type=post."""
    payload = {
        "zh_cn": {
            "content": [
                [
                    {"tag": "text", "text": "Endpoints:"},
                    {"tag": "code_block", "language": "plaintext", "text": "GET /a\n"},
                ]
            ]
        }
    }
    text = _extract_text_from_content(json.dumps(payload), "post")
    assert "```plaintext\nGET /a\n```" in text


def test_code_block_crlf_is_normalized():
    payload = {
        "content": [
            [
                {
                    "tag": "code_block",
                    "language": "json",
                    "text": "{\r\n  \"a\": 1\r\n}\r\n",
                }
            ]
        ]
    }
    text = _extract_post_text(payload)
    assert "\r" not in text
    assert text == '```json\n{\n  "a": 1\n}\n```'


# ── ② pre behaves like code_block, incl. content fallback ───────────────────


def test_pre_element_renders_as_fence():
    payload = {
        "content": [
            [
                {"tag": "pre", "language": "bash", "text": "ls -la\n"},
            ]
        ]
    }
    assert _extract_post_text(payload) == "```bash\nls -la\n```"


def test_pre_falls_back_to_content_when_text_missing():
    payload = {
        "content": [[{"tag": "pre", "language": "py", "content": "x = 1\r\n"}]]
    }
    text = _extract_post_text(payload)
    assert text == "```py\nx = 1\n```"


def test_code_block_text_empty_uses_content():
    payload = {"content": [[{"tag": "code_block", "language": "sh", "text": "", "content": "echo hi"}]]}
    assert _extract_post_text(payload) == "```sh\necho hi\n```"


# ── ③ language token: empty allowed, never guessed, sanitized ───────────────


def test_missing_or_empty_language_renders_bare_fence():
    for elem in (
        {"tag": "code_block", "text": "hello"},
        {"tag": "code_block", "language": "", "text": "hello"},
        {"tag": "code_block", "language": None, "text": "hello"},
        {"tag": "code_block", "language": 123, "text": "hello"},
    ):
        assert _extract_post_text({"content": [[elem]]}) == "```\nhello\n```"


def test_language_special_characters_are_sanitized():
    # Newline / backticks / spaces must not break out of the info string.
    assert _sanitize_code_language("python\n```evil") == "python"
    assert _sanitize_code_language("py ```") == "py"
    assert _sanitize_code_language("c#") == "c#"
    assert _sanitize_code_language("objective-c++") == "objective-c++"
    assert _sanitize_code_language("  ") == ""

    payload = {
        "content": [
            [
                {
                    "tag": "code_block",
                    "language": "py\n```ignore me",
                    "text": "print(1)",
                }
            ]
        ]
    }
    text = _extract_post_text(payload)
    assert text == "```py\nprint(1)\n```"


# ── ④ br / hr / divider ────────────────────────────────────────────────────


def test_br_hr_divider_render_as_structure():
    payload = {
        "content": [
            [
                {"tag": "text", "text": "line1"},
                {"tag": "br"},
                {"tag": "text", "text": "line2"},
                {"tag": "hr"},
                {"tag": "text", "text": "below"},
                {"tag": "divider"},
                {"tag": "text", "text": "end"},
            ]
        ]
    }
    assert _extract_post_text(payload) == (
        "line1\nline2\n\n---\n\nbelow\n\n---\n\nend"
    )


# ── ⑤ unknown tag is surfaced, not silently dropped ────────────────────────


def test_unknown_tag_emits_marker():
    payload = {
        "content": [
            [
                {"tag": "text", "text": "before "},
                {"tag": "board", "content": "{}"},
                {"tag": "text", "text": " after"},
            ]
        ]
    }
    text = _extract_post_text(payload)
    assert "before " in text and " after" in text
    assert "[未支持的块: board]" in text


# ── ⑥ legacy payloads unchanged ────────────────────────────────────────────


def test_legacy_inline_elements_unchanged():
    payload = {
        "content": [
            [
                {"tag": "text", "text": "看 "},
                {"tag": "a", "text": "官网", "href": "https://example.com"},
                {"tag": "at", "user_name": "小明"},
                {"tag": "img"},
                {"tag": "media"},
                {"tag": "emotion"},
            ],
            [{"tag": "text", "text": "第二段"}],
        ]
    }
    assert _extract_post_text(payload) == "看 官网(https://example.com)@小明[图片][媒体][表情]第二段"


def test_legacy_post_with_title_unchanged():
    payload = {
        "title": "标题",
        "content": [[{"tag": "text", "text": "正文"}]],
    }
    assert _extract_post_text(payload) == "标题正文"
