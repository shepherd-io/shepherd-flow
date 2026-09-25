"""卡片发送留痕 · Card-send trace —— 「但凡卡片发送也留痕，待排查」。

为什么 · Why:

  出站卡片（非本体消息 / 分身汇报 / 终态通知 / 审批卡 …）发出后**后端查不出**：
  ``journalctl`` 里看不到「发了哪几张 / 内容是什么 / 发给谁」⇒ 现象无法核实、
  「同一条内容发了好几遍」既无法证实也无法复盘。本模块把「一张卡片已出站」
  这件事打成**一行**结构化留痕（旁路，只做加法）。

纪律 · Discipline:

  - **一条留痕 = 一张卡片**：成功打一行；**失败也打一行**（带原因，不得静默）。
  - 出现**重试**也只留一行（读的是最终结果，不是每一次尝试）。
  - 字段**固定顺序** ⇒ 一条命令可统计::

        journalctl -u <网关单元> --since "-1h" | grep '\\[card\\]'
        journalctl -u <网关单元> --since "-1h" | grep '\\[card\\]' | grep -c 'result=ok'

  - 🔴 红线：**不落真实会话 id**（遮蔽成 ``oc_***#<短哈希>``）、**不落正文全文**
    （只落「长度@摘要哈希」⇒ 可判「是否重复内容」）。错误原因里混进的会话 id
    会被一并遮蔽。
  - 留痕是**旁路**：任何失败都不得影响投递本身（``note`` 自身不抛异常）。

注意 · Not a user-facing message:

  留痕进的是**服务日志**（stdout ⇒ journald），不是发给人类的飞书消息
  ⇒ 不走 ``locales``（与既有 ``[report-card]`` / ``[delivery]`` 同一纪律）。

字段 · Fields::

    [card] <类型> 已发出 card=<卡片id> → chat=<遮蔽会话> topic=<yes/no>
           src=<来源> byline=<署名> digest=<长度@指纹> result=<ok|fail|fallback>
           reason=<原因> form=<形态> (agent=<profile>)

    · 类型：``non_self``（非本体消息）/ ``report``（分身汇报）/
            ``channel``（终态·通道交付）/ ``approval``（审批卡）
    · 结果：``ok`` = 以卡片形态发出 ｜ ``fail`` = 发出失败（含原因）
            ｜ ``fallback`` = **未按卡片形态**发出（回落普通消息 —— 原因见 ``reason``）

Design: docs/design/gateway.md（出站分层 · 唯一投递层）
"""

from __future__ import annotations

import hashlib
import os
import re as _re
from typing import Any

from ..security.roles import env_profile_id

#: 留痕前缀（**唯一** grep 锚点 —— 一条命令列出全部卡片出站）
TRACE_PREFIX = "[card]"

# ── 卡片类型（事实取值，不是文案）· Card kinds ──────────────────────────
#: 非本体消息（投递层据 ``source`` 升级的卡片）
KIND_NON_SELF = "non_self"
#: 分身汇报（结论回注）
KIND_REPORT = "report"
#: 终态 / 通道交付（任务·Story 完成通知）
KIND_CHANNEL = "channel"
#: 审批卡
KIND_APPROVAL = "approval"

# ── 结果取值 · Results ────────────────────────────────────────────────
#: 以卡片形态发出
RESULT_OK = "ok"
#: 发出失败（含原因）
RESULT_FAIL = "fail"
#: 未按卡片形态发出（回落普通消息；**消息不丢**）
RESULT_FALLBACK = "fallback"

#: 形态名 —— 卡片（与适配器的 ``msg_type='card'`` 对齐）
FORM_CARD = "card"

#: 原因字段截断上限（一条留痕不因异常长文案变成一屏）
MAX_REASON_LEN = 200

#: 会话 / 用户 id 形态（``oc_`` / ``ou_`` / ``on_``）—— 出现在**任何**字段里都要遮蔽
#: （``om_`` 是消息 id：它正是排查所需的关联键，允许原样落日志）
_ID_RE = _re.compile(r"\b(?:oc|ou|on)_[A-Za-z0-9]+")


def _as_str(value: Any) -> str:
    """宽松转字符串（``None`` ⇒ 空串）· Defensive str coercion."""
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _oneline(text: str) -> str:
    """折叠空白 ⇒ **一条留痕必定是一行** · Collapse whitespace to one line."""
    return " ".join(_as_str(text).split())


def short_hash(text: str) -> str:
    """短哈希（6 位十六进制）· Short stable hash for correlation."""
    return hashlib.sha1(_as_str(text).encode("utf-8")).hexdigest()[:6]


def mask_id(value: str) -> str:
    """会话 / 用户 id 遮蔽 · Mask an id for logs.

    保留**类型前缀**（``oc_`` / ``ou_`` / ``on_`` …）与**短哈希** ——
    既能在日志里分辨「是不是同一个会话」，又不落真实 id（红线）。

    >>> mask_id("oc_" + "a" * 20).startswith("oc_***#")
    True
    >>> mask_id("")
    '-'
    """
    raw = _as_str(value).strip()
    if not raw:
        return "-"
    head = ""
    if "_" in raw:
        head = raw.split("_", 1)[0] + "_"
    return f"{head}***#{short_hash(raw)}"


