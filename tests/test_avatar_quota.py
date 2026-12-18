"""C2 · 分身并发额度与挂起语义 · 验收单测 · Avatar concurrency quotas.

对应看板卡的 6 条验收标准：

1. 活跃数达上限时，新分身**不启动**（且**不得静默丢弃** —— 看得到它去哪了）
2. ⭐ **挂起的分身不计入活跃额度**（3 挂起 + 3 活跃 = 允许）
3. **全局上限生效**（跨本体合计超限时被拦）
4. **上限改配置即生效，无需改代码**（证明不是硬编码）
5. ⭐ **挂起超限时任务不丢**（回队列而非拒绝）
6. 回归：未超限的正常路径行为不变

设计依据 · Design:
  ``设计文档「本体身份与号数」``
  —— 附录 C.2 / C.3（v2.3 补入 · 用户拍板）

⚠️ 本文件的核心断言全部落在**「延后但不丢」**上：超限的唯一合法行为是
``outcome='deferred'`` + ``queue_entry`` 载荷 —— **没有 ``rejected`` 这种结果**。
"""

from __future__ import annotations

import ast
import inspect
import os
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from shepherd import config_loader
from shepherd.flow import avatar as AV
from shepherd.flow import db as flow_db
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(AV.__file__).resolve().parents[3]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")
LOCALES_DIR = FRAMEWORK_ROOT / "locales"

HOST = "agent-a"        # 本体 A
OTHER_HOST = "promo-sheep"   # 本体 B（全局上限要跨本体才测得出）


# ── helpers ──────────────────────────────────────────────────────────

def _raw(db_path: str, sql: str, params: tuple = ()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _write_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        yaml.safe_dump(data, f, allow_unicode=True)


def _limits(per_agent: int = 3, global_cap: int = 12, suspended: int = 20) -> AV.AvatarLimits:
    """显式上限（单测不依赖真实实例配置 · tests never touch the real instance）."""
    return AV.AvatarLimits(
        max_active_per_agent=per_agent,
        max_active_global=global_cap,
        max_suspended=suspended,
    )


def _source_strings(path: Path) -> set[str]:
    """源码**可执行部分**的字符串常量（排除 docstring）."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                doc_ids.add(id(body[0].value))
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and id(node) not in doc_ids
    }


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 flow.db + 临时 memory.db + 临时**配置根**（不碰生产实例）."""
    flow_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", flow_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_path)

    memory_path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", memory_path)
    MigrationRunner(db_path=memory_path, migrations_dir=MIGRATIONS_DIR).run_all()

    # 配置根：SHEPHERD_HOME 指向临时目录 → shared.yaml / profile.yaml 都从零开始
    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))

    flow_db.ensure_schema()
    return SimpleNamespace(
        flow=flow_path, memory=memory_path, home=home, tmp=tmp_path,
    )


# ── 验收 1 · 活跃达上限 → 新分身不启动，且看得到它去哪了 ──────────────

