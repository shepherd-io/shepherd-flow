"""安装器人格骨架 · Installer persona skeleton (issue #140).

判据：

  P1 —— 框架默认管理员（`FRAMEWORK_DEFAULT_PROFILE` / `muyangren`）**不生成**人格骨架；
        已有 `SOUL.md` / `soul.md` 不删不改（幂等，尊重人工内容）。
  P2 —— 操作者显式声明的普通 profile 生成规范大写 `SOUL.md`（不并生小写 `soul.md`）。
  P3 —— 占位文本按安装语言切换：`lang_is_en` ⇒ 英文，否则中文；输出消息走 `sayf` 双语。
  P4 —— 重复执行不覆盖已有文件；历史小写 `soul.md` 也算「已有」⇒ 不生成大写文件把它顶掉。
  P5 —— 生成逻辑里不再写小写 `soul.md`（静态护栏）。
  P6 —— `--dry-run` 口径不变：只印计划、不落任何文件。

分层：从 `install.sh` 取出 `stage_profile()` / `sayf()` / `lang_is_en()` 原文，
配 stub 解释器（不建 venv、不联网）**真跑**函数体 —— 判据对象是安装器本体，不是重写。

Design: docs/design/configuration.md（安装九阶段与身份语义）
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from shepherd.security import roles

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"
CJK = re.compile(r"[\u4e00-\u9fff]")


# ══════════════════════════════════════════════════════════════════════
# 取函数 · extract（判据对象 = 安装器里**同一份**实现）
# ══════════════════════════════════════════════════════════════════════


def _extract_function(src: str, name: str) -> str:
    lines = src.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if re.match(rf"^{re.escape(name)}\(\)\s*\{{", line)),
        None,
    )
    assert start is not None, f"install.sh 里找不到函数 {name}（判据失去对象）"
    body = [lines[start]]
    if lines[start].rstrip().endswith("}"):
        return "\n".join(body)
    for line in lines[start + 1:]:
        body.append(line)
        if line.rstrip() == "}":
            return "\n".join(body)
    raise AssertionError(f"函数 {name} 未闭合（取函数失败）")


SRC = INSTALL_SH.read_text(encoding="utf-8")
STAGE_PROFILE = _extract_function(SRC, "stage_profile")
SAYF = _extract_function(SRC, "sayf")
LANG_IS_EN = _extract_function(SRC, "lang_is_en")
_DEFAULT_PROFILE_MATCH = re.search(r'^FRAMEWORK_DEFAULT_PROFILE="([^"]+)"', SRC, re.M)
assert _DEFAULT_PROFILE_MATCH is not None, "install.sh 里找不到 FRAMEWORK_DEFAULT_PROFILE"
FRAMEWORK_DEFAULT_PROFILE = _DEFAULT_PROFILE_MATCH.group(1)


def _stub(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _run_stage_profile(
    tmp_path: Path,
    *,
    profile: str,
    name: str,
    lang: str = "zh",
    admin: int = 0,
    dry_run: int = 0,
    pre_soul: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess, Path]:
    """在隔离 SHEPHERD_HOME 里真跑 ``stage_profile()``（stub 解释器，离线）。"""
    venv = tmp_path / "venv"
    _stub(
        venv / "bin" / "shepherd",
        """
