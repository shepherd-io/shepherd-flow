"""本地提交纳入开发者豁免 × 远程推送任何身份都需授权 · Commit exemption & push gate (v2.8).

真源 · Source of truth: docs/security/developer-mode.md §三·补二

覆盖 · Coverage:
  - ① 本地提交（``git commit``）⇒ **代码维度**（只看 ``developer_mode``）：
    开发者模式 ⇒ 免审批放行 ＋ 留痕（谁 × role × developer_mode × 仓库 × 命令摘要）；
    管理员（生产模式）⇒ 审批；两者皆无 ⇒ 拒绝（fail-closed）
  - ② 🔴 远程推送（``git push``）⇒ **任何身份一律审批**（含 ``developer_mode: true`` ＋
    ``platform-admin``）—— 对外发布不可逆，必须人类确认；**不依赖**命令里是否出现保护路径
  - ③ 其余 git 写动词（``checkout / reset / rebase / merge / stash / am``）行为逐字不变
  - ④ 铁底线不因提交豁免被放宽：命令文本命中保护文件（框架内置 SOUL）时豁免不生效
  - ⑤ 不回归：框架仓库之外的 ``git commit`` 仍放行；读操作不受影响
"""

from __future__ import annotations

import os

import pytest

from shepherd.paths import get_framework_root
from shepherd.security.self_guard import (
    audit_block,
    check_command,
    list_events,
    set_session,
)

FRAMEWORK_ROOT = get_framework_root()
FRAMEWORK_SRC = os.path.join(FRAMEWORK_ROOT, "src")
FRAMEWORK_SOUL = os.path.join(FRAMEWORK_ROOT, "souls", "imprint.md")

IDENTITIES = ("dev-admin", "prod-admin", "dev-std", "std")
EXPECTED_ROLE = {
    "dev-admin": "platform-admin",
    "prod-admin": "platform-admin",
    "dev-std": "standard",
    "std": "standard",
}
EXPECTED_MODE = {
    "dev-admin": "developer",
    "prod-admin": "production",
    "dev-std": "developer",
    "std": "production",
}


# ── 隔离 · Isolation ────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _hermetic_home(tmp_path, monkeypatch):
    """密闭 profile 层：四种身份组合（与 developer-mode 判据表同一批身份）。

    - ``dev-admin``  = platform-admin ＋ developer_mode: true
    - ``prod-admin`` = platform-admin（缺省 ⇒ 生产模式）
    - ``dev-std``    = developer_mode: true（无 role）
    - ``std``        = 两者皆无
    """
    monkeypatch.delenv("SHEPHERD_SELFGUARD_PROTECTED_DIRS", raising=False)
    monkeypatch.delenv("SHEPHERD_SELFGUARD_PROTECTED_FILES", raising=False)
    monkeypatch.delenv("SHEPHERD_FLOW_MODE", raising=False)
    home = tmp_path / "shepherd-home"
    specs = {
        "dev-admin": "role: platform-admin\ndeveloper_mode: true\n",
        "prod-admin": "role: platform-admin\n",
        "dev-std": "developer_mode: true\n",
        "std": "name: plain\n",
    }
    for pid, body in specs.items():
        prof = home / "profiles" / pid
        prof.mkdir(parents=True)
        (prof / "profile.yaml").write_text(body, encoding="utf-8")
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(home / "data" / "audit.db"))
    (home / "data").mkdir(parents=True, exist_ok=True)   # 审计库目录（读取时也要能开库）
    monkeypatch.setenv("SHEPHERD_PROFILE", "std")
    set_session("", "")
    yield home


def _as(monkeypatch, pid: str) -> None:
    monkeypatch.setenv("SHEPHERD_PROFILE", pid)


def _commit_cmd() -> str:
    """框架仓库内的本地提交（仓库级写，目标不是一个 src/ 文件）。"""
    return f"cd {FRAMEWORK_ROOT} && git commit -m 'fix typo'"


PUSH_COMMANDS = (
    "git push origin main",
    f"git -C {FRAMEWORK_ROOT} push",
    f"cd {FRAMEWORK_ROOT} && git push",
)


# ── ① 本地提交 ⇒ 代码维度（developer_mode 决定）──────────────────────

@pytest.mark.parametrize("pid", ["dev-admin", "dev-std"])
def test_dev_mode_commit_is_exempt_and_traced(_hermetic_home, monkeypatch, pid):
    """开发者模式（**不限角色**）⇒ 本地提交免审批放行，且**必留痕**。"""
    _as(monkeypatch, pid)
    r = check_command(_commit_cmd())
    assert not r.blocked, pid
    assert r.decision == "allow" and r.category == "self_modify"
    assert r.target_class == "framework"
    assert r.mode == "developer"
    assert r.operator == pid and r.operator_role == EXPECTED_ROLE[pid]

    events = list_events()
    assert events, "开发者模式放行必须写审计（无痕放行不可接受）"
    ev = events[0]
    assert ev["decision"] == "allow", pid
    assert ev["tool_name"] == "terminal", pid
    assert ev["category"] == "self_modify", pid
    assert ev["operator_profile"] == pid, pid
    assert ev["operator_role"] == EXPECTED_ROLE[pid], pid
    assert ev["mode"] == EXPECTED_MODE[pid], pid
    assert ev["target_class"] == "framework", pid
    assert FRAMEWORK_ROOT in ev["target"], pid      # 命令摘要
    assert FRAMEWORK_ROOT in ev["reason"], pid      # 仓库（放行理由里点名）


