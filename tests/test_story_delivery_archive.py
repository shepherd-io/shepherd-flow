"""🗄️ D4 · 一次性 Story「交付后自动归档」· 验收单测 · Auto-archive on delivery.

对应看板卡 ``t_xxxxxxxx`` 的 3 条验收标准：

1. 一次性 Story **交付（含失败交付）** → ``status='archived'`` + ``archived_at`` 非空
   （依据：**「交付 ≠ 成功」**——失败也是交付，否则失败的唤醒永不结束）
2. **人类创建 / 循环 Story（``singleton`` / ``window``）不归档**（逐一断言，保持现状）
3. 回归：全量单测通过（本文件只补第 1、2 条的证据）

设计依据 · Design:

  ``设计文档「具现线程模型」``
  —— §三「归属决定归档」+ §四 理由 4（**把归档接回因果链**：一次唤醒 → 交付结束
  是唤醒模型的**必然终点**，于是归档有了必然触发点）+ §六 缺口 2（**判据是两个维度**：
  创建归属 × 绑定模式，单看创建归属不够）
  ``…-v1.7.md`` §二（循环 Story：**365 天 = 一条 Story + 365 条轮次**，不随轮次归档）
  ``…-v1.9.md`` §一（``archived_at`` 只在显式置 ``status='archived'`` 时写入
  ⇒ 是「接一个触发点」，不是重新设计生命周期）
  前序卡：D1 ``t_xxxxxxxx``（唤醒入口 ``wake`` / ``deliver``）· D3 ``t_xxxxxxxx``
  （创建归属 ``created_by_incarnation``）

⚠️ 与 D1 同一条纪律：**「模块做完了但没人调用」**已经出现过三次 ——
   所以「交付时真的走到归档」必须有断言盯着（本文件末尾的 AST 级接线断言）。

术语以团队术语表为准（**具现**，不写「具象」）。
"""

from __future__ import annotations

import ast
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

import shepherd.flow.db as flow_db
from shepherd.cron import scheduler as S
from shepherd.cron import story_carrier as C
from shepherd.flow import avatar as AV
from shepherd.flow import avatar_lifecycle as AL
from shepherd.flow import avatar_wake as W
from shepherd.flow import trigger as T
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(AV.__file__).resolve().parents[3]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")
WAKE_PY = Path(W.__file__)
DB_PY = Path(flow_db.__file__)
CARRIER_PY = Path(C.__file__)

HOST = "agent-a"
FLOW = "coding-flow"
#: 「未来接线形态」的具现编号（定时路径接上唤醒入口后，这里会是真的号数）
INCARNATION = "agent-a#7"


# ── helpers ──────────────────────────────────────────────────────────

