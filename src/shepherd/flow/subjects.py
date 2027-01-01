"""主体核验 —— 凭据 → 主体，六级判定逐级分离（批 2 + #28 P1b + #51 P5a）。

依据（唯一权威）：

- ``docs/design/api-and-state-integrity.md`` §4.3（逐级判定）/ §4.4（撤权三粒度）
- ``docs/design/agent-ownership.md`` §8（核验链：authenticated → account_active →
  ownership → grant → project_authorized → task_responsible）
- ``docs/contracts/api-v1.yaml``（错误码枚举）
- ``docs/design/account-identity.md``（凭据 = ``agent_keys``：一机一把、只存哈希）

为什么单独一个模块：命令服务（``flow/commands.py``）与接口层（批 3）必须用**同一套**
判定，且拒绝时要能说出「卡在第几级」。把各级拆成独立 :class:`Check` 是唯一同时
满足这两点的形状 —— 一个布尔值答不了「为什么拒的」。

六级（顺序固定，失败即停，错误码不可复用）：

1. ``authenticated`` —— uid 可解析 + 凭据已由通信层验签 + 签发纪元未过期
2. ``account_active`` —— 账号存在且未停用
3. ``ownership`` —— **只对 ``kind=agent``**：有没有归属绑定 / 绑定还有效吗 /
   owner 还活着吗 / 凭据版本是不是绑定的那一版（人类 / app 主体直接通过）
4. ``grant`` —— **只对 ``kind=agent``**：这次动作要的作用域授没授（授权是天花板）
5. ``project_authorized`` —— 项目成员且角色够（直接复用 :func:`shepherd.flow.authz.may`）；
   智能体自己行动时，**owner 的角色也必须够**（#51 P5a：owner 自己做不了的事，
   不该由分身代做）
6. ``task_responsible`` —— 是这条任务的派发对象，或持有该任务未过期的租约

🔴 **「在线」不参与任何一级**（``ONLINE_IS_NOT_A_LEVEL``，写死在代码里）：
本模块**不读**任何存活表、连接表、上报表。执行体随时可以下线，状态推进不该取决于
「它现在连不连得上」—— 租约（``task_claims.lease_expires_at_ms``）才是唯一的时限依据。

**不新造凭据概念**（卡片硬边界）：

- 凭据就是 ``agent_keys`` 的一行（``uid`` + ``key_hash`` + ``label``）。
- **哈希比对归通信层**：本模块拿不到明文，也不该拿。通信层比对通过后构造
  :class:`Credential`（``verified=True``）再进来；本模块只判「这把凭据还该不该被承认」。
- ``authz_epoch``：账号侧的授权纪元。凭据的纪元**小于**账号当前纪元 ⇒ 该凭据已被
  后续轮换/撤权作废（``token_expired``）。两侧任一侧没有这一列 ⇒ 不做纪元判定
  （没有这个概念就不能假装比较过）。

降级口径（与批 0/1 一致，写路径一律 fail closed）：

- 账号行查不到 ⇒ ``unauthorized``（凭据可能有效，但账号不在账上 ⇒ 不能承认）。
- ``status`` 列不可得 ⇒ ``unauthorized`` 并写明「fail closed」，**不**假定 active。
- ``project_members`` 表不存在 ⇒ ``authz_unavailable``（拒绝，不放过）。
- 任务行查不到 ⇒ ``task_not_found``。
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from shepherd import identity_ownership as ownership
from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import authz
from shepherd.flow import claim_lease_expiry as claim_lease_store
from shepherd.flow import credentials as credential_store
from shepherd.flow import grant_policy

logger = logging.getLogger(__name__)

# ── 六级（顺序即判定顺序）──

LEVEL_AUTHENTICATED = "authenticated"
LEVEL_ACCOUNT_ACTIVE = "account_active"
#: #28 P1b 新增的**归属级**。只对 ``kind=agent`` 生效 —— 归属是「智能体 → 人类」的
#: 关系，把人类 / app 卷进来只会给它们凭空多一个失败点（卡片硬边界：零回归）。
LEVEL_OWNERSHIP = "ownership"
#: #51 P5a 新增的**授权级**（授权天花板）。同样只对 ``kind=agent`` 生效：
#: 人类 / app 没有「授权表」这回事，它们的权限就是它们的项目角色。
#: 位置在归属之后、项目之前 —— 先证明「你是谁、归谁」，再说「你能做这项动作吗」，
#: 最后才谈「这个项目让不让你做」。没有 ``action`` 可言的调用（读自己绑定等）
#: **不评估**这一级（不评估 ≠ 通过）。
LEVEL_GRANT = "grant"
LEVEL_PROJECT_AUTHORIZED = "project_authorized"
LEVEL_TASK_RESPONSIBLE = "task_responsible"
LEVELS: tuple[str, ...] = (
    LEVEL_AUTHENTICATED,
    LEVEL_ACCOUNT_ACTIVE,
    LEVEL_OWNERSHIP,
    LEVEL_GRANT,
    LEVEL_PROJECT_AUTHORIZED,
    LEVEL_TASK_RESPONSIBLE,
)

#: 🔴 写死的纪律：连接/存活状态不是一级判定。**代码里没有任何一处**读存活表；
#: 本常量只作为可断言的出口（测试直接断言它，防止将来有人「加一级」）。
ONLINE_IS_NOT_A_LEVEL = True

# ── 稳定错误码（不可复用；前四个与 api-v1.yaml 一致）──

CODE_UNAUTHORIZED = "unauthorized"
CODE_TOKEN_EXPIRED = "token_expired"
CODE_ACCOUNT_DISABLED = "account_disabled"
CODE_NOT_TASK_RESPONSIBLE = "not_task_responsible"
#: 「你不是这条任务的被派人」——**拒绝指派**（decline）专用的身份判据。
#: 与 ``not_task_responsible``（派给我的人 / 持有效租约者都能写）刻意分开：
#: 拒绝只认 ``flow_tasks.assignee`` 本人，租约/Story owner 都不能代替这个身份。
CODE_NOT_TASK_ASSIGNEE = "not_task_assignee"
CODE_TASK_NOT_FOUND = "task_not_found"
CODE_INVALID_ARGUMENT = "invalid_argument"
#: 复用 authz 的码（同一件事只有一个码，不在这里另起名字）
CODE_FORBIDDEN_PROJECT = authz.CODE_FORBIDDEN_PROJECT
CODE_FORBIDDEN_ROLE = authz.CODE_FORBIDDEN_ROLE
CODE_UNKNOWN_ACTION = authz.CODE_UNKNOWN_ACTION
CODE_AUTHZ_UNAVAILABLE = authz.CODE_AUTHZ_UNAVAILABLE

# ── 第三级 · 归属（#28 P1b）· 码的真源在 ``shepherd.identity_ownership`` ──
#: 没有归属绑定（从来没申请 / 撤销后还没重新确认）。
CODE_AGENT_NOT_BOUND = ownership.CODE_AGENT_NOT_BOUND
#: 绑定存在但不是 active（被撤销 / 被拒 / 待确认）。
CODE_BINDING_REVOKED = ownership.CODE_BINDING_REVOKED
#: 凭据签发时的版本 ≠ 绑定当前版本（撤销 / 换绑 / 改授权之后）。
CODE_AUTHZ_STALE = ownership.CODE_AUTHZ_STALE
#: 绑定的 owner 与凭据登记的 owner 不一致 —— **不静默改成绑定的 owner**。
CODE_OWNER_MISMATCH = ownership.CODE_OWNER_MISMATCH
#: 绑定的 owner 主体不存在 / 已停用 —— 归属链断了。
CODE_OWNER_INACTIVE = ownership.CODE_OWNER_INACTIVE

#: 归属级的全部**拒绝码**（供接口层**一处**映射成 403；顺序无关）。
OWNERSHIP_CODES: frozenset[str] = frozenset(
    {
        CODE_AGENT_NOT_BOUND,
        CODE_BINDING_REVOKED,
        CODE_AUTHZ_STALE,
        CODE_OWNER_MISMATCH,
        CODE_OWNER_INACTIVE,
    }
)

# ── 第四级 · 授权（#51 P5a）· 码的真源在 ``flow/grant_policy`` ─────────────
#: 绑定有效、但这次动作要的作用域没授（或该动作永不授予智能体）。
CODE_GRANT_MISSING = grant_policy.CODE_GRANT_MISSING
#: 智能体有授权，但它的 owner 在目标项目里的角色不够做这个动作。
CODE_OWNER_FORBIDDEN_ROLE = grant_policy.CODE_OWNER_FORBIDDEN_ROLE
#: 身份维度（``X-Shepherd-Acting-As``）只能用在智能体凭据上 —— 人类 / app 没有
#: 「代表谁行动」这回事（它们本来就只有自己的身份）。400：请求形状不对。
CODE_ACTING_AS_NOT_SUPPORTED = "acting_as_not_supported"
#: 身份维度取值非法（只认 ``self`` / ``owner``，大小写不敏感）。400。
CODE_INVALID_ACTING_AS = "invalid_acting_as"

#: 授权级的全部**拒绝码**（一律 403；顺序无关）。
GRANT_CODES: frozenset[str] = frozenset(
    {CODE_GRANT_MISSING, CODE_OWNER_FORBIDDEN_ROLE}
)
#: 身份维度相关的**参数**拒绝码（一律 400 —— 这是请求形状错，不是权限不够）。
ACTING_AS_CODES: frozenset[str] = frozenset(
    {CODE_ACTING_AS_NOT_SUPPORTED, CODE_INVALID_ACTING_AS}
)

#: 账号状态的两种口径（大小写不敏感）。空串 = 老数据未填 ⇒ 视为 active。
_DISABLED_STATUSES = frozenset({"disabled", "suspended", "revoked", "locked", "deleted"})
_ACTIVE_STATUSES = frozenset({"active", "enabled", "ok", ""})

#: 账号表可能落在两个地方，按顺序探测（都只读）。
_ACCOUNT_TABLES = ("accounts", "identities")

# ── 身份归一（#141）· 指派 / 成员校验与调用者共用同一套 canonical uid 解析 ──
#: 解析成功：``uid`` 是 canonical UID。
RESOLUTION_OK = "ok"
#: 解析不到任何权威映射 ⇒ 不能当成项目成员，更不能随便字符串相等。
RESOLUTION_UNKNOWN = "unknown"
#: 多个权威映射指向不同 uid ⇒ fail closed，不猜。
RESOLUTION_AMBIGUOUS = "ambiguous"
#: 映射到账号但账号已停用/撤销。
RESOLUTION_DISABLED = "disabled"
#: 映射来源本身读不动（corrupt agent.json / 账本读报错）。
RESOLUTION_FAILED = "failed"

CODE_IDENTITY_UNKNOWN = "identity_unknown"
CODE_IDENTITY_AMBIGUOUS = "identity_ambiguous"
CODE_IDENTITY_DISABLED = "identity_disabled"
CODE_IDENTITY_RESOLUTION_FAILED = "identity_resolution_failed"
_CODE_BY_STATUS = {
    RESOLUTION_UNKNOWN: CODE_IDENTITY_UNKNOWN,
    RESOLUTION_AMBIGUOUS: CODE_IDENTITY_AMBIGUOUS,
    RESOLUTION_DISABLED: CODE_IDENTITY_DISABLED,
    RESOLUTION_FAILED: CODE_IDENTITY_RESOLUTION_FAILED,
}


@dataclass(frozen=True)
class Credential:
    """已由通信层验签的凭据（``agent_keys`` 的一行）。

    ``verified`` 由通信层断言（``key_hash`` 比对通过）。本模块**不重算**哈希：
    拿不到明文，任何「重算」都是假动作。``authz_epoch`` 是签发时的纪元，
    账号侧纪元更高 ⇒ 这把凭据已作废。

    ``owner_uid`` 是这把令牌**登记的责任主体**（``agent_keys.owner_uid``，030 起）。
    生产 ``flow.db`` 没有 ``accounts`` 表 ⇒ 这是归属的**唯一**可用载体；
    空串 = 未登记，需要归属的判定一律 fail closed（``owner_unknown``），不猜。

    ``authz_revision`` 是**签发时**的**凭据纪元** ``agent_ownership.credential_revision``
    （040 起，与 ``owner_uid`` 同层读取；0.9.1 · B1 起与 ``revision`` 分两轴 ——
    授权变更只抬 ``revision``，不动纪元）。``kind=agent`` 的每次请求都要拿它跟绑定
    当前纪元比：不相等 ⇒ ``authz_stale``（撤销 / 换绑 / owner 重置之后，旧凭据的
    下一次请求即失效，不必批量吊销 key；改授权**不**使长期 key 失效）。
    存量凭据这一列如实为 ``0``（本列存在之前签发），
    它同时是 **legacy 放行** 的判据之一（见 :func:`_check_ownership`）。

    ``acting_as`` 是这次调用**以谁的身份**行动（``self`` / ``owner``，#51 P5a）：
    它**不是**凭据属性，而是请求头 ``X-Shepherd-Acting-As`` 解析出来的**本次**身份
    维度（``api/auth.py`` 负责解析与「只允许智能体用」的判定）。放在凭据对象上是因为
    它必须和 uid 一起进判定函数 —— 判定链只有一个入参入口。

    ``actor_uid`` 是**真实操作者**（凭据持有人）。人类所有者以自己 active 绑定的
    智能体身份行动（``X-Shepherd-Acting-As: agent:<uid>``，0.5.3 · #393）时，
    ``uid`` 是 effective 智能体、``actor_uid`` 是那个人；空串 = 「就是自己」。
    它是审计字段：授权 / 角色 / 任务条件一律按 ``uid``（effective）判。
    """

    uid: str
    key_label: str = ""
    device_label: str = ""
    authz_epoch: int = 0
    verified: bool = True
    owner_uid: str = ""
    authz_revision: int = 0
    acting_as: str = grant_policy.ACTING_AS_SELF
    #: 凭据自身的受众（``agent_keys.aud``）；仅通信层读得到，缺省空串。
    aud: str = ""
    #: 真实操作者（凭据持有人）；空串 = 与 ``uid`` 同一人（非代理调用）。
    actor_uid: str = ""
    #: 0.7.0 · #432 M2 · 自动化执行授权快照（:class:`shepherd.flow.automation_principal.AutomationGrant`）。
    #: 🔴 只有 runner 直接构造的自动化主体凭据才有它；HTTP 身份链**从不**填这一格，
    #: 因此任何以 ``automation:`` 开头、却不带 grant 的凭据都会被命令层拒（fail closed）。
    automation_grant: Any = None

    @property
    def normalized_uid(self) -> str:
        return str(self.uid or "").strip()

    @property
    def normalized_actor_uid(self) -> str:
        """真实操作者（空串 ⇒ 回落 ``uid``：非代理调用时两者是同一个人）。"""
        return str(self.actor_uid or "").strip() or self.normalized_uid

    @property
    def normalized_acting_as(self) -> str:
        """归一化后的身份维度；空/未知 ⇒ ``self``（**不猜 owner** —— 那是提权方向）。"""
        value = grant_policy.normalize_acting_as(self.acting_as)
        return value if value in grant_policy.ACTING_AS_VALUES else grant_policy.ACTING_AS_SELF

    def to_dict(self) -> dict[str, Any]:
        """对外形状：**不含**任何凭据材料（没有哈希、没有明文）。"""
        return {
            "uid": self.normalized_uid,
            "owner_uid": str(self.owner_uid or "").strip(),
            "key_label": self.key_label,
            "device_label": self.device_label,
            "authz_epoch": int(self.authz_epoch or 0),
            "authz_revision": int(self.authz_revision or 0),
            "acting_as": self.normalized_acting_as,
            "actor_uid": self.normalized_actor_uid,
        }


# ── 构造完整凭据（单一构造入口 · #74）────────────────────────────────────
#
# 为什么要有这两层（#74）：``api/auth.py``（凭据行）与 ``tools/issue.py``（运行
# profile）是两条**来源不同**的构造路径，各自 ``Credential(...)`` 手写字段 ⇒ 工具层
# 漏了 ``owner_uid`` / ``authz_revision``，归属级判不出 legacy 放行（``agent_not_bound``），
# 同一 agent HTTP 成功、tool 失败。单一构造入口把字段拼装收成一处，两条路径不再漂移。


def build_credential(
    uid: str,
    *,
    key_label: str = "",
    device_label: str = "",
    authz_epoch: int = 0,
    verified: bool = True,
    owner_uid: str = "",
    authz_revision: int = 0,
    acting_as: str = grant_policy.ACTING_AS_SELF,
    cred_aud: str = "",
    actor_uid: str = "",
) -> Credential:
    """② 构造/补全 :class:`Credential` 的**共享**函数（tool 与 API 都用）。

    调用方负责提供事实（API 从 ``CredentialRecord`` 传 uid/owner_uid/authz_revision；
    工具层从 :func:`profile_binding_facts` 传），这里只做字段归一（去空白 / int）。
    **不**在这里查库、不解析 profile 名 —— 那归 ① 层，别把 token 记录路径拉进
    profile 解析里。
    """
    return Credential(
        uid=str(uid or "").strip(),
        key_label=str(key_label or ""),
        device_label=str(device_label or ""),
        authz_epoch=int(authz_epoch or 0),
        verified=bool(verified),
        owner_uid=str(owner_uid or "").strip(),
        authz_revision=int(authz_revision or 0),
        acting_as=acting_as,
        aud=str(cred_aud or "").strip(),
        actor_uid=str(actor_uid or "").strip(),
    )


def derive_agent_credential(
    conn: sqlite3.Connection | None,
    *,
    actor_uid: str,
    agent_uid: str,
) -> Credential | None:
    """人类所有者以自己 active 绑定的智能体身份行动 ⇒ 派生 effective 凭据（0.5.3 · #393）。

    只在 ``X-Shepherd-Acting-As: agent:<uid>`` 且**原始凭据是 human** 时被调用
    （``api/auth.py`` 负责判「人类凭据专用」；本函数只管「这个目标归不归你」）。

    核验三步，全部 fail closed；任一步不成立一律返回 ``None``，由接口层统一映射成
    403 ``not_owner`` —— **不区分**「未知 / 不是智能体 / 不是你的 active 绑定 /
    绑定已撤销」，分开报等于把「某个 uid 是不是 agent、归谁」变成可探测的查询：

    1. 目标在账上且 ``kind == 'agent'``；
    2. 该智能体有一条 ``active`` 归属绑定，且绑定的 owner 就是真实调用者；
    3. 用**当前 active 绑定**的凭据纪元构造 effective 凭据：``uid = agent``、
       ``owner_uid = 真实调用者``、``authz_revision = effective_credential_revision``、
       ``acting_as = self``（不做嵌套）、``actor_uid = 真实调用者``。

    目标账号**停用**不在这里拒：effective 凭据照常进六级 gate，第二级
    ``account_active`` 会给出与所有智能体凭据同一个 ``account_disabled``
    （fail closed，不另造一套账号错误）。
    """
    actor = str(actor_uid or "").strip()
    target = str(agent_uid or "").strip()
    if not actor or not target:
        return None
    account = resolve_account(target, conn=conn)
    if account is None or str(account.kind or "").strip().lower() != "agent":
        return None
    binding = ownership.binding_of(target)
    if binding is None:
        return None
    if str(binding.status or "").strip().lower() != "active":
        return None
    if str(binding.owner_uid or "").strip() != actor:
        return None
    return build_credential(
        uid=target,
        verified=True,
        owner_uid=actor,
        authz_revision=binding.effective_credential_revision,
        acting_as=grant_policy.ACTING_AS_SELF,
        actor_uid=actor,
    )


def profile_binding_facts(profile_id: str | None = None) -> tuple[str, str, int]:
    """① profile id → ``(uid, owner_uid, authz_revision)``（工具层专用）。

    - ``uid``：走 :func:`shepherd.identity.authz_uid`（**只认 uid**：``agent.json``
      / ``SHEPHERD_AGENT_UID`` 的 uid；没有 agent.json 时把 ``deployment.flute.agent_id``
      按身份账本解析成 uid）。**不**把 profile 名或存量回落 ``shepherd:<profile>``
      当 uid —— 回落串查不到任何归属绑定。
    - ``owner_uid`` / ``authz_revision``：从 ``identity_ownership.binding_of(uid)``
      取账本事实（第三项是**凭据纪元** ``effective_credential_revision``，不是授权 CAS
      的 ``revision``）；没有可用绑定时如实给空串 / 0（调用方按 fail closed 判定，
      这里不猜 owner、不回填版本）。

    不解析 profile 名的鉴权也不在这里 —— 归属判定（``_check_ownership``）只认 ledger uid。
    """
    from shepherd import identity

    pid = str(profile_id or "").strip() or identity.current_profile()
    resolution = resolve_identity(pid)
    if not resolution.ok:
        return "", "", 0
    uid = resolution.uid
    binding = ownership.binding_of(uid)
    if binding is None:
        return uid, "", 0
    return (
        uid,
        str(binding.owner_uid or "").strip(),
        int(binding.effective_credential_revision or 0),
    )


def credential_for_profile(
    profile_id: str | None = None,
    *,
    acting_as: str = grant_policy.ACTING_AS_SELF,
) -> Credential:
    """profile id → 完整 :class:`Credential`（① → ② 的组合，工具层用）。

    ``acting_as`` 是本次调用的**身份维度**（``self`` / ``owner``，缺省 ``self`` ——
    与 HTTP 的 ``X-Shepherd-Acting-As`` 同一个语义，见 ``api/auth.py`` 与
    docs/design/agent-ownership.md）：工具层（内建 story / story_flow 工具）以
    ``owner`` 行动时把它随凭据递进同一套六级 gate，**不**另造一条判定路径。

    ⚠️ 这里**只**做归一（去空白 / 小写），**不**拒非法取值 —— 「取值不认识 ⇒ 结构化
    错误、不默默当 self」是调用方（工具参数校验）的责任：凭据层的
    :attr:`Credential.normalized_acting_as` 会把空 / 未知归到 ``self``（不猜 owner，
    那是提权方向），所以工具层必须先拒、再构造凭据。
    """
    uid, owner_uid, revision = profile_binding_facts(profile_id)
    return build_credential(
        uid=uid,
        owner_uid=owner_uid,
        authz_revision=revision,
        acting_as=grant_policy.normalize_acting_as(acting_as)
        or grant_policy.ACTING_AS_SELF,
    )


@dataclass(frozen=True)
class Account:
    """账号事实（分级取数的结果）。``source`` 说明从哪张表读到的（可审计）。"""

    uid: str
    kind: str = ""
    status: str = ""
    owner_uid: str = ""
    handle: str = ""
    authz_epoch: int = 0
    source: str = ""

    @property
    def active(self) -> bool:
        """``status`` 为空视为 active（老数据）；停用一类的值一律 False。"""
        return str(self.status or "").strip().lower() not in _DISABLED_STATUSES

    @property
    def status_known(self) -> bool:
        return str(self.status or "").strip().lower() in (
            _ACTIVE_STATUSES | _DISABLED_STATUSES
        )


@dataclass(frozen=True)
class Check:
    """一级判定的结论。``level`` + ``ok`` + 稳定 ``code``（通过时为空串）。"""

    level: str
    ok: bool
    code: str = ""
    detail: str = ""
    #: 机器可读的附加事实（#147：如 ``role_satisfied`` / ``missing_scope`` /
    #: ``next_action``）。空 dict 表示没有附加事实；不参与 ``ok`` 判定。
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "ok": self.ok,
            "code": self.code,
            "detail": self.detail,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class Subject:
    """核验后的主体 —— 命令服务与接口层唯一该信任的入参形状。

    ``owner_uid`` 是**责任主体**（验收独立性判据，设计 §8.2）；拿不到就是空串，
    调用方必须按 ``owner_unknown`` fail closed（:func:`authz.acceptance_independence`
    的严格路径即如此）。

    ``authz_revision`` / ``legacy_unbound`` 是 #28 P1b 归属级的**放行上下文**：
    前者是凭据签发时的绑定版本（P2 的 grant 判定直接拿它比），后者标记「这是一把
    存量凭据，账本里还没有它的归属」——放行但留痕（warning + 标记），不是一条
    可复用的长期豁免。

    ``acting_as`` 是本次调用的**身份维度**（``self`` / ``owner``）：决定授权查哪一组
    作用域、以及项目角色按谁算。``project_role`` 是**实际用于授权**的那个身份的角色
    （``self`` ⇒ 智能体自己的；``owner`` ⇒ owner 的）。

    ``actor_uid`` 是**真实操作者**（凭据持有人，#393）：人类所有者以自己 active 绑定
    的智能体身份行动时，``uid`` 是 effective 智能体、``actor_uid`` 是那个人；空串 =
    「就是自己」。授权 / 角色 / 任务条件一律按 ``uid`` 判，审计账本的 ``actor_uid``
    写 :attr:`audit_uid`（见那里）。
    """

    uid: str
    owner_uid: str = ""
    kind: str = ""
    handle: str = ""
    project_id: str = ""
    project_role: str = ""
    story_id: str = ""
    task_id: str = ""
    task_status: str = ""
    claim_id: str = ""
    claim_fence: int | None = None
    authz_revision: int = 0
    legacy_unbound: bool = False
    acting_as: str = grant_policy.ACTING_AS_SELF
    #: 真实操作者（凭据持有人）；空串 = 与 ``uid`` 同一人（非代理调用）。
    actor_uid: str = ""
    checks: tuple[Check, ...] = field(default_factory=tuple)

    @property
    def audit_uid(self) -> str:
        """审计账本该记的操作者：代理调用记 **actor**（人类），否则就是自己。"""
        return str(self.actor_uid or "").strip() or self.uid

    @property
    def delegated(self) -> bool:
        """本次调用是否以另一个身份（effective 智能体）行动（#393）。"""
        return self.audit_uid != self.uid

    @property
    def verified(self) -> bool:
        """各级全部评估过且全部通过。**没有评估过的一级不算通过。**"""
        return bool(self.checks) and all(check.ok for check in self.checks)

    @property
    def evaluated_levels(self) -> tuple[str, ...]:
        return tuple(check.level for check in self.checks)

    @property
    def failed(self) -> Check | None:
        """第一级失败（逐级返回：命中的就是最靠前的那一级）。"""
        for check in self.checks:
            if not check.ok:
                return check
        return None

    @property
    def code(self) -> str:
        check = self.failed
        return check.code if check is not None else ""

    @property
    def failed_level(self) -> str:
        check = self.failed
        return check.level if check is not None else ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "actor_uid": self.audit_uid,
            "owner_uid": self.owner_uid,
            "kind": self.kind,
            "handle": self.handle,
            "project_id": self.project_id,
            "project_role": self.project_role,
            "story_id": self.story_id,
            "task_id": self.task_id,
            "task_status": self.task_status,
            "claim_id": self.claim_id,
            "claim_fence": self.claim_fence,
            "authz_revision": int(self.authz_revision or 0),
            "legacy_unbound": bool(self.legacy_unbound),
            "acting_as": str(self.acting_as or grant_policy.ACTING_AS_SELF),
            "verified": self.verified,
            "code": self.code,
            "failed_level": self.failed_level,
            "checks": [check.to_dict() for check in self.checks],
        }


