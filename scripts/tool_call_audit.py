#!/usr/bin/env python3
"""terminal 调用分类与度量报告 · Terminal call classification & metrics report（**只读**）.

设计：``docs/design/terminal-alternatives.md`` §二（分类法 · 冻结口径）/ §六（度量定义）
/ §七（M1）。

本脚本回答两个问题，全部从 ``$SHEPHERD_HOME/data/audit.db`` 一个文件出数
（**只读打开**：库有 ``-wal`` 时用 ``mode=ro``，否则用 ``immutable=1`` 零足迹）：

1. 窗口内 terminal 命令**主要在干什么** —— §2 的分类法把每条命令归到**一个**桶
   （bucket 闭集，见 :data:`BUCKET_VERBS`），另报承重动词 / 七个形状信号 / 细节参数面；
2. §6.3 的指标与基线 —— ``terminal_share`` / ``bucket_share`` / ``readonly_direct_rate``
   / ``cd_prefix_share`` / ``tail_or_err_share`` 与护栏计数。

用法 · Usage::

    python3 scripts/tool_call_audit.py                      # 默认 7 天窗口，Markdown 报告
    python3 scripts/tool_call_audit.py --window 30d
    python3 scripts/tool_call_audit.py --window all
    python3 scripts/tool_call_audit.py --end 1760000000 --window 7d --json
    python3 scripts/tool_call_audit.py --db /path/to/audit.db --window all

口径（与 §2 逐条对应）· Rules
-----------------------------
- **R1 切段**：按 ``&&`` / ``||`` / ``;`` / 换行切段（不做完整 shell 语法分析，见 §2.6 盲区）。
- **R2 剥前缀**（每段从左依次）：环境变量赋值、包装词（见 :data:`WRAPPER_WORDS`）、
  跳过词（见 :data:`SKIP_WORDS`）。**整段只有跳过词 ⇒ 本段无承重动词**
  （``cd /x && grep …`` 归 ``grep``，不归 ``other``）。
- **R3 取首个承重动词**：跳过横幅动词（见 :data:`BANNER_WORDS`，它们吃掉本段剩余部分），
  取剩下的第一个词（取 basename 并去掉包裹的引号/括号）；``timeout DURATION CMD`` 取
  ``CMD``；段头是块关键字（见 :data:`SHELL_KEYWORDS`）⇒ ``shellkw``；
  ``if`` / ``elif`` 与 ``then`` / ``do`` 同档按条件前缀剥掉（见下方「校准记录」）。
- **R4 桶映射**：承重动词按闭集表落桶，表里没有的 ⇒ ``other``（不猜「看起来像读」）。
  一条命令只归**一个**桶（第一个非横幅段的承重动词）；每个非横幅段另进段级动词直方图。
- **R5 双粒度**：命令级桶分布 与 段级动词直方图分开报，不混算。

校准记录（与 §2.2 文本的两处精度差，为复现 §2.5 的表而写死）
-------------------------------------------------------------
- ``if`` / ``elif``：§2.2 把 ``if`` 列在 shell 关键字表里；实测 §2.5 的表只有在
  「``if <cmd>`` 取 ``<cmd>`` 的动词」时才对得上（全库仅 1 条命令受此影响，
  n=4,624）。本实现把 ``if`` / ``elif`` 当条件前缀剥掉；其余块关键字仍判 ``shellkw``。
- 环境变量赋值按文本级正则剥（引号值里没有 ``$`` 时整段视为一个赋值；
  值里含 ``$(…)`` 时按空白切成词，余下的第一个词当承重动词，例如
  ``PH="…$(openssl rand -hex 16)"`` 之后取 ``rand`` ⇒ ``other``）。

已知盲区（§2.6，必须随报告一起读）
----------------------------------
- 不做完整 shell 解析：``$(…)`` / ``bash -c '…'`` / ``xargs …`` 里的动词不在 R3 视野内；
- 首段承重：``cd dir && grep … && sed -i …`` 只归 ``file_inspect`` —— 桶是
  「这条命令主要在干什么」，**不是风险判定**（风险只走 SelfGuard）；
- 重定向写（``> file``）不改变桶；``unparsed``（``params_json`` 缺少 ``command``）单列报数；
- **桶占比跨实例不可移植**（只有规则可移植）；每个百分比都带分母 ``(窗口, n)``。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

# ── 闭集：桶 ← 承重动词（§2.3）──────────────────────────────────────────────

BUCKET_ORDER = (
    "file_inspect",
    "python",
    "git",
    "process_service",
    "http",
    "fs_mutate",
    "build_test",
    "sqlite3_cli",
    "shepherd_cli",
    "shell_misc",
    "shell_scripting",
    "other",
    "banner_only",
)

_FILE_INSPECT = (
    "ls ll la dir tree grep egrep fgrep rg ag ack cat head tail less more wc find fd stat file "
    "du df sed awk nl column diff cmp jq cut sort uniq tr strings basename dirname realpath "
    "readlink md5sum sha256sum sha1sum xxd od tac rev paste comm join fold fmt pr expand unexpand "
    "iconv base64"
).split()
_PROCESS_SERVICE = (
    "systemctl journalctl service ps pgrep pkill kill killall top htop lsof ss netstat "
    "supervisorctl loginctl dmesg free uptime vmstat iostat docker podman tmux screen pm2"
).split()
_HTTP = ["curl", "wget", "http", "https", "fetch"]
_FS_MUTATE = (
    "mkdir rmdir cp mv rm touch ln chmod chown chgrp install rsync truncate mktemp dd tar unzip "
    "zip gzip xz tee patch"
).split()
_BUILD_TEST = (
    "node npm npx yarn pnpm make cmake cargo go uv pip pip3 poetry pytest jest vitest tsc esbuild "
    "vite webpack ruff eslint prettier mypy black gradle mvn"
).split()
_SHELL_MISC = (
    "which whereis type test [ [[ exit read source . eval seq yes hostname whoami id uname env "
    "printenv locale tput clear history wait jobs shift return watch xargs sh bash"
).split()
_SHEPHERD_CLI = ["shepherd", "hermes", "lark-cli", "flute", "mumu"]

#: 桶 → 动词闭集（``python`` 走正则，单列）
BUCKET_VERBS: dict[str, frozenset[str]] = {
    "file_inspect": frozenset(_FILE_INSPECT),
    "git": frozenset({"git"}),
    "process_service": frozenset(_PROCESS_SERVICE),
    "http": frozenset(_HTTP),
    "fs_mutate": frozenset(_FS_MUTATE),
    "build_test": frozenset(_BUILD_TEST),
    "sqlite3_cli": frozenset({"sqlite3"}),
    "shepherd_cli": frozenset(_SHEPHERD_CLI),
    "shell_misc": frozenset(_SHELL_MISC),
}
PYTHON_VERB_RE = re.compile(r"^python[0-9.]*$")

#: §2.2 R3 横幅动词：只是分隔线 / 等待 / 打印，不决定这条命令在干什么（吃掉本段剩余部分）
BANNER_WORDS = frozenset({"echo", "printf", "date", "sleep", "false", "pwd"})
#: §2.2 R2 包装词：剥掉后继续找承重动词（``if`` / ``elif`` 为校准项，见模块文档）
WRAPPER_WORDS = frozenset(
    {"sudo", "env", "time", "command", "exec", "nohup", "nice", "ionice", "stdbuf",
     "then", "do", "if", "elif", "!"}
)
#: §2.2 R2 跳过词：整段无承重动词
SKIP_WORDS = frozenset(
    {"cd", "pushd", "popd", "export", "set", "unset", "shopt", "alias", "umask", "true", ":"}
)
#: §2.2 R3 块关键字 ⇒ ``shell_scripting``
SHELL_KEYWORDS = frozenset({"for", "if", "while", "until", "case", "select", "function", "{", "("})

# ── 形状信号（§2.4，七个）────────────────────────────────────────────────

_SEG_SPLIT_RE = re.compile(r"\|\||&&|;|\n")
_ENV_ASSIGN_RE = re.compile(r"""^[A-Za-z_][A-Za-z0-9_]*=(?:"[^"$]*"|'[^'$]*'|\S*)\s*""")
_WRAPPER_RE = re.compile(
    r"^(?:" + "|".join(sorted((re.escape(w) for w in WRAPPER_WORDS), key=len, reverse=True)) + r")\s+"
)
_SKIPPER_RE = re.compile(
    r"^(?:" + "|".join(sorted((re.escape(w) for w in SKIP_WORDS), key=len, reverse=True)) + r")(?:\s|$)"
)
_CD_PREFIX_RE = re.compile(r"^\s*(?:cd|pushd)\s+.*&&", re.DOTALL)
_TAIL_OR_ERR_RE = re.compile(r"\|\s*tail\b|2>&1")
#: 写重定向（排除 ``2>&1`` / ``>&1`` 这类 fd 复制）
_WRITE_REDIRECT_RE = re.compile(r"(?<![0-9&])>(?!&)")
SIGNAL_NAMES = (
    "cd_prefix",
    "pipe",
    "tail_or_err",
    "heredoc",
    "gt500",
    "ge5seg",
    "simple_readonly",
)
#: ``simple_readonly``：段数 ≤ 2，每段承重动词 ∈ file_inspect ∪ 这些补充词，且无写重定向
_SIMPLE_READONLY_EXTRA = frozenset({"cd", "pushd", "xargs"})

