"""汇总模式 · Summary mode —— 唤醒本体 ⇒ 只总结、不执行（P2 · 设计 §L2）.

## 设计裁定（§L2 原文要点）

    本体被唤醒，是因为**有结果要处理**，而不是因为**有活要干**。

⇒ 唤醒本体的那一次 run 进入**汇总模式**：只做「收敛 / 汇报 / 决策下一步」。

🔴 **不是叫它别做，而是让它做不了** —— 结构性手段：

    不给：``write_file`` ／ ``terminal`` ／ 派发类工具 ／ Story 创建
    只给：读 ＋ 汇报类

## 本文件守的不变式（删掉防线必须报红）

① **判据在载荷里** —— 「这条入站是不是唤醒本体」由**框架**在造消息时写在
   ``raw_payload`` 上（写点唯一）；模型 / 提示词 / 工具参数都影响不了它。
② **收窄是两个面** —— 模型**看不见**（schema 过滤）＋ 硬调也**执行不了**
   （execute 拦截）＋ 被拒**必留痕**（拒绝文案 / 审计 / ToolCallRecord）。
③ **白名单 fail-closed** —— 未被显式分类的工具一律不可用（黑名单只能拦住
   「已经想到」的动作，新增一个写盘工具就会被静默放行）。
④ **普通模式逐字不变** —— 无策略 ⇒ ``get_schemas()`` / ``execute()`` 与现状
   **完全相同**；策略用完显式清零（不串味到下一次 run）。
⑤ **两半各自可关** —— 只关收窄仍保留上下文标记（分档退让）；关总开关则回到
   接线前（不标记 / 不注入 / 不收窄）。

真件口径：驱动**真实** ``ToolRegistry`` / 真实 ``agent_loop``（假 LLM 供给）/
真实 ``run_feishu`` 合成入站，证据落在**模型实际看到的工具清单**（``tools`` kwarg）、
**拒绝文案原文**、**审计记录**与**磁盘副作用**上。
"""

from __future__ import annotations

import ast
import copy
import importlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from shepherd.config_loader import DEFAULT_CONFIG
from shepherd.core.loop import _build_registry, agent_loop
from shepherd.flow import summary_mode as SM
from shepherd.locales import LocaleManager

REPO = Path(__file__).resolve().parents[1]
RUN_FEISHU = REPO / "src/shepherd/gateway/run_feishu.py"
RUN_FEISHU_SRC = RUN_FEISHU.read_text(encoding="utf-8")
RUN_FEISHU_TREE = ast.parse(RUN_FEISHU_SRC)

#: ``run_feishu`` 模块级有重依赖（LLM / MemoryGate / WS）——**不 import**，
#: 按本仓既有测试模式从 AST 抽取函数本体（见 ``tests/test_run_feishu_ack.py``）。


def _module_const(name: str):
    """取 ``run_feishu`` 的一个模块级字面量常量（如兜底文案）。"""
    for node in RUN_FEISHU_TREE.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise NameError(f"常量 {name} 不在 {RUN_FEISHU}")


def _extract(name: str, extra_ns: dict | None = None):
    """从源码抽取一个函数定义并编译成可调用对象 · Extract a function body."""
    fn = next(
        (
            n
            for n in RUN_FEISHU_TREE.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
        ),
        None,
    )
    if fn is None:
        raise NameError(f"函数 {name} 不在 {RUN_FEISHU}")
    mod = ast.Module(body=[fn], type_ignores=[])
    ns: dict = {"json": json, "print": print}
    ns.update(extra_ns or {})
    exec(compile(ast.fix_missing_locations(mod), str(RUN_FEISHU), "exec"), ns)
    return ns[name]


class _StubReporter:
    """只带 ``locales`` 的假 reporter（伪装 ``run_feishu.reporter.locales``）。"""

    def __init__(self, locales: object) -> None:
        self.locales = locales


#: 固定中文 ⇒ 断言与 ``locales/zh.yaml`` 真源**逐字**对应（不受环境语言影响）
_ZH = LocaleManager("zh")
_SUMMARY_FALLBACK = _module_const("_SUMMARY_MODE_FALLBACK")
_BUILD_MARKER = _extract(
    "_build_summary_mode_injection",
    {"reporter": _StubReporter(_ZH), "_SUMMARY_MODE_FALLBACK": _SUMMARY_FALLBACK},
)
_READ_MARK = _extract("_summary_wake_from_raw", {"PROFILE": ""})
_SYNTHETIC_HANDOFF = _extract("_synthetic_handoff_event", {"PROFILE": ""})

