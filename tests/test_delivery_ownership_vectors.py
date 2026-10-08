"""牧笛「投递归属」· **跨实现一致性向量** —— 宿主框架这一侧跑同一份清单。

向量清单的真源**不在本仓**：它在牧笛仓库的 ``tests/delivery_ownership_vectors.py``
（协议侧是两侧共同的上游 ⇒ 不存在「各自按自己的理解写一套测试」导致的分叉）。
本仓持有一份**只读快照**（``tests/vendor/``，见「清单从哪来」）供 CI 真跑。
本文件只做一件事：把那份清单喂给**本仓的收尾模块 + 工具层**，一条不许少、一条不许放宽。

宿主接口的翻译（本仓三个面）：

  · 声明 / 单一写者 / 可见面 → ``shepherd.flute_closure``
  · 直发闸（闭合型本地拒绝）→ ``shepherd.tools.send_message._send_flute``
  · 创建权闸（clause ``CA``：开新会话 = ``task`` / ``request`` / ``query``）
    → 同一个动作入口 ``_send_flute`` ＋ **现成判据** ``flow.story_owner.may_create_story``
    （``_authority_refusal`` 里那一条）。本侧**不另写一套判据** —— 驱动只把本回合的
    会话来源平台绑进身份寄存器（模拟框架每回合的绑定），判定照旧在向量里。

判据：清单里属于本侧的每一条向量都要跑（条数对得上），失败信息指到条款 / 指标 / 差异。

清单从哪来（三档，**先命中先用** —— 顺序即优先级，见 :func:`_load_vectors`）：

1. ``FLUTE_PROTOCOL_VECTORS``（环境变量，绝对路径）—— **live 真源**：开发期要跑上游最新版用这个；
2. ``tests/vendor/delivery_ownership_vectors.py`` —— **默认档**：本仓自带的**只读快照**
   （出处 / 抓取日期 / 正文 sha256 写在该文件头；完整性自校验见
   :func:`test_the_vendored_snapshot_matches_its_pinned_digest`）⇒ CI 与本地**同跑一份**，
   「CI 上恒 skip」的零覆盖形态就此消失；
3. 并列的牧笛仓库（``../shepherd-flute/tests/…``）—— 没有快照时的兜底。

**三档全落空**（例如下游把快照删了、又没有并列 checkout）⇒ **夹具级 skip**：只摘掉真正
需要清单的用例，并给出设置路径的环境变量名。**不依赖清单**的用例
（``test_the_visible_surface_is_the_closure_module_truth``）照常跑 —— 退回模块级
``pytest.skip()`` 会让**整个文件**在收集期消失、把它一起吞掉，本文件覆盖归零。

跑法：``pytest tests/test_delivery_ownership_vectors.py -q -rs``。
快照的刷新流程（谁触发 / 怎么取 / 怎么核）：见 ``docs/design/flute-adapter.md`` 的
「跨实现一致性向量：vendored 快照与刷新流程」一节。
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from shepherd import flute_closure

# ⚠️ 必须走 importlib：`shepherd.tools.__init__` 把 `send_message` 这个名字**绑定到了
#    工具注册项**（`from .send_message import send_message`），于是
#    `shepherd.tools.send_message` 这个**属性**是工具定义而不是模块（本仓既有测试同款口径）。
send_message = importlib.import_module("shepherd.tools.send_message")

#: 本侧判据的**唯一出处**（创建权闸 = ``may_create_story``）—— 驱动不另写判据，
#: 只在拒绝时按它的自述措辞把结果译成向量要求的规范码（见 :data:`AUTHORITY_REFUSAL_CODE`）。
from shepherd.flow import story_owner as story_owner_model  # noqa: E402

from pathlib import Path as _Path  # noqa: F401  (保持与既有测试同款导入面)

VECTORS_FILE = "delivery_ownership_vectors.py"

#: 本仓自带的**只读快照**目录 —— 默认档清单（CI 与本地同跑一份，见模块头「清单从哪来」）。
VENDOR_DIR = Path(__file__).resolve().parent / "vendor"

#: 快照文件里「注释头」与「正文」的分界标记 —— 标记行**之后**的字节 = 上游原文。
PAYLOAD_BEGIN_MARKER = "# @vendored-payload-begin"

#: 快照**正文**的 sha256 —— 用途是**完整性校验**（防手改 / 腐坏 / 静默过期），
#: **不是历史定位**：它答「快照有没有被动过」，不答「这是哪一次提交」。
#:
#: 与快照文件头注释里写的 sha256 同源 ⇒ 刷新快照时**两处一起改**。行内只动一处、
#: 或动了正文没改这里（反之亦然），
#: :func:`test_the_vendored_snapshot_matches_its_pinned_digest` 会变红。
VENDORED_PAYLOAD_SHA256 = "5c8216890397d36de0a77ff01d796f53aae77067ae0ce90d61ff41b89c586a64"

# ══════════════════════════════════════════════════════════════════════
# 常量 · 会话来源平台（身份的唯一真源）↔ 本仓身份寄存器
# ══════════════════════════════════════════════════════════════════════
#
# 向量用 ``platform=`` 表达「本回合这条入站从哪来」—— 判据的唯一真源（设计 §9.2）。
# 本仓对应的量是 ``gateway.outbound_identity`` 的**署名寄存器**：
# **署名非空 ⇒ 分身**（``Actor.is_incarnation``，``flow/story_owner`` 的创建权据此判）。
#
# ⚠️ 驱动**只做映射与观测**，不做判定：三态取值口径与设计 §9.2 / Hermes v4.15 同序。

#: A2A 入站唤醒（牧笛）⇒ 分身
PLATFORM_FLUTE = "flute"
#: 判不出身份（无会话语境）—— **如实记 unknown，禁止写成 human**
ACTOR_UNKNOWN = "unknown"

#: 协议规范拒绝码（clause ``CA`` 的「分身无创建权」那一条）。
#: 🔴 本侧工具层的拒绝是**自然语言**（无机器码 —— 与 ``direct_send`` 的向量 why 同源），
#: 而向量断言的是**协议规范码**。⇒ 由驱动把「本侧判据（``may_create_story`` 分身无创建权）
#: 否掉了这次开新会话」这一**事实**译成规范码：判据仍是现成的那一个，驱动不新增判据、
#: 也不放宽任何一条。
AUTHORITY_REFUSAL_CODE = "incarnation_may_not_open_conversation"


def _vendored_path() -> Path:
    """本仓自带快照的路径（存在与否都要能问 —— 装载与自校验**同调一处**）。"""
    return VENDOR_DIR / VECTORS_FILE


def _load_module(path: Path):
    """把一份清单文件当独立模块执行（不进 ``sys.modules``：同名不同路径互不串味）。"""
    spec = importlib.util.spec_from_file_location("delivery_ownership_vectors", path)
    if spec is None or spec.loader is None:   # 理论不可达（只在 .py 文件上调用）
        raise ImportError(f"无法装载清单：{path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _vendored_payload_bytes(path: Path) -> bytes:
    """快照文件里**正文**的字节（分界标记行之后的部分）。

    判据：分界标记必须**恰好一条** —— 缺了无法界定正文，多了分界有歧义（两者
    都会让「正文 sha256」失去意义 ⇒ 直接失败，不猜）。
    """
    raw = path.read_bytes()
    marker = (PAYLOAD_BEGIN_MARKER + "\n").encode("utf-8")
    count = raw.count(marker)
    if count != 1:
        raise AssertionError(
            f"快照分界标记 {PAYLOAD_BEGIN_MARKER!r} 必须恰好一条，实得 {count} 条：{path}"
        )
    return raw[raw.find(marker) + len(marker):]


def _load_vectors():
    """装载向量清单 —— **三档，先命中先用**（顺序即优先级，见模块头）。

    1. ``FLUTE_PROTOCOL_VECTORS``（环境变量，绝对路径）= **live 真源**：显式覆盖，
       开发期跑上游最新版走这一档；
    2. 本仓自带快照 ``tests/vendor/…`` = **默认档**：CI 与本地**同跑一份**
       （CI 上既没有环境变量、也没有并列 checkout ⇒ 这一档是 CI 唯一的来源）；
    3. 并列的牧笛仓库 ``../shepherd-flute/tests/…`` = 没有快照时的兜底。

    🔴 **导入期绝不判死**：某个候选装载失败（快照被改坏 / 不是合法 Python）只跳过它 ——
    导入期抛异常会让**整套测试在收集期判死**（本文件历史上正是这么坑过 CI 一次）。
    快照坏了会有更响的信号：:func:`test_the_vendored_snapshot_matches_its_pinned_digest`
    与 :func:`test_the_snapshot_is_loadable_non_empty_and_covers_every_required_clause`
    是无条件用例，会当场变红。

    三档全落空 ⇒ **返回 None**，交给 :func:`vectors` 夹具做**夹具级** skip。
    """
    candidates = []
    env = os.environ.get("FLUTE_PROTOCOL_VECTORS")
    if env:
        candidates.append(Path(env))
    candidates.append(_vendored_path())
    for base in Path(__file__).resolve().parents:
        candidates.append(base / "shepherd-flute" / "tests" / VECTORS_FILE)
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            return _load_module(candidate)
        except Exception:  # noqa: BLE001 - 导入期不许判死；判定归用例（见 docstring）
            continue
    return None


#: 清单探测结果（模块级探一次；**缺失时为 ``None``**）。消费面一律走 :func:`vectors` 夹具。
_vectors = _load_vectors()

#: 清单缺失时的 skip 文案（单一出处，夹具与文档同源）
_VECTORS_MISSING_REASON = (
    f"未找到跨实现一致性向量清单 {VECTORS_FILE} —— 本仓自带快照（tests/vendor/）与"
    "并列的牧笛仓库（../shepherd-flute/tests/）都不在；把 FLUTE_PROTOCOL_VECTORS "
    "指向它即可运行"
)

#: 目标串：向量里的抽象 ``PEER`` → 本仓的 ``target``（对端 agent_id，不带 ``flute:`` 前缀）
TARGET = "peer"
STORY = "vec-story"


# ══════════════════════════════════════════════════════════════════════
# 装置 · Doubles（投递出口 + 发送腿的观测点，绝不碰真网络）
# ══════════════════════════════════════════════════════════════════════


class _FakeResponse:
    status = 201

    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _UrlOpenSpy:
    """发送腿替身：**任何出站都必须经这里**（被拒的收尾一根手指都不该碰它）。

    ``__call__(req, ...)`` —— 照牧笛的「按 (sender, msg_id) 去重」口径裁决：
    首次落库（201），同键再来 ⇒ 200 duplicate（对端不会收到第二条）。
    """

    def __init__(self):
        self.calls: list[dict] = []
        self.accepted: list[str] = []
        self.fail_first = 0

    def __call__(self, req, *args, **kw):
        raw = b""
        try:
            data = getattr(req, "data", None)
            raw = data if isinstance(data, (bytes, bytearray)) else (data or b"")
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001 - 桩不挑食
            body = {}
        mid = str(body.get("msg_id") or "")
        if self.fail_first > 0:
            self.fail_first -= 1
            self.calls.append({"body": body, "msg_id": mid, "status": 0, "accepted": False})
            raise OSError("flute_internal（装置注入的投递失败）")
        if mid and mid in self.accepted:
            self.calls.append({"body": body, "msg_id": mid, "status": 200, "accepted": False})
            return _FakeResponse({"id": self.accepted.index(mid) + 1, "duplicate": True})
        self.accepted.append(mid)
        self.calls.append({"body": body, "msg_id": mid, "status": 201, "accepted": True})
        return _FakeResponse({"id": len(self.accepted)})


# ══════════════════════════════════════════════════════════════════════
# 宿主驱动 · The Shepherd driver
# ══════════════════════════════════════════════════════════════════════


class ShepherdDriver:
    """向量清单 ↔ 本仓收尾模块 / 工具层之间的翻译层（**不做判定**，只报观测值）。"""

    def __init__(self, leg: _UrlOpenSpy, vectors_module):
        self.leg = leg
        self.vectors = vectors_module
        self._seq = 0
        self.reset()

    # ── 宿主接口 ──────────────────────────────────────────────────────

    def reset(self):
        flute_closure.reset_state()
        send_message._conversation_by_target.clear()
        send_message._pending_query_reply.clear()
        # F7 · 会话维度（键 = `(对端, 会话号)`）的进程级状态一并清干净
        send_message.end_round()
        send_message._inbound_type_by_conv.clear()
        send_message._pending_query_reply_by_conv.clear()
        send_message._pending_story_id_by_conv.clear()
        send_message._pending_story_id_by_conv_at.clear()
        flute_closure.begin_round()
        self.leg.calls.clear()
        self.leg.accepted.clear()
        self.leg.fail_first = 0
        self.attempts: list[dict] = []
        self._injected_notice = ""
        self._conv = self.vectors.CONV
        self._att_n = 0          # turn_end 的出站游标（每条向量从 0 起）
        # 🔴 身份寄存器复位：每场景从「**无会话语境**」出发（与 Hermes v4.15 同款纪律）——
        #    驱动**不替向量发明身份**；需要身份的向量必须**显式**给 `platform=`。
        #    （带号的署名若从上一条场景漏下来，CA 那几条会「假绿」。）
        self._bind_session_identity("")
        self._platform = ""
        self._peer = ""

    def open_turn(self, conv, inbound_type, *, origin=None, key="",
                  platform=None):
        """一条入站消息开启一个回合 · A turn opened by one inbound message.

        ``platform=`` 是**会话来源平台**（身份的唯一真源，设计 §9.2）—— 显式给定时
        驱动把它绑进本仓的**身份寄存器**（模拟框架每回合的绑定）；不给 ⇒ 无会话语境
        （``identity = unknown``）。驱动**绝不**从 ``origin`` 推身份：``origin`` 答的是
        「这条链最初从哪开始」（且会**透传**上游的 ``feishu:``），拿它判身份就是被点名的
        F3 形态（识别降级成 human ⇒ 闸被放行）。

        ``origin`` 在本侧只作**留痕字段**（派活方），不参与判据。
        """
        self._conv = conv
        self._seq += 1
        self._platform = str(platform or "").strip()
        self._bind_session_identity(self._platform)
        if origin is None:
            # 默认派活方取向量清单的真源（签名默认值不能引用夹具，故在此处兜底）
            origin = self.vectors.PEER_ORIGIN
        # 派活方（**留痕字段**，不是判据 —— 设计 §9.2 的边界；与 Hermes 侧
        # `counterparty_identity()` 同一处用途）：本仓驱动没有独立的「唤醒帧 sender」
        # 寄存器，从本回合入站来源取出对端**只为报告**。
        raw_origin = str(origin or "")
        self._peer = raw_origin.split(":", 1)[1] if raw_origin.startswith("flute:") else ""
        send_message._conversation_by_target[TARGET] = conv
        opening = tuple(getattr(flute_closure, "ROUND_OPENING_TYPES",
                                ("task", "request", "query", "feedback", "reply")))
        if inbound_type in opening:
            flute_closure.note_open(TARGET, conversation_id=conv)
        return {"receipt": {}}

    def open_session(self, target, opening_type, body):
        """开一轮新会话（``task`` / ``request`` / ``query``）⇒ **只报观测值**。

        动作入口 = 本仓工具层的 ``_send_flute``（与 ``direct_send`` **同一条**发送腿）；
        创建权判据在它内部（``_authority_refusal`` → ``story_owner.may_create_story``），
        驱动**不另判一遍**。开轮类型由向量显式给出并原样透传 —— 驱动**不手抄类型菜单**
        （菜单的真源是契约 ``state_machine.openers``，在牧笛仓那一侧）。

        Returns:
            形状对齐 ``direct_send``（``refused`` / ``code`` / ``reason`` / ``posture``）
            ＋ 本条款要的两样：``actor``（本回合发言身份）与 ``egress`` / ``egress_count``
            （**零出口**是「分身被拒」那一侧要钉住的观测）。
        """
        leg_mark, att_mark = len(self.leg.calls), len(self.attempts)
        text = asyncio.run(send_message._send_flute(
            target=TARGET, message=body, flute_type=opening_type, story_id=STORY))
        text = str(text or "")
        refused = text.startswith("❌") or "❌" in text[:4]
        egress = self._egress_since(leg_mark, att_mark)
        # 规范码：只在本侧**创建权判据**真的拒了这一条时给出（判据的自述措辞取
        # `story_owner` 的常量 —— 单一出处，不手抄文案）。
        code = (
            AUTHORITY_REFUSAL_CODE
            if refused and story_owner_model.REASON_CREATE_INCARNATION in text
            else ""
        )
        posture_action = "declare" if "declare_closure" in text else ""
        return {
            "refused": refused,
            "code": code,
            "reason": text,
            "posture": {"action": posture_action} if posture_action else {},
            "actor": self.actor()["platform"],
            "egress": egress,
            "egress_count": len(egress),
        }

    def actor(self):
        """本回合的发言身份（**只报观测值**）· The acting identity — observation only.

        ``platform`` 与判据**同源**（本回合会话来源平台 → 身份寄存器）；
        ``peer`` / ``conversation`` 是**留痕字段**（派活方与其会话），**不参与判据**。
        """
        return {
            "platform": self._platform or ACTOR_UNKNOWN,
            "peer": self._peer,
            "conversation": self._conv if self._platform else "",
        }

    def declare(self, target, closure_type, body, conv):
        try:
            record = flute_closure.declare_closure(
                target=TARGET, closure_type=closure_type, body=body, conversation_id=conv)
        except ValueError as exc:
            return {"state": "rejected", "code": "closure_type_not_declarable", "reason": str(exc)}
        return {"state": "declared", "code": "", "msg_id": record["msg_id"]}

    def turn_end(self, conv, *, content=""):
        async def _deliver(record: dict):
            if self.leg.fail_first > 0:
                self.leg.fail_first -= 1
                self.attempts.append({
                    "msg_type": record["closure_type"], "content": record["body"],
                    "msg_id": record["msg_id"], "conversation_id": record["conversation_id"],
                    "accepted": False, "status": 0,
                })
                return False
            mid = record["msg_id"]
            if mid and mid in self.leg.accepted:
                self.attempts.append({
                    "msg_type": record["closure_type"], "content": record["body"],
                    "msg_id": mid, "conversation_id": record["conversation_id"],
                    "accepted": False, "status": 200,
                })
                return True
            self.leg.accepted.append(mid)
            self.attempts.append({
                "msg_type": record["closure_type"], "content": record["body"],
                "msg_id": mid, "conversation_id": record["conversation_id"],
                "accepted": True, "status": 201,
            })
            return True

        outcomes = asyncio.run(flute_closure.write_declared_closures(_deliver))
        flute_closure.finalize_round()
        fresh = self.attempts[self._att_n:]
        self._att_n = len(self.attempts)
        ok = all(bool(o.get("ok")) for o in outcomes)
        error = next((str(o.get("error") or "") for o in outcomes if not o.get("ok")), "")
        return {"egress": fresh, "ok": ok, "error": error}

    def direct_send(self, target, closure_type, body):
        before = self.egress_so_far()
        text = asyncio.run(send_message._send_flute(
            target=TARGET, message=body, flute_type=closure_type, story_id=STORY))
        text = str(text or "")
        refused = text.startswith("❌") or "❌" in text[:4]
        posture_action = "declare" if "declare_closure" in text else ""
        return {
            "refused": refused,
            "code": "" if refused else "",          # 本侧拒绝是自然语言（无机器码，见向量 why）
            "reason": text,
            "posture": {"action": posture_action} if posture_action else {},
        }

    def ask(self, target, conv, body):
        """提问原语：**先登记**（待答可见）→ 发出；发出后本回合挂起（挂起动作在工具层，
        这里只驱动到「已发出并登记」这一半）。"""
        flute_closure.note_awaiting(TARGET, conversation_id=conv)
        leg_mark, att_mark = len(self.leg.calls), len(self.attempts)
        asyncio.run(send_message._send_flute(
            target=TARGET, message=body, flute_type="feedback", story_id=STORY))
        return {"egress": self._egress_since(leg_mark, att_mark), "receipt": {}}

    def answer(self, target, conv):
        resolved = flute_closure.clear_awaiting(TARGET)
        return {"receipt": {}, "resolved": resolved}

    def digest(self, conv, closure_type, body):
        return flute_closure.stable_msg_id(conv, closure_type, body)

    def closing_types(self):
        return list(flute_closure.CLOSURE_TYPES)

    def egress_so_far(self):
        return len(self.attempts) + len(self.leg.calls)

    def visible(self):
        surface = flute_closure.visible_surface()
        return {
            "awaiting": list(surface.get("awaiting") or []),
            "unclosed": list(surface.get("unclosed") or []),
            "notice": self._notice(),
        }

    def fail_next(self, count):
        self.leg.fail_first = int(count)

    # ── 装置内部 ──────────────────────────────────────────────────────

    def _bind_session_identity(self, platform: str) -> None:
        """把「本回合会话来源平台」绑进本仓的**身份寄存器**（模拟框架的每回合绑定）。

        真源 = ``gateway.outbound_identity``（署名寄存器）：本仓判据
        （``flow/story_owner.may_create_story`` → ``Actor.is_incarnation``）读的就是它 ——
        **署名非空 ⇒ 分身**。取值口径与设计 §9.2 / Hermes v4.15 三态同序：

          ``flute``            ⇒ A2A 入站唤醒 ⇒ 具现出一个分身（有号）
          非空且非 ``flute``   ⇒ 人类 / 其它平台会话 ⇒ **本体**（无号）
          空                   ⇒ 无会话语境 ⇒ 不发明身份（本体形态，如实记 unknown）

        ⚠️ 这只是**映射**（驱动在模拟框架），不是判据 —— 判据一处都不在本文件里新增。

        懒导入（与 ``story_owner.current_actor`` 同款）：``gateway`` 是上层，
        模块级 import 会形成环。
        """
        from shepherd.gateway import outbound_identity as identity

        host = os.environ.get("SHEPHERD_PROFILE", "muyangren")
        identity.bind_host(host)          # 框架每回合都绑归属（路由 / 审计用）
        identity.clear()                  # 署名复位：每条入站都从「本体」开始
        if platform == PLATFORM_FLUTE:
            identity.bind_channel("system")
            identity.set_avatar(host, 1)  # 真的具现 ⇒ 署名非空 = 分身
        elif platform:
            identity.bind_channel("human")  # 人类 / 其它平台会话 ⇒ 本体（无号）

    def _notice(self):
        """本仓适配器 ``closure_notice()`` 的同一形态：**同一条只注入一次**。

        （真源 = ``plugins/platforms/flute/adapter.py::closure_notice``：可见面变了
        才再注入一行；无事 ⇒ 空串。此处照抄该去重口径，避免造出第二套语义。）
        """
        line = flute_closure.surface_notice()
        if not line:
            self._injected_notice = ""
            return ""
        if line == self._injected_notice:
            return ""
        self._injected_notice = line
        return line

    def _egress_since(self, leg_mark: int, att_mark: int):
        """自游标以来的出站尝试（发送腿优先；含失败尝试，照实报告）。

        发送腿（``ask`` / 直发）走 ``urlopen`` 替身 ⇒ 观察 ``leg.calls``；
        投递出口（``turn_end``）走收尾模块 ⇒ 观察 ``attempts``。两处游标都由调用方
        在动作前取好，避免「读到上一次动作的尾巴」。
        """
        fresh = [
            {"msg_type": str(c["body"].get("msg_type") or c["body"].get("type") or ""),
             "content": str(c["body"].get("content") or c["body"].get("message") or ""),
             "msg_id": c["msg_id"],
             "conversation_id": str(c["body"].get("conversation_id") or ""),
             "accepted": c["accepted"]}
            for c in self.leg.calls[leg_mark:]
        ]
        return fresh or list(self.attempts[att_mark:])


# ══════════════════════════════════════════════════════════════════════
# 夹具 · Fixtures
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    leg = _UrlOpenSpy()
    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", leg)
    monkeypatch.setattr(send_message, "urlopen", leg, raising=False)
    monkeypatch.setenv("SHEPHERD_PROFILE", "test-sheep")
    monkeypatch.setattr(flute_closure, "conversation_for", lambda target: dict(
        send_message._conversation_by_target).get(target, ""), raising=False)
    yield leg


@pytest.fixture(scope="module")
def vectors():
    """跨仓向量清单 —— **夹具级**守卫：用它的用例才 skip，其余用例照跑。

    🔴 为什么不能退回**模块级** ``pytest.skip()``：即便带上
    ``allow_module_level=True``（那是模块级 skip 的合法写法，不再是收集期错误），
    模块级 skip 仍让**整个文件在收集期消失** —— 连本文件里**不依赖清单**的用例
    （``test_the_visible_surface_is_the_closure_module_truth``，只读 ``flute_closure``）
    也一并跑不到，CI 上本文件的覆盖恒为 0。「一条都没跑」伪装成「通过了」。

    夹具级 skip 只摘掉真正需要清单的用例：没有并列牧笛仓库时，本文件仍产出
    **1 条真覆盖** ＋ 若干**可见的 skip**（原因随 ``-rs`` 打印，不是静默消失）。

    正常情况下这一档**不会** skip：本仓自带快照（``tests/vendor/``）随仓库走
    ⇒ CI 与本地都命中第 2 档（见模块头「清单从哪来」）。
    """
    if _vectors is None:
        pytest.skip(_VECTORS_MISSING_REASON)
    return _vectors


@pytest.fixture
def driver(_no_real_network, vectors):
    return ShepherdDriver(_no_real_network, vectors)


# ══════════════════════════════════════════════════════════════════════
# 判据 · The verdict
# ══════════════════════════════════════════════════════════════════════


def test_the_vendored_snapshot_matches_its_pinned_digest():
    """快照**完整性自校验**：手改 / 腐坏 / 静默过期一个字节就变红。

    清单真源不在本仓 ⇒ 本仓只能冻结**一份快照**。没有这条用例，快照被动过也没人知道，
    「CI 真跑清单」会退化成「CI 真跑一份来历不明的清单」—— 比恒 skip 更难发现。
    """
    path = _vendored_path()
    assert path.is_file(), (
        f"本仓自带的跨仓向量快照不在：{path} —— CI 上没有环境变量、也没有并列 checkout，"
        "删掉快照等于让本文件退回「恒 skip」（覆盖归零）"
    )
    payload = _vendored_payload_bytes(path)
    assert payload, "快照正文为空"
    actual = hashlib.sha256(payload).hexdigest()
    assert actual == VENDORED_PAYLOAD_SHA256, (
        "快照正文的 sha256 与 pin 常量对不上 —— 正文被改过 / 腐坏，或刷新时正文与 pin "
        f"只改了一处：\n  期望 {VENDORED_PAYLOAD_SHA256}\n  实得 {actual}\n"
        "刷新流程见 docs/design/flute-adapter.md 的「跨实现一致性向量」一节"
    )


def test_the_snapshot_is_loadable_non_empty_and_covers_every_required_clause():
    """快照必须**真的能跑**：非空 ＋ 名字唯一 ＋ 必需条款覆盖齐 ＋ 本侧有条数。

    「清单非空」是**判据**，不是 skip 条件：一份被掏空的快照会让向量用例
    「0 条全绿」—— 那正是「零覆盖伪装成通过」的形态，必须当场变红。
    """
    path = _vendored_path()
    assert path.is_file(), f"本仓自带的跨仓向量快照不在：{path}"
    report = _load_module(path).registry_report()
    assert report["total"] > 0, "快照里一条向量都没有 —— 空清单必须算失败，不是跳过"
    assert report["unique_names"] is True, "快照里向量名有重复（失败信息无法定位到唯一一条）"
    assert report["clauses_missing"] == [], (
        f"快照漏了必需条款：{report['clauses_missing']} —— 清单没跟上协议定稿"
    )
    assert report["by_side"]["shepherd"] > 0, "本侧（shepherd）一条适用向量都没有"


def test_the_default_source_is_the_repo_snapshot(monkeypatch):
    """默认档 = 本仓快照：本地默认跑的就是 CI 跑的那一份。

    这条钉住**装载优先级**（模块头「清单从哪来」）：`FLUTE_PROTOCOL_VECTORS` 仍在更高
    优先级（它显式覆盖，用来跑上游最新版），快照只在该变量缺席时接管。
    """
    monkeypatch.delenv("FLUTE_PROTOCOL_VECTORS", raising=False)
    module = _load_vectors()
    assert module is not None, "默认档没装载到清单 —— CI 会退回夹具级 skip（覆盖归零）"
    loaded = Path(str(getattr(module, "__file__", ""))).resolve()
    assert loaded == _vendored_path().resolve(), (
        f"默认档装载的不是本仓快照：{loaded} —— 优先级被改动了？"
    )


def test_the_whole_vector_list_runs_on_the_host_side(driver, vectors):
    """清单里属于本侧的每一条向量都要跑，且全绿（失败指到条款 / 指标 / 差异）。"""
    expected = vectors.vectors_for("shepherd")
    assert expected, "清单里本侧一条向量都没有 —— 空清单算失败，不是跳过（0 条全绿会伪装成通过）"
    results = []
    for vector in expected:
        results.extend(vectors.run(driver, "shepherd", only=[vector.name]))
    assert len(results) == len(expected), (
        f"跑到的向量数（{len(results)}）与清单（{len(expected)}）对不上 —— 有向量被跳过"
    )
    assert not vectors.failures(results), (
        "\n宿主侧未通过的向量：\n" + vectors.format_failures(results)
    )


def test_the_visible_surface_is_the_closure_module_truth():
    """可见面 / 闭合型清单必须来自收尾模块（单一出处），不能各抄一份。"""
    flute_closure.reset_state()
    flute_closure.begin_round()
    flute_closure.note_open(TARGET, conversation_id="conv-x")
    flute_closure.finalize_round()
    surface = flute_closure.visible_surface()
    assert [r["target"] for r in surface["unclosed"]] == [TARGET]
    assert flute_closure.surface_notice().startswith("[flute-closure]")
    assert "deliver" in flute_closure.CLOSURE_TYPES
    assert "chat" not in flute_closure.CLOSURE_TYPES
    assert flute_closure.normalize_closure_type("done") == "deliver"
    assert flute_closure.normalize_closure_type("chat") == ""
    assert set(flute_closure.DIRECT_SEND_TYPES) >= {"deliver", "answer", "done"}
    _ = sys


def test_the_declared_divergences_really_exist_on_this_side(driver, vectors):
    """受限适用面必须**挣得**：本侧被排除的那些场，在这里真的会红（不是把失败藏起来）。

    若某天本侧补齐了行为，这条会红 ⇒ 提示把向量收回 ``sides`` 并删掉 EXCLUSIONS 条目。
    """
    entries = vectors.divergences_for("shepherd")
    assert entries, "本侧没有登记的差异条目？"
    results = vectors.run(driver, "shepherd", include_out_of_scope=True,
                          only=[e.vector for e in entries])
    by_name = {r["name"]: r for r in results}
    for entry in entries:
        result = by_name.get(entry.vector)
        assert result is not None, f"{entry.vector} 没有被跑到"
        assert not result["ok"], (
            f"{entry.vector} 在本侧已不再红 ⇒ 差异消失，"
            f"请把向量收回 sides 并移除 EXCLUSIONS 条目"
        )
        assert entry.evidence in result["reason"], (
            f"{entry.vector} 红了，但不是登记的指标 {entry.evidence!r}：{result['reason']}"
        )
