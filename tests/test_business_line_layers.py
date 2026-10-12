"""业务线定义**分层**（L3 执行者专有 > L2 团队共享 > L1 引擎内置）· 验收单测.

设计依据 · Design: docs/design/business-line.md
  §三.2 存储与版本（分层与覆盖 · 「生效层」必须可查）
  §3.4 第 4 条（覆盖可见）
  §八 待落地 第 1 步「层叠通电」

断言的是分层机制的硬约束逐条（本文件与 `test_business_line.py` 的分工：那边是
**单层**行为基线，这边是**分层**）：

  1. 三层同名 key ⇒ 取 L3；L2 覆盖 L1
  2. 只有 L1 ⇒ 行为与单层**逐字不变**（回归基线）
  3. 同一 `key + host` 在分层下解析结果**逐字节一致**（设计 §4.1 判定性要求）
  4. 显式 ``dirs=`` 传入 ⇒ 不被分层默认值污染（既有契约）
  5. 跨层覆盖留一行痕（key / 生效层 / 被覆盖层）
  6. ``BusinessLine.to_dict()`` 字段集冻结 —— 它是定义集指纹（``rule_version``）的输入，
     **分层只决定「取哪一份」，不进指纹**
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from shepherd.flow import business_line as BL


# ── 夹具 ─────────────────────────────────────────────────────────

def _write(dirpath: Path, text: str, name: str = "ops-check.yaml") -> str:
    dirpath.mkdir(parents=True, exist_ok=True)
    (dirpath / name).write_text(text, encoding="utf-8")
    return str(dirpath)


def _ops_check(name: str) -> str:
    """与 L1 内置 ops-check **同名同形**的一份定义，只改显示名（覆盖的判据看得见）。"""
    return f"""
key: ops-check
name: {name}
skeleton: ops-flow
host_profiles: [linux, windows]
default_host: linux
checklists:
  linux: [ops-check-linux-checklist]
  windows: [ops-check-windows-checklist]
