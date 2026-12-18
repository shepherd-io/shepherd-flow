"""Title/Content 分离 + story(action="list") 增强测试。

Title/Content 分离（创建时约束）— story(action="create") 摘要约束 +
content 落库 + story(action="list") 增强。

覆盖:
- 迁移：issues 有 content 列；旧表（无 content 列）ensure_schema 后补列
- db 层：create_story(title=摘要, content=正文) 分开落库；list_stories 排序/总数/不含 content
- story(action="create") 工具：title 上限 200（与 API 同口径，超限拒绝、不截断）、content 落库、摘要约束
- story(action="list") 工具：order_by/order_dir 排序、title 截断 40、总数提示、无 content
- story(action="view") 工具：返回 content
- 自动创建分流：_ensure_story 交给统一触发源的数据（来源/回程随 Story 落库）
"""

from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

import src.shepherd.flow.db as flow_db
from src.shepherd.tools import story as story_tool


# ── helpers ─────────────────────────────────────

@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    """临时 flow.db：隔离 DB_PATH + 建 schema."""
    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()

    def _conn():
        c = sqlite3.connect(db_path)
        c.row_factory = sqlite3.Row
        return c

    return SimpleNamespace(db_path=db_path, conn=_conn)


def _run(coro):
    """同步执行 async handler."""
    return asyncio.run(coro)


def _create(env, title, content="", status="open", user_id="u1", created_at=None):
    """直接插库（绕过 create_story 以控制 id/status/时间）。"""
    conn = env.conn()
    created_at = created_at or "2026-08-24 10:00:00"
    cur = conn.execute(
        "INSERT INTO issues (id, title, content, status, user_id, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (f"story-{title[:6]}", title, content, status, user_id, created_at, created_at),
    )
    conn.commit()
    conn.close()
    return f"story-{title[:6]}"


# ── 迁移 · Migration ─────────────────────────────

class TestContentColumnMigration:
    def test_new_schema_has_content_column(self, flow_env):
        """新库 ensure_schema → issues 带 content 列。"""
        conn = flow_env.conn()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(issues)")}
        conn.close()
        assert "content" in cols

    def test_old_schema_gets_content_column(self, tmp_path, monkeypatch):
        """旧库（无 content 列）ensure_schema → 幂等补列，旧数据 content 为空。"""
        db_path = str(tmp_path / "old-flow.db")
        monkeypatch.setattr(flow_db, "DB_PATH", db_path)
        monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)

        # 构造旧库：手工建无 content 列的 issues + 一条旧数据
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE issues ("
            "id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', "
            "assignee TEXT NOT NULL DEFAULT '', user_id TEXT NOT NULL DEFAULT '', "
            "created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')), "
            "updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))"
        )
        conn.execute(
            "INSERT INTO issues (id, title) VALUES ('story-old-0001', '旧需求全塞标题')"
        )
        conn.commit()
        conn.close()

        # 幂等迁移（极简旧表 fixture：显式跳过基线闸门）
        flow_db.ensure_schema(check_baseline=False)

        conn = sqlite3.connect(db_path)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(issues)")}
        assert "content" in cols
        row = conn.execute("SELECT title, content FROM issues WHERE id = 'story-old-0001'").fetchone()
        conn.close()
        assert row[0] == "旧需求全塞标题"
        assert row[1] == ""  # 旧数据 content 默认空

    def test_migration_idempotent(self, flow_env):
        """重复 ensure_schema 不报错、不重复迁移。"""
        flow_db.ensure_schema()
        flow_db.ensure_schema()
        conn = flow_env.conn()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(issues)")}
        conn.close()
        assert "content" in cols


# ── db 层 · DB layer ────────────────────────────