#: 拒绝文案的通用标记（中英同款，见 locales ``tool.summary_mode_denied``）
REFUSAL_MARK = "⛔"

#: 汇总回合内**整条工具**都拿不到的那批（**全部动作**都被收窄）
#:
#: ⚠️ **契约变更（P3 · docs/design/tool-system.md §5.2）**：
#:   粒度从「工具名」升级为「**工具 × 动作**」。本清单只列**全部动作**都不可用的工具；
#:   §3.4 合并出来的 ``story`` / ``story_flow`` 属于「**部分动作可用**」（读 / 调度放行、
#:   写 / 改状态拒绝）⇒ 工具**可见**，逐次调用由动作级判据决定 —— 见
#:   :data:`PARTLY_VISIBLE_TOOLS`、:data:`DENIED_ACTIONS` / :data:`GRANTED_ACTIONS`
#:   与 ``TestActionGranularity``。
#:   变更是**有意的**：合并工具以前整条按名字进执行类，代价是连设计明文允许的调度
#:   （``story_flow`` 的 advance / complete）与只读（``story`` 的 list / view）也一并失去。
#:
#: Tools fully narrowed in this turn (every action denied). Merged tools that keep
#: some actions live are listed separately — that's the granularity fix.
WORK_ACTIONS = (
    "write_file",      # 写盘
    "terminal",        # 跑命令
    "patch",           # 改代码
    "todo",            # 排自己的活
    "process",         # 五个动作一律不给（管进程不在本轮的活里）
    "cron",            # 定时 = 派活
    "project_create",  # 建项目（且要人类授权）
    "story_archive",   # 归档 / 恢复（要人类授权）
    "story_delete",    # 删 Story（要人类授权）
    "story_approval",  # B 类审批通道（动作流）
    "skill",           # 五动作合并：读动作**一并**失去（保守口径，见 §5.2）
)

#: 本轮**部分动作可用** ⇒ 工具本身可见（写动作仍需**逐次**被拒）
PARTLY_VISIBLE_TOOLS = ("story", "story_flow")

#: **逐动作**的判据（硬编码，**刻意不从声明推** —— 从声明推就是自己证明自己）：
#: 汇总回合内一律拿不到的「本体抢活」动作。
DENIED_ACTIONS = (
    ("write_file", None, None),
    ("terminal", None, None),
    ("patch", None, None),
    ("todo", None, None),
    ("process", "list", {"action": "list"}),
    ("process", "kill", {"action": "kill", "proc_id": "p-1"}),
    ("cron", "create", {"action": "create", "name": "daily"}),
    ("cron", "remove", {"action": "remove", "job_id": "j-1"}),
    ("project_create", None, None),
    ("story", "create", {"action": "create", "title": "抢活建的 Story"}),
    ("story", "bind", {"action": "bind", "story_id": "s-1"}),
    ("story", "owner", {"action": "owner", "owner_action": "transfer",
                        "story_id": "s-1", "new_owner": "peer-a"}),
    ("story_flow", "progress", {"action": "progress", "story_id": "s-1"}),
    ("story_archive", "archive", {"action": "archive"}),
    ("skill", "view", {"action": "view", "name": "x"}),
    ("skill", "create", {"action": "create", "name": "x"}),
)

#: 本轮**恢复 / 保持**可用的动作（设计 §L2：只给「读 + 汇报 + 调度」）。
GRANTED_ACTIONS = (
    ("read_file", None, None),
    ("write_signal", None, None),
    ("db_query", None, None),
    ("send_message", None, {"target": "feishu:chat-1", "message": "汇报"}),
    ("story", "list", {"action": "list"}),
    ("story", "view", {"action": "view", "story_id": "s-1"}),
    ("story", "owner", {"action": "owner", "owner_action": "view", "story_id": "s-1"}),
)

