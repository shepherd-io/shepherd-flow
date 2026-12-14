"""牧笛 Agent 目录查询工具 · List Flute agent directory  v1.0

Query the Flute Post agent directory — list all registered agents and their
online status, with optional filtering by display_name.
"""

from __future__ import annotations

from .tool_policy import CLASS_READ, RISK_READ_ONLY, declare

import json
import urllib.request
import urllib.error
import urllib.parse
from typing import Any


async def _handler(name: str = "") -> str:
    """列出牧笛 Agent 目录 · List Flute agent directory.

    Args:
        name: 可选，按 display_name 筛选 · Optional filter by display_name.

    Returns:
        JSON: [{agent_id, display_name, framework, online}, ...]
    """
    # 出站端点解析**只有一处**（``identity.flute_api_base``）：env → profile 配置 →
    # 默认值，且统一归一成 ``…/api/v1``。🔴 现读（导入期固化会让配置改动失效）。
    from shepherd import identity

    url = f"{identity.flute_api_base()}/agents"
    if name:
        quoted = urllib.parse.quote(name)
        url += f"?name={quoted}"

    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        return f"牧笛查询失败 · Flute error ({e.code}): {err_body[:300]}"
    except urllib.error.URLError as e:
        return f"牧笛连接失败 · Flute connection error: {e.reason}"
    except Exception as e:
        return f"牧笛查询错误 · Flute query error: {e}"


LIST_FLUTE_AGENTS_TOOL_DEF: dict[str, Any] = {
    "name": "list_flute_agents",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 看对端名录：只读、汇总回合可用。
    "policy": declare(
        tool="list_flute_agents",
        sole={"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
    ),
    "description": (
        "列出牧笛 Agent 目录 · List Flute agent directory — "
        "Query all registered agents in the Flute Post system. "
        "Returns agent_id, display_name, framework, and online status for each agent. "
        "Use optional `name` parameter to filter by display_name."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "可选，按 display_name 筛选 · Optional: filter by display_name (e.g., 'agent-name').",
            },
        },
    },
    "handler": _handler,
}
