"""env 骨架齐全性 · Env skeleton completeness & idempotent top-up.

判据（对齐「重装时校验 env 骨架齐全性」卡 §验收标准）：

  U1 —— 全新（空）文件 ⇒ 全部补齐，且补的是**生效空行**（``KEY=``，不是注释）
  U2 —— 已完整文件 ⇒ 0 追加、**字节不变**
  U3 —— 缺 2 个键 ⇒ 只补这 2 个；原有行与值逐字保留
  U4 —— 注释掉的键 ⇒ 视为缺失，补的是**生效空行**（原注释行一个字不动）
  U5 —— 无结尾换行 ⇒ 先补换行再追加，格式正确
  U6 —— 权限保持 600；连跑两次幂等（第二次 0 追加、字节不变）
  U7 —— 兄弟文件已给非空值的键**不补空行**（空值会覆盖 —— 实测 systemd
        ``EnvironmentFile`` 后者覆盖前者、``K1=`` 置空）
  U8 —— 绝不打印值（只打印键名）
  U9 —— 必填为空 ⇒ 只报告 + 打印补法；CLI 退出码仍为 0（那是 enable 预检的事）

  安装器场景（模拟 HOME **实跑** install.sh，rc 均为 0）：
  R1 —— 老 ``profile.env``（只有 ``FEISHU_APP_ID=`` / ``FEISHU_APP_SECRET=``）+ 老
        ``shared.env``（只有 ``SHEPHERD_API_KEY=``）⇒ 重装后补上
        ``SHEPHERD_BASE_URL`` / ``SHEPHERD_API_STYLE`` / ``FEISHU_BASE_URL`` /
        ``DOUBAO_API_KEY`` / ``SHEPHERD_WORKSPACE``，原有行逐字未变
  R2 —— 重装两次 ⇒ 第二次零新增（两份文件字节不变）

怎么做到「离线实跑」
    造一个**已就位**的最小世界（同 ``tests/test_install_enable_preflight.py`` 的手法）：
    ``--dir`` 指向 tmp 里的 git 检出（自带 ``.venv/bin/python`` 与 ``uv.lock``），
    ``PATH`` 前置假 ``uv`` / ``systemctl`` / ``systemd-analyze`` / ``loginctl``，
    ``HOME`` / ``SHEPHERD_HOME`` / ``--unit-dir`` 全部重定向到 tmp ⇒
    跑的是**生产脚本本体**，外部世界被打桩。

Design: docs/design/configuration.md §7.1
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from shepherd.config_loader import DEFAULT_CONFIG
from shepherd.deploy import env_skeleton as es

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"
PROFILE = "demo"


# ══════════════════════════════════════════════════════════════════════
# 单元层 · 只碰 tmp 上的文件
# ══════════════════════════════════════════════════════════════════════


def _specs(*keys: str, required: tuple[str, ...] = ()) -> list[es.KeySpec]:
    return [es.KeySpec(k, required=(k in required)) for k in keys]


def _write(path: Path, text: str, perm: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, perm)
    return path


def test_empty_file_gets_full_skeleton(tmp_path):
    """U1 · 全新空文件 ⇒ 全部补齐（生效空行）。"""
    f = _write(tmp_path / "shared.env", "")
    added = es.repair(f, _specs("A", "B", required=("A",)))
    assert added == ["A", "B"]
    text = f.read_text()
    assert "A=\n" in text and "B=\n" in text
    # 补的是**生效**行，不是注释占位
    assert "\n# A=" not in text
    assert es.inspect(f) == {"A": "", "B": ""}


def test_comment_only_key_is_comment_and_idempotent(tmp_path):
    """U1b · comment_only 键只写 ``# KEY=``，不写生效空行，且可重复 repair。"""
    f = _write(tmp_path / "shared.env", "")
    specs = [es.KeySpec("SHEPHERD_WORKSPACE", comment="默认工作区", comment_only=True)]
    assert es.repair(f, specs) == ["SHEPHERD_WORKSPACE"]
    text = f.read_text()
    assert "# SHEPHERD_WORKSPACE=\n" in text
    assert "\nSHEPHERD_WORKSPACE=\n" not in text
    assert "SHEPHERD_WORKSPACE" not in es.inspect(f)
    before = f.read_bytes()
    assert es.repair(f, specs) == []
    assert f.read_bytes() == before