class AuthzSubject:
    """给 :func:`shepherd.flow.authz.acceptance_independence` 用的最小形状。

    ``str`` 入参不携带归属，那条严格路径会直接拒（``owner_unknown``）；这里把
    已解析到的 ``uid`` + ``owner_uid`` 一起递过去，**不**让 authz 自己猜。
    """

    __slots__ = ("uid", "owner_uid")

    def __init__(self, uid: str, owner_uid: str = "") -> None:
        self.uid = str(uid or "").strip()
        self.owner_uid = str(owner_uid or "").strip()


# ── 取数：账号 / 归属 ────────────────────────────────────────────────────

def _row_to_account(row: sqlite3.Row, source: str, columns: set[str]) -> Account:
    def value(name: str) -> str:
        return str(row[name] or "").strip() if name in columns else ""

    epoch = 0
    if "authz_epoch" in columns:
        try:
            epoch = int(row["authz_epoch"] or 0)
        except (TypeError, ValueError):
            epoch = 0
    return Account(
        uid=value("uid"),
        kind=value("kind"),
        status=value("status"),
        owner_uid=value("owner_uid"),
        handle=value("handle"),
        authz_epoch=epoch,
        source=source,
    )


def _read_account(conn: sqlite3.Connection, uid: str, table: str) -> Account | None:
    columns = guard.table_columns(conn, table)
    if not columns or "uid" not in columns:
        return None
    try:
        row = conn.execute(f"SELECT * FROM {table} WHERE uid = ?", (uid,)).fetchone()
    except Exception:  # noqa: BLE001 - 脏 schema 不打断判定，按「查不到」处理
        return None
    if row is None:
        return None
    return _row_to_account(row, table, columns)


