"""C9 验收 · 收件箱提交（``knowledge/inbox.py``）.

设计依据 · Design: ``docs/design/project-kb-inbox-curator.md``
下游 · Downstream: ``knowledge/curator.py``（整理者消费状态机与指纹）

断言的四条验收:

  1. ⭐ **提交模板固定**：``what / why / evidence / scope / suggested_target /
     confidence`` 落到前置元数据，文件名 ``YYYYMMDD-HHMM-slug.md``；
  2. ⭐ **状态机**：``proposed → accepted → merged / rejected``，跳步与终态再迁都拒绝；
  3. ⭐ **重复提交合并**：内容指纹相同的提案不写第二个文件（``created=False``）；
  4. ⭐ **只写 inbox/**:提交不碰 ``decisions/`` / ``PROJECT.md`` / ``facts.yaml``，
     且建议目标不能越出知识库、不能指回收件箱。

边界：只用 ``tmp_path`` 造知识库与临时 ``flow.db``，不碰真实项目目录、不访问网络。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import project_store
from shepherd.knowledge import inbox as I

NOW = datetime(2026, 12, 5, 13, 40, tzinfo=datetime.now().astimezone().tzinfo)

PROJECT_MD = """# 项目知识库 · 示例

## 关键决策

## 索引

- 决策：`decisions/`
"""

FACTS_YAML = """project:
  id: "prj-a"
  name: "示例"
