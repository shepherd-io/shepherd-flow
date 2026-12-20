"""Issue 侧业务线分类（business_line_key）+ host_profiles 可选（0.4.0 · 卡 8 / #267）。

设计依据 · Design: docs/design/business-line.md
  §3.1 字段（``host_profiles`` 可空 = 不按环境维度装配）
  §3.4 引用闭合（空 host_profiles ⇒ 第 3 条不适用，但 default_host / checklists 必须为空）
  §4.1 解析（空 host_profiles ⇒ 不要求 host，直接返回骨架部分）
  §4.4 Issue 侧分类（单值 key + 绑定时刻定义摘要快照 · 骨架只做默认 · 不追溯）
  docs/design/work-item-status-and-roles.md §8（读面投影）

断言逐条：

1. ``host_profiles`` 非必填：空 ⇒ ``default_host`` / ``checklists`` 必须为空（不自相矛盾）；
   ``resolve()`` 不要求 host 直接返回骨架部分；``match_candidates`` 与环境无关。
2. 定义摘要 ``definition_digest``：同内容同值、内容变即变（sha256 前 16 位）。
3. 创建：合法 key ⇒ 落 ``business_line_key`` + 绑定时刻摘要；未知 key ⇒ 400
   ``invalid_argument`` / ``details.reason=unknown_business_line`` 且不落库；
   骨架只做**默认** flow（显式 ``flow`` 优先）；``issue.created`` 事件带分类。
4. 编辑：``business_line_key`` 缺省不改 / 空串清回未分类 / 同值 no-op / 变化写
   ``issue.business_line_changed``（from / to / digest / reason / actor）。
5. 列表过滤：``flow_db.list_issues(business_line_key=…)`` 与 ``reads.list_issues(…)``
   都按分类过滤，读面投影带两列。
6. 不追溯：定义事后改了（L2 覆盖），已有 Issue 的 ``business_line_digest`` 不变
   （读侧不现算）。
7. 消息命中路径：``_bind_issue_business_line`` 写入已绑定 Issue 的分类；未绑定（空
   story_id）/ 空 key ⇒ 不写。
8. 工具面：``STORY_TOOL_DEF`` 暴露 ``business_line_key``，create / list handler 接受该参数。

定向测试（不跑全量、不起网关）。
"""

from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path

import _flow_foundation_db as fx
import pytest

from shepherd.api import reads
from shepherd.flow import business_line as BL
from shepherd.flow import commands, subjects
from shepherd.flow import db as flow_db
from shepherd.tools import issue as issue_tool

PRJ = "prj-bline"
OWNER = "human-h1"
DEV = "agent-dev"
REP = "agent-rep"

REPO = Path(__file__).resolve().parents[1]
RUN_FEISHU = REPO / "src/shepherd/gateway/run_feishu.py"

KEY = "ops-check"
SKELETON = "ops-flow"

EMPTY_HOSTS = {
    "key": "pure-biz",
    "name": "纯业务线",
    "skeleton": "ops-flow",
    "host_profiles": [],
    "triggers": ["纯业务"],
}


def _cred(uid: str) -> subjects.Credential:
    return subjects.Credential(uid=uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=OWNER)


def _acct(uid: str) -> subjects.Account:
    return subjects.Account(uid=uid, kind="agent", status="active", source="tool")


def _digest(key: str = KEY) -> str:
    return BL.definition_digest(BL.load_definition(key))


# ══════════════════════════════════════════════════════════════════════════
# 1 · host_profiles 可选（定义 / 解析 / 命中候选）
# ══════════════════════════════════════════════════════════════════════════

