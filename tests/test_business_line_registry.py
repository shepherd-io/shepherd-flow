"""业务线**登记表获得真读方** —— 卡 C 验收单测（生效层/归属 · 装载时幂等登记 ·
生长单点 · 诊断查询 · 版本口径统一）。

设计依据 · Design: docs/design/business-line.md
  §三.2 存储与版本（四个存储面各归其位 · **两条版本口径互不声称对应** ·
        登记表**含生效层与归属** · 它的读方是**诊断与审计**）
  §八 待落地 第 3 步「登记表与生长归位」
  docs/ADR.md 2026-10-12（Decision 1 分层 / 4 生长不分层 / 5 人写与机器写不混写）

本文件断言卡 C 的六条逐条（与 `test_business_line_layers.py` 的分工：那边管**定义目录**
分层与覆盖，这边管**登记表**这一面）：

  C1 生效层 / 归属两列 + 旧库幂等自愈 + **两处 DDL 逐列一致**（021 建表 ∪ 022 补列）
  C2 装载时**幂等登记**（登记内容未变 ⇒ 不写库、不刷版本；失败不影响命中路径）
  C3 生长与分析产物**框架级单点**（不随执行者分片 —— 那正是 ADR 否决的漂移源）
  C4 表有**真读方**：一次答完「哪层 / 哪版 / 什么指纹」，且**有生产调用方**
  C5 三条版本口径措辞统一（**改措辞、不改行为**）
  C6 两个小口子（schema 失败不静默 · `upsert` 非单事务要写明）
"""

from __future__ import annotations

import ast
import os
import re
import sqlite3
from pathlib import Path

import pytest

from shepherd.flow import business_line as BL
from shepherd.flow import business_line_store as ST
from shepherd.flow import db as flow_db
from shepherd.flow.business_line_events import default_events_path
from shepherd.learning import business_line_analyzer as AN
from shepherd.learning.business_line_analyzer import default_trail_path

REPO = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPO / "src" / "shepherd" / "migrations"
DB_PY = REPO / "src" / "shepherd" / "flow" / "db.py"
STORE_PY = REPO / "src" / "shepherd" / "flow" / "business_line_store.py"
RUN_FEISHU = REPO / "src" / "shepherd" / "gateway" / "run_feishu.py"

#: 本表**定义**里的列（021 建表时的形态）—— 老库自愈用例据此造旧表。
_LEGACY_COLUMNS = ("key", "name", "definition_json", "version", "created_by", "created_at", "updated_at")


# ── 夹具 ─────────────────────────────────────────────────────────


@pytest.fixture
def flow_db_path(tmp_path, monkeypatch) -> str:
    """把 flow.db 指到临时库（**不碰生产库**），并把 ``SHEPHERD_HOME`` 摘到临时目录。

    后者是**为诊断用例的确定性**：缺省分层解析会带上真实的 L2 / L3 目录，那里若有副本
    就会打「跨层覆盖」留痕、污染「打印了什么」的断言。本夹具让缺省分层只看到 L1（内置）。
    """
    db_file = tmp_path / "data" / "flow.db"
    db_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(flow_db, "DB_PATH", str(db_file))
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "empty-home"))
    return str(db_file)


def _columns(db_path: str, table: str = "business_lines") -> dict[str, str]:
    """``列名 → 声明``（含默认值 —— 逐列一致的判据要连声明一起比）。"""
    conn = sqlite3.connect(db_path)
    try:
        return {row[1]: (row[2] or "").upper() for row in conn.execute(f'PRAGMA table_info("{table}")')}
    finally:
        conn.close()


def _write_definition(dirpath: Path, key: str, *, name: str, trigger: str) -> str:
    dirpath.mkdir(parents=True, exist_ok=True)
    (dirpath / f"{key}.yaml").write_text(
        f"key: {key}\nname: {name}\nskeleton: ops-flow\n"
        f"host_profiles: [linux]\ndefault_host: linux\n"
        f"checklists:\n  linux: [ops-check-linux-checklist]\n"
        f"triggers: [{trigger}]\npriority: 50\n",
        encoding="utf-8",
    )
    return str(dirpath)


