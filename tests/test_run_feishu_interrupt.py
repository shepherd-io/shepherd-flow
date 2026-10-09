"""网关侧显式中断（interrupt C 档）· gateway-side explicit interrupt.

设计文档：docs/design/message-reliability.md §十二（中断：显式触发）
docs/design/message-reliability.md §十二（C 档）

覆盖验收标准：
- **仅显式触发**：``/stop`` ``/cancel`` /「停…」开头 → 中断；**普通文本绝不触发**
  （断言写死：「别动骨架」「停机维护窗口在哪？」等一律走 steer）
- **指令被消费**：不入队（不重放）、立即回执（带当前任务状态）
- **freshness 窗口**：过期请求不生效、被清除并落审计（防重启后误唤醒旧任务）
- **作用域 = 当前 run**：请求不跨任务遗留（``_begin_task_state`` / ``_finish_task_state``）
- **结局可观测**：honored / pending / 无请求 三种结局，且都落 audit
- **队列不卡死**：中断之后队列继续正常消费

run_feishu.py 模块级有重依赖（LLM / WS Client），import 会卡，沿用
`tests/test_run_feishu_steering.py` 的 AST 提取函数本体模式：所有被测函数
exec 进**同一个**命名空间 dict（等价模块全局，`global` 语句才生效）。
模块级常量也从 AST 里取（不手抄，避免与源码漂移）。
"""
from __future__ import annotations

import ast
import concurrent.futures
import json
import queue
import threading
import time
import types
from pathlib import Path

import pytest

from shepherd.core.loop import INTERRUPT_FRESHNESS_SECONDS as LOOP_FRESHNESS
from shepherd.gateway.feishu_adapter import (
    _build_mentions_map,
    _extract_text_from_content,
)
from shepherd.locales import LocaleManager

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

LOOP_SRC = Path(__file__).resolve().parents[1] / "src/shepherd/core/loop.py"
LOOP_SOURCE = LOOP_SRC.read_text(encoding="utf-8")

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
    "_interrupt_reason",
    "_interrupt_audit",
    "_request_interrupt",
    "_interrupt_provider",
    "_interrupt_outcome",
]

_ACK_FUNC = "_send_busy_ack"

_CONSTS = (
    "_INTERRUPT_COMMANDS",
    "_INTERRUPT_PREFIXES",
    "_INTERRUPT_BARE_STOP_MAX_CHARS",
)


def _get_source(name: str) -> str:
    fn = next(
        (n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name), None
    )
    assert fn is not None, f"function {name} not found in {RUN_FEISHU}"
    return ast.get_source_segment(SOURCE, fn) or ""


def _const(name: str):
    """从 AST 取模块级字面量常量（不手抄 —— 源码改了测试跟着走）。"""
    for node in TREE.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"module-level constant {name} not found in {RUN_FEISHU}")


class _AckSink:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def __call__(self, chat_id: str, text: str) -> None:
        self.sent.append((chat_id, text))

    @property
    def texts(self) -> list[str]:
        return [t for _, t in self.sent]


class _AuditSink:
    """替身审计落点：记录每条决策（真实现写 ~/.shepherd/data/audit.db）。"""

    def __init__(self):
        self.decisions: list[dict] = []

    def log_decision(self, **kwargs):
        self.decisions.append(kwargs)

    @property
    def types(self) -> list[str]:
        return [d.get("decision_type", "") for d in self.decisions]


def _build_ns(*, ack=None, start_worker=None, audit=None) -> dict:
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
        "_MSG_QUEUE": queue.Queue(),
        "_MSG_SHUTDOWN_SENTINEL": None,
        # 中断状态（模块级；真源码里由模块加载时初始化）
        "_INTERRUPT_REQUEST": None,
        "_INTERRUPT_HITS": 0,
        "_INTERRUPT_FRESHNESS_SECONDS": LOOP_FRESHNESS,
        "_INTERRUPT_AUDIT": audit if audit is not None else _AuditSink(),
        "_feishu_build_mentions_map": _build_mentions_map,
        "_feishu_extract_text": _extract_text_from_content,
        "_mark_processed": lambda mid: ns["_marked"].append(mid),
        "reporter": types.SimpleNamespace(locales=LocaleManager("zh")),
        "_process_message": lambda *a, **kw: None,
        "_marked": [],
    }
    for name in _CONSTS:
        ns[name] = _const(name)
    ns["_start_msg_worker"] = start_worker if start_worker is not None else (lambda: None)
    for name in _FUNCS:
        fn = next(n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name)
        mod = ast.Module(body=[fn], type_ignores=[])
        exec(compile(mod, f"<rf:{name}>", "exec"), ns)
    _ack_fn = next(n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == _ACK_FUNC)
    _ack_mod = ast.Module(body=[_ack_fn], type_ignores=[])
    exec(compile(_ack_mod, f"<rf:{_ACK_FUNC}>", "exec"), ns)
    ns["_real_send_busy_ack"] = ns[_ACK_FUNC]
    ns[_ACK_FUNC] = ack if ack is not None else _AckSink()
    return ns


