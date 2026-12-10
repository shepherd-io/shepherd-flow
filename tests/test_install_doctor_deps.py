"""doctor · 运行期依赖闭包（A10 / A11 / A11b）与 `doctor --deps`。

背景 · Background
-----------------
GitHub issue #16 的四个问题里，第 3、4 条落在 doctor 上：

  · 发布包只承诺**运行期**依赖，doc 里却写着「待评审（未实现）」；
  · doctor 的 A10 只查 ``uv-cache`` **目录是否存在**，不查依赖到底能不能 ``import``。

后果是「装完（或手工卸掉一个包后）依赖其实不齐，而 doctor 一路绿灯」。
本文件钉住补上的判据与它的分级契约：

  · A10 离线依赖：cache 目录在 ⇒ **OK**；不在 / 没记录 ⇒ **WARN**（永不 FAIL）；
  · A11 依赖闭包：逐个 ``import`` 运行期顶层包，**任一失败 ⇒ FAIL** 并给可复制的修法；
  · A11b 依赖一致性：``uv pip check``；不通过 ⇒ **WARN**（元数据级信号，不是导入级硬失败）；
  · 解释器取不到 ⇒ **WARN「取不到」**（不判、不猜，也不 FAIL：还没装的东西不算坏）；
  · ``doctor --deps`` 只跑这三条，是全量 doctor 的**收口视图**（同一份实现）；
  · 英文输出零 CJK（doctor 的语言契约由 ``test_install_doctor_lang.py`` 总揽，这里只钉
    A10/A11/A11b 这几行）。

分层 · Layers
-------------
E2E 用例真跑 ``bash scripts/install.sh doctor --deps``（隔离 ``HOME`` / ``SHEPHERD_HOME``
+ 临时 ``--dir``），判的是**真输出行与退出码**；另有两条源码级守卫：

  · ``BUNDLE_IMPORT_NAMES`` 必须与 pyproject 的运行期依赖**逐位对应**（清单改了、导入名
    没改 ⇒ 红，而不是等某个包从没被 import 过才发现）；
  · ``doctor_deps_imports`` 必须被 ``doctor_main`` **调用**（本仓的老问题：模块做完了、
    测试全绿、但没人调用）。

跑法 · How to run
-----------------
``pytest tests/test_install_doctor_deps.py -q``
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import sysconfig
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"
PYPROJECT = REPO_ROOT / "pyproject.toml"

#: 行首标记（D12 的机器可读契约）
LINE_MARK = ("[OK]", "[WARN]", "[FAIL]")

#: 运行期依赖的**导入名**（与 pyproject 的发行名逐位对应：pyyaml → yaml、lark-oapi → lark_oapi）
IMPORT_NAMES = ("httpx", "lark_oapi", "yaml", "requests", "websockets", "croniter", "aiohttp")

LABEL_CACHE = "A10 离线依赖"
LABEL_IMPORTS = "A11 依赖闭包"
LABEL_PIPCHECK = "A11b 依赖一致性"


# ══════════════════════════════════════════════════════════════════════
# 夹具 · fixtures
# ══════════════════════════════════════════════════════════════════════


def _installer_text() -> str:
    return INSTALL_SH.read_text(encoding="utf-8")


def _declared_import_names() -> list[str]:
    """install.sh 里 ``BUNDLE_IMPORT_NAMES`` 的取值（单一真源）。"""
    for line in _installer_text().splitlines():
        if line.startswith("BUNDLE_IMPORT_NAMES="):
            raw = line.split("=", 1)[1].strip().strip("'\"")
            return raw.split()
    raise AssertionError("install.sh 里没有 BUNDLE_IMPORT_NAMES")


def _run_deps(
    root: Path,
    checkout: Path,
    *,
    home: Path,
    lang: str = "zh",
    extra_args: tuple[str, ...] = (),
    timeout: int = 180,
) -> subprocess.CompletedProcess:
    """在**隔离 HOME** 里真跑 ``install.sh --lang <lang> doctor --deps --dir <checkout>``。"""
    env = {
        **os.environ,
        "HOME": str(home),
        "SHEPHERD_HOME": str(home / ".shepherd"),
        "SHEPHERD_INSTALL_LANG": lang,
    }
    env.pop("SHEPHERD_PROFILE", None)
    for key in ("SHEPHERD_UV_URL", "SHEPHERD_UV_SHA256", "SHEPHERD_UV_MIRROR", "SHEPHERD_BUNDLE"):
        env.pop(key, None)
    return subprocess.run(
        [
            "bash",
            str(INSTALL_SH),
            "--lang",
            lang,
            "doctor",
            "--deps",
            "--dir",
            str(checkout),
            *extra_args,
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        cwd=str(root),
        timeout=timeout,
    )


def _out(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout + proc.stderr


def _line(proc: subprocess.CompletedProcess, label: str) -> str:
    """取某个检查项那一行（找不到 ⇒ 当场报错，免得断言悄悄放过）。"""
    for ln in _out(proc).splitlines():
        if ln.startswith(LINE_MARK) and f" {label} " in ln:
            return ln
    raise AssertionError(f"输出里没有检查项 {label!r}:\n{_out(proc)}")


def _verdict(proc: subprocess.CompletedProcess, label: str) -> str:
    return _line(proc, label).split("]", 1)[0].lstrip("[")


# ── 世界构造 ─────────────────────────────────────────────────────────


def _stub_env(root: Path, blocked: tuple[str, ...]) -> Path:
    """7 个运行期顶层包的**替身**。

    为什么要替身而不是用本机真包：本机 / CI 的解释器里装没装齐由环境决定，用例要么
    依赖环境（红得莫名其妙），要么只断言字符串（判据空转）。替身让「导入成不成」变成
    用例可控的输入；``blocked`` 里的包用**抛 ImportError 的替身**顶掉 —— 即便真包装着，
    PYTHONPATH 上的替身也先命中（这正是「手工卸掉一个包」的等价形态）。
    """
    stubs = root / "stubs"
    stubs.mkdir(parents=True, exist_ok=True)
    for name in _declared_import_names():
        if name in blocked:
            (stubs / f"{name}.py").write_text(
                f"raise ImportError('simulated: {name} was uninstalled')\n", encoding="utf-8"
            )
        else:
            (stubs / f"{name}.py").write_text(f"VALUE = {name!r}\n", encoding="utf-8")
    return stubs


def _fake_venv(checkout: Path, stubs: Path | None) -> Path:
    """``<检出>/.venv/bin/python``：转调本测试解释器（可加 PYTHONPATH 替身层）。

    与 ``test_install_doctor._checkout_with_venv`` 同构的做法 —— 只造「形态」，
    不动真机 venv，也不往本仓 ``.venv`` 里写任何东西。

    ⚠️ 裸软链**不够**：venv 探测以 ``argv[0]`` 所在目录为准，缺 ``pyvenv.cfg`` 与
    ``lib/pythonX.Y/site-packages`` 时解释器退回 base 前缀 ⇒ 真装的包全部 ``ModuleNotFoundError``
    （实测：判据于是对所有包报 FAIL，与真环境读数相反）。
    """
    venv = checkout / ".venv"
    venv_py = venv / "bin" / "python"
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    if stubs is not None:
        venv_py.write_text(
            "#!/bin/sh\n"
            f'PYTHONPATH="{stubs}${{PYTHONPATH:+:$PYTHONPATH}}" exec "{sys.executable}" "$@"\n',
            encoding="utf-8",
        )
        venv_py.chmod(0o755)
        return venv_py
    venv_py.symlink_to(sys.executable)
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    site = venv / "lib" / ver / "site-packages"
    site.parent.mkdir(parents=True, exist_ok=True)
    site.symlink_to(sysconfig.get_paths()["purelib"])
    (venv / "pyvenv.cfg").write_text(
        f"home = {Path(os.path.realpath(sys.executable)).parent}\n"
        "include-system-site-packages = false\n"
        f"version = {sys.version.split()[0]}\n",
        encoding="utf-8",
    )
    return venv_py


def _fake_uv(root: Path, mode: str) -> Path | None:
    """假 uv：``ok`` ⇒ pip check 通过；``drift`` ⇒ 报版本不兼容（退出码 1）。"""
    if mode == "absent":
        return None
    uv = root / "uv"
    if mode == "ok":
        body = (
            'echo "Checked 7 packages in 3ms"\n'
            'echo "All installed packages are compatible"\n'
            "exit 0\n"
        )
    elif mode == "drift":
        body = (
            'echo "The package `requests` requires `urllib3>=1.21.1,<3`, but 1.0.0 is installed"\n'
            "exit 1\n"
        )
    else:  # pragma: no cover - 防御：拼错的模式不许静默变成「通过」
        raise AssertionError(f"unknown uv mode {mode!r}")
    uv.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    uv.chmod(0o755)
    return uv


def _world(
    tmp_path: Path,
    *,
    blocked: tuple[str, ...] = (),
    cache_present: bool = True,
    uv_mode: str = "ok",
    with_venv: bool = True,
    with_install_json: bool = True,
) -> tuple[Path, Path, Path]:
    """造一个「实例」：检出 + 假 venv + install.json + （可选）uv cache。

    返回 ``(root, home, checkout)``。**不碰**真机 ``$SHEPHERD_HOME`` 与真 venv。
    """
    root = tmp_path / "root"
    home = root / "home"
    shepherd_home = home / ".shepherd"
    checkout = root / "checkout"
    shepherd_home.mkdir(parents=True, exist_ok=True)
    checkout.mkdir(parents=True, exist_ok=True)

    stubs = _stub_env(root, blocked)
    if with_venv:
        _fake_venv(checkout, stubs)

    cache_dir = shepherd_home / "tools" / "uv-cache"
    if cache_present:
        cache_dir.mkdir(parents=True, exist_ok=True)

    uv = _fake_uv(root, uv_mode)
    if with_install_json:
        (shepherd_home / "install.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "runtime": "bundled",
                    "python": {
                        "version": "3.14.7",
                        "path": str(shepherd_home / "tools" / "python-3.14.7-linux-x64" / "bin" / "python3"),
                    },
                    "uv": {"version": "0.12.3", "path": str(uv) if uv else ""},
                    "venv": {
                        "path": str(checkout / ".venv"),
                        "python": str(checkout / ".venv" / "bin" / "python"),
                    },
                    "uv_cache": str(cache_dir),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    return root, home, checkout


# ══════════════════════════════════════════════════════════════════════
# 三态 · 全绿 / 缺包 FAIL / 缺 cache WARN
# ══════════════════════════════════════════════════════════════════════


def test_deps_all_green_when_closure_is_complete(tmp_path):
    """cache 在 + 7 个包都能导入 + pip check 通过 ⇒ 三条全 OK，退出码 0。"""
    root, home, checkout = _world(tmp_path)
    proc = _run_deps(root, checkout, home=home)
    out = _out(proc)
    assert proc.returncode == 0, out
    assert _verdict(proc, LABEL_CACHE) == "OK", out
    assert _verdict(proc, LABEL_IMPORTS) == "OK", out
    assert _verdict(proc, LABEL_PIPCHECK) == "OK", out
    assert "[FAIL]" not in out and "[WARN]" not in out, out
    assert "退出码 0" in out, out
    # 全绿也要说清判了什么（否则「全绿」可能只是判据空转）
    assert "7 个运行期顶层包" in _line(proc, LABEL_IMPORTS), out


@pytest.mark.parametrize("missing", ["aiohttp", "yaml", "lark_oapi"])
def test_deps_missing_one_runtime_package_fails_with_fix(tmp_path, missing):
    """手工卸掉**任意一个**运行期包 ⇒ A11 FAIL（退出码 1），并给可复制的修法。

    这是卡片验收里的那条「卸掉一个包，doctor --deps 明确 fail 并指向修法」。
    """
    root, home, checkout = _world(tmp_path, blocked=(missing,))
    proc = _run_deps(root, checkout, home=home)
    out = _out(proc)
    assert proc.returncode == 1, out
    line = _line(proc, LABEL_IMPORTS)
    assert line.startswith("[FAIL]"), out
    assert missing in line, f"FAIL 行要点名缺的包：{line}"
    assert "ImportError" in line, f"要点出失败的形态（ImportError）：{line}"
    # 修法：可复制的一行（--dir + --bundle），不是「重新装一下」这种空话
    fix = [ln for ln in out.splitlines() if "修复:" in ln]
    assert fix, out
    assert "--bundle" in fix[0] and "--dir" in fix[0], fix[0]
    # 缺包不是「cache 的问题」，A10 不许跟着变红
    assert _verdict(proc, LABEL_CACHE) == "OK", out


def test_deps_missing_cache_but_imports_ok_is_warn_not_fail(tmp_path):
    """cache 缺失但运行期导入齐全 ⇒ **WARN 不 FAIL**（退出码 0）。"""
    root, home, checkout = _world(tmp_path, cache_present=False)
    proc = _run_deps(root, checkout, home=home)
    out = _out(proc)
    assert proc.returncode == 0, out
    assert _verdict(proc, LABEL_CACHE) == "WARN", out
    assert "uv cache 不在" in _line(proc, LABEL_CACHE), out
    assert _verdict(proc, LABEL_IMPORTS) == "OK", out
    assert "[FAIL]" not in out, out


def test_deps_without_interpreter_is_warn_unavailable(tmp_path):
    """实例解释器不在 ⇒ A11 WARN「取不到」（不猜、不 FAIL），A11b 不重复刷屏。"""
    root, home, checkout = _world(tmp_path, with_venv=False)
    proc = _run_deps(root, checkout, home=home)
    out = _out(proc)
    assert proc.returncode == 0, out
    line = _line(proc, LABEL_IMPORTS)
    assert line.startswith("[WARN]"), out
    assert "取不到" in line, out
    assert not [ln for ln in out.splitlines() if LABEL_PIPCHECK in ln], (
        "解释器都不在时 A11b 不该再刷一行（同一件事报两遍）:\n" + out
    )


def test_deps_pipcheck_drift_is_warn_not_fail(tmp_path):
    """`uv pip check` 报不兼容 ⇒ A11b WARN（导入仍 OK ⇒ 退出码 0）。"""
    root, home, checkout = _world(tmp_path, uv_mode="drift")
    proc = _run_deps(root, checkout, home=home)
    out = _out(proc)
    assert proc.returncode == 0, out
    line = _line(proc, LABEL_PIPCHECK)
    assert line.startswith("[WARN]"), out
    assert "uv pip check 未通过" in line, out
    fix = [ln for ln in out.splitlines() if "修复:" in ln]
    assert fix and "--bundle" in fix[0], out


# ══════════════════════════════════════════════════════════════════════
# 入口契约 · `--deps` 只能配合 doctor；英文零 CJK
# ══════════════════════════════════════════════════════════════════════


def test_deps_flag_requires_the_doctor_subcommand(tmp_path):
    """`--deps` 单独给 ⇒ 用法错误 exit 2（**绝不**悄悄走安装流程）。"""
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "SHEPHERD_HOME": str(home / ".shepherd")}
    env.pop("SHEPHERD_PROFILE", None)
    proc = subprocess.run(
        ["bash", str(INSTALL_SH), "--lang", "zh", "--deps"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        cwd=str(tmp_path),
        timeout=120,
    )
    out = _out(proc)
    assert proc.returncode == 2, out
    assert "--deps" in out and "doctor" in out, out


def test_deps_english_output_has_no_cjk(tmp_path):
    """`--lang en doctor --deps`：A10/A11/A11b 这几行不许出现中日韩字符。"""
    import re

    cjk = re.compile(r"[\u4e00-\u9fff]")
    root, home, checkout = _world(tmp_path)
    proc = _run_deps(root, checkout, home=home, lang="en")
    out = _out(proc)
    assert proc.returncode == 0, out
    offenders = [ln for ln in out.splitlines() if cjk.search(ln)]
    assert not offenders, "英文 doctor --deps 输出里仍有中文：\n" + "\n".join(offenders[:10])
    for label in ("A10 offline dependencies", "A11 dependency closure", "A11b dependency consistency"):
        assert any(ln.startswith(LINE_MARK) and f" {label} " in ln for ln in out.splitlines()), out


def test_deps_never_writes_anything(tmp_path):
    """只读契约：跑完 `--deps` 后实例目录里不许多出任何条目（含日志 / 标记）。"""
    root, home, checkout = _world(tmp_path)
    before = sorted(p.name for p in (home / ".shepherd").iterdir())
    proc = _run_deps(root, checkout, home=home)
    assert proc.returncode == 0, _out(proc)
    after = sorted(p.name for p in (home / ".shepherd").iterdir())
    assert before == after, f"--deps 不该写任何东西：{before} → {after}"


# ══════════════════════════════════════════════════════════════════════
# 判据不许说假话 · 与真解释器的导入结果对账
# ══════════════════════════════════════════════════════════════════════


def _real_import_failures() -> set[str]:
    """用**本测试解释器**真 import 一遍，返回导不进来的包名（环境相关，不作预设）。"""
    code = (
        "import importlib,sys\n"
        "bad=[]\n"
        "for n in sys.argv[1:]:\n"
        "    try:\n"
        "        importlib.import_module(n)\n"
        "    except Exception:\n"
        "        bad.append(n)\n"
        "print(' '.join(bad))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, *_declared_import_names()],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return {t for t in proc.stdout.split() if t}


def test_deps_verdict_matches_the_real_interpreter(tmp_path):
    """A11 的结论必须与「真 import 一遍」的结果一致（不许替身层说谎）。"""
    expected_bad = _real_import_failures()
    root = tmp_path / "root"
    home = root / "home"
    checkout = root / "checkout"
    (home / ".shepherd" / "tools" / "uv-cache").mkdir(parents=True)
    checkout.mkdir(parents=True)
    _fake_venv(checkout, None)  # 裸解释器：与上面那一遍同一个环境
    proc = _run_deps(root, checkout, home=home)
    out = _out(proc)
    line = _line(proc, LABEL_IMPORTS)
    if expected_bad:
        assert line.startswith("[FAIL]"), out
        for name in expected_bad:
            assert name in line, f"FAIL 行缺 {name}：{line}"
        assert proc.returncode == 1, out
    else:
        assert line.startswith("[OK]"), out


# ══════════════════════════════════════════════════════════════════════
# 源码级守卫 · 单一真源 + 必须有调用点
# ══════════════════════════════════════════════════════════════════════


def test_import_names_match_pyproject_runtime_deps():
    """``BUNDLE_IMPORT_NAMES`` 与 pyproject 的运行期依赖**逐位对应**。

    发行名 → 导入名只有两条不平凡：``pyyaml`` → ``yaml``、``lark-oapi`` → ``lark_oapi``。
    清单加了包却没加导入名 ⇒ 这个包永远不被 A11 检查（判据空转）；反之亦然。
    """
    proj = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    dist = [d.split()[0].split("==")[0].split(">=")[0].lower() for d in proj["project"]["dependencies"]]
    mapped = [n.replace("-", "_").replace("pyyaml", "yaml") for n in dist]

    declared = _declared_import_names()
    assert declared == mapped, (
        "install.sh 的 BUNDLE_IMPORT_NAMES 与 pyproject 运行期依赖不再逐位对应："
        f"install.sh={declared} pyproject={mapped}"
    )
    # 与 BUNDLE_DEPS（发行名）同样逐位对应 —— 两条清单谁先漂都算红
    for line in _installer_text().splitlines():
        if line.startswith("BUNDLE_DEPS="):
            dist_names = line.split("=", 1)[1].strip().strip("'\"").split()
            break
    else:  # pragma: no cover
        raise AssertionError("install.sh 里没有 BUNDLE_DEPS")
    assert len(dist_names) == len(declared), (dist_names, declared)


def test_deps_closure_is_wired_into_the_full_doctor():
    """A10 / A11 / A11b 必须被**全量 doctor** 调用（不是只给 --deps 用）。

    本仓反复出现的形态：「模块写完了、测试全绿、但没人调用」。这里同时钉
    doctor_main 里的调用点与三条判据的实现位置。
    """
    text = _installer_text()
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("doctor_main() {"))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "}")
    body = "\n".join(lines[start : end + 1])
    assert 'doctor_deps_cache "$ijcache"' in body, "全量 doctor 没调 A10（cache）判据"
    assert 'doctor_deps_imports "$VENV_PY"' in body, "全量 doctor 没调 A11（导入闭包）判据"
    assert "doctor_deps_pipcheck" in body, "全量 doctor 没调 A11b（pip check）判据"
    # 三条判据各有一份实现（不许在 doctor_main 里再抄一遍）
    for fn in ("doctor_deps_cache() {", "doctor_deps_imports() {", "doctor_deps_pipcheck() {"):
        assert fn in text, f"缺实现 {fn}"


def test_deps_entry_is_documented_in_help():
    """用法里必须有 `doctor --deps`（否则这个入口只存在于源码里）。"""
    proc = subprocess.run(
        ["bash", str(INSTALL_SH), "--lang", "zh", "--help"],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ},
        timeout=120,
    )
    assert proc.returncode == 0, _out(proc)
    assert "doctor --deps" in proc.stdout, "用法里没有 doctor --deps"
