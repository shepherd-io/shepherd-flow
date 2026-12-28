"""C1 · 分身号数标识与归属 · 验收单测 · Avatar numbering & attribution tests.

对应看板卡 **t_xxxxxxxx** 的 5 条验收标准：

1. 号数**唯一**、**单调递增**、**不复用**（释放 1 号后，新分身拿到 2 号而不是 1 号）
2. **并发申请无重号**（唯一约束真实生效，不是靠串行侥幸）
3. **归属可查** —— 给一个号数能查到 本体 + Story + 起止时间
4. **本体无号**；分身名为 ``<本体名>·<N>号``
5. 回归：现有**会话 / Story 绑定不受影响**

设计依据 · Design:
  ``设计文档「本体身份与号数」``
  —— 附录 C（含 v2.3.1 订正）+ 决策记录 v2.2 ③/④
"""

from __future__ import annotations

import ast
import inspect
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from shepherd.flow import avatar as AV
from shepherd.flow import db as flow_db
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(AV.__file__).resolve().parents[3]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")

HOST = "agent-a"        # 本体（分身与本体同一个 agent 标识）
OTHER_HOST = "promo-sheep"   # 另一个本体（号数序列彼此独立）
HOST_NAME = "本体A"          # 本体显示名（来自 profile 真源 profile.yaml 的 profile.name）


# ── helpers ──────────────────────────────────────────────────────────

def _source_strings(path: Path) -> set[str]:
    """源码**可执行部分**的字符串常量（排除 docstring）。

    用途：断言 C1 模块**不触碰** sessions / story_session_bindings ——
    模块文档里提到它们（要说清「复用既有标识口径」）是正常的，所以只查代码。
    """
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


