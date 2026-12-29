"""硬超时：进展感知 + 成果不丢弃 + 框架事件形态 · Hard timeout (docs/design/gateway.md §六).

事故（2026-09-19，PID 2263858 = muyangren 网关）：

```
13:49:34 [loop] turn 41: content_len=1052, tool_calls=0  ← 已产出完整结论
13:49:35 投递层登记 kind=response                        ← 结论**已经发出**
13:49:38 Gateway hard timeout after 600s                 ← 4 秒后仍报「超时」
         ⇒ 用户还收到灰字「处理超时（超过 600 秒），请重试。」
```

三个判据缺陷（本文件逐条覆盖）：

1. **判据是「墙钟总时长」**，不区分「卡住」与「正常推进」⇒ 长任务必然撞线
2. **停止等待时丢弃已完成的成果**（线程池退出本已等 pipeline 跑完，结果就在
   future 里，却没人取）
3. **超时提示形态不适配**：整轮失败属**框架级事件**，却走灰字工具进度

⇒ 修复后的语义（判据不改就得有测试钉住）：

- `gateway_timeout` = **无进展容忍窗口**（连续无进展才判卡死），有进展就续期
- 续期有**绝对上限** = `gateway_timeout × _GW_HARD_CAP_FACTOR`（防无限跑）
- 停止等待**不丢成果**：`GatewayHardTimeout.result` 带着 pipeline 已产出的结果
- 结论**未交付** ⇒ 补发正文 ＋ 一行超阈说明；**已交付** ⇒ 只报事实，不重复发
- 提示走 `framework_event` ⇒ 投递层渲染成 `post + md`

run_feishu.py 模块级有重依赖（LLM / WS Client），import 会卡，沿用
`tests/test_run_feishu_msg_worker.py` / `tests/test_run_feishu_steering.py` 的
AST 提取函数本体模式：所有被测函数 exec 进**同一个**命名空间 dict
（等价模块全局，`global` / `globals()` 才生效）。
"""
from __future__ import annotations

import ast
import asyncio
import concurrent.futures
import contextvars
import threading
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from shepherd.gateway.delivery import (
    DeliveryEngine,
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    KIND_TOOL_PROGRESS,
)
from shepherd.gateway.feishu_adapter import FeishuAdapter
from shepherd.locales import LocaleManager

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

#: 被测函数（全部 exec 进同一个命名空间 —— 它们互为模块级依赖）
_FUNCS = (
    "_run_async",
    "_await_with_progress",
    "_mark_progress",
    "_progress_stamp",
    "_begin_task_state",
    "_task_progress_hook",
    "_task_facts",
    "_delivery_failed",
    "_timeout_outcome",
)


@pytest.fixture(autouse=True)
def _isolate_system_message_db(tmp_path, monkeypatch):
    """出站登记表落到 tmp —— 真实适配器的投递会写它（测试绝不碰生产库）。"""
    monkeypatch.setenv(
        "SHEPHERD_SYSTEM_MESSAGE_DB_PATH", str(tmp_path / "runtime.db")
    )


# ══════════════════════════════════════════════════════════════════════
# AST 工具 · source extraction helpers
# ══════════════════════════════════════════════════════════════════════


def _node(name: str):
    for node in TREE.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name == name:
            return node
    raise AssertionError(f"{name} not found in {RUN_FEISHU}")


def _seg(name: str) -> str:
    return ast.get_source_segment(SOURCE, _node(name)) or ""


def _const(name: str, default: Any = None) -> Any:
    for node in TREE.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
    if default is not None:
        return default
    raise AssertionError(f"module-level constant {name} not found")


def _exec_into(ns: dict, node) -> None:
    mod = ast.Module(body=[node], type_ignores=[])
    exec(compile(mod, f"<rf:{node.name}>", "exec"), ns)  # noqa: S102 - 测试替身


