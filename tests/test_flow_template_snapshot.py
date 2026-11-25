"""实例固定模板版本 —— 绑定行快照 + ``/v1/stories/{id}/flow`` 读真值。

背景 · Background
-----------------
``flow_version`` / ``flow_digest`` 曾是**硬编码空串**，而模板是持续演化的资产
（``docs/design/flow-engine.md`` §3.3）：模板一更新，进行中 Story 的语义就静默变了，
且无从追溯「当时是哪一版」。修法：**绑定那一刻**把模板版本与内容摘要写进
``story_flow_bindings`` 行（迁移 031），读侧只读行上的快照 —— 读时现算正是要消灭的坑。

覆盖 · Coverage
---------------
1. 绑定即快照 —— version 取模板声明，digest 等于模板文件规范化内容的 sha256（测试内独立重算）
2. 模板更新**不改**已绑定 Story 的快照；新 Story 绑到新版本（临时技能目录里的真模板文件）
3. 老行（两列为空）⇒ 空串 + ``snapshot_source="legacy"``，不报错
4. 老库（031 之前的表，列还不存在）⇒ 同上，不报错
5. ``ensure_schema()`` 在 031 之前的库上：新列出现、原有行 version 为空、行数不变
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path

import pytest

import _flow_foundation_db as foundation
from _api_world import World
from shepherd.flow import db as flow_db
from shepherd.flow import templates as templates_mod
from shepherd.flow import trigger as flow_trigger

PROJECT = "prj-snapshot"

# 031 之前的表形态（**刻意手写**：这是「老库」这个历史事实的夹具，不是生产 DDL 的副本）
_LEGACY_BINDINGS_DDL = """
CREATE TABLE story_flow_bindings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    story_id    TEXT NOT NULL,
    flow        TEXT NOT NULL,
    bound_by    TEXT NOT NULL DEFAULT '',
    reason      TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
"""

_TEMPLATE_V1 = """---
name: snapshot-flow
description: 快照用例模板（v1）
shepherd_category: process
process_contract:
  generates_flow:
    template: snapshot-flow
    version: "1.0.0"
  auto_story: false
---

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 准备 Prepare
- **动作**：照 v1 做第一步
- **检查点**：第一步完成
<!-- PROCESS_STEPS_END -->
"""

_TEMPLATE_V2 = """---
name: snapshot-flow
description: 快照用例模板（v2）
shepherd_category: process
process_contract:
  generates_flow:
    template: snapshot-flow
    version: "1.1.0"
  auto_story: false