#: 调度类（**本轮放行**，但必须绑定「已有的、自己拥有的 Story」）
#: ⚠️ 名字必须是**注册名**（``send_message`` / ``story_flow``）—— 与
#:    :func:`SM.dispatch_tools` 同源同口径。
DISPATCH_ALLOWED_ACTIONS = sorted(SM.dispatch_tools())

WAKE_SAMPLE = {
    "source": SM.WAKE_SOURCE_HANDOFF,
    "id": 7,
    "by": "peer-a#2",
    "anchor_kind": "story_id",
    "anchor": "s-demo",
}


# ══════════════════════════════════════════════════════════════════════
# fixtures / helpers
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def _clean_trail():
    """每条用例前后清空**进程内**收窄记录（取证环形，跨用例不复用）。"""
    SM.clear_refusals()
    yield
    SM.clear_refusals()


@pytest.fixture
def flags(monkeypatch):
    """开关可控 · A controllable ``load_feature_flag``.

    真源仍是 ``config_loader.DEFAULT_CONFIG``（另有用例守它）；这里只把**读取**
    换成为用例而设的值 —— 覆盖「总开关 / 只关收窄」两档退让。
    """
    def _install(*, enabled: bool = True, narrow: bool = True):
        def _fake(path, *, agent="", base_dir=None):
            if path == SM.CONFIG_FLAG:
                return enabled
            if path == SM.NARROW_FLAG:
                return narrow
            raise AssertionError(f"读取了未声明的开关路径: {path}")

        # 双模块对象（``shepherd.*`` / ``src.shepherd.*``）都换掉，避免路径依赖
        for mod_name in ("shepherd.config_loader", "src.shepherd.config_loader"):
            try:
                mod = importlib.import_module(mod_name)
            except Exception:  # pragma: no cover - src.* 别名可选
                continue
            monkeypatch.setattr(mod, "load_feature_flag", _fake)

    return _install


def _policy() -> SM.SummaryPolicy:
    return SM.policy_for(agent="", wake=dict(WAKE_SAMPLE))


class _CapturingLLM:
    """假 LLM：逐次返回预设响应，留存模型**每次看到的** messages 与 kwargs。"""

    def __init__(self, responses: list[dict]) -> None:
        self._responses = responses
        self.snapshots: list[list[dict]] = []
        self.kwargs: list[dict] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, **kwargs):
        self.snapshots.append(copy.deepcopy(messages))
        self.kwargs.append(dict(kwargs))
        index = min(len(self.snapshots) - 1, len(self._responses) - 1)
        return self._responses[index]


def _tool_calls(calls: list[tuple[str, dict]]) -> dict:
    """一条响应里带多个工具调用（同一轮逐个执行）。"""
    return {
        "content": "",
        "tool_calls": [
            {"id": f"t{i}", "name": name, "input": params}
            for i, (name, params) in enumerate(calls)
        ],
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }


def _text_response(text: str) -> dict:
    return {"content": text, "tool_calls": [], "usage": {"input_tokens": 10, "output_tokens": 3}}


async def _run_loop(
    responses: list[dict],
    registry,
    *,
    summary_wake: dict | None = None,
) -> tuple[str, _CapturingLLM]:
    llm = _CapturingLLM(responses)
    config = {"model": "test-model", "base_url": "http://localhost", "max_turns": 4}
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        result = await agent_loop(
            "唤醒载荷", config, registry=registry, summary_wake=summary_wake,
        )
    return result, llm


def _tool_result_texts(snapshot: list[dict]) -> list[str]:
    """一次 LLM 调用看到的 tool_result 内容（模型实际读到的东西）。"""
    out: list[str] = []
    for msg in snapshot:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                out.append(str(block.get("content", "")))
    return out


def _offered_tools(llm: _CapturingLLM) -> set[str]:
    """模型实际被给了哪些工具（``tools`` kwarg 里的工具名）。"""
    tools = llm.kwargs[0].get("tools") or []
    return {t.get("name") for t in tools}


# ══════════════════════════════════════════════════════════════════════
# ① 判据：框架载荷（不是模型自述）
# ══════════════════════════════════════════════════════════════════════


