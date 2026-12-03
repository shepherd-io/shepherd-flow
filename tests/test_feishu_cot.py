"""📡 飞书工具输出「原生 CoT」显示模式 · 验收单测 · Native CoT display mode.

设计真源：``docs/design/ack-and-status.md`` §2.13；
开发任务书：``design-飞书CoT与审批卡-开发任务书-v1.0.md`` §二。

验收矩阵（任务书「验收」1–8 逐条对应，见各 class 的 docstring）：

1. ``mode=txt`` 零回归、**无 CoT 请求**
2. ``mode=cot`` 私聊：N 个工具 ⇒ **1 条 CoT**，事件顺序正确，最终回复不受影响
3. ``mode=cot`` 群大厅：CoT 出现（``show_tool_progress=false`` 也出现），心跳静默
4. ``mode=cot`` ＋ 话题锚点：**零工具消息**（无 CoT、无文本组、无心跳）
5. 创建失败：私聊回落文本组、群聊静默、日志有原因
6. 收尾三路（正常 / 异常 / 空闲）关闭，客户端不再 Working
7. 隐私：无原始参数、无 REASONING_*、私聊预览 ≤1500、群聊无结果预览
8. ``call_id`` 透传（``core/loop.py`` 把 ``tc["id"]`` 交给 ``tool_called/tool_done``）

⚠️ 全部走**假适配器**（记录调用，不联网）；真实租户 smoke 在网关侧另做
（需要用户配合发一条消息），本文件只钉代码契约。
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
import yaml

from shepherd import config_loader
from shepherd.gateway import card_topic, group_topic
from shepherd.gateway import feishu_cot as fc
from shepherd.gateway.status import FeishuStatusReporter

# ══════════════════════════════════════════════════════════════════════
# 测试替身 · Test doubles
# ══════════════════════════════════════════════════════════════════════

class FakeCotAdapter:
    """假的飞书适配器：记录 CoT 三类调用 + 文本/编辑调用（不联网）."""

    def __init__(
        self,
        *,
        create_ok: bool = True,
        write_ok: bool = True,
        complete_ok: bool = True,
        edit_ok: bool = True,
    ):
        self.create_ok = create_ok
        self.write_ok = write_ok
        self.complete_ok = complete_ok
        self.edit_ok = edit_ok
        self.created: list[str] = []
        self.writes: list[tuple[str, list[dict]]] = []
        self.completes: list[tuple[str, str, str]] = []
        self.texts: list[tuple[str, str]] = []
        self.edits: list[tuple[str, str]] = []
        self.last_cot_error = ""
        self._seq = 0

    # ── CoT 三接口（同步版；状态层只用同步版）──
    def cot_create_sync(self, chat_id: str, *, origin_message_id: str = ""):
        self.created.append(chat_id)
        if not self.create_ok:
            self.last_cot_error = "code=230001 msg=no permission"
            return None
        self._seq += 1
        return {"cot_id": f"cot_{self._seq}", "message_id": f"om_cot_{self._seq}"}

    def cot_write_sync(self, cot_id: str, message_id: str, events: list[dict]) -> bool:
        self.writes.append((cot_id, list(events)))
        if not self.write_ok:
            self.last_cot_error = "code=10001 msg=invalid"
        return self.write_ok

    def cot_complete_sync(self, cot_id: str, message_id: str, *, reason: str = "done") -> bool:
        self.completes.append((cot_id, message_id, reason))
        if not self.complete_ok:
            self.last_cot_error = "code=230002 msg=completed"
        return self.complete_ok

    # ── 文本 / 编辑（txt 回落路径要用）──
    def send_text_sync(self, chat_id: str, text: str, form: str = "text"):
        self.texts.append((chat_id, text))
        return SimpleNamespace(message_id=f"om_text_{len(self.texts)}", success=True)

    def edit_message(self, message_id: str, content: str, *, msg_type: str = "text") -> bool:
        self.edits.append((message_id, content))
        return self.edit_ok

    # ── 断言助手 ──
    def events(self) -> list[dict]:
        """按写入顺序摊平的全部事件 · Flattened events in write order."""
        return [event for _cot, batch in self.writes for event in batch]

    def event_types(self) -> list[str]:
        return [event["event_type"] for event in self.events()]

    def payloads(self, event_type: str) -> list[dict]:
        return [
            json.loads(event["content"])
            for event in self.events()
            if event["event_type"] == event_type
        ]


# ══════════════════════════════════════════════════════════════════════
# fixtures
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def clean_cot_state(tmp_path):
    """每个用例：干净的气泡登记表 + 临时运行时文件（**不碰生产实例**）."""
    fc.set_state_path(str(tmp_path / "feishu-cot-open.json"))
    fc.reset()
    group_topic.reset()
    card_topic.clear()
    yield
    fc.reset()
    fc.set_state_path("")
    group_topic.reset()
    card_topic.clear()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """临时配置根（实例层 = ``shared.yaml``，Profile 层 = ``profiles/<id>/profile.yaml``）."""
    root = tmp_path / "home"
    (root / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(root))
    return root


def set_mode(home, value, *, agent: str = "") -> None:
    """写配置：``agent`` 为空 ⇒ 实例层；否则 Profile 层（灰度）."""
    target = (
        home / "profiles" / agent / "profile.yaml"
        if agent
        else home / "shared.yaml"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", encoding="utf-8") as fh:
        yaml.safe_dump(
            {"gateway": {"feishu": {"tool_display": {"mode": value}}}},
            fh,
            allow_unicode=True,
        )


def reporter(adapter, *, chat_id: str = "oc_dm", agent: str = "") -> FeishuStatusReporter:
    rep = FeishuStatusReporter("zh", adapter=adapter, chat_id=chat_id)
    rep.agent = agent
    return rep


# ══════════════════════════════════════════════════════════════════════
# 0 · 开关本身 · The toggle (单一真源 / 现读 / 灰度 / 非法值)
# ══════════════════════════════════════════════════════════════════════

class TestModeToggle:

    def test_default_is_cot_and_declared_in_default_config(self, home):
        """默认值写在 ``DEFAULT_CONFIG``（单一真源），2026-12-03 起默认 = ``cot``."""
        assert config_loader.DEFAULT_CONFIG["gateway"]["feishu"]["tool_display"]["mode"] == "cot"
        assert fc.mode() == "cot"
        assert fc.is_cot_mode() is True

    def test_reads_config_layers_without_cache(self, home):
        """改配置 ⇒ 立刻查得到（不缓存）；Profile 层可覆盖实例层（灰度）."""
        set_mode(home, "cot")
        assert fc.mode() == "cot"
        set_mode(home, "txt")
        assert fc.mode() == "txt"

        set_mode(home, "cot", agent="profile-a")
        assert fc.mode("profile-a") == "cot"
        assert fc.mode("profile-b") == "txt", "别的本体不受影响（实例层 txt 仍生效）"

    def test_invalid_value_falls_back_to_txt_with_log(self, home, capsys):
        """非法取值 ⇒ 按 ``txt``（不改现有可见行为）+ 一行可发现的提示."""
        set_mode(home, "coT-ish")
        assert fc.mode() == "txt"
        assert "tool_display.mode" in capsys.readouterr().out

    def test_only_two_modes_exist(self):
        """**一个开关、两种模式** —— 不存在群级开关 / on-off 开关."""
        assert fc.MODES == ("txt", "cot")


# ══════════════════════════════════════════════════════════════════════
# 1 · mode=txt 零回归 · Zero regression
# ══════════════════════════════════════════════════════════════════════

class TestTxtModeZeroRegression:
    """``txt`` 走**原路**：私聊文本工具组、群聊门禁、审批 force 行、无 CoT 请求."""

    @pytest.fixture(autouse=True)
    def _pin_txt(self, home):
        """本类验证的是 ``txt`` 路径本身 —— 显式钉住，不依赖默认值（默认已切 ``cot``）."""
        set_mode(home, "txt")

    def test_private_chat_uses_text_tool_group_and_no_cot(self, home):
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("read_file", {"path": "a.py"}, call_id="t1")
        rep.tool_done("read_file", {"path": "a.py"}, result="ok", call_id="t1")

        assert adapter.created == [] and adapter.writes == [] and adapter.completes == []
        assert len(adapter.texts) == 1, "txt 私聊：一次工具调用 ⇒ 一条工具组消息"
        assert "a.py" in adapter.texts[0][1]

    def test_group_chat_is_gated_by_show_tool_progress(self, home):
        """群聊工具进度默认**静默**（``show_tool_progress=false``）."""
        group_topic.note_group_chat("oc_group")
        adapter = FakeCotAdapter()
        rep = reporter(adapter, chat_id="oc_group")
        rep.tool_called("read_file", {"path": "a.py"}, call_id="t1")

        assert adapter.created == []
        assert adapter.texts == []

    def test_approval_force_line_still_sent(self, home):
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("story_delete", {"story_id": "s1"}, force=True, call_id="t9")
        assert len(adapter.texts) == 1
        assert adapter.created == []


# ══════════════════════════════════════════════════════════════════════
# 2 · mode=cot 私聊 · N tools ⇒ 1 CoT
# ══════════════════════════════════════════════════════════════════════

class TestCotPrivateChat:

    def _run_two_tools(self, adapter, rep):
        rep.tool_called("read_file", {"path": "a.py"}, call_id="t1")
        rep.tool_done("read_file", {"path": "a.py"}, result="line1\nline2", call_id="t1")
        rep.tool_called("search_files", {"pattern": "x"}, call_id="t2")
        rep.tool_done("search_files", {"pattern": "x"}, result="found", call_id="t2")

    def test_n_tools_become_one_cot_with_ordered_events(self, home):
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter, chat_id="oc_dm")

        self._run_two_tools(adapter, rep)
        fc.finish_turn("oc_dm")

        assert adapter.created == ["oc_dm"], "整个回合只建**一条** CoT"
        assert adapter.texts == [], "cot 模式不出文本工具组"
        assert adapter.event_types() == [
            "RUN_STARTED",
            "TOOL_CALL_START", "TOOL_CALL_END", "TOOL_CALL_RESULT",
            "TOOL_CALL_START", "TOOL_CALL_END", "TOOL_CALL_RESULT",
            "RUN_FINISHED",
        ]
        assert adapter.completes[0][2] == "done"
        assert adapter.completes[0][0] == "cot_1"

    def test_run_started_and_tool_payloads(self, home):
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("read_file", {"path": "a.py"}, call_id="t1")
        fc.finish_turn("oc_dm")

        started = adapter.payloads("RUN_STARTED")[0]
        assert started["threadId"] == "oc_dm"
        assert started["runId"].startswith("turn-")

        call = adapter.payloads("TOOL_CALL_START")[0]
        assert call["toolCallId"] == "t1"
        assert call["toolCallName"] == "read_file"
        assert "icon" not in call, "卡片不再自绘图标：移动端看不见（emoji 在标题里）"
        assert call["title"], "标题取状态层的工具标签（不许空）"
        assert "a.py" in call["title"], "参数并入标题：ARGS 的纯文本预览客户端解析不出结构"
        assert call["title"].startswith("📖 "), "emoji 回到标题：卡片不画图标，标题必须自带"
        assert "TOOL_CALL_ARGS" not in adapter.event_types(), "参数已在标题里，不再重复发 ARGS"

    def test_timestamps_strictly_increasing_and_content_is_json_string(self, home):
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        self._run_two_tools(adapter, rep)
        fc.finish_turn("oc_dm")

        events = adapter.events()
        stamps = [int(e["timestamp"]) for e in events]
        assert stamps == sorted(stamps) and len(set(stamps)) == len(stamps)
        for event in events:
            assert isinstance(event["content"], str)
            json.loads(event["content"])  # 必须是 JSON 对象串

    def test_writes_are_batched_and_capped(self, home):
        """单批 ≤50（平台硬限制）."""
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        for i in range(40):
            rep.tool_called("read_file", {"path": f"{i}.py"}, call_id=f"t{i}")
            rep.tool_done("read_file", {"path": f"{i}.py"}, result="ok", call_id=f"t{i}")
        fc.finish_turn("oc_dm")
        assert all(len(batch) <= fc.MAX_EVENTS_PER_BATCH for _cot, batch in adapter.writes)
        assert len(adapter.created) == 1

    def test_final_response_is_not_touched(self, home):
        """工具输出走 CoT ⇒ **不影响**最终回复（本层不碰 response 通路）."""
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("read_file", {}, call_id="t1")
        # 最终回复由投递层发（不经过报告器）—— 这里只断言报告器没发任何文本
        assert adapter.texts == []


# ══════════════════════════════════════════════════════════════════════
# 3 · mode=cot 群大厅 · CoT 出现、心跳静默
# ══════════════════════════════════════════════════════════════════════

class TestCotGroupLobby:

    def test_group_lobby_ignores_show_tool_progress(self, home):
        """群大厅**不受** ``show_tool_progress`` 限制（cot 的既定语义）."""
        set_mode(home, "cot")
        group_topic.note_group_chat("oc_group")
        adapter = FakeCotAdapter()
        rep = reporter(adapter, chat_id="oc_group")

        rep.tool_called("read_file", {"path": "a.py"}, call_id="t1")
        rep.tool_done("read_file", {"path": "a.py"}, result="SECRET-BODY", call_id="t1")
        fc.finish_turn("oc_group")

        assert adapter.created == ["oc_group"], "show_tool_progress=false 也要有 CoT"
        assert adapter.texts == [], "群里不出文本工具组"
        assert "TOOL_CALL_RESULT" not in adapter.event_types(), "群聊不带结果预览"
        assert "TOOL_CALL_ARGS" not in adapter.event_types(), "群聊不带参数预览"
        assert "a.py" not in adapter.payloads("TOOL_CALL_START")[0]["title"]

    def test_heartbeat_not_opened_by_cot(self, home):
        """心跳沿用 ``show_tool_progress`` 门禁 ⇒ 群聊仍静默（cot 不放开它）."""
        set_mode(home, "cot")
        group_topic.note_group_chat("oc_group")
        # 群聊门禁 = show_tool_progress=false ⇒ 心跳投递被门禁拦掉（既有行为）
        from shepherd.gateway import chat_policy

        assert chat_policy.for_chat("group", "oc_group").show_tool_progress is False
        # 而 cot 的「心跳抑制」只针对话题锚点，不针对群聊
        assert fc.suppress_heartbeat("oc_group") is False


# ══════════════════════════════════════════════════════════════════════
# 4 · 话题锚点 ⇒ 零输出 · Topic anchor ⇒ zero output
# ══════════════════════════════════════════════════════════════════════

class TestCotTopicAnchor:

    def test_no_cot_no_text_group_with_group_topic_anchor(self, home):
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter, chat_id="oc_group")
        with group_topic.anchor("om_topic_root"):
            rep.tool_called("read_file", {"path": "a.py"}, call_id="t1")
            rep.tool_done("read_file", {"path": "a.py"}, result="ok", call_id="t1")

        assert adapter.created == []
        assert adapter.texts == []
        assert adapter.writes == []

    def test_no_cot_with_card_topic_anchor(self, home):
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        card_topic.bind("om_card_1", chat_id="oc_dm")
        rep.tool_called("read_file", {"path": "a.py"}, call_id="t1")
        assert adapter.created == []
        assert adapter.texts == []

    def test_heartbeat_suppressed_with_topic_anchor(self, home):
        set_mode(home, "cot")
        card_topic.bind("om_card_1", chat_id="oc_dm")
        assert fc.suppress_heartbeat("oc_dm") is True

    def test_heartbeat_suppression_is_cot_only(self, home):
        """``txt`` 模式的心跳门禁**逐字不变**（话题锚点不参与判定）."""
        set_mode(home, "txt")
        card_topic.bind("om_card_1", chat_id="oc_dm")
        assert fc.suppress_heartbeat("oc_dm") is False

    def test_approval_force_line_still_sent_in_topic(self, home):
        """审批 ``force`` 行是另一条通道 ⇒ 有话题锚点也照旧（§2.13 第 5 条）."""
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter, chat_id="oc_group")
        with group_topic.anchor("om_topic_root"):
            rep.tool_called("story_delete", {"story_id": "s1"}, force=True, call_id="t9")
        assert adapter.created == []
        assert len(adapter.texts) == 1


# ══════════════════════════════════════════════════════════════════════
# 5 · 创建失败 ⇒ 私聊回落文本组、群聊静默、日志有原因
# ══════════════════════════════════════════════════════════════════════

class TestCotCreateFailure:

    def test_private_chat_falls_back_to_text_group(self, home, capsys):
        set_mode(home, "cot")
        adapter = FakeCotAdapter(create_ok=False)
        rep = reporter(adapter, chat_id="oc_dm")

        rep.tool_called("read_file", {"path": "a.py"}, call_id="t1")
        assert adapter.created == ["oc_dm"]
        assert len(adapter.texts) == 1, "私聊：CoT 建不起来 ⇒ 回落文本工具组"

        out = capsys.readouterr().out
        assert "创建思考过程消息失败" in out
        assert "no permission" in out, "日志必须带平台原因（可归因）"

    def test_group_chat_stays_silent(self, home):
        set_mode(home, "cot")
        group_topic.note_group_chat("oc_group")
        adapter = FakeCotAdapter(create_ok=False)
        rep = reporter(adapter, chat_id="oc_group")

        rep.tool_called("read_file", {"path": "a.py"}, call_id="t1")
        assert adapter.texts == [], "群聊：创建失败 ⇒ 静默（不回落到群消息）"

    def test_no_retry_loop_within_turn(self, home):
        """一次失败后本回合**不再重试**（否则每个工具都等一次注定失败的 HTTP）."""
        set_mode(home, "cot")
        adapter = FakeCotAdapter(create_ok=False)
        rep = reporter(adapter)
        for i in range(3):
            rep.tool_called("read_file", {"path": f"{i}.py"}, call_id=f"t{i}")
        assert adapter.created == ["oc_dm"], "只撞一次墙"

    def test_new_turn_clears_failure(self, home):
        """新一轮（``set_chat_id``）⇒ 作废上一轮的失败判定（值得再试一次）."""
        set_mode(home, "cot")
        adapter = FakeCotAdapter(create_ok=False)
        rep = reporter(adapter)
        rep.tool_called("read_file", {}, call_id="t1")
        assert adapter.created == ["oc_dm"]

        adapter.create_ok = True
        rep.set_chat_id("oc_dm")
        rep.tool_called("read_file", {}, call_id="t2")
        assert len(adapter.created) == 2


# ══════════════════════════════════════════════════════════════════════
# 6 · 收尾三路 + 孤儿 · Three ways to close
# ══════════════════════════════════════════════════════════════════════

class TestCotLifecycle:

    def test_finish_on_delivery(self, home):
        """正常收尾：RUN_FINISHED → complete(reason=done)."""
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("read_file", {}, call_id="t1")

        fc.finish_turn("oc_dm")
        assert adapter.event_types()[-1] == "RUN_FINISHED"
        assert adapter.completes == [("cot_1", "om_cot_1", "done")]
        assert fc.open_sessions() == {}, "收尾后登记表清空（不会再被后续事件碰到）"

    def test_finish_is_idempotent(self, home):
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("read_file", {}, call_id="t1")
        fc.finish_turn("oc_dm")
        fc.finish_turn("oc_dm")
        assert len(adapter.completes) == 1

    def test_error_path_writes_run_error(self, home):
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("read_file", {}, call_id="t1")

        fc.finish_turn("oc_dm", reason="error", message="超时结束")
        assert adapter.event_types()[-1] == "RUN_ERROR"
        assert adapter.payloads("RUN_ERROR")[0]["message"] == "超时结束"
        assert adapter.completes[0][2] == "error"

    def test_complete_failure_is_logged_not_raised(self, home, capsys):
        set_mode(home, "cot")
        adapter = FakeCotAdapter(complete_ok=False)
        rep = reporter(adapter)
        rep.tool_called("read_file", {}, call_id="t1")
        fc.finish_turn("oc_dm")  # 不抛
        assert "收尾 complete 失败" in capsys.readouterr().out

    def test_idle_fallback(self, home):
        """空闲兜底：无在途工具且 15 分钟无事件 ⇒ 该收尾."""
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("read_file", {}, call_id="t1")
        rep.tool_done("read_file", {}, result="ok", call_id="t1")
        session = fc.open_sessions()["oc_dm"]
        assert session.inflight == 0
        assert session.idle_expired() is False
        assert session.idle_expired(now=time.time() + fc.IDLE_FINISH_SEC + 1) is True

    def test_idle_does_not_fire_with_inflight_tool(self, home):
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("run_long_task", {}, call_id="t1")  # 只有开始，没有结束
        session = fc.open_sessions()["oc_dm"]
        assert session.inflight == 1
        assert session.idle_expired(now=time.time() + fc.IDLE_FINISH_SEC + 1) is False

    def test_stale_turn_is_closed_before_new_one(self, home):
        """上一轮没收到投递（残留）⇒ 新回合另起一条（不把工具写进上一条）."""
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("read_file", {}, call_id="t1")
        rep.tool_done("read_file", {}, result="ok", call_id="t1")
        session = fc.open_sessions()["oc_dm"]
        session._last_event_at -= fc.STALE_TURN_SEC + 1  # 模拟上一轮残留

        rep.tool_called("read_file", {}, call_id="t2")
        assert len(adapter.created) == 2
        assert adapter.completes and adapter.completes[0][2] == "done", "残留那条先收尾"

    def test_orphan_recovery(self, home, tmp_path):
        """孤儿：运行时文件里有 cot_id ⇒ 启动补 RUN_ERROR + complete."""
        state = tmp_path / "feishu-cot-open.json"
        state.write_text(
            json.dumps(
                {
                    "oc_dm": {
                        "cot_id": "cot_orphan",
                        "message_id": "om_orphan",
                        "chat_id": "oc_dm",
                        "created_at": int(time.time()),
                    }
                }
            ),
            encoding="utf-8",
        )
        fc.set_state_path(str(state))
        adapter = FakeCotAdapter()

        assert fc.recover_orphans(adapter) == 1
        assert adapter.writes[0][1][0]["event_type"] == "RUN_ERROR"
        assert adapter.completes == [("cot_orphan", "om_orphan", "error")]
        assert json.loads(state.read_text(encoding="utf-8")) == {}, "收尾成功 ⇒ 摘掉条目"

    def test_orphan_kept_when_complete_fails(self, home, tmp_path):
        """complete 失败 ⇒ **条目保留**（下次启动重试，不永久遗弃气泡）."""
        state = tmp_path / "feishu-cot-open.json"
        state.write_text(
            json.dumps(
                {"oc_dm": {"cot_id": "c1", "message_id": "m1", "chat_id": "oc_dm",
                           "created_at": int(time.time())}}
            ),
            encoding="utf-8",
        )
        fc.set_state_path(str(state))
        fc.recover_orphans(FakeCotAdapter(complete_ok=False))
        assert "oc_dm" in json.loads(state.read_text(encoding="utf-8"))


# ══════════════════════════════════════════════════════════════════════
# 7 · 隐私 · Privacy (无原始参数 / 无 REASONING / 预览裁剪 / 群聊无预览)
# ══════════════════════════════════════════════════════════════════════

class TestCotPrivacy:

    def test_no_structured_args_or_reasoning_events(self, home):
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("terminal", {"command": "cat ~/.ssh/id_rsa"}, call_id="t1")
        rep.tool_done("terminal", {"command": "cat ~/.ssh/id_rsa"}, result="KEY", call_id="t1")
        fc.finish_turn("oc_dm")

        types = adapter.event_types()
        assert "TOOL_CALL_ARGS" not in types, "参数并入标题 ⇒ 不再单发 ARGS 事件"
        assert not any(t.startswith("REASONING") for t in types)
        title = adapter.payloads("TOOL_CALL_START")[0]["title"]
        assert "cat ~/.ssh/id_rsa" in title, "人读参数进标题（与 txt 工具行同源）"
        joined = json.dumps(adapter.events(), ensure_ascii=False)
        # 人类可读的截断预览与 txt 工具行同源；但**结构化参数对象**不整包上屏。
        assert '"command":' not in joined, "结构化参数对象绝不上屏（只允许预览串）"
        assert '"story_id":' not in joined, "结构化参数对象绝不上屏（只允许预览串）"

    def test_preview_is_trimmed_and_masked(self, home):
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        big = "A" * 5000
        rep.tool_called("terminal", {}, call_id="t1")
        rep.tool_done(
            "terminal", {},
            result=f"\x1b[31m{big}\x1b[0m\npassword=hunter2",
            call_id="t1",
        )
        fc.finish_turn("oc_dm")

        code = adapter.payloads("TOOL_CALL_RESULT")[0]["content"]["code"]
        assert "\x1b" not in code, "ANSI 必须去掉（否则气泡里是乱码）"
        assert "hunter2" not in code, "敏感键的值必须掩码"
        assert len(code) <= fc.MAX_PREVIEW_CHARS + 1

    def test_event_content_never_exceeds_platform_limit(self, home):
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("terminal", {}, call_id="t1")
        rep.tool_done("terminal", {}, result="汉字" * 4000, call_id="t1")
        fc.finish_turn("oc_dm")
        for event in adapter.events():
            assert len(event["content"].encode("utf-8")) <= fc.MAX_EVENT_BYTES

    def test_group_has_no_result_preview(self, home):
        set_mode(home, "cot")
        group_topic.note_group_chat("oc_group")
        adapter = FakeCotAdapter()
        rep = reporter(adapter, chat_id="oc_group")
        rep.tool_called("terminal", {}, call_id="t1")
        rep.tool_done("terminal", {}, result="内部数据", call_id="t1")
        fc.finish_turn("oc_group")

        assert "TOOL_CALL_RESULT" not in adapter.event_types()
        assert adapter.payloads("TOOL_CALL_START"), "工具名/状态仍然要在"
        assert "内部数据" not in json.dumps(adapter.events(), ensure_ascii=False)


# ══════════════════════════════════════════════════════════════════════
# 8 · 审批 force 行 ＋ call_id 透传 · Approval + call_id
# ══════════════════════════════════════════════════════════════════════

class TestApprovalAndCallId:

    def test_force_writes_cot_and_text(self, home):
        """审批 ``force`` 行：照旧发文本，**并同时**写 CoT."""
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("story_delete", {"story_id": "s1"}, force=True, call_id="t9")
        rep.tool_done("story_delete", {"story_id": "s1"}, result="ok", force=True, call_id="t9")
        fc.finish_turn("oc_dm")

        assert len(adapter.texts) >= 1, "⏳/✅ 审批行照旧"
        assert "TOOL_CALL_START" in adapter.event_types(), "同时写进 CoT"
        assert adapter.payloads("TOOL_CALL_START")[0]["toolCallId"] == "t9"

    def test_call_id_passed_by_core_loop(self):
        """``core/loop.py`` 把 ``tc["id"]`` 交给 ``tool_called/tool_done``（源码级）."""
        from pathlib import Path

        src = (
            Path(fc.__file__).resolve().parents[1] / "core" / "loop.py"
        ).read_text(encoding="utf-8")
        assert src.count('call_id=tc["id"]') >= 4, "两处 tool_called + 两处 tool_done"

    def test_call_id_fallback_when_missing(self, home):
        """旧调用（没有 ``call_id``）也能配对：本地生成 id，仍是同一对 START/END."""
        set_mode(home, "cot")
        adapter = FakeCotAdapter()
        rep = reporter(adapter)
        rep.tool_called("read_file", {}, call_id="")
        rep.tool_done("read_file", {}, result="ok", call_id="")
        fc.finish_turn("oc_dm")

        start = adapter.payloads("TOOL_CALL_START")[0]["toolCallId"]
        end = adapter.payloads("TOOL_CALL_END")[0]["toolCallId"]
        result = adapter.payloads("TOOL_CALL_RESULT")[0]["toolCallId"]
        assert start == end == result


# ══════════════════════════════════════════════════════════════════════
# 9 · 适配器三接口（假 HTTP）· Adapter endpoints against a fake transport
# ══════════════════════════════════════════════════════════════════════

class _Resp:
    def __init__(self, payload, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class _FakeClient:
    """替代 ``httpx.AsyncClient``：记录请求，按脚本返回."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[tuple[str, str, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _next(self, method, url, **kwargs):
        self.requests.append((method, url, kwargs))
        return self.responses.pop(0) if self.responses else _Resp({"code": 0, "data": {}})

    async def post(self, url, **kwargs):
        return self._next("POST", url, **kwargs)

    async def put(self, url, **kwargs):
        return self._next("PUT", url, **kwargs)


