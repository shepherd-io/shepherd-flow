"""网关侧 steering（A 档排队感知回执 + B 档 steer 槽）· gateway-side steering.

设计文档：docs/design/message-reliability.md（Steering — 忙碌时可注入）
docs/design/message-reliability.md §七（A＋B 档；C 档 interrupt 另开卡）

覆盖验收标准：
- **A 档**：worker 忙碌时**立即回执**，带当前任务状态（elapsed / iteration / tool）
- **B 档**：忙碌 + 普通文本 → 进 steer 槽（**不重放**为下一条）；图片/文件/命令/
  超长 → 照旧排队（设计 §4.4 / §4.9，不自行发挥）
- **不丢**：没来得及注入的补充在任务收尾**回队**（崩溃同理）
- **不重放**：已注入的补充打完 seen 标记，回队路径不再带回
- **零回归**：worker 空闲路径与改动前逐字一致（不入槽 / 不回执）

run_feishu.py 模块级有重依赖（LLM / WS Client），import 会卡，沿用
`tests/test_run_feishu_msg_worker.py` 的 AST 提取函数本体模式：所有被测函数
exec 进**同一个**命名空间 dict（等价模块全局，`global` 语句才生效）。
"""
from __future__ import annotations

import ast
import asyncio
import concurrent.futures
import json
import queue
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest

from shepherd.core.loop import INTERRUPT_FRESHNESS_SECONDS as _INTERRUPT_FRESHNESS_SECONDS
from shepherd.gateway.adapter_base import SendResult
from shepherd.gateway.delivery import (
    DeliveryEngine,
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    KIND_TOOL_PROGRESS,
)
from shepherd.gateway.feishu_adapter import (
    _build_mentions_map,
    _extract_text_from_content,
)
from shepherd.locales import LocaleManager

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

_STEER_MAX_CHARS = 2000

_FUNCS = [
    "_begin_task_state",
    "_finish_task_state",
    "_is_busy",
    "_take_pending_steer",
    "_steer_provider",
    "_task_progress_hook",
    # 硬超时卡（docs/design/gateway.md §六）：进度钩子/开工现在会刷新进展时钟 ⇒ 契约变更，
    # 真实现必须同批提进命名空间（否则 `_task_progress_hook` 里 NameError）。
    "_mark_progress",
    "_busy_status_text",
    "_message_text_and_type",
    "_steerable_reason",
    "_submit_msg",
    "_msg_worker_loop",
    # interrupt C 档（docs/design/message-reliability.md §十二）：`_submit_msg` 的显式中断闸门依赖它们，
    # 不提进命名空间就会 NameError（行为断言见 tests/test_run_feishu_interrupt.py）。
    "_interrupt_reason",
    "_interrupt_audit",
    "_request_interrupt",
    "_interrupt_provider",
    "_interrupt_outcome",
]

#: 中断相关的模块级常量（从 AST 取，避免与源码漂移）
_INTERRUPT_CONSTS = (
    "_INTERRUPT_COMMANDS",
    "_INTERRUPT_PREFIXES",
    "_INTERRUPT_BARE_STOP_MAX_CHARS",
)


def _const(name: str):
    for node in TREE.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"module-level constant {name} not found in {RUN_FEISHU}")


class _AuditStub:
    """审计替身：A+B 用例只在「忙碌 + 显式停止」时才可能触到审计（不写生产库）。"""

    def log_decision(self, **kwargs):
        pass

#: 回执发送函数单独提取 —— 默认被替换成「记录器」，需要真实现时用 ``_real_send_busy_ack``
_ACK_FUNC = "_send_busy_ack"


def _get_source(name: str) -> str:
    fn = next(
        (n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name), None
    )
    assert fn is not None, f"function {name} not found in {RUN_FEISHU}"
    return ast.get_source_segment(SOURCE, fn) or ""


class _AckSink:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def __call__(self, chat_id: str, text: str) -> None:
        self.sent.append((chat_id, text))

    @property
    def texts(self) -> list[str]:
        return [t for _, t in self.sent]


class _Recorder:
    def __init__(self):
        self.items: list = []

    def __call__(self, *args):
        self.items.append(args)


