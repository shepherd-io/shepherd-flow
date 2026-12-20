"""业务线命中采集（事件日志）+ 漏命中反问 —— 批次 2 验收单测。

设计依据 · Design: docs/design/business-line.md
  §6.2 采集（append-only JSONL · 字段与回执同源 · 全量语料）
  §6.7 埋点纪律（**字段非哑**：每个字段都能改变某一次决策）
  §5.6 漏命中：由模型反问（弱信号 + 裸容器），不静默丢弃、不静默记录
  §七 命名一致性（旧名清零 / 旧数据读取兼容）

断言 · Assertions:
  · 事件一行一条、只追加；字段键集**恒等于** ``BusinessLineHit.to_dict()``（不另造同义字段）
  · 语料全量：``msg`` 原文不截断、不设时间窗口（保留策略是配置项，默认全量）
  · 四种 decision（auto / asked / selected / none）都被真实产生；candidates / chosen /
    rejected / outcome / span / confidence 都有真实取值（非哑）
  · 漏命中 + 弱信号 ⇒ 反问块（user 前缀）+ 裸容器 + ``decision = asked``；无弱信号 ⇒ 只记 none
  · 反问答复当轮消费 ⇒ 落选（rejected/adopted_over）与漏命中（missed）埋点各就各位
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from shepherd.flow import business_line as BL
from shepherd.flow.business_line_events import (
    BusinessLineEventLog,
    Retention,
    default_events_path,
    hit_keys,
    record_hit,
)
from shepherd.gateway.business_line_injector import plan_injection

REPO = Path(__file__).resolve().parents[1]
RUN_FEISHU = REPO / "src/shepherd/gateway/run_feishu.py"
_SRC = RUN_FEISHU.read_text(encoding="utf-8")
_TREE = ast.parse(_SRC)


# ── 定义样例（自定义定义集：不依赖仓库内的 ops-check 内容）──────────────

def _write_defs(tmp_path, rows, *, default_host: str = "linux") -> dict:
    """把 ``[(key, name, triggers, tracking)]`` 落成 YAML 定义集并加载。"""
    d = tmp_path / "defs"
    d.mkdir(parents=True, exist_ok=True)
    for key, name, triggers, tracking in rows:
        trig = "[" + ", ".join(json.dumps(t, ensure_ascii=False) for t in triggers) + "]"
        dh = f"default_host: {default_host}\n" if default_host else ""
        (d / f"{key}.yaml").write_text(
            f"key: {key}\nname: {name}\nskeleton: ops-flow\n"
            f"host_profiles: [linux]\n{dh}"
            f"checklists:\n  linux:\n    - ops-check-linux-checklist\n"
            f"tracking: {tracking}\ntriggers: {trig}\npriority: 50\n",
            encoding="utf-8",
        )
    return BL.load_all(dirs=[str(d)])


@pytest.fixture
def single_defs(tmp_path) -> dict:
    return _write_defs(tmp_path, [("ops-check", "运维检查", ["运维检查"], "full")])


@pytest.fixture
def multi_defs(tmp_path) -> dict:
    return _write_defs(
        tmp_path,
        [
            ("line-a", "甲线", ["巡检", "甲检查"], "full"),
            ("line-b", "乙线", ["巡检", "乙检查"], "full"),
        ],
    )


# ── B1 · 事件日志（append-only JSONL）─────────────────────────────

class TestEventLog:
    def test_record_one_line_per_message(self, tmp_path):
        log = BusinessLineEventLog(path=str(tmp_path / "events.jsonl"))
        assert log.record(BL.build_hit("帮我做一次运维检查", "linux", profile="p", chat_id="c", ts="T")) is True

        rows = log.read_all()
        assert len(rows) == 1
        assert rows[0]["msg"] == "帮我做一次运维检查"
        assert rows[0]["decision"] == "auto"
        assert (tmp_path / "events.jsonl").read_text(encoding="utf-8").count("\n") == 1

    def test_append_only_keeps_order(self, tmp_path):
        log = BusinessLineEventLog(path=str(tmp_path / "events.jsonl"))
        for i in range(3):
            log.record(BL.build_hit(f"消息{i}", "linux", ts=f"t{i}"))

        rows = log.read_all()
        assert [r["msg"] for r in rows] == ["消息0", "消息1", "消息2"]

    def test_keyset_is_exactly_the_hit_dict_keys(self, tmp_path):
        """字段键集与回执**同源**：不新增同义字段、不漏字段（避免「命中 A、采集到 B」）。"""
        log = BusinessLineEventLog(path=str(tmp_path / "events.jsonl"))
        hit = BL.build_hit("运维检查", "linux", profile="p", chat_id="c", ts="T")
        log.record(hit)

        assert tuple(log.read_all()[0].keys()) == hit_keys()
        assert tuple(hit.to_dict().keys()) == hit_keys()

    def test_corpus_is_full_text_and_never_truncated(self, tmp_path):
        """全量语料：原文（含换行 / 长文）逐字保留，不截断、不设时间窗口。"""
        log = BusinessLineEventLog(path=str(tmp_path / "events.jsonl"))
        text = "第一行\n第二行\n" + "长" * 5000
        log.record(BL.build_hit(text, "linux"))

        assert log.read_all()[0]["msg"] == text

    def test_default_retention_is_full(self, tmp_path):
        """默认**全量**：保留策略是配置项，未配置就什么都不裁。"""
        log = BusinessLineEventLog(path=str(tmp_path / "events.jsonl"))
        assert log.retention.enabled is False
        for i in range(200):
            log.record(BL.build_hit(f"消息{i}", "linux"))
        assert len(log.read_all()) == 200

    def test_retention_when_configured_keeps_newest(self, tmp_path):
        """配置了体积上限才裁剪：保留最新行（默认不发生 ⇒ 全量语义不变）。"""
        log = BusinessLineEventLog(
            path=str(tmp_path / "events.jsonl"), retention=Retention(max_bytes=200)
        )
        for i in range(50):
            log.record(BL.build_hit(f"消息-{i:03d}", "linux"))

        rows = log.read_all()
        assert 0 < len(rows) < 50
        assert rows[-1]["msg"] == "消息-049"          # 最新那条一定在
        assert (tmp_path / "events.jsonl").stat().st_size <= 200 + 96

    def test_corrupt_line_skipped_others_kept(self, tmp_path):
        p = tmp_path / "events.jsonl"
        log = BusinessLineEventLog(path=str(p))
        log.record(BL.build_hit("好行1", "linux"))
        with open(p, "a", encoding="utf-8") as f:
            f.write("{半截 json\n")
        log.record(BL.build_hit("好行2", "linux"))

        assert [r["msg"] for r in log.read_all()] == ["好行1", "好行2"]

    def test_write_failure_is_silent(self, tmp_path):
        """写失败（父路径是文件）→ 返回 False，不抛异常（统计绝不阻塞主流程）。"""
        blocker = tmp_path / "blocker"
        blocker.write_text("i am a file", encoding="utf-8")
        log = BusinessLineEventLog(path=str(blocker / "sub" / "events.jsonl"))
        assert log.record(BL.build_hit("x", "linux")) is False

    def test_default_path_env_override(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SHEPHERD_BUSINESS_LINE_EVENTS", str(tmp_path / "custom.jsonl"))
        assert default_events_path() == str(tmp_path / "custom.jsonl")
        monkeypatch.delenv("SHEPHERD_BUSINESS_LINE_EVENTS")
        assert default_events_path().endswith("business_line_events.jsonl")

    def test_module_level_record_hit_uses_given_log(self, tmp_path):
        log = BusinessLineEventLog(path=str(tmp_path / "events.jsonl"))
        assert record_hit(BL.build_hit("运维检查", "linux"), log=log) is True
        assert len(log.read_all()) == 1

    def test_missing_file_reads_empty(self, tmp_path):
        assert BusinessLineEventLog(path=str(tmp_path / "nope.jsonl")).read_all() == []


# ── B1/B4 · 字段非哑：事件里的每个字段都有真实取值 ────────────────────

class TestFieldsAreNotDumb:
    """设计 §6.7：答不上「它改变了哪一次决策」的字段就是哑数据 ⇒ 这里逐字段证明非哑。"""

    def test_single_hit_event_fields(self):
        hit = BL.build_hit(
            "帮我做一次运维检查", "linux", profile="probe", chat_id="oc_1", ts="2026-10-11T20:00:00+0800"
        )
        row = hit.to_dict()
        assert row["ts"] and row["profile"] == "probe" and row["chat_id"] == "oc_1"
        assert row["msg"] == "帮我做一次运维检查"     # 原文（别名挖掘的唯一依据）
        assert row["host"] == "linux"                  # 环境画像（消歧维度）
        assert row["decision"] == "auto"
        assert row["chosen"] == "ops-check"            # 归属
        assert row["outcome"] in BL.OUTCOMES
        assert len(row["rule_version"]) == 16          # 定义集指纹（验证期比对）

        cand = row["candidates"][0]
        assert cand["line"] == "ops-check"
        assert cand["matched_by"] == "运维检查"        # 依据哪个词
        assert cand["span"] == [5, 9]                  # 原文坐标（可定位、可回放）
        assert cand["confidence"] in (BL.CONFIDENCE_HIGH, BL.CONFIDENCE_LOW)

    def test_span_is_original_text_coordinates(self):
        text = "帮我做一次运维检查"
        cand = BL.build_hit(text, "linux").candidates[0]
        start, end = cand["span"]
        assert text[start:end] == cand["matched_by"]

    def test_decision_values_all_reachable(self, multi_defs):
        """四种 decision 都能被真实产生（域值不是摆设）。"""
        seen = set()
        seen.add(BL.build_hit("帮我做一次运维检查", "linux").decision)          # auto
        seen.add(BL.build_hit("做一次巡检", "linux", definitions=multi_defs).decision)  # asked
        seen.add(BL.build_hit("今天天气不错", "linux").decision)                  # none
        assert seen == {"auto", "asked", "none"}
        assert BL.DECISIONS == frozenset({"auto", "asked", "selected", "none"})

    def test_candidates_include_losers(self, multi_defs):
        """候选集**含落选**（只记赢家就无从调消歧）。"""
        hit = BL.build_hit("做一次巡检", "linux", definitions=multi_defs)
        assert {c["line"] for c in hit.candidates} == {"line-a", "line-b"}
        assert hit.chosen == ""            # 多命中不出装配单 ⇒ 未定
        assert hit.rejected == []          # 落选要等用户选定当轮才成立（selected 事件）


# ── AST 提取（run_feishu 不能 import）· 命中路径真源码 ──────────────────

def _assignment(name: str):
    for node in _TREE.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == name:
                    try:
                        return ast.literal_eval(node.value)
                    except (ValueError, SyntaxError):
                        ns: dict = {"re": __import__("re")}
                        exec(compile(ast.Module(body=[node], type_ignores=[]), f"<rf:{name}>", "exec"), ns)
                        return ns[name]
    raise NameError(name)


def _function(name: str, extra_ns: dict | None = None):
    node = next(n for n in _TREE.body if isinstance(n, ast.FunctionDef) and n.name == name)
    ns = {"print": lambda *a, **k: None, **(extra_ns or {})}
    exec(compile(ast.Module(body=[node], type_ignores=[]), f"<rf:{name}>", "exec"), ns)
    return ns[name]


class _Sink:
    """埋点捕获（替代真实 .usage.json）：记录调用不改盘。"""

    def __init__(self) -> None:
        self.adoptions: list[tuple[str, list[str], str]] = []
        self.missed: list[list[str]] = []

    def record_adoption(self, name, *, rejected=None, kind="flow"):
        self.adoptions.append((name, list(rejected or []), kind))

    def record_missed(self, names, *, kind="flow"):
        self.missed.append(list(names))


@pytest.fixture
def bl_path(tmp_path):
    """``_business_line_path`` 的真源码 + 受控外部件（事件/埋点/建容器捕获）。"""
    events: list[dict] = []
    usage = _Sink()
    created: list[str] = []
    prints: list[str] = []
    bindings: list[tuple[str, str]] = []
    definitions: dict = {}
    host = {"value": "linux"}

    # 组件层级：先建子函数（真源码），再喂给 _business_line_path 的命名空间
    regexes = {
        "_CREATE_SEMANTIC_RE": _assignment("_CREATE_SEMANTIC_RE"),
        "_EXPLICIT_FLOW_REQUEST_RE": _assignment("_EXPLICIT_FLOW_REQUEST_RE"),
        "_ACTION_VERB_PREFIX_RE": _assignment("_ACTION_VERB_PREFIX_RE"),
        "_BL_RETROSPECTIVE_RE": _assignment("_BL_RETROSPECTIVE_RE"),
    }
    ns: dict = {
        **regexes,
        "time": __import__("time"),
        "_PENDING_BUSINESS_LINE_TTL": 600.0,
        "_pending_business_line": {},
        "_BL_ASK_MULTI": "multi",
        "_BL_ASK_MISS": "miss",
        "_bl_now": lambda: "2026-10-11T20:00:00+0800",
        "print": lambda *a, **k: prints.append(" ".join(str(x) for x in a)),
    }
    for fn in (
        "_bl_miss_is_weak",
        "_bl_lines_on_host",
        "_build_business_line_miss_prompt",
        "_consume_pending_business_line",
    ):
        ns[fn] = _function(fn, ns)
    ns["_inbound_skips_flow_matching"] = _function("_inbound_skips_flow_matching")
    ns.update(
        {
            "PROFILE": "probe",
            "BusinessLineError": BL.BusinessLineError,
            "plan_business_line_injection": plan_injection,
            "build_business_line_hit": BL.build_hit,
            "record_business_line_event": lambda hit: events.append(hit.to_dict()),
            "_usage_tracker": usage,
            "_business_lines": lambda: definitions,
            "_environment_host": lambda: host["value"],
            "_ensure_story": lambda text, user_id, chat_id, flow_name="": (
                created.append(flow_name) or "story-1"
            ),
            "_notify_story_auto_created": lambda *a, **k: None,
            # 0.4.0 · 卡 8 / #267：命中 ⇒ 写已绑定 Issue 的分类（捕获，不碰真库）
            "_bind_issue_business_line": lambda sid, key: (
                bindings.append((sid, key)) or True
            ),
        }
    )
    fn = _function("_business_line_path", ns)

    def call(text, *, chat_id="oc_1", user_id="ou_1", raw=None, story_id="", flow_asking=False):
        return fn(
            text,
            chat_id=chat_id,
            user_id=user_id,
            raw=raw if raw is not None else {"event": {"message": {}}},
            story_id=story_id,
            flow_asking=flow_asking,
        )

    class Env:
        def __init__(self) -> None:
            self.call = call
            self.events = events
            self.usage = usage
            self.created = created
            self.prints = prints
            self.bindings = bindings
            self.pending = ns["_pending_business_line"]
            self.definitions = definitions
            self.set_host = lambda v: host.__setitem__("value", v)

        def set_defs(self, defs: dict) -> None:
            definitions.clear()
            definitions.update(defs)

    return Env()


# ── B2/B3 · 命中路径接线（注入 + 采集 + 反问）────────────────────────

class TestBusinessLinePath:
    def test_single_hit_injects_assembly_and_records_auto(self, bl_path, single_defs):
        bl_path.set_defs(single_defs)
        zone2, ask = bl_path.call("帮我做一次运维检查")

        assert "【业务线：运维检查" in zone2          # 四段式装配块（Zone 2）
        assert "🧾 回执" in zone2                    # 可见回执（模型不再自我纠错的补偿）
        assert ask == ""                             # 单命中不反问
        assert bl_path.events[-1]["decision"] == "auto"
        assert bl_path.events[-1]["chosen"] == "ops-check"
        assert bl_path.events[-1]["host"] == "linux"
        assert bl_path.events[-1]["profile"] == "probe"
        assert bl_path.events[-1]["chat_id"] == "oc_1"

    def test_multi_hit_asks_candidates_without_assembly(self, bl_path, multi_defs):
        bl_path.set_defs(multi_defs)
        zone2, ask = bl_path.call("做一次巡检")

        assert zone2 == ""                           # 多命中不出装配单
        assert "请确认" in ask
        assert "line-a" in ask and "line-b" in ask
        assert bl_path.events[-1]["decision"] == "asked"
        assert len(bl_path.events[-1]["candidates"]) == 2
        assert bl_path.pending[("oc_1", "ou_1")][2] == "multi"

    def test_multi_hit_answer_records_adoption_and_rejected(self, bl_path, multi_defs):
        bl_path.set_defs(multi_defs)
        bl_path.call("做一次巡检")                   # ① 多命中反问
        bl_path.call("甲检查")                       # ② 用户答选（只命中 line-a）

        last = bl_path.events[-1]
        assert last["decision"] == "selected"        # 反问被答上 ⇒ selected（可统计）
        assert last["chosen"] == "line-a"
        assert last["rejected"] == ["line-b"]        # 落选项（最有价值的纠偏数据）
        assert len(last["candidates"]) == 2          # 上轮候选集随答案一起落盘
        assert bl_path.usage.adoptions == [("line-a", ["line-b"], "business-line")]

    def test_miss_hit_with_weak_signal_asks_without_container(self, bl_path, multi_defs):
        """漏命中 + 弱信号 + ≥2 候选 ⇒ 反问；**不自动建裸容器**。"""
        bl_path.set_defs(multi_defs)
        zone2, ask = bl_path.call("需要做一次日常维护")   # 未命中任何触发词/别名

        assert zone2 == ""
        assert "业务线漏命中" in ask
        assert "甲线" in ask and "乙线" in ask      # 反问对象（该 host 上可用的业务线）
        assert "host=linux" in ask
        assert "系统**没有创建**任何需求" in ask
        assert "story-1" not in ask                # 不再自动建容器
        assert bl_path.created == []               # 未调用 _ensure_story
        assert bl_path.events[-1]["decision"] == "asked"
        assert bl_path.events[-1]["candidates"] == []
        assert bl_path.events[-1]["reason"] == "weak_signal"
        assert bl_path.pending[("oc_1", "ou_1")][2] == "miss"

    def test_miss_ask_confirmed_records_missed(self, bl_path, multi_defs):
        """反问当轮即补上 ⇒ 记漏命中（别名生长的直接燃料）。"""
        bl_path.set_defs(multi_defs)
        bl_path.call("需要做一次日常维护")             # ① 漏命中反问
        bl_path.call("甲检查")                         # ② 用户确认

        assert bl_path.usage.missed == [["line-a"]]
        last = bl_path.events[-1]
        assert last["decision"] == "selected"
        assert last["chosen"] == "line-a"
        assert bl_path.pending == {}

    def test_miss_without_weak_signal_is_recorded_only(self, bl_path, multi_defs):
        """闲聊/提问 ⇒ 只记 none（**不反问**：未命中本身极常见，一律反问即噪音）。"""
        bl_path.set_defs(multi_defs)
        zone2, ask = bl_path.call("今天天气不错")

        assert (zone2, ask) == ("", "")
        assert bl_path.events[-1]["decision"] == "none"
        assert bl_path.events[-1]["candidates"] == []
        assert bl_path.events[-1]["reason"] == "not_weak_retrospective"
        assert bl_path.created == []
        assert bl_path.pending == {}

    def test_action_verb_prefix_alone_is_not_weak(self, bl_path, multi_defs):
        """单独的动作动词前缀（检查一下/看看…）**不再**构成弱信号（issue #136）。"""
        bl_path.set_defs(multi_defs)
        for text in ("检查一下这台机器", "看看网盘", "清理一下缓存"):
            zone2, ask = bl_path.call(text)
            assert (zone2, ask) == ("", "")
            assert bl_path.events[-1]["decision"] == "none"
            assert bl_path.events[-1]["reason"] == "not_weak_retrospective"
        assert bl_path.pending == {}

    @pytest.mark.parametrize(
        "text",
        [
            "为什么停了",
            "刚才结果如何",
            "继续之前那个",
            "进度到哪了",
            "哪里失败了",
            "解释一下这个设计",
        ],
    )
    def test_retrospective_status_messages_never_ask(self, bl_path, multi_defs, text):
        """回顾 / 状态 / 解释 / 续接类消息不触发 miss-ask、不设 pending。"""
        bl_path.set_defs(multi_defs)
        zone2, ask = bl_path.call(text)

        assert (zone2, ask) == ("", "")
        assert bl_path.events[-1]["decision"] == "none"
        assert bl_path.events[-1]["reason"] == "not_weak_retrospective"
        assert bl_path.pending == {}

    def test_single_option_never_asks(self, bl_path, single_defs):
        """只有一个可用业务线 ⇒ 不要反问（照常返回无 ask）。"""
        bl_path.set_defs(single_defs)
        zone2, ask = bl_path.call("需要做一次日常维护")

        assert (zone2, ask) == ("", "")
        assert bl_path.events[-1]["decision"] == "none"
        assert bl_path.events[-1]["reason"] == "single_option"
        assert bl_path.pending == {}

    def test_existing_story_skips_miss_ask(self, bl_path, multi_defs):
        """已有 story_id 容器（续接）⇒ 不因 miss 反问、不新建重复 story。"""
        bl_path.set_defs(multi_defs)
        zone2, ask = bl_path.call("需要做一次日常维护", story_id="story-9")

        assert (zone2, ask) == ("", "")
        assert bl_path.events[-1]["decision"] == "none"
        assert bl_path.events[-1]["reason"] == "existing_story"
        assert bl_path.created == []
        assert bl_path.pending == {}

    # ── 0.4.0 · 卡 8 / #267：命中 ⇒ 写已绑定 Issue 的业务线分类 ──────────
    def test_hit_with_bound_story_writes_business_line_key(self, bl_path, single_defs):
        """命中（auto）且已绑定 Issue ⇒ 写分类（key = 命中的业务线）。"""
        bl_path.set_defs(single_defs)
        bl_path.call("帮我做一次运维检查", story_id="story-7")

        assert bl_path.events[-1]["decision"] == "auto"
        assert bl_path.bindings == [("story-7", "ops-check")]

    def test_hit_without_bound_story_does_not_write(self, bl_path, single_defs):
        """未绑定 Issue（无 story_id）⇒ **不写**（不静默造行）。"""
        bl_path.set_defs(single_defs)
        bl_path.call("帮我做一次运维检查")

        assert bl_path.events[-1]["decision"] == "auto"
        assert bl_path.bindings == []

    def test_selected_hit_with_bound_story_also_writes(self, bl_path, multi_defs):
        """反问被答上（selected）同样是「命中」⇒ 照写分类。"""
        bl_path.set_defs(multi_defs)
        bl_path.call("做一次巡检", story_id="story-8")      # 多命中反问
        bl_path.call("甲检查", story_id="story-8")          # 用户答选

        assert bl_path.events[-1]["decision"] == "selected"
        assert bl_path.bindings == [("story-8", "line-a")]

    def test_miss_does_not_write_business_line_key(self, bl_path, multi_defs):
        """未命中（none）⇒ 不写分类。"""
        bl_path.set_defs(multi_defs)
        bl_path.call("今天天气不错", story_id="story-8")

        assert bl_path.events[-1]["decision"] == "none"
        assert bl_path.bindings == []

    def test_flow_asking_miss_does_not_ask_or_set_pending(self, bl_path, multi_defs):
        """flow_asking=True ⇒ 漏命中也只采集不反问、不设 pending。"""
        bl_path.set_defs(multi_defs)
        zone2, ask = bl_path.call("需要做一次日常维护", flow_asking=True)

        assert (zone2, ask) == ("", "")
        assert bl_path.events[-1]["decision"] == "none"
        assert bl_path.events[-1]["reason"] == "flow_asking"
        assert bl_path.pending == {}

    def test_pending_only_when_really_asked_and_unrelated_next_not_consumed(
        self, bl_path, multi_defs
    ):
        """只有真发了问才设 pending；下一条无关消息不会被错误消费成确认。"""
        bl_path.set_defs(multi_defs)
        bl_path.call("需要做一次日常维护")             # 真反问 → pending
        assert ("oc_1", "ou_1") in bl_path.pending
        bl_path.call("今天天气不错")                   # 无关消息
        assert bl_path.usage.missed == []             # 没被消费成漏命中
        assert bl_path.usage.adoptions == []
        assert bl_path.events[-1]["decision"] == "none"

    def test_reason_event_never_contains_message_text(self, bl_path, multi_defs):
        """事件 reason 是枚举 token，不代表消息原文。"""
        bl_path.set_defs(multi_defs)
        text = "需要做一次日常维护"
        bl_path.call(text)
        row = bl_path.events[-1]

        assert row["reason"] in BL.REASONS and row["reason"] != text
        assert text not in row["reason"]

    def test_flow_already_asking_suppresses_business_line_ask(self, bl_path, multi_defs):
        """与 flow 的反问互斥：本轮 flow 已在问 ⇒ 业务线**只采集不反问**。"""
        bl_path.set_defs(multi_defs)
        zone2, ask = bl_path.call("做一次巡检", flow_asking=True)

        assert (zone2, ask) == ("", "")
        assert bl_path.events[-1]["decision"] == "asked"   # 采集照记
        assert bl_path.pending[("oc_1", "ou_1")][2] == "multi"

    def test_peer_inbound_skips_everything(self, bl_path, single_defs):
        """来源闸同策：协议回话 / 分身唤醒 / 对端消息 ⇒ 不跑、不采集、不反问。"""
        bl_path.set_defs(single_defs)
        zone2, ask = bl_path.call("帮我做一次运维检查", raw={"_flute_original": {"x": 1}})

        assert (zone2, ask) == ("", "")
        assert bl_path.events == []

    def test_empty_text_skips(self, bl_path, single_defs):
        bl_path.set_defs(single_defs)
        assert bl_path.call("   ") == ("", "")
        assert bl_path.events == []

    def test_light_tracking_does_not_open_container(self, bl_path, tmp_path):
        """``tracking: light`` = 注入即止、不开单 ⇒ 反问照发，但**不建容器**。"""
        defs = _write_defs(
            tmp_path,
            [("ops-light", "轻量检查", ["轻量检查"], "light"),
             ("ops-light-b", "轻量巡检", ["轻量巡检"], "light")],
        )
        bl_path.set_defs(defs)
        _, ask = bl_path.call("需要做一次常规维护")

        assert "业务线漏命中" in ask
        assert "Story 容器" not in ask
        assert bl_path.created == []

    def test_assembly_failure_is_loud_and_does_not_degrade(self, bl_path, tmp_path):
        """装配失败（host 未判定且无 default_host）⇒ **响亮打印 + 不注入**，事件照记。

        不静默退化：绝不安静地换一套清单（那会带着错的清单执行）。
        """
        defs = _write_defs(tmp_path, [("ops-check", "运维检查", ["运维检查"], "full")], default_host="")
        bl_path.set_defs(defs)
        bl_path.set_host("")                      # 环境画像未判定

        zone2, ask = bl_path.call("帮我做一次运维检查")

        assert (zone2, ask) == ("", "")            # 不注入（不退化到别的清单）
        assert any("装配失败" in p for p in bl_path.prints)   # 响亮（人能看到）
        assert bl_path.events[-1]["decision"] == "auto"       # 采集不丢

    def test_no_outcome_row_today(self, bl_path, single_defs):
        """D4.6：D0 的诚实出口 —— 今天**没有无歧义的纠正信号** ⇒ 不写任何结局行。

        一次判定**只落一条**命中行、结局留白。两条「看起来能用」的路子都不走：
        读自然语言猜「用户是不是在纠正」（= 把假 0 换成假数据），以及把「反问没被
        采纳」硬算成 corrected（它落在**没有归属**的行上，喂不动任何一个消费点，
        而且「没选候选」也可能只是换了话题）。
        """
        bl_path.set_defs(single_defs)
        bl_path.call("帮我做一次运维检查")            # auto（有归属）
        bl_path.call("今天天气不错")                  # none（未命中）

        assert len(bl_path.events) == 2                # 每次判定恰一条，没有追加行
        assert [e["outcome"] for e in bl_path.events] == [BL.OUTCOME_UNKNOWN] * 2
        assert all("for_row" not in e for e in bl_path.events)


