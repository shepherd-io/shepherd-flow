"""项目显示名 · ``projects.display_name`` 与稳定键 ``name`` 分离（#27 / 042）。

真源：

- ``docs/design/glossary.md``「项目名与稳定键（name / display_name）」
- ``docs/ADR.md``「项目显示名与稳定键分离」
- ``docs/contracts/api-v1.yaml`` —— ``Project.display_name`` 与
  ``POST /v1/projects/{projectId}/rename``

本卡只做「把两个名字分开」这一件事，判据分四层：

1. **数据层** —— 新库有列且默认空串；老库 ``ensure_schema`` 补列、读侧兜底空串；
   空串 = 没设（显示回落 ``name``），**没有任何回填**。
2. **命令层**（经 API 入口验证）—— owner 可改；同值幂等（``changed=false``，
   不写库、不写事件）；审计事件 ``project.display_name_changed`` 带旧值 /
   新值 / actor / reason；形状（≤80、strip）与 ``project:update`` 鉴权顺序固定。
3. **API** —— body 出现 ``name`` ⇒ **422** ``name_immutable``（details 指向
   ``display_name``）；其他未知字段 400；非成员 404 / reporter 403（信封逐字相同
   的那一对：非成员与项目不存在）；读侧 ``GET /v1/projects`` 带 ``display_name``。
4. **CLI** —— ``project rename <id|name> --display-name`` 调命令层、上屏新旧显示名；
   ``--name`` 不被接受（argparse 报未知参数，usage 里带 ``--display-name``）；
   ``list`` / ``show`` 优先显示 ``display_name``。

⚠️ 本卡**不**改 ``name`` / ``project_key`` / Issue 编号 / 成员 / 路径 ——
第 ⑥ 组用例逐项取证。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from _api_world import World, envelope_of

import shepherd.cli as cli
from shepherd.api import reads
from shepherd.flow import db as flow_db
from shepherd.flow import projects as P

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATION = REPO_ROOT / "src" / "shepherd" / "migrations" / "042_project_display_name.sql"

PRJ = "prj-name"
OTHER_PRJ = "prj-name-other"

OWNER_UID = "uid-owner"
REPORTER_UID = "uid-reporter"
MAINTAINER_UID = "uid-maint"
OUTSIDER_UID = "uid-outsider"

EVENT = "project.display_name_changed"


# ══════════════════════════════════════════════════════════════════════════
# ① 数据层（临时 flow.db，绝不写生产库）
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def flow_env(tmp_path, monkeypatch):
    """把 ``flow.db`` 钉到 tmp（projects.py 运行时读 ``flow_db.DB_PATH``）。"""
    flow_path = str(tmp_path / "flow-name.db")
    for mod_name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "DB_PATH", flow_path)
            monkeypatch.setattr(mod, "FLOW_DB_PATH", flow_path)
    flow_db.ensure_schema()

    # #149：成员写路径走 canonical 解析 ⇒ 测试占位 created_by="human" 需可解析
    _c = sqlite3.connect(flow_path)
    try:
        _c.execute(
            "CREATE TABLE IF NOT EXISTS accounts (uid TEXT PRIMARY KEY,"
            " kind TEXT NOT NULL DEFAULT 'human',"
            " status TEXT NOT NULL DEFAULT 'active',"
            " owner_uid TEXT NOT NULL DEFAULT '',"
            " authz_epoch INTEGER NOT NULL DEFAULT 0)"
        )
        _c.execute("INSERT OR REPLACE INTO accounts (uid, kind) VALUES ('human', 'human')")
        _c.commit()
    finally:
        _c.close()
    return flow_path


def _columns(path: str, table: str = "projects") -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def _raw(path: str, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_new_project_defaults_to_empty_display_name(flow_env):
    project = P.create_project("默认显示名", created_by="human", project_key="DSP")
    assert project.display_name == ""
    # 显示回落 name（唯一口径：Project.label）
    assert project.label == "默认显示名"
    row = _raw(flow_env, "SELECT display_name FROM projects WHERE id = ?", (project.id,))[0]
    assert row["display_name"] == ""
    assert P.get_project(project.id).display_name == ""


def test_legacy_projects_table_self_heals_to_empty_display_name(tmp_path, monkeypatch):
    """老库（无 ``display_name``）跑一次 ``ensure_schema`` ⇒ 补列 + 存量行空串、**无回填**。"""
    legacy = str(tmp_path / "legacy-name.db")
    conn = sqlite3.connect(legacy)
    try:
        conn.executescript(
            """
            CREATE TABLE projects (
                id           TEXT PRIMARY KEY,
                name         TEXT NOT NULL,
                project_key  TEXT NOT NULL DEFAULT '',
                description  TEXT NOT NULL DEFAULT '',
                created_by   TEXT NOT NULL DEFAULT '',
                created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );
            INSERT INTO projects (id, name) VALUES ('project-legacy02', '老项目名');
            """
        )
        conn.commit()
    finally:
        conn.close()
    assert "display_name" not in _columns(legacy)

    for mod_name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "DB_PATH", legacy)
            monkeypatch.setattr(mod, "FLOW_DB_PATH", legacy)
    flow_db.ensure_schema(check_baseline=False)

    assert "display_name" in _columns(legacy)
    row = _raw(legacy, "SELECT display_name FROM projects WHERE id = 'project-legacy02'")[0]
    # **不回填**：老行不会被写成 name 的一份拷贝（「没设过」与「设成同名」必须可区分）
    assert row["display_name"] == ""
    project = P.get_project("project-legacy02")
    assert project.display_name == ""
    assert project.label == "老项目名"
    flow_db.ensure_schema(check_baseline=False)  # 幂等：再跑一遍不炸


def test_migration_042_adds_the_column_without_backfill(tmp_path):
    """迁移文件（repair 基线）与运行时同一 DDL：补列 + **不回填**，可重复跑。"""
    legacy = str(tmp_path / "legacy-migration.db")
    conn = sqlite3.connect(legacy)
    try:
        conn.executescript(
            """
            CREATE TABLE projects (
                id          TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                project_key TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                created_by  TEXT NOT NULL DEFAULT '',
                created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );
            INSERT INTO projects (id, name) VALUES ('project-mig01', '迁移项目');
            """
        )
        conn.commit()
    finally:
        conn.close()
    assert "display_name" not in _columns(legacy)

    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    shutil.copy(MIGRATION, migrations_dir / MIGRATION.name)
    from shepherd.migration_runner import MigrationRunner

    MigrationRunner(legacy, str(migrations_dir)).run_all()

    assert "display_name" in _columns(legacy)
    assert (
        _raw(legacy, "SELECT display_name FROM projects WHERE id = 'project-mig01'")[0][
            "display_name"
        ]
        == ""
    )

    # 重复执行：抹掉账本让它**真的再跑一遍**（ALTER 由存在性预检挡住，不炸、不改值）
    conn = sqlite3.connect(legacy)
    try:
        conn.execute("DELETE FROM schema_version")
        conn.commit()
    finally:
        conn.close()
    MigrationRunner(legacy, str(migrations_dir)).run_all()
    assert (
        _raw(legacy, "SELECT display_name FROM projects WHERE id = 'project-mig01'")[0][
            "display_name"
        ]
        == ""
    )


def test_row_without_display_name_column_reads_as_empty():
    """缺列的行（读面兜底）：``_row_to_project`` 给空串，不 KeyError、不 500。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT 'project-x' AS id, '老项目' AS name, '' AS description,"
            " '' AS created_by, '2026-11-30 10:00:00' AS created_at,"
            " 'OLD' AS project_key, 'solo' AS operating_mode, 'integrated' AS workspace_mode"
        ).fetchone()
        project = P._row_to_project(row)
        assert project.display_name == ""
        assert project.label == "老项目"
    finally:
        conn.close()


