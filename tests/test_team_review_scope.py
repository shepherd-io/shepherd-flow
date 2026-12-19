"""团队复盘 scope（同一 review 执行体）· Team-scope learning review (0.3.1 / L2).

A/B/C 多 profile 夹具（controller=C + 两个普通 profile A/B）锁死验收边界：

- team scope 仅在显式配置的 controller profile 上可执行；非 controller 调用
  fail closed 并留拒痕；
- 团队复盘只读团队级共享资产 / 团队审计 / 显式提名元数据，**不读任何 profile 的
  私有记忆、私有会话、私有 L3 或私有收件箱**；
- 按天最多一次（同一自然日重复 tick 不重复执行 / 不重复投递；跨日补一次）；
- 结论只进 controller 的 review-insight 收件箱 + 团队审计记录，其他 profile 的
  收件箱 / 私有目录无变化；
- 无实质发现明确输出「无」并静默不投递；
- team 步骤失败不影响个人复盘主链路；关闭时回到 personal-only 路径。

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from shepherd.gateway import learning_task as lt
from shepherd.gateway import review_insight_inbox as ri
from shepherd.learning import skill_promotion as sp
from shepherd.learning import team_review as tr
from shepherd.learning.curator_reflector import ReflectionReport, SessionPattern

A = "agent-a"
B = "agent-b"
C = "controller-c"

PRIVATE_MEM = "PRIVATE-MEMORY-SENTINEL-A"
PRIVATE_SESSION = "PRIVATE-SESSION-SENTINEL-A"
PRIVATE_L3 = "PRIVATE-L3-SENTINEL-A"
PRIVATE_INBOX = "PRIVATE-INBOX-SENTINEL-A"


def _write_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def _setup(tmp_path, monkeypatch, *, team_enabled: bool = True,
           controller: str = C) -> dict:
    home = tmp_path / "home"
    for pid in (A, B, C):
        (home / "profiles" / pid / "skills").mkdir(parents=True, exist_ok=True)
    (home / "data").mkdir(parents=True, exist_ok=True)
    l2 = home / "skills"
    l2.mkdir(parents=True, exist_ok=True)
    _write_yaml(
        home / "shared.yaml",
        {
            "deployment": {
                "learning_review": {
                    "team": {
                        "enabled": team_enabled,
                        "controller_profile": controller,
                        "interval_hours": 24,
                        "min_evidence": 2,
                    }
                }
            }
        },
    )
    for pid in (A, B):
        _write_yaml(
            home / "profiles" / pid / "profile.yaml",
            {"profile": {"id": pid, "name": pid}},
        )
    _write_yaml(
        home / "profiles" / C / "profile.yaml",
        {"profile": {"id": C, "name": C}, "role": "platform-admin"},
    )
    runtime = home / "data" / "runtime.db"
    memory = home / "data" / "memory.db"
    flow = home / "data" / "flow.db"
    inbox = home / "data" / "inbox.db"

    # runtime.db：最小 sessions / messages / learning_events
    conn = sqlite3.connect(runtime)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, profile_id TEXT, created_at TEXT,
            root_session_id TEXT, parent_session_id TEXT
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,
            content TEXT, created_at TEXT DEFAULT (datetime('now','localtime'))
        );
        """
    )
    conn.execute(
        "INSERT INTO sessions(id, profile_id, created_at, root_session_id) "
        "VALUES ('sess-a', ?, '2026-12-19 10:00:00', 'sess-a')", (A,)
    )
    conn.execute(
        "INSERT INTO messages(session_id, role, content) VALUES ('sess-a', 'user', ?)",
        (PRIVATE_SESSION,),
    )
    conn.commit()
    conn.close()

    # memory.db：A 的私有记忆（带哨兵）+ 建 skill_promotion 自愈表不缺
    conn = sqlite3.connect(memory)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS memories (id INTEGER PRIMARY KEY, "
        "agent_profile TEXT, content TEXT)"
    )
    conn.execute(
        "INSERT INTO memories(agent_profile, content) VALUES (?, ?)",
        (A, PRIVATE_MEM),
    )
    conn.commit()
    conn.close()

    # A / B 私有 L3（带哨兵）
    for pid, sentinel in ((A, PRIVATE_L3), (B, "PRIVATE-L3-SENTINEL-B")):
        d = home / "profiles" / pid / "skills" / f"private-{pid}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(
            f"---\nname: private-{pid}\ndescription: private\n---\n\n{sentinel}\n",
            encoding="utf-8",
        )

    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(memory))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow))
    monkeypatch.setenv(ri.ENV_DB_PATH, str(inbox))
    monkeypatch.setattr(lt, "RUNTIME_DB_PATH", str(runtime))
    return {
        "home": home, "runtime": str(runtime), "memory": str(memory),
        "flow": str(flow), "inbox": str(inbox), "l2": l2,
    }