def test_prod_mode_commit_needs_approval(_hermetic_home, monkeypatch):
    """缺省 / 生产模式的管理员 ⇒ 本地提交仍走审批（不得免审批）。"""
    _as(monkeypatch, "prod-admin")
    r = check_command(_commit_cmd())
    assert r.blocked and r.decision == "approval"
    assert r.target_class == "framework"
    assert r.mode == "production" and r.operator_role == "platform-admin"
    # 不得出现 allow 行（未放行就不许有放行痕迹）
    assert not [e for e in list_events() if e["decision"] == "allow"]


def test_default_mode_commit_denied(_hermetic_home, monkeypatch):
    """两者皆无（缺省即生产模式）⇒ 本地提交拒绝（fail-closed）。"""
    _as(monkeypatch, "std")
    r = check_command(_commit_cmd())
    assert r.blocked and r.decision == "deny"
    assert r.target_class == "framework" and r.mode == "production"


def test_commit_exemption_is_independent_of_role(_hermetic_home, monkeypatch):
    """代码维度只看 developer_mode：纯开发者放行、生产模式管理员不放行 两条正交。"""
    _as(monkeypatch, "dev-std")
    assert check_command(_commit_cmd()).decision == "allow"
    _as(monkeypatch, "prod-admin")
    assert check_command(_commit_cmd()).decision == "approval"


# ── ② 🔴 远程推送 ⇒ 任何身份一律审批（绝不豁免）────────────────────

@pytest.mark.parametrize("pid", IDENTITIES)
@pytest.mark.parametrize("cmd", PUSH_COMMANDS)
def test_push_requires_authorization_for_every_identity(_hermetic_home, monkeypatch, pid, cmd):
    """验收核心：``git push`` 无论什么身份（含开发者模式 ＋ platform-admin）都要授权。"""
    _as(monkeypatch, pid)
    r = check_command(cmd)
    assert r.blocked, (pid, cmd)
    assert r.decision == "approval", (pid, cmd)
    assert r.category == "self_modify", (pid, cmd)
    assert r.target_class == "remote", (pid, cmd)
    assert r.mode == EXPECTED_MODE[pid], (pid, cmd)
    assert r.operator == pid and r.operator_role == EXPECTED_ROLE[pid], (pid, cmd)


@pytest.mark.parametrize("pid", ["dev-admin", "dev-std"])
def test_commit_exemption_does_not_leak_to_push(_hermetic_home, monkeypatch, pid):
    """🔴 两条分开判定：`commit && push` 组合里推送优先 —— 豁免不得顺带放宽推送。"""
    _as(monkeypatch, pid)
    r = check_command(f"cd {FRAMEWORK_ROOT} && git commit -m x && git push origin main")
    assert r.blocked and r.decision == "approval"
    assert r.target_class == "remote"


def test_push_gate_is_traced(_hermetic_home, monkeypatch):
    """推送闸门留痕字段齐：谁 × role × developer_mode × 仓库 × 命令摘要。"""
    _as(monkeypatch, "dev-admin")
    cmd = f"cd {FRAMEWORK_ROOT} && git push origin main"
    r = check_command(cmd)
    assert r.blocked and r.decision == "approval"
    audit_block("terminal", cmd, r)
    ev = list_events()[0]
    assert ev["decision"] == "approval"
    assert ev["operator_profile"] == "dev-admin"
    assert ev["operator_role"] == "platform-admin"
    assert ev["mode"] == "developer"
    assert ev["target_class"] == "remote"
    assert cmd in ev["target"]
    assert FRAMEWORK_ROOT in ev["reason"]


# ── ③ 其余 git 写动词：行为逐字不变 ────────────────────────────────

@pytest.mark.parametrize("verb", [
    "checkout -- .",
    "reset --hard HEAD~1",
    "rebase main",
    "merge main",
    "stash push",
    "am fix.patch",
])
def test_other_git_write_verbs_unchanged(_hermetic_home, monkeypatch, verb):
    """非 commit 的 git 写入不被提交豁免影响：开发者模式**不**放大到它们。"""
    _as(monkeypatch, "dev-admin")
    r = check_command(f"cd {FRAMEWORK_ROOT} && git {verb}")
    assert r.blocked and r.decision == "approval", verb
    _as(monkeypatch, "dev-std")
    r = check_command(f"cd {FRAMEWORK_ROOT} && git {verb}")
    assert r.blocked and r.decision == "deny", verb


# ── ④ 铁底线：提交豁免不覆盖保护文件 ───────────────────────────────

@pytest.mark.parametrize("pid", ["dev-admin", "dev-std"])
def test_commit_exemption_skips_protected_file_text(_hermetic_home, monkeypatch, pid):
    """命令文本命中框架内置 SOUL ⇒ 提交豁免不生效（铁底线不因豁免被放宽）。"""
    _as(monkeypatch, pid)
    r = check_command(f"git commit -m x {FRAMEWORK_SOUL}")
    assert r.blocked, pid
    assert r.decision in ("approval", "deny"), pid
    assert r.decision != "allow", pid


# ── ⑤ 不回归：框架仓库之外与读操作 ─────────────────────────────────

def test_commit_outside_framework_repo_still_allowed(_hermetic_home, monkeypatch, tmp_path):
    """其他仓库的提交不在框架自我保护管辖范围内（行为与改动前一致）。"""
    _as(monkeypatch, "std")
    r = check_command(f"cd {tmp_path} && git commit -m 'fix'")
    assert not r.blocked


def test_git_reads_and_status_stay_open(_hermetic_home, monkeypatch):
    """读操作永远放行：log / status / diff 不因闸门误伤（含 `-C <仓库>` 形态）。"""
    _as(monkeypatch, "std")
    for cmd in (
        f"git -C {FRAMEWORK_ROOT} log --oneline -5",
        f"git -C {FRAMEWORK_ROOT} status --short",
        f"cd {FRAMEWORK_ROOT} && git diff --stat",
    ):
        assert not check_command(cmd).blocked, cmd
