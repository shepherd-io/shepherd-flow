"""网页通道启动器 · Web channel runner.

用法：
    python -m shepherd.plugins.platforms.web.runner --port 8800
    python -m shepherd.plugins.platforms.web.runner --port 8800 --echo

``--echo`` 用回声 agent 跑通链路（不调模型），用于验证接口；
不加 ``--echo`` 时用内核默认 agent（需要有效的 profile 配置与模型凭据）。
"""

from __future__ import annotations

import argparse
import os
from typing import Any

from aiohttp import web

from shepherd.config_loader import load_profile_config, load_profile_config_with_origin
from shepherd.vertical import load as load_vertical
from shepherd.context.builder import ContextBuilder
from shepherd.context.injection_config import resolve_injection_limits
from shepherd.context.window import (
    compression_policy,
    declared_config_paths,
    resolve_context_window,
)
from shepherd.gateway.core import create_gateway
from shepherd.memory_backend import ImprintBackend
from shepherd.paths import (
    get_builtin_skills_dir,
    get_memory_db_path,
    get_profile_dir,
    get_runtime_db_path,
    get_skills_dir,
    get_user_skills_dir,
)

from .adapter import WebAdapter, WebBus
from .server import create_app

PROFILE = os.environ.get("SHEPHERD_PROFILE", "default")


async def _echo_agent(user_message: str, config: dict, **kwargs: Any) -> str:
    """回声 agent：证明「HTTP → 网关 → 适配器 → SSE」这条链路，不调模型。"""
    return f"（回声）收到：{user_message}"


def build_gateway(adapter: WebAdapter, *, echo: bool = False, vertical=None):
    """按内核既有出口构建 GatewayCore（与飞书通道同一套装配）。

    ``--echo`` 时只验链路；否则必须给 **ContextBuilder** —— 缺了它会退到
    兜底上下文，agent loop 拿不到消息结构，直接报错。
    """
    common = dict(
        mode="standalone",
        bound_profile=PROFILE,
        db_path=get_memory_db_path(),
        runtime_db_path=get_runtime_db_path(),
        config_loader=load_profile_config,
    )

    if echo:
        return create_gateway(adapter, agent_fn=_echo_agent, **common)

    # 带 origin 载入：压缩策略要判「enabled:false 与调参键并存」的意图冲突
    config, origins = load_profile_config_with_origin(PROFILE)
    # 窗口与压缩策略的唯一算子：context/window.py（显式 → 名单 → 族表 → 兜底+告警）
    window = resolve_context_window(config)
    compression = compression_policy(
        config, window=window, declared_paths=declared_config_paths(origins)
    )
    backend = ImprintBackend(db_path=get_memory_db_path())
    # ── 共享记忆写入层接线 · Wire write_signal to the real backend (#15 item 1) ──
    # 与飞书网关同一处装配（``gateway/run_feishu.py`` 启动段）：网页通道是
    # **单 profile 一进程**，但进程内用 create_task 并发跑轮次 —— 后端与 profile
    # 在进程生命周期内恒定，所以模块级绑定在这里成立（多 profile 同进程会失效）。
    # ``require_bound()`` 让「谁删了绑定」在启动时就炸，而不是第一次调用工具才报错。
    from shepherd.tools.write_signal import (
        require_bound as write_signal_require_bound,
        set_backend as write_signal_set_backend,
    )

    write_signal_set_backend(backend, PROFILE)
    write_signal_require_bound("web/runner")

    builder = ContextBuilder(
        backend=backend,
        db_path=get_memory_db_path(),
        skills_dir=get_skills_dir(),
        builtin_dirs=[
            os.path.join(get_profile_dir(PROFILE), "skills"),  # L3 profile
            get_user_skills_dir(),                            # L2 shared
            get_builtin_skills_dir(),                         # L1 builtin
        ]
        + ([str(vertical.resolve(vertical.skills_dir))] if vertical and vertical.skills_dir else []),
        compression=compression,
        injection_limits=resolve_injection_limits(config),
    )
    return create_gateway(adapter, context_builder=builder, **common)


def run(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="牧羊人 · 网页通道")
    parser.add_argument("--host", default="127.0.0.1", help="绑定地址（默认仅本机）")
    parser.add_argument("--port", type=int, default=8800, help="端口（默认 8800）")
    parser.add_argument("--echo", action="store_true", help="回声模式：不调模型，只验链路")
    parser.add_argument("--no-auth", action="store_true", help="关闭登录（只用于本机开发）")
    parser.add_argument(
        "--ui-dir",
        default=None,
        help="外部「脸」目录（含 index.html 与 shell.json）；不传则用包内自带的",
    )
    args = parser.parse_args(argv)

    vertical = load_vertical()
    adapter = WebAdapter(WebBus())
    gateway = build_gateway(adapter, echo=args.echo, vertical=vertical)
    app = create_app(
        adapter,
        gateway,
        auth=False if args.no_auth else None,
        vertical=vertical,
        ui_dir=args.ui_dir,
    )

    scheme = "http"
    mode = "无登录（仅本机）" if args.no_auth else "口令登录"
    vert_note = f"，垂类={vertical.display_name}" if vertical else "，无垂类"
    ui = app["ui_meta"]
    ui_note = f"脸={ui.get('source')}"
    if ui.get("reason"):
        ui_note += f"（{ui['reason']}）"
    print(
        f"牧羊人 · 网页通道 → {scheme}://{args.host}:{args.port}  "
        f"(echo={args.echo}, {mode}{vert_note}，{ui_note})",
        flush=True,
    )
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    run()
