"""牧笛（Flute）状态报告器 —— 工具行上报到**牧笛事件账本**，不上飞书。

设计真源：任务卡「牧羊人缺一路报告器」＋ `Obsidian/🎨 设计部/笛对齐飞书-换行与工具过程可见-设计方案.md`
§3.2/§3.3（过程面走事件账本，不占消息面）。

本文件钉六件事（逐条对应卡片验收）：

  ① **一行一事件** —— `tool_called` ⇒ 上报一行成品行（`💻 终端: ls -la`），带**工具真名**
     与**统一会话号**（`cv_…`），`state="running"`
  ② **同一次调用恒一行** —— `tool_done` 非 `force` ⇒ **零上报**；`force=True`（审批类）⇒ 上报
  ③ **不猜会话** —— 回合上下文为空 ⇒ 零上报、不抛异常
  ④ **A2A 零上报** —— 对端是另一个智能体（`origin = flute:*`）⇒ 零上报，即使会话号有值
  ⑤ **并发不串台** —— 两条会话在各自线程里交替调用 ⇒ 各报各的会话
  ⑥ **失败静默** —— 适配器抛异常 ⇒ 调用方不感知；适配器没这个过程通道 ⇒ 静默

另外守两件**回归**：
  · 飞书报告器**逐字不变**：非牧笛回合的工具行照旧走 `send_text_sync`（不受分流影响）
  · 分流可**摘除**（`route_tool_lines_to(reporter, None)`）且重复接线不叠加

出站 HTTP 全部桩掉（不碰真服务端 / 真飞书）。
"""

from __future__ import annotations

import ast
import asyncio
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

#: 网关入口源码（**只读源码**做接线守门 —— 导入它会真去连 LLM，见
#: `test_flute_reply_disposition.py` 的同一处置）。
RUN_FEISHU_SRC = (
    Path(__file__).resolve().parents[1] / "src" / "shepherd" / "gateway" / "run_feishu.py"
)

from shepherd.gateway.adapter_base import SendResult  # noqa: E402
from shepherd.gateway.status import (  # noqa: E402
    FeishuStatusReporter,
    FluteStatusReporter,
    StatusReporter,
    clear_turn_origin,
    current_turn_origin,
    note_turn_origin,
    route_tool_lines_to,
)

AGENT = "6E8JKKJNKTR8EC3N"
PEER = "K8PMERMPYZXYYW9S"
CV = "cv_01M7Y8FMDN5T07MHGBV398WCGT"


# ══════════════════════════════════════════════════════════════════════
# 替身（不碰网）
# ══════════════════════════════════════════════════════════════════════


class _FluteStub:
    """牧笛适配器替身：只记进度上报，**不声明** send_message 等其余能力。"""

    def __init__(self, *, boom: bool = False):
        self.calls: list[tuple[str, dict]] = []
        self._boom = boom

    async def report_tool_progress(self, line: str, **kwargs):  # noqa: ANN003
        if self._boom:
            raise RuntimeError("progress boom")
        self.calls.append((line, kwargs))
        return True

    @property
    def lines(self) -> list[str]:
        return [line for line, _ in self.calls]


class _NoProgressStub:
    """没声明过程通道的适配器（旧部署 / 别的平台）。"""


class _FeishuStub:
    """飞书适配器替身：只记 `send_text_sync`（逐条发路径）。"""

    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def send_text_sync(self, target: str, text: str, **kwargs):  # noqa: ANN003
        self.sent.append((target, text))
        return SendResult(success=True, message_id="m-stub")


def _source_of(name: str) -> str:
    """任意层级函数（含嵌套 / async）的源码片段 —— 「接线是否还在」的源码级守卫.

    与 ``tests/test_flute_reply_disposition.py`` 同法：网关入口模块级有重依赖
    （LLM / MemoryGate / WS Client），import 会挂 ⇒ **只取源码**，不执行网关。
    """
    source = RUN_FEISHU_SRC.read_text(encoding="utf-8")
    _defs = (ast.FunctionDef, ast.AsyncFunctionDef)
    tree = ast.parse(source)
    node = next(
        (n for n in ast.walk(tree) if isinstance(n, _defs) and n.name == name),
        None,
    )
    if node is None:
        raise NameError(f"function {name} not found in {RUN_FEISHU_SRC}")
    return ast.get_source_segment(source, node) or ""


