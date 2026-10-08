"""doctor 自检 · 定向验收（D11–D15）。

对齐 ``docs/design/configuration.md`` §7.6 与「doctor」卡片 D11–D15 的判据：

  D11 —— 入口 = 安装器子命令 ``bash scripts/install.sh doctor``；**智能体起不来时也能跑**
          （不依赖网关进程、不 import 网关；缺 venv / 依赖装不上也要跑完给结论）
  D12 —— 一行一检查 ``[OK]/[WARN]/[FAIL] <检查项> — <结论>``，非 OK 附一条修复命令；
          退出码：无 FAIL ⇒ 0，有 FAIL ⇒ 1
  D13 —— 分层检查 A 环境 / B 检出与运行环境 / C 身份与配置 / D 服务 / E 日志特征 /
          F 数据面 / G 出站可达性 / H 框架校验
  D14 —— 只读（不改文件、不落值；DB 只读 URI + 2s 超时）
  D15 —— 与零参数向导卡串行（同文件先后改，本用例只关心 doctor 面）

另含「**建 venv 的能力**」一组（A6 ↔ 安装器第 1/3 步的**同源判据**）：裸 Ubuntu
（无 uv、也无 ensurepip）时第 1 步就该停并给出可复制修复命令；确有 venv 能力而
第 3 步仍失败时，保留 Python 的原始 stderr 并追加一行修复指引。

分层（为什么不是全跑端到端）
    所有用例都在**隔离 HOME + 临时 --unit-dir** 里跑真 doctor；需要「systemd 视角」的
    用例用**假 systemctl / 假 journalctl**（PATH 前置）接管 —— 既不碰真机用户级
    systemd，判据又落在**真调用记录**上（不靠自述）。

红线：任何用例都不许把凭据**值**写进 stdout/stderr —— 有一条哨兵值用例专门钉它。

全部用例跑在 tmp 上：不碰 ``$SHEPHERD_HOME``，不碰 ``~/.config/systemd/user``。

Design: docs/design/configuration.md §7.6
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
import yaml

from shepherd.security import roles

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"
VENV_DIR = REPO_ROOT / ".venv"
MIGRATIONS_DIR = REPO_ROOT / "src" / "shepherd" / "migrations"

FRAMEWORK_DEFAULT_PROFILE = roles.DEFAULT_PROFILE_ID

#: 哨兵值：写进 env 骨架，用来断言它**绝不**出现在 doctor 的输出里（红线）
SENTINEL = "SENTINEL-CREDENTIAL-VALUE-9f8a7b6c"


# ══════════════════════════════════════════════════════════════════════
# 夹具 · helpers
# ══════════════════════════════════════════════════════════════════════


def _mig_count() -> int:
    """本检出迁移目录里的 .sql 文件数（= doctor 的 F2 基准）。"""
    return len(list(MIGRATIONS_DIR.glob("*.sql")))


def _run_doctor(
    root: Path,
    *args: "str | Path",
    home: Path | None = None,
    extra_env: dict | None = None,
    timeout: int = 240,
) -> tuple[subprocess.CompletedProcess, Path]:
    """在**隔离 HOME** 里真跑 ``install.sh doctor``。

    落点默认 = 脚本自己所在的检出（本仓）⇒ 不传 ``--dir`` 时 B 段判的是本仓，
    于是「缺 venv / 缺单元 / 配置为空」这些场景可以**逐个独立**地造出来。
    """
    home = home or (root / "home")
    home.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "HOME": str(home),
        "SHEPHERD_HOME": str(home / ".shepherd"),
    }
    env.pop("SHEPHERD_PROFILE", None)
    env.update(extra_env or {})
    proc = subprocess.run(
        ["bash", str(INSTALL_SH), "doctor", *[str(a) for a in args]],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        cwd=str(root),
        timeout=timeout,
    )
    return proc, home


def _out(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout + proc.stderr


def _line(proc: subprocess.CompletedProcess, label: str) -> str:
    """取某个检查项那一行（找不到 ⇒ 报错，免得断言悄悄放过）。"""
    for ln in _out(proc).splitlines():
        if ln.startswith(("[OK]", "[WARN]", "[FAIL]")) and f" {label} " in ln:
            return ln
    raise AssertionError(f"输出里没有检查项 {label!r}:\n{_out(proc)}")


def _write_profile_yaml(
    shepherd_home: Path,
    profile: str,
    *,
    role: str | None = None,
    api_key_env: str = "SHEPHERD_API_KEY",
    app_id_env: str = "FEISHU_APP_ID",
    name: str = "Demo Agent",
) -> Path:
    """一份**能过框架校验**的 profile.yaml（doctor 的 C/H 段要它解析/校验）。"""
    cfg: dict = {
        "profile": {"id": profile, "name": name},
        "model": {"provider": "deepseek", "default": "test-model", "api_key_env": api_key_env},
        "deployment": {
            "gateway_mode": "standalone",
            "platforms": ["feishu"],
            "feishu": {"app_id_env": app_id_env, "app_secret_env": "FEISHU_APP_SECRET"},
        },
    }
    if role is not None:
        cfg["role"] = role
    path = shepherd_home / "profiles" / profile / "profile.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False))
    return path


def _write_env(path: Path, lines: list[str], perm: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    os.chmod(path, perm)
    return path


def _write_unit(
    unit_dir: Path,
    unit_name: str,
    profile: str,
    home: Path,
    *,
    shepherd_home: Path | None = None,
    exec_start: str | None = None,
) -> Path:
    """按生成器的形态写一个单元（含 SHEPHERD_PROFILE / HOME [/ SHEPHERD_HOME]）。"""
    unit_dir.mkdir(parents=True, exist_ok=True)
    body = [
        "[Unit]",
        f"Description=Demo Gateway ({profile})",
        "",
        "[Service]",
        "Type=simple",
        f"Environment=SHEPHERD_PROFILE={profile}",
        f"Environment=HOME={home}",
    ]
    if shepherd_home is not None:
        body.append(f"Environment=SHEPHERD_HOME={shepherd_home}")
    body += [
        f"ExecStart={exec_start or '/bin/true'}",
        "Restart=always",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    path = unit_dir / unit_name
    path.write_text("\n".join(body))
    return path


def _enable_link(unit_dir: Path, unit_name: str) -> None:
    """造「已 enable」的文件系统痕迹（`default.target.wants/<unit>`）。"""
    wants = unit_dir / "default.target.wants"
    wants.mkdir(parents=True, exist_ok=True)
    link = wants / unit_name
    if not link.exists() and not link.is_symlink():
        os.symlink(os.path.join("..", unit_name), link)


def _write_db(path: Path, versions: list[int], tables: tuple[str, ...] = ()) -> Path:
    """造一个由迁移系统管理的库（schema_version 表 + 已应用版本行 [+ 若干空表]）。幂等。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("DROP TABLE IF EXISTS schema_version")
    conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY, description TEXT)")
    conn.executemany(
        "INSERT INTO schema_version (version, description) VALUES (?, ?)",
        [(v, f"Migration {v:03d}") for v in versions],
    )
    for name in tables:
        conn.execute(f"CREATE TABLE IF NOT EXISTS {name} (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    return path


def _fake_bin(root: Path, *, journal: str | None = None, systemctl: str | None = None) -> Path:
    """假 systemctl / journalctl（PATH 前置）—— 判据落在**调用记录**上，不碰真机。

    ``journal`` = 假 journalctl 的**输出**（写进脚本，逐字打印）；``systemctl`` =
    假 systemctl 对任意参数回显的字符串（如 ``active``）。
    """
    bin_dir = root / "fakebin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    if systemctl is not None:
        p = bin_dir / "systemctl"
        p.write_text(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(systemctl)}\nexit 0\n")
        p.chmod(0o755)
    if journal is not None:
        p = bin_dir / "journalctl"
        p.write_text(
            "#!/bin/sh\ncat <<'JOURNAL_EOF'\n" + journal + "\nJOURNAL_EOF\nexit 0\n"
        )
        p.chmod(0o755)
    return bin_dir


def _path_with(bin_dir: Path) -> dict:
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}"}


