"""牧笛出站「交付闭合」留痕 + 类型继承**行为不变**（交付闭合留痕）。

**背景**：`request` 的回复只能是 `feedback` / `deliver`。框架层自动继承时**按交付闭合**
（`deliver` = 终态）。此前闭合那一刻**没有任何提示** —— 一方把「请确认」写进了交付、
或本方其实还想澄清，消息已按终态发出 ⇒ 对端按协议**回不了**（提问悬空）。

**本文件钉两件事**：

1. **留痕**：闭合那一刻 stdout 有一行可见提示（含 `已按交付闭合` + `feedback`）。
2. **行为不变（反证）**：自动继承的 `last_inbound_type → 实际 msg_type` 映射**逐类一致**
   —— 留痕是纯粹的**加法**，不改变类型选择。映射表在本文件里显式写死：
   把 `_SELECTION` 里的期望值改掉、或改坏 `send_message` 的继承分支，本文件必须报红。
   同一张表在**改动前**的代码上也跑过（`git stash` 反证，见提交说明）：逐类相同。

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

    def post(self, url, json=None, timeout=None):  # noqa: ANN001
        self._captured.append({"url": url, "body": json})
        return _FakeCtx(self._resp)


# ── 改前/改后**同一张**继承表（显式写死，值来自改动前的行为）──────────────
#   判据：`send_message` 的开头四分支
#     query → answer ｜ deliver/done（终态）→ chat ｜ request → deliver ｜ 其余 → 原样继承
_SELECTION = [
    ("chat", "chat"),
    ("task", "task"),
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
    "last", ["chat", "task", "feedback", "reply", "query", "answer", "deliver", "done"]
)
async def test_no_closure_trace_for_other_types(adapter, capsys, last):
    """非 `request` 的类型继承**一行提示都不打**（留痕不得变成背景噪声）。"""
    adapter._last_inbound_type = last
    await adapter.send_message("peer-b", "hi")

    assert "已按交付闭合" not in capsys.readouterr().out
