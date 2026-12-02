"""shepherd profile — Profile 管理子命令组

命令:
  shepherd profile create <id>      创建新 Profile
  shepherd profile list             列出所有 Profile
  shepherd profile show <id>        查看 Profile 详情
  shepherd profile validate <id>    校验 Profile 配置
"""

from __future__ import annotations

import argparse
import os
import sys
from copy import deepcopy

import yaml

from ..config_loader import EnvOverrideError, load_defaults, load_profile_config
from ..config_validator import format_errors, validate_config
from ..registry import DuplicateError, ProfileRecord, Registry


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
    create_p.add_argument("--gateway-mode", default="shared",
                         choices=["shared", "standalone"], help="Gateway mode (default: shared)")
    create_p.add_argument("--base-dir", default="~/.shepherd", help="Shepherd data directory")

    # list
    list_p = sub.add_parser("list", help="List all profiles")
    list_p.add_argument("--status", default=None, help="Filter by status")
    list_p.add_argument("--base-dir", default="~/.shepherd", help="Shepherd data directory")

    # show
    show_p = sub.add_parser("show", help="Show profile details")
    show_p.add_argument("id", help="Profile ID")
    show_p.add_argument("--base-dir", default="~/.shepherd", help="Shepherd data directory")

    # validate
    validate_p = sub.add_parser("validate", help="Validate profile config")
    validate_p.add_argument("id", nargs="?", default=None, help="Profile ID (omit to validate all active)")
    validate_p.add_argument("--all", action="store_true", help="Validate all profiles including draft")
    validate_p.add_argument("--base-dir", default="~/.shepherd", help="Shepherd data directory")


# ── 命令执行 ──

def handle_command(args) -> int:
    """根据解析后的参数执行对应命令。返回 exit code。"""
    action = getattr(args, "profile_action", None)
    if action == "create":
        return _cmd_create(args)
    elif action == "list":
        return _cmd_list(args)
    elif action == "show":
        return _cmd_show(args)
    elif action == "validate":
        return _cmd_validate(args)
    else:
        print("Error: unknown profile action. Available: create, list, show, validate",
              file=sys.stderr)
        return 1


# ── create ──

def _cmd_create(args) -> int:
    profile_id: str = args.id
    name: str = args.name
    icon: str = args.icon
    description: str = args.description
    inherits: str = args.inherits
    model: str = args.model
    gateway_mode: str = args.gateway_mode
    base_dir = os.path.expanduser(args.base_dir)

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

    # API Key 的**环境变量引用**（只写名字，不写值）。显式写入，让「安装器往
    # shared.env 写的占位键名」与「profile 声明的引用」**同源** —— 用户填完值即可
    # 用，不会出现「装完模型调用失败却不知缺什么」：
    #   · 运行期兜底就是 SHEPHERD_API_KEY（src/shepherd/core/llm.py：
    #     `os.environ.get(api_key_env, "SHEPHERD_API_KEY")`）
    #   · 安装器 config 阶段往 shared.env 写的键名**也正是** SHEPHERD_API_KEY
    #     （scripts/install.sh，键名从内置 provider 注册表推导）
    # 不做「--model → provider → 键名」的映射表：P0 只要这一个同名默认（见
    # docs/design/configuration.md §7.1「一条命令产出全套材料」）。
    merged["model"].setdefault("api_key_env", "SHEPHERD_API_KEY")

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
    status_filter = args.status
    base_dir = os.path.expanduser(args.base_dir)

    registry = Registry(db_path=os.path.join(base_dir, "registry.db"))
    try:
        profiles = registry.list(status=status_filter)
    except Exception as e:
        print(f"Error: Failed to list profiles: {e}", file=sys.stderr)
        return 2

    if not profiles:
        print("(no profiles found)")
        return 0

    # 统计
    status_counts: dict[str, int] = {}
    for p in profiles:
        status_counts[p.status] = status_counts.get(p.status, 0) + 1

    active_count = status_counts.get("active", 0)
    total = len(profiles)

    # 输出
    filter_str = f", {status_filter}: {total}" if status_filter else ""
    print(f"所有 Profile (共 {total} 个，active: {active_count}{filter_str})")
    print("─" * 60)
    for p in profiles:
        print(f"  {p.icon} {p.id:<22s} {p.name:<12s} {p.status:<10s} "
              f"{p.gateway_mode:<12s} {p.model}")

    return 0


