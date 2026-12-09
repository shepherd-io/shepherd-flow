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
        "SHEPHERD_INSTALL_LANG": "zh",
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


def _write_answers(
    root: Path, *lines: str, name: str = "answers.txt", suffix_at: int = 1
) -> Path:
    """答案文件：一行一答（空行 = 回车 ⇒ 用默认值）。

    读取顺序 = 向导的**提问顺序**：① 安装目录（九阶段之前；给了 ``--dir`` 就不问 ⇒
    ``suffix_at=0``）② 本机 handle 后缀 ③ 身份 ④ 模型（三者都在 config 之后）；
    随后（若有）才是收尾的牧笛一问。

    「本机 handle 后缀」那一答**由本函数补**（默认回车 = 按主机名派生）：它是安装期固定
    的一问，与各用例想验的身份 / 模型答案无关 ⇒ 调用方仍只需按「目录 / 身份 / 模型」写。
    ``suffix_at`` 指定这一答插在第几个下标（默认 1 = 紧跟安装目录）。
    """
    seq = list(lines)
    seq.insert(suffix_at, "")
    path = root / name
    path.write_text("".join(f"{line}\n" for line in seq))
    return path


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _unit_files(units_dir: Path) -> list[Path]:
    return sorted(units_dir.glob("*.service")) if units_dir.is_dir() else []


def _role_lines(profile_yaml: Path) -> list[str]:
    return [ln for ln in profile_yaml.read_text().splitlines() if ln.startswith("role:")]


def _link_framework_venv(home: Path) -> Path:
    """把本仓 venv 软链成**安装落点**的解释器 —— 菜单要真问到框架侧才读得到候选。

    模型一问走框架的名单入口（``model_catalog.py --lines``）：没有可用的解释器就只剩
    「调不到」一态，菜单本身验不了。返回落点目录。
    """
    install_dir = home / ".shepherd" / "shepherd-flow"
    install_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(VENV_DIR, install_dir / ".venv", target_is_directory=True)
    return install_dir


def _stub_install_python(install_dir: Path, script: str) -> Path:
    """在**安装落点**放一个假解释器 —— 模拟框架侧的三种结果（候选 / 说没有 / 调不到）。

    落点的解释器在探测里**优先级最高**（真跑那一刻它也确实该是装好的那个）⇒ 用它就能在
    CI 上稳定造出「框架调不到」与「框架明确说没有」两态。
    """
    bin_dir = install_dir / ".venv" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    py = bin_dir / "python"
    py.write_text(script, encoding="utf-8")
    py.chmod(0o755)
    return py


def _needs_framework_venv() -> None:
    if not (VENV_DIR / "bin" / "python").exists():
        pytest.skip("需要本仓 venv 提供框架解释器（本机未建）")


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
    """候选读得到、但该组**没有任何默认项** ⇒ 空答案 exit 2（**不造假默认**）。

    框架有目录之后，这条的语义按设计改为「目录读到但默认项为空」的场合（框架**说没有**
    候选那一态另有专门用例：``test_framework_saying_no_candidates…``）。
    """
    install_dir = tmp_path / "repo"
    _stub_install_python(
        install_dir,
        "#!/bin/sh\n"
        "printf 'protocol\\t1\\nstatus\\tok\\nempty\\t0\\n'\n"
        "printf 'group\\tid=z\\tlabel=Z\\nmodel\\tgroup=z\\tid=m1\\tis_default=0\\n'\n"
        "exit 0\n",
    )
    answers = _write_answers(tmp_path, "1", "", "", suffix_at=0)
    proc, home = _run(tmp_path, "--dry-run", "--dir", str(install_dir), answers=answers, timeout=60)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "模型名不能为空" in proc.stderr
    assert not (home / ".shepherd").exists()