def _namespace(*, run_async_override=None) -> dict:
    """被测函数 + 依赖的模块级状态（等价模块全局）。

    ``run_async_override``：投递类用例把 ``_run_async`` 换成同步执行版
    （否则投递在后台线程里跑，断言拿不到 payload）。
    """
    ns: dict = {
        "asyncio": asyncio,
        "concurrent": concurrent,
        "contextvars": contextvars,   # _run_async 用它把会话上下文交给执行线程（Flute-10）
        "threading": threading,
        "time": time,
        "print": print,
        "Any": Any,
        "KIND_TOOL_PROGRESS": KIND_TOOL_PROGRESS,
        "KIND_RESPONSE": KIND_RESPONSE,
        "KIND_FRAMEWORK_EVENT": KIND_FRAMEWORK_EVENT,
        "_GW_HARD_CAP_FACTOR": _const("_GW_HARD_CAP_FACTOR"),
        "_HEARTBEAT_INTERVAL_SECONDS": _const("_HEARTBEAT_INTERVAL_SECONDS", 180),
        # 模块级状态（与源码同形）
        "_TASK_STATE": {
            "started_at": 0.0,
            "iteration": 0,
            "max_turns": 0,
            "tool": "",
            "tools": 0,
        },
        "_WORKER_BUSY": False,
        "_STEER_LOCK": threading.Lock(),
        "_INTERRUPT_REQUEST": None,
        "_INTERRUPT_HITS": 0,
        "_LAST_PROGRESS_AT": 0.0,
        "_last_activity": 0.0,
        "_deliver_out": lambda *a, **k: None,  # 心跳用；本文件用例不传 heartbeat
    }
    _exec_into(ns, _node("GatewayHardTimeout"))
    for name in _FUNCS:
        _exec_into(ns, _node(name))
    if run_async_override is not None:
        ns["_run_async"] = run_async_override
    return ns


def _timeout_handler_seg() -> str:
    """``_process_message`` 里的「硬超时」except 块原文（判据靠内容标记定位）。"""
    for node in ast.walk(_node("_process_message")):
        if isinstance(node, ast.Try):
            for handler in node.handlers:
                seg = ast.get_source_segment(SOURCE, handler) or ""
                if "TimeoutError" in seg and "Gateway hard timeout" in seg:
                    return seg
    raise AssertionError("hard-timeout handler not found in _process_message")


