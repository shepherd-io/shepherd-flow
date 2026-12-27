"""0.7.1 · #260 M1 · 自定义字段类型系统：11 种值类型的校验 / 编码 / 解码内核。

真源：`docs/design/custom-fields.md` §3.1（11 种值类型）/ §3.2（编码与类型化索引口径）/
§3.3（校验与错误码）。

覆盖口径：

1. **唯一入口** ``validate_and_encode`` 是全部 11 种类型的校验 / 编码入口；``decode`` 往返一致。
2. 正反例：NaN / Infinity、枚举外值、超长、``bool`` 的 1/0、``url`` scheme、
   ``date`` / ``datetime`` 时区、``multi_enum`` 去重 / 非法元素、``integer`` 拒绝字符串、
   ``number`` / ``integer`` 的 ``min`` / ``max``、``pattern``、``max_length``。
3. **类型化索引列值**：``number`` / ``integer`` / ``date`` / ``datetime`` → ``value_num``；
   ``bool`` → 0/1；``string`` / ``text`` / ``enum`` / ``url`` / ``user`` → ``value_text``；
   ``multi_enum`` → ``value_text`` 存规范 JSON；其余列为 ``None``。
4. **date / datetime 比较值钉死**：``date`` → UTC 00:00 的 epoch 毫秒；
   ``datetime`` → UTC epoch 毫秒（毫秒精度），``value_json`` 是规范 ISO（``...mmmZ``）。
5. 空值（``None``）按清除语义：返回 ``None``（不写 NULL 行）。
6. **稳定错误码**：``field_type_mismatch`` / ``field_value_not_allowed`` / ``field_required``
   / ``field_readonly`` / ``field_key_immutable`` / ``field_type_locked`` / ``unknown_field``
   —— 常量与 ``CustomFieldError.code`` 同一串（M2 映射 HTTP）。
7. ``canonical_filter_value``（过滤侧 literal 规范化，M5 复用）+ ``is_sortable``。
"""

from __future__ import annotations

import math
import sqlite3

import pytest

from shepherd.flow import custom_fields as cf
from shepherd.flow import db as flow_db

# ── helpers ────────────────────────────────────────────────────────────────


def _def(value_type: str, **extra: object) -> dict[str, object]:
    """最小字段定义（dict 形态；``sqlite3.Row`` 形态在专门的用例里验）。"""
    row: dict[str, object] = {"key": "f", "value_type": value_type}
    row.update(extra)
    return row


def _row_def(value_type: str, **extra: object) -> dict[str, object]:
    return _def(value_type, **extra)


def _code(fn, *args) -> str:
    """跑一次并返回稳定错误码（未抛 ``CustomFieldError`` ⇒ 断言失败）。"""
    with pytest.raises(cf.CustomFieldError) as exc_info:
        fn(*args)
    return exc_info.value.code


# ── ① 唯一入口 / 清除语义 ─────────────────────────────────────────────────


def test_clear_semantics_none_returns_none_for_every_type():
    """空值 = 清除：``None`` ⇒ ``None``（不写 NULL 值行），与类型无关。"""
    for value_type in cf.VALUE_TYPES:
        field_def = _def(value_type, enum_json='["a","b"]')
        assert cf.validate_and_encode(field_def, None) is None, value_type


def test_value_types_closed_set_matches_schema_check(tmp_path):
    """十一值闭集与迁移 068 的 ``value_type`` CHECK 是同一组（防两处漂移）。"""
    assert len(cf.VALUE_TYPES) == 11
    assert len(set(cf.VALUE_TYPES)) == 11
    db_path = str(tmp_path / "closed.db")
    flow_db.ensure_schema(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-1','P','P')")
        for index, value_type in enumerate(cf.VALUE_TYPES):
            conn.execute(
                "INSERT INTO field_defs (field_id, project_id, key, label, value_type)"
                " VALUES (?, 'prj-1', ?, ?, ?)",
                (f"fld_ok_{index:02d}", f"k{index:02d}", f"k{index:02d}", value_type),
            )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO field_defs (field_id, project_id, key, label, value_type)"
                " VALUES ('fld_bad', 'prj-1', 'bad', 'bad', 'money')"
            )
    finally:
        conn.close()


