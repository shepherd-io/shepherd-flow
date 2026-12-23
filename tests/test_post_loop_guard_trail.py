"""引用核验的轨迹三态 + 存在性证伪 + commit SHA（GitHub #366）。

覆盖:
  - 空轨迹（``audit_trail=[]``）vs 轨迹不可得（``None``）给出**不同**结论:
    空轨迹 = 本轮确实零工具调用（可证伪）; 不可得 = 无轨迹来源（只记录）
  - 存在性-only 证伪: 带目录分量的 path / commit 0 命中即判 MISSING
    （即使轨迹不可得）; 裸文件名 / URL / command / table 不误杀
  - ``KIND_COMMIT``: 抽取（反引号 或 commit/merge/rebase 语境）、
    ``git cat-file -e <sha>^{commit}`` 验证、无仓库/仓库不明确/命令不可用
    保持不可验证（不得伪造成 MISSING）
  - ``covered_by_trail``: git 引用的短/长 SHA 前缀覆盖
  - 循环结局面带回**本轮**调用轨迹（``RunOutcome.tool_call_records``）
"""

from __future__ import annotations

import subprocess

import pytest

from shepherd.core.loop import RunOutcome, agent_loop_outcome
from shepherd.gateway.post_loop_guard import (
    KIND_COMMIT,
    KIND_PATH,
    KIND_STORY,
    GuardDecision,
    PostLoopGuard,
    Reference,
    ReferenceResolver,
    RefState,
    ViolationSeverity,
    covered_by_trail,
    extract_references,
    verify_references,
)
from shepherd.tools.registry import ToolCallRecord, ToolRegistry

_PHANTOM_PATH = "src/shepherd/gateway/__phantom_ref__.py"
_MISSING_PATH_REPLY = f"全部完成：新增了 {_PHANTOM_PATH} 并接入路由。"


def _resolver(tmp_path, *, flow_ids=()) -> ReferenceResolver:
    flow_db = tmp_path / "flow.db"
    import sqlite3

    conn = sqlite3.connect(flow_db)
    conn.execute("CREATE TABLE issues (id TEXT PRIMARY KEY, title TEXT)")
    conn.executemany("INSERT INTO issues (id) VALUES (?)", [(i,) for i in flow_ids])
    conn.commit()
    conn.close()
    return ReferenceResolver(roots=[str(tmp_path)], db_paths=[str(flow_db)])


# -- 空轨迹 vs 轨迹不可得 ----------------------------------------------------

class TestTrailAvailability:
    """轨迹不可得 与 空轨迹 必须给出不同的结论（#366 事故现场）。"""

    def test_empty_trail_blocks_a_missing_path(self, tmp_path):
        guard = PostLoopGuard(resolver=_resolver(tmp_path))
        result = guard.check(_MISSING_PATH_REPLY, None, [])
        assert result.decision is GuardDecision.RETRY
        refs = [v for v in result.violations if v.rule_id == "R5-Ref"]
        assert len(refs) == 1 and refs[0].severity == ViolationSeverity.CRITICAL
        assert "空轨迹" in refs[0].detail or "无工具调用" in refs[0].detail
        assert "轨迹不可得" not in refs[0].detail

    def test_empty_and_unavailable_trail_say_different_things(self, tmp_path):
        guard = PostLoopGuard(resolver=_resolver(tmp_path))
        empty = guard.check(_MISSING_PATH_REPLY, None, [])
        unavailable = guard.check(_MISSING_PATH_REPLY, None, None)
        detail_empty = next(
            v.detail for v in empty.violations if v.rule_id == "R5-Ref"
        )
        detail_none = next(
            v.detail for v in unavailable.violations if v.rule_id == "R5-Ref"
        )
        assert detail_empty != detail_none
        assert "轨迹不可得" in detail_none

    def test_empty_trail_story_ref_is_missing(self, tmp_path):
        """空轨迹对 story（非存在性）种类同样可证伪 => MISSING。"""
        ref = Reference(KIND_STORY, "story-dead0000")
        verdicts = verify_references(
            [ref], [], _resolver(tmp_path, flow_ids=["story-abc12345"]),
        )
        assert verdicts[0].state is RefState.MISSING


