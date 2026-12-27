"""0.7.1 · #260 M5 · 列表自定义字段过滤 / 排序 / 游标 scope（HTTP 读面）。

真源：``docs/design/custom-fields.md`` §4.1–§4.4 / §6.3 / §12。

覆盖面：

- ``field.<key>[.<op>]`` 过滤：11 类值类型的正反例、缺失值语义、AND、``in`` 两种写法、
  ``contains``（文本子串 / ``multi_enum``）、非法操作符 / 类型不符 / 值非法 ⇒ 稳定 400；
- 可见性侧信道：``visibility=managers`` 对非管理者与「不存在」响应一致（``unknown_field``），
  可见但未选 / 已归档 / ``applies_to`` 错配 ⇒ ``field_not_selected_in_project``；
- ``sort=±field.<key>``：仅 integer / number / date / datetime、单排序键、缺失值最后、
  ``id`` 次键、过滤 + 排序 + ``include=fields`` + 分页组合；
- 游标 scope：过滤指纹 / 排序指纹 / 查看者 / 项目字段选择版本 —— 任一变化旧 cursor 400；
  无字段参数的旧 cursor 仍可用；
- 无 ``field.*`` / ``sort`` 时既有顺序 / 既有分页语义不变。
"""

from __future__ import annotations

import json
import sqlite3
from itertools import count
from typing import Any
from urllib.parse import urlencode

import pytest
from _api_world import World

PRJ = "prj-cfq"
OTHER_PRJ = "prj-cfq-other"
OWNER_UID = "uid-cfq-owner"
MAINTAINER_UID = "uid-cfq-maint"
DEVELOPER_UID = "uid-cfq-dev"

_SEQ = count(1)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    rev: int | None = None,
    key: str | None = None,
):
    merged: dict[str, str] = {}
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    if rev is not None:
        merged["If-Match"] = f'"rev={rev}"'
    if key is not None:
        merged["Idempotency-Key"] = key
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _seed(world: World) -> dict[str, str]:
    world.add_project(PRJ, name="过滤排序项目", project_key="CFQ")
    world.add_project(OTHER_PRJ, name="另一个项目", project_key="CFO")
    tokens = {
        "owner": world.mint(OWNER_UID, label="cfq-owner"),
        "maintainer": world.mint(MAINTAINER_UID, label="cfq-maint"),
        "developer": world.mint(DEVELOPER_UID, label="cfq-dev"),
    }
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    world.add_member(MAINTAINER_UID, "maintainer", project_id=PRJ)
    world.add_member(DEVELOPER_UID, "developer", project_id=PRJ)
    world.add_member(OWNER_UID, "owner", project_id=OTHER_PRJ)
    return tokens


def _create_field(
    world: World,
    tokens: dict[str, str],
    *,
    key: str,
    value_type: str = "string",
    applies_to: str = "both",
    visibility: str = "project",
    enum_options: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "key": key,
        "label": f"label-{key}",
        "value_type": value_type,
        "applies_to": applies_to,
        "visibility": visibility,
        "reason": "query test field",
    }
    if enum_options is not None:
        body["enum_options"] = enum_options
    response = _call(
        world,
        "POST",
        "/v1/custom-fields",
        token=tokens["owner"],
        body=body,
        rev=0,
        key=f"cfq-field-{next(_SEQ)}",
    )
    assert response.status == 201, response.payload
    return response.payload["field"]


def _select(world: World, tokens: dict[str, str], keys: list[str], *, rev: int = 0):
    return _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/fields/selection",
        token=tokens["owner"],
        body={"mode": "selected", "field_keys": keys, "reason": "enable for query test"},
        rev=rev,
        key=f"cfq-sel-{next(_SEQ)}",
    )


def _archive(world: World, tokens: dict[str, str], field_id: str):
    return _call(
        world,
        "POST",
        f"/v1/custom-fields/{field_id}/archive",
        token=tokens["owner"],
        body={"reason": "retire"},
        rev=1,
        key=f"cfq-archive-{next(_SEQ)}",
    )


def _add_issue(
    world: World,
    issue_id: str,
    *,
    updated_at: str = "2026-01-01T00:00:00Z",
    project_id: str = PRJ,
) -> None:
    conn = sqlite3.connect(world.db_path)
    try:
        conn.execute(
            "INSERT INTO issues (id, title, status, owner, assignee, flow, project_id,"
            " created_at, updated_at, revision, type)"
            " VALUES (?, ?, 'open', ?, '', '', ?, ?, ?, 0, 'story')",
            (issue_id, f"title-{issue_id}", OWNER_UID, project_id,
             "2026-01-01T00:00:00Z", updated_at),
        )
        conn.commit()
    finally:
        conn.close()


