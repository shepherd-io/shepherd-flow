"""Story 生命周期重构测试：done ≠ archived — 显式归档 + 确认式切换 + 焦点保持。

docs/design/flow-engine.md：
1. 数据模型（flow/db.py）：archived 状态 + 归档时间 + reopen
2. story_archive 工具：归档（标记 + 解绑焦点 + 记录时间）/ 恢复（reopen + 重新绑定）
3. 确认式切换（run_feishu._resolve_auto_story）：done 焦点 + 新 Flow → 确认信号
4. 上下文标注：done 焦点注入「已完成」标注（不自动解绑）
5. /archive + /continue(done 回顾 + archived reopen)
"""
from __future__ import annotations

import ast
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import src.shepherd.flow.db as flow_db
from src.shepherd.locales import LocaleManager

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


# ═══════════════════════════════════════════════════════════
# 1. 数据模型 · flow/db.py
# ═══════════════════════════════════════════════════════════

@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    """临时 flow.db：隔离 DB_PATH + 建 schema."""
    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()
    return SimpleNamespace(db_path=db_path, conn=lambda: sqlite3.connect(db_path), db=flow_db)


def _mk_story(env, story_id="story-lifecycle-0001", title="Lifecycle Story", status="open",
              age_minutes: int = 120):
    """造 Story（``created_at`` 默认 **2 小时前**）。

    ⚠️ 本文件测的是**工具语义**（归档 / 恢复 / 焦点 / 上下文注入），不是**归档闸门** ——
    新鲜度窗口内的 Story 归档会要求人类授权（见 tools/story_archive.archive_gate），
    故这里统一造「非新鲜」目标；闸门场景用例见 ``tests/test_story_archive_gate.py``。
    """
    conn = env.conn()
    conn.execute(
        "INSERT INTO issues (id, title, status, created_at) "
        "VALUES (?, ?, ?, datetime('now', 'localtime', ?))",
        (story_id, title, status, f"-{int(age_minutes)} minutes"),
    )
    conn.commit()
    conn.close()


