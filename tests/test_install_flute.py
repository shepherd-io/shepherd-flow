"""可选组件（牧笛 · A2A 消息总线）在安装器上的验收。

对齐 ``docs/design/configuration.md`` §7.3（平台登记：按需、运行期、可降级）与 §7.6（doctor）：

  F1 —— 九阶段跑完（收尾）之后问一句「是否安装牧笛？」，**默认 N**（明确同意才装）；
        走**同一条 fd 3 通道**（``3< answers.txt``）—— 与零参数向导**同一道缝**，
        不新造输入通道。
  F2 —— 非交互（无 ``/dev/tty``、也没有显式给的 fd 3）⇒ **不提问、不阻塞、不失败**：
        打印一行含安装命令的指引后继续；退出码与不问时**相同**。
  F3 —— 答「是」⇒ **委派**：执行**牧笛仓自己的引导件**（``curl -fsSL "$URL" | bash``）。
        框架**不内置**牧笛安装逻辑；URL = 常量默认 + ``SHEPHERD_FLUTE_INSTALL_URL`` 覆盖。
  F4 —— ``--with-flute`` / ``--skip-flute`` 与向导作答**等价**（同一个开关变量，不是两套
        逻辑）；两者同时给 ⇒ 用法错误 ``exit 2``。
  F5 —— **失败隔离**（硬要求）：牧笛装不成**不得**让框架安装失败 —— 委派恒 ``exit 0``，
        并给出**一句可重试的命令**（负样本自证：桩以非零退出，调用方仍 0）。
  F6 —— 默认不启用：新建 Profile 的平台默认**不含**牧笛（要接它必须显式声明），
        免得新用户开箱就看到「牧笛未连接」的噪音。

分层（为什么不是全跑端到端）
    默认跑 **dry-run**：真跑安装器、真读 fd 3、真解析决定，只是不建 venv / 不装依赖
    ⇒ 任意 CI 上都能稳定判读「问了没有 / 答案被解析成了什么」。
    委派与失败隔离用 **URL 打桩**（``file://`` 本地桩）**真跑** —— 无需网络、无需 venv，
    判据落在桩**真被执行**的痕迹上（不靠自述）。
    落盘级（真装一遍再问一句）挂在 ``SHEPHERD_INSTALL_E2E=1`` 下。

全部用例跑在 tmp 上：不碰 ``$SHEPHERD_HOME``、不碰 ``~/.config/systemd/user``、不联网。

Design: docs/design/configuration.md §7.3
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"

#: 端到端要建 venv / 装依赖（uv 或网络）⇒ 默认不跑
E2E = bool(os.environ.get("SHEPHERD_INSTALL_E2E"))
e2e_only = pytest.mark.skipif(
    not E2E, reason="落盘级用例要建 venv / 装依赖（uv 或网络）⇒ 设 SHEPHERD_INSTALL_E2E=1 才跑"
)

#: 常量默认（与 scripts/install.sh 的 FLUTE_INSTALL_URL_DEFAULT 同源；用例里只做「出现了吗」的判读）
DEFAULT_FLUTE_URL = "https://shepherd-flow.io/flute/install.sh"


# ══════════════════════════════════════════════════════════════════════
# 夹具 · helpers
# ══════════════════════════════════════════════════════════════════════


def _base_env(home: Path, extra: dict | None = None) -> dict:
    env = {
        **os.environ,
        "HOME": str(home),
        "SHEPHERD_HOME": str(home / ".shepherd"),
        "SHEPHERD_INSTALL_VERBOSE": "1",
        "SHEPHERD_INSTALL_LANG": "zh",
    }
    # 打桩开关不许从外层环境漏进来（否则用例的形态由运行者的 shell 决定）
    env.pop("SHEPHERD_FLUTE_INSTALL_URL", None)
    env.update(extra or {})
    return env


def _run(
    tmp_path: Path,
    *args: str,
    answers: Path | None = None,
    no_tty: bool = True,
    extra_env: dict | None = None,
    home: Path | None = None,
    timeout: int = 180,
) -> tuple[subprocess.CompletedProcess, Path]:
    """在**隔离 HOME** 里真跑安装器；``answers`` 经 **fd 3** 注入（与向导同一条缝）。

    ``no_tty`` 默认 True（``setsid``）：本文件的判据是「有可读输入 ⇒ 会问 / 无 ⇒ 不问不挂」，
    而不是「有控制终端」——后者只有真终端能满足、CI 无法复现；顺带也让人在自己终端里
    跑 pytest 时不会被向导拦住。
    """
    home = home or (tmp_path / "home")
    home.mkdir(parents=True, exist_ok=True)

    if no_tty and shutil.which("setsid") is None:
        pytest.skip("需要 setsid 造「无控制终端」的环境")

    inner = f"bash {shlex.quote(str(INSTALL_SH))} " + " ".join(shlex.quote(a) for a in args)
    if answers is not None:
        inner += f" 3<{shlex.quote(str(answers))}"
    if no_tty:
        inner = "setsid -w " + inner

    proc = subprocess.run(
        ["bash", "-c", inner],
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        env=_base_env(home, extra_env),
        timeout=timeout,
        cwd=str(tmp_path),
    )
    return proc, home


def _write_answers(
    root: Path, *lines: str, name: str = "answers.txt", suffix_at: int = 1
) -> Path:
    """答案文件：一行一答（空行 = 回车 ⇒ 用默认值）。

    向导提问顺序：安装目录（九阶段之前）→ 本机 handle 后缀（紧跟更新决策）→ 身份 → 模型
    （后三问在 config 之后），随后才是收尾的牧笛一问。

    「本机 handle 后缀」那一答**由本函数补**（默认回车 ⇒ 按主机名派生）：它只落共享配置，
    与各用例想验的身份 / 模型 / 牧笛答案无关 ⇒ 调用方仍按「目录 / 身份 / 模型 / 牧笛」写。
    """
    seq = list(lines)
    seq.insert(suffix_at, "")
    path = root / name
    path.write_text("".join(f"{line}\n" for line in seq))
    return path


def _out(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout + proc.stderr


def _write_stub(path: Path, *, body: str, rc: int) -> Path:
    """本地桩：代替牧笛引导件（``file://`` 交 curl 抓取 ⇒ 判据落在「真被执行」上）。"""
    path.write_text(body + f"\nexit {rc}\n")
    path.chmod(0o755)
    return path