@pytest.fixture(autouse=True)
def _clean_turn_context():
    """每个用例前后都回到「无回合归属」（用例互不污染）。"""
    token = note_turn_origin("")  # 显式置空（不是 reset —— 避免跨用例 token 串）
    yield
    clear_turn_origin(token)


def _flute_turn(*, conv: str = CV, chat_id: str = PEER, a2a: bool = False):
    return note_turn_origin(
        "flute", chat_id=chat_id, conversation_id=conv, peer_is_agent=a2a
    )


# ══════════════════════════════════════════════════════════════════════
# 工厂
# ══════════════════════════════════════════════════════════════════════


class TestFactory:

    def test_create_flute(self):
        r = StatusReporter.create(platform="flute", locale="zh", adapter=_FluteStub())
        assert isinstance(r, FluteStatusReporter)
        # 目标会话**不在工厂里定**（每回合不同）—— 归回合上下文
        assert not hasattr(r, "chat_id") or getattr(r, "chat_id", "") == ""

    def test_create_unknown_still_raises(self):
        with pytest.raises(ValueError, match="Unknown platform"):
            StatusReporter.create(platform="slack")


# ══════════════════════════════════════════════════════════════════════
# ① 一行一事件
# ══════════════════════════════════════════════════════════════════════


class TestToolCalled:

    def test_one_line_per_call(self):
        adapter = _FluteStub()
        r = FluteStatusReporter("zh", adapter=adapter)
        token = _flute_turn()
        try:
            r.tool_called("terminal", {"command": "ls -la"})
        finally:
            clear_turn_origin(token)
        assert adapter.calls == [
            (
                "💻 终端: ls -la",
                {
                    "chat_id": PEER,
                    "thread_id": CV,
                    "tool": "terminal",
                    "state": "running",
                },
            )
        ]

    def test_approval_tool_called_keeps_hourglass(self):
        adapter = _FluteStub()
        r = FluteStatusReporter("zh", adapter=adapter)
        token = _flute_turn()
        try:
            r.tool_called("story_delete", {"story_id": "st_1"}, force=True)
        finally:
            clear_turn_origin(token)
        assert len(adapter.calls) == 1
        line, kw = adapter.calls[0]
        assert line.startswith("⏳ ")
        assert "st_1" in line
        assert kw["tool"] == "story_delete"

    def test_framework_event_text_still_reported(self):
        """框架事件（`emit('tool', …)` + framework_event）⇒ 仍是一行进度（不丢）。"""
        adapter = _FluteStub()
        r = FluteStatusReporter("zh", adapter=adapter)
        token = _flute_turn()
        try:
            r.emit("tool", "📋 需求已创建: st_1", framework_event=True)
        finally:
            clear_turn_origin(token)
        assert adapter.lines == ["📋 需求已创建: st_1"]

    def test_non_tool_levels_are_silent(self):
        adapter = _FluteStub()
        r = FluteStatusReporter("zh", adapter=adapter)
        token = _flute_turn()
        try:
            r.emit("error", "boom")
            r.emit("gateway", "started")
            r.message_received("hi")
        finally:
            clear_turn_origin(token)
        assert adapter.calls == []


# ══════════════════════════════════════════════════════════════════════
# ② 同一次调用恒一行
# ══════════════════════════════════════════════════════════════════════


