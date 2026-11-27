"""兼容别名（deprecated）：``shepherd.tools.story`` 即 :mod:`shepherd.tools.issue`。

直接替换 ``sys.modules`` 条目（而不是再包一层）——这样旧路径拿到的是**同一个模块对象**，
monkeypatch / 模块级状态与真实实现共享，不会出现「patch 了壳、实现没变」。
"""

import sys

from . import issue as _impl

sys.modules[__name__] = _impl