def test_active_quota_defers_new_avatar_visibly(env):
    """活跃数达上限 → 第 4 个**不启动**；返回值里能看到它去了哪里（不静默丢弃）."""
    lim = _limits(per_agent=3)
    admitted = [AV.acquire(HOST, session_id=f"s{i}", limits=lim, emit=False) for i in range(3)]
    assert [d.outcome for d in admitted] == [AV.OUTCOME_APPLIED] * 3
    assert [d.number for d in admitted] == [1, 2, 3]

    fourth = AV.acquire(HOST, session_id="s4", limits=lim, emit=False)

    assert fourth.outcome == AV.OUTCOME_DEFERRED      # 不启动
    assert fourth.granted() is False
    assert fourth.deferred() is True
    assert fourth.incarnation is None, "超限时不得留下「已启动」的实体"
    assert fourth.reason == AV.DEFER_ACTIVE_PER_AGENT
    assert fourth.active_count == 3 and fourth.limits.max_active_per_agent == 3

    # 「它去哪了」= 队列载荷完整（C3 拿它入库），而不是消失
    entry = fourth.queue_entry
    assert entry["kind"] == AV.QUEUE_KIND_ACQUIRE
    assert entry["agent"] == HOST
    assert entry["session_id"] == "s4"
    assert entry["deferred_reason"] == AV.DEFER_ACTIVE_PER_AGENT
    assert entry["requested_at"]

    # 落库：只有 3 条记录，未超发的分身**没有**偷偷插进去
    assert AV.count_active(HOST) == 3
    assert [r.number for r in AV.list_incarnations(HOST)] == [1, 2, 3]

    # 释放一个 → 立刻能进（额度是「会流动的」，不是死锁）
    assert AV.release(HOST, 1) is not None
    fifth = AV.acquire(HOST, session_id="s5", limits=lim, emit=False)
    assert fifth.outcome == AV.OUTCOME_APPLIED
    assert fifth.number == 4, "号数用完即弃：释放 1 号后新分身仍拿更大的号"


# ── 验收 2 · ⭐ 挂起不占活跃额度 ──────────────────────────────────────

def test_suspended_avatars_do_not_consume_active_quota(env):
    """3 个挂起 + 3 个活跃 = **允许**（挂起 = 一条记录，不是一个活着的进程）."""
    lim = _limits(per_agent=3)
    first_batch = [AV.acquire(HOST, session_id=f"a{i}", limits=lim, emit=False) for i in range(3)]
    assert all(d.outcome == AV.OUTCOME_APPLIED for d in first_batch)

    # 全部挂起（等审批）
    for d in first_batch:
        s = AV.suspend(HOST, d.number, note="等待人类审批", limits=lim, emit=False)
        assert s.outcome == AV.OUTCOME_APPLIED
        assert s.incarnation.state == AV.STATE_SUSPENDED

    assert AV.count_active(HOST) == 0, "挂起后必须让出并发额度"
    assert AV.count_suspended(HOST) == 3

    # 额度已空出 → 再开 3 个（这正是「挂起不占额度」的判据）
    second_batch = [AV.acquire(HOST, session_id=f"b{i}", limits=lim, emit=False) for i in range(3)]
    assert [d.outcome for d in second_batch] == [AV.OUTCOME_APPLIED] * 3

    # 6 条未闭合记录：3 挂起 + 3 活跃
    assert AV.count_active(HOST) == 3
    assert AV.count_suspended(HOST) == 3
    assert len(AV.list_incarnations(HOST, active_only=True)) == 6

    # 第 7 个仍然不行（活跃口径是 3，不是 6）
    seventh = AV.acquire(HOST, limits=lim, emit=False)
    assert seventh.outcome == AV.OUTCOME_DEFERRED
    assert seventh.reason == AV.DEFER_ACTIVE_PER_AGENT

    # 快照把两个口径分开报（挂起不混进活跃）
    snap = AV.quota_snapshot(HOST)
    assert snap["active_count"] == 3 and snap["suspended_count"] == 3


def test_resume_rechecks_quota(env):
    """唤醒挂起分身本质是**一次新的准入** —— 额度满时不许插队."""
    lim = _limits(per_agent=2)
    a = AV.acquire(HOST, limits=lim, emit=False)
    b = AV.acquire(HOST, limits=lim, emit=False)
    assert AV.suspend(HOST, a.number, limits=lim, emit=False).outcome == AV.OUTCOME_APPLIED

    # 补满活跃额度
    c = AV.acquire(HOST, limits=lim, emit=False)
    assert c.outcome == AV.OUTCOME_APPLIED and AV.count_active(HOST) == 2

    blocked = AV.resume(HOST, a.number, limits=lim, emit=False)
    assert blocked.outcome == AV.OUTCOME_DEFERRED
    assert blocked.reason == AV.DEFER_ACTIVE_PER_AGENT
    assert blocked.queue_entry["kind"] == AV.QUEUE_KIND_RESUME
    assert AV.get(HOST, a.number).state == AV.STATE_SUSPENDED, "推迟唤醒不得偷跑"

    # 让出一个位置 → 唤醒成功
    AV.release(HOST, b.number)
    ok = AV.resume(HOST, a.number, limits=lim, emit=False)
    assert ok.outcome == AV.OUTCOME_APPLIED
    assert AV.get(HOST, a.number).state == AV.STATE_ACTIVE
    assert AV.count_active(HOST) == 2