# ── show ──

def _cmd_show(args) -> int:
    profile_id: str = args.id
    base_dir = os.path.expanduser(args.base_dir)

    registry = Registry(db_path=os.path.join(base_dir, "registry.db"))
    try:
        record = registry.get(profile_id)
    except Exception as e:
        print(f"Error: Failed to query registry: {e}", file=sys.stderr)
        return 2

    if record is None:
        print(f"Error: Profile '{profile_id}' not found in registry", file=sys.stderr)
        return 1

    # 尝试加载完整配置获取更多信息
    try:
        config = load_profile_config(profile_id, args.base_dir)
    except Exception:
        config = {}

    model_cfg = config.get("model", {})
    capabilities = config.get("capabilities", {})

    print(f"Profile: {profile_id}")
    print("─" * 60)
    print(f"  名称:        {record.name}")
    print(f"  图标:        {record.icon}")
    print(f"  描述:        {record.description or '(none)'}")
    print(f"  状态:        {record.status}")
    print(f"  继承:        {record.inherits}")
    print(f"  模型:        {record.model} ({model_cfg.get('provider', 'unknown')})")
    print(f"  网关模式:    {record.gateway_mode}")
    print(f"  创建时间:    {record.created_at}")
    print(f"  更新时间:    {record.updated_at}")
    print(f"  配置哈希:    {record.config_hash or '(not computed)'}")
    print(f"  人格哈希:    {record.soul_hash or '(not computed)'}")
    print()

    toolsets = capabilities.get("toolsets", [])
    if toolsets:
        print("工具集:")
        for t in toolsets:
            print(f"  - {t}")
        print()

    disabled = capabilities.get("disabled_tools", [])
    if disabled:
        print("禁用工具:")
        for t in disabled:
            print(f"  - {t}")

    return 0


# ── validate ──

def _cmd_validate(args) -> int:
    profile_id: str | None = args.id
    validate_all = args.all
    base_dir = os.path.expanduser(args.base_dir)

    registry = Registry(db_path=os.path.join(base_dir, "registry.db"))

    if profile_id:
        # 校验单个（不传 registry，duplicate 检查仅用于创建时）
        return _validate_one(profile_id, base_dir, None)
    else:
        # 校验多个
        statuses = None if validate_all else ["active"]
        try:
            profiles = registry.list()
        except Exception as e:
            print(f"Error: Failed to list profiles: {e}", file=sys.stderr)
            return 2

        if not profiles:
            print("(no profiles to validate)")
            return 0

        if not validate_all:
            profiles = [p for p in profiles if p.status == "active"]

        exit_code = 0
        for p in profiles:
            rc = _validate_one(p.id, base_dir, None)
            if rc != 0:
                exit_code = rc
        return exit_code


def _validate_one(profile_id: str, base_dir: str, registry) -> int:
    """校验单个 Profile。返回 exit code。"""
    try:
        config = load_profile_config(profile_id, base_dir)
    except FileNotFoundError as e:
        print(f"✗ {profile_id}: FILE_MISSING - {e}")
        return 2
    except yaml.YAMLError as e:
        print(f"✗ {profile_id}: YAML_PARSE_ERROR - {e}")
        return 1
    except EnvOverrideError as e:
        # L4 覆盖无法应用 ⇒ 与「配置错了」同类（启动也会在这里失败）
        print(f"✗ {profile_id}: ENV_OVERRIDE_REJECTED\n{e}")
        return 1

    errors_list = validate_config(config, registry)
    if errors_list:
        # 有 error 才视为失败
        has_errors = any(e.severity == "error" for e in errors_list)
        print(format_errors(errors_list))
        return 1 if has_errors else 0
    else:
        print(f"✓ {profile_id} 配置校验通过")
        return 0
