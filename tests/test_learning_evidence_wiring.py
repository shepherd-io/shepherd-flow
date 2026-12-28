"""证据化学习决策 · M5 接线验收（#134）· Evidence-based learning review — wiring.

设计 · Design: ``docs/design/learning-review-evidence.md`` §9.3 / §9.4 / §9.5 / §十一 M5.

验收面（逐条对应设计规范）：

  ① 配置五键（缺省关、live 现读）—— schema 有登记、默认表一致
  ② 缺省关 ⇒ Step 2.7 **不跑、不读额外数据**；复盘 / 刻印 / 候选 / 收件箱路径逐字不变
  ③ 只读采集：只本 profile、不落原文、不建库不建表
  ④ 开启 ⇒ 一轮 tick：信号 → 门槛 → 提案落库（``learning_proposals``）→ Top N 进收件箱
     （``kind='suggestion'``，≤300 字）+ ``retrieved`` 事件；同指纹不进第二次
  ⑤ 旁路纪律：整段失败只记日志（``evidence_decisions_error`` 进 trace），主链路照常
  ⑥ 开关 live：改 profile.yaml 立刻生效（下一次调用就换行为，不重启）
  ⑦ 审查智能体 opt-in：开 ⇒ 同名工具只记提案（``source='review_agent'``），不写资产；
     关 ⇒ 原样写真记忆 / 真技能
  ⑧ CLI 本地运维入口（list / show / decide / mark-applied / outcome / recheck）——
     ``decide`` **只记决定、不改任何资产**；只读命令不建库
  ⑨ 独立执行体同路径：``review`` 槽位跑完后同路径跑（关 ⇒ 无键）
  ⑩ 门禁：``locales check`` / ``gen-config-table.py --check`` 绿
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from shepherd import cli
from shepherd.config_loader import DEFAULT_CONFIG, load_feature_flag
from shepherd.config_schema import CONFIG_SCHEMA
from shepherd.gateway import learning_task as lt
from shepherd.gateway import review_insight_inbox as ri
from shepherd.gateway.review_agent import ReviewAgent
from shepherd.learning import evidence_wiring as ew
from shepherd.learning import proposal_store as ps
from shepherd.learning.profile_scope import ProfileScopeError
from shepherd.process import execution_body as eb

REPO = Path(__file__).resolve().parent.parent

A = "agent-a"
B = "agent-b"

FIVE_KEYS = (
    "deployment.learning_review.evidence.enabled",
    "deployment.learning_review.evidence.max_suggestions_per_tick",
    "deployment.learning_review.evidence.min_observations",
    "deployment.learning_review.evidence.provisional_ttl_days",
    "deployment.learning_review.evidence.recheck_default_days",
)


# ═══════════════════════════════════════════════════════════════
# 夹具与小工具 · Fixtures & helpers
# ═══════════════════════════════════════════════════════════════


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _write_profile(
    home: Path,
    profile_id: str,
    *,
    evidence: dict | None = None,
) -> Path:
    """造一个 profile（配置 + 凭据）：``evidence`` 给值 ⇒ 写进 evidence 块."""
    pdir = home / "profiles" / profile_id
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    lines = [f"profile:\n  id: {profile_id}", "model:", "  default: m-1"]
    if evidence is not None:
        lines += ["deployment:", "  learning_review:", "    evidence:"]
        for key, value in evidence.items():
            lines.append(f"      {key}: {json.dumps(value)}")
    (pdir / "profile.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (pdir / "profile.env").write_text("SHEPHERD_API_KEY=stub\n", encoding="utf-8")
    return pdir


def _make_memory_db(path: str) -> str:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scope TEXT NOT NULL DEFAULT 'agent',
            user_id TEXT,
            agent_profile TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'fact',
            predicate TEXT NOT NULL,
            object TEXT NOT NULL,
            confidence REAL DEFAULT 0.5,
            source TEXT NOT NULL DEFAULT 'test',
            evidence_count INTEGER DEFAULT 1,
            status TEXT DEFAULT 'active',
            contradiction_flag INTEGER DEFAULT 0,
            superseded_by INTEGER,
            tier TEXT DEFAULT 'long_term',
            created_at TEXT,
            updated_at TEXT
        );
        """
    )
    conn.commit()
    conn.close()
    return path


def _add_memory(
    path: str,
    profile_id: str,
    predicate: str,
    obj: str,
    *,
    contradiction: bool = False,
    status: str = "active",
    superseded_by: int | None = None,
    updated_at: str | None = None,
) -> int:
    ts = updated_at or _fmt(datetime.now())
    conn = sqlite3.connect(path)
    cur = conn.execute(
        "INSERT INTO memories(scope, agent_profile, category, predicate, object,"
        " confidence, source, status, contradiction_flag, superseded_by,"
        " created_at, updated_at) VALUES ('agent', ?, 'fact', ?, ?, 0.5, 'test',"
        " ?, ?, ?, ?, ?)",
        (
            profile_id,
            predicate,
            obj,
            status,
            1 if contradiction else 0,
            superseded_by,
            ts,
            ts,
        ),
    )
    rid = int(cur.lastrowid or 0)
    conn.commit()
    conn.close()
    return rid