def _write(world: World, tokens: dict[str, str], issue_id: str, values: dict[str, Any]):
    return _call(
        world,
        "PATCH",
        f"/v1/issues/{issue_id}/fields",
        token=tokens["owner"],
        body={"values": values},
        key=f"cfq-write-{next(_SEQ)}",
    )


def _list(
    world: World,
    token: str,
    params: list[tuple[str, str]] | None = None,
    *,
    raw: str | None = None,
    path_project: str = PRJ,
):
    query = raw if raw is not None else urlencode(params or [], doseq=True)
    target = f"/v1/projects/{path_project}/issues" + (f"?{query}" if query else "")
    return _call(world, "GET", target, token=token)


def _ids(response) -> list[str]:
    assert response.status == 200, response.payload
    return [item["id"] for item in response.payload["items"]]


def _error(response) -> tuple[str, dict[str, Any]]:
    assert response.status == 400, response.payload
    return response.payload["code"], response.payload.get("details", {})


# ── 1. 过滤：11 类值类型的可用操作符 ────────────────────────────────────────


def test_string_eq_ne_in_and_contains(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="sev")
    assert _select(world, tokens, ["sev"]).status == 200
    _add_issue(world, "i-high", updated_at="2026-01-01T00:00:01Z")
    _add_issue(world, "i-low", updated_at="2026-01-01T00:00:02Z")
    _add_issue(world, "i-none", updated_at="2026-01-01T00:00:03Z")
    assert _write(world, tokens, "i-high", {"sev": "high"}).status == 200
    assert _write(world, tokens, "i-low", {"sev": "low"}).status == 200

    assert _ids(_list(world, tokens["owner"], [("field.sev", "high")])) == ["i-high"]
    # ne 对缺失值不成立（缺失不满足任何正向断言）
    assert _ids(_list(world, tokens["owner"], [("field.sev.ne", "high")])) == ["i-low"]
    assert _ids(
        _list(world, tokens["owner"], [("field.sev.in", "high,low")])
    ) == ["i-high", "i-low"]
    assert _ids(_list(world, tokens["owner"], [("field.sev.contains", "igh")])) == ["i-high"]
    assert _ids(_list(world, tokens["owner"], [("field.sev.contains", "zzz")])) == []


def test_in_accepts_comma_and_repeated_parameter_forms(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="sev")
    _select(world, tokens, ["sev"])
    for name, updated in (("a", "01"), ("b", "02"), ("c", "03")):
        _add_issue(world, f"issue-{name}", updated_at=f"2026-01-01T00:00:{updated}Z")
    _write(world, tokens, "issue-a", {"sev": "high"})
    _write(world, tokens, "issue-b", {"sev": "low"})
    _write(world, tokens, "issue-c", {"sev": "mid"})

    comma = _ids(_list(world, tokens["owner"], [("field.sev.in", "high,low")]))
    repeated = _ids(
        _list(world, tokens["owner"], [("field.sev.in", "high"), ("field.sev.in", "low")])
    )
    assert comma == ["issue-a", "issue-b"]
    assert repeated == comma


def test_numeric_comparison_operator_matrix(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="cap", value_type="integer")
    _select(world, tokens, ["cap"])
    _add_issue(world, "i-0", updated_at="2026-01-01T00:00:01Z")
    _add_issue(world, "i-5", updated_at="2026-01-01T00:00:02Z")
    _add_issue(world, "i-10", updated_at="2026-01-01T00:00:03Z")
    _write(world, tokens, "i-0", {"cap": 0})
    _write(world, tokens, "i-5", {"cap": 5})
    _write(world, tokens, "i-10", {"cap": 10})

    assert _ids(_list(world, tokens["owner"], [("field.cap", "5")])) == ["i-5"]
    assert _ids(_list(world, tokens["owner"], [("field.cap.ne", "5")])) == ["i-0", "i-10"]
    assert _ids(_list(world, tokens["owner"], [("field.cap.gt", "5")])) == ["i-10"]
    assert _ids(_list(world, tokens["owner"], [("field.cap.gte", "5")])) == ["i-5", "i-10"]
    assert _ids(_list(world, tokens["owner"], [("field.cap.lt", "5")])) == ["i-0"]
    assert _ids(_list(world, tokens["owner"], [("field.cap.lte", "5")])) == ["i-0", "i-5"]


