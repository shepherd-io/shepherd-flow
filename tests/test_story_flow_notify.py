"""Story 推进状态通知测试。

覆盖:
- story_flow(action="advance") 成功 → 回调 advanced（含下一阶段 sequence/title）
- story_flow(action="advance") 拒绝（任务未完成 / 无进度日志）→ 回调 advance_rejected（含 reason）
- story_flow(action="advance") 最后一阶段 → 回调 advanced（all_done=True）
- story_flow(action="complete") 成功 → 回调 completed
- 无回调注入 → 工具照常工作不崩溃
- locales: story.advanced / advance_rejected / advance_all_done / completed 中英渲染
- run_feishu 接线：set_advance_callbacks 注入 + _send_story_advance_notify 定义
"""

from __future__ import annotations

import asyncio
import ast
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import shepherd.flow.db as flow_db
from shepherd.tools import story_flow as story_flow_tool
from shepherd.locales import LocaleManager

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
RUN_FEISHU_SRC = RUN_FEISHU.read_text(encoding="utf-8")
RUN_FEISHU_TREE = ast.parse(RUN_FEISHU_SRC)

# 模块收集期捕获真实模块（此时 sys.modules 尚未被 fake_db 污染）。
# 防御：test_run_feishu_approval_dispatch / test_run_feishu_card_action 的 fake_db
# fixture 会替换 sys.modules['shepherd'] / 'shepherd.flow' / 'shepherd.flow.db' 且不恢复
# （文件头已注明「必须单独跑本模块」）→ 本文件每个用例恢复真实模块，避免
# story_flow.advance_handler 函数内 `from ..flow.db import _connect` 命中假模块。
_REAL_DB_MODULES = {
    name: sys.modules.get(name)
    for name in ("shepherd", "shepherd.flow", "shepherd.flow.db")
}


@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    """临时 flow.db：隔离 DB_PATH + 建 schema."""
    for name, real in _REAL_DB_MODULES.items():
        if real is not None and sys.modules.get(name) is not real:
            monkeypatch.setitem(sys.modules, name, real)
    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()
    return SimpleNamespace(db_path=db_path, conn=lambda: sqlite3.connect(db_path))


def _run(coro):
    """同步执行 async handler."""
    return asyncio.run(coro)


def _mk_story(env, story_id="story-notify-0001", title="Notify Story", status="open"):
    conn = env.conn()
    conn.execute(
        "INSERT INTO issues (id, title, status) VALUES (?, ?, ?)",
        (story_id, title, status),
    )
    conn.commit()
    conn.close()
    # 036：推进（open/assigned → in_progress）受启动守卫约束 —— fixture 建的是一条
    # **已绑定主 Flow** 的 Story，否则 advance 会按裸 Issue 拒绝（primary_flow_required）。
    # Gate 声明取绑定时刻快照：模板不存在会把收口判成 flow_binding_unresolved，故用真实模板。
    flow_db.record_flow_binding(
        story_id,
        "coding-flow",
        bound_by="test",
        reason="fixture",
        source="test",
        binding_role=flow_db.FLOW_BINDING_PRIMARY,
        scope_kind=flow_db.FLOW_BINDING_SCOPE_ISSUE,
        scope_id=story_id,
    )


def _mk_phase(env, story_id, title, sequence):
    """创建 phase（默认 status=open）."""
    return flow_db.create_phase(story_id, title, sequence)


def _mk_task_done_with_log(env, phase, story_id, title, sequence=1):
    """任务 done + 有进度日志（write_progress_log 自动置 done + 落日志）。"""
    t = flow_db.create_task(phase.id, story_id, title, sequence)
    flow_db.write_progress_log(
        story_id=story_id, task_id=t.id, status="done", summary=f"done {title}",
    )
    return t


def _mk_task_done_no_log(env, phase, story_id, title, sequence=1):
    """任务 done 但无进度日志（缺失日志拒绝路径）。"""
    t = flow_db.create_task(phase.id, story_id, title, sequence)
    flow_db.update_task_status(t.id, "done")
    return t


def _mk_task_open(env, phase, story_id, title, sequence=1):
    """任务未完成（open，无日志）。"""
    return flow_db.create_task(phase.id, story_id, title, sequence)


