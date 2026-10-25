"""垂类加载 · 纯逻辑单测（不起 HTTP）。"""

from __future__ import annotations

import textwrap

from shepherd.vertical import load


def _make(tmp_path, manifest: str):
    (tmp_path / "vertical.yaml").write_text(textwrap.dedent(manifest), encoding="utf-8")
    return tmp_path


def test_load_reads_manifest(tmp_path):
    root = _make(
        tmp_path,
        """
        api_version: 1
        name: hello
        display_name: 样板垂类
        ui:
          mode: shell
          panel: panel/index.html
          theme: ui/theme.css
        """,
    )
    (root / "panel").mkdir()
    (root / "panel" / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    (root / "ui").mkdir()
    (root / "ui" / "theme.css").write_text("body{}", encoding="utf-8")

    vert = load(root)
    assert vert is not None
    assert vert.name == "hello"
    assert vert.display_name == "样板垂类"
    assert vert.ui_mode == "shell"
    assert vert.panel == "panel/index.html"
    assert vert.theme == "ui/theme.css"


def test_missing_manifest_returns_none(tmp_path):
    assert load(tmp_path) is None


def test_wrong_api_version_returns_none(tmp_path):
    root = _make(tmp_path, "api_version: 2\nname: x\n")
    assert load(root) is None


def test_resolve_blocks_traversal(tmp_path):
    root = _make(tmp_path, "api_version: 1\nname: hello\n")
    (tmp_path / "secret.txt").write_text("nope", encoding="utf-8")
    vert = load(root)
    assert vert is not None
    assert vert.resolve("../secret.txt") is None
    assert vert.resolve("/etc/passwd") is None
    assert vert.resolve("panel/index.html") is not None


def test_declared_but_missing_panel_is_dropped(tmp_path):
    root = _make(
        tmp_path,
        """
        api_version: 1
        name: hello
        ui:
          mode: shell
          panel: panel/nope.html
        """,
    )
    vert = load(root)
    assert vert is not None
    assert vert.panel == ""       # 声明的文件不存在 ⇒ 当没声明，不甩 404 给用户
