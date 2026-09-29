"""后台进程与监督 · ``terminal(background=True)`` + ``process`` 工具（设计 §5.2）。

用户诉求的两面：长任务必须**不占前台预算**、**有可引用的句柄**、**完成 / 失败看得见**；
边界（并发数 / 输出上限 / 句柄 TTL / wait 上限）必须**模型可见、环境可配、一处登记**。

实测动因：近 400 次 ``terminal`` 调用里 **24 次**用 ``sleep`` 撑时间（声明合计
≈22 分钟），其中 9 次 ``sleep >= 60s`` 且绝大多数「等满了」—— 不是在等条件，
是在赌时间；``pgrep`` 探活被当成完成判据；``tail`` 丢掉头部（错误恰好在头部）。

判据（与下面各节一一对应，逐条覆盖验收标准）：
  1. 5s 任务 ⇒ 前台 < 1s 返回句柄；下一轮句柄仍可用
  2. 3s 完成 ⇒ ``wait`` ≈3s 返回（**不是**等满 timeout）；未完成 ⇒「仍在跑 + 尾部」
  3. ``kill`` 后**孙进程**也不存在（pidfile 判据 + ``os.kill(pid, 0)`` 实测）
  4. ``log`` 的 ``limit`` 生效（超长输出不炸上下文）；单行超长 ⇒ 截断**保尾**
  5. 进程异常退出 ⇒ 退出码 + 尾部（**不许静默**）
  6. 句柄**不跨进程重启**：新化身读旧句柄 ⇒ 明确报错，不许「看起来还在跑」
  7. 进程提前消失必须**留痕**（禁止静默）
  8. 边界一处登记 + env 可配 + 非法值退默认；输出落盘走 ``paths.py``（不依赖 ``~``）
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import signal
import subprocess
import time
from types import SimpleNamespace

import pytest

from shepherd.tools import proc_notify
from shepherd.tools import proc_registry
from shepherd.tools import tool_limits

# 🔴 必须走 importlib：`from shepherd.tools import process` 拿到的是**工具项**（dict），
#    不是模块 —— `tools/__init__.py` 把同名工具绑到了包属性上（与 terminal 同一坑）。
terminal = importlib.import_module("shepherd.tools.terminal")
process_tool = importlib.import_module("shepherd.tools.process_tool")

_HANDLE_RE = re.compile(r"proc_[0-9a-f]{8}")


# ── 隔离装置 · Test rig ─────────────────────────────────────────────────────


@pytest.fixture()
def rig(tmp_path, monkeypatch):
    """句柄目录 / 工作区 / 审计库全部指向 tmp —— **绝不碰生产库**。

    审计隔离不是洁癖：``project_context`` 在目标落在相对路径锚点之外时会往
    ``audit.db`` 插一行；不隔离开发测试就会污染运行中的审计库。
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(ws))
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit.db"))
    registry = proc_registry.ProcRegistry(proc_dir=tmp_path / "proc")
    proc_registry.set_registry(registry)
    try:
        yield SimpleNamespace(ws=ws, registry=registry, tmp=tmp_path)
    finally:
        for record in registry.list_records():
            try:
                registry.kill(record.proc_id)
            except proc_registry.ProcHandleError:
                pass
        proc_registry.reset_registry()


def _bg(rig, command: str) -> str:
    """起后台任务，返回工具输出（含句柄）· Start a background task."""
    return asyncio.run(terminal._handler(command, workdir=str(rig.ws), background=True))


def _handle(text: str) -> str:
    match = _HANDLE_RE.search(text)
    assert match, f"输出里没有句柄：{text[:300]}"
    return match.group(0)


def _proc(action: str, **kwargs) -> str:
    return asyncio.run(process_tool._handler(action, **kwargs))