@pytest.fixture
def notify_collector():
    """注册推进通知回调收集器（测试后自动清理）。"""
    calls = []

    def _cb(story_id, kind, data):
        calls.append({"story_id": story_id, "kind": kind, "data": data})

    story_flow_tool.set_advance_callbacks(_cb)
    yield calls
    story_flow_tool.set_advance_callbacks(None)


class TestAdvanceNotify:
    def test_advance_success_notifies_advanced(self, flow_env, notify_collector):
        """推进成功 → 回调 advanced，带下一阶段序号 + 标题。"""
        _mk_story(flow_env)
        ph1 = _mk_phase(flow_env, "story-notify-0001", "需求分析", 1)
        _mk_phase(flow_env, "story-notify-0001", "开发", 2)
        _mk_task_done_with_log(flow_env, ph1, "story-notify-0001", "写需求文档")

        result = _run(story_flow_tool.advance_handler("story-notify-0001"))
        data = json.loads(result)

        assert data["advanced"] is True
        assert data["to_phase"]["title"] == "开发"
        assert notify_collector == [{
            "story_id": "story-notify-0001",
            "kind": "advanced",
            "data": {"phase_num": 2, "phase_title": "开发"},
        }]

    def test_advance_rejected_incomplete_tasks(self, flow_env, notify_collector):
        """任务未完成 → 回调 advance_rejected + reason。"""
        _mk_story(flow_env)
        ph1 = _mk_phase(flow_env, "story-notify-0001", "需求分析", 1)
        _mk_task_open(flow_env, ph1, "story-notify-0001", "写需求文档")

        result = _run(story_flow_tool.advance_handler("story-notify-0001"))
        data = json.loads(result)

        assert data["rejected"] is True
        assert len(notify_collector) == 1
        call = notify_collector[0]
        assert call["kind"] == "advance_rejected"
        assert call["story_id"] == "story-notify-0001"
        assert "incomplete tasks" in call["data"]["reason"]

    def test_advance_rejected_missing_progress_logs(self, flow_env, notify_collector):
        """任务 done 但无进度日志 → 回调 advance_rejected + reason。"""
        _mk_story(flow_env)
        ph1 = _mk_phase(flow_env, "story-notify-0001", "需求分析", 1)
        _mk_task_done_no_log(flow_env, ph1, "story-notify-0001", "写需求文档")

        result = _run(story_flow_tool.advance_handler("story-notify-0001"))
        data = json.loads(result)

        assert data["rejected"] is True
        assert len(notify_collector) == 1
        call = notify_collector[0]
        assert call["kind"] == "advance_rejected"
        assert "progress logs" in call["data"]["reason"]

    def test_advance_last_phase_all_done(self, flow_env, notify_collector):
        """推进最后一阶段 → 回调 advanced + all_done=True。"""
        _mk_story(flow_env)
        ph1 = _mk_phase(flow_env, "story-notify-0001", "需求分析", 1)
        _mk_task_done_with_log(flow_env, ph1, "story-notify-0001", "写需求文档")

        result = _run(story_flow_tool.advance_handler("story-notify-0001"))
        data = json.loads(result)

        assert data["advanced"] is True
        assert data["all_phases_done"] is True
        assert notify_collector == [{
            "story_id": "story-notify-0001",
            "kind": "advanced",
            "data": {"all_done": True},
        }]

    def test_advance_not_found_no_notify(self, flow_env, notify_collector):
        """Story 不存在 → error 返回，不触发通知。"""
        result = _run(story_flow_tool.advance_handler("story-missing"))
        assert json.loads(result)["error"]
        assert notify_collector == []


