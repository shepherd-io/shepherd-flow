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

解释器口径（为什么用例要**自造 `.venv`**）
    doctor 的「框架解释器」判据是**落点自己的** ``<检出>/.venv/bin/python`` 且
    它能 ``import shepherd``（``scripts/install.sh`` 的 ``doctor_python()``），
    **无兜底**：取不到就把 C1/C3/C4/D2/H/G 逐项降级成 ``[WARN] … 取不到``
    （有意为之 —— 绝不猜）。CI 用 ``pip install -e ".[dev]"`` 装进 setup-python
    的解释器，**从不建 `.venv`** ⇒ 凡是「落点有解释器才成立」的断言在 CI 上必红。
    故本文件统一用 :func:`_checkout_with_venv`（tmp 里造一个 git 检出，把本测试
    解释器软链成 ``<检出>/.venv/bin/python``）并以 ``--dir`` 指过去：让「有解释器」
    这一态在离线 tmp 里与真机同构，**不为测试改一行生产脚本**。
    「无 `.venv` 的检出」那一态由 :func:`test_missing_venv_is_fail_with_fix_command`
    专门钉住（两个方向都留在文件里）。

Design: docs/design/configuration.md §7.6
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest
import yaml

from shepherd.migration_runner import MEMORY_SCHEMA_MAX, bootstrap_memory_db
from shepherd.security import roles

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"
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

    落点由 ``--dir`` 显式给出（见 :func:`_checkout_with_venv`），或默认 = 脚本自己
    所在的检出（本仓）—— 不传 ``--dir`` 时 B 段判的是本仓，于是「缺 venv / 缺单元 /
    配置为空」这些场景可以**逐个独立**地造出来。
    """
    home = home or (root / "home")
    home.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "HOME": str(home),
        "SHEPHERD_HOME": str(home / ".shepherd"),
        # 本文件的断言写的是**中文**措辞（检查项名 / 结论行）：把语言钉成 zh，
        # 免得默认语言（en）一改就把断言变成空转。英文输出由
        # ``test_install_doctor_lang.py`` 单独钉（那里显式传 ``--lang en``）。
        "SHEPHERD_INSTALL_LANG": "zh",
    }
    env.pop("SHEPHERD_PROFILE", None)
    # 自取开关不许从外层环境漏进来（否则用例的形态由运行者的 shell 决定）
    for _k in ("SHEPHERD_UV_URL", "SHEPHERD_UV_SHA256", "SHEPHERD_UV_MIRROR"):
        env.pop(_k, None)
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
    provider: str = "deepseek",
    app_id_env: str = "FEISHU_APP_ID",
    name: str = "Demo Agent",
    platforms: list[str] | None = None,
    flute_endpoint: str | None = None,
    base_url: str | None = None,
) -> Path:
    """一份**能过框架校验**的 profile.yaml（doctor 的 C/H 段要它解析/校验）。

    ``platforms`` / ``flute_endpoint`` 供「可选组件（牧笛）」那组用例造三态：
    默认与既有用例一致（只有主通道 + 飞书凭据引用），不改动它们的形态。
    ``base_url`` 供「模型端点」那组用例造出自定义端点（G 段要按它探）。
    """
    cfg: dict = {
        "profile": {"id": profile, "name": name},
        "model": {"provider": provider, "default": "test-model", "api_key_env": api_key_env},
        "deployment": {
            "gateway_mode": "standalone",
            "platforms": list(platforms) if platforms is not None else ["feishu"],
            "feishu": {"app_id_env": app_id_env, "app_secret_env": "FEISHU_APP_SECRET"},
        },
    }
    if base_url is not None:
        cfg["model"]["base_url"] = base_url
    if flute_endpoint is not None:
        cfg["deployment"]["flute"] = {"endpoint": flute_endpoint}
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
    # memory.db 的账本止于**载体基线** MEMORY_SCHEMA_MAX（016+ 归别的载体）——
    # 旧夹具写「1.. 全部文件数」，那正是 #280 的误解本身；同时带上 001/010 建的
    # 旧单库表（sessions / cron_jobs），让「016+ 命中本库已有表」这一假阳性形态
    # 留在夹具里（否则修不修都是绿）。
    _write_db(
        shepherd_home / "data" / "memory.db",
        list(range(1, MEMORY_SCHEMA_MAX + 1)),
        tables=("sessions", "cron_jobs"),
    )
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


def _checkout_with_venv(root: Path, *, name: str = "checkout") -> Path:
    """造一个「**落点自带框架解释器**」的最小检出（git 检出 + 真 venv 形态的 ``.venv``）。

    为什么用例要自造 ``.venv``：doctor 的框架解释器判据是**落点自己的**
    ``<检出>/.venv/bin/python`` 且能 ``import shepherd``（见 ``scripts/install.sh``
    的 ``doctor_python()``），**没有兜底** —— 拿不到就逐项降级为
    ``[WARN] … 取不到``（有意为之）。CI 用 ``pip install -e ".[dev]"`` 装进
    setup-python 的解释器，**从不建 ``.venv``**，于是「落点有解释器才成立」的断言
    在 CI 上必红。

    做法：``bin/python`` 软链到**本测试解释器**（``sys.executable``；本模块自己就
    ``import shepherd``，故它必然能 ``import shepherd``），并补上 interpreter 定位
    依赖的两件套 —— ``pyvenv.cfg``（venv 探测以 ``argv[0]`` 所在目录为准）与
    ``lib/pythonX.Y/site-packages`` 软链（依赖与 editable 装的本仓库真正的来源）。
    **裸软链不够**：少了这两样，解释器退回 base 前缀 ⇒ ``import shepherd`` 直接
    ModuleNotFoundError（实测 2026-10-08）。另把本检出的 ``src/`` 软链进去，使 F2 的
    迁移基准（文件数）与 ``_mig_count()`` 同源 —— **生产脚本一行不改**。
    """
    checkout = _git_repo(root / name)
    os.symlink(REPO_ROOT / "src", checkout / "src")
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
    # 与 doctor 同口径地验一次（同 cwd）：过不了就**当场报错**，不静默降级
    probe = subprocess.run(
        [str(venv_py), "-c", "import shepherd"],
        capture_output=True, text=True, check=False, env={**os.environ}, cwd=str(root),
    )
    assert probe.returncode == 0, (
        "落点解释器必须能 import shepherd（doctor 的口径；"
        f"{venv_py} → {sys.executable}: {probe.stderr.strip()[:200]}）"
    )
    return checkout


# ══════════════════════════════════════════════════════════════════════
# D12 · 形态：一行一检查 + 分层齐全 + 退出码
# ══════════════════════════════════════════════════════════════════════


def test_doctor_reports_one_line_per_check_across_all_layers(tmp_path):
    """D13：A–H 各层检查项都在，且每行都是 `[OK]/[WARN]/[FAIL] <项> — <结论>` 形态。"""
    home, _sh, unit_dir = _healthy_world(tmp_path)
    proc, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)
    out = _out(proc)

    for label in ("A1 git", "A2 系统 python3", "A3", "A4", "A5", "A6 venv 能力",
                  "B1 检出", "B2", "B3 解释器", "B4",
                  "C1 profile.yaml", "C2 shared.env", "C3 模型凭据", "C4 飞书凭据引用",
                  "D1 单元", "D2 单元名与角色", "D3 启用态", "D4 运行态", "D5 单元变量",
                  "D5b 播报解释器",
                  "E2 飞书长连接", "F0 数据目录", "F1 数据库", "G 出站可达性", "H 框架校验"):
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
    """D12：无 FAIL ⇒ 0；有 FAIL ⇒ 1（两种都实造一次）。

    两边都用 :func:`_checkout_with_venv` 当落点：落点自带解释器才是真机的形态，
    好让「全绿」真的全绿、「失败」的 FAIL 只来自**缺失的身份**（C1/D1）。
    """
    # 全绿形态
    checkout = _checkout_with_venv(tmp_path / "ok")
    home, _sh, unit_dir = _healthy_world(tmp_path / "ok")
    ok, _ = _run_doctor(
        tmp_path / "ok", "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    assert ok.returncode == 0, _out(ok)
    assert "[FAIL]" not in _out(ok)
    assert "退出码 0" in _out(ok)

    # 失败形态：身份没建（C1/D1 必红）
    checkout2 = _checkout_with_venv(tmp_path / "bad")
    home2 = tmp_path / "bad" / "home"
    home2.mkdir(parents=True)
    bad, _ = _run_doctor(
        tmp_path / "bad", "--profile", "ghost", "--dir", checkout2,
        "--unit-dir", tmp_path / "bad" / "units", home=home2,
    )
    assert bad.returncode == 1, _out(bad)
    assert "[FAIL]" in _out(bad)
    assert "退出码 1" in _out(bad)


def test_doctor_warns_when_data_dir_missing_and_reports_ok_when_present(tmp_path):
    """F0 数据目录：缺失 ⇒ WARN + 一行修法；存在且可写 ⇒ OK（**不** WARN、不 FAIL）。

    为什么要有这一项：审批库 / 流程库共用 `<SHEPHERD_HOME>/data/flow.db`，而 SQLite
    **不会**创建父目录 ⇒ 目录缺失时网关**首次启动**直接 `unable to open database file`
    （systemd `Restart=always` 反复重启）。doctor 是「起不来时也能跑」的那条只读路径，
    所以它必须在启动前就把这一项摆出来。分级 **WARN 不 FAIL**：目录缺失不挡其他检查。
    """
    # 缺失形态：只有 HOME，没有 .shepherd/data
    home = tmp_path / "gone" / "home"
    home.mkdir(parents=True)
    missing, _ = _run_doctor(tmp_path / "gone", "--profile", "demo", home=home)
    line = _line(missing, "F0 数据目录")
    assert line.startswith("[WARN]"), _out(missing)
    assert "data" in line, line
    out = _out(missing)
    assert "修复: mkdir -p" in out, out            # 一行修法（可复制）
    assert "chmod 700" in out, out
    # 只 WARN：退出码仍由**其他** FAIL 决定，F0 自己不进 FAIL 计数
    assert "[FAIL] F0" not in out, out

    # 正常形态：`_healthy_world` 已建 data/（有 memory.db）⇒ OK，且不 WARN
    home2, _sh, unit_dir = _healthy_world(tmp_path / "ok")
    ok, _ = _run_doctor(tmp_path / "ok", "--profile", "demo", "--unit-dir", unit_dir, home=home2)
    ok_line = _line(ok, "F0 数据目录")
    assert ok_line.startswith("[OK]"), _out(ok)
    assert "可写" in ok_line, ok_line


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
    checkout = _checkout_with_venv(tmp_path)
    home, _sh, unit_dir = _healthy_world(tmp_path)
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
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
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_env(shepherd_home / "shared.env", ["SHEPHERD_API_KEY="])
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    line = _line(proc, "C3 模型凭据")
    assert line.startswith("[FAIL]"), line
    assert "未填" in line
    assert "SHEPHERD_API_KEY" in line


def test_missing_api_key_names_the_key(tmp_path):
    """``api_key_env`` 指向的键**不存在** ⇒ FAIL 并**指名键名**。"""
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_profile_yaml(shepherd_home, "demo", role="platform-admin", api_key_env="GHOST_KEY_X")
    _write_env(shepherd_home / "shared.env", ["SOME_OTHER_KEY=x"])
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    line = _line(proc, "C3 模型凭据")
    assert line.startswith("[FAIL]"), line
    assert "GHOST_KEY_X" in line


def test_feishu_reference_empty_is_fail(tmp_path):
    """``profile.env`` 的飞书键（app_id_env 同名）为空且无凭据 JSON ⇒ FAIL，并说清网关读哪两种形态。"""
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_env(
        shepherd_home / "profiles" / "demo" / "profile.env",
        ["FEISHU_APP_ID=", "FEISHU_APP_SECRET=dummy"],
    )
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    line = _line(proc, "C4 飞书凭据引用")
    assert line.startswith("[FAIL]"), line
    # 判据走运行期同一个 resolver ⇒ 文案按**来源**说话（不再是「profile.env 里没填」）：
    # 断言语义两段（读不到凭据 + 指名缺的键），不锁具体措辞。
    assert "网关读不到凭据" in line
    assert "FEISHU_APP_ID" in line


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
    ``shepherd-listener.service``（名字由生成器派生，doctor **委托**它）。

    落点自带解释器：用 :func:`_checkout_with_venv` 造（tmp 里的 git 检出 + 真 venv 形态的
    ``.venv``）并以 ``--dir`` 指过去 ⇒ **无 ``.venv`` 的检出（= CI）上也真跑**，
    不再靠宿主 ``.venv`` 运气的 skip 遮住这条判据。
    """
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_unit(unit_dir, "shepherd-demo.service", "demo", home, shepherd_home=shepherd_home)
    _enable_link(unit_dir, "shepherd-demo.service")
    (unit_dir / "shepherd-listener.service").unlink()
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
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
# F2 · #280：memory.db 的判据走载体基线 MEMORY_SCHEMA_MAX（016+ 不属本库）
# ══════════════════════════════════════════════════════════════════════