# ── 验收 3 · 全局上限（跨本体） ───────────────────────────────────────

def test_global_limit_blocks_across_hosts(env):
    """跨本体合计 ≤ 全局上限：第 3 个本体被拦，**且原因是全局**（不是它自己的）."""
    lim = _limits(per_agent=3, global_cap=2)
    assert AV.acquire(HOST, limits=lim, emit=False).outcome == AV.OUTCOME_APPLIED
    assert AV.acquire(OTHER_HOST, limits=lim, emit=False).outcome == AV.OUTCOME_APPLIED

    third = AV.acquire("third-sheep", limits=lim, emit=False)
    assert third.outcome == AV.OUTCOME_DEFERRED
    assert third.reason == AV.DEFER_ACTIVE_GLOBAL
    assert third.active_count == 0, "该本体自己一个都没有"
    assert third.active_global == 2, "拦住它的是**全局**计数"
    assert AV.count_active("third-sheep") == 0

    # 全局计数确实是跨本体的
    assert AV.count_active() == 2


def test_per_agent_limit_checked_before_global(env):
    """判定顺序：先本后全局 —— 报出的原因必须是**最贴近调用方**的那个."""
    lim = _limits(per_agent=1, global_cap=2)
    AV.acquire(HOST, limits=lim, emit=False)
    AV.acquire(OTHER_HOST, limits=lim, emit=False)

    again = AV.acquire(HOST, limits=lim, emit=False)
    assert again.outcome == AV.OUTCOME_DEFERRED
    assert again.reason == AV.DEFER_ACTIVE_PER_AGENT


# ── 验收 4 · 上限可配置（改配置即生效，无需改代码） ──────────────────

def test_limits_are_not_hardcoded_constants(env):
    """上限的单一真源是 ``config_loader.DEFAULT_CONFIG`` —— 模块里不另抄一份.

    ⚠️ 只比 **上限三元组**（``AV.CONFIG_KEYS``）：``flow.avatar`` 段里还有
    功能开关 ``enabled``（设计文档「功能开关规范」），它不属于上限，
    由 ``AV.load_enabled()`` 读、由 ``flow/avatar_lifecycle.py`` 消费。
    """
    assert AV.DEFAULT_AVATAR_LIMITS.to_dict() == {
        key: config_loader.DEFAULT_CONFIG["flow"]["avatar"][key]
        for key in AV.CONFIG_KEYS
    }
    assert AV.DEFAULT_AVATAR_LIMITS.to_dict() == {
        "max_active_per_agent": 3,   # 附录 C.3 ④ 的推荐值
        "max_active_global": 12,     # = 4 本体 × 3
        "max_suspended": 20,
    }

    # 改内置默认 → 模块派生出的默认立刻跟随（证明它是**派生**的，不是抄的）
    original = dict(config_loader.DEFAULT_CONFIG["flow"]["avatar"])
    config_loader.DEFAULT_CONFIG["flow"]["avatar"]["max_active_per_agent"] = 7
    try:
        assert AV._builtin_limits().max_active_per_agent == 7
    finally:
        config_loader.DEFAULT_CONFIG["flow"]["avatar"].update(original)


