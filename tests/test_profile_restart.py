"""``shepherd profile restart`` —— 重启 + **就绪判定** + 权限矩阵（本卡验收）.

钉住五件事：

1. **单元名单真源**：走 ``deploy/service_unit.resolve_unit_candidates``（``platform-admin``
   ⇒ ``shepherd-listener.service``，其余 ⇒ ``shepherd-<profile>.service`` / 历史
   ``-gateway`` 形态），CLI 不另拼。
2. **权限四档**（判据与 ``set`` 共用 ``profile_cli.operator``）：human / admin 可重启任何
   profile；admin 跨 profile 要 ``--allow-other --reason`` 并留痕；agent 重启自己或别人
   一律拒绝；匿名拒绝；冒充 admin（单元不符）与读不到 cgroup 都 fail-closed。
3. **就绪不是 active**：单元 active **且** ``gateway.ready.json`` 的 ``updated_at``
   晚于重启时刻、且 ``ready: true``；超时 ⇒ 打印 journal 末 20 行、退出码 4。
4. **一号多 profile 拒绝盲重启**（要求显式 ``--unit``）；退出码 ``0/2/3/4`` 各归其位。
5. **审计**：admin 的跨 profile 重启在动手前写 ``audit.db``。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from shepherd.profile_cli import operator as operator_mod
from shepherd.profile_cli import profile as profile_cmd
from shepherd.profile_cli import restart as restart_cmd

# ── 夹具与假 systemctl · Fixtures ────────────────────────────────────

STANDARD = """\
profile:
  name: {name}
model:
  default: test-model
  provider: deepseek
"""

ADMIN = """\
profile:
  name: {name}
model:
  default: test-model
  provider: deepseek
role: platform-admin
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def home(tmp_path, monkeypatch) -> Path:
    base = tmp_path / "data"
    _write(base / "profiles" / "alpha" / "profile.yaml", STANDARD.format(name="阿尔法"))
    _write(base / "profiles" / "beta" / "profile.yaml", STANDARD.format(name="贝塔"))
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    monkeypatch.setattr(restart_cmd, "_is_tty", lambda: True)
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit.db"))
    return base


def _cgroup(unit: str) -> str:
    return f"0::/user.slice/user-1000.slice/user@1000.service/app.slice/{unit}"


def _as(monkeypatch, profile: str, unit: str) -> None:
    """以 ``profile`` 身份、从 ``unit`` 单元调用 · Impersonate a profile from a unit."""
    monkeypatch.setenv("SHEPHERD_PROFILE", profile)
    monkeypatch.setattr(operator_mod, "cgroup_text", lambda: _cgroup(unit))


def _as_agent(monkeypatch, profile: str = "alpha") -> None:
    _as(monkeypatch, profile, f"shepherd-{profile}.service")


def _as_admin(monkeypatch, profile: str = "admin") -> None:
    _as(monkeypatch, profile, "shepherd-listener.service")


def _add_admin(home: Path, profile: str = "admin") -> None:
    _write(home / "profiles" / profile / "profile.yaml", ADMIN.format(name=profile))


def _ns(base: Path, **kwargs) -> argparse.Namespace:
    payload = {
        "command": "profile",
        "profile_action": "restart",
        "id": "alpha",
        "unit": None,
        "allow_other": False,
        "reason": "",
        "timeout": 2.0,
        "base_dir": str(base),
    }
    payload.update(kwargs)
    return argparse.Namespace(**payload)


def _restart(base: Path, **kwargs) -> int:
    return profile_cmd.handle_command(_ns(base, **kwargs))


def _marker(base: Path, profile: str, *, updated_at: float, ready: bool = True) -> None:
    _write(
        base / "profiles" / profile / "gateway.ready.json",
        json.dumps(
            {
                "profile": profile,
                "updated_at": updated_at,
                "ready": ready,
                "platforms": {"feishu": "ready" if ready else "pending"},
            }
        ),
    )