class TestWakeCriterion:
    def test_framework_marks_the_handoff_payload(self):
        """分身结论回注 ⇒ 载荷上带出唤醒事实（署名 / 锚点 / 来源）。"""
        record = {"id": 7, "by": "peer-a#2", "story_id": "s-demo", "message_id": "m-1"}
        event = _SYNTHETIC_HANDOFF("user-demo", "chat-demo", "结论正文", record)

        mark = SM.wake_from_payload(event)
        assert mark, "回注入站必须带唤醒标记（否则汇总模式永不生效）"
        assert mark["source"] == SM.WAKE_SOURCE_HANDOFF
        assert mark["id"] == 7
        assert mark["by"] == "peer-a#2"
        # 锚点优先级：story_id 比 message_id 精确（与 avatar_handoff.ANCHOR_FIELDS 同序）
        assert (mark["anchor_kind"], mark["anchor"]) == ("story_id", "s-demo")

    def test_mark_survives_a_json_round_trip(self):
        """标记必须能穿过平台适配层的 JSON 往返（否则现网等于没标记）。"""
        raw = _SYNTHETIC_HANDOFF(
            "user-demo", "chat-demo", "结论正文", {"id": 1, "by": "peer-a#2"},
        )
        restored = json.loads(json.dumps(raw, ensure_ascii=False))
        assert SM.wake_from_payload(restored)["by"] == "peer-a#2"

    def test_mark_is_gated_by_the_master_toggle(self, flags):
        """关总开关 ⇒ **不标记**（回到接线前：载荷上不留痕）。"""
        flags(enabled=False)
        event = _SYNTHETIC_HANDOFF(
            "user-demo", "chat-demo", "结论正文", {"id": 1, "by": "peer-a#2"},
        )
        assert SM.wake_from_payload(event) == {}

    def test_ordinary_payload_is_not_a_wake(self):
        """普通入站（用户发言 / 无标记载荷）⇒ 判据给空 ⇒ 不进汇总模式。"""
        assert SM.wake_from_payload({}) == {}
        assert SM.wake_from_payload({"event": {"message": {}}}) == {}
        assert SM.wake_from_payload(None) == {}
        assert SM.wake_from_payload({SM.WAKE_KEY: "not-a-dict"}) == {}

    def test_write_point_is_unique_in_the_gateway(self):
        """写点唯一：只有 ``_synthetic_handoff_event`` 能写这个标记。

        若哪天多出第二个写点（尤其是模型可触达的路径），判据就退化成「模型自述」
        —— 那正是本设计要消灭的形态，所以这里守的是**源码级**唯一性。
        """
        hits: list[str] = []
        for node in ast.walk(RUN_FEISHU_TREE):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in ast.walk(node):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "mark_wake"
                ):
                    hits.append(node.name)
        assert hits == ["_synthetic_handoff_event"], (
            f"唤醒标记的写点必须唯一（实际: {hits}）"
        )

    def test_gateway_reads_the_criterion_from_the_payload(self):
        """网关侧读判据的来源是 ``raw_payload``（不是提示词 / 工具参数）。"""
        core_src = (REPO / "src/shepherd/gateway/core.py").read_text(encoding="utf-8")
        assert "wake_from_payload(_raw)" in core_src
        assert 'raw_payload", None' in core_src


# ══════════════════════════════════════════════════════════════════════
# ② 工具集收窄：两个面（看不见 ＋ 执行不了 ＋ 必留痕）
# ══════════════════════════════════════════════════════════════════════


