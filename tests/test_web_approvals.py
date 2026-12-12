"""授权卡片 · 单测（网页代理 + 嵌入窗代理 + 共用渲染组件）

覆盖卡片 §4「单测」那一行：

1. **代理转发** —— GET/POST 的路径、查询参数、凭据（网页 = 登录用户的 device_key，
   嵌入窗 = 令牌推导出的 uid），两条入口都对上游说同一句话
2. **状态透传** —— 403 / 409 / 410 原样（页面靠它把卡片就地改成「已决议 / 已过期」），
   401 仍按「未绑定」503（与网页其余接口同口径）
3. **白名单** —— 库里多出来的字段不进页面；没有 ``choice`` 的 actions 不是按钮
4. **按钮按 actions 渲染** —— node 真跑 ``approval-card.js``：改文案页面跟着变
5. **超时显示** —— 到点变「已超时」（即使服务端巡检还没落库），倒计时按 ``server_now`` 对齐
6. **重复点击只发一次请求** —— 按下立刻禁用，第二次 click 不发 POST
7. **壳页接线** —— 嵌入窗壳页内联同一份组件，网页壳引同一份文件并随会话/轮询刷新
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from aiohttp.test_utils import make_mocked_request

from shepherd.plugins.platforms.web import embed, im
from shepherd.plugins.platforms.web.auth import User
from shepherd.plugins.platforms.web.im import UNBOUND_ERROR

UID = "HUMANAAAA0000001"
CID = "c_1"
AGENT_UID = "AGENTBBBB0000001"
AGENT_HANDLE = "agent-a"
TENANT = "acme"
SECRET = "test-secret-acme"
ORIGIN = "https://workbench.acme.test"

STATIC = Path(im.__file__).parent / "static"


def _run(coro):
    return asyncio.run(coro)


def _body(response) -> dict:
    return json.loads(response.body.decode("utf-8"))


# ══════════════════════════════════════════════════════════════════
#  网页（/api/im/approvals*）
# ══════════════════════════════════════════════════════════════════


@pytest.fixture()
def secrets(tmp_path, monkeypatch):
    path = tmp_path / "web-secrets"
    path.mkdir()
    monkeypatch.setenv("WEB_SECRETS_DIR", str(path))
    return path


@pytest.fixture()
def user():
    return User(id=1, username="mumuian", flute_agent=UID, uid=UID)


@pytest.fixture()
def bound(secrets):
    (secrets / "mumuian.json").write_text(
        json.dumps({"device_key": "dk_1", "uid": UID}), encoding="utf-8"
    )
    return "dk_1"


def _request(method, path, *, user=None, query=None, body=None):
    request = make_mocked_request(method, path)
    if user is not None:
        request["user"] = user
    if query:
        request._rel_url = request.rel_url.update_query(query)  # noqa: SLF001
    if body is not None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        request._read_bytes = raw  # noqa: SLF001

        async def _json():
            return json.loads(raw)

        request.json = _json  # type: ignore[method-assign]
    return request


def _fake_flute(monkeypatch, *, routes):
    """把 ``im.flute_call`` 钉成一张路由表；记录 (method, path, body, token)。"""
    calls: list[tuple[str, str, dict | None, str]] = []
    ordered = sorted(routes.items(), key=lambda kv: len(kv[0]), reverse=True)

    async def _call(method, path, *, token, body=None, timeout=None):
        calls.append((method, path, body, token))
        for prefix, reply in ordered:
            if path.startswith(prefix):
                return reply
        return 404, {"error": "no route"}

    monkeypatch.setattr(im, "flute_call", _call)
    return calls


def _row(**over):
    row = {
        "approval_id": "ap_1",
        "conversation_id": CID,
        "agent_uid": AGENT_UID,
        "title": "部署到生产",
        "body": "把 v1.2 发布到生产环境，影响 3 台机器。",
        "actions": [
            {"label": "允许一次", "choice": "once", "style": "primary"},
            {"label": "拒绝", "choice": "deny", "style": "danger"},
        ],
        "created_at": "2026-11-22 14:00:00",
        "expires_at": "2026-11-22 14:05:00",
        "status": "pending",
        "decided_by": "",
        "decided_at": "",
        "choice": "",
    }
    row.update(over)
    return row


# ── 1. 代理转发 ─────────────────────────────────────────


def test_list_forwards_status_and_device_key(secrets, user, bound, monkeypatch):
    calls = _fake_flute(
        monkeypatch, routes={f"/api/v1/conversations/{CID}/approvals": (200, {"approvals": []})}
    )
    response = _run(
        im.list_approvals(
            _request(
                "GET", "/api/im/approvals", user=user,
                query={"conversation_id": CID, "status": "pending"},
            )
        )
    )
    assert response.status == 200
    body = _body(response)
    assert body["ok"] is True
    assert body["conversation_id"] == CID
    assert body["status"] == "pending"
    assert body["count"] == 0
    assert body["server_now"]                     # 倒计时要按服务端时钟对齐
    assert calls == [
        ("GET", f"/api/v1/conversations/{CID}/approvals?status=pending", None, "dk_1")
    ]


def test_list_without_status_asks_for_everything(secrets, user, bound, monkeypatch):
    """刷新页面后靠「不带 status」把已有卡片（含已决议）恢复出来。"""
    calls = _fake_flute(
        monkeypatch, routes={f"/api/v1/conversations/{CID}/approvals": (200, {"approvals": []})}
    )
    response = _run(
        im.list_approvals(
            _request("GET", "/api/im/approvals", user=user, query={"conversation_id": CID})
        )
    )
    assert response.status == 200
    assert calls[0][1] == f"/api/v1/conversations/{CID}/approvals"


def test_list_forwards_viewer_uid(secrets, user, bound, monkeypatch):
    _fake_flute(
        monkeypatch,
        routes={
            f"/api/v1/conversations/{CID}/approvals": (
                200, {"viewer_uid": UID, "approvals": [_row()]}
            )
        },
    )
    body = _body(
        _run(
            im.list_approvals(
                _request("GET", "/api/im/approvals", user=user, query={"conversation_id": CID})
            )
        )
    )
    assert body["viewer_uid"] == UID
    assert body["count"] == 1
    assert body["approvals"][0]["approval_id"] == "ap_1"


# ── 2. 白名单 / 按钮形状 ─────────────────────────────────


def test_list_whitelists_upstream_fields(secrets, user, bound, monkeypatch):
    noisy = _row(secret="leak", internal_notes="leak", risk_level="high")
    noisy["actions"] = [
        {"label": "允许一次", "choice": "once", "style": "primary"},
        {"choice": "deny", "style": "weird"},          # 没 label ⇒ 用 choice；未知 style ⇒ default
        {"label": "没有决策值"},                        # 没有 choice ⇒ 不是按钮
        "junk",
        None,
    ]
    _fake_flute(
        monkeypatch,
        routes={f"/api/v1/conversations/{CID}/approvals": (200, {"approvals": [noisy]})},
    )
    approval = _body(
        _run(
            im.list_approvals(
                _request("GET", "/api/im/approvals", user=user, query={"conversation_id": CID})
            )
        )
    )["approvals"][0]

    assert "secret" not in approval and "internal_notes" not in approval
    assert "risk_level" not in approval
    assert approval["actions"] == [
        {"label": "允许一次", "choice": "once", "style": "primary"},
        {"label": "deny", "choice": "deny", "style": "default"},
    ]


def test_list_drops_rows_without_approval_id(secrets, user, bound, monkeypatch):
    _fake_flute(
        monkeypatch,
        routes={
            f"/api/v1/conversations/{CID}/approvals": (
                200, {"approvals": [_row(), {"title": "无主行"}, "junk"]}
            )
        },
    )
    body = _body(
        _run(
            im.list_approvals(
                _request("GET", "/api/im/approvals", user=user, query={"conversation_id": CID})
            )
        )
    )
    assert body["count"] == 1


# ── 3. 参数预检 ─────────────────────────────────────────


def test_list_rejects_unknown_status_without_upstream(secrets, user, bound, monkeypatch):
    calls = _fake_flute(monkeypatch, routes={})
    response = _run(
        im.list_approvals(
            _request(
                "GET", "/api/im/approvals", user=user,
                query={"conversation_id": CID, "status": "someday"},
            )
        )
    )
    assert response.status == 400
    assert calls == []


def test_list_requires_conversation(secrets, user, bound, monkeypatch):
    calls = _fake_flute(monkeypatch, routes={})
    response = _run(im.list_approvals(_request("GET", "/api/im/approvals", user=user)))
    assert response.status == 400
    assert calls == []


def test_both_endpoints_require_login(secrets, monkeypatch):
    calls = _fake_flute(monkeypatch, routes={})
    assert _run(im.list_approvals(
        _request("GET", "/api/im/approvals", query={"conversation_id": CID})
    )).status == 401
    assert _run(im.resolve_approval(
        _request("POST", "/api/im/approvals/resolve",
                 body={"conversation_id": CID, "approval_id": "ap_1", "choice": "once"})
    )).status == 401
    assert calls == []


def test_without_credential_is_unbound_503(secrets, user, monkeypatch):
    calls = _fake_flute(monkeypatch, routes={})
    response = _run(
        im.list_approvals(
            _request("GET", "/api/im/approvals", user=user, query={"conversation_id": CID})
        )
    )
    assert response.status == 503
    assert _body(response)["error"] == UNBOUND_ERROR
    assert calls == []


# ── 4. 状态透传（403 / 409 / 410 / 401）─────────────────


@pytest.mark.parametrize(
    "status, payload",
    [
        (403, {"error": "无权查看这条会话的授权"}),
        (409, {"error": "已决议", "status": "approved", "approval_id": "ap_1"}),
        (410, {"error": "已过期", "status": "expired", "approval_id": "ap_1"}),
    ],
)
def test_list_passes_upstream_status_through(
    secrets, user, bound, monkeypatch, status, payload
):
    """403/409/410 原样透传：页面靠这些码把卡片就地改成「已决议 / 已过期」。"""
    _fake_flute(
        monkeypatch,
        routes={f"/api/v1/conversations/{CID}/approvals": (status, payload)},
    )
    response = _run(
        im.list_approvals(
            _request("GET", "/api/im/approvals", user=user, query={"conversation_id": CID})
        )
    )
    assert response.status == status
    body = _body(response)
    assert body["ok"] is False
    assert body["upstream_status"] == status
    if "status" in payload:
        assert body["status"] == payload["status"]


def test_list_401_is_unbound_not_passthrough(secrets, user, bound, monkeypatch):
    """401 是「凭据不被接受」⇒ 未绑定 503，与网页其余接口同口径（不是 401）。"""
    _fake_flute(
        monkeypatch,
        routes={f"/api/v1/conversations/{CID}/approvals": (401, {"error": "bad key"})},
    )
    response = _run(
        im.list_approvals(
            _request("GET", "/api/im/approvals", user=user, query={"conversation_id": CID})
        )
    )
    assert response.status == 503
    assert _body(response)["error"] == UNBOUND_ERROR


def test_list_upstream_failure_is_not_disguised_as_success(
    secrets, user, bound, monkeypatch
):
    _fake_flute(
        monkeypatch,
        routes={f"/api/v1/conversations/{CID}/approvals": (502, {"error": "boom"})},
    )
    response = _run(
        im.list_approvals(
            _request("GET", "/api/im/approvals", user=user, query={"conversation_id": CID})
        )
    )
    assert response.status == 502
    assert _body(response)["ok"] is False


# ── 5. 决策（POST resolve）─────────────────────────────


def test_resolve_forwards_choice_and_returns_decision(secrets, user, bound, monkeypatch):
    calls = _fake_flute(
        monkeypatch,
        routes={
            f"/api/v1/conversations/{CID}/approvals/ap_1/resolve": (
                200,
                {
                    "approval_id": "ap_1",
                    "conversation_id": CID,
                    "status": "approved",
                    "choice": "once",
                    "decided_by": UID,
                    "decided_at": "2026-11-22 14:02:00",
                },
            )
        },
    )
    response = _run(
        im.resolve_approval(
            _request(
                "POST", "/api/im/approvals/resolve", user=user,
                body={"conversation_id": CID, "approval_id": "ap_1", "choice": "once"},
            )
        )
    )
    assert response.status == 200
    body = _body(response)
    assert body["status"] == "approved"
    assert body["decided_by"] == UID
    assert body["decided_at"] == "2026-11-22 14:02:00"
    assert body["server_now"]
    assert calls == [
        ("POST", f"/api/v1/conversations/{CID}/approvals/ap_1/resolve", {"choice": "once"}, "dk_1")
    ]


def test_resolve_409_carries_the_winning_decision(secrets, user, bound, monkeypatch):
    """别处已经批过了：409 + 真实决议（谁、什么时候），卡片据此变灰而不是报错。"""
    _fake_flute(
        monkeypatch,
        routes={
            f"/api/v1/conversations/{CID}/approvals/ap_1/resolve": (
                409,
                {
                    "error": "已经处理过", "status": "approved", "choice": "once",
                    "approved_by": "ignored", "decided_by": "OTHERHUMAN00001",
                    "decided_at": "2026-11-22 14:01:00",
                },
            )
        },
    )
    response = _run(
        im.resolve_approval(
            _request(
                "POST", "/api/im/approvals/resolve", user=user,
                body={"conversation_id": CID, "approval_id": "ap_1", "choice": "deny"},
            )
        )
    )
    assert response.status == 409
    body = _body(response)
    assert body["status"] == "approved"
    assert body["decided_by"] == "OTHERHUMAN00001"
    assert body["choice"] == "once"
    assert "approved_by" not in body            # 白名单：只回页面用得上的


def test_resolve_410_marks_expired(secrets, user, bound, monkeypatch):
    _fake_flute(
        monkeypatch,
        routes={
            f"/api/v1/conversations/{CID}/approvals/ap_1/resolve": (
                410, {"error": "已过期", "status": "expired", "approval_id": "ap_1"}
            )
        },
    )
    response = _run(
        im.resolve_approval(
            _request(
                "POST", "/api/im/approvals/resolve", user=user,
                body={"conversation_id": CID, "approval_id": "ap_1", "choice": "once"},
            )
        )
    )
    assert response.status == 410
    assert _body(response)["status"] == "expired"


def test_resolve_requires_all_three_params(secrets, user, bound, monkeypatch):
    calls = _fake_flute(monkeypatch, routes={})
    for body in (
        {"approval_id": "ap_1", "choice": "once"},
        {"conversation_id": CID, "choice": "once"},
        {"conversation_id": CID, "approval_id": "ap_1"},
    ):
        response = _run(
            im.resolve_approval(
                _request("POST", "/api/im/approvals/resolve", user=user, body=body)
            )
        )
        assert response.status == 400
    assert calls == []


def test_resolve_does_not_validate_choice_locally(secrets, user, bound, monkeypatch):
    """决策值合不合法由牧笛判定（这里不预判），否则两边规则会漂。"""
    calls = _fake_flute(
        monkeypatch,
        routes={
            f"/api/v1/conversations/{CID}/approvals/ap_1/resolve": (
                400, {"error": "未知的决策值"}
            )
        },
    )
    response = _run(
        im.resolve_approval(
            _request(
                "POST", "/api/im/approvals/resolve", user=user,
                body={"conversation_id": CID, "approval_id": "ap_1", "choice": "teleport"},
            )
        )
    )
    assert response.status == 400
    assert calls and calls[0][2] == {"choice": "teleport"}


# ══════════════════════════════════════════════════════════════════
#  嵌入窗（/embed/api/approvals*）
# ══════════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def embed_env(tmp_path, monkeypatch):
    monkeypatch.setenv("EMBED_TENANT_KEYS", json.dumps({TENANT: SECRET}))
    monkeypatch.setenv("EMBED_TENANT_AGENTS", json.dumps({TENANT: [AGENT_HANDLE]}))
    monkeypatch.setenv("EMBED_TENANT_ORIGINS", json.dumps({TENANT: [ORIGIN]}))
    monkeypatch.setenv("WEB_SECRETS_DIR", str(tmp_path / "secrets"))
    db = str(tmp_path / "identity.db")
    monkeypatch.setenv("EMBED_IDENTITY_DB", db)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    monkeypatch.delenv("EMBED_FLUTE_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("EMBED_FLUTE_ADMIN_TOKEN_FILE", raising=False)
    return tmp_path


def _token(**over):
    claims = {
        "aud": "embed", "tenant": TENANT, "sub": "u_10293", "name": "张三",
        "agent": AGENT_HANDLE, "exp": int(time.time()) + 300,
    }
    claims.update(over)
    return embed.sign_token(claims, SECRET)


def _embed_request(method, path, *, token=None, query=None, body=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    request = make_mocked_request(method, path, headers=headers)
    if query:
        request._rel_url = request.rel_url.update_query(query)  # noqa: SLF001
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        request._read_bytes = raw  # noqa: SLF001

        async def _json():
            return json.loads(raw)

        request.json = _json  # type: ignore[method-assign]
    return request


def _fake_call(monkeypatch, routes):
    """替换 ``embed._call``：**最长前缀优先**（``/conversations/c1`` 是 ``…/approvals`` 的前缀）。"""
    calls: list[tuple[str, str, dict | None, str]] = []
    ordered = sorted(routes.items(), key=lambda kv: len(kv[0]), reverse=True)

    async def fake(method, path, *, principal, uid, body=None):
        calls.append((method, path, body, uid))
        for prefix, payload in ordered:
            if path.startswith(prefix):
                return payload
        return 404, {"error": "not found"}

    monkeypatch.setattr(embed, "_call", fake)
    return calls


def _agent_row():
    return {
        "uid": AGENT_UID, "handle": AGENT_HANDLE, "display_name": "客服小A",
        "kind": "agent", "agent_id": "a1", "online": True,
    }


def _own_conv(**over):
    conv = {"conversation_id": CID, "peer": {"uid": AGENT_UID, "handle": AGENT_HANDLE}}
    conv.update(over)
    return conv


def test_embed_list_forwards_status_and_uid(monkeypatch):
    calls = _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            f"/api/v1/conversations/{CID}": (200, _own_conv()),
            f"/api/v1/conversations/{CID}/approvals": (200, {"approvals": [_row()]}),
        },
    )
    response = _run(
        embed.get_approvals(
            _embed_request(
                "GET", "/embed/api/approvals", token=_token(),
                query={"conversation_id": CID, "status": "pending"},
            )
        )
    )
    assert response.status == 200
    body = _body(response)
    assert body["count"] == 1
    assert body["approvals"][0]["actions"][0]["label"] == "允许一次"
    assert body["server_now"]
    # 一次归属检查 + 一次转发；uid 一律由令牌身份推导
    uid = embed.resolve_uid(embed.verify_token(_token()))
    assert calls[-1][0] == "GET"
    assert calls[-1][1] == f"/api/v1/conversations/{CID}/approvals?status=pending"
    assert all(call[3] == uid for call in calls)


def test_embed_list_without_conversation_is_empty(monkeypatch):
    calls = _fake_call(monkeypatch, {"/api/v1/agents": (200, [_agent_row()])})
    response = _run(
        embed.get_approvals(
            _embed_request("GET", "/embed/api/approvals", token=_token())
        )
    )
    assert response.status == 200
    body = _body(response)
    assert body["approvals"] == [] and body["count"] == 0
    assert [c[1] for c in calls] == ["/api/v1/agents"]


def test_embed_list_rejects_foreign_conversation_without_reading_approvals(monkeypatch):
    calls = _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            f"/api/v1/conversations/{CID}": (
                200, {"conversation_id": CID, "peer": {"uid": "SOMEONEELSE00001"}}
            ),
        },
    )
    response = _run(
        embed.get_approvals(
            _embed_request(
                "GET", "/embed/api/approvals", token=_token(),
                query={"conversation_id": CID},
            )
        )
    )
    assert response.status == 403
    assert not any("/approvals" in call[1] for call in calls)


def test_embed_list_passes_410_through(monkeypatch):
    _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            f"/api/v1/conversations/{CID}": (200, _own_conv()),
            f"/api/v1/conversations/{CID}/approvals": (
                410, {"error": "已过期", "status": "expired", "approval_id": "ap_1"}
            ),
        },
    )
    response = _run(
        embed.get_approvals(
            _embed_request(
                "GET", "/embed/api/approvals", token=_token(),
                query={"conversation_id": CID},),
        )
    )
    assert response.status == 410
    body = _body(response)
    assert body["status"] == "expired"
    assert body["upstream_status"] == 410


def test_embed_list_without_token_is_403(monkeypatch):
    calls = _fake_call(monkeypatch, {})
    response = _run(
        embed.get_approvals(
            _embed_request("GET", "/embed/api/approvals", query={"conversation_id": CID})
        )
    )
    assert response.status == 403
    assert calls == []


def test_embed_resolve_forwards_choice(monkeypatch):
    calls = _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            f"/api/v1/conversations/{CID}": (200, _own_conv()),
            f"/api/v1/conversations/{CID}/approvals/ap_1/resolve": (
                200,
                {
                    "approval_id": "ap_1", "conversation_id": CID, "status": "approved",
                    "choice": "once", "decided_by": UID, "decided_at": "2026-11-22 14:02:00",
                },
            ),
        },
    )
    response = _run(
        embed.post_approval_resolve(
            _embed_request(
                "POST", "/embed/api/approvals/resolve", token=_token(),
                body={"conversation_id": CID, "approval_id": "ap_1", "choice": "once"},
            )
        )
    )
    assert response.status == 200
    body = _body(response)
    assert body["status"] == "approved" and body["decided_by"] == UID
    assert calls[-1][1] == f"/api/v1/conversations/{CID}/approvals/ap_1/resolve"
    assert calls[-1][2] == {"choice": "once"}


def test_embed_resolve_409_keeps_decision_but_hides_upstream_text(monkeypatch):
    upstream_text = "approval already resolved by operator: internal hint"
    _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            f"/api/v1/conversations/{CID}": (200, _own_conv()),
            f"/api/v1/conversations/{CID}/approvals/ap_1/resolve": (
                409,
                {"error": upstream_text, "status": "denied", "decided_by": "OTHERHUMAN00001"},
            ),
        },
    )
    response = _run(
        embed.post_approval_resolve(
            _embed_request(
                "POST", "/embed/api/approvals/resolve", token=_token(),
                body={"conversation_id": CID, "approval_id": "ap_1", "choice": "once"},
            )
        )
    )
    assert response.status == 409
    body = _body(response)
    assert body["status"] == "denied"
    assert body["decided_by"] == "OTHERHUMAN00001"
    assert upstream_text not in json.dumps(body, ensure_ascii=False)


def test_embed_without_provisioning_token_is_503_not_500(monkeypatch):
    """服务端没配签发令牌 ⇒ 一句人话（5xx 但可判读），不是一张崩掉的栈。"""
    monkeypatch.delenv("EMBED_FLUTE_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("EMBED_FLUTE_ADMIN_TOKEN_FILE", raising=False)
    monkeypatch.setattr(embed, "flute_call", _raising_if_called)
    response = _run(
        embed.get_approvals(
            _embed_request(
                "GET", "/embed/api/approvals", token=_token(), query={"conversation_id": CID}
            )
        )
    )
    assert response.status in (502, 503)
    assert response.status != 500
    assert _body(response)["ok"] is False


async def _raising_if_called(*args, **kwargs):  # pragma: no cover - 只是不该被调用
    raise AssertionError("凭据没签到就不该打上游")


def test_embed_resolve_rejects_missing_params(monkeypatch):
    calls = _fake_call(monkeypatch, {"/api/v1/agents": (200, [_agent_row()])})
    response = _run(
        embed.post_approval_resolve(
            _embed_request(
                "POST", "/embed/api/approvals/resolve", token=_token(),
                body={"approval_id": "ap_1"},
            )
        )
    )
    assert response.status == 400
    assert not any("/approvals/" in call[1] for call in calls)


# ══════════════════════════════════════════════════════════════════
#  壳页接线（同一份组件）
# ══════════════════════════════════════════════════════════════════


def test_embed_shell_inlines_the_shared_card_component():
    page = embed._shell_html(TENANT)
    assert "__APPROVAL_CARD_JS__" not in page
    source = (STATIC / "approval-card.js").read_text(encoding="utf-8")
    assert "ShellApprovals" in page
    # 内联的是同一份文件（不是另抄一份渲染逻辑）
    assert source.splitlines()[-1].strip() in page
    assert '"/embed/api/approvals?conversation_id="' in page
    assert 'resolveUrl: "/embed/api/approvals/resolve"' in page
    # 窄容器不溢出
    assert ".ap-actions{display:flex;gap:8px;flex-wrap:wrap}" in page
    assert "max-width:100%;min-width:0" in page


def test_web_shell_references_the_same_component_and_bumps_version():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "ui/approval-card.js?v=" in html
    assert html.index("approval-card.js") < html.index("ui/app.js")   # 组件先加载
    assert "window.ShellApprovals" in app_js
    assert "imApprovals.setConversation(" in app_js
    assert "imApprovals.refresh()" in app_js


# ══════════════════════════════════════════════════════════════════
#  渲染组件（node 真跑 approval-card.js）
# ══════════════════════════════════════════════════════════════════


def _node_js():
    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node，跳过授权卡片的执行级验证")
    return str(node)


JS_HARNESS = r"""
const A = require(__CARD__);

