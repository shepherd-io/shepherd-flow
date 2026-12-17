"""Route 选型层（0.3.0 · S2a）：目录 / 继承 / ad-hoc 覆盖 / allowlist / 冻结快照。

Design: docs/design/agent-branches.md §8（Route Protocol）

职责边界：

- **只做选型，不落库、不调用模型**：本模块是纯函数层（无 SQL、无时钟以外的环境读取），
  输入 = 目录 + 父 run 行 + 请求的 ``route_id`` / ``overrides``，输出 =
  :class:`RouteResolution`（冻结快照 + run 字段投影）。真实落库由 ``flow/commands.py``
  在 ``BEGIN IMMEDIATE`` 事务内完成（S2a 接 create，S2b spawn 复用同一函数）。
- **route 目录（0.3.0 用配置，不新建表）**：
  - ``builtin`` 预设 —— 本模块 :data:`BUILTIN_ROUTES`（代码常量，随仓库分发）；
  - ``profile`` route —— ``profiles/<profile_id>/route.yaml``（**文件存在 = owner opt-in 导出**）；
  - ``adhoc`` —— 不登记目录，调用方只传 ``overrides``（临时角色 / 模型 / 权限覆盖）。
- **对外只暴露名字 + 一行描述**：:meth:`RouteDef.to_public` 只给
  ``route_id`` / ``name`` / ``description``；provider / 模型 id / 权限 / allowlist /
  endpoint / key 一律不进公开投影。冻结快照（:attr:`RouteResolution.snapshot`）是内部
  持久化事实（``agent_runs.route_snapshot_json``），不是列表投影。
- **解析顺序（docs/design/agent-branches.md §8.4）**：继承父 → 选 route → 合并 ad-hoc 覆盖 →
  校验权限子集 / 模型 allowlist → 冻结 ``route_snapshot_json``。
- **fail closed**：未知 route / 未授权 / 不可用 / 模型不在 allowlist / 越权权限
  一律抛 :class:`RouteError`（稳定错误码），**不回退到任意模型**。
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

import yaml

from shepherd.flow import _sqlite_guard as guard
from shepherd.paths import get_profiles_dir

# ── 稳定错误码（与 ``flow/commands.py`` / ``api/errors.py`` 同一字面量）─────────

#: 未知 route（目录里没有这个 id）。
CODE_ROUTE_NOT_FOUND = "route_not_found"
#: route 存在，但调用方无权使用（profile route 未对该 owner / profile 导出）。
CODE_ROUTE_NOT_AUTHORIZED = "route_not_authorized"
#: route 不可用（disabled / backend 非 native / 定义不自洽）。
CODE_ROUTE_UNAVAILABLE = "route_unavailable"
#: 模型不在允许枚举内（route allowlist 或父 run 的 allowlist）。
CODE_MODEL_NOT_ALLOWED = "model_not_allowed"
#: 权限不是父级权限的子集（或超出 route 自身声明的权限）。
CODE_PERMISSION_ESCALATION = "permission_escalation"
#: 请求形状非法（overrides 未知键 / 类型不对）。
CODE_INVALID_ARGUMENT = "invalid_argument"

# ── route 类型 / 策略常量 ────────────────────────────────────────────────────

ROUTE_KIND_BUILTIN = "builtin"
ROUTE_KIND_PROFILE = "profile"
ROUTE_KIND_ADHOC = "adhoc"
ROUTE_KINDS: tuple[str, ...] = (ROUTE_KIND_BUILTIN, ROUTE_KIND_PROFILE, ROUTE_KIND_ADHOC)

#: 0.3.0 只接 native backend（docs/design/agent-branches.md §8.2：其它能力不支持即 fail closed）。
SUPPORTED_BACKENDS: tuple[str, ...] = ("native",)

#: 根 run 只给 ``overrides``（adhoc）时的基线预设：权限 / 模型枚举都从这里起算。
DEFAULT_BUILTIN_ROUTE_ID = "builtin:executor"
#: ad-hoc（无目录 route）run 在 ``agent_runs.route_id`` 上的占位标识。
ADHOC_ROUTE_ID = "adhoc"
ADHOC_NAME = "adhoc"
ADHOC_DESCRIPTION = "临时覆盖：在继承基线上覆盖模型 / 权限"

#: ad-hoc 覆盖允许的键（白名单；其它键一律 400 —— fail closed，不静默忽略）。
OVERRIDE_KEYS: tuple[str, ...] = ("llm_model", "permissions")

#: profile route 配置文件（相对 ``profiles/<profile_id>/``）。
ROUTE_FILE_NAME = "route.yaml"
#: route.yaml 允许的字段（白名单）。凭据类字段（api_key / base_url / endpoint）不在
#: 白名单 ⇒ 含这些键的文件整份作废（不可用），杜绝「把密钥写进 route 配置」。
ALLOWED_ROUTE_FILE_KEYS: tuple[str, ...] = (
    "name",
    "description",
    "permissions",
    "llm_provider",
    "llm_model",
    "allowed_models",
    "generation",
    "backend",
    "enabled",
    "owner_uid",
)


@dataclass(frozen=True)
class RouteError(ValueError):
    """选型失败（``code`` 稳定；``details`` 进错误信封 details）。"""

    code: str
    message: str = ""
    details: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.details is None:
            object.__setattr__(self, "details", {})

    def __str__(self) -> str:  # pragma: no cover - 仅调试可读
        return f"{self.code}: {self.message or self.code}"


def _fail(code: str, message: str = "", **details: Any) -> NoReturn:
    raise RouteError(code, message or code, dict(details))


@dataclass(frozen=True)
class RouteDef:
    """一条 route 的**内部**定义（含模型 / 权限，不进公开投影）。"""

    route_id: str
    kind: str
    name: str
    description: str
    permissions: tuple[str, ...]
    llm_provider: str
    llm_model: str
    allowed_models: tuple[str, ...]
    generation: int = 1
    backend: str = "native"
    enabled: bool = True
    owner_profile: str = ""
    owner_uid: str = ""

    def to_public(self) -> dict[str, str]:
        """对外投影：**只有** route 名字 + 一行描述（不含 provider / model / 权限）。"""
        return {"route_id": self.route_id, "name": self.name, "description": self.description}

    def unavailability(self) -> str:
        """返回不可用原因（空串 = 可用）。"""
        if not self.enabled:
            return "disabled"
        if self.backend not in SUPPORTED_BACKENDS:
            return "backend_unsupported"
        if not self.llm_provider or not self.llm_model:
            return "model_unset"
        if self.llm_model not in self.allowed_models:
            return "model_not_in_allowlist"
        return ""


# ── 内置预设（builtin） ──────────────────────────────────────────────────────

BUILTIN_ROUTES: tuple[RouteDef, ...] = (
    RouteDef(
        route_id="builtin:executor",
        kind=ROUTE_KIND_BUILTIN,
        name="executor",
        description="默认执行者：读写工作区并运行命令",
        permissions=("exec", "read", "write"),
        llm_provider="deepseek",
        llm_model="deepseek-flash",
        # 执行者可在快速档与推理档之间切换（是否允许由父 run 的 allowlist 收窄）。
        allowed_models=("deepseek-flash", "deepseek-v4-pro"),
        generation=1,
    ),
    RouteDef(
        route_id="builtin:reviewer",
        kind=ROUTE_KIND_BUILTIN,
        name="reviewer",
        description="只读审阅：读取与分析，不修改文件",
        permissions=("read",),
        llm_provider="deepseek",
        llm_model="deepseek-flash",
        allowed_models=("deepseek-flash",),
        generation=1,
    ),
    RouteDef(
        route_id="builtin:researcher",
        kind=ROUTE_KIND_BUILTIN,
        name="researcher",
        description="只读调研：检索资料与联网阅读",
        permissions=("read",),
        llm_provider="deepseek",
        llm_model="deepseek-v4-pro",
        allowed_models=("deepseek-v4-pro",),
        generation=1,
    ),
)


# ── 目录 ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RouteCatalog:
    """route 目录（builtin 常量 + 已 opt-in 导出的 profile route）。"""

    routes: tuple[RouteDef, ...] = ()

    def get(self, route_id: str) -> RouteDef | None:
        key = str(route_id or "")
        for route in self.routes:
            if route.route_id == key:
                return route
        return None

    def list_public(
        self,
        *,
        viewer_uid: str = "",
        viewer_owner_uid: str = "",
        owner_profile: str = "",
    ) -> list[dict[str, str]]:
        """当前调用方可见的目录（**只**名字 + 一行描述）。

        可见 ⇔ 可用 且 已授权（builtin 对所有已认证主体可见；profile route 只对
        导出的 owner / 该 profile 自己的 run 可见）。
        """
        items: list[dict[str, str]] = []
        for route in self.routes:
            if route.unavailability():
                continue
            if not route_authorized(
                route,
                viewer_uid=viewer_uid,
                viewer_owner_uid=viewer_owner_uid,
                owner_profile=owner_profile,
            ):
                continue
            items.append(route.to_public())
        return items


def route_authorized(
    route: RouteDef,
    *,
    viewer_uid: str = "",
    viewer_owner_uid: str = "",
    owner_profile: str = "",
) -> bool:
    """授权判据（owner / profile 隔离）。

    - ``builtin``：对所有已认证主体可见；
    - ``profile`` 声明了 ``owner_uid``：只有该 owner 本人或其名下主体（``viewer_owner_uid``）
      可见 —— 别的 owner / 别的 profile 看不到，也选不了；
    - ``profile`` 未声明 ``owner_uid``：只对 ``owner_profile == 导出 profile`` 的 run 可见
      （profile 分身给自己用）。
    """
    if route.kind == ROUTE_KIND_BUILTIN:
        return True
    if route.kind != ROUTE_KIND_PROFILE:
        return False
    if route.owner_uid:
        return bool(viewer_uid) and (
            viewer_uid == route.owner_uid
            or (bool(viewer_owner_uid) and viewer_owner_uid == route.owner_uid)
        )
    return bool(owner_profile) and owner_profile == route.owner_profile


# ── profile route 配置加载 ───────────────────────────────────────────────────


def _as_str_tuple(value: Any) -> tuple[str, ...] | None:
    """字符串列表 ⇒ 去重排序元组；非法形状返回 ``None``。"""
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        return None
    out: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return None
        out.add(item.strip())
    return tuple(sorted(out))


def _parse_profile_route(profile_id: str, raw: Any) -> RouteDef | None:
    """``route.yaml`` → :class:`RouteDef`；任何不自洽 ⇒ ``None``（整条不可用，不静默放宽）。"""
    if not isinstance(raw, Mapping):
        return None
    if any(str(k) not in ALLOWED_ROUTE_FILE_KEYS for k in raw):
        # 白名单外的键（典型：api_key / base_url / endpoint）⇒ 整份作废。
        return None
    name = raw.get("name", profile_id)
    description = raw.get("description", "")
    if not isinstance(name, str) or not name.strip():
        return None
    if not isinstance(description, str):
        return None
    permissions = _as_str_tuple(raw.get("permissions"))
    if permissions is None:
        return None
    llm_provider = raw.get("llm_provider", "")
    llm_model = raw.get("llm_model", "")
    if not isinstance(llm_provider, str) or not llm_provider.strip():
        return None
    if not isinstance(llm_model, str) or not llm_model.strip():
        return None
    allowed_raw = raw.get("allowed_models", [llm_model])
    allowed = _as_str_tuple(allowed_raw)
    if allowed is None or not allowed:
        return None
    generation = raw.get("generation", 1)
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        return None
    backend = raw.get("backend", "native")
    if not isinstance(backend, str) or not backend.strip():
        return None
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        return None
    owner_uid = raw.get("owner_uid", "")
    if not isinstance(owner_uid, str):
        return None
    return RouteDef(
        route_id=f"profile:{profile_id}",
        kind=ROUTE_KIND_PROFILE,
        name=name.strip(),
        description=description.strip(),
        permissions=permissions,
        llm_provider=llm_provider.strip(),
        llm_model=llm_model.strip(),
        allowed_models=allowed,
        generation=generation,
        backend=backend.strip(),
        enabled=enabled,
        owner_profile=profile_id,
        owner_uid=owner_uid.strip(),
    )


def load_profile_routes(profiles_dir: str | os.PathLike[str] | None = None) -> list[RouteDef]:
    """扫描 ``profiles/*/route.yaml``（文件存在 = owner opt-in 导出）。"""
    root = Path(profiles_dir) if profiles_dir is not None else Path(get_profiles_dir())
    if not root.is_dir():
        return []
    routes: list[RouteDef] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if not child.is_dir():
            continue
        path = child / ROUTE_FILE_NAME
        if not path.is_file():
            continue
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError, UnicodeDecodeError):
            continue
        parsed = _parse_profile_route(child.name, raw)
        if parsed is not None:
            routes.append(parsed)
    return routes


def load_route_catalog(profiles_dir: str | os.PathLike[str] | None = None) -> RouteCatalog:
    """目录 = builtin 预设 + 已导出的 profile route（profile 按名字排序，顺序稳定）。"""
    return RouteCatalog(routes=tuple(BUILTIN_ROUTES) + tuple(load_profile_routes(profiles_dir)))


def builtin_catalog() -> RouteCatalog:
    """只要 builtin 预设的目录（无 profile 扫描；测试 / 默认回退用）。"""
    return RouteCatalog(routes=tuple(BUILTIN_ROUTES))


# ── overrides 规范化 ─────────────────────────────────────────────────────────


def normalize_overrides(overrides: Any) -> dict[str, Any]:
    """规范化 ad-hoc 覆盖（白名单键 + 窄类型）。

    - 空 / ``None`` ⇒ ``{}``；
    - 未知键 ⇒ 400 ``invalid_argument``（不静默忽略 —— 写错键名的人该知道自己没生效）；
    - ``llm_model``：非空字符串；
    - ``permissions``：字符串列表（去重排序）。
    """
    if overrides is None:
        return {}
    if not isinstance(overrides, Mapping):
        _fail(CODE_INVALID_ARGUMENT, "overrides_not_object", field="overrides")
    normalized: dict[str, Any] = {}
    unknown = sorted(str(k) for k in overrides if str(k) not in OVERRIDE_KEYS)
    if unknown:
        _fail(
            CODE_INVALID_ARGUMENT,
            f"unknown_override_key:{unknown[0]}",
            field="overrides",
            key=unknown[0],
        )
    if "llm_model" in overrides:
        value = overrides["llm_model"]
        if not isinstance(value, str) or not value.strip():
            _fail(CODE_INVALID_ARGUMENT, "llm_model_not_string", field="llm_model")
        normalized["llm_model"] = value.strip()
    if "permissions" in overrides:
        value = overrides["permissions"]
        if not isinstance(value, (list, tuple)) or any(
            not isinstance(item, str) or not item.strip() for item in value
        ):
            _fail(CODE_INVALID_ARGUMENT, "permissions_not_string_list", field="permissions")
        normalized["permissions"] = sorted({item.strip() for item in value})
    return normalized


# ── 解析结果 ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RouteResolution:
    """解析结果：run 字段投影 + 冻结快照（空解析 = 无 route）。"""

    route_id: str = ""
    route_kind: str = ""
    llm_provider: str = ""
    llm_model: str = ""
    snapshot: dict[str, Any] = None  # type: ignore[assignment]
    overrides: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.snapshot is None:
            object.__setattr__(self, "snapshot", {})
        if self.overrides is None:
            object.__setattr__(self, "overrides", {})

    @property
    def is_empty(self) -> bool:
        return not self.route_id and not self.snapshot

    def to_preview(self) -> dict[str, Any]:
        """preview 响应体（不落库的解析结果）。"""
        return {
            "route_id": self.route_id,
            "route_kind": self.route_kind,
            "route_snapshot": dict(self.snapshot),
            "overrides": dict(self.overrides),
            "llm_provider": self.llm_provider,
            "llm_model": self.llm_model,
        }


def _snapshot_digest(snapshot: Mapping[str, Any]) -> str:
    """规范 JSON 的 SHA-256（排序键、无空格）—— 冻结快照的完整性锚点。"""
    payload = {k: v for k, v in snapshot.items() if k != "snapshot_digest"}
    return hashlib.sha256(guard.dumps(payload).encode("utf-8")).hexdigest()


def _freeze_snapshot(
    *,
    route_id: str,
    route_kind: str,
    name: str,
    description: str,
    generation: int,
    permissions: Iterable[str],
    llm_provider: str,
    llm_model: str,
    allowed_models: Iterable[str],
    inherited_from: str,
    now_ms: int,
) -> dict[str, Any]:
    """冻结解析结果（此后再改配置不影响本条 run —— 快照只读、带 digest）。"""
    snapshot: dict[str, Any] = {
        "route_id": route_id,
        "route_kind": route_kind,
        "name": name,
        "description": description,
        "generation": int(generation),
        "backend": "native",
        "permissions": sorted(set(permissions)),
        "llm_provider": llm_provider,
        "llm_model": llm_model,
        "allowed_models": sorted(set(allowed_models)),
        "inherited_from": inherited_from,
        "resolved_at_ms": int(now_ms),
    }
    snapshot["snapshot_digest"] = _snapshot_digest(snapshot)
    return snapshot


def resolve_route(
    catalog: RouteCatalog | None,
    *,
    viewer_uid: str = "",
    viewer_owner_uid: str = "",
    parent_run: Mapping[str, Any] | None = None,
    owner_profile: str = "",
    route_id: str = "",
    overrides: Any = None,
    now_ms: int,
) -> RouteResolution:
    """按 docs/design/agent-branches.md §8.4 的顺序解析：继承父 → 选 route → 合并覆盖 → 校验子集 / allowlist → 冻结。

    ``parent_run`` 是父 run 的字典（``agent_branch_store.run_to_dict`` 形状）；
    带 ``route_snapshot`` 时它就是**冻结基线**（不再回查目录配置）。
    无 route / 无覆盖 / 父无 route ⇒ 返回空解析（与 S1a 的无 route run 行为一致）。
    """
    active_catalog = catalog if catalog is not None else builtin_catalog()
    norm_overrides = normalize_overrides(overrides)
    requested_route = str(route_id or "").strip()

    # ── ① 继承父：父快照是冻结基线（也是权限 / 模型枚举的天花板）──────────────
    parent_snapshot: Mapping[str, Any] | None = None
    parent_permissions: frozenset[str] | None = None
    parent_allowed: frozenset[str] | None = None
    parent_run_id = ""
    if parent_run is not None:
        snap = parent_run.get("route_snapshot") or {}
        if isinstance(snap, Mapping) and snap:
            parent_snapshot = snap
            parent_run_id = str(parent_run.get("run_id") or "")
            parent_permissions = frozenset(str(p) for p in (snap.get("permissions") or ()))
            parent_allowed = frozenset(str(m) for m in (snap.get("allowed_models") or ()))
            if not parent_allowed:
                # 父快照没声明模型枚举 ⇒ 天花板 = 父快照实际模型（保守误用最小面）。
                model = str(snap.get("llm_model") or "")
                parent_allowed = frozenset({model}) if model else frozenset()

    # ── ② 选 route / 继承 / adhoc ────────────────────────────────────────────
    inherited_from = ""
    if requested_route:
        route = active_catalog.get(requested_route)
        if route is None:
            _fail(
                CODE_ROUTE_NOT_FOUND,
                f"未知 route：{requested_route}",
                route_id=requested_route,
            )
        if not route_authorized(
            route,
            viewer_uid=viewer_uid,
            viewer_owner_uid=viewer_owner_uid,
            owner_profile=owner_profile,
        ):
            _fail(
                CODE_ROUTE_NOT_AUTHORIZED,
                f"route={requested_route} 未对调用方授权",
                route_id=requested_route,
            )
        reason = route.unavailability()
        if reason:
            _fail(
                CODE_ROUTE_UNAVAILABLE,
                f"route={requested_route} 不可用（{reason}）",
                route_id=requested_route,
                reason=reason,
            )
        route_id_v = route.route_id
        route_kind = route.kind
        name = route.name
        description = route.description
        generation = route.generation
        permissions = frozenset(route.permissions)
        llm_provider = route.llm_provider
        llm_model = route.llm_model
        allowed = frozenset(route.allowed_models)
    elif parent_snapshot is not None:
        # 缺 route 时默认继承父 —— 逐字复用冻结快照（不回查目录，配置改了也不影响）。
        inherited_from = parent_run_id
        route_id_v = str(parent_snapshot.get("route_id") or "")
        route_kind = str(parent_snapshot.get("route_kind") or "")
        name = str(parent_snapshot.get("name") or "")
        description = str(parent_snapshot.get("description") or "")
        generation = int(parent_snapshot.get("generation") or 0)
        permissions = frozenset(str(p) for p in (parent_snapshot.get("permissions") or ()))
        llm_provider = str(parent_snapshot.get("llm_provider") or "")
        llm_model = str(parent_snapshot.get("llm_model") or "")
        allowed = frozenset(parent_allowed or ())
    elif norm_overrides:
        # 只有 ad-hoc 覆盖、没有可继承的父 route ⇒ 以默认内置预设为基线，记为 adhoc。
        default_route = active_catalog.get(DEFAULT_BUILTIN_ROUTE_ID)
        if default_route is None:
            _fail(
                CODE_ROUTE_UNAVAILABLE,
                f"默认 route={DEFAULT_BUILTIN_ROUTE_ID} 不可用",
                route_id=DEFAULT_BUILTIN_ROUTE_ID,
                reason="default_route_missing",
            )
        route_id_v = ADHOC_ROUTE_ID
        route_kind = ROUTE_KIND_ADHOC
        name = ADHOC_NAME
        description = ADHOC_DESCRIPTION
        generation = default_route.generation
        permissions = frozenset(default_route.permissions)
        llm_provider = default_route.llm_provider
        llm_model = default_route.llm_model
        allowed = frozenset(default_route.allowed_models)
    else:
        return RouteResolution()

    # ── ③ 合并 ad-hoc 覆盖（只能收窄，不能扩张）──────────────────────────────
    effective_permissions = frozenset(permissions)
    effective_model = llm_model
    effective_allowed = frozenset(allowed)
    if "permissions" in norm_overrides:
        requested_perms = frozenset(norm_overrides["permissions"])
        if not requested_perms <= effective_permissions:
            extra = sorted(requested_perms - effective_permissions)
            _fail(
                CODE_PERMISSION_ESCALATION,
                f"覆盖权限超出 route={route_id_v} 声明的集合：{extra}",
                route_id=route_id_v,
                permissions=extra,
            )
        effective_permissions = requested_perms
    if "llm_model" in norm_overrides:
        wanted_model = str(norm_overrides["llm_model"])
        if wanted_model not in effective_allowed:
            _fail(
                CODE_MODEL_NOT_ALLOWED,
                f"模型 {wanted_model} 不在 route={route_id_v} 的允许枚举内",
                route_id=route_id_v,
                llm_model=wanted_model,
                allowed_models=sorted(effective_allowed),
            )
        effective_model = wanted_model

    # ── ④ 校验权限子集 / 模型 allowlist（父级天花板）─────────────────────────
    if parent_permissions is not None and not effective_permissions <= parent_permissions:
        extra = sorted(effective_permissions - parent_permissions)
        _fail(
            CODE_PERMISSION_ESCALATION,
            f"权限超出父 run 的天花板：{extra}",
            route_id=route_id_v,
            permissions=extra,
            parent_run_id=parent_run_id,
        )
    if parent_allowed is not None:
        effective_allowed = effective_allowed & parent_allowed
        if effective_model not in effective_allowed:
            _fail(
                CODE_MODEL_NOT_ALLOWED,
                f"模型 {effective_model} 不在父 run 的允许枚举内",
                route_id=route_id_v,
                llm_model=effective_model,
                allowed_models=sorted(effective_allowed),
                parent_run_id=parent_run_id,
            )
    if effective_model not in effective_allowed:
        _fail(
            CODE_MODEL_NOT_ALLOWED,
            f"模型 {effective_model} 不在允许枚举内",
            route_id=route_id_v,
            llm_model=effective_model,
            allowed_models=sorted(effective_allowed),
        )

    # ── ⑤ 冻结 route_snapshot_json ───────────────────────────────────────────
    snapshot = _freeze_snapshot(
        route_id=route_id_v,
        route_kind=route_kind,
        name=name,
        description=description,
        generation=generation,
        permissions=effective_permissions,
        llm_provider=llm_provider,
        llm_model=effective_model,
        allowed_models=effective_allowed,
        inherited_from=inherited_from,
        now_ms=now_ms,
    )
    return RouteResolution(
        route_id=route_id_v,
        route_kind=route_kind,
        llm_provider=llm_provider,
        llm_model=effective_model,
        snapshot=snapshot,
        overrides=norm_overrides,
    )


def verify_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """快照完整性自检（digest 对得上 ⇒ 没被改过）。"""
    if not isinstance(snapshot, Mapping) or not snapshot:
        return False
    given = str(snapshot.get("snapshot_digest") or "")
    return bool(given) and given == _snapshot_digest(snapshot)
