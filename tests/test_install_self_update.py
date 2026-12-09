"""框架自更新 · 安装物统一更新策略（框架 / 扩展同一套）的验收。

对齐设计与卡（设计见 ``docs/design/configuration.md`` §7.3.1）：

  A1 —— 更新策略**只问一次**（在开头、任何落盘之前）；结果写 ``UPDATE_MODE`` 并导出
        ``SHEPHERD_UPDATE_MODE``；扩展阶段只**读**（不再单独提问）
  A2 —— 框架干净 + 上游有新提交，答 ``1`` ⇒ 目录到新提交、**自动 exec 重跑**、
        重跑不再提问，且跑的确实是**新代码**
  A3 —— 答 ``2``（或 ``--update keep``）⇒ 框架与扩展**一个字节不改**（不 clone、不 fetch）
  A4 —— 框架有未提交改动 ⇒ 跳过、**不失败**，安装继续用当前代码完成（rc 仍 0）；
        **不 stash、不 reset**
  A5 —— 框架本地有提交（分叉）⇒ 拒绝快进并说明，给一条可复制命令；不 rebase、不 reset
  A6 —— 非 git 检出（tarball / 手工拷贝）⇒ 跳过并说明（不失败）
  A7 —— ``curl | bash`` 形态（脚本不在检出内）⇒ 只更新目录 + 提示「从新目录重跑」，
        不 exec、不死循环
  A8 —— 非交互默认 ``latest``；``--update`` 的值不认识 ⇒ 用法错误 exit 2（零落盘）

分层
    ``scripts/self_update.sh`` 的守卫与分因码**直接实跑**（真 git 仓、真 fetch、真快进）：
    不联网 —— 上游是 tmp 里的本地仓。
    install.sh 的**入口集成**用两条既有缝，不碰 9 阶段：
      · 「更新成功 ⇒ exec 重跑」：上游新提交把 ``scripts/install.sh`` 换成一个**标记脚本**
        ⇒ 重跑跑到的就是它（既证明 exec 发生了，也证明跑的是新代码）；
      · 「更新后继续安装」：把安装器副本截断在 ``framework_update_apply`` 之后
        （``exit 0``）—— 更新决策 / 自更新 / 是否重跑这三段全是真代码，只砍掉后面的阶段。
    9 阶段本身由其它安装用例覆盖；本文件只判「更新这一层」。

全部用例跑在 tmp 上：不碰 ``$SHEPHERD_HOME``、不碰 ``~/.config/systemd/user``、不联网。

Design: docs/design/configuration.md §7.3.1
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
SELF_UPDATE_SH = REPO_ROOT / "scripts" / "self_update.sh"

#: 造提交用的固定身份（不读运行者的 git 配置 ⇒ 用例结果不由机器决定）
GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


# ══════════════════════════════════════════════════════════════════════
# 夹具 · helpers
# ══════════════════════════════════════════════════════════════════════


def _git(repo: Path, *args: str) -> str:
    """跑一条 git 命令，返回 stdout（去尾空白）。"""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True, env=GIT_ENV,
    )
    return proc.stdout.strip()


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _short(sha: str) -> str:
    """与 self_update.sh 的短 sha 同口径（7 位）。"""
    return sha[:7]


def _write_script(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _upstream(tmp_path: Path, install_sh: Path | None = None) -> Path:
    """造一个「框架上游仓」：``scripts/install.sh`` + ``scripts/self_update.sh`` + README。

    ``install_sh`` 可换成**截断副本**（只跑到 framework_update_apply 之后）。
    """
    up = tmp_path / "framework-up"
    (up / "scripts").mkdir(parents=True)
    (up / "README.md").write_text("framework v1\n", encoding="utf-8")
    shutil.copy2(install_sh or INSTALL_SH, up / "scripts" / "install.sh")
    shutil.copy2(SELF_UPDATE_SH, up / "scripts" / "self_update.sh")
    (up / "scripts" / "install.sh").chmod(0o755)
    (up / "scripts" / "self_update.sh").chmod(0o755)
    _git(up, "init", "-q", "-b", "main")
    _commit_all(up, "v1")
    return up


def _checkout(up: Path, dest: Path) -> Path:
    """把上游仓 clone 成「已装框架」的检出。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "-q", str(up), str(dest)],
        capture_output=True, check=True, env=GIT_ENV,
    )
    return dest


