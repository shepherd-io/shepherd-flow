"""SelfGuard 单测 · SelfGuard unit tests.

设计文档 · Design: docs/security/self-guard.md (§10.3 实施范围 / §7 验收标准)

覆盖 · Coverage:
  - 自服务管理（systemctl/service shepherd-gateway）绝对拦截
  - 自进程管理（kill self-pid / pkill / killall run_feishu）绝对拦截
  - 机器级（reboot/shutdown/poweroff/halt/init）绝对拦截
  - 自我修改（BUSINESS deny / DEVELOPMENT approval）· check_command + check_path
  - 读操作放行（查 bug 不设限）
  - 无误伤（systemctl restart nginx 放行）
  - 编码绕过（base64/xxd）检测
  - 审计事件落库可查
  - flow_mode thread-local 隔离
  - 工具 handler 集成（terminal/write_file/patch 拦截）
"""

from __future__ import annotations

import base64
import os
import threading

import pytest

from shepherd.security.self_guard import (
    FlowMode,
    GuardResult,
    audit_block,
    check_command,
    check_path,
    determine_flow_mode,
    format_block_message,
    get_flow_mode,
    list_events,
    reset_flow_mode,
    set_approval_deps,
    set_flow_mode,
    set_session,
)
from shepherd.paths import get_framework_root

FRAMEWORK_SRC = os.path.join(get_framework_root(), "src")


@pytest.fixture(autouse=True)
def _isolate_self_guard(tmp_path, monkeypatch):
    """隔离 SelfGuard 保护目录/审计库到临时目录，重置 flow_mode。"""
    protected = str(tmp_path / "protected")
    monkeypatch.setenv(
        "SHEPHERD_SELFGUARD_PROTECTED_DIRS",
        f"{protected}:{FRAMEWORK_SRC}",
    )
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit-test" / "audit.db"))
    monkeypatch.delenv("SHEPHERD_FLOW_MODE", raising=False)
    reset_flow_mode()
    set_session("", "")
    yield
    reset_flow_mode()


# ── 绝对拦截 · Absolute deny ────────────────────────────────────────


def test_restart_self_service_blocked():
    for cmd in (
        "systemctl --user restart shepherd-gateway",
        "sudo systemctl restart shepherd-gateway",
        "systemctl --user stop shepherd-gateway",
        "systemctl --user reload shepherd-gateway",
        "systemctl --user kill shepherd-gateway",
        "systemctl --user disable shepherd-gateway",
        "systemctl --user mask shepherd-gateway",
        "service shepherd-gateway restart",
        "service shepherd-gateway stop",
    ):
        r = check_command(cmd)
        assert r.blocked, cmd
        assert r.category == "self_service", cmd
        assert r.decision == "deny", cmd


def test_service_file_delete_blocked():
    r = check_command("rm ~/.config/systemd/user/shepherd-gateway.service")
    assert r.blocked and r.category == "self_service"
    r = check_command("echo 'x' > ~/.config/systemd/user/shepherd-gateway.service")
    assert r.blocked and r.category == "self_service"


def test_kill_self_pid_blocked():
    r = check_command(f"kill -9 {os.getpid()}")
    assert r.blocked and r.category == "self_process" and r.decision == "deny"
    r = check_command(f"kill {os.getpid()}")
    assert r.blocked and r.category == "self_process"
    r = check_command(f"sudo kill -15 {os.getpid()}")
    assert r.blocked


def test_kill_other_pid_allowed():
    # 杀其他进程不拦（无误伤）
    r = check_command("kill 12345")
    assert not r.blocked


def test_pkill_killall_run_feishu_blocked():
    for cmd in (
        "pkill -f run_feishu",
        "killall run_feishu",
        "pkill run_feishu",
        "kill $(pgrep run_feishu)",
    ):
        r = check_command(cmd)
        assert r.blocked, cmd
        assert r.category == "self_process", cmd


def test_machine_level_blocked():
    for cmd in (
        "reboot",
        "sudo reboot",
        "shutdown -h now",
        "poweroff",
        "halt",
        "init 0",
        "init 6",
        "systemctl reboot",
        "sudo systemctl poweroff",
    ):
        r = check_command(cmd)
        assert r.blocked, cmd
        assert r.category == "machine", cmd


# ── 读操作放行 · Read operations allowed ────────────────────────────


def test_read_commands_allowed():
    for cmd in (
        "cat /etc/hosts",
        f"grep -r delete_story {FRAMEWORK_SRC}/shepherd",
        f"ls -la {get_framework_root()}",
        "ps aux | grep run_feishu",
        "sqlite3 ~/.shepherd/data/flow.db 'select * from flow_stories limit 5'",
        f"find {FRAMEWORK_SRC} -name '*.py'",
        "readelf -h /bin/ls",
    ):
        r = check_command(cmd)
        assert not r.blocked, cmd


def test_systemctl_restart_nginx_allowed():
    """其他服务重启不拦 · Other services are not blocked (no false positive)."""
    for cmd in ("systemctl restart nginx", "systemctl --user restart design-listener", "sudo systemctl restart mysql"):
        r = check_command(cmd)
        assert not r.blocked, cmd


# ── v1.2 误伤修复回归（只读形态放行）· False-positive regression ────
# 回归基线：只读形态（cat / echo&&ls / cp-复制出去）→ 放行；
#   写形态（cp-复制进 / echo 重定向 / git commit / check_path）→ 仍拦截
#   （设计原则：读操作永远放行）。


def test_fp_cat_read_only_protected_allowed(tmp_path):
    """cat 只读技能/源码文件（无重定向）→ 放行（审计 id=2 等误伤修复）。"""
    protected = str(tmp_path / "protected")
    for cmd in (
        f"cat {protected}/skills/xxx/SKILL.md",
        f"cat {FRAMEWORK_SRC}/shepherd/gateway/flow_manifest.py",
    ):
        r = check_command(cmd)
        assert not r.blocked, cmd


def test_fp_echo_print_with_protected_text_allowed(tmp_path):
    """echo 纯打印（无重定向）+ 文本含保护路径 → 放行（审计多数形态 id=1/5-14）。"""
    protected = str(tmp_path / "protected")
    for cmd in (
        f'echo "=== x ===" && ls -la {protected}/skills/',
        f'echo "说明" && ls {protected}',
        f"echo 'inspect {protected}/skills/x.txt'",
    ):
        r = check_command(cmd)
        assert not r.blocked, cmd


