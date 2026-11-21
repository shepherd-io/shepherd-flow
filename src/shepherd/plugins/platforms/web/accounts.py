"""网页通道账户管理 · CLI。

    python -m shepherd.plugins.platforms.web.accounts adduser --username mumu
    python -m shepherd.plugins.platforms.web.accounts passwd  --username mumu
    python -m shepherd.plugins.platforms.web.accounts set-flute --username mumu \
        --agent human:mumu --token-stdin
    python -m shepherd.plugins.platforms.web.accounts link    --username mumu
    python -m shepherd.plugins.platforms.web.accounts set-uid --username mumu --uid <16位>
    python -m shepherd.plugins.platforms.web.accounts list

库位置：``$SHEPHERD_HOME/data/web.db``（可用 ``WEB_DB`` 覆盖）
令牌目录：``$SHEPHERD_HOME/data/web-secrets``（0600，明文，靠文件权限保护）

身份：用户名只做**登录路由**，身份是内核铸的 uid（``web_users.uid``）。
``link`` 把账户接到身份账本（登录时也会自动做一次，这里给运维补跑）；
``set-uid`` 是人工指定 uid 的兜底口（拿不到 union_id 时用）。
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys

from shepherd.paths import get_data_dir

from .auth import AuthStore, load_flute_token, save_flute_token
from .identity_link import ensure_uid


def _db_path() -> str:
    return os.environ.get("WEB_DB") or os.path.join(get_data_dir(), "web.db")


def _secrets_dir() -> str:
    return os.environ.get("WEB_SECRETS_DIR") or os.path.join(get_data_dir(), "web-secrets")


def _read_password(args: argparse.Namespace) -> str:
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\n")
    p1 = getpass.getpass("口令：")
    p2 = getpass.getpass("再输一次：")
    if p1 != p2:
        raise SystemExit("两次输入不一致")
    return p1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="牧羊人 · 网页账户管理")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("adduser", help="新建账户")
    p_add.add_argument("--username", required=True)
    p_add.add_argument("--password-stdin", action="store_true")
    p_add.add_argument("--bootstrap", action="store_true",
                       help="不设口令，打印一次性初始口令，首次登录时自己设")
    p_add.add_argument("--flute-agent", default="")

    p_pw = sub.add_parser("passwd", help="改口令")
    p_pw.add_argument("--username", required=True)
    p_pw.add_argument("--password-stdin", action="store_true")

    p_id = sub.add_parser("set-identity", help="申报别的通道身份（飞书 open_id），登录时解析成 uid")
    p_id.add_argument("--username", required=True)
    p_id.add_argument("--identity", required=True,
                      help="对方通道的 user_id，例如飞书 ou_xxx；传空串表示解绑")

    p_link = sub.add_parser("link", help="解析并写回内核 uid（登录时也会自动做）")
    p_link.add_argument("--username", required=True)

    p_uid = sub.add_parser("set-uid", help="人工指定内核 uid（拿不到 union_id 时的兜底口）")
    p_uid.add_argument("--username", required=True)
    p_uid.add_argument("--uid", required=True, help="16 位 Crockford Base32 uid")

    p_fl = sub.add_parser("set-flute", help="绑定牧笛身份与令牌")
    p_fl.add_argument("--username", required=True)
    p_fl.add_argument("--agent", required=True, help="牧笛 agent_id，例如 human:mumu")
    p_fl.add_argument("--token-stdin", action="store_true")

    sub.add_parser("list", help="列出账户")

    args = parser.parse_args(argv)
    store = AuthStore(_db_path())

    if args.cmd == "adduser":
        if args.bootstrap:
            user, code = store.create_user(args.username, flute_agent=args.flute_agent, bootstrap=True)
            print(f"已创建：{user.username} (id={user.id})")
            print(f"一次性初始口令：{code}")
            print("打开登录页 → 选「首次设置」→ 输入用户名 + 这个初始口令 + 你想用的新口令")
            print("设置完成后这个初始口令立即作废。")
        else:
            user, _ = store.create_user(args.username, _read_password(args), args.flute_agent)
            print(f"已创建：{user.username} (id={user.id})")
        return 0

    if args.cmd == "passwd":
        ok = store.set_password(args.username, _read_password(args))
        print("已更新" if ok else "用户不存在")
        return 0 if ok else 1

    if args.cmd == "set-identity":
        ok = store.set_identity(args.username, args.identity)
        if not ok:
            print("用户不存在")
            return 1
        if args.identity:
            print(f"已申报：{args.username} ↔ {args.identity}（登录时解析成 uid）")
            print("现在跑一次 link 就能立刻写回 uid，不必等下次登录。")
        else:
            print(f"已解绑：{args.username}")
        return 0

    if args.cmd == "link":
        uid = asyncio.run(ensure_uid(store, args.username))
        if not uid:
            print("未解析到 uid（账户不存在 / 绑定已解绑 / 身份库不可写）")
            return 1
        print(f"已接入身份账本：{args.username} → uid={uid}")
        return 0

    if args.cmd == "set-uid":
        ok = store.set_uid(args.username, args.uid)
        if not ok:
            print("用户不存在，或 uid 为空")
            return 1
        print(f"已指定：{args.username} → uid={args.uid.strip()}")
        return 0

    if args.cmd == "set-flute":
        ok = store.set_flute_agent(args.username, args.agent)
        if not ok:
            print("用户不存在")
            return 1
        if args.token_stdin:
            token = sys.stdin.readline().strip()
            if not token:
                print("令牌为空，未写入")
                return 1
            path = save_flute_token(_secrets_dir(), args.username, token)
            print(f"已绑定 {args.agent}；令牌写入 {path}（0600）")
        else:
            print(f"已绑定 {args.agent}（未写令牌）")
        return 0

    if args.cmd == "list":
        with store._conn() as c:  # noqa: SLF001 - CLI 内部使用
            rows = c.execute(
                "SELECT username, flute_agent, identity_id, uid, created_at, disabled "
                "FROM web_users ORDER BY id"
            ).fetchall()
        for r in rows:
            token = load_flute_token(_secrets_dir(), r["username"]) if r["flute_agent"] else ""
            # 双读：uid 优先，为空时回落旧 identity_id（未 link 的老账户）
            identity = r["uid"] or r["identity_id"] or "-"
            print(
                f"{r['username']}\t{r['flute_agent'] or '-'}\t{identity}\t"
                f"{'有令牌' if token else '无令牌'}\t"
                f"{'停用' if r['disabled'] else '启用'}"
            )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
