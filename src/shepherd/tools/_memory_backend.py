"""共享记忆后端 getter — ``remember`` 与 ``memory_search`` 的唯一后端工厂.

为什么要抽出来（``docs/design/memory-retrieval-governance.md`` §2.2.5）：两个工具
都要「按统一库路径出口 + 进程内按路径复用后端 + 失败打 stderr 返回 None」这套装配。
各抄一份就是「两个工具各连各的库」的种子 —— 归属不同步、缓存不共享、报错口径分叉。

模块名带下划线：这是**内部共享 helper**，不是工具（不进注册表、不进声明表）。
"""

from __future__ import annotations

import sys
from typing import Callable

from ..memory_backend import MemoryBackend

#: 进程内按库路径复用的后端（装配处注入的 getter 用它）·
#: Backends reused per DB path inside one process.
#:
#: 为什么缓存：装配注册表是**每轮消息**一次（``core/loop.py::_apply_tool_visibility``），
#: 每次 new 一个 ``ImprintBackend`` 会把首启迁移 + DDL（``bootstrap_memory_db`` 带
#: flock）搬到每条消息的路径上。键用**解析后的库路径**：测试用
#: ``SHEPHERD_DB_PATH`` 钉临时库 ⇒ 路径一变自然换实例，不串库。
#:
#: 注意这**不是**「工具持有全局状态」：缓存的是后端资源（与网关自己那份同源），
#: 归属（``agent_profile``）仍然逐实例闭包持有。
_BACKENDS_BY_PATH: dict[str, MemoryBackend] = {}


def default_backend_getter(tag: str = "memory-backend") -> Callable[[], MemoryBackend | None]:
    """装配处用的后端 getter（回调范式）· Default backend getter.

    库路径走**统一出口** ``paths.get_memory_db_path()``（与网关、上下文注入、
    刻印闸门同一个真源），不在这里手拼 ``~/.shepherd``。

    失败形态是**吭声**：初始化炸掉 ⇒ 打一行 stderr 并返回 ``None``（handler 会
    把「后端不可用」原样回给模型），绝不静默变成「看起来查了、其实没查」。

    Args:
        tag: stderr 日志前缀（哪个工具在用这个后端）· Log prefix.
    """

    def _get() -> MemoryBackend | None:
        try:
            from ..paths import get_memory_db_path

            path = get_memory_db_path()
            backend = _BACKENDS_BY_PATH.get(path)
            if backend is None:
                from ..memory_backend import ImprintBackend

                backend = ImprintBackend(db_path=path)
                _BACKENDS_BY_PATH[path] = backend
            return backend
        except Exception as exc:  # noqa: BLE001 - 未接线/建库失败都要吭声且不抛
            print(
                f"[{tag}] ⚠️ 记忆后端不可用（已接线但没有后端）: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return None

    return _get
