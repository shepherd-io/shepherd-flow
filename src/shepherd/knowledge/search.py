"""项目知识库检索 · Project KB search — ripgrep 全文检索与入口加载.

设计依据 · Design: ``docs/design/project-kb-search.md``
上游 · Upstream: ``knowledge/scaffold.py``（布局与文件约定）、
``flow/project_store.py``（``project_kb.repo_path`` 是唯一的库位置来源）

检索协议（固定顺序，先便宜后昂贵 · cheap-first protocol）:

  1. :func:`load_project_md` —— 入口 MOC。**硬上限 2000 token**，超限**拒绝加载**
     并给出告警文案（入口膨胀说明该拆到 ``decisions/`` / ``pitfalls/``）；
  2. :func:`load_facts` —— ``facts.yaml`` 解析成结构化事实（仓库 / 服务 / 端口 / 库）；
  3. :func:`search_project` —— 上面两步仍答不了才全文检索；每命中都带
     ``path`` + ``line``（**引用必须带路径**，不许给「某处提到过」这种无法回溯的答案）；
  4. :func:`project_context` —— 一次跑完 1→2→3，并顺 Markdown 链接给出 ``next_reads``，
     调用方据此打开原文。

一期只用 ripgrep（**不引入** embedding / 向量库 / FTS5）::

    rg --json --no-config --fixed-strings -e <query> [-g <glob>]… .

三条不变量（落在代码里，不靠调用方自觉）:

  * **形状一致**：``rg`` 缺失 / 执行时消失 ⇒ 降级为 Python 逐文件扫描，命中字段
    与 ripgrep 路径**完全相同**（``{path, line, snippet, updated_at}``），调用方无需分支；
  * **超时返回空**：检索有 2 秒墙钟上限（``TIMEOUT_S``），超时给空列表而不是半截结果
    —— 半截结果会被当成「只有这些」；
  * **只读**：本模块不写知识库、不建目录、不碰 ``project_kb`` 绑定。

边界（**不做** · Out of scope）:

  * 不做语义检索（向量 / 重排）——一期明确只做字面全文检索；
  * 不做 inbox 提交与整理（``knowledge/inbox.py`` / ``curator.py``）；
  * 不判断「查到了就算答案」——命中是线索，引用要指回原文。
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from ..flow import project_store
from ..locales import LocaleManager

# ── 常量 · Constants ────────────────────────────────────────────────

#: 知识库入口 MOC · Entry MOC.
PROJECT_MD_NAME = "PROJECT.md"
#: 机器事实 · Machine-readable facts.
FACTS_NAME = "facts.yaml"

#: ``PROJECT.md`` 的硬上限（token）· Hard cap for the entry MOC.
PROJECT_MD_MAX_TOKENS = 2000
#: 检索墙钟上限（秒）· Wall-clock cap for one search.
TIMEOUT_S = 2.0
DEFAULT_MAX_RESULTS = 20
DEFAULT_CONTEXT = 2
#: 单文件读取上限（字节）—— 超过它按「不是知识笔记」跳过，避免把二进制大文件读进内存。
MAX_FILE_BYTES = 2 * 1024 * 1024
#: 扫描/遍历时整目录跳过（点目录同样跳过：``.git`` 是历史，``.obsidian`` 是本机状态）。
SKIP_DIR_NAMES = frozenset({"__pycache__", "node_modules"})
#: ``facts.yaml`` 的列表型分区（每条事实一个映射）。
FACT_LIST_SECTIONS = ("repos", "services", "ports", "databases")
#: 顺链接读原文的条数上限 · Cap for ``next_reads``.
MAX_NEXT_READS = 10

#: 中日韩字符区间（一个字符 ≈ 一个 token；无分词器依赖的保守估算）。
_CJK_RANGES = (
    (0x3040, 0x30FF),  # 平假名 / 片假名
    (0x3400, 0x4DBF),  # CJK 扩展 A
    (0x4E00, 0x9FFF),  # CJK 基本区
    (0xAC00, 0xD7AF),  # 谚文音节
    (0xF900, 0xFAFF),  # CJK 兼容表意
)

#: Markdown 行内链接：``[标题](目标)`` / ``![图](目标)``。
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)")


class KnowledgeError(RuntimeError):
    """知识库读取/检索失败（库不存在 / 入口缺失 / YAML 非法 / rg 报错 …）."""


class ProjectMdTooLarge(KnowledgeError):
    """``PROJECT.md`` 超过硬上限 —— **拒绝加载**（超限入口会把上下文挤爆）."""


@dataclass(frozen=True)
class ProjectDoc:
    """加载成功的入口 MOC · Loaded entry MOC."""

    path: str  # 相对知识库根（引用形态 ``PROJECT.md``）
    text: str
    tokens: int

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "text": self.text, "tokens": self.tokens}


# ── 路径解析 · Root resolution ──────────────────────────────────────

def resolve_kb_root(
    *, root: str | os.PathLike[str] | None = None, project_id: str | None = None
) -> Path:
    """定位知识库根目录（绝对路径）.

    优先级：显式 ``root`` > ``project_kb.repo_path``（按 ``project_id``）。
    两者都没有 ⇒ 报错（**不猜**当前项目：猜错会把别人的库当成本项目的知识）。

    Raises:
        KnowledgeError: 两个入参都没给 / 项目未建库 / 目录不存在。
    """
    if root is None and not project_id:
        raise KnowledgeError("必须给出知识库根目录（root）或项目 id（project_id）")
    if root is not None:
        target = Path(os.path.expanduser(str(root))).resolve()
    else:
        assert project_id is not None
        pid = project_id.strip()
        kb = project_store.get_kb(pid) if pid else None
        if kb is None or not kb.repo_path:
            raise KnowledgeError(LocaleManager().t("knowledge.search_missing_kb"))
        target = Path(os.path.expanduser(kb.repo_path)).resolve()
    if not target.is_dir():
        raise KnowledgeError(f"知识库目录不存在: {target}")
    return target


def estimate_tokens(text: str) -> int:
    """估算 token 数（无分词器依赖 · tokenizer-free estimate）.

    口径：中日韩字符每个 ≈ 1 token，其余字符每 4 个 ≈ 1 token，空白不计。
    对中英混排略偏保守（偏高），用作**硬上限判据**时宁可早拒。

    Args:
        text: 待估算文本。

    Returns:
        估算 token 数（空文本 ⇒ 0）。
    """
    cjk = 0
    other = 0
    for char in text:
        code = ord(char)
        if any(low <= code <= high for low, high in _CJK_RANGES):
            cjk += 1
        elif not char.isspace():
            other += 1
    return cjk + (other + 3) // 4


# ── 入口加载 · Entry loading ────────────────────────────────────────

def load_project_md(
    *,
    root: str | os.PathLike[str] | None = None,
    project_id: str | None = None,
    locale: str | None = None,
) -> ProjectDoc:
    """加载 ``PROJECT.md``（**硬上限 2000 token**）.

    Args:
        root: 知识库根目录（测试/工具层直接给路径）。
        project_id: 项目 id（走 ``project_kb`` 绑定定位）。
        locale: 告警文案语言（``zh`` / ``en``）；``None`` 走环境默认。

    Returns:
        :class:`ProjectDoc`（``tokens`` 是估算值，供调用方展示预算）。

    Raises:
        ProjectMdTooLarge: 估算 token 超上限 ⇒ **不返回半截文本**。
        KnowledgeError: 库不存在 / 入口文件缺失 / 读不了。
    """
    kb_root = resolve_kb_root(root=root, project_id=project_id)
    path = kb_root / PROJECT_MD_NAME
    if not path.is_file():
        raise KnowledgeError(f"知识库缺少入口文件: {PROJECT_MD_NAME}（{kb_root}）")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise KnowledgeError(f"读不了 {PROJECT_MD_NAME}: {exc}") from exc
    tokens = estimate_tokens(text)
    if tokens > PROJECT_MD_MAX_TOKENS:
        raise ProjectMdTooLarge(
            LocaleManager(locale).t(
                "knowledge.project_md_too_large",
                tokens=tokens,
                limit=PROJECT_MD_MAX_TOKENS,
            )
        )
    return ProjectDoc(path=PROJECT_MD_NAME, text=text, tokens=tokens)


def load_facts(
    *,
    root: str | os.PathLike[str] | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """解析 ``facts.yaml`` 为结构化事实 · Parse machine-readable facts.

    形状::

        {"project": {"id": ..., "name": ...},
         "repos": [ {...}, ...], "services": [...], "ports": [...], "databases": [...]}

    未知顶层分区原样保留（事实表会长新分区，不因此拒绝加载）。

    Raises:
        KnowledgeError: 文件缺失 / YAML 非法 / 顶层或分区形状不对（**不静默兜底**：
            形状错了就是错了，猜一个空列表等于把「没验过」当成「没有」）。
    """
    kb_root = resolve_kb_root(root=root, project_id=project_id)
    path = kb_root / FACTS_NAME
    if not path.is_file():
        raise KnowledgeError(f"知识库缺少事实文件: {FACTS_NAME}（{kb_root}）")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise KnowledgeError(f"读不了 {FACTS_NAME}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise KnowledgeError(f"{FACTS_NAME} 不是合法 YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise KnowledgeError(f"{FACTS_NAME} 顶层必须是映射（key: value）")

    project = raw.get("project") or {}
    if not isinstance(project, dict):
        raise KnowledgeError(f"{FACTS_NAME} 的 project 必须是映射")
    facts: dict[str, Any] = dict(raw)
    facts["project"] = {
        **project,
        "id": str(project.get("id", "") or "").strip(),
        "name": str(project.get("name", "") or "").strip(),
    }
    for section in FACT_LIST_SECTIONS:
        entries = raw.get(section) or []
        if not isinstance(entries, list):
            raise KnowledgeError(f"{FACTS_NAME} 的 {section} 必须是列表")
        normalized: list[dict[str, Any]] = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise KnowledgeError(
                    f"{FACTS_NAME} 的 {section}[{index}] 必须是映射（key: value）"
                )
            normalized.append(dict(entry))
        facts[section] = normalized
    return facts


# ── 检索 · Search ──────────────────────────────────────────────────

def search_project(
    query: str,
    path_glob: str | Sequence[str] | None = None,
    max_results: int = DEFAULT_MAX_RESULTS,
    context: int = DEFAULT_CONTEXT,
    *,
    root: str | os.PathLike[str] | None = None,
    project_id: str | None = None,
    timeout: float = TIMEOUT_S,
) -> list[dict[str, Any]]:
    """全文检索知识库 · Full-text search over one project knowledge base.

    Args:
        query: **字面**检索词（不做正则解释；中文两字词照常命中）。
        path_glob: 只搜匹配的路径（``"decisions/*.md"`` / ``["*.md", "*.yaml"]``）。
        max_results: 结果条数上限（至少 1）。
        context: 每条命中上下各带几行（0 = 只要匹配行）。
        root: 知识库根目录。
        project_id: 项目 id（与 ``root`` 二选一，走 ``project_kb`` 绑定）。
        timeout: 墙钟上限（秒），默认 :data:`TIMEOUT_S`。

    Returns:
        命中列表，按 ``(path, line)`` 排序，每条恰好四个键::

            {"path": "decisions/x.md",   # 相对知识库根（引用形态 ``path:line``）
             "line": 42,                 # 1 起算
             "snippet": "…命中行上下文…",
             "updated_at": "2026-12-05T05:30:00+00:00"}   # 文件 mtime（UTC）

        **超时 / 无命中都返回空列表**（超时不返回半截结果）。

    Raises:
        KnowledgeError: 检索词为空 / 库不存在 / ``rg`` 报错（无任何命中时）。
    """
    text = (query or "").strip()
    if not text:
        raise KnowledgeError("检索词不能为空")
    kb_root = resolve_kb_root(root=root, project_id=project_id)
    globs = _normalize_globs(path_glob)
    limit = max(1, int(max_results))
    context_lines = max(0, int(context))

    rg_binary = _rg_binary()
    hits = (
        _rg_search(rg_binary, kb_root, text, globs, context_lines, timeout)
        if rg_binary
        else None
    )
    if hits is None:  # rg 缺失（或调用瞬间消失）⇒ 降级扫描，形状与 rg 路径一致
        hits = _python_scan(kb_root, text, globs, context_lines, limit)
    hits.sort(key=lambda hit: (hit["path"], hit["line"]))
    return hits[:limit]


def project_context(
    query: str,
    path_glob: str | Sequence[str] | None = None,
    max_results: int = DEFAULT_MAX_RESULTS,
    context: int = DEFAULT_CONTEXT,
    *,
    root: str | os.PathLike[str] | None = None,
    project_id: str | None = None,
    timeout: float = TIMEOUT_S,
) -> dict[str, Any]:
    """按检索协议一次取齐上下文 · Run the whole cheap-first protocol.

    顺序固定：``PROJECT.md`` → ``facts.yaml`` → 全文检索 → 顺链接列出待读原文。
    入口缺失 / 超限**不阻断检索**（降级为空 + 告警），因为「入口坏了」恰恰是最需要
    检索证据的时候。

    Returns:
        ``{"root", "project_md", "facts", "hits", "next_reads", "warnings"}`` ——
        ``project_md`` / ``facts`` 失败时为 ``None``，原因进 ``warnings``。
    """
    kb_root = resolve_kb_root(root=root, project_id=project_id)
    warnings: list[str] = []

    doc: ProjectDoc | None
    try:
        doc = load_project_md(root=kb_root)
    except KnowledgeError as exc:  # ProjectMdTooLarge 也是 KnowledgeError
        doc = None
        warnings.append(str(exc))

    facts: dict[str, Any] | None
    try:
        facts = load_facts(root=kb_root)
    except KnowledgeError as exc:
        facts = None
        warnings.append(str(exc))

    hits = search_project(
        query, path_glob, max_results, context, root=kb_root, timeout=timeout
    )
    return {
        "root": str(kb_root),
        "project_md": doc.as_dict() if doc is not None else None,
        "facts": facts,
        "hits": hits,
        "next_reads": _linked_paths(kb_root, doc, hits),
        "warnings": warnings,
    }


# ── ripgrep 路径 · ripgrep path ────────────────────────────────────

def _rg_binary() -> str | None:
    """找 ``rg``（测试可 monkeypatch 本函数模拟「未安装」）."""
    return shutil.which("rg")


def _rg_search(
    rg_binary: str,
    root: Path,
    query: str,
    globs: tuple[str, ...],
    context: int,
    timeout: float,
) -> list[dict[str, Any]] | None:
    """用 ``rg --json`` 检索；``None`` = 二进制不可用，调用方应降级.

    ``rg`` 的退出码：0 = 有命中、1 = 无命中、2 = 出错。出错但已有命中时**保留命中**
    （部分结果仍可引用）；一条都没有才抛 :class:`KnowledgeError`。
    """
    command = [rg_binary, "--json", "--no-config", "--fixed-strings", "-e", query]
    for pattern in globs:
        command.extend(["-g", pattern])
    command.extend(["--", "."])
    try:
        proc = subprocess.run(
            command,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, PermissionError):
        return None
    except subprocess.TimeoutExpired:
        return []  # 超时给空列表：半截结果会被误读成「只有这些」
    except OSError as exc:  # 其他执行失败（EMFILE 等）：降级扫描比 500 更好
        _ = exc
        return None

    matches: list[tuple[str, int, str]] = []
    seen: set[tuple[str, int]] = set()
    for raw in proc.stdout.splitlines():
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:  # 非 JSON 行（理论上不会有）直接跳过
            continue
        if not isinstance(event, dict) or event.get("type") != "match":
            continue
        data = event.get("data") or {}
        raw_path = (data.get("path") or {}).get("text")
        line_number = data.get("line_number")
        line_text = (data.get("lines") or {}).get("text", "")
        if not raw_path or not isinstance(line_number, int):
            continue
        relative = _relative_posix(raw_path, root)
        key = (relative, line_number)
        if key in seen:  # 同一行多次命中（多次匹配共用一个 match 事件）只记一次
            continue
        seen.add(key)
        matches.append((relative, line_number, line_text.rstrip("\n")))
    if proc.returncode >= 2 and not matches:
        detail = (proc.stderr or "").strip().splitlines()
        raise KnowledgeError(f"rg 检索失败（{proc.returncode}）: {detail[0] if detail else '无输出'}")
    return _materialize(root, matches, context)


# ── Python 降级扫描 · Fallback scan ────────────────────────────────

def _python_scan(
    root: Path,
    query: str,
    globs: tuple[str, ...],
    context: int,
    max_results: int,
) -> list[dict[str, Any]]:
    """``rg`` 不可用时的降级扫描：逐文件逐行字面匹配，字段与 rg 路径一致."""
    matches: list[tuple[str, int, str]] = []
    for path, relative in _iter_files(root):
        if globs and not any(fnmatch.fnmatch(relative, pattern) for pattern in globs):
            continue
        lines = _read_lines(path)
        if lines is None:
            continue
        for index, line in enumerate(lines, 1):
            if query in line:
                matches.append((relative, index, line))
                if len(matches) >= max_results:
                    return _materialize(root, matches, context)
    return _materialize(root, matches, context)


def _iter_files(root: Path):
    """遍历知识库里的可读文本文件（跳过点目录 / 依赖目录 / 超大文件）."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name for name in dirnames if not name.startswith(".") and name not in SKIP_DIR_NAMES
        )
        base = Path(dirpath)
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            path = base / name
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            yield path, path.relative_to(root).as_posix()