class TestDbArchiveLifecycle:
    def test_archive_story_sets_status_and_time(self, flow_env):
        _mk_story(flow_env, status="done")
        ok = flow_db.archive_story("story-lifecycle-0001")
        assert ok is True
        story = flow_db.get_story("story-lifecycle-0001")
        assert story.status == "archived"
        assert story.archived_at  # 记录归档时间

    def test_archive_story_missing_returns_false(self, flow_env):
        assert flow_db.archive_story("story-nope") is False

    def test_reopen_story_archived_with_primary_to_in_progress(self, flow_env):
        """有 active 主 Flow ⇒ 恢复为 in_progress（036 · 阶段 3.5 起需主 Flow）。"""
        _mk_story(flow_env, status="archived")
        flow_db.record_flow_binding("story-lifecycle-0001", "coding-flow")
        ok = flow_db.reopen_story("story-lifecycle-0001")
        assert ok is True
        story = flow_db.get_story("story-lifecycle-0001")
        assert story.status == "in_progress"
        assert not story.archived_at  # 清除归档时间

    def test_reopen_story_archived_without_primary_to_open(self, flow_env):
        """没有主 Flow ⇒ 只恢复到待办，不进入执行态（不绕过启动守卫）。"""
        _mk_story(flow_env, status="archived")
        ok = flow_db.reopen_story("story-lifecycle-0001")
        assert ok is True
        story = flow_db.get_story("story-lifecycle-0001")
        assert story.status == "open"
        assert not story.archived_at
        assert flow_db.get_primary_flow("story-lifecycle-0001") is None

    def test_reopen_non_archived_untouched(self, flow_env):
        _mk_story(flow_env, status="done")
        assert flow_db.reopen_story("story-lifecycle-0001") is False
        assert flow_db.get_story("story-lifecycle-0001").status == "done"

    def test_update_story_status_archived_compat(self, flow_env):
        """update_story_status 兼容 archived：设置状态 + 记录归档时间。"""
        _mk_story(flow_env, status="done")
        flow_db.update_story_status("story-lifecycle-0001", "archived")
        story = flow_db.get_story("story-lifecycle-0001")
        assert story.status == "archived"
        assert story.archived_at

    def test_update_story_status_non_archived_clears_time(self, flow_env):
        """非 archived 状态清除归档时间（reopen 语义）。

        2026-11：``done`` / ``resolved`` 现在都走完成服务（已归档的 Story 会被
        ``issue_archived`` 拒绝），这里用回退态 ``open`` 验「清 archived_at」这条老语义。
        """
        _mk_story(flow_env, status="archived")
        flow_db.update_story_status("story-lifecycle-0001", "open")
        story = flow_db.get_story("story-lifecycle-0001")
        assert story.status == "open"
        assert not story.archived_at

    def test_list_stories_archived_filter(self, flow_env):
        _mk_story(flow_env, "story-arch-1", "Archived One", "archived")
        _mk_story(flow_env, "story-done-1", "Done One", "done")
        _mk_story(flow_env, "story-open-1", "Open One", "open")
        archived, total = flow_db.list_stories(status="archived")
        assert total == 1
        assert [s.id for s in archived] == ["story-arch-1"]
        all_stories, total_all = flow_db.list_stories(status="")
        assert total_all == 3
        statuses = {s.status for s in all_stories}
        assert "archived" in statuses  # 默认列表兼容 archived

    def test_get_story_opt(self, flow_env):
        _mk_story(flow_env, status="archived")
        assert flow_db.get_story_opt("story-lifecycle-0001").status == "archived"
        assert flow_db.get_story_opt("story-nope") is None

    def test_schema_migration_adds_archived_at(self, tmp_path, monkeypatch):
        """旧库（无 archived_at 列）ensure_schema 幂等迁移补列。"""
        db_path = str(tmp_path / "old.db")
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE issues ("
            " id TEXT PRIMARY KEY, title TEXT NOT NULL, content TEXT NOT NULL DEFAULT '',"
            " status TEXT NOT NULL DEFAULT 'open', assignee TEXT NOT NULL DEFAULT '',"
            " user_id TEXT NOT NULL DEFAULT '',"
            " created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),"
            " updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))"
        )
        conn.commit()
        conn.close()

        monkeypatch.setattr(flow_db, "DB_PATH", db_path)
        monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
        # 极简旧表 fixture：显式跳过基线闸门，专门测试 ALTER 补列分支
        flow_db.ensure_schema(check_baseline=False)

        conn = sqlite3.connect(db_path)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(issues)")}
        conn.close()
        assert "archived_at" in cols
        # 幂等：再跑一次不报错
        flow_db.ensure_schema(check_baseline=False)


# ═══════════════════════════════════════════════════════════
# 2. story_archive 工具 · tools/story_archive.py
# ═══════════════════════════════════════════════════════════

@pytest.fixture
def archive_env(tmp_path, monkeypatch):
    """临时 DB + story_archive 工具依赖注入。

    注意：必须从 src. 树导入工具（`from src.shepherd.tools import story_archive`），
    与 test_run_feishu_card_action 对 `sys.modules['shepherd.flow.db']` 的污染隔离
    （该测试把 shepherd.* 换成 fake 且不恢复；src.* 树不受影响）。
    工具内部 `..flow.db` 解析为 `src.shepherd.flow.db` = 本文件的 flow_db。
    """
    from src.shepherd.tools import story_archive as archive_mod

    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()

    state = {
        "focus": "",
        "binds": [],
        "unbinds": [],
    }

    def _bind_fn(story_id):
        state["binds"].append(story_id)
        state["focus"] = story_id

    def _unbind_fn():
        old = state["focus"]
        state["unbinds"].append(old)
        state["focus"] = ""
        return old

    def _get_fn():
        return state["focus"]

    archive_mod.set_archive_callbacks(_bind_fn, _unbind_fn, _get_fn)
    archive_mod.set_bind_context("chat-1", "user-1")
    archive_mod.set_locale("zh")
    # 归档闸门依赖**显式清空**：本组用例走「无需授权」路径（目标非新鲜 / reopen），
    # 且不继承别的测试留下的注入（闸门用例见 tests/test_story_archive_gate.py）。
    archive_mod.set_approval_deps(None, None)
    archive_mod.set_approval_context("", "")
    return SimpleNamespace(
        mod=archive_mod,
        state=state,
        db_path=db_path,
        conn=lambda: sqlite3.connect(db_path),
        db=flow_db,
    )


