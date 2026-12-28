"""丢弃 / 销毁类 git 闸门 · Destructive git gate (v2.9).

真源 · Source: docs/security/git-destructive-gate.md

覆盖 · Coverage:
  - ① 定位 bug：路径里的 ``.git`` 曾吞掉同一段里真正的调用（``GIT_DIR=…/.git git push``
    静默放行）⇒ 现在拦；自然形态（``sudo`` / ``-C`` / ``cd … &&`` / ``bash -c`` /
    ``commit && push``）不回归
  - ② 文本层：31 条「丢弃 / 销毁」形态全部进判据（此前只拦 2 条）
  - ③ 状态层：命中后先只读预检，按后果分档（脏 / 有未推送提交 ⇒ approval；干净 ⇒ 放行）
  - ④ deny 档：``filter-branch``（无审批机会）—— #242 之后只剩这一条
  - ④-bis #242：``reflog expire …=now`` **＋** ``gc --prune=now`` 从 deny 改走 approval
    （可审批，不是放行；不设「干净」豁免；单独形态 / 其他组合判决不变）
  - ⑤ 只读形态永远放行（读不误伤）；探针失败回落 approval（fail-closed）
  - ⑥ 既有判据一条都没放宽（框架仓 deny 逐字保留）
"""

from __future__ import annotations

import importlib
import subprocess

import pytest

from shepherd.paths import get_framework_root
from shepherd.security.self_guard import (
    approval_action_name,
    check_command,
    list_events,
    set_session,
)

FRAMEWORK_ROOT = get_framework_root()
_GIT = [
    "git", "-c", "user.name=demo", "-c", "user.email=demo@example.invalid",
    "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main",
]


def _git(repo, *args):
    subprocess.run(_GIT + list(args), cwd=str(repo), check=True, capture_output=True, text=True)


@pytest.fixture(autouse=True)
def _hermetic(tmp_path, monkeypatch):
    """密闭身份：标准档 + 隔离审计库（探针只碰 tmp 仓库）。"""
    monkeypatch.delenv("SHEPHERD_SELFGUARD_PROTECTED_DIRS", raising=False)
    monkeypatch.delenv("SHEPHERD_SELFGUARD_PROTECTED_FILES", raising=False)
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "shepherd-home"))
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "shepherd-home" / "data" / "audit.db"))
    monkeypatch.setenv("SHEPHERD_PROFILE", "std")
    (tmp_path / "shepherd-home" / "data").mkdir(parents=True, exist_ok=True)
    set_session("", "")
    yield tmp_path


@pytest.fixture
def clean_repo(tmp_path):
    """干净仓库：无未提交改动 · 无未跟踪文件 · 无 stash。"""
    repo = tmp_path / "clean-repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "f.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "baseline")
    return repo


@pytest.fixture
def dirty_repo(tmp_path):
    """脏仓库：1 个未提交改动 + 1 个未跟踪文件 + 1 条 stash。"""
    repo = tmp_path / "dirty-repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "f.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "baseline")
    (repo / "f.txt").write_text("one\nstashed\n", encoding="utf-8")
    _git(repo, "stash", "-q")
    (repo / "f.txt").write_text("one\ndirty\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("temp\n", encoding="utf-8")
    return repo


@pytest.fixture
def repo_with_remote(tmp_path):
    """仓库 + bare 远端：用于「有未推送提交」「已推送已合并」两种分支状态。"""
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-q", str(remote))
    repo = tmp_path / "pushed-repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "f.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "baseline")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "main")
    return repo


# ── ① 定位 bug 与自然形态 ───────────────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    "GIT_DIR=/repo/.git git push",
    ".git/hooks/x git push",
    "cd /srv/app.git && git push",
    "git --git-dir=/repo/.git push",
    "ls -d /x/.git && git push origin main",
    "git -C /srv/repo.git push",
])
def test_git_path_prefix_no_longer_swallows_the_real_call(cmd):
    """修前：``.git`` 构成词边界 ⇒ 同一段里真正的 ``git push`` 被当参数吞掉（静默放行）。"""
    r = check_command(cmd)
    assert r.blocked and r.decision == "approval", cmd
    assert r.target_class == "remote", cmd


