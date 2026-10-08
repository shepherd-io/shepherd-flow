"""A2A 入站闸硬化（上）· Card ``t_xxxxxxxx`` —— F3 / F1 / F2.

依据 · Design: docs/design/story-authority.md §十四（入站通道判定与物化 Story 的归置）
§14.1 / §14.2 / §14.3 / §14.4:
F3 入站通道分类**双信号**（判不出 ⇒ **fail-closed**）＋ F1 入站 request 建 Story 的
**创建留痕**与**归置**（超时归档）＋ F2 ``claim_owner`` 的**分身判据**（发起方不得是分身）。

## 本文件守的不变式（删掉防线必须报红）

- **F3**：通道分类**双信号**（载荷 **或** ``chat_id`` 的 ``flute:`` 前缀）；
  判不出时按 ``system``（**fail-closed**）—— 一条丢了载荷的牧笛帧**不得**
  降级成 ``human``（那等于把「本体身份」白送 ⇒ 创建权放行）
- **F1**：入站 request 物化的 Story 有 **create 留痕且带 story_id**；
  被拒后不得**永久 open**（超时归档 = 明确归宿）
- **F2**：``claim_owner`` 由**分身**发起 ⇒ 拒绝 ＋ 留痕，且**一行状态都不改**；
  本体 claim 逐字不变

真件口径：驱动**真实**模块（``gateway.core`` 分类器 ＋ ``flow.story_owner``
＋ 真 ``flow.db``），证据落在 **DB 行**（``flow_stories`` / ``story_owner_log``）
与分类器返回值 —— 不做字符串 grep。
"""

from __future__ import annotations

import importlib
import json

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import story_owner as O
from shepherd.flow import trigger as story_trigger
from shepherd.gateway import outbound_identity as OI
from shepherd.gateway.adapter_base import InboundMessage
from shepherd.gateway.core import _inbound_channel, _system_waker
from shepherd.flow import avatar_lifecycle as AL
from shepherd.flow import avatar_wake as AW

HOST = "muyangren"
PEER = "shepherd:peer-a"

#: 桥接层（``run_feishu._on_flute_message``）给牧笛帧落的 chat_id 形态
FLUTE_CHAT = f"flute:dm:{PEER}:{HOST}"


