"""学习复盘 profile 隔离与写路径止血 · Profile isolation for the learning review.

双 profile（A/B）夹具锁死 issue #89 的四条边界：

1. **读路径**严格限本 profile：会话计数 / 复盘会话窗口 / 记忆矛盾计数只统计
   本 profile 的行；未传 profile ⇒ fail closed（0 / 空），不返回全员聚合。
2. **写路径**强制带 profile 范围：``_mark_stale`` 只归档本 profile 的过时记忆；
   A 的复盘不能改 B 的记忆；缺失归属的旧数据不归任何个人复盘自动清理。
3. **跨 profile 清理**必须有显式授权（platform-admin）+ 逐 profile 审计痕；
   没有授权 ⇒ ``ProfileScopeError``（拒绝、不修改），不是静默跳过。
4. **实例级指标**不作个人复盘判断依据：个人复盘只看本 profile 私有 L3 目录，
   共享 L2/L1 技能与实例级使用量不进入 A 的复盘报告 / 判定。

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta

import pytest

from shepherd.gateway import learning_task as lt
from shepherd.gateway import review_insight_inbox as inbox
from shepherd.learning import curator_reflector as cr
from shepherd.learning.curator_reflector import (
    REVIEW_SCOPE_PERSONAL,
    CuratorReflector,
    SessionPattern,
    SkillEvaluation,
    archive_legacy_unattributed_memories,
    archive_stale_memories_cross_profile,
)
from shepherd.learning.profile_scope import (
    ACTION_ARCHIVE_LEGACY,
    ACTION_ARCHIVE_STALE,
    OUTCOME_APPLIED,
    OUTCOME_AUTHORIZED,
    OUTCOME_DENIED,
    PROFILE_SCOPE_AUDIT_EVENT,
    ProfileScopeError,
    list_scope_audits,
)
from shepherd.learning.skill_candidates import (
    SkillCandidateDraft,
    SkillCandidateQueue,
    session_digest,
)
from shepherd.memory_backend import ImprintBackend, MemoryRecord

A = "agent-a"
B = "agent-b"


# ═══════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _make_runtime_db(path: str) -> str:
    """最小 runtime.db（sessions / messages / learning_events），形状与生产同构."""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id                TEXT PRIMARY KEY,
            profile_id        TEXT,
            created_at        TEXT,
            root_session_id   TEXT,
            parent_session_id TEXT,
            end_reason        TEXT
        );
        CREATE TABLE messages (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id  TEXT,
            role        TEXT,
            content     TEXT,
            created_at  TEXT DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE learning_events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type    TEXT NOT NULL,
            profile_id    TEXT,
            summary_json  TEXT,
            created_at    TEXT DEFAULT (datetime('now', 'localtime'))
        );
        """
    )
    conn.commit()
    conn.close()
    return path


def _add_session(
    path: str,
    sid: str,
    *,
    profile_id,
    created_at: datetime,
    user_turns: int = 0,
) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO sessions(id, profile_id, created_at, root_session_id) "
        "VALUES (?, ?, ?, ?)",
        (sid, profile_id, _fmt(created_at), sid),
    )
    for i in range(user_turns):
        conn.execute(
            "INSERT INTO messages(session_id, role, content) VALUES (?, 'user', ?)",
            (sid, f"第 {i + 1} 轮"),
        )
    conn.commit()
    conn.close()


def _seed_watermark(path: str, profile_id: str, when: datetime) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO learning_events(event_type, profile_id, summary_json, created_at) "
        "VALUES (?, ?, '', ?)",
        (lt.REVIEW_CLOCK_EVENT, profile_id, _fmt(when)),
    )
    conn.commit()
    conn.close()


@pytest.fixture
def runtime_db(tmp_path, monkeypatch):
    path = _make_runtime_db(str(tmp_path / "runtime.db"))
    monkeypatch.setattr(lt, "RUNTIME_DB_PATH", path)
    lt._LAST_TICK_IN_PROCESS.clear()
    yield path
    lt._LAST_TICK_IN_PROCESS.clear()


@pytest.fixture
def backend(tmp_path):
    return ImprintBackend(str(tmp_path / "memory.db"))


