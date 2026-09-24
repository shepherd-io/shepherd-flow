#!/usr/bin/env python3
"""P2.7 验收取证 · 工具调用摘要（设计 §八 **本次补正**）.

跑法（在 shepherd-flow 仓库根）::

    PYTHONPATH=src python3 scripts/verify-tool-digest-p27.py

零副作用：全程临时 SHEPHERD_HOME / flow.db / audit.db（**不碰**生产实例，
**不启动 / 不重启**任何服务，**不发**任何真实消息）。出站换成**捕获替身**，
但打印的是**飞书真正会收到的 payload**（形态翻译走真函数
``feishu_adapter._content_payload``）；摘要的**来源**是真工具执行链
（``ToolRegistry.execute`` → 审计链 → 摘要寄存器），不是手工塞进去的假数据。

打印 4 段 —— 与卡上 4 条验收标准逐条对应，每段都打**原文**（真实正文 /
真实卡片 payload）。任一项不成立 ⇒ 退出码 1。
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

TMP = Path(tempfile.mkdtemp(prefix="p27-tool-digest-"))
os.environ["SHEPHERD_HOME"] = str(TMP / "shepherd-home")
os.environ["SHEPHERD_AUDIT_DB_PATH"] = str(TMP / "audit.db")
os.environ["SHEPHERD_FLOW_DB_PATH"] = str(TMP / "flow.db")
os.environ["SHEPHERD_WORKSPACE"] = str(TMP / "workspace")
(TMP / "shepherd-home" / "profiles").mkdir(parents=True, exist_ok=True)
(TMP / "workspace").mkdir(parents=True, exist_ok=True)

from shepherd.gateway import card_topic  # noqa: E402
from shepherd.gateway import tool_digest as TD  # noqa: E402
from shepherd.gateway.adapter_base import SendResult  # noqa: E402
from shepherd.gateway.delivery import (  # noqa: E402
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    DeliveryEngine,
)
from shepherd.gateway.feishu_adapter import _content_payload  # noqa: E402
from shepherd.gateway.status import NullStatusReporter  # noqa: E402
from shepherd.locales import LocaleManager  # noqa: E402
from shepherd.tools.registry import ToolRegistry  # noqa: E402

T = LocaleManager("zh").t
BYLINE = "Host·3号"          # 中性署名（红线纪律：不写真实实例名）
CHAT = "oc_demo"             # 占位 id（形如 oc_xxx 的示例值不算红线）
CARD_ID = "om_card_demo"
CONCLUSION = "✅ 总结：三条都已核对，可以归档。"
DIGEST_WORD = T("tool_digest.word")

_OK: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    _OK.append(bool(ok))
    print(f"  {'✅' if ok else '❌'} {label}" + (f" — {detail}" if detail else ""))


def rule(title: str) -> None:
    print(f"\n{'═' * 72}\n{title}\n{'═' * 72}")


def show(title: str, payload: object) -> None:
    print(f"\n── {title} ──")
    if isinstance(payload, str):
        print(payload)
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2)[:1600])


# ── 捕获替身（打印飞书真正会收到的 payload）──────────────────────────────


class _CaptureAdapter:
    """支持卡片 + 话题回复的捕获替身（平台边界观察点）。"""

    platform = "feishu"

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.replies: list[dict] = []

    def platform_name(self) -> str:
        return "feishu"

    async def send_message(self, target, content, msg_type="text", card_template=None):
        payload, api_type = _content_payload(content, msg_type, card_template)
        self.sent.append({
            "target": target, "content": content, "msg_type": msg_type,
            "api_msg_type": api_type, "payload": payload, "card_template": card_template,
        })
        return SendResult(success=True, message_id=f"om_{len(self.sent)}")

    async def reply_message(
        self, message_id, content, msg_type="text", *,
        card_template=None, reply_in_thread=True,
    ):
        payload, api_type = _content_payload(content, msg_type, card_template)
        self.replies.append({
            "message_id": message_id, "content": content, "msg_type": msg_type,
            "api_msg_type": api_type, "payload": payload,
            "card_template": card_template, "reply_in_thread": reply_in_thread,
        })
        return SendResult(success=True, message_id=f"om_rep_{len(self.replies)}")


def _engine() -> DeliveryEngine:
    """= 网关接线后的形态（有渲染函数 + 摘要渲染器）。"""
    TD.set_renderer(NullStatusReporter("zh"))
    return DeliveryEngine(translator=T)


def _run(coro):
    return asyncio.run(coro)


def _registry(*tools: dict) -> ToolRegistry:
    reg = ToolRegistry()
    for tool in tools:
        reg.register(tool)
    return reg


def _tool(name: str, *, fail: bool = False) -> dict:
    async def _handler(**kwargs) -> str:
        if fail:
            raise RuntimeError("simulated failure")
        return "tool-raw-output-must-not-appear-in-digest"

    return {
        "name": name,
        "description": f"fake {name}",
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "handler": _handler,
    }


def _real_turn() -> None:
    """**真工具执行链**跑一轮：执行 ⇒ 审计链 ⇒ 摘要寄存器。

    摘要里的每一行都来自这里 —— 不是手工 ``note()`` 塞进去的假数据。
    """
    TD.begin()
    reg = _registry(_tool("read_file"), _tool("search_files"), _tool("terminal"))
    _run(reg.execute("read_file", {"path": "src/shepherd/gateway/delivery.py"}))
    _run(reg.execute("read_file", {"path": "src/shepherd/gateway/delivery.py"}))
    _run(reg.execute("search_files", {"path": ".", "query": "card_topic"}))
    _run(reg.execute("terminal", {"command": "git log -3"}))


def _reset() -> None:
    TD.begin()
    card_topic.clear()


# ══════════════════════════════════════════════════════════════════════
rule("① 缺一不可 —— 贴实际话题回复正文：**同时**含「工具调用摘要」与「结论」")
# ══════════════════════════════════════════════════════════════════════

_reset()
_real_turn()
card_topic.bind(CARD_ID, CHAT)
adapter = _CaptureAdapter()
_run(_engine().deliver(adapter, CHAT, CONCLUSION, kind=KIND_RESPONSE))

reply = adapter.replies[-1] if adapter.replies else {}
BODY = reply.get("content", "")
show("话题回复正文（人类在卡片话题里真正看到的那一份）", BODY)
print(f"\n  → 主线发送条数 = {len(adapter.sent)}（进话题就不该再占主线）")

check("话题回复挂在**卡片话题**里（reply_to = 卡片 id）",
      bool(reply) and reply.get("message_id") == CARD_ID and reply.get("reply_in_thread"),
      f"message_id={reply.get('message_id')} thread={reply.get('reply_in_thread')}")
check("① 含「工具调用摘要」（不是只有最后结论）", DIGEST_WORD in BODY)
check("① 含「结论」", CONCLUSION in BODY)
check("结论**逐字**在最前（摘要是末尾补充，不替换本体的话）",
      BODY.splitlines()[0] == CONCLUSION)
check("摘要在**末尾**（`🧰` 行晚于结论行）",
      BODY.find("🧰") > BODY.find(CONCLUSION) > -1)

print(f"\n  → 飞书 msg_type = {reply.get('api_msg_type')} / 形态 = {reply.get('msg_type')}")
_pl, _api = _content_payload(BODY, reply.get("msg_type") or "markdown")
check("追加后形态按**内容**重判（Markdown 列表 ⇒ post+md，不按纯文本发）",
      reply.get("msg_type") == "markdown" and _api == "post",
      f"api={_api}")

# ══════════════════════════════════════════════════════════════════════
rule("② 摘要形态 —— 工具名 ＋ 一句话做了什么（非逐条流水 / 不贴原始输出）")
# ══════════════════════════════════════════════════════════════════════

BLOCK = TD.render()
show("摘要块原文（= 上面正文里那一段）", BLOCK)
_lines = [ln for ln in BLOCK.splitlines() if ln.startswith("- ")]

check("每一条 = 工具名 ＋ 一句话做了什么（与运行期进度行**逐字同源**）",
      all((":" in ln) for ln in _lines),
      f"{len(_lines)} 条")
check("同类合并（同名同参读了两次 ⇒ 一行 ×2，不是两行流水）",
      any("×2" in ln for ln in _lines) and len(_lines) == 3,
      f"lines={len(_lines)}（3 类调用）")
check("⛔ 不贴原始输出（工具返回值不出现在摘要里）",
      "tool-raw-output" not in BLOCK)
check("是**概要**不是日志（有上限，超出会明说省略）",
      hasattr(TD, "MAX_ITEMS") and TD.MAX_ITEMS == 12,
      f"上限 {TD.MAX_ITEMS} 项")

print("\n── 与运行期进度行对照（同一份事实、同一种说法）──")
_view = NullStatusReporter("zh")
print(f"  进度行 : {_view.tool_digest_line('read_file', {'path': 'src/shepherd/gateway/delivery.py'})}")
print(f"  摘要行 : {_lines[0]}")

print("\n── 未执行的调用**如实标出**（不冒充成功）──")
TD.begin()
TD.note("write_file", {"path": "x.md"}, outcome=TD.OUTCOME_REFUSED)
TD.note("no_such_tool", {}, outcome=TD.OUTCOME_UNKNOWN)
TD.note("terminal", {"command": "ls"}, outcome=TD.OUTCOME_FAILED)
_MARKS = TD.render()
show("refused / unknown / failed 三种标记", _MARKS)
check("refused ⇒ ⛔（未执行：被工具策略拦下）", "⛔" in _MARKS and "被工具策略拦下" in _MARKS)
check("unknown ⇒ ⛔（未执行：工具不存在）", "工具不存在" in _MARKS)
check("failed ⇒ ⚠️（执行失败）", "⚠️" in _MARKS and "执行失败" in _MARKS)

print("\n── 本轮**没有**工具调用 ⇒ 明说「未取证」（静默掉它 = 摘要失去意义）──")
TD.begin()
show("无调用时的摘要块", TD.render())
check("无调用时说清「无工具调用（未取证）」",
      "无工具调用" in TD.render())

# ══════════════════════════════════════════════════════════════════════
rule("③ 不污染主线 —— 摘要只出现在「卡片话题」里那条回复上")
# ══════════════════════════════════════════════════════════════════════

_reset()
_real_turn()
_main = _CaptureAdapter()
_run(_engine().deliver(_main, CHAT, CONCLUSION, kind=KIND_RESPONSE))
show("无锚点（人类主线）⇒ 正文", _main.sent[-1]["content"])
check("无锚点 ⇒ **逐字不变**（只有结论，不追加摘要）",
      _main.sent[-1]["content"] == CONCLUSION and _main.replies == [])

_reset()
_real_turn()
card_topic.bind(CARD_ID, CHAT)
_evt = _CaptureAdapter()
_run(_engine().deliver(_evt, CHAT, "🗂️ 已归档", kind=KIND_FRAMEWORK_EVENT))
show("框架事件 ⇒ 正文", _evt.sent[-1]["content"])
check("框架事件 ⇒ 不进话题、**逐字不变**",
      _evt.sent[-1]["content"] == "🗂️ 已归档" and _evt.replies == []
      and DIGEST_WORD not in str(_evt.sent[-1]["card_template"]))

_reset()
_real_turn()
_card = _CaptureAdapter()
_run(_engine().deliver(
    _card, CHAT, "分身回报正文", kind=KIND_RESPONSE, sender=BYLINE, reply_to=CARD_ID,
))
show("卡片**本身**（非本体消息）即便带锚点 ⇒ 卡片 payload",
     json.loads(_card.replies[-1]["payload"]) if _card.replies else {})
check("卡片本身 ⇒ 不追加摘要（摘要说的是**本体**做了什么）",
      DIGEST_WORD not in _card.replies[-1]["content"]
      and DIGEST_WORD not in str(_card.replies[-1]["card_template"]))

# ══════════════════════════════════════════════════════════════════════
rule("④ 不回归 —— 开关关 / 无锚点 ⇒ 回到接线前；署名与形态逐字不变")
# ══════════════════════════════════════════════════════════════════════

_orig_enabled = TD.enabled
TD.enabled = lambda agent="": False          # noqa: SLF001 - 临时模拟「开关关」
_reset()
_real_turn()
card_topic.bind(CARD_ID, CHAT)
_off = _CaptureAdapter()
_run(_engine().deliver(_off, CHAT, CONCLUSION, kind=KIND_RESPONSE))
show("摘要开关关 ⇒ 话题回复正文", _off.replies[-1]["content"])
check("摘要开关关 ⇒ 话题回复**逐字回到接线前**（只有结论）",
      _off.replies[-1]["content"] == CONCLUSION)
TD.enabled = _orig_enabled               # noqa: SLF001

_reset()
_real_turn()
card_topic.bind(CARD_ID, CHAT)
_sig = _CaptureAdapter()
_run(_engine().deliver(_sig, CHAT, CONCLUSION, kind=KIND_RESPONSE, sender=BYLINE))
show("带署名的（唤醒段）话题回复正文", _sig.replies[-1]["content"])
check("署名仍在**第一行**（追加不改既有身份前缀行为）",
      _sig.replies[-1]["content"].splitlines()[0] == BYLINE)

_reset()
_real_turn()
_plain = _CaptureAdapter()
_run(_engine().deliver(_plain, CHAT, "纯文本结论", kind=KIND_RESPONSE))
check("没进话题 ⇒ 形态判定与接线前**逐字相同**（纯文本仍是 text）",
      _plain.sent[-1]["msg_type"] == "text",
      f"msg_type={_plain.sent[-1]['msg_type']}")

_idem = TD.apply(TD.apply(CONCLUSION))
check("幂等：同一段被追加两次 ⇒ 摘只要一份",
      _idem.count(DIGEST_WORD) == 1)

_orig_note = TD.note


def _boom(*a, **kw):
    raise RuntimeError("digest layer exploded")


TD.note = _boom                            # noqa: SLF001
boom_reg = _registry(_tool("read_file"))
_out = _run(boom_reg.execute("read_file", {"path": "a.py"}))
TD.note = _orig_note                       # noqa: SLF001
check("🔴 摘要层炸了 ⇒ 工具照常执行、审计链照常落（旁路纪律）",
      _out.startswith("tool-raw-output")
      and len(boom_reg.get_tool_call_records()) == 1)

print("\n── 记录来源：摘要与**工具审计链**同源（不是模型自述）──")
TD.begin()
_pair = _registry(_tool("read_file"))
_run(_pair.execute("read_file", {"path": "a.py"}))
_audit = _pair.get_tool_call_records()
_recs = TD.records()
print(f"  审计链 : {[(r.tool_name, r.input, r.success) for r in _audit]}")
print(f"  摘要   : {_recs}")
check("摘要每一条都能在审计链里找到**同一次**调用",
      len(_recs) == len(_audit) == 1
      and _recs[0][0] == _audit[0].tool_name
      and _recs[0][1] == _audit[0].input)

# ══════════════════════════════════════════════════════════════════════
rule("汇总")
# ══════════════════════════════════════════════════════════════════════

_bad = _OK.count(False)
print(f"  通过 {_OK.count(True)} / {len(_OK)} 项" + (f"，**失败 {_bad} 项**" if _bad else ""))
print(f"  临时目录（零副作用，可删）: {TMP}")
sys.exit(1 if _bad else 0)