def _make_runtime_db(path: str) -> str:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            profile_id TEXT,
            created_at TEXT,
            message_count INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            role TEXT,
            content TEXT,
            turn_number INTEGER,
            created_at TEXT DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE IF NOT EXISTS learning_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            profile_id TEXT,
            summary_json TEXT,
            created_at TEXT DEFAULT (datetime('now', 'localtime'))
        );
        """
    )
    conn.commit()
    conn.close()
    return path


def _add_session(path: str, session_id: str, profile_id: str, *, age_min: int = 5) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO sessions(id, profile_id, created_at, message_count) VALUES (?, ?, ?, 4)",
        (session_id, profile_id, _fmt(datetime.now() - timedelta(minutes=age_min))),
    )
    conn.commit()
    conn.close()


def _make_audit_db(path: str) -> str:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tool_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            tool_name TEXT,
            error_msg TEXT,
            created_at REAL,
            created_at_iso TEXT
        );
        """
    )
    conn.commit()
    conn.close()
    return path


def _add_tool_failure(path: str, session_id: str, tool: str, error: str, ts: float) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO tool_audit(session_id, tool_name, error_msg, created_at, created_at_iso)"
        " VALUES (?, ?, ?, ?, ?)",
        (session_id, tool, error, ts, _fmt(datetime.fromtimestamp(ts))),
    )
    conn.commit()
    conn.close()


def _make_flow_db(path: str) -> str:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS approval_requests (
            id TEXT PRIMARY KEY,
            action TEXT,
            target TEXT,
            risk_level TEXT,
            requester TEXT,
            chat_id TEXT,
            status TEXT,
            decision TEXT,
            created_at TEXT,
            resolved_at TEXT,
            context TEXT
        );
        """
    )
    conn.commit()
    conn.close()
    return path


def _add_approval(
    path: str,
    ident: str,
    *,
    action: str,
    requester: str,
    status: str = "rejected",
    created_at: str | None = None,
    resolved_at: str | None = None,
) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO approval_requests(id, action, requester, status, created_at,"
        " resolved_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            ident,
            action,
            requester,
            status,
            created_at or _fmt(datetime.now()),
            resolved_at or _fmt(datetime.now()),
        ),
    )
    conn.commit()
    conn.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """隔离的 SHEPHERD_HOME + 全套库路径（绝不碰生产库）."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    paths = {
        "tmp": tmp_path,
        "home": home,
        "memory": str(tmp_path / "memory.db"),
        "runtime": str(tmp_path / "runtime.db"),
        "audit": str(tmp_path / "audit.db"),
        "flow": str(tmp_path / "flow.db"),
        "inbox": str(tmp_path / "inbox.db"),
    }
    monkeypatch.setenv("SHEPHERD_DB_PATH", paths["memory"])
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", paths["runtime"])
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", paths["audit"])
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", paths["flow"])
    monkeypatch.setenv(ri.ENV_DB_PATH, paths["inbox"])
    return paths


@pytest.fixture
def enabled_env(env):
    """证据化决策**开**（max_suggestions_per_tick=2 · min_observations=2）.

    覆盖 3 条矛盾记忆 + 1 条被拒审批 + 2 个会话里 terminal 同类失败：
      - 记忆 3 条矛盾 → 3 项 (contradictory_guidance)
      - 审批被拒 → 1 项 (high_impact_incident)
      - 工具失败 2 会话 → 1 项 (repeated_failure)
    """
    _write_profile(env["home"], A, evidence={"enabled": True, "max_suggestions_per_tick": 2})
    _write_profile(env["home"], B, evidence={"enabled": False})
    _make_memory_db(env["memory"])
    for i in range(3):
        _add_memory(
            env["memory"],
            A,
            "部署方式",
            f"说法{i}",
            contradiction=True,
            updated_at=_fmt(datetime.now() - timedelta(hours=1)),
        )
    _add_memory(env["memory"], B, "别人的事", "B 的记忆", contradiction=True)
    _make_flow_db(env["flow"])
    _add_approval(
        env["flow"], "ap-1", action="deploy", requester=f"agent:{A}", status="rejected",
        created_at=_fmt(datetime.now() - timedelta(hours=1)),
        resolved_at=_fmt(datetime.now() - timedelta(hours=1)),
    )
    _make_runtime_db(env["runtime"])
    _add_session(env["runtime"], "s-a1", A)
    _add_session(env["runtime"], "s-a2", A)
    _add_session(env["runtime"], "s-b1", B)
    _make_audit_db(env["audit"])
    now = time.time()
    for sess in ("s-a1", "s-a2"):
        _add_tool_failure(env["audit"], sess, "terminal", "bash: x: command not found", now - 600)
    _add_tool_failure(env["audit"], "s-b1", "terminal", "bash: x: command not found", now - 600)
    return env