# ── §6.3 指标族的细节分类（python 形态 / git 子命令读·写）────────────────────

_GIT_READ = frozenset(
    "status log diff show rev-parse branch ls-files ls-tree describe blame shortlog show-ref "
    "for-each-ref rev-list merge-base name-rev whatchanged cat-file reflog diff-tree diff-index "
    "diff-files check-ignore symbolic-ref count-objects grep show-branch archive ls-remote "
    "version help".split()
)
_GIT_WRITE = frozenset(
    "add commit push pull fetch checkout switch restore reset merge rebase cherry-pick revert rm "
    "mv stash worktree clean init clone apply gc prune am tag remote config notes submodule bisect "
    "update-ref".split()
)
#: 需要吃掉一个参数的 git 全局选项（取子命令时跳过）
_GIT_OPTS_WITH_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"})

#: 决定参数面的三个承重动词（§2.5「细节」）：出现判据（文本级，与 §2.5 的数字口径一致）
_DETAIL_VERBS: dict[str, dict[str, str]] = {
    "grep": {"appear": r"\bgrep\b", "flags": r"\bgrep\b((?:\s+-[A-Za-z0-9-]+)+)"},
    "ls": {
        "appear": r"(?:^|[;&|\n]\s*|\s)ls\s",
        "flags": r"(?:^|[;&|\n]\s*|\s)ls\s+((?:-[A-Za-z0-9-]+)(?:\s+-[A-Za-z0-9-]+)*)",
    },
    "sqlite3": {"appear": r"\bsqlite3\b", "flags": r"\bsqlite3\b((?:\s+-[A-Za-z0-9-]+)+)"},
}
#: sqlite3 的只读证据（§2.5：``-readonly`` / ``mode=ro`` / ``.tables`` / ``.schema`` / ``SELECT``）
_SQLITE3_READONLY_RE = re.compile(r"-readonly|mode=ro|\.tables|\.schema|\bselect\b", re.IGNORECASE)

