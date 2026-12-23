"""审批卡 UX 收尾（#371）· Approval card UX follow-up.

六个缺陷的机检化（zh 与 en 各一组）：

1. **标题**按 action / ``target_class`` / ``target`` 区分（远程发布 / 修改代码 / 需要授权）；
2. **why_label** 改为「原因」/ Reason（key 不变，zh/en 同步）；
3. **原因人话化**：guard 判据走确定性模板（机器串仍留在 ``context.reason``）；
4. ``code.*`` 只保留**一个**命令块：完整命令（不截 200 字符），同一命令不渲染两遍；
5. **去重脚注**：去掉正文里重复的机器尾巴（``[operator=...]``）；脚注只留
   正文未出现的技术字段；
6. **审批人显示人名**：优先身份账本（``account_bindings`` → ``identities.display_name``），
   账本 miss 走 Feishu 名称来源，都 miss 才掩码（绝不回退完整 open_id）。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from shepherd import identity_store
from shepherd.approval.adapters import (
    TARGET_BODY_MAX,
    FeishuApprovalAdapter,
    build_approval_body,
    build_approval_intent,
)
from shepherd.approval.engine import ApprovalRequest
from shepherd.gateway import people_lookup
from shepherd.locales import LocaleManager

LANGS = ("zh", "en")
OPEN_ID = "ou_UX_APPROVER_000000000000"
CHAT_ID = "oc_ux_chat"
REMOTE_TARGET = "terminal: cd /repo && git push origin main"
MACHINE_REASON = (
    "远程发布写操作（git push）· remote publish requires explicit authorization — "
    "terminal [operator=agent-a role=platform-admin mode=developer "
    "target_class=remote target=git push]"
)


def _t(lang: str, key: str, **kwargs) -> str:
    return LocaleManager(lang).t(key, **kwargs)


def _req(
    *,
    action: str = "code.modify",
    rid: str = "apv-ux",
    target: str = REMOTE_TARGET,
    risk: str = "P1",
    context: dict | None = None,
    chat_id: str = CHAT_ID,
) -> ApprovalRequest:
    return ApprovalRequest(
        id=rid,
        action=action,
        target=target,
        risk_level=risk,
        requester="agent:ux",
        chat_id=chat_id,
        context=json.dumps(context or {}, ensure_ascii=False),
        created_at="2026-12-23 10:00:00",
    )


def _remote_ctx(**overrides) -> dict:
    ctx = {
        "tool": "terminal",
        "category": "self_modify",
        "mode": "developer",
        "operator": "agent-a",
        "operator_role": "platform-admin",
        "target_class": "remote",
        "reason": MACHINE_REASON,
    }
    ctx.update(overrides)
    return ctx


# ══════════════════════════════════════════════════════════════════
#  ① 标题：远程发布 / 修改代码 / 需要授权
# ══════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("lang", LANGS)
def test_title_distinguishes_remote_publish(lang):
    req = _req(target=REMOTE_TARGET, context=_remote_ctx())
    title = build_approval_intent(req, lang).title

    assert _t(lang, "approval.title_labels.remote_publish") in title
    assert _t(lang, "approval.action_labels.code_modify") not in title


@pytest.mark.parametrize("lang", LANGS)
def test_title_detects_remote_publish_from_target_shape(lang):
    """``target_class`` 缺失时，命令形态（git push）也能认出远程发布."""
    req = _req(target=REMOTE_TARGET, context={"category": "self_modify", "reason": "x"})
    title = build_approval_intent(req, lang).title

    assert _t(lang, "approval.title_labels.remote_publish") in title


@pytest.mark.parametrize("lang", LANGS)
def test_ordinary_code_modify_keeps_its_human_label(lang):
    req = _req(
        target="terminal: python -m pytest tests/ -q",
        context=_remote_ctx(target_class="framework", reason="machine [operator=x]"),
    )
    title = build_approval_intent(req, lang).title

    assert _t(lang, "approval.action_labels.code_modify") in title
    assert _t(lang, "approval.title_labels.remote_publish") not in title


@pytest.mark.parametrize("lang", LANGS)
def test_unknown_action_title_falls_back_to_needs_approval(lang):
    req = _req(action="plugin.install", target="plugin: demo", context={})
    title = build_approval_intent(req, lang).title

    assert _t(lang, "approval.title_labels.needs_approval") in title
    assert "plugin.install" not in title


# ══════════════════════════════════════════════════════════════════
#  ② label：原因 / Reason
# ══════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("lang", LANGS)
def test_why_label_is_the_short_reason_word(lang):
    expected = "**原因**" if lang == "zh" else "**Reason**"
    assert _t(lang, "approval.why_label") == expected

    body, _sentence = build_approval_body(_req(context=_remote_ctx()), lang)
    assert body.startswith(expected)
    if lang == "zh":
        assert "为什么需要授权" not in body


# ══════════════════════════════════════════════════════════════════
#  ③ reason：确定性模板（机器串留在审计字段）
# ══════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize(
    ("tclass", "verdict"),
    [
        ("remote", "remote_publish"),
        ("soul", "soul_edit"),
        ("framework", "framework_edit"),
        ("other", "protected_dir"),
    ],
)
def test_reason_template_follows_guard_verdict(lang, tclass, verdict):
    req = _req(
        target=REMOTE_TARGET if tclass == "remote" else "terminal: echo hi",
        context=_remote_ctx(target_class=tclass),
    )
    body, _sentence = build_approval_body(req, lang)

    assert _t(lang, f"approval.reason_templates.{verdict}") in body
    assert "operator=" not in body
    assert MACHINE_REASON not in body


@pytest.mark.parametrize("lang", LANGS)
def test_machine_reason_stays_in_the_request_for_audit(lang):
    req = _req(context=_remote_ctx())
    card = FeishuApprovalAdapter.build_card(req, locale=lang)
    body = card["elements"][0]["content"]

    assert _t(lang, "approval.reason_templates.remote_publish") in body
    assert "operator=" not in body
    assert req.context_dict()["reason"] == MACHINE_REASON


@pytest.mark.parametrize("lang", LANGS)
def test_explicit_reason_is_kept_and_machine_suffix_stripped(lang):
    reason = (
        "清理项目 [operator=agent-a role=platform-admin mode=developer "
        "target_class=other target=/data]"
    )
    req = _req(action="project.delete", target="project: demo", context={"reason": reason})
    body, _sentence = build_approval_body(req, lang)

    assert "清理项目" in body
    assert "operator=" not in body
    assert "target_class=other" not in body


# ══════════════════════════════════════════════════════════════════
#  ④ code.* 只保留一个命令块 + 完整命令
# ══════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("lang", LANGS)
def test_code_action_renders_one_full_command_block(lang):
    tail = "TAIL_MARKER_372"
    command = "python -m pytest " + ("tests/very/long/path " * 12) + "--flag " + tail
    target = f"terminal: {command}"
    assert len(target) > 200

    req = _req(target=target, context=_remote_ctx())
    body, _sentence = build_approval_body(req, lang)

    assert body.count("```") == 2, "只允许一个命令块"
    assert _t(lang, "approval.target_label") not in body, "code.* 不再重复目标块"
    assert body.count(tail) == 1, "同一命令只渲染一次"
    preview = body.split("```")[1].strip()
    assert preview == target, "完整命令（不静默截断 200 字符）"


@pytest.mark.parametrize("lang", LANGS)
def test_overlong_command_truncates_with_pointer_to_approval_record(lang):
    target = "terminal: " + ("x" * TARGET_BODY_MAX) + "DROPPED_TAIL"
    req = _req(rid="apv-ux-long", target=target, context=_remote_ctx())
    body, _sentence = build_approval_body(req, lang)

    assert "DROPPED_TAIL" not in body
    assert _t(lang, "approval.target_truncated", id="apv-ux-long") in body


# ══════════════════════════════════════════════════════════════════
#  ⑤ 脚注去重（机器尾巴 + 已在正文出现的技术字段）
# ══════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("lang", LANGS)
def test_footnote_skips_duplicated_machine_fields(lang):
    req = _req(target=REMOTE_TARGET, context=_remote_ctx())
    body, _sentence = build_approval_body(req, lang)
    footnote = body.rstrip().splitlines()[-1]

    assert footnote.startswith("<font color='grey'>")
    assert "operator=" not in body
    assert "role=" not in body
    assert "mode=" not in body
    assert "target_class=" not in body
    assert "target=" not in body

    # tool 已在命令块前缀（terminal: …）出现 ⇒ 脚注不重复
    assert "tool: terminal" not in footnote
    assert "terminal:" in body.replace(footnote, "")
    # 正文未出现的技术字段仍留在脚注（排障可查）
    assert "mode: developer" in footnote
    assert "target_class: remote" in footnote
    assert "operator_role: platform-admin" in footnote
    assert "category: self_modify" in footnote


# ══════════════════════════════════════════════════════════════════
#  ⑥ 审批人显示：账本 → Feishu 名称来源 → 掩码
# ══════════════════════════════════════════════════════════════════


def _write_runtime_db(path: str, *, member_name: str = "") -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE chat_members_cache (
                chat_id TEXT NOT NULL, open_id TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                PRIMARY KEY (chat_id, open_id)
            );
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, chat_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE messages (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL DEFAULT '',
                sender_id TEXT, sender_uid TEXT, sender_name TEXT
            );
            """
        )
        if member_name:
            conn.execute(
                "INSERT INTO chat_members_cache (chat_id, open_id, name) VALUES (?, ?, ?)",
                (CHAT_ID, OPEN_ID, member_name),
            )
        conn.commit()
    finally:
        conn.close()


