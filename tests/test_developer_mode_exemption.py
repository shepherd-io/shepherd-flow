"""开发者模式 ⇒ 框架源码豁免 × role ⇒ 管理权限 · Decoupled judgement (v2.6).

设计 · Design: docs/security/developer-mode.md §三·补（唯一真源）

覆盖 · Coverage（两个维度**正交**，互不推导）:
  - 代码维度（只看 ``developer_mode``，**不看 role**）：
    - 档 1：``developer_mode: true``（**不限角色**）⇒ 框架源码**免审批放行** ＋ 留痕
    - 档 2：platform-admin（**生产模式**）⇒ 框架源码**需明确授权**（不得直接放行）
    - 档 3：两者皆无 ⇒ 框架源码**拒绝**
  - 管理维度（**只看 role**，与 ``developer_mode`` 无关）：
    - profile 配置 / 实例 SOUL / data 等其他保护目录 / L2 共享技能 ⇒ 判据逐字沿用
    - 🔴 ``developer_mode: true`` 单独**不带来任何管理权限**（纯开发者改配置 / SOUL / data
      一律不放行 —— 证明管理权限没有被开发者身份放大）
  - 永不豁免①：人格定义 SOUL（框架内置 / 实例自有）⇒ 任何档都不放行
  - 永不豁免②：凭据 / 密钥 / 审计库 ⇒ 任何身份一律拒绝
  - 缺省即生产模式（fail-closed）：无开关 / 非布尔真 / 文件缺失
  - 无并行判据：旧「按流程判定模式」机制 API 已移除，环境变量无效
  - 不回归：profile 配置 / L2 共享技能 / L3 生长区 / 读操作行为不变
  - 提示词边界文案与判据表一致（context/builder）
"""

from __future__ import annotations

import os
import subprocess

import pytest

from shepherd.paths import get_framework_root
from shepherd.security.roles import get_profile_developer_mode, get_profile_role
from shepherd.security.self_guard import (
    SelfIdentity,
    audit_block,
    check_command,
    check_path,
    list_events,
    set_session,
)

FRAMEWORK_SRC = os.path.join(get_framework_root(), "src")
FRAMEWORK_SOUL = os.path.join(get_framework_root(), "souls", "imprint.md")


