"""doctor F5 · 全局工作流配置读侧体检（``config_inventory``）。

判据：写侧校验拦不住的坏配置（手工改库 / 半截事务 / 悬空引用）必须被点名 ——
``workflow_config_invalid`` 告警，而不是当成内置默认静默放过。

用例：
  · 刚迁移完的库 ⇒ ``ok``（内置默认策略逐项通过 load_policy）；
  · 未建 workflow 表的库 / 不存在的路径 ⇒ ``absent``（内置默认即唯一口径）；
  · 默认策略被改坏（删边 / 未知 effect / reopen reason=0）⇒ ``warn`` 且点名 policy；
  · 绑定指向不存在的策略 ⇒ ``warn``；
  · 预设指向不存在的角色 ⇒ ``warn``；
  · issue_roles 引用不存在的角色 ⇒ ``warn``；
  · 自定义状态 category=done ⇒ ``warn``（不得自建终态）；
  · 体检只读：不改库、不建 -wal/-shm。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import _flow_foundation_db as fx
import pytest

from shepherd.flow.workflow_config import config_inventory


def _write(path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def flow_db(tmp_path):
    path = tmp_path / "flow.db"
    conn = fx.make_db(path)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.commit()
    conn.close()
    return path


def test_fresh_migrated_db_is_ok(flow_db):
    report = config_inventory(str(flow_db))
    assert report["state"] == "ok", report
    assert report["problems"] == []
    assert report["counts"]["policies"] >= 1
    assert report["counts"]["statuses"] >= 7
    assert report["counts"]["roles"] >= 5


def test_missing_db_is_absent(tmp_path):
    report = config_inventory(str(tmp_path / "nope.db"))
    assert report["state"] == "absent"
    assert report["problems"] == []


def test_db_without_workflow_tables_is_absent(tmp_path):
    path = tmp_path / "empty.db"
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE projects (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()
    report = config_inventory(str(path))
    assert report["state"] == "absent"


def test_broken_default_policy_is_warn(flow_db):
    # 删掉 default 的两条 confirm 边 ⇒ 从 open 再到 done 无路径 / 策略不完整
    _write(
        flow_db,
        "DELETE FROM workflow_transitions WHERE policy_key = 'default' AND effect = 'confirm'",
    )
    report = config_inventory(str(flow_db))
    assert report["state"] == "warn", report
    assert any(p.startswith("policy default:") for p in report["problems"]), report


def test_bad_effect_is_warn(flow_db):
    _write(
        flow_db,
        "UPDATE workflow_transitions SET effect = 'bogus' WHERE policy_key = 'default'"
        " AND transition_key = 'start_open'",
    )
    report = config_inventory(str(flow_db))
    assert report["state"] == "warn", report
    assert any("policy default: unknown_effect" in p for p in report["problems"]), report


def test_dangling_binding_policy_is_warn(flow_db):
    _write(
        flow_db,
        "INSERT INTO project_workflow_bindings"
        " (project_id, issue_type, business_line_key, policy_key, bound_at_ms, revision)"
        " VALUES ('prj-x', '*', '*', 'ghost_policy', 1, 1)",
    )
    report = config_inventory(str(flow_db))
    assert report["state"] == "warn", report
    assert any("unknown policy ghost_policy" in p for p in report["problems"]), report


def test_dangling_preset_role_is_warn(flow_db):
    _write(
        flow_db,
        "INSERT INTO workflow_role_presets"
        " (business_line_key, role_key, assignee_uid, revision)"
        " VALUES ('ops', 'ghost_role', 'uid-1', 1)",
    )
    report = config_inventory(str(flow_db))
    assert report["state"] == "warn", report
    assert any("preset ops/ghost_role: unknown role" in p for p in report["problems"]), report


def test_dangling_issue_role_is_warn(flow_db):
    _write(
        flow_db,
        "INSERT INTO issue_roles (issue_id, role_key, assignee_uid)"
        " VALUES ('iss-ghost', 'ghost_role', 'uid-1')",
    )
    report = config_inventory(str(flow_db))
    assert report["state"] == "warn", report
    assert any("issue_roles: unknown role ghost_role" in p for p in report["problems"]), report


def test_custom_terminal_status_is_warn(flow_db):
    _write(
        flow_db,
        "INSERT INTO workflow_statuses (key, label, category, semantic, builtin, revision)"
        " VALUES ('custom_done', 'Custom Done', 'done', '', 0, 1)",
    )
    report = config_inventory(str(flow_db))
    assert report["state"] == "warn", report
    assert any("custom status may not be terminal" in p for p in report["problems"]), report


def test_terminal_from_status_edge_is_warn(flow_db):
    """存量 `from_status='done'` 的出边（写侧已拒，只可能来自手工改库）⇒ WARN + 点名 + 修法。

    0.6.1 · #436：不自动清理已有策略，doctor 只读点名；读侧 load_policy 同源拒绝
    （``terminal_from_status``），所以这里还会另有一条 ``policy …: terminal_from_status``。
    """
    _write(
        flow_db,
        "INSERT INTO workflow_statuses (key, label, category, semantic, builtin, revision)"
        " VALUES ('triage', 'Triage', 'todo', '', 0, 1)",
    )
    _write(
        flow_db,
        "INSERT INTO workflow_policies (policy_key, name, initial_status, builtin, revision)"
        " VALUES ('legacy', 'Legacy', 'open', 0, 1)",
    )
    _write(
        flow_db,
        "INSERT INTO workflow_transitions"
        " (policy_key, transition_key, from_status, to_status, effect,"
        "  allow_any_developer, require_reason)"
        " VALUES ('legacy', 'legacy_done_out', 'done', 'triage', 'normal', 0, 0)",
    )
    report = config_inventory(str(flow_db))
    assert report["state"] == "warn", report
    edge_problem = next(
        (p for p in report["problems"] if "policy legacy transition legacy_done_out:" in p), ""
    )
    assert "terminal_from_status" in edge_problem, report["problems"]
    assert "may not be a transition source" in edge_problem, edge_problem
    # 读侧同源：load_policy 也拒这份策略（fail closed，不回落更宽松的默认）
    assert any(
        p == "policy legacy: terminal_from_status" for p in report["problems"]
    ), report["problems"]
    # 不自动清理：那行边还在库里
    conn = sqlite3.connect(str(flow_db))
    try:
        rows = conn.execute(
            "SELECT COUNT(*) FROM workflow_transitions WHERE from_status = 'done'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert rows == 1


def test_inventory_is_read_only(flow_db, tmp_path):
    before = sorted(p.name for p in tmp_path.iterdir())
    config_inventory(str(flow_db))
    after = sorted(p.name for p in tmp_path.iterdir())
    assert before == after


# ══════════════════════════════════════════════════════════════════════
# E2E：真跑 install.sh doctor（F5 工作流配置）
# ══════════════════════════════════════════════════════════════════════

from test_install_doctor import (  # noqa: E402  (E2E helpers live in the doctor test module)
    REPO_ROOT,
    _checkout_with_venv,
    _healthy_world,
    _line,
    _out,
    _run_doctor,
)

LABEL = "F5 工作流配置"


def _make_flow_db(path):
    import os
    import subprocess
    import sys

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


def _pin_checkout_src(checkout) -> None:
    """让临时检出的 venv 解释器 import 到**本检出**的 ``src``。

    本机 venv 里的 editable 安装指向另一个检出（``shepherd-flow/src``），不含本
    PR 的新模块 ⇒ doctor 的 F5 子进程 import 不到 ``workflow_config``。CI 里
    editable 安装的就是本检出，这一步在那边是幂等的无害操作。
    """
    import sysconfig

    site = next((checkout / ".venv" / "lib").glob("python*/site-packages"))
    site.unlink()
    site.mkdir()
    purelib = Path(sysconfig.get_paths()["purelib"])
    for entry in purelib.iterdir():
        if entry.name.endswith(".pth"):
            continue
        (site / entry.name).symlink_to(entry)
    (site / "0_local_src.pth").write_text(str(REPO_ROOT / "src") + "\n", encoding="utf-8")


def _world(tmp_path):
    root = tmp_path / "w"
    checkout = _checkout_with_venv(root)
    _pin_checkout_src(checkout)
    home, _shepherd_home, unit_dir = _healthy_world(root)
    return root, checkout, home, unit_dir


def _doctor(root, checkout, home, unit_dir):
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


def test_doctor_f5_ok_on_fresh_flow_db(tmp_path):
    root, checkout, home, unit_dir = _world(tmp_path)
    _make_flow_db(home / ".shepherd" / "data" / "flow.db")

    proc = _doctor(root, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[OK]"), line
    assert "全部合法" in line, line
    assert proc.returncode == 0, _out(proc)


def test_doctor_f5_warns_on_broken_policy(tmp_path):
    root, checkout, home, unit_dir = _world(tmp_path)
    db = home / ".shepherd" / "data" / "flow.db"
    _make_flow_db(db)
    _write(
        db,
        "DELETE FROM workflow_transitions WHERE policy_key = 'default' AND effect = 'confirm'",
    )

    proc = _doctor(root, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[WARN]"), line
    assert "workflow_config_invalid" in line, line
    assert "policy default:" in line, line
    assert proc.returncode == 0, _out(proc)  # WARN 不挡主通道（退出码仍 0）