def _identity_ledger_conn() -> sqlite3.Connection | None:
    """打开**已存在**的内核身份账本（只读，绝不建库）。

    路径解析复用 :func:`shepherd.identity_store.get_identity_db_path`（同一口径，不抄
    一份），但**不经** ``IdentityStore`` 连接 —— 那个连接会 ``CREATE TABLE`` 建库。
    """
    try:
        from shepherd.identity_store import get_identity_db_path

        path = get_identity_db_path()
    except Exception:  # noqa: BLE001 - 身份层不可 import ⇒ 降级
        return None
    return guard.connect_existing(path)


def _read_accounts(
    conn: sqlite3.Connection, uids: list[str], table: str
) -> dict[str, Account]:
    """``_read_account`` 的批量版：一条 ``IN`` 查询取整批（列不存在 / 脏表 ⇒ 空）。"""
    columns = guard.table_columns(conn, table)
    if not columns or "uid" not in columns or not uids:
        return {}
    marks = ",".join("?" for _ in uids)
    try:
        rows = conn.execute(
            f"SELECT * FROM {table} WHERE uid IN ({marks})", tuple(uids)
        ).fetchall()
    except Exception:  # noqa: BLE001 - 与 _read_account 同口径：脏 schema 按「查不到」
        return {}
    out: dict[str, Account] = {}
    for row in rows:
        account = _row_to_account(row, table, columns)
        uid = str(account.uid or "").strip()
        if uid and uid not in out:
            out[uid] = account
    return out