def _snapshot(root: Path) -> dict[str, tuple[str, int, int]]:
    """目录快照：相对路径 → (内容哈希, mtime_ns, 大小)。用于「只读」判据。"""
    snap: dict[str, tuple[str, int, int]] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        try:
            st = p.lstat()
        except OSError:
            continue
        if p.is_symlink():
            snap[rel] = ("symlink:" + os.readlink(p), st.st_mtime_ns, 0)
        elif p.is_dir():
            snap[rel] = ("dir", st.st_mtime_ns, 0)
        else:
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
            snap[rel] = (digest, st.st_mtime_ns, st.st_size)
    return snap


def _healthy_world(root: Path, profile: str = "demo") -> tuple[Path, Path, Path]:
    """造一个**全绿**形态的实例：身份 + 配置 + 单元 + 迁移一致的库。

    返回 ``(home, shepherd_home, unit_dir)``。单元目录**显式重定向**到 tmp
    ⇒ 判据落在文件系统痕迹上（不碰真机用户级 systemd），可离线复现。
    """
    home = root / "home"
    shepherd_home = home / ".shepherd"
    unit_dir = root / "units"
    (home / ".config" / "systemd" / "user").mkdir(parents=True, exist_ok=True)

    _write_profile_yaml(shepherd_home, profile, role="platform-admin")
    _write_env(shepherd_home / "shared.env", [f"SHEPHERD_API_KEY={SENTINEL}"])
    _write_env(
        shepherd_home / "profiles" / profile / "profile.env",
        [f"FEISHU_APP_ID={SENTINEL}", "FEISHU_APP_SECRET=dummy"],
    )
    unit = _write_unit(
        unit_dir, "shepherd-listener.service", profile, home, shepherd_home=shepherd_home
    )
    _enable_link(unit_dir, unit.name)
    _write_db(shepherd_home / "data" / "memory.db", list(range(1, _mig_count() + 1)))
    return home, shepherd_home, unit_dir


