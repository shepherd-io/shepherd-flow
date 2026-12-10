"""内置运行时 bundle · 定向验收（设计 docs/design/bundled-runtime.md）

覆盖的判据（与设计文档 §10「验收标准」逐条对应）：

  · 摘要闸门：bundle 被截断 1 KB ⇒ 必须失败并报「摘要不符」，且**不进入解压**（exit 20）
  · 双层摘要：bundle 内 dist/*.tar.gz 与 facts.json 声明不符 ⇒ 失败（exit 20）
  · 版本自证：产物版本与 pin 不匹配 ⇒ 失败（exit 22）
  · 归档损坏：不是一份 bundle ⇒ 失败（exit 21）
  · 解析顺序：--bundle > SHEPHERD_BUNDLE > 同目录 dist/；都没有 ⇒ 回落（exit 1，且明说）
  · 单一真源：pin 只在 install.sh 默认值段出现一次；build.sh 从那里读（不抄第二份）
  · 漂移闸门：pyproject 依赖 / install.sh 的 BUNDLE_DEPS / 锁定清单 三者必须一致
    （改一条依赖不重建清单 ⇒ 本文件红 —— 这就是「CI 必红」那一条）

分层（为什么不是每个用例都跑 66 MB 的真产物）
    真产物（Python 36 MB + uv 22 MB + cache）不适合进 CI：本文件用**合成的迷你 bundle**
    （dist 里是两个假 tar.gz，里面是几十字节的「假 python / 假 uv」脚本）来钉闸门逻辑与
    分因文案 —— 判据落在**退出码与文案**上，不依赖产物体积。真产物那条路径由
    `bash scripts/install.sh bundle --bundle dist/<…>.tar.zst` 在发版前人工跑（见卡片记录）。

Design: docs/design/bundled-runtime.md §4 §5 §9 §10
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"
BUILD_SH = REPO_ROOT / "scripts" / "bundle" / "build.sh"
LOCK_FILE = REPO_ROOT / "scripts" / "bundle" / "requirements.lock.txt"
PYPROJECT = REPO_ROOT / "pyproject.toml"


# ══════════════════════════════════════════════════════════════════════
# 合成 bundle：造一份「结构对、内容迷你」的产物
# ══════════════════════════════════════════════════════════════════════


def _pins() -> dict:
    """从 install.sh 的默认值段读 pin（单一真源）。"""
    out = {}
    for line in INSTALL_SH.read_text(encoding="utf-8").splitlines():
        if line.startswith(("PY_", "UV_", "BUNDLE_")) and "=" in line and not line.startswith("#"):
            key, _, val = line.partition("=")
            val = val.split("#")[0].strip().strip('"')
            if val:
                out[key] = val
    return out


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def _tar_gz(path: Path, members: dict) -> None:
    """把 {名字: 字节} 打成 tar.gz（模拟上游产物：根下有一个顶层目录）。"""
    with tarfile.open(path, "w:gz") as tf:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(body))


def _fake_dist(tmp: Path, *, py_version: str, uv_version: str, py_sha_override: str | None = None):
    """两个假产物：解出来分别是能自报版本的 python3 / uv。"""
    dist = tmp / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    py_tar = dist / "cpython-3.14.7-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
    uv_tar = dist / f"uv-{uv_version}-x86_64-unknown-linux-gnu.tar.gz"
    _tar_gz(
        py_tar,
        {
            "python/bin/python3": f'#!/bin/sh\n[ "$1" = "-V" ] && echo "Python {py_version}" && exit 0\nexit 0\n'.encode(),
        },
    )
    _tar_gz(
        uv_tar,
        {
            "uv/uv": f'#!/bin/sh\n[ "$1" = "--version" ] && echo "uv {uv_version} (x86_64-unknown-linux-gnu)" && exit 0\nexit 0\n'.encode(),
        },
    )
    return dist, py_tar, uv_tar, (py_sha_override or _sha256(py_tar))


def make_bundle(
    tmp: Path,
    *,
    py_version: str | None = None,
    uv_version: str | None = None,
    facts_py_sha: str | None = None,
    cache: bool = True,
    fmt: str = "zst",
) -> Path:
    """在 tmp 里造一份 bundle（返回 .tar.zst / .tar.gz 路径，附同名 .sha256 边车）。"""
    pins = _pins()
    py_version = py_version or pins["PY_PIN_VERSION"]
    uv_version = uv_version or pins["UV_PIN_VERSION"]
    stage = tmp / "bundle"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    dist, py_tar, uv_tar, py_sha = _fake_dist(tmp, py_version=py_version, uv_version=uv_version)
    shutil.move(str(dist), str(stage / "dist"))
    py_tar = stage / "dist" / py_tar.name
    uv_tar = stage / "dist" / uv_tar.name
    py_sha = _sha256(py_tar)
    uv_sha = _sha256(uv_tar)

    facts = {
        "schema": 2,
        "target": "linux-x64",
        "env": {"UV_CACHE_DIR": "uv-cache", "UV_OFFLINE": "1"},
        "packages": {
            "uv": {
                "version": uv_version,
                "target": "x86_64-unknown-linux-gnu",
                "entry": f"uv-{uv_version}-linux-x64",
                "bin": "uv",
                "artifacts": {uv_tar.name: uv_sha},
                "digest": f"sha256:{uv_sha}",
            },
            "python": {
                "version": py_version,
                "target": "x86_64-unknown-linux-gnu",
                "entry": f"python-{py_version}-linux-x64",
                "bin": "bin/python3",
                # facts_py_sha ≠ 实得摘要 ⇒ 造「双层摘要不符」
                "artifacts": {py_tar.name: (facts_py_sha or py_sha)},
                "digest": f"sha256:{facts_py_sha or py_sha}",
            },
        },
    }
    manifest = {
        "schema": 2,
        "shepherd_version": "0.1.0",
        "target": "linux-x64",
        "built_at": "2026-01-01T00:00:00Z",
        "python": {
            "version": py_version,
            "entry": f"python-{py_version}-linux-x64",
            "artifact": py_tar.name,
            "sha256": py_sha,
        },
        "uv": {
            "version": uv_version,
            "entry": f"uv-{uv_version}-linux-x64",
            "artifact": uv_tar.name,
            "sha256": uv_sha,
        },
        "requirements": {"file": "requirements.lock.txt", "count": 1, "sha256": ""},
        "sizes": {},
    }
    (stage / "facts.json").write_text(json.dumps(facts, indent=2, ensure_ascii=False) + "\n")
    (stage / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    (stage / "requirements.lock.txt").write_text("idna==3.19\n")
    if cache:
        (stage / "uv-cache").mkdir(exist_ok=True)

    suffix = "tar.gz" if fmt == "gz" else "tar.zst"
    out = tmp / f"shepherd-bundle-0.1.0-linux-x64.{suffix}"
    if fmt == "gz":
        args = ["tar", "-czf", str(out), "-C", str(stage), "."]
    else:
        args = ["tar", "--zstd", "-cf", str(out), "-C", str(stage), "."]
    subprocess.run(args, check=True, capture_output=True)
    (tmp / (out.name + ".sha256")).write_text(f"{_sha256(out)}  {out.name}\n")
    return out


def run_probe(bundle: Path, *, tmp: Path, extra_env: dict | None = None, sha: str | None = None):
    """跑 `install.sh bundle --bundle <bundle>`（试装到临时目录，不动真实落点）。"""
    env = {
        **os.environ,
        "HOME": str(tmp / "home"),
        "SHEPHERD_HOME": str(tmp / "home" / ".shepherd"),
        "SHEPHERD_INSTALL_LANG": "zh",
    }
    for k in ("SHEPHERD_BUNDLE", "SHEPHERD_BUNDLE_SHA256", "SHEPHERD_VERSION"):
        env.pop(k, None)
    env.update(extra_env or {})
    args = ["bash", str(INSTALL_SH), "bundle", "--bundle", str(bundle)]
    if sha:
        args += ["--bundle-sha256", sha]
    return subprocess.run(args, capture_output=True, text=True, check=False, env=env, cwd=str(tmp), timeout=300)


def _out(p) -> str:
    return p.stdout + p.stderr


# ══════════════════════════════════════════════════════════════════════
# 摘要闸门 · 归档损坏 · 版本自证 · 双层摘要
# ══════════════════════════════════════════════════════════════════════


def test_good_bundle_passes_probe(tmp_path):
    """结构对、摘要对的合成 bundle ⇒ exit 0，且报告「双自证通过」。"""
    bundle = make_bundle(tmp_path)
    proc = run_probe(bundle, tmp=tmp_path)
    assert proc.returncode == 0, _out(proc)
    out = _out(proc)
    assert "摘要校验通过" in out
    assert "双自证通过" in out


def test_gzip_bundle_passes_probe_without_calling_zstd(tmp_path):
    """gzip 兜底产物：按扩展名分派，全程不调用 zstd（目标机没装也能装）。"""
    bundle = make_bundle(tmp_path, fmt="gz")
    shim = tmp_path / "shim"
    shim.mkdir()
    marker = tmp_path / "zstd-was-called"
    fake = shim / "zstd"
    fake.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 97\n')
    fake.chmod(0o755)
    proc = run_probe(bundle, tmp=tmp_path, extra_env={"PATH": f"{shim}:{os.environ['PATH']}"})
    assert proc.returncode == 0, _out(proc)
    assert "双自证通过" in _out(proc)
    assert not marker.exists(), "gzip 路径不应调用 zstd"


def test_local_dist_picks_gzip_when_only_gzip_exists(tmp_path):
    """同目录 dist/ 只有 gz 时也能装上（不因缺 zst 而回落联网）。"""
    bundle = make_bundle(tmp_path, fmt="gz")
    iso = tmp_path / "iso" / "bin"
    iso.mkdir(parents=True)
    installer = iso / "install.sh"
    shutil.copy(INSTALL_SH, installer)
    dist = tmp_path / "iso" / "dist"
    dist.mkdir()
    shutil.copy(bundle, dist / bundle.name)
    shutil.copy(str(bundle) + ".sha256", dist / (bundle.name + ".sha256"))

    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "SHEPHERD_HOME": str(tmp_path / "home" / ".shepherd"),
        "SHEPHERD_VERSION": "0.1.0",
        "SHEPHERD_INSTALL_LANG": "zh",
    }
    for k in ("SHEPHERD_BUNDLE", "SHEPHERD_BUNDLE_SHA256"):
        env.pop(k, None)
    proc = subprocess.run(
        ["bash", str(installer), "bundle"],
        capture_output=True, text=True, check=False, env=env, cwd=str(tmp_path), timeout=300,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "双自证通过" in out
    assert bundle.name in out


def test_local_zst_is_ignored_when_zstd_unavailable(tmp_path):
    """dist/ 里只剩旧的 zst、本机又没有 zstd ⇒ 必须忽略它（否则永远不下载 gz）。"""
    bundle = make_bundle(tmp_path, fmt="zst")
    iso = tmp_path / "iso" / "bin"
    iso.mkdir(parents=True)
    installer = iso / "install.sh"
    shutil.copy(INSTALL_SH, installer)
    dist = tmp_path / "iso" / "dist"
    dist.mkdir()
    shutil.copy(bundle, dist / bundle.name)
    shutil.copy(str(bundle) + ".sha256", dist / (bundle.name + ".sha256"))

    # 最小 PATH：有 tar/gzip，但**没有 zstd**；tar --help 故意声明 --zstd，
    # 模拟「tar 声称支持、实际要 exec 外部 zstd」的机器
    shim = tmp_path / "shim"
    shim.mkdir()
    real_tar = shutil.which("tar")
    (shim / "tar").write_text(
        f'#!/bin/sh\nif [ "$1" = "--help" ]; then echo "usage: tar --zstd"; exit 0; fi\nexec "{real_tar}" "$@"\n'
    )
    (shim / "tar").chmod(0o755)
    for name in ("ls", "head", "awk", "sed", "grep", "cat", "sha256sum", "gzip",
                 "mktemp", "mkdir", "rm", "cp", "dirname", "uname", "date", "tr", "readlink"):
        src = shutil.which(name)
        if src:
            (shim / name).symlink_to(src)

    env = {
        "HOME": str(tmp_path / "home"),
        "SHEPHERD_HOME": str(tmp_path / "home" / ".shepherd"),
        "SHEPHERD_VERSION": "0.0.0-does-not-exist",
        "PATH": str(shim),
        "SHEPHERD_INSTALL_LANG": "zh",
    }
    proc = subprocess.run(
        [shutil.which("bash") or "/bin/bash", str(installer), "bundle"],
        capture_output=True, text=True, check=False, env=env, cwd=str(tmp_path), timeout=300,
    )
    out = _out(proc)
    assert "本地产物解不了" in out, out
    assert "没有可用的内置运行时 bundle" in out, out


def test_truncated_bundle_fails_digest_gate_before_extract(tmp_path):
    """验收第 4 条：截断 1 KB ⇒ exit 20 + 「摘要不符」，**不得**进入解压。"""
    bundle = make_bundle(tmp_path)
    raw = bundle.read_bytes()
    cut = bundle.with_name(bundle.name)
    cut.write_bytes(raw[: len(raw) - 1024])
    proc = run_probe(cut, tmp=tmp_path)
    out = _out(proc)
    assert proc.returncode == 20, out
    assert "摘要不符" in out
    # 没有进入解压：解包阶段的那句「解不开」不许出现
    assert "解不开" not in out
    # 也一个 tools/ 目录都没建
    assert not (tmp_path / "home" / ".shepherd" / "tools").exists()


def test_facts_digest_mismatch_fails_second_layer(tmp_path):
    """双层摘要：bundle 摘要对，但 facts 里 py 产物的摘要与实得不同 ⇒ exit 20。"""
    bundle = make_bundle(tmp_path, facts_py_sha="0" * 64)
    proc = run_probe(bundle, tmp=tmp_path)
    out = _out(proc)
    assert proc.returncode == 20, out
    assert "摘要不符" in out


def test_version_mismatch_fails_with_exit_22(tmp_path):
    """产物版本与 pin 不匹配 ⇒ exit 22 + 「版本不符」。"""
    pins = _pins()
    bundle = make_bundle(tmp_path, py_version="3.14.5")
    proc = run_probe(bundle, tmp=tmp_path)
    out = _out(proc)
    assert proc.returncode == 22, out
    assert "版本不符" in out
    assert pins["PY_PIN_VERSION"] in out


def test_self_proof_failure_fails_with_exit_22(tmp_path):
    """manifest 版本号写着 pin，但**真跑**出来的版本不对 ⇒ 第二道自证拦下（exit 22）。"""
    pins = _pins()
    # 先按 pin 造，然后把 dist 里的假 python 换成自报错版本的（manifest 不动）
    bundle = make_bundle(tmp_path)
    stage = tmp_path / "bundle"
    py_name = next((stage / "dist").glob("cpython-*.tar.gz"))
    _tar_gz(py_name, {"python/bin/python3": b'#!/bin/sh\necho "Python 3.14.6"\nexit 0\n'})
    new_sha = _sha256(py_name)
    # 让 manifest + facts 都跟着改（否则先被双层摘要拦下 —— 那就不是本用例要测的闸门）
    for name in ("facts.json", "manifest.json"):
        p = stage / name
        p.write_text(p.read_text().replace(_pins()["PY_PIN_SHA256"], new_sha))
    facts = json.loads((stage / "facts.json").read_text())
    old = next(iter(facts["packages"]["python"]["artifacts"]))
    facts["packages"]["python"]["artifacts"] = {old: new_sha}
    facts["packages"]["python"]["digest"] = f"sha256:{new_sha}"
    (stage / "facts.json").write_text(json.dumps(facts, indent=2, ensure_ascii=False) + "\n")
    man = json.loads((stage / "manifest.json").read_text())
    man["python"]["sha256"] = new_sha
    (stage / "manifest.json").write_text(json.dumps(man, indent=2, ensure_ascii=False) + "\n")
    out_path = tmp_path / "shepherd-bundle-0.1.0-linux-x64.tar.zst"
    subprocess.run(["tar", "--zstd", "-cf", str(out_path), "-C", str(stage), "."], check=True)
    (tmp_path / (out_path.name + ".sha256")).write_text(f"{_sha256(out_path)}  {out_path.name}\n")
    proc = run_probe(out_path, tmp=tmp_path)
    out = _out(proc)
    assert proc.returncode == 22, out
    assert "版本不符" in out
    assert pins["PY_PIN_VERSION"] in out


def test_corrupt_archive_fails_with_exit_21(tmp_path):
    """不是一份 bundle（比如一段乱码）⇒ exit 21 + 「归档损坏」。"""
    junk = tmp_path / "shepherd-bundle-0.1.0-linux-x64.tar.zst"
    junk.write_bytes(b"not a zstd stream at all\n" * 100)
    # 摘要对得上（它自己的）⇒ 闸门放过，进入解包后必须报「归档损坏」
    shutil.copy(junk, tmp_path / (junk.name + ".sha256"))
    (tmp_path / (junk.name + ".sha256")).write_text(f"{_sha256(junk)}  {junk.name}\n")
    proc = run_probe(junk, tmp=tmp_path)
    out = _out(proc)
    assert proc.returncode == 21, out
    assert "归档损坏" in out


def _isolated_installer(tmp: Path) -> Path:
    """把 install.sh 复制到一个**没有兄弟 dist/** 的目录里再跑。

    `bundle_resolve` 的第 ③ 级会看 `$SCRIPT_DIR/dist` 与 `$SCRIPT_REPO/dist` —— 也就是
    安装器自身位置，**不看 cwd**。仓库根的 `dist/` 里躺着真实产物，直接跑
    `scripts/install.sh` 就会命中第 ③ 级（与 cwd 无关），把「哪里都没有货」这个前提破掉。
    复制到 `<tmp>/iso/bin/install.sh` ⇒ SCRIPT_REPO = `<tmp>/iso`，两级都不存在。
    """
    iso = tmp / "iso" / "bin"
    iso.mkdir(parents=True, exist_ok=True)
    dst = iso / "install.sh"
    shutil.copy(INSTALL_SH, dst)
    return dst


def test_no_bundle_anywhere_reports_fallback(tmp_path):
    """四级来源都没有 ⇒ exit 1 并**明说**会回落到联网（不是静默）。"""
    installer = _isolated_installer(tmp_path)
    env = {
        "HOME": str(tmp_path / "home"),
        "SHEPHERD_HOME": str(tmp_path / "home" / ".shepherd"),
        # 让「发布地址」这一级也不成立：给一个不存在的版本 + 空 pin
        "SHEPHERD_VERSION": "0.0.0-does-not-exist",
        "SHEPHERD_INSTALL_LANG": "zh",
    }
    for k in ("SHEPHERD_BUNDLE", "SHEPHERD_BUNDLE_SHA256"):
        env.pop(k, None)
    base = {**os.environ, **env}
    base.pop("SHEPHERD_BUNDLE", None)
    base.pop("SHEPHERD_BUNDLE_SHA256", None)
    proc = subprocess.run(
        ["bash", str(installer), "bundle"],
        capture_output=True,
        text=True,
        check=False,
        env=base,
        cwd=str(tmp_path),
        timeout=300,
    )
    out = _out(proc)
    assert proc.returncode == 1, out
    assert "没有可用的内置运行时 bundle" in out
    assert "回落" in out


# ══════════════════════════════════════════════════════════════════════
# 单一真源 / 漂移闸门（CI 必红的那一条）
# ══════════════════════════════════════════════════════════════════════


def _norm(name: str) -> str:
    import re

    m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", name.strip())
    base = m.group(1) if m else name
    return re.sub(r"[-_.]+", "-", base).lower()


def _lock_names() -> set:
    names = set()
    for line in LOCK_FILE.read_text(encoding="utf-8").splitlines():
        if line[:1].isalnum():
            names.add(_norm(line.split()[0]))
    return names


def test_build_script_reads_pins_from_installer():
    """单一真源：build.sh 里**不许**出现 pin 的字面量（只从 install.sh 读）。"""
    text = BUILD_SH.read_text(encoding="utf-8")
    pins = _pins()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    for key in ("PY_PIN_VERSION", "PY_PIN_SHA256", "UV_PIN_VERSION", "UV_SHA_LINUX_X86_64"):
        assert pins[key], f"install.sh 缺少 {key}"
        assert pins[key] not in code, f"build.sh 抄了 {key} 的字面量（第二份真相）"
    assert "PY_PIN_VERSION" in code  # 必须**通过变量名**去读


def test_bundle_ships_gzip_companion():
    """同源双格式（zst + gz）：构建产两份边车与 SHA256SUMS，安装器按扩展名分派。"""
    build = BUILD_SH.read_text(encoding="utf-8")
    assert "BUNDLE_GZ_NAME" in build
    assert "gzip -9 -n" in build
    assert "$BUNDLE_GZ_NAME.sha256" in build
    assert "SHA256SUMS" in build

    installer = INSTALL_SH.read_text(encoding="utf-8")
    assert "bundle_can_extract" in installer
    assert "*.tar.gz|*.tgz" in installer
    assert "bundle-gz.sha256" in installer


def test_lock_file_exists_and_covers_runtime_deps():
    """锁定清单必须覆盖 pyproject 的每个运行期依赖（改依赖不重建 ⇒ 这里红）。"""
    assert LOCK_FILE.is_file(), "缺 scripts/bundle/requirements.lock.txt"
    proj = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    deps = {_norm(d) for d in proj["project"]["dependencies"]}
    lock = _lock_names()
    missing = deps - lock
    assert not missing, f"锁定清单缺运行期依赖 {sorted(missing)} ⇒ 跑 build.sh --lock-only"


def test_lock_file_covers_build_backend():
    """构建后端也得在清单里：离线 editable 安装走 --no-build-isolation，靠它。"""
    proj = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    backend = {_norm(d) for d in proj["build-system"]["requires"]}
    missing = backend - _lock_names()
    assert not missing, f"锁定清单缺构建后端 {sorted(missing)} ⇒ 跑 build.sh --lock-only"


def test_installer_bundle_deps_match_pyproject():
    """install.sh 的 BUNDLE_DEPS 必须与 pyproject 的依赖集一致（两边漂 = 迟早出事）。"""
    pins = _pins()
    declared = {_norm(d) for d in pins["BUNDLE_DEPS"].split()}
    proj = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    deps = {_norm(d) for d in proj["project"]["dependencies"]}
    assert declared == deps, f"install.sh BUNDLE_DEPS 与 pyproject 不一致：{declared ^ deps}"


def test_pin_single_source_in_installer():
    """版本锚点只在 install.sh 的默认值段出现一次（补丁号不能靠 uv 索引决定）。"""
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert text.count('PY_PIN_VERSION="') == 1
    pins = _pins()
    assert pins["PY_PIN_VERSION"] == "3.14.7"
    assert pins["UV_PIN_VERSION"] == "0.12.3"
    assert len(pins["PY_PIN_SHA256"]) == 64
    assert len(pins["UV_SHA_LINUX_X86_64"]) == 64


def test_no_floating_minor_python_pin_in_installer():
    """**兜底自取路径也不许有浮动 minor**：`PY_PIN`（= "3.14"）这份第二真相必须消失。

    为什么单列一条：``PY_PIN_VERSION="3.14.7"`` 早就存在，但它原先只服务 bundle 路径；
    兜底路径用 ``PY_PIN="3.14"`` 请求 uv ⇒ 装到上游索引当时的补丁号（3.14.5），
    同机两个 3.14.x。断言用词边界匹配 ``PY_PIN``：``PY_PIN_VERSION`` / ``PY_PIN_SHA256``
    这些精确版本常量**不算**命中。
    """
    import re

    text = INSTALL_SH.read_text(encoding="utf-8")
    hits = [ln for ln in text.splitlines() if re.search(r"\bPY_PIN\b", ln)]
    assert not hits, f"install.sh 里仍有浮动 minor 锚点 PY_PIN：{hits}"
    # 兜底路径必须按变量名引用精确版本（不写死字面量 ⇒ 换版本只改一处）
    assert text.count('"$PY_PIN_VERSION"') >= 4, "兜底自取路径没有引用 $PY_PIN_VERSION"


def test_failure_classes_have_distinct_exit_codes_and_wording():
    """四类失败各有独立退出码与独立文案（不共用一句）。"""
    text = INSTALL_SH.read_text(encoding="utf-8")
    for var, code in (
        ("EXIT_BUNDLE_DIGEST", "20"),
        ("EXIT_BUNDLE_ARCHIVE", "21"),
        ("EXIT_BUNDLE_VERSION", "22"),
        ("EXIT_BUNDLE_OFFLINE", "23"),
    ):
        assert f'{var}={code}' in text, f"{var} 应为 {code}"
    for phrase in ("摘要不符", "归档损坏", "版本不符", "离线解析失败"):
        assert phrase in text, f"缺分因文案：{phrase}"


def test_doctor_has_bundled_runtime_checks():
    """doctor 的新判据：解释器在 tools/ 下、3.14.7；uv 0.12.3；运行期依赖真的能导入。

    前两条是「产物对不对」，后三条（A10/A11/A11b）是「依赖闭包齐不齐」——
    只造出解释器却少一个运行期包时，实例照样起不来（见 tests/test_install_doctor_deps.py）。
    """
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert "A8 内置解释器" in text
    assert "A9 内置 uv" in text
    assert "A10 离线依赖" in text
    assert "A11 依赖闭包" in text
    assert "A11b 依赖一致性" in text
    assert "BUNDLE_IMPORT_NAMES" in text
    assert "落在 tools/ 下" in text


def test_help_documents_bundle_entrypoint():
    proc = subprocess.run(["bash", str(INSTALL_SH), "--lang", "zh", "--help"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, _out(proc)
    for token in ("--bundle", "内置运行时", "install.sh bundle"):
        assert token in proc.stdout, f"用法里缺 {token}"
