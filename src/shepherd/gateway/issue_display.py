"""框架事件里的 Issue 标识显示 · Issue references in framework events.

用户裁定（2026-11-30）：

- 「（框架事件）」后缀可以去掉 —— **带需求编号的格式本身就是框架事件的判别标记**。
- ``需求 Xx`` / ``BUG Xx`` 默认纯文本。
- 若配置了 Issue 详情页地址模板，则标识符渲染为 Markdown 链接。

配置（二选一，环境变量优先）::

    # 实例 / Profile 配置（推荐）
    gateway:
      issue_url_template: "https://workbench.example/issues/{id}"

    # 环境变量
    SHEPHERD_ISSUE_URL_TEMPLATE="https://workbench.example/issues/{id}"

``{id}`` 是 Issue 内部 id（如 ``story-b483744f``）；也支持 ``{type}``
（``story`` / ``bug``）。模板不是 http(s) URL 或缺少 ``{id}`` ⇒ 一律回落纯文本，
**绝不生成半截链接**。

只作用于 ``kind=framework_event`` 的最终出站文本（见 ``delivery.DeliveryEngine``）
以及生命周期 / 阶段推进卡片正文的 key（``story_card``）；Agent 回复、工具进度、
审计留痕均不受影响。
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from urllib.parse import quote

from shepherd.config_loader import load_config_value

#: 旧的可辨识后缀 —— 在最终出站时剥掉（内部模板 / 测试仍可保留它）。
_MARKER_RE = re.compile(
    r"\s*[（(](?:框架事件|framework\s+event)[）)]", re.IGNORECASE
)

#: 只识别「类型词 + Issue id」，不碰正文里的普通单词。
#: ``(?<!\[)`` 避免把已经是 Markdown 链接的文本再包一层。
_ISSUE_REF_RE = re.compile(
    r"(?<!\[)(?P<label>需求|Story|Requirement|BUG|Bug)"
    r"\s+(?P<id>(?:story|bug|issue)-[A-Za-z0-9][A-Za-z0-9_-]{0,63})"
)


@lru_cache(maxsize=8)
def _configured_template(agent: str) -> str:
    """读取 Issue 详情页模板（环境变量优先；异常一律当未配置）。"""
    env = os.environ.get("SHEPHERD_ISSUE_URL_TEMPLATE", "").strip()
    if env:
        return env
    try:
        value = load_config_value("gateway.issue_url_template", agent=agent)
    except Exception:  # noqa: BLE001 - 配置缺失/损坏 ⇒ 纯文本，不影响事件投递
        return ""
    return str(value or "").strip()


def _render_url(template: str, issue_id: str, label: str) -> str:
    """把模板渲染成安全链接；任何可疑情况返回空串（⇒ 纯文本）。"""
    if not template or "{id}" not in template:
        return ""
    issue_type = "bug" if label.lower() == "bug" else "story"
    try:
        url = template.format(id=quote(issue_id, safe=""), type=issue_type)
    except (KeyError, IndexError, ValueError):
        return ""
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        return ""
    return url


def issue_key(issue_id: str, *, agent: str = "", label: str = "需求") -> str:
    """Issue 标识（可带详情页链接）· Issue key, optionally linked.

    用于卡片正文的「key + 名称」横向行：未配置 ``gateway.issue_url_template``
    ⇒ `` `story-xxx` ``；配置了合法模板 ⇒ ``[`story-xxx`](https://…)``。
    """
    value = (issue_id or "").strip()
    if not value:
        return ""
    tmpl = _configured_template(agent)
    url = _render_url(tmpl, value, label) if tmpl else ""
    return f"[`{value}`]({url})" if url else f"`{value}`"


def format_framework_event(
    text: str,
    *,
    template: str | None = None,
    agent: str = "",
) -> str:
    """去掉「（框架事件）」后缀，并在配置了详情页时把 Issue 标识变成链接。

    Args:
        text: 框架事件原文。
        template: 显式模板（测试 / 调用方覆盖）；``None`` ⇒ 读配置。
        agent: Profile 名（读取 Profile 覆盖配置用）。
    """
    if not text:
        return text

    text = _MARKER_RE.sub("", text)
    tmpl = _configured_template(agent) if template is None else template

    if not tmpl:
        return text

    def _link(match: re.Match[str]) -> str:
        label = match.group("label")
        issue_id = match.group("id")
        url = _render_url(tmpl, issue_id, label)
        if not url:
            return match.group(0)
        return f"[{label} {issue_id}]({url})"

    return _ISSUE_REF_RE.sub(_link, text)
