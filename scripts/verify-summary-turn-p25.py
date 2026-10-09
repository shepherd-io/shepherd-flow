#!/usr/bin/env python3
"""P2.5 验收取证 · 汇总**回合**生命周期（docs/design/story-authority.md §6.3）.

跑法（在 shepherd-flow 仓库根）::

    PYTHONPATH=src python3 scripts/verify-summary-turn-p25.py

零副作用：全程用**临时** SHEPHERD_HOME / flow.db / audit.db（不碰生产实例，
不启动 / 不重启任何服务，不发任何真实消息 —— 调度类工具的 handler 换成替身，
只看「策略是否放行到 handler」）。

打印 7 段 —— 与卡上 7 条验收标准逐条对应，每段都打**原文**（状态快照 /
生命周期留痕 / 工具可用性与拒绝原文 / 配置读取结果）。任一项不成立 ⇒ 退出码 1。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

TMP = Path(tempfile.mkdtemp(prefix="p25-summary-turn-"))
os.environ["SHEPHERD_HOME"] = str(TMP / "shepherd-home")
os.environ["SHEPHERD_AUDIT_DB_PATH"] = str(TMP / "audit.db")
os.environ["SHEPHERD_FLOW_DB_PATH"] = str(TMP / "flow.db")
os.environ["SHEPHERD_WORKSPACE"] = str(TMP / "workspace")
(TMP / "shepherd-home" / "profiles").mkdir(parents=True, exist_ok=True)
(TMP / "workspace").mkdir(parents=True, exist_ok=True)

from shepherd.config_loader import DEFAULT_CONFIG  # noqa: E402
from shepherd.core.loop import _build_registry  # noqa: E402
from shepherd.flow import db as flow_db  # noqa: E402
from shepherd.flow import summary_mode as SM  # noqa: E402
from shepherd.gateway import outbound_identity as OI  # noqa: E402
# 动作级策略（工具 × 动作）的真源 —— 漂移守卫也在这里（§5.2）。
from shepherd.tools import tool_policy as TP  # noqa: E402

HOST = "muyangren"
OTHER_HOST = "host-b"   # 另一个本体（**不是**任何真实实例名：红线纪律）
WAKE = {
    "source": SM.WAKE_SOURCE_HANDOFF,
    "id": 7,
    "by": "peer-a#2",
    "anchor_kind": "story_id",
    "anchor": "s-demo",
}

_OK: list[bool] = []
_RESULTS: list[tuple[str, bool]] = []

#: **已知先天失败** —— docs/design/tool-system.md §5.2 已把这里的 4 项**全部治好** ⇒ 空集。
#:
#: 历史：上一卡（story 家族合并）在基线树 ``26467e9`` 上实测 ``30/34``；合并后工作区
#: ``31/35``，其中 4 项因**名字级白名单**无法表达「一个工具里既有读又有写」而挂
#: （第四节全挂，``handler 收到: ∅``）。当时只做「登记」，把恢复归属本卡。
#:
#: 本卡的治法（见 ``docs/design/tool-system.md`` §5.2）：判定入口从「工具名」升级为
#: **「工具 × 动作」**（:mod:`shepherd.tools.tool_policy`），于是：
#:
#:   · ``story_flow.advance / complete`` ⇒ 调度类，**放行到 handler**（原来整条被挡）
#:   · ``story_flow.progress``           ⇒ 拒绝（改任务状态，本轮不给）
#:   · ``send_message`` 不再按工具名判 ⇒ 按**目标通道**判（对端拒 / 人类放行）
#:   · 调度绑定（``dispatch_binding``）三条判据 ⇒ 由 ``story_flow`` 真路径验
#:
#: 本脚本**不改断言方向**：上面每条都是「按设计本该如此」，不是给现状找说法。
_KNOWN_PREEXISTING: tuple[str, ...] = ()


def check(label: str, ok: bool, detail: str = "") -> None:
    ok = bool(ok)
    _OK.append(ok)
    _RESULTS.append((label, ok))
    mark = "✅" if ok else "❌"
    print(f"  {mark} {label}" + (f" — {detail}" if detail else ""))


def rule(title: str) -> None:
    print(f"\n{'═' * 72}\n{title}\n{'═' * 72}")


def show(label: str, value) -> None:
    print(f"  · {label}: {json.dumps(value, ensure_ascii=False)}")


def _act_as_host(name: str = HOST) -> None:
    OI.bind_host(name)
    OI.clear()
    OI.bind_channel("human")


flow_db.ensure_schema()   # 临时库自建表（与生产同一条路径）


# ── 入站载荷（与真管线同构）· Inbound payloads ──────────────────────────────


def _human_payload(chat: str = "chat-human", text: str = "你在吗？") -> dict:
    return {
        "event": {
            "message": {
                "message_id": "m-human", "chat_id": chat, "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
            "sender": {"sender_id": {"open_id": "ou-placeholder-human"}},
        }
    }


def _wake_payload(story_id: str = "s-demo") -> dict:
    raw = _human_payload(text="分身结论正文")
    SM.mark_wake(raw, wake_id=7, by="peer-a#2", anchor_kind="story_id", anchor=story_id)
    return raw


def _peer_payload(story_id: str = "") -> dict:
    return {
        "_flute_original": {
            "type": "feedback", "sender": "peer-a", "conversation_id": "conv-1",
            "story_id": story_id,
        },
        "event": {"message": {"chat_id": "flute:dm:peer-a", "message_type": "text"}},
    }


def _owned_story(owner: str = HOST, *, done: bool = False) -> str:
    _act_as_host(owner)
    story = flow_db.create_story(
        title="验收：汇总回合", content="正文", owner=owner,
        created_by_incarnation=f"{owner}#3",
    )
    if done:
        phase = flow_db.create_phase(story.id, "唯一阶段", sequence=1)
        task = flow_db.create_task(phase.id, story.id, "唯一任务", sequence=1)
        flow_db.update_task_status(task.id, "done")
        conn = flow_db._connect()
        conn.execute("UPDATE flow_phases SET status = 'done' WHERE id = ?", (phase.id,))
        conn.commit()
        conn.close()
    return story.id


def _with_stub_handler(registry, name: str, sink: list):
    """把调度类工具的 handler 换成替身（**永不**真发消息）· Stub a dispatch handler."""
    tool = registry._tools.get(name)
    if tool is None:
        return False

    async def _stub(**params):
        sink.append({"tool": name, "params": params})
        return f"[stub] {name} executed"

    tool["handler"] = _stub
    return True


# ══════════════════════════════════════════════════════════════════════
rule("① 四条退出路径逐条可测（状态迁移 + 留痕原文）")
# ══════════════════════════════════════════════════════════════════════

SM.reset_turns()
enter = SM.on_inbound(agent=HOST, raw=_wake_payload(), now=1000.0)
show("进入（被唤醒）", enter["turn"])
check("唤醒 ⇒ 进入汇总回合", enter["entered"] is True
      and enter["turn"]["phase"] == SM.PHASE_SUMMARISING)

# ① 人类开口
human = SM.on_inbound(agent=HOST, raw=_human_payload(), now=1001.0)
show("① 人类开口 ⇒ 退出", {"kind": human["kind"], "exit_reason": human["exit_reason"],
                          "policy_wake": human["policy_wake"], "turn": human["turn"]})
check("① 人类开口 ⇒ 立即退出（exit_reason=human）", human["exit_reason"] == SM.EXIT_HUMAN)
check("① 退出后不再收窄（policy_wake 为空）", human["policy_wake"] == {})
check("① 退出后没有开着的回合", SM.active_turn(agent=HOST, now=1001.0) is None)

# ② 汇报发出
SM.reset_turns()
SM.on_inbound(agent=HOST, raw=_wake_payload(story_id="s-pending"), now=2000.0)
reported = SM.on_run_finished(agent=HOST, wake=dict(WAKE, anchor="s-pending"),
                              response="已收敛：结论已收到", now=2010.0)
show("② 汇报发出 ⇒ 标记本轮完成", {"reported": reported["reported"],
                                "exit_reason": reported["exit_reason"], "turn": reported["turn"]})
check("② 汇报发出 ⇒ 标记完成但**未退出**（phase=reported）",
      reported["reported"] is True and reported["exit_reason"] == ""
      and reported["turn"]["phase"] == SM.PHASE_REPORTED
      and reported["turn"]["open"] is True)

# ③ 超时
SM.reset_turns()
SM.enter_turn(agent=HOST, wake=dict(WAKE), now=3000.0)
limit = SM.turn_timeout_seconds(HOST)
swept = SM.sweep(now=3000.0 + limit + 1)
show("③ 超时退出", {"timeout_seconds": limit,
                  "closed": [t.to_dict() for t in swept]})
check(f"③ 无新消息超过 {limit:.0f}s ⇒ 退出（exit_reason=timeout）",
      [t.exit_reason for t in swept] == [SM.EXIT_TIMEOUT])

# ④ Story 终态
SM.reset_turns()
final_story = _owned_story(done=True)
SM.on_inbound(agent=HOST, raw=_wake_payload(story_id=final_story), now=4000.0)
story_exit = SM.on_run_finished(agent=HOST, wake=dict(WAKE, anchor=final_story),
                                response="交付完成", now=4010.0)
show("④ Story 交付完成 ⇒ 退出",
     {"story_final": SM.story_is_final(final_story), "exit_reason": story_exit["exit_reason"],
      "turn": story_exit["turn"]})
check("④ Story 归档 / 交付完成 ⇒ 退出（exit_reason=story_final）",
      story_exit["exit_reason"] == SM.EXIT_STORY_FINAL)


# ══════════════════════════════════════════════════════════════════════
rule("② 不粘滞：唤醒 ⇒ 汇报 ⇒ 必然回到常规态（完整生命周期留痕）")
# ══════════════════════════════════════════════════════════════════════

SM.reset_turns()
pending = _owned_story()
SM.on_inbound(agent=HOST, raw=_wake_payload(story_id=pending), now=5000.0)
SM.on_run_finished(agent=HOST, wake=dict(WAKE, anchor=pending), response="等您指示", now=5010.0)
SM.sweep(now=5010.0 + SM.turn_timeout_seconds(HOST) + 1)
trail = [(r["event"], r.get("phase", ""), r.get("reason", "")) for r in SM.lifecycle()
         if r["event"] in ("enter", "reported", "exit")]
for row in trail:
    print(f"  · 留痕: event={row[0]} phase={row[1]} reason={row[2] or '-'}")
phases = [row[1] for row in trail]
check("② 生命周期完整闭合：summarising → reported → closed",
      phases == [SM.PHASE_SUMMARISING, SM.PHASE_REPORTED, SM.PHASE_CLOSED])
check("② 松手之后没有开着的回合（不粘滞）",
      SM.active_turn(agent=HOST, now=5010.0 + 400) is None)

# ── 四条退出路径：常量 + **逐条真的走到** ────────────────────────────────
# 断言不靠「代码里有几行常量」，而靠**走一遍并比对实测原因**（常量与实测同值
# 才算数 —— 只查常量名会让「常量写了但没人用」蒙混过关）。
declared_exits = {n: getattr(SM, n) for n in sorted(dir(SM)) if n.startswith("EXIT_")}
show("② 代码里的退出原因常量", declared_exits)

walked: dict[str, str] = {}

# ① 人类开口 ⇒ 立即退出
SM.reset_turns()
SM.enter_turn(agent=HOST, wake=dict(WAKE), now=5100.0)
walked["① 人类开口"] = SM.on_inbound(
    agent=HOST, raw=_human_payload(), now=5101.0).get("exit_reason", "")

# ② 汇报发出 ⇒ 标记本轮完成、**不退出**（留追问窗口）
SM.reset_turns()
SM.enter_turn(agent=HOST, wake=dict(WAKE), now=5200.0)
SM.mark_reported(agent=HOST, now=5201.0, response="汇报正文")
still_open = SM.active_turn(agent=HOST, now=5202.0)
walked["② 汇报发出"] = (
    f"phase={still_open.phase}/未退出" if still_open is not None else "已退出"
)

# ③ 超时（无新消息）⇒ 退出
SM.reset_turns()
SM.enter_turn(agent=HOST, wake=dict(WAKE), now=5300.0)
expired = SM.sweep(now=5300.0 + SM.turn_timeout_seconds(HOST) + 1)
walked["③ 超时"] = expired[0].exit_reason if expired else ""

# ④ Story 归档 / 交付完成 ⇒ 退出
SM.reset_turns()
SM.enter_turn(agent=HOST, wake=dict(WAKE), now=5400.0)
final_turns = SM.exit_for_story(str(WAKE["anchor"]), now=5401.0)
walked["④ Story 终态"] = final_turns[0].exit_reason if final_turns else ""

show("② 四条退出路径逐条走到（实测原因）", walked)
check("② ①人类开口 / ③超时 / ④Story 终态 ⇒ 三条状态迁移路径都真能走到（常量=实测）",
      walked.get("① 人类开口") == SM.EXIT_HUMAN
      and walked.get("③ 超时") == SM.EXIT_TIMEOUT
      and walked.get("④ Story 终态") == SM.EXIT_STORY_FINAL)
check("② ②汇报发出 ⇒ 标记 reported 且**未退出**（留追问窗口）",
      walked.get("② 汇报发出") == f"phase={SM.PHASE_REPORTED}/未退出")
check("② 退出原因常量齐备且互不重复（human/timeout/story_final/disabled/replaced）",
      {"EXIT_HUMAN", "EXIT_TIMEOUT", "EXIT_STORY_FINAL", "EXIT_DISABLED",
       "EXIT_REPLACED"} <= set(declared_exits)
      and len(set(declared_exits.values())) == len(declared_exits))
check("② 走完之后没有开着的回合（四条路径都真松手）",
      SM.open_turns() == [] and SM.active_turn(agent=HOST, now=9999.0) is None)


# ══════════════════════════════════════════════════════════════════════
rule("③ 人类优先：汇总中人类追问 ⇒ 不受汇总限制（工具可用性证据）")
# ══════════════════════════════════════════════════════════════════════

SM.reset_turns()
SM.on_inbound(agent=HOST, raw=_wake_payload(), now=6000.0)
wake_run = SM.on_inbound(agent=HOST, raw=_wake_payload(), now=6001.0)
human_run = SM.on_inbound(agent=HOST, raw=_human_payload(), now=6002.0)


def _offered(wake: dict) -> tuple[bool, list[str]]:
    registry = _build_registry()
    registry.set_policy(SM.policy_if_active(agent=HOST, wake=wake))
    return registry.policy() is None, sorted(t["name"] for t in registry.get_schemas())


wake_none, wake_tools = _offered(wake_run["policy_wake"])
human_none, human_tools = _offered(human_run["policy_wake"])
print(f"  · 唤醒那一轮：policy is None = {wake_none} · 工具 {len(wake_tools)} 个")
print(f"  · 人类那一轮：policy is None = {human_none} · 工具 {len(human_tools)} 个")
print(f"  · 唤醒轮被收窄掉的工具: {sorted(set(human_tools) - set(wake_tools))}")
check("③ 唤醒那一轮确实被收窄", wake_none is False and set(wake_tools) < set(human_tools))
check("③ 人类追问那一轮**不带任何策略**（不受汇总限制）", human_none is True)
check("③ 人类那一轮执行类工具齐备（可写盘 / 可跑命令）",
      {"write_file", "terminal", "patch"} <= set(human_tools))

real_write = TMP / "human-wins.md"
registry = _build_registry()
registry.set_policy(SM.policy_if_active(agent=HOST, wake=human_run["policy_wake"]))
write_out = asyncio.run(registry.execute("write_file", {
    "path": str(real_write), "content": "人类优先",
}))
print(f"  · 人类那一轮真写盘: {real_write.exists()} · 回话前 40 字: {write_out[:40]!r}")
check("③ 人类那一轮**真的**写盘成功（副作用证据）",
      real_write.exists() and real_write.read_text(encoding="utf-8") == "人类优先")


# ══════════════════════════════════════════════════════════════════════
rule("④ 与「催」的协同：不执行，但可调度（真 registry + 真 owner 判据）")
# ══════════════════════════════════════════════════════════════════════

SM.reset_turns()
mine = _owned_story(HOST)
other = _owned_story(OTHER_HOST)
_act_as_host(HOST)
SM.on_inbound(agent=HOST, raw=_wake_payload(story_id=mine), now=7000.0)
urge = SM.on_inbound(agent=HOST, raw=_peer_payload(story_id=mine), now=7010.0)
show("催落在回合里 ⇒ 仍收窄、但不是退出", {
    "kind": urge["kind"], "exit_reason": urge["exit_reason"],
    "policy_wake": bool(urge["policy_wake"]), "turn_phase": (urge["turn"] or {}).get("phase"),
})
check("④ 催落在开着的回合里 ⇒ 仍受约束（policy_wake 非空）",
      urge["policy_wake"] != {} and urge["exit_reason"] == "")

sent: list = []
registry = _build_registry()
stubbed = _with_stub_handler(registry, "send_message", sent)
registry.set_policy(SM.policy_if_active(agent=HOST, wake=urge["policy_wake"]))

# ④-a 对外发送的**边界**：按**目标通道**判，不按工具名
#      （docs/design/story-authority.md 第六节；本卡把它接到「工具 × 动作」入口上）
#        · 发往人类（``feishu:<chat_id>``）        ⇒ **放行**（走到 handler）
#        · 发往**其他智能体**（``flute:…``）        ⇒ 拒（``outbound-peer-channel``）
#        · 裸名（判不出「发给谁」）                ⇒ 拒（``outbound-unknown-channel``，fail-closed）
human_reply = asyncio.run(registry.execute("send_message", {
    "target": "feishu:chat-human", "message": "给人类的汇报",
}))
n_human = len(sent)
peer_reply = asyncio.run(registry.execute("send_message", {
    "target": "flute:dm:peer-a", "message": "x", "story_id": mine,
}))
bare_reply = asyncio.run(registry.execute("send_message", {
    "target": "peer-a", "message": "x", "story_id": mine,
}))
_out_reasons = [r["reason"] for r in SM.refusals()][-2:]
show("④ 出站边界（人类 / 对端 / 裸名）", {
    "人类 handler 收到": n_human, "对端": peer_reply[:56], "裸名": bare_reply[:56],
    "最近两条归因": _out_reasons,
})
check("④ 出站边界：人类放行 / 对端拒 / 裸名 fail-closed 拒（都不给 handler）",
      n_human == 1 and "⛔" in peer_reply and "⛔" in bare_reply and len(sent) == n_human
      and _out_reasons == [SM.REASON_OUTBOUND_PEER, SM.REASON_OUTBOUND_UNKNOWN])

# ④-b 调度类**动作级**放行（本卡要治的病）：绑定「已有的、自己拥有的」Story
#      ⇒ ``advance`` / ``complete`` **放行到 handler**。
#      旧版名字级白名单把整条 ``story_flow`` 挡在门外 ⇒ 设计明文允许的调度动作
#      一并失去（``handler 收到: ∅``）。见 docs/design/tool-system.md §5.2。
adv_sent: list = []
if _with_stub_handler(registry, "story_flow", adv_sent):
    adv_out = asyncio.run(registry.execute("story_flow", {"action": "advance", "story_id": mine}))
    cmp_out = asyncio.run(registry.execute("story_flow", {"action": "complete", "story_id": mine}))
    show("④ 调度动作回话", {"advance": adv_out[:56], "complete": cmp_out[:56]})
    check("④ `story_flow.advance` / `complete`（自有 Story）⇒ **放行到 handler**",
          len(adv_sent) == 2
          and [c["params"].get("action") for c in adv_sent] == ["advance", "complete"]
          and all(c["params"].get("story_id") == mine for c in adv_sent)
          and "⛔" not in adv_out and "⛔" not in cmp_out,
          "handler 收到: " + json.dumps([c["params"] for c in adv_sent], ensure_ascii=False))
else:
    show("④ story_flow 未注册（跳过）", "")

# ④-b2 **同一个工具里的相反动作**必须被分开判：``progress`` 名字像汇报，
#      语义是**改任务状态** ⇒ 本轮一律不给（动作级 ``summary_turn=False``）。
before_prog = len(adv_sent)
prog_out = asyncio.run(registry.execute("story_flow", {
    "action": "progress", "story_id": mine, "status": "in_progress",
}))
show("④ `story_flow.progress` 拒绝原文", prog_out[:160])
check("④ `story_flow.progress` ⇒ **拒**（同一工具、不同动作，判据不同档）",
      "⛔" in prog_out and len(adv_sent) == before_prog
      and SM.refusals()[-1]["reason"] == SM.REASON_TURN_ACTION,
      f"reason={SM.refusals()[-1]['reason'] if SM.refusals() else '∅'}")

# ④-c 调用级调度判据三条（``dispatch_binding``，**同一个入口** —— 不再各工具自发）：
#        · 不带 ``story_id``  ⇒ 拒（= 借机开新 Story / 新会话）
#        · 别人的 Story       ⇒ 拒（派发权只随所有权）
#        · 不存在的 Story     ⇒ 拒（「已有的」是硬条件：不许凭空造一条来派）
for _label, _sid, _want in (
    ("不带 story_id", "", SM.REASON_DISPATCH_UNBOUND),
    ("别人的 Story", other, SM.REASON_DISPATCH_NOT_OWNER),
    ("不存在的 Story", "story-does-not-exist", SM.REASON_DISPATCH_UNKNOWN_STORY),
):
    _before = len(adv_sent)
    _reply = asyncio.run(registry.execute("story_flow", {"action": "advance", "story_id": _sid}))
    show(f"④ 调度{_label} ⇒ 拒绝原文", _reply[:150])
    check(f"④ 调度{_label} ⇒ 拒（{_want}，且**没**走到 handler）",
          "⛔" in _reply and len(adv_sent) == _before
          and SM.refusals()[-1]["reason"] == _want,
          f"reason={SM.refusals()[-1]['reason'] if SM.refusals() else '∅'}")

# ④-d 白名单**不许有幽灵名**：声明里的名字写错 ⇒ 真工具被 fail-closed 静默挡掉
#      （历史实测踩到：曾写文件名 ``story_phase``，注册名是 ``story_advance`` /
#       ``story_complete``；§3.4 合并后二者成为 ``story_flow`` —— 同一条漂移规则
#       继续适用；系统性守卫 = ``tool_policy.validate``，装配处跑一遍）
#      ⚠️ 比的是**全量**注册表（``tool_defs``）而不是公开给模型的 schemas ——
#         收窄掉的工具（terminal 等）仍然在注册表里，不该被当成幽灵名。
all_defs = registry.tool_defs()
all_names = {t["name"] for t in all_defs}
visible = {t["name"] for t in registry.get_schemas()}
show("④ 漂移检查（声明 ↔ 注册表 · 两个方向）", {
    "注册表全量": len(all_names), "其中公开给模型": len(visible),
    "幽灵名（声明有、注册表无）": sorted(TP.declared_not_registered(all_names)),
    "守卫 validate() 违规": TP.validate(all_defs),
    "调度类": sorted(SM.dispatch_tools()),
})
check("④ 声明与注册表**两个方向**都不漂移（幽灵名 0 条 + 守卫 validate 为空）",
      SM.allowlist_not_registered(all_names) == set()
      and SM.dispatch_tools() <= all_names
      and TP.validate(all_defs) == [])

# ④-e 执行类仍被拒（不执行）
guard = TMP / "must-not-run.marker"
exec_out = asyncio.run(registry.execute("terminal", {"command": f"touch {guard}"}))
check("④ 执行类（terminal）仍被拒，命令**真的没跑**",
      "⛔" in exec_out and not guard.exists())

# ④-f 建新 Story 结构性做不到
create_out = asyncio.run(registry.execute("story", {"action": "create", "title": "借机开的"}))
check("④ 建新 Story 结构性拿不到（白名单外）", "⛔" in create_out)


# ══════════════════════════════════════════════════════════════════════
rule("⑤ 超时可配：默认 300s，改配置即改判据")
# ══════════════════════════════════════════════════════════════════════

declared = DEFAULT_CONFIG["flow"]["summary_mode"].get("turn_timeout_seconds")
show("⑤ 默认值（单一真源 DEFAULT_CONFIG）", declared)
show("⑤ 现读生效值", SM.turn_timeout_seconds(HOST))
check("⑤ 默认 5 分钟且声明在单一真源里", declared == 300
      and SM.turn_timeout_seconds(HOST) == 300.0)

# ⚠️ 改**真源文件**：实例层是 ``$SHEPHERD_HOME/{defaults,shared}.yaml``，Profile 层是
#    ``$SHEPHERD_HOME/profiles/<agent>/profile.yaml``（见 ``config_loader`` 的层级）
#    —— **不是** ``config.yaml``（那是我第一版取证脚本写错的文件名，白写一轮）。
cfg_dir = TMP / "shepherd-home"
profile_cfg = cfg_dir / "profiles" / HOST / "profile.yaml"
profile_cfg.parent.mkdir(parents=True, exist_ok=True)
profile_cfg.write_text(
    "flow:\n  summary_mode:\n    turn_timeout_seconds: 1\n", encoding="utf-8",
)
shared_cfg = cfg_dir / "shared.yaml"
shared_cfg.write_text(
    "flow:\n  summary_mode:\n    turn_timeout_seconds: 3\n", encoding="utf-8",
)
overridden = SM.turn_timeout_seconds(HOST)
shared_only = SM.turn_timeout_seconds("someone-else")
show("⑤ 改配置后现读生效值", {
    "profile.yaml（HOST 覆盖层）": overridden,
    "shared.yaml（实例共享层，其它 agent）": shared_only,
})
SM.reset_turns()
SM.enter_turn(agent=HOST, wake=dict(WAKE), now=8000.0)
late = SM.sweep(now=8000.5)
early_ok = late == []
closed = SM.sweep(now=8002.0)
check("⑤ 阈值改成 1s ⇒ 判据跟着变（0.5s 不超时 / 2s 超时）",
      overridden == 1.0 and early_ok and [t.exit_reason for t in closed] == [SM.EXIT_TIMEOUT])
check("⑤ 实例共享层（shared.yaml）也生效 ⇒ 阈值确实是配置驱动（3s）",
      shared_only == 3.0)
profile_cfg.unlink()
shared_cfg.unlink()


# ══════════════════════════════════════════════════════════════════════
rule("⑥ 不回归：没有回合 ⇒ 工具集 / 执行面与改动前逐字相同")
# ══════════════════════════════════════════════════════════════════════

SM.reset_turns()
baseline = _build_registry().get_schemas()
plain_report = SM.on_inbound(agent=HOST, raw=_human_payload(), now=9000.0)
registry = _build_registry()
registry.set_policy(SM.policy_if_active(agent=HOST, wake=plain_report["policy_wake"]))
after = registry.get_schemas()
show("⑥ 工具集对比", {"baseline": len(baseline), "after": len(after),
                    "identical": baseline == after})
target = TMP / "ordinary.md"
out = asyncio.run(registry.execute("write_file", {"path": str(target), "content": "普通消息"}))
check("⑥ 无回合 ⇒ 工具集逐字相同", baseline == after and len(baseline) > 0)
check("⑥ 无回合 ⇒ 写盘照常成功（副作用证据）",
      target.exists() and "⛔" not in out)
check("⑥ 无回合 ⇒ 回合留痕为空（不产生任何状态）", SM.lifecycle() == [])


# ══════════════════════════════════════════════════════════════════════
rule("⑦ 可开关 / 可摘除：关总开关 ⇒ 不进回合；只关收窄 ⇒ 标记保留")
# ══════════════════════════════════════════════════════════════════════

import shepherd.config_loader as CL  # noqa: E402

SM.reset_turns()
_real_flag = CL.load_feature_flag
try:
    CL.load_feature_flag = lambda path, **kw: False if path == SM.CONFIG_FLAG else _real_flag(path, **kw)
    off = SM.on_inbound(agent=HOST, raw=_wake_payload(), now=10000.0)
finally:
    CL.load_feature_flag = _real_flag
show("⑦ 关总开关 ⇒ 入站判定", {"entered": off["entered"], "policy_wake": off["policy_wake"],
                            "exit_reason": off["exit_reason"]})
check("⑦ 关总开关 ⇒ 不进回合、不收窄",
      off["entered"] is False and off["policy_wake"] == {} and SM.lifecycle() == [])

SM.reset_turns()
try:
    CL.load_feature_flag = (
        lambda path, **kw: False if path == SM.NARROW_FLAG else _real_flag(path, **kw)
    )
    narrow_off = SM.on_inbound(agent=HOST, raw=_wake_payload(), now=11000.0)
    policy = SM.policy_if_active(agent=HOST, wake=narrow_off["policy_wake"])
finally:
    CL.load_feature_flag = _real_flag
show("⑦ 只关收窄 ⇒ 进回合但策略为 None",
     {"entered": narrow_off["entered"], "policy_is_none": policy is None})
check("⑦ 只关收窄 ⇒ 标记保留、策略为 None（回到现状）",
      narrow_off["entered"] is True and policy is None)


# ══════════════════════════════════════════════════════════════════════
print(f"\n{'═' * 72}")
passed = sum(1 for ok in _OK if ok)
failed = [lbl for lbl, ok in _RESULTS if not ok]
_known = [lbl for lbl in failed if lbl in _KNOWN_PREEXISTING]
_new = [lbl for lbl in failed if lbl not in _KNOWN_PREEXISTING]
print(f"结果 · RESULT: {passed}/{len(_OK)} 项通过"
      + ("  ✅ 全部通过" if not failed else "  ❌ 有未通过项"))
if _known:
    print(f"已知**先天**失败（基线树逐字同红 · 非本卡引入 · 恢复归属 docs/design/tool-system.md §5.2）"
          f" —— **这是登记，不是完成**：{len(_known)} 项")
    for _lbl in _known:
        print(f"  ⚠️ {_lbl}")
if _new:
    print(f"本卡引入 / 未归类的失败（必须处理）: {len(_new)} 项")
    for _lbl in _new:
        print(f"  🔴 {_lbl}")
print(f"临时目录（用完即弃）: {TMP}")
print("═" * 72)
sys.exit(0 if not failed else 1)
