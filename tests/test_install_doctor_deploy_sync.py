"""doctor D8 · 部署拷贝与仓库 commit 的一致性（「重启不生效」的静默坑）。

要抓的形态（卡片背景，实测）：systemd 的 `ExecStart` 指向**另一个**检出（独立
clone），而人改代码是在**本仓**里改 —— 重启不报错、日志正常、端口 200，唯一症状是
「新接口不存在」。这种漂移只能靠「两边 HEAD 对不对得上」发现，所以 doctor 必须主动报。

本文件覆盖卡片验收的四态：

  ① 一致（部署与仓库同 commit、但**不是同一路径**）⇒ OK + 「独立副本，更新后需同步」
  ② 落后一个提交 ⇒ WARN，**含两个短 sha** + 一条可复制的 fetch / merge --ff-only
  ③ 部署目录不是 git（无版本信息）⇒ WARN
  ④ `--repo` 显式给源仓库 ⇒ 按它比对（源仓库不在默认落点时也能判）

另外三条纪律落成断言：

  - **只 WARN，不改退出码**：以上每一例都断言 `returncode == 0`（doctor 只报不修）。
  - **只读**：判完前后部署目录与 unit 内容都不变（不 fetch、不 merge、不改 unit）。
  - **不越界**：同机上与本实例无关的 python 服务（dashboard / 定时脚本）不产生 D8 行。

红线：用例里不出现任何本机绝对路径 —— 全部在 tmp 上构造（`HOME` 隔离）。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_install_doctor import (  # noqa: E402
    _checkout_with_venv,
    _enable_link,
    _fake_bin,
    _healthy_world,
    _line,
    _out,
    _path_with,
    _run_doctor,
    _write_unit,
)

#: 用例里的项目名（部署拷贝与源仓库都叫它 —— D8 靠**同名**把两者对上）
PROJECT = "shepherd-flute"


# ══════════════════════════════════════════════════════════════════════
# 夹具 · fixtures
# ══════════════════════════════════════════════════════════════════════

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def _git(path: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True, env=_GIT_ENV
    )
    return proc.stdout.strip()


def _commit(path: Path, msg: str) -> str:
    """在检出里落一个真提交（有父提交才对得出「落后几个」）。"""
    (path / "version.txt").write_text(msg + "\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", msg)
    return _git(path, "rev-parse", "--short", "HEAD")


def _source_repo(path: Path, *, commits: int = 2) -> Path:
    """造源仓库（人改代码的那份）：``commits`` 个提交，分支名 ``main``。"""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True, capture_output=True, env=_GIT_ENV)
    for i in range(commits):
        _commit(path, f"commit-{i + 1}")
    _git(path, "branch", "-M", "main")
    return path


def _deploy_copy(src: Path, dest: Path, *, behind: int = 0) -> Path:
    """从源仓库 clone 一份「部署拷贝」（**独立副本**：有完整历史、自己的 .git）。

    ``behind=1`` ⇒ 停在上一个提交（= 「改了代码、重启还是旧行为」的那个形态）。
    clone 会把 origin 指回源仓库 ⇒ 两边**同名**，D8 才能把它们对上。
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "-q", str(src), str(dest)],
        check=True, capture_output=True, env=_GIT_ENV,
    )
    if behind:
        _git(dest, "checkout", "-q", f"HEAD~{behind}")
    return dest


def _plain_deploy_dir(path: Path) -> Path:
    """不是 git 的部署目录（tarball / 手工拷贝）：只有脚本，没有版本信息。"""
    path.mkdir(parents=True, exist_ok=True)
    (path / "server.py").write_text("# deployed without .git\n", encoding="utf-8")
    return path


def _python_exec(script: Path) -> str:
    """`python <脚本>` 形态的 ExecStart（D8 只认这一种，且不执行它）。"""
    return f"{sys.executable} {script}"


def _gateway_unit(unit_dir: Path, home: Path, shepherd_home: Path, script: Path) -> Path:
    """把本身份的网关单元改写成 `python <deploy>/server.py`（D8 的判据对象）。"""
    return _write_unit(
        unit_dir,
        "shepherd-listener.service",
        "demo",
        home,
        shepherd_home=shepherd_home,
        exec_start=_python_exec(script),
    )


