"""C7 验收 · 项目知识库脚手架（``knowledge/scaffold.py``）.

设计依据 · Design: ``docs/design/project-kb-scaffold.md``
上游 · Upstream: ``flow/project_store.py``（``project_kb`` 绑定）

本文件断言的四条验收：

  1. ⭐ 幂等创建：目录 + 独立 git 仓库 + 脚手架齐全，``git status`` 干净；
     重复调用不覆盖已有内容、不产生新 commit。
  2. ⭐ 父仓库不跟踪 ``knowledge/``（``.gitignore`` 追加一行，重复调用只一行）。
  3. ⭐ 失败回滚：本次创建的目录 / 文件 / ``.gitignore`` 改动全部撤回；
     调用前就存在的内容一个不动。
  4. ⭐ 未确认不创建（``confirmed=False`` ⇒ 零副作用）；未建库时给回执提示。

边界：只用 ``tmp_path`` + 临时 ``flow.db``，不碰真实项目目录、不碰生产库、
不访问网络（git 全在本地临时仓库里跑）。
"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import project_store
from shepherd.knowledge import scaffold as S

# 期望的脚手架文件（相对知识库根）；目录由 ``.gitkeep`` 体现
EXPECTED_FILES = {
    "PROJECT.md",
    "facts.yaml",
    "glossary.md",
    "views/README.md",
    "inbox/README.md",
    "templates/decision.md",
    "templates/pitfall.md",
    "templates/issue-note.md",
    ".gitignore",
    "decisions/.gitkeep",
    "pitfalls/.gitkeep",
    "issues/.gitkeep",
}


# ── fixtures ────────────────────────────────────────────────────────

@pytest.fixture()
def home(tmp_path):
    """临时 ``SHEPHERD_HOME``（知识库落在 ``<home>/projects/<id>/knowledge``）."""
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture()
def parent_repo(home):
    """把 ``home`` 变成父仓库（带一行既有 ``.gitignore``，父仓库跟踪 ``project.yaml``）."""
    subprocess.run(["git", "init", "-q", "-b", "main", str(home)], check=True)
    (home / ".gitignore").write_text("*.db\n", encoding="utf-8")
    return home


@pytest.fixture()
def project(tmp_path, monkeypatch):
    """临时 ``flow.db`` + 一个项目（真实 ``ensure_schema()`` 建表）."""
    path = str(tmp_path / "flow-kb.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()

    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO projects (id, name, project_key) VALUES ('prj-a', '项目A', 'PA')"
        )
        conn.commit()
    finally:
        conn.close()
    return "prj-a"


def _git(target: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(target), capture_output=True, text=True, check=True
    ).stdout


# ── 1. 创建 ─────────────────────────────────────────────────────────

def test_scaffold_creates_isolated_repo_and_binds(project, home, parent_repo):
    result = S.scaffold_project_kb(project, confirmed=True, home=home)

    target = S.project_knowledge_dir(project, home=home)
    assert result.repo_path == str(target)
    assert result.created_dir is True
    assert result.git_initialized is True
    assert result.committed is True
    assert set(result.created_files) == EXPECTED_FILES

    # 目录与脚手架文件都在
    assert (target / ".git").is_dir()
    for relative in EXPECTED_FILES:
        assert (target / relative).is_file(), relative
    assert (target / "PROJECT.md").read_text(encoding="utf-8").count(project) >= 1
    assert "2000 token" in (target / "PROJECT.md").read_text(encoding="utf-8")

    # 独立仓库：有且只有一个 commit，工作区干净
    assert len(_git(target, "rev-list", "--count", "HEAD").split()) == 1
    assert _git(target, "log", "-1", "--format=%s").startswith("chore(kb)")
    assert _git(target, "status", "--porcelain") == ""

    # 绑定落库（repo_path 绝对路径 / vault 默认项目 id）
    kb = project_store.get_kb(project)
    assert kb is not None
    assert kb.repo_path == str(target)
    assert Path(kb.repo_path).is_absolute()
    assert kb.vault_name == project
    assert kb.git_remote == ""
    assert kb.status == "active"
    assert result.vault_name == kb.vault_name


def test_scaffold_keeps_explicit_remote_and_vault(project, home):
    result = S.scaffold_project_kb(
        project,
        confirmed=True,
        home=home,
        git_remote="git@example.com:team/kb.git",
        vault_name="Team KB",
    )
    kb = project_store.get_kb(project)
    assert kb is not None
    assert kb.git_remote == "git@example.com:team/kb.git"
    assert kb.vault_name == "Team KB"
    assert result.git_remote == kb.git_remote
    # 只登记，不推
    assert not (Path(result.repo_path) / ".git" / "refs" / "remotes").exists()


# ── 2. 幂等 ─────────────────────────────────────────────────────────

def test_scaffold_second_call_changes_nothing_and_preserves_edits(project, home):
    S.scaffold_project_kb(project, confirmed=True, home=home)
    target = S.project_knowledge_dir(project, home=home)

    edited = (target / "PROJECT.md").read_text(encoding="utf-8") + "\n## 人工新增\n\n保留我。\n"
    (target / "PROJECT.md").write_text(edited, encoding="utf-8")
    (target / "decisions" / "2026-01-01-keep.md").write_text("决策内容\n", encoding="utf-8")
    rev_before = _git(target, "rev-parse", "HEAD").strip()

    result = S.scaffold_project_kb(project, confirmed=True, home=home)

    assert result.created_dir is False
    assert result.created_files == ()
    assert result.git_initialized is False
    assert result.committed is False
    assert (target / "PROJECT.md").read_text(encoding="utf-8") == edited
    assert (target / "decisions" / "2026-01-01-keep.md").read_text(encoding="utf-8") == "决策内容\n"
    # 没有新 commit（幂等 ≠ 再写一遍）
    assert _git(target, "rev-parse", "HEAD").strip() == rev_before
    # 绑定不被清空 / 不改写
    kb = project_store.get_kb(project)
    assert kb is not None and kb.repo_path == str(target)


def test_parent_gitignore_line_appended_once(project, home, parent_repo):
    S.scaffold_project_kb(project, confirmed=True, home=home)
    S.scaffold_project_kb(project, confirmed=True, home=home)

    gitignore = (parent_repo / ".gitignore").read_text(encoding="utf-8")
    rows = [row for row in gitignore.splitlines() if row.strip() == "projects/*/knowledge/"]
    assert len(rows) == 1
    # 既有内容不丢
    assert "*.db" in gitignore


def test_parent_repo_does_not_track_knowledge(project, home, parent_repo):
    S.scaffold_project_kb(project, confirmed=True, home=home)

    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=str(parent_repo),
        capture_output=True, text=True, check=True,
    ).stdout
    assert "knowledge" not in status
    # 用 git 自己确认忽略生效（--ignored 才列得出来 = 被忽略）
    ignored = subprocess.run(
        ["git", "status", "--porcelain", "--ignored"], cwd=str(parent_repo),
        capture_output=True, text=True, check=True,
    ).stdout
    assert "projects/" in ignored


# ── 3. 确认门与校验 ─────────────────────────────────────────────────

def test_unconfirmed_has_zero_side_effects(project, home, parent_repo):
    with pytest.raises(S.KbConfirmationRequired):
        S.scaffold_project_kb(project, home=home)

    assert not S.projects_root(home=home).exists()
    assert project_store.get_kb(project) is None


def test_unknown_project_fails_before_creating_anything(home):
    flow_db.ensure_schema()
    with pytest.raises(S.ScaffoldError):
        S.scaffold_project_kb("no-such-project", confirmed=True, home=home)
    assert not S.projects_root(home=home).exists()


@pytest.mark.parametrize("bad_id", ["", "..", "../evil", "a/b", "a\\b"])
def test_invalid_project_id_rejected(bad_id, project, home):
    with pytest.raises(S.ScaffoldError):
        S.scaffold_project_kb(bad_id, confirmed=True, home=home)
    assert not S.projects_root(home=home).exists()


def test_refuses_creating_inside_code_repo(project):
    from shepherd import paths

    framework_root = Path(paths.get_framework_root())
    leak = framework_root / "projects"
    existed = leak.exists()
    with pytest.raises(S.ScaffoldError):
        S.scaffold_project_kb(project, confirmed=True, home=framework_root)
    assert leak.exists() is existed


def test_refuses_rebinding_when_already_bound_elsewhere(project, home, tmp_path):
    other = tmp_path / "other-kb"
    other.mkdir()
    project_store.set_kb(project, repo_path=str(other))

    with pytest.raises(S.ScaffoldError):
        S.scaffold_project_kb(project, confirmed=True, home=home)
    assert not S.projects_root(home=home).exists()
    kb = project_store.get_kb(project)
    assert kb is not None and kb.repo_path == str(other)


# ── 4. 回滚 ─────────────────────────────────────────────────────────

def test_failure_rolls_back_files_dirs_git_and_gitignore(project, home, parent_repo, monkeypatch):
    real_write = S._write_new_file
    calls = {"n": 0}

    def fail_third(path, content, created):
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError("disk full (simulated)")
        return real_write(path, content, created)

    monkeypatch.setattr(S, "_write_new_file", fail_third)

    with pytest.raises(OSError):
        S.scaffold_project_kb(project, confirmed=True, home=home)

    target = S.project_knowledge_dir(project, home=home)
    assert not target.exists()
    # 本次新建的项目目录 / projects 根也一并撤回
    assert not S.projects_root(home=home).exists()
    # 父仓库 .gitignore 恢复原样
    assert (parent_repo / ".gitignore").read_text(encoding="utf-8") == "*.db\n"
    # 没有留下绑定
    assert project_store.get_kb(project) is None


def test_failure_during_binding_rolls_back(project, home, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("binding failed (simulated)")

    monkeypatch.setattr(S.project_store, "set_kb", boom)

    with pytest.raises(RuntimeError):
        S.scaffold_project_kb(project, confirmed=True, home=home)

    assert not S.project_knowledge_dir(project, home=home).exists()
    assert not S.projects_root(home=home).exists()


def test_rollback_keeps_preexisting_content(project, home, monkeypatch):
    """调用前就存在的内容一个不动：只撤本次创建的文件 / 目录."""
    target = S.project_knowledge_dir(project, home=home)
    target.mkdir(parents=True)
    keep = target / "notes.md"
    keep.write_text("我原来就在这儿\n", encoding="utf-8")

    real_write = S._write_new_file
    calls = {"n": 0}

    def fail_second(path, content, created):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full (simulated)")
        return real_write(path, content, created)

    monkeypatch.setattr(S, "_write_new_file", fail_second)

    with pytest.raises(OSError):
        S.scaffold_project_kb(project, confirmed=True, home=home)

    assert keep.read_text(encoding="utf-8") == "我原来就在这儿\n"
    assert not (target / "PROJECT.md").exists()


# ── 5. 回执提示 ─────────────────────────────────────────────────────

def test_missing_notice_prompts_until_repo_exists(project, home):
    notice = S.missing_kb_notice(project, locale="zh")
    assert notice is not None and "创建" in notice

    # 只登记了元数据（repo_path 为空，尚未落盘）也算「未建好」
    project_store.set_kb(project)
    assert S.missing_kb_notice(project, locale="zh") is not None

    S.scaffold_project_kb(project, confirmed=True, home=home)
    assert S.missing_kb_notice(project, locale="zh") is None


def test_missing_notice_english_copy(project):
    notice = S.missing_kb_notice(project, locale="en")
    assert notice is not None
    assert "knowledge base" in notice
    assert "创建" not in notice