def test_complete_file_is_byte_identical(tmp_path):
    """U2 · 已完整 ⇒ 0 追加、字节不变（不打开写）。"""
    original = "# 我的注释\nA=1\nB=two\n"
    f = _write(tmp_path / "profile.env", original)
    before = f.read_bytes()
    added = es.repair(f, _specs("A", "B"))
    assert added == []
    assert f.read_bytes() == before


def test_only_missing_keys_are_appended(tmp_path):
    """U3 · 缺 2 个键 ⇒ 只补这 2 个，原有行与值逐字保留。"""
    original = "# 用户注释\nA=1\nC=three\n"
    f = _write(tmp_path / "shared.env", original)
    added = es.repair(f, _specs("A", "B", "C", "D"))
    assert added == ["B", "D"]
    text = f.read_text()
    assert text.startswith(original), "原有内容被改写了"
    assert "B=\n" in text and "D=\n" in text
    # 原有值一个都没被动
    assert es.inspect(f) == {"A": "1", "C": "three", "B": "", "D": ""}


def test_commented_out_key_counts_as_missing(tmp_path):
    """U4 · 注释掉的键 ⇒ 缺失；补生效空行，原注释行不动。"""
    original = "# A=http://old\nexport B=2\n"
    f = _write(tmp_path / "profile.env", original)
    added = es.repair(f, _specs("A", "B"))
    assert added == ["A"]
    text = f.read_text()
    assert text.count("# A=http://old") == 1, "原注释行被改写/删除了"
    assert "\nA=\n" in text, "没补生效空行"
    assert es.inspect(f)["A"] == ""
    assert es.inspect(f)["B"] == "2"


def test_missing_trailing_newline_is_fixed_before_append(tmp_path):
    """U5 · 无结尾换行 ⇒ 先补换行再追加。"""
    f = _write(tmp_path / "shared.env", "A=1")
    added = es.repair(f, _specs("A", "B"))
    assert added == ["B"]
    text = f.read_text()
    assert text.startswith("A=1\n\n"), f"没在末尾先补换行: {text!r}"
    assert "A=1B=" not in text
    assert es.inspect(f) == {"A": "1", "B": ""}


def test_permissions_and_idempotence(tmp_path):
    """U6 · 权限保持 600；连跑两次幂等。"""
    work = tmp_path / "skel"
    f = _write(work / "profile.env", "A=1\n", perm=0o600)
    assert (f.stat().st_mode & 0o777) == 0o600
    es.repair(f, _specs("A", "B"))
    assert (f.stat().st_mode & 0o777) == 0o600, "追加后权限变了"
    after_first = f.read_bytes()
    assert es.repair(f, _specs("A", "B")) == []
    assert f.read_bytes() == after_first, "第二次跑改了文件字节"
    # 也不留临时文件残骸
    assert sorted(p.name for p in work.iterdir()) == ["profile.env"]


def test_sibling_nonempty_value_is_not_shadowed(tmp_path):
    """U7 · 兄弟文件已给非空值 ⇒ 不补空行（空值会覆盖真值）。"""
    shared = _write(tmp_path / "shared.env", "SHEPHERD_BASE_URL=http://real:8000/v1\n")
    prof = _write(tmp_path / "profile.env", "FEISHU_APP_ID=id\n")
    before = prof.read_bytes()
    added = es.repair(prof, _specs("SHEPHERD_BASE_URL", "FEISHU_APP_ID"), sibling=shared)
    assert added == []
    assert prof.read_bytes() == before, "补了空行 ⇒ 会把 shared.env 的真值覆盖掉"
    to_add, covered = es.plan(prof, _specs("SHEPHERD_BASE_URL", "FEISHU_APP_ID"), sibling=shared)
    assert to_add == [] and covered == ["SHEPHERD_BASE_URL"]