def _seed_shared_skill(l2: Path, name: str, *, source_type: str = "generated",
                       usage: int = 0) -> None:
    d = l2 / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        "description: shared skill\n"
        "shepherd_category: capability\n"
        f"source_type: {source_type}\n"
        "---\n\n"
        f"# {name}\n",
        encoding="utf-8",
    )
    if usage:
        (d / ".usage.json").write_text(
            json.dumps({"load_count": usage}), encoding="utf-8"
        )


def _inbox_rows(db: str, profile: str) -> list[dict]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, profile_id, source, items_json, created_at "
            "FROM review_insight_inbox WHERE profile_id = ? ORDER BY id ASC",
            (profile,),
        ).fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _seed_inbox(db: str, profile: str, text: str) -> int:
    return ri.deliver(
        profile, [{"kind": "suggestion", "text": text}],
        source="personal-test", db_path=db,
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    lt._LAST_TICK_IN_PROCESS.clear()
    data = _setup(tmp_path, monkeypatch)
    yield data
    lt._LAST_TICK_IN_PROCESS.clear()


# ═══════════════════════════════════════════════════════
# 1. scope 解析 / 仅 controller 可执行
# ═══════════════════════════════════════════════════════


class TestScopeAuthorization:

    def test_scopes_personal_by_default_team_only_controller(self, env):
        assert lt.review_scopes_for(C) == ["personal", "team"]
        assert lt.review_scopes_for(A) == ["personal"]
        assert lt.review_scopes_for(B) == ["personal"]

    def test_scopes_personal_only_when_team_disabled(self, tmp_path, monkeypatch):
        _setup(tmp_path, monkeypatch, team_enabled=False)
        assert lt.review_scopes_for(C) == ["personal"]
        assert lt.review_scopes_for(A) == ["personal"]
        assert tr.available_review_scopes(C) == ["personal"]

    def test_unknown_scope_rejected(self):
        with pytest.raises(ValueError):
            tr.normalize_review_scope("instance")
        assert tr.normalize_review_scope("personal") == "personal"

    @pytest.mark.asyncio
    async def test_non_controller_fail_closed_and_leaves_trace(self, env):
        _seed_shared_skill(env["l2"], "shared-one", usage=2)
        with pytest.raises(tr.TeamScopeError) as exc:
            await tr.run_team_review(
                A, db_path=env["runtime"], memory_db_path=env["memory"],
                inbox_db_path=env["inbox"], l2_dir=str(env["l2"]),
            )
        assert exc.value.reason == tr.DENY_NOT_CONTROLLER
        # 拒痕落在调用者 profile 下
        denied = tr.list_team_scope_audits(profile_id=A, db_path=env["runtime"])
        assert len(denied) == 1
        assert denied[0]["outcome"] == "denied"
        assert denied[0]["reason"] == tr.DENY_NOT_CONTROLLER
        assert denied[0]["controller_profile"] == C
        # 没有任何团队复盘审计 / 投递
        assert tr.list_team_reviews(db_path=env["runtime"]) == []
        assert _inbox_rows(env["inbox"], C) == []
        assert _inbox_rows(env["inbox"], A) == []

    @pytest.mark.asyncio
    async def test_controller_not_configured_fail_closed_with_trace(self, tmp_path, monkeypatch):
        data = _setup(tmp_path, monkeypatch, team_enabled=True, controller="")
        with pytest.raises(tr.TeamScopeError) as exc:
            await tr.run_team_review(
                C, db_path=data["runtime"], memory_db_path=data["memory"],
                inbox_db_path=data["inbox"], l2_dir=str(data["l2"]),
            )
        assert exc.value.reason == tr.DENY_CONTROLLER_NOT_CONFIGURED
        denied = tr.list_team_scope_audits(profile_id=C, db_path=data["runtime"])
        assert denied and denied[0]["reason"] == tr.DENY_CONTROLLER_NOT_CONFIGURED

    @pytest.mark.asyncio
    async def test_disabled_team_scope_refuses_without_writes(self, tmp_path, monkeypatch):
        data = _setup(tmp_path, monkeypatch, team_enabled=False)
        with pytest.raises(tr.TeamScopeError) as exc:
            await tr.run_team_review(
                C, db_path=data["runtime"], memory_db_path=data["memory"],
                inbox_db_path=data["inbox"], l2_dir=str(data["l2"]),
            )
        assert exc.value.reason == tr.DENY_DISABLED
        assert tr.list_team_reviews(db_path=data["runtime"]) == []
        assert tr.list_team_scope_audits(db_path=data["runtime"]) == []


# ═══════════════════════════════════════════════════════
# 2. 团队复盘内容 / 投递边界 / 不读私有
# ═══════════════════════════════════════════════════════


class TestTeamReviewRun:

    @pytest.mark.asyncio
    async def test_controller_runs_delivers_only_own_inbox_and_audits(self, env):
        _seed_shared_skill(env["l2"], "shared-one", usage=3)
        _seed_shared_skill(env["l2"], "shared-two", source_type="imported")
        # 先给 A / B 收件箱各放一条私有结论，稍后验证它们完全不变
        _seed_inbox(env["inbox"], A, PRIVATE_INBOX)
        _seed_inbox(env["inbox"], B, "PRIVATE-INBOX-SENTINEL-B")
        a_before = _inbox_rows(env["inbox"], A)
        b_before = _inbox_rows(env["inbox"], B)
        a_l3_before = (env["home"] / "profiles" / A / "skills" / f"private-{A}" / "SKILL.md").read_bytes()

        now = datetime(2026, 12, 19, 10, 0, 0)
        out = await tr.run_team_review(
            C, now=now, db_path=env["runtime"], memory_db_path=env["memory"],
            inbox_db_path=env["inbox"], l2_dir=str(env["l2"]),
        )
        assert out["status"] == "ok"
        assert out["scope"] == "team"
        assert out["substantive"] is True
        assert out["delivered"] is True
        assert out["inventory"]["total"] == 2
        assert out["inventory"]["usage_total"] == 3

        # 投递：只有 controller 的收件箱多了一行
        c_rows = _inbox_rows(env["inbox"], C)
        assert len(c_rows) == 1
        items = json.loads(c_rows[0]["items_json"])
        assert all(item["kind"] == "suggestion" for item in items)
        assert any("共享" in item["text"] for item in items)
        assert _inbox_rows(env["inbox"], A) == a_before
        assert _inbox_rows(env["inbox"], B) == b_before

        # 审计：learning_events 的 team_review 行，区分 scope
        reviews = tr.list_team_reviews(db_path=env["runtime"])
        assert len(reviews) == 1
        row = reviews[0]
        assert row["profile_id"] == C
        assert row["summary"]["scope"] == "team"
        assert row["summary"]["controller"] == C
        assert row["summary"]["delivered"] is True
        assert row["summary"]["inbox_row"] == out["inbox_row"]
        assert row["summary"]["inventory"]["total"] == 2
        assert row["summary"]["inventory"]["source_counts"]["generated"] == 1
        assert any(f["kind"] == "shared_baseline" for f in row["summary"]["findings"])

        # 不读私有数据：审计 / 报告里不得出现任何私有哨兵
        blob = json.dumps(row, ensure_ascii=False) + out["report_text"] + json.dumps(items)
        for sentinel in (PRIVATE_MEM, PRIVATE_SESSION, PRIVATE_L3, PRIVATE_INBOX):
            assert sentinel not in blob
        # 私有 L3 文件未被修改
        assert (env["home"] / "profiles" / A / "skills" / f"private-{A}" / "SKILL.md").read_bytes() == a_l3_before

    @pytest.mark.asyncio
    async def test_same_day_duplicate_skips_cross_day_catches_up_once(self, env):
        _seed_shared_skill(env["l2"], "shared-one")
        day1 = datetime(2026, 12, 19, 10, 0, 0)
        out1 = await tr.run_team_review(
            C, now=day1, db_path=env["runtime"], memory_db_path=env["memory"],
            inbox_db_path=env["inbox"], l2_dir=str(env["l2"]),
        )
        assert out1["status"] == "ok"
        assert len(tr.list_team_reviews(db_path=env["runtime"])) == 1
        inbox_after_day1 = len(_inbox_rows(env["inbox"], C))

        # 同一自然日重复 tick ⇒ 不重复执行 / 不重复投递
        out_same = await tr.run_team_review(
            C, now=datetime(2026, 12, 19, 15, 0, 0), db_path=env["runtime"],
            memory_db_path=env["memory"], inbox_db_path=env["inbox"],
            l2_dir=str(env["l2"]),
        )
        assert out_same["status"] == "skipped"
        assert out_same["reason"] == "same-day"
        assert out_same["ran"] is False
        assert len(tr.list_team_reviews(db_path=env["runtime"])) == 1
        assert len(_inbox_rows(env["inbox"], C)) == inbox_after_day1

        # 跨日但未满最小间隔（22h < 24h）⇒ throttled
        out_early = await tr.run_team_review(
            C, now=datetime(2026, 12, 20, 8, 0, 0), db_path=env["runtime"],
            memory_db_path=env["memory"], inbox_db_path=env["inbox"],
            l2_dir=str(env["l2"]),
        )
        assert out_early["status"] == "skipped"
        assert out_early["reason"] == "throttled"

        # 跨日补一次：共享 L2 变更 ⇒ 有实质发现并投递
        _seed_shared_skill(env["l2"], "shared-two")
        out_day2 = await tr.run_team_review(
            C, now=datetime(2026, 12, 20, 10, 30, 0), db_path=env["runtime"],
            memory_db_path=env["memory"], inbox_db_path=env["inbox"],
            l2_dir=str(env["l2"]),
        )
        assert out_day2["status"] == "ok"
        assert out_day2["substantive"] is True
        assert out_day2["delivered"] is True
        assert len(tr.list_team_reviews(db_path=env["runtime"])) == 2
        assert any(f["kind"] == "shared_added" for f in out_day2["findings"])

        # 多日漏跑只补一次（不按天数补多轮）
        out_gap = await tr.run_team_review(
            C, now=datetime(2026, 12, 25, 9, 0, 0), db_path=env["runtime"],
            memory_db_path=env["memory"], inbox_db_path=env["inbox"],
            l2_dir=str(env["l2"]),
        )
        assert out_gap["status"] == "ok"
        assert len(tr.list_team_reviews(db_path=env["runtime"])) == 3

    @pytest.mark.asyncio
    async def test_no_findings_outputs_none_and_is_silent(self, env):
        # 空共享 L2、无待审批提名 ⇒ 无实质发现
        out = await tr.run_team_review(
            C, now=datetime(2026, 12, 19, 10, 0, 0), db_path=env["runtime"],
            memory_db_path=env["memory"], inbox_db_path=env["inbox"],
            l2_dir=str(env["l2"]),
        )
        assert out["status"] == "ok"
        assert out["substantive"] is False
        assert out["findings_summary"] == tr.NO_FINDINGS_TEXT
        assert tr.NO_FINDINGS_TEXT in out["report_text"]
        assert out["delivered"] is False
        assert _inbox_rows(env["inbox"], C) == []
        row = tr.list_team_reviews(db_path=env["runtime"])[0]
        assert row["summary"]["substantive"] is False
        assert row["summary"]["no_findings_text"] == tr.NO_FINDINGS_TEXT
        assert row["summary"]["delivered"] is False
        assert row["summary"]["findings"] == []

        # 次日仍无变化 ⇒ 依旧「无」且静默
        out2 = await tr.run_team_review(
            C, now=datetime(2026, 12, 20, 11, 0, 0), db_path=env["runtime"],
            memory_db_path=env["memory"], inbox_db_path=env["inbox"],
            l2_dir=str(env["l2"]),
        )
        assert out2["status"] == "ok"
        assert out2["substantive"] is False
        assert out2["delivered"] is False
        assert _inbox_rows(env["inbox"], C) == []

    @pytest.mark.asyncio
    async def test_pending_promotions_summary_in_team_report_no_auto_promote(self, env):
        # A 的 L3 技能 + 明确提名（证据 2 个独立 profile）→ 待审批
        skill_dir = env["home"] / "profiles" / A / "skills" / "demo-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: demo-skill\ndescription: d\n---\n\n# demo\n",
            encoding="utf-8",
        )
        ev = [
            {"profile": A, "recorded_at": "2026-12-19 09:00:00", "outcome": "success"},
            {"profile": B, "recorded_at": "2026-12-19 09:10:00", "outcome": "success"},
        ]
        nom = await sp.nominate_promotion("demo-skill", A, ev)
        assert nom.state == sp.STATE_PENDING_APPROVAL

        out = await tr.run_team_review(
            C, now=datetime(2026, 12, 19, 10, 0, 0), db_path=env["runtime"],
            memory_db_path=env["memory"], inbox_db_path=env["inbox"],
            l2_dir=str(env["l2"]),
        )
        assert out["substantive"] is True
        assert any(f["kind"] == "pending_promotions" for f in out["findings"])
        assert any("待审批晋升提名" in s and "demo-skill" in s for s in out["suggestions"])
        assert len(out["pending_promotions"]) == 1
        # 只摘要元数据（不含证据正文/笔记字段）
        assert "evidence" not in out["pending_promotions"][0]
        # 团队复盘**不会自动晋升**：L2 仍为空、请求仍待审批
        assert list(env["l2"].iterdir()) == []
        assert sp.get_promotion_request(nom.request_id)["state"] == sp.STATE_PENDING_APPROVAL