def _memory(
    backend: ImprintBackend,
    *,
    profile: str,
    old: bool = True,
    contradiction: bool = False,
    predicate: str = "",
    obj: str = "v",
) -> int:
    now = datetime.now()
    rec = MemoryRecord(
        scope="agent",
        user_id=None,
        agent_profile=profile,
        category="fact",
        predicate=predicate or f"pred-{profile}-{obj}",
        object=obj,
        confidence=0.8,
        source="stated",
        contradiction_flag=contradiction,
        last_accessed=(now - timedelta(days=120 if old else 1)).isoformat(),
        tier="long_term",
    )
    return asyncio.run(backend.store(rec))


def _status(backend: ImprintBackend, mem_id: int) -> str:
    with backend._connect() as conn:
        row = conn.execute(
            "SELECT status FROM memories WHERE id = ?", (mem_id,)
        ).fetchone()
    return row[0]


def _profile_home(tmp_path, monkeypatch, roles: dict[str, str]):
    """造 $SHEPHERD_HOME/profiles/<id>/profile.yaml（role 声明）."""
    home = tmp_path / "shepherd-home"
    for pid, role in roles.items():
        pdir = home / "profiles" / pid
        pdir.mkdir(parents=True)
        (pdir / "profile.yaml").write_text(f"role: {role}\n", encoding="utf-8")
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
    return home


# ═══════════════════════════════════════════════════════
# ① 读路径：会话计数 / 窗口限本 profile
# ═══════════════════════════════════════════════════════


class TestSessionReadScope:
    def test_session_count_is_per_profile(self, runtime_db):
        """A 的复盘只数 A 的会话；B 的会话不进 A 的计数（也不进 A 的报告）."""
        now = datetime.now()
        _seed_watermark(runtime_db, A, now - timedelta(hours=6))
        _seed_watermark(runtime_db, B, now - timedelta(hours=6))
        _add_session(runtime_db, "a-1", profile_id=A, created_at=now)
        _add_session(runtime_db, "a-2", profile_id=A, created_at=now)
        for i in range(3):
            _add_session(runtime_db, f"b-{i}", profile_id=B, created_at=now)

        assert lt._count_new_sessions(A) == 2
        assert lt._count_new_sessions(B) == 3

    def test_unattributed_sessions_are_not_counted(self, runtime_db):
        """缺失归属（空串 / NULL）的旧会话不归任何个人复盘."""
        now = datetime.now()
        _seed_watermark(runtime_db, A, now - timedelta(hours=6))
        _add_session(runtime_db, "legacy-empty", profile_id="", created_at=now)
        _add_session(runtime_db, "legacy-null", profile_id=None, created_at=now)
        _add_session(runtime_db, "a-1", profile_id=A, created_at=now)

        assert lt._count_new_sessions(A) == 1

    def test_empty_profile_is_fail_closed(self, runtime_db):
        """未传 profile ⇒ 0 / None，不回退到全员聚合，也不匹配缺失归属行."""
        now = datetime.now()
        _seed_watermark(runtime_db, "", now - timedelta(hours=6))
        _add_session(runtime_db, "legacy", profile_id="", created_at=now)
        _add_session(runtime_db, "a-1", profile_id=A, created_at=now)

        assert lt.review_watermark_at("") is None
        assert lt.load_last_review_at("") is None
        assert lt._count_new_sessions("") == 0
        assert lt.record_review_tick("") is None

        conn = sqlite3.connect(runtime_db)
        rows = conn.execute(
            "SELECT COUNT(*) FROM learning_events WHERE profile_id = ''"
        ).fetchone()[0]
        conn.close()
        assert rows == 1, "空 profile 不得新增时钟行"

    def test_curator_session_window_is_per_profile(self, tmp_path):
        """复盘报告的会话数 / 平均轮次都只统计本 profile 的会话."""
        db = _make_runtime_db(str(tmp_path / "runtime.db"))
        now = datetime.now()
        _add_session(db, "a-1", profile_id=A, created_at=now, user_turns=2)
        _add_session(db, "a-2", profile_id=A, created_at=now, user_turns=4)
        _add_session(db, "b-1", profile_id=B, created_at=now, user_turns=10)

        reflector = CuratorReflector(
            backend=None,  # 本用例只读会话窗口，不碰记忆
            skills_dir="",
            profile_id=A,
            runtime_db_path=db,
            window_since=now - timedelta(hours=1),
        )
        pattern = asyncio.run(reflector._analyze_sessions())
        assert pattern.total_sessions == 2
        assert pattern.avg_turns == pytest.approx(3.0), "B 的 10 轮不得混入 A 的平均"

    def test_curator_session_window_fail_closed_on_empty_profile(self, tmp_path):
        db = _make_runtime_db(str(tmp_path / "runtime.db"))
        now = datetime.now()
        _add_session(db, "a-1", profile_id=A, created_at=now, user_turns=2)
        reflector = CuratorReflector(
            backend=None,
            skills_dir="",
            profile_id="",
            runtime_db_path=db,
            window_since=now - timedelta(hours=1),
        )
        pattern = asyncio.run(reflector._analyze_sessions())
        assert pattern.total_sessions == 0


