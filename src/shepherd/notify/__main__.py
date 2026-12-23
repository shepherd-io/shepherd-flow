"""``python -m shepherd.notify`` 的命令行。

子命令：

- ``once``      推一轮（``--dry-run`` 只看不写、不发）
- ``run``       常驻（``--interval`` 秒）
- ``status``    游标 / 已发条数 / 失败条数
- ``provision`` 注册「内核通知」这个应用：牧笛建号 → 内核落 ``kind=app`` → 写配置
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import sys
import urllib.error
import urllib.request

from shepherd.notify.bridge import DEFAULT_EVENTS, BridgeConfig, run_forever, run_once

DEFAULT_CONFIG = "~/.shepherd/notify.json"
APP_KIND = "app"
APP_SCOPES = ("events:subscribe", "notify:send")


def _config_path() -> str:
    raw = os.environ.get("SHEPHERD_NOTIFY_CONFIG", DEFAULT_CONFIG)
    return os.path.expanduser(raw)


def _load_config(path: str) -> dict:
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _bridge_config(args, file_cfg: dict) -> BridgeConfig:
    from shepherd import identity as _kernel_identity
    from shepherd.flow.db import get_flow_db_path
    from shepherd.identity_store import get_identity_db_path

    # 默认走唯一 resolver（调用时解析）；显式 --flute-url 优先，其次配置文件。
    flute_url = (
        args.flute_url
        or file_cfg.get("flute_url", "")
        or _kernel_identity.flute_api_base()
    )
    return BridgeConfig(
        flow_db=str(get_flow_db_path()),
        identity_db=str(get_identity_db_path()),
        flute_url=flute_url,
        flute_token=args.flute_token or file_cfg.get("flute_token", ""),
        sender_label=file_cfg.get("sender_label", "内核通知"),
        state_db=file_cfg.get("state_db", ""),
        events=tuple(file_cfg.get("events") or DEFAULT_EVENTS),
        interval=float(getattr(args, "interval", 0.0) or file_cfg.get("interval", 5.0)),
        dry_run=bool(getattr(args, "dry_run", False)),
    )


def _provision(args) -> int:
    from shepherd import identity as _kernel_identity
    from shepherd.identity_store import IdentityStore, get_identity_db_path

    # 显式 --flute-url 覆盖；缺省在调用时走唯一 resolver（接受带/不带 /api/v1）。
    base = (
        _kernel_identity.api_base(args.flute_url)
        if args.flute_url
        else _kernel_identity.flute_api_base()
    )
    body = {"handle": args.handle, "display_name": args.display, "framework": "shepherd",
            "kind": APP_KIND, "owner_uid": args.owner}
    req = urllib.request.Request(
        f"{base}/agents",
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {args.admin_token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            created = json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        print(f"注册失败：HTTP {exc.code} {exc.read().decode(errors='replace')[:200]}",
              file=sys.stderr)
        return 1

    uid = str(created.get("uid") or created.get("agent_id") or "")
    key = str(created.get("agent_key") or created.get("token") or "")
    if not uid:
        print(f"注册返回里没有 uid：{created}", file=sys.stderr)
        return 1

    store = IdentityStore(get_identity_db_path())
    store.upsert_app(uid, kind=APP_KIND, handle=args.handle, display_name=args.display,
                     owner_uid=args.owner, scopes=APP_SCOPES)

    path = _config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "flute_url": base,
        "flute_token": key,
        "sender_uid": uid,
        "sender_label": args.display,
        "events": list(DEFAULT_EVENTS),
        "interval": 5.0,
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)  # 0600：key 明文只此一处
    print(json.dumps({"uid": uid, "handle": args.handle, "config": path,
                      "scopes": list(APP_SCOPES), "kind": APP_KIND}, ensure_ascii=False))
    if key:
        print("[提醒] agent_key 已写入配置文件（0600），不会再次显示", file=sys.stderr)
    return 0


def _subscription_cursors(conn: sqlite3.Connection) -> list[dict]:
    """显式订阅的游标快照（notify.db 的 ``subscription_cursors``；无表 ⇒ 空列表）。"""
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='subscription_cursors'"
        ).fetchone()
    except sqlite3.Error:
        return []
    if row is None:
        return []
    rows = conn.execute(
        "SELECT subscription_id, project_id, epoch, cursor_event_id FROM subscription_cursors"
        " ORDER BY subscription_id"
    ).fetchall()
    return [
        {"subscription_id": r[0], "project_id": r[1], "epoch": int(r[2]), "cursor": int(r[3])}
        for r in rows
    ]


def _status(cfg: BridgeConfig) -> int:
    if not os.path.isfile(cfg.state_db):
        print(json.dumps({"state_db": cfg.state_db, "cursor": 0, "sent": 0, "failed": 0,
                          "subscriptions": []}))
        return 0
    conn = sqlite3.connect(cfg.state_db)
    try:
        row = conn.execute("SELECT value FROM bridge_state WHERE key='last_rowid'").fetchone()
        sent = conn.execute("SELECT COUNT(*) FROM sent_events").fetchone()[0]
        failed = conn.execute("SELECT COUNT(*) FROM failed_events").fetchone()[0]
        oldest = conn.execute(
            "SELECT MIN(last_at_ms) FROM failed_events").fetchone()[0]
        permanent = conn.execute(
            "SELECT COUNT(*) FROM skipped_permanent").fetchone()[0]
        subscriptions = _subscription_cursors(conn)
    finally:
        conn.close()
    print(json.dumps({"state_db": cfg.state_db, "cursor": int(row[0]) if row else 0,
                      "sent": sent, "failed": failed, "permanent": permanent,
                      "oldest_failure_ms": oldest or 0,
                      "subscriptions": subscriptions}, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="shepherd-notify", description="内核 → 牧笛 通知桥")
    sub = parser.add_subparsers(dest="action", required=True)

    def common(p):
        p.add_argument("--flute-url", default="")
        p.add_argument("--flute-token", default="")

    once = sub.add_parser("once", help="推一轮")
    common(once)
    once.add_argument("--dry-run", action="store_true")

    run = sub.add_parser("run", help="常驻")
    common(run)
    run.add_argument("--interval", type=float, default=0.0)

    common(sub.add_parser("status", help="看游标与计数"))

    prov = sub.add_parser("provision", help="注册「内核通知」应用并写配置")
    prov.add_argument("--flute-url", default="")
    prov.add_argument("--admin-token", required=True, help="牧笛管理员凭据（只在内存里用）")
    prov.add_argument("--handle", default="shepherd-notify")
    prov.add_argument("--display", default=os.environ.get("SHEPHERD_NOTIFY_DISPLAY", "内核通知"),
                      help="通知显示名（第三方可改，如「客户通知」）")
    prov.add_argument("--owner", required=True, help="这个应用的人类 owner（内核 uid）")

    args = parser.parse_args(argv)

    if args.action == "provision":
        return _provision(args)

    cfg = _bridge_config(args, _load_config(_config_path()))
    if not cfg.flute_token and args.action != "status":
        print("缺少牧笛凭据：先 provision，或在配置里给 flute_token", file=sys.stderr)
        return 2
    if args.action == "status":
        return _status(cfg)
    if args.action == "once":
        print(json.dumps(run_once(cfg).as_dict(), ensure_ascii=False))
        return 0
    run_forever(cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
