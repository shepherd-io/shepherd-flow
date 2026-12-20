"""业务线（Business Line）定义 / 装配解析 / 命中事件 · 验收单测.

设计依据 · Design: docs/design/business-line.md
  §三 定义（字段 / 存储与版本 / 清单性质）
  §四 装配解析（纯查表 · 缺绑定显式报错 · 同一 key+host 逐字节一致）
  §五 命中（多命中出候选 · 否定词 · 环境画像即消歧维度）
  §六.2 事件模型（回执字段 = 采集字段的唯一来源）

本文件断言的是**硬约束逐条**：

  1. 解析确定性 —— 同 key+host 任意两次解析逐字节一致
  2. 零流程复制 —— 加环境画像后 skeleton 未改，骨架只有一份
  4. 旧名按新定义修正 —— 新增 owner_business_line（清单侧见 injector 单测）
"""

from __future__ import annotations

import json

import pytest

from shepherd.flow import business_line as BL


# ── 夹具 ─────────────────────────────────────────────────────────

def _write_def(dirpath, text: str, name: str = "line.yaml"):
    dirpath.mkdir(parents=True, exist_ok=True)
    p = dirpath / name
    p.write_text(text, encoding="utf-8")
    return str(dirpath)


MINIMAL_DEF = """
key: demo
name: 演示线
skeleton: coding-flow
host_profiles: [linux]
checklists:
  linux: [ops-check-linux-checklist]
triggers: [演示]
"""


# ── 定义加载（含设计文档里的 ops-check 装配样例）──────────────────

class TestOpsCheckDefinition:
    """验收：能加载设计文档里的 ops-check 装配样例（骨架 + linux/windows 两套清单）。"""

    def test_default_dir_loads_ops_check(self):
        lines = BL.load_all()
        assert "ops-check" in lines
        line = lines["ops-check"]
        assert line.name == "运维检查"
        assert line.skeleton == "ops-flow"
        assert line.host_profiles == ("linux", "windows")
        assert line.default_host == "linux"
        assert line.checklists["linux"] == ("ops-check-linux-checklist",)
        assert line.checklists["windows"] == ("ops-check-windows-checklist",)
        assert line.tracking == BL.TRACKING_FULL
        # 触发词 / 别名 / 否定词均有初始种子（统计闭环从这里生长）
        assert "运维检查" in line.triggers
        assert line.aliases
        assert line.negative

    def test_load_definition_by_key(self):
        line = BL.load_definition("ops-check")
        assert line.key == "ops-check"

    def test_unknown_key_raises(self):
        with pytest.raises(BL.BusinessLineError):
            BL.load_definition("no-such-line")

    def test_empty_key_raises(self):
        with pytest.raises(BL.BusinessLineError):
            BL.load_definition("")


# ── 装配解析 ─────────────────────────────────────────────────────

