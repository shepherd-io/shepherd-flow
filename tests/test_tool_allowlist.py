"""工具白名单（``capabilities.allowed_tools``）· Tool allowlist at assembly time.

## 这道防线守什么

Profile 的**结构性能力面**：某个职责定装哪些工具。收窄落在**默认 registry 的装配处**
（``agent_loop`` / ``agent_loop_with_audit`` 的 ``registry is None`` 分支），于是：

① ``get_schemas()`` 里**根本不出现**被挡的工具 —— 模型无从诱导（首选防线）
② 即便模型硬调（幻觉 / 旧习惯），``execute()`` 返回 **unknown tool guidance**，
   **不执行**、不留副作用

## 本文件守的不变式（删掉防线必须报红）

1. **缺省 / 空列表 = 不限制** —— 老 Profile 的工具面逐字不变（全量 27 个）。
2. **非空 = 白名单** —— 只保留列名；``terminal`` / ``process`` / ``write_file`` /
   ``patch`` 既不可见、也执行不了（并且真的没写盘）。
3. **陌生名字 = warning + 剔除，不崩** —— 且**永远不可能凭空加装**工具。
4. **形状读不懂 ⇒ 全不给（fail-closed）** —— 绝不当成「没配」而静默放开。
5. **两条默认路径同源** —— ``agent_loop`` 与 ``agent_loop_with_audit`` 都生效。
6. **调用方显式装配 ⇒ 由调用方负责** —— 与 ``core/kernel.build_tool_registry``
   的既有契约一致（那里自己做白名单），本层不越权二次收窄。

真件口径：真 ``ToolRegistry`` / 真 ``agent_loop``（假 LLM 供给），证据落在
**模型实际收到的 tools kwarg**、**tool_result 原文**与**磁盘副作用**上。
"""

from __future__ import annotations

import copy
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from shepherd.config_loader import DEFAULT_CONFIG, load_profile_config
from shepherd.core.loop import (
    _apply_allowed_tools,
    _build_registry,
    agent_loop,
    agent_loop_with_audit,
    build_registry,
    resolve_allowed_tools,
)

#: 收窄后必须**看不见**的四类任意写入 / 执行入口
WRITE_SURFACE = ("terminal", "process", "write_file", "patch")

#: 默认不可见的两把刀（**全部动作都是 dangerous** ⇒ 要 enabled_tools 点名才给）.
#: 判据真源是工具自己的 ``policy`` 声明（``tool_policy.default_hidden``），这里写成
#: 字面量是为了让「谁被默认藏了」在断言里一眼可读；新增全 dangerous 工具时这里会红
#: （那是刻意的：默认可见面变了，必须有人看见）。
DANGEROUS_BY_DEFAULT = {"issue_delete", "story_delete"}


def _full_tool_names() -> set[str]:
    return {str(t.get("name")) for t in build_registry().tool_defs()}


def _visible(registry) -> set[str]:
    return {str(s.get("name")) for s in registry.get_schemas()}


def _cfg(**capabilities) -> dict:
    """最小可用配置：只带本次要验的 capabilities 段。"""
    return {
        "model": {"default": "test-model", "base_url": "http://localhost"},
        "runtime": {"max_turns": 3},
        "capabilities": capabilities,
    }


# ══════════════════════════════════════════════════════════════════════
# ① 解析：缺省 / 空 / 非空 / 形状读不懂
# ══════════════════════════════════════════════════════════════════════


