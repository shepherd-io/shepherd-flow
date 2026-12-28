"""search_files — 文件搜索 · File Search

按内容搜索文件，或按文件名模式查找文件。
Search file contents by regex, or find files by glob pattern.

target='content' → 正则搜索文件内容（**进程外**：rg 首选 → grep 回退 → 都没有则报错）
target='files'   → 按文件名查找（**进程外**：rg --files 首选 → find 回退）

⚠️ 架构铁律 · Architectural invariant
    （缘起 · 2026-09-16 18:33:57 全机 OOM：常驻监听服务的 python3 anon-rss 3.22 GB
      被内核击杀 —— 根因是内容搜索在 **agent 进程内**逐文件 read 内容 + Python 正则）

    **一切搜索都在子进程里跑**：agent 进程**从不**打开、读取、或用 Python 正则匹配
    被搜索文件的内容。内存天然隔离 —— 子进程爆了不牵连 agent。
    All searching runs in a CHILD process. The agent process never opens or reads the
    contents of the files being searched; memory is isolated by construction.

    旧实现里那条「在 agent 进程内逐文件 read 内容」的 Python 回退路径已被**删除**，
    且**禁止**以任何理由加回来（「只是个小回退」也不行 —— 事故就是这么发生的）。
    The old in-process Python fallback path was deleted on purpose. Do NOT reintroduce it.

设计对齐 · Aligned with Hermes ``tools/file_operations.py``：
  - 内容搜索 ``rg`` → ``grep`` → 报错（``:2075-2086``，**绝不静默降级**）
  - 文件名搜索优先 ``rg --files``（尊重 .gitignore + 跳过隐藏目录，``:1954``）
  - ``grep`` 回退带 ``--exclude-dir='.*'``（``:2222``）；``find`` 回退带 ``-not -path '*/.*'``（``:1969``）
  - 输出封顶 `max_bytes=50_000` / `max_line_length=2000`
    （数字登记在 ``tools/tool_limits.py`` —— **一处登记，别处引用**；对齐 Hermes
    的 ``tools/tool_output_limits.py``）
  - 分页 ``limit`` + ``offset``（``normalize_search_pagination``，``:671``）
  - ⚠️ **退出码语义 · exit-code semantics**：``grep`` 的 ``exit 2`` 有
    **两种**含义，不能一律当硬错误 ——
      (a) **逐路径不可读**（``Permission denied``）：树照走完，只是这几个路径没读到
          ⇒ 语义 = 「**无匹配（部分路径没读到）**」，**不是**搜索失败；
      (b) **引擎整体失败**（非法正则 / 参数错）：这次搜索根本没跑成 ⇒ 真失败。
    区分靠诊断行内容，见 ``_split_diagnostics`` / ``_is_access_error``；
    ``rg`` 的 ``exit 2`` **只有** (b) 一种含义 ⇒ **不得**套用该判定。
    grep's exit 2 is ambiguous (per-path EACCES vs a real engine failure); rg's always
    means the latter.

P-Tools · 项目上下文（设计 §4.2 P2 / §十 第 1 条）：
  路径解析**统一走** ``flow.project_context.resolve_paths`` —— 当前 Story 绑定了 Project 时，
  ``path`` **省略** ⇒ **搜全部项目路径**（多路径 = 多次子进程 + 合并）；``@别名`` 可用；
  越界路径**照常搜**（不硬拦）+ 结果标注「⚠️ 超出项目路径范围」+ 落一条审计。
  未绑定 Project ⇒ ``path`` 省略 = 进程 cwd（与改动前**逐字一致**）。

P-Story · 未绑定 + 大范围搜索 ⇒ **温和提示**（设计 §4.2 P3 / §P0「0 个 ⇒ 通用行为 + 温和提示」）：
  **未绑定** Story 搜到**大范围** root ⇒ 结果尾部加一条提示「要不要把这个范围固化成 Project」
  + **怎么建**（一行）。🔴 **不阻断**：搜索照常跑完、结果照常返回，提示只是尾注；
  **已绑定 / 小范围 ⇒ 一个字都不加**（提示必须有边界，否则等于噪音）。见 :func:`unbound_scope_hint`。

M3 · 三个 grep 开关（0.8.0 · #232 M3 · [terminal 的分类与替代工具](terminal-alternatives.md) §4.2）：
  ``ignore_case``（grep -i / rg --ignore-case）· ``literal``（grep -F / rg --fixed-strings）·
  ``context``（grep -C N / rg --context N，0–``SEARCH_CONTEXT_MAX``）。
  ① **默认全给 False / 0 时 argv 与输出逐字节不变**（旗标只在为真时才追加）；
  ② 非法组合**执行前拒绝**（一条说明文案，不静默忽略，见 :func:`_normalise_switches`）：
     ``context > 0`` 而 ``target='files'`` 或 ``output_mode != 'content'``；
     ``ignore_case`` / ``literal`` 而 ``target='files'``（glob 没有正则匹配）；``context`` 超上限；
  ③ ``context > 0`` 时引擎把上下文行写成 ``path-line-text``（``-`` 分隔）、组间 ``--``
     ⇒ 解析走 :func:`_parse_context_blocks`（块 = 一次匹配 + 上下 N 行；``limit``/``offset`` 按块计）；
  ④ grep 的 ``-E`` 与 ``-F`` **互斥** ⇒ ``literal=True`` 时**替换**匹配器旗标（不是追加）。

All output is bilingual: Chinese · English.
"""

from __future__ import annotations

from .tool_policy import CLASS_READ, RISK_READ_ONLY, declare

import io
import asyncio
import fnmatch
import logging
import re
import selectors
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..flow import project_context
from . import tool_limits
from .concurrency import search_files_is_concurrency_safe

logger = logging.getLogger(__name__)

# ── S3 硬上界 · Hard output caps ──────────────────────────────────────
#
# 🔴 **数字不写在这里** —— 全部登记在 ``tools/tool_limits.py``（一处登记，别处引用），
#    这里只把名字接下来，让老调用点（含测试）继续按原名 import。
#
# 三层封顶，缺一不可 · Three caps, all mandatory：
#   ① 单条结果行 ≤ MAX_LINE_LENGTH —— 防 minified 单行把结果撑成 MB 级
#   ② 总输出 ≤ MAX_OUTPUT_BYTES —— 对齐 Hermes 的 max_bytes
#   ③ 子进程回读 ≤ MAX_STDOUT_CAPTURE_BYTES —— 引擎再能输出，agent 内存也不随之增长
MAX_LINE_LENGTH = tool_limits.SEARCH_MAX_LINE_LENGTH       # 单条结果行上限（字符）
MAX_OUTPUT_BYTES = tool_limits.SEARCH_MAX_OUTPUT_BYTES     # 总输出上限（字节）
DEFAULT_LIMIT = tool_limits.SEARCH_DEFAULT_LIMIT           # 结果条数默认值
MAX_RESULTS_TO_FETCH = tool_limits.SEARCH_MAX_RESULTS_TO_FETCH   # 单次最多解析条数
DEFAULT_TIMEOUT_SECONDS = tool_limits.SEARCH_TIMEOUT_DEFAULT     # 子进程超时（秒）
MAX_TIMEOUT_SECONDS = tool_limits.SEARCH_TIMEOUT_MAX             # 超时参数上限
MAX_CONTEXT_LINES = tool_limits.SEARCH_CONTEXT_MAX               # `context` 上限（前后各 N 行）
MAX_STDOUT_CAPTURE_BYTES = 1_048_576   # 子进程 stdout 回读硬上界 1 MB · capture cap
_MAX_DIAGNOSTIC_LINES = 20        # 引擎诊断行最多回显多少条 · diagnostics shown
_NOTE_RESERVE_BYTES = 600         # 给尾部截断提示预留的字节 · reserve for tail notes
_READ_CHUNK_BYTES = 65_536        # 单次读管道字节 · pipe read chunk size
_REAP_TIMEOUT_SECONDS = 5         # 子进程回收等待 · reap timeout

# 结果行形状 · match line shape：``path:lineno:content``
# 路径可能含冒号 ⇒ path 用非贪婪匹配（第一个 ``:<数字>:`` 即分隔点）
_LINE_NUMBER_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+):(?P<content>.*)$")

# 引擎诊断行前缀（stderr 与 stdout 合流，需按形状区分，不能当成匹配行）
# Tool diagnostics are merged into stdout (stderr=STDOUT) — classify by prefix,
# never let them be parsed as matches.
_TOOL_PREFIXES = ("rg:", "grep:", "find:", "sort:", "bash:", "sh:")

