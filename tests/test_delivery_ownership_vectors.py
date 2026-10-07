"""牧笛「投递归属」· **跨实现一致性向量** —— 宿主框架这一侧跑同一份清单。

向量清单的真源**不在本仓**：它在牧笛仓库的 ``tests/delivery_ownership_vectors.py``
（协议侧是两侧共同的上游 ⇒ 不存在「各自按自己的理解写一套测试」导致的分叉）。
本文件只做一件事：把那份清单喂给**本仓的收尾模块 + 工具层**，一条不许少、一条不许放宽。

宿主接口的翻译（本仓两个面）：

  · 声明 / 单一写者 / 可见面 → ``shepherd.flute_closure``
  · 直发闸（闭合型本地拒绝）→ ``shepherd.tools.send_message._send_flute``

判据：清单里属于本侧的每一条向量都要跑（条数对得上），失败信息指到条款 / 指标 / 差异。
找不到清单（例如 CI 上没有并列的牧笛仓库）⇒ **skip**，并给出设置路径的环境变量名。

跑法：``pytest tests/test_delivery_ownership_vectors.py -q``；
清单位置可用 ``FLUTE_PROTOCOL_VECTORS`` 指定（绝对路径）。
"""
from __future__ import annotations

import asyncio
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

from pathlib import Path as _Path  # noqa: F401  (保持与既有测试同款导入面)

VECTORS_FILE = "delivery_ownership_vectors.py"


def _load_vectors():
    """从牧笛仓库的 tests/ 装载向量清单（环境变量优先，其次并列目录探测）。"""
    candidates = []
    env = os.environ.get("FLUTE_PROTOCOL_VECTORS")
    if env:
        candidates.append(Path(env))
    for base in Path(__file__).resolve().parents:
        candidates.append(base / "shepherd-flute" / "tests" / VECTORS_FILE)
    for candidate in candidates:
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("delivery_ownership_vectors", candidate)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    pytest.skip(
        f"未找到牧笛仓库的向量清单 {VECTORS_FILE}（跨仓一致性测试）—— "
        "把 FLUTE_PROTOCOL_VECTORS 指向它即可运行"
    )


vectors = _load_vectors()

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

    def __init__(self, leg: _UrlOpenSpy):
        self.leg = leg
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
        self._conv = vectors.CONV
        self._att_n = 0          # turn_end 的出站游标（每条向量从 0 起）

    def open_turn(self, conv, inbound_type, *, origin=vectors.PEER_ORIGIN, key=""):
        self._conv = conv
        self._seq += 1
        send_message._conversation_by_target[TARGET] = conv
        opening = tuple(getattr(flute_closure, "ROUND_OPENING_TYPES",
                                ("task", "request", "query", "feedback", "reply")))
        if inbound_type in opening:
            flute_closure.note_open(TARGET, conversation_id=conv)
        return {"receipt": {}}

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


@pytest.fixture
def driver(_no_real_network):
    return ShepherdDriver(_no_real_network)


# ══════════════════════════════════════════════════════════════════════
# 判据 · The verdict
# ══════════════════════════════════════════════════════════════════════


def test_the_whole_vector_list_runs_on_the_host_side(driver):
    """清单里属于本侧的每一条向量都要跑，且全绿（失败指到条款 / 指标 / 差异）。"""
    expected = vectors.vectors_for("shepherd")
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


def test_the_declared_divergences_really_exist_on_this_side(driver):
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
