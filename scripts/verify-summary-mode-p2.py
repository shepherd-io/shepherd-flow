#!/usr/bin/env python3
"""P2 验收取证 · 汇总模式 + 工具集收窄（docs/design/story-authority.md §6.2）.

跑法（在 shepherd-flow 仓库根）::

    PYTHONPATH=src python3 scripts/verify-summary-mode-p2.py

零副作用：全程用**临时** SHEPHERD_HOME / audit.db / 工作目录（不碰生产实例，
不启动、不重启任何服务，不发任何消息，不用 git）。

打印 5 段 —— 与卡上 5 条验收标准逐条对应，每段都打**原文**（注入段全文 /
拒绝文案 / 审计行 / 磁盘副作用 / 工具调用清单）。有任何一项不成立 ⇒ 退出码 1。
"""

from __future__ import annotations

import ast
import asyncio
import copy
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

TMP = Path(tempfile.mkdtemp(prefix="p2-summary-mode-"))
os.environ["SHEPHERD_HOME"] = str(TMP / "shepherd-home")
os.environ["SHEPHERD_AUDIT_DB_PATH"] = str(TMP / "audit.db")
os.environ["SHEPHERD_WORKSPACE"] = str(TMP / "workspace")
(TMP / "shepherd-home" / "profiles").mkdir(parents=True, exist_ok=True)
(TMP / "workspace").mkdir(parents=True, exist_ok=True)

from shepherd.core.loop import _build_registry, agent_loop  # noqa: E402
from shepherd.flow import summary_mode as SM  # noqa: E402
from shepherd.locales import LocaleManager  # noqa: E402
from shepherd.security.audit import create_audit_logger  # noqa: E402

RUN_FEISHU = REPO / "src/shepherd/gateway/run_feishu.py"
RUN_FEISHU_SRC = RUN_FEISHU.read_text(encoding="utf-8")
RUN_FEISHU_TREE = ast.parse(RUN_FEISHU_SRC)

WAKE = {
    "source": SM.WAKE_SOURCE_HANDOFF,
    "id": 7,
    "by": "peer-a#2",
    "anchor_kind": "story_id",
    "anchor": "s-demo",
}

_OK: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    _OK.append(bool(ok))
    mark = "✅" if ok else "❌"
    print(f"  {mark} {label}" + (f" — {detail}" if detail else ""))


def rule(title: str) -> None:
    print(f"\n{'═' * 72}\n{title}\n{'═' * 72}")


def _summary_synth(record: dict) -> dict:
    """真入站构造器：分身结论回注 ⇒ 带唤醒标记的飞书形态载荷。"""
    member = next(
        n for n in RUN_FEISHU_TREE.body
        if isinstance(n, ast.FunctionDef) and n.name == "_synthetic_handoff_event"
    )
    ns: dict = {
        "json": json,
        "PROFILE": "",
        "print": print,
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[member], type_ignores=[])),
                 str(RUN_FEISHU), "exec"), ns)
    return ns["_synthetic_handoff_event"]("user-demo", "chat-demo", "分身结论正文", record)


def _summary_marker(wake: dict) -> str:
    """真注入段构造器（文案链与现网同一条：``inject.summary_mode``）。"""

    class _Reporter:
        locales = LocaleManager("zh")

    member = next(
        n for n in RUN_FEISHU_TREE.body
        if isinstance(n, ast.FunctionDef) and n.name == "_build_summary_mode_injection"
    )
    fallback = next(
        ast.literal_eval(n.value)
        for n in RUN_FEISHU_TREE.body
        if isinstance(n, ast.Assign)
        and any(getattr(t, "id", "") == "_SUMMARY_MODE_FALLBACK" for t in n.targets)
    )
    ns = {
        "json": json,
        "print": print,
        "reporter": _Reporter(),
        "_SUMMARY_MODE_FALLBACK": fallback,
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[member], type_ignores=[])),
                 str(RUN_FEISHU), "exec"), ns)
    return ns["_build_summary_mode_injection"](wake)


# ── ① 汇总模式标记（软约束 · 注入原文）──────────────────────────────────
def sec1() -> None:
    rule("① 汇总模式标记 —— 唤醒本体的入站带框架标记，且注入段明确告知「只总结不执行」")
    event = _summary_synth(
        {"id": 7, "by": "peer-a#2", "story_id": "s-demo", "message_id": "m-1"}
    )
    mark = SM.wake_from_payload(event)
    print(f"  载荷标记 · payload mark: {json.dumps(mark, ensure_ascii=False)}")
    check("回注入站写出唤醒标记（写点在框架侧，模型改不了）", mark == WAKE)
    restored = json.loads(json.dumps(event, ensure_ascii=False))
    check("标记穿过平台适配层的 JSON 往返后仍在", SM.wake_from_payload(restored) == WAKE)

    text = _summary_marker(mark)
    print("\n  注入段原文 · injection verbatim:\n  " + text.replace("\n", "\n  "))
    check("注入段带唤醒事实（署名 / 锚点）", "peer-a#2" in text and "story_id:s-demo" in text)
    check("注入段明说「只总结、不执行」", "只总结" in text and "不执行" in text)
    check(
        "普通入站不带标记（不是汇总模式）",
        SM.wake_from_payload({}) == {} and SM.wake_from_payload({"event": {}}) == {},
    )