# -- commit SHA --------------------------------------------------------------

def _git_repo(path, *, message: str = "init") -> str:
    """建一个最小真实仓库并返回 HEAD 的完整 SHA（离线、显式 author）。"""
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        [
            "git", "-C", str(path),
            "-c", "user.email=test@example.invalid",
            "-c", "user.name=tester",
            "-c", "commit.gpgsign=false",
            "commit", "-q", "--allow-empty", "-m", message,
        ],
        check=True,
    )
    proc = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


def _commit_resolver(tmp_path, repos=()) -> ReferenceResolver:
    return ReferenceResolver(
        roots=[str(p) for p in repos] or [str(tmp_path)],
        db_paths=[str(tmp_path / "none.db")],
    )


class TestCommitExtraction:
    """commit SHA 抽取: 认得出, 且不误报（UUID / 数字 / 普通 hex）。"""

    def test_backticked_short_sha_is_extracted(self):
        refs = extract_references("本地提交为 `eb4c208`。")
        assert Reference(KIND_COMMIT, "eb4c208") in refs

    def test_full_sha_in_commit_context_is_extracted_without_backticks(self):
        full = "eb4c208" + "0" * 33
        refs = extract_references(f"已 merge 到 main，commit {full}。")
        assert Reference(KIND_COMMIT, full) in refs

    def test_bare_hex_without_commit_context_is_not_extracted(self):
        refs = extract_references("校验和 1a2b3c4d 已记录在日志里。")
        assert all(r.kind != KIND_COMMIT for r in refs)

    def test_uuid_is_not_a_commit(self):
        text = "会话 9bb52bbc-6f0e-4d5b-9d5a-1234567890ab 已归档。"
        assert all(r.kind != KIND_COMMIT for r in extract_references(text))

    def test_plain_number_is_not_a_commit(self):
        text = "提交 `1234567890` 次，见 commit 1234567890。"
        assert all(r.kind != KIND_COMMIT for r in extract_references(text))

    def test_english_words_made_of_hex_letters_are_not_commits(self):
        """facade / defaced 全是 a-f 字母: 靠「含数字」这条挡住。"""
        text = "commit the facade and defaced badges (`facade`, `defaced`)."
        assert all(r.kind != KIND_COMMIT for r in extract_references(text))

    def test_task_and_story_ids_are_not_commits(self):
        text = "任务 `t_abc12345` 与需求 `story-abc12345` 都在 commit 语境里。"
        commits = [r.value for r in extract_references(text) if r.kind == KIND_COMMIT]
        assert "abc12345" not in commits

    def test_sha256_length_hex_is_not_a_commit(self):
        digest = "a1b2c3d4" + "0" * 56
        assert all(
            r.kind != KIND_COMMIT
            for r in extract_references(f"commit 摘要 {digest}")
        )