def _text_msg(text: str) -> dict:
    return {"event": {"message": {"content": json.dumps({"text": text}),
                                  "message_type": "text"}}}


def _image_msg() -> dict:
    return {"event": {"message": {"content": "{}", "message_type": "image"}}}


def _busy_ns(**kw) -> dict:
    ns = _build_ns(**kw)
    ns["_WORKER_BUSY"] = True
    ns["_TASK_STATE"] = {
        "started_at": time.time() - 120,
        "iteration": 3,
        "max_turns": 10,
        "tool": "read_file",
    }
    return ns


def _stale_request(**over) -> dict:
    req = {
        "reason": "stop_command",
        "ts": time.time() - (LOOP_FRESHNESS + 1),
        "message_id": "old-msg",
        "chat_id": "chat",
    }
    req.update(over)
    return req


# ── 1. 触发判定：只有显式意图 ──────────────────────────────────────────

class TestExplicitIntentOnly:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("/stop", "stop_command"),
            ("/stop now", "stop_command"),
            ("/stop@mybot", "stop_command"),
            ("  /STOP  ", "stop_command"),
            ("/cancel", "cancel_command"),
            ("/cancel 这个任务", "cancel_command"),
        ],
    )
    def test_stop_commands_trigger(self, text, expected):
        ns = _build_ns()
        assert ns["_interrupt_reason"](text) == expected

    @pytest.mark.parametrize(
        "text",
        ["停下", "停一下", "停止", "先停", "别做了", "先别做", "别继续了", "不用做了", "停！"],
    )
    def test_stop_prefixes_trigger(self, text):
        ns = _build_ns()
        reason = ns["_interrupt_reason"](text)
        assert reason and reason.startswith("text_prefix:")

    @pytest.mark.parametrize(
        "text",
        [
            "帮我把描述改一下",              # 普通消息
            "别动骨架，只改描述",            # 补充（含「别」但不是停止意图）→ steer
            "停机维护窗口在哪？",            # 普通问句（「停」开头但较长）→ steer
            "现在几点",
            "继续",
            "取消这个任务",                  # 不在写死清单里（命令入口是 /cancel）
            "我停不下来",                    # 「停」不在开头
            "/new",
            "/tools off",
            "",
            "   \n ",
        ],
    )
    def test_plain_text_never_triggers(self, text):
        """🔴 写死的边界：普通文本绝不触发 interrupt（误杀长任务代价最高）。"""
        ns = _build_ns()
        assert ns["_interrupt_reason"](text) is None

    def test_bare_stop_gate_is_length_bounded(self):
        ns = _build_ns()
        assert ns["_interrupt_reason"]("停") is not None
        assert ns["_interrupt_reason"]("停！") is not None
        assert ns["_interrupt_reason"]("停机维护窗口在哪？") is None


# ── 2. 忙碌路径：指令被消费 + 回执 ─────────────────────────────────────

