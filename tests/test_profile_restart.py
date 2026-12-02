"""``shepherd profile restart`` —— 重启 + **就绪判定**（本卡验收）.

钉住四件事：

1. **单元名单真源**：走 ``deploy/service_unit.resolve_unit_name``（``platform-admin``
   ⇒ ``shepherd-listener.service``，其余 ⇒ ``shepherd-<profile>.service``），CLI 不另拼。
2. **默认拒绝自重启**；``--allow-self`` 另需 TTY。
3. **就绪不是 active**：单元 active **且** ``gateway.ready.json`` 的 ``updated_at``
   晚于重启时刻、且 ``ready: true``；超时 ⇒ 打印 journal 末 20 行、退出码 4。
4. **一号多 profile 拒绝盲重启**（要求显式 ``--unit``）；退出码 ``0/2/4`` 各归其位。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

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
    return base


def _ns(base: Path, **kwargs) -> argparse.Namespace:
    payload = {
        "command": "profile",
        "profile_action": "restart",
        "id": "alpha",
        "unit": None,
        "allow_self": False,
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


# ── 2. 自重启闸 ─────────────────────────────────────────────────────


def test_restart_self_is_refused_by_default(home, fake, monkeypatch, capsys):
    system = fake()
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    assert _restart(home, id="alpha") == 2
    err = capsys.readouterr().err
    assert "默认拒绝自重启" in err
    assert system.calls == []  # 连 systemctl 都没碰


def test_allow_self_without_tty_is_refused(home, fake, monkeypatch, capsys):
    system = fake()
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    monkeypatch.setattr(restart_cmd, "_is_tty", lambda: False)
    assert _restart(home, id="alpha", allow_self=True) == 2
    assert "TTY" in capsys.readouterr().err
    assert system.calls == []


def test_allow_self_with_tty_proceeds(home, fake, monkeypatch):
    system = fake()
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    _marker(home, "alpha", updated_at=time.time() + 5)
    assert _restart(home, allow_self=True) == 0
    assert system.restarted_units() == ["shepherd-alpha.service"]


# ── 3. 单元名单真源 / 一号多 profile ────────────────────────────────


def test_admin_role_derives_listener_unit(home, fake):
    admin = home / "profiles" / "admin"
    _write(admin / "profile.yaml", ADMIN.format(name="管理员"))
    system = fake()
    _marker(home, "admin", updated_at=time.time() + 5)
    assert _restart(home, id="admin") == 0
    assert system.restarted_units() == ["shepherd-listener.service"]


def test_unit_serving_many_profiles_requires_explicit_unit(home, fake, capsys):
    for profile in ("admin", "admin2"):
        _write(
            home / "profiles" / profile / "profile.yaml", ADMIN.format(name=profile)
        )
    system = fake()
    assert _restart(home, id="admin") == 2
    err = capsys.readouterr().err
    assert "拒绝盲重启" in err
    assert "--unit" in err
    assert system.restarted_units() == []

    _marker(home, "admin", updated_at=time.time() + 5)
    assert _restart(home, id="admin", unit="shepherd-listener.service") == 0
    assert system.restarted_units() == ["shepherd-listener.service"]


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
