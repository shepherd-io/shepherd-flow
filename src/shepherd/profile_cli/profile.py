"""shepherd profile — Profile 管理子命令组

命令:
  shepherd profile create <id>      创建新 Profile
  shepherd profile set k=v …        写配置键（最小 diff / 权限三档 / 写前校验）
  shepherd profile restart [id]     重启该 profile 的网关单元并等就绪
  shepherd profile get <id> [key]   查配置键的事实（只读面，见 profile_cli/get.py）
  shepherd profile list             列出 Profile（文件系统为准）
  shepherd profile show <id>        查看 Profile 详情（YAML 为准）
  shepherd profile validate [id]    校验 Profile 配置（文件为准 + registry 卫生分段）
  shepherd profile registry sync    让登记跟上文件（--dry-run 只打印计划）
"""

from __future__ import annotations

import os
import sys
from copy import deepcopy

import yaml

from ..config_loader import load_defaults
from ..config_validator import format_errors, validate_config
from ..registry import DuplicateError, ProfileRecord, Registry
from . import filesystem as fs
from . import get as get_cmd
from . import registry_sync
from . import restart as restart_cmd
from . import set as set_cmd
from . import validate as validate_cmd
from .registry_sync import read_registry_records


def _add_base_dir(parser) -> None:
    """``--base-dir``：缺省 = ``$SHEPHERD_HOME``（**不写死** ``~/.shepherd``）.

    以前每个子命令都把字面量 ``~/.shepherd`` 当缺省 ⇒ 命令行**永远**传一个非空
    ``base_dir``，把路径唯一出口（``paths.get_shepherd_home``）整个旁路掉：设了
    ``SHEPHERD_HOME`` 也照样读写 ``$HOME/.shepherd``。缺省给 ``None``，解析权归
    :func:`shepherd.profile_cli.filesystem.resolve_home`（``get`` 读错实例 / ``set``
    写错实例的那一格就在这里）。
    """
    parser.add_argument(
        "--base-dir", default=None,
        help="Shepherd data directory（缺省 = $SHEPHERD_HOME）",
    )


# ── 子命令注册 ──