class TestToolDone:

    def test_done_without_force_is_silent(self):
        adapter = _FluteStub()
        r = FluteStatusReporter("zh", adapter=adapter)
        token = _flute_turn()
        try:
            r.tool_called("terminal", {"command": "ls"})
            r.tool_done("terminal", {"command": "ls"}, elapsed_ms=12, result="ok")
        finally:
            clear_turn_origin(token)
        assert len(adapter.calls) == 1  # 只有 called 那一条

    def test_done_with_force_is_reported(self):
        adapter = _FluteStub()
        r = FluteStatusReporter("zh", adapter=adapter)
        token = _flute_turn()
        try:
            r.tool_done(
                "story_delete", {"story_id": "st_1"}, elapsed_ms=12,
                result='{"success": true}', force=True,
            )
        finally:
            clear_turn_origin(token)
        assert len(adapter.calls) == 1
        line, kw = adapter.calls[0]
        assert line.startswith("✅ ")
        assert kw["state"] == "ok"


# ══════════════════════════════════════════════════════════════════════
# ③ 不猜会话
# ══════════════════════════════════════════════════════════════════════


class TestNoTurn:

    def test_no_turn_context_is_noop(self):
        adapter = _FluteStub()
        r = FluteStatusReporter("zh", adapter=adapter)
        assert current_turn_origin().has_audience() is False
        r.tool_called("terminal", {"command": "ls"})   # 不抛
        r.emit("tool", "💻 终端: ls")
        r.tool_done("terminal", {"command": "ls"}, force=True)
        assert adapter.calls == []

    def test_empty_conversation_and_chat_is_noop(self):
        adapter = _FluteStub()
        r = FluteStatusReporter("zh", adapter=adapter)
        token = note_turn_origin("flute")  # 平台对但**没有任何会话线索**
        try:
            r.tool_called("terminal", {"command": "ls"})
        finally:
            clear_turn_origin(token)
        assert adapter.calls == []


# ══════════════════════════════════════════════════════════════════════
# ④ A2A 双保险
# ══════════════════════════════════════════════════════════════════════


class TestA2A:

    def test_agent_peer_is_noop(self):
        adapter = _FluteStub()
        r = FluteStatusReporter("zh", adapter=adapter)
        token = _flute_turn(a2a=True)  # 会话号有值，但对端是智能体
        try:
            r.tool_called("terminal", {"command": "ls"})
        finally:
            clear_turn_origin(token)
        assert adapter.calls == []


# ══════════════════════════════════════════════════════════════════════
# ⑤ 并发不串台
# ══════════════════════════════════════════════════════════════════════


class TestConcurrency:

    def test_two_sessions_do_not_cross(self):
        adapter = _FluteStub()
        r = FluteStatusReporter("zh", adapter=adapter)
        start = threading.Barrier(2)

        def _worker(conv: str, tag: str) -> None:
            token = note_turn_origin(
                "flute", chat_id=f"peer-{tag}", conversation_id=conv
            )
            try:
                start.wait(timeout=5)
                for i in range(5):
                    r.tool_called("terminal", {"command": f"{tag}-{i}"})
            finally:
                clear_turn_origin(token)

        threads = [
            threading.Thread(target=_worker, args=("cv_A", "A")),
            threading.Thread(target=_worker, args=("cv_B", "B")),
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)

        assert len(adapter.calls) == 10
        for line, kw in adapter.calls:
            tag = line.rsplit(" ", 1)[-1].split("-")[0]
            expected_conv, expected_peer = (
                ("cv_A", "peer-A") if tag == "A" else ("cv_B", "peer-B")
            )
            assert kw["thread_id"] == expected_conv
            assert kw["chat_id"] == expected_peer


# ══════════════════════════════════════════════════════════════════════
# ⑥ 失败静默
# ══════════════════════════════════════════════════════════════════════