def _stub_url(path: Path) -> str:
    return "file://" + str(path)


# ══════════════════════════════════════════════════════════════════════
# F1 · 装完问一句，默认 N，读的是 fd 3
# ══════════════════════════════════════════════════════════════════════


def test_flute_question_defaults_to_no_when_answer_is_empty(tmp_path):
    """零参数 + fd 3（三问答完即 EOF）：牧笛一问取默认 ⇒ 不装、不委派。"""
    answers = _write_answers(tmp_path, "", "", "test-model")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=60)
    out = _out(proc)
    assert proc.returncode == 0, out
    assert "可选组件 · 牧笛" in out, out
    assert "已跳过" in out
    assert "将委派牧笛引导件" not in out, "默认 N 却走了委派"


def test_flute_answer_yes_from_fd3_delegates(tmp_path):
    """同一份答案文件：第 4 行答 ``y``（明确同意）⇒ 走到委派。"""
    answers = _write_answers(tmp_path, "", "", "test-model", "y")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=60)
    out = _out(proc)
    assert proc.returncode == 0, out
    assert "将委派牧笛引导件" in out, out
    assert DEFAULT_FLUTE_URL in out


def test_flute_question_is_read_from_fd3_only(tmp_path):
    """判据：牧笛一问与向导读**同一条 fd 3** —— stdin 是 ``/dev/null`` 也照答。"""
    answers = _write_answers(tmp_path, "", "", "test-model", "n")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=60)
    out = _out(proc)
    assert proc.returncode == 0, out
    assert "已跳过" in out
    # 非交互分支若被走到，会给指引而不给「已跳过」—— 上面这条已把它排除
    assert "不提问" not in out


# ══════════════════════════════════════════════════════════════════════
# F2 · 非交互：不提问、不阻塞、退出码不变
# ══════════════════════════════════════════════════════════════════════


