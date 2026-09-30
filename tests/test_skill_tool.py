"""``skill`` 单工具五动作（view / list / create / patch / archive）单测.

合并史 · Merge history: ``skill_view`` + ``skills_list`` + ``skill_publish`` 三工具
按 ``docs/design/tool-system.md`` §3.4 判据 1（五动作**全部非审批** ⇒ 风险同档）合并为
单一工具 ``skill``。**旧名不保留别名**。

Coverage:
  - list: 空目录 / 单技能 / 多技能；工具定义
  - role gate: standard 被拒且无任何写操作（审计留痕 denied）
  - create: frontmatter 校验、名字校验、跨层冲突、builtin 遮蔽提示、L2 内重名
  - patch: 追加语义、不存在时的处理
  - archive: 移到 ``_archived/``、不存在时的处理
  - audit rows: ok / denied / error 记录 operator + role
  - 注册表：模型可读面只有 ``skill``，旧三工具名不出现
"""

from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

import pytest

from shepherd.security.self_guard import audit_db_path
from shepherd.tools.skill import (
    READ_ACTIONS,
    PUBLISH_ACTIONS,
    SKILL_ACTIONS,
    SKILL_TOOL_DEF,
)

SAMPLE_SKILL = """---
name: sample-skill
description: "A sample shared skill for testing the publish channel."
version: 1.0.0
shepherd_category: capability
capability_contract: {}
---

# Sample Skill

Body text.
"""


@pytest.fixture
def _pub_env(tmp_path, monkeypatch):
    """发布测试环境 · SHEPHERD_HOME/AUDIT_DB 指向临时目录。

    admin-a → skill-admin；bob → standard（无发布权）。
    """
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "shepherd-home"))
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit" / "audit.db"))
    home = tmp_path / "shepherd-home"
    for pid, role in (("admin-a", "skill-admin"), ("bob", "standard")):
        prof = home / "profiles" / pid
        prof.mkdir(parents=True)
        (prof / "profile.yaml").write_text(f"role: {role}\n", encoding="utf-8")
    return home


def _handler():
    return SKILL_TOOL_DEF["handler"]


def _audit_rows() -> list[dict]:
    conn = sqlite3.connect(audit_db_path())
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM skill_publish_events ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _l2(home: Path, name: str) -> Path:
    return home / "skills" / name / "SKILL.md"


# ══════════════════════════════════════════════════════════════════════
# 1 · list 动作（原 skills_list 工具）
# ══════════════════════════════════════════════════════════════════════


def _make_skill_dir(parent: Path, name: str, description: str = "A test skill") -> Path:
    d = parent / name
    d.mkdir()
    md = d / "SKILL.md"
    md.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n"
        f"# {name}\n\nUse when: testing.\n"
    )
    return d