# ═══════════════════════════════════════════════════════
# ② 写路径：A 的复盘不能改 B 的记忆
# ═══════════════════════════════════════════════════════


class TestMemoryWriteScope:
    def test_mark_stale_only_archives_own_profile(self, backend, tmp_path):
        """A 触发 ``_mark_stale``：只归档 A 的旧记忆；B 与缺失归属旧数据不变."""
        a_old = _memory(backend, profile=A, old=True, obj="a-old")
        a_recent = _memory(backend, profile=A, old=False, obj="a-recent")
        b_old = _memory(backend, profile=B, old=True, obj="b-old")
        legacy_old = _memory(backend, profile="", old=True, obj="legacy-old")

        reflector = CuratorReflector(backend, str(tmp_path), A)
        archived = asyncio.run(reflector._mark_stale())

        assert archived == 1
        assert _status(backend, a_old) == "archived"
        assert _status(backend, a_recent) == "active"
        assert _status(backend, b_old) == "active", "A 的复盘不得归档 B 的记忆"
        assert _status(backend, legacy_old) == "active", "缺失归属旧数据不归个人复盘清理"

    def test_mark_stale_is_fail_closed_on_empty_profile(self, backend, tmp_path):
        """profile_id 为空 ⇒ 拒绝写（不归档任何行，含缺失归属旧数据）."""
        a_old = _memory(backend, profile=A, old=True, obj="a-old")
        legacy_old = _memory(backend, profile="", old=True, obj="legacy-old")

        reflector = CuratorReflector(backend, str(tmp_path), "")
        assert asyncio.run(reflector._mark_stale()) == 0
        assert _status(backend, a_old) == "active"
        assert _status(backend, legacy_old) == "active"

    def test_count_contradictions_only_own_profile(self, backend, tmp_path):
        a_c = _memory(backend, profile=A, contradiction=True, obj="a-c")
        _memory(backend, profile=B, contradiction=True, obj="b-c")
        _memory(backend, profile="", contradiction=True, obj="legacy-c")

        reflector = CuratorReflector(backend, str(tmp_path), A)
        assert asyncio.run(reflector._count_contradictions()) == 1
        assert a_c > 0

        empty = CuratorReflector(backend, str(tmp_path), "")
        assert asyncio.run(empty._count_contradictions()) == 0


# ═══════════════════════════════════════════════════════
# ③ 跨 profile 清理：显式授权 + 逐 profile 审计
# ═══════════════════════════════════════════════════════


