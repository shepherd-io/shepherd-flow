"""牧笛出站「交付闭合」留痕 + 类型继承**行为不变**（交付闭合留痕）。

**背景**：`request` 的回复只能是 `feedback` / `deliver`。框架层自动继承时**按交付闭合**
（`deliver` = 终态）。此前闭合那一刻**没有任何提示** —— 一方把「请确认」写进了交付、
或本方其实还想澄清，消息已按终态发出 ⇒ 对端按协议**回不了**（提问悬空）。

**本文件钉三件事**：

1. **留痕**：闭合那一刻 stdout 有一行可见提示（含 `已按交付闭合` + `feedback`）。
2. **行为不变（反证）**：自动继承的 `last_inbound_type → 实际 msg_type` 映射**逐类一致**
   —— 留痕是纯粹的**加法**，不改变类型选择。映射表在本文件里显式写死：
   把 `_SELECTION` 里的期望值改掉、或改坏 `send_message` 的继承分支，本文件必须报红。
3. **派单回话不回声**：入站 `task` 的回话**不得**原样继承成 `task`（对端会把回话当
   「新派单」接力，任务链无法闭合，且每轮回话新开一个会话）。判据 = `task → deliver`
   （与 `request` 同一闭合形态，含同一行留痕）。既有 `query` / `request` / 终态三支
   **逐字不变**。

出站 HTTP 全部桩掉（不碰真牧笛、不碰飞书桥接）—— 只观察「选了什么 msg_type」。
"""

from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import shepherd.plugins.platforms.flute.adapter as fa  # noqa: E402

# ── 桩：出站 HTTP + 飞书桥接（绝不发真消息）──────────────────────────────


class _FakeResp:
    def __init__(self, status: int = 200, payload: dict | None = None):
        self.status = status
        self._payload = payload if payload is not None else {"id": "m-stub"}

    async def json(self):
        return self._payload

    async def text(self) -> str:
        return json.dumps(self._payload, ensure_ascii=False)


class _FakeCtx:
    """``async with session.post(...) as resp`` 的替身。"""

    def __init__(self, resp: _FakeResp):
        self._resp = resp

    async def __aenter__(self) -> _FakeResp:
        return self._resp

    async def __aexit__(self, *exc) -> bool:
        return False


class _FakeSession:
    def __init__(self, captured: list[dict], resp: _FakeResp):
        self._captured = captured
        self._resp = resp

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    def post(self, url, json=None, timeout=None, headers=None):  # noqa: ANN001
        self._captured.append({"url": url, "body": json, "headers": headers})
        return _FakeCtx(self._resp)


# ── 继承表（显式写死）────────────────────────────────────────────────────
#   判据：`send_message` 的开头五分支
#     query → answer ｜ deliver/done（终态）→ chat ｜ request → deliver
#     ｜ task → deliver ｜ 其余 → 原样继承
#   `task` 行是**本卡的唯一行为改动**（派单回话不得回声）；其余九行与改动前逐类相同。
_SELECTION = [
    ("chat", "chat"),
    ("task", "deliver"),       # ← 派单回话闭合（回声修复点；改动前是 "task"）
    ("request", "deliver"),   # ← 自动闭合点（终态交付）
    ("feedback", "feedback"),
    ("reply", "reply"),
    ("deliver", "chat"),
    ("done", "chat"),
    ("query", "answer"),
    ("answer", "answer"),
    ("", "chat"),             # 空值回落 chat
]


@pytest.fixture
def adapter(monkeypatch):
    captured: list[dict] = []
    monkeypatch.setattr(
        fa.aiohttp, "ClientSession", lambda *a, **kw: _FakeSession(captured, _FakeResp())
    )
    # 🔴 桥接必须桩掉：kanban worker 环境里真桥接会去调飞书（刷屏）
    monkeypatch.setattr(fa, "bridge_to_feishu", lambda *a, **kw: None)
    inst = fa.FluteAdapter(endpoint="http://flute.test", agent_id="shepherd:peer-self")
    inst.captured = captured  # type: ignore[attr-defined]
    return inst