def test_report_never_prints_values(tmp_path):
    """U8 · 只打印键名 —— 值一律不上屏。"""
    secret = "sk-LEAK-CANARY-9f3a"
    home = tmp_path / "home"
    _write(
        home / "profiles" / PROFILE / "profile.yaml",
        yaml.safe_dump(
            {
                "profile": {"id": PROFILE, "name": "Demo"},
                "model": {"provider": "deepseek", "default": "m",
                          "api_key_env": "SHEPHERD_API_KEY"},
                "deployment": {"platforms": ["feishu"]},
            },
            allow_unicode=True,
        ),
        0o644,
    )
    _write(home / "profiles" / PROFILE / "profile.env", f"FEISHU_APP_ID={secret}\n")
    _write(home / "shared.env", f"SHEPHERD_API_KEY={secret}\n")
    lines, _missing = es.report(PROFILE, str(home))
    joined = "\n".join(lines)
    assert secret not in joined, "报告里出现了值"
    assert "FEISHU_APP_SECRET" in joined  # 键名要在（用户据此知道缺什么）


# ── 期望键集合：与代码单一真源同源 ─────────────────────────────────────


def _instance(tmp_path: Path, *, feishu: bool = True, model_key: str = "SHEPHERD_API_KEY",
              extra_model: dict | None = None) -> Path:
    home = tmp_path / "home"
    cfg = {
        "profile": {"id": PROFILE, "name": "Demo"},
        "model": {"provider": "deepseek", "default": "m", "api_key_env": model_key},
        "deployment": ({"platforms": ["feishu"],
                        "feishu": {"app_id_env": "FEISHU_APP_ID",
                                   "app_secret_env": "FEISHU_APP_SECRET"}}
                       if feishu else {"platforms": []}),
    }
    cfg["model"].update(extra_model or {})
    _write(home / "profiles" / PROFILE / "profile.yaml",
           yaml.safe_dump(cfg, allow_unicode=True), 0o644)
    return home


def test_shared_expected_keys_come_from_provider_registry(tmp_path):
    """shared.env 的键 = provider 注册表 api_key_env 全集 + SHEPHERD_WORKSPACE。"""
    home = _instance(tmp_path)
    specs = es.expected("shared", profile=PROFILE, shepherd_home=str(home))
    keys = {s.key for s in specs}
    registry = {
        (p or {}).get("api_key_env", "")
        for p in (DEFAULT_CONFIG.get("providers") or {}).values()
    } - {""}
    assert registry <= keys, f"注册表里的键没进骨架: {registry - keys}"
    assert "SHEPHERD_WORKSPACE" in keys
    # 必填 = 本实例**实际用的**那个键（其余 provider 的键是可选）
    required = {s.key for s in specs if s.required}
    assert required == {"SHEPHERD_API_KEY"}


def test_shared_expected_covers_custom_model_key(tmp_path):
    """profile 自定义 api_key_env（注册表里没有）也必须进 shared.env 骨架。"""
    home = _instance(tmp_path, model_key="MY_OWN_LLM_KEY")
    keys = {s.key for s in es.expected("shared", profile=PROFILE, shepherd_home=str(home))}
    assert "MY_OWN_LLM_KEY" in keys


def test_profile_expected_keys_follow_feishu_declaration(tmp_path):
    """profile.env：飞书实例 ⇒ 凭据两键必填；非飞书实例 ⇒ 不补凭据键。"""
    home_feishu = _instance(tmp_path / "a", feishu=True)
    keys = {s.key for s in es.expected("profile", profile=PROFILE, shepherd_home=str(home_feishu))}
    assert {"FEISHU_APP_ID", "FEISHU_APP_SECRET",
            "FEISHU_BASE_URL", "SHEPHERD_BASE_URL", "SHEPHERD_API_STYLE"} == keys

    home_plain = _instance(tmp_path / "b", feishu=False)
    keys = {s.key for s in es.expected("profile", profile=PROFILE, shepherd_home=str(home_plain))}
    assert "FEISHU_APP_ID" not in keys and "FEISHU_APP_SECRET" not in keys
    assert {"SHEPHERD_BASE_URL", "SHEPHERD_API_STYLE", "FEISHU_BASE_URL"} <= keys


