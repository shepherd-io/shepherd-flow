"""网页通道 · 登录与会话。

设计目标：**公网可暴露、无第三方依赖、可审计**。

- 口令：``hashlib.scrypt``（n=2^14, r=8, p=1），每用户独立盐
- 会话：服务端 SQLite 存 **令牌哈希**（不是令牌本身），12 小时滑动过期
- Cookie：HttpOnly + Secure + SameSite=Lax
- CSRF：Origin 精确匹配 + 双提交令牌（可读 cookie ``sh_csrf`` + 请求头）
- 防爆破：按 IP 计失败次数，15 分钟内 5 次 ⇒ 锁到窗口结束
- 不区分「用户不存在 / 口令错」：同一个错误、同一段耗时（未知用户也跑一次 scrypt）
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

# scrypt 参数：14 ⇒ 约 16MB 内存 / 单次几十毫秒，够挡住离线爆破
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1

SESSION_TTL = 12 * 3600          # 会话空闲有效期（秒；每次请求滑动续期）
COOKIE_MAX_AGE = 30 * 86400      # 浏览器里那份 cookie 的寿命（30 天）
FAIL_WINDOW = 15 * 60            # 失败计数窗口
FAIL_LIMIT = 5                   # 窗口内允许的失败次数

COOKIE_SESSION = "sh_session"
COOKIE_CSRF = "sh_csrf"

#: ``web_users`` 的增量列迁移 · Additive column migrations.
#: 纯加法 + 幂等：老库打开时逐条 ``ALTER TABLE``，列已存在 ⇒ SQLite 抛
#: ``duplicate column name`` ⇒ 忽略。**不改既有列、不重写数据**：新列一律带
#: ``DEFAULT``，存量行自动取默认值（``uid`` 为空 ⇒ 读路径回落旧键，见
#: :attr:`User.identity_key`）。
_MIGRATIONS = (
    "ALTER TABLE web_users ADD COLUMN must_set_password INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE web_users ADD COLUMN setup_hash TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE web_users ADD COLUMN identity_id TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE web_users ADD COLUMN uid TEXT NOT NULL DEFAULT ''",
)


@dataclass
class User:
    id: int
    username: str
    flute_agent: str = ""
    #: 这个人在别的通道上的身份（如飞书 open_id）。绑了 ⇒ 各通道共享同一段对话。
    identity_id: str = ""
    #: 内核身份账本里的 uid（16 位）。**读路径优先用它**；为空 ⇒ 老库尚未解析，
    #: 回落旧键（双读期，见 :attr:`identity_key`）。
    uid: str = ""

    @property
    def identity_key(self) -> str:
        """内核里的身份键 · Canonical identity key.

        uid 优先；为空时回落旧 ``identity_id``（双读期）。**写路径只写 uid**
        （:meth:`AuthStore.set_uid`），旧键只读。
        """
        return self.uid or self.identity_id

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "flute_agent": self.flute_agent,
            "identity_id": self.identity_id,
            "uid": self.uid,
        }


# ── 口令 ────────────────────────────────────────────────


def _hash(password: str, salt_hex: str) -> str:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=bytes.fromhex(salt_hex),
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=32,
    ).hex()


def hash_password(password: str) -> tuple[str, str]:
    """返回 (salt_hex, hash_hex)。"""
    salt = secrets.token_bytes(16)
    return salt.hex(), _hash(password, salt.hex())


def check_password(password: str, salt_hex: str, expected: str) -> bool:
    try:
        got = _hash(password, salt_hex)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, expected)


def _dummy_check(password: str) -> None:
    """未知用户也跑一次，避免用耗时区分「有没有这个人」。"""
    _hash(password, "00" * 16)


# ── 存储 ────────────────────────────────────────────────


class AuthStore:
    """账户 / 会话 / 失败记录。单文件 SQLite，WAL。"""

    def __init__(self, path: str) -> None:
        self.path = path
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS web_users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    pw_salt TEXT NOT NULL,
                    pw_hash TEXT NOT NULL,
                    flute_agent TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    disabled INTEGER NOT NULL DEFAULT 0,
                    must_set_password INTEGER NOT NULL DEFAULT 0,
                    setup_hash TEXT NOT NULL DEFAULT '',
                    identity_id TEXT NOT NULL DEFAULT '',
                    uid TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS web_sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    last_seen REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    ip TEXT NOT NULL DEFAULT '',
                    ua TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS web_session_map (
                    username TEXT NOT NULL,
                    tab TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (username, tab)
                );
                CREATE TABLE IF NOT EXISTS web_login_fails (
                    ip TEXT NOT NULL,
                    username TEXT NOT NULL DEFAULT '',
                    ts REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_fails_ip_ts ON web_login_fails(ip, ts);
                """
            )

            # 老库迁移（幂等，只加列）
            for ddl in _MIGRATIONS:
                try:
                    c.execute(ddl)
                except sqlite3.OperationalError:
                    pass

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    # 账户

    def create_user(
        self, username: str, password: str | None = None, flute_agent: str = "",
        bootstrap: bool = False,
    ) -> tuple[User, str]:
        """建账户。``bootstrap=True`` 时不设口令，返回一次性「初始口令」。

        返回 (user, setup_code)；setup_code 只在 bootstrap 时有值，**服务端不存明文**。
        """
        username = username.strip()
        if not username or ":" in username or len(username) > 64:
            raise ValueError("用户名非法（1-64 字符，不含冒号）")

        if bootstrap:
            code = "-".join(secrets.token_hex(2)[:4] for _ in range(3))
            salt, digest = "", ""
            must, setup_hash = 1, _sha256(code)
        else:
            if not password or len(password) < 8:
                raise ValueError("口令至少 8 位")
            code = ""
            salt, digest = hash_password(password)
            must, setup_hash = 0, ""

        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO web_users(username, pw_salt, pw_hash, flute_agent, created_at, "
                "must_set_password, setup_hash) VALUES (?,?,?,?,?,?,?)",
                (username, salt, digest, flute_agent, time.time(), must, setup_hash),
            )
            return User(id=int(cur.lastrowid), username=username, flute_agent=flute_agent), code

    def complete_setup(self, username: str, setup_code: str, new_password: str) -> bool:
        """首次设置口令：校验一次性初始口令，写入口令并作废它。"""
        if len(new_password) < 8:
            return False
        row = self.get_user(username)
        if row is None or not row["must_set_password"] or not row["setup_hash"]:
            return False
        if not hmac.compare_digest(_sha256(setup_code.strip()), row["setup_hash"]):
            return False
        salt, digest = hash_password(new_password)
        with self._conn() as c:
            c.execute(
                "UPDATE web_users SET pw_salt=?, pw_hash=?, must_set_password=0, setup_hash='' "
                "WHERE id=?",
                (salt, digest, row["id"]),
            )
        return True

    def set_password(self, username: str, password: str) -> bool:
        if len(password) < 8:
            raise ValueError("口令至少 8 位")
        salt, digest = hash_password(password)
        with self._conn() as c:
            cur = c.execute(
                "UPDATE web_users SET pw_salt=?, pw_hash=? WHERE username=?",
                (salt, digest, username),
            )
            return cur.rowcount > 0

    def set_flute_agent(self, username: str, agent_id: str) -> bool:
        with self._conn() as c:
            cur = c.execute(
                "UPDATE web_users SET flute_agent=? WHERE username=?", (agent_id, username)
            )
            return cur.rowcount > 0

    def set_identity(self, username: str, identity_id: str) -> bool:
        """把网页账号绑到另一个通道的身份（飞书 open_id）上。

        绑了之后：网页和那个通道说的是同一段对话、同一个记忆。

        这条只写**旧键**（申报用），供登录时解析成 uid；身份归属仍是
        ``web_users.uid``（见 :meth:`set_uid`）。
        """
        identity_id = identity_id.strip()
        with self._conn() as c:
            cur = c.execute(
                "UPDATE web_users SET identity_id=? WHERE username=?",
                (identity_id, username),
            )
            return cur.rowcount > 0

    def set_uid(self, username: str, uid: str) -> bool:
        """写入内核 uid —— **只写 uid 列**，不碰用户名与旧 ``identity_id``。

        ``uid`` 空串 ⇒ 拒绝（清空 uid 等于放弃归属，要走绑定的解绑流程，
        不能在账户表里偷偷抹掉）。
        """
        uid = (uid or "").strip()
        if not uid:
            return False
        with self._conn() as c:
            cur = c.execute(
                "UPDATE web_users SET uid=? WHERE username=?", (uid, username)
            )
            return cur.rowcount > 0

    def get_user(self, username: str) -> sqlite3.Row | None:
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM web_users WHERE username=? AND disabled=0", (username,)
            ).fetchone()

    def verify(self, username: str, password: str) -> User | None:
        row = self.get_user(username)
        if row is None:
            _dummy_check(password)       # 不泄露「用户是否存在」
            return None
        if row["must_set_password"]:
            _dummy_check(password)
            return None
        if not check_password(password, row["pw_salt"], row["pw_hash"]):
            return None
        return User(
            id=row["id"],
            username=row["username"],
            flute_agent=row["flute_agent"],
            identity_id=row["identity_id"] or "",
            uid=row["uid"] or "",
        )

    # 会话

    def new_session(self, user_id: int, ip: str = "", ua: str = "") -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._conn() as c:
            c.execute(
                "INSERT INTO web_sessions(token_hash, user_id, created_at, last_seen, expires_at, ip, ua) "
                "VALUES (?,?,?,?,?,?,?)",
                (_sha256(token), user_id, now, now, now + SESSION_TTL, ip[:64], ua[:255]),
            )
        return token

    def get_session(self, token: str) -> User | None:
        if not token:
            return None
        now = time.time()
        with self._conn() as c:
            row = c.execute(
                "SELECT s.user_id, s.expires_at, u.username, u.flute_agent, u.identity_id, u.uid "
                "FROM web_sessions s JOIN web_users u ON u.id = s.user_id "
                "WHERE s.token_hash=? AND u.disabled=0",
                (_sha256(token),),
            ).fetchone()
            if row is None or row["expires_at"] < now:
                return None
            c.execute(
                "UPDATE web_sessions SET last_seen=?, expires_at=? WHERE token_hash=?",
                (now, now + SESSION_TTL, _sha256(token)),
            )
            return User(
                id=int(row["user_id"]),
                username=row["username"],
                flute_agent=row["flute_agent"] or "",
                identity_id=row["identity_id"] or "",
                uid=row["uid"] or "",
            )

    def delete_session(self, token: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM web_sessions WHERE token_hash=?", (_sha256(token),))

    def purge_expired(self) -> int:
        now = time.time()
        with self._conn() as c:
            cur = c.execute("DELETE FROM web_sessions WHERE expires_at < ?", (now,))
            return cur.rowcount

    # 页签 → 内核会话 id

    def save_session_map(self, username: str, tab: str, session_id: str) -> None:
        if not session_id:
            return
        with self._conn() as c:
            c.execute(
                "INSERT INTO web_session_map(username, tab, session_id, updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(username, tab) DO UPDATE SET "
                "session_id=excluded.session_id, updated_at=excluded.updated_at",
                (username, tab, session_id, time.time()),
            )

    def get_session_map(self, username: str, tab: str) -> str:
        with self._conn() as c:
            row = c.execute(
                "SELECT session_id FROM web_session_map WHERE username=? AND tab=?",
                (username, tab),
            ).fetchone()
        return row["session_id"] if row else ""

    # 失败计数

    def record_fail(self, ip: str, username: str = "") -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO web_login_fails(ip, username, ts) VALUES (?,?,?)",
                (ip[:64], username[:64], time.time()),
            )

    def recent_fails(self, ip: str) -> int:
        since = time.time() - FAIL_WINDOW
        with self._conn() as c:
            row = c.execute(
                "SELECT COUNT(*) AS n FROM web_login_fails WHERE ip=? AND ts>=?",
                (ip[:64], since),
            ).fetchone()
            return int(row["n"] if row else 0)

    def clear_fails(self, ip: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM web_login_fails WHERE ip=?", (ip[:64],))


def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


# ── 令牌文件（牧笛身份）──────────────────────────────────


def token_path(secrets_dir: str, username: str) -> str:
    safe = "".join(c for c in username if c.isalnum() or c in "-_")
    return os.path.join(secrets_dir, f"{safe}.flute-token")


def save_flute_token(secrets_dir: str, username: str, token: str) -> str:
    os.makedirs(secrets_dir, exist_ok=True)
    path = token_path(secrets_dir, username)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token.strip())
    return path


