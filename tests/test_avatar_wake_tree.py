"""🌳 D6 · 唤醒源树上限：深度 / 宽度 / 轮次 · 验收单测 · Wake-tree limits.

对应看板卡 ``t_xxxxxxxx`` 的 3 条验收标准：

1. **深度 / 宽度 / 轮次三个维度各有上限**，且**可配置**（改配置即生效，不改代码）
2. **超限 → 明确失败 + 落记录**（可查；**绝不静默**）
3. 回归：全量单测通过（本文件之外的行为不变）

设计依据 · Design:
  ``设计文档「具现线程模型」`` §四
    —— 「每个具现都有唯一的唤醒源 ⇒ 唤醒源构成一棵树 = 溯源链 = 审计骨架」
  ``设计文档「具现术语表」`` §12 —— 「仍需上限（深度 / 宽度 / 轮次）」
  ``设计文档「具现线程模型」`` §三 **D6**
  ``设计文档「具现线程模型」`` §二 —— 一轮 = 一次唤醒
  前序卡：D1（唤醒入口）· D2（接线收窄）

⚠️ 本卡与 D4 并行（D4 改 ``deliver`` 的归档路径）—— 本文件**不碰**归档，
   只盯树；两者共用 ``avatar_wake_deliver`` 之外互不重叠。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from shepherd import config_loader
from shepherd.flow import avatar as AV
from shepherd.flow import avatar_lifecycle as AL
from shepherd.flow import avatar_wake as W
from shepherd.flow import avatar_wake_tree as T
from shepherd.flow import db as flow_db
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(AV.__file__).resolve().parents[3]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")

HOST = "agent-a"
OTHER_HOST = "promo-sheep"
FLAG = "flow.avatar.enabled"


# ── helpers ──────────────────────────────────────────────────────────

def _limits(per_agent: int = 3, global_cap: int = 12, suspended: int = 20) -> AV.AvatarLimits:
    """C2 额度上限（显式注入 · 单测不依赖真实实例配置）."""
    return AV.AvatarLimits(
        max_active_per_agent=per_agent,
        max_active_global=global_cap,
        max_suspended=suspended,
    )


def _tree(depth: int = 5, width: int = 5, rounds: int = 25) -> W.WakeTreeLimits:
    """唤醒源树上限（显式注入 · 单测不依赖真实实例配置）."""
    return W.WakeTreeLimits(max_depth=depth, max_width=width, max_rounds=rounds)


def _write_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        yaml.safe_dump(data, f, allow_unicode=True)


def _set_instance_tree(home: Path, **keys) -> None:
    """实例层（``shared.yaml``）改树上限 —— 「改配置即生效」的入口."""
    _write_yaml(home / "shared.yaml", {"flow": {"avatar": dict(keys)}})


def _set_profile_tree(home: Path, agent: str, **keys) -> None:
    """Profile 层（按本体覆盖）改树上限 —— 用来证明它**不该**生效."""
    _write_yaml(
        home / "profiles" / agent / "profile.yaml",
        {"flow": {"avatar": dict(keys)}},
    )


def _raw(db_path: str, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _rows(db_path: str, table: str) -> list[sqlite3.Row]:
    return _raw(db_path, f"SELECT * FROM {table} ORDER BY id")


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate_toggle_freeze():
    """会话级开关冻结是**模块级全局** → 用例之间必须清空（否则污染下一个用例）."""
    AL.clear_toggle_freeze()
    yield
    AL.clear_toggle_freeze()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 flow.db + 临时 memory.db + 临时**配置根**（不碰生产实例）."""
    flow_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", flow_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_path)

    memory_path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", memory_path)
    MigrationRunner(db_path=memory_path, migrations_dir=MIGRATIONS_DIR).run_all()

    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))

    flow_db.ensure_schema()
    T.ensure_schema()
    return SimpleNamespace(flow=flow_path, memory=memory_path, home=home, tmp=tmp_path)


