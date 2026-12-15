"""``story`` / ``story_flow`` 两个合并工具的**分派覆盖**与**旧名不进注册表**守卫.

合并史 · Merge history: 九个逐动词工具（``story_create`` / ``story_list`` /
``story_view`` / ``story_bind`` / ``story_flow_bind`` / ``story_ownership``(注册名
``story_owner``) / ``story_progress`` / ``story_advance`` / ``story_complete``，
其中 ``story_phase`` 一个模块承载 advance / complete 两个注册名）按
``docs/design/tool-system.md`` §3.4 判据合并为：

  - ``story``（八动作）：create / list / view / bind / flow_bind / owner / assign / update
  - ``story_flow``（四动作）：start / progress / advance / complete

``assign``（#46 派发）与 ``update``（#43 编辑 title/content/type）都已在同一工具内；
八个动作正好卡满 §3.4 判据 4 的上限 —— 再加第九个动作必须重新分工具，不是加一行枚举。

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
import json
import sqlite3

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
            "create", "list", "view", "bind", "flow_bind", "owner", "assign", "update",
        }
        # 合并判据（§3.4 判据 4）的动作上限是 8：已到顶，第九个动作必须重新分工具
        assert len(STORY_ACTIONS) == 8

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


# ══════════════════════════════════════════════════════════════════════
# 4 · type 参数（#47）：schema 声明 + 只对 entity='story' 生效
# ══════════════════════════════════════════════════════════════════════


class TestCreateTypeParam:
    """``type`` 以前根本不在 schema 里 ⇒ 工具路径永远建不出 bug。
    现在要证明两件事：schema 说得清楚，且实现真的只对 Issue 生效。"""

    def test_schema_declares_type_enum(self):
        prop = STORY_TOOL_DEF["input_schema"]["properties"]["type"]
        assert prop["enum"] == ["story", "bug"]
        assert prop["default"] == "story"
        assert "story" in prop["description"] and "bug" in prop["description"]

    def test_description_scopes_type_to_story_entity(self):
        prop = STORY_TOOL_DEF["input_schema"]["properties"]["type"]["description"]
        assert "entity='story'" in prop
        assert "phase" in prop, "描述必须写明 phase/task 回落 story"

    @pytest.mark.asyncio
    async def test_entity_story_forwards_type_to_trigger(self, monkeypatch):
        """``entity='story'`` + ``type='bug'`` ⇒ 触发源拿到 bug（落库即 bug）。"""
        captured: dict[str, object] = {}

        class _Result:
            class story:  # noqa: N801 — 只用于属性访问
                id = "st-1"
                title = "标题"
                content = "正文"
                status = "open"
                source_type = "agent-tool"
                flow_status = "none"

        def _trigger(trigger):  # noqa: ANN001 — 测试桩
            captured["type"] = trigger.type
            return _Result()

        monkeypatch.setattr(story_mod, "_create_owner_gate", lambda *a, **k: None)
        import shepherd.flow.trigger as trigger_mod

        monkeypatch.setattr(trigger_mod, "trigger_issue", _trigger)
        out = await story_mod.create_handler(entity="story", title="标题", type="bug")
        assert captured["type"] == "bug"
        assert json.loads(out)["created"] == "story"

    @pytest.mark.asyncio
    async def test_entity_phase_ignores_type(self, monkeypatch):
        """``entity='phase'`` 时 type 不属于 Issue：不报错、按 story 语义建阶段。"""
        captured: dict[str, object] = {}

        def _create_phase(**kwargs):  # noqa: ANN003 — 测试桩
            captured.update(kwargs)
            from types import SimpleNamespace

            return SimpleNamespace(
                id="ph-1",
                story_id=kwargs["story_id"],
                title=kwargs["title"],
                sequence=kwargs["sequence"],
                status="pending",
            )

        monkeypatch.setattr(story_mod, "_create_owner_gate", lambda *a, **k: None)
        monkeypatch.setattr(story_mod, "get_issue", lambda sid: object())
        monkeypatch.setattr(story_mod, "create_phase", _create_phase)
        out = await story_mod.handler(
            action="create", entity="phase", story_id="st-1", title="阶段", type="bug"
        )
        result = json.loads(out)
        assert result["created"] == "phase"
        assert "type" not in captured, "phase 没有 type 字段，不该被塞进去"


# ══════════════════════════════════════════════════════════════════════
# 5 · update 动作（#43）：字段映射到同一条命令，缺省就是「不改」
# ══════════════════════════════════════════════════════════════════════


class TestUpdateAction:
    @pytest.fixture(autouse=True)
    def _isolated_identity(self, tmp_path, monkeypatch):
        """别读到真实 ``$SHEPHERD_HOME``：临时 profile 目录 + 空身份账本。

        鉴权只认 uid（#103）：``agent-x`` 放一份 ``agent.json``，否则
        ``credential.normalized_uid`` 为空 ⇒ 工具按 fail closed 返回
        ``caller_unknown``（不再拿存量回落串 ``shepherd:<profile>`` 当 uid）。
        """
        profiles = tmp_path / "profiles"
        monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(profiles))
        monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
        profile_dir = profiles / "agent-x"
        profile_dir.mkdir(parents=True, exist_ok=True)
        (profile_dir / "agent.json").write_text(
            json.dumps({"uid": "AGENTX0000000001", "handle": "agent-x"}),
            encoding="utf-8",
        )

    def test_schema_declares_expected_revision(self):
        props = STORY_TOOL_DEF["input_schema"]["properties"]
        assert props["expected_revision"]["type"] == "integer"

    @pytest.mark.asyncio
    async def test_update_forwards_fields_and_keeps_none(self, monkeypatch):
        captured: dict[str, object] = {}

        def _fake_update(credential, **kwargs):  # noqa: ANN001 — 测试桩
            from shepherd.flow.commands import CommandResult

            captured["credential"] = credential
            captured.update(kwargs)
            return CommandResult(True, "", 200, {"issue_id": "st-1", "changed": True})

        import shepherd.flow.commands as flow_cmds

        monkeypatch.setattr(story_mod, "_create_caller", lambda: "agent-x")
        monkeypatch.setattr(flow_cmds, "update_issue", _fake_update)

        out = json.loads(
            await story_mod.handler(
                action="update",
                story_id="st-1",
                title="新标题",
                content="",
                type="bug",
                reason="其实写错了",
                expected_revision=3,
            )
        )
        assert out["ok"] is True and out["changed"] is True
        assert captured["issue_id"] == "st-1"
        assert captured["title"] == "新标题"
        assert captured["content"] == ""          # 空串 = 清空，不是「不改」
        assert captured["type"] == "bug"
        assert captured["reason"] == "其实写错了"
        assert captured["expected_revision"] == 3
        # profile id 不是 uid：uid 取自 agent.json（#103 —— 回落串不当鉴权 uid）
        assert captured["credential"].uid == "AGENTX0000000001"

    @pytest.mark.asyncio
    async def test_update_without_fields_passes_none(self, monkeypatch):
        captured: dict[str, object] = {}

        def _fake_update(credential, **kwargs):  # noqa: ANN001 — 测试桩
            from shepherd.flow.commands import CommandResult

            captured.update(kwargs)
            return CommandResult(True, "", 200, {"issue_id": "st-1", "changed": False})

        import shepherd.flow.commands as flow_cmds

        monkeypatch.setattr(story_mod, "_create_caller", lambda: "agent-x")
        monkeypatch.setattr(flow_cmds, "update_issue", _fake_update)
        out = json.loads(await story_mod.handler(action="update", story_id="st-1"))
        assert out["ok"] is True
        assert captured["title"] is None
        assert captured["content"] is None
        assert captured["type"] is None
        assert captured["expected_revision"] is None

    @pytest.mark.asyncio
    async def test_update_without_caller_fails_closed(self, monkeypatch):
        """拿不到调用者身份 ⇒ 不猜、不改（与 assign / owner 同一条纪律）。"""
        monkeypatch.setattr(story_mod, "_create_caller", lambda: "")
        out = json.loads(await story_mod.handler(action="update", story_id="st-1", title="x"))
        assert out["error"] == "caller_unknown"


# ══════════════════════════════════════════════════════════════════════
# 6 · create 的标题上限（#43 follow-up）：工具与 API 创建/编辑**同一口径** 200
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture()
def tool_db(tmp_path, monkeypatch):
    """把 flow 库钉到临时文件 —— 这一组用例要**真落库**（不打桩创建链路）。"""
    import shepherd.flow.db as flow_db

    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()
    return db_path


def _landed_titles(db_path: str) -> list[str]:
    with sqlite3.connect(db_path) as conn:
        return [str(r[0]) for r in conn.execute("SELECT title FROM issues ORDER BY rowid")]


class TestCreateTitleLimit:
    """``trigger_issue`` 只会**截断**、不会拒绝：工具路径若只把 ``max_len`` 调成 200，
    201 字会被静默截成 200 —— 与 ``commands.create_issue`` 的 400 ``title_too_long``
    仍是两套标准。所以上限必须在 tool 层**先拒**，200 字则完整落库（不再被截成 50）。
    """

    @pytest.mark.asyncio
    async def test_200_chars_lands_intact(self, tool_db):
        title = "题" * 200
        out = json.loads(
            await story_mod.handler(action="create", title=title, content="正文")
        )
        assert out["created"] == "story"
        assert out["title"] == title
        assert "title_truncated" not in out, "工具路径不该再出现 50 字截断"
        assert _landed_titles(tool_db) == [title]

    @pytest.mark.asyncio
    async def test_201_chars_is_refused_and_creates_nothing(self, tool_db):
        out = json.loads(
            await story_mod.handler(action="create", title="题" * 201, content="正文")
        )
        assert out["code"] == "invalid_argument"
        assert out["reason"] == "title_too_long"
        assert out["max_length"] == 200
        assert _landed_titles(tool_db) == [], "被拒时不该落下任何一行"

    @pytest.mark.asyncio
    async def test_empty_title_still_falls_back_to_content(self, tool_db):
        """空 title **不新增拒绝**：沿用 ``t.title or t.content`` 这个存量回落。"""
        out = json.loads(
            await story_mod.handler(action="create", title="", content="正文摘要")
        )
        assert out["created"] == "story"
        assert _landed_titles(tool_db) == ["正文摘要"]
