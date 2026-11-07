"""扩展安装器 · Extension installer (install / list / remove).

内核**只管自己**：扩展（壳 / 垂类）是内核的**资产** —— 没有自己的进程、没有自己的库，
只交一份声明加静态资源，由内核加载。所以扩展必须落在实例里（``$SHEPHERD_HOME/extensions/<name>``），
**不放** ``shepherd-flow/`` 里面：升内核会整体替换 ``shepherd-flow/``，混在一起就会出现
「升内核把壳升没了」。

注意「没有自己的进程」不等于「装完立即生效」：壳 / 垂类的消费者是**独立的**
``shepherd-web.service``（网关进程不起 HTTP 服务，也不 import ``WebAdapter``）。本模块只负责
落盘与记账（``extensions/<name>`` + ``extensions.json``），**不生成、不改写**该单元 —— 接线
是否正确由 ``doctor`` 的 ``D7`` 判（见 docs/design/configuration.md §7.4）。

这两份声明就是全部契约（``api_version`` 是唯一的硬约定）::

    shell.json      # 壳（web）：{"api_version": N, "name": …, "version": …}
    vertical.yaml   # 垂类（game / study）：{"kind": "vertical", "api_version": N, …}

为什么 ``extensions.json`` 与 ``install.json`` 是两份契约
    ``install.json`` 描述**运行时**（解释器 / uv / bundle 摘要），``extensions.json``
    描述**扩展**（名字 / 版本 / commit / sha256）。两者生命周期不同：换运行时不该
    动扩展记录，装扩展也不该动运行时记录。塞进同一个文件就会出现「升运行时把扩展
    记录写没了」。设计依据：``docs/design/configuration.md`` §7.4。

幂等（判据）
    同一 ``source`` + 同一 ``commit`` 且目标目录存在、内容摘要一致 ⇒ **跳过**
    （``unchanged``，一个字节都不动，``installed_at`` 也不刷新 —— 否则重跑一次就
    diff 一次，幂等无从判读）。要覆盖走显式 ``--force``。

默认不碰用户数据
    ``remove`` 只删扩展**代码目录**；``$SHEPHERD_HOME/data/`` 等外部数据一律不碰。
    万一扩展目录内自己有 ``data/``（运行时数据），也默认**保留**并打印实际路径。

退出码 · Exit codes
    0 = 成功（含 ``unchanged`` / ``adopted``）；
    2 = 用法 / 来源 / 契约错误（来源不存在、契约文件缺失、``api_version`` 不匹配、
        ``--ref`` 与来源不一致 …）—— **落盘之前**就退出，已装内容一个字节不动；
    3 = 冲突（目标已存在且版本不同，未带 ``--force``）。

用法 · Usage
    python -m shepherd.deploy.extensions install <name> --from <dir|git-url> \\\\
        [--ref <commit>] [--kind shell|vertical] [--force] [--with-git] [--shepherd-home DIR]
    python -m shepherd.deploy.extensions list   [--shepherd-home DIR]
    python -m shepherd.deploy.extensions remove <name> [--shepherd-home DIR]

设计依据 · Design: docs/design/configuration.md §7.4
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..paths import get_shepherd_home

# ── 布局契约（**单一真源**：服务单元生成器与 doctor 都从这里取）────────────

#: 扩展目录名 —— ``$SHEPHERD_HOME/extensions/<name>``
EXTENSIONS_DIRNAME = "extensions"

#: 扩展清单文件名 —— 扩展契约（名字 / 版本 / commit / sha256）
MANIFEST_NAME = "extensions.json"

#: 清单结构版本（不是扩展的 api_version）
MANIFEST_SCHEMA = 1

#: 壳的声明文件
CONTRACT_SHELL = "shell.json"
#: 垂类的声明文件
CONTRACT_VERTICAL = "vertical.yaml"

KIND_SHELL = "shell"
KIND_VERTICAL = "vertical"
KINDS = (KIND_SHELL, KIND_VERTICAL)

#: 实例扩展名 → 它给内核提供的那一个环境变量的绑定（服务单元生成器按它写 unit）。
#: 名字是契约的一部分（壳叫 web、垂类叫 game），不是调用方能随便换的。
WEB_EXTENSION = "web"
VERTICAL_EXTENSION = "game"

#: 复制时**永不**带上的派生目录（``__pycache__`` 是解释器产物，带过去会让兜底摘要
#: 随一次无关的 import 而变）
_ALWAYS_IGNORED = ("__pycache__",)

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_CONFLICT = 3


class ExtensionError(RuntimeError):
    """扩展安装失败的基类（``exit_code`` 决定进程退出码）。"""

    exit_code = EXIT_USAGE


class ExtensionUsageError(ExtensionError):
    """用法 / 来源 / 契约错误 —— 落盘之前就停下（exit 2）。"""

    exit_code = EXIT_USAGE


class ExtensionConflictError(ExtensionError):
    """目标已存在且版本不同（未带 ``--force``）—— 拒绝而不覆盖（exit 3）。"""

    exit_code = EXIT_CONFLICT


# ── 路径派生 · 布局 ────────────────────────────────────────────────────


def extensions_dir(shepherd_home: str) -> str:
    """扩展根目录 · ``$SHEPHERD_HOME/extensions``（**唯一出口**，调用方禁手拼）。"""
    return os.path.join(shepherd_home, EXTENSIONS_DIRNAME)


def extension_dir(shepherd_home: str, name: str) -> str:
    """某个扩展的落点 · ``$SHEPHERD_HOME/extensions/<name>``。"""
    return os.path.join(extensions_dir(shepherd_home), name)


def manifest_path(shepherd_home: str) -> str:
    """扩展清单 · ``$SHEPHERD_HOME/extensions.json``。"""
    return os.path.join(shepherd_home, MANIFEST_NAME)


def auto_env_value(shepherd_home: str, name: str) -> str | None:
    """该扩展若已装进实例，它对应的环境变量值；未装 ⇒ ``None``。

    判据是**目录存在**（不是清单里有记录）：扩展是「内核的资产」，内核只看得到目录；
    手工拷进去的扩展同样生效 —— 清单是账本，不是开关。
    """
    path = extension_dir(shepherd_home, name)
    return path if os.path.isdir(path) else None


# ── 契约读取 · Contract ────────────────────────────────────────────────


def _kernel_api_version(kind: str) -> int:
    """当前内核认的 ``api_version``（**从内核代码读**，不在这里抄一份常量）。

    两个声明各有一个真源：壳 ⇒ ``plugins/platforms/web/server.SHELL_API_VERSION``；
    垂类 ⇒ ``vertical.API_VERSION``。取不到 ⇒ 明确失败（不猜、不回落成 1）。
    """
    try:
        if kind == KIND_SHELL:
            from ..plugins.platforms.web.server import SHELL_API_VERSION

            return int(SHELL_API_VERSION)
        from ..vertical import API_VERSION

        return int(API_VERSION)
    except Exception as exc:  # noqa: BLE001 — 任何导入失败都只能是「取不到」
        raise ExtensionUsageError(
            f"取不到内核契约版本（{kind} 的 api_version）：{exc}；"
            "请用能 import 本仓库的解释器运行（安装器的 venv）"
        ) from exc


def detect_kind(source: Path) -> str:
    """按声明文件判断来源是壳还是垂类（两者都有 / 都没有 ⇒ 用法错误）。

    不靠目录名、不靠参数暗示：**声明文件本身**就是类型。
    """
    has_shell = (source / CONTRACT_SHELL).is_file()
    has_vertical = (source / CONTRACT_VERTICAL).is_file()
    if has_shell and has_vertical:
        raise ExtensionUsageError(
            f"来源同时有 {CONTRACT_SHELL} 与 {CONTRACT_VERTICAL}：{source}；"
            "一个目录只能是一个扩展（用 --kind 显式指定，另一个文件请移走）"
        )
    if has_shell:
        return KIND_SHELL
    if has_vertical:
        return KIND_VERTICAL
    raise ExtensionUsageError(
        f"契约文件缺失：{source} 下既没有 {CONTRACT_SHELL}（壳）也没有 "
        f"{CONTRACT_VERTICAL}（垂类）—— 扩展必须带声明，不能只拷静态资源"
    )


def read_contract(source: Path, kind: str) -> dict:
    """读并校验声明文件，返回声明字典（``api_version`` 必须与当前内核一致）。"""
    path = source / (CONTRACT_SHELL if kind == KIND_SHELL else CONTRACT_VERTICAL)
    if not path.is_file():
        raise ExtensionUsageError(f"契约文件缺失：{path}（{kind} 必须带声明文件）")
    try:
        if kind == KIND_SHELL:
            contract = json.loads(path.read_text(encoding="utf-8"))
        else:
            import yaml  # 局部导入：只有垂类才需要

            contract = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExtensionUsageError(f"契约文件读不了：{path}（{exc}）") from exc
    except Exception as exc:  # noqa: BLE001 — yaml.YAMLError 等
        raise ExtensionUsageError(f"契约文件解析失败：{path}（{exc}）") from exc
    if not isinstance(contract, dict):
        raise ExtensionUsageError(f"契约文件内容不是对象/映射：{path}")

    if kind == KIND_VERTICAL:
        declared = str(contract.get("kind") or "").strip()
        if declared != KIND_VERTICAL:
            raise ExtensionUsageError(
                f"契约文件 kind 不对：{path} 声明 kind={declared or '（空）'}，"
                f"垂类必须是 kind: {KIND_VERTICAL}"
            )

    raw_version = contract.get("api_version")
    if raw_version is None or isinstance(raw_version, bool):
        raise ExtensionUsageError(
            f"契约文件缺 api_version（或不是整数）：{path} 的值是 {raw_version!r}"
        )
    try:
        version = int(raw_version)
    except (TypeError, ValueError):
        raise ExtensionUsageError(
            f"契约文件缺 api_version（或不是整数）：{path} 的值是 {raw_version!r}"
        ) from None
    expected = _kernel_api_version(kind)
    if version != expected:
        raise ExtensionUsageError(
            f"api_version 不匹配：{path} 声明 {version}，当前内核认 {expected}"
            f"（{kind}）—— 换兼容版本，或升级内核"
        )
    return contract


# ── 摘要 · Digest ──────────────────────────────────────────────────────


def _iter_files(root: Path, include_git: bool):
    """按**固定顺序**遍历 root 下的文件/链接（摘要与复制的同一套口径）。

    排序是判据的一部分：同一棵树换台机器也必须摘要相同。
    """
    skip = set(_ALWAYS_IGNORED)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if include_git is False and ".git" in dirnames:
            dirnames.remove(".git")
        dirnames[:] = sorted(d for d in dirnames if d not in skip)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            yield rel, path


def tree_digest(root: Path, *, include_git: bool = False) -> str:
    """扩展树的摘要（sha256）· Deterministic digest of an extension tree.

    口径：相对路径 + 内容哈希（文件）/ 链接目标（符号链接），按相对路径排序后累加。
    ``.git`` 默认不计（它随 ``--with-git`` 才被复制）。
    """
    h = hashlib.sha256()
    for rel, path in _iter_files(root, include_git):
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        if path.is_symlink():
            h.update(b"link:" + os.readlink(path).encode("utf-8"))
        elif path.is_file():
            file_hash = hashlib.sha256()
            with open(path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    file_hash.update(chunk)
            h.update(file_hash.hexdigest().encode("ascii"))
        else:  # 设备文件 / 套接字等 —— 不作为扩展内容，记账但不读
            h.update(b"other")
        h.update(b"\0")
    return h.hexdigest()


# ── 清单 · Manifest ────────────────────────────────────────────────────


@dataclass(frozen=True)
class ExtensionEntry:
    """``extensions.json`` 里的一条记录。"""

    name: str
    kind: str
    version: str
    source: str
    commit: str
    sha256: str
    installed_at: str

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "kind": self.kind,
            "version": self.version,
            "source": self.source,
            "commit": self.commit,
            "sha256": self.sha256,
            "installed_at": self.installed_at,
        }


def read_manifest(shepherd_home: str) -> dict[str, ExtensionEntry]:
    """读 ``extensions.json`` ⇒ ``{name: entry}``（不存在 ⇒ 空；坏文件 ⇒ 用法错误）。"""
    path = manifest_path(shepherd_home)
    if not os.path.isfile(path):
        return {}
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExtensionUsageError(
            f"扩展清单读不了：{path}（{exc}）；修好或删掉它再重跑（不会猜内容）"
        ) from exc
    items = raw.get("extensions") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ExtensionUsageError(f"扩展清单结构不认识：{path}（缺 extensions 数组）")
    entries: dict[str, ExtensionEntry] = {}
    for item in items:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = str(item["name"])
        entries[name] = ExtensionEntry(
            name=name,
            kind=str(item.get("kind") or ""),
            version=str(item.get("version") or ""),
            source=str(item.get("source") or ""),
            commit=str(item.get("commit") or ""),
            sha256=str(item.get("sha256") or ""),
            installed_at=str(item.get("installed_at") or ""),
        )
    return entries


def write_manifest(shepherd_home: str, entries: dict[str, ExtensionEntry]) -> str:
    """写 ``extensions.json``（原子替换 · 按 name 排序 ⇒ 重跑不产生无意义 diff）。"""
    path = manifest_path(shepherd_home)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    payload = {
        "schema": MANIFEST_SCHEMA,
        "extensions": [entries[k].as_dict() for k in sorted(entries)],
    }
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return path


# ── git 辅助 · git helpers ─────────────────────────────────────────────


def _git(repo: Path | str, *args: str) -> tuple[int, str]:
    """跑一条只读 git 命令 ⇒ ``(返回码, stdout.strip())``（工具缺失也算失败，不抛）。"""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    return proc.returncode, proc.stdout.strip()


def _is_git_repo(path: Path) -> bool:
    return _git(path, "rev-parse", "--git-dir")[0] == 0


def _commit_of(path: Path) -> str:
    """该目录当前提交（非 git 仓库 ⇒ 空串 —— 不编造）。"""
    code, out = _git(path, "rev-parse", "HEAD")
    return out if code == 0 else ""


def _resolve_ref(repo: Path, ref: str) -> str:
    """把 ``--ref`` 解析成完整 commit（不支持 ⇒ 空串）。"""
    code, out = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return out if code == 0 else ""


def _looks_like_git_url(source: str) -> bool:
    """来源是不是 git 地址（其余一律当本地目录）。"""
    return bool(
        re.match(r"^(https?|ssh|git|file)://", source)
        or source.startswith("git@")
        or source.endswith(".git")
    )


def _normalize_source(source: str) -> str:
    """记录进清单的 ``source``：本地路径取绝对路径（重跑两次才可能判等）。"""
    if _looks_like_git_url(source):
        return source
    return str(Path(source).expanduser().resolve())


# ── 安装 · Install ─────────────────────────────────────────────────────


def _validate_name(name: str) -> None:
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", name or ""):
        raise ExtensionUsageError(
            f"扩展名不合法：{name!r}（只允许字母数字与 . _ -，且不以符号开头）"
        )


def _check_ref_against_dir(source: Path, ref: str) -> None:
    """``--ref`` 给在本地目录上 ⇒ 该目录**必须正好在这个提交**上。"""
    if not ref:
        return
    if not _is_git_repo(source):
        raise ExtensionUsageError(
            f"来源不是 git 仓库（{source}），无法按 --ref={ref} 校验；"
            "本地目录请直接给出正确内容，或改用 git 地址"
        )
    head = _commit_of(source)
    wanted = _resolve_ref(source, ref)
    if not wanted:
        raise ExtensionUsageError(f"--ref 在来源里不存在：{ref}（{source}）")
    if head != wanted:
        raise ExtensionUsageError(
            f"--ref 与来源不匹配：来源 HEAD={head[:12]}，--ref={ref} ⇒ {wanted[:12]}；"
            "先把来源切到该提交，或去掉 --ref"
        )


def _clone_to_temp(url: str, ref: str, workdir: str) -> Path:
    """``git clone`` 到临时目录（``--ref`` 给定时检出该提交）。

    不做浅克隆：扩展仓都很小，浅克隆会让「任意 ``--ref``」在某些服务器上取不到
    （要额外 fetch 具体 ref），换来的是难以解释的失败。宁可直接完整克隆。
    """
    tmp = Path(tempfile.mkdtemp(prefix=".shepherd-ext-src-", dir=workdir))
    src = tmp / "src"
    # 私有仓 + https 地址时，git 会**停在终端里**问用户名 / 密码 —— 安装器看起来像卡死。
    # 这里一律置为「不交互、立刻失败」：失败走隔离路径，给出可重试命令与来源覆盖变量。
    git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/true"}
    proc = subprocess.run(
        ["git", "clone", "--quiet", url, str(src)],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=git_env,
    )
    if proc.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ExtensionUsageError(
            f"取不到来源：git clone {url} 失败（{proc.stderr.strip()[:400]}）；"
            "若是私有仓，通常是本机**无读权限 / 需要 deploy key** —— "
            "安装器不会在终端等待输入（已设 GIT_TERMINAL_PROMPT=0）。"
            "改用有权限的地址或覆盖来源变量（如 SHEPHERD_EXT_SRC_WEB）后重试"
        )
    if ref:
        checkout = subprocess.run(
            ["git", "-C", str(src), "-c", "advice.detachedHead=false",
             "checkout", "--quiet", ref],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if checkout.returncode != 0:
            shutil.rmtree(tmp, ignore_errors=True)
            raise ExtensionUsageError(
                f"--ref 在来源里不存在：{ref}（{url}）—— git 说: "
                f"{(checkout.stderr or checkout.stdout).strip()[:400]}"
            )
    return src


def _copy_tree(source: Path, target: Path, *, with_git: bool) -> None:
    """把来源复制到 ``target``（``.git`` 默认不带；``--with-git`` 才带）。"""
    ignore = shutil.ignore_patterns(*(list(_ALWAYS_IGNORED) + ([] if with_git else [".git"])))
    shutil.copytree(source, target, symlinks=True, ignore=ignore)


def install(
    name: str,
    source: str,
    *,
    ref: str = "",
    kind: str = "",
    force: bool = False,
    with_git: bool = False,
    shepherd_home: str | None = None,
    dry_run: bool = False,
) -> dict:
    """安装一个扩展到实例（幂等；失败不破坏已装内容）。

    返回 ``{action, name, kind, version, commit, sha256, target, entry, manifest}``，
    ``action`` ∈ ``installed`` / ``unchanged`` / ``adopted`` / ``replaced`` / ``dry-run``。
    """
    shepherd_home = shepherd_home or get_shepherd_home()
    _validate_name(name)
    if not source:
        raise ExtensionUsageError("缺 --from：来源目录或 git 地址（扩展从哪来必须显式给出）")

    recorded_source = _normalize_source(source)
    is_url = _looks_like_git_url(source)
    temp_root = ""
    staging = ""
    try:
        if is_url:
            os.makedirs(shepherd_home, exist_ok=True)
            temp_root = tempfile.mkdtemp(prefix=".shepherd-ext-src-", dir=shepherd_home)
            src = _clone_to_temp(source, ref, temp_root)
        else:
            src = Path(source).expanduser()
            if not src.is_dir():
                raise ExtensionUsageError(f"来源不存在（或不是目录）：{source}")
            src = src.resolve()
            _check_ref_against_dir(src, ref)

        if kind:
            # 显式 --kind 的用途只有一个：两种声明并存时的歧义消解（detect_kind 会拒）。
            # 它**不能**把没有对应声明的目录硬当某类。
            contract_name = CONTRACT_SHELL if kind == KIND_SHELL else CONTRACT_VERTICAL
            if not (src / contract_name).is_file():
                raise ExtensionUsageError(
                    f"--kind={kind} 与来源不符：{src} 下没有 {contract_name}"
                )
            resolved_kind = kind
        else:
            resolved_kind = detect_kind(src)
        contract = read_contract(src, resolved_kind)

        commit = _commit_of(src) if is_url or _is_git_repo(src) else ""
        digest = tree_digest(src, include_git=with_git)
        version = str(contract.get("version") or "").strip()

        target = extension_dir(shepherd_home, name)
        entries = read_manifest(shepherd_home)
        existing = entries.get(name)
        target_exists = os.path.isdir(target)
        target_digest = _dir_digest(target, with_git=with_git) if target_exists else ""

        if (
            not force
            and existing is not None
            and existing.source == recorded_source
            and existing.commit == commit
            and target_exists
            and target_digest == digest
        ):
            return {
                "action": "unchanged",
                "name": name,
                "kind": existing.kind,
                "version": existing.version,
                "commit": existing.commit,
                "sha256": existing.sha256,
                "target": target,
                "entry": existing,
                "manifest": manifest_path(shepherd_home),
            }

        if target_exists or existing is not None:
            same_content = target_exists and target_digest == digest
            if not force and same_content:
                # 内容一致（例如手工拷进去的同一份）⇒ 只补记账，不动目录
                entry = _new_entry(name, resolved_kind, version, recorded_source, commit,
                                   digest)
                if dry_run:
                    return _dry_result(name, resolved_kind, version, commit, digest, target,
                                       "adopted")
                entries[name] = entry
                path = write_manifest(shepherd_home, entries)
                return {
                    "action": "adopted",
                    "name": name,
                    "kind": resolved_kind,
                    "version": version,
                    "commit": commit,
                    "sha256": digest,
                    "target": target,
                    "entry": entry,
                    "manifest": path,
                }
            if not force:
                have = existing
                what = (
                    f"已记录 source={have.source} commit={have.commit or '（无）'} "
                    f"sha256={have.sha256[:12]}"
                    if have is not None
                    else "目录已存在但没有 extensions.json 记录（手工拷贝？）"
                )
                raise ExtensionConflictError(
                    f"目标已存在且版本不同：{target}；{what}；"
                    f"本次 source={recorded_source} commit={commit or '（无）'} "
                    f"sha256={digest[:12]}。确认覆盖请加 --force"
                )

        if dry_run:
            return _dry_result(
                name, resolved_kind, version, commit, digest, target,
                "replaced" if target_exists else "installed",
            )

        os.makedirs(extensions_dir(shepherd_home), exist_ok=True)
        staging = os.path.join(extensions_dir(shepherd_home), f".staging-{name}-{os.getpid()}")
        shutil.rmtree(staging, ignore_errors=True)
        _copy_tree(src, Path(staging), with_git=with_git)

        replaced = target_exists
        backup = ""
        if target_exists:
            backup = os.path.join(extensions_dir(shepherd_home), f".replaced-{name}-{os.getpid()}")
            shutil.rmtree(backup, ignore_errors=True)
            os.rename(target, backup)
        try:
            os.rename(staging, target)
        except OSError:
            if backup and not os.path.isdir(target):
                os.rename(backup, target)   # 换不进去就还原，绝不让目标消失
            raise
        staging = ""
        if backup:
            shutil.rmtree(backup, ignore_errors=True)

        entry = _new_entry(name, resolved_kind, version, recorded_source, commit, digest)
        entries[name] = entry
        path = write_manifest(shepherd_home, entries)
        return {
            "action": "replaced" if replaced else "installed",
            "name": name,
            "kind": resolved_kind,
            "version": version,
            "commit": commit,
            "sha256": digest,
            "target": target,
            "entry": entry,
            "manifest": path,
        }
    finally:
        if staging:
            shutil.rmtree(staging, ignore_errors=True)
        if temp_root:
            shutil.rmtree(temp_root, ignore_errors=True)


def _dir_digest(path: str, *, with_git: bool = False) -> str:
    try:
        return tree_digest(Path(path), include_git=with_git)
    except OSError:
        return ""


def _new_entry(name: str, kind: str, version: str, source: str, commit: str,
               digest: str) -> ExtensionEntry:
    return ExtensionEntry(
        name=name,
        kind=kind,
        version=version,
        source=source,
        commit=commit,
        sha256=digest,
        installed_at=datetime.now().astimezone().isoformat(timespec="seconds"),
    )


def _dry_result(name: str, kind: str, version: str, commit: str, digest: str,
                target: str, action: str) -> dict:
    return {
        "action": "dry-run",
        "would": action,
        "name": name,
        "kind": kind,
        "version": version,
        "commit": commit,
        "sha256": digest,
        "target": target,
        "entry": None,
        "manifest": "",
    }


# ── 列表 / 卸载 · list / remove ────────────────────────────────────────


def list_extensions(shepherd_home: str | None = None) -> list[ExtensionEntry]:
    """已装扩展（``extensions.json`` 的顺序：按 name 排序）。"""
    shepherd_home = shepherd_home or get_shepherd_home()
    entries = read_manifest(shepherd_home)
    return [entries[k] for k in sorted(entries)]


def remove(name: str, *, shepherd_home: str | None = None, dry_run: bool = False) -> dict:
    """卸载一个扩展：删代码目录 + 从清单移除（**不碰**外部数据，默认保留目录内 ``data/``）。"""
    shepherd_home = shepherd_home or get_shepherd_home()
    _validate_name(name)
    target = extension_dir(shepherd_home, name)
    entries = read_manifest(shepherd_home)
    entry = entries.get(name)
    exists = os.path.isdir(target)
    if entry is None and not exists:
        raise ExtensionUsageError(
            f"未安装：{name}（{target} 不存在，清单里也没有记录）"
        )

    kept_data = os.path.join(target, "data")
    keep_data = os.path.isdir(kept_data)
    if dry_run:
        return {
            "action": "dry-run",
            "name": name,
            "target": target,
            "kept_data": kept_data if keep_data else "",
        }

    if exists:
        if keep_data:
            # 只删代码，留下运行时数据（`data/` 是资产，不是安装产物）
            for child in os.listdir(target):
                if child == "data":
                    continue
                path = os.path.join(target, child)
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
        else:
            shutil.rmtree(target)

    removed_entry = entries.pop(name, None)
    path = manifest_path(shepherd_home)
    if removed_entry is not None:
        path = write_manifest(shepherd_home, entries)
    return {
        "action": "removed",
        "name": name,
        "target": target,
        "kept_data": kept_data if keep_data else "",
        "entry": removed_entry,
        "manifest": path,
    }


# ── 命令行 · CLI ───────────────────────────────────────────────────────


def _short(commit: str) -> str:
    return commit[:12] if commit else "（无）"


def _print_install_result(result: dict) -> None:
    action = result["action"]
    if action == "dry-run":
        print(
            f"[extensions] dry-run: 将 {result['would']} {result['name']}"
            f"（kind={result['kind']} version={result['version'] or '（无）'} "
            f"commit={_short(result['commit'])}）→ {result['target']}"
        )
        return
    verb = {
        "installed": "已安装",
        "replaced": "已覆盖安装",
        "adopted": "已登记（内容一致，未复制）",
        "unchanged": "无变化（同来源同提交，跳过）",
    }.get(action, action)
    print(
        f"[extensions] {verb}: {result['name']} → {result['target']}"
        f"（kind={result['kind']} version={result['version'] or '（无）'} "
        f"commit={_short(result['commit'])} sha256={result['sha256'][:12]}）"
    )
    if action != "unchanged":
        print(f"[extensions] 契约已写: {result['manifest']}")


def _print_list(entries: list[ExtensionEntry], shepherd_home: str) -> None:
    if not entries:
        print(
            f"[extensions] 未安装任何扩展"
            f"（{manifest_path(shepherd_home)} 不存在或为空）"
        )
        return
    print(f"[extensions] 实例扩展（{manifest_path(shepherd_home)}）")
    print(f"{'NAME':<12} {'KIND':<9} {'VERSION':<10} COMMIT")
    for e in entries:
        note = ""
        if not os.path.isdir(extension_dir(shepherd_home, e.name)):
            note = "  （目录缺失）"
        print(f"{e.name:<12} {e.kind:<9} {e.version or '-':<10} {_short(e.commit)}{note}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shepherd.deploy.extensions",
        description="实例扩展安装器 —— 装 / 列 / 卸（extensions/<name> + extensions.json）",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_install = sub.add_parser("install", help="安装扩展到 $SHEPHERD_HOME/extensions/<name>")
    p_install.add_argument("name", help="扩展名（落点目录名，如 web / game）")
    p_install.add_argument("--from", dest="source", required=True,
                           help="来源目录或 git 地址")
    p_install.add_argument("--ref", default="", help="来源的提交（本地目录须正好在该提交）")
    p_install.add_argument("--kind", default="", choices=("",) + KINDS,
                           help="显式指定类型（默认按声明文件判断）")
    p_install.add_argument("--force", action="store_true",
                           help="目标已存在且版本不同时覆盖（默认拒绝）")
    p_install.add_argument("--with-git", action="store_true",
                           help="连 .git 一起复制（默认不带）")
    p_install.add_argument("--shepherd-home", default=None,
                           help="运行时数据目录（默认 $SHEPHERD_HOME 或 ~/.shepherd）")
    p_install.add_argument("--dry-run", action="store_true", help="只说明会做什么，不落盘")

    p_list = sub.add_parser("list", help="列出已装扩展（name/kind/version/commit）")
    p_list.add_argument("--shepherd-home", default=None)

    p_remove = sub.add_parser("remove", help="卸载扩展（不碰外部数据）")
    p_remove.add_argument("name")
    p_remove.add_argument("--shepherd-home", default=None)
    p_remove.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    shepherd_home = os.path.abspath(
        os.path.expanduser(args.shepherd_home or get_shepherd_home())
    )
    try:
        if args.action == "install":
            result = install(
                args.name,
                args.source,
                ref=args.ref,
                kind=args.kind,
                force=args.force,
                with_git=args.with_git,
                shepherd_home=shepherd_home,
                dry_run=args.dry_run,
            )
            _print_install_result(result)
            return EXIT_OK

        if args.action == "list":
            _print_list(list_extensions(shepherd_home), shepherd_home)
            return EXIT_OK

        # remove
        result = remove(args.name, shepherd_home=shepherd_home, dry_run=args.dry_run)
        if result["action"] == "dry-run":
            print(f"[extensions] dry-run: 将卸载 {args.name}（{result['target']}）")
            return EXIT_OK
        print(f"[extensions] 已卸载: {args.name}（{result['target']}）")
        if result["kept_data"]:
            print(f"[extensions] 已保留运行时数据目录: {result['kept_data']}")
        print(f"[extensions] 契约已写: {result['manifest']}")
        return EXIT_OK
    except ExtensionError as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