class TestCrossProfileAuthorization:
    def test_unauthorized_cross_profile_archive_is_refused_and_audited(
        self, backend, runtime_db
    ):
        """无授权（actor 非 platform-admin）⇒ 拒绝、不修改、留拒绝痕."""
        b_old = _memory(backend, profile=B, old=True, obj="b-old")

        with pytest.raises(ProfileScopeError):
            archive_stale_memories_cross_profile(
                backend,
                profiles=[B],
                actor=A,
                archive_days=60,
                runtime_db_path=runtime_db,
            )

        assert _status(backend, b_old) == "active", "未授权不得修改任何记忆"
        audits = list_scope_audits(B, db_path=runtime_db)
        assert len(audits) == 1
        assert audits[0]["actor"] == A
        assert audits[0]["action"] == ACTION_ARCHIVE_STALE
        assert audits[0]["outcome"] == OUTCOME_DENIED
        assert audits[0]["target_profile"] == B

    def test_cross_profile_requires_explicit_non_empty_targets(
        self, backend, runtime_db, tmp_path, monkeypatch
    ):
        """即使是 platform-admin，也要逐个显式给出目标（空目标 = 拒绝）."""
        _profile_home(tmp_path, monkeypatch, {"admin": "platform-admin"})
        b_old = _memory(backend, profile=B, old=True, obj="b-old")

        for bad_targets in ([], [""]):
            with pytest.raises(ProfileScopeError):
                archive_stale_memories_cross_profile(
                    backend,
                    profiles=bad_targets,
                    actor="admin",
                    runtime_db_path=runtime_db,
                )
        assert _status(backend, b_old) == "active"

    def test_authorized_cross_profile_archive_hits_only_named_profile(
        self, backend, runtime_db, tmp_path, monkeypatch
    ):
        """显式授权路径：只对被点名的 profile 生效，逐 profile 有审计."""
        _profile_home(tmp_path, monkeypatch, {"admin": "platform-admin"})
        a_old = _memory(backend, profile=A, old=True, obj="a-old")
        b_old = _memory(backend, profile=B, old=True, obj="b-old")

        result = archive_stale_memories_cross_profile(
            backend,
            profiles=[B],
            actor="admin",
            archive_days=60,
            runtime_db_path=runtime_db,
        )

        assert result == {B: 1}
        assert _status(backend, b_old) == "archived"
        assert _status(backend, a_old) == "active", "未点名的 profile 不受影响"

        audits = list_scope_audits(B, db_path=runtime_db)
        outcomes = [a["outcome"] for a in audits]
        assert outcomes == [OUTCOME_AUTHORIZED, OUTCOME_APPLIED]
        assert audits[1]["affected"] == 1
        assert list_scope_audits(A, db_path=runtime_db) == []

    def test_legacy_unattributed_requires_owner_and_audits(self, backend, runtime_db):
        """缺失归属旧数据：个人复盘不碰；需 owner 显式处理（未授权拒绝）."""
        legacy_old = _memory(backend, profile="", old=True, obj="legacy-old")
        a_old = _memory(backend, profile=A, old=True, obj="a-old")

        with pytest.raises(ProfileScopeError):
            archive_legacy_unattributed_memories(
                backend, actor=A, runtime_db_path=runtime_db
            )
        assert _status(backend, legacy_old) == "active"
        assert _status(backend, a_old) == "active"

        audits = list_scope_audits("", db_path=runtime_db)
        assert audits and audits[-1]["outcome"] == OUTCOME_DENIED
        assert audits[-1]["action"] == ACTION_ARCHIVE_LEGACY

    def test_legacy_unattributed_authorized_archives_only_legacy(
        self, backend, runtime_db, tmp_path, monkeypatch
    ):
        _profile_home(tmp_path, monkeypatch, {"admin": "platform-admin"})
        legacy_old = _memory(backend, profile="", old=True, obj="legacy-old")
        a_old = _memory(backend, profile=A, old=True, obj="a-old")

        affected = archive_legacy_unattributed_memories(
            backend, actor="admin", runtime_db_path=runtime_db
        )
        assert affected == 1
        assert _status(backend, legacy_old) == "archived"
        assert _status(backend, a_old) == "active"

        audits = list_scope_audits("", db_path=runtime_db)
        assert [a["outcome"] for a in audits] == [OUTCOME_AUTHORIZED, OUTCOME_APPLIED]


# ═══════════════════════════════════════════════════════
# ④ 技能候选队列：读/写都必须显式 profile 范围
# ═══════════════════════════════════════════════════════


