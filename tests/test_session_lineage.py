"""Session lineage (root_session_id) + persistent story bindings tests.

Covers docs/design/session-and-memory.md:
- migration 016 (columns + story_session_bindings + backfill)
- root inheritance rules (TTL/token → inherit; manual_new/story_switch → new root)
- broken-chain queries (list_sessions_by_root survives a missing link)
- pure in-memory mode backward compatibility
- story_session_bindings persistence, unbind history, reactivation, flute scope
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from shepherd.gateway.core import (
    SessionManager,
    END_REASON_MANUAL_NEW,
    END_REASON_MODEL_SUGGESTED,
    END_REASON_STORY_SWITCH,
    END_REASON_TOKEN,
    END_REASON_TTL,
)
from shepherd.migration_runner import MigrationRunner

MIGRATIONS_DIR = (
    os.path.join(os.path.dirname(__file__), "..", "src", "shepherd", "migrations")
)
#: 载体专属迁移目录（``carrier-db: runtime``）——027/028 已迁出基线目录：
#: 它们讲的是 ``sessions`` / ``session_bindings``，属 runtime.db 的载体。
#: 拿默认目录跑 027 只会「找不到它」，拿 runtime 目录跑 non-runtime 库则会被
#: 载体声明整文件跳过（ADR 2026-11-26）⇒ 目录和库名必须成对。
RUNTIME_MIGRATIONS_DIR = (
    os.path.join(os.path.dirname(__file__), "..", "src", "shepherd", "migrations-runtime")
)

#: 模拟「v15 库」时保留的最高迁移版本（016 会话血缘之前的历史）
V15_MAX_VERSION = 15


def _migration_version(filename: str) -> int | None:
    """从迁移文件名里取版本号（``022_business_line_effective_layer.sql`` → 22）。

    取不到（非 ``NNN_`` 形态）→ ``None``，由调用方决定跳过。
    """
    match = re.match(r"^(\d{3})_", filename)
    return int(match.group(1)) if match else None


# ── helpers ─────────────────────────────────────

@pytest.fixture
def sm_db(tmp_path):
    """A DB-backed SessionManager (schema ensured)."""
    db = str(tmp_path / "runtime.db")
    sm = SessionManager(db_path=db, ttl=3600)
    sm.ensure_schema()
    yield sm, db


def _expiring_sm(tmp_path) -> SessionManager:
    """SessionManager whose sessions expire immediately (TTL=0)."""
    db = str(tmp_path / "runtime.db")
    sm = SessionManager(db_path=db, ttl=0)
    sm.ensure_schema()
    return sm


def _row(db: str | None, session_id: str):
    assert db
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT id, root_session_id, parent_session_id, end_reason, ended_at "
        "FROM sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    conn.close()
    return row


# ── Migration 016 ───────────────────────────────

class TestMigration016:

    def _migrations_without_016(self, tmp_path) -> str:
        """把「版本 ≤ 15」的迁移拷进临时目录（模拟一个 v15 旧库）。

        过滤按**文件名里的版本号**，不手写 glob 名单 —— 名单式写法每加一个迁移都得
        回来同步，漏一次就把未来版本的迁移混进这个「旧库」（022 就这样混进了没有 021
        建表语句的库，补列 DDL 撞上不存在的表）。版本号过滤让 fixture 对将来的迁移
        自动正确，不必再回来改清单。
        """
        dst = str(tmp_path / "migrations-v15")
        os.makedirs(dst, exist_ok=True)
        for filename in os.listdir(MIGRATIONS_DIR):
            if not filename.endswith(".sql"):
                continue
            version = _migration_version(filename)
            if version is None or version > V15_MAX_VERSION:
                continue
            shutil.copy2(os.path.join(MIGRATIONS_DIR, filename), dst)
        return dst

    def test_v15_fixture_holds_no_migration_newer_than_15(self, tmp_path):
        """fixture 自检：模拟出的「v15 库」里不得含任何版本 > 15 的迁移。"""
        dst = self._migrations_without_016(tmp_path)
        versions = sorted(
            v for v in (_migration_version(n) for n in os.listdir(dst)) if v is not None
        )
        assert versions == list(range(1, V15_MAX_VERSION + 1))

    def test_016_backfills_existing_sessions_and_adds_bindings(self, tmp_path):
        """016 applies on a v15 DB: existing sessions become their own root and
        story_session_bindings is created."""
        db = str(tmp_path / "memory.db")
        v15_dir = self._migrations_without_016(tmp_path)
        runner15 = MigrationRunner(db_path=db, migrations_dir=v15_dir)
        applied15 = runner15.run_all()
        assert len(applied15) == 15

        # Pre-016 rows — no lineage columns yet
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO sessions (id, profile_id, user_id, platform, mode) VALUES ('sess-old-1', 'p1', 'ou_a', 'feishu', 'daily')"
        )
        conn.execute(
            "INSERT INTO sessions (id, profile_id, user_id, platform, mode) VALUES ('sess-old-2', 'p1', 'ou_b', 'feishu', 'daily')"
        )
        conn.commit()
        conn.close()

        # Apply 016 from the real migrations dir
        runner16 = MigrationRunner(db_path=db, migrations_dir=MIGRATIONS_DIR)
        pending = [m for m in runner16.get_pending_migrations() if m.version == 16]
        assert pending, "016 should be pending on a v15 database"
        for mig in pending:
            runner16.apply(mig)

        conn = sqlite3.connect(db)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
        for expected in ["root_session_id", "parent_session_id", "end_reason"]:
            assert expected in cols
        rows = conn.execute(
            "SELECT id, root_session_id FROM sessions WHERE id LIKE 'sess-old%'"
        ).fetchall()
        conn.close()
        # Backfill: every existing session is its own root
        assert sorted(rows) == [("sess-old-1", "sess-old-1"), ("sess-old-2", "sess-old-2")]

        conn = sqlite3.connect(db)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        conn.close()
        assert "story_session_bindings" in tables


# ── Root lineage (DB-backed) ────────────────────

class TestRootLineageDb:

    def test_new_session_root_is_self(self, sm_db):
        sm, db = sm_db
        sid = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        assert sm.get_root_session_id(sid) == sid
        assert len(sm.list_sessions_by_root(sid)) == 1

    def test_ttl_expiry_inherits_root(self, tmp_path):
        sm = _expiring_sm(tmp_path)
        s1 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        s2 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")  # s1 TTL-sealed → inherit
        assert s2 != s1
        assert sm.get_root_session_id(s2) == s1
        # end_reason recorded on the sealed row
        row = _row(sm.db_path, s1)
        assert row["end_reason"] == END_REASON_TTL
        assert row["ended_at"] is not None

    def test_ttl_chain_parents(self, tmp_path):
        sm = _expiring_sm(tmp_path)
        s1 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        s2 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        s3 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        assert sm.get_root_session_id(s3) == s1
        assert _row(sm.db_path, s2)["parent_session_id"] == s1
        assert _row(sm.db_path, s3)["parent_session_id"] == s2

    def test_manual_new_opens_new_root(self, tmp_path):
        sm = _expiring_sm(tmp_path)
        s1 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        sm.end_session("ou_a", "oc_a", end_reason=END_REASON_MANUAL_NEW)
        s2 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        assert sm.get_root_session_id(s2) == s2
        assert sm.get_root_session_id(s2) != s1
        # sealed row carries manual_new
        assert _row(sm.db_path, s1)["end_reason"] == END_REASON_MANUAL_NEW

    def test_story_switch_opens_new_root(self, tmp_path):
        sm = _expiring_sm(tmp_path)
        s1 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        sm.end_session("ou_a", "oc_a", end_reason=END_REASON_STORY_SWITCH)
        s2 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        assert sm.get_root_session_id(s2) == s2

    def test_model_suggested_opens_new_root(self, tmp_path):
        sm = _expiring_sm(tmp_path)
        s1 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        sm.end_session("ou_a", "oc_a", end_reason=END_REASON_MODEL_SUGGESTED)
        s2 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        assert sm.get_root_session_id(s2) == s2

    def test_token_seal_inherits_root(self, sm_db):
        sm, db = sm_db
        s1 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        ended = sm.maybe_end(s1, token_usage=90000, budget=100000)
        assert ended is True
        s2 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        assert sm.get_root_session_id(s2) == s1
        assert _row(db, s1)["end_reason"] == END_REASON_TOKEN

    def test_reuse_within_ttl_keeps_root(self, sm_db):
        sm, db = sm_db
        s1 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        s2 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")  # hot path reuse
        assert s2 == s1

    def test_different_users_do_not_share_root(self, tmp_path):
        sm = _expiring_sm(tmp_path)
        a1 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        a2 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")  # inherit root a1
        b1 = sm.get_or_create("ou_b", "oc_b", "dm", "p1")
        assert sm.get_root_session_id(b1) == b1
        assert sm.get_root_session_id(a2) == a1

    def test_broken_chain_query_still_returns_all(self, sm_db):
        """Deleting a middle session must not hide its siblings (root anchor)."""
        sm, db = sm_db
        sm.ttl = 0
        s1 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        s2 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        s3 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        assert sm.get_root_session_id(s3) == s1

        # Simulate a broken link: s2's row disappears entirely
        conn = sqlite3.connect(db)
        conn.execute("DELETE FROM sessions WHERE id = ?", (s2,))
        conn.commit()
        conn.close()

        lineage = sm.get_lineage(s3)
        assert lineage["root_session_id"] == s1
        ids = {r["id"] for r in lineage["sessions"]}
        assert s1 in ids and s3 in ids

    def test_get_lineage_shape(self, tmp_path):
        sm = _expiring_sm(tmp_path)
        s1 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        s2 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        lineage = sm.get_lineage(s2)
        assert lineage["session_id"] == s2
        assert lineage["root_session_id"] == s1
        assert lineage["chain"] == [s2, s1]
        assert {r["id"] for r in lineage["sessions"]} == {s1, s2}

    # ── 身份粘性 vs TTL（跨通道同一段对话，但**不许**压过 TTL）──────────
    # 契约：绑定只保证「同一段对话」跨通道复用，不保证「永不结束」。
    # 判据两端都要在：① TTL 内跨通道命中同一 session（正例）；
    #               ② 超出 ttl 必须封存（end_reason=ttl）+ 解绑 + 开新会话（回归）。

    def test_identity_sticky_across_channels_within_ttl(self, tmp_path):
        """正例：同一 user_id 从飞书 / 网页两个 chat key 说话 → 同一 session."""
        sm = SessionManager(db_path=str(tmp_path / "runtime.db"), ttl=3600)
        sm.ensure_schema()
        s_feishu = sm.get_or_create("ou_a", "oc_feishu", "dm", "p1")
        s_web = sm.get_or_create("ou_a", "web:acc-1", "dm", "p1")
        assert s_web == s_feishu, "身份粘性被破坏：跨通道没命中同一段对话"
        assert sm.bound_session("ou_a") == s_feishu

    def test_identity_binding_yields_to_ttl(self, tmp_path):
        """回归（根因 A）：绑定会话的 DB 活跃时间超过 ttl ⇒ 必须封存 + 解绑 + 开新会话."""
        sm = SessionManager(db_path=str(tmp_path / "runtime.db"), ttl=3600)
        sm.ensure_schema()
        s1 = sm.get_or_create("ou_a", "oc_feishu", "dm", "p1")
        # 做旧到 ttl 之外（DB 活跃时间才是 TTL 真源，内存 last_active 不算）
        with sm._db_connect() as conn:
            conn.execute(
                "UPDATE sessions SET updated_at = datetime('now','localtime','-2 hours') "
                "WHERE id = ?",
                (s1,),
            )
        s2 = sm.get_or_create("ou_a", "oc_feishu", "dm", "p1")
        assert s2 != s1, "身份粘性压过了 TTL：TTL 永远不触发"
        # 封存留痕 + 解绑（下一次不再粘住旧会话）
        row = _row(sm.db_path, s1)
        assert row["end_reason"] == END_REASON_TTL
        assert row["ended_at"] is not None
        assert sm.bound_session("ou_a") == s2
        # 血缘照旧：TTL 自然延续 → 继承 root
        assert sm.get_root_session_id(s2) == s1


# ── Pure in-memory mode ─────────────────────────

class TestMemoryModeLineage:

    def test_root_defaults_to_self(self):
        sm = SessionManager()
        sid = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        assert sm.get_root_session_id(sid) == sid
        lineage = sm.get_lineage(sid)
        assert lineage["root_session_id"] == sid

    def test_manual_new_in_memory(self):
        sm = SessionManager()
        s1 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        sm.end_session("ou_a", "oc_a")  # manual_new default
        s2 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        assert sm.get_root_session_id(s2) == s2

    def test_ttl_expiry_memory_mode_inherits(self):
        sm = SessionManager(ttl=0)
        s1 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        s2 = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        assert s2 != s1
        assert sm.get_root_session_id(s2) == s1

    def test_query_methods_safe_in_memory(self):
        sm = SessionManager()
        sid = sm.get_or_create("ou_a", "oc_a", "dm", "p1")
        assert sm.list_sessions_by_root(sid) != []
        assert sm.list_sessions_for_story("story-x") == []
        assert sm.get_story_bindings("story-x") == []
        assert sm.list_stories_for_session(sid) == []

    def test_end_session_memory_returns_false_when_nothing_active(self):
        sm = SessionManager()
        assert sm.end_session("ou_a", "oc_a") is False
        # marker still set: next created session is a fresh root
        s1 = sm.get_or_create("ou_a", "oc_a", "dm")
        assert sm.get_root_session_id(s1) == s1


# ── Persistent story bindings ───────────────────

class TestStoryBindings:

    def _sm(self, tmp_path) -> SessionManager:
        sm = SessionManager(db_path=str(tmp_path / "runtime.db"), ttl=3600)
        sm.ensure_schema()
        return sm

    def test_bind_and_query_by_story(self, tmp_path):
        sm = self._sm(tmp_path)
        sid = sm.get_or_create("ou_a", "oc_a", "dm")
        ok = sm.bind_story("story-A", sid, profile_id="p1", user_id="ou_a", chat_id="oc_a")
        assert ok is True
        rows = sm.list_sessions_for_story("story-A")
        assert len(rows) == 1
        assert rows[0]["session_id"] == sid
        assert rows[0]["profile_id"] == "p1"
        assert sm.get_story_bindings("story-A")[0]["scope"] == "internal"

    def test_idempotent_bind(self, tmp_path):
        sm = self._sm(tmp_path)
        sid = sm.get_or_create("ou_a", "oc_a", "dm")
        sm.bind_story("story-A", sid, user_id="ou_a", chat_id="oc_a")
        assert sm.bind_story("story-A", sid, user_id="ou_a", chat_id="oc_a") is False
        assert len(sm.list_sessions_for_story("story-A")) == 1

    def test_unbind_keeps_history_and_restore_returns_active_only(self, tmp_path):
        sm = self._sm(tmp_path)
        sid = sm.get_or_create("ou_a", "oc_a", "dm")
        sm.bind_story("story-A", sid, user_id="ou_a", chat_id="oc_a")
        assert len(sm.restore_active_bindings(scope="internal")) == 1
        n = sm.unbind_story("oc_a", "ou_a", story_id="story-A")
        assert n == 1
        # history kept, active view empty
        assert sm.get_story_bindings("story-A") == []
        assert len(sm.get_story_bindings("story-A", include_unbound=True)) == 1
        assert sm.restore_active_bindings(scope="internal") == []

    def test_rebind_reactivates_same_row(self, tmp_path):
        sm = self._sm(tmp_path)
        sid = sm.get_or_create("ou_a", "oc_a", "dm")
        sm.bind_story("story-A", sid, user_id="ou_a", chat_id="oc_a")
        sm.unbind_story("oc_a", "ou_a", story_id="story-A")
        # same (story, session, scope) again → reactivate, not a duplicate
        assert sm.bind_story("story-A", sid, user_id="ou_a", chat_id="oc_a") is False
        rows = sm.get_story_bindings("story-A", include_unbound=True)
        assert len(rows) == 1
        assert rows[0]["unbound_at"] is None

    def test_multiple_sessions_one_story_1n(self, tmp_path):
        sm = self._sm(tmp_path)
        sm.ttl = 0
        s1 = sm.get_or_create("ou_a", "oc_a", "dm")
        s2 = sm.get_or_create("ou_a", "oc_a", "dm")
        sm.bind_story("story-A", s1, user_id="ou_a", chat_id="oc_a")
        sm.bind_story("story-A", s2, user_id="ou_a", chat_id="oc_a")
        rows = sm.list_sessions_for_story("story-A")
        assert {r["session_id"] for r in rows} == {s1, s2}

    def test_flute_scope_binding_with_conv_id(self, tmp_path):
        sm = self._sm(tmp_path)
        sid = sm.get_or_create("ou_f", "flute:chan", "dm")
        sm.bind_story(
            "story-F", sid, scope="flute", flute_conv_id="conv-42",
            profile_id="p1", user_id="ou_f", chat_id="flute:chan",
        )
        rows = sm.get_story_bindings("story-F")
        assert len(rows) == 1
        assert rows[0]["scope"] == "flute"
        assert rows[0]["flute_conv_id"] == "conv-42"
        # flute bindings are NOT part of the internal restore set
        assert sm.restore_active_bindings(scope="internal") == []

    def test_list_stories_for_session_includes_unbound_history(self, tmp_path):
        sm = self._sm(tmp_path)
        sid = sm.get_or_create("ou_a", "oc_a", "dm")
        sm.bind_story("story-A", sid, user_id="ou_a", chat_id="oc_a")
        sm.bind_story("story-B", sid, user_id="ou_a", chat_id="oc_a")
        sm.unbind_story("oc_a", "ou_a", story_id="story-A")
        stories = sm.list_stories_for_session(sid)
        ids = {s["story_id"] for s in stories}
        assert ids == {"story-A", "story-B"}

    def test_current_session_id_helper(self, tmp_path):
        sm = self._sm(tmp_path)
        assert sm.current_session_id("ou_a", "oc_a") == ""
        sid = sm.get_or_create("ou_a", "oc_a", "dm")
        assert sm.current_session_id("ou_a", "oc_a") == sid

    def test_bind_no_db_is_noop(self):
        sm = SessionManager()
        assert sm.bind_story("story-A", "sess-1", user_id="ou_a", chat_id="oc_a") is False
        assert sm.unbind_story("oc_a", "ou_a") == 0
        assert sm.restore_active_bindings() == []

    def test_chat_level_binding_allows_empty_session(self, tmp_path):
        """Bindings may be chat-level ('' session) when no session exists yet."""
        sm = self._sm(tmp_path)
        assert sm.bind_story("story-A", "", user_id="ou_a", chat_id="oc_a") is True
        rows = sm.get_story_bindings("story-A")
        assert rows[0]["session_id"] == ""

    def test_restart_simulation_recovers_active_bindings(self, tmp_path):
        """Gateway restart: a fresh SessionManager on the same DB restores rows."""
        db = str(tmp_path / "runtime.db")
        sm1 = SessionManager(db_path=db, ttl=3600)
        sm1.ensure_schema()
        sid = sm1.get_or_create("ou_a", "oc_a", "dm")
        sm1.bind_story("story-A", sid, profile_id="p1", user_id="ou_a", chat_id="oc_a")

        # "Restart": brand-new manager, same DB
        sm2 = SessionManager(db_path=db, ttl=3600)
        sm2.ensure_schema()
        rows = sm2.restore_active_bindings(scope="internal")
        assert len(rows) == 1
        assert rows[0]["story_id"] == "story-A"
        assert rows[0]["chat_id"] == "oc_a"
        assert rows[0]["user_id"] == "ou_a"


# ── run_feishu binding wiring (AST-extracted helpers) ──
# run_feishu.py has heavy module-level deps (LLM / WS / creds), so the repo
# convention (test_run_feishu_*) is to AST-extract the helpers under test.

def _extract_rf_binding_helpers():
    from shepherd.gateway.core import END_REASON_STORY_SWITCH as _reason

    rf = os.path.join(os.path.dirname(__file__), "..", "src", "shepherd", "gateway", "run_feishu.py")
    tree = ast.parse(Path(rf).read_text(encoding="utf-8"))
    names = {
        "_session_manager", "_bind_session_story", "_get_session_story",
        "_unbind_session_story", "_restore_story_bindings",
    }
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert len(fns) == len(names), [n.name for n in fns]
    mod = ast.Module(body=fns, type_ignores=[])
    ns: dict = {
        "print": print,
        "PROFILE": "test-profile",
        "END_REASON_STORY_SWITCH": _reason,
        "_session_story_map": {},
        "_current_bind_context": {},
        # 双读期旧键映射（uid → open_id）。模块级全局，被测函数直接读它 ——
        # 不补进命名空间会 NameError，整套绑定/切换/恢复焦点用例从未真正跑过。
        "_identity_open_ids": {},
    }
    exec(compile(mod, "<rf:bindings>", "exec"), ns)
    return ns


class TestRunFeishuBindingWiring:

    def _fresh_ns_with_gateway(self, tmp_path):
        ns = _extract_rf_binding_helpers()
        db = str(tmp_path / "runtime.db")
        sm = SessionManager(db_path=db, ttl=3600)
        sm.ensure_schema()

        class FakeGw:
            pass

        gw = FakeGw()
        gw.session_manager = sm
        ns["gateway"] = gw
        return ns, sm, db

    def test_bind_switch_seals_and_rebinds(self, tmp_path):
        ns, sm, db = self._fresh_ns_with_gateway(tmp_path)
        u, c = "ou_switch", "oc_dm"
        s_a = sm.get_or_create(u, c, "dm")
        ns["_bind_session_story"](c, u, "story-A")
        ns["_bind_session_story"](c, u, "story-B")  # A→B switch

        assert ns["_get_session_story"](c, u) == "story-B"
        # old story unbound (history), new story bound & active
        assert sm.get_story_bindings("story-A") == []
        assert len(sm.get_story_bindings("story-A", include_unbound=True)) == 1
        assert len(sm.get_story_bindings("story-B")) == 1
        # the old session was sealed with story_switch
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT end_reason, ended_at FROM sessions WHERE id = ?", (s_a,)
        ).fetchone()
        conn.close()
        assert row["end_reason"] == END_REASON_STORY_SWITCH
        assert row["ended_at"] is not None

    def test_restart_restores_focus_map(self, tmp_path):
        ns, sm1, db = self._fresh_ns_with_gateway(tmp_path)
        u, c = "ou_restart", "oc_dm"
        sm1.get_or_create(u, c, "dm")
        ns["_bind_session_story"](c, u, "story-A")

        # Simulate gateway restart: fresh manager + empty hot map
        ns["_session_story_map"].clear()
        sm2 = SessionManager(db_path=db, ttl=3600)
        sm2.ensure_schema()
        ns["gateway"].session_manager = sm2
        ns["_restore_story_bindings"]()
        assert ns["_get_session_story"](c, u) == "story-A"

        # unbind after restart is persisted
        old = ns["_unbind_session_story"](c, u)
        assert old == "story-A"
        assert ns["_get_session_story"](c, u) is None
        assert len(sm2.get_story_bindings("story-A", include_unbound=True)) == 1

    def test_map_only_when_no_gateway(self):
        """Without a gateway (early boot / isolated call) helpers stay map-only."""
        ns = _extract_rf_binding_helpers()
        ns["_bind_session_story"]("oc_dm", "ou_x", "story-A")
        assert ns["_get_session_story"]("oc_dm", "ou_x") == "story-A"
        assert ns["_unbind_session_story"]("oc_dm", "ou_x") == "story-A"


# ── 会话作用域（三维键）· Session scope: profile × user × chat ──────────
#
# 背景（卡片 会话作用域改造（一））：飞书入口的身份键从 open_id 改成跨应用统一的 uid 后，
# 所有智能体看到同一个 user_id ⇒ 只按 user_id 找会话必然串号（新建的智能体读到
# 默认智能体（牧羊人）的会话）。「同一段对话」必须三维同 match：
#     profile_id = 哪个智能体 · user_id = 谁 · chat_id = 哪个对话
# 安全底线：路由前的入站（profile_id="")不得复用任何已有会话（fail-closed）。


class TestSessionScope:

    def _sm(self, tmp_path):
        db = str(tmp_path / "runtime.db")
        sm = SessionManager(db_path=db, ttl=3600)
        sm.ensure_schema()
        return sm, db

    def test_two_profiles_same_user_same_chat_do_not_share(self, tmp_path):
        """① 两个 profile + 同一 user + 同一 chat：各自不同会话，互相读不到消息。"""
        sm, db = self._sm(tmp_path)
        u, c = "uid-1", "oc_chat"
        s_a = sm.get_or_create(u, c, "dm", "agent-a")
        s_b = sm.get_or_create(u, c, "dm", "agent-b")
        assert s_a != s_b, "两个智能体共用了一段会话（串号）"

        sm.save_message(s_a, "user", "只属于 A 的话")
        assert [m["content"] for m in sm.load_messages(s_a)] == ["只属于 A 的话"]
        assert sm.load_messages(s_b) == [], "B 读到了 A 会话里的消息"

        # 各自再命中自己的（复用不能被维度改动破坏）
        assert sm.get_or_create(u, c, "dm", "agent-a") == s_a
        assert sm.get_or_create(u, c, "dm", "agent-b") == s_b

        # DB 里 chat_id 真的落了值（否则三维查询只是内存里的假象）
        conn = sqlite3.connect(db)
        rows = dict(
            conn.execute("SELECT id, chat_id FROM sessions WHERE id IN (?,?)", (s_a, s_b))
        )
        conn.close()
        assert rows == {s_a: c, s_b: c}

    def test_same_profile_different_chat_do_not_share(self, tmp_path):
        """② 同一 profile + 同一 user + 不同 chat：冷路径（DB 查询）不串。

        验收 #2 指的是「SQL 里没有 chat_id」⇒ ``_db_find_active`` 按 user 命中别的
        对话。这里把粘性绑定摘掉（等价于「不是同一段对话」/ 绑定作废后的冷启动），
        验证的就是那处 SQL 已经按 chat 分家。
        """
        sm, db = self._sm(tmp_path)
        u = "uid-1"
        s_dm = sm.get_or_create(u, "oc_dm", "dm", "agent-a")
        sm._unbind_session(u, s_dm)   # 摘掉粘性绑定 → 走冷路径
        s_group = sm.get_or_create(u, "oc_group", "group", "agent-a")
        assert s_dm != s_group, "同一智能体下不同对话在冷路径上共用了会话"

        sm.save_message(s_dm, "user", "私聊里的话")
        assert sm.load_messages(s_group) == []

    def test_identity_binding_merges_within_chat_type_only(self, tmp_path):
        """粘性绑定 = 智能体 + 身份 + **语境**：同语境跨通道合并，跨语境不合并。

        绑定的目的只有一条 —— **跨通道**连续（飞书 ↔ 网页 ↔ 桌面），不是跨
        **语境**连续。私聊和群聊是不同受众：把群聊上下文粘进一对一私聊是隐私
        问题，比丢粘性严重得多 ⇒ ``chat_type`` 进绑定主键（会话作用域改造（二） 裁定）。
        """
        sm, _ = self._sm(tmp_path)
        u = "uid-1"
        # ① 同 chat_type（dm）跨通道：飞书 DM 与网页 DM 共用同一段会话
        s_feishu_dm = sm.get_or_create(u, "oc_feishu_dm", "dm", "agent-a")
        assert sm.get_or_create(u, "web_dm", "dm", "agent-a") == s_feishu_dm
        # ② 跨 chat_type（dm ↔ group）：各自独立会话，谁也不能续上谁
        s_group = sm.get_or_create(u, "oc_group", "group", "agent-a")
        assert s_group != s_feishu_dm, "群聊复用了私聊会话（群内容会被粘进一对一对话）"
        assert sm.get_or_create(u, "oc_feishu_dm", "dm", "agent-a") == s_feishu_dm
        assert sm.get_or_create(u, "oc_group", "group", "agent-a") == s_group
        # ③ 内容不串：群消息在私聊会话里读不到（反之亦然）
        sm.save_message(s_group, "user", "群里说的话")
        assert [m["content"] for m in sm.load_messages(s_feishu_dm)] == []
        assert [m["content"] for m in sm.load_messages(s_group)] == ["群里说的话"]

    def test_empty_profile_never_reuses(self, tmp_path):
        """③ 空 profile（路由前）：不复用任何旧会话，必定新建。"""
        sm, db = self._sm(tmp_path)
        u, c = "uid-1", "oc_dm"
        s_real = sm.get_or_create(u, c, "dm", "agent-a")

        s_empty1 = sm.get_or_create(u, c, "dm", "")   # 路由前第一次
        s_empty2 = sm.get_or_create(u, c, "dm", "")   # 路由前第二次
        assert s_empty1 != s_real, "空 profile 命中了 agent-a 的会话"
        assert s_empty2 != s_empty1, "空 profile 复用了上一次的会话（fail-closed 底线被破）"
        # 空 profile 不写绑定：写进去也读不到，只会留假状态
        assert sm.bound_session(u, "") == s_real

    def test_legacy_bindings_invalidated_and_rebuildable(self, tmp_path, caplog):
        """④ 存量 binding 作废（条数记日志）+ 作废后同一 profile 能重建绑定。"""
        db = str(tmp_path / "runtime.db")
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE session_bindings ("
            " user_id TEXT PRIMARY KEY,"
            " session_id TEXT NOT NULL,"
            " updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))"
        )
        conn.execute(
            "INSERT INTO session_bindings(user_id, session_id) VALUES ('u1','s-old-1')"
        )
        conn.execute(
            "INSERT INTO session_bindings(user_id, session_id) VALUES ('u2','s-old-2')"
        )
        conn.commit()
        conn.close()

        with caplog.at_level("WARNING", logger="shepherd.gateway.core"):
            sm = SessionManager(db_path=db, ttl=3600)   # ctor 里换表
        sm.ensure_schema()

        assert any(
            "作废存量绑定 2 条" in rec.getMessage() for rec in caplog.records
        ), [rec.getMessage() for rec in caplog.records]

        conn = sqlite3.connect(db)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(session_bindings)")}
        left = conn.execute("SELECT COUNT(*) FROM session_bindings").fetchone()[0]
        conn.close()
        assert "profile_id" in cols, "老表没有换成 (profile_id, user_id, chat_type) 主键"
        assert "chat_type" in cols, "老表没有补语境维度（群/私聊会被粘到一起）"
        assert left == 0, "存量绑定没有被作废"

        # 换表之后：同一 profile 正常重建绑定
        sid = sm.get_or_create("u1", "oc_dm", "dm", "agent-a")
        assert sm.bound_session("u1", "agent-a") == sid


# ── Migration 027 ───────────────────────────────

def _migrations_upto(tmp_path, max_version: int) -> str:
    """把「版本 ≤ max_version」的迁移拷进临时目录（模拟一个旧库）。"""
    dst = str(tmp_path / f"migrations-v{max_version}")
    os.makedirs(dst, exist_ok=True)
    for filename in os.listdir(MIGRATIONS_DIR):
        if not filename.endswith(".sql"):
            continue
        version = _migration_version(filename)
        if version is None or version > max_version:
            continue
        shutil.copy2(os.path.join(MIGRATIONS_DIR, filename), dst)
    return dst


class TestMigration027:

    def test_027_adds_chat_scope_and_cleans_residue(self, tmp_path):
        # 027 属 runtime 载体：① 库必须叫 runtime.db（载体按**库文件名**判定，
        # 叫 memory.db 会被判为错配 ⇒ 整文件跳过 + 账本照记 ⇒ 断言依旧红）；
        # ② migrations_dir 必须指向 migrations-runtime/（默认目录里已没有 027）。
        db = str(tmp_path / "runtime.db")
        pre_dir = _migrations_upto(tmp_path, 26)
        pre = MigrationRunner(db_path=db, migrations_dir=pre_dir)
        assert len(pre.run_all()) == 26

        conn = sqlite3.connect(db)
        # ① 正常历史会话（有消息）：chat_id 无从得知 ⇒ 保持 ''
        conn.execute(
            "INSERT INTO sessions (id, profile_id, user_id, platform, mode, message_count) "
            "VALUES ('sess-old-1', 'muyangren', 'uid-1', 'feishu', 'daily', 7)"
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, content) VALUES ('sess-old-1','user','hi')"
        )
        # ② 空 profile + 0 消息 + 未封存 = 启动残留 ⇒ 该被清理
        conn.execute(
            "INSERT INTO sessions (id, profile_id, user_id, platform, mode) "
            "VALUES ('sess-shell', '', 'uid-1', 'feishu', 'daily')"
        )
        # ③ 空 profile 但有消息（路由失败、消息已存）⇒ 必须留下
        conn.execute(
            "INSERT INTO sessions (id, profile_id, user_id, platform, mode) "
            "VALUES ('sess-shell-with-msg', '', 'uid-2', 'feishu', 'daily')"
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, content) "
            "VALUES ('sess-shell-with-msg','user','km')"
        )
        conn.commit()
        conn.close()

        runner = MigrationRunner(db_path=db, migrations_dir=RUNTIME_MIGRATIONS_DIR)
        pending = [m for m in runner.get_pending_migrations() if m.version == 27]
        assert pending, "027 在 v26 库上应当是待应用状态（runtime 目录 + runtime.db）"
        for mig in pending:
            runner.apply(mig)

        conn = sqlite3.connect(db)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
        ids = {r[0] for r in conn.execute("SELECT id FROM sessions")}
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(sessions)")}
        chat = dict(
            conn.execute("SELECT id, chat_id FROM sessions WHERE id = 'sess-old-1'")
        )
        conn.close()

        assert "chat_id" in cols
        assert "idx_sessions_scope" in indexes
        assert chat["sess-old-1"] == "", "旧会话的 chat 维度被猜出来了（会把脏数据固化）"
        assert "sess-shell" not in ids, "空 profile + 0 消息的残留会话没被清理"
        assert "sess-shell-with-msg" in ids, "有消息的空 profile 会话被误删（丢数据）"
        assert "sess-old-1" in ids