# ── 事件日志与命中路径的端到端（真实日志文件）─────────────────────────

def test_event_log_consumable_by_analyzer_shape(tmp_path):
    """批次 3 的分析器靠这份语料 ⇒ 用真实文件跑一遍「写 → 读 → 消费」。"""
    log = BusinessLineEventLog(path=str(tmp_path / "events.jsonl"))
    defs = _write_defs(
        tmp_path,
        [
            ("ops-check", "运维检查", ["运维检查", "巡检"], "full"),
            ("line-b", "乙线", ["巡检"], "full"),
        ],
    )

    log.record(BL.build_hit("帮我做一次运维检查", "linux", definitions=defs, profile="p", chat_id="c"))
    log.record(BL.build_hit("做一次巡检", "linux", definitions=defs, profile="p", chat_id="c"))
    log.record(BL.build_hit("今天天气不错", "linux", definitions=defs, profile="p", chat_id="c"))

    rows = log.read_all()
    assert [r["decision"] for r in rows] == ["auto", "asked", "none"]
    # 可回答「这条为什么没命中」：候选为空 + 环境画像在 → 触发词/别名没覆盖
    miss = rows[2]
    assert miss["candidates"] == [] and miss["host"] == "linux"
    # 可回答「这条为什么被否」：多命中的候选集（含每条的依据词）都在
    assert {c["line"] for c in rows[1]["candidates"]} == {"ops-check", "line-b"}
    assert all(c["matched_by"] for c in rows[1]["candidates"])
    assert set(rows[0].keys()) == set(hit_keys())