def resolve_accounts(
    conn: sqlite3.Connection | None, uids: Iterable[str]
) -> dict[str, Account]:
    """``resolve_account`` 的批量版：一次请求一批 uid，账本**至多开一次连接**。

    口径与 :func:`resolve_account` 完全一致：先 ``conn`` 上按 ``_ACCOUNT_TABLES``
    顺序命中即止，未命中的再查内核身份账本（只读、已存在）；查不到 ⇒ 不在返回映射里。
    批量查表用 ``uid IN (...)``，查询次数不随 uid 数增长（不逐条开账本连接）。
    """
    targets: list[str] = []
    seen: set[str] = set()
    for raw in uids:
        uid = str(raw or "").strip()
        if uid and uid not in seen:
            seen.add(uid)
            targets.append(uid)
    resolved: dict[str, Account] = {}
    if not targets:
        return resolved
    pending = list(targets)
    if conn is not None:
        for table in _ACCOUNT_TABLES:
            if not pending:
                break
            found = _read_accounts(conn, pending, table)
            for uid in list(pending):
                account = found.get(uid)
                if account is not None:
                    resolved[uid] = account
                    pending.remove(uid)
    if pending:
        ledger = _identity_ledger_conn()
        try:
            if ledger is not None:
                for table in _ACCOUNT_TABLES:
                    if not pending:
                        break
                    found = _read_accounts(ledger, pending, table)
                    for uid in list(pending):
                        account = found.get(uid)
                        if account is not None:
                            resolved[uid] = account
                            pending.remove(uid)
        finally:
            guard.close_quietly(ledger)
    return resolved


def resolve_account(uid: str, *, conn: sqlite3.Connection | None = None) -> Account | None:
    """账号事实：``accounts`` → ``identities``（同一连接）→ 内核身份账本。

    三处都查不到 ⇒ ``None``（调用方按 ``unauthorized`` fail closed）。
    """
    target = str(uid or "").strip()
    if not target:
        return None
    return resolve_accounts(conn, [target]).get(target)


@dataclass(frozen=True)
class IdentityResolution:
    """一个标识串 → canonical UID（只读，绝不写库/补 grant）· #141。"""

    identifier: str
    uid: str = ""
    status: str = RESOLUTION_UNKNOWN
    code: str = CODE_IDENTITY_UNKNOWN
    detail: str = ""
    via: str = ""
    candidates: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == RESOLUTION_OK and bool(self.uid)

    def to_dict(self) -> dict[str, Any]:
        return {
            "identifier": self.identifier,
            "uid": self.uid,
            "status": self.status,
            "code": self.code,
            "via": self.via,
            "detail": self.detail,
        }


def _resolution(
    identifier: str,
    *,
    uid: str = "",
    status: str = RESOLUTION_UNKNOWN,
    detail: str = "",
    via: str = "",
    candidates: tuple[str, ...] = (),
) -> IdentityResolution:
    code = _CODE_BY_STATUS.get(status, CODE_IDENTITY_UNKNOWN)
    return IdentityResolution(
        identifier=identifier,
        uid=uid if status == RESOLUTION_OK else "",
        status=status,
        code=code,
        detail=detail,
        via=via,
        candidates=tuple(sorted(candidates)),
    )


def _ledger_conns(conn: sqlite3.Connection | None) -> list[sqlite3.Connection]:
    """读身份表时要看的连接（调用方 conn + 内核身份账本，只读）。"""
    conns: list[sqlite3.Connection] = []
    if conn is not None:
        conns.append(conn)
    ledger = _identity_ledger_conn()
    if ledger is not None:
        conns.append(ledger)
    return conns


def _close_conns(conns: list[sqlite3.Connection], primary: sqlite3.Connection | None) -> None:
    for item in conns:
        if item is not primary:
            guard.close_quietly(item)


def _active_status_for(uid: str, conn: sqlite3.Connection | None) -> str:
    """账号事实：查不到 ⇒ 视为可解析（映射来源已有权威性）；停用 ⇒ disabled。"""
    try:
        account = resolve_account(uid, conn=conn)
    except Exception:  # noqa: BLE001 - 取数异常按解析失败处理（fail closed）
        return RESOLUTION_FAILED
    if account is not None and account.status_known and not account.active:
        return RESOLUTION_DISABLED
    return RESOLUTION_OK


def _alias_uids(conns: list[sqlite3.Connection], framework: str, profile: str) -> set[str]:
    uids: set[str] = set()
    for c in conns:
        if not guard.has_table(c, "identity_legacy_aliases"):
            continue
        try:
            rows = c.execute(
                "SELECT uid FROM identity_legacy_aliases"
                " WHERE framework = ? AND profile = ?",
                (framework, profile),
            ).fetchall()
        except Exception as exc:  # 读不动 = 解析失败（不是「查不到」）
            raise RuntimeError(f"identity_legacy_aliases 读取失败：{exc}") from exc
        for row in rows:
            value = str(row[0] or "").strip()
            if value:
                uids.add(value)
    return uids


def _handle_uids(conns: list[sqlite3.Connection], handle: str) -> set[str]:
    uids: set[str] = set()
    target = str(handle or "").strip().lower()
    if not target:
        return uids
    for c in conns:
        if not guard.has_table(c, "identities"):
            continue
        try:
            rows = c.execute(
                "SELECT uid FROM identities WHERE lower(handle) = ?", (target,)
            ).fetchall()
        except Exception as exc:
            raise RuntimeError(f"identities 读取失败：{exc}") from exc
        for row in rows:
            value = str(row[0] or "").strip()
            if value:
                uids.add(value)
    return uids


def _binding_uids_by_external(
    conns: list[sqlite3.Connection], external_id: str
) -> set[str]:
    uids: set[str] = set()
    target = str(external_id or "").strip()
    if not target:
        return uids
    for c in conns:
        if not guard.has_table(c, "account_bindings"):
            continue
        try:
            rows = c.execute(
                "SELECT uid FROM account_bindings WHERE external_id = ?"
                " AND (revoked_at IS NULL OR revoked_at = '')",
                (target,),
            ).fetchall()
        except Exception as exc:
            raise RuntimeError(f"account_bindings 读取失败：{exc}") from exc
        for row in rows:
            value = str(row[0] or "").strip()
            if value:
                uids.add(value)
    return uids


def resolve_identity(
    identifier: str, *, conn: sqlite3.Connection | None = None
) -> IdentityResolution:
    """把任意身份标识解析成 canonical UID（#141 唯一出口，只读）。

    顺序（每一步都只认权威映射，**不做任意字符串相等**）：

    1. 16 位 Crockford uid ⇒ 归一化直通；
    2. ``human:<external_id>`` legacy 形式 ⇒ 查 ``account_bindings`` 归到 uid；
       没有绑定时保留为 legacy canonical 形式（供同形 legacy 行比较）；
    3. profile ID ⇒ ``agent.json`` uid / ``identity_legacy_aliases`` 的
       ``shepherd:<profile>`` 别名 / ``deployment.flute.agent_id`` 经账本解析；
       多个来源指向不同 uid ⇒ ``ambiguous``；
    4. 兜底：账号表里精确存在的 legacy uid、或 ``identities.handle`` 唯一命中。

    账号停用 ⇒ ``disabled``；来源坏掉 ⇒ ``failed``。**绝不写库**，也不自动 grant。
    """
    from shepherd import identity
    from shepherd.config_validator import ID_PATTERN as PROFILE_ID_PATTERN

    raw = str(identifier or "").strip()
    if not raw:
        return _resolution(raw, detail="身份标识为空")

    conns: list[sqlite3.Connection] = []
    try:
        # ① 本身就是合法 uid
        if identity.is_uid(raw):
            uid_norm = identity.normalize_uid(raw)
            status = _active_status_for(uid_norm, conn)
            if status != RESOLUTION_OK:
                return _resolution(raw, status=status, via="uid", detail=f"uid={uid_norm}")
            return _resolution(raw, uid=uid_norm, status=RESOLUTION_OK, via="uid")

        conns = _ledger_conns(conn)

        # ② human:<external_id> 存量形式
        if raw.lower().startswith("human:"):
            external = raw.split(":", 1)[1].strip()
            if not external:
                return _resolution(raw, detail="human: 后缺少 external_id")
            bound = _binding_uids_by_external(conns, external)
            if len(bound) > 1:
                return _resolution(
                    raw,
                    status=RESOLUTION_AMBIGUOUS,
                    via="account_bindings",
                    detail=f"external_id={external} 绑定到多个 uid",
                    candidates=tuple(bound),
                )
            if len(bound) == 1:
                uid_found = next(iter(bound))
                status = _active_status_for(uid_found, conn)
                if status != RESOLUTION_OK:
                    return _resolution(
                        raw, status=status, via="account_bindings", detail=f"uid={uid_found}"
                    )
                return _resolution(
                    raw, uid=uid_found, status=RESOLUTION_OK, via="account_bindings"
                )
            # 没有任何绑定时只保留 legacy canonical 形式 —— 不能把它猜成某个 uid。
            return _resolution(
                raw,
                uid=f"human:{external}",
                status=RESOLUTION_OK,
                via="legacy_human",
            )

        # ③ profile ID → uid（agent.json / legacy alias / configured agent_id）
        # profile ID 形状先校验：``../x`` / ``a/b`` / ``a:b`` 之类不进文件系统，
        # 按未知身份处理（不是解析失败）。
        legacy_prefixed = raw.startswith(identity.LEGACY_ID_PREFIX)
        profile_id = (
            raw[len(identity.LEGACY_ID_PREFIX):].strip() if legacy_prefixed else raw
        )
        profile_valid = bool(PROFILE_ID_PATTERN.match(profile_id))
        if legacy_prefixed and not profile_valid:
            return _resolution(
                raw, detail=f"legacy 别名的 profile 不合法：{raw!r}"
            )
        candidates: dict[str, list[str]] = {}
        pid_for_file = profile_id if profile_valid and not legacy_prefixed else ""
        try:
            if pid_for_file:
                file_uid = identity.stored_uid(pid_for_file)
                if (
                    not file_uid
                    and pid_for_file == identity.current_profile()
                ):
                    # 当前进程环境变量里的 uid 只对本 profile 生效（存量部署路径）
                    file_uid = identity.uid(pid_for_file)
                if file_uid:
                    candidates.setdefault(file_uid, []).append("agent_json")
        except Exception as exc:  # noqa: BLE001 - 身份文件在但读不懂 ⇒ 解析失败
            return _resolution(
                raw, status=RESOLUTION_FAILED, via="agent_json", detail=str(exc)
            )

        alias_profile = profile_id if profile_valid else ""
        try:
            if alias_profile:
                for alias_uid in _alias_uids(conns, "shepherd", alias_profile):
                    candidates.setdefault(alias_uid, []).append("identity_legacy_aliases")
                if pid_for_file:
                    configured = identity.configured_agent_id(pid_for_file)
                    if configured:
                        resolved = identity.ledger_uid(configured)
                        if resolved:
                            candidates.setdefault(resolved, []).append("configured_agent_id")
        except Exception as exc:  # noqa: BLE001
            return _resolution(
                raw, status=RESOLUTION_FAILED, via="identity_ledger", detail=str(exc)
            )

        if len(candidates) > 1:
            return _resolution(
                raw,
                status=RESOLUTION_AMBIGUOUS,
                via="profile",
                detail="profile 的多个身份来源指向不同 uid",
                candidates=tuple(candidates.keys()),
            )
        if len(candidates) == 1:
            uid_found, sources = next(iter(candidates.items()))
            via = "+".join(dict.fromkeys(sources))
            status = _active_status_for(uid_found, conn)
            if status != RESOLUTION_OK:
                return _resolution(raw, status=status, via=via, detail=f"uid={uid_found}")
            return _resolution(raw, uid=uid_found, status=RESOLUTION_OK, via=via)

        # ④ 兜底：账号表里精确存在的 legacy uid（短测试 id / 历史行）
        account = resolve_account(raw, conn=conn)
        if account is not None:
            if account.status_known and not account.active:
                return _resolution(raw, status=RESOLUTION_DISABLED, via="account")
            return _resolution(raw, uid=raw, status=RESOLUTION_OK, via="account")

        # ⑤ 兜底：identities.handle 唯一命中（设计里的可寻址别名）
        handles = _handle_uids(conns, raw)
        if len(handles) > 1:
            return _resolution(
                raw,
                status=RESOLUTION_AMBIGUOUS,
                via="handle",
                detail=f"handle={raw} 命中多个 uid",
                candidates=tuple(handles),
            )
        if len(handles) == 1:
            uid_found = next(iter(handles))
            status = _active_status_for(uid_found, conn)
            if status != RESOLUTION_OK:
                return _resolution(raw, status=status, via="handle", detail=f"uid={uid_found}")
            return _resolution(raw, uid=uid_found, status=RESOLUTION_OK, via="handle")

        return _resolution(raw, detail=f"找不到权威身份映射：{raw}（不是 profile / 别名 / 账号）")
    except Exception as exc:  # noqa: BLE001 - 解析过程任何异常都单独成码，不降级成非成员
        return _resolution(raw, status=RESOLUTION_FAILED, detail=str(exc))
    finally:
        _close_conns(conns, conn)