def _git_repo(path: Path) -> Path:
    """把 ``path`` 变成一个 git 检出（B1 段要它，才不至于把 B 段也判红）。"""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", "init"],
        cwd=str(path),
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"},
    )
    return path


# ══════════════════════════════════════════════════════════════════════
# D12 · 形态：一行一检查 + 分层齐全 + 退出码
# ══════════════════════════════════════════════════════════════════════


def test_doctor_reports_one_line_per_check_across_all_layers(tmp_path):
    """D13：A–H 各层检查项都在，且每行都是 `[OK]/[WARN]/[FAIL] <项> — <结论>` 形态。"""
    home, _sh, unit_dir = _healthy_world(tmp_path)
    proc, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)
    out = _out(proc)

    for label in ("A1 git", "A2 python3", "A3", "A4", "A5", "A6 venv 能力",
                  "B1 检出", "B2", "B3 解释器", "B4",
                  "C1 profile.yaml", "C2 shared.env", "C3 模型凭据", "C4 飞书凭据引用",
                  "D1 单元", "D2 单元名与角色", "D3 启用态", "D4 运行态", "D5 单元变量",
                  "E2 飞书长连接", "F1 数据库", "G 出站可达性", "H 框架校验"):
        assert _line(proc, label), f"缺检查项 {label}"

    check_lines = [
        ln for ln in out.splitlines()
        if ln.startswith(("[OK]", "[WARN]", "[FAIL]"))
    ]
    assert len(check_lines) >= 15, out
    for ln in check_lines:
        assert " — " in ln, f"检查行缺「— 结论」: {ln}"
    # 一行一检查：结论里不许再塞检查项编号
    assert out.count("A1 git") == 1


def test_doctor_exit_codes_follow_fail_presence(tmp_path):
    """D12：无 FAIL ⇒ 0；有 FAIL ⇒ 1（两种都实造一次）。"""
    # 全绿形态
    home, _sh, unit_dir = _healthy_world(tmp_path / "ok")
    ok, _ = _run_doctor(tmp_path / "ok", "--profile", "demo", "--unit-dir", unit_dir, home=home)
    assert ok.returncode == 0, _out(ok)
    assert "[FAIL]" not in _out(ok)
    assert "退出码 0" in _out(ok)

    # 失败形态：身份没建（C1/D1 必红）
    home2 = tmp_path / "bad" / "home"
    home2.mkdir(parents=True)
    bad, _ = _run_doctor(
        tmp_path / "bad", "--profile", "ghost", "--unit-dir", tmp_path / "bad" / "units",
        home=home2,
    )
    assert bad.returncode == 1, _out(bad)
    assert "[FAIL]" in _out(bad)
    assert "退出码 1" in _out(bad)


def test_doctor_identity_defaults_are_declared_not_silent(tmp_path):
    """身份未给 ⇒ 用 SHEPHERD_PROFILE / 框架默认身份，并在输出里**如实说明来源**。"""
    proc, _ = _run_doctor(tmp_path, "--unit-dir", tmp_path / "units")
    assert f"身份: {FRAMEWORK_DEFAULT_PROFILE}" in _out(proc)
    assert "框架默认身份" in _out(proc)

    proc2, _ = _run_doctor(
        tmp_path, "--unit-dir", tmp_path / "units",
        extra_env={"SHEPHERD_PROFILE": "from-env"},
    )
    assert "身份: from-env（取 SHEPHERD_PROFILE 环境变量）" in _out(proc2)


