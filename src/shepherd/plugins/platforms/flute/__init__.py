"""牧笛平台插件 · Flute platform plugin —— **登记自己**。

范围
----
本目录是牧笛平台的**全部**：适配器（``adapter.py``）、出站通道（``transport.py``）、
清单（``plugin.yaml``）与登记（本文件）。核心只做两件事：**问注册表 / 调契约** ——
它不认识 ``"flute"`` 这个字符串，也不逐键解析本平台的配置（配置由清单
``config_schema`` 解析后经 :class:`~shepherd.plugins.registry.PlatformSpec` 注入）。

三个登记项（接口 I1 / I5）
-------------------------
1. ``factory``           —— 适配器工厂：**复用现成的** :func:`create_flute_adapter`
   （不再另起一套构造路径）；出站身份走**唯一出口**
   :func:`shepherd.identity.agent_id`（uid，或存量回落 ``shepherd:<profile>``），
   不再由网关 / 本文件各拼一份。
2. ``transport_factory`` —— 出站通道工厂（``DeliveryEngine`` 是唯一出口；
   插件只提供通道，不提供直发句柄）。
3. ``send_handler``      —— 工具面转发，暂留 ``None``（老路径仍是唯一出口）。

🔴 通道语义**逐字不变**：牧笛**不进** ``system_message_log`` 登记表、**不留**
``card_trace`` 卡片痕（牧笛无富形态 ⇒ 不算卡片 ⇒ 不刷屏）—— 这是按设计的语义
（``tests/test_quote_injection.py`` / ``tests/test_card_trace.py`` 守着），
搬迁只是换位置。
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

from shepherd.plugins import manifest as _manifest
from shepherd.plugins.registry import Capabilities, PlatformSpec, register_platform

#: 本平台的清单（单一真源：配置键 / 能力 / 工具面都从这里取）。
MANIFEST = _manifest.load_manifest("flute")

#: 环境变量名的合法形态（POSIX 标识符）· Valid POSIX env-var name.
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: 名字里必须出现的片段 · Marker the variable name must carry.
#: 挡住 ``flute_token_env: DEEPSEEK_API_KEY`` 这类「引用了别的系统的凭据」的笔误 ——
#: 它不会报错，只会让牧笛拿着模型的 key 去握手，然后一路 401。
_ENV_NAME_MARK = "FLUTE"


class FluteTokenConfigError(RuntimeError):
    """``deployment.flute`` 的令牌配置写错了 · Hard startup failure, never guessed.

    为什么是**抛错**而不是打日志后继续：令牌为空的适配器 `connect()` 会走
    `_ensure_token()` **自动登记**，未经确认的自动登记会在牧笛上注册出一个重复身份 ——
    「配错了」与「没配」必须能被区分开。
    """


def _token_error(profile: str, key: str, detail: str, fix: str) -> FluteTokenConfigError:
    """拼一条点名 profile 与键的启动期错误（报错必须能指向具体那一处）."""
    message = f"profile「{profile or '?'}」的 {key} {detail}"
    return FluteTokenConfigError(f"{message}；{fix}" if fix else message)


def _resolve_flute_token(profile: str, cfg: Mapping[str, Any]) -> str:
    """按优先级解析牧笛令牌 · Resolve the flute token（引用 → 明文 → 空）.

    优先级（顺序即判据，不许调换）：

    1. ``flute_token_env`` —— 只写**变量名**，值在 ``profiles/<id>/profile.env``
       （600），由 unit 的 ``EnvironmentFile`` 注入。名字非法 / 变量缺失或为空 ⇒
       **启动期硬失败**：静默回落等于把「配了但没生效」装扮成「看起来正常」，
       且回落路径会走到自动登记。
    2. ``flute_token`` —— 明文（**已弃用**，读兼容）。命中时打一次性 deprecation
       警告到 journal（systemd 收 stdout）。
    3. 空 —— 沿用适配器既有的运行期 ``_ensure_token()``（与接线前行为逐字一致）。

    两键同时存在 ⇒ ``_env`` 赢 + 警告；明文那份**不参与**运行时。
    """
    env_name = str(cfg.get("flute_token_env") or "").strip()
    plain = str(cfg.get("flute_token") or "")

    if env_name:
        if not _ENV_NAME.match(env_name):
            raise _token_error(
                profile,
                "deployment.flute.flute_token_env",
                f"= {env_name!r} 不是合法环境变量名（只允许字母 / 数字 / 下划线，且不以数字开头）",
                "改成例如 FLUTE_TOKEN",
            )
        if _ENV_NAME_MARK not in env_name.upper():
            raise _token_error(
                profile,
                "deployment.flute.flute_token_env",
                f"= {env_name!r} 不含 {_ENV_NAME_MARK}（该键只允许引用牧笛自己的令牌变量，"
                "防止误指向别的系统的凭据）",
                f"改成例如 {_ENV_NAME_MARK}_TOKEN",
            )
        value = os.environ.get(env_name, "").strip()
        if not value:
            raise _token_error(
                profile,
                f"deployment.flute.flute_token_env（{env_name}）",
                "指向的变量在本进程环境里不存在或为空",
                f"确认 unit 的 EnvironmentFile=…/profiles/{profile or '<id>'}/profile.env "
                f"已加载，且该文件里有 {env_name}=<令牌>（chmod 600）",
            )
        if plain:
            print(
                f"[flute] WARNING: profile「{profile}」同时声明了 flute_token（明文，已弃用）"
                f" 与 flute_token_env ⇒ 以 {env_name} 为准，明文那份不参与运行时；"
                "请从 profile.yaml 删掉 flute_token",
                flush=True,
            )
        return value

    if plain:
        print(
            f"[flute] WARNING: profile「{profile}」deployment.flute.flute_token 是**明文凭据**"
            f"（已弃用）⇒ 改成 flute_token_env: FLUTE_TOKEN，并把值搬进 "
            f"profiles/{profile or '<id>'}/profile.env（chmod 600）；本次仍按明文使用",
            flush=True,
        )
        return plain

    return ""


def adapter_factory(spec: PlatformSpec):
    """造一个牧笛适配器（核心只持有工厂，不持有构造参数）。

    配置面：``spec.config`` 是**本 profile** 的 ``deployment.flute`` 块，按清单
    ``config_schema`` 解析（未声明的键不进插件视野）；缺键取清单默认值（与网关
    老路径同键同默认值）；身份走**唯一出口** :func:`shepherd.identity.agent_id`
    —— 有 ``agent.json`` ⇒ uid；没有 ⇒ 存量回落 ``shepherd:<profile>``
    （回落定义只在 ``identity.py`` 一处，本文件不再拼身份）。
    """
    from shepherd import identity as _identity
    from .adapter import create_flute_adapter

    cfg = MANIFEST.resolve_config(spec.config)
    agent_id = _identity.agent_id(spec.profile, explicit=cfg.get("agent_id") or "")
    return create_flute_adapter(
        endpoint=cfg["endpoint"],
        channels=cfg["channels"] or [],
        agent_id=agent_id,
        flute_token=_resolve_flute_token(spec.profile, cfg),
    )


def transport_factory():
    """出站通道 —— 🔴 必须与老路径**逐字一致**（无参构造，端点仍由环境变量兜底）。"""
    from .transport import FluteTransport

    return FluteTransport()


register_platform(
    MANIFEST.name,
    adapter_factory,
    label=MANIFEST.label,
    capabilities=Capabilities.from_mapping(MANIFEST.capabilities),
    transport_factory=transport_factory,
    send_handler=None,  # 工具面转发属后续阶段：老路径仍是唯一出口
)
