"""``shepherd profile get`` —— 配置键的**只读**事实面.

契约（本卡验收）：

- ``get <id> <key>``：一行 ``key = value [来源层 path] 生效: startup 可写: human``
- ``--json``：固定字段 + ``schema_version``
- 前缀查询 ``get <id> model``：返回子树（agent 最常用的形态）
- ``--all``：schema 全量 + 末尾单独一段「未知键 / 死键」；``--only-alive`` 供脚本用
- **不读 registry**；身份存在性判据 = ``profiles/<id>/profile.yaml`` 存在
- 退出码：``0`` 命中 / ``1`` 键不存在 / ``2`` 配置读不了或校验失败 / ``3`` profile 不存在
- **schema 认得但配置里没写**（可选键 / 弃用旧键）⇒ **不是「键不存在」**，退出码 ``0``：
  回一句「未声明」＋ 新真源的值（弃用旧键）或「可选键」；以前这种键会同时出现在
  「键不存在」与「最近似」里，自相矛盾
- 值来自**旧键别名**时，``origin`` 指向别名那一层，行尾标 ``← 旧键别名（已弃用）``

``dead`` / ``refs`` 来自 :mod:`shepherd.config_consumers` 的扫描，
**不是** schema 里手写的标记，也不是恒为 false 的装饰。
"""

from __future__ import annotations

import difflib
import json
import sys
from typing import Any

import yaml

from .. import profile_files as fs
from ..config_consumers import scan_consumers
from ..config_loader import EnvOverrideError, load_profile_config_with_origin
from ..config_schema import CONFIG_SCHEMA, KeySpec, is_exempt, schema_version
from ..config_validator import format_errors, validate_config
from ..context.window import declared_config_paths
from .derived import derived_facts, derived_under, find_derived
from .facts import (
    KeyFact,
    all_schema_keys,
    build_fact,
    format_value,
    iter_leaves,
    lookup,
    schema_keys_under,
    subtree_keys,
)

EXIT_OK = 0
EXIT_KEY_MISSING = 1
EXIT_CONFIG_BAD = 2
EXIT_NO_PROFILE = 3


def run(args) -> int:
    """执行 ``profile get`` · Run the read-only fact query."""
    profile_id: str = args.id
    base_dir: str = str(fs.resolve_home(getattr(args, "base_dir", None)))

    # ① 身份存在性 —— 只看文件，**不读 registry**
    if not fs.profile_exists(profile_id, base_dir):
        print(
            f"Error: Profile '{profile_id}' 不存在"
            f"（{fs.config_path(profile_id, base_dir)} 缺失）"
            f" —— 判定依据是 profile.yaml，不是 registry",
            file=sys.stderr,
        )
        return EXIT_NO_PROFILE

    # ② 五层合并 + 来源
    try:
        merged, origins = load_profile_config_with_origin(profile_id, base_dir)
    except FileNotFoundError:
        print(f"Error: Profile '{profile_id}' 不存在", file=sys.stderr)
        return EXIT_NO_PROFILE
    except (yaml.YAMLError, EnvOverrideError, ValueError) as exc:
        print(f"Error: 配置读不了 · {exc}", file=sys.stderr)
        return EXIT_CONFIG_BAD
    except OSError as exc:
        print(f"Error: 配置文件读不了 · {exc}", file=sys.stderr)
        return EXIT_CONFIG_BAD

    # ③ 校验失败 ⇒ 2（配置错了，读出来的事实也不可信）
    problems = [item for item in validate_config(merged) if item.severity == "error"]
    if problems:
        print(format_errors(problems), file=sys.stderr)
        return EXIT_CONFIG_BAD

    scan = scan_consumers()

    if args.all:
        return _emit_all(profile_id, merged, origins, scan, args)
    return _emit_one(profile_id, args.key, merged, origins, scan, args)


# ── 单键 / 子树 ─────────────────────────────────────────────


