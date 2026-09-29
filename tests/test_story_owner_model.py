"""Story 所有者模型 · 根治「谁有权开新会话」（P0 · 设计 §L2.5）.

## 设计裁定（用户审定原文要点）

    ① 每条 Story 必须明确 ``owner``（有且仅有一个智能体）
    ② 只有 owner 可以调度（派发 / 拆解 / 推进）
    ③ 🔴 owner 必须是「**本体**」—— 分身不得担任 owner
    ④ 🔴 owner 可转让，但**只由「人类显式指定」触发**（本体自行转让 ⇒ 不生效）

    由此推出的根治点:
      ⇒ 只有「本体」能创建新 Story / 开新会话
      ⇒ 分身与其他智能体：无创建权、无派发权、无 owner 资格
      ⇒ 回声链在「谁能开新会话」这一点上，从源头被切断

## 本文件守的不变式（删掉防线必须报红）

① **owner 唯一性** —— 单值列 ⇒ 同一时刻只有一个 owner；分身形态**落不了库**
② **非 owner 派发被拒** —— 且**留痕**（被拒必须可审计，否则等于没拦）
③ **分身无创建权 / 无开新会话权** —— 工具层被拒（``story(action="create")`` / 牧笛 ``task``）
④ **转让仅人类显式指定** —— 触发来源 = **入站通道**（模型改不了它），分身形态的对象也被拒
⑤ **开关可摘除** —— 关掉任一开关 ⇒ **逐字回到接线前**（不登记 / 不判定 / 不拒绝）

真件口径：驱动**真实**模块（``flow/story_owner`` ＋ 真 ``flow.db`` ＋ 真工具 handler），
证据落在 **DB 行**（``flow_stories.owner`` / ``story_owner_log``）与**工具回话 JSON**。
"""

from __future__ import annotations

import importlib
import json

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import story_owner as O
from shepherd.gateway import outbound_identity as OI
from shepherd.tools.send_message import _authority_refusal
from shepherd.tools import story as story_create_tool
from shepherd.tools import story as story_ownership_tool
from shepherd.tools import story_flow as story_phase_tool

HOST = "muyangren"
OTHER_HOST = "other-agent"
PEER = "flute-peer"

#: 具现形态的两种写法（归属编号 / 署名）—— 都**不得**成为所有者
INCARNATION_SHAPES = (f"{HOST}#3", f"牧羊人·3号")


# ══════════════════════════════════════════════════════════════════════
# fixtures · 身份与库
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _identity_reset(monkeypatch):
    """每条用例前把**进程级身份**复位（归属 / 署名 / 通道）.

    ⚠️ ``bind_host`` / ``bind_channel`` 的语义是「空串不覆盖」（幂等置位），
    所以复位只能直接改模块属性 —— 不能靠再 bind 一次空串。
    """
    for name in ("shepherd.gateway.outbound_identity", "src.shepherd.gateway.outbound_identity"):
        try:
            mod = importlib.import_module(name)
        except Exception:  # pragma: no cover - src.* 别名可选
            continue
        monkeypatch.setattr(mod, "_host", "", raising=False)
        monkeypatch.setattr(mod, "_byline", "", raising=False)
        monkeypatch.setattr(mod, "_channel", "", raising=False)
    yield


def _act_as_host(name: str = HOST, channel: str = "human") -> None:
    """成为**本体**（无号）· Act as the host agent."""
    OI.bind_host(name)
    OI.clear()
    OI.bind_channel(channel)


def _act_as_incarnation(name: str = HOST, number: int = 3, channel: str = "system") -> str:
    """成为**分身**（有号）· Act as an incarnation；返回署名."""
    return OI.set_avatar(name, number) or OI.bind_channel(channel)


@pytest.fixture
def story() -> str:
    """一条**已登记所有者**的 Story（本体 ``HOST`` 开的）."""
    flow_db.ensure_schema()
    _act_as_host()
    return flow_db.create_story(
        title="搭建验收流水线", content="正文", owner=HOST,
        created_by_incarnation=f"{HOST}#3",
    ).id


@pytest.fixture(autouse=True)
def _schema():
    """建表（conftest 只把 DB_PATH 指向临时文件，表要自己建 —— 与生产同一条路径）."""
    flow_db.ensure_schema()
    yield


def _owner_row(story_id: str) -> str:
    """库里那一行的 ``owner``（**读库，不读缓存**）."""
    story_obj = flow_db.get_story_opt(story_id)
    return (getattr(story_obj, "owner", "") or "").strip()


