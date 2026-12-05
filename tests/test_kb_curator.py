"""C9 验收 · 知识库整理者（``knowledge/curator.py``）.

设计依据 · Design: ``docs/design/project-kb-inbox-curator.md``
上游 · Upstream: ``knowledge/inbox.py``（状态机 / 指纹）、``knowledge/scaffold.py``（布局）

断言的四条验收:

  1. ⭐ **提交 → 整理 → merged 闭环**：笔记落正式区、``PROJECT.md`` 挂上链、
     提案状态走到 ``merged``；
  2. ⭐ **重复提交合并 / 低置信退回**：同指纹只产生一篇笔记，其余标 ``merged`` 并指向
     同一目标；``confidence: low`` 直接 ``rejected``（带原因）且不进正式区；
  3. ⭐ **无整理者只进不出**：``curator.agent`` 为空 ⇒ ``run`` 什么都不写，
     绝不兜底到主智能体；
  4. ⭐ **整理失败可回滚 ``PROJECT.md``**：入口超上限 / 写失败 ⇒ 笔记删除、
     入口逐字复原、提案留在 ``accepted`` 等下轮。

另加单项目互斥（``.curator.lock``，含过期锁接管）、触发判据、每日巡检与每周深检。

边界：只用 ``tmp_path`` 造知识库与临时 ``flow.db``，不碰真实项目目录、不访问网络。
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from shepherd.config_loader import DEFAULT_CONFIG
from shepherd.flow import db as flow_db
from shepherd.flow import project_store
from shepherd.knowledge import curator as C
from shepherd.knowledge import inbox as I

NOW = datetime(2026, 12, 5, 13, 40, tzinfo=datetime.now().astimezone().tzinfo)
TZ = NOW.tzinfo

PROJECT_MD = """# 项目知识库 · 示例

## 关键决策

## 索引

- 决策：`decisions/`
- 踩坑：`pitfalls/`
"""

FACTS_YAML = """# 机器事实
project:
  id: "prj-a"
  name: "示例"
repos: []
services: []
ports:
  - port: 8080
    owner: "gateway"
