"""Execute shell commands on a Linux environment.

Soft discipline prompts: read/write/sqlite3 commands get a non-blocking
suggestion at the end of the output (read_file / search_files / write_file
/ patch / db_query tools). SelfGuard blocks dangerous self-operations.

P-Tools · ``workdir`` 走 ``flow.project_context.resolve_paths``（**唯一入口**，设计 §4.2 P2 / §十）：
  - 当前 Story 绑定了 Project ⇒ ``workdir`` 省略时**默认用项目主路径 primary**（cwd 只能有一个）
  - ``workdir`` 在**作用域基准**之外（有 Project = 集合外；无 Project = workspace 外，§十三）
    ⇒ 照常执行（cwd 照设）+ 结果标注 + 审计（**不硬拦**）
  - 未绑定 Project ⇒ ``workdir`` 省略 = workspace（基准内，改动前**逐字一致**）
"""

from __future__ import annotations

from .tool_policy import CLASS_EXECUTE, RISK_RISKY_WRITE, declare

import os
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from ..flow import project_context
from ..paths import get_workspace_path
from ..security.self_guard import (
    audit_block,
    check_command,
    format_block_message,
    prepend_approval_note,
    request_code_modify_approval,
)
from . import proc_registry
from .tool_limits import (
    PROC_HIT_COOLDOWN_ENV,
    PROC_HIT_DEGRADE_AFTER_ENV,
    PROC_WATCH_MAX_ENV,
    TERMINAL_MAX_TIMEOUT_ENV,
    TERMINAL_TIMEOUT_ENV,
    proc_hit_cooldown,
    proc_hit_degrade_after,
    proc_watch_max,
    terminal_timeout_default,
    terminal_timeout_max,
)


def _workspace_dir() -> Path:
    """Return the workspace root, creating it if necessary."""
    ws = Path(get_workspace_path())
    ws.mkdir(parents=True, exist_ok=True)
    return ws


# ── 软提示模式 · Soft-prompt patterns (non-blocking) ──────────────
# 读文件模式 · Read-file mode
_RE_READ_CMD = re.compile(
    r"\b(?:cat|head|tail|less|more)\s+"
    r"|\b(?:grep|rg|find)\s+"
    r"|\bls\b"
    r"|\bsed\s+-n\b"
)
# 写文件模式 · Write-file mode
_RE_WRITE_CMD = re.compile(
    r"\bsed\s+-i\b"
    r"|\b(?:echo|printf|cat|tee)\b[^|;&<>]*[>»]"
    r"|\b(?:mv|cp|rm|mkdir|touch)\b"
)
# 数据库查询 · SQLite query
_RE_SQLITE_CMD = re.compile(r"\bsqlite3\b")

_SOFT_PROMPTS = {
    "read": "[提示] 检测到文件读取命令，建议使用 read_file / search_files 工具（更安全、可审计）",
    "write": "[提示] 检测到文件写操作，建议使用 write_file / patch 工具（本操作已审计）",
    "sqlite": (
        "[提示] 检测到数据库查询，建议使用 db_query 工具（只读安全；db 只吃裸名 "
        "flow/memory/runtime/audit/identity/web，不接受路径）"
    ),
}

#: 被 SelfGuard 拦下时的 sqlite 专条提示 · Sqlite-specific hint for a blocked command.
#: 旧版软提示只在**执行之后**出现，而最需要这句话的正是「被拦下」这条路（#282 defect 3）：
#: 只读探针走 terminal + sqlite3 会撞保护目录（硬拒 / P0 审批卡），该给的答案是
#: 「用 db_query(db="<裸名>")」而不是一句「你无权修改」。
_SQLITE_BLOCK_HINT = (
    '[提示] 读库请用 db_query(db="<裸名>", sql="…") —— 裸名: '
    "flow / memory / runtime / audit / identity / web（**不接受路径**）；"
    "数据目录是 SelfGuard 保护目录，terminal 直连（sqlite3 / python3 -c / heredoc）"
    "⇒ 硬拒 / P0 审批卡 · use db_query for read-only DB access, never terminal sqlite3"
)