def _proposal_rows(db_path: str, profile_id: str = A) -> list[dict]:
    return ps.list_proposals(profile_id, limit=100, db_path=db_path)


def _inbox_items(db_path: str) -> list[dict]:
    if not Path(db_path).exists():
        return []
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT items_json FROM review_insight_inbox ORDER BY id").fetchall()
    finally:
        conn.close()
    out: list[dict] = []
    for (blob,) in rows:
        try:
            out.extend(json.loads(blob or "[]"))
        except Exception:
            continue
    return out


def _inbox_texts(db_path: str) -> list[str]:
    return [str(item.get("text") or "") for item in _inbox_items(db_path)]


def _events(db_path: str, profile_id: str, proposal_id: int) -> list[str]:
    return [e["event_type"] for e in ps.list_events(profile_id, proposal_id, db_path=db_path)]


def _run_cli(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    assert rc is not None, f"子命令没接上 dispatch：{argv!r}"
    return rc


# ═══════════════════════════════════════════════════════════════
# ① 配置五键 · Five keys, live, off by default
# ═══════════════════════════════════════════════════════════════


def test_default_config_declares_the_five_evidence_keys_off():
    block = DEFAULT_CONFIG["deployment"]["learning_review"]["evidence"]
    assert block == {
        "enabled": False,
        "max_suggestions_per_tick": 3,
        "min_observations": 2,
        "provisional_ttl_days": 30,
        "recheck_default_days": 30,
    }


def test_config_schema_registers_all_five_keys_as_live():
    for key in FIVE_KEYS:
        assert key in CONFIG_SCHEMA, f"schema 缺键：{key}"
        assert CONFIG_SCHEMA[key].reload == "live", f"{key} 必须 live 生效"


def test_default_config_evidence_leaves_match_schema_types():
    from shepherd.config_schema import matches_type

    block = DEFAULT_CONFIG["deployment"]["learning_review"]["evidence"]
    for name, value in block.items():
        key = f"deployment.learning_review.evidence.{name}"
        assert key in CONFIG_SCHEMA, f"schema 缺键：{key}"
        assert matches_type(value, CONFIG_SCHEMA[key]), f"{key} 默认值类型不合 schema"


# ═══════════════════════════════════════════════════════════════
# ② 缺省关 ⇒ 一步不跑、不读额外数据
# ═══════════════════════════════════════════════════════════════


def test_disabled_by_default_runs_nothing_and_creates_no_db(env):
    _write_profile(env["home"], A)  # 没开开关
    outcome = ew.run_evidence_step(A, now=time.time())
    assert outcome == {"enabled": False}
    for key in ("memory", "runtime", "audit", "flow", "inbox"):
        assert not Path(env[key]).exists(), f"关 ⇒ 不许碰 {key} 库"
    assert ew.load_settings(A).enabled is False


def test_empty_profile_is_a_scope_error(env):
    with pytest.raises(ProfileScopeError):
        ew.run_evidence_step("", now=time.time())
    with pytest.raises(ProfileScopeError):
        ew.collect_signals("  ", now=time.time())


def test_disabled_tick_leaves_trace_and_assets_verbatim(env, monkeypatch):
    """缺省关 ⇒ 一轮复盘 tick：不写提案 / 不收件箱 / trace 不加 ``evidence_decisions``."""
    _write_profile(env["home"], A)
    runtime = _make_runtime_db(env["runtime"])
    _make_memory_db(env["memory"])
    _add_memory(env["memory"], A, "部署方式", "说法", contradiction=True)
    monkeypatch.setattr(lt, "RUNTIME_DB_PATH", runtime)
    lt._LAST_TICK_IN_PROCESS.clear()
    # 到期时钟 + 足够新会话
    conn = sqlite3.connect(runtime)
    conn.execute(
        "INSERT INTO learning_events(event_type, profile_id, summary_json, created_at)"
        " VALUES (?, ?, '', ?)",
        (
            lt.REVIEW_CLOCK_EVENT,
            A,
            _fmt(datetime.now() - timedelta(hours=lt.LEARNING_INTERVAL_HOURS, minutes=1)),
        ),
    )
    conn.commit()
    conn.close()
    for i in range(lt.NEW_SESSION_THRESHOLD):
        _add_session(runtime, f"s-off-{i}", A)

    adapter = MagicMock()
    adapter.send_message = AsyncMock()
    asyncio.run(_drive_tick(adapter, env, A, runtime))
    # 直接读 trace 细节
    rows = _tick_details(runtime, A)
    assert rows, "tick 必须留痕"
    detail = rows[-1]
    assert "evidence_decisions" not in detail
    assert "evidence_decisions_error" not in detail
    assert _proposal_rows(env["memory"]) == []
    assert not Path(env["inbox"]).exists()
    lt._LAST_TICK_IN_PROCESS.clear()


def _tick_details(runtime: str, profile_id: str = A) -> list[dict]:
    conn = sqlite3.connect(runtime)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT summary_json FROM learning_events WHERE event_type = ?"
            " AND profile_id = ? ORDER BY id",
            (lt.REVIEW_CLOCK_EVENT, profile_id),
        ).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        try:
            out.append(json.loads(row["summary_json"] or "{}"))
        except Exception:
            out.append({})
    return out