def test_number_field_rejects_nan_and_infinity(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="ratio", value_type="number")
    _select(world, tokens, ["ratio"])
    _add_issue(world, "i-1")

    for bad in ("nan", "NaN", "inf", "-inf", "Infinity"):
        code, details = _error(_list(world, tokens["owner"], [("field.ratio.gt", bad)]))
        assert code == "field_value_not_allowed", (bad, code, details)

    ok = _list(world, tokens["owner"], [("field.ratio.gt", "1.5")])
    assert ok.status == 200, ok.payload


def test_bool_field_does_not_mix_with_numbers(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="flag", value_type="bool")
    _select(world, tokens, ["flag"])
    _add_issue(world, "i-true", updated_at="2026-01-01T00:00:01Z")
    _add_issue(world, "i-false", updated_at="2026-01-01T00:00:02Z")
    _add_issue(world, "i-none", updated_at="2026-01-01T00:00:03Z")
    _write(world, tokens, "i-true", {"flag": True})
    _write(world, tokens, "i-false", {"flag": False})

    assert _ids(_list(world, tokens["owner"], [("field.flag", "true")])) == ["i-true"]
    # ne: false 命中；缺失值不命中
    assert _ids(_list(world, tokens["owner"], [("field.flag.ne", "true")])) == ["i-false"]
    # 数字不与 bool 混
    code, details = _error(_list(world, tokens["owner"], [("field.flag", "1")]))
    assert code == "field_type_mismatch", details
    code, details = _error(_list(world, tokens["owner"], [("field.flag", "maybe")]))
    assert code == "field_type_mismatch", details


def test_date_and_datetime_compare_on_normative_values(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="day", value_type="date")
    _create_field(world, tokens, key="when", value_type="datetime")
    _select(world, tokens, ["day", "when"])
    _add_issue(world, "i-a", updated_at="2026-01-01T00:00:01Z")
    _add_issue(world, "i-b", updated_at="2026-01-01T00:00:02Z")
    _write(world, tokens, "i-a", {"day": "2026-01-01", "when": "2026-12-27T10:00:00Z"})
    _write(world, tokens, "i-b", {"day": "2026-06-01", "when": "2026-12-27T18:00:00Z"})

    assert _ids(_list(world, tokens["owner"], [("field.day.gt", "2026-03-01")])) == ["i-b"]
    assert _ids(_list(world, tokens["owner"], [("field.day", "2026-01-01")])) == ["i-a"]

    # 同一时刻的两种写法（+08:00 与 Z）⇒ 同一个规范值：18:00+08:00 == 10:00Z
    same_moment = _list(world, tokens["owner"], [("field.when.gte", "2026-12-27T18:00:00+08:00")])
    assert _ids(same_moment) == ["i-a", "i-b"]
    assert _ids(_list(world, tokens["owner"], [("field.when.gt", "2026-12-27T18:00:00+08:00")])) == [
        "i-b"
    ]


def test_enum_and_user_fields_eq(world: World):
    tokens = _seed(world)
    _create_field(
        world,
        tokens,
        key="lvl",
        value_type="enum",
        enum_options=[{"label": "高"}, {"label": "低"}],
    )
    _create_field(world, tokens, key="who", value_type="user")
    _select(world, tokens, ["lvl", "who"])
    _add_issue(world, "i-1", updated_at="2026-01-01T00:00:01Z")
    _add_issue(world, "i-2", updated_at="2026-01-01T00:00:02Z")
    _write(world, tokens, "i-1", {"lvl": "高", "who": OWNER_UID})
    _write(world, tokens, "i-2", {"lvl": "低", "who": DEVELOPER_UID})

    assert _ids(_list(world, tokens["owner"], [("field.lvl", "高")])) == ["i-1"]
    assert _ids(_list(world, tokens["owner"], [("field.who", OWNER_UID)])) == ["i-1"]
    # 枚举外取值 ⇒ 稳定 400（同一编码入口校验）
    code, details = _error(_list(world, tokens["owner"], [("field.lvl", "中")]))
    assert code == "field_value_not_allowed", details