def test_instance_config_changes_take_effect_without_code_change(env):
    """实例层（shared.yaml）改上限 → **立刻生效**（没有缓存、无需改代码）."""
    lim_default = AV.load_limits(HOST)
    assert lim_default.max_active_global == 12, "内置默认 = 4 本体 × 3"

    _write_yaml(env.home / "shared.yaml", {"flow": {"avatar": {"max_active_global": 2}}})

    assert AV.load_limits(HOST).max_active_global == 2, "改配置即生效（不缓存）"

    assert AV.acquire(HOST, emit=False).outcome == AV.OUTCOME_APPLIED
    assert AV.acquire(OTHER_HOST, emit=False).outcome == AV.OUTCOME_APPLIED
    blocked = AV.acquire("third-sheep", emit=False)
    assert blocked.outcome == AV.OUTCOME_DEFERRED
    assert blocked.reason == AV.DEFER_ACTIVE_GLOBAL
    assert blocked.limits.max_active_global == 2

    # 运行中再收紧：不是「重启才生效」
    _write_yaml(env.home / "shared.yaml", {"flow": {"avatar": {"max_active_global": 1}}})
    assert AV.load_limits(HOST).max_active_global == 1


def test_profile_can_tune_per_agent_but_not_global(env):
    """Profile 层可调「每本体」；**全局上限只在实例层** —— 单本体不得改写全局."""
    _write_yaml(env.home / "shared.yaml", {"flow": {"avatar": {"max_active_global": 9}}})
    _write_yaml(
        env.home / "profiles" / HOST / "profile.yaml",
        {"flow": {"avatar": {"max_active_per_agent": 1, "max_suspended": 2,
                             "max_active_global": 99}}},
    )

    lim = AV.load_limits(HOST)
    assert lim.max_active_per_agent == 1, "Profile 可调每本体上限"
    assert lim.max_suspended == 2
    assert lim.max_active_global == 9, "全局上限只认实例层（99 必须被忽略）"

    # 行为随之改变：本体只能开 1 个
    assert AV.acquire(HOST, emit=False).outcome == AV.OUTCOME_APPLIED
    second = AV.acquire(HOST, emit=False)
    assert second.outcome == AV.OUTCOME_DEFERRED

    # 没配 Profile 的本体 → 实例层默认（不因缺文件而报错，也不假装有覆盖）
    assert AV.load_limits(OTHER_HOST).max_active_per_agent == 3


def test_invalid_limit_config_fails_loudly(env):
    """配置写错 → **报错**，不静默换个数字用（静默失败正是要消灭的病）."""
    _write_yaml(
        env.home / "profiles" / HOST / "profile.yaml",
        {"flow": {"avatar": {"max_active_per_agent": "three"}}},
    )
    with pytest.raises(ValueError) as excinfo:
        AV.load_limits(HOST)
    assert "max_active_per_agent" in str(excinfo.value)

    _write_yaml(
        env.home / "profiles" / HOST / "profile.yaml",
        {"flow": {"avatar": {"max_suspended": -1}}},
    )
    with pytest.raises(ValueError):
        AV.load_limits(HOST)


# ── 验收 5 · ⭐ 挂起超限：回队列而不是拒绝 ────────────────────────────