def resolve_member_identity(
    identifier: str, *, conn: sqlite3.Connection | None = None
) -> IdentityResolution:
    """成员写边界解析（#149）：:func:`resolve_identity` 的写路径严版。

    未绑定的 ``human:<external_id>`` 在 #141 里保留为 legacy canonical 形（供存量
    行等价比较）；但**新写入**该形态等于制造 legacy UID ⇒ 写边界按 ``unknown`` 拒。
    其余语义完全继承 ``resolve_identity``（同一解析器，不另起一套）。
    """
    resolution = resolve_identity(identifier, conn=conn)
    if resolution.ok and resolution.via == "legacy_human":
        return _resolution(
            resolution.identifier,
            via="legacy_human",
            detail=f"human:<external_id> 尚未绑定到任何账号：{identifier}",
        )
    return resolution


def canonical_uid(identifier: str, *, conn: sqlite3.Connection | None = None) -> str:
    """解析成功返回 canonical UID，否则空串（读路径用的安静包装）。"""
    resolution = resolve_identity(identifier, conn=conn)
    return resolution.uid if resolution.ok else ""


def _linked_human_uid(value: str) -> str:
    """同人比较用的规范 uid：只认 uid 形态，经 ``canonical_human_uid`` 跟随 active 链接.

    非 uid 形态 / 账本读不动 / ``invalid`` / ``unavailable`` ⇒ 空串（调用方按字面比较）。
    """
    from shepherd import identity as _identity
    from shepherd import identity_store as _identity_store

    text = str(value or "").strip()
    if not text or not _identity.is_uid(text):
        return ""
    try:
        lookup = _identity_store.canonical_human_uid(_identity.normalize_uid(text))
    except Exception:  # noqa: BLE001 - 账本故障按字面比较，不放宽
        return ""
    if lookup.outcome in ("self", "linked"):
        return lookup.uid
    return ""


def same_human(a: Any, b: Any) -> bool:
    """同人比较（#405 · 0.8.0）：两边经 ``canonical_human_uid`` 归一后比较（跟随 active 链接）.

    只用于「是不是同一人」（自批 / 提议者 ≠ 批准者 / 验收独立性这类**同人**判定）；
    **授权判定仍按 uid 字面**（链接不是授权，``acting_as`` 不跟随链接）。

    口径（``docs/design/approval-identity.md`` §6.4）：

    - 字面相同 ⇒ ``True``；
    - 一方是 active 链接的 alias、另一方是其 canonical ⇒ ``True``；
    - 无链接 ⇒ canonical 归一后仍是各自 uid（与今天的字面比较等价）；
    - 账本读不动 / 链接断 / ``invalid`` ⇒ 按**原字面**比较（不因账本故障放宽）。
    """
    left = str(a or "").strip()
    right = str(b or "").strip()
    if not left or not right:
        return left == right
    if left == right:
        return True
    left_uid = _linked_human_uid(left)
    right_uid = _linked_human_uid(right)
    if not left_uid or not right_uid:
        return False
    return left_uid == right_uid


def _owner_from_relations(conn: sqlite3.Connection, uid: str) -> str:
    """``agent_relations`` 里指向某人的父账号（``relation='owner'`` 优先）。

    该表在设计里已有父子边（``account-identity.md`` §五）。列名两种常见命名都认，
    都没有 ⇒ 返回空串（不猜）。
    """
    columns = guard.table_columns(conn, "agent_relations")
    if not columns:
        return ""
    pairs = (("parent_uid", "child_uid"), ("parent", "child"))
    for parent_col, child_col in pairs:
        if parent_col in columns and child_col in columns:
            clause = " AND relation = 'owner'" if "relation" in columns else ""
            try:
                row = conn.execute(
                    f"SELECT {parent_col} FROM agent_relations "
                    f"WHERE {child_col} = ?{clause} LIMIT 1",
                    (uid,),
                ).fetchone()
            except Exception:  # noqa: BLE001 - 脏表不打断判定
                return ""
            return str(row[0] or "").strip() if row is not None else ""
    return ""


def resolve_owner(
    uid: str,
    *,
    conn: sqlite3.Connection | None = None,
    account: Account | None = None,
    owner_resolver: Callable[[str], str] | None = None,
    credential_owner_uid: str = "",
) -> str:
    """责任主体 uid（验收独立性判据）。**查不到就是空串**，不给默认值。

    顺序：显式注入的 ``owner_resolver``（接口层可从牧笛库解析）→ **凭据行登记的
    ``owner_uid``**（``agent_keys.owner_uid``，030 起）→ 账号行的 ``owner_uid`` →
    ``agent_keys`` 按 uid 查（同一主体别的令牌登记过）→ ``agent_relations`` 的
    owner 边 → 空串。

    🔴 生产 ``flow.db`` **没有** ``accounts`` 表（归属原先只在牧笛侧），所以凭据行
    是内核库里唯一可靠的归属载体：`python -m shepherd.flow.credentials mint
    --owner-uid ...` 登记，认证时随 :class:`Credential` 传到判定处。
    老令牌没登记归属 ⇒ 空串 ⇒ ``owner_unknown``（fail closed）；
    **绝不**退化成「owner = uid」的 uid 级比较 —— 那会把一个人的两个分身验成两个人。
    """
    target = str(uid or "").strip()
    if not target:
        return ""
    if owner_resolver is not None:
        try:
            resolved = str(owner_resolver(target) or "").strip()
        except Exception:  # noqa: BLE001 - 解析器坏掉不得变成放行
            return ""
        if resolved:
            return resolved
    registered = str(credential_owner_uid or "").strip()
    if registered:
        return registered
    if account is not None and account.owner_uid:
        return account.owner_uid
    if conn is not None:
        account_row = _read_account(conn, target, "accounts")
        if account_row is not None and account_row.owner_uid:
            return account_row.owner_uid
        key_owner = credential_store.owner_uid_for(conn, target)
        if key_owner:
            return key_owner
        return _owner_from_relations(conn, target)
    return ""


# ── 判定 ──────────────────────────────────────────────────────────────────

def _check_authenticated(
    credential: Credential | None, account: Account | None
) -> Check:
    if credential is None:
        return Check(LEVEL_AUTHENTICATED, False, CODE_UNAUTHORIZED, "未携带凭据")
    uid = credential.normalized_uid
    if not uid:
        return Check(LEVEL_AUTHENTICATED, False, CODE_UNAUTHORIZED, "凭据不含 uid")
    if not credential.verified:
        return Check(LEVEL_AUTHENTICATED, False, CODE_UNAUTHORIZED, "凭据未验签")
    if account is not None and account.authz_epoch:
        # 账号侧纪元更高 ⇒ 这把凭据签发于「上一次授权状态」，已被轮换作废。
        if int(credential.authz_epoch or 0) < int(account.authz_epoch):
            return Check(
                LEVEL_AUTHENTICATED,
                False,
                CODE_TOKEN_EXPIRED,
                f"authz_epoch {credential.authz_epoch} < {account.authz_epoch}",
            )
    return Check(LEVEL_AUTHENTICATED, True, "", f"uid={uid}")


def _check_account_active(credential: Credential | None, account: Account | None) -> Check:
    if credential is None or not credential.normalized_uid:
        return Check(LEVEL_ACCOUNT_ACTIVE, False, CODE_UNAUTHORIZED, "无主体")
    if account is None:
        return Check(
            LEVEL_ACCOUNT_ACTIVE,
            False,
            CODE_UNAUTHORIZED,
            "账号不在账上（fail closed，不假定 active）",
        )
    if not account.status_known:
        return Check(
            LEVEL_ACCOUNT_ACTIVE,
            False,
            CODE_UNAUTHORIZED,
            f"status 不可得 source={account.source or '-'}（fail closed）",
        )
    if not account.active:
        return Check(
            LEVEL_ACCOUNT_ACTIVE,
            False,
            CODE_ACCOUNT_DISABLED,
            f"status={account.status}",
        )
    return Check(LEVEL_ACCOUNT_ACTIVE, True, "", f"kind={account.kind or '-'}")