def _f2_fix_hint(proc: subprocess.CompletedProcess, label: str = "F2 迁移一致") -> str:
    """取某项检查**紧跟着**的「修复:」那一行（没有 ⇒ 空串）。"""
    lines = _out(proc).splitlines()
    for i, ln in enumerate(lines):
        if ln.startswith(("[OK]", "[WARN]", "[FAIL]")) and f" {label} " in ln:
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            return nxt if "修复:" in nxt else ""
    raise AssertionError(f"输出里没有检查项 {label!r}:\n{_out(proc)}")


def _memory_world(root: Path, *, versions, tables=(), db_name: str = "memory.db") -> Path:
    """只带一个库的最小世界（F2 专用）：home + data/<db_name>，落点 = 本仓。"""
    home = root / "home"
    shep = home / ".shepherd"
    shep.mkdir(parents=True)
    _write_profile_yaml(shep, "demo")
    _write_env(shep / "shared.env", ["SHEPHERD_API_KEY=x"])
    _write_db(shep / "data" / db_name, list(versions), tables=tables)
    return home


def _doctor_f2(tmp_path: Path, home: Path) -> tuple[subprocess.CompletedProcess, str]:
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", tmp_path / "units", home=home
    )
    return proc, _line(proc, "F2 迁移一致")


def test_fresh_memory_db_from_bootstrap_is_ok_not_fail(tmp_path):
    """#280：``bootstrap_memory_db()`` 建出的 fresh memory.db ⇒ F2 只认载体基线，报 15/15 OK。

    这个库的账本正是 1..``MEMORY_SCHEMA_MAX``，且 001/010 建的旧单库表
    （``sessions`` / ``cron_jobs``）还在 —— 016+ 的迁移文件按名字命中它们。改动前
    F2 拿账本 15 对迁移目录文件数判「滞后」，再被这些命中算成 inscope>0 ⇒ FAIL +
    建议 ``run_all()``（那会把别的载体的 DDL 写进 memory.db，见 #280）。
    """
    home = tmp_path / "home"
    shep = home / ".shepherd"
    shep.mkdir(parents=True)
    _write_profile_yaml(shep, "demo")
    _write_env(shep / "shared.env", ["SHEPHERD_API_KEY=x"])
    db = shep / "data" / "memory.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_memory_db(str(db))
    conn = sqlite3.connect(str(db))
    versions = [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY version")]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    conn.close()
    assert versions == list(range(1, MEMORY_SCHEMA_MAX + 1)), versions
    assert {"sessions", "cron_jobs"} <= tables, tables

    proc, line = _doctor_f2(tmp_path, home)
    assert line.startswith("[OK]"), _out(proc)
    assert f"memory.db: schema_version {MEMORY_SCHEMA_MAX}/{MEMORY_SCHEMA_MAX}" in line, line
    assert not any(ln.startswith("[FAIL] F2") for ln in _out(proc).splitlines()), _out(proc)


def test_legacy_memory_db_at_carrier_baseline_is_ok_not_fail(tmp_path):
    """#280：legacy memory.db（账本 1..15 + 旧单库表 sessions/cron_jobs）同样报 15/15 OK。"""
    tables = ("sessions", "cron_jobs", "messages", "requirement_tickets")
    home = _memory_world(tmp_path, versions=range(1, MEMORY_SCHEMA_MAX + 1), tables=tables)
    proc, line = _doctor_f2(tmp_path, home)
    assert line.startswith("[OK]"), _out(proc)
    assert f"{MEMORY_SCHEMA_MAX}/{MEMORY_SCHEMA_MAX}" in line, line
    assert "run_all()" not in _f2_fix_hint(proc)


def test_memory_db_without_ledger_stays_unmanaged_ok(tmp_path):
    """还没记账本的 legacy memory.db（只有自愈表）⇒ 照旧「非迁移系统管理」OK，不 FAIL。"""
    home = tmp_path / "home"
    shep = home / ".shepherd"
    shep.mkdir(parents=True)
    _write_profile_yaml(shep, "demo")
    _write_env(shep / "shared.env", ["SHEPHERD_API_KEY=x"])
    db = shep / "data" / "memory.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    proc, line = _doctor_f2(tmp_path, home)
    assert line.startswith("[OK]"), _out(proc)
    assert "memory.db: 非迁移系统管理" in line, line


def test_memory_db_ledger_past_baseline_is_fail_without_run_all_hint(tmp_path):
    """账本越过载体基线（1..16，被无上限 run_all() 写过）⇒ FAIL，修复提示不再是 run_all()。"""
    home = _memory_world(tmp_path, versions=range(1, MEMORY_SCHEMA_MAX + 2), tables=("memories",))
    proc, line = _doctor_f2(tmp_path, home)
    assert line.startswith("[FAIL]"), line
    assert "越过载体基线" in line, line
    hint = _f2_fix_hint(proc)
    assert "bootstrap_memory_db" in hint, hint
    assert "MigrationRunner(" not in hint, hint


def test_memory_db_lag_inside_baseline_hint_is_ceiling_bounded(tmp_path):
    """载体基线内真滞后（账本 1..14，缺 015）⇒ FAIL，修复命令带 max_version=载体基线。"""
    home = _memory_world(tmp_path, versions=range(1, MEMORY_SCHEMA_MAX), tables=("memories",))
    proc, line = _doctor_f2(tmp_path, home)
    assert line.startswith("[FAIL]"), line
    assert f"{MEMORY_SCHEMA_MAX - 1}/{MEMORY_SCHEMA_MAX}" in line, line
    hint = _f2_fix_hint(proc)
    assert "max_version=MEMORY_SCHEMA_MAX" in hint, hint
    assert ".run_all()'" not in hint, hint


def test_ceiling_only_applies_to_memory_db(tmp_path):
    """载体基线上限只对 memory.db 生效：别的 ledgered 库照旧按「全部迁移文件」判滞后。"""
    home = _memory_world(tmp_path, versions=range(1, 4), tables=("memories",), db_name="other.db")
    _, line = _doctor_f2(tmp_path, home)
    assert line.startswith("[FAIL]"), line
    assert "other.db" in line, line
    assert f"3/{_mig_count()}" in line, line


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
        ["bash", str(INSTALL_SH), "--lang", "zh", "--help"], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0
    assert "doctor" in proc.stdout
    assert "自检" in proc.stdout


# ══════════════════════════════════════════════════════════════════════
# C11 · 明文凭据扫（D5：密钥只许写 *_env 引用）
# ══════════════════════════════════════════════════════════════════════


def _plant_plaintext_token(shepherd_home: Path, profile: str) -> Path:
    """把哨兵值当明文令牌写进 profile.yaml（造「已泄漏」的形态）."""
    cfg_path = shepherd_home / "profiles" / profile / "profile.yaml"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    data["deployment"]["flute"] = {
        "endpoint": "http://127.0.0.1:1",
        "flute_token": SENTINEL,
        "flute_token_env": "FLUTE_TOKEN",  # 引用键不算明文，不许被判红
    }
    cfg_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    return cfg_path


def test_plaintext_credential_is_warn_and_value_is_never_printed(tmp_path):
    """命中 ⇒ WARN，只报 profile 名 + 键路径；**值一个字都不许出现**（D14）.

    落点用 :func:`_checkout_with_venv` + ``--dir``：**点分键路径**（``deployment.flute.
    flute_token``）只有「落点自带框架解释器」那一路才会报（反序列化后逐叶子拼路径）；
    取不到解释器时 doctor 走降级行扫描，只报叶子键名 ``flute_token``。用例原先没给
    ``--dir`` ⇒ 落点 = 脚本自己所在的检出，断言成不成立取决于**运行者本仓有没有
    ``.venv``**（CI 不建 ``.venv``、本地也未必有 —— 历史上本地恒红、CI 恒绿）。
    """
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _plant_plaintext_token(shepherd_home, "demo")

    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    line = _line(proc, "C11 明文凭据")

    assert line.startswith("[WARN]"), line
    assert "demo:deployment.flute.flute_token" in line
    assert "修复:" in _out(proc), "非 OK 的行必须附一条改法"
    assert SENTINEL not in _out(proc), "doctor 把凭据值打印出来了（红线）"


def test_reference_keys_are_not_mistaken_for_plaintext(tmp_path):
    """``*_env`` 是**引用**（值是变量名）—— 干净实例必须报「未发现明文凭据」."""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    cfg_path = shepherd_home / "profiles" / "demo" / "profile.yaml"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    data["deployment"]["flute"] = {
        "endpoint": "http://127.0.0.1:1",
        "flute_token_env": "FLUTE_TOKEN",
    }
    cfg_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))

    proc, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)
    line = _line(proc, "C11 明文凭据")

    assert line.startswith("[OK]"), line
    assert "未发现明文凭据" in line


