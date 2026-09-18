"""消息视觉分层落地测试（设计 design-message-visual-tiers-v1.0 · 卡片 TASK-0014）。

覆盖规范 §四/§五 的四条验收：

1. **源码级**：``run_feishu.py`` 里出站 ``send_message`` **全部经投递层**
   （AST 遍历真实调用点，学 ``tests/test_project_tools.py:141`` 的
   「还原调用目标」手法），且每个出站点**显式声明 kind**。
2. **框架事件全部 ``post`` + ``md``**（``kind=framework_event`` ⇒ 适配器
   真发的 ``msg_type`` 是 ``post``、content 是 ``{"tag": "md"}``）。
3. **工具进度全部 ``text``**（**不升级形态** —— 含 Markdown 标记也不升级）。
4. **端到端**：真建一条 Story ⇒ ``_notify_story_auto_created`` 真跑通
   ⇒ 收到**可辨识**的框架事件消息（本条断言捕获到的原文形态）。

外加：
- **不回归**：Agent 回复正文路径（``response`` 按内容自动）与**基线逐字一致**
  （把改动前 ``core.py`` 的正则/判定逐字复制进来做对照）。
- **四要素文案**：整族生命周期通知（auto_created / advanced / completed /
  archived / advance_rejected …）中英双轨都含「发生了什么 + 关键事实 +
  ⚠️ 影响 + 你可以（含撤销入口）」，且**禁止 Markdown 表格**。
"""

from __future__ import annotations

import ast
import asyncio
import re
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import shepherd.flow.db as flow_db
from shepherd.gateway.adapter_base import SendResult
from shepherd.gateway.delivery import (
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    KIND_TOOL_PROGRESS,
    MSG_KINDS,
    DeliveryEngine,
    detect_markdown,
    resolve_msg_type,
)
from shepherd.locales import LocaleManager

ROOT = Path(__file__).resolve().parents[1]
RUN_FEISHU = ROOT / "src/shepherd/gateway/run_feishu.py"
CORE = ROOT / "src/shepherd/gateway/core.py"
RF_SRC = RUN_FEISHU.read_text(encoding="utf-8")
CORE_SRC = CORE.read_text(encoding="utf-8")
RF_TREE = ast.parse(RF_SRC)
CORE_TREE = ast.parse(CORE_SRC)

#: 出站统一入口（本卡收口的两个函数）
DELIVER_ENTRIES = ("_deliver_out", "_deliver_out_async")

#: 已知且**刻意保留**的例外（源码里必须显式留注释说明，见各断言）
#:   · ``_send_home_channel_text`` —— 进程退出期（3 秒后 os._exit）的关停通知，
#:     走裸 HTTP（没有事件循环，等不到 _run_async 的线程池）
#:   · 审批卡片 —— ``FeishuApprovalAdapter(adapter.send_message, …)`` 传的是
#:     **函数引用**（不是调用），卡片形态不在三类里
EXPECTED_SEND_MESSAGE_REFERENCE_LINES = ("_send_home_channel_text",)


def _enclosing_functions(tree: ast.AST) -> dict[int, str]:
    """line → 该行所属（最内层）函数名。用于把调用点归位到函数。"""
    out: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                line = getattr(child, "lineno", None)
                if line is not None:
                    out[line] = node.name
    return out


def _outbound_call_sites(tree: ast.AST) -> list[tuple[int, str, str]]:
    """出站 ``*.send_message(...)`` **真实调用点** —— (行号, 函数名, 调用文本)。

    只认 ``Call`` 节点（``Attribute.attr == "send_message"``）：
    把函数**当引用传递**（如交给审批适配器）不算出站调用。
    """
    enclosing = _enclosing_functions(tree)
    sites: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "send_message":
            sites.append((node.lineno, enclosing.get(node.lineno, "<module>"), ""))
    return sites


def _call_sites(tree: ast.AST, func_name: str) -> list[ast.Call]:
    """所有 ``func_name(...)``（按名字调用）的 Call 节点。"""
    return [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == func_name
    ]