# ══════════════════════════════════════════════════════════════════════
# D14 / 红线 · 只读 + 绝不打印凭据值
# ══════════════════════════════════════════════════════════════════════


def test_doctor_is_read_only(tmp_path):
    """只读：跑前后 ``$SHEPHERD_HOME`` 与 unit-dir 的树**逐字不变**（含 mtime）。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    before_sh = _snapshot(shepherd_home)
    before_units = _snapshot(unit_dir)

    proc, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)

    assert proc.returncode in (0, 1), _out(proc)
    assert _snapshot(shepherd_home) == before_sh, "doctor 改动了 $SHEPHERD_HOME"
    assert _snapshot(unit_dir) == before_units, "doctor 改动了 unit-dir"


def test_doctor_never_prints_credential_values(tmp_path):
    """红线：env 里的**值**绝不进屏幕（只报「空 / 非空」）。"""
    home, _sh, unit_dir = _healthy_world(tmp_path)
    proc, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)
    out = _out(proc)
    assert SENTINEL not in out, "哨兵凭据值泄漏到输出里"
    # 键名可以出现（那才是给人看的信息），值不可以
    assert "SHEPHERD_API_KEY" in out


# ══════════════════════════════════════════════════════════════════════
# C/D/F 失败态逐条可判
# ══════════════════════════════════════════════════════════════════════


def test_missing_venv_is_fail_with_fix_command(tmp_path):
    """缺 venv ⇒ ``[FAIL]``（B3/B4）+ 修复命令 + exit 1。"""
    checkout = _git_repo(tmp_path / "checkout")
    (checkout / "src" / "shepherd" / "migrations").mkdir(parents=True)
    home, _sh, unit_dir = _healthy_world(tmp_path)
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    out = _out(proc)
    assert proc.returncode == 1, out
    assert _line(proc, "B3 解释器").startswith("[FAIL]")
    assert "修复:" in out
    assert str(checkout / ".venv" / "bin" / "python") in out


def test_empty_shared_env_value_is_fail_saying_not_filled(tmp_path):
    """``shared.env`` 键存在但**值为空** ⇒ FAIL，且提示「值未填」。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_env(shepherd_home / "shared.env", ["SHEPHERD_API_KEY="])
    proc, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)
    line = _line(proc, "C3 模型凭据")
    assert line.startswith("[FAIL]"), line
    assert "未填" in line
    assert "SHEPHERD_API_KEY" in line


def test_missing_api_key_names_the_key(tmp_path):
    """``api_key_env`` 指向的键**不存在** ⇒ FAIL 并**指名键名**。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_profile_yaml(shepherd_home, "demo", role="platform-admin", api_key_env="GHOST_KEY_X")
    _write_env(shepherd_home / "shared.env", ["SOME_OTHER_KEY=x"])
    proc, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)
    line = _line(proc, "C3 模型凭据")
    assert line.startswith("[FAIL]"), line
    assert "GHOST_KEY_X" in line


def test_feishu_reference_empty_is_fail(tmp_path):
    """``profile.env`` 的飞书键（app_id_env 同名）为空 ⇒ FAIL，且只报空/非空。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_env(
        shepherd_home / "profiles" / "demo" / "profile.env",
        ["FEISHU_APP_ID=", "FEISHU_APP_SECRET=dummy"],
    )
    proc, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)
    line = _line(proc, "C4 飞书凭据引用")
    assert line.startswith("[FAIL]"), line
    assert "FEISHU_APP_ID" in line
    assert "未填" in line