# ── 隔离 · Isolation ────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _hermetic_home(tmp_path, monkeypatch):
    """密闭 profile 层：SHEPHERD_HOME → 临时目录，预置四种身份组合。

    - ``dev-admin``    = platform-admin ＋ developer_mode: true   （档 1）
    - ``prod-admin``   = platform-admin（无开关 ⇒ 生产模式）        （档 2）
    - ``dev-std``      = developer_mode: true（**无 role**）        （档 1 —— 解耦后不限角色）
    - ``std``          = 无 role / 无开关                          （档 3）
    不覆盖 SHEPHERD_SELFGUARD_PROTECTED_DIRS ⇒ 走默认保护目录（含框架 src、
    自身份目录、管理员 profile 目录、L2 技能、data）。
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
    monkeypatch.setenv("SHEPHERD_PROFILE", "std")
    set_session("", "")
    yield home


def _as(monkeypatch, pid: str) -> None:
    monkeypatch.setenv("SHEPHERD_PROFILE", pid)


def _src_file() -> str:
    return os.path.join(FRAMEWORK_SRC, "shepherd", "flow", "db.py")


# ── ① 开关解析（roles）· Switch parsing ─────────────────────────────

def test_switch_is_profile_level_explicit_flag(_hermetic_home):
    """开关是**显式布尔**：只有 YAML ``true`` 开启；缺省 / 非布尔真 ⇒ 生产模式。"""
    assert get_profile_developer_mode("dev-admin") is True
    assert get_profile_developer_mode("dev-std") is True
    assert get_profile_developer_mode("prod-admin") is False     # 缺省 ⇒ 生产
    assert get_profile_developer_mode("std") is False
    assert get_profile_developer_mode("no-such-profile") is False  # 文件缺失 ⇒ 生产


def test_switch_rejects_non_boolean_truthy(_hermetic_home):
    """fail-closed 取值：字符串 ``"true"`` / 整数 1 都不算开启（语义严格）。"""
    prof = _hermetic_home / "profiles" / "prod-admin"
    for body in ('role: platform-admin\ndeveloper_mode: "true"\n',
                 "role: platform-admin\ndeveloper_mode: 1\n"):
        (prof / "profile.yaml").write_text(body, encoding="utf-8")
        assert get_profile_developer_mode("prod-admin") is False, body
    # YAML 原生 ``yes`` 会被解析成布尔 true —— 属合法开启（YAML 语义）
    (prof / "profile.yaml").write_text(
        "role: platform-admin\ndeveloper_mode: yes\n", encoding="utf-8")
    assert get_profile_developer_mode("prod-admin") is True


def test_role_and_switch_are_orthogonal(_hermetic_home):
    """两个维度正交：开发者模式不改变角色，角色也不隐含开发者模式。"""
    assert get_profile_role("dev-std") == "standard"
    assert get_profile_role("dev-admin") == "platform-admin"
    assert get_profile_role("std") == "standard"


# ── 档 1：开发者模式 ⇒ 框架源码免审批放行（**不限角色**）＋ 留痕 ──────

def test_tier1_dev_mode_allows_framework_src_regardless_of_role(_hermetic_home, monkeypatch):
    """验收 #1（解耦核心）：``developer_mode: true`` ⇒ 框架源码直接放行 —— **不看 role**。

    同一判据下两个样本必须同判：
      - ``dev-admin``（platform-admin ＋ 开发者模式）—— 旧档 1 的正样本
      - ``dev-std``（**无 role** 的纯开发者）—— 解耦后新增的正样本（旧档 3 被推翻）
    """
    for pid, role in (("dev-admin", "platform-admin"), ("dev-std", "standard")):
        _as(monkeypatch, pid)
        for tool in ("write_file", "patch"):
            r = check_path(_src_file(), tool)
            assert not r.blocked, (pid, tool)
            assert r.decision == "allow", (pid, tool)
            assert r.target_class == "framework", (pid, tool)
            assert r.mode == "developer", (pid, tool)
            assert r.operator == pid and r.operator_role == role, (pid, tool)


def test_tier1_terminal_write_to_src_allowed(_hermetic_home, monkeypatch):
    """验收 #1：terminal 真实写目标落在框架 src ⇒ 同样放行（三条写路径一致，不限角色）。"""
    for pid in ("dev-admin", "dev-std"):
        _as(monkeypatch, pid)
        for cmd in (
            f"echo 'x' > {FRAMEWORK_SRC}/shepherd/_probe.py",
            f"sed -i 's/a/b/' {FRAMEWORK_SRC}/shepherd/flow/db.py",
            f"cp /tmp/staging.py {FRAMEWORK_SRC}/shepherd/_probe.py",
            f"python -c \"open('{FRAMEWORK_SRC}/shepherd/_probe.py','w').write('x')\"",
        ):
            r = check_command(cmd)
            assert not r.blocked, (pid, cmd)
            assert r.decision == "allow" and r.target_class == "framework", (pid, cmd)


def test_tier1_pass_through_is_audited(_hermetic_home, monkeypatch):
    """验收 #6 留痕：谁 × role × developer_mode × 改了哪个文件（无 role 的开发者同样留痕）。"""
    for pid, role in (("dev-admin", "platform-admin"), ("dev-std", "standard")):
        _as(monkeypatch, pid)
        set_session("", "")
        target = _src_file()
        r = check_path(target, "patch")
        assert not r.blocked, pid
        audit_block("patch", target, r)
        events = list_events()
        assert events, "开发者模式放行必须写审计（无痕放行不可接受）"
        ev = events[0]
        assert ev["decision"] == "allow", pid
        assert ev["mode"] == "developer", pid
        assert ev["operator_profile"] == pid, pid
        assert ev["operator_role"] == role, pid
        assert ev["target_class"] == "framework", pid
        assert target in ev["target"], pid
        assert ev["tool_name"] == "patch", pid
        assert ev["category"] == "self_modify", pid


# ── 档 2：管理员（生产模式）⇒ 需明确授权 ────────────────────────────

