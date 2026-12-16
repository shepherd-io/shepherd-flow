"""env 骨架齐全性检查 · Env skeleton completeness & idempotent top-up.

为什么要有这一层
    安装器对两份 env 文件（``shared.env`` / ``profiles/<id>/profile.env``）历来只做
    「**存在就跳过**」。于是老实例的 env 停在**生成那天**：后来新增的键
    （``SHEPHERD_BASE_URL`` / ``SHEPHERD_API_STYLE`` / ``FEISHU_BASE_URL`` …）永远补不
    进来，用户在「已安装变量」里看不到它们，只能翻文档猜。**重装不等于骨架对齐。**

    本模块把「期望键集合」与「实际文件」比对一次，**只追加缺失的键**（追加到文件末尾
    的标记块里），已有行一个字都不动 —— 不重排、不去重、不改写、不碰用户的注释。

单一真源 · Single source of truth
    期望键**全部从代码里推**，不在 bash 里另抄一份：

      · ``shared.env`` —— provider 注册表（``config_loader.DEFAULT_CONFIG["providers"]``）
        里每个 ``api_key_env`` 的并集，**加上**该 profile 的 ``model.api_key_env``
        （可能是个注册表里没有的自定义键名）；再加 ``SHEPHERD_WORKSPACE``。
      · ``profile.env`` —— 只在 profile 声明了 ``deployment.feishu`` 时才要飞书凭据键
        （``feishu_credentials.feishu_env_names``，缺省 ``FEISHU_APP_ID`` /
        ``FEISHU_APP_SECRET``）；加上三项实例级端点键 ``FEISHU_BASE_URL`` /
        ``SHEPHERD_BASE_URL`` / ``SHEPHERD_API_STYLE``。

    ⚠️ 与卡片建议的一处**有意偏差**：``model.api_key_env`` 只进 ``shared.env``，**不**进
    ``profile.env``。理由（实测过，不是推理）：unit 里两个 ``EnvironmentFile=`` 都加载、
    **后者覆盖前者**，而 ``KEY=`` 空赋值会把变量**置空**而不是「保留前值」——
    实测 ``EnvironmentFile=a.env``(``K1=real``) + ``EnvironmentFile=b.env``(``K1=``) ⇒
    进程里 ``K1=""``。所以往 ``profile.env`` 追一行空的 ``SHEPHERD_API_KEY=`` 会**把
    shared.env 里真 key 清掉**，等于用「骨架齐全」换「实例起不来」。

空值语义 · Empty-value semantics
    补的是**生效空行**（``KEY=``），不是注释；唯一例外是 ``comment_only`` 键
    （``SHEPHERD_WORKSPACE``）：只写 ``# KEY=`` 占位，因为空串会被读取端当成
    有效路径（``Path("") == "."``），把锚点静默落到进程 CWD。
    其余键的消费者：``resolve_base_url`` 遇空串跳过、``config_validator.from_env
    = bool(value) and …`` ⇒ 空值 = 未设置。

幂等与安全 · Idempotence & safety
    · 连跑两次：第二次 0 追加、文件字节不变（齐全即不打开写）。
    · 追加走 ``O_APPEND``：权限（0600）与属主天然保留，不产生临时文件残留。
    · 文件末尾没有换行 ⇒ 先补换行再追加。
    · **兄弟文件已给非空值**的键不补空行（补了就是上面那条覆盖陷阱），只在其报告里说明。
    · 只打印**键名**与路径，绝不打印任何值。

退出码 · Exit codes
    0 = 齐全 / 已补齐（**必填仍为空也不返回非 0** —— 那是 ``enable_preflight`` 的事）
    2 = 用法错误（argparse）

用法 · Usage
    python -m shepherd.deploy.env_skeleton check --profile <id> \\\\
        [--shepherd-home DIR] [--target shared|profile|both] [--repair]

Design: docs/design/configuration.md §7.1（三份 env 的键名归属）
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from ..feishu_credentials import feishu_declared, feishu_env_names, read_env_file
from ..paths import get_shepherd_home

EXIT_OK = 0
EXIT_USAGE = 2

#: 两个目标文件（CLI 的 ``--target`` 取值之一 / ``"both"`` 表示两个都查）。
TARGET_SHARED = "shared"
TARGET_PROFILE = "profile"
TARGETS = (TARGET_SHARED, TARGET_PROFILE)

#: 模型 key 的运行期兜底键名（与 ``core/llm.py`` / ``profile_cli/profile.py`` 同源）。
DEFAULT_MODEL_KEY_ENV = "SHEPHERD_API_KEY"

#: 实例级端点键（与 ``providers/provider_dialect.py`` / ``feishu.py`` 同源）。
BASE_URL_ENV = "SHEPHERD_BASE_URL"
API_STYLE_ENV = "SHEPHERD_API_STYLE"

#: 补齐块的表头（``{date}`` 为补齐当天）。写进用户文件 ⇒ 必须说清「原有内容未改动」。
BLOCK_HEADER = "# ── 安装器补齐（{date} 骨架升级；原有内容未改动）──"


@dataclass(frozen=True)
class KeySpec:
    """一个期望键 · One expected key.

    Attributes:
        key: 键名。
        required: 必填（存在但为空 ⇒ 计入「仍为空」，打印补法；**不影响退出码**）。
        comment: 补齐块里该键上方的说明行（不带 ``#``）。
        example: 示例值；只在补齐块里渲染成**注释**（``# 示例：KEY=value``），不写值。
        comment_only: 只写 ``# KEY=`` 注释占位，不写生效空行。用于「空值会被
            读取端当成有效路径」的键（``SHEPHERD_WORKSPACE``）：写生效空行会
            把默认值劫持成进程 CWD。
    """

    key: str
    required: bool = False
    comment: str = ""
    example: str = ""
    comment_only: bool = False


# ── 期望键集合 ─────────────────────────────────────────────────────────


def _merged_config(profile: str | None, shepherd_home: str | None) -> dict:
    """该实例的合并配置（读不到 profile ⇒ 内置默认；绝不因此抛出去）。"""
    from ..config_loader import DEFAULT_CONFIG

    if profile:
        try:
            from ..config_loader import load_profile_config

            return load_profile_config(profile, shepherd_home)
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001 —— 读不到就按内置默认推键名，绝不猜一个假键名
            pass
    return DEFAULT_CONFIG


def _model_key_env(cfg: dict) -> str:
    key = str((cfg.get("model") or {}).get("api_key_env") or "").strip()
    return key or DEFAULT_MODEL_KEY_ENV


def _provider_key_envs(cfg: dict) -> dict[str, list[str]]:
    """``{api_key_env: [provider 名…]}`` —— 键名 → 登记它的 provider（供说明文案用）。"""
    owners: dict[str, list[str]] = {}
    providers = cfg.get("providers") or {}
    if not isinstance(providers, dict):
        return owners
    for name, spec in providers.items():
        if not isinstance(spec, dict):
            continue
        env = str(spec.get("api_key_env") or "").strip()
        if env:
            owners.setdefault(env, []).append(str(name))
    return owners


def _shared_specs(profile: str | None, shepherd_home: str | None) -> list[KeySpec]:
    cfg = _merged_config(profile, shepherd_home)
    active = _model_key_env(cfg)
    owners = _provider_key_envs(cfg)
    keys = sorted(set(owners) | {active})
    specs: list[KeySpec] = []
    for key in keys:
        who = "/".join(owners.get(key) or []) or "当前模型"
        specs.append(
            KeySpec(
                key,
                required=(key == active),
                comment=f"{who} 的 API key（键名由 provider 注册表登记）",
            )
        )
    specs.append(
        KeySpec(
            "SHEPHERD_WORKSPACE",
            required=False,
            comment="默认工作区（留空 = 按 workspace.mode 推导：team/solo）",
            comment_only=True,
        )
    )
    return specs


def _profile_specs(profile: str | None, shepherd_home: str | None) -> list[KeySpec]:
    specs: list[KeySpec] = []
    # 飞书凭据键：只在**该 profile 真的是飞书实例**时才要（非飞书实例补了也是噪音）
    if feishu_declared(profile, home=shepherd_home):
        app_id_env, app_secret_env = feishu_env_names(profile, home=shepherd_home)
        specs.append(
            KeySpec(app_id_env, required=True, comment="飞书应用 App ID（部署侧注入）")
        )
        specs.append(
            KeySpec(app_secret_env, required=True, comment="飞书应用 App Secret（部署侧注入）")
        )
    specs.append(
        KeySpec(
            "FEISHU_BASE_URL",
            required=False,
            comment="飞书域名（留空 = 官方域名；Lark 国际版填国际版地址）",
            example="https://open.larksuite.com/open-apis",
        )
    )
    specs.append(
        KeySpec(
            BASE_URL_ENV,
            required=False,
            comment="自定义模型端点（留空 = 用 provider 内置官方端点；填前缀）",
            example="http://127.0.0.1:8000/v1",
        )
    )
    specs.append(
        KeySpec(
            API_STYLE_ENV,
            required=False,
            comment="接口风格：anthropic | openai_chat | openai_responses（留空 = 按端点自动判断）",
        )
    )
    return specs


def expected(
    target: str, *, profile: str | None = None, shepherd_home: str | None = None
) -> list[KeySpec]:
    """该文件**应有**的键（顺序稳定：先必填的凭据/模型键，后端点键）。

    ``target`` 取 ``"shared"`` / ``"profile"``；``profile`` 空 ⇒ 只按实例默认推。
    """
    if target == TARGET_SHARED:
        return _shared_specs(profile, shepherd_home)
    if target == TARGET_PROFILE:
        return _profile_specs(profile, shepherd_home)
    raise ValueError(f"未知目标文件: {target!r}（应为 {TARGETS}）")


def env_path(target: str, profile: str | None, shepherd_home: str | None = None) -> str:
    """目标文件的路径（``shared.env`` / ``profiles/<id>/profile.env``）。"""
    home = os.path.expanduser(shepherd_home or get_shepherd_home())
    if target == TARGET_SHARED:
        return os.path.join(home, "shared.env")
    if target == TARGET_PROFILE:
        if not profile:
            raise ValueError("profile.env 的路径需要 profile id")
        return os.path.join(home, "profiles", profile, "profile.env")
    raise ValueError(f"未知目标文件: {target!r}（应为 {TARGETS}）")


def sibling_path(target: str, profile: str | None, shepherd_home: str | None = None) -> str | None:
    """同一实例的**另一份** env（用于「别拿空值覆盖人家」的判定）；推不出 ⇒ ``None``。"""
    if target == TARGET_SHARED:
        return env_path(TARGET_PROFILE, profile, shepherd_home) if profile else None
    if target == TARGET_PROFILE:
        return env_path(TARGET_SHARED, None, shepherd_home)
    return None


# ── 读 / 判 ────────────────────────────────────────────────────────────


def inspect(path: str | os.PathLike[str] | None) -> dict[str, str]:
    """该文件里**生效**的键值（口径与 systemd / 运行期同源：``read_env_file``）。

    约定：**键不在返回的 dict 里 = 缺失**（含「只出现在注释里」那一态）；
    ``dict[key] == ""`` = 存在但为空。文件不存在 ⇒ 空 dict。
    """
    return read_env_file(path)


def _is_missing(present: dict[str, str], key: str) -> bool:
    return key not in present


_COMMENTED_KEY = re.compile(r"^\s*#\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=")


def _commented_keys(path: str | os.PathLike[str] | None) -> set[str]:
    """注释里出现过的键名 · Keys mentioned in comments (``# KEY=``)."""
    if not path:
        return set()
    p = Path(path)
    if not p.exists():
        return set()
    try:
        text = p.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return set()
    return {m.group(1) for m in map(_COMMENTED_KEY.match, text.splitlines()) if m}


def plan(
    path: str | os.PathLike[str] | None,
    specs: list[KeySpec],
    *,
    sibling: str | os.PathLike[str] | None = None,
) -> tuple[list[KeySpec], list[str]]:
    """算出「要补哪些」与「因兄弟文件已给值而**不补**哪些」。

    Returns:
        ``(to_add, covered)`` —— ``to_add`` 是缺失且可以安全补空行的 spec；
        ``covered`` 是缺失但兄弟文件已有非空值、补空行会覆盖掉的键名。
    """
    present = inspect(path)
    covered_values = inspect(sibling) if sibling else {}
    commented = _commented_keys(path)
    to_add: list[KeySpec] = []
    covered: list[str] = []
    for spec in specs:
        if not _is_missing(present, spec.key):
            continue
        # 只写注释占位的键：注释已存在就算补齐，避免每次 repair 重复追加。
        if spec.comment_only and spec.key in commented:
            continue
        if covered_values.get(spec.key):
            covered.append(spec.key)
            continue
        to_add.append(spec)
    return to_add, covered


def _render_block(specs: list[KeySpec], date_label: str | None = None) -> str:
    lines = [BLOCK_HEADER.format(date=date_label or date.today().isoformat())]
    for spec in specs:
        if spec.comment:
            lines.append(f"# {spec.comment}")
        if spec.example:
            lines.append(f"# 示例：{spec.key}={spec.example}")
        if spec.comment_only:
            lines.append(f"# {spec.key}=")
        else:
            lines.append(f"{spec.key}=")
    return "\n".join(lines) + "\n"


def _append(path: str | os.PathLike[str], text: str) -> None:
    """把 ``text`` 追加到文件末尾：保留权限/属主、不产生临时文件、必要时先补换行。"""
    p = Path(path)
    prefix = ""
    if p.exists():
        existing = p.read_text(encoding="utf-8", errors="surrogateescape")
        if existing and not existing.endswith("\n"):
            prefix += "\n"          # 文件末尾无换行 ⇒ 先补换行再追加
        if existing.strip():
            prefix += "\n"          # 与原有内容之间留一个空行
    payload = (prefix + text).encode("utf-8", "surrogateescape")
    if not p.parent.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)


