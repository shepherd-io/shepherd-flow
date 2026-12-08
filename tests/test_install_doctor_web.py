"""doctor D7 · 网页端接线（可选组件上线后的接线自检）。

设计对齐：[`docs/design/configuration.md`](../docs/design/configuration.md) §7.3 / §7.4
—— 扩展变量的**消费者是网页服务**（`shepherd-web.service`），不是网关进程。因此
「装了壳但浏览器端看不到」只能由网页服务那一侧判，拿网关 unit 判会得出反向结论。

覆盖六个分支（卡片验收）：

  ① ``extensions/web`` 存在、网页服务 unit 不存在 ⇒ WARN「网页服务未部署」**且不是 OK**
  ② 网页服务 unit 存在但未 enable ⇒ WARN + ``enable --now`` 一行修法
  ③ 网页服务 unit 存在但 ``WEB_UI_DIR`` 为空 / 指向不存在的目录 ⇒ WARN「没指向已装的壳」
  ④ 装了 ``extensions/game`` 但 unit 缺 ``SHEPHERD_VERTICAL``（或指向不存在）⇒ WARN「未挂载」
  ⑤ 什么都没装（无扩展 / 无网页服务）⇒ OK「未部署（可选组件）」
  ⑥ 全都对得上 ⇒ 三段都 OK

另外两条纪律在这个文件里落成断言：

  - **只 WARN，不 FAIL**：以上每一例都断言 ``returncode == 0``（网页端不是主通道）。
  - **不自动改写用户的 unit**：判完前后 unit 内容哈希不变（只给一行修法）。
  - 顺带钉住 D1 的分流：同一个身份下「网关单元 + 网页端单元」**不算双连**
    （网页端跑的是 ``plugins.platforms.web.runner``，不连飞书）。

红线：用例里不出现任何本机绝对路径 —— 全部在 tmp 上构造。
"""

from __future__ import annotations

import hashlib
import json
import os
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
)

#: 网页通道入口（D1 靠它把「网页端单元」与「网关单元」分流；也是 D7 的判据对象）
WEB_RUNNER = "shepherd.plugins.platforms.web.runner"


# ══════════════════════════════════════════════════════════════════════
# 夹具 · fixtures
# ══════════════════════════════════════════════════════════════════════


def _install_ext(shepherd_home: Path, name: str) -> Path:
    """在实例里造一个已装扩展的目录（判据是**目录在不在**，见 §7.4 第三条边界）。"""
    d = shepherd_home / "extensions" / name
    d.mkdir(parents=True, exist_ok=True)
    if name == "web":
        (d / "shell.json").write_text(
            json.dumps({"api_version": 1, "name": "demo-shell", "version": "0.1.0", "ui": "ui"}),
            encoding="utf-8",
        )
        (d / "ui").mkdir(exist_ok=True)
        (d / "ui" / "index.html").write_text("<html></html>", encoding="utf-8")
    else:
        (d / "vertical.yaml").write_text("name: demo\n", encoding="utf-8")
    return d