# ══════════════════════════════════════════════════════════════════════
# fixtures · 身份与库
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _identity_reset(monkeypatch):
    """每条用例前把**进程级身份**复位（归属 / 署名 / 通道）。

    ``bind_host`` / ``bind_channel`` 是「空串不覆盖」的幂等置位 ⇒ 复位只能
    直接改模块属性（与 ``tests/test_story_owner_model.py`` 同款）。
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


@pytest.fixture(autouse=True)
def _schema():
    flow_db.ensure_schema()
    yield


def _flute_raw(conv: str = "conv-1") -> dict:
    """牧笛入站载荷（桥接层塞进 ``raw_payload`` 的那一份）。"""
    return {
        "_flute_original": {
            "type": "request",
            "sender": PEER,
            "conversation_id": conv,
        }
    }


def make_msg(**overrides) -> InboundMessage:
    """飞书形态的入站（默认 = 人类通道）。"""
    defaults: dict = {
        "platform": "feishu",
        "message_id": "msg_001",
        "user_id": "ou_user1",
        "chat_id": "oc_chat1",
        "chat_type": "dm",
        "content": "hello",
    }
    defaults.update(overrides)
    return InboundMessage(**defaults)


def _rows(action: str = "", story_id: str = "") -> list[dict]:
    """留痕行（可只筛动作 / Story）。"""
    rows = O.events(story_id) if story_id else O.events()
    return [r for r in rows if not action or r["action"] == action]


def _owner_row(story_id: str) -> str:
    story = flow_db.get_story_opt(story_id)
    return (getattr(story, "owner", "") or "").strip()


def _status_row(story_id: str) -> str:
    story = flow_db.get_story_opt(story_id)
    return (getattr(story, "status", "") or "").strip()


# ══════════════════════════════════════════════════════════════════════
# F3 · 入站通道分类：双信号 ＋ 判不出时 fail-closed
# ══════════════════════════════════════════════════════════════════════

class TestF3ChannelClassification:
    def test_payload_alone_is_system(self):
        """① 带 ``_flute_original`` 载荷 ⇒ ``system``（原有信号，不许回归）。"""
        msg = make_msg(raw_payload=_flute_raw())

        assert _inbound_channel(msg) == AL.CHANNEL_SYSTEM
        assert _system_waker(msg) == AW.WAKER_FLUTE

    def test_flute_chat_prefix_alone_is_system_not_downgraded(self):
        """② **无载荷** ＋ ``chat_id`` 带 ``flute:`` 前缀 ⇒ **不降级**（新增信号）。

        这正是 F3 实证的那一条：投递层（``_inbound_platform``）靠前缀认得出
        是牧笛，通道层若不认，这一帧就被判成 ``human`` = 「本体」。
        """
        msg = make_msg(chat_id=FLUTE_CHAT, raw_payload={})

        assert _inbound_channel(msg) == AL.CHANNEL_SYSTEM, \
            "丢了载荷的牧笛帧被判成 human ⇒ 创建权判据静默放行"
        assert _system_waker(msg) == AW.WAKER_FLUTE

    def test_plain_feishu_and_cli_are_human(self):
        """③ 普通飞书 / CLI 入站 ⇒ ``human``（人类通道**无**唤醒源）。"""
        for platform in ("feishu", "cli"):
            msg = make_msg(platform=platform)
            assert _inbound_channel(msg) == AL.CHANNEL_HUMAN
            assert _system_waker(msg) == ""

    def test_flute_platform_string_is_system(self):
        """适配器直连（未经桥接）时自报 ``platform='flute'`` ⇒ ``system``。"""
        msg = make_msg(platform="flute", chat_id="dm:peer")

        assert _inbound_channel(msg) == AL.CHANNEL_SYSTEM

    def test_unclassifiable_inbound_falls_to_system_with_warning(self, caplog):
        """判不出（平台字段不可用）⇒ **保守按 system** ＋ 告警（不静默 fail-open）。"""
        msg = make_msg(platform=None, chat_id="")

        with caplog.at_level("WARNING", logger="shepherd.gateway.core"):
            channel = _inbound_channel(msg)

        assert channel == AL.CHANNEL_SYSTEM, "判不出时降级成 human = 把本体身份白送"
        assert any("判不出" in r.message for r in caplog.records), \
            "保守分支必须**告警**（默默 fail-open 正是 F3 的病）"

    def test_classifier_is_two_signal_like_the_delivery_layer(self):
        """与投递层**同源**：同一个 ``flute:`` 前缀常量、同一个判据顺序。"""
        from shepherd.gateway import core as gateway_core

        # 两条判据共用模块级前缀常量（不是各写一份字面量）
        assert gateway_core._FLUTE_CHAT_PREFIX == "flute:"

        # 前缀 + 载荷缺失 ⇒ 两层判读一致（都认牧笛）
        msg = make_msg(chat_id=FLUTE_CHAT, raw_payload={})
        assert gateway_core._inbound_platform(msg) == "flute"
        assert _inbound_channel(msg) == AL.CHANNEL_SYSTEM

    def test_prefix_only_frame_may_not_create_story(self):
        """⭐ F3 的落点：② 情形下 **创建权闸不放行**。

        走网关的真实接线顺序（``_wake_avatar_incarnation`` 的置位四步）：
        绑归属 → 绑通道 → 清署名 → 真具现出号数 ⇒ 本条入站是**分身**在说话,
        ``may_create_story()`` 必须拒。
        """
        msg = make_msg(chat_id=FLUTE_CHAT, raw_payload={})

        # 网关置位（``gateway/core.py::_wake_avatar_incarnation``）
        channel = _inbound_channel(msg)
        OI.bind_host(HOST)
        OI.bind_channel(channel)
        OI.clear()
        assert _system_waker(msg) == AW.WAKER_FLUTE
        byline = OI.set_avatar(HOST, 3)          # 真的具现出号数 ⇒ 有署名

        judge = O.may_create_story()

        assert judge.allowed is False, "通道层降级成 human ⇒ 这一条会放行创建权"
        refusals = [r for r in _rows(O.ACTION_CREATE) if not r["allowed"]]
        assert refusals and refusals[0]["actor_by"] == byline


# ══════════════════════════════════════════════════════════════════════
# F2 · claim_owner：发起方是分身 ⇒ 拒绝 + 留痕（一行状态都不改）
# ══════════════════════════════════════════════════════════════════════

def _bare_story(title: str = "未登记") -> str:
    """一条**未登记所有者**的 Story（直建，不经触发源）。"""
    flow_db.ensure_schema()
    return flow_db.create_story(title=title, content="x").id


def _intake_story() -> str:
    """走**真触发源**物化一条入站 request 的 Story（返回 story_id）。"""
    result = story_trigger.trigger_story(story_trigger.StoryTrigger(
        source_type=story_trigger.SOURCE_FLUTE_REQUEST,
        title="上游需求", content="正文", reply_channel="flute",
        source_ref=f"{PEER}|conv-f1",
    ))
    return result.story_id


class TestF2ClaimOwnerIncarnation:
    def test_incarnation_caller_is_refused_and_changes_nothing(self):
        """🔴 只看「候选字符串」是本体形态不够 —— **发起方**是分身也不许登记。

        （旧状：``claim_owner`` 不检查调用方 ⇒ 分身完成登记并留痕 ``allowed=1``
        —— ``story_owner_log`` id 192/194 就是这个形态。）
        """
        sid = _bare_story()
        OI.bind_host(HOST)
        OI.clear()
        byline = OI.set_avatar(HOST, 37)          # 分身在场

        written = O.claim_owner(sid)              # 候选 = act.host（**本体形态**！）

        assert written == O.OWNER_UNKNOWN
        assert _owner_row(sid) == "", "拒绝的语义 = 什么都没发生（一行都不许改）"
        claims = _rows(O.ACTION_CLAIM, sid)
        assert len(claims) == 1
        assert claims[0]["allowed"] == 0
        assert claims[0]["actor_by"] == byline
        assert claims[0]["reason"] == O.REASON_CLAIM_INCARNATION

    def test_host_caller_behaviour_is_unchanged(self):
        """本体 claim 逐字不变（回归面）。"""
        sid = _bare_story()
        OI.bind_host(HOST)
        OI.clear()
        OI.bind_channel("human")

        written = O.claim_owner(sid)

        assert written == HOST
        assert _owner_row(sid) == HOST
        claims = _rows(O.ACTION_CLAIM, sid)
        assert len(claims) == 1 and claims[0]["allowed"] == 1
        assert claims[0]["actor_by"] == ""

    def test_intake_path_never_logs_an_incarnation_claim(self):
        """入站物化路径（当时在跑的是分身）不留「分身登记成功」的痕迹。"""
        OI.bind_host(HOST)
        OI.clear()
        OI.set_avatar(HOST, 39)

        sid = _intake_story()

        assert _owner_row(sid) == HOST                    # 所有者照旧登记（本体）
        claims = _rows(O.ACTION_CLAIM, sid)
        assert claims and claims[0]["allowed"] == 1
        assert claims[0]["actor_by"] == "", "登记不许记在分身名下（F2 的病根）"
        bylined = [r for r in _rows(O.ACTION_CREATE) if r["allowed"] and r["actor_by"]]
        assert bylined == [], "allowed 的创建 / 登记动作恒为本体（actor_by 为空）"


# ══════════════════════════════════════════════════════════════════════
# F1① · 入站物化路径补 create 留痕（带 story_id）
# ══════════════════════════════════════════════════════════════════════

class TestF1CreationTrace:
    def test_flute_request_creation_leaves_a_linked_create_trace(self):
        """⭐ 入站 request 建的 Story **有 create 留痕且 story_id 非空**。"""
        OI.bind_host(HOST)
        OI.clear()
        OI.set_avatar(HOST, 39)

        sid = _intake_story()

        creates = [r for r in _rows(O.ACTION_CREATE, sid)]
        assert len(creates) == 1, "入站物化只该有一条 create 行（带上 story_id）"
        assert creates[0]["story_id"] == sid
        assert creates[0]["allowed"] == 1
        assert creates[0]["actor_host"] == HOST
        assert "flute-request" in creates[0]["reason"]

    def test_other_trigger_paths_are_not_double_logged(self):
        """工具层 / 人类触发的创建**不**在本函数重复留痕（一行一件事）。"""
        OI.bind_host(HOST)
        OI.clear()
        OI.bind_channel("human")

        result = story_trigger.trigger_story(story_trigger.StoryTrigger(
            source_type=story_trigger.SOURCE_HUMAN,
            title="人类提的需求", content="正文",
        ))

        assert [r for r in _rows(O.ACTION_CREATE, result.story_id)] == []


# ══════════════════════════════════════════════════════════════════════
# F1② · 被拒 Story 的归置：拒后转待收口队列 ＋ 超时自动归档
# ══════════════════════════════════════════════════════════════════════

class TestF1RefusedStoryDisposal:
    def test_refused_incarnation_parks_the_story(self):
        """⭐ 构造「分身被拒」⇒ Story **入待收口队列**（有归宿，不再无人问）。"""
        OI.bind_host(HOST)
        OI.clear()
        OI.set_avatar(HOST, 39)
        sid = _intake_story()

        judge = O.may_dispatch(sid)

        assert judge.allowed is False
        queue = O.awaiting_closure(owner=HOST)
        assert [r["story_id"] for r in queue] == [sid]
        assert len(_rows(O.ACTION_AWAIT, sid)) == 1

    def test_parking_is_idempotent_under_retry_storm(self):
        """12 秒内重试 5 次 ⇒ 队列里仍只有**一行**（同 F6 的重试刹车方向）。"""
        OI.bind_host(HOST)
        OI.clear()
        OI.set_avatar(HOST, 39)
        sid = _intake_story()

        for _ in range(5):
            O.may_dispatch(sid)

        assert len(_rows(O.ACTION_AWAIT, sid)) == 1
        assert len(O.awaiting_closure(owner=HOST)) == 1

    def test_stale_waiting_story_is_archived_not_left_open(self):
        """⭐ 待收口超时 ⇒ **框架归档**（Story 有明确归宿，不是长期 open）。"""
        from datetime import datetime, timedelta

        OI.bind_host(HOST)
        OI.clear()
        OI.set_avatar(HOST, 39)
        sid = _intake_story()
        O.may_dispatch(sid)                        # 被拒 ⇒ 入队

        archived = O.expire_awaiting_closure(
            owner=HOST, hours=O.AWAIT_CLOSURE_HOURS,
            now=datetime.now() + timedelta(hours=O.AWAIT_CLOSURE_HOURS + 1),
        )

        assert archived == [sid]
        assert _status_row(sid) == "archived"
        assert _rows(O.ACTION_EXPIRE, sid), "归档必须留痕（谁结算的、凭哪条判据）"
        assert O.awaiting_closure(owner=HOST) == []   # 已结案，不再挂队

    def test_fresh_waiting_story_is_not_archived(self):
        """未超时 ⇒ **不**动（超时才是判据）。"""
        OI.bind_host(HOST)
        OI.clear()
        OI.set_avatar(HOST, 39)
        sid = _intake_story()
        O.may_dispatch(sid)

        assert O.expire_awaiting_closure(owner=HOST) == []
        assert _status_row(sid) == "open"

    def test_owner_returning_resolves_the_queue_entry(self):
        """本体回来推进过 ⇒ 队列条目**了结**（不再被超时归档）。"""
        from datetime import datetime, timedelta

        OI.bind_host(HOST)
        OI.clear()
        OI.set_avatar(HOST, 39)
        sid = _intake_story()
        O.may_dispatch(sid)                        # 分身被拒 ⇒ 入队

        OI.clear()                                 # 本体回来
        assert O.may_dispatch(sid).allowed is True

        assert O.awaiting_closure(owner=HOST) == []
        assert O.expire_awaiting_closure(
            owner=HOST,
            now=datetime.now() + timedelta(hours=O.AWAIT_CLOSURE_HOURS + 1),
        ) == []
        assert _status_row(sid) == "open", "有人在做 ⇒ 不许被归档"

    def test_story_with_progress_is_never_archived(self):
        """有进度日志 ⇒ 判为「有人在做」，超时也不归档（宁可漏，不误伤）。"""
        from datetime import datetime, timedelta

        OI.bind_host(HOST)
        OI.clear()
        OI.set_avatar(HOST, 39)
        sid = _intake_story()
        O.may_dispatch(sid)
        flow_db.write_progress_log(sid, task_id="t1", status="in_progress", summary="在做")

        assert O.expire_awaiting_closure(
            owner=HOST,
            now=datetime.now() + timedelta(hours=O.AWAIT_CLOSURE_HOURS + 1),
        ) == []
        assert _status_row(sid) == "open"

    def test_sweep_is_scoped_to_the_owner(self):
        """只扫**自己名下**的队列 —— 不替别人的 Story 做终结。"""
        from datetime import datetime, timedelta

        OI.bind_host(HOST)
        OI.clear()
        OI.set_avatar(HOST, 39)
        sid = _intake_story()
        O.may_dispatch(sid)

        assert O.expire_awaiting_closure(
            owner="someone-else",
            now=datetime.now() + timedelta(hours=O.AWAIT_CLOSURE_HOURS + 1),
        ) == []
        assert _status_row(sid) == "open"

