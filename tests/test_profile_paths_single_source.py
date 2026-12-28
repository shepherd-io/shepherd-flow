"""路径单一真源 · ``profile_cli`` 必须与 :mod:`shepherd.paths` 同源（本卡 6a）.

钉住三件事：

1. **缺省根 = paths 出口**：``profile_files.profiles_root()`` 与
   ``paths.get_shepherd_home() + "/profiles"``（以及 ``get_profiles_dir()``）逐字相等。
   以前 ``filesystem.py``（已上移为 ``profile_files.py``）自己写死
   ``os.path.expanduser("~/.shepherd")``，于是
   ``paths`` 说 ``$SHEPHERD_HOME``、``profile_cli`` 说 ``$HOME/.shepherd`` —— 两个源。
2. **``--base-dir`` 的 argparse 缺省不再是字面量 ``~/.shepherd``**：那会让命令行
   **永远**传一个非空 base_dir，把「缺省 = ``$SHEPHERD_HOME``」的分支彻底旁路掉
   （设了环境变量也照样去读 ``$HOME/.shepherd``）。缺省必须是 ``None``。
3. **行为证据**：容器 / 测试隔离 / 继承不同 ``HOME`` 的子进程里，
   ``SHEPHERD_HOME=<真实例>`` + 不同 ``HOME`` 时 ``profile get`` 仍读到**真实例**的值
   （修复前它会报「profile 不存在」并指向 ``$HOME/.shepherd``）。

不测的东西：``paths`` 自身怎么解析环境变量（``tests/test_paths*`` 的活儿）、
``profile get`` 的输出契约（``tests/test_profile_get.py`` 的活儿）。
"""

from __future__ import annotations

import argparse
from pathlib import Path

import yaml

from shepherd import paths
from shepherd import profile_files as fs
from shepherd.profile_cli import profile as profile_cmd

#: 一份能过校验的最小 profile（``get`` 会先跑 error 档校验）。
DEMO = {
    "profile": {"id": "demo", "name": "演示"},
    "model": {
        "default": "m1",
        "api_key_env": "TEST_KEY",
        "context_length": 524_288,
    },
    "deployment": {"gateway_mode": "shared"},
    "security": {"approval_mode": "smart"},
}


def _make_instance(home: Path) -> Path:
    """在一块临时实例里放一个 ``demo`` profile · One profile in a temp instance."""
    cfg = home / "profiles" / "demo" / "profile.yaml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(yaml.safe_dump(DEMO, allow_unicode=True), encoding="utf-8")
    return home


def _ns(**kwargs) -> argparse.Namespace:
    base = {
        "command": "profile",
        "profile_action": "get",
        "id": "demo",
        "key": "model.context_length",
        "json": False,
        "all": False,
        "only_alive": False,
        "status": None,
        "base_dir": None,
    }
    base.update(kwargs)
    return argparse.Namespace(**base)


# ── 1. 两处根相等 ───────────────────────────────────────────────────


def test_profiles_root_equals_paths_exit(tmp_path, monkeypatch):
    """``profile_files.profiles_root()`` == ``paths`` 的两个出口（同一个根，不是两份）。"""
    home = tmp_path / "inst"
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)

    assert fs.profiles_root() == Path(paths.get_shepherd_home()) / "profiles"
    assert fs.profiles_root() == Path(paths.get_profiles_dir())


def test_profiles_root_follows_profiles_dir_override(tmp_path, monkeypatch):
    """``SHEPHERD_PROFILES_DIR`` 也归 paths 管 —— 本模块不另推一遍。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "inst"))
    monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(tmp_path / "elsewhere"))

    assert fs.profiles_root() == Path(paths.get_profiles_dir()) == tmp_path / "elsewhere"


def test_explicit_base_dir_still_wins(tmp_path, monkeypatch):
    """显式 ``base_dir`` 优先（测试与工具靠它隔离），且仍是 ``<base>/profiles``。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "inst"))
    base = tmp_path / "explicit"

    assert fs.profiles_root(str(base)) == base / "profiles"
    assert fs.resolve_home(str(base)) == base


# ── 2. argparse 缺省不再写死 ~/.shepherd ────────────────────────────


def test_cli_base_dir_default_is_none():
    """``--base-dir`` 缺省必须是 ``None``（解析权归 ``resolve_home``）.

    字面量缺省会让每个子命令都传一个非空 base_dir —— 路径唯一出口被整个旁路，
    「设了 ``SHEPHERD_HOME`` 却读写 ``$HOME/.shepherd``」正是这样发生的。
    """
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    profile_cmd.register_subparser(sub)

    for argv in (
        ["profile", "get", "demo", "model.context_length"],
        ["profile", "list"],
        ["profile", "validate"],
        ["profile", "show", "demo"],
    ):
        args = parser.parse_args(argv)
        assert args.base_dir is None, argv


# ── 3. 行为：HOME 不同时仍读 SHEPHERD_HOME 指向的实例 ────────────────


def test_get_reads_shepherd_home_not_home(tmp_path, monkeypatch, capsys):
    """不同 ``HOME`` + ``SHEPHERD_HOME`` ⇒ ``profile get`` 读的是 ``SHEPHERD_HOME``。

    修复前：``profile_cli`` 认 ``$HOME/.shepherd`` ⇒ 报「profile 不存在」并把
    **错误的路径**打给人看（写入面 ``set`` 更贵：会写错实例的 profile.yaml）。
    """
    instance = _make_instance(tmp_path / "instance")
    monkeypatch.setenv("SHEPHERD_HOME", str(instance))
    monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "hollow-home"))  # 空目录，没有 .shepherd
    monkeypatch.delenv("SHEPHERD_OVERRIDE_MODEL__CONTEXT_LENGTH", raising=False)

    rc = profile_cmd.handle_command(_ns())

    assert rc == 0, capsys.readouterr().err
    out = capsys.readouterr().out
    assert "model.context_length = 524288" in out
    assert "profiles/demo/profile.yaml" in out