class TestSkillCandidateScope:
    def _queue(self, tmp_path):
        return SkillCandidateQueue(tmp_path / "mem.db", min_sessions=1)

    def test_reads_require_explicit_profile(self, tmp_path):
        """未传 profile ⇒ 空 / 全 0（不得默认返回全员聚合）."""
        q = self._queue(tmp_path)
        draft = [SkillCandidateDraft("p", "t", "g", 0.9)]
        q.record(draft, digest=session_digest("s1", A), profile_id=A, user_id="u1")
        q.record(draft, digest=session_digest("s2", B), profile_id=B, user_id="u1")

        assert q.pending() == []
        assert q.aggregate() == []
        assert q.stats() == {"pending": 0, "eligible": 0, "min_sessions": 1}

        assert [r.profile_id for r in q.pending(profile_id=A)] == [A]
        assert [r.profile_id for r in q.aggregate(profile_id=B)] == [B]
        assert q.stats(profile_id=A)["pending"] == 1
        assert q.stats(profile_id=B)["pending"] == 1

    def test_writes_require_profile_and_mark_status_scoped(self, tmp_path):
        """空 profile 的写入 / 状态变更被拒绝；状态变更只影响本 profile."""
        q = self._queue(tmp_path)
        draft = [SkillCandidateDraft("p", "t", "g", 0.9)]

        assert q.record(draft, digest=session_digest("s1"), profile_id="") == 0
        assert q.record(draft, digest=session_digest("s1", A), profile_id=A, user_id="u1") == 1
        assert q.record(draft, digest=session_digest("s2", B), profile_id=B, user_id="u1") == 1

        assert q.mark_status("p", "promoted", profile_id="", user_id="u1") == 0
        assert len(q.pending(profile_id=A)) == 1
        assert len(q.pending(profile_id=B)) == 1

        assert q.mark_status("p", "promoted", profile_id=A, user_id="u1") == 1
        assert q.pending(profile_id=A) == []
        assert len(q.pending(profile_id=B)) == 1, "B 的候选不受 A 影响"

    def test_legacy_unattributed_rows_are_invisible_to_every_profile(self, tmp_path):
        """缺失归属（profile_id=''）的旧候选：任何个人 profile 都读不到、改不了."""
        q = self._queue(tmp_path)
        assert q.pending(profile_id=A) == []  # 触发建表（幂等）
        conn = sqlite3.connect(tmp_path / "mem.db")
        conn.execute(
            "INSERT INTO skill_candidates(profile_id, user_id, pattern, session_count,"
            " status, created_at, updated_at) VALUES ('', 'u1', 'legacy', 5,"
            " 'pending', '', '')"
        )
        conn.commit()
        conn.close()

        assert q.pending(profile_id=A) == []
        assert q.aggregate(profile_id=A) == []
        assert q.mark_status("legacy", "promoted", profile_id=A, user_id="u1") == 0
        assert q.mark_status("legacy", "promoted", profile_id="", user_id="u1") == 0


# ═══════════════════════════════════════════════════════
# ⑤ 个人复盘：实例级技能指标不进入报告 / 不作判定依据
# ═══════════════════════════════════════════════════════


def _make_skill(root, name: str, source_type: str = "generated") -> str:
    d = os.path.join(str(root), name)
    os.makedirs(d, exist_ok=True)
    md = os.path.join(d, "SKILL.md")
    with open(md, "w", encoding="utf-8") as f:
        f.write(
            f"---\nname: {name}\ndescription: \"{name}\"\n"
            f"metadata:\n  shepherd_category: capability\n"
            f"  source_type: {source_type}\n---\n# {name}\n"
        )
    return md