def test_display_name_is_not_unique_in_the_schema(flow_env):
    """显示名**不唯一**：两条项目同名是合法状态（它不是引用键）。"""
    first = P.create_project("项目甲", created_by="human", project_key="AA1")
    second = P.create_project("项目乙", created_by="human", project_key="BB2")
    conn = sqlite3.connect(flow_env)
    try:
        conn.execute("UPDATE projects SET display_name = '同名显示' WHERE id IN (?, ?)",
                     (first.id, second.id))
        conn.commit()
    finally:
        conn.close()
    assert P.get_project(first.id).display_name == "同名显示"
    assert P.get_project(second.id).display_name == "同名显示"
    # 稳定键仍各自唯一且按 name 查得到（显示名不参与查找）
    assert P.get_project("项目甲").id == first.id
    assert P.get_project("项目乙").id == second.id


# ══════════════════════════════════════════════════════════════════════════
# ②③ API：写入口 + 读投影
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
):
    merged = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _seed(world: World) -> dict[str, str]:
    """一个项目 + 四个主体：owner / maintainer / reporter（角色不足）/ 非成员。"""
    world.add_project(PRJ, name="显示名项目", project_key="DSP")
    tokens = {
        "owner": world.mint(OWNER_UID, label="owner"),
        "maintainer": world.mint(MAINTAINER_UID, label="maint"),
        "reporter": world.mint(REPORTER_UID, label="reporter"),
        "outsider": world.mint(OUTSIDER_UID, label="outsider"),
    }
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    world.add_member(MAINTAINER_UID, "maintainer", project_id=PRJ)
    world.add_member(REPORTER_UID, "reporter", project_id=PRJ)
    return tokens