# ── ② 11 类型编码 / 解码往返 ──────────────────────────────────────────────


def _roundtrip(field_def, value, expected_json, expected_num, expected_text, decoded=None):
    value_json, value_num, value_text = cf.validate_and_encode(field_def, value)
    assert value_json == expected_json
    assert value_num == expected_num
    assert value_text == expected_text
    assert type(value_num) is type(expected_num)  # int 不悄悄变 float
    assert type(value_text) is type(expected_text)
    got = cf.decode(field_def, value_json)
    assert got == (value if decoded is None else decoded)
    # 往返自证：再编码一次得到逐字相同的三元组（同一语义值 ⇒ 同一编码）
    assert cf.validate_and_encode(field_def, got) == (value_json, value_num, value_text)


def test_string_and_text_encoding():
    _roundtrip(_def("string"), "hello", '"hello"', None, "hello")
    _roundtrip(_def("text"), "多行\ntext", '"多行\\ntext"', None, "多行\ntext")
    # 中文不转 \uXXXX（ensure_ascii=False 的稳定编码）
    _roundtrip(_def("string"), "中文", '"中文"', None, "中文")
    # 空串是合法 string（清除只认 None）
    _roundtrip(_def("string"), "", '""', None, "")


def test_integer_encoding():
    _roundtrip(_def("integer"), 42, "42", 42, None)
    _roundtrip(_def("integer"), 0, "0", 0, None)
    _roundtrip(_def("integer"), -7, "-7", -7, None)


def test_number_encoding_normalizes_int_to_float():
    # 3 与 3.0 是同一语义值 ⇒ 同一编码（value_json 稳定）
    _roundtrip(_def("number"), 3.0, "3.0", 3.0, None)
    _roundtrip(_def("number"), 12.5, "12.5", 12.5, None)
    _roundtrip(_def("number"), -0.25, "-0.25", -0.25, None)
    encoded = cf.validate_and_encode(_def("number"), 3)
    assert encoded == ("3.0", 3.0, None)
    assert cf.decode(_def("number"), "3") == 3.0  # 读侧统一成 float


def test_bool_encoding_index_is_zero_or_one():
    _roundtrip(_def("bool"), True, "true", 1, None)
    _roundtrip(_def("bool"), False, "false", 0, None)
    assert type(cf.validate_and_encode(_def("bool"), True)[1]) is int


def test_date_encoding_uses_utc_midnight_epoch_ms():
    # 钉死口径（设计 §3.1 / §3.2）：date → value_num = UTC 00:00 的 epoch 毫秒
    _roundtrip(_def("date"), "2026-11-28", '"2026-11-28"', 1795824000000, None)
    _roundtrip(_def("date"), "1970-01-01", '"1970-01-01"', 0, None)
    _roundtrip(_def("date"), "1969-12-31", '"1969-12-31"', -86400000, None)
    # 闰年 / 跨年边界
    _roundtrip(_def("date"), "2028-02-29", '"2028-02-29"', 1835395200000, None)
    assert cf.validate_and_encode(_def("date"), "2026-11-28")[1] % 86_400_000 == 0


