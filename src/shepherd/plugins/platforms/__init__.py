"""内置平台插件包 · Bundled platform plugins.

每个子目录 = 一个平台插件：

* ``plugin.yaml``  清单（我是谁 / 我要什么配置 / 我能做什么）
* ``__init__.py``  在导入时**登记自己**（:func:`shepherd.plugins.registry.register_platform`）

目录级发现由 :func:`shepherd.plugins.registry._ensure_discovered` 负责：
按 ``*/plugin.yaml`` 排序导入，新增一个平台 = **加一个目录**，不改核心。
"""