def _chain(env, count: int, *, agent: str = HOST, story_id: str = "st-1") -> list[W.WakeResult]:
    """造一条 ``A → B → C …`` 的唤醒链（每一步都由**上一步的现场**唤醒）."""
    out: list[W.WakeResult] = []
    parent = ""
    for i in range(count):
        result = W.wake(
            W.WAKER_CRON if i == 0 else W.WAKER_DELEGATION,
            f"src-{i}",
            agent=agent,
            story_id=story_id,
            parent_scene_id=parent,
            emit=False,
        )
        out.append(result)
        parent = result.session_id
    return out


# ══════════════════════════════════════════════════════════════════════
# 验收 1 · 三个维度各有上限，且**可配置**（改配置即生效，不改代码）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion1ThreeDimensionsAreConfigurable:

    def test_defaults_live_in_default_config_only(self, env):
        """三个上限的**唯一真源**是 ``DEFAULT_CONFIG`` —— 代码里不另抄一份数字."""
        declared = config_loader.DEFAULT_CONFIG["flow"]["avatar"]
        for key in T.CONFIG_TREE_KEYS:
            assert key in declared, f"{key} 未在 DEFAULT_CONFIG 里声明"
            assert isinstance(declared[key], int) and not isinstance(declared[key], bool)
            assert declared[key] >= 1, "0 / 负数 = 拒绝树根 ⇒ 定时与委派全线停摆"

        # 派生值与配置一致；无实例文件覆盖时 = 内置默认
        assert W.DEFAULT_WAKE_TREE_LIMITS.max_depth == declared["max_wake_tree_depth"]
        assert W.DEFAULT_WAKE_TREE_LIMITS.max_width == declared["max_wake_tree_width"]
        assert W.DEFAULT_WAKE_TREE_LIMITS.max_rounds == declared["max_wake_tree_rounds"]
        assert W.load_wake_tree_limits() == W.DEFAULT_WAKE_TREE_LIMITS

    def test_depth_limit_bites(self, env):
        """**深度**：链式递归到第 N+1 层 → 拒绝（原因 = depth）."""
        chain = _chain(env, 3)                     # 第 1 / 2 / 3 层
        assert [r.number for r in chain] == [1, 2, 3], "默认上限下 A→B→C 应当放行"

        deeper = W.wake(
            W.WAKER_DELEGATION, "src-3", agent=HOST, story_id="st-1",
            parent_scene_id=chain[-1].session_id,
            tree_limits=_tree(depth=3), emit=False,
        )
        assert deeper.refused and deeper.outcome == W.OUTCOME_REFUSED
        assert deeper.refusal.reason == W.REFUSE_TREE_DEPTH
        assert deeper.refusal.limit == 3
        assert deeper.refusal.observed == 4, "第 4 层 > 上限 3 层"

    def test_width_limit_bites(self, env):
        """**宽度**：同一个父唤醒的第 N+1 个孩子 → 拒绝（原因 = width）."""
        root = _chain(env, 1)[0]
        first = W.wake(
            W.WAKER_DELEGATION, "t-1", agent=HOST,
            parent_scene_id=root.session_id, tree_limits=_tree(width=1), emit=False,
        )
        second = W.wake(
            W.WAKER_DELEGATION, "t-2", agent=HOST,
            parent_scene_id=root.session_id, tree_limits=_tree(width=1), emit=False,
        )
        assert first.incarnated, "第一个孩子必须放行（宽度 1）"
        assert second.refused and second.refusal.reason == W.REFUSE_TREE_WIDTH
        assert second.refusal.observed == 2 and second.refusal.limit == 1

    def test_rounds_limit_bites(self, env):
        """**轮次**：整棵树唤醒次数到顶 → 拒绝（原因 = rounds）."""
        root = _chain(env, 1)[0]
        child = W.wake(
            W.WAKER_DELEGATION, "t-1", agent=HOST,
            parent_scene_id=root.session_id, tree_limits=_tree(rounds=2), emit=False,
        )
        assert child.incarnated, "该树两轮：根 + 这个孩子"

        extra = W.wake(
            W.WAKER_DELEGATION, "t-2", agent=HOST,
            parent_scene_id=root.session_id, tree_limits=_tree(rounds=2), emit=False,
        )
        assert extra.refused and extra.refusal.reason == W.REFUSE_TREE_ROUNDS
        assert extra.refusal.observed == 3 and extra.refusal.limit == 2

    def test_three_dimensions_are_independent(self, env):
        """三个维度**互补**：只放开一个，另外两个仍然拦得住（不设它就等于没护栏）."""
        root = _chain(env, 1)[0]
        # 宽度放开到 9 / 轮次放开到 99 ⇒ 深度仍是那一刀
        over_deep = W.wake(
            W.WAKER_DELEGATION, "d", agent=HOST, parent_scene_id=root.session_id,
            tree_limits=_tree(depth=1, width=9, rounds=99), emit=False,
        )
        assert over_deep.refusal.reason == W.REFUSE_TREE_DEPTH

        # 深度放开 ⇒ 宽度那一刀仍然在
        wide = W.wake(
            W.WAKER_DELEGATION, "w", agent=HOST, parent_scene_id=root.session_id,
            tree_limits=_tree(depth=99, width=0, rounds=99), emit=False,
        )
        assert wide.refusal.reason == W.REFUSE_TREE_WIDTH

    def test_config_change_takes_effect_immediately(self, env):
        """🔴 「**改配置即生效**」：同一个调用，改配置前后行为不同（不重启、不改代码）."""
        root = _chain(env, 1)[0]
        child = W.wake(
            W.WAKER_DELEGATION, "t", agent=HOST, parent_scene_id=root.session_id, emit=False,
        )
        assert child.incarnated, "默认（深度 5）下第 2 层放行"

        # 实例层把深度收到 1 ⇒ **同一个调用**（第 2 层）立刻被拒
        _set_instance_tree(env.home, max_wake_tree_depth=1)
        assert W.load_wake_tree_limits().max_depth == 1, "现读，不缓存"

        again = W.wake(
            W.WAKER_DELEGATION, "t", agent=HOST, parent_scene_id=root.session_id, emit=False,
        )
        assert again.refused and again.refusal.reason == W.REFUSE_TREE_DEPTH

        # 再改回大值 ⇒ 又放行（配置是「此刻的事实」）
        _set_instance_tree(env.home, max_wake_tree_depth=9)
        third = W.wake(
            W.WAKER_DELEGATION, "t", agent=HOST, parent_scene_id=root.session_id, emit=False,
        )
        assert third.incarnated

    def test_tree_limits_are_instance_layer_only(self, env):
        """🔴 **不随 Profile 覆盖**：本体不得给自己放宽递归上限（自我授权）."""
        _set_profile_tree(env.home, HOST, max_wake_tree_depth=99, max_wake_tree_rounds=999)
        assert W.load_wake_tree_limits().max_depth == W.DEFAULT_WAKE_TREE_LIMITS.max_depth, (
            "Profile 层覆盖了唤醒源树上限 —— 结构护栏被单方面改写了"
        )
        assert W.load_wake_tree_limits().max_rounds == W.DEFAULT_WAKE_TREE_LIMITS.max_rounds

        # 行为一致：Profile 里的 99 不生效，该拒还是拒
        _set_instance_tree(env.home, max_wake_tree_depth=1)
        root = _chain(env, 1)[0]
        child = W.wake(
            W.WAKER_DELEGATION, "t", agent=HOST, parent_scene_id=root.session_id, emit=False,
        )
        assert child.refused

    def test_invalid_config_fails_loudly_and_never_silently(self, env, caplog):
        """非法值 → **报错**（load）｜热路径 → 内置默认 + ERROR（fail-open 但不静默）."""
        _set_instance_tree(env.home, max_wake_tree_depth="5")
        with pytest.raises(ValueError):
            W.load_wake_tree_limits()

        _set_instance_tree(env.home, max_wake_tree_depth=0)
        with pytest.raises(ValueError):
            W.load_wake_tree_limits()

        with caplog.at_level(logging.ERROR, logger=T.__name__):
            limits = T.effective_wake_tree_limits()
        assert limits == W.DEFAULT_WAKE_TREE_LIMITS, "配置错误 → 按内置默认继续（不阻断唤醒）"
        assert any("上限配置读不出" in r.message or "unreadable" in r.message
                   for r in caplog.records), "配置错误必须留下 ERROR（绝不静默）"

    def test_governance_off_returns_before_touching_limits(self, env):
        """治理关闭与树上限互不干扰：关闭时不判定（回到接线前）."""
        _set_instance_tree(env.home, enabled=False)
        root = _chain(env, 1)[0]
        assert root.outcome == AL.START_DISABLED
        assert not root.incarnated


