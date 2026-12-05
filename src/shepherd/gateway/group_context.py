"""群话题上下文 · Group-topic context: 入 lane 前回填 + 缺口如实标注.

为什么单独一个模块
    一个群话题里**只有 @ 本 bot 的消息**会进管线（准入判据见
    :mod:`shepherd.gateway.group_admission`），所以智能体被 @ 时看见的「前情」
    只有之前那几条 @；话题里其他人（以及自己）说过的非 @ 消息一条都看不见。
    :mod:`shepherd.gateway.topic_sync` 负责把话题历史按游标增量补进会话，
    本模块负责**接线与呈现**这一层，只做三件事：

    ① **入 lane 前同步**（:func:`sync_for_lane`）：消息进处理管线之前把话题历史
       补进本话题的共享会话，上下文组装（``SessionManager.load_messages``）
       因此看到整个话题 —— 不需要第二套读路径。
    ② **缺口判断**（:func:`notice_for`）：这段历史**全不全**只有这里知道
       （开关 / 落库游标的 ``truncated`` / 本轮同步的失败分类）。
       其它模块只读结论，不复制判据。
    ③ **如实标注**（:func:`annotate_turn`）：历史不全时，在本轮用户消息前加一行
       「更早消息未纳入」—— 宁可让模型知道缺前情，也不让它以为话题刚开始。

三条硬约束（都是踩过的坑）
    1. 🔴 **同步绝不挡住消息**：开关关 / 没有可落库的会话 / 超过 **2 秒** / 接口
       失败 ⇒ 一律降级为「用库内已有历史继续」，:func:`sync_for_lane` **永不抛异常**。
       回填是「让上下文更全」，不是「消息通路的前提」。
    2. 🔴 **不建会话**：落库目标只认**已经存在**的共享会话
       （:meth:`SessionManager.find_shared_session`）。管线建会话之前还有风暴熔断闸
       —— 提前建会留下「被熔断也有会话痕迹」的空壳。话题里第一条 @ 时还没有会话
       ⇒ 本轮回填跳过（该条消息本身就是这段会话的第一条，无可补），下一轮自动补齐。
    3. 🔴 **只服务共享会话**（``profile × project × topic`` 且项目已绑定）：
       未绑定项目的群话题走 per-user 会话（各人各一段），把整个话题写进某一个人的
       私有会话是错的。私聊更是零改动（:func:`sync_for_lane` / :func:`notice_for`
       拿到空话题直接返回）。

开关（``gateway.topic_sync.enabled``，默认**关**）
    关 = **回到接线前**：不拉历史、不写库、不加任何标注（提示文本也是行为变化）。
    打开后群历史接口仍可能因权限未获批而失败（``im:message.group_msg``）——
    那时本模块给「同步失败」标注，模型照样回复。

Design: docs/design/topic-sync.md
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable
from typing import Any

from .. import rollout
from . import topic_sync

logger = logging.getLogger(__name__)

#: 入 lane 前同步的墙钟上限（秒）· Wall-clock budget before the lane starts.
#: 超时 ⇒ 中止本次抓取（整批不落库，游标不动）、用库内已有历史继续回复。
SYNC_TIMEOUT = 2.0

#: 「上一轮结果」表的容量（进程内有界 LRU；topic_id 数量天然有限）
MAX_TOPICS = 512

#: 历史不完整的标注（**面向模型**，不是面向用户的文案，故不落 locales）
NOTICE_TRUNCATED = "（更早消息未纳入：话题历史只回溯到最近一部分）"
NOTICE_TIMEOUT = "（更早消息未纳入：话题同步超过 {seconds:g} 秒未完成，本次只用库内已有历史）"
NOTICE_FAILED = "（更早消息未纳入：话题同步失败（{kind}），本次只用库内已有历史）"

#: topic_id → 本轮同步给出的提示（``''`` = 完整）。读侧优先于库内游标状态：
#: 失败/超时不会写库（「一条都不写、游标不动」），只有进程内记忆才看得见。
_LAST: OrderedDict[str, str] = OrderedDict()
#: topic_id → **已由管线自己落库**的 @ 消息 id（进 lane 时就登记）。首次同步没有
#: 游标 ⇒ 会把整段话题拉回来，若不做这层排除，处理过的那几条 @ 会被写第二遍。
#: 进程重启后丢失 ⇒ 重启后首轮同步可能重写重启前的 @（已知限制，见设计文档）。
_SEEN: OrderedDict[str, OrderedDict[str, None]] = OrderedDict()
_LAST_LOCK = threading.Lock()

#: 每个话题最多记多少条 @ 消息 id（有界；超出丢最旧的 —— 那些早已在游标后面）。
MAX_SEEN_PER_TOPIC = 200



# ── 提示文本 · Notices ────────────────────────────────────────────────


def annotate_turn(text: str, notice: str) -> str:
    """把缺口提示放到本轮用户消息**之前** · Prefix a gap notice to the turn.

    ``notice`` 为空 ⇒ 原样返回（接线前逐字一致）。放在消息之前而不是伪造一条
    ``system`` / ``user`` 历史行：伪造轮次会被模型当成「有人说过这句话」，
    而前缀只是同一条消息里的上下文说明。
    """
    body = text or ""
    if not notice:
        return body
    return f"{notice}\n{body}"


def _remember(topic_id: str, notice: str) -> str:
    """记下本话题本轮的提示（有界 LRU）· Remember this round's notice."""
    with _LAST_LOCK:
        _LAST[topic_id] = notice
        _LAST.move_to_end(topic_id)
        while len(_LAST) > MAX_TOPICS:
            _LAST.popitem(last=False)
    return notice


