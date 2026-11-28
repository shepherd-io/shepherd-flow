"""doctor F3b · 跨载体 schema 体检（audit.db / runtime.db / flow.db）。

背景 · Background
-----------------
迁移清单过去只按 ``flow.db`` 编，``audit.db`` / ``runtime.db`` 的漏列能「一路绿灯」：
doctor 的 F3 只盘 ``flow.db``（它的自愈入口是 ``flow/db.py``），于是
``project_scope_events`` / ``cron_story_bindings`` / ``story_session_bindings``
仍是 ``story_id`` 时，F3 报 OK —— 直到写侧一跑就 ``no such column``。

本文件钉住 F3b 的三态与边界：

  · 旧形态（残留 ``story_id``）⇒ **FAIL**，且报 ``<db>.<table>.story_id``；
  · 迁移后（列已改名）⇒ **OK**；迁移「刚跑完」不得误报；
  · ``runtime.db.story_approvals``（0 行死表）⇒ 表已删除；若再出现即 **FAIL**（无例外通道）；
  · 缺关键列 ⇒ FAIL；库/表不存在 ⇒ 「取不到」WARN，不 FAIL；
  · 备份 / 预重启副本不参与扫描；体检**零足迹**（不建 -wal/-shm、不建库）。

分层 · Layers
-------------
上层用例直接跑 ``audit_carrier_schema()``（快、判据细）；E2E 用例真跑
``bash scripts/install.sh doctor``（隔离 HOME + tmp 检出，见
``test_install_doctor._checkout_with_venv``），判的是**真输出行与退出码**。

迁移本身（自愈改名）的回归在 ``tests/test_legacy_db_shape_migration.py``；
这里的「迁移后」用同一句 ``RENAME COLUMN`` 造形态，不重复测自愈实现。

跑法 · How to run
-----------------
``pytest tests/test_install_doctor_carrier_schema.py -q``
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_install_doctor import (
    REPO_ROOT,
    _checkout_with_venv,
    _healthy_world,
    _line,
    _out,
    _run_doctor,
)

from shepherd.flow.schema_inventory import (
    audit_carrier_schema,
    carrier_schema_state,
    carrier_schema_summary,
)

#: 生产库改名前的列名（拆开写：避免批量改名脚本误伤本文件）
OLD_ID = "story_" + "id"

LABEL = "F3b 跨载体 schema"


# ── 旧形态 DDL（与 tests/test_legacy_db_shape_migration.py 同源）──────

_LEGACY_AUDIT_DDL = f"""
CREATE TABLE project_scope_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tool_name    TEXT NOT NULL DEFAULT '',
    {OLD_ID}     TEXT NOT NULL DEFAULT '',
    project_id   TEXT NOT NULL DEFAULT '',
    project_name TEXT NOT NULL DEFAULT '',
    path         TEXT NOT NULL DEFAULT '',
    reason       TEXT NOT NULL DEFAULT '',
    created_at   REAL NOT NULL
);
"""

_LEGACY_RUNTIME_DDL = f"""
CREATE TABLE cron_story_bindings (
    job_id       TEXT NOT NULL,
    binding_key  TEXT NOT NULL,
    {OLD_ID}     TEXT NOT NULL,
    mode         TEXT NOT NULL,
    window_key   TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    last_used_at TEXT,
    PRIMARY KEY (job_id, binding_key)
);
CREATE TABLE story_session_bindings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    {OLD_ID}        TEXT NOT NULL,
    session_id      TEXT NOT NULL,
    profile_id      TEXT DEFAULT '',
    user_id         TEXT DEFAULT '',
    chat_id         TEXT DEFAULT '',
    scope           TEXT NOT NULL DEFAULT 'internal',
    flute_conv_id   TEXT DEFAULT '',
    bound_at        TEXT DEFAULT (datetime('now', 'localtime')),
    unbound_at      TEXT,
    UNIQUE({OLD_ID}, session_id, scope)
);
"""

_LEGACY_APPROVALS_DDL = f"""
CREATE TABLE story_approvals (
    id       TEXT PRIMARY KEY,
    {OLD_ID} TEXT NOT NULL,
    status   TEXT NOT NULL DEFAULT 'pending'
);
"""


# ── helpers ──────────────────────────────────────────────────────────


def _exec(path: Path, script: str) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(script)
        conn.commit()
    finally:
        conn.close()


def _legacy_data_dir(root: Path, *, approvals: bool = False) -> Path:
    """在 ``root`` 下造旧形态的 audit.db / runtime.db（可选 story_approvals）。"""
    root.mkdir(parents=True, exist_ok=True)
    _exec(root / "audit.db", _LEGACY_AUDIT_DDL)
    _exec(root / "runtime.db", _LEGACY_RUNTIME_DDL)
    if approvals:
        _exec(root / "runtime.db", _LEGACY_APPROVALS_DDL)
    return root


def _columns(path: Path, table: str) -> list[str]:
    conn = sqlite3.connect(str(path))
    try:
        return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
    finally:
        conn.close()


def _migrate_carrier_dbs(root: Path) -> None:
    """把三处旧列改成 ``issue_id`` —— 与生产自愈同一句 SQL 的**结果形态**。"""
    renames = (
        ("audit.db", "project_scope_events"),
        ("runtime.db", "cron_story_bindings"),
        ("runtime.db", "story_session_bindings"),
    )
    for db, table in renames:
        path = root / db
        assert OLD_ID in _columns(path, table), (db, table, _columns(path, table))
        conn = sqlite3.connect(str(path))
        try:
            conn.execute(f'ALTER TABLE "{table}" RENAME COLUMN {OLD_ID} TO issue_id')
            conn.commit()
        finally:
            conn.close()


def _make_healthy_flow_db(path: Path) -> None:
    """用**生产的** ``ensure_schema()`` 造成新形态 flow.db（本版本必需表/列齐全）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "SHEPHERD_FLOW_DB_PATH": str(path),
        "PYTHONPATH": str(REPO_ROOT / "src"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", "from shepherd.flow.db import ensure_schema; ensure_schema()"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert path.exists()


def _world(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """隔离世界：tmp 检出（自带框架解释器）+ 全绿实例骨架。"""
    root = tmp_path / "w"
    checkout = _checkout_with_venv(root)
    home, _shepherd_home, unit_dir = _healthy_world(root)
    return root, checkout, home, unit_dir


def _doctor(root: Path, checkout: Path, home: Path, unit_dir: Path) -> subprocess.CompletedProcess:
    proc, _home = _run_doctor(
        root,
        "--profile",
        "demo",
        "--dir",
        checkout,
        "--unit-dir",
        unit_dir,
        home=home,
    )
    return proc


# ══════════════════════════════════════════════════════════════════════
# 一、判据层：audit_carrier_schema()
# ══════════════════════════════════════════════════════════════════════


def test_legacy_carrier_shape_is_fail(tmp_path):
    """旧形态（三处残留 story_id）⇒ FAIL，且逐条报 ``<db>.<table>.story_id``。"""
    data = _legacy_data_dir(tmp_path / "data")
    report = audit_carrier_schema(str(data))

    assert carrier_schema_state(report) == "fail", report
    hits = {(item["db"], item["table"]) for item in report["legacy"]}
    assert hits == {
        ("audit.db", "project_scope_events"),
        ("runtime.db", "cron_story_bindings"),
        ("runtime.db", "story_session_bindings"),
    }, report

    summary = carrier_schema_summary(report)
    for fragment in (
        "audit.db.project_scope_events.story_id",
        "runtime.db.cron_story_bindings.story_id",
        "runtime.db.story_session_bindings.story_id",
    ):
        assert fragment in summary, summary
    assert "缺关键列 audit.db.project_scope_events.issue_id" in summary, summary


def test_migrated_carrier_shape_is_ok(tmp_path):
    """迁移后（列已改名 + flow.db 齐全）⇒ OK —— 刚跑完迁移不得误报。"""
    data = _legacy_data_dir(tmp_path / "data")
    _migrate_carrier_dbs(data)
    _make_healthy_flow_db(data / "flow.db")

    report = audit_carrier_schema(str(data))
    assert report["legacy"] == [], report
    assert report["missing_columns"] == [], report
    assert report["missing_tables"] == [], report
    assert carrier_schema_state(report) == "ok", report
    assert "无残留旧列" in carrier_schema_summary(report)
    assert sorted(report["scanned"]) == ["audit.db", "flow.db", "runtime.db"]


def test_story_approvals_dead_table_is_fail_after_retirement(tmp_path):
    """``runtime.db.story_approvals``（0 行死表）已删除 ⇒ 若再出现即 FAIL，无例外。

    退役前的「已知例外只 WARN」通道已随表删除一并移除：残留这张表就是没跑清理，
    写侧随时可能读到旧语义 —— 必须是硬伤。
    """
    data = _legacy_data_dir(tmp_path / "data", approvals=True)
    _migrate_carrier_dbs(data)
    _make_healthy_flow_db(data / "flow.db")

    report = audit_carrier_schema(str(data))
    assert report["legacy"] == [
        {"db": "runtime.db", "table": "story_approvals", "rows": 0}
    ], report
    assert "exceptions" not in report, report
    assert carrier_schema_state(report) == "fail", report
    summary = carrier_schema_summary(report)
    assert "runtime.db.story_approvals.story_id" in summary, summary
    assert "已知例外" not in summary, summary


def test_missing_carrier_column_is_fail(tmp_path):
    """库在、表在、但新列没了（改名改错方向）⇒ FAIL 并点名该列。"""
    data = _legacy_data_dir(tmp_path / "data")
    _migrate_carrier_dbs(data)
    _make_healthy_flow_db(data / "flow.db")
    conn = sqlite3.connect(str(data / "audit.db"))
    try:
        conn.execute("ALTER TABLE project_scope_events RENAME COLUMN issue_id TO project_ref")
        conn.commit()
    finally:
        conn.close()

    report = audit_carrier_schema(str(data))
    assert carrier_schema_state(report) == "fail", report
    assert report["missing_columns"] == ["audit.db.project_scope_events.issue_id"], report
    assert "audit.db.project_scope_events.issue_id" in carrier_schema_summary(report)


def test_absent_db_and_table_are_warn_not_fail(tmp_path):
    """没有库 ⇒ 「取不到」WARN；库在但必需表还没建 ⇒ 也是 WARN（不是缺列）。"""
    empty = tmp_path / "empty"
    empty.mkdir()
    report = audit_carrier_schema(str(empty))
    assert carrier_schema_state(report) == "warn", report
    assert "no *.db" in carrier_schema_summary(report) or "没有 *.db" in carrier_schema_summary(
        report
    )

    # 只有 flow.db：三张跨载体表一张都没有 ⇒ 取不到，不 FAIL
    only_flow = tmp_path / "only_flow"
    only_flow.mkdir()
    _make_healthy_flow_db(only_flow / "flow.db")
    report = audit_carrier_schema(str(only_flow))
    assert carrier_schema_state(report) == "warn", report
    summary = carrier_schema_summary(report)
    for name in ("audit.db", "runtime.db"):
        assert name in summary, summary


def test_backup_and_pre_restart_copies_are_skipped(tmp_path):
    """备份 / 预重启副本里的 story_id 不参与判定（否则历史副本会一直 FAIL）。"""
    data = tmp_path / "data"
    data.mkdir()
    for name in (
        "flow_pre_restart_20260101.db",
        "runtime.bak-20260101.db",
        "audit-backup.db",
    ):
        _exec(data / name, _LEGACY_AUDIT_DDL)

    report = audit_carrier_schema(str(data))
    assert report["scanned"] == [], report
    assert report["legacy"] == [], report
    assert carrier_schema_state(report) == "warn", report


def test_audit_is_read_only(tmp_path):
    """零足迹：体检不得建库、不得留下 -wal / -shm（doctor 的只读纪律）。"""
    data = _legacy_data_dir(tmp_path / "data")
    before = sorted(p.name for p in data.iterdir())

    audit_carrier_schema(str(data))

    after = sorted(p.name for p in data.iterdir())
    assert after == before, (before, after)


# ══════════════════════════════════════════════════════════════════════
# 二、E2E：真跑 install.sh doctor
# ══════════════════════════════════════════════════════════════════════


def test_doctor_fails_on_legacy_carrier_dbs(tmp_path):
    """E2E · 旧形态 ⇒ ``[FAIL] F3b`` 且退出码 1（写侧会 no such column）。"""
    root, checkout, home, unit_dir = _world(tmp_path)
    _legacy_data_dir(home / ".shepherd" / "data")

    proc = _doctor(root, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[FAIL]"), line
    assert "audit.db.project_scope_events.story_id" in line, line
    assert "runtime.db.cron_story_bindings.story_id" in line, line
    assert proc.returncode == 1, _out(proc)


def test_doctor_ok_after_migration(tmp_path):
    """E2E · 迁移后 ⇒ ``[OK] F3b`` 且全绿（退出码 0）。"""
    root, checkout, home, unit_dir = _world(tmp_path)
    data = home / ".shepherd" / "data"
    _legacy_data_dir(data)
    _migrate_carrier_dbs(data)
    _make_healthy_flow_db(data / "flow.db")

    proc = _doctor(root, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[OK]"), line
    assert "无残留旧列" in line, line
    assert proc.returncode == 0, _out(proc)


def test_doctor_fails_on_story_approvals_residue(tmp_path):
    """E2E · 残留 ``story_approvals`` 死表 ⇒ ``[FAIL] F3b``、退出码 1（无例外通道）。"""
    root, checkout, home, unit_dir = _world(tmp_path)
    data = home / ".shepherd" / "data"
    _legacy_data_dir(data, approvals=True)
    _migrate_carrier_dbs(data)
    _make_healthy_flow_db(data / "flow.db")

    proc = _doctor(root, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[FAIL]"), line
    assert "runtime.db.story_approvals.story_id" in line, line
    assert proc.returncode == 1, _out(proc)
