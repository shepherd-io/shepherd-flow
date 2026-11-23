"""共享飞书桥接 · Single source of truth for Flute→Feishu bridge.

Used by: flute_adapter (gateway), send_message tool.
v3.2: 统一模块 — 所有 Flute→Feishu 桥接的唯一实现。

Format: post+md tag (飞书网关不会降级 Markdown 表格到这里，因为桥接走的是飞书 REST API 而非网关
消息通道。post 消息类型 + md tag 是飞书原生支持的富文本格式。)

Design: docs/contracts/a2a-contract.md
"""

from __future__ import annotations

import json
import os
import subprocess
import time

import yaml

from .paths import get_profile_dir
from .security.roles import current_profile_id, env_profile_id


# ─── 配置读取 ────────────────────────────────────────────

def _read_profile_home_channel(profile_dir: str) -> str:
    """从 profile.yaml 读取 deployment.home_channel.feishu_chat_id。

    这是 Shepherd 飞书 home channel 的权威来源（/homechannel 命令写入，
    系统通知 / learning / send_message 均读同一位置）。
    """
    try:
        yaml_path = os.path.join(profile_dir, "profile.yaml")
        with open(yaml_path) as f:
            cfg = yaml.safe_load(f) or {}
        return (
            cfg.get("deployment", {})
            .get("home_channel", {})
            .get("feishu_chat_id", "")
        )
    except Exception:
        return ""


def profile_home_channel(profile_id: str = "") -> str:
    """指定 profile 的飞书 home channel（未配 / 取不到 ⇒ 空串）· Profile home channel.

    单一真源 = ``profile.yaml`` 的 ``deployment.home_channel.feishu_chat_id``
    —— 与 ``/homechannel`` 命令、系统通知、learning 任务、``send_message``
    读的是**同一处**（:func:`_read_profile_home_channel`）。

    与 :func:`_get_bridge_config` 的差别：这里**只看该 profile 的配置**，
    不读 ``FEISHU_HOME_CHANNEL`` env。理由：调用方（如审批卡回落）要的是
    「**这个** profile 的人类在哪儿」，环境变量在多实例/多进程场景下可能指向
    别的实例 —— 回落目标猜错等于把人叫到隔壁屋。

    Args:
        profile_id: profile 名；留空 ⇒ 取 ``SHEPHERD_PROFILE``（单一读取点：
            ``security/roles.env_profile_id`` —— **未声明 ⇒ 空串，不猜 profile**，
            理由同上）。

    🔴 **未声明 profile 时不猜 profile，但认「显式配好的落地渠道」**（Flute-10 · F1）：
        进程**没有**声明 ``SHEPHERD_PROFILE``（工具执行 / 分身 / 非会话回合的常见形态），
        却又**显式**配了 ``FEISHU_HOME_CHANNEL`` ⇒ 用后者。
        这是**明确意图**而非猜测：环境变量本身就是「本项目的人类在哪个会话」的
        显式声明（``_get_bridge_config`` 亦以其为兼容优先级），只是**多实例共用同一
        环境**时不如 profile.yaml 精确；没有声明 profile 时，它是唯一的落地依据。
        审批**本质是给人类的** ⇒ 无会话上下文时宁可送到这个显式渠道，也不让它无声消失
        （送到之后仍有 ``[approval]`` 告警 + ``[card] approval`` 留痕可追溯）。
        profile 一旦声明 ⇒ 仍**只认**该 profile 的 profile.yaml（env 不参与，避免误投）。

    本函数**绝不抛**：调用方多用它做兜底，兜底自己不能再炸主链路。
    """
    pid = (profile_id or env_profile_id()).strip()
    if not pid:
        return (os.environ.get("FEISHU_HOME_CHANNEL", "") or "").strip()
    try:
        return (_read_profile_home_channel(get_profile_dir(pid)) or "").strip()
    except Exception:  # noqa: BLE001 - 取不到就返回空串（由调用方告警）
        return ""


def _get_bridge_config() -> tuple[bool, str, str]:
    """返回 (enabled, chat_id, profile_dir)。

    单一来源原则 (2026-09-10)：飞书 home channel 只有一份权威配置 —
    profile.yaml 的 deployment.home_channel.feishu_chat_id（/homechannel 设置）。
    系统通知与牧笛桥接共用同一目标，杜绝多份 home channel 配置的误解。

    - chat_id 优先取 FEISHU_HOME_CHANNEL env（兼容历史配置），
      未设置时回退读 profile.yaml 的权威 home channel。
    - profile_dir 必须展开为完整路径（HERMES_HOME/HOME 用于 lark-cli
      bot 身份隔离；相对路径会导致桥接误用默认 bot）。
    """
    # profile id 走读取单点（``security/roles``，Flute-10 · F5）：这里要的是
    # **目录**，必须有实例名 ⇒ 用运行身份（未显式声明 ⇒ 框架默认回落）。
    profile_id = current_profile_id()
    profile_dir = get_profile_dir(profile_id)

    chat_id = os.environ.get("FEISHU_HOME_CHANNEL", "")
    if not chat_id:
        chat_id = _read_profile_home_channel(profile_dir)

    bridge_enabled = os.environ.get("FLUTE_BRIDGE_FEISHU", "").lower() == "true"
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

        # 牧笛自身已经是 IM：对话内容默认**不再镜像**到宿主飞书（``off``）。
        # 想恢复旧行为：``FLUTE_BRIDGE_MODE=verbose|compact|result-only``。
        # 协议告警不是对话内容，``off`` 也照常送达（否则会连带静音运维告警）。
        bridge_mode = os.environ.get("FLUTE_BRIDGE_MODE", "off").lower()
        if bridge_mode not in ("off", "verbose", "compact", "result-only"):
            bridge_mode = "off"
        if bridge_mode == "off" and msg_type != "neg_alert":
            return

        type_labels = {
            "task":     "🎵 牧笛任务消息",
            "request":  "🎵 牧笛需求消息",
            "feedback": "🎵 牧笛反馈消息",
            "reply":    "🎵 牧笛回复消息",
            "done":     "🎵 牧笛完成消息",
            "deliver":  "🎵 牧笛交付消息",
            "query":    "🎵 牧笛咨询消息",
            "answer":   "🎵 牧笛回答消息",
            "chat":     "🎵 牧笛闲聊消息",
            # v4.4: 协议协商告警（非消息类型，仅桥接展示用）· negotiation alert
            "neg_alert": "⚠️ 牧笛协议告警",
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