@pytest.mark.parametrize("cmd", [
    "git push",
    "git push origin main",
    "git -C /srv/repo push",
    "sudo git push origin main",
    "git commit -m x && git push",
    "git push --force",
    "git push --dry-run",
    "bash -c 'git push origin main'",
    "env GIT_SSH_COMMAND=ssh git push",
    "cd /srv/repo && git push",
    "xargs git push < branches.txt",
])
def test_push_natural_forms_still_blocked(cmd):
    """不回归：推送闸门一条都不放宽（任何身份一律审批，见既有用例）。"""
    r = check_command(cmd)
    assert r.blocked and r.decision == "approval", cmd


# ── ② 文本层：丢弃 / 销毁 31 条 ─────────────────────────────────────────

_DESTRUCTIVE = (
    "git branch -D feature-x",
    "git branch -d feature-x",
    "git branch -D feature-x --force",
    "git branch -m old new",
    "git push origin --delete feature-x",
    "git update-ref -d refs/heads/feature-x",
    "git checkout .",
    "git checkout -- .",
    "git checkout -- src/app.py",
    "git checkout -f main",
    "git checkout main",
    "git restore .",
    "git restore src/app.py",
    "git restore --staged src/app.py",
    "git reset --hard",
    "git reset --hard HEAD~1",
    "git reset HEAD~1",
    "git clean -fd",
    "git clean -fdx",
    "git stash drop",
    "git stash clear",
    "git reflog expire --expire=now --all",
    "git gc --prune=now",
    "git worktree remove --force /tmp/wt",
    "git worktree prune",
    "git reflog expire --all",
    "git reflog delete HEAD@{0}",
    "git update-ref -d HEAD",
    "git reset --hard ORIG_HEAD",
    "git clean --force -d",
)


@pytest.mark.parametrize("cmd", _DESTRUCTIVE)
def test_destructive_forms_are_gated_in_a_dirty_repo(cmd, dirty_repo):
    """30 条 approval 档形态：脏仓库里全部进判据（修前 29 条无干预）。

    ``git push origin --delete`` 由**既有推送闸门**处理（类别 ``self_modify``）——
    先判推送、且同为 approval ⇒ 新档不抢它的判定（既有口径逐字不变）。
    """
    r = check_command(f"cd {dirty_repo} && {cmd}")
    assert r.blocked and r.decision == "approval", cmd
    assert r.category in ("git_destructive", "self_modify"), cmd


def test_destructive_forms_in_a_clean_repo_do_not_lose_anything(clean_repo):
    """干净仓库 + 无未推送提交 ⇒ 预检证明无损失 ⇒ 放行（不制造审批噪音）。"""
    for cmd in ("git checkout .", "git reset --hard", "git stash drop", "git clean -fd"):
        r = check_command(f"cd {clean_repo} && {cmd}")
        assert not r.blocked, cmd


# ── ③ 状态层：两种状态 ─────────────────────────────────────────────────

def test_branch_delete_with_unpushed_commits_names_the_losses(repo_with_remote):
    """有未推送提交 ⇒ approval，且授权卡写明**将丢几个提交**（含首行 subject）。"""
    _git(repo_with_remote, "checkout", "-q", "-b", "feature-x")
    (repo_with_remote / "g.txt").write_text("two\n", encoding="utf-8")
    _git(repo_with_remote, "add", "-A")
    _git(repo_with_remote, "commit", "-qm", "feat: baseline")
    _git(repo_with_remote, "push", "-q", "-u", "origin", "feature-x")
    (repo_with_remote / "g.txt").write_text("two-b\n", encoding="utf-8")
    _git(repo_with_remote, "add", "-A")
    _git(repo_with_remote, "commit", "-qm", "feat: unpushed one")
    _git(repo_with_remote, "checkout", "-q", "main")

    r = check_command(f"cd {repo_with_remote} && git branch -D feature-x")
    assert r.blocked and r.decision == "approval"
    assert "1 个未推送提交" in r.reason and "unpushed commit" in r.reason
    assert "feat: unpushed one" in r.reason
    assert str(repo_with_remote) in r.reason