class FakeSystem:
    """假 systemctl / journalctl（唯一出口，按命令分派）.

    ``unit_files=None`` ⇒ 单元表里「有」所有候选名（只要 ``load_state`` 不是
    ``not-found``）；给一个集合则**只**认集合里的名字（模拟「线上只有历史命名」）。
    """

    def __init__(self, *, load_state="loaded", active=True, restart_rc=0, journal_lines=0,
                 unit_files=None):
        self.load_state = load_state
        self.active = active
        self.restart_rc = restart_rc
        self.journal_lines = journal_lines
        self.unit_files = unit_files
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv, **kwargs):
        command = tuple(argv)
        self.calls.append(command)
        if command[0] == "systemctl":
            action = command[2]
            if action == "list-unit-files":
                name = command[3] if len(command) > 3 else ""
                if self.unit_files is None:
                    present = self.load_state != "not-found"
                else:
                    present = name in self.unit_files
                if present:
                    return subprocess.CompletedProcess(
                        argv, 0, f"UNIT FILE STATE PRESET\n{name} enabled enabled\n", ""
                    )
                return subprocess.CompletedProcess(argv, 1, "0 unit files listed\n", "")
            if action == "show":
                return subprocess.CompletedProcess(argv, 0, self.load_state + "\n", "")
            if action == "is-active":
                return subprocess.CompletedProcess(
                    argv, 0 if self.active else 3, "active\n" if self.active else "inactive\n", ""
                )
            if action == "restart":
                return subprocess.CompletedProcess(
                    argv, self.restart_rc, "", "" if self.restart_rc == 0 else "boom\n"
                )
            return subprocess.CompletedProcess(argv, 0, "", "")
        if command[0] == "journalctl":
            text = "\n".join(f"journal-line-{index}" for index in range(1, self.journal_lines + 1))
            return subprocess.CompletedProcess(argv, 0, text, "")
        raise AssertionError(f"unexpected command: {command}")

    # ── 断言辅助 ──
    def restarted_units(self) -> list[str]:
        return [call[-1] for call in self.calls if call[0] == "systemctl" and call[2] == "restart"]


@pytest.fixture()
def fake(monkeypatch):
    system = FakeSystem()

    def install(**kwargs):
        system.__init__(**kwargs)
        monkeypatch.setattr(restart_cmd.subprocess, "run", system)
        monkeypatch.setattr(
            restart_cmd, "shutil", SimpleNamespace(which=lambda name: f"/usr/bin/{name}")
        )
        return system

    return install


# ── 1. 就绪判定 ─────────────────────────────────────────────────────


def test_restart_waits_for_fresh_ready_marker(home, fake, capsys):
    system = fake()
    _marker(home, "alpha", updated_at=time.time() + 5)
    assert _restart(home) == 0
    assert system.restarted_units() == ["shepherd-alpha.service"]
    assert "已就绪" in capsys.readouterr().out


def test_restart_marker_from_before_restart_is_not_ready(home, fake, capsys):
    system = fake(journal_lines=25)
    _marker(home, "alpha", updated_at=time.time() - 600)
    assert _restart(home, timeout=0.0) == 4
    err = capsys.readouterr().err
    assert "未就绪" in err
    assert system.restarted_units() == ["shepherd-alpha.service"]


def test_restart_pending_marker_is_not_ready(home, fake, capsys):
    """``updated_at`` 新但 ``ready: false`` = 启动中，不能报「已就绪」."""
    fake()
    _marker(home, "alpha", updated_at=time.time() + 5, ready=False)
    assert _restart(home, timeout=0.0) == 4
    assert "未就绪" in capsys.readouterr().err


def test_restart_timeout_prints_last_20_journal_lines(home, fake, capsys):
    fake(journal_lines=30, active=False)
    assert _restart(home, timeout=0.0) == 4
    err = capsys.readouterr().err
    assert "journal 末 20 行" in err
    assert "journal-line-30" in err
    assert "journal-line-11" in err
    assert "journal-line-10" not in err


def test_restart_command_failure_exits_4(home, fake, capsys):
    system = fake(restart_rc=1, journal_lines=3)
    assert _restart(home) == 4
    err = capsys.readouterr().err
    assert "失败" in err
    assert "boom" in err
    assert system.restarted_units() == ["shepherd-alpha.service"]