class TestCommitVerification:
    """commit 引用核验: 真实通过 / 编造被拦 / 无仓库不误判。"""

    def test_real_commit_passes(self, tmp_path):
        repo = tmp_path / "repo"
        sha = _git_repo(repo)
        guard = PostLoopGuard(resolver=_commit_resolver(tmp_path, repos=[repo]))
        result = guard.check(f"已 rebase 并合入 main，本地提交为 `{sha[:7]}`。", None, [])
        assert result.decision is GuardDecision.PASS
        assert [v for v in result.violations if v.rule_id == "R5-Ref"] == []

    def test_real_commit_full_sha_passes(self, tmp_path):
        repo = tmp_path / "repo"
        sha = _git_repo(repo)
        verdicts = verify_references(
            [Reference(KIND_COMMIT, sha)], [],
            _commit_resolver(tmp_path, repos=[repo]),
        )
        assert verdicts[0].state is RefState.RESOLVABLE

    def test_fabricated_short_sha_blocks(self, tmp_path):
        repo = tmp_path / "repo"
        _git_repo(repo)
        guard = PostLoopGuard(resolver=_commit_resolver(tmp_path, repos=[repo]))
        result = guard.check("四个分支都已合入 main，本地提交为 `deadbe1`。", None, [])
        assert result.decision is GuardDecision.RETRY
        refs = [v for v in result.violations if v.rule_id == "R5-Ref"]
        assert len(refs) == 1
        assert refs[0].severity == ViolationSeverity.CRITICAL
        assert refs[0].evidence == "deadbe1"
        assert refs[0].tool_name == "terminal"

    def test_fabricated_full_sha_in_context_blocks_without_trail(self, tmp_path):
        repo = tmp_path / "repo"
        _git_repo(repo)
        fake = "deadbeef" + "0" * 32
        guard = PostLoopGuard(resolver=_commit_resolver(tmp_path, repos=[repo]))
        result = guard.check(f"已 merge，commit {fake}。", None, None)
        assert result.decision is GuardDecision.RETRY

    def test_no_repo_is_unverifiable_not_missing(self, tmp_path):
        """无仓库 => 不可验证（不得伪造成 MISSING）。"""
        guard = PostLoopGuard(resolver=_commit_resolver(tmp_path))
        result = guard.check("本地提交为 `deadbe1`。", None, [])
        assert result.decision is GuardDecision.PASS
        assert [v for v in result.violations if v.rule_id == "R5-Ref"] == []

    def test_ambiguous_repos_are_unverifiable_not_missing(self, tmp_path):
        """仓库不明确（多个）=> 不可验证, 不猜。"""
        repo_a, repo_b = tmp_path / "a", tmp_path / "b"
        _git_repo(repo_a)
        _git_repo(repo_b)
        resolver = _commit_resolver(tmp_path, repos=[repo_a, repo_b])
        assert resolver.resolve_commit("deadbe1") is None
        verdicts = verify_references([Reference(KIND_COMMIT, "deadbe1")], [], resolver)
        assert verdicts[0].state is RefState.UNVERIFIABLE

    def test_git_unavailable_is_unverifiable_not_missing(self, tmp_path, monkeypatch):
        """git 命令不可用 => 不可判定（不得伪造成 MISSING）。"""
        repo = tmp_path / "repo"
        _git_repo(repo)
        resolver = _commit_resolver(tmp_path, repos=[repo])
        resolver._commit_repos_cache = [str(repo)]
        real_run = subprocess.run

        def _boom(args, *a, **kw):
            if "cat-file" in args:
                raise FileNotFoundError("git: command not found")
            return real_run(args, *a, **kw)

        monkeypatch.setattr("shepherd.gateway.post_loop_guard.subprocess.run", _boom)
        assert resolver.resolve_commit("deadbe1") is None

    def test_commit_ref_with_trail_coverage_is_in_trail(self, tmp_path):
        """轨迹覆盖优先: terminal 的 git 操作提到该 SHA => IN_TRAIL。"""
        repo = tmp_path / "repo"
        _git_repo(repo)
        trail = [
            ToolCallRecord(
                tool_name="terminal", success=True,
                input={"command": "git commit -m 'x'"},
                result="[main (root-commit) eb4c208] x",
            ),
        ]
        verdicts = verify_references(
            [Reference(KIND_COMMIT, "eb4c208")], trail,
            _commit_resolver(tmp_path, repos=[repo]),
        )
        assert verdicts[0].state is RefState.IN_TRAIL


class TestCoveredByTrailCommit:
    """covered_by_trail 对 git 引用的覆盖关系（短/长 SHA 前缀）。"""

    def test_short_sha_in_reply_matches_full_sha_in_trail(self):
        full = "eb4c208" + "1" * 33
        blob = f"terminal\ngit commit -m x\n[main {full}] x"
        assert covered_by_trail(Reference(KIND_COMMIT, "eb4c208"), blob) is True

    def test_full_sha_in_reply_matches_short_sha_in_trail(self):
        full = "eb4c208" + "1" * 33
        blob = "terminal\ngit log --oneline\neb4c208 update"
        assert covered_by_trail(Reference(KIND_COMMIT, full), blob) is True

    def test_unrelated_trail_does_not_cover(self):
        blob = "terminal\npytest -q\n23 passed"
        assert covered_by_trail(Reference(KIND_COMMIT, "eb4c208"), blob) is False

    def test_non_commit_refs_keep_plain_substring_semantics(self):
        assert covered_by_trail(Reference(KIND_PATH, "docs/x.md"), "wrote docs/x.md ok")
        assert not covered_by_trail(Reference(KIND_PATH, "docs/x.md"), "nothing here")


