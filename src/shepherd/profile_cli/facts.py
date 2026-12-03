"""配置键事实 · Per-key facts for ``shepherd profile get``.

一行回答四个问题（``docs/design/configuration.md`` §2.1）：

- 现在生效的值是多少？
- 它来自哪一层（L0 代码默认 / L1 defaults.yaml / L2 shared.yaml / L3 profile.yaml / L4 环境变量）？
- 改了它，什么时候生效（``reload`` 四态）？
- 有没有消费者（``refs`` 来自扫描；没有 ⇒ 死键）？

**旧键别名（弃用键）在装配层归位**：``model.compress_threshold`` 这类只读别名在运行时
会顶替新键的值（:func:`shepherd.context.window.compression_policy` 只在新键**未被显式
写过**时回看它）。读面必须说同一句话 —— 否则 ``get`` 报新键的 L0 默认值、派生行报别名
的值，用户在**同一个命令的两行**里读到两个真相。所以：

- 值来自别名 ⇒ ``origin`` 指向**别名那一层与那行**，``deprecated_alias`` 记下别名键名，
  自身那一层进 ``shadowed``；
- 新键被显式写过 ⇒ 别名被压掉，别名那条来源进 ``shadowed``（带 ``key`` 字段），
  反过来 ``get <别名>`` 标注「未生效（新键已声明）」。

🔴 本模块只**组装**事实，不做 IO 决策也不打印：``profile_cli/get.py`` 负责上屏，
``config_consumers`` 负责扫描，``CONFIG_SCHEMA`` 负责元数据，
``DEFAULT_CONFIG`` 负责默认值（唯一真源）。
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from ..config_consumers import ConsumerScan
from ..config_loader import DEFAULT_CONFIG
from ..config_schema import (
    CONFIG_SCHEMA,
    KeySpec,
    is_exempt,
    is_secret_value_key,
    schema_version,
)
from ..context.window import declared_config_paths

#: ``--json`` 契约的字段（缺一不可）· The fixed JSON field set.
#: 只增不改：``present`` / ``deprecated_alias`` / ``dynamic`` / ``note`` /
#: ``alias_of`` / ``redacted`` / ``replaced_by`` 都是追加字段，删改旧字段才是破坏契约。
JSON_FIELDS: tuple[str, ...] = (
    "key",
    "present",
    "value",
    "type",
    "origin",
    "shadowed",
    "reload",
    "processes",
    "writable_by",
    "deprecated",
    "deprecated_alias",
    "dead",
    "refs",
    "dynamic",
    "note",
    "alias_of",
    "replaced_by",
    "redacted",
)

_PY_TYPES: dict[type, str] = {
    str: "str",
    int: "int",
    float: "float",
    bool: "bool",
    list: "list",
    dict: "dict",
}


# ── 小工具 · Small helpers ───────────────────────────────────


def iter_leaves(data: Any, prefix: str = "") -> Iterator[tuple[str, Any]]:
    """``dict`` 的叶子路径（list 与标量都算叶子）· Leaf paths, lists are leaves."""
    if isinstance(data, dict):
        for key, value in data.items():
            child = f"{prefix}.{key}" if prefix else str(key)
            yield from iter_leaves(value, child)
    elif prefix:
        yield prefix, data


def lookup(data: Any, dotted: str) -> tuple[bool, Any]:
    """按点分路径取值 · Resolve a dotted path, returning ``(found, value)``."""
    current: Any = data
    for segment in dotted.split("."):
        if not isinstance(current, dict) or segment not in current:
            return False, None
        current = current[segment]
    return True, current


def type_name(value: Any, spec: KeySpec | None) -> str:
    """类型名：schema 优先，未登记则按值推断 · Schema first, inferred otherwise."""
    if spec is not None:
        return "|".join(spec.types)
    return _PY_TYPES.get(type(value), "null" if value is None else type(value).__name__)


def format_value(value: Any) -> str:
    """人类可读的值（不给字符串加引号，空串显式写成 ``""``）."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, str):
        return value if value else '""'
    return json.dumps(value, ensure_ascii=False)