# ── 2. 权限矩阵（human / admin / agent / anonymous）──────────────────


def test_human_may_restart_any_profile(home, fake, capsys):
    """human（终端、无 SHEPHERD_PROFILE）：重启自己 / 重启别人都放行."""
    system = fake()
    _marker(home, "alpha", updated_at=time.time() + 5)
    assert _restart(home, id="alpha") == 0
    _marker(home, "beta", updated_at=time.time() + 5)
    assert _restart(home, id="beta") == 0
    assert system.restarted_units() == ["shepherd-alpha.service", "shepherd-beta.service"]


def test_agent_restart_self_is_refused(home, fake, monkeypatch, capsys):
    """普通羊重启自己 ⇒ 拒绝（会把正在回答的这一回合挟断），并且连 systemctl 都没碰."""
    system = fake()
    _as_agent(monkeypatch, "alpha")
    assert _restart(home, id="alpha") == 2
    err = capsys.readouterr().err
    assert "请让管理员" in err
    assert system.calls == []


def test_agent_restart_other_is_refused(home, fake, monkeypatch, capsys):
    system = fake()
    _as_agent(monkeypatch, "alpha")
    assert _restart(home, id="beta", allow_other=True, reason="想把 beta 踢起来") == 2
    err = capsys.readouterr().err
    assert "不得重启别人的 profile" in err
    assert system.calls == []


def test_anonymous_restart_is_refused(home, fake, monkeypatch, capsys):
    system = fake()
    monkeypatch.setattr(restart_cmd, "_is_tty", lambda: False)
    assert _restart(home, id="alpha") == 2
    assert "非终端调用" in capsys.readouterr().err
    assert system.calls == []


def test_admin_may_restart_self(home, fake, monkeypatch):
    system = fake()
    _add_admin(home)
    _as_admin(monkeypatch)
    _marker(home, "admin", updated_at=time.time() + 5)
    assert _restart(home, id="admin") == 0
    assert system.restarted_units() == ["shepherd-listener.service"]


def test_admin_cross_restart_requires_reason(home, fake, monkeypatch, capsys):
    system = fake()
    _add_admin(home)
    _as_admin(monkeypatch)
    assert _restart(home, id="alpha", allow_other=True) == 2
    assert "--reason" in capsys.readouterr().err
    assert system.restarted_units() == []


def test_admin_cross_restart_requires_allow_other(home, fake, monkeypatch, capsys):
    system = fake()
    _add_admin(home)
    _as_admin(monkeypatch)
    assert _restart(home, id="alpha", reason="重启 alpha") == 2
    assert "--allow-other" in capsys.readouterr().err
    assert system.restarted_units() == []


def test_admin_cross_restart_needs_no_tty_and_writes_audit(
    home, fake, monkeypatch, tmp_path
):
    """admin 跨 profile 重启：无 TTY、带 --reason ⇒ 成功且 audit 有记录."""
    system = fake()
    _add_admin(home)
    _as_admin(monkeypatch)
    monkeypatch.setattr(restart_cmd, "_is_tty", lambda: False)
    _marker(home, "alpha", updated_at=time.time() + 5)
    assert _restart(home, id="alpha", allow_other=True, reason="alpha 卡死了") == 0
    assert system.restarted_units() == ["shepherd-alpha.service"]

    rows = sqlite3.connect(tmp_path / "audit.db").execute(
        "SELECT tool_name, target, reason, decision, operator_profile, operator_role, "
        "unit, matched FROM self_guard_events"
    ).fetchall()
    assert len(rows) == 1
    tool, target, reason, decision, operator, role, unit, matched = rows[0]
    assert tool == "profile.restart"
    assert target == "shepherd-alpha.service"
    assert "alpha 卡死了" in reason
    assert decision == "allow"
    assert operator == "admin"
    assert role == "platform-admin"
    assert unit == "shepherd-listener.service"
    assert matched == "shepherd-alpha.service"


