"""模块级惰性再导出 · Module-level lazy re-exports (PEP 562).

为什么需要它
    包的 ``__init__`` 若 eager 导入子模块，那么**任何**对包内其它子模块的 import
    都会顺带把那些依赖一起拉进来：``import shepherd.providers.model_catalog``
    实际先执行 ``shepherd/providers/__init__.py`` ⇒ 以前的 ``adapters``（顶层
    ``import httpx``）跟着进来。轻消费者（窗口解析 / 配置校验 / 启动播报）因此被
    重依赖拖住 —— 在没有 ``httpx`` 的解释器上直接 ``ModuleNotFoundError``。

    这不是「优化」而是**依赖边界**：谁 import 了什么，必须只由那个模块自己决定。
    PEP 562 的模块级 ``__getattr__`` 让「包对外还导出这些名字」与「现在不导入」
    同时成立。

用法
    在包 ``__init__`` 里给出一张 ``名字 → 子模块`` 的映射，装上工厂返回的
    ``__getattr__``：

        _EXPORTS = {"Provider": "shepherd.providers._registry", ...}
        __getattr__ = lazy_getattr(__name__, _EXPORTS)

    ``__all__`` / ``dir()`` / ``from pkg import name`` / ``pkg.name`` 四条对外
    契约都不变；首次访问后值被**缓存**到模块命名空间（后续访问走普通属性查找）。
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable, Mapping
from typing import Any


def lazy_getattr(
    module_name: str, exports: Mapping[str, str]
) -> Callable[[str], Any]:
    """造一个模块级 ``__getattr__`` · Build a PEP 562 module ``__getattr__``.

    ``exports`` = ``名字 → 提供它的子模块``（子模块名自身也可以出现在表里，
    这样 ``pkg.submodule`` 的属性访问行为与 eager 时代一致）。

    未登记的名字一律 ``AttributeError`` —— 与「模块里没有这个属性」同语义
    （``hasattr`` / ``getattr(..., default)`` 因此不会被悄悄骗过）。
    """

    def __getattr__(name: str) -> Any:
        target = exports.get(name)
        if target is None:
            raise AttributeError(f"module {module_name!r} has no attribute {name!r}")
        value = getattr(importlib.import_module(target), name)
        # 缓存进模块命名空间：第二次访问不再走 __getattr__（也避免重复 import 判定）。
        vars(sys.modules[module_name])[name] = value
        return value

    return __getattr__