class TestAssemblyResolution:
    def test_two_hosts_share_one_skeleton(self):
        """硬约束 2：加环境画像后 skeleton 未改 —— 骨架只有一份，清单才分化。"""
        linux = BL.resolve("ops-check", "linux")
        windows = BL.resolve("ops-check", "windows")
        assert linux.skeleton == windows.skeleton == "ops-flow"
        assert linux.checklists == ("ops-check-linux-checklist",)
        assert windows.checklists == ("ops-check-windows-checklist",)
        assert linux.checklists != windows.checklists

    def test_resolution_is_deterministic_byte_for_byte(self):
        """硬约束 1：同 key+host 任意两次解析逐字节一致。"""
        first = BL.resolve("ops-check", "linux").to_dict()
        second = BL.resolve("ops-check", "linux").to_dict()
        dump = lambda d: json.dumps(d, ensure_ascii=False, sort_keys=True)  # noqa: E731
        assert dump(first) == dump(second)

    def test_default_host_fallback(self):
        """host 未判定 ⇒ 取 default_host（linux）。"""
        asm = BL.resolve("ops-check")
        assert asm.host == "linux"
        assert asm.checklists == ("ops-check-linux-checklist",)

    def test_host_normalized(self):
        assert BL.resolve("ops-check", "  LINUX ").host == "linux"

    def test_unsupported_host_is_explicit_error(self):
        """缺绑定 ⇒ 显式报错，不静默退化。"""
        with pytest.raises(BL.BusinessLineError) as ei:
            BL.resolve("ops-check", "macos")
        assert "macos" in str(ei.value)

    def test_unknown_key_resolution_is_explicit_error(self):
        with pytest.raises(BL.BusinessLineError):
            BL.resolve("ghost-line", "linux")

    def test_no_default_host_and_empty_host_raises(self, tmp_path):
        d = _write_def(tmp_path / "defs", """
key: nodefault
name: 无兜底
skeleton: ops-flow
host_profiles: [linux, windows]
""")
        with pytest.raises(BL.BusinessLineError) as ei:
            BL.resolve("nodefault", "", dirs=[d])
        assert "default_host" in str(ei.value)

    def test_assembly_exposes_definition_pieces(self, tmp_path):
        """装配单逐件透出定义里的引用（引用**必须真实存在** —— 技能名取仓库内实际技能）。"""
        d = _write_def(tmp_path / "defs", """
key: full
name: 全件
skeleton: ops-flow
host_profiles: [linux, windows]
default_host: windows
checklists:
  linux: [ops-check-linux-checklist, systematic-debugging]
capabilities: [systematic-debugging]
knowledge: [shepherd-story]
tools: [terminal, read_file]
tracking: light
track_level: low
""")
        asm = BL.resolve("full", "linux", dirs=[d])
        assert asm.checklists == ("ops-check-linux-checklist", "systematic-debugging")
        assert asm.capabilities == ("systematic-debugging",)
        assert asm.knowledge == ("shepherd-story",)
        assert asm.tools == ("terminal", "read_file")
        assert asm.tracking == "light"
        assert asm.track_level == "low"


# ── 定义校验 ─────────────────────────────────────────────────────

class TestDefinitionValidation:
    def _load(self, tmp_path, text):
        d = _write_def(tmp_path / "defs", text)
        return BL.load_all(dirs=[d])

    def test_minimal_ok(self, tmp_path):
        lines = self._load(tmp_path, MINIMAL_DEF)
        assert lines["demo"].checklists["linux"] == ("ops-check-linux-checklist",)

    def test_empty_host_profiles_is_legal(self, tmp_path):
        """0.4.0 · 卡 8 / #267：``host_profiles`` 可为空 = 不按环境维度装配（任意 host 可用）。"""
        line = self._load(tmp_path, "key: demo\nname: n\nskeleton: ops-flow\nhost_profiles: []\n")["demo"]
        assert line.host_profiles == ()
        assert not line.default_host
        assert not line.checklists

    def test_empty_host_profiles_rejects_default_host(self, tmp_path):
        """空 ``host_profiles`` ⇒ ``default_host`` / ``checklists`` 必须同样为空（不自相矛盾）。"""
        text = "key: demo\nname: n\nskeleton: ops-flow\nhost_profiles: []\ndefault_host: linux\n"
        with pytest.raises(BL.BusinessLineError) as ei:
            self._load(tmp_path, text)
        assert "default_host" in str(ei.value)

    @pytest.mark.parametrize("text,needle", [
        ("name: x\nskeleton: s\nhost_profiles: [linux]\n", "key"),
        ("key: demo\nskeleton: s\nhost_profiles: [linux]\n", "name"),
        ("key: demo\nname: n\nhost_profiles: [linux]\n", "skeleton"),
        ("key: Demo-Bad\nname: n\nskeleton: s\nhost_profiles: [linux]\n", "key"),
    ])
    def test_required_fields(self, tmp_path, text, needle):
        with pytest.raises(BL.BusinessLineError) as ei:
            self._load(tmp_path, text)
        assert needle in str(ei.value)

    def test_default_host_must_be_supported(self, tmp_path):
        with pytest.raises(BL.BusinessLineError) as ei:
            self._load(tmp_path, """
key: demo
name: n
skeleton: s
host_profiles: [linux]
default_host: windows
""")
        assert "default_host" in str(ei.value)

    def test_checklist_host_must_be_declared(self, tmp_path):
        with pytest.raises(BL.BusinessLineError) as ei:
            self._load(tmp_path, """
key: demo
name: n
skeleton: s
host_profiles: [linux]
checklists:
  windows: [w-checklist]
""")
        assert "windows" in str(ei.value)

    def test_invalid_tracking(self, tmp_path):
        with pytest.raises(BL.BusinessLineError) as ei:
            self._load(tmp_path, """
key: demo
name: n
skeleton: s
host_profiles: [linux]
tracking: sometimes
""")
        assert "tracking" in str(ei.value)

    def test_invalid_priority(self, tmp_path):
        with pytest.raises(BL.BusinessLineError):
            self._load(tmp_path, """
key: demo
name: n
skeleton: s
host_profiles: [linux]
priority: 1000
""")

    def test_empty_checklist_list_rejected(self, tmp_path):
        with pytest.raises(BL.BusinessLineError):
            self._load(tmp_path, """
key: demo
name: n
skeleton: s
host_profiles: [linux]
checklists:
  linux: []
""")

    def test_layer_override_first_dir_wins(self, tmp_path):
        high = _write_def(tmp_path / "high", MINIMAL_DEF.replace("演示线", "高层"))
        low = _write_def(tmp_path / "low", MINIMAL_DEF.replace("演示线", "底层"))
        lines = BL.load_all(dirs=[high, low])
        assert lines["demo"].name == "高层"