def test_suspended_overflow_defers_and_never_drops(env):
    """挂起数达上限 → 该任务**不进入挂起态**、**回队列等待**、写信号告警.

    判据（三条缺一不可）:
      - ``deferred``（不是 rejected —— 本模块根本没有「拒绝」这种结果）
      - ``queue_entry`` 保留任务归属（agent / 号数 / Story / 具现）
      - 告警信号留痕（信号写入 memory.db 的 ``shared_memories``）
    """
    lim = _limits(per_agent=3, global_cap=12, suspended=2)
    avatars = [AV.acquire(HOST, story_id="story-x", session_id=f"w{i}", limits=lim, emit=False)
               for i in range(3)]
    assert [AV.suspend(HOST, d.number, limits=lim, emit=False).outcome for d in avatars[:2]] \
        == [AV.OUTCOME_APPLIED] * 2
    assert AV.count_suspended(HOST) == 2

    third = avatars[2]
    overflow = AV.suspend(HOST, third.number, limits=lim, emit=True)   # 真实写信号

    assert overflow.outcome == AV.OUTCOME_DEFERRED
    assert overflow.reason == AV.DEFER_SUSPENDED
    assert overflow.outcome != "rejected", "挂起超限绝不能用「拒绝」实现"
    assert overflow.suspended_count == 2 and overflow.limits.max_suspended == 2

    # 任务不丢：载荷完整（agent + 号数 + Story + 具现）
    entry = overflow.queue_entry
    assert entry["kind"] == AV.QUEUE_KIND_SUSPEND
    assert entry["agent"] == HOST
    assert entry["number"] == third.number
    assert entry["story_id"] == "story-x"
    assert entry["session_id"] == "w2"
    assert entry["deferred_reason"] == AV.DEFER_SUSPENDED

    # 记录**没被删、也没被改成挂起**（挂起名额是硬约束，不许超发）
    kept = AV.get(HOST, third.number)
    assert kept is not None and kept.is_open(), "任务记录必须还在（延后 ≠ 丢失）"
    assert kept.state == AV.STATE_ACTIVE
    assert AV.count_suspended(HOST) == 2

    # 告警信号留痕（复用共享记忆通路，与 B 类审批同一条）
    assert overflow.signal_id, "推迟必须写信号告警"
    rows = _raw(env.memory,
                "SELECT predicate, object, scope FROM shared_memories WHERE predicate = ?",
                (AV.PREDICATE_AVATAR_QUOTA,))
    assert len(rows) == 1
    assert rows[0]["scope"] == f"agent:{HOST}"
    assert "suspended_quota" in rows[0]["object"]

    # 腾出一个挂起名额 → 同一个任务重试即成功（这就是「延后但不丢」的闭环）
    AV.release(HOST, avatars[0].number)
    retry = AV.suspend(HOST, third.number, limits=lim, emit=False)
    assert retry.outcome == AV.OUTCOME_APPLIED
    assert AV.get(HOST, third.number).state == AV.STATE_SUSPENDED


def test_active_quota_deferral_also_emits_signal(env):
    """活跃超限同样要「看得见」：日志 + 信号（不静默）."""
    lim = _limits(per_agent=1)
    AV.acquire(HOST, limits=lim, emit=False)
    blocked = AV.acquire(HOST, limits=lim, emit=True)

    assert blocked.outcome == AV.OUTCOME_DEFERRED
    assert blocked.signal_id
    rows = _raw(env.memory, "SELECT object FROM shared_memories WHERE predicate = ?",
                (AV.PREDICATE_AVATAR_QUOTA,))
    assert len(rows) == 1
    assert AV.DEFER_ACTIVE_PER_AGENT in rows[0]["object"]


def test_signal_failure_does_not_change_verdict(env, monkeypatch):
    """告警是通知层：写失败也**不改判定结果**（判定由返回值承担）."""
    # 让信号层真的失败：指向一个不存在的目录（sqlite 打不开库）
    monkeypatch.setattr(AV, "_memory_db_path", lambda: "/nonexistent-dir/memory.db")

    lim = _limits(per_agent=1)
    AV.acquire(HOST, limits=lim, emit=False)
    blocked = AV.acquire(HOST, limits=lim, emit=True)

    assert blocked.outcome == AV.OUTCOME_DEFERRED   # 判定不受影响
    assert blocked.signal_id == "", "写失败 → 空信号 id（不是假 id）"
    assert blocked.queue_entry["deferred_reason"] == AV.DEFER_ACTIVE_PER_AGENT


# ── 验收 6 · 回归：未超限路径行为不变 ────────────────────────────────