class TestDbLayer:
    def test_create_story_separates_title_content(self, flow_env):
        """create_story(title=摘要, content=正文) 分开落库。"""
        s = flow_db.create_story(title="需求摘要", content="这是完整需求描述正文")
        assert s.title == "需求摘要"
        assert s.content == "这是完整需求描述正文"
        conn = flow_env.conn()
        row = conn.execute("SELECT title, content FROM issues WHERE id = ?", (s.id,)).fetchone()
        conn.close()
        assert (row["title"], row["content"]) == ("需求摘要", "这是完整需求描述正文")

    def test_create_story_default_content_empty(self, flow_env):
        """未传 content → 默认空串。"""
        s = flow_db.create_story(title="只有摘要")
        assert s.content == ""

    def test_get_story_returns_content(self, flow_env):
        s = flow_db.create_story(title="t1", content="c1")
        got = flow_db.get_story(s.id)
        assert got.content == "c1"

    def test_truncate_title(self):
        """truncate_title：>50 截断返回标记；≤50 原样；空串默认。"""
        short, short_trunc = flow_db.truncate_title("一句话摘要")
        assert short == "一句话摘要" and short_trunc is False

        long_text = "需" * 60
        cut, cut_trunc = flow_db.truncate_title(long_text)
        assert len(cut) == 50 and cut_trunc is True

        empty, empty_trunc = flow_db.truncate_title("   ")
        assert empty == "未命名需求" and empty_trunc is False

    # ── R6 词边界截断 · Word-boundary truncation ──────────────────────

    def test_truncate_title_no_partial_word(self):
        """>max_len 且断面落在 ASCII 词内部 ⇒ 回退到词首（不留半截单词）。"""
        text = "x" * 44 + " supercalifragilistic tail"
        cut, trunc = flow_db.truncate_title(text)
        assert trunc is True
        assert cut == "x" * 44                       # 「supercalifragilistic」整词被让出
        assert not cut.endswith("supercalif")
        # 词边界自证：原文紧接着 cut 的字符是分隔符（不是词字符）
        assert text[len(cut)] == " "

    def test_truncate_title_single_long_run_keeps_cut(self):
        """前 max_len 字整段是一个「词」⇒ 回退无从下手，保留硬截断（旧行为）。"""
        cut, trunc = flow_db.truncate_title("a" * 49 + "bcd")
        assert trunc is True and len(cut) == 50

    def test_truncate_title_lookback_cap_keeps_max_len(self):
        """长无空格串（40 个 x + 英文）⇒ 回退距离超上限 ⇒ 保留 max_len 语义。"""
        cut, trunc = flow_db.truncate_title("这是中文" + "x" * 40 + "WordBoundaryMore tail")
        assert trunc is True and len(cut) == 50

    def test_truncate_title_numbered_list_boundary(self):
        """编号列表形状（事故报告中 ``…2. fl`` 半截词）：断面落在词边界上。"""
        text = "1. flow\n2. flow\n3. flow\n4. flow\n5. flow\n6. flow\n7. flow"
        cut, trunc = flow_db.truncate_title(text)
        assert trunc is True
        assert len(cut) <= 50
        assert not cut.endswith("fl")
        assert len(cut) >= len(text) or not flow_db._is_word_char(text[len(cut)])

    def test_truncate_title_custom_max_len_word_boundary(self):
        """词边界规则对自定义 max_len 同样生效。"""
        cut, trunc = flow_db.truncate_title("alpha beta gamma delta epsilon", max_len=12)
        assert (cut, trunc) == ("alpha beta", True)

    def test_truncate_title_cjk_char_cut_unchanged(self):
        """纯中文仍按字数截断（CJK 每字独立成词 ⇒ 不受词边界规则影响）。"""
        cut, trunc = flow_db.truncate_title("需" * 60)
        assert (len(cut), trunc) == (50, True)

    def test_list_stories_order_by_created_at_asc(self, flow_env):
        """order_by=created_at + order_dir=asc → 找最老的。"""
        _create(flow_env, "A", status="open", created_at="2026-08-24 09:00:00")
        _create(flow_env, "B", status="done", created_at="2026-08-24 10:00:00")
        _create(flow_env, "C", status="open", created_at="2026-08-24 11:00:00")

        stories, total = flow_db.list_stories(order_by="created_at", order_dir="asc")
        assert [s.title for s in stories] == ["A", "B", "C"]
        assert total == 3

        # desc 反转
        stories, _ = flow_db.list_stories(order_by="created_at", order_dir="desc")
        assert [s.title for s in stories] == ["C", "B", "A"]

    def test_list_stories_status_filter_total(self, flow_env):
        """status 过滤 + 总数（COUNT(*)）不受 limit 影响。"""
        _create(flow_env, "A", status="open")
        _create(flow_env, "B", status="done")
        _create(flow_env, "C", status="open")

        stories, total = flow_db.list_stories(status="open", limit=1)
        assert len(stories) == 1
        assert total == 2  # 2 条 open，只显示前 1

    def test_list_stories_does_not_include_content(self, flow_env):
        """list 不含 content（控上下文）。"""
        _create(flow_env, "A", content="很长的正文不应该出现在列表里")
        stories, _ = flow_db.list_stories()
        assert stories[0].content == ""

    def test_list_stories_invalid_params_fallback(self, flow_env):
        """非法 order_by/order_dir → 回退默认值不报错。"""
        _create(flow_env, "A")
        stories, _ = flow_db.list_stories(order_by="bogus", order_dir="sideways")
        assert len(stories) == 1


# ── story(action="create") · Tool layer ─────────

