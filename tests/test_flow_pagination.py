"""``flow/pagination.py`` 单测（批 0）。

覆盖验收要求：游标篡改必须 400（``invalid_cursor``）、``limit`` 上限 200、禁止 offset。
"""

from __future__ import annotations

import pytest

from shepherd.flow import pagination as pg

SECRET = "unit-test-secret"


def test_roundtrip_cursor():
    cursor = pg.encode_cursor({"k": [1700000000000, "story-9"]}, secret=SECRET)
    assert cursor.startswith("v1.")
    assert pg.decode_cursor(cursor, secret=SECRET)["k"] == [1700000000000, "story-9"]


def test_roundtrip_from_sequence():
    cursor = pg.encode_cursor(["a", 1], secret=SECRET)
    assert pg.decode_cursor(cursor, secret=SECRET)["k"] == ["a", 1]


def test_tampered_payload_is_400():
    cursor = pg.encode_cursor({"k": ["a"]}, secret=SECRET)
    head, payload, sig = cursor.split(".")
    import base64
    import json

    new_payload = base64.urlsafe_b64encode(
        json.dumps({"k": ["evil"]}, separators=(",", ":")).encode()
    ).decode().rstrip("=")
    with pytest.raises(pg.CursorError) as exc:
        pg.decode_cursor(f"{head}.{new_payload}.{sig}", secret=SECRET)
    assert exc.value.http_status == 400
    assert exc.value.code == "invalid_cursor"


def test_tampered_signature_is_400():
    cursor = pg.encode_cursor({"k": ["a"]}, secret=SECRET)
    head, payload, sig = cursor.split(".")
    broken = sig[:-2] + ("AA" if sig[-2:] != "AA" else "BB")
    with pytest.raises(pg.CursorError) as exc:
        pg.decode_cursor(f"{head}.{payload}.{broken}", secret=SECRET)
    assert exc.value.http_status == 400


def test_cursor_signed_with_other_secret_is_400():
    cursor = pg.encode_cursor({"k": ["a"]}, secret="secret-one")
    with pytest.raises(pg.CursorError):
        pg.decode_cursor(cursor, secret="secret-two")


def test_wrong_version_and_garbage_are_400():
    for bad in ("v2.abc.def", "", "   ", "not-a-cursor", "v1.only-two"):
        with pytest.raises(pg.CursorError) as exc:
            pg.decode_cursor(bad, secret=SECRET)
        assert exc.value.http_status == 400


def test_oversized_cursor_is_400():
    with pytest.raises(pg.CursorError):
        pg.decode_cursor("v1." + "A" * (pg.MAX_CURSOR_BYTES + 10) + ".sig", secret=SECRET)


def test_encode_rejects_empty_keyset():
    with pytest.raises(pg.CursorError):
        pg.encode_cursor({"k": []}, secret=SECRET)


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, pg.LIMIT_DEFAULT),
        ("", pg.LIMIT_DEFAULT),
        ("abc", pg.LIMIT_DEFAULT),
        (0, 1),
        (-5, 1),
        (50, 50),
        (200, 200),
        (201, pg.LIMIT_MAX),
        (10_000, pg.LIMIT_MAX),
        ("75", 75),
    ],
)
def test_clamp_limit(raw, expected):
    assert pg.clamp_limit(raw) == expected


def test_limit_max_is_200():
    assert pg.LIMIT_MAX == 200
    assert pg.clamp_limit(10**9) == 200


def test_offset_is_forbidden():
    with pytest.raises(pg.PageError) as exc:
        pg.reject_offset({"offset": "200", "limit": "50"})
    assert exc.value.http_status == 400
    assert exc.value.code == "offset_not_supported"

    pg.reject_offset({"limit": "50", "cursor": "v1.x.y"})  # 不抛
    pg.reject_offset(None)  # 不抛


def test_page_has_no_next_cursor_on_last_page():
    rows = [{"id": i} for i in range(3)]
    result = pg.page(rows, limit=10, key_fn=lambda r: (r["id"],), secret=SECRET)
    assert result["items"] == rows
    assert result["next_cursor"] is None


def test_page_cursor_points_at_last_returned_row():
    rows = [{"id": i} for i in range(11)]  # 调用方多取一条
    result = pg.page(rows, limit=10, key_fn=lambda r: (r["id"],), secret=SECRET)
    assert len(result["items"]) == 10
    assert result["next_cursor"]
    assert pg.decode_cursor(result["next_cursor"], secret=SECRET)["k"] == [9]


def test_page_respects_limit_ceiling():
    rows = [{"id": i} for i in range(500)]
    result = pg.page(rows, limit=10_000, key_fn=lambda r: (r["id"],), secret=SECRET)
    assert len(result["items"]) == pg.LIMIT_MAX
    assert result["next_cursor"]


def test_page_empty_items():
    result = pg.page([], limit=10, secret=SECRET)
    assert result["items"] == []
    assert result["next_cursor"] is None


def test_secret_from_env(monkeypatch):
    monkeypatch.setenv(pg.CURSOR_SECRET_ENV, "env-secret")
    assert pg.secret_is_ephemeral() is False
    cursor = pg.encode_cursor({"k": ["x"]})  # 不传 secret ⇒ 读环境变量
    assert pg.decode_cursor(cursor)["k"] == ["x"]


def test_ephemeral_secret_does_not_raise(monkeypatch):
    monkeypatch.delenv(pg.CURSOR_SECRET_ENV, raising=False)
    assert pg.secret_is_ephemeral() is True
    cursor = pg.encode_cursor({"k": ["x"]})
    assert pg.decode_cursor(cursor)["k"] == ["x"]