def _recall(topic_id: str) -> str | None:
    with _LAST_LOCK:
        if topic_id not in _LAST:
            return None
        _LAST.move_to_end(topic_id)
        return _LAST[topic_id]


def _note_inbound(topic_id: str, message_ids: Iterable[str]) -> tuple[str, ...]:
    """登记「管线自己会落库」的 @ 消息 id，返回本话题全部已知 id · Track injected ids.

    为什么需要这层：首次同步没有游标 ⇒ 会把整段话题拉回来；处理过的 @ 消息此时
    **已经在会话里**（管线写的），再回填一遍就是重复的两遍。这里把每条进 lane 的
    @ 消息 id 记下来，交给 ``exclude_message_ids`` —— 不落库、但游标照常越过。
    记的是「本进程见过的 @」，不是「库里的全部」：重启后首轮会重写重启前的 @
    （有界记忆的已知限制，比乱猜内容去重安全）。
    """
    with _LAST_LOCK:
        bucket = _SEEN.get(topic_id)
        if bucket is None:
            bucket = OrderedDict()
            _SEEN[topic_id] = bucket
        for raw in message_ids:
            mid = str(raw or "").strip()
            if not mid:
                continue
            bucket[mid] = None
            bucket.move_to_end(mid)
        while len(bucket) > MAX_SEEN_PER_TOPIC:
            bucket.popitem(last=False)
        _SEEN.move_to_end(topic_id)
        while len(_SEEN) > MAX_TOPICS:
            _SEEN.popitem(last=False)
        return tuple(bucket)



def notice_for(topic_id: str, *, agent: str = "") -> str:
    """本话题的上下文提示（``''`` = 视为完整）· Context notice for one topic.

    判据顺序：开关 → 本轮结果 → 库内游标状态（进程重启后的唯一线索）。

    - 开关关 ⇒ 空串：**关 = 回到接线前**，连提示也不加（提示本身是行为变化）；
    - 本轮同步给了结论（含「完整」）⇒ 以它为准：失败/超时没写库，库里看不出来；
    - 否则读 ``topic_sync_state.truncated``（页数预算用尽的如实标记）。
    """
    tid = str(topic_id or "").strip()
    if not tid:
        return ""
    if not topic_sync.enabled(agent=agent or ""):
        return ""
    cached = _recall(tid)
    if cached is not None:
        return cached
    try:
        state = topic_sync.get_state(tid)
    except Exception:  # noqa: BLE001 - 读状态失败 = 不标注（绝不拖垮上下文组装）
        return ""
    return NOTICE_TRUNCATED if (state is not None and state.truncated) else ""


# ── 入 lane 前同步 · Sync before the lane ─────────────────────────────


def _shared_session_id(
    session_manager: Any,
    *,
    profile_id: str,
    chat_id: str,
    topic_id: str,
) -> str:
    """本作用域**已存在**的共享会话 id（没有 ⇒ ``''``）· Peek, never create."""
    finder = getattr(session_manager, "find_shared_session", None)
    resolver = getattr(session_manager, "resolve_project", None)
    if finder is None or resolver is None:
        return ""
    try:
        project_id = str(resolver(chat_id) or "")
        if not project_id:
            return ""
        return str(
            finder(profile_id=profile_id, project_id=project_id, topic_id=topic_id)
            or ""
        )
    except Exception:
        logger.debug("group_context: 共享会话解析失败（topic=%s）", topic_id, exc_info=True)
        return ""


def _run_bounded(coro: Any, timeout: float) -> Any:
    """在新事件循环里跑 ``coro``，最多 ``timeout`` 秒 · Run with a hard deadline.

    lane 在普通线程里跑（没有事件循环）⇒ ``asyncio.run`` 即可；若调用方本身已在
    事件循环里（测试 / 将来别的接线方式），换一个线程 + 新循环，**绝不复用**当前
    循环：同步是要被 2 秒掐断的东西，不能把别人的循环一起等住。
    """

    async def _bounded() -> Any:
        return await asyncio.wait_for(coro, timeout)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_bounded())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(_bounded())).result()