def _rename(
    world: World,
    token: str | None,
    *,
    display_name: Any = "新名字",
    project_id: str = PRJ,
    **extra: Any,
):
    body: dict[str, Any] = {**extra}
    if display_name is not _MISSING:
        body["display_name"] = display_name
    return _call(world, "POST", f"/v1/projects/{project_id}/rename", token=token, body=body)


class _Missing:
    """``display_name`` 缺字段的显式标记（区别于「传空串」这个动作）。"""


_MISSING = _Missing()


def _display_in_db(world: World, project_id: str = PRJ) -> str:
    rows = _raw(
        world.db_path, "SELECT display_name FROM projects WHERE id = ?", (project_id,)
    )
    assert rows, f"没有项目 {project_id}"
    return str(rows[0]["display_name"])


def _db_value(world: World, sql: str, params: tuple[Any, ...] = ()) -> Any:
    rows = _raw(world.db_path, sql, params)
    return rows[0][0] if rows else None


def _events(world: World) -> list[sqlite3.Row]:
    return _raw(
        world.db_path,
        "SELECT action, resource_type, resource_id, payload_json, request_id"
        f" FROM domain_events WHERE action = '{EVENT}' ORDER BY id",
    )


def test_owner_renames_and_the_value_reads_back(world: World):
    tokens = _seed(world)
    assert _display_in_db(world) == ""

    response = _rename(world, tokens["owner"], display_name="  支付中心  ", reason="团队更名")
    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["id"] == PRJ
    assert payload["name"] == "显示名项目"          # 稳定键原样回显
    assert payload["display_name"] == "支付中心"     # strip 之后落库
    assert payload["project_key"] == "DSP"
    assert payload["role"] == "owner"
    assert payload["operating_mode"] == "solo"
    assert payload["changed"] is True
    assert set(payload) == {
        "id", "name", "display_name", "project_key", "role", "operating_mode", "changed",
    }
    assert _display_in_db(world) == "支付中心"

    # 读面同口径：GET /v1/projects 每项都带 display_name
    listing = _call(world, "GET", "/v1/projects", token=tokens["owner"])
    assert listing.status == 200, listing.payload
    items = {item["id"]: item for item in listing.payload["items"]}
    assert items[PRJ]["display_name"] == "支付中心"
    assert items[PRJ]["name"] == "显示名项目"
    assert items[PRJ]["project_key"] == "DSP"


def test_event_carries_old_new_actor_and_reason(world: World):
    tokens = _seed(world)
    _rename(world, tokens["owner"], display_name="第一版", reason="先起个名")
    _rename(world, tokens["owner"], display_name="第二版", reason="改主意了")

    events = _events(world)
    assert len(events) == 2
    latest = json.loads(events[-1]["payload_json"])
    assert latest == {
        "old_display_name": "第一版",
        "new_display_name": "第二版",
        "actor": OWNER_UID,
        "reason": "改主意了",
    }
    assert events[-1]["resource_type"] == "project"
    assert events[-1]["resource_id"] == PRJ


def test_same_value_is_idempotent_and_writes_one_event(world: World):
    tokens = _seed(world)
    first = _rename(world, tokens["owner"], display_name="同一个名字")
    assert first.status == 200 and first.payload["changed"] is True
    assert len(_events(world)) == 1

    again = _rename(world, tokens["owner"], display_name="  同一个名字  ")
    assert again.status == 200, again.payload
    assert again.payload["changed"] is False
    assert again.payload["display_name"] == "同一个名字"
    assert _display_in_db(world) == "同一个名字"
    # 同值：不写库、不写第二条事件
    assert len(_events(world)) == 1