def test_plaintext_scan_also_covers_other_profiles(tmp_path):
    """泄漏面跨 profile：扫**所有** ``profiles/*/profile.yaml``，不只本身份.

    落点同上一条（:func:`_checkout_with_venv` + ``--dir``）：点分键路径只由有框架
    解释器那一路报出，不给 ``--dir`` 时断言取决于运行者本仓有没有 ``.venv``。
    """
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_profile_yaml(shepherd_home, "other")
    _plant_plaintext_token(shepherd_home, "other")

    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    line = _line(proc, "C11 明文凭据")

    assert line.startswith("[WARN]"), line
    assert "other:deployment.flute.flute_token" in line
    assert SENTINEL not in _out(proc)


def test_plaintext_scan_still_concludes_without_framework_interpreter(tmp_path):
    """无框架解释器（降级 grep）也要给结论 —— 不许崩溃、不许假装扫过."""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _plant_plaintext_token(shepherd_home, "demo")
    checkout = _git_repo(tmp_path / "checkout-novenv")  # 没有 .venv ⇒ doctor_python 取不到

    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", unit_dir, "--dir", checkout, home=home
    )
    line = _line(proc, "C11 明文凭据")

    assert line.startswith("[WARN]"), line
    # 降级路径只认「key: 标量」行 ⇒ 报**叶子键名**（不拼点分路径；有解释器时才拼）
    assert "demo:flute_token" in line
    assert SENTINEL not in _out(proc)


def _plant_budget_key(shepherd_home: Path, profile: str) -> None:
    """写一个**预算数字**（``model.max_tokens``）—— 含 ``token`` 词，但不是凭据."""
    cfg_path = shepherd_home / "profiles" / profile / "profile.yaml"
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    data.setdefault("model", {})["max_tokens"] = 8192
    cfg_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


def test_budget_numbers_are_not_mistaken_for_plaintext(tmp_path):
    """词表按**词段**匹配：``model.max_tokens`` 不是凭据 ⇒ 干净实例仍报「未发现明文凭据」.

    子串匹配（``token`` in 键名）会把预算数字判成明文凭据：干净实例报 WARN，
    等于把护栏变成噪音，真泄漏反而被忽略。
    """
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _plant_budget_key(shepherd_home, "demo")

    proc, _ = _run_doctor(tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home)
    line = _line(proc, "C11 明文凭据")

    assert line.startswith("[OK]"), line
    assert "未发现明文凭据" in line
    assert "max_tokens" not in line


def test_budget_numbers_are_not_mistaken_for_plaintext_without_interpreter(tmp_path):
    """降级 grep 路径同一条判据：``max_tokens`` 不命中，``flute_token`` 仍命中."""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _plant_budget_key(shepherd_home, "demo")
    checkout = _git_repo(tmp_path / "checkout-novenv")

    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", unit_dir, "--dir", checkout, home=home
    )
    line = _line(proc, "C11 明文凭据")

    assert line.startswith("[OK]"), line
    assert "max_tokens" not in line


# ══════════════════════════════════════════════════════════════════════
# A6 · 建 venv 的能力（实测 2026-10-08：裸 Ubuntu 上死在第 3 步才抛 Python 英文原文）
# ══════════════════════════════════════════════════════════════════════


def _fake_uname(bin_dir: Path, *, machine: str = "mips64", system: str = "Linux") -> None:
    """装一个假 `uname`（PATH 前置）：把本机伪装成**pin 表里没有的**平台。

    用途：造「自取不可得」的形态（平台无对应 uv 产物）—— 这是本卡升级「第 1 步必需项」
    后仍必须存在的那条 FAIL 路径。它只影响 uv_bootstrap_target 的平台判定，
    其余命令（git / tar / curl…）照常走真身。
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    p = bin_dir / "uname"
    p.write_text(
        "#!/bin/sh\n"
        f"case \"$1\" in\n  -s) echo {shlex.quote(system)} ;;\n  *) echo {shlex.quote(machine)} ;;\nesac\n"
    )
    p.chmod(0o755)


def _bare_ubuntu_python(
    bin_dir: Path, *, ensurepip_ok: bool = False, no_self_fetch: bool = False
) -> str:
    """造「裸 Ubuntu」形态的 python3 + 受限 PATH，返回该 PATH。

    假 python3 是一层**转发器**（其余一律交给真解释器），只对「建 venv 的能力」说不行：

      * ``import ensurepip`` —— Debian/Ubuntu 把 ensurepip 拆进 python3-venv 包；
        ``ensurepip_ok=True`` 时**不**拦它（造「探针通过、第 3 步仍炸」的形态）；
      * ``-m venv``          —— 报 Python 的英文原文并失败（两种形态都拦）。

    返回的 PATH 不含 uv 所在目录（``/usr/bin:/bin`` 之外只加假 python3 的目录）
    ⇒ 「有 uv 就没有这个问题」那条路也一并断掉，正是现场那台机器的形态。

    ``no_self_fetch=True`` 再多加一个**假 uname**（平台不在 pin 表内）⇒ 自取这条路
    也不可得 —— 「自取 + 兜底都不可得」才是那个真正的必需项。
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
    if no_self_fetch:
        _fake_uname(bin_dir)
    return f"{bin_dir}:/usr/bin:/bin"