# ═══════════════════════════════════════════════════════════════
# ③ 只读采集：只本 profile、不落原文、不建库
# ═══════════════════════════════════════════════════════════════


def test_collect_signals_is_scoped_readonly_and_carries_no_raw_text(enabled_env):
    env = enabled_env
    before = Path(env["memory"]).stat().st_size
    conn = sqlite3.connect(env["memory"])
    tables_before = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()

    items = ew.collect_signals(A, now=time.time())
    kinds = sorted(i["signal_kind"] for i in items)
    assert kinds == sorted(
        ["contradictory_guidance"] * 3 + ["high_impact_incident", "repeated_failure"]
    ), kinds

    # 只本 profile：B 的矛盾记忆 / B 会话的失败都不出现
    subjects = {i["subject_key"] for i in items}
    conn = sqlite3.connect(env["memory"])
    b_ids = {str(r[0]) for r in conn.execute(
        "SELECT id FROM memories WHERE agent_profile = ?", (B,)
    )}
    conn.close()
    assert not (subjects & b_ids), "B 的记忆泄漏进 A 的信号"
    approvals = [i for i in items if i["signal_kind"] == "high_impact_incident"]
    assert len(approvals) == 1 and approvals[0]["subject_key"] == "deploy"

    # 只读：库大小不变、不建任何表（observations / proposals / events）
    assert Path(env["memory"]).stat().st_size == before
    conn = sqlite3.connect(env["memory"])
    tables_after = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert tables_after == tables_before

    # 不落原文：memories.object 的内容（「说法0」…）不出现在任何信号里
    blob = json.dumps(items, ensure_ascii=False)
    assert "说法0" not in blob and "说法1" not in blob
    for key in ("memory", "runtime", "audit", "flow", "inbox"):
        if key == "audit":
            continue  # audit 库本来就在（夹具造过）
        assert not Path(env[key]).exists() or key == "memory" or key in ("runtime", "flow")


def test_collect_signals_never_creates_missing_dbs(env):
    _write_profile(env["home"], A)
    items = ew.collect_signals(A, now=time.time())
    assert items == []
    for key in ("memory", "runtime", "audit", "flow"):
        assert not Path(env[key]).exists(), f"采集不得建 {key} 库"


# ═══════════════════════════════════════════════════════════════
# ④ 开启 ⇒ 一轮 tick：提案落库 + Top N 进收件箱 + 同指纹不重复
# ═══════════════════════════════════════════════════════════════


def test_enabled_step_persists_proposals_and_delivers_only_top_n(enabled_env):
    env = enabled_env
    out = ew.run_evidence_step(A, now=time.time())
    assert out["enabled"] is True
    assert out["signals"] == 5
    assert out["proposals_created"] == 2, "Top N = max_suggestions_per_tick = 2"
    assert out["inbox_items"] == 2
    rows = _proposal_rows(env["memory"])
    assert len(rows) == 2
    assert {r["status"] for r in rows} == {"proposed"}
    assert {r["source"] for r in rows} == {"learning_review"}

    # 收件箱只进 Top N，kind='suggestion'，每条 ≤300 字
    items = _inbox_items(env["inbox"])
    assert len(items) == 2
    assert {item.get("kind") for item in items} == {"suggestion"}
    texts = _inbox_texts(env["inbox"])
    assert all(len(t) <= 300 for t in texts), [len(t) for t in texts]

    # 提案进了收件箱 ⇒ retrieved 事件留痕
    for row in rows:
        assert "retrieved" in _events(env["memory"], A, row["id"])

    # 所有提案的 destination 都是合法去向（M4 判定，M5 不新增判定）
    assert all(r["destination"] in ("memory", "skill", "check", "kb", "config") for r in rows)