def _kwarg(node: ast.Call, name: str) -> ast.keyword | None:
    for kw in node.keywords:
        if kw.arg == name:
            return kw
    return None


def _strip_docstrings(src: str) -> str:
    """源码去掉全部 docstring / 注释后的文本（文本级断言只看**代码**）。"""
    tree = ast.parse(src)
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body:
            first = body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                node.body = body[1:]
    return ast.unparse(tree)


def _function_source(tree: ast.AST, source: str, name: str) -> str:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return "\n".join(source.splitlines()[node.lineno - 1: node.end_lineno])
    raise AssertionError(f"function {name} not found")


class _CapturingAdapter:
    """假适配器：**只在平台边界**观察（target / content / msg_type）。"""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_message(self, target, content, msg_type="text", **kwargs):
        self.sent.append({"target": target, "content": content, "msg_type": msg_type})
        return SendResult(success=True, message_id=f"om_{len(self.sent)}")


def _sync_run_async(coro, *args, **kwargs):
    """同步执行协程（替代线程池版 ``_run_async``，让投递在测试线程内完成）。"""
    if asyncio.iscoroutine(coro):
        return asyncio.run(coro)
    return None


# ══════════════════════════════════════════════════════════════════════
# 1 · 源码级：出站全部经投递层
# ══════════════════════════════════════════════════════════════════════