# ═══════════════════════════════════════════════════════
# 3. 旁路纪律 + 与个人复盘同轮执行
# ═══════════════════════════════════════════════════════


def _seed_due_review_clock(runtime: str, profile: str) -> None:
    """个人复盘到点（时钟在 8 小时前）+ 3 条新会话."""

    conn = sqlite3.connect(runtime)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS learning_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL, profile_id TEXT,
            summary_json TEXT,
            created_at TEXT DEFAULT (datetime('now','localtime'))
        )"""
    )
    old = (datetime.now() - timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO learning_events(event_type, profile_id, summary_json, created_at) "
        "VALUES (?, ?, '{}', ?)",
        (lt.REVIEW_CLOCK_EVENT, profile, old),
    )
    for i in range(3):
        sid = f"sess-{profile}-{i}"
        conn.execute(
            "INSERT INTO sessions(id, profile_id, created_at, root_session_id) "
            "VALUES (?, ?, ?, ?)",
            (sid, profile, (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"), sid),
        )
    conn.commit()
    conn.close()


async def _drive_one_cycle(adapter, *, skills_dir: str, profile_id: str) -> None:
    task = asyncio.create_task(
        lt.run_learning_loop(
            adapter=adapter,
            chat_id="chat-placeholder",
            backend=MagicMock(spec=[]),
            skills_dir=skills_dir,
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


class TestTeamStepBypass:

    @pytest.mark.asyncio
    async def test_team_step_failure_does_not_break_personal_review(self, env, monkeypatch):
        _seed_due_review_clock(env["runtime"], C)
        report = ReflectionReport(
            profile_id=C,
            session_patterns=SessionPattern(total_sessions=3, avg_turns=1.0),
            skill_evaluations=[], contradictions_detected=1, stale_items=0,
            suggestions=[],
        )

        class _Curator:
            def __init__(self, **kw):
                pass

            async def reflect(self, **kw):
                return report

        monkeypatch.setattr(
            "shepherd.learning.curator_reflector.CuratorReflector", _Curator
        )

        async def _boom(*a, **kw):
            raise RuntimeError("team review exploded")

        monkeypatch.setattr(tr, "run_team_review", _boom)

        adapter = MagicMock()
        adapter.send_message = AsyncMock()
        await _drive_one_cycle(
            adapter,
            skills_dir=str(env["home"] / "profiles" / C / "skills"),
            profile_id=C,
        )
        # 个人复盘主链路照常完成并发消息
        assert adapter.send_message.await_count == 1
        assert "记忆矛盾" in adapter.send_message.await_args.args[1]

    @pytest.mark.asyncio
    async def test_controller_personal_tick_also_runs_team_step(self, env, monkeypatch):
        _seed_shared_skill(env["l2"], "shared-one")
        _seed_due_review_clock(env["runtime"], C)
        report = ReflectionReport(
            profile_id=C,
            session_patterns=SessionPattern(total_sessions=3, avg_turns=1.0),
            skill_evaluations=[], contradictions_detected=1, stale_items=0,
            suggestions=[],
        )

        class _Curator:
            def __init__(self, **kw):
                pass

            async def reflect(self, **kw):
                return report

        monkeypatch.setattr(
            "shepherd.learning.curator_reflector.CuratorReflector", _Curator
        )
        adapter = MagicMock()
        adapter.send_message = AsyncMock()
        await _drive_one_cycle(
            adapter,
            skills_dir=str(env["home"] / "profiles" / C / "skills"),
            profile_id=C,
        )
        # 同一 tick 内：个人复盘之后执行 team 步骤 → 团队审计 + controller 收件箱
        reviews = tr.list_team_reviews(db_path=env["runtime"])
        assert len(reviews) == 1
        assert reviews[0]["profile_id"] == C
        assert len(_inbox_rows(env["inbox"], C)) >= 1

    @pytest.mark.asyncio
    async def test_non_controller_tick_does_not_run_team_step(self, env, monkeypatch):
        _seed_due_review_clock(env["runtime"], A)
        report = ReflectionReport(
            profile_id=A,
            session_patterns=SessionPattern(total_sessions=3, avg_turns=1.0),
            skill_evaluations=[], contradictions_detected=0, stale_items=0,
            suggestions=[],
        )

        class _Curator:
            def __init__(self, **kw):
                pass

            async def reflect(self, **kw):
                return report

        monkeypatch.setattr(
            "shepherd.learning.curator_reflector.CuratorReflector", _Curator
        )
        adapter = MagicMock()
        adapter.send_message = AsyncMock()
        await _drive_one_cycle(
            adapter,
            skills_dir=str(env["home"] / "profiles" / A / "skills"),
            profile_id=A,
        )
        assert tr.list_team_reviews(db_path=env["runtime"]) == []
        assert tr.list_team_scope_audits(db_path=env["runtime"]) == []

    @pytest.mark.asyncio
    async def test_personal_scope_entry_is_unchanged_passthrough(self, env):
        out = await lt.run_review_scope("personal", C)
        assert out["scope"] == "personal"
        assert out["status"] == "personal-path"
        assert out["ran"] is False