def register_subparser(subparsers) -> None:
    """向 argparse subparsers 注册 profile 子命令组。"""
    profile_parser = subparsers.add_parser(
        "profile", help="Profile management commands"
    )
    sub = profile_parser.add_subparsers(dest="profile_action")

    # create
    create_p = sub.add_parser("create", help="Create a new profile")
    create_p.add_argument("id", help="Profile ID (lowercase, hyphens only)")
    create_p.add_argument("--name", required=True, help="Display name")
    create_p.add_argument("--icon", default="🐑", help="Emoji icon (default: 🐑)")
    create_p.add_argument("--description", default="", help="One-line description")
    create_p.add_argument("--inherits", default="default", help="Inherit from profile (default: default)")
    create_p.add_argument("--model", required=True, help="Default model name")
    create_p.add_argument("--provider", default=None,
                         help="Provider name from the merged providers registry "
                              "(default: config default, e.g. deepseek)")
    create_p.add_argument("--api-key-env", dest="api_key_env", default=None,
                         help="Env var holding the model API key "
                              "(default: derived from the selected provider)")
    create_p.add_argument("--gateway-mode", default="shared",
                         choices=["shared", "standalone"], help="Gateway mode (default: shared)")
    _add_base_dir(create_p)

    # set —— 写面（最小 diff / 权限三档 / 写前校验）
    set_p = sub.add_parser(
        "set",
        help="Write config keys to profile.yaml (minimal diff; 写入面)",
    )
    set_p.add_argument(
        "assignments", nargs="+", metavar="key=value",
        help="一条或多条 k=v（批量：一次写、一次校验、一份 diff）",
    )
    set_p.add_argument(
        "--profile", default=None,
        help="目标 profile（缺省取 $SHEPHERD_PROFILE；跨 profile 需 --allow-other）",
    )
    set_p.add_argument("--dry-run", dest="dry_run", action="store_true",
                       help="只打印将会产生的最小 diff，不写文件")
    set_p.add_argument("--quiet", action="store_true", help="不打 diff（stderr）")
    set_p.add_argument("--allow-other", dest="allow_other", action="store_true",
                       help="允许写别人的 profile（仅 platform-admin；另需 --reason）")
    set_p.add_argument("--reason", default="",
                       help="跨 profile 写入的一句话理由（写进 audit.db）")
    _add_base_dir(set_p)

    # restart —— 重启网关单元并等就绪（单元名走 service_unit 单真源）
    restart_p = sub.add_parser(
        "restart",
        help="Restart this profile's gateway unit and wait until ready",
    )
    restart_p.add_argument(
        "id", nargs="?", default=None,
        help="Profile ID（缺省取 $SHEPHERD_PROFILE）",
    )
    restart_p.add_argument("--unit", default=None,
                           help="显式单元名（一号多 profile / 自定义单元时必须给）")
    restart_p.add_argument("--allow-other", dest="allow_other", action="store_true",
                           help="允许重启别人的 profile（仅 platform-admin；另需 --reason）")
    restart_p.add_argument("--reason", default="",
                           help="跨 profile 重启的一句话理由（写进 audit.db）")
    restart_p.add_argument("--timeout", type=float, default=15.0,
                           help="就绪等待上限秒数（默认 15）")
    _add_base_dir(restart_p)

    # get —— 配置键的事实（只读；不读 registry）
    get_p = sub.add_parser(
        "get",
        help="Show one key's facts (value / origin / reload / consumers) — 只读",
    )
    get_p.add_argument("id", help="Profile ID")
    get_p.add_argument(
        "key", nargs="?", default=None,
        help="点分键或前缀（前缀 ⇒ 子树）；配合 --all 可省略 · dotted key or prefix",
    )
    get_p.add_argument("--json", action="store_true", help="JSON 输出（固定字段 + schema_version）")
    get_p.add_argument("--all", action="store_true", help="schema 全量 + 末尾「未知键 / 死键」")
    get_p.add_argument(
        "--only-alive", dest="only_alive", action="store_true",
        help="只输出有消费者的键（脚本用；隐含 --all）",
    )
    _add_base_dir(get_p)

    # list
    list_p = sub.add_parser("list", help="List profiles (filesystem is the source of truth)")
    list_p.add_argument("--status", default=None, help="Filter by registry status")
    _add_base_dir(list_p)

    # show
    show_p = sub.add_parser("show", help="Show profile details (profile.yaml is the source of truth)")
    show_p.add_argument("id", help="Profile ID")
    _add_base_dir(show_p)

    # validate —— 枚举源是文件（profiles/*/profile.yaml），registry 卫生单独一段
    validate_p = sub.add_parser(
        "validate",
        help="Validate profile config (filesystem is the enumeration source)",
    )
    validate_p.add_argument("id", nargs="?", default=None,
                            help="Profile ID（省略 = 校验全部有 profile.yaml 的 profile）")
    validate_p.add_argument("--all", action="store_true",
                            help="校验全部（与省略 id 同义；保留为显式写法）")
    validate_p.add_argument("--strict", action="store_true",
                            help="配置面 warning 按失败计（registry 卫生不受影响）")
    _add_base_dir(validate_p)

    # registry —— 登记只是派生索引；sync 让文件成为唯一真源
    registry_p = sub.add_parser("registry", help="Registry index — sync with the filesystem")
    registry_sub = registry_p.add_subparsers(dest="registry_action")
    sync_p = registry_sub.add_parser(
        "sync", help="Plan (and later apply) file → registry inserts"
    )
    sync_p.add_argument(
        "--dry-run", dest="dry_run", action="store_true",
        help="只打印计划，不写（本卡唯一可用形态）",
    )
    _add_base_dir(sync_p)


# ── 命令执行 ──