def test_datetime_encoding_uses_utc_epoch_ms_and_canonical_iso():
    # 钉死口径：value_num = UTC epoch 毫秒（毫秒精度），value_json = 规范 ISO（...mmmZ）
    _roundtrip(
        _def("datetime"),
        "2026-11-28T10:00:00Z",
        '"2026-11-28T10:00:00.000Z"',
        1795860000000,
        None,
        decoded="2026-11-28T10:00:00.000Z",
    )
    # +08:00 折算成 UTC（同一语义值 ⇒ 同一编码，不产生两条记录）
    assert cf.validate_and_encode(_def("datetime"), "2026-11-28T18:00:00+08:00") == (
        '"2026-11-28T10:00:00.000Z"',
        1795860000000,
        None,
    )
    # 亚毫秒截断（毫秒精度）
    assert cf.validate_and_encode(_def("datetime"), "2026-11-28T10:00:00.123456Z") == (
        '"2026-11-28T10:00:00.123Z"',
        1795860000123,
        None,
    )
    # 两值可比较（比较值就是 value_num）
    earlier = cf.validate_and_encode(_def("datetime"), "2026-11-28T09:59:59.999Z")[1]
    later = cf.validate_and_encode(_def("datetime"), "2026-11-28T10:00:00.000Z")[1]
    assert earlier < later
    assert later - earlier == 1


def test_enum_and_multi_enum_encoding():
    field_def = _def("enum", enum_json='["low","medium","high"]')
    _roundtrip(field_def, "high", '"high"', None, "high")

    multi = _def("multi_enum", enum_json='["a","b","c"]')
    # 去重 + 保持输入顺序；value_text 与 value_json 同为规范 JSON
    _roundtrip(multi, ["b", "a", "b"], '["b","a"]', None, '["b","a"]', decoded=["b", "a"])
    _roundtrip(multi, ["c"], '["c"]', None, '["c"]')
    # 空数组是合法值（不是清除：只有 None 才是清除）
    _roundtrip(multi, [], "[]", None, "[]")


def test_user_and_url_encoding():
    _roundtrip(
        _def("user"),
        "user-7c1a9b3d",
        '"user-7c1a9b3d"',
        None,
        "user-7c1a9b3d",
    )
    _roundtrip(_def("user"), "human-owner", '"human-owner"', None, "human-owner")
    _roundtrip(
        _def("url"),
        "https://example.com/docs?q=1#frag",
        '"https://example.com/docs?q=1#frag"',
        None,
        "https://example.com/docs?q=1#frag",
    )
    _roundtrip(_def("url"), "http://example.com", '"http://example.com"', None, "http://example.com")


# ── ③ 正反例：错误码 ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value_type", "value"),
    [
        ("string", 123),
        ("string", True),
        ("text", ["a"]),
        ("integer", "42"),  # 不接受字符串隐式转换
        ("integer", 4.2),  # 浮点不是整数
        ("integer", True),  # bool 不是 integer
        ("number", "1.5"),
        ("number", True),
        ("bool", 1),  # true ≠ 1
        ("bool", 0),
        ("bool", "true"),
        ("date", 20261128),
        ("datetime", 1795946400000),
        ("enum", 1),
        ("multi_enum", "a"),
        ("multi_enum", [1]),
        ("user", 42),
        ("url", 42),
    ],
)
def test_type_mismatch_rejects_wrong_json_types(value_type, value):
    field_def = _def(value_type, enum_json='["a","b"]')
    assert _code(cf.validate_and_encode, field_def, value) == cf.CODE_FIELD_TYPE_MISMATCH


def test_integer_rejects_bool_and_string_but_accepts_int():
    field_def = _def("integer")
    assert cf.validate_and_encode(field_def, 7) == ("7", 7, None)
    assert _code(cf.validate_and_encode, field_def, "7") == cf.CODE_FIELD_TYPE_MISMATCH
    assert _code(cf.validate_and_encode, field_def, True) == cf.CODE_FIELD_TYPE_MISMATCH
    assert _code(cf.validate_and_encode, field_def, False) == cf.CODE_FIELD_TYPE_MISMATCH


def test_bool_rejects_one_and_zero():
    field_def = _def("bool")
    assert cf.validate_and_encode(field_def, True) == ("true", 1, None)
    assert cf.validate_and_encode(field_def, False) == ("false", 0, None)
    for bad in (1, 0, "true", "false", None if False else 1.0):
        assert _code(cf.validate_and_encode, field_def, bad) == cf.CODE_FIELD_TYPE_MISMATCH


