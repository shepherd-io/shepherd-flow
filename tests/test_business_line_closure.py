"""业务线定义**引用闭合**·装载时硬校验 · 验收单测.

设计依据 · Design: docs/design/business-line.md
  §3.4 引用闭合（装载时四条硬校验的第 1 / 2 / 3 条）
  §4.1 装配解析（缺绑定**显式报错**，不静默退化）
  §八 待落地 第 2 步「引用闭合」

断言的是**硬约束逐条**（本文件与 `test_business_line_layers.py` 的分工：那边管分层
与覆盖，这边管**引用的闭合性**）：

  1. **引用存在**（B1）—— 引用的技能必须在**本层及更低层**真实存在；
     `L3` 定义可用 `L3 ∪ L2 ∪ L1`，`L2` → `L2 ∪ L1`，`L1` → 只能 `L1`
  2. **不跨层上引**（B2）—— 低层定义不得引用高层技能，报错文案要说明
     「该技能在哪一层、定义该下沉到哪一层」
  3. **环境画像完整**（B3）—— 声明在 `host_profiles` 里的 host 必须配清单：
     装配该 host ⇒ **显式报错**（不再是静默空清单）
  4. **存量定义不被打破** —— `ops-check` 的引用全在 L1 ⇒ 照常装载 + 解析
  5. **无逃生门** —— 公开入口不接受「跳过校验」的开关（校验一旦可关就等于不存在）

技能枚举**只有一套实现**（`skills/loader.skill_names_by_layer`）—— 本文件用真实技能目录
夹具验证它被业务线侧正确消费。
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from shepherd.flow import business_line as BL

PROFILE = "agent-closure"

#: 仓库内实际存在的 L1 技能（引用闭合的正例用它们 —— 不依赖夹具造技能）。
L1_SKELETON = "ops-flow"
L1_CHECKLIST = "ops-check-linux-checklist"
L1_KNOWLEDGE = "shepherd-story"


# ── 夹具 ─────────────────────────────────────────────────────────

def _skill(root: Path, name: str) -> None:
    """在给定技能目录下放一个技能（``<root>/<name>/SKILL.md``）。"""
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: 引用闭合夹具\nshepherd_category: capability\n---\n\n正文\n",
        encoding="utf-8",
    )


def _def_text(
    key: str,
    *,
    skeleton: str = L1_SKELETON,
    hosts: tuple[str, ...] = ("linux",),
    checklists: dict[str, list[str]] | None = None,
    capabilities: tuple[str, ...] = (),
    knowledge: tuple[str, ...] = (),
) -> str:
    """拼一份定义 YAML（只含本卡关心的字段）。"""
    out = [
        f"key: {key}",
        f"name: {key}",
        f"skeleton: {skeleton}",
        f"host_profiles: [{', '.join(hosts)}]",
    ]
    if checklists:
        out.append("checklists:")
        for host, names in checklists.items():
            out.append(f"  {host}:")
            out.extend(f"    - {n}" for n in names)
    if capabilities:
        out.append("capabilities: [" + ", ".join(capabilities) + "]")
    if knowledge:
        out.append("knowledge: [" + ", ".join(knowledge) + "]")
    return "\n".join(out) + "\n"


def _write_def(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """分层 ``SHEPHERD_HOME``（L3 / L2 目录由用例按需创建；L1 由 :func:`_l1_defs` 指定）。"""
    h = tmp_path / "shepherd-home"
    monkeypatch.setenv("SHEPHERD_HOME", str(h))
    monkeypatch.setenv("SHEPHERD_PROFILE", PROFILE)
    return h


def _l1_defs(tmp_path: Path, monkeypatch, text: str) -> Path:
    """把 **L1 定义目录**指到夹具目录（本卡的 L1 用例都从这里出，不碰仓库内联定义）。"""
    d = tmp_path / "l1-defs"
    _write_def(d / "line.yaml", text)
    monkeypatch.setattr(BL, "default_definitions_dir", lambda: str(d))
    return d


# ── B1 · 引用存在 ────────────────────────────────────────────────

class TestReferenceExists:
    def test_l1_definition_with_unknown_skill_screams(self, tmp_path, monkeypatch, home):
        """B1：`L1` 定义引用**不存在的技能** ⇒ 硬报错（key / 字段 / 技能名 / 层 / 改法齐全）。"""
        _l1_defs(
            tmp_path,
            monkeypatch,
            _def_text("ghost-ref", skeleton="no-such-skill", checklists={"linux": [L1_CHECKLIST]}),
        )
        with pytest.raises(BL.BusinessLineError) as ei:
            BL.load_all()
        msg = str(ei.value)
        assert "ghost-ref" in msg                      # 哪条定义
        assert "no-such-skill" in msg                  # 缺哪个技能
        assert "skeleton" in msg                       # 哪个字段引的
        assert BL.LAYER_BUILTIN in msg                 # 定义在哪一层
        assert "先创建技能" in msg                      # 改法可操作

    @pytest.mark.parametrize(
        "field, extra",
        [
            ("skeleton", {"skeleton": "ghost-skill", "checklists": {"linux": [L1_CHECKLIST]}}),
            ("checklists[linux]", {"checklists": {"linux": ["ghost-skill"]}}),
            ("capabilities", {"checklists": {"linux": [L1_CHECKLIST]}, "capabilities": ("ghost-skill",)}),
            ("knowledge", {"checklists": {"linux": [L1_CHECKLIST]}, "knowledge": ("ghost-skill",)}),
        ],
    )
    def test_every_reference_field_is_checked(self, tmp_path, monkeypatch, home, field, extra):
        """四个引用字段逐个受检（骨架 / 清单 / 能力 / 知识）—— 漏一个就是一条悬空引用。"""
        _l1_defs(tmp_path, monkeypatch, _def_text("field-ref", **extra))
        with pytest.raises(BL.BusinessLineError) as ei:
            BL.load_all()
        msg = str(ei.value)
        assert field in msg and "ghost-skill" in msg

    def test_l3_definition_may_reference_l3_l2_and_l1_skills(self, home):
        """B1 正例：`L3` 定义可用 `L3 ∪ L2 ∪ L1` 技能（各层各取一件）。"""
        _skill(home / "profiles" / PROFILE / "skills", "l3-tool")
        _skill(home / "skills", "l2-tool")
        _write_def(
            home / "profiles" / PROFILE / "business_lines" / "mix.yaml",
            _def_text(
                "mix",
                skeleton=L1_SKELETON,                       # L1
                checklists={"linux": ["l2-tool"]},          # L2
                capabilities=("l3-tool",),                  # L3
                knowledge=(L1_KNOWLEDGE,),                  # L1
            ),
        )
        lines = BL.load_all()
        assert "mix" in lines and "ops-check" in lines      # L3 新增与 L1 内置并存
        assert BL.resolve("mix", "linux").checklists == ("l2-tool",)

    def test_overridden_lower_copy_is_validated_too(self, home):
        """被覆盖的低层副本**同样在册**（它随框架发到别的部署上）—— 悬空照样报错。"""
        _write_def(
            home / "profiles" / PROFILE / "business_lines" / "ops-check.yaml",
            _def_text("ops-check", checklists={"linux": [L1_CHECKLIST]}),      # L3 生效（合法）
        )
        _write_def(
            home / "business_lines" / "ops-check.yaml",
            _def_text("ops-check", skeleton="no-such-skill", checklists={"linux": [L1_CHECKLIST]}),
        )
        with pytest.raises(BL.BusinessLineError) as ei:
            BL.load_all()
        assert "no-such-skill" in str(ei.value)


# ── B2 · 不跨层上引 ──────────────────────────────────────────────

class TestNoUpwardReference:
    def test_l1_definition_referencing_l3_skill_is_refused(self, tmp_path, monkeypatch, home):
        """B2：`L1` 内置定义引用只在 `L3` 存在的技能 ⇒ 报错，并指出「下沉到哪一层」。"""
        _skill(home / "profiles" / PROFILE / "skills", "l3-only")
        _l1_defs(
            tmp_path,
            monkeypatch,
            _def_text("inner", skeleton="l3-only", checklists={"linux": [L1_CHECKLIST]}),
        )
        with pytest.raises(BL.BusinessLineError) as ei:
            BL.load_all()
        msg = str(ei.value)
        assert "inner" in msg and "l3-only" in msg
        assert BL.LAYER_PROFILE in msg                 # 该技能在哪一层
        assert "下沉到" in msg                          # 该把定义放哪层

    def test_l2_definition_referencing_l3_skill_is_refused(self, home):
        """B2：`L2` 共享定义同样不得上引 `L3` 技能（否则别的执行者拿到就悬空）。"""
        _skill(home / "profiles" / PROFILE / "skills", "l3-only")
        _write_def(
            home / "business_lines" / "shared.yaml",
            _def_text("shared", skeleton="l3-only", checklists={"linux": [L1_CHECKLIST]}),
        )
        with pytest.raises(BL.BusinessLineError) as ei:
            BL.load_all()
        msg = str(ei.value)
        assert "shared" in msg and "l3-only" in msg and BL.LAYER_PROFILE in msg

    def test_l2_definition_referencing_l1_skill_is_fine(self, home):
        """B2 正例：共享定义只引用 `L1 ∪ L2` ⇒ 通过（「共享业务线只用共享技能」）。"""
        _skill(home / "skills", "l2-tool")
        _write_def(
            home / "business_lines" / "shared.yaml",
            _def_text("shared", skeleton=L1_SKELETON, checklists={"linux": ["l2-tool"]}),
        )
        assert BL.resolve("shared", "linux").skeleton == L1_SKELETON

    def test_higher_definition_may_use_a_name_that_also_lives_lower(self, home):
        """「哪一层都有」按**可用的那一层**算：`L3` 定义引用 `L1` 同名技能 ⇒ 通过。"""
        _skill(home / "profiles" / PROFILE / "skills", L1_SKELETON)   # L3 也有同名技能
        _write_def(
            home / "profiles" / PROFILE / "business_lines" / "own.yaml",
            _def_text("own", skeleton=L1_SKELETON, checklists={"linux": [L1_CHECKLIST]}),
        )
        assert BL.resolve("own", "linux").skeleton == L1_SKELETON


# ── B3 · 环境画像完整（补静默缺口）───────────────────────────────

class TestEnvironmentProfileComplete:
    def test_declared_host_without_checklist_is_refused_at_assembly(self, home):
        """B3：声明了 host 却**没配清单** ⇒ 装配该 host 时显式报错，不再给静默空清单。"""
        _write_def(
            home / "profiles" / PROFILE / "business_lines" / "gap.yaml",
            _def_text("gap", hosts=("linux", "windows"), checklists={"linux": [L1_CHECKLIST]}),
        )
        # 定义本身仍可装载：生长闭环要看得见「哪个环境还缺清单」（分析器据此出建议）
        assert BL.load_all()["gap"].host_profiles == ("linux", "windows")
        assert BL.resolve("gap", "linux").checklists == (L1_CHECKLIST,)

        with pytest.raises(BL.BusinessLineError) as ei:
            BL.resolve("gap", "windows")
        msg = str(ei.value)
        assert "gap" in msg and "windows" in msg
        assert "checklists" in msg and "改法" in msg    # 补哪个 host 的清单，一眼可见

    def test_undeclared_host_keeps_the_existing_error(self, home):
        """边界：host **不在** `host_profiles` ⇒ 仍是「不支持环境」的既有报错（不改）。"""
        _write_def(
            home / "profiles" / PROFILE / "business_lines" / "gap.yaml",
            _def_text("gap", hosts=("linux",), checklists={"linux": [L1_CHECKLIST]}),
        )
        with pytest.raises(BL.BusinessLineError) as ei:
            BL.resolve("gap", "macos")
        assert "不支持环境" in str(ei.value)


# ── 回归 · 存量定义 + 无逃生门 ───────────────────────────────────

class TestExistingDefinitionAndEscapeHatch:
    def test_ops_check_still_loads_and_resolves(self, home):
        """回归：`ops-check`（骨架 + 两套清单**全在 L1**）照常装载 + 解析。"""
        lines = BL.load_all()
        assert "ops-check" in lines
        assert BL.definition_sources()["ops-check"].layer == BL.LAYER_BUILTIN
        assert BL.resolve("ops-check", "linux").checklists == ("ops-check-linux-checklist",)
        assert BL.resolve("ops-check", "windows").checklists == ("ops-check-windows-checklist",)

    def test_explicit_dirs_check_existence_but_not_layers(self, tmp_path, home):
        """显式 ``dirs=`` 无层名（位次 ``#n``）⇒ 只做**存在性**校验，如实不做跨层判定。"""
        _skill(home / "profiles" / PROFILE / "skills", "l3-only")
        d = tmp_path / "elsewhere"
        _write_def(d / "x.yaml", _def_text("here", skeleton="l3-only", checklists={"linux": ["l3-only"]}))
        assert "here" in BL.load_all(dirs=[str(d)])
        assert BL.definition_sources(dirs=[str(d)])["here"].layer == "#1"

    def test_explicit_dirs_still_reject_unknown_skill(self, tmp_path, home):
        d = tmp_path / "elsewhere"
        _write_def(d / "x.yaml", _def_text("here", skeleton="no-such-skill", checklists={"linux": [L1_CHECKLIST]}))
        with pytest.raises(BL.BusinessLineError) as ei:
            BL.load_all(dirs=[str(d)])
        assert "no-such-skill" in str(ei.value)

    def test_tools_are_not_validated_as_skills(self, home):
        """边界：``tools`` 是**工具名**（框架 / 插件工具，且不分层）⇒ 不由技能侧裁决。"""
        _write_def(
            home / "business_lines" / "tool-line.yaml",
            _def_text("tool-line", checklists={"linux": [L1_CHECKLIST]})
            + "tools: [terminal, totally-made-up-tool]\n",
        )
        assert BL.resolve("tool-line", "linux").tools == ("terminal", "totally-made-up-tool")

    def test_public_entry_points_have_no_validation_skip(self):
        """硬约束：不提供「跳过校验」的逃生门（校验可关就等于不存在）。"""
        banned = ("skip", "validate", "lenient", "strict", "ignore", "force", "allow", "nocheck")
        entry_points = (
            BL.load_all,
            BL.load_layered,
            BL.load_definition,
            BL.definition_sources,
            BL.definition_dirs,
            BL.definitions_fingerprint,
            BL.validate_reference_closure,
            BL.resolve,
        )
        for fn in entry_points:
            params = [p for p in inspect.signature(fn).parameters]
            hits = [p for p in params if any(b in p.lower() for b in banned)]
            assert not hits, f"{fn.__name__} 出现了可疑的跳过开关: {hits}"