class TestSkillListAction:
    @pytest.mark.asyncio
    async def test_empty_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = await _handler()(
                action="list", skills_dir="unused", _skills_dir_override=tmp,
            )
            assert "No SKILL.md files" in result

    @pytest.mark.asyncio
    async def test_single_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_skill_dir(Path(tmp), "test-skill", "A test skill")
            result = await _handler()(
                action="list", skills_dir="unused", _skills_dir_override=tmp,
            )
            assert "test-skill" in result
            assert "A test skill" in result
            assert "Triggers" in result

    @pytest.mark.asyncio
    async def test_multiple_skills(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _make_skill_dir(base, "skill-a", "First skill")
            _make_skill_dir(base, "skill-b", "Second skill")
            result = await _handler()(
                action="list", skills_dir="unused", _skills_dir_override=tmp,
            )
            assert "skill-a" in result
            assert "skill-b" in result

    @pytest.mark.asyncio
    async def test_list_is_not_gated(self, _pub_env, monkeypatch):
        """list 是读动作 ⇒ standard 角色也能列（门禁只管 create/patch/archive）。"""
        monkeypatch.setenv("SHEPHERD_PROFILE", "bob")
        with tempfile.TemporaryDirectory() as tmp:
            _make_skill_dir(Path(tmp), "readable-skill", "Readable")
            result = await _handler()(
                action="list", skills_dir="unused", _skills_dir_override=tmp,
            )
            assert "readable-skill" in result
            assert "permission denied" not in result.lower()


class TestSkillListDefaultLayers:
    """默认路径（**不**注入 override）⇒ 扫全层 + 同名按层优先级去重。

    回归：list 动作合并后仍残留旧 ``skills_list`` 的 ``skills_dir`` 参数，
    缺省值是**相对路径** ``"skills"`` —— 进程 cwd 下没有该目录 ⇒ 永远回
    ``Directory not found``。上面 4 条用例全部走 ``_skills_dir_override``，
    默认路径零覆盖，这个 bug 才漏到了线上。
    """

    @pytest.fixture
    def _layered(self, tmp_path, monkeypatch):
        """假 L3/L2/L1 三层 + 指向它们的 SHEPHERD_HOME / SHEPHERD_FLOW_HOME。"""
        home = tmp_path / "home"
        repo = tmp_path / "repo"
        monkeypatch.setenv("SHEPHERD_HOME", str(home))
        monkeypatch.setenv("SHEPHERD_FLOW_HOME", str(repo))
        monkeypatch.setenv("SHEPHERD_PROFILE", "layer-probe")
        l3 = home / "profiles" / "layer-probe" / "skills"
        l2 = home / "skills"
        l1 = repo / "src" / "shepherd" / "skills"
        for d in (l3, l2, l1, l1 / "builtin"):
            d.mkdir(parents=True, exist_ok=True)
        return {"l3": l3, "l2": l2, "l1": l1}

    @pytest.mark.asyncio
    async def test_default_paths_scan_every_layer(self, _layered):
        _make_skill_dir(_layered["l3"], "l3-skill", "From profile layer")
        _make_skill_dir(_layered["l2"], "l2-skill", "From shared layer")
        _make_skill_dir(_layered["l1"], "l1-skill", "From engine layer")

        result = await _handler()(action="list")

        assert "Directory not found" not in result
        for name, desc in (
            ("l3-skill", "From profile layer"),
            ("l2-skill", "From shared layer"),
            ("l1-skill", "From engine layer"),
        ):
            assert name in result, name
            assert desc in result, desc

    @pytest.mark.asyncio
    async def test_default_paths_dedupe_higher_layer_wins(self, _layered):
        """同名跨三层 ⇒ 只出一次，且是 L3 版本（L3 遮蔽 L2，L2 遮蔽 L1）。"""
        _make_skill_dir(_layered["l3"], "dup-skill", "L3 version")
        _make_skill_dir(_layered["l2"], "dup-skill", "L2 version")
        _make_skill_dir(_layered["l1"], "dup-skill", "L1 version")

        result = await _handler()(action="list")

        assert "L3 version" in result
        assert "L2 version" not in result
        assert "L1 version" not in result
        assert result.count("dup-skill") == 1

    @pytest.mark.asyncio
    async def test_default_paths_read_folded_description(self, _layered):
        """YAML 折叠块 ``description: >`` ⇒ 索引里读到完整描述（不是 ``>``）。"""
        d = _layered["l2"] / "folded-skill"
        d.mkdir()
        (d / "SKILL.md").write_text(
            "---\n"
            "name: folded-skill\n"
            "description: >\n"
            "  A folded description that\n"
            "  spans two lines.\n"
            "---\n\n"
            "# folded-skill\n\n"
            "Use when: testing folded descriptions.\n",
            encoding="utf-8",
        )

        result = await _handler()(action="list")

        assert "A folded description that spans two lines." in result

    @pytest.mark.asyncio
    async def test_default_paths_display_name_collision_keeps_both(self, _layered):
        """① 误吞回归：A 的 frontmatter ``name`` 恰好等于 B 的**目录名** ⇒ 两条都在。

        修前 ``seen`` 混收目录名与 frontmatter name：``a-skill`` 先被扫到并把
        ``b-real`` 写进 ``seen`` ⇒ 真·目录 ``b-real`` 被判成重复**整条吞掉**。
        判据 A 之后去重键是目录名，展示名不参与 ⇒ 吞不掉；展示名 ≠ 目录名时
        索引补标 ``(dir: …)``，顺带堵掉「列得出来、``view`` 不到」的假条目。
        """
        _make_skill_dir(_layered["l2"], "b-real", "真·b-real 技能")
        collided = _layered["l2"] / "a-skill"
        collided.mkdir()
        (collided / "SKILL.md").write_text(
            "---\nname: b-real\ndescription: A 的展示名故意叫 b-real\n---\n",
            encoding="utf-8",
        )

        result = await _handler()(action="list")

        assert "真·b-real 技能" in result, "真·b-real 被展示名撞掉了（去重键没归位到目录名）"
        assert "A 的展示名故意叫 b-real" in result
        assert "(dir: a-skill)" in result, "展示名 ≠ 目录名必须补标目录名"
        assert result.count("**b-real**") == 2, "两条技能都该列出来"

    @pytest.mark.asyncio
    async def test_default_paths_cross_layer_shadow_uses_dir_key(self, _layered):
        """② 跨层同名遮蔽：按**目录名**判 ⇒ L3 胜、只出一次，败者连展示名都不漏。

        遮蔽键若退回 frontmatter ``name``，藏着别名展示名的下层目录就会漏出第二条。
        """
        _make_skill_dir(_layered["l3"], "dup-skill", "L3 version")
        for layer in ("l2", "l1"):
            d = _layered[layer] / "dup-skill"
            d.mkdir()
            (d / "SKILL.md").write_text(
                "---\n"
                "name: dup-skill-alias\n"
                f"description: {layer.upper()} version\n"
                "---\n",
                encoding="utf-8",
            )

        result = await _handler()(action="list")

        assert "L3 version" in result
        assert "L2 version" not in result and "L1 version" not in result
        assert "dup-skill-alias" not in result, "败者的展示名漏了出来（遮蔽没按目录名判）"
        assert result.count("**dup-skill**") == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "indicator", [">", "|", ">-", "|-", ">+", "|+", ">2", "|2-"]
    )
    async def test_default_paths_block_scalar_indicator_is_no_description(
        self, _layered, indicator
    ):
        """③ 块标量兜底：无 frontmatter 时 ``description: >`` 不得回落成指示符本身。

        逐行正则只能拿到 ``>`` / ``|`` 这类指示符 —— 索引里描述退化为一个尖括号。
        判据 B：指示符 ⇒ ``(no description)``。
        """
        d = _layered["l2"] / "legacy-skill"
        d.mkdir()
        (d / "SKILL.md").write_text(
            f"# legacy-skill\n\n正文\n\ndescription: {indicator}\n  块标量正文\n",
            encoding="utf-8",
        )

        result = await _handler()(action="list")

        assert "(no description)" in result
        assert f"**legacy-skill**: {indicator}" not in result

    @pytest.mark.asyncio
    async def test_default_paths_single_line_starting_with_gt_not_misfired(
        self, _layered
    ):
        """判据 B 取「整串只由指示符字符组成」⇒ ``description: > 2 年经验`` 不误伤。

        取「首字符是 ``>``」就会把这条正常单行描述也判成块标量。
        """
        d = _layered["l2"] / "gt-skill"
        d.mkdir()
        (d / "SKILL.md").write_text(
            "# gt-skill\n\n正文\n\ndescription: > 2 年经验\n", encoding="utf-8"
        )

        result = await _handler()(action="list")

        assert "**gt-skill**: > 2 年经验" in result

    # ── 触发词来源（声明 > 叙述）· trigger source ──────────────────

    _FLOW_SKILL = (
        "---\n"
        "name: flow-skill\n"
        "description: A process skill\n"
        "process_contract:\n"
        "  triggers:\n"
        "    - id: main\n"
        "      patterns:\n"
        "        - '新建.*流程'\n"
        "        - '流程固化'\n"
        "      priority: 16\n"
        "---\n\n"
        "# flow-skill\n\n"
        "用户说「新建流程」时触发（正文提一句 triggers 也算叙述）。\n"
    )

    @pytest.mark.asyncio
    async def test_contract_triggers_are_the_declared_patterns(self, _layered):
        """④ 结构化声明优先：索引展示 ``process_contract.triggers.patterns``。

        语义判据：这份声明才是**引擎真正注册**的触发来源（FlowScanner 读它），
        索引要答「什么话能触发这个技能」就该读它，而不是在正文里模糊匹配字样。
        """
        d = _layered["l2"] / "flow-skill"
        d.mkdir()
        (d / "SKILL.md").write_text(self._FLOW_SKILL, encoding="utf-8")

        result = await _handler()(action="list")

        assert "新建.*流程" in result and "流程固化" in result
        assert "- id: main" not in result, "YAML 结构不是触发词（旧实现把整行当触发词了）"

    @pytest.mark.asyncio
    async def test_contract_triggers_ignore_body_prose(self, _layered):
        """⑤ 正文里的 ``triggers`` 字样是**叙述**，不是声明 ⇒ 不进索引。

        回归：旧实现扫**全文**逐行匹配 ``Triggers``（且 ``\\s*`` 能跨行），
        于是 create-flow 正文 10 处「triggers」全被当成触发词，索引里出现
        ``骨架占位``、``待 Step 5 定稿``、``- id: main`` 这类碎片。
        """
        d = _layered["l2"] / "prose-skill"
        d.mkdir()
        (d / "SKILL.md").write_text(
            "---\n"
            "name: prose-skill\n"
            "description: P\n"
            "process_contract:\n"
            "  triggers:\n"
            "    - id: main\n"
            "      patterns:\n"
            "        - '真触发词'\n"
            "      priority: 16\n"
            "---\n\n"
            "# prose-skill\n\n"
            "Triggers:\n"
            "- 这里提到 triggers 只是在讲故事\n\n"
            "Step 2 填 frontmatter（含 triggers 骨架占位）\n",
            encoding="utf-8",
        )

        result = await _handler()(action="list")

        assert "真触发词" in result
        assert "骨架占位" not in result, "正文叙述被当成了触发词"
        assert "在讲故事" not in result, "正文叙述被当成了触发词"

    @pytest.mark.asyncio
    async def test_contract_triggers_ordered_by_priority_desc(self, _layered):
        """⑥ 组间按 ``priority`` 降序（高优先先匹配 ⇒ 先展示），pattern 去重保序。"""
        d = _layered["l2"] / "ranked-skill"
        d.mkdir()
        (d / "SKILL.md").write_text(
            "---\n"
            "name: ranked-skill\n"
            "description: R\n"
            "process_contract:\n"
            "  triggers:\n"
            "    - id: low\n"
            "      patterns: ['low-a', 'shared']\n"
            "      priority: 10\n"
            "    - id: high\n"
            "      patterns: ['high-a', 'shared']\n"
            "      priority: 90\n"
            "---\n\n"
            "# ranked-skill\n",
            encoding="utf-8",
        )

        result = await _handler()(action="list")

        assert result.index("high-a") < result.index("low-a"), "高优先级组该排在前面"
        assert result.count("shared") == 1, "跨组重复 pattern 应去重"

    @pytest.mark.asyncio
    async def test_legacy_body_triggers_without_contract(self, _layered):
        """⑦ 无结构化声明 ⇒ 回落正文老式写法（老式技能不能被这次改动打死）。"""
        _make_skill_dir(_layered["l2"], "legacy-skill", "Legacy")
        d = _layered["l2"] / "legacy-skill" / "SKILL.md"
        d.write_text(
            "---\nname: legacy-skill\ndescription: Legacy\n---\n\n"
            "# legacy-skill\n\nUse when: 排查死锁。\n",
            encoding="utf-8",
        )

        result = await _handler()(action="list")

        assert "排查死锁" in result

    @pytest.mark.asyncio
    async def test_legacy_scan_does_not_swallow_next_line(self, _layered):
        """⑧ 分隔符不跨行回归：``triggers:`` 换行后的 ``- id: main`` 不得被捕获。

        旧实现 ``[[:\\s]\\s]*(.+)`` 里 ``\\s*`` 吃掉换行 ⇒ 触发词变成下一行的 YAML。
        """
        d = _layered["l2"] / "legacy-multiline"
        d.mkdir()
        (d / "SKILL.md").write_text(
            "# legacy-multiline\n\n正文\n\ntriggers:\n- id: main\n"
            "  patterns:\n    - 'foo'\n",
            encoding="utf-8",
        )

        result = await _handler()(action="list")

        assert "- id: main" not in result, "跨行正则把下一行的 YAML 结构吃成了触发词"

    @pytest.mark.asyncio
    async def test_legacy_scan_ignores_prose_mentions(self, _layered):
        """⑨ 句中提及不是触发行：叙述里的 ``triggers`` / ``when to use`` 不算。

        回归：现网 L1 的三处命中全是叙述（``Old format with `triggers`…``、
        ``… and when to use it.``），索引里 Triggers 退化成半句话。
        """
        d = _layered["l2"] / "prose-legacy"
        d.mkdir()
        (d / "SKILL.md").write_text(
            "# prose-legacy\n\n"
            "- **Legacy**: Old format with `triggers`, `type` → needs conversion\n"
            "- **Has triggers field**: Drop `triggers`, merge keywords\n"
            "  What the skill does and when to use it. Include keywords for\n",
            encoding="utf-8",
        )

        result = await _handler()(action="list")

        assert "needs conversion" not in result, "句中提及被当成了触发词"
        assert "Include keywords for" not in result, "句中提及被当成了触发词"

    @pytest.mark.asyncio
    async def test_legacy_scan_accepts_decorated_heading(self, _layered):
        """⑩ 行首装饰不吃掉真声明：``## Triggers: …`` / ``- **Use when**: …`` 仍算。"""
        d = _layered["l2"] / "decorated-legacy"
        d.mkdir()
        (d / "SKILL.md").write_text(
            "# decorated-legacy\n\n"
            "## Triggers: 触发词一\n\n"
            "- **Use when**: 触发词二\n\n"
            "## Triggers\n",
            encoding="utf-8",
        )

        result = await _handler()(action="list")

        assert "触发词一" in result
        assert "触发词二" in result