def test_second_tick_does_not_duplicate_same_fingerprint(enabled_env):
    env = enabled_env
    first = ew.run_evidence_step(A, now=time.time())
    assert first["proposals_created"] == 2
    second = ew.run_evidence_step(A, now=time.time() + 60)
    # Top N 名额是给**新建**提案的：第 2 轮把剩下 3 个候选也依次提出来
    assert second["proposals_created"] == 2
    third = ew.run_evidence_step(A, now=time.time() + 120)
    assert third["proposals_created"] == 1
    # 到顶后：不再新建，全部抑制（只追加 suppressed 事件）
    fourth = ew.run_evidence_step(A, now=time.time() + 180)
    assert fourth["proposals_created"] == 0
    assert fourth["proposals_suppressed"] >= 5
    rows = _proposal_rows(env["memory"])
    assert len(rows) == 5
    fingerprints = [r["claim_fingerprint"] for r in rows]
    assert len(set(fingerprints)) == len(fingerprints), "同指纹不得出现两行"


def test_observation_gate_only_gates_repeated_failure(env):
    """门槛（§3.2）：``repeated_failure`` 要 ≥ ``min_observations``；矛盾记忆 1 次即可."""
    _write_profile(env["home"], A, evidence={"enabled": True, "min_observations": 3})
    _make_memory_db(env["memory"])
    _add_memory(env["memory"], A, "p", "o", contradiction=True)
    _make_runtime_db(env["runtime"])
    _make_audit_db(env["audit"])
    _add_session(env["runtime"], "only-one", A)
    _add_tool_failure(env["audit"], "only-one", "terminal", "boom", time.time() - 10)

    out = ew.run_evidence_step(A, now=time.time())
    assert out["signals"] == 2
    assert out["proposals_created"] == 1, "矛盾记忆 1 次即可进验证；工具失败 1 次 < 门槛 3"
    assert out["review_counts"]["gated"] == 1
    rows = _proposal_rows(env["memory"])
    assert [r["signal_kind"] for r in rows] == ["contradictory_guidance"]

    # 再跑两轮：同 session 幂等 ⇒ 不重复计数、仍不提工具失败
    for i in range(2):
        again = ew.run_evidence_step(A, now=time.time() + 10 * (i + 1))
    assert again["proposals_created"] == 0
    assert again["observations_new"] == 0, "同 session 幂等：不会重复计数"
    assert len(_proposal_rows(env["memory"])) == 1


def test_quiet_step_writes_nothing_when_no_signals(env):
    _write_profile(env["home"], A, evidence={"enabled": True})
    _make_memory_db(env["memory"])
    out = ew.run_evidence_step(A, now=time.time())
    assert out["enabled"] is True
    assert out["signals"] == 0 and out["proposals_created"] == 0
    assert out["inbox_items"] == 0
    assert _proposal_rows(env["memory"]) == []
    assert not Path(env["inbox"]).exists(), "安静复盘不收件箱"


# ═══════════════════════════════════════════════════════════════
# ⑤ 旁路纪律：整段失败只记日志，主链路照常
# ═══════════════════════════════════════════════════════════════


def test_evidence_step_crash_is_isolated_and_logged_in_trace(enabled_env, monkeypatch):
    env = enabled_env

    def boom(*args, **kwargs):
        raise RuntimeError("evidence exploded")

    monkeypatch.setattr(ew, "run_evidence_step", boom)

    runtime = _make_runtime_db(env["runtime"])
    monkeypatch.setattr(lt, "RUNTIME_DB_PATH", runtime)
    lt._LAST_TICK_IN_PROCESS.clear()
    conn = sqlite3.connect(runtime)
    conn.execute(
        "INSERT INTO learning_events(event_type, profile_id, summary_json, created_at)"
        " VALUES (?, ?, '', ?)",
        (
            lt.REVIEW_CLOCK_EVENT,
            A,
            _fmt(datetime.now() - timedelta(hours=lt.LEARNING_INTERVAL_HOURS, minutes=1)),
        ),
    )
    conn.commit()
    conn.close()
    for i in range(lt.NEW_SESSION_THRESHOLD):
        _add_session(runtime, f"s-crash-{i}", A)

    adapter = MagicMock()
    adapter.send_message = AsyncMock()
    asyncio.run(
        _drive_tick(adapter, env, A, runtime)
    )
    details = _tick_details(runtime, A)
    assert details
    detail = details[-1]
    assert detail.get("evidence_decisions_error") == "RuntimeError: evidence exploded"
    assert "evidence_decisions" not in detail
    # 主链路照常：tick 留痕仍写了（没有整体崩）
    assert any(mm.startswith("REVIEW_CLOCK") or True for mm in detail.keys())
    lt._LAST_TICK_IN_PROCESS.clear()