def redact_entry(entry: dict | None) -> dict | None:
    """抹掉来源条目里的 ``value`` · Strip the value out of an origin entry.

    ``--json`` 的泄漏**不只在顶层 ``value``**：``origin`` 与 ``shadowed[]`` 里各带一份
    值（:func:`_origin_entry`）。凭据面三个地方都得抹，否则「顶层脱敏、来源明目张胆」。
    """
    if not isinstance(entry, dict):
        return entry
    clean = dict(entry)
    if "value" in clean:
        clean["value"] = None
    return clean


# ── 事实模型 · The fact model ─────────────────────────────────


@dataclass(frozen=True)
class KeyFact:
    """一个键的全部事实 · Everything we can say about one key."""

    key: str
    present: bool
    value: Any
    type: str
    origin: dict | None
    shadowed: tuple[dict, ...]
    reload: str | None
    processes: tuple[str, ...]
    writable_by: str | None
    deprecated: bool
    dead: bool
    refs: tuple[str, ...]
    note: str = ""
    dynamic: bool = False
    alias_of: str | None = None
    #: 语义替换目标（``alias_of`` 之外的另一种弃用：值语义变了）· Semantic replacement.
    replaced_by: str | None = None
    #: 生效值实际来自哪个**旧键别名**（无别名 ⇒ ``None``）· Deprecated source key.
    deprecated_alias: str | None = None
    #: 本键自己是旧别名，且新键已被显式声明 ⇒ 本键的值**不参与运行时**。
    superseded: bool = False

    # ── 上屏 ──
    @property
    def effective_reload(self) -> str:
        """**实际**生效时机：死键不论声明什么，改了都不生效."""
        if self.dead:
            return "never" if self.reload in (None, "never") else f"never（声明 {self.reload}）"
        return self.reload or "?"

    def human_line(self) -> str:
        """一行事实：``key = value [层 path] 生效: X 可写: Y``（+ 标记）."""
        if self.redacted:
            return (
                f"{self.key} = ***（已脱敏；来源 {self._origin_text()}）"
                f" 生效: {self.effective_reload}"
                f" 可写: {self.writable_by or '?'}"
                f"{self._marks()}"
            )
        return (
            f"{self.key} = {format_value(self.value) if self.present else '(未设置)'}"
            f" [{self._origin_text()}]"
            f" 生效: {self.effective_reload}"
            f" 可写: {self.writable_by or '?'}"
            f"{self._marks()}"
        )

    # ── 脱敏 · Redaction ──
    @property
    def redacted(self) -> bool:
        """值**本身**是密钥 ⇒ 不上屏、不进 JSON（读面唯一判据）.

        用 :func:`shepherd.config_schema.is_secret_value_key`：``*_env`` 是**引用**
        （值是变量名），不脱敏 —— 「这台机器去哪个变量取 key」正是 ``get`` 该回答的
        问题之一。判据只看键名、**不看值**：靠「值看起来像密钥」脱敏等于把判决权交给
        攻击者（短令牌 / 纯字母令牌就漏了）。
        """
        return self.present and is_secret_value_key(self.key)

    @property
    def shown_value(self) -> Any:
        """可上屏的值（凭据面 ⇒ ``None``）· Value safe to print."""
        return None if self.redacted else self.value

    def _origin_text(self) -> str:
        if self.origin is None:
            return "未设置" if not self.present else "来源未记录"
        layer = self.origin.get("layer") or "?"
        if self.origin.get("env"):
            return f"{layer} {self.origin['env']}"
        return f"{layer} {self.origin.get('path') or '-'}"

    @property
    def origin_text(self) -> str:
        """来源层 + 路径（人读）· Origin layer + path, for human-facing one-liners."""
        return self._origin_text()

    def _marks(self) -> str:
        marks: list[str] = []
        if self.dead:
            marks.append("· 死键（无消费者）")
        elif not self.refs and self.dynamic:
            marks.append("· 动态读取（块级变量键，无精确行号）")
        if self.deprecated:
            target = self.alias_of or self.replaced_by
            marks.append(f"· 已弃用 → {target}" if target else "· 已弃用")
        if self.superseded:
            marks.append("· 未生效（新键已声明）")
        if self.deprecated_alias:
            marks.append(f"← 旧键别名（已弃用）: {self.deprecated_alias}")
        return ("  " + " ".join(marks)) if marks else ""

    # ── JSON ──
    def to_json(self) -> dict:
        """``--json`` 的固定字段 + ``schema_version``（凭据面全抹值）."""
        redacted = self.redacted
        origin = redact_entry(self.origin) if redacted else self.origin
        shadowed = (
            [redact_entry(entry) for entry in self.shadowed]
            if redacted
            else list(self.shadowed)
        )
        return {
            "key": self.key,
            "present": self.present,
            "value": None if redacted else self.value,
            "type": self.type,
            "origin": origin,
            "shadowed": shadowed,
            "reload": self.reload,
            "processes": list(self.processes),
            "writable_by": self.writable_by,
            "deprecated": self.deprecated,
            "deprecated_alias": self.deprecated_alias,
            "dead": self.dead,
            "refs": list(self.refs),
            "dynamic": self.dynamic,
            "note": self.note,
            "alias_of": self.alias_of,
            "replaced_by": self.replaced_by,
            "redacted": redacted,
            "schema_version": schema_version(),
        }


