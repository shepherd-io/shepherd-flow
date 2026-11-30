"""框架事件标识显示 · Framework-event issue reference display.

用户裁定（2026-11-30）：
- 去掉「（框架事件）」后缀；
- ``需求 Xx`` / ``BUG Xx`` 默认纯文本；
- 配置 Issue 详情页模板后，标识渲染为 Markdown 链接。
"""

from __future__ import annotations

from shepherd.gateway.issue_display import format_framework_event


TEMPLATE = "https://workbench.example.test/issues/{id}"


def test_removes_chinese_marker_by_default() -> None:
    msg = format_framework_event("📋 需求 story-abc123：已推进到 Phase 2（框架事件）")
    assert "（框架事件）" not in msg
    assert "需求 story-abc123" in msg
    assert "](" not in msg, "未配置地址时必须纯文本"


def test_removes_english_marker_by_default() -> None:
    msg = format_framework_event(
        "📋 Story story-abc123: advanced to Phase 2 (framework event)"
    )
    assert "framework event" not in msg.lower()
    assert "Story story-abc123" in msg
    assert "](" not in msg


def test_links_story_reference_when_template_configured() -> None:
    msg = format_framework_event(
        "📋 需求 story-abc123：已推进到 Phase 2（框架事件）", template=TEMPLATE
    )
    assert "[需求 story-abc123](https://workbench.example.test/issues/story-abc123)" in msg
    assert "（框架事件）" not in msg


def test_links_bug_reference_and_passes_type() -> None:
    msg = format_framework_event(
        "🐞 BUG bug-abc123：已修复（框架事件）",
        template=TEMPLATE + "?type={type}",
    )
    assert (
        "[BUG bug-abc123]"
        "(https://workbench.example.test/issues/bug-abc123?type=bug)"
    ) in msg


def test_bad_template_falls_back_to_plain_text() -> None:
    # 没有 {id}、非 http(s)、格式错误 —— 一律不生成链接
    msg = format_framework_event("需求 story-abc123", template="https://x.test/issues/")
    assert msg == "需求 story-abc123"

    msg = format_framework_event(
        "需求 story-abc123", template="javascript:alert({id})"
    )
    assert msg == "需求 story-abc123"

    msg = format_framework_event("需求 story-abc123", template="https://x.test/{unknown}")
    assert msg == "需求 story-abc123"


def test_does_not_double_wrap_existing_markdown_link() -> None:
    msg = format_framework_event(
        "[需求 story-abc123](https://already.example.test/x)（框架事件）",
        template=TEMPLATE,
    )
    assert msg == "[需求 story-abc123](https://already.example.test/x)"