def test_number_rejects_nan_and_infinity():
    field_def = _def("number")
    for bad in (math.nan, math.inf, -math.inf, float("nan"), float("inf")):
        assert _code(cf.validate_and_encode, field_def, bad) == cf.CODE_FIELD_VALUE_NOT_ALLOWED
    # 正常有限值照收
    assert cf.validate_and_encode(field_def, 0.1) == ("0.1", 0.1, None)
    # 超大整数转 float 溢出 ⇒ 拒绝（不抛 OverflowError）
    assert (
        _code(cf.validate_and_encode, field_def, 10**400) == cf.CODE_FIELD_VALUE_NOT_ALLOWED
    )


def test_integer_out_of_int64_range_is_rejected():
    field_def = _def("integer")
    assert _code(cf.validate_and_encode, field_def, 2**63) == cf.CODE_FIELD_VALUE_NOT_ALLOWED
    assert _code(cf.validate_and_encode, field_def, -(2**63) - 1) == cf.CODE_FIELD_VALUE_NOT_ALLOWED
    assert cf.validate_and_encode(field_def, 2**63 - 1) == (str(2**63 - 1), 2**63 - 1, None)


def test_string_and_text_max_length_defaults_and_override():
    assert _code(cf.validate_and_encode, _def("string"), "x" * 501) == cf.CODE_FIELD_VALUE_NOT_ALLOWED
    assert cf.validate_and_encode(_def("string"), "x" * 500)[2] == "x" * 500
    assert _code(cf.validate_and_encode, _def("text"), "x" * 20001) == (
        cf.CODE_FIELD_VALUE_NOT_ALLOWED
    )
    assert cf.validate_and_encode(_def("text"), "x" * 20000)[1] is None
    # max_length 可调（收窄与放宽都按定义走）
    tight = _def("string", validation_json='{"max_length":3}')
    assert cf.validate_and_encode(tight, "abc")[2] == "abc"
    assert _code(cf.validate_and_encode, tight, "abcd") == cf.CODE_FIELD_VALUE_NOT_ALLOWED
    wide = _def("string", validation_json='{"max_length":1000}')
    assert len(cf.validate_and_encode(wide, "x" * 900)[2]) == 900


def test_url_scheme_and_shape():
    field_def = _def("url")
    ok = ("http://example.com", "https://example.com/a/b?c=1", "HTTPS://Example.com")
    for value in ok:
        assert cf.validate_and_encode(field_def, value)[2] == value
    for bad in (
        "ftp://example.com",
        "javascript:alert(1)",
        "example.com",  # 无 scheme
        "https://",  # 无主机
        "/relative/path",
        "https://example.com/a b",  # 含空白
        "",
    ):
        assert _code(cf.validate_and_encode, field_def, bad) == cf.CODE_FIELD_VALUE_NOT_ALLOWED, bad
    assert _code(cf.validate_and_encode, field_def, "https://example.com/" + "x" * 2000) == (
        cf.CODE_FIELD_VALUE_NOT_ALLOWED
    )


def test_date_rejects_illegal_calendar_days_and_formats():
    field_def = _def("date")
    for bad in ("2026-02-30", "2026-13-01", "2026-1-1", "20261128", "2026/11/28", "2026-11-28T00:00:00Z", ""):
        assert _code(cf.validate_and_encode, field_def, bad) == cf.CODE_FIELD_VALUE_NOT_ALLOWED, bad


def test_datetime_requires_timezone_and_valid_iso():
    field_def = _def("datetime")
    # 不带时区 = 歧义 ⇒ 拒绝（§3.1「带时区或统一按 UTC」）
    for bad in (
        "2026-11-28T10:00:00",  # 裸时间
        "2026-11-28",  # 裸日期不是 datetime
        "2026-11-28 10:00:00",  # 无时区
        "not-a-datetime",
        "",
        "   ",
    ):
        assert _code(cf.validate_and_encode, field_def, bad) == cf.CODE_FIELD_VALUE_NOT_ALLOWED, bad
    # 带偏移量 / Z 都收
    assert cf.validate_and_encode(field_def, "2026-11-28T10:00:00+00:00")[0] == (
        '"2026-11-28T10:00:00.000Z"'
    )
    assert cf.validate_and_encode(field_def, "2026-11-28T10:00:00-05:00")[0] == (
        '"2026-11-28T15:00:00.000Z"'
    )


