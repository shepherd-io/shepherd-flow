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
#: `context` 上限（匹配行前后各 N 行）—— 0 = 关闭（默认）；**超上限拒绝**（不静默截断）。
#: 设计：docs/design/terminal-alternatives.md §4.2 · 0.8.0 #232 M3。
SEARCH_CONTEXT_MAX = 5


# ── list_dir · 目录清单（0.8.0 · #232 M2 · 设计 §4.1.3）─────────────────────
# 与 search_files 同一纪律：**一处登记，别处引用** —— schema 默认值 / 上限校验 /
# 截断文案都读这里，不许在 list_dir.py 里另写字面量。
#: `limit` 默认值（模型可省参数 · 与 search_files 的 50 不同：目录清单看全一层更有用）
LIST_DIR_DEFAULT_LIMIT = 200
#: `limit` 上限（超限**拒绝**，不静默截断）；500 条 ≈ 一层目录的常规规模
LIST_DIR_MAX_LIMIT = 500
#: `depth` 上限（0 = 只列本层；超限拒绝）；再深就该换 path 逐个看了
LIST_DIR_MAX_DEPTH = 3
#: 总输出硬上限（字节）—— 与 ``SEARCH_MAX_OUTPUT_BYTES`` 同量级；截断保头 + 尾标
LIST_DIR_MAX_OUTPUT_BYTES = 50_000
#: 遍历访问上限（条目数）—— 防深树/大目录拖死（到上限即停并在结果里说明）
LIST_DIR_MAX_VISIT = 20_000
#: 墙钟预算（秒）—— 阻塞遍历跑在 ``asyncio.to_thread`` 里，但预算要按墙钟判
LIST_DIR_TIMEOUT = 5


# ── git · 只读 git 检查（0.8.0 · #232 M4 · 设计 §4.3.2）─────────────────────
# 与 search_files / list_dir 同一纪律：**一处登记，别处引用** —— schema 默认值 /
# 上限校验 / 截断文案都读这里，不许在 git_tool.py 里另写字面量。
#: 子进程超时默认值（秒）—— 只读命令，15s 足够看大多数仓库
GIT_TIMEOUT_DEFAULT = 15
#: 子进程超时上限（秒）—— 超限**执行前拒绝**（不静默截断）
GIT_TIMEOUT_MAX = 60
#: 输出硬上限（字节）—— 截断保头 + 尾标（与 SEARCH/LIST_DIR 同量级）
GIT_MAX_OUTPUT_BYTES = 50_000
#: `log` 条数默认值（模型可省参数）
GIT_LOG_DEFAULT_LIMIT = 20
#: `log` 条数上限（超限拒绝，不静默截断）
GIT_LOG_MAX_LIMIT = 200
#: `diff` 的 `-U` 上下文行数上限（超限拒绝）
GIT_DIFF_CONTEXT_MAX = 10


# ── background processes · 后台进程（§5.2 长任务的三个承诺）────────────────────
# 与 §5.1 同一纪律：**一处登记，别处引用** —— 工具 schema、拒绝文案、回收逻辑
# 都从本表取值，任何一处都不许再写一遍字面量（否则又变成两处真相）。
#
# 为什么这些边界必须登记：后台任务不占前台预算，代价是**边界换了个位置** ——
# 并发数不封顶 = 进程泄漏；返回输出不封顶 = 一次 `log` 炸掉模型上下文；
# 句柄不设 TTL = 磁盘上无限堆积；`wait` 不设上限 = 又变回盲等。
PROC_MAX_CONCURRENT_ENV = "SHEPHERD_PROC_MAX_CONCURRENT"
PROC_MAX_CONCURRENT_DEFAULT = 8

PROC_OUTPUT_LIMIT_ENV = "SHEPHERD_PROC_OUTPUT_LIMIT"
#: 单个后台任务**返回给调用方**的输出上限（字节）—— 截断**保尾**（尾巴是结论）
PROC_OUTPUT_LIMIT_DEFAULT = 32_768