#: legacy 放行的日志限流间隔（按 uid，各自计时）：存量凭据「放行但留痕」，
#: 一个高频 agent 不该把日志刷爆。
LEGACY_WARN_INTERVAL_MS = 3_600_000
_legacy_warned_at: dict[str, int] = {}


def _warn_legacy_unbound(uid: str, now_ms: int) -> None:
    """``legacy_unbound`` 的 warning（每个 uid 每小时最多一条）。

    为什么只是 warning 不是拒绝：这批凭据是在「归属」概念落地**之前**签发的，
    升级当天全部失效会把整个智能体集群按在地上（卡片验收：legacy 旧 key 不因本次
    升级失效）。但放行必须**留痕**，否则这批「无主」凭据会安静地跑到天荒地老。
    """
    last = _legacy_warned_at.get(uid)
    if last is not None and now_ms - last < LEGACY_WARN_INTERVAL_MS:
        return
    if len(_legacy_warned_at) > 4096:  # 长期运行不留无界字典
        _legacy_warned_at.clear()
    _legacy_warned_at[uid] = now_ms
    logger.warning(
        "ownership: 放行 legacy 未绑定凭据 uid=%s（authz_revision=0 且 owner_uid 非空）；"
        "请 `shepherd ownership request/confirm` 后重新铸造凭据",
        uid,
    )


def _check_ownership(
    credential: Credential | None,
    account: Account | None,
    *,
    conn: sqlite3.Connection | None,
    now_ms: int,
) -> tuple[Check, int, bool]:
    """第三级 · 归属（#28 P1b）—— 只对 ``kind=agent`` 生效。

    返回 ``(判定, 凭据版本, legacy_unbound)``：后两项是放行后要带进上下文的
    **归属事实**（P2 的 grant 判定直接用，不再回查账本）。

    顺序与各自的稳定码（每一步都是**独立**的拒绝理由，不合并成一个「无权」）：

    1. **只认智能体**：人类 / app 主体直接通过 —— 归属是 agent→human 的关系，
       把它们卷进来只会凭空多一个失败点（卡片硬边界：零回归）。
    2. **没有可用的绑定**：``authz_revision == 0`` 且凭据 ``owner_uid`` 非空 ⇒ **legacy
       放行**（标记 + 限流 warning）；否则 ``agent_not_bound``。
       「账本不存在 / 读不到」「账本在、但没有 ``agent_ownership`` 表」都算这一档 ——
       与领域层 :func:`shepherd.identity_ownership.binding_of` 的契约一致：
       ``None`` 的语义是「没有可用的归属事实」，调用方一律 fail closed，
       **不得**当成放行。这里刻意不发明第二个口径（不把缺账本说成 503）：本级的
       五个码全是 403，客户端按 code 决定下一步即可。
    3. **绑定不是 active** ⇒ ``binding_revoked``（「还没申请」与「被收回过」分开报，
       处理动作不同：一个去申请，一个先谈再重新确认）。
    4. **版本不相等** ⇒ ``authz_stale``（存量 0 版本与真实绑定版本必然不等；reconcile
       路径是重新铸造，不是回填）。
    5. **绑定 owner 与凭据 owner 不一致** ⇒ ``owner_mismatch``
       （🔴 不静默改成绑定的 owner：那就是「凭据属性的 owner 漂移」这个老毛病）。
    6. **owner 主体不存在 / 已停用** ⇒ ``owner_inactive``（归属链断了）。
    """
    revision = int(credential.authz_revision or 0) if credential is not None else 0
    uid = credential.normalized_uid if credential is not None else ""
    kind = str(account.kind or "").strip().lower() if account is not None else ""
    if kind != "agent":
        return (
            Check(
                LEVEL_OWNERSHIP,
                True,
                "",
                f"kind={kind or '-'}（非智能体不参与归属判定）",
            ),
            revision,
            False,
        )

    binding = ownership.binding_of(uid)
    if binding is None:
        owner = str(credential.owner_uid or "").strip() if credential is not None else ""
        if revision == 0 and owner:
            _warn_legacy_unbound(uid, now_ms)
            return (
                Check(
                    LEVEL_OWNERSHIP,
                    True,
                    "",
                    f"legacy 放行（无绑定，owner={owner}，revision=0）",
                ),
                revision,
                True,
            )
        return (
            Check(
                LEVEL_OWNERSHIP,
                False,
                CODE_AGENT_NOT_BOUND,
                f"没有 active 归属绑定（revision={revision} owner={owner or '-'}；"
                "先 shepherd ownership request/confirm 再铸凭据）",
            ),
            revision,
            False,
        )

    if str(binding.status or "") != "active":
        return (
            Check(
                LEVEL_OWNERSHIP,
                False,
                CODE_BINDING_REVOKED,
                f"绑定状态 {binding.status}（owner={binding.owner_uid or '-'}），"
                "需重新申请确认",
            ),
            revision,
            False,
        )

    binding_revision = int(binding.effective_credential_revision or 0)
    if binding_revision != revision:
        return (
            Check(
                LEVEL_OWNERSHIP,
                False,
                CODE_AUTHZ_STALE,
                f"凭据纪元 {revision} ≠ 绑定凭据纪元 {binding_revision}"
                + ("（存量凭据，重新铸造后再用）" if revision == 0 else "（重新铸造后再用）"),
            ),
            revision,
            False,
        )

    registered_owner = str(credential.owner_uid or "").strip() if credential is not None else ""
    if str(binding.owner_uid or "").strip() != registered_owner:
        return (
            Check(
                LEVEL_OWNERSHIP,
                False,
                CODE_OWNER_MISMATCH,
                f"绑定 owner={binding.owner_uid or '-'} 与凭据 owner="
                f"{registered_owner or '-'} 不一致（不静默改写，重新铸造）",
            ),
            revision,
            False,
        )

    owner_account = resolve_account(binding.owner_uid, conn=conn)
    if owner_account is None:
        return (
            Check(
                LEVEL_OWNERSHIP,
                False,
                CODE_OWNER_INACTIVE,
                f"owner={binding.owner_uid or '-'} 不在账上（fail closed）",
            ),
            revision,
            False,
        )
    if not owner_account.active:
        return (
            Check(
                LEVEL_OWNERSHIP,
                False,
                CODE_OWNER_INACTIVE,
                f"owner={binding.owner_uid} status={owner_account.status}",
            ),
            revision,
            False,
        )
    return (
        Check(
            LEVEL_OWNERSHIP,
            True,
            "",
            f"owner={binding.owner_uid} revision={binding_revision}",
        ),
        revision,
        False,
    )


def _check_grant(
    credential: Credential | None,
    *,
    acting_as: str,
    action: str,
    project_id: str = "",
    owner_uid: str = "",
    conn: sqlite3.Connection | None = None,
) -> Check:
    """第四级 · 授权（#51 P5a）—— 只对 ``kind=agent`` 生效。

    判的是「这次动作要的作用域，这个智能体有没有」。三件事**刻意分开报**：

    1. 动作用的作用域**永不授予智能体**（``grant_policy.ACTION_GRANT_SCOPE`` 里显式
       ``None``：验收 / Gate 裁定 / 销毁项目……）⇒ ``grant_missing``，detail 里写明
       「永不授予」—— 这与「还没授」处理动作不同（前者找谁都没用）。
    2. 作用域存在、但授权表里没有 ⇒ ``grant_missing``。
    3. 动作根本不在 ``authz.ACTION_MIN_ROLE`` 里 ⇒ ``unknown_action``（fail closed）：
       一个不认识的 action 不能因为「查不到映射」就当成「不需要授权」。

    ``acting_as=owner`` 时查 ``:owner`` 列（``grant_policy.action_owner_scope``）：
    **不**接受用 self 作用域顶替 —— 那会让「以 owner 身份读 issue」靠一条 self 授权
    伪装出来（设计 §四「作用域自带身份维度」）。

    授权是**天花板**，不是 ACL 替代品：这里给的是「能不能做这类事」，项目成员与角色
    仍由下一级判定。

    #395：``acting_as=owner`` 且授权表里有 ``owner:delegate`` 时，视为已覆盖
    ``ACTION_OWNER_GRANT_SCOPE`` 的所有非 ``None`` 项（含退回 self 作用域的几项）——
    这是 owner 一次性打开的「默认授权」，省掉逐项 ``:owner`` 授权，**不**省掉
    ``X-Shepherd-Acting-As: owner`` 这个身份声明，也**不**覆盖永不授予的动作。
    """
    uid = credential.normalized_uid if credential is not None else ""
    act = str(action or "").strip()
    if not uid:
        return Check(LEVEL_GRANT, False, CODE_UNAUTHORIZED, "无主体")

    scope = grant_policy.scope_for_action(act, acting_as)
    if scope is None:
        if act in authz.ACTION_MIN_ROLE:
            return Check(
                LEVEL_GRANT,
                False,
                CODE_GRANT_MISSING,
                f"action={act} 永不授予智能体（授权清单里显式为 None）",
            )
        return Check(
            LEVEL_GRANT, False, CODE_UNKNOWN_ACTION, f"未知 action={act}（fail closed）"
        )

    grants = ownership.grant_rows_of(uid)
    # 查哪一列由**作用域自己**决定（``:owner`` ⇒ owner 列）。owner 模式撞上没有
    # owner 变体的作用域时，映射退回 self 作用域，这里也随它退回 self 列 ——
    # 否则「退回」等于「永远查不到」。
    dimension = grant_policy.lookup_dimension(scope, acting_as)
    # #395 · 默认授权开关（``owner:delegate``）：只在 ``acting_as=owner`` 时生效，
    # 覆盖 owner 映射表的全部非 ``None`` 项（含上面那几项 self 回退）。永不授予的
    # 动作在 ``scope is None`` 那一步就已经拒了，走不到这里；项目角色与 owner
    # 天花板在下一级照常判（这一级只是授权）。
    delegated = grant_policy.owner_delegation_covers(grants, acting_as)
    if not delegated and not grant_policy.has_scope(uid, scope, dimension, grants=grants):
        detail = (
            f"action={act} 需要 scope={scope} acting_as={acting_as}："
            f"现有授权 {len(grants)} 项未覆盖（fail closed）"
        )
        # #147 · 诊断：角色已经够做这个 action 时，明确说出「缺的只是全局 grant scope」，
        # 并给一条可执行的下一次命令。只读角色 / 只加 detail 与 details，**不改**判定
        # 结果、level/code，也不改变检查顺序（授权级仍先于项目级）。
        details: dict[str, Any] = {}
        role_uid = (
            str(owner_uid or "").strip()
            if grant_policy.normalize_acting_as(acting_as) == grant_policy.ACTING_AS_OWNER
            else uid
        )
        project_role = ""
        if project_id and role_uid:
            try:
                project_role = str(authz.role_of(role_uid, project_id, conn=conn) or "")
            except Exception:  # noqa: BLE001 - 无法查角色 ⇒ 保持原错误语义，不误报
                project_role = ""
        if project_role and project_role in authz.ROLE_ORDER:
            satisfied = grant_policy.role_meets_action(project_role, act)
            details["role_satisfied"] = satisfied
            details["missing_scope"] = scope
            details["project_role"] = project_role
            if satisfied:
                cmd_actor = str(
                    owner_uid
                    or (credential.owner_uid if credential is not None else "")
                    or ""
                ).strip()
                next_action = grant_policy.grants_set_command(
                    uid,
                    cmd_actor,
                    [str(g.scope) for g in grants] + [scope],
                )
                details["next_action"] = next_action
                detail = (
                    f"action={act} 需要 scope={scope} acting_as={acting_as}："
                    f"现有授权 {len(grants)} 项未覆盖；role_satisfied=true"
                    f"（project_role={project_role}，缺的是全局 grant scope）；"
                    f"next_action={next_action}（fail closed）"
                )
        return Check(
            LEVEL_GRANT,
            False,
            CODE_GRANT_MISSING,
            detail,
            details,
        )
    return Check(
        LEVEL_GRANT,
        True,
        "",
        f"action={act} scope={scope} acting_as={acting_as}"
        + ("（owner:delegate 默认覆盖）" if delegated else ""),
    )


