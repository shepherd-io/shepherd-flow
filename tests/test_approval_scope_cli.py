"""审批作用域 · grant CLI / 可观测读面 / 端到端验收（0.8.0 · #213 · M4）.

设计文档 · Design: docs/design/approval-scope.md §7.2 / §7.4 / §11 M4 / M5.

覆盖 · Coverage:

  - CLI 三子命令 + 读面：``shepherd approval grants list [--profile] [--json]`` /
    ``revoke <grant-id> [--reason]`` / ``prune --older-than`` / ``stats [--days] [--json]``
    （``--profile`` / ``--json`` 从 argparse 到 dispatch 真跑，不直接调 handler）
  - §7.2 撤销写 ``revoked_at`` / ``revoked_by``（``cli:<OS user>``，经 ``_operator_identity``）
    / ``revoke_reason``，**不物理删行**；成功一行 ``grant_revoked:<id>`` 审计
    （``decision='allow'``、``tool_name='approval.grants'``）
  - §7.4 三条可观测 SQL 的读面与设计原文逐条对齐（用例直接执行设计 SQL 对账）
  - §11 M5 端到端手工路径可自动化部分：同会话三次同形状只读调用（1 张卡 + 2 行
    ``decided_by='grant:<id>'`` / ``scope='session'``）/ ``/new`` 换会话重新弹卡 /
    ``always`` 跨会话 + 进程内表清空后仍不问 → CLI list 可见 → CLI revoke 后立刻恢复询问

隔离纪律：HOME / SHEPHERD_HOME / flow.db / audit.db / identity.db 全部落 ``tmp_path``。
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta

import pytest

import shepherd.cli as cli
from shepherd.approval import grants
from shepherd.approval.adapters import FeishuApprovalAdapter
from shepherd.approval.engine import ApprovalEngine
from shepherd.paths import get_framework_root
from shepherd.security import self_guard as sg

FRAMEWORK_SRC = os.path.join(get_framework_root(), "src")

PROFILE = "muyangren"
OTHER_PROFILE = "profile-b"
KEY = "self_modify|python3|c|~/.shepherd/data|select"
HUMAN = "ou_TEST_HUMAN_0001"
HUMAN_NAME = "张三"
SESSION = "ses-scope-cli-1"
OS_USER = "scope-tester"

# §7.4 三条可观测 SQL（设计原文 —— 用例逐字执行，防「读面与设计 SQL 不同源」）
SQL_ACTIVE_GRANTS = (
    "SELECT grant_id, profile_id, pattern_label, granted_by_name, granted_at, expires_at, "
    "use_count, last_used_at FROM approval_grants "
    "WHERE revoked_at = '' AND expires_at > datetime('now','localtime') "
    "ORDER BY granted_at DESC"
)
SQL_SCOPE_COUNTS = (
    "SELECT scope, COUNT(*) FROM approval_requests "
    "WHERE decided_by LIKE 'grant:%' AND created_at >= datetime('now','-7 days','localtime') "
    "GROUP BY scope"
)
SQL_GRANT_BENEFIT = (
    "SELECT grant_id, profile_id, pattern_key, use_count, last_used_at FROM approval_grants "
    "ORDER BY use_count DESC"
)


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    """隔离 HOME / SHEPHERD_HOME / 保护目录 / 审计库 / flow.db + 固定 OS 用户."""
    home = tmp_path / "home"
    data = home / ".shepherd" / "data"
    data.mkdir(parents=True)
    shome = tmp_path / "shome"
    prof = shome / "profiles" / PROFILE
    prof.mkdir(parents=True)
    (prof / "profile.yaml").write_text("role: platform-admin\n", encoding="utf-8")
    flow_db_path = tmp_path / "flow.db"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHEPHERD_HOME", str(shome))
    monkeypatch.setenv("SHEPHERD_PROFILE", PROFILE)
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow_db_path))
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
    monkeypatch.setenv("SHEPHERD_SELFGUARD_PROTECTED_DIRS", f"{data}:{FRAMEWORK_SRC}")
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit-test" / "audit.db"))
    monkeypatch.setenv("USER", OS_USER)
    monkeypatch.delenv("SHEPHERD_LANGUAGE", raising=False)

    saved = (sg._engine, sg._adapter)
    grants.clear_session_grants()
    sg.set_session("oc_scope", PROFILE)
    sg.set_session_id(SESSION)
    yield {
        "home": home,
        "data": data,
        "shome": shome,
        "tmp": tmp_path,
        "flow_db": str(flow_db_path),
        "audit_db": str(tmp_path / "audit-test" / "audit.db"),
    }
    sg._engine, sg._adapter = saved
    sg.set_session("", "")
    sg.set_session_id("")
    grants.clear_session_grants()


@pytest.fixture
def engine(_env):
    return ApprovalEngine(db_path=_env["flow_db"])


# ── helpers ─────────────────────────────────────────────────────────────────


def run_cli(monkeypatch, *argv: str) -> int:
    """走**真的** argparse + dispatch（不直接调 handler，避免「解析漏接」蒙过去）."""
    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    assert rc is not None, f"子命令没接上 dispatch：{argv!r}"
    return rc


def _ts(days: float = 0, hours: float = 0) -> str:
    """本地时间戳（与 ``datetime('now','localtime')`` 同形）· Local timestamp."""
    return (datetime.now() + timedelta(days=days, hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def _grants_rows(flow_db_path: str) -> list[dict]:
    conn = sqlite3.connect(flow_db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM approval_grants ORDER BY granted_at")]
    finally:
        conn.close()


def _request_rows(flow_db_path: str) -> list[dict]:
    conn = sqlite3.connect(flow_db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [
            dict(r)
            for r in conn.execute("SELECT * FROM approval_requests ORDER BY created_at, id")
        ]
    finally:
        conn.close()


def _audit_rows(audit_db: str) -> list[dict]:
    if not os.path.exists(audit_db):
        return []
    conn = sqlite3.connect(audit_db)
    conn.row_factory = sqlite3.Row
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'self_guard_events'"
        ).fetchone()
        if not exists:
            return []
        return [dict(r) for r in conn.execute("SELECT * FROM self_guard_events ORDER BY id")]
    finally:
        conn.close()


def _exec_sql(flow_db_path: str, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(flow_db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _eligible_command(data) -> str:
    """M1 §4.3 样例 1：走到审批且可记忆的只读查询（pattern_key == KEY）."""
    return (
        f"cd {data} && python3 -c \"import sqlite3; "
        "c=sqlite3.connect('runtime.db'); "
        "print(c.execute('SELECT * FROM sessions').fetchall())\""
    )


class _ScopeCardAdapter:
    """假适配器：第一张卡按给定作用域「点批准」，之后的卡一律拒绝并记账."""

    def __init__(self, engine: ApprovalEngine, *, approve_scope: str | None = None) -> None:
        self.engine = engine
        self.cards: list = []
        self._approve_scope = approve_scope

    async def send_approval_request(self, chat_id: str, req) -> bool:
        self.cards.append(req)
        if self._approve_scope is not None and len(self.cards) == 1:
            await self.engine.resolve(
                req.id,
                "approve",
                decided_by=HUMAN,
                decided_by_name=HUMAN_NAME,
                scope=self._approve_scope,
            )
        else:
            await self.engine.resolve(req.id, "reject", decided_by=HUMAN)
        return True

    async def send_approval_resolved(self, chat_id: str, req) -> None:
        return None


def _card_action_ids(req) -> list[str]:
    card = FeishuApprovalAdapter.build_card(req, locale="zh")
    for element in card["elements"]:
        if element.get("tag") == "action":
            return [json.loads(a["value"])["shepherd_action"] for a in element["actions"]]
    return []


def _seed_grants(flow_db_path: str, rows: list[dict]) -> None:
    conn = sqlite3.connect(flow_db_path)
    try:
        for row in rows:
            cols = ", ".join(row)
            marks = ", ".join("?" for _ in row)
            conn.execute(
                f"INSERT INTO approval_grants ({cols}) VALUES ({marks})", tuple(row.values())
            )
        conn.commit()
    finally:
        conn.close()


def _seed_requests(flow_db_path: str, rows: list[dict]) -> None:
    conn = sqlite3.connect(flow_db_path)
    try:
        for row in rows:
            cols = ", ".join(row)
            marks = ", ".join("?" for _ in row)
            conn.execute(
                f"INSERT INTO approval_requests ({cols}) VALUES ({marks})", tuple(row.values())
            )
        conn.commit()
    finally:
        conn.close()


# ════════════════════════════════════════════════════════════════════════
#  CLI · grants list
# ════════════════════════════════════════════════════════════════════════


def test_cli_list_on_missing_db_is_empty_and_creates_nothing(_env, monkeypatch, capsys):
    """库不存在 ⇒ 空读面、退出 0，且**不建库**（只读命令不留半成品）."""
    assert not os.path.exists(_env["flow_db"])
    assert run_cli(monkeypatch, "approval", "grants", "list") == 0
    assert "(no active approval grants)" in capsys.readouterr().out
    assert not os.path.exists(_env["flow_db"]), "list 不该创建 flow.db"

    assert run_cli(monkeypatch, "approval", "grants", "list", "--json") == 0
    assert json.loads(capsys.readouterr().out) == []


def test_cli_list_json_matches_design_sql_and_hides_revoked_or_expired(
    _env, engine, monkeypatch, capsys
):
    """list --json 的读面 == §7.4 第 1 条 SQL（只含未撤销、未过期）."""
    _seed_grants(_env["flow_db"], [
        {
            "grant_id": "agr-live1", "profile_id": PROFILE, "pattern_key": "k-live-1",
            "pattern_label": "python3 c · data · SELECT", "granted_by": HUMAN,
            "granted_by_name": HUMAN_NAME, "granted_at": _ts(days=-3),
            "expires_at": _ts(days=+10),
        },
        {
            "grant_id": "agr-live2", "profile_id": OTHER_PROFILE, "pattern_key": "k-live-2",
            "pattern_label": "sqlite3 cli · data · mode=ro", "granted_by": HUMAN,
            "granted_by_name": HUMAN_NAME, "granted_at": _ts(days=-2),
            "expires_at": _ts(days=+10),
        },
        {
            "grant_id": "agr-revoked", "profile_id": PROFILE, "pattern_key": "k-revoked",
            "pattern_label": "revoked", "granted_by": HUMAN, "granted_by_name": HUMAN_NAME,
            "granted_at": _ts(days=-4), "expires_at": _ts(days=+10),
            "revoked_at": _ts(days=-1), "revoked_by": "cli:x", "revoke_reason": "done",
        },
        {
            "grant_id": "agr-expired", "profile_id": PROFILE, "pattern_key": "k-expired",
            "pattern_label": "expired", "granted_by": HUMAN, "granted_by_name": HUMAN_NAME,
            "granted_at": _ts(days=-40), "expires_at": _ts(days=-10),
        },
    ])
    expected = [r[0] for r in _exec_sql(_env["flow_db"], SQL_ACTIVE_GRANTS)]
    assert expected == ["agr-live2", "agr-live1"]

    assert run_cli(monkeypatch, "approval", "grants", "list", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert [row["grant_id"] for row in payload] == expected
    # 读面列名与 §7.4 第 1 条 SQL 同口径
    for key in (
        "grant_id", "profile_id", "pattern_label", "granted_by_name",
        "granted_at", "expires_at", "use_count", "last_used_at",
    ):
        assert key in payload[0]

    # --profile 过滤
    assert run_cli(
        monkeypatch, "approval", "grants", "list", "--profile", OTHER_PROFILE, "--json"
    ) == 0
    scoped = json.loads(capsys.readouterr().out)
    assert [row["grant_id"] for row in scoped] == ["agr-live2"]

    # 文本输出带 grant_id 与 profile
    assert run_cli(monkeypatch, "approval", "grants", "list", "--profile", PROFILE) == 0
    out = capsys.readouterr().out
    assert "agr-live1" in out and PROFILE in out
    assert "agr-revoked" not in out and "agr-expired" not in out


def test_cli_missing_action_returns_2(_env, monkeypatch, capsys):
    """``approval`` / ``approval grants`` 不带动作 ⇒ 参数非法（rc 2）."""
    assert run_cli(monkeypatch, "approval") == 2
    assert run_cli(monkeypatch, "approval", "grants") == 2
    assert "usage" in capsys.readouterr().err.lower()


# ════════════════════════════════════════════════════════════════════════
#  CLI · grants revoke（§7.2）
# ════════════════════════════════════════════════════════════════════════


def test_cli_revoke_writes_columns_keeps_row_and_writes_audit_row(
    _env, engine, monkeypatch, capsys
):
    """撤销：写 revoked_at / revoked_by=cli:<OS user> / revoke_reason，**不删行** + 审计行."""
    g = grants.add_always(
        PROFILE, KEY, pattern_label="python3 c · data · SELECT",
        granted_by=HUMAN, granted_by_name=HUMAN_NAME,
    )
    assert run_cli(
        monkeypatch, "approval", "grants", "revoke", g.grant_id, "--reason", "不再需要"
    ) == 0
    out = capsys.readouterr().out
    assert f"ok revoked {g.grant_id}" in out
    assert f"by=cli:{OS_USER}" in out

    rows = _grants_rows(_env["flow_db"])
    assert len(rows) == 1, "撤销不物理删行（审计要能看见曾授予、何时被谁撤）"
    row = rows[0]
    assert row["grant_id"] == g.grant_id
    assert row["revoked_at"] != ""
    assert row["revoked_by"] == f"cli:{OS_USER}"
    assert row["revoke_reason"] == "不再需要"

    audits = _audit_rows(_env["audit_db"])
    hits = [a for a in audits if a["matched"] == f"grant_revoked:{g.grant_id}"]
    assert len(hits) == 1
    assert hits[0]["decision"] == "allow"
    assert hits[0]["tool_name"] == "approval.grants"
    assert hits[0]["target"] == g.grant_id
    assert f"cli:{OS_USER}" in hits[0]["reason"]
    assert "不再需要" in hits[0]["reason"]


def test_cli_revoke_unknown_or_already_revoked_exit_1(_env, engine, monkeypatch, capsys):
    g = grants.add_always(PROFILE, KEY, granted_by=HUMAN, granted_by_name=HUMAN_NAME)
    assert run_cli(monkeypatch, "approval", "grants", "revoke", "agr-nope") == 1
    assert "not found" in capsys.readouterr().err.lower()

    assert run_cli(monkeypatch, "approval", "grants", "revoke", g.grant_id) == 0
    capsys.readouterr()
    assert run_cli(monkeypatch, "approval", "grants", "revoke", g.grant_id) == 1
    assert "already revoked" in capsys.readouterr().err.lower()
    # 第二次失败不重复写审计行
    hits = [a for a in _audit_rows(_env["audit_db"]) if a["matched"] == f"grant_revoked:{g.grant_id}"]
    assert len(hits) == 1


# ════════════════════════════════════════════════════════════════════════
#  CLI · grants prune（§7.3）
# ════════════════════════════════════════════════════════════════════════


def test_cli_prune_deletes_only_rows_older_than_threshold(_env, engine, monkeypatch, capsys):
    """``--older-than`` 只删 expires_at 早于阈值的行，打印删除数."""
    _seed_grants(_env["flow_db"], [
        {
            "grant_id": "agr-ancient", "profile_id": PROFILE, "pattern_key": "k-ancient",
            "granted_at": _ts(days=-400), "expires_at": _ts(days=-370),
        },
        {
            "grant_id": "agr-recent-expired", "profile_id": PROFILE, "pattern_key": "k-recent",
            "granted_at": _ts(days=-48), "expires_at": _ts(days=-18),
        },
        {
            "grant_id": "agr-live", "profile_id": PROFILE, "pattern_key": "k-live",
            "granted_at": _ts(days=-2), "expires_at": _ts(days=+22),
        },
    ])
    assert run_cli(monkeypatch, "approval", "grants", "prune", "--older-than", "90d") == 0
    out = capsys.readouterr().out
    assert "ok pruned 1 row(s)" in out and "older-than=90d" in out
    remaining = {r["grant_id"] for r in _grants_rows(_env["flow_db"])}
    assert remaining == {"agr-recent-expired", "agr-live"}

    # 阈值放宽到 5d ⇒ 12-10 那条（已过期 18 天）也被清掉
    assert run_cli(monkeypatch, "approval", "grants", "prune", "--older-than", "5d") == 0
    assert "ok pruned 1 row(s)" in capsys.readouterr().out
    assert {r["grant_id"] for r in _grants_rows(_env["flow_db"])} == {"agr-live"}

    # 默认阈值 90d（再跑一次 = 0 行）
    assert run_cli(monkeypatch, "approval", "grants", "prune") == 0
    default_out = capsys.readouterr().out
    assert "ok pruned 0 row(s)" in default_out
    assert "older-than=90d" in default_out


def test_cli_prune_missing_db_is_noop(_env, monkeypatch, capsys):
    assert not os.path.exists(_env["flow_db"])
    assert run_cli(monkeypatch, "approval", "grants", "prune") == 0
    assert "ok pruned 0 row(s)" in capsys.readouterr().out
    assert not os.path.exists(_env["flow_db"])


def test_cli_prune_rejects_bad_threshold(_env, engine, monkeypatch, capsys):
    assert run_cli(monkeypatch, "approval", "grants", "prune", "--older-than", "abc") == 2
    assert "older-than" in capsys.readouterr().err
    assert run_cli(monkeypatch, "approval", "grants", "prune", "--older-than", "-3d") == 2


# ════════════════════════════════════════════════════════════════════════
#  CLI · grants stats（§7.4 第 2 / 3 条 SQL）
# ════════════════════════════════════════════════════════════════════════


def test_cli_stats_matches_design_sql_for_scope_counts_and_grant_benefit(
    _env, engine, monkeypatch, capsys
):
    """stats --json 的两块读数 == §7.4 第 2 / 3 条 SQL（窗口内 / 全量收益）."""
    _seed_grants(_env["flow_db"], [
        {
            "grant_id": "agr-use5", "profile_id": PROFILE, "pattern_key": "k-use5",
            "granted_at": _ts(days=-5), "expires_at": _ts(days=+25),
            "use_count": 5, "last_used_at": _ts(hours=-1),
        },
        {
            "grant_id": "agr-use1", "profile_id": OTHER_PROFILE, "pattern_key": "k-use1",
            "granted_at": _ts(days=-45), "expires_at": _ts(days=-300),
            "use_count": 1,
        },
    ])
    _seed_requests(_env["flow_db"], [
        {
            "id": "apv-c1", "action": "code.modify", "target": "t1", "status": "approved",
            "decision": "approve", "decided_by": "grant:ags-1", "decided_by_name": HUMAN_NAME,
            "created_at": _ts(hours=-4), "scope": "session",
        },
        {
            "id": "apv-c2", "action": "code.modify", "target": "t2", "status": "approved",
            "decision": "approve", "decided_by": "grant:agr-use5",
            "decided_by_name": HUMAN_NAME, "created_at": _ts(hours=-3),
            "scope": "always",
        },
        {
            "id": "apv-c3", "action": "code.modify", "target": "t3", "status": "approved",
            "decision": "approve", "decided_by": "grant:agr-use5",
            "decided_by_name": HUMAN_NAME, "created_at": _ts(hours=-2),
            "scope": "always",
        },
        {
            "id": "apv-human", "action": "code.modify", "target": "t4", "status": "approved",
            "decision": "approve", "decided_by": HUMAN, "decided_by_name": HUMAN_NAME,
            "created_at": _ts(hours=-1), "scope": "once",
        },
        {
            # 窗口外（30 天前）—— 不计入默认 7 天窗口
            "id": "apv-old", "action": "code.modify", "target": "t5", "status": "approved",
            "decision": "approve", "decided_by": "grant:ags-9",
            "decided_by_name": HUMAN_NAME, "created_at": _ts(days=-30),
            "scope": "session",
        },
    ])

    assert run_cli(monkeypatch, "approval", "grants", "stats", "--json") == 0
    payload = json.loads(capsys.readouterr().out)

    sql_scope = {r[0]: r[1] for r in _exec_sql(_env["flow_db"], SQL_SCOPE_COUNTS)}
    assert sql_scope == {"session": 1, "always": 2}
    assert payload["grant_covered_by_scope"] == sql_scope
    assert payload["window_days"] == 7

    sql_benefit = [dict(r) for r in _exec_sql(_env["flow_db"], SQL_GRANT_BENEFIT)]
    assert [r["grant_id"] for r in sql_benefit] == ["agr-use5", "agr-use1"]
    reported = [
        {
            "grant_id": r["grant_id"], "profile_id": r["profile_id"],
            "pattern_key": r["pattern_key"], "use_count": r["use_count"],
            "last_used_at": r["last_used_at"],
        }
        for r in payload["grants_by_use_count"]
    ]
    assert reported == sql_benefit

    # 窗口可调：--days 60 把 30 天前那条也数进来
    assert run_cli(monkeypatch, "approval", "grants", "stats", "--days", "60", "--json") == 0
    wider = json.loads(capsys.readouterr().out)
    assert wider["grant_covered_by_scope"] == {"session": 2, "always": 2}

    # 文本读面
    assert run_cli(monkeypatch, "approval", "grants", "stats") == 0
    out = capsys.readouterr().out
    assert "always=2" in out and "agr-use5" in out and "use_count=5" in out


def test_cli_stats_on_missing_db_is_zeroed(_env, monkeypatch, capsys):
    assert run_cli(monkeypatch, "approval", "grants", "stats", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["grant_covered_by_scope"] == {}
    assert payload["grants_by_use_count"] == []
    assert not os.path.exists(_env["flow_db"])


# ════════════════════════════════════════════════════════════════════════
#  §11 M5 端到端（手工路径可自动化部分）
# ════════════════════════════════════════════════════════════════════════


def test_m5_1_three_same_shape_readonly_calls_in_one_session_share_one_card(_env, engine):
    """M5-1：同会话连发 3 次同形状只读 SELECT ⇒ 1 张卡（4 按钮）→ 点本会话允许 → 后 2 次不弹卡."""
    adapter = _ScopeCardAdapter(engine, approve_scope="session")
    sg.set_approval_deps(engine, adapter)
    cmd = _eligible_command(_env["data"])

    for _ in range(3):
        guard = sg.check_command(cmd)
        assert guard.blocked and guard.decision == "approval"
        assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is True

    assert len(adapter.cards) == 1, "第 2、3 次应被 session grant 覆盖（不再弹卡）"
    assert _card_action_ids(adapter.cards[0]) == [
        "approve_once", "approve_session", "approve_always", "reject",
    ]

    rows = _request_rows(_env["flow_db"])
    assert len(rows) == 3
    # 不取 rows[0]：created_at 是秒级，三次调用常落在同一秒里，而 ORDER BY created_at, id
    # 的平局项 id 是随机 uuid ⇒ 首行顺序不确定（约 2/3 概率落到 grant: 覆盖行）。
    # 按 decided_by 定位那一条「首次人工批准」行，并断言它恰好唯一存在。
    human_rows = [r for r in rows if r["decided_by"] == HUMAN]
    assert len(human_rows) == 1
    first = human_rows[0]
    assert first["scope"] == "session" and first["decided_by"] == HUMAN
    covered = [r for r in rows if r["decided_by"].startswith("grant:")]
    assert len(covered) == 2
    assert all(r["scope"] == "session" and r["status"] == "approved" for r in covered)
    assert len({r["decided_by"] for r in covered}) == 1
    assert covered[0]["decided_by"].startswith("grant:ags-")
    # session grant 不落 approval_grants 表
    assert _grants_rows(_env["flow_db"]) == []


def test_m5_2_new_session_asks_again_for_session_grant(_env, engine):
    """M5-2：``/new``（换 session_id）后同命令 ⇒ 重新弹卡（session 衰减）."""
    adapter = _ScopeCardAdapter(engine, approve_scope="session")
    sg.set_approval_deps(engine, adapter)
    cmd = _eligible_command(_env["data"])

    guard = sg.check_command(cmd)
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is True
    guard = sg.check_command(cmd)
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is True
    assert len(adapter.cards) == 1

    sg.set_session_id("ses-after-new")
    guard = sg.check_command(cmd)
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is False
    assert len(adapter.cards) == 2, "换会话后必须重新询问"


def test_m5_3_always_survives_new_session_and_restart_then_cli_revoke_restores_asking(
    _env, engine, monkeypatch, capsys
):
    """M5-3：点「始终允许（30 天）」⇒ 换会话 / 进程内表清空仍不问；CLI list 可见；revoke 恢复询问."""
    adapter = _ScopeCardAdapter(engine, approve_scope="always")
    sg.set_approval_deps(engine, adapter)
    cmd = _eligible_command(_env["data"])

    guard = sg.check_command(cmd)
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is True
    assert len(adapter.cards) == 1
    grant_row = _grants_rows(_env["flow_db"])[0]
    assert grant_row["revoked_at"] == ""
    assert grant_row["expires_at"] > grant_row["granted_at"]
    assert grant_row["use_count"] == 0

    # 换会话 + 清进程内 session 表（等价 /new + 网关重启）⇒ always 仍命中
    sg.set_session_id("ses-after-restart")
    grants.clear_session_grants()
    guard = sg.check_command(cmd)
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is True
    assert len(adapter.cards) == 1
    assert _grants_rows(_env["flow_db"])[0]["use_count"] == 1

    # shepherd approval grants list 看得到（JSON 读面与文本读面）
    capsys.readouterr()  # 清掉 self_guard 的 stdout 日志（CLI 读面只关心命令本身输出）
    assert run_cli(monkeypatch, "approval", "grants", "list", "--json") == 0
    listed = json.loads(capsys.readouterr().out)
    assert [r["grant_id"] for r in listed] == [grant_row["grant_id"]]
    assert listed[0]["use_count"] == 1
    assert run_cli(monkeypatch, "approval", "grants", "list") == 0
    assert grant_row["grant_id"] in capsys.readouterr().out

    # revoke 后立刻恢复询问（适配器对后续卡一律拒绝 ⇒ False）
    assert run_cli(
        monkeypatch, "approval", "grants", "revoke", grant_row["grant_id"], "--reason", "不再需要"
    ) == 0
    capsys.readouterr()
    guard = sg.check_command(cmd)
    assert asyncio.run(sg.request_code_modify_approval("terminal", cmd, guard)) is False
    assert len(adapter.cards) == 2

    # revoke 落库的行仍在（列标记，不删行），且 list 不再显示
    assert len(_grants_rows(_env["flow_db"])) == 1
    capsys.readouterr()
    assert run_cli(monkeypatch, "approval", "grants", "list", "--json") == 0
    assert json.loads(capsys.readouterr().out) == []
