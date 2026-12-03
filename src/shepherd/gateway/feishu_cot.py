"""飞书原生 CoT（思考过程）显示模式 · Native chain-of-thought display mode.

设计真源：`docs/design/ack-and-status.md` §2.13；开发任务书
`design-飞书CoT与审批卡-开发任务书-v1.0.md` §二。

一句话 · In one line:

    工具输出有**两种显示模式**，一个开关 ``gateway.feishu.tool_display.mode``：

    - ``txt``（旧形态，逐字不变）：私聊把工具行攒进一条可编辑的「工具组」消息；
      群聊受 ``group.show_tool_progress`` 门禁（默认静默）。
    - ``cot``（新形态）：私聊 / 群大厅都开**一条飞书原生「思考过程」气泡**
      （``im/v1/message_cot``，AG-UI 事件流），工具事件写进去；不出文本工具组。
      群大厅**不受** ``show_tool_progress`` 限制（这是 ``cot`` 的既定语义）。

本模块只承载 ``cot`` 那一条路的**生命周期**：

    tool_start ─┐
                ├─ 懒创建（回合内第一次工具才建，无工具回合不建）
    tool_end  ─┤
                ├─ 事件编码 + 队列 + 300ms 合并窗口 + 单批 ≤50 + 写入串行
    finish    ─┘   ↳ RUN_FINISHED/RUN_ERROR → complete（客户端不再 Working）

三条硬纪律 · Three invariants:

1. **失败只降级，不进主路** —— 任何 CoT 失败（创建 / 写入 / 收尾）都不得影响
   工具执行与最终回复。创建失败由状态层决定回落（私聊回落文本工具组、群聊静默），
   写入/收尾失败只留日志。
2. **平台字面量只在本模块** —— ``message_cot`` 的路径、字段名、AG-UI 事件名只在
   这里出现；状态层只认识「工具开始 / 工具结束 / 收尾」三个动作。
3. **隐私优先** —— 不发**原始结构化参数**（``TOOL_CALL_ARGS`` 只承载人类可读、
   已截断并掩码的预览串；私聊才发，群聊不发）、不发 ``REASONING_*``；
   结果预览去 ANSI、截断 1500 字符、敏感键掩码；**群聊不带结果预览**。

收尾三路 · Three ways to close (客户端不能一直停在 Working):

    a. 最终回复投递（``on_delivered(kind=response)``）→ RUN_FINISHED + complete
    b. 异常（RUN_ERROR）→ complete(reason=error)
    c. 空闲兜底：无在途工具且 15 分钟无事件 → RUN_FINISHED + complete
    ＋ 孤儿：cot_id/message_id 落运行时文件，重启后补 RUN_ERROR + complete
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from typing import Any

logger = logging.getLogger(__name__)

# ── 开关 · Toggle ────────────────────────────────────────────────────────
#: 显示模式的配置路径（默认值**只**写在 ``config_loader.DEFAULT_CONFIG``）
CONFIG_PATH = "gateway.feishu.tool_display.mode"

MODE_TXT = "txt"
MODE_COT = "cot"
MODES = (MODE_TXT, MODE_COT)

#: 非法取值 ⇒ 回落它（并留一行 WARN）。用 ``txt`` 而不是 ``cot``：
#: 未声明 / 拼错时不改变现有可见行为，是唯一安全的默认。
MODE_FALLBACK = MODE_TXT

#: 卡片自绘图标（``icon`` 字段）的取值。空串 = **不发这个字段**，卡片不画图标。
#: 用户 2026-12-03 裁定：手机上那个绘制出来的图标看不见，emoji 改由标题承载
#: （``{emoji} {工具名}: {参数}``）——一行只有一个图标，且移动端一定可见。
TOOL_ICON = ""

# ── 平台硬限制 · Platform limits（来源见模块 docstring）─────────────────
#: 单批事件数上限（超限整批被拒）
MAX_EVENTS_PER_BATCH = 50
#: 单事件 ``content`` 字节上限（本项目取 2000，低于观测到的平台上限）
MAX_EVENT_BYTES = 2000
#: 结果预览字符上限
MAX_PREVIEW_CHARS = 1500
#: 合并窗口（秒）：300ms 内的连续事件合成一批，少打几次 HTTP
MERGE_WINDOW_SEC = 0.3
#: 空闲兜底（秒）：无在途工具且这么久没有事件 ⇒ 收尾
IDLE_FINISH_SEC = 15 * 60
#: 上一轮残留多久算「不是本轮」—— 见 :meth:`CotSession.stale_for_new_turn`
STALE_TURN_SEC = 60.0

# ── AG-UI 事件名（平台字面量，只许出现在本模块）─────────────────────────
EV_RUN_STARTED = "RUN_STARTED"
EV_RUN_FINISHED = "RUN_FINISHED"
EV_RUN_ERROR = "RUN_ERROR"
EV_TOOL_CALL_START = "TOOL_CALL_START"
EV_TOOL_CALL_ARGS = "TOOL_CALL_ARGS"
EV_TOOL_CALL_END = "TOOL_CALL_END"
EV_TOOL_CALL_RESULT = "TOOL_CALL_RESULT"

# ── 文案 · Text ─────────────────────────────────────────────────────────
#: RUN_ERROR 的兜底说明（断线 / 重启 / 异常三路都用到）
_ERROR_RESTART = "网关重启，本轮思考过程中断"

# ── 清洗 · Sanitising ───────────────────────────────────────────────────

#: ANSI 转义（工具输出里带颜色的 CLI 结果很常见 —— 写进气泡就是乱码）
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")

#: 敏感键 ⇒ 值掩码。键名命中即掩码，**不看键名的语言**（参数名都是英文）。
_SECRET_RE = re.compile(
    r"(?i)\b(pass(?:word|wd)?|secret|token|api[_-]?key|authorization|bearer|cookie)"
    r"(\s*[:=]\s*)"
    r"(\"[^\"]*\"|'[^']*'|\S+)"
)


def strip_ansi(text: str) -> str:
    """去掉 ANSI 转义序列 · Drop ANSI escapes."""
    return _ANSI_RE.sub("", text or "")


def mask_secrets(text: str) -> str:
    """敏感键的值掩码为 ``***`` · Mask values of secret-looking keys."""
    return _SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text or "")


def sanitize_preview(text: str, *, limit: int = MAX_PREVIEW_CHARS) -> str:
    """结果预览清洗：去 ANSI → 掩码敏感值 → 截断 · Sanitise a result preview."""
    value = mask_secrets(strip_ansi(str(text or "")))
    if len(value) > limit:
        value = value[: max(limit - 1, 0)] + "…"
    return value


def looks_failed(text: str) -> bool:
    """工具结果是否**看起来失败**（只用于事件里的 ``error`` 标记）· Failure hint.

    框架侧捕获的异常、工具自己返回的错误都以 ``Error`` / ``FATAL`` / traceback
    开头（见 ``core/loop.py`` 的错误文案）。判据刻意保守：宁可漏标，
    也不把一个正常结果标成错误。
    """
    head = (text or "").lstrip()[:24].lower()
    return head.startswith(("error", "fatal", "traceback"))


# ══════════════════════════════════════════════════════════════════════
# 开关读取 · Mode resolution
# ══════════════════════════════════════════════════════════════════════

#: 非法取值只 WARN 一次（每回合刷屏 = 噪音）
_warned_bad_mode = False


def mode(agent: str = "") -> str:
    """生效的显示模式 · Effective tool-display mode（现读，不缓存）.

    Args:
        agent: Profile 名（空 = 实例层）。支持按本体灰度。

    Returns:
        ``"txt"`` / ``"cot"``。配置读不到或取值非法 ⇒ ``"txt"``
        （不改现有可见行为）+ 一行 WARN（可发现的降级，不静默）。
    """
    global _warned_bad_mode
    try:
        from shepherd.config_loader import load_config_value

        raw = load_config_value(CONFIG_PATH, agent=agent or "")
    except Exception as exc:  # noqa: BLE001 - 开关自己坏掉不许拖垮工具执行
        logger.warning("显示模式读取失败（%s agent=%s）⇒ 按 txt 处理: %s",
                       CONFIG_PATH, agent or "-", exc)
        return MODE_FALLBACK
    value = str(raw or "").strip().lower()
    if value in MODES:
        return value
    if not _warned_bad_mode:
        _warned_bad_mode = True
        logger.warning("非法 %s=%r ⇒ 按 txt 处理（可选：%s）",
                       CONFIG_PATH, raw, " | ".join(MODES))
        print(
            f"[feishu-cot] ⚠️ 非法 {CONFIG_PATH}={raw!r} ⇒ 按 txt 处理"
            f"（可选：{' | '.join(MODES)}）",
            flush=True,
        )
    return MODE_FALLBACK


def is_cot_mode(agent: str = "") -> bool:
    """当前是否 ``cot`` 模式 · Is the native CoT display mode on?"""
    return mode(agent) == MODE_COT


# ══════════════════════════════════════════════════════════════════════
# 事件编码 · Event encoding
# ══════════════════════════════════════════════════════════════════════

def _fit_content(event_type: str, payload: dict) -> str:
    """把 payload 序列化成 ``content`` 字符串，并**压到字节上限内**.

    超限时按事件类型缩**最大的那个字段**（预览 / 错误文案）—— 整条事件丢掉
    会让思考过程少一步，缩预览只少几个字（设计：单事件 ≤2000 字节）。
    """
    content = json.dumps(payload, ensure_ascii=False)

    def _bytes(value: str) -> int:
        return len(value.encode("utf-8"))

    if _bytes(content) <= MAX_EVENT_BYTES:
        return content
    if event_type == EV_TOOL_CALL_RESULT:
        code = payload.get("content") or {}
        if isinstance(code, dict) and isinstance(code.get("code"), str):
            # 逐级减半直到装得下（最多 12 次：1500 → 1 字符）
            text = code["code"]
            for _ in range(12):
                if not text:
                    break
                text = text[: len(text) // 2]
                code["code"] = text
                content = json.dumps(payload, ensure_ascii=False)
                if _bytes(content) <= MAX_EVENT_BYTES:
                    return content
    # 兜底：去掉可选的大字段（只留判定/定位所需）
    for key in ("error", "title", "message"):
        if key in payload:
            payload.pop(key, None)
            content = json.dumps(payload, ensure_ascii=False)
            if _bytes(content) <= MAX_EVENT_BYTES:
                return content
    # 最后兜底：清空预览正文（payload 本身仍然合法 JSON —— 绝不吐半截 JSON，
    # 那会被平台判成 content 非法，整批事件被拒）
    if isinstance(payload.get("content"), dict):
        payload["content"]["code"] = ""
    content = json.dumps(payload, ensure_ascii=False)
    if _bytes(content) <= MAX_EVENT_BYTES:
        return content
    return json.dumps({"message": "…"}, ensure_ascii=False)


# ══════════════════════════════════════════════════════════════════════
# 运行时文件（孤儿收尾）· Runtime file for orphan recovery
# ══════════════════════════════════════════════════════════════════════

#: 状态文件路径覆盖（测试 / 多实例用；空 = 运行时数据目录下的默认位置）
_STATE_PATH_OVERRIDE = ""
#: 状态文件名（``$SHEPHERD_HOME/data/`` 下）
_STATE_FILE_NAME = "feishu-cot-open.json"


def set_state_path(path: str) -> None:
    """覆盖孤儿状态文件路径（测试 / 排障用）· Override the orphan state file."""
    global _STATE_PATH_OVERRIDE
    _STATE_PATH_OVERRIDE = str(path or "")


def state_path() -> str:
    """孤儿状态文件路径 · Path of the orphan state file."""
    if _STATE_PATH_OVERRIDE:
        return _STATE_PATH_OVERRIDE
    env = (os.environ.get("SHEPHERD_FEISHU_COT_STATE") or "").strip()
    if env:
        return env
    try:
        from shepherd.paths import get_data_dir

        return os.path.join(get_data_dir(), _STATE_FILE_NAME)
    except Exception:  # noqa: BLE001 - 取不到数据目录 ⇒ 不用孤儿文件（不阻断）
        return ""


_state_lock = threading.Lock()


def _load_state() -> dict[str, dict]:
    path = state_path()
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001 - 坏文件不许影响启动
        logger.warning("CoT 运行时文件读取失败（%s）：%s", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(data: dict[str, dict]) -> None:
    path = state_path()
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001 - 落盘失败只留日志
        logger.warning("CoT 运行时文件写入失败（%s）：%s", path, exc)


def _register_orphan(session: CotSession) -> None:
    """创建成功 ⇒ 记下 cot_id/message_id（进程死了下次补收尾）."""
    cot_id = str(session.cot_id or "")
    if not cot_id:
        return
    # 平台 cot_id 是纯数字串。``<MagicMock …>`` 这类**必须**拦在门外：
    # 一旦写进生产状态文件，每次网关启动都会拿它去补收尾，稳定刷 WARN 且永远收不掉
    # （2026-12-03 实测：测试没隔离 SHEPHERD_HOME，往实例文件写了 3 条假记录）。
    if "<" in cot_id or "MagicMock" in cot_id:
        logger.warning(
            "CoT 运行态登记跳过：cot_id 不像平台 ID（%r）—— 疑似 mock / 未初始化",
            cot_id,
        )
        return
    with _state_lock:
        data = _load_state()
        data[session.chat_id] = {
            "cot_id": session.cot_id,
            "message_id": session.message_id,
            "chat_id": session.chat_id,
            "created_at": int(time.time()),
        }
        _save_state(data)


def _forget_orphan(chat_id: str, cot_id: str = "") -> None:
    """收尾成功 / 放弃 ⇒ 从运行时文件里摘掉."""
    with _state_lock:
        data = _load_state()
        entry = data.get(chat_id)
        if entry is None:
            return
        if cot_id and entry.get("cot_id") not in ("", cot_id):
            return  # 同会话已换了新的 CoT ⇒ 不是这条
        data.pop(chat_id, None)
        _save_state(data)


#: 孤儿条目最长保留（秒）：超过就**放弃**（气泡可能早已被删 / 会话解散）。
#: 不收尾会一直重试（每次启动一次 HTTP），留个上限比无限重试干净。
ORPHAN_MAX_AGE_SEC = 7 * 24 * 3600


def recover_orphans(adapter: Any = None) -> int:
    """启动时补收尾：上次进程留下的 CoT ⇒ RUN_ERROR + complete.

    best effort：失败只留日志、**条目保留**（下次启动再试）；超过
    :data:`ORPHAN_MAX_AGE_SEC` 的条目直接放弃（气泡可能早已不存在）。
    返回处理条数。
    """
    if adapter is None:
        return 0
    entries = _load_state()
    if not entries:
        return 0
    now = time.time()
    done = 0
    for chat_id, info in list(entries.items()):
        cot_id = str(info.get("cot_id") or "")
        message_id = str(info.get("message_id") or "")
        created_at = float(info.get("created_at") or 0)
        if not cot_id:
            _forget_orphan(chat_id)
            continue
        if created_at and (now - created_at) > ORPHAN_MAX_AGE_SEC:
            print(
                f"[feishu-cot] 🧹 放弃过期孤儿 CoT chat={chat_id} cot={cot_id}"
                f"（超过 {ORPHAN_MAX_AGE_SEC // 86400} 天）",
                flush=True,
            )
            _forget_orphan(chat_id, cot_id)
            continue
        event = _make_event(
            EV_RUN_ERROR,
            {"threadId": str(info.get("chat_id") or chat_id),
             "runId": "turn-orphan", "message": _ERROR_RESTART},
        )
        try:
            adapter.cot_write_sync(cot_id, message_id, [event])
        except Exception as exc:  # noqa: BLE001
            logger.warning("孤儿 CoT 写入 RUN_ERROR 失败（%s）：%s", cot_id, exc)
        ok = False
        try:
            ok = bool(adapter.cot_complete_sync(cot_id, message_id, reason="error"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("孤儿 CoT 收尾失败（%s）：%s", cot_id, exc)
        if ok:
            # 只有**真收尾成功**才摘掉：失败留下的条目下次启动重试（否则一次网络
            # 抖动就把一条永远停在 Working 的气泡永久遗弃）
            _forget_orphan(chat_id, cot_id)
        done += 1
        print(
            f"[feishu-cot] 🧹 补收尾孤儿 CoT chat={chat_id} cot={cot_id} "
            f"complete={'ok' if ok else 'failed（已留日志，下次启动重试）'}",
            flush=True,
        )
    return done


# ══════════════════════════════════════════════════════════════════════
# 会话 · Session（一条 CoT 气泡 = 一个回合）
# ══════════════════════════════════════════════════════════════════════

def _make_event(event_type: str, payload: dict, *, timestamp: str = "") -> dict:
    """一条 AG-UI 事件 · One AG-UI event（``content`` 是 JSON **字符串**）."""
    return {
        "event_type": event_type,
        "content": _fit_content(event_type, payload),
        "timestamp": timestamp or str(int(time.time() * 1000)),
    }


class CotSession:
    """一个回合的思考过程气泡 · One turn's CoT bubble.

    **不是线程安全对象**：``tool_start`` / ``tool_end`` / ``finish`` 都从回合线程
    调用（A1 单上下文单线程），内部缓冲与写串行各自加锁只为保护「写线程 vs
    收尾线程」这一对。
    """

    def __init__(self, adapter: Any, chat_id: str, *, anchor: str = "", agent: str = ""):
        self.adapter = adapter
        self.chat_id = chat_id
        self.anchor = anchor or ""
        self.agent = agent or ""
        self.run_id = f"turn-{uuid.uuid4().hex[:12]}"
        self.cot_id = ""
        self.message_id = ""
        self._cond = threading.Condition(threading.Lock())
        self._io_lock = threading.Lock()
        self._events: list[dict] = []
        self._stop = False
        self._closed = False
        self._writer: threading.Thread | None = None
        self._last_event_at = time.time()
        self._last_ts = 0
        self._seq = 0
        self._inflight: dict[str, str] = {}
        self._open_by_name: dict[str, list[str]] = {}
        self._write_failures = 0
        self._complete_attempts = 0

    # ── 状态查询 · State ─────────────────────────────

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def inflight(self) -> int:
        return len(self._inflight)

    def stale_for_new_turn(self) -> bool:
        """这个会话是不是**上一轮**的残留（本轮该另起一条）· Stale turn leftover?

        判据 = 还没关、**没有在途工具**、且已经 ``STALE_TURN_SEC`` 没有事件。
        「有在途工具」不算残留：群里两条 lane 并发时，另一条正在跑工具。
        """
        return (
            not self._closed
            and not self._inflight
            and (time.time() - self._last_event_at) >= STALE_TURN_SEC
        )

    def idle_expired(self, now: float | None = None) -> bool:
        """空闲兜底判据（无在途工具且 15 分钟无事件）· Idle fallback."""
        now = time.time() if now is None else now
        return (
            not self._closed
            and not self._inflight
            and (now - self._last_event_at) >= IDLE_FINISH_SEC
        )

    # ── 生命周期 · Lifecycle ─────────────────────────

    def start(self) -> bool:
        """建 CoT + 写 RUN_STARTED（懒创建的唯一入口）· Create the bubble.

        Returns:
            ``True`` = 气泡已建好；``False`` = 创建失败（调用方决定回落，
            本层只留日志 —— 失败不得影响工具执行）。
        """
        try:
            created = self.adapter.cot_create_sync(self.chat_id)
        except Exception as exc:  # noqa: BLE001 - 创建失败绝不冒泡
            created = None
            reason = f"{type(exc).__name__}: {exc}"
            self.adapter.last_cot_error = reason
        else:
            reason = str(getattr(self.adapter, "last_cot_error", "") or "unknown")
        if not created:
            print(
                f"[feishu-cot] ⚠️ 创建思考过程消息失败 chat={self.chat_id}：{reason}",
                flush=True,
            )
            return False
        self.cot_id = str(created.get("cot_id") or "")
        self.message_id = str(created.get("message_id") or "")
        if not self.cot_id:
            print(
                f"[feishu-cot] ⚠️ 创建思考过程消息返回缺 cot_id chat={self.chat_id}",
                flush=True,
            )
            return False
        _register_orphan(self)
        self._push(_make_event(
            EV_RUN_STARTED,
            {"threadId": self.chat_id, "runId": self.run_id},
            timestamp=self._next_ts(),
        ))
        self._ensure_writer()
        return True

    def tool_start(
        self, *, call_id: str = "", tool_name: str = "", title: str = "", args_preview: str = ""
    ) -> None:
        """工具开始 ⇒ TOOL_CALL_START（＋ TOOL_CALL_ARGS 预览）· Tool start event.

        ``args_preview``：人类可读、已截断的参数预览（与 txt 工具行同源）。
        飞书客户端把它渲染在工具名下方 —— **不是**原始结构化参数；原始参数对象
        仍然不发（``TOOL_CALL_ARGS`` 只承载预览串，且调用方已按隐私边界裁剪）。
        """
        cid = self._normalize_call_id(call_id, tool_name)
        self._inflight[cid] = tool_name
        self._open_by_name.setdefault(tool_name, []).append(cid)
        payload: dict[str, Any] = {
            "toolCallId": cid,
            "title": title or tool_name,
            "toolCallName": tool_name,
        }
        # 卡片自绘图标（``icon: "default"``）在手机上不可见 ⇒ 用户裁定取消绘制
        # （2026-12-03）。emoji 改由标题承载（图标 + 工具名 + 参数），一行一个图标。
        if TOOL_ICON:
            payload["icon"] = TOOL_ICON
        self._push(_make_event(EV_TOOL_CALL_START, payload, timestamp=self._next_ts()))
        if args_preview:
            self._push(_make_event(
                EV_TOOL_CALL_ARGS,
                {"toolCallId": cid, "delta": sanitize_preview(args_preview, limit=120)},
                timestamp=self._next_ts(),
            ))

    def tool_end(
        self,
        *,
        call_id: str = "",
        tool_name: str = "",
        preview: str = "",
        error: str = "",
        include_preview: bool = True,
    ) -> None:
        """工具结束 ⇒ TOOL_CALL_END（＋ TOOL_CALL_RESULT）· Tool end events.

        ``include_preview=False``（群聊）⇒ 不发 RESULT：事件里只留工具名与状态，
        结果预览不出群（隐私边界）。
        """
        cid = self._resolve_call_id(call_id, tool_name)
        self._inflight.pop(cid, None)
        self._push(_make_event(
            EV_TOOL_CALL_END, {"toolCallId": cid}, timestamp=self._next_ts()
        ))
        if not (include_preview or error):
            return
        payload: dict[str, Any] = {
            "messageId": f"result-{cid}",
            "toolCallId": cid,
            "role": "tool",
            "content": {"type": "code", "code": sanitize_preview(preview)},
        }
        if error:
            payload["error"] = sanitize_preview(error, limit=200)
        self._push(_make_event(
            EV_TOOL_CALL_RESULT, payload, timestamp=self._next_ts()
        ))

    def finish(self, *, reason: str = "done", message: str = "") -> None:
        """收尾 · Close the bubble（RUN_FINISHED / RUN_ERROR → complete）.

        ``reason``：``done``（正常）/ ``error``（异常）。**幂等**：重复调用只生效一次。
        整个过程 try/except 包住 —— 收尾失败只留日志。
        """
        with self._cond:
            if self._closed:
                return
            self._closed = True
            if reason == "error":
                envelope = _make_event(
                    EV_RUN_ERROR,
                    {
                        "threadId": self.chat_id,
                        "runId": self.run_id,
                        "message": (message or "error")[:200],
                    },
                    timestamp=self._next_ts(),
                )
            else:
                envelope = _make_event(
                    EV_RUN_FINISHED,
                    {"threadId": self.chat_id, "runId": self.run_id},
                    timestamp=self._next_ts(),
                )
            self._events.append(envelope)
            self._stop = True
            self._cond.notify_all()
        try:
            self._drain_and_complete(reason)
        except Exception as exc:  # noqa: BLE001 - 收尾失败绝不冒泡
            logger.warning("CoT 收尾异常（chat=%s cot=%s）：%s",
                           self.chat_id, self.cot_id, exc)
            print(f"[feishu-cot] ⚠️ 收尾异常 chat={self.chat_id}：{exc}", flush=True)
        if self.cot_id:
            _forget_orphan(self.chat_id, self.cot_id)
        _drop_session(self)

    # ── 事件缓冲 · Event buffer ─────────────────────

    def _next_ts(self) -> str:
        """严格递增的毫秒时间戳（同批同毫秒也算递增）· Strictly increasing ms."""
        now_ms = int(time.time() * 1000)
        self._last_ts = max(now_ms, self._last_ts + 1)
        return str(self._last_ts)

    def _normalize_call_id(self, call_id: str, tool_name: str) -> str:
        """工具调用 id：优先用核心循环给的 ``tc["id"]``，缺了就本地生成."""
        value = str(call_id or "").strip()
        if value:
            return value
        self._seq += 1
        return f"call-{self._seq}-{tool_name or 'tool'}"

    def _resolve_call_id(self, call_id: str, tool_name: str) -> str:
        """结束事件找同一次调用的 id：显式 id 优先，否则按工具名取最早未结束的."""
        value = str(call_id or "").strip()
        if value:
            return value
        open_ids = self._open_by_name.get(tool_name) or []
        while open_ids:
            candidate = open_ids.pop(0)
            if candidate in self._inflight:
                return candidate
        self._seq += 1
        return f"call-{self._seq}-{tool_name or 'tool'}"

    def _push(self, event: dict) -> None:
        """入队（并唤醒写线程）· Enqueue one event."""
        with self._cond:
            if self._closed:
                return
            self._events.append(event)
            self._last_event_at = time.time()
            self._cond.notify_all()
        self._ensure_writer()

    def _take_batch(self, limit: int) -> list[dict]:
        with self._cond:
            batch = self._events[:limit]
            del self._events[:limit]
            return batch

    # ── 写线程 · Writer ─────────────────────────────

    def _ensure_writer(self) -> None:
        if self._writer is not None:
            return
        writer = threading.Thread(
            target=self._run_writer,
            name=f"feishu-cot-{self.chat_id[-8:]}",
            daemon=True,
        )
        self._writer = writer
        try:
            writer.start()
        except Exception as exc:  # noqa: BLE001 - 起不来线程 ⇒ 收尾时整批写
            self._writer = None
            logger.warning("CoT 写线程启动失败（chat=%s）：%s", self.chat_id, exc)

    def _run_writer(self) -> None:
        """写线程：合并窗口 → 单批 ≤50 → 串行写（一次 HTTP 一批）."""
        while True:
            with self._cond:
                while not self._events and not self._stop:
                    self._cond.wait(0.5)
                if not self._events and self._stop:
                    return
                if self._events and not self._stop:
                    # 合并窗口：同一轮工具里紧挨着的几个事件合成一批
                    self._cond.wait(MERGE_WINDOW_SEC)
                batch = self._events[:MAX_EVENTS_PER_BATCH]
                del self._events[:MAX_EVENTS_PER_BATCH]
            if not batch:
                continue
            try:
                with self._io_lock:
                    self._write(batch)
            except Exception as exc:  # noqa: BLE001 - 写线程不许死
                logger.warning("CoT 写线程异常（chat=%s）：%s", self.chat_id, exc)

    def _write(self, batch: list[dict]) -> bool:
        """写一批事件（调用方必须已持有 ``_io_lock``）· Write one batch."""
        if not batch or not self.cot_id:
            return False
        try:
            ok = bool(
                self.adapter.cot_write_sync(self.cot_id, self.message_id, batch)
            )
        except Exception as exc:  # noqa: BLE001 - 写入失败只留日志
            ok = False
            reason = f"{type(exc).__name__}: {exc}"
        else:
            reason = str(getattr(self.adapter, "last_cot_error", "") or "")
        if not ok:
            self._write_failures += 1
            # 只在头几次出声：写失败可能连续发生（网络抖动），别把日志刷成墙
            if self._write_failures <= 3:
                print(
                    f"[feishu-cot] ⚠️ 思考过程写入失败（第 {self._write_failures} 次，"
                    f"{len(batch)} 条）cot={self.cot_id}：{reason or 'unknown'}",
                    flush=True,
                )
        return ok

    def _drain_and_complete(self, reason: str) -> None:
        """把剩余事件写完，再 complete · Flush leftovers then complete."""
        if not self.cot_id:
            return
        writer = self._writer
        if writer is not None and writer.is_alive():
            writer.join(timeout=10.0)
        with self._io_lock:
            while True:
                leftover = self._take_batch(MAX_EVENTS_PER_BATCH)
                if not leftover:
                    break
                self._write(leftover)
            self._complete_attempts += 1
            try:
                ok = bool(
                    self.adapter.cot_complete_sync(
                        self.cot_id, self.message_id, reason=reason
                    )
                )
            except Exception as exc:  # noqa: BLE001
                ok = False
                err = f"{type(exc).__name__}: {exc}"
            else:
                err = str(getattr(self.adapter, "last_cot_error", "") or "")
        if ok:
            print(
                f"[feishu-cot] ✅ 收尾完成 chat={self.chat_id} cot={self.cot_id} "
                f"reason={reason}",
                flush=True,
            )
        else:
            print(
                f"[feishu-cot] ⚠️ 收尾 complete 失败 chat={self.chat_id} "
                f"cot={self.cot_id}：{err or 'unknown'}（客户端可能停在 Working）",
                flush=True,
            )


# ══════════════════════════════════════════════════════════════════════
# 会话登记表 · Session registry
# ══════════════════════════════════════════════════════════════════════

#: ``chat_id → CotSession``（一条会话同一时刻最多一条气泡）
_sessions: dict[str, CotSession] = {}
_sessions_lock = threading.Lock()
_watchdog: threading.Thread | None = None


def _drop_session(session: CotSession) -> None:
    with _sessions_lock:
        current = _sessions.get(session.chat_id)
        if current is session:
            _sessions.pop(session.chat_id, None)


def open_sessions() -> dict[str, CotSession]:
    """当前未收尾的会话快照（排错 / 测试用）· Snapshot of open sessions."""
    with _sessions_lock:
        return dict(_sessions)


def reset(*, finish: bool = False) -> None:
    """清空登记表（测试 / 关停用）· Clear the registry.

    Args:
        finish: ``True`` ⇒ 先给每个未收尾的会话补一次正常收尾（关停时用）。
    """
    if finish:
        for session in open_sessions().values():
            try:
                session.finish(reason="done")
            except Exception as exc:  # noqa: BLE001 - reset 是测试/停机路径，收尾失败只留日志
                logger.warning("reset 收尾气泡失败（chat=%s）：%s", session.chat_id, exc)
    with _sessions_lock:
        _sessions.clear()


def _ensure_watchdog() -> None:
    """空闲兜底线程（懒建，一次）· Idle-fallback watchdog."""
    global _watchdog
    if _watchdog is not None and _watchdog.is_alive():
        return
    thread = threading.Thread(
        target=_watchdog_loop, name="feishu-cot-watchdog", daemon=True
    )
    _watchdog = thread
    try:
        thread.start()
    except Exception as exc:  # noqa: BLE001
        _watchdog = None
        logger.warning("CoT 空闲兜底线程启动失败：%s", exc)


def _watchdog_loop() -> None:
    while True:
        time.sleep(60.0)
        try:
            for session in open_sessions().values():
                if session.idle_expired():
                    print(
                        f"[feishu-cot] ⏱ 空闲兜底收尾 chat={session.chat_id} "
                        f"cot={session.cot_id}（{int(IDLE_FINISH_SEC)}s 无事件）",
                        flush=True,
                    )
                    session.finish(reason="done")
        except Exception as exc:  # noqa: BLE001 - 兜底线程不许死
            logger.warning("CoT 空闲兜底线程异常：%s", exc)


def _session_for(
    adapter: Any, chat_id: str, *, anchor: str = "", agent: str = ""
) -> CotSession | None:
    """取本会话的**当前**气泡（没有就懒创建）· Get-or-create the bubble."""
    with _sessions_lock:
        existing = _sessions.get(chat_id)
    if existing is not None and existing.stale_for_new_turn():
        # 上一轮没收到投递（异常 / 中断）⇒ 先收尾，别把这一轮的工具写进上一条
        existing.finish(reason="done")
        existing = None
    with _sessions_lock:
        existing = _sessions.get(chat_id)
        if existing is not None and not existing.closed:
            return existing
        session = CotSession(adapter, chat_id, anchor=anchor, agent=agent)
        _sessions[chat_id] = session
    if not session.start():
        _drop_session(session)
        return None
    _ensure_watchdog()
    return session


# ══════════════════════════════════════════════════════════════════════
# 状态层接口 · Status-layer API（三个动作 + 两个门禁）
# ══════════════════════════════════════════════════════════════════════

def tool_start(
    adapter: Any,
    chat_id: str,
    *,
    call_id: str = "",
    tool_name: str = "",
    title: str = "",
    args_preview: str = "",
    agent: str = "",
    anchor: str = "",
) -> bool:
    """工具开始 ⇒ 写进思考过程（回合内**第一次**调用才建气泡）.

    Returns:
        ``True`` = 已写进 CoT；``False`` = 没写（适配器缺失 / 创建失败 / 已关）。
        ``False`` 时状态层按模式回落（私聊回文本组、群聊静默）。
    """
    if adapter is None or not chat_id:
        return False
    try:
        session = _session_for(adapter, chat_id, anchor=anchor, agent=agent)
        if session is None:
            return False
        session.tool_start(
            call_id=call_id, tool_name=tool_name, title=title, args_preview=args_preview
        )
        return True
    except Exception as exc:  # noqa: BLE001 - CoT 失败绝不进主路
        logger.warning("CoT tool_start 失败（chat=%s tool=%s）：%s",
                       chat_id, tool_name, exc)
        return False


def tool_end(
    adapter: Any,
    chat_id: str,
    *,
    call_id: str = "",
    tool_name: str = "",
    result: str = "",
    is_group: bool = False,
    agent: str = "",
) -> None:
    """工具结束 ⇒ TOOL_CALL_END（＋ 私聊的 TOOL_CALL_RESULT）."""
    with _sessions_lock:
        session = _sessions.get(chat_id)
    if session is None or session.closed:
        return
    error = ""
    preview = ""
    if result:
        if looks_failed(result):
            error = sanitize_preview(result, limit=200)
        preview = result
    try:
        session.tool_end(
            call_id=call_id,
            tool_name=tool_name,
            preview=preview,
            error=error,
            # 群聊不带结果预览（隐私边界）；失败标记也不进群
            include_preview=not is_group,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("CoT tool_end 失败（chat=%s tool=%s）：%s",
                       chat_id, tool_name, exc)


def finish_turn(chat_id: str, *, reason: str = "done", message: str = "") -> None:
    """收尾本会话的思考过程（没有就 no-op）· Finish the turn's bubble."""
    if not chat_id:
        return
    with _sessions_lock:
        session = _sessions.get(chat_id)
    if session is None:
        return
    session.finish(reason=reason, message=message)


def suppress_heartbeat(chat_id: str, *, agent: str = "") -> bool:
    """``cot`` + 话题锚点 ⇒ 连心跳也不发（「零输出」第 3 条）· Silence heartbeats?

    ⚠️ **只**在 ``cot`` 模式下由话题锚点触发；``txt`` 模式的心跳门禁逐字不变
    （私聊发、群聊静默），``cot`` 也不放开它。
    """
    if not chat_id or not is_cot_mode(agent):
        return False
    try:
        from shepherd.gateway import card_topic, group_topic

        return bool(card_topic.current() or group_topic.current_anchor())
    except Exception:  # noqa: BLE001 - 取不到锚点 ⇒ 按「没有话题」处理
        return False