def _doctor(tmp_path: Path, home: Path, unit_dir: Path, *args: str):
    checkout = tmp_path / "checkout"
    if not checkout.exists():
        checkout = _checkout_with_venv(tmp_path, name="checkout")
    return _run_doctor(
        tmp_path,
        "--profile", "demo",
        "--dir", checkout,
        "--unit-dir", unit_dir,
        *args,
        home=home,
        extra_env=_path_with(_fake_bin(tmp_path, systemctl="inactive", journal="")),
    )


def _d8_lines(proc: subprocess.CompletedProcess) -> list[str]:
    return [ln for ln in _out(proc).splitlines() if " D8 部署与仓库 " in ln]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ══════════════════════════════════════════════════════════════════════
# ① 一致 ⇒ OK（两个路径不同 ⇒ 附「独立副本」提示）
# ══════════════════════════════════════════════════════════════════════


def test_matching_deploy_and_repo_are_ok_with_copy_hint(tmp_path):
    """部署拷贝与源仓库同 commit ⇒ OK，并说明两者是**独立副本**（更新后需同步）。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    src = _source_repo(home / PROJECT)
    deploy = _deploy_copy(src, home / f".{PROJECT}" / "app")
    _gateway_unit(unit_dir, home, shepherd_home, deploy / "server.py")

    proc, _ = _doctor(tmp_path, home, unit_dir)
    line = _line(proc, "D8 部署与仓库")

    assert line.startswith("[OK]"), line
    assert "同版本" in line
    assert _git(deploy, "rev-parse", "--short", "HEAD") in line
    # 两点都要被看见：同版本，但**不是同一份拷贝**
    assert "独立副本" in line and "更新后需同步" in line
    assert proc.returncode == 0, _out(proc)


# ══════════════════════════════════════════════════════════════════════
# ② 落后一个提交 ⇒ WARN（两个短 sha + 可复制修法）
# ══════════════════════════════════════════════════════════════════════


def test_deploy_behind_one_commit_warns_with_both_shas(tmp_path):
    """落后一个提交 ⇒ WARN「落后 1 个提交（部署 a ≠ 仓库 b）—— 重启不会生效」。

    这是本卡要抓的**那个**静默坑：只改仓库、不更新部署拷贝，重启后行为不变。
    """
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    src = _source_repo(home / PROJECT)
    deploy = _deploy_copy(src, home / f".{PROJECT}" / "app", behind=1)
    _gateway_unit(unit_dir, home, shepherd_home, deploy / "server.py")

    deploy_sha = _git(deploy, "rev-parse", "--short", "HEAD")
    repo_sha = _git(src, "rev-parse", "--short", "HEAD")

    before = _snapshot_tree(deploy)
    proc, _ = _doctor(tmp_path, home, unit_dir)
    out = _out(proc)
    line = _line(proc, "D8 部署与仓库")

    assert line.startswith("[WARN]"), line
    assert "落后 1 个提交" in line
    assert deploy_sha in line and repo_sha in line      # 两个短 sha 都在
    assert "重启不会生效" in line
    assert "独立副本" in line                            # 不同路径 ⇒ 同步提示
    # 一条可复制的修法（fetch + merge --ff-only），且**不改退出码**
    assert "merge --ff-only" in out and "fetch" in out
    assert proc.returncode == 0, out
    # 只读：doctor 不许自己 fetch / merge
    assert _snapshot_tree(deploy) == before


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int, int]]:
    snap: dict[str, tuple[str, int, int]] = {}
    for p in sorted(root.rglob("*")):
        st = p.lstat()
        rel = str(p.relative_to(root))
        if p.is_dir():
            snap[rel] = ("dir", st.st_mtime_ns, 0)
        else:
            snap[rel] = (hashlib.sha256(p.read_bytes()).hexdigest(), st.st_mtime_ns, st.st_size)
    return snap


# ══════════════════════════════════════════════════════════════════════
# ③ 部署目录不是 git ⇒ WARN（无版本信息）
# ══════════════════════════════════════════════════════════════════════


def test_non_git_deploy_dir_warns_no_version_info(tmp_path):
    """部署目录（及上层）没有 `.git` ⇒ WARN「无版本信息，无法确认跑的是哪份代码」。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    deploy = _plain_deploy_dir(home / "plain-deploy")
    _gateway_unit(unit_dir, home, shepherd_home, deploy / "server.py")

    proc, _ = _doctor(tmp_path, home, unit_dir)
    line = _line(proc, "D8 部署与仓库")

    assert line.startswith("[WARN]"), line
    assert "部署目录无版本信息" in line
    assert "无法确认跑的是哪份代码" in line
    assert proc.returncode == 0, _out(proc)