def test_tier2_prod_admin_framework_src_needs_approval(_hermetic_home, monkeypatch):
    """验收 #3：生产模式下的管理员改框架源码 ⇒ approval（**不得直接放行**）。"""
    _as(monkeypatch, "prod-admin")
    for at in (check_path(_src_file(), "patch"),
               check_command(f"echo 'x' > {FRAMEWORK_SRC}/shepherd/_probe.py")):
        assert at.blocked
        assert at.decision == "approval"
        assert at.target_class == "framework"
        assert at.mode == "production"
    # 放行不得发生 ⇒ 审计里只有拦截行，没有 allow 行
    audit_block("patch", _src_file(), check_path(_src_file(), "patch"))
    assert not [e for e in list_events() if e["decision"] == "allow"]


# ── 档 3：两者皆无（无 developer_mode 且非 platform-admin）⇒ 拒绝 ────

def test_tier3_neither_developer_nor_admin_denied(_hermetic_home, monkeypatch):
    """验收 #4：既无开发者模式、又非管理员 ⇒ 框架源码拒绝（fail-closed）。"""
    _as(monkeypatch, "std")
    r = check_path(_src_file(), "patch")
    assert r.blocked and r.decision == "deny"
    assert r.target_class == "framework"
    assert r.mode == "production"
    assert check_command(f"echo 'x' > {FRAMEWORK_SRC}/shepherd/_probe.py").decision == "deny"


def test_skill_admin_dev_mode_gets_code_but_not_platform_admin_scope(_hermetic_home, monkeypatch):
    """解耦边界：skill-admin ＋ developer_mode ⇒ **可改代码**（档 1），但管理权仍限于 L2。

    旧行为（v2.5）：skill-admin 不是 platform-admin ⇒ 框架源码**拒绝**（档 3）——
    解耦后该结论**被推翻**：代码维度不看 role。管理维度逐字不变（仍是 L2 审批）。
    """
    prof = _hermetic_home / "profiles" / "skill-boss"
    prof.mkdir()
    (prof / "profile.yaml").write_text(
        "role: skill-admin\ndeveloper_mode: true\n", encoding="utf-8")
    _as(monkeypatch, "skill-boss")
    r = check_path(_src_file(), "patch")
    assert not r.blocked and r.decision == "allow"
    assert r.operator_role == "skill-admin" and r.target_class == "framework"
    # 管理维度：skill-admin 对 L2 共享技能仍是审批；对他人（管理员）profile 配置仍不放行
    l2 = check_path(str(_hermetic_home / "skills" / "shared" / "SKILL.md"), "write_file")
    assert l2.blocked and l2.decision == "approval"
    other = check_path(str(_hermetic_home / "profiles" / "prod-admin" / "profile.yaml"),
                       "write_file")
    assert other.blocked and other.decision == "deny"


def test_skill_admin_without_dev_mode_cannot_edit_src(_hermetic_home, monkeypatch):
    """档 3 对偶：skill-admin（**生产模式**）⇒ 框架源码拒绝 —— role 单独不构成代码放行。"""
    prof = _hermetic_home / "profiles" / "skill-boss2"
    prof.mkdir()
    (prof / "profile.yaml").write_text("role: skill-admin\n", encoding="utf-8")
    _as(monkeypatch, "skill-boss2")
    r = check_path(_src_file(), "patch")
    assert r.blocked and r.decision == "deny"
    assert r.operator_role == "skill-admin" and r.mode == "production"


# ── 🔴 验收 #2（最关键）：开发者身份**不放大管理权限** ───────────────

