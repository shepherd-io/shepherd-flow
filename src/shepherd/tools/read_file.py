"""Read a file from the workspace.

三层访问分层 · Three-tier access（F 系列 · 设计文档 §11.2 访问分层 / §12.13 数据量与任务量解耦）

  ① ``≤ direct_max_bytes``（默认 100 KB）      ⇒ **直接读**（现状，逐字不变）
  ② ``≤ range_max_bytes`` （默认 5 MB）        ⇒ **区间 / 分页读**（``offset`` + ``limit``，并**告知总行数**）
  ③ ``>  range_max_bytes``                     ⇒ **拒绝整读**，改「查询式访问」，并给出**四类引导**：
       - ``.db`` / ``.sqlite``            ⇒ 用 **SQL 查询**（``db_query(db="<裸名>", …)``）—— 数据库不该整个加载
       - ``.jsonl`` / ``.csv`` / ``.log`` ⇒ **按行区间 + 过滤**（head / tail / grep / sed -n）
       - ``.git pack`` / 二进制 / 镜像     ⇒ **不读**，只回**元数据**（大小 / 类型 / 修改时间）
       - **代码文件意外超限**              ⇒ 「**这不像正常代码文件，建议拆分**」
         （依据：ESLint ``max-lines`` 官方建议 —— 正常代码 100–500 行 ≈ 4–25 KB）

为什么分级 · Why：「大到不能整读」**本身就是「它需要专门的访问方式」的信号**；
返回值必须带「**为什么不能整读 + 应该怎么做**」⇒ **引导**，而不是硬塞（§11.2 关键）。
框架级判据（§12.13）：**完成任务所需的内存，不应随「数据源大小」线性增长**。
因此第 ③ 层**完全不打开文件** —— 判定只用 ``stat`` 元数据 + 扩展名（零 IO），
第 ② 层按行流式读（内存 ∝ ``limit``，不 ∝ 文件大小）。

🔴 上界**不写死**在本模块：唯一真源 = ``config_loader.DEFAULT_CONFIG["tools"]["file_read"]``，
   实例层（``~/.shepherd/shared.yaml``）与 Profile 层（``profiles/<id>/profile.yaml``）均可覆盖
   （§12.1）—— 强机器放宽不必改代码；**非法值报错，不静默换数**。

P-Tools · 路径解析**统一走** ``flow.project_context.resolve_paths``（**唯一入口**，设计 §4.2 P2）：
  - 当前 Story 绑定了 Project ⇒ ``path`` 可**省略**（默认落项目主路径 primary）
  - 项目路径**别名**可用：``@flow/src/x.py`` ⇒ 解析到该别名对应的路径
  - ``path`` 在**作用域基准**之外（有 Project = 集合外；无 Project = workspace 外，§十三）
    ⇒ **照常执行**，结果里标注「⚠️ 超出项目路径范围」+ 落一条审计
    （**不硬拦** —— §P2 / §十三 核心取舍；调用层**没有任何硬拒**）
  - 未绑定 Project ⇒ 作用域基准 = ``SHEPHERD_WORKSPACE``（**历史默认值**）：基准内行为与
    改动前**逐字一致**（标注空串 ⇒ 结果逐字符不变）
"""

from __future__ import annotations

from .tool_policy import CLASS_READ, RISK_READ_ONLY, declare

import asyncio
import logging
import os
import stat as stat_module
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import config_loader as _config_loader
from ..flow import project_context
from ..paths import get_workspace_path
from .concurrency import read_file_is_concurrency_safe
from .db_query import DB_WHITELIST, db_name_for_path, is_framework_db_location

logger = logging.getLogger(__name__)

# ── 配置路径（唯一真源 = config_loader.DEFAULT_CONFIG，见其注释）─────
CONFIG_SECTION = "tools"
CONFIG_SUBSECTION = "file_read"
CONFIG_KEYS = (
    "direct_max_bytes",
    "direct_max_chars",
    "range_max_bytes",
    "range_default_limit",
    "range_max_limit",
)