def _raw(db_path: str, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _story_row(env, story_id: str) -> sqlite3.Row:
    rows = _raw(env.flow, "SELECT * FROM flow_stories WHERE id = ?", (story_id,))
    assert rows, f"story {story_id} not found"
    return rows[0]


def _mk_story(created_by: str, *, source_type: str = T.SOURCE_CRON, title: str = "交付归档用例") -> str:
    """经**唯一入口** ``trigger_story`` 建一条 Story（创建归属机械解析 —— D3 的口径）."""
    return T.trigger_story(T.StoryTrigger(
        source_type=source_type,
        title=title,
        assignee=HOST,
        created_by_incarnation=created_by,
    )).story_id


def _mk_job(job_id: str, **kw) -> dict:
    """登记一条定时任务（默认 agent 参与 + Flow 引用 + 单例 Story 绑定）."""
    params = dict(
        name=f"测试 {job_id}",
        schedule="* * * * *",
        job_type="agent",
        owner=HOST,
        created_by="cli:tester",
        participation="agent",
        agent_segment="整理并输出结论",
        prompt="把上游产物整理成一句话结论",
    )
    params.update(kw)
    return S.create_job(job_id=job_id, **params)


def _calls_inside(path: Path, func_name: str, attr_name: str) -> bool:
    """``func_name`` 的函数体内是否**真的调用了** ``attr_name``（AST 级断言，防注释骗过）."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != func_name:
            continue
        for inner in ast.walk(node):
            if not isinstance(inner, ast.Call):
                continue
            func = inner.func
            if isinstance(func, ast.Attribute) and func.attr == attr_name:
                return True
            if isinstance(func, ast.Name) and func.id == attr_name:
                return True
    return False


def _boom(*args, **kwargs):
    raise RuntimeError("boom")


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate_toggle_freeze():
    """开关冻结是**模块级全局** → 用例之间必须清空（否则污染下一个用例）."""
    AL.clear_toggle_freeze()
    yield
    AL.clear_toggle_freeze()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """独立 flow.db / runtime.db / memory.db（**不碰生产实例**）."""
    flow_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", flow_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_path)

    memory_path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", memory_path)
    MigrationRunner(db_path=memory_path, migrations_dir=MIGRATIONS_DIR).run_all()

    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(tmp_path / "runtime.db"))
    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))

    flow_db.ensure_schema()
    S.ensure_schema()
    return SimpleNamespace(flow=flow_path, memory=memory_path, tmp=tmp_path)


# ══════════════════════════════════════════════════════════════════════
# 验收 1 · 一次性 Story 交付后归档（含**失败交付**）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion1OneShotStoryArchivesOnDelivery:

    def test_incarnation_created_story_is_archived_when_delivered(self, env):
        """⭐ 具现创建的 Story：**交付时**（不是你手动归档）就了结."""
        story_id = _mk_story(INCARNATION)
        assert _story_row(env, story_id)["created_by_incarnation"] == INCARNATION

        awakening = W.wake(W.WAKER_CRON, "job-wired", agent=HOST, story_id=story_id)
        W.deliver(awakening)

        row = _story_row(env, story_id)
        assert row["status"] == "archived"
        assert row["archived_at"], (
            "归档时间戳必须写入 —— 它是「什么时候被了结的」，不是「到终态的时间」"
        )

    def test_failed_delivery_also_archives(self, env):
        """**交付 ≠ 成功**（术语表 §9）：失败也是交付 —— 否则失败的唤醒永不结束."""
        story_id = _mk_story(INCARNATION)

        awakening = W.wake(W.WAKER_CRON, "job-wired", agent=HOST, story_id=story_id)
        W.deliver(awakening, failed=True)

        row = _story_row(env, story_id)
        assert row["status"] == "archived"
        assert row["archived_at"]

    def test_per_run_cron_story_is_archived_when_delivered(self, env):
        """定时路径：``per_run``（一次性）→ 交付后归档（走**真的**载体解析 + 唤醒入口）."""
        job = _mk_job("one-shot", flow=FLOW, story_binding="per_run")
        binding = C.resolve_story(job, run_marker="run-1")
        assert _story_row(env, binding.story_id)["created_by_incarnation"] == T.CREATOR_TIMER

        awakening = W.wake(W.WAKER_CRON, job["id"], agent=HOST, story_id=binding.story_id)
        W.deliver(awakening)

        row = _story_row(env, binding.story_id)
        assert row["status"] == "archived"
        assert row["archived_at"]

    def test_repeat_delivery_does_not_refresh_the_timestamp(self, env):
        """幂等：重复交付不刷新 ``archived_at``（那时间戳是「被了结的时刻」）."""
        story_id = _mk_story(INCARNATION)
        awakening = W.wake(W.WAKER_CRON, "job-wired", agent=HOST, story_id=story_id)

        W.deliver(awakening)
        first = _story_row(env, story_id)["archived_at"]
        W.deliver(awakening)

        assert _story_row(env, story_id)["archived_at"] == first

    def test_archive_still_happens_when_the_end_path_breaks(self, env, monkeypatch):
        """收尾动作炸了：**交付已经发生** → Story 照样了结（否则又是「没人归档」那一个病）.

        契约不变：``deliver`` 仍然不抛、失败时返回空列表。
        """
        story_id = _mk_story(INCARNATION)
        awakening = W.wake(W.WAKER_CRON, "job-wired", agent=HOST, story_id=story_id)
        monkeypatch.setattr(AL, "on_session_end", _boom)

        assert W.deliver(awakening) == []
        assert _story_row(env, story_id)["status"] == "archived"

    def test_archive_failure_never_breaks_the_delivery(self, env, monkeypatch):
        """归档是**收尾**：它失败不得连累交付（额度照常释放）—— 也绝不抛."""
        story_id = _mk_story(INCARNATION)
        awakening = W.wake(W.WAKER_CRON, "job-wired", agent=HOST, story_id=story_id)
        monkeypatch.setattr(flow_db, "auto_archive_delivered_story", _boom)

        ended = W.deliver(awakening)

        assert ended, "交付必须真的走到结束路径（号数 / 额度释放不因归档失败而搁置）"
        assert _story_row(env, story_id)["status"] != "archived"

    def test_missing_story_never_raises(self, env):
        """Story 不存在（已被删除 / 传入的是别的东西）→ 不动、不抛."""
        awakening = W.wake(W.WAKER_CRON, "job-wired", agent=HOST, story_id="story-does-not-exist")
        W.deliver(awakening)


# ══════════════════════════════════════════════════════════════════════
# 验收 2 · **不触发**：人类创建 ｜ 循环 Story（singleton / window）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion2NotTriggered:

    def test_human_created_story_stays_open(self, env):
        """人类侧**保持现状**：仍显式归档（v1.3 §二「两条通道不交叉」）."""
        story_id = _mk_story(T.CREATOR_HUMAN, source_type=T.SOURCE_HUMAN)

        awakening = W.wake(W.WAKER_CRON, "job-wired", agent=HOST, story_id=story_id)
        W.deliver(awakening)

        row = _story_row(env, story_id)
        assert row["status"] != "archived"
        assert not row["archived_at"]

    def test_singleton_story_is_not_archived(self, env):
        """循环 Story（``singleton``）：**长存复用** —— 365 天一条，不随单次交付归档."""
        job = _mk_job("daily-ops", flow=FLOW)          # flow ⇒ 默认 singleton
        first = C.resolve_story(job, run_marker="run-1")
        second = C.resolve_story(job, run_marker="run-2")
        assert first.story_id == second.story_id, "单例必须复用同一条 Story"

        awakening = W.wake(W.WAKER_CRON, job["id"], agent=HOST, story_id=first.story_id)
        W.deliver(awakening)

        row = _story_row(env, first.story_id)
        assert row["status"] != "archived", "循环 Story 被归档 ⇒ 载体没了，下一轮无脉络可载"
        assert not row["archived_at"]

    def test_window_story_is_not_archived(self, env):
        """循环 Story（``window``）：窗口内复用同一轮，同样不随单次交付归档."""
        job = _mk_job("weekly-report", flow=FLOW, story_binding="window", story_window="week")
        binding = C.resolve_story(job)

        awakening = W.wake(W.WAKER_CRON, job["id"], agent=HOST, story_id=binding.story_id)
        W.deliver(awakening)

        row = _story_row(env, binding.story_id)
        assert row["status"] != "archived"
        assert not row["archived_at"]

    def test_unregistered_creator_is_not_archived(self, env):
        """未登记（``agent-tool`` / ``flute-request`` 此刻拿不到具现编号）→ **保守不动**."""
        story_id = _mk_story("", source_type=T.SOURCE_AGENT_TOOL)
        assert _story_row(env, story_id)["created_by_incarnation"] == ""

        awakening = W.wake(W.WAKER_CRON, "job-wired", agent=HOST, story_id=story_id)
        W.deliver(awakening)

        row = _story_row(env, story_id)
        assert row["status"] != "archived"
        assert not row["archived_at"]

    def test_unreadable_probe_stays_conservative(self, env, monkeypatch):
        """判据读不到（绑定库挂了）→ **不归档**（误归档一条在复用的 Story 更贵），但不静默."""
        story_id = _mk_story(T.CREATOR_TIMER)
        monkeypatch.setattr(C, "is_recurring_story", _boom)

        awakening = W.wake(W.WAKER_CRON, "job-wired", agent=HOST, story_id=story_id)
        W.deliver(awakening)   # 不抛

        assert _story_row(env, story_id)["status"] != "archived"


# ══════════════════════════════════════════════════════════════════════
# 判据表 · 「创建归属 × 是否循环」两个维度（决策的唯一实现点）
# ══════════════════════════════════════════════════════════════════════

class TestDecisionTable:

    @pytest.mark.parametrize("creator,recurring,expected", [
        # ① 人类 / 未登记 → 永远不自动归档
        (T.CREATOR_HUMAN, False, ""),
        (T.CREATOR_HUMAN, True, ""),
        (T.CREATOR_HUMAN, None, ""),
        ("HUMAN", None, ""),                      # 大小写不敏感
        ("", False, ""),
        ("", True, ""),
        ("", None, ""),
        # ② 循环 Story → 不归档（复用是更强的约束，优先于「一次性」）
        (T.CREATOR_TIMER, True, ""),
        (INCARNATION, True, ""),
        # ③ 具现创建 → 交付即归档（无论绑定模式判得出来与否）
        (INCARNATION, False, flow_db.ARCHIVE_REASON_INCARNATION),
        (INCARNATION, None, flow_db.ARCHIVE_REASON_INCARNATION),
        # ④ 定时创建 + **确知**一次性（per_run）→ 归档
        (T.CREATOR_TIMER, False, flow_db.ARCHIVE_REASON_TIMER_ONESHOT),
        # ⑤ 定时创建但判不出来 → 保守不动
        (T.CREATOR_TIMER, None, ""),
    ])
    def test_decision_table(self, creator, recurring, expected):
        assert flow_db.auto_archive_reason(creator, recurring=recurring) == expected

    def test_non_incarnation_markers_are_never_treated_as_incarnations(self):
        """``<agent>#<N>`` 才是具现编号 —— 别的形态不得混进「具现创建」那一支."""
        assert not flow_db.is_incarnation_creator(T.CREATOR_HUMAN)
        assert not flow_db.is_incarnation_creator(T.CREATOR_TIMER)
        assert not flow_db.is_incarnation_creator("")
        assert not flow_db.is_incarnation_creator("agent-a#")
        assert not flow_db.is_incarnation_creator("agent-a#x")
        assert flow_db.is_incarnation_creator(INCARNATION)


# ══════════════════════════════════════════════════════════════════════
# 循环 Story 探针 · 绑定模式是 cron 侧的概念（flow 层只问是/否）
# ══════════════════════════════════════════════════════════════════════

class TestRecurringProbe:

    def test_singleton_probe_is_true(self, env):
        job = _mk_job("daily-ops", flow=FLOW)
        binding = C.resolve_story(job, run_marker="run-1")
        assert C.is_recurring_story(binding.story_id) is True

    def test_window_probe_is_true(self, env):
        job = _mk_job("weekly-report", flow=FLOW, story_binding="window", story_window="week")
        binding = C.resolve_story(job)
        assert C.is_recurring_story(binding.story_id) is True

    def test_per_run_probe_is_false(self, env):
        job = _mk_job("one-shot", flow=FLOW, story_binding="per_run")
        binding = C.resolve_story(job, run_marker="run-1")
        assert C.is_recurring_story(binding.story_id) is False

    def test_probe_without_a_binding_record_is_none(self, env):
        """查无绑定记录 = **判不出来**（不是「一次性」）—— 两者必须可区分."""
        story_id = _mk_story(INCARNATION)
        assert C.is_recurring_story(story_id) is None
        assert C.is_recurring_story("") is None

    def test_probe_reads_the_binding_table_by_story(self, env):
        """按 story_id 反查（``idx_csb_story`` 索引正是为此存在）—— 不是全表扫描."""
        job = _mk_job("daily-ops", flow=FLOW)
        binding = C.resolve_story(job, run_marker="run-1")
        rows = _raw(env.tmp / "runtime.db",
                    "SELECT mode FROM cron_story_bindings WHERE story_id = ?",
                    (binding.story_id,))
        assert [r["mode"] for r in rows] == ["singleton"]


# ══════════════════════════════════════════════════════════════════════
# 接线断言 · 防「孤儿能力」（做完了但没人调用）
# ══════════════════════════════════════════════════════════════════════

class TestWiring:

    def test_deliver_really_calls_the_archive_step(self):
        """⭐ 交付路径**真的走归档**（AST 级，不是「函数存在」）."""
        assert _calls_inside(WAKE_PY, "deliver", "_auto_archive_delivered_story"), (
            "deliver 内没有归档调用 —— 那正是「归档没人管」这一个病换了件衣服"
        )

    def test_archive_reuses_the_existing_primitive(self):
        """执行点调**现成** ``archive_story``（不是重造归档逻辑，v1.9 §一）."""
        assert _calls_inside(DB_PY, "auto_archive_delivered_story", "archive_story")

    def test_status_semantics_are_untouched(self):
        """❌ 不改 ``status`` 语义：归档层不得自己写 SQL.

        ``archived`` 只能是 ``archive_story`` / ``update_story_status`` 的产物、
        是 ``status`` 的一个取值 —— 不是独立维度（卡里的约束）。
        """
        for path in (WAKE_PY, CARRIER_PY):
            source = path.read_text(encoding="utf-8")
            assert "UPDATE flow_stories" not in source, f"{path.name} 自己写了 status SQL"