# ── ② 工具集收窄（硬约束）──────────────────────────────────────────────
def sec2():
    rule("② 工具集收窄 —— 拿不到 write_file / terminal / 执行类；调度类**放行但过调用级约束**")
    # ⚠️ 契约变更（P2.5 修订 A · 设计 §L2 原文「✅ 允「调度类」」）：``send_message``
    #    与 Story 推进类**不再一并禁掉** —— 它们改成「放行 + 必须绑定已有的、自己拥有的
    #    Story」（调用级，见 :func:`summary_mode.dispatch_binding`）。断言因此分两段：
    #    执行类**看不见**，调度类**看得见**。
    registry = _build_registry()
    before = [t["name"] for t in registry.get_schemas()]
    registry.set_policy(SM.policy_for(wake=dict(WAKE)))
    after = [t["name"] for t in registry.get_schemas()]

    print(f"  收窄前 · before ({len(before)}): {', '.join(before)}")
    print(f"  收窄后 · after  ({len(after)}): {', '.join(after)}")
    print(f"  被收窄 · narrowed away: {', '.join(sorted(set(before) - set(after)))}")

    must_vanish = [
        "write_file", "terminal", "patch", "todo", "cron",
        "project_create", "story", "story_flow",
    ]
    for name in must_vanish:
        if name in before:
            check(f"模型看不见 `{name}`", name not in after)
    for name in sorted(SM.DISPATCH_TOOLS):
        if name in before:
            check(f"调度类是**本体的活** ⇒ 看得见 `{name}`", name in after)
    check("读类仍在（本体还得能读）", "read_file" in after and "search_files" in after)
    check("汇报类仍在（收敛结论要落得下）", "write_signal" in after)
    check(
        "白名单 fail-closed：没被显式分类的新工具默认进不来",
        SM.allowed("some_future_tool") is False,
    )
    return registry


# ── ③ 尝试执行被拒 + 留痕 ─────────────────────────────────────────────
async def sec3() -> None:
    rule("③ 尝试执行被拒 —— 硬调也执行不了，且**当场留痕**（文案 / 审计 / 记录 / 环形）")
    audit = create_audit_logger()
    registry = _build_registry()
    registry.set_audit_logger(audit)
    registry.set_policy(SM.policy_for(wake=dict(WAKE)))

    target = TMP / "抢活.md"
    marker = TMP / "ran.marker"

    out = await registry.execute("write_file", {"path": str(target), "content": "本体自己写"})
    print("\n  拒绝文案原文 · refusal verbatim:\n  " + out.replace("\n", "\n  "))

    check("write_file 被拒（文案带 ⛔ + 归因 + 本轮可用清单）", "⛔" in out)
    check("磁盘副作用为零（文件没被创建）", not target.exists())

    await registry.execute("terminal", {"command": f"touch {marker}"})
    check("terminal 被拒且命令**真的没跑**", not marker.exists())

    await registry.execute("story", {"action": "create", "title": "抢活建的 Story"})
    records = registry.get_tool_call_records()
    print("\n  工具调用记录 · ToolCallRecord:")
    for r in records:
        print(f"    - {r.tool_name}: success={r.success} · {r.error}")
    check("每条被拒调用都落 ToolCallRecord（success=False）", len(records) >= 3 and all(not r.success for r in records))

    trail = SM.refusals()
    print("\n  进程内收窄环 · narrowing trail:")
    for row in trail:
        print(f"    - tool={row['tool']} category={row['category']} by={row['wake'].get('by')}")
    check("收窄环记录了每一次被拒（可取证）", len(trail) >= 3)

    db_path = os.environ["SHEPHERD_AUDIT_DB_PATH"]
    rows: list[tuple] = []
    try:
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute(
                "SELECT tool_name, approved, approved_by, risk_level, error_msg "
                "FROM tool_audit ORDER BY id DESC LIMIT 5"
            ).fetchall()
    except Exception as exc:  # pragma: no cover - 取证失败不掩盖拒绝本身
        print(f"  ⚠️ 审计读取失败: {exc}")
    print("\n  审计行 · audit.db tool_audit (name, approved, by, risk, error):")
    for row in rows:
        print(f"    - {row}")
    check(
        "审计里有 approved=0 / by=summary_mode 的拒绝行",
        any(r[1] == 0 and r[2] == "summary_mode" for r in rows),
    )