def _soft_prompt(command: str) -> list[str]:
    """非阻断软提示 · Non-blocking discipline hints for a terminal command.

    Returns: 命中的提示列表（按优先级 sqlite > write > read，最多一条）。
    """
    if not command or not command.strip():
        return []
    if _RE_SQLITE_CMD.search(command):
        return [_SOFT_PROMPTS["sqlite"]]
    if _RE_WRITE_CMD.search(command):
        return [_SOFT_PROMPTS["write"]]
    if _RE_READ_CMD.search(command):
        return [_SOFT_PROMPTS["read"]]
    return []


def _refusal_hints(command: str) -> list[str]:
    """拒绝 / 失败路径上的软提示 · Soft hints attached to a refusal.

    ``_soft_prompt`` 原先只在**执行成功之后**追加（被拦的那条什么都不说）；
    sqlite 命中时换成更确切的那一条（``db_query`` 的确切用法），其余沿用一般软提示。
    """
    if _RE_SQLITE_CMD.search(command or ""):
        return [_SQLITE_BLOCK_HINT]
    return _soft_prompt(command)


def _with_soft_prompts(text: str, prompts: list[str]) -> str:
    """把软提示追加到拒绝文案末尾 · Append soft hints to a refusal message."""
    if not prompts:
        return text
    return text + "\n" + "\n".join(prompts)


def _resolve_timeout(requested: int | None) -> tuple[int, str]:
    """→ ``(生效秒数, 拒绝文案)`` —— **超上限明确拒绝**，不默默截断。

    为什么拒绝而不是"截到上限"：截断会让调用方以为"我给了 900s"，实际只有 600s，
    行为与预期不符且**没有任何提示**（同一类隐形边界，只是换了个位置）。
    """
    if requested is None:
        return terminal_timeout_default(), ""
    try:
        value = int(requested)
    except (TypeError, ValueError):
        return 0, (
            f"❌ `timeout` 必须是整数秒，收到 {requested!r}。"
            f"（默认 {terminal_timeout_default()}s，前台上限 {terminal_timeout_max()}s）"
        )
    ceiling = terminal_timeout_max()
    if value < 1:
        return 0, f"❌ `timeout` 必须 ≥ 1 秒，收到 {value}。"
    if value > ceiling:
        return 0, (
            f"❌ 前台时间预算上限 {ceiling}s，收到 {value}s —— **本条未执行**。\n"
            f"   更长请**后台跑**再轮询：`nohup <命令> > /tmp/<名字>.log 2>&1 &`，"
            f"然后 `tail /tmp/<名字>.log`；或把动作拆小，单步 ≤ {ceiling}s。\n"
            f"   （默认值可用 `{TERMINAL_TIMEOUT_ENV}` 调整，上限用 "
            f"`{TERMINAL_MAX_TIMEOUT_ENV}` 调整）"
        )
    return value, ""


def _kill_process_group(proc: subprocess.Popen) -> str:
    """杀**整个进程组**（先 TERM，1s 不退再 KILL）· returns 结束标签。

    🔴 只杀直接子进程是不够的：`shell=True` 时脚本自己起的进程是**孙进程**，
    杀了 shell 它们照跑 —— 那就是"脚本已死、副作用还在继续"的半执行残留。
    """
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return "already-gone"
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return "already-gone"

    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.05)

    try:
        os.killpg(pgid, signal.SIGKILL)   # 组长死了，组里可能还有成员 ⇒ 补 KILL
    except ProcessLookupError:
        return "terminated"
    return "killed"


