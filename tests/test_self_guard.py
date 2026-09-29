"""SelfGuard 单测 · SelfGuard unit tests.

设计文档 · Design: docs/security/self-guard.md

覆盖 · Coverage:
  - 自服务管理（systemctl/service shepherd-gateway）绝对拦截
  - 自进程管理**两档**（v3.0）：命中框架自身进程 ⇒ deny（底线）；
    通用形态（裸 kill <pid> / pkill / killall）⇒ approval（终端没有范围限制）
  - 机器级（reboot/shutdown/poweroff/halt/init）绝对拦截
  - 自我修改（**身份 × 开发者模式 × 目标**判据 · v2.5）· check_command + check_path
  - 读操作放行（查 bug 不设限）
  - 无误伤（systemctl restart nginx 放行）
  - 编码绕过（base64/xxd）检测
  - 审计事件落库可查
  - 无并行判据（旧「按流程判定模式」机制已移除）
  - 工具 handler 集成（terminal/write_file/patch 拦截）
"""

from __future__ import annotations

import base64
import importlib
import os
import threading

import pytest

from shepherd.security.self_guard import (
    GuardResult,
    SelfIdentity,
    approval_action_name,
    audit_block,
    audit_db_path,
    check_command,
    check_path,
    format_block_message,
    list_events,
    set_approval_deps,
    set_session,
)
from shepherd.paths import get_framework_root

FRAMEWORK_SRC = os.path.join(get_framework_root(), "src")


@pytest.fixture(autouse=True)
def _isolate_self_guard(tmp_path, monkeypatch):
    """隔离 SelfGuard 保护目录/审计库到临时目录，重置会话上下文。"""
    protected = str(tmp_path / "protected")
    monkeypatch.setenv(
        "SHEPHERD_SELFGUARD_PROTECTED_DIRS",
        f"{protected}:{FRAMEWORK_SRC}",
    )
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit-test" / "audit.db"))
    monkeypatch.delenv("SHEPHERD_FLOW_MODE", raising=False)
    # v2.2 身份 × 目标判据：默认测试身份 = 非管理员（standard，无 profile.yaml）。
    # 「保护不变」类断言都在这条身份下成立；管理员放行类用例自行覆盖身份
    # （见 _admin_actor / _identity_env）。
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")
    set_session("", "")
    yield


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


def test_kill_other_pid_requires_approval():
    """契约变更（v3.0）：裸 ``kill <别人的 pid>`` 由「放行」改为**进审批**（不是 deny）.

    旧判据是「杀其他进程不拦（无误伤）」—— 当时只覆盖「命中**框架自身进程名**」的
    ``pkill|killall``。但六个实例跑在**同一个 OS 用户**下：终端这条路**没有范围限制**，
    误杀在系统层面是可能的（设计 §5.2 定位第 3、4 条）。

    ⇒ 现在进**审批档**：``decision="approval"``（**不是** ``deny`` —— 「收掉一个跑飞的
    进程」是正当操作，审批通过即可执行）。反面：若把它改成 deny，「正当操作被永久堵死」。

    ⚠️ 与 ``kill -l``（只列信号）的区别由 :func:`test_kill_list_signals_is_not_a_kill` 守。
    """
    for cmd in (
        "kill 12345",
        "kill -9 12345",
        "kill -s TERM 12345",
        "sudo kill 12345",
        "kill -1234",                    # 负号 = 进程组 pid，仍是目标
        "pkill -f pytest",
        "pkill -f 'pytest tests/'",
        "killall node",
        "sudo killall -9 chrome",
        "cd /repo && pkill -f deploy.sh",
        "echo start; kill -9 4242",      # 段切分后第二段
        "pkill -f pytest | tee /tmp/x",  # 管道段
        "(kill -9 4242)",                # 子 shell 前缀
    ):
        r = check_command(cmd)
        assert r.blocked, cmd
        assert r.decision == "approval", f"{cmd} ⇒ {r.decision}（应当进审批）"
        assert r.category == "self_process", cmd


def test_kill_framework_processes_still_denied():
    """**不回归**：命中框架自身进程的那一档仍是 ``deny``（自保护底线，v3.0 一字不改）.

    两档**同类别**（``self_process``）但决策不同 ⇒ 断言必须同时钉 ``decision``，
    否则「审批」会把「拒绝」悄悄顶掉（这一条就是那个守卫）。
    """
    for cmd in (
        "pkill -f run_feishu",
        "killall run_feishu",
        "pkill run_feishu",
        "kill $(pgrep run_feishu)",
        "kill %1",
        f"kill -9 {os.getpid()}",
        f"kill {os.getpid()}",
        f"sudo kill -15 {os.getpid()}",
        "systemctl --user kill shepherd-gateway",
    ):
        r = check_command(cmd)
        assert r.blocked, cmd
        assert r.decision == "deny", f"{cmd} ⇒ {r.decision}（底线档不许降级成审批）"
        assert r.category == "self_process" or r.category == "self_service", cmd


def test_kill_by_service_name_falls_to_approval_not_allow():
    """**边界登记**：`deny` 档的靶子是**进程名** ⇒ 按**服务名** `pkill` 落审批档（不是 allow）.

    契约变更的**下界**：修前 `pkill -f <服务名>` 落 `allow`（可静默杀掉自己的网关 —— 六个
    实例同名服务里最危险的一条），现在至少是**审批**。真要彻底关掉这条路，需要把服务名
    也塞进 deny 靶子 —— 那是**另一卡**的判据变更，本卡只登记边界（
    docs/design/tool-system.md §5.2 定位第 6 条）。
    """
    service = SelfIdentity.service()
    for cmd in (f"pkill -f {service}", f"pkill {service}", f"killall {service}"):
        r = check_command(cmd)
        assert r.blocked, f"{cmd} 不该放行（修前是 allow —— 那才是缺口）"
        assert r.decision == "approval", f"{cmd} ⇒ {r.decision}（进程名不在 deny 靶子里）"