def _write_ledger(path: str, *, display_name: str = "账本姓名") -> None:
    store = identity_store.IdentityStore(path)
    try:
        ident = store.create_identity(
            "human", handle="ux-ledger-user", display_name=display_name
        )
        store.bind("feishu", "open_id", OPEN_ID, ident.uid)
    finally:
        store.close()


def _resolved_note(lang: str, shown: str) -> str:
    card = FeishuApprovalAdapter.build_resolved_card(
        decision="approve",
        decided_by=shown,
        decided_at="2026-12-23 11:00",
        req=_req(context=_remote_ctx()),
        locale=lang,
    )
    return card["elements"][-1]["elements"][0]["content"]


@pytest.mark.parametrize("lang", LANGS)
def test_approver_name_prefers_identity_ledger(tmp_path, monkeypatch, lang):
    runtime = str(tmp_path / "runtime.db")
    _write_runtime_db(runtime, member_name="成员缓存名")
    ledger = str(tmp_path / "identity.db")
    _write_ledger(ledger, display_name="账本姓名")
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", runtime)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", ledger)

    cache: dict[str, str] = {}
    shown = people_lookup.decided_by_display(
        OPEN_ID, "", chat_id=CHAT_ID, cache=cache, deep=False
    )
    assert shown == "账本姓名", "身份账本优先于 Feishu 成员缓存"
    assert cache[OPEN_ID] == "账本姓名"

    note = _resolved_note(lang, shown)
    assert "账本姓名" in note
    assert "ou_" not in note
    assert people_lookup.mask_person_id(OPEN_ID) not in note