@dataclass(frozen=True)
class ReadLimits:
    """三层访问分层的上界 · Tier limits for file reads.

    来源永远是配置（``config_loader``）；本模块**不得**再抄一份数字。
    """

    direct_max_bytes: int        # 第 1 层上限（字节）· tier-1 bound
    direct_max_chars: int        # 直读字符上限（对齐 Hermes 100,000）· char guard
    range_max_bytes: int         # 第 2 层上限；超过 ⇒ 拒绝整读 · tier-2 bound
    range_default_limit: int     # 区间读默认行数 · default page size
    range_max_limit: int         # 区间读单次行数上限 · page cap

    def tier(self, size_bytes: int) -> str:
        """按字节大小定层 · Classify by byte size → ``direct`` | ``range`` | ``refuse``.

        🔴 本方法是「不整读 > range_max_bytes」这条不变式的**唯一判据**：
        调用方必须在**任何** ``open`` / ``read_text`` 之前先问它。
        """
        if size_bytes > self.range_max_bytes:
            return "refuse"
        if size_bytes <= self.direct_max_bytes:
            return "direct"
        return "range"


def _builtin_limits() -> ReadLimits:
    """内置默认上界（**派生**自 ``config_loader.DEFAULT_CONFIG``，不另抄一份数字）.

    Raises:
        RuntimeError: 内置默认配置缺项 —— 代码级不变式被破坏，import 期就该炸掉。
    """
    section = _config_loader.DEFAULT_CONFIG.get(CONFIG_SECTION) or {}
    sub = section.get(CONFIG_SUBSECTION) if isinstance(section, dict) else None
    if not isinstance(sub, dict):
        raise RuntimeError(
            f"config_loader.DEFAULT_CONFIG missing [{CONFIG_SECTION}][{CONFIG_SUBSECTION}]"
        )
    missing = [k for k in CONFIG_KEYS if sub.get(k) is None]
    if missing:
        raise RuntimeError(
            f"config_loader.DEFAULT_CONFIG[{CONFIG_SECTION}][{CONFIG_SUBSECTION}] "
            f"missing keys: {missing}"
        )
    return ReadLimits(**{k: int(sub[k]) for k in CONFIG_KEYS})


#: 内置默认（= 配置体系 Layer 0）· Built-in defaults, single source of truth.
DEFAULT_READ_LIMITS: ReadLimits = _builtin_limits()


def _limits_from_config(cfg: dict) -> ReadLimits:
    """从一层配置里读上界（缺项 → 内置默认；**非法值 → 报错，不静默换数**）.

    为什么非法值要报错而不是回退默认：回退 = 用户写了个错数字却毫无察觉，
    实际生效的是**另一个数** —— 静默失败（本设计要消灭的那种错）。
    """
    section = cfg.get(CONFIG_SECTION) or {}
    sub = section.get(CONFIG_SUBSECTION) if isinstance(section, dict) else None
    if not isinstance(sub, dict):
        return DEFAULT_READ_LIMITS
    values: dict[str, int] = {}
    for key in CONFIG_KEYS:
        raw = sub.get(key)
        if raw is None:
            values[key] = getattr(DEFAULT_READ_LIMITS, key)
            continue
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise ValueError(
                f"配置非法 · invalid config: {CONFIG_SECTION}.{CONFIG_SUBSECTION}.{key}"
                f"={raw!r}（必须为正整数 · must be a positive int）"
            )
        values[key] = raw
    limits = ReadLimits(**values)
    if limits.direct_max_bytes > limits.range_max_bytes:
        raise ValueError(
            f"配置非法 · invalid config: {CONFIG_SECTION}.{CONFIG_SUBSECTION} —— "
            f"direct_max_bytes ({limits.direct_max_bytes}) > range_max_bytes "
            f"({limits.range_max_bytes})，第 1 层会越过第 2 层"
        )
    return limits


