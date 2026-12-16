"""工作区落点 + 临时区生命周期 · Workspace landing zones & scratch lifecycle.

设计依据：``docs/design/workspace-scratch-lifecycle.md``

本文件钉的是**机制**（不是某个调用方的文案）：

  * Markdown 默认落 ``knowledge/inbox/``；非文档必须显式 ``kind``；
  * ``promote`` 是**移动**（源文件消失），同内容重复只留知识库一份；
  * 跨文件系统走「复制 + fsync + 校验 + 删源」；
  * ``check`` / ``require_settled``：``unsettled`` / ``expired`` 才算未处置，
    ``defer`` 未到期算处置过；
  * TTL：过 scratch / handoff 先进隔离区，隔离再过期才删；``knowledge/`` 永不清；
  * 重复检测：同 sha256 = 确定重复；同名不同内容 = 疑似改过（隔离 + 待复核，不静默删）。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import errno
import json
import os
from pathlib import Path

import pytest

from shepherd.workspace import gate, layout, lifecycle
from shepherd.workspace.tool import _handler


@pytest.fixture
def ws(monkeypatch, tmp_path):
    """干净工作区根（团队模式；不碰真实实例目录）."""
    root = tmp_path / "workspaces" / "team"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(root))
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    return root


def _age(path: Path, *, hours: float = 0, days: float = 0) -> None:
    """把文件 mtime 拨旧（TTL 用例用；不 sleep）."""
    stamp = dt.datetime.now().timestamp() - (hours * 3600 + days * 86400)
    os.utime(path, (stamp, stamp))


# ── 一、默认落点 · Default landing ────────────────────────────────

def test_markdown_defaults_to_knowledge_inbox_not_scratch(ws):
    """文档默认进收件箱：写知识就是写 inbox，不落 scratch。"""
    result = lifecycle.write(layout.KIND_KNOWLEDGE, "kb-note.md", "# 设计\n")

    assert result["path"] == "knowledge/inbox/kb-note.md"
    assert (ws / "knowledge" / "inbox" / "kb-note.md").is_file()
    assert not (ws / "scratch").exists(), "知识写入不该顺手建 scratch"


def test_tool_defaults_markdown_to_knowledge_and_refuses_other_suffixes(ws):
    """工具层：Markdown 可省略 kind（默认知识区）；其它后缀必须显式给 kind。"""
    ok = asyncio.run(_handler("write", path="notes.md", content="# n\n"))
    assert "knowledge/inbox/notes.md" in ok
    assert (ws / "knowledge" / "inbox" / "notes.md").is_file()

    refused = asyncio.run(_handler("write", path="run.log", content="x"))
    assert refused.startswith("Error:"), refused
    assert not (ws / "scratch").exists()


def test_scratch_and_handoff_are_namespaced_by_owner(ws):
    """临时 / 交接按 owner 分目录（完成闸门靠这个归属逐项检查）。"""
    lifecycle.write(layout.KIND_SCRATCH, "run.log", "x", task_id="t-9")
    lifecycle.write(layout.KIND_HANDOFF, "next.md", "y", agent="tester")

    assert (ws / "scratch" / "task-t-9" / "run.log").is_file()
    assert (ws / "handoff" / "agent-tester" / "next.md").is_file()


def test_tool_rejects_unknown_kind(ws):
    refused = asyncio.run(_handler("write", kind="drafts", path="a.md", content="x"))
    assert refused.startswith("Error:")


# ── 二、知识区边界 · Knowledge-area boundaries ────────────────────

def test_knowledge_write_refuses_formal_areas(ws):
    """正式区（decisions/ 等）不接受智能体直写 —— 必须先进收件箱。"""
    with pytest.raises(lifecycle.LifecycleError, match="正式区"):
        lifecycle.write(layout.KIND_KNOWLEDGE, "decisions/x.md", "x")


def test_inbox_write_refuses_conflicting_overwrite_but_is_idempotent(ws):
    """收件箱是共享的：同名不同内容报错（不盖别人的候选）；同内容幂等。"""
    lifecycle.write(layout.KIND_KNOWLEDGE, "a.md", "# v1\n")
    with pytest.raises(lifecycle.LifecycleError, match="同名"):
        lifecycle.write(layout.KIND_KNOWLEDGE, "a.md", "# v2\n")

    again = lifecycle.write(layout.KIND_KNOWLEDGE, "a.md", "# v1\n")
    assert again["path"] == "knowledge/inbox/a.md"
    assert (ws / "knowledge" / "inbox" / "a.md").read_text(encoding="utf-8") == "# v1\n"


# ── 三、promote = 移动 · Promote is a move ────────────────────────

def test_promote_moves_source_away_and_records_the_event(ws):
    """promote 后源文件**不存在**，知识库只有一份；账本记 sha256 / task / agent / 时间。"""
    lifecycle.write(layout.KIND_SCRATCH, "notes.md", "# 结论\n", task_id="t1")
    src = ws / "scratch" / "task-t1" / "notes.md"

    result = lifecycle.promote("scratch/task-t1/notes.md", task_id="t1", agent="tester")

    assert result["promoted"] is True and result["duplicate"] is False
    assert not src.exists(), "promote 必须移走源文件（不是复制）"
    planted = ws / "knowledge" / "inbox" / "notes.md"
    assert planted.read_text(encoding="utf-8") == "# 结论\n"

    events = [e for e in lifecycle.read_events() if e.action == lifecycle.ACTION_PROMOTE]
    assert len(events) == 1
    event = events[0]
    assert event.path == "scratch/task-t1/notes.md"
    assert event.dst == "inbox/notes.md"
    assert event.sha256 == result["sha256"] == lifecycle.sha256_of(planted)
    assert event.task_id == "t1" and event.agent == "tester"
    assert event.at, "账本必须带时间"


def test_promote_same_content_twice_keeps_exactly_one_copy(ws):
    """同内容重复提升：删掉临时侧并记 ``duplicate``，知识库仍只有一份。"""
    lifecycle.write(layout.KIND_KNOWLEDGE, "dup.md", "# same\n")
    lifecycle.write(layout.KIND_SCRATCH, "dup.md", "# same\n", task_id="t2")

    result = lifecycle.promote("scratch/task-t2/dup.md", task_id="t2")

    assert result["duplicate"] is True and result["promoted"] is False
    assert not (ws / "scratch" / "task-t2" / "dup.md").exists()
    inbox_hits = sorted(p.name for p in (ws / "knowledge" / "inbox").iterdir())
    assert inbox_hits == ["dup.md"]
    actions = [e.action for e in lifecycle.read_events()]
    assert lifecycle.ACTION_DUPLICATE in actions


def test_promote_same_content_under_another_name_collapses_to_one_copy(ws):
    """换个文件名提同样内容也算重复 —— 「整理完又留一份副本」正是要抓的形态。

    判据是**内容**，不是文件名：知识库里已有同 sha256 的文件时，删临时侧、
    记 ``duplicate``，指向已存在的那一份（不新增第二个同名文件）。
    """
    lifecycle.write(layout.KIND_SCRATCH, "notes.md", "# same\n", task_id="t4")
    first = lifecycle.promote("scratch/task-t4/notes.md", task_id="t4")

    lifecycle.write(layout.KIND_SCRATCH, "notes-copy.md", "# same\n", task_id="t4")
    second = lifecycle.promote("scratch/task-t4/notes-copy.md", task_id="t4")

    assert second["duplicate"] is True and second["promoted"] is False
    assert Path(second["dst"]) == Path(first["dst"]), "应指向已在知识库的那一份"
    assert not (ws / "scratch" / "task-t4" / "notes-copy.md").exists()
    assert sorted(p.name for p in (ws / "knowledge" / "inbox").iterdir()) == ["notes.md"]


def test_promote_different_content_same_name_does_not_overwrite(ws):
    """同名但内容不同：自动加后缀，两个版本都留着（不静默覆盖别人的文档）。"""
    lifecycle.write(layout.KIND_KNOWLEDGE, "spec.md", "# v1\n")
    lifecycle.write(layout.KIND_SCRATCH, "spec.md", "# v2\n", task_id="t5")

    result = lifecycle.promote("scratch/task-t5/spec.md", task_id="t5")

    assert result["duplicate"] is False
    inbox = {p.name: p.read_text(encoding="utf-8") for p in (ws / "knowledge" / "inbox").iterdir()}
    assert inbox["spec.md"] == "# v1\n"
    assert sorted(inbox.values()) == ["# v1\n", "# v2\n"], inbox


def test_promote_cross_device_copies_verifies_then_deletes_source(ws, monkeypatch):
    """跨文件系统：复制 → fsync → 校验 → 落位 → 删源（第一次 os.replace 抛 EXDEV）。"""
    lifecycle.write(layout.KIND_SCRATCH, "big.bin", "payload", task_id="t3")
    src = ws / "scratch" / "task-t3" / "big.bin"

    real_replace = os.replace
    seen = {"n": 0}

    def flaky_replace(a, b):
        seen["n"] += 1
        if seen["n"] == 1:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(a, b)

    monkeypatch.setattr(os, "replace", flaky_replace)
    result = lifecycle.promote("scratch/task-t3/big.bin", to="knowledge/attachments")
    monkeypatch.undo()

    dst = Path(result["dst"])
    assert dst.is_file() and dst.read_text(encoding="utf-8") == "payload"
    assert not src.exists(), "跨设备路径也必须删源（不允许两边都留）"
    assert result["sha256"] == lifecycle.sha256_of(dst)
    assert seen["n"] >= 2, "必须走「临时文件 + os.replace」的兜底路径"


def test_promote_refuses_source_inside_knowledge_and_path_escape(ws):
    lifecycle.write(layout.KIND_KNOWLEDGE, "x.md", "x")
    with pytest.raises(lifecycle.LifecycleError, match="源已在知识库"):
        lifecycle.promote("knowledge/inbox/x.md")

    with pytest.raises(layout.WorkspaceError):
        lifecycle.promote("../outside.md")


def test_promote_refuses_missing_project_kb(ws):
    lifecycle.write(layout.KIND_SCRATCH, "n.md", "n", task_id="t4")
    with pytest.raises(lifecycle.LifecycleError, match="项目知识库不存在"):
        lifecycle.promote("scratch/task-t4/n.md", project_id="ghost-project")


# ── 四、check / 完成闸门 · Check & completion gate ────────────────

def test_check_flags_unsettled_file(ws):
    lifecycle.write(layout.KIND_SCRATCH, "leftover.log", "x", task_id="t5")

    report = lifecycle.check(task_id="t5")

    assert report["ok"] is False
    assert [row["path"] for row in report["unhandled"]] == ["scratch/task-t5/leftover.log"]
    assert report["unhandled"][0]["state"] == lifecycle.STATE_UNSETTLED


def test_gate_blocks_completion_until_every_file_is_settled(ws):
    lifecycle.write(layout.KIND_SCRATCH, "a.log", "a", task_id="t6")

    with pytest.raises(gate.ScratchGateError) as blocked:
        gate.require_settled(task_id="t6")
    assert blocked.value.code == gate.CODE_SCRATCH_NOT_SETTLED
    assert blocked.value.paths == ["scratch/task-t6/a.log"]

    lifecycle.discard("scratch/task-t6/a.log", reason="一次性日志", task_id="t6")
    assert gate.require_settled(task_id="t6")["ok"] is True


def test_all_three_dispositions_satisfy_the_gate(ws):
    """promote / discard / defer 三种处置都能让闸门放行 —— 缺一不可。"""
    lifecycle.write(layout.KIND_SCRATCH, "keep.md", "# k\n", task_id="t7")
    lifecycle.write(layout.KIND_SCRATCH, "drop.log", "d", task_id="t7")
    lifecycle.write(layout.KIND_SCRATCH, "later.log", "l", task_id="t7")
    expires = (dt.datetime.now().astimezone() + dt.timedelta(days=1)).isoformat()

    lifecycle.promote("scratch/task-t7/keep.md", task_id="t7")
    lifecycle.discard("scratch/task-t7/drop.log", reason="noise", task_id="t7")
    lifecycle.defer("scratch/task-t7/later.log", expires_at=expires, reason="等复现", task_id="t7")

    report = gate.require_settled(task_id="t7")
    assert report["ok"] is True
    assert [row["path"] for row in report["deferred"]] == ["scratch/task-t7/later.log"]


def test_expired_defer_counts_as_unsettled_again(ws):
    """defer 到期后重新算未处置（延后不是免死金牌）。"""
    lifecycle.write(layout.KIND_SCRATCH, "later.log", "l", task_id="t8")
    expires = (dt.datetime.now().astimezone() + dt.timedelta(hours=2)).isoformat()
    lifecycle.defer("scratch/task-t8/later.log", expires_at=expires, reason="x", task_id="t8")

    later = dt.datetime.now().astimezone() + dt.timedelta(days=2)
    report = lifecycle.check(task_id="t8", now=later)
    assert report["ok"] is False
    assert report["unhandled"][0]["state"] == lifecycle.STATE_EXPIRED


def test_defer_requires_future_expiry_and_reason(ws):
    lifecycle.write(layout.KIND_SCRATCH, "x.log", "x", task_id="t9")
    with pytest.raises(lifecycle.LifecycleError, match="必须在将来"):
        lifecycle.defer("scratch/task-t9/x.log", expires_at="2020-01-01", reason="x")
    with pytest.raises(lifecycle.LifecycleError, match="理由"):
        lifecycle.defer("scratch/task-t9/x.log", expires_at="2999-01-01", reason="")


def test_gate_can_be_disabled_by_config(ws, monkeypatch):
    """``workspace.scratch_gate=false`` ⇒ 放行（但要显式报告 gate_disabled）。"""
    from shepherd import config_loader

    lifecycle.write(layout.KIND_SCRATCH, "x.log", "x", task_id="t10")
    monkeypatch.setattr(
        config_loader, "load_config_value",
        lambda key, *a, **k: False if key == gate.KEY_SCRATCH_GATE else None,
    )

    report = gate.require_settled(task_id="t10")
    assert report["ok"] is True and report.get("gate_disabled") is True


# ── 五、TTL 清扫 · TTL sweep ──────────────────────────────────────

def test_sweep_quarantines_expired_scratch_and_handoff(ws):
    scratch = ws / "scratch" / "task-old" / "old.log"
    scratch.parent.mkdir(parents=True)
    scratch.write_text("old", encoding="utf-8")
    _age(scratch, hours=30)

    handoff = ws / "handoff" / "task-old" / "old.md"
    handoff.parent.mkdir(parents=True)
    handoff.write_text("old", encoding="utf-8")
    _age(handoff, days=8)

    report = lifecycle.sweep(apply=True)

    assert {row["src"] for row in report.quarantined} == {
        "scratch/task-old/old.log",
        "handoff/task-old/old.md",
    }
    assert not scratch.exists() and not handoff.exists()
    quarantined = sorted(p.name for p in (ws / "scratch" / "quarantine").rglob("*") if p.is_file())
    assert quarantined == ["old.log", "old.md"]
    assert any(e.action == lifecycle.ACTION_QUARANTINE for e in lifecycle.read_events())


def test_sweep_dry_run_reports_without_touching_anything(ws):
    stale = ws / "scratch" / "task-old" / "old.log"
    stale.parent.mkdir(parents=True)
    stale.write_text("old", encoding="utf-8")
    _age(stale, hours=48)

    report = lifecycle.sweep(apply=False)

    assert report.applied is False
    assert len(report.quarantined) == 1
    assert stale.is_file(), "dry-run 不能动文件"


def test_sweep_never_touches_knowledge(ws):
    """知识库永不清扫：放一份「很旧」的知识文件，sweep 之后必须原样还在。"""
    knowledge = ws / "knowledge" / "inbox" / "ancient.md"
    knowledge.parent.mkdir(parents=True)
    knowledge.write_text("# ancient\n", encoding="utf-8")
    _age(knowledge, days=3650)

    lifecycle.sweep(apply=True)

    assert knowledge.is_file()


def test_sweep_purges_quarantine_only_after_its_own_ttl(ws):
    """隔离区二次过期才删：文件 mtime 旧但**刚进隔离** ⇒ 不删；隔离久了 ⇒ 删。"""
    fresh = ws / "scratch" / "quarantine" / "20261214" / "task-x" / "fresh.log"
    fresh.parent.mkdir(parents=True)
    fresh.write_text("f", encoding="utf-8")
    _age(fresh, hours=1)

    old = ws / "scratch" / "quarantine" / "20200101" / "task-x" / "old.log"
    old.parent.mkdir(parents=True)
    old.write_text("o", encoding="utf-8")
    _age(old, days=30)

    report = lifecycle.sweep(apply=True, settings={
        "scratch_ttl_hours": 24, "handoff_ttl_days": 7, "quarantine_ttl_days": 7,
    })

    assert fresh.is_file(), "刚进隔离的文件不能被立刻删"
    assert not old.exists()
    assert [Path(row["path"]).name for row in report.purged] == ["old.log"]
    assert any(e.action == lifecycle.ACTION_PURGE for e in lifecycle.read_events())


def test_sweep_keeps_unexpired_defer(ws):
    pending = ws / "scratch" / "task-y" / "later.log"
    pending.parent.mkdir(parents=True)
    pending.write_text("l", encoding="utf-8")
    _age(pending, hours=72)
    expires = (dt.datetime.now().astimezone() + dt.timedelta(days=3)).isoformat()
    lifecycle.defer("scratch/task-y/later.log", expires_at=expires, reason="等复现", task_id="t-y")

    report = lifecycle.sweep(apply=True)

    assert pending.is_file(), "未到期的 defer 是约定，不是遗忘"
    assert [row["path"] for row in report.kept_deferred] == ["scratch/task-y/later.log"]


# ── 六、重复检测 · Duplicate detection ────────────────────────────

def test_duplicates_finds_same_hash_copy_and_quarantines_it(ws):
    lifecycle.write(layout.KIND_KNOWLEDGE, "fact.md", "# fact\n")
    copy = ws / "scratch" / "task-t11" / "fact.md"
    copy.parent.mkdir(parents=True)
    copy.write_bytes((ws / "knowledge" / "inbox" / "fact.md").read_bytes())

    report = lifecycle.duplicates(clean=True)

    assert [row["path"] for row in report["same_content"]] == ["scratch/task-t11/fact.md"]
    assert not copy.exists(), "同哈希副本要被清理（进隔离区，不是直删）"
    assert (ws / "knowledge" / "inbox" / "fact.md").is_file()
    assert any(p.name == "fact.md" for p in (ws / "scratch" / "quarantine").rglob("*"))


def test_edited_copy_same_name_goes_to_quarantine_and_needs_review(ws):
    """同名不同内容：进隔离区 + 标记待复核，**不静默删**（可能是唯一的新版本）。"""
    lifecycle.write(layout.KIND_KNOWLEDGE, "PROJECT.md", "# v1\n")
    edited = ws / "scratch" / "task-t12" / "PROJECT.md"
    edited.parent.mkdir(parents=True)
    edited.write_text("# v2 edited\n", encoding="utf-8")

    report = lifecycle.duplicates(clean=True)

    assert [row["path"] for row in report["edited_copies"]] == ["scratch/task-t12/PROJECT.md"]
    assert report["needs_review"] == ["scratch/task-t12/PROJECT.md"]
    assert not edited.exists()
    quarantined = [p for p in (ws / "scratch" / "quarantine").rglob("PROJECT.md")]
    assert quarantined and quarantined[0].read_text(encoding="utf-8") == "# v2 edited\n"
    # 知识库里的原版没被覆盖
    assert (ws / "knowledge" / "inbox" / "PROJECT.md").read_text(encoding="utf-8") == "# v1\n"


# ── 七、账本 · Ledger ─────────────────────────────────────────────

def test_ledger_is_append_only_and_records_everything(ws):
    lifecycle.write(layout.KIND_SCRATCH, "a.log", "a", task_id="t13")
    lifecycle.discard("scratch/task-t13/a.log", reason="noise", task_id="t13")
    first = layout.events_path().read_text(encoding="utf-8")

    lifecycle.write(layout.KIND_SCRATCH, "b.log", "b", task_id="t13")
    second = layout.events_path().read_text(encoding="utf-8")

    assert second.startswith(first), "新事件只能追加，不能重写历史"
    assert len(second.splitlines()) == len(first.splitlines()) + 1
    rows = [json.loads(line) for line in second.splitlines()]
    assert rows[-1]["path"] == "scratch/task-t13/b.log"
    assert all("at" in row and "action" in row for row in rows)


# ── 八、有界视图 · Bounded check / gate payloads (#148) ──────────

def _seed_scratch(ws, owner: str, count: int) -> None:
    """直接落文件（不写账本 ⇒ 都是 unsettled）：造大片 scratch 用."""
    base = ws / "scratch" / owner
    base.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        (base / f"f{index:03d}.log").write_text("x", encoding="utf-8")


def test_tool_check_response_is_bounded_with_exact_totals(ws):
    _seed_scratch(ws, "task-t20", 75)

    raw = asyncio.run(_handler("check", task_id="t20"))
    view = json.loads(raw)

    assert view["ok"] is False
    assert view["entries_total"] == 75
    assert view["unhandled_total"] == 75
    assert view["deferred_total"] == 0
    assert view["settled_total"] == 0
    assert len(view["unhandled"]) == gate.MAX_LISTED == view["max_listed"]
    assert view["truncated"] is True
    assert view["by_dir"] == {"scratch/task-t20": 75}
    assert "entries" not in view and "settled" not in view
    assert len(raw) < 20_000, f"工具响应必须有界，实际 {len(raw)} 字节"


def test_tool_check_bounded_view_reports_all_owner_dirs(ws):
    _seed_scratch(ws, "task-t21", 33)
    _seed_scratch(ws, "agent-a21", 4)

    view = json.loads(asyncio.run(_handler("check", task_id="t21", agent="a21")))

    assert view["unhandled_total"] == 37
    assert view["entries_total"] == 37
    assert len(view["unhandled"]) == gate.MAX_LISTED
    assert view["truncated"] is True
    assert view["by_dir"] == {"scratch/task-t21": 33, "scratch/agent-a21": 4}


def test_tool_check_small_result_is_complete_and_not_flagged(ws):
    lifecycle.write(layout.KIND_SCRATCH, "a.log", "a", task_id="t22")
    lifecycle.write(layout.KIND_SCRATCH, "b.md", "# b\n", task_id="t22")

    view = json.loads(asyncio.run(_handler("check", task_id="t22")))

    assert view["ok"] is False
    assert view["truncated"] is False
    assert view["unhandled_total"] == len(view["unhandled"]) == 2
    assert view["entries_total"] == 2
    assert sorted(row["path"] for row in view["unhandled"]) == [
        "scratch/task-t22/a.log",
        "scratch/task-t22/b.md",
    ]
    assert view["by_dir"] == {"scratch/task-t22": 2}


def test_tool_check_empty_scratch_is_complete_and_not_flagged(ws):
    view = json.loads(asyncio.run(_handler("check", task_id="t-none")))

    assert view["ok"] is True
    assert view["entries_total"] == 0
    assert view["unhandled_total"] == 0
    assert view["deferred_total"] == 0
    assert view["settled_total"] == 0
    assert view["unhandled"] == [] and view["deferred"] == []
    assert view["truncated"] is False
    assert view["by_dir"] == {}


def test_tool_check_deferred_list_is_bounded_too(ws):
    expires = (dt.datetime.now().astimezone() + dt.timedelta(days=1)).isoformat()
    for index in range(gate.MAX_LISTED + 5):
        name = f"d{index:02d}.log"
        lifecycle.write(layout.KIND_SCRATCH, name, "x", task_id="t25")
        lifecycle.defer(f"scratch/task-t25/{name}", expires_at=expires, reason="later", task_id="t25")

    view = json.loads(asyncio.run(_handler("check", task_id="t25")))

    assert view["ok"] is True
    assert view["unhandled_total"] == 0
    assert view["deferred_total"] == gate.MAX_LISTED + 5
    assert len(view["deferred"]) == gate.MAX_LISTED
    assert view["settled_total"] == 0
    assert view["truncated"] is True


def test_gate_error_payload_is_bounded_with_exact_total(ws):
    _seed_scratch(ws, "task-t23", 55)

    with pytest.raises(gate.ScratchGateError) as blocked:
        gate.require_settled(task_id="t23")

    err = blocked.value
    payload = err.as_dict()
    assert len(payload["unhandled"]) == gate.MAX_LISTED
    assert payload["unhandled_total"] == 55
    assert payload["truncated"] is True
    assert payload["max_listed"] == gate.MAX_LISTED
    assert len(err.paths) == gate.MAX_LISTED
    assert err.unhandled_total == 55
    assert len(err.report["unhandled"]) == gate.MAX_LISTED
    assert "55" in str(err)


def test_gate_message_keeps_existing_readable_format(ws):
    from shepherd.locales import LocaleManager

    lifecycle.write(layout.KIND_SCRATCH, "only.log", "x", task_id="t24")

    with pytest.raises(gate.ScratchGateError) as blocked:
        gate.require_settled(task_id="t24")

    expected = LocaleManager().t(
        "workspace.scratch_gate_blocked",
        count=1,
        paths="scratch/task-t24/only.log",
        root=str(layout.workspace_root()),
    )
    assert str(blocked.value) == expected


def test_lifecycle_check_keeps_full_raw_report_for_internal_callers(ws):
    _seed_scratch(ws, "task-t26", 30)

    report = lifecycle.check(task_id="t26")

    assert len(report["entries"]) == 30
    assert len(report["unhandled"]) == 30
    bounded = gate.bounded_report(report)
    assert bounded["unhandled_total"] == 30 and len(bounded["unhandled"]) == gate.MAX_LISTED