def _check_project(
    uid: str,
    project_id: str,
    action: str,
    conn: sqlite3.Connection | None,
    *,
    owner_uid: str = "",
    owner_ceiling: bool = False,
) -> Check:
    """第五级 · 项目授权：``uid`` 在该项目里的角色够不够做 ``action``。

    ``owner_ceiling``（#51 P5a）只给 ``kind=agent`` + ``acting_as=self`` 用：智能体
    自己的角色够了还不够，**绑定的 owner 也要够**。理由不是「多一道检查更安全」，
    而是权力来源：以 ``self`` 身份做的事，用的是「owner 把这件事交给了它」的授权 ——
    owner 自己在目标项目里都做不了的事，不该由它的分身代做（否则就是一个绕过 owner
    自身角色的提权面）。

    **天花板只对「owner 在该项目里有成员行」生效**：owner 若不是这个项目的成员，
    就没有一个可以施加的上限（智能体的项目权限来自项目管理员把它拉进项目这件事）。
    这一条是**边界声明**，不是遗漏 —— 见下面 ``CODE_FORBIDDEN_PROJECT`` 分支。

    ``acting_as=owner`` 时不叠加这一条：那时项目角色**本来就按 owner 算**，
    再判一次是同一件事。

    失败码分三档，互不替代：acting 身份不是成员 ⇒ ``forbidden_project``（对外 404）；
    角色不足 ⇒ ``forbidden_role``；owner 角色不足 ⇒ ``owner_forbidden_role``。
    """
    decision = authz.may(uid, project_id, action, conn=conn)
    if not decision.allowed:
        return Check(
            LEVEL_PROJECT_AUTHORIZED,
            False,
            decision.code,
            f"action={action} role={decision.role or '-'} {decision.detail}".strip(),
        )
    if owner_ceiling:
        owner = str(owner_uid or "").strip()
        if not owner:
            # 绑定有效却拿不到 owner？只能是脏数据 —— 不放行，也不猜一个 owner 出来。
            return Check(
                LEVEL_PROJECT_AUTHORIZED,
                False,
                CODE_OWNER_FORBIDDEN_ROLE,
                f"action={action} owner 不可得（fail closed）",
            )
        owner_decision = authz.may(owner, project_id, action, conn=conn)
        if not owner_decision.allowed:
            if owner_decision.code == authz.CODE_FORBIDDEN_PROJECT:
                # owner 在这个项目里**没有成员行** ⇒ 没有天花板可施加。
                #
                # 天花板的前提是「owner 在这个项目里表达过一个上限」。不是成员，就没有
                # 那个上限：此时智能体的项目权限来自**项目管理员把它拉进来**（成员管理
                # 本身是 owner 档动作），不是 owner 转移过来的。若在这里一律拒，所有
                # 「把智能体加进项目、owner 本人不加」的既有部署与用例会在升级当天全
                # 挂掉，而且 403 把责任指向一个可能根本没权限加自己进项目的人。
                #
                # 反过来也要说清：这不是放行 owner 的越权 —— 智能体自己的角色（上一段
                # ``decision``）仍然要够，只是不再被一个「不存在的上限」二次折算。
                pass
            else:
                return Check(
                    LEVEL_PROJECT_AUTHORIZED,
                    False,
                    CODE_OWNER_FORBIDDEN_ROLE,
                    f"action={action} owner={owner} owner_role={owner_decision.role or '-'}"
                    f"（{owner_decision.code}）",
                )
    return Check(
        LEVEL_PROJECT_AUTHORIZED, True, "", f"role={decision.role} action={action}"
    )


def active_claim(
    conn: sqlite3.Connection | None,
    task_id: str,
    *,
    uid: str = "",
    now_ms: int = 0,
) -> sqlite3.Row | None:
    """该任务**未过期**的 active 领取（``uid`` 给了就只看这个人的）。

    时间判定用服务端时间（设计 §7.1）：调用方把「现在」传进来，本函数不读时钟。

    🔴 0.6.0 · #408：租约到期只在项目 ``claim_lease_expiry='lazy'`` 时才算过期。
    ``off``（默认）⇒ 只看 ``state='active'``（claim 在显式释放前一直有效）。
    判据与写侧 ``_expire_claims`` / 读面 ``effective_state`` 同源
    （``flow/claim_lease_expiry.py``）。
    """
    if conn is None or not task_id or not guard.has_table(conn, "task_claims"):
        return None
    now = int(now_ms or guard.now_ms())
    lazy = claim_lease_store.task_lease_expires_implicitly(conn, str(task_id))
    clause, clause_args = claim_lease_store.active_claim_where(lazy=lazy, now_ms=now)
    sql = (
        "SELECT claim_id, task_id, uid, agent_id, fence, lease_expires_at_ms, state "
        f"FROM task_claims WHERE task_id = ? AND {clause}"
    )
    params: list[Any] = [str(task_id), *clause_args]
    if uid:
        sql += " AND uid = ?"
        params.append(str(uid))
    sql += " ORDER BY fence DESC LIMIT 1"
    try:
        return conn.execute(sql, tuple(params)).fetchone()
    except Exception:  # noqa: BLE001 - 脏表按「没有有效租约」处理
        return None