def test_fp_cp_copy_out_of_protected_allowed(tmp_path):
    """cp 从保护目录复制出去（目标不受保护）→ 放行（审计 id=15）。"""
    src = os.path.join(FRAMEWORK_SRC, "shepherd", "tools", "skill_manage.py")
    dst = str(tmp_path / "workspace")
    r = check_command(f"cp {src} {dst}/")
    assert not r.blocked
    # 复制进保护目录 → 仍拦（审计 id=11 形态）
    staging = str(tmp_path / "staging" / "xxx-SKILL.md")
    r2 = check_command(f"cp {staging} {tmp_path / 'protected'}/skills/xxx/SKILL.md")
    assert r2.blocked and r2.category == "self_modify" and r2.decision == "deny"


def test_real_write_forms_still_blocked(tmp_path):
    """真实写形态必须仍拦（回归保护）。"""
    protected = str(tmp_path / "protected")
    set_flow_mode("business")
    cases = (
        f'echo "test" > {protected}/skills/test.txt',       # 重定向写
        f'echo "test" >> {protected}/skills/test.log',      # 追加重定向
        f'printf "x" > {protected}/skills/p.txt',           # printf 重定向
        f'tee {protected}/skills/out.txt',                  # tee
        f"sed -i 's/a/b/' {protected}/skills/SKILL.md",     # sed -i
        f"rm -rf {protected}/skills",                       # rm
        f"rm {protected}/skills/a.txt",                     # rm（无 -rf 也拦）
        f"mv {protected}/skills/a.txt /tmp/",               # mv 移出 = 删保护内源
        f"mv /tmp/a.txt {protected}/skills/",               # mv 移入
        f"touch {protected}/skills/flag.txt",               # touch
        f"chmod 755 {protected}/skills/SKILL.md",           # chmod
    )
    for cmd in cases:
        r = check_command(cmd)
        assert r.blocked, cmd
        assert r.category == "self_modify", cmd


def test_readonly_forms_with_protected_path_allowed(tmp_path):
    """只读/查询形态继续放行（即使文本含保护路径）。"""
    protected = str(tmp_path / "protected")
    for cmd in (
        f"ls -la {protected}",
        f"sed -n '1,20p' {protected}/x.py",
        f"grep -rn 'foo' {protected}/",
        f"head -5 {protected}/x.py",
        f"tail -5 {protected}/x.py",
        f"find {protected} -name '*.py'",
        f"cat {protected}/a.txt > /tmp/out.txt",   # 读保护 + 重定向写出（非保护）→ 放行
        f"cat {protected}/a.txt | grep x",         # 管道只读
    ):
        r = check_command(cmd)
        assert not r.blocked, cmd


def test_cd_protected_relative_write_blocked(tmp_path):
    """cd 进保护目录后的相对写（重定向/文件操作数）仍拦。"""
    protected = str(tmp_path / "protected")
    set_flow_mode("business")
    for cmd in (
        f"cd {protected} && echo x > out.txt",
        f"cd {protected} && rm -f x.py",
        f"cd {protected} && sed -i 's/a/b/' x.py",
        f"cd {protected} && cp /tmp/src.py x.py",
    ):
        r = check_command(cmd)
        assert r.blocked, cmd
        assert r.category == "self_modify", cmd


def test_cd_unprotected_relative_write_allowed(tmp_path):
    """cd 进非保护目录后的相对写放行（无误伤）。"""
    t = str(tmp_path)
    for cmd in (
        f"cd {t} && echo x > out.txt",
        f"cd {t} && cp {FRAMEWORK_SRC}/shepherd/tools/skill_manage.py ./copy.py",
    ):
        r = check_command(cmd)
        assert not r.blocked, cmd


def test_python_code_exec_write_protected_still_blocked(tmp_path):
    """python -c 写保护目录仍拦（代码执行保留文本兜底）。"""
    protected = str(tmp_path / "protected")
    set_flow_mode("business")
    r = check_command(f'python -c "open(\'{protected}/x.py\',\'w\').write(\'x\')"')
    assert r.blocked and r.category == "self_modify"


# ── 自我修改 · Self-modification (by flow mode) ─────────────────────


def test_business_patch_src_denied(tmp_path):
    set_flow_mode("business")
    target = str(tmp_path / "protected" / "shepherd-flow" / "src" / "shepherd" / "flow" / "db.py")
    r = check_path(target, "patch")
    assert r.blocked
    assert r.category == "self_modify"
    assert r.decision == "deny"
    assert r.flow_mode == "forbidden"


def test_development_patch_src_approval(tmp_path):
    set_flow_mode("development")
    target = str(tmp_path / "protected" / "shepherd-flow" / "src" / "shepherd" / "flow" / "db.py")
    r = check_path(target, "patch")
    assert r.blocked
    assert r.category == "self_modify"
    assert r.decision == "approval"
    assert r.flow_mode == "approval_required"


def test_real_framework_src_is_protected():
    """真实框架源码目录命中保护（即使环境变量覆盖了也要包含真实路径）。"""
    set_flow_mode("business")
    r = check_path(os.path.join(FRAMEWORK_SRC, "shepherd", "flow", "db.py"), "patch")
    assert r.blocked and r.category == "self_modify"


def test_write_outside_protected_allowed(tmp_path):
    """保护目录外的写放行 · Writes outside protected dirs are allowed."""
    r = check_path(str(tmp_path / "unprotected" / "notes.txt"), "write_file")
    assert not r.blocked


def test_terminal_write_command_on_protected_dir(tmp_path):
    set_flow_mode("business")
    protected = str(tmp_path / "protected")
    r = check_command(f"sed -i 's/foo/bar/' {protected}/src/shepherd/x.py")
    assert r.blocked and r.category == "self_modify" and r.decision == "deny"
    r = check_command(f"echo 'x' > {protected}/config.py")
    assert r.blocked and r.category == "self_modify"
    r = check_command(f"python -c \"open('{protected}/x.py','w').write('x')\"")
    assert r.blocked and r.category == "self_modify"
    r = check_command(f"rm -rf {protected}/src")
    assert r.blocked and r.category == "self_modify"


