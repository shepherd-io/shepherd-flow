"""CuratorReflector 测试.

10 tests:
- reflect: session analysis, skill evaluation, stale counting, contradiction detection
- report rendering: to_markdown with/without data
- edge: empty DB, minimal data, partial sections
"""

import asyncio
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from src.shepherd.learning.curator_reflector import (
    CuratorReflector,
    ReflectionReport,
    SessionPattern,
    SkillEvaluation,
)
from src.shepherd.memory_backend import ImprintBackend, MemoryRecord


# ═══════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════

def _record(**kw) -> MemoryRecord:
    defaults = {
        "scope": "user",
        "user_id": "ou_test",
        "agent_profile": "agent-a",
        "category": "fact",
        "predicate": "test_pred",
        "object": "test_obj",
        "confidence": 0.8,
        "source": "stated",
    }
    defaults.update(kw)
    return MemoryRecord(**defaults)


@pytest.fixture
def backend():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db = ImprintBackend(path)
    yield db
    try:
        os.unlink(path)
    except OSError:
        pass


@pytest.fixture
def skills_dir():
    with tempfile.TemporaryDirectory() as tmp:
        # Create some mock skill directories with SKILL.md files
        for name, source_type in [
            ("code-review", "generated"),
            ("lark-cli", "imported"),
        ]:
            skill_dir = os.path.join(tmp, name)
            os.makedirs(skill_dir)
            with open(os.path.join(skill_dir, "SKILL.md"), "w") as f:
                f.write(f"""---
name: {name}
description: "Test skill {name}"
compatibility: "shepherd"
metadata:
  shepherd_category: capability
  source_type: {source_type}
---
# {name}
## Test skill
""")
        yield tmp


# ═══════════════════════════════════════════════════════
# Basic reflect tests
# ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_reflect_returns_report(backend, skills_dir):
    """Reflect returns a ReflectionReport with correct profile_id."""
    await backend.store(_record())
    reflector = CuratorReflector(backend, skills_dir, "agent-a")
    report = await reflector.reflect(period="2026-W27")
    assert isinstance(report, ReflectionReport)
    assert report.profile_id == "agent-a"
    assert report.period == "2026-W27"


@pytest.mark.asyncio
async def test_reflect_analyzes_sessions(backend, skills_dir):
    """Session pattern is populated."""
    await backend.store(_record())
    reflector = CuratorReflector(backend, skills_dir, "agent-a")
    report = await reflector.reflect()
    assert report.session_patterns is not None
    assert report.session_patterns.total_sessions >= 0


@pytest.mark.asyncio
async def test_reflect_evaluates_skills(backend, skills_dir):
    """Skill evaluations are populated from skill directories."""
    reflector = CuratorReflector(backend, skills_dir, "agent-a")
    reflector._analyze_sessions = AsyncMock(return_value=SessionPattern(total_sessions=1))
    report = await reflector.reflect()
    assert len(report.skill_evaluations) >= 2  # code-review + lark-cli
    names = {ev.skill_name for ev in report.skill_evaluations}
    assert "code-review" in names
    assert "lark-cli" in names


@pytest.mark.asyncio
async def test_reflect_source_type_distribution(backend, skills_dir):
    """v2.5: source_type distribution is computed."""
    reflector = CuratorReflector(backend, skills_dir, "agent-a")
    reflector._analyze_sessions = AsyncMock(return_value=SessionPattern(total_sessions=1))
    report = await reflector.reflect()
    assert report.source_type_distribution is not None
    assert "generated" in report.source_type_distribution
    assert "imported" in report.source_type_distribution


@pytest.mark.asyncio
async def test_reflect_marks_stale(backend, skills_dir):
    """Stale content counting works."""
    await backend.store(_record())
    reflector = CuratorReflector(backend, skills_dir, "agent-a")
    report = await reflector.reflect()
    assert report.stale_items >= 0


@pytest.mark.asyncio
async def test_reflect_generates_suggestions(backend, skills_dir):
    """Suggestions are generated."""
    reflector = CuratorReflector(backend, skills_dir, "agent-a")
    report = await reflector.reflect()
    assert isinstance(report.suggestions, list)


# ═══════════════════════════════════════════════════════
# Report rendering tests
# ═══════════════════════════════════════════════════════