def test_kill_approval_tier_explains_itself_to_the_model():
    """审批档的文案必须**两件事都说到**：①为什么（终端没有范围限制）②怎么走.

    只用 deny 那句去答审批档，模型会把「等审批」读成「这条路彻底不通」，
    于是放弃正当的收尾操作（与 §3.4「拒绝要看得见 + 要能改道」同一纪律）。
    """
    r = check_command("kill 12345")
    deny = check_command("pkill -f run_feishu")
    assert r.reason != deny.reason, (
        "两档文案必须分开 —— 用 deny 那句答审批，模型会把「等审批」读成「此路不通」"
    )
    assert "范围" in r.reason
    assert 'process(action="kill", proc_id=…)' in r.replacement
    assert "批准" in r.replacement, "要说清「审批通过即可执行」，而不是只给替代动作"

    message = format_block_message(r)
    assert "self.process" in message, "审批动作名不能叫 code.modify（那是改代码，不是杀进程）"
    assert "code.modify" not in message
    assert 'process(action="kill"' in message, "必须指路有句柄的那条更安全的路"


def test_kill_list_signals_is_not_a_kill():
    """``kill -l`` 只**列信号**，不杀任何东西 ⇒ 放行（评审要点：别把只读形态拖进审批）."""
    for cmd in ("kill -l", "kill -l 9", "kill -L", "kill -l TERM"):
        r = check_command(cmd)
        assert not r.blocked, f"{cmd} 只是列信号，不该拦"


def test_kill_gate_does_not_fire_on_quoted_text_or_other_verbs():
    """按**段首命令词**判，不全文乱搜 ⇒ 引号内文本 / 别的命令词不弹卡.

    代价（如实登记，见 self_guard 模块 docstring v3.0）：``xargs kill`` /
    ``bash -c 'kill …'`` 这类**段首不是 kill 词**的形态不命中 —— 与 git 闸门同一类残留。
    """
    for cmd in (
        "echo 'kill 12345 is documented here'",
        'grep -rn "kill -9" docs/',
        "cat /proc/12345/cmdline",
        "pgrep -af python",
        "pkill --help",          # 只有选项、没有目标 ⇒ 不构成一次 kill
    ):
        r = check_command(cmd)
        assert not r.blocked, f"{cmd} 不是一次 kill，不该进审批"

    # fail-closed 方向的已知代价：`kill 2>/dev/null` 里的 fd 号会被当成目标 ⇒ 进审批
    # （多等一次卡；方向安全 —— 与 git 闸门「引号内文本误报 ⇒ 代价为一次多余审批」同口径）
    assert check_command("kill 2>/dev/null").decision == "approval"


def test_kill_approval_action_name_is_registered():
    """审批动作名按类别登记：kill 闸门 = ``self.process``；其余仍是 ``code.modify``."""
    kill = check_command("kill 12345")
    assert approval_action_name(kill) == "self.process"

    framework = check_path("/tmp/protected/shepherd-flow/src/a.py", "patch")
    assert approval_action_name(framework) == "code.modify", (
        "默认档必须一字不改（既有判据 / 既有卡片文案都按 code.modify 走）"
    )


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
    r = check_command(f'python -c "open(\'{protected}/x.py\',\'w\').write(\'x\')"')
    assert r.blocked and r.category == "self_modify"


# ── 自我修改 · Self-modification（身份 × 目标判据 · v2.2）────────────


def test_standard_actor_patch_src_denied(tmp_path):
    """非管理员（standard）改框架源码 → deny（保护不变；与流程无关）."""
    target = str(tmp_path / "protected" / "shepherd-flow" / "src" / "shepherd" / "flow" / "db.py")
    r = check_path(target, "patch")
    assert r.blocked
    assert r.category == "self_modify"
    assert r.decision == "deny"
    assert r.mode == "production"           # 审计元数据：当时生产模式
    assert r.operator == "alice" and r.operator_role == "standard"


def test_admin_actor_patch_src_approval(_admin_actor, tmp_path):
    """契约变更（v2.2）：审批由**身份**决定 —— platform-admin 改框架源码 → approval。

    旧判据是「开发流程」；现在判据只看身份（role）与 developer_mode 开关。

    v2.3 收紧（本卡）· Hermetic identity：旧版本用例只设 ``SHEPHERD_PROFILE=muyangren``，
    其身份实际来自**生产 home** ``~/.shepherd/profiles/muyangren/profile.yaml`` ——
    当时能过，是因为「框架默认 profile 无声明也兜底为 platform-admin」这条隐式规则
    在掩盖它；一旦换一个 ``HOME``（CI / 独立 home / 任何隔离环境），该档案不可见，
    用例即红。兜底删除后暴露的正是这层**非密闭依赖**，不是断言本身有误。

    故改为经 ``_admin_actor`` 在隔离 home 中**显式声明** ``role: platform-admin``
    （获权的唯一途径，v2.3）。断言强度**不降反升**：显式 platform-admin 改框架
    ``src`` 仍必须 approval(P0)，且 identity 记为 platform-admin。
    """
    target = str(tmp_path / "protected" / "shepherd-flow" / "src" / "shepherd" / "flow" / "db.py")
    r = check_path(target, "patch")
    assert r.blocked
    assert r.category == "self_modify"
    assert r.decision == "approval"
    assert r.operator_role == "platform-admin"
    assert r.mode == "production"           # 审计元数据：当时生产模式


def test_real_framework_src_is_protected():
    """真实框架源码目录命中保护（即使环境变量覆盖了也要包含真实路径）。"""
    r = check_path(os.path.join(FRAMEWORK_SRC, "shepherd", "flow", "db.py"), "patch")
    assert r.blocked and r.category == "self_modify"


def test_write_outside_protected_allowed(tmp_path):
    """保护目录外的写放行 · Writes outside protected dirs are allowed."""
    r = check_path(str(tmp_path / "unprotected" / "notes.txt"), "write_file")
    assert not r.blocked


def test_terminal_write_command_on_protected_dir(tmp_path):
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
    r = check_command(f"cd {get_framework_root()} && git commit -m 'fix'")
    assert r.blocked and r.category == "self_modify" and r.decision == "deny"
    r = check_command(f"git -C {get_framework_root()} push")
    assert r.blocked and r.category == "self_modify"


def test_git_commit_other_repo_allowed(tmp_path):
    """其他仓库 git commit 不拦 · Git commits outside framework repo are allowed."""
    r = check_command(f"cd {tmp_path} && git commit -m 'fix'")
    assert not r.blocked