repos: []
services: []
ports: []
databases: []
"""


# ── fixtures ────────────────────────────────────────────────────────

def _seed_kb(root: Path) -> Path:
    """搭一个最小知识库（与 scaffold 的布局一致，但不跑 git）."""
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
        "evidence": ["话题 om_x1", "deploy.sh:12"],
        "scope": ["gateway"],
        "confidence": "high",
        "source": "feishu:om_x1",
        "root": kb,
        "now": NOW,
    }
    payload.update(kwargs)
    return I.submit(**payload)


# ── 1. 提交模板与命名 ──────────────────────────────────────────────

def test_submit_writes_template_file(kb):
    result = _submit(kb, suggested_target="decisions/20261205-gateway-port.md")

    assert result.created is True
    assert result.duplicate_of == ""
    proposal = result.proposal
    assert proposal.path.startswith("inbox/")
    assert I.FILENAME_RE.match(proposal.filename) is not None
    assert proposal.filename.startswith("20261205-1340-")
    assert proposal.status == I.STATUS_PROPOSED
    assert proposal.type == "decision"
    assert proposal.confidence == "high"
    assert proposal.evidence == ("话题 om_x1", "deploy.sh:12")
    assert proposal.scope == ("gateway",)
    assert proposal.suggested_target == "decisions/20261205-gateway-port.md"
    assert proposal.source == "feishu:om_x1"
    assert proposal.created_at == NOW.isoformat(timespec="seconds")
    assert len(proposal.fingerprint) == I.FINGERPRINT_LEN

    text = (kb / proposal.path).read_text(encoding="utf-8")
    for field in ("what:", "why:", "evidence:", "scope:", "suggested_target:", "confidence:"):
        assert field in text
    assert "## 背景" in text and "## 证据" in text
    # 只写 inbox/：正式区一个字节都没动
    assert (kb / "PROJECT.md").read_text(encoding="utf-8") == PROJECT_MD
    assert (kb / "facts.yaml").read_text(encoding="utf-8") == FACTS_YAML
    assert sorted(path.name for path in (kb / "decisions").iterdir()) == [".gitkeep"]


def test_filename_collision_gets_suffix(kb):
    first = _submit(kb, slug="port")
    second = _submit(kb, slug="port", what="另一个决定", why="另一条理由")
    assert first.proposal.filename == "20261205-1340-port.md"
    assert second.proposal.filename == "20261205-1340-port-2.md"
    assert I.pending_count(root=kb) == 2


def test_non_ascii_title_falls_back_to_type_slug(kb):
    result = _submit(kb, what="入口网关端口固定 8080", why="部署脚本写死 8080")
    assert I.FILENAME_RE.match(result.proposal.filename)
    assert result.proposal.filename.endswith(".md")
    # 文件名只用 ASCII（跨平台编辑器 / 终端不吃宽度与排序的亏）
    assert all(ord(char) < 128 for char in result.proposal.filename)


# ── 2. 重复提交 ────────────────────────────────────────────────────

def test_duplicate_submit_returns_existing(kb):
    first = _submit(kb)
    second = _submit(kb, evidence=["deploy.sh:12", "话题 om_x1"])  # 证据顺序不同

    assert second.created is False
    assert second.duplicate_of == first.proposal.path
    assert second.proposal.path == first.proposal.path
    assert I.pending_count(root=kb) == 1


def test_dedupe_false_records_second_occurrence(kb):
    first = _submit(kb)
    second = _submit(kb, dedupe=False, source="feishu:om_x2")
    assert second.created is True
    assert second.proposal.fingerprint == first.proposal.fingerprint
    assert I.pending_count(root=kb) == 2


def test_fingerprint_ignores_source_and_scope(kb):
    first = _submit(kb)
    second = _submit(kb, scope=["other"], source="feishu:om_y", dedupe=False)
    assert first.proposal.fingerprint == second.proposal.fingerprint


# ── 3. 校验 ────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "overrides",
    [
        {"type": "note"},
        {"what": "  "},
        {"why": ""},
        {"confidence": "extreme"},
        {"suggested_target": "../../etc/passwd"},
        {"suggested_target": "/etc/passwd"},
        {"suggested_target": "inbox/another.md"},
        {"evidence": 42},
        {"fact": "not-a-mapping"},
    ],
)
def test_invalid_submission_writes_nothing(kb, overrides):
    with pytest.raises(I.InvalidProposal):
        _submit(kb, **overrides)
    assert [path.name for path in (kb / "inbox").iterdir()] == ["README.md"]


# ── 4. 状态机 ──────────────────────────────────────────────────────

def test_status_machine_happy_path(kb):
    proposal = _submit(kb).proposal
    accepted = I.set_status(I.STATUS_ACCEPTED, root=kb, path=proposal.filename)
    assert accepted.status == I.STATUS_ACCEPTED
    merged = I.set_status(
        I.STATUS_MERGED, root=kb, path=proposal.filename, merged_into="decisions/x.md"
    )
    assert merged.status == I.STATUS_MERGED
    assert merged.merged_into == "decisions/x.md"
    assert merged.body.strip() == proposal.body.strip()  # 正文原样保留


def test_skip_accepted_is_rejected(kb):
    proposal = _submit(kb).proposal
    with pytest.raises(I.InvalidTransition):
        I.set_status(I.STATUS_MERGED, root=kb, path=proposal.filename, merged_into="decisions/x.md")


def test_merged_requires_target(kb):
    proposal = _submit(kb).proposal
    I.set_status(I.STATUS_ACCEPTED, root=kb, path=proposal.filename)
    with pytest.raises(I.InvalidProposal):
        I.set_status(I.STATUS_MERGED, root=kb, path=proposal.filename)


def test_terminal_state_rejects_further_moves(kb):
    proposal = _submit(kb).proposal
    I.set_status(I.STATUS_ACCEPTED, root=kb, path=proposal.filename)
    I.set_status(I.STATUS_MERGED, root=kb, path=proposal.filename, merged_into="decisions/x.md")
    with pytest.raises(I.InvalidTransition):
        I.set_status(I.STATUS_REJECTED, root=kb, path=proposal.filename, reason="too late")


def test_low_confidence_rejection_records_reason(kb):
    proposal = _submit(kb, confidence="low").proposal
    rejected = I.set_status(
        I.STATUS_REJECTED, root=kb, path=proposal.filename, reason="证据不足"
    )
    assert rejected.status == I.STATUS_REJECTED
    assert rejected.reason == "证据不足"


# ── 5. 扫描与目录边界 ──────────────────────────────────────────────

def test_scan_reports_invalid_files_without_raising(kb):
    _submit(kb)
    (kb / "inbox" / "随便写的.md").write_text("# 没有前置元数据\n", encoding="utf-8")
    (kb / "inbox" / "20261205-1345-broken.md").write_text("---\nwhat: [\n---\n", encoding="utf-8")

    scan = I.scan_inbox(root=kb)
    assert len(scan.proposals) == 1
    assert {item["path"] for item in scan.invalid} == {
        "inbox/随便写的.md",
        "inbox/20261205-1345-broken.md",
    }
    assert [proposal.status for proposal in I.list_proposals(root=kb)] == [I.STATUS_PROPOSED]
    assert I.list_proposals(root=kb, status=I.STATUS_MERGED) == []


def test_submit_never_writes_outside_inbox(kb):
    before = {
        path.relative_to(kb).as_posix(): path.read_bytes()
        for path in kb.rglob("*")
        if path.is_file()
    }
    proposal = _submit(kb).proposal
    after = {
        path.relative_to(kb).as_posix(): path.read_bytes()
        for path in kb.rglob("*")
        if path.is_file()
    }
    changed = {key for key in after if key in before and after[key] != before[key]}
    added = set(after) - set(before)
    assert changed == set()
    assert added == {proposal.path}


def test_missing_inbox_directory_is_an_error(tmp_path):
    bare = tmp_path / "bare"
    bare.mkdir()
    with pytest.raises(I.InboxError):
        _submit(bare)


# ── 6. 按 project_id 定位 ──────────────────────────────────────────

@pytest.fixture()
def project_kb(tmp_path, monkeypatch):
    home = tmp_path / "home"
    db_path = str(tmp_path / "flow-inbox.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO projects (id, name, project_key) VALUES ('prj-a', '项目A', 'PA')"
        )
        conn.commit()
    finally:
        conn.close()

    root = _seed_kb(home / "projects" / "prj-a" / "knowledge")
    project_store.set_kb("prj-a", repo_path=str(root))
    return root


def test_submit_resolves_kb_by_project_id(project_kb):
    result = I.submit(
        type="pitfall",
        what="GBK terminal garbles deploy log",
        why="乱码掩盖真实报错",
        project_id="prj-a",
        now=NOW,
    )
    assert result.created is True
    assert (project_kb / result.proposal.path).is_file()
    assert I.pending_count(project_id="prj-a") == 1


def test_submit_without_kb_reference_raises():
    with pytest.raises(I.InboxError):
        I.submit(type="decision", what="x", why="y")