def _answers(root: Path, *lines: str) -> Path:
    path = root / "answers.txt"
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def _base_env(home: Path, extra: dict | None = None) -> dict:
    env = {
        **os.environ,
        "HOME": str(home),
        "SHEPHERD_HOME": str(home / ".shepherd"),
        "SHEPHERD_INSTALL_VERBOSE": "1",
        "SHEPHERD_INSTALL_LANG": "zh",
    }
    # 这三个是本文件要判的量：不许从外层环境漏进来
    for key in ("SHEPHERD_UPDATE_MODE", "SHEPHERD_SELF_UPDATED",
                "SHEPHERD_EXT_VERSION", "SHEPHERD_OPTIONAL"):
        env.pop(key, None)
    env.update(extra or {})
    return env


def _run(
    tmp_path: Path,
    script: Path,
    *args: str,
    answers: Path | None = None,
    extra_env: dict | None = None,
    home: Path | None = None,
    timeout: int = 180,
) -> tuple[subprocess.CompletedProcess, Path]:
    """在隔离 HOME + **无控制终端**里真跑脚本；答案经 fd 3 注入（与向导同一条缝）。"""
    home = home or (tmp_path / "home")
    home.mkdir(parents=True, exist_ok=True)
    if shutil.which("setsid") is None:
        pytest.skip("需要 setsid 造「无控制终端」的环境")

    inner = f"bash {shlex.quote(str(script))} " + " ".join(shlex.quote(a) for a in args)
    if answers is not None:
        inner += f" 3<{shlex.quote(str(answers))}"
    proc = subprocess.run(
        ["bash", "-c", "setsid -w " + inner],
        capture_output=True, text=True, check=False,
        stdin=subprocess.DEVNULL, cwd=str(tmp_path),
        env=_base_env(home, extra_env), timeout=timeout,
    )
    return proc, home