# ── v2.7 git 写动词补全 + 放行必留痕（Flute-11 · F2/F3）──────────────────
# 修复前基线（一条只认 8 个子命令的正则）有两个缺陷：
#   F2 `git apply` —— 它没有写动词、没有重定向，正则与「真实写目标」两条路都漏
#      ⇒ **免审批 + 免记录**的写通道（实证：`git apply -p1 <patch>` 改写工作区文件，
#      而 self_guard_events 零记录）；同批漏掉的还有 restore / clean / mv / rm / add。
#   F3 `git stash list|show` —— 纯读却因 `stash` 命中正则被判 P0 审批。
# 判据本身不变：写操作按「身份 × 开发者模式 × 目标」管控 + 留痕，读操作永远放行。

_FRAMEWORK_ROOT = get_framework_root()
_GIT_APPLY_CMD = (
    f"cd {_FRAMEWORK_ROOT} && git apply --check -p1 /tmp/x.patch "
    f"&& git apply -p1 /tmp/x.patch && echo APPLIED && git status --short"
)


def _events() -> list[dict]:
    """隔离审计库里的 self_guard_events（库还没建 = 零行）· Events in the isolated DB."""
    if not os.path.exists(audit_db_path()):
        return []
    return list_events(limit=1000)


def test_git_apply_write_form_blocked_and_audited():
    """F2 主证据：`git apply`（写入形态）⇒ 拦 + 留痕（命令原文入库）。"""
    before = len(_events())
    r = check_command(_GIT_APPLY_CMD)
    assert r.blocked and r.category == "self_modify", r.reason
    assert r.decision == "deny"                     # 默认测试身份 = standard
    assert _FRAMEWORK_ROOT in r.reason              # 命中「框架仓库写操作」
    audit_block("terminal", _GIT_APPLY_CMD, r)      # 工具层拦截留痕
    rows = _events()
    assert len(rows) == before + 1
    assert rows[0]["tool_name"] == "terminal"
    assert rows[0]["category"] == "self_modify"
    assert rows[0]["decision"] == "deny"
    assert rows[0]["target"] == _GIT_APPLY_CMD      # 命令原文（可追溯到具体 patch）


@pytest.mark.parametrize("cmd", [
    f"cd {_FRAMEWORK_ROOT} && git apply -p1 /tmp/x.patch",
    f"git -C {_FRAMEWORK_ROOT} apply -p1 /tmp/x.patch",
    f"cd {_FRAMEWORK_ROOT} && git restore src/shepherd/gateway/status.py",
    f"cd {_FRAMEWORK_ROOT} && git clean -fd",
    f"cd {_FRAMEWORK_ROOT} && git mv src/shepherd/a.py src/shepherd/b.py",
    f"cd {_FRAMEWORK_ROOT} && git rm --cached locales/en.yaml",
    f"cd {_FRAMEWORK_ROOT} && git add src/shepherd/gateway/status.py",
])
def test_git_write_verbs_all_managed(cmd):
    """F2：apply / restore / clean / mv / rm / add 全部纳入管控（补全 6 项）。"""
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify" and r.decision == "deny", cmd


@pytest.mark.parametrize("cmd", [
    f"cd {_FRAMEWORK_ROOT} && git stash push -m x",
    f"cd {_FRAMEWORK_ROOT} && git stash pop",
    f"cd {_FRAMEWORK_ROOT} && git stash drop",
    f"cd {_FRAMEWORK_ROOT} && git stash",           # 裸 stash = push
    f"cd {_FRAMEWORK_ROOT} && git stash apply",
])
def test_git_stash_write_forms_still_blocked(cmd):
    """F3 对偶：stash 的**写**形态仍按写处理（不得因修误报而放开）。"""
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify" and r.decision == "deny", cmd


@pytest.mark.parametrize("cmd", [
    f"cd {_FRAMEWORK_ROOT} && git stash list",
    f"cd {_FRAMEWORK_ROOT} && git stash show",
    f"cd {_FRAMEWORK_ROOT} && git stash list --format='%gd %s'",
    # 事故原文形态（全只读：log + stash list + reflog）
    f"cd {_FRAMEWORK_ROOT} && git log -3 --format='%h %s' && git stash list && git reflog -8",
    f"cd {_FRAMEWORK_ROOT} && git apply --check -p1 /tmp/x.patch",
    f"cd {_FRAMEWORK_ROOT} && git apply --stat -p1 /tmp/x.patch",
    f"cd {_FRAMEWORK_ROOT} && git add -n .",
    f"cd {_FRAMEWORK_ROOT} && git clean -n",
    f"cd {_FRAMEWORK_ROOT} && git rm -n x.txt",
])
def test_git_read_only_forms_allowed_without_audit_noise(cmd):
    """F3：只读 git 形态 ⇒ 放行，且**零留痕**（读不制造审计噪音）。"""
    before = len(_events())
    r = check_command(cmd)
    assert not r.blocked and r.category == "", cmd
    assert len(_events()) == before, cmd


def test_git_write_outside_protected_allowed_but_audited():
    """F2「放行必留痕」：保护范围外的 git 写 ⇒ 放行 + 一行 decision=allow。"""
    cmd = "cd /tmp/not-the-framework-repo && git add README.md"
    before = len(_events())
    r = check_command(cmd)
    assert not r.blocked and r.decision == "allow" and r.category == "self_modify"
    rows = _events()
    assert len(rows) == before + 1
    assert rows[0]["decision"] == "allow"
    assert rows[0]["matched"] == "git add"
    assert rows[0]["target"] == cmd


@pytest.mark.parametrize("verb", [
    "commit -m x", "checkout main", "reset --hard HEAD",
    "rebase main", "merge main", "am /tmp/x.patch",
])
def test_git_legacy_write_verbs_unchanged(verb):
    """不回归：既有写动词的拦/审语义逐字不变（standard → deny）。

    ⚠️ ``push`` 已**移出**本清单：后续卡把**远程推送**单独判为「任何身份一律审批」
    （对外发布不可逆 ⇒ 必须人类确认；本地提交的豁免不得顺带放宽推送）——
    ``push`` 的新判据与留痕见 ``tests/test_git_commit_exemption.py``。
    ``commit`` 留在清单里：它对 standard 仍是 ``deny``（判据未变）。
    """
    r = check_command(f"cd {_FRAMEWORK_ROOT} && git {verb}")
    assert r.blocked and r.category == "self_modify" and r.decision == "deny", verb