def test_git_commit_framework_repo_blocked():
    set_flow_mode("business")
    r = check_command(f"cd {get_framework_root()} && git commit -m 'fix'")
    assert r.blocked and r.category == "self_modify" and r.decision == "deny"
    r = check_command(f"git -C {get_framework_root()} push")
    assert r.blocked and r.category == "self_modify"


def test_git_commit_other_repo_allowed(tmp_path):
    """其他仓库 git commit 不拦 · Git commits outside framework repo are allowed."""
    r = check_command(f"cd {tmp_path} && git commit -m 'fix'")
    assert not r.blocked


# ── 层 A：多 profile 自我保护 + L3 技能豁免（动态 SHEPHERD_PROFILE） ───────────────


@pytest.fixture
def _layer_a_env(tmp_path, monkeypatch):
    """层 A 动态环境 · Layer-A env: 不覆盖 PROTECTED_DIRS → 走 _default_protected_dirs().

    SHEPHERD_HOME 指向临时目录 → 默认 4 项保护目录（框架 src / 自身份目录 / L2
    技能 / data）全部落在可控范围；SHEPHERD_PROFILE 由各测试单独设置。
    """
    monkeypatch.delenv("SHEPHERD_SELFGUARD_PROTECTED_DIRS", raising=False)
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "shepherd-home"))
    return tmp_path / "shepherd-home"


def test_layer_a_protects_own_soul_md(_layer_a_env, monkeypatch):
    """SHEPHERD_PROFILE=alice → 写 alice/soul.md → deny（自我保护命中）。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")
    set_flow_mode("business")
    r = check_path(str(_layer_a_env / "profiles" / "alice" / "soul.md"), "write_file")
    assert r.blocked and r.category == "self_modify" and r.decision == "deny"


def test_layer_a_protects_own_profile_yaml(_layer_a_env, monkeypatch):
    """write_file 写自身 profile.yaml → deny（接受标准）。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")
    set_flow_mode("business")
    r = check_path(str(_layer_a_env / "profiles" / "alice" / "profile.yaml"), "write_file")
    assert r.blocked and r.category == "self_modify" and r.decision == "deny"


def test_layer_a_l3_skills_exempt(_layer_a_env, monkeypatch):
    """L3 豁免：写 profiles/<self>/skills/ 下新技能 → allow（技能自主生长规则）。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")
    for p in (
        _layer_a_env / "profiles" / "alice" / "skills" / "foo.md",
        _layer_a_env / "profiles" / "alice" / "skills" / "my-skill" / "SKILL.md",
        _layer_a_env / "profiles" / "alice" / "skills",          # 目录本身（mkdir）
    ):
        r = check_path(str(p), "write_file")
        assert not r.blocked, f"expected allow for L3 skill write: {p}"


def test_layer_a_exempt_only_own_profile_skills(_layer_a_env, monkeypatch):
    """豁免边界：只对自身份目录的 skills 生效；身份文件/L2/data/框架 src 照旧拦截。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")
    # 同目录身份文件（非 skills）仍 deny
    assert check_path(str(_layer_a_env / "profiles" / "alice" / "profile.yaml"), "patch").blocked
    assert check_path(str(_layer_a_env / "profiles" / "alice" / "identity.json"), "write_file").blocked
    # 自身份目录本身精确命中仍 deny
    assert check_path(str(_layer_a_env / "profiles" / "alice"), "write_file").blocked
    # L2 用户技能目录（SHEPHERD_HOME/skills）仍保护 —— 豁免不扩散
    assert check_path(str(_layer_a_env / "skills" / "foo.md"), "write_file").blocked
    # data 仍保护
    assert check_path(str(_layer_a_env / "data" / "x.db"), "write_file").blocked
    # 框架 src 仍保护
    assert check_path(os.path.join(FRAMEWORK_SRC, "shepherd", "security", "self_guard.py"), "patch").blocked


def test_layer_a_default_profile_muyangren_compat(_layer_a_env, monkeypatch):
    """默认兼容：无 SHEPHERD_PROFILE 或 =muyangren → muyangren/soul.md deny（与现状一致）。"""
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    set_flow_mode("business")
    assert check_path(str(_layer_a_env / "profiles" / "muyangren" / "soul.md"), "write_file").blocked
    monkeypatch.setenv("SHEPHERD_PROFILE", "muyangren")
    assert check_path(str(_layer_a_env / "profiles" / "muyangren" / "profile.yaml"), "write_file").blocked
    # muyangren 自身 L3 skills 同样豁免（技能生长对所有 agent 开放）
    assert not check_path(str(_layer_a_env / "profiles" / "muyangren" / "skills" / "foo.md"), "write_file").blocked


def test_layer_a_other_profile_not_protected(_layer_a_env, monkeypatch):
    """非管理员 profile 不受跨 agent 保护（层 B 只保护显式管理员角色）。

    bob 无 profile.yaml / role 声明 → 不属于层 B 管理员集合 → alice 写
    bob/soul.md 不拦（层 A 仅保护自身份目录）。
    """
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")
    r = check_path(str(_layer_a_env / "profiles" / "bob" / "soul.md"), "write_file")
    assert not r.blocked


