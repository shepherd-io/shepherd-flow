"""批 3 验收测试的「最小真实世界」：真 schema + 真凭据 + 真 app。

原则：**不手抄 DDL**。表结构来自两处真源 —— 仓储内 ``flow_db.ensure_schema()``
（存量表）与版本化迁移 023/024/025（合同表、凭据表、迁移账本）。手抄一份
schema 只会让测试与生产在两个方向同时漂移。

隔离：每个 ``World`` 在 ``tmp_path`` 下自建 ``flow.db`` / ``api_audit.db``，
绝不碰 ``$SHEPHERD_HOME`` 的真实库（tests/conftest.py 已把 ``HOME`` 摘到临时目录，
这里再加一层「显式路径」保证）。
"""

from __future__ import annotations

import contextlib
import io
import re
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import _flow_foundation_db as foundation  # tests/ 在 sys.path（pytest rootdir 约定）

from shepherd.api.app import ApiApp, Config, Response
from shepherd.flow import credentials, pagination
from shepherd.migration_runner import MigrationRunner

#: 测试受众：铸凭据与验凭据都用它（精确相等比较，故必须是一处常量）。
AUDIENCE = "shepherd-kernel-api-test"
#: 游标签名密钥：显式注入 ⇒ 不依赖进程内临时密钥（重启后可解）。
CURSOR_SECRET = "batch3-test-cursor-hmac-key"

TS0 = "2026-11-25 10:00:00"