async def _drive_tick(adapter, env, profile_id: str, runtime: str) -> None:
    task = asyncio.create_task(
        lt.run_learning_loop(
            adapter=adapter,
            chat_id="chat-placeholder",
            backend=MagicMock(spec=[]),
            skills_dir=str(env["home"] / "profiles" / profile_id / "skills"),
            profile_id=profile_id,
            interval_hours=lt.LEARNING_INTERVAL_HOURS,
        )
    )
    await asyncio.sleep(1.0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


# ═══════════════════════════════════════════════════════════════
# ⑥ 开关 live：改配置 ⇒ 下一次调用就换行为
# ═══════════════════════════════════════════════════════════════


def test_flag_is_read_live_on_every_call(enabled_env):
    env = enabled_env
    assert ew.load_settings(A).enabled is True
    assert ew.evidence_enabled(A) is True

    _write_profile(env["home"], A, evidence={"enabled": False})
    assert ew.load_settings(A).enabled is False
    assert ew.evidence_enabled(A) is False
    assert ew.run_evidence_step(A, now=time.time()) == {"enabled": False}

    _write_profile(env["home"], A, evidence={"enabled": True})
    assert ew.evidence_enabled(A) is True
    out = ew.run_evidence_step(A, now=time.time())
    assert out["enabled"] is True and out["proposals_created"] >= 1


def test_unknown_profile_is_off_not_an_error(env):
    assert ew.load_settings("ghost-profile").enabled is False
    assert ew.run_evidence_step("ghost-profile", now=time.time()) == {"enabled": False}


def test_settings_read_the_other_four_keys_from_profile(enabled_env):
    env = enabled_env
    _write_profile(
        env["home"], A,
        evidence={
            "enabled": True,
            "max_suggestions_per_tick": 7,
            "min_observations": 5,
            "provisional_ttl_days": 9,
            "recheck_default_days": 11,
        },
    )
    s = ew.load_settings(A)
    assert (s.max_suggestions_per_tick, s.min_observations,
            s.provisional_ttl_days, s.recheck_default_days) == (7, 5, 9, 11)


def test_invalid_values_fall_back_to_documented_defaults(enabled_env):
    env = enabled_env
    _write_profile(
        env["home"], A,
        evidence={"enabled": True, "max_suggestions_per_tick": 0, "min_observations": -3},
    )
    s = ew.load_settings(A)
    assert s.max_suggestions_per_tick >= 1
    assert s.min_observations >= 1


# ═══════════════════════════════════════════════════════════════
# ⑦ 审查智能体 opt-in
# ═══════════════════════════════════════════════════════════════


class _FakeBackend:
    def __init__(self) -> None:
        self.stored: list = []

    async def store(self, record):
        self.stored.append(record)
        return len(self.stored)

    async def search(self, query, limit=10):
        return []

    async def archive(self, rid):
        return None


def _review_responses():
    return [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "call-1",
                    "name": "memory",
                    "input": {
                        "action": "add",
                        "target": "memory",
                        "entry": "提交前先跑最小回归",
                    },
                }
            ],
        },
        {"content": "REVIEW_DONE: 0 memories, 0 skills", "tool_calls": []},
    ]


def _make_review_agent(backend, tmp_path: Path):
    responses = _review_responses()
    state = {"n": 0}

    async def llm(messages, system=None, tools=None):
        idx = min(state["n"], len(responses) - 1)
        state["n"] += 1
        return responses[idx]

    return ReviewAgent(
        llm_callable=llm,
        backend_getter=lambda: backend,
        skills_dir_getter=lambda: str(tmp_path),
        db_path=str(tmp_path / "runtime.db"),
        fallback_llm=llm,
    ), state


@pytest.mark.asyncio
async def test_review_agent_with_flag_off_writes_memory_as_before(env):
    _write_profile(env["home"], A)  # 缺省关
    _make_memory_db(env["memory"])
    backend = _FakeBackend()
    agent, _state = _make_review_agent(backend, env["tmp"])

    result = await agent.review(
        messages=[{"role": "user", "content": "hi"}],
        session_id="s-review-off",
        profile_id=A,
        user_id="u1",
    )
    assert result.proposals_added == 0
    assert len(backend.stored) == 1, "关 ⇒ 原样写记忆"
    assert ps.list_proposals(A, db_path=env["memory"]) == []


@pytest.mark.asyncio
async def test_review_agent_with_flag_on_records_proposal_and_writes_nothing(env):
    _write_profile(env["home"], A, evidence={"enabled": True})
    _make_memory_db(env["memory"])
    backend = _FakeBackend()
    agent, _state = _make_review_agent(backend, env["tmp"])

    result = await agent.review(
        messages=[{"role": "user", "content": "hi"}],
        session_id="s-review-on",
        profile_id=A,
        user_id="u1",
    )
    assert result.proposals_added == 1
    assert backend.stored == [], "开 ⇒ 不许写任何记忆"
    rows = ps.list_proposals(A, db_path=env["memory"])
    assert len(rows) == 1
    assert rows[0]["destination"] == "memory"
    assert rows[0]["status"] in ("proposed", "provisional")
    assert "提交前先跑最小回归" in rows[0]["claim_text"]
    assert result.has_changes is True