def _path_without_python3(bin_dir: Path) -> str:
    """一条**没有 python3** 的 PATH（其余系统命令照常）：把 /usr/bin 的非 python* 命令软链进来。

    模拟「精简发行版 / 容器里没有系统 python3」—— A2 不该因此 FAIL（安装器用 uv 自取
    Python）；同时它也不再是第 1 步的必需项。
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    linked = 0
    for name in sorted(os.listdir("/usr/bin")):
        if name.startswith("python"):
            continue
        src = os.path.join("/usr/bin", name)
        dst = bin_dir / name
        if os.path.lexists(dst) or not os.path.isfile(src):
            continue
        try:
            os.symlink(src, dst)
            linked += 1
        except OSError:
            continue
    assert linked > 100, f"软链进来的系统命令太少（{linked}）—— PATH 形态不成立"
    return str(bin_dir)


#: 托管解释器桩（假 uv 的 `python find` 交出来的那个解释器）。
#:
#: 兜底路径现在按**精确补丁号**自证（`python -V` 必须自报 PY_PIN_VERSION = 3.14.7），
#: 所以假 uv 必须交出一个「真 3.14.7」的托管解释器形态 —— 否则用例会先被自证闸门拦下，
#: 而那些用例要验的是自取链路，不是版本闸门（闸门本身另有专门用例：把 ``reported``
#: 改成别的补丁号即构造出真实失败态）。
#: 其余参数一律转发给真解释器 ⇒ 建 venv 之后的行为与真机同构。
def _managed_python_stub(dir: Path, real_python: str, *, reported: str = "3.14.7") -> Path:
    dir.mkdir(parents=True, exist_ok=True)
    stub = dir / f"managed-python-{reported}"
    stub.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        f"  -V|--version|-VV) echo 'Python {reported}' ;;\n"
        f'  *) exec {shlex.quote(real_python)} "$@" ;;\n'
        "esac\n"
    )
    stub.chmod(0o755)
    return stub


#: 假 uv 的脚本体：只实现安装器真正会用到的子命令（--version / python find / python install /
#: venv / sync）。``venv`` 用**软链真解释器**当 bin/python（够 install.sh 判「解释器已建」）；
#: 其余子命令一律成功返回 —— 本卡验的是「自取链路」，不是 uv 本身。
#:
#: ``state_dir`` + ``record`` 用来复现「托管解释器尚未安装」的时序（真机裸机形态）：
#:   * ``python find`` —— ``<state_dir>/installed`` 不存在时**失败**（真机上此时确实找不到
#:     Python 3.14.7）⇒ 安装器必须走 ``python install`` —— 而那条路径内部有 UI 输出，
#:     正是「值通道被污染」的现场；
#:   * ``python install`` —— 记下「装好了」；``install_ok=False`` 时**失败**（造「上游
#:     没有该精确版本资产」的现场：请求 3.14.7 而索引只到 3.14.5）；
#:   * ``venv`` —— 把收到的 argv **逐行落盘**（``record``）供断言精确比对 ``--python`` 的值。
#: ``record_all`` 把**每次调用的完整命令行**追加落盘（一行一次）⇒ 可以断言「兜底路径请求的
#: 到底是 3.14 还是 3.14.7」，而不必从人类可读的输出里猜。
def _fake_uv_script(
    real_python: str,
    *,
    managed_python: Path,
    state_dir: Path | None = None,
    record: Path | None = None,
    record_all: Path | None = None,
    install_ok: bool = True,
) -> str:
    q = shlex.quote
    if state_dir is not None:
        find = (
            f"test -f {q(str(state_dir / 'installed'))} && echo {q(str(managed_python))} || exit 1"
        )
    else:
        find = f"echo {q(str(managed_python))}"
    if not install_ok:
        install = "echo 'error: no Python 3.14.7 available for download' >&2; exit 1"
    elif state_dir is not None:
        install = f"mkdir -p {q(str(state_dir))}; : > {q(str(state_dir / 'installed'))}"
    else:
        install = ":"
    lines = ["#!/bin/sh"]
    if record_all is not None:
        lines += [f"printf '%s\\n' \"$*\" >> {q(str(record_all))}"]
    lines += [
        'case "$1" in',
        '  --version|-V) echo "uv 0.12.3 (fake)" ;;',
        "  python)",
        '    case "$2" in',
        f"      find) {find} ;;",
        f"      install) {install} ;;",
        "      *) : ;;",
        "    esac ;;",
        "  venv)",
    ]
    if record is not None:
        lines += [
            f"    : > {q(str(record))}",
            f"    for a in \"$@\"; do printf '%s\\n' \"$a\" >> {q(str(record))}; done",
        ]
    lines += [
        '    for v in "$@"; do :; done',
        '    mkdir -p "$v/bin"',
        f'    ln -sf {q(real_python)} "$v/bin/python"',
        "    ;;",
        "esac",
        "exit 0",
    ]
    return "\n".join(lines) + "\n"


def _fake_uv_tarball(root: Path, *, kind: str = "ok") -> tuple[Path, str]:
    """造一个「uv 产物」tar.gz 并返回 ``(路径, sha256)``（现算，不写死）。

    kind:
      * ``ok``     —— 内含可运行的 ``uv``（自取成功路径）
      * ``norun``  —— 内含**跑不起来**的 ``uv``（shebang 指向不存在的解释器 ⇒ 不可执行）
      * ``nouvd``  —— 是合法 tar.gz 但没有 ``uv`` 文件（解包失败的另一支）
      * ``garbage``—— 不是 tar.gz（解包失败）
    """
    import io
    import tarfile

    root.mkdir(parents=True, exist_ok=True)
    real_python = shutil.which("python3") or "/usr/bin/python3"
    archive = root / f"uv-fake-{kind}.tar.gz"
    if kind == "garbage":
        archive.write_bytes(b"\x1f\x8b\x08\x00this-is-not-a-real-gzip-stream\x00" * 3)
        return archive, hashlib.sha256(archive.read_bytes()).hexdigest()

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if kind == "nouvd":
            payload = b"#!/bin/sh\necho not-uv\n"
            info = tarfile.TarInfo("uv-0.12.3-linux-x86_64/other")
        elif kind == "norun":
            payload = b"#!/nonexistent/interpreter\n"
            info = tarfile.TarInfo("uv-0.12.3-linux-x86_64/uv")
        else:
            payload = _fake_uv_script(
                real_python,
                managed_python=_managed_python_stub(root / f"managed-{kind}", real_python),
            ).encode()
            info = tarfile.TarInfo("uv-0.12.3-linux-x86_64/uv")
        info.size = len(payload)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(payload))
    archive.write_bytes(buf.getvalue())
    return archive, hashlib.sha256(archive.read_bytes()).hexdigest()


def test_venv_capability_fails_early_on_bare_ubuntu(tmp_path):
    """A6：无 uv、**无法自取**（平台不在 pin 表内）且缺 ensurepip ⇒ A 段就 FAIL 并给命令。

    钉的是「不把失败推迟到第 3 步」：用户该在自检里就看到「一条 apt 或一个 uv」，
    而不是到第 3 步去读 Python 的英文原文。
    """
    home, _sh, unit_dir = _healthy_world(tmp_path)
    path = _bare_ubuntu_python(tmp_path / "fakebin", no_self_fetch=True)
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


def test_venv_capability_three_states_say_which_path_works(tmp_path):
    """A6 三态各自说清**走的是哪条路**（uv / 自取 uv / python3 -m venv），不靠读者猜。

    态 ①：uv 在 PATH（本机形态）⇒ OK「建 venv 不依赖 ensurepip」
    态 ②：无 uv 但能自取（裸 Ubuntu：有 curl、平台在 pin 表内）⇒ OK「将自取 uv <pin>」
    态 ③：无 uv 且不能自取、但 ensurepip 就位 ⇒ OK「python3 -m venv 可用」
    """
    home, _sh, unit_dir = _healthy_world(tmp_path)

    # 态 ① —— 真 uv 在 PATH 上（本机装了 uv 才有此形态；没有就跳过这一态）
    if shutil.which("uv"):
        proc1, _ = _run_doctor(
            tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home, timeout=120
        )
        line1 = _line(proc1, "A6 venv 能力")
        assert line1.startswith("[OK]"), line1
        assert "不依赖 ensurepip" in line1, line1

    # 态 ② —— 裸 Ubuntu（无 uv）+ 有下载工具 + 平台在 pin 表内 ⇒ 自取
    bin2 = tmp_path / "fakebin-self"
    path2 = _bare_ubuntu_python(bin2)
    if not shutil.which("uv", path=path2):
        proc2, _ = _run_doctor(
            tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home,
            extra_env={"PATH": path2}, timeout=120,
        )
        line2 = _line(proc2, "A6 venv 能力")
        assert line2.startswith("[OK]"), line2
        assert "将自取 uv" in line2, line2
        # A5 同源：缺 uv 但能自取 ⇒ 说「将自取」，**不再**说「将回退」
        assert _line(proc2, "A5 uv").startswith("[OK]"), _out(proc2)
        assert "将自取 uv" in _line(proc2, "A5 uv"), _line(proc2, "A5 uv")

    # 态 ③ —— 不能自取，但 ensurepip 就位 ⇒ 回退 python3 -m venv
    bin3 = tmp_path / "fakebin-fallback"
    path3 = _bare_ubuntu_python(bin3, ensurepip_ok=True, no_self_fetch=True)
    if not shutil.which("uv", path=path3):
        line3 = _line(
            _run_doctor(
                tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home,
                extra_env={"PATH": path3}, timeout=120,
            )[0],
            "A6 venv 能力",
        )
        assert line3.startswith("[OK]"), line3
        assert "python3 -m venv 可用" in line3, line3


def test_installer_stage_venv_failure_keeps_stderr_and_adds_fix(tmp_path):
    """第 3 步兜底路径失败：**保留** Python 英文原文，**追加**一行可复制修复指引。

    造的是「uv 完全不可得」（平台不在 pin 表内 + PATH 里无 uv）⇒ 安装器走
    `python3 -m venv` 兜底，而裸 Ubuntu 上它必然失败。真跑安装器（隔离 HOME /
    --dir，``--skip-profile --no-enable``）：第 3 步就失败 ⇒ 阶段 4 之后一概不落盘，
    且退出码仍是「安装失败 = 1」（三态语义不动）。
    """
    path = _bare_ubuntu_python(tmp_path / "fakebin", no_self_fetch=True)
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


def _isolated_installer(root: Path) -> Path:
    """把 install.sh 复制到一个**没有兄弟 dist/** 的目录里再跑。

    `bundle_resolve` 的第 ③ 级看的是 `$SCRIPT_DIR/dist` 与 `$SCRIPT_REPO/dist`——即安装器
    自身位置，**不看 cwd**。本机若刚跑过 `scripts/bundle/build.sh`，仓库根的 `dist/` 里就躺着
    真实 bundle ⇒ 安装器会选内置运行时而不是「自取 uv」这条链，把这些用例的前提（无 bundle
    ⇒ 联网自取）悄悄破掉（与 test_install_bundle.py 里同款隔离要求）。
    复制到 `<root>/iso/install.sh` ⇒ 两级 dist/ 都不存在，而成 **clone 来源**仍由
    `--repo-url "$REPO_ROOT"` 显式给出，语义不变。
    """
    iso = root / "iso"
    iso.mkdir(parents=True, exist_ok=True)
    dst = iso / "install.sh"
    shutil.copy(INSTALL_SH, dst)
    return dst


def _run_installer(
    root: Path,
    path: str,
    home: Path,
    *,
    dest: Path | None = None,
    extra_env: dict | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess:
    """真跑安装器（隔离 HOME / --dir / --repo-url 指向本仓，离线可用）。

    默认 ``--skip-profile --no-enable`` ⇒ 只走 1–5 阶段（本卡验的是「自取工具链 → 建
    venv」这条链）。``dest`` 已存在且是 git 检出时被**复用**（跳过 clone，省时间）。
    跑的是**隔离副本**（无兄弟 dist/）⇒ 仓库里有没有建好的 bundle 都不影响这些用例。
    """
    env = {
        **os.environ,
        "PATH": path,
        "HOME": str(home),
        "SHEPHERD_HOME": str(home / ".shepherd"),
        "SHEPHERD_INSTALL_VERBOSE": "1",
        "SHEPHERD_INSTALL_LANG": "zh",
    }
    env.pop("SHEPHERD_PROFILE", None)
    # 自取开关一律由用例显式给出（外层环境带来的不算，见 _run_doctor 同款收敛）
    for _k in ("SHEPHERD_UV_URL", "SHEPHERD_UV_SHA256", "SHEPHERD_UV_MIRROR"):
        env.pop(_k, None)
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(_isolated_installer(root)), "--dir", str(dest or (root / "dest")),
         "--repo-url", str(REPO_ROOT), "--skip-profile", "--no-enable"],
        capture_output=True, text=True, check=False, env=env, cwd=str(root), timeout=timeout,
    )


def test_installer_prerequisites_stop_at_step_1_when_self_fetch_impossible(tmp_path):
    """「自取 + 兜底都不可得」⇒ **第 1 步**就停，且**不再**宣称「将回退」。

    「无 uv ⇒ 将回退 python3 -m venv + pip」在回退路径也不可用时是**误导**：它把用户
    引向一条不存在的路。此处自取也不可得（平台不在 pin 表内）⇒ uv 的缺失升级为必需项，
    且必须给出两条可复制命令。本卡把「缺 uv 且缺 ensurepip」升级为「自取 + 兜底都不可得」。
    """
    path = _bare_ubuntu_python(tmp_path / "fakebin", no_self_fetch=True)
    if shutil.which("uv", path=path):
        pytest.skip("受限 PATH 里仍解析得到 uv（本机形态）—— 必需项形态无从构造")
    home = tmp_path / "home"
    home.mkdir()
    proc = _run_installer(tmp_path, path, home)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 1, out
    assert "缺少必需前提" in out, out
    assert "建 venv 的能力" in out, out
    assert "无法自取" in out, out
    assert "astral.sh/uv/install.sh" in out, out
    assert "apt install -y python3" in out and "-venv" in out, out
    # 误导性降级项不许再出现（该场景下回退路径根本不存在）
    assert "将回退 python3 -m venv + pip" not in out, out
    # 也**不许**再报「python3 >= 3.11（必需）」—— 系统 python3 已不是硬前提
    assert "python3 >= 3.11（必需）" not in out, out
    # 停在第 1 步：第 2 步（取代码）不许开始
    assert "2/9" not in out, out
    assert not (tmp_path / "dest").exists(), out


def test_installer_prerequisites_pass_on_bare_ubuntu_when_self_fetch_available(tmp_path):
    """裸 Ubuntu（无 uv、无 python3-venv）但**能自取** ⇒ 第 1 步不再停：降级项改为「将自取」。

    这是本卡的核心语义升级：那条旧的「必需项」现在只是「安装器自己解决」的一件事。
    """
    path = _bare_ubuntu_python(tmp_path / "fakebin")
    if shutil.which("uv", path=path):
        pytest.skip("受限 PATH 里仍解析得到 uv（本机形态）—— 裸机形态无从构造")
    home = tmp_path / "home"
    home.mkdir()
    dest = _git_repo(tmp_path / "dest")  # 预置检出 ⇒ 跳过 clone，直接进第 3 步
    artifact, digest = _fake_uv_tarball(tmp_path / "artifacts", kind="ok")
    proc = _run_installer(
        tmp_path, path, home, dest=dest,
        extra_env={"SHEPHERD_UV_URL": str(artifact), "SHEPHERD_UV_SHA256": digest},
        timeout=180,
    )
    out = proc.stdout + proc.stderr
    assert "缺少必需前提" not in out, out
    assert "2/9" in out, out
    assert "将自取 uv" in out, out
    # 一路跑过 venv 阶段（本用例的判据止于此；其后凭据/身份类失败不属本卡）
    assert "uv venv（Python" in out, out
    assert (dest / ".venv" / "bin" / "python").exists(), out


def test_installer_keeps_uv_downgrade_when_venv_fallback_works(tmp_path):
    """缺 uv、**不能自取**、但兜底路径可用 ⇒ 维持降级项（如实告知，不误报为必需）。"""
    path = _bare_ubuntu_python(tmp_path / "fakebin", ensurepip_ok=True, no_self_fetch=True)
    if shutil.which("uv", path=path):
        pytest.skip("受限 PATH 里仍解析得到 uv（本机形态）—— 降级项形态无从构造")
    home = tmp_path / "home"
    home.mkdir()
    proc = _run_installer(tmp_path, path, home)
    out = proc.stdout + proc.stderr
    # 前提检查通过（第 3 步才失败，本用例只看第 1 步的口径）
    assert "将回退 python3 -m venv + pip" in out, out
    assert "缺少必需前提" not in out, out
    assert "将自取 uv" not in out, out


# ══════════════════════════════════════════════════════════════════════
# 自取 uv · ensure_uv（成功 / 四类失败分因 / 镜像兜底 / 复用既有 uv / 免 sudo）
# ══════════════════════════════════════════════════════════════════════


def _forbid_escalation(bin_dir: Path) -> None:
    """把 sudo / apt / apt-get 换成**会尖叫的假命令**（PATH 前置）。

    安装器自取工具链全程必须免 sudo；一旦它真的提权，输出里就会出现标记 ⇒ 用例当场红。
    这比 grep 源码可靠：它验的是**真跑时的调用行为**，不是「文本里有没有 sudo」。
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    for tool in ("sudo", "apt", "apt-get", "doas"):
        p = bin_dir / tool
        p.write_text(f"#!/bin/sh\necho 'ESCALATION-ATTEMPTED: {tool} $*' >&2\nexit 99\n")
        p.chmod(0o755)


def _bare_toolchain_proc(tmp_path: Path, *, extra_env: dict, timeout: int = 180):
    """裸 PATH（无 uv）+ 预置检出 + 禁止提权的假命令：跑到第 3 步即止。

    返回 ``(proc, out, dest, home)``。共用装置保证：每个自取用例都同时证明「免 sudo」。
    """
    bin_dir = tmp_path / "fakebin"
    path = _bare_ubuntu_python(bin_dir)
    if shutil.which("uv", path=path):
        pytest.skip("受限 PATH 里仍解析得到 uv（本机形态）—— 自取形态无从构造")
    _forbid_escalation(bin_dir)
    home = tmp_path / "home"
    home.mkdir()
    dest = _git_repo(tmp_path / "dest")  # 预置检出 ⇒ 跳过 clone，直接进第 3 步
    proc = _run_installer(tmp_path, path, home, dest=dest, extra_env=extra_env, timeout=timeout)
    out = proc.stdout + proc.stderr
    assert "ESCALATION-ATTEMPTED" not in out, f"自取过程试图提权（必须免 sudo）:\n{out}"
    return proc, out, dest, home


def _store_entries(home: Path) -> list[str]:
    store = home / ".shepherd" / "tools"
    return sorted(p.name for p in store.iterdir()) if store.is_dir() else []


def test_self_fetch_uv_lands_pinned_artifact_in_private_store(tmp_path):
    """自取成功：本地产物 → **SHA256 校验** → 落到私有 store → 一路跑过 venv 阶段。

    产物来源用 ``SHEPHERD_UV_URL``（本地路径，离线可跑）；摘要由 ``SHEPHERD_UV_SHA256``
    显式给出（离线自备产物的口径 —— 校验照跑，不放宽）。
    """
    artifact, digest = _fake_uv_tarball(tmp_path / "artifacts", kind="ok")
    proc, out, dest, home = _bare_toolchain_proc(
        tmp_path, extra_env={"SHEPHERD_UV_URL": str(artifact), "SHEPHERD_UV_SHA256": digest}
    )
    assert "自取 uv 0.12.3" in out, out
    assert "⛔ 自取 uv 失败" not in out, out
    # 落点：$SHEPHERD_HOME/tools/uv-<版本>-<target>/uv，且可执行
    entries = _store_entries(home)
    assert any(n.startswith("uv-0.12.3-") for n in entries), entries
    uv_bin = home / ".shepherd" / "tools" / next(n for n in entries if n.startswith("uv-0.12.3-")) / "uv"
    assert uv_bin.is_file() and os.access(uv_bin, os.X_OK), uv_bin
    # 自取到的 uv **真被用上**：第 3 步由它建起解释器（一路跑过 venv 阶段）
    assert "uv venv（Python" in out, out
    assert (dest / ".venv" / "bin" / "python").exists(), out


def test_self_fetch_uv_download_failure_is_reported_as_download(tmp_path):
    """下载失败（来源不可达）⇒ 文案「下载失败」+ 退出码 1 + 不落 venv。"""
    proc, out, dest, _home = _bare_toolchain_proc(
        tmp_path,
        extra_env={
            "SHEPHERD_UV_URL": str(tmp_path / "no-such-dir" / "uv.tar.gz"),
            "SHEPHERD_UV_SHA256": "0" * 64,
        },
    )
    assert proc.returncode == 1, out
    assert "自取 uv 失败：下载失败" in out, out
    assert "将自取 uv" in out, out  # 第 1 步的承诺
    assert not (dest / ".venv").exists(), out


def test_self_fetch_uv_tampered_artifact_is_rejected(tmp_path):
    """篡改过的产物（摘要不符）⇒ **必须失败**，且文案是「校验失败」并报出期望摘要。"""
    artifact, digest = _fake_uv_tarball(tmp_path / "artifacts", kind="ok")
    tampered = tmp_path / "artifacts" / "tampered.tar.gz"
    tampered.write_bytes(artifact.read_bytes() + b"# injected")
    proc, out, dest, home = _bare_toolchain_proc(
        tmp_path, extra_env={"SHEPHERD_UV_URL": str(tampered), "SHEPHERD_UV_SHA256": digest}
    )
    assert proc.returncode == 1, out
    assert "自取 uv 失败：校验失败" in out, out
    assert digest in out, out
    assert _store_entries(home) == [], out
    assert not (dest / ".venv").exists(), out


def test_self_fetch_uv_corrupt_archive_is_reported_as_extract(tmp_path):
    """不是合法 tar.gz（传输截断 / 产物损坏）⇒ 文案「解包失败」。"""
    artifact, digest = _fake_uv_tarball(tmp_path / "artifacts", kind="garbage")
    proc, out, _dest, _home = _bare_toolchain_proc(
        tmp_path, extra_env={"SHEPHERD_UV_URL": str(artifact), "SHEPHERD_UV_SHA256": digest}
    )
    assert proc.returncode == 1, out
    assert "自取 uv 失败：解包失败" in out, out


def test_self_fetch_uv_archive_without_binary_is_extract_failure(tmp_path):
    """压缩包里没有 uv 文件 ⇒ 仍归「解包失败」，且说清原因。"""
    artifact, digest = _fake_uv_tarball(tmp_path / "artifacts", kind="nouvd")
    proc, out, _dest, _home = _bare_toolchain_proc(
        tmp_path, extra_env={"SHEPHERD_UV_URL": str(artifact), "SHEPHERD_UV_SHA256": digest}
    )
    assert proc.returncode == 1, out
    assert "解包失败" in out, out
    assert "没有 uv 可执行文件" in out, out


def test_self_fetch_uv_not_runnable_is_reported_as_not_executable(tmp_path):
    """解出来了但**跑不起来**（架构不匹配 / 产物损坏）⇒ 文案「不可执行」，且不留坏产物。"""
    artifact, digest = _fake_uv_tarball(tmp_path / "artifacts", kind="norun")
    proc, out, _dest, home = _bare_toolchain_proc(
        tmp_path, extra_env={"SHEPHERD_UV_URL": str(artifact), "SHEPHERD_UV_SHA256": digest}
    )
    assert proc.returncode == 1, out
    assert "自取 uv 失败：不可执行" in out, out
    assert _store_entries(home) == [], out


def _local_uv_target() -> str | None:
    """本机在 pin 表里的 target 键（与 install.sh 的 uv_bootstrap_target 同形）。

    只在 glibc Linux / macOS 上给出；musl 与未知平台返回 ``None``（用例跳过）。
    """
    import platform as _platform

    arch = {"x86_64": "x86_64", "amd64": "x86_64",
            "aarch64": "aarch64", "arm64": "aarch64"}.get(_platform.machine().lower())
    if arch is None:
        return None
    system = _platform.system()
    if system == "Darwin":
        return f"darwin-{arch}"
    if system == "Linux":
        if os.path.exists(f"/lib/ld-musl-{arch}.so.1"):
            return None
        return f"linux-{arch}"
    return None


def _fake_curl_blocking_github(bin_dir: Path) -> None:
    """假 curl：对 github.com 一律失败（模拟「主源网络不可达」），其余原样转发真 curl。"""
    real = shutil.which("curl")
    assert real, "本用例需要真的 curl（假 curl 只是一层转发）"
    bin_dir.mkdir(parents=True, exist_ok=True)
    p = bin_dir / "curl"
    p.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  case "$a" in\n'
        '    *github.com*) echo "curl: (6) Could not resolve host" >&2; exit 6 ;;\n'
        "  esac\n"
        "done\n"
        f'exec {shlex.quote(real)} "$@"\n'
    )
    p.chmod(0o755)


def test_self_fetch_uv_mirror_is_content_addressed_fallback(tmp_path):
    """主源不可达 ⇒ 自动改走镜像，且镜像路径是**内容寻址** `<mirror>/<sha256>/uv-<ver>-<target>.tar.gz`。"""
    target = _local_uv_target()
    if target is None:
        pytest.skip("本机平台不在 pin 表内 / 是 musl ⇒ 内容寻址形态无从构造")
    artifact, digest = _fake_uv_tarball(tmp_path / "artifacts", kind="ok")

    # 镜像里按内容寻址摆好产物：<mirror>/<sha256>/uv-<版本>-<target>.tar.gz
    mirror = tmp_path / "mirror"
    placed = mirror / digest / f"uv-0.12.3-{target}.tar.gz"
    placed.parent.mkdir(parents=True)
    placed.write_bytes(artifact.read_bytes())

    bin_dir = tmp_path / "fakebin"
    path = _bare_ubuntu_python(bin_dir)
    if shutil.which("uv", path=path):
        pytest.skip("受限 PATH 里仍解析得到 uv（本机形态）—— 自取形态无从构造")
    _forbid_escalation(bin_dir)
    _fake_curl_blocking_github(bin_dir)

    home = tmp_path / "home"
    home.mkdir()
    dest = _git_repo(tmp_path / "dest")
    proc = _run_installer(
        tmp_path, path, home, dest=dest,
        extra_env={"SHEPHERD_UV_MIRROR": mirror.as_uri(), "SHEPHERD_UV_SHA256": digest},
        timeout=180,
    )
    out = proc.stdout + proc.stderr
    assert "ESCALATION-ATTEMPTED" not in out, out
    assert "自取 uv 0.12.3" in out, out          # 主源失败后镜像救回来了
    assert "下载失败" not in out, out
    assert (dest / ".venv" / "bin" / "python").exists(), out


def test_existing_uv_is_reused_without_downloading(tmp_path):
    """机器上已有 uv ⇒ **直接复用**：不下载、不落私有 store（SHEPHERD_UV_URL 指到不存在的地址也不受影响）。"""
    bin_dir = tmp_path / "fakebin"
    path = _bare_ubuntu_python(bin_dir)
    real_python = shutil.which("python3")
    assert real_python
    uv_shim = bin_dir / "uv"
    managed = _managed_python_stub(tmp_path / "uvmanaged", real_python)
    uv_shim.write_text(_fake_uv_script(real_python, managed_python=managed))
    uv_shim.chmod(0o755)

    home = tmp_path / "home"
    home.mkdir()
    dest = _git_repo(tmp_path / "dest")
    proc = _run_installer(
        tmp_path, path, home, dest=dest,
        extra_env={"SHEPHERD_UV_URL": str(tmp_path / "no-such-dir" / "uv.tar.gz")},
        timeout=180,
    )
    out = proc.stdout + proc.stderr
    assert "复用本机 uv" in out, out
    assert "自取 uv 失败" not in out, out          # 一次下载都没尝试
    assert "自取 uv 0.12.3" not in out, out
    assert _store_entries(home) == [], out         # 没往私有 store 里放第二份
    assert (dest / ".venv" / "bin" / "python").exists(), out


def test_uv_venv_receives_a_clean_single_line_interpreter_path(tmp_path):
    """回归：`uv venv --python` 收到的必须是**干净的单行路径**（真机裸机形态实测过一次）。

    坑：bootstrap_python 曾用 stdout 返回解释器路径，而函数内部 `run` 的进度行**也走 stdout**
    ⇒ 调用方 `$(bootstrap_python)` 拿到「进度行 + 下载日志 + 路径」一坨多行文本，uv 报
    `No interpreter found at path`，安装死在**第 3 步** —— 正是本卡要消灭的那类死法。

    装置把时序钉在「托管解释器尚未安装」（假 uv 的 `python find` 先失败）：
    只有这条路径会触发函数内部的 UI 输出，也就是污染的必要条件。
    """
    bin_dir = tmp_path / "fakebin"
    path = _bare_ubuntu_python(bin_dir)
    _forbid_escalation(bin_dir)
    real_python = shutil.which("python3")
    assert real_python
    record = tmp_path / "uv-argv.txt"
    managed = _managed_python_stub(tmp_path / "uvmanaged", real_python)
    uv_shim = bin_dir / "uv"
    uv_shim.write_text(
        _fake_uv_script(real_python, managed_python=managed, state_dir=tmp_path / "uvstate", record=record)
    )
    uv_shim.chmod(0o755)

    home = tmp_path / "home"
    home.mkdir()
    dest = _git_repo(tmp_path / "dest")
    proc = _run_installer(tmp_path, path, home, dest=dest, timeout=180)
    out = proc.stdout + proc.stderr
    assert "ESCALATION-ATTEMPTED" not in out, out
    assert "自取 Python 3.14.7" in out, out          # 真走了「uv 下载托管解释器」那条路
    assert "解析不到可执行的解释器" not in out, out   # 值通道没被污染（污染时这里会先炸）
    assert "兜底自取 Python" not in out, out         # 版本自证通过（托管解释器自报 3.14.7）
    assert record.exists(), out
    argv = record.read_text().splitlines()
    assert "--python" in argv, argv
    py_arg = argv[argv.index("--python") + 1]
    assert py_arg == str(managed), f"--python 收到的不是干净路径: {py_arg!r}"
    assert (dest / ".venv" / "bin" / "python").exists(), out


def _installer_with_fake_uv(tmp_path, *, managed: Path, **uv_kwargs) -> tuple:
    """装置：机器上**已有 uv**（假 uv，可按用例定制 `python find/install` 的行为）。

    ⇒ 安装器走第 3 步的「本机已有 uv ⇒ 自取 / 挑选 Python」那条路（不下载 uv、不落
    私有 store），于是兜底 Python 路径可以独立于 uv 自取链路被钉住。
    """
    bin_dir = tmp_path / "fakebin"
    path = _bare_ubuntu_python(bin_dir)
    _forbid_escalation(bin_dir)
    uv_shim = bin_dir / "uv"
    real_python = shutil.which("python3")
    assert real_python
    uv_shim.write_text(_fake_uv_script(real_python, managed_python=managed, **uv_kwargs))
    uv_shim.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    dest = _git_repo(tmp_path / "dest")
    proc = _run_installer(tmp_path, path, home, dest=dest, timeout=180)
    return proc, proc.stdout + proc.stderr, dest


def test_fallback_requests_exact_patch_and_hard_fails_when_upstream_lacks_it(tmp_path):
    """兜底自取请求的是**精确补丁号 3.14.7**；上游取不到 ⇒ 硬失败 + 两条出路（不回落）。

    现场形态：机器有 uv，但 uv 的索引里没有 3.14.7（只有 3.14.5）。旧行为请求 ``3.14``
    ⇒ 装成 3.14.5，同一台机器上出现两个补丁号，「统一到 3.14.7」恰在兜底场景失效。
    新行为：请求 3.14.7，取不到就**停**，并写清两条出路（装 bundle / 确认上游有该版本）。
    """
    real_python = shutil.which("python3")
    assert real_python
    managed = _managed_python_stub(tmp_path / "uvmanaged", real_python)
    calls = tmp_path / "uv-calls.txt"
    proc, out, dest = _installer_with_fake_uv(
        tmp_path,
        managed=managed,
        state_dir=tmp_path / "uvstate",
        record_all=calls,
        install_ok=False,
    )
    assert "ESCALATION-ATTEMPTED" not in out, out

    # ① 请求的是精确补丁号（真调用记录，不看自述）
    call_lines = calls.read_text().splitlines()
    assert "python find --managed-python 3.14.7" in call_lines, call_lines
    assert "python install --no-bin --no-registry 3.14.7" in call_lines, call_lines
    assert "python find --managed-python 3.14" not in call_lines, call_lines

    # ② 硬失败 + 两条出路（含 bundle）
    assert proc.returncode != 0, out
    assert "兜底自取 Python 3.14.7 失败" in out, out
    assert "两条出路" in out, out
    assert "--bundle" in out, out
    assert "uv python install 3.14.7" in out, out
    assert "不回落" in out, out

    # ③ 没有偷偷换一条路装个别的版本：venv 一个都没建
    assert not (dest / ".venv").exists(), out


def test_fallback_version_self_check_rejects_other_patch(tmp_path):
    """拿到的解释器自报 **3.14.5**（当前上游索引值）⇒ 自证不过即失败，不拿它建 venv。

    「uv 说它是 3.14.7」不算数：真正跑一遍 ``python -V``，自报不是精确 pin 就停。
    这条是「统一版本」的最后一道闸门 —— 没有它，前面请求写得再精确也白搭。
    """
    real_python = shutil.which("python3")
    assert real_python
    managed = _managed_python_stub(
        tmp_path / "uvmanaged", real_python, reported="3.14.5"
    )
    proc, out, dest = _installer_with_fake_uv(tmp_path, managed=managed)

    assert proc.returncode != 0, out
    assert "兜底自取 Python 3.14.7 失败" in out, out
    assert "3.14.5" in out, out                     # 如实报出它自证成了什么
    assert "两条出路" in out and "--bundle" in out, out
    assert "uv venv" not in out, out                # 没拿不合规的解释器往下走
    assert not (dest / ".venv").exists(), out


def test_system_python3_missing_is_warn_not_fail(tmp_path):
    """A2：**没有系统 python3** 不再 FAIL（安装器用 uv 自取 Python）⇒ WARN + 如实说明。"""
    home, _sh, unit_dir = _healthy_world(tmp_path)
    path = _path_without_python3(tmp_path / "nopy")
    assert shutil.which("python3", path=path) is None, "构造失败：PATH 里仍有 python3"
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home,
        extra_env={"PATH": path}, timeout=120,
    )
    line = _line(proc, "A2 系统 python3")
    assert line.startswith("[WARN]"), line
    assert "将自取 Python" in line, line
    # 也不在「必需前提」里出现（它已不是第 1 步的门槛）
    assert "python3 >= 3.11（必需）" not in _out(proc), _out(proc)
    # doctor 照常跑完（不崩、不挂）
    assert "合计:" in _out(proc), _out(proc)


# ══════════════════════════════════════════════════════════════════════
# B5 · CLI 入口（`command -v shepherd`）—— 「装完找不到命令」的自检
# ══════════════════════════════════════════════════════════════════════


def _path_without_shepherd(bin_dir: Path) -> str:
    """一条**解析不到 `shepherd`** 的 PATH（其余系统命令照常）。

    手法与 :func:`_path_without_python3` 同一套（把系统 bin 里的命令软链进来），
    只是**跳过** shepherd。为什么必须自己造：CI 用 `pip install -e ".[dev]"` 装进
    setup-python 的解释器 ⇒ `shepherd` 就在 PATH 上，直接判「取不到」在 CI 上必红。
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    linked = 0
    for d in ("/usr/bin", "/bin"):
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            if name == "shepherd":
                continue
            src = os.path.join(d, name)
            dst = bin_dir / name
            if os.path.lexists(dst) or not os.path.isfile(src):
                continue
            try:
                os.symlink(src, dst)
                linked += 1
            except OSError:
                continue
    assert linked > 100, f"软链进来的系统命令太少（{linked}）—— PATH 形态不成立"
    return str(bin_dir)


def test_cli_entry_absent_from_path_is_warn_with_fix_command(tmp_path):
    """B5：`command -v shepherd` 取不到 ⇒ **WARN**（非 FAIL）+ 一句可复制的修正命令。

    分级为 WARN 是本层的判断：缺 CLI 入口**不挡网关**（主通道照常），与 C5 牧笛同一
    「非阻塞不升级为 FAIL」哲学 —— 但它必须**被看见**（这正是本卡要消灭的形态）。
    """
    home, _sh, unit_dir = _healthy_world(tmp_path)
    path = _path_without_shepherd(tmp_path / "noshepherd")
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home,
        extra_env={"PATH": path}, timeout=240,
    )
    out = _out(proc)
    line = _line(proc, "B5 CLI 入口")
    assert line.startswith("[WARN]"), line
    assert "command -v shepherd" in line, line
    # 修正命令可复制（建链 + PATH），且与安装器 `link` 那段**同源**（同一措辞来源）
    assert "ln -sfn" in out, out
    assert ".local/bin/shepherd" in out, out
    assert 'export PATH=' in out, out
    # 非阻塞：整份 doctor 不因它产生 FAIL
    assert not any(
        ln.startswith("[FAIL]") and "B5 " in ln for ln in out.splitlines()
    ), out


def test_cli_entry_resolved_on_path_is_ok(tmp_path):
    """B5：`shepherd` 解析得到 ⇒ OK，并报出**解析到的路径**（不靠自述）。"""
    home, _sh, unit_dir = _healthy_world(tmp_path)
    bin_dir = tmp_path / "withshepherd"
    path = _path_without_shepherd(bin_dir)
    fake = bin_dir / "shepherd"
    fake.write_text("#!/bin/sh\necho fake\n")
    fake.chmod(0o755)

    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--unit-dir", unit_dir, home=home,
        extra_env={"PATH": path}, timeout=240,
    )
    line = _line(proc, "B5 CLI 入口")
    assert line.startswith("[OK]"), line
    assert str(fake) in line, line


# ══════════════════════════════════════════════════════════════════════
# C5 · 可选组件（牧笛）：未部署 / 不通 / 通 三态 ⇒ WARN / WARN / OK（**永不 FAIL**）
# ══════════════════════════════════════════════════════════════════════


def test_flute_not_enabled_is_warn_not_fail(tmp_path):
    """``platforms`` 未含 flute ⇒ 显式 WARN「未部署 · A2A 不可用」，且**不**升级为 FAIL。"""
    checkout = _checkout_with_venv(tmp_path)
    home, _sh, unit_dir = _healthy_world(tmp_path)
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    out = _out(proc)
    line = _line(proc, "C5 牧笛")
    assert line.startswith("[WARN]"), line
    assert "未部署" in line and "A2A 不可用" in line, line
    # 可选组件：其余全绿时整体仍 exit 0（WARN 不升级为 FAIL）
    assert proc.returncode == 0, out
    assert "[FAIL]" not in out


def test_flute_endpoint_unreachable_is_warn_not_fail(tmp_path):
    """显式配了端点但**不通** ⇒ 仍要报出来（WARN），不得被「平台未启用」的逻辑吞掉。"""
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_profile_yaml(
        shepherd_home, "demo", role="platform-admin",
        platforms=["feishu", "flute"], flute_endpoint="http://127.0.0.1:1",
    )
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    out = _out(proc)
    line = _line(proc, "C5 牧笛")
    assert line.startswith("[WARN]"), line
    assert "127.0.0.1:1" in line and "不可达" in line, line
    assert proc.returncode == 0, out
    assert "[FAIL]" not in out


def test_flute_endpoint_reachable_is_ok(tmp_path):
    """端点可达 ⇒ OK（判据是**真探一次**，不是读配置）。"""
    import socket

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        checkout = _checkout_with_venv(tmp_path)
        home, shepherd_home, unit_dir = _healthy_world(tmp_path)
        _write_profile_yaml(
            shepherd_home, "demo", role="platform-admin",
            platforms=["feishu", "flute"],
            flute_endpoint=f"http://127.0.0.1:{port}",
        )
        proc, _ = _run_doctor(
            tmp_path, "--profile", "demo", "--dir", checkout,
            "--unit-dir", unit_dir, home=home,
        )
    finally:
        srv.close()
    line = _line(proc, "C5 牧笛")
    assert line.startswith("[OK]"), line
    assert f"127.0.0.1:{port}" in line, line


def test_flute_endpoint_falls_back_to_manifest_default(tmp_path):
    """声明了 flute 但**没写** endpoint ⇒ 按**运行期同一口径**取清单默认值再探（不误报未部署）。"""
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_profile_yaml(
        shepherd_home, "demo", role="platform-admin", platforms=["feishu", "flute"]
    )
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir, home=home
    )
    line = _line(proc, "C5 牧笛")
    assert "未部署" not in line, line
    # 清单默认端点 = http://localhost:8765 ⇒ 本机没起牧笛时是 WARN（探过而不是「取不到」）
    assert line.startswith(("[WARN]", "[OK]")), line
    assert "localhost:8765" in line, line


# ══════════════════════════════════════════════════════════════════════
# A7 · 身份与落点（与安装器**同源判据**；只读 · 永不 FAIL）
#
# 与安装器守卫同一份判据（`login_home` / `is_root_identity` / `identity_landing_state`）：
#   · `$HOME` != 登录 home ⇒ WARN（可见但不阻断，附一条可复制修复命令）；
#   · root 身份 ⇒ WARN（同样不 FAIL —— 错位不挡主通道，但必须被看见）；
#   · 判不出登录 home ⇒ 不判、不猜（[OK] + 如实说明）；
#   · `--allow-foreign-home` ⇒ [OK]（已显式放行）。
#
# 造「root 身份」「判得出登录 home」两态用假 `id` / 假 `getent`（PATH 前置）——
# 与 :func:`_fake_uname` 同一手法：不真提权，判据仍落在真调用上。
# ══════════════════════════════════════════════════════════════════════


def _fake_identity_tools(
    bin_dir: Path,
    *,
    uid: str | None = None,
    uname: str | None = None,
    passwd_home: str | None = None,
) -> None:
    """PATH 前置目录：假 `id`（接管 `-u` / `-un`）与（可选）假 `getent passwd`。

    未接管的调用一律转发真身（`getent hosts` 等仍走真身 ⇒ 不影响 G 段出站检查）。
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    real_id = shutil.which("id")
    assert real_id, "本用例需要真的 id（假 id 只是一层转发）"
    if uid is not None or uname is not None:
        lines = ["#!/usr/bin/env bash", 'case "$1" in']
        if uid is not None:
            lines.append(f'  -u) printf "%s\\n" {shlex.quote(uid)} ;;')
        if uname is not None:
            lines.append(f'  -un) printf "%s\\n" {shlex.quote(uname)} ;;')
        lines.append(f'  *) exec {shlex.quote(real_id)} "$@" ;;')
        lines.append("esac")
        p = bin_dir / "id"
        p.write_text("\n".join(lines) + "\n")
        p.chmod(0o755)
    if passwd_home is not None:
        real_getent = shutil.which("getent")
        assert real_getent, "本用例需要真的 getent（假 getent 只是一层转发）"
        p = bin_dir / "getent"
        p.write_text(
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = "passwd" ]; then\n'
            f'  printf "fakeuser:x:1000:1000::%s:/bin/bash\\n" {shlex.quote(passwd_home)}\n'
            "  exit 0\n"
            "fi\n"
            f'exec {shlex.quote(real_getent)} "$@"\n'
        )
        p.chmod(0o755)


def _identity_path(bin_dir: Path) -> str:
    return f"{bin_dir}:{os.environ.get('PATH', '')}"


def test_doctor_A7_warns_when_home_is_not_the_login_home(tmp_path):
    """隔离 HOME（= 非登录 home）⇒ A7 是 **WARN**（可见、附修复命令，但不改退出码）。"""
    proc, _ = _run_doctor(tmp_path)
    line = _line(proc, "A7 身份与落点")
    assert line.startswith("[WARN]"), line
    assert "登录 home" in line, line
    assert "修复" in _out(proc), _out(proc)
    assert proc.returncode in (0, 1), _out(proc)      # WARN 不是 FAIL ⇒ 不改退出码


def test_doctor_A7_ok_when_home_matches_login_home(tmp_path):
    """`$HOME` == 登录 home ⇒ A7 是 OK（同源判据的另一态，方向相反）。"""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    bin_dir = tmp_path / "fakebin"
    _fake_identity_tools(bin_dir, uid="1000", uname="fakeuser", passwd_home=str(home))
    proc, _ = _run_doctor(tmp_path, home=home, extra_env={"PATH": _identity_path(bin_dir)})
    line = _line(proc, "A7 身份与落点")
    assert line.startswith("[OK]"), line


def test_doctor_A7_warns_on_root_identity_but_never_fails(tmp_path):
    """root 身份 ⇒ A7 **WARN**（永不 FAIL）+ 一条可复制出路。"""
    bin_dir = tmp_path / "fakebin"
    _fake_identity_tools(bin_dir, uid="0", uname="root")
    proc, _ = _run_doctor(tmp_path, extra_env={"PATH": _identity_path(bin_dir)})
    line = _line(proc, "A7 身份与落点")
    assert line.startswith("[WARN]"), line
    assert "root" in line, line
    assert "修复" in _out(proc), _out(proc)


def test_doctor_A7_ok_when_explicitly_allowed(tmp_path):
    """`--allow-foreign-home` ⇒ A7 报「已显式放行」，不再告警。"""
    proc, _ = _run_doctor(tmp_path, "--allow-foreign-home")
    line = _line(proc, "A7 身份与落点")
    assert line.startswith("[OK]"), line
    assert "放行" in line, line



# ══════════════════════════════════════════════════════════════════════
# G 出站可达性 · 按「生效端点」探（设计 docs/design/provider-endpoint.md D9）
#
# 判据分两层：
#   · **探哪个端口 / 要不要做 TLS** —— 假 ``getent`` / ``timeout`` / ``openssl``
#     （PATH 前置）把真实调用记进日志 ⇒ 从**调用记录**读端口，不从输出里猜；
#   · **认没认对端点** —— 输出里的「官方端点 / 自定义端点 host:port」。
# 这样用例既不依赖网络（10.0.0.5 不必真的可达），也不靠自述。
# ══════════════════════════════════════════════════════════════════════


def _probe_bin(root: Path, log: Path) -> dict:
    """假 getent / timeout / openssl：记调用、不连网。

    ``timeout`` 恒成功（= 对端可达）；``openssl`` 恒失败（只为暴露「被调过」）。
    """
    bin_dir = root / "probebin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    bodies = {
        "getent": "#!/bin/sh\nprintf 'getent %s\\n' \"$*\" >> \"$PROBE_LOG\"\nexit 0\n",
        "timeout": "#!/bin/sh\nprintf 'timeout %s\\n' \"$*\" >> \"$PROBE_LOG\"\nexit 0\n",
        "openssl": "#!/bin/sh\nprintf 'openssl %s\\n' \"$*\" >> \"$PROBE_LOG\"\nexit 1\n",
    }
    for name, body in bodies.items():
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o755)
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}", "PROBE_LOG": str(log)}


def test_doctor_probes_effective_http_endpoint_port_without_tls(tmp_path):
    """验收 9：``model.base_url: http://10.0.0.5:8000/v1`` ⇒ 探 8000、不做 TLS。

    输出必须标「自定义端点 10.0.0.5:8000」，且只给 host:port（路径不上屏）。
    """
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_profile_yaml(
        shepherd_home, "demo", role="platform-admin", base_url="http://10.0.0.5:8000/v1"
    )
    log = tmp_path / "probe.log"
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir,
        home=home, extra_env=_probe_bin(tmp_path, log),
    )
    line = _line(proc, "G 出站可达性")
    assert line.startswith("[OK]"), line
    assert "自定义端点 10.0.0.5:8000" in line, line
    assert "/v1" not in line, f"只打印 host:port，路径不上屏: {line}"

    calls = log.read_text()
    assert "/dev/tcp/10.0.0.5/8000" in calls, calls       # 端口按显式端口取
    # http 端点不做 TLS 握手（飞书域名是 https ⇒ 它那条仍会握手，故按目标断言）
    assert "-connect 10.0.0.5:8000" not in calls, f"http 端点不该做 TLS 握手: {calls}"
    assert "未做 TLS" in line, line


def test_doctor_env_endpoint_beats_model_base_url(tmp_path):
    """验收 5（doctor 侧）：profile.env 的 ``SHEPHERD_BASE_URL`` 胜 ``model.base_url``。

    与运行时同一个解析函数 ⇒ 两处算出的主机一致（不靠约定 / 不靠人肉同步）。
    """
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_profile_yaml(
        shepherd_home, "demo", role="platform-admin", base_url="http://127.0.0.1:9000/v1"
    )
    _write_env(
        shepherd_home / "profiles" / "demo" / "profile.env",
        [
            f"FEISHU_APP_ID={SENTINEL}",
            "FEISHU_APP_SECRET=dummy",
            "SHEPHERD_BASE_URL=http://10.0.0.5:8000/v1",
        ],
    )
    log = tmp_path / "probe.log"
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout, "--unit-dir", unit_dir,
        home=home, extra_env=_probe_bin(tmp_path, log),
    )
    line = _line(proc, "G 出站可达性")
    assert "10.0.0.5:8000" in line, line
    assert "9000" not in _out(proc), _out(proc)
    assert "/dev/tcp/10.0.0.5/8000" in log.read_text()


# ══════════════════════════════════════════════════════════════════════
# G 端点**形态**（`providers/endpoint_checks.py` 接进 doctor）
#
# 为什么必须接：改端点的人是**手工改 `profile.env`** 的，改完只会来跑 doctor。
# 判据已在 config_validator（配置期）与 core/llm.py（运行时日志）上了，但 doctor
# 原先只探 TCP ——「少个 /v1」与「明文 http 过公网」在它眼里都是 OK。
#
# 形态行（`w`）与可达性行（`t`）**分开**：
#   · 形态 = 结论独立于连通性（先报形态、后报可达性）；
#   · 计数口径 —— **只有 `t` 行**算「取到了一条端点」，`w` 不算。
# ══════════════════════════════════════════════════════════════════════

ENDPOINT_SHAPE = "G 端点形态"


def _endpoint_world(
    tmp_path: Path,
    *,
    base_url: str | None = None,
    api_style: str | None = None,
    provider: str = "deepseek",
    feishu_base: str | None = None,
    extra_env: dict | None = None,
    probe: bool = True,
) -> subprocess.CompletedProcess:
    """造「他刚改完 ``profile.env`` 里的端点，来跑 doctor」的形态（隔离 HOME + 临时 home）。

    端点写在 ``profile.env``（**用户真正会改的那个文件**），不是 profile.yaml ——
    这正是原缺口所在。``probe=True`` 时用假 getent/timeout/openssl（记调用、不连网），
    于是形态断言不被网络状况左右。
    """
    checkout = _checkout_with_venv(tmp_path)
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    if provider != "deepseek":
        _write_profile_yaml(shepherd_home, "demo", role="platform-admin", provider=provider)

    lines = [f"FEISHU_APP_ID={SENTINEL}", "FEISHU_APP_SECRET=dummy"]
    if base_url is not None:
        lines.append(f"SHEPHERD_BASE_URL={base_url}")
    if api_style is not None:
        lines.append(f"SHEPHERD_API_STYLE={api_style}")
    if feishu_base is not None:
        lines.append(f"FEISHU_BASE_URL={feishu_base}")
    _write_env(shepherd_home / "profiles" / "demo" / "profile.env", lines)

    env = _probe_bin(tmp_path, tmp_path / "probe.log") if probe else {}
    env.update(extra_env or {})
    proc, _ = _run_doctor(
        tmp_path, "--profile", "demo", "--dir", checkout,
        "--unit-dir", unit_dir, home=home, extra_env=env,
    )
    return proc


def test_doctor_reports_openai_chat_missing_version_segment(tmp_path):
    """验收 1：``openai_chat`` 前缀缺版本段 ⇒ WARN，且**带出实际会请求的 URL**。

    ``http://127.0.0.1:8000`` + ``openai_chat`` 会拼出 ``/chat/completions``（不是
    ``/v1/chat/completions``）—— 这是「TCP 通、路径错」那一类死法，连通性检查看不见。
    """
    proc = _endpoint_world(
        tmp_path, base_url="http://127.0.0.1:8000", api_style="openai_chat"
    )
    out = _out(proc)
    line = _line(proc, ENDPOINT_SHAPE)
    assert line.startswith("[WARN]"), line
    assert "ENDPOINT_MAYBE_MISSING_VERSION" in line, line
    assert "http://127.0.0.1:8000/chat/completions" in line, line
    # 形态与可达性是两行：端点本身仍照探（不然只剩一条 WARN，用户以为没探）
    assert _line(proc, "G 出站可达性").startswith(("[OK]", "[WARN]", "[FAIL]")), out


def test_doctor_reports_plaintext_http_to_public_host(tmp_path):
    """验收 2：``http://8.8.8.8:8000/v1`` ⇒ WARN 明文过公网，点名主机。"""
    proc = _endpoint_world(tmp_path, base_url="http://8.8.8.8:8000/v1")
    line = _line(proc, ENDPOINT_SHAPE)
    assert line.startswith("[WARN]"), line
    assert "SECURITY_RISK" in line, line
    assert "明文" in line, line
    assert "8.8.8.8" in line, line


def test_doctor_silent_on_healthy_https_endpoint(tmp_path):
    """验收 3（噪点检查）：正规 https 端点 ⇒ **没有**形态行。"""
    proc = _endpoint_world(tmp_path, base_url="https://api.deepseek.com/anthropic")
    out = _out(proc)
    assert ENDPOINT_SHAPE not in out, out
    assert _line(proc, "G 出站可达性")  # 可达性那行仍在（没被形态告警吞掉）


def test_doctor_silent_on_private_http_with_version_segment(tmp_path):
    """验收 4（噪点检查）：内网 http + 有版本段 ⇒ 无形态行（内网明文是合法部署形态）。"""
    proc = _endpoint_world(
        tmp_path, base_url="http://127.0.0.1:8000/v1", api_style="openai_chat"
    )
    out = _out(proc)
    assert ENDPOINT_SHAPE not in out, out
    assert "127.0.0.1:8000" in _line(proc, "G 出站可达性")


def test_doctor_still_says_cannot_resolve_when_no_endpoint_at_all(tmp_path):
    """验收 5：一条端点都取不到 ⇒ 仍是原来那条「取不到目标端点」WARN。

    钉的是**计数口径**：`w`（形态）行与 `!model` / `!feishu`（配置有误）行都**不**
    算「取到了端点」，只有 `t` 行算。这里造的是「模型端点解析不出（未知 provider）
    + 飞书域名非法」⇒ 零 `t` 行，WARN 必须照旧出现（`w` 行不能把它顶掉）。
    """
    proc = _endpoint_world(
        tmp_path,
        base_url=None,
        provider="ghost-provider",
        feishu_base="not-a-url",
        probe=False,
    )
    out = _out(proc)
    assert "取不到目标端点" in out, out
    assert ENDPOINT_SHAPE not in out, out


# ══════════════════════════════════════════════════════════════════════
# F4 · 门禁策略（fail-closed 的可见性）
# ══════════════════════════════════════════════════════════════════════


def _gate_world(root: Path, enforce: list[str]) -> subprocess.CompletedProcess:
    """造一个 ``data/flow.db``（含 ``gate_policy``）并把 doctor 跑一遍。

    ``enforce`` = 要置 ``enforce=1`` 的 project_id 列表（``""`` = 全局行）。
    判据只钉 F4 那一行的**内容**：F3 会在这个只有门禁表的库上 FAIL（缺运行期必需
    表），那是另一个用例的事，不影响本组断言。
    """
    checkout = _checkout_with_venv(root)
    home = root / "home"
    db = home / ".shepherd" / "data" / "flow.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE gate_policy ("
        " project_id TEXT PRIMARY KEY,"
        " enforce INTEGER NOT NULL DEFAULT 0,"
        " updated_at_ms INTEGER NOT NULL DEFAULT 0,"
        " updated_by TEXT NOT NULL DEFAULT '')"
    )
    for project in enforce:
        conn.execute(
            "INSERT INTO gate_policy (project_id, enforce) VALUES (?, 1)", (project,)
        )
    conn.commit()
    conn.close()
    proc, _ = _run_doctor(
        root, "--profile", "demo", "--dir", checkout, "--unit-dir", root / "units", home=home
    )
    return proc


def test_f4_reports_enforced_projects_and_fail_closed(tmp_path):
    """已开闸 ⇒ WARN：点名列出的项目 + 「判不了 = 不放行」+ 一行可复制回滚。

    为什么是 WARN 而不是 FAIL：开闸是**人的选择**，不是故障。doctor 只负责让
    「为什么归档被拦」这件事在排障时一眼可见，并给出撤销路径。
    """
    proc = _gate_world(tmp_path, ["prj-x", ""])
    line = _line(proc, "F4 门禁策略")
    assert line.startswith("[WARN]"), _out(proc)
    assert "prj-x" in line and "(全局)" in line, line
    assert "判不了 = 不放行" in line, line
    assert "check_error" in line, line
    assert "UPDATE gate_policy SET enforce=0" in _out(proc), _out(proc)


def test_f4_reports_closed_gate_as_ok(tmp_path):
    """装了门禁层但没开闸 ⇒ OK（行为与改动前一致，不许标红吓人）。"""
    proc = _gate_world(tmp_path, [])
    line = _line(proc, "F4 门禁策略")
    assert line.startswith("[OK]"), _out(proc)
    assert "未开闸" in line, line