class TestStoryCreateTool:
    def test_title_at_limit_lands_intact(self, flow_env):
        """title 上限与 API 创建/编辑**同一口径**（200 字符）⇒ 完整落库、不截断。

        历史：工具路径曾把所有来源都按 50 字摘要截断，于是「API 建得进 200 字的标题、
        工具建出来只有 50 字」—— 同一个入口两个标准（#43 follow-up 修掉）。
        """
        title = "题" * 200
        out = json.loads(_run(story_tool.handler("create",
            entity="story", title=title, content="完整需求正文在这里",
        )))
        assert out["created"] == "story"
        assert "title_truncated" not in out
        assert out["title"] == title
        assert out["content"] == "完整需求正文在这里"
        # DB 验证分开落库
        s = flow_db.get_story(out["id"])
        assert s.title == title
        assert s.content == "完整需求正文在这里"

    def test_title_over_limit_refused_not_truncated(self, flow_env):
        """>200 字 ⇒ 拒绝建单（``title_too_long``），不静默截成 200。

        ``trigger_issue`` 只会截断、不会拒绝：上限必须由工具层先拒，才能与
        ``commands.create_issue`` 的 400 同一口径。
        """
        out = json.loads(_run(story_tool.handler("create",
            entity="story", title="题" * 201, content="完整需求正文在这里",
        )))
        assert out["reason"] == "title_too_long"
        assert out["max_length"] == 200
        assert out["code"] == "invalid_argument"
        with flow_env.conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM issues").fetchone()[0] == 0

    def test_title_within_limit_no_truncation(self, flow_env):
        """title 在 200 字上限内不截断、无 title_truncated 标记。"""
        out = json.loads(_run(story_tool.handler("create", 
            entity="story", title="一句话需求摘要", content="正文",
        )))
        assert "title_truncated" not in out
        assert out["title"] == "一句话需求摘要"

    def test_content_optional(self, flow_env):
        """content 可选：不传时 result 无 content 字段、DB content 为空。"""
        out = json.loads(_run(story_tool.handler("create", entity="story", title="只有摘要")))
        assert "content" not in out
        s = flow_db.get_story(out["id"])
        assert s.content == ""

    def test_phase_task_creation_unchanged(self, flow_env):
        """phase/task 创建不受 content 参数影响。"""
        story_out = json.loads(_run(story_tool.handler("create", entity="story", title="需求")))
        phase_out = json.loads(_run(story_tool.handler("create", 
            entity="phase", title="阶段一", story_id=story_out["id"],
        )))
        assert phase_out["created"] == "phase"
        task_out = json.loads(_run(story_tool.handler("create", 
            entity="task", title="任务一", story_id=story_out["id"], phase_id=phase_out["id"],
        )))
        assert task_out["created"] == "task"

    def test_schema_declares_summary_constraint(self):
        """schema 描述明确 title=摘要（≤200 字符）、content=完整需求。"""
        assert "一句话摘要" in story_tool.STORY_TOOL_DEF["input_schema"]["properties"]["title"]["description"]
        assert "content" in story_tool.STORY_TOOL_DEF["input_schema"]["properties"]
        assert "200" in story_tool.STORY_TOOL_DEF["input_schema"]["properties"]["title"]["description"]


# ── story(action="list") · Tool layer ───────────

class TestStoryListTool:
    def test_compact_output_truncates_title_no_content(self, flow_env):
        """精简模式：title 截断 40、无 content 字段、总数提示。"""
        _create(flow_env, "A" * 60, status="open")
        _create(flow_env, "B", status="done")
        out = json.loads(_run(story_tool.handler("list", limit=1)))
        assert out["count"] == 2
        assert out["hint"] == "共 2 条，仅显示前 1 条"
        assert len(out["stories"]) == 1
        assert len(out["stories"][0]["title"]) == 40
        assert out["stories"][0]["title_truncated"] is True
        assert "content" not in out["stories"][0]

    def test_verbose_returns_full_title(self, flow_env):
        """verbose=true → 完整 title。"""
        _create(flow_env, "B" * 60, status="open")
        out = json.loads(_run(story_tool.handler("list", verbose=True)))
        assert len(out["stories"][0]["title"]) == 60
        assert out["stories"][0]["title_truncated"] is False

    def test_order_by_created_at_asc(self, flow_env):
        """order_by=created_at + order_dir=asc → 最老的在前。"""
        _create(flow_env, "Z", status="open", created_at="2026-08-24 10:00:00")
        _create(flow_env, "A", status="open", created_at="2026-08-24 11:00:00")
        out = json.loads(_run(story_tool.handler("list", order_by="created_at", order_dir="asc")))
        assert [s["title"] for s in out["stories"]] == ["Z", "A"]

    def test_order_dir_desc_default(self, flow_env):
        """默认 order_dir=desc（updated_at desc）。"""
        _create(flow_env, "X", status="open", created_at="2026-08-24 10:00:00")
        _create(flow_env, "Y", status="open", created_at="2026-08-24 11:00:00")
        out = json.loads(_run(story_tool.handler("list", )))
        assert [s["title"] for s in out["stories"]] == ["Y", "X"]

    def test_status_filter_and_count(self, flow_env):
        """status 过滤 + count 总数。"""
        _create(flow_env, "A", status="open")
        _create(flow_env, "B", status="done")
        out = json.loads(_run(story_tool.handler("list", status="done")))
        assert out["count"] == 1
        assert [s["title"] for s in out["stories"]] == ["B"]