def repair(
    path: str | os.PathLike[str],
    specs: list[KeySpec],
    *,
    sibling: str | os.PathLike[str] | None = None,
    date_label: str | None = None,
) -> list[str]:
    """补齐缺失的键（**只追加**），返回本次补了哪些键名。

    齐全 ⇒ 一个字节都不写（幂等）。``sibling`` 给了就做「空值覆盖」防护：
    兄弟文件已有非空值的键**不补**。
    """
    to_add, _covered = plan(path, specs, sibling=sibling)
    if not to_add:
        return []
    _append(path, _render_block(to_add, date_label))
    return [spec.key for spec in to_add]


# ── 报告 ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FileScan:
    """一个文件的体检结论 · One file's scan result."""

    target: str
    path: str
    specs: list[KeySpec]
    present: dict[str, str]
    missing: list[str]
    still_empty: list[str]
    covered: list[str]

    @property
    def exists(self) -> bool:
        return os.path.isfile(self.path)


def scan(
    target: str,
    profile: str | None,
    shepherd_home: str | None,
    *,
    sibling: str | os.PathLike[str] | None = None,
) -> FileScan:
    path = env_path(target, profile, shepherd_home)
    specs = expected(target, profile=profile, shepherd_home=shepherd_home)
    present = inspect(path)
    sibling = sibling if sibling is not None else sibling_path(target, profile, shepherd_home)
    to_add, covered = plan(path, specs, sibling=sibling)
    missing = [spec.key for spec in to_add] + covered
    still_empty = [spec.key for spec in specs if spec.required and present.get(spec.key) == ""]
    return FileScan(target, path, specs, present, missing, still_empty, covered)


