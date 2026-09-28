"""创建归属（Story 的「谁创建的」）测试 —— ``flow_stories.created_by_incarnation``。

依据为本仓既定设计「**归属决定归档**」：

  > **Story 需要记录创建归属，精确到分身编号（或 human / timer）。**
  > 归档的**触发条件**由 Story 上的创建归属决定；归档的**执行者**是框架。

覆盖（三块）:

1. **迁移**：新库由 ``CREATE TABLE`` 直接带列；旧库 ``ensure_schema`` 幂等补列
   + 用既有 ``source_type`` **机械回填**（human → human / cron → timer）
   + 生产库副本上跑（不触碰原件）
2. **写入点**：``trigger_story``（唯一入口）按 ``source_type`` 机械解析创建归属；
   ``cron/story_carrier`` 创建定时 Story 时显式写 ``timer``
3. **取值口径**：``normalize_creator`` / ``is_incarnation_creator``（归档规则据此判）

术语以团队术语表为准（**具现**，不写「具象」）。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from types import SimpleNamespace

import pytest

import shepherd.flow.db as flow_db
from shepherd.cron import story_carrier as C
from shepherd.flow import trigger as T


#: 生产库（**只用于复制**出副本 —— 绝不写它）。
#:
#: 解析走**框架路径出口**，不用 ``Path.home()``：跑这段代码的可能是本机实例，
#: 也可能是外部工具（Claude Code / Codex 等）或另一个 profile —— 那些上下文的 HOME
#: 与生产实例不一定相同，``Path.home()`` 会指到一个**假库**（甚至空壳），
#: 用例就会以假前提跑下去。需要指定时用显式环境变量 ``SHEPHERD_PROD_FLOW_DB``。
def _resolve_prod_flow_db() -> str:
    explicit = os.environ.get("SHEPHERD_PROD_FLOW_DB", "").strip()
    if explicit:
        return explicit
    from shepherd.paths import get_flow_db_path

    return str(get_flow_db_path())


def _is_real_flow_db(path: str) -> bool:
    """**真库**判据：存在 **且** 含预期表。

    为什么不只判「文件存在」：WAL 模式下一次连接就会留下一个 4096 字节、**零张表**
    的空壳文件 —— 只判存在的话，空壳会骗过跳过条件，用例把它当生产库复制，
    然后在 ``no such table`` 上失败（或以假前提"通过"）。
    """
    if not path or not os.path.exists(path):
        return False
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='flow_stories'"
        ).fetchone() is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


PROD_FLOW_DB = _resolve_prod_flow_db()
HAS_PROD_FLOW_DB = _is_real_flow_db(PROD_FLOW_DB)

#: 旧库表结构（有 source_type / source_ref，**没有** created_by_incarnation）——
#: 即本次改动之前的 flow_stories（生产库当时的形态）。
LEGACY_TABLE = (
    "CREATE TABLE flow_stories ("
    "id TEXT PRIMARY KEY, title TEXT NOT NULL, content TEXT NOT NULL DEFAULT '', "
    "status TEXT NOT NULL DEFAULT 'open', assignee TEXT NOT NULL DEFAULT '', "
    "user_id TEXT NOT NULL DEFAULT '', source_type TEXT NOT NULL DEFAULT '', "
    "source_ref TEXT NOT NULL DEFAULT '', reply_channel TEXT NOT NULL DEFAULT 'none', "
    "flow TEXT NOT NULL DEFAULT '', flow_status TEXT NOT NULL DEFAULT '', "
    "created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')), "
    "updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')), archived_at TEXT)"
)


# ── fixtures ────────────────────────────────────────────────────

@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    """临时 flow.db：隔离 DB_PATH + 建 schema。"""
    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()

    def _conn():
        c = sqlite3.connect(db_path)
        c.row_factory = sqlite3.Row
        return c

    return SimpleNamespace(db_path=db_path, conn=_conn)


@pytest.fixture
def legacy_env(tmp_path, monkeypatch):
    """旧库（无 created_by_incarnation 列）+ 四种 source_type 的历史行。"""
    db_path = str(tmp_path / "old-flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)

    conn = sqlite3.connect(db_path)
    conn.execute(LEGACY_TABLE)
    rows = [
        ("story-old-human", "human", "人类建的需求"),
        ("story-old-cron", "cron", "定时建的"),
        ("story-old-tool", "agent-tool", "工具建的"),
        ("story-old-flute", "flute-request", "牧笛建的"),
        ("story-old-empty", "", "更早的（无 source_type）"),
    ]
    for sid, st, title in rows:
        conn.execute(
            "INSERT INTO flow_stories (id, title, source_type) VALUES (?, ?, ?)",
            (sid, title, st),
        )
    conn.commit()
    conn.close()
    return SimpleNamespace(db_path=db_path, conn=lambda: sqlite3.connect(db_path))


def _cols(db_path: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(flow_stories)")}
    conn.close()
    return cols


def _creator(db_path: str, story_id: str) -> "str | None":
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT created_by_incarnation FROM flow_stories WHERE id = ?", (story_id,)
    ).fetchone()
    conn.close()
    return row[0] if row else None


def _trigger(source_type: str, **kw):
    kw.setdefault("title", f"需求 {source_type or 'none'}")
    kw.setdefault("flow_matcher", lambda _text: [])   # 不触发规则集匹配（本测试只关心归属）
    return T.trigger_story(T.StoryTrigger(source_type=source_type, **kw))


# ── 1. 迁移 · Migration ─────────────────────────────────────────

class TestCreatorColumnMigration:
    def test_new_schema_has_column(self, flow_env):
        """新库 ensure_schema → flow_stories 带 created_by_incarnation 列。"""
        assert "created_by_incarnation" in _cols(flow_env.db_path)

    def test_new_story_defaults_to_unknown(self, flow_env):
        """底层落库原语不传归属 → 空串（未登记），不是 NULL。"""
        s = flow_db.create_story(title="裸 Story")
        assert s.created_by_incarnation == ""
        conn = flow_env.conn()
        row = conn.execute(
            "SELECT created_by_incarnation FROM flow_stories WHERE id = ?", (s.id,)
        ).fetchone()
        conn.close()
        assert row["created_by_incarnation"] == ""

    def test_old_schema_gets_column_and_backfill(self, legacy_env):
        """旧库 ensure_schema → 补列 + 用既有 source_type 机械回填。"""
        assert "created_by_incarnation" not in _cols(legacy_env.db_path)

        flow_db.ensure_schema()

        assert "created_by_incarnation" in _cols(legacy_env.db_path)
        # 能确定的回填：human / cron（否则归档规则会把历史人类 Story 当「未登记」误伤）
        assert _creator(legacy_env.db_path, "story-old-human") == flow_db.CREATOR_HUMAN
        assert _creator(legacy_env.db_path, "story-old-cron") == flow_db.CREATOR_TIMER
        # 确定不了的**不猜**：agent-tool / flute-request / 更早的行 = 未登记
        assert _creator(legacy_env.db_path, "story-old-tool") == ""
        assert _creator(legacy_env.db_path, "story-old-flute") == ""
        assert _creator(legacy_env.db_path, "story-old-empty") == ""

    def test_old_schema_data_intact(self, legacy_env):
        """补列不动旧数据（标题 / 条数）。"""
        flow_db.ensure_schema()
        conn = legacy_env.conn()
        n = conn.execute("SELECT COUNT(*) FROM flow_stories").fetchone()[0]
        title = conn.execute(
            "SELECT title FROM flow_stories WHERE id = 'story-old-human'"
        ).fetchone()[0]
        conn.close()
        assert n == 5
        assert title == "人类建的需求"

    def test_migration_idempotent(self, legacy_env):
        """可重复执行：连续三次 ensure_schema 不报错，列不会被重复迁移。"""
        for _ in range(3):
            flow_db.ensure_schema()
        conn = legacy_env.conn()
        cols = [r[1] for r in conn.execute("PRAGMA table_info(flow_stories)")]
        conn.close()
        assert cols.count("created_by_incarnation") == 1

    def test_backfill_not_reapplied_on_second_pass(self, legacy_env):
        """回填只在「刚补列」那一次 —— 之后手工置空不会被再次改写。

        （理由：``ensure_schema`` 会被**每次读**调用；无条件 UPDATE 等于让只读
          路径每次都抢写锁 —— 同 ``_ensure_avatar_state_column`` 的处理。）
        """
        flow_db.ensure_schema()
        conn = legacy_env.conn()
        conn.execute(
            "UPDATE flow_stories SET created_by_incarnation = '' WHERE id = 'story-old-human'"
        )
        conn.commit()
        conn.close()

        flow_db.ensure_schema()

        assert _creator(legacy_env.db_path, "story-old-human") == ""

    @pytest.mark.skipif(not HAS_PROD_FLOW_DB, reason="无生产 flow.db（非本机实例）")
    def test_migration_on_production_db_copy(self, tmp_path, monkeypatch):
        """⭐ 生产库**副本**上跑 ensure_schema：数据完好、列已补、可重复执行。

        ⚠️ 全程只碰副本（``DB_PATH`` 指向副本）—— **不触碰生产库原件**。
        """
        dst = str(tmp_path / "prod-copy.db")
        src = sqlite3.connect(PROD_FLOW_DB)
        try:
            out = sqlite3.connect(dst)
            try:
                src.backup(out)      # WAL 安全的一致性副本
            finally:
                out.close()
        finally:
            src.close()

        monkeypatch.setattr(flow_db, "DB_PATH", dst)
        monkeypatch.setattr(flow_db, "FLOW_DB_PATH", dst)

        conn = sqlite3.connect(dst)
        before_rows = conn.execute("SELECT COUNT(*) FROM flow_stories").fetchone()[0]
        before_titles = sorted(
            r[0] for r in conn.execute("SELECT id FROM flow_stories").fetchall()
        )
        had_col = "created_by_incarnation" in {
            r[1] for r in conn.execute("PRAGMA table_info(flow_stories)")
        }
        conn.close()

        for _ in range(3):          # 可重复执行不报错
            flow_db.ensure_schema()

        conn = sqlite3.connect(dst)
        after_rows = conn.execute("SELECT COUNT(*) FROM flow_stories").fetchone()[0]
        after_titles = sorted(
            r[0] for r in conn.execute("SELECT id FROM flow_stories").fetchall()
        )
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        col_now = "created_by_incarnation" in {
            r[1] for r in conn.execute("PRAGMA table_info(flow_stories)")
        }
        # 回填只认 source_type —— 断言「能确定的都填上了」
        human_left = conn.execute(
            "SELECT COUNT(*) FROM flow_stories "
            "WHERE source_type = 'human' AND created_by_incarnation != ?",
            (flow_db.CREATOR_HUMAN,),
        ).fetchone()[0]
        conn.close()

        assert col_now and not (had_col and not col_now)
        assert after_rows == before_rows
        assert after_titles == before_titles
        assert integrity == "ok"
        assert human_left == 0

    def test_production_db_not_touched_by_test(self):
        """自证：本测试文件不把 ``DB_PATH`` 指向生产库（隔离由 conftest + 副本负责）。"""
        assert flow_db.DB_PATH != PROD_FLOW_DB


# ── 2. 写入点 · Write points ────────────────────────────────────

class TestTriggerWritesCreator:
    def test_human_story_creator_is_human(self, flow_env):
        """人类创建 → ``human``（归档仍显式进行）。"""
        result = _trigger(T.SOURCE_HUMAN, user_id="u1", source_ref="oc_x|u1")
        assert result.created
        assert _creator(flow_env.db_path, result.story_id) == flow_db.CREATOR_HUMAN
        assert result.story.created_by_incarnation == flow_db.CREATOR_HUMAN

    def test_cron_story_creator_is_timer(self, flow_env):
        """定时创建 → ``timer``（此刻无具现编号；接唤醒入口后传真编号）。"""
        result = _trigger(T.SOURCE_CRON, source_ref="job-1")
        assert _creator(flow_env.db_path, result.story_id) == flow_db.CREATOR_TIMER

    def test_agent_tool_and_flute_are_unknown(self, flow_env):
        """工具 / 牧笛路径此刻拿不到具现编号 → **未登记**（不猜）。"""
        tool = _trigger(T.SOURCE_AGENT_TOOL)
        flute = _trigger(T.SOURCE_FLUTE_REQUEST, source_ref="agent-a|conv-1")
        assert _creator(flow_env.db_path, tool.story_id) == ""
        assert _creator(flow_env.db_path, flute.story_id) == ""
        # 「未登记」不是「具现创建」—— 归档规则据此走保守分支
        assert not flow_db.is_incarnation_creator(tool.story.created_by_incarnation)

    def test_four_source_types_all_have_a_value(self, flow_env):
        """四种 source_type 机械解析出的取值**逐一断言**（同一张表看完）。"""
        expected = {
            T.SOURCE_HUMAN: flow_db.CREATOR_HUMAN,
            T.SOURCE_CRON: flow_db.CREATOR_TIMER,
            T.SOURCE_AGENT_TOOL: flow_db.CREATOR_UNKNOWN,
            T.SOURCE_FLUTE_REQUEST: flow_db.CREATOR_UNKNOWN,
        }
        got = {
            st: _trigger(st).story.created_by_incarnation
            for st in T.SOURCE_TYPES
        }
        assert got == expected

    def test_explicit_incarnation_number_wins(self, flow_env):
        """调用方确知具现编号 → 用它的（如具现模块的唤醒入口自己造的现场）。"""
        result = _trigger(
            T.SOURCE_AGENT_TOOL, assignee="host-a",
            created_by_incarnation="host-b#3",
        )
        assert _creator(flow_env.db_path, result.story_id) == "host-b#3"
        assert flow_db.is_incarnation_creator(result.story.created_by_incarnation)

    def test_explicit_bare_number_gets_host_prefix(self, flow_env):
        """裸号数 → 补本体（号数只在本体内唯一，光有号数无法定位归属）。"""
        result = _trigger(
            T.SOURCE_AGENT_TOOL, assignee="host-a", created_by_incarnation="2"
        )
        assert result.story.created_by_incarnation == "host-a#2"

    def test_explicit_human_and_timer_normalized(self, flow_env):
        """``human`` / ``timer`` 大小写不敏感 → 规范小写。"""
        a = _trigger(T.SOURCE_CRON, created_by_incarnation="Human")
        b = _trigger(T.SOURCE_CRON, created_by_incarnation=" TIMER ")
        assert a.story.created_by_incarnation == flow_db.CREATOR_HUMAN
        assert b.story.created_by_incarnation == flow_db.CREATOR_TIMER

    def test_reuse_does_not_overwrite_creator(self, flow_env):
        """循环 / 幂等复用既有 Story → **不写**（创建归属只在创建时定）。"""
        first = _trigger(T.SOURCE_CRON, story_id="", binding="singleton",
                         binding_key="k1", created_by_incarnation="host-a#7")
        again = _trigger(T.SOURCE_CRON, story_id=first.story_id, binding="singleton",
                         binding_key="k1", created_by_incarnation="host-a#9")
        assert again.created is False
        assert _creator(flow_env.db_path, first.story_id) == "host-a#7"


class TestCronCarrierWritesCreator:
    def test_carrier_story_creator_is_timer(self, flow_env):
        """``cron/story_carrier`` 创建承载 Story → ``timer``（机械写，不靠人记得传）。"""
        job = {
            "id": "job-d3",
            "name": "每日巡检",
            "owner": "ops-agent",
            "story_binding": "per_run",
            "delivery_target": "home",
        }
        story_id = C.create_carrier_story(job)
        assert _creator(flow_env.db_path, story_id) == flow_db.CREATOR_TIMER

    def test_carrier_story_creator_without_job_author_input(self, flow_env):
        """任务定义里**没有**任何归属字段，创建者仍被机械写入（不是靠人记得传）。"""
        job = {"id": "job-bare", "name": "裸任务", "owner": "ops-agent"}
        assert "created_by_incarnation" not in job
        story_id = C.create_carrier_story(job)
        assert _creator(flow_env.db_path, story_id) == flow_db.CREATOR_TIMER


# ── 3. 取值口径 · Value contract ────────────────────────────────

class TestCreatorValueContract:
    def test_normalize_empty(self):
        assert flow_db.normalize_creator("") == ""
        assert flow_db.normalize_creator("   ") == ""
        assert flow_db.normalize_creator(None) == ""

    def test_normalize_ref_kept(self):
        assert flow_db.normalize_creator("host-b#3") == "host-b#3"

    def test_normalize_bare_number_needs_host(self):
        """无本体可补 → 无法定位归属 → 未登记（不静默拼一个假本体）。"""
        assert flow_db.normalize_creator("5") == ""
        assert flow_db.normalize_creator("5", agent="host-a") == "host-a#5"

    def test_incarnation_ref_format(self):
        """具现编号的规范写法与 ``avatar_queue.promoted_by`` 同款。"""
        assert flow_db.incarnation_ref("host-a", 2) == "host-a#2"
        assert flow_db.incarnation_ref(" host-a ", 2) == "host-a#2"

    def test_is_incarnation_creator(self):
        assert flow_db.is_incarnation_creator("host-a#2")
        assert not flow_db.is_incarnation_creator("human")
        assert not flow_db.is_incarnation_creator("timer")
        assert not flow_db.is_incarnation_creator("")
        assert not flow_db.is_incarnation_creator("host-a")
        assert not flow_db.is_incarnation_creator("#2")
        assert not flow_db.is_incarnation_creator("host-a#x")

    def test_trigger_exports_single_source_of_truth(self):
        """取值常量只有一份（flow.db），trigger 只是转出 —— 防两份口径漂移。"""
        assert T.CREATOR_HUMAN is flow_db.CREATOR_HUMAN
        assert T.CREATOR_TIMER is flow_db.CREATOR_TIMER
        assert T.CREATOR_UNKNOWN is flow_db.CREATOR_UNKNOWN