class TestToolsetNarrowing:
    def test_schemas_lose_every_work_action(self):
        """面①：模型**看不见**执行类工具；**部分可用**的合并工具仍可见（两面都贴）。"""
        registry = _build_registry()
        full = {t["name"] for t in registry.get_schemas()}
        registry.set_policy(_policy())
        narrowed = {t["name"] for t in registry.get_schemas()}

        assert narrowed, "收窄不能把工具集清空（本体还得能读、能汇报）"
        assert narrowed == {n for n in full if SM.allowed(n)}
        for name in WORK_ACTIONS:
            if name in full:  # 未注册的工具无从谈起（注册表由框架决定）
                assert name not in narrowed, f"汇总模式下不该看见 {name}"
        for name in PARTLY_VISIBLE_TOOLS:
            if name in full:
                assert name in narrowed, (
                    f"{name} 有动作本轮可用（读 / 调度）⇒ 工具必须可见；"
                    "写动作逐次拒绝（见 TestActionGranularity）"
                )

    def test_allowlist_is_fail_closed(self):
        """白名单：**没被显式分类**的工具一律不可用（含将来新增的）。"""
        assert SM.allowed("read_file") is True
        assert SM.allowed("write_signal") is True
        assert SM.allowed("brand_new_tool_from_the_future") is False
        assert SM.tool_category("brand_new_tool_from_the_future") == "narrowed"

    def test_a_report_sounding_action_is_still_narrowed(self):
        """名字像「汇报」但实质是**动作流**的动作照样进不来（不按名字放行）。

        ⚠️ 契约变更（P3）：判据从「整个 ``story_flow`` 工具」收窄到 **``progress`` 动作**——
        同一工具里的 advance / complete 是**调度**（设计明文允许），必须与 progress 分开判。
        """
        assert SM.summary_turn_allows("story_flow", "progress") is False
        assert SM.summary_turn_allows("story_flow", "advance") is True
        assert SM.summary_turn_allows("story_flow", "complete") is True

    async def test_write_file_is_refused_without_side_effect(self, tmp_path):
        """面②：硬调也**执行不了** ＋ 面③：留痕（文案 / 记录 / 审计）。"""
        target = tmp_path / "would-be-written.md"
        registry = _build_registry()
        registry.set_policy(_policy())

        out = await registry.execute("write_file", {"path": str(target), "content": "x"})

        assert REFUSAL_MARK in out
        assert "汇总模式" in out or "Summary mode" in out
        assert not target.exists(), "被拒的写盘绝不允许留下副作用"

        record = registry.get_tool_call_records()[-1]
        assert record.tool_name == "write_file"
        assert record.success is False
        assert "narrowed away" in record.error

        trail = SM.refusals()
        assert trail and trail[-1]["tool"] == "write_file"
        assert trail[-1]["category"] == "write-to-disk"
        assert trail[-1]["wake"]["by"] == "peer-a#2"

    async def test_terminal_is_refused_and_the_command_never_runs(self, tmp_path):
        """面②（最强证据）：terminal 被拒 ⇒ 命令**真的没跑**。"""
        marker = tmp_path / "ran.marker"
        registry = _build_registry()
        registry.set_policy(_policy())

        out = await registry.execute("terminal", {"command": f"touch {marker}"})

        assert REFUSAL_MARK in out
        assert not marker.exists(), "被拒的终端调用必须一次都没执行"

    def test_action_granularity_inside_merged_tools(self):
        """🔴 **本卡的核心判据**：合并工具里**逐动作**判 —— 读放行、写拒绝。

        硬编码的期望（不是从声明推出来的）：改前 31/35 的验收门正是被这一条卡的。

        ⚠️ **判据口径（本卡复现时修正，非放宽）**：``params`` 必须**一起传进来** ——
        二级动作（``story`` 的 ``owner_action``）挂在**内层**参数上，不传就只剩外层
        ``owner``，而外层按声明里的 ``default`` 算（``view`` ⇒ 读 ⇒ 放行；这是
        load-bearing 默认值，见 ``tests/test_tool_policy.py::
        test_unresolvable_action_is_denied_not_guessed``）。也就是说：**丢掉 params =
        问错了问题**（把「transfer」问成「默认的 view」），下面三条把两种问法都钉住。
        """
        for tool, action, params in DENIED_ACTIONS:
            assert SM.summary_turn_allows(tool, action, params) is False, (
                f"{tool}.{action or '（唯一动作）'} {params or ''} 在汇总回合内必须拿不到"
            )
        for tool, action, params in GRANTED_ACTIONS:
            assert SM.summary_turn_allows(tool, action, params) is True, (
                f"{tool}.{action or '（唯一动作）'} {params or ''} 在汇总回合内应当可用"
            )

        # 二级动作两种问法的**精确边界**（证明上面「传 params」不是放宽判据）：
        #   外层 + 声明默认值 ⇒ view（读）⇒ 放行；点名 transfer（写）⇒ 拒。
        assert SM.summary_turn_allows("story", "owner") is True
        assert SM.summary_turn_allows("story", "owner", {"owner_action": "view"}) is True
        assert SM.summary_turn_allows("story", "owner", {"owner_action": "transfer"}) is False
        # 未声明的二级动作名 ⇒ fail-closed（判不出来就不给）
        assert SM.summary_turn_allows("story", "owner", {"owner_action": "takeover"}) is False

    def test_the_call_level_judgement_is_action_aware(self):
        """调用级（``check_call``）：同一条工具里，放行的动作放行、被禁的动作**带归因**拒。"""
        policy = _policy()
        for tool, action, params in DENIED_ACTIONS:
            call = dict(params or {})
            ok, reason = policy.check_call(tool, call)
            assert (ok, reason) == (False, SM.REASON_TURN_ACTION), (
                f"{tool}.{action} 必须被动作级判据拦下（归因 {reason!r}）"
            )
        for tool, action, params in GRANTED_ACTIONS:
            ok, reason = policy.check_call(tool, dict(params or {}))
            assert ok is True, f"{tool}.{action} 应当放行（{reason}）"

    async def test_story_creation_is_refused(self, tmp_path):
        """「建 Story」是汇总模式下最该拦的动作之一（§L2 明文列出）。"""
        registry = _build_registry()
        registry.set_policy(_policy())

        out = await registry.execute("story", {"action": "create", "title": "抢活建的 Story"})

        assert REFUSAL_MARK in out
        record = registry.get_tool_call_records()[-1]
        assert (record.tool_name, record.success) == ("story", False)

    async def test_refusal_lands_in_the_audit_log(self, tmp_path):
        """面③：审计可筛（``approved=False`` / ``by=summary_mode``）。"""
        calls: list[dict] = []

        class _Audit:
            def log_tool_call(self, **kwargs):
                calls.append(kwargs)

        registry = _build_registry()
        registry.set_audit_logger(_Audit())
        registry.set_policy(_policy())

        await registry.execute("write_file", {"path": str(tmp_path / "x"), "content": "y"})

        assert calls, "被拒的调用必须落审计（静默拒绝 = 模型以为做成了）"
        assert calls[-1]["approved"] is False
        assert calls[-1]["approved_by"] == "summary_mode"
        assert calls[-1]["tool_name"] == "write_file"

    async def test_read_and_report_stay_available(self, tmp_path):
        """只给「读 ＋ 汇报」：读类**真能用**（收窄不是瘫痪本体）。"""
        src = tmp_path / "note.md"
        src.write_text("结论正文", encoding="utf-8")
        registry = _build_registry()
        registry.set_policy(_policy())

        out = await registry.execute("read_file", {"path": str(src)})

        assert "结论正文" in out
        assert registry.allows("read_file") is True
        assert registry.allows("write_signal") is True
        assert registry.allows("write_file") is False

    async def test_broken_policy_fails_closed(self, tmp_path):
        """策略自己坏掉 ⇒ 判「不可用」（并告警），绝不静默放行。"""
        class _Broken:
            def allows(self, name):
                raise RuntimeError("policy exploded")

            def deny_message(self, name):
                raise RuntimeError("policy exploded")

        src = tmp_path / "note.md"
        src.write_text("secret", encoding="utf-8")
        registry = _build_registry()
        registry.set_policy(_Broken())

        assert registry.get_schemas() == []
        out = await registry.execute("read_file", {"path": str(src)})
        assert REFUSAL_MARK in out
        assert "secret" not in out

    def test_narrowing_can_be_turned_off_alone(self, flags):
        """只关「收窄」：策略为 ``None``（回到现状），但上下文标记**保留**。"""
        flags(narrow=False)
        marked = {SM.WAKE_KEY: dict(WAKE_SAMPLE)}

        assert SM.policy_if_active(agent="", wake=dict(WAKE_SAMPLE)) is None
        assert _READ_MARK(marked) != {}, "关收窄不该连带关掉标记"

    def test_master_toggle_returns_to_pre_wiring(self, flags):
        """关总开关 ⇒ 不标记、不注入、不收窄（三处同时回到接线前）。"""
        flags(enabled=False)
        marked = {SM.WAKE_KEY: dict(WAKE_SAMPLE)}

        assert SM.policy_if_active(agent="", wake=dict(WAKE_SAMPLE)) is None
        assert _READ_MARK(marked) == {}

    def test_defaults_live_in_the_single_source(self):
        """开关 / 阈值默认值只写在 ``DEFAULT_CONFIG``（代码里不得再抄一份）。

        ⚠️ **契约变更（P2.5 · docs/design/story-authority.md §6.3）**：新增 ``turn_timeout_seconds``
        （设计 §L2.7 第 ③ 条「超时可配」）。

        ⚠️ **契约变更（Flute-4）**：新增 ``block_home_reroute``（设计 §「被拒不得
        改道」）—— 汇报回合内禁止把对端消息改道给人类，可单独摘除。
        """
        node = DEFAULT_CONFIG["flow"]["summary_mode"]
        assert node == {
            "enabled": True, "narrow_tools": True, "turn_timeout_seconds": 300,
            "block_home_reroute": True,
        }