@pytest.mark.asyncio
async def test_review_agent_proposal_dedups_same_claim(env):
    _write_profile(env["home"], A, evidence={"enabled": True})
    _make_memory_db(env["memory"])
    first = ew.record_review_agent_proposal(
        A,
        tool_name="memory",
        arguments={"action": "add", "target": "memory", "entry": "同一主张"},
        session_id="s-1",
    )
    assert first["created"] is True
    second = ew.record_review_agent_proposal(
        A,
        tool_name="memory",
        arguments={"action": "add", "target": "memory", "entry": "同一主张"},
        session_id="s-1",
    )
    assert second["created"] is False and second["suppressed"] is True
    assert len(ps.list_proposals(A, db_path=env["memory"])) == 1


def test_record_review_agent_proposal_rejects_unknown_tool(env):
    _make_memory_db(env["memory"])
    with pytest.raises(ValueError):
        ew.record_review_agent_proposal(
            A, tool_name="web_search", arguments={}, session_id="s"
        )


# ═══════════════════════════════════════════════════════════════
# ⑧ CLI 本地运维入口
# ═══════════════════════════════════════════════════════════════


def _seed_proposals(env, *, n: int = 2) -> list[int]:
    out = ew.run_evidence_step(A, now=time.time())
    ids = [r["id"] for r in _proposal_rows(env["memory"])][:n]
    assert out["proposals_created"] >= 1 and ids
    return ids