class TestResolveAllowlist:
    def test_default_config_declares_the_key_as_empty(self):
        """形状声明落在单一真源（config_loader），默认空 = 不限制。"""
        assert DEFAULT_CONFIG["capabilities"]["allowed_tools"] == []
        assert resolve_allowed_tools(DEFAULT_CONFIG) is None

    def test_missing_key_is_unrestricted(self):
        assert resolve_allowed_tools({}) is None
        assert resolve_allowed_tools({"capabilities": {}}) is None
        assert resolve_allowed_tools({"capabilities": {"toolsets": ["file"]}}) is None

    def test_null_and_empty_list_are_unrestricted(self):
        assert resolve_allowed_tools(_cfg(allowed_tools=None)) is None
        assert resolve_allowed_tools(_cfg(allowed_tools=[])) is None

    def test_non_empty_list_is_returned_and_stripped(self):
        got = resolve_allowed_tools(_cfg(allowed_tools=[" read_file ", "db_query", ""]))
        assert got == ["read_file", "db_query"]

    def test_comma_string_is_accepted(self):
        """便利写法：``allowed_tools: read_file, db_query``（少一个引号不至于整条失效）。"""
        assert resolve_allowed_tools(_cfg(allowed_tools="read_file, db_query")) == [
            "read_file",
            "db_query",
        ]

    def test_unsupported_shape_fails_closed(self, capsys):
        """读不懂的白名单 ⇒ **全不给**，绝不静默退回「不限制」。"""
        got = resolve_allowed_tools(_cfg(allowed_tools={"read_file": True}))
        assert got == []
        assert "unsupported shape" in capsys.readouterr().err

    def test_profile_layer_replaces_instance_layer(self, tmp_path):
        """list 语义 = 完全替换（三层合并规则）：Profile 的白名单不追加默认值。"""
        base = tmp_path / "instance"
        (base / "profiles" / "demo").mkdir(parents=True)
        (base / "shared.yaml").write_text(
            yaml.safe_dump({"capabilities": {"allowed_tools": ["read_file"]}}),
            encoding="utf-8",
        )
        (base / "profiles" / "demo" / "profile.yaml").write_text(
            yaml.safe_dump({"capabilities": {"allowed_tools": ["db_query", "story"]}}),
            encoding="utf-8",
        )

        cfg = load_profile_config("demo", base_dir=str(base))

        assert resolve_allowed_tools(cfg) == ["db_query", "story"]


# ══════════════════════════════════════════════════════════════════════
# ② 装配：只收窄、不加装、陌生名字不崩
# ══════════════════════════════════════════════════════════════════════


class TestApplyAtAssembly:
    def test_no_list_keeps_every_tool_except_the_dangerous_ones(self):
        """缺省名单 ⇒ 默认可见面 = 全量 − 全 dangerous 的两把刀。

        改动前这里是「27 个全在」：默认可见性现在由**工具自己的风险档**决定，
        `issue_delete` / `story_delete` 默认隐藏（要 `enabled_tools` 点名）。
        见 ``tests/test_tool_visibility.py``。数量**不钉死**（加工具就假红）；
        真正要断言的是「只少了 dangerous 那些」。
        """
        registry = _apply_allowed_tools(_build_registry(), _cfg())

        assert _visible(registry) == _full_tool_names() - DANGEROUS_BY_DEFAULT
        assert _full_tool_names() - _visible(registry) == DANGEROUS_BY_DEFAULT

    def test_allowlist_keeps_listed_only(self):
        registry = _apply_allowed_tools(
            _build_registry(), _cfg(allowed_tools=["read_file", "db_query", "story"])
        )

        assert _visible(registry) == {"read_file", "db_query", "story"}
        for name in WRITE_SURFACE:
            assert name not in _visible(registry)

    def test_profile_assembly_adds_the_caller_bound_search_tools(self):
        """有归属 ⇒ 默认面多出 session_search / memory_search / fact_store（无归属不装，白名单照旧收窄）。"""
        with_profile = _apply_allowed_tools(_build_registry(), _cfg(), profile="probe")
        without_profile = _apply_allowed_tools(_build_registry(), _cfg())

        assert _visible(with_profile) - _visible(without_profile) == {
            "session_search",
            "memory_search",
            "fact_store",
        }

        narrowed = _apply_allowed_tools(
            _build_registry(), _cfg(allowed_tools=["read_file"]), profile="probe"
        )
        assert _visible(narrowed) == {"read_file"}

    async def test_removed_tool_is_unexecutable_and_leaves_no_side_effect(self, tmp_path):
        """面②：模型硬调被挡的工具 ⇒ unknown guidance，**真的没执行**。"""
        marker = tmp_path / "should-not-exist.marker"
        registry = _apply_allowed_tools(_build_registry(), _cfg(allowed_tools=["read_file"]))

        msg = await registry.execute("terminal", {"command": f"touch {marker}"})

        assert "not registered" in msg
        assert "Available tools" in msg
        assert "read_file" in msg
        assert not marker.exists(), "被挡的 terminal 竟然真的执行了"

    async def test_write_file_and_patch_are_unexecutable(self, tmp_path):
        target = tmp_path / "gdd.md"
        registry = _apply_allowed_tools(_build_registry(), _cfg(allowed_tools=["read_file"]))

        w = await registry.execute("write_file", {"path": str(target), "content": "x"})
        p = await registry.execute(
            "patch", {"path": str(target), "old_string": "x", "new_string": "y"}
        )

        assert "not registered" in w and "not registered" in p
        assert not target.exists()

    def test_unknown_name_is_ignored_with_warning_and_never_added(self, capsys):
        registry = _apply_allowed_tools(
            _build_registry(),
            _cfg(allowed_tools=["read_file", "sudo_rm_rf", "issue_flow"]),
        )
        err = capsys.readouterr().err

        assert _visible(registry) == {"read_file", "issue_flow"}
        assert "sudo_rm_rf" in err and "unknown" in err
        # 不进注册表 ⇒ 「加装一个不存在的工具」在结构上不可能
        assert "sudo_rm_rf" not in {str(t.get("name")) for t in registry.tool_defs()}

    def test_all_names_unknown_yields_no_tools_instead_of_crashing(self, capsys):
        registry = _apply_allowed_tools(_build_registry(), _cfg(allowed_tools=["nope"]))

        assert _visible(registry) == set()
        assert "unknown" in capsys.readouterr().err

    def test_narrowing_is_loud(self, capsys):
        """工具莫名消失是最难查的现场 ⇒ 生效时必须留一行可定位的 stderr。"""
        _apply_allowed_tools(
            _build_registry(), _cfg(allowed_tools=["read_file"]), profile="probe"
        )

        err = capsys.readouterr().err
        assert "tool allowlist active" in err
        assert "profile=probe" in err