# ── story(action="view") · Tool layer ───────────

class TestStoryViewTool:
    def test_view_returns_content(self, flow_env):
        """story(action="view") 完整返回 title + content。"""
        s = flow_db.create_story(title="需求摘要", content="完整需求正文")
        out = json.loads(_run(story_tool.handler("view", story_id=s.id)))
        assert out["title"] == "需求摘要"
        assert out["content"] == "完整需求正文"

    def test_view_content_empty_ok(self, flow_env):
        """content 为空 → 返回空串不报错。"""
        s = flow_db.create_story(title="只有摘要")
        out = json.loads(_run(story_tool.handler("view", story_id=s.id)))
        assert out["content"] == ""


# ── 自动创建分流 · Auto-create flow ───────────────

class TestAutoCreateSeparation:
    """run_feishu._ensure_story：AST 提取（避免触发网关重依赖 import）。

    `_ensure_story` 已改走统一触发源 `flow.trigger.trigger_story`（唯一入口）——
    本组测试观察它**交给统一入口的数据**；「title 摘要 ≤50 + content 原文落库」
    的端到端行为见 tests/test_unified_story_trigger_delivery.py。
    """

    def _extract_ensure_story(self):
        RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
        source = RUN_FEISHU.read_text(encoding="utf-8")
        tree = ast.parse(source)
        fn = next(
            (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_ensure_story"),
            None,
        )
        assert fn is not None, "_ensure_story not found"
        return fn

    def _make_ensure_story(self, monkeypatch, captured, *, profile="test-sheep", story_id="story-auto-0001"):
        import shepherd.flow.trigger as story_trigger

        def _fake_trigger(t):
            captured["trigger"] = t
            story = SimpleNamespace(id=story_id, title=t.title, content=t.content)
            return story_trigger.StoryTriggerResult(
                story=story, created=True, flow_status=story_trigger.FLOW_STATUS_UNBOUND,
            )

        monkeypatch.setattr(story_trigger, "trigger_issue", _fake_trigger)
        fn = self._extract_ensure_story()
        ns = {"PROFILE": profile}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "<rf:_ensure_story>", "exec"), ns)
        return ns["_ensure_story"]

    def test_ensure_story_title_summary_content_full(self, monkeypatch):
        """自动创建：完整原文 + 来源/回程字段交给统一入口（截断摘要 ≤50 在入口内）。"""
        captured = {}
        long_text = "这是一个非常长的自动创建需求描述" * 8
        story_id = self._make_ensure_story(monkeypatch, captured)(
            long_text, "u1", "c1",
        )

        assert story_id == "story-auto-0001"
        t = captured["trigger"]
        assert t.content == long_text
        assert t.title == long_text.strip()
        assert t.assignee == "test-sheep"
        assert t.user_id == "u1"
        assert t.source_ref == "c1|u1"
        assert t.reply_channel == "feishu"
        assert t.source_type == "human"

    def test_ensure_story_short_text_kept(self, monkeypatch):
        """短文本：title / content 原文透传（不截断）。"""
        captured = {}
        story_id = self._make_ensure_story(monkeypatch, captured, story_id="story-auto-0002")(
            "帮我清理一下遗留数据", "u1", "c1",
        )

        assert story_id == "story-auto-0002"
        t = captured["trigger"]
        assert t.title == "帮我清理一下遗留数据"
        assert t.content == "帮我清理一下遗留数据"

    def test_resolve_auto_story_passes_full_text(self):
        """_resolve_auto_story 传完整 text 给 _ensure_story（不再 text[:120] 截断）。"""
        RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
        source = RUN_FEISHU.read_text(encoding="utf-8")
        assert "_ensure_story(text[:120]" not in source
        # 完整 text 传入（flow_name kwarg 前缀匹配，保持不脆）
        assert "_ensure_story(text, user_id, chat_id" in source