def test_shared_env_permissions_too_open_is_fail(tmp_path):
    """``shared.env`` 权限不是 600 ⇒ FAIL + chmod 修复命令。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    os.chmod(shepherd_home / "shared.env", 0o644)
    proc, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)
    line = _line(proc, "C2 shared.env 权限")
    assert line.startswith("[FAIL]"), line
    assert "chmod 600" in _out(proc)


def test_unit_name_role_mismatch_points_at_expected_name(tmp_path):
    """造 ``shepherd-demo.service`` 但 ``role: platform-admin`` ⇒ FAIL 指出应为
    ``shepherd-listener.service``（名字由生成器派生，doctor **委托**它）。"""
    if not (VENV_DIR / "bin" / "python").exists():
        pytest.skip("需要本仓 venv 才能委托 service_unit resolve 派生单元名")
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_unit(unit_dir, "shepherd-demo.service", "demo", home, shepherd_home=shepherd_home)
    _enable_link(unit_dir, "shepherd-demo.service")
    (unit_dir / "shepherd-listener.service").unlink()
    proc, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)
    line = _line(proc, "D2 单元名与角色")
    assert line.startswith("[FAIL]"), line
    assert "shepherd-listener.service" in line


def test_missing_unit_is_fail_and_not_enabled_is_warn(tmp_path):
    """单元缺失 ⇒ FAIL；单元在但**未 enable** ⇒ WARN（分档正确）。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    (unit_dir / "shepherd-listener.service").unlink()
    missing, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)
    assert _line(missing, "D1 单元").startswith("[FAIL]"), _out(missing)

    unit_dir2 = tmp_path / "units2"
    _write_unit(unit_dir2, "shepherd-listener.service", "demo", home, shepherd_home=shepherd_home)
    not_enabled, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", unit_dir2, home=home
    )
    assert _line(not_enabled, "D1 单元").startswith("[OK]"), _out(not_enabled)
    assert _line(not_enabled, "D3 启用态").startswith("[WARN]"), _out(not_enabled)


def test_unit_env_drift_is_fail(tmp_path):
    """单元里的 SHEPHERD_HOME 与实际不一致 ⇒ FAIL（§7.4 静默漂移陷阱）。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_unit(
        unit_dir, "shepherd-listener.service", "demo", home,
        shepherd_home=tmp_path / "somewhere-else",
    )
    proc, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)
    line = _line(proc, "D5 单元变量")
    assert line.startswith("[FAIL]"), line
    assert "SHEPHERD_HOME" in line


def _lag_world(root: Path, *, db_tables: tuple[str, ...] = ("widgets",), versions: tuple[int, ...] = (1,)):
    """滞后场景：3 个迁移（002 改 ``widgets``，003 建 ``elsewhere``），库落后。"""
    checkout = _git_repo(root / "checkout")
    mig = checkout / "src" / "shepherd" / "migrations"
    mig.mkdir(parents=True)
    (mig / "001_widgets.sql").write_text("CREATE TABLE IF NOT EXISTS widgets (id INTEGER);\n")
    (mig / "002_widgets_more.sql").write_text("ALTER TABLE widgets ADD COLUMN label TEXT;\n")
    (mig / "003_elsewhere.sql").write_text("CREATE TABLE IF NOT EXISTS elsewhere (id INTEGER);\n")

    home = root / "home"
    shepherd_home = home / ".shepherd"
    shepherd_home.mkdir(parents=True)
    _write_profile_yaml(shepherd_home, "demo")
    _write_env(shepherd_home / "shared.env", ["SHEPHERD_API_KEY=x"])
    _write_db(shepherd_home / "data" / "memory.db", list(versions), tables=db_tables)
    return checkout, home


def _f2_line(tmp_path: Path, *args, home: Path | None = None) -> str:
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", tmp_path / "units", *args, home=home
    )
    return _line(proc, "F2 迁移一致")


def test_schema_version_behind_on_own_table_is_fail(tmp_path):
    """库落后、且后续迁移要改**本库已有**的表 ⇒ FAIL（真滞后：缺列/表）。"""
    checkout, home = _lag_world(tmp_path)
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", tmp_path / "units", "--dir", checkout, home=home
    )
    line = _line(proc, "F2 迁移一致")
    assert line.startswith("[FAIL]"), line
    assert "滞后" in line and "1/3" in line
    assert "run_all()" in _out(proc)


def test_schema_version_behind_off_scope_is_warn(tmp_path):
    """库落后、但后续迁移的载体表**不在本库** ⇒ WARN，不算 FAIL。

    这就是真机 memory.db 的形态：迁移 016–020 的载体（sessions / cron_* /
    execution_body_slots）属 runtime.db，生产由各模块 ``ensure_schema()`` 自愈
    （migrations/020 头注释原文）。把它们当 FAIL 会是假警报，还会误导去 run_all()
    （ALTER 一张本库没有的表 ⇒ 直接报错）。
    """
    checkout, home = _lag_world(tmp_path, db_tables=(), versions=(1,))
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", tmp_path / "units", "--dir", checkout, home=home
    )
    line = _line(proc, "F2 迁移一致")
    assert line.startswith("[WARN]"), line
    assert "基线停在 1/3" in line
    assert "ensure_schema" in line
    f2_lines = [ln for ln in _out(proc).splitlines() if "F2" in ln]
    assert not any(ln.startswith("[FAIL]") for ln in f2_lines), _out(proc)


def test_schema_version_gap_is_fail(tmp_path):
    """台账不连续（1、3 缺 2）⇒ FAIL。"""
    checkout, home = _lag_world(tmp_path, versions=(1, 3))
    line = _f2_line(tmp_path, "--dir", checkout, home=home)
    assert line.startswith("[FAIL]"), line
    assert "台账不连续" in line


def test_schema_version_ahead_is_fail(tmp_path):
    """库来自更新的检出（4 > 文件数 3）⇒ FAIL。"""
    checkout, home = _lag_world(tmp_path, versions=(1, 2, 3, 4))
    line = _f2_line(tmp_path, "--dir", checkout, home=home)
    assert line.startswith("[FAIL]"), line
    assert "超前" in line


def test_db_without_schema_version_is_ok(tmp_path):
    """非迁移系统管理的库（无 schema_version 表）⇒ OK（runtime/flow/audit 自成 schema）。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    conn = sqlite3.connect(str(shepherd_home / "data" / "runtime.db"))
    conn.execute("CREATE TABLE messages (id INTEGER)")
    conn.commit()
    conn.close()
    proc, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)
    out = _out(proc)
    assert "[OK]   F2 迁移一致 — runtime.db: 非迁移系统管理（自带 schema）" in out, out


