"""回注收件箱 · Handoff inbox —— 分身结束 ⇒ 结论**强制回注本体**（带话题锚点）.

Card: ``docs/design/story-authority.md §八``（分身 ↔ 本体的「主体 / 署名」分离与接续）

## 一、为什么需要这个模块（用户裁定）· Why

孙悟空的分身散了就散了、**与本体再无关联**；我们的分身**结束时要总结回本体**，
而且本体必须**清楚知道这条消息来自分身**（谁、几号、为了哪件事）。差异是刻意设计的：

    「分身的存在本身也是帮助我们不断成长的一种方式」
    ⇒ 分身不只是并行效率工具，而是**同一身份的多脉络成长**机制。

## 二、为什么是**持久收件箱**（而不是「直接发一条消息」）· Why an inbox

设计原文（``design-host-avatar-identity-v2.0`` §二）:

    「向会话投递消息」要求 **对方活着且可寻址**。
     而**分身的本质就是「可以随时不活着」。**

⇒ 「回复落到分身 ⇒ 分身已消失 ⇒ **回复悬空**」正是这条假设的必然代价
（2026-09-20 事故的根因）。所以回注**不走会话**，而走**持久层 + 待接续标记**：

    结论落库（保证**不丢**）＋ 本体按锚点消费（保证**被处理**）
    ⇒ 与 ``cron_wake_inbox`` **同构**（同一形态、同一服务等级）

## 三、三条纪律 · Three invariants

① **强制** —— 回注的调用点**只有一处**：:func:`shepherd.flow.avatar_wake.deliver`。
   正常 / 挂起 / 失败**三条结束路径**都经它 ⇒ **没有任何调用方能漏掉回注**
   （「只在成功时回注」= 失败的活静默消失，那是最坏的一类丢失）。

② **归属 ≠ 署名**（卡片 ①）：

   ``owner``  **路由归属** —— **永远是本体**（``牧羊人``）；回注按它投递 ⇒ 不悬空
   ``by``     **署名** —— ``牧羊人·6号``；人类据此一眼看出「这是几号干的」

   🔴 绝不拿 ``by`` 当 ``owner``：``牧羊人·6号`` **不是任何 agent_id / chat_id**，
      它不是地址，只是署名。

③ **话题锚点**（卡片 ③）—— ``story_id`` / ``conversation_id`` / ``message_id``
   必须随结论一起回注。本体据锚点**回到原话题**继续推；没有锚点的结论只能被当成
   一条新话题 ⇒ 接错话题（教训见 ``story-a7ebb644``）。

## 四、给谁用 · Consumers

- **写**：``avatar_wake.deliver``（框架，强制）—— 不依赖模型自觉。
- **读**：本体侧消费者（:class:`HandoffInboxPoller`）—— 认领 → 交宿主处理器 →
  宿主把结论**按锚点**交回本体管线（网关侧见 ``gateway/run_feishu.py`` 的接线）。

失败语义 · Fail-soft but loud：回注失败**绝不影响**交付（收尾不得让业务再变形一次），
但必须 ERROR + 不静默 —— 结论丢了是**可发现的缺失**。

Design: ``design-host-avatar-identity-v2.0``（本体身份与号数 · §二/§四）
        ``docs/design/story-authority.md §八``（本模块）· ``docs/design/gateway.md §8.1``（署名）· ``docs/design/gateway.md §8.2``（回落）
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping, Optional

from . import db as _db

logger = logging.getLogger(__name__)

# ── 结论字段（**四要素 ＋ bug 上报**）· Verdict fields ──────────────────
#: 判定三态 —— 「未判」**必须**与「不用」分开（同 ``db.CREATOR_UNKNOWN`` 的纪律：
#: 拿 False 冒充「不用归档」＝ 把一个**未知**说成**否定**，下游据此不动 = 经验白丢）。
VERDICT_UNKNOWN: Any = None

#: 交付结果（``outcome``）取值 —— 与 C4 的结束语义对齐
OUTCOME_OK = "ok"              # 正常交付
OUTCOME_FAILED = "failed"      # 异常结束（失败**也是**交付 · 术语表 §9）
OUTCOME_SUSPEND = "suspend"    # 挂起（该脉络有未决审批）
OUTCOME_TIMEOUT = "timeout"    # 超时结束
OUTCOME_EMPTY = "empty"        # 没有具现（推迟/关闭/拒绝）⇒ 无结论可回

VALID_OUTCOMES = (
    OUTCOME_OK, OUTCOME_FAILED, OUTCOME_SUSPEND, OUTCOME_TIMEOUT, OUTCOME_EMPTY,
)

#: 锚点字段（顺序 = 接续优先级：越靠前越精确）· Anchor fields, most precise first.
ANCHOR_FIELDS = ("story_id", "conversation_id", "message_id")

#: summary 里每个字段的最大长度（收件箱是**结论**不是原文转录）
FIELD_LIMIT = 800

#: 新增层总开关的点分路径（默认值只写在 ``config_loader.DEFAULT_CONFIG``）
CONFIG_FLAG = "flow.avatar.handoff_enabled"


# ══════════════════════════════════════════════════════════════════════
# 开关 · Toggle（硬约束：新增层必须能**单独**关掉）
# ══════════════════════════════════════════════════════════════════════

def enabled(agent: str = "") -> bool:
    """回注新增层是否启用 · Is the handoff layer enabled?（现读，不缓存）

    「可开关」是**硬约束**（用户裁定）：这一层是**旁路增强**，出问题时必须能
    **一键退出**，而不是回退代码 —— 退出后行为 = **接线前**：

      - 不写 ``avatar_handoff``（一行都不写）
      - 本体侧不起消费线程（``poll_once`` 也空转）
      - 出站登记``owner`` / ``by`` 留空（登记回到接线前的形态）

    Args:
        agent: 空 = 实例层（全局默认）；非空 = 实例层 + 该 Profile 覆盖
            ⇒ **可按本体灰度**（一只羊出问题只关它这一只）。

    Returns:
        生效的布尔值。读取失败 ⇒ 回落到「开」（**默认开**是单一真源，
        且「开关自己坏掉」不该静默地把功能关掉 —— 那是另一种静默失败）。
    """
    try:
        from shepherd.config_loader import load_feature_flag

        return bool(load_feature_flag(CONFIG_FLAG, agent=agent or ""))
    except Exception as exc:  # noqa: BLE001 - 开关读取绝不拖垮交付
        logger.warning(
            "回注开关读取失败（%s agent=%s）⇒ 按默认「开」处理: %s",
            CONFIG_FLAG, agent or "-", exc,
        )
        return True


# ══════════════════════════════════════════════════════════════════════
# 连接 · Connection（与 flow 其它模块同款：读写都走 flow.db）
# ══════════════════════════════════════════════════════════════════════

def _connect() -> sqlite3.Connection:
    """打开 flow.db（运行时读 ``flow.db.DB_PATH`` ⇒ 测试 monkeypatch 即生效）."""
    conn = sqlite3.connect(_db.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _now() -> str:
    """本地时间字符串（与 SQLite ``datetime('now','localtime')`` 同口径）."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_schema() -> None:
    """确保 ``avatar_handoff`` 就绪（幂等）· Ensure the inbox table exists."""
    try:
        _db.ensure_schema()
    except Exception as exc:  # noqa: BLE001 - 建表失败留给写入点报错，不在这里炸
        logger.warning("handoff inbox: ensure_schema failed: %s", exc)


