"""网页通道 · 登录与会话单测（不启 HTTP）。"""

from __future__ import annotations

import time

import pytest

from shepherd.plugins.platforms.web.auth import (
    COOKIE_MAX_AGE,
    SESSION_TTL,
    AuthStore,
    check_password,
    hash_password,
    load_flute_token,
    save_flute_token,
)


@pytest.fixture()
def store(tmp_path):
    return AuthStore(str(tmp_path / "web.db"))


def test_password_roundtrip():
    salt, digest = hash_password("correct horse battery")
    assert check_password("correct horse battery", salt, digest) is True
    assert check_password("wrong password", salt, digest) is False


def test_password_salted_differently():
    a = hash_password("same-password")
    b = hash_password("same-password")
    assert a[0] != b[0]
    assert a[1] != b[1]


def test_create_and_verify(store):
    store.create_user("alice", "s3cret-pass")
    user = store.verify("alice", "s3cret-pass")
    assert user is not None
    assert user.username == "alice"
    assert store.verify("alice", "nope") is None
    assert store.verify("nobody", "whatever") is None


def test_short_password_rejected(store):
    with pytest.raises(ValueError):
        store.create_user("bob", "short")


def test_session_lifecycle(store):
    user, _ = store.create_user("carol", "long-enough-pw")
    token = store.new_session(user.id, "1.2.3.4", "pytest")
    assert store.get_session(token).username == "carol"
    store.delete_session(token)
    assert store.get_session(token) is None


def test_session_expiry(store):
    user, _ = store.create_user("dave", "long-enough-pw")
    token = store.new_session(user.id)
    with store._conn() as c:  # noqa: SLF001 - 测试要故意把会话改过期
        c.execute("UPDATE web_sessions SET expires_at=?", (time.time() - 1,))
    assert store.get_session(token) is None


def test_token_is_not_stored_plaintext(store):
    user, _ = store.create_user("erin", "long-enough-pw")
    token = store.new_session(user.id)
    with store._conn() as c:  # noqa: SLF001
        rows = c.execute("SELECT token_hash FROM web_sessions").fetchall()
    assert all(r["token_hash"] != token for r in rows)


def test_fail_counting(store):
    assert store.recent_fails("9.9.9.9") == 0
    for _ in range(3):
        store.record_fail("9.9.9.9", "alice")
    assert store.recent_fails("9.9.9.9") == 3
    store.clear_fails("9.9.9.9")
    assert store.recent_fails("9.9.9.9") == 0


def test_password_change(store):
    store.create_user("frank", "old-password")
    assert store.set_password("frank", "new-password") is True
    assert store.verify("frank", "old-password") is None
    assert store.verify("frank", "new-password") is not None


def test_bootstrap_requires_setup(store):
    user, code = store.create_user("grace", bootstrap=True)
    assert user.username == "grace"
    assert code
    # 没设口令前，任何口令都登不上
    assert store.verify("grace", "") is None
    assert store.verify("grace", code) is None
    # 错的初始口令不行
    assert store.complete_setup("grace", "wrong-code", "new-password-1") is False
    # 对的可以，且只能用一次
    assert store.complete_setup("grace", code, "new-password-1") is True
    assert store.complete_setup("grace", code, "new-password-2") is False
    assert store.verify("grace", "new-password-1") is not None


def test_bootstrap_code_not_stored_plaintext(store):
    _, code = store.create_user("heidi", bootstrap=True)
    with store._conn() as c:  # noqa: SLF001
        row = c.execute("SELECT setup_hash FROM web_users WHERE username='heidi'").fetchone()
    assert row["setup_hash"] and row["setup_hash"] != code


def test_flute_token_file_permissions(tmp_path):
    path = save_flute_token(str(tmp_path), "alice", "tok-123")
    assert oct(path and __import__("os").stat(path).st_mode & 0o777) == "0o600"
    assert load_flute_token(str(tmp_path), "alice") == "tok-123"
    assert load_flute_token(str(tmp_path), "nobody") == ""


def test_cookie_outlives_idle_window():
    """浏览器 cookie 比服务端空闲窗口长 —— 先别让浏览器把票扔了。"""
    assert COOKIE_MAX_AGE > SESSION_TTL


def test_refresh_cookies_pushes_browser_deadline():
    """每次打开页面都把寿命往后推，长期在用的人不会撞上硬上限。"""
    from aiohttp import web

    from shepherd.plugins.platforms.web.server import _refresh_cookies

    class _Req:
        headers = {}
        scheme = "http"
        cookies = {"sh_session": "tok", "sh_csrf": "csrf-tok"}

    resp = web.Response(text="ok")
    _refresh_cookies(_Req(), resp)

    assert resp.cookies["sh_session"].value == "tok"
    assert resp.cookies["sh_session"]["max-age"] == str(COOKIE_MAX_AGE)
    assert resp.cookies["sh_csrf"].value == "csrf-tok"


def test_refresh_cookies_noop_without_session():
    from aiohttp import web

    from shepherd.plugins.platforms.web.server import _refresh_cookies

    class _Req:
        headers = {}
        scheme = "http"
        cookies = {}

    resp = web.Response(text="ok")
    _refresh_cookies(_Req(), resp)
    assert not resp.cookies