def test_enum_must_be_in_enum_json():
    field_def = _def("enum", enum_json='["low","medium","high"]')
    assert cf.validate_and_encode(field_def, "medium")[2] == "medium"
    assert _code(cf.validate_and_encode, field_def, "urgent") == cf.CODE_FIELD_VALUE_NOT_ALLOWED
    assert _code(cf.validate_and_encode, field_def, "") == cf.CODE_FIELD_VALUE_NOT_ALLOWED
    # 没有 enum_json（空数组）⇒ 任何值都不合法（fail-closed）
    assert _code(cf.validate_and_encode, _def("enum"), "anything") == (
        cf.CODE_FIELD_VALUE_NOT_ALLOWED
    )


def test_multi_enum_dedupes_and_rejects_unknown_items():
    field_def = _def("multi_enum", enum_json='["a","b","c"]')
    assert cf.validate_and_encode(field_def, ["c", "a", "c"])[0] == '["c","a"]'
    assert _code(cf.validate_and_encode, field_def, ["a", "zzz"]) == (
        cf.CODE_FIELD_VALUE_NOT_ALLOWED
    )
    assert _code(cf.validate_and_encode, field_def, ["a", 2]) == cf.CODE_FIELD_TYPE_MISMATCH
    assert _code(cf.validate_and_encode, field_def, {"a": 1}) == cf.CODE_FIELD_TYPE_MISMATCH


def test_user_format_check():
    field_def = _def("user")
    assert cf.validate_and_encode(field_def, "agent:reviewer-bot")[2] == "agent:reviewer-bot"
    for bad in ("", " ", "-leading-dash", "has space", "x" * 129, "bad/slash"):
        assert _code(cf.validate_and_encode, field_def, bad) == cf.CODE_FIELD_VALUE_NOT_ALLOWED, bad


def test_min_max_constraints_for_numbers_and_dates():
    bounded_int = _def("integer", validation_json='{"min":1,"max":10}')
    assert cf.validate_and_encode(bounded_int, 1)[1] == 1
    assert cf.validate_and_encode(bounded_int, 10)[1] == 10
    assert _code(cf.validate_and_encode, bounded_int, 0) == cf.CODE_FIELD_VALUE_NOT_ALLOWED
    assert _code(cf.validate_and_encode, bounded_int, 11) == cf.CODE_FIELD_VALUE_NOT_ALLOWED

    bounded_num = _def("number", validation_json='{"min":0.0,"max":1.5}')
    assert cf.validate_and_encode(bounded_num, 1.5)[1] == 1.5
    assert _code(cf.validate_and_encode, bounded_num, 1.6) == cf.CODE_FIELD_VALUE_NOT_ALLOWED
    assert _code(cf.validate_and_encode, bounded_num, -0.1) == cf.CODE_FIELD_VALUE_NOT_ALLOWED

    bounded_date = _def("date", validation_json='{"min":"2026-01-01","max":"2026-12-31"}')
    assert cf.validate_and_encode(bounded_date, "2026-06-15")[1] == 1781481600000
    assert _code(cf.validate_and_encode, bounded_date, "2025-12-31") == (
        cf.CODE_FIELD_VALUE_NOT_ALLOWED
    )
    assert cf.validate_and_encode(bounded_date, "2026-01-01")[1] == 1767225600000
    assert cf.validate_and_encode(bounded_date, "2026-12-31")[1] == 1798675200000
    assert _code(cf.validate_and_encode, bounded_date, "2027-01-01") == (
        cf.CODE_FIELD_VALUE_NOT_ALLOWED
    )

    bounded_dt = _def(
        "datetime",
        validation_json='{"min":"2026-01-01T00:00:00Z","max":"2026-12-31T23:59:59Z"}',
    )
    assert cf.validate_and_encode(bounded_dt, "2026-06-15T12:00:00Z")[1] == 1781524800000
    assert _code(cf.validate_and_encode, bounded_dt, "2025-12-31T23:59:59Z") == (
        cf.CODE_FIELD_VALUE_NOT_ALLOWED
    )
    assert _code(cf.validate_and_encode, bounded_dt, "2027-01-01T00:00:00Z") == (
        cf.CODE_FIELD_VALUE_NOT_ALLOWED
    )


