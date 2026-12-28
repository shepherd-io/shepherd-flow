"""Profile 真源访问层 · Shared access layer for the profile source of truth.

真源是 ``profiles/<id>/profile.yaml``（身份 = 文件），本模块是**运行时与 CLI 共用的
唯一读面** —— 由 ``profile_cli/filesystem.py`` 上移而来（不保留旧模块：一个实现）。

口径（``docs/design/configuration.md`` §7.1 / ``docs/design/profile-registry.md`` §五）：

- ``profiles/<id>/profile.yaml`` 存在 ⇒ **这是身份**（身份真源 = 文件）
- 只有 ``device_id`` ⇒ **设备目录**，不是身份（同名目录不等于同名 Profile）
- registry 有记录、没有配置 ⇒ **orphan**（登记是派生数据，不是第二份真相）

registry 只在 ``list`` 的 orphan 区与 ``show`` 的元数据注解里出现，
``get`` 完全不读它。

名字解析（一条实现 · one implementation for every display name）：

- :func:`declared_name` —— ``profile.name`` 的**声明值**（没声明 / 读不到 ⇒ ``""``）
- :func:`display_name` —— ``declared_name(...) or profile_id``（展示用，永不抛错、永不返回空）
- 两者都按 ``(path, mtime_ns, size)`` 进程内缓存解析结果（YAML 坏 ⇒ 当未声明 + debug 日志）；
  **不触碰任何数据库** —— 旧展示名实现读 ``memory.db::profile_registry``，库不存在时还会
  顺手建出一个 0 字节 ``memory.db``，那是被本层取代的副作用。

Design: docs/design/profile-registry.md
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

# 路径唯一出口 · The single path exit: ``SHEPHERD_HOME`` / ``SHEPHERD_PROFILES_DIR``
# 只在这里解析，本模块**不再**手写 ``~/.shepherd``（双源 → get 读错实例 / set 写错实例）。
from . import paths

logger = logging.getLogger(__name__)

#: 判定「这是一个 Profile」的唯一文件名 · The one file that makes a directory a Profile.
PROFILE_CONFIG_NAME = "profile.yaml"

#: 设备目录的标记文件 · Marker of a device directory (not an identity).
DEVICE_ID_NAME = "device_id"


def resolve_home(base_dir: str | None = None) -> Path:
    """实例根目录：显式 ``base_dir`` 优先，否则 ``$SHEPHERD_HOME`` · Resolved home dir.

    为什么需要这一层（本卡修的正是它）：``--base-dir`` 的 argparse 缺省曾经是**字面量**
    ``"~/.shepherd"``，于是命令行的每一次 ``profile get/set/…`` 都绕开了
    :func:`shepherd.paths.get_shepherd_home` —— 同一进程里 ``paths`` 说
    ``$SHEPHERD_HOME``、``profile_cli`` 说 ``$HOME/.shepherd``，两个路径源。

    后果不是「读不到」而是「读到另一个实例」：容器 / 测试隔离 / 继承不同 ``HOME`` 的子
    进程里，``get`` 报的数是别人的、``set`` 写的是别的文件。缺省一律回到唯一出口。
    """
    return Path(os.path.expanduser(base_dir)) if base_dir else Path(paths.get_shepherd_home())


def profiles_root(base_dir: str | None = None) -> Path:
    """``profiles`` 根目录 · Profiles root.

    显式 ``base_dir`` ⇒ ``<base_dir>/profiles``（调用方说了算，含测试与工具）；
    缺省 ⇒ :func:`shepherd.paths.get_profiles_dir`（``SHEPHERD_PROFILES_DIR`` /
    ``$SHEPHERD_HOME/profiles`` 的唯一出口，不在这里二次推导）。
    """
    if base_dir:
        return resolve_home(base_dir) / "profiles"
    return Path(paths.get_profiles_dir())


def config_path(profile_id: str, base_dir: str | None = None) -> Path:
    """某个 Profile 的配置文件路径 · Path of ``profiles/<id>/profile.yaml``."""
    return profiles_root(base_dir) / profile_id / PROFILE_CONFIG_NAME


def profile_exists(profile_id: str, base_dir: str | None = None) -> bool:
    """身份存在性判据 = 配置文件存在（**不读 registry**）."""
    return config_path(profile_id, base_dir).is_file()


@dataclass(frozen=True)
class ProfileDir:
    """一个 ``profiles/`` 下的目录 · One directory under ``profiles/``."""

    id: str
    path: Path
    has_config: bool
    has_device_id: bool
    config: dict | None = None
    error: str | None = None

    @property
    def is_identity(self) -> bool:
        """有配置 = 身份；只有 device_id = 设备目录，**不是**身份."""
        return self.has_config


def read_yaml_file(path: Path) -> tuple[dict | None, str | None]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
    except (OSError, yaml.YAMLError) as exc:
        return None, str(exc)
    if not isinstance(data, dict):
        return None, f"profile.yaml 顶层不是对象（{type(data).__name__}）"
    return data, None


def scan_dirs(base_dir: str | None = None) -> list[ProfileDir]:
    """列出 ``profiles/`` 下的全部目录（按 id 排序；读不了的文件带 error）."""
    root = profiles_root(base_dir)
    if not root.is_dir():
        return []
    found: list[ProfileDir] = []
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if not entry.is_dir():
            continue
        cfg_path = entry / PROFILE_CONFIG_NAME
        has_config = cfg_path.is_file()
        config, error = read_yaml_file(cfg_path) if has_config else (None, None)
        found.append(
            ProfileDir(
                id=entry.name,
                path=entry,
                has_config=has_config,
                has_device_id=(entry / DEVICE_ID_NAME).is_file(),
                config=config,
                error=error,
            )
        )
    return found


def identity_dirs(base_dir: str | None = None) -> list[ProfileDir]:
    """真有 profile.yaml 的目录（身份）· Directories that are identities."""
    return [item for item in scan_dirs(base_dir) if item.has_config]


def device_dirs(base_dir: str | None = None) -> list[ProfileDir]:
    """只有 device_id、没有配置的目录（**不是身份**）· Device-only directories."""
    return [
        item for item in scan_dirs(base_dir)
        if not item.has_config and item.has_device_id
    ]


def load_yaml(profile_id: str, base_dir: str | None = None) -> dict:
    """读 ``profile.yaml`` · Read a profile config file.

    异常：``FileNotFoundError``（不是身份）、``yaml.YAMLError``（YAML 坏了）、
    ``ValueError``（顶层不是对象）。
    """
    path = config_path(profile_id, base_dir)
    if not path.is_file():
        raise FileNotFoundError(f"Profile config not found: {path}")
    with open(path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        # 值来自磁盘（不是函数入参）：调用方把它归为「配置读不了」⇒ 用 ValueError
        raise ValueError(  # noqa: TRY004
            f"profile.yaml 顶层不是对象 · top level is {type(data).__name__}: {path}"
        )
    return data


# ── 名字解析 · Names（一条实现）─────────────────────────────────────

#: 解析结果缓存键 = ``(path, mtime_ns, size)`` ⇒ 文件一改键就变（自然失效，无需手工清）。
#: 值 = 解析出的映射；读不了 / YAML 坏 / 顶层不是对象 ⇒ ``None``（缓存「没有」也是缓存）。
_CONFIG_CACHE: dict[tuple[str, int, int], dict[str, Any] | None] = {}

#: 缓存上限（进程内常驻；超了就清掉**同一文件**的旧键 —— 数量级 = profile 数，不是请求数）。
_CONFIG_CACHE_MAX = 256


def _cached_config(path: Path) -> dict[str, Any] | None:
    """按 ``(path, mtime_ns, size)`` 缓存 ``profile.yaml`` 的解析结果（不碰 DB）."""
    try:
        stat = path.stat()
    except OSError:
        return None  # 文件不存在 / 读不到 ⇒ 未声明（不进缓存，别把缺文件记成「空配置」）
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if key in _CONFIG_CACHE:
        return _CONFIG_CACHE[key]
    data, error = read_yaml_file(path)
    if error:
        logger.debug("profile_files: 读不了 %s：%s", path, error)
    if len(_CONFIG_CACHE) >= _CONFIG_CACHE_MAX:
        for stale in [k for k in _CONFIG_CACHE if k[0] == key[0]]:
            _CONFIG_CACHE.pop(stale, None)
    _CONFIG_CACHE[key] = data
    return data


def declared_name(profile_id: str, base_dir: str | None = None) -> str:
    """``profile.name`` 的**声明值**（没声明 / 读不到 / YAML 坏 ⇒ ``""``）· Declared name.

    要区分「没有名字」的调用方用它（systemd ``Description=``、``profile show``）；
    只要展示就用 :func:`display_name`。**永不抛错、不创建任何文件、不碰任何数据库**。
    """
    pid = (profile_id or "").strip()
    if not pid:
        return ""
    data = _cached_config(config_path(pid, base_dir))
    if not isinstance(data, dict):
        return ""
    block = data.get("profile")
    if not isinstance(block, dict):
        return ""
    name = block.get("name")
    if not isinstance(name, str):  # 类型不对 ⇒ 不猜（`123` / `[1, 2]` 都不是名字）
        return ""
    return name.strip()


def display_name(profile_id: str, base_dir: str | None = None) -> str:
    """展示用名字：``declared_name(...) or profile_id`` · Display name (never raises).

    永不抛错、永不返回空（空 id ⇒ 空串）；读不到声明就显示 id —— 这是「可发现的缺失」，
    不是「静默的错误值」。**不碰任何数据库**（旧实现读 ``memory.db::profile_registry``，
    库不存在时会顺手建出一个 0 字节 ``memory.db``）。
    """
    pid = (profile_id or "").strip()
    if not pid:
        return ""
    try:
        return declared_name(pid, base_dir) or pid
    except Exception as exc:  # noqa: BLE001 - 展示层绝不因为读不到名字而挂
        logger.debug("profile_files: display_name 回退 id (%s): %s", pid, exc)
        return pid


@dataclass(frozen=True)
class ProfileIdentity:
    """配置文件里的身份字段（缺省就是缺省，不猜）."""

    id: str
    name: str = ""
    icon: str = ""
    description: str = ""
    inherits: str = ""
    model: str = ""
    provider: str = ""
    gateway_mode: str = ""
    role: str = ""

    @classmethod
    def from_config(cls, profile_id: str, config: dict[str, Any]) -> ProfileIdentity:
        profile_block = config.get("profile") or {}
        model_block = config.get("model") or {}
        deployment = config.get("deployment") or {}
        if not isinstance(profile_block, dict):
            profile_block = {}
        if not isinstance(model_block, dict):
            model_block = {}
        if not isinstance(deployment, dict):
            deployment = {}
        return cls(
            id=profile_id,
            name=str(profile_block.get("name") or ""),
            icon=str(profile_block.get("icon") or ""),
            description=str(profile_block.get("description") or ""),
            inherits=str(profile_block.get("inherits") or ""),
            model=str(model_block.get("default") or ""),
            provider=str(model_block.get("provider") or ""),
            gateway_mode=str(deployment.get("gateway_mode") or ""),
            role=str(config.get("role") or ""),
        )