# -- 循环结局面带回本轮调用轨迹 ---------------------------------------------

class TestLoopOutcomeTrail:
    """循环把本轮的调用轨迹带回结局面（标准执行也能拿到 trail）。"""

    @pytest.mark.asyncio
    async def test_loop_outcome_carries_this_runs_tool_call_records(self, monkeypatch):
        from unittest.mock import AsyncMock

        from tool_fixtures import probe_tool

        registry = ToolRegistry()

        async def _echo(text: str = "") -> str:
            return f"echo: {text}"

        registry.register(probe_tool("echo", _echo))

        responses = [
            {
                "content": "",
                "tool_calls": [{"id": "t1", "name": "echo", "input": {"text": "hi"}}],
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "finish_reason": "tool_calls",
            },
            {
                "content": "完成。",
                "tool_calls": [],
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "finish_reason": "end_turn",
            },
        ]
        llm = AsyncMock()
        llm.chat = AsyncMock(side_effect=responses)
        with monkeypatch.context() as m:
            m.setattr("shepherd.core.loop.LLM.from_merged_config", lambda *a, **k: llm)
            outcome = await agent_loop_outcome(
                "go", {"model": "test-model", "base_url": "http://localhost", "max_turns": 4},
                registry=registry,
            )
        assert isinstance(outcome, RunOutcome)
        assert outcome.tool_call_records is not None
        assert [r.tool_name for r in outcome.tool_call_records] == ["echo"]

    @pytest.mark.asyncio
    async def test_zero_tool_calls_yields_empty_trail_not_none(self, monkeypatch):
        from unittest.mock import AsyncMock

        registry = ToolRegistry()
        llm = AsyncMock()
        llm.chat = AsyncMock(return_value={
            "content": "没有调用任何工具。",
            "tool_calls": [],
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "finish_reason": "end_turn",
        })
        with monkeypatch.context() as m:
            m.setattr("shepherd.core.loop.LLM.from_merged_config", lambda *a, **k: llm)
            outcome = await agent_loop_outcome(
                "go", {"model": "test-model", "base_url": "http://localhost", "max_turns": 4},
                registry=registry,
            )
        assert outcome.tool_call_records == []

    def test_run_outcome_defaults_to_none_trail(self):
        """旧签名 / 注入替身 => 轨迹不可得（None），与「零调用」（[]）区分。"""
        assert RunOutcome(text="hi").tool_call_records is None

    @pytest.mark.asyncio
    async def test_trail_is_sliced_to_this_run_only(self, monkeypatch):
        """注册表跨 run 复用时, 上一轮的调用不得成为这一轮的「有对应痕迹」。"""
        from unittest.mock import AsyncMock

        from tool_fixtures import probe_tool

        registry = ToolRegistry()

        async def _echo(text: str = "") -> str:
            return f"echo: {text}"

        registry.register(probe_tool("echo", _echo))
        registry.get_tool_call_records().append(
            ToolCallRecord(tool_name="echo", success=True, result="prev-run", input={}),
        )
        llm = AsyncMock()
        llm.chat = AsyncMock(return_value={
            "content": "完成。",
            "tool_calls": [],
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "finish_reason": "end_turn",
        })
        with monkeypatch.context() as m:
            m.setattr("shepherd.core.loop.LLM.from_merged_config", lambda *a, **k: llm)
            outcome = await agent_loop_outcome(
                "go", {"model": "test-model", "base_url": "http://localhost", "max_turns": 4},
                registry=registry,
            )
        assert outcome.tool_call_records == [], "上一轮的记录不得带进本轮"