def test_model_key_never_goes_into_profile_env(tmp_path):
    """红线：model.api_key_env **不**进 profile.env。

    ``profile.env`` 是后加载的那份 ⇒ 追加空 ``KEY=`` 会把 ``shared.env`` 的真 key 置空
    （实测：``EnvironmentFile`` 后者覆盖前者，``K1=`` 即空串）。
    """
    home = _instance(tmp_path)
    keys = {s.key for s in es.expected("profile", profile=PROFILE, shepherd_home=str(home))}
    assert "SHEPHERD_API_KEY" not in keys


def test_fresh_profile_skeleton_covers_expected_keys(tmp_path):
    """新装骨架（install.sh 里那段 printf）与 ``expected()`` **同一份键集合**。

    静态护栏：骨架少写一个键 ⇒ 新装当场就要靠「补齐块」兜（用户看到两段重复的键）；
    骨架多写一个键 ⇒ 报告里永远多一项。两边必须一致（改一处不改另一处 ⇒ 本用例炸）。
    """
    src = INSTALL_SH.read_text()
    start = src.index("stage_profile() {")
    body = src[start:src.index("\n}\n", start)]
    block = body[body.index("per-profile env skeleton"):]
    block = block[:block.index('} >"$pf"')]
    written = set(re.findall(r"([A-Z][A-Z0-9_]+)=\\n", block))
    assert written, "没从新装骨架里抠出任何键名（判据失去对象）"

    home = _instance(tmp_path, feishu=True)
    keys = {s.key for s in es.expected("profile", profile=PROFILE, shepherd_home=str(home))}
    assert written == keys, (
        f"新装骨架与期望键集合漂移：多 {written - keys} / 少 {keys - written}"
    )