@pytest.mark.parametrize("lang", LANGS)
def test_approver_name_falls_back_to_feishu_name_on_ledger_miss(
    tmp_path, monkeypatch, lang
):
    runtime = str(tmp_path / "runtime.db")
    _write_runtime_db(runtime, member_name="成员缓存名")
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", runtime)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "missing-identity.db"))

    shown = people_lookup.decided_by_display(
        OPEN_ID, "", chat_id=CHAT_ID, cache={}, deep=False
    )
    assert shown == "成员缓存名"

    note = _resolved_note(lang, shown)
    assert "成员缓存名" in note
    assert "ou_" not in note


@pytest.mark.parametrize("lang", LANGS)
def test_approver_name_masks_only_when_all_sources_miss(tmp_path, monkeypatch, lang):
    runtime = str(tmp_path / "runtime.db")
    _write_runtime_db(runtime)
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", runtime)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "missing-identity.db"))

    shown = people_lookup.decided_by_display(
        OPEN_ID, "", chat_id=CHAT_ID, cache={}, deep=False
    )
    assert shown == people_lookup.mask_person_id(OPEN_ID)
    assert shown != OPEN_ID

    # 落快照时（mask_fallback=False）解析不到 ⇒ 空串，不把掩码固化成名字
    assert (
        people_lookup.decided_by_display(
            OPEN_ID,
            "",
            chat_id=CHAT_ID,
            cache={},
            deep=False,
            mask_fallback=False,
        )
        == ""
    )

    note = _resolved_note(lang, shown)
    assert shown in note
    assert OPEN_ID not in note
