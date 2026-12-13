"""``story`` / ``story_flow`` 两个合并工具的**分派覆盖**与**旧名不进注册表**守卫.

合并史 · Merge history: 九个逐动词工具（``story_create`` / ``story_list`` /
``story_view`` / ``story_bind`` / ``story_flow_bind`` / ``story_ownership``(注册名
``story_owner``) / ``story_progress`` / ``story_advance`` / ``story_complete``，
其中 ``story_phase`` 一个模块承载 advance / complete 两个注册名）按
``docs/design/tool-system.md`` §3.4 判据合并为：

  - ``story``（六动作）：create / list / view / bind / flow_bind / owner
  - ``story_flow``（四动作）：start / progress / advance / complete

审批三类仍独立（``story_delete`` / ``story_archive`` / ``story_approval``）。
**旧名不保留别名**。

为什么需要这个守卫（与 ``skill`` 合并对齐）：枚举里写着一个动作、而 handler 里
没有对应分支时，调用会静默落进「无效 action」兜底 —— 这是合并最典型的静默回归。
所以本文件做两件事：

  1. **枚举 ↔ 分派覆盖**：``STORY_ACTIONS`` / ``STORY_FLOW_ACTIONS`` 里每个动作
     都必须真的落到自己的 ``<action>_handler``（用哨兵桩证明「走到了」）
  2. **旧名不进注册表**：模型可读的工具面只有 ``story`` / ``story_flow``
"""

from __future__ import annotations

import inspect

import pytest

import shepherd.tools.story as story_mod
import shepherd.tools.story_flow as flow_mod
from shepherd.tools.story import (
    STORY_ACTIONS,
    STORY_TOOL_DEF,
)
from shepherd.tools.story_flow import (
    STORY_FLOW_ACTIONS,
    STORY_FLOW_TOOL_DEF,
)

#: 合并前的九个工具注册名 · The nine pre-merge registry names.
OLD_STORY_TOOL_NAMES = (
    "story_create",
    "story_list",
    "story_view",
    "story_bind",
    "story_flow_bind",
    "story_owner",
    "story_ownership",
    "story_progress",
    "story_advance",
    "story_complete",
    "story_phase",
)


def _registry_names() -> set[str]:
    from shepherd.core.loop import _build_registry

    return {s["name"] for s in _build_registry().get_schemas()}


def _sentinel_handler(tag: str):
    async def _stub(**kwargs):  # noqa: ANN202 — 测试桩
        return f"reached::{tag}"

    return _stub


# ══════════════════════════════════════════════════════════════════════
# 1 · 动作枚举 ↔ schema ↔ 分派覆盖
# ══════════════════════════════════════════════════════════════════════


class TestStoryActionCoverage:
    def test_enum_matches_schema(self):
        schema = STORY_TOOL_DEF["input_schema"]
        assert schema["required"] == ["action"]
        assert schema["properties"]["action"]["enum"] == list(STORY_ACTIONS)
        assert set(STORY_ACTIONS) == {
            "create", "list", "view", "bind", "flow_bind", "owner", "assign",
        }

    @pytest.mark.parametrize("action", STORY_ACTIONS)
    @pytest.mark.asyncio
    async def test_every_action_dispatches_to_its_own_handler(self, action, monkeypatch):
        """每个动作都必须走到 ``<action>_handler``（不是「无效 action」兜底）。"""
        handler_name = f"{action}_handler"
        assert hasattr(story_mod, handler_name), f"{action} 缺 {handler_name}"
        monkeypatch.setattr(story_mod, handler_name, _sentinel_handler(action))
        out = await story_mod.handler(action=action)
        assert out == f"reached::{action}", out

    def test_every_handler_is_awaited_from_the_single_entry(self):
        """反向：每个 ``<action>_handler`` 都被单入口引用（防止分支被删掉一半）。"""
        source = inspect.getsource(story_mod.handler)
        for action in STORY_ACTIONS:
            assert f"{action}_handler(" in source, action

    @pytest.mark.asyncio
    async def test_unknown_action_lists_valid_actions(self):
        out = await story_mod.handler(action="delete")
        assert "无效 action" in out or "Invalid action" in out
        for action in STORY_ACTIONS:
            assert action in out

    def test_description_mentions_every_action(self):
        """§3.4 纪律：``description`` 逐动作写一句。"""
        desc = STORY_TOOL_DEF["description"]
        for action in STORY_ACTIONS:
            assert action in desc, action