def _build_ns(*, ack=None, start_worker=None) -> dict:
    """把被测函数 exec 进同一个命名空间（共享的模块级状态）。"""
    marked: list[str] = []
    ns: dict = {
        "print": print,
        "time": time,
        "threading": threading,
        "queue": queue,
        "json": json,
        "concurrent": concurrent,
        "_STEER_MAX_CHARS": _STEER_MAX_CHARS,
        "_STEER_TEXT_TYPES": ("text", "post"),
        "_PENDING_STEER": [],
        "_STEER_LOCK": threading.Lock(),
        "_TASK_STATE": {
            "started_at": 0.0, "iteration": 0, "max_turns": 0, "tool": "", "tools": 0,
        },
        "_WORKER_BUSY": False,
        # 硬超时卡（docs/design/gateway.md §六）：`_task_progress_hook` / `_begin_task_state` 现在
        # 还会刷新进展时钟（卡死判定的证据）—— 契约变更，随源码一起提进命名空间。
        "_LAST_PROGRESS_AT": 0.0,
        # interrupt C 档的模块级状态（真源码里由模块加载时初始化）
        "_INTERRUPT_REQUEST": None,
        "_INTERRUPT_HITS": 0,
        "_INTERRUPT_FRESHNESS_SECONDS": _INTERRUPT_FRESHNESS_SECONDS,
        "_INTERRUPT_AUDIT": _AuditStub(),
        "_MSG_QUEUE": queue.Queue(),
        "_MSG_SHUTDOWN_SENTINEL": None,
        "_feishu_build_mentions_map": _build_mentions_map,
        "_feishu_extract_text": _extract_text_from_content,
        "_mark_processed": lambda mid: marked.append(mid),
        "reporter": types.SimpleNamespace(locales=LocaleManager("zh")),
        "_process_message": lambda *a, **kw: None,
        # ── 投递层统一入口（消息视觉分层卡）：出站收口，回执经 _deliver_out ──
        "Any": Any,
        "DeliveryEngine": DeliveryEngine,
        "KIND_FRAMEWORK_EVENT": KIND_FRAMEWORK_EVENT,
        "KIND_TOOL_PROGRESS": KIND_TOOL_PROGRESS,
        "KIND_RESPONSE": KIND_RESPONSE,
        "_ADAPTER_UNSET": object(),
        "_DELIVERY_ENGINE": DeliveryEngine(),
    }
    for _name in _INTERRUPT_CONSTS:
        ns[_name] = _const(_name)
    ns["_marked"] = marked
    ns["_start_msg_worker"] = start_worker if start_worker is not None else (lambda: None)
    for name in _FUNCS:
        fn = next(n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name)
        mod = ast.Module(body=[fn], type_ignores=[])
        exec(compile(mod, f"<rf:{name}>", "exec"), ns)
    # 回执函数最后提取（真实现），再按需替换成记录器 —— 被测的 `_submit_msg`
    # 通过同一个 ns 调用它，所以「回执发出去了什么」可被观察。
    _ack_fn = next(n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == _ACK_FUNC)
    _ack_mod = ast.Module(body=[_ack_fn], type_ignores=[])
    exec(compile(_ack_mod, f"<rf:{_ACK_FUNC}>", "exec"), ns)
    ns["_real_send_busy_ack"] = ns[_ACK_FUNC]
    ns[_ACK_FUNC] = ack if ack is not None else _AckSink()
    # 出站统一入口（真实现）：`_send_busy_ack` 经它出站，kind ⇒ 形态由投递层定
    _do = next(
        n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == "_deliver_out"
    )
    exec(compile(ast.Module(body=[_do], type_ignores=[]), "<rf:_deliver_out>", "exec"), ns)
    return ns


def _text_msg(text: str) -> dict:
    return {"event": {"message": {"content": json.dumps({"text": text}),
                                  "message_type": "text"}}}


def _post_msg(text: str) -> dict:
    content = json.dumps({"title": "T", "content": [[{"tag": "text", "text": text}]]})
    return {"event": {"message": {"content": content, "message_type": "post"}}}