# ══════════════════════════════════════════════════════════════════════
# 结论组装 · Build the verdict（四要素 + 锚点）
# ══════════════════════════════════════════════════════════════════════

def _clip(text: Any, limit: int = FIELD_LIMIT) -> str:
    s = "" if text is None else str(text)
    s = s.strip()
    if len(s) <= limit:
        return s
    return s[:limit] + "…"


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def derive_todo(
    *,
    failed: bool,
    suspended: bool,
    archived: str,
    story_id: str,
) -> str:
    """结论③「待办」—— 由**框架可知的事实**推出（不猜、不依赖模型自觉）.

    判据（先命中先返回）：

      ① 异常结束 ⇒ 有没有未做完的部分**只有本体能判** ⇒ 明确「需本体确认」
      ② 挂起     ⇒ 该脉络有未决审批 ⇒ 等批复后由**任一体**继续
      ③ 有 Story 且**未**随交付归档 ⇒ 脉络未了结 ⇒ 按锚点接续
      ④ 其余     ⇒ 无

    Returns:
        一行待办说明（空 = 无待办）。
    """
    if failed:
        return "本次异常结束 — 是否有未完成的部分需本体确认（是否有 bug 也在这里判）"
    if suspended:
        return "该 Story 上有未决审批，已挂起 — 批复后由任一体接续（不要求原场景活着）"
    if (story_id or "").strip() and not (archived or "").strip():
        return f"Story {story_id} 未随本次交付了结 — 本体按锚点接续"
    return ""


def _gateway_session_of(record: Mapping[str, Any]) -> str:
    """取记录里的**真实 runtime 会话 id**（``sessions.id``；空串 = 未知）.

    两个来源：行内 / record 字典的 ``gateway_session_id``，以及 ``metadata`` 里的同名
    键（历史行 / 老形态回注可能只有 metadata）。**都没有就空串** —— 不猜、不伪造。
    """
    direct = str(record.get("gateway_session_id") or "").strip()
    if direct:
        return direct
    meta = record.get("metadata") or {}
    if isinstance(meta, Mapping):
        return str(meta.get("gateway_session_id") or "").strip()
    return ""


