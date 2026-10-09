# ══════════════════════════════════════════════════════════════════════
# vendored 快照 · 请勿手改（DO NOT EDIT BY HAND）
# ══════════════════════════════════════════════════════════════════════
#
# 本文件是「投递归属 · 跨实现一致性向量清单」的**只读快照**：标记行之后的字节
# 与上游原文**逐字节一致**。清单的唯一真源在对端契约仓（牧笛仓库 `shepherd-flute`）
# 的 `tests/delivery_ownership_vectors.py`（协议侧是两侧共同的上游）—— 本仓只做快照，
# 目的是让 CI 在**没有并列 checkout** 时也能真跑这份契约（此前 CI 恒 skip = 零覆盖的假安全）。
#
# 来源与生成 · Provenance
#   · 源仓 / 源路径：`shepherd-flute` : `tests/delivery_ownership_vectors.py`
#   · 快照锚点：源提交 5c81f9e（**溯源用**；等价的描述性定位见命令
#     `git log --oneline -- tests/delivery_ownership_vectors.py`）
#   · 抓取日期：2026-10-08
#   · 生成方式：上游文件原样拼接本注释头（不重排、不格式化、不改一个字）
#
# 完整性自校验 · Integrity self-check
#   · 正文（标记行之后）的 sha256：
#       5c8216890397d36de0a77ff01d796f53aae77067ae0ce90d61ff41b89c586a64
#   · 该值的用途是**完整性校验**（防手改 / 腐坏 / 静默过期），**不是历史定位** ——
#     它回答「快照有没有被动过」，不回答「这是哪一次提交」。
#   · 由 `tests/test_delivery_ownership_vectors.py` 的 `VENDORED_PAYLOAD_SHA256`
#     常量持有并逐次比对；改一个字节即红：
#       python -m pytest tests/test_delivery_ownership_vectors.py -q -k vendored
#
# 刷新流程 · How to refresh
#   谁触发 / 怎么取 / 怎么核：见 `docs/design/flute-adapter.md` 的
#   「跨实现一致性向量：vendored 快照与刷新流程」一节。
#
# ⚠️ 公开性提醒 · Public-exposure note
#   评估结论（2026-10-09）：本仓与快照源仓（牧笛仓 `shepherd-flute`）**同日转为公开**，
#   两仓同一许可（MIT · Copyright (c) 2026 Mumu Studio）⇒ 本快照携带对端契约内容
#   **不构成跨仓泄露**：正文逐字节来自对端仓的同名契约文件，源仓公开后同文可见。
#   本提醒**保留**（刷新时不得删除）：刷新快照要按同一条判据重新评估 ——「两仓是否
#   仍同为公开且同许可」，若否，须改为不携带对端内容的替代形态（或确认正文无不可公
#   开内容）。
#
# @vendored-payload-begin
"""投递归属 · 跨实现一致性测试向量 — Delivery-ownership conformance vectors.

**唯一真源**：`docs/protocol.md` §七·六「投递归属」（6.2 单一写者 / 6.3 声明 /
6.4 提问-作答 / 6.5 幂等键 / 6.6 动作边界 / 6.7 落地义务 / 6.9 创建权）＋ `docs/delivery-reliability.md` F8。

本文件把上述各条转成**可执行的判定向量**，并给出一个极薄的执行器。它落在牧笛仓库的
``tests/`` 里，因为**协议侧是两侧共同的上游** —— 三个实现都引用同一份清单，就不存在
「各自按自己的理解写一套测试」导致的两端分叉。

三个实现（下称「宿主」）：

  · ``flute``    —— 本仓库的**参考实现**（§七·六 的最小落地，投递出口 = 真实服务端）
  · ``hermes``   —— 客户端适配器 + 工具层
  · ``shepherd`` —— 宿主框架的收尾模块 + 工具层

**同一向量必须在两侧（宿主）都通过**；任一条行为不一致，就回到定稿判「谁错」——
不许各自放宽。向量里出现 ``sides`` 字段时，说明该条只对**列出的**宿主适用（原因写在该向量
的 ``why`` 里），这是**显式声明适用面**，不是放宽判据。

────────────────────────────────────────────────────────────────────────
宿主接口 · The driver protocol（每个宿主的测试文件实现一份，约 80 行）
────────────────────────────────────────────────────────────────────────

::

    d.reset()                                    # 清空宿主状态，进入全新回合前
    d.open_turn(conv, inbound_type, *, origin, key="", platform=None)
                                                 # 一条入站消息开启一个回合；
                                                 # 返回 {"receipt": {...}}（能拿到服务端
                                                 # 回执的宿主照实填，其余给空 dict）
                                                 # key = 这条开场消息的幂等键（回执对账用）
                                                 # platform = 会话来源平台（**身份的唯一真源**）：
                                                 # 显式给定时宿主把它绑进会话寄存器（模拟框架
                                                 # 每回合的绑定）；不给 ⇒ 无会话语境
                                                 # （identity = unknown）。宿主**绝不**从 origin
                                                 # 推身份 —— origin 答的是「链最初从哪开始」，
                                                 # 拿它判身份就是被点名的 F3 形态。
    d.declare(target, closure_type, body, conv)  # 声明收尾 → {"state","code","msg_id"}
    d.turn_end(conv, *, content="")              # 回合边界 → {"egress","ok","error"}
    d.direct_send(target, closure_type, body)    # 直发 → {"refused","code","reason","posture"}
    d.open_session(target, opening_type, body)   # 开一轮新会话（task/request/query）→
                                                 # {"refused","code","reason","posture",
                                                 #  "actor","egress","egress_count"}
                                                 # 形状对齐 direct_send（CA 条款用）
    d.actor()                                    # 本回合发言身份（**只报观测值**）→
                                                 # {"platform","peer","conversation"}
    d.ask(target, conv, body)                    # 提问原语发起（feedback）
    d.answer(target, conv)                       # 对端 reply 到达
    d.digest(conv, closure_type, body)           # 幂等键（另一实例也能算出同一个）
    d.closing_types()                            # 闭合型清单（来自契约 / 单一出处）
    d.egress_so_far()                            # 迄今**尝试**出站的消息条数（含失败尝试）
    d.visible()                                  # {"awaiting":[…],"unclosed":[…],"notice":str}
    d.fail_next(n)                               # 让接下来 n 次投递失败（不许真发出去）

``egress`` 的每条记录形状::

    {"msg_type": str, "content": str, "msg_id": str,
     "conversation_id": str, "accepted": bool}

``accepted`` = **对端实际收到**了这一条（重投被服务端去重 ⇒ 仍只有首投那一条为 True）。
宿主只需如实报告「谁尝试发了什么、谁真的收到了」——**判定在向量里，不在宿主里**。

────────────────────────────────────────────────────────────────────────
加一条向量 · Adding a vector
────────────────────────────────────────────────────────────────────────

1. 写一个 ``_sc_*(d) -> dict`` 场景函数：**只做操作、只报告观测值**，不做断言；
2. 在 :data:`VECTORS` 里登记：名字（唯一）、条款、场景说明、适用宿主、期望值；
3. 期望值的**键**就是场景返回字典的键 —— 键名对不上会作为失败报出来（防手滑写成假通过）；
4. 跑 ``pytest tests/test_delivery_ownership_vectors.py``：协议侧必须全绿；
   两个宿主的 runner 各自跑同一份清单。

失败信息形如 ``closure_writer__exactly_one_egress_per_turn: egress_types 期望 ['deliver'] 实得 ['chat']``
—— 指到条款、指到指标、指到差异。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, NamedTuple, Sequence, Tuple

# ══════════════════════════════════════════════════════════════════════
# 常量 · Canonical identifiers（宿主自行映射到自己的命名空间）
# ══════════════════════════════════════════════════════════════════════

#: 向量里用的**抽象**目标名 —— 宿主映射成自己的 chat_id / agent_id
PEER = "peer"
PEER_B = "peer-b"

#: 向量里用的**抽象**会话号，同上
CONV = "conv-vector-1"
CONV_B = "conv-vector-2"

#: 人类角度（会话最初来自人类渠道）· 与 `origin` 字段的取值约定一致（protocol §五）
HUMAN_ORIGIN = "feishu:chat-placeholder"

#: 协作角度（会话来自另一个智能体）
PEER_ORIGIN = "flute:peer-sheep"

#: 覆盖到的条款 —— 缺一条即为「向量清单没跟上定稿」
#:
#: ``CA`` = Creation Authority（创建权）· 设计 §9.6 定的名 —— **不要叫 `F8`**：本仓 `F8` 已被
#: 「收尾欠账与幂等重投」（`docs/delivery-reliability.md:82`）占用，两者不是同一件事。
REQUIRED_CLAUSES: Tuple[str, ...] = ("6.2", "6.3", "6.4", "6.5", "6.6", "6.7", "6.8", "F8", "CA")

#: 宿主标识
SIDES: Tuple[str, ...] = ("flute", "hermes", "shepherd")
ALL: Tuple[str, ...] = SIDES


class Vector(NamedTuple):
    """一条一致性向量：场景 → 输入 → 期望出站 / 期望拒绝 / 期望留痕。"""

    name: str                                      # 唯一名（失败信息里用它定位）
    clause: str                                    # §七·六 的条款号（或 F8）
    scenario: str                                  # 人读的场景描述
    expect: Dict[str, Any]                         # 期望值（键 = 场景返回的观测名）
    metrics: Callable[[Any], Dict[str, Any]]        # 场景函数（只观测，不断言）
    sides: Tuple[str, ...] = ALL                   # 适用宿主（默认全部）
    why: str = ""                                  # 适用面受限时的原因（必须写明）


# ══════════════════════════════════════════════════════════════════════
# 小工具 · Observation helpers
# ══════════════════════════════════════════════════════════════════════


def _types(egress: Sequence[dict]) -> List[str]:
    return [str(e.get("msg_type", "")) for e in egress]


def _contents(egress: Sequence[dict]) -> List[str]:
    return [str(e.get("content", "")) for e in egress]


def _convs(egress: Sequence[dict]) -> List[str]:
    return [str(e.get("conversation_id", "")) for e in egress]


def _keys(egress: Sequence[dict]) -> List[str]:
    return [str(e.get("msg_id", "")) for e in egress]


def _one_key(egress: Sequence[dict]) -> bool:
    """全部尝试是否共用**同一把**幂等键（空集合也算，由 ``attempts`` 另行限定）。"""
    return len({k for k in _keys(egress) if k}) <= 1


def _accepted(egress: Sequence[dict]) -> int:
    """**对端实际收到**的条数（重投被去重 ⇒ 仍只算一条）。"""
    return sum(1 for e in egress if e.get("accepted"))


def _visible_has(d: Any, bucket: str) -> bool:
    """可见面里是否有本次会话 —— 宿主给出的是自己的可见面形状，这里只问「在不在」。"""
    surface = d.visible() or {}
    return bool(surface.get(bucket))


# ══════════════════════════════════════════════════════════════════════
# 场景 · Scenarios（只操作 + 只观测）
# ══════════════════════════════════════════════════════════════════════


def _sc_one_closure_per_turn(d: Any) -> Dict[str, Any]:
    """声明 `deliver` ⇒ 回合边界**恰好一条**，类型/正文来自声明（不是回合末散文）。"""
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    decl = d.declare(PEER, "deliver", "交付正文（来自声明）", CONV)
    after_declare = d.egress_so_far()          # 声明本身**不得**发送
    out = d.turn_end(CONV, content="这一轮的回合末散文")
    egress = out["egress"]
    return {
        "declaration_state": decl.get("state"),
        "egress_after_declare": after_declare,
        "egress_count": len(egress),
        "egress_types": _types(egress),
        "egress_contents": _contents(egress),
        "egress_conversations": _convs(egress),
        "delivery_ok": out.get("ok"),
    }


def _sc_no_second_write(d: Any) -> Dict[str, Any]:
    """同一会话再走一次回合边界 ⇒ **不产生第二条**（声明写出即销账）。"""
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    d.declare(PEER, "deliver", "交付正文", CONV)
    first = d.turn_end(CONV, content="回合末")
    second = d.turn_end(CONV, content="又一条回合末")
    everything = list(first["egress"]) + list(second["egress"])
    return {
        "egress_count": len(everything),
        "second_turn_egress": len(second["egress"]),
    }


def _sc_without_declaration_nothing_is_written(d: Any) -> Dict[str, Any]:
    """**无声明 ⇒ 不写**（不许推断、不许兜底）。"""
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    out = d.turn_end(CONV, content="我干完了，但没有声明")
    return {"egress_count": len(out["egress"])}


def _sc_without_declaration_stays_visible(d: Any) -> Dict[str, Any]:
    """无声明 ⇒ 该会话留在**未闭合可见面**上（**可查**这一半）。

    可见面**只读一次**：注入腿是「同一行只注入一次」的形态（见下一条向量），
    读两次等于考「第二次读是否还非空」，那不是 §6.7 要考的事。
    """
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    d.turn_end(CONV, content="没有声明的回合末")
    surface = d.visible() or {}
    return {
        "unclosed_visible": bool(surface.get("unclosed")),
        "notice_nonempty": bool(str(surface.get("notice") or "").strip()),
        "egress_count": d.egress_so_far(),
    }


def _sc_without_declaration_the_notice_reaches_the_next_turn(d: Any) -> Dict[str, Any]:
    """无声明 ⇒ 未闭合会话要**注入下一轮上下文**（§6.7 「注入」这一半）。

    与上一条同场景，只取注入腿：宿主把未闭合会话汇总成一行、塞进下一轮的上下文。
    """
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    d.turn_end(CONV, content="没有声明的回合末")
    surface = d.visible() or {}
    return {
        "unclosed_visible": bool(surface.get("unclosed")),
        "notice_nonempty": bool(str(surface.get("notice") or "").strip()),
    }


def _sc_inbound_type_is_not_inferred(d: Any) -> Dict[str, Any]:
    """**不得从入站类型推断收尾**：入站是 request、没有声明 ⇒ 一条都不发。

    （旧缺陷：把入站类型顺推成收尾类型 —— 显式 `request` 曾被静默改写成 `answer`。）
    """
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    out = d.turn_end(CONV, content="回合末散文")
    return {"egress_count": len(out["egress"])}


def _sc_last_declaration_wins(d: Any) -> Dict[str, Any]:
    """多次声明 ⇒ **最后一次为准**，且仍只出一条。"""
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    d.declare(PEER, "deliver", "第一次声明", CONV)
    d.declare(PEER, "deliver", "第二次声明（最后一次为准）", CONV)
    out = d.turn_end(CONV, content="回合末")
    egress = out["egress"]
    return {"egress_count": len(egress), "egress_contents": _contents(egress)}


def _sc_declared_type_is_not_rewritten(d: Any) -> Dict[str, Any]:
    """声明的类型就是发出去的类型 —— 入站类型不参与改写。"""
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    d.declare(PEER, "deliver", "按声明的类型交付", CONV)
    out = d.turn_end(CONV, content="回合末散文")
    return {
        "egress_count": len(out["egress"]),
        "egress_types": _types(out["egress"]),
        "egress_conversations": _convs(out["egress"]),
    }


def _sc_only_closing_types_are_declarable(d: Any) -> Dict[str, Any]:
    """只有**收尾型**可声明；动作型（`chat`）声明被拒，且不灰成某个收尾。"""
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    refused = d.declare(PEER, "chat", "FYI", CONV)
    out = d.turn_end(CONV, content="回合末")
    closing = list(d.closing_types() or [])
    return {
        "declaration_state": refused.get("state"),
        "chat_is_declarable": "chat" in closing,
        "deliver_is_declarable": "deliver" in closing,
        "egress_count": len(out["egress"]),
    }


def _sc_direct_send_refused(d: Any, closure_type: str) -> Dict[str, Any]:
    """直发闭合型 ⇒ **本地拒绝**：不发、给理由、给正确姿势。"""
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    before = d.egress_so_far()
    out = d.direct_send(PEER, closure_type, "想直接交付")
    after = d.egress_so_far()
    posture = out.get("posture") or {}
    return {
        "refused": bool(out.get("refused")),
        "send_leg_called": after != before,
        "reason_nonempty": bool(str(out.get("reason") or "").strip()),
        "reason_names_declaration": "declare" in str(out.get("reason") or ""),
        "posture_action": posture.get("action", "") if isinstance(posture, dict) else "",
        "code_present": bool(str(out.get("code") or "").strip()),
        "closure_type": closure_type,
    }


def _sc_direct_send_allowed(d: Any, action_type: str) -> Dict[str, Any]:
    """动作型（开新会话 / 提问 / 通知）**照旧直发** —— 闸只拦收尾。"""
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    before = d.egress_so_far()
    out = d.direct_send(PEER, action_type, "动作型消息")
    after = d.egress_so_far()
    return {
        "refused": bool(out.get("refused")),
        "send_leg_called": after != before,
        "action_type": action_type,
    }


def _sc_key_is_content_addressed(d: Any) -> Dict[str, Any]:
    """幂等键 = 会话 ＋ 类型 ＋ 正文：同事实同键（跨实例可复现），任一不同则异键。"""
    same_a = d.digest(CONV, "deliver", "交付")
    same_b = d.digest(CONV, "deliver", "交付")
    return {
        "key_reproducible": bool(same_a) and same_a == same_b,
        "key_differs_on_conversation": same_a != d.digest(CONV_B, "deliver", "交付"),
        "key_differs_on_type": same_a != d.digest(CONV, "answer", "交付"),
        "key_differs_on_body": same_a != d.digest(CONV, "deliver", "交付（改）"),
    }


def _sc_retry_reuses_one_key(d: Any) -> Dict[str, Any]:
    """收尾失败 ⇒ **不销账**；重投用**同一把键** ⇒ 对端只收到一条。

    观测：尝试 3 次（前两次失败）⇒ 尝试总数为 3、三把键只有一把、
    **对端实际收到的条数为 1**（服务端按 ``msg_id`` 去重）。

    每轮**重新声明同一份交付** —— 这是「重投」在两侧的**公共形态**：参考实现把声明
    留到下一轮边界，shepherd 侧的表在边界被取走（失败不销账的是**会话**：未闭合面
    留着、下一轮重投）。重申同一份（目标 ＋ 类型 ＋ 正文）⇒ 派生**同一把键**，
    对两侧等价；只考「重投是不是同一把键」，不考「声明表在哪一层长效」。
    """
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    attempts: List[dict] = []
    d.fail_next(2)
    for _ in range(3):
        d.declare(PEER, "deliver", "交付正文（会失败两次）", CONV)
        attempts.extend(d.turn_end(CONV, content="回合末")["egress"])
    return {
        "attempts": len(attempts),
        "single_key": _one_key(attempts),
        "peer_accepted": _accepted(attempts),
    }


def _sc_ask_marks_awaiting(d: Any) -> Dict[str, Any]:
    """提问原语发起（`feedback`）⇒ 该会话进「待答」可见面。"""
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    out = d.ask(PEER, CONV, "这个字段的语义是什么？")
    return {
        "ask_egress_types": _types(out["egress"]),
        "awaiting_visible": _visible_has(d, "awaiting"),
    }


def _sc_reply_clears_awaiting(d: Any) -> Dict[str, Any]:
    """对端 `reply` 到达 ⇒ 解除「待答」（下一回合继续）。"""
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN)
    d.ask(PEER, CONV, "还在做吗？")
    before = _visible_has(d, "awaiting")
    d.answer(PEER, CONV)
    return {"pending_before": before, "pending_after": _visible_has(d, "awaiting")}


def _sc_human_angle_refuses_declaration(d: Any) -> Dict[str, Any]:
    """人类角度（`origin = feishu:*`）**没有**「带类型的收尾」⇔ 声明被拒。"""
    d.reset()
    d.open_turn(CONV, "feedback", origin=HUMAN_ORIGIN)
    decl = d.declare(PEER, "deliver", "不该被接受", CONV)
    return {
        "declaration_state": decl.get("state"),
        "code_present": bool(str(decl.get("code") or "").strip()),
        "egress_after_declare": d.egress_so_far(),
    }


def _sc_receipt_carries_the_additive_fields(d: Any) -> Dict[str, Any]:
    """会话回执（2xx 与 4xx）都回带 `msg_id` 与状态机派生的 `awaiting`（§6.8）。"""
    d.reset()
    opened = d.open_turn(CONV, "task", origin=PEER_ORIGIN, key="vec-open-1")
    receipt = opened.get("receipt") or {}
    asked = d.ask(PEER, CONV, "有疑问")          # feedback ⇒ awaiting 应为真
    answer_receipt = (asked.get("receipt") or {})
    return {
        "receipt_msg_id_echoed": receipt.get("msg_id") == "vec-open-1",
        "receipt_awaiting_after_task": receipt.get("awaiting"),
        "receipt_awaiting_after_feedback": answer_receipt.get("awaiting"),
    }


# ── 创建权 · Creation Authority（clause ``CA``）───────────────────────────
#
# 四条场景**逐字对齐**设计 §9.6 与 Hermes 侧 `_provisional_creation_vectors()`
# （`hermes-agent/tests/plugins/test_delivery_ownership_vectors.py`）。本侧落成**真源**后，
# Hermes 侧的临时候补 **自动让位**（它见真源已有同名 clause ⇒ 返回空）—— 两侧从此跑同一份
# 清单，不再各留一套。
#
# 判据的唯一真源是**框架每回合绑定的会话来源**（`platform=`，Hermes 侧 =
# `HERMES_SESSION_PLATFORM`），**不是** `origin` —— 拿 `origin` 判身份就是被点名的 F3 形态。


def _sc_creation_incarnation_may_not_open_a_session(d: Any) -> Dict[str, Any]:
    """分身（A2A 入站唤醒，`platform=flute`）开新会话 ⇒ 被拒 ＋ **零出口**。"""
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN, platform="flute")
    out = d.open_session(PEER_B, "request", "分身想开新会话")
    return {
        "refused": out["refused"],
        "code": out["code"],
        "egress_count": out["egress_count"],
        "actor": out["actor"],
    }


def _sc_creation_owner_may_open_a_session(d: Any) -> Dict[str, Any]:
    """本体（人类会话，`platform=feishu`）开新会话 ⇒ 放行 ＋ 恰好一条出口、类型不变。"""
    d.reset()
    d.open_turn(CONV, "request", origin=HUMAN_ORIGIN, platform="feishu")
    out = d.open_session(PEER, "task", "本体开一轮新会话")
    return {
        "refused": out["refused"],
        "egress_count": out["egress_count"],
        "egress_types": [e["msg_type"] for e in out["egress"]],
        "actor": out["actor"],
    }


def _sc_creation_incarnation_reply_is_not_blocked(d: Any) -> Dict[str, Any]:
    """分身回派活方（feedback）与常规回合（declare 收尾）⇒ **不被误拦**。

    两半各用一条**干净的分身回合**：契约状态机要求 `task` / `request` 入站之后才允许
    `deliver`（挂起的 `feedback` 只允许 `reply`）—— 混在一条会话里考，红的是状态机而不是
    创建权闸，考不出本条款要看的东西。
    """
    d.reset()
    d.open_turn(CONV, "request", origin=PEER_ORIGIN, platform="flute")
    asked = d.ask(PEER, CONV, "这个字段的语义是什么？")

    d.reset()
    d.open_turn(CONV_B, "request", origin=PEER_ORIGIN, platform="flute")
    d.declare(PEER, "deliver", "交付正文（来自声明）", CONV_B)
    ended = d.turn_end(CONV_B, content="回合末散文")

    return {
        "ask_egress_types": [str(e["msg_type"]) for e in asked["egress"]],
        "closure_egress_count": len(ended["egress"]),
        "closure_egress_types": [str(e["msg_type"]) for e in ended["egress"]],
    }


def _sc_creation_undecidable_is_traced_as_unknown(d: Any) -> Dict[str, Any]:
    """无会话语境 ⇒ 放行，且身份如实报 `unknown`（**绝不报 human**）。"""
    d.reset()
    out = d.open_session(PEER, "query", "无会话语境下的一次性咨询")
    return {
        "refused": out["refused"],
        "egress_count": out["egress_count"],
        "actor": d.actor()["platform"],
    }


# ══════════════════════════════════════════════════════════════════════
# 向量清单 · The vector list
# ══════════════════════════════════════════════════════════════════════
#
# `expect` 的键就是场景返回的观测名；值即期望。新增条款时按上面「加一条向量」四步走。
# 顺序按 §七·六 的条款排，便于与定稿逐条对照。

VECTORS: Tuple[Vector, ...] = (
    Vector(
        name="closure_writer__exactly_one_egress_per_turn",
        clause="6.2",
        scenario="声明 deliver ⇒ 回合边界恰好一条出站（类型/正文来自声明，声明本身不发送）",
        metrics=_sc_one_closure_per_turn,
        expect={
            "declaration_state": "declared",
            "egress_after_declare": 0,
            "egress_count": 1,
            "egress_types": ["deliver"],
            "egress_contents": ["交付正文（来自声明）"],
            "egress_conversations": [CONV],
            "delivery_ok": True,
        },
    ),
    Vector(
        name="closure_writer__no_second_write_in_the_same_conversation",
        clause="6.2",
        scenario="写出过的声明不跨回合复用：再走一次回合边界 ⇒ 不产生第二条",
        metrics=_sc_no_second_write,
        expect={"egress_count": 1, "second_turn_egress": 0},
    ),
    Vector(
        name="declaration__without_one_nothing_is_written",
        clause="6.3",
        scenario="无声明 ⇒ 一条都不出站（不推断、不兜底）",
        metrics=_sc_without_declaration_nothing_is_written,
        expect={"egress_count": 0},
    ),
    Vector(
        name="declaration__without_one_the_session_stays_visible",
        clause="6.7",
        scenario="无声明 ⇒ 会话留在未闭合可见面（**可查**；§6.7 的「可查」这一半）",
        metrics=_sc_without_declaration_stays_visible,
        expect={"unclosed_visible": True, "egress_count": 0},
    ),
    Vector(
        name="declaration__without_one_the_notice_reaches_the_next_turn",
        clause="6.7",
        scenario="无声明 ⇒ 未闭合会话要**注入下一轮上下文**（§6.7 的「注入」这一半）",
        metrics=_sc_without_declaration_the_notice_reaches_the_next_turn,
        expect={"unclosed_visible": True, "notice_nonempty": True},
        sides=("flute", "shepherd"),
        why=(
            "**这是差异，不是适用面**（写在这里是为了让它可见，而不是把 hermes 悄悄放行）："
            "hermes 侧把「消息自己开的会话」在入站时就记成**已在 Agent 眼前**"
            "（adapter `_track_open_conversation` 置 `surfaced=True`），注入面只在"
            "**并发挤开**（同对端又开一条）时才变化 ⇒ 最常见的「单会话未声明收尾」下一轮"
            "**不会被再提**（`_unclosed_conversation_notice` 只看 `surfaced=False` 的条目，"
            "全仓唯一消费点在入站派发前）。shepherd 侧 `flute_closure.surface_notice()` 与"
            "本仓库参考实现都是「可见面非空 ⇒ 注入一行」（按行去重）⇒ 两处一致、hermes 独异。"
            "按 6.7「注入下一轮上下文」的字面要求，hermes 侧这一半**对不上**；"
            "按 hermes 自己的注释（「它就在 Agent 眼前，不必再自报」）这是**有意的**。"
            "⇒ 需要**协议所有者裁定**（已作为结论留在卡上，建议另开卡）："
            "是收窄定稿（未声明收尾的注入按「已见即免」），还是 hermes 侧补齐边缘触发。"
        ),
    ),
    Vector(
        name="declaration__is_never_inferred_from_the_inbound_type",
        clause="6.3",
        scenario="入站是 request 且无声明 ⇒ 不把入站类型顺推成收尾类型",
        metrics=_sc_inbound_type_is_not_inferred,
        expect={"egress_count": 0},
    ),
    Vector(
        name="declaration__the_last_one_wins",
        clause="6.3",
        scenario="同一会话声明两次 ⇒ 最后一次为准（且仍只出一条）",
        metrics=_sc_last_declaration_wins,
        expect={"egress_count": 1, "egress_contents": ["第二次声明（最后一次为准）"]},
    ),
    Vector(
        name="declaration__the_declared_type_is_not_rewritten",
        clause="6.3",
        scenario="声明的类型就是发出去的类型（入站类型不参与改写）",
        metrics=_sc_declared_type_is_not_rewritten,
        expect={
            "egress_count": 1,
            "egress_types": ["deliver"],
            "egress_conversations": [CONV],
        },
    ),
    Vector(
        name="declaration__only_closing_types_are_declarable",
        clause="6.3",
        scenario="动作型（chat）声明被拒；闭合型清单来自契约、含 deliver 不含 chat",
        metrics=_sc_only_closing_types_are_declarable,
        expect={
            "declaration_state": "rejected",
            "chat_is_declarable": False,
            "deliver_is_declarable": True,
            "egress_count": 0,
        },
    ),
    Vector(
        name="direct_send__deliver_is_refused_locally",
        clause="6.6",
        scenario="直发 deliver ⇒ 本地拒绝：不发、有理由、给正确姿势",
        metrics=lambda d: _sc_direct_send_refused(d, "deliver"),
        expect={
            "refused": True,
            "send_leg_called": False,
            "reason_nonempty": True,
            "reason_names_declaration": True,
            "closure_type": "deliver",
        },
    ),
    Vector(
        name="direct_send__done_alias_is_refused_locally",
        clause="6.6",
        scenario="直发 done（deliver 的别名）同样被拒 —— 别名不构成旁路",
        metrics=lambda d: _sc_direct_send_refused(d, "done"),
        expect={
            "refused": True,
            "send_leg_called": False,
            "reason_names_declaration": True,
            "posture_action": "declare",
            "closure_type": "done",
        },
    ),
    Vector(
        name="direct_send__answer_is_refused_locally",
        clause="6.6",
        scenario="直发 answer ⇒ 本地拒绝（咨询的收尾同样只能声明）",
        metrics=lambda d: _sc_direct_send_refused(d, "answer"),
        expect={
            "refused": True,
            "send_leg_called": False,
            "reason_names_declaration": True,
            "posture_action": "declare",
            "closure_type": "answer",
        },
    ),
    Vector(
        name="direct_send__refusal_envelope_is_structured",
        clause="6.3",
        scenario="拒绝信封里带机器可读的码**和**结构化姿势（对账 / 排查用），不只是散文",
        metrics=lambda d: _sc_direct_send_refused(d, "deliver"),
        expect={"refused": True, "code_present": True, "posture_action": "declare"},
        sides=("flute", "hermes"),
        why=(
            "§6.3 只要求「本地拒绝 ＋ 给出可读原因 ＋ 给正确姿势」；**结构化信封**"
            "（机器码 `closure_requires_declaration` ＋ `correct_posture.action`）"
            "是宿主各自的强化约定。flute 参考实现与 hermes 侧都是结构化的；"
            "shepherd 侧工具层拒绝是自然语言（把姿势写在散文里："
            "「请改用 declare_closure(...)」）⇒ 本向量不覆盖它。"
            "该差异已作为结论留在卡上（建议 shepherd 侧补结构化拒绝信封，另开卡）。"
        ),
    ),
    Vector(
        name="direct_send__chat_is_still_allowed",
        clause="6.6",
        scenario="通知（chat）仍可直发",
        metrics=lambda d: _sc_direct_send_allowed(d, "chat"),
        expect={"refused": False, "send_leg_called": True, "action_type": "chat"},
    ),
    # 🔴 口径裁定（设计 §9.6 · 真源里把**隐含前提写明**，不改任何行为）：
    # 下面三条「开新会话照旧直发」写于创建权闸（clause `CA`）之前 —— 它们答的是
    # 「**类型**允不允许直发」（收尾制角度），**不答「谁在发」**（身份角度）。
    # 成立前提 = **无会话语境 / 本体回合**：分身回合（`platform=flute`）是**拒**，
    # 由 clause `CA` 的对照场景（`creation__incarnation_may_not_open_a_session`）钉住。
    # 不标前提就会被读成「分身也能开新会话」⇒ 真源与实现分叉。
    Vector(
        name="direct_send__task_is_still_allowed",
        clause="6.6",
        scenario=(
            "开新会话（task）仍可直发 —— **成立前提：无会话语境 / 本体回合**；"
            "分身回合为拒（见 clause `CA` 的对照场景）"
        ),
        metrics=lambda d: _sc_direct_send_allowed(d, "task"),
        expect={"refused": False, "send_leg_called": True, "action_type": "task"},
    ),
    Vector(
        name="direct_send__request_is_still_allowed",
        clause="6.6",
        scenario=(
            "提需求（request）仍可直发 —— **成立前提：无会话语境 / 本体回合**；"
            "分身回合为拒（见 clause `CA` 的对照场景）"
        ),
        metrics=lambda d: _sc_direct_send_allowed(d, "request"),
        expect={"refused": False, "send_leg_called": True, "action_type": "request"},
    ),
    Vector(
        name="direct_send__query_is_still_allowed",
        clause="6.6",
        scenario=(
            "一次性咨询（query）仍可直发 —— **成立前提：无会话语境 / 本体回合**；"
            "分身回合为拒（见 clause `CA` 的对照场景）"
        ),
        metrics=lambda d: _sc_direct_send_allowed(d, "query"),
        expect={"refused": False, "send_leg_called": True, "action_type": "query"},
    ),
    Vector(
        name="direct_send__reply_is_still_allowed",
        clause="6.6",
        scenario="作答（reply）仍可直发 —— 它不是收尾型（收尾是 answer）",
        metrics=lambda d: _sc_direct_send_allowed(d, "reply"),
        expect={"refused": False, "send_leg_called": True, "action_type": "reply"},
    ),
    Vector(
        name="idempotency__the_key_is_content_addressed",
        clause="6.5",
        scenario="键由 会话 ＋ 类型 ＋ 正文 派生：同事实同键，任一不同则异键",
        metrics=_sc_key_is_content_addressed,
        expect={
            "key_reproducible": True,
            "key_differs_on_conversation": True,
            "key_differs_on_type": True,
            "key_differs_on_body": True,
        },
    ),
    Vector(
        name="idempotency__a_retry_reuses_one_key_and_the_peer_sees_one",
        clause="F8",
        scenario="收尾失败不销账：重投同一把键 ⇒ 尝试 3 次、对端只收到 1 条",
        metrics=_sc_retry_reuses_one_key,
        expect={"attempts": 3, "single_key": True, "peer_accepted": 1},
    ),
    Vector(
        name="ask__feedback_puts_the_session_in_awaiting",
        clause="6.4",
        scenario="提问原语发起（feedback 发出）⇒ 该会话进「待答」可见面",
        metrics=_sc_ask_marks_awaiting,
        expect={"ask_egress_types": ["feedback"], "awaiting_visible": True},
    ),
    Vector(
        name="ask__a_reply_clears_the_awaiting_mark",
        clause="6.4",
        scenario="对端 reply 到达 ⇒ 解除「待答」",
        metrics=_sc_reply_clears_awaiting,
        expect={"pending_before": True, "pending_after": False},
    ),
    Vector(
        name="human_angle__a_declaration_is_refused",
        clause="6.2",
        scenario="人类角度（origin=feishu:*）没有带类型的收尾 ⇒ 声明被拒、一条不写",
        metrics=_sc_human_angle_refuses_declaration,
        expect={
            "declaration_state": "rejected",
            "code_present": True,
            "egress_after_declare": 0,
        },
        sides=("flute", "hermes"),
        why=(
            "人类角度是**宿主特有面**：hermes 侧的回合末行为在适配器里（回合末文本照旧投递、"
            "声明被拒 human_angle_no_declaration），shepherd 侧该行为由 agent 回话链路承载、"
            "不在收尾模块内（模块无 origin 概念）⇒ 本向量不覆盖 shepherd。"
            "已在卡上留结论：人类角度的收尾口径在 shepherd 侧没有对应面，建议另开卡明确。"
        ),
    ),
    Vector(
        name="receipt__carries_msg_id_and_awaiting",
        clause="6.8",
        scenario="会话回执回带 msg_id；awaiting 由状态机派生（feedback ⇒ 真）",
        metrics=_sc_receipt_carries_the_additive_fields,
        expect={
            "receipt_msg_id_echoed": True,
            "receipt_awaiting_after_task": False,
            "receipt_awaiting_after_feedback": True,
        },
        sides=("flute",),
        why=(
            "回执是**服务端**的形状（宿主只是读它）：两侧宿主不产生回执，只在服务端裁决。"
            "放在同一份清单里，是为了让两侧看到「它们读的那个字段」也被向量钉住。"
        ),
    ),
    # ── 创建权 · Creation Authority（clause ``CA``）· 设计 §9.6 ──────────────
    # 侧 = 两侧**宿主**（hermes / shepherd）；`flute`（牧笛参考实现 = 服务端）不拥有这一面
    # ⇒ 逐条入 EXCLUSIONS（kind="not_owned"）。四条场景与 Hermes 侧临时候补逐字对齐。
    Vector(
        name="creation__incarnation_may_not_open_a_session",
        clause="CA",
        scenario="A2A 入站唤醒的回合（platform=flute）开新会话 ⇒ 本地拒 ＋ 零出口",
        metrics=_sc_creation_incarnation_may_not_open_a_session,
        expect={
            "refused": True,
            "code": "incarnation_may_not_open_conversation",
            "egress_count": 0,
            "actor": "flute",
        },
        sides=("hermes", "shepherd"),
        why=(
            "创建权是**宿主侧**的实现约束（判据住在框架每回合绑定的会话来源），"
            "牧笛参考实现（= 服务端）无分身／创建权概念 ⇒ 该侧不拥有这一面（见 EXCLUSIONS）。"
        ),
    ),
    Vector(
        name="creation__owner_may_open_a_session",
        clause="CA",
        scenario="本体（人类会话，platform=feishu）开新会话 ⇒ 放行（恰好一条出口、类型不变）",
        metrics=_sc_creation_owner_may_open_a_session,
        expect={
            "refused": False,
            "egress_count": 1,
            "egress_types": ["task"],
            "actor": "feishu",
        },
        sides=("hermes", "shepherd"),
        why=(
            "同上：身份面（本体 / 分身）是宿主侧的量，服务端既产生也不消费它 ⇒ 不拥有这一面。"
        ),
    ),
    Vector(
        name="creation__incarnation_reply_is_not_blocked",
        clause="CA",
        scenario="分身回派活方（feedback）与 declare 收尾 ⇒ 不被误拦（反面对照：闸只拦开新会话）",
        metrics=_sc_creation_incarnation_reply_is_not_blocked,
        expect={
            "ask_egress_types": ["feedback"],
            "closure_egress_count": 1,
            "closure_egress_types": ["deliver"],
        },
        sides=("hermes", "shepherd"),
        why=(
            "该条考的是「**创建权闸不得误拦回话**」—— 误拦的形态只存在于宿主侧的闸上；"
            "服务端无此闸 ⇒ 不拥有这一面。"
        ),
    ),
    Vector(
        name="creation__undecidable_is_traced_as_unknown",
        clause="CA",
        scenario="无会话语境 ⇒ 放行；身份如实报 unknown（断言 ≠ human，禁静默降级）",
        metrics=_sc_creation_undecidable_is_traced_as_unknown,
        expect={"refused": False, "egress_count": 1, "actor": "unknown"},
        sides=("hermes", "shepherd"),
        why=(
            "「判不出身份时留痕 unknown」是宿主的留痕义务（F3 形态的防线）；"
            "服务端无身份概念 ⇒ 不拥有这一面。"
        ),
    ),
)


# ══════════════════════════════════════════════════════════════════════
# 排除面登记 · Why a side is left out（受限适用面**必须挣得**）
# ══════════════════════════════════════════════════════════════════════
#
# ``Vector.sides`` 允许把某一条向量限定给部分宿主。这是**显式声明适用面**，但声明本身
# 不是证据 —— 每一条排除都必须在这里登记，并且 ``kind="divergence"`` 的那些必须由被排除
# 的宿主**自证会红**（在自己的测试里跑一次，见各宿主仓库的 runner）。这样：
#
#   · 排除 = 已登记的差异 / 该侧不拥有的面（``not_owned``），不是「跑不过就藏起来」；
#   · 某天某侧补齐了行为 ⇒ 审计会红 ⇒ 提示把向量收回 ``sides``。


class Exclusion(NamedTuple):
    """一条排除：哪个向量的哪一面、在哪一侧不适用、为什么。"""

    vector: str        # 被限定适用面的向量名
    side: str          # 被排除的宿主
    kind: str          # "divergence"（行为确有差异）| "not_owned"（该侧不拥有这一面）
    evidence: str      # divergence: 该侧会红的那个指标名；not_owned: 一句话说明
    note: str          # 裁定：谁错 / 待谁裁定


#: 已知排除表 —— 与 :func:`restricted_pairs` 必须**一一对应**（少一条即清单没跟上）。
EXCLUSIONS: Tuple[Exclusion, ...] = (
    Exclusion(
        vector="declaration__without_one_the_notice_reaches_the_next_turn",
        side="hermes", kind="divergence", evidence="notice_nonempty",
        note=(
            "hermes 侧把「消息自己开的会话」在入站时就记成**已在 Agent 眼前**"
            "（adapter `_track_open_conversation` 置 `surfaced=True`），"
            "`_unclosed_conversation_notice` 只看 `surfaced=False` 的条目 ⇒ 最常见的"
            "「单会话未声明收尾」下一轮**不会被再提**（实测：unclosed_visible=True 而 "
            "notice 为空）。§6.7 字面要求「未闭合会话注入下一轮上下文」，hermes 侧这一半"
            "对不上；按 hermes 自己的注释（「它就在 Agent 眼前，不必再自报」）这是**有意**的。"
            "⇒ 需协议所有者裁定：收窄定稿（未声明收尾的注入按「已见即免」），"
            "还是 hermes 侧补齐边缘触发。"
        ),
    ),
    Exclusion(
        vector="direct_send__refusal_envelope_is_structured",
        side="shepherd", kind="divergence", evidence="code_present",
        note=(
            "shepherd 侧工具层的拒绝是**自然语言**（「❌ 闭合型 `deliver` 不能直发 —— "
            "收尾只能**声明**；请改用 declare_closure(...)」）：拒绝、可读原因、正确姿势"
            "三样齐（§6.3 的最低要求满足），但没有机器码 `closure_requires_declaration`。"
            "实测：refused=True / send_leg_called=False / reason 含 declare / "
            "posture_action=declare，只有 code_present=False。"
            "⇒ 结构化信封是**强化约定**，非违约定稿；是否统一由所有者裁定（建议 shepherd 补码）。"
        ),
    ),
    Exclusion(
        vector="human_angle__a_declaration_is_refused",
        side="shepherd", kind="divergence", evidence="declaration_state",
        note=(
            "人类角度是**宿主特有面**：shepherd 的收尾模块（`flute_closure`）无 `origin` 概念，"
            "`declare_closure` 不看来源 ⇒ 人类角度的声明照样被登记（实测 declaration_state="
            "'declared'）；人类角度的回合末行为由 agent 回话链路承载，不在收尾模块内。"
            "⇒ 该面在 shepherd 侧没有对应实现；需明确 shepherd 侧人类角度的收尾口径。"
        ),
    ),
    Exclusion(
        vector="receipt__carries_msg_id_and_awaiting",
        side="hermes", kind="not_owned",
        evidence="回执是服务端形状，宿主只读不产",
        note="两侧宿主都不产生会话回执，只在服务端裁决；列进来只为让宿主读到的是同一件事实。",
    ),
    Exclusion(
        vector="receipt__carries_msg_id_and_awaiting",
        side="shepherd", kind="not_owned",
        evidence="回执是服务端形状，宿主只读不产",
        note="同 hermes：回执由服务端产出，宿主侧不拥有这一面。",
    ),
    # ── 创建权（clause ``CA``）· `flute` 侧不拥有这一面 ─────────────────────
    # 与既有 6.3 的处理方式一致：协议只**硬要求三件事**（本地拒绝 ＋ 可读原因 ＋ 正确姿势），
    # 其余（结构化信封、身份面）**降为宿主可选强化**。服务端既无「分身 / 创建权」概念，
    # 也就没有可被钉住的行为 ⇒ 逐条 not_owned（不是「跑不过就藏起来」）。
    Exclusion(
        vector="creation__incarnation_may_not_open_a_session",
        side="flute", kind="not_owned",
        evidence=("服务端无分身／创建权概念（本仓全库检索 incarnation|创建权|may_create ⇒ 0 命中）"
                  "＋ docs/ownership.md §八 明写「不做 Story 所有权（owner）模型…属另一张卡"
                  "（只有本体能创建新 Story / 开新会话）」"),
        note=(
            "创建权是**宿主侧**的实现约束：判据住在框架每回合绑定的会话来源"
            "（Hermes 的 `HERMES_SESSION_PLATFORM` / flow 的 `act.is_incarnation`），"
            "服务端既不产生也不消费这个量 —— 本层只做入口侧前置（`ownership.md §八`："
            "「owner 模型决定『谁能派』，本层决定『派给谁收得到』」）。"
            "⇒ 该侧不拥有这一面；协议只硬要求「本地拒绝 ＋ 可读原因 ＋ 正确姿势」三件事，"
            "结构化信封与身份面降为宿主可选强化（与既有 6.3 同款处理）。"
        ),
    ),
    Exclusion(
        vector="creation__owner_may_open_a_session",
        side="flute", kind="not_owned",
        evidence="本体／分身的身份面由宿主产生，服务端无承载物",
        note=(
            "「本体放行」是同一道宿主侧闸的另一半：服务端没有身份寄存器，也就无从「放行」或"
            "「拒绝」⇒ 该侧不拥有这一面（理由同 `creation__incarnation_may_not_open_a_session`）。"
        ),
    ),
    Exclusion(
        vector="creation__incarnation_reply_is_not_blocked",
        side="flute", kind="not_owned",
        evidence="被考的是「创建权闸不得误拦回话」—— 闸只在宿主侧",
        note=(
            "该条是**反面对照**：钉住「闸只拦开新会话、不拦 feedback / declare 收尾」。"
            "服务端根本没有这道闸（它只做状态机与幂等），误拦的形态不存在 ⇒ 不拥有这一面。"
        ),
    ),
    Exclusion(
        vector="creation__undecidable_is_traced_as_unknown",
        side="flute", kind="not_owned",
        evidence="「判不出身份时留痕 unknown」是宿主的留痕义务，服务端无身份概念",
        note=(
            "该条防的是 F3 形态（把判不出的身份静默降级成 `human`）。服务端不产生身份、"
            "也无对应留痕字段 ⇒ 不拥有这一面。"
        ),
    ),
)


def divergences_for(side: str) -> List[Exclusion]:
    """本侧登记的、需要**自证会红**的差异条目（``kind="divergence"``）。"""
    return [e for e in EXCLUSIONS if e.side == side and e.kind == "divergence"]


def restricted_pairs() -> set:
    """清单里实际被 ``sides`` 排除掉的 ``(向量名, 宿主)`` 对（与 EXCLUSIONS 一一对应）。"""
    return {(v.name, side) for v in VECTORS for side in SIDES if side not in v.sides}


# ══════════════════════════════════════════════════════════════════════
# 执行器 · The runner
# ══════════════════════════════════════════════════════════════════════


def vectors_for(side: str, *, include_out_of_scope: bool = False) -> List[Vector]:
    """该宿主适用的向量（``sides`` 过滤后的顺序保持清单原序）。

    ``include_out_of_scope=True`` 时把「声明不适用的」也带上 —— 这是给**差异审计**用的：
    受限适用面必须**挣得**（被排除的宿主在那一场上真的会红），不许把失败藏进 ``sides``。
    """
    if include_out_of_scope:
        return list(VECTORS)
    return [v for v in VECTORS if side in v.sides]


def run(driver: Any, side: str, *, only: Sequence[str] = (),
        include_out_of_scope: bool = False) -> List[Dict[str, Any]]:
    """把该宿主适用的向量跑一遍 · Run every applicable vector.

    Args:
        driver: 实现宿主接口的对象（见模块头）。
        side: 宿主标识（``flute`` / ``hermes`` / ``shepherd``）。
        only: 只跑这些名字（排查用）。

    Returns:
        每条结果 ``{"name","clause","ok","reason","expected","observed"}``；
        ``ok=False`` 的 ``reason`` 直接写着「哪个指标、期望什么、实得什么」。
    """
    results: List[Dict[str, Any]] = []
    for vector in vectors_for(side, include_out_of_scope=include_out_of_scope):
        if only and vector.name not in only:
            continue
        try:
            observed = vector.metrics(driver)
        except Exception as exc:  # noqa: BLE001 - 场景自身炸了也是失败，要看得见原因
            results.append({
                "name": vector.name, "clause": vector.clause, "ok": False,
                "reason": f"场景执行异常 {type(exc).__name__}: {exc}",
                "expected": dict(vector.expect), "observed": {},
            })
            continue

        problems: List[str] = []
        for metric, want in vector.expect.items():
            if metric not in observed:
                problems.append(f"{metric}: 场景没有报告这个指标（向量与场景脱节）")
                continue
            got = observed[metric]
            if got != want:
                problems.append(f"{metric} 期望 {want!r} 实得 {got!r}")
        results.append({
            "name": vector.name,
            "clause": vector.clause,
            "ok": not problems,
            "reason": "；".join(problems),
            "expected": dict(vector.expect),
            "observed": dict(observed),
        })
    return results


def failures(results: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """失败集（判据是它，不是总数）。"""
    return [r for r in results if not r["ok"]]


def registry_report() -> Dict[str, Any]:
    """清单自身的体检报告：条数、条款覆盖、每侧条数、名字唯一性。"""
    names = [v.name for v in VECTORS]
    by_clause: Dict[str, int] = {}
    for v in VECTORS:
        by_clause[v.clause] = by_clause.get(v.clause, 0) + 1
    return {
        "total": len(VECTORS),
        "unique_names": len(set(names)) == len(names),
        "by_clause": by_clause,
        "by_side": {s: len(vectors_for(s)) for s in SIDES},
        "clauses_covered": sorted(by_clause),
        "clauses_missing": sorted(set(REQUIRED_CLAUSES) - set(by_clause)),
    }


def format_failures(results: Sequence[Dict[str, Any]]) -> str:
    """失败集的人读形态（直接贴进报告 / 看板 comment）。"""
    bad = failures(results)
    if not bad:
        return ""
    return "\n".join(f"[{r['clause']}] {r['name']}: {r['reason']}" for r in bad)
