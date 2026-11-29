"""把**长方案 Markdown** 安全落盘到一个**固定文档根目录** · Sandboxed Markdown writer.

## 为什么单独一个工具（而不是开放 ``write_file``）

某个职责（策划）需要「把 GDD 写成文件」，但**不需要**通用写盘能力：通用
``write_file`` 的作用域是 workspace / 项目路径，配上 ``terminal`` 就等于把整个
文件系统交出去。这个工具的答案是把能力收窄成一条**单向、单格式、单根目录**的
通道：

  - 只写 ``.md`` / ``.markdown``（GDD 是文档，不是代码、不是配置）
  - 只写 ``SHEPHERD_DOC_ROOT``（**必须显式配置**；不内置任何部署路径）**及其子目录**
  - 路径判定基于**结构化 ``path`` 参数**（不解析 shell 文本、不调子进程）
  - 写入用「同目录临时文件 + ``os.replace``」⇒ 读者永远看不到半截文件

## 守卫顺序（每一步都**明确拒绝**，绝不静默改写到别处）

  ① 根目录存在且是目录 —— 配置错（改名 / 拼错）⇒ 报错而不是凭空造一棵树
  ② ``path`` 非空、不含 NUL、不含 ``..``（**出现即拒**，不做「规整后仍然合法」的让步）
  ③ ``path`` 必须是根内相对路径，或根内的绝对路径（绝对路径越界 = 拒）
  ④ 根 → 叶子的**每一级都不允许是符号链接**（symlink 逃逸 / 借 symlink 落盘都拒）
  ⑤ ``resolve()`` 之后仍须在根内（防「看起来在根内、实际指到根外」）
  ⑥ 后缀 ∈ {``.md``, ``.markdown``}
  ⑦ 已存在的目标：必须是**普通文件**（目录 / FIFO / 设备一律拒）；允许覆盖（GDD 会迭代）
  ⑧ 内容非空（``strip()`` 之后），且 ≤ :data:`MAX_CONTENT_BYTES`
     —— 一次「空内容覆盖」就能把一份长方案清零，宁可报错让人显式确认

设计边界（与 ``write_file`` 的取舍）：**不**复用 ``write_file._handler`` ——
那条路径的作用域语义是「越界照常写 + 标注 + 审计」，本工具要求的是「越界即拒」，
两者正好相反，合并只会让两边的失败方向互相污染。
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path
from typing import Any

from .tool_policy import CLASS_EXECUTE, RISK_SAFE_WRITE, declare

#: 文档根目录环境变量（**必须显式配置**；不内置部署路径）
DOC_ROOT_ENV = "SHEPHERD_DOC_ROOT"

#: 只允许的 Markdown 后缀 · Allowed suffixes
ALLOWED_SUFFIXES: tuple[str, ...] = (".md", ".markdown")

#: 内容上限 2 MiB · Content cap（超限明确报错，不截断、不静默）
MAX_CONTENT_BYTES = 2 * 1024 * 1024

#: 临时文件前缀（同目录落地 ⇒ ``os.replace`` 是同文件系统的原子操作）
_TMP_PREFIX = ".write_doc-"
_TMP_SUFFIX = ".tmp"


def doc_root() -> Path | None:
    """当前生效的文档根目录（未展开 symlink）· Effective doc root.

    Returns:
        配置了 ``SHEPHERD_DOC_ROOT`` ⇒ 对应路径；
        未配置 ⇒ ``None``（调用方必须**明确拒绝**，不得回落到任意目录）。
    """
    raw = (os.environ.get(DOC_ROOT_ENV) or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def _refuse(reason: str, *, path: str, root: Path | None) -> str:
    """统一的拒绝文案（中英双语 + 现场）· Bilingual refusal with the actual paths."""
    root_text = str(root) if root is not None else f"(未配置 {DOC_ROOT_ENV})"
    return (
        f"⛔ 拒绝写入 · Refused: {reason}\n"
        f"   目标 · target: {path or '(empty)'}\n"
        f"   文档根目录 · doc root: {root_text}"
    )


def _first_symlink(root: Path, rel: Path) -> Path | None:
    """根 → 叶子的第一处符号链接（没有 ⇒ ``None``）· First symlink under the root."""
    cur = root
    for part in rel.parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                return cur
        except OSError:  # pragma: no cover - 权限异常按「不可判定」处理，交给后续检查
            return cur
    return None


def _resolve_target(raw_path: str) -> tuple[Path | None, Path | None, str]:
    """解析并守卫目标路径 · Resolve + guard the target path.

    Returns:
        ``(target, root, "")`` —— 通过守卫的**已 resolve 的**绝对目标；
        ``(None, root, reason)`` —— 被拒，``reason`` 是拒绝原因。
    """
    root = doc_root()
    if root is None:
        return None, None, (
            f"{DOC_ROOT_ENV} 未配置，拒绝回落到任意目录 · "
            f"{DOC_ROOT_ENV} is not configured; refusing to fall back"
        )
    if not root.exists() or not root.is_dir():
        return None, root, (
            "文档根目录不存在或不是目录 · doc root is missing or not a directory"
            f"（{DOC_ROOT_ENV}={root}）"
        )
    root_resolved = root.resolve(strict=True)

    path = str(raw_path or "").strip()
    if not path:
        return None, root_resolved, "path 不能为空 · path must not be empty"
    if "\x00" in path:
        return None, root_resolved, "path 含 NUL 字符 · path contains a NUL byte"

    candidate = Path(path)
    if ".." in candidate.parts:
        return None, root_resolved, "path 不允许包含 `..` · `..` is not allowed in path"

    if not candidate.is_absolute():
        candidate = root_resolved / candidate

    # 相对根目录（用于 symlink 逐级检查）；两种基准都试，兼容「根自身是 symlink」
    rel: Path | None = None
    for base in (root_resolved, root):
        try:
            rel = candidate.relative_to(base)
            break
        except ValueError:
            continue
    if rel is None:
        return None, root_resolved, "目标不在文档根目录内 · target is outside the doc root"

    link = _first_symlink(root_resolved, rel)
    if link is not None:
        return None, root_resolved, (
            f"路径上存在符号链接，拒绝经由 symlink 落盘 · symlink in path: {link}"
        )

    try:
        target = candidate.resolve(strict=False)
    except OSError as exc:
        return None, root_resolved, f"路径解析失败 · cannot resolve path: {exc}"

    if not target.is_relative_to(root_resolved):
        return None, root_resolved, (
            "解析后目标落在文档根目录之外 · resolved target escapes the doc root"
        )
    if target == root_resolved:
        return None, root_resolved, "目标就是文档根目录本身 · target is the doc root itself"

    if target.suffix.lower() not in ALLOWED_SUFFIXES:
        return None, root_resolved, (
            f"只允许写 {', '.join(ALLOWED_SUFFIXES)} 文件 · only markdown files are allowed"
            f"（得到 · got: {target.suffix or 'no suffix'}）"
        )

    if target.exists():
        if target.is_dir():
            return None, root_resolved, "目标是一个目录 · target is an existing directory"
        try:
            mode = target.lstat().st_mode
        except OSError as exc:  # pragma: no cover - 竞态：文件刚被删
            return None, root_resolved, f"无法读取目标属性 · cannot stat target: {exc}"

        if not stat.S_ISREG(mode):
            return None, root_resolved, (
                f"目标不是普通文件 · target is not a regular file (mode={oct(mode)})"
            )

    return target, root_resolved, ""


def _atomic_write(target: Path, data: bytes, root: Path) -> None:
    """同目录临时文件 + ``os.replace`` 原子落地 · Atomic replace inside the same dir."""
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)

    # mkdir 之后复查一遍（防 mkdir 期间目录被换成 symlink）
    root_resolved = root.resolve(strict=True)
    rel = target.relative_to(root_resolved)
    link = _first_symlink(root_resolved, rel)
    if link is not None:
        raise PermissionError(f"symlink in path after mkdir: {link}")

    try:
        mode = target.stat().st_mode & 0o777
    except OSError:
        mode = 0o644

    fd, tmp_name = tempfile.mkstemp(
        dir=str(parent), prefix=_TMP_PREFIX, suffix=_TMP_SUFFIX
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        # 落盘前的最后一次「目标不是 symlink / 不是目录」检查（TOCTOU 收窄）
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise PermissionError(f"target changed into a symlink/non-file: {target}")
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):  # 失败路径不留垃圾文件
            try:
                os.unlink(tmp_name)
            except OSError:  # pragma: no cover
                pass


async def _handler(path: str = "", content: str = "") -> str:
    """把 *content* 写进文档根目录下的 *path*。

    Args:
        path: 相对文档根目录的路径（也可给根内绝对路径）；后缀必须是 ``.md`` / ``.markdown``。
        content: 要写入的 Markdown 文本（UTF-8，≤ 2 MiB）。

    Returns:
        中英双语状态（成功 = 相对路径 + 字节数；失败 = 明确拒绝原因）。
    """
    if not isinstance(content, str):
        root = doc_root()
        return _refuse(
            f"content 必须是字符串 · content must be a string"
            f"（得到 · got: {type(content).__name__}）",
            path=str(path or ""),
            root=root,
        )

    data = content.encode("utf-8")
    if not data.strip():
        return _refuse(
            "内容为空（或只有空白），拒绝用空内容覆盖文档 · refusing to overwrite with empty content",
            path=str(path or ""),
            root=doc_root(),
        )
    if len(data) > MAX_CONTENT_BYTES:
        return _refuse(
            f"内容超过上限 · content exceeds the cap "
            f"({len(data)} bytes > {MAX_CONTENT_BYTES} bytes)",
            path=str(path or ""),
            root=doc_root(),
        )

    target, root, reason = _resolve_target(path)
    if target is None or root is None:
        return _refuse(reason, path=str(path or ""), root=root)

    try:
        _atomic_write(target, data, root)
    except PermissionError as exc:
        return _refuse(
            f"写入被拒绝 · write refused: {exc}", path=str(path or ""), root=root
        )
    except IsADirectoryError:
        return _refuse("目标是一个目录 · target is an existing directory",
                       path=str(path or ""), root=root)
    except OSError as exc:
        return _refuse(
            f"写入失败 · write failed: {exc}", path=str(path or ""), root=root
        )

    shown = target.relative_to(root)
    return (
        f"✅ 已写入 · Written: {shown} ({len(data)} bytes)\n"
        f"   文档根目录 · Doc root: {root}"
    )


write_doc: dict[str, Any] = {
    "name": "write_doc",
    # ── 动作级策略 · Per-action policy（docs/design/tool-system.md §5.2）──
    # 单动作 · 写盘：汇总回合**不给**（执行是分身的活，与 write_file 同语义）。
    # 风险档位与 ``write_file`` 一致（``safe_write``）：本工具的写入面在工具内部
    # 收窄成「固定根目录 + 只写 .md」，是**有界写**而非外部自由写。
    "policy": declare(
        tool="write_doc",
        sole={
            "risk": RISK_SAFE_WRITE,
            "summary_turn": False,
            "class": CLASS_EXECUTE,
            "hint": "write-markdown-doc",
        },
        # 🔴 条件工具：只有 Profile 的 ``capabilities.allowed_tools`` 显式点名
        #    才装进注册表（见 core/loop.py::_apply_allowed_tools）⇒ 本模块的声明
        #    可能在某个进程里存在、而基座注册表里没有它 —— 那是**设计**，不是漂移。
        conditional=True,
    ),
    "description": (
        "Write a **Markdown document** (e.g. a GDD) under the fixed documentation "
        "root — and nowhere else. "
        f"Only {', '.join(ALLOWED_SUFFIXES)} files are accepted, the content is capped "
        f"at {MAX_CONTENT_BYTES // (1024 * 1024)} MiB, and the path must stay inside the "
        "doc root (`..`, out-of-root absolute paths and symlinks are refused). "
        "Existing .md files may be overwritten (documents iterate), but never with "
        "empty content. "
        "Writes are atomic (temp file + os.replace). "
        "`path` is relative to the doc root (an absolute path inside the root also works). "
        "Use this instead of write_file/terminal to land long-form Markdown. "
        "Returns a bilingual (中文 · English) status message with the relative path and byte count."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "Markdown 文件路径，**相对文档根目录**（根内绝对路径也可）。"
                    "必须以 .md / .markdown 结尾；不允许 `..`。"
                    "Path relative to the doc root; must end with .md/.markdown."
                ),
            },
            "content": {
                "type": "string",
                "description": "要写入的 Markdown 文本 · The Markdown text to write (UTF-8).",
            },
        },
        "required": ["path", "content"],
    },
    "handler": _handler,
}