class World:
    """一个临时 flow.db + 一个 app + 若干主体/项目/Story。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = str(self.root / "flow.db")
        self.audit_path = str(self.root / "api_audit.db")

        # 1) 存量表（ensure_schema）+ 合同表（state-integrity 契约 SQL）
        with _quiet():
            conn = foundation.make_db(self.db_path)
            conn.close()
            # 2) 版本化迁移：023/024/025（含迁移账本 ⇒ /ready 判据成立）
            MigrationRunner(self.db_path).run_all()

        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.commit()

        self.app = ApiApp(
            Config(
                db_path=self.db_path,
                audience=AUDIENCE,
                cursor_secret=CURSOR_SECRET,
                audit_path=self.audit_path,
                profiles_dir=str(self.root / "profiles"),
            )
        )

    # ── 生命周期 ────────────────────────────────────────────────────────

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._conn.close()

    def writer(self) -> sqlite3.Connection:
        """另开一条**可写**连接（并发写入用；与 app 的只读连接互不共享）。"""
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    # ── 造数 ────────────────────────────────────────────────────────────

    def add_account(
        self,
        uid: str,
        *,
        kind: str = "agent",
        status: str = "active",
        owner_uid: str = "",
        conn: sqlite3.Connection | None = None,
    ) -> None:
        target = conn or self._conn
        target.execute(
            "INSERT OR REPLACE INTO accounts (uid, kind, status, owner_uid) VALUES (?, ?, ?, ?)",
            (uid, kind, status, owner_uid),
        )
        target.commit()

    def mint(
        self,
        uid: str,
        *,
        aud: str = AUDIENCE,
        label: str = "test",
        kind: str = "agent",
        owner_uid: str = "",
        binding_owner: str = "",
        legacy_revision_zero: bool = False,
        **kwargs: Any,
    ) -> str:
        """铸一把凭据并把账号登记为 active（否则五级判定 fail closed）。

        🔴 #28 P1a 起智能体凭据**必须有 active 归属绑定**才能铸出来（``mint_key``
        会拒），所以 ``kind=agent`` 的主体在这里自动补一条绑定（owner 缺省
        ``<uid>-owner``）—— 测试关心的是业务判定，不是「谁同意了这个 agent」。
        要指定真实 owner 的用例，直接传 ``owner_uid``（写进绑定）或**先**
        :meth:`bind_agent` 再 ``mint``（已有绑定不会被覆盖，注意顺序）。

        ``legacy_revision_zero=True`` 造**存量凭据**：绑定照旧存在（``mint_key``
        才肯签），签完后把 ``authz_revision`` 改回 0 —— 这就是 040 之前签出的那
        一行。P1b 的 legacy 放行 / ``authz_stale`` 用例靠它复现真实形态。
        """
        self.add_account(uid, kind=kind)
        if kind == "agent":
            from shepherd import identity_ownership as ownership

            if ownership.binding_of(uid) is None:
                self.bind_agent(uid, str(binding_owner or owner_uid or ""))
            if self.grant_scopes_for_role:
                self._top_up_grants(uid, "")
        token = credentials.mint_key(self._conn, uid, aud=aud, label=label, **kwargs)
        self._conn.commit()
        if legacy_revision_zero:
            self._conn.execute(
                "UPDATE agent_keys SET authz_revision = 0 WHERE key_hash = ?",
                (credentials.hash_api_key(token),),
            )
            self._conn.commit()
        return token

    def bind_agent(
        self,
        uid: str,
        owner_uid: str = "",
        *,
        status: str = "active",
        revision: int = 1,
        credential_revision: int | None = None,
        owner_kind: str = "human",
        owner_status: str = "active",
        grants: tuple[str, ...] | None = None,
    ) -> int:
        """在测试身份账本里落一条归属绑定（返回版本号）· Fixture helper.

        ``grants`` 缺省 = ``DEFAULT_SELF_GRANTS``（与真源 ``confirm`` 同语义）；
        传 ``()`` 造「有绑定但零授权」的 ``grant_missing`` 负例。
        ``credential_revision`` 缺省 = ``revision``（老库回填后的等价形态）。
        """
        return foundation.bind_agent(
            uid,
            owner_uid,
            status=status,
            revision=revision,
            credential_revision=credential_revision,
            owner_kind=owner_kind,
            owner_status=owner_status,
            grants=grants,
        )

    def drop_binding(self, uid: str) -> None:
        """删掉该智能体的归属绑定行（造「账本里没有它的归属」的负例）。"""
        from shepherd.identity_store import get_identity_db_path

        conn = sqlite3.connect(get_identity_db_path())
        try:
            conn.execute("DELETE FROM agent_ownership WHERE agent_uid = ?", (uid,))
            conn.commit()
        finally:
            conn.close()

    def drop_identity(self, uid: str) -> None:
        """把主体从**身份账本**里也抹掉（造「真的未注册」的负例）。

        ``mint`` 会给智能体补一条归属绑定，绑定又会补一行 ``identities``；
        所以「删掉 flow 账号表里那一行」已经不等于「未注册」了 —— 主体在身份账本
        里还活着。要造「账上根本没有这个人」，两处都得删。
        """
        from shepherd.identity_store import get_identity_db_path

        conn = sqlite3.connect(get_identity_db_path())
        try:
            conn.execute("DELETE FROM agent_ownership WHERE agent_uid = ?", (uid,))
            conn.execute("DELETE FROM identities WHERE uid = ?", (uid,))
            conn.commit()
        finally:
            conn.close()

    def add_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
        project_key: str | None = None,
    ) -> str:
        key = project_key or re.sub(r"[^A-Z0-9]", "", project_id.upper())[-6:] or "PRJ"
        # task_required=0 / auto_resolve_on_last_task=0：与 ``tests/_flow_foundation_db.add_project``
        # 同一口径 —— 夹具把与用例无关的「新 Issue 必须带 Task」门槛与「最后一个 Task
        # 收口自动 resolve Issue」都关掉（052 / 053 · 0.4.0）。默认 ON 的行为分别由
        # ``tests/test_task_key.py`` 与 ``tests/test_task_lifecycle.py`` 显式覆盖。
        self._conn.execute(
            "INSERT OR IGNORE INTO projects (id, name, description, created_by, project_key,"
            " task_required, auto_resolve_on_last_task) VALUES (?, ?, '', 'test', ?, 0, 0)",
            (project_id, name or f"name-{project_id}", key),
        )
        self._conn.commit()
        return project_id

    #: ``add_member`` 是否顺手按角色补授权（缺省开）。
    #:
    #: #51 P5a 起「授权」是运行时的天花板，与「项目角色」是两套坐标：被拉进项目的智能体
    #: 在真实世界里会同时拿到这个角色的授权（P5b 的授权管理入口）。夹具照这个语义造数，
    #: 否则每个「智能体做维护者级动作」的用例都会先撞 ``grant_missing`` —— 那不是用例
    #: 要验的东西。要造「有角色但零授权」的负例，显式置 ``False``。
    grant_scopes_for_role = True

    def add_member(
        self,
        uid: str,
        role: str,
        *,
        project_id: str,
        granted_at_ms: int = 1_700_000_000_000,
        revoked: bool = False,
    ) -> None:
        self._conn.execute(
            "INSERT INTO project_members (project_id, uid, role, granted_by, granted_at_ms,"
            " revoked_at_ms, revoked_by) VALUES (?, ?, ?, 'test', ?, ?, '')",
            (
                project_id,
                uid,
                role,
                granted_at_ms,
                granted_at_ms + 1_000 if revoked else None,
            ),
        )
        self._conn.commit()
        if self.grant_scopes_for_role and not revoked:
            self._top_up_grants(uid, role)

    def _top_up_grants(self, uid: str, _role: str) -> None:
        """按项目角色补 self 侧授权（只增不减；人类 / app 不碰）。"""
        from shepherd import identity_ownership as ownership
        from shepherd.flow import grant_policy

        # 身份库与 flow 库可能是两个文件：``accounts`` 不在本库时按 agent 处理
        # （有 active 绑定本身就是 agent 的充分证据），查不到表不算错。
        try:
            row = self._conn.execute("SELECT kind FROM accounts WHERE uid = ?", (uid,)).fetchone()
        except sqlite3.OperationalError:
            row = None
        if row is not None and str(row["kind"]) != "agent":
            return
        binding = ownership.binding_of(uid)
        if binding is None or binding.status != "active":
            return
        # 给**全部** self 作用域（不是按角色）：夹具的职责是把「授权这一层」铺平，让用例
        # 验到它本来要验的那一层（项目角色 / 任务责任）；授权级本身由
        # ``test_subjects_ownership_gate`` / ``test_api_ownership_errors`` 专门验。
        with ownership.OwnershipStore() as store:
            conn = store.store.connection
            for scope in grant_policy.SCOPE_MIN_ROLE:
                if scope.endswith(":owner") or ownership.scope_acting_as(scope) != "self":
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO agent_permission_grants"
                    " (agent_uid, scope, acting_as, granted_by, granted_at)"
                    " VALUES (?, ?, 'self', 'test-role-topup', ?)",
                    (uid, scope, "2026-01-01 00:00:00"),
                )
            conn.commit()

    def add_story(
        self,
        story_id: str,
        project_id: str,
        *,
        title: str = "",
        status: str = "open",
        updated_at: str = TS0,
        created_at: str = TS0,
        flow: str = "",
        revision: int = 0,
        type: str = "story",
        conn: sqlite3.Connection | None = None,
    ) -> str:
        """Issue + 项目归属（直接写 issues.project_id，不碰绑定表）。"""
        target = conn or self._conn
        target.execute(
            "INSERT INTO issues (id, title, status, owner, assignee, flow,"
            " project_id, created_at, updated_at, revision, type)"
            " VALUES (?, ?, ?, 'owner-x', '', ?, ?, ?, ?, ?, ?)",
            (story_id, title or f"title-{story_id}", status, flow, project_id,
             created_at, updated_at, revision, type),
        )
        target.commit()
        return story_id

    def add_phase(
        self,
        phase_id: str,
        story_id: str,
        *,
        title: str = "",
        sequence: int = 1,
        status: str = "open",
        conn: sqlite3.Connection | None = None,
    ) -> str:
        target = conn or self._conn
        target.execute(
            "INSERT INTO flow_phases (id, issue_id, title, sequence, status)"
            " VALUES (?, ?, ?, ?, ?)",
            (phase_id, story_id, title or f"phase-{phase_id}", sequence, status),
        )
        target.commit()
        return phase_id

    def add_task(
        self,
        task_id: str,
        *,
        phase_id: str,
        story_id: str,
        title: str = "",
        sequence: int = 1,
        status: str = "open",
        assignee: str = "",
        conn: sqlite3.Connection | None = None,
    ) -> str:
        target = conn or self._conn
        target.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task_id, phase_id, story_id, title or f"task-{task_id}", sequence, status, assignee),
        )
        target.commit()
        return task_id

    def add_event(
        self,
        action: str,
        *,
        resource_type: str = "story",
        resource_id: str = "",
        project_id: str = "",
        actor_uid: str = "actor",
        payload: Mapping[str, Any] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        target = conn or self._conn
        cursor = target.execute(
            "INSERT INTO domain_events (occurred_at_ms, actor_uid, action, resource_type,"
            " resource_id, project_id, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                1_700_000_000_000,
                actor_uid,
                action,
                resource_type,
                resource_id,
                project_id,
                "{}" if payload is None else _json(payload),
            ),
        )
        target.commit()
        return int(cursor.lastrowid or 0)

    def add_flow_binding(
        self,
        story_id: str,
        flow: str,
        *,
        conn: sqlite3.Connection | None = None,
        binding_role: str = "primary",
        scope_kind: str = "issue",
        scope_id: str | None = None,
        state: str = "active",
        origin: str = "legacy",
        with_snapshot: bool = False,
    ) -> None:
        """写一条**已分类**的绑定行（036：主次/作用域/状态/来源显式给出）。

        默认 = 老行形态：``primary`` / ``issue`` / ``active`` / ``legacy``（快照列留空）。
        ``with_snapshot=True`` = 按当前模板写版本摘要 + Gate 声明快照（新行的形态）。
        未分类行（``binding_role=''``）不在这个辅助方法里造 —— 那是迁移的输入形态，
        需要时直接写 SQL。
        """
        target = conn or self._conn
        version = digest = gates_json = ""
        if with_snapshot:
            from shepherd.flow import templates

            version, digest = templates.resolve_template_snapshot(flow)
            gates_json = _json(templates.resolve_flow_gates_snapshot(flow))
        target.execute(
            "INSERT INTO issue_flow_bindings"
            " (issue_id, flow, bound_by, reason, source,"
            "  flow_version, flow_digest, flow_gates_json,"
            "  binding_role, scope_kind, scope_id, state, origin)"
            " VALUES (?, ?, 'test', '', 'test', ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                story_id,
                flow,
                version,
                digest,
                gates_json,
                binding_role,
                scope_kind,
                scope_id if scope_id is not None else story_id,
                state,
                origin,
            ),
        )
        target.commit()

    # ── 请求（绕开 socket，直接打 app）──────────────────────────────────

    def request(
        self,
        method: str,
        target: str,
        *,
        token: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Response:
        merged = dict(headers or {})
        if token is not None:
            merged["Authorization"] = f"Bearer {token}"
        return self.app.handle(method, target, merged)

    def get(self, target: str, *, token: str | None = None, headers: Mapping[str, str] | None = None) -> Response:
        return self.request("GET", target, token=token, headers=headers)

    # ── 审计 ────────────────────────────────────────────────────────────

    def audit_events(self) -> list[sqlite3.Row]:
        """读拒绝审计账本（不存在 ⇒ 空列表）。"""
        path = Path(self.audit_path)
        if not path.exists():
            return []
        conn = sqlite3.connect(self.audit_path)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute("SELECT * FROM domain_events ORDER BY id").fetchall()
        finally:
            conn.close()

    # ── 分页辅助 ────────────────────────────────────────────────────────

    def walk(
        self,
        target: str,
        *,
        token: str,
        limit: int = 7,
        max_pages: int = 200,
    ) -> list[str]:
        """从一个 keyset 列表接口翻到「没有下一页」，返回全部 ``id``（按到达顺序）。"""
        collected: list[str] = []
        cursor: str | None = None
        for _ in range(max_pages):
            url = f"{target}?limit={limit}"
            if cursor:
                url += f"&cursor={_quote(cursor)}"
            response = self.get(url, token=token)
            assert response.status == 200, response.payload
            body = response.payload or {}
            collected.extend(str(item.get("id") or "") for item in body.get("items") or [])
            cursor = body.get("next_cursor")
            if not cursor:
                return collected
        raise AssertionError(f"pagination did not terminate within {max_pages} pages")


# ── 小工具 ───────────────────────────────────────────────────────────────


def _json(value: Mapping[str, Any]) -> str:
    import json

    return json.dumps(dict(value), ensure_ascii=False)


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


@contextlib.contextmanager
def _quiet():
    """迁移器会把「跳过无事可做的语句」写到 stdout；测试里不需要这份噪声。"""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        yield


def envelope_of(response: Response) -> dict[str, Any]:
    """错误信封去掉 ``request_id``（它天然每请求不同，其余必须逐字一致）。"""
    body = dict(response.payload or {})
    body.pop("request_id", None)
    return body


def cursor_is_stable() -> bool:
    """自证：游标密钥来自显式注入而非进程内临时密钥。"""
    return not pagination.secret_is_ephemeral(CURSOR_SECRET)