def _layered_home(tmp_path: Path, monkeypatch, *, l2=(), l3=(), profile: str = "agent-x") -> Path:
    """搭一个分层 ``SHEPHERD_HOME``（L2 / L3 目录只在给了内容时才创建）。

    运行身份走环境（``SHEPHERD_PROFILE``）—— 与 ``flow/business_line`` 同一个出口
    （``security.roles.current_profile_id``），测试也照这条路走，不另开旁路。
    """
    home = tmp_path / "shepherd-home"
    for key, name, trigger in l2:
        _write_definition(home / "business_lines", key, name=name, trigger=trigger)
    for key, name, trigger in l3:
        _write_definition(home / "profiles" / profile / "business_lines", key, name=name, trigger=trigger)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_PROFILE", profile)
    return home


# ══ C1 · 生效层 / 归属两列（+ 旧库自愈 + 两处 DDL 逐列一致）══════════


class TestRegistryColumns:
    def test_fresh_flow_db_carries_layer_and_owner(self, flow_db_path):
        flow_db.ensure_schema()
        cols = _columns(flow_db_path)
        assert "effective_layer" in cols and "owner_profile" in cols
        assert set(_LEGACY_COLUMNS) <= set(cols)  # 原有列一个不少

    def test_old_db_gets_columns_added_idempotently(self, flow_db_path):
        """旧库自愈：**列不存在时补、存在时跳过**（跑两次不报错，老行原样保留）。"""
        conn = sqlite3.connect(flow_db_path)
        try:
            conn.execute(
                "CREATE TABLE business_lines ("
                "key TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', "
                "definition_json TEXT NOT NULL DEFAULT '{}', version INTEGER NOT NULL DEFAULT 1, "
                "created_by TEXT NOT NULL DEFAULT '', created_at TEXT, updated_at TEXT)"
            )
            conn.execute(
                "INSERT INTO business_lines (key, name, definition_json, version) "
                "VALUES ('legacy', '老行', '{\"key\":\"legacy\"}', 4)"
            )
            conn.commit()
        finally:
            conn.close()

        flow_db.ensure_schema(check_baseline=False)
        flow_db.ensure_schema(check_baseline=False)  # 幂等：再跑一次不得抛 duplicate column

        cols = _columns(flow_db_path)
        assert "effective_layer" in cols and "owner_profile" in cols
        row = ST.get("legacy")
        assert row is not None and row.version == 4          # 老行没被重建 / 没被刷版本
        assert row.effective_layer == "" and row.owner_profile == ""  # 不回填（不编造当时的事实）
        assert row.definition["key"] == "legacy"

    def test_two_ddl_sources_agree_column_by_column(self):
        """**两处 DDL 逐列一致**：db.py 的建表 = 021 的建表 ∪ 022 的补列（列名 + 声明）。

        「改一处要改两处」是本仓既有纪律（production flow.db 走 ``ensure_schema`` 自愈、
        freshness 走迁移文件）；漂移了这条用例当场红。
        """
        base = _create_table_columns((MIGRATIONS_DIR / "021_business_lines.sql").read_text(encoding="utf-8"))
        added_file = sorted(MIGRATIONS_DIR.glob("022_*.sql"))
        assert len(added_file) == 1, "022 迁移文件必须恰好一个"
        added = _add_column_declarations(added_file[0].read_text(encoding="utf-8"))
        assert added, "022 必须带 ADD COLUMN 语句"

        live = _create_table_columns(DB_PY.read_text(encoding="utf-8"))
        expected = {**base, **added}
        assert live == expected, (
            "db.py 的 business_lines 与迁移文件已漂移："
            f"仅 db.py 有={sorted(set(live) - set(expected))}；"
            f"仅迁移有={sorted(set(expected) - set(live))}；"
            f"声明不同={[k for k in set(live) & set(expected) if live[k] != expected[k]]}"
        )
        assert set(added) == {"effective_layer", "owner_profile"}

    def test_selfheal_add_column_declarations_match_the_migration(self):
        """自愈补列的**声明**（``_ensure_business_line_columns``）与 022 逐列一致。"""
        src = DB_PY.read_text(encoding="utf-8")
        block = re.search(
            r"def _ensure_business_line_columns\(.*?\n    for name, ddl in \((.*?)\):",
            src,
            re.S,
        )
        assert block, "没找到 _ensure_business_line_columns 的补列声明表"
        selfheal = {
            name: _normalize(decl)
            for name, decl in re.findall(r'\(\s*"([a-z_]+)"\s*,\s*"([^"]+)"\s*\)', block.group(1))
        }
        migrated = _add_column_declarations(
            sorted(MIGRATIONS_DIR.glob("022_*.sql"))[0].read_text(encoding="utf-8")
        )
        assert selfheal == migrated