def build_summary(record: Mapping[str, Any]) -> str:
    """结论**人类可读**形态（四要素 ＋ bug 上报 ＋ 话题锚点）· Human-readable verdict.

    为什么由框架拼而不是让模型写：**「结论」是事实，不是文案** ——
    模型写的会漏、会变（与出站身份同一条纪律）。
    """
    bugs = record.get("bugs") or []
    bug_line = "；".join(str(b) for b in bugs) if bugs else "无"

    needs = record.get("needs_archive", VERDICT_UNKNOWN)
    # 证据可能只在 ``metadata`` 里（补判是后到的：列名与 metadata 两条来源都要看）
    evidence = str(record.get("archive_evidence") or "")
    if not evidence:
        meta = record.get("metadata") or {}
        if isinstance(meta, Mapping):
            evidence = str(meta.get("archive_evidence") or "")
    if needs is None:
        archive_line = "未判（无证据 → 不猜；本体可据结果自行判断）"
    elif needs:
        archive_line = f"需要（证据：{evidence or '有可沉淀的经验'}）"
    else:
        archive_line = f"不需要（证据：{evidence}）" if evidence else "不需要"

    anchors = [
        f"{name}={record.get(name)}"
        for name in ANCHOR_FIELDS
        if (record.get(name) or "").strip()
    ]
    anchor_line = " · ".join(anchors) if anchors else "（无锚点 ⇒ 只能当新话题处理）"

    scene = record.get("scene_id") or "-"
    gateway_session = _gateway_session_of(record)
    # 两个指针（现场 id + 真实 runtime 会话 id，若已知）—— 宿主据此直接定位
    where = f"{record.get('waker') or '-'} 唤醒，现场 {scene}"
    if gateway_session:
        where += f"，runtime 会话 {gateway_session}"
    return (
        f"① 做了什么：{record.get('did') or '-'}\n"
        f"② 结果：{record.get('result') or '-'}\n"
        f"③ 待办：{record.get('todo') or '无'}\n"
        f"④ 是否需经验归档：{archive_line}\n"
        f"⑤ 是否发现 bug：{bug_line}\n"
        f"📌 话题锚点：{anchor_line}\n"
        f"🧭 来源：{record.get('by') or record.get('owner') or '-'}"
        f"（{where}）"
    )


# ══════════════════════════════════════════════════════════════════════
# 写 · Record
# ══════════════════════════════════════════════════════════════════════

def record_handoff(
    *,
    owner: str,
    by: str = "",
    scene_id: str = "",
    number: int = 0,
    waker: str = "",
    source: str = "",
    story_id: str = "",
    conversation_id: str = "",
    message_id: str = "",
    channel: str = "",
    outcome: str = OUTCOME_OK,
    failed: bool = False,
    did: str = "",
    result: str = "",
    todo: str = "",
    needs_archive: Any = VERDICT_UNKNOWN,
    bugs: Any = None,
    archive_evidence: str = "",
    deliverable: str = "",
    metadata: Optional[Mapping[str, Any]] = None,
    note: str = "",
    gateway_session_id: str = "",
) -> int:
    """把一份**分身结论**写进本体收件箱 · Record one handoff into the host inbox.

    Args:
        owner: **归属**（路由用）= 本体 agent id。🔴 空的 owner 一律**拒收**
            （没有归属的记录没人消费 = 又一条悬空的消息）。
        by: **署名** ``本体名·N号``（展示用；空 = 本体无号）。
        scene_id: 现场 id（唤醒段）—— **幂等键**：同一现场重复交付只留一条。
        number / waker / source: 号数 / 唤醒源 / 唤醒来源标识。
        story_id / conversation_id / message_id: **话题锚点**（接续用）。
        channel: 原通道（``chat_id``）—— 没有任何锚点时回落投递用。
        outcome / failed: 交付结果（见 :data:`VALID_OUTCOMES`）。
        did / result / todo: 结论①②③（框架事实）。
        needs_archive: 结论④ —— **三态**（``None`` = 未判）。
        bugs: 结论⑤ —— 发现的问题清单（list[str] / None）。
        archive_evidence / deliverable: 判定证据 / 交付物摘要（进 ``result`` 与 evidence）。
        metadata: 机器可读附加事实（锚点、事件、耗时…）。
        note: 人类可读缘由（交付原因等）。
        gateway_session_id: **真实 runtime 会话 id**（``sessions.id``；与现场 id
            ``scene_id`` 是两个标识）。空串 = 未知 —— 不进 metadata、不写进文案。

    Returns:
        收件箱行 id；**重复现场** ⇒ 返回既有行 id（幂等）；写库失败 ⇒ ``0``
        （**不抛**：回注是收尾，收尾失败不得让业务再变形一次）。
    """
    owner = (owner or "").strip()

    # ── 开关（硬约束：「可开关」）──────────────────────────────────────
    # 关掉 ⇒ **一行都不写** ⇒ 行为完全回到接线前（回退代码不是唯一的退出方式）。
    # 放在**归属检查之前**：关闭是「按设计不写」，不该被记成「缺归属」那种错。
    if not enabled(owner):
        logger.info(
            "回注开关关闭（%s=false）⇒ 不写入（回到接线前）· handoff disabled: "
            "skip record (owner=%s scene=%s)",
            CONFIG_FLAG, owner or "-", scene_id or "-",
        )
        return 0

    if not owner:
        logger.error(
            "回注缺归属（owner 为空）⇒ 拒收 · handoff refused: missing owner "
            "(scene=%s by=%s) — 没有归属的记录没人消费 = 又一条悬空的消息",
            scene_id or "-", by or "-",
        )
        return 0

    scene_id = (scene_id or "").strip()
    gateway_session_id = (gateway_session_id or "").strip()
    if outcome not in VALID_OUTCOMES:
        logger.warning("回注 outcome=%r 不在取值域 ⇒ 按 %s 记", outcome, OUTCOME_OK)
        outcome = OUTCOME_OK

    bug_list = [str(b) for b in (bugs or []) if str(b).strip()]
    meta = dict(metadata or {})
    meta.setdefault("anchor", {
        "story_id": story_id or "",
        "conversation_id": conversation_id or "",
        "message_id": message_id or "",
    })
    if deliverable:
        meta.setdefault("deliverable", _clip(deliverable))
    if archive_evidence:
        meta.setdefault("archive_evidence", _clip(archive_evidence, 200))
    if note:
        meta.setdefault("note", _clip(note, 200))
    if gateway_session_id:
        # 只在已知时落键：空串 = 未知，不制造一个「好像知道」的空字段
        meta.setdefault("gateway_session_id", gateway_session_id)

    record = {
        "needs_archive": needs_archive,
        "bugs": bug_list,
        "did": _clip(did),
        "result": _clip(result),
        "todo": _clip(todo),
        "by": by or "",
        "owner": owner,
        "waker": waker or "",
        "scene_id": scene_id,
        "gateway_session_id": gateway_session_id,
        "story_id": story_id or "",
        "conversation_id": conversation_id or "",
        "message_id": message_id or "",
        "archive_evidence": archive_evidence or "",
    }
    summary = build_summary(record)

    try:
        ensure_schema()
        conn = _connect()
        try:
            cur = conn.execute(
                """INSERT INTO avatar_handoff
                   (owner, by, scene_id, number, waker, source, issue_id,
                    conversation_id, message_id, channel, outcome, failed,
                    did, result, todo, needs_archive, bugs, summary, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(scene_id) WHERE scene_id <> '' DO NOTHING""",
                (
                    owner, by or "", scene_id, int(number or 0), waker or "",
                    source or "", story_id or "", conversation_id or "",
                    message_id or "", channel or "", outcome, 1 if failed else 0,
                    _clip(did), _clip(result), _clip(todo),
                    None if needs_archive is None else (1 if needs_archive else 0),
                    json.dumps(bug_list, ensure_ascii=False),
                    summary, json.dumps(meta, ensure_ascii=False),
                ),
            )
            conn.commit()
            if cur.rowcount:
                handoff_id = int(cur.lastrowid or 0)
            else:
                # 幂等命中（同一现场已回注过）⇒ 复用既有行，不制造第二条结论
                row = conn.execute(
                    "SELECT id FROM avatar_handoff WHERE scene_id = ?", (scene_id,)
                ).fetchone()
                handoff_id = int(row["id"]) if row else 0
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 收尾失败不得让业务再变形一次
        logger.error(
            "回注失败（收尾继续）· handoff record failed (owner=%s scene=%s): %s — "
            "结论丢失是**可发现的缺失**，不静默",
            owner, scene_id or "-", exc,
        )
        return 0

    logger.info(
        "回注本体收件箱 · handoff recorded: id=%s owner=%s by=%s scene=%s outcome=%s "
        "anchor(story=%s conv=%s msg=%s) needs_archive=%s",
        handoff_id, owner, by or "(本体)", scene_id or "-", outcome,
        story_id or "-", conversation_id or "-", message_id or "-",
        "未判" if needs_archive is None else bool(needs_archive),
    )
    return handoff_id