def test_multi_enum_contains_scalar_list_and_missing(world: World):
    tokens = _seed(world)
    _create_field(
        world,
        tokens,
        key="tags",
        value_type="multi_enum",
        enum_options=[{"label": "高"}, {"label": "低"}, {"label": "中"}],
    )
    _select(world, tokens, ["tags"])
    _add_issue(world, "i-both", updated_at="2026-01-01T00:00:01Z")
    _add_issue(world, "i-one", updated_at="2026-01-01T00:00:02Z")
    _add_issue(world, "i-none", updated_at="2026-01-01T00:00:03Z")
    _write(world, tokens, "i-both", {"tags": ["高", "低"]})
    _write(world, tokens, "i-one", {"tags": ["高"]})

    assert _ids(_list(world, tokens["owner"], [("field.tags.contains", "高")])) == [
        "i-both",
        "i-one",
    ]
    assert _ids(_list(world, tokens["owner"], [("field.tags.contains", "高,低")])) == ["i-both"]
    assert _ids(
        _list(world, tokens["owner"], [("field.tags.contains", "高"), ("field.tags.contains", "低")])
    ) == ["i-both"]
    assert _ids(_list(world, tokens["owner"], [("field.tags.exists", "false")])) == ["i-none"]
    assert _ids(_list(world, tokens["owner"], [("field.tags.exists", "true")])) == [
        "i-both",
        "i-one",
    ]
    # 列表里含未知选项 ⇒ 稳定 400
    code, details = _error(_list(world, tokens["owner"], [("field.tags.contains", "高,不存在")]))
    assert code == "field_value_not_allowed", details


def test_exists_true_false_across_types(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="note", value_type="text")
    _select(world, tokens, ["note"])
    _add_issue(world, "i-has", updated_at="2026-01-01T00:00:01Z")
    _add_issue(world, "i-missing", updated_at="2026-01-01T00:00:02Z")
    _write(world, tokens, "i-has", {"note": "hello"})

    assert _ids(_list(world, tokens["owner"], [("field.note.exists", "true")])) == ["i-has"]
    assert _ids(_list(world, tokens["owner"], [("field.note.exists", "false")])) == ["i-missing"]
    code, _details = _error(_list(world, tokens["owner"], [("field.note.exists", "yes")]))
    assert code == "field_type_mismatch"


def test_multiple_conditions_are_anded(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="sev")
    _create_field(world, tokens, key="cap", value_type="integer")
    _select(world, tokens, ["sev", "cap"])
    _add_issue(world, "i-1", updated_at="2026-01-01T00:00:01Z")
    _add_issue(world, "i-2", updated_at="2026-01-01T00:00:02Z")
    _add_issue(world, "i-3", updated_at="2026-01-01T00:00:03Z")
    _write(world, tokens, "i-1", {"sev": "high", "cap": 5})
    _write(world, tokens, "i-2", {"sev": "high", "cap": 9})
    _write(world, tokens, "i-3", {"sev": "low", "cap": 5})

    both = _list(world, tokens["owner"], [("field.sev", "high"), ("field.cap", "5")])
    assert _ids(both) == ["i-1"]
    # 同一字段的区间（两次 AND 各自 JOIN）
    _create_field(world, tokens, key="effort", value_type="integer")
    assert _select(world, tokens, ["sev", "cap", "effort"], rev=1).status == 200
    _write(world, tokens, "i-2", {"effort": 3})
    _write(world, tokens, "i-3", {"effort": 8})
    ranged = _list(
        world,
        tokens["owner"],
        [("field.effort.gte", "3"), ("field.effort.lte", "5")],
    )
    assert _ids(ranged) == ["i-2"]


# ── 2. 过滤：语法 / 类型 / 值 的稳定 400 ────────────────────────────────────


def test_unknown_operator_and_bad_field_key_are_400(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="sev")
    _select(world, tokens, ["sev"])
    _add_issue(world, "i-1")

    code, details = _error(_list(world, tokens["owner"], [("field.sev.like", "hi")]))
    assert code == "invalid_argument"
    assert details["reason"] == "unknown_field_operator"
    assert details["op"] == "like"
    assert "eq" in details["allowed_ops"]

    code, details = _error(_list(world, tokens["owner"], [("field.BAD", "x")]))
    assert code == "invalid_argument"
    assert details["reason"] == "invalid_field_key"


