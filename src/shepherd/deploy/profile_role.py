"""profile.yaml 顶层 role 的补齐 · Ensure a top-level role declaration.

安装器 ``--admin`` 的落点：把「这是管理员」写进**身份配置本身**
（``profile.yaml`` 顶层 ``role:``），而不是装完再让用户手改配置。角色是身份级
声明（谁能发布共享技能 / 谁能管 profile 配置，见 ``security/roles.py``），
所以本模块的语义只有一条：

    **只补不覆盖** —— 缺 ``role`` 才写；已声明（含 ``skill-admin`` 或任何取值）
    一个字都不动。

为什么不做推断 · Why no inference
    角色**不能**从 ``--model`` / profile 名 / 目录推断（fail-closed）：管理员必须由人
    **显式**用 ``--admin`` 声明。不声明就是 standard，谁的权限都不会被顺手放大。

为什么单独成一个入口 · Why Python, not a bash append
    ``profile.yaml`` 是 YAML 不是行文本：在 bash 里 append 一行，会在「文件没有末尾
    换行」时把上一行接坏，也会在换行约定变化时静默产出非法 YAML。把
    「读 → 判键是否存在 → 顶层补写」收进 Python，既可只写一次，也可被用例覆盖。

Design: docs/design/configuration.md §7.1
"""

from __future__ import annotations

import argparse
import os
import sys

import yaml

EXIT_OK = 0
EXIT_CONFIG = 2

#: 顶层 role 键名 · The top-level key this module manages.
ROLE_KEY = "role"


class ProfileRoleError(RuntimeError):
    """配置类错误 —— 立刻非零退出并说清（不进退避重试环）。"""


def read_top_level_role(config_path: str) -> str | None:
    """读顶层 ``role``（**原值**，不做合法性过滤）· Raw top-level role.

    与 ``security/roles.py`` 的合法值过滤不同：本函数服务于「已存在就一个字不动」
    这条判据 —— 哪怕取值是当前未知的角色，也算「已声明」，绝不覆盖。
    文件缺失 / 解析失败 / 顶层不是映射 ⇒ ``None``。
    """
    if not os.path.isfile(config_path):
        return None
    try:
        with open(config_path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh.read()) or {}
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    value = data.get(ROLE_KEY)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def ensure_top_level_role(config_path: str, role: str) -> dict:
    """确保顶层 ``role`` 已声明 · Ensure a top-level role, **never** overwrite.

    返回 ``{"action": "added" | "kept", "path": ..., "role": <最终生效值>}``：

      - ``added`` —— 原先没有 ``role``，在**顶层**补一行；
      - ``kept``  —— 已声明（任何取值）⇒ 原文件逐字不动（防一次误跑的 ``--admin``
        把 ``skill-admin`` 悄悄降级成 ``platform-admin``）。
    """
    role = (role or "").strip()
    if not role:
        raise ProfileRoleError("role 不能为空")
    if not os.path.isfile(config_path):
        raise ProfileRoleError(f"profile.yaml 不存在: {config_path}")

    with open(config_path, "r", encoding="utf-8") as fh:
        text = fh.read()
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise ProfileRoleError(f"profile.yaml 不是合法 YAML: {config_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ProfileRoleError(f"profile.yaml 顶层不是映射: {config_path}")

    # 键**存在**即「已声明」—— 包括 `role:`（空值）：不覆盖，也不制造重复键。
    if ROLE_KEY in data:
        existing = data.get(ROLE_KEY)
        return {
            "action": "kept",
            "path": config_path,
            "role": existing.strip() if isinstance(existing, str) else "",
        }

    # 顶层补写：YAML 顶层键可出现在文件的任何位置（列 0），因此「追加一行」等价于
    # 「在顶层加一个键」，且**不重排、不丢注释**（整份 dump 的副作用面大于收益）。
    if text and not text.endswith("\n"):
        text += "\n"
    text += f"{ROLE_KEY}: {role}\n"

    tmp = config_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    # 保留原文件权限（profile.yaml 的权限是部署侧约定，本模块不擅改）。
    os.chmod(tmp, os.stat(config_path).st_mode & 0o777)
    os.replace(tmp, config_path)
    return {"action": "added", "path": config_path, "role": role}


# ── 命令行 · CLI ───────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shepherd.deploy.profile_role",
        description="profile.yaml 顶层 role 补齐（只补不覆盖）",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_ensure = sub.add_parser("ensure", help="确保顶层 role 已声明（已声明则不动）")
    p_ensure.add_argument("--profile-yaml", required=True, help="profile.yaml 路径")
    p_ensure.add_argument("--role", required=True, help="要确保的角色（如 platform-admin）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.action == "ensure":
            result = ensure_top_level_role(args.profile_yaml, args.role)
            if result["action"] == "added":
                print(f"[role] added: {result['path']} (role={result['role']})")
            else:
                print(f"[role] kept: {result['path']} (existing={result['role'] or '<empty>'})")
            return EXIT_OK
    except ProfileRoleError as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return EXIT_CONFIG
    return EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main())