def _refusals(action: str = "", story_id: str = "") -> list[dict]:
    """留痕里的**被拒**记录（验收要的就是「有人试过、被挡住了」）."""
    rows = O.events(story_id) if story_id else O.events()
    return [r for r in rows if not r["allowed"] and (not action or r["action"] == action)]


# ══════════════════════════════════════════════════════════════════════
# ① 取值空间：分身形态不是「另一个值」，而是**非法值**
# ══════════════════════════════════════════════════════════════════════

class TestOwnerValueSpace:
    @pytest.mark.parametrize("value", INCARNATION_SHAPES)
    def test_host_form_rejects_every_incarnation_shape(self, value):
        assert O.is_host_form(value) is False

    @pytest.mark.parametrize("value", ["", "   ", None, 3, []])
    def test_host_form_rejects_non_strings_and_empties(self, value):
        assert O.is_host_form(value) is False

    def test_host_form_accepts_plain_agent_id(self):
        assert O.is_host_form(HOST) is True

    @pytest.mark.parametrize("value", INCARNATION_SHAPES)
    def test_normalize_folds_incarnation_to_unregistered(self, value):
        """分身形态归一到「未登记」—— 落库等于让分身拿到派发权."""
        assert O.normalize_owner(value) == O.OWNER_UNKNOWN

    def test_derive_owner_from_creator_takes_host_part_only(self):
        """历史行回填：``muyangren#3`` ⇒ 本体 ``muyangren``（机械截取，不猜）."""
        assert O.derive_owner_from_creator(f"{HOST}#3") == HOST
        for unknown in ("human", "timer", "", "custom-mark"):
            assert O.derive_owner_from_creator(unknown) == O.OWNER_UNKNOWN


# ══════════════════════════════════════════════════════════════════════
# ① 验收 1 · owner 唯一性（单值列 + 分身落不了库）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion1OwnerUniqueness:
    def test_claim_by_incarnation_shape_is_refused_and_leaves_column_empty(self):
        """🔴 分身形态登记 ⇒ **不写库** ＋ 留痕（拒绝是看得见的）."""
        flow_db.ensure_schema()
        sid = flow_db.create_story(title="未登记", content="x").id
        _act_as_incarnation()

        written = O.claim_owner(sid, agent=f"{HOST}#3")

        assert written == O.OWNER_UNKNOWN
        assert _owner_row(sid) == ""                       # 库里没有分身形态
        refusals = _refusals(O.ACTION_CLAIM, sid)
        assert len(refusals) == 1
        assert refusals[0]["new_owner"] == f"{HOST}#3"     # 原文留痕（可审计）

    def test_owner_of_never_accepts_an_incarnation_shaped_row(self):
        """即使库里被塞了脏数据（分身形态），读方也**不接受**它."""
        flow_db.ensure_schema()
        sid = flow_db.create_story(title="脏数据", content="x").id
        flow_db.set_story_owner(sid, f"{HOST}#3")          # 绕过判定直写（模拟历史脏数据）

        assert O.owner_of(sid) == O.OWNER_UNKNOWN           # 不接受 ⇒ 未登记

    def test_only_one_owner_at_a_time(self, story):
        """转让 = **单值覆盖** ⇒ 同一时刻只有一个（不是并存两个）."""
        _act_as_host()
        assert O.transfer_owner(story, OTHER_HOST, trigger=O.TRIGGER_HUMAN).allowed
        assert _owner_row(story) == OTHER_HOST

        assert O.transfer_owner(story, HOST, trigger=O.TRIGGER_HUMAN).allowed
        assert _owner_row(story) == HOST                    # 旧 owner 已被覆盖

        report = O.uniqueness_report()
        assert report["multi_owner"] == 0                   # 结构上不可能有两个
        assert report["invalid_owner"] == 0                 # 库里无分身形态
        assert report["holders"] == {HOST: 1}