function El(tag) {
  this.tagName = tag;
  this.children = [];
  this._className = "";
  this.attributes = {};
  this.listeners = {};
  this.hidden = false;
  this.textContent = "";
  this.disabled = false;
  this.parentNode = null;
  const self = this;
  this.classList = {
    toggle: function (c, on) {
      const parts = self._className.split(" ").filter(Boolean);
      const has = parts.indexOf(c) >= 0;
      if (on === undefined) { on = !has; }
      if (on && !has) { parts.push(c); }
      if (!on && has) { parts.splice(parts.indexOf(c), 1); }
      self._className = parts.join(" ");
      return on;
    }
  };
}
Object.defineProperty(El.prototype, "className", {
  get: function () { return this._className; },
  set: function (v) { this._className = String(v); }
});
El.prototype.appendChild = function (child) {
  child.parentNode = this;
  this.children.push(child);
  return child;
};
El.prototype.insertBefore = function (child, ref) {
  child.parentNode = this;
  const i = ref ? this.children.indexOf(ref) : -1;
  if (i < 0) { this.children.push(child); return child; }
  this.children.splice(i, 0, child);
  return child;
};
El.prototype.removeChild = function (child) {
  const i = this.children.indexOf(child);
  if (i >= 0) { this.children.splice(i, 1); child.parentNode = null; }
  return child;
};
El.prototype.setAttribute = function (k, v) { this.attributes[k] = String(v); };
El.prototype.getAttribute = function (k) { return this.attributes[k]; };
El.prototype.addEventListener = function (type, fn) {
  (this.listeners[type] = this.listeners[type] || []).push(fn);
};
El.prototype.click = function () {
  (this.listeners.click || []).slice().forEach(function (fn) { fn(); });
};