def test_empty_string_clears_the_display_name(world: World):
    tokens = _seed(world)
    _rename(world, tokens["owner"], display_name="临时名字")
    cleared = _rename(world, tokens["owner"], display_name="")
    assert cleared.status == 200, cleared.payload
    assert cleared.payload["display_name"] == ""
    assert cleared.payload["changed"] is True
    assert _display_in_db(world) == ""
    # 清除是**显式动作**：事件里旧值还在（不是「什么都没发生」）
    assert json.loads(_events(world)[-1]["payload_json"])["new_display_name"] == ""
    # 显示回落 name（读侧兜底，库里仍是空串）
    listing = _call(world, "GET", "/v1/projects", token=tokens["owner"])
    assert listing.payload["items"][0]["display_name"] == ""
    assert listing.payload["items"][0]["name"] == "显示名项目"


def test_clearing_an_already_empty_display_name_is_a_noop(world: World):
    tokens = _seed(world)
    response = _rename(world, tokens["owner"], display_name="")
    assert response.status == 200, response.payload
    assert response.payload["changed"] is False
    assert _events(world) == []


def test_duplicate_display_names_are_allowed(world: World):
    tokens = _seed(world)
    world.add_project(OTHER_PRJ, name="另一个项目", project_key="OTH")
    world.add_member(OWNER_UID, "owner", project_id=OTHER_PRJ, granted_at_ms=1_700_000_100_000)

    first = _rename(world, tokens["owner"], display_name="同名显示")
    second = _rename(world, tokens["owner"], display_name="同名显示", project_id=OTHER_PRJ)
    assert first.status == 200 and first.payload["changed"] is True
    assert second.status == 200 and second.payload["changed"] is True
    assert _display_in_db(world, PRJ) == "同名显示"
    assert _display_in_db(world, OTHER_PRJ) == "同名显示"


def test_body_with_name_is_422_name_immutable(world: World):
    tokens = _seed(world)
    response = _rename(world, tokens["owner"], display_name="新名字", name="想改稳定键")
    assert response.status == 422, response.payload
    assert response.payload["code"] == "invalid_argument"
    details = response.payload["details"]
    assert details["reason"] == "name_immutable"
    assert details["use"] == "display_name"
    # 一律拒绝：一个字段都没写进去
    assert _display_in_db(world) == ""
    assert _events(world) == []


def test_body_with_name_alone_is_also_422(world: World):
    """只带 ``name``、不带 ``display_name``：仍是 422（不是 400 缺字段）。"""
    tokens = _seed(world)
    response = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/rename",
        token=tokens["owner"],
        body={"name": "只改键"},
    )
    assert response.status == 422, response.payload
    assert response.payload["details"]["reason"] == "name_immutable"


def test_unknown_body_field_is_400(world: World):
    tokens = _seed(world)
    response = _rename(world, tokens["owner"], display_name="新名字", description="顺手改描述")
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "unknown_body_field"
    assert response.payload["details"]["field"] == "description"
    assert _display_in_db(world) == ""


def test_missing_display_name_field_is_400(world: World):
    tokens = _seed(world)
    response = _rename(world, tokens["owner"], display_name=_MISSING)
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "display_name_required"


@pytest.mark.parametrize("bad", [1, None, ["x"], {"a": 1}])
def test_non_string_display_name_is_400(world: World, bad: Any):
    tokens = _seed(world)
    response = _rename(world, tokens["owner"], display_name=bad)
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "display_name_not_string"
    assert _display_in_db(world) == ""


def test_display_name_length_limit_is_80(world: World):
    tokens = _seed(world)
    ok = _rename(world, tokens["owner"], display_name="字" * 80)
    assert ok.status == 200, ok.payload
    assert ok.payload["changed"] is True

    too_long = _rename(world, tokens["owner"], display_name="字" * 81)
    assert too_long.status == 400, too_long.payload
    assert too_long.payload["details"]["reason"] == "display_name_too_long"
    assert too_long.payload["details"]["max_length"] == 80
    assert _display_in_db(world) == "字" * 80


def test_reporter_is_403_forbidden_role(world: World):
    tokens = _seed(world)
    response = _rename(world, tokens["reporter"], display_name="记者想改名")
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"
    assert _display_in_db(world) == ""
    assert _events(world) == []


