"""隐式加载纳入技能使用统计 · Implicit skill loading in skill-usage stats.

背景：上一轮修复把复盘的「使用量」判据从一张恒空的表（``learning_events`` 的
``skill_generated``）改成 ``tool_audit`` 的技能读痕（当时的工具名是 ``skill_view``，
三工具合并后为 ``skill`` + ``action="view"``）—— 但那只覆盖**显式调用**。框架还有
一条**隐式加载**通道：把技能**正文**注入上下文（流程步骤注入、领域清单注入）。
它不留读痕 ⇒ 靠流程触发的技能仍被冤判「闲置」。

本文件锁死三件事：
1. ``UsageTracker.record_implicit_load`` 的语义，以及它与 ``record_scan_hits`` 的口径边界
2. ``build_flow_instruction`` / ``build_checklist_instruction`` 只在正文**真的
   读入**时回调（技能缺失走降级文案 ⇒ 不回调）
3. ``CuratorReflector._count_skill_usage`` 双源合并，两个源都不可读时不冤判；
   显式那一源要**同时认**合并后的 ``skill(action="view")`` 与历史 ``skill_view`` 行
"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import shepherd.gateway.flow_enforcer as fe
from shepherd.learning.curator_reflector import CuratorReflector
from shepherd.memory_backend import ImprintBackend
from shepherd.skills.usage_tracker import UsageTracker

REPO = Path(__file__).resolve().parents[1]

FLOW_MD = """---
name: demo-flow
description: "demo flow"
process_contract:
  generates_flow:
    template: demo-flow
    version: "1.0.0"
