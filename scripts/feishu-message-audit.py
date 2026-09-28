#!/usr/bin/env python3
# ruff: noqa: DTZ005, DTZ006, DTZ007  —— 刻意用**本地墙钟时间**：操作者按
#                                     「今天 21:38」这种口径找消息，转 UTC 只会更难用。
"""飞书消息审计探针 · Feishu message audit probe — **只读**.

用途（第一手证据，不靠肉眼推断）：

* **找消息**：按会话 + 时间窗把"发到飞书的那条消息"捞出来（正文、类型、时间）
* **判"有没有被编辑过"**：飞书消息对象带 ``updated`` / ``update_time`` ⇒
  客观判定（客户端那个「已编辑 / Edited」灰标 = 平台对"被改写过的消息"打的标）
* **核进度消息**：标出疑似"工具进度行"的消息（``💻`` / ``🎵`` / ``👀`` …）——
  进度组的条数、切分、是否溢出发新消息，都能据实核对

为什么单独成脚本而不是塞在某次排障里：**"读发出去的消息"这件事很多地方都要用**
（排障 / 对账 / 客户端的「已编辑」到底是什么 / 进度消息到底发了几条）。
真本事在 ``FeishuAdapter.list_messages``；本脚本只是壳（取凭据、定时间窗、排版输出）。

🔴 **只读**：只调 ``GET /im/v1/messages``（以及取 token），**不发送、不编辑、不删除**。

用法
----
    # 按实例（凭据 feishu-creds-<profile>.json；会话取 profile.yaml 的 feishu_chat_id）
    python3 scripts/feishu-message-audit.py --profile muyangren --since 21:30 --until 21:50

    # 指定会话 + 只看进度消息 + JSON 输出（给别的脚本吃）
    python3 scripts/feishu-message-audit.py --profile muyangren --chat oc_xxxx \
        --since "2026-09-28 21:30" --progress-only --json

    # 沙箱会话里 HOME 指向别处时 —— 显式钉住数据目录（别信 ~）
    SHEPHERD_HOME=/path/to/shepherd-data python3 scripts/feishu-message-audit.py ...

时间参数：``HH:MM``（今天）或 ``YYYY-MM-DD HH:MM`` / ``YYYY-MM-DDTHH:MM``（本地时区）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from shepherd.gateway.feishu_adapter import FeishuAdapter
from shepherd.gateway.status import TOOL_ACTION_ICONS, TOOL_ICONS

#: 非工具类、但同属"进度/状态行"的图标（如 ``⏳ 归档需求:`` 这种强制单发行）
_EXTRA_STATUS_ICONS = ("⏳",)


def _progress_line_re() -> re.Pattern[str]:
    """进度行 = 「**渲染器的图标** ＋ 短标签 ＋ 冒号」—— 图标集从登记表取，不手抄.

    形状是关键：渲染格式是 ``f"{icon} {word}: {detail}"``（如 ``💻 终端: …``），
    所以**光有图标不算** —— 结论行也常以 ``✅`` 开头，只认图标会把结论误判成进度消息。
    用"整段 emoji 序列或匹配"而不是字符类 ``^[👀💻…]``：``🛠️`` / ``🗄️`` 这类图标带
    **变体选择符**（U+FE0F），塞进字符类会被拆成单字符 ⇒ ``U+FE0F`` 自己就能命中。
    """
    icons = set(TOOL_ICONS.values())
    for per_action in TOOL_ACTION_ICONS.values():
        icons.update(per_action.values())
    icons.update(_EXTRA_STATUS_ICONS)
    head = "^(?:" + "|".join(re.escape(i) for i in sorted(icons)) + r")\s+\S{1,12}[:：]"
    return re.compile(head)


_RE_PROGRESS_LINE = _progress_line_re()


# ── 凭据 / 会话 ──────────────────────────────────────────────────────────────


def _resolve_paths(profile: str, shepherd_home: str) -> tuple[Path, Path]:
    """→ ``(凭据文件, profile 目录)``：与 ``run_feishu`` **同一套解析顺序**."""
    home = Path(shepherd_home)
    creds = home / f"feishu-creds-{profile}.json"
    if not creds.exists():
        creds = home / "feishu-creds.json"
    return creds, home / "profiles" / profile


def _load_credentials(creds_file: Path) -> tuple[str, str]:
    """读凭据（``run_feishu`` 用的是**位置取值**：第 1 个 app_id、第 2 个 secret）."""
    if not creds_file.exists():
        raise SystemExit(f"❌ 找不到凭据文件：{creds_file}")
    with open(creds_file) as f:
        vals = list(json.load(f).values())
    if len(vals) < 2:
        raise SystemExit(f"❌ 凭据文件字段不足（需要 app_id + app_secret）：{creds_file}")
    return str(vals[0]), str(vals[1])


def _chat_from_profile(profile_dir: Path) -> str:
    """从 ``profile.yaml`` 取 ``feishu_chat_id``（拿不到 ⇒ 空串）."""
    cfg = profile_dir / "profile.yaml"
    if not cfg.exists():
        return ""
    for line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = re.match(r"\s*feishu_chat_id\s*:\s*(\S+)", line)
        if m:
            return m.group(1).strip().strip("\"'")
    return ""


def _redact(value: str, keep: int = 8) -> str:
    """会话/消息 id 只留前缀（输出可能被贴进文档/对话 ⇒ 不整条外带）."""
    return value if len(value) <= keep else value[:keep] + "…"


# ── 时间解析 ────────────────────────────────────────────────────────────────


def _parse_time(raw: str, *, default_day: datetime) -> int:
    """``HH:MM`` / ``YYYY-MM-DD HH:MM`` / ISO ⇒ **秒级**时间戳."""
    text = (raw or "").strip().replace("T", " ")
    fmts = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m-%d %H:%M", "%H:%M:%S", "%H:%M")
    for fmt in fmts:
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if "%Y" not in fmt:                       # 没写日期 ⇒ 补今天
            parsed = parsed.replace(year=default_day.year, month=default_day.month,
                                    day=default_day.day)
        return int(parsed.timestamp())
    raise SystemExit(f"❌ 看不懂的时间：{raw!r}（用 HH:MM 或 'YYYY-MM-DD HH:MM'）")


# ── 判定 ────────────────────────────────────────────────────────────────────


#: 时间推进阈值：**≥3s 才算"内容被改写"**，1~2s 的推进更可能来自"加/删表情回应"
_STRONG_DELTA_SEC = 3


def _edit_label(rec: dict) -> str:
    """编辑状态标签 —— 三档，**按证据强度分**（``updated`` 单独不可信）.

    实测校准（真实会话，25 条）：

    - 工具进度消息：``update_time - create_time`` 实测 **+4s ~ +91s** ⇒ 内容被**反复改写**
      （39 行的进度消息跨 **67 秒** —— 后几行在它刚发出时还不存在，只能是追加改写的）
    - **用户发来的**消息也有 ``+1s``：最可能是网关给入站消息**加/删表情回应**（回执）
      推进的 —— 与"内容被编辑"无关 ⇒ 所以 1~2s 的推进**单独不足以定论**
    - ``/restart`` 这类**命令**不走回执 ⇒ ``updated=False``、时间戳不动

    ⇒ 三档：``改写过(+Ns≥3s)`` / ``动过(+1~2s 或同秒)`` / ``未编辑``。
    """
    created, updated_at = rec.get("create_time", 0), rec.get("update_time", 0)
    delta = updated_at - created if created and updated_at > created else 0
    if delta >= _STRONG_DELTA_SEC:
        return f"改写过(+{delta}s)"
    if delta:
        return f"动过(+{delta}s)"
    if rec.get("updated"):
        return "动过(同秒)"
    return "未编辑"


def _progress_lines(text: str) -> list[str]:
    """挑出疑似"工具进度行"（行首是进度图标）；空列表 ⇒ 不是进度消息."""
    return [ln for ln in (text or "").splitlines() if _RE_PROGRESS_LINE.match(ln.strip())]


def _fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else "—"


def _preview(text: str, width: int = 64) -> str:
    first = next((ln for ln in (text or "").splitlines() if ln.strip()), "")
    first = first.replace("\n", " ").strip()
    return first if len(first) <= width else first[: width - 1] + "…"


# ── 主流程 ──────────────────────────────────────────────────────────────────


async def _run(args: argparse.Namespace) -> int:
    shepherd_home = args.shepherd_home or os.environ.get("SHEPHERD_HOME") or str(
        Path(os.environ.get("HOME", "~")).expanduser() / ".shepherd"
    )
    profile = args.profile or os.environ.get("SHEPHERD_PROFILE") or ""
    if not profile:
        raise SystemExit("❌ 需要 --profile（或用 SHEPHERD_PROFILE / --chat 直接指定会话）")

    creds_file, profile_dir = _resolve_paths(profile, shepherd_home)
    app_id, app_secret = _load_credentials(creds_file)

    chat_id = args.chat or _chat_from_profile(profile_dir)
    if not chat_id:
        raise SystemExit(
            f"❌ 拿不到会话 id：{profile_dir / 'profile.yaml'} 里没有 feishu_chat_id，"
            "且未传 --chat"
        )

    now = datetime.now()
    since = _parse_time(args.since, default_day=now) if args.since else 0
    until = _parse_time(args.until, default_day=now) if args.until else int(now.timestamp()) + 1

    adapter = FeishuAdapter(app_id=app_id, app_secret=app_secret)   # 只读用法：不发不编辑
    #: ``--json`` ⇒ stdout 必须是**纯 JSON**（给别的脚本吃）⇒ 人看的横幅走 stderr
    info = sys.stderr if args.json else sys.stdout
    print(
        f"🔎 飞书消息审计（只读）· profile={profile} · chat={_redact(chat_id)} · "
        f"窗口 {_fmt_ts(since)} → {_fmt_ts(until)}",
        file=info,
    )
    try:
        records = await adapter.list_messages(
            chat_id, start_time=since, end_time=until,
            page_size=args.page_size, max_pages=args.pages,
        )
    except RuntimeError as exc:
        print(f"❌ 拉取失败：{exc}", file=sys.stderr)
        return 2

    if args.filter:
        records = [r for r in records if args.filter in (r.get("text") or "")]
    if args.progress_only:
        records = [r for r in records if _progress_lines(r.get("text") or "")]
    if args.limit:
        records = records[: args.limit]

    if args.json:
        print(json.dumps(records, ensure_ascii=False, indent=2))
    else:
        confirmed = 0
        touched = 0
        progress = 0
        for rec in records:
            label = _edit_label(rec)
            lines = _progress_lines(rec.get("text") or "")
            confirmed += int(label.startswith("改写过"))
            touched += int(label.startswith("动过"))
            progress += int(bool(lines))
            prog = f"进度×{len(lines)}" if lines else "—"
            print(
                f"  [{_fmt_ts(rec['create_time'])}] {rec['msg_type']:<11} "
                f"{label:<13} {prog:<8} {_preview(rec.get('text') or '')}"
            )
        print(
            f"\n  合计 {len(records)} 条：**确认被改写** {confirmed} 条 / "
            f"动过(弱信号) {touched} 条 / 疑似进度消息 {progress} 条"
        )
        print(
            "  判定：飞书客户端给**内容被改写过**的消息打「已编辑 / Edited」灰标\n"
            "        （文案语言由**客户端界面语言**决定，服务端不可控）；\n"
            "        进度消息多行、持续追加 ⇒ 必然被改写 ⇒ 必然带标；\n"
            "        一次发完的消息（结论 / 单条通知）不带 ⇒「有时有有时没有」即此。"
        )
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="飞书消息审计（只读）：找消息 + 判有没有被编辑过",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--profile", default="", help="实例名（决定凭据文件与默认会话）")
    ap.add_argument("--chat", default="", help="显式会话 id（省略 ⇒ profile.yaml 的 feishu_chat_id）")
    ap.add_argument("--since", default="", help="起始时间：HH:MM 或 'YYYY-MM-DD HH:MM'")
    ap.add_argument("--until", default="", help="结束时间：同上（省略 ⇒ 现在）")
    ap.add_argument("--filter", default="", help="只看正文包含该子串的消息")
    ap.add_argument("--progress-only", action="store_true", help="只看疑似工具进度消息")
    ap.add_argument("--limit", type=int, default=0, help="最多打印几条（0 = 不限）")
    ap.add_argument("--pages", type=int, default=2, help="最多翻几页（每页 50 条）")
    ap.add_argument("--page-size", type=int, default=50, help="每页条数（上限 50）")
    ap.add_argument("--json", action="store_true", help="输出 JSON（给别的脚本吃）")
    ap.add_argument(
        "--shepherd-home", default="",
        help="数据目录（默认 $SHEPHERD_HOME 或 $HOME/.shepherd）—— 沙箱会话里务必显式指定",
    )
    return asyncio.run(_run(ap.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
