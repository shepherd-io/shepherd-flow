"""零参数安装范式 · Zero-parameter installer acceptance.

对齐 ``docs/design/configuration.md`` §7.1 与「零参数安装范式」的四条判据：

  D5 —— 零参数 + 有终端 ⇒ 走**三问向导**，全部回车即用默认值。三问**分两处问**：
        「安装目录」在九阶段**之前**（它是 repository 阶段的输入）；「身份」「模型」
        在 `config` 之后、`profile` 之前（那一刻框架才装好：候选模型要向落点 venv 问）
  D6 —— 交互**读 fd 3**（默认接 ``/dev/tty``），**绝不读 stdin**（``curl … | bash`` 时
        stdin 就是脚本本身）；无 ``/dev/tty``（CI / 容器）⇒ 非交互降级：跳过向导、
        **不失败、不挂起**。这条做成**可测试的缝**：``3< answers.txt`` 即可驱动整条向导
        （不依赖 pty）；两处提问共用同一条缝，读取顺序 = 安装目录 → 身份 → 模型
  D7 —— 向导只把参数问出来，产出喂给**同一条九阶段流程**（等价于显式
        ``--admin --model … --dir …``）；非交互且缺 ``--profile`` / ``--model`` ⇒
        **exit 2**（不造假默认），且在**任何落盘之前**收口
  D8 —— 向导**不收集凭据值**（脚本只写键名，值由人在目标机注入）
  D9 —— ``--dir`` 默认 ``$HOME/.shepherd/shepherd-flow``（显式给的一律尊重）
  D10 —— 凭据为空 ⇒ 单元照落盘但**不 enable**；填上值 ⇒ enable；``--no-enable`` 仍可覆盖

分层设计（为什么不是全跑端到端）
    默认（无外部依赖）跑 **dry-run**：真跑安装器、真读 fd 3、真解析默认值，只是不建
    venv / 不装依赖 ⇒ 任意 CI 上都能稳定判读「向导把参数解析成了什么」。

    🔴 「身份 / 模型」两问**后置到 venv 之后**（config 之后、profile 之前）⇒ 旧前提
    「建不建 venv 都不影响判读」对这两问不再成立：真实运行里那一刻候选模型是**向落点
    venv** 问出来的。替代就是本文件的 **dry-run 缝** —— dry-run 下前五段只印计划、不建
    venv，两问仍被真问到、真解析（读取顺序 = 安装目录 → 身份 → 模型），于是「问答内容」
    与「问答位置」都仍能在任意 CI 上判读；真实运行那一刻的行为由 ``SHEPHERD_INSTALL_E2E=1``
    下的落盘级用例覆盖。位置本身另有专门用例钉住（前五段 → 两问 → profile，见下）。

    落盘级（真建身份、真落 unit）需要 uv/网络 ⇒ 挂在 ``SHEPHERD_INSTALL_E2E=1`` 下 ——
    它才是「向导产出 == 显式参数产出」与「凭据门」的落盘级断言。

    端到端用例一律用**假 systemctl**（临时目录里的脚本）接管 ``systemctl``：既不碰真机
    用户级 systemd，判据又落在**调用记录**上（不靠自述）。集成环境仍全部重定向到 tmp
    （隔离 HOME / SHEPHERD_HOME / --dir / --unit-dir）。

全部用例跑在 tmp 上：不碰 ``$SHEPHERD_HOME``，不碰 ``~/.config/systemd/user``，不起服务。

Design: docs/design/configuration.md
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from shepherd.security import roles

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"
VENV_DIR = REPO_ROOT / ".venv"

#: 框架默认身份（单一真源在 Python 侧）
FRAMEWORK_DEFAULT_PROFILE = roles.DEFAULT_PROFILE_ID

#: 端到端要建 venv / 装依赖（uv 或网络）⇒ 默认不跑
E2E = bool(os.environ.get("SHEPHERD_INSTALL_E2E"))
e2e_only = pytest.mark.skipif(
    not E2E, reason="落盘级用例要建 venv / 装依赖（uv 或网络）⇒ 设 SHEPHERD_INSTALL_E2E=1 才跑"
)
def _uv_cache_dir() -> str:
    """复用本机 uv 缓存（隔离 HOME 不等于每次都全网下载依赖）。"""
    return os.environ.get("UV_CACHE_DIR") or str(
        Path(os.path.expanduser("~")) / ".cache" / "uv"
    )


def _base_env(home: Path, extra: dict | None = None) -> dict:
    env = {
        **os.environ,
        "HOME": str(home),
        "SHEPHERD_HOME": str(home / ".shepherd"),
        "SHEPHERD_INSTALL_VERBOSE": "1",
        "UV_CACHE_DIR": _uv_cache_dir(),
    }
    env.update(extra or {})
    return env


def _run(
    tmp_path: Path,
    *args: str,
    answers: Path | None = None,
    pipe_script: bool = False,
    no_tty: bool = True,
    extra_env: dict | None = None,
    home: Path | None = None,
    timeout: int = 180,
) -> tuple[subprocess.CompletedProcess, Path]:
    """在**隔离 HOME** 里真跑安装器；``answers`` 经 **fd 3** 注入（D6）。

    ``pipe_script`` = 把脚本从 **stdin** 喂进去（``curl … | bash`` 的等价形态）——
    用来证明向导拿到的答案是 fd 3 而不是 stdin。

    ``no_tty`` 默认 **True**（``setsid``）：本文件的判据是「有可读输入 ⇒ 进向导 / 无 ⇒
    非交互降级」，而不是「有控制终端」（那条只有真实终端能满足，且无法在 CI 复现）。
    默认摘掉控制终端还有一个好处：人类在自己的终端里跑 pytest 时，用例不会被向导拦住。

    返回 ``(proc, home)``；``home`` 用于判「零落盘」。
    """
    home = home or (tmp_path / "home")
    home.mkdir(parents=True, exist_ok=True)

    if no_tty and shutil.which("setsid") is None:
        pytest.skip("需要 setsid 造「无控制终端」的环境")

    if pipe_script:
        inner = "bash -s -- " + " ".join(shlex.quote(a) for a in args)
    else:
        inner = f"bash {shlex.quote(str(INSTALL_SH))} " + " ".join(shlex.quote(a) for a in args)
    if answers is not None:
        inner += f" 3<{shlex.quote(str(answers))}"
    if no_tty:
        inner = "setsid -w " + inner

    kwargs: dict = {}
    if pipe_script:
        kwargs["input"] = INSTALL_SH.read_text()        # stdin = 脚本本身（curl | bash 形态）
    else:
        kwargs["stdin"] = subprocess.DEVNULL
    proc = subprocess.run(
        ["bash", "-c", inner],
        capture_output=True,
        **kwargs,
        text=True,
        check=False,
        env=_base_env(home, extra_env),
        timeout=timeout,
        cwd=str(tmp_path),
    )
    return proc, home


def _write_answers(root: Path, *lines: str, name: str = "answers.txt") -> Path:
    """答案文件：一行一答（空行 = 回车 ⇒ 用默认值）。

    读取顺序 = 向导的**提问顺序**：① 安装目录（九阶段之前）② 身份（config 之后）
    ③ 模型（config 之后）；随后（若有）才是收尾的牧笛一问。
    """
    path = root / name
    path.write_text("".join(f"{line}\n" for line in lines))
    return path


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _unit_files(units_dir: Path) -> list[Path]:
    return sorted(units_dir.glob("*.service")) if units_dir.is_dir() else []


def _role_lines(profile_yaml: Path) -> list[str]:
    return [ln for ln in profile_yaml.read_text().splitlines() if ln.startswith("role:")]


# ══════════════════════════════════════════════════════════════════════
# D5 · 零参数 + 可读输入 ⇒ 三问向导（全部有默认，回车即用）
# ══════════════════════════════════════════════════════════════════════


def test_wizard_defaults_to_admin_and_takes_answers_from_fd3(tmp_path):
    """零参数 + fd 3：首答回车 = 默认落点，次答回车 = 管理员，模型取自答案。

    答案按**提问顺序**给行（安装目录 → 身份 → 模型）：早期那一问只报安装目录，
    晚期两问只报身份 / 模型。
    """
    answers = _write_answers(tmp_path, "", "", "test-model")
    proc, home = _run(tmp_path, "--dry-run", answers=answers, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    # 早期那一问 = 安装目录（D9 默认落点）
    assert "🧭 向导结果（安装目录）" in proc.stdout
    assert f"安装目录={home}/.shepherd/shepherd-flow" in proc.stdout
    # 晚期两问 = 身份（框架默认身份，管理员）+ 模型（答案里的那个）
    assert "🧭 向导结果（身份 / 模型）" in proc.stdout
    assert "身份=platform-admin（muyangren / 牧羊人）" in proc.stdout
    assert "模型=test-model" in proc.stdout
    # 解析到的身份真的喂到了建身份那一段（dry-run 的阶段 6 行里看得到 profile id）
    assert f"建身份 {FRAMEWORK_DEFAULT_PROFILE}" in proc.stdout

    # 提示语走 stderr（stdout 保持机器可读），且**不问凭据值**（D8）
    assert "身份 1/2" in proc.stderr
    assert "SHEPHERD_API_KEY" not in proc.stdout + proc.stderr
    assert "APP_SECRET" not in proc.stdout + proc.stderr

    # dry-run 零落盘
    assert not (home / ".shepherd").exists()
    assert not (tmp_path / "repo").exists()


def test_wizard_standard_instance_asks_id_and_name(tmp_path):
    """选「2) 普通实例」⇒ 再问 id 与显示名（显示名回车 = id）。"""
    answers = _write_answers(tmp_path, "", "2", "demo", "", "my-model")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "身份=demo" in proc.stdout
    assert "模型=my-model" in proc.stdout
    assert "platform-admin" not in proc.stdout     # 非管理员 ⇒ 不声明角色
    assert "建身份 demo" in proc.stdout


def test_wizard_rejects_invalid_instance_id(tmp_path):
    """id 非法 ⇒ 用法错误 exit 2，且零落盘（不猜、不落半个身份）。"""
    answers = _write_answers(tmp_path, "", "2", "Demo_1")
    proc, home = _run(tmp_path, "--dry-run", answers=answers, timeout=60)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "实例 id 非法" in proc.stderr
    assert not (home / ".shepherd").exists()


def test_wizard_requires_a_model_when_framework_declares_none(tmp_path):
    """模型为空且框架未声明候选 ⇒ exit 2（**不造假默认**）。"""
    answers = _write_answers(tmp_path, "", "1", "")
    proc, home = _run(tmp_path, "--dry-run", answers=answers, timeout=60)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "模型名不能为空" in proc.stderr
    assert not (home / ".shepherd").exists()


def test_model_candidates_come_from_framework_config(tmp_path):
    """候选**只从框架侧问**：实例配置声明的候选被列出，默认项回车即用。

    这条同时钉住「bash 里不写死模型名」：候选出现在**配置文件**（框架侧合并层）里，
    安装器只是把它们问出来 —— 于是给安装落点放一个真解释器（venv 目录软链），
    再声明 ``providers.<x>.models`` 与 ``model.default``。
    """
    if not (VENV_DIR / "bin" / "python").exists():
        pytest.skip("需要本仓 venv 提供框架解释器（本机未建）")

    home = tmp_path / "home"
    install_dir = home / ".shepherd" / "shepherd-flow"
    install_dir.mkdir(parents=True)
    os.symlink(VENV_DIR, install_dir / ".venv", target_is_directory=True)
    (home / ".shepherd").mkdir(parents=True, exist_ok=True)
    (home / ".shepherd" / "shared.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {"vendor-x": {"type": "anthropic", "models": ["model-alpha"]}},
                "model": {"default": "model-beta"},
            }
        )
    )

    answers = _write_answers(tmp_path, "", "", "")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # 候选来自框架配置；默认项（model-beta）回车即用
    assert "model-alpha" in proc.stderr
    assert "模型=model-beta" in proc.stdout


# ══════════════════════════════════════════════════════════════════════
# D5′ · 两问的位置：安装目录在九阶段之前；身份 / 模型在 config 之后、profile 之前
# ══════════════════════════════════════════════════════════════════════


def test_install_dir_is_asked_before_the_first_stage(tmp_path):
    """最早一问 = 安装目录（先于 ``1/9 prerequisites``）—— `INSTALL_DIR` 是它的输入。"""
    answers = _write_answers(tmp_path, "", "", "test-model")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=60)
    out, err = proc.stdout, proc.stderr
    assert proc.returncode == 0, out + err
    assert out.index("🧭 向导结果（安装目录）") < out.index("▶ 1/9 prerequisites")
    # 提示顺序 = fd 3 的读取顺序（安装目录先读，身份后读）
    assert err.index("安装目录 [") < err.index("身份 1/2")


def test_two_questions_come_after_config_and_before_profile(tmp_path):
    """两问（身份 / 模型）的位置：``5/9 config`` 之后、``6/9 profile`` 之前；前五段不受影响。"""
    answers = _write_answers(tmp_path, "", "", "test-model")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=60)
    out = proc.stdout
    assert proc.returncode == 0, out + proc.stderr
    idx_cfg = out.index("▶ 5/9 config")
    idx_ask = out.index("🧭 向导结果（身份 / 模型）")
    idx_prof = out.index("▶ 6/9 profile")
    assert idx_cfg < idx_ask < idx_prof, out
    # 前五段照旧、按原顺序跑完（搬的是两问的位置，不是阶段）
    for i, name in enumerate(
        ("prerequisites", "repository", "venv", "python-deps", "config"), 1
    ):
        assert f"▶ {i}/9 {name}" in out, out


def test_result_lines_report_only_what_was_asked(tmp_path):
    """结果行拆两处：早期只报安装目录、晚期只报身份 / 模型（不出现「只问两个却报三个」）。"""
    answers = _write_answers(tmp_path, "", "", "test-model")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=60)
    out = proc.stdout
    assert proc.returncode == 0, out + proc.stderr
    early = [ln for ln in out.splitlines() if "向导结果（安装目录）" in ln]
    late = [ln for ln in out.splitlines() if "向导结果（身份 / 模型）" in ln]
    assert len(early) == 1 and len(late) == 1, out
    assert "身份=" not in early[0] and "模型=" not in early[0], early
    assert "安装目录=" not in late[0], late


def test_non_interactive_usage_error_lands_before_any_stage(tmp_path):
    """无 fd 3、无终端 ⇒ 非交互降级：**任何落盘之前**收口（不先白跑前五段才报用法错）。"""
    proc, home = _run(tmp_path, no_tty=True, timeout=60)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 2, out
    assert "未指定 --profile" in proc.stderr
    assert "▶ 1/9 prerequisites" not in out, "用法错误不该先跑阶段再报"
    assert not (home / ".shepherd").exists()


# ══════════════════════════════════════════════════════════════════════
# D6 · 读 fd 3、不读 stdin；无终端 ⇒ 非交互降级（不失败、不挂起）
# ══════════════════════════════════════════════════════════════════════


def test_wizard_reads_fd3_not_stdin(tmp_path):
    """``cat install.sh | bash`` + ``3< answers`` ⇒ 向导仍拿到答案（读的是 fd 3）。"""
    answers = _write_answers(tmp_path, "", "", "pipe-model")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, pipe_script=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "模型=pipe-model" in proc.stdout


def test_no_terminal_zero_param_exits_2_without_hanging(tmp_path):
    """无终端（setsid）+ 零参数 ⇒ 跳过向导、**不挂起**，按 D2 exit 2。"""
    proc, home = _run(tmp_path, no_tty=True, timeout=60)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "未指定 --profile" in proc.stderr
    assert not (home / ".shepherd").exists()


def test_no_terminal_without_model_is_usage_error(tmp_path):
    """无终端 + 有身份但缺 --model ⇒ exit 2（与「用法错 = 2」口径一致）。"""
    proc, home = _run(tmp_path, "--admin", "--no-enable", no_tty=True, timeout=60)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "未指定 --model" in proc.stderr
    assert not (home / ".shepherd").exists()


def test_explicit_identity_never_triggers_the_wizard(tmp_path):
    """显式给了身份 ⇒ 不进向导（不把每次调用都变成问答）。"""
    proc, _ = _run(
        tmp_path, "--admin", "--model", "test-model", "--dry-run",
        "--dir", str(tmp_path / "repo"), timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "🧭" not in proc.stdout + proc.stderr


# ══════════════════════════════════════════════════════════════════════
# D9 · --dir 默认收口（显式给的一律尊重）
# ══════════════════════════════════════════════════════════════════════


def test_dir_defaults_under_shepherd_home(tmp_path):
    """不传 --dir ⇒ 落在 ``$HOME/.shepherd/shepherd-flow``。"""
    proc, home = _run(
        tmp_path, "--profile", "demo", "--model", "test-model", "--dry-run", timeout=60
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"dir={home}/.shepherd/shepherd-flow" in proc.stdout


def test_explicit_dir_is_respected(tmp_path):
    """传了 --dir 就尊重它（默认收口不夺权）。"""
    target = tmp_path / "elsewhere" / "repo"
    proc, _ = _run(
        tmp_path, "--profile", "demo", "--model", "test-model",
        "--dir", str(target), "--dry-run", timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"dir={target}" in proc.stdout


# ══════════════════════════════════════════════════════════════════════
# 落盘级（E2E）· 需 uv/网络 ⇒ SHEPHERD_INSTALL_E2E=1
# ══════════════════════════════════════════════════════════════════════


def _fake_systemctl(root: Path) -> tuple[Path, Path]:
    """假 systemctl：把调用记进日志并成功返回（不碰真机用户级 systemd）。

    返回 ``(bin_dir, log_path)`` —— PATH 前置 ``bin_dir``，判据落在 ``log_path``。
    """
    bin_dir = root / "fakebin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log = root / "systemctl.log"
    script = bin_dir / "systemctl"
    script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {shlex.quote(str(log))}\nexit 0\n')
    script.chmod(0o755)
    return bin_dir, log


def _enable_calls(log: Path) -> list[str]:
    if not log.exists():
        return []
    return [ln for ln in log.read_text().splitlines() if "enable" in ln]


@e2e_only
def test_e2e_wizard_equals_explicit_flags_and_is_idempotent(tmp_path):
    """D7 落盘级：零参数向导产出 == 显式 ``--admin --model … --dir …`` 产出，且幂等。

    两问后置（config 之后）后，真实运行那一刻候选模型是**向落点 venv** 问出来的 ——
    这条正是「真实运行路径」的落盘级证据（dry-run 缝覆盖不到 venv 已就位那一态）。
    """
    model = "test-model"
    root_w, root_e = tmp_path / "wizard", tmp_path / "explicit"
    for root in (root_w, root_e):
        root.mkdir()
    # 答案按**提问顺序**：① 安装目录 ② 身份（空 = 管理员）③ 模型
    answers = _write_answers(tmp_path, str(root_w / "repo"), "", model)

    proc_w, home_w = _run(
        root_w, "--no-enable", "--unit-dir", str(root_w / "units"),
        answers=answers, timeout=900,
    )
    assert proc_w.returncode == 0, proc_w.stdout[-3000:] + proc_w.stderr[-3000:]

    proc_e, home_e = _run(
        root_e, "--admin", "--model", model, "--dir", str(root_e / "repo"),
        "--unit-dir", str(root_e / "units"), "--no-enable", timeout=900,
    )
    assert proc_e.returncode == 0, proc_e.stdout[-3000:] + proc_e.stderr[-3000:]

    # ① 同一 profile 目录名
    dirs_w = sorted(p.name for p in (home_w / ".shepherd" / "profiles").iterdir())
    dirs_e = sorted(p.name for p in (home_e / ".shepherd" / "profiles").iterdir())
    assert dirs_w == dirs_e == [FRAMEWORK_DEFAULT_PROFILE]

    # ② 顶层 `role:` 恰好 1 行，且角色一致
    for home in (home_w, home_e):
        py = home / ".shepherd" / "profiles" / FRAMEWORK_DEFAULT_PROFILE / "profile.yaml"
        lines = _role_lines(py)
        assert len(lines) == 1, lines
        assert lines[0] == "role: platform-admin"

    # ③ 同一单元名 + 同一 sha（路径差异按各自根归一，其余必须逐字相同）
    units_w, units_e = _unit_files(root_w / "units"), _unit_files(root_e / "units")
    assert [u.name for u in units_w] == [u.name for u in units_e] == ["shepherd-listener.service"]

    def _norm(text: str, root: Path) -> str:
        return text.replace(str(root), "@ROOT@")

    text_w = _norm(units_w[0].read_text(), root_w)
    assert _sha(text_w) == _sha(_norm(units_e[0].read_text(), root_e))

    # ④ 幂等：原样重跑 ⇒ sha 不变、role 仍 1 行（不重建 profile、不覆盖 unit）
    proc_w2, _ = _run(root_w, "--no-enable", "--unit-dir", str(root_w / "units"),
                      answers=answers, timeout=900)
    assert proc_w2.returncode == 0, proc_w2.stdout[-3000:] + proc_w2.stderr[-3000:]
    assert _sha(_norm(_unit_files(root_w / "units")[0].read_text(), root_w)) == _sha(text_w)
    py_w = home_w / ".shepherd" / "profiles" / FRAMEWORK_DEFAULT_PROFILE / "profile.yaml"
    assert len(_role_lines(py_w)) == 1


@e2e_only
def test_e2e_dir_default_lands_in_shepherd_home(tmp_path):
    """D9 落盘级：零参数向导 + 目录回车 ⇒ 检出落在 ``$HOME/.shepherd/shepherd-flow``。"""
    answers = _write_answers(tmp_path, "", "", "test-model")
    proc, home = _run(
        tmp_path, "--no-enable", "--unit-dir", str(tmp_path / "units"),
        answers=answers, timeout=900,
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    install_dir = home / ".shepherd" / "shepherd-flow"
    assert (install_dir / ".git").is_dir()
    assert (install_dir / "scripts" / "install.sh").is_file()
    assert _unit_files(tmp_path / "units"), "unit 未落盘"


@e2e_only
def test_e2e_empty_credentials_skip_enable(tmp_path):
    """D10：``shared.env`` 键值为空 ⇒ 单元落盘但**不 enable** + 打印下一步。"""
    bin_dir, log = _fake_systemctl(tmp_path)
    answers = _write_answers(tmp_path, str(tmp_path / "repo"), "", "test-model")
    proc, home = _run(
        tmp_path, "--unit-dir", str(tmp_path / "units"), answers=answers, timeout=900,
        extra_env={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    assert _unit_files(tmp_path / "units"), "unit 应照落盘"
    assert "不 enable" in proc.stdout
    assert _enable_calls(log) == []
    # 键名从 profile 配置取（框架单一真源），且明文提示启用命令
    assert "SHEPHERD_API_KEY" in proc.stdout
    assert "systemctl --user enable --now shepherd-listener.service" in proc.stdout
    # 骨架只写**键名**、无值（凭据门判的正是「值为空」）
    key_lines = [
        ln for ln in (home / ".shepherd" / "shared.env").read_text().splitlines()
        if ln.startswith("SHEPHERD_API_KEY=")
    ]
    assert key_lines == ["SHEPHERD_API_KEY="], key_lines


@e2e_only
def test_e2e_filled_credentials_enable_the_unit(tmp_path):
    """D10：填上值 ⇒ 照常 enable（先「不 enable」，填值后 enable 一次）。"""
    bin_dir, log = _fake_systemctl(tmp_path)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}"}
    answers = _write_answers(tmp_path, str(tmp_path / "repo"), "", "test-model")
    proc1, home = _run(tmp_path, "--unit-dir", str(tmp_path / "units"), answers=answers,
                       timeout=900, extra_env=env)
    assert proc1.returncode == 0, proc1.stdout[-3000:] + proc1.stderr[-3000:]
    assert _enable_calls(log) == []

    shared_env = home / ".shepherd" / "shared.env"
    shared_env.write_text(
        re.sub(r"(?m)^SHEPHERD_API_KEY=.*$", "SHEPHERD_API_KEY=test-value", shared_env.read_text())
    )

    proc2, _ = _run(tmp_path, "--unit-dir", str(tmp_path / "units"), answers=answers,
                    timeout=900, extra_env=env)
    assert proc2.returncode == 0, proc2.stdout[-3000:] + proc2.stderr[-3000:]
    assert "不 enable" not in proc2.stdout
    # 收尾（install 与 finalize）两处都会 enable ⇒ 断言「确实 enable 了、且只 enable 这个单元」
    calls = _enable_calls(log)
    assert calls, "值已填 ⇒ 应 enable"
    assert set(calls) == {"--user enable --now shepherd-listener.service"}


@e2e_only
def test_e2e_no_enable_flag_still_wins(tmp_path):
    """D10 覆盖开关：值已填，显式 ``--no-enable`` 仍不 enable。"""
    bin_dir, log = _fake_systemctl(tmp_path)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}"}
    answers = _write_answers(tmp_path, str(tmp_path / "repo"), "", "test-model")
    proc1, home = _run(tmp_path, "--unit-dir", str(tmp_path / "units"), answers=answers,
                       timeout=900, extra_env=env)
    assert proc1.returncode == 0, proc1.stdout[-3000:] + proc1.stderr[-3000:]
    shared_env = home / ".shepherd" / "shared.env"
    shared_env.write_text(
        re.sub(r"(?m)^SHEPHERD_API_KEY=.*$", "SHEPHERD_API_KEY=test-value", shared_env.read_text())
    )

    proc2, _ = _run(tmp_path, "--no-enable", "--unit-dir", str(tmp_path / "units"),
                    answers=answers, timeout=900, extra_env=env)
    assert proc2.returncode == 0, proc2.stdout[-3000:] + proc2.stderr[-3000:]
    assert "--no-enable" in proc2.stdout
    assert _enable_calls(log) == []
