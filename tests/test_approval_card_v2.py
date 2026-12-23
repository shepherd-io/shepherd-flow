"""审批卡 v2 · 目标落全长 + 四段式正文 · Full-length target & four-section body.

为什么 · Why：

    审批人要回答的只有三件事 —— **做什么**、**为什么**、**具体做什么**。
    旧卡把 ``code.modify`` 这类**枚举当标题**、把 ``**category**`` / ``**mode**`` /
    ``**target_class**`` 这类**内部枚举当正文**，而真正要看的目标却在写入侧就被
    ``target[:120]`` 截掉了 —— 长命令的**尾部参数**（往往才是危险的那一段）根本
    到不了人眼前，等于让人盲批。

本文件把该卡的验收标准机检化 · Acceptance:

1. **写入侧不截断** —— ``>120`` 字符的命令，审批行 ``target`` 与卡片正文都能看到
   尾部标记（截断只允许发生在展示层，且必须**明说**）；
2. **正文顺序固定** —— 原因在目标之前（正文第一段）；
3. **内部枚举只在灰色脚注** —— 主正文不出现 ``**category**`` / ``**mode**`` /
   ``**operator_role**`` / ``**target_class**``，脚注里都能查到；
4. ``code.*`` 动作保留**参数预览代码块**（不压成一句话）；
5. 标题走**人话标签**，未登记的 action 回退原文（不编造、不吞掉动作名）；
6. ``story.delete`` / ``story.complete`` 的**专用渲染不动**（不回归）。

被测 · Under test:
- ``security/self_guard.py``：``request_code_modify_approval`` 的 ``target`` 落全长
- ``approval/adapters.py``：``_generic_body`` / ``_generic_intent`` 四段式
- ``gateway/feishu_card.py``：意图 ⇒ 卡片（正文逐字落到 markdown 元素）
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shepherd.approval.adapters import (  # noqa: E402
    TARGET_BODY_MAX,
    FeishuApprovalAdapter,
    build_approval_body,
    build_approval_intent,
)
from shepherd.approval.engine import ApprovalEngine, ApprovalRequest  # noqa: E402
from shepherd.gateway import feishu_card  # noqa: E402
from shepherd.locales import LocaleManager  # noqa: E402
from shepherd.security import self_guard as sg  # noqa: E402

REASON = "框架源码改动要走平台管理员审批"
COMMAND = "python -m pytest tests/ -k approval"
FOOTNOTE_OPEN = "<font color='grey'>"


def _t(key, **kwargs):
    return LocaleManager("zh").t(key, **kwargs)


def _req(
    action: str = "code.modify",
    *,
    rid: str = "apv-v2",
    target: str = COMMAND,
    risk: str = "P1",
    context: dict | None = None,
    requester: str = "agent:agent-0001",
) -> ApprovalRequest:
    return ApprovalRequest(
        id=rid,
        action=action,
        target=target,
        risk_level=risk,
        requester=requester,
        chat_id="oc_TEST_CHAT",
        context=json.dumps(context or {}, ensure_ascii=False),
        created_at="2026-12-12 10:00:00",
    )


def _code_ctx(**overrides) -> dict:
    """一次 code.modify 审批的典型上下文（全部是内部枚举）."""
    ctx = {
        "tool": "terminal",
        "category": "self_modify",
        "mode": "production",
        "operator": "agent-a",
        "operator_role": "platform-admin",
        "target_class": "framework",
        "reason": REASON,
    }
    ctx.update(overrides)
    return ctx


def _split_footnote(body_main: str) -> tuple[str, str]:
    """把主体拆成（脚注之外的正文, 灰色脚注）—— 脚注是主体的最后一行."""
    lines = body_main.rstrip().splitlines()
    assert lines and lines[-1].startswith(FOOTNOTE_OPEN), f"末行应是灰色脚注: {lines[-1]!r}"
    assert lines[-1].endswith("</font>")
    return "\n".join(lines[:-1]), lines[-1]


# ══════════════════════════════════════════════════════════════════════
# ① 写入侧不截断 · The write path keeps the full target
# ══════════════════════════════════════════════════════════════════════

#: 尾部标记 —— 只在**命令末尾**出现，用来证明「截断真的没发生」
TAIL_MARK = "TAIL_MARKER_END"
LONG_COMMAND = "python -m pytest " + ("tests/very/long/path " * 10) + "--flag " + TAIL_MARK


def _guard_result() -> sg.GuardResult:
    """一个「框架源码修改」判据结果（触发 code.modify 审批的形态）."""
    return sg.GuardResult(
        blocked=True,
        category="self_modify",
        decision="approval",
        reason="target path hits protected dir: src",
        matched="src/shepherd/x.py",
        mode=sg._MODE_PRODUCTION,
        operator="agent-a",
        operator_role="platform-admin",
        target_class="framework",
    )


class _AutoApprove:
    """假适配器：记下审批请求并**立即批准**（审批链走完但不等人）."""

    def __init__(self, engine: ApprovalEngine):
        self.engine = engine
        self.seen: list[ApprovalRequest] = []

    async def send_approval_request(self, chat_id: str, req: ApprovalRequest) -> bool:
        self.seen.append(req)
        await self.engine.resolve(req.id, "approve", decided_by="ou_TEST_HUMAN")
        return True

    async def send_approval_resolved(self, chat_id: str, req: ApprovalRequest) -> None:
        return None


@pytest.fixture()
def _restore_self_guard():
    """用例后恢复 self_guard 的审批依赖与会话上下文（模块级全局）."""
    saved = (sg._engine, sg._adapter)
    yield
    sg._engine, sg._adapter = saved
    sg.set_session("", "")


def test_long_command_target_keeps_its_tail_in_record_and_card(
    tmp_path, _restore_self_guard
):
    """⭐ 验收 A：>120 字符的命令 —— 审批行与卡片正文都必须看到**尾部标记**."""
    assert len(LONG_COMMAND) > 120, "本用例的意义就是「超过旧上限」"

    engine = ApprovalEngine(db_path=str(tmp_path / "approval.db"))
    adapter = _AutoApprove(engine)
    sg.set_approval_deps(engine, adapter)
    sg.set_session("oc_TEST_CHAT", "agent-a")

    approved = asyncio.run(
        sg.request_code_modify_approval("terminal", LONG_COMMAND, _guard_result())
    )
    assert approved is True, "自动批准后应放行（证明审批链真的走通了）"

    req = adapter.seen[0]
    assert req.target == f"terminal: {LONG_COMMAND}", "审批行 target 落全长，不截断"

    stored = engine.get(req.id)
    assert stored is not None
    assert stored.target.endswith(TAIL_MARK), "落库的目标必须带尾部标记"

    main, _sentence = build_approval_body(stored, "zh")
    assert TAIL_MARK in main, "卡片正文必须能看到目标尾部（不允许静默截断）"

    card = feishu_card.render_rich(build_approval_intent(stored, "zh"))
    assert TAIL_MARK in card["elements"][0]["content"]

    # 标题只给摘要（一行放得下），尾部标记不该挤进标题
    assert TAIL_MARK not in build_approval_intent(stored, "zh").title


def test_overlong_target_is_truncated_only_with_a_pointer_to_the_record():
    """展示层上限之外才截断，且**明说**「完整内容见审批单」—— 不静默丢内容."""
    marker = "DROPPED_TAIL_MARK"
    target = "terminal: " + ("x" * TARGET_BODY_MAX) + marker
    req = _req(target=target, context=_code_ctx())

    main, _sentence = build_approval_body(req, "zh")

    assert _t("approval.target_truncated", id=req.id) in main
    assert target[:TARGET_BODY_MAX] in main, "上限内的目标原样保留"
    assert marker not in main, "上限之外的内容交给审批单，不塞进正文"


# ══════════════════════════════════════════════════════════════════════
# ② 四段式正文 · Four-section body
# ══════════════════════════════════════════════════════════════════════

def test_reason_is_the_first_block_before_the_target():
    """顺序固定：原因（正文第一段）在命令块之前 —— 审批人先看「为什么找我」.

    #371 契约变更：guard 判据（``category=self_modify`` + ``target_class``）的
    原因走确定性模板短句，不再把机器串端到人眼前（审计串仍在审批行里）。
    """
    req = _req(context=_code_ctx())
    main, _sentence = build_approval_body(req, "zh")

    assert main.startswith(_t("approval.why_label")), "原因必须是正文第一段"
    assert _t("approval.reason_templates.framework_edit") in main
    assert main.index(_t("approval.why_label")) < main.index(_t("approval.params_label"))
    assert main.index(_t("approval.params_label")) < main.index(COMMAND)
    assert REASON not in main, "机器串不进卡片（保留在审批行 context.reason）"


def test_missing_reason_is_stated_explicitly():
    """没有 reason ⇒ 明写「未提供」+ 不静默省略（不是留着空白让人猜）."""
    main, _sentence = build_approval_body(_req(context={"tool": "terminal"}), "zh")
    assert _t("approval.no_reason") in main


def test_internal_enums_only_in_the_grey_footnote():
    """主正文不出现内部枚举字段；脚注（灰色小字）里都能查到."""
    req = _req(context=_code_ctx())
    main, _sentence = build_approval_body(req, "zh")
    prose, footnote = _split_footnote(main)

    for key in ("category", "mode", "operator_role", "target_class"):
        assert f"**{key}**" not in main, f"正文不得把 {key} 当字段渲染"
        assert f"{key}:" not in prose, f"{key} 只许留在脚注"
        assert f"{key}:" in footnote, f"脚注要保留 {key}（排障可查）"

    # 发起方/时间也降到脚注，正文不再占位
    assert "requester:" in footnote
    assert req.requester in footnote
    assert req.requester not in prose
    assert "created:" in footnote


def test_reason_is_not_repeated_in_the_footnote():
    """展示的原因只在正文出现一次 —— 脚注不重复（同一句话不要出现两遍）."""
    main, _sentence = build_approval_body(_req(context=_code_ctx()), "zh")
    _prose, footnote = _split_footnote(main)

    assert "reason:" not in footnote
    assert main.count(_t("approval.reason_templates.framework_edit")) == 1


def test_p0_keeps_one_short_warning_and_p1_does_not_repeat_risk():
    """风险：P0 正文留一行短警示；P1/P2 不在正文重复（头部已有配色/等级）."""
    p0_main, _ = build_approval_body(_req(risk="P0", context=_code_ctx()), "zh")
    assert _t("approval.risk_p0") in p0_main

    p1_main, _ = build_approval_body(_req(risk="P1", context=_code_ctx()), "zh")
    assert _t("approval.risk_p1") not in p1_main
    assert _t("approval.risk_p0") not in p1_main


def test_code_action_keeps_one_full_command_block():
    """``code.*`` 只渲染一个命令块：完整命令落代码块（不再 200 字符 / 3 行截断）.

    #371 契约变更：旧版同时渲染「目标」与「参数预览」两块（同一命令两遍），
    且预览被截到 3 行 / 200 字符；现在只保留一个命令块、命令落全长。
    """
    five_lines = "\n".join(f"line-{i}" for i in range(1, 6))
    command = f"terminal: echo hi\n{five_lines}"
    req = _req(target=command, context=_code_ctx())

    main, _sentence = build_approval_body(req, "zh")

    assert main.count("```") == 2, "命令只渲染一个代码块"
    assert _t("approval.target_label") not in main, "code.* 不再重复渲染目标块"
    preview = main.split("```")[1].strip()
    assert preview == command, "命令块展示完整命令（不截行/不截字符）"
    assert main.count(command) == 1, "同一命令只出现一次"


def test_non_code_action_has_no_preview_block():
    """非代码类动作不塞预览代码块（目标本身就不是命令）."""
    req = _req(action="project.delete", target="project: 管理型项目", context={"reason": "清理"})
    main, _sentence = build_approval_body(req, "zh")
    assert "```" not in main


# ══════════════════════════════════════════════════════════════════════
# ③ 标题 · Human-readable title（动作 · 对象）
# ══════════════════════════════════════════════════════════════════════

def test_known_action_uses_a_human_label_in_the_title():
    form = build_approval_intent(
        _req(target=f"terminal: {COMMAND}", context=_code_ctx()), "zh"
    )
    assert _t("approval.generic_title", action=_t("approval.action_labels.code_modify"),
              target=COMMAND) == form.title
    assert _t("approval.action_labels.code_modify") in form.title
    assert "code.modify" not in form.title, "标题不再用枚举"
    assert COMMAND in form.title, "标题给「对象」"


def test_unknown_action_falls_back_to_the_needs_approval_label():
    """未知动作 ⇒ 标题回退「需要授权」（#371 契约变更）.

    旧行为把原始 ``action`` 串当标题主语（``plugin.install · demo``）；
    现在统一回退到 ``approval.title_labels.needs_approval``，真实动作名
    仍留在灰色脚注（``action: plugin.install``）——不丢排障信息。
    """
    form = build_approval_intent(_req(action="plugin.install", target="plugin: demo"), "zh")
    assert _t("approval.title_labels.needs_approval") in form.title
    assert "plugin.install" not in form.title
    assert "action: plugin.install" in form.body


def test_title_object_is_capped_to_one_line():
    """对象取 target 的第一段（``: `` 之后），截到 60 字符、不带换行."""
    long_object = "a" * 200
    form = build_approval_intent(
        _req(target=f"terminal: {long_object}\nsecond line", context=_code_ctx()), "zh"
    )
    headline = form.title.split(_t("approval.action_labels.code_modify") + " · ", 1)[1]
    assert headline == "a" * 60
    assert "\n" not in form.title


# ══════════════════════════════════════════════════════════════════════
# ④ 专用渲染不回归 · Dedicated cards keep their own rendering
# ══════════════════════════════════════════════════════════════════════

def test_story_delete_card_still_has_story_id_and_reason():
    """``story.delete`` 专用卡：标题/正文/理由都还在（通用卡改动不误伤它）."""
    req = _req(
        "story.delete",
        target="Story s1",
        context={"story_id": "s1", "story_title": "需求 A", "reason": "清理"},
    )
    card = FeishuApprovalAdapter.build_card(req, locale="zh")
    body = card["elements"][0]["content"]

    assert card["header"]["title"]["content"] == _t("approval.confirm_delete_title")
    assert "需求 A" in body
    assert "s1" in body
    assert "清理" in body
    assert _t("approval.permanent_delete") in body
    assert FOOTNOTE_OPEN not in body, "专用卡不掺通用卡的灰色脚注"


def test_story_complete_card_still_has_flow_and_result():
    """``story.complete`` 验收卡：流程 + 结果 + 状态句都在（不回归）."""
    req = _req(
        "story.complete",
        target="Story s1",
        context={"story_id": "s1", "story_title": "需求 A", "flow": "coding-flow"},
    )
    card = FeishuApprovalAdapter.build_card(req, locale="zh")
    body = card["elements"][0]["content"]

    assert card["header"]["title"]["content"] == _t("approval.story_complete_title")
    assert "coding-flow" in body
    assert _t("approval.story_complete_result") in body
    assert _t("approval.story_complete_sentence") in body
    assert FOOTNOTE_OPEN not in body
