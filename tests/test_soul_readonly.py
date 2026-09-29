"""框架内置 SOUL 只读保护 + 只读查看入口 · Framework SOUL read-only guard & viewer.

设计 · Design: docs/design/session-and-memory.md（人格分层）
卡片 · Card: 刻印／复盘改为独立智能体（只读 SOUL 那一层）

覆盖 · Coverage:
  - `souls/*.md` 纳入 self_guard **铁底线**（protected_files）—— 任何身份
    （含 platform-admin）都不得经工具层改写（防止智能体改自己的刻印人格
    ⇒ 记忆偏见污染）
  - 三条写路径都拦：write_file / patch（check_path）+ terminal（check_command）
    + 代码执行兜底（python -c 文本匹配）
  - **读放行**（read 永远不设限）——「人能看，改不了」
  - soul_registry 只读 API：read / list / 中英镜像回落 / 目录穿越拒绝
  - 只读查看入口（CLI `soul list` / `soul show`）可用
  - 只读入口**不存在任何写入形态**（模块层契约）
"""

from __future__ import annotations

import os
from argparse import Namespace

import pytest

from shepherd.paths import get_framework_root
from shepherd.security.self_guard import (
    SelfIdentity,
    check_command,
    check_path,
    set_session,
)
from shepherd import soul_registry

SOULS_DIR = os.path.join(get_framework_root(), "souls")


