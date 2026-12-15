"""操作者身份 = profile 声称 + cgroup 证明（``profile_cli/operator.py``）.

钉住三件事：

1. **cgroup 解析**：v2 的 ``0::`` 行与 v1 的多行都能取到末段单元名；读不到 ⇒ 空串（不猜）。
2. **解析出的档位**：human（终端无身份）/ anonymous（无终端无身份）/ admin（role 声明
   且单元证明通过）/ agent（其余，且证明失败时带具体原因）。
3. **四档矩阵**（用户 2026-12-03 裁定）：human 全放行；admin 改/重启自己放行、跨 profile
   要 ``--allow-other --reason`` 且必留痕；agent 一律拒绝并提示交给管理员；匿名拒绝。
   矩阵是 ``set`` 与 ``restart`` **共用**的同一段代码，所以这里同时钉住两条命令。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from shepherd.profile_cli import operator as operator_mod

STANDARD = """\
profile:
  name: {name}
model:
  default: test-model
  provider: deepseek
"""

ADMIN_YAML = STANDARD + "role: platform-admin\n"
SKILL_ADMIN_YAML = STANDARD + "role: skill-admin\n"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def home(tmp_path) -> Path:
    base = tmp_path / "data"
    _write(base / "profiles" / "alpha" / "profile.yaml", STANDARD.format(name="阿尔法"))
    _write(base / "profiles" / "admin" / "profile.yaml", ADMIN_YAML.format(name="管理员"))
    _write(base / "profiles" / "skills-admin" / "profile.yaml", SKILL_ADMIN_YAML.format(name="技能"))
    return base


# ── 1. cgroup 解析 ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0::/user.slice/user-1000.slice/user@1000.service/app.slice/shepherd-listener.service\n",
         "shepherd-listener.service"),
        ("0::/user.slice/user-1000.slice/app.slice/hermes-worker-run-2.scope\n",
         "hermes-worker-run-2.scope"),
        ("12:pids:/user.slice/x/shepherd-alpha-gateway.service\n1:name=systemd:/x/shepherd-a.service\n",
         "shepherd-alpha-gateway.service"),
        ("0::/user.slice/user-1000.slice/\n", "user-1000.slice"),
        ("", ""),
        (None, ""),
    ],
)
def test_unit_from_cgroup(text, expected):
    assert operator_mod.unit_from_cgroup(text) == expected


def test_cgroup_path_is_proc_self_cgroup():
    assert operator_mod.CGROUP_PATH == "/proc/self/cgroup"


# ── 2. 解析档位 ──────────────────────────────────────────────────────


def _resolve(home: Path, *, claimed: str = "", tty: bool = True, unit: str | None = None):
    cgroup = None if unit is None else f"0::/user.slice/{unit}"
    return operator_mod.resolve_operator(
        str(home),
        tty=tty,
        cgroup=cgroup,
        environ={} if not claimed else {"SHEPHERD_PROFILE": claimed},
    )


def test_no_identity_with_tty_is_human(home):
    who = _resolve(home)
    assert who.kind == operator_mod.KIND_HUMAN
    assert who.is_human


def test_no_identity_without_tty_is_anonymous(home):
    who = _resolve(home, tty=False)
    assert who.kind == operator_mod.KIND_ANONYMOUS


def test_admin_needs_declared_role_and_matching_unit(home):
    who = _resolve(home, claimed="admin", unit="shepherd-listener.service")
    assert who.kind == operator_mod.KIND_ADMIN
    assert who.unit == "shepherd-listener.service"
    assert who.role == "platform-admin"


def test_admin_claim_from_wrong_unit_is_only_an_agent(home):
    who = _resolve(home, claimed="admin", unit="shepherd-alpha.service")
    assert who.kind == operator_mod.KIND_AGENT
    assert who.identity_unknown is True
    assert "单元不符" in who.detail


def test_admin_claim_without_cgroup_is_only_an_agent(home, monkeypatch):
    monkeypatch.setattr(operator_mod, "cgroup_text", lambda: None)
    who = operator_mod.resolve_operator(
        str(home), tty=True, environ={"SHEPHERD_PROFILE": "admin"}
    )
    assert who.kind == operator_mod.KIND_AGENT
    assert who.proven is False
    assert "无法证明身份" in who.detail
    assert "/proc/self/cgroup" in who.detail


def test_standard_profile_with_matching_unit_is_agent(home):
    who = _resolve(home, claimed="alpha", unit="shepherd-alpha.service")
    assert who.kind == operator_mod.KIND_AGENT
    assert who.proven is True
    assert who.identity_unknown is False


def test_skill_admin_is_agent_not_admin(home):
    who = _resolve(home, claimed="skills-admin", unit="shepherd-skills-admin.service")
    assert who.kind == operator_mod.KIND_AGENT
    assert who.role == "skill-admin"


def test_platform_admin_hint_names_a_real_admin(home):
    assert "admin" in operator_mod.platform_admin_hint(str(home))


def test_platform_admin_hint_excludes_caller_and_is_stable(tmp_path):
    """多个 admin：排序稳定，且绝不点名调用者自己（issue #104）."""
    base = tmp_path / "multi"
    for name in ("jovi", "muyangren"):
        _write(base / "profiles" / name / "profile.yaml", ADMIN_YAML.format(name=name))
    hint_a = operator_mod.platform_admin_hint(str(base))
    hint_b = operator_mod.platform_admin_hint(str(base))
    assert hint_a == hint_b
    assert "jovi" in hint_a
    excluded = operator_mod.platform_admin_hint(str(base), exclude="jovi")
    assert "muyangren" in excluded and "jovi" not in excluded
    # 唯一 admin 就是调用者自己 ⇒ 不点名它（不编 id）
    home = tmp_path / "single"
    _write(home / "profiles" / "admin" / "profile.yaml", ADMIN_YAML.format(name="admin"))
    sole = operator_mod.platform_admin_hint(str(home), exclude="admin")
    assert "admin" not in sole and "平台管理员" in sole