def _emit_one(profile_id, key, merged, origins, scan, args) -> int:
    key = str(key).strip()
    if not key:
        print("Error: 缺少配置键 · missing <key>", file=sys.stderr)
        return EXIT_KEY_MISSING

    found, value = lookup(merged, key)
    if found and not isinstance(value, dict):
        fact = build_fact(key, merged, origins, scan)
        return _print_fact(fact, args)

    leaves = _subtree_keys(key, merged)
    if leaves:
        facts = [build_fact(leaf, merged, origins, scan) for leaf in leaves]
        return _print_subtree(key, facts, merged, origins, args)

    # 派生事实（不是配置里的键，但三个数都要能查 · §2.3）
    derived = find_derived(merged, key, declared_config_paths(origins))
    if derived is not None:
        if args.json:
            print(json.dumps(
                {"key": derived.key, "value": derived.value, "derived": True,
                 "note": derived.note, "schema_version": schema_version()},
                ensure_ascii=False, indent=2,
            ))
        else:
            print(derived.human_line())
        return EXIT_OK

    # schema 认得、配置里没写 —— 这不是「键不存在」（§2.1 可选键 / 弃用旧键）
    spec = CONFIG_SCHEMA.get(key)
    if spec is not None:
        return _print_absent(key, spec, merged, origins, scan, args)

    # 都没命中 ⇒ 键不存在（给最近似的 3 个候选，别让人靠猜）
    suggestions = difflib.get_close_matches(key, all_schema_keys(), n=3, cutoff=0.6)
    message = f"Error: 键不存在 · key not found: {key}"
    if suggestions:
        message += "\n       最近似: " + ", ".join(suggestions)
    print(message, file=sys.stderr)
    return EXIT_KEY_MISSING


def _print_absent(key: str, spec: KeySpec, merged, origins, scan, args) -> int:
    """schema 认得、配置里没写的键 · Declared in schema but absent from the config.

    报「键不存在」是错的：这个键**存在**（schema 登记、有消费者），只是没人写。
    弃用旧键更要紧 —— 它的值现在由新真源承担，只回一句「不存在」等于把人推回猜测。
    """
    fact = build_fact(key, merged, origins, scan)
    target = spec.alias_of or spec.replaced_by
    if target:
        target_fact = build_fact(target, merged, origins, scan)
        value_text = (
            "***（已脱敏）"
            if target_fact.redacted
            else (format_value(target_fact.value) if target_fact.present else "(未设置)")
        )
        hint = f"新真源 {target} = {value_text} [{target_fact.origin_text}]"
    else:
        hint = "可选键（缺省时消费方自行容错）"
    note = f"{key} 未声明；{hint}"

    if args.json:
        payload = fact.to_json()
        payload["note"] = note
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return EXIT_OK

    print(note)
    return EXIT_OK


def _subtree_keys(prefix: str, merged) -> list[str]:
    """``prefix`` 之下的键：schema 与合并配置的并集（排序）."""
    keys = set(subtree_keys(prefix, merged))
    keys.update(schema_keys_under(prefix))
    return sorted(keys)


def _print_fact(fact: KeyFact, args) -> int:
    if args.json:
        print(json.dumps(fact.to_json(), ensure_ascii=False, indent=2))
        return EXIT_OK
    print(fact.human_line())
    return EXIT_OK