_DEFAULT_HOME = "~/.shepherd"
DEFAULT_DB_REL = "data/audit.db"
DEFAULT_FLOW_DB_REL = "data/flow.db"


class AuditDbError(RuntimeError):
    """audit.db 不可读 / 不存在（CLI 打印人话并退 2）。"""


# ══════════════════════════════════════════════════════════════════════
# 分类法（§二）
# ══════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class CommandClass:
    """一条 terminal 命令的分类结果。"""

    bucket: str
    verb: str | None
    segment_verbs: tuple[str | None, ...]
    signals: dict[str, bool] = field(default_factory=dict)
    python_form: str | None = None
    git_subcommand: str | None = None


def _basename(token: str) -> str:
    """取 basename 并去掉包裹的引号 / 括号（§2.2 R3 原文写法）。"""
    return os.path.basename(token.strip("'\"()"))


def split_segments(command: str) -> list[str]:
    """R1：按 ``&&`` / ``||`` / ``;`` / 换行切段，丢掉空段。"""
    return [seg for seg in _SEG_SPLIT_RE.split(command) if seg.strip()]


def _tokenize(text: str) -> list[str]:
    """段内分词（引号感知；引号不配对时退回空白切分）。"""
    try:
        return shlex.split(text, posix=True)
    except ValueError:
        return text.split()


def segment_verb(segment: str) -> tuple[str | None, list[str]]:
    """R2 + R3：返回 ``(承重动词, 动词之后的 token)``。

    承重动词为 ``None`` ⇒ 本段是横幅 / 跳过词段（``banner_only``）。
    承重动词为 ``"shellkw"`` ⇒ 段头是块关键字。
    """
    text = segment.strip()
    while text:
        if _SKIPPER_RE.match(text):
            return None, []
        match = _ENV_ASSIGN_RE.match(text) or _WRAPPER_RE.match(text)
        if not match:
            break
        text = text[match.end():]
    if not text:
        return None, []
    tokens = _tokenize(text)
    if not tokens:
        return None, []
    if tokens[0] in SHELL_KEYWORDS:
        return "shellkw", tokens[1:]
    if tokens[0] == "timeout":
        index = 1
        while index < len(tokens) and tokens[index].startswith("-"):
            flag = tokens[index]
            index += 2 if flag in ("-s", "--signal", "-k", "--kill-after") else 1
        index += 1  # DURATION
        if index >= len(tokens):
            return "timeout", []
        tokens = tokens[index:]
    verb = _basename(tokens[0])
    if verb in BANNER_WORDS:
        return None, []
    if verb in SHELL_KEYWORDS:
        return "shellkw", tokens[1:]
    return verb, tokens[1:]


def bucket_for_verb(verb: str | None) -> str:
    """R4：承重动词 → 桶（闭集；表外 ⇒ ``other``）。"""
    if verb is None:
        return "banner_only"
    if verb == "shellkw":
        return "shell_scripting"
    if PYTHON_VERB_RE.match(verb):
        return "python"
    for bucket, verbs in BUCKET_VERBS.items():
        if verb in verbs:
            return bucket
    return "other"


def _python_form(form_args: list[str], segment: str) -> str:
    """``python`` 桶的形态：``c`` / ``module`` / ``heredoc`` / ``stdin`` / ``script``。"""
    if "-c" in form_args:
        return "c"
    if "-m" in form_args:
        return "module"
    if "<<" in segment:
        return "heredoc"
    if "-" in form_args:
        return "stdin"
    return "script"


def _git_subcommand(args: list[str]) -> str | None:
    """取 ``git`` 之后的子命令（跳过全局选项与它们的值）。"""
    index = 0
    while index < len(args):
        token = args[index]
        if token.startswith("-"):
            index += 2 if token in _GIT_OPTS_WITH_VALUE else 1
            continue
        return token
    return None


def git_access_kind(subcommand: str | None) -> str:
    """git 子命令的读 / 写二分（§2.4 脚注：只二分，不逐项复算）。"""
    if not subcommand:
        return "unknown"
    if subcommand in _GIT_READ:
        return "read"
    if subcommand in _GIT_WRITE:
        return "write"
    return "unknown"


def has_write_redirect(command: str) -> bool:
    """是否含写重定向（``2>&1`` / ``>&1`` 不算）。"""
    return bool(_WRITE_REDIRECT_RE.search(command))


def classify_command(command: str) -> CommandClass:
    """把一条 terminal 命令按 §二 归类（确定性、纯函数）。"""
    segments = split_segments(command)
    verbs: list[str | None] = []
    python_form: str | None = None
    git_subcommand: str | None = None
    load_verb: str | None = None
    for segment in segments:
        verb, args = segment_verb(segment)
        verbs.append(verb)
        if load_verb is None and verb is not None:
            load_verb = verb
            if PYTHON_VERB_RE.match(verb):
                python_form = _python_form(args, segment)
            elif verb == "git":
                git_subcommand = _git_subcommand(args)
    bucket = bucket_for_verb(load_verb) if load_verb is not None else "banner_only"

    signals = {
        "cd_prefix": bool(_CD_PREFIX_RE.search(command)),
        "pipe": "|" in command,
        "tail_or_err": bool(_TAIL_OR_ERR_RE.search(command)),
        "heredoc": "<<" in command,
        "gt500": len(command) > 500,
        "ge5seg": len(segments) >= 5,
    }
    # simple_readonly：段数 ≤ 2，每段承重动词 ∈ file_inspect ∪ 补充词（跳过无承重动词的段），
    # 且无写重定向
    simple_verbs = BUCKET_VERBS["file_inspect"] | _SIMPLE_READONLY_EXTRA
    len_ok = len(segments) <= 2
    verbs_ok = all(
        (v is None) or (v in simple_verbs)
        for v in verbs
    )
    signals["simple_readonly"] = bool(len_ok and verbs_ok and not has_write_redirect(command))

    return CommandClass(
        bucket=bucket,
        verb=load_verb,
        segment_verbs=tuple(verbs),
        signals=signals,
        python_form=python_form,
        git_subcommand=git_subcommand,
    )


