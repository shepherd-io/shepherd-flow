"""共享飞书桥接 · Single source of truth for Flute→Feishu bridge.

Used by: flute_adapter (gateway), send_message tool.
v3.2: 统一模块 — 所有 Flute→Feishu 桥接的唯一实现。

Format: post+md tag (飞书网关不会降级 Markdown 表格到这里，因为桥接走的是飞书 REST API 而非网关
消息通道。post 消息类型 + md tag 是飞书原生支持的富文本格式。)
"""

from __future__ import annotations

import json
import os
import subprocess
import time

from .paths import get_profile_dir


# ─── 配置读取 ────────────────────────────────────────────

def _read_env(key: str, profile_dir: str) -> str:
    """从 profile 的 .env 读取配置，回退到 os.environ。"""
    env_file = os.path.join(profile_dir, ".env")
    try:
        with open(env_file) as f:
            for line in f:
                line = line.strip()
                if line.startswith(f"{key}="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return os.environ.get(key, "")


def _get_bridge_config() -> tuple[bool, str, str]:
    """返回 (enabled, chat_id, hermes_home)。

    每次调用重新读取 — 配置文件变更即时生效，无需重启。
    """
    profile_dir = os.environ.get(
        "SHEPHERD_PROFILE_DIR",
        os.environ.get(
            "SHEPHERD_PROFILE",
            get_profile_dir("muyangren"),
        ),
    )
    chat_id = _read_env("FEISHU_HOME_CHANNEL", profile_dir)
    bridge_enabled = _read_env("FLUTE_BRIDGE_FEISHU", profile_dir).lower() == "true"
    return bridge_enabled, chat_id, profile_dir


# ─── 桥接函数 ────────────────────────────────────────────

def bridge_to_feishu(
    msg_body: dict,
    target_name: str,
    msg_type: str,
    direction: str = "outbound",
) -> None:
    """Fire-and-forget 飞书桥接 (lark-cli subprocess)。

    此函数是唯一的桥接实现 — flute_adapter、send_message 都从这里引用。

    Args:
        msg_body: 消息体字典，支持以下键：
            - content:  消息正文 (str)
            - summary:  一句话摘要，用于 compact/result-only 模式
            - story_id: Story ID，compact 模式下拼入 "查看详情" 链接
        target_name: 对方 display_name 或 agent_id
        msg_type: 消息类型 — chat/task/query/done
        direction: 'inbound' (收到) 或 'outbound' (发出)
    """
    try:
        bridge_enabled, chat_id, hermes_home = _get_bridge_config()
        if not bridge_enabled or not chat_id:
            return

        bridge_mode = os.environ.get("FLUTE_BRIDGE_MODE", "verbose").lower()
        if bridge_mode not in ("verbose", "compact", "result-only"):
            bridge_mode = "compact"

        type_labels = {
            "task":     "🎵 牧笛任务消息",
            "feedback": "🎵 牧笛反馈消息",
            "reply":    "🎵 牧笛回复消息",
            "done":     "🎵 牧笛完成消息",
            "query":    "🎵 牧笛咨询消息",
            "answer":   "🎵 牧笛回答消息",
            "chat":     "🎵 牧笛闲聊消息",
        }
        title = type_labels.get(msg_type, "🎵 牧笛消息")

        summary = msg_body.get("summary", "")
        content = msg_body.get("content", "")
        story_id = msg_body.get("story_id", "")

        # v2.0: 根据 bridge_mode 决定显示内容
        if bridge_mode == "result-only":
            display = summary or _truncate(content)
        elif bridge_mode == "verbose":
            parts = [p for p in [summary, content] if p]
            display = "\n\n".join(parts) if parts else str(content)
        else:  # compact
            display = summary or _truncate(content)
            if story_id:
                display += f"\n[查看详情：{story_id}]"

        direction_label = "来自" if direction == "inbound" else "发给"
        text = (
            f"{title}\n{display}\n——\n"
            f"{time.strftime('%H:%M:%S')} {direction_label}: {target_name}"
        )

        env = os.environ.copy()
        env["HERMES_HOME"] = hermes_home
        env["HOME"] = os.path.join(hermes_home, "home")

        post_content = json.dumps({
            "zh_cn": {"content": [[{"tag": "md", "text": text}]]}
        })
        payload = json.dumps({
            "receive_id": chat_id,
            "msg_type": "post",
            "content": post_content,
        })

        subprocess.Popen(
            [
                "lark-cli", "api", "POST", "/open-apis/im/v1/messages",
                "--params", json.dumps({"receive_id_type": "chat_id"}),
                "--data", payload,
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass  # fire-and-forget: 桥接失败绝不阻塞主业务流程


def _truncate(s: str, n: int = 200) -> str:
    """安全截断，处理非字符串类型。"""
    if not isinstance(s, str):
        s = str(s)
    return s[:n]