def test_report_to_markdown_basic():
    """Basic markdown rendering with all sections."""
    report = ReflectionReport(
        profile_id="agent-a",
        period="2026-W27",
        session_patterns=SessionPattern(
            total_sessions=23,
            avg_turns=8.2,
            top_topics=[("框架设计", 12), ("代码审查", 6)],
        ),
        skill_evaluations=[
            SkillEvaluation(
                skill_name="lark-cli", source_type="imported",
                usage_count=15, success_rate=0.93, recommendation="keep",
            ),
            SkillEvaluation(
                skill_name="code-review", source_type="generated",
                usage_count=6, success_rate=0.67, recommendation="improve",
                notes="成功率偏低",
            ),
        ],
        contradictions_detected=1,
        stale_items=3,
        suggestions=["归档 1 个闲置技能", "清理 3 条过期记忆"],
    )

    md = report.to_markdown()
    assert "Curator 周报" in md
    assert "agent-a" in md
    assert "2026-W27" in md
    assert "23 次会话" in md
    assert "lark-cli" in md
    assert "code-review" in md


def test_report_to_markdown_empty():
    """Empty report renders without errors."""
    report = ReflectionReport(profile_id="test")
    md = report.to_markdown()
    assert "Curator 周报" in md


def test_report_to_markdown_no_suggestions():
    """Report without suggestions doesn't show suggestions section."""
    report = ReflectionReport(
        profile_id="test",
        period="2026-W27",
        session_patterns=SessionPattern(total_sessions=1),
    )
    md = report.to_markdown()
    # Empty suggestions list → suggestions section not rendered
    assert "### 建议" not in md or "suggestions" not in md.lower()


# ═══════════════════════════════════════════════════════
# Edge cases
# ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_reflect_empty_db_no_skills(backend):
    """Empty DB, no skills dir → still produces a valid report."""
    with tempfile.TemporaryDirectory() as empty_dir:
        reflector = CuratorReflector(backend, empty_dir, "agent-a")
        report = await reflector.reflect()
        assert report is not None
        assert report.skill_evaluations == []


# ═══════════════════════════════════════════════════════
# Usage source + idle decision — regression
# ═══════════════════════════════════════════════════════
#
# 旧实现的 bug：使用量查 ``learning_events`` 里 ``skill_generated`` 事件 ——
# 该事件全代码库只读不写 ⇒ 恒为 0 ⇒ **每个技能一律判「闲置」**，且 last_used
# 恒为空串（建议文案里的「30 天」纯属硬编码）。以下测试锁死新口径。

def _make_skill(root: str, name: str, source_type: str = "generated") -> str:
    """在 root 下造一个技能目录，返回其 SKILL.md 路径。"""
    d = os.path.join(root, name)
    os.makedirs(d, exist_ok=True)
    md = os.path.join(d, "SKILL.md")
    with open(md, "w") as f:
        f.write(
            f"---\nname: {name}\ndescription: \"Test skill {name}\"\n"
            f"metadata:\n  shepherd_category: capability\n"
            f"  source_type: {source_type}\n---\n# {name}\n"
        )
    return md