def load_flute_token(secrets_dir: str, username: str) -> str:
    path = token_path(secrets_dir, username)
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


# ── 牧笛人类凭据（device_key）────────────────────────────
#
# ``web-secrets/<username>.json``，内容是一枚牧笛 ``device_key``（明文）：
#
#     {"device_key": "dk_…", "uid": "K8PM…", "label": "web"}
#
# 这份文件就是「这个网页账号在牧笛上的身份」。**它只按用户取** —— 绝不由
# 全局 ``FLUTE_TOKEN`` 兜底：那会把网页消息署名为管理员，等于所有人共用一
# 个身份（设计 §4）。文件权限 0600，不写日志、不进仓库。

CREDENTIAL_FILE_SUFFIX = ".json"


def credential_path(secrets_dir: str, username: str) -> str:
    safe = "".join(c for c in username if c.isalnum() or c in "-_")
    return os.path.join(secrets_dir, f"{safe}{CREDENTIAL_FILE_SUFFIX}")


def load_flute_credential(secrets_dir: str, username: str) -> str:
    """取该用户的牧笛凭据（device_key）。没有 ⇒ 空串（调用方回 503）。

    兼容两种形状（都只在**该用户自己的文件**里）：
      · ``<username>.json``  —— 现代形状，``device_key`` 字段（也认 ``token``）
      · ``<username>.flute-token`` —— B1 之前的单用户令牌文件，纯文本
    两条都按用户名隔离；任何情况下都不读进程级 ``FLUTE_TOKEN``。
    """
    if not username:
        return ""
    path = credential_path(secrets_dir, username)
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read().strip()
    except OSError:
        raw = ""
    if raw:
        if raw.startswith("{"):
            import json as _json

            try:
                data = _json.loads(raw)
            except ValueError:
                return ""
            if isinstance(data, dict):
                for key in ("device_key", "token", "agent_key"):
                    value = str(data.get(key) or "").strip()
                    if value:
                        return value
            return ""
        return raw                      # 允许直接写一行凭据
    return load_flute_token(secrets_dir, username)