# ══════════════════════════════════════════════════════════════════════
# ③ 两条默认路径：agent_loop / agent_loop_with_audit（假 LLM 供给）
# ══════════════════════════════════════════════════════════════════════


class _CapturingLLM:
    """假 LLM：逐次返回预设响应，留存模型**每次看到的** kwargs 与 messages。"""

    def __init__(self, responses: list[dict]) -> None:
        self._responses = responses
        self.kwargs: list[dict] = []
        self.snapshots: list[list[dict]] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, **kwargs):
        self.snapshots.append(copy.deepcopy(messages))
        self.kwargs.append(dict(kwargs))
        index = min(len(self.snapshots) - 1, len(self._responses) - 1)
        return self._responses[index]


def _tool_call(name: str, params: dict) -> dict:
    return {
        "content": "",
        "tool_calls": [{"id": "t0", "name": name, "input": params}],
        "usage": {"input_tokens": 5, "output_tokens": 2},
    }


def _text(text: str) -> dict:
    return {"content": text, "tool_calls": [], "usage": {"input_tokens": 5, "output_tokens": 2}}


def _offered_tools(llm: _CapturingLLM) -> set[str]:
    return {t.get("name") for t in (llm.kwargs[0].get("tools") or [])}


def _tool_result_texts(snapshot: list[dict]) -> list[str]:
    out: list[str] = []
    for msg in snapshot:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                out.append(str(block.get("content", "")))
    return out


async def _run_agent_loop(responses: list[dict], config: dict):
    llm = _CapturingLLM(copy.deepcopy(responses))
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        text = await agent_loop("写个 GDD", config, registry=None)
    return text, llm