def _render_scan(result: FileScan) -> list[str]:
    lines = [f"{result.target}.env（{result.path}）"]
    if not result.exists:
        lines.append("  ⚠️ 文件不存在（新装场景由骨架生成；重装时说明落点不对）")
    if result.missing:
        lines.append(
            f"  ⚠️ 缺 {len(result.missing)} 项：{'、'.join(result.missing)}（共 {len(result.specs)} 项）"
        )
    else:
        lines.append(f"  ✅ 齐全（共 {len(result.specs)} 项）")
    if result.covered:
        lines.append(
            f"  ℹ️ 其中 {'、'.join(result.covered)} 由另一份 env 提供 ⇒ 不补空行（空值会覆盖）"
        )
    if result.still_empty:
        lines.append(
            f"  ⛔ 必填但为空 {len(result.still_empty)} 项：{'、'.join(result.still_empty)}"
            "（补法：往该文件填真实值；填完重启该实例的网关）"
        )
    return lines


def report(
    profile: str | None,
    shepherd_home: str | None = None,
    *,
    targets: tuple[str, ...] = TARGETS,
) -> tuple[list[str], int]:
    """体检（不写文件）：返回 ``(文本行, 缺失项总数)``。

    文本行只含**键名与路径**，绝不含值。
    """
    lines: list[str] = []
    missing_total = 0
    for target in targets:
        result = scan(target, profile, shepherd_home)
        lines.extend(_render_scan(result))
        missing_total += len(result.missing)
    return lines, missing_total