def test_operator_not_allowed_for_value_type(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="flag", value_type="bool")
    _create_field(
        world,
        tokens,
        key="tags",
        value_type="multi_enum",
        enum_options=[{"label": "高"}],
    )
    _select(world, tokens, ["flag", "tags"])
    _add_issue(world, "i-1")

    code, details = _error(_list(world, tokens["owner"], [("field.flag.gt", "true")]))
    assert code == "invalid_argument"
    assert details["reason"] == "custom_field_operator_not_allowed"
    assert details["field_key"] == "flag"

    # multi_enum 只认 contains / exists
    code, details = _error(_list(world, tokens["owner"], [("field.tags", "高")]))
    assert code == "invalid_argument"
    assert details["reason"] == "custom_field_operator_not_allowed"


def test_value_format_mismatch_is_400(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="cap", value_type="integer")
    _select(world, tokens, ["cap"])
    _add_issue(world, "i-1")

    code, details = _error(_list(world, tokens["owner"], [("field.cap", "abc")]))
    assert code == "field_type_mismatch", details
    code, details = _error(_list(world, tokens["owner"], [("field.cap", "1.5")]))
    assert code == "field_type_mismatch", details
    # 非列表操作符收到重复参数：不静默取第一个
    code, details = _error(
        _list(world, tokens["owner"], [("field.cap", "1"), ("field.cap", "2")])
    )
    assert code == "invalid_argument"
    assert details["reason"] == "repeated_parameter"


def test_non_field_unknown_parameter_is_still_rejected(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="sev")
    _select(world, tokens, ["sev"])
    _add_issue(world, "i-1")

    code, details = _error(_list(world, tokens["owner"], [("foo", "bar")]))
    assert code == "invalid_argument"
    assert details["reason"] == "unknown_parameter"
    assert details["param"] == "foo"

    # 混在一起也照样拒（field. 前缀不是万能放行）
    code, details = _error(_list(world, tokens["owner"], [("field.sev", "x"), ("foo", "bar")]))
    assert code == "invalid_argument"
    assert details["param"] == "foo"
    # offset 依旧拒绝
    code, details = _error(_list(world, tokens["owner"], [("offset", "10")]))
    assert code == "offset_not_supported", details


# ── 3. 可用性：未选 / 归档 / applies_to / 可见性侧信道 ─────────────────────


def test_unselected_field_is_field_not_selected_in_project(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="sev")
    _add_issue(world, "i-1")

    code, details = _error(_list(world, tokens["owner"], [("field.sev", "high")]))
    assert code == "field_not_selected_in_project"
    assert details["reason"] == "not_selected"
    assert details["field_key"] == "sev"


def test_ordered_and_mismatch_fields_use_same_400_code(world: World):
    tokens = _seed(world)
    task_only = _create_field(world, tokens, key="taskonly", applies_to="task")
    retired = _create_field(world, tokens, key="retired")
    _select(world, tokens, ["taskonly", "retired"])
    _add_issue(world, "i-1")

    code, details = _error(_list(world, tokens["owner"], [("field.taskonly", "x")]))
    assert code == "field_not_selected_in_project"
    assert details["reason"] == "applies_to_mismatch"

    assert _archive(world, tokens, retired["field_id"]).status == 200
    code, details = _error(_list(world, tokens["owner"], [("field.retired", "x")]))
    assert code == "field_not_selected_in_project"
    assert details["reason"] == "field_archived"


def test_managers_visibility_field_answers_like_missing_field(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="budget", visibility="managers")
    _select(world, tokens, ["budget"])
    _add_issue(world, "i-1")
    _write(world, tokens, "i-1", {"budget": "42"})

    hidden = _list(world, tokens["developer"], [("field.budget", "42")])
    missing = _list(world, tokens["developer"], [("field.nosuch", "42")])
    hidden_code, hidden_details = _error(hidden)
    missing_code, missing_details = _error(missing)
    assert hidden_code == missing_code == "unknown_field"
    # 响应形状一致：除 field_key / param（调用者自己给的）外无差异
    assert set(hidden_details) == set(missing_details)

    # exists 也不得泄露（不可见字段对非管理者 = 不存在 ⇒ unknown_field，不是空集）
    code, details = _error(_list(world, tokens["developer"], [("field.budget.exists", "false")]))
    assert code == "unknown_field"

    # 管理者自己仍可过滤（可见性按调用者角色判）
    owner_hit = _ids(_list(world, tokens["owner"], [("field.budget", "42")]))
    assert owner_hit == ["i-1"]