def test_branch_delete_of_merged_and_pushed_branch_passes(repo_with_remote):
    """已推送 + 已合并 + 非当前分支 ⇒ 预检证明无损失 ⇒ 放行。"""
    repo = repo_with_remote
    _git(repo, "checkout", "-q", "-b", "merged-x")
    (repo / "h.txt").write_text("three\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "feat: merged")
    _git(repo, "push", "-q", "-u", "origin", "merged-x")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-edit", "merged-x")
    _git(repo, "push", "-q", "origin", "main")

    r = check_command(f"cd {repo} && git branch -d merged-x")
    assert not r.blocked, r.reason


def test_branch_delete_of_current_branch_needs_approval(repo_with_remote):
    r = check_command(f"cd {repo_with_remote} && git branch -D main")
    assert r.blocked and r.decision == "approval"
    assert "当前分支" in r.reason


def test_reset_hard_dirty_needs_approval_and_names_the_counts(dirty_repo):
    r = check_command(f"cd {dirty_repo} && git reset --hard")
    assert r.blocked and r.decision == "approval"
    assert "1 个未提交改动" in r.reason and "1 个未跟踪文件" in r.reason


def test_stash_drop_needs_approval_only_when_a_stash_exists(dirty_repo, clean_repo):
    r = check_command(f"cd {dirty_repo} && git stash drop")
    assert r.blocked and r.decision == "approval"
    assert "1 条 stash" in r.reason

    r = check_command(f"cd {clean_repo} && git stash drop")
    assert not r.blocked, r.reason


def test_probe_targets_the_repo_named_by_c_and_cd(dirty_repo, clean_repo):
    """预检必须作用在**目标仓库**：``-C`` 与 ``cd`` 两种前缀都解析。"""
    assert check_command(f"git -C {dirty_repo} reset --hard").blocked
    assert not check_command(f"git -C {clean_repo} reset --hard").blocked
    assert check_command(f"cd {dirty_repo} && git checkout .").blocked
    assert not check_command(f"cd {clean_repo} && git checkout .").blocked


def test_probe_failure_falls_back_to_approval(tmp_path):
    """探针失败（不是仓库 / 路径不存在）⇒ 回落 approval（fail-closed，绝不放行）。"""
    missing = tmp_path / "not-a-repo"
    r = check_command(f"cd {missing} && git reset --hard")
    assert r.blocked and r.decision == "approval"
    assert "探针失败" in r.reason


# ── ④ deny 档（无审批机会）─────────────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    "git filter-branch --tree-filter 'rm x' HEAD",
    "git filter-branch --tree-filter 'rm x' HEAD && git gc --prune=now",
    "git reflog expire --expire=now --all && git gc --prune=now && git filter-branch HEAD",
])
def test_deny_tier_has_no_approval_path(cmd, dirty_repo):
    """无合法日常用途、不可逆 ⇒ 直接拒绝（不给审批机会）。

    契约变更（0.8.0 · #242）：deny 档**只剩** ``git filter-branch`` ——
    ``reflog expire=now ＋ gc --prune=now`` 已改走 approval（见下一节）。
    组合命令里只要还带 ``filter-branch``，判决仍是 deny（不因同段里有别的形态而降档）。
    """
    r = check_command(f"cd {dirty_repo} && {cmd}")
    assert r.blocked and r.decision == "deny", cmd
    assert r.category == "git_destructive", cmd


# ── ④-bis #242：组合破坏命令从 deny 改走 approval ───────────────────────

_COMBINED_REFLOG_GC = (
    "git reflog expire --expire=now --all && git gc --prune=now",
    "git gc --prune=now && git reflog expire --expire-unreachable=now --all",
    "git reflog expire --expire=now --all; git gc --prune now",
)


@pytest.mark.parametrize("cmd", _COMBINED_REFLOG_GC)
def test_combined_reflog_and_gc_needs_approval_not_deny(cmd, dirty_repo, clean_repo):
    """#242：``reflog expire …=now`` ＋ ``gc --prune=now`` ⇒ **approval**（可审批，不是放行）。

    契约变更（0.8.0 · #242）：旧行为 **deny**（「连后悔药一起铲掉」⇒ 不给审批机会）；
    新行为 **approval** —— 仍然不可逆、任何身份一律审批，只是把「此路不通」改回「人点头才做」。
    判据四条：① 决策 approval（既不是 deny 也不是 allow）；② 类别 ``git_destructive``；
    ③ 授权卡正文如实写明后果（「连恢复通道一起铲掉」）＋ 目标仓库；
    ④ 干净仓库同样 approval（无「干净」豁免，与单条形态一致）。
    """
    r = check_command(f"cd {dirty_repo} && {cmd}")
    assert r.blocked and r.decision == "approval", cmd
    assert r.category == "git_destructive", cmd
    assert r.target_class == "discard", cmd
    assert "连恢复通道一起铲掉" in r.reason and "recovery trail" in r.reason, r.reason
    assert "reflog expire" in r.matched and "gc --prune=now" in r.matched, r.matched
    assert str(dirty_repo) in r.reason, r.reason

    r_clean = check_command(f"cd {clean_repo} && {cmd}")
    assert r_clean.blocked and r_clean.decision == "approval", cmd


