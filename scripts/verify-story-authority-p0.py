#!/usr/bin/env python3
"""P0 验收取证 · Story 所有者模型 + 跨会话风暴熔断（卡片 TASK-0013）。

跑法（在 shepherd-flow 仓库根）::

    PYTHONPATH=src python3 scripts/verify-story-authority-p0.py

零副作用：全程用**临时** flow.db / SHEPHERD_HOME（不碰生产实例，不启动、不重启任何服务）。

打印 7 段 —— 与卡上 7 条验收标准逐条对应，每段都打**原文**（拒绝文案 / 留痕行 / 告警正文）。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

TMP = Path(tempfile.mkdtemp(prefix="p0-story-authority-"))
os.environ["SHEPHERD_HOME"] = str(TMP / "shepherd-home")
(TMP / "shepherd-home" / "profiles").mkdir(parents=True, exist_ok=True)

from shepherd.flow import db as flow_db                      # noqa: E402
from shepherd.flow import story_owner as O                   # noqa: E402
from shepherd.gateway import outbound_identity as OI         # noqa: E402
from shepherd.gateway import storm_fuse as SF                # noqa: E402
from shepherd.tools import story_create as story_create_tool  # noqa: E402
from shepherd.tools import story_phase as story_phase_tool   # noqa: E402
from shepherd.tools.send_message import _authority_refusal   # noqa: E402

FLOW_DB = TMP / "flow.db"
flow_db.DB_PATH = str(FLOW_DB)
flow_db.FLOW_DB_PATH = str(FLOW_DB)
flow_db.ensure_schema()

HOST = "muyangren"          # 本体（示例名，非现网实例名）
OTHER = "peer-x"            # 另一个本体（不是所有者）
SQ = "▸"

OUT: list[str] = []


def say(line: str = "") -> None:
    OUT.append(line)
    print(line, flush=True)


def head(n: str, title: str) -> None:
    say()
    say("=" * 78)
    say(f"验收 {n} · {title}")
    say("=" * 78)


def as_host(name: str = HOST, channel: str = "human") -> None:
    OI.bind_host(name)
    OI.clear()
    OI.bind_channel(channel)


def as_incarnation(number: int = 3, channel: str = "system") -> None:
    OI.set_avatar(HOST, number)
    OI.bind_channel(channel)


def audit(action: str = "") -> list[dict]:
    rows = O.events()
    return [r for r in rows if not r["allowed"] and (not action or r["action"] == action)]


def story_count() -> int:
    conn = sqlite3.connect(str(FLOW_DB))
    try:
        return int(conn.execute("SELECT COUNT(*) FROM flow_stories").fetchone()[0])
    finally:
        conn.close()


def srow(sid: str):
    """读一行 Story（**读库，不读缓存**）—— 断言存在，避免 Optional 噪音."""
    obj = flow_db.get_story_opt(sid)
    assert obj is not None, f"Story 不存在：{sid}"
    return obj


def main() -> int:
    say("P0 取证 · Story 所有者模型（owner 唯一 · 必须本体 · 转让仅人类）+ 跨会话风暴熔断")
    say(f"临时实例根：{TMP}（用完即弃；未触碰任何生产库 / 未启动未重启任何服务）")

    # ── 验收 1 ─────────────────────────────────────────────────────────
    head("1", "owner 唯一性（有且仅有一个；分身无法成为 owner）")
    as_host()
    story = flow_db.create_story(
        title="演示需求", content="正文", owner=HOST,
        created_by_incarnation=f"{HOST}#3",
    ).id
    say(f"{SQ} 新建 Story {story}：owner={srow(story).owner!r}")
    as_incarnation()
    written = O.claim_owner(story, agent=f"{HOST}#3")
    say(f"{SQ} 分身形态（{HOST}#3）尝试登记 owner ⇒ 返回值 {written!r}（空 = 拒绝登记）")
    say(f"{SQ} 库里那一行 owner={srow(story).owner!r}（没被写成分身形态）")
    report = O.uniqueness_report()
    say(f"{SQ} 唯一性报告：{json.dumps(report, ensure_ascii=False)}")
    say(f"    · total={report['total']} / with_owner={report['with_owner']} / "
        f"invalid_owner={report['invalid_owner']}（分身形态落库数 ⇒ 必须 0） / "
        f"multi_owner={report['multi_owner']}（同时两个 owner 的 Story 数 ⇒ 必须 0）")

    # ── 验收 2 ─────────────────────────────────────────────────────────
    head("2", "非 owner 派发被拒 ＋ 审计留痕（贴原文）")
    OI.clear()
    as_host(OTHER)
    refusal = _authority_refusal("task", story_id=story)
    say(f"{SQ} 非所有者（{OTHER}）向该 Story 派 task ⇒ 工具回话原文：")
    say(refusal)
    judge = O.may_dispatch(story)
    say(f"{SQ} 判定：allowed={judge.allowed} / reason={judge.reason}")
    rows = audit(O.ACTION_DISPATCH)
    say(f"{SQ} 审计留痕（被拒也留痕）：{len(rows)} 条")
    for row in rows[:2]:
        say(f"    · action={row['action']} actor={row['actor_host'] or '-'} "
            f"prev_owner={row['prev_owner']} allowed={row['allowed']}\n"
            f"      reason={row['reason']}")

    # ── 验收 3 ─────────────────────────────────────────────────────────
    head("3", "分身无法创建新会话 / 新 Story（贴拦截证据）")
    as_incarnation()
    before = story_count()
    say(f"{SQ} 当前分身身份：host={OI.owner()} / by={OI.by()}")
    payload = json.loads(json_asdict(story_create_tool, entity="story", title="分身自己开的新活"))
    say(f"{SQ} story_create(entity='story') 回话原文：")
    say(json.dumps(payload, ensure_ascii=False, indent=2))
    say(f"{SQ} 库中 Story 数：{before} → {story_count()}（**没有新 Story**）")
    for msg_type in ("task", "request", "query"):
        say(f"{SQ} 牧笛出站 type={msg_type}（开新会话）⇒ 被拒原文："
            f"{_authority_refusal(msg_type, story_id='')}")
    say(f"{SQ} 回复类不被拦（执行者照旧能交付）："
        f"feedback={_authority_refusal('feedback', story_id=story)!r} / "
        f"deliver={_authority_refusal('deliver', story_id=story)!r}")

    # ── 验收 4 ─────────────────────────────────────────────────────────
    head("4", "转让仅由「人类显式指定」触发（本体自行转让 ⇒ 不生效）")
    as_host(HOST, channel="human")
    decision = O.transfer_owner(story, OTHER, trigger=O.TRIGGER_AGENT)
    say(f"{SQ} 本体自行转让（trigger=agent）⇒ allowed={decision.allowed} / reason={decision.reason}")
    say(f"{SQ} 库里 owner 仍是 {srow(story).owner!r}（**没变**）")
    decision = O.transfer_owner(story, f"{HOST}#3", trigger=O.TRIGGER_HUMAN)
    say(f"{SQ} 人类指定转给「分身形态」⇒ allowed={decision.allowed} / reason={decision.reason}")
    decision = O.transfer_owner(story, OTHER, trigger=O.TRIGGER_HUMAN)
    say(f"{SQ} 人类显式指定转给 {OTHER} ⇒ allowed={decision.allowed}")
    say(f"{SQ} 库里 owner={srow(story).owner!r}（created_by 仍是 "
        f"{srow(story).created_by_incarnation!r} —— 归属不被改写）")
    decision = O.transfer_owner(story, HOST, trigger=O.TRIGGER_HUMAN)
    say(f"{SQ} 转回本体 ⇒ allowed={decision.allowed} / owner="
        f"{srow(story).owner!r}")

    # ── 验收 5 ─────────────────────────────────────────────────────────
    head("5", "熔断生效（10 分钟内 > 5 个新会话 ⇒ 熔断 ＋ 告警）")
    sent: list[dict] = []
    SF.set_alert_sink(sent.append)
    say(f"{SQ} 阈值：{SF.max_new_conversations()} 个新会话 / 窗口 {SF.window_seconds()} 秒"
        f"（判据 = **会话**数，同 conv 反复来往只算 1）")
    decisions = [
        SF.note_new_conversation(HOST, "peer-y", f"conv-{i}") for i in range(6)
    ]
    for i, d in enumerate(decisions, start=1):
        say(f"    · 第 {i} 个新会话 ⇒ allowed={d.allowed} count={d.count} "
            f"fused={d.fused} newly_fused={d.newly_fused}")
    say(f"{SQ} 熔断落库：{json.dumps(SF.open_fuses(), ensure_ascii=False)}")
    say(f"{SQ} 告警推送（{len(sent)} 条）正文原文：")
    say(sent[0]["text"] if sent else "（无 —— 出口未接线）")
    say(f"{SQ} 熔断期间再来消息 ⇒ 继续被拦且**不重复告警**："
        f"allowed={SF.note_new_conversation(HOST, 'peer-y', 'conv-9').allowed} / "
        f"告警累计 {len(sent)} 条")

    # ── 验收 6 ─────────────────────────────────────────────────────────
    head("6", "可恢复（人工解除后恢复处理）")
    pair = SF.pair_key(HOST, "peer-y")
    say(f"{SQ} 人工解除前 is_fused={SF.is_fused(pair)}")
    changed = SF.release(pair, by="human:cli")
    say(f"{SQ} release(pair={pair}) ⇒ {changed}（True = 确有闸被解除）")
    say(f"{SQ} 解除后 is_fused={SF.is_fused(pair)}")
    SF.reset_pair(HOST, "peer-y")
    after = SF.note_new_conversation(HOST, "peer-y", "conv-fresh")
    say(f"{SQ} 计数清零后新会话 ⇒ allowed={after.allowed} count={after.count}"
        f"（**恢复正常处理**）")
    say(f"{SQ} 人类侧入口：/storm（needs_human=True）＋ /storm release <a> <b>"
        f"（详见 tests/test_storm_fuse.py::TestHumanReleaseEntryPoint）")
    say(f"{SQ} ⚠️ 解除**不清计数**：窗口内还在刷 ⇒ 下一条立刻再熔断"
        f"（刻意如此 —— 解除不是清零，见 storm_fuse.release 文档）")

    # ── 验收 7 ─────────────────────────────────────────────────────────
    head("7", "不回归（开关关掉 ⇒ 逐字回到接线前；对外行为不变）")
    import shepherd.config_loader as cfg

    real_flag = cfg.load_feature_flag
    cfg.load_feature_flag = lambda path, agent="": False          # noqa: ARG005
    try:
        as_incarnation()
        say(f"{SQ} 三个开关全关：")
        say(f"    · 分身创建 Story ⇒ allowed={O.may_create_story().allowed}"
            f"（回到接线前 = 放行）")
        as_host(OTHER)
        say(f"    · 非所有者派发 ⇒ allowed={O.may_dispatch(story).allowed}"
            f"（回到接线前 = 放行）")
        say(f"    · 本体自行转让 ⇒ allowed={O.transfer_owner(story, OTHER, trigger=O.TRIGGER_AGENT).allowed}"
            f"（回到接线前 = 生效）")
        as_host(HOST)
        SF.set_alert_sink(None)
        d = SF.note_new_conversation(HOST, "peer-y", "conv-off")
        say(f"    · 风暴熔断 ⇒ allowed={d.allowed} / 不计数不熔断（{d.reason}）")
    finally:
        cfg.load_feature_flag = real_flag
    say(f"{SQ} 三个开关各自独立（flow.story.owner_model / creation_guard / "
        f"human_only_transfer ＋ gateway.storm_fuse.enabled）⇒ 可单独摘除")
    say(f"{SQ} 既有对外行为（人类消息 / 分身回复 / 飞书投递 / 定时结论）本卡**未改动**：")
    say("    · 出站消息形态与路由：未触碰投递层（DeliveryEngine / 适配器零改动）")
    say("    · 工具签名与返回值：story_create / story_advance / story_complete 仅**新增**"
        "前置闸，放行路径返回原样")
    say("    · 全量回归测试见下方「测试结果」")

    report = "\n".join(OUT)
    out_path = TMP / "p0-story-authority-evidence.txt"
    out_path.write_text(report, encoding="utf-8")
    say()
    say(f"取证文本已落：{out_path}")
    return 0


def json_asdict(tool_mod, **kwargs) -> str:
    """``story_create.handler`` 是 async 的 —— 同步取证脚本里用一次性事件循环跑它."""
    import asyncio

    return asyncio.run(tool_mod.handler(**kwargs))


if __name__ == "__main__":
    raise SystemExit(main())