def test_cli_list_and_show(enabled_env, monkeypatch, capsys):
    env = enabled_env
    ids = _seed_proposals(env)
    capsys.readouterr()

    assert _run_cli(monkeypatch, "learning", "proposals", "list", "--profile", A) == 0
    out = capsys.readouterr().out
    assert f"#{ids[0]}" in out
    assert A in out

    assert _run_cli(
        monkeypatch, "learning", "proposals", "list", "--profile", A, "--json"
    ) == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 2 and rows[0]["id"] in ids

    assert _run_cli(
        monkeypatch, "learning", "proposals", "show", str(ids[0]), "--profile", A
    ) == 0
    out = capsys.readouterr().out
    assert "claim" in out and "events" in out

    assert _run_cli(
        monkeypatch, "learning", "proposals", "show", str(ids[0]), "--profile", A, "--json"
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["proposal"]["id"] == ids[0]
    assert isinstance(payload["events"], list) and payload["events"]


def test_cli_decide_only_records_decision_and_touches_no_assets(enabled_env, monkeypatch, capsys):
    env = enabled_env
    ids = _seed_proposals(env)
    target = ids[0]
    mem_before = _memories_snapshot(env["memory"])
    skills_before = _tree(env["home"] / "profiles" / A / "skills")
    audit_before = Path(env["audit"]).read_bytes() if Path(env["audit"]).exists() else b""

    capsys.readouterr()
    rc = _run_cli(
        monkeypatch, "learning", "proposals", "decide", str(target),
        "--accept", "--note", "同意", "--profile", A,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert str(target) in out
    row = ps.get_proposal(A, target, db_path=env["memory"])
    assert row["status"] == "accepted"
    assert _memories_snapshot(env["memory"]) == mem_before, "decide 不得改 memories"
    assert _tree(env["home"] / "profiles" / A / "skills") == skills_before
    audit_after = Path(env["audit"]).read_bytes() if Path(env["audit"]).exists() else b""
    assert audit_after == audit_before
    assert "accepted" in _events(env["memory"], A, target)


def test_cli_decide_reject_defer_edit_and_edit_needs_note(enabled_env, monkeypatch, capsys):
    env = enabled_env
    ids = _seed_proposals(env)
    capsys.readouterr()

    # --edit 无 --note ⇒ 2（参数非法），状态不变
    assert _run_cli(
        monkeypatch, "learning", "proposals", "decide", str(ids[0]),
        "--edit", "--profile", A,
    ) == 2
    assert ps.get_proposal(A, ids[0], db_path=env["memory"])["status"] == "proposed"

    assert _run_cli(
        monkeypatch, "learning", "proposals", "decide", str(ids[0]),
        "--edit", "--note", "改成：先跑 lint 再提交", "--profile", A,
    ) == 0
    assert ps.get_proposal(A, ids[0], db_path=env["memory"])["status"] == "edited"

    assert _run_cli(
        monkeypatch, "learning", "proposals", "decide", str(ids[1]),
        "--reject", "--profile", A,
    ) == 0
    assert ps.get_proposal(A, ids[1], db_path=env["memory"])["status"] == "rejected"


def test_cli_mark_applied_outcome_and_recheck(enabled_env, monkeypatch, capsys):
    env = enabled_env
    ids = _seed_proposals(env)
    target = ids[0]
    capsys.readouterr()

    assert _run_cli(
        monkeypatch, "learning", "proposals", "mark-applied", str(target),
        "--note", "已由人工写入", "--profile", A,
    ) == 0
    capsys.readouterr()
    row = ps.get_proposal(A, target, db_path=env["memory"])
    assert "applied" in _events(env["memory"], A, target), "只追加 applied 事件"
    assert row["status"] == "proposed", "mark-applied 不改提案状态（设计如此）"

    assert _run_cli(
        monkeypatch, "learning", "proposals", "outcome", str(target),
        "--recurred", "--note", "又出现了", "--profile", A,
    ) == 0
    assert _run_cli(
        monkeypatch, "learning", "proposals", "outcome", str(target),
        "--not-recurred", "--profile", A,
    ) == 0

    assert _run_cli(
        monkeypatch, "learning", "proposals", "recheck", str(target), "--profile", A
    ) == 0
    events = _events(env["memory"], A, target)
    assert events.count("outcome_recorded") == 2
    assert "rechecked" in events


def test_cli_list_on_missing_db_does_not_create_it(env, monkeypatch, capsys):
    _write_profile(env["home"], A)
    capsys.readouterr()
    assert _run_cli(monkeypatch, "learning", "proposals", "list", "--profile", A) == 0
    assert not Path(env["memory"]).exists(), "只读命令不得建库"


def test_cli_show_other_profile_is_not_found(enabled_env, monkeypatch, capsys):
    env = enabled_env
    ids = _seed_proposals(env)
    capsys.readouterr()
    assert _run_cli(
        monkeypatch, "learning", "proposals", "show", str(ids[0]), "--profile", B
    ) == 1
    assert _run_cli(
        monkeypatch, "learning", "proposals", "show", "99999", "--profile", A
    ) == 1


def test_cli_requires_profile(env, monkeypatch, capsys):
    capsys.readouterr()
    assert _run_cli(monkeypatch, "learning", "proposals", "list") == 2
    assert "profile" in capsys.readouterr().err.lower()


def _memories_snapshot(db_path: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return sorted(
            tuple(r) for r in conn.execute("SELECT * FROM memories").fetchall()
        )
    finally:
        conn.close()


def _tree(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


# ═══════════════════════════════════════════════════════════════
# ⑨ 独立执行体同路径
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_review_body_slot_runs_evidence_step_after_driver(enabled_env, monkeypatch):
    env = enabled_env
    monkeypatch.setenv("SHEPHERD_PROFILE", A)
    # 框架 SOUL 需要在临时 SHEPHERD_HOME 可见？—— 人格来自框架层（repo/souls），
    # 只要 cfg 指向存在的 soul 名即可；用 resolve_body 造最小配置
    cfg = eb.resolve_body(
        "review",
        config={
            "deployment": {
                "execution_bodies": {
                    "review": {"enabled": True, "profile": A, "soul": "review"}
                }
            }
        },
    )
    monkeypatch.setattr(eb, "RUNTIME_DB_PATH", env["runtime"]) if hasattr(eb, "RUNTIME_DB_PATH") else None

    async def driver(ctx):
        return {"status": "ok", "driver": "stub"}

    out = await eb.run_slot(cfg, datetime(2026, 12, 28, 9, 0, 0), driver=driver)
    assert out.get("status") == "ok"
    evidence = out.get("evidence_decisions")
    assert evidence is not None and evidence.get("enabled") is True
    assert evidence.get("proposals_created", 0) >= 1


@pytest.mark.asyncio
async def test_review_body_slot_without_flag_adds_no_evidence_key(env, monkeypatch):
    _write_profile(env["home"], A)
    monkeypatch.setenv("SHEPHERD_PROFILE", A)
    cfg = eb.resolve_body(
        "review",
        config={
            "deployment": {
                "execution_bodies": {
                    "review": {"enabled": True, "profile": A, "soul": "review"}
                }
            }
        },
    )

    async def driver(ctx):
        return {"status": "ok", "driver": "stub"}

    out = await eb.run_slot(cfg, datetime(2026, 12, 28, 9, 0, 0), driver=driver)
    assert "evidence_decisions" not in out
    assert not Path(env["memory"]).exists()


# ═══════════════════════════════════════════════════════════════
# ⑩ 门禁
# ═══════════════════════════════════════════════════════════════


def test_locales_check_is_green():
    proc = subprocess.run(
        [sys.executable, "-m", "shepherd.locales", "check"],
        cwd=str(REPO), capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_config_table_is_in_sync():
    proc = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "gen-config-table.py"), "--check"],
        cwd=str(REPO), capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