def test_impersonated_admin_from_wrong_unit_is_refused(home, fake, monkeypatch, capsys):
    """冒充：``SHEPHERD_PROFILE=admin`` 但进程在别的单元 ⇒ 拒绝并报「单元不符」."""
    system = fake()
    _add_admin(home)
    _as(monkeypatch, "admin", "shepherd-beta-gateway.service")
    assert _restart(home, id="alpha", allow_other=True, reason="x") == 3
    err = capsys.readouterr().err
    assert "单元不符" in err
    assert system.calls == []


def test_admin_restart_with_foreign_unit_is_audited(home, fake, monkeypatch, tmp_path):
    """admin 用 ``--unit`` 指到**别人的**单元：即便目标是自己，也要留痕."""
    fake()
    _add_admin(home)
    _as_admin(monkeypatch)
    assert (
        _restart(home, id="admin", unit="shepherd-alpha.service", timeout=0.0)
        == restart_cmd.EXIT_NOT_READY
    )
    rows = sqlite3.connect(tmp_path / "audit.db").execute(
        "SELECT tool_name, target, operator_profile, unit FROM self_guard_events"
    ).fetchall()
    assert rows == [("profile.restart", "shepherd-alpha.service", "admin",
                     "shepherd-listener.service")]


def test_unreadable_cgroup_fails_closed(home, fake, monkeypatch, capsys):
    system = fake()
    _add_admin(home)
    _as_admin(monkeypatch)
    monkeypatch.setattr(operator_mod, "cgroup_text", lambda: None)
    assert _restart(home, id="admin") == 3
    err = capsys.readouterr().err
    assert "无法证明身份" in err
    assert "/proc/self/cgroup" in err
    assert system.calls == []


# ── 3. 单元名单真源 / 一号多 profile ────────────────────────────────


def test_admin_role_derives_listener_unit(home, fake):
    admin = home / "profiles" / "admin"
    _write(admin / "profile.yaml", ADMIN.format(name="管理员"))
    system = fake()
    _marker(home, "admin", updated_at=time.time() + 5)
    assert _restart(home, id="admin") == 0
    assert system.restarted_units() == ["shepherd-listener.service"]


def test_unit_serving_many_profiles_requires_explicit_unit(home, fake, capsys):
    """真正的「一号多身份」：两个管理员都会解析到同一个 listener ⇒ 仍拒绝盲重启."""
    for profile in ("admin", "admin2"):
        _write(
            home / "profiles" / profile / "profile.yaml", ADMIN.format(name=profile)
        )
    # 线上只有实例级 listener（两位管理员都没有自己的 shepherd-<p>.service）⇒
    # 探测结果确实都落在同一个单元上 —— 这才是旧的「一号多 profile」场景。
    system = fake(unit_files={"shepherd-listener.service"})
    assert _restart(home, id="admin") == 2
    err = capsys.readouterr().err
    assert "拒绝盲重启" in err
    assert "--unit" in err
    assert system.restarted_units() == []

    _marker(home, "admin", updated_at=time.time() + 5)
    assert _restart(home, id="admin", unit="shepherd-listener.service") == 0
    assert system.restarted_units() == ["shepherd-listener.service"]


def test_two_admins_each_resolve_their_own_unit(home, fake, capsys):
    """多个 platform-admin + 各自单元不同 ⇒ 不再共享候选误判（issue #104）.

    muyangren 仍跑在既有 ``shepherd-listener.service``（canonical 兼容），jovi 跑在
    自己的 ``shepherd-jovi.service``。两者都能不带 ``--unit`` 重启；原来的候选顺序
    与 sharing guard 会把它们都当成「共用 listener」而拒绝。
    """
    for profile in ("jovi", "muyangren"):
        _write(
            home / "profiles" / profile / "profile.yaml", ADMIN.format(name=profile)
        )
    system = fake(unit_files={
        "shepherd-listener.service", "shepherd-jovi.service",
    })
    _marker(home, "jovi", updated_at=time.time() + 5)
    assert _restart(home, id="jovi") == 0
    assert system.restarted_units() == ["shepherd-jovi.service"]

    _marker(home, "muyangren", updated_at=time.time() + 5)
    assert _restart(home, id="muyangren") == 0
    assert system.restarted_units() == [
        "shepherd-jovi.service", "shepherd-listener.service",
    ]


# ── 4. 配置错（不重试）── 退出码 2 ─────────────────────────────────