# ══════════════════════════════════════════════════════════════════════
# D5″ · 模型一问：**两级选项菜单**（先提供商、再模型 · 照 Hermes 的问答约定）
#   ① 「手动输入」是**一行永远在的选项**（不是兜底提示）
#   ② 推荐项排第一、默认项标出**来源**（框架目录 / 你的偏好）
#   ③ 🔴 标记**不污染取值**：落进 `MODEL` 的必须是纯模型名
#   ④ 1–3 行平铺、4 行以上列表（`0) 手动输入` 也算一行）
#   ⑤ 两种输入都收：编号 = 选项；文本 = 自由答案；选「手动输入」⇒ 切自由文本
#   每一级的默认项来自框架侧（`model.default` > 该组 `recommended` > 无）
# ══════════════════════════════════════════════════════════════════════


def test_model_candidates_come_from_framework_config(tmp_path):
    """候选**只从框架侧问**：实例配置声明的候选出现在菜单里（一级认提供商 ⇒ 二级列模型）。

    这条同时钉住「bash 里不写死模型名」：候选出现在**配置文件**（框架侧合并层）里，
    安装器只是把它们问出来 —— 于是给安装落点放一个真解释器（venv 目录软链），
    再声明 ``providers.<x>.models``。
    """
    _needs_framework_venv()
    home = tmp_path / "home"
    (home / ".shepherd").mkdir(parents=True)
    _link_framework_venv(home)
    (home / ".shepherd" / "shared.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {"vendor-x": {"type": "anthropic", "models": ["model-alpha"]}},
                "model": {"default": "model-beta"},
            }
        )
    )

    # 一级打提供商 **id**（不靠编号，免得钉死出厂分组个数）⇒ 二级只剩该组候选
    answers = _write_answers(tmp_path, "", "", "vendor-x", "1")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "vendor-x" in proc.stderr
    assert "vendor-x 下的模型" in proc.stderr
    assert "model-alpha" in proc.stderr
    assert "模型=model-alpha" in proc.stdout


def test_model_menu_asks_provider_then_that_providers_models(tmp_path):
    """两级问：一级 = 提供商（带 label），二级 = 该提供商下的模型；编号选即落盘。"""
    _needs_framework_venv()
    home = tmp_path / "home"
    (home / ".shepherd").mkdir(parents=True)
    _link_framework_venv(home)

    # 读取顺序：① 安装目录 ② 身份 ③ 提供商 ④ 模型
    answers = _write_answers(tmp_path, "", "", "1", "2")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    err = proc.stderr
    # 一级：候选 = 名单里的分组（带 label），「手动输入」永远是最后一行
    assert "提供商" in err
    assert "DeepSeek" in err
    assert "0) 手动输入" in err
    # 二级：标题点明是哪家提供商下的模型（同一份名单分组）
    assert "DeepSeek 下的模型" in err
    assert "deepseek-v4-pro" in err
    # ② 号选项 = 该组第 2 个候选 ⇒ 落盘的必须是**纯模型名**
    assert "模型=deepseek-v4-pro" in proc.stdout


def test_model_menu_enter_takes_defaults_at_both_levels(tmp_path):
    """全回车：一级取默认提供商（无 `model.default` ⇒ 名单首个有推荐项的组），二级取该组推荐。"""
    _needs_framework_venv()
    home = tmp_path / "home"
    (home / ".shepherd").mkdir(parents=True)
    _link_framework_venv(home)

    answers = _write_answers(tmp_path, "", "", "", "")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "（默认 · 框架推荐）" in proc.stderr
    assert "模型=deepseek-flash" in proc.stdout


def test_model_menu_default_prefers_the_instances_own_declaration(tmp_path):
    """默认项优先级：`model.default` > 该组 `recommended`；并标出**这是谁的偏好**。"""
    _needs_framework_venv()
    home = tmp_path / "home"
    (home / ".shepherd").mkdir(parents=True)
    _link_framework_venv(home)
    (home / ".shepherd" / "shared.yaml").write_text(
        yaml.safe_dump(
            {"model": {"provider": "deepseek", "default": "deepseek-chat"}}
        )
    )

    answers = _write_answers(tmp_path, "", "", "", "")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # 来源标注与「自己手输的」区分开：这一项来自**你自己的配置**
    assert "（默认 · 你的偏好）" in proc.stderr
    assert "模型=deepseek-chat" in proc.stdout
    # 默认项换了，但该组候选一个不少（recommended 仍在名单里）
    assert "deepseek-flash" in proc.stderr