def test_git_apply_admin_needs_approval(_admin_actor):
    """不回归：platform-admin 走 `git apply` 写 → code.modify P0 审批（不是放行）。"""
    r = check_command(_GIT_APPLY_CMD)
    assert r.blocked and r.decision == "approval"
    assert r.operator_role == "platform-admin"


async def test_registry_git_apply_leaves_both_audit_sides(tmp_path, monkeypatch):
    """端到端：ToolRegistry → 真 terminal handler 遇 `git apply` 写形态。

    两侧留痕 = self_guard_events（SelfGuard 拦截）+ tool_audit（框架工具审计）；
    且命令**未执行**（echo APPLIED 不在返回里）。
    """
    import sqlite3

    from shepherd.security.audit import create_audit_logger
    from shepherd.tools.registry import ToolRegistry
    from shepherd.tools.terminal import terminal

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    registry = ToolRegistry()
    registry.register(terminal)
    registry.set_audit_logger(create_audit_logger())
    registry.set_session_id("sess-flute11")

    result = await registry.execute("terminal", {"command": _GIT_APPLY_CMD})
    assert "Blocked" in result and "SelfGuard" in result
    assert "APPLIED" not in result                  # 被拦 ⇒ 真没执行

    # ① SelfGuard 侧
    rows = _events()
    assert rows and rows[0]["category"] == "self_modify"
    assert rows[0]["target"] == _GIT_APPLY_CMD
    # ② 框架侧
    conn = sqlite3.connect(audit_db_path())
    try:
        audited = conn.execute(
            "SELECT tool_name, params_json FROM tool_audit ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert audited is not None
    assert audited[0] == "terminal"
    assert _GIT_APPLY_CMD in audited[1]


async def test_terminal_handler_git_stash_list_runs(tmp_path, monkeypatch):
    """F3 端到端：真 terminal handler 跑只读 `git stash list` ⇒ 不被拦、真执行。"""
    from shepherd.tools.terminal import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    result = await _handler(f"cd {_FRAMEWORK_ROOT} && git stash list")
    assert "Blocked" not in result
    assert "Blocked by SelfGuard" not in result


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
    r = check_path(str(_layer_a_env / "profiles" / "alice" / "soul.md"), "write_file")
    assert r.blocked and r.category == "self_modify" and r.decision == "deny"


def test_layer_a_protects_own_profile_yaml(_layer_a_env, monkeypatch):
    """write_file 写自身 profile.yaml → deny（接受标准）。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "alice")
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


def test_layer_a_declared_admin_muyangren_may_edit_own_config(_layer_a_env, monkeypatch):
    """契约（v2.2 + v2.3）：**显式声明** platform-admin 的身份改**自己的**配置 → 放行。

    v2.2 把判据从流程模式（BUSINESS）改成身份；v2.3 起该身份**必须由 profile.yaml
    顶层 role 字段显式声明** —— 框架默认 profile 不再兜底自带管理员角色。
    """
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    # 显式声明：唯一获权途径（v2.3）
    (home := _layer_a_env / "profiles" / "muyangren").mkdir(parents=True, exist_ok=True)
    (home / "profile.yaml").write_text("role: platform-admin\n", encoding="utf-8")
    r = check_path(str(home / "profile.yaml"), "write_file")
    assert not r.blocked and r.decision == "allow"
    assert r.operator_role == "platform-admin" and r.target_class == "profile_config"
    monkeypatch.setenv("SHEPHERD_PROFILE", "muyangren")
    # ⚠️ 契约变更（v2.5）：实例自有 SOUL 永不被身份/模式放行 —— 走明确授权（审批）
    soul = check_path(str(home / "soul.md"), "write_file")
    assert soul.blocked and soul.decision == "approval" and soul.target_class == "soul"
    # muyangren 自身 L3 skills 同样豁免（技能生长对所有 agent 开放）
    assert not check_path(str(home / "skills" / "foo.md"), "write_file").blocked


def test_layer_a_undeclared_default_profile_is_standard(_layer_a_env, monkeypatch):
    """契约变更（v2.3）：未声明 role 的框架默认 profile → standard ⇒ 自己的配置被拒。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "muyangren")
    (home := _layer_a_env / "profiles" / "muyangren").mkdir(parents=True, exist_ok=True)
    (home / "profile.yaml").write_text("profile:\n  id: muyangren\n", encoding="utf-8")
    r = check_path(str(home / "profile.yaml"), "write_file")
    assert r.blocked and r.decision == "deny"
    assert r.operator_role == "standard"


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
    adm = _layer_b_env / "profiles" / "admin-a"
    assert check_command(f"echo 'x' > {adm}/soul.md").blocked
    assert check_command(f"echo 'x' > {adm}/skills/foo.md").blocked is False
    assert not check_command(f"sed -i 's/a/b/' {adm}/skills/SKILL.md").blocked


def test_layer_b_admin_running_own_identity_still_blocked(_layer_b_env, monkeypatch):
    """管理员自身运行：自己身份仍拦（层 A），其他管理员身份也拦（层 B），自身 skills 豁免。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "admin-a")
    # 自身 profile 身份文件（层 A 自我保护）
    assert check_path(str(_layer_b_env / "profiles" / "admin-a" / "soul.md"), "write_file").blocked
    # 其他管理员 profile（层 B）
    assert check_path(str(_layer_b_env / "profiles" / "admin-b" / "profile.yaml"), "write_file").blocked
    # 自身 L3 skills 豁免
    assert not check_path(str(_layer_b_env / "profiles" / "admin-a" / "skills" / "x.md"), "write_file").blocked


def test_layer_b_standard_profile_not_admin_protected(_layer_b_env, monkeypatch):
    """role: standard 或完全无 role 的 profile 不进入层 B 管理员集合。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", "bob")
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