def record_from_delivery(
    awakening: Any,
    *,
    failed: bool = False,
    mode: str = "",
    reason: str = "",
    note: str = "",
    summary_text: str = "",
    deliverable: str = "",
    needs_archive: Any = VERDICT_UNKNOWN,
    bugs: Any = None,
    archive_evidence: str = "",
    archived: str = "",
    on_recovery: bool = False,
    metadata: Optional[Mapping[str, Any]] = None,
) -> int:
    """**交付即回注**（:func:`avatar_wake.deliver` 的唯一调用点）· Handoff at delivery.

    从 :class:`~shepherd.flow.avatar_wake.WakeResult` 里取**归属 / 署名 / 锚点**
    （载荷里的 ``message_id`` / ``conversation_id`` / ``chat_id`` 是**唤醒源给的**
    事实，不是回注时另猜的）：

      - 没有具现（``number <= 0``）⇒ ``outcome=empty``：**如实记「没有分身可回注」**
        —— 「空」也是一条结论（推迟 / 关闭时本体更该知道），**不是**什么都不记。
      - 有具现 ⇒ 按 ``failed`` / ``mode`` 定 ``outcome``。

    Args:
        awakening: :class:`WakeResult`（或任何有同名属性的对象）。
        failed: 失败交付（异常结束 · 术语表 §9「失败也是交付」）。
        mode: C4 的结束模式（``release`` / ``suspend``；空 = 自动判定）。
        reason / note: 交付原因 / 人类可读缘由。
        summary_text: 结论正文（唤醒段产出的成果；进 ``result``/``deliverable``）。
        deliverable / needs_archive / bugs / archive_evidence / archived:
            结论要素（前四个由网关侧填入；``archived`` = 自动归档原因）。
        on_recovery: 是否为**启动自检回收**（孤儿具现）走的一次交付 —— 结论要写明
            「这是框架回收，不是分身干的活」。
        metadata: 附加机器可读事实。

    Returns:
        收件箱行 id（0 = 没写成功 / 没有具现可回注时也返回 0，但**有日志**）。
    """
    if awakening is None:
        return 0

    agent = (getattr(awakening, "agent", "") or "").strip()
    scene_id = (getattr(awakening, "session_id", "") or "").strip()
    number = int(getattr(awakening, "number", 0) or 0)
    waker = getattr(awakening, "waker", "") or ""
    source = getattr(awakening, "source", "") or ""
    story_id = (getattr(awakening, "story_id", "") or "").strip()
    payload = getattr(awakening, "payload", None) or {}
    if not isinstance(payload, Mapping):
        payload = {}

    gateway_session_id = str(
        getattr(awakening, "gateway_session_id", "")
        or payload.get("gateway_session_id")
        or ""
    ).strip()
    conversation_id = str(
        payload.get("conversation_id") or getattr(awakening, "flute_conv_id", "") or ""
    )
    message_id = str(payload.get("message_id") or "")
    channel = str(payload.get("chat_id") or "")
    flute_type = str(payload.get("flute_type") or "")
    sender = str(payload.get("sender") or "")

    if not agent:
        logger.error(
            "回注缺归属（唤醒结果没带 agent）· handoff skipped: no agent (scene=%s)",
            scene_id or "-",
        )
        return 0

    if number <= 0:
        # 没有具现 ⇒ 没有「分身结束」这回事；但**必须留一条**（否则本体无从知道
        # 「这次被推迟/关闭了」——而「丢任务」比「超限」更重的病）。
        return record_handoff(
            owner=agent,
            by="",
            scene_id=scene_id,
            number=0,
            waker=waker,
            source=source,
            story_id=story_id,
            conversation_id=conversation_id,
            message_id=message_id,
            channel=channel,
            outcome=OUTCOME_EMPTY,
            failed=failed,
            did=f"本次唤醒**没有具现出分身**（outcome={getattr(awakening, 'outcome', '') or '-'}）",
            result="无分身执行 ⇒ 该任务的执行现场为空（推迟 / 关闭 / 被拒绝）",
            todo="本体据此决定是否重新派活（任务本身没有丢）",
            needs_archive=False,
            metadata=dict(metadata or {}, wake_outcome=getattr(awakening, "outcome", "")),
            note=note or "no incarnation",
            gateway_session_id=gateway_session_id,
        )

    suspended = (mode or "").strip().lower() == "suspend" or (
        not mode and bool(note and "suspend" in note.lower())
    )
    if failed:
        outcome = OUTCOME_FAILED
    elif suspended:
        outcome = OUTCOME_SUSPEND
    else:
        outcome = OUTCOME_OK

    from . import avatar as _avatar  # 命名只此一条生成路径（C1 唯一入口）

    by = _avatar.avatar_name(_avatar.display_name(agent), number) or f"{agent}·{number}号"

    did = (
        f"{by} 被 {waker or '-'} 唤醒（来源 {source or '-'}）执行："
        f"{story_id or (f'牧笛会话 {conversation_id}' if conversation_id else '无脉络任务')}"
    )
    if on_recovery:
        did = f"{by} 的现场由框架**启动自检回收**（不是它自己干的活）"
    deliverable_text = _clip(deliverable or summary_text)
    result_head = _first_line(deliverable_text)
    if failed:
        result_text = f"❌ 异常结束（{note or reason or 'gateway processing failed'}）"
        if result_head:
            result_text += f" · 已产出：{result_head}"
    elif suspended:
        result_text = "⏸️ 挂起（未决审批）" + (f" · 已产出：{result_head}" if result_head else "")
    else:
        result_text = f"✅ 交付完成{(' · ' + result_head) if result_head else ''}"
    if archived:
        result_text += f" · Story 已归档（{archived}）"

    todo = derive_todo(
        failed=failed, suspended=suspended, archived=archived, story_id=story_id
    )

    meta = dict(metadata or {})
    meta.update({
        "flute_type": flute_type,
        "sender": sender,
        "wake_outcome": getattr(awakening, "outcome", "") or "",
        "on_recovery": bool(on_recovery),
        "reason": reason or "",
    })

    return record_handoff(
        owner=agent,
        by=by,
        scene_id=scene_id,
        number=number,
        waker=waker,
        source=source,
        story_id=story_id,
        conversation_id=conversation_id,
        message_id=message_id,
        channel=channel,
        outcome=outcome,
        failed=failed,
        did=did,
        result=result_text,
        todo=todo,
        needs_archive=needs_archive,
        bugs=bugs,
        archive_evidence=archive_evidence,
        deliverable=deliverable_text,
        metadata=meta,
        note=note,
        gateway_session_id=gateway_session_id,
    )