def test_model_menu_default_marker_never_reaches_the_recorded_value(tmp_path):
    """🔴 展示归展示、取值归取值：照抄带标记的那一行 ⇒ 落盘的仍是**纯模型名**。"""
    _needs_framework_venv()
    home = tmp_path / "home"
    (home / ".shepherd").mkdir(parents=True)
    _link_framework_venv(home)

    answers = _write_answers(tmp_path, "", "", "1", "deepseek-flash（默认 · 框架推荐）")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = [ln for ln in proc.stdout.splitlines() if "向导结果（身份 / 模型）" in ln]
    assert result, proc.stdout
    assert "模型=deepseek-flash" in result[0]
    assert "（默认" not in result[0], result[0]


def test_model_menu_manual_row_switches_to_free_text(tmp_path):
    """`0)`（一级或二级）⇒ 切成自由文本输入；文本**原样**落盘（私有部署的口子）。"""
    _needs_framework_venv()
    home = tmp_path / "home"
    (home / ".shepherd").mkdir(parents=True)
    _link_framework_venv(home)

    # 一级选 0 ⇒ 直接手输（不再是「另开一问」）
    answers = _write_answers(tmp_path, "", "", "0", "my-self-hosted-model")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "模型名（手动输入）" in proc.stderr
    assert "模型=my-self-hosted-model" in proc.stdout

    # 二级选 0 ⇒ 同样切手输
    answers2 = _write_answers(tmp_path, "", "", "1", "0", "another-model", name="answers2.txt")
    proc2, _ = _run(tmp_path, "--dry-run", answers=answers2, timeout=120)
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr
    assert "模型=another-model" in proc2.stdout


def test_model_menu_text_answer_is_taken_verbatim(tmp_path):
    """打字 = 自由答案：认不出任何提供商 ⇒ 就当模型名（「无该提供商」与手输同一出口）。"""
    _needs_framework_venv()
    home = tmp_path / "home"
    (home / ".shepherd").mkdir(parents=True)
    _link_framework_venv(home)

    answers = _write_answers(tmp_path, "", "", "my-own/llm-1")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "模型=my-own/llm-1" in proc.stdout


def test_menu_layout_adapts_to_the_number_of_rows(tmp_path):
    """按数量自适应：一级 8 行 ⇒ 逐行列表；某组只剩 2 行 ⇒ 平铺一行。"""
    _needs_framework_venv()
    home = tmp_path / "home"
    (home / ".shepherd").mkdir(parents=True)
    _link_framework_venv(home)

    answers = _write_answers(tmp_path, "", "", "2", "1")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    err = proc.stderr
    # 一级 ≥ 4 行 ⇒ 列表：选项各自独占一行（缩进 + 编号）
    assert any(ln.strip().startswith("1) DeepSeek") for ln in err.splitlines())
    # 二级 = 1 候选 + 1 手动 = 2 行 ⇒ 平铺同一行
    flat = [ln for ln in err.splitlines() if "Moonshot / Kimi 下的模型" in ln]
    assert flat, err
    assert "1) kimi-k2" in flat[0] and "0) 手动输入" in flat[0]
    assert "模型=kimi-k2" in proc.stdout


def test_out_of_range_selection_is_a_usage_error(tmp_path):
    """编号越界 ⇒ 用法错误 exit 2 + 零落盘（不静默当模型名）。"""
    _needs_framework_venv()
    home = tmp_path / "home"
    (home / ".shepherd").mkdir(parents=True)
    _link_framework_venv(home)

    answers = _write_answers(tmp_path, "", "", "99")
    proc, home = _run(tmp_path, "--dry-run", answers=answers, timeout=120, home=home)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "只能选 1-" in proc.stderr
    assert not (home / ".shepherd" / "logs").exists()