class TestOutboundSingleEntry:
    def test_no_direct_send_message_calls_in_run_feishu(self):
        """⭐ AST 级：``run_feishu.py`` 里**没有**任何 ``*.send_message(...)`` 直调。"""
        sites = _outbound_call_sites(RF_TREE)
        print("\n[结构级] 出站 send_message 直调点（应为空）:")
        for line, fn, _ in sites:
            print(f"  line {line} in {fn}")
        assert sites == [], (
            "出站消息必须经投递层（_deliver_out / _deliver_out_async）—— "
            f"发现直调：{[f'line {l} in {f}' for l, f, _ in sites]}"
        )

    def test_send_message_reference_is_only_function_passing(self):
        """``adapter.send_message`` 仅作为**函数引用**出现（审批适配器），不是调用。"""
        lines = RF_SRC.splitlines()
        refs: list[tuple[int, bool]] = []
        for node in ast.walk(RF_TREE):
            if isinstance(node, ast.Attribute) and node.attr == "send_message":
                is_call = getattr(node, "lineno", 0) in {
                    c.func.lineno for c in ast.walk(RF_TREE)
                    if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                }
                refs.append((node.lineno, is_call))
        # AST 层面零调用（与上一条断言互为佐证）
        assert all(not is_call for _, is_call in refs)
        # 引用形态仍存在（审批卡走 interactive，刻意不进三类）
        assert refs, "审批适配器应仍持有 adapter.send_message 引用"
        for line, _ in refs:
            assert "FeishuApprovalAdapter" in lines[line - 1] or \
                   "FeishuApprovalAdapter" in lines[min(line, len(lines)) - 1], (
                       f"run_feishu.py:{line} 的 send_message 引用不在审批适配器接线上："
                       f"{lines[line - 1].strip()!r}"
                   )
        assert "FeishuApprovalAdapter(adapter.send_message" in RF_SRC

    def test_deliver_entries_defined_and_share_engine(self):
        """两个出站入口都定义，且共用同一 ``DeliveryEngine``（同一投递层）。"""
        funcs = {
            n.name for n in ast.walk(RF_TREE)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for entry in DELIVER_ENTRIES:
            assert entry in funcs, f"缺少出站统一入口 {entry}"
        async_src = _function_source(RF_TREE, RF_SRC, "_deliver_out_async")
        assert await_engine_call(async_src, "_DELIVERY_ENGINE.deliver"), \
            "_deliver_out_async 必须 await 投递引擎（Flute 回包同层）"
        sync_src = _function_source(RF_TREE, RF_SRC, "_deliver_out")
        assert "_DELIVERY_ENGINE.deliver" in sync_src
        # 唯一形态判定入口：入口自己不选形态（docstring 提及不算）
        code = _strip_docstrings(sync_src)
        assert "msg_type=" not in code, "出站入口不得自己传 msg_type（形态由 kind 决定）"
        assert "send_message" not in code, "出站入口只能走投递引擎"

    def test_every_deliver_call_declares_kind(self):
        """⭐ 每个出站点**显式声明 kind**（规范「不靠人记，靠参数」）。"""
        evidence: dict[str, list[int]] = {e: [] for e in DELIVER_ENTRIES}
        for entry in DELIVER_ENTRIES:
            for call in _call_sites(RF_TREE, entry):
                kw = _kwarg(call, "kind")
                assert kw is not None, (
                    f"run_feishu.py:{call.lineno} 调用 {entry} 未声明 kind —— "
                    "形态必须由投递层按 kind 决定"
                )
                assert isinstance(kw.value, ast.Name) and kw.value.id.startswith("KIND_"), \
                    f"run_feishu.py:{call.lineno} kind 必须是 KIND_* 常量"
                evidence[entry].append(call.lineno)
        print("\n[结构级] 出站统一入口调用点 · kind-declared call sites:")
        for entry, lines in evidence.items():
            print(f"  {entry:<20} {len(lines)} 处: {', '.join(f'line {n}' for n in lines)}")
        assert all(evidence[e] for e in DELIVER_ENTRIES)

    def test_framework_notify_functions_declare_framework_event(self):
        """框架事件族（自动建 Story / 阶段推进族）显式声明 ``framework_event``。"""
        for fn in ("_notify_story_auto_created", "_send_story_advance_notify"):
            src = _function_source(RF_TREE, RF_SRC, fn)
            assert "send_message" not in src, f"{fn} 仍在直调 adapter"
            assert "_deliver_out(" in src, f"{fn} 未走投递层"
            assert "kind=KIND_FRAMEWORK_EVENT" in src, f"{fn} 未声明框架事件"

    def test_delivery_engine_gets_audit_sink(self):
        """``kind`` 可审计（规范 §四）—— 引擎注入审计钩子（懒建，正常路径零开销）。"""
        assert "_DELIVERY_ENGINE = DeliveryEngine(audit_fn=_delivery_audit)" in RF_SRC
        audit_src = _function_source(RF_TREE, RF_SRC, "_delivery_audit")
        assert "KIND_FRAMEWORK_EVENT" in audit_src, "审计只应记框架事件"
        assert "log_decision" in audit_src

    def test_known_exception_is_documented(self):
        """唯一例外（关停通知裸 HTTP）必须有显式注释，不得静默绕过。"""
        src = _function_source(RF_TREE, RF_SRC, "_send_home_channel_text")
        assert "投递层唯一例外" in src
        assert not await_engine_call(src, "send_message")

    def test_core_response_path_uses_kind_response(self):
        """Agent 回复正文路径：投递时声明 ``kind=KIND_RESPONSE``（不再自带 msg_type）。"""
        assert "_MD_HINT =" not in CORE_SRC, "形态判定应下沉到投递层（core 只留别名）"
        assert "detect_markdown as _detect_markdown" in CORE_SRC, "缺别名（旧引用兼容）"
        assert "kind=KIND_RESPONSE" in CORE_SRC
        # 回复路径不得再自己算 msg_type 后传进去
        assert "msg_type=_detect_markdown" not in CORE_SRC


def await_engine_call(src: str, needle: str) -> bool:
    """源码里是否存在 ``await …needle…``（简化文本判定，够用且明确）。"""
    for line in src.splitlines():
        if needle in line and "await" in line:
            return True
    return False


# ══════════════════════════════════════════════════════════════════════
# 2 · kind ⇒ 形态
# ══════════════════════════════════════════════════════════════════════


class TestKindResolvesForm:
    @pytest.mark.parametrize(
        "kind,content,expected",
        [
            # 框架事件：**强制** post+md（内容像不像 Markdown 都不影响）
            (KIND_FRAMEWORK_EVENT, "🗂️ 已自动创建需求", "markdown"),
            (KIND_FRAMEWORK_EVENT, "**粗体**\n- 列表", "markdown"),
            # 工具进度：**强制** text（内容有 Markdown 标记也**不升级**）
            (KIND_TOOL_PROGRESS, "📁 项目: /x", "text"),
            (KIND_TOOL_PROGRESS, "**看起来很醒目**", "text"),
            (KIND_TOOL_PROGRESS, "# 标题\n- 列表", "text"),
            # 回复：按内容自动（现状不变）
            (KIND_RESPONSE, "普通一句话", "text"),
            (KIND_RESPONSE, "# 标题", "markdown"),
            (KIND_RESPONSE, "- 列表项", "markdown"),
        ],
    )
    def test_resolve_msg_type_matrix(self, kind, content, expected):
        assert resolve_msg_type(kind, content) == expected

    def test_three_declared_tiers(self):
        assert MSG_KINDS == (KIND_FRAMEWORK_EVENT, KIND_TOOL_PROGRESS, KIND_RESPONSE)

    def test_unknown_kind_falls_back_to_auto(self):
        """未知 kind 按回复处理 —— **绝不因形态问题丢消息**。"""
        assert resolve_msg_type("nonsense", "**md**") == "markdown"
        assert resolve_msg_type("nonsense", "plain") == "text"

    @pytest.mark.parametrize(
        "kind,expected",
        [
            (KIND_FRAMEWORK_EVENT, "markdown"),
            (KIND_TOOL_PROGRESS, "text"),
            (KIND_RESPONSE, "markdown"),   # 内容含 Markdown ⇒ 自动
        ],
    )
    def test_engine_sends_resolved_type(self, kind, expected):
        adapter = _CapturingAdapter()
        engine = DeliveryEngine()
        results = asyncio.run(
            engine.deliver(adapter, "oc_demo", "**内容**", kind=kind)
        )
        assert all(r.success for r in results)
        assert adapter.sent[-1]["msg_type"] == expected
        print(f"\n[形态] kind={kind} → msg_type={adapter.sent[-1]['msg_type']}")

    def test_tool_progress_never_upgraded(self):
        """🔴 工具进度**不许**升级为 post+md（否则噪音淹没事件）。"""
        adapter = _CapturingAdapter()
        engine = DeliveryEngine()
        for text in ("📁 项目: x", "💻 终端: ls", "# 标题", "> 引用", "```code```"):
            asyncio.run(engine.deliver(adapter, "oc_demo", text, kind=KIND_TOOL_PROGRESS))
        assert {s["msg_type"] for s in adapter.sent} == {"text"}

    def test_audit_hook_receives_kind(self):
        seen: list[tuple[str, str]] = []
        engine = DeliveryEngine(audit_fn=lambda k, t, c: seen.append((k, t)))
        asyncio.run(engine.deliver(_CapturingAdapter(), "oc_x", "hi", kind=KIND_TOOL_PROGRESS))
        assert seen == [(KIND_TOOL_PROGRESS, "oc_x")]

    def test_audit_failure_never_blocks_delivery(self):
        def _boom(kind, target, content):
            raise RuntimeError("audit down")

        adapter = _CapturingAdapter()
        engine = DeliveryEngine(audit_fn=_boom)
        results = asyncio.run(engine.deliver(adapter, "oc_x", "hi", kind=KIND_FRAMEWORK_EVENT))
        assert results and results[0].success and adapter.sent

    def test_legacy_msg_type_param_still_wins(self):
        """旧参数兼容（审批卡等非三类形态）：显式 msg_type 优先。"""
        adapter = _CapturingAdapter()
        engine = DeliveryEngine()
        asyncio.run(
            engine.deliver(adapter, "oc_x", "{}", msg_type="card", kind=KIND_FRAMEWORK_EVENT)
        )
        assert adapter.sent[-1]["msg_type"] == "card"


# ══════════════════════════════════════════════════════════════════════
# 3 · 不回归：Agent 回复正文路径逐字一致（对基线正则）
# ══════════════════════════════════════════════════════════════════════

#: 改动前 ``src/shepherd/gateway/core.py`` 的正则与判定（基线逐字复制）
_BASELINE_MD_HINT = re.compile(
    r"(^#{1,6}\s)|(^\s*[-*]\s)|(^\s*\d+\.\s)|(^\s*---+\s*$)|(```)|(`[^`\n]+`)"
    r"|(\*\*[^*\n].+?\*\*)|(~~[^~\n].+?~~)|(<u>.+?</u>)"
    r"|(\*[^*\n]+\*)|(\[[^\]]+\]\([^)]+\))|(^>\s)"
    r"|(^\|.*\|\n\|[-|: ]+\|)",
    re.MULTILINE,
)


def _baseline_detect(text: str) -> str:
    return "markdown" if _BASELINE_MD_HINT.search(text) else "text"


MD_CORPUS = [
    "普通一句话，没有任何标记。",
    "# 一级标题",
    "## 二级标题\n正文",
    "- 列表项",
    "* 星号列表",
    "1. 有序列表",
    "2. 第二条",
    "---",
    "```\ncode block\n```",
    "行内 `code` 片段",
    "**加粗** 文字",
    "~~删除线~~",
    "<u>下划线</u>",
    "*斜体* 文字",
    "[链接](https://example.com)",
    "> 引用块",
    "| a | b |\n| --- | --- |\n| 1 | 2 |",
    "中文混排 **加粗** 与 `code`",
    "emoji 🐑 普通文本",
    "",
    "多行\n无标记\n第三行",
]


class TestResponsePathNoRegression:
    def test_detect_markdown_identical_to_baseline(self):
        """⭐ 逐字一致：投递层判定 == 改动前 core 的判定（全语料）。"""
        diffs = [
            (t, detect_markdown(t), _baseline_detect(t))
            for t in MD_CORPUS
            if detect_markdown(t) != _baseline_detect(t)
        ]
        print(f"\n[不回归] Markdown 判定语料 {len(MD_CORPUS)} 条，差异 {len(diffs)} 条")
        assert diffs == []

    def test_gateway_alias_points_to_delivery_layer(self):
        """``shepherd.gateway.__init__`` 导出的判定/形态 API 与投递层同一实现。"""
        from shepherd.gateway import detect_markdown as exported
        from shepherd.gateway import resolve_msg_type as exported_resolve

        assert exported is detect_markdown
        assert exported_resolve is resolve_msg_type


# ══════════════════════════════════════════════════════════════════════
# 4 · 四要素文案（整族生命周期通知 · 中英双轨）
# ══════════════════════════════════════════════════════════════════════


def _auto_args(lm) -> dict:
    """``story.auto_created`` 渲染参数（flow_line 本身也是 locale 文案）。"""
    return dict(
        title="搭建验收流水线",
        story_id="story-abc12345",
        flow_line=lm.t("story.auto_created_flow", flow="create-agent-flow", phases=6),
    )


#: 整族框架事件通知 —— (key, 参数工厂, zh 四要素期望, en 四要素期望)
#: 四要素 = 「发生了什么(可辨识标记) + 关键事实 + ⚠️影响 + 你可以(含撤销入口)」。
#: 覆盖 auto_created / advanced / completed / archived / advance_rejected …
LIFECYCLE_CASES = [
    (
        "story.auto_created",
        _auto_args,
        {"关键事实": "名称：搭建验收流水线", "影响": "已接管本会话焦点",
         "撤销入口": "回复「归档」即撤销"},
        {"关键事实": "Name: 搭建验收流水线", "影响": "focus has been taken over",
         "撤销入口": 'reply "archive" to undo'},
    ),
    (
        "story.advanced",
        lambda lm: dict(story_id="story-abc12345", phase_num=2, phase_title="开发"),
        {"关键事实": "当前阶段 = Phase 2", "影响": "焦点未变", "撤销入口": "归档"},
        {"关键事实": "current phase = Phase 2", "影响": "Focus unchanged",
         "撤销入口": "archive"},
    ),
    (
        "story.advance_rejected",
        lambda lm: dict(story_id="story-abc12345", reason="任务未完成"),
        {"关键事实": "状态未变更", "影响": "焦点未变", "撤销入口": "重试推进"},
        {"关键事实": "nothing changed", "影响": "Focus unchanged",
         "撤销入口": "retry story_advance"},
    ),
    (
        "story.advance_all_done",
        lambda lm: dict(story_id="story-abc12345"),
        {"关键事实": "全部 Phase 已完成", "影响": "焦点未变", "撤销入口": "归档"},
        {"关键事实": "every Phase is done", "影响": "Focus unchanged",
         "撤销入口": "archive"},
    ),
    (
        "story.completed",
        lambda lm: dict(story_id="story-abc12345"),
        {"关键事实": "终态", "影响": "焦点保持", "撤销入口": "归档"},
        {"关键事实": "terminal status done", "影响": "Focus kept",
         "撤销入口": "archive"},
    ),
    (
        "commands.story_bound",
        lambda lm: dict(title="搭建验收流水线", id="story-abc12345", status="open"),
        {"关键事实": "状态 = open", "影响": "已接管本会话焦点", "撤销入口": "归档"},
        {"关键事实": "status = open", "影响": "focus has been taken over",
         "撤销入口": "archive"},
    ),
    (
        "commands.story_reopened",
        lambda lm: dict(title="搭建验收流水线", id="story-abc12345"),
        {"关键事实": "已归档 → 进行中", "影响": "已接管本会话焦点", "撤销入口": "再次归档"},
        {"关键事实": "archived → in_progress", "影响": "focus has been taken over",
         "撤销入口": "archive again"},
    ),
    (
        "commands.story_resumed_done",
        lambda lm: dict(title="搭建验收流水线", id="story-abc12345"),
        {"关键事实": "该需求已完成", "影响": "已接管本会话焦点", "撤销入口": "终结话题"},
        {"关键事实": "done — amendments", "影响": "focus has been taken over",
         "撤销入口": "end the topic"},
    ),
    (
        "commands.archive_done",
        lambda lm: dict(title="搭建验收流水线", id="story-abc12345"),
        {"关键事实": "已归档（话题终结）", "影响": "焦点已释放",
         "撤销入口": "/continue story-abc12345"},
        {"关键事实": "archived (topic closed)", "影响": "focus released",
         "撤销入口": "/continue story-abc12345"},
    ),
]

#: 可辨识标记（规范 §三：框架事件必须一眼认出「这不是助手回执」）
MARKER_ZH = "框架事件"
MARKER_EN = "framework event"


class TestFrameworkEventCopy:
    @pytest.mark.parametrize("locale", ["zh", "en"])
    @pytest.mark.parametrize("key,factory,zh_exp,en_exp", LIFECYCLE_CASES)
    def test_four_elements_present(self, locale, key, factory, zh_exp, en_exp):
        lm = LocaleManager(locale)
        msg = lm.t(key, **factory(lm))
        expected = zh_exp if locale == "zh" else en_exp
        # ① 发生了什么（可辨识标记，与助手回执区分）
        marker = MARKER_ZH if locale == "zh" else MARKER_EN
        assert marker in msg, f"[{locale}] {key} 缺可辨识标记：{msg!r}"
        # ② 关键事实 ③ ⚠️ 影响 ④ 你可以（决策点 + 撤销入口）
        for label, needle in expected.items():
            assert needle in msg, f"[{locale}] {key} 缺「{label}」（期望 {needle!r}）：{msg!r}"
        assert "⚠️" in msg, f"[{locale}] {key} 缺影响行（⚠️）：{msg!r}"
        # 结构化多行（不是一句话）
        bullets = [ln for ln in msg.splitlines() if ln.strip().startswith("·")]
        assert len(bullets) >= 3, f"[{locale}] {key} 四要素未分条：{msg!r}"

    @pytest.mark.parametrize("locale", ["zh", "en"])
    @pytest.mark.parametrize("key,factory,zh_exp,en_exp", LIFECYCLE_CASES)
    def test_no_markdown_table(self, locale, key, factory, zh_exp, en_exp):
        """🔴 禁止 Markdown 表格（``|`` 在飞书会被降级 ⇒ 全篇格式丢失）。"""
        lm = LocaleManager(locale)
        msg = lm.t(key, **factory(lm))
        assert "|" not in msg, f"[{locale}] {key} 含管道符（表格会被飞书降级）：{msg!r}"

    @pytest.mark.parametrize("locale,label", [("zh", "流程"), ("en", "Flow")])
    def test_auto_created_states_flow_and_phase_count(self, locale, label):
        """关键事实必须写清「流程 + 阶段数」（事故就是没写清这是什么）。"""
        lm = LocaleManager(locale)
        msg = lm.t("story.auto_created", **_auto_args(lm))
        assert "create-agent-flow" in msg and "6" in msg and label in msg
        bare = lm.t(
            "story.auto_created",
            title="裸需求",
            story_id="story-bare",
            flow_line=lm.t("story.auto_created_no_flow"),
        )
        assert ("未绑定" in bare) if locale == "zh" else ("unbound" in bare)

    def test_auto_created_marks_focus_takeover_and_undo(self):
        """事故原句：必须写明「已接管本会话焦点」+「撤销入口」。"""
        lm = LocaleManager("zh")
        msg = lm.t("story.auto_created", **_auto_args(lm))
        assert "已接管本会话焦点" in msg
        assert "归档" in msg and "撤销" in msg

    def test_archived_states_focus_release(self):
        msg = LocaleManager("zh").t(
            "commands.archive_done", title="T", id="story-1"
        )
        assert "焦点已释放" in msg and "/continue story-1" in msg

# ══════════════════════════════════════════════════════════════════════
# 5 · 端到端：真建 Story ⇒ 真跑 _notify_story_auto_created ⇒ post+md
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()
    return SimpleNamespace(db_path=db_path, conn=lambda: sqlite3.connect(db_path))


def _auto_created_ns(adapter: _CapturingAdapter, locale: str = "zh", sent_meta=None) -> dict:
    """真 ``_notify_story_auto_created`` + 真投递层 + 假适配器（平台边界观测）。

    ⚠️ 适配器是**唯一**的假件 —— 文案、DB 读取、形态解析、分段全部真跑。
    """
    ns: dict = {
        "print": print,
        "flow_db": flow_db,
        "reporter": SimpleNamespace(locales=LocaleManager(locale)),
        "adapter": adapter,
        "Any": object,
        "DeliveryEngine": DeliveryEngine,
        "_DELIVERY_ENGINE": DeliveryEngine(
            audit_fn=(
                (lambda k, t, c: sent_meta.append((k, t))) if sent_meta is not None else None
            )
        ),
        "_ADAPTER_UNSET": object(),
        "KIND_FRAMEWORK_EVENT": KIND_FRAMEWORK_EVENT,
        "KIND_TOOL_PROGRESS": KIND_TOOL_PROGRESS,
        "KIND_RESPONSE": KIND_RESPONSE,
        "_run_async": _sync_run_async,
    }
    fn = next(
        n for n in RF_TREE.body
        if isinstance(n, ast.FunctionDef) and n.name == "_deliver_out"
    )
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<rf:_deliver_out>", "exec"), ns)
    target = next(
        n for n in RF_TREE.body
        if isinstance(n, ast.FunctionDef) and n.name == "_notify_story_auto_created"
    )
    exec(
        compile(ast.Module(body=[target], type_ignores=[]), "<rf:_notify>", "exec"),
        ns,
    )
    return ns


class TestEndToEndFrameworkEvent:
    def test_create_story_then_notify_is_post_md_with_four_elements(self, flow_env, capsys):
        """⭐ 端到端：真建 Story（带流程 + 2 阶段）⇒ 收到可辨识框架事件消息。"""
        adapter = _CapturingAdapter()
        audited: list[tuple] = []
        ns = _auto_created_ns(adapter, "zh", audited)

        story = flow_db.create_story(
            title="验收：通知形态落地", flow="create-agent-flow", user_id="human-1"
        )
        flow_db.create_phase(story.id, "需求分析", 1)
        flow_db.create_phase(story.id, "开发", 2)

        ns["_notify_story_auto_created"]("oc_e2e_chat", story.id)

        assert len(adapter.sent) == 1, "框架事件应当**恰好一条**消息"
        got = adapter.sent[0]
        with capsys.disabled():
            print("\n[端到端] 建 Story → 收到的框架事件消息（原文）:")
            print("─" * 58)
            print(f"target  : {got['target']}")
            print(f"msg_type: {got['msg_type']}  (→ Feishu post + md)")
            print("content :")
            for line in got["content"].splitlines():
                print(f"    {line}")
            print("─" * 58)

        # 形态：框架事件 ⇒ post+md（适配器层映射，见下条用例）
        assert got["msg_type"] == "markdown"
        # 可辨识 + 四要素（auto_created 的四要素措辞：名称／流程／⚠️／若不需要）
        body = got["content"]
        assert "框架事件" in body and "已自动创建需求" in body
        assert "名称：验收：通知形态落地" in body
        assert "⚠️" in body and "已接管本会话焦点" in body
        assert "若不需要：回复「归档」即撤销" in body
        # 关键事实：真流程名 + 真阶段数
        assert "create-agent-flow" in body and "2 个阶段" in body
        assert "验收：通知形态落地" in body and story.id in body
        # 禁止表格
        assert "|" not in body
        # kind 落审计（只记框架事件）
        assert audited and audited[0][0] == KIND_FRAMEWORK_EVENT
        assert audited[0][1] == "oc_e2e_chat"

    def test_bare_container_reports_unbound_flow(self, flow_env, capsys):
        """低置信路径只建裸容器 ⇒ 文案如实说「未绑定」，不假装有流程。"""
        adapter = _CapturingAdapter()
        ns = _auto_created_ns(adapter, "zh")
        story = flow_db.create_story(title="裸需求", user_id="human-1")
        ns["_notify_story_auto_created"]("oc_e2e_chat", story.id)
        body = adapter.sent[-1]["content"]
        with capsys.disabled():
            print("\n[端到端] 裸容器（无流程）原文:\n" + body)
        assert "未绑定" in body and adapter.sent[-1]["msg_type"] == "markdown"

    @patch("shepherd.gateway.feishu_adapter._fetch_tenant_token")
    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_feishu_adapter_maps_markdown_to_post_md(self, mock_post, mock_token):
        """⭐ 形态落到底：``msg_type="markdown"`` ⇒ 真发 ``post`` + ``{"tag": "md"}``。"""
        mock_token.return_value = "tok_ok"
        resp = MagicMock()
        resp.json.return_value = {"code": 0, "data": {"message_id": "om_e2e_001"}}
        resp.raise_for_status.return_value = None
        mock_post.return_value = resp

        from shepherd.gateway.feishu_adapter import FeishuAdapter

        adapter = FeishuAdapter(app_id="cli_x", app_secret="sec_x")
        captured: dict = {}

        async def _capture(*args, **kwargs):
            captured.update(kwargs)
            return resp

        mock_post.side_effect = _capture
        result = asyncio.run(
            adapter.send_message("oc_e2e_chat", "🗂️ 已自动创建需求（框架事件）", "markdown")
        )
        assert result.success
        payload = captured["json"]
        with capsys_disabled_print(payload):
            pass
        assert payload["msg_type"] == "post", f"框架事件必须 post，实发 {payload['msg_type']}"
        assert payload["receive_id"] == "oc_e2e_chat"
        content = payload["content"]
        assert '"tag": "md"' in content or '"tag":"md"' in content
        assert "已自动创建需求" in content


def capsys_disabled_print(payload: dict):
    class _Ctx:
        def __enter__(self):
            print("\n[端到端] 飞书实际发送 payload（post+md 证据）:")
            print(f"  msg_type = {payload.get('msg_type')}")
            print(f"  content  = {str(payload.get('content'))[:160]}…")

        def __exit__(self, *exc):
            return False

    return _Ctx()