def test_filter_only_applies_to_own_project(world: World):
    """别的项目选了同一字段：本项目没选 ⇒ 仍按未选拒绝（不跨项目泄漏可用性）。"""
    tokens = _seed(world)
    _create_field(world, tokens, key="sev")
    assert _select(world, tokens, ["sev"]).status == 200
    _add_issue(world, "i-other", project_id=OTHER_PRJ)

    code, details = _error(
        _list(world, tokens["owner"], [("field.sev", "high")], path_project=OTHER_PRJ)
    )
    assert code == "field_not_selected_in_project"
    assert details["reason"] == "not_selected"


# ── 4. 排序 ────────────────────────────────────────────────────────────────


def test_sort_integer_asc_desc_with_nulls_last_and_id_tiebreak(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="cap", value_type="integer")
    _select(world, tokens, ["cap"])
    for index, (issue_id, value) in enumerate(
        [("i-1", 10), ("i-2", 5), ("i-3", 5), ("i-4", None), ("i-5", 1)]
    ):
        _add_issue(world, issue_id, updated_at=f"2026-01-01T00:00:0{index + 1}Z")
        if value is not None:
            _write(world, tokens, issue_id, {"cap": value})

    asc = _ids(_list(world, tokens["owner"], [("sort", "field.cap")]))
    assert asc == ["i-5", "i-2", "i-3", "i-1", "i-4"]
    desc = _ids(_list(world, tokens["owner"], [("sort", "-field.cap")]))
    assert desc == ["i-1", "i-2", "i-3", "i-5", "i-4"]


def test_sort_date_number_and_datetime(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="day", value_type="date")
    _create_field(world, tokens, key="ratio", value_type="number")
    _create_field(world, tokens, key="when", value_type="datetime")
    _select(world, tokens, ["day", "ratio", "when"])
    rows = [
        ("i-a", "2026-06-01", 2.5, "2026-12-27T10:00:00Z"),
        ("i-b", "2026-01-01", 0.5, "2026-12-27T18:00:00Z"),
        ("i-c", "2026-03-01", 1.5, "2026-12-27T12:00:00Z"),
    ]
    for index, (issue_id, day, ratio, when) in enumerate(rows):
        _add_issue(world, issue_id, updated_at=f"2026-01-01T00:00:0{index + 1}Z")
        _write(world, tokens, issue_id, {"day": day, "ratio": ratio, "when": when})

    assert _ids(_list(world, tokens["owner"], [("sort", "field.day")])) == ["i-b", "i-c", "i-a"]
    assert _ids(_list(world, tokens["owner"], [("sort", "-field.ratio")])) == ["i-a", "i-c", "i-b"]
    assert _ids(_list(world, tokens["owner"], [("sort", "field.when")])) == ["i-a", "i-c", "i-b"]


def test_sort_rejects_unsortable_and_malformed_keys(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="sev")
    _create_field(world, tokens, key="cap", value_type="integer")
    _select(world, tokens, ["sev", "cap"])
    _add_issue(world, "i-1")

    # 非可排序类型
    code, details = _error(_list(world, tokens["owner"], [("sort", "field.sev")]))
    assert code == "invalid_argument"
    assert details["reason"] == "field_type_not_sortable"
    assert details["value_type"] == "string"

    # 复合排序 / 多 sort 参数
    code, details = _error(_list(world, tokens["owner"], [("sort", "field.cap,field.sev")]))
    assert code == "invalid_argument"
    assert details["reason"] == "composite_sort_not_supported"
    code, details = _error(
        _list(world, tokens["owner"], [("sort", "field.cap"), ("sort", "field.sev")])
    )
    assert code == "invalid_argument"
    assert details["reason"] == "repeated_parameter"

    # 形态非法（不是 ±field.<key>）
    for bad in ("title", "field.", "cap", "-cap", "field.BAD"):
        code, details = _error(_list(world, tokens["owner"], [("sort", bad)]))
        assert code == "invalid_argument", (bad, details)
        assert details["reason"] in ("invalid_sort", "invalid_field_key")


def test_sort_uses_same_availability_and_visibility_rules(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="cap", value_type="integer")
    _create_field(world, tokens, key="budget", value_type="integer", visibility="managers")
    _add_issue(world, "i-1")

    code, details = _error(_list(world, tokens["owner"], [("sort", "field.cap")]))
    assert code == "field_not_selected_in_project"
    assert details["reason"] == "not_selected"
    code, details = _error(_list(world, tokens["owner"], [("sort", "field.nosuch")]))
    assert code == "unknown_field"
    code, details = _error(_list(world, tokens["developer"], [("sort", "field.budget")]))
    assert code == "unknown_field"


