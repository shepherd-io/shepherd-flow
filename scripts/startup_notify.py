#!/usr/bin/env python3
"""Shepherd 网关启动通知 — 发送自定义格式的重启消息到 home channel"""
import sys, os, json, time, requests
from datetime import datetime, timezone, timedelta

PROFILE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("SHEPHERD_PROFILE", "muyangren")

# 平台中文名映射 · Platform display names (generic platform ids → zh)
# feishu/flute/cli 是通用平台标识，非团队内部信息，可保留在开源脚本。
PLATFORM_NAMES = {
    "feishu": "飞书",
    "lark": "Lark",
    "flute": "牧笛",
    "cli": "命令行",
}

# 从 per-profile creds 文件读取凭据
SHEPHERD_HOME = os.path.expanduser("~/.shepherd")
creds_file = os.path.join(SHEPHERD_HOME, f"feishu-creds-{PROFILE}.json")
if not os.path.exists(creds_file):
    creds_file = os.path.join(SHEPHERD_HOME, "feishu-creds.json")

app_id = ""
app_secret = ""
home_channel = ""
profile_name = PROFILE
profile_icon = ""
platforms: list[str] = []
flute_healthy = False

if os.path.exists(creds_file):
    with open(creds_file) as f:
        creds = json.load(f)
    app_id = creds.get("app_id", "")
    app_secret = creds.get("app_secret", "")

# Fallback to env vars
if not app_id:
    app_id = os.environ.get("FEISHU_APP_ID", "")
if not app_secret:
    app_secret = os.environ.get("FEISHU_APP_SECRET", "")

# Profile 显示名 / icon / home channel / 平台列表 从 profile.yaml 读取（不硬编码，单一事实源）
# Display name / icon / home channel / platforms come from profile.yaml — no hardcoded team names.
import yaml
profile_yaml = os.path.expanduser(f"~/.shepherd/profiles/{PROFILE}/profile.yaml")
if os.path.exists(profile_yaml):
    try:
        with open(profile_yaml) as f:
            cfg = yaml.safe_load(f)
        home_channel = cfg.get("deployment", {}).get("home_channel", {}).get("feishu_chat_id", "")
        _p = cfg.get("profile", {}) or {}
        profile_name = _p.get("name", PROFILE) or PROFILE
        profile_icon = _p.get("icon", "") or ""
        _dep = cfg.get("deployment", {}) or {}
        platforms = [str(p) for p in (_dep.get("platforms") or [])]
        # flute 健康检查：endpoint 可达
        _flute = _dep.get("flute", {}) or {}
        if _flute.get("endpoint"):
            try:
                _r = requests.get(f"{_flute['endpoint']}/api/v1/channels", timeout=3)
                flute_healthy = _r.status_code == 200
            except Exception:
                flute_healthy = False
    except Exception:
        pass

if not app_id or not app_secret:
    print(f"[{PROFILE}] Missing Feishu credentials, skipping startup notify")
    sys.exit(0)
if not home_channel:
    print(f"[{PROFILE}] No home channel configured, skipping startup notify")
    sys.exit(0)

time.sleep(6)  # 等待 WebSocket 连接

# 获取 token
try:
    resp = requests.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=10
    )
    token = resp.json().get("tenant_access_token")
    if not token:
        print(f"[{PROFILE}] Failed to get token: {resp.text}")
        sys.exit(1)
except Exception as e:
    print(f"[{PROFILE}] Token request failed: {e}")
    sys.exit(1)

cst = timezone(timedelta(hours=8))
now = datetime.now(cst)

# 智能体 icon 优先（配了就用它自己的图标，不再叠加固定图标）；未配则回落默认羊图标
# Agent icon first (used as-is when set); falls back to the default sheep icon when unset.
if profile_icon:
    head = f"{profile_icon} {profile_name}网关已重启完成"
else:
    head = f"🐑 {profile_name}网关已重启完成"

# 多平台连接状态 · Platforms merged into a single status line
# 例 · e.g. "- 平台：飞书正常、牧笛正常"
lines = [head, f"- 档案：{PROFILE}"]
platform_status = []
for plat in platforms:
    display = PLATFORM_NAMES.get(plat, plat)
    if plat == "feishu":
        platform_status.append(f"{display}正常")
    elif plat == "flute":
        platform_status.append(f"{display}{'正常' if flute_healthy else '未连接'}")
    else:
        platform_status.append(f"{display}已配置")
if platform_status:
    lines.append("- 平台：" + "、".join(platform_status))
lines.append(f"- 时间：{now.strftime('%Y-%m-%d %H:%M:%S')}")

message = "\n".join(lines)

payload = {
    "receive_id": home_channel,
    "msg_type": "text",
    "content": json.dumps({"text": message}),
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
        print(f"[{PROFILE}] ✅ 启动通知已发送到 {home_channel}")
    else:
        print(f"[{PROFILE}] ❌ 发送失败: {result}")
except Exception as e:
    print(f"[{PROFILE}] ❌ 发送异常: {e}")