class TestSilence:

    def test_adapter_exception_silent(self):
        r = FluteStatusReporter("zh", adapter=_FluteStub(boom=True))
        token = _flute_turn()
        try:
            r.tool_called("terminal", {"command": "ls"})  # 不抛
        finally:
            clear_turn_origin(token)

    def test_adapter_without_progress_channel_silent(self):
        r = FluteStatusReporter("zh", adapter=_NoProgressStub())
        token = _flute_turn()
        try:
            r.tool_called("terminal", {"command": "ls"})  # 不抛
        finally:
            clear_turn_origin(token)

    def test_no_adapter_silent(self):
        r = FluteStatusReporter("zh", adapter=None)
        token = _flute_turn()
        try:
            r.tool_called("terminal", {"command": "ls"})  # 不抛
        finally:
            clear_turn_origin(token)

    def test_hung_adapter_is_bounded_not_unbounded(self):
        """适配器挂住 ⇒ 每行最多拖 `_FLUTE_PROGRESS_TIMEOUT` 秒（**真上限**）.

        守卫的是 ``_run_awaitable_sync`` 里的 ``shutdown(wait=False)``：若改回
        ``with ThreadPoolExecutor(...)``，超时抛出后仍会在退出处**等线程跑完**，
        这条断言就会变红（测试里挂 30s）。
        """

        class _HungStub:
            async def report_tool_progress(self, line, **kwargs):  # noqa: ANN003
                await asyncio.sleep(30)
                return True

        from shepherd.gateway.status import _FLUTE_PROGRESS_TIMEOUT

        r = FluteStatusReporter("zh", adapter=_HungStub())
        token = _flute_turn()
        started = time.monotonic()
        try:
            r.tool_called("terminal", {"command": "ls"})  # 不抛
        finally:
            clear_turn_origin(token)
        elapsed = time.monotonic() - started
        assert elapsed < _FLUTE_PROGRESS_TIMEOUT + 1.0, (
            f"上报把回合拖了 {elapsed:.1f}s（上限应 ≈{_FLUTE_PROGRESS_TIMEOUT}s）"
        )


# ══════════════════════════════════════════════════════════════════════
# 分流层（飞书回归 ＋ 摘除）
# ══════════════════════════════════════════════════════════════════════


class TestRoute:

    @pytest.fixture
    def wired(self):
        feishu_adapter, flute_adapter = _FeishuStub(), _FluteStub()
        reporter = FeishuStatusReporter(
            "zh", adapter=feishu_adapter, chat_id="oc_human", throttle_sec=0
        )
        side = FluteStatusReporter("zh", adapter=flute_adapter)
        route_tool_lines_to(reporter, side)
        assert route_tool_lines_to(reporter, side) is None  # 重复接线不叠加
        return reporter, feishu_adapter, flute_adapter

    def test_human_turn_goes_to_feishu(self, wired):
        reporter, feishu_adapter, flute_adapter = wired
        reporter.tool_called("terminal", {"command": "ls"})
        assert feishu_adapter.sent == [("oc_human", "💻 终端: ls")]
        assert flute_adapter.calls == []

    def test_flute_turn_goes_to_flute_only(self, wired):
        reporter, feishu_adapter, flute_adapter = wired
        token = _flute_turn()
        try:
            reporter.tool_called("terminal", {"command": "pwd"})
        finally:
            clear_turn_origin(token)
        assert feishu_adapter.sent == []            # 飞书一条都不发（本次要修的漏点）
        assert flute_adapter.lines == ["💻 终端: pwd"]
        assert flute_adapter.calls[0][1]["tool"] == "terminal"  # 真名不被标签替代

    def test_flute_turn_done_keeps_single_line(self, wired):
        reporter, feishu_adapter, flute_adapter = wired
        token = _flute_turn()
        try:
            reporter.tool_called("terminal", {"command": "pwd"})
            reporter.tool_done("terminal", {"command": "pwd"}, result="ok")
        finally:
            clear_turn_origin(token)
        assert feishu_adapter.sent == []
        assert len(flute_adapter.calls) == 1

    def test_flute_turn_force_done_carries_ok_state_and_real_name(self, wired):
        """审批类完成行（`force=True`）在牧笛侧 ⇒ ✅ ＋ ``state="ok"`` ＋ **真名**.

        这条不经 ``emit``（基类 ``tool_done`` → ``emit`` 只有一行文本）：走 ``emit``
        会把 ✅ 行标成 ``running``，且 ``tool`` 只能从中文标签里猜 —— 事件账本里
        就成了「一个叫『删除需求』的工具」。所以分流层必须整条交给 ``side``。
        """
        reporter, feishu_adapter, flute_adapter = wired
        token = _flute_turn()
        try:
            reporter.tool_done(
                "story_delete", {"story_id": "st_1"}, elapsed_ms=12,
                result='{"success": true}', force=True,
            )
        finally:
            clear_turn_origin(token)
        assert feishu_adapter.sent == []          # 飞书一条都不发
        assert len(flute_adapter.calls) == 1
        line, kw = flute_adapter.calls[0]
        assert line.startswith("✅ ")
        assert kw["tool"] == "story_delete"       # 真名，不是中文标签
        assert kw["state"] == "ok"                # 不是 running

    def test_detach_restores_original(self, wired):
        reporter, feishu_adapter, flute_adapter = wired
        route_tool_lines_to(reporter, None)
        token = _flute_turn()
        try:
            reporter.tool_called("terminal", {"command": "after-remove"})
        finally:
            clear_turn_origin(token)
        # 摘除后：牧笛回合也回到原路径（飞书报告器自己的行为，逐字不变）
        assert flute_adapter.calls == []
        assert feishu_adapter.sent[-1] == ("oc_human", "💻 终端: after-remove")

    def test_tools_off_switch_is_global(self, wired):
        """`/tools off` 只置报告器实例的 ``show_tools`` ⇒ 牧笛回合也必须静默.

        否则牧笛这条路会绕过全局开关（§2.8.2 ⑥「工具进度开关关闭 ⇒ 工具行零输出」）。
        """
        reporter, feishu_adapter, flute_adapter = wired
        reporter.show_tools = False
        token = _flute_turn()
        try:
            reporter.tool_called("terminal", {"command": "ls"})
            reporter.tool_done(
                "story_delete", {"story_id": "st_1"}, result="ok", force=True
            )
        finally:
            clear_turn_origin(token)
        assert flute_adapter.calls == []
        assert feishu_adapter.sent == []