databases: []
# 尾部注释：人工维护，合并后必须还在
"""


# ── fixtures ────────────────────────────────────────────────────────

def _seed_kb(root: Path) -> Path:
    (root / "inbox").mkdir(parents=True)
    (root / "inbox" / "README.md").write_text("# Inbox\n", encoding="utf-8")
    for name in ("decisions", "pitfalls", "issues"):
        (root / name).mkdir()
        (root / name / ".gitkeep").write_text("", encoding="utf-8")
    (root / "PROJECT.md").write_text(PROJECT_MD, encoding="utf-8")
    (root / "facts.yaml").write_text(FACTS_YAML, encoding="utf-8")
    return root


@pytest.fixture()
def kb(tmp_path) -> Path:
    return _seed_kb(tmp_path / "kb")


def _submit(kb: Path, **kwargs):
    payload = {
        "type": "decision",
        "what": "入口网关端口固定 8080",
        "why": "部署脚本与健康检查都按 8080 写死",
        "evidence": ["话题 om_x1"],
        "scope": ["gateway"],
        "confidence": "high",
        "source": "feishu:om_x1",
        "root": kb,
        "now": NOW,
    }
    payload.update(kwargs)
    return I.submit(**payload)


def _notes(kb: Path, directory: str) -> list[Path]:
    return sorted(path for path in (kb / directory).glob("*.md"))


# ── 1. 闭环 ────────────────────────────────────────────────────────

def test_batch_closes_the_loop(kb):
    decision = _submit(kb).proposal
    pitfall = _submit(
        kb,
        type="pitfall",
        what="GBK terminal garbles deploy log",
        why="乱码掩盖真实报错",
        scope=["deploy"],
    ).proposal

    report = C.run(root=kb, now=NOW + timedelta(minutes=1))

    assert report.failed == 0
    assert report.merged == 2
    assert report.processed == 2
    assert report.lock_reclaimed is False
    assert not report.warnings

    # 笔记落正式区，正文来自提案（不改写）
    decisions = _notes(kb, "decisions")
    pitfalls = _notes(kb, "pitfalls")
    assert len(decisions) == 1
    assert len(pitfalls) == 1
    note_text = decisions[0].read_text(encoding="utf-8")
    assert "type: decision" in note_text
    assert "status: merged" in note_text
    assert f"proposal: {json.dumps(decision.path, ensure_ascii=False)}" in note_text
    assert "部署脚本与健康检查都按 8080 写死" in note_text

    # 提案状态走到 merged，并指回笔记
    stored = {proposal.filename: proposal for proposal in I.list_proposals(root=kb)}
    assert stored[decision.filename].status == I.STATUS_MERGED
    assert stored[decision.filename].merged_into == f"decisions/{decisions[0].name}"
    assert stored[pitfall.filename].status == I.STATUS_MERGED

    # 入口挂上链（小节 + 两条链接），且没有复制全文
    project_md = (kb / "PROJECT.md").read_text(encoding="utf-8")
    assert C.INDEX_SECTION in project_md
    assert f"decisions/{decisions[0].name}" in project_md
    assert f"pitfalls/{pitfalls[0].name}" in project_md
    assert "## 背景" not in project_md


def test_second_run_is_idempotent(kb):
    _submit(kb)
    first = C.run(root=kb, now=NOW)
    second = C.run(root=kb, now=NOW + timedelta(minutes=5))
    assert first.merged == 1
    assert second.processed == 0 and second.merged == 0
    assert len(_notes(kb, "decisions")) == 1


def test_suggested_target_is_honoured_inside_knowledge_dirs(kb):
    _submit(kb, suggested_target="issues/2026-pg-port.md")
    report = C.run(root=kb, now=NOW)
    assert report.merged == 1
    assert [path.name for path in _notes(kb, "issues")] == ["2026-pg-port.md"]


def test_suggested_target_outside_note_dirs_falls_back(kb):
    _submit(kb, suggested_target="glossary.md")
    C.run(root=kb, now=NOW)
    assert len(_notes(kb, "decisions")) == 1


# ── 2. 去重与裁决 ──────────────────────────────────────────────────

def test_duplicates_merge_into_one_note(kb):
    first = _submit(kb).proposal
    second = _submit(kb, dedupe=False, source="feishu:om_x2").proposal

    report = C.run(root=kb, now=NOW)

    assert report.merged == 1
    assert report.deduped == 1
    notes = _notes(kb, "decisions")
    assert len(notes) == 1
    target = f"decisions/{notes[0].name}"
    stored = {proposal.filename: proposal for proposal in I.list_proposals(root=kb)}
    assert stored[first.filename].merged_into == target
    assert stored[second.filename].merged_into == target
    assert stored[second.filename].status == I.STATUS_MERGED


def test_low_confidence_is_rejected_and_not_merged(kb):
    proposal = _submit(kb, confidence="low").proposal
    before = (kb / "PROJECT.md").read_text(encoding="utf-8")

    report = C.run(root=kb, now=NOW)

    assert report.rejected == 1
    assert report.merged == 0
    stored = I.load_proposal(root=kb, path=proposal.filename)
    assert stored.status == I.STATUS_REJECTED
    assert "低置信" in stored.reason
    assert _notes(kb, "decisions") == []
    assert (kb / "PROJECT.md").read_text(encoding="utf-8") == before


def test_fact_proposal_merges_into_facts_yaml(kb):
    _submit(
        kb,
        type="fact",
        what="服务 gw-x 的端口是 8080",
        why="事实表缺这条",
        fact={"section": "ports", "entry": {"port": 8080, "owner": "gw-x"}},
        confidence="high",
    )

    report = C.run(root=kb, now=NOW)

    assert report.merged == 1
    text = (kb / "facts.yaml").read_text(encoding="utf-8")
    assert "# 尾部注释：人工维护，合并后必须还在" in text
    parsed = yaml.safe_load(text)
    assert {"port": 8080, "owner": "gw-x"} in parsed["ports"]
    assert parsed["project"]["id"] == "prj-a"
    proposal = I.list_proposals(root=kb)[0]
    assert proposal.status == I.STATUS_MERGED
    assert proposal.merged_into == "facts.yaml"


def test_fact_without_payload_fails_without_touching_formal_area(kb):
    _submit(kb, type="fact", what="缺载荷的事实", why="演示失败路径")
    before_facts = (kb / "facts.yaml").read_text(encoding="utf-8")

    report = C.run(root=kb, now=NOW)

    assert report.failed == 1
    assert report.merged == 0
    assert (kb / "facts.yaml").read_text(encoding="utf-8") == before_facts
    assert I.list_proposals(root=kb)[0].status == I.STATUS_ACCEPTED


# ── 3. 无整理者：只进不出 ──────────────────────────────────────────

@pytest.fixture()
def project_kb(tmp_path, monkeypatch):
    home = tmp_path / "home"
    db_path = str(tmp_path / "flow-curator.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-a', '项目A', 'PA')")
        conn.commit()
    finally:
        conn.close()
    root = _seed_kb(home / "projects" / "prj-a" / "knowledge")
    project_store.set_kb("prj-a", repo_path=str(root))
    return root, home


def test_framework_default_has_no_curator():
    assert DEFAULT_CONFIG["curator"]["agent"] is None


def test_curator_agent_comes_from_config(project_kb):
    _, home = project_kb
    assert C.resolve_curator_agent("prj-a", base_dir=str(home)) is None
    (home / "shared.yaml").write_text("curator:\n  agent: kb-keeper\n", encoding="utf-8")
    assert C.resolve_curator_agent("prj-a", base_dir=str(home)) == "kb-keeper"


def test_project_role_wins_over_config(project_kb):
    _, home = project_kb
    (home / "shared.yaml").write_text("curator:\n  agent: kb-keeper\n", encoding="utf-8")
    project_store.set_role("prj-a", "kb-keeper-role", "curator", priority=1)
    assert C.resolve_curator_agent("prj-a", base_dir=str(home)) == "kb-keeper-role"


def test_run_without_curator_writes_nothing(project_kb):
    root, home = project_kb
    _submit(root)
    I.submit(
        type="pitfall",
        what="x",
        why="y",
        evidence=["om_x"],
        root=root,
        now=NOW,
    )

    report = C.run(project_id="prj-a", root=root, now=NOW, base_dir=str(home))

    assert report.skipped_reason == "no_curator"
    assert report.merged == 0
    assert report.warnings  # 明确说「只进不出」，不静默
    assert _notes(root, "decisions") == []
    assert I.pending_count(root=root) == 2
    assert (root / "PROJECT.md").read_text(encoding="utf-8") == PROJECT_MD


def test_no_curator_notice_only_when_backlog(project_kb):
    root, home = project_kb
    assert C.no_curator_notice("prj-a", root=root, base_dir=str(home), locale="zh") is None
    _submit(root)
    notice = C.no_curator_notice("prj-a", root=root, base_dir=str(home), locale="zh")
    assert notice and "1" in notice
    english = C.no_curator_notice("prj-a", root=root, base_dir=str(home), locale="en")
    assert english and "curator" in english.lower()


# ── 4. 失败回滚 ────────────────────────────────────────────────────

def test_index_append_failure_rolls_back_note_and_project_md(kb):
    root = kb
    # 入口先塞到接近硬上限（中日韩字符 ≈ 1 token）
    filler = "\n".join(
        f"第{index}行填充文本，用于把项目入口顶到硬上限附近，验证追加被拒绝时的回滚。" for index in range(60)
    )
    root.joinpath("PROJECT.md").write_text(
        PROJECT_MD + "\n## 长内容\n\n" + filler + "\n", encoding="utf-8"
    )
    from shepherd.knowledge.search import estimate_tokens

    text = PROJECT_MD + "\n## 长内容\n\n" + filler + "\n"
    # 精确顶到上限附近（追加一行索引必然越界）
    while estimate_tokens(text) < 1995:
        text += "补充一句，用于把入口顶到硬上限。\n"
    root.joinpath("PROJECT.md").write_text(text, encoding="utf-8")
    assert estimate_tokens((root / "PROJECT.md").read_text(encoding="utf-8")) >= 1995
    before = (root / "PROJECT.md").read_bytes()

    proposal = _submit(root, what="超限时提交的决定", why="验证回滚").proposal
    report = C.run(root=root, now=NOW)

    assert report.merged == 0
    assert report.failed == 1
    assert report.project_md_rolled_back is True
    assert any("硬上限" in warning for warning in report.warnings)
    assert (root / "PROJECT.md").read_bytes() == before  # 逐字复原
    assert _notes(root, "decisions") == []  # 笔记也删掉了
    assert I.load_proposal(root=root, path=proposal.filename).status == I.STATUS_ACCEPTED


# ── 5. 互斥锁 ──────────────────────────────────────────────────────

def test_second_run_is_blocked_by_lock(kb):
    _submit(kb)
    with C.locked(root=kb, now=NOW), pytest.raises(C.CuratorLocked):
        C.run(root=kb, now=NOW)
    # 锁释放后可以正常跑
    assert C.run(root=kb, now=NOW).merged == 1


def test_stale_lock_is_reclaimed(kb):
    _submit(kb)
    lock = kb / C.LOCK_NAME
    lock.write_text(json.dumps({"token": "dead", "pid": 1}), encoding="utf-8")
    old = (NOW - timedelta(seconds=C.LOCK_STALE_SECONDS + 60)).timestamp()
    os.utime(lock, (old, old))

    report = C.run(root=kb, now=NOW)

    assert report.lock_reclaimed is True
    assert report.merged == 1
    assert not lock.exists()


def test_lock_is_per_knowledge_base(tmp_path):
    first = _seed_kb(tmp_path / "kb-a")
    second = _seed_kb(tmp_path / "kb-b")
    # 两个知识库各自持锁互不影响
    with C.locked(root=first, now=NOW), C.locked(root=second, now=NOW):
        pass


# ── 6. 触发判据 ────────────────────────────────────────────────────

def test_triggers_follow_backlog_and_intervals(kb):
    for index in range(4):
        _submit(kb, what=f"决定 {index}", why=f"理由 {index}")

    recent = {"last_batch_at": NOW, "last_lint_at": NOW, "last_deep_at": NOW}
    assert C.due_triggers(root=kb, now=NOW, **recent) == []

    assert C.due_triggers(
        root=kb, now=NOW, last_batch_at=NOW - timedelta(minutes=11),
        last_lint_at=NOW, last_deep_at=NOW,
    ) == [C.TRIGGER_BATCH]

    _submit(kb, what="决定 4", why="理由 4")
    assert C.due_triggers(root=kb, now=NOW, **recent) == [C.TRIGGER_BATCH]
    assert C.due_triggers(
        root=kb, now=NOW, last_batch_at=NOW, last_lint_at=NOW - timedelta(hours=25),
        last_deep_at=NOW - timedelta(days=8), issue_closed=True,
    ) == [C.TRIGGER_BATCH, C.TRIGGER_LINT, C.TRIGGER_DEEP, C.TRIGGER_ISSUE_CLOSED]


# ── 7. 巡检与深检 ──────────────────────────────────────────────────

def test_lint_reports_bad_proposals_and_dangling_links(kb):
    _submit(kb)
    (kb / "inbox" / "随手笔记.md").write_text("# 没有前言\n", encoding="utf-8")
    (kb / "PROJECT.md").write_text(
        PROJECT_MD + "\n## 关键决策\n\n- [已删除的笔记](decisions/gone.md)\n", encoding="utf-8"
    )

    report = C.run_lint(root=kb)

    kinds = {issue.kind for issue in report.issues}
    assert "inbox_invalid" in kinds
    assert "dangling_link" in kinds
    assert report.checked == 1


def test_lint_ignores_link_examples_in_code_spans(kb):
    """脚手架模板里的写法示例不是死链（否则每个新库巡检第一天就假报警）。"""
    (kb / "PROJECT.md").write_text(
        PROJECT_MD
        + "\n## 关键决策\n\n（指向 `decisions/` 下的笔记："
        "`- [决策标题](decisions/2026-01-标题.md) — 一句话结论`。）\n\n"
        "```markdown\n- [示例](pitfalls/example.md)\n```\n",
        encoding="utf-8",
    )

    assert C.run_lint(root=kb).ok is True


def test_lint_reports_oversized_entry(kb):
    (kb / "PROJECT.md").write_text("# 大入口\n\n" + "嗯" * 2500, encoding="utf-8")
    kinds = {issue.kind for issue in C.run_lint(root=kb).issues}
    assert "project_md_too_large" in kinds


def test_lint_reports_invalid_facts(kb):
    (kb / "facts.yaml").write_text("project: [\n", encoding="utf-8")
    kinds = {issue.kind for issue in C.run_lint(root=kb).issues}
    assert "facts_invalid" in kinds


def test_deep_reports_orphan_notes(kb):
    _submit(kb)
    C.run(root=kb, now=NOW)
    (kb / "decisions" / "2026-manual.md").write_text(
        "---\ntype: decision\nstatus: merged\n---\n# 手工笔记\n", encoding="utf-8"
    )
    (kb / "pitfalls" / "2026-nofm.md").write_text("# 没有前言\n", encoding="utf-8")

    report = C.run_deep(root=kb)

    assert "decisions/2026-manual.md" in report.orphans
    kinds = {issue.kind for issue in report.issues}
    assert "note_missing_type" in kinds
    assert report.notes_checked == 3  # 决策 1 + 手工 1 + 踩坑 1