class TestInterruptRouting:
    def test_busy_stop_registers_request_and_consumes_command(self):
        ns = _busy_ns()
        ns["_submit_msg"](_text_msg("/stop"), "m-stop", "chat", {})

        req = ns["_INTERRUPT_REQUEST"]
        assert req and req["reason"] == "stop_command"
        assert req["message_id"] == "m-stop"
        assert ns["_MSG_QUEUE"].qsize() == 0, "中断指令不入队（不重放）"
        assert ns["_PENDING_STEER"] == [], "中断指令绝不注入模型"
        assert ns["_marked"] == ["m-stop"], "控制指令消费即打 seen（只认一次）"
        assert len(ns["_send_busy_ack"].sent) == 1
        ack = ns["_send_busy_ack"].sent[0][1]
        assert "正在中断当前任务" in ack
        assert "第 3/10 轮" in ack and "read_file" in ack, "回执必须带当前任务状态"

    def test_busy_stop_records_audit_request(self):
        audit = _AuditSink()
        ns = _busy_ns(audit=audit)
        ns["_submit_msg"](_text_msg("/stop"), "m-stop", "chat7", {})

        assert audit.types == ["interrupt_request"]
        assert audit.decisions[0]["session_id"] == "chat7"

    @pytest.mark.parametrize("text", ["停下", "先别做这个"])
    def test_busy_text_prefix_registers_request(self, text):
        ns = _busy_ns()
        ns["_submit_msg"](_text_msg(text), "m-prefix", "chat", {})
        assert ns["_INTERRUPT_REQUEST"]["reason"].startswith("text_prefix:")
        assert ns["_MSG_QUEUE"].qsize() == 0

    def test_busy_plain_text_still_steers(self):
        """不回归：忙碌 + 普通文本 → 照旧进 steer 槽（无中断请求、无中断回执）。"""
        ns = _busy_ns()
        ns["_submit_msg"](_text_msg("补充：别动骨架，只改描述"), "m-plain", "chat", {})

        assert ns["_INTERRUPT_REQUEST"] is None
        assert len(ns["_PENDING_STEER"]) == 1
        assert ns["_MSG_QUEUE"].qsize() == 0
        assert "已收到补充" in ns["_send_busy_ack"].sent[0][1]

    def test_busy_image_is_queued_not_interrupt(self):
        ns = _busy_ns()
        ns["_submit_msg"](_image_msg(), "m-img", "chat", {})
        assert ns["_INTERRUPT_REQUEST"] is None
        assert ns["_MSG_QUEUE"].qsize() == 1

    def test_idle_stop_is_queued_unchanged(self):
        """空闲路径逐字一致：不入中断、不回执，照旧入队（v1 不做空闲命令分支）。"""
        ns = _build_ns()
        ns["_submit_msg"](_text_msg("/stop"), "m-idle", "chat", {})
        assert ns["_INTERRUPT_REQUEST"] is None
        assert ns["_MSG_QUEUE"].qsize() == 1
        assert ns["_send_busy_ack"].sent == []

    def test_interrupt_only_reachable_through_the_explicit_gate(self):
        """🔴 不存在「默认中断」：`_submit_msg` 里只有一处登记请求（显式闸门内）。"""
        seg = _get_source("_submit_msg")
        assert seg.count("_request_interrupt(") == 1
        assert seg.index("_interrupt_reason(text)") < seg.index("_steerable_reason(text, msg_type)")


# ── 3. freshness 窗口 ─────────────────────────────────────────────────

class TestFreshnessWindow:
    def test_fresh_request_is_returned_and_counted(self):
        ns = _build_ns()
        ns["_request_interrupt"]("stop_command", "m1", "chat")

        assert ns["_interrupt_provider"]() == "stop_command"
        assert ns["_interrupt_provider"]() == "stop_command", "请求粘住（检查点可反复读）"
        assert ns["_INTERRUPT_HITS"] == 2
        assert ns["_INTERRUPT_REQUEST"] is not None

    def test_no_request_returns_none(self):
        ns = _build_ns()
        assert ns["_interrupt_provider"]() is None
        assert ns["_INTERRUPT_HITS"] == 0

    def test_stale_request_is_dropped_and_audited(self):
        """过期请求不生效：任务照常跑完（不会被重启后误唤醒的旧指令杀掉）。"""
        audit = _AuditSink()
        ns = _build_ns(audit=audit)
        ns["_INTERRUPT_REQUEST"] = _stale_request()

        assert ns["_interrupt_provider"]() is None
        assert ns["_INTERRUPT_REQUEST"] is None, "过期请求必须清除"
        assert ns["_INTERRUPT_HITS"] == 0, "过期请求不算生效"
        assert audit.types == ["interrupt_stale"]

    def test_freshness_window_matches_hermes(self):
        assert LOOP_FRESHNESS == 3600
        assert (
            "from shepherd.core.loop import INTERRUPT_FRESHNESS_SECONDS "
            "as _INTERRUPT_FRESHNESS_SECONDS" in SOURCE
        ), "freshness 窗口必须与 loop 侧同源（单一真源）"


# ── 4. 作用域：per-run（不跨任务遗留）──────────────────────────────────

class TestPerRunScope:
    def test_begin_task_state_clears_leftover_request(self):
        ns = _build_ns()
        ns["_INTERRUPT_REQUEST"] = {"reason": "stop_command", "ts": time.time()}
        ns["_INTERRUPT_HITS"] = 3

        ns["_begin_task_state"]()

        assert ns["_is_busy"]() is True
        assert ns["_INTERRUPT_REQUEST"] is None
        assert ns["_INTERRUPT_HITS"] == 0

    def test_finish_task_state_clears_request_but_still_requeues_steer(self):
        """收尾清中断槽；**不丢**语义不受影响（未注入的 steer 照旧回队）。"""
        ns = _build_ns()
        ns["_WORKER_BUSY"] = True
        ns["_INTERRUPT_REQUEST"] = {"reason": "stop_command", "ts": time.time()}
        item = (_text_msg("来不及注入"), "p1", "chat", {})
        with ns["_STEER_LOCK"]:
            ns["_PENDING_STEER"].append(("来不及注入", item))

        ns["_finish_task_state"]()

        assert ns["_INTERRUPT_REQUEST"] is None
        assert ns["_WORKER_BUSY"] is False
        assert ns["_MSG_QUEUE"].qsize() == 1, "中断不影响「不丢」保底"


