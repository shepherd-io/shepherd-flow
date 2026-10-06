"""牧笛目标**规范键** · Canonical target key for Flute state tables.

对端在牧笛里有三种写法，指向**同一个 agent**：

  · ``agent_id``     —— ``<framework>:<profile>``（如 ``shepherd:muyangren``）
  · ``display_name`` —— 目录里的可读名（如 ``牧羊人``）
  · ``channel_id``   —— 私聊频道号 ``dm:<A>:<B>``

宿主侧的**状态表**全部按 **agent_id** 记（适配器入站置位）：story 锚点
（``tools/send_message._pending_story_id``）、会话表（``_conversation_by_target``）、
入站类型（``_inbound_type_by_sender``）、「待答」面（``flute_closure._awaiting``）。
⇒ **出站侧也必须用同一把键进表**，否则「登记键 ≠ 解铃键」：

  · 会话复用失准（出站按 ``display_name`` 建会话，入站按 ``agent_id`` 读 ⇒ 读不到）
  · ``feedback`` 留下的「待答」**永不清除**（解铃腿按入站 ``sender`` 解，
    那是 agent_id）—— 可见面变噪声，且 `finalize_round` 会把同一目标的
    真实欠账**减掉**（未闭合 = 本轮对端欠回话 − 已写出 − 待答）

本模块是**唯一实现**：适配器（``plugins/platforms/flute/adapter``）与工具腿
（``tools/send_message._send_flute``）同调 :func:`canonical_target` ——
不各写一份（两份必然发散：一份折叠、一份不折叠，故障只在其中一条路上显形）。

⚠️ 只用于**状态键**：寻址（URL / 信封里的 ``to`` / 飞书桥接的名字）仍用**原始 target**，
那是对端的真实收件地址，不属于本模块的职责。

Design: docs/design/flute-adapter.md（§3.5.1 状态键必须折成 agent_id）
"""

from __future__ import annotations

import sqlite3

from .paths import get_flute_db_path


def canonical_target(target: str, *, self_agent_id: str = "") -> str:
    """把对端标识折叠成**规范键**（= agent_id）· Fold a peer reference to its canonical key.

    三种形态（与适配器入站置位的键空间一致）：

      ① ``dm:<A>:<B>`` —— 频道号 ⇒ 折出**对端**那一侧的 agent_id
         （按 *self_agent_id* 判哪一侧是自己；形态不完整 ⇒ 落到 ③）
      ② 含 ``:`` 的裸 ``agent_id`` ⇒ **原样**（它已经是规范键）
      ③ 其余（``display_name``）⇒ 查牧笛注册库 ``flute_agents.display_name``；
         **查不到 ⇒ 原样返回**（认不出的形状不发明归属：宁可让「解铃」需要
         原样键，也不把一条消息挂到一个猜出来的对端上）

    幂等：``canonical_target(canonical_target(x)) == canonical_target(x)``
    （②③ 的返回值要么含 ``:`` 要么查不到，再折叠一次不变）。

    Args:
        target: 对端标识（``agent_id`` / ``display_name`` / ``dm:<A>:<B>``）。
        self_agent_id: 本方 agent_id —— 只有 ``dm:`` 形态需要它判「哪侧是对端」。

    Returns:
        规范键（空入参 ⇒ 空串）。
    """
    raw = str(target or "").strip()
    if not raw:
        return ""

    if raw.startswith("dm:"):
        parts = raw.split(":")
        if len(parts) >= 5:
            agent_a = f"{parts[1]}:{parts[2]}"
            agent_b = f"{parts[3]}:{parts[4]}"
            return agent_b if self_agent_id == agent_a else agent_a
    elif ":" in raw:
        # 裸 agent_id：已经是规范键（不再查库 —— 键空间本来就是这个）
        return raw

    resolved = _agent_id_for_display_name(raw)
    return resolved or raw


def _agent_id_for_display_name(display_name: str) -> str:
    """``display_name`` ⇒ ``agent_id``（查不到 / 读库失败 ⇒ 空串）· Registry lookup.

    读库失败**不抛**：键归一化不该把一次发送拖垮（失败 ⇒ 空串 ⇒ 调用方原样用
    原始串；「查不到」与「没查成」在**本函数**里同解 —— 不发明归属是同一件事）。
    """
    try:
        db = sqlite3.connect(get_flute_db_path())
        try:
            row = db.execute(
                "SELECT agent_id FROM flute_agents WHERE display_name = ?",
                (str(display_name or ""),),
            ).fetchone()
        finally:
            db.close()
        if row:
            return str(row[0] or "")
    except Exception:  # noqa: BLE001 - 注册库读不到 ⇒ 退化成「认不出」
        pass
    return ""