# ══ C2 · 装载时幂等登记 ══════════════════════════════════════════


class TestLoadTimeRegistration:
    def test_register_all_records_layer_and_owner(self, tmp_path, monkeypatch, flow_db_path):
        """生效层 / 归属是**解析结果的直接产物**：专有层带执行者，共享 / 内置为空。"""
        _layered_home(
            tmp_path, monkeypatch,
            l2=[("team-line", "团队线", "团队巡检")],
            l3=[("mine-line", "专有线", "我的巡检")],
            profile="agent-x",
        )
        versions = ST.register_all(created_by=ST.CREATED_BY_LOAD)

        assert set(versions) >= {"team-line", "mine-line", "ops-check"}
        assert ST.get("team-line").effective_layer == BL.LAYER_SHARED
        assert ST.get("team-line").owner_profile == ""
        assert ST.get("mine-line").effective_layer == BL.LAYER_PROFILE
        assert ST.get("mine-line").owner_profile == "agent-x"
        assert ST.get("ops-check").effective_layer == BL.LAYER_BUILTIN
        assert ST.get("ops-check").owner_profile == ""
        assert ST.get("mine-line").created_by == ST.CREATED_BY_LOAD

    def test_register_all_repeat_does_not_write(self, tmp_path, monkeypatch, flow_db_path):
        """幂等是真的幂等：**内容未变 ⇒ 不写库、不刷版本、不动 updated_at**。"""
        _layered_home(tmp_path, monkeypatch, l2=[("team-line", "团队线", "团队巡检")])
        ST.register_all(created_by=ST.CREATED_BY_LOAD)
        before = {rec.key: rec for rec in ST.list_all()}

        assert ST.register_all(created_by=ST.CREATED_BY_LOAD) == {
            key: rec.version for key, rec in before.items()
        }
        after = {rec.key: rec for rec in ST.list_all()}
        assert after == before            # 整行逐字段相同（版本 / 时间戳都没动）

    def test_idempotence_covers_layer_and_owner(self, tmp_path, monkeypatch, flow_db_path):
        """登记内容是**四元组**（name / 快照 / 生效层 / 归属）—— 换了层也是真改动。"""
        _layered_home(tmp_path, monkeypatch)
        assert ST.upsert("k", "K", "{}", effective_layer=BL.LAYER_BUILTIN) == 1
        assert ST.upsert("k", "K", "{}", effective_layer=BL.LAYER_BUILTIN) == 1  # 全同 ⇒ 不动
        assert ST.upsert("k", "K", "{}", effective_layer=BL.LAYER_SHARED) == 2   # 层变 ⇒ +1
        assert ST.get("k").effective_layer == BL.LAYER_SHARED

    def test_register_reads_the_effective_layer_source(self, tmp_path, monkeypatch, flow_db_path):
        """登记表里的层 = 卡 A 解析出的层（同源；覆盖生效时记的是**生效层**）。"""
        _layered_home(tmp_path, monkeypatch, l2=[("ops-check", "团队覆盖", "团队巡检")])
        ST.register_all(created_by=ST.CREATED_BY_LOAD)
        src = BL.definition_sources()["ops-check"]
        rec = ST.get("ops-check")
        assert (rec.effective_layer, rec.name) == (src.layer, "团队覆盖")