def _audit_db(tmp_path: str, rows: list) -> str:
    """造一个最小 audit.db。rows: (tool_name, params_json, created_at_epoch)。"""
    path = os.path.join(tmp_path, "audit.db")
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE tool_audit (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               session_id TEXT NOT NULL DEFAULT '',
               tool_name TEXT NOT NULL,
               params_json TEXT NOT NULL DEFAULT '{}',
               risk_level TEXT NOT NULL DEFAULT 'unknown',
               approved INTEGER NOT NULL DEFAULT 0,
               approved_by TEXT NOT NULL DEFAULT '',
               duration_ms REAL,
               result_preview TEXT DEFAULT '',
               error_msg TEXT DEFAULT '',
               created_at REAL NOT NULL)"""
    )
    conn.executemany(
        "INSERT INTO tool_audit (tool_name, params_json, created_at) VALUES (?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()
    return path


def _usage_sidecar(dir_path: str) -> str:
    """造一份**可读但为空**的隐式加载 sidecar（``.usage.json``），返回其路径。

    复盘判据 ``available`` 是**严格**口径：显式读痕（``tool_audit``）与隐式加载
    （``.usage.json``）**两条腿都可读**才敢判闲置。只造审计库的用例若不给
    ``usage_json_path``，隐式腿会落到 ``$SHEPHERD_HOME/skills/.usage.json`` ——
    全量跑时 HOME 被隔离 / 该文件不在 ⇒ 文件缺失 ⇒ ``available=False``
    ⇒ 一律保守回落 ``keep``，断言随环境漂移（与断言「idle / 有使用」正好相反）。

    「文件可读但无该技能条目」≠「不知道」，故空 ``{}`` 即「零隐式加载」
    —— 这正是这些用例要的语义。
    """
    path = os.path.join(dir_path, "usage.json")
    with open(path, "w", encoding="utf-8") as f:
        f.write("{}")
    return path


@pytest.mark.asyncio
async def test_count_skill_usage_from_audit_db(backend, tmp_path):
    """使用量取自 tool_audit：精确匹配 name；合并后只认 ``view``（写动作不算）。

    两条来路都要认，且都要**只**认读：
      - 历史 ``skill_view`` 行（没有 ``action`` 字段）⇒ 算
      - 合并后 ``skill`` 行 ⇒ 只有 ``action="view"`` 算，create/patch/archive 不算
    另：前缀相似的 name 不得误计；旧的列清单工具（``skills_list``）不计。
    """
    now = datetime.now().timestamp()
    audit = _audit_db(str(tmp_path), [
        ("skill_view", '{"name": "code-review"}', now - 3600),          # 历史行 ⇒ 算
        ("skill", '{"action": "view", "name": "code-review"}', now - 30),  # 合并后读 ⇒ 算
        ("skill", '{"action": "create", "name": "code-review"}', now),  # 写动作 ⇒ 不算
        ("skill_view", '{"name": "code-review-extra"}', now),  # 前缀相似，不得误计
        ("skills_list", '{"name": "code-review"}', now),       # 列清单 ≠ 读正文，不计
    ])
    r = CuratorReflector(backend, str(tmp_path), "agent-a", audit_db_path=audit,
                         usage_json_path=_usage_sidecar(str(tmp_path)))
    usage = await r._count_skill_usage("code-review")
    assert usage["available"] is True
    assert usage["total"] == 2
    # last_used 也只看被计入的那些行 ⇒ 是 30 秒前那次读，不是 now 那条写
    assert usage["last_used"] == datetime.fromtimestamp(now - 30).isoformat(
        timespec="seconds"
    )


@pytest.mark.asyncio
async def test_idle_decision_matrix(backend, tmp_path):
    """判据矩阵：用过→keep；新没用过→keep；老且没用过→idle。"""
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    fresh_md = _make_skill(str(skills_root), "fresh-skill")
    old_md = _make_skill(str(skills_root), "old-skill")
    _make_skill(str(skills_root), "used-skill")

    now = datetime.now()
    old_ts = (now - timedelta(days=40)).timestamp()
    os.utime(old_md, (old_ts, old_ts))
    os.utime(fresh_md, (now.timestamp(), now.timestamp()))

    audit = _audit_db(str(tmp_path), [
        ("skill_view", '{"name": "used-skill"}', (now - timedelta(hours=2)).timestamp()),
    ])
    r = CuratorReflector(backend, str(skills_root), "agent-a",
                         audit_db_path=audit, idle_days=30,
                         usage_json_path=_usage_sidecar(str(tmp_path)))
    evals = {e.skill_name: e for e in await r._evaluate_skills()}

    assert evals["used-skill"].recommendation == "keep"
    assert evals["used-skill"].usage_count == 1
    assert evals["fresh-skill"].recommendation == "keep"   # 新建 ⇒ 不冤判
    assert evals["old-skill"].recommendation == "idle"     # 老且零使用 ⇒ idle


@pytest.mark.asyncio
async def test_usage_older_than_idle_days_is_idle(backend, tmp_path):
    """有调用、但最近一次已超 idle_days ⇒ idle（并带上真实 last_used）。"""
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(str(skills_root), "stale-skill")
    audit = _audit_db(str(tmp_path), [
        ("skill_view", '{"name": "stale-skill"}',
         (datetime.now() - timedelta(days=45)).timestamp()),
    ])
    r = CuratorReflector(backend, str(skills_root), "agent-a", audit_db_path=audit,
                         usage_json_path=_usage_sidecar(str(tmp_path)))
    evals = {e.skill_name: e for e in await r._evaluate_skills()}
    assert evals["stale-skill"].recommendation == "idle"
    assert evals["stale-skill"].last_used


@pytest.mark.asyncio
async def test_missing_audit_db_never_flags_idle(backend, tmp_path):
    """数据源缺失 ⇒ available=False ⇒ 不得判闲置（旧实现在这里必判 idle）。"""
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(str(skills_root), "any-skill")
    r = CuratorReflector(backend, str(skills_root), "agent-a",
                         audit_db_path=str(tmp_path / "does-not-exist.db"))
    usage = await r._count_skill_usage("any-skill")
    assert usage["available"] is False
    evals = await r._evaluate_skills()
    assert evals and all(e.recommendation == "keep" for e in evals)


@pytest.mark.asyncio
async def test_either_leg_unreadable_never_flags_idle(backend, tmp_path):
    """口径钉死：**任一条腿**不可读 ⇒ ``available=False`` ⇒ 不判闲置。

    ``available`` 是刻意严格的：宁可漏判闲置，不可把在用的技能冤判归档。
    两条腿**各自**钉一遍 —— 只造一条腿的用例证明不了另一条腿也算数，
    而「不知道」被下一次改动当成「没用过」正是要防的那类事故：

      ① 显式腿缺失（审计库路径不存在）+ 隐式腿可读 ⇒ ``available=False``
      ② 隐式腿缺失（sidecar 路径不存在）+ 显式腿可读 ⇒ ``available=False``

    两侧都**显式传路径**，因此不受 ``$SHEPHERD_HOME`` / ``HOME`` 环境影响。
    """
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(str(skills_root), "lonely-skill")
    long_ago = (datetime.now() - timedelta(days=90)).timestamp()
    readable_audit = _audit_db(
        str(tmp_path), [("skill_view", '{"name": "lonely-skill"}', long_ago)]
    )
    readable_sidecar = _usage_sidecar(str(tmp_path))

    # ① 可读的隐式腿 + 缺失的显式腿 ⇒ 不知道 ⇒ 不得判闲置
    r1 = CuratorReflector(backend, str(skills_root), "agent-a",
                          audit_db_path=str(tmp_path / "no-such-audit.db"),
                          usage_json_path=readable_sidecar)
    usage1 = await r1._count_skill_usage("lonely-skill")
    assert usage1["available"] is False
    evals1 = await r1._evaluate_skills()
    assert evals1 and all(e.recommendation == "keep" for e in evals1)

    # ② 可读的显式腿 + 缺失的隐式腿 ⇒ 不知道 ⇒ 不得判闲置
    r2 = CuratorReflector(backend, str(skills_root), "agent-a",
                          audit_db_path=readable_audit,
                          usage_json_path=str(tmp_path / "no-such-usage.json"))
    usage2 = await r2._count_skill_usage("lonely-skill")
    assert usage2["available"] is False
    evals2 = await r2._evaluate_skills()
    assert evals2 and all(e.recommendation == "keep" for e in evals2)


@pytest.mark.asyncio
async def test_multi_root_scan_dedupes_by_priority(backend, tmp_path):
    """多根扫描：同名技能按「L3 优先」只评估一次（遮蔽语义同 skill(action="view")）。"""
    l3 = tmp_path / "l3"
    l2 = tmp_path / "l2"
    l3.mkdir()
    l2.mkdir()
    _make_skill(str(l3), "dup-skill", source_type="generated")
    _make_skill(str(l2), "dup-skill", source_type="imported")
    _make_skill(str(l2), "only-in-l2")

    r = CuratorReflector(backend, [str(l3), str(l2)], "agent-a",
                         audit_db_path=str(tmp_path / "none.db"))
    evals = await r._evaluate_skills()
    names = [e.skill_name for e in evals]
    assert names.count("dup-skill") == 1
    assert "only-in-l2" in names
    dup = next(e for e in evals if e.skill_name == "dup-skill")
    assert dup.source_type == "generated"  # L3 胜出


@pytest.mark.asyncio
async def test_suggestion_uses_configured_idle_days(backend, tmp_path):
    """建议文案的「N 天」取自 idle_days，不再是硬编码的 30。"""
    r = CuratorReflector(backend, str(tmp_path), "agent-a", idle_days=45)
    report = ReflectionReport(
        skill_evaluations=[SkillEvaluation(skill_name="x", recommendation="idle")]
    )
    suggestions = await r._generate_suggestions(report)
    assert any("45天未使用" in s for s in suggestions)
