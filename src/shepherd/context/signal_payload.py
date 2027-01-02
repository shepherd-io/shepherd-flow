"""解包 ``write_signal`` 写入 ``memories.object`` 的 ``{"s", "p"}`` 信封。

``ContextSignal.to_memory_payload`` 在带 payload 时把摘要与附加数据打包成
JSON 信封（``{"s": summary, "p": payload}``）。注入面只该展示摘要 ``s``——
直接把信封打印进提示词会把 ``p`` 的转义 JSON 也塞进去。

本模块只做纯文本解包（不截断、不脱敏；展示面已有脱敏），并且**绝不丢数据**：
无信封 / 解析失败 / 非 dict / dict 无 ``s``（含只有 ``p``）一律原样返回。
"""

from __future__ import annotations

import json
from typing import Any


def unwrap_signal_object(obj: Any) -> str:
    """把 ``write_signal`` 的 JSON 信封解包为摘要字符串。

    - 非字符串：``str(obj)``；
    - 可解析为 dict 且 ``"s"`` 的值是字符串（含空串）⇒ 返回该字符串；
    - 解析失败、解析结果不是 dict、dict 无 ``"s"``、或 ``s`` 非字符串
      ⇒ 原样返回（不丢数据）；
    - 幂等：对纯文本/已解包的结果再次调用返回同一字符串。
    """
    if not isinstance(obj, str):
        return str(obj)
    try:
        parsed = json.loads(obj)
    except (json.JSONDecodeError, TypeError, ValueError):
        return obj
    if isinstance(parsed, dict) and "s" in parsed:
        summary = parsed["s"]
        if isinstance(summary, str):
            return summary
    return obj