def _raw(db_path: str, sql: str, params: tuple = ()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _tables(db_path: str) -> set[str]:
    return {r["name"] for r in _raw(db_path, "SELECT name FROM sqlite_master WHERE type='table'")}


def _seed_registry(home, agent: str, name: str) -> None:
    """写 profile 真源（``profiles/<id>/profile.yaml``）——本体显示名的唯一真源。

    ⚠️ 契约变更（0.8.0 #102 M1）：``avatar.display_name`` 改读 profile 配置，
    不再读派生索引 ``memory.db::profile_registry``（旧夹具会写出 0 字节 memory.db 的副作用）。
    """
    cfg = Path(home) / "profiles" / agent / "profile.yaml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        yaml.safe_dump({"profile": {"name": name}}, allow_unicode=True),
        encoding="utf-8",
    )


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 flow.db + 临时 memory.db + 隔离 SHEPHERD_HOME（profile 真源）——不碰生产。"""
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
    return SimpleNamespace(flow=flow_path, memory=memory_path, home=home, tmp=tmp_path)


# ── 验收 1 · 唯一 / 单调递增 / 不复用 ────────────────────────────────

def test_number_unique_monotonic_and_never_reused(env):
    """释放 1 号后，新分身拿到 **2 号而不是 1 号**；号数只增不减。"""
    first = AV.allocate(HOST, session_id="sess-1")
    assert first.number == 1

    released = AV.release(HOST, first.number, ended_at="2026-09-13 10:00:00")
    assert released is not None and released.ended_at == "2026-09-13 10:00:00"

    second = AV.allocate(HOST, session_id="sess-2")
    assert second.number == 2, "释放后必须拿更大的号 —— 释放不回收号数"

    # 全部释放后再申请：仍然是更大的号（1/2/3 → 4）——「用完即弃」的强判据
    third = AV.allocate(HOST, session_id="sess-3")
    AV.release(HOST, second.number)
    AV.release(HOST, third.number)
    fourth = AV.allocate(HOST, session_id="sess-4")
    assert fourth.number == 4
    assert fourth.number > third.number > second.number > first.number

    # 号数序列无重复；历史记录**留痕**（1 号仍在，不因释放而消失）
    numbers = [r.number for r in AV.list_incarnations(HOST)]
    assert numbers == [1, 2, 3, 4]
    assert len(set(numbers)) == len(numbers)
    assert AV.get(HOST, 1).ended_at  # 1 号的「止」还在


def test_number_sequence_is_per_host(env):
    """号数在**本体内部**唯一（本体A·1号与本体B·1号可以并存）。"""
    a = AV.allocate(HOST)
    b = AV.allocate(OTHER_HOST)
    assert (a.number, b.number) == (1, 1)
    assert AV.allocate(HOST).number == 2
    assert AV.allocate(OTHER_HOST).number == 2


def test_persisted_across_process_restart(env):
    """持久化：新连接（≈ 进程重启）后号数从历史最大号继续，不复用。"""
    a = AV.allocate(HOST)
    AV.release(HOST, a.number)

    # 新连接读同一库（module 每次调用都新开连接，等价于换进程）
    b = AV.allocate(HOST)
    assert b.number == 2

    rows = _raw(env.flow, "SELECT number, ended_at FROM avatar_incarnations ORDER BY number")
    assert [(r["number"], bool(r["ended_at"])) for r in rows] == [(1, True), (2, False)]


def test_allocate_validation_fails_loudly(env):
    """非法输入不静默降级 · Fail loudly. """
    with pytest.raises(ValueError):
        AV.allocate("")
    with pytest.raises(ValueError):
        AV.allocate("   ")
    with pytest.raises(ValueError):
        AV.allocate(HOST, scope="telepathy")   # 只认 016 的 internal|flute
    with pytest.raises(ValueError):
        AV.release("", 1)


def test_release_is_idempotent_and_keeps_first_end_time(env):
    a = AV.allocate(HOST)
    r1 = AV.release(HOST, a.number, reason="released", ended_at="2026-09-13 10:00:00")
    assert r1 is not None and r1.end_reason == "released"

    r2 = AV.release(HOST, a.number, reason="failed", ended_at="2026-09-13 11:00:00")
    assert r2 is None, "已释放 → 幂等返回 None，不覆盖原「止」"

    kept = AV.get(HOST, a.number)
    assert kept.ended_at == "2026-09-13 10:00:00"
    assert kept.end_reason == "released"
    assert AV.release(HOST, 999) is None      # 不存在 → None


def test_release_by_incarnation_session(env):
    """按**具现**（会话）释放：一个会话承载的登记全部记「止」。"""
    a = AV.allocate(HOST, session_id="sess-x")
    b = AV.allocate(HOST, session_id="sess-x")     # 同一会话重入
    c = AV.allocate(HOST, session_id="sess-y")

    released = AV.release_session("sess-x", ended_at="2026-09-13 12:00:00")
    assert sorted(r.number for r in released) == [a.number, b.number]

    # 幂等：再释放无新增
    assert AV.release_session("sess-x") == []
    assert AV.release_session("") == []
    assert AV.get(HOST, c.number).is_open()
    assert [r.number for r in AV.list_incarnations(HOST, active_only=True)] == [c.number]


# ── 验收 2 · 并发申请无重号 ──────────────────────────────────────────

def test_concurrent_allocation_never_duplicates(env):
    """8 线程 × 5 次并发申请：无重号、无空洞（严格连号 = 单调递增的强形式）。

    并发下真正兜底的两件东西：
      1. ``BEGIN IMMEDIATE`` 写锁 —— 由 SQLite 串行化「取最大号 → 插入」
      2. ``UNIQUE(agent, number)`` —— 硬约束（见下一个用例：直接重复插入必报错）
    """
    n_threads, per_thread = 8, 5
    barrier = threading.Barrier(n_threads)
    results: list[AV.AvatarIncarnation] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(tid: int) -> None:
        try:
            barrier.wait(timeout=30)          # 让所有线程真正同时开抢
            got = [AV.allocate(HOST, session_id=f"sess-{tid}-{i}") for i in range(per_thread)]
            with lock:
                results.extend(got)
        except Exception as exc:  # noqa: BLE001 - 汇总后统一断言
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)

    assert not errors, f"并发申请报错（锁等待/重试失效）：{errors}"
    assert len(results) == n_threads * per_thread

    numbers = sorted(r.number for r in results)
    assert len(set(numbers)) == len(numbers), f"重号！{numbers}"
    assert numbers == list(range(1, n_threads * per_thread + 1)), f"号数不连续：{numbers}"

    db_numbers = [r["number"] for r in _raw(
        env.flow, "SELECT number FROM avatar_incarnations WHERE agent = ? ORDER BY number", (HOST,)
    )]
    assert db_numbers == numbers, "落库结果与返回值不一致"


def test_unique_constraint_is_real_not_serial_luck(env):
    """唯一约束**真实生效**：绕过分配器直接重复插入 → IntegrityError。"""
    a = AV.allocate(HOST)

    conn = sqlite3.connect(env.flow)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO avatar_incarnations (agent, number) VALUES (?, ?)",
                (HOST, a.number),
            )
        conn.rollback()
        # 唯一性是「本体内部」——另一个本体可以用同一个号（不得过度约束）
        conn.execute("INSERT INTO avatar_incarnations (agent, number) VALUES (?, ?)",
                     (OTHER_HOST, a.number))
        conn.commit()
    finally:
        conn.close()

    indexes = _raw(env.flow, "PRAGMA index_list(avatar_incarnations)")
    assert any(r["unique"] == 1 for r in indexes), "唯一索引必须存在于库层面"


def test_allocation_uses_write_transaction(env):
    """分配走**写事务**（BEGIN IMMEDIATE）而不是「先查后写」的竞态窗口。"""
    src = inspect.getsource(AV.allocate)
    assert "BEGIN IMMEDIATE" in src
    assert "MAX(number)" in src


# ── 验收 3 · 归属可查（本体 + Story + 起止时间） ─────────────────────

def test_attribution_lookup_by_number(env):
    story = flow_db.create_story(
        title="C1 · 归属可查", content="分身执行现场", assignee=HOST,
    )
    a = AV.allocate(HOST, story_id=story.id, session_id="sess-attr",
                    started_at="2026-09-13 15:00:00")
    AV.release(HOST, a.number, ended_at="2026-09-13 15:30:00")

    hits = AV.lookup(a.number)
    assert len(hits) == 1
    rec = hits[0]
    assert rec.agent == HOST                     # 本体
    assert rec.story_id == story.id              # Story（脉络）
    assert rec.session_id == "sess-attr"         # 具现（会话）
    assert rec.started_at                         # 起
    assert rec.ended_at == "2026-09-13 15:30:00"  # 止
    assert rec.started_at <= rec.ended_at

    # 精确取（本体 + 号数）
    assert AV.get(HOST, a.number).record_id == a.record_id

    # 号数**跨本体不唯一** → 显式返回多条，绝不静默只给第一条
    AV.allocate(OTHER_HOST, story_id=story.id)
    assert len(AV.lookup(a.number)) == 2
    assert [r.agent for r in AV.lookup(a.number, agent=HOST)] == [HOST]

    assert AV.lookup(999) == []


def test_attribution_survives_story_deletion(env):
    """归属记录**比 Story 活得久**（记忆回流要能指认来源，故无级联删除）。"""
    story = flow_db.create_story(title="C1 · 会被删的 Story", content="", assignee=HOST)
    a = AV.allocate(HOST, story_id=story.id)

    flow_db.delete_story(story.id)

    kept = AV.get(HOST, a.number)
    assert kept is not None and kept.story_id == story.id
    assert AV.lookup(a.number)[0].story_id == story.id


# ── 验收 4 · 本体无号 / 分身名 `<本体名>·<N>号` ──────────────────────

def test_avatar_name_generation_and_host_has_no_number(env):
    assert AV.avatar_name(HOST_NAME, 3) == "本体A·3号"
    assert AV.is_avatar_name("本体A·3号") is True
    assert AV.is_avatar_name("本体A") is False          # 本体无号
    assert AV.host_of("本体A·3号") == "本体A"           # 分身 → 本体
    assert AV.host_of("本体A") == "本体A"               # 本体原样
    assert AV.number_of("本体A·3号") == 3

    # 本体名不得带号（否则会生成「本体A·1号·2号」——把一次性分身当本体再套一层）
    with pytest.raises(ValueError):
        AV.avatar_name("本体A·1号", 2)
    with pytest.raises(ValueError):
        AV.avatar_name("", 1)
    with pytest.raises(ValueError):
        AV.avatar_name(HOST_NAME, 0)     # 本体无号，分身从 1 号起
    with pytest.raises(ValueError):
        AV.avatar_name(HOST_NAME, True)  # bool 不是号数
    with pytest.raises(ValueError):
        AV.number_of("本体A")


def test_display_name_uses_registry_and_falls_back(env):
    """本体名取 profile 真源（``profiles/<id>/profile.yaml`` 的 ``profile.name``）；查不到回退 id，但**不抛错**。

    ⚠️ 契约变更（0.8.0 #102 M1）：旧实现读派生索引 ``memory.db::profile_registry``。
    """
    assert AV.display_name("no-such-agent") == "no-such-agent"
    assert AV.display_name("") == ""

    _seed_registry(env.home, HOST, HOST_NAME)
    assert AV.display_name(HOST) == HOST_NAME


def test_avatar_records_carry_host_number_name(env):
    """分身名 = ``<本体名>·<N>号``；**本体无号**。"""
    _seed_registry(env.home, HOST, HOST_NAME)

    a1 = AV.allocate(HOST)
    a2 = AV.allocate(HOST)

    assert [a1.name, a2.name] == ["本体A·1号", "本体A·2号"]
    assert a1.host == a2.host == HOST_NAME
    assert not AV.is_avatar_name(a1.host), "本体名永远无号"
    assert AV.host_of(a2.name) == HOST_NAME

    payload = a1.to_dict()
    assert payload["number"] == 1 and payload["name"] == "本体A·1号"
    assert payload["agent"] == HOST and payload["open"] is True
    assert {"agent", "number", "story_id", "started_at", "ended_at"} <= set(payload)

    # 未注册的 agent → 展示名回退 id（不静默写错名字，也不抛错）
    assert AV.allocate(OTHER_HOST).name == f"{OTHER_HOST}·1号"


# ── 验收 5 · 回归：现有会话 / Story 绑定不受影响 ─────────────────────

def test_c1_module_does_not_touch_sessions_or_bindings(env):
    """C1 对既有具现/脉络表是**只读引用口径**：源码里不得出现写入/查询它们的语句。"""
    strings = _source_strings(Path(AV.__file__))
    for forbidden in ("story_session_bindings", "sessions", "runtime.db", "memory_cursors"):
        for s in strings:
            assert forbidden not in s, f"C1 模块不得触碰 {forbidden!r}（命中：{s!r}）"


def test_existing_session_and_story_bindings_still_intact(env):
    """跑完整迁移（含 016）+ 现有绑定读写 → 行为不变；C1 分配不影响绑定表。"""
    runtime_path = str(env.tmp / "runtime.db")
    runner = MigrationRunner(db_path=runtime_path, migrations_dir=MIGRATIONS_DIR)
    runner.run_all()

    tables = _tables(runtime_path)
    assert {"sessions", "messages", "story_session_bindings"} <= tables
    assert 16 in runner.get_applied_versions(), "016 血缘迁移仍正常应用"

    conn = sqlite3.connect(runtime_path)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        conn.execute(
            "INSERT INTO sessions (id, profile_id, root_session_id) VALUES (?, ?, ?)",
            ("sess-a", HOST, "sess-a"),
        )
        conn.execute(
            "INSERT INTO story_session_bindings (story_id, session_id, scope) "
            "VALUES ('story-1', 'sess-a', 'internal')",
        )
        conn.commit()
        # 016 的 UNIQUE(story_id, session_id, scope) 仍在生效
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO story_session_bindings (story_id, session_id, scope) "
                "VALUES ('story-1', 'sess-a', 'internal')",
            )
        conn.rollback()

        # C1 的分配 / 释放不动绑定表一根汗毛
        a = AV.allocate(HOST, story_id="story-1", session_id="sess-a")
        AV.release_session("sess-a")
        AV.release(HOST, a.number)

        assert conn.execute("SELECT COUNT(*) FROM story_session_bindings").fetchone()[0] == 1
        assert conn.execute("SELECT unbound_at FROM story_session_bindings").fetchone()[0] is None
    finally:
        conn.close()

    # 号数记录落在 flow.db；runtime.db 不该多出 C1 的表
    assert "avatar_incarnations" in _tables(env.flow)
    assert "avatar_incarnations" not in _tables(runtime_path)


def test_no_versioned_migration_added_by_c1(env):
    """C1 的表由 ``flow/db.py::ensure_schema()`` 自愈 —— **C1 本身没有新增版本化迁移**
    （flow.db 既有表皆如此；避免与 A 系列 / 其他 worker 撞 migrations 文件）。

    ⚠️ 口径修正（0.7.2 · #461-A）：为 `avatar_incarnations` 补列的那次改动**同时**落了
    版本化迁移 `069_avatar_gateway_session_id.sql`（可审阅契约 + repair 基线，与
    `flow/db.py` 自愈**逐列同构**；`-- requires-table` 让 migration-only 库跳过）——
    因此「文件名含 avatar 的迁移」不再要求为空，而是**精确**只允许 069 这一条
    （仍挡住「给 avatar 表另起一套迁移」的旁路）。
    """
    migration_files = sorted(p.name for p in Path(MIGRATIONS_DIR).glob("*.sql"))
    assert [n for n in migration_files if "avatar" in n] == [
        "069_avatar_gateway_session_id.sql"
    ]
    # C1 落地时最高版本是 019。后续批次会继续新增（020 执行体槽位、021…），
    # 所以这里只钉「C1 没插队新增迁移」（上面那条）与「序号仍在递增、不倒退」，
    # **不再钉死当时的最高水位** —— 钉死水位会让每一次合法的新迁移都变成别人的回归。
    assert int(migration_files[-1].split("_", 1)[0]) >= 19

    # ensure_schema 幂等：重复调用不报错、不重复建表
    flow_db.ensure_schema()
    flow_db.ensure_schema()
    assert "avatar_incarnations" in _tables(env.flow)


def test_flow_db_schema_has_no_number_ceiling(env):
    """不设号数上限（附录 C.1 推论 1：上限管并发，号数管标识）。"""
    a = AV.allocate(HOST)
    AV.release(HOST, a.number)
    conn = sqlite3.connect(env.flow)
    try:
        # 直接塞一个远超 3 的号数：表结构本身不得有 CHECK(number <= 3) 之类的上限
        conn.execute("INSERT INTO avatar_incarnations (agent, number) VALUES (?, ?)", (HOST, 4096))
        conn.commit()
    finally:
        conn.close()
    assert AV.allocate(HOST).number == 4097