def record_recovery(
    incarnation: Any,
    *,
    reason: str = "",
    note: str = "",
) -> int:
    """框架**启动自检回收**孤儿具现 ⇒ 也要回注（**第四条结束路径**）· Recovery.

    卡片 ② 说「分身结束（正常 / 超时 / 失败）必须产出结论」。孤儿回收是**第四种**
    结束：上一次崩溃 / OOM 留下的「还活着」的分身，由启动巡检代为收尾 ——
    它的结束**不经** ``avatar_wake.deliver``（那不是一次唤醒段，是一次巡检）。

    ⇒ 不在这里显式回注，这次结束就是**无声**的：额度归还了，但这个分身**干过什么、
    有没有留下经验，本体永远不知道**。那正是「孙悟空的分身散了就散了」的形态 ——
    本卡要的恰恰是相反的行为（结论要回传）。

    结论如实写明「这是**框架回收**，不是分身干的活」（``on_recovery``）——
    本体不会把巡检的功劳记到那颗猴毛头上。

    Returns:
        收件箱行 id；缺归属 / 写库失败 ⇒ ``0``（**不抛**：回收已发生，收尾不能再炸）。
    """
    agent = (getattr(incarnation, "agent", "") or "").strip()
    number = int(getattr(incarnation, "number", 0) or 0)
    scene_id = (getattr(incarnation, "session_id", "") or "").strip()
    story_id = (getattr(incarnation, "story_id", "") or "").strip()
    conversation_id = (getattr(incarnation, "flute_conv_id", "") or "").strip()
    gateway_session_id = (getattr(incarnation, "gateway_session_id", "") or "").strip()
    if not agent:
        logger.error(
            "孤儿回收回注缺归属（incarnation 没带 agent）· recovery handoff skipped "
            "(scene=%s)", scene_id or "-",
        )
        return 0

    from . import avatar as _avatar

    by = ""
    if number > 0:
        by = _avatar.avatar_name(_avatar.display_name(agent), number) or f"{agent}·{number}号"

    return record_handoff(
        owner=agent,
        by=by,
        scene_id=scene_id,
        number=number,
        waker="recovery",
        source=reason or "recovered",
        story_id=story_id,
        conversation_id=conversation_id,
        outcome=OUTCOME_OK,
        failed=False,
        did=f"{by or agent} 的现场由框架**启动自检回收**（不是它自己干的活）",
        result=(
            f"♻️ 孤儿回收（{reason or 'recovered'}）：会话已结束而具现仍活着 ⇒ "
            f"框架代为收尾（额度已归还）"
        ),
        todo="本体确认这次回收是否有未完成的部分 / 需要归档的经验",
        needs_archive=VERDICT_UNKNOWN,  # 未判：回收现场没有唤醒段产物，不替本体下结论
        metadata={"on_recovery": True, "reason": reason or "recovered"},
        note=note or "orphan reclaim",
        gateway_session_id=gateway_session_id,
    )


