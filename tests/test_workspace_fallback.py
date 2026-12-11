"""空 ``SHEPHERD_WORKSPACE`` 不得把工具锚点落到进程 CWD。"""

from __future__ import annotations


def test_workspace_path_empty_env_falls_back_to_home(monkeypatch, tmp_path):
    from shepherd import paths

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_PROFILE", "demo")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", "")

    assert paths.get_workspace_path() == str(tmp_path / "workspaces" / "demo")


def test_workspace_path_whitespace_env_falls_back(monkeypatch, tmp_path):
    from shepherd import paths

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_PROFILE", "demo")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", "   ")

    assert paths.get_workspace_path() == str(tmp_path / "workspaces" / "demo")


def test_workspace_path_explicit_env_wins(monkeypatch, tmp_path):
    from shepherd import paths

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path / "custom"))

    assert paths.get_workspace_path("demo") == str(tmp_path / "custom")


def test_tools_do_not_fall_back_to_cwd(monkeypatch, tmp_path):
    """三个工具的空 env 锚点必须是 ``$SHEPHERD_HOME/workspaces/<profile>``。"""
    import importlib

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_PROFILE", "demo")
    monkeypatch.setenv("SHEPHERD_WORKSPACE", "")

    expected = tmp_path / "workspaces" / "demo"
    for name in ("read_file", "write_file", "terminal"):
        module = importlib.import_module(f"shepherd.tools.{name}")
        assert module._workspace_dir() == expected, name
        assert module._workspace_dir() != tmp_path.cwd()
