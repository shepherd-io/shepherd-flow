"""doctor 输出的语言收口 · the diagnostic path speaks the selected language.

Issue #10（``doctor: finish the English diagnostic output``）：安装器其余路径已随
PR #9 默认英文，``doctor`` 仍是中文。本文件钉三件事：

1. **英文输出不含 CJK** —— ``--lang en doctor`` 的 stdout+stderr 一个中日韩字都不能有
   （``[OK]/[WARN]/[FAIL]`` 行、``fix:`` 行、收尾合计与结论行都算）。
2. **中文输出不变** —— ``--lang zh doctor`` 仍是「自检 / 合计 / 结论」那套措辞。
3. **退出码与语言无关** —— 同一环境两种语言必须给出同一个 exit code（D12 契约）。

另加一条**源码级守卫**：doctor 段里每个含中文的字面量都必须走 ``bi "<中文>" "<英文>"``
（嵌入式 Python 片段与日志匹配正则除外）。反过来，新增一条中文却忘了英文译文 ⇒ 红，
不必等某个冷门分支被跑到才发现。

夹具与其它 doctor 用例同构：隔离 ``HOME`` / ``SHEPHERD_HOME`` + 临时 ``--unit-dir``，
不碰真机 ``~/.config/systemd/user``，不碰真 ``$SHEPHERD_HOME``。
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"

#: CJK 统一表意文字（输出里一个都不许有）
CJK = re.compile(r"[\u4e00-\u9fff]")
#: 行首标记（D12 的机器可读契约）
LINE_MARK = re.compile(r"^\[(OK|WARN|FAIL)\] ")


def _run(
    root: Path,
    *args: "str | Path",
    lang: str,
    home: Path | None = None,
    timeout: int = 240,
) -> subprocess.CompletedProcess:
    """在**隔离 HOME** 里真跑 ``install.sh --lang <lang> doctor``。"""
    home = home or (root / "home")
    home.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "HOME": str(home),
        "SHEPHERD_HOME": str(home / ".shepherd"),
        "SHEPHERD_INSTALL_LANG": lang,
    }
    env.pop("SHEPHERD_PROFILE", None)
    for key in ("SHEPHERD_UV_URL", "SHEPHERD_UV_SHA256", "SHEPHERD_UV_MIRROR"):
        env.pop(key, None)
    return subprocess.run(
        ["bash", str(INSTALL_SH), "--lang", lang, "doctor", *[str(a) for a in args]],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        cwd=str(root),
        timeout=timeout,
    )


def _out(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout + proc.stderr


def _bare_root(tmp_path: Path) -> Path:
    """一个「什么都没有」的落点：无 venv、无 profile、无单元。

    形态固定 ⇒ 输出里没有网络探测（G 段因「无框架解释器」直接降级），用例可离线重复。
    """
    root = tmp_path / "root"
    (root / "units").mkdir(parents=True)
    return root


def test_english_doctor_output_has_no_cjk(tmp_path):
    """``--lang en doctor``：一个中日韩字都不许有（含 stderr 的提示）。"""
    root = _bare_root(tmp_path)
    proc = _run(root, "--unit-dir", root / "units", lang="en")
    out = _out(proc)
    offenders = [ln for ln in out.splitlines() if CJK.search(ln)]
    assert not offenders, "英文 doctor 输出里仍有中文：\n" + "\n".join(offenders[:10])
    # 别让「什么都没有」变成「什么都没检查」：输出必须真的是一份 doctor 报告
    assert any(LINE_MARK.match(ln) for ln in out.splitlines()), out[:400]


def test_english_doctor_keeps_machine_readable_parts(tmp_path):
    """英文下仍保留：行首 [OK]/[WARN]/[FAIL]、检查项 ID、修复行、合计与结论行。"""
    root = _bare_root(tmp_path)
    proc = _run(root, "--unit-dir", root / "units", lang="en")
    out = _out(proc)
    marked = [ln for ln in out.splitlines() if LINE_MARK.match(ln)]
    assert marked, out[:400]
    # 检查项 ID 是机器可读契约的一部分（按分层 A…H）
    for item in ("A1 git", "B1 checkout", "C1 profile.yaml", "D1 unit", "F1 databases"):
        assert any(f" {item} " in ln for ln in marked), (item, marked[:5])
    # 收尾：合计行 + 结论行（英文措辞）
    assert re.search(r"^— total: \d+ FAIL · \d+ WARN", out, re.M), out[-400:]
    assert re.search(r"^🩺 verdict: ", out, re.M), out[-400:]
    # 有非 OK 项 ⇒ 必须有可复制的修复行（D12）
    if any("FAIL" in ln or "WARN" in ln for ln in marked):
        assert "fix: " in out, out[-600:]


def test_chinese_doctor_output_stays_chinese(tmp_path):
    """``--lang zh doctor``：中文措辞与合计/结论行不变。"""
    root = _bare_root(tmp_path)
    proc = _run(root, "--unit-dir", root / "units", lang="zh")
    out = _out(proc)
    assert "自检（只读 · 不自动修）" in out, out[:400]
    assert re.search(r"^— 合计: \d+ FAIL · \d+ WARN", out, re.M), out[-400:]
    assert "🩺 结论: " in out, out[-400:]
    assert "A2 系统 python3" in out or "A1 git" in out, out[:600]
    assert CJK.search(out), "中文模式的输出里没有中文 —— 语言开关失效了"


def test_doctor_exit_code_is_language_independent(tmp_path):
    """同一环境两种语言 ⇒ 同一个 exit code（语言只影响措辞，不影响判据）。"""
    root = _bare_root(tmp_path)
    zh = _run(root, "--unit-dir", root / "units", lang="zh", home=tmp_path / "home-zh")
    en = _run(root, "--unit-dir", root / "units", lang="en", home=tmp_path / "home-en")
    assert zh.returncode == en.returncode, (zh.returncode, en.returncode, _out(en)[-400:])


# ══════════════════════════════════════════════════════════════════════
# 源码级守卫 · 新增中文而不给英文译文 ⇒ 红
# ══════════════════════════════════════════════════════════════════════


def _doctor_region() -> list[tuple[int, str]]:
    """``doctor_main()`` 的函数体（1-based 行号 + 行文本）。"""
    lines = INSTALL_SH.read_text(encoding="utf-8").splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("doctor_main() {"))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "}")
    return [(i + 1, lines[i]) for i in range(start, end + 1)]


def _embedded_python_lines(region: list[tuple[int, str]]) -> set[int]:
    """``python -c '…'`` 内嵌片段的行号（起于 ``-c '``、止于行首 ``'``）。

    这些行里的中文是 **Python 源码**（按 ``sys.argv`` 里的语言分支输出），
    不能套 ``$(bi …)``（bash 层是单引号，不展开命令替换）。
    """
    inside: set[int] = set()
    open_block = False
    for lineno, line in region:
        if not open_block and "-c '" in line:
            open_block = True
            inside.add(lineno)
            continue
        if open_block:
            inside.add(lineno)
            if line.startswith("'") or line.lstrip().startswith("' "):
                open_block = False
    return inside


def test_doctor_strings_are_bilingual():
    """doctor 段每个含中文的字面量都必须有英文译文（``bi "中文" "English"``）。"""
    region = _doctor_region()
    embedded = _embedded_python_lines(region)
    offenders = []
    for lineno, line in region:
        if lineno in embedded:
            continue
        # 行尾注释不是文案（`… ;;   # 说明`），连整行注释一起剥掉再看
        code = re.sub(r"\s+#.*$", "", line)
        if not CJK.search(code):
            continue
        # 日志匹配正则（grep -E 的图案）不是文案，留着中文才能匹配中文日志
        if "grep " in code:
            continue
        if "$(bi \"" not in code and "$(bi '" not in code:
            offenders.append((lineno, line.strip()))
    assert not offenders, "doctor 段有中文没有英文译文（缺 bi() 包装）：\n" + "\n".join(
        f"  line {no}: {txt[:140]}" for no, txt in offenders[:10]
    )