def _read_lines(path: Path) -> list[str] | None:
    """读成行列表；二进制 / 读不了 ⇒ ``None``（不是笔记，别拿它当知识）."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:8192]:
        return None
    return data.decode("utf-8", errors="replace").splitlines()


# ── 命中整形 · Hit shaping ─────────────────────────────────────────

def _materialize(
    root: Path, matches: list[tuple[str, int, str]], context: int
) -> list[dict[str, Any]]:
    """把 (path, line, 匹配行) 补成 ``{path, line, snippet, updated_at}``."""
    cache: dict[str, list[str] | None] = {}
    hits: list[dict[str, Any]] = []
    for relative, line_number, matched_text in matches:
        snippet = matched_text
        if context:
            if relative not in cache:
                cache[relative] = _read_lines(root / relative)
            lines = cache[relative]
            if lines:
                snippet = _snippet(lines, line_number, context)
        hits.append(
            {
                "path": relative,
                "line": line_number,
                "snippet": snippet,
                "updated_at": _updated_at(root / relative),
            }
        )
    return hits


def _snippet(lines: list[str], line_number: int, context: int) -> str:
    """匹配行 + 上下各 ``context`` 行（越界自动夹取）."""
    start = max(0, line_number - 1 - context)
    end = min(len(lines), line_number + context)
    return "\n".join(lines[start:end])


def _updated_at(path: Path) -> str:
    """文件 mtime（UTC / ISO 8601 秒精度）；读不到 ⇒ 空串（引用仍成立，只是不知新旧）."""
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return ""
    return datetime.fromtimestamp(stamp, tz=UTC).isoformat(timespec="seconds")


def _relative_posix(raw_path: str, root: Path) -> str:
    """rg 的 ``./a/b.md`` 归一成相对知识库根的 posix 路径."""
    candidate = Path(raw_path)
    if candidate.is_absolute():
        try:
            candidate = candidate.relative_to(root)
        except ValueError:  # 库外路径（软链等）：只留文件名，别把绝对路径当引用
            candidate = Path(candidate.name)
    parts = [part for part in candidate.parts if part not in (".", "")]
    return Path(*parts).as_posix() if parts else candidate.as_posix()


def _normalize_globs(path_glob: str | Sequence[str] | None) -> tuple[str, ...]:
    """路径过滤统一成元组（单串 / 序列都接受；空项丢弃）."""
    if path_glob is None:
        return ()
    if isinstance(path_glob, str):
        return (path_glob,) if path_glob.strip() else ()
    return tuple(str(pattern) for pattern in path_glob if str(pattern).strip())


# ── 顺链接读原文 · Follow links ────────────────────────────────────

def _linked_paths(
    root: Path, doc: ProjectDoc | None, hits: list[dict[str, Any]]
) -> list[str]:
    """从入口与命中文件里抽出**库内**的相对链接，作为下一步要打开的原文.

    Markdown 链接按「相对来源文件所在目录」解析；``http(s)`` / 纯锚点 / 库外路径一律忽略
    （外部链接不该被当成项目知识引用）。命中文件本身不再重复列出。
    """
    sources: list[tuple[str, str]] = []
    if doc is not None:
        sources.append((doc.path, doc.text))
    already = {hit["path"] for hit in hits}
    for hit in hits:
        if hit["path"] in {path for path, _ in sources}:
            continue
        text = _read_text(root / hit["path"])
        if text is not None:
            sources.append((hit["path"], text))

    found: list[str] = []
    seen = set(already)
    for source, text in sources:
        base = (root / source).parent
        for target in _MD_LINK_RE.findall(text):
            link = target.split("#", 1)[0].strip()
            if not link or link.startswith(("http://", "https://", "mailto:", "/")):
                continue
            candidate = (base / link).resolve()
            if candidate != root and root not in candidate.parents:
                continue
            if not candidate.is_file():
                continue
            relative = candidate.relative_to(root).as_posix()
            if relative in seen:
                continue
            seen.add(relative)
            found.append(relative)
            if len(found) >= MAX_NEXT_READS:
                return found
    return found


def _read_text(path: Path) -> str | None:
    """读文本（二进制 / 读不了 ⇒ ``None``）."""
    lines = _read_lines(path)
    return None if lines is None else "\n".join(lines)
