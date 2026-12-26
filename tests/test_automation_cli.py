"""0.7.0 · #432 M2 · ``shepherd automation`` CLI（配置面 + dry-run + run-once + status）。

真源：`docs/design/event-automation.md` §11（CLI）与 M2 卡片「配置 CLI 并入
`shepherd automation` 入口，与 dry-run / run / run-once 共用一套语法」。

判据：

1. **一套入口**：list / show / create / update / enable / disable / delete 走真的
   argparse + dispatch（不是解析了参数没人接），写路径走命令层（审计事件 + revision
   递增），不自己写表。
2. **dry-run 只读**：``automation dry-run --json`` 不写 run、不动游标、不改 Issue。
3. **run-once**：跑一轮消费事件 → run log 落库 + 动作生效（与 embedded runner 同一核心）。
4. **status**：报告游标 / 租约持有者 / run 计数。
5. 身份库与 flow 库一律落 ``tmp_path``，绝不碰生产库。
"""

from __future__ import annotations

import json
import sqlite3
import sys

import pytest
import _flow_foundation_db as fx

import shepherd.cli as cli
from shepherd.flow import automation_runner as runner_mod

PRJ = "prj-cli-auto"
OWNER = "human-owner"
DEV = "dev-1"

TRIGGER = json.dumps({"events": ["story.created"]})
ACTIONS = json.dumps([{"type": "assign", "assignee_uid": DEV}])


@pytest.fixture()
def cli_env(tmp_path, monkeypatch) -> str:
    flow = tmp_path / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow))
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
    conn = fx.make_db(str(flow))
    fx.add_project(conn, PRJ)
    fx.add_account(conn, OWNER, kind="human")
    fx.add_account(conn, DEV, owner_uid=OWNER)
    fx.bind_agent(DEV, OWNER)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    conn.close()
    return str(flow)


def run_cli(monkeypatch, capsys, *argv: str) -> tuple[int, str, str]:
    """走真的 argparse + dispatch（与 `shepherd automation ...` 同一入口）。"""
    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    out = capsys.readouterr()
    assert rc is not None, f"子命令没接上 dispatch：{argv!r}"
    return rc, out.out, out.err