def _resolve_watch(raw: Any, *, background: bool) -> tuple[tuple[str, ...], str, str]:
    """→ ``(生效清单, 忽略说明, 拒绝文案)`` · Resolve the keyword-watch list.

    三条规则（每条都对应一类「隐形边界」）：

      1. **只有后台任务有意义**：前台命令跑完才返回，没有「边跑边观察」这回事
         ⇒ 明说忽略，不静默吞参数。
      2. **上限必须可见**（``PROC_WATCH_MAX``）：关键字越多越接近「把日志全搬过来」。
         超上限 ⇒ **明确拒绝**（不截断 —— 截断会让调用方以为「我给了 8 条」）。
      3. **字面子串**：关键字是日志里的字面词；按正则解释 ``total: 10`` /
         ``a+b`` 只会骗人（见 :mod:`shepherd.tools.proc_registry`）。
    """
    if raw is None:
        return (), "", ""
    if isinstance(raw, str):
        items: list[Any] = [raw]      # 单个字符串 = 一个关键字（不是拆成字）
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = list(raw)
    else:
        return (), "", (
            f"❌ `watch_patterns` 必须是字符串列表，收到 {type(raw).__name__}。"
            "**本条未执行**。"
        )

    cleaned: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            return (), "", (
                f"❌ `watch_patterns` 里每一条都必须是非空字符串 —— 收到 {item!r}。"
                "**本条未执行**。"
            )
        name = item.strip()
        if name not in cleaned:
            cleaned.append(name)
    if not cleaned:
        return (), "", ""

    if not background:
        return (), (
            f"注 · note: `watch_patterns` 只对后台任务有效（前台命令跑完才返回，"
            f"没有「边跑边观察」这回事）—— 本次已忽略 {cleaned!r}。\n"
        ), ""

    ceiling = proc_watch_max()
    if len(cleaned) > ceiling:
        return (), "", (
            f"❌ `watch_patterns` 最多 {ceiling} 条（`{PROC_WATCH_MAX_ENV}` 可调），"
            f"收到 {len(cleaned)} 条 —— **本条未执行**。\n"
            f"   挑真正代表「就绪 / 失败」的那几个关键字；命中通知本身也有限速"
            f"（同一条 {proc_hit_cooldown()}s 内只报一次，连续命中降级为仅在结束时通知）。"
        )
    return tuple(cleaned), "", ""


def _start_background(
    command: str, cwd: str, res: Any, note: str = "", watch: tuple[str, ...] = ()
) -> str:
    """起后台任务并**立即**返回句柄 · Spawn a background task, return its handle now.

    返回得越早越好 —— 起后台的全部意义就是**不占前台时间预算**（验收判据：
    5s 的任务 ⇒ 前台 < 1s 拿到句柄，且句柄下一轮仍可用）。

    输出落盘、进程组、状态与退出码全部交给
    :mod:`shepherd.tools.proc_registry`（句柄登记表）；结束时的**主动通知**与
    关键字**命中通知**（含限速）也由它触发。
    """
    registry = proc_registry.get_registry()
    try:
        record = registry.start(command, cwd, watch=watch)
    except proc_registry.ProcHandleError as exc:
        return f"❌ 无法起后台任务：{exc}"
    except OSError as exc:      # 起进程就失败（cwd 权限 / 资源不足…）
        return (
            f"❌ 无法起后台任务（起进程失败）：{exc}。**本条未执行** —— "
            f"检查 workdir 是否可进入、命令是否可以解析。"
        )

    handle = record.proc_id
    parts = [
        note + "🖥️ 已起后台任务 · background task started",
        f"句柄 · handle: `{handle}`",
        f"pid: {record.pid}",
        f"命令 · command: `{command}`",
        f"日志 · log: {registry.log_path(handle)}",
    ]
    if watch:
        parts.append(
            f"关键字监听 · watch: {list(watch)}（**字面子串**；命中通知受限速 ——"
            f"同一条 {proc_hit_cooldown()}s 内只报一次，累计 "
            f"{proc_hit_degrade_after()} 次后降级为仅在结束时通知）"
        )
    parts.extend([
        "",
        "⏱️ 不占前台时间预算 —— 接下来用 `process` 工具跟进"
        "（别用 `sleep` 等、别用 `pgrep` 探活）：",
        f'- `process(action="poll", proc_id="{handle}")` 看一眼（活着没 + 尾部）',
        f'- `process(action="wait", proc_id="{handle}", timeout={terminal_timeout_max()})` '
        "等它结束（退出码 + 尾部）",
        f'- `process(action="log", proc_id="{handle}", offset=0, limit=200)` 有界读日志',
        f'- `process(action="kill", proc_id="{handle}")` 终止（杀进程组）',
        "结束时**会主动推一条**完成 / 失败通知（退出码 + 尾部），不必盯着轮询。",
    ])
    return project_context.annotate("\n".join(parts), res)