def handle_command(args) -> int:
    """根据解析后的参数执行对应命令。返回 exit code。"""
    action = getattr(args, "profile_action", None)
    if action == "create":
        return _cmd_create(args)
    elif action == "set":
        return set_cmd.run(args)
    elif action == "restart":
        return restart_cmd.run(args)
    elif action == "get":
        if getattr(args, "only_alive", False):
            args.all = True
        if not args.all and not args.key:
            print("Error: 缺少 <key>（或用 --all 看全量）", file=sys.stderr)
            return get_cmd.EXIT_KEY_MISSING
        return get_cmd.run(args)
    elif action == "list":
        return _cmd_list(args)
    elif action == "show":
        return _cmd_show(args)
    elif action == "validate":
        return validate_cmd.run(args)
    elif action == "registry":
        if getattr(args, "registry_action", None) == "sync":
            return registry_sync.run(args)
        print("Error: unknown registry action. Available: sync", file=sys.stderr)
        return 2
    else:
        print("Error: unknown profile action. Available: create, set, restart, get, list, show, validate, registry",
              file=sys.stderr)
        return 2


# ── create ──

def _cmd_create(args) -> int:
    profile_id: str = args.id
    name: str = args.name
    icon: str = args.icon
    description: str = args.description
    inherits: str = args.inherits
    model: str = args.model
    provider_arg = getattr(args, "provider", None)
    api_key_env_arg = getattr(args, "api_key_env", None)
    gateway_mode: str = args.gateway_mode
    base_dir = str(fs.resolve_home(getattr(args, "base_dir", None)))

    # 快速校验
    import re
    if not re.match(r"^[a-z][a-z0-9-]*$", profile_id):
        print(f"Error: Invalid ID '{profile_id}'. Must start with lowercase, "
              f"only lowercase letters, digits, and hyphens.", file=sys.stderr)
        return 1

    if gateway_mode not in ("shared", "standalone"):
        print(f"Error: Invalid gateway mode '{gateway_mode}'. Use 'shared' or 'standalone'.",
              file=sys.stderr)
        return 1

    # 检查目录是否已存在
    profile_dir = os.path.join(base_dir, "profiles", profile_id)
    if os.path.exists(profile_dir):
        print(f"Error: Profile directory already exists: {profile_dir}", file=sys.stderr)
        return 1

    # 加载 defaults 并合并 CLI 参数
    try:
        defaults = load_defaults(base_dir)
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2

    merged = deepcopy(defaults)
    merged["profile"] = {
        "id": profile_id,
        "name": name,
        "icon": icon,
        "description": description,
        "inherits": inherits,
    }
    merged.setdefault("model", {})
    merged["model"]["default"] = model

    # Provider：显式给 --provider 时只认合并后的 providers 注册表里的名字（写错
    # 名字不静默落盘）；不给则保留默认配置里的 provider（默认 deepseek）。
    providers = merged.get("providers") or {}
    if provider_arg is not None:
        provider = str(provider_arg).strip()
        if provider not in providers:
            available = ", ".join(sorted(providers)) or "(none)"
            print(
                f"Error: Unknown provider '{provider}'. Available providers: {available}",
                file=sys.stderr,
            )
            return 1
        merged["model"]["provider"] = provider

    # API Key 的**环境变量引用**（只写名字，不写值）。显式写入，让「安装器往
    # shared.env 写的占位键名」与「profile 声明的引用」**同源** —— 用户填完值即可
    # 用，不会出现「装完模型调用失败却不知缺什么」：
    #   · 未给 --api-key-env 时按所选 provider 注册表的 api_key_env 推导
    #     （deepseek → SHEPHERD_API_KEY，doubao → DOUBAO_API_KEY）
    #   · 注册表没声明键名时回退 SHEPHERD_API_KEY（运行期兜底同名，见
    #     src/shepherd/core/llm.py / scripts/install.sh）
    # 见 docs/design/configuration.md §7.1「一条命令产出全套材料」。
    effective_provider = str(merged["model"].get("provider") or "")
    provider_spec = providers.get(effective_provider) or {}
    derived_key_env = str(provider_spec.get("api_key_env") or "").strip() or "SHEPHERD_API_KEY"
    if api_key_env_arg is not None:
        key_env = str(api_key_env_arg).strip()
        if not key_env:
            print("Error: --api-key-env must not be empty.", file=sys.stderr)
            return 1
        merged["model"]["api_key_env"] = key_env
    elif provider_arg is not None:
        # 显式选 provider ⇒ 推导值跟随所选 provider（不沿用默认层里的旧引用）
        merged["model"]["api_key_env"] = derived_key_env
    else:
        merged["model"].setdefault("api_key_env", derived_key_env)

    merged.setdefault("deployment", {})
    merged["deployment"]["gateway_mode"] = gateway_mode

    # standalone 的凭据**引用**（只写环境变量名，不写值 —— configuration.md §7.1）。
    # 校验器要求 standalone 声明平台凭据的 env 引用；而 create 产出的配置必须**自己
    # 能过校验**，否则「一条命令建身份」建完就是红的。名字与运行期读取一致：
    # src/shepherd/feishu.py 读 FEISHU_APP_ID / FEISHU_APP_SECRET。
    if gateway_mode == "standalone" and "feishu" in (
        merged["deployment"].get("platforms") or []
    ):
        feishu_ref = merged["deployment"].setdefault("feishu", {})
        feishu_ref.setdefault("app_id_env", "FEISHU_APP_ID")
        feishu_ref.setdefault("app_secret_env", "FEISHU_APP_SECRET")

    # 校验
    errors = validate_config(merged)
    error_errors = [e for e in errors if e.severity == "error"]
    if error_errors:
        print(format_errors(errors))
        return 1

    # 显示警告（不阻塞创建）
    warnings = [e for e in errors if e.severity == "warning"]
    if warnings:
        print(format_errors(warnings))
        print()

    # 创建目录并写配置
    try:
        os.makedirs(profile_dir, exist_ok=False)
    except OSError as e:
        print(f"Error: Failed to create directory: {e}", file=sys.stderr)
        return 2

    config_path = os.path.join(profile_dir, "profile.yaml")
    try:
        with open(config_path, "w") as f:
            yaml.dump(merged, f, default_flow_style=False, allow_unicode=True)
    except OSError as e:
        print(f"Error: Failed to write config: {e}", file=sys.stderr)
        return 2

    # 注册到数据库
    registry = Registry(db_path=os.path.join(base_dir, "registry.db"))
    try:
        registry.insert(ProfileRecord(
            id=profile_id,
            name=name,
            icon=icon,
            description=description,
            status="draft",
            inherits=inherits,
            model=model,
            gateway_mode=gateway_mode,
        ))
    except DuplicateError as e:
        print(f"Error: {e}", file=sys.stderr)
        print("Profile file has been written but registration failed. "
              f"Run 'shepherd profile validate {profile_id}' to check status.",
              file=sys.stderr)
        return 2

    # 成功输出
    print(f"✓ Profile \"{profile_id}\"（{name}）创建成功")
    print()
    print(f"文件位置：{config_path}")
    print()
    print("下一步：")
    print(f"  shepherd profile show {profile_id}          # 查看详情")
    print(f"  shepherd profile validate {profile_id}      # 校验配置")

    return 0