# ══════════════════════════════════════════════════════════════════════
# 窗口与只读打开
# ══════════════════════════════════════════════════════════════════════


def shepherd_home() -> str:
    return os.path.expanduser(os.environ.get("SHEPHERD_HOME") or _DEFAULT_HOME)


def default_db_path() -> str:
    return os.path.join(shepherd_home(), DEFAULT_DB_REL)


def default_flow_db_path() -> str:
    return os.path.join(shepherd_home(), DEFAULT_FLOW_DB_REL)


def connect_readonly(path: str) -> sqlite3.Connection:
    """只读连接：有 ``-wal`` 用 ``mode=ro``，否则 ``immutable=1``（零足迹，不建 -shm/-wal）。"""
    expanded = os.path.expanduser(path)
    if not os.path.isfile(expanded):
        raise AuditDbError(f"audit.db 不存在: {expanded}")
    uri = f"file:{expanded}?mode=ro" if os.path.exists(expanded + "-wal") else f"file:{expanded}?immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:  # pragma: no cover - 环境相关
        raise AuditDbError(f"打不开 audit.db: {expanded} ({exc})") from exc
    return conn


def parse_window(spec: str) -> timedelta | None:
    """``7d`` / ``30d`` / ``all`` → 时间窗长度（``all`` ⇒ ``None``）。"""
    text = str(spec).strip().lower()
    if text == "all":
        return None
    match = re.fullmatch(r"(\d+)\s*d", text)
    if match and int(match.group(1)) > 0:
        return timedelta(days=int(match.group(1)))
    raise ValueError(f"--window 只接受 7d / 30d / all（收到: {spec!r}）")


def parse_end(text: str | None) -> float:
    """``--end``：Unix 秒（可带小数）或 ISO 时间（``2026-12-19`` / ``2026-12-19T10:46:00`` 本地时区）。"""
    if text is None:
        return float(time.time())
    raw = str(text).strip()
    try:
        return float(raw)
    except ValueError:
        pass
    iso = raw.replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(f"--end 需要 Unix 秒或 ISO 时间（收到: {text!r}）") from exc
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.timestamp()


def window_bounds(end_ts: float, span: timedelta | None) -> tuple[float | None, float]:
    if span is None:
        return None, end_ts
    return end_ts - span.total_seconds(), end_ts


def _fmt_ts(ts: float) -> str:
    """本地时区 ISO 时间 + 偏移（报告必须写明时区）。"""
    local = datetime.fromtimestamp(ts).astimezone()
    return local.isoformat(timespec="seconds")


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:  # pragma: no cover - 环境相关
        return []
    return [str(row[1]) for row in rows]


# ══════════════════════════════════════════════════════════════════════
# 取数与聚合
# ══════════════════════════════════════════════════════════════════════


def _share(part: int, whole: int) -> float | None:
    """百分比（保留 1 位）；分母 0 ⇒ ``None``（缺失即报缺失，不补数）。"""
    if not whole:
        return None
    return round(part / whole * 100.0, 1)


def _ratio(num: int, den: int) -> float | None:
    """占比（保留 3 位小数 + 报告里的百分比）。"""
    if not den:
        return None
    return round(num / den, 3)


def _metric(num: int, den: int) -> dict[str, Any]:
    return {"numerator": num, "denominator": den, "value": _ratio(num, den), "pct": _share(num, den)}


def _iter_tool_audit(conn: sqlite3.Connection, lo: float | None, hi: float) -> tuple[Iterator[sqlite3.Row], dict[str, Any]]:
    """读 ``tool_audit``；表 / 列缺失时给出明确的 ``status``，不抛栈。"""
    columns = _table_columns(conn, "tool_audit")
    if not columns:
        return iter(()), {"status": "no_table", "note": "audit.db 里没有 tool_audit 表（空库 / 旧库）"}
    if "tool_name" not in columns:
        return iter(()), {"status": "no_table", "note": "tool_audit 缺 tool_name 列（旧库）"}
    status = {"status": "ok", "note": ""}
    select_cols = ["tool_name"]
    for name in ("session_id", "params_json", "error_msg", "result_preview"):
        select_cols.append(name if name in columns else f"'' AS {name}")
    select_cols.append("created_at" if "created_at" in columns else "0 AS created_at")
    sql = f"SELECT {', '.join(select_cols)} FROM tool_audit"
    params: list[Any] = []
    if "created_at" in columns:
        clauses = ["created_at < ?"]
        params.append(hi)
        if lo is not None:
            clauses.insert(0, "created_at >= ?")
            params.insert(0, lo)
        sql += " WHERE " + " AND ".join(clauses)
    else:
        status = {"status": "legacy_schema", "note": "tool_audit 缺 created_at 列 ⇒ 无法按时间窗过滤，按全量计数"}
    sql += " ORDER BY rowid"
    try:
        cursor = conn.execute(sql, params)
    except sqlite3.Error as exc:  # pragma: no cover - 环境相关
        return iter(()), {"status": "error", "note": f"查询 tool_audit 失败: {exc}"}
    return iter(cursor), status


