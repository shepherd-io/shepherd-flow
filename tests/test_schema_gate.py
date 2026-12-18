"""0.3.1 / B0-b 验收 · flow.db schema_unsupported 启动与迁移闸门.

覆盖口径（``docs/design/migration-baseline.md`` §四/§五）：

- 稳定错误码 ``schema_unsupported``（与 ``api/errors.py`` 信封一致）与安全 details
  （``baseline_version=43`` / ``detected`` / ``reason`` / ``upgrade_hint``；无路径/密钥）；
- ``ensure_schema()`` 在任何 DDL **之前**拒绝 ``unsupported`` / ``unknown``，
  检测失败时库 schema 逐字不变；``fresh`` / ``supported`` 照常建库 / 升级；
- 审批引擎与凭据写侧等 flow.db DDL 入口同样 fail closed；
- API readiness（``--check`` / ``/ready`` / 直接调用）not ready + 错误码，进程不静默起服务。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from shepherd import schema_baseline as sb
from shepherd.api import db as api_db
from shepherd.api import errors as api_errors
from shepherd.api.__main__ import main as api_main
from shepherd.api.app import ApiApp, Config
from shepherd.approval import engine as approval_engine
from shepherd.flow import db as flow_db

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "flow_schema"
SNAPSHOT_043 = FIXTURE_DIR / "v0.2.0_043.sql"
SNAPSHOT_049 = FIXTURE_DIR / "v0.3.0_049.sql"


def _build_snapshot(tmp_path: Path, snapshot: Path, name: str = "") -> str:
    db_path = tmp_path / (name or f"{snapshot.stem}.db")
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(snapshot.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()
    return str(db_path)


def _exec(db_path: str, sql: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()


def _schema_dump(db_path: str) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
    finally:
        conn.close()


def _make_unsupported(tmp_path: Path, name: str = "unsupported.db") -> str:
    """0.2.0 快照去掉 043 标记（``approval_requests.decided_by_name``）⇒ unsupported。"""
    db_path = _build_snapshot(tmp_path, SNAPSHOT_043, name)
    _exec(db_path, "ALTER TABLE approval_requests DROP COLUMN decided_by_name;")
    return db_path


def _make_unknown(tmp_path: Path, name: str = "unknown.db") -> str:
    """极简旧流表（只建 issues）⇒ unknown / schema_version_undetectable。"""
    db_path = str(tmp_path / name)
    _exec(db_path, "CREATE TABLE issues (id TEXT PRIMARY KEY, title TEXT NOT NULL);")
    return db_path


# ── 错误码与安全 details ────────────────────────────────────────────────


def test_error_code_matches_api_envelope_constant():
    assert sb.CODE_SCHEMA_UNSUPPORTED == "schema_unsupported"
    assert sb.CODE_SCHEMA_UNSUPPORTED == api_errors.CODE_SCHEMA_UNSUPPORTED
    assert api_errors.CODE_SCHEMA_UNSUPPORTED in api_errors.ENVELOPE_CODES
    assert api_errors.CODE_SCHEMA_UNSUPPORTED not in api_errors.CONTRACT_DRIFT_CODES


def test_unsupported_details_shape_and_no_leak(tmp_path):
    db_path = _make_unsupported(tmp_path)
    with pytest.raises(sb.SchemaUnsupportedError) as info:
        flow_db.ensure_schema(db_path)
    exc = info.value
    details = exc.to_details()
    assert exc.code == "schema_unsupported"
    assert details["baseline_version"] == 43
    assert details["detected"] == sb.STATE_UNSUPPORTED
    assert details["reason"] == sb.REASON_BASELINE_MARKERS_MISSING
    assert details["upgrade_hint"] == "先升级到 0.2.0 再升级当前版本"
    assert details["missing_markers"] == ["approval_requests.decided_by_name"]
    # 不泄露内部路径 / 凭据 / 栈细节
    blob = json.dumps(details, ensure_ascii=False) + str(exc)
    assert str(tmp_path) not in blob
    assert db_path not in blob
    assert "shepk_" not in blob
    assert "Traceback" not in blob


def test_unknown_details_shape_and_no_leak(tmp_path):
    db_path = _make_unknown(tmp_path)
    with pytest.raises(sb.SchemaUnsupportedError) as info:
        flow_db.ensure_schema(db_path)
    details = info.value.to_details()
    assert details["baseline_version"] == 43
    assert details["detected"] == sb.STATE_UNKNOWN
    assert details["reason"] == sb.REASON_UNDETECTABLE
    assert details.get("upgrade_hint")
    blob = json.dumps(details, ensure_ascii=False)
    assert str(tmp_path) not in blob
    assert "missing_core_tables" not in blob  # 内部 detail 不进 details


# ── ensure_schema 闸门：unsupported / unknown 在任何 DDL 之前拒绝 ──────────


def test_ensure_schema_rejects_unsupported_without_any_ddl(tmp_path):
    db_path = _make_unsupported(tmp_path)
    before = _schema_dump(db_path)
    with pytest.raises(sb.SchemaUnsupportedError):
        flow_db.ensure_schema(db_path)
    assert _schema_dump(db_path) == before
    # 连 latest 的新表（agent_branches）都不能被建出来
    names = {row[1] for row in before}
    assert "agent_branches" not in names


def test_ensure_schema_rejects_unknown_without_any_ddl(tmp_path):
    db_path = _make_unknown(tmp_path)
    before = _schema_dump(db_path)
    with pytest.raises(sb.SchemaUnsupportedError):
        flow_db.ensure_schema(db_path)
    assert _schema_dump(db_path) == before
    names = {
        row[1]
        for row in _schema_dump(db_path)
        if not str(row[1]).startswith("sqlite_")
    }
    assert names == {"issues"}


def test_ensure_schema_rejects_corrupt_db_without_touching_file(tmp_path):
    db_path = tmp_path / "corrupt.db"
    payload = b"this is not a sqlite database file"
    db_path.write_bytes(payload)
    with pytest.raises(sb.SchemaUnsupportedError):
        flow_db.ensure_schema(str(db_path))
    assert db_path.read_bytes() == payload


def test_schema_dump_is_unchanged_and_no_partial_indexes_when_rejected(tmp_path):
    """更强反证：检测失败前后逐条比较 sqlite_master（含索引/触发器）。"""
    db_path = _make_unsupported(tmp_path)
    before = _schema_dump(db_path)
    with pytest.raises(sb.SchemaUnsupportedError):
        flow_db.ensure_schema(db_path)
    after = _schema_dump(db_path)
    assert after == before
    # 未被「补列」：缺的 043 标记仍然缺着
    conn = sqlite3.connect(db_path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(approval_requests)")}
    finally:
        conn.close()
    assert "decided_by_name" not in cols


# ── fresh / supported 照常建库与升级 ────────────────────────────────────


def test_fresh_missing_path_creates_and_reaches_supported(tmp_path):
    db_path = str(tmp_path / "brand-new-flow.db")
    flow_db.ensure_schema(db_path)
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_SUPPORTED
    assert detection.upgradable is True
    # 全量 latest schema 已建出（不只核心表）
    tables = {
        row[0]
        for row in sqlite3.connect(db_path).execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert {
        "issues", "flow_phases", "flow_tasks", "projects", "approval_requests",
        "agent_branches", "agent_runs", "agent_run_messages", "project_members",
    } <= tables


def test_fresh_empty_sqlite_file_is_built_to_latest(tmp_path):
    db_path = str(tmp_path / "empty-flow.db")
    sqlite3.connect(db_path).close()
    assert sb.detect_flow_schema(db_path).state == sb.STATE_FRESH
    flow_db.ensure_schema(db_path)
    assert sb.detect_flow_schema(db_path).state == sb.STATE_SUPPORTED


@pytest.mark.parametrize("snapshot", [SNAPSHOT_043, SNAPSHOT_049])
def test_supported_snapshots_upgrade_normally(tmp_path, snapshot):
    db_path = _build_snapshot(tmp_path, snapshot)
    assert sb.detect_flow_schema(db_path).state == sb.STATE_SUPPORTED
    flow_db.ensure_schema(db_path)
    # 升级到 latest：0.2.0 快照补出 0.3.x 表；两版都补齐 049 的列
    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        project_cols = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
    finally:
        conn.close()
    assert "agent_branches" in tables
    assert "agent_run_messages" in tables
    assert "rebase_revalidation" in project_cols
    # 升级后仍在支持窗口内（后续读写反复调 ensure_schema 不会被拒）
    assert sb.detect_flow_schema(db_path).state == sb.STATE_SUPPORTED
    flow_db.ensure_schema(db_path)


# ── 其它 flow.db DDL 入口同样 fail closed ────────────────────────────────


def test_approval_engine_gate_rejects_unsupported_without_ddl(tmp_path):
    db_path = _make_unsupported(tmp_path)
    before = _schema_dump(db_path)
    with pytest.raises(sb.SchemaUnsupportedError):
        approval_engine.ensure_schema(db_path)
    assert _schema_dump(db_path) == before


def test_approval_engine_fresh_delegates_to_full_flow_schema(tmp_path):
    """fresh 不能只建 approval_requests 半截库（否则后续 flow_db 判 unknown）。"""
    db_path = str(tmp_path / "fresh-approval.db")
    approval_engine.ensure_schema(db_path)
    detection = sb.detect_flow_schema(db_path)
    assert detection.state == sb.STATE_SUPPORTED
    flow_db.ensure_schema(db_path)  # 不会再被 unknown 拒掉


# ── API readiness 与 --check / /ready ────────────────────────────────────


def _readiness_for(db_path: str) -> dict:
    conn, readonly = api_db.connect_readonly(db_path)
    try:
        return api_db.readiness(conn, strict_readonly=readonly, db_path=db_path)
    finally:
        api_db.close_quietly(conn)


def test_readiness_unsupported_is_not_ready_with_error_code(tmp_path):
    db_path = _make_unsupported(tmp_path)
    report = _readiness_for(db_path)
    assert report["ready"] is False
    assert report["error_code"] == "schema_unsupported"
    assert report["schema_baseline"]["state"] == "unsupported"
    assert report["schema_baseline"]["upgradable"] is False
    details = report["details"]
    assert details["baseline_version"] == 43
    assert details["detected"] == "unsupported"
    assert details["reason"] == sb.REASON_BASELINE_MARKERS_MISSING
    assert details["upgrade_hint"] == "先升级到 0.2.0 再升级当前版本"
    blob = json.dumps(report, ensure_ascii=False)
    assert str(tmp_path) not in blob
    assert "shepk_" not in blob


def test_readiness_unknown_is_not_ready_with_error_code(tmp_path):
    db_path = _make_unknown(tmp_path)
    report = _readiness_for(db_path)
    assert report["ready"] is False
    assert report["error_code"] == "schema_unsupported"
    assert report["schema_baseline"]["state"] == "unknown"
    assert report["details"]["reason"] == sb.REASON_UNDETECTABLE


def test_readiness_supported_snapshot_is_ready_without_error_code(tmp_path):
    db_path = _build_snapshot(tmp_path, SNAPSHOT_049)
    report = _readiness_for(db_path)
    assert report["ready"] is True
    assert report["error_code"] == ""
    assert report["details"] == {}
    assert report["schema_baseline"]["state"] == "supported"


def test_ready_endpoint_returns_503_with_schema_unsupported(tmp_path):
    db_path = _make_unsupported(tmp_path)
    app = ApiApp(Config(db_path=db_path, audience="test-aud"))
    response = app.handle("GET", "/ready", {}, None)
    assert response.status == 503
    body = json.loads(response.body_bytes())
    assert body["ready"] is False
    assert body["error_code"] == "schema_unsupported"
    assert body["details"]["baseline_version"] == 43
    assert body["details"]["detected"] == "unsupported"


def test_api_check_exits_nonzero_with_schema_unsupported(tmp_path, capsys):
    db_path = _make_unsupported(tmp_path)
    code = api_main(["--check", "--db", db_path])
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ready"] is False
    assert payload["error_code"] == "schema_unsupported"
    assert payload["details"]["upgrade_hint"] == "先升级到 0.2.0 再升级当前版本"
    assert str(tmp_path) not in json.dumps(payload, ensure_ascii=False)


def test_api_refuses_to_start_on_schema_unsupported(tmp_path, capsys):
    """进程不能静默起服务：未传 --check 也在监听前退出（非 0）。"""
    db_path = _make_unsupported(tmp_path)
    code = api_main(["--db", db_path, "--host", "127.0.0.1", "--port", "0"])
    assert code == 1
    err = capsys.readouterr().err
    payload = json.loads(err.strip().splitlines()[-1])
    assert payload["code"] == "schema_unsupported"
    assert payload["details"]["detected"] == "unsupported"
    assert str(tmp_path) not in err