# ══════════════════════════════════════════════════════════════════════
# 2 · 工具定义 + 注册表（模型可读面）
# ══════════════════════════════════════════════════════════════════════


class TestToolDefinition:
    def test_name(self):
        assert SKILL_TOOL_DEF["name"] == "skill"

    def test_has_handler(self):
        assert callable(SKILL_TOOL_DEF["handler"])

    def test_action_enum_and_required(self):
        schema = SKILL_TOOL_DEF["input_schema"]
        assert schema["required"] == ["action"]
        assert schema["properties"]["action"]["enum"] == list(SKILL_ACTIONS)
        assert set(SKILL_ACTIONS) == set(READ_ACTIONS) | set(PUBLISH_ACTIONS)
        assert set(SKILL_ACTIONS) == {"view", "list", "create", "patch", "archive"}

    def test_description_mentions_every_action(self):
        """§3.4 纪律：``description`` 逐动作写一句（否则「能归档」这件事读不到）。"""
        desc = SKILL_TOOL_DEF["description"]
        for action in SKILL_ACTIONS:
            assert action in desc, action
        assert "archive" in desc and "_archived/" in desc

    def test_schema_has_no_stale_skills_dir_param(self):
        """模型可读面不留旧 ``skills_list`` 的参数残留（相对路径 = 静默永远失败）。"""
        props = SKILL_TOOL_DEF["input_schema"]["properties"]
        assert "skills_dir" not in props
        assert set(props) == {"action", "name", "content"}

    def test_registry_exposes_only_the_merged_name(self):
        """旧工具名不再出现在模型可读面：注册表里既没有 skill_view / skills_list /
        skill_publish，也没有它们的别名。"""
        from shepherd.core.loop import _build_registry

        names = {s["name"] for s in _build_registry().get_schemas()}
        assert "skill" in names
        for stale in ("skill_view", "skills_list", "skill_publish"):
            assert stale not in names, stale

    @pytest.mark.asyncio
    async def test_unknown_action_lists_valid_actions(self):
        out = await _handler()(action="delete", name="x")
        assert "Invalid action" in out
        for action in SKILL_ACTIONS:
            assert action in out

    @pytest.mark.asyncio
    async def test_missing_action_is_reported(self):
        out = await _handler()()
        assert "action is required" in out