def _check_task_responsible(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    uid: str,
    now_ms: int,
) -> tuple[Check, sqlite3.Row | None, sqlite3.Row | None]:
    """判「这条任务该不该你做」：派发对象，或持有效租约的接管者。

    🔴 只看 ``flow_tasks.assignee`` 与 ``task_claims``（含租约到期时间）。
    **不看**执行体是否连着、是否在跑 —— 那是执行面的事实，不是权威面的判据。
    """
    if not guard.has_table(conn, "flow_tasks"):
        return (
            Check(LEVEL_TASK_RESPONSIBLE, False, CODE_TASK_NOT_FOUND, "flow_tasks 不存在"),
            None,
            None,
        )
    try:
        task = conn.execute(
            "SELECT id, assignee, status, issue_id FROM flow_tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        task = None
    if task is None:
        return (
            Check(LEVEL_TASK_RESPONSIBLE, False, CODE_TASK_NOT_FOUND, f"task={task_id}"),
            None,
            None,
        )

    assignee = str(task["assignee"] or "").strip()
    if not assignee:
        return (
            Check(LEVEL_TASK_RESPONSIBLE, True, "", "未派发（assignee 空）"),
            task,
            None,
        )
    if assignee == uid:
        return Check(LEVEL_TASK_RESPONSIBLE, True, "", "派发对象"), task, None

    claim = active_claim(conn, task_id, uid=uid, now_ms=now_ms)
    if claim is not None:
        return (
            Check(
                LEVEL_TASK_RESPONSIBLE,
                True,
                "",
                f"接管者 claim={claim['claim_id']} fence={claim['fence']}",
            ),
            task,
            claim,
        )
    return (
        Check(
            LEVEL_TASK_RESPONSIBLE,
            False,
            CODE_NOT_TASK_RESPONSIBLE,
            f"assignee={assignee} 且无本主体有效租约",
        ),
        task,
        None,
    )


def project_of_story(conn: sqlite3.Connection | None, story_id: str) -> str:
    """Issue 的项目归属 —— 真相在 ``issues.project_id``。"""
    if conn is None or not story_id:
        return ""
    try:
        row = conn.execute(
            "SELECT project_id FROM issues WHERE id = ?", (story_id,)
        ).fetchone()
        return str(row[0] or "").strip() if row is not None else ""
    except Exception:  # noqa: BLE001
        return ""


# ── 对外唯一入口 ──────────────────────────────────────────────────────────

def verified_subject(
    credential: Credential | None,
    *,
    conn: sqlite3.Connection | None = None,
    project_id: str = "",
    action: str = "",
    task_id: str = "",
    now_ms: int | None = None,
    account: Account | None = None,
    owner_resolver: Callable[[str], str] | None = None,
    check_ownership: bool = True,
) -> Subject:
    """凭据 → 主体。六级逐级判定，**失败即停**，返回已评估的那几级。

    Args:
        credential: 通信层验签后的凭据（``None`` ⇒ 必然第一级就拒）
        conn: 复用调用方连接（**命令服务在事务内调用它**，判定与写入同一事务）
        project_id: 给了才判项目级（``action`` 也必须给）
        action: ``authz.ACTION_MIN_ROLE`` 里的动作名（给了才判授权级）
        task_id: 给了才判任务级
        now_ms: 「现在」（租约过期判定用；测试可注入）
        account: 显式账号事实（接口层已解析时直接传，避免重复取数）
        owner_resolver: 责任主体解析器（牧笛侧归属的唯一注入点）
        check_ownership: 是否判**归属级**（缺省 ``True``，现有行为逐字不变）。
            ``False`` **只给「申请归属」那一个端点**（#28 P2a）用：尚未绑定的 agent
            要能发起申请，否则「先有绑定才能申请绑定」是个死锁。关掉这一级**不关**
            凭据级 / 账号级 / ``kind == "agent"`` / 路径 uid 与凭据 uid 一致 ——
            那些判据在上层（``api/app.py`` 的 handler）照旧执行。
            #51 P5a 起这一级同时也是**授权级的前提**：没判归属就没有绑定可谈授权，
            所以 ``False`` 时授权级也不评估。

    Returns:
        :class:`Subject`。``verified`` 为真才允许继续写；否则看 ``code`` / ``failed_level``。
    """
    # 第 3/4 级要读任务与成员表：没有外部连接时自己开一个**只读**的（绝不建库）。
    owned_conn = conn is None
    conn = conn if conn is not None else guard.connect_existing()
    try:
        return _evaluate(
            credential,
            conn=conn,
            project_id=project_id,
            action=action,
            task_id=task_id,
            now_ms=now_ms,
            account=account,
            owner_resolver=owner_resolver,
            check_ownership=check_ownership,
        )
    finally:
        if owned_conn:
            guard.close_quietly(conn)


def _evaluate(
    credential: Credential | None,
    *,
    conn: sqlite3.Connection | None,
    project_id: str,
    action: str,
    task_id: str,
    now_ms: int | None,
    account: Account | None,
    owner_resolver: Callable[[str], str] | None,
    check_ownership: bool = True,
) -> Subject:
    """六级判定的实现体（连接由 :func:`verified_subject` 负责开合）。"""
    uid = credential.normalized_uid if credential is not None else ""
    checks: list[Check] = []

    acct = account if account is not None else (resolve_account(uid, conn=conn) if uid else None)

    authenticated = _check_authenticated(credential, acct)
    checks.append(authenticated)
    if not authenticated.ok:
        return Subject(uid=uid, project_id=project_id, task_id=task_id, checks=tuple(checks))

    active = _check_account_active(credential, acct)
    checks.append(active)
    if not active.ok:
        return Subject(
            uid=uid,
            kind=acct.kind if acct else "",
            handle=acct.handle if acct else "",
            project_id=project_id,
            task_id=task_id,
            checks=tuple(checks),
        )

    owner_uid = resolve_owner(
        uid,
        conn=conn,
        account=acct,
        owner_resolver=owner_resolver,
        credential_owner_uid=credential.owner_uid if credential is not None else "",
    )
    acting_as = (
        credential.normalized_acting_as
        if credential is not None
        else grant_policy.ACTING_AS_SELF
    )
    kind = str(acct.kind or "").strip().lower() if acct is not None else ""
    subject_kwargs: dict[str, Any] = {
        "uid": uid,
        "owner_uid": owner_uid,
        "kind": acct.kind if acct else "",
        "handle": acct.handle if acct else "",
        "project_id": project_id,
        "task_id": task_id,
        "acting_as": acting_as,
        # #393：真实操作者。空串 = 与 uid 同一人（非代理调用）；代理调用时
        # 写真实 human（``derive_agent_credential`` 填的）。
        "actor_uid": str(credential.actor_uid or "").strip() if credential is not None else "",
    }

    # #51 P5a · 「代表谁行动」只能用在智能体凭据上：人类 / app 本来就只有自己的身份，
    # 给它们一个 owner 维度不是「多一种用法」，而是把「这个人是谁」变成可声明的参数。
    # 400 一档（请求形状错），并且**先于**归属级报出来。
    if acting_as != grant_policy.ACTING_AS_SELF and kind != "agent":
        checks.append(
            Check(
                LEVEL_GRANT,
                False,
                CODE_ACTING_AS_NOT_SUPPORTED,
                f"acting_as={acting_as} 只对 kind=agent 有意义（当前 kind={kind or '-'}）",
            )
        )
        return Subject(**subject_kwargs, checks=tuple(checks))

    # 第三级 · 归属（#28 P1b）：先证明「你是谁、还活着」，再证明「你归谁」，
    # 最后才谈「你在项目里够不够格 / 这条任务是不是你的」。
    # 只对 kind=agent 生效；人类 / app 在这一级直接通过（零回归）。
    #
    # #28 P2a：``check_ownership=False`` 时**不评估**这一级（唯一调用点是「申请归属」
    # 端点）。不评估 = 不进 ``checks`` ⇒ ``verified`` 仍要求「评估过的全通过」，
    # 不会把跳过当成通过。
    legacy_unbound = False
    if check_ownership:
        ownership_check, authz_revision, legacy_unbound = _check_ownership(
            credential,
            acct,
            conn=conn,
            now_ms=int(now_ms if now_ms is not None else guard.now_ms()),
        )
        subject_kwargs["authz_revision"] = authz_revision
        subject_kwargs["legacy_unbound"] = legacy_unbound
        checks.append(ownership_check)
        if not ownership_check.ok:
            return Subject(**subject_kwargs, checks=tuple(checks))

    # 第四级 · 授权（#51 P5a）：只对 ``kind=agent`` 生效，且只在「有动作」时可判。
    #
    # 三个**不评估**的口径（都写出来，别让读者去猜）：
    #   * 人类 / app —— 它们没有授权表，权限就是项目角色（零回归）；
    #   * ``check_ownership=False`` —— 「申请归属」那个 bootstrap 端点，尚未绑定更谈不上授权；
    #   * ``legacy_unbound`` —— 存量凭据**放行但留痕**（卡片：不因本次升级失效），
    #     不替它回填授权（回填是运维的显式动作，见 ``ownership backfill-grants``）；
    #   * 没有 ``action`` 的调用（读自己的绑定等）—— 没有「要授权的那件事」。
    if (
        check_ownership
        and kind == "agent"
        and not legacy_unbound
        and str(action or "").strip()
    ):
        grant_check = _check_grant(
            credential,
            acting_as=acting_as,
            action=str(action).strip(),
            project_id=project_id,
            owner_uid=owner_uid,
            conn=conn,
        )
        checks.append(grant_check)
        if not grant_check.ok:
            return Subject(**subject_kwargs, checks=tuple(checks))

    if project_id and action:
        # ``self`` ⇒ 项目角色按智能体算，但 owner 的角色也要够（owner 天花板）；
        # ``owner`` ⇒ 直接用 owner 的身份判（那时两者是同一件事，不重复判）。
        owner_mode = acting_as == grant_policy.ACTING_AS_OWNER
        project_check = _check_project(
            owner_uid if owner_mode else uid,
            project_id,
            action,
            conn,
            owner_uid=owner_uid,
            owner_ceiling=(kind == "agent" and not legacy_unbound and not owner_mode),
        )
        checks.append(project_check)
        if not project_check.ok:
            return Subject(**subject_kwargs, project_role="", checks=tuple(checks))
        subject_kwargs["project_role"] = _role_of(
            owner_uid if owner_mode else uid, project_id, conn
        )

    if task_id:
        now = int(now_ms if now_ms is not None else guard.now_ms())
        task_check, task_row, claim_row = _check_task_responsible(
            conn, task_id=task_id, uid=uid, now_ms=now
        )
        checks.append(task_check)
        if not task_check.ok:
            return Subject(**subject_kwargs, checks=tuple(checks))
        if task_row is not None:
            subject_kwargs["story_id"] = str(task_row["issue_id"] or "")
            subject_kwargs["task_status"] = str(task_row["status"] or "")
            if not subject_kwargs["project_id"]:
                subject_kwargs["project_id"] = project_of_story(
                    conn, subject_kwargs["story_id"]
                )
        if claim_row is not None:
            subject_kwargs["claim_id"] = str(claim_row["claim_id"] or "")
            subject_kwargs["claim_fence"] = int(claim_row["fence"] or 0)

    return Subject(**subject_kwargs, checks=tuple(checks))


def _role_of(uid: str, project_id: str, conn: sqlite3.Connection | None) -> str:
    try:
        return authz.role_of(uid, project_id, conn=conn) or ""
    except Exception:  # noqa: BLE001 - 角色读不到不影响「已授权」这一结论
        return ""


__all__ = [
    "ACTING_AS_CODES",
    "CODE_ACCOUNT_DISABLED",
    "CODE_ACTING_AS_NOT_SUPPORTED",
    "CODE_AGENT_NOT_BOUND",
    "CODE_AUTHZ_STALE",
    "CODE_AUTHZ_UNAVAILABLE",
    "CODE_BINDING_REVOKED",
    "CODE_FORBIDDEN_PROJECT",
    "CODE_FORBIDDEN_ROLE",
    "CODE_GRANT_MISSING",
    "CODE_INVALID_ACTING_AS",
    "CODE_INVALID_ARGUMENT",
    "CODE_NOT_TASK_ASSIGNEE",
    "CODE_NOT_TASK_RESPONSIBLE",
    "CODE_OWNER_FORBIDDEN_ROLE",
    "CODE_OWNER_INACTIVE",
    "CODE_OWNER_MISMATCH",
    "CODE_TASK_NOT_FOUND",
    "CODE_TOKEN_EXPIRED",
    "CODE_UNAUTHORIZED",
    "CODE_UNKNOWN_ACTION",
    "GRANT_CODES",
    "LEGACY_WARN_INTERVAL_MS",
    "LEVELS",
    "LEVEL_ACCOUNT_ACTIVE",
    "LEVEL_AUTHENTICATED",
    "LEVEL_GRANT",
    "LEVEL_OWNERSHIP",
    "LEVEL_PROJECT_AUTHORIZED",
    "LEVEL_TASK_RESPONSIBLE",
    "ONLINE_IS_NOT_A_LEVEL",
    "OWNERSHIP_CODES",
    "active_claim",
    "Account",
    "AuthzSubject",
    "Check",
    "Credential",
    "Subject",
    "build_credential",
    "credential_for_profile",
    "derive_agent_credential",
    "profile_binding_facts",
    "project_of_story",
    "resolve_account",
    "resolve_owner",
    "verified_subject",
]
