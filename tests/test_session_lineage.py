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
        sid = sm.get_or_create("ou_a", "oc_a", "dm")
        assert sm.get_root_session_id(sid) == sid
        assert len(sm.list_sessions_by_root(sid)) == 1

    def test_ttl_expiry_inherits_root(self, tmp_path):
        sm = _expiring_sm(tmp_path)
        s1 = sm.get_or_create("ou_a", "oc_a", "dm")
        s2 = sm.get_or_create("ou_a", "oc_a", "dm")  # s1 TTL-sealed → inherit
        assert s2 != s1
        assert sm.get_root_session_id(s2) == s1
        # end_reason recorded on the sealed row
        row = _row(sm.db_path, s1)
        assert row["end_reason"] == END_REASON_TTL
        assert row["ended_at"] is not None

    def test_ttl_chain_parents(self, tmp_path):
        sm = _expiring_sm(tmp_path)
        s1 = sm.get_or_create("ou_a", "oc_a", "dm")
        s2 = sm.get_or_create("ou_a", "oc_a", "dm")
        s3 = sm.get_or_create("ou_a", "oc_a", "dm")
        assert sm.get_root_session_id(s3) == s1
        assert _row(sm.db_path, s2)["parent_session_id"] == s1
        assert _row(sm.db_path, s3)["parent_session_id"] == s2

    def test_manual_new_opens_new_root(self, tmp_path):
        sm = _expiring_sm(tmp_path)
        s1 = sm.get_or_create("ou_a", "oc_a", "dm")
        sm.end_session("ou_a", "oc_a", end_reason=END_REASON_MANUAL_NEW)
        s2 = sm.get_or_create("ou_a", "oc_a", "dm")
        assert sm.get_root_session_id(s2) == s2
        assert sm.get_root_session_id(s2) != s1
        # sealed row carries manual_new
        assert _row(sm.db_path, s1)["end_reason"] == END_REASON_MANUAL_NEW

    def test_story_switch_opens_new_root(self, tmp_path):
        sm = _expiring_sm(tmp_path)
        s1 = sm.get_or_create("ou_a", "oc_a", "dm")
        sm.end_session("ou_a", "oc_a", end_reason=END_REASON_STORY_SWITCH)
        s2 = sm.get_or_create("ou_a", "oc_a", "dm")
        assert sm.get_root_session_id(s2) == s2

    def test_model_suggested_opens_new_root(self, tmp_path):
        sm = _expiring_sm(tmp_path)
        s1 = sm.get_or_create("ou_a", "oc_a", "dm")
        sm.end_session("ou_a", "oc_a", end_reason=END_REASON_MODEL_SUGGESTED)
        s2 = sm.get_or_create("ou_a", "oc_a", "dm")
        assert sm.get_root_session_id(s2) == s2

    def test_token_seal_inherits_root(self, sm_db):
        sm, db = sm_db
        s1 = sm.get_or_create("ou_a", "oc_a", "dm")
        ended = sm.maybe_end(s1, token_usage=90000, budget=100000)
        assert ended is True
        s2 = sm.get_or_create("ou_a", "oc_a", "dm")
        assert sm.get_root_session_id(s2) == s1
        assert _row(db, s1)["end_reason"] == END_REASON_TOKEN

    def test_reuse_within_ttl_keeps_root(self, sm_db):
        sm, db = sm_db
        s1 = sm.get_or_create("ou_a", "oc_a", "dm")
        s2 = sm.get_or_create("ou_a", "oc_a", "dm")  # hot path reuse
        assert s2 == s1

    def test_different_users_do_not_share_root(self, tmp_path):
        sm = _expiring_sm(tmp_path)
        a1 = sm.get_or_create("ou_a", "oc_a", "dm")
        a2 = sm.get_or_create("ou_a", "oc_a", "dm")  # inherit root a1
        b1 = sm.get_or_create("ou_b", "oc_b", "dm")
        assert sm.get_root_session_id(b1) == b1
        assert sm.get_root_session_id(a2) == a1

    def test_broken_chain_query_still_returns_all(self, sm_db):
        """Deleting a middle session must not hide its siblings (root anchor)."""
        sm, db = sm_db
        sm.ttl = 0
        s1 = sm.get_or_create("ou_a", "oc_a", "dm")
        s2 = sm.get_or_create("ou_a", "oc_a", "dm")
        s3 = sm.get_or_create("ou_a", "oc_a", "dm")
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
        s1 = sm.get_or_create("ou_a", "oc_a", "dm")
        s2 = sm.get_or_create("ou_a", "oc_a", "dm")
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
        s_feishu = sm.get_or_create("ou_a", "oc_feishu", "dm")
        s_web = sm.get_or_create("ou_a", "web:acc-1", "dm")
        assert s_web == s_feishu, "身份粘性被破坏：跨通道没命中同一段对话"
        assert sm.bound_session("ou_a") == s_feishu

    def test_identity_binding_yields_to_ttl(self, tmp_path):
        """回归（根因 A）：绑定会话的 DB 活跃时间超过 ttl ⇒ 必须封存 + 解绑 + 开新会话."""
        sm = SessionManager(db_path=str(tmp_path / "runtime.db"), ttl=3600)
        sm.ensure_schema()
        s1 = sm.get_or_create("ou_a", "oc_feishu", "dm")
        # 做旧到 ttl 之外（DB 活跃时间才是 TTL 真源，内存 last_active 不算）
        with sm._db_connect() as conn:
            conn.execute(
                "UPDATE sessions SET updated_at = datetime('now','localtime','-2 hours') "
                "WHERE id = ?",
                (s1,),
            )
        s2 = sm.get_or_create("ou_a", "oc_feishu", "dm")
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
        sid = sm.get_or_create("ou_a", "oc_a", "dm")
        assert sm.get_root_session_id(sid) == sid
        lineage = sm.get_lineage(sid)
        assert lineage["root_session_id"] == sid

    def test_manual_new_in_memory(self):
        sm = SessionManager()
        s1 = sm.get_or_create("ou_a", "oc_a", "dm")
        sm.end_session("ou_a", "oc_a")  # manual_new default
        s2 = sm.get_or_create("ou_a", "oc_a", "dm")
        assert sm.get_root_session_id(s2) == s2

    def test_ttl_expiry_memory_mode_inherits(self):
        sm = SessionManager(ttl=0)
        s1 = sm.get_or_create("ou_a", "oc_a", "dm")
        s2 = sm.get_or_create("ou_a", "oc_a", "dm")
        assert s2 != s1
        assert sm.get_root_session_id(s2) == s1

    def test_query_methods_safe_in_memory(self):
        sm = SessionManager()
        sid = sm.get_or_create("ou_a", "oc_a", "dm")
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