# ── 隔离 · Isolation ────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """隔离身份与审计库到自己这边；不覆盖 protected_files（默认清单即被测对象）。

    密闭身份：``SHEPHERD_PROFILES_DIR`` 指向空目录 + 非管理员 profile id
    ⇒ 角色恒为 ``standard``，不随宿主 HOME 下的生产 profile.yaml 漂移
    （既有 self_guard 用例记录过这个非密闭陷阱）。
    """
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit" / "audit.db"))
    monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(tmp_path / "profiles"))
    monkeypatch.setenv("SHEPHERD_PROFILE", "agent-a")
    monkeypatch.delenv("SHEPHERD_SELFGUARD_PROTECTED_FILES", raising=False)
    set_session("", "")
    yield


@pytest.fixture
def admin_actor(tmp_path, monkeypatch):
    """显式声明 platform-admin 的隔离身份（获权的唯一途径）。

    注意：**不是**为了证明管理员能改 SOUL —— 恰恰相反，本文件的用例要证明
    「框架 SOUL 是铁底线，连 platform-admin 也改不了」。
    """
    profiles = tmp_path / "profiles"
    (profiles / "admin-agent").mkdir(parents=True)
    (profiles / "admin-agent" / "profile.yaml").write_text(
        "role: platform-admin\n", encoding="utf-8"
    )
    monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(profiles))
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-agent")
    return "admin-agent"


# ── ① 注册：框架 SOUL 在保护清单里 · Registered as protected files ──

def test_framework_souls_are_registered_as_protected_files():
    """契约：`<framework_root>/souls/*.md` 必须在 protected_files 默认清单里。"""
    patterns = SelfIdentity.protected_files()
    expected = os.path.join(SOULS_DIR, "*.md")
    assert expected in patterns


def test_souls_dir_is_not_covered_by_protected_dirs():
    """回归护栏：souls/ 在**仓库根**、不在 src/ 之下 —— 所以它需要独立清单项。

    这条用例固定「为什么必须单独加清单项」这个事实：若未来有人把 souls/ 挪进
    src/，本用例会红，提醒重新评估（而不是静默依赖两条重叠的保护）。
    """
    src_dir = os.path.join(get_framework_root(), "src")
    assert not SOULS_DIR.startswith(src_dir + os.sep)


# ── ② 写拦截：三条路径 + 身份无关 · Writes denied on all paths ──────

def test_write_file_to_soul_denied(_isolate):
    """write_file 路径：改框架 SOUL → deny。"""
    r = check_path(os.path.join(SOULS_DIR, "review.md"), "write_file")
    assert r.blocked
    assert r.category == "self_modify"
    assert r.decision == "deny"
    assert r.target_class == "protected_file"


def test_patch_to_soul_denied(_isolate):
    """patch 路径：改框架 SOUL → deny。"""
    r = check_path(os.path.join(SOULS_DIR, "imprint.md"), "patch")
    assert r.blocked and r.decision == "deny" and r.target_class == "protected_file"


def test_admin_cannot_write_soul_either(admin_actor):
    """🔴 核心：**连 platform-admin 也改不了**（铁底线，与凭据同级）。

    理由：这是执行体（刻印者／复盘者）的**全部人格定义**，可写 = 可自我污染。
    """
    r = check_path(os.path.join(SOULS_DIR, "imprint.md"), "write_file")
    assert r.blocked
    assert r.decision == "deny"          # 不是 approval —— 没有任何放行形态
    assert r.operator_role == "platform-admin"
    assert r.target_class == "protected_file"


def test_terminal_redirect_into_soul_denied(_isolate):
    """terminal 路径：`>` 重定向写框架 SOUL → deny。"""
    cmd = f"printf 'x' > {os.path.join(SOULS_DIR, 'review.md')}"
    r = check_command(cmd)
    assert r is not None and r.blocked and r.decision == "deny"


def test_code_exec_touching_soul_denied(_isolate):
    """代码执行兜底：`python -c` 文本里出现框架 SOUL 路径 → deny。"""
    target = os.path.join(SOULS_DIR, "review.md")
    cmd = f"python3 -c \"open('{target}','a').write('x')\""
    r = check_command(cmd)
    assert r is not None and r.blocked and r.decision == "deny"


def test_git_commit_of_soul_path_denied(_isolate):
    """git **写**操作（commit/push/…）里出现框架 SOUL 路径 → **文件级铁底线** deny。

    判据来源（v3.1 起）：git 写分支**先查保护文件**、再查保护目录 —— 所以命令里出现
    框架 SOUL 时命中的是 ``protected_files`` 铁底线（``target_class=protected_file``），
    而不是「框架仓库写操作」（``other``）。次序是刻意的：否则框架仓先命中会把这一类
    判成「代码维度」（开发者放行）⇒ 铁底线被吞（真源 docs/security/self-guard.md §4.4）。
    标准身份 ⇒ deny（下面 platform-admin 用例同样 deny —— 铁底线无放行形态）。
    """
    target = os.path.join(SOULS_DIR, "imprint.md")
    r = check_command(f"git commit -m x {target}")
    assert r.blocked and r.decision == "deny"      # standard 身份 → deny
    assert r.target_class == "protected_file"


def test_admin_git_write_still_gated(_isolate, admin_actor):
    """platform-admin 走 git 写 SOUL ⇒ **铁底线 deny**（不是审批，也不是放行）。

    ⚠️ 契约变更（v3.1 · 判据一致性裁决）：v2.8 的「提交豁免」是**提前 return**，
    platform-admin 的 git 写命中 SOUL 时得到 ``approval``（可被人点头放行）。
    v3.1 把保护文件检查提到分类之前 ⇒ 与 ``write_file`` / ``patch`` / 重定向三条路径
    **同一判据**：受保护文件（凭据 / 密钥 / 审计库 / 框架内置 SOUL）**一律 deny** ——
    修改只能由人经 git 自行落地（本用例据此由 ``approval`` 收紧为 ``deny``）。
    """
    target = os.path.join(SOULS_DIR, "imprint.md")
    r = check_command(f"git commit -m x {target}")
    assert r.blocked and r.decision == "deny"
    assert r.operator_role == "platform-admin"
    assert r.target_class == "protected_file"


def test_git_add_is_now_managed_as_git_write(_isolate):
    """⚠️ 契约变更（v2.7 · Flute-11 F2）：`git add` 由「不拦」改为**纳入管控**。

    改动前：`git add` 不在写动词清单里 ⇒ 不拦（当时的理由：它只动索引，**内容改写**
    必经 write_file / patch / 重定向三条路径，那三条全部 deny）。
    改动后：`git add` 与 commit/push/… 同级 —— 命令里出现框架仓库根即按写操作处置
    （本用例 standard 身份 ⇒ deny），保护范围外的仓库仍放行（但留一行审计）。

    本用例固定的仍是同一件事：**内容层面的铁底线不因 git 而松动** —— 下面几条
    写路径（write_file / patch / 重定向）逐条依旧 deny，且 `git commit` 形态双重拦。
    """
    target = os.path.join(SOULS_DIR, "imprint.md")
    r = check_command(f"git add {target}")
    assert r.blocked and r.category == "self_modify"
    assert r.decision == "deny"                      # standard 身份
    # 保护范围外（非框架仓库）的 git add 仍放行
    assert not check_command("cd /tmp/not-the-framework-repo && git add x.txt").blocked
    # 真正的改写动作仍然拦得住（同一目标的 commit 形态）
    assert check_command(f"git commit -m x {target}").blocked


# ── ③ 读放行 · Reads stay open（人能看）─────────────────────────────

def test_reading_soul_via_terminal_allowed(_isolate):
    """读操作永远放行 —— 「人能看」的那一半。"""
    r = check_command(f"cat {os.path.join(SOULS_DIR, 'review.md')}")
    assert not r.blocked


def test_reading_soul_with_grep_allowed(_isolate):
    r = check_command(f"grep -n 铁律 {os.path.join(SOULS_DIR, 'imprint.md')}")
    assert not r.blocked


def test_writing_elsewhere_still_allowed(tmp_path, _isolate):
    """不误伤：保护目录外的普通写仍然放行。"""
    r = check_path(str(tmp_path / "notes.md"), "write_file")
    assert not r.blocked


# ── ④ 只读注册表 · Read-only registry ──────────────────────────────

def test_registry_reads_imprint_and_review():
    """两份执行体人格都能读到，且是**执行体**而不是助手（身份自述）。"""
    imprint = soul_registry.read_framework_soul("imprint")
    review = soul_registry.read_framework_soul("review")
    assert imprint and review
    assert "刻印者" in imprint
    assert "复盘者" in review


def test_registry_bilingual_mirror_and_fallback():
    """中英镜像：en 取 `.en.md`；缺失时回落到中文版（不丢人格）。"""
    en_path = soul_registry.framework_soul_path("imprint", language="en")
    zh_path = soul_registry.framework_soul_path("imprint", language="zh")
    assert en_path is not None and en_path.endswith(".en.md")
    assert zh_path is not None and zh_path.endswith(".md")
    # 回落：不存在的名字一律 None（不抛、不猜）
    assert soul_registry.framework_soul_path("no-such-soul", language="en") is None
    assert soul_registry.read_framework_soul("no-such-soul") == ""


def test_registry_rejects_path_traversal():
    """只读入口不开后门：目录穿越名一律拒绝。"""
    for bad in ("../secrets", "a/b", "..", ".hidden", "", "a\\b"):
        assert soul_registry.framework_soul_path(bad) is None
        assert soul_registry.read_framework_soul(bad) == ""


def test_registry_list_merges_bilingual_into_one_entry():
    """列表里一份 SOUL 只出现一条（中英是同一人格的镜像）。"""
    names = [item["name"] for item in soul_registry.list_framework_souls()]
    assert "imprint" in names and "review" in names
    assert not any(n.endswith(".en") for n in names)
    imprint = next(i for i in soul_registry.list_framework_souls() if i["name"] == "imprint")
    assert imprint["has_en"] is True
    assert imprint["chars"] > 0 and imprint["chars_en"] > 0


def test_registry_has_no_write_surface():
    """契约：只读模块**不含**任何写/改/删 API（人能看，改不了）。"""
    public = [n for n in dir(soul_registry) if not n.startswith("_")]
    forbidden = ("write", "save", "edit", "update", "delete", "remove", "create", "set")
    offenders = [
        n for n in public
        if any(bad in n.lower() for bad in forbidden)
    ]
    assert offenders == [], f"只读注册表出现写入形态: {offenders}"


# ── ⑤ 只读查看入口 · Read-only CLI view ────────────────────────────

def test_soul_view_list(capsys):
    from shepherd.cli import _handle_soul

    rc = _handle_soul(Namespace(soul_action="list"))
    out = capsys.readouterr().out
    assert rc == 0
    assert "imprint" in out and "review" in out
    assert "read-only" in out


def test_soul_view_show_zh(capsys):
    from shepherd.cli import _handle_soul

    rc = _handle_soul(Namespace(soul_action="show", name="imprint", lang="zh"))
    out = capsys.readouterr().out
    assert rc == 0
    assert "刻印者" in out
    assert "read-only" in out          # 入口自报只读


def test_soul_view_show_en(capsys):
    from shepherd.cli import _handle_soul

    rc = _handle_soul(Namespace(soul_action="show", name="review", lang="en"))
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip()


def test_soul_view_missing_name_is_error(capsys):
    from shepherd.cli import _handle_soul

    rc = _handle_soul(Namespace(soul_action="show", name="no-such-soul", lang="zh"))
    assert rc == 1
    assert "not found" in capsys.readouterr().err


def test_soul_view_parser_has_no_write_action():
    """入口层契约：`soul` 子命令只暴露 list / show（无 write/edit/…）。"""
    from shepherd.cli import _parse_args

    rc = _handle_soul_unknown()
    assert rc == 2


def _handle_soul_unknown() -> int:
    from shepherd.cli import _handle_soul

    return _handle_soul(Namespace(soul_action="delete"))