def test_filter_sort_and_include_fields_combined(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="sev")
    _create_field(world, tokens, key="cap", value_type="integer")
    _select(world, tokens, ["sev", "cap"])
    _add_issue(world, "i-1", updated_at="2026-01-01T00:00:01Z")
    _add_issue(world, "i-2", updated_at="2026-01-01T00:00:02Z")
    _add_issue(world, "i-3", updated_at="2026-01-01T00:00:03Z")
    _write(world, tokens, "i-1", {"sev": "high", "cap": 9})
    _write(world, tokens, "i-2", {"sev": "high", "cap": 3})
    _write(world, tokens, "i-3", {"sev": "low", "cap": 1})

    response = _list(
        world,
        tokens["owner"],
        [("field.sev", "high"), ("sort", "field.cap"), ("include", "fields")],
    )
    assert response.status == 200, response.payload
    items = response.payload["items"]
    assert [item["id"] for item in items] == ["i-2", "i-1"]
    assert items[0]["fields"] == {"sev": "high", "cap": 3}
    assert items[1]["fields"] == {"sev": "high", "cap": 9}


# ── 5. 游标 scope ──────────────────────────────────────────────────────────


def test_cursor_scope_binds_filter_sort_and_viewer(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="sev")
    _create_field(world, tokens, key="cap", value_type="integer")
    _select(world, tokens, ["sev", "cap"])
    for index in (1, 2, 3):
        _add_issue(world, f"i-{index}", updated_at=f"2026-01-01T00:00:0{index}Z")
        _write(world, tokens, f"i-{index}", {"sev": "high", "cap": index})

    first = _list(world, tokens["owner"], [("field.sev", "high"), ("limit", "1")])
    cursor = first.payload["next_cursor"]
    assert cursor

    # 同 scope 继续翻页：完整无重
    second = _list(
        world,
        tokens["owner"],
        [("field.sev", "high"), ("cursor", cursor), ("limit", "1")],
    )
    assert _ids(second) == ["i-2"]

    # 过滤变化 ⇒ 旧 cursor 400
    code, details = _error(
        _list(
            world,
            tokens["owner"],
            [("field.sev", "low"), ("cursor", cursor), ("limit", "1")],
        )
    )
    assert code == "invalid_cursor"
    assert details["reason"] == "scope_mismatch"

    # 排序变化 ⇒ 旧 cursor 400
    code, details = _error(
        _list(
            world,
            tokens["owner"],
            [("field.sev", "high"), ("sort", "field.cap"), ("cursor", cursor), ("limit", "1")],
        )
    )
    assert code == "invalid_cursor"

    # 查看者变化 ⇒ 旧 cursor 400
    code, details = _error(
        _list(
            world,
            tokens["developer"],
            [("field.sev", "high"), ("limit", "1"), ("cursor", cursor)],
        )
    )
    assert code == "invalid_cursor"
    assert details["reason"] == "scope_mismatch"


def test_selection_revision_change_invalidates_cursor(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="sev")
    extra = _create_field(world, tokens, key="cap", value_type="integer")
    _select(world, tokens, ["sev"])
    for index in (1, 2):
        _add_issue(world, f"i-{index}", updated_at=f"2026-01-01T00:00:0{index}Z")
        _write(world, tokens, f"i-{index}", {"sev": "high"})

    first = _list(world, tokens["owner"], [("field.sev", "high"), ("limit", "1")])
    cursor = first.payload["next_cursor"]
    assert cursor

    # 再确认 cursor 当时可用
    assert _ids(
        _list(
            world,
            tokens["owner"],
            [("field.sev", "high"), ("cursor", cursor), ("limit", "1")],
        )
    ) == ["i-2"]

    # 选择面变化（项目字段选择 revision 递增）⇒ 旧 cursor 失效
    assert _select(world, tokens, ["sev", extra["key"]], rev=1).status == 200
    code, details = _error(
        _list(
            world,
            tokens["owner"],
            [("field.sev", "high"), ("cursor", cursor), ("limit", "1")],
        )
    )
    assert code == "invalid_cursor"
    assert details["reason"] == "scope_mismatch"