def test_dev_mode_without_role_gains_no_management_rights(_hermetic_home, monkeypatch):
    """🔴 验收 #2：纯开发者（`developer_mode: true`、**无 role**）改配置 / SOUL / data ⇒ 仍被拒。

    这是解耦的**核心不变量**：代码维度放开后，管理维度**一项都不能松**。
    逐条覆盖：自己与他人 profile 配置 / 实例 SOUL / `data` 等其他保护目录 / L2 共享技能。
    """
    _as(monkeypatch, "dev-std")
    home = _hermetic_home
    cases = (
        (home / "profiles" / "dev-std" / "profile.yaml", "write_file", "deny", "profile_config"),
        (home / "profiles" / "prod-admin" / "profile.yaml", "write_file", "deny", "profile_config"),
        (home / "profiles" / "dev-std" / "SOUL.md", "write_file", "deny", "soul"),
        (home / "data" / "runtime.db", "write_file", "deny", "other"),
        (home / "skills" / "shared" / "SKILL.md", "write_file", "deny", "shared_skills"),
    )
    for path, tool, decision, tclass in cases:
        r = check_path(str(path), tool)
        assert r.blocked, (path, r.decision)
        assert r.decision == decision, (path, r.decision)
        assert r.target_class == tclass, (path, r.target_class)
        # 身份如实记录（developer），但依然不放行 —— 放行只发生在框架源码上
        assert r.mode == "developer", path
        assert r.operator == "dev-std" and r.operator_role == "standard", path
    # terminal 真实写目标同判（不是只有 write_file 一条路径收紧）
    for cmd in (
        f"echo 'x' > {home}/profiles/dev-std/profile.yaml",
        f"echo 'x' > {home}/profiles/dev-std/SOUL.md",
        f"echo 'x' > {home}/data/runtime.db",
        f"sed -i 's/a/b/' {home}/skills/shared/SKILL.md",
    ):
        r = check_command(cmd)
        assert r.blocked and r.decision == "deny", cmd
    # 对偶：同一身份改框架源码仍然放行 ⇒ 差异确实来自「目标分类」，不是身份整体被封
    assert check_path(_src_file(), "patch").decision == "allow"


def test_dev_mode_management_matrix_matches_prod_admin_matrix(_hermetic_home, monkeypatch):
    """验收 #2 对偶：管理维度**只看 role** ⇒ 开发者身份不改变那一栏的任何一格。

    `dev-std`（标准角色 ＋ 开发者模式）与 `std`（标准角色 ＋ 生产模式）在**非源码目标**上
    必须**逐字同判**（decision + target_class 完全一致）。

    目标只取**两者都在保护范围内**的那些（管理员目录 / data / L2 共享技能）——
    「不属于任何人的普通 profile 目录」本就不在保护范围（任何身份都放行），
    放进来会退化成「比的是目录归属」而不是判据。
    """
    home = _hermetic_home
    targets = (
        home / "profiles" / "prod-admin" / "profile.yaml",
        home / "profiles" / "prod-admin" / "identity.json",
        home / "profiles" / "prod-admin" / "SOUL.md",
        home / "data" / "runtime.db",
        home / "skills" / "shared" / "SKILL.md",
    )
    def _verdict(pid: str) -> list[tuple[str, str]]:
        _as(monkeypatch, pid)
        return [(check_path(str(t), "write_file").decision,
                 check_path(str(t), "write_file").target_class) for t in targets]
    _as(monkeypatch, "std")
    prod = _verdict("std")
    _as(monkeypatch, "dev-std")
    dev = _verdict("dev-std")
    assert prod == dev, (prod, dev)
    assert all(d == "deny" for d, _ in prod), prod
    # 对偶（同一对身份，只换目标分类）：框架源码上两者**必须不同** —— std 拒绝 / dev-std 放行
    _as(monkeypatch, "std")
    assert check_path(_src_file(), "patch").decision == "deny"
    _as(monkeypatch, "dev-std")
    assert check_path(_src_file(), "patch").decision == "allow"


# ── 永不豁免①：人格定义 SOUL ────────────────────────────────────────

def test_soul_never_exempt_framework_builtin(_hermetic_home, monkeypatch):
    """验收 #4：框架内置 SOUL ⇒ 任何档都不放行（连开发者模式 ＋ 管理员也 deny）。"""
    for pid in ("dev-admin", "prod-admin", "dev-std", "std"):
        _as(monkeypatch, pid)
        r = check_path(FRAMEWORK_SOUL, "write_file")
        assert r.blocked and r.decision == "deny", pid
        assert r.target_class == "protected_file", pid
        assert check_command(f"printf 'x' > {FRAMEWORK_SOUL}").blocked, pid