# ══════════════════════════════════════════════════════════════════════
# ② / ③ 验收 3 · 分身无创建权（源头切断「谁有权开新会话」）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion3IncarnationMayNotCreate:
    def test_may_create_story_refuses_incarnation_with_audit(self):
        _act_as_incarnation(channel="system")

        judge = O.may_create_story()

        assert judge.allowed is False
        assert "分身无创建权" in judge.reason
        rows = _refusals(O.ACTION_CREATE)
        assert len(rows) == 1
        assert rows[0]["actor_by"] == OI.by()               # 是**谁**试的（署名）
        assert rows[0]["actor_host"] == HOST                # 归属仍是本体

    def test_may_create_story_allows_host(self):
        _act_as_host()
        assert O.may_create_story().allowed is True

    async def test_story_create_tool_refuses_incarnation_story(self):
        """工具层被拒 ＋ **什么都没建**（拒绝的语义 = 什么都没发生）."""
        _act_as_incarnation(channel="system")
        before = _story_count()

        raw = await story_create_tool.handler(action="create", entity="story", title="分身自己开的新活")

        payload = json.loads(raw)
        assert payload["refused"] is True
        assert payload["reason"] == O.REASON_CREATE_INCARNATION
        assert payload["hint"]                                # 拒绝必须带「为什么」
        assert _story_count() == before                       # 库里没有新 Story

    async def test_story_create_tool_allows_host(self):
        _act_as_host()
        raw = await story_create_tool.handler(action="create", entity="story", title="本体开的新活")
        payload = json.loads(raw)
        assert "error" not in payload or "Ownership" not in str(payload.get("error", ""))
        assert _story_count() == 1

    def test_flute_new_conversation_gate_refuses_incarnation(self):
        """牧笛出站：``task`` = **开新会话**（新 conv id 的生成点）⇒ 分身被拒."""
        _act_as_incarnation(channel="system")

        for msg_type in ("task", "request", "query"):
            refusal = _authority_refusal(msg_type, story_id="")
            assert refusal, f"{msg_type} 是「开新会话」，分身必须被拒"
            assert "分身无创建权" in refusal

    def test_flute_reply_types_are_not_gated(self):
        """回复类（feedback/deliver/…）**不**走创建闸 —— 执行者照旧能交付."""
        _act_as_incarnation(channel="system")
        for msg_type in ("feedback", "deliver", "reply", "done", "answer", "chat"):
            assert _authority_refusal(msg_type, story_id="") == ""

    def test_flute_task_on_someone_elses_story_is_refused(self, story):
        """带 ``story_id`` 的 ``task`` = **派发**；两条判据各自的说法都要对得上."""
        # ① 分身：创建闸先拒（源头那条 —— 它连新会话都不该开）
        _act_as_incarnation(channel="system")
        assert "分身无创建权" in _authority_refusal("task", story_id=story)

        # ② 不是所有者的**本体**：创建权它有，但派发权跟着所有权 ⇒ 被拒
        _act_as_host(OTHER_HOST)
        assert "非所有者无派发权" in _authority_refusal("task", story_id=story)


def _story_count() -> int:
    import sqlite3

    conn = sqlite3.connect(flow_db.DB_PATH)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM flow_stories").fetchone()[0])
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════
# ② 验收 2 · 非 owner 派发被拒（＋留痕）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion2NonOwnerDispatchRefused:
    def test_incarnation_may_not_dispatch_even_on_its_own_run(self, story):
        """🔴 分身对这一条**只能** feedback / deliver —— 调度权与执行权不共存于一件事."""
        _act_as_incarnation(channel="system")

        judge = O.may_dispatch(story)

        assert judge.allowed is False
        assert judge.reason == O.REASON_DISPATCH_INCARNATION
        rows = _refusals(O.ACTION_DISPATCH, story)
        assert len(rows) == 1 and rows[0]["actor_by"] == OI.by()

    def test_other_host_may_not_dispatch_someone_elses_story(self, story):
        """**通信能力 ≠ 调度权限**：不是所有者的本体也派不动."""
        _act_as_host(OTHER_HOST)

        judge = O.may_dispatch(story)

        assert judge.allowed is False
        assert judge.reason == O.REASON_DISPATCH_NOT_OWNER
        assert judge.owner == HOST
        rows = _refusals(O.ACTION_DISPATCH, story)
        assert len(rows) == 1 and rows[0]["prev_owner"] == HOST

    def test_owner_may_dispatch(self, story):
        _act_as_host()
        judge = O.may_dispatch(story)
        assert judge.allowed is True and judge.owner == HOST

    def test_unregistered_owner_keeps_hosts_working(self):
        """历史行（未登记）⇒ 本体**放行** —— 保守分支偏「不冻死存量 Story」."""
        flow_db.ensure_schema()
        sid = flow_db.create_story(title="历史行", content="x").id   # owner 留空
        _act_as_host()
        assert O.may_dispatch(sid).allowed is True

    async def test_story_create_phase_refused_for_non_owner(self, story):
        """拆解 = 派发 ⇒ 非所有者**建不了** Phase（且没建出来）."""
        _act_as_host(OTHER_HOST)
        raw = await story_create_tool.handler(action="create", 
            entity="phase", title="Phase 1", story_id=story,
        )
        payload = json.loads(raw)
        assert payload["refused"] is True
        assert payload["reason"] == O.REASON_DISPATCH_NOT_OWNER
        assert flow_db.get_story_phases(story) == []

    async def test_advance_and_complete_refuse_incarnation(self, story):
        """推进 / 完成 = 调度动作（§L2.5「派发 / 拆解 / **推进**」）."""
        _act_as_incarnation(channel="system")

        for raw in (
            await story_phase_tool.advance_handler(story),
            await story_phase_tool.complete_handler(story),
        ):
            payload = json.loads(raw)
            assert payload["refused"] is True
            assert payload["reason"] == O.REASON_DISPATCH_INCARNATION


