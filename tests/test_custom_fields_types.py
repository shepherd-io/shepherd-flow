"""自定义字段 v3 · M1（0.7.1 / #260）—— 纯编码模块 11 类型 / decode / filter.

覆盖 `src/shepherd/flow/custom_fields.py`：11 种值类型的正例编码、负例（NaN/Infinity、
枚举外值、超长、pattern、min-max、bool 1 / integer 字符串、无时区 datetime、url scheme、
multi_enum 去重与非法项）、`decode` 只校验形状、`canonical_filter_value` 与写入侧同一
编码函数（datetime 时区等价）、`validate_source`、`FIELD_KEY_RE`、稳定错误码。

枚举选项对象（M1-fix）：`enum_json` 为 `[{"id","label","disabled","order"}, ...]` ——
选项解析 / 校验（`resolve_enum_options`）、`disabled` 选项拒新写但存量值仍可读 / 可过滤、
`id` / `label` / `order` 字段内唯一与非法形状（旧字符串数组一律拒）、legacy 迁移转换。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from shepherd.flow import custom_fields as cf

# ── ⑦ 纯模块：11 种值类型编码 / 负例 / decode / filter ────────────────────

#: enum 选项对象数组（新形态）：dev / prod 两项均启用。
OPTIONS_DEV_PROD = (
    '[{"id":"opt_dev","label":"dev","disabled":false,"order":0},'
    '{"id":"opt_prod","label":"prod","disabled":false,"order":1}]'
)

#: 含 disabled 选项的 enum：retired 已禁用。
OPTIONS_DISABLED = (
    '[{"id":"opt_a","label":"active","disabled":false,"order":0},'
    '{"id":"opt_old","label":"retired","disabled":true,"order":1}]'
)

#: 含 disabled 选项的 multi_enum：b 已禁用（省略 disabled 视作 false）。
OPTIONS_MULTI_DISABLED = (
    '[{"id":"opt_a","label":"a","order":0},'
    '{"id":"opt_b","label":"b","disabled":true,"order":1},'
    '{"id":"opt_c","label":"c","order":2}]'
)


def _def(value_type: str, **kw):
    d = {"key": "probe", "value_type": value_type, "validation_json": "{}", "enum_json": "[]"}
    d.update(kw)
    return d


def _enum_def(**kw):
    return _def("enum", enum_json=OPTIONS_DEV_PROD, **kw)


def _multi_def():
    return _def(
        "multi_enum",
        enum_json=(
            '[{"id":"opt_b","label":"b","order":2},'
            '{"id":"opt_a","label":"a","order":0},'
            '{"id":"opt_c","label":"c","order":1}]'
        ),
    )


@pytest.mark.parametrize(
    "field_def,value,expect_json,expect_num,expect_text",
    [
        (_def("string"), "hello", '"hello"', None, "hello"),
        (_def("text"), "long text", '"long text"', None, "long text"),
        (_def("integer"), 3, "3", 3, None),
        (_def("number"), 3, "3.0", 3.0, None),
        (_def("number"), 1.5, "1.5", 1.5, None),
        (_def("bool"), True, "true", 1, None),
        (_def("bool"), False, "false", 0, None),
        (
            _def("date"),
            "2026-11-28",
            '"2026-11-28"',
            int(datetime(2026, 11, 28, tzinfo=UTC).timestamp() * 1000),
            None,
        ),
        (
            _def("datetime"),
            "2026-11-28T10:00:00+08:00",
            '"2026-11-28T02:00:00.000Z"',
            int(datetime(2026, 11, 28, 2, tzinfo=UTC).timestamp() * 1000),
            None,
        ),
        (_enum_def(), "dev", '"dev"', None, "dev"),
        (_multi_def(), ["b", "a", "b"], '["b","a"]', None, '["b","a"]'),
        (_def("user"), "uid-123", '"uid-123"', None, "uid-123"),
        (_def("url"), "https://mumu.studio/x", '"https://mumu.studio/x"', None, "https://mumu.studio/x"),
    ],
)
def test_validate_and_encode_positive(field_def, value, expect_json, expect_num, expect_text):
    got = cf.validate_and_encode(field_def, value)
    assert got == (expect_json, expect_num, expect_text)


@pytest.mark.parametrize(
    "field_def,value,code",
    [
        (_def("integer"), "1", cf.FIELD_TYPE_MISMATCH),
        (_def("integer"), True, cf.FIELD_TYPE_MISMATCH),
        (_def("integer"), 1.0, cf.FIELD_TYPE_MISMATCH),
        (_def("number"), float("nan"), cf.FIELD_VALUE_NOT_ALLOWED),
        (_def("number"), float("inf"), cf.FIELD_VALUE_NOT_ALLOWED),
        (_def("number"), "1", cf.FIELD_TYPE_MISMATCH),
        (_def("bool"), 1, cf.FIELD_TYPE_MISMATCH),
        (_def("string"), 1, cf.FIELD_TYPE_MISMATCH),
        (_def("date"), "2026-02-30", cf.FIELD_VALUE_NOT_ALLOWED),
        (_def("date"), "2026/11/28", cf.FIELD_VALUE_NOT_ALLOWED),
        (_def("datetime"), "2026-11-28T10:00:00", cf.FIELD_VALUE_NOT_ALLOWED),
        (_def("datetime"), "not-a-date", cf.FIELD_VALUE_NOT_ALLOWED),
        (_enum_def(), "staging", cf.FIELD_VALUE_NOT_ALLOWED),
        (_enum_def(), 1, cf.FIELD_TYPE_MISMATCH),
        (_multi_def(), "a", cf.FIELD_TYPE_MISMATCH),
        (_multi_def(), ["a", 1], cf.FIELD_TYPE_MISMATCH),
        (_multi_def(), ["a", "zz"], cf.FIELD_VALUE_NOT_ALLOWED),
        (_def("user"), "", cf.FIELD_VALUE_NOT_ALLOWED),
        (_def("user"), "has space", cf.FIELD_VALUE_NOT_ALLOWED),
        (_def("url"), "ftp://x", cf.FIELD_VALUE_NOT_ALLOWED),
        (_def("url"), "http://", cf.FIELD_VALUE_NOT_ALLOWED),
        (_def("url"), "https://x y", cf.FIELD_VALUE_NOT_ALLOWED),
        (_def("url"), 5, cf.FIELD_TYPE_MISMATCH),
    ],
)
def test_validate_and_encode_negative(field_def, value, code):
    with pytest.raises(cf.CustomFieldError) as exc:
        cf.validate_and_encode(field_def, value)
    assert exc.value.code == code


def test_string_constraints_max_length_pattern_and_range():
    short = _def("string", validation_json='{"max_length": 4}')
    with pytest.raises(cf.CustomFieldError) as exc:
        cf.validate_and_encode(short, "12345")
    assert exc.value.code == cf.FIELD_VALUE_NOT_ALLOWED

    pat = _def("string", validation_json='{"pattern": "^[A-Z]+$"}')
    assert cf.validate_and_encode(pat, "ABC")[0] == '"ABC"'
    with pytest.raises(cf.CustomFieldError):
        cf.validate_and_encode(pat, "abc")

    rng = _def("integer", validation_json='{"min": 1, "max": 5}')
    assert cf.validate_and_encode(rng, 5)[0] == "5"
    with pytest.raises(cf.CustomFieldError):
        cf.validate_and_encode(rng, 6)


def test_bad_definition_raises_invalid_field_definition():
    with pytest.raises(cf.CustomFieldError) as exc:
        cf.validate_and_encode({"key": "x", "value_type": "blob"}, "v")
    assert exc.value.code == cf.INVALID_FIELD_DEFINITION


def test_decode_checks_shape_only():
    assert cf.decode("integer", "3") == 3
    assert cf.decode("datetime", '"2026-11-28T02:00:00.000Z"') == "2026-11-28T02:00:00.000Z"
    assert cf.decode("multi_enum", '["b","a"]') == ["b", "a"]
    # 历史值不因定义后续收紧而读不回来：decode 不重跑枚举 / 长度约束
    assert cf.decode(_enum_def(), '"staging"') == "staging"
    with pytest.raises(cf.CustomFieldError) as exc:
        cf.decode("integer", '"3"')
    assert exc.value.code == cf.FIELD_TYPE_MISMATCH
    with pytest.raises(cf.CustomFieldError):
        cf.decode("bool", "1")
    with pytest.raises(cf.CustomFieldError):
        cf.decode("integer", "{bad json")


def test_datetime_equivalence_and_canonical_filter_value():
    east = cf.validate_and_encode(_def("datetime"), "2026-11-28T10:00:00+08:00")
    utc = cf.validate_and_encode(_def("datetime"), "2026-11-28T02:00:00Z")
    assert east == utc
    assert cf.canonical_filter_value(_def("datetime"), "2026-11-28T10:00:00+08:00") == (
        cf.canonical_filter_value(_def("datetime"), "2026-11-28T02:00:00Z")
    )
    # 子毫秒被截断到毫秒
    assert cf.validate_and_encode(_def("datetime"), "2026-11-28T02:00:00.123456Z")[1] == (
        cf.validate_and_encode(_def("datetime"), "2026-11-28T02:00:00.123Z")[1]
    )
    assert cf.canonical_filter_value(_def("bool"), True) == 1
    assert cf.canonical_filter_value(_enum_def(), "prod") == "prod"
    assert cf.canonical_filter_value(_multi_def(), ["b", "b", "a"]) == '["b","a"]'
    with pytest.raises(cf.CustomFieldError):
        cf.canonical_filter_value(_def("integer"), "3")


def test_validate_source_and_key_re():
    assert cf.validate_source("manual", "issue") == "manual"
    assert cf.validate_source("idp-sync", "identity") == "idp-sync"
    with pytest.raises(cf.CustomFieldError) as exc:
        cf.validate_source("idp-sync", "issue")
    assert exc.value.code == cf.FIELD_SOURCE_NOT_ALLOWED
    with pytest.raises(cf.CustomFieldError):
        cf.validate_source("mystery")
    assert cf.FIELD_KEY_RE.fullmatch("story_points")
    for bad in ("Story_Points", "1abc", "a", "x" * 41, "has space", "kebab-case"):
        assert cf.FIELD_KEY_RE.fullmatch(bad) is None, bad


# ── 枚举选项对象（enum_json 新形态）──────────────────────────────────────


def test_enum_option_defaults_trim_and_unknown_keys():
    d = _def(
        "enum",
        enum_json=(
            '[{"id":"opt_1","label":" one ","extra":"drop-me"},'
            '{"id":"opt_2","label":"two","disabled":true}]'
        ),
    )
    assert cf.resolve_enum_options(d) == [
        {"id": "opt_1", "label": "one", "disabled": False, "order": 0},
        {"id": "opt_2", "label": "two", "disabled": True, "order": 1},
    ]
    assert cf.resolve_enum_options(d)[0].keys() == set(cf.ENUM_OPTION_KEYS)
    assert set(cf.enum_options_by_label(d)) == {"one"}
    assert set(cf.enum_options_by_label(d, include_disabled=True)) == {"one", "two"}


def test_enum_options_sorted_by_order():
    d = _def(
        "enum",
        enum_json=(
            '[{"id":"opt_1","label":"one","order":2},'
            '{"id":"opt_2","label":"two","order":0}]'
        ),
    )
    assert [(o["label"], o["order"]) for o in cf.resolve_enum_options(d)] == [
        ("two", 0),
        ("one", 2),
    ]
    # 值编码按 label，顺序不影响编码结果
    assert cf.validate_and_encode(d, "one") == ('"one"', None, "one")


def test_disabled_enum_option_rejects_new_writes_keeps_existing_readable_and_filterable():
    d = _def("enum", enum_json=OPTIONS_DISABLED)
    assert cf.validate_and_encode(d, "active") == ('"active"', None, "active")
    with pytest.raises(cf.CustomFieldError) as exc:
        cf.validate_and_encode(d, "retired")
    assert exc.value.code == cf.FIELD_VALUE_NOT_ALLOWED
    assert exc.value.details["option_id"] == "opt_old"
    assert exc.value.details["disabled"] is True
    # 存量值仍可读 / decode / 过滤（禁用只拦新写入）
    assert cf.decode(d, '"retired"') == "retired"
    assert cf.canonical_filter_value(d, "retired") == "retired"
    assert cf.validate_and_encode(d, "retired", include_disabled=True) == (
        '"retired"',
        None,
        "retired",
    )
    # 非选项 label 仍按「枚举外值」拒
    with pytest.raises(cf.CustomFieldError) as exc2:
        cf.canonical_filter_value(d, "mystery")
    assert exc2.value.code == cf.FIELD_VALUE_NOT_ALLOWED


def test_multi_enum_any_disabled_item_rejects_new_write():
    d = _def("multi_enum", enum_json=OPTIONS_MULTI_DISABLED)
    assert cf.validate_and_encode(d, ["a", "c"]) == ('["a","c"]', None, '["a","c"]')
    with pytest.raises(cf.CustomFieldError) as exc:
        cf.validate_and_encode(d, ["a", "b"])
    assert exc.value.code == cf.FIELD_VALUE_NOT_ALLOWED
    assert exc.value.details["option_id"] == "opt_b"
    # 存量值可 decode、可过滤
    assert cf.decode(d, '["a","b"]') == ["a", "b"]
    assert cf.canonical_filter_value(d, ["a", "b", "a"]) == '["a","b"]'


@pytest.mark.parametrize(
    "enum_json",
    [
        '["dev","prod"]',  # 旧字符串数组形态一律拒
        '[{"id":"opt_a","label":"a"},{"id":"opt_a","label":"b"}]',  # id 重复
        '[{"id":"opt_a","label":"a"},{"id":"opt_b","label":" a "}]',  # label trim 后重复
        '[{"id":"opt_a","label":"a"},{"id":"opt_b","label":"b","order":0}]',  # order 重复（缺省下标 0）
        '[{"id":"","label":"a"}]',  # id 空
        '[{"id":"   ","label":"a"}]',  # id 空白
        '[{"label":"a"}]',  # id 缺失
        '[{"id":"opt_a","label":"   "}]',  # label 空白
        '[{"id":"opt_a"}]',  # label 缺失
        '[{"id":"opt_a","label":"a","disabled":"false"}]',  # disabled 非 bool
        '[{"id":"opt_a","label":"a","disabled":1}]',  # disabled 非 bool（数字）
        '[{"id":"opt_a","label":"a","order":-1}]',  # order 负
        '[{"id":"opt_a","label":"a","order":true}]',  # order 是 bool
        '[{"id":"opt_a","label":"a","order":1.5}]',  # order 非整数
        '[{"id":"opt_a","label":"a"}, "b"]',  # 元素不是对象
        '{"id":"opt_a","label":"a"}',  # 不是数组
    ],
)
def test_enum_option_definitions_reject_malformed_shapes(enum_json):
    d = _def("enum", enum_json=enum_json)
    with pytest.raises(cf.CustomFieldError) as exc:
        cf.resolve_enum_options(d)
    assert exc.value.code == cf.INVALID_FIELD_DEFINITION


def test_enum_json_must_be_empty_for_non_enum_types():
    assert cf.resolve_enum_options(_def("integer")) == []
    assert cf.resolve_enum_options(_def("multi_enum")) == []
    with pytest.raises(cf.CustomFieldError) as exc:
        cf.resolve_enum_options(_def("string", enum_json=OPTIONS_DEV_PROD))
    assert exc.value.code == cf.INVALID_FIELD_DEFINITION


def test_validate_definition_invariants_checks_enum_option_shape():
    cf.validate_definition_invariants(_def("string"))
    cf.validate_definition_invariants(_enum_def())
    cf.validate_definition_invariants(_multi_def())
    with pytest.raises(cf.CustomFieldError) as exc:
        cf.validate_definition_invariants(_def("enum", enum_json='["dev"]'))
    assert exc.value.code == cf.INVALID_FIELD_DEFINITION


def test_legacy_enum_json_to_options_is_deterministic_option_objects():
    converted = cf.legacy_enum_json_to_options('["dev","prod"]')
    assert converted == (
        '[{"id":"opt_00000000","label":"dev","disabled":false,"order":0},'
        '{"id":"opt_00000001","label":"prod","disabled":false,"order":1}]'
    )
    for empty in ("[]", "", None, "not json", '{"a": 1}'):
        assert cf.legacy_enum_json_to_options(empty) == "[]", empty
    # 转换产物本身就是合法选项定义
    d = _def("enum", enum_json=converted)
    assert [o["label"] for o in cf.resolve_enum_options(d)] == ["dev", "prod"]
    assert cf.validate_and_encode(d, "prod") == ('"prod"', None, "prod")


def test_stable_error_codes_include_label_conflict():
    assert cf.FIELD_LABEL_CONFLICT == "field_label_conflict"
    assert "FIELD_LABEL_CONFLICT" in cf.__all__