def _image_msg() -> dict:
    return {"event": {"message": {"content": "{}", "message_type": "image"}}}


def _put_pending(ns, text: str, message_id: str = "p1") -> tuple:
    item = (_text_msg(text), message_id, "chat", {})
    with ns["_STEER_LOCK"]:
        ns["_PENDING_STEER"].append((text, item))
    return item


# ── A 档：空闲路径逐字一致 ─────────────────────────────

class TestIdlePathUnchanged:
    def test_idle_submit_only_enqueues(self):
        """worker 空闲 → 只入队：不入槽、不回执（与改动前逐字一致）。"""
        ns = _build_ns()
        ns["_submit_msg"](_text_msg("普通消息"), "m1", "chat", {})

        assert ns["_MSG_QUEUE"].qsize() == 1
        item = ns["_MSG_QUEUE"].get_nowait()
        assert item == (_text_msg("普通消息"), "m1", "chat", {})
        assert ns["_PENDING_STEER"] == []
        assert ns["_send_busy_ack"].sent == []

    def test_worker_started_before_submit(self):
        ns = _build_ns(start_worker=_Recorder())
        ns["_submit_msg"](_text_msg("x"), "m1", "chat", {})
        assert ns["_start_msg_worker"].items == [()]


# ── A 档：忙碌回执 ─────────────────────────────────────

class TestBusyAck:
    def _busy_ns(self, *, seconds_ago=0.0, iteration=3, max_turns=10, tool="read_file"):
        ns = _build_ns()
        ns["_WORKER_BUSY"] = True
        ns["_TASK_STATE"] = {
            "started_at": time.time() - seconds_ago,
            "iteration": iteration,
            "max_turns": max_turns,
            "tool": tool,
        }
        return ns

    def test_busy_image_gets_queued_ack_with_status(self):
        """忙碌 + 图片 → 排队 + 回执（带 elapsed / iteration / tool）。"""
        ns = self._busy_ns(seconds_ago=300)
        ns["_submit_msg"](_image_msg(), "m2", "chat", {})

        assert ns["_PENDING_STEER"] == []
        assert ns["_MSG_QUEUE"].qsize() == 1
        assert len(ns["_send_busy_ack"].sent) == 1
        chat_id, text = ns["_send_busy_ack"].sent[0]
        assert chat_id == "chat"
        assert "已排队" in text
        assert "已运行 5 分钟" in text
        assert "第 3/10 轮" in text
        assert "read_file" in text
        assert "上一秒" not in text

    def test_status_uses_seconds_under_a_minute(self):
        ns = self._busy_ns(seconds_ago=42)
        status = ns["_busy_status_text"]()
        assert "已运行 42 秒" in status or "已运行 41 秒" in status
        assert "分钟" not in status

    def test_status_without_started_at_is_zero(self):
        ns = _build_ns()
        assert "已运行 0 秒" in ns["_busy_status_text"]()

    def test_status_placeholder_for_missing_tool(self):
        ns = self._busy_ns(tool="")
        assert "正在执行: -" in ns["_busy_status_text"]()


# ── B 档：可 steer 判定（设计 §4.4 / §4.9）─────────────

class TestSteerEligibility:
    def test_plain_text_is_steerable(self):
        ns = _build_ns()
        assert ns["_steerable_reason"]("只改描述，别动骨架", "text") == ""

    def test_post_rich_text_is_steerable(self):
        ns = _build_ns()
        assert ns["_steerable_reason"]("富文本补充", "post") == ""

    def test_image_is_not_steerable(self):
        ns = _build_ns()
        assert ns["_steerable_reason"]("", "image") == "non_text"

    def test_file_is_not_steerable(self):
        ns = _build_ns()
        assert ns["_steerable_reason"](" ", "file") == "non_text"

    @pytest.mark.parametrize("cmd", ["/new", "/stop", "/cancel", "  /restart"])
    def test_commands_go_to_queue(self, cmd):
        """命令（含 /stop）→ 排队：v1 不做 interrupt，命令绝不能注入模型。"""
        ns = _build_ns()
        assert ns["_steerable_reason"](cmd, "text") == "command"

    def test_empty_text_goes_to_queue(self):
        ns = _build_ns()
        assert ns["_steerable_reason"]("   \n ", "text") == "empty"

    def test_single_over_cap_goes_to_queue(self):
        ns = _build_ns()
        assert ns["_steerable_reason"]("x" * (_STEER_MAX_CHARS + 1), "text") == "too_long"

    def test_at_cap_is_steerable(self):
        ns = _build_ns()
        assert ns["_steerable_reason"]("x" * _STEER_MAX_CHARS, "text") == ""

    def test_pending_full_goes_to_queue(self):
        """槽已接近上限（连发）→ 后来的补充走排队（防上下文爆炸）。"""
        ns = _build_ns()
        _put_pending(ns, "x" * _STEER_MAX_CHARS)
        assert ns["_steerable_reason"]("再来一条", "text") == "pending_full"