triggers: [运维检查]
"""


def _layered_home(
    tmp_path: Path,
    monkeypatch,
    *,
    l2: str | None = None,
    l3: str | None = None,
    profile: str = "agent-x",
) -> Path:
    """搭一个分层 ``SHEPHERD_HOME``（L2 / L3 目录**只在给了内容时才创建**）。

    运行身份取环境（``SHEPHERD_PROFILE``）—— 与技能侧同一个出口
    （``security.roles.current_profile_id``），测试也照这条路走，不另开旁路。
    """
    home = tmp_path / "shepherd-home"
    if l2 is not None:
        _write(home / "business_lines", l2)
    if l3 is not None:
        _write(home / "profiles" / profile / "business_lines", l3)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_PROFILE", profile)
    return home


def _dump(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


# ── A1 · 目录解析接上三层 ────────────────────────────────────────

class TestLayerResolution:
    def test_default_dirs_are_three_layers_in_priority_order(self, tmp_path, monkeypatch):
        home = _layered_home(tmp_path, monkeypatch)
        assert BL.definition_dirs() == [
            str(home / "profiles" / "agent-x" / "business_lines"),  # L3 执行者专有
            str(home / "business_lines"),                           # L2 团队共享
            BL.default_definitions_dir(),                            # L1 引擎内置
        ]

    def test_layer_labels_pair_with_dirs(self, tmp_path, monkeypatch):
        """「生效层」与目录**同源** —— 标签不是另写一份常量表。"""
        _layered_home(tmp_path, monkeypatch)
        layers = BL.definition_layers()
        assert [label for label, _ in layers] == [
            BL.LAYER_PROFILE, BL.LAYER_SHARED, BL.LAYER_BUILTIN,
        ]
        assert [d for _, d in layers] == BL.definition_dirs()

    def test_missing_l2_l3_dirs_are_tolerated(self, tmp_path, monkeypatch, capsys):
        """L2 / L3 尚未创建（目录不存在）⇒ 不报错、无留痕，只扫到 L1。"""
        _layered_home(tmp_path, monkeypatch)
        lines = BL.load_all()
        assert "ops-check" in lines
        assert capsys.readouterr().out == ""

    def test_explicit_dirs_bypass_the_ladder(self, tmp_path, monkeypatch):
        """硬约束（既有契约）：显式 ``dirs=`` **直接用传入值**，不被分层默认值污染。"""
        _layered_home(
            tmp_path, monkeypatch,
            l2=_ops_check("团队共享"),
            l3=_ops_check("执行者专有"),
        )
        explicit = _write(tmp_path / "elsewhere", _ops_check("外部"), "demo.yaml")
        assert BL.definition_dirs(dirs=[explicit]) == [explicit]
        assert set(BL.load_all(dirs=[explicit])) == {"ops-check"}
        assert BL.load_all(dirs=[explicit])["ops-check"].name == "外部"
        # 显式序列没有层名 ⇒ 如实记位次（不冒充 L3 / L2）
        assert BL.definition_sources(dirs=[explicit])["ops-check"].layer == "#1"


# ── A2 · 加载与覆盖（L3 > L2 > L1）───────────────────────────────

class TestLayerOverride:
    def test_l3_wins_over_l2_and_l1(self, tmp_path, monkeypatch):
        _layered_home(
            tmp_path, monkeypatch,
            l2=_ops_check("团队共享"),
            l3=_ops_check("执行者专有"),
        )
        assert BL.load_all()["ops-check"].name == "执行者专有"
        src = BL.definition_sources()["ops-check"]
        assert src.layer == BL.LAYER_PROFILE
        assert src.path.endswith("profiles/agent-x/business_lines/ops-check.yaml")

    def test_l2_wins_over_l1(self, tmp_path, monkeypatch):
        _layered_home(tmp_path, monkeypatch, l2=_ops_check("团队共享"))
        assert BL.load_all()["ops-check"].name == "团队共享"
        assert BL.definition_sources()["ops-check"].layer == BL.LAYER_SHARED

    def test_profile_only_definition_has_a_home(self, tmp_path, monkeypatch):
        """「执行者专有的业务线」有地方安放（本卡要解决的事）：L3 新增 key 与 L1 并存。"""
        _layered_home(
            tmp_path, monkeypatch,
            l3="key: own-line\nname: 专有新增线\nskeleton: ops-flow\nhost_profiles: [linux]\n",
        )
        lines = BL.load_all()
        assert "own-line" in lines and "ops-check" in lines
        assert BL.definition_sources()["own-line"].layer == BL.LAYER_PROFILE

    def test_override_is_whole_entry_not_field_merge(self, tmp_path, monkeypatch):
        """硬约束 3：同名 key **整条覆盖** —— 低层独有的字段**不得**漏进生效定义。"""
        _layered_home(
            tmp_path, monkeypatch,
            l2=_ops_check("团队共享").replace("triggers: [运维检查]", "triggers: [团队触发]"),
            l3="key: ops-check\nname: 执行者专有\nskeleton: ops-flow\nhost_profiles: [linux]\n",
        )
        line = BL.load_all()["ops-check"]
        assert line.name == "执行者专有"
        assert line.triggers == ()  # 低层 / 内置的触发词一个都没并进来
        assert line.checklists == {}

    def test_broken_definition_in_lower_layer_still_screams(self, tmp_path, monkeypatch):
        """坏定义必须响亮 —— 被覆盖的那份同样是人的资产（不因落选而静默）。"""
        _layered_home(tmp_path, monkeypatch, l2="key: [unclosed\n")
        with pytest.raises(BL.BusinessLineError):
            BL.load_all()


# ── A3 · 覆盖留痕（可见）─────────────────────────────────────────

class TestOverrideTrace:
    def test_trace_line_carries_key_layer_and_overridden(self):
        line = BL.trace_definition_override(
            "ops-check", layer=BL.LAYER_PROFILE, overridden=BL.LAYER_BUILTIN, path="x.yaml"
        )
        assert "key=ops-check" in line
        assert BL.LAYER_PROFILE in line          # 生效层
        assert BL.LAYER_BUILTIN in line          # 被覆盖的层
        assert "x.yaml" in line

    def test_override_leaves_a_trace_on_stdout(self, tmp_path, monkeypatch, capsys):
        """跨层覆盖 ⇒ 打一行人类可读留痕（网关不调 basicConfig ⇒ print 级）。"""
        _layered_home(
            tmp_path, monkeypatch,
            l2=_ops_check("团队共享"),
            l3=_ops_check("执行者专有"),
        )
        BL.load_all()
        out = capsys.readouterr().out
        assert "key=ops-check" in out
        assert f"生效层={BL.LAYER_PROFILE}" in out       # L3 收录 ⇒ 生效层是 L3
        assert f"被覆盖层={BL.LAYER_SHARED}" in out      # L2 那份被跳过
        assert f"被覆盖层={BL.LAYER_BUILTIN}" in out     # L1 那份也被跳过

    def test_l2_over_l1_trace_names_both_layers(self, tmp_path, monkeypatch, capsys):
        _layered_home(tmp_path, monkeypatch, l2=_ops_check("团队共享"))
        BL.load_all()
        out = capsys.readouterr().out
        assert f"生效层={BL.LAYER_SHARED}" in out
        assert f"被覆盖层={BL.LAYER_BUILTIN}" in out
        assert BL.LAYER_PROFILE not in out

    def test_distinct_keys_leave_no_trace(self, tmp_path, monkeypatch, capsys):
        """不同名 key 各就各位 ⇒ 不产生留痕（留痕只在真发生覆盖时）。"""
        _layered_home(
            tmp_path, monkeypatch,
            l3="key: own-line\nname: 专有新增线\nskeleton: ops-flow\nhost_profiles: [linux]\n",
        )
        BL.load_all()
        assert capsys.readouterr().out == ""


# ── A4 · 回归与判定性 ────────────────────────────────────────────

class TestLayeredRegression:
    def test_l1_only_is_unchanged_to_the_byte(self, tmp_path, monkeypatch):
        """回归：只有 L1 时，加载集与**单层**口径逐字不变（分层是纯增量）。"""
        _layered_home(tmp_path, monkeypatch)  # L2 / L3 目录都不创建
        layered = {k: v.to_dict() for k, v in BL.load_all().items()}
        single = {
            k: v.to_dict()
            for k, v in BL.load_all(dirs=[BL.default_definitions_dir()]).items()
        }
        assert _dump(layered) == _dump(single)
        assert BL.definition_sources()["ops-check"].layer == BL.LAYER_BUILTIN

    def test_resolution_is_deterministic_with_all_three_layers(self, tmp_path, monkeypatch, capsys):
        """硬约束（设计 §4.1）：同一 ``key + host`` 在任何时刻逐字节一致。"""
        _layered_home(
            tmp_path, monkeypatch,
            l2=_ops_check("团队共享"),
            l3=_ops_check("执行者专有"),
        )
        first = _dump(BL.resolve("ops-check", "linux").to_dict())
        BL.load_all()  # 再扫一遍（留痕与否不得改变取值）
        second = _dump(BL.resolve("ops-check", "linux").to_dict())
        assert first == second
        assert BL.definitions_fingerprint() == BL.definitions_fingerprint()
        capsys.readouterr()

    def test_lower_layer_assembly_is_used_when_higher_is_absent(self, tmp_path, monkeypatch):
        """分层不改变装配语义：L2 覆盖 L1 后，装配单跟着取 L2 的清单。"""
        _layered_home(
            tmp_path,
            monkeypatch,
            l2=_ops_check("团队共享").replace(
                "  linux: [ops-check-linux-checklist]",
                "  linux: [shared-linux-checklist]",
            ),
        )
        assert BL.resolve("ops-check", "linux").checklists == ("shared-linux-checklist",)
        assert BL.resolve("ops-check", "windows").checklists == ("ops-check-windows-checklist",)


class TestFingerprintInvariance:
    """硬约束 1：``to_dict()`` 是定义集指纹（事件里的 ``rule_version``）的输入。"""

    def test_to_dict_field_set_is_frozen(self):
        expected = {
            "key", "name", "skeleton", "host_profiles", "default_host", "checklists",
            "capabilities", "knowledge", "tools", "tracking", "track_level",
            "triggers", "aliases", "negative", "priority",
        }
        assert set(BL.load_definition("ops-check").to_dict()) == expected

    def test_same_definition_set_keeps_fingerprint_across_layers(self, tmp_path, monkeypatch):
        """同一份定义（内容逐字相同）从 L1 搬到 L3 ⇒ 指纹**不变**（分层不进 ``to_dict``）。"""
        _layered_home(tmp_path, monkeypatch)
        builtin = BL.definition_sources()["ops-check"]
        before = BL.definitions_fingerprint()

        l3 = tmp_path / "shepherd-home" / "profiles" / "agent-x" / "business_lines"
        l3.mkdir(parents=True, exist_ok=True)
        (l3 / "ops-check.yaml").write_text(
            Path(builtin.path).read_text(encoding="utf-8"), encoding="utf-8"
        )

        assert BL.definition_sources()["ops-check"].layer == BL.LAYER_PROFILE  # 真的换了层
        assert BL.definitions_fingerprint() == before                          # 指纹不动

    def test_fingerprint_changes_when_definition_changes(self, tmp_path, monkeypatch):
        _layered_home(tmp_path, monkeypatch)
        before = BL.definitions_fingerprint()
        _layered_home(tmp_path, monkeypatch, l3=_ops_check("执行者专有"))
        assert BL.definitions_fingerprint() != before
