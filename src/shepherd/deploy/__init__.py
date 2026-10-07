"""部署供给 · Deployment provisioning.

按实例参数产出并安装**服务定义**（systemd 用户级单元），把「实例怎么常驻」
从手工层挪进代码层。

- 生成器与安装入口：``src/shepherd/deploy/service_unit.py``

Design: docs/design/configuration.md
"""