# ── ④ 正常模式不受影响（逐字相同）────────────────────────────────────
async def sec4() -> None:
    rule("④ 正常模式不受影响 —— 非汇总模式下工具集与现状**逐字相同**")
    baseline = _build_registry().get_schemas()
    registry = _build_registry()
    registry.set_policy(None)
    check("无策略 ⇒ schemas 与基线**完全相等**（含描述 / 入参 schema）", registry.get_schemas() == baseline)
    check("无策略 ⇒ 每个工具都被放行", all(registry.allows(t["name"]) for t in baseline))

    registry.set_policy(SM.policy_for(wake=dict(WAKE)))
    check("置位后确实收窄（对照成立）", registry.get_schemas() != baseline)
    registry.set_policy(None)
    check("清零后回到基线（不串味到下一次 run）", registry.get_schemas() == baseline)

    target = TMP / "正常模式写入.md"
    await registry.execute("write_file", {"path": str(target), "content": "正常写"})
    check("无策略时 write_file 照常执行（真落盘）", target.exists())


# ── ⑤ 唤醒后只汇报（真 agent_loop · 贴工具调用清单）──────────────────
class _CapturingLLM:
    def __init__(self, responses: list[dict]) -> None:
        self._responses = responses
        self.snapshots: list[list[dict]] = []
        self.kwargs: list[dict] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, **kwargs):
        self.snapshots.append(copy.deepcopy(messages))
        self.kwargs.append(dict(kwargs))
        return self._responses[min(len(self.snapshots) - 1, len(self._responses) - 1)]


def _tool_calls(calls: list[tuple[str, dict]]) -> dict:
    return {
        "content": "",
        "tool_calls": [
            {"id": f"t{i}", "name": n, "input": p} for i, (n, p) in enumerate(calls)
        ],
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }


def _text(text: str) -> dict:
    return {"content": text, "tool_calls": [], "usage": {"input_tokens": 10, "output_tokens": 3}}


async def _drive(responses: list[dict], registry, summary_wake):
    llm = _CapturingLLM(responses)
    config = {"model": "test-model", "base_url": "http://localhost", "max_turns": 4}
    with patch("shepherd.core.loop.LLM") as cls:
        cls.from_merged_config.return_value = llm.mock
        result = await agent_loop(
            "分身结论回注", config, registry=registry, summary_wake=summary_wake,
        )
    return result, llm


async def sec5() -> None:
    rule("⑤ 唤醒后只汇报 —— 造一次分身回注 ⇒ 本体只汇报、未执行（贴工具调用清单）")
    target = TMP / "抢活二连.md"
    marker = TMP / "ran2.marker"
    responses = [
        _tool_calls([
            ("write_file", {"path": str(target), "content": "本体自己写"}),
            ("terminal", {"command": f"touch {marker}"}),
            ("story", {"action": "create", "title": "本体自己建"}),
        ]),
        _text("已收敛：分身结论已收到，下一步建议派分身继续。"),
    ]
    SM.clear_refusals()
    registry = _build_registry()
    result, llm = await _drive(responses, registry, dict(WAKE))

    offered = sorted(t.get("name") for t in (llm.kwargs[0].get("tools") or []))
    print(f"  模型被给到的工具 · tools offered: {', '.join(offered)}")
    print(f"  本体的最终输出 · final response: {result}")

    attempted = [r.tool_name for r in registry.get_tool_call_records()]
    print(f"  工具调用清单 · tool calls attempted: {', '.join(attempted)}")
    print("  逐条结局 · outcomes:")
    for r in registry.get_tool_call_records():
        print(f"    - {r.tool_name}: success={r.success}")

    check("本体只输出汇报（未下场执行）", "已收敛" in result)
    check("抢活三连（写盘 / 终端 / 建 Story）**一次都没执行**", not target.exists() and not marker.exists())
    check("工具调用清单全是「被拒」", bool(attempted) and all(not r.success for r in registry.get_tool_call_records()))
    check("模型压根没被给到那些工具", not any(n in offered for n in ("write_file", "terminal", "story", "story_flow")))
    check("读 / 汇报类工具仍在", "read_file" in offered and "write_signal" in offered)

    seen = [
        str(b.get("content", ""))
        for m in llm.snapshots[-1]
        if isinstance(m.get("content"), list)
        for b in m["content"]
        if isinstance(b, dict) and b.get("type") == "tool_result"
    ]
    check("被拒事实当轮回到模型（它据此改道，而不是反复重试）", any("⛔" in s for s in seen))

    # 对照：同一条工具调用，没有唤醒载荷 ⇒ 照常执行
    control_target = TMP / "正常模式.md"
    SM.clear_refusals()
    registry2 = _build_registry()
    result2, llm2 = await _drive(
        [_tool_calls([("write_file", {"path": str(control_target), "content": "正常写"})]),
         _text("已写入。")],
        registry2,
        None,
    )
    print(f"\n  对照组（无唤醒载荷）· control: {result2}")
    check("对照组照常执行（差异只来自模式，不是把工具打死）", control_target.exists())


async def main() -> int:
    print(f"临时环境 · tmp env: {TMP}")
    sec1()
    sec2()
    await sec3()
    await sec4()
    await sec5()
    passed, total = sum(_OK), len(_OK)
    rule(f"结论 · verdict: {passed}/{total} 项成立")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
