"""036 · 阶段 3.5：reopen 的启动守卫补口（``archived`` 恢复不许绕守卫）.

设计依据
--------
- ``docs/design/flow-binding-roles.md`` §6.3（启动守卫挂在哪 · 全量审计口径）
- ``docs/design/lifecycle-and-execution-flow.md`` §3.3
- ``docs/ADR.md``「Issue 必须有唯一主 Flow」

覆盖
----
1. ``db.reopen_story`` / ``db.reopen_story_detail`` 两种落点：
   有 active 主 Flow ⇒ ``in_progress``；没有 ⇒ ``open``（且**不伪造**主绑定）。
2. legacy 主绑定（``origin=legacy``）照旧恢复为 ``in_progress``；
   ``superseded`` 行不算主 Flow（判据只有 ``get_primary_flow``）。
3. 非 ``archived`` 仍返回 ``False``；重复 reopen 幂等（第二次一行不写）。
4. ``story_archive(action='reopen')`` 回话带 ``new_status`` / ``primary_flow_required``，
   落到 ``open`` 时附「先绑定主 Flow」的 hint。
5. 审计：仓库里写 ``issues.status`` 的函数集合 = 已登记清单（新入口必须先登记）；
   ``assigned`` / ``in_progress`` 的写入者都有守卫或明确豁免。
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import re
import sqlite3
from pathlib import Path

import pytest

from shepherd.flow import commands as flow_commands
from shepherd.flow import db as flow_db
from shepherd.tools import issue_archive as archive_tool
from shepherd.tools import story_flow as story_flow_tool

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "shepherd"


# ── 夹具 ────────────────────────────────────────────────────────────────


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """隔离的临时 flow.db（``flow_db`` 模块级 DB_PATH 指过去）。"""
    path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()
    return path


def _add_issue(path: str, issue_id: str, status: str = "archived") -> None:
    conn = sqlite3.connect(path)
    if status == "archived":
        conn.execute(
            "INSERT INTO issues (id, title, status, archived_at) "
            "VALUES (?, ?, 'archived', datetime('now', 'localtime'))",
            (issue_id, issue_id),
        )
    else:
        conn.execute(
            "INSERT INTO issues (id, title, status) VALUES (?, ?, ?)",
            (issue_id, issue_id, status),
        )
    conn.commit()
    conn.close()


def _run(coro):
    return asyncio.run(coro)


def _active_primary(issue_id: str) -> list[dict]:
    return [
        row
        for row in flow_db.list_flow_bindings(issue_id)
        if row["binding_role"] == "primary" and row["state"] == "active"
    ]


# ══════════════════════════════════════════════════════════════════════
# ① 两种落点（db 层）
# ══════════════════════════════════════════════════════════════════════


def test_reopen_with_primary_lands_in_progress(env):
    _add_issue(env, "is-primary-1")
    flow_db.record_flow_binding("is-primary-1", "coding-flow")

    detail = flow_db.reopen_story_detail("is-primary-1")

    assert detail["reopened"] is True
    assert detail["previous_status"] == "archived"
    assert detail["new_status"] == flow_db.REOPEN_WITH_PRIMARY == "in_progress"
    assert detail["primary_flow_required"] is False
    assert (detail["primary_flow"] or {}).get("flow") == "coding-flow"
    issue = flow_db.get_issue("is-primary-1")
    assert issue.status == "in_progress"
    assert not issue.archived_at  # 归档时间被清掉


def test_reopen_without_primary_lands_in_open_and_fabricates_no_binding(env):
    """108 条 unbound 同形：恢复到待办，不进入执行态，也不伪造主绑定。"""
    _add_issue(env, "is-bare-1")

    detail = flow_db.reopen_story_detail("is-bare-1")

    assert detail["reopened"] is True
    assert detail["new_status"] == flow_db.REOPEN_WITHOUT_PRIMARY == "open"
    assert detail["primary_flow_required"] is True
    assert detail["primary_flow"] is None
    issue = flow_db.get_issue("is-bare-1")
    assert issue.status == "open"
    assert not issue.archived_at
    # 不伪造：一条绑定行都没写
    assert flow_db.list_flow_bindings("is-bare-1") == []


def test_reopen_allows_legacy_primary_binding(env):
    """31 条 legacy 主绑定：恢复既有工作的语义不变（⇒ in_progress）。"""
    _add_issue(env, "is-legacy-1")
    flow_db.record_flow_binding(
        "is-legacy-1", "coding-flow",
        origin=flow_db.FLOW_BINDING_ORIGIN_LEGACY,
    )

    assert flow_db.reopen_story("is-legacy-1") is True
    assert flow_db.get_issue("is-legacy-1").status == "in_progress"
    assert len(_active_primary("is-legacy-1")) == 1


def test_reopen_superseded_primary_counts_as_unbound(env):
    """停用的主绑定不算主 Flow ⇒ 只恢复到待办（不借历史行绕守卫）。"""
    _add_issue(env, "is-superseded-1")
    binding = flow_db.record_flow_binding("is-superseded-1", "coding-flow")
    flow_db.supersede_flow_binding(binding["binding_id"])

    detail = flow_db.reopen_story_detail("is-superseded-1")

    assert detail["new_status"] == "open"
    assert detail["primary_flow"] is None
    assert flow_db.get_issue("is-superseded-1").status == "open"


def test_reopen_non_archived_returns_false_and_is_idempotent(env):
    _add_issue(env, "is-done-1", status="done")
    assert flow_db.reopen_story("is-done-1") is False
    assert flow_db.get_issue("is-done-1").status == "done"

    # 重复 reopen：第二次已经不再是 archived ⇒ False，new_status 为空
    _add_issue(env, "is-bare-2")
    assert flow_db.reopen_story("is-bare-2") is True
    again = flow_db.reopen_story_detail("is-bare-2")
    assert again["reopened"] is False
    assert again["new_status"] == ""
    assert again["previous_status"] == "open"
    assert flow_db.get_issue("is-bare-2").status == "open"


def test_reopen_missing_issue_returns_false(env):
    detail = flow_db.reopen_story_detail("is-nope")
    assert detail["reopened"] is False
    assert detail["new_status"] == ""
    assert detail["primary_flow"] is None


# ══════════════════════════════════════════════════════════════════════
# ② 调用方（story_archive 工具）
# ══════════════════════════════════════════════════════════════════════


def test_story_archive_reopen_reports_open_with_hint(env):
    _add_issue(env, "is-tool-1")

    data = json.loads(_run(archive_tool.handler("is-tool-1", "reopen")))

    assert data["status"] == "reopened"
    assert data["new_status"] == "open"
    assert data["primary_flow_required"] is True
    assert data["primary_flow"] == ""
    assert "hint" in data and "flow_bind" in data["hint"]
    assert data["message"] == archive_tool._locales.t("story.reopened_to_open")
    assert flow_db.get_issue("is-tool-1").status == "open"


def test_story_archive_reopen_with_primary_keeps_existing_message(env):
    _add_issue(env, "is-tool-2")
    flow_db.record_flow_binding("is-tool-2", "coding-flow")

    data = json.loads(_run(archive_tool.handler("is-tool-2", "reopen")))

    assert data["new_status"] == "in_progress"
    assert data["primary_flow_required"] is False
    assert data["primary_flow"] == "coding-flow"
    assert "hint" not in data
    assert data["message"] == archive_tool._locales.t("story.reopened")


# ══════════════════════════════════════════════════════════════════════
# ③ 审计：能写 assigned / in_progress 的路径必须登记
# ══════════════════════════════════════════════════════════════════════

#: 仓库里**允许**直写 ``issues.status`` 的 (模块相对路径, 函数名)。
#: 新增入口（生命周期状态机、Issue 级 assigned 命令…）⇒ 先在这张表登记，
#: 并同时补守卫或写清「不适用」的理由（docs/design/flow-binding-roles.md §6.3）。
ISSUE_STATUS_WRITERS: set[tuple[str, str]] = {
    ("flow/db.py", "update_story_status"),      # 守卫：assigned / in_progress（完成态转发 completion）
    ("flow/db.py", "_archive_unchecked"),       # 归档专用（私有，唯一公开出口转发）
    ("flow/db.py", "reopen_story_detail"),      # 阶段 3.5：按主 Flow 二分
    # 036 上线前补口：完成收口唯一写入者（先过发布门禁 + resolved 守卫）
    ("flow/completion.py", "_write_resolved"),
    # 037 卡 2：生命周期动作服务（done 的唯一写入者 + 打回落点）
    ("flow/lifecycle_actions.py", "start_issue"),      # 守卫：open 限定 + 不要求主 Flow
    ("flow/lifecycle_actions.py", "confirm_done"),     # 守卫：确认策略 + 独立性/人类 owner
    ("flow/lifecycle_actions.py", "reopen_resolved"),  # 守卫：resolved 限定 + 必须有原因
    # 0.4.0（054）· Issue 级 Review / QA 门禁判定：reviewed / accepted / rework 三个落点
    # 都在这里（守卫：门禁策略 + 判定人槽位 + 独立性 + 顺序不可跳过）
    ("flow/lifecycle_actions.py", "gate_decision"),
    # 054 · 追加 Task 时把 reviewed / accepted 也自动打回 in_progress（同事务，快照前进）
    ("flow/commands.py", "append_task"),
    # 私有公共底座：语句前缀由上面两个调用方以字面量传入；本身要求
    # expected_status 匹配 + revision 乐观锁（0 行即 version_conflict）
    ("flow/lifecycle_actions.py", "_apply_update"),
    # 0.4.0 卡 5（#284）：resolved 追加 Task 同事务自动 reopened -> in_progress
    ("flow/commands.py", "append_task"),
    # 0.6.0（#411）· 同项目跨 Issue 移动 Task：目标 Issue 在 pre-terminal
    # （resolved / reviewed / accepted）⇒ 同事务重开为 reopen。守卫四件（与 append_task 同一口径）：
    # ① 权限 maintainer 档 task:reassign（无 own 变体）；② 终态先由 issue_accepts_appended_task 拒，
    # 只对 PRE_TERMINAL_STATUSES 重开；③ 状态判定与写入同事务同连接（UPDATE 自带 AND status = ?）；
    # ④ 落点是 reopen（不是 assigned / in_progress）⇒ 不触发主 Flow 启动守卫、不动主绑定。
    ("flow/commands.py", "move_task"),
    # 0.6.0（#407 M1c）· 全局配置：删自定义状态时同事务把存量 Issue 迁到 migrate_to
    # （守卫：migrate_to 必须是非 done 的现存状态 + workflow:manage + 每条一条事件）
    ("flow/commands.py", "delete_workflow_status"),
    # 0.6.0（#407 M1c）· 自定义 effect=normal 迁移的唯一入口（守卫：策略矩阵判定
    # evaluate_transition + 只接 effect=normal 的边；内置 7 个 action 仍走 transition_issue）
    # 0.6.1（#436）· 终态守卫：写库前先调 _guard_not_terminal（done 上的自定义迁移
    # ⇒ already_terminal，判在策略查找之前）
    ("flow/commands.py", "normal_transition"),
    # 0.7.0 · #434 M5 · 管理员状态纠错（maintainer+ 任意来源状态 → 项目有效状态目录内
    # 任意状态）：唯一新增的管理员覆盖入口。守卫四件：
    # ① 权限 maintainer 及以上（issue:correct_status，与 issue:gate_decide 同档；
    #    own / developer 通道不存在，自动化窄表里也没有它）；
    # ② 强制 reason（缺 ⇒ reason_required）＋ 目标状态必须在项目当前有效状态目录
    #    （valid_status_catalog：内置 7 个 + 未软删自定义状态；archived 永不是目标）；
    # ③ 写库语句自带 ``AND status = ?``（来源状态乐观条件）＋ revision 乐观锁；
    # ④ 落点可为任意状态（含 archived 行离开归档时清 archived_at），只写
    #    domain_events（issue.status_corrected）不写 issue_gate_results、不伪造门禁结论；
    #    状态真变化时同语句 reopen_count += 1（交付快照前进 cycle:N -> N+1）。
    ("flow/lifecycle_actions.py", "correct_status"),
    # 0.8.2 · #540 · Issue 层 ``assigned`` 状态的唯一投影写手（**不是用户迁移**）：
    # 只写 open ↔ assigned 与 open/assigned → in_progress（in_progress 的降级必须显式
    # ``allow_downgrade_from_in_progress=True``，只由「放回待领」类触发传）；写库自带
    # ``AND status = ? AND revision = ?`` 乐观条件；不要求主 Flow（``require_primary_flow``
    # 只守 ``db.update_story_status`` 那条 legacy 路）。
    ("flow/commands.py", "_project_issue_status"),
}

_ISSUE_STATUS_SQL = re.compile(r"UPDATE issues SET status\s*=")


def _writers(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text)
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            seg = ast.get_source_segment(text, node) or ""
            if _ISSUE_STATUS_SQL.search(seg):
                found.add(node.name)
    return found


def test_issue_status_writers_match_registry():
    """新写入口必须登记 —— 否则这条审计会先红，逼着补守卫/写豁免理由。"""
    seen: set[tuple[str, str]] = set()
    for path in sorted(SRC.rglob("*.py")):
        for fn in _writers(path):
            seen.add((path.relative_to(SRC).as_posix(), fn))
    assert seen == ISSUE_STATUS_WRITERS, (
        f"未登记的 issues.status 写入口: {sorted(seen - ISSUE_STATUS_WRITERS)}；"
        f"登记但已不存在: {sorted(ISSUE_STATUS_WRITERS - seen)}"
    )


def test_540_projection_writer_is_registered_and_guard_catches_drift():
    """0.8.2 · #540 · 反证：投影写手在源码里存在且已登记；拿掉登记项时守卫判据必红。"""
    seen: set[tuple[str, str]] = set()
    for path in sorted(SRC.rglob("*.py")):
        for fn in _writers(path):
            seen.add((path.relative_to(SRC).as_posix(), fn))
    entry = ("flow/commands.py", "_project_issue_status")
    assert entry in seen  # 源码里确实有这个写手
    assert seen == ISSUE_STATUS_WRITERS  # 已登记 ⇒ 守卫绿
    unregistered = ISSUE_STATUS_WRITERS - {entry}
    assert seen != unregistered  # 未登记 ⇒ 守卫判据（seen == registry）必红