# ══════════════════════════════════════════════════════════════════════
# 🔴「调不到」≠「没有」—— 三种结果必须可区分，第三种**说明原因**
# ══════════════════════════════════════════════════════════════════════


def test_unreadable_framework_reports_the_reason_and_falls_back_to_hand_typing(tmp_path):
    """框架**调不到**：提示带原因 + 明说这不是「没有候选」，随后退回纯手输。"""
    install_dir = tmp_path / "repo"
    _stub_install_python(
        install_dir,
        "#!/bin/sh\n"
        "printf 'boom: no module named httpx\\n' >&2\n"
        "exit 1\n",
    )
    answers = _write_answers(tmp_path, "1", "hand-typed-model", suffix_at=0)
    proc, _ = _run(
        tmp_path, "--dry-run", "--dir", str(install_dir), answers=answers, timeout=60
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "调不到" in proc.stderr
    assert "boom: no module named httpx" in proc.stderr     # 原因必须带出来（不许静默）
    assert "不是「框架说没有候选」" in proc.stderr          # 与「没有」明确区分
    assert "模型名（框架未声明候选，请手输）" in proc.stderr  # 退回手输，提示语逐字保持
    assert "模型=hand-typed-model" in proc.stdout


def test_framework_saying_no_candidates_is_not_reported_as_unreadable(tmp_path):
    """框架**明确说没有**候选 ⇒ 另一句说明（与「调不到」可区分），同样退回手输。"""
    install_dir = tmp_path / "repo"
    _stub_install_python(
        install_dir,
        "#!/bin/sh\n"
        "printf 'protocol\\t1\\nstatus\\tok\\nempty\\t1\\n'\n"
        "exit 0\n",
    )
    answers = _write_answers(tmp_path, "1", "hand-typed-model", suffix_at=0)
    proc, _ = _run(
        tmp_path, "--dry-run", "--dir", str(install_dir), answers=answers, timeout=60
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "没有候选" in proc.stderr
    # 「调不到」的那条警告**不出现**（两种结果说两句不同的话）
    assert "⚠️  框架**调不到**模型候选名单" not in proc.stderr
    assert "模型=hand-typed-model" in proc.stdout


def test_unreadable_framework_with_empty_answer_still_exits_2(tmp_path):
    """调不到 + 手输也为空 ⇒ 按现状收口（exit 2 · 不造假默认）。"""
    install_dir = tmp_path / "repo"
    _stub_install_python(install_dir, "#!/bin/sh\nexit 1\n")
    answers = _write_answers(tmp_path, "1", "", suffix_at=0)
    proc, home = _run(
        tmp_path, "--dry-run", "--dir", str(install_dir), answers=answers, timeout=60
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "模型名不能为空" in proc.stderr
    assert not (home / ".shepherd").exists()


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
# D5‴ · 首问前移：`curl … | bash` **边下边执行** ⇒ 提问必须落在文件最前面
#   症状：屏幕全黑等很久才被问「安装目录」。根因不是流程错，是**文件位置错** ——
#   提问原先在文件 80%（115KB）处，前面压着 doctor / 模型菜单等纯定义（只有传输在慢）。
#   判据（结构性，不靠人眼）：
#     ① 提问**调用点**的字节偏移 ≤ 20,000（≤ 全文 14%）
#     ② 首条输出（banner）也在 ≤ 20,000，且走 **stderr**（stdout 是机器可读面）
#     ③ 「安装目录」是**全文按执行序第一个**交互提示
#     ④ 子命令（doctor / flute / link）**不进向导** —— 分派块后置后必须显式排除
# ══════════════════════════════════════════════════════════════════════

#: 首问预算：22,500 B（≈ 全文 14%）。语言选择是首问前的必要一小段；
#: 20 KB 的原始预算在本功能加入后不再够用，但仍保持在首屏传输范围内。
ASK_OFFSET_BUDGET = 22_500


def _byte_offset(src: str, needle: str, start: int = 0) -> int:
    return len(src[: start + src[start:].index(needle)].encode())


def test_install_dir_prompt_call_site_sits_in_the_first_14_percent():
    """提问**调用点** ≤ 20,000 B ⇒ `curl … | bash` 读到第一屏就问，不用等整篇传完。"""
    src = INSTALL_SH.read_text()
    idx_def = src.index("wizard_ask_install_dir() {")
    offset = _byte_offset(src, "wizard_ask_install_dir || exit", idx_def)
    assert offset <= ASK_OFFSET_BUDGET, (
        f"提问调用点在第 {offset} 字节（预算 {ASK_OFFSET_BUDGET}）—— "
        "`curl … | bash` 会把这段当成纯传输等待（屏幕全黑）"
    )
    assert offset <= len(src.encode()) * 0.14, f"{offset / len(src.encode()):.3f} > 14%"


def test_first_interactive_prompt_in_the_whole_file_is_the_install_dir():
    """按**文件顺序**第一个交互提示 = 安装目录（= 按执行序第一个问出来的东西）。"""
    src = INSTALL_SH.read_text()
    first_ask = src.index("$(ask '")
    install_dir_ask = src.index("$(ask '安装目录'")
    assert first_ask == install_dir_ask, (
        "第一个 `ask` 调用点不是安装目录："
        f"{src[first_ask:first_ask + 60]!r}"
    )
    # bash 语义：定义必须早于调用（重排最容易踩的坑）
    assert src.index("ask() {") < src.index("wizard_ask_install_dir() {")
    assert src.index("DEFAULT_INSTALL_DIR=") < src.index("wizard_ask_install_dir() {")


def test_first_screen_banner_is_the_very_first_output_and_goes_to_stderr(tmp_path):
    """banner 在文件前部（≤ 20,000 B）且是**第一条输出**；走 stderr，不污染 stdout。"""
    src = INSTALL_SH.read_text()
    offset = _byte_offset(src, "🐑 Shepherd 安装器 · 正在读取安装脚本")
    assert offset <= ASK_OFFSET_BUDGET, f"banner 在第 {offset} 字节（预算 {ASK_OFFSET_BUDGET}）"
    line = next(ln for ln in src.splitlines() if "正在读取安装脚本" in ln)
    assert ">&2" in line, "banner 必须走 stderr（stdout 是阶段进度与向导结果的输出面）"

    answers = _write_answers(tmp_path, "", "", "test-model")
    proc, _ = _run(tmp_path, "--dry-run", answers=answers, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    first = proc.stderr.splitlines()[0]
    assert first.startswith("🐑 Shepherd 安装器"), first
    assert "正在读取安装脚本" in first, first
    assert "Shepherd 安装器" not in proc.stdout, "banner 不许落到 stdout"


def test_subcommands_never_enter_the_wizard(tmp_path):
    """`doctor` / `flute` / `link` 不进向导 —— 给了 fd 3 也不得出现任何提问。

    以前靠「分派块在向导之前」保证；重排后分派块被推到后面（定义必须先于调用）⇒
    `wizard_wanted()` 必须**显式**排除这三个子命令，否则 `doctor` 会先被问一句
    「安装目录」再跑自检（= 行为变更，且 fd 3 会被白白吃掉一行）。
    """
    answers = _write_answers(tmp_path, "", "", "test-model")
    stub = tmp_path / "flute-stub.sh"
    stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)

    cases = (
        (("doctor", "--dir", str(tmp_path / "repo-doctor")), {}),
        (("flute",), {"SHEPHERD_FLUTE_INSTALL_URL": f"file://{stub}"}),
        (("link", "--dir", str(tmp_path / "repo-link")), {}),
    )
    for args, extra_env in cases:
        proc, _ = _run(
            tmp_path, *args, answers=answers, extra_env=extra_env, timeout=120
        )
        blob = proc.stdout + proc.stderr
        assert "command not found" not in blob, (args, blob)
        for marker in ("安装目录 [", "身份 1/2", "🧭"):
            assert marker not in blob, (args, marker, blob)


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