# ══════════════════════════════════════════════════════════════════════
# 验收 2 · 超限 = **明确失败 + 落记录**（可查；绝不静默）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion2RefusalIsExplicitAndRecorded:

    def test_refused_wake_is_explicit_and_leaves_no_trace_in_the_world(self, env, caplog):
        """一条越界唤醒：明确失败 + **什么都没产生**（无现场 / 无号数 / 无额度）."""
        root = _chain(env, 1)[0]
        before_avatars = len(_rows(env.flow, "avatar_incarnations"))
        before_queue = len(_rows(env.flow, "avatar_queue"))

        with caplog.at_level(logging.ERROR, logger=T.__name__):
            refused = W.wake(
                W.WAKER_DELEGATION, "t", agent=HOST, story_id="st-1",
                parent_scene_id=root.session_id,
                tree_limits=_tree(depth=1), emit=False,
            )

        # ① 明确失败（返回值）
        assert refused.outcome == W.OUTCOME_REFUSED and refused.refused
        assert refused.session_id == "", "拒绝 = **连现场都不给**（不给「照跑不误」的机会）"
        assert refused.number == 0 and not refused.incarnated
        assert refused.parent_scene_id == root.session_id
        assert refused.refusal.reason == W.REFUSE_TREE_DEPTH
        assert "唤醒源树超限" in refused.note and "上限" in refused.note

        # ② 没有产生任何东西（不占号数 / 不占额度 / 不入队）
        assert len(_rows(env.flow, "avatar_incarnations")) == before_avatars
        assert len(_rows(env.flow, "avatar_queue")) == before_queue

        # ③ 记 ERROR 日志（运维不必查库就能看见）
        assert any("拒绝唤醒" in r.message for r in caplog.records), "拒绝必须喊出来"

    def test_refusal_is_queryable(self, env):
        """落记录：``list_refusals()`` 查得到原因 / 实测 / 上限 / 位置（可查）."""
        root = _chain(env, 1)[0]
        W.wake(
            W.WAKER_DELEGATION, "task-9", agent=HOST, story_id="st-1",
            parent_scene_id=root.session_id,
            tree_limits=_tree(depth=1), emit=False,
        )

        refusals = W.list_refusals(agent=HOST)
        assert len(refusals) == 1, "每次越界都必须留下**一条**记录"
        r = refusals[0]
        assert r.reason == W.REFUSE_TREE_DEPTH and r.dimension == "depth"
        assert r.limit == 1 and r.observed == 2
        assert r.parent_scene_id == root.session_id
        assert r.root_scene_id == root.session_id
        assert r.waker == W.WAKER_DELEGATION and r.source == "task-9"
        assert r.story_id == "st-1" and r.refused_at
        assert r.explain()

        # 实表中也查得到（不只是内存对象）
        raw = _rows(env.flow, T.WAKE_REFUSAL_TABLE)
        assert len(raw) == 1 and raw[0]["reason"] == W.REFUSE_TREE_DEPTH
        # 按本体过滤
        assert W.list_refusals(agent=OTHER_HOST) == []

    def test_refusal_is_not_a_tree_node(self, env):
        """🔴 被拒绝的唤醒**不在树上**（否则「轮次」会被不存在的节点污染）."""
        root = _chain(env, 1)[0]
        before = len(_rows(env.flow, T.WAKE_TREE_TABLE))

        W.wake(W.WAKER_DELEGATION, "t", agent=HOST, parent_scene_id=root.session_id,
               tree_limits=_tree(depth=1), emit=False)

        assert len(_rows(env.flow, T.WAKE_TREE_TABLE)) == before, "拒绝不能变成树上的节点"
        assert W.tree_metrics(root.session_id).children == 0

    def test_every_refusal_is_recorded_across_dimensions(self, env):
        """三个维度各自留证（原因不同、都可查）."""
        root = _chain(env, 1)[0]
        W.wake(W.WAKER_DELEGATION, "d", agent=HOST, parent_scene_id=root.session_id,
               tree_limits=_tree(depth=1), emit=False)
        W.wake(W.WAKER_DELEGATION, "w", agent=HOST, parent_scene_id=root.session_id,
               tree_limits=_tree(width=0), emit=False)
        W.wake(W.WAKER_DELEGATION, "r", agent=HOST, parent_scene_id=root.session_id,
               tree_limits=_tree(rounds=1), emit=False)

        reasons = {r.reason for r in W.list_refusals(agent=HOST)}
        assert reasons == {W.REFUSE_TREE_DEPTH, W.REFUSE_TREE_WIDTH, W.REFUSE_TREE_ROUNDS}

    def test_root_wake_is_never_refused(self, env):
        """树根**永不被拒**（最紧的上限也一样）—— 定时任务绝不能因树上限停摆."""
        for limits in (_tree(1, 1, 1), _tree(1, 1, 99), _tree(1, 99, 1)):
            result = W.wake(W.WAKER_CRON, "job-1", agent=HOST, tree_limits=limits, emit=False)
            assert result.incarnated, f"树根被拒了（limits={limits}）—— 定时任务会静默停摆"

    def test_wake_refusal_never_raises(self, env, monkeypatch, caplog):
        """判定层异常**不得**变成业务中断（护栏坏了不能让唤醒炸掉，也**不许静默**）.

        做法：把读数打坏（模拟判定层不可用）⇒ 必须**放行** + ERROR 日志。
        """
        def _boom(*a, **kw):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(T, "tree_metrics", _boom)
        with caplog.at_level(logging.ERROR, logger=T.__name__):
            result = W.wake(W.WAKER_CRON, "job-1", agent=HOST, emit=False)
        assert result.incarnated, "判定层坏了必须放行（定时任务照跑）"
        assert any("准入判定异常" in r.message for r in caplog.records), "放行必须留 ERROR"