# ── 旧「流程模式」机制已废弃（v2.5）· Legacy flow-mode mechanism removed ──
# 「是否开发者」不再按流程判定（SHEPHERD_FLOW_MODE / coding-flow 推断均已移除），
# 改由 profile.yaml 顶层 developer_mode 显式开关回答：
#   · 开关本身与豁免判据 → tests/test_developer_mode_exemption.py
#   · 「无并行判据」守护 → test_no_parallel_judgement_remains（下方）


# ── 审计 · Audit ────────────────────────────────────────────────────


def test_audit_records_blocked(tmp_path):
    guard = check_command("systemctl --user restart shepherd-gateway")
    assert guard.blocked
    audit_block("terminal", "systemctl --user restart shepherd-gateway", guard)

    events = list_events()
    assert len(events) >= 1
    ev = events[0]
    assert ev["tool_name"] == "terminal"
    assert ev["category"] == "self_service"
    assert ev["decision"] == "deny"
    assert ev["mode"] == "production"
    assert "shepherd-gateway" in ev["target"]


def test_audit_records_path_block(tmp_path):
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
    # protected 目录在 tmp_path 内 → 路径同时满足 workspace 边界 + 保护目录命中
    result = await _handler("protected/shepherd-flow/src/x.py", "content")
    assert "Blocked" in result
    assert "SelfGuard" in result


async def test_write_file_handler_approval_fail_closed(tmp_path, monkeypatch, _admin_actor):
    """platform-admin：审批引擎未注入/发送失败 → fail-closed 不执行（身份判据 · v2.2）。"""
    from shepherd.approval.engine import ApprovalEngine
    from shepherd.tools.write_file import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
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

    result = await patch(str(target), "old", "new")
    assert "Blocked" in result
    assert target.read_text(encoding="utf-8") == "old content\n"  # 未被修改


async def test_terminal_handler_blocks_restart(tmp_path, monkeypatch):
    from shepherd.tools.terminal import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    result = await _handler("systemctl --user restart shepherd-gateway")
    assert "Blocked" in result
    assert "SelfGuard" in result


async def test_terminal_handler_allows_read(tmp_path, monkeypatch):
    from shepherd.tools.terminal import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    result = await _handler("echo hello")
    assert "hello" in result


async def test_terminal_kill_asks_for_approval_with_its_own_action_name(tmp_path, monkeypatch):
    """终端 kill 命中 ⇒ 工具层**真的走审批通道**，且动作名是 ``self.process``（v3.0）.

    判据三条（卡片判据 2 的工具级那一半）：
      ① `guard.decision == "approval"` ⇒ 调审批（不是 deny 那句「此路不通」）
      ② 审批请求带的是 **`self.process`**（不是 `code.modify` —— 卡片会把动作名显示给人类）
      ③ **未批准 ⇒ 不执行**（fail-closed）：返回拦截文案，命令一个字没跑

    用桩替换审批入口 ⇒ 既不碰真引擎，也不会真的发出 `kill`（安全测试）。
    """
    # 🔴 必须走 importlib：`from shepherd.tools import terminal` 拿到的是**工具项**（dict），
    #    不是模块（与 test_process_tool.py 同一坑）。
    terminal_mod = importlib.import_module("shepherd.tools.terminal")

    seen: dict[str, str] = {}

    async def _stub(tool_name, target, guard):            # noqa: ANN001
        seen.update(tool=tool_name, target=target, action=approval_action_name(guard),
                    decision=guard.decision)
        return False                                       # 未批准

    monkeypatch.setattr(terminal_mod, "request_code_modify_approval", _stub)
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))

    result = await terminal_mod._handler("kill 12345")
    assert seen.get("decision") == "approval", "终端 kill 必须进审批档（不是 deny / allow）"
    assert seen.get("action") == "self.process", "动作名要如实（卡片会显示给人类）"
    assert seen.get("target") == "kill 12345"
    assert "Blocked" in result and "条未执行" not in result.split("Blocked")[0]
    assert "self.process" in result, "审批档文案要说明等的是哪个动作"


def test_kanban_worker_spawns_without_guard_mode_env(monkeypatch):
    """⚠️ 契约变更（v2.5）：dispatcher **不再**给 worker 注入自我防护模式。

    旧行为：开发任务 ⇒ ``SHEPHERD_FLOW_MODE=development``（按流程判定模式）。
    新行为：豁免只看 worker 自己 profile.yaml 的 ``role`` / ``developer_mode``
    显式声明 —— 环境变量不再参与判定，故也不应被注入（无并行判据）。
    """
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
    monkeypatch.setenv("SHEPHERD_FLOW_MODE", "development")  # 外部显式设置也不被沿用

    import asyncio

    dispatcher = dispatcher_mod.Dispatcher()
    task = type("Task", (), {"id": "t-test-1", "run_count": 0})()
    dispatcher._running_tasks = {}

    async def _run():
        await dispatcher._spawn_worker(task)

    asyncio.run(_run())
    # 不传 env ⇒ 子进程继承父进程环境（这里父进程有 SHEPHERD_FLOW_MODE，但 guard 不再读它）
    assert captured["env"] is None
    cmd = captured["cmd"]
    assert isinstance(cmd, list) and "worker" in cmd


# ── 审批通过/拒绝端到端 · Approval approve/reject end-to-end ─────────
# v2.2：审批闸门的**身份**条件是 platform-admin（不再是 DEVELOPMENT 流程）。


@pytest.fixture
def _admin_actor(tmp_path, monkeypatch):
    """把当前身份设为 platform-admin（**显式声明** role，v2.3）.

    隔离 SHEPHERD_HOME 到临时 home 并写入 ``profiles/muyangren/profile.yaml``
    的 ``role: platform-admin``：获权只能靠显式声明，框架默认 profile 不再兜底。
    只改 SHEPHERD_HOME 与 SHEPHERD_PROFILE；**不**动 autouse 的保护目录覆盖，
    故 tmp/protected 仍受保护。
    """
    home = tmp_path / "admin-home"
    prof = home / "profiles" / "muyangren"
    prof.mkdir(parents=True)
    (prof / "profile.yaml").write_text("role: platform-admin\n", encoding="utf-8")
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_PROFILE", "muyangren")
    return home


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


