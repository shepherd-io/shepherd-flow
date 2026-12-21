"""C10 灰度验收 · Rollout flags + metrics + single-group canary.

设计依据 · Design: ``docs/design/kb-rollout-canary.md``

本文件钉住四件事（卡片「灰度：四 flag + 指标 + 单群 runbook」）：

  1. ⭐ **四个开关默认全关**，值只在 ``DEFAULT_CONFIG``（单一真源）；
     实例层可开，Profile 层可只对一只羊开（灰度维度）。
  2. ⭐ **关 = 回到接线前**：项目域不带进会话键；知识库检索 / 建库 / 整理
     三个受门禁入口零副作用（连库函数都不 import 调用）。
  3. ⭐ **指标口径**：同步耗时 p95、飞书 API 失败率、truncated 次数、
     inbox 积压、检索 p95 —— 全部来自**真实事件**，不靠人工登记。
  4. ⭐ **回滚演练**：开关全开 → 观测到生效 → 一次配置写入翻回 off →
     入口恢复「不检索 / 不整理 / 无项目域」，并记录实测耗时（< 5 分钟）。

边界：临时 ``SHEPHERD_HOME`` / 临时 ``flow.db`` / 临时 runtime.db / 临时指标目录；
不碰生产库、不访问网络、不建真实知识库外的任何目录。
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest
import yaml

from shepherd import rollout as R
from shepherd.config_consumers import is_dead, scan_consumers
from shepherd.config_loader import DEFAULT_CONFIG
from shepherd.config_schema import CONFIG_SCHEMA
from shepherd.flow import db as flow_db
from shepherd.gateway import group_context as GC
from shepherd.gateway import topic_sync as TS
from shepherd.gateway.feishu_thread import ThreadMessagePage
from shepherd.knowledge import curator as KC
from shepherd.knowledge import inbox as INBOX
from shepherd.knowledge import search as KS

PROFILE = "agent-under-test"
OTHER_PROFILE = "other-sheep"
CHAT_ID = "chat-group-1"
TOPIC_ID = "omt-topic-1"
PROJECT_ID = "prj-a"


# ── fixtures / helpers ──────────────────────────────────────────────


def _write_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")


@pytest.fixture()
def home(tmp_path):
    """临时 ``SHEPHERD_HOME``（配置根 + 指标目录 + 知识库根都在里面）."""
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture()
def metrics(tmp_path):
    return tmp_path / "metrics"


@pytest.fixture()
def project(tmp_path, monkeypatch, home):
    """临时 ``flow.db`` + 一个项目；``SHEPHERD_HOME`` 也钉到临时目录."""
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    path = str(tmp_path / "flow-rollout.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO projects (id, name, project_key) VALUES (?, ?, ?)",
            (PROJECT_ID, "项目A", "PA"),
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _set_flags(home: Path, **flags) -> None:
    """实例层写开关（``projects.enabled`` → ``{"projects": {"enabled": ...}}``）."""
    data: dict = {}
    for dotted, value in flags.items():
        node = data
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    _write_yaml(home / "shared.yaml", data)


def _set_profile_flag(home: Path, agent: str, dotted: str, value: bool) -> None:
    data: dict = {}
    node = data
    parts = dotted.split(".")
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value
    _write_yaml(home / "profiles" / agent / "profile.yaml", data)


def _kb(root: Path) -> Path:
    """最小知识库（检索 / 收件箱用；建库本身由 scaffold 覆盖）."""
    for name in ("decisions", "pitfalls", "issues", "inbox"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "PROJECT.md").write_text(
        "# 项目A\n\n## 最近沉淀\n", encoding="utf-8"
    )
    (root / "decisions" / "ports.md").write_text(
        "# 端口\n\ngateway 监听 8080。\n", encoding="utf-8"
    )
    return root


def _proposal(root: Path, what: str) -> str:
    result = INBOX.submit(
        type="pitfall",
        what=what,
        why="灰度验收用",
        root=root,
        evidence=["tests/test_kb_flags.py"],
        scope=["gateway"],
        confidence="high",
    )
    return result.proposal.path


# ── ① 默认全关 + 单一真源 ───────────────────────────────────────────


def test_four_flags_default_to_false():
    """四个开关默认 **false**（代码落地 ≠ 行为落地）."""
    assert DEFAULT_CONFIG["projects"]["enabled"] is False
    assert DEFAULT_CONFIG["knowledge"]["enabled"] is False
    assert DEFAULT_CONFIG["curator"]["enabled"] is False
    assert DEFAULT_CONFIG["gateway"]["topic_sync"]["enabled"] is False


def test_flags_are_declared_live_and_have_consumers():
    """schema 有登记（live）+ 有读取点（不是死键）—— 否则 ``profile get`` 会说反话."""
    scan = scan_consumers()
    for dotted in R.FLAGS:
        spec = CONFIG_SCHEMA[dotted]
        assert spec.type == "bool", dotted
        assert spec.reload == "live", dotted
        assert not is_dead(dotted, scan), f"{dotted} 被判为死键（无读取点）"


def test_flags_read_from_instance_layer(home):
    """实例层（shared.yaml）能开；空配置 ⇒ 全关（默认值来自 DEFAULT_CONFIG）."""
    assert all(value is False for value in R.flags_status(base_dir=str(home)).values())
    _set_flags(
        home,
        **{
            "projects.enabled": True,
            "knowledge.enabled": True,
            "curator.enabled": True,
            "gateway.topic_sync.enabled": True,
        },
    )
    assert all(value is True for value in R.flags_status(base_dir=str(home)).values())


def test_profile_layer_overrides_only_one_agent(home):
    """灰度：只给一只羊开，另一只不受影响（Profile 层覆盖）."""
    _set_profile_flag(home, PROFILE, "projects.enabled", True)
    assert R.projects_enabled(agent=PROFILE, base_dir=str(home)) is True
    assert R.projects_enabled(agent=OTHER_PROFILE, base_dir=str(home)) is False
    assert R.projects_enabled(base_dir=str(home)) is False  # 实例层仍关


def test_undeclared_flag_fails_closed_and_warns(home, caplog):
    """拼错的开关名 ⇒ **关** + 一条 warning（绝不静默当成「开」）."""
    with caplog.at_level("WARNING", logger="shepherd.rollout"):
        assert R.flag("no.such.flag.enabled", base_dir=str(home)) is False
    assert any("no.such.flag.enabled" in record.message for record in caplog.records)


# ── ② 关 = 回到接线前 ───────────────────────────────────────────────


def test_project_domain_is_empty_when_flag_off(home):
    """``projects.enabled`` 关 ⇒ 会话键里的项目域为空（回落 per-user）."""
    assert R.project_domain(PROJECT_ID, agent=PROFILE, base_dir=str(home)) == ""
    _set_flags(home, **{"projects.enabled": True})
    assert (
        R.project_domain(PROJECT_ID, agent=PROFILE, base_dir=str(home)) == PROJECT_ID
    )
    # 空 id 不论开关都为空（未绑定不是故障）
    assert R.project_domain("", agent=PROFILE, base_dir=str(home)) == ""


def test_search_gate_off_does_not_touch_the_searcher(home, tmp_path, monkeypatch):
    """``knowledge.enabled`` 关 ⇒ 不调用检索器（连 import 都不发生）."""

    def _boom(*args, **kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("检索器被调用了：关着就不该检索")

    monkeypatch.setattr(KS, "search_project", _boom)
    result = R.search_knowledge(
        "gateway", root=_kb(tmp_path / "kb"), base_dir=str(home)
    )
    assert result["enabled"] is False
    assert result["hits"] == [] and result["count"] == 0


def test_curate_gate_off_writes_nothing(home, tmp_path, monkeypatch):
    """``curator.enabled`` 关 ⇒ 一轮都不跑（收件箱只进不出）."""
    kb = _kb(tmp_path / "kb")
    _proposal(kb, "关着的时候也要能提交（只进不出）")
    before = INBOX.pending_count(root=kb)

    def _boom(*args, **kwargs):  # pragma: no cover
        raise AssertionError("整理器被调用了：关着就不该整理")

    monkeypatch.setattr(KC, "run", _boom)
    result = R.curate_knowledge(root=kb, base_dir=str(home))
    assert result["enabled"] is False
    assert INBOX.pending_count(root=kb) == before


def test_scaffold_gate_off_creates_no_directory(home, project, tmp_path, monkeypatch):
    """``knowledge.enabled`` 关 ⇒ 一个目录都不建（零副作用）."""

    def _boom(*args, **kwargs):  # pragma: no cover
        raise AssertionError("建库函数被调用了：关着就不该建")

    monkeypatch.setattr("shepherd.knowledge.scaffold.scaffold_project_kb", _boom)
    result = R.scaffold_knowledge(
        PROJECT_ID, confirmed=True, home=str(home), base_dir=str(home)
    )
    assert result["enabled"] is False
    assert not (home / "projects" / PROJECT_ID / "knowledge").exists()


def test_search_gate_on_returns_hits(home, tmp_path):
    """``knowledge.enabled`` 开 ⇒ 检索照常，命中带 path/line."""
    _set_flags(home, **{"knowledge.enabled": True})
    result = R.search_knowledge(
        "8080", root=_kb(tmp_path / "kb"), base_dir=str(home), metrics_dir=str(tmp_path / "m")
    )
    assert result["enabled"] is True
    assert result["count"] >= 1
    assert result["hits"][0]["path"] == "decisions/ports.md"
    assert isinstance(result["hits"][0]["line"], int)


def test_curate_gate_on_merges_and_empties_inbox(home, tmp_path):
    """``curator.enabled`` 开 ⇒ 一轮整理把 proposed 合并进正式区."""
    _set_flags(home, **{"knowledge.enabled": True, "curator.enabled": True})
    kb = _kb(tmp_path / "kb")
    _proposal(kb, "网关端口是 8080")
    assert INBOX.pending_count(root=kb) == 1

    result = R.curate_knowledge(
        root=kb, base_dir=str(home), metrics_dir=str(tmp_path / "m")
    )
    assert result["enabled"] is True
    assert result["merged"] == 1 and result["failed"] == 0
    assert INBOX.pending_count(root=kb) == 0
    assert list((kb / "pitfalls").glob("*.md"))


def test_scaffold_gate_on_creates_kb(home, project):
    """``knowledge.enabled`` 开 ⇒ 建成独立仓库（幂等由 C7 测试覆盖，这里只验门禁放行）."""
    _set_flags(home, **{"knowledge.enabled": True})
    result = R.scaffold_knowledge(
        PROJECT_ID, confirmed=True, home=str(home), base_dir=str(home)
    )
    assert result["enabled"] is True
    assert (home / "projects" / PROJECT_ID / "knowledge" / "PROJECT.md").is_file()
    assert (home / "projects" / PROJECT_ID / "knowledge" / ".git").is_dir()


# ── ②bis 对齐断言：工具与 rollout 入口同一个「关」口径 ───────────────


def test_knowledge_tool_and_rollout_share_the_off_reason(home, monkeypatch):
    """``knowledge`` 工具与 ``rollout`` 受门禁入口＝同一个开关、同一个 ``reason``.

    两处口径分叉（例如工具说 ``knowledge_disabled``、rollout 说 ``disabled``）
    会让调用方 / 运维看到两种「关」，也没法用一条判据同时验两边。
    """
    import asyncio

    from shepherd.knowledge import tool as KT

    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_PROFILE", PROFILE)

    rolled = R.scaffold_knowledge(PROJECT_ID, confirmed=False, base_dir=str(home))
    tool_result = json.loads(asyncio.run(KT._handler(action="view", project=PROJECT_ID)))

    assert rolled == {"enabled": False, "reason": "knowledge_disabled"}
    assert tool_result["enabled"] is False
    assert tool_result["reason"] == rolled["reason"]
    assert tool_result["error"] == KT.ERROR_KB_DISABLED == rolled["reason"]


def test_curator_enabled_on_alone_is_a_noop_without_an_agent(home, project, tmp_path):
    """``curator.enabled=true`` 单开是 no-op：没有整理者 ⇒ ``skipped_reason=no_curator``.

    诚实口径（0.4.1）：``curator.enabled`` 只门禁按需 CLI 入口，框架没有自动调度；
    ``curator.agent`` 默认 ``null``（项目也没指派 curator 角色）⇒ 开关放行也跑不出任何整理。
    """
    _set_flags(home, **{"knowledge.enabled": True, "curator.enabled": True})
    kb = _kb(tmp_path / "kb")
    _proposal(kb, "单开开关不会整理")
    before = INBOX.pending_count(root=kb)

    result = R.curate_knowledge(
        root=kb,
        project_id=PROJECT_ID,
        base_dir=str(home),
        metrics_dir=str(tmp_path / "m"),
    )

    assert result["enabled"] is True, "开关开着 ⇒ 门禁放行（不是 curator_disabled）"
    assert result["skipped_reason"] == "no_curator"
    assert result["merged"] == 0 and result["failed"] == 0
    assert INBOX.pending_count(root=kb) == before
    assert not list((kb / "pitfalls").glob("*.md"))


# ── ③ 指标口径 ──────────────────────────────────────────────────────


def test_snapshot_computes_failure_rate_p95_and_truncated(metrics):
    """同步耗时 p95 / 飞书 API 失败率 / truncated 次数 —— 全部来自真实事件."""
    R.record_sync(ok=True, elapsed_ms=100.0, metrics_dir=str(metrics))
    R.record_sync(ok=True, elapsed_ms=200.0, truncated=True, metrics_dir=str(metrics))
    R.record_sync(
        ok=False, error_kind="permission", elapsed_ms=300.0, metrics_dir=str(metrics)
    )
    R.record_sync(
        ok=False, error_kind="permission", elapsed_ms=400.0, metrics_dir=str(metrics)
    )
    data = R.snapshot(days=1, metrics_dir=str(metrics), runtime_db=str(metrics / "none.db"))

    sync = data["topic_sync"]
    assert sync["runs"] == 4
    assert sync["failures"] == 2
    assert sync["failure_rate"] == 0.5
    assert sync["failures_by_kind"] == {"permission": 2}
    assert sync["truncated_runs"] == 1
    assert sync["elapsed_ms"]["p95"] == pytest.approx(400.0)
    assert sync["elapsed_ms"]["max"] == pytest.approx(400.0)
    # 库不在 ⇒ 读不到就不猜 0（None 表示「无可报告」）
    assert sync["topics_truncated"] is None


def test_snapshot_counts_topics_truncated_from_runtime_db(metrics, tmp_path):
    """``topic_sync_state.truncated`` 是 durable 读数（重启后仍可观测）."""
    runtime = tmp_path / "runtime.db"
    conn = sqlite3.connect(runtime)
    try:
        conn.execute(
            "CREATE TABLE topic_sync_state (topic_id TEXT PRIMARY KEY, truncated INTEGER)"
        )
        conn.executemany(
            "INSERT INTO topic_sync_state (topic_id, truncated) VALUES (?, ?)",
            [("omt-a", 1), ("omt-b", 0)],
        )
        conn.commit()
    finally:
        conn.close()
    data = R.snapshot(days=1, metrics_dir=str(metrics), runtime_db=str(runtime))
    assert data["topic_sync"]["topics_truncated"] == 1


def test_snapshot_search_p95_and_inbox_backlog(metrics, home, project):
    """检索 p95 与 inbox 积压（后者 durable，读 ``inbox/`` 而不是内存计数）."""
    _set_flags(home, **{"knowledge.enabled": True})
    kb = _kb(home / "projects" / PROJECT_ID / "knowledge")
    from shepherd.flow import project_store

    project_store.set_kb(PROJECT_ID, repo_path=str(kb))
    _proposal(kb, "第一条积压")
    _proposal(kb, "第二条积压（不同内容）")

    R.record_search(ok=True, hits=1, elapsed_ms=10.0, metrics_dir=str(metrics))
    R.record_search(ok=True, hits=0, elapsed_ms=30.0, metrics_dir=str(metrics))

    data = R.snapshot(
        days=1,
        project_ids=[PROJECT_ID],
        base_dir=str(home),
        metrics_dir=str(metrics),
        runtime_db=str(metrics / "none.db"),
    )
    assert data["search"]["queries"] == 2
    assert data["search"]["p95_ms"] == pytest.approx(30.0)
    assert data["search"]["empty_rate"] == 0.5
    assert data["inbox"]["projects"][PROJECT_ID] == 2
    assert data["inbox"]["total"] == 2


def test_topic_sync_disabled_by_permission_metric(home):
    """「没开」与「同步失败」分开：关着的时候 ``disabled_by_permission=1``."""
    off = R.snapshot(days=1, base_dir=str(home), metrics_dir=str(home / "m"))
    assert off["topic_sync"]["enabled"] is False
    assert off["topic_sync"]["disabled_by_permission"] == 1

    _set_flags(home, **{"gateway.topic_sync.enabled": True})
    on = R.snapshot(days=1, base_dir=str(home), metrics_dir=str(home / "m"))
    assert on["topic_sync"]["enabled"] is True
    assert on["topic_sync"]["disabled_by_permission"] == 0


def test_sync_for_lane_records_real_timing(home, tmp_path, monkeypatch):
    """``group_context.sync_for_lane`` 每轮同步落一条事件（耗时 / 成败 / truncated）."""
    monkeypatch.setenv("SHEPHERD_ROLLOUT_METRICS_DIR", str(tmp_path / "m"))
    monkeypatch.setattr(TS, "enabled", lambda agent="": True)
    runtime = tmp_path / "runtime.db"
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    from shepherd.gateway.core import SessionManager

    manager = SessionManager(db_path=str(runtime), ttl=3600)
    manager.ensure_schema()
    session_id = manager.get_or_create(
        user_id="u1",
        chat_id=CHAT_ID,
        chat_type="group",
        profile_id=PROFILE,
        topic_id=TOPIC_ID,
        project_id=PROJECT_ID,
    )

    class FakeManager:
        def resolve_project(self, chat_id):
            return PROJECT_ID

        def find_shared_session(self, **kwargs):
            return session_id

    class FakeClient:
        async def list_thread_messages(
            self, thread_id, page_size=50, sort="ByCreateTimeDesc", page_token=None
        ):
            return ThreadMessagePage(
                messages=[
                    {
                        "message_id": "om_1",
                        "create_time": 1_700_000_000,
                        "text": "前情",
                        "sender": {"id": "ou_a", "sender_type": "user", "name": "张三"},
                        "deleted": False,
                    }
                ],
                has_more=False,
                next_page_token="",
            )

    GC.reset()
    try:
        notice = GC.sync_for_lane(
            TOPIC_ID,
            chat_id=CHAT_ID,
            profile_id=PROFILE,
            session_manager=FakeManager(),
            client=FakeClient(),
            db_path=str(runtime),
        )
    finally:
        GC.reset()
    assert notice == ""  # 完整同步不标注

    events = R.load_events(days=1, metrics_dir=str(tmp_path / "m"))
    syncs = [item for item in events if item["kind"] == "topic_sync"]
    assert len(syncs) == 1
    assert syncs[0]["ok"] is True
    assert syncs[0]["truncated"] is False
    assert syncs[0]["elapsed_ms"] >= 0.0
    assert syncs[0]["agent"] == PROFILE


def test_render_text_has_no_pipe_characters(metrics):
    """文本读数不画表格（聊天窗会把管道符表格退化成一行）."""
    text = R.render_text(R.snapshot(days=1, metrics_dir=str(metrics)))
    assert "|" not in text


# ── ④ 回滚演练（实测耗时）──────────────────────────────────────────


def test_rollback_drill_under_five_minutes(home, tmp_path, project):
    """开 → 用 → 关：一次配置写入翻回 off，入口立刻恢复「不检索 / 无项目域」.

    实测耗时写进断言失败信息（演练记录见设计文档 §回滚演练）。
    """
    started = time.monotonic()
    kb = _kb(tmp_path / "kb")

    # 1) 打开三项（topic_sync 按 C0 结论保持关：权限未获批不灰度）
    _set_flags(
        home,
        **{
            "projects.enabled": True,
            "knowledge.enabled": True,
            "curator.enabled": True,
        },
    )
    assert R.search_knowledge("8080", root=kb, base_dir=str(home), metrics_dir=str(tmp_path / "m"))["count"] >= 1
    assert R.project_domain(PROJECT_ID, agent=PROFILE, base_dir=str(home)) == PROJECT_ID

    # 2) 回滚 = 一次 shared.yaml 写入（不需要改代码、不需要迁移）
    _set_flags(
        home,
        **{
            "projects.enabled": False,
            "knowledge.enabled": False,
            "curator.enabled": False,
        },
    )

    # 3) 行为立刻回到接线前
    off_search = R.search_knowledge("8080", root=kb, base_dir=str(home))
    assert off_search["enabled"] is False and off_search["hits"] == []
    assert R.project_domain(PROJECT_ID, agent=PROFILE, base_dir=str(home)) == ""
    off_curate = R.curate_knowledge(root=kb, base_dir=str(home))
    assert off_curate["enabled"] is False

    elapsed = time.monotonic() - started
    assert elapsed < 300, f"回滚演练超过 5 分钟预算（实测 {elapsed:.1f}s）"


# ── CLI 冒烟（运维读数 + 退出码）───────────────────────────────────


def test_cli_status_and_disabled_exit_code(home, tmp_path, capsys):
    """``status`` 出 JSON；受门禁动作在关着时退出码 3（可脚本判读）."""
    assert R.main(["status", "--base-dir", str(home), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[R.KNOWLEDGE_ENABLED] is False

    code = R.main(
        [
            "search",
            "--base-dir",
            str(home),
            "--root",
            str(_kb(tmp_path / "kb")),
            "--query",
            "8080",
        ]
    )
    assert code == R.EXIT_DISABLED