# ── D2/D4 · 结局行：只追加 + 指向原行（读方必须容忍 unknown 与真实结局混存）──
#
# 🔴 今天**没有生产方**：D0 调研的结论是「不存在无歧义的纠正信号」（闸门拒绝那条路
#    无生产接线、绑定被改 / 任务被重开无法机械归行、多命中反问未采纳又落不到有归属的行上）
#    ⇒ 生产路径一行结局都不写（见 ``TestBusinessLinePath.test_no_outcome_row_today``）。
#    但事件日志是**人手可编辑的 append-only JSONL**：一旦接线，结局只能**追加**在命中
#    行之后，用 ``for_row`` 指回原行。本组把这两条不变量钉死。


def test_outcome_row_is_appended_and_points_at_the_original(tmp_path):
    """D4.1 + D4.4：结局行真的落盘、``for_row`` 指对原行，且**历史行逐字节不变**。"""
    p = tmp_path / "events.jsonl"
    log = BusinessLineEventLog(path=str(p))
    log.record(BL.build_hit("帮我做一次运维检查", "linux", profile="p", chat_id="c", ts="T1"))
    before = p.read_bytes()

    original = log.read_all()[0]
    outcome_row = dict(original)
    outcome_row["outcome"] = "corrected"
    outcome_row["for_row"] = 0                    # 行号 = read_all() 顺序（0-based）
    assert log.record(outcome_row) is True

    # ① append-only：追加不改历史 —— 原文件是**逐字节前缀**
    after = p.read_bytes()
    assert after.startswith(before)
    assert len(after.splitlines()) == 2

    # ② 结局行落盘、指对原行；原行仍是留白（历史**不改写**）
    rows = log.read_all()
    assert rows[1]["for_row"] == 0 and rows[1]["outcome"] == "corrected"
    assert rows[0]["outcome"] == BL.OUTCOME_UNKNOWN
    # ③ 读方必须容忍混存：语料照常被消费，结局行不炸、不丢
    assert len(rows) == 2 and set(rows[0].keys()) == set(hit_keys())


