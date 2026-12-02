#!/usr/bin/env python3
"""Shepherd 网关启动播报（**兜底**）· Startup notice fallback.

主路径已经改成「**网关自己在就绪后发**」（`src/shepherd/readiness.py` 与
`src/shepherd/gateway/run_feishu.py` 的启动播报段）。本脚本随之降级为**兜底**：
它不再猜平台状态，也不再抢在网关前面发。

    轮询就绪标记（`profiles/<id>/gateway.ready.json`，最长
    `SHEPHERD_STARTUP_NOTIFY_TIMEOUT` 秒，缺省 120）
      · 就绪 ⇒ **不发**（主路径已发；避免双发）
      · 超时 ⇒ 发**告警版**（含最后阶段的真实平台状态），绝不发「成功」

一键回旧行为（盲等 6 秒 + 脚本直发 + 平台状态写死）：
`SHEPHERD_STARTUP_NOTIFY_LEGACY=1`。

⚠️ 退出码**恒为 0**：本脚本是 systemd 的 `ExecStartPost`，非零会让 unit 判失败
并触发重启风暴 —— 播报失败绝不能连带把网关拖垮。
"""

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

# 仓库根 = 本脚本的上一级；把 src/ 放进 sys.path。
#
# 🔴 解释器由 unit 的 `ExecStartPost` 决定（生成器默认 = 仓库 venv；`--notify-python`
#    可覆盖）—— 本脚本**不要**假设自己是系统 python。2026-12-03 的事故就是旧 unit 里
#    写着 `/usr/bin/python3`，而当时 `shepherd.locales` 的 import 链会把 httpx 拉进来
#    ⇒ 导入期 ModuleNotFoundError ⇒ `ExecStartPost` 非零退出 ⇒ Type=simple 的整个单元
#    failed、主进程被杀（本文件末尾「退出码恒为 0」的纪律**管不到导入期**）。
#    现在链条上的包是惰性再导出（`shepherd.context` / `shepherd.providers`，见
#    `tests/test_import_laziness.py`），并在 doctor 的 `D5b 播报解释器` 上钉住
#    「已装 unit 的 ExecStartPost 必须指向 venv 解释器」。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(_ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(_ROOT, "src"))

import requests  # noqa: E402
import yaml  # noqa: E402

from shepherd.feishu_credentials import (  # noqa: E402
    CredentialError,
    resolve_feishu_credentials,
)
from shepherd.locales import LocaleManager  # noqa: E402
from shepherd.paths import get_profile_config_path, get_shepherd_home  # noqa: E402
from shepherd.readiness import (  # noqa: E402
    DEFAULT_TIMEOUT_SECONDS,
    is_fresh_marker,
    poll_ready,
    read_marker,
    ready_marker_path,
    render_timeout,
)

PROFILE = (
    sys.argv[1] if len(sys.argv) > 1 else os.environ.get("SHEPHERD_PROFILE", "muyangren")
)

# 平台中文名映射（**仅旧行为回滚路径用**）· Platform display names, legacy path only.
# feishu/flute/cli 是通用平台标识，非团队内部信息，可保留在开源脚本。
PLATFORM_NAMES = {
    "feishu": "飞书",
    "lark": "Lark",
    "flute": "牧笛",
    "cli": "命令行",
}

SHEPHERD_HOME = get_shepherd_home()


# ── 配置与凭据 · Config & credentials ─────────────────────────────────


def _load_credentials() -> tuple[str, str]:
    """(app_id, app_secret) —— 走**运行期同一个** resolver（env → per-profile JSON → 全局 JSON）。

    此前是「JSON → env 兜底」，与网关（只认 JSON）**不同源** —— 两份口径各自漂移，
    才会出现「安装器只写 env 骨架、网关只读 JSON」。现在三处调用方（网关 / 本脚本 /
    审计脚本）共用 ``shepherd.feishu_credentials``，解析顺序只有一处定义。

    ⚠️ 本脚本是 ``ExecStartPost``，退出码恒为 0：解析失败只打印一行**可照做**的人话
    并返回空串（发送侧自然跳过播报），绝不向上抛。
    """
    try:
        return resolve_feishu_credentials(PROFILE, home=SHEPHERD_HOME)
    except CredentialError as exc:
        print(f"[{PROFILE}] ⚠️ {exc}", flush=True)
        return "", ""


def _load_profile() -> tuple[str, str, str, list[str]]:
    """(home_channel, 显示名, 图标, 声明的平台) · Read from profile.yaml.

    显示名 / 图标 / 平台列表一律从 profile.yaml 取（单一真源），不硬编码。
    """
    home_channel = profile_name = profile_icon = ""
    platforms: list[str] = []
    try:
        with open(get_profile_config_path(PROFILE)) as fh:
            cfg = yaml.safe_load(fh) or {}
        deployment = cfg.get("deployment", {}) or {}
        home_channel = (deployment.get("home_channel", {}) or {}).get(
            "feishu_chat_id", ""
        )
        profile = cfg.get("profile", {}) or {}
        profile_name = profile.get("name", "") or ""
        profile_icon = profile.get("icon", "") or ""
        platforms = [str(p) for p in (deployment.get("platforms") or [])]
    except Exception:
        pass
    return home_channel, profile_name, profile_icon, platforms


