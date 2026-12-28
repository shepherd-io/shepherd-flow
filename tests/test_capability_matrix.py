"""Tests for CapabilityMatrix · 声明源 = ``profile.yaml``（docs/design/profile-registry.md §5.4）.

三条契约在这里被钉死：

1. **声明从配置读**（``capabilities.capability_domains``，经 ``load_config_value``），
   不从派生索引（``memory.db::profile_registry.capability_domains``）读 —— 索引列
   写什么都不影响 ``build()`` 的答案。
2. **``_write_entries`` 不再 auto-register**：索引里没有的 profile 跳过它的缓存行
   + 一条汇总 ``profile_index_missing`` WARN；``profile_registry`` 一行都不多。
3. **``build()`` 的返回值不变**：内存里的答案仍从真源算出（缺索引也照样在返回值里）。
"""

from __future__ import annotations

import logging
import sqlite3

import pytest

from shepherd.perception.capability_matrix import CapabilityMatrix, MatchResult

# ── 夹具 ───────────────────────────────────────────────────────

#: ``006`` 12 列 + ``013`` 的 ``capability_domains``（与生产 memory.db 同形）.
INDEX_TABLES = """
CREATE TABLE profile_registry (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    icon        TEXT DEFAULT '🐑',
    description TEXT DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'draft',
    inherits    TEXT DEFAULT 'default',
    model       TEXT NOT NULL,
    gateway_mode TEXT DEFAULT 'shared',
    created_at  TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at  TEXT DEFAULT (datetime('now', 'localtime')),
    config_hash TEXT,
    soul_hash   TEXT,
    capability_domains TEXT
);
CREATE TABLE capability_matrix (
    domain      TEXT NOT NULL,
    profile_id  TEXT NOT NULL REFERENCES profile_registry(id),
    confidence  REAL DEFAULT 0.5,
    source      TEXT NOT NULL DEFAULT 'manual',
    PRIMARY KEY (domain, profile_id)
);
"""