# ══════════════════════════════════════════════════════════════════════
# 接线存在性（网关源码）
# ══════════════════════════════════════════════════════════════════════


class TestGatewayWiring:
    """守「接线没被后来的重构剪掉」—— 只看源码形状，不执行网关。"""

    def test_inbound_sets_turn_origin(self):
        source = RUN_FEISHU_SRC.read_text(encoding="utf-8")
        tree = ast.parse(source)
        fn = next(
            (
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.AsyncFunctionDef) and node.name == "_on_flute_message"
            ),
            None,
        )
        assert fn is not None, "找不到牧笛入站回调 _on_flute_message"
        names = {
            node.func.id
            for node in ast.walk(fn)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        assert "note_turn_origin" in names
        assert "clear_turn_origin" in names

    def test_router_wired_to_process_reporter(self):
        tree = ast.parse(RUN_FEISHU_SRC.read_text(encoding="utf-8"))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "route_tool_lines_to"
        ]
        assert calls, "报告器没有接牧笛分流（工具行又只剩飞书一路）"
        # 第一个位置参数必须是进程级报告器本身（不是另建一个实例）
        assert isinstance(calls[0].args[0], ast.Name)
        assert calls[0].args[0].id == "reporter"

    def test_turn_conversation_is_the_unified_one(self):
        """进度上报的会话号必须是**统一会话号**（`unified_conv_id`）.

        入站里那个 `conversation_id` 是**状态机会话号**，拿它打
        `POST …/progress` 必然 404（适配器侧注释已写明「两张表分开记」）。
        """
        segment = _source_of("_on_flute_message")
        head, sep, tail = segment.partition("note_turn_origin(")
        assert sep, "牧笛入站没有置位过程面归属"
        call = tail.split("# Build raw payload", 1)[0]
        assert "unified_conv_id" in call
        assert 'get("conversation_id")' not in call

    def test_a2a_angle_has_one_predicate(self):
        """A2A 角度**只有一处实现** —— 状态层读它，不在回调里内联前缀."""
        segment = _source_of("_on_flute_message")
        assert "_flute_origin_is_agent(" in segment
        assert 'startswith("flute:")' not in segment

    def test_agent_predicate_agrees_with_disposition(self):
        """`_flute_origin_is_agent` 与判据函数的 ① **同一个轴**（防漂移）."""
        ns: dict = {}
        from shepherd.gateway.status import origin_is_agent as _origin_is_agent
        tree = ast.parse(RUN_FEISHU_SRC.read_text(encoding="utf-8"))
        wanted = {"_flute_origin_is_agent", "_flute_reply_disposition"}
        body = [
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in wanted
        ]
        assert {node.name for node in body} == wanted
        # `_flute_origin_is_agent` 委托给唯一定义（status.origin_is_agent）
        ns["origin_is_agent"] = _origin_is_agent
        exec(compile(ast.Module(body=body, type_ignores=[]), "<rf:a2a>", "exec"), ns)
        is_agent, disposition = ns["_flute_origin_is_agent"], ns["_flute_reply_disposition"]
        for origin in ("flute:shepherd:muyangren", "flute:", "feishu:oc_x", "", "cron"):
            assert is_agent(origin) == (
                disposition("deliver", origin, False)[1] == "no-a2a-auto-return"
            ), f"角度判据漂移：origin={origin!r}"