def _run_bounded(command: str, cwd: str, budget: int) -> tuple[str, str, int, bool]:
    """在 *budget* 秒内跑 *command* · → ``(stdout, stderr, returncode, timed_out)``。

    超时**不丢已产生的输出**：`TimeoutExpired` 之后照样 `communicate()` 把管道里
    剩下的读回来。丢掉输出 = 调用方看不到"跑到哪了" ⇒ 只能整条重跑 ⇒ **副作用重放**
    （实测：一个 46s 的重启脚本被 30s 上限腰斩后重跑，生产服务被重启了 6 次）。
    """
    proc = subprocess.Popen(
        command,
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=cwd,
        start_new_session=True,      # 自成进程组 ⇒ 超时时能整组收掉
    )
    try:
        out, err = proc.communicate(timeout=budget)
        return out or "", err or "", (proc.returncode if proc.returncode is not None else 0), False
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:      # 兜底：管道被僵住的孙进程占着
            proc.kill()
            out, err = proc.communicate()
        return out or "", err or "", (proc.returncode if proc.returncode is not None else 0), True


async def _handler(
    command: str,
    workdir: str = "",
    timeout: int | None = None,
    background: bool = False,
    watch_patterns: Any = None,
) -> str:
    """Run *command* in the workspace directory and return combined output.

    SelfGuard: 执行前检查 — 命中拦截规则（自服务管理/自进程/机器级/保护目录写
    操作/编码绕过）直接拒绝或触发 code.modify P0 审批，不裸执行。

    Args:
        command: 要执行的 shell 命令。
        workdir: 工作目录（cwd）。省略 ⇒ 项目主路径 primary（无 Project ⇒ workspace，
            与改动前逐字一致）。支持别名 ``@<name>/...``。
        timeout: 本次命令的**前台时间预算**（秒）。省略 ⇒ ``SHEPHERD_TERMINAL_TIMEOUT``
            或默认值；超过前台上限 ⇒ **直接拒绝（本条不执行）**，并指路后台跑。
            超时**不等于命令没执行** —— 已产生的输出会一并返回，副作用可能已发生。
            ``background=True`` 时本参数不适用（后台任务不占前台时间预算）。
        background: 起**后台任务**并立即返回句柄 ``proc_<id>``。句柄登记表见
            :mod:`shepherd.tools.proc_registry`；之后用 ``process`` 工具跟进
            （``list`` / ``poll`` / ``log`` / ``wait`` / ``kill``）。
        watch_patterns: 关键字监听清单（**只对后台任务有效**）。任一关键字出现在
            新增输出行里 ⇒ 发一条**限速**的命中通知；命中累计到阈值后降级为
            「仅在结束时通知」（设计 §5.2 纪律 5）。字面子串匹配，不是正则。
    """
    # ── 软提示前置检查 · Soft-prompt pre-check (non-blocking) ──
    # 早算：被拒绝的那几条路（预算 / 监听 / SelfGuard）也要带上它（#282 defect 3）
    soft_prompts = _soft_prompt(command)

    # ── 时间预算先校验 · Validate the time budget FIRST ──
    # 放在最前：预算非法 ⇒ **本条压根不该开始**（不该先弹审批、更不该先跑一半）
    budget_note = ""
    if background:
        # 后台不占前台预算 ⇒ 前台上限对它不适用。**明说**，不静默丢参数：
        # 静默忽略 = 调用方以为「我给了时间上限」，实际没有（同一类隐形边界）。
        budget = terminal_timeout_default()
        if timeout is not None:
            budget_note = (
                f"注 · note: `background=True` 时 `timeout` 不适用（后台任务不占前台"
                f"时间预算）—— 本次已忽略 {timeout!r}；等结果用 "
                f'`process(action="wait", proc_id=…, timeout=…)`。\n'
            )
    else:
        budget, refusal = _resolve_timeout(timeout)
        if refusal:
            return _with_soft_prompts(refusal, _refusal_hints(command))

    # ── 关键字监听先校验 · Validate watch patterns BEFORE anything runs ──
    # 非法清单 ⇒ **本条未执行**：跑起来才发现「参数没生效」= 看着有监听、其实没有。
    watch, watch_note, watch_refusal = _resolve_watch(
        watch_patterns, background=background
    )
    if watch_refusal:
        return _with_soft_prompts(watch_refusal, _refusal_hints(command))

    # ── SelfGuard 检查 · SelfGuard check before execution ──
    guard = check_command(command)
    # 批准提示（#572）：`decision == "approval"` 且用户批准 ⇒ 把它 prepend 到**本次
    # 调用的最终结果**（成功 / 失败 / 非零退出 / 后台启动 都在下面各 return 前面拼）。
    # 以前批准分支只是「继续执行」，模型看不到「已获批准」⇒ 回答用户「没弹审批卡」。
    approval_note = ""
    if guard.blocked:
        audit_block("terminal", command, guard)
        if guard.decision == "approval":
            approved = await request_code_modify_approval("terminal", command, guard)
            if approved:
                audit_block("terminal", command, guard)  # 审批通过也留痕（decision=approval）
                # 审批通过 → 继续执行；批准提示随结果带回给模型
                approval_note = format_block_message(guard, approved=True)
            else:
                return _with_soft_prompts(
                    format_block_message(guard, approved=False), _refusal_hints(command)
                )
        else:
            return _with_soft_prompts(format_block_message(guard), _refusal_hints(command))

    ws_dir = _workspace_dir()
    # ── P-Tools · workdir 走唯一入口（省略 ⇒ primary / 越界标注 + 审计）──
    res = project_context.resolve_paths(workdir, tool="terminal", anchor=str(ws_dir))
    ws = res.target
    if not Path(ws).is_dir():
        return prepend_approval_note(
            approval_note, f"Error: workdir is not a directory: {workdir or ws}"
        )
    # ── 后台分支 · Background branch（§5.2 长任务的三个承诺）──
    # 位置在 SelfGuard 与 workdir 解析**之后**：后台**不是**绕过审批的旁路 ——
    # 拦截规则、审批路径、越界标注对后台任务一字不改（不同的只是「等不等它」）。
    # 软提示（read_file / write_file / db_query 的建议）不追加：后台任务是一条
    # 完整命令，指引已经在下面的跟进清单里，再叠一层提示只是噪音。
    if background:
        return prepend_approval_note(
            approval_note, _start_background(command, str(ws), res, budget_note, watch=watch)
        )

    # ── 软提示前置检查 · Soft-prompt pre-check (non-blocking) ──
    # （`soft_prompts` 已在函数入口算好：拒绝路径也要用同一条）
    try:
        stdout, stderr, returncode, timed_out = _run_bounded(command, str(ws), budget)
    except Exception as exc:                    # 兜底：起进程就失败（cwd 不存在等）
        return prepend_approval_note(
            approval_note,
            _with_soft_prompts(f"Error running command '{command}': {exc}", soft_prompts),
        )

    output_parts: list[str] = []
    if watch_note:
        output_parts.append(watch_note.rstrip())
    if timed_out:
        # 🔴 超时**不是**"没执行"：命令已经跑了一段，副作用可能已经发生。
        #    把那段输出一并交出去 —— 调用方据此判断"做到哪了"，而不是**盲重跑**
        #    （重跑 = 副作用再放一遍；实测一条 46s 脚本被截断后重跑，服务被重启 6 次）。
        output_parts.append(
            f"⏱️ 命令在 {budget}s 后被终止（前台时间预算）· "
            f"command timed out after {budget}s"
        )
        output_parts.append(
            "⚠️ **超时 ≠ 没执行**：命令已跑了一段，**副作用可能已经发生**"
            "（改过的文件 / 发过的请求 / 重启过的服务都不会回滚）"
        )
        output_parts.append(
            f"   预算不够就改**后台跑**：`nohup <命令> > /tmp/<名字>.log 2>&1 &` 再 "
            f"`tail /tmp/<名字>.log`；或把单步拆到 ≤ {budget}s。"
            f"（默认 `{TERMINAL_TIMEOUT_ENV}`、上限 `{TERMINAL_MAX_TIMEOUT_ENV}`，"
            f"当前前台上限 {terminal_timeout_max()}s）"
        )
        output_parts.append("── 超时前已产生的输出 ──")
        if not stdout.strip() and not stderr.strip():
            output_parts.append("(超时前没有产生输出)")

    if stdout:
        output_parts.append(stdout.rstrip())
    if stderr:
        output_parts.append(f"[stderr]\n{stderr.rstrip()}")
    if returncode != 0:
        output_parts.append(f"[exit code: {returncode}]")

    # ── 软提示追加 · Append non-blocking discipline hints ──
    if soft_prompts:
        output_parts.append("\n".join(soft_prompts))

    text = "\n".join(output_parts) if output_parts else "(no output)"
    # 越界 / 别名标注（无话可说 ⇒ 原样返回）；批准提示拼在最前
    return prepend_approval_note(approval_note, project_context.annotate(text, res))