class TestStoryArchiveTool:
    async def test_archive_explicit_story(self, archive_env):
        _mk_story(archive_env, "story-A", "Story A", "done")
        out = json.loads(await archive_env.mod.handler(story_id="story-A"))
        assert out["status"] == "archived"
        assert out["story_id"] == "story-A"
        assert archive_env.db.get_story("story-A").status == "archived"
        assert "focus_unbound" in out

    async def test_archive_default_focus(self, archive_env):
        """story_id 缺省 → 归档当前会话焦点 Story。"""
        _mk_story(archive_env, "story-B", "Story B", "done")
        archive_env.state["focus"] = "story-B"
        out = json.loads(await archive_env.mod.handler())
        assert out["status"] == "archived"
        assert out["story_id"] == "story-B"
        assert out["focus_unbound"] is True          # 焦点是它 → 解绑
        assert archive_env.state["focus"] == ""       # 解绑后焦点清空

    async def test_archive_unbinds_only_if_focus_matches(self, archive_env):
        """归档非焦点 Story → 焦点不解绑。"""
        _mk_story(archive_env, "story-C", "Story C", "done")
        archive_env.state["focus"] = "story-OTHER"
        out = json.loads(await archive_env.mod.handler(story_id="story-C"))
        assert out["status"] == "archived"
        assert out["focus_unbound"] is False
        assert archive_env.state["focus"] == "story-OTHER"

    async def test_archive_already_archived(self, archive_env):
        _mk_story(archive_env, "story-D", "Story D", "archived")
        out = json.loads(await archive_env.mod.handler(story_id="story-D"))
        assert out["status"] == "already_archived"

    async def test_archive_not_found(self, archive_env):
        out = json.loads(await archive_env.mod.handler(story_id="story-nope"))
        assert "error" in out
        assert "不存在" in out["error"]

    async def test_archive_no_focus_no_story_id(self, archive_env):
        out = json.loads(await archive_env.mod.handler())
        assert "error" in out
        assert "绑定" in out["error"]  # story.no_focus

    async def test_reopen_archived_story(self, archive_env):
        """reopen（有主 Flow）：archived → in_progress + 重新绑定焦点。"""
        _mk_story(archive_env, "story-E", "Story E", "archived")
        archive_env.db.record_flow_binding("story-E", "coding-flow")
        out = json.loads(await archive_env.mod.handler(story_id="story-E", action="reopen"))
        assert out["status"] == "reopened"
        assert out["new_status"] == "in_progress"
        assert out["primary_flow_required"] is False
        assert out["focus_bound"] is True
        assert archive_env.state["focus"] == "story-E"
        assert archive_env.db.get_story("story-E").status == "in_progress"
        assert not archive_env.db.get_story("story-E").archived_at

    async def test_reopen_archived_story_without_primary(self, archive_env):
        """reopen（无主 Flow）：只恢复到待办 + 提示先绑主 Flow（036 · 阶段 3.5）。"""
        _mk_story(archive_env, "story-E2", "Story E2", "archived")
        out = json.loads(await archive_env.mod.handler(story_id="story-E2", action="reopen"))
        assert out["status"] == "reopened"
        assert out["new_status"] == "open"
        assert out["primary_flow_required"] is True
        assert out["primary_flow"] == ""
        assert "hint" in out
        assert archive_env.db.get_story("story-E2").status == "open"
        assert out["focus_bound"] is True

    async def test_reopen_non_archived_error(self, archive_env):
        _mk_story(archive_env, "story-F", "Story F", "done")
        out = json.loads(await archive_env.mod.handler(story_id="story-F", action="reopen"))
        assert "error" in out
        assert "已归档" in out["error"]

    async def test_unknown_action(self, archive_env):
        _mk_story(archive_env, "story-G", "Story G", "open")
        out = json.loads(await archive_env.mod.handler(story_id="story-G", action="delete"))
        assert "error" in out
        assert "Unknown action" in out["error"]

    async def test_reopen_not_found(self, archive_env):
        out = json.loads(await archive_env.mod.handler(story_id="story-nope", action="reopen"))
        assert "error" in out
        assert "不存在" in out["error"]