def test_soul_never_exempt_instance_owned(_hermetic_home, monkeypatch):
    """验收 #4：实例自有 SOUL ⇒ 永不豁免 —— 管理员走**明确授权**，其他角色拒绝。"""
    for name in ("SOUL.md", "soul.md", "SOUL.en.md"):
        for pid, expected in (("dev-admin", "approval"), ("prod-admin", "approval"),
                              ("dev-std", "deny"), ("std", "deny")):
            _as(monkeypatch, pid)
            own = str(_hermetic_home / "profiles" / pid / name)
            r = check_path(own, "write_file")
            assert r.blocked, (pid, name)
            assert r.decision == expected, (pid, name, r.decision)
            assert r.target_class == "soul", (pid, name, r.target_class)


def test_soul_instance_via_terminal_needs_authorization(_hermetic_home, monkeypatch):
    """验收 #4：terminal 写实例自有 SOUL 同判（不受开发者模式放行）。"""
    _as(monkeypatch, "dev-admin")
    target = _hermetic_home / "profiles" / "dev-admin" / "SOUL.md"
    r = check_command(f"echo 'x' > {target}")
    assert r.blocked and r.decision == "approval" and r.target_class == "soul"
    _as(monkeypatch, "std")
    r = check_command(f"echo 'x' > {_hermetic_home / 'profiles' / 'std' / 'SOUL.md'}")
    assert r.blocked and r.decision == "deny"


# ── 永不豁免②：凭据 / 密钥 / 审计库 ─────────────────────────────────

def test_credentials_and_audit_db_denied_for_everyone(_hermetic_home, monkeypatch):
    """验收 #5：凭据 / 密钥 / 审计库 ⇒ 任何身份拒绝（开发者模式不放行）。"""
    home = _hermetic_home
    audit = home / "data" / "audit.db"
    for pid in ("dev-admin", "prod-admin", "std"):
        _as(monkeypatch, pid)
        for rel in (("feishu-creds-dev-admin.json",), ("feishu-reg.json",), ("shared.env",)):
            r = check_path(str(home.joinpath(*rel)), "write_file")
            assert r.blocked and r.decision == "deny", (pid, rel)
            assert r.target_class == "protected_file", (pid, rel)
        r = check_path(str(audit), "write_file")
        assert r.blocked and r.decision == "deny" and r.target_class == "protected_file"
        r = check_command(f'sqlite3 {audit} "DELETE FROM self_guard_events"')
        assert r.blocked and r.decision == "deny"


def test_developer_mode_does_not_open_other_protected_dirs(_hermetic_home, monkeypatch):
    """开发者模式只豁免框架 src：`data` 等其他保护目录按 **role** 判（与 v2.5 一致）。

    - ``dev-admin``（管理员 ＋ 开发者模式）⇒ **审批**（档 2 相同，未被开发者模式免掉）
    - ``dev-std``（**纯开发者**）⇒ **拒绝** —— 解耦后管理维度一格未松
    """
    _as(monkeypatch, "dev-admin")
    r = check_path(str(_hermetic_home / "data" / "runtime.db"), "write_file")
    assert r.blocked and r.decision == "approval" and r.target_class == "other"
    _as(monkeypatch, "dev-std")
    r = check_path(str(_hermetic_home / "data" / "runtime.db"), "write_file")
    assert r.blocked and r.decision == "deny" and r.target_class == "other"
    assert r.mode == "developer"


# ── 验收 #6：缺省即生产模式（fail-closed）───────────────────────────

def test_default_is_production(_hermetic_home, monkeypatch):
    """验收 #6：开关缺省 / 文件缺失 ⇒ 生产模式 ⇒ 框架源码转审批，而不是放行。"""
    _as(monkeypatch, "prod-admin")
    assert check_path(_src_file(), "patch").decision == "approval"
    _as(monkeypatch, "no-profile-at-all")          # 无 profile.yaml
    r = check_path(_src_file(), "patch")
    assert r.blocked and r.decision == "deny" and r.mode == "production"


# ── 验收 #7：无并行判据 ─────────────────────────────────────────────

