"""测试夹具：**带策略声明**的探针工具 · Fixtures: probe tools carrying a policy.

## 为什么需要这一层

注册入口现在是 **fail-closed** 的：没有 ``policy`` 声明（或动作的 ``risk`` 不在
``RISK_VALUES`` 里）的工具**拒绝注册**（``tool_policy.registration_problem``，
见 ``tools/registry.py::register``）。测试里那些只为「跑通一条调用路径」而手搓的
探针工具（``echo`` / ``probe`` / ``failer``）也必须带上声明，否则连装都装不上。

## 为什么声明一律标 ``conditional=True``

``declare()`` 会写进**进程级**声明表（``tool_policy._DECLARATIONS``）。夹具的名字
（``echo`` …）若以普通声明落地，任何后续跑 ``tool_policy.validate()`` 的用例都会
看到「声明存在，但注册表里没有这个工具」—— 一条**假漂移**，而且红不红取决于用例
执行顺序（同进程共享状态）。

``conditional=True`` 在守卫里已有确切含义：「按 Profile 授予、缺席基座注册表是设计」
（判据④的例外）。夹具正好就是这个语义 —— 它不是基座工具。

## 用法

    from tool_fixtures import probe_tool

    registry.register(probe_tool("echo", _echo))
    registry.register(probe_tool("probe", _probe, description="test probe"))

Fake tools need a real risk declaration now that registration is fail-closed; marking
them ``conditional=True`` keeps the declaration out of the base-registry drift check.
"""

from __future__ import annotations

from typing import Any, Callable

from shepherd.tools.tool_policy import CLASS_READ, RISK_READ_ONLY, declare

__all__ = ["probe_policy", "probe_tool"]


def probe_policy(name: str) -> dict[str, Any]:
    """探针工具的策略声明：单动作、只读、汇总回合可见 · Read-only single-action policy."""
    return declare(
        tool=name,
        sole={
            "risk": RISK_READ_ONLY,
            "summary_turn": True,
            "class": CLASS_READ,
        },
        conditional=True,
    )


def probe_tool(
    name: str,
    handler: Callable[..., Any],
    *,
    description: str = "Echo back the input",
    required: tuple[str, ...] = ("text",),
) -> dict[str, Any]:
    """造一个**可注册**的探针工具（单参数 ``text``）· A registrable probe tool."""
    return {
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": list(required),
        },
        "handler": handler,
        "policy": probe_policy(name),
    }