def _read_limits() -> ReadLimits:
    """当前生效上界 · Effective limits（实例层 → Profile 层；现读，不缓存）.

    Profile 层缺失（未设 ``SHEPHERD_PROFILE`` / 该 Profile 无 profile.yaml）⇒ 退回实例层。
    配置**整体读不动**（YAML 损坏等）⇒ 退回内置默认并告警 —— 但**单个非法值仍然报错**，
    因为那是「人写错了」，不能假装没看见。
    """
    try:
        cfg = _config_loader.load_instance_config()
        profile = os.environ.get("SHEPHERD_PROFILE", "")
        if profile:
            try:
                cfg = _config_loader.load_profile_config(profile)
            except Exception:  # Profile 层不可用 ⇒ 退回实例层，工具不该因此读不了文件
                pass
    except Exception as exc:  # pragma: no cover - 仅在配置整体损坏时走到
        logger.warning("read_file: 配置层读取失败，退回内置默认 · %s", exc)
        return DEFAULT_READ_LIMITS
    return _limits_from_config(cfg)


def _human_size(num_bytes: int) -> str:
    """人类可读大小 · Human-readable size."""
    for unit, div in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if num_bytes >= div:
            return f"{num_bytes / div:.1f} {unit}"
    return f"{num_bytes} B"


def _workspace_dir() -> Path:
    """Return the workspace root, creating it if necessary."""
    ws = Path(get_workspace_path())
    ws.mkdir(parents=True, exist_ok=True)
    return ws


# ── 第 1 层 · 直接读 · Tier 1 ────────────────────────────────────────
# 🔴 本模块**唯一**的 ``read_text`` 调用点。调用方必须先经 ``ReadLimits.tier()``
#    确认 ``size <= direct_max_bytes``（AST 级断言见 tests/test_read_file_tiers.py）。
def _read_direct(resolved: Path, display_path: str) -> tuple[str | None, str | None]:
    """直接读全文（改动前的写法，错误文案逐字保留）· Read whole file (unchanged path)."""
    try:
        return resolved.read_text(encoding="utf-8"), None
    except FileNotFoundError:
        return None, f"Error: file not found: {display_path}"
    except IsADirectoryError:
        return None, f"Error: path is a directory: {display_path}"
    except PermissionError:
        return None, f"Error: permission denied: {display_path}"
    except Exception as exc:
        return None, f"Error reading {display_path}: {exc}"


# ── 第 2 层 · 区间读 · Tier 2 ────────────────────────────────────────
# 🔴 本模块**唯一**的 ``open`` 调用点。**按行流式**：内存 ∝ limit，不 ∝ 文件大小（§12.13）。
def _read_range(
    resolved: Path,
    display_path: str,
    size_bytes: int,
    limits: ReadLimits,
    offset: int | None,
    limit: int | None,
) -> str:
    """区间 / 分页读，并在返回值里**告知总行数**（§11.2 第 2 层）· Range read + total lines."""
    start = 1 if offset is None else max(1, int(offset))
    want = limits.range_default_limit if limit is None else max(1, int(limit))
    page = min(want, limits.range_max_limit)
    selected: list[str] = []
    total = 0
    try:
        with resolved.open("r", encoding="utf-8", errors="replace") as handle:
            for total, line in enumerate(handle, 1):
                if start <= total < start + page:
                    selected.append(line.rstrip("\n"))
    except FileNotFoundError:
        return f"Error: file not found: {display_path}"
    except IsADirectoryError:
        return f"Error: path is a directory: {display_path}"
    except PermissionError:
        return f"Error: permission denied: {display_path}"
    except Exception as exc:
        return f"Error reading {display_path}: {exc}"

    first = start if selected else 0
    last = start + len(selected) - 1 if selected else 0
    requested = offset is not None or limit is not None
    if size_bytes > limits.direct_max_bytes:
        why = (
            f"文件 {_human_size(size_bytes)} 超过直读上限 "
            f"{_human_size(limits.direct_max_bytes)} —— 整读会把全文灌进上下文（§11.2 第 2 层）。"
        )
    elif requested:
        why = (
            f"本次**显式**给了 offset/limit ⇒ 按请求返回区间"
            f"（文件 {_human_size(size_bytes)}，本可直读）· explicit range requested."
        )
    else:
        why = (
            f"字节数在上限内，但字符数超过直读上限 {limits.direct_max_chars:,}"
            "（长行 / 多字节）⇒ 退到区间读 · char budget exceeded."
        )
    note = [
        f"📄 区间读 · range read — 共 {total:,} 行 · 本次显示 {first}–{last} 行"
        f"（{len(selected)} / {total:,}）",
        f"   为什么 · Why: {why}",
    ]
    if not selected:
        note.append(
            f"   ⚠️ offset={start} 已越过文件末尾（共 {total:,} 行）· offset past end of file"
        )
    else:
        if last < total:
            note.append(
                f"   继续读 · next: offset={last + 1} limit={page}"
                f"（单次上限 {limits.range_max_limit} 行）"
            )
        if limit is not None and int(limit) > limits.range_max_limit:
            note.append(f"   ✂️ limit 已封顶到 {limits.range_max_limit} 行 · limit capped")
    note.append(
        "   定位 · target: search_files(pattern=\"…\", path=\"…\") 直接找目标行，比逐页翻更省。"
    )
    body = "\n".join(selected)
    return f"{body}\n\n" + "\n".join(note)