@pytest.fixture
def feishu_adapter(monkeypatch):
    """真 ``FeishuAdapter`` + 假 httpx + 假 token（**零网络**）."""
    from shepherd.gateway import feishu_adapter as fa

    async def _token(app_id, app_secret):
        return "t-fake"

    monkeypatch.setattr(fa, "_fetch_tenant_token", _token)
    return fa.FeishuAdapter("cli_fake", "secret_fake")


def _patch_client(monkeypatch, client):
    from shepherd.gateway import feishu_adapter as fa

    class _Factory:
        def __init__(self, *args, **kwargs):
            pass

        def __call__(self, *args, **kwargs):
            return client

    monkeypatch.setattr(fa.httpx, "AsyncClient", _Factory())
    return client


class TestAdapterEndpoints:

    def test_create_posts_receive_id_only(self, feishu_adapter, monkeypatch):
        import asyncio

        client = _patch_client(
            monkeypatch,
            _FakeClient([_Resp({"code": 0, "data": {"cot_id": "cot_1", "message_id": "om_1"}})]),
        )
        got = asyncio.run(feishu_adapter.cot_create("oc_dm"))
        assert got == {"cot_id": "cot_1", "message_id": "om_1"}

        method, url, kwargs = client.requests[0]
        assert method == "POST" and url.endswith("/im/v1/message_cot")
        assert kwargs["params"] == {"receive_id_type": "chat_id"}
        assert kwargs["json"]["receive_id"] == "oc_dm"
        assert kwargs["json"]["cot_hidden"] is False
        assert kwargs["json"]["enable_badge"] is False
        assert kwargs["json"]["update_feed_rank"] is False
        assert "origin_message_id" not in kwargs["json"], "任务书 body 不含该键"

    def test_create_failure_is_attributed(self, feishu_adapter, monkeypatch):
        import asyncio

        _patch_client(monkeypatch, _FakeClient([_Resp({"code": 230001, "msg": "no perm"})]))
        assert asyncio.run(feishu_adapter.cot_create("oc_dm")) is None
        assert "230001" in feishu_adapter.last_cot_error

    def test_write_puts_events(self, feishu_adapter, monkeypatch):
        import asyncio

        client = _patch_client(monkeypatch, _FakeClient([_Resp({"code": 0})]))
        events = [{"event_type": "RUN_STARTED", "content": "{}", "timestamp": "1"}]
        assert asyncio.run(feishu_adapter.cot_write("cot_1", "om_1", events)) is True

        method, url, kwargs = client.requests[0]
        assert method == "PUT" and url.endswith("/im/v1/message_cot")
        assert kwargs["json"] == {"cot_id": "cot_1", "message_id": "om_1", "events": events}

    def test_complete_posts_cot_id_with_reason(self, feishu_adapter, monkeypatch):
        import asyncio

        client = _patch_client(monkeypatch, _FakeClient([_Resp({"code": 0})]))
        assert asyncio.run(
            feishu_adapter.cot_complete("cot_1", "om_1", reason="done")
        ) is True
        method, url, kwargs = client.requests[0]
        assert method == "POST" and url.endswith("/im/v1/message_cot/complete/cot_1")
        assert kwargs["params"] == {"message_id": "om_1", "reason": "done"}

    def test_transport_error_never_raises(self, feishu_adapter, monkeypatch):
        import asyncio

        class _Boom(_FakeClient):
            async def post(self, url, **kwargs):
                raise RuntimeError("network down")

        _patch_client(monkeypatch, _Boom([]))
        assert asyncio.run(feishu_adapter.cot_create("oc_dm")) is None
        assert "network down" in feishu_adapter.last_cot_error