def test_outcome_row_round_trips_through_the_analyzer(tmp_path):
    """D4.2 ·（语料侧）：有真实结局的语料 ⇒ 纠正率的分子**真的动**、误命中真的出现。"""
    from shepherd.learning import business_line_analyzer as AN

    p = tmp_path / "events.jsonl"
    log = BusinessLineEventLog(path=str(p))
    for i in range(3):
        log.record(BL.build_hit(
            "帮我做一次运维检查", "linux",
            profile="p", chat_id="c", ts=f"T{i}", outcome="corrected" if i < 2 else "executed",
        ))

    report = AN.analyze(log.read_all(), min_samples=3, dirs=[])
    assert report.metrics.correction_rate_measurable is True
    assert report.metrics.corrected == 2 and report.metrics.correction_rate == 2 / 3
    assert AN.ATTR_FALSE_HIT in {f.kind for f in report.findings}


def test_unknown_outcome_is_the_only_shape_today(tmp_path):
    """D4.6（语料侧）：**没有信号点** ⇒ 命中路径落下的每一行结局都是留白。"""
    log = BusinessLineEventLog(path=str(tmp_path / "events.jsonl"))
    log.record(BL.build_hit("帮我做一次运维检查", "linux", profile="p", chat_id="c"))
    log.record(BL.build_hit("今天天气不错", "linux", profile="p", chat_id="c"))

    rows = log.read_all()
    assert [r["outcome"] for r in rows] == [BL.OUTCOME_UNKNOWN, BL.OUTCOME_UNKNOWN]
    assert all("for_row" not in r for r in rows)      # 一条结局行都不产生
