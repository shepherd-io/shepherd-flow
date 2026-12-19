"""技能候选消费闭环 · Candidate → personal L3 promotion (#105 / L1).

双 profile（A/B）夹具锁死验收边界：

- A 的达标候选只在 A 的私有 L3 生成 ``SKILL.md``（``source_type=generated``、原子写），
  候选变 ``promoted``、生成版本可追溯；B 的技能目录 / 候选 / 版本记录完全不变；
- 未达门槛（session_count < min_sessions）与单次会话不生成；重复 tick 幂等；
- 生成失败 / LLM 异常保持 ``pending``、不留半截文件；复盘主链路不受影响；
- 同名活跃技能（本层 / L2）⇒ 跳过并记录，不覆盖；
- 空 profile 的读/写/校准 fail closed；不能写 L2 / 共享 / 别的 profile 目录；
- 复盘链路（``run_learning_loop``）真正消费候选，报告/收件箱体现生成/跳过/失败。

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
from shepherd.learning import curator_reflector as cr
from shepherd.learning.curator_reflector import ReflectionReport, SessionPattern
from shepherd.learning.profile_scope import ProfileScopeError
from shepherd.learning.skill_candidates import (
    SkillCandidateDraft,
    SkillCandidateQueue,
    session_digest,
)
from shepherd.learning.skill_promoter import (
    OUTCOME_FAILED,
    REASON_ACTIVE_SKILL_EXISTS,
    REASON_ALREADY_GENERATED,
    SkillPromoter,
)
from shepherd.learning.skill_revisions import (
    list_promotion_attempts,
    list_revisions,
)

A = "agent-a"
B = "agent-b"
PATTERN_A = "verify-before-commit"
PATTERN_B = "batch-testing"


# ═══════════════════════════════════════════════════════
# Fixtures / helpers
# ═══════════════════════════════════════════════════════


def _setup_home(tmp_path, monkeypatch) -> Path:
    """Isolated SHEPHERD_HOME with two profiles (A/B) each owning a private L3."""
    home = tmp_path / "home"
    for pid in (A, B):
        (home / "profiles" / pid / "skills").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
    return home


def _l3(home: Path, profile_id: str) -> Path:
    return home / "profiles" / profile_id / "skills"


def _seed_candidate(
    queue: SkillCandidateQueue,
    *,
    profile_id: str,
    pattern: str,
    sessions: int = 3,
    user_id: str = "u1",
    title: str = "提交前先验证",
    trigger: str = "改完代码要提交时",
    confidence: float = 0.9,
) -> None:
    drafts = [SkillCandidateDraft(pattern, title, trigger, confidence)]
    for i in range(sessions):
        queue.record(
            drafts,
            digest=session_digest(f"s-{pattern}-{i}", profile_id),
            profile_id=profile_id,
            user_id=user_id,
        )


def _read_frontmatter(skill_md: Path) -> dict:
    text = skill_md.read_text(encoding="utf-8")
    assert text.startswith("---"), text[:80]
    block = text.split("---", 2)[1]
    return yaml.safe_load(block) or {}


def _snapshot(root: Path) -> list[str]:
    """技能目录快照（相对路径，排序）—— 用于「B 完全不变」断言."""
    if not root.exists():
        return []
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = _setup_home(tmp_path, monkeypatch)
    mem_db = str(tmp_path / "memory.db")
    return {"home": home, "db": mem_db}


# ═══════════════════════════════════════════════════════
# ① A 达标生成 / B 完全隔离 / 跨 profile fail closed
# ═══════════════════════════════════════════════════════


class TestPromotionIsolation:

    @pytest.mark.asyncio
    async def test_eligible_candidate_generates_only_in_own_profile_l3(self, env):
        queue = SkillCandidateQueue(env["db"], min_sessions=3)
        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3)
        _seed_candidate(queue, profile_id=B, pattern=PATTERN_B, sessions=3)

        promoter_a = SkillPromoter(
            profile_id=A,
            db_path=env["db"],
            profile_skills_dir=str(_l3(env["home"], A)),
        )
        report = await promoter_a.promote_pending(review_run="review:1")

        assert [o.skill_name for o in report.generated] == [PATTERN_A]
        assert report.counts == {"generated": 1, "skipped": 0, "failed": 0}

        skill_md = _l3(env["home"], A) / PATTERN_A / "SKILL.md"
        assert skill_md.is_file(), "A 的 L3 应生成 SKILL.md"
        fm = _read_frontmatter(skill_md)
        assert fm["name"] == PATTERN_A
        assert fm["metadata"]["source_type"] == "generated"
        assert fm["metadata"]["source_pattern"] == PATTERN_A
        assert fm["metadata"]["evidence_digest"]
        assert fm["metadata"]["evidence_sessions"] == 3

        # 生成物通过既有技能契约校验并可被装载器发现（不绕过既有技能格式）
        from shepherd.skills.contract_validator import ContractValidator
        from shepherd.skills.loader import SkillLoader

        issues = ContractValidator(contract_mode="strict").validate_one(skill_md)
        assert [i for i in issues if i.level == "error"] == [], issues
        loader = SkillLoader(skills_dir=str(_l3(env["home"], A)))
        assert PATTERN_A in {s.name for s in loader.discover()}

        # 候选状态可追溯：A 置 promoted 并离开 pending / aggregate
        assert queue.pending(profile_id=A) == []
        assert queue.aggregate(profile_id=A) == []

        # 版本记录 + 消费台账（来源候选 / 证据 digest / 产物摘要）
        revisions = list_revisions(A, PATTERN_A, db_path=env["db"])
        assert [r["action"] for r in revisions] == ["generate"]
        assert revisions[0]["candidate_pattern"] == PATTERN_A
        assert revisions[0]["evidence_digest"]
        assert revisions[0]["after_digest"]
        assert revisions[0]["review_run"] == "review:1"
        assert revisions[0]["content_snapshot"].strip()
        attempts = list_promotion_attempts(A, PATTERN_A, db_path=env["db"])
        assert [a["status"] for a in attempts] == ["generated"]
        assert attempts[0]["revision_id"] == revisions[0]["id"]

        # 🔴 B 完全隔离：技能目录 / 候选 / 版本记录 / 台账全都不变
        assert _snapshot(_l3(env["home"], B)) == []
        assert [r.pattern for r in queue.pending(profile_id=B)] == [PATTERN_B]
        assert list_revisions(B, PATTERN_B, db_path=env["db"]) == []
        assert list_promotion_attempts(B, db_path=env["db"]) == []

    @pytest.mark.asyncio
    async def test_b_cannot_consume_a_candidates_by_profile_id(self, env):
        queue = SkillCandidateQueue(env["db"], min_sessions=3)
        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3)

        promoter_b = SkillPromoter(
            profile_id=B,
            db_path=env["db"],
            profile_skills_dir=str(_l3(env["home"], B)),
        )
        report = await promoter_b.promote_pending()

        assert report.counts == {"generated": 0, "skipped": 0, "failed": 0}
        assert _snapshot(_l3(env["home"], B)) == []
        assert [r.pattern for r in queue.pending(profile_id=A)] == [PATTERN_A]

    @pytest.mark.asyncio
    async def test_empty_profile_fails_closed(self, env):
        queue = SkillCandidateQueue(env["db"], min_sessions=1)
        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3)

        promoter = SkillPromoter(
            profile_id="", db_path=env["db"],
            profile_skills_dir=str(_l3(env["home"], A)),
        )
        report = await promoter.promote_pending()
        assert report.counts == {"generated": 0, "skipped": 0, "failed": 0}
        assert _snapshot(_l3(env["home"], A)) == []
        assert list_promotion_attempts(A, db_path=env["db"]) == []
        assert [r.pattern for r in queue.pending(profile_id=A)] == [PATTERN_A]

        from shepherd.learning.skill_revisions import calibrate, rollback

        with pytest.raises(ProfileScopeError):
            calibrate("", PATTERN_A, "keep", source="owner", db_path=env["db"])
        with pytest.raises(ProfileScopeError):
            rollback("", PATTERN_A, source="owner", db_path=env["db"])

    @pytest.mark.asyncio
    async def test_refuses_to_write_shared_or_foreign_skills_dir(self, env):
        """落点只能是本 profile 私有 L3 —— 传 L2 / 别的 profile 目录必须拒绝."""
        queue = SkillCandidateQueue(env["db"], min_sessions=3)
        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3)

        shared_l2 = env["home"] / "skills"
        shared_l2.mkdir(parents=True, exist_ok=True)
        for bad_dir in (shared_l2, _l3(env["home"], B)):
            promoter = SkillPromoter(
                profile_id=A, db_path=env["db"],
                profile_skills_dir=str(bad_dir),
            )
            with pytest.raises(ProfileScopeError):
                await promoter.promote_pending()
            assert _snapshot(bad_dir) == []
        assert _snapshot(_l3(env["home"], A)) == []
        assert [r.pattern for r in queue.pending(profile_id=A)] == [PATTERN_A]


# ═══════════════════════════════════════════════════════
# ② 门槛 · 幂等 · 同名冲突
# ═══════════════════════════════════════════════════════


class TestThresholdAndIdempotency:

    @pytest.mark.asyncio
    async def test_below_threshold_and_single_session_do_not_generate(self, env):
        queue = SkillCandidateQueue(env["db"], min_sessions=3)
        _seed_candidate(queue, profile_id=A, pattern="one-off", sessions=1)
        _seed_candidate(queue, profile_id=A, pattern="two-sessions", sessions=2)

        promoter = SkillPromoter(
            profile_id=A, db_path=env["db"],
            profile_skills_dir=str(_l3(env["home"], A)),
        )
        report = await promoter.promote_pending()

        assert report.counts == {"generated": 0, "skipped": 0, "failed": 0}
        assert _snapshot(_l3(env["home"], A)) == []
        assert len(queue.pending(profile_id=A)) == 2

    @pytest.mark.asyncio
    async def test_repeated_tick_is_idempotent(self, env):
        queue = SkillCandidateQueue(env["db"], min_sessions=3)
        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3)
        promoter = SkillPromoter(
            profile_id=A, db_path=env["db"],
            profile_skills_dir=str(_l3(env["home"], A)),
        )

        first = await promoter.promote_pending()
        skill_md = _l3(env["home"], A) / PATTERN_A / "SKILL.md"
        content_after_first = skill_md.read_text(encoding="utf-8")
        attempts_before = len(list_promotion_attempts(A, db_path=env["db"]))

        second = await promoter.promote_pending()
        third = await promoter.promote_pending()

        assert [o.skill_name for o in first.generated] == [PATTERN_A]
        assert second.counts == {"generated": 0, "skipped": 0, "failed": 0}
        assert third.counts == {"generated": 0, "skipped": 0, "failed": 0}
        assert skill_md.read_text(encoding="utf-8") == content_after_first
        assert len(list_revisions(A, PATTERN_A, db_path=env["db"])) == 1
        assert len(list_promotion_attempts(A, db_path=env["db"])) == attempts_before

    @pytest.mark.asyncio
    async def test_same_profile_pattern_never_regenerates(self, env):
        """同一 (profile_id, pattern) 不重复生成（另一 user_id 的行也不重复）."""
        queue = SkillCandidateQueue(env["db"], min_sessions=3)
        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3, user_id="u1")
        promoter = SkillPromoter(
            profile_id=A, db_path=env["db"],
            profile_skills_dir=str(_l3(env["home"], A)),
        )
        assert (await promoter.promote_pending()).counts["generated"] == 1
        skill_md = _l3(env["home"], A) / PATTERN_A / "SKILL.md"
        first_content = skill_md.read_text(encoding="utf-8")

        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3, user_id="u2")
        report = await promoter.promote_pending()

        assert report.counts == {"generated": 0, "skipped": 1, "failed": 0}
        assert report.skipped[0].reason == REASON_ALREADY_GENERATED
        assert skill_md.read_text(encoding="utf-8") == first_content
        assert [r["action"] for r in list_revisions(A, PATTERN_A, db_path=env["db"])] == [
            "generate"
        ]
        # 新候选行已收敛（不再 pending），不会每轮重复跳过
        assert queue.pending(profile_id=A) == []

    @pytest.mark.asyncio
    async def test_same_name_active_skill_in_l3_is_skipped_and_recorded(self, env):
        l3 = _l3(env["home"], A)
        existing = l3 / PATTERN_A
        existing.mkdir(parents=True, exist_ok=True)
        original = (
            "---\nname: verify-before-commit\ndescription: 手写技能\n"
            "metadata:\n  shepherd_category: capability\n  source_type: imported\n---\n"
            "# 手写技能\n"
        )
        (existing / "SKILL.md").write_text(original, encoding="utf-8")

        queue = SkillCandidateQueue(env["db"], min_sessions=3)
        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3)
        promoter = SkillPromoter(
            profile_id=A, db_path=env["db"], profile_skills_dir=str(l3),
        )
        report = await promoter.promote_pending()

        assert report.counts == {"generated": 0, "skipped": 1, "failed": 0}
        assert report.skipped[0].reason == (
            f"{REASON_ACTIVE_SKILL_EXISTS}:{PATTERN_A}"
        )
        assert (existing / "SKILL.md").read_text(encoding="utf-8") == original
        assert queue.pending(profile_id=A) == [], "跳过并记录 ⇒ 候选收敛（rejected）"
        attempts = list_promotion_attempts(A, PATTERN_A, db_path=env["db"])
        assert [a["status"] for a in attempts] == ["skipped"]
        assert list_revisions(A, PATTERN_A, db_path=env["db"]) == []

    @pytest.mark.asyncio
    async def test_same_name_active_skill_in_shared_l2_is_skipped(self, env):
        """L2 共享层同名技能也算活跃冲突（生成 L3 同名会撞跨层重名）."""
        l2_skill = env["home"] / "skills" / PATTERN_A
        l2_skill.mkdir(parents=True, exist_ok=True)
        (l2_skill / "SKILL.md").write_text(
            f"---\nname: {PATTERN_A}\ndescription: shared\n"
            "metadata:\n  shepherd_category: capability\n  source_type: imported\n---\n# shared\n",
            encoding="utf-8",
        )
        queue = SkillCandidateQueue(env["db"], min_sessions=3)
        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3)
        promoter = SkillPromoter(
            profile_id=A, db_path=env["db"],
            profile_skills_dir=str(_l3(env["home"], A)),
        )
        report = await promoter.promote_pending()

        assert report.counts == {"generated": 0, "skipped": 1, "failed": 0}
        assert report.skipped[0].reason.startswith(REASON_ACTIVE_SKILL_EXISTS)
        assert _snapshot(_l3(env["home"], A)) == []


# ═══════════════════════════════════════════════════════
# ③ 失败保持 pending / 原子写 / 不留半截文件
# ═══════════════════════════════════════════════════════


class TestFailureAndAtomicity:

    @pytest.mark.asyncio
    async def test_llm_error_keeps_pending_and_leaves_no_half_file(self, env):
        async def boom(prompt):
            raise RuntimeError("模型挂了")

        queue = SkillCandidateQueue(env["db"], min_sessions=3)
        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3)
        promoter = SkillPromoter(
            profile_id=A, db_path=env["db"],
            profile_skills_dir=str(_l3(env["home"], A)),
            llm_callable=boom,
        )
        report = await promoter.promote_pending()

        assert report.counts == {"generated": 0, "skipped": 0, "failed": 1}
        assert report.failed[0].outcome == OUTCOME_FAILED
        assert "模型挂了" in report.failed[0].reason

        l3 = _l3(env["home"], A)
        assert _snapshot(l3) == [], "失败不留半截技能（无 SKILL.md / 无临时文件）"
        assert [r.pattern for r in queue.pending(profile_id=A)] == [PATTERN_A]
        assert [r.pattern for r in queue.aggregate(profile_id=A)] == [PATTERN_A]
        attempts = list_promotion_attempts(A, PATTERN_A, db_path=env["db"])
        assert [a["status"] for a in attempts] == ["failed"]
        assert attempts[0]["reason"]
        assert list_revisions(A, PATTERN_A, db_path=env["db"]) == []

    @pytest.mark.asyncio
    async def test_invalid_llm_output_is_rejected_and_stays_pending(self, env):
        async def bad_doc(prompt):
            return "这不是一个技能文档"

        queue = SkillCandidateQueue(env["db"], min_sessions=3)
        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3)
        promoter = SkillPromoter(
            profile_id=A, db_path=env["db"],
            profile_skills_dir=str(_l3(env["home"], A)),
            llm_callable=bad_doc,
        )
        report = await promoter.promote_pending()

        assert report.counts["failed"] == 1
        assert "invalid-generated-content" in report.failed[0].reason
        assert _snapshot(_l3(env["home"], A)) == []
        assert len(queue.pending(profile_id=A)) == 1
        assert list_revisions(A, PATTERN_A, db_path=env["db"]) == []

    @pytest.mark.asyncio
    async def test_write_failure_cleans_up_and_keeps_pending(self, env, monkeypatch):
        from shepherd.learning import skill_promoter as sp

        def boom_write(path, content):
            raise OSError("disk full")

        monkeypatch.setattr(sp, "atomic_write_text", boom_write)
        queue = SkillCandidateQueue(env["db"], min_sessions=3)
        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3)
        promoter = SkillPromoter(
            profile_id=A, db_path=env["db"],
            profile_skills_dir=str(_l3(env["home"], A)),
        )
        report = await promoter.promote_pending()

        assert report.counts["failed"] == 1
        assert report.failed[0].reason.startswith("write-failed")
        skill_dir = _l3(env["home"], A) / PATTERN_A
        assert not skill_dir.exists(), "写失败后新建的空目录被清理"
        assert _snapshot(_l3(env["home"], A)) == []
        assert len(queue.pending(profile_id=A)) == 1
        assert [a["status"] for a in list_promotion_attempts(
            A, PATTERN_A, db_path=env["db"]
        )] == ["failed"]

    @pytest.mark.asyncio
    async def test_llm_success_path_writes_generated_skill(self, env):
        seen: list[str] = []

        async def good_doc(prompt):
            seen.append(prompt)
            return (
                f"---\nname: {PATTERN_A}\ndescription: 提交前先验证\n"
                "metadata:\n  shepherd_category: capability\n  source_type: generated\n"
                "---\n# 提交前先验证\n\n## 何时使用\n\n改完代码要提交时\n"
            )

        queue = SkillCandidateQueue(env["db"], min_sessions=3)
        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3)
        promoter = SkillPromoter(
            profile_id=A, db_path=env["db"],
            profile_skills_dir=str(_l3(env["home"], A)),
            llm_callable=good_doc,
        )
        report = await promoter.promote_pending()

        assert report.counts["generated"] == 1
        assert seen and PATTERN_A in seen[0]
        skill_md = _l3(env["home"], A) / PATTERN_A / "SKILL.md"
        assert "提交前先验证" in skill_md.read_text(encoding="utf-8")


# ═══════════════════════════════════════════════════════
# ④ 复盘链路接线：真正消费候选 + 旁路失败隔离
# ═══════════════════════════════════════════════════════


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _make_runtime_db(path: str) -> str:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            profile_id TEXT,
            created_at TEXT,
            message_count INTEGER DEFAULT 0
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            role TEXT,
            content TEXT,
            turn_number INTEGER,
            created_at TEXT DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE learning_events (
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


def _seed_due_clock(path: str, profile_id: str = A) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO learning_events(event_type, profile_id, summary_json, created_at)"
        " VALUES (?, ?, '', ?)",
        (
            lt.REVIEW_CLOCK_EVENT,
            profile_id,
            _fmt(datetime.now() - timedelta(hours=lt.LEARNING_INTERVAL_HOURS, minutes=1)),
        ),
    )
    conn.commit()
    conn.close()


def _add_sessions(path: str, count: int, *, profile_id: str = A) -> None:
    conn = sqlite3.connect(path)
    for i in range(count):
        conn.execute(
            "INSERT INTO sessions(id, profile_id, created_at) VALUES (?, ?, ?)",
            (f"s-{profile_id}-{i}", profile_id, _fmt(datetime.now())),
        )
    conn.commit()
    conn.close()


def _tick_rows(path: str, profile_id: str = A) -> list[dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, summary_json FROM learning_events"
            " WHERE event_type = ? AND profile_id = ? ORDER BY id",
            (lt.REVIEW_CLOCK_EVENT, profile_id),
        ).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        try:
            detail = json.loads(row["summary_json"] or "{}")
        except Exception:
            detail = {}
        out.append({"id": row["id"], "detail": detail})
    return out


async def _drive_one_cycle(adapter, *, skills_dir: str, profile_id: str = A) -> None:
    task = asyncio.create_task(
        lt.run_learning_loop(
            adapter=adapter,
            chat_id="chat-placeholder",
            backend=MagicMock(spec=[]),  # 无 get_recent ⇒ 轨迹扫描跳过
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


@pytest.fixture
def review_env(tmp_path, monkeypatch):
    home = _setup_home(tmp_path, monkeypatch)
    runtime = _make_runtime_db(str(tmp_path / "runtime.db"))
    mem_db = str(tmp_path / "memory.db")
    inbox_db = str(tmp_path / "inbox.db")
    monkeypatch.setattr(lt, "RUNTIME_DB_PATH", runtime)
    monkeypatch.setenv(ri.ENV_DB_PATH, inbox_db)
    monkeypatch.setenv("SHEPHERD_DB_PATH", mem_db)
    lt._LAST_TICK_IN_PROCESS.clear()
    yield {
        "home": home, "runtime": runtime, "db": mem_db, "inbox": inbox_db,
        "l3": str(_l3(home, A)),
    }
    lt._LAST_TICK_IN_PROCESS.clear()


class _SpyCuratorFactory:
    def __init__(self, report: ReflectionReport):
        self.report = report
        self.reflected = 0

    def __call__(self, **kwargs):
        factory = self

        class _SpyCurator:
            async def reflect(self, **kw):
                factory.reflected += 1
                return factory.report

        return _SpyCurator()


class TestReviewLoopWiring:

    @pytest.mark.asyncio
    async def test_review_tick_consumes_candidates_and_reports(
        self, review_env, monkeypatch, capsys
    ):
        queue = SkillCandidateQueue(review_env["db"], min_sessions=3)
        _seed_candidate(queue, profile_id=A, pattern=PATTERN_A, sessions=3)

        _seed_due_clock(review_env["runtime"])
        _add_sessions(review_env["runtime"], lt.NEW_SESSION_THRESHOLD)
        report = ReflectionReport(
            profile_id=A,
            session_patterns=SessionPattern(total_sessions=3, avg_turns=1.0),
            skill_evaluations=[],
            contradictions_detected=0,
            stale_items=0,
            suggestions=[],
        )
        spy = _SpyCuratorFactory(report)
        monkeypatch.setattr(cr, "CuratorReflector", spy)

        adapter = MagicMock()
        adapter.send_message = AsyncMock()
        await _drive_one_cycle(adapter, skills_dir=review_env["l3"])

        # 候选真正被消费：A 的 L3 生成技能，候选 promoted
        skill_md = Path(review_env["l3"]) / PATTERN_A / "SKILL.md"
        assert skill_md.is_file()
        assert queue.pending(profile_id=A) == []

        # 复盘报告体现本轮生成数量与技能名
        assert adapter.send_message.await_count == 1
        sent = adapter.send_message.await_args.args[1]
        assert "技能沉淀" in sent
        assert PATTERN_A in sent
        assert "生成 1" in sent

        # 收件箱也拿到这条结论（建议类）
        taken = ri.take_pending(A, db_path=review_env["inbox"])
        texts = [i.get("text", "") for i in taken["items"] if i.get("kind") == "suggestion"]
        assert any("技能沉淀" in t and PATTERN_A in t for t in texts), taken

        # trace 行带技能沉淀计数
        rows = _tick_rows(review_env["runtime"])
        assert rows[-1]["detail"]["skill_promotion"]["generated"] == 1
        out = capsys.readouterr().out
        assert "复盘留痕" in out and "outcome=insight" in out

    @pytest.mark.asyncio
    async def test_promotion_failure_does_not_break_review_chain(
        self, review_env, monkeypatch, capsys
    ):
        from shepherd.learning import skill_promoter as sp

        class _BrokenPromoter:
            def __init__(self, *a, **kw):
                pass

            async def promote_pending(self, *a, **kw):
                raise RuntimeError("promotion exploded")

        monkeypatch.setattr(sp, "SkillPromoter", _BrokenPromoter)
        _seed_due_clock(review_env["runtime"])
        _add_sessions(review_env["runtime"], lt.NEW_SESSION_THRESHOLD)
        report = ReflectionReport(
            profile_id=A,
            session_patterns=SessionPattern(total_sessions=3, avg_turns=1.0),
            skill_evaluations=[],
            contradictions_detected=1,
            stale_items=0,
            suggestions=[],
        )
        monkeypatch.setattr(cr, "CuratorReflector", _SpyCuratorFactory(report))

        adapter = MagicMock()
        adapter.send_message = AsyncMock()
        await _drive_one_cycle(adapter, skills_dir=review_env["l3"])

        # 主链路照常发消息并留 insight 痕；错误只记录不中断
        assert adapter.send_message.await_count == 1
        sent = adapter.send_message.await_args.args[1]
        assert "记忆矛盾" in sent
        rows = _tick_rows(review_env["runtime"])
        assert rows[-1]["detail"]["outcome"] == lt.OUTCOME_INSIGHT
        assert "promotion exploded" in rows[-1]["detail"].get(
            "skill_promotion_error", ""
        )
        assert "复盘留痕" in capsys.readouterr().out