def _out(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout + proc.stderr


def _truncated_installer(tmp_path: Path) -> Path:
    """安装器副本：``framework_update_apply`` 之后立刻 ``exit 0``（砍掉 9 阶段）。

    更新决策 / 自更新 / 是否重跑三段全是真代码；被砍掉的阶段由其它安装用例覆盖。
    """
    src = INSTALL_SH.read_text(encoding="utf-8")
    anchor = "  framework_update_apply\n"
    assert src.count(anchor) == 1, "锚点不唯一 —— 安装器主流程变了，这个夹具要跟着改"
    dst = tmp_path / "elsewhere" / "scripts" / "install.sh"
    _write_script(dst, src.replace(anchor, anchor + "  exit 0\n", 1))
    return dst


def _install_web(tmp_path: Path, home: Path) -> tuple[Path, str]:
    """往 home 里真装一个 Web 壳（本地 git 来源）—— 让「已装扩展」参与同一个决策。"""
    repo = tmp_path / "web-repo"
    (repo / "ui").mkdir(parents=True)
    (repo / "shell.json").write_text(
        json.dumps({"api_version": 1, "name": "demo-shell", "version": "0.1.0", "ui": "ui"}),
        encoding="utf-8",
    )
    (repo / "ui" / "app.js").write_text("// 0.1.0\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    head = _commit_all(repo, "one")

    proc, _ = _run(tmp_path, INSTALL_SH, "optional", "--optional", "web",
                   extra_env={"SHEPHERD_EXT_SRC_WEB": str(repo)}, home=home)
    out = _out(proc)
    assert proc.returncode == 0, out
    assert "✅ Web 壳 0.1.0" in out, out
    return repo, head


def _bump_web(repo: Path) -> str:
    (repo / "shell.json").write_text(
        json.dumps({"api_version": 1, "name": "demo-shell", "version": "0.2.0", "ui": "ui"}),
        encoding="utf-8",
    )
    (repo / "ui" / "app.js").write_text("// 0.2.0\n", encoding="utf-8")
    return _commit_all(repo, "two")


# ══════════════════════════════════════════════════════════════════════
# A2 / A3 / A5 / A6 / keep · self_update.sh 的三条守卫与分因码（直接实跑）
# ══════════════════════════════════════════════════════════════════════


def test_self_update_fast_forwards_and_reports(tmp_path):
    """干净 + 上游有新提交 ⇒ 目录到新提交，打印 ``🔄 框架 A → B（已快进）``，rc=0。"""
    up = _upstream(tmp_path)
    inst = _checkout(up, tmp_path / "inst")
    old = _git(inst, "rev-parse", "HEAD")
    (up / "README.md").write_text("framework v2\n", encoding="utf-8")
    new = _commit_all(up, "v2")

    proc, _ = _run(tmp_path, SELF_UPDATE_SH, "--dir", str(inst))
    out = _out(proc)

    assert proc.returncode == 0, out
    assert f"🔄 框架 {_short(old)} → {_short(new)}（已快进）" in out, out
    assert _git(inst, "rev-parse", "HEAD") == new


def test_self_update_already_latest_changes_nothing(tmp_path):
    """HEAD == 上游目标 ⇒ 「已是最新，未改动」，rc=10（不产生无谓动作）。"""
    up = _upstream(tmp_path)
    inst = _checkout(up, tmp_path / "inst")
    head = _git(inst, "rev-parse", "HEAD")
    before = (inst / "README.md").read_bytes()

    proc, _ = _run(tmp_path, SELF_UPDATE_SH, "--dir", str(inst))
    out = _out(proc)

    assert proc.returncode == 10, out
    assert f"✅ 框架 已是最新（{_short(head)}），未改动" in out, out
    assert _git(inst, "rev-parse", "HEAD") == head
    assert (inst / "README.md").read_bytes() == before


def test_self_update_skips_dirty_tree_and_keeps_the_changes(tmp_path):
    """已跟踪文件有改动 ⇒ 跳过并报处数，rc=11；**不 stash、不 reset** —— 改动原样还在。"""
    up = _upstream(tmp_path)
    inst = _checkout(up, tmp_path / "inst")
    old = _git(inst, "rev-parse", "HEAD")
    (up / "README.md").write_text("framework v2\n", encoding="utf-8")
    _commit_all(up, "v2")
    # 用户在既有检出里改了东西（未提交）
    (inst / "README.md").write_text("local edit\n", encoding="utf-8")
    (inst / "extra.txt").write_text("untracked\n", encoding="utf-8")

    proc, _ = _run(tmp_path, SELF_UPDATE_SH, "--dir", str(inst))
    out = _out(proc)

    assert proc.returncode == 11, out
    assert "⚠️ 框架 未更新：工作区有 1 处已跟踪文件改动" in out, out
    assert "另有 1 个未跟踪文件" in out, out
    assert "不 stash、不 reset" in out, out
    assert _git(inst, "rev-parse", "HEAD") == old
    assert (inst / "README.md").read_text(encoding="utf-8") == "local edit\n"
    assert (inst / "extra.txt").read_text(encoding="utf-8") == "untracked\n"


def test_self_update_allows_untracked_files_and_fast_forwards(tmp_path):
    """只有未跟踪文件 ⇒ 不阻塞快进；文件原样保留，HEAD 到上游。"""
    up = _upstream(tmp_path)
    inst = _checkout(up, tmp_path / "inst")
    old = _git(inst, "rev-parse", "HEAD")
    (up / "README.md").write_text("framework v2\n", encoding="utf-8")
    new = _commit_all(up, "v2")
    (inst / "notes.txt").write_text("my notes\n", encoding="utf-8")
    (inst / "backup.sh.bak").write_text("local backup\n", encoding="utf-8")

    proc, _ = _run(tmp_path, SELF_UPDATE_SH, "--dir", str(inst))
    out = _out(proc)

    assert proc.returncode == 0, out
    assert f"🔄 框架 {_short(old)} → {_short(new)}（已快进）" in out, out
    assert "2 个未跟踪文件" in out, out
    assert _git(inst, "rev-parse", "HEAD") == new
    assert (inst / "notes.txt").read_text(encoding="utf-8") == "my notes\n"
    assert (inst / "backup.sh.bak").read_text(encoding="utf-8") == "local backup\n"


def test_self_update_source_overrides_stale_origin(tmp_path):
    """既有 origin 不前进时，--source 指定的上游仍能快进（不被「已是最新」骗住）。"""
    up = _upstream(tmp_path)
    inst = _checkout(up, tmp_path / "inst")
    old = _git(inst, "rev-parse", "HEAD")
    stale = tmp_path / "stale"
    subprocess.run(["git", "clone", "-q", str(up), str(stale)],
                   capture_output=True, check=True, env=GIT_ENV)
    _git(inst, "remote", "set-url", "origin", str(stale))
    (up / "README.md").write_text("framework v2\n", encoding="utf-8")
    new = _commit_all(up, "v2")

    # 只跟 origin（stale）⇒ 确实会误报「已是最新」
    proc, _ = _run(tmp_path, SELF_UPDATE_SH, "--dir", str(inst))
    assert proc.returncode == 10, _out(proc)
    assert _git(inst, "rev-parse", "HEAD") == old

    # 显式 source ⇒ 从真上游快进
    proc, _ = _run(tmp_path, SELF_UPDATE_SH, "--dir", str(inst),
                   "--source", str(up), "--ref", "main")
    out = _out(proc)
    assert proc.returncode == 0, out
    assert f"🔄 框架 {_short(old)} → {_short(new)}（已快进）" in out, out
    assert _git(inst, "rev-parse", "HEAD") == new


def test_self_update_warns_when_origin_is_local_path(tmp_path):
    """已是最新时把 origin 打出来；本地路径 origin 要明确提示「可能不会前进」。"""
    up = _upstream(tmp_path)
    inst = _checkout(up, tmp_path / "inst")

    proc, _ = _run(tmp_path, SELF_UPDATE_SH, "--dir", str(inst))
    out = _out(proc)

    assert proc.returncode == 10, out
    assert "origin：" in out and str(up) in out, out
    assert "origin 是本地路径" in out, out


def test_self_update_skips_non_git_directory(tmp_path):
    """不是 git 检出（tarball / 手工拷贝）⇒ 跳过并说明，rc=11（不是失败）。"""
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "README.md").write_text("tarball\n", encoding="utf-8")

    proc, _ = _run(tmp_path, SELF_UPDATE_SH, "--dir", str(plain))
    out = _out(proc)

    assert proc.returncode == 11, out
    assert "⏭ 框架 未更新：" in out and "不是 git 检出" in out, out
    assert (plain / "README.md").read_text(encoding="utf-8") == "tarball\n"


def test_self_update_refuses_diverged_without_rebase_or_reset(tmp_path):
    """本地有自己的提交（分叉）⇒ rc=12、说清处数、给可复制命令；**不 rebase、不 reset**。"""
    up = _upstream(tmp_path)
    inst = _checkout(up, tmp_path / "inst")
    # 本地提交（用户自己的改动）
    (inst / "local.txt").write_text("mine\n", encoding="utf-8")
    local_head = _commit_all(inst, "local work")
    # 上游也往前走了一个提交
    (up / "README.md").write_text("framework v2\n", encoding="utf-8")
    _commit_all(up, "v2")

    proc, _ = _run(tmp_path, SELF_UPDATE_SH, "--dir", str(inst))
    out = _out(proc)

    assert proc.returncode == 12, out
    assert "⛔ 框架 未更新：本地与上游已分叉（本地 1 个提交），不自动合并" in out, out
    assert "pull --rebase" in out, "要给出可复制的命令让人自己决定"
    assert _git(inst, "rev-parse", "HEAD") == local_head
    assert not (inst / ".git" / "rebase-merge").exists(), "不该 rebase"
    assert (inst / "local.txt").read_text(encoding="utf-8") == "mine\n"


def test_self_update_keep_mode_touches_nothing_and_does_not_fetch(tmp_path):
    """``--mode keep`` ⇒ ``⏭ 框架 保持``、rc=11，**不 fetch**（保持就该零网络零落盘）。"""
    up = _upstream(tmp_path)
    inst = _checkout(up, tmp_path / "inst")
    head = _git(inst, "rev-parse", "HEAD")
    (up / "README.md").write_text("framework v2\n", encoding="utf-8")
    _commit_all(up, "v2")

    proc, _ = _run(tmp_path, SELF_UPDATE_SH, "--dir", str(inst), "--mode", "keep")
    out = _out(proc)

    assert proc.returncode == 11, out
    assert f"⏭ 框架 保持 {_short(head)}（未更新）" in out, out
    assert _git(inst, "rev-parse", "HEAD") == head
    # 没 fetch ⇒ 上游那个新提交在本地根本不存在
    assert subprocess.run(
        ["git", "-C", str(inst), "cat-file", "-e", "origin/main"],
        capture_output=True, check=False,
    ).returncode == 0  # clone 时带来的 origin/main 仍在
    assert _git(inst, "rev-list", "--count", "HEAD..origin/main") == "0", (
        "keep 不该把上游新提交取回来"
    )


# ══════════════════════════════════════════════════════════════════════
# A2 · 安装器入口：更新成功 ⇒ exec 重跑，且跑的是新代码、不再提问
# ══════════════════════════════════════════════════════════════════════


def test_install_update_reruns_with_new_code_and_asks_once(tmp_path):
    """答 ``1`` ⇒ 快进到新提交、exec 重跑（跑的是新代码）、重跑不再提问；只问一次。"""
    up = _upstream(tmp_path)
    inst = _checkout(up, tmp_path / "inst")
    old = _git(inst, "rev-parse", "HEAD")
    # 上游新提交把安装器换成「标记脚本」⇒ 重跑跑到的就是它（证明跑的是新代码）
    stub = (
        "#!/usr/bin/env bash\n"
        "echo 'MARKER NEW-CODE'\n"
        "echo \"SEEN SELF_UPDATED=${SHEPHERD_SELF_UPDATED:-unset} "
        "UPDATE_MODE=${SHEPHERD_UPDATE_MODE:-unset}\"\n"
        "exit 0\n"
    )
    _write_script(up / "scripts" / "install.sh", stub)
    new = _commit_all(up, "v2")
    answers = _answers(tmp_path, "1")

    proc, _ = _run(tmp_path, inst / "scripts" / "install.sh",
                   "--dir", str(inst), "--admin", "--model", "test-model", answers=answers)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert f"已装：框架 {_short(old)}" in out, out          # 决策行：一眼看清已装什么
    assert f"🔄 框架 {_short(old)} → {_short(new)}（已快进）" in out, out
    assert "↻ 框架已更新 ⇒ 用新代码重跑安装（不再提问）" in out, out
    assert "MARKER NEW-CODE" in out, f"重跑没有跑到新代码:\n{out}"
    assert "SEEN SELF_UPDATED=1 UPDATE_MODE=latest" in out, out
    assert out.count("选择 [1-2") == 1, f"只该问一次:\n{out}"
    assert _git(inst, "rev-parse", "HEAD") == new


def test_wizard_dir_answer_survives_the_rerun(tmp_path):
    """零参数向导里「安装目录」是**问**出来的 ⇒ 重跑要带上它，否则又会问一次。"""
    up = _upstream(tmp_path)
    inst = _checkout(up, tmp_path / "inst")
    stub = "#!/usr/bin/env bash\necho 'MARKER NEW-CODE'\nexit 0\n"
    _write_script(up / "scripts" / "install.sh", stub)
    _commit_all(up, "v2")
    # 第 1 行答「安装目录」，第 2 行答更新策略（1 = 全部更新到最新）
    answers = _answers(tmp_path, str(inst), "1")

    proc, _ = _run(tmp_path, inst / "scripts" / "install.sh", answers=answers)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "MARKER NEW-CODE" in out, out
    assert out.count("安装目录 [") == 1, f"重跑又问了一遍安装目录:\n{out}"
    assert out.count("选择 [1-2") == 1, out


def test_install_noninteractive_defaults_to_latest(tmp_path):
    """不可交互（无 fd 3、无 /dev/tty）⇒ 不问，默认 latest ⇒ 框架被更新并重跑。"""
    up = _upstream(tmp_path)
    inst = _checkout(up, tmp_path / "inst")
    stub = "#!/usr/bin/env bash\necho 'MARKER NEW-CODE'\nexit 0\n"
    _write_script(up / "scripts" / "install.sh", stub)
    new = _commit_all(up, "v2")

    proc, _ = _run(tmp_path, inst / "scripts" / "install.sh",
                   "--dir", str(inst), "--admin", "--model", "test-model")
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "选择 [1-2" not in out, f"非交互不该提问:\n{out}"
    assert "（已快进）" in out and "MARKER NEW-CODE" in out, out
    assert _git(inst, "rev-parse", "HEAD") == new


# ══════════════════════════════════════════════════════════════════════
# A3 · --update keep：框架 + 扩展一个字节不改（一次决定管两头）
# ══════════════════════════════════════════════════════════════════════


def test_update_keep_leaves_framework_and_extensions_untouched(tmp_path):
    """``--update keep`` ⇒ 框架与已装扩展都「保持」，两者字节不变、不问人。"""
    home = tmp_path / "home"
    web_repo, _web_head = _install_web(tmp_path, home)

    up = _upstream(tmp_path)
    inst = _checkout(up, home / ".shepherd" / "shepherd-flow")   # 默认落点 = 框架检出
    fw_head = _git(inst, "rev-parse", "HEAD")
    (up / "README.md").write_text("framework v2\n", encoding="utf-8")
    _commit_all(up, "v2")
    _bump_web(web_repo)                                          # 扩展也「有新版本」

    ledger = home / ".shepherd" / "extensions.json"
    shell = home / ".shepherd" / "extensions" / "web" / "shell.json"
    fw_files = {p.name: (inst / p.name).read_bytes() for p in sorted(inst.glob("*")) if p.is_file()}
    ledger_before, shell_before = ledger.read_bytes(), shell.read_bytes()

    proc, _ = _run(tmp_path, INSTALL_SH, "--dry-run", "--admin", "--model", "test-model",
                   "--optional", "web", "--update", "keep", home=home)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "选择 [1-2" not in out, f"--update 给了就不该问:\n{out}"
    assert f"⏭ 框架 保持 {_short(fw_head)}（未更新）" in out, out
    assert "⏭ Web 壳 保持 0.1.0（未更新）" in out, out
    assert "更新策略：保持不更新" in out, out
    # 框架：HEAD 与文件都一个字节没改
    assert _git(inst, "rev-parse", "HEAD") == fw_head
    for name, blob in fw_files.items():
        assert (inst / name).read_bytes() == blob, f"{name} 被改了"
    # 扩展：账本与契约文件也一个字节没改
    assert ledger.read_bytes() == ledger_before
    assert shell.read_bytes() == shell_before


# ══════════════════════════════════════════════════════════════════════
# A4 · 框架有未提交改动 ⇒ 跳过，安装继续（rc 仍 0）
# ══════════════════════════════════════════════════════════════════════


def test_dirty_framework_is_skipped_and_install_continues(tmp_path):
    """答 ``1`` 但框架工作区脏 ⇒ 跳过（⚠️ + 处数），安装**继续**用当前代码跑完（rc 0）。"""
    home = tmp_path / "home"
    up = _upstream(tmp_path)
    inst = _checkout(up, home / ".shepherd" / "shepherd-flow")
    old = _git(inst, "rev-parse", "HEAD")
    (up / "README.md").write_text("framework v2\n", encoding="utf-8")
    _commit_all(up, "v2")
    (inst / "README.md").write_text("local edit\n", encoding="utf-8")   # 未提交改动
    answers = _answers(tmp_path, "1", "")

    proc, _ = _run(tmp_path, INSTALL_SH, "--dry-run", "--admin", "--model", "test-model",
                   answers=answers, home=home)
    out = _out(proc)

    assert proc.returncode == 0, f"跳过不是失败:\n{out}"
    assert "⚠️ 框架 未更新：工作区有 1 处已跟踪文件改动" in out, out
    assert "▶ 1/9 prerequisites" in out, f"跳过后安装该继续:\n{out}"
    assert _git(inst, "rev-parse", "HEAD") == old
    assert (inst / "README.md").read_text(encoding="utf-8") == "local edit\n", "不许 stash/reset"


def test_install_update_uses_repo_url_over_stale_origin(tmp_path):
    """安装器显式给了 --repo-url 时，框架快进跟它走，而不是既有检出那个 stale origin。"""
    home = tmp_path / "home"
    up = _upstream(tmp_path)
    inst = _checkout(up, home / ".shepherd" / "shepherd-flow")
    old = _git(inst, "rev-parse", "HEAD")
    stale = tmp_path / "stale"
    subprocess.run(["git", "clone", "-q", str(up), str(stale)],
                   capture_output=True, check=True, env=GIT_ENV)
    _git(inst, "remote", "set-url", "origin", str(stale))
    (up / "README.md").write_text("framework v2\n", encoding="utf-8")
    new = _commit_all(up, "v2")

    elsewhere = _truncated_installer(tmp_path)
    shutil.copy2(SELF_UPDATE_SH, elsewhere.parent / "self_update.sh")
    answers = _answers(tmp_path, "1")
    proc, _ = _run(tmp_path, elsewhere, "--dir", str(inst), "--repo-url", str(up),
                   "--admin", "--model", "test-model", answers=answers, home=home)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert f"🔄 框架 {_short(old)} → {_short(new)}（已快进）" in out, out
    assert "来源：" in out and str(up) in out, out
    assert _git(inst, "rev-parse", "HEAD") == new


def test_latest_with_dirty_framework_warns_before_continuing(tmp_path):
    """选了 latest 但已跟踪文件脏 ⇒ 明确告警「继续用当前旧代码」，不静默。"""
    home = tmp_path / "home"
    up = _upstream(tmp_path)
    inst = _checkout(up, home / ".shepherd" / "shepherd-flow")
    (up / "README.md").write_text("framework v2\n", encoding="utf-8")
    _commit_all(up, "v2")
    (inst / "README.md").write_text("local edit\n", encoding="utf-8")
    elsewhere = _truncated_installer(tmp_path)
    shutil.copy2(SELF_UPDATE_SH, elsewhere.parent / "self_update.sh")
    answers = _answers(tmp_path, "1")

    proc, _ = _run(tmp_path, elsewhere, "--dir", str(inst),
                   "--admin", "--model", "test-model", answers=answers, home=home)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert "⚠️ 框架 未更新：工作区有 1 处已跟踪文件改动" in out, out
    assert "已选择「全部更新到最新」，但框架未更新" in out, out
    assert "本次继续用**当前检出**的代码" in out, out
    assert (inst / "README.md").read_text(encoding="utf-8") == "local edit\n"


# ══════════════════════════════════════════════════════════════════════
# A7 · curl | bash 形态：脚本不在检出内 ⇒ 只更新目录 + 提示，不 exec、不死循环
# ══════════════════════════════════════════════════════════════════════


def test_script_outside_checkout_updates_dir_but_never_execs(tmp_path):
    """正在跑的脚本不在 ``$INSTALL_DIR`` 内 ⇒ 更新目录 + 提示「从新目录重跑」，不 exec。"""
    up = _upstream(tmp_path)
    inst = _checkout(up, tmp_path / "inst")
    old = _git(inst, "rev-parse", "HEAD")
    (up / "README.md").write_text("framework v2\n", encoding="utf-8")
    new = _commit_all(up, "v2")
    elsewhere = _truncated_installer(tmp_path)     # 脚本来自别处（curl | bash 的临时文件）
    shutil.copy2(SELF_UPDATE_SH, elsewhere.parent / "self_update.sh")
    answers = _answers(tmp_path, "1")

    proc, _ = _run(tmp_path, elsewhere, "--dir", str(inst),
                   "--admin", "--model", "test-model", answers=answers)
    out = _out(proc)

    assert proc.returncode == 0, out
    assert f"🔄 框架 {_short(old)} → {_short(new)}（已快进）" in out, out
    assert "本次运行的脚本不在" in out and "不自动重跑" in out, out
    assert f"从新目录重跑: bash {inst}/scripts/install.sh" in out, out
    assert out.count("🐑 Shepherd 安装器 ·") == 1, f"不许 exec 重跑（脚本体只该起一次）: {out}"
    assert out.count("已装：框架") == 1, out
    assert _git(inst, "rev-parse", "HEAD") == new, "目录本身仍要被更新"


# ══════════════════════════════════════════════════════════════════════
# A8 · 用法错误：--update 的值不认识 ⇒ exit 2、零落盘
# ══════════════════════════════════════════════════════════════════════


def test_unknown_update_value_is_usage_error_before_any_stage(tmp_path):
    proc, home = _run(tmp_path, INSTALL_SH, "--dry-run", "--admin", "--model", "test-model",
                      "--update", "newest")
    out = _out(proc)

    assert proc.returncode == 2, out
    assert "--update" in out and "不认识" in out, out
    assert "用法错误（exit 2）" in out, out
    assert "▶ 1/9 prerequisites" not in out, "用法错误不该先跑阶段再报"
    assert not (home / ".shepherd").exists(), "用法错误却落了盘"
