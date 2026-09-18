"""on_msg fire-and-forget 修复单测 · Unit tests for on_msg fire-and-forget (round 2).

背景 · Background:
  Shepherd Gateway 卡片授权回调超时（CLOSE-WAIT）第二轮根因：
  on_msg 是同步 def，在 lark ws 事件循环线程里被同步调用，内部
  `_run_async(gateway.process, timeout=_gw_timeout)` 同步等待（最长 300s）。
  story_delete 审批等待期间整个 ws 事件循环线程被阻塞 → ping_loop 停摆 →
  飞书判定连接死 → CLOSE-WAIT + 重连失败 → 后续卡片回调超时。

修复 · Fix under test:
  1. on_msg 只做「收事件 + 入队」（_submit_msg），立即返回，事件循环永不阻塞
  2. 业务管线（命令分支 + flow enforcer + gateway.process）迁入 _process_message，
     由模块级单后台工作线程（_MSG_QUEUE + _msg_worker_loop）按到达顺序串行执行
  3. dedup 语义保持：收到标记 in-flight；处理完 _mark_processed（seen+落DB）；
     hard timeout/异常 discard in-flight（飞书重投重试）
  4. worker 幂等启动；None sentinel 优雅退出

run_feishu.py 模块级有重依赖（LLM / MemoryGate / WS Client），import 会超时，
因此沿用 AST 提取函数本体的测试模式。
"""
import ast
import queue
import threading
import time
import types
from pathlib import Path

import pytest

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def _extract_function(name: str, extra_ns: dict | None = None):
    """从 run_feishu.py 源码提取指定函数定义，返回可调用的函数对象。"""
    fn = next(
        (n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name),
        None,
    )
    if fn is None:
        raise NameError(f"function {name} not found in {RUN_FEISHU}")
    mod = ast.Module(body=[fn], type_ignores=[])
    ns = {
        "print": print,
        "time": time,
        "queue": queue,
        "threading": threading,
        "_MSG_SHUTDOWN_SENTINEL": None,
        **(extra_ns or {}),
    }
    exec(compile(mod, f"<rf:{name}>", "exec"), ns)
    return ns[name]


def _get_func_source(name: str) -> str:
    fn = next(
        (n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name),
        None,
    )
    assert fn is not None, f"function {name} not found"
    return ast.get_source_segment(SOURCE, fn) or ""


# ── 用例 1 (核心): on_msg 不再同步等待 gateway.process，改为入队 fire-and-forget ──
def test_on_msg_is_fire_and_forget():
    seg = _get_func_source("on_msg")
    # 根因断言：on_msg 内不得再出现同步等待 gateway.process
    assert "_run_async(gateway.process" not in seg
    assert "gateway.process(raw)" not in seg
    # 新行为：提交后台串行队列
    assert "_submit_msg(raw, message_id, chat_id, sender)" in seg
    # 事件循环只做收事件 + 入队（函数体应显著缩短，不含业务管线）
    assert "/restart" not in seg
    assert "flow_manifests" not in seg


# ── 用例 2 (核心): on_msg 收到时标记 in-flight（dedup 语义保持）──
def test_on_msg_marks_in_flight():
    seg = _get_func_source("on_msg")
    assert "_in_flight_message_ids.add(_dedup_key)" in seg
    # 收到即落 DB 的旧行为不存在
    assert "_dedup_pending.append((message_id, \"feishu\", time.time()))" not in seg
    # 重复 in-flight / 已 seen 跳过
    assert "duplicate in-flight message, skipping" in seg
    assert "duplicate message_id, skipping" in seg


# ── 用例 3: 业务管线迁入 _process_message，dedup 完成/失败语义保持 ──
def test_process_message_keeps_dedup_semantics():
    seg = _get_func_source("_process_message")
    # 后台执行 gateway.process（同步等待只发生在后台线程，不再阻塞 ws 事件循环）
    # ⚠️ 契约变更（steering A+B 档）：调用多带一个 steer_provider 形参 ——
    #    忙碌中到达的补充要从这条链路进 agent loop（见 tests/test_run_feishu_steering.py）
    # ⚠️ 契约变更（interrupt C 档）：再带一个 interrupt_provider ——
    #    显式 /stop 的中断请求要从同一条链路进 agent loop 的检查点
    #    （见 tests/test_run_feishu_interrupt.py）
    assert "steer_provider=_steer_provider" in seg
    assert "interrupt_provider=_interrupt_provider" in seg
    assert "timeout=_gw_timeout" in seg
    # 处理完成 → 标记 seen + 落 DB
    assert "_mark_processed(message_id)" in seg
    # 硬超时 / 异常 → 不标记 seen，discard in-flight 让飞书重投
    assert "_in_flight_message_ids.discard(_dedup_key)" in seg
    assert "Gateway hard timeout" in seg
    # /restart 的全局 _shutting_down 赋值必须生效（搬迁时保留 global）
    assert "global _last_activity, _shutting_down" in seg


def _steer_worker_globals(fn, extra: dict | None = None) -> None:
    """给提取出来的 worker 函数补齐 steering 收尾钩子（契约变更后的必需依赖）。

    steering A+B 档给 ``_msg_worker_loop`` 增加了 ``_begin_task_state`` /
    ``_finish_task_state`` 两个引用（前者让忙碌回执能看到进度，后者把没来得及
    注入的补充回队）。本文件的用例只关心「串行 / 不丢消息 / 优雅退出」，
    所以注入空实现 —— 收尾行为本身由 tests/test_run_feishu_steering.py 覆盖。
    """
    fn.__globals__.setdefault("_begin_task_state", lambda: None)
    fn.__globals__.setdefault("_finish_task_state", lambda: None)
    for key, value in (extra or {}).items():
        fn.__globals__[key] = value