def test_normal_path_behaviour_unchanged(env):
    """额度充足时：启动 → 挂起 → 唤醒 → 释放，全部 ``applied``，号数语义不变."""
    lim = _limits(per_agent=3)
    d = AV.acquire(HOST, story_id="story-a", session_id="sess-a", limits=lim, emit=False)
    assert d.outcome == AV.OUTCOME_APPLIED and d.number == 1
    assert d.incarnation.state == AV.STATE_ACTIVE
    assert d.incarnation.story_id == "story-a" and d.incarnation.session_id == "sess-a"

    assert AV.suspend(HOST, 1, limits=lim, emit=False).outcome == AV.OUTCOME_APPLIED
    assert AV.resume(HOST, 1, limits=lim, emit=False).outcome == AV.OUTCOME_APPLIED

    # 幂等：重复挂起 / 重复唤醒 / 唤醒已结束的分身 → noop（不是错误，也不是新动作）
    assert AV.suspend(HOST, 1, limits=lim, emit=False).outcome == AV.OUTCOME_APPLIED
    assert AV.suspend(HOST, 1, limits=lim, emit=False).outcome == AV.OUTCOME_NOOP
    assert AV.resume(HOST, 1, limits=lim, emit=False).outcome == AV.OUTCOME_APPLIED
    assert AV.resume(HOST, 1, limits=lim, emit=False).outcome == AV.OUTCOME_NOOP

    AV.release(HOST, 1)
    assert AV.suspend(HOST, 1, limits=lim, emit=False).outcome == AV.OUTCOME_NOOP
    assert AV.resume(HOST, 1, limits=lim, emit=False).outcome == AV.OUTCOME_NOOP
    assert AV.get(HOST, 1).state == AV.STATE_RELEASED
    assert AV.count_active(HOST) == 0

    # 不存在的号数 → fail loudly（调用方 bug 不得静默）
    with pytest.raises(ValueError):
        AV.suspend(HOST, 999, limits=lim, emit=False)
    with pytest.raises(ValueError):
        AV.resume(HOST, 999, limits=lim, emit=False)
    with pytest.raises(ValueError):
        AV.acquire("", limits=lim, emit=False)
    with pytest.raises(ValueError):
        AV.acquire(HOST, scope="telepathy", limits=lim, emit=False)
    with pytest.raises(ValueError):
        AV.suspend(HOST, True, limits=lim, emit=False)   # bool 不是号数


def test_c1_semantics_survive(env):
    """C1 的号数与归属语义**一字不改**地继续成立（额度只在上面加了一层）."""
    a1 = AV.allocate(HOST)                       # 低层分配器不受额度影响
    a2 = AV.allocate(HOST)
    assert (a1.number, a2.number) == (1, 2)
    assert not AV.is_avatar_name(AV.display_name(HOST))
    assert AV.number_of(a1.name) == 1

    # 低层 allocate **从不因额度拒绝**（额度是 acquire 的职责）
    lim = _limits(per_agent=1)
    for _ in range(5):
        AV.allocate(HOST)
    assert AV.count_active(HOST) == 7, "allocate 只管号数，不设上限"
    assert AV.acquire(HOST, limits=lim, emit=False).outcome == AV.OUTCOME_DEFERRED

    # 归属仍可查
    assert AV.lookup(1)[0].agent == HOST


def test_state_invariant_released_iff_ended(env):
    """不变式：``state='released'`` ⟺ ``ended_at IS NOT NULL``（两个维度不许打架）."""
    lim = _limits()
    d = AV.acquire(HOST, limits=lim, emit=False)
    AV.suspend(HOST, d.number, limits=lim, emit=False)
    AV.release(HOST, d.number)

    rows = _raw(env.flow, "SELECT number, state, ended_at FROM avatar_incarnations")
    assert [(r["number"], r["state"], bool(r["ended_at"])) for r in rows] == [(1, "released", True)]
    assert AV.get(HOST, 1).is_active() is False
    assert AV.get(HOST, 1).is_suspended() is False


