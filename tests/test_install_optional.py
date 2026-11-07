"""可选组件多选菜单（牧笛 / Web 壳 / Game 垂类）在安装器上的验收。

对齐「安装器可选组件多选」卡（设计见 docs/design/configuration.md §7.3 与文档 §3）：

  O1 —— 九阶段跑完后问**一次**多选菜单（不是三次追问）；读的是**同一条 fd 3**
        （``3< answers.txt``）—— 与零参数向导同一道缝，不新造输入通道。
  O2 —— 解析是纯字符串逻辑：空 / ``n`` = 都不装、``a``/``all`` = 全装、
        ``y`` = 只装牧笛（兼容旧答案）、``1,3`` / ``1 3`` / ``1、3`` = 集合、
        ``?`` = 重印菜单不消耗重试；非法 ⇒ 提示后重问，最多 3 次，仍非法 ⇒ 都不装（exit 0）。
  O3 —— 依赖补全：只选 Game ⇒ 自动补 Web 壳并**明说**（不静默、也不拒绝）。
  O4 —— 顺序固定 flute → web → game。
  O5 —— 非交互（无 fd 3、无 /dev/tty）⇒ 不提问、不阻塞、不失败，只打印三条可复制命令。
  O6 —— ``--optional <list|all|none>`` / ``SHEPHERD_OPTIONAL`` = 显式选择（不问人）；
        与 ``--with-flute`` / ``--skip-flute`` 同时给 ⇒ 用法错误 exit 2（**零落盘**）。
  O7 —— **失败隔离**：单个组件失败只标它自己（⚠️ + 可复制重试命令），安装器 rc 不变。
  O8 —— **成功判定不看 rc**：牧笛委派恒 0、扩展的 ``unchanged`` 也是 0 ⇒ 装完回读
        （目录 + 契约文件），commit / 版本从 ``extensions.json`` 取。
  O9 —— 网页端的消费者是**独立的** ``shepherd-web.service``（不是网关）：单元存在 ⇒
        ``try-restart``；不存在 ⇒ 告知未部署（浏览器端不会出现）且 rc=0。
  O10 —— 首屏提问偏移仍 ≤ 20 000 B（``test_install_wizard.py`` 的预算用例必须绿）。
  O11 —— ``y`` 兼容：fd 3 第 4 行答 ``y`` ⇒ 只装牧笛，与旧单问逐字一致。

分层
    交互 / 解析 / 计划：默认跑 **dry-run**（真跑安装器、真读 fd 3、真解析决定，
    不建 venv、不装依赖）⇒ 任意 CI 上都能稳定判读「问了没有 / 答案被解析成了什么」。
    落盘级（真装扩展）：走 ``optional`` 子命令（与收尾那条路径**同一份实现**），
    ``SHEPHERD_EXT_SRC_*`` 指向 tmp 里造的扩展目录 / git 仓 —— 不联网、不碰真 HOME。
    网页服务重启用**假 systemctl**（判据落在「真的被调用、参数对」上）。

全部用例跑在 tmp 上：不碰 ``$SHEPHERD_HOME``、不碰 ``~/.config/systemd/user``、不联网。

Design: docs/design/configuration.md §7.3
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"

#: 首问预算（与 tests/test_install_wizard.py 的 ASK_OFFSET_BUDGET 同源；这里是复核）
ASK_OFFSET_BUDGET = 20_000

DEFAULT_FLUTE_URL = "https://shepherd-flow.io/flute/install.sh"
DEFAULT_WEB_SRC = "git@github.com:shepherd-io/shepherd-web.git"
DEFAULT_GAME_SRC = "git@github.com:shepherd-io/shepherd-game.git"


# ══════════════════════════════════════════════════════════════════════
# 夹具 · helpers
# ══════════════════════════════════════════════════════════════════════


def _base_env(home: Path, extra: dict | None = None) -> dict:
    env = {
        **os.environ,
        "HOME": str(home),
        "SHEPHERD_HOME": str(home / ".shepherd"),
        "SHEPHERD_INSTALL_VERBOSE": "1",
        # 打桩开关不许从外层环境漏进来（否则用例的形态由运行者的 shell 决定）
        "SHEPHERD_OPTIONAL": "",
    }
    for key in ("SHEPHERD_FLUTE_INSTALL_URL", "SHEPHERD_EXT_SRC_WEB",
                "SHEPHERD_EXT_SRC_GAME", "SHEPHERD_EXT_REF_WEB", "SHEPHERD_EXT_REF_GAME"):
        env.pop(key, None)
    env.update(extra or {})
    return env


def _run(
    tmp_path: Path,
    *args: str,
    answers: Path | None = None,
    extra_env: dict | None = None,
    home: Path | None = None,
    timeout: int = 180,
) -> tuple[subprocess.CompletedProcess, Path]:
    """在**隔离 HOME** 里真跑安装器；``answers`` 经 **fd 3** 注入（与向导同一条缝）。

    一律 ``setsid``（无控制终端）：本文件的判据是「有可读输入 ⇒ 会问 / 无 ⇒ 不问不挂」，
    而不是「有控制终端」—— 后者只有真终端能满足、CI 无法复现。
    """
    home = home or (tmp_path / "home")
    home.mkdir(parents=True, exist_ok=True)

    if shutil.which("setsid") is None:
        pytest.skip("需要 setsid 造「无控制终端」的环境")

    inner = f"bash {shlex.quote(str(INSTALL_SH))} " + " ".join(shlex.quote(a) for a in args)
    if answers is not None:
        inner += f" 3<{shlex.quote(str(answers))}"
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


def _write_answers(root: Path, *lines: str, name: str = "answers.txt") -> Path:
    """答案文件：一行一答。前三行是向导三答（安装目录 / 身份 / 模型），第 4 行 = 组件菜单。"""
    path = root / name
    path.write_text("".join(f"{line}\n" for line in lines))
    return path


def _out(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout + proc.stderr


def _shell_src(root: Path, *, version: str = "0.1.0", name: str = "demo-shell") -> Path:
    """造一个壳来源（``shell.json`` + ``ui/``）—— 非 git，装出来的 commit 为空。"""
    src = root / f"web-src-{version}"
    (src / "ui").mkdir(parents=True, exist_ok=True)
    (src / "shell.json").write_text(
        json.dumps({"api_version": 1, "name": name, "version": version, "ui": "ui"}),
        encoding="utf-8",
    )
    (src / "ui" / "app.js").write_text(f"// {version}\n", encoding="utf-8")
    return src


def _git_shell_src(path: Path, *, version: str = "0.1.0") -> tuple[Path, str]:
    """壳来源做成**带一次提交的 git 仓**（commit 要进账本 ⇒ 必须是真仓）。"""
    (path / "ui").mkdir(parents=True, exist_ok=True)
    (path / "shell.json").write_text(
        json.dumps({"api_version": 1, "name": "demo-shell", "version": version, "ui": "ui"}),
        encoding="utf-8",
    )
    (path / "ui" / "app.js").write_text(f"// {version}\n", encoding="utf-8")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "one"], cwd=str(path), check=True,
                   capture_output=True, env=env)
    head = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    return path, head


def _vertical_src(root: Path, *, version: str = "0.1.0") -> Path:
    """造一个垂类来源（``vertical.yaml`` + ``panel/``）。"""
    src = root / f"game-src-{version}"
    (src / "panel").mkdir(parents=True, exist_ok=True)
    (src / "vertical.yaml").write_text(
        f"api_version: 1\nkind: vertical\nname: game\nversion: {version}\n"
        "ui:\n  mode: shell\n  panel: panel/index.html\n",
        encoding="utf-8",
    )
    (src / "panel" / "index.html").write_text("<html></html>\n", encoding="utf-8")
    return src


def _fake_systemctl(root: Path) -> tuple[Path, Path]:
    """假 systemctl：把收到的参数写进日志（判据落在「真的调了、参数对」上）。"""
    bin_dir = root / "fakebin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log = root / "systemctl.log"
    script = bin_dir / "systemctl"
    script.write_text(
        "#!/bin/sh\n" f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\nexit 0\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return bin_dir, log


#: 显式开关 + 身份（非交互路径不提问；dry-run 不建 venv）
def _explicit_args(*extra: str) -> tuple[str, ...]:
    return ("--dry-run", "--admin", "--model", "test-model", *extra)


#: 零参数向导（fd 3 里前三行是向导三答，第 4 行才是组件菜单 —— 与真实 UX 同序）
def _wizard_args(*extra: str) -> tuple[str, ...]:
    return ("--dry-run", *extra)


# ══════════════════════════════════════════════════════════════════════
# O1 / O4 · 一次多选、顺序正确、dry-run 零落盘
# ══════════════════════════════════════════════════════════════════════


def test_multi_select_prints_plan_in_declaration_order(tmp_path):
    """答 ``1,3`` ⇒ 计划「牧笛 → Web 壳 → Game 垂类」，按声明顺序执行，零落盘、rc=0。"""
    answers = _write_answers(tmp_path, "", "", "test-model", "1,3")
    proc, home = _run(tmp_path, *_wizard_args(), answers=answers, timeout=120)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "可选组件 · 牧笛 · Web 壳 · Game 垂类" in out
    assert "将安装 牧笛 → Web 壳 → Game 垂类" in out, out
    # 依赖补全（1,3 没带 2）⇒ 也必须明说
    assert "Game 依赖 Web 壳，已自动一并安装" in out
    # 执行顺序（per-component 行）
    idx_flute = out.index("[1/3] 牧笛")
    idx_web = out.index("[2/3] Web 壳")
    idx_game = out.index("[3/3] Game 垂类")
    assert idx_flute < idx_web < idx_game, out
    # dry-run 零落盘
    assert not (home / ".shepherd").exists(), "dry-run 落了盘"


def test_separator_variants_parse_the_same_set(tmp_path):
    """``1 3`` / ``1、3`` / ``1,3`` 三种写法等价（规范化分隔符后取集合）。"""
    for answer in ("1,3", "1 3", "1、3"):
        answers = _write_answers(tmp_path, "", "", "test-model", answer,
                                 name=f"answers-{answer.replace(' ', '_')}.txt")
        proc, _ = _run(tmp_path, *_wizard_args(), answers=answers, timeout=120)
        out = _out(proc)
        assert proc.returncode == 0, out
        assert "将安装 牧笛 → Web 壳 → Game 垂类" in out, f"{answer!r}: {out}"


# ══════════════════════════════════════════════════════════════════════
# O2 · 空 / 否 = 都不装
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("answer", ["", "n", "no", "none", "0"])
def test_empty_or_no_answer_installs_nothing(tmp_path, answer):
    answers = _write_answers(tmp_path, "", "", "test-model", answer,
                             name=f"answers-{answer or 'blank'}.txt")
    proc, home = _run(tmp_path, *_wizard_args(), answers=answers, timeout=120)
    out = _out(proc)

    assert proc.returncode == 0, out
    for name in ("牧笛", "Web 壳", "Game 垂类"):
        assert f"⏭ {name} 已跳过" in out, out
    assert "将委派牧笛引导件" not in out
    assert "都没装" in out
    assert not (home / ".shepherd").exists()


# ══════════════════════════════════════════════════════════════════════
# O3 · 依赖补全：只选 Game ⇒ 自动补 Web 并明说
# ══════════════════════════════════════════════════════════════════════


def test_game_only_auto_adds_web_shell(tmp_path):
    answers = _write_answers(tmp_path, "", "", "test-model", "3")
    proc, _ = _run(tmp_path, *_wizard_args(), answers=answers, timeout=120)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "Game 依赖 Web 壳，已自动一并安装" in out, out
    assert "将安装 Web 壳 → Game 垂类" in out, out
    idx_web = out.index("[1/2] Web 壳")
    idx_game = out.index("[2/2] Game 垂类")
    assert idx_web < idx_game, out


# ══════════════════════════════════════════════════════════════════════
# O2 · 非法输入：提示后重问，三次后都不装（不失败）
# ══════════════════════════════════════════════════════════════════════


def test_invalid_answers_reask_then_give_up_without_failing(tmp_path):
    # 三行都非法 —— 每次都要提示并重问；三次之后按「都不装」收口（不失败）
    answers = _write_answers(tmp_path, "", "", "test-model", "x,x,x", "x", "x")
    proc, home = _run(tmp_path, *_wizard_args(), answers=answers, timeout=120)
    out = _out(proc)

    assert proc.returncode == 0, f"非法输入不该让安装器失败:\n{out}"
    # 问了三次（每次一行答案），两次提示「不合法」，第三次给「仍不合法」并收口
    assert proc.stderr.count("选择 [1-3") == 3, proc.stderr[-500:]
    assert out.count("输入不合法") == 2, out
    assert "输入仍不合法" in out
    for name in ("牧笛", "Web 壳", "Game 垂类"):
        assert f"⏭ {name} 已跳过" in out
    assert not (home / ".shepherd").exists()


def test_question_mark_redraws_menu_without_consuming_retries(tmp_path):
    """``?`` 只重印菜单：紧接的非法输入仍有 3 次机会（问号不消耗重试）。"""
    answers = _write_answers(tmp_path, "", "", "test-model", "?", "x", "x", "x")
    proc, _ = _run(tmp_path, *_wizard_args(), answers=answers, timeout=120)
    out = _out(proc)

    assert proc.returncode == 0, out
    # 菜单被印了两次（初始 + 问号重印）
    assert out.count("当前状态：Web 壳") == 2, out
    # 4 次提问 = 问号那次 + 三次非法（问号不消耗重试）
    assert proc.stderr.count("选择 [1-3") == 4, proc.stderr[-500:]


# ══════════════════════════════════════════════════════════════════════
# O5 · 非交互：不提问、三条可复制命令、rc 不变
# ══════════════════════════════════════════════════════════════════════


def test_non_interactive_prints_three_commands_and_never_prompts(tmp_path):
    proc, home = _run(tmp_path, *_explicit_args(), timeout=120)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "非交互" in out and "不提问" in out
    assert "选择 [1-3" not in out, "非交互却提问了"
    # 三条可复制命令（牧笛 / 壳 / 垂类）
    assert DEFAULT_FLUTE_URL in out
    assert f"extensions install web --from {DEFAULT_WEB_SRC}" in out
    assert f"extensions install game --from {DEFAULT_GAME_SRC}" in out
    assert not (home / ".shepherd").exists()


# ══════════════════════════════════════════════════════════════════════
# O6 · 显式选择不问人；与 flute 两开关互斥（零落盘）
# ══════════════════════════════════════════════════════════════════════


def test_optional_flag_skips_the_menu(tmp_path):
    proc, home = _run(tmp_path, *_explicit_args("--optional", "web"), timeout=120)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "选择 [1-3" not in out, "显式选择却提问了"
    assert "已由开关决定（--optional web）" in out
    assert "将安装 Web 壳" in out
    assert "将安装 牧笛" not in out
    assert "将安装 Game 垂类" not in out
    assert not (home / ".shepherd").exists()


def test_shepherd_optional_env_is_equivalent_to_the_flag(tmp_path):
    proc, _ = _run(tmp_path, *_explicit_args(),
                   extra_env={"SHEPHERD_OPTIONAL": "game"}, timeout=120)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "选择 [1-3" not in out
    assert "将安装 Web 壳 → Game 垂类" in out


def test_optional_with_flute_flag_is_usage_error_and_writes_nothing(tmp_path):
    proc, home = _run(tmp_path, *_explicit_args("--optional", "web", "--with-flute"),
                      timeout=120)
    out = _out(proc)

    assert proc.returncode == 2, out
    assert "不能同时使用" in out
    assert "用法错误（exit 2）" in out
    assert not (home / ".shepherd").exists(), "用法错误却落了盘"


def test_unknown_optional_value_is_usage_error_before_any_stage(tmp_path):
    proc, home = _run(tmp_path, *_explicit_args("--optional", "9"), timeout=120)
    out = _out(proc)

    assert proc.returncode == 2, out
    assert "--optional 的值不认识" in out
    assert "▶ 1/9 prerequisites" not in out, "用法错误不该先跑阶段再报"
    assert not (home / ".shepherd").exists()


# ══════════════════════════════════════════════════════════════════════
# O8 / O7 / 幂等 · 真装（tmp HOME + 本地来源）
# ══════════════════════════════════════════════════════════════════════


def test_real_install_records_manifest_and_reads_back(tmp_path):
    """真装一个壳：目录在、``extensions.json`` 有 commit、``shell.json`` 可解析、回读 ✅。"""
    repo, head = _git_shell_src(tmp_path / "web-repo")
    home = tmp_path / "home"
    proc, _ = _run(tmp_path, "optional", "--optional", "web",
                   extra_env={"SHEPHERD_EXT_SRC_WEB": str(repo)}, home=home, timeout=300)
    out = _out(proc)

    assert proc.returncode == 0, out
    target = home / ".shepherd" / "extensions" / "web"
    assert (target / "shell.json").is_file()
    manifest = json.loads((home / ".shepherd" / "extensions.json").read_text(encoding="utf-8"))
    entry = manifest["extensions"][0]
    assert entry["name"] == "web"
    assert entry["commit"] == head
    assert json.loads((target / "shell.json").read_text(encoding="utf-8"))["version"] == "0.1.0"
    assert "回读通过" in out and "✅ Web 壳 0.1.0" in out, out


def test_failure_is_isolated_to_the_failing_component(tmp_path):
    """Game 用坏来源 ⇒ 只有该行 ⚠️；Web 仍 ✅；安装器 rc=0；给可复制重试命令。"""
    repo, _head = _git_shell_src(tmp_path / "web-repo")
    bad = tmp_path / "no-such-game-src"
    home = tmp_path / "home"
    proc, _ = _run(
        tmp_path, "optional", "--optional", "web,game",
        extra_env={"SHEPHERD_EXT_SRC_WEB": str(repo), "SHEPHERD_EXT_SRC_GAME": str(bad)},
        home=home, timeout=300,
    )
    out = _out(proc)

    assert proc.returncode == 0, f"可选组件失败不得改安装器退出码:\n{out}"
    assert "✅ Web 壳" in out, out
    assert "⚠️  Game 垂类 未装" in out, out
    assert f"重试: bash {REPO_ROOT}/scripts/install.sh extensions install game --from {bad}" in out
    assert (home / ".shepherd" / "extensions" / "web" / "shell.json").is_file()
    assert not (home / ".shepherd" / "extensions" / "game").exists()


def test_rerun_with_same_source_is_idempotent(tmp_path):
    """同来源同提交重跑 ⇒ ``无变化（跳过）``（不重克隆、不重复制）。"""
    repo, _head = _git_shell_src(tmp_path / "web-repo")
    home = tmp_path / "home"
    env = {"SHEPHERD_EXT_SRC_WEB": str(repo)}

    first, _ = _run(tmp_path, "optional", "--optional", "web", extra_env=env, home=home,
                    timeout=300)
    assert first.returncode == 0, _out(first)
    manifest_before = (home / ".shepherd" / "extensions.json").read_bytes()

    second, _ = _run(tmp_path, "optional", "--optional", "web", extra_env=env, home=home,
                     timeout=300)
    out = _out(second)
    assert second.returncode == 0, out
    assert "无变化（同来源同提交，跳过）" in out, out
    assert (home / ".shepherd" / "extensions.json").read_bytes() == manifest_before


def test_flute_delegate_failure_is_marked_and_isolated(tmp_path):
    """牧笛委派恒 0 ⇒ 汇总**不许**替它说 ✅：有失败行就标 ⚠️，且安装器 rc=0。"""
    stub = tmp_path / "flute-fail.sh"
    stub.write_text("#!/bin/sh\necho '引导件：缺依赖' >&2\nexit 7\n", encoding="utf-8")
    stub.chmod(0o755)
    proc, _ = _run(tmp_path, "optional", "--optional", "flute",
                   extra_env={"SHEPHERD_FLUTE_INSTALL_URL": f"file://{stub}"},
                   home=tmp_path / "home", timeout=180)
    out = _out(proc)

    assert proc.returncode == 0, f"牧笛失败不该让调用方非零:\n{out}"
    assert "牧笛未装成（引导件退出码 7）" in out, out
    assert "⚠️ 牧笛 未装" in out, out
    assert "✅ 牧笛" not in out, out
    assert f'curl -fsSL "file://{stub}" | bash' in out


# ══════════════════════════════════════════════════════════════════════
# O9 · 网页服务：存在则 try-restart，不存在则告知未部署（绝不自动生成）
# ══════════════════════════════════════════════════════════════════════


def test_restarts_existing_web_service_unit(tmp_path):
    repo, _head = _git_shell_src(tmp_path / "web-repo")
    home = tmp_path / "home"
    bin_dir, log = _fake_systemctl(tmp_path)
    unit = home / ".config" / "systemd" / "user" / "shepherd-web.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Service]\nEnvironment=WEB_UI_DIR=/tmp\n", encoding="utf-8")

    proc, _ = _run(
        tmp_path, "optional", "--optional", "web",
        extra_env={"SHEPHERD_EXT_SRC_WEB": str(repo),
                   "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        home=home, timeout=300,
    )
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "网页服务已重启" in out, out
    assert log.is_file(), "没有调用 systemctl"
    assert "try-restart shepherd-web.service" in log.read_text(encoding="utf-8")
    assert "--user" in log.read_text(encoding="utf-8")


def test_missing_web_service_unit_is_reported_not_created(tmp_path):
    repo, _head = _git_shell_src(tmp_path / "web-repo")
    home = tmp_path / "home"

    proc, _ = _run(tmp_path, "optional", "--optional", "web",
                   extra_env={"SHEPHERD_EXT_SRC_WEB": str(repo)}, home=home, timeout=300)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "没有 shepherd-web.service" in out
    assert "浏览器端不会出现" in out
    assert "deploy/README.md §3" in out
    assert not (home / ".config" / "systemd" / "user" / "shepherd-web.service").exists(), (
        "安装器不许自动生成网页服务单元"
    )


# ══════════════════════════════════════════════════════════════════════
# O11 · 兼容旧答案：y ⇒ 只装牧笛
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("answer", ["y", "yes", "是"])
def test_yes_answer_still_installs_only_flute(tmp_path, answer):
    answers = _write_answers(tmp_path, "", "", "test-model", answer,
                             name=f"answers-{answer}.txt")
    proc, home = _run(tmp_path, *_wizard_args(), answers=answers, timeout=120)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "将安装 牧笛" in out
    assert "将安装 Web 壳" not in out
    assert "将安装 Game 垂类" not in out
    assert "将委派牧笛引导件" in out
    assert DEFAULT_FLUTE_URL in out
    assert not (home / ".shepherd").exists()


# ══════════════════════════════════════════════════════════════════════
# O10 · 首屏预算：新代码必须晚于「问安装目录」的调用点
# ══════════════════════════════════════════════════════════════════════


def test_first_screen_prompt_stays_within_budget():
    src = INSTALL_SH.read_text(encoding="utf-8")
    idx_def = src.index("wizard_ask_install_dir() {")
    offset = len(src[: idx_def + src[idx_def:].index("wizard_ask_install_dir || exit")].encode())
    assert offset <= ASK_OFFSET_BUDGET, f"提问调用点在第 {offset} 字节（预算 {ASK_OFFSET_BUDGET}）"
    assert offset <= len(src.encode()) * 0.14
    # 菜单的提问点必须在预算点**之后**（不在首屏压着）
    menu_ask = src.index("$(ask '   选择 [1-3")
    assert len(src[:menu_ask].encode()) > ASK_OFFSET_BUDGET


def test_optional_section_is_defined_after_extensions_main():
    """新段落在 ``extensions_main()`` 之后、``main()`` 之前（bash 语义：定义先于调用）。"""
    src = INSTALL_SH.read_text(encoding="utf-8")
    assert src.index("extensions_main() {") < src.index("optional_offer() {")
    assert src.index("optional_offer() {") < src.index("\nmain() {")
    # 收尾调用已换成新入口（旧单问不再被定义 / 调用；注释里提到名字不算）
    assert "flute_offer()" not in src