class TestGatewayLoadHook:
    """网关装载边界（``run_feishu._business_lines`` 的缓存边界）—— 不 import 该模块。

    ``run_feishu.py`` 有重依赖（LLM / MemoryGate / WS Client），import 会超时 ⇒ 沿用
    本仓既有模式：**AST 提取函数本体**再执行（见 ``tests/test_run_feishu_ack.py``）。
    """

    @staticmethod
    def _extract(name: str, **namespace) -> dict:
        tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
        fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name), None)
        assert fn is not None, f"{name} 不在 run_feishu.py 顶层定义里"
        ns: dict = {"__name__": "shepherd.gateway.run_feishu", "__package__": "shepherd.gateway"}
        ns.update(namespace)
        exec(compile(ast.unparse(fn), str(RUN_FEISHU), "exec"), ns)  # noqa: S102 - 测试提取
        return ns

    def test_hook_registers_then_reports(self, monkeypatch, capsys):
        calls: list = []
        monkeypatch.setattr(ST, "register_all", lambda **kw: calls.append(("register", kw)) or {})
        monkeypatch.setattr(ST, "report", lambda *a, **kw: calls.append(("report", a, kw)) or ["诊断"])

        self._extract("_register_business_lines_on_load")["_register_business_lines_on_load"]()

        assert calls[0] == ("register", {"created_by": ST.CREATED_BY_LOAD})
        assert calls[1][0] == "report"          # 登记完顺手答一次（C4 的生产调用方之一）
        assert capsys.readouterr().out == ""    # 成功不喧哗

    def test_hook_failure_is_loud_but_harmless(self, monkeypatch, capsys):
        """登记失败**不影响命中路径**：响亮一行、绝不外抛（定义文件才是权威）。"""

        def boom(**kw):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(ST, "register_all", boom)
        self._extract("_register_business_lines_on_load")["_register_business_lines_on_load"]()
        out = capsys.readouterr().out
        assert "⚠️" in out and "命中路径照常" in out and "disk I/O error" in out

    def test_cached_load_registers_only_once(self, monkeypatch):
        """登记落在**缓存边界内** ⇒ 每个进程一次，不给消息热路径加写库。"""
        seen: list = []
        ns = self._extract(
            "_business_lines",
            load_business_lines=lambda: {"ops-check": object()},
            _business_line_definitions=None,
            _register_business_lines_on_load=lambda: seen.append(1),
        )
        assert ns["_business_lines"]() is ns["_business_line_definitions"]
        assert ns["_business_lines"]() is ns["_business_line_definitions"]
        assert seen == [1]

    def test_load_failure_disables_path_without_registering(self, monkeypatch, capsys):
        def boom():
            raise ValueError("bad yaml")

        seen: list = []
        ns = self._extract(
            "_business_lines",
            load_business_lines=boom,
            _business_line_definitions=None,
            _register_business_lines_on_load=lambda: seen.append(1),
        )
        assert ns["_business_lines"]() == {}
        assert seen == []                      # 定义都没加载起来 ⇒ 不登记
        assert "命中路径停用" in capsys.readouterr().out


# ══ C3 · 生长与分析产物：框架级单点 ═══════════════════════════════