def test_pattern_constraint_uses_fullmatch():
    field_def = _def("string", validation_json='{"pattern":"[A-Z]{2}-[0-9]{3}"}')
    assert cf.validate_and_encode(field_def, "AB-123")[2] == "AB-123"
    assert _code(cf.validate_and_encode, field_def, "xxAB-123") == cf.CODE_FIELD_VALUE_NOT_ALLOWED
    assert _code(cf.validate_and_encode, field_def, "AB-1234") == cf.CODE_FIELD_VALUE_NOT_ALLOWED


def test_unknown_validation_keys_are_ignored():
    """§2.1「不解释未知键」：未知键不报错、不影响校验。"""
    field_def = _def("string", validation_json='{"foo":"bar","unit":"pt","label_hint":"x"}')
    assert cf.validate_and_encode(field_def, "ok")[2] == "ok"


# ── ④ 定义错误（不是取值错误）────────────────────────────────────────────


def test_invalid_field_definition_raises_definition_error():
    with pytest.raises(cf.CustomFieldDefinitionError):
        cf.validate_and_encode(_def("money"), 1)
    with pytest.raises(cf.CustomFieldDefinitionError):
        cf.validate_and_encode(_def("enum", enum_json="not-json"), "a")
    with pytest.raises(cf.CustomFieldDefinitionError):
        cf.validate_and_encode(_def("enum", enum_json='{"a":1}'), "a")
    with pytest.raises(cf.CustomFieldDefinitionError):
        cf.validate_and_encode(_def("enum", enum_json='[1,2]'), "a")
    with pytest.raises(cf.CustomFieldDefinitionError):
        cf.validate_and_encode(_def("string", validation_json="nope"), "a")
    with pytest.raises(cf.CustomFieldDefinitionError):
        cf.validate_and_encode(_def("string", validation_json="[]"), "a")
    with pytest.raises(cf.CustomFieldDefinitionError):
        cf.validate_and_encode(_def("string", validation_json='{"max_length":-1}'), "a")
    with pytest.raises(cf.CustomFieldDefinitionError):
        cf.validate_and_encode(_def("string", validation_json='{"pattern":"("}'), "a")
    with pytest.raises(cf.CustomFieldDefinitionError):
        cf.validate_and_encode(_def("integer", validation_json='{"min":"1"}'), 1)


# ── ⑤ 读侧 decode ──────────────────────────────────────────────────────────


def test_decode_handles_missing_and_bad_encoding():
    field_def = _def("integer")
    assert cf.decode(field_def, None) is None
    assert cf.decode(field_def, "") is None
    assert cf.decode(field_def, "   ") is None
    assert _code(cf.decode, field_def, "not-json") == cf.CODE_FIELD_TYPE_MISMATCH
    assert _code(cf.decode, field_def, "1.5") == cf.CODE_FIELD_TYPE_MISMATCH
    assert _code(cf.decode, field_def, '"1"') == cf.CODE_FIELD_TYPE_MISMATCH
    assert _code(cf.decode, field_def, "true") == cf.CODE_FIELD_TYPE_MISMATCH
    assert _code(cf.decode, _def("string"), "123") == cf.CODE_FIELD_TYPE_MISMATCH
    assert _code(cf.decode, _def("multi_enum"), '"a"') == cf.CODE_FIELD_TYPE_MISMATCH