class TestCompleteNotify:
    def test_complete_success_notifies_completed(self, flow_env, notify_collector):
        """完成成功 → 回调 completed。"""
        _mk_story(flow_env)
        ph1 = _mk_phase(flow_env, "story-notify-0001", "需求分析", 1)
        _mk_task_done_with_log(flow_env, ph1, "story-notify-0001", "写需求文档")
        # 所有 Phase 标记 done（check_story_complete 要求）
        conn = flow_env.conn()
        conn.execute(
            "UPDATE flow_phases SET status = 'done' WHERE issue_id = ?",
            ("story-notify-0001",),
        )
        conn.commit()
        conn.close()

        result = _run(story_flow_tool.complete_handler("story-notify-0001", "完成了"))
        data = json.loads(result)

        assert data["completed"] is True
        # 036 上线前补口：执行完成落 resolved（done 由后续完成确认产生）
        assert data["status"] == "resolved"
        assert "等待验收" in data["note"]
        assert notify_collector == [{
            "story_id": "story-notify-0001",
            "kind": "completed",
            "data": {
                "status": "resolved",
                "approval": "no_channel",
                "approval_error": "",
            },
        }]

    def test_complete_approved_marks_done_without_extra_card(self, flow_env, notify_collector, monkeypatch):
        """授权卡通过 ⇒ 直接 done；不再补「等待验收」生命周期卡。"""
        _mk_story(flow_env)
        ph1 = _mk_phase(flow_env, "story-notify-0001", "需求分析", 1)
        _mk_task_done_with_log(flow_env, ph1, "story-notify-0001", "写需求文档")
        conn = flow_env.conn()
        conn.execute(
            "UPDATE flow_phases SET status = 'done' WHERE issue_id = ?",
            ("story-notify-0001",),
        )
        conn.commit()
        conn.close()

        async def approved(story, story_id):
            return {"outcome": "approved", "approval_id": "apv-1"}

        monkeypatch.setattr(story_flow_tool, "_request_completion_approval", approved)
        data = json.loads(
            _run(story_flow_tool.complete_handler("story-notify-0001", "完成了"))
        )
        assert data["status"] == "done"
        assert data["approval_id"] == "apv-1"
        assert notify_collector[-1]["data"] == {
            "status": "done",
            "approval": "sent",
        }

    def test_complete_reworked_returns_in_progress(self, flow_env, notify_collector, monkeypatch):
        """验收打回 ⇒ 回到 in_progress，不落 done。"""
        _mk_story(flow_env)
        ph1 = _mk_phase(flow_env, "story-notify-0001", "需求分析", 1)
        _mk_task_done_with_log(flow_env, ph1, "story-notify-0001", "写需求文档")
        conn = flow_env.conn()
        conn.execute(
            "UPDATE flow_phases SET status = 'done' WHERE issue_id = ?",
            ("story-notify-0001",),
        )
        conn.commit()
        conn.close()

        async def reworked(story, story_id):
            return {"outcome": "reworked", "approval_id": "apv-2"}

        monkeypatch.setattr(story_flow_tool, "_request_completion_approval", reworked)
        data = json.loads(
            _run(story_flow_tool.complete_handler("story-notify-0001", "完成了"))
        )
        assert data["status"] == "in_progress"
        assert data["reworked"] is True
        assert notify_collector[-1]["data"] == {
            "status": "in_progress",
            "approval": "sent",
        }

    def test_complete_hard_reject_no_notify(self, flow_env, notify_collector):
        """L3 硬拒绝 → 不触发 completed 通知。"""
        _mk_story(flow_env)
        ph1 = _mk_phase(flow_env, "story-notify-0001", "需求分析", 1)
        _mk_task_open(flow_env, ph1, "story-notify-0001", "写需求文档")

        result = _run(story_flow_tool.complete_handler("story-notify-0001"))
        data = json.loads(result)

        assert data["rejected"] is True
        assert notify_collector == []


class TestNoCallbackSafety:
    def test_no_callback_advance_no_crash(self, flow_env):
        """未注入回调 → 工具照常工作。"""
        story_flow_tool.set_advance_callbacks(None)
        _mk_story(flow_env)
        ph1 = _mk_phase(flow_env, "story-notify-0001", "需求分析", 1)
        _mk_task_done_with_log(flow_env, ph1, "story-notify-0001", "写需求文档")

        result = _run(story_flow_tool.advance_handler("story-notify-0001"))
        assert json.loads(result)["advanced"] is True

    def test_callback_raise_does_not_break_advance(self, flow_env, monkeypatch):
        """回调抛异常 → 只记日志，工具结果不受影响。"""
        def _bad_cb(story_id, kind, data):
            raise RuntimeError("boom")

        story_flow_tool.set_advance_callbacks(_bad_cb)
        _mk_story(flow_env)
        ph1 = _mk_phase(flow_env, "story-notify-0001", "需求分析", 1)
        _mk_task_done_with_log(flow_env, ph1, "story-notify-0001", "写需求文档")

        result = _run(story_flow_tool.advance_handler("story-notify-0001"))
        assert json.loads(result)["advanced"] is True