const doc = { createElement: function (tag) { return new El(tag); } };

function buttons(root) {
  const out = [];
  (function walk(n) {
    if (!n) { return; }
    if ((" " + n.className + " ").indexOf(" ap-btn ") >= 0) {
      const item = {
        label: n.textContent,
        choice: n.getAttribute("data-choice"),
        disabled: n.disabled,
        cls: n.className
      };
      Object.defineProperty(item, "el", { value: n, enumerable: false });
      out.push(item);
    }
    (n.children || []).forEach(walk);
  })(root);
  return out;
}

const NOON = new Date(2026, 10, 22, 14, 0, 0).getTime();
const PENDING = {
  approval_id: "ap_1",
  conversation_id: "c_1",
  agent_uid: "agent-a",
  title: "部署到生产",
  body: "把 v1.2 发布到生产环境，影响 3 台机器。",
  actions: [
    { label: "允许一次", choice: "once", style: "primary" },
    { label: "拒绝", choice: "deny", style: "danger" }
  ],
  status: "pending",
  expires_at: "2026-11-22 14:05:00",
  created_at: "2026-11-22 14:00:00"
};

(async function () {
  const out = {};

  out.parse = [
    A.parseLocal("2026-11-22 14:05:00"),
    A.parseLocal("2026-11-22T14:05:00"),
    A.parseLocal("2026-11-22"),
    A.parseLocal("")
  ];
  out.remaining = [
    A.remainingSeconds("2026-11-22 14:05:00", NOON, 0),
    A.remainingSeconds("2026-11-22 14:05:00", NOON, 60000),
    A.remainingSeconds("2026-11-22 14:05:00", NOON + 600000, 0),
    A.remainingSeconds("", NOON, 0)
  ];
  out.countdown = [A.countdownText(300), A.countdownText(61), A.countdownText(0), A.countdownText(-1)];
  out.status = [
    A.statusOf(PENDING, NOON, 0),
    A.statusOf(PENDING, NOON + 600000, 0),
    A.statusOf({ status: "approved" }, NOON, 0)
  ];
  out.risk = [
    A.riskLabel([{ style: "danger" }]),
    A.riskLabel([{ style: "primary" }]),
    A.riskLabel([])
  ];
  out.norm = A.normalizeActions([
    { label: "允许一次", choice: "once", style: "primary" },
    { choice: "deny", style: "weird" },
    { label: "没有决策值" },
    null,
    "junk"
  ]);
  out.decision = [
    A.decisionText({ status: "approved", decided_by: "u_1", decided_at: "2026-11-22 14:02:00" }, "u_1"),
    A.decisionText({ status: "denied", decided_by: "other", decided_at: "2026-11-22 14:02:00" }, "u_1"),
    A.decisionText({ status: "expired", decided_at: "2026-11-22 14:02:00" }, "u_1")
  ];

  /* 审批人身份（#25b）：名字优先 → 「我」→ 人话运行名 → **掩码**。
     36 位 open_id 任何路径都不许原样上卡。 */
  const OPEN_ID = "ou_TEST_OPEN_ID_0000000000";
  out.identity = {
    named: A.decisionText({
      status: "approved", decided_by: OPEN_ID, decided_by_name: "张三",
      decided_at: "2026-11-22 14:02:00"
    }, "u_1"),
    masked: A.decisionText({
      status: "approved", decided_by: OPEN_ID, decided_at: "2026-11-22 14:02:00"
    }, "u_1"),
    me: A.decisionText({
      status: "approved", decided_by: OPEN_ID, decided_at: "2026-11-22 14:02:00"
    }, OPEN_ID),
    mask: A.maskWho(OPEN_ID),
    short: A.maskWho("u_1"),
    worker: A.shortWho("agent-worker-01", "u_1"),
    agent: A.shortWho("agent-a", "u_1")
  };
  out.titles = {
    fromTitle: A.cardTitle({ title: "部署到生产", action: "story.delete" }),
    fromAction: A.cardTitle({ action: "story.delete" }),
    unknownAction: A.cardTitle({ action: "weird.thing" }),
    nothing: A.cardTitle({})
  };

  const ctx = { viewerUid: "", now: function () { return NOON; }, skew: 0, onChoice: function () {} };
  const r1 = A.renderCard(doc, PENDING, ctx);
  out.pending = {
    status: r1.node.getAttribute("data-status"),
    buttons: buttons(r1.node),
    countdown: r1.parts.countdown.textContent,
    countdownHidden: r1.parts.countdown.hidden,
    stateHidden: r1.parts.state.hidden,
    risk: r1.parts.risk.textContent,
    title: (r1.node.children[0].children[1] || {}).textContent
  };

  const expiredCtx = { viewerUid: "", now: function () { return NOON + 600000; }, skew: 0 };
  const r2 = A.renderCard(doc, PENDING, expiredCtx);
  out.expired = {
    status: r2.node.getAttribute("data-status"),
    state: r2.parts.state.textContent,
    stateHidden: r2.parts.state.hidden,
    buttons: buttons(r2.node),
    countdownHidden: r2.parts.countdown.hidden,
    actionsHidden: r2.parts.actions.hidden
  };

  const decided = Object.assign({}, PENDING, {
    status: "denied", decided_by: "u_1", decided_at: "2026-11-22 14:02:00", choice: "deny"
  });
  const r3 = A.renderCard(doc, decided, { viewerUid: "u_1", now: function () { return NOON; }, skew: 0 });
  out.decided = {
    status: r3.node.getAttribute("data-status"),
    state: r3.parts.state.textContent,
    buttons: buttons(r3.node)
  };

  // 按钮文案来自 actions：换文案，页面跟着变
  const custom = Object.assign({}, PENDING, {
    actions: [{ label: "批准上线", choice: "allow", style: "primary" }]
  });
  out.custom = buttons(A.renderCard(doc, custom, ctx).node).map(function (b) { return b.label; });

  // ── 控制器：一次决策只发一个 POST（重复点击不发第二次）─────────
  const calls = [];
  let phase = 0;
  globalThis.fetch = function (url, opts) {
    calls.push({ url: String(url), method: (opts && opts.method) || "GET", body: opts && opts.body });
    if ((opts && opts.method) === "POST") {
      return Promise.resolve({
        ok: true, status: 200,
        json: function () {
          return Promise.resolve({
            ok: true, approval_id: "ap_1", status: "approved", choice: "once",
            decided_by: "u_1", decided_at: "2026-11-22 14:02:00"
          });
        }
      });
    }
    phase += 1;
    const list = phase === 1 ? [PENDING] : [Object.assign({}, PENDING, {
      status: "approved", decided_by: "u_1", decided_at: "2026-11-22 14:02:00", choice: "once"
    })];
    return Promise.resolve({
      ok: true, status: 200,
      json: function () {
        return Promise.resolve({
          ok: true, server_now: "2026-11-22 14:00:00", approvals: list
        });
      }
    });
  };

  const mount = new El("div");
  const ctl = A.create({
    mount: mount,
    document: doc,
    viewerUid: function () { return "u_1"; },
    listUrl: function (cid, status) { return "/api/approvals?conversation_id=" + cid; },
    resolveUrl: "/api/approvals/resolve",
    headers: function () { return { "x-csrf-token": "t" }; },
    now: function () { return NOON; }
  });

  ctl.setConversation("c_1");
  await new Promise(function (r) { setTimeout(r, 20); });
  out.afterRefresh = { count: ctl.count(), calls: calls.length, cards: mount.children.length };

  const btns = buttons(mount);
  btns[0].el.click();
  btns[0].el.click();
  btns[0].el.click();
  await new Promise(function (r) { setTimeout(r, 20); });

  out.afterClick = {
    posts: calls.filter(function (c) { return c.method === "POST"; }).length,
    postUrl: (calls.filter(function (c) { return c.method === "POST"; })[0] || {}).url,
    postBody: JSON.parse((calls.filter(function (c) { return c.method === "POST"; })[0] || {}).body || "{}"),
    status: mount.children[0].getAttribute("data-status"),
    state: buttons(mount).length,
    disabled: buttons(mount).map(function (b) { return b.disabled; })
  };

  // 轮询刷新把别处的决议带回来：卡片跟着变灰
  await ctl.refresh();
  out.afterPoll = {
    status: mount.children[0].getAttribute("data-status"),
    stateText: mount.children[0].children.map(function (c) { return c.className; }).indexOf("ap-state") >= 0
      ? mount.children[0].children[mount.children[0].children.map(function (c) { return c.className; }).indexOf("ap-state")].textContent
      : ""
  };

  // 切会话：卡片清空（旧会话的授权不能留在页面上）
  ctl.reset();
  out.afterReset = { count: ctl.count(), cards: mount.children.length };

  // ── 时间轴锚定：卡片插在「比它新的那条消息」之前，而不是永远在末尾 ──
  const mount2 = new El("div");
  const newer = new El("div");
  newer.setAttribute("data-created-at", "2026-11-22 14:30:00");
  mount2.appendChild(newer);
  globalThis.fetch = function () {
    return Promise.resolve({ ok: true, status: 200, json: function () {
      return Promise.resolve({ ok: true, server_now: "2026-11-22 14:00:00", approvals: [PENDING] });
    } });
  };
  const ctl2 = A.create({
    mount: mount2, document: doc,
    viewerUid: function () { return "u_1"; },
    listUrl: function () { return "/x"; },
    resolveUrl: "/resolve",
    headers: function () { return {}; },
    now: function () { return NOON; },
    anchorFor: function (createdAt) {
      for (let i = 0; i < mount2.children.length; i++) {
        const ts = mount2.children[i].getAttribute("data-created-at");
        if (ts && ts > createdAt) { return mount2.children[i]; }
      }
      return null;
    }
  });
  ctl2.setConversation("c_1");
  await new Promise(function (r) { setTimeout(r, 20); });
  out.anchor = {
    first: mount2.children[0].className,
    second: mount2.children[1].getAttribute("data-created-at")
  };

  console.log(JSON.stringify(out));
})().catch(function (err) {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""


def _run_card_js() -> dict:
    harness = JS_HARNESS.replace("__CARD__", json.dumps(str(STATIC / "approval-card.js")))
    result = subprocess.run(
        [_node_js(), "-e", harness], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_card_time_math_matches_server_clock():
    data = _run_card_js()
    noon = data["parse"][0]
    assert data["parse"][1] == noon            # "T" 分隔也认
    assert data["parse"][2] == 0               # 只有日期 ⇒ 没有到期时刻
    assert data["parse"][3] == 0
    assert data["remaining"][0] == 300         # 14:00 → 14:05
    assert data["remaining"][1] == 240         # 服务端快 60 秒 ⇒ 少 60 秒
    assert data["remaining"][2] == 0           # 已到点
    assert data["remaining"][3] == -1          # 没有到期时刻
    assert data["countdown"] == ["剩余 5:00", "剩余 1:01", "已超时", ""]
    assert data["status"] == ["pending", "expired", "approved"]


def test_card_actions_are_rendered_from_server_payload():
    data = _run_card_js()
    assert [b["label"] for b in data["pending"]["buttons"]] == ["允许一次", "拒绝"]
    assert [b["choice"] for b in data["pending"]["buttons"]] == ["once", "deny"]
    assert "ap-btn-primary" in data["pending"]["buttons"][0]["cls"]
    assert "ap-btn-danger" in data["pending"]["buttons"][1]["cls"]
    # 改一条 actions 文案，页面跟着变（组件里没有写死的决策文案）
    assert data["custom"] == ["批准上线"]
    assert data["norm"] == [
        {"label": "允许一次", "choice": "once", "style": "primary"},
        {"label": "deny", "choice": "deny", "style": "default"},
    ]
    assert data["risk"] == ["危险操作", "需确认", "需确认"]


def test_card_pending_shows_countdown_and_is_actionable():
    pending = _run_card_js()["pending"]
    assert pending["status"] == "pending"
    assert pending["countdown"] == "剩余 5:00"
    assert pending["countdownHidden"] is False
    assert pending["stateHidden"] is True
    assert all(b["disabled"] is False for b in pending["buttons"])
    assert pending["title"] == "部署到生产"


def test_card_expired_before_server_sweep_shows_expired():
    """到点后（服务端巡检还没落库）卡片必须显示「已超时」，不是「待决策」。"""
    expired = _run_card_js()["expired"]
    assert expired["status"] == "expired"
    assert expired["state"].startswith("已超时")
    assert expired["countdownHidden"] is True
    assert expired["actionsHidden"] is True
    assert all(b["disabled"] is True for b in expired["buttons"])


def test_card_decided_shows_decider_and_time():
    decided = _run_card_js()["decided"]
    assert decided["status"] == "denied"
    assert decided["state"] == "已拒绝 · 我 · 11-22 14:02"
    assert all(b["disabled"] is True for b in decided["buttons"])


#: 长机器键（open_id 形态、> 12 字符 ⇒ 必然被掩码；带下划线的假值，不是真身份）
OPEN_ID = "ou_TEST_OPEN_ID_0000000000"


def test_card_decider_name_beats_the_machine_key():
    """有名字（快照 / 上游给的名字）⇒ 显示名字，不显示机器键。"""
    identity = _run_card_js()["identity"]
    assert identity["named"] == "已批准 · 张三 · 11-22 14:02"


def test_card_decider_without_a_name_is_masked_not_raw():
    """没有名字 ⇒ 掩码（`ou_04b…2d07`）；**绝不**把 36 位 open_id 端上去。"""
    identity = _run_card_js()["identity"]
    masked = identity["masked"]
    assert OPEN_ID not in masked, f"完整 open_id 上卡了：{masked}"
    assert masked == f"已批准 · {identity['mask']} · 11-22 14:02"
    assert len(identity["mask"]) < 20
    assert identity["mask"] == OPEN_ID[:6] + "…" + OPEN_ID[-4:]


def test_card_viewer_sees_themselves_as_me():
    """查看者本人 ⇒ 仍显示「我」（身份优先于名字）。"""
    identity = _run_card_js()["identity"]
    assert identity["me"] == "已批准 · 我 · 11-22 14:02"


def test_card_short_ids_stay_readable_and_running_names_stay_human():
    identity = _run_card_js()["identity"]
    assert identity["short"] == "u_1"          # 短键不打码
    assert identity["worker"] == "agent-…r-01"  # 长机器键兜底掩码
    assert identity["agent"] == "agent-a"


def test_card_title_falls_back_to_the_action_label():
    """标题：title 优先 → 动作人话标签 → 中性兜底（不再一律「需要授权」）。"""
    titles = _run_card_js()["titles"]
    assert titles["fromTitle"] == "部署到生产"
    assert titles["fromAction"] == "删除 Story"
    assert titles["unknownAction"] == "weird.thing"   # 未登记动作回退原文
    assert titles["nothing"] == "需要授权"


def test_card_controller_sends_one_request_per_decision():
    data = _run_card_js()
    assert data["afterRefresh"] == {"count": 1, "calls": 1, "cards": 1}
    after = data["afterClick"]
    assert after["posts"] == 1                       # 点三次只发一个 POST
    assert after["postUrl"] == "/api/approvals/resolve"
    assert after["postBody"] == {
        "conversation_id": "c_1", "approval_id": "ap_1", "choice": "once"
    }
    assert after["status"] == "approved"             # 决策回来立刻变灰
    assert after["disabled"] == [True, True]
    assert data["afterPoll"]["status"] == "approved"  # 轮询刷新不把已决议的卡片改回 pending
    assert data["afterReset"] == {"count": 0, "cards": 0}


def test_card_is_anchored_at_apply_time_not_list_tail():
    """卡片要落在申请发生的那一刻：插到第一条比它新的消息之前。"""
    anchor = _run_card_js()["anchor"]
    assert anchor["first"] == "approval-card"          # 卡片在更早的位置
    assert anchor["second"] == "2026-11-22 14:30:00"   # 更新的那条消息被推到后面