# ── CLI ────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shepherd.deploy.env_skeleton",
        description="env 骨架齐全性检查（只追加缺失的键名，不改任何已有行）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="比对期望键集合；--repair 时补齐缺失的键")
    check.add_argument("--profile", default="", help="Profile ID（实例身份）")
    check.add_argument(
        "--shepherd-home", default=None, help="运行时数据目录（默认 $SHEPHERD_HOME）"
    )
    check.add_argument(
        "--target",
        choices=(*TARGETS, "both"),
        default="both",
        help="查哪份 env（默认 both）",
    )
    check.add_argument(
        "--repair", action="store_true", help="把缺失的键追加到文件末尾的标记块里"
    )
    return parser


def _conclusion(profile: str, repaired: list[str], missing_total: int,
                still_empty: list[str]) -> str:
    parts = [f"缺 {missing_total} 项", f"补 {len(repaired)} 项"]
    tail = ""
    if still_empty:
        tail = f"；必填仍为空 {len(still_empty)} 项：{'、'.join(still_empty)}"
    return f"[env-skeleton] 结论：{' · '.join(parts)}{tail}（profile={profile or '<未指定>'}）"


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command != "check":                      # pragma: no cover - argparse 保证
        raise SystemExit(EXIT_USAGE)
    profile = (args.profile or "").strip()
    home = os.path.expanduser(args.shepherd_home or get_shepherd_home())
    targets = TARGETS if args.target == "both" else (args.target,)

    repaired: list[str] = []
    missing_total = 0
    still_empty: list[str] = []
    for target in targets:
        result = scan(target, profile, home)
        for line in _render_scan(result):
            print(f"[env-skeleton] {line}")
        missing_total += len(result.missing)
        still_empty.extend(result.still_empty)
        if not args.repair:
            continue
        done = repair(
            result.path,
            result.specs,
            sibling=sibling_path(target, profile, home),
        )
        repaired.extend(done)
        if done:
            print(
                f"[env-skeleton] ✅ 已补齐 {len(done)} 项 → {result.path}"
                f"（原有内容未改动）"
            )
    print(_conclusion(profile, repaired, missing_total, still_empty))
    # 必填为空**不**是本命令的失败（那是 enable 预检的职责）⇒ 恒 0
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