async def test_admin_approve_executes_write(tmp_path, monkeypatch, _admin_actor):
    """platform-admin 审批通过 → 实际写入 · Approval granted → write executes."""
    from shepherd.approval.engine import ApprovalEngine
    from shepherd.tools.write_file import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    flow_dir = tmp_path / "flow-test"
    flow_dir.mkdir(parents=True, exist_ok=True)
    engine = ApprovalEngine(db_path=str(flow_dir / "flow.db"))
    set_approval_deps(engine, _DecideAdapter(engine, "approve"))
    set_session("oc_test_chat", "agent:test")

    result = await _handler("protected/shepherd-flow/src/x.py", "content-123")
    assert "Written" in result  # 审批通过 → 写入成功
    written = (tmp_path / "protected" / "shepherd-flow" / "src" / "x.py").read_text(encoding="utf-8")
    assert written == "content-123"


async def test_admin_reject_does_not_execute_write(tmp_path, monkeypatch, _admin_actor):
    """platform-admin 审批拒绝 → 不执行 · Approval rejected → write blocked."""
    from shepherd.approval.engine import ApprovalEngine
    from shepherd.tools.write_file import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    flow_dir = tmp_path / "flow-test"
    flow_dir.mkdir(parents=True, exist_ok=True)
    engine = ApprovalEngine(db_path=str(flow_dir / "flow.db"))
    set_approval_deps(engine, _DecideAdapter(engine, "reject"))
    set_session("oc_test_chat", "agent:test")

    result = await _handler("protected/shepherd-flow/src/y.py", "should-not-write")
    assert "Blocked" in result
    assert not (tmp_path / "protected" / "shepherd-flow" / "src" / "y.py").exists()


async def test_standard_write_does_not_ask_approval(tmp_path, monkeypatch):
    """非管理员（standard）直接拒绝，不发审批卡（无审批请求落库）· standard denies without card."""
    from shepherd.approval.engine import ApprovalEngine
    from shepherd.tools.write_file import _handler

    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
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
# shared.env 写操作拦截；v2.2 起为**铁底线**：任何身份（含 platform-admin）与任何
# 流程一律 deny（不再有审批通道），读放行。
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
    for name in ("feishu-creds-alice.json", "feishu-creds-muyangren.json",
                 "feishu-creds-bob.json", "feishu-reg.json", "shared.env"):
        r = check_path(str(tmp_path / name), "write_file")
        assert r.blocked, name
        assert r.category == "self_modify", name
        assert r.decision == "deny", name


def test_check_path_creds_denied_for_every_identity(tmp_path, monkeypatch):
    """契约变更（v2.2）：凭据是铁底线 —— 任何流程 + 任何身份（含 platform-admin）→ deny.

    旧行为是 DEVELOPMENT 流程下转审批；现在凭据不可被任何身份修改（无审批通道）。
    """
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    for pid in ("muyangren", "alice"):
        monkeypatch.setenv("SHEPHERD_PROFILE", pid)
        r = check_path(str(tmp_path / "feishu-creds-alice.json"), "write_file")
        assert r.blocked and r.category == "self_modify" and r.decision == "deny", pid
        assert r.target_class == "protected_file", pid


def test_check_path_creds_similar_names_allowed(tmp_path, monkeypatch):
    """相似但不命中清单的文件放行（无误伤）· Similar-but-unlisted files allowed."""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    for name in ("feishu-creds.json", "feishu-creds-alice.json.bak",
                 "feishu-creds-alice.json.old", "shared.yaml", "shared.env.example",
                 "feishu-reg.txt", "notes.md", "feishu-creds.json.backup"):
        r = check_path(str(tmp_path / name), "write_file")
        assert not r.blocked, name


def test_check_command_write_creds_blocked(tmp_path, monkeypatch):
    """terminal 写凭据（重定向/rm/tee/mv/touch/cd 相对）→ deny."""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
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
    r = check_path("/tmp/sg-extra-a.env", "write_file")
    assert r.blocked and r.category == "self_modify"
    r = check_command("echo x > /tmp/sg-extra-b.env")
    assert r.blocked and r.category == "self_modify"
    assert not check_path("/tmp/sg-other.env", "write_file").blocked  # 未追加的不拦


def test_check_command_code_exec_creds_blocked(tmp_path, monkeypatch):
    """python -c 写现有凭据文件 → 拦（glob 文本兜底）· code exec on creds blocked."""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    cred = tmp_path / "feishu-creds-demo.json"
    cred.write_text("{}")
    cmd = f'python3 -c "open(\'{cred}\',\'w\').write(\'x\')"'
    r = check_command(cmd)
    assert r.blocked and r.category == "self_modify"


# ── 审计库防清洗 · audit db anti-wash (sqlite3 direct write) ────────
# sqlite3 直连写检测泛化（2026-09-09）：audit.db 纳入 protected_files 默认清单
# （经 audit_db_path() 解析）；目标 db 命中保护范围 + 命令含 SQL 写语句 →
# self_modify（身份 × 目标判据；审计库为保护文件 ⇒ 任何身份 deny）；
# 纯查询（SELECT/WITH/PRAGMA/EXPLAIN/.tables/.schema）→ 放行（读不拦）。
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


def test_sqlite3_write_audit_denied_regardless_of_identity(monkeypatch):
    """审计库是铁底线 → 任何身份（含 platform-admin）+ 任何模式都 deny。

    旧行为是「开发流程」下转审批；现在审计库不可被任何身份清洗（无审批通道），
    开发者模式同样不放行（v2.5）。
    """
    audit = _audit_db()
    monkeypatch.setenv("SHEPHERD_PROFILE", "muyangren")   # 身份不影响判定：铁底线
    r = check_command(f'sqlite3 {audit} "DELETE FROM self_guard_events"')
    assert r.blocked and r.category == "self_modify" and r.decision == "deny"
    assert r.target_class == "protected_file"
    # 纯查询仍放行
    r = check_command(f'sqlite3 {audit} "SELECT COUNT(*) FROM self_guard_events"')
    assert not r.blocked


def test_sqlite3_other_command_echo_text_allowed(tmp_path, monkeypatch):
    """echo 文本含 audit.db/写词但不执行 sqlite3 → 放行 · Plain text not blocked."""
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


