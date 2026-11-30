"""引用注入：人类引用「系统消息」⇒ 才注入模型（docs/design/gateway.md §8.1）。

三条验收对应三组断言：

① **系统消息打标**（``shepherd.gateway.system_message_log`` + 投递层钩子）
   —— 网关发出的消息登记 ``message_id``；人类消息不经投递层 ⇒ 永不登记。
   登记表有 **TTL 过期 + 容量上限**（不无限增长），且**失败静默**（不影响投递）。

② **入站解析**：``parent_id`` 存在 ∧ 被引用消息在登记表里 ⇒ 走引用注入；
   其余（无 parent_id / 不在表里 / 已过期）⇒ 按普通回复处理，**不额外注入、不报错**。

③ **引用注入带角色标记**：文案走 ``inject.quote_*``（注入通道命名空间），
   随注入块经唯一入口 ``_prepend_user_message``，并落**注入留痕**
   （可回放「当时模型看到了什么」）。

阴性对照：人类**不引用**、仅普通发消息 ⇒ 无系统消息被注入（第 ② 组用例）。
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from shepherd.gateway.adapter_base import SendResult
from shepherd.gateway.delivery import (
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    DeliveryEngine,
)
from shepherd.gateway.system_message_log import (
    ENV_DB_PATH,
    MAX_ROWS,
    SNIPPET_LIMIT,
    TTL_SECONDS,
    count,
    ensure_schema,
    is_system_message,
    lookup,
    prune,
    record_outbound,
)
from shepherd.locales import LocaleManager, flatten_keys

REPO = Path(__file__).resolve().parents[1]
RUN_FEISHU = REPO / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

#: 真实系统消息原文（框架事件形态 —— 就是「建后 4 秒被归档」事故里那条）
FRAMEWORK_EVENT_TEXT = (
    "🗂️ 已自动创建需求（框架事件）\n"
    "· 名称：归档这个story（story-b483744f）\n"
    "· 流程：ops-flow（3 个阶段）\n"
    "· ⚠️ 已接管本会话焦点\n"
    "· 若不需要：回复「归档」即撤销"
)
FRAMEWORK_EVENT_ID = "om_x100b65e890af38acb2938ae6c5ca2d2"
HUMAN_MSG_ID = "om_x100b65e8909df8a8b2eb8f8c944cb58"
CHAT_ID = "oc_TEST_HUMAN_CHAT"


# ── 载入 run_feishu.py 的函数/常量（模块级 WS 依赖不拉起）──────────────
def _module_funcs(tree: ast.Module) -> dict[str, ast.AST]:
    return {
        n.name: n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _load(*names: str, extra_ns: dict | None = None) -> dict:
    """把 run_feishu.py 里的函数/常量提取进同一命名空间（同 docs/design/learning-loop.md 的手法）。"""
    body = []
    for name in names:
        node = next(
            (
                n
                for n in TREE.body
                if (isinstance(n, ast.FunctionDef) and n.name == name)
                or (
                    isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)
                )
            ),
            None,
        )
        if node is None:
            raise NameError(f"{name} not found in {RUN_FEISHU}")
        body.append(node)
    ns = {"print": print, **(extra_ns or {})}
    exec(compile(ast.Module(body=body, type_ignores=[]), "<rf:quote>", "exec"), ns)
    return ns


_BLOCK_NS_NAMES = (
    "_INJECT_MARKER_OPEN_FALLBACK",
    "_INJECT_MARKER_CLOSE_FALLBACK",
    "_inject_markers",
    "_inject_channel_note",
    "_build_injected_block",
    "_build_story_bound_injection",
)

_QUOTE_NS_NAMES = (
    "_QUOTED_SYSTEM_SNIPPET_LIMIT",
    "_QUOTE_HEADER_FALLBACK",
    "_QUOTE_BODY_FALLBACK",
    "_quoted_system_message_id",
    "_quoted_system_locale_text",
    "_build_quoted_system_injection",
)


def _quote_ns(*, locale: str | None = "zh") -> dict:
    extra: dict = {}
    if locale:
        extra["reporter"] = SimpleNamespace(locales=LocaleManager(locale))
    return _load(*_QUOTE_NS_NAMES, extra_ns=extra)


def _prepend_ns(user_text: str) -> dict:
    return _load(
        "_prepend_user_message",
        *_BLOCK_NS_NAMES,
        *_QUOTE_NS_NAMES,
        extra_ns={
            "json": json,
            "reporter": SimpleNamespace(locales=LocaleManager("zh")),
            "_feishu_build_mentions_map": lambda ev: {},
            "_feishu_extract_text": lambda content, mtype, mentions: user_text,
        },
    )


def _raw_event(*, parent_id: str = "", user_text: str = "看下这个需求") -> dict:
    message: dict = {
        "message_id": "om_inbound_1",
        "chat_id": CHAT_ID,
        "chat_type": "dm",
        "content": json.dumps({"text": user_text}),
        "message_type": "text",
    }
    if parent_id:
        message["parent_id"] = parent_id
    return {"event": {"message": message, "sender": {"sender_id": {"open_id": "ou_1"}}}}


#: 入库登记要用的「临时运行时库」路径由 conftest 的 autouse fixture 隔离
@pytest.fixture
def runtime_db(tmp_path, monkeypatch) -> str:
    path = str(tmp_path / "runtime-test" / "runtime.db")
    monkeypatch.setenv(ENV_DB_PATH, path)
    return path


# ── ① 登记表：打标 / 过期 / 容量 / 静默失败 ────────────────────────────
class TestSystemMessageRegistry:
    def test_recorded_message_is_recognised(self, tmp_path):
        db = str(tmp_path / "rt.db")
        assert record_outbound(
            CHAT_ID, [FRAMEWORK_EVENT_ID], kind=KIND_FRAMEWORK_EVENT, text=FRAMEWORK_EVENT_TEXT, db_path=db
        ) == 1
        rec = lookup(FRAMEWORK_EVENT_ID, db_path=db)
        assert rec is not None
        assert rec["chat_id"] == CHAT_ID
        assert rec["kind"] == KIND_FRAMEWORK_EVENT
        assert rec["snippet"] == FRAMEWORK_EVENT_TEXT
        assert is_system_message(FRAMEWORK_EVENT_ID, db_path=db) is True

    def test_unknown_message_is_not_system_message(self, tmp_path):
        db = str(tmp_path / "rt.db")
        ensure_schema(db)
        assert lookup("om_never_sent", db_path=db) is None
        assert is_system_message("om_never_sent", db_path=db) is False
        assert is_system_message("", db_path=db) is False

    def test_human_message_never_gets_tagged(self, tmp_path):
        """人类消息是入站，不经投递层 ⇒ 登记表里永远查不到它。"""
        db = str(tmp_path / "rt.db")
        record_outbound(CHAT_ID, [FRAMEWORK_EVENT_ID], text="sys", db_path=db)
        assert is_system_message(HUMAN_MSG_ID, db_path=db) is False

    def test_expired_record_is_treated_as_absent(self, tmp_path):
        """过期 ⇒ 「不在表里」⇒ 调用方降级为普通回复（不报错）。"""
        db = str(tmp_path / "rt.db")
        record_outbound(CHAT_ID, [FRAMEWORK_EVENT_ID], text="sys", db_path=db, now=1_000_000.0)
        assert lookup(FRAMEWORK_EVENT_ID, db_path=db, now=1_000_000.0 + TTL_SECONDS - 1) is not None
        assert lookup(FRAMEWORK_EVENT_ID, db_path=db, now=1_000_000.0 + TTL_SECONDS + 1) is None

    def test_prune_removes_expired_rows(self, tmp_path):
        db = str(tmp_path / "rt.db")
        now = 2_000_000.0
        record_outbound(CHAT_ID, ["om_old"], text="old", db_path=db, now=now - TTL_SECONDS - 10)
        record_outbound(CHAT_ID, ["om_new"], text="new", db_path=db, now=now)
        assert count(db_path=db) == 2
        assert prune(db_path=db, now=now, force=True) >= 1
        assert count(db_path=db) == 1
        assert is_system_message("om_new", db_path=db, now=now) is True

    def test_prune_enforces_capacity_cap(self, tmp_path, monkeypatch):
        """容量上限：超出即淘汰最旧（表有界 —— 不无限增长）。"""
        import shepherd.gateway.system_message_log as sml

        db = str(tmp_path / "rt.db")
        monkeypatch.setattr(sml, "MAX_ROWS", 3)
        now = 3_000_000.0
        for i in range(6):
            record_outbound(CHAT_ID, [f"om_{i}"], text=f"m{i}", db_path=db, now=now + i)
        prune(db_path=db, now=now + 10, force=True)
        assert count(db_path=db) == 3
        # 保留的是最新的三条
        assert is_system_message("om_5", db_path=db, now=now + 10) is True
        assert is_system_message("om_0", db_path=db, now=now + 10) is False
        assert MAX_ROWS >= 100  # 真实上限（防误改小）

    def test_snippet_is_truncated(self, tmp_path):
        db = str(tmp_path / "rt.db")
        record_outbound(CHAT_ID, ["om_long"], text="x" * (SNIPPET_LIMIT + 50), db_path=db)
        rec = lookup("om_long", db_path=db)
        assert rec is not None
        assert len(rec["snippet"]) == SNIPPET_LIMIT + 1  # +1 = 省略号

    def test_failures_are_silent(self, tmp_path):
        """登记/查询失败绝不抛出（旁路语义）。"""
        broken = str(tmp_path / "a_file" / "nested" / "rt.db")
        Path(broken).parent.parent.write_text("not a dir")  # 让 mkdir 失败
        assert record_outbound(CHAT_ID, ["om_x"], text="t", db_path=broken) == 0
        assert lookup("om_x", db_path=broken) is None
        assert count(db_path=broken) == 0

    def test_empty_ids_are_ignored(self, tmp_path):
        db = str(tmp_path / "rt.db")
        assert record_outbound(CHAT_ID, [], text="t", db_path=db) == 0
        assert record_outbound(CHAT_ID, ["", None], text="t", db_path=db) == 0
        assert count(db_path=db) == 0


# ── ① 投递层打标：出站成功才登记 ──────────────────────────────────────
class _FakeAdapter:
    def __init__(self, platform: str = "feishu", ok: bool = True) -> None:
        self._platform = platform
        self._ok = ok
        self.sent: list[tuple] = []

    def platform_name(self) -> str:
        return self._platform

    async def send_message(self, target, content, msg_type="text"):
        self.sent.append((target, content, msg_type))
        if not self._ok:
            return SendResult(success=False, error="simulated failure")
        return SendResult(success=True, message_id=f"om_sent_{len(self.sent)}")


class TestDeliveryLayerTagging:
    @pytest.mark.asyncio
    async def test_successful_feishu_send_is_tagged(self, runtime_db):
        engine = DeliveryEngine()
        adapter = _FakeAdapter()
        results = await engine.deliver(
            adapter, CHAT_ID, FRAMEWORK_EVENT_TEXT, kind=KIND_FRAMEWORK_EVENT
        )
        assert results and results[0].success
        rec = lookup("om_sent_1")
        assert rec is not None
        assert rec["chat_id"] == CHAT_ID
        assert rec["kind"] == KIND_FRAMEWORK_EVENT
        assert FRAMEWORK_EVENT_TEXT.replace("（框架事件）", "") in rec["snippet"]

    @pytest.mark.asyncio
    async def test_failed_send_is_not_tagged(self, runtime_db):
        engine = DeliveryEngine()
        await engine.deliver(_FakeAdapter(ok=False), CHAT_ID, FRAMEWORK_EVENT_TEXT)
        assert count() == 0

    @pytest.mark.asyncio
    async def test_non_feishu_platform_is_not_tagged(self, runtime_db):
        """非飞书平台没有 parent_id 概念 ⇒ 不打标。"""
        engine = DeliveryEngine()
        await engine.deliver(_FakeAdapter(platform="flute"), CHAT_ID, "hello")
        assert count() == 0

    @pytest.mark.asyncio
    async def test_tagging_failure_does_not_break_delivery(self, runtime_db, monkeypatch):
        import shepherd.gateway.system_message_log as sml

        def _boom(*a, **kw):
            raise RuntimeError("registry down")

        monkeypatch.setattr(sml, "record_outbound", _boom)
        engine = DeliveryEngine()
        adapter = _FakeAdapter()
        results = await engine.deliver(adapter, CHAT_ID, "正文", kind=KIND_RESPONSE)
        assert results[0].success and adapter.sent, "登记失败绝不能影响投递"


# ── ② 入站解析：parent_id ∧ 在表里 ⇒ 走引用注入 ────────────────────────
class TestInboundQuoteDetection:
    def test_no_parent_id_means_no_quote_injection(self, runtime_db):
        ns = _quote_ns()
        record_outbound(CHAT_ID, [FRAMEWORK_EVENT_ID], text=FRAMEWORK_EVENT_TEXT)
        assert ns["_quoted_system_message_id"](_raw_event()) == ""

    def test_quoted_human_message_is_not_a_system_message(self, runtime_db):
        """阴性对照：引用的是人类消息 ⇒ 不额外注入（按普通回复处理）。"""
        ns = _quote_ns()
        record_outbound(CHAT_ID, [FRAMEWORK_EVENT_ID], text=FRAMEWORK_EVENT_TEXT)
        assert ns["_quoted_system_message_id"](_raw_event(parent_id=HUMAN_MSG_ID)) == ""

    def test_quoted_system_message_hits(self, runtime_db):
        ns = _quote_ns()
        record_outbound(CHAT_ID, [FRAMEWORK_EVENT_ID], text=FRAMEWORK_EVENT_TEXT)
        assert (
            ns["_quoted_system_message_id"](_raw_event(parent_id=FRAMEWORK_EVENT_ID))
            == FRAMEWORK_EVENT_ID
        )

    def test_expired_quoted_system_message_degrades_silently(self, runtime_db):
        """边界：被引用的系统消息不在表里（过期）⇒ 降级普通处理，不报错。"""
        ns = _quote_ns()
        record_outbound(
            CHAT_ID, [FRAMEWORK_EVENT_ID], text=FRAMEWORK_EVENT_TEXT,
            now=1_000_000.0,  # 早已过期
        )
        assert ns["_quoted_system_message_id"](_raw_event(parent_id=FRAMEWORK_EVENT_ID)) == ""

    def test_malformed_event_degrades_silently(self, runtime_db):
        ns = _quote_ns()
        assert ns["_quoted_system_message_id"]({}) == ""
        assert ns["_quoted_system_message_id"]({"event": None}) == ""

    def test_process_message_wires_quote_part_into_prefix_parts(self):
        """源码级：引用段由 ``_process_message`` 收进 ``prefix_parts``（唯一注入入口）。"""
        fn = _module_funcs(TREE)["_process_message"]
        appends = [
            c
            for c in ast.walk(fn)
            if isinstance(c, ast.Call)
            and isinstance(c.func, ast.Attribute)
            and c.func.attr == "append"
            and isinstance(c.func.value, ast.Name)
            and c.func.value.id == "prefix_parts"
        ]
        names = {
            n.id
            for a in appends
            for n in ast.walk(a)
            if isinstance(n, ast.Name)
        }
        assert "_build_quoted_system_injection" in names, (
            "引用段必须进 prefix_parts（⇒ 成块 + 落审计 + 唯一入口 _prepend_user_message）"
        )
        assert "_quoted_system_id" in names
        # 判据：`_quoted_system_id = _quoted_system_message_id(raw)`（先取证再注入）
        assigns = [
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.Assign)
            and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Name)
            and n.targets[0].id == "_quoted_system_id"
        ]
        assert any(
            isinstance(a.value, ast.Call) and getattr(a.value.func, "id", "") == "_quoted_system_message_id"
            for a in assigns
        ), "引用段必须由 _quoted_system_message_id(raw) 判定后生成"
        # 认不出来（判据为空串）⇒ 不注入
        guards = [
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.If)
            and isinstance(n.test, ast.Name)
            and n.test.id == "_quoted_system_id"
        ]
        assert guards, "引用段必须有 `if _quoted_system_id:` 守卫（无命中 ⇒ 不注入）"


# ── ③ 引用注入形态：角色标记 + 用户原文在块外 + 注入留痕 ────────────────
class TestQuotedInjectionShape:
    def test_part_carries_role_marker_and_quoted_text(self, runtime_db):
        ns = _quote_ns()
        lm = LocaleManager("zh")
        record_outbound(CHAT_ID, [FRAMEWORK_EVENT_ID], text=FRAMEWORK_EVENT_TEXT)
        part = ns["_build_quoted_system_injection"](FRAMEWORK_EVENT_ID)
        assert part.startswith(lm.t("inject.quote_header"))
        assert "不是用户发言" in part, "必须标明角色（否则模型会当成自己的系统指令）"
        assert lm.t("inject.quote_body", text="X")[:4] in part
        assert "🗂️ 已自动创建需求（框架事件）" in part
        assert "回复「归档」即撤销" in part, "被引用原文必须完整可见（模型要能看懂引用的是什么）"

    def test_part_is_empty_when_record_missing(self, runtime_db):
        ns = _quote_ns()
        assert ns["_build_quoted_system_injection"]("om_never_sent") == ""
        assert ns["_build_quoted_system_injection"]("") == ""

    def test_snippet_is_capped(self, runtime_db):
        ns = _quote_ns()
        record_outbound(CHAT_ID, ["om_huge"], text="长" * 3000)
        part = ns["_build_quoted_system_injection"]("om_huge")
        body = part.split("\n", 1)[1]
        assert len(body) <= ns["_QUOTED_SYSTEM_SNIPPET_LIMIT"] + len("被引用（系统消息）：") + 2

    def test_block_marker_wraps_quote_and_user_text_stays_outside(self, runtime_db):
        """实测：注入块（含引用段）在前，用户原文逐字在后且**不**夹进标记块。"""
        ns = _prepend_ns("看下这条：为什么归档了？")
        lm = LocaleManager("zh")
        record_outbound(CHAT_ID, [FRAMEWORK_EVENT_ID], text=FRAMEWORK_EVENT_TEXT)
        qid = ns["_quoted_system_message_id"](_raw_event(parent_id=FRAMEWORK_EVENT_ID))
        assert qid == FRAMEWORK_EVENT_ID
        part = ns["_build_quoted_system_injection"](qid)
        block = ns["_build_injected_block"]([part])
        assert block.startswith(lm.t("inject.marker_open"))
        assert block.rstrip().endswith(lm.t("inject.marker_close"))
        assert lm.t("inject.quote_header") in block
        raw = _raw_event(parent_id=FRAMEWORK_EVENT_ID)
        ns["_prepend_user_message"](raw, [block])
        text = json.loads(raw["event"]["message"]["content"])["text"]
        assert text.startswith(block)
        assert text.index(block) < text.index("为什么归档了？"), "用户原文必须在注入块之后"
        assert "为什么归档了？" not in block, "用户的话不得夹进标记块"

    def test_locale_fallback_keeps_the_role_marker(self, runtime_db):
        ns = _quote_ns(locale=None)  # reporter 不存在 ⇒ 走兜底常量
        record_outbound(CHAT_ID, [FRAMEWORK_EVENT_ID], text=FRAMEWORK_EVENT_TEXT)
        part = ns["_build_quoted_system_injection"](FRAMEWORK_EVENT_ID)
        assert part.startswith(ns["_QUOTE_HEADER_FALLBACK"])
        assert "不是用户发言" in part

    def test_quote_copy_lives_in_inject_namespace_only(self):
        """文案铁律：引用段文案只在 inject.*（人类侧 commands.* 无对应键）。"""
        inject = _locale_keys("inject")
        commands = _locale_keys("commands")
        assert {"inject.quote_header", "inject.quote_body"} <= inject
        assert not [k for k in commands if "quote" in k]
        # 中英双基准
        assert _locale_keys("inject", lang="en") == inject

    def test_audit_records_the_block_with_quote_tag(self, runtime_db, monkeypatch):
        """④ 注入留痕：可回放「当时模型看到了什么」，且引用来源可筛（tag=quote）。"""
        fake = _FakeAudit()
        stub = ModuleType("shepherd.security.audit")
        stub.create_audit_logger = lambda: fake  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "shepherd.security.audit", stub)
        ns = _load("_injection_audit", extra_ns={"_INJECTION_AUDIT": None})
        qns = _quote_ns()
        record_outbound(CHAT_ID, [FRAMEWORK_EVENT_ID], text=FRAMEWORK_EVENT_TEXT)
        part = qns["_build_quoted_system_injection"](FRAMEWORK_EVENT_ID)
        block = _load(*_BLOCK_NS_NAMES, extra_ns={"reporter": SimpleNamespace(locales=LocaleManager("zh"))})[
            "_build_injected_block"
        ]([part])
        ns["_injection_audit"](CHAT_ID, block, "quote")
        assert len(fake.calls) == 1
        call = fake.calls[0]
        assert call["decision_type"] == "prompt_injection"
        assert "tag=quote" in call["summary"]
        assert "不是用户发言" in call["context_snapshot"]


class _FakeAudit:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def log_decision(self, **kwargs) -> None:
        self.calls.append(kwargs)


def _locale_keys(section: str, lang: str = "zh") -> set[str]:
    import yaml

    data = yaml.safe_load((REPO / f"locales/{lang}.yaml").read_text(encoding="utf-8")) or {}
    return {k for k in flatten_keys(data) if k.startswith(f"{section}.")}


# ── 适配器：引用系统消息时不再裸拼无标记副本 ───────────────────────────
class TestAdapterDoesNotDoubleInject:
    @pytest.mark.asyncio
    async def test_system_quote_is_not_prepended_raw(self, runtime_db, monkeypatch):
        from shepherd.gateway.feishu_adapter import FeishuAdapter

        record_outbound(CHAT_ID, [FRAMEWORK_EVENT_ID], text=FRAMEWORK_EVENT_TEXT)
        adapter = FeishuAdapter(app_id="cli_x", app_secret="sec")

        async def _fetch(mid):
            return FRAMEWORK_EVENT_TEXT

        monkeypatch.setattr(adapter, "_fetch_message_text", _fetch)
        msg = await adapter.extract_message(
            _raw_event(parent_id=FRAMEWORK_EVENT_ID, user_text="看下这个")
        )
        assert "[引用]" not in msg.content, "系统消息引用不得再裸拼（网关侧给带角色标记的引用段）"
        assert msg.reply_to == FRAMEWORK_EVENT_ID
        assert msg.content.strip() == "看下这个"

    @pytest.mark.asyncio
    async def test_human_quote_keeps_existing_behaviour(self, runtime_db, monkeypatch):
        """阴性对照：引用人类消息 ⇒ 保持既有 ``[引用]`` 行为（逐字不变）。"""
        from shepherd.gateway.feishu_adapter import FeishuAdapter

        adapter = FeishuAdapter(app_id="cli_x", app_secret="sec")

        async def _fetch(mid):
            return "人类说的上一句"

        monkeypatch.setattr(adapter, "_fetch_message_text", _fetch)
        msg = await adapter.extract_message(
            _raw_event(parent_id=HUMAN_MSG_ID, user_text="看下这个")
        )
        assert msg.content.startswith("[引用] 人类说的上一句")
        assert msg.content.endswith("看下这个")