def test_platform_admin_hint_when_none_declared(home):
    (home / "profiles" / "admin" / "profile.yaml").unlink()
    hint = operator_mod.platform_admin_hint(str(home))
    assert "平台管理员" in hint
    assert "执行" in hint


# ── 3. 四档矩阵 ──────────────────────────────────────────────────────


HUMAN = operator_mod.Operator(kind=operator_mod.KIND_HUMAN)
ADMIN = operator_mod.Operator(
    kind=operator_mod.KIND_ADMIN,
    profile="admin",
    role="platform-admin",
    unit="shepherd-listener.service",
    proven=True,
    detail="身份已证明",
)
AGENT = operator_mod.Operator(
    kind=operator_mod.KIND_AGENT,
    profile="alpha",
    role="standard",
    unit="shepherd-alpha.service",
    proven=True,
    detail="身份已证明",
)
FAKE_ADMIN = operator_mod.Operator(
    kind=operator_mod.KIND_AGENT,
    profile="admin",
    role="",
    unit="shepherd-alpha.service",
    proven=False,
    detail="单元不符：实际进程在 shepherd-alpha.service",
)
ANONYMOUS = operator_mod.Operator(kind=operator_mod.KIND_ANONYMOUS)


@pytest.mark.parametrize("action", ["set", "restart"])
@pytest.mark.parametrize(
    ("who", "target", "kwargs", "allowed", "exit_code", "audit", "needle"),
    [
        # human：四条路径全放行（改自己 / 改别人 / 重启自己 / 重启别人）
        (HUMAN, "alpha", {}, True, 0, False, ""),
        (HUMAN, "beta", {"allow_other": True, "reason": "x"}, True, 0, False, ""),
        (HUMAN, "alpha", {"allow_other": False}, True, 0, False, ""),
        # admin：改/重启自己放行
        (ADMIN, "admin", {}, True, 0, False, ""),
        # admin：跨 profile 要 --allow-other --reason，且必留痕
        (ADMIN, "alpha", {"allow_other": True, "reason": "运维"}, True, 0, True, ""),
        (ADMIN, "alpha", {"allow_other": True}, False, 2, False, "--reason"),
        (ADMIN, "alpha", {"reason": "运维"}, False, 2, False, "--allow-other"),
        # agent：一律拒绝，报文指向管理员
        (AGENT, "alpha", {}, False, 2, False, "请让管理员"),
        (AGENT, "beta", {"allow_other": True, "reason": "x"}, False, 2, False, "非管理员"),
        # 冒充管理员（证不出来）⇒ 拒绝且退出码 3
        (FAKE_ADMIN, "alpha", {"allow_other": True, "reason": "x"}, False, 3, False, "单元不符"),
        (FAKE_ADMIN, "admin", {}, False, 3, False, "单元不符"),
        # 匿名 ⇒ 拒绝
        (ANONYMOUS, "alpha", {}, False, 2, False, "非终端调用"),
    ],
)
def test_matrix(who, target, kwargs, allowed, exit_code, audit, needle, action):
    decision = operator_mod.judge(who, target, action=action, **kwargs)
    assert decision.allowed is allowed
    assert decision.exit_code == exit_code
    assert decision.audit is audit
    if needle:
        assert needle in decision.reason


def test_unproven_admin_is_not_labelled_non_admin():
    """声称 admin 但证不出来：报文说「声称…未被证明」，不能写成「非管理员（… role=platform-admin）」。

    同一句话里既否定又标注 admin，读起来是自相矛盾的（实测 2026-12-03 拒信就是这样）。
    """
    claimed = operator_mod.Operator(
        kind=operator_mod.KIND_AGENT,
        profile="admin",
        role="platform-admin",
        unit="shepherd-alpha.service",
        proven=False,
        detail="单元不符：实际进程在 shepherd-alpha.service",
    )
    decision = operator_mod.judge(
        claimed, "alpha", action="set", allow_other=True, reason="运维"
    )
    assert decision.allowed is False
    assert decision.exit_code == operator_mod.EXIT_IDENTITY_UNKNOWN
    assert "声称 role=platform-admin 但身份未被证明" in decision.reason
    assert "非管理员" not in decision.reason