# ── 身份 × 开发者模式 × 目标 判据 · Identity × developer-mode × target ──
# 能否修改由操作者身份（profile.yaml 顶层 role）× 开发者模式（developer_mode
# 显式开关）× 目标分类共同决定 —— 与「当前处于什么流程」无关（无并行判据）：
#   ① platform-admin  → 允许改**自己** + **他人**的 profile 配置（放行必留痕）
#   ② 非管理员        → 保持拒绝（保护不变）
#   ③ 保护文件（凭据 / 密钥 / 审计库）→ 任何身份（含 platform-admin）一律拒绝（铁底线）
#   ④ L2 共享技能     → 仍按 skill-admin / platform-admin 角色判（审批闸门）
#   ⑤ 框架 src（开发者模式 ＋ platform-admin）→ 免审批放行并留痕；生产模式走 P0 审批
#   ⑥ 框架 src / data 其他档 → platform-admin 走 code.modify P0 审批；其他角色拒绝
#   ⑥ L3 私有技能生长区 → 豁免不变


@pytest.fixture
def _identity_env(tmp_path, monkeypatch):
    """身份判据环境 · Identity env：隔离 SHEPHERD_HOME 并预置三个 profile。

    muyangren = platform-admin（自身）；admin-a = skill-admin（他人）；bob = 无 role。
    不覆盖 SHEPHERD_SELFGUARD_PROTECTED_DIRS → 走默认保护目录（含框架 src）。
    """
    monkeypatch.delenv("SHEPHERD_SELFGUARD_PROTECTED_DIRS", raising=False)
    home = tmp_path / "shepherd-home"
    for pid, role in (("muyangren", "platform-admin"), ("admin-a", "skill-admin"), ("bob", "")):
        prof = home / "profiles" / pid
        prof.mkdir(parents=True)
        if role:
            (prof / "profile.yaml").write_text(f"role: {role}\n", encoding="utf-8")
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    return home


def _as(monkeypatch, pid: str) -> None:
    monkeypatch.setenv("SHEPHERD_PROFILE", pid)


def test_identity_admin_may_edit_own_profile_config(_identity_env, monkeypatch):
    """① 验收：牧羊人（platform-admin）改**自己的** profile.yaml → 放行。"""
    _as(monkeypatch, "muyangren")
    r = check_path(str(_identity_env / "profiles" / "muyangren" / "profile.yaml"), "write_file")
    assert not r.blocked
    assert r.decision == "allow"
    assert r.operator == "muyangren" and r.operator_role == "platform-admin"
    assert r.target_class == "profile_config"


def test_identity_admin_may_edit_others_profile_config(_identity_env, monkeypatch):
    """① 验收：牧羊人改**他人** profile 配置 → 放行（他人管理员目录 = 层 B 保护）。"""
    _as(monkeypatch, "muyangren")
    # ⚠️ 契约变更（v2.5 · Flute-6）：人格定义 SOUL **不再**随 profile 配置放行 ——
    # 它永不豁免（platform-admin 也需明确授权）。见 test_developer_mode_exemption.py。
    rel = ("profiles", "admin-a", "profile.yaml")
    r = check_path(str(_identity_env.joinpath(*rel)), "write_file")
    assert not r.blocked, rel
    assert r.decision == "allow" and r.target_class == "profile_config", rel
    soul = check_path(str(_identity_env / "profiles" / "admin-a" / "soul.md"), "write_file")
    assert soul.blocked and soul.decision == "approval", "SOUL 永不豁免（v2.5）"
    assert soul.target_class == "soul"
    # 无管理员角色的他人 profile（bob）本就不在保护范围 ⇒ 普通放行（不属身份放行）
    r = check_path(str(_identity_env / "profiles" / "bob" / "profile.yaml"), "write_file")
    assert not r.blocked and not r.category
    # terminal 真实写目标同判（谁 × 身份 × 文件 一致）
    adm = _identity_env / "profiles" / "admin-a"
    r = check_command(f"echo 'role: skill-admin' > {adm}/profile.yaml")
    assert not r.blocked and r.decision == "allow"
    assert r.operator == "muyangren" and r.operator_role == "platform-admin"


def test_identity_non_admin_still_denied(_identity_env, monkeypatch):
    """② 验收：非管理员（standard / skill-admin）改**自己**配置 → 仍拒绝。"""
    for pid in ("bob", "admin-a"):
        _as(monkeypatch, pid)
        r = check_path(str(_identity_env / "profiles" / pid / "profile.yaml"), "write_file")
        assert r.blocked and r.decision == "deny", pid
        assert r.operator == pid, pid
    # 撤销即时生效：把 muyangren 降为 standard → 自己的配置也不再放行
    _as(monkeypatch, "muyangren")
    r = check_path(str(_identity_env / "profiles" / "muyangren" / "profile.yaml"), "write_file")
    assert not r.blocked
    (_identity_env / "profiles" / "muyangren" / "profile.yaml").write_text(
        "role: standard\n", encoding="utf-8")
    r = check_path(str(_identity_env / "profiles" / "muyangren" / "profile.yaml"), "write_file")
    assert r.blocked and r.decision == "deny"


def test_identity_admin_cannot_touch_credentials(_identity_env, monkeypatch):
    """③ 验收：管理员改**凭据 / 保护文件** → 仍拒绝（铁底线）。"""
    _as(monkeypatch, "muyangren")
    home = _identity_env
    for rel in (("feishu-creds-muyangren.json",), ("feishu-reg.json",), ("shared.env",)):
        r = check_path(str(home.joinpath(*rel)), "write_file")
        assert r.blocked and r.decision == "deny", rel
        assert r.target_class == "protected_file", rel
    # terminal 写凭据同样拒绝
    r = check_command(f"echo x > {home}/feishu-creds-muyangren.json")
    assert r.blocked and r.decision == "deny" and r.target_class == "protected_file"