def _weekly_buckets(lo: float | None, hi: float) -> list[tuple[float, float]]:
    """把窗口从 ``hi`` 往前切成 7 天桶（最新在首位）。``lo is None`` ⇒ 单桶。"""
    if lo is None:
        return [(float("-inf"), hi)]
    buckets: list[tuple[float, float]] = []
    cursor = hi
    while cursor > lo:
        start = max(lo, cursor - 7 * 86400)
        buckets.append((start, cursor))
        cursor = start
    return buckets


def _parse_text_timestamp(value: Any) -> float | None:
    """flow.db 的 ``approval_requests.created_at`` 是 ``YYYY-MM-DD HH:MM:SS`` 文本（本地时区）。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return time.mktime(datetime.strptime(text, fmt).timetuple())  # noqa: DTZ007 — naive 文本按本地时区解释（与写入方一致）
        except ValueError:
            continue
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.timestamp()


def _guardrail_self_guard(conn: sqlite3.Connection, lo: float | None, hi: float) -> dict[str, Any]:
    """护栏：``self_guard_events`` 里 ``decision='approval'`` 的周计数。"""
    columns = _table_columns(conn, "self_guard_events")
    if not columns:
        return {"available": False, "reason": "audit.db 无 self_guard_events 表", "per_week": []}
    if "created_at" not in columns or "decision" not in columns:
        return {"available": False, "reason": "self_guard_events 缺 created_at / decision 列", "per_week": []}
    sql = "SELECT created_at FROM self_guard_events WHERE decision = ?"
    params: list[Any] = ["approval"]
    if lo is not None:
        sql += " AND created_at >= ? AND created_at < ?"
        params += [lo, hi]
    else:
        sql += " AND created_at < ?"
        params.append(hi)
    try:
        stamps = [float(row[0]) for row in conn.execute(sql, params).fetchall() if row[0] is not None]
    except sqlite3.Error as exc:  # pragma: no cover - 环境相关
        return {"available": False, "reason": f"查询失败: {exc}", "per_week": []}
    return {
        "available": True,
        "total": len(stamps),
        "per_week": _count_by_week(stamps, lo, hi),
        "note": "decision='approval' 的周计数（护栏：不得上升）",
    }


def _count_by_week(stamps: Iterable[float], lo: float | None, hi: float) -> list[dict[str, Any]]:
    buckets = _weekly_buckets(lo, hi)
    out: list[dict[str, Any]] = []
    for start, end in buckets:
        count = sum(1 for ts in stamps if start <= ts < end)
        out.append(
            {
                "from": None if start == float("-inf") else _fmt_ts(start),
                "to": _fmt_ts(end),
                "n": count,
            }
        )
    return out


def _guardrail_approval_requests(flow_db: str | None, lo: float | None, hi: float) -> dict[str, Any]:
    """护栏：``approval_requests`` 中 ``action='code.modify'`` 的周计数（落在 flow.db，不在 audit.db）。"""
    path = os.path.expanduser(flow_db) if flow_db else default_flow_db_path()
    if not path or not os.path.isfile(path):
        return {"available": False, "reason": f"flow.db 不可用: {path}", "per_week": []}
    try:
        conn = connect_readonly(path)
    except AuditDbError as exc:
        return {"available": False, "reason": str(exc), "per_week": []}
    try:
        columns = _table_columns(conn, "approval_requests")
        if not columns:
            return {"available": False, "reason": "flow.db 无 approval_requests 表", "per_week": []}
        if "created_at" not in columns or "action" not in columns:
            return {"available": False, "reason": "approval_requests 缺 created_at / action 列", "per_week": []}
        rows = conn.execute("SELECT created_at FROM approval_requests WHERE action = ?", ("code.modify",)).fetchall()
    except sqlite3.Error as exc:  # pragma: no cover - 环境相关
        return {"available": False, "reason": f"查询失败: {exc}", "per_week": []}
    finally:
        conn.close()
    stamps: list[float] = []
    for row in rows:
        stamp = _parse_text_timestamp(row[0])
        if stamp is None:
            continue
        if stamp < hi and (lo is None or stamp >= lo):
            stamps.append(stamp)
    return {
        "available": True,
        "total": len(stamps),
        "per_week": _count_by_week(stamps, lo, hi),
        "note": "action='code.modify' 的周计数（护栏：不得上升；数据源 flow.db）",
    }


def _build_report(conn: sqlite3.Connection, *, db_path: str, lo: float | None, hi: float, flow_db: str | None) -> dict[str, Any]:
    """跑完整个窗口的聚合，返回报告字典（JSON 友好、顺序确定）。"""
    tool_counts: Counter[str] = Counter()
    terminal_commands: list[str] = []
    unparsed = 0
    unparsed_samples: list[str] = []
    sessions: set[str] = set()
    total_rows = 0
    new_tool_failure = Counter()
    new_tool_calls = Counter()

    cursor, status = _iter_tool_audit(conn, lo, hi)
    for row in cursor:
        total_rows += 1
        tool = str(row["tool_name"] or "")
        tool_counts[tool] += 1
        session_id = str(row["session_id"] or "")
        if session_id:
            sessions.add(session_id)
        params_raw = row["params_json"]
        if tool == "terminal":
            command = None
            try:
                params = json.loads(params_raw) if params_raw else None
            except (TypeError, ValueError):
                params = None
            if isinstance(params, dict):
                candidate = params.get("command")
                if isinstance(candidate, str):
                    command = candidate
            if command is None:
                unparsed += 1
                if len(unparsed_samples) < 5:
                    snippet = str(params_raw or "")[:120]
                    unparsed_samples.append(snippet)
            else:
                terminal_commands.append(command)
        if tool in ("git", "list_dir"):
            new_tool_calls[tool] += 1
            err = str(row["error_msg"] or "")
            preview = str(row["result_preview"] or "")
            if err.strip() or preview.lstrip().startswith("Error:"):
                new_tool_failure[tool] += 1

    terminal_n = tool_counts.get("terminal", 0)
    buckets: Counter[str] = Counter()
    verb_counts: Counter[str] = Counter()
    segment_verb_counts: Counter[str] = Counter()
    signal_counts: Counter[str] = Counter()
    python_forms: Counter[str] = Counter()
    git_subcommands: Counter[str] = Counter()
    git_access: Counter[str] = Counter()
    detail_appear: Counter[str] = Counter()
    detail_flags: dict[str, Counter[str]] = {name: Counter() for name in _DETAIL_VERBS}
    sqlite3_readonly = 0

    for command in terminal_commands:
        result = classify_command(command)
        buckets[result.bucket] += 1
        if result.verb:
            verb_counts[result.verb] += 1
        for seg_verb in result.segment_verbs:
            segment_verb_counts[seg_verb if seg_verb else "banner_only"] += 1
        for name in SIGNAL_NAMES:
            if result.signals.get(name):
                signal_counts[name] += 1
        if result.python_form:
            python_forms[result.python_form] += 1
        if result.bucket == "git":
            sub = result.git_subcommand or "?"
            git_subcommands[sub] += 1
            git_access[git_access_kind(result.git_subcommand)] += 1
        for name, spec in _DETAIL_VERBS.items():
            if re.search(spec["appear"], command):
                detail_appear[name] += 1
                for match in re.finditer(spec["flags"], command):
                    for flag in match.group(1).split():
                        detail_flags[name][flag] += 1
        if re.search(_DETAIL_VERBS["sqlite3"]["appear"], command) and _SQLITE3_READONLY_RE.search(command):
            sqlite3_readonly += 1

    def bucket_row(name: str) -> dict[str, Any]:
        count = buckets.get(name, 0)
        return {"bucket": name, "n": count, "share_pct": _share(count, terminal_n)}

    bucket_rows = sorted(
        (bucket_row(name) for name in BUCKET_ORDER),
        key=lambda row: (-row["n"], row["bucket"]),
    )
    verb_rows = [
        {"verb": verb, "n": count, "share_pct": _share(count, terminal_n)}
        for verb, count in sorted(verb_counts.items(), key=lambda item: (-item[1], item[0]))[:12]
    ]
    signal_rows = [
        {"signal": name, "n": signal_counts.get(name, 0), "share_pct": _share(signal_counts.get(name, 0), terminal_n)}
        for name in SIGNAL_NAMES
    ]

    # §6.3：只读直通命中率 = (search_files + list_dir + git) / (该数 + terminal 的 file_inspect + git 两桶)
    direct_num = (
        tool_counts.get("search_files", 0)
        + tool_counts.get("list_dir", 0)
        + tool_counts.get("git", 0)
    )
    direct_den = direct_num + buckets.get("file_inspect", 0) + buckets.get("git", 0)

    tool_rows = [
        {"tool": name, "n": count, "share_pct": _share(count, total_rows)}
        for name, count in sorted(tool_counts.items(), key=lambda item: (-item[1], item[0]))
    ]

    guardrails = {
        "self_guard_events_decision_approval": _guardrail_self_guard(conn, lo, hi),
        "approval_requests_action_code_modify": _guardrail_approval_requests(flow_db, lo, hi),
        "new_tool_failure_rate": {
            tool: {
                "calls": new_tool_calls[tool],
                "failures": new_tool_failure[tool],
                "rate_pct": _share(new_tool_failure[tool], new_tool_calls[tool]),
            }
            for tool in ("git", "list_dir")
        },
    }

    return {
        "schema": "tool_call_audit/v1",
        "design": "docs/design/terminal-alternatives.md §二/§六/§七",
        "db": db_path,
        "db_status": status,
        "window": {
            "end_ts": hi,
            "end_iso": _fmt_ts(hi),
            "start_ts": lo,
            "start_iso": _fmt_ts(lo) if lo is not None else None,
            "tz": _tz_label(hi),
            "days": None if lo is None else round((hi - lo) / 86400.0, 2),
        },
        "rows": {
            "total": total_rows,
            "sessions": len(sessions),
            "terminal": terminal_n,
            "terminal_unparsed": unparsed,
            "terminal_unparsed_samples": unparsed_samples,
        },
        "tools": tool_rows,
        "terminal_share": _metric(terminal_n, total_rows),
        "buckets": bucket_rows,
        "top_verbs": verb_rows,
        "segment_verbs": [
            {"verb": verb, "n": count}
            for verb, count in sorted(segment_verb_counts.items(), key=lambda item: (-item[1], item[0]))[:15]
        ],
        "signals": signal_rows,
        "metrics": {
            "terminal_share": _metric(terminal_n, total_rows),
            "readonly_direct_rate": {
                "numerator": direct_num,
                "denominator": direct_den,
                "value": _ratio(direct_num, direct_den),
                "pct": _share(direct_num, direct_den),
                "components": {
                    "search_files": tool_counts.get("search_files", 0),
                    "list_dir": tool_counts.get("list_dir", 0),
                    "git_tool": tool_counts.get("git", 0),
                    "terminal_file_inspect": buckets.get("file_inspect", 0),
                    "terminal_git": buckets.get("git", 0),
                },
            },
            "cd_prefix_share": _metric(signal_counts.get("cd_prefix", 0), terminal_n),
            "tail_or_err_share": _metric(signal_counts.get("tail_or_err", 0), terminal_n),
            "simple_readonly_share": _metric(signal_counts.get("simple_readonly", 0), terminal_n),
        },
        "details": {
            "python_forms": {
                key: {"n": python_forms.get(key, 0), "share_pct": _share(python_forms.get(key, 0), buckets.get("python", 0))}
                for key in ("c", "module", "heredoc", "stdin", "script")
            },
            "git": {
                "access": {key: git_access.get(key, 0) for key in ("read", "write", "unknown")},
                "subcommands": [
                    {"subcommand": sub, "n": count}
                    for sub, count in sorted(git_subcommands.items(), key=lambda item: (-item[1], item[0]))[:15]
                ],
            },
            "verb_occurrence": {
                name: {
                    "appears_in": detail_appear.get(name, 0),
                    "load_bearing": verb_counts.get(name, 0),
                    "flags": [
                        {"flag": flag, "n": count}
                        for flag, count in sorted(detail_flags[name].items(), key=lambda item: (-item[1], item[0]))[:12]
                    ],
                }
                for name in ("grep", "ls", "sqlite3")
            },
            "sqlite3_readonly_evidence": {
                "appears_in": detail_appear.get("sqlite3", 0),
                "with_readonly_evidence": sqlite3_readonly,
                "share_pct": _share(sqlite3_readonly, detail_appear.get("sqlite3", 0)),
            },
        },
        "guardrails": guardrails,
        "blind_spots": [
            "不做完整 shell 解析：$(…) / bash -c / xargs 里的动词不在承重动词视野内",
            "首段承重：cd dir && grep … && sed -i … 只归 file_inspect —— 桶是「主要在干什么」，不是风险判定",
            "重定向写（> file）不改变桶；重定向写只进 simple_readonly 的排除条件",
            "桶占比跨实例不可移植，只有规则可移植；所有百分比都带分母 (窗口, n)",
            "unparsed（params_json 缺 command）单列报数，不静默丢",
        ],
    }


def _tz_label(ts: float) -> str:
    local = datetime.fromtimestamp(ts).astimezone()
    offset = local.strftime("%z")
    name = local.tzname() or "local"
    return f"{name} (UTC{offset[:3]}:{offset[3:]})"


def collect_report(
    *,
    db_path: str | None = None,
    window: str = "7d",
    end: str | None = None,
    flow_db: str | None = None,
) -> dict[str, Any]:
    """对外入口：解析参数 → 只读连接 → 聚合 → 返回报告字典。"""
    path = os.path.expanduser(db_path) if db_path else default_db_path()
    span = parse_window(window)
    hi = parse_end(end)
    lo, hi = window_bounds(hi, span)
    conn = connect_readonly(path)
    try:
        return _build_report(conn, db_path=path, lo=lo, hi=hi, flow_db=flow_db)
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════
# 渲染（Markdown）
# ══════════════════════════════════════════════════════════════════════


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f}%"


def render_markdown(report: dict[str, Any]) -> str:
    """把报告字典渲染成 Markdown（表格 + 列表；贴卡片 / 存知识库用）。"""
    win = report["window"]
    rows = report["rows"]
    db_status = report["db_status"]
    lines: list[str] = []
    add = lines.append

    add("# terminal 调用分类与度量报告 · tool_call_audit")
    add("")
    add(f"- 设计：`{report['design']}`")
    add(f"- 数据源：`{report['db']}`（**只读**打开）")
    add(f"- 窗口：`[{win['start_iso'] or '库内最早'}, {win['end_iso']})` · T = `{win['end_ts']:.0f}` · 时区 {win['tz']}")
    add(f"- 行数：**{rows['total']}**（会话 {rows['sessions']} · terminal **{rows['terminal']}** · unparsed **{rows['terminal_unparsed']}**）")
    if db_status["status"] != "ok":
        add(f"- ⚠️ 库状态：`{db_status['status']}` — {db_status['note']}")
    add("")

    add("## 1. 工具分布（窗口内全部 tool_audit 行）")
    add("")
    add(f"| 工具 | 调用数 | 占比 (n={rows['total']}) |")
    add("|---|---:|---:|")
    for row in report["tools"][:15]:
        add(f"| `{row['tool']}` | {row['n']} | {_pct(row['share_pct'])} |")
    add("")
    add(f"`terminal_share` = {report['terminal_share']['numerator']} / {report['terminal_share']['denominator']} = **{_pct(report['terminal_share']['pct'])}**")
    add("")

    add("## 2. terminal 桶分布（§2 分类法 · 一条命令只归一个桶）")
    add("")
    add(f"| 桶 | 命令数 | 占比 (n={rows['terminal']}) |")
    add("|---|---:|---:|")
    for row in report["buckets"]:
        if row["n"]:
            add(f"| `{row['bucket']}` | {row['n']} | {_pct(row['share_pct'])} |")
    add("")
    add(f"分母：窗口内 terminal 命令数 n = {rows['terminal']}；unparsed = {rows['terminal_unparsed']}（单列，不在桶内）。")
    add("")

    add("## 3. 承重动词 TOP 12（命令级）")
    add("")
    add(f"| 动词 | 命令数 | 占比 (n={rows['terminal']}) |")
    add("|---|---:|---:|")
    for row in report["top_verbs"]:
        add(f"| `{row['verb']}` | {row['n']} | {_pct(row['share_pct'])} |")
    add("")
    add("段级动词直方图 TOP 15（含管道后的过滤段，与上面的命令级不混算）：")
    add("")
    add("| 段动词 | 段数 |")
    add("|---|---:|")
    for row in report["segment_verbs"]:
        add(f"| `{row['verb']}` | {row['n']} |")
    add("")

    add("## 4. 形状信号（§2.4 七个）")
    add("")
    add(f"| 信号 | 命中数 | 占 terminal (n={rows['terminal']}) |")
    add("|---|---:|---:|")
    for row in report["signals"]:
        add(f"| `{row['signal']}` | {row['n']} | {_pct(row['share_pct'])} |")
    add("")

    metrics = report["metrics"]
    add("## 5. §6.3 指标与基线")
    add("")
    add("| 指标 | 分子 | 分母 | 值 |")
    add("|---|---:|---:|---:|")
    add(f"| `terminal_share` | {metrics['terminal_share']['numerator']} | {metrics['terminal_share']['denominator']} | {_pct(metrics['terminal_share']['pct'])} |")
    rdr = metrics["readonly_direct_rate"]
    add(f"| `readonly_direct_rate` | {rdr['numerator']} | {rdr['denominator']} | {_pct(rdr['pct'])} |")
    add(f"| `cd_prefix_share` | {metrics['cd_prefix_share']['numerator']} | {metrics['cd_prefix_share']['denominator']} | {_pct(metrics['cd_prefix_share']['pct'])} |")
    add(f"| `tail_or_err_share` | {metrics['tail_or_err_share']['numerator']} | {metrics['tail_or_err_share']['denominator']} | {_pct(metrics['tail_or_err_share']['pct'])} |")
    add(f"| `simple_readonly_share` | {metrics['simple_readonly_share']['numerator']} | {metrics['simple_readonly_share']['denominator']} | {_pct(metrics['simple_readonly_share']['pct'])} |")
    add("")
    comp = rdr["components"]
    add("`readonly_direct_rate` 分子 = search_files {search_files} + list_dir {list_dir} + git 工具 {git_tool}；"
        "分母再加 terminal 的 `file_inspect` {terminal_file_inspect} 与 `git` {terminal_git} 两桶。".format(**comp))
    add("")

    add("## 6. 护栏（不得上升）")
    add("")
    for key, label in (
        ("self_guard_events_decision_approval", "`self_guard_events` decision='approval'（audit.db）"),
        ("approval_requests_action_code_modify", "`approval_requests` action='code.modify'（flow.db）"),
    ):
        item = report["guardrails"][key]
        if not item.get("available"):
            add(f"- {label}：不可用 — {item.get('reason', '')}")
            continue
        add(f"- {label}：窗口合计 {item['total']}")
        for bucket in item["per_week"]:
            add(f"  - `[{bucket['from'] or '库内最早'}, {bucket['to']})` → **{bucket['n']}**")
    failure = report["guardrails"]["new_tool_failure_rate"]
    for tool, item in failure.items():
        if item["calls"]:
            add(f"- 新工具 `{tool}` 失败率：{item['failures']} / {item['calls']} = {_pct(item['rate_pct'])}（护栏 < 3%）")
        else:
            add(f"- 新工具 `{tool}` 失败率：n/a（窗口内 0 次调用）")
    add("")

    details = report["details"]
    add("## 7. 细节（参数面）")
    add("")
    forms = details["python_forms"]
    add("- `python` 桶形态（分母 n = " + str(sum(item["n"] for item in forms.values())) + "）：" + " · ".join(
        f"`{key}` {item['n']} ({_pct(item['share_pct'])})" for key, item in forms.items()
    ))
    git = details["git"]
    add(f"- `git` 桶读 / 写二分：read {git['access']['read']} · write {git['access']['write']} · unknown {git['access']['unknown']}")
    if git["subcommands"]:
        add("- `git` 子命令：" + " · ".join(f"`{row['subcommand']}` {row['n']}" for row in git["subcommands"]))
    for name, item in details["verb_occurrence"].items():
        flags = " · ".join(f"`{row['flag']}` {row['n']}" for row in item["flags"]) or "（无开关）"
        add(f"- `{name}` 出现在 {item['appears_in']} 条命令里，其中 {item['load_bearing']} 条是承重动词；开关：{flags}")
    ro = details["sqlite3_readonly_evidence"]
    add(f"- `sqlite3` 只读证据：{ro['with_readonly_evidence']} / {ro['appears_in']}（{_pct(ro['share_pct'])}）带 `-readonly` / `mode=ro` / `.tables` / `.schema` / SELECT")
    add("")

    add("## 8. 已知盲区（§2.6 · 必须与上面一起读）")
    add("")
    for item in report["blind_spots"]:
        add(f"- {item}")
    add("")
    add("> 本报告只由 `audit.db` 一个文件出数；桶占比不可跨实例比较（只比同实例的时间序列）。")
    add("")
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════════


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tool_call_audit.py",
        description="terminal 调用分类与 §6.3 度量报告（只读 audit.db）",
    )
    parser.add_argument("--db", default=None, help="audit.db 路径（默认 $SHEPHERD_HOME/data/audit.db）")
    parser.add_argument("--window", default="7d", help="时间窗：7d / 30d / all（默认 7d）")
    parser.add_argument("--end", default=None, help="窗口右端 T：Unix 秒或 ISO 时间（默认现在）")
    parser.add_argument("--json", action="store_true", help="输出 JSON（默认 Markdown）")
    parser.add_argument("--flow-db", default=None, help="flow.db 路径（只用于 approval_requests 护栏；不可用则报缺失）")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = collect_report(db_path=args.db, window=args.window, end=args.end, flow_db=args.flow_db)
    except (ValueError, AuditDbError) as exc:
        print(f"tool_call_audit: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False))
    else:
        print(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
