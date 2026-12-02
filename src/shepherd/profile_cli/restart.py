"""``shepherd profile restart`` —— 重启该 profile 的网关单元，并**等它就绪**.

设计依据：``docs/design/configuration.md`` §2.2「`restart` 与就绪判定」。

三条硬规则（照设计原文，不另立判据）：

1. **默认拒绝自重启** —— ``SHEPHERD_PROFILE`` 指向自己时一律拒绝；``--allow-self``
   之外还要**人类在终端**（TTY）。理由：重启自己会把「正在回答的这条消息」掐断，
   调用方拿不到任何结论。
2. **就绪不是 ``active``** —— 就绪 = 单元 active **且** 该 profile 的
   ``gateway.ready.json`` 的 ``updated_at`` 晚于重启时刻。只看 ``is-active`` 会把
   「刚拉起、平台还没连上」当成就绪。
   ⚠️ 另外要求 ``ready: true``：网关在 **pending 阶段**也会重写标记（``updated_at``
   一样会变新），只比时间戳会把「启动中」判成「已就绪」—— 两个判据缺一不可。
3. **一号多 profile 时拒绝盲重启** —— 同一单元若服务多个身份，必须显式 ``--unit``。

单元名走 :func:`shepherd.deploy.service_unit.resolve_unit_name`（单一真源），
CLI 不另拼。

退出码：``0`` 就绪 / ``2`` 配置错（不重试：profile 不存在、单元不存在、权限拒绝）/
``4`` 起不来（已重启但超时未就绪，附 journal 末尾 20 行）。

Design: docs/design/configuration.md
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time

from ..deploy.service_unit import resolve_unit_name
from . import filesystem as fs

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_NOT_READY = 4

#: 就绪轮询间隔（秒）· Readiness poll interval.
POLL_INTERVAL = 0.5

#: 超时后打印的日志行数 · Journal lines printed on timeout.
JOURNAL_TAIL_LINES = 20

#: 默认等待上限（秒）· Default readiness deadline.
DEFAULT_TIMEOUT = 15.0


# ── 入口 · Entry point ──────────────────────────────────────────────────


def run(args) -> int:
    """执行 ``profile restart`` · Run the restart + readiness wait."""
    base_dir = os.path.expanduser(args.base_dir)
    profile_id = _resolve_profile(args)
    if profile_id is None:
        return _refuse("无法确定 profile：给 ``<id>``，或设置 ``SHEPHERD_PROFILE``")
    if not fs.profile_exists(profile_id, base_dir):
        return _refuse(
            f"Profile '{profile_id}' 不存在（{fs.config_path(profile_id, base_dir)} 缺失）"
        )

    # ① 自重启闸（默认拒绝；--allow-self 另需 TTY）
    operator = (os.environ.get("SHEPHERD_PROFILE") or "").strip()
    if operator and operator == profile_id:
        if not getattr(args, "allow_self", False):
            return _refuse(
                "默认拒绝自重启（会把正在回答的这条消息掐断，调用方拿不到结论）；"
                "确需重启自己请用 ``--allow-self``，并需人类在终端"
            )
        if not _is_tty():
            return _refuse("``--allow-self`` 需要人类在终端（TTY）：无人值守调用不得重启自己")

    # ② 单元名：走单真源；一号多身份 ⇒ 拒绝盲重启
    unit = (getattr(args, "unit", None) or "").strip()
    if not unit:
        unit, note = resolve_unit_name(profile_id, base_dir)
        if note:
            print(note, file=sys.stderr)
        sharing = _profiles_sharing_unit(base_dir, unit)
        if len(sharing) > 1:
            print(
                f"✗ 拒绝盲重启：单元 {unit} 同时服务 {len(sharing)} 个 profile"
                f"（{', '.join(sharing)}）",
                file=sys.stderr,
            )
            print(
                f"  请显式指定单元：shepherd profile restart {profile_id} --unit {unit}",
                file=sys.stderr,
            )
            return EXIT_CONFIG

    if shutil.which("systemctl") is None:
        return _refuse("本机没有 systemctl ⇒ 无法重启（非 systemd 部署）")

    state = _unit_load_state(unit)
    if state == "not-found":
        return _refuse(
            f"单元不存在：{unit} ⇒ 先安装（python -m shepherd.deploy.service_unit install …）"
        )

    # ③ 重启 + 等就绪
    restart_ts = time.time()
    result = _systemctl("restart", unit)
    if result.returncode != 0:
        print(f"✗ systemctl restart {unit} 失败（rc={result.returncode}）", file=sys.stderr)
        detail = (result.stderr or "").strip()
        if detail:
            print(detail, file=sys.stderr)
        _print_journal(unit)
        return EXIT_NOT_READY

    timeout = float(getattr(args, "timeout", DEFAULT_TIMEOUT) or 0.0)
    deadline = restart_ts + max(0.0, timeout)
    while True:
        if _unit_active(unit) and _marker_ready(base_dir, profile_id, restart_ts):
            elapsed = time.time() - restart_ts
            print(f"✓ {unit} 已就绪（profile {profile_id}，重启耗时 {elapsed:.1f}s）")
            return EXIT_OK
        if time.time() >= deadline:
            break
        time.sleep(POLL_INTERVAL)

    print(
        f"✗ {timeout:g}s 内未就绪（单元 {unit} active={_unit_active(unit)}）",
        file=sys.stderr,
    )
    marker = _read_marker(base_dir, profile_id)
    if marker:
        platforms = marker.get("platforms") or {}
        states = ", ".join(f"{name}={state}" for name, state in platforms.items())
        print(f"  最后的就绪标记：ready={marker.get('ready')} {states}".rstrip(), file=sys.stderr)
    else:
        print("  没有就绪标记文件（网关可能根本没起来）", file=sys.stderr)
    _print_journal(unit)
    return EXIT_NOT_READY


def _resolve_profile(args) -> str | None:
    explicit = (getattr(args, "id", None) or "").strip()
    if explicit:
        return explicit
    env = (os.environ.get("SHEPHERD_PROFILE") or "").strip()
    return env or None


def _is_tty() -> bool:
    """当前进程是否连着终端（「人类在终端」的判据）· Is stdin a TTY?"""
    try:
        return bool(sys.stdin.isatty())
    except Exception:  # noqa: BLE001 - 取不到就当不是终端（fail-closed）
        return False


def _refuse(message: str) -> int:
    print(f"✗ {message}", file=sys.stderr)
    return EXIT_CONFIG


# ── 单元探测 · Unit probing（唯一 systemctl 出口，便于测试）─────────────


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    """``systemctl --user <args>``（不抛：rc 交给调用方判）."""
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _unit_load_state(unit: str) -> str:
    """单元装载状态（``loaded`` / ``not-found`` / … ；读不到 ⇒ ``""``）."""
    try:
        result = _systemctl("show", "--property=LoadState", "--value", unit)
    except OSError:  # pragma: no cover - systemctl 存在性已单独判过
        return ""
    if result.returncode != 0:
        return ""
    return (result.stdout or "").strip()


def _unit_active(unit: str) -> bool:
    """单元是否 active（``is-active --quiet`` 的 rc）· Is the unit active?"""
    try:
        result = _systemctl("is-active", "--quiet", unit)
    except OSError:  # pragma: no cover
        return False
    return result.returncode == 0


def _print_journal(unit: str) -> None:
    """打印 journal 末 ``JOURNAL_TAIL_LINES`` 行 · Dump the journal tail."""
    try:
        result = subprocess.run(
            [
                "journalctl",
                "--user",
                "-u",
                unit,
                "-n",
                str(JOURNAL_TAIL_LINES),
                "--no-pager",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        print("  （journalctl 不可用，取不到日志）", file=sys.stderr)
        return
    output = (result.stdout or "").strip() or (result.stderr or "").strip()
    print(f"  ── journal 末 {JOURNAL_TAIL_LINES} 行（{unit}）──", file=sys.stderr)
    if not output:
        print("  （无输出）", file=sys.stderr)
        return
    for line in output.splitlines()[-JOURNAL_TAIL_LINES:]:
        print(f"  {line}", file=sys.stderr)


def _profiles_sharing_unit(base_dir: str, unit: str) -> list[str]:
    """同一单元名下派生出该单元的全部 profile（>1 ⇒ 一号多身份）."""
    root = fs.profiles_root(base_dir)
    if not root.is_dir():
        return []
    sharing: list[str] = []
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if not entry.is_dir():
            continue
        if not (entry / fs.PROFILE_CONFIG_NAME).is_file():
            continue
        derived, _note = resolve_unit_name(entry.name, base_dir)
        if derived == unit:
            sharing.append(entry.name)
    return sharing


# ── 就绪判定 · Readiness ────────────────────────────────────────────────


def _read_marker(base_dir: str, profile_id: str) -> dict | None:
    """读 ``profiles/<id>/gateway.ready.json``；缺失 / 坏的 ⇒ ``None``（不抛）."""
    path = os.path.join(base_dir, "profiles", profile_id, "gateway.ready.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    return state if isinstance(state, dict) else None


def _marker_ready(base_dir: str, profile_id: str, after_ts: float) -> bool:
    """就绪标记是否**本次重启之后**写的、且状态为就绪 · Fresh + ready marker.

    两条都过才算（见模块头注释第 2 条）：``updated_at > after_ts`` **且** ``ready: true``。
    """
    state = _read_marker(base_dir, profile_id)
    if state is None:
        return False
    try:
        updated_at = float(state.get("updated_at") or 0.0)
    except (TypeError, ValueError):
        return False
    return updated_at > after_ts and state.get("ready") is True


__all__ = ["EXIT_CONFIG", "EXIT_NOT_READY", "EXIT_OK", "run"]