def _write_web_unit(
    unit_dir: Path,
    *,
    home: Path,
    shepherd_home: Path,
    profile: str = "demo",
    web_ui_dir: str | None = None,
    vertical: str | None = None,
    omit_env: tuple[str, ...] = (),
) -> Path:
    """写一个 `shepherd-web.service`（形态取 ``deploy/shepherd-web.service`` 的骨架）。

    ``web_ui_dir=None`` / ``vertical=None`` ⇒ 该行**不出现**（= unit 没设这个变量），
    与「设了空值」区分：两者对 doctor 都是「空」，但对用例的可读性不同。
    """
    unit_dir.mkdir(parents=True, exist_ok=True)
    body = [
        "[Unit]",
        "Description=Shepherd web channel (browser UI)",
        "",
        "[Service]",
        "Type=simple",
        f"Environment=SHEPHERD_PROFILE={profile}",
        f"Environment=HOME={home}",
        f"Environment=SHEPHERD_HOME={shepherd_home}",
    ]
    if web_ui_dir is not None:
        body.append(f"Environment=WEB_UI_DIR={web_ui_dir}")
    if vertical is not None:
        body.append(f"Environment=SHEPHERD_VERTICAL={vertical}")
    body += [
        f"ExecStart=/usr/bin/python3 -m {WEB_RUNNER} --port 8801",
        "Restart=on-failure",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    text = "\n".join(body)
    for key in omit_env:  # 显式剔除某行（造「unit 没声明它」的形态）
        text = "\n".join(ln for ln in text.splitlines() if f"{key}=" not in ln)
    path = unit_dir / "shepherd-web.service"
    path.write_text(text + ("\n" if not text.endswith("\n") else ""), encoding="utf-8")
    return path


def _doctor(tmp_path: Path, home: Path, unit_dir: Path):
    """跑一次真 doctor（隔离 HOME + 临时 unit-dir + 假 systemctl / journalctl）。

    ``_healthy_world`` 只造实例，不造检出；显式给一个带 ``.venv`` 的临时检出，
    避免 CI 把仓库根当成落点后因缺少 ``.venv`` 把 B3/B4 判成 FAIL。
    """
    checkout = _checkout_with_venv(tmp_path, name="checkout")
    return _run_doctor(
        tmp_path,
        "--profile",
        "demo",
        "--dir",
        checkout,
        "--unit-dir",
        unit_dir,
        home=home,
        extra_env=_path_with(_fake_bin(tmp_path, systemctl="inactive", journal="")),
    )


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _web_ok_world(tmp_path: Path) -> tuple[Path, Path, Path]:
    """分支 ⑥ 的「全对得上」世界：装了 web + game，网页服务已 enable 且指对。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _install_ext(shepherd_home, "web")
    _install_ext(shepherd_home, "game")
    _write_web_unit(
        unit_dir,
        home=home,
        shepherd_home=shepherd_home,
        web_ui_dir=str(shepherd_home / "extensions" / "web"),
        vertical=str(shepherd_home / "extensions" / "game"),
    )
    _enable_link(unit_dir, "shepherd-web.service")
    return home, shepherd_home, unit_dir


# ══════════════════════════════════════════════════════════════════════
# ① 壳已装、网页服务未部署 ⇒ WARN（且不是 OK）
# ══════════════════════════════════════════════════════════════════════


def test_installed_shell_without_web_service_warns_not_ok(tmp_path):
    """``extensions/web`` 在、`shepherd-web.service` 不在 ⇒ WARN 并指到 deploy/README §3。

    这是本卡要抓的**那个**静默失败：壳装好了，浏览器端却什么都没有 —— 因为网关进程
    不消费 ``WEB_UI_DIR``，真正的消费者根本没被部署起来。
    """
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _install_ext(shepherd_home, "web")

    proc, _ = _doctor(tmp_path, home, unit_dir)
    out = _out(proc)

    line = _line(proc, "D7 网页端")
    assert line.startswith("[WARN]"), line
    assert "网页服务未部署" in line
    assert "浏览器端看不到" in line
    assert "shepherd-web.service" in line
    assert "deploy/README.md" in out
    assert "systemctl --user enable --now shepherd-web.service" in out
    # 「WARN 且不是 OK」：同一个检查项不许同时出现 OK 行
    assert not [
        ln for ln in out.splitlines() if ln.startswith("[OK]") and " D7 网页端 " in ln
    ], out
    assert proc.returncode == 0, out


def test_installed_vertical_without_web_service_also_warns(tmp_path):
    """只装了垂类（安装器会自动补壳，但手工形态也可能出现）⇒ 同样报网页服务未部署。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _install_ext(shepherd_home, "game")

    proc, _ = _doctor(tmp_path, home, unit_dir)
    line = _line(proc, "D7 网页端")
    assert line.startswith("[WARN]"), line
    assert "网页服务未部署" in line
    assert proc.returncode == 0, _out(proc)


# ══════════════════════════════════════════════════════════════════════
# ② 网页服务在、未 enable ⇒ WARN + 一行修法
# ══════════════════════════════════════════════════════════════════════


def test_web_service_present_but_not_enabled_is_warn(tmp_path):
    """unit 在但没 enable ⇒ WARN「未启用」+ ``enable --now``（不自动改、不自动启）。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _install_ext(shepherd_home, "web")
    _write_web_unit(
        unit_dir,
        home=home,
        shepherd_home=shepherd_home,
        web_ui_dir=str(shepherd_home / "extensions" / "web"),
    )

    proc, _ = _doctor(tmp_path, home, unit_dir)
    out = _out(proc)

    line = _line(proc, "D7 网页端")
    assert line.startswith("[WARN]"), line
    assert "未启用" in line
    assert "systemctl --user enable --now shepherd-web.service" in out
    # 壳指对了 ⇒ 不应再有「网页壳」WARN
    assert not [
        ln for ln in out.splitlines() if ln.startswith("[WARN]") and " D7 网页壳 " in ln
    ], out
    assert proc.returncode == 0, out


def test_web_service_enabled_is_ok(tmp_path):
    """已 enable（.wants 链接在）⇒ D7 网页端 OK。"""
    home, shepherd_home, unit_dir = _web_ok_world(tmp_path)

    proc, _ = _doctor(tmp_path, home, unit_dir)
    line = _line(proc, "D7 网页端")
    assert line.startswith("[OK]"), line
    assert "已启用" in line


def test_gateway_plus_web_unit_is_not_a_double_connection(tmp_path):
    """同一身份下「网关单元 + 网页端单元」⇒ D1 OK（网页端不连飞书，不算双连）。"""
    home, shepherd_home, unit_dir = _web_ok_world(tmp_path)

    proc, _ = _doctor(tmp_path, home, unit_dir)
    line = _line(proc, "D1 单元")
    assert line.startswith("[OK]"), line
    assert "shepherd-web.service" in line
    assert "不计入双连判据" in line
    assert proc.returncode == 0, _out(proc)


# ══════════════════════════════════════════════════════════════════════
# ③ 网页服务没指向已装的壳 ⇒ WARN
# ══════════════════════════════════════════════════════════════════════


def test_web_service_without_web_ui_dir_warns(tmp_path):
    """装了壳、unit 却没设 ``WEB_UI_DIR`` ⇒ WARN「没指向已装的壳」（会静默回落包内自带）。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    web_dir = _install_ext(shepherd_home, "web")
    _write_web_unit(unit_dir, home=home, shepherd_home=shepherd_home)  # 无 WEB_UI_DIR
    _enable_link(unit_dir, "shepherd-web.service")

    proc, _ = _doctor(tmp_path, home, unit_dir)
    out = _out(proc)

    line = _line(proc, "D7 网页壳")
    assert line.startswith("[WARN]"), line
    assert "没指向已装的壳" in line
    assert str(web_dir) in out  # 修法里给出该写的确切路径
    assert "Environment=WEB_UI_DIR=" in out
    assert proc.returncode == 0, out


def test_web_service_pointing_at_missing_dir_warns(tmp_path):
    """``WEB_UI_DIR`` 指向不存在的目录 ⇒ WARN（server 会静默回落到包内自带的壳）。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    web_dir = _install_ext(shepherd_home, "web")
    _write_web_unit(
        unit_dir,
        home=home,
        shepherd_home=shepherd_home,
        web_ui_dir=str(tmp_path / "gone-shell"),
    )
    _enable_link(unit_dir, "shepherd-web.service")

    proc, _ = _doctor(tmp_path, home, unit_dir)
    out = _out(proc)

    line = _line(proc, "D7 网页壳")
    assert line.startswith("[WARN]"), line
    assert "指向不存在的目录" in line
    assert str(tmp_path / "gone-shell") in line
    assert str(web_dir) in out
    assert proc.returncode == 0, out


def test_web_service_without_shell_installed_is_ok(tmp_path):
    """没装壳、unit 也没设 ``WEB_UI_DIR`` ⇒ 用包内自带的脸，**不误报**。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _write_web_unit(unit_dir, home=home, shepherd_home=shepherd_home)
    _enable_link(unit_dir, "shepherd-web.service")

    proc, _ = _doctor(tmp_path, home, unit_dir)
    out = _out(proc)

    line = _line(proc, "D7 网页壳")
    assert line.startswith("[OK]"), line
    assert "包内自带的壳" in line
    assert not [
        ln for ln in out.splitlines() if ln.startswith("[WARN]") and " D7 " in ln
    ], out


# ══════════════════════════════════════════════════════════════════════
# ④ 垂类已装、网页服务未挂载 ⇒ WARN
# ══════════════════════════════════════════════════════════════════════


def test_installed_vertical_not_mounted_warns(tmp_path):
    """装了 ``extensions/game`` 但 unit 没有 ``SHEPHERD_VERTICAL`` ⇒ WARN + 该写的那一行。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _install_ext(shepherd_home, "web")
    vert_dir = _install_ext(shepherd_home, "game")
    _write_web_unit(
        unit_dir,
        home=home,
        shepherd_home=shepherd_home,
        web_ui_dir=str(shepherd_home / "extensions" / "web"),
    )
    _enable_link(unit_dir, "shepherd-web.service")

    proc, _ = _doctor(tmp_path, home, unit_dir)
    out = _out(proc)

    line = _line(proc, "D7 网页垂类")
    assert line.startswith("[WARN]"), line
    assert "未挂载" in line
    assert "Environment=SHEPHERD_VERTICAL=" in out
    assert str(vert_dir) in out
    assert proc.returncode == 0, out


def test_vertical_pointing_at_missing_dir_warns(tmp_path):
    """``SHEPHERD_VERTICAL`` 指向不存在的目录 ⇒ WARN 并给出实际该指的那条路径。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _install_ext(shepherd_home, "web")
    vert_dir = _install_ext(shepherd_home, "game")
    _write_web_unit(
        unit_dir,
        home=home,
        shepherd_home=shepherd_home,
        web_ui_dir=str(shepherd_home / "extensions" / "web"),
        vertical=str(tmp_path / "gone-vertical"),
    )
    _enable_link(unit_dir, "shepherd-web.service")

    proc, _ = _doctor(tmp_path, home, unit_dir)
    line = _line(proc, "D7 网页垂类")
    assert line.startswith("[WARN]"), line
    assert str(tmp_path / "gone-vertical") in line
    assert str(vert_dir) in _out(proc)
    assert proc.returncode == 0, _out(proc)


# ══════════════════════════════════════════════════════════════════════
# ⑤ 什么都没装 ⇒ OK「未部署（可选组件）」
# ══════════════════════════════════════════════════════════════════════


def test_nothing_deployed_is_ok_not_warn(tmp_path):
    """无扩展、无网页服务 ⇒ OK（可选组件未部署是合法形态，不许刷成 WARN）。"""
    home, _shepherd_home, unit_dir = _healthy_world(tmp_path)

    proc, _ = _doctor(tmp_path, home, unit_dir)
    out = _out(proc)

    line = _line(proc, "D7 网页端")
    assert line.startswith("[OK]"), line
    assert "未部署" in line
    assert "可选组件" in line
    assert not [
        ln for ln in out.splitlines() if ln.startswith("[WARN]") and " D7 " in ln
    ], out
    assert proc.returncode == 0, out


# ══════════════════════════════════════════════════════════════════════
# ⑥ 全都对得上 ⇒ 三段 OK；且 doctor 只读（不改用户的 unit）
# ══════════════════════════════════════════════════════════════════════


def test_all_wired_is_ok_across_three_aspects(tmp_path):
    """网页服务 / 壳 / 垂类都对得上 ⇒ 三段全 OK，且没有任何 D7 WARN。"""
    home, shepherd_home, unit_dir = _web_ok_world(tmp_path)

    proc, _ = _doctor(tmp_path, home, unit_dir)
    out = _out(proc)

    for label in ("D7 网页端", "D7 网页壳", "D7 网页垂类"):
        assert _line(proc, label).startswith("[OK]"), _line(proc, label)
    assert str(shepherd_home / "extensions" / "web") in _line(proc, "D7 网页壳")
    assert str(shepherd_home / "extensions" / "game") in _line(proc, "D7 网页垂类")
    assert not [
        ln for ln in out.splitlines() if ln.startswith("[WARN]") and " D7 " in ln
    ], out
    assert proc.returncode == 0, out


def test_doctor_does_not_rewrite_user_unit(tmp_path):
    """WARN 只给一行修法：判完前后 unit 内容逐字不变（不自动改用户的 unit）。"""
    home, shepherd_home, unit_dir = _healthy_world(tmp_path)
    _install_ext(shepherd_home, "web")
    unit = _write_web_unit(unit_dir, home=home, shepherd_home=shepherd_home)  # 缺 WEB_UI_DIR
    before = _digest(unit)

    proc, _ = _doctor(tmp_path, home, unit_dir)

    assert _line(proc, "D7 网页壳").startswith("[WARN]"), _out(proc)
    assert _digest(unit) == before
    assert "Environment=WEB_UI_DIR=" not in unit.read_text(encoding="utf-8")