class TestBusyRouting:
    def test_busy_plain_text_steered_not_queued(self):
        """B 档核心：忙碌 + 普通文本 → 入槽 + steered 回执 + **不入队**（不重放）。"""
        ns = _build_ns()
        ns["_WORKER_BUSY"] = True
        ns["_submit_msg"](_text_msg("补充：别动骨架"), "m3", "chat", {})

        assert ns["_MSG_QUEUE"].qsize() == 0, "steer 的消息不得再排一遍队（会重放）"
        assert len(ns["_PENDING_STEER"]) == 1
        text, item = ns["_PENDING_STEER"][0]
        assert text == "补充：别动骨架"
        assert item[1] == "m3"
        assert len(ns["_send_busy_ack"].sent) == 1
        assert "已收到补充" in ns["_send_busy_ack"].sent[0][1]

    def test_busy_post_rich_text_steered(self):
        ns = _build_ns()
        ns["_WORKER_BUSY"] = True
        ns["_submit_msg"](_post_msg("富文本补充"), "m4", "chat", {})
        # 富文本经与 `_process_message` 同源的提取（标题 + 正文），原样进槽
        assert len(ns["_PENDING_STEER"]) == 1
        assert "富文本补充" in ns["_PENDING_STEER"][0][0]
        assert ns["_MSG_QUEUE"].qsize() == 0

    def test_busy_command_queued_with_ack(self):
        ns = _build_ns()
        ns["_WORKER_BUSY"] = True
        ns["_submit_msg"](_text_msg("/new"), "m5", "chat", {})
        assert ns["_PENDING_STEER"] == []
        assert ns["_MSG_QUEUE"].qsize() == 1
        assert "已排队" in ns["_send_busy_ack"].sent[0][1]

    def test_busy_too_long_queued(self):
        ns = _build_ns()
        ns["_WORKER_BUSY"] = True
        ns["_submit_msg"](_text_msg("x" * (_STEER_MAX_CHARS + 1)), "m6", "chat", {})
        assert ns["_PENDING_STEER"] == []
        assert ns["_MSG_QUEUE"].qsize() == 1

    def test_race_worker_just_finished_goes_to_queue(self):
        """竞态：判定时忙碌、入槽前任务已收尾 → 排队（不让消息卡在槽里等下个任务）。"""
        ns = _build_ns()
        ns["_is_busy"] = lambda: True  # 骗过第一次判定
        ns["_WORKER_BUSY"] = False     # 但锁内复核发现已收尾
        ns["_submit_msg"](_text_msg("补充"), "m7", "chat", {})

        assert ns["_PENDING_STEER"] == []
        assert ns["_MSG_QUEUE"].qsize() == 1
        assert "已排队" in ns["_send_busy_ack"].sent[0][1]

    def test_extraction_same_path_as_process_message(self):
        """文本提取与 `_process_message` 同源（否则会出现回执/处理错位）。"""
        ns = _build_ns()
        text, msg_type = ns["_message_text_and_type"](_post_msg("富文本"))
        assert msg_type == "post"
        assert "富文本" in text
        body = _get_source("_process_message")
        assert "_feishu_build_mentions_map" in body
        assert "_feishu_extract_text(content_str, _msg_type, _mentions)" in body
        assert "_feishu_extract_text(_content_str, _msg_type, _mentions)" in _get_source(
            "_message_text_and_type"
        )