---
<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 做事 Do the thing
- **动作**：做一件事
- **输出**：事情做完了
- **检查点**：做完了 ✅
<!-- PROCESS_STEPS_END -->
"""

CHECKLIST_MD = """---
name: demo-checklist
description: "demo checklist"
companion_flow: bug-fix-flow
---
# demo-checklist
正文 checklist body
"""


def _mk_tracker(tmp_path) -> UsageTracker:
    """throttle=0：单测需要精确计数。"""
    return UsageTracker(path=str(tmp_path / ".usage.json"), throttle=0.0)


def _write_skill(root, name, md):
    d = os.path.join(str(root), name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write(md)
    return os.path.join(d, "SKILL.md")


def _patch_skill_dirs(monkeypatch, user_dir, *, builtin_dir=None):
    monkeypatch.setattr(fe, "get_user_skills_dir", lambda: str(user_dir))
    monkeypatch.setattr(fe, "get_skills_dir", lambda: str(builtin_dir or user_dir / "_none"))


def _audit_db(tmp_path, rows) -> str:
    """最小 audit.db。rows: (tool_name, params_json, created_at_epoch)。"""
    path = os.path.join(str(tmp_path), "audit.db")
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
        "INSERT INTO tool_audit (tool_name, params_json, created_at) VALUES (?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()
    return path


def _usage_json(tmp_path, entries) -> str:
    path = os.path.join(str(tmp_path), ".usage.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False)
    return path


@pytest.fixture
def backend():
    import tempfile

    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db = ImprintBackend(path)
    yield db
    try:
        os.unlink(path)
    except OSError:
        pass


# ═══════════════════════════════════════════════════════
# 1. UsageTracker.record_implicit_load 语义 + 与 record_scan_hits 的边界
# ═══════════════════════════════════════════════════════

class TestRecordLoad:
    def test_load_count_and_timestamp(self, tmp_path):
        tr = _mk_tracker(tmp_path)
        tr.record_implicit_load(["demo-flow"])
        tr.record_implicit_load(["demo-flow"])

        entry = tr.load()["demo-flow"]
        assert entry["load_count"] == 2
        assert entry["last_loaded_at"]

    def test_load_does_not_touch_hit_or_use(self, tmp_path):
        """加载与「命中」「采纳」是三个独立口径，互不覆盖。"""
        tr = _mk_tracker(tmp_path)
        tr.record_implicit_load(["demo-flow"])
        entry = tr.load()["demo-flow"]
        assert entry["hit_count"] == 0
        assert entry["use_count"] == 0
        assert entry["rejected_count"] == 0

    def test_hits_do_not_touch_load(self, tmp_path):
        """反方向同样成立：scan 命中不是加载（列清单 ≠ 加载）。"""
        tr = _mk_tracker(tmp_path)
        tr.record_scan_hits(["demo-flow"])
        tr.record_adoption("demo-flow")
        entry = tr.load()["demo-flow"]
        assert entry["load_count"] == 0
        assert entry["last_loaded_at"] == ""

    def test_load_empty_is_noop(self, tmp_path):
        tr = _mk_tracker(tmp_path)
        tr.record_implicit_load([])
        assert not (tmp_path / ".usage.json").exists()

    def test_load_kind_skill(self, tmp_path):
        tr = _mk_tracker(tmp_path)
        tr.record_implicit_load(["demo-checklist"], kind="skill")
        assert tr.load()["demo-checklist"]["type"] == "skill"


# ═══════════════════════════════════════════════════════
# 2. 注入点回调：真读入正文才回调
# ═══════════════════════════════════════════════════════

class TestInjectionCallback:
    def test_flow_inject_fires_when_body_loaded(self, tmp_path, monkeypatch):
        user = tmp_path / "user_skills"
        _write_skill(user, "demo-flow", FLOW_MD)
        _patch_skill_dirs(monkeypatch, user)

        seen: list[str] = []
        text = fe.build_flow_instruction("demo-flow", "", on_inject=seen.append)
        assert seen == ["demo-flow"]
        assert text  # 正文确实被读成了指令

    def test_flow_inject_silent_when_skill_missing(self, tmp_path, monkeypatch):
        user = tmp_path / "user_skills"
        user.mkdir()
        _patch_skill_dirs(monkeypatch, user)

        seen: list[str] = []
        text = fe.build_flow_instruction("nope-flow", "", on_inject=seen.append)
        assert seen == []      # 没读入 ⇒ 不记
        assert text == ""      # 且返回空指令（调用方兜底）

    def test_checklist_inject_fires_when_body_loaded(self, tmp_path, monkeypatch):
        user = tmp_path / "user_skills"
        _write_skill(user, "demo-checklist", CHECKLIST_MD)
        _patch_skill_dirs(monkeypatch, user)

        seen: list[str] = []
        text = fe.build_checklist_instruction(
            "demo-checklist", companion_flow="bug-fix-flow", on_inject=seen.append
        )
        assert seen == ["demo-checklist"]
        assert "正文 checklist body" in text

    def test_checklist_inject_silent_on_fallback(self, tmp_path, monkeypatch):
        """技能缺失 → 降级文案。降级文案不是「加载了技能」，不得计数。"""
        user = tmp_path / "user_skills"
        user.mkdir()
        _patch_skill_dirs(monkeypatch, user)

        seen: list[str] = []
        text = fe.build_checklist_instruction(
            "ghost-checklist", companion_flow="bug-fix-flow", on_inject=seen.append
        )
        assert seen == []
        assert "未找到" in text

    def test_default_is_side_effect_free(self, tmp_path, monkeypatch):
        """不给回调 ⇒ 纯函数：不写盘、不抛异常（单测不必担心污染真实 HOME）。"""
        user = tmp_path / "user_skills"
        _write_skill(user, "demo-flow", FLOW_MD)
        _patch_skill_dirs(monkeypatch, user)

        before = os.path.exists(os.path.join(str(user), ".usage.json"))
        assert fe.build_flow_instruction("demo-flow", "")
        assert os.path.exists(os.path.join(str(user), ".usage.json")) == before

    def test_callback_exception_never_breaks_injection(self, tmp_path, monkeypatch):
        """埋点是附加数据 —— 回调炸了也不能打断流程注入。"""
        user = tmp_path / "user_skills"
        _write_skill(user, "demo-flow", FLOW_MD)
        _patch_skill_dirs(monkeypatch, user)

        def _boom(_name):
            raise RuntimeError("boom")

        text = fe.build_flow_instruction("demo-flow", "", on_inject=_boom)
        assert text  # 注入照常


# ═══════════════════════════════════════════════════════
# 3. 复盘双源合并 + 不冤判
# ═══════════════════════════════════════════════════════

def _make_skill(root, name, source_type="generated", *, age_days=None):
    md = _write_skill(
        root,
        name,
        f"---\nname: {name}\ndescription: \"Test skill {name}\"\n"
        f"metadata:\n  shepherd_category: capability\n"
        f"  source_type: {source_type}\n---\n# {name}\n",
    )
    if age_days is not None:
        ts = (datetime.now() - timedelta(days=age_days)).timestamp()
        os.utime(md, (ts, ts))
    return md


def _iso(seconds_ago: float) -> str:
    return datetime.now().isoformat(timespec="seconds")


@pytest.mark.asyncio
async def test_implicit_load_counts_as_usage(backend, tmp_path):
    """隐式加载（load_count）计入使用 ⇒ 老技能不再被冤判闲置。"""
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(str(skills_root), "flowish", age_days=40)

    audit = _audit_db(tmp_path, [])          # 无显式 skill_view
    recent = (datetime.now() - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S+0800")
    uj = _usage_json(tmp_path, {
        "flowish": {"type": "flow", "load_count": 2, "last_loaded_at": recent},
    })

    r = CuratorReflector(backend, str(skills_root), "agent-a",
                         audit_db_path=audit, usage_json_path=uj)
    usage = await r._count_skill_usage("flowish")
    assert usage["available"] is True
    assert usage["explicit"] == 0
    assert usage["implicit"] == 2
    assert usage["total"] == 2

    evals = {e.skill_name: e for e in await r._evaluate_skills()}
    assert evals["flowish"].recommendation == "keep"   # 旧实现（只看 skill_view）必判 idle


@pytest.mark.asyncio
async def test_scan_hits_alone_do_not_count(backend, tmp_path):
    """口径边界：只有 hit_count（被扫到/列清单）不算使用 ⇒ 仍判 idle。"""
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(str(skills_root), "hitonly", age_days=40)

    audit = _audit_db(tmp_path, [])
    uj = _usage_json(tmp_path, {
        "hitonly": {"type": "flow", "hit_count": 99, "load_count": 0,
                    "last_hit_at": _iso(0)},
    })
    r = CuratorReflector(backend, str(skills_root), "agent-a",
                         audit_db_path=audit, usage_json_path=uj)
    usage = await r._count_skill_usage("hitonly")
    assert usage["total"] == 0
    evals = {e.skill_name: e for e in await r._evaluate_skills()}
    assert evals["hitonly"].recommendation == "idle"


@pytest.mark.asyncio
async def test_both_sources_missing_never_flags_idle(backend, tmp_path):
    """两个数据源都不可读 ⇒ available=False ⇒ 不判闲置（不对沉默下断言）。"""
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(str(skills_root), "ancient", age_days=400)

    r = CuratorReflector(backend, str(skills_root), "agent-a",
                         audit_db_path=str(tmp_path / "no-audit.db"),
                         usage_json_path=str(tmp_path / "no-usage.json"))
    usage = await r._count_skill_usage("ancient")
    assert usage["available"] is False
    evals = await r._evaluate_skills()
    assert evals and all(e.recommendation == "keep" for e in evals)


@pytest.mark.asyncio
async def test_total_merges_both_sources_and_last_used_is_later(backend, tmp_path):
    """总数 = 显式 + 隐式；last_used 取较晚的那个（跨不同时间格式也比得对）。"""
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(str(skills_root), "both")

    now = datetime.now()
    audit = _audit_db(tmp_path, [
        ("skill_view", '{"name": "both"}', (now - timedelta(days=1)).timestamp()),
    ])
    # 隐式加载发生得更早（5 天前），且时间串带 +0800 偏移（与审计库格式不同）
    older = (now - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%S+0800")
    uj = _usage_json(tmp_path, {
        "both": {"type": "flow", "load_count": 3, "last_loaded_at": older},
    })
    r = CuratorReflector(backend, str(skills_root), "agent-a",
                         audit_db_path=audit, usage_json_path=uj)

    usage = await r._count_skill_usage("both")
    assert usage["explicit"] == 1
    assert usage["implicit"] == 3
    assert usage["total"] == 4
    # 取较晚者 = 1 天前那次显式调用（不是 5 天前）
    last_dt = datetime.fromisoformat(usage["last_used"])
    assert last_dt.tzinfo is None          # 归一成本地朴素时间，避免混算 TypeError
    assert (now - last_dt).days == 1


@pytest.mark.asyncio
async def test_explicit_source_accepts_merged_tool_and_legacy_rows(backend, tmp_path):
    """显式那一源的两条来路（合并后 ``skill`` / 历史 ``skill_view``）都要认。

    合并工具的行**只在** ``action="view"`` 时算使用 —— 写动作（create /
    patch / archive）不是「用过这个技能」。历史行没有 ``action`` 字段，
    必须仍然算数（否则升级即冤判在用技能闲置）。
    """
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(str(skills_root), "merged")
    _make_skill(str(skills_root), "legacy")

    now = datetime.now()
    audit = _audit_db(tmp_path, [
        # 合并后：读 + 三种写（只有读算使用）
        ("skill", '{"action": "view", "name": "merged"}', (now - timedelta(hours=2)).timestamp()),
        ("skill", '{"action": "create", "name": "merged"}', (now - timedelta(hours=1)).timestamp()),
        ("skill", '{"action": "patch", "name": "merged"}', (now - timedelta(minutes=30)).timestamp()),
        ("skill", '{"action": "archive", "name": "merged"}', now.timestamp()),
        # 历史行（无 action 字段）
        ("skill_view", '{"name": "legacy"}', (now - timedelta(hours=3)).timestamp()),
    ])
    r = CuratorReflector(backend, str(skills_root), "agent-a",
                         audit_db_path=audit,
                         usage_json_path=str(tmp_path / "no-usage.json"))

    merged = r._count_explicit_views("merged")
    assert merged["total"] == 1, merged            # 三个写动作不计
    # last_used = 那唯一一次读（2 小时前），不是最后一条写（now）
    read_dt = datetime.fromisoformat(merged["last_used"])
    assert 1.9 < (now - read_dt).total_seconds() / 3600 < 2.1, merged

    legacy = r._count_explicit_views("legacy")
    assert legacy["total"] == 1, legacy


@pytest.mark.asyncio
async def test_implicit_only_older_than_idle_days_is_idle(backend, tmp_path):
    """隐式加载也有时效：40 天前加载过 ⇒ idle（带真实 last_used）。"""
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(str(skills_root), "stale-flow", age_days=40)

    audit = _audit_db(tmp_path, [])
    old = (datetime.now() - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%S+0800")
    uj = _usage_json(tmp_path, {
        "stale-flow": {"type": "flow", "load_count": 1, "last_loaded_at": old},
    })
    r = CuratorReflector(backend, str(skills_root), "agent-a",
                         audit_db_path=audit, usage_json_path=uj, idle_days=30)
    evals = {e.skill_name: e for e in await r._evaluate_skills()}
    assert evals["stale-flow"].recommendation == "idle"
    assert evals["stale-flow"].last_used


@pytest.mark.asyncio
async def test_corrupt_usage_json_is_unavailable_not_zero(backend, tmp_path):
    """损坏的 sidecar ⇒ 该源不可读（available 由审计库兜底），不炸。"""
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(str(skills_root), "x")
    bad = os.path.join(str(tmp_path), ".usage.json")
    with open(bad, "w", encoding="utf-8") as f:
        f.write("{not json")

    r = CuratorReflector(backend, str(skills_root), "agent-a",
                         audit_db_path=str(tmp_path / "no-audit.db"),
                         usage_json_path=bad)
    usage = await r._count_skill_usage("x")
    assert usage["available"] is False


# ═══════════════════════════════════════════════════════
# 4. run_feishu 接线（AST 源码断言，不触发重 import）
# ═══════════════════════════════════════════════════════

class TestRunFeishuImplicitLoadWiring:
    """注入点在 _process_message 里真的接了 on_inject（不只改了函数签名）。"""

    @classmethod
    def _src(cls) -> str:
        raw = (REPO / "src/shepherd/gateway/run_feishu.py").read_text(encoding="utf-8")
        tree = ast.parse(raw)
        proc = next(
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_process_message"
        )
        return ast.get_source_segment(raw, proc) or ""

    def test_flow_injection_passes_callback(self):
        src = self._src()
        assert "build_flow_instruction(" in src
        assert "on_inject=" in src

    def test_checklist_injection_passes_callback(self):
        src = self._src()
        assert "build_checklist_instruction(" in src

    def test_load_sink_records_implicit_load(self):
        full = (REPO / "src/shepherd/gateway/run_feishu.py").read_text(encoding="utf-8")
        assert "_usage_tracker.record_implicit_load(" in full


@pytest.mark.asyncio
async def test_audit_missing_makes_explicit_unknown_not_zero(backend, tmp_path):
    """严格语义：审计库读不到 ⇒ 显式调用是「未知」而非 0 ⇒ 不得判闲置。

    反例（宽松的 OR 语义会踩）：sidecar 可读但该技能零隐式加载 + 审计库不可读
    ⇒ 若按 OR 认为 available=True，就会把「显式调用未知」当成「从未使用」，
    把正在用的技能判成 idle 归档掉。
    """
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(str(skills_root), "maybe-used", age_days=400)

    uj = _usage_json(tmp_path, {})   # sidecar 可读，但无该技能条目
    r = CuratorReflector(backend, str(skills_root), "agent-a",
                         audit_db_path=str(tmp_path / "no-audit.db"),
                         usage_json_path=uj)
    usage = await r._count_skill_usage("maybe-used")
    assert usage["available"] is False
    evals = await r._evaluate_skills()
    assert evals and all(e.recommendation == "keep" for e in evals)