def test_non_interactive_prints_one_hint_and_does_not_prompt(tmp_path):
    """无 tty、也无 fd 3 ⇒ 只给一行含安装命令的指引；不问（不挂）、退出码不变。"""
    baseline = _write_answers(tmp_path, "y", name="unused.txt")
    proc, home = _run(
        tmp_path, "--dry-run", "--admin", "--model", "test-model", timeout=60
    )
    out = _out(proc)
    assert proc.returncode == 0, out
    assert "可选组件 · 牧笛" in out, out
    # 没有可读输入 ⇒ 不去问：问答提示串不该出现
    assert "是否安装牧笛（A2A 消息总线）？" not in out, out
    # 但**必须**给一行指引（含安装命令）
    assert "非交互" in out and "不提问" in out, out
    assert DEFAULT_FLUTE_URL in out
    # 落盘级判据（零落盘）不在此：dry-run 只印计划
    assert baseline.exists()


def test_explicit_flags_skip_asking_entirely(tmp_path):
    """显式给了身份 ⇒ 不进向导；牧笛一问仍会走非交互分支（不问、不挂）。"""
    proc, _ = _run(
        tmp_path, "--dry-run", "--admin", "--model", "test-model", "--skip-flute", timeout=60
    )
    out = _out(proc)
    assert proc.returncode == 0, out
    assert "已由开关决定（--skip-flute）" in out, out
    assert "已跳过" in out


# ══════════════════════════════════════════════════════════════════════
# F4 · 开关与作答等价；两端同时给 = 用法错误
# ══════════════════════════════════════════════════════════════════════


def test_skip_flute_beats_a_yes_answer(tmp_path):
    """``--skip-flute`` 与答「否」等价：即使 fd 3 里是 ``y`` 也不委派。"""
    answers = _write_answers(tmp_path, "y")
    proc, _ = _run(
        tmp_path, "--dry-run", "--admin", "--model", "test-model", "--skip-flute",
        answers=answers, timeout=60,
    )
    out = _out(proc)
    assert proc.returncode == 0, out
    assert "已由开关决定（--skip-flute）" in out
    assert "将委派牧笛引导件" not in out


def test_with_flute_beats_a_no_answer(tmp_path):
    """``--with-flute`` 与答「是」等价：即使 fd 3 里是 ``n`` 也委派（非交互也能装）。"""
    answers = _write_answers(tmp_path, "n")
    proc, _ = _run(
        tmp_path, "--dry-run", "--admin", "--model", "test-model", "--with-flute",
        answers=answers, timeout=60,
    )
    out = _out(proc)
    assert proc.returncode == 0, out
    assert "已由开关决定（--with-flute）" in out
    assert "将委派牧笛引导件" in out


def test_both_flute_flags_is_usage_error(tmp_path):
    """同一个决定的两端同时给 ⇒ 用法错误 ``exit 2``（不静默取后者）。"""
    proc, home = _run(
        tmp_path, "--with-flute", "--skip-flute", "--dry-run", "--admin", "--model",
        "test-model", timeout=60,
    )
    out = _out(proc)
    assert proc.returncode == 2, out
    assert "--with-flute 与 --skip-flute 互斥" in out
    # 用法错误在任何落盘之前 ⇒ 一个目录都不该产生
    assert not (home / ".shepherd").exists()


# ══════════════════════════════════════════════════════════════════════
# F3 + F5 · 委派真跑（URL 打桩）+ 失败隔离（负样本自证）
# ══════════════════════════════════════════════════════════════════════


def test_delegate_runs_the_stub_and_exits_zero(tmp_path):
    """答「是」⇒ 桩**真被执行**（留下痕迹），调用方 exit 0。"""
    marker = tmp_path / "stub-ran.txt"
    stub = _write_stub(
        tmp_path / "stub-ok.sh",
        body=f"#!/bin/sh\necho '引导件：开始'\nprintf ran > {shlex.quote(str(marker))}\necho '引导件：完成'",
        rc=0,
    )
    proc, home = _run(
        tmp_path, "flute",
        extra_env={"SHEPHERD_FLUTE_INSTALL_URL": _stub_url(stub)},
        home=tmp_path / "home2",
        timeout=120,
    )
    out = _out(proc)
    assert proc.returncode == 0, out
    assert marker.read_text() == "ran", "桩没有被真正执行（委派没落地）"
    assert "牧笛引导件执行完成" in out, out


