"""网页通道账户管理 · CLI。

    python -m shepherd.plugins.platforms.web.accounts adduser --username mumu
    python -m shepherd.plugins.platforms.web.accounts passwd  --username mumu
    python -m shepherd.plugins.platforms.web.accounts set-flute --username mumu \
        --agent human:mumu --token-stdin
    python -m shepherd.plugins.platforms.web.accounts list

库位置：``$SHEPHERD_HOME/data/web.db``（可用 ``WEB_DB`` 覆盖）
令牌目录：``$SHEPHERD_HOME/data/web-secrets``（0600，明文，靠文件权限保护）
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys

from shepherd.paths import get_data_dir

from .auth import AuthStore, load_flute_token, save_flute_token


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

    p_id = sub.add_parser("set-identity", help="绑定到别的通道的身份（飞书 open_id）")
    p_id.add_argument("--username", required=True)
    p_id.add_argument("--identity", required=True,
                      help="对方通道的 user_id，例如飞书 ou_xxx；传空串表示解绑")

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
            print(f"已绑定：{args.username} ↔ {args.identity}（同一段对话、同一份记忆）")
        else:
            print(f"已解绑：{args.username}")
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
                "SELECT username, flute_agent, identity_id, created_at, disabled FROM web_users ORDER BY id"
            ).fetchall()
        for r in rows:
            token = load_flute_token(_secrets_dir(), r["username"]) if r["flute_agent"] else ""
            print(
                f"{r['username']}\t{r['flute_agent'] or '-'}\t{r['identity_id'] or '-'}\t"
                f"{'有令牌' if token else '无令牌'}\t"
                f"{'停用' if r['disabled'] else '启用'}"
            )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