def sync_for_lane(
    topic_id: str,
    *,
    chat_id: str = "",
    thread_id: str = "",
    profile_id: str = "",
    session_manager: Any = None,
    exclude_message_ids: Iterable[str] = (),
    timeout: float = SYNC_TIMEOUT,
    client: Any = None,
    app_id: str = "",
    app_secret: str = "",
    db_path: str | None = None,
) -> str:
    """消息进 lane 前把话题历史补进会话；返回本轮上下文的缺口提示（``''`` = 无）.

    Args:
        topic_id: 会话侧话题键（``om_…`` / ``omt_…``，来自
            :func:`group_topic.topic_id_from_message`）。状态表按它存。
        chat_id: 群 id（维护成员姓名缓存）。
        thread_id: 接口侧 thread 句柄（``omt_…``）。飞书根消息的 ``root_id``
            为空 ⇒ ``topic_id`` 会是 ``om_…``，直接拿它调 thread 容器必失败；
            调用方必须把载荷里的原生 ``thread_id`` 传进来。
        profile_id: 智能体名（开关的灰度维度）。
        session_manager: ``SessionManager``（只用来**查**已有共享会话与项目域）。
        exclude_message_ids: 本轮 @ 消息（调用方随管线自己落库）⇒ 不重复写，
            游标照常越过它。
        timeout: 墙钟上限（默认 :data:`SYNC_TIMEOUT` = 2 秒）。
        client: 注入点（``async list_thread_messages(...)``）；省略 ⇒ 真客户端。
        app_id / app_secret: 省略 ``client`` 时的飞书凭据（网关进程里有，
            不依赖 ``FEISHU_APP_ID`` 环境变量命名）。
        db_path: runtime.db 覆盖（测试用）。

    Returns:
        本轮上下文的缺口提示；``''`` = 历史完整或不需要标注。
        **永不抛异常**（失败只能降级，不能让一条群消息卡死）。
    """
    tid = str(topic_id or "").strip()
    if not tid:
        return ""
    if not topic_sync.enabled(agent=profile_id or ""):
        return ""
    # 每条进 lane 的 @ 消息都登记（哪怕这一轮还没有会话可落库）：管线随后会自己把
    # 它写进会话，将来首次同步才不会把这些消息再写一遍。
    excluded = _note_inbound(tid, exclude_message_ids)
    session_id = _shared_session_id(
        session_manager, profile_id=profile_id, chat_id=chat_id, topic_id=tid
    )
    if not session_id:
        # 首条 @（会话还没建）或项目未绑定 ⇒ 无可落库目标，本轮不同步也不标注：
        # 这不是「历史缺失」，而是「这条消息本身就是这段会话的开头」。
        return ""
    started = time.monotonic()
    try:
        result = _run_bounded(
            topic_sync.sync_topic(
                tid,
                session_id=session_id,
                chat_id=chat_id,
                thread_id=thread_id,
                client=client,
                app_id=app_id,
                app_secret=app_secret,
                profile=profile_id,
                self_app_id=app_id,
                db_path=db_path,
                exclude_message_ids=excluded,
            ),
            timeout,
        )
    except TimeoutError:
        logger.warning(
            "group_context: 话题同步超时（topic=%s session=%s budget=%.2fs）⇒ 用库内历史继续",
            tid,
            session_id,
            timeout,
        )
        rollout.record_sync(
            ok=False,
            error_kind="timeout",
            elapsed_ms=(time.monotonic() - started) * 1000.0,
            agent=profile_id or "",
        )
        return _remember(tid, NOTICE_TIMEOUT.format(seconds=timeout))
    except Exception:
        logger.warning(
            "group_context: 话题同步异常（topic=%s session=%s）⇒ 用库内历史继续",
            tid,
            session_id,
            exc_info=True,
        )
        rollout.record_sync(
            ok=False,
            error_kind="unexpected",
            elapsed_ms=(time.monotonic() - started) * 1000.0,
            agent=profile_id or "",
        )
        return _remember(tid, NOTICE_FAILED.format(kind="unexpected"))
    # 指标：同步耗时 / 飞书 API 失败率 / truncated 次数都从这一条事件来
    # （灰度读数见 ``rollout.snapshot``；写失败只 debug，绝不拖垮入站）。
    rollout.record_sync(
        ok=bool(result.ok),
        error_kind="" if result.ok else (result.error_kind or "unknown"),
        truncated=bool(result.truncated),
        elapsed_ms=(time.monotonic() - started) * 1000.0,
        agent=profile_id or "",
    )
    if result.ok:
        return _remember(tid, NOTICE_TRUNCATED if result.truncated else "")
    return _remember(
        tid, NOTICE_FAILED.format(kind=result.error_kind or "unknown")
    )


# ── 运维 / 测试入口 · Ops & test helpers ──────────────────────────────


def last_notices() -> dict[str, str]:
    """当前进程内记住的「话题 → 提示」（排障用，只读快照）."""
    with _LAST_LOCK:
        return dict(_LAST)


def reset() -> None:
    """清空进程内记忆（测试隔离 / 排障重置）."""
    with _LAST_LOCK:
        _LAST.clear()
        _SEEN.clear()
