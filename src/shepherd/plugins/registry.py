"""平台注册表 · Platform registry —— 插件**登记自己**，核心**不认识平台名**。

范围（只写不决策）
------------------
本模块把 ``feishu`` / ``flute`` 两个平台**登记进去**，但**接线仍走老路径**：
网关一行不动，注册表不参与任何运行时决策。唯一允许的消费点是
:func:`shepherd.gateway.delivery_channels.default_transport_factory` ——
「查表 + 老 if/else 兜底」，兜底分支逐字保留（见那里的注释）。

为什么要有它
------------
现状是「应用内模块化 + 硬编码接线」：网关字面量 ``import`` + 手工 ``new``，
核心到处认识 ``"flute"`` 这个字符串，于是「新增一个平台」要改多处。注册表把
「平台由谁组装、谁认识它」从**代码**搬到**数据**（清单 + 登记）：核心只问注册表、
只调契约。

三条纪律
--------
1. **未登记即报错** —— :class:`UnregisteredPlatformError`，不得静默回落；
2. **``platform_of`` fail-closed** —— 认不出平台就**拒**，绝不猜（历史上把牧笛
   会话 id 交给别的平台发送接口 ⇒ ``400 invalid receive_id``）；
3. **全局单例 ⇒ 必须能重置** —— :func:`reset_for_tests`，否则测试相互串味。
"""

from __future__ import annotations

import importlib
import logging
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from shepherd.plugins import PLATFORMS_DIR

logger = logging.getLogger(__name__)

#: 内置平台插件包（发现时按 ``<package>.<平台名>`` 导入）。
_PLUGIN_PACKAGE = f"{__package__}.platforms"


class UnregisteredPlatformError(LookupError):
    """平台名没有登记 —— **fail-closed**：认不出就拒，绝不猜。"""


class PluginLoadError(RuntimeError):
    """内置平台插件加载失败 —— 不静默吞掉（否则表现成「平台凭空消失」）。"""


# ── 能力声明（I8 的词汇表；本卡只登记，判定仍走老路径）─────────────────


_BOOL_CAPABILITIES = ("rich", "reaction", "edit", "progress", "threading")
_INT_CAPABILITIES = ("edit_limit", "max_len")


@dataclass(frozen=True)
class Capabilities:
    """平台能力声明 · Platform capabilities.

    上层只说**意图**，平台能力由**声明**给出 —— 目的就是去掉核心里的
    ``platform == "某平台"`` 判断。``edit_limit`` / ``max_len`` 取 ``0`` 表示
    **未知 / 不设限**（与既有 ``PlatformAdapter.edit_max_per_message`` 同口径）。
    """

    rich: bool = False
    reaction: bool = False
    edit: bool = False
    edit_limit: int = 0
    progress: bool = False
    threading: bool = False
    max_len: int = 0

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> Capabilities:
        """从清单的 ``capabilities:`` 块构造；缺键取保守默认（= 能力不足）。"""
        raw = raw or {}
        declared = set(_BOOL_CAPABILITIES) | set(_INT_CAPABILITIES)
        unknown = sorted(set(raw) - declared)
        if unknown:
            logger.warning("未知能力名被忽略 · unknown capability names ignored: %s", unknown)
        values: dict[str, Any] = {}
        for name in _BOOL_CAPABILITIES:
            if name in raw:
                values[name] = bool(raw[name])
        for name in _INT_CAPABILITIES:
            if name in raw:
                try:
                    values[name] = int(raw[name])
                except (TypeError, ValueError):
                    logger.warning("能力值不是整数，按未知(0)处理 · %s=%r", name, raw[name])
        return cls(**values)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