class TestStoryFlowActionCoverage:
    def test_enum_matches_schema(self):
        schema = STORY_FLOW_TOOL_DEF["input_schema"]
        assert schema["required"] == ["action"]
        assert schema["properties"]["action"]["enum"] == list(STORY_FLOW_ACTIONS)
        assert set(STORY_FLOW_ACTIONS) == {"start", "progress", "advance", "complete"}

    @pytest.mark.parametrize("action", STORY_FLOW_ACTIONS)
    @pytest.mark.asyncio
    async def test_every_action_dispatches_to_its_own_handler(self, action, monkeypatch):
        handler_name = f"{action}_handler"
        assert hasattr(flow_mod, handler_name), f"{action} 缺 {handler_name}"
        monkeypatch.setattr(flow_mod, handler_name, _sentinel_handler(action))
        out = await flow_mod.handler(action=action)
        assert out == f"reached::{action}", out

    def test_every_handler_is_awaited_from_the_single_entry(self):
        source = inspect.getsource(flow_mod.handler)
        for action in STORY_FLOW_ACTIONS:
            assert f"{action}_handler(" in source, action

    @pytest.mark.asyncio
    async def test_unknown_action_lists_valid_actions(self):
        out = await flow_mod.handler(action="nudge")
        assert "无效 action" in out or "Invalid action" in out
        for action in STORY_FLOW_ACTIONS:
            assert action in out

    def test_description_mentions_every_action(self):
        desc = STORY_FLOW_TOOL_DEF["description"]
        for action in STORY_FLOW_ACTIONS:
            assert action in desc, action


# ══════════════════════════════════════════════════════════════════════
# 2 · 注册表：只有合并后的名字，审批三类仍在
# ══════════════════════════════════════════════════════════════════════


class TestRegistrySurface:
    def test_merged_names_present(self):
        names = _registry_names()
        assert "story" in names
        assert "story_flow" in names

    def test_approval_tools_still_registered(self):
        """审批粒度不可粗化到整个工具 ⇒ 三类仍独立注册。"""
        names = _registry_names()
        for kept in ("story_delete", "story_archive", "story_approval"):
            assert kept in names, kept

    def test_old_names_absent(self):
        names = _registry_names()
        stale = sorted(n for n in OLD_STORY_TOOL_NAMES if n in names)
        assert stale == [], stale


# ══════════════════════════════════════════════════════════════════════
# 3 · 机械映射的可用性：entity 省略 = story
# ══════════════════════════════════════════════════════════════════════


class TestCreateEntityDefault:
    """旧工具名 ``story_create`` 的语义就是「建 Story」⇒ 合并后最常见路径
    ``story(action="create", title=…)`` 不该多一次试错。"""

    def test_schema_declares_default(self):
        prop = STORY_TOOL_DEF["input_schema"]["properties"]["entity"]
        assert prop["default"] == "story"

    def test_handler_signature_defaults_to_story(self):
        sig = inspect.signature(story_mod.handler)
        assert sig.parameters["entity"].default == "story"

    def test_handler_docstring_says_default(self):
        doc = story_mod.handler.__doc__ or ""
        assert "省略 = story" in doc or "默认" in doc


class TestOwnerActionParamIsDistinct:
    """``owner`` 的二级动作参数必须叫 ``owner_action`` —— 与工具级 ``action``
    同名不同义会让动作级策略（工具 × 动作）无法区分 ``owner.view`` / ``owner.transfer``。"""

    def test_sub_handler_param_named_owner_action(self):
        sig = inspect.signature(story_mod.owner_handler)
        assert "owner_action" in sig.parameters
        assert "action" not in sig.parameters

    def test_schema_property_named_owner_action(self):
        props = STORY_TOOL_DEF["input_schema"]["properties"]
        assert "owner_action" in props
        assert props["owner_action"]["default"] == "view"