# ── 组装 · Assembly ──────────────────────────────────────────


def _origin_entry(layer: str, label: str, value: Any) -> dict:
    entry: dict[str, Any] = {
        "layer": layer,
        "path": None,
        "env": None,
        "value": value,
    }
    if layer == "L4":
        entry["env"] = label
    else:
        entry["path"] = label
    return entry


def is_dead(key: str, refs: tuple[str, ...], scan: ConsumerScan) -> bool:
    """没有消费者 ⇒ 死键；但**豁免命名空间**与**块级变量键**不判死.

    - 豁免命名空间（``providers.*`` / ``profile.*`` / ``deployment.<platform>.*`` …）
      按动态键查找，扫描**看不见**消费者 —— 判死就是错告。
    - 块被 ``.get(变量)`` 整体读取（如 ``tools.file_read``）⇒ 无法证明没人读。
    """
    if refs:
        return False
    if scan.is_dynamic(key):
        return False
    return not is_exempt(key)


def alias_keys_of(key: str) -> tuple[str, ...]:
    """把 ``key`` 当新真源的旧键（schema 里 ``alias_of == key``）· Deprecated aliases."""
    return tuple(name for name, spec in CONFIG_SCHEMA.items() if spec.alias_of == key)


def _alias_entry(alias: str, origins: Mapping[str, list[tuple[str, str, Any]]]) -> dict | None:
    """别名的生效来源条目（多一层时取**最后一层**，与合并口径一致）.

    条目多一个 ``key`` 字段：``shadowed`` 里混着「别的键」时，不标出是谁就没法核对。
    """
    entries = list(origins.get(alias) or [])
    if not entries:
        return None
    entry = _origin_entry(*entries[-1])
    entry["key"] = alias
    return entry


def _live_alias(
    aliases: tuple[str, ...],
    merged: Mapping[str, Any],
) -> str | None:
    """实际供值的旧别名 · The alias that actually supplies the value.

    与运行时同一判据（:func:`shepherd.context.window.compression_policy`）：别名在合并
    配置里**有值**（非 ``None``）就参与；多个别名同时有值时按 schema 顺序取第一个
    —— 与运行时「先看谁」的顺序一致（目前只有一个别名，这条只为不埋歧义）。
    """
    for alias in aliases:
        found, value = lookup(merged, alias)
        if found and value is not None:
            return alias
    return None