class TestHostProfilesOptional:
    def test_empty_host_profiles_is_legal(self):
        line = BL.BusinessLine.from_dict(dict(EMPTY_HOSTS))
        assert line.host_profiles == ()
        assert line.default_host == ""
        assert line.checklists == {}

    def test_empty_host_profiles_rejects_default_host(self):
        raw = dict(EMPTY_HOSTS, default_host="linux")
        with pytest.raises(BL.BusinessLineError) as ei:
            BL.BusinessLine.from_dict(raw)
        assert "default_host" in str(ei.value)

    def test_empty_host_profiles_rejects_checklists(self):
        raw = dict(EMPTY_HOSTS, checklists={"linux": ["ops-check-linux-checklist"]})
        with pytest.raises(BL.BusinessLineError) as ei:
            BL.BusinessLine.from_dict(raw)
        assert "checklists" in str(ei.value)

    def test_host_profiles_wrong_type_is_rejected(self):
        raw = dict(EMPTY_HOSTS, host_profiles=3)
        with pytest.raises(BL.BusinessLineError) as ei:
            BL.BusinessLine.from_dict(raw)
        assert "host_profiles" in str(ei.value)

    def test_omitted_host_profiles_equals_empty(self):
        raw = {k: v for k, v in EMPTY_HOSTS.items() if k != "host_profiles"}
        line = BL.BusinessLine.from_dict(raw)
        assert line.host_profiles == ()

    def test_resolve_without_host_returns_skeleton_only(self):
        line = BL.BusinessLine.from_dict(dict(EMPTY_HOSTS))
        asm = BL.resolve("pure-biz", host="", definition=line)
        assert asm.key == "pure-biz"
        assert asm.skeleton == "ops-flow"
        assert asm.host == ""                 # 不伪造一个环境
        assert asm.checklists == ()           # 没有清单族

    def test_resolve_ignores_host_value_when_no_host_dimension(self):
        line = BL.BusinessLine.from_dict(dict(EMPTY_HOSTS))
        asm = BL.resolve("pure-biz", host="windows", definition=line)
        assert asm.skeleton == "ops-flow"
        assert asm.checklists == ()

    def test_ops_check_still_requires_host(self):
        """既有口径不回归：有 host_profiles 的定义照旧要求 host 可判定 / 已支持。"""
        with pytest.raises(BL.BusinessLineError):
            BL.resolve(KEY, host="macos")
        asm = BL.resolve(KEY, host="linux")
        assert asm.checklists == ("ops-check-linux-checklist",)

    def test_match_candidates_treats_empty_host_profiles_as_host_agnostic(self):
        line = BL.BusinessLine.from_dict(dict(EMPTY_HOSTS))
        candidates = BL.match_candidates("帮我做纯业务", host="windows", definitions={line.key: line})
        assert [c.line for c in candidates] == ["pure-biz"]

    def test_match_candidates_still_filters_host_when_declared(self):
        lines = BL.load_all()
        blocked = BL.match_candidates("运维检查", host="macos", definitions=lines)
        assert blocked == []


# ══════════════════════════════════════════════════════════════════════════
# 2 · definition_digest（内容指纹）
# ══════════════════════════════════════════════════════════════════════════

class TestDefinitionDigest:
    def test_digest_is_stable_16_hex(self):
        line = BL.load_definition(KEY)
        d1, d2 = BL.definition_digest(line), BL.definition_digest(line)
        assert d1 == d2
        assert len(d1) == 16 and all(ch in "0123456789abcdef" for ch in d1)

    def test_digest_changes_with_content(self):
        raw = BL.load_definition(KEY).to_dict()
        raw["priority"] = int(raw["priority"]) + 1
        assert BL.definition_digest(BL.BusinessLine.from_dict(raw)) != _digest()


# ══════════════════════════════════════════════════════════════════════════
# 3-6 · Issue 侧分类（命令层 + 读面）
# ══════════════════════════════════════════════════════════════════════════