def set_verdict(
    handoff_id: int,
    *,
    needs_archive: Any = VERDICT_UNKNOWN,
    bugs: Any = None,
    archive_evidence: str = "",
) -> bool:
    """交付**之后**才判得出来的结论要素，补写回同一条记录 · Late verdict.

    为什么需要「补写」而不是「一次写全」：**记忆闸门**（经验沉淀）与**审查回执**
    在唤醒段结束之后才产出 ⇒ 交付那一刻「是否需经验归档」还**判不出来**。
    三态纪律：那一刻写 ``NULL``（未判），有证据了再改成 True/False ——
    **绝不先写 False**（那等于替本体下了「不用归档」的结论）。

    🔴 **补判必须同时重算 ``summary``**（human-readable 结论）：本体读的是
    ``summary``，只改列不改文案 ⇒ 本体仍然读到「未判」，补判等于**白补**
    （一次静默的不一致：列说有、文案说不知道）。

    Returns:
        True = 确有更新；False = 记录不在 / 读库失败。
    """
    sets, params = [], []
    if needs_archive is not None:
        sets.append("needs_archive = ?")
        params.append(1 if needs_archive else 0)
    bug_list = None
    if bugs is not None:
        bug_list = [str(b) for b in bugs if str(b).strip()]
        sets.append("bugs = ?")
        params.append(json.dumps(bug_list, ensure_ascii=False))
    if not sets:
        return False
    try:
        ensure_schema()
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM avatar_handoff WHERE id = ?", (int(handoff_id),)
            ).fetchone()
            if row is None:
                return False
            current = _row_to_dict(row)
            if archive_evidence:
                meta = dict(current.get("metadata") or {})
                meta["archive_evidence"] = _clip(archive_evidence, 200)
                sets.append("metadata = ?")
                params.append(json.dumps(meta, ensure_ascii=False))
                current["metadata"] = meta
            # 重算人类可读结论（四要素里的新增证据必须同步落到文案上）
            current["needs_archive"] = (
                current["needs_archive"] if needs_archive is None else bool(needs_archive)
            )
            if bug_list is not None:
                current["bugs"] = bug_list
            sets.append("summary = ?")
            params.append(build_summary(current))
            params.append(int(handoff_id))
            cur = conn.execute(
                f"UPDATE avatar_handoff SET {', '.join(sets)} WHERE id = ?", tuple(params)
            )
            conn.commit()
            return bool(cur.rowcount)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 补判是收尾，绝不抛出
        logger.error("回注补判失败 · handoff verdict failed (id=%s): %s", handoff_id, exc)
        return False


# ══════════════════════════════════════════════════════════════════════
# 读 · Read
# ══════════════════════════════════════════════════════════════════════

def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["bugs"] = json.loads(d.get("bugs") or "[]")
    except Exception:
        d["bugs"] = []
    try:
        d["metadata"] = json.loads(d.get("metadata") or "{}")
    except Exception:
        d["metadata"] = {}
    if d.get("needs_archive") is None:
        d["needs_archive"] = None
    else:
        d["needs_archive"] = bool(d["needs_archive"])
    d["consumed"] = bool(d.get("consumed_at"))
    return d