def test_legacy_rows_without_state_column_are_backfilled(env, monkeypatch):
    """C1 时代的老库：补列 + **回填终态** —— 已结束的行不得被算成活跃（否则额度凭空占满）."""
    legacy = str(env.tmp / "legacy-flow.db")
    conn = sqlite3.connect(legacy)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            "CREATE TABLE avatar_incarnations ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT NOT NULL, number INTEGER NOT NULL,"
            " story_id TEXT NOT NULL DEFAULT '', session_id TEXT NOT NULL DEFAULT '',"
            " scope TEXT NOT NULL DEFAULT 'internal', flute_conv_id TEXT NOT NULL DEFAULT '',"
            " started_at TEXT NOT NULL DEFAULT (datetime('now','localtime')), ended_at TEXT,"
            " end_reason TEXT NOT NULL DEFAULT '', UNIQUE(agent, number))"
        )
        conn.execute("INSERT INTO avatar_incarnations (agent, number, ended_at) VALUES (?, 1, '2026-09-13 10:00:00')", (HOST,))
        conn.execute("INSERT INTO avatar_incarnations (agent, number) VALUES (?, 2)", (HOST,))
        conn.commit()
    finally:
        conn.close()

    conn = sqlite3.connect(legacy)
    conn.row_factory = sqlite3.Row
    try:
        flow_db._ensure_avatar_state_column(conn)
        conn.commit()
        states = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT number, state, ended_at FROM avatar_incarnations")}
    finally:
        conn.close()

    assert states[1][0] == "released", "有「止」的老行必须回填为 released"
    assert states[2][0] == "active"

    # 端到端：老库上跑 **ensure_schema()** 必须整体成功
    # （踩过的坑：idx_av_state 若写进 executescript，老库会炸 no such column: state
    #   —— CREATE TABLE IF NOT EXISTS 不补列，索引语句却立刻引用它）
    monkeypatch.setattr(flow_db, "DB_PATH", legacy)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", legacy)
    flow_db.ensure_schema(check_baseline=False)
    flow_db.ensure_schema(check_baseline=False)  # 幂等
    indexes = {r["name"] for r in _raw(legacy, "PRAGMA index_list(avatar_incarnations)")}
    assert "idx_av_state" in indexes, "补列之后必须建好状态索引"
    assert AV.count_active(HOST) == 1, "老库里那条活跃行才是额度占用（1 条 = 号数 2）"
    assert AV.count_suspended(HOST) == 0
    assert [r.state for r in AV.list_incarnations(HOST)] == [AV.STATE_RELEASED, AV.STATE_ACTIVE]
    # 幂等：再跑一遍不报错、不重复（与 ensure_schema 同约定：连接需带 Row 工厂）
    conn = sqlite3.connect(legacy)
    conn.row_factory = sqlite3.Row
    try:
        flow_db._ensure_avatar_state_column(conn)
        conn.commit()
    finally:
        conn.close()


# ── 并发 ─────────────────────────────────────────────────────────────

def test_quota_is_atomic_under_concurrency(env):
    """12 线程同时抢 3 个名额：**恰好 3 个成立**，其余全部 deferred —— 绝不超发.

    这不是「应用层时序运气好」：判定与分配在**同一个 BEGIN IMMEDIATE 写事务**里，
    由 SQLite 串行化。若拆成两段（先数后插），就会出现双双放行的超发。
    """
    lim = _limits(per_agent=3)
    n_threads = 12
    barrier = threading.Barrier(n_threads)
    results: list[AV.QuotaDecision] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(tid: int) -> None:
        try:
            barrier.wait(timeout=30)
            got = AV.acquire(HOST, session_id=f"c{tid}", limits=lim, emit=False)
            with lock:
                results.append(got)
        except Exception as exc:  # noqa: BLE001 - 汇总后统一断言
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)

    assert not errors, f"并发准入报错（锁等待/事务失效）：{errors}"
    applied = [d for d in results if d.outcome == AV.OUTCOME_APPLIED]
    deferred = [d for d in results if d.outcome == AV.OUTCOME_DEFERRED]

    assert len(applied) == 3, f"超发！成立 {len(applied)} 个：{[d.number for d in applied]}"
    assert len(deferred) == n_threads - 3
    assert sorted(d.number for d in applied) == [1, 2, 3]

    # 落库与返回值一致（没有「判定说没超，库里却多了一条」）
    assert AV.count_active(HOST) == 3
    assert [r["number"] for r in _raw(
        env.flow, "SELECT number FROM avatar_incarnations WHERE agent = ? ORDER BY number", (HOST,)
    )] == [1, 2, 3]
    assert all(d.queue_entry["session_id"] for d in deferred)
    assert {d.reason for d in deferred} == {AV.DEFER_ACTIVE_PER_AGENT}