class TestNotifyLocales:
    def test_zh_story_advance_keys_render(self):
        lm = LocaleManager("zh")
        msg = lm.t("story.advanced", story_id="s1", phase_num=2, phase_title="开发")
        assert "s1" in msg and "Phase 2" in msg and "开发" in msg
        rejected = lm.t("story.advance_rejected", story_id="s1", reason="task not done")
        assert "推进被拒" in rejected and "task not done" in rejected
        all_done = lm.t("story.advance_all_done", story_id="s1")
        assert "所有阶段已完成" in all_done
        done = lm.t("story.completed", story_id="s1")
        assert "执行完成" in done and "s1" in done
        assert "等待验收" in done
        assert "done" in done  # 明确区分 resolved ≠ done

    def test_en_story_advance_keys_render(self):
        lm = LocaleManager("en")
        msg = lm.t("story.advanced", story_id="s1", phase_num=2, phase_title="Dev")
        assert "advanced to Phase 2" in msg and "Dev" in msg
        rejected = lm.t("story.advance_rejected", story_id="s1", reason="task not done")
        assert "advance rejected" in rejected and "task not done" in rejected
        all_done = lm.t("story.advance_all_done", story_id="s1")
        assert "all phases completed" in all_done
        done = lm.t("story.completed", story_id="s1")
        assert "completed" in done and "s1" in done


class TestRunFeishuNotifyWiring:
    """run_feishu 接线（AST 源码检查，避免 import 副作用）：

    - 导入 story_flow.set_advance_callbacks
    - 定义 _send_story_advance_notify + _chat_ids_for_story
    - 启动时注入 story_flow_set_advance_callbacks(_send_story_advance_notify)
    """

    def test_imports_set_advance_callbacks(self):
        assert "set_advance_callbacks as story_flow_set_advance_callbacks" in RUN_FEISHU_SRC

    def test_notify_sender_defined(self):
        tree = RUN_FEISHU_TREE
        func_names = {
            n.name for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert "_send_story_advance_notify" in func_names
        assert "_chat_ids_for_story" in func_names

    def test_callback_wired_at_startup(self):
        assert "story_flow_set_advance_callbacks(_send_story_advance_notify)" in RUN_FEISHU_SRC

    def test_notify_uses_locale_keys(self):
        # 三种通知都走 locales 文案（zh/en 单语并轨，不硬编码双语）
        sender_src = _function_source("_send_story_advance_notify")
        assert "reporter.locales.t" in sender_src
        assert '"story.advanced"' in sender_src
        assert '"story.advance_rejected"' in sender_src
        assert '"story.advance_all_done"' in sender_src
        assert '"story.completed"' in sender_src

    def test_notify_goes_through_delivery_layer(self):
        # 框架事件收口（消息视觉分层卡）：不再直调 adapter.send_message，
        # 全部经投递层 _deliver_out，且显式声明 kind=framework_event
        # （⇒ post+md；异步派发不阻塞主流程）
        sender_src = _function_source("_send_story_advance_notify")
        assert "send_message" not in sender_src
        assert "_deliver_out(" in sender_src
        assert "kind=KIND_FRAMEWORK_EVENT" in sender_src

    def test_reverse_lookup_session_story_map(self):
        reverse_src = _function_source("_chat_ids_for_story")
        assert "_session_story_map.items()" in reverse_src
        assert "_current_bind_context" in reverse_src


def _function_source(name: str) -> str:
    """提取 run_feishu.py 中指定函数的源码文本。"""
    for node in ast.walk(RUN_FEISHU_TREE):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            lines = RUN_FEISHU_SRC.splitlines()
            return "\n".join(lines[node.lineno - 1: node.end_lineno])
    raise AssertionError(f"function {name} not found in run_feishu.py")
