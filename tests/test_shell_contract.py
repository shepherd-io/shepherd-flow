"""壳契约（shell.json）加载逻辑。

重点不是「能用外部壳」，而是「外部壳坏了要退得回去」——
版本不匹配、缺文件、路径越界，都必须静默回落到内核自带的壳，并留下原因。
"""

from __future__ import annotations

import json

from shepherd.plugins.platforms.web.server import (
    SHELL_API_VERSION,
    STATIC_DIR,
    _load_shell,
)


def _make_shell(tmp_path, **over):
    root = tmp_path / "shepherd-web"
    (root / "ui").mkdir(parents=True)
    (root / "ui" / "index.html").write_text("<h1>ext</h1>", encoding="utf-8")
    (root / "ui" / "base.css").write_text("body{}", encoding="utf-8")
    data = {
        "api_version": SHELL_API_VERSION,
        "name": "shepherd-web",
        "version": "9.9.9",
        "ui": "ui",
    }
    data.update(over)
    (root / "shell.json").write_text(json.dumps(data), encoding="utf-8")
    return root


def _clear_env(monkeypatch):
    monkeypatch.delenv("WEB_UI_DIR", raising=False)


def test_no_external_shell_uses_bundled(monkeypatch):
    _clear_env(monkeypatch)
    path, meta = _load_shell(None)
    assert path == STATIC_DIR
    assert meta["source"] == "bundled"
    assert "reason" not in meta


def test_env_var_is_honoured(monkeypatch, tmp_path):
    root = _make_shell(tmp_path)
    monkeypatch.setenv("WEB_UI_DIR", str(root))
    path, meta = _load_shell(None)
    assert meta["source"] == "external"
    assert path == (root / "ui").resolve()


def test_explicit_arg_beats_env(monkeypatch, tmp_path):
    root = _make_shell(tmp_path)
    other = _make_shell(tmp_path / "other")
    monkeypatch.setenv("WEB_UI_DIR", str(other))
    path, meta = _load_shell(str(root))
    assert meta["source"] == "external"
    assert path == (root / "ui").resolve()


def test_missing_dir_falls_back(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    path, meta = _load_shell(str(tmp_path / "nope"))
    assert path == STATIC_DIR
    assert meta["source"] == "bundled"
    assert "不是目录" in meta["reason"]


def test_missing_contract_falls_back(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    root = tmp_path / "bare"
    root.mkdir()
    path, meta = _load_shell(str(root))
    assert path == STATIC_DIR
    assert "shell.json" in meta["reason"]


def test_version_mismatch_falls_back(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    root = _make_shell(tmp_path, api_version=SHELL_API_VERSION + 1)
    path, meta = _load_shell(str(root))
    assert path == STATIC_DIR
    assert "api_version" in meta["reason"]


def test_missing_index_falls_back(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    root = _make_shell(tmp_path)
    (root / "ui" / "index.html").unlink()
    path, meta = _load_shell(str(root))
    assert path == STATIC_DIR
    assert "index.html" in meta["reason"]


def test_ui_subdir_cannot_escape(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    root = _make_shell(tmp_path, ui="../outside")
    path, meta = _load_shell(str(root))
    assert path == STATIC_DIR
    assert "目录外" in meta["reason"]


def test_repo_root_not_served(monkeypatch, tmp_path):
    """只有 ui/ 对外；仓库根的 README 不能被 /ui/ 读出去。"""
    _clear_env(monkeypatch)
    root = _make_shell(tmp_path)
    (root / "README.md").write_text("secret", encoding="utf-8")
    path, meta = _load_shell(str(root))
    assert meta["source"] == "external"
    assert path.name == "ui"
    assert not (path / "README.md").exists()