# ═══════════════════════════════════════════════════════════
# 3. run_feishu AST：上下文标注 + 确认提示 + 命令接线
# ═══════════════════════════════════════════════════════════

def _extract_function(name: str, extra_ns: dict | None = None):
    fn = next(
        (n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name),
        None,
    )
    if fn is None:
        raise NameError(f"function {name} not found in {RUN_FEISHU}")
    mod = ast.Module(body=[fn], type_ignores=[])
    ns = {"print": print, **(extra_ns or {})}
    exec(compile(mod, f"<rf:{name}>", "exec"), ns)
    return ns[name]


def _extract_function_stripped(name: str, extra_ns: dict | None = None):
    """AST 提取函数并剥离函数体顶部的 from-import。

    函数体内的 `from shepherd.flow.db import ...` 在运行时重新绑定局部名，
    会覆盖注入的 fake 依赖（globals）。剥离后 fake 才能生效。
    """
    fn = next(
        (n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name),
        None,
    )
    if fn is None:
        raise NameError(f"function {name} not found in {RUN_FEISHU}")
    fn.body = [n for n in fn.body if not isinstance(n, ast.ImportFrom)]
    mod = ast.Module(body=[fn], type_ignores=[])
    ns = {"print": print, **(extra_ns or {})}
    exec(compile(mod, f"<rf:{name}:stripped>", "exec"), ns)
    return ns[name]


def _process_message_source() -> str:
    proc = next(
        n for n in TREE.body
        if isinstance(n, ast.FunctionDef) and n.name == "_process_message"
    )
    src = ast.get_source_segment(SOURCE, proc)
    assert src is not None, "_process_message source not found"
    return src