# ── 第 3 层 · 拒绝整读 + 四类引导 · Tier 3 ───────────────────────────
# 判定**零 IO**：只看扩展名 + ``stat`` 元数据（对齐 §设计「二进制判定 = IO 前」的先例）。
# 🔴 本节的函数**不得**出现任何读取调用（``open`` / ``read_text`` / ``read_bytes`` / ``read``）。

#: ``.db`` 系 ⇒ 用查询，不要整读
_SQL_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3", ".db3", ".s3db", ".sl3"})
#: 逐行数据 / 日志 ⇒ 按行区间 + 过滤
_LINE_SUFFIXES = frozenset({".jsonl", ".ndjson", ".csv", ".tsv", ".log", ".sql"})
#: 二进制 / 镜像 / 打包对象（含 ``.git`` 的 pack / idx）⇒ 不读，只回元数据
_BINARY_SUFFIXES = frozenset({
    ".pack", ".idx", ".rev", ".bitmap",
    ".bin", ".so", ".o", ".a", ".dylib", ".dll", ".exe",
    ".img", ".iso", ".vmdk", ".qcow2", ".squashfs",
    ".zip", ".tar", ".gz", ".tgz", ".xz", ".bz2", ".zst", ".7z", ".whl", ".pyc", ".pyo",
    ".npy", ".npz", ".parquet", ".arrow", ".h5", ".onnx", ".gguf", ".safetensors",
    ".ckpt", ".pt", ".pkl", ".pb",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".pdf",
    ".mp3", ".wav", ".mp4", ".mov", ".avi", ".mkv",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
})
#: 代码文件「意外超限」⇒ 这不像正常代码，建议拆分
_CODE_SUFFIXES = frozenset({
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".vue", ".svelte",
    ".go", ".rs", ".java", ".kt", ".kts", ".swift", ".scala", ".rb", ".php", ".lua",
    ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".sh", ".bash", ".zsh", ".pl",
})

_KIND_TITLE = {
    "sql": "SQLite 数据库 · SQLite database",
    "lines": "逐行数据 / 日志 · line-oriented data",
    "binary": "二进制 / 镜像 / 打包对象 · binary artifact",
    "code": "代码文件（意外超限）· source file (unexpectedly oversized)",
    "generic": "类型未判定 · type not identified",
}


def _guidance_kind(suffix: str) -> str:
    """该给哪一类引导（**只看扩展名，零 IO**）· Pick a guidance kind from the extension."""
    if suffix in _SQL_SUFFIXES:
        return "sql"
    if suffix in _LINE_SUFFIXES:
        return "lines"
    if suffix in _BINARY_SUFFIXES:
        return "binary"
    if suffix in _CODE_SUFFIXES:
        return "code"
    return "generic"