# ══════════════════════════════════════════════════════════════════════
# 9 · 运行态文件不许被测试污染 · Never pollute the instance state file
# ══════════════════════════════════════════════════════════════════════


class TestOrphanStateGuards:
    """2026-12-03 实例事故：没隔离 SHEPHERD_HOME 的测试把 MagicMock 写进了
    ``<实例>/data/feishu-cot-open.json``，每次网关启动都拿假 ID 补收尾、稳定刷 WARN.
    """

    def test_mock_cot_id_is_never_registered(self, tmp_path):
        state = tmp_path / "feishu-cot-open.json"
        fc.set_state_path(str(state))
        session = SimpleNamespace(
            chat_id="oc_test",
            cot_id="<MagicMock name='mock.cot_create_sync().get()' id='1'>",
            message_id="<MagicMock name='mock.cot_create_sync().get()' id='1'>",
        )
        fc._register_orphan(session)
        assert not state.exists(), "mock ID 一个字节都不许落盘"

    def test_real_cot_id_is_still_registered(self, tmp_path):
        state = tmp_path / "feishu-cot-open.json"
        fc.set_state_path(str(state))
        session = SimpleNamespace(
            chat_id="oc_dm", cot_id="7715072041908472763", message_id="om_1"
        )
        fc._register_orphan(session)
        data = json.loads(state.read_text(encoding="utf-8"))
        assert data["oc_dm"]["cot_id"] == "7715072041908472763"
