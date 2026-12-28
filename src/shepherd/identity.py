"""身份单一出口 · Agent identity — 本机身份**只在这里**求值。

真源：``docs/design/account-identity.md`` §七（客户端）/ §十（验收）

问题 · Why
----------
身份此前在**三处各自拼装**（适配器工厂、出站通道、消息工具），只有第一处可配
``agent_id`` ⇒ 可能出现「注册成 A、发消息自称 B」。本模块把身份收成**一个出口**：

===============  ==========================================================
|:func:`uid`      本 profile 的 16 位 uid（唯一地址；**不做任何解析**）
|:func:`handle`   人类可读短名（全局唯一，可改）
|:func:`agent_key` 出站凭据（明文只落 ``agent.json``）
|:func:`agent_id` **出站身份唯一出口**：有身份 ⇒ uid；没有 ⇒ 调用方 ``explicit``
|                / ``deployment.flute.agent_id``；都没有 ⇒ 存量兼容回落
|                ``shepherd:<profile>``（回落**只在本文件出现**，别处一律调它）
|:func:`authz_uid` **鉴权用 uid**：``agent.json`` 的 uid，或把配置的
|                ``deployment.flute.agent_id`` 按身份账本解析成 uid；解析不到 ⇒ ``""``
|                （存量回落串不参与鉴权）
===============  ==========================================================

数据源 · Source
---------------
``$SHEPHERD_HOME/profiles/<profile>/agent.json``（**0600**）::

    {"uid": "...", "handle": "...", "agent_key": "...", "display_name": "..."}

身份是 **profile 级**（每个智能体一个 uid），不是实例级；实例级只放注册口令
（``$SHEPHERD_HOME/agent-invite``，0600）。环境变量
``SHEPHERD_AGENT_UID`` / ``SHEPHERD_AGENT_KEY`` 是**兜底**（文件缺该字段时才读；
测试与一次性排查用）。

纪律 · Discipline
-----------------
- **不解析 uid**：它是 16 位 Crockford Base32（``0-9`` + ``A-Z`` 去掉 ``I L O U``），
  没有结构、没有前缀、没有 profile 名。任何 ``split()`` / ``startswith("shepherd:")``
  都是错的；需要归属请查目录。
- **形状不合格直接报错**（:class:`IdentityError`），不静默降级 ——
  「查不到」可以是空串，「不像」必须响亮。
- **首次启动注册不阻塞网关**：:func:`ensure_registered` 永不抛错，失败只 WARN 一次并说清
  缺什么（无端点 / 无口令 / 网络错 / 409 撞 handle）。

Design: ``docs/design/account-identity.md`` §七 · §八（迁移）
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import tempfile
from typing import Any

from . import paths

logger = logging.getLogger(__name__)

#: uid 校验式（与牧笛侧 ``identity.UID_PATTERN`` 同一真源口径）· uid shape.
UID_PATTERN = re.compile(r"^[0-9A-HJKMNP-TV-Z]{16}$")

#: uid 字母表（Crockford Base32，去掉 I L O U）· uid alphabet.
UID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def mint_uid() -> str:
    """铸造一个 uid —— **内核是唯一铸币者**（统一 UID 设计 §3）。

    只为「本 profile 还没有身份」时使用：先铸、带号注册、以服务端返回为准落盘。
    服务端若已存在同一 legacy 身份的账号，会接管并返回既有 uid（``adopted``），
    此时本地候选号作废 —— 绝不覆盖既有身份。
    """
    return "".join(secrets.choice(UID_ALPHABET) for _ in range(16))

#: 本 profile 的身份文件（0600）· Per-profile identity file.
AGENT_FILE_NAME = "agent.json"
#: 实例级注册口令（0600）· Instance-level registration invite code.
INVITE_FILE_NAME = "agent-invite"
#: 存量身份前缀 —— **只有** :func:`agent_id` 的回落分支用它。
LEGACY_ID_PREFIX = "shepherd:"
#: 注册时申报的框架名 · Framework name reported at registration.
DEFAULT_FRAMEWORK = "shepherd"
#: 牧笛 HTTP 接口根的后缀（配置文件里常见的写法是不带版本的服务根）。
FLUTE_API_SUFFIX = "/api/v1"
#: 牧笛出站接口根的**唯一默认值** —— 工具 / 通道一律经 :func:`flute_api_base` 取，
#: 不许在别处再写一份 endpoint 字面量（写死一份 = 该部署的出站永远打到本机）。
DEFAULT_FLUTE_ENDPOINT = "http://127.0.0.1:8765"
#: 旧环境变量名 —— 只为兼容存量部署，**只在本模块**读（一次性 deprecation 警告）。
#: 其它模块不得再读它们；新部署一律用 ``SHEPHERD_FLUTE_ENDPOINT``。
LEGACY_FLUTE_ENV_KEYS = ("SHEPHERD_FLUTE_URL", "FLUTE_URL")
_legacy_flute_env_warned = False
#: 注册超时（秒）—— 不可达时宁可慢 5 秒也不要卡死网关启动。
REGISTER_TIMEOUT = 5.0

_HANDLE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{2,31}$")


class IdentityError(RuntimeError):
    """身份文件或注册流程的**显式**失败（不静默降级）。"""


# ── 基础路径 · Paths ──────────────────────────────────────────────────


def current_profile() -> str:
    """本进程的运行 profile（``SHEPHERD_PROFILE`` 的唯一读取点在 roles）· Profile id."""
    from .security.roles import current_profile_id

    return current_profile_id()


def agent_json_path(profile_id: str | None = None) -> str:
    """本 profile 的身份文件路径 · Path of ``agent.json``."""
    return os.path.join(
        paths.get_profile_dir(profile_id or current_profile()), AGENT_FILE_NAME
    )


def invite_path() -> str:
    """实例级注册口令路径（``$SHEPHERD_HOME/agent-invite``，0600）."""
    return os.path.join(paths.get_shepherd_home(), INVITE_FILE_NAME)


# ── uid 校验 · uid validation ─────────────────────────────────────────


def normalize_uid(value: Any, *, source: str = "uid") -> str:
    """归一化并校验 uid：先 ``strip().upper()``，不合格**直接抛错**。

    Args:
        value: 待校验的值（来自 ``agent.json`` / 环境变量 / 注册响应）。
        source: 出错文案里的来源描述（便于定位是哪份文件写坏了）。

    Returns:
        16 位大写 uid。

    Raises:
        IdentityError: 不是字符串 / 形状不合格（不静默降级成 legacy id）。
    """
    if not isinstance(value, str):
        raise IdentityError(
            f"{source} 里的 uid 必须是字符串（收到 {type(value).__name__}）"
        )
    uid = value.strip().upper()
    if not UID_PATTERN.match(uid):
        raise IdentityError(
            f"{source} 里的 uid 形状不合格：{value!r}"
            "（需 16 位 Crockford Base32，即 0-9 与 A-Z 去掉 I L O U）"
        )
    return uid


def is_uid(value: Any) -> bool:
    """宽松判断（不抛错）· True when *value* looks like a uid."""
    try:
        normalize_uid(value)
    except IdentityError:
        return False
    return True


# ── 身份文件读取 · Reading agent.json ─────────────────────────────────


def _load_agent_file(profile_id: str | None = None) -> dict[str, Any]:
    """读身份文件；不存在 ⇒ ``{}``（存量部署的正常状态）。

    Raises:
        IdentityError: JSON 坏 / 顶层不是对象 / 文件存在但读不了
            —— 「文件在但读不懂」是配置错误，不能当成「未注册」。
    """
    path = agent_json_path(profile_id)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        raise IdentityError(f"身份文件 {path} 不是合法 JSON：{exc}") from exc
    except OSError as exc:
        raise IdentityError(f"读不了身份文件 {path}：{exc}") from exc
    if not isinstance(data, dict):
        raise IdentityError(
            f"身份文件 {path} 顶层必须是 JSON 对象（实际是 {type(data).__name__}）"
        )
    return data


def _field(data: dict[str, Any], name: str, env_name: str) -> str:
    """取一个身份字段：**文件优先，环境变量兜底**（文件缺该字段时才读 env）。"""
    value = str(data.get(name) or "").strip()
    if value:
        return value
    return str(os.environ.get(env_name) or "").strip()


# ── 身份读取 · Identity accessors ─────────────────────────────────────


def uid(profile_id: str | None = None) -> str:
    """本 profile 的 uid（未注册 ⇒ ``""``）· This profile's uid.

    Raises:
        IdentityError: 文件里有 uid 但形状不合格（**不**降级成 legacy id）。
    """
    data = _load_agent_file(profile_id)
    raw = _field(data, "uid", "SHEPHERD_AGENT_UID")
    if not raw:
        return ""
    return normalize_uid(
        raw, source=f"{agent_json_path(profile_id)} / SHEPHERD_AGENT_UID"
    )


def stored_uid(profile_id: str | None = None) -> str:
    """``agent.json`` 里登记的 uid（只读该 profile 的文件，不读进程环境变量兜底）.

    用于按 profile id 解析**任意** profile 的身份：``SHEPHERD_AGENT_UID`` 属于当前
    进程，拿它给别的 profile 兜底会把别人的目标解析成自己。

    Raises:
        IdentityError: 文件在但 JSON 坏 / uid 形状不合格。
    """
    data = _load_agent_file(profile_id)
    raw = str(data.get("uid") or "").strip()
    if not raw:
        return ""
    return normalize_uid(raw, source=agent_json_path(profile_id))


def handle(profile_id: str | None = None) -> str:
    """本 profile 的 handle（未注册 / 文件无该字段 ⇒ ``""``）· Registered handle."""
    value = str(_load_agent_file(profile_id).get("handle") or "").strip()
    return value


def agent_key(profile_id: str | None = None) -> str:
    """本 profile 的出站凭据（未注册 ⇒ ``""``）· Outbound credential.

    🔴 **绝不写日志**：明文只存在于 ``agent.json``（0600）与本进程内存里。
    """
    data = _load_agent_file(profile_id)
    return _field(data, "agent_key", "SHEPHERD_AGENT_KEY")


def display_name(profile_id: str | None = None) -> str:
    """展示名：身份文件里登记的名字优先，否则取 profile 配置的显示名."""
    stored = str(_load_agent_file(profile_id).get("display_name") or "").strip()
    if stored:
        return stored
    return profile_display_name(profile_id)


def profile_display_name(profile_id: str | None = None) -> str:
    """profile 配置里的显示名（真源 ``profiles/<id>/profile.yaml`` 的 ``profile.name``）.

    一条实现：委托 :func:`shepherd.profile_files.display_name`（``mtime`` 缓存、不碰 DB）；
    读不到 ⇒ profile id 本身。**永不抛错**：展示层不该因为配置读失败而挂（查不到就显示 id，
    这是「可发现的缺失」而不是「静默的错误值」）。

    ⚠️ 旧别名 ``profile.display_name`` **不再读**（0.8.0 #102：一个字段一个名字，别名是第二份真相）。
    """
    pid = profile_id or current_profile()
    try:
        from .profile_files import display_name as _profile_display_name

        return _profile_display_name(pid)
    except Exception as exc:  # noqa: BLE001 - 展示层失败只降级成 id
        logger.debug("identity: 读不到 profile %s 的显示名：%s", pid, exc)
        return pid


def configured_agent_id(profile_id: str | None = None) -> str:
    """profile 配置里的出站身份（``deployment.flute.agent_id``）· Configured agent id.

    只读 ``profile.yaml`` 的 ``deployment.flute.agent_id`` 键（不新增配置项）。
    未配 / 读不到配置 ⇒ ``""`` —— 与 :func:`profile_display_name` 同口径：
    配置读取失败只降级成「未配」，不让身份解析整体抛错。
    """
    pid = profile_id or current_profile()
    try:
        from .config_loader import load_profile_config

        deployment = (load_profile_config(pid) or {}).get("deployment") or {}
        flute = deployment.get("flute") or {}
        return str(flute.get("agent_id") or "").strip()
    except Exception as exc:  # noqa: BLE001 - 配置读不到按「未配」处理
        logger.debug("identity: 读不到 profile %s 的 deployment.flute.agent_id：%s", pid, exc)
        return ""


#: 已经提示过「配置了 agent_id 但没有 agent.json」的 profile + 配置值（只提示一次）。
_configured_identity_warned: set[str] = set()

#: 已经 WARN 过「未配牧笛端点 ⇒ 无身份」的 profile（每 profile / 每进程只提示一次，别刷屏）。
_no_endpoint_warned: set[str] = set()


def _warn_configured_without_identity(pid: str, configured: str) -> None:
    """配置了 ``deployment.flute.agent_id`` 却没有 ``agent.json`` ⇒ WARN 一次并点名两值。"""
    key = f"{pid}\x00{configured}"
    if key in _configured_identity_warned:
        return
    _configured_identity_warned.add(key)
    logger.warning(
        "[identity][WARN] ⚠️ profile「%s」没有 agent.json（无 uid），出站身份按 "
        "deployment.flute.agent_id=%s 解析（不再是存量回落 %s）——"
        " 建议完成注册写 agent.json，否则依赖 uid 的归属绑定 / 项目成员判定查不到该 profile",
        pid,
        configured,
        LEGACY_ID_PREFIX + pid,
    )


def _ledger_uid(candidate: str) -> str:
    """把配置的身份串按**身份账本**只读解析成 uid · Resolve configured identity to uid.

    顺序与 :func:`shepherd.uid_res.UIDRes.resolve` 的全局命名空间一致：

    1. 输入本身就是合法 uid 形状 ⇒ 直接归一化返回；
    2. ``identities.handle``（大小写不敏感）；
    3. ``identity_legacy_aliases`` 的 ``<framework>:<profile>`` 存量别名
       （如迁移前已有的 ``hermes:jovi``）。

    只读（账本不存在 / 表缺失 / 读不动 ⇒ ``""``），不建库、不写未识别审计行、不猜。
    """
    value = str(candidate or "").strip()
    if not value:
        return ""
    if is_uid(value):
        return normalize_uid(value)
    try:
        from . import identity_ownership as _ownership
        from .flow import _sqlite_guard as _guard

        conn = _ownership.open_identity_db()
        if conn is None:
            return ""
        try:
            if _guard.has_table(conn, "identities"):
                row = conn.execute(
                    "SELECT uid FROM identities WHERE lower(handle) = ?",
                    (value.lower(),),
                ).fetchone()
                if row is not None:
                    resolved = str(row[0] or "").strip()
                    if resolved:
                        return resolved
            if _guard.has_table(conn, "identity_legacy_aliases"):
                framework, sep, profile = value.partition(":")
                if sep and framework.strip() and profile.strip():
                    row = conn.execute(
                        "SELECT uid FROM identity_legacy_aliases"
                        " WHERE framework = ? AND profile = ?",
                        (framework.strip(), profile.strip()),
                    ).fetchone()
                    if row is not None:
                        resolved = str(row[0] or "").strip()
                        if resolved:
                            return resolved
        finally:
            _guard.close_quietly(conn)
    except Exception as exc:  # noqa: BLE001 - 账本读不动按「查不到」处理（鉴权 fail closed）
        logger.debug("identity: 账本解析配置身份 %r 失败：%s", value, exc)
    return ""


def ledger_uid(candidate: str) -> str:
    """公开的只读账本解析入口 —— 与 :func:`authz_uid` 后两档同一口径。"""
    return _ledger_uid(candidate)


def agent_id(profile_id: str | None = None, *, explicit: str = "") -> str:
    """**出站身份唯一出口** · The single outbound identity entry point.

    取值顺序（四档，前三档是身份，最后一档是存量兼容）：

    1. 有身份（``agent.json`` / ``SHEPHERD_AGENT_UID``）⇒ **uid**
    2. 调用方给了 ``explicit``（如插件配置的 ``agent_id``）⇒ 用它
    3. profile 配置了 ``deployment.flute.agent_id`` ⇒ 用它（**单点解析**：
       所有不传 ``explicit`` 的调用点 —— send_message / transport / closure /
       web / 回显过滤 —— 都经本函数，同一个 profile 只有一个出站身份）
    4. 都没有 ⇒ ``shepherd:<profile>`` —— 🔴 本仓**唯一一处** legacy 回落

    Args:
        profile_id: 要取身份的 profile（缺省 = 本进程运行 profile）。
        explicit: 调用方显式给的身份（``deployment.flute.agent_id``；显式参数优先）。

    Raises:
        IdentityError: 身份文件里 uid 形状不合格（不静默降级）。
    """
    pid = profile_id or current_profile()
    resolved = uid(pid)
    if resolved:
        return resolved
    explicit = (explicit or "").strip()
    if explicit:
        return explicit
    configured = configured_agent_id(pid)
    if configured:
        _warn_configured_without_identity(pid, configured)
        return configured
    # 🔴 存量兼容回落：只允许出现在这里（改完仓库里不该有第二处 ``shepherd:<profile>``）。
    return LEGACY_ID_PREFIX + pid


def authz_uid(profile_id: str | None = None) -> str:
    """**鉴权用**的 uid（无可用 uid ⇒ ``""``）· Ledger uid for authorization paths.

    与 :func:`agent_id` 的区别：``agent_id`` 返回**出站身份**（可能是配置的
    handle / legacy 串，用于消息 ``sender``），而鉴权的 ``Credential.uid`` / 归属
    绑定只认 **16 位 uid**。没有 ``agent.json`` 时不再把回落字符串
    ``shepherd:<profile>`` 当 uid 塞给 ``ownership.binding_of()``（那必然查不到，
    owner / ``authz_revision`` / 项目成员全丢）；而是把 ``deployment.flute.agent_id``
    按账本解析成 uid（uid 形状直通 / handle / ``<framework>:<profile>`` 存量别名）。

    Returns:
        合法账本 uid；未注册且配置身份无法解析 ⇒ ``""``（调用方 fail closed）。
    """
    pid = profile_id or current_profile()
    resolved = uid(pid)
    if resolved:
        return resolved
    configured = configured_agent_id(pid)
    if not configured:
        return ""
    return _ledger_uid(configured)


def auth_headers(profile_id: str | None = None) -> dict[str, str]:
    """出站 ``Authorization`` 头：有凭据才给（存量部署 ⇒ 空 dict，行为不变）."""
    key = agent_key(profile_id)
    if not key:
        return {}
    return {"Authorization": "Bearer " + key}


def is_registered(profile_id: str | None = None) -> bool:
    """本 profile 是否已注册（有合法 uid）· Registered flag."""
    return bool(uid(profile_id))


# ── handle 派生 · Default handle ──────────────────────────────────────


def handle_suffix(profile_id: str | None = None) -> str:
    """本机 handle 后缀（``shared.yaml`` 的 ``agent.handle_suffix``，如 ``-a``）。

    未配 / 读不到 ⇒ 空串（= 纯 profile 名）。安装器一次性问清后落在共享层，
    这里只读 —— **不**从主机名再猜一次（一处派生，一处失效）。
    """
    try:
        from .config_loader import load_instance_config

        block = (load_instance_config() or {}).get("agent") or {}
        return str(block.get("handle_suffix") or "").strip()
    except Exception as exc:  # noqa: BLE001 - 配置读不到按「未配」处理
        logger.debug("identity: 读不到 agent.handle_suffix：%s", exc)
        return ""


def default_handle(profile_id: str | None = None) -> str:
    """注册时使用的 handle：``<profile><handle_suffix>``，非法字符折成 ``-``。

    Raises:
        IdentityError: 折完仍不满足 ``^[a-z0-9][a-z0-9-]{2,31}$``。
    """
    pid = profile_id or current_profile()
    raw = f"{pid}{handle_suffix(pid)}".strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if len(slug) < 3:
        slug = (slug + "-agent") if slug else "agent"
    slug = slug[:32].strip("-")
    if not _HANDLE_PATTERN.match(slug):
        raise IdentityError(f"profile {pid!r} 派生的 handle 形状不合格：{raw!r}")
    return slug


# ── 牧笛端点 · Flute endpoint ─────────────────────────────────────────


def _legacy_flute_env() -> str:
    """读旧名端点（``SHEPHERD_FLUTE_URL`` / ``FLUTE_URL``），**只在这里读**。

    兼容期读旧名并一次性 WARN 指明 canonical 名 ``SHEPHERD_FLUTE_ENDPOINT``。
    没有任何旧名 ⇒ ``""``（不警告）。
    """
    global _legacy_flute_env_warned
    for key in LEGACY_FLUTE_ENV_KEYS:
        value = str(os.environ.get(key) or "").strip()
        if not value:
            continue
        if not _legacy_flute_env_warned:
            logger.warning(
                "[identity][WARN] ⚠️ 环境变量 %s 已弃用，请改用 SHEPHERD_FLUTE_ENDPOINT"
                "（当前仍按 %s 生效）",
                key,
                value,
            )
            _legacy_flute_env_warned = True
        return value
    return ""


def flute_endpoint(profile_id: str | None = None) -> str:
    """注册用的牧笛端点：``SHEPHERD_FLUTE_ENDPOINT`` 优先，其次（弃用兼容）旧名
    ``SHEPHERD_FLUTE_URL`` / ``FLUTE_URL``，其次 profile 配置。

    配置侧只有**启用了牧笛**（``deployment.platforms`` 含 ``flute``）才算「已配」——
    没启用牧笛的 profile 不该因为共享配置里有个 endpoint 就去注册。
    读不到配置 / 未启用 ⇒ ``""``（调用方据此跳过，不报错）。
    """
    env = str(os.environ.get("SHEPHERD_FLUTE_ENDPOINT") or "").strip()
    if env:
        return env
    legacy = _legacy_flute_env()
    if legacy:
        return legacy
    pid = profile_id or current_profile()
    try:
        from .config_loader import load_profile_config

        deployment = (load_profile_config(pid) or {}).get("deployment") or {}
        platforms = deployment.get("platforms") or []
        if "flute" not in platforms:
            return ""
        return str((deployment.get("flute") or {}).get("endpoint") or "").strip()
    except Exception as exc:  # noqa: BLE001 - 端点解析失败 ⇒ 视作未配
        logger.debug("identity: 解析 profile %s 的牧笛端点失败：%s", pid, exc)
        return ""


def _api_base(endpoint: str) -> str:
    """把端点归一成 HTTP 接口根：``http://host:port`` ⇒ ``http://host:port/api/v1``."""
    base = str(endpoint or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith(FLUTE_API_SUFFIX):
        return base
    return base + FLUTE_API_SUFFIX


def api_base(endpoint: str) -> str:
    """**对外**：端点 ⇒ HTTP 接口根（注册 / 自测 / 运维脚本同一口径）。

    运维脚本（``scripts/identity_rollout.py``）要自己发请求核对解析结果，接口根
    的归一规则**只能有一处** —— 别在脚本里再拼一次 ``/api/v1``（拼错就是
    「注册走了 A 口、自测走了 B 口」，两次结论没法互相对上）。
    """
    return _api_base(endpoint)


def flute_api_base(profile_id: str | None = None) -> str:
    """**出站** HTTP 接口根 —— 全仓唯一 resolver · The single outbound API base.

    出站工具 / 通道（``tools.send_message`` / ``tools.list_flute_agents`` /
    ``plugins.platforms.flute.transport``）**只认这一处**；它们各自写死
    ``FLUTE_ENDPOINT = "http://localhost:8765/api/v1"`` 的旧形态已于 #60 删除 ——
    那份常量让任何「牧笛不在本机」的部署变成单向通道（入站正常、出站永远打回
    localhost）。

    优先级与 :func:`flute_endpoint` 同一真源（本函数不另立一套）::

        SHEPHERD_FLUTE_ENDPOINT  →  （弃用兼容：SHEPHERD_FLUTE_URL / FLUTE_URL）
        →  deployment.flute.endpoint  →  DEFAULT_FLUTE_ENDPOINT

    归一化规则（:func:`_api_base`，全仓唯一一份）：

      - 去掉尾部 ``/``；
      - 已以 ``/api/v1`` 结尾 ⇒ 原样返回（**不**拼出 ``/api/v1/api/v1``）；
      - **非空但无 scheme**（如 ``flute.example.com:8765``）⇒ 不做猜测，按原样
        拼接 ``/api/v1``（补 ``http://`` 是猜测：猜错时现象是"连不上"，比留一个
        能看见的怪地址更难查）。

    🔴 调用方必须**每次调用时**取本函数，不得在模块导入期把它固化成常量 ——
        否则 ``SHEPHERD_FLUTE_ENDPOINT`` 的运行时改动与测试 monkeypatch 都会失效。

    Args:
        profile_id: 要解析的 profile（缺省 = 本进程运行 profile）。

    Returns:
        形如 ``https://flute.example.com/api/v1`` 的接口根（**恒非空**）。
    """
    return _api_base(flute_endpoint(profile_id) or DEFAULT_FLUTE_ENDPOINT)


def flute_api_url(path: str) -> str:
    """把上游 API 路径接到 :func:`flute_api_base` 上（**调用时**解析，不冻结）。

    ``path`` 允许写成 ``/api/v1/agents`` 或 ``/agents`` —— 与接口根重复的
    ``/api/v1`` 前缀只保留一份（归一规则仍是 :func:`_api_base` 这一份）。
    返回 ``<接口根><路径>``。
    """
    base = flute_api_base()
    suffix = FLUTE_API_SUFFIX
    rel = path
    if rel == suffix or rel.startswith(suffix + "/"):
        rel = rel[len(suffix):]
    if not rel.startswith("/"):
        rel = "/" + rel
    return f"{base}{rel}"


# ── 注册口令 · Invite code ────────────────────────────────────────────


def read_invite() -> str:
    """读实例级注册口令（缺失 / 读不了 ⇒ ``""``；口令**不进日志**）."""
    path = invite_path()
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        logger.warning("[identity][WARN] ⚠️ 读不了注册口令 %s：%s", path, exc)
        return ""


# ── 注册 · Registration ───────────────────────────────────────────────


def _excerpt(resp: Any, *, limit: int = 300) -> str:
    """拒绝原因摘要（优先结构化 ``reason`` / ``error``，否则响应体原文）."""
    raw = str(getattr(resp, "text", "") or "").strip()
    detail = raw
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001 - 非 JSON 响应体
        payload = None
    if isinstance(payload, dict):
        for key in ("reason", "error", "message", "msg"):
            value = payload.get(key)
            if value:
                detail = str(value)
                break
    return " ".join(detail.split())[:limit] or "<empty body>"


def register(
    profile_id: str | None = None,
    *,
    endpoint: str | None = None,
    invite: str | None = None,
    timeout: float = REGISTER_TIMEOUT,
) -> dict[str, Any]:
    """注册本 profile 并**原子**写 ``agent.json``（0600）· Register & persist.

    注册时申报 ``legacy_id = shepherd:<profile>``：牧笛侧已有该存量账号时**接管**
    （复用既有 uid、轮换凭据），不会产生第二套身份；响应带 ``adopted: true``。

    Args:
        profile_id: 要注册的 profile（缺省 = 本进程运行 profile）。
        endpoint: 牧笛端点（缺省按 :func:`flute_endpoint` 解析）。
        invite: 注册口令（缺省读 ``$SHEPHERD_HOME/agent-invite``）。
        timeout: HTTP 超时秒数。

    Returns:
        ``{uid, handle, display_name, profile, adopted}`` —— 🔴 **不含** ``agent_key``
        （凭据只落文件，不随返回值四处流传，避免被顺手打进日志）。

    Raises:
        IdentityError: 无端点 / 无口令 / 网络错 / 409 撞 handle / 响应缺字段。
    """
    pid = profile_id or current_profile()
    base = _api_base(endpoint or flute_endpoint(pid))
    if not base:
        raise IdentityError(
            "未配置牧笛端点（SHEPHERD_FLUTE_ENDPOINT 或 deployment.flute.endpoint）"
        )
    token = str(invite or "").strip() or read_invite()
    if not token:
        raise IdentityError(f"缺少注册口令：{invite_path()}（0600，一行邀请码）")

    payload = {
        "handle": default_handle(pid),
        "display_name": profile_display_name(pid),
        "framework": DEFAULT_FRAMEWORK,
        "invite": token,
        # 申报存量身份：牧笛侧若已有该 `shepherd:<profile>` 的账号（回填产物），
        # 就**接管**它（轮换凭据、复用既有 uid），而不是再建第二套身份。
        "legacy_id": LEGACY_ID_PREFIX + pid,
    }
    # 带号注册（统一 UID 设计 §3）：本 profile 已有 uid ⇒ 申报既有值（幂等）；
    # 还没有 ⇒ 现铸一个候选。服务端若已存在同 legacy 的账号，会接管并回既有 uid，
    # 此时候选号作废 —— 以服务端返回为准，绝不覆盖既有身份。
    try:
        payload["uid"] = uid(pid) or mint_uid()
    except IdentityError:
        payload["uid"] = mint_uid()
    url = f"{base}/agents"
    try:
        import httpx

        resp = httpx.post(url, json=payload, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - 网络错一律转成显式 IdentityError
        raise IdentityError(
            f"牧笛端点不可达（{url}）：{type(exc).__name__}: {exc}"
        ) from exc

    status = int(getattr(resp, "status_code", 0) or 0)
    if status == 409:
        raise IdentityError(
            f"handle 已被占用（{payload['handle']}）—— 换一个 handle_suffix 后重试；"
            f"服务端原文：{_excerpt(resp)}"
        )
    if status not in (200, 201):
        raise IdentityError(f"注册被拒 HTTP {status}：{_excerpt(resp)}")

    try:
        data = resp.json()
    except Exception as exc:  # noqa: BLE001 - 201 但响应体不是 JSON
        raise IdentityError(f"注册响应不是 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise IdentityError(f"注册响应顶层不是对象：{type(data).__name__}")

    # 接管标记：牧笛侧把「申报的 legacy_id 已存在」折成一次接管（不新建账号）
    adopted = bool(data.get("adopted"))
    ignored = str(data.get("uid_proposed_ignored") or "").strip()
    if ignored:
        logger.info(
            "身份已存在：本地候选 uid=%s 作废，沿用服务端 uid=%s（adopted=%s）",
            ignored, data.get("uid"), adopted,
        )

    uid_value = normalize_uid(str(data.get("uid") or ""), source=f"注册响应 {url}")
    key = str(data.get("agent_key") or "").strip()
    if not key:
        raise IdentityError(
            "注册响应里没有 agent_key —— 明文凭据只在注册这一步出现一次，缺失即无法重来"
        )
    record = {
        "uid": uid_value,
        "handle": str(data.get("handle") or payload["handle"]).strip(),
        "agent_key": key,
        "display_name": str(data.get("display_name") or payload["display_name"]).strip(),
    }
    _write_agent_file(pid, record)
    # 🔴 只打 uid 与 handle（凭据 / 口令一律不进日志）。
    if adopted:
        logger.info(
            "[identity] 接管既有身份 profile=%s uid=%s handle=%s"
            "（牧笛侧已存在 %s 的账号，本次未新建；凭据已轮换）",
            pid, record["uid"], record["handle"], payload["legacy_id"],
        )
    else:
        logger.info(
            "[identity] 已注册 profile=%s uid=%s handle=%s", pid, record["uid"], record["handle"]
        )
    return {
        "uid": record["uid"],
        "handle": record["handle"],
        "display_name": record["display_name"],
        "profile": pid,
        "adopted": adopted,
    }


def _write_agent_file(profile_id: str, record: dict[str, str]) -> str:
    """原子写身份文件：临时文件（0600）+ ``os.replace`` + 落盘 fsync."""
    path = agent_json_path(profile_id)
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".agent-", suffix=".json.tmp", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(record, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)
    return path


def ensure_registered(
    profile_id: str | None = None, *, endpoint: str | None = None
) -> dict[str, Any] | None:
    """**首次启动注册**（幂等、永不抛错、不阻塞网关启动）· First-start registration.

    触发条件（三条全中才发请求）：

    1. 无 ``agent.json`` 且无 ``SHEPHERD_AGENT_UID``（= 未注册）
    2. 牧笛端点已配（:func:`flute_endpoint` 非空）
    3. 存在注册口令 ``$SHEPHERD_HOME/agent-invite``（0600）

    请求体申报 ``legacy_id = shepherd:<profile>``：牧笛侧若已回填出该存量账号
    （handle ``shepherd-<profile>``、无凭据），本次注册就是**接管**它（复用 uid、
    轮换凭据），响应 ``adopted: true`` —— 一个智能体永远只有一套身份。

    任何一步失败 ⇒ 只 WARN 一次并说清**缺什么**，返回 ``None``（网关照常启动）；
    已注册 ⇒ 干净返回（**不**碰网络）。

    Returns:
        ``{uid, handle, display_name, profile, adopted}`` 或 ``None``（跳过 / 失败）。
    """
    pid = profile_id or current_profile()
    try:
        existing = uid(pid)
    except IdentityError as exc:
        logger.warning(
            "[identity][WARN] ⚠️ 身份文件不合格，本次不注册（不静默降级）：%s", exc
        )
        return None
    if existing:
        return {
            "uid": existing,
            "handle": handle(pid),
            "display_name": display_name(pid),
            "profile": pid,
            "adopted": False,
        }

    base = _api_base(endpoint or flute_endpoint(pid))
    if not base:
        # 没启牧笛 / 没配端点：跳过首次注册（不是缺件，是本机不用牧笛）。
        # 但不再「静默」：该 profile 没有身份 ⇒ story update/assign 会 fail closed；
        # 每 profile / 每进程只 WARN 一次（启动路径可能反复调用，别刷屏）。
        logger.debug("identity: profile=%s 未配置牧笛端点，跳过首次注册", pid)
        if pid not in _no_endpoint_warned:
            _no_endpoint_warned.add(pid)
            logger.warning(
                "[identity][WARN] ⚠️ profile=%s 未配置牧笛端点（deployment.flute.endpoint / "
                "SHEPHERD_FLUTE_ENDPOINT）⇒ 该 profile 无身份，story update/assign 将 "
                "fail closed（caller_unknown）；这是 standalone / 无 Flute 部署的预期行为",
                pid,
            )
        return None

    token = read_invite()
    if not token:
        logger.warning(
            "[identity][WARN] ⚠️ 有牧笛端点但没有注册口令 %s（0600）—— 本次不注册；"
            "跨机通信仍用 legacy id（shepherd:%s）",
            invite_path(),
            pid,
        )
        return None

    try:
        return register(pid, endpoint=base, invite=token)
    except IdentityError as exc:
        logger.warning("[identity][WARN] ⚠️ 首次启动注册未完成（网关继续启动）：%s", exc)
        return None
    except Exception as exc:  # noqa: BLE001 - 注册绝不阻塞启动
        logger.warning(
            "[identity][WARN] ⚠️ 首次启动注册异常（网关继续启动）：%s: %s",
            type(exc).__name__,
            exc,
        )
        return None
