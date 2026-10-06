"""Tests for CapabilityMatrix."""
import pytest
from shepherd.perception.capability_matrix import CapabilityMatrix, MatchResult


class TestCapabilityMatrix:
    """Integration tests for CapabilityMatrix."""

    @pytest.fixture
    def cm(self, tmp_path):
        """Build a CapabilityMatrix from isolated temp profiles (no real env dependency)."""
        profiles_dir = tmp_path / "profiles"
        # agent-a: feishu/api/server skills → feishu-operations, api-tooling, devops, code-review
        for skill in ["feishu-bot", "api-client", "server-security", "code-review"]:
            d = profiles_dir / "agent-a" / "skills" / skill
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(f"---\nname: {skill}\n---\n")
        # agent-b: design/process/code skills → architecture-design, process-design, code-review
        for skill in ["design-qa", "process-flow", "requesting-code-review"]:
            d = profiles_dir / "agent-b" / "skills" / skill
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(f"---\nname: {skill}\n---\n")
        # agent-c: promotion/content skills → content-creation
        for skill in ["promotion-article"]:
            d = profiles_dir / "agent-c" / "skills" / skill
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(f"---\nname: {skill}\n---\n")

        db_path = str(tmp_path / "memory.db")
        # Pre-create schema (mirrors production memory.db) so _write_entries works
        import sqlite3
        conn = sqlite3.connect(db_path)
        conn.executescript("""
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
        """)
        conn.commit()
        conn.close()

        m = CapabilityMatrix(db_path=db_path, profiles_dir=str(profiles_dir))
        m.build()
        return m

    def test_agent_b_domains(self, cm):
        """agent-b 能力域: [architecture-design, process-design, code-review]"""
        profiles = cm.list_profiles_for_domain("architecture-design")
        profile_ids = [p[0] for p in profiles]
        assert "agent-b" in profile_ids, f"agent-b missing from architecture-design: {profile_ids}"

        profiles = cm.list_profiles_for_domain("process-design")
        profile_ids = [p[0] for p in profiles]
        assert "agent-b" in profile_ids

        profiles = cm.list_profiles_for_domain("code-review")
        profile_ids = [p[0] for p in profiles]
        assert "agent-b" in profile_ids

    def test_agent_a_domains(self, cm):
        """agent-a 能力域: [api-tooling, feishu-operations, code-review, devops]"""
        profiles = cm.list_profiles_for_domain("api-tooling")
        profile_ids = [p[0] for p in profiles]
        assert "agent-a" in profile_ids

        profiles = cm.list_profiles_for_domain("feishu-operations")
        profile_ids = [p[0] for p in profiles]
        assert "agent-a" in profile_ids

    def test_kanban_domain_no_longer_derived(self, cm):
        """回归护栏：看板域已移除，技能扫描不再派生 ``kanban-protocol``。

        历史病灶：`kanban-*` 技能目录名被映射为能力域，使看板能力看起来
        「存在且可路由」。框架已删除看板能力（未接线的僵尸层），此断言
        防止映射被无意中加回来。
        """
        assert cm.list_profiles_for_domain("kanban-protocol") == []

    @pytest.mark.parametrize("description,expected_profile,expected_domain", [
        ("创建飞书 Bot", "agent-a", "feishu-operations"),
        ("设计架构方案", "agent-b", "architecture-design"),
        ("配置服务器安全监控", "agent-a", "devops"),
        ("写一篇宣传文章", "agent-c", "content-creation"),
    ])
    def test_match_step(self, cm, description, expected_profile, expected_domain):
        """match_step returns correct agent for known patterns."""
        result = cm.match_step(description)
        assert result is not None, f"No match for: {description}"
        assert result.profile_id == expected_profile, (
            f"Expected {expected_profile}, got {result.profile_id} for '{description}'"
        )
        assert result.domain == expected_domain, (
            f"Expected domain {expected_domain}, got {result.domain}"
        )

    def test_match_step_no_match(self, cm):
        """Unrecognized descriptions return None."""
        result = cm.match_step("xyzzy foo bar baz quux")
        assert result is None or result.confidence < 0.1

    def test_build_is_idempotent(self, cm):
        """build() can be called multiple times safely."""
        # Second build should not raise
        cm.build()
        domains = cm.list_domains()
        assert len(domains) > 0

    def test_list_domains(self, cm):
        """list_domains returns non-empty list."""
        domains = cm.list_domains()
        assert isinstance(domains, list)
        assert len(domains) > 0
        assert "feishu-operations" in domains
        assert "code-review" in domains
        assert "architecture-design" in domains

    def test_list_profiles_for_domain(self, cm):
        """list_profiles_for_domain returns profile/confidence tuples."""
        profiles = cm.list_profiles_for_domain("code-review")
        assert isinstance(profiles, list)
        assert len(profiles) > 0
        for p in profiles:
            assert isinstance(p, tuple)
            assert len(p) == 2
            assert isinstance(p[0], str)
            assert isinstance(p[1], float)

    def test_invalidate_profile(self, cm):
        """invalidate_profile removes skill_derived entries for a profile."""
        # Verify agent-a exists in the matrix via skill scanning
        profiles_before = cm.list_profiles_for_domain("feishu-operations")
        assert any(p[0] == "agent-a" for p in profiles_before)

        cm.invalidate_profile("agent-a")

        # After invalidation, skill_derived entries are removed.
        # No profile_declared entries in the isolated fixture, so agent-a should be gone.
        profiles_after = cm.list_profiles_for_domain("feishu-operations")
        assert not any(p[0] == "agent-a" for p in profiles_after)

    def test_match_result_has_candidates(self, cm):
        """MatchResult includes ranked candidates list."""
        result = cm.match_step("创建飞书 Bot")
        assert result is not None
        assert len(result.candidates) >= 1
        # First candidate should be the best match
        assert result.candidates[0][0] == result.profile_id
