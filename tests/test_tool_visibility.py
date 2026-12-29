"""工具可见性三层判据 · Tool visibility: risk-driven default + two exception lists.

## 现状（迁移前）的病

工具可见性只有一档 ``capabilities.allowed_tools``（白名单），而它是**排除式快照**：
写下的那天起就不再收录新工具。实测有一份 15 条的白名单把后加的
``session_search`` 永久挡在外面 —— 不是有人决定不给它，是清单写的那天它还不存在。

## 迁移后的形态（本文件守的东西）

1. **默认可见性由风险档决定**（唯一真源 = 工具自己的 ``policy`` 声明）：
   含任一 ``read_only`` / ``safe_write`` / ``risky_write`` ⇒ 可见；
   **全部动作都是 ``dangerous``** ⇒ 默认隐藏，要 ``enabled_tools`` 点名。
2. ``disabled_tools`` —— 减法（粗粒度切掉），**这次才真正接上**（以前是死键）。
3. ``enabled_tools`` —— 加法（打开默认隐藏的 dangerous 工具 / 点名装上条件工具）。
4. ``allowed_tools`` —— DEPRECATED：写了仍按**白名单**（旧语义，不静默改含义）。
5. 同一工具同时出现在两表 ⇒ validate 报 error（装配期按禁用处理，fail-closed）。
6. **可见 ≠ 可执行**：这里只决定模型看不看得见，审批仍在动作级。

判定逻辑是**纯函数**（``resolve_tool_visibility`` / ``visible_tool_names``），
所以下面大半用例不需要装注册表；装配面另有一组真 ``ToolRegistry`` 的用例。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from shepherd.config_loader import load_profile_config
from shepherd.core.loop import (
    ToolVisibility,
    _apply_tool_visibility,
    _build_registry,
    build_registry,
    resolve_tool_visibility,
    visible_tool_names,
)
from shepherd.tools import tool_policy as TP

#: 全 dangerous（默认隐藏）的两把刀 —— 断言里写出名字，让「默认面变了」一眼可读
DANGEROUS_BY_DEFAULT = {"issue_delete", "story_delete"}


def _cfg(**capabilities) -> dict:
    return {
        "model": {"default": "test-model", "base_url": "http://localhost"},
        "runtime": {"max_turns": 3},
        "capabilities": capabilities,
    }


def _visible(registry) -> set[str]:
    return {str(s.get("name")) for s in registry.get_schemas()}


def _universe(profile: str = "probe") -> set[str]:
    """装配后注册表里的**全部**工具名 · All names reachable after assembly.

    ⚠️ 用「点名打开全部默认隐藏工具」的方式取全量：``restrict_to`` 是**真删除**，
    缺省装配下那两把刀已经不在 ``tool_defs()`` 里了，取不到全量。
    """
    registry = _apply_tool_visibility(
        _build_registry(),
        _cfg(enabled_tools=sorted(DANGEROUS_BY_DEFAULT)),
        profile=profile,
    )
    return {str(t.get("name")) for t in registry.tool_defs()}


# ══════════════════════════════════════════════════════════════════════
# ① 纯函数：解析
# ══════════════════════════════════════════════════════════════════════


class TestResolve:
    def test_default_is_blacklist_mode(self):
        """缺省 ⇒ 黑名单模式（allowlist 为 None），两张表都空。"""
        vis = resolve_tool_visibility(_cfg())

        assert vis.allowlist is None
        assert vis.disabled == frozenset()
        assert vis.enabled == frozenset()
        assert vis.malformed == ()

    def test_allowed_tools_still_switches_to_allowlist_mode(self):
        """DEPRECATED 不等于失效：写了仍按白名单（旧语义不得静默改）。"""
        vis = resolve_tool_visibility(_cfg(allowed_tools=["read_file"]))

        assert vis.allowlist == ("read_file",)
        assert vis.legacy_names() == ["read_file"]

    def test_comma_string_and_padding_are_tolerated(self):
        vis = resolve_tool_visibility(
            _cfg(disabled_tools=" terminal,  process ", enabled_tools=[" story_delete "])
        )

        assert vis.disabled == {"terminal", "process"}
        assert vis.enabled == {"story_delete"}

    def test_conflicts_are_recorded(self):
        vis = resolve_tool_visibility(
            _cfg(disabled_tools=["terminal", "patch"], enabled_tools=["patch"])
        )

        assert vis.conflicts == {"patch"}

    def test_unreadable_shape_is_recorded_not_guessed(self):
        """形状读不懂 ⇒ 记进 malformed（装配期据此 fail-closed），绝不猜成「没配」。"""
        vis = resolve_tool_visibility(_cfg(disabled_tools={"terminal": True}))

        assert vis.malformed == ("disabled_tools",)
        assert vis.disabled == frozenset()

    def test_conditional_tool_grants_come_from_the_right_list(self):
        """「点名才装」不变，变的只是点名写在哪张表：白名单 vs enabled_tools。"""
        assert resolve_tool_visibility(_cfg(allowed_tools=["write_doc"])).grant_names() == (
            "write_doc",
        )
        assert resolve_tool_visibility(_cfg(enabled_tools=["write_doc"])).grant_names() == (
            "write_doc",
        )
        assert resolve_tool_visibility(_cfg(disabled_tools=["terminal"])).grant_names() == ()


# ══════════════════════════════════════════════════════════════════════
# ② 纯函数：可见集判定
# ══════════════════════════════════════════════════════════════════════


#: 纯函数用例里的**假名字** —— 刻意不用真工具名（``read_file`` / ``terminal`` /
#: ``story_delete``）：``TP.declare()`` 写的是**进程级**声明表，用真名会把真工具的
#: 声明**覆盖**成这份测试的假风险档，于是同一场 pytest 里后面的
#: ``test_tool_policy`` 会读到被改过的档位（实测：``terminal`` 的汇总回合 deny 变成
#: allow、``story_delete`` 的审批位消失）。
#: Fake names on purpose: ``TP.declare()`` writes the process-wide table, so declaring
#: under a REAL tool name silently rewrites that tool's risk tier for every later test.
FAKE_READ = "probe_read"
FAKE_WRITE = "probe_write"
FAKE_DANGER = "probe_delete"


def _defs(*names: str) -> list[dict]:
    """造一批带声明的工具定义（默认只读）· Tool defs with declarations."""
    out = []
    for name in names:
        out.append({
            "name": name,
            "policy": TP.declare(
                tool=name,
                sole={"risk": TP.RISK_READ_ONLY, "summary_turn": True},
                conditional=True,
            ),
        })
    return out


def _dangerous_def(name: str) -> dict:
    return {
        "name": name,
        "policy": TP.declare(
            tool=name,
            sole={"risk": TP.RISK_DANGEROUS, "summary_turn": False},
            conditional=True,
        ),
    }


class TestVisibleNames:
    def test_dangerous_only_tool_is_hidden_by_default(self):
        defs = _defs(FAKE_READ) + [_dangerous_def(FAKE_DANGER)]
        vis = resolve_tool_visibility(_cfg())

        assert visible_tool_names(defs, vis) == [FAKE_READ]

    def test_enabled_tools_opens_a_default_hidden_tool(self):
        defs = _defs(FAKE_READ) + [_dangerous_def(FAKE_DANGER)]
        vis = resolve_tool_visibility(_cfg(enabled_tools=[FAKE_DANGER]))

        assert set(visible_tool_names(defs, vis)) == {FAKE_READ, FAKE_DANGER}

    def test_disabled_tools_closes_a_default_visible_tool(self):
        defs = _defs(FAKE_READ, FAKE_WRITE)
        vis = resolve_tool_visibility(_cfg(disabled_tools=[FAKE_WRITE]))

        assert visible_tool_names(defs, vis) == [FAKE_READ]

    def test_disabled_wins_when_both_lists_name_the_same_tool(self):
        """冲突在装配期按**禁用**处理（fail-closed：不在「禁还是许」上猜）。"""
        defs = _defs(FAKE_READ, FAKE_WRITE)
        vis = resolve_tool_visibility(
            _cfg(disabled_tools=[FAKE_WRITE], enabled_tools=[FAKE_WRITE])
        )

        assert FAKE_WRITE not in visible_tool_names(defs, vis)

    def test_legacy_allowlist_keeps_the_old_semantics(self):
        """白名单模式：未列名 = 不可见（哪怕它只是只读工具）。"""
        defs = _defs(FAKE_READ, FAKE_WRITE)
        vis = resolve_tool_visibility(_cfg(allowed_tools=[FAKE_READ]))

        assert visible_tool_names(defs, vis) == [FAKE_READ]

    def test_malformed_shape_yields_no_tools_at_all(self):
        """读不懂 ≠ 没配：收窄状态下的 fail-open 才是真风险。"""
        defs = _defs(FAKE_READ)
        vis = resolve_tool_visibility(_cfg(disabled_tools={"x": 1}))

        assert visible_tool_names(defs, vis) == []

    def test_undeclared_tool_is_hidden(self):
        """没声明 ⇒ 隐藏（不替它说「没风险」）· fail-closed."""
        vis = resolve_tool_visibility(_cfg())

        assert visible_tool_names([{"name": "mystery"}], vis) == []


# ══════════════════════════════════════════════════════════════════════
# ③ 装配面（真 ToolRegistry）：默认面 / 加法 / 减法 / 条件工具 / 会话检索
# ══════════════════════════════════════════════════════════════════════


class TestAssembly:
    def test_default_surface_hides_only_the_dangerous_tools(self):
        registry = _apply_tool_visibility(_build_registry(), _cfg(), profile="probe")
        visible = _visible(registry)

        assert visible == _universe() - DANGEROUS_BY_DEFAULT
        # 会话检索（后加的工具）**默认可见** —— 这正是白名单时代的病根
        assert "session_search" in visible

    def test_enabled_tools_restores_the_delete_tools(self):
        registry = _apply_tool_visibility(
            _build_registry(),
            _cfg(enabled_tools=["issue_delete", "story_delete"]),
            profile="probe",
        )
        visible = _visible(registry)

        assert {"issue_delete", "story_delete"} <= visible
        assert len(visible) == len(_universe())

    def test_disabled_tools_removes_a_tool_for_real(self):
        """被切掉的工具**连可执行体都没有**（``restrict_to`` 是真删除，不是遮罩）。"""
        registry = _apply_tool_visibility(
            _build_registry(), _cfg(disabled_tools=["terminal"]), profile="probe"
        )

        assert "terminal" not in _visible(registry)
        assert "terminal" not in {str(t.get("name")) for t in registry.tool_defs()}

    async def test_disabled_tool_cannot_execute(self, tmp_path):
        marker = tmp_path / "should-not-exist.marker"
        registry = _apply_tool_visibility(
            _build_registry(), _cfg(disabled_tools=["terminal"]), profile="probe"
        )

        # 注意：disabled 走的是 restrict_to（未列名 = 不可见也无可执行体）
        msg = await registry.execute("terminal", {"command": f"touch {marker}"})

        assert "not registered" in msg
        assert not marker.exists()

    def test_conditional_tool_is_installed_only_when_named(self):
        """``write_doc`` 是条件工具：白名单/加法表点名才装，缺省连名字都不出现。"""
        plain = _apply_tool_visibility(_build_registry(), _cfg(), profile="probe")
        named = _apply_tool_visibility(
            _build_registry(), _cfg(enabled_tools=["write_doc"]), profile="probe"
        )

        assert "write_doc" not in _visible(plain)
        assert "write_doc" in _visible(named)

    def test_session_search_can_be_cut_by_the_blacklist(self):
        """黑名单对**后加的**工具也有效（这正是它相对白名单的价值）。"""
        registry = _apply_tool_visibility(
            _build_registry(), _cfg(disabled_tools=["session_search"]), profile="probe"
        )

        assert "session_search" not in {str(t.get("name")) for t in registry.tool_defs()}
        assert "session_search" not in _visible(registry)

    def test_memory_search_mirrors_the_session_search_visibility_rules(self):
        """memory_search 与 session_search 同一族：默认可见、可切、白名单点名才装、无归属不装。"""
        assert "memory_search" in _visible(
            _apply_tool_visibility(_build_registry(), _cfg(), profile="probe")
        )
        assert "memory_search" not in _visible(
            _apply_tool_visibility(_build_registry(), _cfg(), profile=None)
        )
        assert "memory_search" not in _visible(
            _apply_tool_visibility(
                _build_registry(), _cfg(disabled_tools=["memory_search"]), profile="probe"
            )
        )
        assert "memory_search" not in _visible(
            _apply_tool_visibility(
                _build_registry(), _cfg(allowed_tools=["read_file"]), profile="probe"
            )
        )
        assert "memory_search" in _visible(
            _apply_tool_visibility(
                _build_registry(),
                _cfg(allowed_tools=["read_file", "memory_search"]),
                profile="probe",
            )
        )

    def test_narrowing_is_loud_and_says_why(self, capsys):
        """工具莫名消失最难查 ⇒ 生效时必须留一行可定位的 stderr（隐了谁、为什么）。"""
        _apply_tool_visibility(
            _build_registry(),
            _cfg(disabled_tools=["terminal"], enabled_tools=["story_delete"]),
            profile="probe",
        )
        err = capsys.readouterr().err

        assert "profile=probe" in err
        assert "[tool-visibility]" in err
        assert "terminal" in err          # 被减掉的
        assert "issue_delete" in err      # 默认隐藏但没点名打开的

    def test_unknown_names_are_ignored_with_warning(self, capsys):
        registry = _apply_tool_visibility(
            _build_registry(),
            _cfg(disabled_tools=["teminal"], enabled_tools=["story_delet"]),
            profile="probe",
        )
        err = capsys.readouterr().err

        assert "teminal" in err and "unknown" in err
        assert "story_delet" in err
        # 拼错的名字只是不生效：既不崩，也不会凭空变出工具
        assert "teminal" not in {str(t.get("name")) for t in registry.tool_defs()}

    def test_malformed_shape_gives_no_tools_and_says_so(self, capsys):
        registry = _apply_tool_visibility(
            _build_registry(), _cfg(disabled_tools={"terminal": True}), profile="probe"
        )

        assert _visible(registry) == set()
        assert "unsupported shape" in capsys.readouterr().err

    def test_legacy_allowlist_wins_over_the_two_lists(self, capsys):
        """旧白名单模式优先（不静默改语义）；两张新表在该模式下不参与判定。"""
        registry = _apply_tool_visibility(
            _build_registry(),
            _cfg(allowed_tools=["read_file"], enabled_tools=["terminal"]),
            profile="probe",
        )

        assert _visible(registry) == {"read_file"}
        assert "tool allowlist active" in capsys.readouterr().err


# ══════════════════════════════════════════════════════════════════════
# ④ 等价换算：白名单 ⇄ （补集黑名单 + 加法）
#
# 这条是本次迁移的**数学保证**：任何一个旧白名单，都能换算成一对
# （disabled_tools, enabled_tools）使可见集**逐条相同**。7 份实例 Profile 的迁移就是
# 这条恒等式的应用（逐份对拍见 ⑤）。
# ══════════════════════════════════════════════════════════════════════


def _equivalent_blacklist(universe: set[str], allowlist: list[str]) -> dict:
    """把一份白名单换算成等价的黑名单 + 加法表 · Allowlist → equivalent lists.

    换算规则（就是迁移时用的那两条）：
      · ``disabled_tools`` = 全量 **减去** 白名单（白名单没列 = 当时不可见）
      · ``enabled_tools``  = 白名单里**不在基座注册表**的那些（条件工具：点名才装）
    """
    base = {str(t.get("name")) for t in _build_registry().tool_defs()}
    return {
        "disabled_tools": sorted(universe - set(allowlist)),
        "enabled_tools": sorted(set(allowlist) - base),
    }


class TestEquivalence:
    @pytest.mark.parametrize(
        "allowlist",
        [
            ["read_file"],
            ["read_file", "db_query", "story"],
            ["read_file", "search_files", "web_search", "db_query", "send_message"],
            # 含条件工具：白名单点名 write_doc ⇒ 换算后必须落在 enabled_tools 里
            ["read_file", "db_query", "write_doc"],
        ],
    )
    def test_allowlist_and_equivalent_blacklist_agree(self, allowlist):
        universe = _universe()

        legacy = _apply_tool_visibility(
            _build_registry(), _cfg(allowed_tools=allowlist), profile="probe"
        )
        converted = _apply_tool_visibility(
            _build_registry(), _cfg(**_equivalent_blacklist(universe, allowlist)), profile="probe"
        )

        assert _visible(legacy) == _visible(converted) == set(allowlist)


# ══════════════════════════════════════════════════════════════════════
# ⑤ 实例 Profile 的对拍（**opt-in**，不写死任何实例名）
#
# 为什么 opt-in：开源检出 / CI 里没有实例 Profile 目录，写死名字会让这条用例在别人
# 机器上恒红，而且开源仓库不该出现内部实例名。
#
# 对拍口径：迁移前先把各 Profile 的**可见工具名清单**快照成一份 JSON（键 = profile id，
# 值 = 排好序的工具名数组），迁移后用本文件读同一份快照逐条比对。
# 判据是**成员相等**（集合比对），不是数量比对 —— 「差不多」不算通过。
# 「只少不多」：任何**新增**可见工具都是硬失败；减少必须逐个列进
# ``SHEPHERD_VISIBILITY_KNOWN_DELTAS``（＝有人明确认过的差量），否则也是失败。
#
#   SHEPHERD_VISIBILITY_SNAPSHOT=/path/visible-before.json \
#   SHEPHERD_VISIBILITY_KNOWN_DELTAS='{"<profile>": ["tool_a"]}' \
#     python -m pytest tests/test_tool_visibility.py -q -k instance
#
# 快照格式：
#   {"<profile id>": ["tool_a", "tool_b", ...], ...}
# ══════════════════════════════════════════════════════════════════════

_SNAPSHOT_PATH = os.environ.get("SHEPHERD_VISIBILITY_SNAPSHOT", "").strip()
_KNOWN_DELTAS_RAW = os.environ.get("SHEPHERD_VISIBILITY_KNOWN_DELTAS", "").strip()


def _load_snapshot() -> dict[str, list[str]]:
    if not _SNAPSHOT_PATH:
        return {}
    path = Path(_SNAPSHOT_PATH).expanduser()
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _known_deltas() -> dict[str, set[str]]:
    """已认过的**减少**差量（profile → 少掉的工具名）· Declared shrink-only deltas."""
    if not _KNOWN_DELTAS_RAW:
        return {}
    raw = json.loads(_KNOWN_DELTAS_RAW)
    return {str(k): {str(n) for n in v} for k, v in raw.items()}


@pytest.mark.skipif(
    not _load_snapshot(),
    reason=(
        "opt-in：设 SHEPHERD_VISIBILITY_SNAPSHOT=<迁移前快照 json> 才做实例 Profile 对拍"
        "（迁移前后逐条比对可见工具集）"
    ),
)
class TestInstanceProfilePairing:
    """迁移前后可见工具集**逐条相同**（只容许认过的减少）· Pairing."""

    @pytest.mark.parametrize("profile_id", sorted(_load_snapshot()) or ["(none)"])
    def test_visible_set_matches_the_snapshot(self, profile_id):
        snapshot = _load_snapshot()
        expected = set(snapshot[profile_id])
        allowed_loss = _known_deltas().get(profile_id, set())

        cfg = load_profile_config(profile_id)
        registry = _apply_tool_visibility(_build_registry(), cfg, profile=profile_id)
        actual = _visible(registry)

        gained = sorted(actual - expected)
        lost = sorted(expected - actual)
        assert not gained, f"{profile_id}: 迁移后**凭空多出**可见工具 {gained}（不许）"
        assert set(lost) <= allowed_loss, (
            f"{profile_id}: 迁移后少了 {lost}，但只认过 {sorted(allowed_loss)} —— "
            f"零变化是硬门禁，差量必须逐个显式认过"
        )
        assert actual == expected - allowed_loss
