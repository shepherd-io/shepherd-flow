"""汇总回合的生命周期 · Summarise-turn lifecycle（P2.5 · 设计 §L2 / §L2.7）.

## 设计裁定（用户审定原文要点）

    「汇总**模式**」→「汇总**回合**」（Summarise Turn）：它是**一次性的临时态**，
    不是长期身份。生命周期：`被唤醒 → 进入汇总回合 → 汇总 → 汇报 → 松手`。

    🔴 **没有退出路径 ⇒ 本体永远待在被限制的状态里** —— 那正是本次回声问题的机制之一。

    四条退出路径（全都要实现）：
      ① 人类开口            ⇒ **立即退出**（第一路径：人类的话永远是新话题）
      ② 汇报发出            ⇒ 标记「本轮完成」，**不立即退出**（留追问窗口）
      ③ 超时（默认 5 分钟无新消息，**可配**）⇒ 退出
      ④ Story 归档 / 交付完成 ⇒ 退出

    优先级：**人类的指令 ＞ 分身的催 ＞ 常规入站** ⇒ 催 ⇒ 可调度、不执行。

## 本文件守的不变式（删掉防线必须报红）

① **四条退出路径逐条可测** —— 每条都贴状态迁移（``phase`` / ``exit_reason``）与留痕。
② **不粘滞** —— 唤醒 ⇒ 汇报 ⇒ **必然回到常规态**（完整生命周期留痕可在一条用例里读全）。
③ **人类优先** —— 回合内人类追问 ⇒ **不受汇总限制**（真 ``ToolRegistry`` 上贴工具可用性）。
④ **收窄按「目标通道」分** —— 出站 ⇒ 发给**人类**放行 / 发给**其他智能体**拒
   （含 ``chat``）；调度类（曾经的 ``story_advance`` / ``story_complete``）⇒ 绑定已有的、
   自己拥有的 Story，执行类始终被拒。
⑤ **超时可配** —— 默认 300s，改配置即改判据。
⑥ **不回归** —— 无回合 ⇒ 工具集 / 行为与改动前逐字相同。
⑦ **可开关 / 可摘除** —— 关总开关 ⇒ 不标记、不收窄、不进回合。

真件口径：驱动**真实** ``summary_mode`` / 真 ``ToolRegistry``（``_build_registry``）/
真 ``flow.db``（owner 判据）/ 真 ``story_owner`` 身份寄存器，证据落在**状态快照**、
**工具可用性与拒绝原文**、**有界留痕**上。

⚠️ 「白名单 ↔ 注册表」这类**守卫**判据另在**干净子进程**里评估 —— 声明表是**进程级
全局 ＋ 导入期登记**，本进程的读数取决于「这一场会话 import 过谁」（收集顺序），
生产进程不 import 未接线的工具模块 ⇒ 本进程读数会假红。口径见
``tests/clean_registry_guard.py``。
"""

from __future__ import annotations

import importlib
import json

import pytest

from clean_registry_guard import run_clean_guard
from shepherd.core.loop import _build_registry
from shepherd.flow import db as flow_db
from shepherd.flow import summary_mode as SM
from shepherd.gateway import outbound_identity as OI

HOST = "muyangren"
OTHER_HOST = "host-b"   # 另一个本体（**不是**任何真实实例名：红线纪律）

#: 固定中文 ⇒ 断言与 ``locales/zh.yaml`` 真源逐字对应（不受环境语言影响）
REFUSAL_MARK = "⛔"

#: 唤醒事实（框架载荷；与 P2 的 ``WAKE_SAMPLE`` 同形）
WAKE = {
    "source": SM.WAKE_SOURCE_HANDOFF,
    "id": 7,
    "by": "peer-a#2",
    "anchor_kind": "story_id",
    "anchor": "s-demo",
}


# ══════════════════════════════════════════════════════════════════════
# fixtures / helpers
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    """每条用例前后清空**进程内**回合态与留痕（跨用例不复用）。"""
    SM.reset_turns()
    SM.clear_refusals()
    for name in ("shepherd.gateway.outbound_identity", "src.shepherd.gateway.outbound_identity"):
        try:
            mod = importlib.import_module(name)
        except Exception:  # pragma: no cover - src.* 别名可选
            continue
        monkeypatch.setattr(mod, "_host", "", raising=False)
        monkeypatch.setattr(mod, "_byline", "", raising=False)
        monkeypatch.setattr(mod, "_channel", "", raising=False)
    yield
    SM.reset_turns()
    SM.clear_refusals()


@pytest.fixture(autouse=True)
def _schema():
    """建表（conftest 只把 DB 指向临时文件，表要自己建）。"""
    flow_db.ensure_schema()
    yield


def _act_as_host(name: str = HOST, channel: str = "human") -> None:
    """成为**本体**（无号）· Act as the host agent."""
    OI.bind_host(name)
    OI.clear()
    OI.bind_channel(channel)


def _owned_story(owner: str = HOST, *, done: bool = False) -> str:
    """一条**已有 + 自己拥有**的 Story（可选：全部阶段已完成）· An owned story."""
    _act_as_host(owner)
    story = flow_db.create_story(
        title="验收：汇总回合", content="正文", owner=owner,
        created_by_incarnation=f"{owner}#3",
    )
    if done:
        phase = flow_db.create_phase(story.id, "唯一阶段", sequence=1)
        task = flow_db.create_task(phase.id, story.id, "唯一任务", sequence=1)
        flow_db.update_task_status(task.id, "done")
        _mark_phase_done(phase.id)
    return story.id


def _mark_phase_done(phase_id: str) -> None:
    """把阶段置为 done（走真库，不绕过）· Mark a phase done via the real DB."""
    conn = flow_db._connect()
    conn.execute("UPDATE flow_phases SET status = 'done' WHERE id = ?", (phase_id,))
    conn.commit()
    conn.close()


# ── 入站载荷的三种形态（与真管线同构）· Three inbound shapes ──────────────


def _peer_payload(story_id: str = "", chat: str = "flute:dm:peer-a") -> dict:
    """对端的**催**：牧笛桥接形态（``_flute_original`` 在顶层）· A peer urge."""
    return {
        "_flute_original": {
            "type": "feedback",
            "sender": "peer-a",
            "conversation_id": "conv-1",
            "story_id": story_id,
        },
        "event": {"message": {"chat_id": chat, "message_type": "text"}},
    }


