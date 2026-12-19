"""刻印异步化 · 出口 B 接线 · 抽取模型可配 —— 验收单测.

对应验收判据：

1. **两出口隔离**：模拟出口 B 失败 ⇒ 出口 A（事实记忆）仍正常落库
2. **只产候选**：刻印产出候选、**未直接建技能**
3. **异步不阻塞**：刻印慢 / 失败时，**会话正常完成**
4. **失败降级**：刻印失败但会话不受影响（有日志）
5. **小模型可配**：配置项存在 + **默认行为不变**
6. **不回归**：接线前后「闸门回执 / 写入」行为逐字一致
7. **转后台 ≠ 丢**：超宽限的后台刻印**跑在常驻监督循环上** —— 宿主会话循环关停
   不再掐掉它（旧行为：当场 ``cancelled`` ⇒ 永不落盘）
8. **四结局可区分**：`[outcome=done|cancelled|failed|timeout]` 稳定标签，
   `done` 行带**产出条数 + 落盘位置**，四种留痕互不冒充

⚠️ 本文件同时是「一次读会话 ⇒ 两个出口」的证据：``load_messages`` 只调一次。

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import ast
import asyncio
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from shepherd import config_loader  # noqa: E402
from shepherd.config_loader import DEFAULT_CONFIG, load_feature_flag, load_profile_config  # noqa: E402
from shepherd.gateway.adapter_base import (  # noqa: E402
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import GatewayCore  # noqa: E402
from shepherd.gateway.delivery import DeliveryEngine  # noqa: E402
from shepherd.gateway.imprint_async import (  # noqa: E402
    DEFAULT_GRACE_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    IMPRINT_ASYNC_FLAG,
    IMPRINT_EXIT_B_FLAG,
    IMPRINT_ON_A2A_FLAG,
    ImprintDispatcher,
    drain_imprint_jobs,
    imprint_async_enabled,
    imprint_config,
    imprint_defaults,
    imprint_on_a2a_enabled,
    pending_imprint_jobs,
)
from shepherd.gateway.markdown_compat import MarkdownCompat  # noqa: E402
from shepherd.learning import skill_autocreator as SAC  # noqa: E402
from shepherd.learning.skill_candidates import SkillCandidateQueue  # noqa: E402

FEISHU_CHAT = "oc_TEST_HUMAN_CHAT"
RESPONSE = "STUB RESPONSE BODY"
IMPRINT_BLOCK = DEFAULT_CONFIG["memory"]["imprint"]

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src" / "shepherd" / "gateway" / "run_feishu.py"


# ══════════════════════════════════════════════════════════════════════
# 判据 5 · 配置：默认值单一真源 + 开关可查 + 默认不变
# ══════════════════════════════════════════════════════════════════════


class TestConfigSingleSource:

    def test_defaults_live_only_in_default_config(self):
        """缺省值**只写在** ``DEFAULT_CONFIG``（单一真源）—— 代码不另抄一份."""
        assert imprint_defaults() == IMPRINT_BLOCK, "模块另有副本 ⇒ 两处会各自漂移"
        # 模块常量由单一真源**派生**（不是手抄的数字）
        assert DEFAULT_GRACE_SECONDS == float(IMPRINT_BLOCK["grace_seconds"])
        assert DEFAULT_TIMEOUT_SECONDS == float(IMPRINT_BLOCK["timeout_seconds"])
        assert imprint_config(None) == {
            "enabled": IMPRINT_BLOCK["enabled"],
            "model": IMPRINT_BLOCK["model"],
            "skill_candidates": IMPRINT_BLOCK["skill_candidates"],
            "on_a2a": IMPRINT_BLOCK["on_a2a"],
            "min_sessions": IMPRINT_BLOCK["min_sessions"],
            "min_confidence": IMPRINT_BLOCK["min_confidence"],
            "max_candidates": IMPRINT_BLOCK["max_candidates"],
            "grace_seconds": IMPRINT_BLOCK["grace_seconds"],
            "timeout_seconds": IMPRINT_BLOCK["timeout_seconds"],
        }

    def test_switches_are_declared_feature_flags(self):
        """开关遵循「功能开关规范」：``<域>.<功能>.enabled`` + 走统一入口."""
        assert IMPRINT_ASYNC_FLAG == "memory.imprint.enabled"
        assert IMPRINT_EXIT_B_FLAG == "memory.imprint.skill_candidates"
        assert IMPRINT_ON_A2A_FLAG == "memory.imprint.on_a2a"
        assert IMPRINT_BLOCK["enabled"] is True, "默认必须是布尔（读开关会校验类型）"
        assert IMPRINT_BLOCK["skill_candidates"] is True
        assert IMPRINT_BLOCK["on_a2a"] is False, "A2A 回合默认不刻印（issue #108）"
        # 统一入口查得到，且与模块封装口径一致
        assert load_feature_flag(IMPRINT_ASYNC_FLAG) is True
        assert imprint_async_enabled() is True
        assert load_feature_flag(IMPRINT_ON_A2A_FLAG) is False
        assert imprint_on_a2a_enabled() is False

    def test_on_a2a_switch_follows_config_layers(self, tmp_path, monkeypatch):
        """``memory.imprint.on_a2a`` 缺省关；实例层可开；Profile 层可覆盖（灰度）."""
        home = tmp_path / "home"
        (home / "profiles" / "agent-a").mkdir(parents=True)
        (home / "shared.yaml").write_text(
            yaml.safe_dump({"memory": {"imprint": {"on_a2a": True}}}), encoding="utf-8"
        )
        monkeypatch.setenv("SHEPHERD_HOME", str(home))
        assert imprint_on_a2a_enabled() is True
        assert imprint_on_a2a_enabled("agent-a") is True

        (home / "profiles" / "agent-a" / "profile.yaml").write_text(
            yaml.safe_dump({"memory": {"imprint": {"on_a2a": False}}}),
            encoding="utf-8",
        )
        assert imprint_on_a2a_enabled("agent-a") is False, "Profile 层覆盖应生效"

    def test_switch_follows_config_layers(self, tmp_path):
        """实例层改 ⇒ 立刻变了；Profile 层可覆盖（灰度）."""
        home = tmp_path / "home"
        (home / "profiles" / "agent-a").mkdir(parents=True)
        (home / "shared.yaml").write_text(
            yaml.safe_dump({"memory": {"imprint": {"enabled": False}}}), encoding="utf-8"
        )
        assert load_feature_flag(IMPRINT_ASYNC_FLAG, base_dir=str(home)) is False

        (home / "profiles" / "agent-a" / "profile.yaml").write_text(
            yaml.safe_dump({"memory": {"imprint": {"enabled": True}}}), encoding="utf-8"
        )
        assert load_feature_flag(
            IMPRINT_ASYNC_FLAG, agent="agent-a", base_dir=str(home)
        ) is True
        assert imprint_async_enabled("agent-a") is True

    def test_flag_reader_and_config_reader_agree(self, tmp_path):
        """两个读取口径（开关入口 / 合并配置）**同源同结论** —— 不会一开一关."""
        home = tmp_path / "home"
        (home / "profiles" / "agent-a").mkdir(parents=True)
        (home / "profiles" / "agent-a" / "profile.yaml").write_text(
            yaml.safe_dump({"memory": {"imprint": {"enabled": False}}}), encoding="utf-8"
        )
        merged = load_profile_config("agent-a", base_dir=str(home))
        assert imprint_config(merged)["enabled"] is False
        assert load_feature_flag(
            IMPRINT_ASYNC_FLAG, agent="agent-a", base_dir=str(home)
        ) is False

    def test_undefined_default_fails_loudly(self, monkeypatch):
        """缺省值未在单一真源声明 ⇒ **报错**，不静默换一个状态."""
        import shepherd.gateway.imprint_async as IA

        monkeypatch.setattr(IA, "imprint_defaults", lambda: {})
        with pytest.raises(KeyError) as e:
            imprint_config(None)
        assert "memory.imprint" in str(e.value)

    def test_profile_override_of_knobs(self):
        """非布尔旋钮（模型 / 门槛 / 时间常数）也可按 profile 覆盖."""
        cfg = imprint_config({
            "memory": {"imprint": {
                "model": "cheap-model",
                "min_sessions": 5,
                "min_confidence": 0.8,
                "max_candidates": 1,
                "grace_seconds": 0.5,
                "timeout_seconds": 3.0,
            }},
        })
        assert cfg["model"] == "cheap-model"
        assert cfg["min_sessions"] == 5
        assert cfg["min_confidence"] == 0.8
        assert cfg["max_candidates"] == 1
        assert cfg["grace_seconds"] == 0.5
        assert cfg["timeout_seconds"] == 3.0


# ══════════════════════════════════════════════════════════════════════
# 判据 3 / 4 · 派发器本体：不阻塞 + 失败降级
# ══════════════════════════════════════════════════════════════════════


class TestDispatcher:

    async def test_fast_work_is_returned_as_before(self):
        """宽限期内跑完 ⇒ 原样交回结果（回执时序与接线前一致）."""
        d = ImprintDispatcher(grace_seconds=1.0)
        assert await d.run(lambda: _answer("ok")) == "ok"
        assert d.pending_background() == 0

    async def test_slow_work_goes_background_and_neither_blocks_nor_loses(self):
        """宽限期外 ⇒ **立即返回** + 后台跑完（结果不丢、只是本段不等）."""
        d = ImprintDispatcher(grace_seconds=0.05, timeout_seconds=5.0)
        done = []

        async def slow():
            await asyncio.sleep(0.3)
            done.append("finished")
            return "late"

        t0 = time.monotonic()
        out = await d.run(slow)
        elapsed = time.monotonic() - t0
        assert out is None, "转后台的这一次不交回结果（但工作仍在跑）"
        assert elapsed < 0.25, f"本段被等住了：{elapsed:.3f}s"
        assert d.pending_background() == 1

        await asyncio.sleep(0.4)
        assert done == ["finished"], "后台必须**跑完**（不是取消）"
        assert d.pending_background() == 0

    async def test_failure_degrades_silently(self, caplog):
        """失败 ⇒ 静默降级（一行 WARNING + None），**绝不抛**."""
        d = ImprintDispatcher(grace_seconds=1.0)

        async def boom():
            raise RuntimeError("刻印挂了")

        with caplog.at_level(logging.WARNING):
            assert await d.run(boom) is None
        assert "静默降级" in caplog.text and "刻印挂了" in caplog.text

    async def test_timeout_degrades_silently(self, caplog):
        """超时 ⇒ 取消 + 静默降级（后台任务不会永久挂着）."""
        d = ImprintDispatcher(grace_seconds=1.0, timeout_seconds=0.05)

        async def hang():
            await asyncio.sleep(5)

        with caplog.at_level(logging.WARNING):
            assert await d.run(hang) is None
        assert "超时" in caplog.text

    async def test_disabled_is_the_old_synchronous_path(self):
        """关掉异步 ⇒ 纯 ``await work()``：结果照旧、异常照旧上抛（接线前语义）."""
        d = ImprintDispatcher(enabled=False, grace_seconds=0.0)
        assert await d.run(lambda: _answer("sync")) == "sync"

        async def boom():
            raise RuntimeError("旧路径该抛就抛")

        with pytest.raises(RuntimeError):
            await d.run(boom)

    def test_from_profile_config_reads_switch(self):
        """按 profile 配置构造 ⇒ 开关 / 时间常数都从配置来."""
        d = ImprintDispatcher.from_profile_config({
            "memory": {"imprint": {"enabled": False, "grace_seconds": 1.5, "timeout_seconds": 9.0}},
        })
        assert (d.enabled, d.grace_seconds, d.timeout_seconds) == (False, 1.5, 9.0)

        d2 = ImprintDispatcher.from_profile_config(None)
        assert d2.enabled is True
        assert d2.grace_seconds == DEFAULT_GRACE_SECONDS


class TestBackgroundSurvivesHostLoopClose:
    """🔴 本卡修的缺陷：超宽限转后台的刻印，**宿主会话循环关停**不得把它掐掉。

    ⚠️ **契约变更（本卡）**：旧行为是「转后台 ⇒ 同时被 ``asyncio.run`` 收尾时的
    ``_cancel_all_tasks`` 当场取消 ⇒ 这一次刻印**永远不落盘**」（生产实测：近 7 天
    45 次「转后台」，45 次与「被取消」落在**同一秒**，一次都没跑完）。
    新契约：后台工作跑在进程级**常驻监督循环**上，会话循环关不关与它无关 ⇒
    **跑完 + 落盘 + 留 ``outcome=done`` 痕**。
    「被取消」留痕仍然存在，但只在**进程关停收尾**（``drain_imprint_jobs``）出现
    —— 见 :class:`TestStopDrainLeavesTrace`。
    """

    def test_background_work_outlives_the_host_loop(self, capsys):
        """宽限期后未完成 ⇒ 转后台；宿主循环关闭 ⇒ 后台**照旧跑完**（不是取消）。"""
        finished: list[str] = []
        dispatchers: list[ImprintDispatcher] = []

        async def _main():
            d = ImprintDispatcher(grace_seconds=0.01, timeout_seconds=30.0)
            dispatchers.append(d)

            async def _slow():
                await asyncio.sleep(0.3)  # 远慢于宽限期
                finished.append("finished")
                return "late"

            assert await d.run(_slow, what="outliving-imprint", ref="sess-live") is None
            assert d.pending_background() == 1, "本该转后台继续"
            # 宿主循环随后关闭 —— **不显式 cancel**，交给运行时（与生产同一条路）

        asyncio.run(_main())

        # 宿主循环已经关了：后台那一次必须自己跑完（旧实现此刻早被掐掉）
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not finished:
            time.sleep(0.05)

        out = capsys.readouterr().out
        assert finished == ["finished"], f"宿主循环一关，后台刻印就被掐掉了：{out!r}"
        assert "[outcome=done]" in out, f"跑完了却没留成功痕迹：{out!r}"
        assert "[outcome=cancelled]" not in out, f"不该被取消：{out!r}"
        assert dispatchers[0].pending_background() == 0
        assert pending_imprint_jobs() == 0


class TestStopDrainLeavesTrace:
    """进程关停收尾：窗口内跑不完 ⇒ **取消 + 留痕**（绝不静默丢弃）。"""

    def test_drain_cancels_residual_and_leaves_a_locating_trace(self, capsys):
        """关停收尾有界窗口：跑不完 ⇒ 取消 + ``outcome=cancelled`` + ``ref``（可补跑）。"""
        async def _main():
            d = ImprintDispatcher(grace_seconds=0.01, timeout_seconds=30.0)

            async def _never():
                await asyncio.sleep(30)  # 窗口内跑不完

            assert await d.run(_never, what="cancelled-imprint", ref="sess-x") is None

        asyncio.run(_main())
        residual = drain_imprint_jobs(0.05)  # 有界窗口 0.05s ⇒ 必然跑不完
        out = capsys.readouterr().out
        assert residual >= 1, f"窗口内跑不完应报残余：{out!r}"
        assert "cancelled-imprint" in out and "被取消" in out, f"取消没留痕：{out!r}"
        assert "[outcome=cancelled]" in out, out
        assert "sess-x" in out, "丢失留痕必须能定位到是哪一次（否则无从补跑）"

    def test_cancel_trace_is_not_mistaken_for_success(self, capsys):
        """取消留痕不得冒充成功：那一行里没有「完成 / 静默降级」字样。"""
        async def _main():
            d = ImprintDispatcher(grace_seconds=0.01, timeout_seconds=30.0)

            async def _slow():
                await asyncio.sleep(30)

            await d.run(_slow, what="cancelled-imprint")

        asyncio.run(_main())
        drain_imprint_jobs(0.05)

        trace = "\n".join(
            ln for ln in capsys.readouterr().out.splitlines() if "被取消" in ln
        )
        assert trace, "取消那一行没有打出来"
        assert "[outcome=cancelled]" in trace
        assert "⇒ 静默降级" not in trace and "失败 ⇒" not in trace, trace
        assert "[outcome=done]" not in trace and "完成 · done" not in trace, trace


class TestFourOutcomesAreDistinguishable:
    """判据 2：日志能区分四种结局 —— 完成（含条数）/ 取消 / 失败降级 / 超时.

    ``[outcome=…]`` 是**稳定标签**：只认中文词查不准 —— ``grep 完成`` 会命中
    「未在宽限期 0.25s 内**完成**」这句里的词（假阳性，实测 122 条）。
    """

    async def test_all_four_tags_appear_and_do_not_impersonate_each_other(self, capsys):
        d = ImprintDispatcher(grace_seconds=1.0, timeout_seconds=0.05)
        d_slow = ImprintDispatcher(grace_seconds=0.01, timeout_seconds=30.0)

        async def _ok():
            return "summary"

        async def _boom():
            raise RuntimeError("刻印挂了")

        async def _hang():
            await asyncio.sleep(5)

        async def _never():
            await asyncio.sleep(30)

        assert await d.run(
            _ok, what="four-done", outcome=lambda r: "沉淀 2 条 / 重复 1 条 · 落盘 /x/memory.db"
        ) == "summary"
        assert await d.run(_boom, what="four-failed") is None
        assert await d.run(_hang, what="four-timeout") is None
        assert await d_slow.run(_never, what="four-cancelled") is None
        assert drain_imprint_jobs(0.05) >= 1  # 关停收尾 ⇒ 取消残余

        out = capsys.readouterr().out

        def _tagged(name: str) -> str:
            hits = [ln for ln in out.splitlines() if f"{name}:" in ln and "[outcome=" in ln]
            assert len(hits) == 1, f"{name} 的结局行应恰好一行：{hits!r}"
            return hits[0]

        done, failed, timeout, cancelled = (
            _tagged("four-done"), _tagged("four-failed"),
            _tagged("four-timeout"), _tagged("four-cancelled"),
        )
        assert "[outcome=done]" in done and "完成 · done" in done
        # 完成行必须带**产出条数 + 落盘位置**（否则修没修好下次还是看不出）
        assert "沉淀 2 条" in done and "重复 1 条" in done and "落盘 /x/memory.db" in done
        assert "[outcome=failed]" in failed and "未产出" in failed and "RuntimeError" in failed
        assert "[outcome=timeout]" in timeout and "未产出" in timeout
        assert "[outcome=cancelled]" in cancelled and "未产出" in cancelled
        # 四行互不冒充：每行只带自己那一个 outcome 标签
        for line, tag in (
            (done, "done"), (failed, "failed"),
            (timeout, "timeout"), (cancelled, "cancelled"),
        ):
            assert line.count("[outcome=") == 1, line
            assert f"[outcome={tag}]" in line, line

    async def test_done_trace_is_emitted_even_without_counts(self, capsys):
        """成功但没给描述器 ⇒ 仍要留 ``outcome=done``（不许因为「没数据」就不留痕）。"""
        d = ImprintDispatcher(grace_seconds=1.0)

        async def _ok():
            return None

        assert await d.run(_ok, what="done-no-counts") is None
        line = next(
            ln for ln in capsys.readouterr().out.splitlines() if "done-no-counts:" in ln
        )
        assert "[outcome=done]" in line and "无（该轮无沉淀" in line, line


class TestSuccessTraceIsWiredThroughThePipeline:
    """接线侧：真管线跑一次 ⇒ ``outcome=done`` 那行带**条数 + 落盘位置 + 会话 ref**。"""

    async def test_pipeline_done_trace_carries_counts_store_and_ref(self, capsys):
        adapter = _SpyFeishuAdapter()
        core = _core(
            adapter,
            memory_gate=_gate_stub(stored=2, duplicates=1, filtered=3),
            imprint_dispatcher=ImprintDispatcher(grace_seconds=1.0),
        )
        _pipeline_stubs(core)
        await core._run_processing_pipeline(_msg(), _user())

        done = [
            ln for ln in capsys.readouterr().out.splitlines() if "[outcome=done]" in ln
        ]
        assert len(done) == 1, done
        assert "沉淀 2 条" in done[0] and "重复 1 条" in done[0] and "过滤 3 条" in done[0]
        assert "落盘 " in done[0], done[0]
        assert "ref=sess-1" in done[0], done[0]

    async def test_pipeline_background_handoff_carries_ref(self, capsys):
        """转后台那一行也要带 ``ref``（会话 id）—— 丢失时据此补跑。"""
        adapter = _SpyFeishuAdapter()
        core = _core(
            adapter,
            memory_gate=_gate_stub(delay=0.4),
            imprint_dispatcher=ImprintDispatcher(grace_seconds=0.05, timeout_seconds=5.0),
        )
        _pipeline_stubs(core)
        await core._run_processing_pipeline(_msg(), _user())

        handoff = [
            ln for ln in capsys.readouterr().out.splitlines() if "[phase=handoff]" in ln
        ]
        assert len(handoff) == 1, handoff
        assert "转后台继续" in handoff[0] and "ref=sess-1" in handoff[0], handoff[0]
        await asyncio.sleep(0.6)  # 后台那一次跑完（免得跨用例残留）



class TestDegradationLeavesTrace:
    """失败 / 超时（静默降级）同样要有一行人看得到的痕迹。"""

    async def test_timeout_leaves_a_visible_trace(self, capsys):
        d = ImprintDispatcher(grace_seconds=1.0, timeout_seconds=0.05)

        async def hang():
            await asyncio.sleep(5)

        assert await d.run(hang, what="slow-timeout") is None
        out = capsys.readouterr().out
        assert "slow-timeout" in out and "超时" in out and "未产出" in out, out

    async def test_failure_leaves_a_visible_trace(self, capsys):
        d = ImprintDispatcher(grace_seconds=1.0)

        async def boom():
            raise RuntimeError("刻印挂了")

        assert await d.run(boom, what="broken-imprint") is None
        out = capsys.readouterr().out
        assert "broken-imprint" in out and "失败" in out, out
        assert "RuntimeError" in out and "刻印挂了" in out, out


# ══════════════════════════════════════════════════════════════════════
# 管线级：两出口隔离 / 只产候选 / 会话不被阻塞
# ══════════════════════════════════════════════════════════════════════


class _SpyFeishuAdapter(PlatformAdapter):
    """最小适配器：platform_name=feishu，把每次投递记下来。"""

    def __init__(self):
        self.sends: list[tuple[str, str, str]] = []

    async def verify_request(self, raw: dict) -> bool:
        return True

    async def extract_message(self, raw: dict) -> InboundMessage:  # pragma: no cover
        raise NotImplementedError

    async def extract_user(self, raw: dict) -> PlatformUser:  # pragma: no cover
        raise NotImplementedError

    async def send_message(self, target: str, content: str, msg_type: str = "text") -> SendResult:
        self.sends.append((target, content, msg_type))
        return SendResult(success=True, message_id="om_stub")

    async def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        return SendResult(success=True)

    def platform_name(self) -> str:
        return "feishu"


def _answer(value: str):
    async def _inner():
        return value

    return _inner()


def _msg(content: str = "hi") -> InboundMessage:
    return InboundMessage(
        platform="feishu",
        message_id="m1",
        user_id="u1",
        chat_id=FEISHU_CHAT,
        chat_type="direct",
        content=content,
        raw_payload={"type": "chat"},
    )


def _user() -> PlatformUser:
    return PlatformUser(user_id="u1", display_name="u1", platform="feishu", raw={})


def _core(adapter, *, session_manager=None, memory_gate=None, **extra) -> GatewayCore:
    router = MagicMock()

    async def _route(_msg):
        return ["agent-a"]

    router.route = _route
    return GatewayCore(
        adapter=adapter,
        router=router,
        delivery=DeliveryEngine(),
        session_manager=session_manager or MagicMock(),
        context_assembler=MagicMock(),
        markdown_compat=MarkdownCompat(),
        status_reporter=MagicMock(),
        memory_gate=memory_gate,
        **extra,
    )


def _pipeline_stubs(core, *, load_messages_calls=None) -> MagicMock:
    """只桩掉 Agent 推理与 DB；刻印 / 出厂路径**保持真跑**."""
    sm = MagicMock()
    sm.get_or_create.return_value = "sess-1"
    sm.get_session_profile_id.return_value = "agent-a"
    msgs = [
        {"role": "user", "content": "改完代码先跑测试再提交"},
        {"role": "assistant", "content": "好，我跑一遍"},
    ]
    sm.load_messages.side_effect = (
        (lambda *a, **kw: (load_messages_calls.append(1), msgs)[1])
        if load_messages_calls is not None
        else (lambda *a, **kw: msgs)
    )
    sm.maybe_end.return_value = False
    core.session_manager = sm
    core._wake_avatar_incarnation = lambda *a, **kw: None
    core._deliver_avatar_incarnation = lambda *a, **kw: None

    async def _per_profile(*a, **kw):
        return {"profile": "agent-a", "session_id": "sess-1", "response": RESPONSE, "warnings": []}

    core._process_for_profile = _per_profile
    return sm


def _gate_stub(*, stored=2, duplicates=1, filtered=0, delay=0.0, boom=False):
    """记忆闸门替身（出口 A）——记下调用，可选慢 / 可选炸."""
    gate = MagicMock()
    calls: list[float] = []

    async def _extract(**kw):
        calls.append(time.monotonic())
        if delay:
            await asyncio.sleep(delay)
        if boom:
            raise RuntimeError("闸门炸了（出口 A 自己兜）")
        return SimpleNamespace(
            stored=stored,
            duplicates=duplicates,
            filtered=filtered,
            candidates=[SimpleNamespace(predicate="p", object="o")],
        )

    gate.extract = _extract
    gate.calls = calls
    return gate


class _ExitBSpy:
    """出口 B 替身：可记调用 / 可炸."""

    def __init__(self, *, boom=False):
        self.boom = boom
        self.calls = 0

    async def record_from_session(self, messages, **kw):
        self.calls += 1
        if self.boom:
            raise RuntimeError("出口 B 炸了")
        return 1


class TestTwoExitsAreIndependent:

    async def test_exit_b_failure_leaves_exit_a_intact(self, caplog):
        """🔴 判据 1：模拟出口 B 失败 ⇒ 出口 A 仍正常落库（回执照发）."""
        adapter = _SpyFeishuAdapter()
        gate = _gate_stub(stored=2, duplicates=1)
        exit_b = _ExitBSpy(boom=True)
        core = _core(adapter, memory_gate=gate, skill_candidates=exit_b)
        _pipeline_stubs(core)

        with caplog.at_level(logging.WARNING):
            results = await core._run_processing_pipeline(_msg(), _user())

        assert len(results) == 1
        assert gate.calls, "出口 A 没跑 —— 被出口 B 拖死了"
        assert exit_b.calls == 1
        # 出口 A 的回执照发（记忆是资产）
        assert any("记住 2 条" in c for _t, c, _m in adapter.sends)
        assert "exit A unaffected" in caplog.text

    async def test_reads_the_session_exactly_once_for_both_exits(self):
        """「一次读会话 ⇒ 两个出口」：``load_messages`` 只调一次."""
        adapter = _SpyFeishuAdapter()
        calls: list[int] = []
        core = _core(adapter, memory_gate=_gate_stub(), skill_candidates=_ExitBSpy())
        _pipeline_stubs(core, load_messages_calls=calls)

        await core._run_processing_pipeline(_msg(), _user())
        assert len(calls) == 1, f"会话被读了 {len(calls)} 次 —— 两个出口应共用同一份"

    async def test_candidates_are_queued_but_no_skill_is_created(self, tmp_path, monkeypatch):
        """🔴 判据 2：刻印**只产候选** —— 进候选队列，**不建技能**."""
        # 若出口 B 敢去建技能，这里立刻炸（结构性保证，不是口头保证）
        def _forbidden(*a, **kw):  # pragma: no cover - 只有在违规时才会被执行
            raise AssertionError("出口 B 直接建技能了 —— 违反「候选 ≠ 技能」")

        monkeypatch.setattr(SAC, "SkillAutoCreator", _forbidden)

        async def fake_llm(messages, system=None, tools=None):
            return (
                "verify-before-commit | 提交前先验证 | 改完代码、准备提交前 | 0.9\n"
                "说不准的做法 | 无 | 无 | 0.2"
            )

        workdir = tmp_path / "work"
        workdir.mkdir()
        queue = SkillCandidateQueue(workdir / "mem.db", llm_callable=fake_llm)

        adapter = _SpyFeishuAdapter()
        core = _core(adapter, memory_gate=_gate_stub(), skill_candidates=queue)
        _pipeline_stubs(core)
        await core._run_processing_pipeline(_msg(), _user())

        # ⚠️ 契约变更（profile 作用域）：stats()/pending() 必须显式给 profile_id
        # （未传返回空 / 全 0，绝不返回全员聚合 —— issue #89 的隔离边界）
        assert queue.stats(profile_id="agent-a")["pending"] == 1, "候选没进队列"
        rows = queue.pending(profile_id="agent-a")
        assert rows[0].pattern == "verify-before-commit"

        # 磁盘证据：只多了候选库，**没有任何技能文档**
        touched = sorted(p.name for p in workdir.iterdir())
        assert touched == ["mem.db"], f"刻印期间多写了文件：{touched}"
        assert not list(workdir.rglob("*.md")), "候选阶段不该产出技能文档"

    async def test_source_never_calls_the_skill_generator(self):
        """源码级：出口 B 不引用技能生成器 / 不写文件（治「以后有人顺手接上」）."""
        src = Path(
            Path(__file__).resolve().parents[1]
            / "src" / "shepherd" / "learning" / "skill_candidates.py"
        ).read_text(encoding="utf-8")
        tree = ast.parse(src)

        # ① 不 import 技能生成器（注释 / 文档串里提到名字不算）
        imported = {
            alias.name
            for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
            for alias in node.names
        } | {
            alias.name
            for node in ast.walk(tree) if isinstance(node, ast.Import)
            for alias in node.names
        }
        assert not [m for m in imported if "skill_autocreator" in m], imported
        assert not [m for m in imported if m == "skill_creator"]

        # ② 不出现生成器的名字（Name / Attribute 级引用；文档串是 Constant，不算）
        names = {
            n.id for n in ast.walk(tree) if isinstance(n, ast.Name)
        } | {
            n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
        }
        for forbidden in ("SkillAutoCreator", "SkillCreator", "generate_skill"):
            assert forbidden not in names, f"出口 B 引用了 {forbidden}"

        # ③ 不直接写文件（候选只入队）
        assert not [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "open"
        ], "候选队列不该直接写文件"


class TestSessionNeverBlocked:

    async def test_slow_imprint_does_not_block_the_session(self, capsys):
        """🔴 判据 3：刻印慢 ⇒ 会话**正常完成**（不等它）."""
        adapter = _SpyFeishuAdapter()
        gate = _gate_stub(delay=0.6)
        core = _core(
            adapter,
            memory_gate=gate,
            imprint_dispatcher=ImprintDispatcher(grace_seconds=0.05, timeout_seconds=5.0),
        )
        _pipeline_stubs(core)

        t0 = time.monotonic()
        results = await core._run_processing_pipeline(_msg(), _user())
        elapsed = time.monotonic() - t0

        assert len(results) == 1, "会话没跑完"
        assert elapsed < 0.5, f"会话被刻印拖住：{elapsed:.3f}s（刻印要 0.6s）"
        assert "转后台继续" in capsys.readouterr().out

        await asyncio.sleep(0.8)
        assert gate.calls, "后台那一次刻印必须跑完（不是丢了）"

    async def test_imprint_failure_does_not_break_the_session(self, caplog):
        """🔴 判据 4：刻印失败 ⇒ 会话**照常完成**（有日志，不中断）."""
        adapter = _SpyFeishuAdapter()
        gate = _gate_stub(boom=True)
        core = _core(
            adapter,
            memory_gate=gate,
            imprint_dispatcher=ImprintDispatcher(grace_seconds=1.0),
        )
        _pipeline_stubs(core)

        with caplog.at_level(logging.WARNING):
            results = await core._run_processing_pipeline(_msg(), _user())

        assert len(results) == 1, "刻印失败把会话也带崩了"
        assert gate.calls
        assert "MemoryGate.extract failed" in caplog.text
        # 失败 ⇒ 没有「记住 N 条」回执（不谎报）
        assert not any("记住" in c for _t, c, _m in adapter.sends)

    async def test_queued_feedback_still_arrives_when_it_ran_in_background(self):
        """转后台的刻印**照样**把回执投出去（只是晚一点）."""
        adapter = _SpyFeishuAdapter()
        core = _core(
            adapter,
            memory_gate=_gate_stub(delay=0.4),
            imprint_dispatcher=ImprintDispatcher(grace_seconds=0.05, timeout_seconds=5.0),
        )
        _pipeline_stubs(core)
        await core._run_processing_pipeline(_msg(), _user())
        assert not any("记住" in c for _t, c, _m in adapter.sends), "本该转后台，却同步投了回执"

        await asyncio.sleep(0.7)
        assert any("记住 2 条" in c for _t, c, _m in adapter.sends), "后台跑完没投回执"


class TestNoRegressionOnWiring:

    async def test_default_wiring_is_unchanged(self):
        """判据 6：不接线派发器 / 出口 B ⇒ 与接线前**逐字一致**（同步 + 同回执）."""
        adapter = _SpyFeishuAdapter()
        core = _core(adapter, memory_gate=_gate_stub(stored=3, duplicates=0))
        _pipeline_stubs(core)
        await core._run_processing_pipeline(_msg(), _user())

        body = "\n".join(c for _t, c, _m in adapter.sends)
        assert "💾 记住 3 条 · Stored 3" in body
        assert "  • p → o" in body
        assert "🔄" not in body, "去重 0 条时不该出现重复行（逐字不变）"

    async def test_disabled_dispatcher_falls_back_to_synchronous(self):
        """关掉异步化 ⇒ 会话路径同步等待（回执同刻到达）."""
        adapter = _SpyFeishuAdapter()
        core = _core(
            adapter,
            memory_gate=_gate_stub(delay=0.2),
            imprint_dispatcher=ImprintDispatcher(enabled=False),
        )
        _pipeline_stubs(core)
        await core._run_processing_pipeline(_msg(), _user())
        assert any("记住 2 条" in c for _t, c, _m in adapter.sends), "同步路径丢了回执"

    async def test_disabled_exit_b_only_produces_exit_a(self):
        """出口 B 关掉（``skill_candidates=None``）⇒ 出口 A 逐字不变."""
        adapter = _SpyFeishuAdapter()
        gate = _gate_stub(stored=1, duplicates=1)
        core = _core(adapter, memory_gate=gate)
        _pipeline_stubs(core)
        await core._run_processing_pipeline(_msg(), _user())
        body = "\n".join(c for _t, c, _m in adapter.sends)
        assert "💾 记住 1 条 · Stored 1" in body and "🔄 重复 1 · Duplicates 1" in body


# ══════════════════════════════════════════════════════════════════════
# issue #108 · A2A 回合默认不刻印（含出口 B）＋ 无 memory-gate 回执
# ══════════════════════════════════════════════════════════════════════


def _flute_msg(content: str = "子 Agent 摘要：已完成第 3 步") -> InboundMessage:
    """牧笛（Flute）入站 —— 对端是另一个智能体（A2A 角度）."""
    return InboundMessage(
        platform="flute",
        message_id="flute-m1",
        user_id="shepherd:peer",
        chat_id="flute:dm:shepherd:peer:shepherd:agent-a",
        chat_type="dm",
        content=content,
        raw_payload={"type": "chat"},
    )


def _agent_origin_msg() -> InboundMessage:
    """origin 命中 A2A 角度（``flute:`` 前缀）但平台写着飞书 —— 仍按 A2A 处理."""
    return InboundMessage(
        platform="feishu",
        message_id="m-origin",
        user_id="u1",
        chat_id=FEISHU_CHAT,
        chat_type="direct",
        content="peer request",
        raw_payload={"type": "chat", "origin": "flute:shepherd:peer"},
    )


class TestA2AImprintGate:
    """同一 profile 下：Flute A2A 回合 0 memories / 0 skill candidates / 无反馈."""

    async def test_flute_a2a_turn_writes_nothing_and_emits_no_feedback(self, capsys):
        adapter = _SpyFeishuAdapter()
        gate = _gate_stub(stored=2, duplicates=0)
        exit_b = _ExitBSpy()
        core = _core(adapter, memory_gate=gate, skill_candidates=exit_b)
        _pipeline_stubs(core)

        results = await core._run_processing_pipeline(_flute_msg(), _user())

        assert len(results) == 1, "会话本身照常完成"
        assert gate.calls == [], "A2A 回合不得跑记忆闸门（出口 A）"
        assert exit_b.calls == 0, "A2A 回合不得产技能候选（出口 B）"
        assert not any("记住" in c for _t, c, _m in adapter.sends), "A2A 回合不得发 memory-gate 回执"
        assert "[imprint] skipped — A2A angle" in capsys.readouterr().out

    async def test_agent_origin_turn_is_gated_too(self, capsys):
        """``_inbound_is_a2a`` 的另一支：origin 命中 agent 角度（非 flute chat）."""
        adapter = _SpyFeishuAdapter()
        gate = _gate_stub(stored=1, duplicates=0)
        exit_b = _ExitBSpy()
        core = _core(adapter, memory_gate=gate, skill_candidates=exit_b)
        _pipeline_stubs(core)

        await core._run_processing_pipeline(_agent_origin_msg(), _user())

        assert gate.calls == []
        assert exit_b.calls == 0
        assert not any("记住" in c for _t, c, _m in adapter.sends)
        assert "[imprint] skipped — A2A angle" in capsys.readouterr().out

    async def test_human_feishu_turn_is_unchanged(self, capsys):
        """对偶：飞书人类回合照旧刻印（出口 A + 出口 B + 回执）—— 闸门不误伤."""
        adapter = _SpyFeishuAdapter()
        gate = _gate_stub(stored=2, duplicates=1)
        exit_b = _ExitBSpy()
        core = _core(adapter, memory_gate=gate, skill_candidates=exit_b)
        _pipeline_stubs(core)

        await core._run_processing_pipeline(_msg(), _user())

        assert gate.calls, "人类回合的出口 A 必须照跑"
        assert exit_b.calls == 1, "人类回合的出口 B 必须照跑"
        body = "\n".join(c for _t, c, _m in adapter.sends)
        assert "💾 记住 2 条 · Stored 2" in body
        assert "[imprint] skipped" not in capsys.readouterr().out

    async def test_on_a2a_on_restores_old_behaviour(self, tmp_path, monkeypatch):
        """``memory.imprint.on_a2a: true`` ⇒ A2A 回合恢复刻印（开关有效）."""
        home = tmp_path / "home"
        (home / "profiles" / "agent-a").mkdir(parents=True)
        (home / "shared.yaml").write_text(
            yaml.safe_dump({"memory": {"imprint": {"on_a2a": True}}}), encoding="utf-8"
        )
        monkeypatch.setenv("SHEPHERD_HOME", str(home))

        adapter = _SpyFeishuAdapter()
        gate = _gate_stub(stored=2, duplicates=0)
        exit_b = _ExitBSpy()
        core = _core(adapter, memory_gate=gate, skill_candidates=exit_b)
        _pipeline_stubs(core)

        await core._run_processing_pipeline(_flute_msg(), _user())

        assert gate.calls, "on_a2a=on ⇒ 出口 A 照跑（旧行为恢复）"
        assert exit_b.calls == 1, "on_a2a=on ⇒ 出口 B 照跑（旧行为恢复）"


# ══════════════════════════════════════════════════════════════════════
# 判据 5 · 抽取可换小模型（默认不变）
# ══════════════════════════════════════════════════════════════════════


def _gate_llm_from_source(model: str):
    """从 ``run_feishu.py`` 源码里取 ``_gate_llm``（模块级重依赖，不能 import）."""
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    fn = next(
        n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_gate_llm"
    )
    calls: list[dict] = []

    class _FakeLLM:
        async def chat(self, messages, system=None, tools=None, model=None):
            calls.append({"system": system, "tools": tools, "model": model})
            return {"content": "ok"}

    ns = {"_llm": _FakeLLM(), "_gate_model": model}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<rf:_gate_llm>", "exec"), ns)
    return ns["_gate_llm"], calls


class TestExtractionModelIsSwappable:

    async def test_default_does_not_pass_a_model(self):
        """默认（空串）⇒ 调用形状与接线前**逐字一致**（不多传参数）."""
        fn, calls = _gate_llm_from_source("")
        await fn([{"role": "user", "content": "x"}], system="s")
        assert calls == [{"system": "s", "tools": None, "model": None}], "默认不该改写调用"

    async def test_configured_model_is_passed_through(self):
        """配了 ``memory.imprint.model`` ⇒ 抽取走那个（更便宜的）模型."""
        fn, calls = _gate_llm_from_source("cheap-model")
        await fn([{"role": "user", "content": "x"}], system="s")
        assert calls[0]["model"] == "cheap-model"

    def test_wiring_reads_the_declared_config_path(self):
        """接线读的是 ``memory.imprint``（与出口 B / 时间常数同一块配置）."""
        src = RUN_FEISHU.read_text(encoding="utf-8")
        assert 'block = ((config or {}).get("memory")' not in src  # 反例：不要各处自读
        assert "_imprint_settings = imprint_config(_profile_config)" in src
        assert '_gate_model = _imprint_settings["model"]' in src
        assert "ImprintDispatcher.from_profile_config(_profile_config)" in src


def _drain_fn_from_source(drain_impl):
    """从 ``run_feishu.py`` 源码里取 ``_drain_imprint_on_stop``（模块级重依赖，不能 import）.

    只替掉 ``drain_imprint_jobs`` 这一个外部依赖：结论来自**线上那几行**，
    而不是测试里重写的逻辑（循环论证是这类验证最常见的失效模式）。
    """
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    wanted = ("_drain_imprint_on_stop",)
    picked = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    assert [n.name for n in picked] == list(wanted), [n.name for n in picked]
    ns: dict = {"drain_imprint_jobs": drain_impl}
    exec(compile(ast.Module(body=picked, type_ignores=[]), "<rf:_drain>", "exec"), ns)
    return ns["_drain_imprint_on_stop"]


class TestShutdownDrainsBackgroundImprint:
    """关停接线：后台刻印跑在**常驻循环**上 ⇒ 进程关停是它唯一可能被掐掉的时刻.

    所以 ``_shutdown_handler`` 必须收尾一次（有界窗口 ⇒ 落盘 / 留痕），
    且这个收尾**绝不许挡住退出**（失败只打印）。
    """

    def test_shutdown_handler_calls_the_drain(self):
        tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
        fn = next(
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_shutdown_handler"
        )
        calls = [
            n for n in ast.walk(fn)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "_drain_imprint_on_stop"
        ]
        assert calls, "关停必须收尾一次后台刻印（否则它是唯一会被静默掐掉的那个）"

    def test_drain_passes_a_bounded_window_and_reports_residual(self, capsys):
        seen: dict = {}

        def _fake(seconds):
            seen["seconds"] = seconds
            return 2

        fn = _drain_fn_from_source(_fake)
        fn(1.5)
        out = capsys.readouterr().out
        assert seen == {"seconds": 1.5}, "得给一个**有界**窗口，别无限期拖住退出"
        assert "2 次刻印未在" in out and "可据此补跑" in out, out

    def test_drain_is_silent_when_nothing_is_in_flight(self, capsys):
        fn = _drain_fn_from_source(lambda seconds: 0)
        fn()
        out = capsys.readouterr().out
        assert "未在" not in out, f"无残余不该刷屏：{out!r}"

    def test_drain_failure_never_blocks_the_exit(self, capsys):
        def _boom(seconds):
            raise RuntimeError("drain 崩了")

        fn = _drain_fn_from_source(_boom)
        fn()          # 不许抛：收尾失败也要让进程走
        out = capsys.readouterr().out
        assert "关停收尾失败" in out and "RuntimeError" in out, out
