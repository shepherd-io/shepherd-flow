"""飞书凭据解析 · Feishu credential resolution — **单一真源**.

为什么要有这个模块
    同仓曾有三套口径：网关（``gateway/run_feishu.py``）**只认 JSON**、启动播报
    （``scripts/startup_notify.py``）**JSON → 环境变量**兜底、审计脚本
    （``scripts/feishu-message-audit.py``）又只认 JSON。三套口径的直接后果是
    「装完却起不来」：安装器只写 **env 键名骨架**（值由部署侧注入），而网关只读
    JSON 文件 —— 环境里明明有凭据，网关仍按「文件不存在」崩掉。
    本模块把「凭据从哪来」收敛成一处，三处调用方（+ doctor / enable 预检）全部走它。

解析顺序（先到先得，**前一级非空即胜出**）
    ① ``profile.yaml`` 的 ``deployment.feishu.app_id_env`` / ``app_secret_env``
       （缺省 ``FEISHU_APP_ID`` / ``FEISHU_APP_SECRET``）指向的环境变量
       —— systemd 经 ``EnvironmentFile=``（shared.env → profile.env，后者覆盖前者）
       注进进程环境，故运行期这一级就是「部署侧注入的值」；
    ② ``<SHEPHERD_HOME>/feishu-creds-<profile>.json``（per-profile 凭据文件）；
    ③ ``<SHEPHERD_HOME>/feishu-creds.json``（全局凭据文件）；
    ④ 四者皆空 ⇒ :class:`CredentialError`（文案可直接照做：说清缺什么 + 填哪里）。

🔴 红线：凭据**值**绝不出现在日志 / 异常 / doctor 输出里 —— 只报键名与文件路径。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .paths import get_shepherd_home

#: 缺省环境变量名（profile 未声明 ``deployment.feishu.*_env`` 时用）。
DEFAULT_APP_ID_ENV = "FEISHU_APP_ID"
DEFAULT_APP_SECRET_ENV = "FEISHU_APP_SECRET"

#: per-profile 凭据文件名模板 / global 凭据文件名。
PROFILE_CREDS_TEMPLATE = "feishu-creds-{profile}.json"
GLOBAL_CREDS_NAME = "feishu-creds.json"


class CredentialError(Exception):
    """凭据解析失败 —— 配置类错误（文案可直接照做，调用方据此退 2 / 不 enable）。"""


@dataclass(frozen=True)
class FeishuCredentials:
    """解析结果 · Resolved credentials (+ where they came from).

    ``source`` 形如 ``env:FEISHU_APP_ID`` / ``json:/abs/path.json``；
    **只描述来源，不带值**（doctor / 日志可以放心打印）。
    """

    app_id: str
    app_secret: str
    source: str
    #: 归属 profile 的飞书域名覆盖（``FEISHU_BASE_URL``，留空 = 按进程环境/默认官方域名）。
    base_url: str = ""

    @property
    def app_id_env(self) -> str:
        """来源是环境变量时给出键名（供文案用），否则空串。"""
        return self.source[len("env:"):] if self.source.startswith("env:") else ""


# ── env 文件 / 进程环境 ─────────────────────────────────────────────────


def read_env_file(path: str | os.PathLike[str] | None) -> dict[str, str]:
    """读一个 ``KEY=value`` 形态的 env 文件（systemd ``EnvironmentFile=`` 口径）。

    只认 ``KEY=value``：跳过空行与 ``#`` / ``;`` 注释，容忍可选的 ``export `` 前缀
    与成对引号；文件不存在 / 读不动 ⇒ **空 dict**（调用方据此判「没值」，绝不猜）。
    """
    if not path:
        return {}
    values: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def env_from_files(
    paths: list[str] | tuple[str, ...], base: Mapping[str, str] | None = None
) -> dict[str, str]:
    """按**给定顺序**叠加 env 文件（后面的覆盖前面的），再叠加非空的进程环境。

    顺序恒为 systemd 的加载顺序（``shared.env`` 在前、``profile.env`` 在后 ⇒ 后者
    覆盖前者）；进程环境里的非空值最后覆盖 —— 它就是「真正生效的运行期取值」。
    """
    merged: dict[str, str] = {}
    for path in paths:
        merged.update(read_env_file(path))
    for key, value in (os.environ if base is None else base).items():
        if value:
            merged[key] = value
    return merged


# ── profile.yaml：env 键名 / 是否飞书实例 ───────────────────────────────


def _load_profile_config(profile: str | None, home: str | None) -> dict | None:
    """读 profile 配置（继承 / 覆盖层由 ``config_loader`` 负责，这里不另实现一份）。

    读不到（无 profile / 文件缺 / 解析失败）⇒ ``None`` —— 调用方按缺省值继续，
    **不把「读不到」当成「非飞书实例」**。意外失败（例如解释器缺 ``yaml``）会在
    stderr 留一行：静默回落到缺省键名是最难查的一类错，宁可说一句。
    """
    if not profile:
        return None
    try:
        from .config_loader import load_profile_config

        return load_profile_config(profile, home)
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001 - 读不到就按缺省键名，但绝不装作读到了
        print(
            f"[credentials] ⚠️ 读不到 profile 配置（{type(exc).__name__}: {exc}）"
            f"⇒ 按缺省键名 {DEFAULT_APP_ID_ENV}/{DEFAULT_APP_SECRET_ENV} 解析",
            file=sys.stderr,
            flush=True,
        )
        return None


def feishu_env_names(
    profile: str | None = None, *, home: str | None = None
) -> tuple[str, str]:
    """该 profile 声明的 ``(app_id_env, app_secret_env)``（未声明 ⇒ 缺省名）。

    名字来自 ``deployment.feishu.app_id_env`` / ``app_secret_env``（框架单一真源，
    不在调用方另抄一份）；空 / 缺 / profile 读不到一律回落到缺省键名。
    """
    cfg = _load_profile_config(profile, home) or {}
    feishu = ((cfg.get("deployment") or {}).get("feishu") or {})
    if not isinstance(feishu, dict):
        feishu = {}
    app_id_env = str(feishu.get("app_id_env") or "").strip() or DEFAULT_APP_ID_ENV
    app_secret_env = (
        str(feishu.get("app_secret_env") or "").strip() or DEFAULT_APP_SECRET_ENV
    )
    return app_id_env, app_secret_env


def feishu_declared(
    profile: str | None = None, *, home: str | None = None
) -> bool:
    """该 profile 是否是**飞书实例**（声明了 ``deployment.feishu`` 或平台含 feishu）。

    非飞书实例 ⇒ enable 预检**跳过**凭据检查（它不会跑飞书网关）。
    profile 读不到 ⇒ ``True``（保守：证明不了「非飞书」，就照飞书查）。
    """
    cfg = _load_profile_config(profile, home)
    if cfg is None:
        return True
    deployment = cfg.get("deployment") or {}
    if not isinstance(deployment, dict):
        return True
    if isinstance(deployment.get("feishu"), dict):
        return True
    platforms = deployment.get("platforms") or []
    return "feishu" in [str(p) for p in platforms]


# ── 凭据文件 ───────────────────────────────────────────────────────────


def credential_file_candidates(
    profile: str | None = None, *, home: str | None = None
) -> list[str]:
    """按优先级列出凭据文件候选（per-profile → 全局）。"""
    base = os.path.expanduser(home or get_shepherd_home())
    candidates: list[str] = []
    if profile:
        candidates.append(
            os.path.join(base, PROFILE_CREDS_TEMPLATE.format(profile=profile))
        )
    candidates.append(os.path.join(base, GLOBAL_CREDS_NAME))
    return candidates


def _read_credential_file(path: str) -> tuple[str, str]:
    """从 JSON 凭据文件取出 ``(app_id, app_secret)``；取不到 ⇒ ``("", "")``。

    键名优先（``app_id`` / ``app_secret``），缺失时按**位置**取前两个值 —— 历史
    凭据文件（以及 ``run_feishu.py`` 早期的 ``vals[0] / vals[1]`` 口径）就是
    「第一个是 id、第二个是 secret」。任何异常都吞掉（坏文件等于没这个文件）。
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(data, dict) or not data:
        return "", ""
    app_id = str(data.get("app_id") or "").strip()
    app_secret = str(data.get("app_secret") or "").strip()
    if app_id and app_secret:
        return app_id, app_secret
    values = [str(v).strip() for v in data.values() if isinstance(v, str)]
    if not app_id and values:
        app_id = values[0]
    if not app_secret and len(values) > 1:
        app_secret = values[1]
    return app_id, app_secret