class TestDefaultAssemblyPaths:
    async def test_agent_loop_without_a_list_offers_the_default_surface(self):
        text, llm = await _run_agent_loop([_text("好")], _cfg())

        assert text == "好"
        # 默认可见面 = 全量 − 全 dangerous（没有归属 ⇒ 也不装 session_search）
        assert _offered_tools(llm) == _full_tool_names() - DANGEROUS_BY_DEFAULT

    async def test_agent_loop_narrows_and_blocks_the_write_surface(self, tmp_path):
        """真 loop + 真默认装配：模型看不见、也执行不了写盘 / 执行类工具。"""
        target = tmp_path / "抢写.md"
        responses = [
            _tool_call("write_file", {"path": str(target), "content": "x"}),
            _text("我没有写盘工具，改为正文交付。"),
        ]

        text, llm = await _run_agent_loop(
            responses, _cfg(allowed_tools=["read_file", "db_query", "story"])
        )

        assert _offered_tools(llm) == {"read_file", "db_query", "story"}
        assert text.startswith("我没有写盘工具")
        assert not target.exists(), "白名单没挡住写盘"
        # 拒绝事实**当轮**回到模型（它据此改道，而不是反复重试）
        seen = _tool_result_texts(llm.snapshots[-1])
        assert any("not registered" in t for t in seen), seen

    async def test_agent_loop_with_audit_uses_the_same_narrowing(self, tmp_path):
        """第二条默认路径同源生效（避免只修一条路）。"""
        target = tmp_path / "audit-抢写.md"
        responses = [
            _tool_call("write_file", {"path": str(target), "content": "x"}),
            _text("已改道。"),
        ]
        llm = _CapturingLLM(copy.deepcopy(responses))
        config = _cfg(allowed_tools=["read_file"])

        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = llm.mock
            text, records = await agent_loop_with_audit(
                "写", config, registry=None, profile=None
            )

        assert _offered_tools(llm) == {"read_file"}
        assert text == "已改道。"
        assert not target.exists()
        assert records, "被挡的调用也必须留 ToolCallRecord（不静默）"
        assert all(r.success is False for r in records)

    async def test_explicit_registry_is_left_to_the_caller(self):
        """调用方显式装配 ⇒ 由调用方负责（与执行内核的白名单契约一致）。"""
        registry = _build_registry()
        llm = _CapturingLLM([_text("ok")])

        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = llm.mock
            await agent_loop(
                "hi", _cfg(allowed_tools=["read_file"]), registry=registry, profile=None
            )

        assert _offered_tools(llm) == _full_tool_names()

    async def test_blocked_calls_are_not_reported_as_tools_used(self, tmp_path, capsys):
        """被收窄的工具**没有可执行体** ⇒ 不得混进「本轮用了哪些工具」（不实播报）。"""
        target = tmp_path / "不该存在.md"
        responses = [
            _tool_call("write_file", {"path": str(target), "content": "x"}),
            _text("改道"),
        ]

        await _run_agent_loop(responses, _cfg(allowed_tools=["read_file"]))
        err = capsys.readouterr().err

        assert "No tools were used." in err
        assert "write_file: 1" not in err
        assert not target.exists()

    async def test_registered_calls_are_still_counted(self, tmp_path, capsys):
        """对照组：白名单**内**的工具照旧计入播报（收窄不该让统计哑掉）。"""
        readable = tmp_path / "ok.txt"
        readable.write_text("hi", encoding="utf-8")
        responses = [
            _tool_call("read_file", {"path": str(readable)}),
            _text("读到了"),
        ]

        await _run_agent_loop(responses, _cfg(allowed_tools=["read_file"]))
        err = capsys.readouterr().err

        assert "read_file: 1" in err


# ══════════════════════════════════════════════════════════════════════
# ④ 真实实例 Profile 的端到端核对（**opt-in**，不写死任何实例标识）
#
# 为什么做成 opt-in：开源检出 / CI 里没有实例 Profile 目录，写死名字会让这条
# 用例在别人机器上恒红（而且开源仓库不该出现内部实例名）。开跑时显式给出
# ``SHEPHERD_ALLOWLIST_PROFILE=<profile id>`` 即对**本机实例**做一次真装配核对。
# ══════════════════════════════════════════════════════════════════════

_PROBE_PROFILE = os.environ.get("SHEPHERD_ALLOWLIST_PROFILE", "").strip()
_PROBE_PROFILE_PATH = (
    Path(os.path.expanduser(os.environ.get("SHEPHERD_HOME", "~/.shepherd")))
    / "profiles"
    / _PROBE_PROFILE
    / "profile.yaml"
    if _PROBE_PROFILE
    else None
)


@pytest.mark.skipif(
    not (_PROBE_PROFILE_PATH is not None and _PROBE_PROFILE_PATH.is_file()),
    reason="opt-in：设 SHEPHERD_ALLOWLIST_PROFILE=<profile id> 才核对本机实例 Profile",
)
class TestInstanceProfileAllowlist:
    def test_profile_declares_the_narrowed_surface(self):
        cfg = load_profile_config(_PROBE_PROFILE)
        names = resolve_allowed_tools(cfg)

        assert names, "Profile 必须显式声明白名单（否则这道防线对它不生效）"
        for name in WRITE_SURFACE + ("cron", "project_create", "project_list"):
            assert name not in names, f"{name} 不该出现在白名单里"
        for name in ("db_query", "story", "issue_flow", "read_file"):
            assert name in names

    def test_profile_narrowing_drops_the_write_surface(self):
        registry = _apply_allowed_tools(
            _build_registry(),
            load_profile_config(_PROBE_PROFILE),
            profile=_PROBE_PROFILE,
        )
        visible = _visible(registry)

        assert "db_query" in visible and "story" in visible
        for name in WRITE_SURFACE:
            assert name not in visible
