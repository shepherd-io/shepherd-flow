"""业务线注入渲染（四段式 + 可见回执）· 清单指令 host 选配 · 实体表 CRUD · 验收单测.

设计依据 · Design: docs/design/business-line.md
  §4.2 注入（一次进入上下文，四段式）
  §5.3 可见回执（模型不再自我纠错 ⇒ 由用户成为纠错回路）
  §三.2 存储与版本（定义落仓库 + 实体表登记）
  §七 命名一致性（新增 owner_business_line；companion_flow 保留兼容读）

断言 · Assertions:
  · 一条消息只注入一块装配内容（不重复）
  · 回执打出：命中哪条业务线 / 依据哪个词 / 装了哪些件 / host 是什么
  · 无 host_profile 的清单（老技能）行为与现状逐字符相同
  · migration 可重复执行；CRUD 幂等（内容未变不刷版本）
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shepherd.flow import business_line as BL
from shepherd.flow import business_line_store as ST
from shepherd.flow import db as flow_db
from shepherd.gateway.business_line_injector import (
    SEGMENT_CAPABILITIES,
    SEGMENT_CHECKLISTS,
    SEGMENT_SKELETON,
    SEGMENT_TOOLS,
    plan_injection,
    render_receipt,
)
from shepherd.gateway.flow_enforcer import build_checklist_instruction

MIGRATIONS_DIR = str(Path(__file__).parent.parent / "src" / "shepherd" / "migrations")


# ── 四段式注入 + 可见回执 ────────────────────────────────────────

class TestFourSegmentInjection:
    def test_single_hit_injects_exactly_one_block(self):
        plan = plan_injection("帮我做一次运维检查", "linux")
        assert plan.hit.decision == "auto"
        assert plan.text.count("【业务线：") == 1  # 只注入一块，不重复
        for seg in (SEGMENT_SKELETON, SEGMENT_CHECKLISTS, SEGMENT_CAPABILITIES, SEGMENT_TOOLS):
            assert seg in plan.text
        assert plan.text.count(SEGMENT_SKELETON) == 1

    def test_receipt_has_all_four_facts(self):
        plan = plan_injection("帮我做一次运维检查", "linux")
        header = plan.text.splitlines()[0]
        assert "运维检查" in header  # 显示名
        assert "host=linux" in header
        receipt = plan.text.splitlines()[1]
        assert "ops-check" in receipt  # 命中哪条业务线（key）
        assert "依据「运维检查」" in receipt  # 依据哪个词
        assert "host=linux" in receipt  # host 是什么
        assert "ops-check-linux-checklist" in receipt  # 装了哪些件
        assert "骨架=ops-flow" in receipt

    def test_two_hosts_same_skeleton_different_checklist(self):
        linux = plan_injection("运维检查", "linux")
        windows = plan_injection("运维检查", "windows")
        assert linux.assembly.skeleton == windows.assembly.skeleton == "ops-flow"
        assert "ops-check-linux-checklist" in linux.text
        assert "ops-check-linux-checklist" not in windows.text
        assert "ops-check-windows-checklist" in windows.text
        assert linux.text != windows.text

    def test_injection_is_deterministic(self):
        a = plan_injection("运维检查", "linux")
        b = plan_injection("运维检查", "linux")
        assert a.text == b.text
        assert a.hit.to_dict() == b.hit.to_dict()

    def test_multi_hit_lists_candidates_without_assembly(self, tmp_path):
        d = tmp_path / "defs"
        d.mkdir(parents=True)
        for name, key, prio in (("a.yaml", "line-a", 60), ("b.yaml", "line-b", 50)):
            (d / name).write_text(
                f"key: {key}\nname: {key}\nskeleton: ops-flow\n"
                "host_profiles: [linux]\ntriggers: [巡检]\n"
                f"priority: {prio}\n",
                encoding="utf-8",
            )
        definitions = BL.load_all(dirs=[str(d)])
        plan = plan_injection("做一次巡检", "linux", definitions=definitions)
        assert plan.hit.decision == "asked"
        assert plan.assembly is None
        assert "【业务线：" not in plan.text  # 多命中不出装配单
        assert "请确认" in plan.text
        assert "line-a" in plan.text and "line-b" in plan.text

    def test_auto_hit_resolves_against_the_same_definition_set(self, tmp_path):
        """自定义定义集下也能装配（命中与装配同源，不回落默认目录）。"""
        d = tmp_path / "defs"
        d.mkdir(parents=True, exist_ok=True)
        (d / "one.yaml").write_text(
            "key: solo\nname: 独线\nskeleton: ops-flow\nhost_profiles: [linux]\n"
            "checklists:\n  linux: [ops-check-linux-checklist]\ntriggers: [独线检查]\n",
            encoding="utf-8",
        )
        definitions = BL.load_all(dirs=[str(d)])
        plan = plan_injection("做一次独线检查", "linux", definitions=definitions)
        assert plan.hit.chosen == "solo"
        assert plan.assembly.checklists == ("ops-check-linux-checklist",)
        assert "ops-check-linux-checklist" in plan.text

    def test_no_hit_injects_nothing(self):
        plan = plan_injection("今天天气不错", "linux")
        assert plan.hit.decision == "none"
        assert plan.text == ""
        assert plan.assembly is None

    def test_render_receipt_marks_undecided(self):
        hit = BL.build_hit("今天天气不错", "linux")
        assert "（未定）" in render_receipt(hit)


# ── A4：清单指令加 host + 按 host 选清单（老技能零改动）─────────

class TestChecklistInstructionHost:
    GENERIC = "backend-debug-checklist"      # 无 host_profile ⇒ 通用清单
    LINUX = "ops-check-linux-checklist"      # 声明 host_profile: linux

    def test_generic_checklist_is_byte_identical_regardless_of_host(self):
        """无 host_profile 的清单 = 通用清单 ⇒ 与现状逐字符相同（硬约束 3）。"""
        base = build_checklist_instruction(self.GENERIC)
        assert build_checklist_instruction(self.GENERIC, host="windows") == base
        assert build_checklist_instruction(self.GENERIC, host="linux") == base
        assert "host=" not in base

    def test_host_specific_checklist_renders_host(self):
        out = build_checklist_instruction(self.LINUX, host="linux", companion_flow="ops-flow")
        assert "host=linux" in out
        assert "host_profile：linux" in out
        assert "owner_business_line：ops-check" in out
        assert "不一致" not in out

    def test_host_mismatch_warns_visibly(self):
        out = build_checklist_instruction(self.LINUX, host="windows", companion_flow="ops-flow")
        assert "不在本清单声明的 host_profile" in out

    def test_host_specific_without_host_still_lists_scope(self):
        out = build_checklist_instruction(self.LINUX, companion_flow="ops-flow")
        assert "host_profile：linux" in out
        assert " · host=" not in out  # 未判定 ⇒ 不写 host=

    def test_companion_flow_compat_read_preserved(self):
        """companion_flow 保留兼容读（已被 flow_enforcer 消费且有测试，不要破）。"""
        ok = build_checklist_instruction(self.LINUX, companion_flow="ops-flow")
        assert "不一致" not in ok
        bad = build_checklist_instruction(self.LINUX, companion_flow="coding-flow")
        assert "不一致" in bad

    def test_missing_skill_degrades(self):
        assert "未找到" in build_checklist_instruction("no-such-checklist", host="linux")


# ── A2：实体表 business_lines + migration + CRUD ─────────────────

@pytest.fixture
def flow_db_path(tmp_path, monkeypatch):
    """把 flow.db 指到临时库（**不碰生产库**）。"""
    db_file = tmp_path / "data" / "flow.db"
    db_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(flow_db, "DB_PATH", str(db_file))
    return str(db_file)


def _tables(db_path: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


class TestEntityTableMigration:
    def test_migration_creates_table(self, tmp_path):
        from shepherd.migration_runner import MigrationRunner

        db_file = tmp_path / "m.db"
        runner = MigrationRunner(db_path=str(db_file), migrations_dir=MIGRATIONS_DIR)
        runner.run_all()
        assert "business_lines" in _tables(str(db_file))

    def test_migration_is_idempotent(self, tmp_path):
        from shepherd.migration_runner import MigrationRunner

        db_file = tmp_path / "m.db"
        runner = MigrationRunner(db_path=str(db_file), migrations_dir=MIGRATIONS_DIR)
        runner.run_all()
        second = runner.run_all()
        assert second == []  # 二次运行无新迁移、不报错

    def test_migration_sql_reexecutable(self, tmp_path):
        """迁移语句本身可重复执行（CREATE TABLE IF NOT EXISTS）。"""
        sql = (Path(MIGRATIONS_DIR) / "021_business_lines.sql").read_text(encoding="utf-8")
        db_file = tmp_path / "raw.db"
        conn = sqlite3.connect(str(db_file))
        try:
            conn.executescript(sql)
            conn.executescript(sql)  # 再来一次不报错
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        assert "business_lines" in names

    def test_flow_db_self_heal_creates_table(self, flow_db_path):
        flow_db.ensure_schema()
        assert "business_lines" in _tables(flow_db_path)


class TestBusinessLineStore:
    def test_upsert_then_get(self, flow_db_path):
        assert ST.get("ops-check") is None
        assert ST.upsert("ops-check", "运维检查", '{"key":"ops-check"}', created_by="tester") == 1
        rec = ST.get("ops-check")
        assert rec is not None
        assert rec.key == "ops-check"
        assert rec.name == "运维检查"
        assert rec.definition == {"key": "ops-check"}
        assert rec.version == 1
        assert rec.created_by == "tester"
        assert rec.created_at and rec.updated_at

    def test_upsert_same_content_is_idempotent(self, flow_db_path):
        ST.upsert("a", "甲", '{"k":1}')
        assert ST.upsert("a", "甲", '{"k":1}') == 1  # 内容未变 ⇒ 不刷版本

    def test_upsert_changed_content_bumps_version(self, flow_db_path):
        ST.upsert("a", "甲", '{"k":1}')
        before = ST.get("a")
        assert ST.upsert("a", "甲", '{"k":2}') == 2
        after = ST.get("a")
        assert after.version == 2
        assert after.created_at == before.created_at  # 首次登记时间保留
        assert after.updated_at >= before.updated_at

    def test_register_from_definition(self, flow_db_path):
        line = BL.load_definition("ops-check")
        assert ST.register(line, created_by="loader") == 1
        rec = ST.get("ops-check")
        assert rec.definition["skeleton"] == "ops-flow"
        assert rec.definition["checklists"]["linux"] == ["ops-check-linux-checklist"]

    def test_register_all_is_idempotent(self, flow_db_path):
        first = ST.register_all(created_by="loader")
        assert first["ops-check"] == 1
        second = ST.register_all(created_by="loader")
        assert second["ops-check"] == 1  # 重复登记不刷版本

    def test_list_all_sorted_and_delete(self, flow_db_path):
        ST.upsert("zeta", "Z", "{}")
        ST.upsert("alpha", "A", "{}")
        assert [r.key for r in ST.list_all()] == ["alpha", "zeta"]
        assert ST.delete("alpha") is True
        assert ST.delete("alpha") is False
        assert [r.key for r in ST.list_all()] == ["zeta"]

    def test_upsert_rejects_empty_key(self, flow_db_path):
        with pytest.raises(ValueError):
            ST.upsert("", "n", "{}")

    def test_register_rejects_non_definition(self, flow_db_path):
        with pytest.raises(TypeError):
            ST.register("not-a-definition")  # type: ignore[arg-type]