# ── 公开 API ───────────────────────────────────────────────────────────


def resolve_credentials(
    profile: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    home: str | None = None,
) -> FeishuCredentials:
    """解析飞书凭据（见模块头「解析顺序」）· Resolve Feishu credentials.

    Raises:
        CredentialError: 四级来源都没有值（文案说清缺什么 + 填哪里）。
    """
    env = os.environ if environ is None else environ
    base = os.path.expanduser(home or get_shepherd_home())
    app_id_env, app_secret_env = feishu_env_names(profile, home=base)

    app_id = str(env.get(app_id_env) or "").strip()
    app_secret = str(env.get(app_secret_env) or "").strip()
    if app_id and app_secret:
        return FeishuCredentials(app_id, app_secret, f"env:{app_id_env}")

    for path in credential_file_candidates(profile, home=base):
        file_id, file_secret = _read_credential_file(path)
        if file_id and file_secret:
            return FeishuCredentials(file_id, file_secret, f"json:{path}")

    raise CredentialError(_missing_message(profile, base, app_id_env, app_secret_env))


def _missing_message(
    profile: str | None, home: str, app_id_env: str, app_secret_env: str
) -> str:
    """「缺凭据」的人话 —— 照做就能修好（不打印任何值）."""
    if profile:
        candidates = f"{PROFILE_CREDS_TEMPLATE.format(profile=profile)} / {GLOBAL_CREDS_NAME}"
        env_file = os.path.join(home, "profiles", profile, "profile.env")
        fix = (
            f"在 {env_file} 填写 {app_id_env} / {app_secret_env} 两值，"
            f"或用它俩生成上述 JSON（chmod 600）。"
        )
    else:
        candidates = GLOBAL_CREDS_NAME
        env_file = "profile.env"
        fix = (
            f"在 {env_file} 填写 {app_id_env} / {app_secret_env} 两值，"
            f"或用它俩生成 {candidates}（chmod 600）。"
        )
    return (
        f"未找到飞书凭据：环境变量 {app_id_env}/{app_secret_env} 为空，"
        f"且 {home} 下无 {candidates}。补法：{fix}"
    )