# ══════════════════════════════════════════════════════════════════════
# ④ `--repo` 显式给源仓库 ⇒ 源仓库不在默认落点也能比
# ══════════════════════════════════════════════════════════════════════


def test_explicit_repo_flag_compares_against_it(tmp_path):
    """源仓库放在 `$HOME/<名>` 之外 ⇒ 默认「无从比对」；`--repo` 给了就照它比。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    src = _source_repo(home / "work" / "refs" / PROJECT)   # 不在默认落点
    deploy = _deploy_copy(src, home / f".{PROJECT}" / "app", behind=1)
    _gateway_unit(unit_dir, home, shepherd_home, deploy / "server.py")

    plain, _ = _doctor(tmp_path, home, unit_dir)
    line = _line(plain, "D8 部署与仓库")
    assert line.startswith("[OK]"), line
    assert "未找到同名仓库副本" in line

    proc, _ = _doctor(tmp_path, home, unit_dir, "--repo", str(src))
    line = _line(proc, "D8 部署与仓库")
    assert line.startswith("[WARN]"), line
    assert "落后 1 个提交" in line
    assert _git(deploy, "rev-parse", "--short", "HEAD") in line
    assert _git(src, "rev-parse", "--short", "HEAD") in line
    assert proc.returncode == 0, _out(proc)


# ══════════════════════════════════════════════════════════════════════
# 范围纪律：同一部署目录只报一次；无关服务不报
# ══════════════════════════════════════════════════════════════════════


def test_same_deploy_dir_is_reported_once_and_unrelated_services_are_ignored(tmp_path):
    """多身份网关常指向同一份拷贝 ⇒ 只报一行；无关的 python 服务不产生 D8 行。

    反例（不报）：dashboard / 定时脚本跑的是自己的脚本、不是本实例的部署拷贝 ——
    doctor 不是全机体检，别把别人的服务判成「本实例漂移」。
    """
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    src = _source_repo(home / PROJECT)
    deploy = _deploy_copy(src, home / f".{PROJECT}" / "app", behind=1)
    _gateway_unit(unit_dir, home, shepherd_home, deploy / "server.py")

    # 第二个身份也跑同一份拷贝（同路径 ⇒ 去重，只报一次）
    _write_unit(
        unit_dir, "shepherd-other-gateway.service", "other", home,
        shepherd_home=shepherd_home, exec_start=_python_exec(deploy / "server.py"),
    )
    # 与本实例无关的 python 服务（非 git、无同名仓库）
    unrelated = _plain_deploy_dir(home / "elsewhere" / "dashboard")
    _write_unit(
        unit_dir, "demo-dashboard.service", "dashboard", home,
        exec_start=_python_exec(unrelated / "server.py"),
    )

    proc, _ = _doctor(tmp_path, home, unit_dir)
    lines = _d8_lines(proc)

    assert len(lines) == 1, "\n".join(lines)
    assert lines[0].startswith("[WARN]"), lines[0]
    assert "demo-dashboard" not in lines[0]
    assert proc.returncode == 0, _out(proc)


def test_enable_link_and_gateway_unit_are_untouched(tmp_path):
    """D8 只读、只报：判完 unit 内容与 enable 痕迹都不变（不自动改 unit）。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    src = _source_repo(home / PROJECT)
    deploy = _deploy_copy(src, home / f".{PROJECT}" / "app", behind=1)
    unit = _gateway_unit(unit_dir, home, shepherd_home, deploy / "server.py")
    _enable_link(unit_dir, unit.name)
    before = _digest(unit)

    proc, _ = _doctor(tmp_path, home, unit_dir)
    assert _line(proc, "D8 部署与仓库").startswith("[WARN]")
    assert _digest(unit) == before