def _db_next_steps(display_path: str, resolved: Path | None) -> list[str]:
    """``.db`` 的具体下一步 · Concrete next steps for a SQLite file (zero IO).

    三条分支按「这个文件在不在框架数据目录」决定（#282 defect 1）：

    ① 白名单库（``<data_dir>/<name>.db``、``$SHEPHERD_HOME/registry.db``）⇒
       **只给** ``db_query(db="<裸名>", …)``。旧文案给的是 ``db_query(db="<绝对路径>")``
       （``db_query`` 只吃裸名，照抄必被拒）＋ ``terminal: sqlite3 "<路径>"``（数据目录
       是 SelfGuard 保护目录，照抄直奔 P0 审批卡）—— 两条捷径都通向墙；
    ② 在数据目录 / 实例根下但不在白名单（``notify.db`` 等）⇒ 说明白名单边界，
       **不教直连保护目录**；
    ③ 别处的 ``.db``（项目自己的库，不受保护）⇒ 才给 ``sqlite3`` 只读查看写法。
    """
    db_name = db_name_for_path(resolved) if resolved is not None else None
    if db_name:
        return [
            f'     • db_query(db="{db_name}", sql="<只读查询：① 先列出全部表名 ② 再按条件取前 20 行>")'
            "   ← db_query 只吃白名单裸名（不接受路径），自带 SQL 只读校验与表格输出",
        ]
    if resolved is not None and is_framework_db_location(resolved):
        white = "/".join(sorted(DB_WHITELIST))
        return [
            f"     • 它在框架数据目录内，但不在 db_query 白名单（{white}）⇒ 没有只读工具入口；",
            (
                "       用 terminal 直连保护目录会被 SelfGuard 拦下（硬拒 / P0 审批卡）· "
                "not reachable via db_query, and a protected dir must not be opened from terminal"
            ),
        ]
    white = "/".join(sorted(DB_WHITELIST))
    return [
        (
            "     • 它不在框架数据目录（不是 db_query 白名单库）⇒ 只读查看结构 / 抽样："
            f'terminal: sqlite3 "{display_path}" ".tables" · '
            '".schema <表名>" · ".mode column" ".headers on"'
        ),
        f'     • 若它其实是框架库（{white}）⇒ db_query(db="<裸名>", sql="…")（只吃裸名，不接受路径）',
    ]


def _next_steps(
    kind: str,
    display_path: str,
    size_hint: str,
    resolved: Path | None = None,
) -> list[str]:
    """「应该怎么做」—— 每类的**可执行**下一步 · Concrete next steps per kind."""
    if kind == "sql":
        return [
            "  ⇒ 这是数据库文件：用「查询」，**不要读整库** · This is a database — query it, never load it:",
            *_db_next_steps(display_path, resolved),
            "     为什么 · Why: 整库进内存 = 把「数据量大」变成本次任务的内存成本（§12.13）—— "
            "正是 2026-09-16 把 738 MB DB 全文读进 Python 导致全机 OOM 的那条错。",
        ]
    if kind == "lines":
        return [
            "  ⇒ 逐行数据 / 日志：**按行区间 + 先过滤** · Line-oriented — filter first, then read a slice:",
            f"     • search_files(pattern=\"<关键词>\", path=\"{display_path}\")   ← 先定位（输出本身有上限）",
            f"     • terminal: head -n 50 \"{display_path}\" · tail -n 50 \"{display_path}\" · "
            f"grep -n \"<关键词>\" \"{display_path}\" · sed -n '1000,1050p' \"{display_path}\"",
            "     为什么 · Why: 大到不能整读时，「先过滤再看几十行」的信息量远大于硬读（§11.2）。",
        ]
    if kind == "binary":
        return [
            "  ⇒ 二进制 / 镜像 / 打包对象：**不读**，只看元数据与用途 · Do NOT read; metadata only:",
            "     • 校验 / 识别：terminal: ls -la · file · sha256sum · xxd -l 64 <路径>（只看头部 64 字节）",
            "     • 确需内容时：先明确用途（解包到临时目录 / 提取子文件），再对**解出来的小文件**用 read_file",
            "     为什么 · Why: 这类文件整读既无文本信息量，又违背「内存不随数据源大小增长」（§12.13）。",
        ]
    if kind == "code":
        return [
            "  ⇒ 这**不像正常代码文件**，建议拆分 · This does NOT look like a normal source file:",
            "     依据 · Basis: ESLint 官方 max-lines —— 建议 100–500 行（默认 300），换算 ≈ 4–25 KB；"
            f"本文件 {size_hint}，远超该范围。",
            "     • 若是生成物（bundle / minified / 自动生成）⇒ 读**生成源**，不要读产物",
            "     • 若是人工维护：search_files 定位函数 / 类，再 read_file 用 offset/limit 取区间",
            "     • 并在改完后**按职责拆分** —— 拆开的每个文件都能回到「可直读」区间。",
        ]
    return [
        "  ⇒ 类型未判定：先取元数据 + 定位，再决定怎么读 · Unknown type — locate first, then slice:",
        f"     • search_files(pattern=\"<关键词>\", path=\"{display_path}\")   ← 只取命中行",
        f"     • terminal: head -n 50 \"{display_path}\" · grep -c \"\" \"{display_path}\"（数行）· "
        "若其实是数据库 ⇒ 用 db_query",
        "     为什么 · Why: 类型不明时，「先定位、再取几十行」是唯一不随文件大小涨内存的路径（§12.13）。",
    ]