# ── B 档：槽的进出（不重放 / 不丢）─────────────────────

class TestSlotLifecycle:
    def test_provider_drains_and_joins_with_newline(self):
        ns = _build_ns()
        _put_pending(ns, "第一条", "p1")
        _put_pending(ns, "第二条", "p2")

        text = ns["_steer_provider"]()
        assert text == "第一条\n第二条"
        assert ns["_PENDING_STEER"] == []
        assert ns["_marked"] == ["p1", "p2"], "已注入的消息必须打 seen（防重投重复注入）"
        assert ns["_steer_provider"]() is None

    def test_finish_requeues_undrained_steer(self):
        """**不丢**：没来得及注入的补充在收尾时回队当下一轮。"""
        ns = _build_ns()
        item = _put_pending(ns, "来不及注入", "p9")
        ns["_WORKER_BUSY"] = True

        ns["_finish_task_state"]()

        assert ns["_WORKER_BUSY"] is False
        assert ns["_PENDING_STEER"] == []
        assert ns["_MSG_QUEUE"].qsize() == 1
        requeued = ns["_MSG_QUEUE"].get_nowait()
        assert requeued == item
        assert requeued == (_text_msg("来不及注入"), "p9", "chat", {})

    def test_injected_steer_is_never_requeued(self):
        """**不重放**：已注入（被 provider 取走）→ 收尾不再回队。"""
        ns = _build_ns()
        _put_pending(ns, "已注入", "p10")
        ns["_WORKER_BUSY"] = True

        assert ns["_steer_provider"]() == "已注入"
        ns["_finish_task_state"]()

        assert ns["_MSG_QUEUE"].qsize() == 0
        assert ns["_marked"] == ["p10"]

    def test_progress_hook_records_only_while_busy(self):
        ns = _build_ns()
        ns["_task_progress_hook"]({"iteration": 2, "max_turns": 10, "tool": "grep"})
        assert ns["_TASK_STATE"]["iteration"] == 0, "空闲时 loop 进度不该写状态"
        # 硬超时卡（docs/design/gateway.md §六）契约变更：工具计数同样**只在忙碌时**累加
        assert ns["_TASK_STATE"]["tools"] == 0

        ns["_WORKER_BUSY"] = True
        ns["_task_progress_hook"]({"iteration": 2, "max_turns": 10, "tool": "grep"})
        assert ns["_TASK_STATE"] == {
            "started_at": ns["_TASK_STATE"]["started_at"],
            "iteration": 2,
            "max_turns": 10,
            "tool": "grep",
            # 契约变更（docs/design/gateway.md §六）：一次带工具名的上报 = 一次工具执行
            # （硬超时框架事件的「关键事实：N 轮 / M 次工具」靠它）
            "tools": 1,
        }

    def test_begin_task_state_resets_and_marks_busy(self):
        ns = _build_ns()
        ns["_TASK_STATE"].update({"started_at": 1.0, "iteration": 7, "max_turns": 9, "tool": "x"})
        ns["_begin_task_state"]()

        assert ns["_is_busy"]() is True
        assert ns["_TASK_STATE"]["iteration"] == 0
        assert ns["_TASK_STATE"]["max_turns"] == 0
        assert ns["_TASK_STATE"]["tool"] == ""
        assert ns["_TASK_STATE"]["started_at"] > 1.0


# ── worker loop 接线（busy 标记 + 收尾回队）────────────

