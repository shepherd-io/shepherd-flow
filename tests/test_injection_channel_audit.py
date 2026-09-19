"""通道审计 · Channel audit: 注入（→模型）与出站（→人类）文案键不得相交。

契约 · Contract
--------------
裁定：**网关发给智能体的消息** 与 **发给智能体租户（人类）的消息** 必须是分开的
—— 规避「本是给人类的提示信息，结果提示给了智能体」。两条通道物理上已分开，
**文案层也必须分开**（否则同一句话会同时出现在两条通道里，语义必然打架）：

- 出站 → 人类：``_deliver_out`` / ``_deliver_out_async``（投递层）＋ 其
  fire-and-forget 包装 ``_send_busy_ack``；文案键位 ``commands.*``。
- 注入 → 模型：``_build_injected_block`` ⇒ ``_prepend_user_message``（user 消息前缀
  强通道，模型必见）；文案键位 ``inject.*``。

断言（源码级 AST，不靠「函数存在」——函数在但用错键一样红）：

1. 两条通道的 locale 键集合**交集为空**（正反两向）。
2. 注入通道**只**引用 ``inject.*`` —— 出现 ``commands.*`` / ``story.*`` / ``loop.*`` 即红
   （那正是事故形态）。
3. ``commands.story_bound``（人类侧文案，含「撤销入口」）**只在出站集合**里、
   **不在**注入集合里 —— 它是「同一条文案两个用途」的典型，必须拆成两条
   （↔ 模型侧 ``inject.story_bound``）。
4. locales 契约：``inject.*`` 键集合 == 代码注入通道实际引用的键集合
   （无非死键、无缺键），且 zh/en 同步。
5. 阴性对照：把注入生产者换成引用 ``commands.*`` 键 ⇒ 交集断言必须变红
   （证明这套审计真抓得住「给人看的提示被注入给模型」）。

上游事故：「Story 建后 4 秒被归档」—— 注入块裸拼进 user 文本、无来源标记，文案
又形如「回复归档即撤销」⇒ 模型把系统上下文读成用户指令。本文件的 1/2/3 是结构防线。
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import yaml

from shepherd.locales import LocaleManager, flatten_keys

REPO = Path(__file__).resolve().parents[1]
RUN_FEISHU = REPO / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

#: 出站投递层（人可见）—— 含 fire-and-forget 包装 ``_send_busy_ack``
OUTBOUND_SINKS = frozenset({"_deliver_out", "_deliver_out_async", "_send_busy_ack"})
#: 注入块包装函数（模型可见）
INJECT_BLOCK_BUILDER = "_build_injected_block"
#: 注入通道唯一允许的键位前缀
INJECT_PREFIX = "inject."


# ── AST 通道枚举 · Channel enumeration ────────────────────────────────

def _module_funcs(tree: ast.Module) -> dict[str, ast.AST]:
    out: dict[str, ast.AST] = {}
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out[n.name] = n
    return out


def _call_name(node: ast.AST) -> str:
    """调用名：``f(...)`` → f，``x.y(...)`` → y；非调用 → 空串。"""
    if not isinstance(node, ast.Call):
        return ""
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return ""


def _called_names(node: ast.AST) -> set[str]:
    """节点内出现的全部调用名（含 ``prefix_parts.append`` 的 ``append``）。"""
    return {name for c in ast.walk(node) if (name := _call_name(c))}


def _locale_keys(node: ast.AST) -> set[str]:
    """收集 ``t("key", …)`` / ``reporter.locales.t("key", …)`` 的键字面量。"""
    keys: set[str] = set()
    for c in ast.walk(node):
        if not isinstance(c, ast.Call) or not c.args or _call_name(c) != "t":
            continue
        first = c.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            keys.add(first.value)
    return keys


def _assigned_values(fn: ast.AST) -> dict[str, ast.AST]:
    """函数内 ``name = <expr>`` 的简单赋值（用于把 ``story_ctx`` 跟到生产者）。"""
    out: dict[str, ast.AST] = {}
    for n in ast.walk(fn):
        if (
            isinstance(n, ast.Assign)
            and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Name)
        ):
            out[n.targets[0].id] = n.value
    return out


def _expand(expr: ast.AST, assignments: dict[str, ast.AST], depth: int = 3) -> set[str]:
    """表达式内的调用名 + 裸 Name 指向的赋值右侧（限深展开，够用且不会跑飞）。"""
    names = _called_names(expr)
    if depth <= 0:
        return names
    for n in ast.walk(expr):
        if isinstance(n, ast.Name) and n.id in assignments:
            names |= _expand(assignments[n.id], assignments, depth - 1)
    return names


def _local_text_assemblies(fn: ast.AST) -> dict[str, list[ast.AST]]:
    """函数内 ``xs.append(<expr>)`` 的文本拼装 · Local list assembly.

    覆盖「先 ``parts.append(t("key"))`` 再 ``_deliver_out(chat, "\\n".join(parts))``」
    这类间接出站路径（否则这些键会漏出出站集合，审计强度打折）。
    """
    out: dict[str, list[ast.AST]] = {}
    for c in ast.walk(fn):
        if (
            isinstance(c, ast.Call)
            and isinstance(c.func, ast.Attribute)
            and c.func.attr == "append"
            and isinstance(c.func.value, ast.Name)
            and c.args
        ):
            out.setdefault(c.func.value.id, []).append(c.args[0])
    return out


def _keys_from_expr(
    expr: ast.AST,
    assignments: dict[str, ast.AST],
    assemblies: dict[str, list[ast.AST]],
    depth: int = 3,
) -> set[str]:
    """表达式里的 locale 键（含 ``xs.append`` 拼装与 ``x = <expr>`` 赋值展开）。"""
    keys = _locale_keys(expr)
    if depth <= 0:
        return keys
    for n in ast.walk(expr):
        if not isinstance(n, ast.Name):
            continue
        for seg in assemblies.get(n.id, []):
            keys |= _keys_from_expr(seg, assignments, assemblies, depth - 1)
        if n.id in assignments:
            keys |= _keys_from_expr(assignments[n.id], assignments, assemblies, depth - 1)
    return keys


def _closure(seeds: set[str], funcs: dict[str, ast.AST]) -> set[str]:
    """模块内函数的传递闭包（只跟本模块函数；外部调用忽略）。"""
    seen: set[str] = set()
    stack = list(seeds)
    while stack:
        name = stack.pop()
        if name in seen or name not in funcs:
            continue
        seen.add(name)
        stack.extend(_called_names(funcs[name]))
    return seen


def _inject_sources(tree: ast.Module, fn_name: str = "_process_message"):
    """注入内容生产者 + 注入侧内联键 · Injection producers & inline keys.

    返回 ``(函数名种子, 内联键)``：种子用于展开「谁生产了注入内容」，
    内联键覆盖「键直接写在注入块的调用实参里」的情形。
    """
    roots: set[str] = {INJECT_BLOCK_BUILDER}
    keys: set[str] = set()
    fn = _module_funcs(tree).get(fn_name)
    if fn is None:
        return roots, keys
    assigns = _assigned_values(fn)
    assemblies = _local_text_assemblies(fn)
    for c in ast.walk(fn):
        if not isinstance(c, ast.Call):
            continue
        target = c.func
        is_prefix_append = (
            isinstance(target, ast.Attribute)
            and target.attr == "append"
            and isinstance(target.value, ast.Name)
            and target.value.id == "prefix_parts"
        )
        if not (is_prefix_append or _call_name(c) == INJECT_BLOCK_BUILDER):
            continue
        for arg in c.args:
            keys |= _keys_from_expr(arg, assigns, assemblies)
            roots |= _expand(arg, assigns)
    return roots, keys


def _outbound_sources(tree: ast.Module):
    """出站内容生产者 + 出站侧内联键 · Outbound text producers & inline keys.

    ``_send_busy_ack(chat_id, text)`` 把 ``text`` 透传给 ``_deliver_out`` ⇒ 回溯到
    调用方同一位置的实参（否则 ``commands.busy_*`` 会漏出集合）。
    """
    funcs = _module_funcs(tree)
    roots: set[str] = set()
    keys: set[str] = set()
    passthrough: set[tuple[str, int]] = set()
    for fname, fn in funcs.items():
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = [a.arg for a in fn.args.args]
        assigns = _assigned_values(fn)
        assemblies = _local_text_assemblies(fn)
        for c in ast.walk(fn):
            if _call_name(c) not in OUTBOUND_SINKS or len(c.args) < 2:
                continue
            arg = c.args[1]
            if isinstance(arg, ast.Name) and arg.id in params:
                passthrough.add((fname, params.index(arg.id)))
                continue
            keys |= _keys_from_expr(arg, assigns, assemblies)
            roots |= _expand(arg, assigns)
    for _fname, fn in funcs.items():
        assigns = _assigned_values(fn)
        assemblies = _local_text_assemblies(fn)
        for c in ast.walk(fn):
            if not isinstance(c, ast.Call):
                continue
            for sink_name, idx in passthrough:
                if _call_name(c) == sink_name and len(c.args) > idx:
                    arg = c.args[idx]
                    keys |= _keys_from_expr(arg, assigns, assemblies)
                    roots |= _expand(arg, assigns)
    return roots, keys


def _channel_keys(tree: ast.Module) -> tuple[set[str], set[str]]:
    """返回 ``(注入键集合, 出站键集合)`` · (injection keys, outbound keys)."""
    funcs = _module_funcs(tree)
    i_roots, i_keys = _inject_sources(tree)
    inject_keys: set[str] = set(i_keys)
    for name in _closure(i_roots, funcs):
        inject_keys |= _locale_keys(funcs[name])
    o_roots, o_keys = _outbound_sources(tree)
    outbound_keys: set[str] = set(o_keys)
    for name in _closure(o_roots, funcs):
        outbound_keys |= _locale_keys(funcs[name])
    return inject_keys, outbound_keys


def _locale_subtree(lang: str, section: str) -> set[str]:
    data = yaml.safe_load((REPO / f"locales/{lang}.yaml").read_text(encoding="utf-8")) or {}
    return {k for k in flatten_keys(data) if k.startswith(f"{section}.")}


# ── 通道审计（源码级）· Source-level channel audit ─────────────────────

class TestChannelDisjointness:
    def test_inject_and_outbound_keys_have_empty_intersection(self):
        """① 正反两向：注入键 ∩ 出站键 == ∅（同一条文案不得两个用途）。"""
        inject_keys, outbound_keys = _channel_keys(TREE)
        assert inject_keys, "注入通道必须真的引用 inject.* 文案（否则「通道分离」是空话）"
        assert outbound_keys, "出站通道必须真的引用 commands.* 文案"
        assert inject_keys & outbound_keys == set(), (
            "同一 locale 键同时被注入（→模型）与出站（→人类）使用 ⇒ "
            "本该给人看的提示会提示给智能体。共享键："
            f"{sorted(inject_keys & outbound_keys)}"
        )

    def test_inject_channel_only_uses_inject_namespace(self):
        """② 注入通道只准引用 inject.*（commands./story./loop. 一律红）。"""
        inject_keys, _ = _channel_keys(TREE)
        offenders = sorted(k for k in inject_keys if not k.startswith(INJECT_PREFIX))
        assert offenders == [], f"注入通道引用了非 inject.* 文案：{offenders}"

    def test_story_bound_is_split_into_two_keys(self):
        """③ 人类侧 commands.story_bound / 模型侧 inject.story_bound —— 拆两条。"""
        inject_keys, outbound_keys = _channel_keys(TREE)
        assert "commands.story_bound" in outbound_keys
        assert "commands.story_bound" not in inject_keys
        assert "inject.story_bound" in inject_keys

    def test_inject_keys_match_locales_exactly(self):
        """④ 代码注入通道引用的 inject.* == locales 里声明的 inject.*（无死键/无缺键）。"""
        inject_keys, _ = _channel_keys(TREE)
        declared = _locale_subtree("zh", "inject")
        assert declared, "locales/zh.yaml 缺少 inject.* 键位"
        assert inject_keys == declared, (
            f"注入通道引用与 locales 声明不一致：仅代码有={sorted(inject_keys - declared)}，"
            f"仅 locales 有={sorted(declared - inject_keys)}"
        )
        assert _locale_subtree("en", "inject") == declared, "inject.* zh/en 键位不同步"

    def test_no_commands_key_is_reachable_from_injection(self):
        """③ 反向：出站用的 ``commands.*`` 键**不得**出现在注入路径（全量扫）。"""
        funcs = _module_funcs(TREE)
        inject_closure = _closure(_inject_sources(TREE)[0], funcs)
        leaked: set[str] = set()
        for name in inject_closure:
            leaked |= {k for k in _locale_keys(funcs[name]) if k.startswith("commands.")}
        assert leaked == set(), f"注入路径出现 commands.* 键：{sorted(leaked)}"

    def test_negative_control_shared_key_would_be_detected(self):
        """⑤ 阴性对照：故意让注入生产者引用 commands.story_bound ⇒ 必须被抓出来。"""
        leaky = ast.parse(_LEAKY_SOURCE)
        inject_keys, outbound_keys = _channel_keys(leaky)
        assert inject_keys & outbound_keys == {"commands.story_bound"}
        # 且该共享键确实来自注入侧（证明是「注入引用了出站键」，不是反向）
        assert "commands.story_bound" in inject_keys


#: 阴性对照样本：注入生产者引用人类侧键位（正是被禁的形态）
_LEAKY_SOURCE = '''
def _build_leaky():
    return reporter.locales.t("commands.story_bound", id="x")


def _build_injected_block(parts):
    return "\\n".join(parts)


def _prepend_user_message(raw, parts):
    pass


def _process_message(chat_id):
    prefix_parts = []
    prefix_parts.append(_build_leaky())
    prefix_parts = [_build_injected_block(prefix_parts)]
    _prepend_user_message(None, prefix_parts)


def _notify(chat_id):
    _deliver_out(chat_id, reporter.locales.t("commands.story_bound", id="x"))
'''


# ── 注入块运行时形态 · Runtime shape of the injected block ─────────────

def _load(*names: str, extra_ns: dict | None = None) -> dict:
    """把 run_feishu.py 里的函数/常量提取进同一命名空间（模块级 WS 依赖不拉起）。"""
    body = []
    for name in names:
        node = next(
            (
                n
                for n in TREE.body
                if (
                    isinstance(n, ast.FunctionDef)
                    and n.name == name
                )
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
    exec(compile(ast.Module(body=body, type_ignores=[]), "<rf:inject>", "exec"), ns)
    return ns


_BLOCK_NS_NAMES = (
    "_INJECT_MARKER_OPEN_FALLBACK",
    "_INJECT_MARKER_CLOSE_FALLBACK",
    "_inject_markers",
    "_inject_channel_note",
    "_build_injected_block",
    "_build_story_bound_injection",
)


class TestInjectedBlockShape:
    def _ns(self, *, with_reporter: bool = True, status: str = "in_progress") -> dict:
        extra: dict = {
            "flow_db": SimpleNamespace(
                get_story_opt=lambda sid: SimpleNamespace(id=sid, status=status)
            )
        }
        if with_reporter:
            extra["reporter"] = SimpleNamespace(locales=LocaleManager("zh"))
        return _load(*_BLOCK_NS_NAMES, extra_ns=extra)

    def test_block_is_wrapped_with_boundary_markers_and_channel_note(self):
        """② 注入块 = 边界标记 + 通道说明 + 正文（模型能分清来源）。"""
        ns = self._ns()
        lm = LocaleManager("zh")
        block = ns["_build_injected_block"](["【提示甲】", "【提示乙】"])
        assert block.startswith(lm.t("inject.marker_open"))
        assert block.rstrip().endswith(lm.t("inject.marker_close"))
        assert lm.t("inject.channel_note") in block
        assert "【提示甲】" in block and "【提示乙】" in block
        # 未闭合 / 标记缺失都会让模型回到「分不清来源」的老状态
        assert block.count(lm.t("inject.marker_open")) == 1
        assert block.count(lm.t("inject.marker_close")) == 1

    def test_markers_fall_back_when_locale_unavailable(self):
        """locale 取不到 ⇒ 回落常量标记（强注入通道永不静默失效）。"""
        ns = self._ns(with_reporter=False)
        assert ns["_inject_markers"]() == (
            ns["_INJECT_MARKER_OPEN_FALLBACK"],
            ns["_INJECT_MARKER_CLOSE_FALLBACK"],
        )
        block = ns["_build_injected_block"](["x"])
        assert block.startswith(ns["_INJECT_MARKER_OPEN_FALLBACK"])
        assert block.rstrip().endswith(ns["_INJECT_MARKER_CLOSE_FALLBACK"])

    def test_bound_prefix_block_has_no_human_copy(self):
        """实测形态：绑定注入块 = 标记 + inject.story_bound 事实行 + Story 上下文，
        且**不含**人类侧 commands.story_bound 文案（两条通道文案必须不同）。"""
        ns = self._ns(status="in_progress")
        lm = LocaleManager("zh")
        fact = ns["_build_story_bound_injection"]("story-abc12345")
        assert fact and "story-abc12345" in fact
        block = ns["_build_injected_block"]([fact, "【📋 当前需求单 — 继续执行】"])
        human_copy = lm.t(
            "commands.story_bound", title="验收流水线", id="story-abc12345", status="in_progress"
        )
        assert human_copy not in block
        assert "取消绑定" not in block
        assert lm.t("inject.marker_open") in block

    def test_model_facing_fact_keeps_user_out_of_it(self):
        """④ 模型侧事实行明确「用户没有要求归档/解绑」—— 不给模型归档暗示。"""
        ns = self._ns(status="open")
        fact = ns["_build_story_bound_injection"]("story-Z")
        assert "没有" in fact
        assert "归档" in fact


# ── 单一注入入口 · Single injection entry point ─────────────────────────
# 事故形态之一：注入走「另一条路」直接改写 content（不经 _prepend_user_message），
# 于是绕过边界标记/审计，还把用户原文夹带进自称「不是用户发言」的标记块里。

class TestSingleInjectionEntry:
    """注入块只能由 ``_prepend_user_message`` 拼进 user 消息前缀（唯一入口）。"""

    @staticmethod
    def _assigns(fn: ast.AST) -> list[tuple[str, ast.AST]]:
        """函数内 ``name = value`` / ``name: T = value`` 的 (名字, 右侧)。"""
        out: list[tuple[str, ast.AST]] = []
        for n in ast.walk(fn):
            if (
                isinstance(n, ast.Assign)
                and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
            ):
                out.append((n.targets[0].id, n.value))
            elif (
                isinstance(n, ast.AnnAssign)
                and isinstance(n.target, ast.Name)
                and n.value is not None
            ):
                out.append((n.target.id, n.value))
        return out

    def _prepend_ns(self, user_text: str = "归档这个 story") -> dict:
        return _load(
            "_prepend_user_message",
            *_BLOCK_NS_NAMES,
            extra_ns={
                "json": json,
                "_feishu_build_mentions_map": lambda ev: {},
                "_feishu_extract_text": lambda content, mtype, mentions: user_text,
            },
        )

    def test_user_text_survives_outside_the_marked_block(self):
        """实测：注入块在前、用户原文逐字在后，且**不**被夹进标记块内。"""
        lm = LocaleManager("zh")
        ns = self._prepend_ns()
        block = ns["_build_injected_block"](["【⚠️ 当前会话未绑定 Story】提示正文"])
        raw = {
            "event": {
                "message": {
                    "content": json.dumps({"text": "归档这个 story"}),
                    "message_type": "text",
                }
            }
        }
        ns["_prepend_user_message"](raw, [block])
        text = json.loads(raw["event"]["message"]["content"])["text"]
        assert text.startswith(block), "注入块必须拼在最前（强注入：模型必见）"
        assert "归档这个 story" in text, "用户原文必须逐字保留（不得截断/丢失）"
        assert "归档这个 story" not in block, "用户的话不得夹进「不是用户发言」的标记块"
        assert text.index(block) < text.index("归档这个 story")
        assert raw["event"]["message"]["message_type"] == "text", "统一走 text 通道"
        assert lm.t("inject.marker_open") in text

    def test_process_message_has_no_second_content_rewrite(self):
        """``_process_message`` 内不得再有第二条改写 content 的注入路径。"""
        fn = _module_funcs(TREE)["_process_message"]
        rewrites: list[str] = []
        for n in ast.walk(fn):
            if not isinstance(n, ast.Assign) or len(n.targets) != 1:
                continue
            tgt = n.targets[0]
            if (
                isinstance(tgt, ast.Subscript)
                and isinstance(tgt.slice, ast.Constant)
                and tgt.slice.value in ("content", "message_type", "msg_type")
            ):
                rewrites.append(str(tgt.slice.value))
        assert rewrites == [], (
            "注入必须统一走 _prepend_user_message（唯一入口）；"
            f"发现绕过入口的 content 改写：{rewrites}"
        )

    def test_unbound_story_hint_takes_the_common_entry(self):
        """未绑定 Story 提示同样进 prefix_parts（⇒ 成块 + 落审计 + 唯一入口）。"""
        fn = _module_funcs(TREE)["_process_message"]
        assigns = self._assigns(fn)
        hints = [v for name, v in assigns if name == "_unbound_story_hints"]
        assert hints, "未绑定 Story 提示应收集进 _unbound_story_hints（而不是直接改 content）"
        assert any(
            isinstance(v, ast.List) and not v.elts for v in hints
        ), "_unbound_story_hints 需初始化为空列表（无提示时注入块为空 ⇒ 不注入）"
        assert any(
            isinstance(v, ast.Call)
            and isinstance(v.func, ast.Name)
            and v.func.id == "list"
            and any(isinstance(a, ast.Name) and a.id == "_unbound_story_hints" for a in v.args)
            for name, v in assigns
            if name == "prefix_parts"
        ), "prefix_parts 必须由 _unbound_story_hints 初始化"


# ── 注入留痕（可回放）· Injection audit trail ───────────────────────────

class _FakeAudit:
    """最小审计替身：只记 ``log_decision`` 的调用参数。"""

    def __init__(self, raise_on_log: bool = False) -> None:
        self.calls: list[dict] = []
        self._raise = raise_on_log

    def log_decision(self, **kwargs) -> None:
        if self._raise:
            raise RuntimeError("audit db down")
        self.calls.append(kwargs)


def _audit_ns(fake, monkeypatch, *, init_fails: bool = False) -> dict:
    """把 ``_injection_audit`` 提进命名空间，``create_audit_logger`` 换替身。"""
    stub = ModuleType("shepherd.security.audit")
    if init_fails:
        def _boom():
            raise RuntimeError("no audit db")
        stub.create_audit_logger = _boom  # type: ignore[attr-defined]
    else:
        stub.create_audit_logger = lambda: fake  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "shepherd.security.audit", stub)
    return _load("_injection_audit", extra_ns={"_INJECTION_AUDIT": None})


class TestInjectionAuditTrail:
    """④ 「当时模型看到了什么」可查 —— 注入块原文落 decision_audit。"""

    def test_injected_block_is_recorded_verbatim(self, monkeypatch):
        fake = _FakeAudit()
        ns = _audit_ns(fake, monkeypatch)
        lm = LocaleManager("zh")
        block = f"{lm.t('inject.marker_open')}\n正文\n{lm.t('inject.marker_close')}"
        ns["_injection_audit"]("oc_chat_1", block)
        assert len(fake.calls) == 1
        call = fake.calls[0]
        assert call["decision_type"] == "prompt_injection"
        assert call["session_id"] == "oc_chat_1"
        assert block in call["context_snapshot"], "注入块原文必须可回放"
        assert str(len(block)) in call["summary"]
        # 懒建：第二次调用复用同一审计器（正常路径零建连开销）
        ns["_injection_audit"]("oc_chat_1", block)
        assert ns["_INJECTION_AUDIT"] is not None
        assert len(fake.calls) == 2

    def test_audit_failures_never_break_injection(self, monkeypatch):
        """留痕是旁路：初始化/写入失败都不得影响注入主流程（不抛异常）。"""
        init_failed = _audit_ns(_FakeAudit(), monkeypatch, init_fails=True)
        init_failed["_injection_audit"]("oc_chat_2", "块")
        assert init_failed["_INJECTION_AUDIT"] is None

        log_failed = _audit_ns(_FakeAudit(raise_on_log=True), monkeypatch)
        log_failed["_injection_audit"]("oc_chat_2", "块")  # 写入失败也不抛

    def test_audited_block_is_the_block_that_gets_injected(self):
        """结构性：**先成块再审计** —— 审计的正是模型实际看到的那一块。"""
        fn = _module_funcs(TREE)["_process_message"]
        built: set[str] = set()
        for n in ast.walk(fn):
            if (
                isinstance(n, ast.Assign)
                and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
                and _call_name(n.value) == INJECT_BLOCK_BUILDER
            ):
                built.add(n.targets[0].id)
        assert built, "未找到注入块生产点（_build_injected_block 赋值）"

        audited: set[str] = set()
        fed: set[str] = set()
        for c in ast.walk(fn):
            if not isinstance(c, ast.Call):
                continue
            names = {a.id for a in ast.walk(c) if isinstance(a, ast.Name)}
            if _call_name(c) == "_injection_audit":
                audited |= names & built
            if _call_name(c) == "_prepend_user_message":
                fed |= names & built
                # 经 prefix_parts = [_block] 间接喂入的也要认
                for arg in c.args:
                    if isinstance(arg, ast.Name):
                        for a in ast.walk(fn):
                            if (
                                isinstance(a, ast.Assign)
                                and len(a.targets) == 1
                                and isinstance(a.targets[0], ast.Name)
                                and a.targets[0].id == arg.id
                            ):
                                fed |= {x.id for x in ast.walk(a.value) if isinstance(x, ast.Name)} & built
        assert audited == fed, (
            f"审计与注入的块必须一致（先成块再审计）：审计={sorted(audited)}，注入={sorted(fed)}"
        )
        assert audited, "注入块未落审计 ⇒ 无法回放「当时模型看到了什么」"