# ══════════════════════════════════════════════════════════════════════
# A2A 闸门（issue #107）：对端是智能体 ⇒ 过程面零输出到飞书人类会话
# ══════════════════════════════════════════════════════════════════════


class TestA2AGate:
    """A2A 回合（``peer_is_agent=True``）⇒ CoT 思考卡 / 文本工具行 / 框架事件全零输出.

    判据复用回合归属（``current_turn_origin().peer_is_agent``）—— 与
    ``_flute_origin_is_agent`` 同一个轴；**不**在报告器里另判 origin 字符串。
    """

    def _reporter(self):
        feishu_adapter = _FeishuStub()
        r = FeishuStatusReporter(
            "zh", adapter=feishu_adapter, chat_id="oc_human", throttle_sec=0
        )
        return r, feishu_adapter

    def test_a2a_turn_sends_no_tool_line_or_cot(self, monkeypatch, capsys):
        from shepherd.gateway import feishu_cot

        monkeypatch.setattr(feishu_cot, "mode", lambda *a, **k: feishu_cot.MODE_COT)
        cot_calls: list[str] = []
        monkeypatch.setattr(
            feishu_cot,
            "tool_start",
            lambda *a, **k: (cot_calls.append("start"), True)[1],
        )
        monkeypatch.setattr(
            feishu_cot, "tool_end", lambda *a, **k: cot_calls.append("end")
        )
        r, adapter = self._reporter()
        token = note_turn_origin(
            "flute", chat_id="oc_human", conversation_id=CV, peer_is_agent=True
        )
        try:
            r.tool_called("terminal", {"command": "ls"})
            r.tool_done("terminal", {"command": "ls"}, result="ok", force=True)
            r.emit("error", "boom")
            r.framework_tool_event(
                "story",
                {"title": "t", "id": "st_1"},
                result='{"status": "created", "id": "st_1", "title": "t"}',
            )
        finally:
            clear_turn_origin(token)
        out = capsys.readouterr().out

        assert adapter.sent == [], "A2A 回合的过程面漏进了飞书人类会话"
        assert cot_calls == [], "A2A 回合还在往飞书写 CoT 思考卡"
        assert "⛔ A2A turn — no CoT/tool output to Feishu" in out
        assert out.count("⛔ A2A turn") == 1, "每回合只留一行痕"

    def test_non_agent_flute_turn_is_not_gated(self, capsys):
        """对偶：``peer_is_agent=False``（牧笛通道但不是 A2A）⇒ 报告器本体照旧发送."""
        r, adapter = self._reporter()
        token = note_turn_origin(
            "flute", chat_id="oc_human", conversation_id=CV, peer_is_agent=False
        )
        try:
            r.tool_called("terminal", {"command": "ls"})
        finally:
            clear_turn_origin(token)
        capsys.readouterr()
        assert adapter.sent == [("oc_human", "💻 终端: ls")]