def test_execution_state_writers_are_guarded():
    """每条能写 assigned / in_progress 的路径：要么有守卫，要么只按主 Flow 二分。"""
    assert "require_primary_flow" in inspect.getsource(flow_db.update_story_status)
    assert "start_issue" in inspect.getsource(story_flow_tool.advance_handler)

    reopen_body = inspect.getsource(flow_db.reopen_story_detail)
    assert "get_primary_flow(" in reopen_body
    assert "REOPEN_WITH_PRIMARY" in reopen_body
    assert "REOPEN_WITHOUT_PRIMARY" in reopen_body

    # 守卫判据与写入必须是同一个连接（另开库 = 判了空库）
    assert "conn=working" in reopen_body


def test_move_task_reopen_writer_keeps_its_guard_rationale():
    """``move_task`` 的 ``issues.status`` 写入（pre-terminal 目标 Issue ⇒ ``reopen``）没绕开守卫。

    登记理由的四条必须同时为真（改掉任一条 ⇒ 这条审计先红，逼着重写理由）：
    1. 权限是对项目判的 maintainer 档 ``task:reassign``（无 own 变体）；
    2. 终态先由 ``issue_accepts_appended_task`` 拒，只对 ``PRE_TERMINAL_STATUSES`` 重开；
    3. 状态判定与写入同一个事务同一个连接，UPDATE 自带 ``AND status = ?``（乐观条件）；
    4. 落点是 ``reopen``（不是 assigned / in_progress）⇒ 不触发主 Flow 启动守卫、不动主绑定。
    """
    body = inspect.getsource(flow_commands.move_task)
    assert 'action="task:reassign"' in body
    assert "issue_accepts_appended_task" in body
    assert "flow_lifecycle.PRE_TERMINAL_STATUSES" in body
    assert "with _transaction(conn, path=path) as work:" in body
    assert "WHERE id = ? AND status = ?" in body
    assert "flow_lifecycle.STATUS_REOPEN" in body
    # 不走「按主 Flow 二分」那条路（那是 archived 恢复的落点，不是移动重开）
    assert "reopen_story_detail" not in body
    assert "get_primary_flow" not in body


def test_normal_transition_writer_keeps_terminal_guard():
    """0.6.1 · #436：``normal_transition`` 写 ``issues.status`` 前先过终态守卫。

    调用点断言（不是「函数存在」）：守卫必须**在策略查找之前**、且在写库语句之前 ——
    存量坏策略（手工改库塞的 ``from_status=done`` 边）改不了答案，异常路径不留任何写入。
    """
    body = inspect.getsource(flow_commands.normal_transition)
    assert "_guard_not_terminal" in body
    assert body.index("_guard_not_terminal") < body.index("transition_by_key(")
    assert body.index("_guard_not_terminal") < body.index("UPDATE issues SET status")


def test_archived_reopen_reaches_db_layer_only_through_detail():
    """两个调用方都走 detail（落点由 db 层决定），不再各自假定 in_progress。"""
    archive_src = (SRC / "tools" / "issue_archive.py").read_text(encoding="utf-8")
    gateway_src = (SRC / "gateway" / "run_feishu.py").read_text(encoding="utf-8")

    for src in (archive_src, gateway_src):
        assert "reopen_story_detail(" in src
        assert "new_status" in src
    # /continue 的恢复文案按落点分两种
    assert "commands.story_reopened_unbound" in gateway_src