# ══════════════════════════════════════════════════════════════════════
# E · 日志特征（假 journalctl：判据落在调用与解析上）
# ══════════════════════════════════════════════════════════════════════


def _journal_lines() -> str:
    """两行 SDK 日志：先 `disconnected to`（否定形态），再 `connected to`。"""
    return (
        "2026-10-07T07:31:42+08:00 host python[1]: [Lark] [INFO] disconnected to "
        "wss://example.invalid/ws/v2?access_key=abcd401efgh [conn_id=1]\n"
        "2026-10-07T07:31:47+08:00 host python[1]: [Lark] [INFO] connected to "
        "wss://example.invalid/ws/v2?access_key=zzz [conn_id=2]"
    )


def test_log_features_report_last_successful_connection(tmp_path):
    """E2：给出**最后一次成功连接**的时间；`disconnected` 不算「已连」。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    bin_dir = _fake_bin(tmp_path, journal=_journal_lines(), systemctl="active")
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home,
        extra_env=_path_with(bin_dir),
    )
    line = _line(proc, "E2 飞书长连接")
    assert "2026-10-07T07:31:47+08:00" in line, line
    assert "disconnected" not in line


def test_log_features_traceback_is_fail(tmp_path):
    """E1：最近 50 行有 Traceback ⇒ FAIL + 指向 journalctl 的修复命令。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    bin_dir = _fake_bin(
        tmp_path,
        journal="2026-10-07T07:31:42+08:00 host python[1]: Traceback (most recent call last):\n"
                "2026-10-07T07:31:42+08:00 host python[1]:   File \"x.py\", line 1",
        systemctl="active",
    )
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home,
        extra_env=_path_with(bin_dir),
    )
    line = _line(proc, "E1 日志特征")
    assert line.startswith("[FAIL]"), line
    assert "Traceback" in line