# ── 退出码 2 的两种语义 · the two meanings of exit code 2 ──────────────
#
# grep 的 ``exit 2`` **不只**代表「引擎报错」（旧实现的缺陷：一律当硬错误
# ⇒ 「无匹配 + 有不可读文件」被报成「❌ 搜索失败」，把人和模型都带偏）：
#
#   (a) **逐路径不可读** —— ``grep: <path>: Permission denied``：树照走完，只是这几个
#       路径没读到 ⇒ 正确语义 = 「**无匹配（部分路径没读到）**」，**不是**失败。
#   (b) **引擎整体失败** —— 非法正则 / 参数错 / 用法错：这次搜索根本没跑成 ⇒ 真失败。
#
# 二者都是一行 ``grep: <path>: <原因>``，只能靠**原因**区分：
#   原因命中 _ACCESS_ERROR_MARKERS ⇒ (a)；否则 (b)。
# ⚠️ ``rg`` 的 ``exit 2`` **只有** (b) 一种含义 ⇒ 本判定**只对 grep 生效**（勿误改 rg）。
# 判定必须**可发现**：跳过数写进返回值（见 ``_skipped_note``），静默跳过 = 校正成看不见。
_ACCESS_ERROR_MARKERS: tuple[str, ...] = (
    "permission denied",                    # EACCES · en
    "operation not permitted",              # EPERM
    "拒绝访问", "权限不够", "权限不足",       # EACCES · zh_CN / zh_TW
    "no such file or directory",            # 搜索途中被删/移走 ⇒ 同样是「这个路径没读到」
    "没有那个文件或目录",
)

# 多路径合并时，从各 root 的小节里**回读**跳过数（字符串里带着机器可读的计数）
# Re-read the per-root skip count when merging multiple roots.
_SKIP_COUNT_RE = re.compile(r"⏭️ 跳过 (\d+) 个不可读")

# ── S2 默认排除（第二层：显式大目录剪枝）· Explicit heavy-dir pruning ──
#
# 三层排除 · Three layers：
#   ① 引擎层 —— rg 尊重 .gitignore + 跳过隐藏目录与二进制；grep 用 -I（二进制）
#      + --exclude-dir='.*'（隐藏目录）
#   ② 显式剪枝 —— 本表（覆盖 node_modules / venv / site-packages 等**非隐藏**的重目录）
#   ③ 项目路径白名单 —— 属「项目路径」P 系列，不在本工具内（另卡）
#
# 注意 · Note：刻意**不**把 .hermes / .shepherd 列进来 —— Agent 需要搜自己的配置与技能。
#   把隐藏目录**显式**作为 search path 传入时，本工具的隐藏排除会为它放开
#   （显式路径优先 · an explicitly given hidden root is searched）。
EXCLUDED_DIRS: tuple[str, ...] = (
    # 版本控制 · VCS
    ".git", ".hg", ".svn",
    # 依赖 · dependencies
    "node_modules", "bower_components", "venv", ".venv", "virtualenv",
    "site-packages", "dist-packages",
    # 缓存 / 构建产物 · caches & build artifacts
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
    ".cache", ".npm", ".yarn", ".pnpm-store",
    ".cargo", ".rustup", ".gradle", ".idea", ".vscode",
)


# ── 引擎可用性 · engine availability ─────────────────────────


def _has_command(name: str) -> bool:
    """命令是否在 PATH 中 · Is the command on PATH?"""
    return shutil.which(name) is not None


def _content_engine() -> str | None:
    """内容搜索引擎：rg 首选 → grep 回退 → None（调用方负责**报错**）。

    绝不返回「进程内引擎」—— 那条路已删除（见模块 docstring 的架构铁律）。
    """
    if _has_command("rg"):
        return "rg"
    if _has_command("grep"):
        return "grep"
    return None


def _rg_fallback_note(kind: str) -> str:
    """rg 缺失的**可发现**提示 —— 绝不静默降级。
    Discoverable notice when ripgrep is absent — never degrade silently.

    背景 · Why：本机曾长期无 rg，于是每一次搜索都静默走「又慢又危险」的进程内
    Python 回退路径，直到 2026-09-16 把整机打 OOM 才有人发现。
    Silent fallback = invisible risk。提示必须出现在返回值里（模型/人都能看到），
    同时落一条 ``logger.warning``（网关日志可查）。
    """
    what = "内容搜索" if kind == "content" else "文件名查找"
    what_en = "content search" if kind == "content" else "file-name search"
    fallback = "grep" if kind == "content" else "find"
    return (
        f"⚠️ 未检测到 ripgrep(rg)：{what}已回退到 {fallback}。\n"
        f"   仍在**进程外**（内存隔离不变 · 安全性不降级），但 {fallback} 不读 .gitignore"
        "、正则/过滤能力也更弱。\n"
        f"   ripgrep (rg) not found — {what_en} fell back to the external ``{fallback}`` engine "
        "(still out-of-process; no .gitignore awareness, weaker filtering).\n"
        "   建议安装 · Install: sudo apt-get install -y ripgrep   "
        "(或 · or: cargo install ripgrep)"
    )


def _no_engine_message(kind: str) -> str:
    """rg 与 grep/find 都不存在 ⇒ **报错**（Hermes 同款行为，绝不静默）。"""
    if kind == "content":
        return (
            "❌ 内容搜索需要 ripgrep(rg) 或 grep —— 两者都不在 PATH 中，本次**未执行任何搜索**。\n"
            "   Content search requires ripgrep (rg) or grep; neither was found — "
            "nothing was searched.\n"
            "   本工具**没有**进程内回退引擎：agent 进程内逐文件读内容是 2026-09-16 全机 OOM 的根因，\n"
            "   该路径已删除且禁止恢复 · no in-process fallback exists, by design.\n"
            "   安装 · Install: sudo apt-get install -y ripgrep   "
            "(或 · or: cargo install ripgrep)"
        )
    return (
        "❌ 文件名查找需要 'rg'（ripgrep）或 'find' —— 两者都不在 PATH 中，本次**未执行任何搜索**。\n"
        "   File search requires 'rg' (ripgrep) or 'find'; neither was found — nothing was searched.\n"
        "   安装 · Install: sudo apt-get install -y ripgrep"
    )


# ── 子进程执行（内存有界 + 超时可观测）· bounded subprocess run ──


@dataclass
class _EngineRun:
    """一次子进程调用的结果 · Result of one external engine invocation."""

    argv: list[str]
    exit_code: int
    text: str
    timed_out: bool = False
    capture_truncated: bool = False
    spawn_failed: bool = False
    elapsed: float = 0.0