# ══════════════════════════════════════════════════════════════════════
# ③ 普通模式逐字不变（零回归的落点）
# ══════════════════════════════════════════════════════════════════════


class TestNoRegressionWithoutPolicy:
    def test_schemas_are_identical_to_the_baseline(self):
        baseline = _build_registry().get_schemas()
        assert baseline, "基线工具集不该为空"

        untouched = _build_registry()
        untouched.set_policy(None)
        assert untouched.get_schemas() == baseline

    def test_policy_does_not_leak_into_the_next_run(self):
        """用完显式清零 ⇒ 下一次 run 的工具集只由**下一次**的入站决定。"""
        baseline = _build_registry().get_schemas()
        registry = _build_registry()
        registry.set_policy(_policy())
        assert registry.get_schemas() != baseline
        registry.set_policy(None)
        assert registry.get_schemas() == baseline

    async def test_every_tool_is_allowed_and_executable(self, tmp_path):
        registry = _build_registry()
        names = [t["name"] for t in registry.get_schemas()]
        assert all(registry.allows(n) for n in names)

        target = tmp_path / "written.md"
        out = await registry.execute("write_file", {"path": str(target), "content": "ok"})
        assert target.read_text(encoding="utf-8") == "ok"
        assert REFUSAL_MARK not in out