class TestBuildStoryContext:
    def _make_ctx_builder(self, story=None, phases=None, progress_logs=None):
        def _fake_get_story(story_id):
            if story is None:
                raise KeyError(story_id)
            return story

        def _fake_get_story_phases(story_id):
            return phases or []

        # ④ 来源与新鲜度标注：注入**真**的窗口常量与年龄算法（假 recent_progress_logs
        # 只控「零进展」信号，避免触碰真实库）。
        from src.shepherd.tools.story_archive import FRESHNESS_MINUTES, story_age_minutes

        return _extract_function_stripped("_build_story_context", {
            "get_issue": _fake_get_story,
            "get_story_phases": _fake_get_story_phases,
            "ensure_schema": lambda: None,
            "recent_progress_logs": lambda sid, limit=1: list(progress_logs or []),
            "FRESHNESS_MINUTES": FRESHNESS_MINUTES,
            "story_age_minutes": story_age_minutes,
        })

    def test_done_focus_annotation_not_none(self):
        """核心：done 焦点注入「已完成」标注（不再返回 None / 不再自动解绑）。"""
        story = SimpleNamespace(id="story-A", title="A", status="done")
        fn = self._make_ctx_builder(story=story)
        ctx = fn("story-A")
        assert ctx is not None
        assert "已完成" in ctx
        assert "done" in ctx
        assert "story_archive" in ctx   # 引导归档开新
        assert "复盘" in ctx

    def test_archived_focus_annotation(self):
        story = SimpleNamespace(id="story-B", title="B", status="archived")
        fn = self._make_ctx_builder(story=story)
        ctx = fn("story-B")
        assert ctx is not None
        assert "已归档" in ctx
        assert "archived" in ctx

    def test_missing_story_returns_none(self):
        fn = self._make_ctx_builder(story=None)
        assert fn("story-nope") is None

    def test_active_story_context_preserved(self):
        """未完成 Story → 原「继续执行」上下文保持（回归）。"""
        story = SimpleNamespace(id="story-C", title="C", status="in_progress")
        phases = [SimpleNamespace(sequence=1, status="in_progress", title="Phase 1")]
        fn = self._make_ctx_builder(story=story, phases=phases)
        ctx = fn("story-C")
        assert ctx is not None
        assert "继续执行" in ctx
        assert "阶段进度" in ctx

    def test_origin_and_freshness_annotation(self):
        """④ 来源与新鲜度：模型可区分「本会话新建的占位容器」与「历史在做的需求」。"""
        recent = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        old = (datetime.now() - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")

        fresh_story = SimpleNamespace(
            id="story-N", title="N", status="open",
            created_at=recent, created_by_incarnation="",
        )
        ctx_fresh = self._make_ctx_builder(story=fresh_story)("story-N")
        assert "来源与新鲜度" in ctx_fresh
        assert "本会话新建" in ctx_fresh          # 新鲜度
        assert "创建者未登记" in ctx_fresh         # 来源
        assert "尚无任何进展记录" in ctx_fresh      # 零进展 ⇒ 占位容器

        historical = SimpleNamespace(
            id="story-O", title="O", status="in_progress",
            created_at=old, created_by_incarnation="human",
        )
        ctx_old = self._make_ctx_builder(
            story=historical, progress_logs=[{"summary": "已跑通第一步"}]
        )("story-O")
        assert "历史 Story" in ctx_old
        assert "人类创建" in ctx_old
        assert "已有进展记录" in ctx_old

    def test_unknown_created_at_is_not_claimed_as_new(self):
        """创建时间未知 ⇒ 如实说「未知」（不冒充「本会话新建」，也不冒充历史）。"""
        story = SimpleNamespace(id="story-P", title="P", status="open")
        ctx = self._make_ctx_builder(story=story)("story-P")
        assert "创建时间未知" in ctx


class TestStoryConfirmPrompt:
    def test_prompt_contains_confirm_options(self):
        fn = _extract_function("_build_story_confirm_prompt", {
            "flow_db": SimpleNamespace(get_story_opt=lambda sid: SimpleNamespace(title="Story A", id=sid)),
        })
        prompt = fn("story-A", "coding-flow")
        assert "当前 Story 已完成" in prompt
        assert "① 归档当前 Story 并开新任务" in prompt
        assert "② 继续讨论当前 Story" in prompt
        assert "story_archive" in prompt
        assert "coding-flow" in prompt

    def test_prompt_missing_story_falls_back_to_id(self):
        fn = _extract_function("_build_story_confirm_prompt", {
            "flow_db": SimpleNamespace(get_story_opt=lambda sid: None),
        })
        prompt = fn("story-Z", "ops-flow")
        assert "story-Z" in prompt
        assert "ops-flow" in prompt


class TestProcessMessageWiring:
    def test_resolve_returns_tuple(self):
        """_resolve_auto_story 调用改为三元组解包（story_id, story_confirm, story_is_new）。"""
        src = _process_message_source()
        assert "story_id, story_confirm, story_is_new = _resolve_auto_story(" in src

    def test_auto_created_notification_wired(self):
        """hook 模式：不再自动建单，改为注入提醒。"""
        src = _process_message_source()
        assert "story_hook_matches" in src
        assert "_build_story_hook_prompt(story_hook_matches)" in src
        assert "_notify_story_auto_created(chat_id, story_id)" not in src

    def test_confirm_prompt_injected(self):
        """确认提示注入到用户消息（story_confirm 时 prepend）。"""
        src = _process_message_source()
        assert "_build_story_confirm_prompt(existing_story, new_flow)" in src

    def test_archive_command_wired(self):
        """/archive 命令：显式归档（默认当前焦点）+ 归档后解绑焦点。

        ⚠️ 契约变更（批次 4）：人类路径改走 :func:`shepherd.flow.human_archive.archive_as_human`
        —— 先检查、不通过则回报 blockers，带原因再发一次即**显式覆盖**（原因永久留痕）。
        因此这里不再断言直接调 ``archive_story``，而是断言「走人类归档编排」。
        """
        src = _process_message_source()
        assert 'text.strip().startswith("/archive")' in src
        assert "archive_no_focus" in src
        assert "archive_done" in src
        assert "archive_as_human(" in src
        assert "override_reason" in src
        assert "_unbind_session_story(chat_id, user_id)" in src

    def test_continue_handles_done_and_archived(self):
        """/continue：done 回顾模式 + archived reopen。"""
        src = _process_message_source()
        assert "reopen_story" in src
        assert 'story.status == "archived"' in src
        assert 'story.status == "done"' in src
        assert "story_resumed_done" in src
        assert "story_reopened" in src
        # 旧逻辑（done 不可继续）已移除
        assert "story_done" not in src

    def test_continue_list_excludes_archived(self):
        """/continue 无参列表排除 done + archived。"""
        src = _process_message_source()
        assert "WHERE status NOT IN ('done', 'archived')" in src

    def test_story_archive_context_wired(self):
        """story_archive 会话上下文注入。"""
        src = _process_message_source()
        assert "story_archive_set_bind_context(chat_id, user_id)" in src

    def test_story_archive_approval_context_wired(self):
        """归档闸门：审批上下文按消息注入（授权卡发到本会话 ⇒ 无会话即即时拒绝）。"""
        src = _process_message_source()
        assert "story_archive_set_approval_context(chat_id, PROFILE)" in src

    def test_archive_command_warns_unfinished(self):
        """/archive（人类显式命令）⇒ 放行，但未完成要提示（归档已执行 + 撤销入口）。"""
        src = _process_message_source()
        assert "_unfinished_archive_note(target_id, story, t)" in src

    def test_confirm_suppresses_flow_instruction(self):
        """确认式切换：story_confirm 时不注入流程指令 + 清空 manifests（只反问确认）。"""
        src = _process_message_source()
        assert "if story_confirm:" in src
        assert "elif len(run_flow_matches) == 1:" in src
        # confirm 分支清空 manifests，避免 PostLoopGuard 强制检查未确定的流程
        confirm_block = src[src.index("if story_confirm:"):src.index("elif len(run_flow_matches) == 1:")]
        assert "flow_manifests = []" in confirm_block


class TestUnfinishedArchiveNote:
    """人类 ``/archive`` 的「未完成」提示（放行 + 提示）· Human-command archive note."""

    @staticmethod
    def _note(story, logs):
        fn = _extract_function_stripped("_unfinished_archive_note", {
            "recent_progress_logs": lambda sid, limit=1: list(logs),
        })
        return fn("story-U", story, LocaleManager("zh").t)

    def test_unfinished_zero_progress_note(self):
        note = self._note(SimpleNamespace(status="open"), [])
        assert "未完成" in note
        assert "零进展" in note
        assert "/continue story-U" in note

    def test_unfinished_with_progress_note(self):
        """有进展 ⇒ 只提示「未完成」，不谎报零进展。"""
        note = self._note(SimpleNamespace(status="in_progress"), [{"summary": "跑了第一步"}])
        assert "未完成" in note
        assert "零进展" not in note

    def test_done_story_gets_no_note(self):
        """已达成的 Story 归档 ⇒ 正常收尾，不加提示。"""
        assert self._note(SimpleNamespace(status="done"), []) == ""


class TestRegistryWiring:
    def test_story_archive_registered(self):
        """story_archive 工具注册到 LLM registry。"""
        loop_src = Path(__file__).resolve().parents[1] / "src/shepherd/core/loop.py"
        src = loop_src.read_text(encoding="utf-8")
        assert "STORY_ARCHIVE_TOOL_DEF" in src
        assert "registry.register(STORY_ARCHIVE_TOOL_DEF)" in src

    def test_tools_init_exports_archive(self):
        """tools/__init__.py 导出 story_archive 定义 + 回调注入。"""
        init_src = Path(__file__).resolve().parents[1] / "src/shepherd/tools/__init__.py"
        src = init_src.read_text(encoding="utf-8")
        assert "STORY_ARCHIVE_TOOL_DEF" in src
        assert "set_archive_callbacks" in src