# ── 5. 结局（honored / pending / 无）──────────────────────────────────

class TestOutcome:
    def test_honored(self):
        audit = _AuditSink()
        ns = _build_ns(audit=audit)
        ns["_request_interrupt"]("stop_command", "m1", "chat")
        ns["_interrupt_provider"]()          # loop 在检查点读了一次 → 生效

        assert ns["_interrupt_outcome"]() == "honored"
        assert audit.types == ["interrupt_request", "interrupt_honored"]

    def test_pending_when_never_honoured(self):
        audit = _AuditSink()
        ns = _build_ns(audit=audit)
        ns["_request_interrupt"]("stop_command", "m1", "chat")

        assert ns["_interrupt_outcome"]() == "pending"
        assert audit.types == ["interrupt_request", "interrupt_pending"]

    def test_empty_without_request(self):
        audit = _AuditSink()
        ns = _build_ns(audit=audit)
        assert ns["_interrupt_outcome"]() == ""
        assert audit.decisions == [], "没有中断就不该有审计噪声"


# ── 6. worker 集成：中断后队列继续消费（不卡死）──────────────────────

class TestWorkerLoopIntegration:
    def test_queue_keeps_consuming_after_interrupt(self):
        """中断是「少跑一个 turn」，不是「停掉 worker」：后续消息照常处理。"""
        ns = _build_ns()
        processed: list[str] = []
        observed: list[tuple] = []

        def fake_process(raw, message_id, chat_id, sender):
            processed.append(message_id)
            if message_id == "a":
                # 模拟：忙碌中用户发 /stop（真入口）→ loop 在检查点读走 → 请求生效。
                # 断言不能放线程里（worker 会吞掉异常）→ 只记录，join 后统一断言。
                ns["_submit_msg"](_text_msg("/stop"), "m-stop", "chat", {})
                observed.append((ns["_interrupt_provider"](), ns["_interrupt_outcome"]()))

        ns["_process_message"] = fake_process
        # 忙碌标记 + 队列里还有下一条（中断不追杀队列，见设计 §4.3）
        ns["_WORKER_BUSY"] = True
        ns["_MSG_QUEUE"].put((_text_msg("B"), "b", "chat", {}))
        t = threading.Thread(target=ns["_msg_worker_loop"], daemon=True)
        t.start()
        ns["_MSG_QUEUE"].put((_text_msg("A"), "a", "chat", {}))
        deadline = time.time() + 2.0
        while len(processed) < 2 and time.time() < deadline:
            time.sleep(0.01)
        ns["_MSG_QUEUE"].put(None)
        t.join(timeout=2.0)

        assert not t.is_alive()
        assert processed == ["b", "a"], "FIFO 顺序不变"
        assert observed == [("stop_command", "honored")], "中断生效且结局可观测"
        assert ns["_INTERRUPT_REQUEST"] is None, "收尾清槽：不跨任务遗留"


# ── 7. 契约：网关 → loop 的接线（源码断言，防绕通）──────────────────

class TestWiringContract:
    def test_process_message_supplies_interrupt_provider(self):
        seg = _get_source("_process_message")
        assert "interrupt_provider=_interrupt_provider" in seg
        assert "steer_provider=_steer_provider" in seg
        assert "timeout=_gw_timeout" in seg

    def test_process_message_reports_outcome_before_marking_seen(self):
        """结局回执要在**成功路径**的 `_mark_processed` 之前 —— 那时槽还没被收尾清掉。

        用 rindex：`_process_message` 的命令分支（/restart 等）各自也打 seen，
        成功路径那次标记在函数末尾。
        """
        seg = _get_source("_process_message")
        assert seg.rindex("_interrupt_outcome()") < seg.rindex("_mark_processed(message_id)")

    def test_loop_has_exactly_two_interrupt_checkpoints(self):
        """loop 侧检查点写死两个：每轮 LLM 前 + 每个工具执行前。"""
        assert LOOP_SOURCE.count("_poll_interrupt(interrupt_provider)") == 2

    def test_loop_resets_interrupt_signal_per_run(self):
        assert "_last_interrupt_reason = None" in LOOP_SOURCE
        assert "def last_interrupt_reason()" in LOOP_SOURCE