# ══════════════════════════════════════════════════════════════════════
# 验收 3 · 树被记下来 = 溯源链 = 审计骨架
# ══════════════════════════════════════════════════════════════════════

class TestTreeIsTheAuditSkeleton:

    def test_every_wake_takes_one_node_with_parent_and_root(self, env):
        """一次唤醒 = 树上一个节点（父 / 树锚 / 深度都记下来）."""
        a, b, c = _chain(env, 3)
        nodes = _rows(env.flow, T.WAKE_TREE_TABLE)
        assert [n["scene_id"] for n in nodes] == [a.session_id, b.session_id, c.session_id]
        assert [n["depth"] for n in nodes] == [1, 2, 3]
        assert [n["parent_scene_id"] for n in nodes] == ["", a.session_id, b.session_id]
        assert {n["root_scene_id"] for n in nodes} == {a.session_id}, "整条链同一个树锚"
        assert [n["waker"] for n in nodes] == [
            W.WAKER_CRON, W.WAKER_DELEGATION, W.WAKER_DELEGATION,
        ]
        assert nodes[1]["source"] == "src-1" and nodes[1]["issue_id"] == "st-1"

    def test_wake_chain_answers_who_authorized_this(self, env):
        """设计原文的用法：「这次执行是**谁授意的**」→ 顺着唤醒源往上走."""
        a, b, c = _chain(env, 3)
        chain = W.wake_chain(c.session_id)
        assert [n.scene_id for n in chain] == [c.session_id, b.session_id, a.session_id]
        assert [n.depth for n in chain] == [3, 2, 1]
        assert chain[-1].parent_scene_id == "", "走到树根为止"
        # 不在树上的现场 → 空（不编造）
        assert W.wake_chain("cron:不存在的现场") == []

    def test_list_tree_returns_the_whole_tree_in_wake_order(self, env):
        """整棵树可查（按唤醒顺序 = id 序，不依赖时钟）."""
        a, b, c = _chain(env, 3)
        # 再来一个兄弟节点（同样挂在 a 下）
        sib = W.wake(W.WAKER_DELEGATION, "sib", agent=HOST,
                     parent_scene_id=a.session_id, emit=False)

        tree = W.list_tree(a.session_id)
        assert [n.scene_id for n in tree] == [a.session_id, b.session_id, c.session_id, sib.session_id]
        assert [n.depth for n in tree] == [1, 2, 3, 2]
        assert W.list_tree("cron:无此树") == []

    def test_unknown_parent_starts_a_new_root_but_is_still_recorded(self, env):
        """父**不在树上**（本体 / 外部系统唤醒）⇒ 本次即新树根；父现场仍**原样记下**."""
        host_scene = "feishu:人类本体会话"          # 本体无号、不在树治理范围内
        result = W.wake(W.WAKER_DELEGATION, "t", agent=HOST,
                        parent_scene_id=host_scene, emit=False)
        assert result.incarnated

        node = W.list_tree(result.session_id)[0]
        assert node.root_scene_id == result.session_id, "新树的锚点 = 本次现场"
        assert node.parent_scene_id == host_scene, "父现场照实记下（审计不断链）"
        assert node.depth == 1

    def test_deferred_wake_still_takes_a_node(self, env):
        """额度推迟（``deferred``）的那次唤醒**仍然是树上一轮**（v1.7：一轮 = 一次唤醒）."""
        a = _chain(env, 1)[0]
        b = W.wake(W.WAKER_DELEGATION, "t1", agent=HOST,
                   parent_scene_id=a.session_id, emit=False)
        assert b.incarnated

        deferred = W.wake(
            W.WAKER_DELEGATION, "t2", agent=HOST, parent_scene_id=a.session_id,
            limits=_limits(per_agent=1),        # 活跃已满（a + b）⇒ C2 推迟
            emit=False,
        )
        assert deferred.outcome == AL.START_DEFERRED and not deferred.incarnated
        assert deferred.session_id, "推迟**照给现场**（与拒绝相反）"
        node = [n for n in W.list_tree(a.session_id) if n.scene_id == deferred.session_id]
        assert node and node[0].depth == 2 and node[0].root_scene_id == a.session_id

    def test_governance_off_writes_no_tree_rows(self, env):
        """关闭 = **完全回到接线前**：树一行都不写（不判定、不登记、不拒绝）."""
        _set_instance_tree(env.home, enabled=False)
        _chain(env, 2)
        assert _rows(env.flow, T.WAKE_TREE_TABLE) == []
        assert _rows(env.flow, T.WAKE_REFUSAL_TABLE) == []

    def test_list_tree_is_bounded(self, env):
        """``list_tree`` 有节制装载（不会把一整棵大树无上限倒出来）."""
        a, _, _ = _chain(env, 3)
        assert len(W.list_tree(a.session_id, limit=2)) == 2
        assert len(W.list_tree(a.session_id)) == 3