case "$1 $2" in
  "profile create")
    mkdir -p "$SHEPHERD_HOME/profiles/$3"
    printf 'profile:\\n  id: %s\\n' "$3" \
      > "$SHEPHERD_HOME/profiles/$3/profile.yaml"
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
""",
    )
    venv_py = _stub(venv / "bin" / "python", "exit 0")

    shepard_home = tmp_path / "shepherd-home"
    pdir = shepard_home / "profiles" / profile
    if pre_soul is not None:
        pdir.mkdir(parents=True, exist_ok=True)
        for filename, content in pre_soul.items():
            (pdir / filename).write_text(content, encoding="utf-8")

    script = "\n".join(
        [
            "set -uo pipefail",
            f"INSTALL_LANG={lang}",
            LANG_IS_EN,
            SAYF,
            'say() { printf "%s\\n" "$1"; }',
            'dry_skip() { printf "   [dry-run] Will %s\\n" "${2:-$1}"; }',
            'run() { local _l="$1"; shift; "$@"; }',
            "env_skeleton_align() { :; }",
            f"SHEPHERD_HOME={shepard_home}",
            f"VENV={venv}",
            f"VENV_PY={venv_py}",
            f"PROFILE={profile}",
            f"NAME={name}",
            "MODEL=test-model",
            f"ADMIN={admin}",
            f"DRY_RUN={dry_run}",
            "SKIP_PROFILE=0",
            f"FRAMEWORK_DEFAULT_PROFILE={FRAMEWORK_DEFAULT_PROFILE}",
            f"LOG={tmp_path / 'install.log'}",
            STAGE_PROFILE,
            "stage_profile",
        ]
    )
    proc = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return proc, pdir


# ══════════════════════════════════════════════════════════════════════
# P1 · 默认管理员不生成人格骨架
# ══════════════════════════════════════════════════════════════════════


def test_framework_default_profile_creates_no_persona_skeleton(tmp_path):
    """默认管理员分支：不创建 `SOUL.md` / `soul.md`，也不打印「已生成」。"""
    proc, pdir = _run_stage_profile(
        tmp_path,
        profile=FRAMEWORK_DEFAULT_PROFILE,
        name="牧羊人",
        admin=1,
        lang="zh",
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert (pdir / "profile.yaml").exists(), "前置被破坏：profile 没建出来"
    assert not (pdir / "SOUL.md").exists(), f"默认管理员竟生成了 SOUL.md: {out}"
    assert not (pdir / "soul.md").exists(), f"默认管理员竟生成了 soul.md: {out}"
    assert "人格骨架" not in out and "Persona skeleton" not in out, out


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_admin_existing_soul_files_are_left_untouched(tmp_path, lang):
    """默认管理员已有 `SOUL.md` / 历史 `soul.md` ⇒ 不删、不改。"""
    originals = {"SOUL.md": "# 我的管理员人格\n", "soul.md": "# 历史人格\n"}
    proc, pdir = _run_stage_profile(
        tmp_path,
        profile=FRAMEWORK_DEFAULT_PROFILE,
        name="牧羊人",
        admin=1,
        lang=lang,
        pre_soul=originals,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    for filename, content in originals.items():
        assert (pdir / filename).read_text(encoding="utf-8") == content


# ══════════════════════════════════════════════════════════════════════
# P2 / P3 · 普通 profile 生成规范名 SOUL.md，zh/en 文本正确
# ══════════════════════════════════════════════════════════════════════


def test_regular_profile_generates_uppercase_soul_zh(tmp_path):
    proc, pdir = _run_stage_profile(
        tmp_path, profile="demo", name="Demo", lang="zh"
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    soul = pdir / "SOUL.md"
    assert soul.exists(), f"普通 profile 没生成 SOUL.md: {out}"
    assert not (pdir / "soul.md").exists(), "同时生成了小写 soul.md（并生两份）"
    text = soul.read_text(encoding="utf-8")
    assert "# Demo" in text
    assert "档案 ID：demo" in text
    assert "角色：待补充" in text
    assert "人格骨架" in text
    assert "已生成人格骨架" in out


def test_regular_profile_generates_uppercase_soul_en(tmp_path):
    proc, pdir = _run_stage_profile(
        tmp_path, profile="demo", name="Demo", lang="en"
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    soul = pdir / "SOUL.md"
    assert soul.exists(), f"普通 profile 没生成 SOUL.md: {out}"
    assert not (pdir / "soul.md").exists(), "同时生成了小写 soul.md（并生两份）"
    text = soul.read_text(encoding="utf-8")
    assert "# Demo" in text
    assert "Persona skeleton" in text
    assert "Profile ID: demo" in text
    assert "Role: to be filled in" in text
    assert not CJK.search(text), f"英文骨架里出现中文: {text}"
    assert "Persona skeleton generated" in out
    assert "人格骨架" not in out, f"英文输出的消息行仍带中文: {out}"


# ══════════════════════════════════════════════════════════════════════
# P4 · 幂等 / 历史文件不遮蔽
# ══════════════════════════════════════════════════════════════════════


def test_existing_soul_is_not_overwritten_on_rerun(tmp_path):
    """重复执行不覆盖既有 `SOUL.md`（逐字节不变），也不再报「已生成」。"""
    custom = "# 人工写的人格\n\n- 角色：团长\n"
    proc, pdir = _run_stage_profile(
        tmp_path, profile="demo", name="Demo", lang="zh", pre_soul={"SOUL.md": custom}
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert (pdir / "SOUL.md").read_text(encoding="utf-8") == custom
    assert not (pdir / "soul.md").exists()
    assert "已生成人格骨架" not in out

    again, _ = _run_stage_profile(
        tmp_path, profile="demo", name="Demo", lang="zh", pre_soul={"SOUL.md": custom}
    )
    assert again.returncode == 0
    assert (pdir / "SOUL.md").read_text(encoding="utf-8") == custom


def test_legacy_lowercase_soul_is_not_shadowed_by_new_uppercase(tmp_path):
    """历史小写 `soul.md` 已存在 ⇒ 不再生成大写 `SOUL.md`（否则 kernel 大写优先会顶掉人工内容）。"""
    custom = "# 老版本人工人格\n"
    proc, pdir = _run_stage_profile(
        tmp_path, profile="demo", name="Demo", lang="zh", pre_soul={"soul.md": custom}
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert not (pdir / "SOUL.md").exists(), "历史 soul.md 在场时又生成了 SOUL.md"
    assert (pdir / "soul.md").read_text(encoding="utf-8") == custom


# ══════════════════════════════════════════════════════════════════════
# P5 · 静态护栏：生成逻辑不写小写 soul.md
# ══════════════════════════════════════════════════════════════════════


def test_generation_logic_writes_only_canonical_uppercase_name():
    """从 `stage_profile()` 里抠出 soul 生成块：写目标只能是 `SOUL.md`。"""
    start = STAGE_PROFILE.index("人格骨架：")
    block = STAGE_PROFILE[start:]
    # 写目标的赋值必须是规范大写名；不得把小写名字重新接成生成目标
    assert re.search(r'local soul="\$pdir/SOUL\.md"', block), block
    assert not re.search(r'>\s*"[^"]*soul\.md"', block), block
    assert not re.search(r'soul="\$pdir/soul\.md"', block), block


# ══════════════════════════════════════════════════════════════════════
# P6 · --dry-run 口径不变
# ══════════════════════════════════════════════════════════════════════


def test_dry_run_plans_only_and_writes_nothing(tmp_path):
    proc, pdir = _run_stage_profile(
        tmp_path, profile="demo", name="Demo", lang="zh", dry_run=1
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "[dry-run]" in out
    assert not (pdir / "SOUL.md").exists()
    assert not (pdir / "profile.env").exists()


def test_installer_default_profile_constant_matches_roles():
    """行为断言：bash 侧默认身份常量与 Python 单一真源一致（不为本卡改语义）。"""
    assert FRAMEWORK_DEFAULT_PROFILE == roles.DEFAULT_PROFILE_ID