def test_maintainer_can_rename_after_110a(world: World):
    """#110：`project:update` 降到 maintainer 档 ⇒ maintainer 可改名并留痕。"""
    tokens = _seed(world)
    response = _rename(world, tokens["maintainer"], display_name="维护者更名", reason="日常维护")
    assert response.status == 200, response.payload
    assert response.payload["changed"] is True
    assert response.payload["display_name"] == "维护者更名"
    assert _display_in_db(world) == "维护者更名"
    assert len(_events(world)) == 1


def test_non_member_and_missing_project_share_404(world: World):
    tokens = _seed(world)
    outsider = _rename(world, tokens["outsider"], display_name="探一下")
    missing = _rename(world, tokens["owner"], display_name="探一下", project_id="project-ghost")
    assert outsider.status == 404, outsider.payload
    assert missing.status == 404, missing.payload
    # 不泄露存在性：两个信封除 request_id 外逐字相同
    assert envelope_of(outsider) == envelope_of(missing)
    assert outsider.payload["code"] == "project_not_found"
    assert _display_in_db(world) == ""


def test_rename_requires_authentication(world: World):
    _seed(world)
    response = _rename(world, None, display_name="匿名改名")
    assert response.status == 401, response.payload
    assert _display_in_db(world) == ""


def test_project_row_falls_back_when_column_missing():
    """读面兜底：缺列的行 ``_project_row`` 给空串（不 500、不 KeyError）。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT 'project-x' AS id, '老项目' AS name, 'owner' AS role,"
            " '2026-11-30 10:00:00' AS created_at"
        ).fetchone()
        assert reads._project_row(row)["display_name"] == ""
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 改名不碰别的东西：id / key / Issue 编号 / 成员 / 路径
# ══════════════════════════════════════════════════════════════════════════


def test_rename_leaves_ids_keys_issue_numbers_members_and_paths_intact(world: World):
    tokens = _seed(world)
    world.add_story("story-1", PRJ, title="有编号的需求")
    conn = world.writer()
    try:
        conn.execute("UPDATE issues SET issue_key = 'DSP-1', issue_number = 1 WHERE id = 'story-1'")
        conn.execute(
            "INSERT INTO project_paths (project_id, name, path, role)"
            " VALUES (?, 'main', '/tmp/dsp', 'primary')",
            (PRJ,),
        )
        conn.commit()
    finally:
        conn.close()

    def snapshot() -> dict[str, Any]:
        return {
            "project": _db_value(world, "SELECT id || '|' || name || '|' || project_key"
                                        " FROM projects WHERE id = ?", (PRJ,)),
            "issue": _db_value(world, "SELECT id || '|' || issue_key || '|' ||"
                                      " COALESCE(issue_number, 0) FROM issues WHERE id = 'story-1'"),
            "members": [
                (row["uid"], row["role"])
                for row in _raw(
                    world.db_path,
                    "SELECT uid, role FROM project_members WHERE project_id = ? ORDER BY uid",
                    (PRJ,),
                )
            ],
            "paths": [
                (row["name"], row["path"], row["role"])
                for row in _raw(
                    world.db_path,
                    "SELECT name, path, role FROM project_paths WHERE project_id = ? ORDER BY id",
                    (PRJ,),
                )
            ],
        }

    before = snapshot()
    response = _rename(world, tokens["owner"], display_name="完全不同的显示名")
    assert response.status == 200, response.payload
    assert snapshot() == before
    # 而且显示名真的改了（不是「什么都没做」蒙过去）
    assert _display_in_db(world) == "完全不同的显示名"


# ══════════════════════════════════════════════════════════════════════════
# ④ CLI：project rename / list / show
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def cli_env(tmp_path, monkeypatch):
    """隔离的 ``SHEPHERD_HOME``：flow.db 在 tmp_path 下，真人 owner 记为 uid-owner。"""
    data = tmp_path / "data"
    data.mkdir()
    identity = data / "identity.db"
    flow = data / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(flow))
    flow_db.ensure_schema()
    # #149：成员写路径走 canonical 解析 ⇒ CLI 夹具的 uid-owner 需在账号表可解析
    _c = sqlite3.connect(str(flow))
    try:
        _c.execute(
            "CREATE TABLE IF NOT EXISTS accounts (uid TEXT PRIMARY KEY,"
            " kind TEXT NOT NULL DEFAULT 'human',"
            " status TEXT NOT NULL DEFAULT 'active',"
            " owner_uid TEXT NOT NULL DEFAULT '',"
            " authz_epoch INTEGER NOT NULL DEFAULT 0)"
        )
        _c.execute("INSERT OR REPLACE INTO accounts (uid, kind) VALUES (?, 'human')", (OWNER_UID,))
        _c.commit()
    finally:
        _c.close()
    return {"identity": identity, "flow": flow, "root": tmp_path}


def _run_cli(monkeypatch, *argv: str) -> int:
    """走**真的** argparse + dispatch（不直接调 handler，避免「解析漏接」蒙过去）。"""
    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    assert rc is not None, f"子命令没接上 dispatch：{argv!r}"
    return rc


def _make_cli_project(name: str, key: str = "CLI") -> "P.Project":
    project = P.create_project(name, created_by=OWNER_UID, project_key=key)
    P.add_path(project.id, f"/tmp/{name}", role=P.ROLE_PRIMARY)
    return project


def test_cli_rename_sets_display_name_and_prints_old_and_new(
    cli_env, monkeypatch, capsys
):
    project = _make_cli_project("cli-rename")
    rc = _run_cli(
        monkeypatch, "project", "rename", "cli-rename",
        "--display-name", "命令行新名字", "--reason", "CLI 改名",
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "cli-rename" in out          # 旧值（空 ⇒ 回落 name）
    assert "命令行新名字" in out          # 新值
    assert P.get_project(project.id).display_name == "命令行新名字"
    # 稳定键没动
    assert P.get_project(project.id).name == "cli-rename"


def test_cli_rename_empty_string_clears(cli_env, monkeypatch, capsys):
    project = _make_cli_project("cli-clear")
    rc = _run_cli(monkeypatch, "project", "rename", "cli-clear", "--display-name", "先设一个")
    assert rc == 0
    assert P.get_project(project.id).display_name == "先设一个"

    rc = _run_cli(monkeypatch, "project", "rename", "cli-clear", "--display-name", "")
    out = capsys.readouterr().out
    assert rc == 0
    assert P.get_project(project.id).display_name == ""
    assert "cli-clear" in out  # 清除后上屏的是「回落 name」


def test_cli_rename_same_value_reports_noop(cli_env, monkeypatch, capsys):
    project = _make_cli_project("cli-noop")
    _run_cli(monkeypatch, "project", "rename", "cli-noop", "--display-name", "同值")
    capsys.readouterr()
    rc = _run_cli(monkeypatch, "project", "rename", "cli-noop", "--display-name", "同值")
    out = capsys.readouterr().out
    assert rc == 0
    assert "changed=false" in out
    assert P.get_project(project.id).display_name == "同值"


def test_cli_rename_unknown_project_exits_1(cli_env, monkeypatch, capsys):
    rc = _run_cli(monkeypatch, "project", "rename", "nope", "--display-name", "x")
    assert rc == 1
    assert "project not found" in capsys.readouterr().err


def test_cli_rejects_name_flag(cli_env, monkeypatch, capsys):
    """``--name`` 不被接受：argparse 报未知参数，usage 里带 ``--display-name``。"""
    _make_cli_project("cli-noname")
    monkeypatch.setattr(
        sys, "argv",
        ["shepherd", "project", "rename", "cli-noname", "--name", "想改稳定键"],
    )
    with pytest.raises(SystemExit) as excinfo:
        cli._parse_args()
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "--name" in err
    assert "--display-name" in err
    # 一个字都没写进库
    assert P.get_project("cli-noname").name == "cli-noname"
    assert P.get_project("cli-noname").display_name == ""


def test_cli_list_and_show_prefer_display_name(cli_env, monkeypatch, capsys):
    project = _make_cli_project("cli-view")
    rc = _run_cli(monkeypatch, "project", "rename", "cli-view", "--display-name", "视图名")
    assert rc == 0
    capsys.readouterr()

    assert _run_cli(monkeypatch, "project", "list") == 0
    listing = capsys.readouterr().out
    assert "视图名" in listing
    # 稳定键也打出来（改过的名字不能看起来像引用键变了）
    assert "cli-view" in listing

    assert _run_cli(monkeypatch, "project", "show", "cli-view") == 0
    detail = capsys.readouterr().out
    display_line = [line for line in detail.splitlines() if "display" in line]
    assert display_line and "视图名" in display_line[0]
    assert "stable key" in detail
    assert P.get_project(project.id).name == "cli-view"