# ══════════════════════════════════════════════════════════════════════
# ④ 唤醒本体 ⇒ 只汇报、未执行（真 agent_loop + 假 LLM）
# ══════════════════════════════════════════════════════════════════════


class TestWokenHostOnlyReports:
    async def test_woken_host_cannot_execute_and_reroutes_to_reporting(self, tmp_path):
        """唤醒后：抢活三连（写盘 / 终端 / 建 Story）全部被拒 ⇒ 只留下汇报。"""
        target = tmp_path / "抢活.md"
        marker = tmp_path / "ran.marker"
        responses = [
            _tool_calls([
                ("write_file", {"path": str(target), "content": "本体自己写"}),
                ("terminal", {"command": f"touch {marker}"}),
                ("story", {"action": "create", "title": "本体自己建"}),
            ]),
            _text_response("已收敛：结论已收到，下一步建议派分身继续。"),
        ]
        registry = _build_registry()

        result, llm = await _run_loop(responses, registry, summary_wake=dict(WAKE_SAMPLE))

        # 本体确实只汇报
        assert "已收敛" in result
        # 一次都没执行
        assert not target.exists()
        assert not marker.exists()
        assert registry.get_tool_call_records(), "拒绝也必须落审计记录"
        assert all(r.success is False for r in registry.get_tool_call_records())
        # 被拒事实**当轮**回到模型（它据此改道，而不是反复重试）
        seen = _tool_result_texts(llm.snapshots[-1])
        assert any(REFUSAL_MARK in text for text in seen), seen
        assert len(SM.refusals()) >= 3

    async def test_model_never_sees_the_execution_tools(self, tmp_path):
        """面①落在真实 loop 上：``tools`` kwarg 里根本没有那些工具。"""
        responses = [_text_response("只汇报。")]
        registry = _build_registry()

        _, llm = await _run_loop(responses, registry, summary_wake=dict(WAKE_SAMPLE))

        offered = _offered_tools(llm)
        assert offered, "汇总模式下仍必须给读 / 汇报类工具"
        for name in WORK_ACTIONS:
            assert name not in offered, f"汇总模式下模型不该看到 {name}"
        assert "read_file" in offered

    async def test_refused_calls_do_not_count_as_tools_used(self, tmp_path, capsys):
        """「用过哪些工具」的播报不得把**被拒**的调用算进去（不实播报）。"""
        target = tmp_path / "不算数.md"
        responses = [
            _tool_calls([("write_file", {"path": str(target), "content": "x"})]),
            _text_response("只汇报。"),
        ]
        registry = _build_registry()

        await _run_loop(responses, registry, summary_wake=dict(WAKE_SAMPLE))
        err = capsys.readouterr().err

        assert "No tools were used." in err
        assert "write_file: 1" not in err
        assert not target.exists()

    async def test_the_same_llm_executes_when_not_woken(self, tmp_path):
        """对照组：没有唤醒载荷 ⇒ 同一条工具调用**照常执行**（差异只来自模式）。"""
        target = tmp_path / "正常模式.md"
        responses = [
            _tool_calls([("write_file", {"path": str(target), "content": "正常写"})]),
            _text_response("已写入。"),
        ]
        registry = _build_registry()

        result, llm = await _run_loop(responses, registry, summary_wake=None)

        assert "已写入" in result
        assert target.read_text(encoding="utf-8") == "正常写"
        assert "write_file" in _offered_tools(llm)
        assert SM.refusals() == []