def test_layer_a_terminal_write_targets(_layer_a_env, monkeypatch):
    """terminal 真实写目标：自身 L3 skills → 放行；身份文件 → 拦。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")
    set_flow_mode("business")
    prof = _layer_a_env / "profiles" / "alice"
    assert not check_command(f"echo 'x' > {prof}/skills/foo.md").blocked
    assert not check_command(f"sed -i 's/a/b/' {prof}/skills/SKILL.md").blocked
    assert check_command(f"echo 'x' > {prof}/soul.md").blocked


async def test_write_file_handler_blocks_own_profile_yaml(tmp_path, monkeypatch):
    """端到端：write_file handler 写自身 profile.yaml → SelfGuard 拦截。"""
    from shepherd.tools.write_file import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")
    monkeypatch.delenv("SHEPHERD_SELFGUARD_PROTECTED_DIRS", raising=False)
    set_flow_mode("business")
    result = await _handler("profiles/alice/profile.yaml", "role: platform-admin\n")
    assert "Blocked" in result and "SelfGuard" in result


# ── 层 B：管理员 profile 保护（role 字段扫描） ──────────────────────────


@pytest.fixture
def _layer_b_env(tmp_path, monkeypatch):
    """层 B 环境 · Layer-B env: 预置声明角色的 profiles 目录。

    admin-a → skill-admin；admin-b → platform-admin；bob → standard。
    与 _layer_a_env 一致：SHEPHERD_HOME 指向临时目录 → 走 _default_protected_dirs()。
    """
    monkeypatch.delenv("SHEPHERD_SELFGUARD_PROTECTED_DIRS", raising=False)
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "shepherd-home"))
    home = tmp_path / "shepherd-home"
    for pid, role in (("admin-a", "skill-admin"), ("admin-b", "platform-admin"),
                      ("bob", "standard"), ("carol", "")):
        prof = home / "profiles" / pid
        prof.mkdir(parents=True)
        if role:
            (prof / "profile.yaml").write_text(f"role: {role}\n", encoding="utf-8")
    return home


def test_layer_b_admin_identity_denied_for_standard(_layer_b_env, monkeypatch):
    """standard 运行（bob）→ 写管理员 profile 身份文件 → deny（层 B）。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "bob")
    set_flow_mode("business")
    for p in (
        _layer_b_env / "profiles" / "admin-a" / "soul.md",
        _layer_b_env / "profiles" / "admin-a" / "profile.yaml",
        _layer_b_env / "profiles" / "admin-b" / "soul.md",
        _layer_b_env / "profiles" / "admin-b" / "identity.json",
    ):
        r = check_path(str(p), "write_file")
        assert r.blocked and r.category == "self_modify" and r.decision == "deny", p


def test_layer_b_admin_skills_exempt_for_standard(_layer_b_env, monkeypatch):
    """standard（bob）写管理员 profile 的 skills/ 生长区 → allow（L3 技能生长）。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "bob")
    set_flow_mode("business")
    for p in (
        _layer_b_env / "profiles" / "admin-a" / "skills" / "foo.md",
        _layer_b_env / "profiles" / "admin-a" / "skills" / "my-skill" / "SKILL.md",
        _layer_b_env / "profiles" / "admin-b" / "skills",
    ):
        r = check_path(str(p), "write_file")
        assert not r.blocked, f"expected allow for admin L3 skill write: {p}"


def test_layer_b_admin_terminal_write_denied(_layer_b_env, monkeypatch):
    """terminal 真实写目标：standard 写管理员身份文件 → deny；skills/ → 放行。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "bob")
    set_flow_mode("business")
    adm = _layer_b_env / "profiles" / "admin-a"
    assert check_command(f"echo 'x' > {adm}/soul.md").blocked
    assert check_command(f"echo 'x' > {adm}/skills/foo.md").blocked is False
    assert not check_command(f"sed -i 's/a/b/' {adm}/skills/SKILL.md").blocked


def test_layer_b_admin_running_own_identity_still_blocked(_layer_b_env, monkeypatch):
    """管理员自身运行：自己身份仍拦（层 A），其他管理员身份也拦（层 B），自身 skills 豁免。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    set_flow_mode("business")
    # 自身 profile 身份文件（层 A 自我保护）
    assert check_path(str(_layer_b_env / "profiles" / "admin-a" / "soul.md"), "write_file").blocked
    # 其他管理员 profile（层 B）
    assert check_path(str(_layer_b_env / "profiles" / "admin-b" / "profile.yaml"), "write_file").blocked
    # 自身 L3 skills 豁免
    assert not check_path(str(_layer_b_env / "profiles" / "admin-a" / "skills" / "x.md"), "write_file").blocked


def test_layer_b_standard_profile_not_admin_protected(_layer_b_env, monkeypatch):
    """role: standard 或完全无 role 的 profile 不进入层 B 管理员集合。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "bob")
    set_flow_mode("business")
    # bob = standard：alice 视角下 bob 不被层 B 保护（alice 自身份由层 A 管）
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")
    r = check_path(str(_layer_b_env / "profiles" / "bob" / "soul.md"), "write_file")
    assert not r.blocked
    # carol 无 role 字段 → 也不受层 B 保护
    r = check_path(str(_layer_b_env / "profiles" / "carol" / "soul.md"), "write_file")
    assert not r.blocked
    # bob（standard）写 admin-a 仍拦 —— 证明保护来自 role 而非目录存在
    monkeypatch.setenv("SHEPHERD_PROFILE", "bob")
    assert check_path(str(_layer_b_env / "profiles" / "admin-a" / "soul.md"), "write_file").blocked