def _refuse_oversized(
    resolved: Path,
    stat_result: os.stat_result,
    limits: ReadLimits,
    display_path: str,
) -> str:
    """第 3 层 · 拒绝整读：**从不打开文件**，只回元数据 +「为什么 + 该怎么做」· Refuse + guide."""
    suffix = resolved.suffix.lower()
    kind = _guidance_kind(suffix)
    size_hint = _human_size(stat_result.st_size)
    mtime = datetime.fromtimestamp(stat_result.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    return "\n".join([
        f"🚫 拒绝整读 · Refusing full read —— {size_hint} 超过整读上限 "
        f"{_human_size(limits.range_max_bytes)}（{_KIND_TITLE[kind]}）",
        "",
        f"为什么 · Why: 整读会把 {size_hint} 全部灌进 agent 进程内存 —— "
        "框架级判据「完成任务所需的内存不应随数据源大小线性增长」（§12.13）；",
        "并且「大到不能整读」本身就是「它需要专门的访问方式」的信号（§11.2）。"
        "本次**未打开该文件**（零 IO，判定只用元数据 + 扩展名）。",
        "",
        "该怎么办 · What to do:",
        *_next_steps(kind, display_path, size_hint, resolved=resolved),
        "",
        f"元数据 · metadata: {size_hint}（{stat_result.st_size:,} 字节）· "
        f"{suffix or '无扩展名 / no extension'} · 修改时间 {mtime} · {display_path}",
    ])


def _resolve_read_path(path: str, workspace: str):
    """线程池 wrapper：直接调用统一入口 ``project_context.resolve_paths``.

    保留 asyncio.to_thread 的 offload，同时让 AST 结构断言能看到调用点
    （tests/test_project_tools.py::test_all_path_tools_call_the_single_entry）。
    """
    return project_context.resolve_paths(path, tool="read_file", anchor=workspace)


async def _handler(
    path: str = "",
    offset: int | None = None,
    limit: int | None = None,
) -> str:
    """Read the file at *path* and return its content (三层访问分层).

    Args:
        path: 文件路径。省略 ⇒ 落项目主路径（无 Project 时 = workspace 根，与改动前一致）。
        offset: 起始行（1 起，省略 ⇒ 1）· 1-indexed first line.
        limit: 读取行数（省略 ⇒ ``range_default_limit``）· Lines to read.
    """
    # 阻塞段（配置/路径解析/文件 IO）走 asyncio.to_thread：本工具声明了
    # ``is_concurrency_safe``，并行组里必须真的重叠 —— 在事件循环里同步读文件是
    # 「假并发」（docs/design/tool-call-scheduling.md）。
    ws = await asyncio.to_thread(_workspace_dir)
    res = await asyncio.to_thread(_resolve_read_path, path, str(ws))
    # §十三 作用域统一（裁定 2026-09-17）：**调用层不再有任何硬拒**。
    # 越界（有 Project：不在项目路径集合内；无 Project：在 workspace 之外）一律
    # 「允许 + 标注 + 审计」—— 标注由下面**每个出口**的 annotate() 追加（失败路径同样带）。
    # 依据：§P5「不做路径硬沙箱」+ §十三「统一为一种行为：不再硬拒」——
    # 硬拒会把「干不了活」修进来（这正是 agent 绕道 terminal 读文件的直接成因）。
    resolved = Path(res.target)
    # 错误路径同样带上标注：基准内未绑定时标注是空串（结果逐字符不变），
    # 而「未知别名 / 越界」的**引导**必须能到达模型 —— 失败路径尤其需要。
    # ① 先取元数据（stat）—— 判定属于哪一层，**本身不打开文件**
    try:
        stat_result = await asyncio.to_thread(lambda: resolved.stat())
    except FileNotFoundError:
        return project_context.annotate(f"Error: file not found: {path}", res)
    except PermissionError:
        return project_context.annotate(f"Error: permission denied: {path}", res)
    except OSError as exc:
        return project_context.annotate(f"Error reading {path}: {exc}", res)
    if stat_module.S_ISDIR(stat_result.st_mode):
        return project_context.annotate(f"Error: path is a directory: {path}", res)

    # ② 按大小分派（上界来自配置，不写死）
    limits = await asyncio.to_thread(_read_limits)
    tier = limits.tier(stat_result.st_size)
    explicit_range = offset is not None or limit is not None
    if tier == "refuse":
        # 🔴 第 3 层：绝不打开文件
        content = _refuse_oversized(resolved, stat_result, limits, path)
    elif tier == "direct" and not explicit_range:
        text, err = await asyncio.to_thread(lambda: _read_direct(resolved, path))
        if err is not None:
            content = err
        elif text is not None and len(text) <= limits.direct_max_chars:
            content = text                     # ← 与改动前**逐字一致**（正向对照）
        else:
            # 字节在上限内、字符超限（长行 / 多字节）⇒ 退到第 2 层区间读
            content = await asyncio.to_thread(
                lambda: _read_range(
                    resolved, path, stat_result.st_size, limits, offset, limit
                )
            )
    else:
        content = await asyncio.to_thread(
            lambda: _read_range(resolved, path, stat_result.st_size, limits, offset, limit)
        )
    return project_context.annotate(content, res)


read_file: dict[str, Any] = {
    "name": "read_file",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 只读：汇总回合里可读、免审批。风险 = 只读（无副作用 ⇒ 直接执行）。
    "policy": declare(
        tool="read_file",
        sole={"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
    ),
    "description": (
        "Use this instead of cat/head/tail in terminal. "
        "Read the contents of a file in the workspace. "
        "Returns the file content as a string, or an error message. "
        "三层访问分层 · Three-tier access: "
        "① ≤100 KB is returned in full (unchanged); "
        "② 100 KB–5 MB is read as a RANGE (pass offset/limit) and the total line count is reported; "
        "③ >5 MB is REFUSED — the tool never loads it, and returns metadata plus concrete "
        "guidance instead (use db_query for .db, grep/head/tail/sed for .jsonl/.csv/.log, "
        "metadata only for binaries, split the file for oversized source code). "
        "Bounds come from config (tools.file_read.*), not from hard-coded numbers. "
        "项目上下文 · Project context: when the current Story is bound to a Project, "
        "`path` may be omitted (defaults to the project's primary path) and aliases "
        "`@<name>/...` resolve to that project path. Paths outside the project path set "
        "are still read, and marked「⚠️ 超出项目路径范围」as a note. "
        "Without a Project the workspace (SHEPHERD_WORKSPACE) is the scope baseline: "
        "paths outside it are still read too (nothing is refused by scope, it is only "
        "marked) — use this instead of `cat` in terminal even for files outside the workspace."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "Path to the file, relative to the workspace directory "
                    "(or to the project primary path when a Project is bound). "
                    "可省略 ⇒ 项目主路径。支持别名 @<name>/路径。"
                ),
            },
            "offset": {
                "type": "integer",
                "description": (
                    "起始行 · 1-indexed first line (optional, default 1). "
                    "用于 100 KB–5 MB 的区间读；给了 offset/limit 即走区间读。"
                ),
            },
            "limit": {
                "type": "integer",
                "description": (
                    "读取行数 · Number of lines to read (optional, default 500; capped at 2000). "
                    "区间读的返回值会告知**总行数**，便于继续翻页。"
                ),
            },
        },
    },
    "handler": _handler,
    # 并发安全分类器（可选声明 · docs/design/tool-call-scheduling.md）
    "is_concurrency_safe": read_file_is_concurrency_safe,
}
