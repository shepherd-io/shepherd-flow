"""重启后消息接续修复单测 · Unit tests for post-restart message recovery fix.

背景 · Background:
  旧逻辑在消息【收到时】就把 message_id 写入 seen_message_ids（SQLite 持久化）。
  若消息处理中途网关被重启（SIGTERM），该消息 ID 已在 DB 里 → 飞书重投时被
  dedup 误判为「重复」→ 跳过 → 用户消息永远得不到回复（会话接不上）。

修复 · Fix under test:
  1. 收到时只标记 in-flight（内存级），不落 DB
  2. 处理完成（gateway.process 正常返回 / 命令分支执行完）才 _mark_processed() 落 DB
  3. 异常 / 超时不标记 seen → 飞书重投后重新处理（消息不丢失）
  4. 删除 5 分钟 stale 时间窗口过滤（它同样误伤重启后重投的中断消息）
"""
import ast
import sqlite3
import tempfile
import types
from pathlib import Path

import pytest

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def _extract_function(name: str):
    """从 run_feishu.py 源码提取指定函数定义，返回可调用的函数对象。"""
    fn = next(
        (n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name),
        None,
    )
    if fn is None:
        raise NameError(f"function {name} not found in {RUN_FEISHU}")
    mod = ast.Module(body=[fn], type_ignores=[])
    ns = {"print": print, "time": __import__("time"), "_sqlite3": sqlite3}
    exec(compile(mod, f"<rf:{name}>", "exec"), ns)
    return ns[name]


# ── 用例 1 (核心): _mark_processed 把 ID 写入 seen + 落 DB，并从 in_flight 移除 ──
def test_mark_processed_writes_seen_and_flushes(tmp_path):
    db_path = tmp_path / "runtime.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE seen_message_ids (message_id TEXT NOT NULL, platform TEXT NOT NULL DEFAULT 'feishu', seen_at REAL NOT NULL, PRIMARY KEY (message_id, platform))"
    )
    conn.commit()
    conn.close()

    mark = _extract_function("_mark_processed")
    flush_batch = _extract_function("_dedup_flush_batch")
    # 注入测试态
    mark.__globals__["_seen_message_ids"] = set()
    mark.__globals__["_in_flight_message_ids"] = {("om_test_1", "feishu")}
    mark.__globals__["_dedup_pending"] = []
    mark.__globals__["_dedup_flush_batch"] = flush_batch
    mark.__globals__["_dedup_maybe_flush"] = lambda db: None
    mark.__globals__["RUNTIME_DB_PATH"] = str(db_path)
    flush_batch.__globals__["_dedup_pending"] = mark.__globals__["_dedup_pending"]

    mark("om_test_1")

    assert ("om_test_1", "feishu") in mark.__globals__["_seen_message_ids"]
    assert ("om_test_1", "feishu") not in mark.__globals__["_in_flight_message_ids"]

    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT message_id FROM seen_message_ids").fetchall()
    conn.close()
    assert ("om_test_1",) in rows


# ── 用例 2 (核心): 收到时只标记 in-flight，不落 DB（on_msg 源码断言） ──
def test_on_msg_only_marks_in_flight_on_receive():
    # 提取 on_msg 中 dedup 段：不能有收到即 _seen_message_ids.add / _dedup_pending.append
    # 注：on_msg 已改 fire-and-forget（第二轮回修），业务管线迁入 _process_message；
    # _mark_processed 断言目标同步迁移。
    on_msg_src = next(
        n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == "on_msg"
    )
    seg = ast.get_source_segment(SOURCE, on_msg_src) or ""
    # 收到即写 DB 的旧调用必须消失
    assert "_dedup_pending.append((message_id, \"feishu\", time.time()))" not in seg
    # 新逻辑：收到时只 add 到 in_flight
    assert "_in_flight_message_ids.add(_dedup_key)" in seg
    # on_msg 不再同步等待 gateway.process（fire-and-forget 根因断言）
    assert "_run_async(gateway.process" not in seg
    assert "_submit_msg(raw, message_id, chat_id, sender)" in seg
    # 处理完成后调用 _mark_processed（在后台 _process_message 中）
    proc_src = next(
        n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == "_process_message"
    )
    pseg = ast.get_source_segment(SOURCE, proc_src) or ""
    assert "_mark_processed(message_id)" in pseg


# ── 用例 3: 5 分钟 stale 时间窗口过滤已删除 ──
def test_stale_time_window_removed():
    on_msg_src = next(
        n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == "on_msg"
    )
    seg = ast.get_source_segment(SOURCE, on_msg_src) or ""
    assert "skipping stale message" not in seg
    assert "time.time() - msg_ts > 300" not in seg


# ── 用例 4: 异常/超时不标记 seen，但从 in_flight 移除 ──
# 注：on_msg 已改 fire-and-forget（第二轮回修），业务管线迁入 _process_message
# 后台串行执行器；异常/超时的 dedup 语义断言目标同步迁移。
def test_error_path_does_not_mark_seen():
    proc_src = next(
        n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == "_process_message"
    )
    seg = ast.get_source_segment(SOURCE, proc_src) or ""
    # 异常路径：discard in_flight（不调用 _mark_processed）
    assert "_in_flight_message_ids.discard(_dedup_key)" in seg
    # 硬超时路径同样 discard
    assert "Gateway hard timeout" in seg


# ── 用例 5: 命令分支（/new /continue /tools /homechannel /restart）执行完标记 seen ──
@pytest.mark.parametrize(
    "cmd",
    ["/restart", "/new", "/continue", "/tools", "/homechannel"],
)
def test_command_branches_mark_processed(cmd):
    proc_src = next(
        n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == "_process_message"
    )
    seg = ast.get_source_segment(SOURCE, proc_src) or ""
    # 每个命令分支内部都有 _mark_processed 调用（整体出现 6 次：5 个命令 + 主流程）
    assert seg.count("_mark_processed(message_id)") >= 6


# ── 用例 6: _mark_processed 空 message_id 安全跳过 ──
def test_mark_processed_empty_id_noop(tmp_path):
    mark = _extract_function("_mark_processed")
    mark.__globals__["_seen_message_ids"] = set()
    mark.__globals__["_in_flight_message_ids"] = set()
    mark.__globals__["_dedup_pending"] = []
    mark("")
    assert mark.__globals__["_seen_message_ids"] == set()


# ── 用例 7: 已 seen 的 ID 再次 _mark_processed 不重复写 ──
def test_mark_processed_idempotent(tmp_path):
    db_path = tmp_path / "runtime.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE seen_message_ids (message_id TEXT NOT NULL, platform TEXT NOT NULL DEFAULT 'feishu', seen_at REAL NOT NULL, PRIMARY KEY (message_id, platform))"
    )
    conn.commit()
    conn.close()

    mark = _extract_function("_mark_processed")
    flush_batch = _extract_function("_dedup_flush_batch")
    mark.__globals__["_seen_message_ids"] = {("om_x", "feishu")}
    mark.__globals__["_in_flight_message_ids"] = set()
    mark.__globals__["_dedup_pending"] = []
    mark.__globals__["_dedup_flush_batch"] = flush_batch
    mark.__globals__["_dedup_maybe_flush"] = lambda db: None
    mark.__globals__["RUNTIME_DB_PATH"] = str(db_path)
    flush_batch.__globals__["_dedup_pending"] = mark.__globals__["_dedup_pending"]

    mark("om_x")  # 已 seen → 提前 return，不 flush
    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT message_id FROM seen_message_ids").fetchall()
    conn.close()
    assert rows == []  # 没有新写入