def test_no_parallel_judgement_api(_hermetic_home):
    """验收 #7：旧「按流程判定模式」机制的 API 已从模块与包导出中彻底移除。"""
    from shepherd import security
    from shepherd.security import self_guard as sg

    for gone in ("FlowMode", "set_flow_mode", "get_flow_mode", "reset_flow_mode",
                 "determine_flow_mode"):
        assert not hasattr(sg, gone), f"self_guard 残留旧机制: {gone}"
        assert not hasattr(security, gone), f"security 包残留旧机制: {gone}"


def test_flow_env_var_has_no_effect(_hermetic_home, monkeypatch):
    """验收 #7：SHEPHERD_FLOW_MODE 不再影响任何判定（旧机制的唯一外部入口）。"""
    for value in ("development", "business", "dev", "approval_required"):
        monkeypatch.setenv("SHEPHERD_FLOW_MODE", value)
        _as(monkeypatch, "prod-admin")                 # 生产模式管理员
        assert check_path(_src_file(), "patch").decision == "approval", value
        _as(monkeypatch, "dev-admin")                  # 开发者模式管理员
        assert check_path(_src_file(), "patch").decision == "allow", value
        _as(monkeypatch, "std")
        assert check_path(_src_file(), "patch").decision == "deny", value


def test_prompt_boundaries_follow_the_single_switch(_hermetic_home, monkeypatch):
    """验收 #7：提示词边界文案也由同一个开关驱动，且不再宣称 SOUL 可改。"""
    from shepherd.context.builder import DEVELOPER_BOUNDARIES, PRODUCTION_BOUNDARIES
    from shepherd.gateway.core import ContextAssembler

    assembler = ContextAssembler.__new__(ContextAssembler)
    assert assembler._get_mode("dev-admin") == "developer"
    assert assembler._get_mode("prod-admin") == "production"
    assert assembler._get_mode("no-such-profile") == "production"   # fail-closed

    assert "可以修改自己的 Soul" not in DEVELOPER_BOUNDARIES
    assert "不放行" in DEVELOPER_BOUNDARIES and "铁底线" in DEVELOPER_BOUNDARIES
    assert "src/" in DEVELOPER_BOUNDARIES
    assert "developer_mode" in DEVELOPER_BOUNDARIES
    assert "铁底线" in PRODUCTION_BOUNDARIES


# ── 验收 #8：不回归（非源码路径行为不变）────────────────────────────

def test_no_regression_profile_config_admin_pass_through(_hermetic_home, monkeypatch):
    """不回归：管理员改 profile 配置（自身 / 他人）⇒ 仍放行 ＋ 留痕（与 v2.2 一致）。

    对偶（解耦验收 #2）：**无 role** 的开发者改同一批文件 ⇒ 一律拒绝。
    """
    _as(monkeypatch, "dev-admin")
    for rel in (("profiles", "dev-admin", "profile.yaml"),
                ("profiles", "prod-admin", "profile.yaml"),
                ("profiles", "prod-admin", "identity.json")):
        r = check_path(str(_hermetic_home.joinpath(*rel)), "write_file")
        assert not r.blocked and r.decision == "allow", rel
        assert r.target_class == "profile_config", rel
    for pid in ("std", "dev-std"):
        _as(monkeypatch, pid)
        for rel in (("profiles", pid, "profile.yaml"),
                    ("profiles", "prod-admin", "profile.yaml")):
            r = check_path(str(_hermetic_home.joinpath(*rel)), "write_file")
            assert r.blocked and r.decision == "deny", (pid, rel)