# ══════════════════════════════════════════════════════════════════════
# 回归 · 接线不变（本卡只加约束，不重造入口）
# ══════════════════════════════════════════════════════════════════════

class TestWiringUnchanged:

    def test_root_wake_keeps_old_behaviour(self, env):
        """定时路径（无父）行为与 D1/D2 完全一致：新现场 + 新号数 + 可交付."""
        first = W.wake(W.WAKER_CRON, "job-777", agent=HOST, story_id="st-1", emit=False)
        second = W.wake(W.WAKER_CRON, "job-777", agent=HOST, story_id="st-1", emit=False)
        assert first.outcome == AL.START_APPLIED and first.number == 1
        assert second.number == 2 and first.session_id != second.session_id
        assert "job-777" not in first.session_id

        ended = W.deliver(first, emit=False)
        assert ended, "交付必须仍然收尾（额度不得泄漏）"

    def test_delivering_a_refused_wake_is_a_noop_not_a_anomaly(self, env, caplog):
        """交付一个「被拒绝的唤醒」= 无事可交付（不是异常，不许喊「需人工介入」）."""
        root = _chain(env, 1)[0]
        refused = W.wake(W.WAKER_DELEGATION, "t", agent=HOST,
                         parent_scene_id=root.session_id,
                         tree_limits=_tree(depth=1), emit=False)

        caplog.clear()   # 只看 deliver 这一段（上面的 wake 本来就会记 ERROR —— 那是拒绝留痕）
        with caplog.at_level(logging.INFO, logger=W.__name__):
            ended = W.deliver(refused, emit=False)
        assert ended == []
        assert any("交付跳过" in r.message for r in caplog.records), "交付必须说清「无事可交付」"
        assert not any(r.levelno >= logging.WARNING for r in caplog.records), (
            "被拒绝的唤醒不该被当成「无法收尾」的异常"
        )

    def test_wake_signature_is_backward_compatible(self, env):
        """既有调用方（不传 ``parent_scene_id``）不需要改一行."""
        result = W.wake(W.WAKER_FLUTE, "conv-1", agent=HOST, story_id="st-2", emit=False)
        assert result.incarnated and result.parent_scene_id == ""
        assert W.tree_metrics("").parent_known is False

    def test_anonymous_wake_keeps_skipped_semantics(self, env):
        """缺本体（匿名）唤醒：继续走 C4 的 ``skipped``，**不被树护栏抢答**成超限."""
        result = W.wake(W.WAKER_DELEGATION, "t", agent="", parent_scene_id="cron:x", emit=False)
        assert result.outcome == AL.START_SKIPPED, "匿名唤醒的既有语义不得被 D6 改写"
        assert _rows(env.flow, T.WAKE_TREE_TABLE) == [], "没有归属就没有树节点"
        assert W.list_refusals() == []

    def test_tree_reads_do_not_break_on_empty_db(self, env):
        """空库上的只读查询不抛（诊断路径要能随时用）."""
        assert W.list_refusals() == []
        assert W.list_tree("x") == []
        assert W.wake_chain("x") == []
        assert W.tree_metrics("x").to_dict()["parent_known"] is False

    def test_refusal_payload_serializes(self, env):
        """拒绝载荷可序列化（审计 / 只读展示 / 上抛给调用方都靠它）."""
        root = _chain(env, 1)[0]
        refused = W.wake(W.WAKER_DELEGATION, "t", agent=HOST,
                         parent_scene_id=root.session_id,
                         tree_limits=_tree(depth=1), emit=False)
        payload = refused.to_dict()
        assert payload["refused"] is True and payload["session_id"] == ""
        assert payload["refusal"]["dimension"] == "depth"
        assert payload["refusal"]["limit"] == 1 and payload["refusal"]["observed"] == 2
        assert json.loads(json.dumps(payload, ensure_ascii=False))["refusal"]["reason"] == (
            W.REFUSE_TREE_DEPTH
        )
