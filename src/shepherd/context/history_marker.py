"""会话历史的读时归一化标记（共享给网关与上下文校验器）。

设计文档 · Design: docs/design/core-loop.md（上下文完整性不变量 P1 — model-visible means logged）

为什么抽出来：``gateway.core.SessionManager.load_messages`` 读旧行时会把
``(Agent error: …)`` 换成规范化标记，而 ``context.checker`` 读的是同一张
``messages`` 表的原始行 —— 两边**读视图不一致** ⇒ 模型请求里的标记在日志里
找不到，规则 A 每轮误报 completeness。共享本模块 ⇒ 同一常量、同一判据、
同一归一化函数，两处不再各自维护一份实现。

只做**读时**归一化：不改 ``messages`` 表里的存量行（不给旧库做不可逆改写）。
"""

from __future__ import annotations

from typing import Any

#: 失败回合写入会话历史的**规范化标记**（GitHub #555 P2）· Normalized history marker.
#:
#: 原始 ``(Agent error: …)`` 文本**不再**进 ``messages``：那段原始异常带着 provider
#: 的 JSON、不是给模型看的对话，回灌下一轮只会给它一个「错误文本当回答」的样本，
#: 还会跟着压缩 / 摘要一路传下去。标记是短的、稳定的，且保留 ``(Agent error:`` 前缀
#: ⇒ :func:`is_agent_error_text` 的既有判据（不补 ✅ / 不再发回落）对它照旧成立
#: —— 库里**存量**的原始错误行（#555 之前落库的）读出来也映射成它（见
#: ``gateway.core.SessionManager.load_messages`` 与 ``context.checker._load_log_messages``）。
AGENT_ERROR_HISTORY_MARKER = "(Agent error: turn aborted; details were not kept)"


def is_agent_error_text(text: Any) -> bool:
    """Agent 异常 fallback 判定：异常回复不加 ✅（错误消息带打勾是语义错误）。

    原 ``gateway.core._is_agent_error_text`` 逻辑逐字迁移；非字符串（如 block
    列表 / ``None``）一律不是错误文本。
    """
    if not isinstance(text, str):
        return False
    t = text.lstrip()
    return t.startswith(("(Agent error:", "(Agent retry error:"))


def normalize_history_content(role: Any, content: Any) -> Any:
    """历史消息的读时归一化：assistant 的旧错误行 ⇒ 规范化标记；其余原样。

    仅当 ``role == "assistant"`` 且 :func:`is_agent_error_text` 成立时替换；
    其余 role（含 user 恰好说了 ``(Agent error: …)``）与正常正文逐字不动。
    供 ``load_messages`` 与 checker 的日志读视图共用（同一读视图才可比）。
    """
    if role == "assistant" and is_agent_error_text(content):
        return AGENT_ERROR_HISTORY_MARKER
    return content