# ── list ──

def _cmd_list(args) -> int:
    """三区列表：身份（有 profile.yaml）/ 设备目录 / registry orphans.

    身份区以**文件**为准（registry 是可重建的派生索引）；``--status`` 只是按
    registry 状态**过滤**身份区 —— 状态本身没有别的来源。
    """
    base_dir = str(fs.resolve_home(getattr(args, "base_dir", None)))
    try:
        dirs = fs.scan_dirs(base_dir)
    except OSError as exc:
        print(f"Error: 读不了 profiles 目录: {exc}", file=sys.stderr)
        return 2

    identities = [item for item in dirs if item.has_config]
    devices = [item for item in dirs if not item.has_config and item.has_device_id]
    records = read_registry_records(base_dir)

    if args.status:
        wanted = args.status
        identities = [
            item for item in identities
            if (records or {}).get(item.id, {}).get("status") == wanted
        ]

    print(f"profiles（身份 · 以 profile.yaml 为准 · 共 {len(identities)} 个）")
    if not identities:
        print("  （无）")
    for item in identities:
        if item.config is None:
            print(f"  ! {item.id:<22s} 配置读不了: {item.error}")
            continue
        ident = fs.ProfileIdentity.from_config(item.id, item.config)
        icon = ident.icon or "·"
        print(
            f"  {icon} {item.id:<21s} {ident.name or '-':<14s}"
            f" {ident.gateway_mode or '-':<12s} {ident.model or '-'}"
        )

    print()
    print(f"device dirs（只有 device_id，不是身份 · 共 {len(devices)} 个）")
    if not devices:
        print("  （无）")
    for item in devices:
        print(f"  {item.id}")

    orphans = sorted(
        rid for rid in (records or {})
        if rid not in {item.id for item in dirs}
    )
    print()
    if records is None:
        print("registry orphans（registry 读不了，无法比对）")
        return 0
    print(f"registry orphans（有登记、无配置 · 共 {len(orphans)} 个）")
    if not orphans:
        print("  （无）")
    for rid in orphans:
        row = records.get(rid) or {}
        print(
            f"  {rid:<22s} {row.get('name') or '-':<14s}"
            f" {row.get('status') or '-':<10s} {row.get('model') or '-'}"
        )
    return 0