def _sql(flow: str, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(flow)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _add_issue_event(flow: str, story_id: str = "story-cli-1") -> int:
    _sql(
        flow,
        "INSERT INTO issues (id, title, status, owner, assignee, flow, project_id,"
        " created_at, updated_at, revision, type) VALUES (?, 'cli', 'open', ?, '', '', ?,"
        " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 0, 'story')",
        (story_id, OWNER, PRJ),
    )
    conn = sqlite3.connect(flow)
    try:
        cursor = conn.execute(
            "INSERT INTO domain_events (occurred_at_ms, actor_uid, action, resource_type,"
            " resource_id, project_id, payload_json) VALUES (?, ?, 'story.created',"
            " 'story', ?, ?, '{}')",
            (1_700_000_000_000, DEV, story_id, PRJ),
        )
        conn.commit()
        return int(cursor.lastrowid or 0)
    finally:
        conn.close()


def _create_rule(monkeypatch, capsys, **extra: str) -> str:
    rc, out, err = run_cli(
        monkeypatch,
        capsys,
        "automation",
        "create",
        PRJ,
        "--as",
        OWNER,
        "--name",
        "自动指派",
        "--trigger",
        TRIGGER,
        "--actions",
        ACTIONS,
        "--json",
        *sum(([k, v] for k, v in extra.items()), []),
    )
    assert rc == 0, (out, err)
    return json.loads(out)["rule"]["id"]


# ── 1. 配置面 ────────────────────────────────────────────────────────────────


def test_cli_config_lifecycle_goes_through_command_layer(cli_env, monkeypatch, capsys):
    rule_id = _create_rule(monkeypatch, capsys)

    rc, out, _ = run_cli(monkeypatch, capsys, "automation", "list", PRJ, "--json")
    assert rc == 0
    items = json.loads(out)["items"]
    assert [item["id"] for item in items] == [rule_id]
    assert items[0]["revision"] == 1

    rc, out, _ = run_cli(
        monkeypatch, capsys, "automation", "show", PRJ, rule_id, "--json"
    )
    assert rc == 0
    shown = json.loads(out)
    assert shown["id"] == rule_id
    assert shown["enabled"] is True

    # 修改 → revision 2；命令层落审计事件
    rc, out, err = run_cli(
        monkeypatch,
        capsys,
        "automation",
        "update",
        PRJ,
        rule_id,
        "--name",
        "改名了",
        "--as",
        OWNER,
        "--json",
    )
    assert rc == 0, (out, err)
    assert json.loads(out)["revision"] == 2
    actions = [r["action"] for r in _sql(cli_env, "SELECT action FROM domain_events")]
    assert "automation.rule_created" in actions
    assert "automation.rule_updated" in actions

    # 停用 / 启用
    rc, out, _ = run_cli(
        monkeypatch, capsys, "automation", "disable", PRJ, rule_id, "--as", OWNER, "--json"
    )
    assert rc == 0
    assert json.loads(out)["rule"]["enabled"] is False
    rc, out, _ = run_cli(
        monkeypatch, capsys, "automation", "enable", PRJ, rule_id, "--as", OWNER, "--json"
    )
    assert rc == 0
    assert json.loads(out)["rule"]["enabled"] is True

    # 软删：读面看不到，run 表不受影响
    rc, out, _ = run_cli(
        monkeypatch, capsys, "automation", "delete", PRJ, rule_id, "--as", OWNER, "--json"
    )
    assert rc == 0
    rc, out, _ = run_cli(monkeypatch, capsys, "automation", "list", PRJ, "--json")
    assert json.loads(out)["items"] == []


def test_cli_rejects_non_owner_actor(cli_env, monkeypatch, capsys):
    rc, out, err = run_cli(
        monkeypatch,
        capsys,
        "automation",
        "create",
        PRJ,
        "--as",
        DEV,
        "--name",
        "无权限",
        "--trigger",
        TRIGGER,
        "--actions",
        ACTIONS,
    )
    assert rc == 1
    assert "forbidden" in err or "Error" in err
    assert _sql(cli_env, "SELECT COUNT(*) AS n FROM automation_rules")[0]["n"] == 0
    assert rc != 0 and out == ""


def test_cli_bad_json_argument_exits_2_without_writing(cli_env, monkeypatch, capsys):
    rc, out, err = run_cli(
        monkeypatch,
        capsys,
        "automation",
        "create",
        PRJ,
        "--as",
        OWNER,
        "--name",
        "坏参数",
        "--trigger",
        "{not-json",
        "--actions",
        ACTIONS,
    )
    assert rc == 2
    assert "bad JSON" in err
    assert _sql(cli_env, "SELECT COUNT(*) AS n FROM automation_rules")[0]["n"] == 0


# ── 2. dry-run（只读）──────────────────────────────────────────────────────


def test_cli_dry_run_is_read_only(cli_env, monkeypatch, capsys):
    rule_id = _create_rule(monkeypatch, capsys)
    event_id = _add_issue_event(cli_env)
    runs_before = _sql(cli_env, "SELECT COUNT(*) AS n FROM automation_runs")[0]["n"]

    rc, out, err = run_cli(
        monkeypatch, capsys, "automation", "dry-run", PRJ, rule_id, "--json"
    )
    assert rc == 0, (out, err)
    payload = json.loads(out)
    assert payload["dry_run"] is True
    hit = [m for m in payload["matched"] if m["event_id"] == event_id]
    assert hit and hit[0]["would_run"] is True
    assert hit[0]["actions"][0]["type"] == "assign"

    # 无副作用：不写 run、不动游标、不改 Issue
    assert _sql(cli_env, "SELECT COUNT(*) AS n FROM automation_runs")[0]["n"] == runs_before
    assert _sql(cli_env, "SELECT COUNT(*) AS n FROM automation_runner_state")[0]["n"] == 0
    assignee = _sql(cli_env, "SELECT assignee FROM issues WHERE id = 'story-cli-1'")[0][
        "assignee"
    ]
    assert assignee == ""


# ── 3. run-once / status ─────────────────────────────────────────────────────


def test_cli_run_once_consumes_events_and_status_reports(cli_env, monkeypatch, capsys):
    # 先把游标基线落到当前 max event id（等价于 runner 第一次启动）
    runner_mod.AutomationRunner(db_path=cli_env).run_once()
    rule_id = _create_rule(monkeypatch, capsys)
    story_id = "story-cli-2"
    _add_issue_event(cli_env, story_id)

    rc, out, err = run_cli(
        monkeypatch, capsys, "automation", "run-once", "--db", cli_env, "--json"
    )
    assert rc == 0, (out, err)
    stats = json.loads(out)
    assert stats["acquired"] is True
    assert stats["runs_succeeded"] == 1
    assert stats["runs_failed"] == 0

    rows = _sql(cli_env, "SELECT status, rule_id FROM automation_runs")
    assert [(r["status"], r["rule_id"]) for r in rows] == [("succeeded", rule_id)]
    assert _sql(cli_env, "SELECT assignee FROM issues WHERE id = ?", (story_id,))[0][
        "assignee"
    ] == DEV

    # 动作自己产生的 issue.assigned 事件还在游标后面 ⇒ 再 tick 一次追平（会被防循环跳过）
    settle = runner_mod.AutomationRunner(db_path=cli_env).run_once()
    rc, out, _ = run_cli(monkeypatch, capsys, "automation", "status", "--db", cli_env, "--json")
    assert rc == 0
    status = json.loads(out)
    assert status["runner"]["last_event_id"] == settle["cursor_after"]
    assert status["lease_holder"] == ""
    assert status["runs"]["succeeded"] == 1
    # M4：status 复用 doctor F6 的同一份只读盘点
    assert status["inventory"]["state"] == "ok"
    assert status["inventory"]["counts"]["rules"] == 1
    assert status["inventory"]["counts"]["enabled_rules"] == 1
    assert status["inventory"]["problems"] == []
    assert status["config"]["present"] is False  # 无 profile 配置 ⇒ 不猜模式
    # checked_at_ms 只在外层（盘点内部的同名键不与它冲突）
    assert isinstance(status["checked_at_ms"], int) and status["checked_at_ms"] > 0
    assert "checked_at_ms" not in status["inventory"]

    # 文本形态也给人看：多出规则计数 / 游标落后 / 运行模式 / 体检
    rc, out, _ = run_cli(monkeypatch, capsys, "automation", "status", "--db", cli_env)
    assert rc == 0
    assert "规则 · rules" in out and "体检 · inventory" in out


# ── 4. --db 统一（所有子命令同一个库，不出现「读 A 库写默认库」）─────────────


def test_cli_db_option_is_uniform_across_subcommands(cli_env, tmp_path, monkeypatch, capsys):
    other = tmp_path / "other" / "flow.db"
    other.parent.mkdir()
    conn = fx.make_db(str(other))
    fx.add_project(conn, PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    conn.close()

    # create --db：规则落在 other，不落默认库
    rc, out, err = run_cli(
        monkeypatch,
        capsys,
        "automation",
        "create",
        PRJ,
        "--as",
        OWNER,
        "--name",
        "其他库规则",
        "--trigger",
        TRIGGER,
        "--actions",
        ACTIONS,
        "--db",
        str(other),
        "--json",
    )
    assert rc == 0, (out, err)
    rule_id = json.loads(out)["rule"]["id"]
    assert _sql(str(other), "SELECT COUNT(*) AS n FROM automation_rules")[0]["n"] == 1
    assert _sql(cli_env, "SELECT COUNT(*) AS n FROM automation_rules")[0]["n"] == 0

    # list / show --db：读同一个库
    rc, out, _ = run_cli(
        monkeypatch, capsys, "automation", "list", PRJ, "--db", str(other), "--json"
    )
    assert rc == 0
    assert [item["id"] for item in json.loads(out)["items"]] == [rule_id]
    rc, out, _ = run_cli(
        monkeypatch, capsys, "automation", "show", PRJ, rule_id, "--db", str(other), "--json"
    )
    assert rc == 0
    assert json.loads(out)["id"] == rule_id
    rc, out, _ = run_cli(monkeypatch, capsys, "automation", "list", PRJ, "--json")
    assert rc == 0
    assert json.loads(out)["items"] == []

    # update / disable / enable --db：写回同一个库（revision 跟着涨）
    rc, out, err = run_cli(
        monkeypatch,
        capsys,
        "automation",
        "update",
        PRJ,
        rule_id,
        "--name",
        "改名",
        "--db",
        str(other),
        "--as",
        OWNER,
        "--json",
    )
    assert rc == 0, (out, err)
    assert json.loads(out)["revision"] == 2
    rc, out, err = run_cli(
        monkeypatch,
        capsys,
        "automation",
        "disable",
        PRJ,
        rule_id,
        "--db",
        str(other),
        "--as",
        OWNER,
        "--json",
    )
    assert rc == 0, (out, err)
    assert json.loads(out)["rule"]["enabled"] is False
    assert _sql(cli_env, "SELECT COUNT(*) AS n FROM automation_rules")[0]["n"] == 0

    # dry-run --db：项目解析与读面走同一个库
    _add_issue_event(str(other), "story-other-1")
    rc, out, err = run_cli(
        monkeypatch,
        capsys,
        "automation",
        "dry-run",
        PRJ,
        rule_id,
        "--db",
        str(other),
        "--json",
    )
    assert rc == 0, (out, err)
    assert json.loads(out)["dry_run"] is True

    # delete --db：软删落在 other
    rc, out, err = run_cli(
        monkeypatch,
        capsys,
        "automation",
        "delete",
        PRJ,
        rule_id,
        "--db",
        str(other),
        "--as",
        OWNER,
        "--json",
    )
    assert rc == 0, (out, err)
    rows = _sql(
        str(other), "SELECT deleted_at_ms FROM automation_rules WHERE id = ?", (rule_id,)
    )
    assert rows and rows[0]["deleted_at_ms"] is not None