---

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 准备 Prepare
- **动作**：照 v2 做第一步（模板已演化）
- **检查点**：第一步完成
### Step 2: 收尾 Wrap-up
- **动作**：多出来的第二步
- **检查点**：收尾完成
<!-- PROCESS_STEPS_END -->
"""


# ── 夹具 ────────────────────────────────────────────────────────────────


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _seed(world: World) -> str:
    """项目 + 成员 + 凭据（/flow 读侧要过项目成员判定）。"""
    world.add_project(PROJECT, name="快照项目")
    token = world.mint("uid-snapshot")
    world.add_member("uid-snapshot", "maintainer", project_id=PROJECT)
    return token


def _normalize(text: str) -> str:
    """digest 口径的**独立**实现（规范化规则见 templates.normalize_template_text）。"""
    unified = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in unified.split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + "\n"


def _sha256_of_template(path: Path) -> str:
    return hashlib.sha256(_normalize(path.read_text(encoding="utf-8")).encode("utf-8")).hexdigest()


def _declared_version_of(path: Path) -> str:
    """从 frontmatter 的 generates_flow 块读版本（测试侧独立实现）。"""
    text = path.read_text(encoding="utf-8")
    block = text.split("---", 2)[1] if text.startswith("---") else ""
    flow_block = block.split("generates_flow", 1)[-1]
    match = re.search(r"version:\s*[\"']?([^\"'\n]+)", flow_block)
    return match.group(1).strip() if match else ""


def _bind(world: World, story_id: str, flow: str) -> None:
    """走真实绑定原语（与 story 工具 / 触发入口同一条路）。"""
    flow_trigger.bind_flow(story_id, flow, by="test", reason="快照用例", source="test")


def _flow(world: World, token: str, story_id: str) -> dict:
    response = world.get(f"/v1/stories/{story_id}/flow", token=token)
    assert response.status == 200, response.payload
    return response.payload


# ── 1. 绑定即快照（真实内置模板） ─────────────────────────────────────────


def test_binding_snapshots_version_and_digest(world: World) -> None:
    token = _seed(world)
    world.add_story("story-snap", PROJECT)
    _bind(world, "story-snap", "coding-flow")

    template_path = Path(templates_mod._find_skill_md("coding-flow") or "")
    assert template_path.is_file(), "coding-flow 的 SKILL.md 必须存在（内置模板）"

    payload = _flow(world, token, "story-snap")
    assert payload["flow"] == "coding-flow"
    assert payload["flow_version"] == _declared_version_of(template_path)
    assert payload["flow_version"], "内置模板声明了版本，快照不得为空"
    assert payload["flow_digest"] == _sha256_of_template(template_path)
    assert payload["snapshot_source"] == "binding"
    # 阶段照旧按模板建出来（快照不改变绑定行为）
    assert payload["phases"]


def test_binding_row_keeps_snapshot_columns(world: World) -> None:
    token = _seed(world)
    world.add_story("story-row", PROJECT)
    _bind(world, "story-row", "coding-flow")

    history = flow_db.list_flow_bindings("story-row")
    assert len(history) == 1
    assert history[0]["flow_version"]
    assert len(history[0]["flow_digest"]) == 64
    payload = _flow(world, token, "story-row")
    assert history[0]["flow_digest"] == payload["flow_digest"]


# ── 2. 模板更新不改已绑定 Story；新 Story 绑新版 ──────────────────────────


def test_template_update_does_not_touch_bound_story(world: World, tmp_path, monkeypatch) -> None:
    skill_root = tmp_path / "skills"
    (skill_root / "snapshot-flow").mkdir(parents=True)
    template = skill_root / "snapshot-flow" / "SKILL.md"
    template.write_text(_TEMPLATE_V1, encoding="utf-8")
    # 只留这一个技能目录：用例不依赖 ~/.shepherd 里的用户级覆盖
    monkeypatch.setattr(templates_mod, "FLOW_SKILL_DIRS", [str(skill_root)])

    token = _seed(world)
    world.add_story("story-old", PROJECT)
    _bind(world, "story-old", "snapshot-flow")

    before = _flow(world, token, "story-old")
    assert before["flow_version"] == "1.0.0"
    assert before["snapshot_source"] == "binding"
    old_digest = before["flow_digest"]
    assert old_digest == _sha256_of_template(template)

    # 模板演化：版本 + 内容都变了
    template.write_text(_TEMPLATE_V2, encoding="utf-8")
    assert _sha256_of_template(template) != old_digest

    # ① 已绑定 Story 的快照**一字不变**（读侧不现算）
    after = _flow(world, token, "story-old")
    assert after["flow_version"] == "1.0.0"
    assert after["flow_digest"] == old_digest
    assert after["snapshot_source"] == "binding"

    # ② 新 Story 绑到新版
    world.add_story("story-new", PROJECT)
    _bind(world, "story-new", "snapshot-flow")
    fresh = _flow(world, token, "story-new")
    assert fresh["flow_version"] == "1.1.0"
    assert fresh["flow_digest"] == _sha256_of_template(template)
    assert fresh["flow_digest"] != old_digest


# ── 3. 老行（031 之前写的）⇒ 空串 + legacy ────────────────────────────


def test_legacy_binding_row_reads_empty_and_marks_legacy(world: World) -> None:
    token = _seed(world)
    world.add_story("story-legacy", PROJECT, flow="coding-flow")
    world.add_flow_binding("story-legacy", "coding-flow")

    payload = _flow(world, token, "story-legacy")
    assert payload["flow"] == "coding-flow"
    assert payload["flow_version"] == ""
    assert payload["flow_digest"] == ""
    assert payload["snapshot_source"] == "legacy"


# ── 4. 老库（列还不存在）⇒ 同样 legacy，不报错 ─────────────────────────


def test_pre_031_database_without_snapshot_columns_does_not_raise(world: World) -> None:
    token = _seed(world)
    world.add_story("story-pre031", PROJECT, flow="coding-flow")
    world._conn.executescript(
        "DROP TABLE story_flow_bindings;" + _LEGACY_BINDINGS_DDL
    )
    world._conn.execute(
        "INSERT INTO story_flow_bindings (story_id, flow, bound_by, reason, source)"
        " VALUES ('story-pre031', 'coding-flow', 'test', '', 'test')"
    )
    world._conn.commit()

    payload = _flow(world, token, "story-pre031")
    assert payload["flow_version"] == ""
    assert payload["flow_digest"] == ""
    assert payload["snapshot_source"] == "legacy"


# ── 5. ensure_schema 在 031 之前的库上：补列、不动存量行 ────────────────


def test_ensure_schema_migrates_pre_031_rows_without_touching_them(tmp_path, monkeypatch) -> None:
    db_path = str(tmp_path / "legacy-flow.db")
    conn = foundation.make_db(db_path)
    conn.executescript("DROP TABLE story_flow_bindings;" + _LEGACY_BINDINGS_DDL)
    conn.execute(
        "INSERT INTO flow_stories (id, title) VALUES ('story-1', '老需求')"
    )
    for story_id, flow in (("story-1", "coding-flow"), ("story-1", "ops-flow")):
        conn.execute(
            "INSERT INTO story_flow_bindings (story_id, flow, bound_by, reason, source)"
            " VALUES (?, ?, 'framework', '唯一命中，机械绑定', 'auto')",
            (story_id, flow),
        )
    conn.commit()
    before_rows = conn.execute("SELECT COUNT(*) FROM story_flow_bindings").fetchone()[0]
    assert before_rows == 2
    conn.close()

    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    columns = {row[1] for row in conn.execute("PRAGMA table_info(story_flow_bindings)")}
    assert {"flow_version", "flow_digest"} <= columns

    rows = conn.execute(
        "SELECT flow_version, flow_digest FROM story_flow_bindings ORDER BY id"
    ).fetchall()
    # 行数不变 + 存量行两列为空串（不回填、不猜）
    assert len(rows) == before_rows
    assert [(row["flow_version"], row["flow_digest"]) for row in rows] == [("", ""), ("", "")]
    conn.close()

    # 自愈后的库经 list_flow_bindings 读同一批行：仍是空串（不现算）
    assert flow_db.list_flow_bindings("story-1")[0]["flow_version"] == ""
