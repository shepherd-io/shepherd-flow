"""``shepherd profile restart`` —— 重启该 profile 的网关单元，并**等它就绪**.

设计依据：``docs/design/configuration.md`` §2.2「`restart` 与就绪判定」。

四条硬规则（照设计原文，不另立判据）：

1. **权限走四档矩阵**（判据在 :mod:`profile_cli.operator`，与 ``set`` **共用同一套**）：
   ``human``（终端无身份）与 ``admin``（``platform-admin`` 且 cgroup 证明通过）可以重启
   任何 profile；``admin`` 跨 profile 需 ``--allow-other --reason`` 并写 ``audit.db``
   （**不再要求 TTY**）；``agent``（其余已声明身份）重启**自己或别人**一律拒绝 ——
   自重启会把「正在回答的这一条消息」挟断，调用方拿不到任何结论；``anonymous`` 一律拒绝。
2. **就绪不是 ``active``** —— 就绪 = 单元 active **且** 该 profile 的
   ``gateway.ready.json`` 的 ``updated_at`` 晚于重启时刻。只看 ``is-active`` 会把
   「刚拉起、平台还没连上」当成就绪。
   ⚠️ 另外要求 ``ready: true``：网关在 **pending 阶段**也会重写标记（``updated_at``
   一样会变新），只比时间戳会把「启动中」判成「已就绪」—— 两个判据缺一不可。
3. **一号多 profile 时拒绝盲重启** —— 同一单元若服务多个身份，必须显式 ``--unit``。

单元名走 :func:`shepherd.deploy.service_unit.resolve_unit_candidates`（单一真源）
—— 它返回的是**候选表**（``shepherd-listener`` / ``shepherd-<p>-gateway`` /
``shepherd-<p>``），本命令按顺序去 ``systemctl --user list-unit-files`` **探测**，
命中即用。为什么不拿规范名去猜：线上六个网关单元是历史命名
``shepherd-<p>-gateway.service``，只认规范名会让除管理员外全部误报「单元不存在」
（2026-12 事故）。三个候选都不命中才报「单元不存在」，并把探测过的名字列出来。

退出码：``0`` 就绪 / ``2`` 配置错或权限拒绝（不重试：profile 不存在、单元不存在、
非管理员操作）/ ``3`` 身份证不出来 / ``4`` 起不来（已重启但超时未就绪，附 journal
末尾 20 行）。

Design: docs/design/configuration.md
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time

from .. import profile_files as fs
from ..deploy.service_unit import resolve_unit_candidates
from .operator import (
    EXIT_IDENTITY_UNKNOWN,
    judge,
    platform_admin_hint,
    record_admin_action,
    resolve_operator,
)
from .operator import is_tty as _operator_is_tty

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_IDENTITY = EXIT_IDENTITY_UNKNOWN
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
    base_dir = str(fs.resolve_home(getattr(args, "base_dir", None)))
    profile_id = _resolve_profile(args)
    if profile_id is None:
        return _refuse("无法确定 profile：给 ``<id>``，或设置 ``SHEPHERD_PROFILE``")
    if not fs.profile_exists(profile_id, base_dir):
        return _refuse(
            f"Profile '{profile_id}' 不存在（{fs.config_path(profile_id, base_dir)} 缺失）"
        )

    # ① 权限闸（四档矩阵；判据在 operator.py，与 set 共用）
    operator = resolve_operator(base_dir, tty=_is_tty())
    decision = judge(
        operator,
        profile_id,
        action="restart",
        allow_other=bool(getattr(args, "allow_other", False)),
        reason=(getattr(args, "reason", "") or "").strip(),
        admin_hint=platform_admin_hint(base_dir, exclude=operator.profile),
    )
    if not decision.allowed:
        return _refuse(decision.reason, code=decision.exit_code)

    # ② 单元名：走单真源的**候选表** + 探测；一号多身份 ⇒ 拒绝盲重启
    if shutil.which("systemctl") is None:
        return _refuse("本机没有 systemctl ⇒ 无法重启（非 systemd 部署）")

    unit = (getattr(args, "unit", None) or "").strip()
    if not unit:
        candidates, note = resolve_unit_candidates(profile_id, base_dir)
        if note:
            print(note, file=sys.stderr)
        unit = _probe_unit(candidates)
        if unit is None:
            return _refuse(
                "单元不存在：探测过 "
                + " / ".join(candidates)
                + " 均未找到 ⇒ 先安装（python -m shepherd.deploy.service_unit install …）"
            )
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

    state = _unit_load_state(unit)
    if state == "not-found":
        return _refuse(
            f"单元不存在：{unit} ⇒ 先安装（python -m shepherd.deploy.service_unit install …）"
        )

    # ③ 管理员重启要留痕：跨 profile 的（decision.audit），以及**显式 --unit 指到别人单元**
    #    的那种（判定的「自己/别人」按 --unit 之前的 profile 算，这里补上单元层面的越界）。
    target_candidates, _note = resolve_unit_candidates(profile_id, base_dir)
    foreign_unit = bool(getattr(args, "unit", None)) and unit not in target_candidates
    if decision.audit or (operator.is_admin and foreign_unit):
        record_admin_action(
            operator,
            tool_name="profile.restart",
            target=unit,
            keys=unit,
            reason=(getattr(args, "reason", "") or "").strip(),
            category="profile_restart",
            target_class="profile_restart",
        )

    # ④ 重启 + 等就绪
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
    return _operator_is_tty()


def _refuse(message: str, code: int = EXIT_CONFIG) -> int:
    print(f"✗ {message}", file=sys.stderr)
    return code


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


def _unit_in_unit_files(unit: str) -> bool | None:
    """``systemctl --user list-unit-files <unit>`` 里是否列出该单元。

    ``True`` 在 / ``False`` 不在 / ``None`` **探测不到结论**（systemctl 执行异常、
    rc 既不是 0 也不是 1）—— ``None`` 绝不当成「不存在」：把探测失败说成「单元不存在」
    会让运维去装一个其实存在的单元。
    """
    try:
        result = _systemctl("list-unit-files", unit)
    except OSError:  # pragma: no cover - systemctl 存在性已单独判过
        return None
    if result.returncode == 1:
        return False
    if result.returncode != 0:
        return None
    for raw in (result.stdout or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("UNIT FILE") or line.startswith("unit files listed"):
            continue
        fields = line.split()
        if fields and fields[0] == unit:
            return True
    return False


def _probe_unit(candidates: list[str]) -> str | None:
    """按候选表顺序**探测**线上单元名（命中即用）；都不命中 ⇒ ``None``。

    不是「猜命名规则」：每个名字都去 systemd 的真实单元表里问一遍。候选都不在才报
    「单元不存在」，调用方把探测过的名字列进报错。

    两种边界：
      - 命中多个（历史命名与新命名并存）⇒ 用最靠前的，并提示先停用另一个（双连风险）
      - 全部**探测不到结论**（systemctl 异常）⇒ 用候选表第一个继续 —— 不假装不存在，
        让 ``restart`` 的失败路径去取证（那条路径会打 journal 与 rc）
    """
    found: list[str] = []
    inconclusive = False
    for name in candidates:
        verdict = _unit_in_unit_files(name)
        if verdict is None:
            inconclusive = True
            continue
        if verdict:
            found.append(name)
    if found:
        if len(found) > 1:
            print(
                f"提示: 同一身份存在多个候选单元（{' / '.join(found)}）⇒ 用 {found[0]}；"
                "另一个若也 enabled 请先停用（双连风险：同一飞书 App 被连两次）",
                file=sys.stderr,
            )
        return found[0]
    if inconclusive:
        print(
            f"提示: 探测不到单元表（systemctl 异常）⇒ 按首选名 {candidates[0]} 继续；"
            "若随后报不存在，请先确认 user systemd 可用",
            file=sys.stderr,
        )
        return candidates[0]
    return None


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
    """哪些 profile 的**实际单元**会是这个单元（>1 ⇒ 一号多身份）.

    判据按**探测结果**而不是「候选表里有没有这个名字」：多个 ``platform-admin``
    会共享实例级历史候选 ``shepherd-listener.service``，但各自跑在自己的单元上
    （``shepherd-<p>.service``）时，它们并不共享这个单元 —— 旧判据把这种情况误判成
    「一个单元服务两个身份」并拒绝盲重启（issue #104）。

    对每个候选表里含该单元的 profile：
      - 更靠前的候选若在 systemd 单元表里**存在** ⇒ 该 profile 会解析到那个更早的候选，
        不算共享（例如第二个管理员已有自己的 ``shepherd-<p>.service``）；
      - 没有更早候选可用 ⇒ 它真的会落到这个单元上，算共享。

    真正的共享（两个 profile 都会解析到同一个单元，例如都只剩 listener 可用）仍
    返回 >1，调用方继续要求显式 ``--unit``。
    """
    root = fs.profiles_root(base_dir)
    if not root.is_dir():
        return []
    sharing: list[str] = []
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if not entry.is_dir():
            continue
        if not (entry / fs.PROFILE_CONFIG_NAME).is_file():
            continue
        candidates, _note = resolve_unit_candidates(entry.name, base_dir)
        if unit not in candidates:
            continue
        present = [name for name in candidates if _unit_in_unit_files(name) is True]
        resolves_to = present[0] if present else candidates[0]
        if resolves_to == unit:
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


__all__ = ["EXIT_CONFIG", "EXIT_IDENTITY", "EXIT_NOT_READY", "EXIT_OK", "run"]