#: 给模型看的**时间预算**说明 —— 边界必须可见（写死在代码里的上限 = 没人能规划）
_TIMEOUT_HINT = (
    f"时间预算 · Time budget: 前台默认 {terminal_timeout_default()}s"
    f"（环境变量 `{TERMINAL_TIMEOUT_ENV}` 可调），前台上限 {terminal_timeout_max()}s"
    f"（`{TERMINAL_MAX_TIMEOUT_ENV}`）。可用 `timeout` 显式指定；**超过上限直接拒绝**"
    "（不截断、不静默）。更长的活请**后台跑**："
    "`nohup <命令> > /tmp/<名字>.log 2>&1 &` 然后轮询 `tail /tmp/<名字>.log`，"
    "或把动作拆小。\n"
    "⚠️ **超时 ≠ 没执行** —— 命令可能已经跑了一半，已产生的输出会一并返回，"
    "**副作用可能已经发生**（改过的文件 / 发过的请求 / 重启过的服务都不会回滚）："
    "先看返回的输出判断做到哪了，别直接重跑。\n"
    "🖥️ 超过上限的活**别用 `sleep` 等**：`background=True` 起后台任务，"
    "**立即**返回句柄 `proc_<id>`（不占前台时间预算）；之后用 `process` 工具跟进"
    " —— `list` / `poll` / `log`（有界）/ `wait`（**等它真结束**）/ `kill`"
    "（杀进程组）。`sleep N` 是赌时间，`pgrep` 命中 ≠ 完成。\n"
    "🔔 任务**结束时主动推一条**完成 / 失败通知（退出码 + 尾部）—— 不必盯着轮询，"
    f"失败也不会静默。要盯日志里的关键字就传 `watch_patterns`：命中通知**受限速**"
    f"（同一条 {proc_hit_cooldown()}s 内只报一次，累计 {proc_hit_degrade_after()} 次"
    "后降级为仅在结束时通知），不会把聊天刷爆。"
)