def test_missing_unit_exits_2(home, fake, capsys):
    system = fake(load_state="not-found")
    assert _restart(home) == 2
    err = capsys.readouterr().err
    assert "单元不存在" in err
    assert system.restarted_units() == []


def test_missing_profile_exits_2(home, fake, capsys):
    fake()
    assert _restart(home, id="ghost") == 2
    assert "不存在" in capsys.readouterr().err


def test_no_target_exits_2(home, fake, capsys):
    fake()
    assert _restart(home, id=None) == 2
    assert "无法确定 profile" in capsys.readouterr().err


def test_no_systemctl_exits_2(home, fake, monkeypatch, capsys):
    fake()
    monkeypatch.setattr(
        restart_cmd, "shutil", SimpleNamespace(which=lambda name: None)
    )
    assert _restart(home) == 2
    assert "systemctl" in capsys.readouterr().err


# ── 5. 线上形态探测 · Probe the real unit table (本卡的根因) ──────────


def test_legacy_gateway_suffix_is_discovered(home, fake):
    """线上只有历史命名 ``shepherd-<p>-gateway.service`` ⇒ 探测命中它，不再误报不存在.

    这正是 2026-12 的事故形态：生成器按角色产出 ``shepherd-<p>.service``，六个线上
    网关单元却全叫 ``-gateway``。判据必须落在**探测到的那个单元**上。
    """
    system = fake(unit_files={"shepherd-alpha-gateway.service"})
    _marker(home, "alpha", updated_at=time.time() + 5)
    assert _restart(home) == 0
    assert system.restarted_units() == ["shepherd-alpha-gateway.service"]


def test_canonical_name_wins_and_duplicates_are_flagged(home, fake, capsys):
    """两种形态并存 ⇒ 用规范名（候选表第一个），并提示双连风险。"""
    system = fake(unit_files={"shepherd-alpha.service", "shepherd-alpha-gateway.service"})
    _marker(home, "alpha", updated_at=time.time() + 5)
    assert _restart(home) == 0
    assert system.restarted_units() == ["shepherd-alpha.service"]
    err = capsys.readouterr().err
    assert "多个候选单元" in err
    assert "双连" in err


def test_missing_unit_error_lists_probed_names(home, fake, capsys):
    """候选全不命中 ⇒ 报「单元不存在」，并把**探测过的名字**列出来（不猜）。"""
    system = fake(unit_files=set())
    assert _restart(home) == 2
    err = capsys.readouterr().err
    assert "单元不存在" in err
    assert "shepherd-alpha.service" in err
    assert "shepherd-alpha-gateway.service" in err
    assert "探测过" in err
    assert system.restarted_units() == []


def test_admin_missing_unit_lists_three_candidates(home, fake, capsys):
    """管理员身份 ⇒ 候选有三个（listener / -gateway / 规范名），报错里都要出现。"""
    admin = home / "profiles" / "admin"
    _write(admin / "profile.yaml", ADMIN.format(name="管理员"))
    fake(unit_files=set())
    assert _restart(home, id="admin") == 2
    err = capsys.readouterr().err
    for name in (
        "shepherd-listener.service",
        "shepherd-admin-gateway.service",
        "shepherd-admin.service",
    ):
        assert name in err, err


def test_probe_inconclusive_still_attempts_preferred_name(home, fake, monkeypatch, capsys):
    """探测取不到结论（systemctl 异常）⇒ 不假装不存在，按首选名继续并说明。"""
    system = fake()
    _marker(home, "alpha", updated_at=time.time() + 5)

    def broken(argv, **kwargs):
        command = tuple(argv)
        system.calls.append(command)
        if command[0] == "systemctl" and command[2] == "list-unit-files":
            return subprocess.CompletedProcess(argv, 3, "", "probe failed\n")
        if command[0] == "systemctl" and command[2] == "is-active":
            return subprocess.CompletedProcess(argv, 0, "active\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(restart_cmd.subprocess, "run", broken)
    assert _restart(home) == 0
    assert system.restarted_units() == ["shepherd-alpha.service"]
    assert "探测不到单元表" in capsys.readouterr().err
