"""飞书平台插件 · Feishu platform plugin —— **登记自己**。

范围（只写不决策）
------------------
只登记适配器**工厂**与出站通道**工厂**；飞书侧接线仍走老路径（模块级手工
``new`` + 网关驱动连接），注册表不参与决策。

为什么要**两个平台一起登记**：只抽一个平台的接口等于没抽 —— 抽出来的形状必须
同时对飞书成立（否则「插件化」只是给单个平台换了个写法）。
"""

from __future__ import annotations

from shepherd.plugins import manifest as _manifest
from shepherd.plugins.registry import Capabilities, PlatformSpec, register_platform

#: 本平台的清单（单一真源：配置键 / 能力 / 工具面都从这里取）。
MANIFEST = _manifest.load_manifest("feishu")


def adapter_factory(spec: PlatformSpec):
    """造一个飞书适配器（核心只持有工厂，不持有构造参数）。"""
    from shepherd.gateway.feishu_adapter import FeishuAdapter

    cfg = MANIFEST.resolve_config(spec.config)
    return FeishuAdapter(app_id=cfg["app_id"], app_secret=cfg["app_secret"])


def transport_factory():
    """出站通道 —— 🔴 必须与老路径**逐字一致**（无参构造）。"""
    from shepherd.gateway.delivery_channels import FeishuTransport

    return FeishuTransport()


register_platform(
    MANIFEST.name,
    adapter_factory,
    label=MANIFEST.label,
    capabilities=Capabilities.from_mapping(MANIFEST.capabilities),
    transport_factory=transport_factory,
    send_handler=None,  # 工具面转发属后续阶段：老路径仍是唯一出口
)