class TestGrowthSinglePoint:
    def test_growth_artifacts_do_not_shard_by_actor(self, tmp_path, monkeypatch):
        """生长 / 分析产物落**框架级单点**：一次一份，**不随执行者变化**。

        这正是 ADR 2026-10-12 Decision 4 否决的漂移源（「多执行者各长各的增量」）——
        没有这条判据，「不分层」只是一句注释。
        """
        monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "home"))
        monkeypatch.delenv("SHEPHERD_BUSINESS_LINE_EVENTS", raising=False)
        monkeypatch.delenv("SHEPHERD_BUSINESS_LINE_TRAIL", raising=False)

        monkeypatch.setenv("SHEPHERD_PROFILE", "agent-x")
        first = (default_events_path(), default_trail_path())
        monkeypatch.setenv("SHEPHERD_PROFILE", "agent-y")
        assert (default_events_path(), default_trail_path()) == first

        data_dir = str(tmp_path / "home" / "data")
        home = str(tmp_path / "home")
        for path in first:
            assert os.path.dirname(path) == data_dir, path        # 落「数据目录」单点
            rel = os.path.relpath(path, home)
            assert not rel.startswith("profiles" + os.sep), rel   # 不得落执行者专有目录

    def test_store_holds_no_growth_artifact(self, tmp_path, monkeypatch, flow_db_path):
        """登记表只登记**定义出处**：它有生效层 / 归属，没有任何「生长」面（不越界）。"""
        _layered_home(tmp_path, monkeypatch)
        ST.register_all(created_by=ST.CREATED_BY_LOAD)
        cols = set(_columns(flow_db_path))
        assert not {c for c in cols if "alias" in c or "grow" in c or "candidate" in c}


# ══ C4 · 真读方：一次答完「哪层 / 哪版 / 什么指纹」═════════════════


class TestDiagnosis:
    def test_answers_layer_version_and_fingerprint(self, tmp_path, monkeypatch, flow_db_path):
        _layered_home(tmp_path, monkeypatch, l3=[("mine-line", "专有线", "我的巡检")])
        ST.register_all(created_by=ST.CREATED_BY_LOAD)

        diag = ST.diagnose("mine-line")[0]
        assert diag.defined and diag.registered
        assert diag.layer == BL.LAYER_PROFILE
        assert diag.owner_profile == "agent-x"
        assert diag.version == 1
        assert diag.rule_version == BL.definitions_fingerprint()  # = 事件 / 留痕里的 rule_version
        assert diag.stale is False
        line = diag.line()
        assert "生效层=L3-profile" in line and "版本=1" in line and "同刻度" in line

    def test_diagnosis_is_read_only(self, tmp_path, monkeypatch, flow_db_path):
        """诊断不是登记：不写库、不建行、不动定义。"""
        _layered_home(tmp_path, monkeypatch)

        diag = ST.diagnose("ops-check")[0]
        assert diag.defined and not diag.registered      # 有定义、还没登记 ⇒ 如实标出来
        assert "表里没有这一行" in diag.line()
        assert ST.list_all() == []                       # 一行都不许写

    def test_snapshot_drift_is_reported_not_hidden(self, tmp_path, monkeypatch, flow_db_path):
        """表只是**旁证**：定义改了没重登记 ⇒ 如实报「不同步」，不拿快照冒充现状。"""
        defs = tmp_path / "defs"
        _write_definition(defs, "line-a", name="原名", trigger="巡检")
        ST.register_all(dirs=[str(defs)], created_by=ST.CREATED_BY_LOAD)
        assert ST.diagnose("line-a", dirs=[str(defs)])[0].stale is False

        _write_definition(defs, "line-a", name="改过名", trigger="巡检")
        drifted = ST.diagnose("line-a", dirs=[str(defs)])[0]
        assert drifted.stale is True
        assert "不同步" in drifted.line()
        assert drifted.version == 1                      # 没重登记 ⇒ 登记序号不动

    def test_registered_but_definition_gone(self, tmp_path, monkeypatch, flow_db_path):
        defs = tmp_path / "defs"
        _write_definition(defs, "line-a", name="甲", trigger="巡检")
        ST.register_all(dirs=[str(defs)], created_by=ST.CREATED_BY_LOAD)

        diag = ST.diagnose("line-a", dirs=[])[0]          # 定义没了（空目录）
        assert not diag.defined and diag.registered
        assert "已无这条定义" in diag.line()

    def test_unknown_key_is_honest(self, flow_db_path):
        diag = ST.diagnose("no-such-line")[0]
        assert not diag.defined and not diag.registered
        assert diag.available                                # 当场告诉你能查哪些
        assert "未定义" in diag.line()

    def test_report_prints_and_returns_the_lines(self, flow_db_path, capsys):
        lines = ST.report()
        assert lines == [d.line() for d in ST.diagnose()]
        assert capsys.readouterr().out.strip().splitlines() == lines

    def test_cli_exit_codes(self, flow_db_path, capsys):
        assert ST.main([]) == 0                              # 全部 key（本库为空也算答完）
        assert ST.main(["ops-check"]) == 0                   # 内置样例定义
        assert ST.main(["no-such-line"]) == 1                # 查无此物 ⇒ 不许报成成功
        out = capsys.readouterr().out
        assert "ops-check" in out and "未定义" in out