# ── show ──

def _cmd_show(args) -> int:
    """详情以 **YAML 为准**；registry 只作派生元数据注解（不一致 ⇒ 打 STALE）."""
    profile_id: str = args.id
    base_dir = str(fs.resolve_home(getattr(args, "base_dir", None)))
    records = read_registry_records(base_dir)
    record = (records or {}).get(profile_id)

    if not fs.profile_exists(profile_id, base_dir):
        print(
            f"Error: Profile '{profile_id}' 不存在"
            f"（{fs.config_path(profile_id, base_dir)} 缺失）",
            file=sys.stderr,
        )
        if record is not None:
            print(
                "  注：registry 里有登记但没有配置文件 —— orphan，登记不是真源"
                "（shepherd profile registry sync --dry-run 可查看）",
                file=sys.stderr,
            )
        return 3

    try:
        config = fs.load_yaml(profile_id, base_dir)
    except FileNotFoundError:
        return 3
    except (yaml.YAMLError, ValueError, OSError) as exc:
        print(f"Error: 配置读不了 · {exc}", file=sys.stderr)
        return 2

    ident = fs.ProfileIdentity.from_config(profile_id, config)
    print(f"Profile: {profile_id}")
    print("─" * 60)
    print(f"  配置文件:    {fs.config_path(profile_id, base_dir)}")
    print(f"  名称:        {ident.name or '(none)'}")
    print(f"  图标:        {ident.icon or '(none)'}")
    print(f"  描述:        {ident.description or '(none)'}")
    print(f"  继承:        {ident.inherits or '(none)'}")
    print(f"  模型:        {ident.model or '(none)'}"
          f"{f' ({ident.provider})' if ident.provider else ''}")
    print(f"  网关模式:    {ident.gateway_mode or '(none)'}")
    if ident.role:
        print(f"  角色:        {ident.role}")
    print()
    print("  ── registry 元数据（派生，不是身份真源）──")
    if record is None:
        print("  登记:        无记录（未登记；身份仍以 profile.yaml 为准）")
    else:
        print(f"  状态:        {record.get('status') or '-'}")
        print(f"  创建时间:    {record.get('created_at') or '-'}")
        print(f"  更新时间:    {record.get('updated_at') or '-'}")
        if (record.get("model") or "") != ident.model:
            print(
                f"PROFILE_METADATA_STALE: registry.model={record.get('model') or '-'} "
                f"≠ profile.yaml model={ident.model or '-'}"
                "（事实以 YAML 为准；登记过期，不造第二份真相）",
                file=sys.stderr,
            )
    print()

    capabilities = config.get("capabilities") or {}
    if isinstance(capabilities, dict):
        toolsets = capabilities.get("toolsets") or []
        disabled = capabilities.get("disabled_tools") or []
        if toolsets:
            print("工具集（YAML 声明 · 注意：本键当前无运行时消费者）:")
            for item in toolsets:
                print(f"  - {item}")
            print()
        if disabled:
            print("禁用工具（YAML 声明 · 注意：本键当前无运行时消费者）:")
            for item in disabled:
                print(f"  - {item}")

    print("配置键事实: shepherd profile get "
          f"{profile_id} model   （子树；--json 给机器读）")
    return 0
