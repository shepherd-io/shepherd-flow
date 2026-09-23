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
④ **可调度、不执行** —— 催 ⇒ 调度类放行（**绑定已有的、自己拥有的 Story**）／执行类仍被拒。
⑤ **超时可配** —— 默认 300s，改配置即改判据。
⑥ **不回归** —— 无回合 ⇒ 工具集 / 行为与改动前逐字相同。
⑦ **可开关 / 可摘除** —— 关总开关 ⇒ 不标记、不收窄、不进回合。

真件口径：驱动**真实** ``summary_mode`` / 真 ``ToolRegistry``（``_build_registry``）/
真 ``flow.db``（owner 判据）/ 真 ``story_owner`` 身份寄存器，证据落在**状态快照**、
**工具可用性与拒绝原文**、**有界留痕**上。
"""

from __future__ import annotations

import importlib
import json

import pytest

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
        for name in SM.DISPATCH_TOOLS:
            assert SM.allowed(name) is True
            assert SM.tool_category(name) == "dispatch"

    def test_the_allowlist_never_contains_an_execution_tool(self):
        """守卫：**执行类**与白名单**永不相交**（白名单是 fail-closed 的那一半）。"""
        assert SM.SUMMARY_ALLOWED & SM.EXECUTION_TOOLS == frozenset()

    def test_dispatch_is_visible_but_execution_is_not(self):
        """模型看到的清单：调度类在、执行类不在（两面都落在真 registry 上）。"""
        registry = _build_registry()
        full = {t["name"] for t in registry.get_schemas()}
        registry.set_policy(SM.policy_for(agent=HOST, wake=dict(WAKE)))
        offered = {t["name"] for t in registry.get_schemas()}

        for name in SM.DISPATCH_TOOLS:
            if name in full:
                assert name in offered, f"调度类应当可见（本体的活）: {name}"
        for name in ("write_file", "terminal", "patch", "story_create"):
            if name in full:
                assert name not in offered, f"执行类不该可见: {name}"

    def test_the_allowlist_only_names_real_tools(self):
        """守卫：白名单里的名字**必须都是真注册的工具** · Only real tool names.

        🔴 P2.5（卡片 TASK-0016）修复的正是这条：白名单曾写作 ``story_phase``
        （**文件名**），而注册名是 ``story_advance`` / ``story_complete`` ⇒
        fail-closed 静默挡住真正该放行的调度工具。字面量与注册表的漂移必须是
        **可断言的失败**，不是「看起来没事」。
        """
        registry = _build_registry()
        registered = {t["name"] for t in registry.get_schemas()}

        assert SM.allowlist_not_registered(registered) == set(), (
            "白名单里有不是真工具的名字（fail-closed 会静默挡掉真工具；拒绝文案还会"
            "把它当「本轮可用」列给模型）"
        )
        for name in sorted(SM.DISPATCH_TOOLS):
            assert name in registered, f"调度类必须是真工具: {name}"

    def test_binding_to_an_owned_existing_story_passes(self):
        story_id = _owned_story()
        policy = SM.policy_for(agent=HOST, wake=dict(WAKE))

        ok, reason = policy.check_call("send_message", {"target": "peer-a", "story_id": story_id})
        assert (ok, reason) == (True, "")
        for name in sorted(SM.DISPATCH_TOOLS - {"send_message"}):
            ok, reason = policy.check_call(name, {"story_id": story_id})
            assert (ok, reason) == (True, ""), f"调度类应放行（绑定自有的已有 Story）: {name}"

    async def test_dispatch_without_a_story_id_is_refused(self, tmp_path):
        """🔴 附加约束：不带 ``story_id`` ⇒ 拒（那等于**借机开新会话**）。"""
        registry = _build_registry()
        registry.set_policy(SM.policy_for(agent=HOST, wake=dict(WAKE)))

        out = await registry.execute("send_message", {"target": "peer-a", "message": "开个新活"})

        assert REFUSAL_MARK in out
        record = registry.get_tool_call_records()[-1]
        assert (record.tool_name, record.success) == ("send_message", False)
        trail = SM.refusals()
        assert trail[-1]["reason"] == SM.REASON_DISPATCH_UNBOUND

    async def test_dispatch_on_an_unknown_story_is_refused(self, tmp_path):
        registry = _build_registry()
        registry.set_policy(SM.policy_for(agent=HOST, wake=dict(WAKE)))

        out = await registry.execute(
            "send_message", {"target": "peer-a", "message": "x", "story_id": "story-nope"},
        )

        assert REFUSAL_MARK in out
        assert SM.refusals()[-1]["reason"] == SM.REASON_DISPATCH_UNKNOWN_STORY

    async def test_dispatch_on_somebody_elses_story_is_refused(self, tmp_path):
        """派发权只随所有权：**别人的** Story 调不动（真 owner 判据）。"""
        other = _owned_story(owner=OTHER_HOST)
        _act_as_host(HOST)
        registry = _build_registry()
        registry.set_policy(SM.policy_for(agent=HOST, wake=dict(WAKE)))

        out = await registry.execute(
            "send_message", {"target": "peer-a", "message": "x", "story_id": other},
        )

        assert REFUSAL_MARK in out
        assert SM.refusals()[-1]["reason"] == SM.REASON_DISPATCH_NOT_OWNER

    def test_new_story_creation_can_never_happen_in_this_turn(self):
        """「不得借机开新 Story」是**结构性**的：story_create 根本不在白名单里。"""
        assert SM.allowed("story_create") is False
        assert SM.allowed("project_create") is False

    async def test_a_non_dispatch_tool_never_sees_the_call_level_hook(self):
        """调用级钩子只对调度类生效（其余类别在名字级已经判完）。"""
        policy = SM.policy_for(agent=HOST, wake=dict(WAKE))
        assert policy.check_call("read_file", {"path": "/etc/hostname"}) == (True, "")

    def test_broken_binding_judgement_denies(self, monkeypatch):
        """判据层坏掉 ⇒ 拒（fail-closed），绝不静默放行一次调度。"""
        def _boom(*args, **kwargs):
            raise RuntimeError("db unavailable")

        monkeypatch.setattr(flow_db, "get_story_opt", _boom)
        ok, reason = SM.dispatch_binding({"story_id": "s-any"})
        assert ok is False and reason == SM.REASON_DISPATCH_NOT_OWNER

    def test_the_refusal_is_reason_specific(self):
        """拒绝文案按归因选键（说清该怎么做，模型才改得动）。"""
        SM.set_locale("zh")  # 固定文案语言 ⇒ 与 locales/zh.yaml 真源逐字对应
        try:
            policy = SM.policy_for(agent=HOST, wake=dict(WAKE))
            text = policy.deny_message("send_message", reason=SM.REASON_DISPATCH_UNBOUND)
            assert REFUSAL_MARK in text
            assert "story_id" in text
            assert _zh("tool.summary_turn_dispatch_unbound", tool="send_message") == text
            for reason, key in (
                (SM.REASON_DISPATCH_UNKNOWN_STORY, "tool.summary_turn_dispatch_unknown_story"),
                (SM.REASON_DISPATCH_NOT_OWNER, "tool.summary_turn_dispatch_not_owner"),
            ):
                assert policy.deny_message("story_advance", reason=reason) == _zh(
                    key, tool="story_advance",
                )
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