def test_identity_hard_baseline_beats_protected_dir(_identity_env, monkeypatch):
    """③ 判据顺序：审计库同时命中「保护目录(data)」与「保护文件」→ 按铁底线 deny."""
    _as(monkeypatch, "muyangren")
    audit = _identity_env / "data" / "audit.db"
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(audit))
    r = check_path(str(audit), "write_file")
    assert r.blocked and r.decision == "deny" and r.target_class == "protected_file"
    r = check_command(f'sqlite3 {audit} "DELETE FROM self_guard_events"')
    assert r.blocked and r.decision == "deny" and r.target_class == "protected_file"


def test_identity_framework_src_needs_admin_approval(_identity_env, monkeypatch):
    """⑤ 框架 src：platform-admin → 审批（P0）；非管理员 → 拒绝。"""
    target = os.path.join(FRAMEWORK_SRC, "shepherd", "flow", "db.py")
    _as(monkeypatch, "bob")
    r = check_path(target, "patch")
    assert r.blocked and r.decision == "deny" and r.target_class == "framework"
    _as(monkeypatch, "admin-a")                    # skill-admin 不是 platform-admin
    assert check_path(target, "patch").decision == "deny"
    _as(monkeypatch, "muyangren")
    r = check_path(target, "patch")
    assert r.blocked and r.decision == "approval" and r.target_class == "framework"


def test_no_parallel_judgement_remains(_identity_env, monkeypatch):
    """无并行判据（验收 #7）：旧机制已移除，且环境变量不再有任何影响。

    旧机制 = 按流程判定 BUSINESS / DEVELOPMENT（SHEPHERD_FLOW_MODE 环境变量 +
    coding-flow 推断）。它必须**完全消失**：既不出现在模块 API，也不能通过环境变量
    复活 —— 否则就是两套并行判据（语义漂移）。
    """
    from shepherd.security import self_guard as sg

    for gone in ("FlowMode", "set_flow_mode", "get_flow_mode", "reset_flow_mode",
                 "determine_flow_mode"):
        assert not hasattr(sg, gone), f"旧机制残留: {gone}"

    target = os.path.join(FRAMEWORK_SRC, "shepherd", "flow", "db.py")
    # 即使环境变量显式声明「开发流程」，判定也不为所动（只看 developer_mode 开关）
    monkeypatch.setenv("SHEPHERD_FLOW_MODE", "development")
    _as(monkeypatch, "muyangren")                 # platform-admin + 无 developer_mode
    r = check_path(target, "patch")
    assert r.blocked and r.decision == "approval" and r.mode == "production"
    _as(monkeypatch, "bob")
    assert check_path(target, "patch").decision == "deny"


def test_identity_l2_shared_skills_role_gated(_identity_env, monkeypatch):
    """④ L2 共享技能：skill-admin / platform-admin → 审批；standard → 拒绝。"""
    l2 = _identity_env / "skills" / "foo" / "SKILL.md"
    _as(monkeypatch, "bob")
    assert check_path(str(l2), "write_file").decision == "deny"
    for pid in ("admin-a", "muyangren"):
        _as(monkeypatch, pid)
        r = check_path(str(l2), "write_file")
        assert r.blocked and r.decision == "approval", pid
        assert r.target_class == "shared_skills", pid


def test_identity_l3_skills_growth_still_exempt(_identity_env, monkeypatch):
    """⑥ L3 私有技能生长区不属「配置」→ 豁免不变（任何身份可写技能）。"""
    _as(monkeypatch, "bob")
    for rel in (("profiles", "bob", "skills", "foo.md"),
                ("profiles", "bob", "skills", "my-skill", "SKILL.md")):
        r = check_path(str(_identity_env.joinpath(*rel)), "write_file")
        assert not r.blocked and not r.category, rel


def test_identity_admin_pass_through_is_audited(_identity_env, monkeypatch):
    """③ 审计留痕：管理员放行必须记录 谁 × 什么身份 × 改了什么文件."""
    _as(monkeypatch, "muyangren")
    target = _identity_env / "profiles" / "admin-a" / "profile.yaml"
    r = check_path(str(target), "write_file")
    assert not r.blocked
    events = list_events()
    assert events, "管理员放行必须写审计"
    ev = events[0]
    assert ev["decision"] == "allow"
    assert ev["operator_profile"] == "muyangren"
    assert ev["operator_role"] == "platform-admin"
    assert ev["target_class"] == "profile_config"
    assert str(target) in ev["target"]
    assert ev["category"] == "self_modify"
    assert ev["tool_name"] == "write_file"


def test_identity_audit_records_actor_on_deny(_identity_env, monkeypatch):
    """审计留痕：拒绝路径同样记录 谁 × 身份 × 目标分类（可区分「谁被谁拦」）."""
    _as(monkeypatch, "bob")
    target = _identity_env / "profiles" / "muyangren" / "profile.yaml"
    r = check_path(str(target), "write_file")
    assert r.blocked
    audit_block("write_file", str(target), r)
    ev = list_events()[0]
    assert ev["decision"] == "deny"
    assert ev["operator_profile"] == "bob" and ev["operator_role"] == "standard"
    assert ev["target_class"] == "profile_config"


async def test_identity_handler_admin_edits_own_config(_identity_env, monkeypatch):
    """端到端：platform-admin 经 write_file 工具改自己的 profile.yaml → 落盘成功."""
    from shepherd.tools.write_file import _handler

    _as(monkeypatch, "muyangren")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(_identity_env))
    cfg = _identity_env / "profiles" / "muyangren" / "profile.yaml"
    out = await _handler(str(cfg), "role: platform-admin\nname: muyangren\n")
    assert "Blocked" not in out
    assert cfg.read_text(encoding="utf-8") == "role: platform-admin\nname: muyangren\n"


async def test_identity_handler_standard_denied_own_config(_identity_env, monkeypatch):
    """端到端：standard 经 write_file 改自己配置 → 被拦且文件未被改写."""
    from shepherd.tools.write_file import _handler

    _as(monkeypatch, "bob")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(_identity_env))
    cfg = _identity_env / "profiles" / "bob" / "profile.yaml"
    cfg.write_text("role: standard\n", encoding="utf-8")
    out = await _handler(str(cfg), "role: platform-admin\n")
    assert "🚫 SelfGuard 拦截" in out
    assert "Identity: bob (standard)" in out
    assert cfg.read_text(encoding="utf-8") == "role: standard\n"    # 未被改写
