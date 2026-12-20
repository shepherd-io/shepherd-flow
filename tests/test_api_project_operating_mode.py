"""项目运行模式 · ``projects.operating_mode`` 落库 + GET 投影 + PATCH 配置接口。

真源：

- ``docs/design/work-item-status-and-roles.md`` §293 ——
  ``projects.operating_mode TEXT NOT NULL DEFAULT 'solo'``（solo 个人 / team 协作）
- ``docs/contracts/api-v1.yaml`` —— ``Project.operating_mode`` 与
  ``PATCH /v1/projects/{projectId}``

本卡**只做**「模式配置与 API 暴露」，不消费模式语义（完成策略执行仍未落地，
不要对外宣称「团队模式已完成确认」）。判据分三层：

1. **数据层** —— 默认 solo、显式 team、solo↔team 互改、非法值**报错不静默回落**、
   老库缺列自愈、读侧非法存量值兜底成 solo。
2. **读 API** —— ``GET /v1/projects`` 的项目对象带 ``operating_mode``。
3. **写 API** —— owner / maintainer（#110）200 + 真落库 +
   ``project.operating_mode_changed`` 事件；developer / reporter 403
   ``forbidden_role``；非成员 / 项目不存在 404（不区分）；body
   只有 ``operating_mode``（额外字段 400）。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from typing import Any

import pytest
from _api_world import World, envelope_of

from shepherd.api import reads
from shepherd.flow import db as flow_db
from shepherd.flow import projects as P

PRJ = "prj-mode"
OTHER_PRJ = "prj-mode-other"

OWNER_UID = "uid-owner"
MAINTAINER_UID = "uid-maint"
DEVELOPER_UID = "uid-dev"
OUTSIDER_UID = "uid-outsider"


# ══════════════════════════════════════════════════════════════════════════
# ① 数据层（临时 flow.db，绝不写生产库）
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def flow_env(tmp_path, monkeypatch):
    """把 ``flow.db`` 钉到 tmp（projects.py 运行时读 ``flow_db.DB_PATH``）。"""
    flow_path = str(tmp_path / "flow-mode.db")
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


def test_new_project_defaults_to_solo(flow_env):
    project = P.create_project("默认模式", created_by="human", project_key="DEF")
    assert project.operating_mode == "solo"
    # 库里也真的是 solo（不是只在 dataclass 默认值上）
    row = _raw(
        flow_env, "SELECT operating_mode FROM projects WHERE id = ?", (project.id,)
    )[0]
    assert row["operating_mode"] == "solo"
    assert P.get_project(project.id).operating_mode == "solo"


def test_create_project_explicit_team(flow_env):
    project = P.create_project("协作项目", operating_mode="team", project_key="TEAM")
    assert project.operating_mode == "team"
    assert (
        _raw(flow_env, "SELECT operating_mode FROM projects WHERE id = ?", (project.id,))[0][
            "operating_mode"
        ]
        == "team"
    )


def test_create_project_rejects_invalid_mode_without_side_effect(flow_env):
    with pytest.raises(P.ProjectError):
        P.create_project("坏模式", operating_mode="pair", project_key="BAD")
    assert _raw(flow_env, "SELECT COUNT(*) AS n FROM projects")[0]["n"] == 0


def test_update_project_switches_solo_and_team(flow_env):
    project = P.create_project("可切换", project_key="SW")

    to_team = P.update_project(project.id, operating_mode="team")
    assert to_team.operating_mode == "team"
    assert P.get_project(project.name).operating_mode == "team"

    to_solo = P.update_project(project.name, operating_mode="solo")
    assert to_solo.operating_mode == "solo"
    assert P.get_project(project.id).operating_mode == "solo"


def test_update_project_rejects_invalid_mode_without_touching_row(flow_env):
    project = P.create_project("不许写坏值", operating_mode="team", project_key="SAFE")
    with pytest.raises(P.ProjectError):
        P.update_project(project.id, operating_mode="squad")
    assert P.get_project(project.id).operating_mode == "team"


def test_legacy_projects_table_self_heals_to_solo(tmp_path, monkeypatch):
    """老库（无 ``operating_mode``）跑一次 ``ensure_schema`` ⇒ 补列 + 存量行 solo。"""
    legacy = str(tmp_path / "legacy-flow.db")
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
            INSERT INTO projects (id, name) VALUES ('project-legacy01', '老项目');
            """
        )
        conn.commit()
    finally:
        conn.close()
    assert "operating_mode" not in _columns(legacy)

    for mod_name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "DB_PATH", legacy)
            monkeypatch.setattr(mod, "FLOW_DB_PATH", legacy)
    flow_db.ensure_schema(check_baseline=False)

    assert "operating_mode" in _columns(legacy)
    row = _raw(
        legacy, "SELECT operating_mode FROM projects WHERE id = 'project-legacy01'"
    )[0]
    assert row["operating_mode"] == "solo"
    assert P.get_project("project-legacy01").operating_mode == "solo"
    # 幂等：再跑一遍不炸（补列是有则跳过，不是无脑 ALTER）
    flow_db.ensure_schema(check_baseline=False)