def _wait_gone(pid: int, seconds: float = 4.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def _wait_file(path, seconds: float = 4.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and not path.exists():
        time.sleep(0.05)
    assert path.exists(), f"{path} 没有在 {seconds}s 内出现"


# ── 1. 前台秒回句柄，句柄可持续用 ───────────────────────────────────────────


def test_background_task_returns_handle_immediately(rig):
    """5s 任务 ⇒ **前台 < 1s** 返回句柄（不占前台时间预算）。"""
    started = time.monotonic()
    out = _bg(rig, "echo up; sleep 5; echo down")
    elapsed = time.monotonic() - started

    assert elapsed < 1.0, f"起后台任务花了 {elapsed:.2f}s —— 前台预算被占了"
    handle = _handle(out)
    assert "句柄" in out and "不占前台时间预算" in out
    assert f"process(action=\"poll\", proc_id=\"{handle}\")" in out, "输出必须给出下一步用法"

    # 下一轮句柄仍可用
    polled = _proc("poll", proc_id=handle)
    assert handle in polled
    assert "running" in polled
    assert "up" in polled, "尾部输出应当已经能看到启动那行"


def test_list_shows_session_processes(rig):
    handle = _handle(_bg(rig, "sleep 5"))
    listed = _proc("list")
    assert "background processes" in listed
    assert handle in listed
    assert "running" in listed


# ── 2. wait 真等（≈3s 返回），未完成如实说 ──────────────────────────────────


def test_wait_returns_as_soon_as_the_task_ends(rig):
    """3s 的任务 + ``timeout=60`` ⇒ **≈3s** 返回（而不是等满 60s）。"""

    async def scenario():
        out = await terminal._handler(
            "echo start; sleep 3; echo done", workdir=str(rig.ws), background=True
        )
        handle = _handle(out)
        began = time.monotonic()
        result = await process_tool._handler("wait", proc_id=handle, timeout=60)
        return time.monotonic() - began, result

    elapsed, result = asyncio.run(scenario())
    assert 2.0 <= elapsed < 10.0, f"wait 用了 {elapsed:.1f}s —— 不是等结束，是等满 timeout"
    assert "exited（已结束）" in result and "rc=0" in result
    assert "done" in result, "结论必须在尾部里（这就是不用 `tail` 也能看到结果的原因）"


def test_wait_reports_still_running_with_tail(rig):
    """未完成时如实返回「仍在跑 + 尾部」，而不是空答复。"""
    handle = _handle(_bg(rig, "echo working; sleep 30"))
    began = time.monotonic()
    result = _proc("wait", proc_id=handle, timeout=1)
    elapsed = time.monotonic() - began

    assert elapsed < 10.0
    assert "仍在跑" in result
    assert "working" in result
    assert "rc=" not in result, "没结束就不该报退出码"


# ── 3. kill 杀进程组（孙进程也不存在）───────────────────────────────────────


def test_kill_takes_down_the_whole_process_group(rig):
    pidfile = rig.tmp / "child.pid"
    handle = _handle(_bg(rig, f"sleep 30 & echo $! > {pidfile}; sleep 30"))
    _wait_file(pidfile)
    child = int(pidfile.read_text().strip())
    record = rig.registry.get(handle)

    result = _proc("kill", proc_id=handle)
    assert "终止结果" in result
    assert _wait_gone(child), f"孙进程 {child} 仍然活着 —— 进程组没被杀干净"
    assert _wait_gone(record.pid), f"组长 {record.pid} 仍然活着"

    after = _proc("poll", proc_id=handle)
    assert "exited" in after, "kill 之后句柄必须显示已结束（不许仍报 running）"


# ── 4. log 有界读取 ────────────────────────────────────────────────────────


def test_log_limit_is_effective(rig):
    handle = _handle(_bg(rig, "for i in $(seq 1 500); do echo line-$i; done"))
    _proc("wait", proc_id=handle, timeout=30)

    page = _proc("log", proc_id=handle, offset=0, limit=10)
    assert "line-1" in page and "line-10" in page
    assert "line-11" not in page, "limit 没生效 ⇒ 长日志会炸上下文"
    assert "共 500 行" in page
    assert "还有 490 行" in page and 'offset=10' in page, "必须告诉调用方怎么翻下一页"

    second = _proc("log", proc_id=handle, offset=10, limit=10)
    assert "line-11" in second and "line-20" in second


def test_single_huge_line_is_truncated_keeping_the_tail(rig, monkeypatch):
    """行数有界还不够：**单行超长**照样能炸上下文 ⇒ 按字节截断**保尾**。"""
    monkeypatch.setenv("SHEPHERD_PROC_OUTPUT_LIMIT", "200")
    handle = _handle(_bg(rig, "printf 'HEAD'; head -c 4000 /dev/zero | tr '\\0' 'y'; printf 'TAIL\\n'"))
    _proc("wait", proc_id=handle, timeout=30)

    slice_ = rig.registry.read_log(handle, 0, 10)
    assert slice_.dropped_bytes > 0
    assert len(slice_.body.encode("utf-8")) <= 200
    assert slice_.body.endswith("TAIL"), "截断必须保尾 —— 尾巴才是结论"
    assert "HEAD" not in slice_.body


# ── 5. 异常退出：退出码 + 尾部，不许静默 ────────────────────────────────────


def test_nonzero_exit_is_reported_with_code_and_tail(rig):
    handle = _handle(_bg(rig, "echo opening; exit 3"))
    result = _proc("wait", proc_id=handle, timeout=30)

    assert "rc=3" in result, "异常退出必须报出退出码（静默失败是最坏的一类）"
    assert "opening" in result
    assert "exited（已结束）" in result


# ── 6. 句柄不跨进程重启 ────────────────────────────────────────────────────


def test_old_handle_from_a_previous_incarnation_is_refused(rig):
    """模拟进程重启：**新化身**读旧句柄 ⇒ 明确报错，而不是「看起来还在跑」。"""
    handle = _handle(_bg(rig, "sleep 30"))
    proc_dir = rig.registry.proc_dir()

    proc_registry.set_registry(proc_registry.ProcRegistry(proc_dir=proc_dir))   # 新化身

    for action in ("poll", "log", "wait", "kill"):
        result = _proc(action, proc_id=handle)
        assert "已失效" in result, f"{action} 对旧句柄应当明确报错，实际：{result[:120]}"
        assert "不跨进程重启" in result
        assert "running" not in result, "旧句柄绝不许「看起来还在跑」"
        assert "条未执行" in result

    fresh = _proc("list")
    assert handle not in fresh, "新化身的表里不该有这个句柄"
    assert "没有后台进程" in fresh


def test_unknown_handle_is_refused_with_guidance(rig):
    result = _proc("poll", proc_id="proc_deadbeef")
    assert "未知句柄" in result
    assert "条未执行" in result
    assert "list" in result


# ── 7. 进程提前消失必须留痕 ────────────────────────────────────────────────


def test_finished_process_stays_visible_with_exit_code(rig):
    """进程自己先结束了：句柄**仍在表里**，带退出码 —— 不许悄悄消失。"""
    handle = _handle(_bg(rig, "echo gone; exit 7"))
    _proc("wait", proc_id=handle, timeout=30)

    listed = _proc("list")
    assert handle in listed, "已结束的句柄从表里消失 ⇒ 调用方永远不知道它成没成"
    assert "rc=7" in listed and "exited" in listed


def test_finished_child_is_reaped_no_zombie(rig):
    """僵尸必收：任何一次读表都会 ``poll()`` 收掉 —— 不留 ``defunct``。"""
    handle = _handle(_bg(rig, "echo z; exit 0"))
    time.sleep(0.4)
    rig.registry.list_records()               # 一次普通读表
    record = rig.registry.get(handle)

    assert record.state == proc_registry.STATE_EXITED and record.exit_code == 0
    with pytest.raises(ChildProcessError):
        # 已被本句柄回收 ⇒ 再 wait 它只能是「不是我的子进程」
        os.waitpid(record.pid, os.WNOHANG)


def test_start_failure_is_reported_not_raised(rig):
    """起进程就失败 ⇒ 报错 + **不留空日志**（无痕的失败更难查）。"""
    missing = rig.tmp / "no-such-dir"
    with pytest.raises(OSError):
        rig.registry.start("echo hi", str(missing))
    assert not list(rig.registry.proc_dir().glob("*.log")), "起不来却留了个空日志"

    out = _bg(rig, "echo hi")                 # 正常路径不受影响
    assert "proc_" in out


def test_unobservable_process_is_marked_lost_not_running(rig):
    """观测链断掉（进程对象丢失 + pid 也没了）⇒ 标 ``lost`` 并留痕，不许当在跑。"""
    handle = _handle(_bg(rig, "sleep 30"))
    record = rig.registry.get(handle)

    rig.registry._procs.pop(handle)          # 模拟「本句柄再也观测不到它了」
    os.kill(record.pid, signal.SIGKILL)
    os.waitpid(record.pid, 0)                # 收掉，模拟回收不了它

    refreshed = rig.registry.refresh(record)
    assert refreshed.state == proc_registry.STATE_LOST
    assert refreshed.note, "消失必须留痕（禁止静默）"
    assert refreshed.exit_code is None

    polled = _proc("poll", proc_id=handle)
    assert "lost" in polled and "无退出码" in polled
    assert "running" not in polled


# ── 8. 边界：一处登记 / env 可配 / 非法退默认 / 路径出口 ────────────────────


def test_boundaries_are_env_configurable(rig, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROC_MAX_CONCURRENT", "2")
    monkeypatch.setenv("SHEPHERD_PROC_OUTPUT_LIMIT", "1024")
    monkeypatch.setenv("SHEPHERD_PROC_HANDLE_TTL", "60")
    monkeypatch.setenv("SHEPHERD_PROC_WAIT_MAX", "45")
    assert tool_limits.proc_max_concurrent() == 2
    assert tool_limits.proc_output_limit() == 1024
    assert tool_limits.proc_handle_ttl() == 60
    assert tool_limits.proc_wait_max() == 45


def test_invalid_boundaries_fall_back_to_defaults(rig, monkeypatch):
    """非法 / 非正 / 空 ⇒ **退回默认值**（不抛异常，也不静默变 0）。"""
    for bad in ("abc", "0", "-5", "", "  "):
        monkeypatch.setenv("SHEPHERD_PROC_MAX_CONCURRENT", bad)
        assert tool_limits.proc_max_concurrent() == tool_limits.PROC_MAX_CONCURRENT_DEFAULT, bad
        monkeypatch.setenv("SHEPHERD_PROC_OUTPUT_LIMIT", bad)
        assert tool_limits.proc_output_limit() == tool_limits.PROC_OUTPUT_LIMIT_DEFAULT, bad
        monkeypatch.setenv("SHEPHERD_PROC_HANDLE_TTL", bad)
        assert tool_limits.proc_handle_ttl() == tool_limits.PROC_HANDLE_TTL_DEFAULT, bad
        monkeypatch.setenv("SHEPHERD_PROC_WAIT_MAX", bad)
        assert tool_limits.proc_wait_max() == tool_limits.PROC_WAIT_MAX_DEFAULT, bad


def test_output_path_comes_from_paths_not_home(monkeypatch, tmp_path):
    """输出落盘走 ``paths.py`` 的出口 —— 不得依赖 ``~``。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "shepherd-home"))
    registry = proc_registry.ProcRegistry()
    expected = tmp_path / "shepherd-home" / "data" / "proc"
    assert registry.proc_dir() == expected
    assert "~" not in str(registry.proc_dir())
    assert registry.log_path("proc_0123abcd") == expected / "proc_0123abcd.log"


def test_concurrency_cap_refuses_with_guidance(rig, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROC_MAX_CONCURRENT", "1")
    first = _bg(rig, "sleep 30")
    assert "proc_" in first

    second = _bg(rig, "sleep 30")
    assert "条未执行" in second
    assert "上限 1" in second
    assert "wait" in second and "kill" in second, "拒绝时必须指路（否则下一步还是猜）"
    assert len([r for r in rig.registry.list_records() if r.state == "running"]) == 1


def test_finished_handles_are_expired_past_ttl(rig, monkeypatch):
    """TTL 只回收**已结束**的句柄（在跑的过期会被静默丢弃 —— 那是没跑过）。"""
    monkeypatch.setenv("SHEPHERD_PROC_HANDLE_TTL", "1")
    done = _handle(_bg(rig, "echo bye"))
    _proc("wait", proc_id=done, timeout=30)
    alive = _handle(_bg(rig, "sleep 30"))

    time.sleep(1.2)
    rig.registry._expire_finished()

    keys = {r.proc_id for r in rig.registry.list_records()}
    assert done not in keys, "超过 TTL 的已结束句柄应当被回收"
    assert alive in keys, "在跑的句柄绝不能被 TTL 静默丢掉"


# ── 9. 参数与工具面 ────────────────────────────────────────────────────────


def test_process_tool_exposes_exactly_five_actions():
    """五个动作，**不加更多**：``write`` / ``submit`` / ``close`` 当前不做。"""
    schema = process_tool.process["input_schema"]
    assert schema["properties"]["action"]["enum"] == ["list", "poll", "log", "wait", "kill"]
    assert set(schema["properties"]) == {"action", "proc_id", "offset", "limit", "timeout"}
    assert schema["required"] == ["action"]
    for absent in ("write", "submit", "close"):
        assert absent not in schema["properties"]


def test_process_boundaries_are_visible_to_the_model():
    desc = process_tool.process["description"]
    for env_name in (
        "SHEPHERD_PROC_MAX_CONCURRENT",
        "SHEPHERD_PROC_OUTPUT_LIMIT",
        "SHEPHERD_PROC_HANDLE_TTL",
        "SHEPHERD_PROC_WAIT_MAX",
    ):
        assert env_name in desc, f"{env_name} 没写进工具描述 ⇒ 边界对模型不可见"
    props = process_tool.process["input_schema"]["properties"]
    assert str(tool_limits.proc_wait_max()) in props["timeout"]["description"]
    assert str(tool_limits.proc_output_limit()) in props["limit"]["description"]


def test_bad_arguments_are_refused_before_acting(rig):
    assert "条未执行" in _proc("write")                    # 不存在的动作
    assert "没有后台进程" in _proc("list")                 # list 是合法动作：空表如实说
    assert "条未执行" in _proc("poll")                     # 缺 proc_id
    assert "条未执行" in _proc("log", proc_id="proc_0123abcd", offset=-1)
    assert "条未执行" in _proc("log", proc_id="proc_0123abcd", limit=0)
    unknown = _proc("poll", proc_id="proc_0123abcd")
    assert "未知句柄" in unknown and "条未执行" in unknown


def test_wait_timeout_above_ceiling_is_refused(rig):
    handle = _handle(_bg(rig, "sleep 30"))
    result = _proc("wait", proc_id=handle, timeout=tool_limits.proc_wait_max() + 1)
    assert "条未执行" in result
    assert "单次上限" in result
    assert rig.registry.get(handle).state == proc_registry.STATE_RUNNING


def test_background_ignores_foreground_timeout_and_says_so(rig):
    """后台任务不占前台预算 ⇒ `timeout` 不适用 —— **明说**，不静默丢参数。"""
    out = asyncio.run(
        terminal._handler("sleep 5", workdir=str(rig.ws), background=True, timeout=42)
    )
    assert "不适用" in out
    assert "42" in out
    assert "条未执行" not in out, "组合非法不该整条拒掉 —— 说清楚即可"


def test_background_still_goes_through_the_self_guard(rig):
    """后台**不是**绕过审批的旁路：拦截规则对后台任务一字不改。"""
    out = _bg(rig, "systemctl --user restart shepherd-gateway")
    assert "proc_" not in out, "被拦下的命令绝不该起成后台任务"


def test_terminal_schema_exposes_background():
    props = terminal.terminal["input_schema"]["properties"]
    assert "background" in props
    assert "proc_" in props["background"]["description"]
    assert "不占前台时间预算" in terminal.terminal["description"]
    assert "sleep" in terminal.terminal["description"]


def test_process_tool_is_registered_for_the_model(rig):
    """注册进 loop 的装配表 —— 只在 ``__init__`` 导出是不够的（LLM 看不见）。"""
    from shepherd.core.loop import _build_registry

    registry = _build_registry()
    assert "process" in registry._tools
    names = {schema["name"] for schema in registry.get_schemas()}
    assert "process" in names


# ----------------------------------------------------------------------
# 10. 三道防线：既然「处理自己的进程」免人类审批，范围就必须 100% 硬
#     （设计 §5.2 定位第 4 条 · 逐条对应交付物 3 / 4）
# ----------------------------------------------------------------------


def _foreign_handle_file(rig, marker: str, pid: int = 999001):
    """造一份「**别的实例**」的句柄文件（穿越形态会落到这里）· A foreign handle file.

    位置按 ``proc_dir / "../../<名字>/data/proc/proc_deadbeef.json"`` 的真实解析结果
    摆放 —— 这样「有没有读它」是可观测的事实（里面带标记）。
    """
    other = rig.tmp.parent / "t3f74fbb8-other-instance" / "data" / "proc"
    other.mkdir(parents=True, exist_ok=True)
    path = other / "proc_deadbeef.json"
    path.write_text(
        json.dumps(
            {"proc_id": "proc_deadbeef", "pid": pid, "command": marker, "started_at": 1.0},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path, "../../t3f74fbb8-other-instance/data/proc/proc_deadbeef"


def test_traversal_shaped_handle_is_refused_without_reading_the_foreign_file(rig):
    """**句柄格式白名单**（防线 1）：穿越形态在**拼路径之前**就拒绝，且不泄露对方内容.

    实测缺口（本卡修的那一条）：``proc_id="../../<别的实例>/data/proc/proc_deadbeef"``
    时 ``proc_dir() / f"{proc_id}.json"`` 会真的读到**对方的句柄文件**（pid + 命令都
    打出来了）—— 当时只是被「不在本进程内存」挡下，那是第二层的运气。

    判据三条：①明确拒绝 ②说清期望形状 ③**不返回**对方文件内容（连 pid 都不许漏）。
    """
    path, traversal = _foreign_handle_file(rig, marker="SECRET-OTHER-INSTANCE-CMD")
    assert path.exists()

    for action in ("poll", "log", "wait", "kill"):
        out = _proc(action, proc_id=traversal)
        assert "形状不合法" in out, f"{action}: {out[:200]}"
        assert "条未执行" in out, f"{action}: {out[:200]}"
        assert "SECRET-OTHER-INSTANCE-CMD" not in out, "不许回显对方句柄文件的内容"
        assert "999001" not in out, "连对方的 pid 都不许漏"


def test_absolute_and_encoded_handles_are_refused(rig):
    """防线 1 的其余穿越形态：**绝对路径 / URL 编码 / 内嵌 ``/``** 全部当场拒绝."""
    for handle in (
        "/etc/passwd",
        "../../../etc/passwd",
        "proc_deadbeef/../../x",
        "..%2f..%2fproc_deadbeef",
        "proc_DEADBEEF",           # 大写不是 uuid4().hex 的形状（白名单之外）
        "proc_dd",                 # 太短
        "deadbeef",                # 没有前缀
    ):
        out = _proc("poll", proc_id=handle)
        assert "形状不合法" in out, f"{handle!r}: {out[:200]}"
        assert "条未执行" in out


def test_symlinked_handle_cannot_escape_proc_dir(rig, tmp_path):
    """防线 1 的第二层（白名单管不到的那一档）：**软链**指向 proc_dir 之外 ⇒ 拒绝.

    ``proc_dir/proc_abc123.json`` 形状**完全合法**（白名单放行），但它可能是个指向
    别处的链接 ⇒ 拼出路径之后必须再确认 ``resolve()`` 仍在 ``proc_dir`` 之内。
    """
    proc_dir = rig.registry.proc_dir()
    proc_dir.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside-secret.json"
    outside.write_text(json.dumps({"pid": 424242, "command": "OUTSIDE-SECRET"}), encoding="utf-8")
    (proc_dir / "proc_abc123.json").symlink_to(outside)

    out = _proc("poll", proc_id="proc_abc123")
    assert "逃出" in out, out[:200]
    assert "条未执行" in out
    assert "OUTSIDE-SECRET" not in out, "软链指向的内容绝不许被读出来"
    assert "424242" not in out


def test_kill_refuses_when_the_pid_belongs_to_another_process(rig, monkeypatch):
    """**杀前身份核对**（防线 3 · 防 PID 复用）：「pid 活着但身份不符」⇒ 拒绝 + 留痕.

    构造：登记说「这个 pid 跑的是 A、起于 1 小时前」，而该 pid 实际是**另一个**进程
    （起于刚刚）。不核对就是「拿着旧句柄杀新进程」—— 误杀不可逆。
    """
    victim = subprocess.Popen(["sleep", "30"])
    traces: list[str] = []
    monkeypatch.setattr(
        proc_notify, "note_trace",
        lambda text, proc_id="": traces.append(text),
    )
    try:
        record = proc_registry.ProcRecord(
            proc_id="proc_aaaa1111",
            pid=victim.pid,
            command="totally-different-command --not-this-process",
            started_at=time.time() - 3600,
        )
        rig.registry._records[record.proc_id] = record

        # 工具层：返回「拒绝」而不是抛异常（工具绝不抛），并带上原因
        out = _proc("kill", proc_id=record.proc_id)
        assert "不是登记的那个进程" in out
        assert "条未执行" in out
        assert "cmdline 与登记不符" in out
        assert "启动时刻与登记不符" in out

        # 硬判据：**没有发出任何信号**（拿别人的进程做靶子，这是不可逆的那种错）
        assert victim.poll() is None, "误杀！这个 pid 属于别的进程，绝不该被终止"
        assert traces and record.proc_id in traces[0], "拒绝必须留痕（禁止静默）"
    finally:
        rig.registry._records.pop("proc_aaaa1111", None)
        victim.terminate()
        victim.wait()


def test_kill_fallback_path_still_kills_when_identity_matches(rig):
    """**不误伤的正面**：走裸 pid 兜底路径（进程对象丢了、pid 还是它）⇒ 身份相符 ⇒ 照常杀掉.

    反面比正面重要：身份核对若「一律拒绝」，这条路的正当用途（收掉自己的进程）就废了。
    """
    handle = _handle(_bg(rig, "sleep 30"))
    record = rig.registry.get(handle)
    rig.registry._procs.pop(handle)              # 只丢进程对象 —— pid 仍在，且仍是它

    label = rig.registry.kill(handle)
    assert label in ("killed", "terminated", "already-gone"), label
    try:
        os.waitpid(record.pid, 0)                # 兜底路径没人 reap ⇒ 手工收尸
    except ChildProcessError:
        pass
    assert _wait_gone(record.pid), "身份相符时不该被拦住"


def test_identity_check_is_skipped_while_we_hold_a_live_process_object(rig, monkeypatch):
    """活着的进程对象 ⇒ **不查**（内核保证）：``poll() is None`` 意味着它既没退出、
    也没被别人 reap ⇒ 这个 pid 不可能被复用.

    这条不是省事，而是判据的**边界**：核对的必要条件是「我们只有裸 pid」。
    """
    called: list[str] = []
    monkeypatch.setattr(
        proc_registry.ProcRegistry, "_verify_identity",
        lambda self, record: called.append(record.proc_id),
    )
    handle = _handle(_bg(rig, "sleep 30"))
    result = _proc("kill", proc_id=handle)
    assert "终止结果" in result
    assert called == [], "持有活着的进程对象时不该再查 /proc（不必要，且会拖慢热路径）"


def test_identity_check_tolerates_shell_quoting_of_the_same_process(rig, monkeypatch):
    """**不误伤**的归一判据：登记的是 shell **源码**，``cmdline`` 可能是 shell 优化后的 argv.

    ``terminal`` 用 ``shell=True`` 起任务 ⇒ 父进程登记的是 ``echo "a b" && sleep 30``，
    而内核里的 ``cmdline`` 在某些 ``/bin/sh`` 下已经是 ``echo a b``（引号被 shell 消化）。
    **同一个进程**，逐字比对却会假报身份不符 ⇒ 把正当的 kill 拒掉（这条就是那个守卫）。

    归一 = 折叠空白 + **两侧抹引号**；反面（真 PID 复用）不会因为抹引号就变「像」。
    """
    record = proc_registry.ProcRecord(
        proc_id="proc_bbbb2222", pid=os.getpid(),
        command='echo "a b" && sleep 30', started_at=1000.0,
    )
    registry = proc_registry.ProcRegistry(proc_dir=rig.tmp / "proc2")
    monkeypatch.setattr(proc_registry, "_read_started_at", lambda pid: 1000.4)
    monkeypatch.setattr(proc_registry, "_read_cmdline", lambda pid: "echo a b")   # exec 优化后
    registry._verify_identity(record)                    # 不抛 = 通过

    # 另一条合法形状：shell 没优化 ⇒ argv 里是 `/bin/sh -c <登记命令>`
    monkeypatch.setattr(
        proc_registry, "_read_cmdline", lambda pid: '/bin/sh -c echo "a b" && sleep 30'
    )
    registry._verify_identity(record)

    # 反面（同一份源码只换 cmdline）：另一个进程 ⇒ 必须拒
    monkeypatch.setattr(proc_registry, "_read_cmdline", lambda pid: "sleep 30")
    with pytest.raises(proc_registry.IdentityMismatch):
        registry._verify_identity(record)

    # 反面（只换启动时刻）：cmdline 相符但 pid 是复用来的 ⇒ 也要拒
    monkeypatch.setattr(proc_registry, "_read_cmdline", lambda pid: record.command)
    monkeypatch.setattr(proc_registry, "_read_started_at", lambda pid: 1000.0 + 3600)
    with pytest.raises(proc_registry.IdentityMismatch):
        registry._verify_identity(record)