def _write_profile(home, profile_id, *, domains=None, skills=()):
    """写一份 ``profiles/<id>/profile.yaml``（+ 可选的非共享技能目录）.

    ``domains=None`` ⇒ 不写 ``capabilities`` 段（缺省 = 无声明）。
    """
    profile_dir = home / "profiles" / profile_id
    profile_dir.mkdir(parents=True, exist_ok=True)
    lines = ["profile:", f"  name: {profile_id}", "model:", "  default: deepseek-v4-flash"]
    if domains is not None:
        lines.append("capabilities:")
        if isinstance(domains, list) and domains:
            lines.append("  capability_domains:")
            lines.extend(f"    - {item}" for item in domains)
        else:
            lines.append("  capability_domains: []")
    (profile_dir / "profile.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    for skill in skills:
        skill_dir = profile_dir / "skills" / skill
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(f"---\nname: {skill}\n---\n", encoding="utf-8")
    return profile_dir


def _write_memory_db(home, ids, *, stale_domains=None):
    """建 ``<home>/data/memory.db``，并把 ``ids`` 登记进派生索引.

    ``stale_domains``：刻意写进索引列的旧值（用来证明它**不是**声明源）。
    """
    db_path = home / "data" / "memory.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(INDEX_TABLES)
    for profile_id in ids:
        conn.execute(
            """INSERT INTO profile_registry
               (id, name, model, status, capability_domains)
               VALUES (?, ?, 'deepseek-v4-flash', 'active', ?)""",
            (
                profile_id,
                profile_id,
                (stale_domains or {}).get(profile_id),
            ),
        )
    conn.commit()
    conn.close()
    return db_path


@pytest.fixture
def home(tmp_path):
    """三个 profile 的隔离实例根：a / b 有声明，c 只有技能（无声明）."""
    root = tmp_path / "home"
    # agent-a: 声明 feishu-operations + api-tooling；技能再派生 api-tooling / devops / code-review
    _write_profile(
        root, "agent-a",
        domains=["feishu-operations", "api-tooling"],
        skills=["feishu-bot", "api-client", "server-security", "code-review"],
    )
    # agent-b: 声明 architecture-design + process-design；技能同域（去重取高置信度）
    _write_profile(
        root, "agent-b",
        domains=["architecture-design", "process-design"],
        skills=["design-qa", "process-flow", "requesting-code-review"],
    )
    # agent-c: 不写 capabilities 段（缺省 = 无声明）⇒ 只能靠技能扫描
    _write_profile(root, "agent-c", skills=["promotion-article"])
    _write_memory_db(root, ["agent-a", "agent-b", "agent-c"])
    return root


def _matrix(home):
    """建一个指向隔离实例的 CapabilityMatrix 并跑一次 build()."""
    m = CapabilityMatrix(
        db_path=str(home / "data" / "memory.db"),
        profiles_dir=str(home / "profiles"),
    )
    m.build()
    return m


def _index_rows(home, sql, params=()):
    conn = sqlite3.connect(str(home / "data" / "memory.db"))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


class TestCapabilityMatrix:
    """Integration tests for CapabilityMatrix."""

    def test_agent_b_domains(self, home):
        """agent-b 能力域: [architecture-design, process-design, code-review]"""
        cm = _matrix(home)
        for domain in ("architecture-design", "process-design", "code-review"):
            profile_ids = [p[0] for p in cm.list_profiles_for_domain(domain)]
            assert "agent-b" in profile_ids, f"agent-b missing from {domain}: {profile_ids}"

    def test_agent_a_domains(self, home):
        """agent-a 能力域: [api-tooling, feishu-operations, code-review, devops]"""
        cm = _matrix(home)
        for domain in ("api-tooling", "feishu-operations"):
            profile_ids = [p[0] for p in cm.list_profiles_for_domain(domain)]
            assert "agent-a" in profile_ids, f"agent-a missing from {domain}: {profile_ids}"

    def test_kanban_domain_no_longer_derived(self, home):
        """回归护栏：看板域已移除，技能扫描不再派生 ``kanban-protocol``。

        历史病灶：`kanban-*` 技能目录名被映射为能力域，使看板能力看起来
        「存在且可路由」。框架已删除看板能力（未接线的僵尸层），此断言
        防止映射被无意中加回来。
        """
        cm = _matrix(home)
        assert cm.list_profiles_for_domain("kanban-protocol") == []

    @pytest.mark.parametrize("description,expected_profile,expected_domain", [
        ("创建飞书 Bot", "agent-a", "feishu-operations"),
        ("设计架构方案", "agent-b", "architecture-design"),
        ("配置服务器安全监控", "agent-a", "devops"),
        ("写一篇宣传文章", "agent-c", "content-creation"),
    ])
    def test_match_step(self, home, description, expected_profile, expected_domain):
        """match_step returns correct agent for known patterns."""
        cm = _matrix(home)
        result = cm.match_step(description)
        assert result is not None, f"No match for: {description}"
        assert result.profile_id == expected_profile, (
            f"Expected {expected_profile}, got {result.profile_id} for '{description}'"
        )
        assert result.domain == expected_domain, (
            f"Expected domain {expected_domain}, got {result.domain}"
        )

    def test_match_step_no_match(self, home):
        """Unrecognized descriptions return None."""
        cm = _matrix(home)
        result = cm.match_step("xyzzy foo bar baz quux")
        assert result is None or result.confidence < 0.1

    def test_build_is_idempotent(self, home):
        """build() can be called multiple times safely."""
        cm = _matrix(home)
        cm.build()
        domains = cm.list_domains()
        assert len(domains) > 0

    def test_list_domains(self, home):
        """list_domains returns non-empty list."""
        cm = _matrix(home)
        domains = cm.list_domains()
        assert isinstance(domains, list)
        assert {"feishu-operations", "code-review", "architecture-design"} <= set(domains)

    def test_list_profiles_for_domain(self, home):
        """list_profiles_for_domain returns profile/confidence tuples."""
        cm = _matrix(home)
        profiles = cm.list_profiles_for_domain("code-review")
        assert len(profiles) > 0
        for p in profiles:
            assert isinstance(p, tuple)
            assert len(p) == 2
            assert isinstance(p[0], str)
            assert isinstance(p[1], float)

    def test_match_result_has_candidates(self, home):
        """MatchResult includes ranked candidates list."""
        cm = _matrix(home)
        result = cm.match_step("创建飞书 Bot")
        assert result is not None
        assert isinstance(result, MatchResult)
        assert len(result.candidates) >= 1
        assert result.candidates[0][0] == result.profile_id


class TestDeclarationsComeFromConfig:
    """声明只从 ``profile.yaml`` 读（设计 §5.4）."""

    def test_declared_domains_are_profiled_declared(self, home):
        """YAML 声明的域以 ``profile_declared`` 进矩阵，置信度 0.9."""
        _matrix(home)
        rows = _index_rows(
            home,
            "SELECT domain, confidence FROM capability_matrix "
            "WHERE profile_id = ? AND source = 'profile_declared' ORDER BY domain",
            ("agent-b",),
        )
        assert [r[0] for r in rows] == ["architecture-design", "process-design"]
        assert all(r[1] == pytest.approx(0.9) for r in rows)

    def test_index_column_is_not_the_declaration_source(self, home):
        """索引列写的是旧值 ⇒ **不影响**答案（真源是配置，不是投影）."""
        home_index = home / "data" / "memory.db"
        conn = sqlite3.connect(str(home_index))
        conn.execute(
            "UPDATE profile_registry SET capability_domains = ? WHERE id = ?",
            ('["stale-index-domain"]', "agent-a"),
        )
        conn.commit()
        conn.close()

        cm = _matrix(home)
        assert "stale-index-domain" not in cm.list_domains()
        declared = [p[0] for p in cm.list_profiles_for_domain("feishu-operations")]
        assert "agent-a" in declared

    def test_profile_without_declaration_yields_no_declared_entries(self, home):
        """没写 ``capabilities`` 段 ⇒ 无声明（不是「全部能力」）: 只有技能派生的条目."""
        cm = _matrix(home)
        rows = _index_rows(
            home,
            "SELECT domain FROM capability_matrix WHERE profile_id = ? AND source = ?",
            ("agent-c", "profile_declared"),
        )
        assert rows == []
        # 技能扫描仍然给得出答案
        assert any(p[0] == "agent-c" for p in cm.list_profiles_for_domain("content-creation"))

    def test_malformed_declaration_is_skipped(self, home, caplog):
        """含非字符串成员 / 非 list 的声明：跳过坏项，不崩."""
        # ① 列表里混了非字符串（YAML 的 ``- 123`` 解析成 int）
        _write_profile(
            home, "agent-a",
            domains=["feishu-operations", "123", ""],
            skills=["feishu-bot"],
        )
        with caplog.at_level(logging.WARNING):
            cm = _matrix(home)
        assert "feishu-operations" in cm.list_domains()
        assert "123" not in cm.list_domains()
        assert not any(
            row[0] == "123"
            for row in _index_rows(home, "SELECT DISTINCT domain FROM capability_matrix")
        )

        # ② 整个声明不是 list（写成逗号串）⇒ 按无声明处理，不崩
        _write_profile(home, "agent-b", domains=None, skills=[])
        profile_path = home / "profiles" / "agent-b" / "profile.yaml"
        profile_path.write_text(
            profile_path.read_text(encoding="utf-8")
            + "capabilities:\n  capability_domains: feishu-operations\n",
            encoding="utf-8",
        )
        cm2 = _matrix(home)
        declared_b = _index_rows(
            home,
            "SELECT domain FROM capability_matrix WHERE profile_id = ? AND source = ?",
            ("agent-b", "profile_declared"),
        )
        assert declared_b == []
        assert "feishu-operations" in cm2.list_domains()  # 仍来自 agent-a 的合法声明

    def test_non_identity_directories_are_not_scanned_for_declarations(self, home):
        """只有 ``device_id`` 的目录不是身份 ⇒ 不进声明扫描（也不崩）."""
        device_dir = home / "profiles" / "device-only"
        device_dir.mkdir(parents=True)
        (device_dir / "device_id").write_text("dev-1\n", encoding="utf-8")
        _matrix(home)
        assert "device-only" not in {row[0] for row in _index_rows(
            home, "SELECT DISTINCT profile_id FROM capability_matrix"
        )}


class TestWriteEntries:
    """``_write_entries``：只写 ``capability_matrix``，不写索引."""

    def test_build_does_not_write_profile_registry(self, home):
        """auto-register 已删除：``build()`` 不新增、不改写 ``profile_registry``."""
        before = _index_rows(
            home, "SELECT id, name, model, status FROM profile_registry ORDER BY id"
        )
        _write_profile(home, "agent-z", domains=["devops"], skills=["server-security"])
        cm = _matrix(home)
        after = _index_rows(
            home, "SELECT id, name, model, status FROM profile_registry ORDER BY id"
        )
        assert after == before, "build() 不应写 profile_registry（索引只有 rebuild 一个写手）"
        assert "agent-z" in cm.list_domains() or any(
            "agent-z" in pids for pids in cm.build().values()
        )

    def test_rows_given_missing_index_fail_are_skipped_with_warn(self, home, caplog):
        """索引缺行 ⇒ 跳过该 profile 的缓存行 + 汇总 WARN；``build()`` 返回值不变."""
        conn = sqlite3.connect(str(home / "data" / "memory.db"))
        conn.execute("DELETE FROM profile_registry WHERE id = ?", ("agent-a",))
        conn.commit()
        conn.close()

        cm = CapabilityMatrix(
            db_path=str(home / "data" / "memory.db"),
            profiles_dir=str(home / "profiles"),
        )
        with caplog.at_level(logging.WARNING):
            result = cm.build()

        # 返回值仍含 agent-a 的域（内存里从真源算出）
        assert "agent-a" in result.get("feishu-operations", [])
        assert "agent-a" in result.get("api-tooling", [])

        # 缓存行被跳过（FK 指向 profile_registry）
        cached = {
            row[0]
            for row in _index_rows(home, "SELECT DISTINCT profile_id FROM capability_matrix")
        }
        assert "agent-a" not in cached
        assert "agent-b" in cached

        # 一行汇总 WARN，带 profile 名与指路
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("profile_index_missing" in msg for msg in warnings), warnings
        assert any("agent-a" in msg for msg in warnings), warnings

        # 索引一行都没多出来（不重试、不写索引）
        ids = {row[0] for row in _index_rows(home, "SELECT id FROM profile_registry")}
        assert "agent-a" not in ids

    def test_manual_rows_survive_rebuild(self, home):
        """``source='manual'`` 的行不被 build() 清掉（只清派生行）."""
        conn = sqlite3.connect(str(home / "data" / "memory.db"))
        conn.execute(
            "INSERT INTO capability_matrix (domain, profile_id, confidence, source) "
            "VALUES (?, ?, ?, 'manual')",
            ("hand-curated", "agent-c", 0.4),
        )
        conn.commit()
        conn.close()

        cm = _matrix(home)
        assert ("agent-c", 0.4) in cm.list_profiles_for_domain("hand-curated")


class TestInvalidateProfile:
    def test_invalidate_removes_skill_derived_only(self, home):
        """invalidate 只清 ``skill_derived``；``profile_declared`` 保留."""
        cm = _matrix(home)
        before = [p[0] for p in cm.list_profiles_for_domain("feishu-operations")]
        assert "agent-a" in before

        cm.invalidate_profile("agent-a")

        # 声明条目保留（YAML 没变）
        assert any(p[0] == "agent-a" for p in cm.list_profiles_for_domain("feishu-operations"))
        # 技能派生条目（devops 只来自技能目录）被清掉
        assert not any(p[0] == "agent-a" for p in cm.list_profiles_for_domain("devops"))