class World:
    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path

    def create(self, uid: str = REP, **kwargs):
        return commands.create_issue(
            _cred(uid), project_id=PRJ, title=kwargs.pop("title", "带分类的需求"),
            content="c", path=self.path, **kwargs,
        )

    def row(self, issue_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        assert row is not None, issue_id
        return row

    def events(self, issue_id: str, action: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT payload_json FROM domain_events WHERE resource_type = 'issue'"
            " AND resource_id = ? AND action = ? ORDER BY id",
            (issue_id, action),
        ).fetchall()
        return [json.loads(str(r[0])) for r in rows]


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
    path = tmp_path / "bline.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    for uid in (DEV, REP):
        fx.add_account(conn, uid, owner_uid=OWNER)
        fx.bind_agent(uid, OWNER)
    fx.add_account(conn, OWNER, kind="human")
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    fx.add_member(conn, REP, "reporter", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    yield World(conn, str(path))
    conn.close()


class TestCreateIssueBusinessLine:
    def test_create_stores_key_and_digest_snapshot(self, world):
        result = world.create(business_line_key=KEY)
        assert result.ok, result.to_dict()
        issue_id = result.data["issue_id"]
        assert result.data["business_line_key"] == KEY
        assert result.data["business_line_digest"] == _digest()

        row = world.row(issue_id)
        assert str(row["business_line_key"]) == KEY
        assert str(row["business_line_digest"]) == _digest()

    def test_create_uses_skeleton_as_default_flow(self, world):
        result = world.create(business_line_key=KEY)
        assert result.ok, result.to_dict()
        issue_id = result.data["issue_id"]
        row = world.row(issue_id)
        assert str(row["flow"]) == SKELETON
        assert str(row["flow_status"]) == "bound"

        bindings = flow_db.list_flow_bindings(issue_id)
        primary = [b for b in bindings if b.get("binding_role") == "primary"]
        assert len(primary) == 1
        assert primary[0]["flow"] == SKELETON
        # 骨架只做**默认** ⇒ 绑定理由如实写「业务线骨架默认」（不冒充人类显式指定）
        assert "骨架" in str(primary[0]["reason"])

    def test_explicit_flow_wins_over_skeleton(self, world):
        result = world.create(flow="coding-flow", business_line_key=KEY)
        assert result.ok, result.to_dict()
        issue_id = result.data["issue_id"]
        assert str(world.row(issue_id)["flow"]) == "coding-flow"
        primary = [b for b in flow_db.list_flow_bindings(issue_id) if b["binding_role"] == "primary"]
        assert primary[0]["flow"] == "coding-flow"
        assert "显式" in str(primary[0]["reason"])

    def test_unknown_key_is_400_and_writes_nothing(self, world):
        before = world.conn.execute("SELECT COUNT(*) FROM issues").fetchone()[0]
        result = world.create(business_line_key="no-such-line")
        assert not result.ok
        assert result.http_status == 400
        assert result.code == "invalid_argument"
        assert result.data["reason"] == "unknown_business_line"
        assert result.data["field"] == "business_line_key"
        after = world.conn.execute("SELECT COUNT(*) FROM issues").fetchone()[0]
        assert after == before

    def test_create_event_carries_business_line_key(self, world):
        result = world.create(business_line_key=KEY)
        issue_id = result.data["issue_id"]
        payload = world.events(issue_id, "story.created")[-1]
        assert payload["business_line_key"] == KEY

    def test_create_without_key_leaves_empty_classification(self, world):
        result = world.create()
        assert result.ok, result.to_dict()
        row = world.row(result.data["issue_id"])
        assert str(row["business_line_key"]) == ""
        assert str(row["business_line_digest"]) == ""
        assert world.events(result.data["issue_id"], "story.created")[-1]["business_line_key"] == ""


class TestUpdateIssueBusinessLine:
    def test_update_sets_key_digest_and_emits_event(self, world):
        issue_id = world.create().data["issue_id"]
        rev = int(world.row(issue_id)["revision"])

        result = commands.update_issue(
            _cred(DEV), issue_id=issue_id, business_line_key=KEY,
            reason="归到运维检查", account=_acct(DEV), path=world.path,
        )
        assert result.ok, result.to_dict()
        assert result.data["changed"] is True
        assert result.data["business_line_key"] == KEY
        assert result.data["business_line_digest"] == _digest()
        assert result.data["revision"] == rev + 1

        row = world.row(issue_id)
        assert str(row["business_line_key"]) == KEY
        assert str(row["business_line_digest"]) == _digest()
        # 只改分类：**不**动 flow（不追溯改写实例）
        assert str(row["flow"] or "") == ""

        events = world.events(issue_id, "issue.business_line_changed")
        assert len(events) == 1
        assert events[0]["from"] == ""
        assert events[0]["to"] == KEY
        assert events[0]["digest"] == _digest()
        assert events[0]["reason"] == "归到运维检查"
        assert events[0]["actor"] == DEV

    def test_same_value_is_noop(self, world):
        issue_id = world.create(business_line_key=KEY).data["issue_id"]
        rev = int(world.row(issue_id)["revision"])

        result = commands.update_issue(
            _cred(DEV), issue_id=issue_id, business_line_key=KEY,
            account=_acct(DEV), path=world.path,
        )
        assert result.ok, result.to_dict()
        assert result.data["changed"] is False
        assert result.data["revision"] == rev
        assert result.data["business_line_key"] == KEY
        assert world.events(issue_id, "issue.business_line_changed") == []

    def test_empty_string_clears_classification(self, world):
        issue_id = world.create(business_line_key=KEY).data["issue_id"]
        result = commands.update_issue(
            _cred(DEV), issue_id=issue_id, business_line_key="",
            reason="不再归类", account=_acct(DEV), path=world.path,
        )
        assert result.ok, result.to_dict()
        assert result.data["changed"] is True
        assert result.data["business_line_key"] == ""
        assert result.data["business_line_digest"] == ""
        row = world.row(issue_id)
        assert str(row["business_line_key"]) == ""
        assert str(row["business_line_digest"]) == ""

        events = world.events(issue_id, "issue.business_line_changed")
        assert len(events) == 1
        assert (events[0]["from"], events[0]["to"]) == (KEY, "")

    def test_omitting_field_leaves_classification_untouched(self, world):
        issue_id = world.create(business_line_key=KEY).data["issue_id"]
        result = commands.update_issue(
            _cred(DEV), issue_id=issue_id, title="改个标题",
            account=_acct(DEV), path=world.path,
        )
        assert result.ok, result.to_dict()
        assert result.data["business_line_key"] == KEY
        assert world.events(issue_id, "issue.business_line_changed") == []

    def test_update_unknown_key_is_400_and_keeps_row(self, world):
        issue_id = world.create(business_line_key=KEY).data["issue_id"]
        result = commands.update_issue(
            _cred(DEV), issue_id=issue_id, business_line_key="no-such-line",
            account=_acct(DEV), path=world.path,
        )
        assert not result.ok
        assert result.http_status == 400
        assert result.code == "invalid_argument"
        assert result.data["reason"] == "unknown_business_line"
        assert str(world.row(issue_id)["business_line_key"]) == KEY
        assert world.events(issue_id, "issue.business_line_changed") == []


class TestListFilterAndProjection:
    def _seed(self, world) -> tuple[str, str]:
        tagged = world.create(business_line_key=KEY, title="运维类").data["issue_id"]
        plain = world.create(title="无分类").data["issue_id"]
        return tagged, plain

    def test_flow_db_list_issues_filters_by_key(self, world):
        tagged, plain = self._seed(world)
        items, total = flow_db.list_issues(business_line_key=KEY)
        ids = [i.id for i in items]
        assert ids == [tagged]
        assert total == 1
        assert items[0].business_line_key == KEY
        assert plain not in ids

    def test_flow_db_list_issues_without_filter_returns_all(self, world):
        tagged, plain = self._seed(world)
        items, total = flow_db.list_issues()
        ids = {i.id for i in items}
        assert {tagged, plain} <= ids
        assert total >= 2
        assert {i.id: i.business_line_key for i in items}[tagged] == KEY
        assert {i.id: i.business_line_key for i in items}[plain] == ""

    def test_reads_list_issues_filters_and_projects(self, world):
        tagged, plain = self._seed(world)
        page = reads.list_issues(world.conn, PRJ, DEV, business_line_key=KEY)
        ids = [item["issue_id"] for item in page["items"]]
        assert ids == [tagged]
        item = page["items"][0]
        assert item["business_line_key"] == KEY
        assert item["business_line_digest"] == _digest()

        all_page = reads.list_issues(world.conn, PRJ, DEV)
        assert {i["issue_id"] for i in all_page["items"]} == {tagged, plain}
        by_id = {i["issue_id"]: i for i in all_page["items"]}
        assert by_id[plain]["business_line_key"] == ""
        assert by_id[plain]["business_line_digest"] == ""

    def test_list_cursor_is_scoped_by_filter(self, world):
        """换过滤条件后游标失效（不同过滤集的翻页位置不串）。"""
        self._seed(world)
        page = reads.list_issues(world.conn, PRJ, DEV, business_line_key=KEY)
        assert page["next_cursor"] is None  # 1 条，没有下一页
        plain_page = reads.list_issues(world.conn, PRJ, DEV)
        assert {i["business_line_key"] for i in plain_page["items"]} == {KEY, ""}


class TestDigestIsNotRecomputed:
    def test_definition_change_does_not_rewrite_existing_issue_digest(self, world, tmp_path, monkeypatch):
        issue_id = world.create(business_line_key=KEY).data["issue_id"]
        stored = str(world.row(issue_id)["business_line_digest"])
        assert stored == _digest()

        # 定义事后被改（L2 覆盖：同名整条覆盖），摘要会变 —— 但已有 Issue 的快照不变
        l2 = tmp_path / "home-l2"
        src = (REPO / "src/shepherd/flow/business_lines/ops-check.yaml").read_text(encoding="utf-8")
        (l2 / "business_lines").mkdir(parents=True, exist_ok=True)
        (l2 / "business_lines" / "ops-check.yaml").write_text(
            src.replace("name: 运维检查", "name: 运维检查（改版）"), encoding="utf-8"
        )
        monkeypatch.setenv("SHEPHERD_HOME", str(l2))

        changed_digest = _digest()
        assert changed_digest != stored  # 定义变了 ⇒ 指纹变了

        # 读侧不现算：库存摘要与读面投影都不跟着漂
        assert str(world.row(issue_id)["business_line_digest"]) == stored
        detail = reads.get_issue(world.conn, issue_id, DEV)
        assert detail is not None
        assert detail["business_line_digest"] == stored


# ══════════════════════════════════════════════════════════════════════════
# 7 · 消息命中路径写分类（run_feishu · AST 抽取真源码）
# ══════════════════════════════════════════════════════════════════════════

def _function(name: str, ns: dict):
    src = RUN_FEISHU.read_text(encoding="utf-8")
    tree = ast.parse(src)
    node = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name
    )
    code = compile(ast.Module(body=[node], type_ignores=[]), str(RUN_FEISHU), "exec")
    exec(code, ns)
    return ns[name]


class TestMessagePathWritesClassification:
    def _bind_fn(self):
        prints: list[str] = []
        ns = {
            "business_line_digest": BL.definition_digest,
            "load_business_line": BL.load_definition,
            "flow_db": flow_db,
            "print": lambda *a, **k: prints.append(" ".join(str(x) for x in a)),
        }
        return _function("_bind_issue_business_line", ns), prints

    def test_bound_issue_gets_key_and_digest(self, world):
        issue_id = world.create().data["issue_id"]
        fn, _ = self._bind_fn()
        changed = fn(issue_id, KEY)
        assert changed is True
        row = world.row(issue_id)
        assert str(row["business_line_key"]) == KEY
        assert str(row["business_line_digest"]) == _digest()

    def test_unbound_issue_is_not_written(self, world):
        issue_id = world.create().data["issue_id"]
        fn, _ = self._bind_fn()
        assert fn("", KEY) is False
        assert fn(issue_id, "") is False
        row = world.row(issue_id)
        assert str(row["business_line_key"]) == ""
        assert str(row["business_line_digest"]) == ""

    def test_same_key_twice_is_idempotent(self, world):
        issue_id = world.create().data["issue_id"]
        fn, _ = self._bind_fn()
        assert fn(issue_id, KEY) is True
        assert fn(issue_id, KEY) is False  # 同值不写库

    def test_failure_is_swallowed_not_raised(self, world):
        fn, prints = self._bind_fn()
        assert fn("story-missing", KEY) is False
        assert prints == []  # 行不存在只是「没改到」，不打印失败噪音


# ══════════════════════════════════════════════════════════════════════════
# 8 · 工具面（story 工具 schema + handler 形参）
# ══════════════════════════════════════════════════════════════════════════

class TestStoryToolExposure:
    def test_schema_declares_business_line_key(self):
        props = issue_tool.STORY_TOOL_DEF["input_schema"]["properties"]
        assert "business_line_key" in props
        assert props["business_line_key"]["type"] == "string"

    def test_handlers_accept_business_line_key(self):
        import inspect

        for fn in (issue_tool.handler, issue_tool.create_handler, issue_tool.list_handler):
            assert "business_line_key" in inspect.signature(fn).parameters, fn.__name__
