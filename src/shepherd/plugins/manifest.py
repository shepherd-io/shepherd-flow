"""插件清单 · Plugin manifest —— ``plugin.yaml`` 的解析、校验与按 profile 取值。

清单声明三件事
--------------
1. **我是谁** —— ``name`` / ``label`` / ``version``；
2. **我要什么配置** —— ``config_schema``（逐键声明类型、是否必填、**是否密钥**）；
3. **我能做什么** —— ``capabilities`` / ``provides_tools``。

范围（只写不决策）
------------------
网关仍在自己的接线块里逐键取值，清单**尚未参与决策**。它现在的价值是
**单一真源**：「这个平台需要哪些配置、哪些是密钥」写在插件自己家里，
而不是散落在网关的取值代码里。

两条硬规则
----------
* **只把清单声明过的键交给插件** —— 未声明的键不进插件视野（多实例隔离与
  密钥面的基础）；未声明的键只告警、不透传。
* **密钥不得有非空默认值** —— 清单里写死密钥默认值 ⇒ 加载即失败
  （凭据一律来自凭据登记，不进配置文件）。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from shepherd.plugins import PLATFORMS_DIR

logger = logging.getLogger(__name__)

#: 清单文件名（每个平台目录一份）。
MANIFEST_FILENAME = "plugin.yaml"

#: ``config_schema`` 允许的字段类型（清单只声明，解析器只认可这些）。
_FIELD_TYPES = ("str", "int", "bool", "list")

_BOOL_TRUE = ("1", "true", "yes", "on")


class ManifestError(ValueError):
    """清单本身不合法（缺字段 / 类型不对 / 密钥带了默认值）。"""


class ManifestConfigError(ValueError):
    """按清单取配置时不满足 —— 报错文案由**插件自己的清单**给出。"""


@dataclass(frozen=True)
class ConfigField:
    """清单里一个配置键的声明 · One declared config key."""

    name: str
    type: str = "str"
    required: bool = False
    default: Any = None
    secret: bool = False
    description: str = ""


@dataclass(frozen=True)
class PluginManifest:
    """一份解析好的插件清单 · A parsed plugin manifest."""

    name: str
    label: str
    version: str
    config_schema: Mapping[str, ConfigField]
    capabilities: Mapping[str, Any]
    provides_tools: tuple[str, ...]
    path: Path | None = None

    @property
    def secret_fields(self) -> tuple[str, ...]:
        """被标注为**密钥**的配置键（日志脱敏 / 审计面据此取面）。"""
        return tuple(k for k, f in self.config_schema.items() if f.secret)

    def resolve_config(self, raw: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """把「本 profile 的这份平台配置」按清单解析成插件要的字段。

        - 只保留**清单声明过**的键；未声明的键只告警、不透传；
        - 缺键 ⇒ 用清单默认值；必填且无默认值 ⇒ **明确报错**（文案来自清单）；
        - 值类型不符 ⇒ **明确报错**（配置写错不许悄悄放行）。
        """
        raw = dict(raw or {})
        unknown = sorted(set(raw) - set(self.config_schema))
        if unknown:
            logger.warning(
                "%s: 未声明的配置键被忽略 · undeclared keys ignored: %s", self.name, unknown
            )
        resolved: dict[str, Any] = {}
        missing: list[str] = []
        for key, declared in self.config_schema.items():
            if key in raw:
                resolved[key] = _coerce(key, declared, raw[key])
            elif declared.default is not None:
                resolved[key] = deepcopy(declared.default)
            elif declared.required:
                missing.append(key)
            else:
                resolved[key] = None
        if missing:
            raise ManifestConfigError(
                f"{self.label}({self.name}): 缺少必填配置 · missing required config: "
                f"{', '.join(missing)}"
            )
        return resolved


def plugin_dir(name: str) -> Path:
    """某平台的插件目录 · Directory of one platform plugin."""
    return PLATFORMS_DIR / str(name)


def load_manifest(name: str) -> PluginManifest:
    """加载并校验一个平台的 ``plugin.yaml``（缺失/不合法 ⇒ 明确报错）。"""
    path = plugin_dir(name) / MANIFEST_FILENAME
    if not path.is_file():
        raise FileNotFoundError(f"插件清单缺失 · plugin manifest not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    if not isinstance(raw, Mapping):
        raise ManifestError(f"{path}: 清单根节点必须是键值表 · root must be a mapping")
    return parse_manifest(name, raw, path=path)


def parse_manifest(name: str, raw: Mapping[str, Any], *, path: Path | None = None) -> PluginManifest:
    """纯函数解析（不碰磁盘）—— 便于测试与校验。"""
    declared_name = str(raw.get("name") or "").strip()
    if declared_name != name:
        raise ManifestError(
            f"清单 name 与目录名不一致 · manifest name mismatch: {declared_name!r} != {name!r}"
        )
    label = str(raw.get("label") or "").strip()
    if not label:
        raise ManifestError(f"{name}: 清单缺少 label · missing label")
    version = str(raw.get("version") or "").strip() or "0"

    schema_raw = raw.get("config_schema") or {}
    if not isinstance(schema_raw, Mapping):
        raise ManifestError(f"{name}: config_schema 必须是键值表 · must be a mapping")
    schema: dict[str, ConfigField] = {}
    for key, spec in schema_raw.items():
        if not isinstance(spec, Mapping):
            raise ManifestError(f"{name}.{key}: 配置声明必须是键值表 · must be a mapping")
        field_type = str(spec.get("type") or "str").strip().lower()
        if field_type not in _FIELD_TYPES:
            raise ManifestError(
                f"{name}.{key}: 未知类型 {field_type!r} · allowed: {list(_FIELD_TYPES)}"
            )
        secret = bool(spec.get("secret", False))
        default = spec.get("default")
        if secret and default not in (None, "", []):
            raise ManifestError(
                f"{name}.{key}: 密钥不得带默认值 · secret fields must not carry a default"
            )
        schema[str(key)] = ConfigField(
            name=str(key),
            type=field_type,
            required=bool(spec.get("required", False)),
            default=default,
            secret=secret,
            description=str(spec.get("description") or ""),
        )

    capabilities = raw.get("capabilities") or {}
    if not isinstance(capabilities, Mapping):
        raise ManifestError(f"{name}: capabilities 必须是键值表 · must be a mapping")

    tools_raw = raw.get("provides_tools") or []
    if isinstance(tools_raw, str) or not isinstance(tools_raw, (list, tuple)):
        raise ManifestError(f"{name}: provides_tools 必须是列表 · must be a list")
    provides_tools = tuple(str(t).strip() for t in tools_raw if str(t).strip())

    return PluginManifest(
        name=name,
        label=label,
        version=version,
        config_schema=schema,
        capabilities=dict(capabilities),
        provides_tools=provides_tools,
        path=path,
    )


def read_platform_config(
    manifest: PluginManifest, deployment: Mapping[str, Any] | None
) -> dict[str, Any]:
    """从**某个 profile** 的 ``deployment`` 里取该平台的配置。

    ``deployment`` 就是 ``profile.yaml`` 里的那一块（``{"platforms": [...],
    "<平台名>": {...}}``）—— 传谁的进来就解析谁的，天然按 profile 隔离，
    不存在跨实例共享的中间态。
    """
    block = (deployment or {}).get(manifest.name) or {}
    if not isinstance(block, Mapping):
        raise ManifestConfigError(
            f"{manifest.label}({manifest.name}): deployment.{manifest.name} 必须是键值表 · "
            "must be a mapping"
        )
    return manifest.resolve_config(block)


def _coerce(key: str, declared: ConfigField, value: Any) -> Any:
    """按声明的类型取值；类型不符 ⇒ 明确报错。"""
    kind = declared.type
    if kind == "str":
        if not isinstance(value, str):
            raise ManifestConfigError(f"{declared.name}.{key}: 需要字符串 · expected str: {value!r}")
        return value
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ManifestConfigError(f"{declared.name}.{key}: 需要整数 · expected int: {value!r}")
        return value
    if kind == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in _BOOL_TRUE
        raise ManifestConfigError(f"{declared.name}.{key}: 需要布尔值 · expected bool: {value!r}")
    # list
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str):
        return [value]
    raise ManifestConfigError(f"{declared.name}.{key}: 需要列表 · expected list: {value!r}")
