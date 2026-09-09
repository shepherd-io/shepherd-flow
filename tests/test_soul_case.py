"""soul 加载大小写兼容单测 — SOUL.md（大写规范名）优先，soul.md（小写历史）兜底。

回归：大写规范名 SOUL.md 此前未被 core.py 加载（只读小写 soul.md）。
"""

from __future__ import annotations

import os

import pytest

from shepherd.gateway.core import _load_profile_soul, _load_soul_file


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """把 SHEPHERD_HOME 指向临时目录，隔离真实实例。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    return tmp_path


def _mk_profile_soul(home: str, profile_id: str, content: str, *, uppercase: bool = True) -> str:
    """在临时 home 下建 profile 目录并写 soul 文件，返回 profile 目录。"""
    d = os.path.join(home, "profiles", profile_id)
    os.makedirs(d, exist_ok=True)
    name = "SOUL.md" if uppercase else "soul.md"
    with open(os.path.join(d, name), "w") as f:
        f.write(content)
    return d


def test_uppercase_soul_loaded(fake_home):
    """仅存在大写 SOUL.md → 正常加载（规范名）。"""
    _mk_profile_soul(fake_home, "alice", "# SOUL ALICE", uppercase=True)
    assert _load_profile_soul("alice") == "# SOUL ALICE"


def test_lowercase_soul_fallback(fake_home):
    """仅存在小写 soul.md → 兜底加载（历史文件兼容）。"""
    _mk_profile_soul(fake_home, "bob", "# SOUL BOB", uppercase=False)
    assert _load_profile_soul("bob") == "# SOUL BOB"


def test_uppercase_preferred_over_lowercase(fake_home):
    """同时存在 → 大写 SOUL.md 优先。"""
    d = _mk_profile_soul(fake_home, "carol", "# UPPER CASE", uppercase=True)
    with open(os.path.join(d, "soul.md"), "w") as f:
        f.write("# lower case")
    assert _load_profile_soul("carol") == "# UPPER CASE"


def test_missing_soul_returns_empty(fake_home):
    """无任何 soul 文件 → 返回空串，不抛错。"""
    assert _load_profile_soul("nobody") == ""


def test_soul_content_is_stripped(fake_home):
    """内容按原逻辑 strip（去掉首尾空白）。"""
    _mk_profile_soul(fake_home, "dave", "  \n# SOUL DAVE\n\n  ", uppercase=True)
    assert _load_profile_soul("dave") == "# SOUL DAVE"


def test_load_soul_file_missing_returns_empty(fake_home):
    """直接读取不存在的路径 → 空串（不抛错）。"""
    assert _load_soul_file(os.path.join(fake_home, "no-such-file.md"), "alice") == ""
