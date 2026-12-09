"""CLI 入口（`~/.local/bin/shepherd`）在安装器上的验收。

对齐 ``docs/design/configuration.md`` §7.1（一键安装）与「安装器补 CLI 全局入口」卡的判据：

  L1 —— 装完 CLI 入口可用：`~/.local/bin/shepherd` → **软链**到 `<落点>/.venv/bin/shepherd`；
        `~/.local/bin` **不在** `$PATH` ⇒ 明确提示（该加什么、加到哪），
        且**不擅自改用户的 shell rc**
  L2 —— 幂等：`ln -sfn`（重复跑只重指、不报错、不留第二份）；落点搬迁后重跑能重指
  L3 —— **绝不接管用户文件**：目标已存在且不是本安装器的软链（普通文件 / 指向别处的软链）
        ⇒ **只告警、不覆盖**，原文件逐字不变
  L4 —— `--no-link` 只跳过建链：九阶段照常跑完、退出码不变、`~/.local/bin` 下什么都没有
  L5 —— 判断项：`shepherd-body` **不**一并建链（理由见 `scripts/install.sh` 的「CLI 入口」段）
  L6 —— doctor 侧由 ``tests/test_install_doctor.py`` 的 B5 组钉住（同一实现、同一措辞）

分层（为什么不是全跑端到端）
    默认（无外部依赖）用安装器的**子命令** ``link`` 打桩落点 —— 它不认识 venv，只认
    「落点里有 `<落点>/.venv/bin/shepherd`」，于是建链的三条纪律可以在任意 CI 上
    **离线、秒级**判读。
    `--no-link` 是**九阶段**里的开关，故那组用例真跑安装器：落点用「自造的可编辑安装
    检出」（git 检出 + 真 venv 形态垫片）+ **假 uv**（`uv sync` 只回 0）
    ⇒ 九阶段一路走到 ``stage_complete``，判据落在**真落盘的软链**上（不靠自述），
    且不建真 venv、不联网。

登录 home 口径（**不许**用会话 `$HOME` 猜）
    期望落点一律由**显式入参**（隔离 HOME）推导；真实登录 home 只经 :func:`_login_home`
    （passwd）取用，且只用于**反向断言**「重定向后真实登录 home 一个字节没动」。

全部用例跑在 tmp 上：不碰 ``$SHEPHERD_HOME``、不碰 ``~/.config/systemd/user``、不联网，
也**不往真实登录 home 的 `~/.local/bin` 里写任何东西**。

Design: docs/design/configuration.md §7.1
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"


# ══════════════════════════════════════════════════════════════════════
# 夹具 · helpers
# ══════════════════════════════════════════════════════════════════════


def _out(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout + proc.stderr


def _login_home() -> Path:
    """**登录 home**（按 passwd 取）—— 刻意不看 `$HOME`。

    会话 `$HOME` 可能被改写（子进程被换了 HOME / 容器 / CI / `su` 不带 `-l`）。本文件里
    它只有两个用途：① **反向断言**「重定向 HOME 后真实登录 home 没被动过」；
    ② 需要谈「登录 home」时有个**不靠 `$HOME`** 的口径。passwd 取不到 ⇒ 兜底 `$HOME`
    （判不出就不猜）。
    """
    try:
        import pwd

        home = pwd.getpwuid(os.getuid()).pw_dir
        if home:
            return Path(home)
    except (ImportError, KeyError, OSError):
        pass
    env_home = os.environ.get("HOME")
    return Path(env_home) if env_home else Path(os.path.expanduser("~"))


def _entry_checkout(root: Path, name: str = "dest", *, with_body: bool = False) -> Path:
    """只造「落点里有框架 CLI 入口」这一态（``link`` 子命令只认这一件）。

    ``with_body=True`` 再放一个 ``shepherd-body`` —— 用来钉「它**不**一并建链」。
    """
    checkout = root / name
    bindir = checkout / ".venv" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    cli = bindir / "shepherd"
    cli.write_text('#!/bin/sh\necho fake-shepherd "$@"\n')
    cli.chmod(0o755)
    if with_body:
        body = bindir / "shepherd-body"
        body.write_text("#!/bin/sh\necho fake-body\n")
        body.chmod(0o755)
    return checkout


def _installable_checkout(root: Path, name: str = "dest") -> Path:
    """一个**能一路跑到 stage_complete** 的自造落点（离线；不建真 venv）。

    构成与 ``tests/test_install_doctor.py::_checkout_with_venv`` 同一手法（那是「落点自带
    解释器」的既有约定）：git 检出（第 2 阶段复用）+ ``.venv/bin/python`` 垫片
    （``pyvenv.cfg`` + site-packages 软链 —— 少了这两样解释器会退回 base 前缀，
    ``import shepherd`` 直接 ModuleNotFoundError）⇒ 第 3/4 阶段的硬闸都能过。
    再加 ``uv.lock``（把第 4 阶段导向 `uv sync` 分支——由假 uv 回 0）与框架 console script。
    """
    checkout = root / name
    checkout.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(checkout), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", "init"],
        cwd=str(checkout), check=True, capture_output=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"},
    )
    os.symlink(REPO_ROOT / "src", checkout / "src")
    (checkout / "uv.lock").write_text("")

    venv = checkout / ".venv"
    (venv / "bin").mkdir(parents=True)
    venv_py = venv / "bin" / "python"
    os.symlink(sys.executable, venv_py)
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    site = venv / "lib" / ver / "site-packages"
    site.parent.mkdir(parents=True)
    os.symlink(sysconfig.get_paths()["purelib"], site)
    (venv / "pyvenv.cfg").write_text(
        f"home = {Path(os.path.realpath(sys.executable)).parent}\n"
        "include-system-site-packages = false\n"
        f"version = {sys.version.split()[0]}\n"
    )
    cli = venv / "bin" / "shepherd"
    cli.write_text('#!/bin/sh\necho fake-shepherd "$@"\n')
    cli.chmod(0o755)

    probe = subprocess.run(
        [str(venv_py), "-c", "import shepherd"],
        capture_output=True, text=True, check=False, env={**os.environ}, cwd=str(root),
    )
    assert probe.returncode == 0, (
        "自造落点的解释器必须能 import shepherd（安装器第 4 阶段的硬闸口径）: "
        f"{probe.stderr.strip()[:200]}"
    )
    return checkout


def _fake_uv_dir(root: Path) -> Path:
    """假的 `uv`（PATH 前置）：安装器只用到 `--version` 与 `sync`，一律成功。

    为什么需要它：第 4 阶段 `[ -f uv.lock ] && ensure_uv` 才走 `uv sync` 分支 ——
    没有它就会退到 `pip install -e`（要网络/真依赖），用例就不再离线稳定。
    """
    bin_dir = root / "fakeuv"
    bin_dir.mkdir(parents=True, exist_ok=True)
    uv = bin_dir / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  --version|-V) echo "uv 0.0.0 (fake)" ;;\n'
        "esac\n"
        "exit 0\n"
    )
    uv.chmod(0o755)
    return bin_dir


def _run(
    tmp_path: Path,
    *args: str,
    home: Path | None = None,
    extra_env: dict | None = None,
    no_tty: bool = True,
    timeout: int = 300,
) -> tuple[subprocess.CompletedProcess, Path]:
    """在**隔离 HOME** 里真跑安装器；返回 ``(proc, home)``。

    ``no_tty``（``setsid``）默认 True：本文件不判「有没有控制终端」，摘要它只为两条 ——
    非交互路径可预期、且人类在自己的终端里跑 pytest 时用例不被向导/牧笛一问拦住。
    """
    home = home or (tmp_path / "home")
    home.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "HOME": str(home),
        "SHEPHERD_HOME": str(home / ".shepherd"),
        "SHEPHERD_INSTALL_VERBOSE": "1",
        "SHEPHERD_INSTALL_LANG": "zh",
    }
    env.pop("SHEPHERD_PROFILE", None)
    env.update(extra_env or {})

    if no_tty and shutil.which("setsid") is None:
        pytest.skip("需要 setsid 造「无控制终端」的环境")

    inner = f"bash {shlex.quote(str(INSTALL_SH))} " + " ".join(shlex.quote(a) for a in args)
    if no_tty:
        inner = "setsid -w " + inner
    proc = subprocess.run(
        ["bash", "-c", inner],
        capture_output=True, text=True, check=False,
        stdin=subprocess.DEVNULL, env=env, cwd=str(tmp_path), timeout=timeout,
    )
    return proc, home


def _run_link(
    tmp_path: Path,
    checkout: Path,
    *,
    home: Path | None = None,
    path_override: str | None = None,
    timeout: int = 120,
) -> tuple[subprocess.CompletedProcess, Path]:
    """跑**子命令** ``link``（与收尾那条路径同一份实现）—— 判据落在真落盘的软链上。"""
    extra_env = {"PATH": path_override} if path_override is not None else None
    return _run(tmp_path, "link", "--dir", str(checkout), home=home,
                extra_env=extra_env, timeout=timeout)


def _linked(home: Path) -> Path:
    return home / ".local" / "bin" / "shepherd"


def _run_offline_install(
    tmp_path: Path, dest: Path, *args: str, home: Path | None = None
) -> tuple[subprocess.CompletedProcess, Path]:
    """真跑九阶段（到 ``stage_complete``）—— 离线（假 uv）+ 非交互（``--skip-flute``）。

    恒带的开关：``--skip-profile --no-enable --skip-flute``（不建身份 / 不碰 systemd /
    不问牧笛）—— 本组只关心「装完 CLI 入口在不在」。
    """
    fake_uv = _fake_uv_dir(tmp_path)
    path = f"{fake_uv}{os.pathsep}{os.environ['PATH']}"
    return _run(
        tmp_path,
        "--skip-profile", "--no-enable", "--skip-flute",
        "--dir", str(dest), "--unit-dir", str(tmp_path / "units"), *args,
        home=home, extra_env={"PATH": path}, timeout=300,
    )


# ══════════════════════════════════════════════════════════════════════
# L1 · 建链成功 + PATH 提示
# ══════════════════════════════════════════════════════════════════════


def test_link_creates_cli_entry_and_warns_when_dir_not_on_path(tmp_path):
    """建链成功：`~/.local/bin/shepherd` → `<落点>/.venv/bin/shepherd`；不在 PATH 时明说。"""
    checkout = _entry_checkout(tmp_path)
    proc, home = _run_link(tmp_path, checkout)
    out = _out(proc)

    assert proc.returncode == 0, out
    link = _linked(home)
    assert link.is_symlink(), out
    assert os.readlink(link) == str(checkout / ".venv" / "bin" / "shepherd"), out

    # 不许静默：说清**加什么、加到哪**（export 那一行 + 该落到哪个 rc）
    assert "不在 $PATH" in out, out
    assert f'export PATH="{home}/.local/bin:$PATH"' in out, out
    assert "~/.bashrc" in out and "~/.profile" in out, out
    # 且**不擅自改**用户的 shell rc
    assert not (home / ".bashrc").exists(), "擅自创建了 shell rc"
    assert not (home / ".profile").exists(), "擅自创建了 shell rc"


def test_link_reports_already_on_path_without_warning(tmp_path):
    """`~/.local/bin` 已在 `$PATH` ⇒ 报「已在 PATH」，**不**再唠叨「不在 PATH」。"""
    checkout = _entry_checkout(tmp_path)
    home = tmp_path / "home"
    path = f"{home / '.local' / 'bin'}{os.pathsep}{os.environ['PATH']}"
    proc, _ = _run_link(tmp_path, checkout, home=home, path_override=path)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert _linked(home).is_symlink(), out
    assert "已在 $PATH" in out, out
    assert "不在 $PATH" not in out, out


# ══════════════════════════════════════════════════════════════════════
# L2 · 幂等 + 重指
# ══════════════════════════════════════════════════════════════════════


def test_link_is_idempotent_and_repoints_its_own_link(tmp_path):
    """重复跑只重指（不留第二份）；落点换了 ⇒ 同一条链被重指（不误报「外来文件」）。"""
    first = _entry_checkout(tmp_path, "dest-a")
    second = _entry_checkout(tmp_path, "dest-b")
    home = tmp_path / "home"

    proc1, _ = _run_link(tmp_path, first, home=home)
    assert proc1.returncode == 0, _out(proc1)
    link = _linked(home)
    assert os.readlink(link) == str(first / ".venv" / "bin" / "shepherd")

    proc2, _ = _run_link(tmp_path, first, home=home)
    assert proc2.returncode == 0, _out(proc2)
    assert os.readlink(link) == str(first / ".venv" / "bin" / "shepherd")

    proc3, _ = _run_link(tmp_path, second, home=home)
    out3 = _out(proc3)
    assert proc3.returncode == 0, out3
    assert os.readlink(link) == str(second / ".venv" / "bin" / "shepherd"), out3
    assert "不覆盖" not in out3, out3
    # 只有一份：bin 目录下就这一个入口
    assert sorted(p.name for p in (home / ".local" / "bin").iterdir()) == ["shepherd"]


# ══════════════════════════════════════════════════════════════════════
# L3 · 外来同名文件 / 外来软链：只告警、不覆盖
# ══════════════════════════════════════════════════════════════════════


def test_foreign_regular_file_is_never_overwritten(tmp_path):
    """别人放的同名**普通文件** ⇒ 只告警不覆盖，原文件逐字不变。"""
    checkout = _entry_checkout(tmp_path)
    home = tmp_path / "home"
    bindir = home / ".local" / "bin"
    bindir.mkdir(parents=True)
    foreign = bindir / "shepherd"
    body = "#!/bin/sh\necho i-am-the-user-not-the-installer\n"
    foreign.write_text(body)
    foreign.chmod(0o755)

    proc, _ = _run_link(tmp_path, checkout, home=home)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "不覆盖" in out, out
    assert not foreign.is_symlink(), "接管了用户的文件"
    assert foreign.read_text() == body, "用户的文件被改动了"


def test_foreign_symlink_is_never_overwritten(tmp_path):
    """**指向别处**的软链（不是本安装器的入口形态）⇒ 同样只告警、不重指。"""
    checkout = _entry_checkout(tmp_path)
    home = tmp_path / "home"
    bindir = home / ".local" / "bin"
    bindir.mkdir(parents=True)
    elsewhere = tmp_path / "somewhere-else"
    elsewhere.write_text("#!/bin/sh\necho else\n")
    foreign = bindir / "shepherd"
    os.symlink(elsewhere, foreign)

    proc, _ = _run_link(tmp_path, checkout, home=home)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "不覆盖" in out, out
    assert os.readlink(foreign) == str(elsewhere), "重指了别人的软链"


def test_missing_cli_entry_skips_linking_without_dangling_symlink(tmp_path):
    """落点里没有 CLI 入口 ⇒ 明确跳过（**不落悬空软链**），且不改退出码。"""
    empty = tmp_path / "dest"
    (empty / ".venv" / "bin").mkdir(parents=True)
    home = tmp_path / "home"

    proc, _ = _run_link(tmp_path, empty, home=home)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "落点里没有 CLI 入口" in out, out
    assert not _linked(home).exists() and not _linked(home).is_symlink(), out


# ══════════════════════════════════════════════════════════════════════
# L5 · 判断项：shepherd-body 不一并建链
# ══════════════════════════════════════════════════════════════════════


def test_shepherd_body_is_not_linked(tmp_path):
    """`shepherd-body`（框架 SOUL 执行体入口）**不**建全局链接（理由见 install.sh）。"""
    checkout = _entry_checkout(tmp_path, with_body=True)
    home = tmp_path / "home"

    proc, _ = _run_link(tmp_path, checkout, home=home)
    assert proc.returncode == 0, _out(proc)
    assert _linked(home).is_symlink(), _out(proc)
    assert not (home / ".local" / "bin" / "shepherd-body").exists(), "多建了 shepherd-body 链接"
    assert not (home / ".local" / "bin" / "shepherd-body").is_symlink()


# ══════════════════════════════════════════════════════════════════════
# L4 · `--no-link`（九阶段里的开关）—— 真跑安装器，判据落在落盘结果上
# ══════════════════════════════════════════════════════════════════════


def test_install_completes_and_links_the_cli_entry(tmp_path):
    """九阶段真跑完 ⇒ 落完成标记**且** CLI 入口软链就位（「装完就可用」）。"""
    dest = _installable_checkout(tmp_path)
    home = tmp_path / "home"

    proc, _ = _run_offline_install(tmp_path, dest, home=home)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "9/9 complete" in out, out
    assert (home / ".shepherd" / ".shepherd-bootstrap-complete").exists(), out
    link = _linked(home)
    assert link.is_symlink(), out
    assert os.readlink(link) == str(dest / ".venv" / "bin" / "shepherd"), out


def test_no_link_skips_linking_and_leaves_nothing_behind(tmp_path):
    """`--no-link` ⇒ 九阶段照跑完（标记仍在），但 `~/.local/bin` 下一个字节都不落。"""
    dest = _installable_checkout(tmp_path)
    home = tmp_path / "home"

    proc, _ = _run_offline_install(tmp_path, dest, "--no-link", home=home)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "跳过 CLI 入口建链" in out, out
    assert (home / ".shepherd" / ".shepherd-bootstrap-complete").exists(), out
    assert not (home / ".local" / "bin").exists(), out
    assert not _linked(home).is_symlink(), out


def test_dry_run_plans_the_link_without_writing_it(tmp_path):
    """`--dry-run` 只印计划（含建链/跳过两条），一个软链都不落。"""
    dest = _entry_checkout(tmp_path)
    home = tmp_path / "home"

    planned, _ = _run(tmp_path, "--skip-profile", "--dry-run", "--dir", str(dest), home=home)
    assert planned.returncode == 0, _out(planned)
    assert "将 建 CLI 入口软链" in _out(planned), _out(planned)
    assert not (home / ".local").exists(), _out(planned)

    skipped, _ = _run(
        tmp_path, "--skip-profile", "--dry-run", "--no-link", "--dir", str(dest), home=home
    )
    assert skipped.returncode == 0, _out(skipped)
    assert "跳过 CLI 入口建链" in _out(skipped), _out(skipped)


def test_linked_entry_resolves_on_path_after_offline_install(tmp_path):
    """装完之后：把入口目录放进 `$PATH` ⇒ `command -v shepherd` 解析得到该软链。"""
    dest = _installable_checkout(tmp_path)
    home = tmp_path / "home"
    bin_dir = home / ".local" / "bin"

    proc, _ = _run_offline_install(
        tmp_path, dest, home=home,
    )
    assert proc.returncode == 0, _out(proc)
    assert "已在 $PATH" not in _out(proc)      # 隔离 HOME 的 .local/bin 本不在 PATH

    resolved = subprocess.run(
        ["bash", "-c", "command -v shepherd"],
        capture_output=True, text=True, check=False,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
    )
    assert resolved.returncode == 0, resolved.stderr
    assert Path(resolved.stdout.strip()).resolve() == (
        dest / ".venv" / "bin" / "shepherd"
    ).resolve(), resolved.stdout


# ══════════════════════════════════════════════════════════════════════
# L6 · 登录 home 口径：重定向后真实登录 home 一个字节不动
# ══════════════════════════════════════════════════════════════════════


def _real_link_state(login_home: Path) -> tuple[bool, str | None]:
    """真实登录 home 里 `~/.local/bin/shepherd` 的形态快照（判「没被动过」）。"""
    real = login_home / ".local" / "bin" / "shepherd"
    if not real.is_symlink():
        return (real.exists(), None)
    return (True, os.readlink(real))


def test_redirected_home_never_touches_the_real_login_home(tmp_path):
    """重定向 HOME ⇒ 落点在**重定向 home** 下；真实登录 home 逐字不变。

    登录 home 按 passwd 取（:func:`_login_home`）—— 不用会话 `$HOME` 猜。
    """
    login = _login_home()
    before = _real_link_state(login)

    checkout = _entry_checkout(tmp_path)
    home = tmp_path / "home"
    proc, _ = _run_link(tmp_path, checkout, home=home)
    assert proc.returncode == 0, _out(proc)
    assert _linked(home).is_symlink(), _out(proc)
    assert os.readlink(_linked(home)) == str(checkout / ".venv" / "bin" / "shepherd")

    assert _real_link_state(login) == before, (
        f"重定向 HOME 后仍改动了真实登录 home（{login}/.local/bin/shepherd）"
    )


# ══════════════════════════════════════════════════════════════════════
# 可发现性：用法里得有这个开关与子命令
# ══════════════════════════════════════════════════════════════════════


def test_usage_documents_the_link_entry_and_no_link_flag():
    proc = subprocess.run(
        ["bash", str(INSTALL_SH), "--help"], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, _out(proc)
    assert "link" in proc.stdout
    assert "--no-link" in proc.stdout