def _run_engine(argv: list[str], *, timeout_s: int) -> _EngineRun:
    """跑外部引擎：**回读有界 + 硬超时 + 精确退出码**。

    Run an external search engine with a bounded stdout read-back and a hard
    timeout. Peak memory in the agent process is capped at
    ``MAX_STDOUT_CAPTURE_BYTES`` no matter how much the engine emits; the child
    is killed as soon as the cap or the deadline is hit.

    stderr 与 stdout 合流（子进程不留独立 stderr）—— 诊断行在解析阶段按前缀剔除。
    """
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
    except (FileNotFoundError, PermissionError, OSError) as exc:
        logger.warning("search_files 无法启动引擎 · failed to spawn engine: %s (%s)", argv, exc)
        return _EngineRun(
            argv=argv, exit_code=127, text="", spawn_failed=True,
            elapsed=time.monotonic() - started,
        )

    chunks: list[bytes] = []
    total = 0
    timed_out = False
    truncated = False
    selector = selectors.DefaultSelector()
    try:
        stream: Any = proc.stdout      # BufferedReader（read1 = 单次底层读，不阻塞等满）
        assert stream is not None
        selector.register(stream, selectors.EVENT_READ)
        deadline = started + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            if not selector.select(remaining):
                timed_out = True
                break
            # 单次读量也要被上限约束 —— 否则最后一块会「超读」一格缓冲区
            # (bound the read itself: the final chunk may not overshoot the cap)
            chunk = stream.read1(
                min(_READ_CHUNK_BYTES, MAX_STDOUT_CAPTURE_BYTES - total)
            )
            if not chunk:                      # EOF · 引擎正常结束
                break
            chunks.append(chunk)
            total += len(chunk)
            if total >= MAX_STDOUT_CAPTURE_BYTES:
                truncated = True
                break
    finally:
        selector.close()
        if timed_out or truncated:
            proc.kill()
        try:
            proc.wait(timeout=_REAP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:      # 兜底 · last resort
            proc.kill()
            proc.wait(timeout=_REAP_TIMEOUT_SECONDS)

    text = b"".join(chunks).decode("utf-8", errors="replace")
    if truncated:
        # 最后一行可能被截断成半条（会误解析成匹配）⇒ 丢掉半行
        text = text.rsplit("\n", 1)[0]

    return _EngineRun(
        argv=argv,
        exit_code=proc.returncode if proc.returncode is not None else -1,
        text=text,
        timed_out=timed_out,
        capture_truncated=truncated,
        elapsed=time.monotonic() - started,
    )


# ── 引擎参数构造 · engine argv builders ──────────────────────


def _relaxed_filters(root: Path) -> tuple[bool, frozenset[str]]:
    """搜索根本身命中排除规则时的放开集合 · which excludes to relax for this root.

    「显式路径优先」：把 ``.hermes`` / ``node_modules`` 显式作为 search path 传入时，
    对应排除必须放开，否则工具会**修成搜不到**（这是设计里的核心取舍）。
    Returns ``(hidden_root, relaxed_dir_names)``.
    """
    parts = [p for p in root.parts if p not in ("/", ".", "..", "")]
    hidden_root = any(p.startswith(".") for p in parts)
    relaxed = frozenset(p for p in parts if p in EXCLUDED_DIRS)
    return hidden_root, relaxed


def _exclusion_note(engine: str, root: Path) -> str:
    """把「跳过了什么」讲清楚 · Report what was excluded.

    静默跳过 = 修成「搜不到」· silence here is a correctness bug, not a nicety.
    """
    hidden_root, relaxed = _relaxed_filters(root)
    parts = [f"已排除 {len(EXCLUDED_DIRS)} 类重目录[{', '.join(EXCLUDED_DIRS)}]"]
    if engine == "rg":
        parts.append("隐藏目录/二进制/.gitignore 由 rg 引擎自身处理")
        # ⚠️ 显式指定隐藏根 ⇒ **必须**与 grep 分支同语义：把「已放开」讲出来。
        # 旧实现只在 grep 分支收集 hidden_root，导致装了 rg 之后「显式隐藏根」
        # 仍能搜到、但**提示里不再说已放开** ⇒ 静默 = 正确性缺陷（本函数首条纪律）。
        opened = (["隐藏目录"] if hidden_root else []) + sorted(relaxed)
    else:
        parts.append("隐藏目录/二进制由引擎处理（--exclude-dir='.*' / -I / find -not -path '*/.*'）")
        opened = (["隐藏目录"] if hidden_root else []) + sorted(relaxed)
    if opened:
        parts.append(
            f"⚠️ 搜索根命中排除规则 ⇒ 已放开 {'、'.join(opened)}（显式路径优先）"
        )
    return "🛡️ 排除 · Excluded: " + "；".join(parts)


def _build_content_argv(
    engine: str,
    pattern: str,
    root: Path,
    file_glob: str | None,
    output_mode: str,
    *,
    sort: bool = True,
    ignore_case: bool = False,
    literal: bool = False,
    context: int = 0,
) -> list[str]:
    """构造内容搜索命令（argv 形式，不经 shell）· content-search argv.

    ``sort=True`` 时让 rg 按**路径**排序 —— 分页（``limit``+``offset``）必须跑在
    **稳定顺序**上：rg 默认**多线程**输出，同一目录两次调用顺序可能不同 ⇒ 分页会
    **重复/漏项**（实测：大批量用例同跑时 `test_offset_pagination`
    偶发 `isdisjoint` 失败）。旧版 rg（< 13）不认 ``--sort``，由调用方回退。

    三个可选开关（0.8.0 · #232 M3 · 设计 §4.2）——**默认全给 False / 0 时 argv 与改动前
    逐字节一致**（旗标只在为真时才追加，不改既有顺序）：
      ``ignore_case`` ⇒ rg ``--ignore-case`` / grep ``-i``
      ``literal``     ⇒ rg ``--fixed-strings`` / grep ``-F``（⚠️ grep ``-F`` 与 ``-E``
                        互斥：同时给会 ``grep: conflicting matchers specified`` ⇒
                        本函数**替换**匹配器旗标，而不是追加第二个）
      ``context``     ⇒ rg ``--context N`` / grep ``-C N``（N > 0 才追加）
    """
    hidden_root, relaxed = _relaxed_filters(root)

    if engine == "rg":
        argv = ["rg", "--line-number", "--no-heading", "--with-filename", "--color=never"]
        if sort:
            argv += ["--sort", "path"]
        if ignore_case:
            argv.append("--ignore-case")
        if literal:
            argv.append("--fixed-strings")
        if context:
            argv += ["--context", str(context)]
        if output_mode == "files_only":
            argv.append("--files-with-matches")
        elif output_mode == "count":
            argv.append("--count")
        if file_glob:
            argv += ["--glob", file_glob]
        for name in EXCLUDED_DIRS:            # 显式剪枝（rg 的隐藏/二进制排除是引擎自带）
            if name in relaxed:
                continue
            argv += ["--glob", f"!**/{name}/**"]
        argv += ["--", pattern, str(root)]
        return argv

    # grep 回退 —— 仍在进程外（安全性不降级）；-I 跳二进制，-E 用 ERE 贴近 rg 语义
    # （``literal=True`` ⇒ 换成 ``-F``：grep 的 -E 与 -F 互斥，不能同时出现）
    argv = [
        "grep", "-r", "-n", "-H", "-I",
        "-F" if literal else "-E",
        "--color=never",
    ]
    if ignore_case:
        argv.append("-i")
    if context:
        argv += ["-C", str(context)]
    if not hidden_root:
        argv.append("--exclude-dir=.*")
    for name in EXCLUDED_DIRS:
        if name in relaxed:
            continue
        argv.append(f"--exclude-dir={name}")
    if file_glob:
        argv.append(f"--include={file_glob}")
    if output_mode == "files_only":
        argv.append("-l")
    elif output_mode == "count":
        argv.append("-c")
    argv += ["--", pattern, str(root)]
    return argv


def _build_files_argv(
    engine: str,
    pattern: str,
    root: Path,
    *,
    sort_by_mtime: bool = True,
    head_n: int | None = None,
) -> list[str]:
    """构造文件名查找命令 · file-name lookup argv.

    ``pattern`` 含 ``/`` 时只取最后一段作名字 glob（``find -name`` 语义，与 Hermes 一致）。
    """
    hidden_root, relaxed = _relaxed_filters(root)
    name_glob = pattern.split("/")[-1] if "/" in pattern else pattern

    if engine == "rg":
        argv = ["rg", "--files", "--color=never"]
        if sort_by_mtime:
            argv.append("--sortr=modified")   # rg >= 13；老版本由调用方重试
        argv += ["-g", name_glob]
        for name in EXCLUDED_DIRS:
            if name in relaxed:
                continue
            argv += ["-g", f"!**/{name}/**"]
        argv.append(str(root))
        return argv

    # find 回退：用管道把「按 mtime 排序 + 截前 N 条」交给 coreutils，
    # 这样拿到的是**全局最新**的 N 条，而不是任意子集。
    # 动态参数一律 shlex.quote（不经 shell 展开用户输入）。
    find_args = ["find", shlex.quote(str(root)), "-type", "f"]
    if not hidden_root:
        find_args += ["-not", "-path", "'*/.*'"]
    for name in EXCLUDED_DIRS:
        if name in relaxed:
            continue
        find_args += ["-not", "-path", f"'*/{name}/*'"]
    find_args += ["-name", shlex.quote(name_glob)]
    if sort_by_mtime:
        find_args += ["-printf", "'%T@ %p\\n'"]
    pipeline = " ".join(find_args)
    if sort_by_mtime:
        pipeline += " | sort -rn"
    if head_n:
        pipeline += f" | head -n {int(head_n)}"
    return ["bash", "-c", pipeline]


# ── 解析（只解析**有界回读**的文本）· parsing the bounded capture ──


def _relativize(raw_path: str, root: Path) -> str:
    """把引擎返回的绝对路径转成相对搜索根的路径（保持旧输出形状）。"""
    if not raw_path:
        return ""
    try:
        return str(Path(raw_path).relative_to(root))
    except (ValueError, OSError):
        return raw_path


# ── 诊断分类 · exit-2 diagnostics ─────────────────────────────


def _is_access_error(line: str) -> bool:
    """这行诊断是「**这个路径**读不到」而不是「引擎整体失败」吗？

    Is this diagnostic a per-path access error (EACCES/EPERM/ENOENT) rather than a
    whole-engine failure? Only the latter makes ``exit 2`` a real error.
    """
    lowered = line.lower()
    return any(marker in lowered for marker in _ACCESS_ERROR_MARKERS)


def _split_diagnostics(diagnostics: list[str]) -> tuple[list[str], list[str]]:
    """→ (不可读路径诊断, 其余诊断) · (per-path access errors, everything else)."""
    access = [line for line in diagnostics if _is_access_error(line)]
    rest = [line for line in diagnostics if not _is_access_error(line)]
    return access, rest


def _skipped_note(access_errors: list[str]) -> str:
    """「跳过了 N 个不可读路径」—— 跳过必须**可见**（静默跳过 = 修成看不见）。

    Skipped paths are counted and spelled out; a silent skip is a correctness bug.
    """
    shown = "; ".join(access_errors[:3])
    if len(access_errors) > 3:
        shown += " …"
    return (
        f"⏭️ 跳过 {len(access_errors)} 个不可读路径 · skipped {len(access_errors)} "
        f"unreadable path(s): {shown}"
    )


def _skip_count_in(text: str) -> int:
    """从已渲染的小节里回读「跳过 N 个不可读」的 N（多路径合并用）。"""
    return sum(int(found.group(1)) for found in _SKIP_COUNT_RE.finditer(text))


def _parse_content_matches(
    text: str, root: Path, want: int
) -> tuple[list[str], list[str]]:
    """→ (``path:lineno:snippet`` 列表, 诊断行列表)。拿到 ``want`` 条即停（早退）。"""
    matches: list[str] = []
    diagnostics: list[str] = []
    for raw in io.StringIO(text):             # 惰性按行 —— 不再物化全部行
        line = raw.rstrip("\n")
        if not line.strip():
            continue
        matched = _LINE_NUMBER_RE.match(line)
        if matched:
            snippet = matched.group("content").rstrip()
            matches.append(
                f"{_relativize(matched.group('path'), root)}:{matched.group('line')}:{snippet}"
            )
            if len(matches) >= want:
                break
            continue
        if len(diagnostics) < _MAX_DIAGNOSTIC_LINES:
            # rg 的多行 regex parse error 块、grep/find 的报错都走这里
            diagnostics.append(line)
    return matches, diagnostics


# ── 上下文行（`context` > 0）· match context blocks ────────────────────
#
# 引擎（rg ``--context N`` / grep ``-C N``）把上下文行写成 ``path-lineno-text``
# （**分隔符是 `-`，不是 `:`**），匹配行仍是 ``path:lineno:text``，两组之间是 ``--``。
# 实测 rg 14.1.1 与 GNU grep 3.11 输出形状**完全一致**：
#
#   ./a.txt-1-l1              ← 上文（- 分隔）
#   ./a.txt:2:l2 cmatch here  ← 匹配行（: 分隔）
#   ./a.txt-3-l3              ← 下文（- 分隔）
#   --                        ← 组间分隔
#
# ⚠️ 旧的 ``_LINE_NUMBER_RE`` 只认 ``:`` ⇒ 上下文行会掉进「引擎诊断」，
#    所以 context > 0 走本节的块解析（context == 0 仍走 ``_parse_content_matches``，
#    输出**逐字节不变** —— 零回归的落点）。
# ⚠️ 路径本身含 ``-<数字>-`` 时与上下文行形状同构（和 ``:`` 出现在路径里同类的
#    固有歧义）—— 非贪婪取**第一个** ``-<数字>-`` 是既定取舍（与 ``:`` 同款）。
_CONTEXT_LINE_RE = re.compile(r"^(?P<path>.+?)-(?P<line>\d+)-(?P<content>.*)$")
_GROUP_SEPARATOR = "--"


@dataclass
class _ContextBlock:
    """一组上下文（引擎的一次「匹配 + 上下 N 行」输出）· one context group."""

    lines: list[str]   # 渲染后的行（匹配行 `p:l:c`，上下文行 `p-l-c`），保持引擎顺序
    matches: int       # 组内匹配行条数（`limit` / 「找到 N 个匹配」按它计）


def _parse_context_blocks(
    text: str, root: Path, want: int
) -> tuple[list[_ContextBlock], list[str]]:
    """→ (上下文块列表, 诊断行列表)。累计 ``want`` 条匹配后**在组边界**收尾（早退）。"""
    blocks: list[_ContextBlock] = []
    diagnostics: list[str] = []
    lines: list[str] = []
    group_matches = 0
    seen_matches = 0
    stopped = False

    def _flush() -> None:
        nonlocal lines, group_matches
        if lines:
            blocks.append(_ContextBlock(lines=lines, matches=group_matches))
        lines = []
        group_matches = 0

    for raw in io.StringIO(text):
        line = raw.rstrip("\n")
        if not line.strip():
            continue
        if line.strip() == _GROUP_SEPARATOR:
            _flush()
            if seen_matches >= want:          # 组边界 + 已够数 ⇒ 早退（不切半组）
                stopped = True
                break
            continue
        matched = _LINE_NUMBER_RE.match(line)
        if matched:
            lines.append(
                f"{_relativize(matched.group('path'), root)}"
                f":{matched.group('line')}:{matched.group('content').rstrip()}"
            )
            group_matches += 1
            seen_matches += 1
            continue
        contextual = _CONTEXT_LINE_RE.match(line)
        if contextual:
            lines.append(
                f"{_relativize(contextual.group('path'), root)}"
                f"-{contextual.group('line')}-{contextual.group('content').rstrip()}"
            )
            continue
        if len(diagnostics) < _MAX_DIAGNOSTIC_LINES:
            diagnostics.append(line)
    if not stopped:
        _flush()
    return blocks, diagnostics


def _parse_file_list(text: str, root: Path, want: int) -> tuple[list[str], list[str]]:
    """解析 ``-l`` / ``--files`` 的纯路径输出（去重、保序）。"""
    files: list[str] = []
    seen: set[str] = set()
    diagnostics: list[str] = []
    for raw in io.StringIO(text):
        line = raw.rstrip("\n")
        if not line.strip():
            continue
        if line.startswith(_TOOL_PREFIXES):
            if len(diagnostics) < _MAX_DIAGNOSTIC_LINES:
                diagnostics.append(line)
            continue
        rel = _relativize(line, root)
        if rel and rel not in seen:
            seen.add(rel)
            files.append(rel)
            if len(files) >= want:
                break
    return files, diagnostics


def _parse_counts(text: str) -> tuple[int, int, list[str]]:
    """解析 ``-c`` 输出 → (匹配总数, 文件数, 诊断行)。"""
    total = 0
    file_count = 0
    diagnostics: list[str] = []
    for raw in io.StringIO(text):
        line = raw.rstrip("\n")
        if not line.strip():
            continue
        path, sep, num = line.rpartition(":")
        if sep and num.strip().isdigit():
            total += int(num)
            file_count += 1
            continue
        if len(diagnostics) < _MAX_DIAGNOSTIC_LINES:
            diagnostics.append(line)
    return total, file_count, diagnostics


def _parse_file_entries(
    text: str, root: Path, engine: str, want: int
) -> tuple[list[str], list[str]]:
    """解析文件名查找输出 → (相对路径列表, 诊断行)。find 输出带 mtime 前缀。"""
    entries: list[tuple[float, str]] = []
    diagnostics: list[str] = []
    for raw in io.StringIO(text):
        line = raw.rstrip("\n")
        if not line.strip():
            continue
        if line.startswith(_TOOL_PREFIXES):
            if len(diagnostics) < _MAX_DIAGNOSTIC_LINES:
                diagnostics.append(line)
            continue
        mtime = 0.0
        path_str = line.strip()
        if engine == "find":
            stamp, sep, rest = path_str.partition(" ")
            if sep and stamp.replace(".", "", 1).isdigit():
                try:
                    mtime = float(stamp)
                except ValueError:
                    mtime = 0.0
                path_str = rest.strip()
        rel = _relativize(path_str, root)
        if not rel:
            continue
        entries.append((mtime, rel))
        if len(entries) >= want:
            break

    if engine == "find":
        entries.sort(key=lambda item: item[0], reverse=True)   # 最新在前
    return [rel for _, rel in entries], diagnostics


# ── 输出组装（总字节硬上界）· assemble output under a hard byte cap ──


def _render_report(header: list[str], body: list[str]) -> str:
    """组装最终输出：单行截断 + 总字节封顶，且**截断本身可见**。

    Assemble the final report with a hard ``MAX_OUTPUT_BYTES`` ceiling. Silent
    truncation would be indistinguishable from "no more results", so every
    truncation is spelled out in the output.
    """
    def _size(lines: list[str]) -> int:
        return sum(len(line.encode("utf-8")) + 1 for line in lines)

    budget = MAX_OUTPUT_BYTES - _size(header) - _NOTE_RESERVE_BYTES
    kept: list[str] = []
    used = 0
    truncated_lines = 0
    dropped = 0
    for index, line in enumerate(body):
        if len(line) > MAX_LINE_LENGTH:
            line = line[:MAX_LINE_LENGTH] + " …[截断 · truncated]"
            truncated_lines += 1
        cost = len(line.encode("utf-8")) + 1
        if used + cost > budget:
            dropped = len(body) - index
            break
        kept.append(line)
        used += cost

    tail: list[str] = []
    if truncated_lines:
        tail.append(
            f"✂️ {truncated_lines} 条结果行超长已截断（> {MAX_LINE_LENGTH} 字符）"
            f" · {truncated_lines} over-long line(s) truncated"
        )
    if dropped:
        tail.append(
            f"✂️ 已达输出上限 {MAX_OUTPUT_BYTES:,} 字节，丢弃后 {dropped} 条"
            f" · dropped {dropped} trailing line(s) at max_bytes"
        )

    out = "\n".join([*header, *kept, *tail])
    # 兜底 · final guard：header 异常长时仍严格 ≤ 上限
    while len(out.encode("utf-8")) > MAX_OUTPUT_BYTES and kept:
        kept.pop()
        dropped += 1
        out = "\n".join(
            [
                *header,
                *kept,
                f"✂️ 已达输出上限 {MAX_OUTPUT_BYTES:,} 字节 · truncated at max_bytes",
            ]
        )
    return out


def _coerce_int(value: Any, default: int) -> int:
    """把 LLM 传来的任何东西收敛成 int（字符串数字也认）· defensive int coercion."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _pagination(limit: Any, offset: Any) -> tuple[int, int, int]:
    """→ (limit, offset, want)。``want`` 多要一条，用于判断「是否还有更多」。"""
    norm_limit = max(1, _coerce_int(limit, DEFAULT_LIMIT))
    norm_offset = max(0, _coerce_int(offset, 0))
    want = min(norm_offset + norm_limit, MAX_RESULTS_TO_FETCH) + 1
    return norm_limit, norm_offset, want


# ── 三个可选开关的归一化 / 校验（0.8.0 · #232 M3 · 设计 §4.2）───────────
#
# 纪律：**非法组合明确拒绝（执行前）** —— 一条说明文案，**不静默忽略**
# （静默忽略 = 模型以为参数生效了，实际没有；与「静默跳过 = 正确性缺陷」同源）。
# 拒绝文案以 ``Error:`` 开头 ⇒ ``registry.detect_failure_text`` 记失败（可观测）。


def _as_int(value: Any) -> int | None:
    """严格整数（bool 不算；数字字符串也认）· strict int, no bool."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in "+-" and text[1:].isdigit():
            return int(text)
        if text.isdigit():
            return int(text)
    return None


def _as_bool(value: Any) -> bool | None:
    """宽松取布尔（True/False 或 'true'/'false'/'1'/'0'）· lenient bool coercion."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    return None


def _normalise_switches(
    target: str,
    output_mode: str,
    ignore_case: Any,
    literal: Any,
    context: Any,
) -> tuple[bool, bool, int] | str:
    """归一化并校验三开关 ⇒ 合法返回 ``(ignore_case, literal, context)``，非法返回 ``Error: …`` 文案.

    非法组合（设计 §4.2）：
      - ``context`` 非 0–``SEARCH_CONTEXT_MAX`` 的整数 ⇒ 拒绝（超上限**明确拒绝**，不静默截断）
      - ``context > 0`` 而 ``target='files'`` 或 ``output_mode != 'content'`` ⇒ 拒绝
        （上下文只对「内容搜索 + 全文输出」有意义；别的组合里给了就是**没用上**）
      - ``ignore_case`` / ``literal`` 而 ``target='files'`` ⇒ 拒绝（文件名查找是 glob，
        没有正则匹配 —— 静默忽略会让模型以为过滤生效了）
    """
    norm_ignore_case = False if ignore_case is None else _as_bool(ignore_case)
    if norm_ignore_case is None:
        return (
            f"Error: invalid 'ignore_case': {ignore_case!r} — allowed true | false。"
            "**本条未执行** · nothing was searched."
        )
    norm_literal = False if literal is None else _as_bool(literal)
    if norm_literal is None:
        return (
            f"Error: invalid 'literal': {literal!r} — allowed true | false。"
            "**本条未执行** · nothing was searched."
        )

    norm_context = 0 if context is None else _as_int(context)
    if norm_context is None or norm_context < 0 or norm_context > MAX_CONTEXT_LINES:
        return (
            f"Error: invalid 'context': {context!r} — allowed 0..{MAX_CONTEXT_LINES}"
            f"（匹配行前后各 N 行；0 = 关闭）。"
            f"**本条未执行** · nothing was searched — pass an integer in 0..{MAX_CONTEXT_LINES}."
        )

    if target == "files" and (norm_ignore_case or norm_literal):
        return (
            "Error: 'ignore_case' / 'literal' only apply to target='content' "
            "（target='files' 是按文件名 glob 查找，没有正则匹配）。"
            "**本条未执行** · nothing was searched — drop them, or use target='content'."
        )
    if norm_context and (target == "files" or output_mode != "content"):
        return (
            f"Error: 'context={norm_context}' requires target='content' and "
            f"output_mode='content' （当前 target={target!r}, output_mode={output_mode!r}）"
            "—— 上下文行只随「全文 + 行号」输出返回。"
            "**本条未执行** · nothing was searched — drop `context`, or set "
            "target='content' + output_mode='content'."
        )
    return norm_ignore_case, norm_literal, norm_context


# ── 文件名查找 · file-name search ────────────────────────────


def _search_names(
    pattern: str,
    search_path: Path,
    raw_path: str,
    limit: int,
    offset: int,
    timeout_s: int,
    output_mode: str,
    *,
    rel_root: Path | None = None,
    path_note: str = "",
    path_label: str = "目录 · Directory",
) -> str:
    """按文件名查找 · Find files by name.

    ``search_path`` 可以是目录，**也可以是单个文件**（#308）：引擎（rg --files / find）
    都接受文件路径 ⇒ 只在该文件上匹配。``rel_root`` 是输出相对化用的根（单文件时 = 其父目录，
    否则输出会退化成 ``.``）。``path_note`` / ``path_label`` 让「这次搜的是文件」在结果里
    一目了然（语义清晰，不靠调用方猜）。
    """
    engine = "rg" if _has_command("rg") else ("find" if _has_command("find") else None)
    if engine is None:
        return _no_engine_message("files")
    parse_root = rel_root or search_path

    fallback_notes: list[str] = []
    if engine == "find":
        fallback_notes.append(_rg_fallback_note("files"))
        logger.warning(
            "search_files 文件名查找回退 find（未检测到 ripgrep）"
            " · file-name search fell back to find (rg unavailable): pattern=%r path=%s",
            pattern, search_path,
        )

    run = _run_engine(
        _build_files_argv(engine, pattern, search_path, sort_by_mtime=True,
                          head_n=min(offset + limit, MAX_RESULTS_TO_FETCH) + 1),
        timeout_s=timeout_s,
    )
    want = min(offset + limit, MAX_RESULTS_TO_FETCH) + 1
    entries, diagnostics = _parse_file_entries(run.text, parse_root, engine, want)

    if engine == "rg" and not entries and run.exit_code not in (0, 1) and not run.timed_out:
        # rg --sortr 需要 rg >= 13 —— 老版本退回无序输出（Hermes 同款重试）
        run = _run_engine(
            _build_files_argv(engine, pattern, search_path, sort_by_mtime=False,
                              head_n=min(offset + limit, MAX_RESULTS_TO_FETCH) + 1),
            timeout_s=timeout_s,
        )
        entries, diagnostics = _parse_file_entries(run.text, parse_root, engine, want)

    if rel_root is not None:
        # 单文件根：rg 对**显式文件参数**不过 -g 过滤（实测 rg --files -g '*.zzz' a.py 仍列出 a.py）
        # ⇒ 按文件名 glob 再筛一次（fnmatch 只看文件名，不读内容 —— S1 铁律不破）。
        name_glob = pattern.split("/")[-1] if "/" in pattern else pattern
        entries = [e for e in entries if fnmatch.fnmatchcase(Path(e).name, name_glob)]

    page = entries[offset:offset + limit]
    truncated = len(entries) > offset + limit

    # 口径同内容搜索：逐路径不可读 ⇒ 记「跳过」，不当成搜索失败
    # （``find`` 遇不可读路径以 exit 1 收尾；``rg`` 的 exit 2 = 真错误，语义不动）
    access_errors, other_diagnostics = _split_diagnostics(diagnostics)

    if not page:
        header = [*fallback_notes]
        if run.spawn_failed:
            head_line = f"❌ 无法启动查找引擎 · failed to spawn engine: {engine}"
        elif run.timed_out:
            head_line = (
                f"⏱️ 查找超时 · Search timed out after {timeout_s}s"
                " —— **超时 ≠ 无匹配**（timed out is NOT 'no matches'）"
            )
        elif run.exit_code not in (0, 1) and diagnostics:
            head_line = f"❌ 查找失败 · Search failed: {'; '.join(diagnostics)}"
        else:
            head_line = "❌ 未找到匹配 · No matches found"
        header.append(f"{head_line}  (引擎 · Engine: {engine})")
        if access_errors and not run.spawn_failed and not run.timed_out \
                and run.exit_code in (0, 1):
            header.append(f"   {_skipped_note(access_errors)}")
        header += [
            f"   模式 · Pattern: {pattern}",
            f"   {path_label}: {raw_path}",
        ]
        if path_note:
            header.append(f"   {path_note}")
        header.append(f"⏱️ 耗时 · elapsed: {run.elapsed:.2f}s")
        return _render_report(header, [])

    head = (
        f"🔍 找到 {len(page)}{'+' if truncated else ''} 个文件"
        f" · Found {len(page)}{'+' if truncated else ''} files  (引擎 · Engine: {engine})"
    )
    note_prefix = [path_note] if path_note else []
    if output_mode == "count":
        return _render_report(
            [head, *fallback_notes, *note_prefix, _exclusion_note(engine, search_path),
             f"⏱️ 耗时 · elapsed: {run.elapsed:.2f}s"], []
        )

    notes = [*fallback_notes, *note_prefix, _exclusion_note(engine, search_path),
             f"⏱️ 耗时 · elapsed: {run.elapsed:.2f}s"]
    if offset:
        notes.append(f"📄 分页 · offset={offset}, limit={limit}")
    if truncated:
        notes.append("⚠️ 已达条数上限，可能还有更多 · result count capped; more may exist")
    if run.capture_truncated:
        notes.append("⚠️ 引擎输出超过回读上限(1 MB) ⇒ 结果不完整 · capture truncated")
    if access_errors:
        notes.append(_skipped_note(access_errors))
    if other_diagnostics:
        notes.append(f"⚠️ 引擎诊断 · engine diagnostics: {'; '.join(other_diagnostics)}")
    return _render_report([head, *notes], [f"   {name}" for name in page])


# ── 内容搜索 · content search ────────────────────────────────


def _search_contents(
    pattern: str,
    search_path: Path,
    raw_path: str,
    file_glob: str | None,
    output_mode: str,
    limit: int,
    offset: int,
    timeout_s: int,
    *,
    rel_root: Path | None = None,
    path_note: str = "",
    path_label: str = "目录 · Directory",
    ignore_case: bool = False,
    literal: bool = False,
    context: int = 0,
) -> str:
    """按内容搜索 · Search file contents.

    ``search_path`` 可以是目录，**也可以是单个文件**（#308）：rg / grep 都接受文件路径
    ⇒ 只在该文件里匹配。``rel_root`` 只用于输出相对化（单文件时 = 其父目录，
    否则匹配行会变成 ``.:3:…``）；``path_note`` / ``path_label`` 把「这次搜的是文件」
    写进结果（语义清晰）。
    """
    engine = _content_engine()
    if engine is None:
        # S1：rg 与 grep 都没有 ⇒ **报错**，绝不退回进程内
        return _no_engine_message("content")
    parse_root = rel_root or search_path

    limit, offset, want = _pagination(limit, offset)

    fallback_notes: list[str] = []
    if engine == "grep":
        fallback_notes.append(_rg_fallback_note("content"))
        logger.warning(
            "search_files 内容搜索回退 grep（未检测到 ripgrep）"
            " · content search fell back to grep (rg unavailable): pattern=%r path=%s",
            pattern, search_path,
        )

    run = _run_engine(
        _build_content_argv(
            engine, pattern, search_path, file_glob, output_mode,
            ignore_case=ignore_case, literal=literal, context=context,
        ),
        timeout_s=timeout_s,
    )

    if (
        engine == "rg"
        and not run.text.strip()
        and run.exit_code not in (0, 1)
        and not run.spawn_failed
        and not run.timed_out
    ):
        # rg < 13 不认 ``--sort`` —— 退回无序输出（与文件名查找的 ``--sortr``
        # 同一处理：**顺序稳定是增强，不是前提**，不能因此让搜索整体失败）。
        run = _run_engine(
            _build_content_argv(
                engine, pattern, search_path, file_glob, output_mode, sort=False,
                ignore_case=ignore_case, literal=literal, context=context,
            ),
            timeout_s=timeout_s,
        )

    hard_error = ""
    body: list[str] = []
    diagnostics: list[str] = []
    head = ""
    truncated = False
    if output_mode == "count":
        total, file_count, diagnostics = _parse_counts(run.text)
        head = (
            f"🔍 找到 {total} 个匹配（分布于 {file_count} 个文件）"
            f" · Found {total} matches in {file_count} files  (引擎 · Engine: {engine})"
        )
        has_results = total > 0
    elif output_mode == "files_only":
        files, diagnostics = _parse_file_list(run.text, parse_root, want)
        page = files[offset:offset + limit]
        truncated = len(files) > offset + limit
        head = (
            f"🔍 涉及 {len(page)} 个文件 · {len(page)} files matched"
            f"  (引擎 · Engine: {engine})"
        )
        body = [f"   {name}" for name in page]
        has_results = bool(page)
    else:
        if context:
            # `context > 0` ⇒ 引擎输出带 ``p-l-c`` 上下文行与 ``--`` 组分隔
            # （见 :func:`_parse_context_blocks`）；`limit` / `offset` 在
            # 上下文模式下按「块」计（一块 = 一次匹配 + 它的上下 N 行）。
            blocks, diagnostics = _parse_context_blocks(run.text, parse_root, want)
            page_blocks = blocks[offset:offset + limit]
            truncated = len(blocks) > offset + limit
            found = sum(block.matches for block in page_blocks)
            head = (
                f"🔍 找到 {found} 个匹配 · Found {found} matches"
                f"  (引擎 · Engine: {engine})"
            )
            body = []
            for index, block in enumerate(page_blocks):
                if index:
                    body.append(f"   {_GROUP_SEPARATOR}")
                body.extend(f"   {line}" for line in block.lines)
            has_results = bool(page_blocks)
        else:
            matches, diagnostics = _parse_content_matches(run.text, parse_root, want)
            page = matches[offset:offset + limit]
            truncated = len(matches) > offset + limit
            head = (
                f"🔍 找到 {len(page)} 个匹配 · Found {len(page)} matches"
                f"  (引擎 · Engine: {engine})"
            )
            body = [f"   {match}" for match in page]
            has_results = bool(page)

    # 引擎退出码语义 · exit-code semantics
    #
    # 只有「正常收尾 + 未截断」时退出码才有诊断意义。此后的 ``exit 2`` 分**两种**：
    #   · 诊断**只有**逐路径不可读（grep）⇒ 语义 = 「无匹配（部分路径没读到）」，非失败
    #   · 否则 ⇒ 真失败（非法正则 / 参数错 / 引擎整体报错）—— **不要一起吞掉**
    # Only a normal, non-truncated exit tells us anything; and grep's exit 2 has two
    # meanings. Reclassify ONLY when every diagnostic is a per-path access error.
    access_errors, other_diagnostics = _split_diagnostics(diagnostics)
    partial_only = (
        engine == "grep"                 # ⚠️ rg 的 exit 2 只有「真错误」一种含义 · don't touch rg
        and run.exit_code == 2
        and bool(access_errors)
        and not other_diagnostics
    )
    hard_error = ""
    if (
        not run.timed_out
        and not run.capture_truncated
        and run.exit_code not in (0, 1)
        and not partial_only
    ):
        hard_error = "; ".join(other_diagnostics or access_errors) or f"exit code {run.exit_code}"

    if not has_results:
        header = [*fallback_notes]
        if run.spawn_failed:
            head_line = f"❌ 无法启动搜索引擎 · failed to spawn engine: {engine}"
        elif run.timed_out:
            head_line = (
                f"⏱️ 搜索超时 · Search timed out after {timeout_s}s"
                " —— **超时 ≠ 无匹配**（timed out is NOT 'no matches'）"
            )
        elif hard_error:
            head_line = f"❌ 搜索失败 · Search failed: {hard_error}"
        else:
            head_line = "❌ 未找到匹配 · No matches found"
        header.append(f"{head_line}  (引擎 · Engine: {engine})")
        if access_errors and not hard_error:
            # 「无匹配 + 有不可读」⇒ 必须讲清是**没找到**，不是**搜坏了**
            header.append(f"   {_skipped_note(access_errors)}")
        header += [
            f"   模式 · Pattern: {pattern}",
            f"   {path_label}: {raw_path}",
        ]
        if path_note:
            header.append(f"   {path_note}")
        header.append(f"⏱️ 耗时 · elapsed: {run.elapsed:.2f}s")
        return _render_report(header, [])

    note_prefix = [path_note] if path_note else []
    notes = [*fallback_notes, *note_prefix, _exclusion_note(engine, search_path),
             f"⏱️ 耗时 · elapsed: {run.elapsed:.2f}s"]
    if offset:
        notes.append(f"📄 分页 · offset={offset}, limit={limit}")
    if context:
        notes.append(
            f"🧭 上下文 · context: ±{context} 行"
            "（匹配行 ``path:line:…``；上下文行 ``path-line-…`` · "
            "match lines use ':', context lines use '-'）"
        )
    if truncated:
        notes.append("⚠️ 已达条数上限，可能还有更多 · result count capped; more may exist")
    if run.timed_out:
        notes.append(
            f"⏱️ 搜索超时 · timed out after {timeout_s}s ⇒ 结果**不完整** · partial results"
        )
    if run.capture_truncated:
        notes.append("⚠️ 引擎输出超过回读上限(1 MB) ⇒ 结果不完整 · capture truncated")
    if access_errors:
        notes.append(_skipped_note(access_errors))
    if partial_only:
        notes.append(
            f"⚠️ 引擎退出码 {run.exit_code} = **仅逐路径不可读**，不是搜索失败（结果完整）"
            f" · exit code {run.exit_code} means per-path unreadable only — not a failure"
        )
    if hard_error:
        notes.append(f"⚠️ 引擎报错（部分结果仍返回）· engine error: {hard_error}")
    if other_diagnostics and not hard_error:
        notes.append(f"⚠️ 引擎诊断 · engine diagnostics: {'; '.join(other_diagnostics)}")
    return _render_report([head, *notes], body)


# ── 多路径合并 · Multi-root merge (P-Tools · 设计 §十 第 1 条) ────────


def _cut_to_bytes(text: str, budget: int) -> str:
    """按**字节**截断且不切坏多字节字符 · Byte-budget cut, never splits a char."""
    encoded = text.encode("utf-8")
    if len(encoded) <= budget:
        return text
    return encoded[:budget].decode("utf-8", "ignore")


def _search_multi_roots(
    pattern: str,
    roots: list,
    target: str,
    file_glob: str | None,
    output_mode: str,
    limit: int,
    offset: int,
    timeout_s: int,
    *,
    ignore_case: bool = False,
    literal: bool = False,
    context: int = 0,
) -> str:
    """默认搜**全部项目路径** —— 多路径 = **多次子进程 + 合并**（§十）.

    每个 root 各跑一次既有单路径搜索（引擎选择 / 默认排除 / 输出封顶 / 超时**全部沿用**），
    合并层再加一道**总字节上限**与**跳过可见**：
      - 不是目录的 root ⇒ 记「跳过」，不静默消失
      - 合并总输出将超 ``MAX_OUTPUT_BYTES`` ⇒ 后续 root 记「跳过（已达上限）」
    这是「直接消灭『全盘（含用户主目录）搜索』这个行为模式」的落点：范围由 Project 定，
    搜索侧只在项目路径内聚合，**不会**因为省略 path 就退化成 cwd / 全盘。
    """
    if target == "files":
        engine = "rg" if _has_command("rg") else ("find" if _has_command("find") else None)
    else:
        engine = _content_engine()

    started = time.time()
    sections: list[tuple] = []
    used = 0
    skipped: list[str] = []
    unreadable_total = 0
    for root in roots:
        root_path = Path(root)
        if not root_path.is_dir():
            skipped.append(f"{root}（不是目录 · not a directory）")
            continue
        if target == "files":
            section = _search_names(
                pattern, root_path, root, limit, offset, timeout_s, output_mode
            )
        else:
            section = _search_contents(
                pattern, root_path, root, file_glob, output_mode, limit, offset, timeout_s,
                ignore_case=ignore_case, literal=literal, context=context,
            )
        cost = len(section.encode("utf-8"))
        if sections and used + cost > MAX_OUTPUT_BYTES:
            skipped.append(f"{root}（合并输出已达上限 · merge output cap reached）")
            continue
        sections.append((root, section))
        used += cost
        # 「不可读」也计入跳过 —— 合并层必须给出**合计**（可观测）
        unreadable_total += _skip_count_in(section)

    header = [
        f"🔍 多路径搜索 · Multi-root search：{len(sections)}/{len(roots)} 个项目路径"
        f" · {len(sections)}/{len(roots)} project paths  (引擎 · Engine: {engine})",
        f"   模式 · Pattern: {pattern}",
        f"   路径 · Roots: {', '.join(r for r, _ in sections) or '（无 · none）'}",
    ]
    if skipped:
        header.append(f"   ⏭️ 跳过 · skipped: {'; '.join(skipped)}")
    if unreadable_total:
        header.append(
            f"   ⏭️ 合计跳过 · total skipped: {unreadable_total} 个不可读路径"
            f"（明细见各 root 小节）· {unreadable_total} unreadable path(s), see per-root sections"
        )
    header.append(f"⏱️ 合计耗时 · combined elapsed: {time.time() - started:.2f}s")

    text = "\n".join(header)
    for root, section in sections:
        text += f"\n\n── 路径 · root: {root} ──\n{section}"

    encoded = text.encode("utf-8")
    if len(encoded) > MAX_OUTPUT_BYTES:
        text = _cut_to_bytes(text, MAX_OUTPUT_BYTES - 200) + (
            "\n⚠️ 合并输出超过上限，已截断 · merged output truncated at the cap"
        )
    return text


# ── P-Story · 未绑定 + 大范围搜索 ⇒ 温和提示（设计 §4.2 P3）──────────────
#
# 「0 个（无 Project）⇒ 未知范围：退化到通用行为 + **温和提示**」（§P0）的落点：
#   - **未绑定** Story ⇒ 搜到**大范围** root（距 ``/`` 深度 ≤ ``BROAD_ROOT_MAX_DEPTH``）时，
#     结果尾部加一条提示：「要不要把这个范围固化成一个 Project？」+ **怎么建**（一行）
#   - 🔴 **不阻断执行** —— 搜索照常跑完、结果照常返回；提示只是尾注，**不是**拦截
#   - **已绑定 / 小范围 ⇒ 一个字都不加**（提示必须有边界，否则等于噪音）
#   - 「**首次**大范围搜索」（§P3）⇒ 同一个 root 一个进程只提示一次
BROAD_ROOT_MAX_DEPTH = 2

#: 已在**本进程**提示过的 root（「首次」语义；见 :func:`reset_unbound_scope_hints`）
_hinted_broad_roots: set = set()
#: 提示记录的上界（长驻进程防无界增长；到顶即清空，最多再提示一轮）
_HINTED_ROOTS_CAP = 64


def _is_broad_root(target: str) -> bool:
    """是否「大范围」root —— 距 ``/`` 深度 ≤ ``BROAD_ROOT_MAX_DEPTH``（**纯词法**）.

    ``/`` ⇒ 0、``/home`` ⇒ 1、``/home/<user>`` / ``/tmp/<dir>`` ⇒ 2（大范围）；
    ``/home/<user>/proj`` ⇒ 3（项目级，不算）。深度是「离根多近」的代理指标，
    与「全盘搜索」这一行为模式对应（§P2 要消灭的正是它）。
    """
    path = Path(target)
    if not path.is_absolute():
        return False
    return len(path.parts) - 1 <= BROAD_ROOT_MAX_DEPTH


def reset_unbound_scope_hints() -> None:
    """清空「已提示」记录（测试与长驻进程自省用）· Clear the hinted-roots memo."""
    _hinted_broad_roots.clear()


def unbound_scope_hint(res) -> str:
    """未绑定 + 大范围 ⇒ 尾注提示；**无话可说 ⇒ 空串**（调用方结果逐字不变）.

    空串的三种情况 · Empty when：已绑定 Project / 目标都不是大范围 / 这些 root 已提示过。
    只有**大范围**才提示 —— 提示太密等于没有提示（§P2「引导优于拒绝，但引导也要有边界」）。
    """
    if res.context is not None:
        return ""
    fresh = [
        t for t in res.targets
        if _is_broad_root(t) and t not in _hinted_broad_roots
    ]
    if not fresh:
        return ""
    if len(_hinted_broad_roots) > _HINTED_ROOTS_CAP:
        _hinted_broad_roots.clear()
    _hinted_broad_roots.update(fresh)

    root = fresh[0]
    return (
        "💡 范围提示 · Scope hint：当前 Story **未绑定项目** ⇒ 本次搜索范围**未限定**"
        f"（大范围 · broad root: {'、'.join(fresh)}）\n"
        "   要不要把这个范围固化成一个 Project？· Want to freeze this scope into a Project?\n"
        "   建法 · How（一行 · one-liner）：\n"
        "     python -c \"from shepherd.flow import projects as p; p.create_project('proj', project_key='PRJ');"
        f" p.add_path('proj', '{root}')\"\n"
        "   建好后 · then：``story(action='create', ..., project='proj')`` 创建时即绑定 · bound at creation\n"
        "   （仅提示，不阻断执行 · advisory only — the search above already ran）"
    )


def _finalize(text: str, res) -> str:
    """**统一出口** · The single exit point：先补未绑定提示，再补越界/别名标注.

    顺序无所谓（两者互斥：提示要求 ``context is None``，标注要求有 context），
    但都只做**追加** —— 无话可说时结果**逐字符不变**（零回归的落点）。
    """
    hint = unbound_scope_hint(res)
    if hint:
        text = f"{text}\n\n{hint}"
    return project_context.annotate(text, res)


# ── main handler ─────────────────────────────────────────────


def _search_files_sync(
    pattern: str,
    path: str | None = None,
    target: str = "content",
    file_glob: str | None = None,
    output_mode: str = "content",
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    ignore_case: Any = None,
    literal: Any = None,
    context: Any = None,
) -> str:
    """``search_files`` 的同步主体（在 ``asyncio.to_thread`` 里跑）。

    本工具声明了 ``is_concurrency_safe`` ⇒ 并行组里必须真的重叠；子进程
    ``subprocess.Popen`` 与产物解析都是阻塞调用，留在事件循环上会「假并发」
    （docs/design/tool-call-scheduling.md）。

    三个可选开关（``ignore_case`` / ``literal`` / ``context``）**在执行前**归一化 + 校验：
    非法取值 / 非法组合 ⇒ 直接返回 ``Error: …``（**本条未执行**，一条说明文案）。
    """
    switches = _normalise_switches(target, output_mode, ignore_case, literal, context)
    if isinstance(switches, str):
        return switches                      # 参数非法 / 非法组合 ⇒ 执行前拒绝（本条未执行）
    norm_ignore_case, norm_literal, norm_context = switches

    # ── 唯一入口：项目上下文解析（省略 ⇒ 全部项目路径）· The single resolution entry ──
    res = project_context.resolve_paths(path, tool="search_files", multiple=True)
    display = path or "."
    norm_limit, norm_offset, _ = _pagination(limit, offset)
    timeout_s = max(1, min(_coerce_int(timeout, DEFAULT_TIMEOUT_SECONDS), MAX_TIMEOUT_SECONDS))

    if len(res.targets) > 1:
        return _finalize(
            _search_multi_roots(
                pattern, res.targets, target, file_glob, output_mode,
                norm_limit, norm_offset, timeout_s,
                ignore_case=norm_ignore_case, literal=norm_literal, context=norm_context,
            ),
            res,
        )

    search_path = Path(res.target)

    if not search_path.exists():
        return _finalize(
            f"❌ 目录不存在 · Directory not found: {display}\n"
            "   💡 检查路径拼写：搜索请传一个目录（或用 path=\"<目录>\" + file_glob 过滤）；"
            "读单个文件用 read_file(path=\"<文件>\") · check the path: pass a directory to "
            "search_files (or path=\"<dir>\" + file_glob), and read_file(path=\"<file>\") "
            "for a single file",
            res,
        )

    if search_path.is_file():
        # #308：path 是**存在的文件** ⇒ 直接搜该文件（旧版报「路径不是目录」⇒ 模型原地重试）
        # rg / grep / find 都接受文件路径作为搜索根；输出相对化到其父目录（否则是 "."）。
        parent = search_path.parent
        file_note = (
            f"📄 文件 · File: {display} —— 路径是文件 ⇒ 仅搜索该文件 · "
            "path is a file — searched only this file"
        )
        if target == "files":
            return _finalize(
                _search_names(
                    pattern, search_path, display, norm_limit, norm_offset, timeout_s,
                    output_mode, rel_root=parent, path_note=file_note,
                    path_label="文件 · File",
                ),
                res,
            )
        return _finalize(
            _search_contents(
                pattern, search_path, display, file_glob, output_mode,
                norm_limit, norm_offset, timeout_s, rel_root=parent,
                path_note=file_note, path_label="文件 · File",
                ignore_case=norm_ignore_case, literal=norm_literal, context=norm_context,
            ),
            res,
        )

    if not search_path.is_dir():
        return _finalize(
            f"❌ 不是普通文件或目录 · Not a regular file or directory: {display}\n"
            "   💡 这是设备 / FIFO / 套接字等特殊路径；单个普通文件用 read_file(path=\"<文件>\") · "
            "special path (device/FIFO/socket) — use read_file(path=\"<file>\") for a regular file",
            res,
        )

    if target == "files":
        return _finalize(
            _search_names(
                pattern, search_path, display, norm_limit, norm_offset, timeout_s, output_mode
            ),
            res,
        )

    return _finalize(
        _search_contents(
            pattern, search_path, display, file_glob, output_mode,
            norm_limit, norm_offset, timeout_s,
            ignore_case=norm_ignore_case, literal=norm_literal, context=norm_context,
        ),
        res,
    )


async def search_files(
    pattern: str,
    path: str | None = None,
    target: str = "content",
    file_glob: str | None = None,
    output_mode: str = "content",
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    ignore_case: Any = None,
    literal: Any = None,
    context: Any = None,
) -> str:
    """搜索文件内容或文件名 · Search file contents or filenames.

    执行位置 · Where it runs：**进程外**（rg / grep / find 子进程）。agent 进程
    永不读取被搜索文件的内容 —— 见模块 docstring 的架构铁律。
    阻塞主体经 ``asyncio.to_thread`` 执行（并发安全声明 ⇒ 不能阻塞事件循环）。

    P-Tools · 路径解析**统一走** ``project_context.resolve_paths``（唯一入口）：
    当前 Story 绑定了 Project ⇒ ``path`` 省略时**搜全部项目路径**（多次子进程 + 合并），
    ``@别名`` 可用，越界路径照常搜 + 结果标注 + 审计；未绑定 ⇒ 行为与改动前逐字一致。

    Args:
        pattern: 搜索模式（内容搜索用正则，文件搜索用 glob）
                 Search pattern (regex for content, glob for files).
        path: 搜索目录或单个文件 · Search directory (or a single file).
              省略 ⇒ 项目全部路径（无 Project ⇒ 进程 cwd）;
              给文件 ⇒ 直接搜索该**文件**（仅该文件，结果里注明）.
        target: 'content'（搜索文件内容）| 'files'（搜索文件名）.
        file_glob: 内容搜索时的文件名过滤 · Filter by filename glob.
        output_mode: 'content'（全文+行号）| 'files_only'（仅路径）| 'count'（计数）.
        limit: 最大结果数 · Max results (default: 50).
        offset: 分页偏移 · Pagination offset (default: 0).
        timeout: 子进程超时（秒）· Subprocess timeout in seconds (default: 30).
        ignore_case: 忽略大小写（grep -i）· Case-insensitive match (default: false).
        literal: 字面量匹配（grep -F，不按正则解析）· Literal string, not regex.
        context: 匹配行前后各 N 行（0–5，仅 target='content' + output_mode='content'）.

    Returns:
        Bilingual search results，末尾附「实际引擎 / 跳过了什么 / 是否超时截断」。
        未绑定 + 大范围（距 ``/`` 深度 ≤ 2）⇒ 末尾再附一条**提示**（不阻断 · advisory）。
    """
    return await asyncio.to_thread(
        _search_files_sync,
        pattern,
        path,
        target,
        file_glob,
        output_mode,
        limit,
        offset,
        timeout,
        ignore_case,
        literal,
        context,
    )


# ── tool definition ──────────────────────────────────────────

search_files_tool: dict[str, Any] = {
    "name": "search_files",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 搜文件：只读、汇总回合可用。
    "policy": declare(
        tool="search_files",
        sole={"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
    ),
    "description": (
        "Use this instead of grep/rg/find in terminal. "
        "Use this instead of grep / grep -rn / grep -i / grep -F / grep -C in terminal. "
        "搜索文件内容或文件名 · Search file contents or find files by name. "
        "`path` may be a directory OR a single file: passing a file searches that file "
        "only (the result says so); a missing path returns an actionable hint "
        "(use read_file for a single file). "
        "Runs OUT-OF-PROCESS: content search uses ripgrep (rg), falling back to grep; "
        "file-name search uses rg --files, falling back to find. "
        "Heavy dirs (.git/node_modules/venv/site-packages/caches …) are pruned and "
        "hidden dirs/binaries are skipped by default — pass the hidden dir as `path` "
        "to search inside it explicitly. "
        "Output is hard-capped (2000 chars/line, 50000 bytes total) and reports the "
        "engine used, what was excluded, and any timeout/truncation. "
        "Returns bilingual (中文 · English) results. "
        "Supports output modes: content (full match with line number), "
        "files_only (matched file paths), count (match count). "
        "Three grep switches (design §4.2): `ignore_case` = grep -i / rg --ignore-case; "
        "`literal` = grep -F / rg --fixed-strings (no regex parsing); "
        "`context` = grep -C N / rg --context N (N lines before AND after each match; "
        # ⚠️ 这里必须是**静态字面量**（不能 f-string 插值 `MAX_CONTEXT_LINES`）——
        # `gen_inventory._dict_name_description` 只认顶层 `ast.Constant` 字符串：
        # 隐式拼接里一旦混入 f-string，整个 description 变成 `ast.JoinedStr`，
        # 该工具就会从 framework-inventory.md 里悄悄消失（CI test_gen_inventory 变红）。
        "0-5, only with target='content' + output_mode='content'). "
        "Invalid combinations are refused up front (nothing is searched) instead of "
        "being silently ignored. "
        "Not supported (use terminal): -v invert, -o only-matching, asymmetric -A/-B, "
        "--multiline, awk/sed transforms."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": (
                    "搜索模式 · Search pattern. "
                    "For target='content': regex pattern "
                    "(or a literal string when literal=true). "
                    "For target='files': glob pattern (e.g., '*.py', '*config*')."
                ),
            },
            "path": {
                "type": "string",
                "description": (
                    "搜索目录或单个文件 · Directory (or a single file) to search. "
                    "传文件 ⇒ 仅搜索该文件（结果里注明）· a file searches that file only. "
                    "省略 ⇒ 当前 Story 绑定的**项目全部路径**（多路径合并搜索）；"
                    "无 Project ⇒ 进程 cwd。支持别名 @<name>/路径。"
                ),
            },
            "target": {
                "type": "string",
                "enum": ["content", "files"],
                "description": (
                    "'content' 搜索文件内容（正则）· search inside files (regex). "
                    "'files' 搜索文件名（glob）· find files by name (glob)."
                ),
                "default": "content",
            },
            "file_glob": {
                "type": "string",
                "description": (
                    "文件名过滤（仅 target='content' 时生效）· "
                    "Filter by filename glob when searching content (e.g., '*.py')."
                ),
            },
            "output_mode": {
                "type": "string",
                "enum": ["content", "files_only", "count"],
                "description": (
                    "输出模式 · Output mode: "
                    "'content' 全文+行号 · full match with line number (default), "
                    "'files_only' 仅文件路径 · matched file paths, "
                    "'count' 匹配计数 · match count."
                ),
                "default": "content",
            },
            "limit": {
                "type": "integer",
                "description": (
                    "最大结果数 · Maximum number of results (default: 50). "
                    "with context>0 时按「上下文块」计数 · counts context blocks when "
                    "context > 0."
                ),
                "default": DEFAULT_LIMIT,
            },
            "offset": {
                "type": "integer",
                "description": (
                    "分页偏移（跳过前 N 条）· Pagination offset "
                    "(number of results to skip; default: 0)."
                ),
                "default": 0,
            },
            "timeout": {
                "type": "integer",
                "description": (
                    "子进程超时秒数（默认 30，上限 300）· "
                    "Subprocess timeout in seconds (default: 30, max: 300)."
                ),
                "default": DEFAULT_TIMEOUT_SECONDS,
            },
            "ignore_case": {
                "type": "boolean",
                "description": (
                    "忽略大小写（grep -i / rg --ignore-case；仅 target='content'）· "
                    "Case-insensitive match — replaces `grep -i`."
                ),
                "default": False,
            },
            "literal": {
                "type": "boolean",
                "description": (
                    "字面量匹配，不按正则解析（grep -F / rg --fixed-strings；"
                    "仅 target='content'）· Treat `pattern` as a literal string, "
                    "not a regex — replaces `grep -F`."
                ),
                "default": False,
            },
            "context": {
                "type": "integer",
                "description": (
                    "匹配行前后各 N 行上下文（0–5，默认 0 = 关闭；"
                    "grep -C N / rg --context N）· "
                    "N lines of context before AND after each match — replaces `grep -C N`. "
                    "仅 target='content' + output_mode='content' 合法；"
                    f"超 {MAX_CONTEXT_LINES} 或与其它 target/output_mode 组合 ⇒ 拒绝（本条未执行）."
                ),
                "default": 0,
                "minimum": 0,
                "maximum": MAX_CONTEXT_LINES,
            },
        },
        "required": ["pattern"],
    },
    "handler": search_files,
    # 并发安全分类器（可选声明 · docs/design/tool-call-scheduling.md）
    "is_concurrency_safe": search_files_is_concurrency_safe,
}
