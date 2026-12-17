"""0.3.0 · S2a —— Route 选型层纯函数单测（不碰 DB / 不起 app）。

真源：``docs/design/agent-branches.md`` §8（Route Protocol）。

覆盖：
- 目录：builtin 常量 / profile route（route.yaml 存在即 opt-in 导出）/ adhoc
- 公开投影只含 route_id / name / description（不泄漏 provider / model / 权限）
- 解析顺序：继承父 → 选 route → 合并 ad-hoc 覆盖 → 校验权限子集 / 模型 allowlist → 冻结快照
- snapshot 冻结：父快照是基线（改配置不影响已有 run）；digest 可自检
- fail closed：未知 / 未授权 / 不可用 / 模型不在 allowlist / 权限越权
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from shepherd.flow import agent_run_routes as routes


def _write_route(root: Path, profile_id: str, body: str) -> Path:
    path = root / profile_id / "route.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _profile_route_yaml(**overrides: Any) -> str:
    fields = {
        "name": "alice-reviewer",
        "description": "alice 的审阅分身",
        "permissions": ["read"],
        "llm_provider": "deepseek",
        "llm_model": "deepseek-flash",
        "allowed_models": ["deepseek-flash"],
        "generation": 3,
        "owner_uid": "u-alice",
    }
    fields.update(overrides)
    lines = []
    for key, value in fields.items():
        if isinstance(value, list):
            rendered = "[" + ", ".join(str(item) for item in value) + "]"
        elif isinstance(value, bool):
            rendered = "true" if value else "false"
        elif isinstance(value, int):
            rendered = str(value)
        else:
            rendered = f'"{value}"'
        lines.append(f"{key}: {rendered}")
    return "\n".join(lines) + "\n"


# ── 1. 目录与公开投影 ────────────────────────────────────────────────────────


def test_builtin_catalog_is_available_and_public_projection_hides_internals() -> None:
    catalog = routes.builtin_catalog()
    ids = {route.route_id for route in catalog.routes}
    assert {"builtin:executor", "builtin:reviewer"} <= ids

    items = catalog.list_public(viewer_uid="u1")
    assert items, "builtin route 应对已认证主体可见"
    for item in items:
        assert set(item) == {"route_id", "name", "description"}
        text = str(item)
        assert "deepseek" not in text, "公开投影不得泄漏 provider / 模型 id"
        assert "permissions" not in text


def test_profile_route_requires_opt_in_file(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    (root / "alice" / "profile.yaml").parent.mkdir(parents=True, exist_ok=True)
    (root / "alice" / "profile.yaml").write_text("model:\n  default: x\n", encoding="utf-8")
    assert routes.load_profile_routes(root) == [], "只有 profile.yaml 不算导出 route"

    _write_route(root, "alice", _profile_route_yaml())
    loaded = routes.load_profile_routes(root)
    assert [r.route_id for r in loaded] == ["profile:alice"]
    assert loaded[0].kind == routes.ROUTE_KIND_PROFILE
    assert loaded[0].generation == 3


def test_profile_route_file_with_credentials_is_discarded(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    # 白名单外键（api_key）⇒ 整份作废，不静默放宽。
    _write_route(root, "leaky", _profile_route_yaml() + 'api_key: "sk-not-allowed"\n')
    _write_route(root, "good", _profile_route_yaml(name="good"))
    loaded = routes.load_profile_routes(root)
    assert [r.route_id for r in loaded] == ["profile:good"]


def test_profile_route_visibility_owner_isolated(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    _write_route(
        root,
        "alice",
        _profile_route_yaml(owner_uid="u-alice", name="alice-exec"),
    )
    catalog = routes.load_route_catalog(root)

    # owner 本人可见（viewer_uid 或 viewer_owner_uid 命中皆可）
    assert any(i["route_id"] == "profile:alice" for i in catalog.list_public(viewer_uid="u-alice"))
    assert any(
        i["route_id"] == "profile:alice"
        for i in catalog.list_public(viewer_uid="agent-1", viewer_owner_uid="u-alice")
    )
    # 别的 owner 不可见
    assert not any(
        i["route_id"] == "profile:alice" for i in catalog.list_public(viewer_uid="u-bob")
    )


def test_profile_route_without_owner_uid_is_scoped_to_its_own_profile(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    _write_route(root, "solo", _profile_route_yaml(owner_uid=""))
    catalog = routes.load_route_catalog(root)
    assert any(
        i["route_id"] == "profile:solo"
        for i in catalog.list_public(viewer_uid="anyone", owner_profile="solo")
    )
    assert not any(
        i["route_id"] == "profile:solo" for i in catalog.list_public(viewer_uid="anyone")
    )


# ── 2. 解析：选 route / 继承 / 覆盖 ─────────────────────────────────────────


def test_resolve_builtin_route_freezes_verifiable_snapshot() -> None:
    catalog = routes.builtin_catalog()
    res = routes.resolve_route(
        catalog, viewer_uid="u1", route_id="builtin:reviewer", now_ms=1000
    )
    assert res.route_id == "builtin:reviewer"
    assert res.route_kind == "builtin"
    assert res.llm_provider == "deepseek"
    assert res.llm_model == "deepseek-flash"
    snap = res.snapshot
    assert snap["permissions"] == ["read"]
    assert snap["allowed_models"] == ["deepseek-flash"]
    assert snap["generation"] == 1
    assert snap["inherited_from"] == ""
    assert snap["resolved_at_ms"] == 1000
    assert routes.verify_snapshot(snap) is True
    tampered = dict(snap, llm_model="deepseek-v4-pro")
    assert routes.verify_snapshot(tampered) is False


def test_empty_request_resolves_to_empty_resolution() -> None:
    res = routes.resolve_route(routes.builtin_catalog(), viewer_uid="u1", now_ms=1)
    assert res.is_empty is True
    assert res.route_id == ""
    assert res.snapshot == {}


def test_child_without_route_inherits_parent_snapshot_verbatim() -> None:
    catalog = routes.builtin_catalog()
    parent = routes.resolve_route(
        catalog, viewer_uid="u1", route_id="builtin:executor", now_ms=100
    )
    parent_run = {"run_id": "run-parent", "route_snapshot": parent.snapshot}
    child = routes.resolve_route(
        catalog, viewer_uid="u1", parent_run=parent_run, now_ms=200
    )
    assert child.route_id == "builtin:executor"
    assert child.route_kind == "builtin"
    assert child.llm_model == parent.llm_model
    assert child.snapshot["permissions"] == parent.snapshot["permissions"]
    assert child.snapshot["inherited_from"] == "run-parent"
    assert routes.verify_snapshot(child.snapshot) is True


def test_parent_snapshot_is_frozen_baseline_even_if_catalog_changes(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    path = _write_route(
        root,
        "alice",
        _profile_route_yaml(owner_uid="u1", llm_model="deepseek-flash"),
    )
    old_catalog = routes.load_route_catalog(root)
    parent = routes.resolve_route(
        old_catalog, viewer_uid="u1", route_id="profile:alice", now_ms=100
    )
    assert parent.llm_model == "deepseek-flash"

    # 配置改了（模型升级）⇒ 已有 run 的冻结快照不受影响；子 run 继承父快照（旧模型）。
    path.write_text(
        _profile_route_yaml(
            owner_uid="u1",
            llm_model="deepseek-v4-pro",
            allowed_models=["deepseek-v4-pro"],
        ),
        encoding="utf-8",
    )
    new_catalog = routes.load_route_catalog(root)
    parent_run = {"run_id": "run-parent", "route_snapshot": parent.snapshot}
    child = routes.resolve_route(
        new_catalog, viewer_uid="u1", parent_run=parent_run, now_ms=200
    )
    assert child.llm_model == "deepseek-flash"
    assert child.snapshot["generation"] == parent.snapshot["generation"]
    assert routes.verify_snapshot(child.snapshot) is True


def test_adhoc_overrides_only_narrow_model_and_permissions() -> None:
    catalog = routes.builtin_catalog()
    res = routes.resolve_route(
        catalog,
        viewer_uid="u1",
        overrides={"llm_model": "deepseek-v4-pro", "permissions": ["read"]},
        now_ms=500,
    )
    assert res.route_id == routes.ADHOC_ROUTE_ID
    assert res.route_kind == "adhoc"
    assert res.llm_model == "deepseek-v4-pro"
    assert res.snapshot["permissions"] == ["read"]
    assert res.overrides == {"llm_model": "deepseek-v4-pro", "permissions": ["read"]}
    assert res.llm_provider == "deepseek"
    assert routes.verify_snapshot(res.snapshot) is True


def test_overrides_cannot_escalate_permissions() -> None:
    with pytest.raises(routes.RouteError) as exc:
        routes.resolve_route(
            routes.builtin_catalog(),
            viewer_uid="u1",
            route_id="builtin:reviewer",
            overrides={"permissions": ["read", "write", "exec"]},
            now_ms=1,
        )
    assert exc.value.code == routes.CODE_PERMISSION_ESCALATION
    assert exc.value.details["route_id"] == "builtin:reviewer"


def test_overrides_model_must_be_in_allowlist() -> None:
    with pytest.raises(routes.RouteError) as exc:
        routes.resolve_route(
            routes.builtin_catalog(),
            viewer_uid="u1",
            route_id="builtin:reviewer",
            overrides={"llm_model": "deepseek-v4-pro"},
            now_ms=1,
        )
    assert exc.value.code == routes.CODE_MODEL_NOT_ALLOWED
    assert "deepseek-v4-pro" not in exc.value.details["allowed_models"]


def test_unknown_override_key_is_rejected() -> None:
    with pytest.raises(routes.RouteError) as exc:
        routes.resolve_route(
            routes.builtin_catalog(),
            viewer_uid="u1",
            overrides={"api_key": "sk-nope"},
            now_ms=1,
        )
    assert exc.value.code == routes.CODE_INVALID_ARGUMENT
    assert exc.value.details["key"] == "api_key"


def test_child_cannot_exceed_parent_ceiling() -> None:
    catalog = routes.builtin_catalog()
    parent = routes.resolve_route(
        catalog,
        viewer_uid="u1",
        route_id="builtin:reviewer",
        now_ms=100,
    )
    parent_run = {"run_id": "run-parent", "route_snapshot": parent.snapshot}
    # 子选更宽的 route（executor 带 write/exec）⇒ 权限越权，fail closed。
    with pytest.raises(routes.RouteError) as exc:
        routes.resolve_route(
            catalog,
            viewer_uid="u1",
            parent_run=parent_run,
            route_id="builtin:executor",
            now_ms=200,
        )
    assert exc.value.code == routes.CODE_PERMISSION_ESCALATION
    assert "run-parent" in str(exc.value.details.get("parent_run_id", ""))

    # 子选更贵的模型（researcher 的 v4-pro）⇒ 不在父 allowlist，fail closed。
    with pytest.raises(routes.RouteError) as exc2:
        routes.resolve_route(
            catalog,
            viewer_uid="u1",
            parent_run=parent_run,
            route_id="builtin:researcher",
            now_ms=200,
        )
    assert exc2.value.code == routes.CODE_MODEL_NOT_ALLOWED


def test_selecting_route_overrides_parent_only_within_ceiling() -> None:
    catalog = routes.builtin_catalog()
    parent = routes.resolve_route(
        catalog,
        viewer_uid="u1",
        route_id="builtin:executor",
        overrides={"llm_model": "deepseek-v4-pro"},
        now_ms=100,
    )
    parent_run = {"run_id": "run-parent", "route_snapshot": parent.snapshot}
    # 子显式选 reviewer：read 是父权限子集、flash 在父 allowlist 内 ⇒ 允许
    child = routes.resolve_route(
        catalog,
        viewer_uid="u1",
        parent_run=parent_run,
        route_id="builtin:reviewer",
        now_ms=200,
    )
    assert child.route_id == "builtin:reviewer"
    assert child.llm_model == "deepseek-flash"
    assert child.snapshot["permissions"] == ["read"]


# ── 3. fail closed 拒绝码 ───────────────────────────────────────────────────


def test_unknown_route_is_route_not_found() -> None:
    with pytest.raises(routes.RouteError) as exc:
        routes.resolve_route(
            routes.builtin_catalog(), viewer_uid="u1", route_id="builtin:ghost", now_ms=1
        )
    assert exc.value.code == routes.CODE_ROUTE_NOT_FOUND


def test_unauthorized_profile_route_is_route_not_authorized(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    _write_route(root, "alice", _profile_route_yaml(owner_uid="u-alice"))
    catalog = routes.load_route_catalog(root)
    with pytest.raises(routes.RouteError) as exc:
        routes.resolve_route(
            catalog, viewer_uid="u-bob", route_id="profile:alice", now_ms=1
        )
    assert exc.value.code == routes.CODE_ROUTE_NOT_AUTHORIZED


@pytest.mark.parametrize(
    "body, reason",
    [
        (_profile_route_yaml(owner_uid="u1", enabled=False), "disabled"),
        (
            _profile_route_yaml(owner_uid="u1", backend="remote"),
            "backend_unsupported",
        ),
        (
            _profile_route_yaml(
                owner_uid="u1",
                llm_model="deepseek-v4-pro",
                allowed_models=["deepseek-flash"],
            ),
            "model_not_in_allowlist",
        ),
    ],
)
def test_unavailable_route_is_route_unavailable(
    tmp_path: Path, body: str, reason: str
) -> None:
    root = tmp_path / "profiles"
    _write_route(root, "alice", body)
    catalog = routes.load_route_catalog(root)
    with pytest.raises(routes.RouteError) as exc:
        routes.resolve_route(
            catalog, viewer_uid="u1", route_id="profile:alice", now_ms=1
        )
    assert exc.value.code == routes.CODE_ROUTE_UNAVAILABLE
    assert exc.value.details.get("reason") == reason
    # 不可用的 route 也不出现在公开目录里
    assert not any(
        item["route_id"] == "profile:alice" for item in catalog.list_public(viewer_uid="u1")
    )


def test_preview_projection_matches_resolution_fields() -> None:
    res = routes.resolve_route(
        routes.builtin_catalog(), viewer_uid="u1", route_id="builtin:executor", now_ms=7
    )
    preview = res.to_preview()
    assert set(preview) == {
        "route_id",
        "route_kind",
        "route_snapshot",
        "overrides",
        "llm_provider",
        "llm_model",
    }
    assert preview["route_snapshot"] == res.snapshot
    assert routes.verify_snapshot(preview["route_snapshot"]) is True