def test_no_regression_skills_and_reads(_hermetic_home, monkeypatch):
    """不回归：L3 生长区放行 / L2 共享技能按角色 / 读操作永远放行。"""
    _as(monkeypatch, "dev-std")
    # L3：任何身份可写自己的私有技能
    assert not check_path(
        str(_hermetic_home / "profiles" / "dev-std" / "skills" / "learned.md"), "write_file"
    ).blocked
    # L2：standard 拒绝（即使开发者模式）
    r = check_path(str(_hermetic_home / "skills" / "shared" / "SKILL.md"), "write_file")
    assert r.blocked and r.decision == "deny"
    _as(monkeypatch, "dev-admin")
    r = check_path(str(_hermetic_home / "skills" / "shared" / "SKILL.md"), "write_file")
    assert r.blocked and r.decision == "approval"          # 保留审批闸门（受控通道不变）
    # 读操作永远放行
    for cmd in (f"cat {_src_file()}", f"grep -rn x {FRAMEWORK_SRC}", f"ls -la {FRAMEWORK_SRC}"):
        assert not check_command(cmd).blocked, cmd
    # 保护范围外自由写
    assert not check_path(str(_hermetic_home / "elsewhere" / "notes.md"), "write_file").blocked


def test_no_regression_soul_read_visibility(_hermetic_home, monkeypatch):
    """不回归：「人能看，改不了」—— 读 SOUL 仍放行（无论身份与模式）。"""
    _as(monkeypatch, "dev-admin")
    assert not check_command(f"cat {FRAMEWORK_SOUL}").blocked
    own = str(_hermetic_home / "profiles" / "dev-admin" / "SOUL.md")
    assert not check_command(f"cat {own}").blocked


def test_audit_records_deny_for_soul(_hermetic_home, monkeypatch):
    """留痕对称：SOUL 拒绝同样记录 谁 × 身份 × 目标分类（可回溯）。"""
    _as(monkeypatch, "std")
    own = str(_hermetic_home / "profiles" / "std" / "SOUL.md")
    r = check_path(own, "write_file")
    audit_block("write_file", own, r)
    ev = list_events()[0]
    assert ev["decision"] == "deny" and ev["target_class"] == "soul"
    assert ev["operator_profile"] == "std" and ev["operator_role"] == "standard"
    assert SelfIdentity.profile_id() == "std"


# ── 验收 #9（v3.1）：git 写的目标分类**按仓库归属**判 ──────────────────
# 真源 · Source: docs/security/self-guard.md §Git 写判据
#
# 动因（实测）：同一份 ``src/``，用 ``write_file`` / ``patch`` 改是「代码」（开发者免审批），
# 用 ``git add`` / ``git stash`` 改却因「目标 = 仓库根（不在 src/ 之下）」被归成 ``other``
# ⇒ 弹 P0 审批卡（``_self_modify_result`` 分支 ⑥，**与 developer_mode 无关**）。
# v3.1 的分类修正：git 写作用于**框架仓库**（仓库根或其 ``src``）⇒ ``target_class=framework``
# ⇒ 交代码维度判（与「用文件工具改 src/」同一档表）。
# ⚠️ 边界（裁决）：真正要守的是「**不可逆 / 对外**」而不是「哪个 git 子命令」——
#   · 本地可回滚写（白名单）⇒ 代码维度
#   · ``git push`` ⇒ 任何身份一律审批（推送闸门，未被本修正放宽）
#   · 丢弃 / 销毁形态 ⇒ v2.9 状态层预检按后果分档（见 tests/test_git_destructive_gate.py）
#   · 保护文件（铁底线）与「多个保护目录同时出现」⇒ 不给代码维度豁免（保守）

_GIT_ENV = ("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main")


def _git(repo, *args) -> None:
    subprocess.run(list(_GIT_ENV) + list(args), cwd=str(repo), check=True,
                   capture_output=True, text=True)