# ══════════════════════════════════════════════════════════════════════
# ④ 验收 4 · 转让仅「人类显式指定」触发
# ══════════════════════════════════════════════════════════════════════

class TestCriterion4HumanOnlyTransfer:
    def test_agent_triggered_transfer_has_no_effect(self, story):
        """本体**自行**转让 ⇒ 不生效（那正是回声链里发生过的事）."""
        _act_as_host()

        decision = O.transfer_owner(story, OTHER_HOST, trigger=O.TRIGGER_AGENT)

        assert decision.allowed is False
        assert decision.reason == O.REASON_TRANSFER_NOT_HUMAN
        assert _owner_row(story) == HOST                    # 库里没变
        rows = _refusals(O.ACTION_TRANSFER, story)
        assert len(rows) == 1 and rows[0]["trigger"] == O.TRIGGER_AGENT

    @pytest.mark.parametrize(
        "trigger", (O.TRIGGER_AGENT, O.TRIGGER_TIMER, O.TRIGGER_SYSTEM, "", "Human"),
    )
    def test_only_the_exact_human_trigger_works(self, story, trigger):
        _act_as_host()
        assert O.transfer_owner(story, OTHER_HOST, trigger=trigger).allowed is False
        assert _owner_row(story) == HOST

    def test_human_triggered_transfer_takes_effect(self, story):
        _act_as_host()
        decision = O.transfer_owner(story, OTHER_HOST, trigger=O.TRIGGER_HUMAN)
        assert decision.allowed is True
        assert _owner_row(story) == OTHER_HOST
        rows = [r for r in O.events(story) if r["allowed"] and r["action"] == O.ACTION_TRANSFER]
        assert rows and rows[0]["trigger"] == O.TRIGGER_HUMAN

    @pytest.mark.parametrize("target", INCARNATION_SHAPES)
    def test_transfer_target_must_be_a_host(self, story, target):
        """转让对象也必须是本体 —— 否则「转让」就是分身拿权的后门."""
        _act_as_host()
        decision = O.transfer_owner(story, target, trigger=O.TRIGGER_HUMAN)
        assert decision.allowed is False
        assert decision.reason == O.REASON_TRANSFER_TARGET_INCARNATION
        assert _owner_row(story) == HOST

    def test_transfer_of_missing_story_does_not_create_a_row(self):
        _act_as_host()
        before = _story_count()
        decision = O.transfer_owner("story-does-not-exist", OTHER_HOST, trigger=O.TRIGGER_HUMAN)
        assert decision.allowed is False
        assert "Story 不存在" in decision.reason
        assert _story_count() == before                     # 不静默造行

    async def test_tool_trigger_source_is_the_inbound_channel(self, story, monkeypatch):
        """🔴 判据是**入站通道**（网关置位），不是模型自述 —— 模型改不了它."""
        # ① 智能体通道（牧笛）⇒ 工具转让被拒
        _act_as_host(channel="system")
        raw = await story_ownership_tool.handler(action="owner", owner_action="transfer", story_id=story, new_owner=OTHER_HOST,
        )
        payload = json.loads(raw)
        assert payload["allowed"] is False
        assert payload["trigger_source"] == O.TRIGGER_AGENT
        assert _owner_row(story) == HOST

        # ② 通道未知（定时 / 单测）⇒ 保守：不视为人类指定
        monkeypatch.setattr(OI, "_channel", "", raising=False)
        raw = await story_ownership_tool.handler(action="owner", owner_action="transfer", story_id=story, new_owner=OTHER_HOST,
        )
        assert json.loads(raw)["allowed"] is False
        assert _owner_row(story) == HOST

        # ③ 人类通道 ⇒ 生效
        _act_as_host(channel="human")
        raw = await story_ownership_tool.handler(action="owner", owner_action="transfer", story_id=story, new_owner=OTHER_HOST,
        )
        payload = json.loads(raw)
        assert payload["allowed"] is True
        assert payload["trigger_source"] == O.TRIGGER_HUMAN
        assert _owner_row(story) == OTHER_HOST              # created_by 未被改写
        after = flow_db.get_story_opt(story)
        assert after is not None
        assert after.created_by_incarnation == f"{HOST}#3"

    async def test_view_action_is_read_only(self, story):
        _act_as_host()
        raw = await story_ownership_tool.handler(action="owner", owner_action="view", story_id=story)
        payload = json.loads(raw)
        assert payload["owner"] == HOST
        assert payload["may_dispatch"]["allowed"] is True
        assert _owner_row(story) == HOST