# ── 命中与事件模型（§6.2）─────────────────────────────────────────

class TestMatchAndHit:
    def test_single_trigger_hit_is_auto(self):
        hit = BL.build_hit("帮我做一下运维检查", "linux")
        assert hit.decision == "auto"
        assert hit.chosen == "ops-check"
        assert hit.host == "linux"
        assert len(hit.candidates) == 1
        cand = hit.candidates[0]
        assert cand["line"] == "ops-check"
        assert cand["matched_by"] == "运维检查"
        assert cand["confidence"] == BL.CONFIDENCE_HIGH
        assert cand["span"] == [5, 9]

    def test_alias_hit_is_low_confidence(self):
        hit = BL.build_hit("巡检一下这台机器", "linux")
        assert hit.decision == "auto"
        assert hit.candidates[0]["confidence"] == BL.CONFIDENCE_LOW

    def test_negative_excludes_line(self):
        assert BL.build_hit("代码检查一下这个模块", "linux").decision == "none"

    def test_host_filter_is_a_disambiguation_dimension(self):
        """环境画像本身即消歧维度：不支持的 host ⇒ 不是候选。"""
        assert BL.build_hit("运维检查", "macos").decision == "none"

    def test_no_trigger_is_none(self):
        assert BL.build_hit("今天天气不错", "linux").decision == "none"

    def test_blank_text_is_none(self):
        assert BL.build_hit("   ", "linux").decision == "none"

    def test_multi_hit_asks_instead_of_choosing(self, tmp_path):
        d = tmp_path / "defs"
        _write_def(d, "key: line-a\nname: 甲\nskeleton: ops-flow\nhost_profiles: [linux]\ntriggers: [运维检查]\npriority: 60\n", "a.yaml")
        _write_def(d, "key: line-b\nname: 乙\nskeleton: ops-flow\nhost_profiles: [linux]\ntriggers: [运维检查]\npriority: 50\n", "b.yaml")
        definitions = BL.load_all(dirs=[str(d)])
        hit = BL.build_hit("做一次运维检查", "linux", definitions=definitions)
        assert hit.decision == "asked"
        assert hit.chosen == ""
        # 候选按 priority 降序（确定性）
        assert [c["line"] for c in hit.candidates] == ["line-a", "line-b"]

    def test_event_fields_match_design_6_2(self):
        hit = BL.build_hit("运维检查", "linux", profile="p", chat_id="c", ts="T")
        assert set(hit.to_dict()) == {
            "ts", "profile", "chat_id", "msg", "host",
            "candidates", "decision", "chosen", "rejected", "outcome", "rule_version",
            "reason",
        }
        assert set(hit.candidates[0]) == {"line", "matched_by", "span", "confidence"}
        assert hit.ts == "T" and hit.profile == "p" and hit.chat_id == "c"
        assert hit.msg == "运维检查"
        assert hit.outcome == "unknown"

    def test_rule_version_is_definition_fingerprint(self):
        hit = BL.build_hit("运维检查", "linux")
        assert hit.rule_version == BL.definitions_fingerprint()
        assert len(hit.rule_version) == 16


