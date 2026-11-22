#!/usr/bin/env python3
"""身份上线四子命令 · Identity rollout for an existing instance.

真源：``docs/design/account-identity.md`` §八（迁移）
Design: ``docs/runbooks/identity-rollout.md``（先服务端后客户端，随时可回退）

四个子命令（全部**幂等**，连跑两次结果一致）::

    PYTHONPATH=src python3 scripts/identity_rollout.py --check
    PYTHONPATH=src python3 scripts/identity_rollout.py --register
    PYTHONPATH=src python3 scripts/identity_rollout.py --verify
    PYTHONPATH=src python3 scripts/identity_rollout.py --legacy-report
    PYTHONPATH=src python3 scripts/identity_rollout.py --rollback <profile>

    --check          本实例每个 profile 的 legacy_id / uid / handle / agent.json 权限 + 汇总
    --register       给未注册的 profile 逐个注册（读 $SHEPHERD_HOME/agent-invite），写 0600
    --verify         每个已注册 profile 端到端自测（真实调牧笛），核对 resolved_target
    --legacy-report  统计牧笛侧别名命中（旧 id 还在被谁用）+ 可否删别名的判断依据
    --rollback P     把 P 的 agent.json 改名成 agent.json.bak（**不删**凭据）⇒ 回 legacy id

为什么回滚是「改文件名」而不是「删文件」：身份文件里有一次性的 ``agent_key``
（明文只在注册那一刻出现过）。删了就再也拿不回来，而回滚要能**来回**——
改名后客户端自己回落到 ``shepherd:<profile>``（回落只发生在
:func:`shepherd.identity.agent_id` 一处），把名字改回去就恢复 uid 身份。

依赖：只用标准库 + 框架自己的 :mod:`shepherd.identity`（注册路径复用网关首启注册
的同一实现：409 判读、原子写 0600、凭据不落日志）。不引入任何新依赖。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from shepherd import (
    identity,
    paths,
)

#: 连续多少天 0 命中才建议删别名（真源 §八 步 4 的观察窗口）
ALIAS_RETIRE_DAYS = 7
#: 统计窗口（天）：近 7 天参与「可删」判断，近 30 天用于看趋势
ALIAS_WINDOW_DAYS = 7
ALIAS_TREND_DAYS = 30
#: 自测消息类型（deliver 语义太重，chat 最贴近一次普通投递）
PROBE_TYPE = "chat"
#: 自测消息正文：**必须每次唯一** —— 牧笛对「同发送方 + 同一内容前 80 字」
#: 有 12 秒去重窗口（``_check_echo``），内容写死会让第 3 条起被判成回声、
#: 响应里就没有 ``resolved_target`` 了（那不是「uid 寻址失败」，是自测撞了去重）。
_PROBE_PREFIX = "[身份自测] identity rollout probe —— 无需回复，可忽略"
#: HTTP 超时（秒）
HTTP_TIMEOUT = 5.0


# ══════════════════════════════════════════════════════════════════════
# 输出 · Output（一行一件事，中文人话）
# ══════════════════════════════════════════════════════════════════════


def _ok(msg: str) -> None:
    print(f"✅ {msg}")


def _warn(msg: str) -> None:
    print(f"⚠️  {msg}")


def _err(msg: str) -> None:
    print(f"❌ {msg}")


def _info(msg: str) -> None:
    print(f"·  {msg}")


def _hint(msg: str) -> None:
    print(f"    ↳ {msg}")


def _head(title: str) -> None:
    print()
    print(f"── {title} ──")


# ══════════════════════════════════════════════════════════════════════
# Profile 发现 · Profile discovery
# ══════════════════════════════════════════════════════════════════════


def _profiles() -> list[str]:
    """本实例的所有 profile（``$SHEPHERD_PROFILES_DIR`` 下的子目录，排除隐藏目录）。"""
    root = Path(paths.get_profiles_dir())
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))


def _registered(profile_id: str) -> str:
    """已注册 ⇒ uid；未注册 ⇒ ``""``；文件坏 ⇒ :class:`identity.IdentityError`。"""
    return identity.uid(profile_id)


def _file_mode(path: str) -> str:
    """权限位的人类可读形态（``缺`` / ``0600`` / ``0644``）。"""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return "缺"
    except OSError as exc:
        return f"读不了({type(exc).__name__})"
    return format(stat.S_IMODE(st.st_mode), "04o")


def _file_owner_ok(path: str) -> bool:
    try:
        return os.stat(path).st_uid == os.geteuid()
    except OSError:
        return False


def _api_base(endpoint: str) -> str:
    """端点归一成接口根（与 :func:`shepherd.identity.api_base` 同一口径）。"""
    return identity.api_base(endpoint)


def _endpoint_for(profile_id: str, override: str) -> str:
    return (override or "").strip() or identity.flute_endpoint(profile_id)


def _require_config_support() -> bool:
    """确认本解释器能读配置（缺 PyYAML 时端点会被误判成「未启用牧笛」）。

    为什么要单独查：:func:`shepherd.identity.flute_endpoint` 的契约是**永不抛错**
    （读不到配置按「未配」处理）。运维脚本里这会把「解释器缺依赖」伪装成
    「这个 profile 没用牧笛」—— 两个结论要跑的动作完全不同，所以在这里先分清楚。
    """
    try:
        import shepherd.config_loader  # noqa: F401  # 只探测能不能 import
    except ImportError as exc:
        _err(f"本解释器读不了配置：{exc}")
        _hint("用项目环境的 python 跑（不要用系统 python3）：")
        _hint(".venv/bin/python scripts/identity_rollout.py --register")
        return False
    return True



def _probe_content(target_uid: str, nonce: str) -> str:
    """每次唯一的自测正文（避开牧笛 12 秒同内容去重窗口）。"""
    return f"{_PROBE_PREFIX} · to={target_uid} · nonce={nonce}"


def _nonce() -> str:
    return f"{time.time():.6f}-{os.getpid()}"


# ══════════════════════════════════════════════════════════════════════
# --check
# ══════════════════════════════════════════════════════════════════════


def cmd_check(_args: argparse.Namespace) -> int:
    """列出每个 profile 的身份四要素 + 汇总。退出码 0（未注册是正常状态）。"""
    _head("身份上线自检")
    print(f"实例：{paths.get_shepherd_home()}")
    print(f"profile 目录：{paths.get_profiles_dir()}")
    profiles = _profiles()
    if not profiles:
        _err("一个 profile 都没找到 —— 确认 SHEPHERD_HOME / SHEPHERD_PROFILES_DIR 是否指对")
        return 2

    print()
    print(f"{'profile':<18} {'legacy_id':<26} {'uid':<18} {'handle':<18} agent.json")
    print("-" * 100)
    registered = 0
    broken = 0
    perm_bad = 0
    for pid in profiles:
        legacy = identity.LEGACY_ID_PREFIX + pid
        path = identity.agent_json_path(pid)
        try:
            uid = _registered(pid)
            handle = identity.handle(pid) if uid else ""
        except identity.IdentityError as exc:
            uid, handle = "", ""
            broken += 1
            _err(f"{pid}: 身份文件不合格 —— {exc}")
        mode = _file_mode(path)
        if uid:
            registered += 1
        else:
            handle = "-"
        if mode not in ("缺", "0600"):
            perm_bad += 1
        owner_note = "" if mode == "缺" or _file_owner_ok(path) else "  ⚠️ 属主不是当前用户"
        print(
            f"{pid:<18} {legacy:<26} {uid or '未注册':<18} {handle:<18} "
            f"{mode}{owner_note}"
        )

    unregistered = len(profiles) - registered - broken
    print("-" * 100)
    print(
        f"汇总：{len(profiles)} 个 profile / {registered} 已注册 / "
        f"{unregistered} 未注册 / {broken} 文件不合格 / {perm_bad} 权限不是 0600"
    )
    if perm_bad:
        _hint("agent.json 必须 0600（里面有一次性凭据）；chmod 600 <profile>/agent.json 即可")
    if broken:
        _hint("文件在但读不懂 ⇒ 当配置错误处理（不会静默降级成 legacy id）")
        return 2
    if not registered:
        _hint("下一步：--register（需牧笛已启动 + $SHEPHERD_HOME/agent-invite 存在）")
    elif unregistered:
        _hint("下一步：--register 补齐未注册的 profile")
    else:
        _hint("全部已注册；下一步：--verify 做端到端自测")
    return 0


# ══════════════════════════════════════════════════════════════════════
# --register
# ══════════════════════════════════════════════════════════════════════


def _profile_uses_flute(profile_id: str) -> bool:
    """该 profile 是否启用了牧笛（``deployment.platforms`` 含 ``flute``）。

    **范围判据与地址判据分开**：`--endpoint` / ``SHEPHERD_FLUTE_ENDPOINT`` 只换地址
    （测试 / 换机时用），不该把「只启飞书的 profile」也拉进牧笛目录 —— 那会在
    通讯录里多出一个永远不在线的账号。
    """
    try:
        from shepherd.config_loader import load_profile_config

        deployment = (load_profile_config(profile_id) or {}).get("deployment") or {}
        return "flute" in (deployment.get("platforms") or [])
    except Exception as exc:  # noqa: BLE001 - 读不到配置按「没用牧笛」处理（上方已探测依赖）
        _warn(f"{profile_id}: 读 profile 配置失败（{type(exc).__name__}: {exc}）⇒ 按未启用牧笛处理")
        return False


def _dispatch_pending(override: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """分出「要注册」与「跳过」：``[(profile, endpoint)]`` / ``[(profile, 原因)]``。"""
    todo: list[tuple[str, str]] = []
    skipped: list[tuple[str, str]] = []
    for pid in _profiles():
        if not _profile_uses_flute(pid):
            skipped.append((pid, "未启用牧笛（deployment.platforms 无 flute）"))
            continue
        endpoint = _endpoint_for(pid, override)
        if not endpoint:
            skipped.append((pid, "启用了牧笛但没配端点（deployment.flute.endpoint / --endpoint）"))
            continue
        todo.append((pid, endpoint))
    return todo, skipped


def cmd_register(args: argparse.Namespace) -> int:
    """对未注册的 profile 逐个注册（已注册跳过、不动文件）。"""
    _head("身份注册")
    if not _require_config_support():
        return 2
    todo, skipped = _dispatch_pending(args.endpoint)
    for pid, why in skipped:
        _info(f"{pid}: 跳过 —— {why}")

    pending: list[tuple[str, str]] = []
    for pid, endpoint in todo:
        try:
            uid = _registered(pid)
        except identity.IdentityError as exc:
            _err(f"{pid}: 身份文件不合格，不注册（先 --check 修文件）—— {exc}")
            return 2
        if uid:
            print(f"·  {pid}: 已注册，跳过（uid={uid}）")
            continue
        pending.append((pid, endpoint))

    if not pending:
        if todo:
            _ok("没有需要注册的 profile（全部已注册）")
        else:
            _warn("没有可注册的 profile：全都被跳过了（见上面每条的跳过原因）")
        return 0

    invite = identity.read_invite()
    if not invite:
        _err(f"缺少注册口令：{identity.invite_path()}（0600，一行邀请码）")
        _hint("安装器会写这个文件；手工补救：把牧笛侧同一口令写进去并 chmod 600")
        _hint("口令只在注册时用一次，不要写进日志 / 聊天 / 提交")
        return 2

    registered = 0
    failed = 0
    for pid, endpoint in pending:
        try:
            result = identity.register(pid, endpoint=endpoint, invite=invite)
        except identity.IdentityError as exc:
            failed += 1
            message = str(exc)
            _err(f"{pid}: 注册失败 —— {message}")
            if "不可达" in message:
                _hint(f"牧笛没起来或地址不对（{_api_base(endpoint)}）：先启动牧笛服务再重跑")
            elif "handle 已被占用" in message:
                _hint("换一个 handle 后缀（shared.yaml 的 agent.handle_suffix）后重跑")
            elif "注册口令" in message:
                _hint(f"写入 {identity.invite_path()}（0600）后重跑")
            continue
        except OSError as exc:
            failed += 1
            _err(f"{pid}: 注册成功但写文件失败 —— {exc}")
            continue
        registered += 1
        print(
            f"✅ {pid}: uid={result['uid']} handle={result['handle']} "
            f"display_name={result['display_name']} → agent.json {_file_mode(identity.agent_json_path(pid))}"
        )

    print()
    if failed:
        _err(f"注册结束：成功 {registered} / 失败 {failed}（失败的不影响已成功的）")
        return 1
    _ok(f"注册结束：成功 {registered} 个 profile")
    _hint("下一步：--check 核对 uid 形状与权限，然后 --verify 做端到端自测")
    return 0


# ══════════════════════════════════════════════════════════════════════
# --verify
# ══════════════════════════════════════════════════════════════════════


def _http_json(
    method: str, url: str, *, body: dict | None = None, token: str = "", timeout: float = HTTP_TIMEOUT
) -> tuple[int, dict, str]:
    """发一个 JSON 请求，返回 ``(status, payload, raw)``；4xx/5xx 也当正常返回读。

    Raises:
        urllib.error.URLError: 连不上（调用方翻成人话）。
    """
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = int(resp.status)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        status = int(exc.code)
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {"_body": payload}
    return status, payload, raw


def _explain_unreachable(exc: BaseException, base: str) -> None:
    _err(f"牧笛连不上（{base}）—— {type(exc).__name__}: {exc}")
    _hint(f"先确认牧笛服务在跑：curl -s {base}/api/v1/agents")
    _hint("地址不对就用 --endpoint http://host:port 指定；本次不做任何写入")


def cmd_verify(args: argparse.Namespace) -> int:
    """每个已注册 profile 端到端自测：目录回读 + uid 寻址投递核对 resolved_target。"""
    _head("身份端到端自测")
    accounts: list[tuple[str, str]] = []
    broken = 0
    for pid in _profiles():
        try:
            uid = _registered(pid)
        except identity.IdentityError as exc:
            broken += 1
            _err(f"{pid}: 身份文件不合格，跳过 —— {exc}")
            continue
        if uid:
            accounts.append((pid, uid))

    if not accounts:
        _err("没有已注册的 profile —— 先跑 --register")
        return 2
    _info(f"已注册 profile：{', '.join(f'{p}({u[:4]})' for p, u in accounts)}")
    if len(accounts) == 1:
        _warn("只有 1 个已注册 profile：拿不到「由对端投递」的 resolved_target，"
              "改用「自发送被拒」证明 uid 解析到自己（牧笛禁止自发送）")

    passed = 0
    failed = 0
    for pid, uid in accounts:
        base = _api_base(_endpoint_for(pid, args.endpoint))
        key = identity.agent_key(pid)
        if not base:
            _err(f"{pid}: 没有牧笛端点（--endpoint 或 deployment.flute.endpoint）")
            failed += 1
            continue

        # ① 目录回读：uid ⇒ 自己（真实 HTTP，服务端用 uid 查目录）
        try:
            status, payload, raw = _http_json("GET", f"{base}/agents/{uid}", token=key)
        except urllib.error.URLError as exc:
            _explain_unreachable(exc, base)
            return 2
        except OSError as exc:  # 例如超时
            _explain_unreachable(exc, base)
            return 2
        if status == 404:
            _err(f"{pid}: 牧笛不认识 uid {uid}（GET {base}/agents/{uid} ⇒ 404）")
            _hint("8765 上的牧笛可能还是旧版本：先按 runbook 切换牧笛，再重跑 --verify")
            failed += 1
            continue
        if status != 200:
            _err(f"{pid}: 目录回读失败 HTTP {status}：{' '.join(raw.split())[:200]}")
            failed += 1
            continue
        if str(payload.get("uid") or "").upper() != uid:
            _err(f"{pid}: 目录回读的 uid 不一致（服务端 {payload.get('uid')!r} / 本地 {uid}）")
            failed += 1
            continue
        print(f"✅ {pid}: 目录回读一致 uid={uid} handle={payload.get('handle')} "
              f"matched_by={payload.get('matched_by') or '(未标)'}")

        # ② 端到端投递：对端用 uid 发一条自测消息，响应回显 resolved_target
        peer = next(((q, u) for q, u in accounts if q != pid), None)
        if peer:
            peer_pid, _peer_uid = peer
            peer_base = _api_base(_endpoint_for(peer_pid, args.endpoint))
            peer_key = identity.agent_key(peer_pid)
            url = f"{peer_base}/messages/to"
            try:
                status, payload, raw = _http_json(
                    "POST", url,
                    body={"to": uid, "content": _probe_content(uid, _nonce()), "type": PROBE_TYPE},
                    token=peer_key,
                )
            except urllib.error.URLError as exc:
                _explain_unreachable(exc, peer_base)
                return 2
            except OSError as exc:
                _explain_unreachable(exc, peer_base)
                return 2
            resolved = str(payload.get("resolved_target") or "").upper()
            if status in (200, 201) and resolved == uid:
                print(f"✅ {pid}: 端到端投递成功（{peer_pid} → uid）"
                      f" resolved_target={resolved} == 自身 uid"
                      f"  message_id={payload.get('message_id')}")
                passed += 1
            elif status in (200, 201):
                _err(f"{pid}: 投递成功但 resolved_target={resolved or '(缺)'} ≠ 自身 uid {uid}")
                failed += 1
            else:
                _err(f"{pid}: 投递被拒 HTTP {status}：{' '.join(raw.split())[:200]}")
                failed += 1
            continue

        # ②' 单 profile：牧笛禁止自发送 ⇒ 用「400 自发送」当「uid 解析到自己」的判据
        try:
            status, payload, raw = _http_json(
                "POST", f"{base}/messages/to",
                body={"to": uid, "content": _probe_content(uid, _nonce()), "type": PROBE_TYPE},
                token=key,
            )
        except urllib.error.URLError as exc:
            _explain_unreachable(exc, base)
            return 2
        except OSError as exc:
            _explain_unreachable(exc, base)
            return 2
        message = str(payload.get("error") or raw)
        if status == 400 and "自己" in message:
            print(f"✅ {pid}: uid 解析到自己（自发送被拒 400 —— 解析失败会是 404）")
            passed += 1
        elif status == 404:
            _err(f"{pid}: 牧笛不认识 uid {uid}（404）—— 先切换牧笛版本")
            failed += 1
        else:
            _err(f"{pid}: 自测异常 HTTP {status}：{' '.join(message.split())[:200]}")
            failed += 1

    print()
    print(f"汇总：{passed} 通过 / {failed} 失败 / {broken} 文件不合格")
    if failed:
        return 1
    _ok("身份端到端可用（收到的自测消息可忽略）")
    return 0


# ══════════════════════════════════════════════════════════════════════
# --legacy-report
# ══════════════════════════════════════════════════════════════════════


def _flute_db_path() -> str:
    return paths.get_flute_db_path()


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {str(r[0]) for r in rows}


#: 别名命中判据（**精确**，不是子串）：
#:   · ``sender`` / ``to_name`` 逐字相等 —— 过渡期双写保留了旧值
#:   · 私聊频道 ``dm:<a>:<b>`` 的两个端点（按目录里的已知 id 切分）
#: 为什么不用 ``channel_id LIKE '%alias%'``：别名 ``muyangren`` 会把
#: ``shepherd:example-agent`` 的消息全算成它的命中（实测：整张表的量都记到 handle 头上）。
#: 也不能只用 ``LIKE 'dm:%:' || alias``：``probe-a`` 会匹配到 ``…:shepherd:probe-a``
#: 的尾巴。歧义只能靠「已知 id 集合」消解 —— 两个端点都必须是目录里的完整 id。


def _dm_endpoints(channel_id: str, known: set[str]) -> tuple[str, str] | None:
    """切分 ``dm:<a>:<b>``：两个端点都必须在 ``known`` 里（否则不算）。

    id 自身可以含 ``:``（``shepherd:<profile>``），所以按「已知 id + 冒号」试探，
    长 id 先试（``shepherd:x`` 要优先于 ``shepherd``）。
    """
    if not channel_id or not channel_id.startswith("dm:"):
        return None
    body = channel_id[len("dm:"):]
    for first in sorted(known, key=len, reverse=True):
        prefix = first + ":"
        if body.startswith(prefix):
            second = body[len(prefix):]
            if second and second in known:
                return first, second
    return None


def _known_ids(conn: sqlite3.Connection, tables: set[str], aliases: list[str]) -> set[str]:
    """目录里的全部 id：别名 + uid + 传输面 agent_id（切 dm 频道要用）。"""
    known = {a for a in aliases if a}
    for table, column in (
        ("agent_aliases", "alias"),
        ("agent_aliases", "uid"),
        ("agent_accounts", "uid"),
        ("flute_agents", "agent_id"),
    ):
        if table not in tables:
            continue
        try:
            rows = conn.execute(f"SELECT DISTINCT {column} FROM {table}").fetchall()
        except sqlite3.Error:
            continue
        known.update(str(r[0]) for r in rows if r and r[0])
    return known


def _window_message_count(conn: sqlite3.Connection, days: int) -> int:
    """窗口内的消息总量（用来判「0 命中」是真空还是没流量）。"""
    row = conn.execute(
        "SELECT COUNT(*) FROM flute_messages WHERE created_at >= datetime('now','localtime',?)",
        (f"-{days} days",),
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _collect_alias_stats(
    conn: sqlite3.Connection, aliases: list[str], known: set[str]
) -> dict[str, dict]:
    """一次扫表算齐每条别名：全期 / 30 天 / 7 天命中、最近命中、命中方、命中日期。

    一条消息里同一别名出现两次（自发送）只算 1 次（按「消息」计数）。
    """
    # 牧笛库的 created_at 是本地时间字符串（datetime('now','localtime')），
    # 这里刻意用同一口径的朴素时间做字符串比较（不是「漏了时区」）。
    now = datetime.now()  # noqa: DTZ005
    cutoff7 = (now - timedelta(days=ALIAS_WINDOW_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    cutoff30 = (now - timedelta(days=ALIAS_TREND_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    stats: dict[str, dict] = {
        alias: {
            "hits_7d": 0,
            "hits_30d": 0,
            "hits_all": 0,
            "last_30d": "",
            "last_all": "",
            "senders_30d": set(),
            "days": set(),
        }
        for alias in aliases
    }
    cursor = conn.execute(
        "SELECT sender, to_name, COALESCE(channel_id, '') AS channel_id,"
        "       COALESCE(created_at, '') AS created_at FROM flute_messages"
    )
    for sender, to_name, channel_id, created_at in cursor:
        endpoints = {e for e in (sender, to_name) if e}
        dm = _dm_endpoints(channel_id, known)
        if dm:
            endpoints.update(dm)
        if not endpoints:
            continue
        for endpoint in endpoints:
            entry = stats.get(endpoint)
            if entry is None:
                continue
            entry["hits_all"] += 1
            entry["last_all"] = max(entry["last_all"], created_at)
            if created_at >= cutoff30:
                entry["hits_30d"] += 1
                entry["last_30d"] = max(entry["last_30d"], created_at)
                if sender:
                    entry["senders_30d"].add(sender)
                entry["days"].add(created_at[:10])
                if created_at >= cutoff7:
                    entry["hits_7d"] += 1
    return stats


def _zero_hit_streak_days(hit_days: set[str], window: int = ALIAS_TREND_DAYS) -> int:
    """从今天往回数，连续多少天 0 命中（今天有命中 ⇒ 0）。"""
    today = date.today()  # noqa: DTZ011 - 与库里的 localtime 口径一致
    for back in range(window):
        if (today - timedelta(days=back)).strftime("%Y-%m-%d") in hit_days:
            return back
    return window


def cmd_legacy_report(_args: argparse.Namespace) -> int:
    """统计别名命中：旧 id 还在被谁用 + 「连续 N 天 0 命中才建议删」的判据。"""
    _head("别名命中报告")
    db_path = _flute_db_path()
    print(f"牧笛库：{db_path}")
    if not os.path.exists(db_path):
        _info("库不存在（本机没部署牧笛 / 还没初始化）⇒ 0 命中，无可删别名")
        return 0

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=HTTP_TIMEOUT)
    except sqlite3.Error as exc:
        _err(f"打不开牧笛库（只读）：{exc}")
        _hint("确认路径：SHEPHERD_FLUTE_DB 或默认 ~/.shepherd-flute/data/flute.db")
        return 2
    try:
        conn.row_factory = sqlite3.Row
        tables = _table_names(conn)
        if "agent_aliases" not in tables:
            _info("该库还没有身份表（agent_aliases 不存在）⇒ 牧笛仍是旧版本，别名口径不适用")
            _hint("服务端切换（migrate_identity.py）之后再来跑，才会统计出别名命中")
            return 0

        aliases = conn.execute(
            "SELECT alias, uid, COALESCE(note, '') AS note FROM agent_aliases ORDER BY alias"
        ).fetchall()
        if not aliases:
            _info("别名表为空（还没有存量 id / 旧 handle 登记）⇒ 0 命中，无可删别名")
            return 0

        total_messages = int(
            conn.execute("SELECT COUNT(*) FROM flute_messages").fetchone()[0] or 0
        )
        window_messages = _window_message_count(conn, ALIAS_WINDOW_DAYS)
        print(
            f"消息总量：{total_messages} 条；别名 {len(aliases)} 条；"
            f"近 {ALIAS_WINDOW_DAYS} 天消息：{window_messages} 条"
        )
        print()
        print(f"{'alias':<28} {'uid':<18} {'近7天':>6} {'近30天':>7} {'全期':>6}  "
              f"{'连续0命中':>9}  判断")
        print("-" * 110)

        alias_names = [str(row["alias"]) for row in aliases]
        known = _known_ids(conn, tables, alias_names)
        stats = _collect_alias_stats(conn, alias_names, known)

        retire = 0
        keep = 0
        lines: list[str] = []
        details: list[str] = []
        for row in aliases:
            alias = str(row["alias"])
            uid = str(row["uid"])
            entry = stats.get(alias, {})
            recent = int(entry.get("hits_7d", 0))
            trend = int(entry.get("hits_30d", 0))
            all_time = int(entry.get("hits_all", 0))
            senders30_set = sorted(entry.get("senders_30d") or ())
            senders30 = len(senders30_set)
            streak = _zero_hit_streak_days(entry.get("days") or set())
            deletable = recent == 0 and streak >= ALIAS_RETIRE_DAYS
            verdict = "✅ 可删别名" if deletable else "保留"
            if deletable:
                retire += 1
            else:
                keep += 1
                shown = ", ".join(senders30_set[:5]) or "（30 天内无发送方记录）"
                more = f" 等 {senders30} 个" if senders30 > 5 else ""
                details.append(f"·  {alias} 仍被这些发送方使用：{shown}{more}")
            print(f"{alias:<28} {uid:<18} {recent:>6} {trend:>7} {all_time:>6}  "
                  f"{streak:>7} 天  {verdict}")
            lines.append(
                json.dumps(
                    {
                        "alias": alias,
                        "uid": uid,
                        "hits_7d": recent,
                        "hits_30d": trend,
                        "hits_all": all_time,
                        "last_hit_30d": entry.get("last_30d", ""),
                        "last_hit_all": entry.get("last_all", ""),
                        "senders_30d": senders30,
                        "senders_30d_sample": senders30_set[:5],
                        "zero_hit_streak_days": streak,
                        "deletable": deletable,
                        "note": str(row["note"]),
                    },
                    ensure_ascii=False,
                )
            )

        print("-" * 110)
        for line in details:
            print(line)
        if details:
            print()
        print(f"汇总：可删 {retire} 条 / 保留 {keep} 条")
        print(
            f"判据：近 {ALIAS_WINDOW_DAYS} 天命中 0 次且连续 {ALIAS_RETIRE_DAYS} 天 0 命中"
            f" ⇒ 才建议删别名（真源 §八 步 4）"
        )
        if keep:
            _hint("「保留」= 窗口内还有命中，说明仍有对端只认旧 id —— 先查清是谁在用")
        if window_messages == 0:
            _warn(
                f"近 {ALIAS_WINDOW_DAYS} 天牧笛一条消息都没有 ⇒ 这里的「0 命中」"
                "只说明没流量，不能证明对端已切到 uid"
            )
            _hint("先确认对端都在跑且有正常收发，再回来看这份报告；别据此删别名")
        _hint("删之前核对目录：确认没有只认旧 id 的对端（GET /api/v1/agents 可列全量账号）")
        _hint("本条报告的机读副本：--legacy-report --json 输出 JSON 行")

        if _args.json:
            print()
            print("JSON:")
            for line in lines:
                print(line)
    except sqlite3.Error as exc:
        _err(f"读牧笛库失败：{exc}")
        _hint("库可能正被服务独占写；稍后重跑。本命令只读，不改任何数据")
        return 2
    finally:
        conn.close()
    return 0


# ══════════════════════════════════════════════════════════════════════
# --rollback
# ══════════════════════════════════════════════════════════════════════


def cmd_rollback(args: argparse.Namespace) -> int:
    """把 ``agent.json`` 改名成 ``agent.json.bak``（不删凭据）⇒ 客户端回落 legacy id。"""
    pid = args.rollback
    _head(f"身份回退 · {pid}")
    if pid not in _profiles():
        _err(f"没有这个 profile：{pid}")
        _hint(f"现有 profile：{', '.join(_profiles()) or '（空）'}")
        return 2
    path = identity.agent_json_path(pid)
    if not os.path.exists(path):
        _info(f"{pid} 未注册（没有 agent.json），无需回退")
        return 0

    backup = path + ".bak"
    if os.path.exists(backup):
        stamp = time.strftime("%Y%m%d-%H%M%S")
        older = f"{backup}.{stamp}"
        os.replace(backup, older)
        _info(f"上一份 {os.path.basename(backup)} 留档为 {os.path.basename(older)}（不删凭据）")

    os.replace(path, backup)
    os.chmod(backup, 0o600)
    _ok(f"已回退 {pid}：agent.json → agent.json.bak（凭据保留，未删除）")
    _info(f"客户端出站身份现在会是：{identity.agent_id(pid)}（回落 legacy id）")
    _info("重启网关生效：重启后所有出站消息用 legacy id，收件方靠别名表仍能找到你")
    _hint(f"恢复：mv {backup} {path} 后重启网关")
    return 0


# ══════════════════════════════════════════════════════════════════════
# 入口 · CLI
# ══════════════════════════════════════════════════════════════════════


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="identity_rollout.py",
        description="身份上线：check / register / verify / legacy-report / rollback（全部幂等）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "例：\n"
            "  PYTHONPATH=src python3 scripts/identity_rollout.py --check\n"
            "  PYTHONPATH=src python3 scripts/identity_rollout.py --register\n"
            "  PYTHONPATH=src python3 scripts/identity_rollout.py --verify\n"
            "  PYTHONPATH=src python3 scripts/identity_rollout.py --legacy-report\n"
            "  PYTHONPATH=src python3 scripts/identity_rollout.py --rollback <profile>\n"
        ),
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="列出每个 profile 的身份与权限 + 汇总")
    group.add_argument("--register", action="store_true", help="给未注册的 profile 逐个注册")
    group.add_argument("--verify", action="store_true", help="端到端自测（真实调牧笛）")
    group.add_argument("--legacy-report", action="store_true", help="别名命中统计 + 可删判断")
    group.add_argument("--rollback", metavar="PROFILE", help="回退某个 profile（改名为 .bak）")
    parser.add_argument("--endpoint", default="", help="牧笛端点覆盖（默认读 profile 配置）")
    parser.add_argument("--json", action="store_true", help="--legacy-report 追加机读 JSON 行")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.check:
            return cmd_check(args)
        if args.register:
            return cmd_register(args)
        if args.verify:
            return cmd_verify(args)
        if args.legacy_report:
            return cmd_legacy_report(args)
        if args.rollback:
            return cmd_rollback(args)
    except identity.IdentityError as exc:
        _err(f"身份层报错：{exc}")
        _hint("修好 agent.json / 配置后重跑；不静默降级")
        return 2
    except KeyboardInterrupt:
        print()
        _warn("已中断（已写入的 agent.json 不受影响）")
        return 130
    except Exception as exc:  # noqa: BLE001 - CLI 边界：不抛 traceback 给人看
        _err(f"执行出错：{type(exc).__name__}: {exc}")
        _hint("先 --check 看身份状态；再确认牧笛服务与 $SHEPHERD_HOME 是否指对")
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