# ── 用例①：行为不变（逐类取值）────────────────────────────────────────────


@pytest.mark.parametrize("last,expected", _SELECTION)
async def test_type_inheritance_mapping_is_unchanged(adapter, last, expected):
    """自动继承的 msg_type 选择**逐类**与改前一致（留痕不得改变行为）。"""
    adapter._last_inbound_type = last
    await adapter.send_message("peer-b", "hi")

    assert adapter.captured, "没有发出请求 —— 桩没接上？"
    assert adapter.captured[-1]["body"]["msg_type"] == expected, (
        f"last={last!r}: msg_type 选择被改变了（期望 {expected!r}）"
    )


# ── 用例②：闭合那一刻有可见留痕 ──────────────────────────────────────────


async def test_request_closure_leaves_a_visible_trace(adapter, capsys):
    """`request → deliver` 闭合时必须留一条可见提示（这正是落点 3 的判据）。"""
    adapter._last_inbound_type = "request"
    await adapter.send_message("peer-b", "结果（含失败）")

    out = capsys.readouterr().out
    assert "已按交付闭合" in out, f"闭合没有留痕：{out!r}"
    assert "deliver" in out, "留痕必须点明闭合成了终态 deliver"
    assert "feedback" in out, "留痕必须给出「想澄清该怎么做」的下一步"


# ── 用例③：留痕只出现在闭合那一刻（不制造噪声）──────────────────────────


@pytest.mark.parametrize(
    "last", ["chat", "feedback", "reply", "query", "answer", "deliver", "done"]
)
async def test_no_closure_trace_for_other_types(adapter, capsys, last):
    """非闭合类型（chat/feedback/reply/query/answer/终态）**一行提示都不打**。

    注：`task` 也走闭合（见用例④）⇒ 不在此表内。
    """
    adapter._last_inbound_type = last
    await adapter.send_message("peer-b", "hi")

    assert "已按交付闭合" not in capsys.readouterr().out


# ── 用例④：派单回话不回声（入站 `task` ⇒ 出站 `deliver` + 留痕）───────────


async def test_task_reply_is_closed_as_deliver_not_echoed(adapter, capsys):
    """入站 `task` 的回话**不得**再是 `task`。

    原样继承 `task` ⇒ 对端把「回话」当成「新派单」接力处理 ⇒ 任务链无法闭合（回声），
    且每轮回话都会新开一个会话。判据：出站必须是终态 `deliver`，并与 `request` 同一
    闭合形态（含同一行留痕）。
    """
    adapter._last_inbound_type = "task"
    await adapter.send_message("peer-b", "S1 已交付（含失败）")

    assert adapter.captured[-1]["body"]["msg_type"] == "deliver", (
        "入站 task 的回话被原样继承成 task ⇒ 对端按新派单接力（回声）"
    )
    out = capsys.readouterr().out
    assert "已按交付闭合" in out, f"task 闭合没有留痕：{out!r}"
    assert "deliver" in out, "留痕必须点明闭合成了终态 deliver"
    assert "feedback" in out, "留痕必须给出「想澄清该怎么做」的下一步"


# ── 用例⑤：回话复用入站会话（会话 id 全程不变）───────────────────────────


async def test_task_reply_reuses_the_inbound_conversation(adapter):
    """入站 `task` 带的 `conversation_id` 必须被回话复用（不得每轮新开一个会话）。

    会话 id 由入站记录下来（适配器置位、工具只读）；`task` 的回话闭合后按
    `deliver` 取「活跃会话」，而不是像 `task` 那样生成新 id。
    """
    from shepherd.tools.send_message import _conversation_by_target

    peer = "shepherd:peer-b"
    _conversation_by_target[peer] = "conv-inbound-1"
    try:
        adapter._last_inbound_type = "task"
        await adapter.send_message(peer, "交付正文")
    finally:
        _conversation_by_target.pop(peer, None)

    assert adapter.captured[-1]["body"]["conversation_id"] == "conv-inbound-1", (
        "回话没有复用入站会话 ⇒ 每轮都新开会话（会话风暴）"
    )