def test_acquire_uses_single_write_transaction(env):
    """准入走**单一写事务**（判定 + 分配原子化），不是「先查后写」的竞态窗口."""
    src = inspect.getsource(AV.acquire)
    assert "BEGIN IMMEDIATE" in src
    assert "_conn=conn" in src, "分配必须在准入自己的事务里完成"
    assert "load_limits" in src, "上限必须来自配置（不硬编码）"

    alloc_src = inspect.getsource(AV.allocate)
    assert "_conn" in alloc_src and "owns_conn" in alloc_src


# ── 边界 · 不做的事 ──────────────────────────────────────────────────

def test_c2_does_not_implement_the_queue(env):
    """C2 **只做额度判断**：不落队列、不提升（那是 C3）——
    所以模块里不出现队列表，也不出现「队列提升」的写操作。"""
    strings = _source_strings(Path(AV.__file__))
    for forbidden in ("avatar_queue", "pending_avatars", "promote_queue", "queue_position"):
        for s in strings:
            assert forbidden not in s, f"C2 不得实现队列（命中 {forbidden!r}：{s!r}）"

    # 载荷里只有「要排队」这个事实，没有「队列位置/提升」这类 C3 状态
    lim = _limits(per_agent=1)
    AV.acquire(HOST, limits=lim, emit=False)
    entry = AV.acquire(HOST, limits=lim, emit=False).queue_entry
    assert set(entry) == {
        "kind", "agent", "number", "story_id", "session_id", "scope",
        "flute_conv_id", "deferred_reason", "requested_at",
    }


def test_c1_guard_still_holds(env):
    """C1 的守界线不变：本模块对既有具现/脉络表仍是**只读引用口径**（不写它们）."""
    strings = _source_strings(Path(AV.__file__))
    for forbidden in ("story_session_bindings", "sessions", "runtime.db", "memory_cursors"):
        for s in strings:
            assert forbidden not in s, f"模块不得触碰 {forbidden!r}（命中：{s!r}）"


def test_locale_keys_exist_in_both_languages(env):
    """告警文案中英双语齐备（缺失即回退键名 —— 那等于没写文案）."""
    def flatten(node, prefix=""):
        out = set()
        if isinstance(node, dict):
            for k, v in node.items():
                out |= flatten(v, f"{prefix}{k}.")
        else:
            out.add(prefix.rstrip("."))
        return out

    zh = flatten(yaml.safe_load((LOCALES_DIR / "zh.yaml").read_text(encoding="utf-8")))
    en = flatten(yaml.safe_load((LOCALES_DIR / "en.yaml").read_text(encoding="utf-8")))
    for key in ("avatar.signal_deferred", "avatar.reason_unknown"):
        assert key in zh and key in en, f"缺少文案：{key}"
    for reason in AV._REASON_KEYS.values():
        assert reason in zh and reason in en, f"缺少文案：{reason}"

    # 文案里不得出现「拒绝」——超限的语义是「回队列等待」
    section = (LOCALES_DIR / "zh.yaml").read_text(encoding="utf-8").split("\navatar:\n")
    assert len(section) == 2, "zh.yaml 必须有 avatar: 段"
    assert "拒绝" not in section[1].split("\n#")[0]