def _audit_db(path: str, rows: list) -> str:
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE tool_audit (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               session_id TEXT NOT NULL DEFAULT '',
               tool_name TEXT NOT NULL,
               params_json TEXT NOT NULL DEFAULT '{}',
               created_at REAL NOT NULL)"""
    )
    conn.executemany(
        "INSERT INTO tool_audit(tool_name, params_json, created_at) VALUES (?,?,?)", rows
    )
    conn.commit()
    conn.close()
    return path


class TestPersonalReviewSkillScope:
    def test_shared_skills_and_instance_metrics_stay_out_of_personal_report(
        self, backend, tmp_path
    ):
        """A 的个人复盘：只评估 A 私有 L3 目录；共享 L2 技能不进报告；
        实例级使用量不作「闲置」判定依据."""
        l3 = tmp_path / "profiles" / A / "skills"
        shared = tmp_path / "skills-shared"
        l3.mkdir(parents=True)
        shared.mkdir()
        private_md = _make_skill(l3, "private-old")
        _make_skill(shared, "shared-old")
        old_ts = (datetime.now() - timedelta(days=45)).timestamp()
        os.utime(private_md, (old_ts, old_ts))

        audit = _audit_db(
            str(tmp_path / "audit.db"),
            [
                ("skill_view", '{"name": "private-old"}',
                 (datetime.now() - timedelta(days=45)).timestamp()),
                ("skill_view", '{"name": "shared-old"}',
                 (datetime.now() - timedelta(days=1)).timestamp()),
            ],
        )
        usage = tmp_path / "usage.json"
        usage.write_text("{}", encoding="utf-8")

        reflector = CuratorReflector(
            backend,
            [str(l3), str(shared)],
            A,
            audit_db_path=audit,
            usage_json_path=str(usage),
            idle_days=30,
            review_scope=REVIEW_SCOPE_PERSONAL,
            profile_skills_dir=str(l3),
        )
        evals = asyncio.run(reflector._evaluate_skills())

        names = [e.skill_name for e in evals]
        assert names == ["private-old"], "共享 L2/L1 技能不进个人复盘报告"
        assert "shared-old" not in names

        ev = evals[0]
        assert ev.recommendation == "keep", "实例级指标不得作为个人复盘判定依据（即使像闲置）"
        assert ev.evidence_scope == "instance"
        assert "instance" in ev.notes.lower()

        report = cr.ReflectionReport(
            profile_id=A, review_scope=REVIEW_SCOPE_PERSONAL, skill_evaluations=evals
        )
        suggestions = asyncio.run(reflector._generate_suggestions(report))
        assert not any("闲置技能" in s for s in suggestions)

    def test_personal_scope_report_marks_scope_and_rejects_unknown(self, backend, tmp_path):
        r = CuratorReflector(
            backend, str(tmp_path), A, review_scope=REVIEW_SCOPE_PERSONAL
        )
        assert r.review_scope == REVIEW_SCOPE_PERSONAL

        with pytest.raises(ValueError):
            CuratorReflector(backend, str(tmp_path), A, review_scope="team")

    def test_instance_scope_behavior_unchanged(self, backend, tmp_path):
        """单 profile / 既有直接调用方（缺省 instance 口径）判定不变 —— 无回归."""
        skills = tmp_path / "skills"
        skills.mkdir()
        old_md = _make_skill(skills, "old-skill")
        old_ts = (datetime.now() - timedelta(days=45)).timestamp()
        os.utime(old_md, (old_ts, old_ts))
        audit = _audit_db(str(tmp_path / "audit.db"), [])
        usage = tmp_path / "usage.json"
        usage.write_text("{}", encoding="utf-8")

        r = CuratorReflector(
            backend,
            str(skills),
            A,
            audit_db_path=audit,
            usage_json_path=str(usage),
            idle_days=30,
        )
        evals = asyncio.run(r._evaluate_skills())
        assert evals[0].recommendation == "idle"


# ═══════════════════════════════════════════════════════
# ⑥ 结论收件箱：只读写本 profile
# ═══════════════════════════════════════════════════════


class TestInboxScope:
    def test_inbox_is_profile_scoped(self, tmp_path):
        db = str(tmp_path / "runtime.db")
        assert inbox.deliver("", [{"kind": "suggestion", "text": "x"}], db_path=db) == 0
        row = inbox.deliver(
            A, [{"kind": "suggestion", "text": "整理技能清单"}], db_path=db
        )
        assert row > 0

        assert inbox.take_pending(B, db_path=db)["items"] == []
        got = inbox.take_pending(A, db_path=db)
        assert [i["text"] for i in got["items"]] == ["整理技能清单"]


# ═══════════════════════════════════════════════════════
# ⑦ 反证：还原 profile 谓词必须红
# ═══════════════════════════════════════════════════════


class TestCounterProof:
    def test_profile_predicate_is_what_keeps_b_untouched(self, backend, tmp_path):
        """反证用：把 ``_mark_stale`` 改写前的 SQL 拿出来看 —— 它没有 profile 谓词.

        这一条锁住「归档 B 的只有缺谓词的旧实现」：用旧 SQL（无 agent_profile）
        手跑一遍，B 的旧记忆真的会被归档 ⇒ 证明 #89 的写路径泄漏是真实存在的。
        """
        a_old = _memory(backend, profile=A, old=True, obj="a-old")
        b_old = _memory(backend, profile=B, old=True, obj="b-old")
        cutoff = (datetime.now() - timedelta(days=60)).isoformat()
        with backend._connect() as conn:
            leaked = conn.execute(
                "UPDATE memories SET status = 'archived' "
                "WHERE status = 'active' AND last_accessed < ?",
                (cutoff,),
            ).rowcount
        assert leaked == 2
        assert _status(backend, a_old) == "archived"
        assert _status(backend, b_old) == "archived"

        # 新实现（带 profile 谓词）在同样数据上只归档本 profile 的行
        c_old = _memory(backend, profile=A, old=True, obj="c-old")
        d_old = _memory(backend, profile=B, old=True, obj="d-old")
        reflector = CuratorReflector(backend, str(tmp_path), A)
        assert asyncio.run(reflector._mark_stale()) == 1
        assert _status(backend, c_old) == "archived"
        assert _status(backend, d_old) == "active"
