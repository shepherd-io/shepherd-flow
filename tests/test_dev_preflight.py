"""Contract tests for scripts/dev-preflight.sh.

The script is the vendor-neutral gate every agent hook and CI calls. These
tests pin the public-record rules: Conventional Commits, no internal ids,
public issue references for `feat`, and the staged redline scan.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PREFLIGHT = REPO_ROOT / "scripts" / "dev-preflight.sh"

# Split so the fixtures themselves are not redline hits: the scanner matches
# contiguous internal ids / secret shapes in repository files.
INTERNAL_ID = "t_" + "da333394"
FAKE_SECRET = "sk-" + "abcdefghijklmnopqrstuvwxyz123456"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    )


def _preflight(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(PREFLIGHT), *args, "--root", str(repo)],
        text=True,
        capture_output=True,
    )


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.com")
    (repo / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
    (repo / "CONTRIBUTING.md").write_text("# Contributing\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "README.md").write_text("# Docs\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "chore: init")
    return repo


def _write_message(repo: Path, text: str) -> Path:
    path = repo / "message.txt"
    path.write_text(text, encoding="utf-8")
    return path


def test_start_reports_read_order(checkout: Path) -> None:
    result = _preflight(checkout, "start")
    assert result.returncode == 0, result.stderr
    assert "AGENTS.md" in result.stdout
    assert "CONTRIBUTING.md" in result.stdout


def test_start_fails_without_agents_md(checkout: Path) -> None:
    (checkout / "AGENTS.md").unlink()
    result = _preflight(checkout, "start")
    assert result.returncode == 1
    assert "AGENTS.md" in result.stderr


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("feat(gateway): add topic sync\n\nRefs #12\n", 0),
        ("feat(gateway): add topic sync\n", 1),
        ("fix(gateway): drop duplicate rows\n", 0),
        (f"fix(gateway): handle {INTERNAL_ID} rows\n", 1),
        ("docs: fix a typo\n", 0),
        ("update stuff\n", 1),
        ("feat: " + "x" * 120 + "\n\nRefs #12\n", 1),
        ("fix(gateway): drop duplicates\n\n" + "x" * 73 + " y\n", 1),
        ("fix(gateway): drop duplicates\n\nhttps://example.com/" + "a" * 80 + "\n", 0),
        ('Merge branch "main"\n', 0),
        ('Revert "feat: x"\n\nThis reverts commit abc.\n', 0),
    ],
)
def test_check_message(checkout: Path, message: str, expected: int) -> None:
    msg = _write_message(checkout, message)
    result = _preflight(checkout, "check-message", "--message", str(msg))
    assert result.returncode == expected, result.stderr


def test_commit_blocks_staged_secret(checkout: Path) -> None:
    (checkout / "creds.txt").write_text(FAKE_SECRET + "\n", encoding="utf-8")
    _git(checkout, "add", "creds.txt")
    result = _preflight(checkout, "commit")
    assert result.returncode == 1
    assert "sk-" in result.stdout or "sk-" in result.stderr


def test_commit_passes_clean_staged_change(checkout: Path) -> None:
    (checkout / "AGENTS.md").write_text("# AGENTS\n\nMore guidance.\n", encoding="utf-8")
    _git(checkout, "add", "AGENTS.md")
    result = _preflight(checkout, "commit")
    assert result.returncode == 0, result.stderr


def test_push_passes_with_public_issue(checkout: Path) -> None:
    base = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    (checkout / "feature.txt").write_text("x\n", encoding="utf-8")
    _git(checkout, "add", "feature.txt")
    _git(checkout, "commit", "-qm", "feat(gateway): add topic sync", "-m", "Refs #12")

    result = _preflight(checkout, "push", "--base", base)
    assert result.returncode == 0, result.stderr


def test_push_blocks_internal_identifier(checkout: Path) -> None:
    base = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    (checkout / "feature.txt").write_text("x\n", encoding="utf-8")
    _git(checkout, "add", "feature.txt")
    _git(checkout, "commit", "-qm", f"fix(gateway): handle {INTERNAL_ID} rows")

    result = _preflight(checkout, "push", "--base", base)
    assert result.returncode == 1
    assert "internal identifier" in result.stderr


def test_push_with_empty_range_is_not_a_pass(checkout: Path) -> None:
    head = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    result = _preflight(checkout, "push", "--base", head)
    assert result.returncode == 2


def test_linked_worktree_inherits_the_private_lexicon(checkout: Path) -> None:
    """A worktree lacks gitignored files; preflight must find the main one."""
    scripts = checkout / "scripts"
    scripts.mkdir()
    for name in ("dev-preflight.sh", "prepush-redline-check.sh"):
        shutil.copy(REPO_ROOT / "scripts" / name, scripts / name)
    _git(checkout, "add", "scripts")
    _git(checkout, "commit", "-qm", "chore: add the gate scripts")
    # The lexicon is local-only and gitignored: main checkout has it, the
    # linked worktree does not.
    (scripts / "redline-private.patterns").write_text("internal-name\n", encoding="utf-8")

    worktree = checkout.parent / "linked-wt"
    _git(checkout, "worktree", "add", "-q", str(worktree), "-b", "linked")

    result = subprocess.run(
        [
            "bash",
            str(worktree / "scripts" / "dev-preflight.sh"),
            "start",
            "--root",
            str(worktree),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert "inherited from" in result.stdout
    assert "private redline layer: configured" in result.stdout


# ── pre-push hook in a linked worktree ─────────────────────────────────────
# The hook runs the worktree's copy of prepush-redline-check.sh. A linked
# worktree has no gitignored files, so without inheriting the main checkout's
# private lexicon the gate would silently fall back to the generic layer and
# let a private-term commit through (exit 0).

PRIVATE_TERM = "internal-lexicon-hit-1234"
PRIVATE_PATTERN_LINE = "private-lexicon internal-lexicon-hit-[0-9]{4,}\n"


def _install_push_gate(checkout: Path) -> None:
    scripts = checkout / "scripts"
    scripts.mkdir(exist_ok=True)
    for name in ("dev-preflight.sh", "prepush-redline-check.sh"):
        shutil.copy(REPO_ROOT / "scripts" / name, scripts / name)
    hooks = checkout / ".githooks"
    hooks.mkdir(exist_ok=True)
    shutil.copy(REPO_ROOT / ".githooks" / "pre-push", hooks / "pre-push")
    _git(checkout, "add", "scripts", ".githooks")
    _git(checkout, "commit", "-qm", "chore: add the push gate")


def _run_pre_push_hook(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(repo / ".githooks" / "pre-push")],
        cwd=repo,
        text=True,
        capture_output=True,
    )


def test_pre_push_hook_inherits_private_lexicon_in_linked_worktree(
    checkout: Path,
) -> None:
    """Worktree pre-push must inherit the main checkout's private lexicon."""
    _install_push_gate(checkout)
    (checkout / "scripts" / "redline-private.patterns").write_text(
        PRIVATE_PATTERN_LINE, encoding="utf-8"
    )
    base = _git(checkout, "rev-parse", "HEAD").stdout.strip()

    worktree = checkout.parent / "linked-wt"
    _git(checkout, "worktree", "add", "-q", str(worktree), "-b", "linked")
    _git(checkout, "update-ref", "refs/remotes/origin/main", base)

    (worktree / "notes.txt").write_text(PRIVATE_TERM + "\n", encoding="utf-8")
    _git(worktree, "add", "notes.txt")
    _git(worktree, "commit", "-qm", "fix(gateway): drop legacy row")

    assert not (worktree / "scripts" / "redline-private.patterns").exists()
    result = _run_pre_push_hook(worktree)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "private-lexicon" in result.stdout
    assert "命中" in result.stdout
    assert str(checkout / "scripts" / "redline-private.patterns") in result.stdout


def test_pre_push_hook_generic_only_without_private_lexicon(
    checkout: Path,
) -> None:
    """A plain clone with no private lexicon anywhere still passes clean commits."""
    _install_push_gate(checkout)
    base = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    _git(checkout, "update-ref", "refs/remotes/origin/main", base)

    (checkout / "notes.txt").write_text(PRIVATE_TERM + "\n", encoding="utf-8")
    _git(checkout, "add", "notes.txt")
    _git(checkout, "commit", "-qm", "fix(gateway): drop legacy row")

    result = _run_pre_push_hook(checkout)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "未加载私有词表" in result.stdout
    assert "扫描行数: 0" not in result.stdout