def _timeout_seconds() -> float:
    """兜底等待上限（秒）· How long to wait for the ready marker."""
    try:
        value = float(os.environ.get("SHEPHERD_STARTUP_NOTIFY_TIMEOUT", ""))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


def _legacy_enabled() -> bool:
    """一键回旧行为的开关 · One-key rollback to the pre-change behaviour."""
    return os.environ.get("SHEPHERD_STARTUP_NOTIFY_LEGACY", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _locale() -> LocaleManager:
    """播报语言 · Notice language（与网关 reporter 同源：SHEPHERD_LANGUAGE → zh）."""
    return LocaleManager(os.environ.get("SHEPHERD_LANGUAGE") or "zh")


# ── 发送 · Send ───────────────────────────────────────────────────────


def _send_text(text: str, *, app_id: str, app_secret: str, home_channel: str) -> bool:
    """给 home channel 发一条文本 · Send one text message to the home channel.

    ⚠️ 这里是**进程外**的兜底腿，只发告警/回滚文案 —— 正常路径的「已就绪」播报
    由网关经**投递层**发出（那里才有出站身份、系统消息登记与审计）。
    任何一步失败都只返回 ``False``，绝不向上抛。
    """
    if not (app_id and app_secret and home_channel):
        print(
            f"[{PROFILE}] 缺凭据或 home channel ⇒ 跳过播报（creds={bool(app_id)}, "
            f"home={bool(home_channel)}）",
            flush=True,
        )
        return False
    try:
        resp = requests.post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret},
            timeout=10,
        )
        token = resp.json().get("tenant_access_token")
        if not token:
            print(f"[{PROFILE}] 取 tenant_access_token 失败: {resp.text}", flush=True)
            return False
    except Exception as exc:
        print(f"[{PROFILE}] 取 tenant_access_token 异常: {exc}", flush=True)
        return False

    payload = {
        "receive_id": home_channel,
        "msg_type": "text",
        "content": json.dumps({"text": text}),
    }
    try:
        resp = requests.post(
            "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=payload,
            timeout=10,
        )
        result = resp.json()
        if result.get("code") == 0:
            print(f"[{PROFILE}] ✅ 播报已发送到 {home_channel}", flush=True)
            return True
        print(f"[{PROFILE}] ❌ 播报发送失败: {result}", flush=True)
    except Exception as exc:
        print(f"[{PROFILE}] ❌ 播报发送异常: {exc}", flush=True)
    return False


# ── 主路径：等就绪标记，超时才告警 · Wait for the marker; alarm on timeout ──