# ══════════════════════════════════════════════════════════════════════
# 3 · 发布动作（原 skill_publish 工具）
# ══════════════════════════════════════════════════════════════════════


async def test_standard_profile_denied_without_writes(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "bob")
    result = await _handler()(action="create", name="sample-skill", content=SAMPLE_SKILL)
    assert "permission denied" in result.lower() and "无发布权限" in result
    assert not _l2(_pub_env, "sample-skill").exists()  # 无任何写操作
    rows = _audit_rows()
    assert rows and rows[-1]["operator_profile"] == "bob"
    assert rows[-1]["role"] == "standard"
    assert rows[-1]["result"] == "denied"
    assert rows[-1]["action"] == "create"
    assert rows[-1]["name"] == "sample-skill"


async def test_create_publishes_skill(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    result = await _handler()(action="create", name="sample-skill", content=SAMPLE_SKILL)
    assert "Published to shared layer" in result
    assert _l2(_pub_env, "sample-skill").exists()
    written = _l2(_pub_env, "sample-skill").read_text(encoding="utf-8")
    assert "name: sample-skill" in written
    assert "Body text." in written
    rows = _audit_rows()
    assert rows and rows[-1]["result"] == "ok"
    assert rows[-1]["operator_profile"] == "admin-a"
    assert rows[-1]["role"] == "skill-admin"


async def test_create_requires_frontmatter(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    result = await _handler()(action="create", name="sample-skill",
                              content="# No Frontmatter\nbody")
    assert "frontmatter" in result.lower()
    assert not _l2(_pub_env, "sample-skill").exists()


async def test_create_frontmatter_name_mismatch(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    content = SAMPLE_SKILL.replace("name: sample-skill", "name: other-skill")
    result = await _handler()(action="create", name="sample-skill", content=content)
    assert "does not match" in result
    assert not _l2(_pub_env, "sample-skill").exists()


async def test_create_requires_description(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    content = SAMPLE_SKILL.replace(
        'description: "A sample shared skill for testing the publish channel."',
        "",
    )
    result = await _handler()(action="create", name="sample-skill", content=content)
    assert "description" in result.lower()
    assert not _l2(_pub_env, "sample-skill").exists()


async def test_create_invalid_name_rejected(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    result = await _handler()(action="create", name="bad_name", content=SAMPLE_SKILL)
    assert "Invalid skill name" in result
    assert not (Path(_pub_env) / "skills" / "bad_name").exists()


async def test_create_duplicate_in_l3_conflicts(_pub_env, monkeypatch):
    """L3（profile 私有层）已有同名 → 冲突拒绝（避免 L2 被自己 L3 遮蔽）。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    l3 = Path(_pub_env) / "profiles" / "admin-a" / "skills" / "dup-skill"
    l3.mkdir(parents=True)
    (l3 / "SKILL.md").write_text("---\nname: dup-skill\ndescription: x\n---\n", encoding="utf-8")
    content = SAMPLE_SKILL.replace("sample-skill", "dup-skill")
    result = await _handler()(action="create", name="dup-skill", content=content)
    assert "collision" in result or "冲突" in result
    assert not _l2(_pub_env, "dup-skill").exists()
    rows = _audit_rows()
    assert rows and rows[-1]["name"] == "dup-skill"


async def test_create_shadow_builtin_warns(_pub_env, monkeypatch, tmp_path):
    """L1 builtin 同名 → 允许发布但审计注明遮蔽（L2 加载优先于 L1）。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    # 用 SHEPHERD_FLOW_HOME 重定向 fake 引擎目录，避免触碰真实仓库
    flow_home = tmp_path / "flow"
    monkeypatch.setenv("SHEPHERD_FLOW_HOME", str(flow_home))
    builtin = flow_home / "src" / "shepherd" / "skills" / "builtin" / "shadow-skill"
    builtin.mkdir(parents=True)
    (builtin / "SKILL.md").write_text("---\nname: shadow-skill\ndescription: builtin\n---\n", encoding="utf-8")

    content = SAMPLE_SKILL.replace("sample-skill", "shadow-skill")
    result = await _handler()(action="create", name="shadow-skill", content=content)
    assert "Published to shared layer" in result
    assert "shadows builtin" in result
    assert _l2(_pub_env, "shadow-skill").exists()
    rows = _audit_rows()
    assert rows and rows[-1]["result"] == "ok"
    assert "shadows builtin" in rows[-1]["detail"]


async def test_create_duplicate_in_l2_uses_patch(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    await _handler()(action="create", name="sample-skill", content=SAMPLE_SKILL)
    result = await _handler()(action="create", name="sample-skill", content=SAMPLE_SKILL)
    assert "Already published" in result
    assert "patch" in result


async def test_patch_appends_to_existing(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    await _handler()(action="create", name="sample-skill", content=SAMPLE_SKILL)
    result = await _handler()(action="patch", name="sample-skill",
                              content="## Update\nExtra notes.")
    assert "patched" in result
    written = _l2(_pub_env, "sample-skill").read_text(encoding="utf-8")
    assert "Extra notes." in written
    rows = _audit_rows()
    assert rows and rows[-1]["result"] == "ok" and rows[-1]["action"] == "patch"


async def test_patch_missing_skill_errors(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    result = await _handler()(action="patch", name="ghost-skill", content="x")
    assert "Not published" in result
    rows = _audit_rows()
    assert rows and rows[-1]["result"] == "error"


async def test_archive_moves_to_archived(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    await _handler()(action="create", name="sample-skill", content=SAMPLE_SKILL)
    result = await _handler()(action="archive", name="sample-skill")
    assert "archived" in result.lower()
    assert not (Path(_pub_env) / "skills" / "sample-skill").exists()
    archived = Path(_pub_env) / "skills" / "_archived" / "sample-skill"
    assert (archived / "SKILL.md").is_file()
    rows = _audit_rows()
    assert rows and rows[-1]["result"] == "ok" and rows[-1]["action"] == "archive"


async def test_archive_missing_skill_errors(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    result = await _handler()(action="archive", name="ghost-skill")
    assert "Not published" in result
    rows = _audit_rows()
    assert rows and rows[-1]["result"] == "error"


async def test_empty_name_rejected(_pub_env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    result = await _handler()(action="create", name="  ", content=SAMPLE_SKILL)
    assert "required" in result.lower()


async def test_write_actions_are_role_gated_for_standard(_pub_env, monkeypatch):
    """三个写动作都过同一道门禁（标准角色逐个被拒 + 逐个留痕 denied）。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "bob")
    for action in sorted(PUBLISH_ACTIONS):
        result = await _handler()(action=action, name="sample-skill",
                                  content=SAMPLE_SKILL)
        assert "无发布权限" in result, action
    assert not (Path(_pub_env) / "skills" / "sample-skill").exists()
    rows = _audit_rows()
    assert [r["action"] for r in rows] == sorted(PUBLISH_ACTIONS)
    assert all(r["result"] == "denied" for r in rows)