PROC_HANDLE_TTL_ENV = "SHEPHERD_PROC_HANDLE_TTL"
#: 句柄存活 TTL（秒）—— 只回收**已结束**的句柄（在跑的过期会被静默丢弃）
PROC_HANDLE_TTL_DEFAULT = 86_400

PROC_WAIT_MAX_ENV = "SHEPHERD_PROC_WAIT_MAX"
#: `process(action="wait")` 单次等待上限（秒）—— 与前台上限同量级
PROC_WAIT_MAX_DEFAULT = 600

#: `poll` / `wait` 返回的尾部行数 · tail lines returned by poll / wait
PROC_TAIL_LINES = 20
#: `process(action="log")` 默认返回行数 · default line count for the log action
PROC_LOG_DEFAULT_LIMIT = 200

# ── 通知与事件限速 · Notifications & event rate limiting（§5.2 纪律 2 与 5）──
# 与上面同一纪律：**一处登记，别处引用**。
#
# 为什么通知也要有边界：①**完成通知**必须必达（不许静默），所以它**不受**下面
# 两个旋钮影响；②**命中通知**（关键字监听的逐条命中）会随输出量线性增长 ——
# 一条每秒打印一行的任务十秒就够把聊天刷爆，而**通知洪水比不通知更糟**
# （人被淹了以后连真通知也看不见）。所以命中通知必须冷却 + 可降级。
PROC_HIT_COOLDOWN_ENV = "SHEPHERD_PROC_HIT_COOLDOWN"
#: 同一「任务 × 关键字」的命中通知冷却（秒）—— 窗口内只报一次
#: （15s 取自设计 §5.2 纪律 5；窗口内的命中**不丢**，只是不逐条报）
PROC_HIT_COOLDOWN_DEFAULT = 15

PROC_HIT_DEGRADE_AFTER_ENV = "SHEPHERD_PROC_HIT_DEGRADE_AFTER"
#: 同一命中累计到多少次 ⇒ **降级为「仅在结束时通知」**
#: （降级通告只发一次，之后的命中只计数、不再打扰）
PROC_HIT_DEGRADE_AFTER_DEFAULT = 3

PROC_WATCH_MAX_ENV = "SHEPHERD_PROC_WATCH_MAX"
#: 单任务可登记的关键字条数上限（防「关键字比日志还长」）
PROC_WATCH_MAX_DEFAULT = 5


def proc_hit_cooldown() -> int:
    """命中通知冷却（秒）· per-key hit-notification cooldown in seconds."""
    return env_int(PROC_HIT_COOLDOWN_ENV, PROC_HIT_COOLDOWN_DEFAULT)


def proc_hit_degrade_after() -> int:
    """命中降级阈值（累计命中次数）· hit count that triggers degradation."""
    return env_int(PROC_HIT_DEGRADE_AFTER_ENV, PROC_HIT_DEGRADE_AFTER_DEFAULT)


def proc_watch_max() -> int:
    """单任务关键字条数上限 · cap on watch patterns per task."""
    return env_int(PROC_WATCH_MAX_ENV, PROC_WATCH_MAX_DEFAULT)


def proc_max_concurrent() -> int:
    """并发后台进程数上限（防泄漏）· cap on concurrent background processes."""
    return env_int(PROC_MAX_CONCURRENT_ENV, PROC_MAX_CONCURRENT_DEFAULT)


def proc_output_limit() -> int:
    """单任务返回输出上限（字节，截断保尾）· per-task returned-output cap in bytes."""
    return env_int(PROC_OUTPUT_LIMIT_ENV, PROC_OUTPUT_LIMIT_DEFAULT)


def proc_handle_ttl() -> int:
    """句柄存活 TTL（秒）· handle time-to-live in seconds."""
    return env_int(PROC_HANDLE_TTL_ENV, PROC_HANDLE_TTL_DEFAULT)


def proc_wait_max() -> int:
    """`process(action="wait")` 单次等待上限（秒）· single-wait ceiling in seconds."""
    return env_int(PROC_WAIT_MAX_ENV, PROC_WAIT_MAX_DEFAULT)