def test_decode_does_not_rerun_constraints_on_historical_values():
    """历史值不因定义后续收紧而读不出来（枚举删项 / max_length 调小 / 越界）。"""
    field_def = _def("enum", enum_json='["a"]')
    assert cf.decode(field_def, '"removed_option"') == "removed_option"
    tight = _def("string", validation_json='{"max_length":2}')
    assert cf.decode(tight, '"longer than two"') == "longer than two"
    old_int = _def("integer", validation_json='{"max":1}')
    assert cf.decode(old_int, "999") == 999


# ── ⑥ 稳定错误码 + 异常形态 ────────────────────────────────────────────────


def test_stable_error_codes_and_exception_shape():
    assert cf.CODE_UNKNOWN_FIELD == "unknown_field"
    assert cf.CODE_FIELD_TYPE_MISMATCH == "field_type_mismatch"
    assert cf.CODE_FIELD_VALUE_NOT_ALLOWED == "field_value_not_allowed"
    assert cf.CODE_FIELD_REQUIRED == "field_required"
    assert cf.CODE_FIELD_READONLY == "field_readonly"
    assert cf.CODE_FIELD_KEY_IMMUTABLE == "field_key_immutable"
    assert cf.CODE_FIELD_TYPE_LOCKED == "field_type_locked"
    assert cf.ERROR_CODES == {
        "unknown_field",
        "field_type_mismatch",
        "field_value_not_allowed",
        "field_required",
        "field_readonly",
        "field_key_immutable",
        "field_type_locked",
    }

    err = cf.CustomFieldError(cf.CODE_FIELD_VALUE_NOT_ALLOWED, "boom", field_key="severity")
    assert isinstance(err, ValueError)
    assert err.code == "field_value_not_allowed"
    assert err.to_detail() == {"field_key": "severity"}
    assert str(err) == "boom"

    # 校验错误带 field_key（批量写靠它定位到具体字段）+ 具体 reason
    with pytest.raises(cf.CustomFieldError) as exc_info:
        cf.validate_and_encode(_def("integer", key="story_points"), "1")
    details = exc_info.value.to_detail()
    assert exc_info.value.code == "field_type_mismatch"
    assert details["field_key"] == "story_points"
    assert details["value_type"] == "integer"
    assert details["actual_type"] == "str"


def test_required_fields_error_carries_missing_fields():
    err = cf.required_fields_error(["severity", "due_date"])
    assert err.code == cf.CODE_FIELD_REQUIRED
    assert err.to_detail()["missing_fields"] == ["severity", "due_date"]
    assert cf.required_fields_error([]).to_detail()["missing_fields"] == []


def test_definition_update_checks_emit_key_immutable_and_type_locked():
    field_def = _def("number", key="story_points")
    # 同值更新放行
    cf.check_definition_update(field_def, key="story_points", value_type="number", has_values=True)
    # 改 key ⇒ field_key_immutable（即使没有值）
    with pytest.raises(cf.CustomFieldError) as exc_info:
        cf.check_definition_update(field_def, key="points")
    assert exc_info.value.code == cf.CODE_FIELD_KEY_IMMUTABLE
    assert exc_info.value.to_detail()["field_key"] == "story_points"
    # 有值改类型 ⇒ field_type_locked
    with pytest.raises(cf.CustomFieldError) as exc_info:
        cf.check_definition_update(field_def, value_type="integer", has_values=True)
    assert exc_info.value.code == cf.CODE_FIELD_TYPE_LOCKED
    # 没值改类型 ⇒ 放行（要改类型就新建字段并迁移取值 —— 这是 M2 的定义更新路径）
    cf.check_definition_update(field_def, value_type="integer", has_values=False)


def test_is_valid_key():
    assert cf.is_valid_key("story_points")
    assert cf.is_valid_key("a1")
    assert not cf.is_valid_key("a")  # 至少 2 字符
    assert not cf.is_valid_key("StoryPoints")  # 大写
    assert not cf.is_valid_key("1abc")
    assert not cf.is_valid_key("has-dash")
    assert not cf.is_valid_key("x" * 41)
    assert not cf.is_valid_key(None)


