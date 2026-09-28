"""工具边界登记表 · Tool limits registry —— **一处登记，别处引用**。

为什么要有这张表：工具的"边界"（**时间预算** / 输出上限 / 条数上限）如果只写在代码里，
**模型看不见、人也不知道** —— 于是既没法按它规划动作，也没法在它不够时决策。
更糟的是：超时那一刻**副作用已经发生**（改过的文件、发过的请求、重启过的服务都不会
回滚），而看不见边界 ⇒ 只有撞上才知道 ⇒ 只能重跑 ⇒ **副作用被重放**。

对齐参照：Hermes ``tools/tool_output_limits.py``。那份只登记**输出**上限；本表把
**超时**一并登记 —— 时间预算是同一类隐形边界，而且踩起来更疼（有副作用）。

约定：
* 每个上界都带**默认值 + 环境变量名**：运维可调，不必改代码。
* 工具 schema 里的默认/上限**从本表取值**，不另写字面量（否则又变成两处真相）。
* 改这里的数字 ⇒ 同批更新 ``docs/design/tool-system.md`` 的边界表。
"""

from __future__ import annotations

import os


def env_int(name: str, default: int) -> int:
    """读环境变量里的正整数；空 / 非法 / 非正 ⇒ 退回默认值（不抛、不静默变 0）。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


# ── terminal · 时间预算（对齐 Hermes：默认 180s、前台上限 600s）──────────────
# 180s = 3 分钟：绝大多数指令（构建、安装、脚本、git、联网）都够；
# 上限之外的走**后台**（`nohup … &` + 轮询日志），而不是把前台预算越调越大。
TERMINAL_TIMEOUT_ENV = "SHEPHERD_TERMINAL_TIMEOUT"
TERMINAL_MAX_TIMEOUT_ENV = "SHEPHERD_TERMINAL_MAX_TIMEOUT"
TERMINAL_TIMEOUT_DEFAULT = 180
TERMINAL_TIMEOUT_MAX = 600


def terminal_timeout_default() -> int:
    """前台默认时间预算（秒）· default foreground time budget."""
    return env_int(TERMINAL_TIMEOUT_ENV, TERMINAL_TIMEOUT_DEFAULT)


def terminal_timeout_max() -> int:
    """前台时间预算上限（秒）· foreground ceiling.

    上限不得小于默认值，否则"默认值自己就越界"（配置非法 ⇒ 按下限兜住）。
    """
    return max(env_int(TERMINAL_MAX_TIMEOUT_ENV, TERMINAL_TIMEOUT_MAX), terminal_timeout_default())


# ── search_files · 输出与超时 ────────────────────────────────────────────────
SEARCH_TIMEOUT_DEFAULT = 30
SEARCH_TIMEOUT_MAX = 300
SEARCH_MAX_OUTPUT_BYTES = 50_000
SEARCH_MAX_LINE_LENGTH = 2_000
SEARCH_DEFAULT_LIMIT = 50
SEARCH_MAX_RESULTS_TO_FETCH = 2_000
