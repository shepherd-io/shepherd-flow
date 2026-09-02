"""配置加载器 — 四层合并 + 继承解析 + 环境变量覆盖。

四层覆盖：
  Layer 1: ~/.shepherd/defaults.yaml                (全局默认)
  Layer 2: ~/.shepherd/shared.yaml                  (实例共享配置)
  Layer 3: ~/.shepherd/profiles/<id>/profile.yaml   (Profile 覆盖)
  Layer 4: SHEPHERD_OVERRIDE_* 环境变量              (运行时覆盖)
"""

from __future__ import annotations

import os
from copy import deepcopy

import yaml

from .paths import get_shepherd_home


def _resolve_base_dir(base_dir: str | None) -> str:
    """解析配置根目录：显式传入优先，否则用 SHEPHERD_HOME（默认 ~/.shepherd）。"""
    return os.path.expanduser(base_dir) if base_dir else get_shepherd_home()


# ── 公开 API ──

def load_profile_config(profile_id: str, base_dir: str | None = None) -> dict:
    """四层合并加载 Profile 配置。

    返回合并后的完整配置 dict。
    异常: FileNotFoundError (defaults.yaml 或 profile.yaml 不存在)
    """
    base = _resolve_base_dir(base_dir)

    defaults_path = os.path.join(base, "defaults.yaml")
    if not os.path.isfile(defaults_path):
        raise FileNotFoundError(f"Defaults file not found: {defaults_path}")

    with open(defaults_path, "r") as f:
        merged = yaml.safe_load(f) or {}

    # Layer 2: 实例共享配置
    shared_path = os.path.join(base, "shared.yaml")
    if os.path.isfile(shared_path):
        with open(shared_path, "r") as f:
            shared_config = yaml.safe_load(f) or {}
        merged = _deep_merge(merged, shared_config)

    # Layer 3: Profile 覆盖
    profile_config_path = os.path.join(base, "profiles", profile_id, "profile.yaml")
    if os.path.isfile(profile_config_path):
        with open(profile_config_path, "r") as f:
            profile_config = yaml.safe_load(f) or {}
        merged = _deep_merge(merged, profile_config)
    else:
        raise FileNotFoundError(
            f"Profile config not found: {profile_config_path}"
        )

    # 注入 profile.id
    merged.setdefault("profile", {})
    merged["profile"]["id"] = profile_id

    # Layer 4: 环境变量覆盖
    merged = _apply_env_overrides(merged)

    return merged


def load_defaults(base_dir: str | None = None) -> dict:
    """仅加载 defaults.yaml（用于 Profile 创建时获取基线）。"""
    base = _resolve_base_dir(base_dir)
    path = os.path.join(base, "defaults.yaml")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Defaults file not found: {path}")
    with open(path, "r") as f:
        return yaml.safe_load(f) or {}


# ── 深度合并 ──

def _deep_merge(base: dict, override: dict) -> dict:
    """递归深度合并两个 dict。

    规则：
    - dict 字段：递归合并
    - list 字段：完全替换
    - 标量字段：override 非 None → 使用 override；否则使用 base
    - null 语义：保留 null（不 fallback 到 base）
    """
    result = deepcopy(base)
    for key, val in override.items():
        if key not in result:
            result[key] = deepcopy(val)
        elif isinstance(result[key], dict) and isinstance(val, dict):
            result[key] = _deep_merge(result[key], val)
        elif isinstance(result[key], list) and isinstance(val, list):
            result[key] = deepcopy(val)  # list: 完全替换
        elif val is not None:
            result[key] = deepcopy(val)
        # val is None: 保留 result[key]（base 值）
    return result


# ── 继承解析 ──

def resolve_inheritance_chain(profile_id: str, base_dir: str | None = None) -> list[str]:
    """解析继承链，返回 [祖先, ..., 父, 自身]。

    规则：
    - 深度限制 ≤ 3 层（含自身）
    - 循环检测：ID 重复出现 → 报错
    - inherits 指向不存在的 Profile → 报错
    """
    base = _resolve_base_dir(base_dir)
    chain: list[str] = [profile_id]
    visited: set[str] = {profile_id}
    current = profile_id

    while True:
        config_path = os.path.join(base, "profiles", current, "profile.yaml")
        if not os.path.isfile(config_path):
            break  # 配置文件不存在则链终止

        with open(config_path, "r") as f:
            cfg = yaml.safe_load(f) or {}

        inherits = cfg.get("inherits")
        if inherits is None or inherits == current:
            break  # 无继承或自继承，链终止

        if len(chain) >= 3:
            raise RecursionError(
                f"Inheritance depth exceeded for '{profile_id}': "
                f"max 3 levels allowed, attempted chain: {' → '.join(chain)}"
            )

        if inherits in visited:
            raise RecursionError(
                f"Circular inheritance detected at '{inherits}' "
                f"in chain: {' → '.join(chain)} → {inherits}"
            )

        # 验证父 Profile 存在
        parent_path = os.path.join(base, "profiles", inherits, "profile.yaml")
        if not os.path.isfile(parent_path):
            raise FileNotFoundError(
                f"Parent profile '{inherits}' (referenced by '{current}') "
                f"not found at {parent_path}"
            )

        chain.append(inherits)
        visited.add(inherits)
        current = inherits

    # 反转：祖先在前
    chain.reverse()
    return chain


# ── 环境变量覆盖 ──

def _apply_env_overrides(config: dict) -> dict:
    """应用 SHEPHERD_OVERRIDE_* 环境变量到配置。

    环境变量命名: SHEPHERD_OVERRIDE_MODEL_DEFAULT → config["model"]["default"]
    仅覆盖标量值（str, int, float, bool），不覆盖 list/dict。
    """
    prefix = "SHEPHERD_OVERRIDE_"
    overrides: dict[str, str] = {}

    for k, v in os.environ.items():
        if k.startswith(prefix) and v:
            path_key = k[len(prefix):].lower()
            overrides[path_key] = v

    if not overrides:
        return config

    result = deepcopy(config)
    for path_key, raw_value in overrides.items():
        parts = path_key.split("_")
        # 跳过过深的路径（dict/list 不覆盖）
        _set_nested_scalar(result, parts, _coerce_value(raw_value))

    return result


def _coerce_value(raw: str):
    """类型推断：true/false → bool，纯数字 → int/float，其他 → str。"""
    lower = raw.lower()
    if lower in ("true", "false"):
        return lower == "true"
    if raw.isdigit():
        return int(raw)
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def _set_nested_scalar(data: dict, path: list[str], value) -> None:
    """按路径设置嵌套标量值。路径末段之前必须都是 dict。不支持设置 list/dict。"""
    if not path:
        return
    current: dict = data
    for segment in path[:-1]:
        if segment not in current or not isinstance(current.get(segment), dict):
            return  # 路径不存在或非 dict → 静默忽略
        current = current[segment]
    final_key = path[-1]
    # 只覆盖标量（不覆盖 dict/list）
    existing = current.get(final_key)
    if isinstance(existing, (dict, list)):
        return
    current[final_key] = value