def list_handoffs(
    *,
    owner: str = "",
    include_consumed: bool = False,
    limit: int = 50,
    story_id: str = "",
) -> list[dict[str, Any]]:
    """列收件箱（默认只列**未读**）· List inbox rows (unread by default)."""
    clauses, params = [], []
    if owner:
        clauses.append("owner = ?")
        params.append(owner)
    if story_id:
        clauses.append("issue_id = ?")
        params.append(story_id)
    if not include_consumed:
        clauses.append("consumed_at IS NULL")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    try:
        ensure_schema()
        conn = _connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM avatar_handoff {where} ORDER BY id ASC LIMIT ?",
                (*params, int(limit)),
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 读失败不得炸调用方
        logger.error("回注收件箱读失败 · handoff list failed (owner=%s): %s", owner, exc)
        return []
    return [_row_to_dict(r) for r in rows]


def lookup_by_scene(scene_id: str) -> Optional[dict[str, Any]]:
    """按**现场 id** 取回注记录（幂等键反查）· Fetch the handoff of one scene.

    用途：交付之后才判得出来的结论要素要**补写到同一条**（见 :func:`set_verdict`）——
    ``deliver`` 的返回值是 C3 的 ``EndOutcome`` 列表（不能改签名），
    因此用现场 id 反查，而不是把收件箱 id 到处透传。

    Returns:
        记录字典；查不到 ⇒ ``None``（可发现的缺失，调用方据此跳过）。
    """
    scene_id = (scene_id or "").strip()
    if not scene_id:
        return None
    try:
        ensure_schema()
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM avatar_handoff WHERE scene_id = ? ORDER BY id DESC LIMIT 1",
                (scene_id,),
            ).fetchone()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.error("回注反查失败 · handoff lookup failed (scene=%s): %s", scene_id, exc)
        return None
    return _row_to_dict(row) if row is not None else None


def pending_count(owner: str = "") -> int:
    """未读条数（运维 / 自检用）· Unread count."""
    try:
        ensure_schema()
        conn = _connect()
        try:
            if owner:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM avatar_handoff "
                    "WHERE consumed_at IS NULL AND owner = ?", (owner,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM avatar_handoff WHERE consumed_at IS NULL"
                ).fetchone()
        finally:
            conn.close()
        return int(row["n"] if row else 0)
    except Exception:
        return 0