# ── 用例 4: 后台串行队列按到达顺序逐条处理（单用户消息不并发、顺序不乱）──
def test_msg_worker_serial_order():
    submit = _extract_function("_submit_msg")
    worker_loop = _extract_function("_msg_worker_loop")
    start_worker = _extract_function("_start_msg_worker")

    q = queue.Queue()
    order = []
    lock = threading.Lock()
    active = {"count": 0, "max": 0}

    def fake_process(raw, message_id, chat_id, sender):
        with lock:
            active["count"] += 1
            active["max"] = max(active["max"], active["count"])
            order.append(message_id)
        # 模拟长任务（如审批等待）：让后到的消息有机会并发（若实现错误）
        time.sleep(0.05)
        with lock:
            active["count"] -= 1

    # 串接真实的 _start_msg_worker（启动真实 worker 线程）
    submit.__globals__["_start_msg_worker"] = start_worker
    start_worker.__globals__["_MSG_QUEUE"] = q
    start_worker.__globals__["_MSG_WORKER"] = None
    start_worker.__globals__["_MSG_WORKER_LOCK"] = threading.Lock()
    start_worker.__globals__["_msg_worker_loop"] = worker_loop
    submit.__globals__["_MSG_QUEUE"] = q
    submit.__globals__["_process_message"] = fake_process
    worker_loop.__globals__["_process_message"] = fake_process
    worker_loop.__globals__["_MSG_QUEUE"] = q
    # steering 契约：worker 忙碌态判定（本用例全部按「空闲」提交 → 纯入队路径）
    submit.__globals__["_is_busy"] = lambda: False
    _steer_worker_globals(worker_loop)

    submit({}, "msg-1", "c1", {})
    submit({}, "msg-2", "c1", {})
    submit({}, "msg-3", "c1", {})

    q.join()  # 等待全部处理完成
    assert order == ["msg-1", "msg-2", "msg-3"], f"order broken: {order}"
    # 串行：任意时刻最多 1 条在处理
    assert active["max"] == 1, f"not serial: max concurrent = {active['max']}"


# ── 用例 5: worker 启动幂等（多次 _submit_msg 不重复起线程）──
def test_start_msg_worker_idempotent():
    start = _extract_function("_start_msg_worker")
    q = queue.Queue()

    created = []
    real_thread_cls = threading.Thread

    class _CountingThread(real_thread_cls):
        def __init__(self, *a, **kw):
            created.append(kw.get("name"))
            super().__init__(*a, **kw)

    ns = {
        "_MSG_QUEUE": q,
        "_MSG_WORKER": None,
        "_MSG_WORKER_LOCK": threading.Lock(),
        "_MSG_SHUTDOWN_SENTINEL": None,
        # fake worker 需长时间存活：is_alive() 为 True 才能验证幂等
        "_msg_worker_loop": lambda: time.sleep(30),
        "time": time,
        "threading": types.SimpleNamespace(
            Thread=_CountingThread,
            Lock=threading.Lock,
        ),
    }
    # 用完整命名空间重建（含 _msg_worker_loop 引用）
    fn = next(n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == "_start_msg_worker")
    mod = ast.Module(body=[fn], type_ignores=[])
    exec(compile(mod, f"<rf:_start_msg_worker>", "exec"), ns)
    start2 = ns["_start_msg_worker"]

    start2()
    start2()
    start2()
    assert len(created) == 1, f"worker started {len(created)} times, expected 1"
    assert created[0] == "msg-worker"
    # 清理：停止真实 worker（若已启动）
    q.put(None)


# ── 用例 6: None sentinel 优雅退出 worker ──
def test_msg_worker_sentinel_graceful_exit():
    worker_loop = _extract_function("_msg_worker_loop")
    q = queue.Queue()
    processed = []

    def fake_process(raw, message_id, chat_id, sender):
        processed.append(message_id)

    worker_loop.__globals__["_MSG_QUEUE"] = q
    worker_loop.__globals__["_process_message"] = fake_process
    _steer_worker_globals(worker_loop)

    t = threading.Thread(target=worker_loop, daemon=True)
    t.start()
    q.put(({}, "m1", "c", {}))
    q.put(None)  # sentinel
    t.join(timeout=2.0)
    assert not t.is_alive(), "worker did not exit on sentinel"
    assert processed == ["m1"]


# ── 用例 7: 单条消息异常不杀死 worker（继续处理下一条）──
def test_msg_worker_survives_message_error():
    worker_loop = _extract_function("_msg_worker_loop")
    q = queue.Queue()
    processed = []

    def fake_process(raw, message_id, chat_id, sender):
        if message_id == "boom":
            raise RuntimeError("simulated failure")
        processed.append(message_id)

    worker_loop.__globals__["_MSG_QUEUE"] = q
    worker_loop.__globals__["_process_message"] = fake_process
    _steer_worker_globals(worker_loop)

    t = threading.Thread(target=worker_loop, daemon=True)
    t.start()
    q.put(({}, "boom", "c", {}))
    q.put(({}, "after", "c", {}))
    q.put(None)
    t.join(timeout=2.0)
    assert not t.is_alive()
    assert processed == ["after"], f"worker died on error: {processed}"


# ── 用例 8: shutdown handler 优雅停止 worker ──
def test_shutdown_handler_stops_worker():
    seg = _get_func_source("_shutdown_handler")
    assert "_stop_msg_worker()" in seg