def test_delegate_failure_is_isolated_and_prints_a_retry_command(tmp_path):
    """**负样本自证**：桩以非零退出 ⇒ 调用方仍 ``exit 0``，且打印可重试命令 + 桩的尾行。"""
    stub = _write_stub(
        tmp_path / "stub-fail.sh",
        body="#!/bin/sh\necho '引导件：第 1 行诊断'\necho '引导件：第 2 行诊断' >&2\necho '引导件：缺依赖' >&2",
        rc=7,
    )
    url = _stub_url(stub)
    proc, _ = _run(
        tmp_path, "flute", extra_env={"SHEPHERD_FLUTE_INSTALL_URL": url}, timeout=120
    )
    out = _out(proc)
    assert proc.returncode == 0, f"牧笛失败不该让调用方非零:\n{out}"
    assert "牧笛未装成（引导件退出码 7）" in out, out
    assert "不影响框架安装" in out
    assert f'curl -fsSL "{url}" | FLUTE_INSTALL_LANG=zh bash' in out, "没有给出可重试的命令"
    assert "引导件：缺依赖" in out, "失败时没带上引导件的诊断尾行"


def test_delegate_dry_run_prints_the_plan_without_executing(tmp_path):
    """``--dry-run`` 只印计划：桩不被执行、URL 覆盖生效（测试/内网打桩的口径）。"""
    marker = tmp_path / "should-not-exist.txt"
    stub = _write_stub(
        tmp_path / "stub-ok.sh",
        body=f"#!/bin/sh\nprintf ran > {shlex.quote(str(marker))}",
        rc=0,
    )
    proc, _ = _run(
        tmp_path, "flute", "--dry-run",
        extra_env={"SHEPHERD_FLUTE_INSTALL_URL": _stub_url(stub)},
        timeout=60,
    )
    out = _out(proc)
    assert proc.returncode == 0, out
    assert not marker.exists(), "dry-run 执行了委派"
    assert "将委派牧笛引导件" in out
    assert _stub_url(stub) in out


# ══════════════════════════════════════════════════════════════════════
# F6 · 默认不启用：新建 Profile 的平台默认不含牧笛
# ══════════════════════════════════════════════════════════════════════


def test_builtin_defaults_do_not_enable_flute():
    """内置默认（= 新建 Profile 继承的那一层）：平台里**没有**牧笛。"""
    from shepherd.config_loader import load_defaults

    assert "flute" not in (load_defaults(None)["deployment"].get("platforms") or [])


def test_created_profile_does_not_enable_flute_by_default(tmp_path):
    """真建一个身份：写出的 ``profile.yaml`` 不含牧笛（接入必须**显式**声明）。"""
    base = tmp_path / "base"
    base.mkdir()
    proc = subprocess.run(
        [
            sys.executable, "-m", "shepherd.cli", "profile", "create", "demo",
            "--name", "Demo", "--model", "test-model", "--base-dir", str(base),
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO_ROOT),
        env={**os.environ, "SHEPHERD_HOME": str(base)},
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    cfg = yaml.safe_load((base / "profiles" / "demo" / "profile.yaml").read_text())
    assert "flute" not in (cfg["deployment"].get("platforms") or []), cfg["deployment"]
    assert "flute" not in cfg["deployment"], "默认配置里不该出现牧笛块"


# ══════════════════════════════════════════════════════════════════════
# 落盘级（E2E）：真装一遍，收尾后仍会问那一句
# ══════════════════════════════════════════════════════════════════════


@e2e_only
def test_e2e_install_asks_about_flute_after_completing(tmp_path):
    """真装一遍（非交互）⇒ 九阶段完成 + 牧笛一问走非交互分支（不提问、只给指引）。"""
    proc, home = _run(
        tmp_path,
        "--admin", "--model", "test-model",
        "--dir", str(tmp_path / "repo"),
        "--unit-dir", str(tmp_path / "units"),
        "--no-enable",
        timeout=1800,
    )
    out = _out(proc)
    assert proc.returncode == 0, out
    assert "安装完成" in out
    idx_install = out.index("安装完成")
    assert out.index("可选组件 · 牧笛") > idx_install, "牧笛一问应当发生在收尾之后"
    assert "非交互" in out and "不提问" in out
    assert (home / ".shepherd" / ".shepherd-bootstrap-complete").exists()