def test_read_side_falls_back_to_solo_for_illegal_stored_value(tmp_path, monkeypatch):
    """老库没有 CHECK ⇒ 脏值可以存在；读侧必须兜底成 solo（不把 'weird' 透出去）。"""
    legacy = str(tmp_path / "dirty-flow.db")
    conn = sqlite3.connect(legacy)
    try:
        conn.executescript(
            """
            CREATE TABLE projects (
                id             TEXT PRIMARY KEY,
                name           TEXT NOT NULL,
                project_key    TEXT NOT NULL DEFAULT '',
                description    TEXT NOT NULL DEFAULT '',
                created_by     TEXT NOT NULL DEFAULT '',
                created_at     TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                operating_mode TEXT NOT NULL DEFAULT 'solo'
            );
            INSERT INTO projects (id, name, operating_mode)
            VALUES ('project-dirty01', '脏值项目', 'weird');
            """
        )
        conn.commit()
    finally:
        conn.close()

    for mod_name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "DB_PATH", legacy)
            monkeypatch.setattr(mod, "FLOW_DB_PATH", legacy)
    flow_db.ensure_schema(check_baseline=False)

    assert P.get_project("project-dirty01").operating_mode == "solo"
    assert P.list_projects()[0].operating_mode == "solo"


def test_new_database_enforces_check_constraint(flow_env):
    """新建库带 CHECK：绕过数据层直接写非法值也要被库拒绝。"""
    P.create_project("约束自证", project_key="CHK")
    conn = sqlite3.connect(flow_env)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE projects SET operating_mode = 'weird'")
            conn.commit()
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════
# ② 读 API · GET /v1/projects 带 operating_mode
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
    """一个项目 + 四个主体：owner / maintainer / developer / 非成员。"""
    world.add_project(PRJ, name="模式项目", project_key="MODE")
    tokens = {
        "owner": world.mint(OWNER_UID, label="owner"),
        "maintainer": world.mint(MAINTAINER_UID, label="maint"),
        "developer": world.mint(DEVELOPER_UID, label="dev"),
        "outsider": world.mint(OUTSIDER_UID, label="outsider"),
    }
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    world.add_member(MAINTAINER_UID, "maintainer", project_id=PRJ)
    world.add_member(DEVELOPER_UID, "developer", project_id=PRJ)
    return tokens


def _mode_in_db(world: World, project_id: str = PRJ) -> str:
    rows = _raw(
        world.db_path, "SELECT operating_mode FROM projects WHERE id = ?", (project_id,)
    )
    assert rows, f"没有项目 {project_id}"
    return str(rows[0]["operating_mode"])


def _events(world: World) -> list[sqlite3.Row]:
    return _raw(
        world.db_path,
        "SELECT action, resource_type, resource_id, payload_json FROM domain_events"
        " WHERE action = 'project.operating_mode_changed' ORDER BY id",
    )


def test_get_projects_returns_operating_mode(world: World):
    tokens = _seed(world)
    # 第二个项目显式 team：证明读出来的是库里的值，不是常量
    world.add_project(OTHER_PRJ, name="协作项目", project_key="OTHER")
    conn = sqlite3.connect(world.db_path)
    try:
        conn.execute(
            "UPDATE projects SET operating_mode = 'team' WHERE id = ?", (OTHER_PRJ,)
        )
        conn.commit()
    finally:
        conn.close()
    world.add_member(OWNER_UID, "owner", project_id=OTHER_PRJ, granted_at_ms=1_700_000_100_000)

    response = _call(world, "GET", "/v1/projects", token=tokens["owner"])
    assert response.status == 200, response.payload
    items = {item["id"]: item for item in response.payload["items"]}
    assert items[PRJ]["operating_mode"] == "solo"
    assert items[PRJ]["project_key"] == "MODE"
    assert items[OTHER_PRJ]["operating_mode"] == "team"
    assert items[OTHER_PRJ]["project_key"] == "OTHER"