class TestOutcomeIsFillable:
    """D1 · ``outcome`` **能被填上**（默认留白，判定行为与键集一字不动）。

    为什么单独一组：结局是成长闭环的负反馈那半边 —— 埋点入口**没有** ``outcome`` 入参时，
    事件里的结局恒为 ``unknown``，挂在它上面的纠正率 / 误命中 / 自动降档三处一起失效。
    本组只证明「能填」；**今天没有生产方**（无歧义的机械信号不存在，见设计 §十），
    所以默认值必须逐字保持 ``unknown`` —— 留白好过猜。
    """

    def test_default_stays_unknown_byte_for_byte(self):
        hit = BL.build_hit("运维检查", "linux", profile="p", chat_id="c", ts="T")
        assert hit.outcome == BL.OUTCOME_UNKNOWN == "unknown"
        assert hit.to_dict()["outcome"] == "unknown"        # 旧行为逐字保持

    def test_filling_outcome_changes_nothing_else(self):
        base = BL.build_hit("运维检查", "linux", profile="p", chat_id="c", ts="T")
        filled = BL.build_hit(
            "运维检查", "linux", profile="p", chat_id="c", ts="T", outcome="corrected"
        )
        assert filled.outcome == "corrected"
        # 键集与**键序**一字不动（12 键 = 跨批硬接口；reason 为 issue #136 追加）
        assert list(filled.to_dict()) == list(base.to_dict())
        assert set(filled.to_dict()) == {
            "ts", "profile", "chat_id", "msg", "host",
            "candidates", "decision", "chosen", "rejected", "outcome", "rule_version",
            "reason",
        }
        # 除 outcome 外**逐字段相同** ⇒ 判定行为未被结局影响
        assert {
            k: v for k, v in filled.to_dict().items() if k != "outcome"
        } == {
            k: v for k, v in base.to_dict().items() if k != "outcome"
        }

    def test_all_outcome_values_are_accepted(self):
        for value in sorted(BL.OUTCOMES):
            hit = BL.build_hit("运维检查", "linux", outcome=value)
            assert hit.outcome == value

    def test_illegal_outcome_is_an_explicit_error(self):
        """坏值不静默落盘（显式失败 > 悄悄写一个读不出来的结局）。"""
        with pytest.raises(BL.BusinessLineError):
            BL.build_hit("运维检查", "linux", outcome="maybe-corrected")

    def test_known_and_negative_domains_are_derived_from_outcomes(self):
        """可测域 / 否定域**派生自** ``OUTCOMES``（单一真源，不另抄一份）。"""
        assert BL.KNOWN_OUTCOMES == BL.OUTCOMES - {BL.OUTCOME_UNKNOWN}
        assert BL.NEGATIVE_OUTCOMES <= BL.KNOWN_OUTCOMES
        assert BL.OUTCOME_UNKNOWN in BL.OUTCOMES


class TestDefinitionsFingerprint:
    def test_stable_across_calls(self):
        assert BL.definitions_fingerprint() == BL.definitions_fingerprint()

    def test_changes_when_content_changes(self, tmp_path):
        one = _write_def(tmp_path / "one", MINIMAL_DEF)
        two = _write_def(tmp_path / "two", MINIMAL_DEF.replace("demo", "demo2").replace("演示线", "演示线2"))
        assert BL.definitions_fingerprint(dirs=[one]) != BL.definitions_fingerprint(dirs=[two])


class TestOwnershipConsistency:
    """清单归属（owner_business_line）与业务线 checklists 登记必须互相印证。"""

    def test_ops_check_checklists_declare_their_owner(self):
        from shepherd.paths import get_skills_dir
        import os

        import yaml

        line = BL.load_definition("ops-check")
        for host, names in line.checklists.items():
            for name in names:
                md = os.path.join(get_skills_dir(), name, "SKILL.md")
                raw = open(md, encoding="utf-8").read()
                fm = yaml.safe_load(raw.split("---", 2)[1])
                assert fm["owner_business_line"] == line.key
                assert str(fm["host_profile"]).lower() == host
                assert fm["companion_flow"] == line.skeleton