class TestDiagnosisHasProductionCallers:
    """C4 的硬要求：**有生产调用方**，不是只给测试用。"""

    def test_writeback_prints_the_diagnosis(self, tmp_path, monkeypatch, flow_db_path, capsys):
        """人工回写之后当场答一次「现在生效的是哪层 / 哪版」（``apply_suggestion``）。"""
        defs = tmp_path / "defs"
        _write_definition(defs, "ops-check", name="运维检查", trigger="运维检查")
        before = BL.definitions_fingerprint(dirs=[str(defs)])
        suggestion = AN.Suggestion(
            kind=AN.SUG_ALIAS,
            line="ops-check",
            summary="补别名「日常维护」",
            rows=(1,),
            sample_count=3,
            counter_count=0,
            payload={"add_aliases": ["日常维护"]},
            rule_version=before,
        )

        result = AN.apply_suggestion(
            suggestion,
            confirmed_by="tester",
            dirs=[str(defs)],
            trail_path=str(tmp_path / "trail.jsonl"),
            register=True,
        )

        assert result.ok is True and result.rule_version_after != before
        out = capsys.readouterr().out
        assert "登记诊断" in out, out
        assert "生效层=#1" in out                              # 显式 dirs ⇒ 如实记位次
        assert f"版本={ST.get('ops-check').version}" in out
        assert ST.get("ops-check") is not None                 # 登记真的落了

    def test_gateway_load_is_a_production_caller(self):
        """网关装载路径确实调用登记 + 诊断（**源码级**判据：run_feishu 不能 import）。"""
        src = RUN_FEISHU.read_text(encoding="utf-8")
        assert "business_line_store.register_all" in src
        assert "business_line_store.report()" in src


# ══ C5 · 版本口径统一（改措辞、不改行为）══════════════════════════