# ── ⑦ 过滤侧：canonical_filter_value / is_sortable ─────────────────────────


def test_canonical_filter_value_maps_each_type_to_its_index_column():
    assert cf.canonical_filter_value(_def("integer"), 5) == ("value_num", 5)
    assert cf.canonical_filter_value(_def("number"), 2) == ("value_num", 2.5 - 0.5)
    assert cf.canonical_filter_value(_def("bool"), True) == ("value_num", 1)
    assert cf.canonical_filter_value(_def("date"), "2026-01-02") == ("value_num", 1767312000000)
    assert cf.canonical_filter_value(_def("datetime"), "2026-01-02T00:00:00Z") == (
        "value_num",
        1767312000000,
    )
    assert cf.canonical_filter_value(_def("string"), "abc") == ("value_text", "abc")
    assert cf.canonical_filter_value(_def("text"), "abc") == ("value_text", "abc")
    assert cf.canonical_filter_value(_def("url"), "https://x.io") == ("value_text", "https://x.io")
    assert cf.canonical_filter_value(_def("user"), "human-1") == ("value_text", "human-1")
    assert cf.canonical_filter_value(_def("enum", enum_json='["a","b"]'), "b") == (
        "value_text",
        "b",
    )


def test_canonical_filter_value_for_multi_enum_scalar_and_list():
    field_def = _def("multi_enum", enum_json='["a","b","c"]')
    # 标量 = 「任一命中」（单个枚举字符串）
    assert cf.canonical_filter_value(field_def, "b") == ("value_json", "b")
    # 列表 = 「全部包含」（去重保序的枚举列表）
    assert cf.canonical_filter_value(field_def, ["c", "a", "c"]) == ("value_json", ["c", "a"])


def test_canonical_filter_value_rejects_none_and_uses_same_validation():
    assert _code(cf.canonical_filter_value, _def("integer"), None) == (
        cf.CODE_FIELD_VALUE_NOT_ALLOWED
    )
    # literal 与写入走同一套校验（类型不符 / 枚举外值照旧被拒）
    assert _code(cf.canonical_filter_value, _def("integer"), "5") == cf.CODE_FIELD_TYPE_MISMATCH
    assert _code(
        cf.canonical_filter_value, _def("enum", enum_json='["a"]'), "zzz"
    ) == cf.CODE_FIELD_VALUE_NOT_ALLOWED
    assert _code(cf.canonical_filter_value, _def("multi_enum", enum_json='["a"]'), 1) == (
        cf.CODE_FIELD_TYPE_MISMATCH
    )


def test_is_sortable_only_for_numeric_and_temporal_types():
    sortable = {vt for vt in cf.VALUE_TYPES if cf.is_sortable(_def(vt))}
    assert sortable == {"integer", "number", "date", "datetime"}
    assert cf.SORTABLE_VALUE_TYPES == ("integer", "number", "date", "datetime")


# ── ⑧ sqlite3.Row 形态的 field_def 也能用（读库真行直接喂）──────────────────


def test_accepts_sqlite_row_field_def(tmp_path):
    db_path = str(tmp_path / "row.db")
    flow_db.ensure_schema(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-1','P','P')")
        conn.execute(
            "INSERT INTO field_defs (field_id, project_id, key, label, value_type,"
            " enum_json, validation_json) VALUES ('fld_1','prj-1','severity','Severity',"
            " 'enum','[\"low\",\"high\"]','{\"max_length\":10}')"
        )
        conn.commit()
        row = conn.execute("SELECT * FROM field_defs WHERE field_id = 'fld_1'").fetchone()
        assert cf.validate_and_encode(row, "high") == ('"high"', None, "high")
        assert cf.decode(row, '"high"') == "high"
        assert cf.canonical_filter_value(row, "low") == ("value_text", "low")
        assert _code(cf.validate_and_encode, row, "urgent") == cf.CODE_FIELD_VALUE_NOT_ALLOWED
    finally:
        conn.close()
