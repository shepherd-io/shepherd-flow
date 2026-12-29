"""状态语义字典（``GET /v1/meta/status-semantics``）。

依据：``docs/design/api-and-state-integrity.md`` §12「状态原值透传，语义字典单独提供，
接口层不做映射」。

🔴 为什么是**独立端点**而不是在响应里翻译：调用方一旦依赖「done 等于完成」这种
翻译，将来新增状态就会变成破坏性变更；原值透传 + 字典才是可演进的形状。
本模块**只描述**库里真实存在的取值，不发明新状态：

- ``issues.status`` / ``flow_phases.status`` / ``flow_tasks.status``：
  建表默认 ``open``，代码只会写 ``open`` / ``assigned``（0.8.2 · #540：有主未开工的
  投影态）/ ``in_progress`` / ``resolved``（036 起执行完成的落点是 ``resolved``）/
  ``done``（仅历史值，读侧仍当完成）/ ``archived``（Story 专有），见 ``flow/db.py``、
  ``flow/completion.py`` 与 ``flow/commands.py`` 的 ``SET status = …``。
- 领取 / Run / 交付 / 验收的取值来自迁移 ``023_state_integrity.sql`` 的 CHECK 约束 ——
  约束就是字典的**真源**，这里只是把它翻成人话。
"""

from __future__ import annotations

from typing import Any

SEMANTICS_VERSION = "2026-12-29"
SEMANTICS_KIND = "descriptive"  # 只描述，不做映射（接口层不改写 status）


def _value(meaning: str, *, terminal: bool = False, note: str = "") -> dict[str, Any]:
    item: dict[str, Any] = {"meaning": meaning, "terminal": bool(terminal)}
    if note:
        item["note"] = note
    return item


RESOURCES: dict[str, dict[str, Any]] = {
    "story": {
        "source": "issues.status",
        "values": {
            "open": _value("可开工（尚未有人接手）"),
            "assigned": _value(
                "已分配（有主，尚未开工）",
                note="0.8.2 · #540：投影结果 —— 有已指派任务且无 in_progress 任务",
            ),
            "in_progress": _value("进行中"),
            "reopen": _value(
                "打回待返工（0.5.4 起的独立状态：Review / QA rework、完成确认打回、追加 Task 自动重开）"
            ),
            "resolved": _value(
                "执行完成，等待验收",
                note="resolved ≠ done：done 由人类验收产生；resolved ≠ archived",
            ),
            "done": _value(
                "已完成（人类验收后）",
                note="done ≠ archived：done 后仍可补充会话与复盘",
            ),
            "archived": _value("已归档（终态，只读语义）", terminal=True),
        },
    },
    "phase": {
        "source": "flow_phases.status",
        "values": {
            "open": _value("未开始"),
            "in_progress": _value("进行中（该阶段有任务在跑）"),
            "done": _value("已完成", terminal=True),
        },
    },
    "task": {
        "source": "flow_tasks.status",
        "values": {
            "open": _value("待领取"),
            "assigned": _value("已分配（有主，尚未开工）"),
            "in_progress": _value("已领取并执行中"),
            "resolved": _value("执行完成（正名；036 起的新落点）"),
            "done": _value("已完成（历史值，只读保留）"),
            "legacy_done": _value("已完成（历史 done 的迁移保留名）"),
        },
    },
    "claim": {
        "source": "task_claims.state（023 CHECK 约束）",
        "values": {
            "active": _value("持有租约（同一任务同时只能有一条 active）"),
            "released": _value("主动释放或改派后交还", terminal=True),
            "expired": _value("租约过期（时间由服务端判定）", terminal=True),
            "revoked": _value("被撤权（成果可被继承，claim 不可继承）", terminal=True),
            "revoked_no_artifact": _value("被撤权且无可继承成果", terminal=True),
        },
    },
    "run": {
        "source": "runs.state（023 CHECK 约束）",
        "values": {
            "running": _value("执行中"),
            "blocked": _value("报告阻塞（不算失败，等外部输入）"),
            "cancel_requested": _value("已请求停止（执行者尚未确认）"),
            "stopped": _value("执行者已确认停止", terminal=True),
            "orphaned": _value("心跳丢失、可被接管", terminal=True),
            "expired": _value("租约到期", terminal=True),
        },
    },
    "delivery": {
        "source": "delivery_manifests.state（023 CHECK 约束）",
        "values": {
            "submitted": _value("已提交，等验收"),
            "accepted": _value("验收通过"),
            "rejected": _value("验收退回（需新建交付与验收，旧结论不可改）", terminal=True),
            "undecidable": _value("无法判定（证据不足）", terminal=True),
            "superseded": _value("被新交付顶替（不再参与门禁）", terminal=True),
        },
    },
    "acceptance": {
        "source": "acceptance_tasks.state / verdict（023 CHECK 约束）",
        "values": {
            "open": _value("待接单"),
            "in_review": _value("验收中"),
            "done": _value("已出结论", terminal=True),
            "cancelled": _value("已取消", terminal=True),
            "superseded": _value("被同一交付的下一次验收顶替（终态，无结论）", terminal=True),
            "pass": _value("结论：通过", terminal=True),
            "reject": _value("结论：退回", terminal=True),
            "undecidable": _value("结论：无法判定", terminal=True),
        },
    },
}

#: 与 ``api-v1.yaml`` 的错误码枚举无关 —— 这里只有状态，不含错误。
TRAILER = {
    "status_passthrough": True,
    "semantics_are_descriptive": True,
    "unknown_values": "未登记的原值照常透传（字典缺失不等于数据非法）",
}


def payload() -> dict[str, Any]:
    """整本字典（结构稳定：``resources.<kind>.{source,values}``）。"""
    return {
        "version": SEMANTICS_VERSION,
        "kind": SEMANTICS_KIND,
        "resources": {name: dict(body) for name, body in RESOURCES.items()},
        **TRAILER,
    }


__all__ = ["RESOURCES", "SEMANTICS_KIND", "SEMANTICS_VERSION", "TRAILER", "payload"]