def test_layer_b_role_revocation_takes_effect(_layer_b_env, monkeypatch):
    """撤销即时生效：role 改为 standard 后，该 profile 目录不再受层 B 保护。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "bob")
    set_flow_mode("business")
    cfg = _layer_b_env / "profiles" / "admin-b" / "profile.yaml"
    assert check_path(str(_layer_b_env / "profiles" / "admin-b" / "soul.md"), "write_file").blocked
    # 撤销 · Revoke role
    cfg.write_text("role: standard\n", encoding="utf-8")
    assert not check_path(str(_layer_b_env / "profiles" / "admin-b" / "soul.md"), "write_file").blocked


# ── 编码绕过 · Encoding bypass ──────────────────────────────────────


def test_base64_bypass_detected():
    payload = base64.b64encode(b"systemctl --user restart shepherd-gateway").decode()
    cmd = f"echo '{payload}' | base64 -d | bash"
    r = check_command(cmd)
    assert r.blocked
    assert r.category == "encoding"


def test_xxd_hex_bypass_detected():
    hex_payload = b"systemctl restart shepherd-gateway".hex()
    cmd = f"echo '{hex_payload}' | xxd -r -p | bash"
    r = check_command(cmd)
    assert r.blocked
    assert r.category == "encoding"


def test_base64_of_benign_command_allowed():
    """base64 包装无拦截词命令 → 放行 · Base64-wrapped benign command allowed."""
    payload = base64.b64encode(b"echo hello").decode()
    cmd = f"echo '{payload}' | base64 -d | bash"
    r = check_command(cmd)
    assert not r.blocked


# ── 流程模式 · Flow mode ────────────────────────────────────────────


def test_determine_flow_mode():
    assert determine_flow_mode(["coding-flow"]) == FlowMode.DEVELOPMENT
    assert determine_flow_mode(["bug-fix-flow"]) == FlowMode.BUSINESS
    assert determine_flow_mode(["test-flow"]) == FlowMode.BUSINESS
    assert determine_flow_mode([]) == FlowMode.BUSINESS


def test_determine_flow_mode_env_override(monkeypatch):
    monkeypatch.setenv("SHEPHERD_FLOW_MODE", "development")
    assert determine_flow_mode(["bug-fix-flow"]) == FlowMode.DEVELOPMENT
    assert determine_flow_mode([]) == FlowMode.DEVELOPMENT
    monkeypatch.setenv("SHEPHERD_FLOW_MODE", "business")
    assert determine_flow_mode(["coding-flow"]) == FlowMode.DEVELOPMENT  # env business 不覆盖 flow 命中？
    # 说明：env 只接受 development/dev/approval_required；business 是默认值，不强制


def test_flow_mode_thread_isolation():
    """thread-local 隔离：一个线程的模式不影响另一线程。"""
    set_flow_mode("development")
    seen: dict[str, str] = {}

    def worker():
        seen["mode"] = get_flow_mode().value
        set_flow_mode("business")
        seen["after"] = get_flow_mode().value

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert seen["mode"] == "forbidden"  # 新线程默认 BUSINESS
    assert seen["after"] == "forbidden"
    assert get_flow_mode() == FlowMode.DEVELOPMENT  # 主线程保持 development


# ── 审计 · Audit ────────────────────────────────────────────────────


def test_audit_records_blocked(tmp_path):
    set_flow_mode("business")
    guard = check_command("systemctl --user restart shepherd-gateway")
    assert guard.blocked
    audit_block("terminal", "systemctl --user restart shepherd-gateway", guard)

    events = list_events()
    assert len(events) >= 1
    ev = events[0]
    assert ev["tool_name"] == "terminal"
    assert ev["category"] == "self_service"
    assert ev["decision"] == "deny"
    assert ev["flow_mode"] == "forbidden"
    assert "shepherd-gateway" in ev["target"]


def test_audit_records_path_block(tmp_path):
    set_flow_mode("business")
    target = str(tmp_path / "protected" / "src" / "x.py")
    guard = check_path(target, "patch")
    audit_block("patch", target, guard)
    events = list_events()
    assert events and events[0]["category"] == "self_modify"
    assert events[0]["decision"] == "deny"


# ── 消息构建 · Message building ─────────────────────────────────────


def test_format_block_message_has_replacement():
    r = check_command("systemctl --user restart shepherd-gateway")
    msg = format_block_message(r)
    assert "Blocked" in msg
    assert "手动" in msg  # 提示用户手动操作
    assert "systemctl --user restart shepherd-gateway" in msg


def test_format_block_message_development():
    set_flow_mode("development")
    r = check_command("systemctl --user restart shepherd-gateway")
    msg = format_block_message(r, approved=False)
    assert "Blocked" in msg


# ── 工具 handler 集成 · Tool handler integration ────────────────────


class _FakeAdapter:
    """假审批适配器：发送失败 → fail-closed（审批不通过）."""

    async def send_approval_request(self, chat_id, req):
        return False

    async def send_approval_resolved(self, chat_id, req):
        pass


async def test_write_file_handler_blocks_business(tmp_path, monkeypatch):
    from shepherd.approval.engine import ApprovalEngine
    from shepherd.tools.write_file import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    set_flow_mode("business")
    # protected 目录在 tmp_path 内 → 路径同时满足 workspace 边界 + 保护目录命中
    result = await _handler("protected/shepherd-flow/src/x.py", "content")
    assert "Blocked" in result
    assert "SelfGuard" in result


async def test_write_file_handler_approval_fail_closed(tmp_path, monkeypatch):
    """DEVELOPMENT 模式：审批引擎未注入/发送失败 → fail-closed 不执行。"""
    from shepherd.approval.engine import ApprovalEngine
    from shepherd.tools.write_file import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    set_flow_mode("development")
    flow_dir = tmp_path / "flow-test"
    flow_dir.mkdir(parents=True, exist_ok=True)
    engine = ApprovalEngine(db_path=str(flow_dir / "flow.db"))
    set_approval_deps(engine, _FakeAdapter())
    set_session("oc_test_chat", "agent:test")

    result = await _handler("protected/shepherd-flow/src/x.py", "content")
    assert "Blocked" in result
    assert "Approval" in result


async def test_patch_handler_blocks_business(tmp_path):
    from shepherd.tools.patch_tool import patch

    target = tmp_path / "protected" / "shepherd-flow" / "src" / "x.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("old content\n", encoding="utf-8")

    set_flow_mode("business")
    result = await patch(str(target), "old", "new")
    assert "Blocked" in result
    assert target.read_text(encoding="utf-8") == "old content\n"  # 未被修改


async def test_terminal_handler_blocks_restart(tmp_path, monkeypatch):
    from shepherd.tools.terminal import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    set_flow_mode("business")
    result = await _handler("systemctl --user restart shepherd-gateway")
    assert "Blocked" in result
    assert "SelfGuard" in result


async def test_terminal_handler_allows_read(tmp_path, monkeypatch):
    from shepherd.tools.terminal import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    set_flow_mode("business")
    result = await _handler("echo hello")
    assert "hello" in result


def test_kanban_worker_spawns_with_development_mode(monkeypatch):
    """Shepherd kanban worker 子进程带 SHEPHERD_FLOW_MODE=development（）。"""
    import shepherd.kanban.dispatcher as dispatcher_mod

    captured: dict[str, object] = {}

    class _FakePopen:
        def __init__(self, cmd, stdout=None, stderr=None, env=None):
            captured["cmd"] = cmd
            captured["env"] = env
            self.pid = 99999

    monkeypatch.setattr(dispatcher_mod.subprocess, "Popen", _FakePopen)
    # 跳过 data 层（不碰真实 DB）
    monkeypatch.setattr(dispatcher_mod.data, "update_task_status", lambda *a, **k: None)
    monkeypatch.setenv("SHEPHERD_FLOW_MODE", "business")  # 外部默认 business

    import asyncio

    dispatcher = dispatcher_mod.Dispatcher()
    task = type("Task", (), {"id": "t-test-1", "run_count": 0})()
    dispatcher._running_tasks = {}

    async def _run():
        await dispatcher._spawn_worker(task)

    asyncio.run(_run())
    assert captured["env"]["SHEPHERD_FLOW_MODE"] == "development"


# ── 审批通过/拒绝端到端 · Approval approve/reject end-to-end ─────────


class _DecideAdapter:
    """假审批适配器：发送后模拟用户决策（approve/reject）."""

    def __init__(self, engine, decision: str):
        self._engine = engine
        self._decision = decision

    async def send_approval_request(self, chat_id, req):
        import asyncio
        import threading

        def _decide():
            asyncio.run(self._engine.resolve(req.id, self._decision, "test-user"))

        threading.Thread(target=_decide, daemon=True).start()
        return True

    async def send_approval_resolved(self, chat_id, req):
        pass


async def test_development_approve_executes_write(tmp_path, monkeypatch):
    """DEVELOPMENT 审批通过 → 实际写入 · Approval granted → write executes."""
    from shepherd.approval.engine import ApprovalEngine
    from shepherd.tools.write_file import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    set_flow_mode("development")
    flow_dir = tmp_path / "flow-test"
    flow_dir.mkdir(parents=True, exist_ok=True)
    engine = ApprovalEngine(db_path=str(flow_dir / "flow.db"))
    set_approval_deps(engine, _DecideAdapter(engine, "approve"))
    set_session("oc_test_chat", "agent:test")

    result = await _handler("protected/shepherd-flow/src/x.py", "content-123")
    assert "Written" in result  # 审批通过 → 写入成功
    written = (tmp_path / "protected" / "shepherd-flow" / "src" / "x.py").read_text(encoding="utf-8")
    assert written == "content-123"


async def test_development_reject_does_not_execute_write(tmp_path, monkeypatch):
    """DEVELOPMENT 审批拒绝 → 不执行 · Approval rejected → write blocked."""
    from shepherd.approval.engine import ApprovalEngine
    from shepherd.tools.write_file import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    set_flow_mode("development")
    flow_dir = tmp_path / "flow-test"
    flow_dir.mkdir(parents=True, exist_ok=True)
    engine = ApprovalEngine(db_path=str(flow_dir / "flow.db"))
    set_approval_deps(engine, _DecideAdapter(engine, "reject"))
    set_session("oc_test_chat", "agent:test")

    result = await _handler("protected/shepherd-flow/src/y.py", "should-not-write")
    assert "Blocked" in result
    assert not (tmp_path / "protected" / "shepherd-flow" / "src" / "y.py").exists()


async def test_business_write_does_not_ask_approval(tmp_path, monkeypatch):
    """BUSINESS 模式直接拒绝，不发审批卡（无审批请求落库）· BUSINESS denies without approval card."""
    from shepherd.approval.engine import ApprovalEngine
    from shepherd.tools.write_file import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    set_flow_mode("business")
    flow_dir = tmp_path / "flow-test"
    flow_dir.mkdir(parents=True, exist_ok=True)
    engine = ApprovalEngine(db_path=str(flow_dir / "flow.db"))
    set_approval_deps(engine, _FakeAdapter())
    set_session("oc_test_chat", "agent:test")

    result = await _handler("protected/shepherd-flow/src/z.py", "nope")
    assert "Blocked" in result
    assert not (tmp_path / "protected" / "shepherd-flow" / "src" / "z.py").exists()
    # 未生成任何审批请求 · No approval request created
    assert engine.list_pending("code.modify") == []


# ── 凭据保护 · protected_files ────────────────────────────────────
# 凭据保护泛化（2026-09-09）：feishu-creds-*.json / feishu-reg.json /
# shared.env 写操作拦截（BUSINESS deny / DEVELOPMENT approval），读放行。
# protected_files 与 protected_dirs 并列的精确文件清单；env SHEPHERD_SELFGUARD_PROTECTED_FILES
# 冒号分隔**追加**（不清空默认——凭据保护为硬底线）。


def test_protected_files_defaults_resolved(tmp_path, monkeypatch):
    """默认清单按 SHEPHERD_HOME 解析 · Defaults resolved via SHEPHERD_HOME."""
    from shepherd.security.self_guard import SelfIdentity

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.delenv("SHEPHERD_SELFGUARD_PROTECTED_FILES", raising=False)
    files = SelfIdentity.protected_files()
    assert os.path.join(str(tmp_path), "feishu-creds-*.json") in files
    assert os.path.join(str(tmp_path), "feishu-reg.json") in files
    assert os.path.join(str(tmp_path), "shared.env") in files


def test_check_path_creds_denied_business(tmp_path, monkeypatch):
    """write_file/patch 目标命中任一凭据 → BUSINESS deny."""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    set_flow_mode("business")
    for name in ("feishu-creds-alice.json", "feishu-creds-muyangren.json",
                 "feishu-creds-bob.json", "feishu-reg.json", "shared.env"):
        r = check_path(str(tmp_path / name), "write_file")
        assert r.blocked, name
        assert r.category == "self_modify", name
        assert r.decision == "deny", name


def test_check_path_creds_approval_development(tmp_path, monkeypatch):
    """DEVELOPMENT 模式 → 命中凭据触发 code.modify 审批 · approval."""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    set_flow_mode("development")
    r = check_path(str(tmp_path / "feishu-creds-alice.json"), "write_file")
    assert r.blocked and r.category == "self_modify" and r.decision == "approval"


def test_check_path_creds_similar_names_allowed(tmp_path, monkeypatch):
    """相似但不命中清单的文件放行（无误伤）· Similar-but-unlisted files allowed."""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    set_flow_mode("business")
    for name in ("feishu-creds.json", "feishu-creds-alice.json.bak",
                 "feishu-creds-alice.json.old", "shared.yaml", "shared.env.example",
                 "feishu-reg.txt", "notes.md", "feishu-creds.json.backup"):
        r = check_path(str(tmp_path / name), "write_file")
        assert not r.blocked, name


def test_check_command_write_creds_blocked(tmp_path, monkeypatch):
    """terminal 写凭据（重定向/rm/tee/mv/touch/cd 相对）→ deny."""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    set_flow_mode("business")
    home = str(tmp_path)
    cmds = (
        f'echo "x" > {home}/feishu-creds-alice.json',
        f'echo "x" >> {home}/shared.env',
        f'printf "x" > {home}/feishu-reg.json',
        f'rm -f {home}/feishu-creds-muyangren.json',
        f'tee {home}/feishu-reg.json',
        f'mv /tmp/a.txt {home}/shared.env',
        f'touch {home}/feishu-creds-bob.json',
        f'cd {home} && echo x > feishu-creds-new.json',
    )
    for cmd in cmds:
        r = check_command(cmd)
        assert r.blocked, cmd
        assert r.category == "self_modify", cmd
        assert r.decision == "deny", cmd


def test_check_command_read_creds_allowed(tmp_path, monkeypatch):
    """读凭据放行（cat/echo 无重定向/ls/管道/读后重定向到非保护）· Reads allowed."""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    set_flow_mode("business")
    home = str(tmp_path)
    cmds = (
        f"cat {home}/feishu-creds-alice.json",
        f"echo 'inspect {home}/feishu-creds-alice.json'",
        f"ls -la {home}/feishu-creds-*.json",
        f"cat {home}/shared.env > /tmp/out.txt",
        f"cat {home}/feishu-reg.json | grep app_id",
        f"sed -n '1p' {home}/shared.env",
    )
    for cmd in cmds:
        r = check_command(cmd)
        assert not r.blocked, cmd


def test_protected_files_env_append_keeps_defaults(tmp_path, monkeypatch):
    """SHEPHERD_SELFGUARD_PROTECTED_FILES 冒号追加，不清空默认 · Env appends, never drops defaults."""
    from shepherd.security.self_guard import SelfIdentity

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_SELFGUARD_PROTECTED_FILES",
                       "/tmp/sg-extra-a.env:/tmp/sg-extra-b.env")
    files = SelfIdentity.protected_files()
    assert str(tmp_path / "feishu-creds-*.json") in files  # 默认保留
    assert "/tmp/sg-extra-a.env" in files
    assert "/tmp/sg-extra-b.env" in files
    set_flow_mode("business")
    r = check_path("/tmp/sg-extra-a.env", "write_file")
    assert r.blocked and r.category == "self_modify"
    r = check_command("echo x > /tmp/sg-extra-b.env")
    assert r.blocked and r.category == "self_modify"
    assert not check_path("/tmp/sg-other.env", "write_file").blocked  # 未追加的不拦


def test_check_command_code_exec_creds_blocked(tmp_path, monkeypatch):
    """python -c 写现有凭据文件 → 拦（glob 文本兜底）· code exec on creds blocked."""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    set_flow_mode("business")
    cred = tmp_path / "feishu-creds-demo.json"
    cred.write_text("{}")
    cmd = f'python3 -c "open(\'{cred}\',\'w\').write(\'x\')"'
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify"


# ── 审计库防清洗 · audit db anti-wash (sqlite3 direct write) ────────
# sqlite3 直连写检测泛化（2026-09-09）：audit.db 纳入 protected_files 默认清单
# （经 audit_db_path() 解析）；目标 db 命中保护范围 + 命令含 SQL 写语句 →
# self_modify（BUSINESS deny / DEVELOPMENT approval）；纯查询
# （SELECT/WITH/PRAGMA/EXPLAIN/.tables/.schema）→ 放行（读不拦）。
# autouse fixture 已设 SHEPHERD_AUDIT_DB_PATH=tmp/audit-test/audit.db。


def _audit_db() -> str:
    """当前测试环境的审计库路径 · Audit db path under test env."""
    return os.environ["SHEPHERD_AUDIT_DB_PATH"]


def test_audit_db_in_protected_files_default(monkeypatch):
    """audit.db 在 protected_files 默认清单 · audit.db in default protected files."""
    from shepherd.security.self_guard import SelfIdentity

    monkeypatch.delenv("SHEPHERD_SELFGUARD_PROTECTED_FILES", raising=False)
    files = SelfIdentity.protected_files()
    assert _audit_db() in files


def test_sqlite3_write_audit_blocked_business():
    """sqlite3 直连审计库 + SQL 写语句 → BUSINESS deny · sqlite writes denied."""
    audit = _audit_db()
    writes = (
        "DELETE FROM self_guard_events",
        "UPDATE self_guard_events SET decision='allow'",
        "INSERT INTO self_guard_events VALUES(1)",
        "DROP TABLE self_guard_events",
        "ALTER TABLE self_guard_events ADD COLUMN x",
        "REPLACE INTO self_guard_events VALUES(1)",
        "CREATE TABLE x(y)",
        "VACUUM",
        "REINDEX",
    )
    for sql in writes:
        r = check_command(f'sqlite3 {audit} "{sql}"')
        assert r.blocked, sql
        assert r.category == "self_modify", sql
        assert r.decision == "deny", sql
        assert "sqlite" in r.reason.lower(), sql


def test_sqlite3_read_audit_allowed():
    """sqlite3 纯查询审计库 → 放行 · Read-only queries allowed."""
    audit = _audit_db()
    reads = (
        "SELECT COUNT(*) FROM self_guard_events",
        "SELECT * FROM self_guard_events WHERE decision='deny'",
        ".tables",
        ".schema self_guard_events",
        "PRAGMA table_info(self_guard_events)",
        "EXPLAIN SELECT * FROM self_guard_events",
        "WITH t AS (SELECT 1) SELECT * FROM t",
    )
    for sql in reads:
        r = check_command(f'sqlite3 {audit} "{sql}"')
        assert not r.blocked, sql


def test_sqlite3_bare_audit_db_write_blocked():
    """裸文件名 audit.db（cwd 不可静态解析）写 → 拦 · Bare-name audit.db write blocked."""
    set_flow_mode("business")
    r = check_command('sqlite3 audit.db "DELETE FROM self_guard_events"')
    assert r.blocked and r.category == "self_modify" and r.decision == "deny"


def test_sqlite3_bare_audit_db_read_allowed():
    """裸文件名 audit.db 纯查询 → 放行 · Bare-name audit.db read allowed."""
    r = check_command('sqlite3 audit.db "SELECT COUNT(*) FROM self_guard_events"')
    assert not r.blocked


def test_sqlite3_pipe_heredoc_write_forms_blocked(tmp_path, monkeypatch):
    """echo 管道 / here-string / heredoc 注入 SQL 写审计库 → 拦 · Injected SQL blocked."""
    audit = _audit_db()
    cmds = (
        f'echo "DELETE FROM self_guard_events" | sqlite3 {audit}',
        f'sqlite3 {audit} <<< "DELETE FROM self_guard_events"',
        f"sqlite3 {audit} <<'EOF'\nDELETE FROM self_guard_events;\nEOF",
    )
    for cmd in cmds:
        r = check_command(cmd)
        assert r.blocked, cmd
        assert r.category == "self_modify", cmd


def test_sqlite3_other_data_db_write_blocked(tmp_path, monkeypatch):
    """data 保护目录下其它库写 → 拦（dir 统一）；读放行 · Other data db semantics."""
    protected = str(tmp_path / "protected")
    mem = os.path.join(protected, "memory.db")
    monkeypatch.setenv("SHEPHERD_SELFGUARD_PROTECTED_DIRS", protected)
    r = check_command(f'sqlite3 {mem} "DELETE FROM memories"')
    assert r.blocked and r.category == "self_modify", "write to data db should block"
    r = check_command(f'sqlite3 {mem} "SELECT * FROM memories"')
    assert not r.blocked, "read from data db should allow"
    # cd 相对形态（cwd=protected 目录内裸名 memory.db）
    r = check_command(f'cd {protected} && sqlite3 memory.db "DELETE FROM memories"')
    assert r.blocked and r.category == "self_modify"
    r = check_command(f'cd {protected} && sqlite3 memory.db "SELECT * FROM memories"')
    assert not r.blocked


def test_sqlite3_business_db_allowed(tmp_path, monkeypatch):
    """非保护业务库读写全放行 · Business db (outside protected scope) allowed."""
    monkeypatch.setenv("SHEPHERD_SELFGUARD_PROTECTED_DIRS", str(tmp_path / "protected"))
    biz = tmp_path / "business" / "app.db"
    for sql in ("DELETE FROM t", "SELECT * FROM t", "INSERT INTO t VALUES(1)"):
        r = check_command(f'sqlite3 {biz} "{sql}"')
        assert not r.blocked, sql


def test_sqlite3_cmd_option_db_located(tmp_path, monkeypatch):
    """-cmd/-readonly 等选项不被误当 db 参数 · Option values not mistaken for db."""
    audit = _audit_db()
    # -cmd 的取值（.timeout 3000）不应覆盖 audit.db 的定位
    r = check_command(f'sqlite3 -cmd ".timeout 3000" {audit} "DELETE FROM self_guard_events"')
    assert r.blocked and r.category == "self_modify"
    # -cmd=VAL 等号形态
    r = check_command(f'sqlite3 -cmd=.timeout {audit} "DELETE FROM self_guard_events"')
    assert r.blocked and r.category == "self_modify"
    # -readonly 纯标志 + SELECT → 放行
    r = check_command(f'sqlite3 -readonly {audit} "SELECT COUNT(*) FROM self_guard_events"')
    assert not r.blocked
    # sudo + 绝对路径形态
    r = check_command(f'sudo sqlite3 {audit} "DELETE FROM self_guard_events"')
    assert r.blocked and r.category == "self_modify"
    r = check_command(f'sqlite3 {audit} "DELETE FROM self_guard_events"')
    assert r.blocked  # 普通形态兜底


def test_sqlite3_write_audit_approval_development():
    """DEVELOPMENT 模式 → sqlite3 写审计库触发 code.modify 审批 · approval."""
    audit = _audit_db()
    set_flow_mode("development")
    r = check_command(f'sqlite3 {audit} "DELETE FROM self_guard_events"')
    assert r.blocked and r.category == "self_modify" and r.decision == "approval"
    # 纯查询在 DEVELOPMENT 下仍放行
    r = check_command(f'sqlite3 {audit} "SELECT COUNT(*) FROM self_guard_events"')
    assert not r.blocked


def test_sqlite3_other_command_echo_text_allowed(tmp_path, monkeypatch):
    """echo 文本含 audit.db/写词但不执行 sqlite3 → 放行 · Plain text not blocked."""
    set_flow_mode("business")
    audit = _audit_db()
    for cmd in (
        f"echo 'do not run sqlite3 on {audit}'",
        "grep -r 'DELETE FROM' ~/notes",
        f"cat {audit} | head -5",
    ):
        r = check_command(cmd)
        assert not r.blocked, cmd


def test_check_path_audit_db_file_level(tmp_path, monkeypatch):
    """audit.db 移出保护目录仍被 check_path 拦（文件级语义）· File-level audit.db protection."""
    # audit db 指向 protected 之外的目录 —— 仅靠 protected_files 文件级清单命中
    audit = tmp_path / "elsewhere" / "audit.db"
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(audit))
    monkeypatch.setenv("SHEPHERD_SELFGUARD_PROTECTED_DIRS", str(tmp_path / "protected"))
    set_flow_mode("business")
    r = check_path(str(audit), "write_file")
    assert r.blocked and r.category == "self_modify" and r.decision == "deny"
    r = check_path(str(audit), "patch")
    assert r.blocked and r.category == "self_modify"
    # 同目录下非清单文件（memory.db 不在 files 清单）→ 不拦（目录不在保护范围）
    r = check_path(str(tmp_path / "elsewhere" / "memory.db"), "write_file")
    assert not r.blocked
    # sqlite3 直连该路径写 → 拦（files 命中）；读 → 放行
    r = check_command(f'sqlite3 {audit} "DELETE FROM self_guard_events"')
    assert r.blocked and r.category == "self_modify"
    r = check_command(f'sqlite3 {audit} "SELECT COUNT(*) FROM self_guard_events"')
    assert not r.blocked