# ══════════════════════════════════════════════════════════════════════
# ⑤ 软约束（注入标记）：告知本轮性质
# ══════════════════════════════════════════════════════════════════════


class TestSummaryMarkerInjection:
    def test_marker_carries_the_wake_facts(self):
        text = _BUILD_MARKER(dict(WAKE_SAMPLE))

        assert text, "唤醒本体必须**明确告知**本轮只总结（软约束那一半）"
        assert "peer-a#2" in text
        assert "story_id:s-demo" in text
        # 走的是真 locale 键（不是兜底常量）：与 locales/zh.yaml 逐字一致
        assert text == _ZH.t(
            "inject.summary_mode", by="peer-a#2", anchor="story_id:s-demo",
        )

    def test_marker_has_a_fallback_that_never_goes_silent(self):
        """文案取不到 ⇒ 兜底常量（强注入通道**永不静默失效**）。"""

        class _NoCopy:
            def t(self, *args, **kwargs):
                raise RuntimeError("locales unavailable")

        build = _extract(
            "_build_summary_mode_injection",
            {
                "reporter": _StubReporter(_NoCopy()),
                "_SUMMARY_MODE_FALLBACK": _SUMMARY_FALLBACK,
            },
        )
        text = build(dict(WAKE_SAMPLE))

        assert "汇总模式" in text
        assert "peer-a#2" in text
        assert text == _SUMMARY_FALLBACK.format(by="peer-a#2", anchor="story_id:s-demo")

    def test_ordinary_message_gets_no_marker(self):
        assert _READ_MARK({}) == {}
        assert _READ_MARK({"event": {"message": {}}}) == {}

    def test_broken_criterion_degrades_to_an_ordinary_inbound(self, monkeypatch):
        """判据层坏掉 ⇒ 按**普通入站**处理（不能因判据故障把常规消息当汇总模式）。"""
        def _boom(raw):
            raise RuntimeError("criterion exploded")

        monkeypatch.setattr(SM, "wake_from_payload", _boom)
        assert _READ_MARK({SM.WAKE_KEY: dict(WAKE_SAMPLE)}) == {}

    def test_injection_takes_the_common_entry_with_a_summary_tag(self):
        """注入必须走唯一入口（``_prepend_user_message``）且落 tag=summary 留痕。"""
        source = RUN_FEISHU_SRC
        assert "prefix_parts.append(_summary_part)" in source
        assert '(["summary"] if _summary_part else [])' in source
        assert "_prepend_user_message(raw, prefix_parts)" in source

    def test_marker_is_read_from_the_payload_and_only_when_present(self):
        """读的是**入站载荷**（不是模型可见字段），且没有标记就完全不注入。"""
        source = RUN_FEISHU_SRC
        assert "_summary_wake = _summary_wake_from_raw(raw)" in source
        assert "if _summary_part:" in source
        # 判据层只读载荷键：不读提示词 / 不读工具参数
        assert "wake_from_payload(raw)" in source