def _human_payload(chat: str = "chat-human", text: str = "你在吗？") -> dict:
    """人类发言：飞书形态（有 sender open_id，无 ``_flute_original``）。"""
    return {
        "event": {
            "message": {
                "message_id": "m-human",
                "chat_id": chat,
                "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
            "sender": {"sender_id": {"open_id": "ou-placeholder-human"}},
        }
    }


def _wake_payload(story_id: str = "s-demo", chat: str = "chat-human") -> dict:
    """分身结论回注的合成入站（带框架唤醒标记）· The framework-marked inbound."""
    raw = _human_payload(chat=chat, text="分身结论正文")
    SM.mark_wake(raw, wake_id=7, by="peer-a#2", anchor_kind="story_id", anchor=story_id)
    return raw


def _phases(turn: SM.SummaryTurn | None) -> list[str]:
    """一个回合走过的阶段序列（按留痕读，不读内存）· Phase trail."""
    if turn is None:
        return []
    return [r["phase"] for r in SM.lifecycle() if r.get("agent") == turn.agent]


# ══════════════════════════════════════════════════════════════════════
# ① 进入 · Entering the turn
# ══════════════════════════════════════════════════════════════════════


class TestEnter:
    def test_wake_enters_the_turn_in_the_summarising_phase(self):
        report = SM.on_inbound(agent=HOST, raw=_wake_payload())

        assert report["kind"] == SM.KIND_WAKE
        assert report["entered"] is True
        assert report["policy_wake"] == {**WAKE, "id": 7, "by": "peer-a#2",
                                         "anchor_kind": "story_id", "anchor": "s-demo"}
        assert report["turn"]["phase"] == SM.PHASE_SUMMARISING
        assert report["turn"]["open"] is True
        assert SM.open_turns(), "回合必须真的进桶（否则收窄无从谈起）"

    def test_ordinary_inbound_does_not_enter(self):
        report = SM.on_inbound(agent=HOST, raw=_human_payload())

        assert report["entered"] is False
        assert report["policy_wake"] == {}
        assert SM.open_turns() == []

    def test_a_new_wake_replaces_the_open_turn(self):
        """不叠两个回合：新的唤醒到来 ⇒ 旧的按 ``replaced`` 收掉。"""
        SM.on_inbound(agent=HOST, raw=_wake_payload(story_id="s-1"))
        report = SM.on_inbound(agent=HOST, raw=_wake_payload(story_id="s-2"))

        assert report["turn"]["wake"]["anchor"] == "s-2"
        closed = [r for r in SM.lifecycle() if r["event"] == "exit"]
        assert [c["reason"] for c in closed] == [SM.EXIT_REPLACED]


# ══════════════════════════════════════════════════════════════════════
# ② 四条退出路径 · The four exit paths
# ══════════════════════════════════════════════════════════════════════


class TestExitPathOneHumanSpeaks:
    def test_human_speech_exits_immediately(self):
        """① 人类开口 ⇒ **立即退出**（第一路径）。"""
        SM.on_inbound(agent=HOST, raw=_wake_payload())
        assert SM.active_turn(agent=HOST) is not None

        report = SM.on_inbound(agent=HOST, raw=_human_payload())

        assert report["kind"] == SM.KIND_HUMAN
        assert report["exit_reason"] == SM.EXIT_HUMAN
        assert report["turn"]["phase"] == SM.PHASE_CLOSED
        assert report["policy_wake"] == {}, "人类追问**不受**汇总限制"
        assert SM.active_turn(agent=HOST) is None

    def test_the_exit_lands_in_the_lifecycle_trail(self):
        """退出的**状态变化日志**必须可读（静默的状态迁移 = 没法验收）。"""
        SM.on_inbound(agent=HOST, raw=_wake_payload())
        SM.on_inbound(agent=HOST, raw=_human_payload())

        events = [(r["event"], r.get("reason", "")) for r in SM.lifecycle()]
        assert ("enter", "") in events
        assert ("exit", SM.EXIT_HUMAN) in events

    async def test_human_question_is_not_restricted_in_practice(self, tmp_path):
        """人类优先的**工具可用性证据**：真 registry —— 追问那一轮能真写盘。"""
        SM.on_inbound(agent=HOST, raw=_wake_payload())
        report = SM.on_inbound(agent=HOST, raw=_human_payload())

        registry = _build_registry()
        registry.set_policy(SM.policy_if_active(agent=HOST, wake=report["policy_wake"]))
        target = tmp_path / "human-asked.md"
        out = await registry.execute("write_file", {"path": str(target), "content": "人类优先"})

        assert registry.policy() is None, "人类那一轮不该带任何收窄策略"
        assert target.read_text(encoding="utf-8") == "人类优先"
        assert REFUSAL_MARK not in out

    def test_exiting_when_no_turn_is_open_is_a_no_op(self):
        """退出幂等：本来就没开 ⇒ 不产生任何状态变化。"""
        assert SM.on_inbound(agent=HOST, raw=_human_payload())["exit_reason"] == ""
        assert SM.lifecycle() == []


class TestExitPathTwoReported:
    def test_report_marks_the_round_done_but_does_not_exit(self):
        """② 汇报发出 ⇒ 标记「本轮完成」，**不立即退出**（留追问窗口）。"""
        SM.on_inbound(agent=HOST, raw=_wake_payload(story_id="s-pending"))
        out = SM.on_run_finished(agent=HOST, wake=dict(WAKE, anchor="s-pending"),
                                 response="已收敛：结论已收到")

        assert out["reported"] is True
        assert out["exit_reason"] == ""
        turn = SM.active_turn(agent=HOST)
        assert turn is not None and turn.phase == SM.PHASE_REPORTED
        assert turn.is_open() is True, "汇报完要**留追问窗口**，不能立刻关门"

    def test_the_window_can_be_used_by_the_human_without_penalty(self):
        """追问窗口里的那一问 ⇒ 人类照旧不受限（窗口没把人类关在外面）。"""
        SM.on_inbound(agent=HOST, raw=_wake_payload(story_id="s-pending"))
        SM.on_run_finished(agent=HOST, wake=dict(WAKE, anchor="s-pending"), response="汇报")

        report = SM.on_inbound(agent=HOST, raw=_human_payload(text="那你下一步打算做什么？"))

        assert report["exit_reason"] == SM.EXIT_HUMAN
        assert report["policy_wake"] == {}


class TestExitPathThreeTimeout:
    def test_no_new_message_past_the_threshold_exits(self):
        """③ 超时（无新消息）⇒ 退出（防「永远待机」）。"""
        turn = SM.enter_turn(agent=HOST, wake=dict(WAKE), chat="chat-human", now=1000.0)
        assert turn is not None and SM.active_turn(agent=HOST, now=1000.0) is not None

        closed = SM.sweep(now=1000.0 + SM.turn_timeout_seconds(HOST) + 1)

        assert [t.exit_reason for t in closed] == [SM.EXIT_TIMEOUT]
        assert SM.active_turn(agent=HOST, now=1301.0) is None
        assert ("exit", SM.EXIT_TIMEOUT) in [
            (r["event"], r.get("reason", "")) for r in SM.lifecycle()
        ]

    def test_activity_inside_the_window_keeps_the_turn_alive(self):
        """「无新消息」是按字面算的：窗口内还有消息 ⇒ 不超时。"""
        SM.enter_turn(agent=HOST, wake=dict(WAKE), now=1000.0)
        SM.on_inbound(agent=HOST, raw=_peer_payload(), now=1250.0)

        assert SM.sweep(now=1400.0) == [], "距最后一条消息只有 150s ⇒ 不该超时"
        assert SM.open_turns(), "回合应仍然开着"

    def test_the_threshold_is_configurable(self, monkeypatch):
        """⑤ 超时可配：改配置即改判据（数字可以拍，行为不能拍）。"""
        def _fake(path, *, agent="", base_dir=None):
            assert path == SM.TURN_TIMEOUT_FLAG
            return 1

        for mod_name in ("shepherd.config_loader", "src.shepherd.config_loader"):
            try:
                mod = importlib.import_module(mod_name)
            except Exception:  # pragma: no cover - src.* 别名可选
                continue
            monkeypatch.setattr(mod, "load_config_value", _fake, raising=False)

        assert SM.turn_timeout_seconds(HOST) == 1.0
        SM.enter_turn(agent=HOST, wake=dict(WAKE), now=1000.0)
        assert [t.exit_reason for t in SM.sweep(now=1001.5)] == [SM.EXIT_TIMEOUT]

    def test_a_broken_timeout_read_falls_back_to_five_minutes(self, monkeypatch):
        """读不到阈值 ⇒ 兜底 300s（**绝不**按「永不过期」处理）。"""
        def _boom(*args, **kwargs):
            raise RuntimeError("config unreadable")

        for mod_name in ("shepherd.config_loader", "src.shepherd.config_loader"):
            try:
                mod = importlib.import_module(mod_name)
            except Exception:  # pragma: no cover
                continue
            monkeypatch.setattr(mod, "load_config_value", _boom, raising=False)

        assert SM.turn_timeout_seconds(HOST) == 300.0

    def test_an_unreadable_timeout_never_means_never_expiring(self, monkeypatch):
        """兜底值必须**能真的收掉**回合（否则兜底只是个好看的数）。"""
        def _boom(*args, **kwargs):
            raise RuntimeError("config unreadable")

        for mod_name in ("shepherd.config_loader", "src.shepherd.config_loader"):
            try:
                mod = importlib.import_module(mod_name)
            except Exception:  # pragma: no cover
                continue
            monkeypatch.setattr(mod, "load_config_value", _boom, raising=False)

        SM.enter_turn(agent=HOST, wake=dict(WAKE), now=0.0)
        assert [t.exit_reason for t in SM.sweep(now=301.0)] == [SM.EXIT_TIMEOUT]


class TestExitPathFourStoryFinal:
    def test_archived_story_exits_the_turn(self):
        """④ Story 已归档 ⇒ 退出。"""
        story_id = _owned_story()
        flow_db.archive_story(story_id)
        assert SM.story_is_final(story_id) is True

        SM.on_inbound(agent=HOST, raw=_wake_payload(story_id=story_id))
        out = SM.on_run_finished(agent=HOST, wake=dict(WAKE, anchor=story_id), response="已归档")

        assert out["exit_reason"] == SM.EXIT_STORY_FINAL
        assert SM.active_turn(agent=HOST) is None

    def test_a_fully_delivered_story_exits_the_turn(self):
        """④ 交付完成（所有 Phase 都 done）⇒ 退出 —— done ≠ archived，但活干完了。"""
        story_id = _owned_story(done=True)
        assert SM.story_is_final(story_id) is True

        SM.on_inbound(agent=HOST, raw=_wake_payload(story_id=story_id))
        out = SM.on_run_finished(agent=HOST, wake=dict(WAKE, anchor=story_id), response="汇报")

        assert out["exit_reason"] == SM.EXIT_STORY_FINAL

    def test_an_unfinished_story_keeps_the_window_open(self):
        """没终结 ⇒ **不**退出（留追问窗口）—— 不能把「还在办」判成终结。"""
        story_id = _owned_story()
        assert SM.story_is_final(story_id) is False

        SM.on_inbound(agent=HOST, raw=_wake_payload(story_id=story_id))
        out = SM.on_run_finished(agent=HOST, wake=dict(WAKE, anchor=story_id), response="汇报")

        assert out["exit_reason"] == ""
        assert SM.active_turn(agent=HOST) is not None

    def test_unknown_story_is_not_treated_as_final(self):
        """查不到 ⇒ 不判终结（保守方向：宁可多留一会儿，也不能提前松手）。"""
        assert SM.story_is_final("story-does-not-exist") is False

    def test_story_final_hook_closes_anchored_turns_only(self):
        """公开钩子：只收**锚在它身上**的回合。"""
        SM.on_inbound(agent=HOST, raw=_wake_payload(story_id="s-one"))
        closed = SM.exit_for_story("s-two")
        assert closed == [] and SM.open_turns()

        closed = SM.exit_for_story("s-one")
        assert [t.exit_reason for t in closed] == [SM.EXIT_STORY_FINAL]
        assert SM.open_turns() == []


# ══════════════════════════════════════════════════════════════════════
# ③ 不粘滞 · Never stuck（本次回声问题的机制之一）
# ══════════════════════════════════════════════════════════════════════


class TestNeverStuck:
    def test_wake_then_report_then_timeout_returns_to_normal(self):
        """唤醒 ⇒ 汇总 ⇒ 汇报 ⇒ 超时松手 ⇒ **必然回到常规态**（读全生命周期）。"""
        story_id = _owned_story()
        SM.on_inbound(agent=HOST, raw=_wake_payload(story_id=story_id), now=100.0)
        SM.on_run_finished(
            agent=HOST, wake=dict(WAKE, anchor=story_id), response="已收敛，等您指示", now=110.0,
        )
        assert SM.active_turn(agent=HOST, now=110.0).phase == SM.PHASE_REPORTED

        swept = SM.sweep(now=110.0 + SM.turn_timeout_seconds(HOST) + 1)

        assert [t.exit_reason for t in swept] == [SM.EXIT_TIMEOUT]
        assert SM.active_turn(agent=HOST) is None
        phases = [r["phase"] for r in SM.lifecycle() if r["event"] in ("enter", "reported", "exit")]
        assert phases == [SM.PHASE_SUMMARISING, SM.PHASE_REPORTED, SM.PHASE_CLOSED], (
            f"生命周期必须完整闭合（实际: {phases}）"
        )

    def test_every_exit_path_closes_the_turn(self):
        """四条路径**各跑一遍**：退出后都不许把**那个**回合留在开着的状态里。"""
        reasons = {
            "human": SM.EXIT_HUMAN,
            "timeout": SM.EXIT_TIMEOUT,
            "story": SM.EXIT_STORY_FINAL,
            "replaced": SM.EXIT_REPLACED,
        }
        for exit_path, expected in reasons.items():
            SM.reset_turns()
            if exit_path == "story":
                story_id = _owned_story()
                flow_db.archive_story(story_id)
                SM.on_inbound(agent=HOST, raw=_wake_payload(story_id=story_id))
                SM.on_run_finished(agent=HOST, wake=dict(WAKE, anchor=story_id), response="x")
            else:
                first = SM.on_inbound(agent=HOST, raw=_wake_payload())
                if exit_path == "human":
                    SM.on_inbound(agent=HOST, raw=_human_payload())
                elif exit_path == "timeout":
                    SM.sweep(now=SM._now() + SM.turn_timeout_seconds(HOST) + 1)
                else:
                    SM.on_inbound(agent=HOST, raw=_wake_payload(story_id="s-new"))
                assert first["turn"]["phase"] == SM.PHASE_SUMMARISING
            exits = [r for r in SM.lifecycle() if r["event"] == "exit"]
            assert [r["reason"] for r in exits] == [expected], (
                f"{exit_path}: 期望留下一条 reason={expected} 的退出留痕（实际 {exits}）"
            )
            assert not any(
                t.exit_reason == "" and t.is_open() and t.wake.get("anchor") == "s-demo"
                for t in SM.open_turns()
            ), f"{exit_path} 之后旧的回合还开着"
            if exit_path != "replaced":
                assert SM.active_turn(agent=HOST) is None


# ══════════════════════════════════════════════════════════════════════
# ④ 与「催」的协同：不执行，但可调度 · Urge during the turn
# ══════════════════════════════════════════════════════════════════════


class TestUrgeDuringTheTurn:
    def test_a_peer_urge_keeps_the_turn_narrowed(self):
        """催落在开着的回合里 ⇒ **仍收窄**（不执行），但回合不许被它搅乱。"""
        SM.on_inbound(agent=HOST, raw=_wake_payload())
        report = SM.on_inbound(agent=HOST, raw=_peer_payload())

        assert report["kind"] == SM.KIND_PEER
        assert report["policy_wake"] != {}, "催那一轮也受回合约束（可调度、不执行）"
        assert report["exit_reason"] == "", "催**不是**退出路径"
        assert SM.active_turn(agent=HOST) is not None

    def test_a_peer_urge_outside_a_turn_changes_nothing(self):
        report = SM.on_inbound(agent=HOST, raw=_peer_payload())

        assert report["kind"] == SM.KIND_PEER
        assert report["policy_wake"] == {}
        assert SM.lifecycle() == []

    def test_human_beats_the_urge(self):
        """优先级：**人类的指令 ＞ 分身的催** ⇒ 两者同到，人类优先（回合立即结束）。"""
        SM.on_inbound(agent=HOST, raw=_wake_payload())
        urge = SM.on_inbound(agent=HOST, raw=_peer_payload())
        human = SM.on_inbound(agent=HOST, raw=_human_payload())

        assert urge["policy_wake"] != {}
        assert human["policy_wake"] == {}
        assert human["exit_reason"] == SM.EXIT_HUMAN

    async def test_execution_is_still_refused_while_a_urge_is_in_flight(self, tmp_path):
        """「不执行」这一半：催那一轮照样写不了盘（真 registry）。"""
        SM.on_inbound(agent=HOST, raw=_wake_payload())
        report = SM.on_inbound(agent=HOST, raw=_peer_payload())

        registry = _build_registry()
        registry.set_policy(SM.policy_if_active(agent=HOST, wake=report["policy_wake"]))
        target = tmp_path / "urge-should-not-write.md"
        out = await registry.execute("write_file", {"path": str(target), "content": "抢活"})

        assert REFUSAL_MARK in out
        assert not target.exists(), "催不是执行许可证"


# ══════════════════════════════════════════════════════════════════════
# ⑤ 调度类：放行，但必须绑定「已有的、自己拥有的 Story」 · Dispatch class
# ══════════════════════════════════════════════════════════════════════


class TestDispatchClass:
    def test_dispatch_tools_are_classified_as_dispatch(self):
        """调度类工具（名字级投影）在本轮可见、类别为 ``dispatch``。

        ⚠️ 契约变更（P3 · docs/design/tool-system.md §5.2）：调度**动作**（``story_flow`` 的
        advance / complete）现在与执行动作同在一条工具里 ⇒ 名字级只答「可见」，
        逐动作的放行由 :meth:`SM.SummaryPolicy.check_call` 判（见本类下面的用例）。
        """
        for name in SM.dispatch_tools():
            assert SM.allowed(name) is True
            assert SM.tool_category(name) == "dispatch"

    def test_the_allowlist_never_contains_an_execution_tool(self):
        """守卫：**全部动作都不可用**的工具与白名单**永不相交**（fail-closed 的那一半）。"""
        assert SM.summary_allowed_tools() & SM.execution_tools() == frozenset()

    def test_dispatch_is_visible_but_execution_is_not(self):
        """模型看到的清单：调度类在、执行类不在（两面都落在真 registry 上）。"""
        registry = _build_registry()
        full = {t["name"] for t in registry.get_schemas()}
        registry.set_policy(SM.policy_for(agent=HOST, wake=dict(WAKE)))
        offered = {t["name"] for t in registry.get_schemas()}

        for name in SM.dispatch_tools():
            if name in full:
                assert name in offered, f"调度类应当可见（本体的活）: {name}"
        # 整条收窄的（全部动作都拿不到）
        for name in ("write_file", "terminal", "patch", "skill", "process"):
            if name in full:
                assert name not in offered, f"执行类不该可见: {name}"
        # 部分动作可用的合并工具：可见，但写动作逐次拒绝（见 action_granularity 用例）
        for name in ("story", "story_flow"):
            if name in full:
                assert name in offered, f"有动作本轮可用 ⇒ 必须可见: {name}"

    def test_the_allowlist_only_names_real_tools(self):
        """守卫：白名单里的名字**必须都是真注册的工具** · Only real tool names.

        🔴 P2.5（docs/design/story-authority.md §6.3）修复的正是这条：白名单曾写作 ``story_phase``
        （**文件名**），而注册名是 ``story_advance`` / ``story_complete``（§3.4 合并后为 ``story_flow``）⇒
        fail-closed 静默挡住真正该放行的调度工具。字面量与注册表的漂移必须是
        **可断言的失败**，不是「看起来没事」。

        🔴 口径（2026-10-08 修）：判据在**干净子进程**里评估。声明表是**进程级全局
        ＋ 导入期登记** —— 本进程里 ``tests/test_remember_tool.py`` 一被收集就会把
        ``remember``（生产从不 import 的模块）写进表，读数随之**假红**。
        子进程建在与生产同构的 import 集上（``tests/clean_registry_guard.py``）。
        """
        report = run_clean_guard()

        assert report.allowlist_not_registered == [], (
            "声明里有不是真工具的名字（fail-closed 会静默挡掉真工具；拒绝文案还会"
            f"把它当「本轮可用」列给模型）: {report.allowlist_not_registered}"
        )
        registered = set(report.registered)
        ghosts = sorted(set(report.dispatch_tools) - registered)
        assert ghosts == [], f"调度类必须是真工具: {ghosts}"

    def test_outbound_is_judged_by_destination_not_by_tool_name(self):
        """🔴 **契约变更（Flute-4 · 设计 §「对外发送的边界」）**：出站判据只看**目标通道**。

        旧口径（「带上一张自己拥有的 Story ⇒ 放行」）**已废** —— 它放行的恰恰是
        「经通信服务发往其他智能体」那条旁路。新口径：

            ✅ 人类目标（``feishu:<chat_id>``）⇒ 放行（**不再要求** Story 绑定）
            ❌ 对端目标（``flute:`` / ``<platform>:<agent>`` / ``dm:`` / 频道名）
               ⇒ 拒，**哪怕带了合法 Story**
            🔴 其余调度类（``story_flow`` 的 advance / complete）仍判「绑定已有的、
               自己拥有的 Story」—— 它们没有「目标通道」这个概念。
        """
        story_id = _owned_story()
        policy = SM.policy_for(agent=HOST, wake=dict(WAKE))

        for target in ("feishu:chat-placeholder",):
            ok, reason = policy.check_call(
                "send_message", {"target": target, "message": "汇报"}
            )
            assert (ok, reason) == (True, ""), target

        for target in (
            "flute:peer-a",          # 显式牧笛前缀
            "peer-platform:peer-a",  # agent_id 形态
            "dm:peer-a",             # 牧笛频道
            "task-queue",            # 牧笛频道名（无 ``:``）
        ):
            ok, reason = policy.check_call(
                "send_message",
                {"target": target, "message": "x", "story_id": story_id},
            )
            assert (ok, reason) == (False, SM.REASON_OUTBOUND_PEER), target

        # 其余调度类（``story_flow`` 的 advance / complete）⇒ 放行，但**逐动作**问：
        # 同一条工具里的 progress 是改状态，不在放行之列（见 ``action_granularity``）。
        for action in ("advance", "complete"):
            ok, reason = policy.check_call(
                "story_flow", {"action": action, "story_id": story_id}
            )
            assert (ok, reason) == (True, ""), (
                f"调度动作应放行（绑定自有的已有 Story）: story_flow.{action}"
            )

    def test_origin_target_is_judged_by_where_it_lands(self, monkeypatch):
        """``target='origin'`` ⇒ 看**来源**落在哪：人类 ⇒ 放行；对端 ⇒ 拒。"""
        from shepherd import origin as origin_mod

        story_id = _owned_story()
        policy = SM.policy_for(agent=HOST, wake=dict(WAKE))

        monkeypatch.setattr(origin_mod, "get_origin", lambda: "feishu:chat-placeholder")
        assert policy.check_call("send_message", {"target": "origin", "message": "汇报"}) == (
            True, "",
        )

        monkeypatch.setattr(origin_mod, "get_origin", lambda: "flute:peer-a")
        assert policy.check_call(
            "send_message", {"target": "origin", "message": "x", "story_id": story_id}
        ) == (False, SM.REASON_OUTBOUND_PEER)

        monkeypatch.setattr(origin_mod, "get_origin", lambda: "")
        assert policy.check_call("send_message", {"target": "origin", "message": "x"}) == (
            False, SM.REASON_OUTBOUND_UNKNOWN,
        ), "判不出来 ⇒ fail-closed（拒）"

    def test_a_bare_target_cannot_be_shown_to_be_human(self, monkeypatch):
        """裸名（无 ``:``）判不出通道 ⇒ **拒**（fail-closed）。

        为什么不当人类放行：同一串字符既可能是飞书 ``chat_id``，也可能是牧笛的
        ``display_name`` ⇒ 「猜中的放行」等于没有判据。拒绝文案会把该写什么讲清楚。
        """
        policy = SM.policy_for(agent=HOST, wake=dict(WAKE))
        ok, reason = policy.check_call("send_message", {"target": "peer-a", "message": "x"})
        assert (ok, reason) == (False, SM.REASON_OUTBOUND_UNKNOWN)

    async def test_peer_send_in_the_turn_is_refused_and_trailed(self, tmp_path):
        """🔴 验收①：**汇报回合内**向其他智能体发送 ⇒ **被拒 + 留痕**（含 ``chat`` 类型）。

        ``chat`` 是重点：它**不参与状态机**，因此「类型不对 ⇒ 服务端自会拦」这条
        理由对它**不成立** —— 必须由本判据拦（设计：不得因「chat 不参与状态机」而绕过）。
        """
        registry = _build_registry()
        registry.set_policy(SM.policy_for(agent=HOST, wake=dict(WAKE)))

        for flute_type in ("chat", "task", "query", "answer", "deliver"):
            out = await registry.execute(
                "send_message",
                {"target": "flute:peer-a", "message": "开个新活", "flute_type": flute_type},
            )
            assert REFUSAL_MARK in out, flute_type
            record = registry.get_tool_call_records()[-1]
            assert (record.tool_name, record.success) == ("send_message", False)
            row = SM.refusals()[-1]
            assert (row["tool"], row["reason"]) == (
                "send_message", SM.REASON_OUTBOUND_PEER,
            ), flute_type

    async def test_a_human_target_passes_the_call_level_check(self, tmp_path, monkeypatch):
        """⭐ 验收②：汇报回合内向 **home channel / 人类会话** 发送 ⇒ **放行**。

        「放行」只断言到**调用级判据**为止（不真发 —— 单测里没有出站出口，
        真发会把测试变成一次外部调用）：判据 + 「工具仍在本轮清单里」两面都贴。

        🔴 **别名同源**：``home`` 在工具里是 ``origin`` 的**别名**
        （``tools/send_message``：``target in ('origin','home','cron')`` ⇒ 一律走
        ``_send_to_origin``）⇒ 判据必须问**同一处真源**，否则「看起来像人类的
        别名」就成了把消息投给对端的旁路。因此本用例把来源设成**人类飞书会话**
        再断言放行（来源是对端 / 判不出来时逐字改为「拒」，
        见 :meth:`test_the_home_alias_is_not_a_peer_bypass`）。
        """
        from shepherd import origin as origin_mod

        monkeypatch.setattr(origin_mod, "get_origin", lambda: "feishu:chat-placeholder")

        registry = _build_registry()
        registry.set_policy(SM.policy_for(agent=HOST, wake=dict(WAKE)))

        for target in ("feishu:chat-placeholder", "origin", "home"):
            ok, reason = registry._policy_allows_call(
                "send_message", {"target": target, "message": "汇报"}
            )
            assert (ok, reason) == (True, ""), target

        offered = {t["name"] for t in registry.get_schemas()}
        assert "send_message" in offered, "汇报能力不受影响：出站工具必须仍可见"

    def test_the_home_alias_is_not_a_peer_bypass(self, monkeypatch):
        """🔴 ``home`` **不是**静态的人类通道 —— 它随来源走（别名必须同源）。

        为什么必须这样判：``home`` 与 ``origin`` 在工具里是**同一个分支**
        （都走 ``_send_to_origin``）⇒ 来源是对端时，``target='home'`` 实际会把
        正文投给**对端智能体**。若判据把 ``home`` 静态当人类放行，「换个别名」
        就成了绕过「禁发其他智能体」的旁路 —— 正是设计要拦的那条路
        （见 docs/design/story-authority.md §「对外发送的边界」：判据看**发给谁**）。
        """
        from shepherd import origin as origin_mod

        policy = SM.policy_for(agent=HOST, wake=dict(WAKE))

        for target in ("origin", "home"):
            for origin, expected in (
                ("flute:peer-a", SM.REASON_OUTBOUND_PEER),
                ("", SM.REASON_OUTBOUND_UNKNOWN),
            ):
                monkeypatch.setattr(origin_mod, "get_origin", lambda o=origin: o)
                ok, reason = policy.check_call(
                    "send_message", {"target": target, "message": "x"}
                )
                assert (ok, reason) == (False, expected), (target, origin)

    async def test_merged_story_flow_is_narrowed_per_action(self, tmp_path):
        """🔴 **本卡的核心（契约变更）**：``story_flow`` 逐**动作**判，不再整条工具收窄。

        设计 §L2 原文：**✅ 允「调度类」**（给自己拥有的、已存在的 Story 派活 ——
        这是本体的活）；❌ 不得借机开新 Story / 新会话。§3.4 合并把这个工具里的
        ``progress``（改任务状态 = 中间插一脚）与 advance / complete（调度）放到了
        同一个名字下 —— 名字级 fail-closed 只能「一起给」或「一起不给」：

          · 一起给 ⇒ 放出去的恰好是 ``progress``（**静默放宽**，危险方向）
          · 一起不给 ⇒ 连设计明文允许的调度也失去（**旧行为**：验收门 31/35，
            第四节 4 项全挂：「handler 收到: ∅」）

        ⇒ 本卡把判据降到动作级：``progress`` 拒（带归因）、advance / complete 放行
        **但必须过 ``dispatch_binding``**（「已有的、自己拥有的 Story」）。
        """
        for action, expect in (
            ("start", False),
            ("progress", False),
            ("advance", True),
            ("complete", True),
        ):
            SM.clear_refusals()
            registry = _build_registry()
            registry.set_policy(SM.policy_for(agent=HOST, wake=dict(WAKE)))
            out = await registry.execute(
                "story_flow", {"action": action, "story_id": _owned_story()}
            )
            if expect:
                assert REFUSAL_MARK not in out, (action, out)
                assert "narrowed away" not in out, (action, out)
            else:
                assert REFUSAL_MARK in out, (action, out)
                row = SM.refusals()[-1]
                assert row["tool"] == "story_flow"
                assert row["category"] == "report-or-dispatch"  # 具体归因（让模型改道）
                assert row["reason"] == SM.REASON_TURN_ACTION

    async def test_dispatch_binding_judgement_still_refuses_unknown_story(self, tmp_path):
        """调用级调度判据**在位且已上线**（不再是「给将来留的」）。

        它是「带了 story_id / 存在 / 自己拥有」三条的唯一实现，由 ``story_flow`` 的
        advance / complete 声明按名字挂上（``turn_rules=("dispatch_binding",)``）——
        本卡把它从「名字级先拦下 ''story_flow'' 的兜底」变成了**调度动作的实际闸门**。
        """
        ok, reason = SM.dispatch_binding({"story_id": "story-nope"})
        assert (ok, reason) == (False, SM.REASON_DISPATCH_UNKNOWN_STORY)

        ok2, reason2 = SM.dispatch_binding({"story_id": ""})
        assert (ok2, reason2) == (False, SM.REASON_DISPATCH_UNBOUND)

    async def test_dispatch_binding_refuses_somebody_elses_story(self, tmp_path):
        """派发权只随所有权：**别人的** Story 判不动（真 owner 判据）。"""
        other = _owned_story(owner=OTHER_HOST)
        _act_as_host(HOST)

        ok, reason = SM.dispatch_binding({"story_id": other})
        assert (ok, reason) == (False, SM.REASON_DISPATCH_NOT_OWNER)

    def test_new_story_creation_can_never_happen_in_this_turn(self):
        """「不得借机开新 Story」是**结构性**的：``story`` 的 create 动作在本轮拿不到。

        ⚠️ 契约变更（P3）：``story`` 现在**部分动作可用**（list / view / owner.view 是读）
        ⇒ 「读得到」不等于「建得了」：判据落在**动作**上（create / bind / flow_bind 全禁）。
        """
        assert SM.summary_turn_allows("story", "create") is False
        assert SM.summary_turn_allows("story", "bind") is False
        assert SM.summary_turn_allows("story", "flow_bind") is False
        assert SM.summary_turn_allows("story", "owner", {"owner_action": "transfer"}) is False
        assert SM.allowed("project_create") is False
        # 反面：读动作**是**可用的（否则「读得到」就成了空话）
        assert SM.summary_turn_allows("story", "list") is True

    async def test_a_non_dispatch_tool_never_sees_the_call_level_hook(self):
        """调用级钩子只对调度类生效（其余类别在名字级已经判完）。"""
        policy = SM.policy_for(agent=HOST, wake=dict(WAKE))
        assert policy.check_call("read_file", {"path": "/etc/hostname"}) == (True, "")

    def test_sub_action_granularity_inside_story_owner(self):
        """🔴 **二级动作**粒度：``story.owner.view``（读）与 ``transfer``（写）必须分开判。

        为什么专门贴一条：``owner`` 的外层参数叫 ``action``、内层叫 ``owner_action``
        —— 若策略只认外层 ``action``，两个子动作就会被**一起**放行或**一起**拒绝：
        一起放行 ⇒ ``transfer``（改归属）被**静默放行**；一起拒绝 ⇒ 连「查归属」都不给。
        """
        policy = SM.policy_for(agent=HOST, wake=dict(WAKE))

        ok_view, reason_view = policy.check_call(
            "story", {"action": "owner", "owner_action": "view", "story_id": "s-any"}
        )
        ok_transfer, reason_transfer = policy.check_call(
            "story",
            {"action": "owner", "owner_action": "transfer",
             "story_id": "s-any", "new_owner": "peer-a"},
        )

        assert (ok_view, reason_view) == (True, ""), "查归属是读 ⇒ 本轮可用"
        assert ok_transfer is False, "转让是写 ⇒ 本轮必须拒"
        assert reason_transfer == SM.REASON_TURN_ACTION
        assert ok_view != ok_transfer, "两个子动作的判定**必须不同**（否则就是粒度不够）"

    def test_broken_binding_judgement_denies(self, monkeypatch):
        """判据层坏掉 ⇒ 拒（fail-closed），绝不静默放行一次调度。"""
        def _boom(*args, **kwargs):
            raise RuntimeError("db unavailable")

        monkeypatch.setattr(flow_db, "get_issue_opt", _boom)
        ok, reason = SM.dispatch_binding({"story_id": "s-any"})
        assert ok is False and reason == SM.REASON_DISPATCH_NOT_OWNER

    def test_the_refusal_is_reason_specific(self):
        """拒绝文案按归因选键（说清该怎么做，模型才改得动）。"""
        SM.set_locale("zh")  # 固定文案语言 ⇒ 与 locales/zh.yaml 真源逐字对应
        try:
            policy = SM.policy_for(agent=HOST, wake=dict(WAKE))
            for reason, key in (
                # Flute-4 · 对外发送的边界（按目标通道分）
                (SM.REASON_OUTBOUND_PEER, "tool.summary_turn_outbound_peer"),
                (SM.REASON_OUTBOUND_UNKNOWN, "tool.summary_turn_outbound_unknown"),
                (SM.REASON_DISPATCH_UNBOUND, "tool.summary_turn_dispatch_unbound"),
                (SM.REASON_DISPATCH_UNKNOWN_STORY, "tool.summary_turn_dispatch_unknown_story"),
                (SM.REASON_DISPATCH_NOT_OWNER, "tool.summary_turn_dispatch_not_owner"),
            ):
                text = policy.deny_message("send_message", reason=reason)
                assert REFUSAL_MARK in text
                assert text == _zh(key, tool="send_message"), reason

            # 「发给人类」这条文案必须**说清改发哪儿**（否则模型只会反复试同一串目标）
            peer_text = policy.deny_message("send_message", reason=SM.REASON_OUTBOUND_PEER)
            for hint in ("origin", "home", "feishu:"):
                assert hint in peer_text, hint
        finally:
            SM.set_locale("en")


def _zh(key: str, **kwargs) -> str:
    from shepherd.locales import LocaleManager

    return LocaleManager("zh").t(key, **kwargs)


# ══════════════════════════════════════════════════════════════════════
# ⑥ 不回归 / ⑦ 可开关可摘除
# ══════════════════════════════════════════════════════════════════════


class TestNoRegressionAndToggles:
    def test_no_turn_means_no_policy_at_all(self):
        registry = _build_registry()
        baseline = registry.get_schemas()

        report = SM.on_inbound(agent=HOST, raw=_human_payload())
        registry.set_policy(SM.policy_if_active(agent=HOST, wake=report["policy_wake"]))

        assert registry.get_schemas() == baseline, "没有回合 ⇒ 工具集逐字不变"

    async def test_ordinary_message_still_executes_normally(self, tmp_path):
        registry = _build_registry()
        baseline = registry.get_schemas()

        report = SM.on_inbound(agent=HOST, raw=_human_payload())
        registry.set_policy(SM.policy_if_active(agent=HOST, wake=report["policy_wake"]))
        target = tmp_path / "ordinary.md"
        out = await registry.execute("write_file", {"path": str(target), "content": "普通消息"})

        assert target.read_text(encoding="utf-8") == "普通消息"
        assert REFUSAL_MARK not in out
        assert registry.get_schemas() == baseline

    def test_master_toggle_off_means_no_turn_is_entered(self, monkeypatch):
        """关总开关 ⇒ 不进回合、不收窄（回到接线前）。"""
        def _fake(path, *, agent="", base_dir=None):
            if path == SM.CONFIG_FLAG:
                return False
            raise AssertionError(f"读取了未声明的开关路径: {path}")

        for mod_name in ("shepherd.config_loader", "src.shepherd.config_loader"):
            try:
                mod = importlib.import_module(mod_name)
            except Exception:  # pragma: no cover
                continue
            monkeypatch.setattr(mod, "load_feature_flag", _fake, raising=False)

        report = SM.on_inbound(agent=HOST, raw=_wake_payload())

        assert report["entered"] is False
        assert report["policy_wake"] == {}
        assert report["exit_reason"] == SM.EXIT_DISABLED
        assert SM.open_turns() == []

    def test_narrowing_off_alone_leaves_the_marker_but_no_policy(self, monkeypatch):
        """只关收窄 ⇒ 策略为 ``None``（回到现状），标记仍留在载荷上。"""
        def _fake(path, *, agent="", base_dir=None):
            if path == SM.CONFIG_FLAG:
                return True
            if path == SM.NARROW_FLAG:
                return False
            raise AssertionError(f"读取了未声明的开关路径: {path}")

        for mod_name in ("shepherd.config_loader", "src.shepherd.config_loader"):
            try:
                mod = importlib.import_module(mod_name)
            except Exception:  # pragma: no cover
                continue
            monkeypatch.setattr(mod, "load_feature_flag", _fake, raising=False)

        report = SM.on_inbound(agent=HOST, raw=_wake_payload())

        assert report["entered"] is True, "进回合是标记那一半（不受收窄开关管）"
        assert SM.policy_if_active(agent=HOST, wake=report["policy_wake"]) is None

    def test_turn_state_is_bounded_and_resettable(self):
        """留痕有界 + 显式可清（取证不是日志系统）。"""
        for i in range(5):
            SM.enter_turn(agent=f"agent-{i}", wake=dict(WAKE), now=float(i))
        assert len(SM.open_turns()) == 5

        SM.reset_turns()

        assert SM.open_turns() == []
        assert SM.lifecycle() == []


# ══════════════════════════════════════════════════════════════════════
# ⑧ 网关接线（结构性断言：入口唯一，四条路径不许散落）
# ══════════════════════════════════════════════════════════════════════


class TestGatewayWiring:
    def test_core_routes_inbound_through_the_single_entry(self):
        src = (SM_PATH()).read_text(encoding="utf-8")
        assert "summary_mode.on_inbound(" in src
        assert "summary_mode.on_run_finished(" in src
        assert "_summary_wake = dict(_summary_inbound.get(\"policy_wake\") or {})" in src

    def test_hook_is_purely_additive(self):
        """钩子不碰回合态 ⇒ 无唤醒的 run 逐字不变（零回归的落点）。"""
        src = (SM_PATH()).read_text(encoding="utf-8")
        assert "if _summary_wake:" in src


def SM_PATH():
    from pathlib import Path

    return Path(__file__).resolve().parents[1] / "src/shepherd/gateway/core.py"



# ══════════════════════════════════════════════════════════════════════
# 验收④（Flute-4）：**被拒即失败** —— 返回必须反映真实结果（不得显示成功）
# ══════════════════════════════════════════════════════════════════════
#
# 设计依据：docs/design/story-authority.md §「被拒即失败（返回语义）」。
#
# 为什么这条和「不改道」是一对：投递被对端拒（409 对话已终态）**必须**如实回报，
# 否则调用方（模型）**无法感知** ⇒ 只会**反复重试**同一串目标
# （实测 2026-09-24：409 那一行的**下一行**就是「Response sent … ✅」——
#  两条自相矛盾的日志同时挂在现网上）。


class TestRefusalIsFailure:
    """🔴 验收④：投递被拒 ⇒ **返回失败**；成功 ⇒ 照旧报成功（两侧都贴）。"""

    @staticmethod
    def _patch_egress(monkeypatch, *, outcome):
        """把 ``_send_flute`` 的出口换成**受控出口**（判定逻辑本身逐字不变）。

        ⚠️ 必须用 ``import_module`` 拿**模块**：``from shepherd.tools import send_message``
        拿到的是**工具字典**（同名遮蔽），不是模块。
        """
        import importlib

        SEND = importlib.import_module("shepherd.tools.send_message")

        monkeypatch.setattr(SEND, "_authority_refusal", lambda *a, **kw: "")
        monkeypatch.setattr(SEND, "_get_or_create_conv_id", lambda *a, **kw: "conv-x")
        monkeypatch.setattr(SEND, "bridge_to_feishu", lambda *a, **kw: None)
        # 投递归属（设计 §3.3）：闭合型（deliver/answer/done）已**不可直发** ⇒
        # 本组用例改用仍可直发的类型打到真出口。把与「被拒即失败」判定无关的两把闸
        # 钉成放行，免得**别的用例**留下的进程级状态（入站类型 / 来源、锚点）把结果搅了。
        monkeypatch.setattr(SEND, "_a2a_intermediate_refusal", lambda *a, **kw: "")
        monkeypatch.setattr(SEND, "get_origin", lambda: "")

        if outcome == "ok":
            class _Resp:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return b'{"message_id": "om-1"}'

            monkeypatch.setattr(SEND.urllib.request, "urlopen", lambda *a, **kw: _Resp())
            return

        import io
        import urllib.error

        def _refuse(req, *a, **kw):
            raise urllib.error.HTTPError(
                req.full_url, 409, "Conflict", {},
                io.BytesIO(b'{"reason": "conversation closed"}'),
            )

        monkeypatch.setattr(SEND.urllib.request, "urlopen", _refuse)

    async def test_a_409_refusal_returns_a_failure_not_a_success(self, monkeypatch):
        """🔴 对端 409（状态机拒绝）⇒ 返回**失败原文**；**不得**出现「已发送」。

        ⚠️ 机制变更（投递归属 §3.3）：原用 `answer`（闭合型）打这条真出口；闭合型
        现在**不可直发**（在本地就被拦，根本到不了对端）。改用语义等价、仍可直发的
        会话内类型 `reply`（同属 ``_CONVERSATION_REQUIRED_TYPES``）——409 的归因
        逻辑与类型无关，本用例的靶子是**返回语义**。
        """
        import importlib

        SEND = importlib.import_module("shepherd.tools.send_message")

        self._patch_egress(monkeypatch, outcome="refused")
        out = await SEND._send_flute("peer-a", "正文", "reply", "story-1")

        assert "❌" in out, f"被拒必须是失败语义（❌）: {out!r}"
        assert "conversation closed" in out, "对端的拒绝原因必须原样带回来（可归因）"
        assert "已发送" not in out and "msg_id" not in out, f"被拒却显示了成功: {out!r}"

    async def test_a_successful_send_still_reports_success(self, monkeypatch):
        """对偶（**不回归**）：真发出去了 ⇒ 照旧报成功（两侧都不能撒谎）。"""
        import importlib

        SEND = importlib.import_module("shepherd.tools.send_message")

        self._patch_egress(monkeypatch, outcome="ok")
        out = await SEND._send_flute("peer-a", "正文", "chat", "")

        assert "❌" not in out, f"成功路径被误判成失败: {out!r}"
        assert "om-1" in out, f"成功的回执必须带上 message_id: {out!r}"