terminal: dict[str, Any] = {
    "name": "terminal",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 跑命令：汇总回合**不给**；风险按命令文本动态细化
    # （安全命令 / 危险命令，见 security.approval._classify_command）。
    # ⚠️ 终端是「命令级」闸门（self_guard 的 kill/pkill/killall 进审批）—— 那是另一条
    #    线：它管任意命令文本，本声明管工具动作，两者不互相替代。
    "policy": declare(
        tool="terminal",
        sole={
            "risk": RISK_RISKY_WRITE,
            "summary_turn": False,
            "class": CLASS_EXECUTE,
            "hint": "execute-command",
        },
    ),
    "description": (
        "Execute shell commands on a Linux environment.\n\n"
        "Do NOT use cat/head/tail to read files — use read_file instead.\n"
        "Do NOT use grep/rg/find to search — use search_files instead.\n"
        "Do NOT use ls to list directories — use search_files(target='files') instead.\n"
        "Do NOT use sed/awk to edit files — use patch instead.\n"
        "Do NOT use echo/cat heredoc to create files — use write_file instead.\n"
        "Reserve terminal for: builds, installs, git, processes, scripts, network,\n"
        "package managers, and anything that needs a shell.\n\n"
        + _TIMEOUT_HINT + "\n\n"
        "项目上下文 · Project context: with a Project bound, `workdir` defaults to the "
        "project's primary path (omit it to run there) and `@<name>/...` aliases resolve "
        "to that project path; an out-of-project workdir still runs and is marked"
        "「⚠️ 超出项目路径范围」."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "The shell command to execute.",
            },
            "workdir": {
                "type": "string",
                "description": (
                    "Working directory (cwd) for the command. "
                    "省略 ⇒ 项目主路径 primary（无 Project 时 = workspace 根）。"
                    "支持别名 @<name>/路径。"
                ),
            },
            "timeout": {
                "type": "integer",
                "description": (
                    "前台时间预算（秒）· Foreground time budget in seconds "
                    f"(default: {terminal_timeout_default()}, "
                    f"max: {terminal_timeout_max()}; env "
                    f"{TERMINAL_TIMEOUT_ENV} / {TERMINAL_MAX_TIMEOUT_ENV}). "
                    "省略即用默认值；超过上限会被拒绝（更长请后台跑）。"
                    "超时**不代表命令没执行**：已产生的输出会一并返回，"
                    "副作用可能已经发生。"
                ),
            },
            "background": {
                "type": "boolean",
                "description": (
                    "起**后台任务**（默认 false = 前台）。true ⇒ **立即**返回句柄 "
                    "`proc_<id>`，**不占前台时间预算** —— 长活（构建 / 测试 / 部署 / "
                    "巡检）用它，之后用 `process` 工具跟进"
                    "（`list` / `poll` / `log` / `wait` / `kill`）。"
                    "此时 `timeout` 不适用（等结果用 `process(action=\"wait\", …)`）。"
                    "任务结束时**会主动推一条**完成 / 失败通知（退出码 + 尾部）。"
                ),
            },
            "watch_patterns": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "关键字监听（**只对后台任务有效**）· Keywords to watch in the "
                    "background task's output. 字面子串匹配（不是正则）；命中即发一条"
                    f"**限速**的命中通知：同一条 {proc_hit_cooldown()}s 内只报一次"
                    f"（`{PROC_HIT_COOLDOWN_ENV}`），累计到 "
                    f"{proc_hit_degrade_after()} 次后降级为「仅在结束时通知」"
                    f"（`{PROC_HIT_DEGRADE_AFTER_ENV}`）—— 通知洪水比不通知更糟。"
                    f"最多 {proc_watch_max()} 条（`{PROC_WATCH_MAX_ENV}`）；"
                    "超过上限 / 清单非法 ⇒ **本条未执行**。"
                ),
            },
        },
        "required": ["command"],
    },
    "handler": _handler,
}