@pytest.mark.parametrize("cmd", [
    "git reflog expire --expire=now --all",
    "git gc --prune=now",
    "git reflog expire --all && git gc --prune=now",        # reflog 不带 now ⇒ 有保留期
])
def test_single_and_other_combination_forms_keep_their_tier(cmd, dirty_repo):
    """#242 只动「带 now 的 reflog expire ＋ prune=now 的 gc」这一对 —— 其余判决不变。

    单独一条 ``reflog expire`` / ``gc --prune=now`` 原本就在 approval 档（改后与组合一致）；
    ``reflog expire`` 不带 ``now`` 的组合按「有保留期」处理 ⇒ 仍 approval（不走新 hit 的正文）。
    """
    r = check_command(f"cd {dirty_repo} && {cmd}")
    assert r.blocked and r.decision == "approval", cmd
    assert r.category == "git_destructive", cmd
    if "reflog expire --all" in cmd:                        # 不带 now ⇒ 走单条 reflog 档
        assert "连恢复通道一起铲掉" not in r.reason, r.reason


def test_other_destructive_combinations_are_tiered_as_before(dirty_repo, repo_with_remote):
    """其他破坏性组合按原策略：推送闸门 / 本地写合并 / filter-branch deny 一条都不动。"""
    # 推送 + 销毁形态：推送闸门先判（任何身份一律 approval），分类不被新档吞掉
    r = check_command(f"cd {repo_with_remote} && git push && git gc --prune=now")
    assert r.blocked and r.decision == "approval"
    assert r.category == "self_modify" and r.target_class == "remote"
    # 本地写 + 销毁形态：走合并（_stronger_verdict）⇒ 销毁档的 approval
    r = check_command(f"cd {dirty_repo} && git commit -m x && git gc --prune=now")
    assert r.blocked and r.decision == "approval"
    assert r.category == "git_destructive"


# ── ④-ter 审批通道与审计（#242：「可审批」必须真的走得通）──────────────────

def _reflog_lines(repo) -> str:
    p = repo / ".git" / "logs" / "HEAD"
    return p.read_text(encoding="utf-8") if p.exists() else ""


async def test_combined_reflog_gc_takes_the_approval_channel_and_is_audited(
    dirty_repo, tmp_path, monkeypatch
):
    """#242：组合形态走**审批通道**（不是 deny 的「此路不通」），并留 approval 审计行。

    旧行为：deny ⇒ 工具层直接拒绝、连审批请求都不发；新行为：approval ⇒ 调审批入口，
    **未批准 ⇒ 命令不执行**（reflog 原样），审计行 ``decision='approval'``
    ＋ ``category='git_destructive'``（工具层 audit_block）。
    """
    terminal_mod = importlib.import_module("shepherd.tools.terminal")
    seen: dict[str, object] = {}

    async def _stub(tool_name, target, guard):            # noqa: ANN001
        seen.update(tool=tool_name, target=target, action=approval_action_name(guard),
                    decision=guard.decision, category=guard.category,
                    matched=guard.matched)
        return False                                     # 未批准

    monkeypatch.setattr(terminal_mod, "request_code_modify_approval", _stub)
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    cmd = f"cd {dirty_repo} && git reflog expire --expire=now --all && git gc --prune=now"
    before = _reflog_lines(dirty_repo)

    result = await terminal_mod._handler(cmd)

    assert seen.get("decision") == "approval", "组合形态必须进审批档（不是 deny）"
    assert seen.get("category") == "git_destructive"
    assert seen.get("action") == "code.modify", "审批卡的动作名走既有默认（git_destructive）"
    assert seen.get("target") == cmd
    assert "reflog expire" in str(seen.get("matched")) and "gc --prune=now" in str(seen.get("matched"))
    assert "Blocked" in result and "SelfGuard" in result
    assert _reflog_lines(dirty_repo) == before, "未批准 ⇒ 命令一个字没跑（reflog 原样）"

    events = list_events()
    assert events, "拦截必须留审计行"
    assert events[0]["tool_name"] == "terminal"
    assert events[0]["decision"] == "approval"
    assert events[0]["category"] == "git_destructive"
    assert events[0]["target"] == cmd
    assert events[0]["matched"] and "gc --prune=now" in events[0]["matched"]


