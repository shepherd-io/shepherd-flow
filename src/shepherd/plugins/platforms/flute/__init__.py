"""牧笛平台插件 · Flute platform plugin —— **登记自己**。

范围
----
本目录是牧笛平台的**全部**：适配器（``adapter.py``）、出站通道（``transport.py``）、
清单（``plugin.yaml``）与登记（本文件）。核心只做两件事：**问注册表 / 调契约** ——
它不认识 ``"flute"`` 这个字符串，也不逐键解析本平台的配置（配置由清单
``config_schema`` 解析后经 :class:`~shepherd.plugins.registry.PlatformSpec` 注入）。

三个登记项（接口 I1 / I5）
-------------------------
1. ``factory``           —— 适配器工厂：**复用现成的** :func:`create_flute_adapter`
   （不再另起一套构造路径）；出站身份走**唯一出口**
   :func:`shepherd.identity.agent_id`（uid，或存量回落 ``shepherd:<profile>``），
   不再由网关 / 本文件各拼一份。
2. ``transport_factory`` —— 出站通道工厂（``DeliveryEngine`` 是唯一出口；
   插件只提供通道，不提供直发句柄）。
3. ``send_handler``      —— 工具面转发，暂留 ``None``（老路径仍是唯一出口）。

🔴 通道语义**逐字不变**：牧笛**不进** ``system_message_log`` 登记表、**不留**
``card_trace`` 卡片痕（牧笛无富形态 ⇒ 不算卡片 ⇒ 不刷屏）—— 这是按设计的语义
（``tests/test_quote_injection.py`` / ``tests/test_card_trace.py`` 守着），
搬迁只是换位置。
"""

from __future__ import annotations

from shepherd.plugins import manifest as _manifest
from shepherd.plugins.registry import Capabilities, PlatformSpec, register_platform

#: 本平台的清单（单一真源：配置键 / 能力 / 工具面都从这里取）。
MANIFEST = _manifest.load_manifest("flute")


def adapter_factory(spec: PlatformSpec):
    """造一个牧笛适配器（核心只持有工厂，不持有构造参数）。

    配置面：``spec.config`` 是**本 profile** 的 ``deployment.flute`` 块，按清单
    ``config_schema`` 解析（未声明的键不进插件视野）；缺键取清单默认值（与网关
    老路径同键同默认值）；身份走**唯一出口** :func:`shepherd.identity.agent_id`
    —— 有 ``agent.json`` ⇒ uid；没有 ⇒ 存量回落 ``shepherd:<profile>``
    （回落定义只在 ``identity.py`` 一处，本文件不再拼身份）。
    """
    from shepherd import identity as _identity
    from .adapter import create_flute_adapter

    cfg = MANIFEST.resolve_config(spec.config)
    agent_id = _identity.agent_id(spec.profile, explicit=cfg.get("agent_id") or "")
    return create_flute_adapter(
        endpoint=cfg["endpoint"],
        channels=cfg["channels"] or [],
        agent_id=agent_id,
        flute_token=cfg["flute_token"] or "",
    )


def transport_factory():
    """出站通道 —— 🔴 必须与老路径**逐字一致**（无参构造，端点仍由环境变量兜底）。"""
    from .transport import FluteTransport

    return FluteTransport()


register_platform(
    MANIFEST.name,
    adapter_factory,
    label=MANIFEST.label,
    capabilities=Capabilities.from_mapping(MANIFEST.capabilities),
    transport_factory=transport_factory,
    send_handler=None,  # 工具面转发属后续阶段：老路径仍是唯一出口
)
