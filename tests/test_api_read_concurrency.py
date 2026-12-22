"""API 读路径：schema introspection 缓存 + 并发回归（#353）。

为什么要有这组判据
    v0.4.2 在生产高并发下出现「并发越高吞吐越低」：每个请求新开一条只读连接，
    ``/ready`` 与认证读（``/v1/issues/{id}``）每次都对着同一份 schema 重跑
    ``PRAGMA table_info`` / ``sqlite_master``（CPU/GIL 争用）。修法是把**静态**
    schema 事实（表/列/schema 基线/迁移目录清单）按「DB 路径 + inode +
    ``PRAGMA schema_version`` + 迁移账本指纹」进程内缓存（``flow/_schema_cache.py``），
    动态数据（归属 / 警告 / 就绪判定）照旧每请求现查。

三层判据（缺一层就会被「看起来快了」骗过去）：

1. **机制**：热路径上不再出现 ``PRAGMA table_info`` / ``sqlite_master`` 查询
   （预热后）。这是确定性的，不随机器快慢抖动 —— 还原修复后必然失败。
2. **语义**：缓存不能把动态字段变旧（新增无主凭据 ⇒ 立刻 WARN）、不能跨迁移 /
   换库 / 账本推进继续命中（schema_version / inode / 账本指纹进键）。
3. **并发**：8 worker 并发读 ``/ready`` 与认证 ``/v1/issues/{id}`` 不出现数量级崩塌
   （阈值留足 CI 抖动余量：w=8 平均延迟 ≤ 3× 单线程 且 不超过绝对上限）。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from _api_world import World

from shepherd.api import db as api_db
from shepherd.flow import _schema_cache
from shepherd.flow import _sqlite_guard as guard

PROJECT = "prj-353"
ISSUE = "iss-353"
UID = "uid-353"
AUDIENCE = "shepherd-kernel-api-test"


@pytest.fixture()
def world(tmp_path):
    _schema_cache.clear_cache()
    w = World(tmp_path)
    w.add_project(PROJECT, name="cache 测试")
    token = w.mint(UID, owner_uid="owner-353", label="cache")
    w.add_member(UID, "maintainer", project_id=PROJECT)
    w.add_story(ISSUE, PROJECT, title="cache 测试 issue")
    try:
        yield w, token
    finally:
        w.close()
        _schema_cache.clear_cache()


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _trace_read_conns(monkeypatch) -> list[str]:
    """把 API 打开的每条只读连接挂上 trace：记录它执行的每条 SQL。"""
    statements: list[str] = []
    real = api_db.connect_readonly

    def traced(path):
        conn, readonly = real(path)
        if conn is not None:
            conn.set_trace_callback(statements.append)
        return conn, readonly

    monkeypatch.setattr(api_db, "connect_readonly", traced)
    return statements


def _introspection_statements(statements: list[str]) -> list[str]:
    """只看 schema introspection（PRAGMA table_info / sqlite_master），不看业务查询。"""
    hits = []
    for sql in statements:
        lowered = sql.lower()
        if "pragma table_info" in lowered or "sqlite_master" in lowered:
            hits.append(sql)
    return hits


# ── 1. 机制：热路径零 schema introspection ────────────────────────────────


def test_hot_path_skips_schema_introspection_after_warmup(world, monkeypatch) -> None:
    """预热后，/ready 与认证 /v1/issues/{id} 不再跑 PRAGMA table_info / sqlite_master。

    确定性判据（不看耗时）：还原修复（每次现读 schema）⇒ 这里的 introspection
    计数必然回到 16 + 10 条上下，用例变红。
    """
    w, token = world
    app = w.app

    # 预热：缓存按指纹填好（每个库第一次请求现读一次 schema，这是设计内的）
    assert app.handle("GET", "/ready", None, b"").status == 200
    first = app.handle("GET", f"/v1/issues/{ISSUE}", _headers(token), b"")
    assert first.status == 200, first.payload

    statements = _trace_read_conns(monkeypatch)
    report = json.loads(app.handle("GET", "/ready", None, b"").body_bytes())
    assert report["ready"] is True
    issue = app.handle("GET", f"/v1/issues/{ISSUE}", _headers(token), b"")
    assert issue.status == 200

    hits = _introspection_statements(statements)
    assert hits == [], f"热路径仍在做 schema introspection：{hits[:5]}"
    # 指纹对账还在跑（schema_version 是便宜的读头 PRAGMA）—— 缓存是活的，不是把库读死
    assert any("schema_version" in sql.lower() for sql in statements)


def test_ready_report_is_stable_across_warm_cache(world) -> None:
    """缓存前后 /ready 的对外形状逐键一致（缓存不改契约）。"""
    w, _token = world
    app = w.app
    cold = json.loads(app.handle("GET", "/ready", None, b"").body_bytes())
    _schema_cache.clear_cache()
    warm = json.loads(app.handle("GET", "/ready", None, b"").body_bytes())
    warm2 = json.loads(app.handle("GET", "/ready", None, b"").body_bytes())
    assert cold == warm == warm2
    assert warm["ready"] is True
    assert warm["missing"] == []
    assert warm["basis"] == "ledger"
    assert warm["readonly"] is True


# ── 2. 语义：迁移 / 换库 / 账本推进必须失效；动态字段保持新鲜 ────────────────


def test_schema_cache_invalidates_on_ddl_migration(tmp_path) -> None:
    """同路径同 inode 上跑 DDL（迁移）⇒ schema_version 变 ⇒ 缓存立刻失效。"""
    _schema_cache.clear_cache()
    path = str(tmp_path / "migrate.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE issues (id TEXT, title TEXT)")
    conn.commit()
    ro, _readonly = api_db.connect_readonly(path)
    try:
        assert guard.has_table(ro, "projects") is False
        assert guard.table_columns(ro, "issues") == {"id", "title"}
        missing_before = api_db.missing_surface(ro)
        assert "table:projects" in missing_before

        # 另一条连接做「迁移」：建表 + 加列（DDL 会 bump schema_version）
        writer = sqlite3.connect(path)
        try:
            writer.execute("CREATE TABLE projects (id TEXT, name TEXT)")
            writer.execute("ALTER TABLE issues ADD COLUMN revision INTEGER DEFAULT 0")
            writer.commit()
        finally:
            writer.close()

        assert guard.has_table(ro, "projects") is True
        assert "revision" in guard.table_columns(ro, "issues")
        missing_after = api_db.missing_surface(ro)
        assert "table:projects" not in missing_after
        assert "column:issues.revision" not in missing_after
    finally:
        ro.close()


def test_schema_cache_invalidates_when_db_file_replaced(tmp_path) -> None:
    """换库（同路径、新文件 = 新 inode）⇒ 旧缓存不得再命中。"""
    _schema_cache.clear_cache()
    path = tmp_path / "flow.db"
    first = sqlite3.connect(path)
    first.execute("CREATE TABLE table_only_in_old (x INTEGER)")
    first.commit()
    first.close()

    ro, _readonly = api_db.connect_readonly(str(path))
    try:
        assert guard.has_table(ro, "table_only_in_old") is True
    finally:
        ro.close()

    replacement = tmp_path / "replacement.db"
    other = sqlite3.connect(replacement)
    other.execute("CREATE TABLE table_only_in_new (y INTEGER)")
    other.commit()
    other.close()
    os.replace(replacement, path)  # 原子换库：inode 变了

    ro2, _readonly = api_db.connect_readonly(str(path))
    try:
        assert guard.has_table(ro2, "table_only_in_new") is True
        assert guard.has_table(ro2, "table_only_in_old") is False
    finally:
        ro2.close()


def test_schema_cache_key_tracks_migration_ledger(tmp_path) -> None:
    """迁移账本推进（哪怕没有 DDL）也是缓存键的一部分 ⇒ 旧 entry 不再命中。"""
    _schema_cache.clear_cache()
    path = str(tmp_path / "ledger.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE issues (id TEXT)")
    conn.execute("INSERT INTO schema_version (version) VALUES (23)")
    conn.commit()
    conn.close()

    ro, _readonly = api_db.connect_readonly(path)
    try:
        before = _schema_cache.cache_stats()["builds"]
        assert guard.has_table(ro, "issues") is True
        first_builds = _schema_cache.cache_stats()["builds"]
        assert first_builds == before + 1

        writer = sqlite3.connect(path)
        try:
            writer.execute("INSERT INTO schema_version (version) VALUES (24)")
            writer.commit()
        finally:
            writer.close()

        # 账本推进后换一条连接（HTTP 请求也是每请求一条新连接）⇒ 账本指纹变了 ⇒ 重建
        fresh, _readonly2 = api_db.connect_readonly(path)
        try:
            assert api_db.applied_versions(fresh) == {23, 24}
            assert guard.has_table(fresh, "issues") is True
            assert _schema_cache.cache_stats()["builds"] == first_builds + 1
        finally:
            fresh.close()
        # 同一连接内的账本读取（applied_versions）照旧现查，不吃缓存
        assert api_db.applied_versions(ro) == {23, 24}
        assert guard.has_table(ro, "issues") is True
        # 同连接凭据备忘里的账本指纹不变（DDL 才会触发整份重算）⇒ 不重复构建
        assert _schema_cache.cache_stats()["builds"] == first_builds + 1
    finally:
        ro.close()


def test_ready_dynamic_fields_stay_fresh_with_warm_cache(world) -> None:
    """缓存只覆盖静态 schema 事实：新增无主 active 凭据 ⇒ 下一个 /ready 立刻 WARN。"""
    w, _token = world
    app = w.app
    first = json.loads(app.handle("GET", "/ready", None, b"").body_bytes())
    assert first["agent_key_owner"]["missing_owner_uids"] == []
    assert not any("agent_keys_owner_missing" in item for item in first["warnings"])

    # 直写一行「无归属的老形态 active 凭据」（无 DDL ⇒ schema 指纹不变）
    writer = w.writer()
    try:
        writer.execute(
            "INSERT INTO agent_keys (key_hash, uid, label, aud, status, authz_epoch,"
            " created_at_ms) VALUES (?, ?, ?, ?, 'active', 0, 1)",
            ("0" * 64, "uid-orphan-353", "orphan", AUDIENCE),
        )
        writer.commit()
    finally:
        writer.close()

    second = json.loads(app.handle("GET", "/ready", None, b"").body_bytes())
    assert second["agent_key_owner"]["missing_owner_uids"] == ["uid-orphan-353"]
    assert any("agent_keys_owner_missing" in item for item in second["warnings"])
    # 只是 WARN：就绪结论不受影响，也不被缓存「糊」成不 ready
    assert second["ready"] is True

    # 清掉 orphan（仍旧无 DDL）⇒ 警告立刻消失
    writer = w.writer()
    try:
        writer.execute("DELETE FROM agent_keys WHERE uid = ?", ("uid-orphan-353",))
        writer.commit()
    finally:
        writer.close()
    third = json.loads(app.handle("GET", "/ready", None, b"").body_bytes())
    assert third["agent_key_owner"]["missing_owner_uids"] == []
    assert not any("agent_keys_owner_missing" in item for item in third["warnings"])


def test_authenticated_read_sees_new_issue_without_cache_invalidation(world) -> None:
    """认证读的业务数据保持新鲜：缓存预热后新插的 Issue 立刻可读。"""
    w, token = world
    app = w.app
    warm = app.handle("GET", f"/v1/issues/{ISSUE}", _headers(token), b"")
    assert warm.status == 200

    w.add_story("iss-353-new", PROJECT, title="新 Issue")
    fresh = app.handle("GET", "/v1/issues/iss-353-new", _headers(token), b"")
    assert fresh.status == 200, fresh.payload
    assert json.loads(fresh.body_bytes())["title"] == "新 Issue"


def test_guard_table_columns_returns_a_copy(world) -> None:
    """调用方改返回值改不到缓存（否则一次 ``discard`` 就毒化后续请求）。"""
    w, _token = world
    conn, _readonly = api_db.connect_readonly(w.db_path)
    try:
        first = guard.table_columns(conn, "issues")
        assert "id" in first
        first.discard("id")
        second = guard.table_columns(conn, "issues")
        assert "id" in second
    finally:
        api_db.close_quietly(conn)


# ── 3. 线程安全：并发冷启动不 stampede、不错读 ─────────────────────────────


def test_concurrent_cold_cache_builds_once_and_reads_consistently(world) -> None:
    """8 线程同时打未缓存的 schema：只构建一次，且每个线程都拿到同一份列集合。"""
    w, _token = world
    _schema_cache.clear_cache()
    before = _schema_cache.cache_stats()["builds"]
    results: list[frozenset[str]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker() -> None:
        try:
            conn, _readonly = api_db.connect_readonly(w.db_path)
            try:
                barrier.wait(timeout=10)
                cols = guard.table_columns(conn, "issues")
                assert guard.has_table(conn, "issues") is True
                with lock:
                    results.append(frozenset(cols))
            finally:
                api_db.close_quietly(conn)
        except BaseException as exc:  # noqa: BLE001 - 测试里把异常带回主线程断言
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == []
    assert len(results) == 8
    assert len(set(results)) == 1
    assert "id" in results[0] and "title" in results[0]
    assert _schema_cache.cache_stats()["builds"] == before + 1


# ── 4. 并发回归：8 worker 读不塌 ──────────────────────────────────────────


def _measure(app, target, headers, workers: int, calls: int) -> tuple[float, list[int]]:
    """w workers × calls 次请求 ⇒ (平均单请求毫秒, 状态码集合)。"""
    statuses: list[int] = []
    lock = threading.Lock()

    def one(_: int) -> None:
        resp = app.handle("GET", target, headers, b"", client="127.0.0.1")
        with lock:
            statuses.append(resp.status)

    # 预热一次（缓存构建不计入并发测量）
    app.handle("GET", target, headers, b"", client="127.0.0.1")
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(one, range(calls)))
    elapsed = time.perf_counter() - t0
    return elapsed / calls * 1000.0, sorted(set(statuses))


@pytest.mark.parametrize(
    ("target", "needs_auth"),
    [("/ready", False), (f"/v1/issues/{ISSUE}", True)],
    ids=["ready", "issue-read"],
)
def test_eight_worker_reads_do_not_collapse(world, target, needs_auth) -> None:
    """8 worker 并发读 /ready 与认证 /v1/issues/{id}：不发生数量级退化。

    阈值写法刻意留足 CI 抖动余量（CI/共享机比这里慢得多）：

    * **相对**：w=8 平均延迟 ≤ 3× 单线程平均延迟（issue 建议的 ~3× 口径）；
    * **绝对**：w=8 平均延迟 ≤ 500ms/请求（比修复后实测高两个数量级 —— 这条只拦
      「吞吐塌到个位数 req/s」的那种事故，不做微调，避免 flaky）。
    """
    w, token = world
    app = w.app
    headers = _headers(token) if needs_auth else None

    single_ms, single_status = _measure(app, target, headers, workers=1, calls=16)
    eight_ms, eight_status = _measure(app, target, headers, workers=8, calls=64)

    assert single_status == [200], single_ms
    assert eight_status == [200], eight_ms
    assert single_ms > 0
    assert eight_ms <= 3.0 * single_ms, (
        f"{target}: w=8 平均 {eight_ms:.1f}ms 超过单线程 {single_ms:.1f}ms 的 3×"
    )
    assert eight_ms <= 500.0, f"{target}: w=8 平均 {eight_ms:.1f}ms —— 数量级崩塌"