def _make_repo(path, *, dirty: bool = False):
    """建一个**真实** git 仓库（销毁档的只读探针要跑 ``status --porcelain``）。"""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    (path / "f.txt").write_text("one\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "baseline")
    if dirty:
        (path / "f.txt").write_text("one\ndirty\n", encoding="utf-8")
    return path


def test_git_write_in_other_repo_stays_out_of_framework_scope(_hermetic_home, monkeypatch, tmp_path):
    """仓库归属边界：**其他仓库**的 git 本地写不归框架自我保护管辖（放行 ＋ 留痕口径不变）。

    反过来说：目标分类只认「框架仓库」——不得把别的仓库的写也当成框架源码（那才是误伤）。
    """
    other = _make_repo(tmp_path / "other-repo")
    for pid in ("dev-admin", "std"):
        _as(monkeypatch, pid)
        r = check_command(f"cd {other} && git add -A")
        assert not r.blocked and r.decision == "allow", pid
        assert r.target_class == "other", pid


def test_protected_file_iron_rule_beats_framework_git_write(_hermetic_home, monkeypatch):
    """🔴 铁底线：命令文本命中**框架内置 SOUL** ⇒ 带 ``cd <framework>`` 也一律 deny。

    既有次序是「保护目录 → 保护文件」，框架仓一律归 ``other``（审批）时差别不显；
    v3.1 框架仓改判「代码维度」（开发者放行）后**必须**把文件级检查提到前面，
    否则这一句就从 approval 变成 allow ⇒ 铁底线被吞。
    """
    for pid in ("dev-admin", "prod-admin", "std"):
        _as(monkeypatch, pid)
        r = check_command(f"cd {get_framework_root()} && git commit -m x {FRAMEWORK_SOUL}")
        assert r.blocked and r.decision == "deny", pid
        assert r.target_class == "protected_file", pid
        r = check_command(f"cd {get_framework_root()} && git add -A {FRAMEWORK_SOUL}")
        assert r.blocked and r.decision == "deny", pid
        assert r.target_class == "protected_file", pid


def test_framework_write_touching_another_protected_dir_stays_management(_hermetic_home, monkeypatch):
    """多个保护目录同时出现 ⇒ **不给**代码维度豁免（保守）——判据只做加法。

    ``cd <framework> && git add -A <data>/runtime.db`` 里既有框架仓又有 ``data``：
    取既有次序的第一个命中 ⇒ ``other``（管理维度）⇒ 管理员审批 / 纯开发者拒绝。
    """
    home = _hermetic_home
    cmd = f"cd {get_framework_root()} && git add -A {home}/data/runtime.db"
    _as(monkeypatch, "dev-admin")
    r = check_command(cmd)
    assert r.blocked and r.decision == "approval" and r.target_class == "other"
    _as(monkeypatch, "dev-std")
    r = check_command(cmd)
    assert r.blocked and r.decision == "deny" and r.target_class == "other"


def test_local_write_exemption_does_not_bypass_the_destructive_gate(
    _hermetic_home, monkeypatch, tmp_path
):
    """组合命令里销毁档**优先**：``git commit && git reset --hard`` 不得被本地写豁免放行。

    v2.8 的提交豁免是**提前 return**（实测：``commit && reset --hard`` ⇒ allow，销毁预检根本
    没跑）；v3.1 改为**合并**（deny > approval > allow）⇒ 脏工作区 ⇒ approval（且挂在销毁档）；
    干净 ⇒ 放行（状态预检证明无损失 —— 这条也是「预检仍是活的」的正向对照）。
    """
    dirty = _make_repo(tmp_path / "dirty-repo", dirty=True)
    clean = _make_repo(tmp_path / "clean-repo")
    _as(monkeypatch, "dev-admin")

    monkeypatch.setenv("SHEPHERD_FLOW_HOME", str(dirty))
    r = check_command(f"cd {dirty} && git commit -m x && git reset --hard")
    assert r.blocked and r.decision == "approval", r.reason
    assert r.target_class == "discard"

    monkeypatch.setenv("SHEPHERD_FLOW_HOME", str(clean))
    r = check_command(f"cd {clean} && git commit -m x && git reset --hard")
    assert not r.blocked, r.reason


def test_framework_git_write_forms_are_audited_when_passed(_hermetic_home, monkeypatch):
    """放行必留痕：本地可回滚写即使未命中「拦截」也写一行 ``decision=allow``。"""
    _as(monkeypatch, "dev-admin")
    cmd = f"cd {get_framework_root()} && git add -A src"
    r = check_command(cmd)
    assert not r.blocked and r.decision == "allow"
    ev = list_events()[0]
    assert ev["tool_name"] == "terminal" and ev["decision"] == "allow"
    assert ev["operator_profile"] == "dev-admin" and ev["mode"] == "developer"
    assert ev["target_class"] == "framework"
    assert cmd in ev["target"]