class _FakeT:
    """假文案：把 key 与插值参数原样带出来（断言「用没用到 + 传了什么」）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, key: str, **kw) -> str:
        self.calls.append((key, kw))
        joined = ",".join(f"{k}={v}" for k, v in sorted(kw.items()))
        return f"<{key}|{joined}>"


class _SyncRunAsync:
    """同步执行的 ``_run_async`` 替身（投递在测试线程内完成）。"""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, coro, *args, **kwargs):
        self.calls += 1
        return asyncio.run(coro) if asyncio.iscoroutine(coro) else None


# ══════════════════════════════════════════════════════════════════════
# 缺陷① 判据：进展感知（有进展 ⇒ 续期；连续无进展 / 撞上限 ⇒ 才掐）
# ══════════════════════════════════════════════════════════════════════


class TestProgressAwareWait:
    def test_progress_extends_the_wait_beyond_the_window(self):
        """⭐ 持续有进展但「超过阈值」⇒ **不掐断**，续期到跑完（缺陷① 正向）。"""
        ns = _namespace()
        tick = {"n": 0}

        async def work():
            for _ in range(4):          # 4 个「轮次」× 0.15s = 0.6s
                tick["n"] += 1          # 每轮刷新进展时钟
                await asyncio.sleep(0.15)
            return [{"response": "完整结论"}]

        t0 = time.time()
        out = ns["_run_async"](
            work(),
            timeout=0.3,                       # 无进展窗口 0.3s
            hard_cap=5.0,
            progress_stamp=lambda: tick["n"],
        )
        elapsed = time.time() - t0

        assert out == [{"response": "完整结论"}], "有进展的任务不许被掐"
        assert elapsed >= 0.5, f"应在 0.3s 窗口之后继续等（实测 {elapsed:.2f}s）"
        assert tick["n"] >= 3

    def test_no_progress_is_declared_a_stall(self):
        """⭐ 连续无进展 ⇒ 判卡死（掐），但**成果不丢**（缺陷② 同测）。"""
        ns = _namespace()
        tick = {"n": 0}

        async def work():
            await asyncio.sleep(0.5)           # 全程无任何进展上报
            return [{"response": "已经做完但还没来得及发的工作"}]

        t0 = time.time()
        with pytest.raises(concurrent.futures.TimeoutError) as exc:
            ns["_run_async"](
                work(),
                timeout=0.15,
                hard_cap=5.0,
                progress_stamp=lambda: tick["n"],
            )
        err = exc.value
        # 仍是 TimeoutError（既有 except 调用方零改动）+ 多带的诊断字段
        assert getattr(err, "reason", "") == "stall"
        assert float(getattr(err, "criterion_elapsed", 0.0)) < 0.4, "判据应在窗口处命中"
        # GitHub #532：``elapsed`` 是**整轮墙钟用时**（join 之后才测），不是判据命中读数
        assert float(getattr(err, "elapsed", 0.0)) >= 0.45, (
            f"elapsed 应是整轮用时（含 join，约 0.5s），实测 {getattr(err, 'elapsed', 0.0)}"
        )
        # 🔴 关键：停止等待 ≠ 丢弃成果 —— 线程池退出时 pipeline 已跑完
        assert getattr(err, "result", None) == [
            {"response": "已经做完但还没来得及发的工作"}
        ], "掐断时必须带上已产出的成果（缺陷②）"
        print(f"\n[① ] stall 掐断：elapsed={time.time() - t0:.2f}s "
              f"reason={getattr(err, 'reason', '')} "
              f"captured={getattr(err, 'result', None)}")

    def test_hard_cap_stops_the_extension(self):
        """⭐ 有进展也**不许无限续期**：撞绝对上限 ⇒ 掐（reason=hard_cap）。"""
        ns = _namespace()

        async def work():
            for _ in range(20):
                await asyncio.sleep(0.05)      # 1.0s
            return "太晚了"

        with pytest.raises(concurrent.futures.TimeoutError) as exc:
            ns["_run_async"](
                work(),
                timeout=0.05,
                hard_cap=0.2,                  # 0.2s 绝对上限
                progress_stamp=time.time,      # 进展时钟**一直**在动
            )
        err = exc.value
        assert getattr(err, "reason", "") == "hard_cap"
        assert float(getattr(err, "criterion_elapsed", 0.0)) < 0.5, "判据在绝对上限处命中"
        # GitHub #532：判据 0.2s 命中，pipeline 1.0s 才结束 ⇒ elapsed 是 1.0s 而不是 0.2s
        assert float(getattr(err, "elapsed", 0.0)) >= 0.9, (
            f"elapsed 应是整轮用时（含 join，约 1.0s），实测 {getattr(err, 'elapsed', 0.0)}"
        )
        assert getattr(err, "result", None) == "太晚了"   # 成果仍被取回

    def test_legacy_callers_without_progress_stamp_behave_as_before(self):
        """零回归：不传 ``progress_stamp`` ⇒ 单次墙钟超时（旧语义），只多带字段。"""
        ns = _namespace()

        async def slow():
            await asyncio.sleep(0.3)
            return "done"

        with pytest.raises(concurrent.futures.TimeoutError) as exc:
            ns["_run_async"](slow(), timeout=0.1)
        assert getattr(exc.value, "reason", "") == "timeout"
        assert getattr(exc.value, "result", None) == "done"

        assert ns["_run_async"](
            _echo(), timeout=2
        ) == "ok"

    def test_hard_cap_factor_default_is_derived_from_timeout(self):
        """绝对上限倍数存在且 > 1（防无限跑的闸门不能是 0/1）。"""
        assert _const("_GW_HARD_CAP_FACTOR") > 1


async def _echo():
    return "ok"


# ══════════════════════════════════════════════════════════════════════
# 缺陷② 收尾：交付已产出的成果（判据纯函数，逐分支断言）
# ══════════════════════════════════════════════════════════════════════


class TestTimeoutOutcome:
    def test_delivered_conclusion_is_not_sent_twice(self):
        """结论**已经发出** ⇒ 只报事实（框架事件），不重复发第二遍结论。"""
        ns = _namespace()
        t = _FakeT()
        kind, text = ns["_timeout_outcome"](
            [{"response": "✅ **结论**：全部修好了", "warnings": []}],
            t=t, seconds=600, elapsed=611, turns=41, tools=65, reason="stall",
        )
        assert kind == KIND_FRAMEWORK_EVENT
        assert "hard_timeout_event_delivered" in text
        assert "全部修好了" not in text, "结论已交付 ⇒ 不许再发一遍正文"
        assert ("seconds", 600) in [(k, v) for k, v in t.calls[0][1].items()]

    def test_undelivered_conclusion_is_re_sent_with_a_note(self):
        """结论**没发出去** ⇒ 补发正文 ＋ 一行超阈说明（成果不丢）。"""
        ns = _namespace()
        t = _FakeT()
        kind, text = ns["_timeout_outcome"](
            [{"response": "✅ **结论**：全部修好了",
              "warnings": ["Delivery failed: feishu 500"]}],
            t=t, seconds=600, elapsed=611, turns=41, tools=65, reason="stall",
        )
        assert kind == KIND_RESPONSE
        assert text.startswith("✅ **结论**：全部修好了"), "先给正文"
        assert "hard_timeout_note" in text, "再附一行超阈说明"

    def test_no_result_falls_back_to_the_four_element_event(self):
        """没有可交付的成果 ⇒ 框架事件，且区分「卡死」与「撞上限」。"""
        ns = _namespace()
        for reason, expected_key in (
            ("stall", "hard_timeout_event_stalled"),
            ("hard_cap", "hard_timeout_event_capped"),
        ):
            t = _FakeT()
            kind, text = ns["_timeout_outcome"](
                None, t=t, seconds=600, elapsed=602, turns=12, tools=7,
                reason=reason,
            )
            assert kind == KIND_FRAMEWORK_EVENT
            assert expected_key in text
            assert t.calls[0][1]["turns"] == 12 and t.calls[0][1]["tools"] == 7

    def test_any_delivered_result_suppresses_duplicate_delivery(self):
        """多条结果里**只要有一条投递成功** ⇒ 绝不重复发（避免两份结论）。"""
        ns = _namespace()
        kind, text = ns["_timeout_outcome"](
            [
                {"response": "第一段结论", "warnings": []},
                {"response": "第二段结论", "warnings": ["Delivery failed: x"]},
            ],
            t=_FakeT(), seconds=600, elapsed=601, turns=3, tools=3, reason="stall",
        )
        assert kind == KIND_FRAMEWORK_EVENT
        assert "第一段结论" not in text and "第二段结论" not in text, "不许重发正文"

    def test_delivery_failed_predicate_matches_core_warning_shape(self):
        """判据必须认得出 ``core.process`` 写的那条告警原文（防猜错字段）。"""
        ns = _namespace()
        assert ns["_delivery_failed"]({"warnings": ["Delivery failed: boom"]})
        assert not ns["_delivery_failed"]({"warnings": []})
        assert not ns["_delivery_failed"]({"warnings": ["something else"]})
        assert not ns["_delivery_failed"]({})

    def test_task_facts_reports_turns_and_tool_calls(self):
        """四要素的「关键事实」来自任务状态快照（轮次 + 工具次数）。"""
        ns = _namespace()
        ns["_TASK_STATE"].update({"iteration": 41, "tools": 65})
        assert ns["_task_facts"]() == {"turns": 41, "tools": 65}


# ══════════════════════════════════════════════════════════════════════
# GitHub #532 —— 阈值如实 / 用时如实 / 心跳活到 pipeline 真正结束
# ══════════════════════════════════════════════════════════════════════


class TestHardTimeoutFidelity532:
    """事故（2026-12-28）：整轮 2884s，硬上限 1800s 命中，提示却印「600 秒阈值 /
    整轮用时 1800 秒」，且心跳在判据命中（21:51 之后）静默 27 分钟。

    三个缺陷逐条钉住：

    1. ``reason == "hard_cap"`` 时模板里的阈值 = 绝对上限（``gateway_timeout × 3``），
       不是 stall 窗口（``gateway_timeout``）。
    2. 提示里的「整轮用时」= 整轮墙钟用时（join 之后），判据命中读数另印。
    3. 判据命中不是停止心跳的理由：pipeline 仍在跑就一直心跳，真正结束才停。
    """

    def test_hard_cap_threshold_is_the_absolute_cap_not_the_stall_window(self):
        """⭐ 撞绝对上限 ⇒ 模板拿到的 ``seconds`` 是 1800（600×3），不是 600。"""
        ns = _namespace()
        t = _FakeT()
        kind, text = ns["_timeout_outcome"](
            [{"response": "✅ 结论", "warnings": []}],
            t=t, seconds=600, hard_cap=1800,
            elapsed=2884, criterion_elapsed=1800,
            turns=84, tools=93, reason="hard_cap",
        )
        assert kind == KIND_FRAMEWORK_EVENT
        assert "hard_timeout_event_delivered" in text
        assert dict(t.calls[0][1])["seconds"] == 1800, "撞上限时阈值必须打 1800"
        assert dict(t.calls[0][1])["elapsed"] == 2884, "整轮用时必须是最终用时"
        assert dict(t.calls[0][1])["criterion_elapsed"] == 1800, "判据时刻另记"

    def test_stall_threshold_stays_the_stall_window(self):
        """回归：stall 判据的阈值仍是无进展窗口（600），不是绝对上限。"""
        ns = _namespace()
        t = _FakeT()
        ns["_timeout_outcome"](
            None, t=t, seconds=600, hard_cap=1800,
            elapsed=604, criterion_elapsed=600, turns=4, tools=2, reason="stall",
        )
        kwargs = dict(t.calls[0][1])
        assert kwargs["seconds"] == 600
        assert kwargs["criterion_elapsed"] == 600

    def test_capped_branch_prints_the_cap(self):
        """无成果 + hard_cap ⇒ 模板要印出真正的上限（1800），不是 600。"""
        ns = _namespace()
        t = _FakeT()
        kind, text = ns["_timeout_outcome"](
            None, t=t, seconds=600, hard_cap=1800,
            elapsed=2884, criterion_elapsed=1800, turns=84, tools=93,
            reason="hard_cap",
        )
        assert kind == KIND_FRAMEWORK_EVENT
        assert "hard_timeout_event_capped" in text
        assert dict(t.calls[0][1])["seconds"] == 1800

    def test_undelivered_note_uses_the_fired_threshold(self):
        """补发正文时附的说明同样要打真正命中的阈值（hard_cap ⇒ 1800）。"""
        ns = _namespace()
        t = _FakeT()
        kind, text = ns["_timeout_outcome"](
            [{"response": "✅ 结论", "warnings": ["Delivery failed: 500"]}],
            t=t, seconds=600, hard_cap=1800,
            elapsed=2884, criterion_elapsed=1800, turns=84, tools=93,
            reason="hard_cap",
        )
        assert kind == KIND_RESPONSE
        assert "hard_timeout_note" in text
        assert dict(t.calls[0][1])["seconds"] == 1800

    def test_zh_copy_reports_cap_and_final_elapsed_truthfully(self):
        """真文案（zh）：阈值 1800 / 整轮 2884 / 判据 1800 三个数都要落地。"""
        ns = _namespace()
        kind, text = ns["_timeout_outcome"](
            [{"response": "✅ **结论**：全做完了", "warnings": []}],
            t=LocaleManager("zh").t, seconds=600, hard_cap=1800,
            elapsed=2884, criterion_elapsed=1800, turns=84, tools=93,
            reason="hard_cap",
        )
        assert kind == KIND_FRAMEWORK_EVENT
        assert "超过了 1800 秒阈值" in text, f"阈值必须如实（1800）\n{text}"
        assert "整轮用时 2884 秒" in text, f"整轮用时必须如实（2884）\n{text}"
        assert "判据在第 1800 秒触发" in text
        assert "600" not in text, "stall 窗口 600 不许再出现在撞上限的提示里"
        assert "{" not in text and "}" not in text

    def test_en_copy_reports_cap_and_final_elapsed_truthfully(self):
        ns = _namespace()
        kind, text = ns["_timeout_outcome"](
            [{"response": "done", "warnings": []}],
            t=LocaleManager("en").t, seconds=600, hard_cap=1800,
            elapsed=2884, criterion_elapsed=1800, turns=84, tools=93,
            reason="hard_cap",
        )
        assert kind == KIND_FRAMEWORK_EVENT
        assert "exceeded the 1800s threshold" in text
        assert "took 2884s" in text
        assert "criterion fired at 1800s" in text
        assert "{" not in text and "}" not in text

    def test_heartbeat_keeps_ticking_after_criterion_fire_until_pipeline_ends(self):
        """⭐ 判据命中（停止等待）不是停止心跳的理由：pipeline 还在跑就继续心跳。"""
        ns = _namespace()
        ns["PROFILE"] = "test-profile"
        ns["feishu_cot"] = types.SimpleNamespace(
            suppress_heartbeat=lambda *a, **k: False
        )
        ns["_HEARTBEAT_INTERVAL_SECONDS"] = 0.03   # 真实值 180s，测试缩短
        ns["_last_activity"] = 0.0                  # 「最近 2 分钟无工具活动」⇒ 允许心跳
        beats: list[tuple[float, str, dict]] = []
        ns["_deliver_out"] = lambda chat_id, text, **kw: beats.append(
            (time.time(), chat_id, kw)
        )
        tick = {"n": 0}

        async def work():
            for _ in range(20):          # 0.4s：判据 0.08s 命中，之后 pipeline 还要跑 0.32s
                tick["n"] += 1
                await asyncio.sleep(0.02)
            return [{"response": "结论"}]

        t0 = time.time()
        with pytest.raises(concurrent.futures.TimeoutError) as exc:
            ns["_run_async"](
                work(),
                timeout=0.05,
                hard_cap=0.08,
                progress_stamp=lambda: tick["n"],
                heartbeat_chat_id="oc_hb_chat",
                heartbeat_adapter=object(),
            )
        err = exc.value
        fired_at = t0 + float(err.criterion_elapsed)
        after_fire = [b for b in beats if b[0] > fired_at]

        assert err.reason == "hard_cap"
        assert float(err.criterion_elapsed) < 0.2, "判据在硬上限处命中"
        assert float(err.elapsed) >= 0.35, "elapsed = 整轮用时（含 join）"
        assert beats, "心跳根本没发过"
        assert after_fire, (
            f"判据命中后心跳必须继续（命中于 {fired_at - t0:.2f}s，"
            f"心跳时刻 {[round(b[0] - t0, 2) for b in beats]}）"
        )
        assert all(kw.get("kind") == KIND_TOOL_PROGRESS for _, _, kw in beats)
        assert all(cid == "oc_hb_chat" for _, cid, _ in beats)

        # 收尾之后心跳必须停（否则会无限刷屏）：等 3 个心跳间隔再看计数
        n = len(beats)
        time.sleep(0.15)
        assert len(beats) == n, f"pipeline 结束后心跳未停：{n} → {len(beats)}"


# ══════════════════════════════════════════════════════════════════════
# 缺陷③ 形态：提示必须经投递层走 post+md（端到端，贴原文）
# ══════════════════════════════════════════════════════════════════════


class TestTimeoutNoticeTierEndToEnd:
    """真判据（``_timeout_outcome``）⇒ 真投递层（DeliveryEngine）⇒ 真适配器（post+md）。"""

    @staticmethod
    def _delivery_ns(adapter: FeishuAdapter) -> dict:
        ns = _namespace(run_async_override=_SyncRunAsync())
        ns["adapter"] = adapter
        ns["_DELIVERY_ENGINE"] = DeliveryEngine()
        ns["_ADAPTER_UNSET"] = object()
        _exec_into(ns, _node("_deliver_out"))
        return ns

    @staticmethod
    def _capture(mock_post, box: dict):
        resp = MagicMock()
        resp.json.return_value = {"code": 0, "data": {"message_id": "om_ht_001"}}
        resp.raise_for_status.return_value = None

        async def _cap(*args, **kwargs):
            box.update(kwargs["json"])
            return resp

        mock_post.side_effect = _cap

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_stalled_notice_lands_as_post_md(
        self, mock_post, mock_token, capsys, tmp_path
    ):
        """⭐ 卡死提示 = **post + md**（不再是灰字），且四要素齐全（贴原文）。"""
        mock_token.return_value = "tok_ok"
        box: dict = {}
        self._capture(mock_post, box)
        ns = self._delivery_ns(FeishuAdapter(app_id="cli_x", app_secret="sec_x"))

        kind, text = ns["_timeout_outcome"](
            None,
            t=LocaleManager("zh").t,
            seconds=600, elapsed=604, turns=41, tools=65, reason="stall",
        )
        assert kind == KIND_FRAMEWORK_EVENT
        ns["_deliver_out"]("oc_ht_chat", text, kind=kind)

        with capsys.disabled():
            print("\n[端到端 · 缺陷③] 卡死超时 ⇒ 用户收到的消息（原文 · post+md）:")
            print("─" * 58)
            print(f"msg_type  : {box.get('msg_type')}   (→ Feishu post + md)")
            print(f"receive_id: {box.get('receive_id')}")
            print(f"content   :\n    {box.get('content')}")
            print("─" * 58)

        assert box, "超时提示没有发出去"
        assert box["msg_type"] == "post", "整轮失败属框架事件 ⇒ 不许是 text 灰字"
        assert box["receive_id"] == "oc_ht_chat"
        content = box["content"]
        assert '"tag": "md"' in content or '"tag":"md"' in content
        # 四要素（design-message-visual-tiers-v1.0 §三 模板）
        for element in ("· 发生了什么", "· 关键事实", "· ⚠️ 影响", "· 你可以"):
            assert element in content, f"框架事件缺要素：{element}"
        assert "41" in content and "65" in content, "关键事实（轮次/工具）要落地"
        assert "|" not in content, "禁止 Markdown 表格（会被飞书降级）"

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_delivered_case_sends_fact_not_the_conclusion(
        self, mock_post, mock_token, capsys, tmp_path
    ):
        """⭐ 已有最终回复**且已交付** ⇒ 只报事实（正文不重复发；实测事故形态）。"""
        mock_token.return_value = "tok_ok"
        box: dict = {}
        self._capture(mock_post, box)
        ns = self._delivery_ns(FeishuAdapter(app_id="cli_x", app_secret="sec_x"))

        kind, text = ns["_timeout_outcome"](
            [{"response": "✅ **结论**：fallback Story 已绑定", "warnings": []}],
            t=LocaleManager("zh").t,
            seconds=600, elapsed=611, turns=41, tools=65, reason="stall",
        )
        ns["_deliver_out"]("oc_ht_chat", text, kind=kind)

        with capsys.disabled():
            print("\n[端到端 · 缺陷②/③] 结论已交付后再超时 ⇒ 用户收到的消息（原文）:")
            print("─" * 58)
            print(f"msg_type  : {box.get('msg_type')}")
            print(f"content   :\n    {box.get('content')}")
            print("─" * 58)

        assert box["msg_type"] == "post"
        assert "结论已在上一条发出" in box["content"]
        assert "fallback Story 已绑定" not in box["content"], "不许重发结论（会变两份）"

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_undelivered_case_re_sends_the_conclusion(
        self, mock_post, mock_token, capsys, tmp_path
    ):
        """⭐ 结论产出但**没发出去** ⇒ 补发正文（成果不丢，贴实际出站内容）。"""
        mock_token.return_value = "tok_ok"
        box: dict = {}
        self._capture(mock_post, box)
        ns = self._delivery_ns(FeishuAdapter(app_id="cli_x", app_secret="sec_x"))

        kind, text = ns["_timeout_outcome"](
            [{"response": "✅ **结论**：65 次工具调用换来的成果",
              "warnings": ["Delivery failed: feishu 500"]}],
            t=LocaleManager("zh").t,
            seconds=600, elapsed=611, turns=41, tools=65, reason="stall",
        )
        assert kind == KIND_RESPONSE
        ns["_deliver_out"]("oc_ht_chat", text, kind=kind)

        with capsys.disabled():
            print("\n[端到端 · 缺陷②] 结论未交付 ⇒ 补发（贴实际出站内容）:")
            print("─" * 58)
            print(f"msg_type  : {box.get('msg_type')}")
            print(f"content   :\n    {box.get('content')}")
            print("─" * 58)

        assert box, "补发没发生（成果丢了）"
        assert "65 次工具调用换来的成果" in box["content"], "正文必须原文发出"
        assert "超过 600 秒阈值" in box["content"], "要附一行超阈说明"


# ══════════════════════════════════════════════════════════════════════
# 接线断言（调用点，不是「函数存在」）+ 进展时钟/计数
# ══════════════════════════════════════════════════════════════════════


class TestWiring:
    def test_process_message_arms_progress_aware_wait(self):
        seg = _seg("_process_message")
        assert "progress_stamp=_progress_stamp" in seg, "硬超时判据必须接进展时钟"
        assert "hard_cap=_gw_hard_cap" in seg, "续期必须有绝对上限"
        assert "timeout=_gw_timeout" in seg
        assert "_gw_hard_cap = _gw_timeout * _GW_HARD_CAP_FACTOR" in seg

    def test_timeout_handler_is_not_gray_and_routes_through_tier(self):
        """超时分支：走 `_timeout_outcome` + 投递层，且**不再**是灰字工具进度。"""
        seg = _timeout_handler_seg()
        assert "_timeout_outcome(" in seg
        # 出站点**显式声明 KIND_* 常量**（规范「不靠人记，靠参数」；
        # 门禁见 tests/test_message_visual_tiers.py::test_every_deliver_call_declares_kind）
        assert "kind=KIND_FRAMEWORK_EVENT" in seg
        assert "kind=KIND_RESPONSE" in seg
        assert "KIND_TOOL_PROGRESS" not in seg, "整轮失败不许降级成灰字"
        # 成果与诊断字段都从异常里取（不是丢掉）
        assert 'getattr(_to, "result", None)' in seg
        assert 'getattr(_to, "reason", "timeout")' in seg

    def test_timeout_handler_passes_fired_threshold_and_criterion_elapsed(self):
        """调用点断言：撞上限的阈值（hard_cap）与判据时刻都从异常带到 `_timeout_outcome`。"""
        seg = _timeout_handler_seg()
        assert "hard_cap=_gw_hard_cap" in seg, "阈值要按真正命中的判据传"
        assert "criterion_elapsed=_t_criterion" in seg
        assert 'getattr(_to, "criterion_elapsed"' in seg
        assert 'getattr(_to, "elapsed"' in seg

    def test_heartbeat_thread_survives_criterion_fire_until_pool_join(self):
        """`_run_async` 的接线：心跳跑独立守护线程，停止开关在**线程池 join 之后**才 set。"""
        seg = _seg("_run_async")
        assert "pool.submit(_heartbeat)" not in seg, "心跳不许进线程池（join 会与它互等）"
        assert "threading.Thread(" in seg and "daemon=True" in seg
        assert "_hb_stop.wait(_HEARTBEAT_INTERVAL_SECONDS)" in seg
        assert seg.count("_hb_stop.set()") == 1, "只能有一个停止开关"
        # set() 必须在 `with ThreadPoolExecutor` 块之外（块内 = 判据命中就停心跳，事故本身）
        with_at = seg.index("with concurrent.futures.ThreadPoolExecutor")
        set_at = seg.index("_hb_stop.set()")
        finally_at = seg.index("finally:", with_at)
        assert set_at > finally_at, "停止开关要挂在 with 的 finally 上（join 之后）"
        assert "done.set()" not in seg, "旧的判据命中即停心跳开关已下线"

    def test_legacy_hard_timeout_copy_is_gone(self):
        """旧文案（「处理超时…请重试」）连同其 locale key 一起下线。"""
        assert 't("commands.hard_timeout"' not in SOURCE
        assert 'commands.hard_timeout"' not in SOURCE
        for key in (
            "hard_timeout_event_stalled",
            "hard_timeout_event_capped",
            "hard_timeout_event_delivered",
            "hard_timeout_note",
        ):
            assert key in SOURCE, f"run_feishu 未引用 {key}"

    def test_progress_hook_refreshes_stamp_and_counts_tools(self):
        """进展时钟**无条件**刷新；工具次数按上报累加（四要素的「关键事实」）。"""
        assert "_mark_progress()" in _seg("_task_progress_hook")
        assert '_TASK_STATE["tools"] = int(_TASK_STATE.get("tools", 0)) + 1' in _seg(
            "_task_progress_hook"
        )

        ns = _namespace()
        ns["_begin_task_state"]()
        first = ns["_progress_stamp"]()
        time.sleep(0.01)
        ns["_task_progress_hook"]({"iteration": 1, "max_turns": 60, "tool": "read_file"})
        ns["_task_progress_hook"]({"iteration": 1, "max_turns": 60, "tool": ""})
        ns["_task_progress_hook"]({"iteration": 2, "max_turns": 60, "tool": "db_query"})
        assert ns["_progress_stamp"]() > first, "工具/轮次上报必须刷新进展时钟"
        assert ns["_TASK_STATE"]["tools"] == 2, "空 tool 上报不算一次工具执行"
        assert ns["_TASK_STATE"]["iteration"] == 2
        assert ns["_task_facts"]() == {"turns": 2, "tools": 2}

    def test_task_state_declares_tools_counter(self):
        decl = next(
            ast.get_source_segment(SOURCE, node) or ""
            for node in TREE.body
            if isinstance(node, (ast.Assign, ast.AnnAssign))
            and any(
                isinstance(t, ast.Name) and t.id == "_TASK_STATE"
                for t in (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
            )
        )
        assert '"tools": 0' in decl
        assert '_TASK_STATE["tools"] = 0' in _seg("_begin_task_state"), "开工要清零"


# ══════════════════════════════════════════════════════════════════════
# 文案：en/zh 同步 + 四要素（不是「补了个寂寞」）
# ══════════════════════════════════════════════════════════════════════


class TestTimeoutCopy:
    KEYS = (
        "commands.hard_timeout_event_stalled",
        "commands.hard_timeout_event_capped",
        "commands.hard_timeout_event_delivered",
    )

    @pytest.mark.parametrize("lang", ["zh", "en"])
    def test_event_copy_has_four_elements(self, lang):
        t = LocaleManager(lang).t
        for key in self.KEYS:
            text = t(
                key, seconds=600, elapsed=611, criterion_elapsed=600,
                turns=41, tools=65,
            )
            assert "{" not in text and "}" not in text, f"{key} 有未替换的占位符"
            assert text.count("\n") == 4, f"{key} 应是「标题 + 四要素」四行"
            assert text.count("· ") == 4, f"{key} 缺要素行"

    def test_note_copy_interpolates_seconds(self):
        assert "600" in LocaleManager("zh").t("commands.hard_timeout_note", seconds=600)
        assert "600" in LocaleManager("en").t("commands.hard_timeout_note", seconds=600)