class TestVersionWordingUnified:
    """三处不得再声称 ``rule_version`` 与表 ``version`` 对应（设计 §三.2 两条线）。

    这是**文档契约**用例：C5 的交付物就是措辞本身（行为不许改），所以判据只能落在
    「三处都带设计口径、且都不再写旧的对应关系」上 —— 否则改回去也没人拦。
    """

    PLACES = {
        "flow/db.py 的表注释": DB_PY,
        "migrations/021 头注释": MIGRATIONS_DIR / "021_business_lines.sql",
        "business_line_store 模块 docstring": STORE_PY,
    }

    def test_every_place_states_the_two_version_lines(self):
        for label, path in self.PLACES.items():
            text = path.read_text(encoding="utf-8")
            assert "rule_version" in text, label
            assert "互不声称对应" in text, f"{label} 没有写明两条版本口径互不声称对应"

    def test_semantics_are_two_independent_lines(self, tmp_path, monkeypatch, flow_db_path):
        """两条线**独立**：序号只随本 key 变，指纹随**任一** key 变（旧措辞把它说成一回事）。"""
        defs = tmp_path / "defs"
        _write_definition(defs, "line-a", name="甲", trigger="巡检")
        _write_definition(defs, "line-b", name="乙", trigger="保养")
        ST.register_all(dirs=[str(defs)], created_by=ST.CREATED_BY_LOAD)
        first = {d.key: d for d in ST.diagnose(dirs=[str(defs)])}

        _write_definition(defs, "line-a", name="甲改", trigger="巡检")
        ST.register_all(dirs=[str(defs)], created_by="tester")
        second = {d.key: d for d in ST.diagnose(dirs=[str(defs)])}

        assert second["line-a"].version == first["line-a"].version + 1   # 本 key ⇒ 序号 +1
        assert second["line-b"].version == first["line-b"].version       # 别的 key 不动
        assert second["line-a"].rule_version != first["line-a"].rule_version  # 指纹随任一 key 变
        # 指纹是**定义集**级的：两个 key 共享同一个指纹
        assert second["line-a"].rule_version == second["line-b"].rule_version

    def test_no_place_keeps_the_old_wording(self):
        """旧措辞（把两条线说成「与之对应」）已从三处全部摘除 —— 这是 C5 的交付物本身。"""
        for label, path in self.PLACES.items():
            text = path.read_text(encoding="utf-8")
            assert "与之对应" not in text, f"{label} 仍保留旧措辞"


# ══ C6 · 两个小口子 ══════════════════════════════════════════════


class TestSmallGaps:
    def test_schema_failure_is_not_swallowed(self, flow_db_path, monkeypatch):
        """注释说「调用方据此报错」⇒ 异常必须真的传到调用方（不许 warning 后继续）。"""

        def boom() -> None:
            raise sqlite3.OperationalError("unable to open database file")

        monkeypatch.setattr(flow_db, "ensure_schema", boom)
        with pytest.raises(sqlite3.OperationalError):
            ST.get("ops-check")
        with pytest.raises(sqlite3.OperationalError):
            ST.list_all()

    def test_upsert_docstring_states_it_is_not_atomic(self):
        """不许留一个**看起来原子、实际不原子**的写（SELECT → INSERT/UPDATE 两段）。"""
        doc = ST.upsert.__doc__ or ""
        assert "非单事务" in doc and "SELECT" in doc


# ── 静态解析小工具（两处 DDL 逐列一致的判据）────────────────────


def _normalize(decl: str) -> str:
    return " ".join(decl.split()).upper()


def _create_table_columns(sql: str) -> dict[str, str]:
    """从 ``CREATE TABLE IF NOT EXISTS business_lines ( … );`` 体里取 ``列名 → 声明``。"""
    match = re.search(
        r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+business_lines\s*\((.*?)\)\s*;",
        sql,
        re.I | re.S,
    )
    assert match, "没找到 business_lines 的 CREATE TABLE"
    out: dict[str, str] = {}
    for raw in match.group(1).splitlines():
        line = raw.split("--")[0].strip().rstrip(",")
        if not line:
            continue
        parts = line.split(None, 1)
        out[parts[0]] = _normalize(parts[1] if len(parts) > 1 else "")
    return out


def _add_column_declarations(sql: str) -> dict[str, str]:
    """从 ``ALTER TABLE business_lines ADD COLUMN <列> <声明>;`` 里取 ``列名 → 声明``。"""
    return {
        name: _normalize(decl)
        for name, decl in re.findall(
            r"ALTER\s+TABLE\s+business_lines\s+ADD\s+COLUMN\s+([a-z_][a-z0-9_]*)\s+(.+?);",
            sql,
            re.I | re.S,
        )
    }