def test_project_row_falls_back_when_column_missing():
    """缺列的老库行（读面兜底）：``_project_row`` 恒给 solo，不给空串。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT 'project-x' AS id, '老项目' AS name, 'owner' AS role,"
            " '2026-11-30 10:00:00' AS created_at"
        ).fetchone()
        assert reads._project_row(row)["operating_mode"] == "solo"
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════
# ③ 写 API · PATCH /v1/projects/{projectId}
# ══════════════════════════════════════════════════════════════════════════


def _patch(world: World, token: str | None, *, mode: Any, project_id: str = PRJ, **extra: Any):
    body = {"operating_mode": mode, **extra}
    return _call(world, "PATCH", f"/v1/projects/{project_id}", token=token, body=body)


def test_owner_switches_solo_to_team_and_back(world: World):
    tokens = _seed(world)
    assert _mode_in_db(world) == "solo"

    to_team = _patch(world, tokens["owner"], mode="team")
    assert to_team.status == 200, to_team.payload
    assert to_team.payload["operating_mode"] == "team"
    assert to_team.payload["id"] == PRJ
    assert to_team.payload["role"] == "owner"
    assert isinstance(to_team.payload["created_at_ms"], int)
    assert set(to_team.payload) == {
        "id", "name", "display_name", "project_key", "role", "operating_mode",
        "review_required", "qa_required", "created_at_ms",
    }
    assert to_team.payload["review_required"] is False
    assert to_team.payload["qa_required"] is False
    assert to_team.payload["display_name"] == ""  # 没设显示名 ⇒ 空串（显示回落 name）
    assert _mode_in_db(world) == "team"

    event = _events(world)[-1]
    assert event["resource_type"] == "project"
    assert event["resource_id"] == PRJ
    assert json.loads(event["payload_json"]) == {"from": "solo", "to": "team"}

    to_solo = _patch(world, tokens["owner"], mode="solo")
    assert to_solo.status == 200, to_solo.payload
    assert to_solo.payload["operating_mode"] == "solo"
    assert _mode_in_db(world) == "solo"
    assert len(_events(world)) == 2

    # 读面与写面同口径
    listing = _call(world, "GET", "/v1/projects", token=tokens["owner"])
    items = {item["id"]: item for item in listing.payload["items"]}
    assert items[PRJ]["operating_mode"] == "solo"


def test_patch_same_value_is_noop_and_writes_no_event(world: World):
    tokens = _seed(world)
    response = _patch(world, tokens["owner"], mode="solo")
    assert response.status == 200, response.payload
    assert response.payload["operating_mode"] == "solo"
    assert _mode_in_db(world) == "solo"
    assert _events(world) == []


@pytest.mark.parametrize("bad", ["pair", "SOLO ", 1, None])
def test_patch_invalid_value_is_400(world: World, bad: Any):
    tokens = _seed(world)
    response = _patch(world, tokens["owner"], mode=bad)
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    # ``None`` 会被形状层拦成 operating_mode_required；其余落命令层的 invalid_operating_mode
    assert response.payload["details"]["reason"] in {
        "invalid_operating_mode",
        "operating_mode_required",
        "operating_mode_not_string",
    }
    assert _mode_in_db(world) == "solo"
    assert _events(world) == []


def test_patch_missing_mode_field_is_400(world: World):
    tokens = _seed(world)
    response = _call(
        world, "PATCH", f"/v1/projects/{PRJ}", token=tokens["owner"], body={}
    )
    assert response.status == 400, response.payload
    # 0.4.0 · 卡 7：body 可只给 review_required / qa_required；空 body 落
    # no_project_update_fields（仍 400 invalid_argument）
    assert response.payload["details"]["reason"] == "no_project_update_fields"


def test_patch_rejects_extra_fields(world: World):
    tokens = _seed(world)
    response = _patch(world, tokens["owner"], mode="team", name="顺手改名")
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "unknown_body_field"
    assert response.payload["details"]["field"] == "name"
    assert _mode_in_db(world) == "solo"


def test_patch_developer_is_403_forbidden_role(world: World):
    """#110：`project:update` 最低角色降到 maintainer ⇒ developer 仍然 403。"""
    tokens = _seed(world)
    response = _patch(world, tokens["developer"], mode="team")
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"
    assert _mode_in_db(world) == "solo"
    assert _events(world) == []


def test_patch_maintainer_is_allowed_after_110a(world: World):
    """#110：maintainer 可以改 `operating_mode`，且事件/旧值留痕照旧。"""
    tokens = _seed(world)
    response = _patch(world, tokens["maintainer"], mode="team")
    assert response.status == 200, response.payload
    assert response.payload["operating_mode"] == "team"
    assert _mode_in_db(world) == "team"
    events = _events(world)
    assert len(events) == 1
    assert events[0]["action"] == "project.operating_mode_changed"


def test_patch_non_member_and_missing_project_share_404(world: World):
    tokens = _seed(world)

    outsider = _patch(world, tokens["outsider"], mode="team")
    missing = _patch(world, tokens["owner"], mode="team", project_id="project-ghost")
    assert outsider.status == 404, outsider.payload
    assert missing.status == 404, missing.payload
    # 不泄露存在性：两个信封除 request_id 外逐字相同
    assert envelope_of(outsider) == envelope_of(missing)
    assert outsider.payload["code"] == "project_not_found"
    assert _mode_in_db(world) == "solo"
    assert _events(world) == []


def test_patch_requires_authentication(world: World):
    _seed(world)
    response = _patch(world, None, mode="team")
    assert response.status == 401, response.payload
    assert _mode_in_db(world) == "solo"