def mask_target(target: str) -> str:
    """投递目标遮蔽（``platform:id`` 保留平台名）· Mask a delivery target."""
    raw = _as_str(target).strip()
    if not raw:
        return "-"
    if ":" in raw:
        platform, _, ident = raw.partition(":")
        return f"{platform.strip()}:{mask_id(ident)}"
    return mask_id(raw)


def body_digest(body: str) -> str:
    """正文指纹 = ``长度@短哈希`` · Body fingerprint (length @ hash).

    「是否重复内容」只需比较这两个数 —— 因此日志里**不需要**落正文全文。
    空正文 ⇒ ``0@-``。
    """
    text = _as_str(body)
    if not text.strip():
        return "0@-"
    return f"{len(text)}@{hashlib.sha1(text.encode('utf-8')).hexdigest()[:8]}"


def scrub(text: str, *, target: str = "") -> str:
    """清洗自由文本（异常原因）⇒ 单行 + 遮蔽 id + 截断 · Scrub free text.

    ``target`` 给出的原始目标串会先被替换成遮蔽形态（异常里常把目标原样回显）。
    """
    flat = _oneline(text)
    if target:
        raw = _as_str(target).strip()
        if raw:
            flat = flat.replace(raw, mask_target(raw))
            ident = raw.partition(":")[2] if ":" in raw else raw
            if ident:
                flat = flat.replace(ident, mask_id(ident))
    flat = _ID_RE.sub(lambda m: mask_id(m.group(0)), flat)
    if len(flat) > MAX_REASON_LEN:
        flat = flat[:MAX_REASON_LEN] + "…"
    return flat


def message_id_of(response: Any) -> str:
    """从平台响应里取 ``message_id``（取不到 ⇒ 空串）· Extract the message id.

    适配器返回 ``SendResult``；通道 / 审批路径返回的是平台原始 dict
    （``{"code": 0, "data": {"message_id": "om_…"}}``）—— 两种都认。
    """
    if response is None:
        return ""
    if isinstance(response, dict):
        data = response.get("data")
        src = data if isinstance(data, dict) else response
        return _as_str(src.get("message_id")).strip()
    return _as_str(getattr(response, "message_id", "")).strip()


def current_agent() -> str:
    """留痕用的实例名（取不到 ⇒ 空串）· Profile name for the ``agent=`` field.

    读取**单点收敛**在 ``security/roles.env_profile_id``（Flute-10 · F5）：
    即**显式声明**的 ``SHEPHERD_PROFILE``，未声明 ⇒ 空串（留痕渲染成 ``-``）——
    留痕是**归因**，未声明就必须如实呈现为未知，不得拿运行身份的默认回落值
    （框架默认 ``muyangren``）顶替，否则多实例审计追溯会失真。
    """
    return env_profile_id()


def note(
    *,
    kind: str,
    target: str = "",
    card_id: str = "",
    topic: bool = False,
    source: str = "",
    byline: str = "",
    body: str = "",
    result: str = RESULT_OK,
    reason: str = "",
    form: str = "",
    agent: str = "",
) -> str:
    """打一行卡片留痕，并返回该行（返回值便于测试断言）· Trace one card send.

    Args:
        kind: 卡片类型（:data:`KIND_NON_SELF` / :data:`KIND_REPORT` / …）
        target: 投递目标（chat id —— **日志里遮蔽**）
        card_id: 平台返回的卡片 id（``om_…``；未拿到 ⇒ 空）
        topic: 是否带**话题锚点**出站（挂在某条卡片的话题里）
        source: 来源分类（``avatar`` / ``system`` / ``other_agent`` …）
        byline: 来源署名（``{本体名}·{N}号``；空 ⇒ ``-``）
        body: 正文（**只取长度 + 指纹**，不落全文）
        result: :data:`RESULT_OK` / :data:`RESULT_FAIL` / :data:`RESULT_FALLBACK`
        reason: 失败 / 回落原因（自由文本，会被清洗）
        form: 实际形态（``card`` / ``markdown`` / ``text`` …）
        agent: 实例名（``profile``）

    Returns:
        打出去的那一行（单行，固定字段顺序）。
    """
    parts = [
        f"{TRACE_PREFIX} {_as_str(kind).strip() or '-'}",
        "已发出" if result == RESULT_OK else "未发出",
        f"card={_oneline(card_id) or '-'}",
        f"→ chat={mask_target(target)}",
        f"topic={'yes' if topic else 'no'}",
        f"src={_oneline(source) or '-'}",
        f"byline={_oneline(byline) or '-'}",
        f"digest={body_digest(body)}",
        f"result={_as_str(result).strip() or '-'}",
    ]
    cleaned = scrub(reason, target=target)
    if cleaned:
        parts.append(f"reason={cleaned}")
    if _as_str(form).strip():
        parts.append(f"form={_oneline(form)}")
    parts.append(f"(agent={_oneline(agent) or '-'})")
    line = " ".join(parts)
    try:
        print(line, flush=True)
    except Exception:  # noqa: BLE001 - 留痕绝不拖垮投递（旁路）
        pass
    return line