# ── 登记项 ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PlatformSpec:
    """「**本 profile 的这一份**平台配置」—— 交给插件工厂的输入。

    ``profile`` 让插件知道「这是哪个 profile 的这一份配置」（身份不在这里拼 ——
    出站身份一律走 :func:`shepherd.identity.agent_id`）；``config`` 是**插件清单
    声明过的**字段（解析由插件自己完成）。
    """

    name: str
    profile: str = ""
    config: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PlatformEntry:
    """一条平台登记 · One registered platform."""

    name: str
    label: str
    capabilities: Capabilities
    factory: Callable[[PlatformSpec], Any]
    transport_factory: Callable[[], Any]
    send_handler: Callable[..., Awaitable[str]] | None = None

    def build(self, *, profile: str = "", config: Mapping[str, Any] | None = None) -> Any:
        """按 spec 造一个适配器（核心只持有**工厂**，不持有构造参数）。"""
        return self.factory(PlatformSpec(self.name, profile, dict(config or {})))


_PLATFORMS: dict[str, PlatformEntry] = {}
_discovered = False


# ── 登记 / 查询 ───────────────────────────────────────────────────────


def register_platform(
    name: str,
    factory: Callable[[PlatformSpec], Any],
    *,
    label: str,
    capabilities: Capabilities | Mapping[str, Any],
    transport_factory: Callable[[], Any],
    send_handler: Callable[..., Awaitable[str]] | None = None,
) -> None:
    """登记一个平台 · Register one platform.

    参数逐字对齐接口约定：

    - ``factory``：适配器**工厂**（``PlatformSpec -> PlatformAdapter``）；
    - ``transport_factory``：出站通道工厂（``() -> DeliveryTransport``）；
    - ``send_handler``：工具面转发（暂不启用，留 ``None`` —— 老路径仍是唯一出口）。

    同名重复登记 ⇒ **覆盖**并记一条 debug（模块重载 / 测试重置后重新发现会
    走到这里，重复不是缺陷）；**参数不合法 ⇒ 立即抛错**（登记期错误比运行期
    静默失效便宜得多）。
    """
    key = _normalize_name(name)
    if not key:
        raise ValueError("平台名不得为空 · platform name must not be empty")
    if not callable(factory):
        raise TypeError(f"{key}: factory 必须可调用 · must be callable")
    if not callable(transport_factory):
        raise TypeError(f"{key}: transport_factory 必须可调用 · must be callable")
    if not (label or "").strip():
        raise ValueError(f"{key}: label 不得为空 · label must not be empty")
    if send_handler is not None and not callable(send_handler):
        raise TypeError(f"{key}: send_handler 必须可调用或为 None")
    caps = (
        capabilities
        if isinstance(capabilities, Capabilities)
        else Capabilities.from_mapping(capabilities)
    )
    if key in _PLATFORMS:
        logger.debug("平台重复登记，后者覆盖 · platform re-registered: %s", key)
    _PLATFORMS[key] = PlatformEntry(
        name=key,
        label=label.strip(),
        capabilities=caps,
        factory=factory,
        transport_factory=transport_factory,
        send_handler=send_handler,
    )


def get_platform(name: str) -> PlatformEntry:
    """取一条登记；**未登记明确报错**（不得静默回落）。"""
    _ensure_discovered()
    key = _normalize_name(name)
    entry = _PLATFORMS.get(key)
    if entry is None:
        raise UnregisteredPlatformError(
            f"平台未登记 · platform not registered: {name!r}"
            f"（已登记：{sorted(_PLATFORMS)}）"
        )
    return entry


def registered_platforms() -> list[str]:
    """已登记的平台名（排序）—— 排查与测试用。"""
    _ensure_discovered()
    return sorted(_PLATFORMS)


def enabled_platforms(spec: Mapping[str, Any] | list[str] | tuple[str, ...] | None) -> list[str]:
    """清单声明的启用平台 ∩ 已登记平台（按声明顺序去重）。

    ``spec`` = 某个 profile 的 ``deployment`` 配置（``{"platforms": [...]}``），
    也接受直接给平台名序列。**未登记的名字明确报错** —— 「配置里写了但没生效」
    不许伪装成「这个平台本来就没功能」。
    """
    declared = _declared_platforms(spec)
    result: list[str] = []
    for raw in declared:
        key = _normalize_name(raw)
        if not key:
            continue
        get_platform(key)
        if key not in result:
            result.append(key)
    return result