def owner_env_files(profile: str, *, home: str | None = None) -> list[str]:
    """该 profile 的 systemd ``EnvironmentFile=`` 顺序（shared.env → profile.env）。"""
    base = os.path.expanduser(home or get_shepherd_home())
    pid = (profile or "").strip()
    if not pid:
        return []
    return [
        os.path.join(base, "shared.env"),
        os.path.join(base, "profiles", pid, "profile.env"),
    ]


def resolve_owner_credentials(
    profile: str, *, home: str | None = None
) -> FeishuCredentials:
    """解析**归属 profile** 自己的飞书凭据（不读调用进程的环境）.

    多 profile 同机（多网关）时进程环境里只有**本进程**那一份凭据 —— 用
    ``resolve_credentials()`` 的默认 ``environ``（进程环境）会把「执行进程的 bot」
    当成归属的凭据（#302 wrong-bot ⇒ 400）。归属化投递必须从**归属 profile 的 env
    文件**（systemd 的加载顺序：``shared.env`` → ``profile.env``）读，再走同一套
    四级解析（声明键名 → per-profile JSON → 全局 JSON）。

    Raises:
        CredentialError: profile 为空 / 四级来源都没有值。
    """
    owner = (profile or "").strip()
    if not owner:
        raise CredentialError(
            "归属 profile 为空 · owner profile is required to resolve credentials"
        )
    base = os.path.expanduser(home or get_shepherd_home())
    env: dict[str, str] = {}
    for path in owner_env_files(owner, home=base):
        env.update(read_env_file(path))
    env = {k: v for k, v in env.items() if v}
    creds = resolve_credentials(owner, environ=env, home=base)
    base_url = ""
    if env.get("FEISHU_BASE_URL"):
        from .feishu import resolve_feishu_base

        base_url = resolve_feishu_base(env)
    return FeishuCredentials(creds.app_id, creds.app_secret, creds.source, base_url)


def resolve_feishu_credentials(
    profile: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    home: str | None = None,
) -> tuple[str, str]:
    """``(app_id, app_secret)`` —— 供运行期 / 脚本调用的便捷形态。"""
    creds = resolve_credentials(profile, environ=environ, home=home)
    return creds.app_id, creds.app_secret


def describe_credentials_source(
    profile: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    home: str | None = None,
) -> str:
    """来源描述（**不抛异常**）· ``env:<KEY>`` / ``json:<path>`` / ``none``.

    doctor 用它把「网关真正读的是哪一种形态」如实报出来 —— 只看 ``profile.env``
    里有没有那个键会给出**假绿**（网关根本不读 profile.env 的那一行，它读的是
    systemd 注进来的环境变量或 JSON 文件）。
    """
    try:
        return resolve_credentials(profile, environ=environ, home=home).source
    except CredentialError:
        return "none"


# ── 命令行 · CLI（doctor 用：需按 env 文件判，而不是按 doctor 自己的进程环境）───


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shepherd.feishu_credentials",
        description="飞书凭据来源诊断（只读；绝不打印凭据值）",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="describe",
        choices=("describe",),
        help="describe = 打印来源（env:<KEY> / json:<path> / none）",
    )
    parser.add_argument("--profile", default=None, help="Profile ID（决定 env 键名与 per-profile JSON）")
    parser.add_argument("--shepherd-home", default=None, help="运行时数据目录（默认 $SHEPHERD_HOME）")
    parser.add_argument(
        "--env-file",
        action="append",
        default=[],
        help="按 systemd 顺序加载的 env 文件（可重复：shared.env 在前、profile.env 在后）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # 给了 ``--env-file``（doctor 就是这么调的）⇒ **只**看 systemd 真加载的那几份文件：
    # 诊断者自己的 shell 里恰好导出了同名变量，不代表 unit 起来的进程也有（假绿来源）；
    # 没给 ⇒ 手跑，按进程环境看（此时它就是「运行期看到的」）。
    environ = (
        env_from_files(tuple(args.env_file), base={})
        if args.env_file
        else env_from_files(())
    )
    source = describe_credentials_source(
        args.profile, environ=environ, home=args.shepherd_home
    )
    print(source)
    # 退出码：0 = 有凭据（env / json），1 = 完全没有 —— 供调用方直接判
    return 0 if source != "none" else 1


if __name__ == "__main__":
    sys.exit(main())