class TestWorkerLoopWiring:
    def test_worker_marks_busy_then_finishes(self):
        ns = _build_ns()
        seen: list[bool] = []

        def fake_process(raw, message_id, chat_id, sender):
            seen.append(ns["_is_busy"]())

        ns["_process_message"] = fake_process
        t = threading.Thread(target=ns["_msg_worker_loop"], daemon=True)
        t.start()
        ns["_MSG_QUEUE"].put((_text_msg("hi"), "w1", "chat", {}))
        ns["_MSG_QUEUE"].put(None)
        t.join(timeout=2.0)

        assert not t.is_alive()
        assert seen == [True], "处理期间必须是忙碌态（忙碌回执的前提）"
        assert ns["_is_busy"]() is False

    def test_leftover_steer_requeued_and_processed_after_crash(self):
        """**崩溃不丢**：处理中来的补充在崩溃收尾时回队，并被当下一轮处理。"""
        ns = _build_ns()
        processed: list[str] = []

        def fake_process(raw, message_id, chat_id, sender):
            processed.append(message_id)
            if message_id == "boom":
                _put_pending(ns, "崩溃前的补充", "p-crash")
                raise RuntimeError("simulated crash")

        ns["_process_message"] = fake_process
        t = threading.Thread(target=ns["_msg_worker_loop"], daemon=True)
        t.start()
        ns["_MSG_QUEUE"].put((_text_msg("boom"), "boom", "chat", {}))
        # 崩溃后回队的补充消息会被继续处理 → 等它出现
        deadline = time.time() + 2.0
        while "p-crash" not in processed and time.time() < deadline:
            time.sleep(0.01)
        ns["_MSG_QUEUE"].put(None)
        t.join(timeout=2.0)

        assert not t.is_alive()
        assert processed == ["boom", "p-crash"]

    def test_ack_is_dispatched_off_the_calling_thread(self):
        """回执异步派发：`_submit_msg` 不等待发送（ws 事件循环绝不被阻塞）。"""
        sent: list[tuple[str, str]] = []

        async def _send(chat_id, text, msg_type="text"):
            # 适配器契约：send_message 必须返回 SendResult（投递层据此判定成败）
            sent.append((chat_id, text))
            return SendResult(success=True)

        finished = threading.Event()
        ns = _build_ns()
        ns["adapter"] = types.SimpleNamespace(send_message=_send)
        ns["_run_async"] = lambda coro, **kw: (asyncio.run(coro), finished.set())[0]
        ns["_STEER_ACK_EXECUTOR"] = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        ns["_WORKER_BUSY"] = True

        started = time.time()
        ns["_real_send_busy_ack"]("chat", "📨 测试回执")
        elapsed = time.time() - started
        assert elapsed < 0.5, "回执派发必须立即返回（不能同步等发送）"
        assert finished.wait(2.0), "回执线程池没有执行发送"
        assert sent == [("chat", "📨 测试回执")]


# ── 契约：网关 → loop 的接线（源码断言，防绕通）────────

class TestWiringContract:
    def test_process_message_supplies_steer_and_interrupt_providers(self):
        """网关 → loop 的两个供给：steer（A+B 档）与 interrupt（C 档）。"""
        seg = _get_source("_process_message")
        assert "gateway.process(" in seg
        assert "steer_provider=_steer_provider" in seg
        assert "interrupt_provider=_interrupt_provider" in seg
        assert "timeout=_gw_timeout" in seg

    def test_worker_loop_brackets_process_with_task_state(self):
        seg = _get_source("_msg_worker_loop")
        assert seg.index("_begin_task_state()") < seg.index("_process_message(")
        assert "_finish_task_state()" in seg
        # 收尾（回队/清 busy）必须在 task_done 之前 —— 用 rindex：哨兵分支也含 task_done
        assert seg.rindex("_finish_task_state()") < seg.rindex("_MSG_QUEUE.task_done()")

    def test_submit_msg_routes_by_busy_state(self):
        seg = _get_source("_submit_msg")
        assert "_is_busy()" in seg
        assert "_steerable_reason(text, msg_type)" in seg
        assert "_PENDING_STEER.append((text, item))" in seg

    def test_progress_hook_registered_at_module_level(self):
        assert "_set_progress_hook(_task_progress_hook)" in SOURCE

    def test_interrupt_stays_explicit_only(self):
        """C 档已落地（docs/design/message-reliability.md §十二）：interrupt 只由显式意图触发 ——

        「默认打断」不存在：登记请求只有一处（`_submit_msg` 的显式闸门内），
        普通文本仍走 steer（判定与边界断言见 tests/test_run_feishu_interrupt.py）。
        """
        assert "_interrupt_reason(text)" in SOURCE
        assert _get_source("_submit_msg").count("_request_interrupt(") == 1