def test_log_features_without_journal_says_not_available(tmp_path):
    """读不到 journal ⇒ 如实说「取不到」，**不编**。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    bin_dir = _fake_bin(tmp_path, journal="", systemctl="active")
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home,
        extra_env=_path_with(bin_dir),
    )
    assert "取不到" in _out(proc)


# ══════════════════════════════════════════════════════════════════════
# D11 判据 · 智能体起不来 / 依赖装不上时它仍然能跑完
# ══════════════════════════════════════════════════════════════════════


def test_doctor_runs_without_venv_or_gateway_process(tmp_path):
    """无 venv（依赖装不上）+ 不依赖任何网关进程 ⇒ 仍跑完并给出结论（不崩、不挂）。"""
    checkout = _git_repo(tmp_path / "checkout")
    (checkout / "src" / "shepherd" / "migrations").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir(parents=True)
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout,
        "--unit-dir", tmp_path / "units", home=home, timeout=120,
    )
    out = _out(proc)
    assert "合计:" in out, out
    assert "结论:" in out, out
    assert proc.returncode in (0, 1), out
    # 缺解释器时逐项降级（而不是崩）：「取不到」要如实说
    assert "取不到" in out
    # 它**不**去读网关进程：连 D 段都只说单元缺失，而不是去连服务
    assert _line(proc, "D1 单元").startswith("[FAIL]")


def test_doctor_does_not_import_gateway(tmp_path):
    """入口契约：doctor 只 import config_loader / service_unit，**不碰网关模块**。

    用一个「装了 shepherd 但缺网关重依赖」的解释器当 --dir 的 venv 做不到，
    所以改为静态断言入口本身（脚本里不许出现网关入口/模块）—— 这条钉的是 D11
    的「不 import 网关」。
    """
    text = INSTALL_SH.read_text()
    doctor_block = text.split("# ══ doctor · 自检", 1)[1].split("# ══ 零参数交互向导", 1)[0]
    # 去掉注释行再判：注释里可以「提」网关，但代码里不许出现
    code = "\n".join(
        ln for ln in doctor_block.splitlines() if not ln.lstrip().startswith("#")
    )
    assert "run_feishu" not in code
    assert "import shepherd.gateway" not in code
    assert "lark_oapi" not in code


def test_doctor_usage_and_exit_code_contract_documented(tmp_path):
    """用法头里必须有 doctor（D11 的可发现性）。"""
    proc = subprocess.run(
        ["bash", str(INSTALL_SH), "--help"], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0
    assert "doctor" in proc.stdout
    assert "自检" in proc.stdout


# ══════════════════════════════════════════════════════════════════════
# A6 · 建 venv 的能力（实测 2026-10-08：裸 Ubuntu 上死在第 3 步才抛 Python 英文原文）
# ══════════════════════════════════════════════════════════════════════


def _bare_ubuntu_python(bin_dir: Path, *, ensurepip_ok: bool = False) -> str:
    """造「裸 Ubuntu」形态的 python3 + 受限 PATH，返回该 PATH。

    假 python3 是一层**转发器**（其余一律交给真解释器），只对「建 venv 的能力」说不行：

      * ``import ensurepip`` —— Debian/Ubuntu 把 ensurepip 拆进 python3-venv 包；
        ``ensurepip_ok=True`` 时**不**拦它（造「探针通过、第 3 步仍炸」的形态）；
      * ``-m venv``          —— 报 Python 的英文原文并失败（两种形态都拦）。

    返回的 PATH 不含 uv 所在目录（``/usr/bin:/bin`` 之外只加假 python3 的目录）
    ⇒ 「有 uv 就没有这个问题」那条路也一并断掉，正是现场那台机器的形态。
    """
    real = shutil.which("python3")
    assert real, "本用例需要真的 python3（假解释器只是一层转发）"
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "python3"
    stub.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        + ("" if ensurepip_ok else '  *"import ensurepip"*)\n    exit 1 ;;\n')
        + '  *"-m venv"*)\n'
        "    echo 'The virtual environment was not created successfully because"
        " ensurepip is not available.' >&2\n"
        "    exit 1 ;;\n"
        "esac\n"
        f'exec {shlex.quote(real)} "$@"\n'
    )
    stub.chmod(0o755)
    return f"{bin_dir}:/usr/bin:/bin"


def test_venv_capability_fails_early_on_bare_ubuntu(tmp_path):
    """A6：无 uv 且缺 ensurepip ⇒ **A 段就 FAIL**，并给出可复制的修复命令。

    钉的是「不把失败推迟到第 3 步」：用户该在自检里就看到「一条 apt 或一个 uv」，
    而不是到第 3 步去读 Python 的英文原文。
    """
    home, _sh, unit_dir = _healthy_world(tmp_path)
    path = _bare_ubuntu_python(tmp_path / "fakebin")
    if shutil.which("uv", path=path):
        pytest.skip("受限 PATH 里仍解析得到 uv（本机形态）—— FAIL 形态无从构造")
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home,
        extra_env={"PATH": path}, timeout=120,
    )
    line = _line(proc, "A6 venv 能力")
    assert line.startswith("[FAIL]"), line
    out = _out(proc)
    tail = out.split("A6 venv 能力", 1)[1]
    assert "apt install -y python3" in tail and "-venv" in tail, out
    assert "astral.sh/uv/install.sh" in tail, out
    assert proc.returncode == 1, out


def test_venv_capability_ok_says_which_path_works(tmp_path):
    """A6 的 OK 形态要说清**走的是哪条路**（uv / python3 -m venv），不靠读者猜。"""
    home, _sh, unit_dir = _healthy_world(tmp_path)
    has_uv = shutil.which("uv") is not None
    has_ensurepip = (
        subprocess.run(
            ["python3", "-c", "import ensurepip"], capture_output=True, check=False
        ).returncode
        == 0
    )
    if not (has_uv or has_ensurepip):
        pytest.skip("本机既无 uv 也无 ensurepip ⇒ 造不出 A6 的 OK 形态")
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home, timeout=120
    )
    line = _line(proc, "A6 venv 能力")
    assert line.startswith("[OK]"), line
    assert ("不依赖 ensurepip" in line) or ("python3 -m venv 可用" in line), line


def test_installer_stage_venv_failure_keeps_stderr_and_adds_fix(tmp_path):
    """第 3 步回退路径失败：**保留** Python 英文原文，**追加**一行可复制修复指引。

    真跑安装器（隔离 HOME / --dir，``--skip-profile --no-enable``）：第 3 步就失败
    ⇒ 阶段 4 之后一概不落盘，且退出码仍是「安装失败 = 1」（三态语义不动）。
    """
    path = _bare_ubuntu_python(tmp_path / "fakebin")
    if shutil.which("uv", path=path):
        pytest.skip("受限 PATH 里仍解析得到 uv（本机形态）—— 回退路径无从构造")
    home = tmp_path / "home"
    home.mkdir()
    proc = _run_installer(tmp_path, path, home)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 1, out
    # 原始 stderr 仍在（用户的排错依据不许被吞掉）
    assert "ensurepip" in out, out
    # 且追加了可复制的修复指引（与 doctor A6 同源）
    assert "修复" in out and "apt install -y python3" in out, out
    assert "astral.sh/uv/install.sh" in out, out
    # 第 3 步失败 ⇒ 后续阶段一概不落盘
    assert not (tmp_path / "dest" / ".venv").exists(), out


def _run_installer(root: Path, path: str, home: Path) -> subprocess.CompletedProcess:
    """真跑安装器第 1–3 步（隔离 HOME / --dir / --repo-url 指向本仓，离线可用）。"""
    env = {
        **os.environ,
        "PATH": path,
        "HOME": str(home),
        "SHEPHERD_HOME": str(home / ".shepherd"),
        "SHEPHERD_INSTALL_VERBOSE": "1",
    }
    env.pop("SHEPHERD_PROFILE", None)
    return subprocess.run(
        ["bash", str(INSTALL_SH), "--dir", str(root / "dest"),
         "--repo-url", str(REPO_ROOT), "--skip-profile", "--no-enable"],
        capture_output=True, text=True, check=False, env=env, cwd=str(root), timeout=180,
    )


def test_installer_prerequisites_stop_at_step_1_on_bare_ubuntu(tmp_path):
    """裸 Ubuntu（无 uv、无 python3-venv）⇒ **第 1 步**就停，且**不再**宣称「将回退」。

    「uv 缺失 ⇒ 将回退 python3 -m venv + pip」在回退路径也不可用时是**误导**：它把
    用户引向一条不存在的路。此时 uv 的缺失升级为必需项，且必须给出两条可复制命令。
    """
    path = _bare_ubuntu_python(tmp_path / "fakebin")
    if shutil.which("uv", path=path):
        pytest.skip("受限 PATH 里仍解析得到 uv（本机形态）—— 必需项形态无从构造")
    home = tmp_path / "home"
    home.mkdir()
    proc = _run_installer(tmp_path, path, home)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 1, out
    assert "缺少必需前提" in out, out
    assert "建 venv 的能力" in out, out
    assert "astral.sh/uv/install.sh" in out, out
    assert "apt install -y python3" in out and "-venv" in out, out
    # 误导性降级项不许再出现（该场景下回退路径根本不存在）
    assert "将回退 python3 -m venv + pip" not in out, out
    # 停在第 1 步：第 2 步（取代码）不许开始
    assert "2/9" not in out, out
    assert not (tmp_path / "dest").exists(), out


def test_installer_keeps_uv_downgrade_when_venv_fallback_works(tmp_path):
    """缺 uv **但**回退路径可用 ⇒ 维持降级项（如实告知，不误报为必需）。"""
    path = _bare_ubuntu_python(tmp_path / "fakebin", ensurepip_ok=True)
    if shutil.which("uv", path=path):
        pytest.skip("受限 PATH 里仍解析得到 uv（本机形态）—— 降级项形态无从构造")
    home = tmp_path / "home"
    home.mkdir()
    proc = _run_installer(tmp_path, path, home)
    out = proc.stdout + proc.stderr
    # 前提检查通过（第 3 步才失败，本用例只看第 1 步的口径）
    assert "将回退 python3 -m venv + pip" in out, out
    assert "缺少必需前提" not in out, out