def test_cli_exit_code_is_zero_even_when_required_is_empty(tmp_path):
    """U9 · 必填为空 ⇒ 仍 rc=0（那是 enable 预检的事），且报告里给补法。"""

    home = _instance(tmp_path)
    _write(home / "shared.env", "SHEPHERD_API_KEY=\n")
    _write(home / "profiles" / PROFILE / "profile.env", "FEISHU_APP_ID=\nFEISHU_APP_SECRET=\n")
    proc = subprocess.run(
        [sys.executable, "-m", "shepherd.deploy.env_skeleton", "check",
         "--profile", PROFILE, "--shepherd-home", str(home)],
        capture_output=True, text=True, check=False, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout + proc.stderr
    assert "必填但为空" in out and "补法" in out
    assert "SHEPHERD_API_KEY" in out and "FEISHU_APP_ID" in out


# ══════════════════════════════════════════════════════════════════════
# 安装器场景 · 「已就位」的离线世界 + 实跑 install.sh
# ══════════════════════════════════════════════════════════════════════


def _shim(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _world(tmp_path: Path) -> dict:
    """造一个「已安装过一次」的世界（老骨架 + 已可运行的最小检出）。"""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    shepherd_home = home / ".shepherd"
    profile_dir = shepherd_home / "profiles" / PROFILE
    repo = tmp_path / "repo"
    unit_dir = tmp_path / "units"

    _write(repo / "src" / "shepherd" / "gateway" / "run_feishu.py", "# stub\n", 0o644)
    _write(repo / "scripts" / "startup_notify.py", "# stub\n", 0o644)
    _write(repo / "uv.lock", "", 0o644)
    _write(repo / "pyproject.toml",
           '[project]\nname = "shepherd"\nversion = "0.0.0"\n', 0o644)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-qm", "init"],
        check=True,
    )
    # 落点解释器 = 本用例的解释器（真能 import shepherd ⇒ 检查走的真模块）
    _shim(repo / ".venv" / "bin" / "python", f'exec "{sys.executable}" "$@"')
    _shim(repo / ".venv" / "bin" / "shepherd", f'exec "{sys.executable}" -m shepherd.cli "$@"')

    cfg = {
        "profile": {"id": PROFILE, "name": "Demo"},
        "model": {"provider": "deepseek", "default": "test-model",
                  "api_key_env": "SHEPHERD_API_KEY"},
        "deployment": {
            "gateway_mode": "standalone",
            "platforms": ["feishu"],
            "feishu": {"app_id_env": "FEISHU_APP_ID", "app_secret_env": "FEISHU_APP_SECRET"},
        },
    }
    _write(profile_dir / "profile.yaml", yaml.safe_dump(cfg, allow_unicode=True), 0o644)
    # 老骨架：只有两个飞书键（缺 FEISHU_BASE_URL / SHEPHERD_BASE_URL / SHEPHERD_API_STYLE）
    _write(profile_dir / "profile.env", "FEISHU_APP_ID=cli_real_id\nFEISHU_APP_SECRET=s3cr3t\n")
    # 老骨架：只有模型 key（缺 DOUBAO_API_KEY / SHEPHERD_WORKSPACE）
    _write(shepherd_home / "shared.env", "SHEPHERD_API_KEY=sk-real\n")

    bin_dir = tmp_path / "bin"
    log = tmp_path / "systemctl.log"
    _shim(bin_dir / "uv", 'if [ "$1" = "--version" ]; then echo "uv 0.0.0"; fi\nexit 0')
    _shim(bin_dir / "systemctl", f'printf "%s\\n" "$*" >> "{log}"\nexit 0')
    _shim(bin_dir / "systemd-analyze", "exit 0")
    _shim(bin_dir / "loginctl", "exit 0")

    env = {k: v for k, v in os.environ.items()
           if not k.startswith("SHEPHERD_") and k != "PYTHONPATH"}
    env.update({
        "HOME": str(home),
        "SHEPHERD_HOME": str(shepherd_home),
        "SHEPHERD_INSTALL_VERBOSE": "1",
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        # 让安装器里的 VENV_PY 导入**本检出**的 shepherd，而不是宿主已安装版本：
        # 否则测试跑的是旧代码，PR 的改动在这里看不见。
        "PYTHONPATH": str(REPO_ROOT / "src"),
    })
    return {
        "home": home,
        "shepherd_home": shepherd_home,
        "profile_env": profile_dir / "profile.env",
        "shared_env": shepherd_home / "shared.env",
        "repo": repo,
        "unit_dir": unit_dir,
        "env": env,
    }


def _run(world: dict) -> subprocess.CompletedProcess:
    """在隔离世界里真跑安装器（离线；无控制终端）。"""
    if shutil.which("setsid") is None:
        pytest.skip("需要 setsid 造「无控制终端」的环境")
    inner = (
        f"bash {shlex.quote(str(INSTALL_SH))} --profile {PROFILE} --model test-model "
        f"--dir {shlex.quote(str(world['repo']))} "
        f"--unit-dir {shlex.quote(str(world['unit_dir']))} --allow-foreign-home"
    )
    return subprocess.run(
        ["setsid", "-w", "bash", "-c", inner],
        capture_output=True, text=True, check=False,
        stdin=subprocess.DEVNULL, env=world["env"], timeout=600,
    )


def test_reinstall_tops_up_old_bones_without_touching_values(tmp_path):
    """R1 · 老骨架重装 ⇒ 补上新增键，原有行/值逐字未变。"""
    world = _world(tmp_path)
    old_profile = world["profile_env"].read_text()
    old_shared = world["shared_env"].read_text()

    proc = _run(world)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-4000:]

    profile_text = world["profile_env"].read_text()
    shared_text = world["shared_env"].read_text()

    # 原有行逐字保留（前缀未变 ⇒ 没有重排/去重/改写）
    assert profile_text.startswith(old_profile), profile_text
    assert shared_text.startswith(old_shared), shared_text

    # 新增键补进来了（生效空行）
    for key in ("FEISHU_BASE_URL", "SHEPHERD_BASE_URL", "SHEPHERD_API_STYLE"):
        assert f"\n{key}=\n" in profile_text, f"{key} 没补进 profile.env"
    for key in ("DOUBAO_API_KEY",):
        assert f"\n{key}=\n" in shared_text, f"{key} 没补进 shared.env"
    assert "# SHEPHERD_WORKSPACE=\n" in shared_text, "SHEPHERD_WORKSPACE 占位没补进 shared.env"

    # 已有的值没被碰（真 key 不许被空值覆盖）
    values = es.inspect(world["profile_env"])
    assert values["FEISHU_APP_ID"] == "cli_real_id"
    assert values["FEISHU_APP_SECRET"] == "s3cr3t"
    assert es.inspect(world["shared_env"])["SHEPHERD_API_KEY"] == "sk-real"

    # 补齐块要有「原有内容未改动」这句话（用户看得懂为什么多了一段）
    assert "安装器补齐" in profile_text and "原有内容未改动" in profile_text
    # 权限仍是 600
    assert (world["profile_env"].stat().st_mode & 0o777) == 0o600
    assert (world["shared_env"].stat().st_mode & 0o777) == 0o600


