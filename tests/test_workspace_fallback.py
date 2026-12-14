"""空 ``SHEPHERD_WORKSPACE`` 不得把工具锚点落到进程 CWD。

⚠️ 布局取决于实例配置 ``workspace.mode``（``docs/design/configuration.md`` §3.1）：
默认 ``team`` ⇒ 团队根 ``$SHEPHERD_HOME/workspaces/team``；``solo`` ⇒ 按 profile 分目录。
本文件钉的是**空值语义**（空 / 纯空白 = 未设置），两种模式各验一遍 ——
无论哪种模式，锚点都不能是进程 CWD。
"""

from __future__ import annotations


def _write_mode(home, mode: str) -> None:
    """把 ``workspace.mode`` 落到实例共享配置（``$SHEPHERD_HOME/shared.yaml``）。"""
    (home / "shared.yaml").write_text(
        f"workspace:\n  mode: {mode}\n", encoding="utf-8"
    )


def test_workspace_path_empty_env_falls_back_to_home(monkeypatch, tmp_path):
    from shepherd import paths

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_PROFILE", "demo")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", "")

    assert paths.get_workspace_path() == str(tmp_path / "workspaces" / "team")


def test_workspace_path_whitespace_env_falls_back(monkeypatch, tmp_path):
    from shepherd import paths

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_PROFILE", "demo")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", "   ")

    assert paths.get_workspace_path() == str(tmp_path / "workspaces" / "team")


def test_workspace_path_empty_env_falls_back_in_solo_mode(monkeypatch, tmp_path):
    """单人安装（``solo``）：空 env ⇒ 仍按 profile 分目录（历史布局）。"""
    from shepherd import paths

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_PROFILE", "demo")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", "")
    _write_mode(tmp_path, "solo")

    assert paths.get_workspace_path() == str(tmp_path / "workspaces" / "demo")


def test_workspace_path_explicit_env_wins(monkeypatch, tmp_path):
    from shepherd import paths

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path / "custom"))
    _write_mode(tmp_path, "solo")

    assert paths.get_workspace_path("demo") == str(tmp_path / "custom")


def test_tools_do_not_fall_back_to_cwd(monkeypatch, tmp_path):
    """三个工具的空 env 锚点必须是 ``$SHEPHERD_HOME/workspaces/<profile>``（``solo``）."""
    import importlib

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_PROFILE", "demo")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", "")
    _write_mode(tmp_path, "solo")

    expected = tmp_path / "workspaces" / "demo"
    for name in ("read_file", "write_file", "terminal"):
        module = importlib.import_module(f"shepherd.tools.{name}")
        assert module._workspace_dir() == expected, name
        assert module._workspace_dir() != tmp_path.cwd()


def test_tools_use_the_team_root_in_team_mode(monkeypatch, tmp_path):
    """默认 ``team``：工具的锚点同样是团队根（工具只经 ``paths`` 出口，不自己拼）。"""
    import importlib

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_PROFILE", "demo")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", "")

    expected = tmp_path / "workspaces" / "team"
    for name in ("read_file", "write_file", "terminal"):
        module = importlib.import_module(f"shepherd.tools.{name}")
        assert module._workspace_dir() == expected, name