def build_fact(
    key: str,
    merged: Mapping[str, Any],
    origins: Mapping[str, list[tuple[str, str, Any]]],
    scan: ConsumerScan,
) -> KeyFact:
    """组装一个键的事实 · Build one key's fact."""
    spec = CONFIG_SCHEMA.get(key)
    declared = declared_config_paths(origins)
    present, value = lookup(merged, key)
    entries = list(origins.get(key) or [])
    origin = _origin_entry(*entries[-1]) if entries else None
    shadowed = [_origin_entry(*entry) for entry in entries[:-1]]
    deprecated_alias: str | None = None
    superseded = False

    aliases = alias_keys_of(key)
    if aliases:
        # 新键被**显式写过**（任意非 L0 层）⇒ 别名不参与 —— 与运行时判据逐字一致。
        live = None if key in declared else _live_alias(aliases, merged)
        if live is not None:
            alias_origin = _alias_entry(live, origins)
            if alias_origin is not None:
                # 值来自别名：本键自己的层（通常是 L0 默认值）全部被压掉，
                # origin 指向**别名那一层与那行**，绝不报新键自己的默认值。
                alias_shadowed = [
                    dict(_origin_entry(*entry), key=live)
                    for entry in (origins.get(live) or [])[:-1]
                ]
                shadowed = [
                    _origin_entry(*entry) for entry in entries
                ] + alias_shadowed
                found_alias, alias_value = lookup(merged, live)
                present, value = found_alias, alias_value
                origin = alias_origin
                deprecated_alias = live
        else:
            # 新键赢：声明过的别名被压掉，进 shadowed 留痕（带 key 便于核对）
            for alias in aliases:
                if alias not in declared:
                    continue
                alias_origin = _alias_entry(alias, origins)
                if alias_origin is not None:
                    shadowed.append(alias_origin)
    elif spec is not None and spec.alias_of and present and spec.alias_of in declared:
        # 本键自己是旧别名，而新真源已被显式声明 ⇒ 本键的值不参与运行时（说清楚，
        # 否则这一行报的旧值会变成另一个「看起来对、其实不对」的数）。
        target_origin = _alias_entry(spec.alias_of, origins)
        if target_origin is not None:
            shadowed.append(target_origin)
            superseded = True
    elif spec is not None and spec.replaced_by and present and spec.replaced_by in declared:
        # 语义替换（值语义不同，不能做值别名）：新键已声明 ⇒ 本键的值同样不参与运行时
        # （与运行时优先级一致，例：``_resolve_flute_token`` 里 ``_env`` 赢过明文）。
        superseded = True

    refs = tuple(scan.refs_for(key))
    return KeyFact(
        key=key,
        present=present,
        value=value,
        type=type_name(value, spec),
        origin=origin,
        shadowed=tuple(shadowed),
        reload=spec.reload if spec else None,
        processes=tuple(spec.processes or ()) if spec else (),
        writable_by=spec.writable_by if spec else None,
        deprecated=bool(spec.deprecated) if spec else False,
        dead=is_dead(key, refs, scan),
        refs=refs,
        note=spec.note if spec else "",
        dynamic=scan.is_dynamic(key),
        alias_of=spec.alias_of if spec else None,
        replaced_by=spec.replaced_by if spec else None,
        deprecated_alias=deprecated_alias,
        superseded=superseded,
    )


def subtree_keys(prefix: str, merged: Mapping[str, Any]) -> list[str]:
    """``prefix`` 之下**合并配置里**的叶子键 · Leaves under a prefix (merged config)."""
    found, node = lookup(merged, prefix)
    if not found:
        return []
    if not isinstance(node, dict):
        return [prefix]
    return [dotted for dotted, _ in iter_leaves(node, prefix)]


def schema_keys_under(prefix: str) -> list[str]:
    """``prefix`` 之下 schema 登记的键 · Schema keys under a prefix."""
    head = prefix + "."
    return [key for key in CONFIG_SCHEMA if key.startswith(head)]


def all_schema_keys() -> list[str]:
    """schema 全量键（排序）· Every declared key, sorted."""
    return sorted(CONFIG_SCHEMA)


def default_value(key: str) -> tuple[bool, Any]:
    """``DEFAULT_CONFIG`` 里的默认值（schema 不存值）· Default from the single source."""
    return lookup(DEFAULT_CONFIG, key)