def test_fresh_install_creates_complete_skeleton_with_no_topup_block(tmp_path):
    """R3 · **全新**装（两份 env 都不存在）⇒ 骨架自足，补齐块 0 项。

    判据：新装不该既写骨架、又立刻追加一段「安装器补齐」的重复键。
    """
    world = _world(tmp_path)
    shutil.rmtree(world["profile_env"].parent)
    world["shared_env"].unlink()

    proc = _run(world)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-4000:]

    profile_text = world["profile_env"].read_text()
    shared_text = world["shared_env"].read_text()
    assert "安装器补齐" not in profile_text, "新装就追加了补齐块（骨架与期望键集合漂移）"
    assert "安装器补齐" not in shared_text, "新装就追加了补齐块（骨架与期望键集合漂移）"
    assert "补 0 项" in out, out[-4000:]
    for key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_BASE_URL",
                "SHEPHERD_BASE_URL", "SHEPHERD_API_STYLE"):
        assert f"\n{key}=\n" in profile_text, f"{key} 没进新装骨架"
    for key in ("SHEPHERD_API_KEY",):
        assert f"\n{key}=\n" in shared_text, f"{key} 没进新装骨架"
    assert "# SHEPHERD_WORKSPACE=\n" in shared_text, "SHEPHERD_WORKSPACE 占位没进新装骨架"


def test_fresh_install_creates_data_dir_with_700(tmp_path):
    """R4 · 全新装 ⇒ `<SHEPHERD_HOME>/data` 存在且 **700**（真实安装器，离线世界实跑）。

    为什么是安装器的责任：审批库 / 流程库共用 `<SHEPHERD_HOME>/data/flow.db`，网关
    **首次启动**就要建库，而 SQLite **不会**创建父目录 ⇒ 目录缺失时启动即
    `unable to open database file`（systemd `Restart=always` 反复重启）。
    权限 700：里面是 flow.db / memory.db / runtime.db（会话来痕与审计）。
    """
    world = _world(tmp_path)
    data_dir = world["shepherd_home"] / "data"
    assert not data_dir.exists(), "前置：全新实例不该已有 data/"

    proc = _run(world)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-4000:]

    assert data_dir.is_dir(), f"安装器没建数据目录: {data_dir}"
    assert os.stat(data_dir).st_mode & 0o777 == 0o700, oct(os.stat(data_dir).st_mode & 0o777)
    # 重装幂等：目录已在也不再报错、权限不变
    again = _run(world)
    assert again.returncode == 0, (again.stdout + again.stderr)[-4000:]
    assert os.stat(data_dir).st_mode & 0o777 == 0o700


def test_reinstall_twice_adds_nothing_the_second_time(tmp_path):
    """R2 · 重装两次 ⇒ 第二次零新增（两份文件字节不变）。"""
    world = _world(tmp_path)
    first = _run(world)
    assert first.returncode == 0, (first.stdout + first.stderr)[-4000:]
    after_first = {
        "profile": world["profile_env"].read_bytes(),
        "shared": world["shared_env"].read_bytes(),
    }

    second = _run(world)
    out = second.stdout + second.stderr
    assert second.returncode == 0, out[-4000:]
    assert world["profile_env"].read_bytes() == after_first["profile"], "第二次重装改了 profile.env"
    assert world["shared_env"].read_bytes() == after_first["shared"], "第二次重装改了 shared.env"
    # 结论行要能看出「补 0 项」
    assert "补 0 项" in out, out[-4000:]