def _main_pid() -> int | None:
    """systemd 给的 ``$MAINPID`` —— 只在 unit 控制的进程里才有（未设 ⇒ ``None``）.

    实测 systemd 255：``ExecStartPost`` 里 ``$MAINPID`` **可用**（与其他控制进程一致）。
    手工跑本脚本时该变量不存在 ⇒ ``None`` ⇒ 保持既有行为（照常等标记）。
    """
    raw = (os.environ.get("MAINPID") or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _pid_alive(pid: int) -> bool:
    """进程是否还在（``kill(pid, 0)``；EPERM 说明存在但不是我的 ⇒ 仍算活着）."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _main_pid_gone() -> int | None:
    """主进程已退出 ⇒ 返回它的 pid；仍在 / 不知道 ⇒ ``None``。

    为什么要这一条：网关因**配置类错误**（缺凭据 / 技能重名）以 2 退出时，本脚本是
    ``ExecStartPost``，unit 还停在 ``activating (start-post)``，傻等满 120 s 才收工 ——
    期间 unit 既没失败也没起来，重启计数却不动。主进程都没了，「等就绪」没有任何意义。
    """
    pid = _main_pid()
    if pid is None:
        return None
    return None if _pid_alive(pid) else pid


def _timeout_state(profile: str, platforms: list[str]) -> dict:
    """超时时的「最后阶段」状态 · Last-known state for the alarm.

    优先用就绪标记里的**真实进展**（网关写下的平台状态）；没有可用标记（进程
    还没走到那一步、或标记是上一次运行的残留）⇒ 回落 profile.yaml 里声明的
    平台集合、状态一律「未就绪」—— 这是**保守**的说法，不编造进展。
    """
    state = read_marker(ready_marker_path(profile))
    if not is_fresh_marker(state):
        state = None
    if isinstance(state, dict):
        if not state.get("expected"):
            state = dict(state)
            state["expected"] = list(platforms)
        return state
    return {
        "profile": profile,
        "pid": 0,
        "expected": list(platforms),
        "platforms": {p: "pending" for p in platforms},
    }


def _run_fallback(*, app_id: str, app_secret: str, home_channel: str, name: str,
                  icon: str, platforms: list[str]) -> int:
    timeout = _timeout_seconds()
    marker = ready_marker_path(PROFILE)
    gone = _main_pid_gone()
    if gone is not None:
        # 主进程已退出（配置类错误 / 启动即崩）⇒ 不等标记，立即收工（退出码仍恒 0）
        print(
            f"[{PROFILE}] 主进程 {gone} 已退出 ⇒ 不等就绪标记（从阶段: {marker}）",
            flush=True,
        )
        return 0
    print(
        f"[{PROFILE}] 兜底：等待就绪标记（最长 {timeout:.0f}s）— {marker}",
        flush=True,
    )
    state = poll_ready(
        marker,
        timeout=timeout,
        interval=1.0,
        accept=lambda s: s.get("profile") == PROFILE and is_fresh_marker(s),
    )
    if state is not None:
        # 就绪 ⇒ **不发**：主路径（网关经投递层）已经发过，脚本再发就是双发。
        print(
            f"[{PROFILE}] 网关已就绪（用时 {state.get('ready_seconds')}s）"
            f"⇒ 主路径已发，兜底不发",
            flush=True,
        )
        return 0

    state = _timeout_state(PROFILE, platforms)
    text = render_timeout(state, _locale(), name=name, icon=icon, limit=timeout)
    print(f"[{PROFILE}] ⚠️ {timeout:.0f}s 未就绪 ⇒ 发超时告警", flush=True)
    _send_text(text, app_id=app_id, app_secret=app_secret, home_channel=home_channel)
    return 0


# ── 旧行为（一键回滚）· Legacy path ───────────────────────────────────


def _run_legacy(*, app_id: str, app_secret: str, home_channel: str, name: str,
                icon: str, platforms: list[str]) -> int:
    """改造前的行为，逐字保留在开关后面 · Pre-change behaviour, behind the switch.

    ⚠️ 仅用于线上异常时一键回退：盲等 6 秒后由脚本自己直发，平台状态由脚本自己
    猜（飞书一律写「正常」、牧笛探总线可达性）。正常路径**不再**走这里。
    """
    print(f"[{PROFILE}] ⚠️ 回滚开关已打开（SHEPHERD_STARTUP_NOTIFY_LEGACY）", flush=True)
    time.sleep(6)  # 等待 WebSocket 连接（旧行为的盲等，保留原样）

    flute_healthy = False
    try:
        cfg_path = get_profile_config_path(PROFILE)
        with open(cfg_path) as fh:
            cfg = yaml.safe_load(fh) or {}
        endpoint = ((cfg.get("deployment", {}) or {}).get("flute", {}) or {}).get(
            "endpoint"
        )
        if endpoint:
            resp = requests.get(f"{endpoint}/api/v1/channels", timeout=3)
            flute_healthy = resp.status_code == 200
    except Exception:
        flute_healthy = False

    head = f"{icon} {name}网关已重启完成" if icon else f"🐑 {name}网关已重启完成"
    lines = [head, f"- 档案：{PROFILE}"]
    status_line = []
    for plat in platforms:
        display = PLATFORM_NAMES.get(plat, plat)
        if plat == "feishu":
            status_line.append(f"{display}正常")
        elif plat == "flute":
            status_line.append(f"{display}{'正常' if flute_healthy else '未连接'}")
        else:
            status_line.append(f"{display}已配置")
    if status_line:
        lines.append("- 平台：" + "、".join(status_line))
    cst = timezone(timedelta(hours=8))
    lines.append(f"- 时间：{datetime.now(cst).strftime('%Y-%m-%d %H:%M:%S')}")

    _send_text(
        "\n".join(lines),
        app_id=app_id,
        app_secret=app_secret,
        home_channel=home_channel,
    )
    return 0


def main() -> int:
    """入口：恒返回 0（`ExecStartPost` 非零会触发 unit 重启风暴）."""
    try:
        app_id, app_secret = _load_credentials()
        home_channel, name, icon, platforms = _load_profile()
        name = name or PROFILE
        if _legacy_enabled():
            return _run_legacy(
                app_id=app_id,
                app_secret=app_secret,
                home_channel=home_channel,
                name=name,
                icon=icon,
                platforms=platforms,
            )
        return _run_fallback(
            app_id=app_id,
            app_secret=app_secret,
            home_channel=home_channel,
            name=name,
            icon=icon,
            platforms=platforms,
        )
    except Exception as exc:  # noqa: BLE001 - 兜底自己绝不能把网关拖下水
        print(f"[{PROFILE}] 兜底播报异常（已吞掉）: {type(exc).__name__}: {exc}", flush=True)
        return 0


if __name__ == "__main__":
    sys.exit(main())