def _print_subtree(prefix: str, facts: list[KeyFact], merged, origins, args) -> int:
    derived = derived_under(merged, prefix, declared_config_paths(origins))
    if args.json:
        payload: dict[str, Any] = {
            "key": prefix,
            "value": _subtree_json_value(prefix, facts),
            "type": "dict",
            "origin": None,
            "shadowed": [],
            "reload": None,
            "processes": [],
            "writable_by": None,
            "deprecated": False,
            "dead": False,
            "refs": [],
            "leaves": [fact.to_json() for fact in facts],
            "derived": [
                {"key": fact.key, "value": fact.value, "derived": True, "note": fact.note}
                for fact in derived
            ],
            "schema_version": schema_version(),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return EXIT_OK
    print(
        f"{prefix}/ —— 子树 {len(facts)} 个叶子"
        f"（alive {sum(1 for f in facts if not f.dead)} / 死键 "
        f"{sum(1 for f in facts if f.dead)}）"
    )
    for fact in facts:
        print(fact.human_line())
    if derived:
        print("  ── 派生事实（运行时解析 · 不是配置里的键）")
        for fact in derived:
            print(f"  {fact.human_line()}")
    return EXIT_OK


def _subtree_json_value(prefix: str, facts: list[KeyFact]) -> dict:
    """把子树叶子还原成嵌套 dict（只放合并配置里真实存在的键）.

    🔴 用 ``fact.shown_value`` 而不是 ``fact.value``：子树 JSON 是 ``--json`` 的另一条
    上屏路径，凭据面在这里也必须被抹掉（否则「单键脱敏、子树全裸」）。
    """
    tree: dict[str, Any] = {}
    for fact in facts:
        if not fact.present:
            continue
        rel = fact.key[len(prefix) + 1:] if fact.key.startswith(prefix + ".") else fact.key
        node = tree
        parts = rel.split(".")
        for segment in parts[:-1]:
            node = node.setdefault(segment, {})
        node[parts[-1]] = fact.shown_value
    return tree


# ── 全量 ────────────────────────────────────────────────────


def _emit_all(profile_id, merged, origins, scan, args) -> int:
    keys = all_schema_keys()
    facts = [build_fact(key, merged, origins, scan) for key in keys]
    unknown = _unknown_keys(merged)
    dead = [fact for fact in facts if fact.dead]
    dead_unknown = [
        build_fact(path, merged, origins, scan) for path in unknown
    ]
    dead_unknown = [fact for fact in dead_unknown if fact.dead]

    alive = [fact for fact in facts if not fact.dead]
    if args.only_alive:
        facts = alive

    if args.json:
        payload = {
            "profile": profile_id,
            "schema_version": schema_version(),
            "keys": [fact.to_json() for fact in facts],
            "derived": [
                {"key": fact.key, "value": fact.value, "derived": True, "note": fact.note}
                for fact in derived_facts(merged, declared_config_paths(origins))
            ],
            "unknown": [
                build_fact(path, merged, origins, scan).to_json() for path in unknown
            ],
            "dead": [fact.to_json() for fact in dead + dead_unknown],
            "counts": {
                "schema": len(keys),
                "alive": len(alive),
                "dead": len(dead) + len(dead_unknown),
                "unknown": len(unknown),
            },
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return EXIT_OK

    print(
        f"键事实 · {profile_id}（schema {len(keys)} 键"
        f" · alive {len(alive)} / 死键 {len(dead)}"
        f" · 未知键 {len(unknown)}）"
    )
    for fact in facts:
        print(fact.human_line())

    if args.only_alive:
        # 脚本形态：只有活键，一段多余的「未知 / 死键」都不要
        return EXIT_OK

    print()
    print("派生事实（运行时解析 · 不是配置里的键）")
    for fact in derived_facts(merged, declared_config_paths(origins)):
        print(f"  {fact.human_line()}")

    print()
    print("未知键 / 死键")
    if unknown:
        print("  未知键（配置里有、schema 没有 —— 豁免命名空间不计）：")
        for path in unknown:
            fact = build_fact(path, merged, origins, scan)
            print(f"    - {fact.human_line()}")
    else:
        print("  未知键：无")
    all_dead = dead + dead_unknown
    if all_dead:
        extra = f"（含 {len(dead_unknown)} 个未知键）" if dead_unknown else ""
        print(f"  死键（无消费者，改了不生效 · 共 {len(all_dead)} 个{extra}）：")
        for fact in all_dead:
            print(f"    - {fact.human_line()}")
    else:
        print("  死键：无")
    return EXIT_OK


def _unknown_keys(merged) -> list[str]:
    """合并配置里 schema 未声明、且**不属豁免命名空间**的叶子 · Unknown keys."""
    return sorted(
        path
        for path, _ in iter_leaves(merged)
        if path not in CONFIG_SCHEMA and not is_exempt(path)
    )


__all__ = [
    "EXIT_CONFIG_BAD",
    "EXIT_KEY_MISSING",
    "EXIT_NO_PROFILE",
    "EXIT_OK",
    "run",
]