def test_pagination_with_sort_is_complete_and_nulls_last_across_pages(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="cap", value_type="integer")
    _select(world, tokens, ["cap"])
    values = [("i-1", 10), ("i-2", 5), ("i-3", 5), ("i-4", None), ("i-5", 1)]
    for index, (issue_id, value) in enumerate(values):
        _add_issue(world, issue_id, updated_at=f"2026-01-01T00:00:0{index + 1}Z")
        if value is not None:
            _write(world, tokens, issue_id, {"cap": value})

    seen: list[str] = []
    params = [("sort", "field.cap"), ("limit", "2")]
    for _ in range(10):
        response = _list(world, tokens["owner"], params)
        assert response.status == 200, response.payload
        seen.extend(_ids(response))
        cursor = response.payload["next_cursor"]
        if not cursor:
            break
        params = [("sort", "field.cap"), ("limit", "2"), ("cursor", cursor)]
    assert seen == ["i-5", "i-2", "i-3", "i-1", "i-4"]

    seen_desc: list[str] = []
    params = [("sort", "-field.cap"), ("limit", "2")]
    for _ in range(10):
        response = _list(world, tokens["owner"], params)
        assert response.status == 200, response.payload
        seen_desc.extend(_ids(response))
        cursor = response.payload["next_cursor"]
        if not cursor:
            break
        params = [("sort", "-field.cap"), ("limit", "2"), ("cursor", cursor)]
    assert seen_desc == ["i-1", "i-2", "i-3", "i-5", "i-4"]


def test_legacy_cursor_still_works_and_field_cursor_shape_is_checked(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="cap", value_type="integer")
    _select(world, tokens, ["cap"])
    for index in (1, 2, 3):
        _add_issue(world, f"i-{index}", updated_at=f"2026-01-01T00:00:0{index}Z")
        _write(world, tokens, f"i-{index}", {"cap": index})

    plain = _list(world, tokens["owner"], [("limit", "1")])
    legacy_cursor = plain.payload["next_cursor"]
    assert legacy_cursor
    # 不带任何字段参数 ⇒ 旧 cursor 照旧可用（既有客户端不破）
    assert _ids(_list(world, tokens["owner"], [("limit", "1"), ("cursor", legacy_cursor)])) == [
        "i-2"
    ]

    # 旧 2 键 cursor 用到字段排序上 ⇒ 400（先说 scope 变了，仍是同口径的 invalid_cursor）
    code, details = _error(
        _list(
            world,
            tokens["owner"],
            [("sort", "field.cap"), ("limit", "1"), ("cursor", legacy_cursor)],
        )
    )
    assert code == "invalid_cursor"
    assert details["reason"] == "scope_mismatch"


def test_decode_keyset_enforces_expected_key_count():
    """keyset 键数由 scope 决定：字段排序 3 个键、既有排序 2 个 —— 形状不对 400。"""
    from shepherd.api import errors, reads
    from shepherd.flow import pagination

    secret = "test-secret"
    two_keys = pagination.encode_cursor({"k": ["2026-01-01T00:00:00Z", "i-1"], "s": "scope"}, secret=secret)
    three_keys = pagination.encode_cursor({"k": [1, 5, "i-1"], "s": "scope"}, secret=secret)

    assert reads.decode_keyset(two_keys, scope="scope", secret=secret, key_len=2) == [
        "2026-01-01T00:00:00Z",
        "i-1",
    ]
    assert reads.decode_keyset(three_keys, scope="scope", secret=secret, key_len=3) == [1, 5, "i-1"]
    with pytest.raises(errors.ApiError) as wrong_len:
        reads.decode_keyset(two_keys, scope="scope", secret=secret, key_len=3)
    assert wrong_len.value.code == "invalid_cursor"
    assert wrong_len.value.details["reason"] == "keyset_shape"


def test_filter_keeps_legacy_order_when_no_sort(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="sev")
    _select(world, tokens, ["sev"])
    _add_issue(world, "i-b", updated_at="2026-01-01T00:00:02Z")
    _add_issue(world, "i-a", updated_at="2026-01-01T00:00:01Z")
    _add_issue(world, "i-c", updated_at="2026-01-01T00:00:03Z")
    for issue_id in ("i-a", "i-b", "i-c"):
        _write(world, tokens, issue_id, {"sev": "high"})

    assert _ids(_list(world, tokens["owner"], [("field.sev", "high")])) == ["i-a", "i-b", "i-c"]
    # 无字段参数时顺序一字不改（updated_at, id）
    assert _ids(_list(world, tokens["owner"])) == ["i-a", "i-b", "i-c"]
