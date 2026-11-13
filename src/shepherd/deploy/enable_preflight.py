"""enable 前预检 · Pre-enable preflight —— 「装了却起不来」的三道真实判据.

为什么要有这一层（而不是安装器里再写几行 ``grep``）
    旧 D10 门只判**一件事**：``shared.env`` 里模型 key 有没有值。三个假结论由此而来：

      · key 只在 ``profiles/<id>/profile.env`` 里（systemd 两个 EnvironmentFile 都加载）
        ⇒ 被误判成「没 key」，明明能起来却不 enable；
      · 模型 key 齐、**飞书凭据缺** ⇒ 照常 enable，然后网关
        ``FileNotFoundError: feishu-creds.json`` 每 5 秒重启一次（实测 462 次）；
      · 解释器存在但 ``import shepherd`` 失败 ⇒ 同理，进重启风暴。

    所以判据必须与**运行期同源**：模型 key 看两份 env 文件、飞书凭据走
    :mod:`shepherd.feishu_credentials`、解释器真跑一次 ``import shepherd``。

退出码 · Exit codes
    0 = 三项全过（可以 enable）
    3 = 缺前置但**不致命**（安装器据此「不 enable + 打印缺哪项」，安装本身仍 rc=0）
    2 = 用法错误（argparse）

用法 · Usage
    python -m shepherd.deploy.enable_preflight --profile <id> \\
        [--shepherd-home DIR] [--venv-python PATH]

🔴 红线：只打印键名与文件路径，**绝不**打印凭据值。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass

from ..feishu_credentials import (
    CredentialError,
    env_from_files,
    feishu_declared,
    feishu_env_names,
    read_env_file,
    resolve_credentials,
)
from ..paths import get_shepherd_home

EXIT_OK = 0
EXIT_USAGE = 2
#: 缺前置但**不致命**：调用方（安装器）不 enable，安装退出码仍为 0。
EXIT_MISSING = 3

#: 模型 key 的运行期兜底键名（与 ``core/llm.py`` / ``profile create`` 同源）。
DEFAULT_MODEL_KEY_ENV = "SHEPHERD_API_KEY"


@dataclass(frozen=True)
class Check:
    """一项预检结论 · One preflight check result."""

    name: str
    ok: bool
    detail: str
    fix: str = ""

    def render(self) -> str:
        head = "✅" if self.ok else "⛔"
        line = f"[preflight] {head} {self.name} — {self.detail}"
        if self.fix:
            line += f"\n            补法: {self.fix}"
        return line


def _model_key_env(profile: str, shepherd_home: str) -> str:
    """``model.api_key_env``（读不到 ⇒ 运行期兜底键名，绝不猜）。"""
    try:
        from ..config_loader import load_profile_config

        cfg = load_profile_config(profile, shepherd_home)
        key = str((cfg.get("model") or {}).get("api_key_env") or "").strip()
        return key or DEFAULT_MODEL_KEY_ENV
    except Exception:  # noqa: BLE001 —— 读不到配置就用运行期兜底键名（绝不猜一个假键名）
        return DEFAULT_MODEL_KEY_ENV


def check_model_key(profile: str, shepherd_home: str) -> Check:
    """模型 key：``shared.env`` **或** ``profiles/<id>/profile.env`` 任一有值即可。

    systemd 对 unit 里的两个 ``EnvironmentFile=`` **都加载**（后者覆盖前者）⇒
    只要任一份给了值，网关运行期就有值。旧门只看 shared.env，正是「明明有 key
    却判成没 key」的来源。
    """
    key = _model_key_env(profile, shepherd_home)
    shared = os.path.join(shepherd_home, "shared.env")
    prof = os.path.join(shepherd_home, "profiles", profile, "profile.env")
    shared_val = read_env_file(shared).get(key, "")
    prof_val = read_env_file(prof).get(key, "")

    def state(value: str) -> str:
        return "有值" if value else "空/缺失"

    detail = f"{key}（shared.env: {state(shared_val)} · profile.env: {state(prof_val)}）"
    if shared_val or prof_val:
        where = (
            "shared.env"
            if shared_val
            else f"{prof}（profile.env）"
        )
        return Check("模型 key", True, f"{detail} ⇒ 来源 {where}")
    return Check(
        "模型 key",
        False,
        detail,
        f"往 {shared} 或 {prof} 给 {key} 填上值（两份都加载，任一即可）",
    )


def check_feishu_credentials(profile: str, shepherd_home: str) -> Check:
    """飞书凭据：走**运行期同一个** resolver；非飞书实例跳过。"""
    if not feishu_declared(profile, home=shepherd_home):
        return Check("飞书凭据", True, "非飞书实例（profile 未声明 deployment.feishu）⇒ 跳过")

    app_id_env, app_secret_env = feishu_env_names(profile, home=shepherd_home)
    shared = os.path.join(shepherd_home, "shared.env")
    prof = os.path.join(shepherd_home, "profiles", profile, "profile.env")
    # ``base={}``：只看 systemd 真正加载的那两份文件 —— doctor / 安装器的**外壳环境**里
    # 恰好导出了同名变量，不代表 unit 起来的进程也有（那正是「假绿」的另一种来源）。
    environ = env_from_files((shared, prof), base={})
    try:
        creds = resolve_credentials(profile, environ=environ, home=shepherd_home)
    except CredentialError as exc:
        # 文案已含「缺什么 + 补哪里」，这里只把它原样交出去
        return Check("飞书凭据", False, str(exc))
    return Check(
        "飞书凭据",
        True,
        f"来源 {creds.source}（键名 {app_id_env}/{app_secret_env}）",
    )


def check_interpreter(venv_python: str) -> Check:
    """解释器硬闸：``import shepherd`` 真跑一次（不是「文件存在」）。"""
    if not venv_python:
        return Check("框架解释器", False, "未给 --venv-python", "重跑安装器的 venv / python-deps 阶段")
    if not os.path.isfile(venv_python):
        return Check(
            "框架解释器",
            False,
            f"不存在: {venv_python}",
            "重跑安装器的 venv 阶段（或确认 --venv 指向落点自己的 venv）",
        )
    try:
        proc = subprocess.run(
            [venv_python, "-c", "import shepherd"],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Check(
            "框架解释器",
            False,
            f"跑不起来: {venv_python}（{type(exc).__name__}）",
            "重跑安装器的 python-deps 阶段",
        )
    if proc.returncode != 0:
        return Check(
            "框架解释器",
            False,
            f"import shepherd 失败: {venv_python}",
            "重跑安装器的 python-deps 阶段（该解释器必须 editable 安装了本仓库）",
        )
    return Check("框架解释器", True, f"{venv_python} 可 import shepherd")


def run_preflight(
    profile: str, *, shepherd_home: str | None = None, venv_python: str | None = None
) -> list[Check]:
    """跑三项检查（顺序固定：模型 key → 飞书凭据 → 解释器）。"""
    home = os.path.expanduser(shepherd_home or get_shepherd_home())
    return [
        check_model_key(profile, home),
        check_feishu_credentials(profile, home),
        check_interpreter(venv_python or ""),
    ]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shepherd.deploy.enable_preflight",
        description="enable 前预检（模型 key / 飞书凭据 / 框架解释器）",
    )
    parser.add_argument("--profile", required=True, help="Profile ID（实例身份）")
    parser.add_argument(
        "--shepherd-home", default=None, help="运行时数据目录（默认 $SHEPHERD_HOME）"
    )
    parser.add_argument(
        "--venv-python", default=None, help="落点 venv 解释器（默认 <venv>/bin/python 由调用方给）"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    checks = run_preflight(
        args.profile,
        shepherd_home=args.shepherd_home,
        venv_python=args.venv_python,
    )
    for check in checks:
        print(check.render())
    failed = [c for c in checks if not c.ok]
    if not failed:
        print(f"[preflight] ✅ 三项全过 ⇒ 可以 enable（profile={args.profile}）")
        return EXIT_OK
    print(
        f"[preflight] ⛔ {len(failed)} 项未通过 ⇒ 本次不 enable（单元照落盘；补齐后手动启用）"
    )
    return EXIT_MISSING


if __name__ == "__main__":
    sys.exit(main())
