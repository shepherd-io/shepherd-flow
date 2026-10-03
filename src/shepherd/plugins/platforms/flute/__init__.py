"""牧笛平台插件 · Flute platform plugin —— **登记自己**。

范围（只写不决策）
------------------
这里只做两件事：把适配器**工厂**与出站通道**工厂**登记进注册表。**接线仍走
老路径**（网关自己 ``new`` 适配器、自己驱动连接），注册表不参与任何决策；
唯一允许的消费点是 ``delivery_channels.default_transport_factory`` 的查表分支。

适配器与通道本体**不在本目录**：搬运属后续阶段（先把登记骨架立起来），
因此两个工厂都**延迟导入**老位置，既不改老代码，也不在导入插件时付重依赖成本。
"""

from __future__ import annotations

from shepherd.plugins import manifest as _manifest
from shepherd.plugins.registry import Capabilities, PlatformSpec, register_platform

#: 本平台的清单（单一真源：配置键 / 能力 / 工具面都从这里取）。
MANIFEST = _manifest.load_manifest("flute")


def adapter_factory(spec: PlatformSpec):
    """造一个牧笛适配器（核心只持有工厂，不持有构造参数）。"""
    from shepherd.gateway.flute_adapter import FluteAdapter

    cfg = MANIFEST.resolve_config(spec.config)
    agent_id = cfg.get("agent_id") or f"shepherd:{spec.profile or 'unknown'}"
    return FluteAdapter(
        endpoint=cfg["endpoint"],
        channels=cfg["channels"] or [],
        agent_id=agent_id,
        flute_token=cfg["flute_token"] or "",
    )


def transport_factory():
    """出站通道 —— 🔴 必须与老路径**逐字一致**（无参构造，端点仍由环境变量兜底）。"""
    from shepherd.gateway.delivery_channels import FluteTransport

    return FluteTransport()


register_platform(
    MANIFEST.name,
    adapter_factory,
    label=MANIFEST.label,
    capabilities=Capabilities.from_mapping(MANIFEST.capabilities),
    transport_factory=transport_factory,
    send_handler=None,  # 工具面转发属后续阶段：老路径仍是唯一出口
)