def platform_of(msg: Any) -> str:
    """判定一条消息来自哪个平台 —— **fail-closed：认不出就拒，绝不猜**。

    只认**显式**声明（``InboundMessage.platform`` / 字典的 ``platform`` 键）；
    认不出（缺字段 / 空值 / 未登记的平台名）一律抛
    :class:`UnregisteredPlatformError`，绝不按载荷形态猜平台。
    """
    candidate = _platform_candidate(msg)
    if not candidate:
        raise UnregisteredPlatformError(
            "无法判定消息来自哪个平台（fail-closed：认不出就拒）· "
            f"cannot determine platform from {type(msg).__name__}"
        )
    get_platform(candidate)  # 未登记 ⇒ 同样明确报错
    return _normalize_name(candidate)


# ── 测试支持 ──────────────────────────────────────────────────────────


def reset_for_tests() -> None:
    """清空登记并允许重新发现 —— 防测试串味（全局单例的必备出口）。

    清空后下一次查询会**重新发现**内置插件，因此调用方不需要手动回填。
    """
    global _discovered
    _PLATFORMS.clear()
    _discovered = False


# ── 内部 ──────────────────────────────────────────────────────────────


def _normalize_name(name: Any) -> str:
    return str(name or "").strip().lower()


def _declared_platforms(spec: Any) -> list[str]:
    if spec is None:
        return []
    if isinstance(spec, Mapping):
        return list(spec.get("platforms") or [])
    if isinstance(spec, (list, tuple, set)):
        return list(spec)
    raise TypeError(
        f"spec 必须是 deployment 配置或平台名序列 · expected mapping or sequence: "
        f"{type(spec).__name__}"
    )


def _platform_candidate(msg: Any) -> str:
    """取**显式**平台声明；取不到返回空串（由 ``platform_of`` 决定拒绝）。"""
    if isinstance(msg, str):
        # 裸字符串不构成「消息来自哪个平台」的证据（可能是投递目标串）。
        return ""
    if isinstance(msg, Mapping):
        value = msg.get("platform")
    else:
        value = getattr(msg, "platform", None)
    return "" if value is None else str(value).strip()


def _ensure_discovered() -> None:
    """首次查询时导入内置平台插件（插件在自己的 ``__init__`` 里登记）。

    先置位再导入 ⇒ 发现过程中再次进入直接返回（登记不依赖发现，无递归）。
    插件导入失败 **不静默**：包成 :class:`PluginLoadError` 抛出。

    ``reset_for_tests`` 之后重新发现时**重执行**插件模块体 —— 否则会命中
    ``sys.modules`` 缓存，登记不发生（表现成「重置后平台凭空消失」）。
    """
    global _discovered
    if _discovered:
        return
    _discovered = True
    if not PLATFORMS_DIR.is_dir():
        logger.warning("内置平台插件目录缺失 · platforms dir missing: %s", PLATFORMS_DIR)
        return
    for manifest_path in sorted(PLATFORMS_DIR.glob("*/plugin.yaml")):
        module_name = f"{_PLUGIN_PACKAGE}.{manifest_path.parent.name}"
        try:
            cached = sys.modules.get(module_name)
            if cached is not None:
                importlib.reload(cached)
            else:
                importlib.import_module(module_name)
        except Exception as exc:
            # 不静默：任何插件加载失败都包成显式错误抛出（否则表现成「平台凭空消失」）。
            # 此处不挂 noqa：本项目未启用「盲 except」规则，挂上反而成为未使用的抑制指令。
            raise PluginLoadError(
                f"平台插件加载失败 · plugin load failed: {module_name}: {exc}"
            ) from exc