async def test_combined_reflog_gc_executes_once_approved(dirty_repo, tmp_path, monkeypatch):
    """审批通过 ⇒ 组合命令真执行（approval 是可走的通道，不是软拒绝），两行审计都在。"""
    terminal_mod = importlib.import_module("shepherd.tools.terminal")

    async def _approve(tool_name, target, guard):        # noqa: ANN001
        return True

    monkeypatch.setattr(terminal_mod, "request_code_modify_approval", _approve)
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    cmd = f"cd {dirty_repo} && git reflog expire --expire=now --all && git gc --prune=now"
    before = _reflog_lines(dirty_repo)

    result = await terminal_mod._handler(cmd)

    assert "Blocked" not in result, result
    assert _reflog_lines(dirty_repo) != before, "批准后命令应当真跑（reflog 被清空）"
    events = [e for e in list_events() if e["target"] == cmd]
    assert len(events) == 2, "拦截行 + 审批通过行各一行"
    assert {e["decision"] for e in events} == {"approval"}
    assert {e["category"] for e in events} == {"git_destructive"}


def test_plain_gc_still_passes_and_single_prune_now_needs_approval(clean_repo):
    """裸 ``git gc`` / ``--auto`` 放行（有保留期）；单独 ``gc --prune=now`` 走审批。"""
    for cmd in ("git gc", "git gc --auto"):
        assert not check_command(f"cd {clean_repo} && {cmd}").blocked, cmd
    r = check_command(f"cd {clean_repo} && git gc --prune=now")
    assert r.blocked and r.decision == "approval"


# ── ⑤ 读不误伤 ────────────────────────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    "git status",
    "git log --oneline -5",
    "git diff --stat",
    "git branch -a",
    "git branch -vv",
    "git branch --list",
    "git reflog",
    "git reflog show",
    "git reflog -8",
    "git stash list",
    "git stash show",
    "git worktree list",
    "git rev-parse HEAD",
    "git grep -n TODO",
    "git show --stat HEAD",
    "git clean -n",
    "git branch new-branch",
    "git checkout -b new-branch",
    "git apply --check -p1 /tmp/x.patch",
])
def test_read_only_forms_stay_open(cmd, dirty_repo):
    assert not check_command(f"cd {dirty_repo} && {cmd}").blocked, cmd


def test_probe_does_not_touch_the_repo(dirty_repo):
    """探针只读：连续判定不改变 ``status``（探针自己不得留痕）。"""
    before = subprocess.run(
        _GIT + ["status", "--porcelain"], cwd=str(dirty_repo), capture_output=True, text=True
    ).stdout
    check_command(f"cd {dirty_repo} && git reset --hard")
    check_command(f"cd {dirty_repo} && git branch -D main")
    after = subprocess.run(
        _GIT + ["status", "--porcelain"], cwd=str(dirty_repo), capture_output=True, text=True
    ).stdout
    assert before == after


# ── ⑥ 既有判据不放宽 ──────────────────────────────────────────────────

def test_framework_repo_deny_is_preserved():
    """既有「框架仓库写操作」对标准档是 deny ⇒ 与新档合并后仍逐字为 deny。"""
    r = check_command(f"cd {FRAMEWORK_ROOT} && git reset --hard HEAD~1")
    assert r.blocked and r.decision == "deny"
    r = check_command(f"cd {FRAMEWORK_ROOT} && git stash drop")
    assert r.blocked and r.decision == "deny"


def test_other_git_write_outside_framework_repo_still_allowed(clean_repo):
    """既有放行面不放宽也不误伤：``git add`` 这类非破坏写仍放行（带留痕）。"""
    r = check_command(f"cd {clean_repo} && git add -A")
    assert not r.blocked


def test_branch_and_commit_are_not_destructive_forms(clean_repo):
    """建分支 / 提交不是「丢弃」⇒ 不进新档（但框架仓仍受既有判据管）。"""
    assert not check_command(f"cd {clean_repo} && git branch new-branch").blocked
    assert not check_command(f"cd {clean_repo} && git commit -m 'x'").blocked
