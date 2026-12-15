"""操作者身份解析 · Operator identity = profile 声称 + cgroup 单元证明.

设计依据：``docs/design/configuration.md`` §2.4（权限边界）。

为什么要有这个模块
    ``set`` 与 ``restart`` 必须用**同一套**身份判据。2026-12 之前两处各写一套，判据就
    漂成了「``set`` 要 TTY、``restart`` 干脆不看目标是谁」—— 一只普通羊能重启另一只的网关，
    普通羊能改自己（自重启会把「正在回答的这一回合」挟断）。判据收在这一处，两个命令
    只消费结论。

身份 = 声称 + 证明（两道都要）
    只看 ``$SHEPHERD_PROFILE`` 等于没有闸：任何进程 ``export SHEPHERD_PROFILE=<某个管理员>``
    就能冒充管理员。所以 ``platform-admin`` 必须同时满足：

      1. 该 profile 的 ``profile.yaml`` **显式**声明 ``role: platform-admin``；
      2. ``$SHEPHERD_PROFILE`` 声称的身份，与 **``/proc/self/cgroup`` 证明的实际单元**
         一致（单元名 ∈ :func:`shepherd.deploy.service_unit.resolve_unit_candidates` 的
         候选表 —— 规范名与历史 ``-gateway`` 形态都认）。

    任一条不成立 ⇒ **fail-closed**：按 ``agent`` 对待，并打印**具体原因**（读不到 cgroup /
    单元不符 / role 读不到），不静默降级。容器或非 systemd 环境里天然读不到 cgroup ⇒
    同样 fail-closed，但报文要说清「本环境无法证明身份」，而不是假装它是普通羊。

四档（用户 2026-12-03 裁定，见 ``docs/ADR.md``）
    - ``human``     —— 无 ``SHEPHERD_PROFILE`` 且有 TTY：改自己 / 改别人 / 重启自己 /
      重启别人一律放行（凭据类键仍由 schema 的 ``none`` 档拦）。
    - ``admin``     —— ``role: platform-admin`` 且单元证明通过：改自己 / 重启自己放行；
      跨 profile 要 ``--allow-other --reason``（**不再要求 TTY**）并写 ``audit.db``。
    - ``agent``     —— 其余已声明身份：改自己 / 改别人 / 重启任何人**一律拒绝**，报文
      提示「请让管理员 <id> 执行，或人类在终端操作」。
    - ``anonymous`` —— 无 TTY 且无身份：一切拒绝。

`skill-admin` 不在此列（它不是实例管理员）：它走 ``agent`` 档，跨 profile 一律拒绝。
将来若真要给，走**显式白名单**，不要按 role 前缀匹配。

退出码 · Exit codes
    ``0`` 成功 / ``2`` 配置或权限拒绝 / ``3`` 身份无法确定（声称了身份但证不出来；
    也用于「目标 profile 不存在」—— 都是「定不出是谁」）。

Design: docs/design/configuration.md · docs/ADR.md
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

from ..deploy.service_unit import resolve_unit_candidates
from ..security.roles import ROLE_PLATFORM_ADMIN, ROLE_STANDARD, read_declared_role_at

#: 操作者档位 · Operator tiers（判据的四个取值，见模块头）
KIND_HUMAN = "human"
KIND_ADMIN = "admin"
KIND_AGENT = "agent"
KIND_ANONYMOUS = "anonymous"

#: 退出码 · Exit codes（与 ``set`` / ``restart`` 共用同一套语义）
EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_IDENTITY_UNKNOWN = 3

#: 证明身份用的进程事实 · Where「这个进程属于哪个单元」写在文件系统上
CGROUP_PATH = "/proc/self/cgroup"

#: 动作类别 → 报文里的动词 · Verbs used in refusal messages
#: (改自己 / 改别人 / 匿名) —— 三个位置语法不同，硬拼一个词会写出病句。
_VERBS = {
    "set": ("改自己的配置", "改别人的配置", "写配置"),
    "restart": ("重启自己", "重启别人的 profile", "重启 profile"),
}


# ── 数据结构 · Data shapes ──────────────────────────────────────────────


@dataclass(frozen=True)
class Operator:
    """一次调用里的操作者 · Who is calling, and how well is that proven."""

    kind: str
    #: 声称（且被当作）的 profile 身份；human / anonymous ⇒ 空串
    profile: str = ""
    #: ``profile.yaml`` 声明的 role；未声明 / 读不到 ⇒ 空串
    role: str = ""
    #: ``/proc/self/cgroup`` 证明的实际单元；读不到 ⇒ 空串
    unit: str = ""
    #: 声称的身份是否**被 cgroup 证明**（单元名 ∈ 候选表）
    proven: bool = False
    #: 人话：为什么是这个档 / 为什么证不出来（拒绝时原样打印）
    detail: str = ""

    @property
    def is_human(self) -> bool:
        return self.kind == KIND_HUMAN

    @property
    def is_admin(self) -> bool:
        return self.kind == KIND_ADMIN

    @property
    def is_agent(self) -> bool:
        return self.kind == KIND_AGENT

    @property
    def identity_unknown(self) -> bool:
        """声称了身份但证不出来 · Claimed an identity that cgroup cannot back up."""
        return bool(self.profile) and not self.proven

    @property
    def role_or_standard(self) -> str:
        return self.role or ROLE_STANDARD


@dataclass(frozen=True)
class Decision:
    """一次权限判定的结论 · Verdict of one gate check."""

    allowed: bool
    reason: str = ""
    #: 是否必须写 ``audit.db``（admin 的跨 profile 操作）
    audit: bool = False
    exit_code: int = EXIT_OK


# ── 进程事实 · cgroup 证明 ─────────────────────────────────────────────


def is_tty() -> bool:
    """当前进程是否连着终端（「人类在终端」的判据）· Is stdin a TTY?"""
    try:
        return bool(sys.stdin.isatty())
    except Exception:  # noqa: BLE001 - 取不到就当不是终端（fail-closed）
        return False


def cgroup_text() -> str | None:
    """读 ``/proc/self/cgroup``；读不到 ⇒ ``None``（不抛）· Raw cgroup text or None."""
    try:
        with open(CGROUP_PATH, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def unit_from_cgroup(text: str | None) -> str:
    """从 cgroup 文本取**末段单元名** · Unit name from ``/proc/self/cgroup``.

    cgroup v2（本仓库的部署形态）只有一行 ``0::/user.slice/.../shepherd-listener.service``；
    cgroup v1 有多行（``1:name=systemd:/user.slice/.../x.service``），同一套取法也成立。
    ``0::`` 行优先：v1/v2 混挂时它是 v2 统一层级，比某个控制器的挂载点更接近「进程单元」。
    取不到 ⇒ 空串（调用方按「本环境无法证明身份」处置，绝不猜）。
    """
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    unified = [line for line in lines if line.startswith("0::")]
    for line in unified + lines:
        fields = line.split(":", 2)
        if len(fields) != 3:
            continue
        path = fields[2].strip().rstrip("/")
        if not path:
            continue
        name = path.rsplit("/", 1)[-1]
        if name:
            return name
    return ""


def _prove_unit(profile: str, text: str | None, candidates: list[str]) -> tuple[str, str | None]:
    """证明「这个进程跑在该身份的单元里」⇒ ``(单元名, 失败原因 | None)``."""
    unit = unit_from_cgroup(text)
    if not unit:
        return "", (
            "读不到 /proc/self/cgroup ⇒ 本环境无法证明身份"
            "（容器 / 非 systemd 进程拿不到单元名：不是「身份一定错」，是「证不出来」）"
        )
    if unit not in candidates:
        return unit, (
            f"单元不符：实际进程在 {unit}，而 {profile} 的单元候选表是 "
            f"{' / '.join(candidates)}"
        )
    return unit, None


# ── 分子 · Resolve ─────────────────────────────────────────────────────


def resolve_operator(
    shepherd_home: str,
    *,
    tty: bool | None = None,
    cgroup: str | None = None,
    environ: dict | None = None,
) -> Operator:
    """解析操作者档位 · Resolve the operator tier（``set`` / ``restart`` 共用）.

    参数全部可注入（``tty`` / ``cgroup`` / ``environ``）—— 判据必须能在**不碰真机**
    的前提下被测试钉住：``cgroup`` 传文本即模拟某个单元，传 ``None`` 才去读
    ``/proc/self/cgroup``（读不到 ⇒ 按未证明处置）。
    """
    home = os.path.expanduser(shepherd_home)
    env = os.environ if environ is None else environ
    claimed = (env.get("SHEPHERD_PROFILE") or "").strip()
    interactive = is_tty() if tty is None else bool(tty)

    # ① 无声称身份：终端 ⇒ human；非终端 ⇒ 匿名
    if not claimed:
        if interactive:
            return Operator(
                kind=KIND_HUMAN,
                detail="交互式终端且未声明 SHEPHERD_PROFILE ⇒ human（改自己 / 改别人都放行）",
            )
        return Operator(
            kind=KIND_ANONYMOUS,
            detail="无 TTY 且未声明 SHEPHERD_PROFILE",
        )

    # ② 有声称身份：role（配置文件说了什么）+ 单元（进程实际在哪）
    config_path = os.path.join(home, "profiles", claimed, "profile.yaml")
    role = read_declared_role_at(config_path)
    candidates, note = resolve_unit_candidates(claimed, home)
    text = cgroup_text() if cgroup is None else cgroup
    unit, problem = _prove_unit(claimed, text, candidates)
    proven = problem is None

    parts: list[str] = []
    if proven:
        parts.append(
            f"身份已证明：单元 {unit} ∈ 候选表（{' / '.join(candidates)}）"
        )
    else:
        parts.append(problem or "")

    if role is None:
        parts.append(f"role 读不到：{config_path} 未声明合法 role ⇒ 按 {ROLE_STANDARD} 处置")
    elif role != ROLE_PLATFORM_ADMIN:
        parts.append(f"role={role}（不是 platform-admin ⇒ 不享受实例管理权）")
    elif proven:
        parts.append("role=platform-admin")
    else:
        parts.append("role=platform-admin 但身份未被证明 ⇒ 不承认管理员权限")
    if note:
        parts.append(note)
    detail = "；".join(part for part in parts if part)

    # ③ 只有「声明了 platform-admin」**且**证明通过才是 admin
    if role == ROLE_PLATFORM_ADMIN and proven:
        return Operator(
            kind=KIND_ADMIN,
            profile=claimed,
            role=role,
            unit=unit,
            proven=True,
            detail=detail,
        )
    return Operator(
        kind=KIND_AGENT,
        profile=claimed,
        role=role or "",
        unit=unit,
        proven=proven,
        detail=detail,
    )


def platform_admin_profiles(shepherd_home: str) -> list[str]:
    """显式声明 ``platform-admin`` 的 profile（按名排序）· Declared platform admins."""
    home = os.path.expanduser(shepherd_home)
    root = os.path.join(home, "profiles")
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return []
    admins: list[str] = []
    for entry in entries:
        config_path = os.path.join(root, entry, "profile.yaml")
        if not os.path.isfile(config_path):
            continue
        if read_declared_role_at(config_path) == ROLE_PLATFORM_ADMIN:
            admins.append(entry)
    return admins


def platform_admin_hint(shepherd_home: str, *, exclude: str = "") -> str:
    """拒绝报文里的「交给谁」· Who to hand the operation to.

    必须点名一个**真实存在**的 admin，否则「交给管理员」是一句没人接的话。
    多个 admin 时按名排序取第一个**不是调用者自己**的（``exclude``）——
    让被拒的 agent 去找自己毫无意义，且加/删 profile 不会让提示随机漂移；
    一个都没声明、或只有调用者自己声明了 ⇒ 如实说「平台管理员」（不编 id）。
    """
    admins = platform_admin_profiles(shepherd_home)
    eligible = [name for name in admins if name != exclude]
    if eligible:
        return f"请让管理员 {eligible[0]} 执行，或人类在终端操作"
    return "请让管理员（平台管理员）执行，或人类在终端操作"


# ── 判定 · Judge ───────────────────────────────────────────────────────


def judge(
    operator: Operator,
    target_profile: str,
    *,
    action: str,
    allow_other: bool = False,
    reason: str = "",
    admin_hint: str = "请让管理员执行，或人类在终端操作",
) -> Decision:
    """按四档矩阵判定「这次能不能做」· Apply the permission matrix.

    ``action`` 只影响报文动词（``set`` → 改配置 / ``restart`` → 重启），
    矩阵本身两条命令**完全一致** —— 这正是本模块存在的理由。
    """
    verb_self, verb_cross, verb_generic = _VERBS.get(action, (action, action, action))
    cross = operator.profile != target_profile

    if operator.kind == KIND_ANONYMOUS:
        return Decision(
            allowed=False,
            reason=(
                f"无法确定操作者身份：{operator.detail} ⇒ {verb_generic}不接受匿名调用"
                "（非终端调用必须设置 ``SHEPHERD_PROFILE``）"
            ),
            exit_code=EXIT_REFUSED,
        )

    if operator.is_human:
        return Decision(allowed=True)

    is_self = not cross
    prefix = ""
    exit_code = EXIT_REFUSED
    if operator.identity_unknown:
        # 声称的身份证不出来 ⇒ 拒绝，并把**为什么**写在最前面（不静默降级）
        prefix = f"身份无法证明（按 agent 对待）：{operator.detail}\n        ⇒ "
        exit_code = EXIT_IDENTITY_UNKNOWN

    if operator.is_admin:
        if is_self:
            return Decision(allowed=True)
        if not allow_other:
            return Decision(
                allowed=False,
                reason=(
                    f"跨 profile {verb_generic}需要 ``--allow-other --reason \"…\"``"
                    f"（当前身份 {operator.profile}，目标 {target_profile}）"
                ),
                exit_code=EXIT_REFUSED,
            )
        if not (reason or "").strip():
            return Decision(
                allowed=False,
                reason=(
                    f"跨 profile {verb_generic}必须给出 ``--reason``"
                    "（一句话说明为什么动别人的实例；会写进 audit.db）"
                ),
                exit_code=EXIT_REFUSED,
            )
        return Decision(allowed=True, audit=True)

    # agent：改自己 / 改别人 / 重启任何人 一律拒绝
    offender = _offender_label(operator)
    if is_self:
        body = (
            f"{offender}不得{verb_self}"
            f"—— 自改 / 自重启会把正在回答的这一回合挟断。{admin_hint}"
        )
    else:
        body = (
            f"{offender}不得{verb_cross}"
            f"（目标 {target_profile}）。{admin_hint}"
        )
    return Decision(allowed=False, reason=prefix + body, exit_code=exit_code)


def _offender_label(operator: Operator) -> str:
    """报文里的「你是谁、凭什么被拒」· How to name the refused caller.

    「声称是管理员但证不出来」不能写成「非管理员（… role=platform-admin）」——
    同一句里既否定又标注 admin，读起来自相矛盾；这里改成直说「声称 X 但未被证明」。
    """
    if operator.identity_unknown and operator.role_or_standard == ROLE_PLATFORM_ADMIN:
        return f"{operator.profile} 声称 role=platform-admin 但身份未被证明（按 agent 对待），"
    return f"非管理员（{operator.profile} · role={operator.role_or_standard}）"


# ── 留痕 · Audit ───────────────────────────────────────────────────────


def record_admin_action(
    operator: Operator,
    *,
    tool_name: str,
    target: str,
    reason: str,
    keys: str = "",
    category: str = "profile_config",
    target_class: str = "profile_config",
) -> bool:
    """记一条「管理员放行」事件 · Write one allow row to ``audit.db``.

    行内含 ``operator`` / ``role`` / ``unit`` / ``target`` / ``keys`` / ``reason`` /
    ``ts`` —— 上次手改 YAML 绕过 CLI 的那种**无痕**修改，在这里必须留下痕迹。
    审计失败**不阻断**操作（写入/重启已经过判定），但要在 stderr 喊一声，不让「留痕
    缺失」变成静默事实。
    """
    try:
        from ..security.self_guard import GuardResult, audit_allow
    except Exception as exc:  # noqa: BLE001 - 导入失败不该阻断写盘 / 重启
        print(f"⚠️ 审计模块不可用（已继续，但越权留痕缺失）：{exc}", file=sys.stderr)
        return False

    detail = f"{reason}｜键: {keys}" if keys else reason
    result = GuardResult(
        category=category,
        decision="allow",
        reason=detail,
        matched=keys,
        operator=operator.profile,
        operator_role=operator.role_or_standard,
        target_class=target_class,
        unit=operator.unit,
    )
    try:
        audit_allow(tool_name, target, result)
    except Exception as exc:  # noqa: BLE001 - 审计失败不改变操作结果
        print(f"⚠️ 审计写入失败（已继续，但越权留痕缺失）：{exc}", file=sys.stderr)
        return False
    return True


__all__ = [
    "CGROUP_PATH",
    "EXIT_IDENTITY_UNKNOWN",
    "EXIT_OK",
    "EXIT_REFUSED",
    "KIND_ADMIN",
    "KIND_AGENT",
    "KIND_ANONYMOUS",
    "KIND_HUMAN",
    "Decision",
    "Operator",
    "cgroup_text",
    "is_tty",
    "judge",
    "platform_admin_hint",
    "platform_admin_profiles",
    "record_admin_action",
    "resolve_operator",
    "unit_from_cgroup",
]