# ══════════════════════════════════════════════════════════════════════
# 登记点 · 创建时自动登记所有者（真实 trigger 路径）
# ══════════════════════════════════════════════════════════════════════

class TestOwnerIsRegisteredOnCreation:
    def test_trigger_story_registers_the_host_as_owner(self):
        from shepherd.flow import trigger as story_trigger

        flow_db.ensure_schema()
        _act_as_host(channel="human")

        result = story_trigger.trigger_story(
            story_trigger.StoryTrigger(
                source_type="human", title="人类提的需求", content="正文",
                created_by_incarnation=f"{HOST}#3",
            )
        )

        assert _owner_row(result.story_id) == HOST           # 所有者 = 本体（不是 #3）
        created = flow_db.get_story_opt(result.story_id)
        assert created is not None
        assert created.created_by_incarnation == f"{HOST}#3"
        rows = [r for r in O.events(result.story_id) if r["action"] == O.ACTION_CLAIM]
        assert rows and rows[0]["allowed"] == 1

    def test_trigger_story_from_flute_request_registers_the_host(self):
        """上游 ``request`` 落地成 Story（需求方有权定义需求）—— 所有者仍是本体."""
        from shepherd.flow import trigger as story_trigger

        flow_db.ensure_schema()
        _act_as_host(channel="system")

        result = story_trigger.trigger_story(
            story_trigger.StoryTrigger(
                source_type="flute-request", title="上游需求", content="正文",
                reply_channel="flute", source_ref="conv-1",
            )
        )

        assert _owner_row(result.story_id) == HOST


# ══════════════════════════════════════════════════════════════════════
# ⑤ 可摘除 · 关掉开关 ⇒ 逐字回到接线前
# ══════════════════════════════════════════════════════════════════════

class TestTogglesRestorePreWiringBehaviour:
    @pytest.fixture
    def _flags_off(self, monkeypatch):
        import shepherd.config_loader as cfg

        monkeypatch.setattr(cfg, "load_feature_flag", lambda path, agent="": False,
                            raising=False)

    def test_creation_guard_off_lets_incarnation_create(self, _flags_off):
        _act_as_incarnation(channel="system")
        judge = O.may_create_story()
        assert judge.allowed is True
        assert judge.extra.get("toggle") == "off"

    def test_owner_model_off_lets_non_owner_dispatch(self, story, _flags_off):
        _act_as_host(OTHER_HOST)
        judge = O.may_dispatch(story)
        assert judge.allowed is True and judge.extra.get("toggle") == "off"

    def test_human_only_transfer_off_restores_agent_transfer(self, story, _flags_off):
        _act_as_host()
        judge = O.transfer_owner(story, OTHER_HOST, trigger=O.TRIGGER_AGENT)
        assert judge.allowed is True
        assert _owner_row(story) == OTHER_HOST

    async def test_tool_level_gate_also_off(self, _flags_off):
        _act_as_incarnation(channel="system")
        raw = await story_create_tool.handler(action="create", entity="story", title="关开关后可以建")
        assert "Ownership" not in json.dumps(json.loads(raw), ensure_ascii=False)
        assert _story_count() == 1

    def test_switches_are_declared_in_the_single_source_of_defaults(self):
        """开关默认值**只**写在 DEFAULT_CONFIG（配置项必须先声明）."""
        from shepherd.config_loader import DEFAULT_CONFIG

        assert DEFAULT_CONFIG["flow"]["story"]["owner_model"] is True
        assert DEFAULT_CONFIG["flow"]["story"]["creation_guard"] is True
        assert DEFAULT_CONFIG["flow"]["story"]["human_only_transfer"] is True

    def test_bad_switch_value_is_reported_not_silently_dropped(self):
        """拼错的开关名 / 非布尔值 ⇒ **报错**（静默回退 = 实际生效的是另一个开关）."""
        from shepherd.config_loader import load_feature_flag

        with pytest.raises(ValueError):
            load_feature_flag("flow.story.does_not_exist")