def claim_handoff(handoff_id: int, *, by: str) -> bool:
    """原子认领（未读 → 已接续）· Claim one handoff (idempotent, race-safe).

    🔴 「认领」才叫**接续**：只读不认领 ⇒ 同一条结论会被反复注入（刷屏），
       而认领失败（已被别的进程拿走）⇒ 本次不处理（**不重复**）。
    """
    try:
        ensure_schema()
        conn = _connect()
        try:
            cur = conn.execute(
                "UPDATE avatar_handoff SET consumed_at = ?, consumed_by = ? "
                "WHERE id = ? AND consumed_at IS NULL",
                (_now(), by or "", int(handoff_id)),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.error("回注认领失败 · handoff claim failed (id=%s): %s", handoff_id, exc)
        return False


# ══════════════════════════════════════════════════════════════════════
# 接续 · Continuation（本体按锚点回到原话题）
# ══════════════════════════════════════════════════════════════════════

def anchor_of(record: Mapping[str, Any]) -> dict[str, str]:
    """取出**话题锚点**（按精确度排序的非空项）· Non-empty anchors, most precise first."""
    return {name: str(record.get(name) or "") for name in ANCHOR_FIELDS}


def continuation_target(
    record: Mapping[str, Any], *, home_channel: str = ""
) -> dict[str, str]:
    """接续**落点**（可触发）· Where the host should resume this conclusion.

    裁定（卡片 ③「本体按锚点接续」）—— 按锚点精确度回落，**绝不接错话题**：

      ① ``issue_id``        ⇒ 回到该脉络（Story）继续推 —— 接续（续推 / 落卡）
      ② ``conversation_id`` ⇒ 回到原跨体系会话（笛子）—— 接续
      ③ 都没有              ⇒ 落**本 profile 的人类 home channel** —— 汇报
         （与 ``docs/design/gateway.md §8.2`` 同一去向：人类必须看得到，不原地跳过）

    Returns:
        ``{"kind": "story"|"conversation"|"home"|"none", "target": …, "reason": …}``。
        ``kind="none"`` ⇒ 连 home channel 都没配（**告警**由调用方打，见 ``reason``）。
    """
    story_id = str(record.get("story_id") or "").strip()
    if story_id:
        return {"kind": "story", "target": story_id, "reason": "锚点=Story"}
    conversation_id = str(record.get("conversation_id") or "").strip()
    if conversation_id:
        return {"kind": "conversation", "target": conversation_id, "reason": "锚点=会话"}
    home = (home_channel or "").strip()
    if home:
        return {"kind": "home", "target": home, "reason": "无锚点 ⇒ 回落人类 home channel"}
    return {"kind": "none", "target": "", "reason": "无锚点且未配 home channel ⇒ 无法投递（需告警）"}


def build_continuation(record: Mapping[str, Any], *, home_channel: str = "") -> str:
    """给**本体**的接续注入文案（带锚点 · 可触发）· Continuation injection for the host.

    要点（用户裁定）：

      - **明确这是分身回来的**（谁 / 几号 / 归属是本体）—— 否则本体分不清来源
      - 带上**话题锚点** —— 据锚点回到**原话题**，不接错
      - 给出**四类处置**（归档 / 落卡 / 汇报 / 续推）由本体判断
      - 定时触发的活 ⇒ **默认汇报**（人类本来看不到触发器，见卡片「风险与边界」2）
    """
    target = continuation_target(record, home_channel=home_channel)
    by = record.get("by") or ""
    owner = record.get("owner") or ""
    waker = record.get("waker") or ""
    default_report = (
        "本次是**定时器**发起的活 ⇒ 没有人类触发者 ⇒ **默认向人类汇报**"
        if waker == "cron"
        else "人类/系统都可能在等这条结论 ⇒ 需要汇报时再汇报"
    )
    anchors = anchor_of(record)
    anchor_line = " · ".join(f"{k}={v}" for k, v in anchors.items() if v) or "（无）"
    gateway_session = _gateway_session_of(record)
    where = f"唤醒源 {waker or '-'}，现场 {record.get('scene_id') or '-'}"
    if gateway_session:
        where += f"，runtime 会话 {gateway_session}"
    return (
        f"[框架注入 · 分身回注 / Handoff] {by or owner} 的**这一轮已结束**"
        f"（{where}）。\n"
        f"⚠️ 它是**你的分身**（执行手）：**归属仍是你**（{owner}），署名才是 "
        f"{by or '(本体)'} —— 不是你之外的第二个人。\n\n"
        f"{record.get('summary') or ''}\n\n"
        f"📌 话题锚点：{anchor_line} ⇒ 接续落点={target['kind']}:{target['target'] or '-'}"
        f"（{target['reason']}）\n"
        f"请**回到该话题**继续推进，不要当成新话题。四类处置由你判断：\n"
        f"  1. **经验归档** —— 值得沉淀的结论写进记忆 / 技能\n"
        f"  2. **bug 处理** —— 发现的问题落 Story / Task（`story` 工具）\n"
        f"  3. **向人类汇报** —— {default_report}\n"
        f"  4. **接续事务** —— 未了结的 Story / 会话接着做完\n"
    )


# ══════════════════════════════════════════════════════════════════════
# 消费 · Consumer（本体侧：认领 → 交宿主 → 宿主按锚点接续）
# ══════════════════════════════════════════════════════════════════════

@dataclass
class HandoffInboxPoller:
    """本体侧回注消费循环（与 ``CronWakePoller`` **同一模式**）· Host-side consumer.

    跨进程以数据库为信号面：写方（任何进程里的 ``avatar_wake.deliver``）落库，
    读方（本体所在进程）认领并交宿主处理器 —— 与 ``gateway/knock_poller.py`` /
    ``cron.delivery.CronWakePoller`` 同一形态，**不新造调度通路**。

    ``handler`` 由宿主注入（网关侧：把结论**按锚点**交回本体管线）。
    """

    owner: str
    handler: Callable[[dict[str, Any]], Any]
    interval: float = 30.0
    limit: int = 10
    #: 认领者标识（写进 ``consumed_by``，审计用）
    claimer: str = ""
    #: 计数器（运维 / 测试）
    consumed: int = field(default=0, init=False)
    errors: int = field(default=0, init=False)

    async def poll_once(self) -> int:
        """认领并处理一批（返回处理条数）· Claim & hand off one batch.

        开关关闭 ⇒ **空转**（0 条）：即使线程被拉起，也绝不动收件箱 ——
        「可开关」要在**消费侧**同样成立（否则关掉写入、遗留的线程照样消费）。
        """
        import inspect

        if not enabled(self.owner):
            logger.debug(
                "回注开关关闭（%s=false）⇒ 消费空转 · handoff consumer disabled "
                "(owner=%s)", CONFIG_FLAG, self.owner or "-",
            )
            return 0

        handled = 0
        for row in list_handoffs(owner=self.owner, limit=self.limit, include_consumed=False):
            who = self.claimer or f"agent:{self.owner}"
            if not claim_handoff(int(row["id"]), by=who):
                continue  # 已被别的消费者拿走（不重复）
            try:
                result = self.handler(row)
                if inspect.isawaitable(result):
                    await result
                handled += 1
                self.consumed += 1
            except Exception as exc:  # noqa: BLE001 - 单条失败不拖垮循环
                self.errors += 1
                logger.exception(
                    "回注消费失败（本轮继续）· handoff handler failed (id=%s): %s",
                    row.get("id"), exc,
                )
        return handled

    async def run(self, stop: Any = None) -> None:
        """循环消费（``stop`` 为 ``asyncio.Event`` 时按其停止）· Run the loop."""
        import asyncio

        logger.info(
            "HandoffInboxPoller started: owner=%s interval=%ss",
            self.owner, self.interval,
        )
        while True:
            if stop is not None and getattr(stop, "is_set", lambda: False)():
                break
            try:
                await self.poll_once()
            except Exception:  # noqa: BLE001 - 轮询异常不终止循环
                self.errors += 1
                logger.exception("HandoffInboxPoller 轮询异常 · poll error")
            if stop is not None and getattr(stop, "is_set", lambda: False)():
                break
            await asyncio.sleep(max(1.0, float(self.interval)))


def wait_for_idle(seconds: float = 0.0) -> None:  # pragma: no cover - 测试辅助
    """（测试辅助）短暂让出执行权，给跨进程写库一点时间."""
    time.sleep(seconds)
