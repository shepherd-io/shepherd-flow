"""插件骨架 · Plugin skeleton —— 平台**登记自己**，核心**不认识平台名**。

目录约定
--------
::

    shepherd/plugins/
        registry.py        平台注册表（登记 / 查询 / fail-closed 判定）
        manifest.py        清单（plugin.yaml）解析、校验与按 profile 取值
        platforms/<name>/
            plugin.yaml    清单：我是谁 / 我要什么配置 / 我能做什么
            __init__.py    **调 register_platform 登记自己**

范围（本卡 · 只写不决策）
-------------------------
两个内置平台（``feishu`` / ``flute``）被登记进来，但**接线仍走老路径**：
网关一行不动，注册表不参与任何运行时决策。唯一允许的消费点是
``shepherd.gateway.delivery_channels.default_transport_factory``
——「查表 + 老 if/else 兜底」，兜底分支逐字保留。
"""

from __future__ import annotations

from pathlib import Path

#: 内置平台插件目录 —— 每个子目录一份 ``plugin.yaml`` + 一个 ``__init__.py``。
#: 注册表的发现与清单的加载**共用同一个出口**（此处），避免两处各写一遍路径。
PLATFORMS_DIR = Path(__file__).resolve().parent / "platforms"
