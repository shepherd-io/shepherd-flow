"""git 只读工具 · 验收单测（设计 docs/design/terminal-alternatives.md §4.3 / §8.4）

覆盖的面（逐条对 §8.4）：

  1. ``action`` enum 恰好六值；写动作（add / commit / push / checkout / reset / stash /
     worktree …）传进 ⇒ 被拒（未知枚举 / 非法动作）
  2. argv 断言：无 shell；``ref="--output=/tmp/x"`` / ``ref="-c x"`` /
     ``path="--upload-pack=…"`` / ``path`` 含换行 ⇒ 执行前拒
  3. 固定 argv 前缀（``--no-pager --literal-pathspecs --no-optional-locks
     -c core.fsmonitor=false -c core.quotepath=false -c diff.external=``；
     diff / show 另带 ``--no-ext-diff --no-textconv``）
  4. 只读不变量：六个动作前后 ``git status --porcelain`` 与工作树文件摘要一致；
     ``.git/index`` 的 mtime 不变（``--no-optional-locks``）
  5. 非仓库目录 ⇒ ``Error: git … (exit 128)``；``log --limit 201`` 拒绝；超长输出被
     ``GIT_MAX_OUTPUT_BYTES`` 截断并带尾标；超时（假 git 脚本 sleep）⇒ 超时文案
  6. ``repo`` 省略时走 ``project_context.resolve_paths``（别名 / 未绑定时 cwd）
  7. 策略：六动作全 ``read_only``；``approval_tools()`` 不含 ``git``；``summary_turn`` 放行
  8. 并发分类器 / 图标 / 语言包 / 默认可见性 / registry 执行
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import project_context as pctx
from shepherd.flow import projects as P
from shepherd.tools import tool_limits
from shepherd.tools.concurrency import git_is_concurrency_safe

#: ``from shepherd.tools import git`` 拿到的是**工具定义 dict** ⇒ 按模块路径 import
GT = importlib.import_module("shepherd.tools.git_tool")
GT_TOOL = GT.git_tool

_ACTIONS = ["status", "log", "diff", "show", "branch_list", "rev_parse"]
_WRITE_ACTIONS = [
    "add", "commit", "push", "pull", "fetch", "checkout", "switch", "reset",
    "rebase", "merge", "stash", "worktree", "apply", "clean", "restore",
    "rm", "mv", "tag", "config", "remote",
]


# ── helpers ──────────────────────────────────────────────────────────────

def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    """用真 git 铺测试仓库（独立于被测工具）· set up the fixture with the real git."""
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "LC_ALL": "C.UTF-8",
    }
    return subprocess.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True, env=env
    )


def _write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)
    return path


def _digest_tree(root: Path) -> dict[str, str]:
    """工作树文件摘要（排除 .git）· working-tree file digests, .git excluded."""
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if ".git" in path.relative_to(root).parts:
            continue
        if path.is_file():
            out[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def _make_repo(root: Path) -> Path:
    """两提交 + 一个已暂存新文件 + 一个未暂存改动 · deterministic fixture repo."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "tester@example.com")
    _git(root, "config", "user.name", "Tester")
    _write(root / "a.txt", "line1\nline2\nline3\n")
    _write(root / "b.txt", "b\n")
    _git(root, "add", "a.txt", "b.txt")
    _git(root, "commit", "-q", "-m", "first commit")
    _write(root / "a.txt", "line1\nchanged\nline3\n")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "second commit")
    _write(root / "c.txt", "staged c\n")
    _git(root, "add", "c.txt")
    _write(root / "a.txt", "line1\nchanged again\nline3\n")
    return root


def _argv_for(action: str, **kw):
    norm = GT._normalise_params(
        action,
        kw.get("short"),
        kw.get("limit"),
        kw.get("ref"),
        kw.get("stat"),
        kw.get("staged"),
        kw.get("range"),
        kw.get("path"),
        kw.get("context"),
        kw.get("all"),
        kw.get("verbose"),
        kw.get("timeout"),
    )
    assert not isinstance(norm, str), norm
    return GT._build_argv(action, norm)


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def scratch_home(tmp_path, monkeypatch):
    """未绑定 Project 的干净环境（不读真实库 / 不写真实审计库）."""
    monkeypatch.delenv("SHEPHERD_STORY_ID", raising=False)
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit.db"))
    pctx.set_story_id_provider(None)
    yield
    pctx.set_story_id_provider(None)


@pytest.fixture
def repo(tmp_path, scratch_home):
    """独立临时 git 仓库（进程 cwd 在仓库外）."""
    work = tmp_path / "cwd"
    work.mkdir()
    os.chdir(work)
    r = _make_repo(tmp_path / "repo")
    yield r
    os.chdir(Path(__file__).resolve().parent)


# ══════════════════════════════════════════════════════════════════════
# ① action enum + 写动作拒绝
# ══════════════════════════════════════════════════════════════════════

class TestActionSurface:
    def test_action_enum_is_exactly_the_six_read_only_values(self):
        props = GT_TOOL["input_schema"]["properties"]
        assert props["action"]["enum"] == _ACTIONS
        assert GT_TOOL["input_schema"]["required"] == ["action"]
        assert GT._ACTIONS == tuple(_ACTIONS)

    @pytest.mark.parametrize("write_action", _WRITE_ACTIONS)
    def test_every_write_action_is_not_exposed_and_is_refused(self, write_action, repo):
        assert write_action not in _ACTIONS
        text = _run(GT.git(action=write_action, repo=str(repo)))
        assert text.startswith("Error:")
        assert "本条未执行" in text
        assert "invalid 'action'" in text

    def test_write_actions_are_refused_through_the_registry(self, repo):
        from shepherd.core.loop import _build_registry

        registry = _build_registry()
        for write_action in ("add", "commit", "push", "checkout", "reset", "stash", "worktree"):
            text = _run(registry.execute("git", {"action": write_action, "repo": str(repo)}))
            assert text.startswith("Error:"), f"{write_action} => {text[:80]}"
            assert "本条未执行" in text

    def test_missing_action_is_refused(self, repo):
        text = _run(GT.git(repo=str(repo)))
        assert text.startswith("Error:")
        assert "本条未执行" in text


# ══════════════════════════════════════════════════════════════════════
# ② 参数硬化（注入 / 危险选项 / 越界）—— 全部执行前拒
# ══════════════════════════════════════════════════════════════════════

class TestHardening:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"ref": "--output=/tmp/x"},
            {"ref": "-c x"},
            {"ref": "-c"},
            {"ref": "HEAD; rm -rf /"},
            {"ref": "a b"},
            {"ref": "HEAD\n--upload-pack=x"},
            {"ref": "x" * 201},
            {"range": "--output=/tmp/x"},
            {"range": "main"},
            {"range": "a\n..b"},
            {"path": "--upload-pack=/bin/sh"},
            {"path": "-p"},
            {"path": "a\nb"},
            {"path": "a\rb"},
            {"path": "a\x00b"},
            {"path": "p" * 501},
        ],
    )
    def test_injection_shapes_are_refused_before_execution(self, repo, kwargs):
        action = "diff" if "range" in kwargs else ("show" if "path" in kwargs or "ref" in kwargs else "diff")
        text = _run(GT.git(action=action, repo=str(repo), **kwargs))
        assert text.startswith("Error:"), f"{kwargs} => {text[:120]}"
        assert "本条未执行" in text

    def test_injection_shapes_never_run_git(self, repo, monkeypatch):
        calls: list[tuple] = []

        async def fake_exec(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("git must not be executed for an invalid call")

        monkeypatch.setattr(GT.asyncio, "create_subprocess_exec", fake_exec)
        text = _run(GT.git(action="show", repo=str(repo), ref="--output=/tmp/x"))
        assert text.startswith("Error:")
        assert calls == []

    @pytest.mark.parametrize(
        "kwargs,needle",
        [
            ({"limit": 201}, "limit"),
            ({"limit": 0}, "limit"),
            ({"limit": True}, "limit"),
            ({"limit": "many"}, "limit"),
            ({"context": 11}, "context"),
            ({"context": -1}, "context"),
            ({"timeout": 61}, "timeout"),
            ({"timeout": 0}, "timeout"),
            ({"short": "maybe"}, "short"),
            ({"stat": "maybe"}, "stat"),
            ({"staged": "maybe"}, "staged"),
            ({"all": "maybe"}, "all"),
            ({"verbose": "maybe"}, "verbose"),
        ],
    )
    def test_numeric_and_bool_bounds_are_refused_up_front(self, repo, kwargs, needle):
        action = "diff" if "context" in kwargs else "log"
        text = _run(GT.git(action=action, repo=str(repo), **kwargs))
        assert text.startswith("Error:")
        assert needle in text
        assert "本条未执行" in text

    def test_no_shell_in_source_or_subprocess_call(self, repo, monkeypatch):
        src = Path(GT.__file__).read_text(encoding="utf-8")
        assert "shell=True" not in src

        captured: dict = {}

        class _FakeProc:
            returncode = 0

            async def communicate(self):
                return b"ok\n", b""

        async def fake_exec(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return _FakeProc()

        monkeypatch.setattr(GT.asyncio, "create_subprocess_exec", fake_exec)
        text = _run(GT.git(action="status", repo=str(repo)))
        assert "repo:" in text
        assert isinstance(captured["args"], tuple)
        assert "shell" not in captured["kwargs"]
        # argv 数组：第一个是 git 可执行文件，后面全是独立 argv 元素
        assert all(isinstance(a, str) for a in captured["args"])


# ══════════════════════════════════════════════════════════════════════
# ③ argv 前缀与各动作 argv
# ══════════════════════════════════════════════════════════════════════

class TestArgv:
    def test_global_prefix_is_fixed_and_not_model_controlled(self):
        argv = _argv_for("status")
        for token in (
            "--no-pager",
            "--literal-pathspecs",
            "--no-optional-locks",
            "core.fsmonitor=false",
            "core.quotepath=false",
            "diff.external=",
        ):
            assert token in argv, f"missing {token} in {argv}"
        # -c 成对出现
        for i, tok in enumerate(argv):
            if tok == "-c":
                assert i + 1 < len(argv) and "=" in argv[i + 1]
        assert argv.index("--no-pager") < argv.index("status")

    @pytest.mark.parametrize("action", ["diff", "show"])
    def test_diff_family_carries_no_ext_diff_and_no_textconv_after_subcommand(self, action):
        argv = _argv_for(action)
        assert "--no-ext-diff" in argv
        assert "--no-textconv" in argv
        # 这两个是 diff 系选项：必须在子命令之后（放前面 git 报 unknown option）
        sub = argv.index(action)
        assert argv.index("--no-ext-diff") > sub
        assert argv.index("--no-textconv") > sub

    @pytest.mark.parametrize("action", ["status", "log", "branch_list", "rev_parse"])
    def test_non_diff_actions_do_not_carry_diff_only_options(self, action):
        argv = _argv_for(action)
        assert "--no-ext-diff" not in argv
        assert "--no-textconv" not in argv

    def test_status_default_argv(self):
        assert _argv_for("status")[-3:] == ["status", "--short", "--branch"]
        assert _argv_for("status", short=False)[-1] == "status"

    def test_log_argv_format_limit_stat_and_ref(self):
        argv = _argv_for("log", limit=5, ref="HEAD~1", stat=True)
        assert argv[argv.index("log") + 1:] == [
            "-n", "5", "--date=short", "--format=%h %ad %an %s", "--stat", "HEAD~1",
        ]

    def test_diff_argv_staged_range_context_stat_and_path_after_double_dash(self):
        argv = _argv_for("diff", staged=True, range="HEAD~1..HEAD", context=5, stat=True, path="a.txt")
        sub = argv.index("diff")
        tail = argv[sub + 1:]
        assert tail == [
            "--no-ext-diff", "--no-textconv", "-U5", "--stat", "--cached",
            "HEAD~1..HEAD", "--", "a.txt",
        ]

    def test_diff_default_context_is_three(self):
        argv = _argv_for("diff")
        assert "-U3" in argv
        assert "--cached" not in argv

    def test_show_argv_defaults_and_path_after_double_dash(self):
        argv = _argv_for("show", path="a.txt")
        sub = argv.index("show")
        assert argv[sub + 1:] == ["--no-ext-diff", "--no-textconv", "HEAD", "--", "a.txt"]

    def test_branch_list_argv(self):
        assert _argv_for("branch_list")[-2:] == ["branch", "--list"]
        assert _argv_for("branch_list", all=True, verbose=True)[-4:] == ["branch", "--list", "-a", "-v"]

    def test_rev_parse_argv(self):
        assert _argv_for("rev_parse")[-2:] == ["rev-parse", "HEAD"]
        assert _argv_for("rev_parse", short=True, ref="main")[-3:] == ["rev-parse", "--short", "main"]


# ══════════════════════════════════════════════════════════════════════
# ④ 真仓库实跑：六动作 + 只读不变量
# ══════════════════════════════════════════════════════════════════════

class TestRealRepo:
    def test_all_six_actions_succeed_and_render_header(self, repo):
        out = _run(GT.git(action="status", repo=str(repo)))
        assert out.startswith("repo: ")
        assert "git status" in out.splitlines()[0]
        assert "short=yes" in out.splitlines()[0]
        assert "c.txt" in out  # staged new file shows up

        log = _run(GT.git(action="log", repo=str(repo), limit=5))
        assert "first commit" in log and "second commit" in log
        assert "limit=5" in log.splitlines()[0]

        diff = _run(GT.git(action="diff", repo=str(repo)))
        assert "changed again" in diff
        assert "staged c" not in diff  # unstaged diff only

        staged_diff = _run(GT.git(action="diff", repo=str(repo), staged=True))
        assert "staged c" in staged_diff
        assert "changed again" not in staged_diff

        show = _run(GT.git(action="show", repo=str(repo), ref="HEAD", stat=True))
        assert "second commit" in show
        assert "stat" in show.splitlines()[0]

        branches = _run(GT.git(action="branch_list", repo=str(repo), verbose=True))
        assert "main" in branches

        sha = _run(GT.git(action="rev_parse", repo=str(repo)))
        assert len(sha.splitlines()[-1].strip()) >= 40

        short_sha = _run(GT.git(action="rev_parse", repo=str(repo), short=True))
        short_val = short_sha.splitlines()[-1].strip()
        assert 4 <= len(short_val) < 40

    def test_read_only_invariant_status_log_diff_show_branch_revparse(self, repo):
        pre_porcelain = _git(repo, "status", "--porcelain").stdout
        pre_digests = _digest_tree(repo)
        index = repo / ".git" / "index"
        pre_index_mtime = os.stat(index).st_mtime_ns
        pre_index_digest = hashlib.sha256(index.read_bytes()).hexdigest()

        for action in _ACTIONS:
            out = _run(GT.git(action=action, repo=str(repo)))
            assert not out.startswith("Error:"), f"{action} => {out[:200]}"

        assert os.stat(index).st_mtime_ns == pre_index_mtime
        assert hashlib.sha256(index.read_bytes()).hexdigest() == pre_index_digest
        assert _digest_tree(repo) == pre_digests
        assert _git(repo, "status", "--porcelain").stdout == pre_porcelain

    def test_clean_repo_status_is_empty_and_noted(self, tmp_path, scratch_home):
        clean = tmp_path / "clean"
        clean.mkdir()
        _git(clean, "init", "-q", "-b", "main")
        _git(clean, "config", "user.email", "tester@example.com")
        _git(clean, "config", "user.name", "Tester")
        _write(clean / "f.txt", "x\n")
        _git(clean, "add", "f.txt")
        _git(clean, "commit", "-q", "-m", "init")
        text = _run(GT.git(action="branch_list", repo=str(clean), all=True))
        # branch --list 有输出；log 之外的空输出走 "(no output)"
        assert "main" in text
        empty_repo = tmp_path / "empty"
        empty_repo.mkdir()
        _git(empty_repo, "init", "-q", "-b", "main")
        empty_branches = _run(GT.git(action="branch_list", repo=str(empty_repo)))
        assert "(no output)" in empty_branches


# ══════════════════════════════════════════════════════════════════════
# ⑤ 失败路径：非仓库 / 越界 / 输出上限 / 超时 / git 缺失
# ══════════════════════════════════════════════════════════════════════

class TestFailures:
    def test_non_repository_directory_reports_exit_128(self, tmp_path, scratch_home):
        plain = tmp_path / "not_a_repo"
        plain.mkdir()
        text = _run(GT.git(action="status", repo=str(plain)))
        assert text.startswith("Error: git status failed (exit 128):")
        assert "not a git repository" in text

    def test_missing_repo_directory(self, tmp_path, scratch_home):
        text = _run(GT.git(action="status", repo=str(tmp_path / "nope")))
        assert text.startswith("Error: no such directory")
        assert "本条未执行" not in text

    def test_repo_pointing_at_a_file(self, tmp_path, scratch_home):
        f = _write(tmp_path / "afile.txt", "x")
        text = _run(GT.git(action="status", repo=str(f)))
        assert text.startswith("Error: not a directory")

    def test_oversized_output_is_capped_with_tail_note(self, tmp_path, scratch_home, monkeypatch):
        r = tmp_path / "big"
        r.mkdir()
        _git(r, "init", "-q", "-b", "main")
        _git(r, "config", "user.email", "tester@example.com")
        _git(r, "config", "user.name", "Tester")
        _write(r / "f.txt", "x\n")
        _git(r, "add", "f.txt")
        for i in range(8):
            _git(r, "commit", "-q", "--allow-empty", "-m", f"commit {i} " + ("x" * 80))
        monkeypatch.setattr(tool_limits, "GIT_MAX_OUTPUT_BYTES", 700)
        text = _run(GT.git(action="log", repo=str(r), limit=100))
        assert "✂️" in text
        assert "output capped at max_bytes" in text
        assert len(text.encode("utf-8")) <= 700

    def test_timeout_returns_timeout_error(self, repo, tmp_path, monkeypatch):
        fake_bin = tmp_path / "fakebin"
        fake_bin.mkdir()
        fake_git = fake_bin / "git"
        fake_git.write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
        fake_git.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        text = _run(GT.git(action="status", repo=str(repo), timeout=1))
        assert text == "Error: git timed out after 1s"

    def test_missing_git_binary(self, repo, tmp_path, monkeypatch):
        empty = tmp_path / "emptybin"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        text = _run(GT.git(action="status", repo=str(repo)))
        assert text == "Error: git is not installed"

    def test_bad_ref_fails_with_stderr_tail(self, repo):
        text = _run(GT.git(action="show", repo=str(repo), ref="no-such-ref"))
        assert text.startswith("Error: git show failed (exit ")
        assert "no-such-ref" in text


# ══════════════════════════════════════════════════════════════════════
# ⑥ 项目上下文：repo 省略 / 别名 / 越界标注 / 未绑定 cwd
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture
def bound_project(tmp_path, monkeypatch):
    """Story 绑定一个双路径项目（与 tests/test_list_dir.py 同一套夹具口径）."""
    flow_path = str(tmp_path / "flow-m4.db")
    for mod_name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "DB_PATH", flow_path)
            monkeypatch.setattr(mod, "FLOW_DB_PATH", flow_path)
    flow_db.ensure_schema()
    _c = sqlite3.connect(flow_path)
    try:
        _c.execute(
            "CREATE TABLE IF NOT EXISTS accounts (uid TEXT PRIMARY KEY,"
            " kind TEXT NOT NULL DEFAULT 'human',"
            " status TEXT NOT NULL DEFAULT 'active',"
            " owner_uid TEXT NOT NULL DEFAULT '',"
            " authz_epoch INTEGER NOT NULL DEFAULT 0)"
        )
        _c.execute("INSERT OR REPLACE INTO accounts (uid, kind) VALUES ('human', 'human')")
        _c.commit()
    finally:
        _c.close()

    monkeypatch.delenv("SHEPHERD_STORY_ID", raising=False)
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit.db"))
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(ws))
    monkeypatch.chdir(ws)

    proj_root = tmp_path / "proj"
    flow_dir = proj_root / "flow"
    flute_dir = proj_root / "flute"
    _make_repo(flow_dir)
    _make_repo(flute_dir)
    outside = tmp_path / "outside"
    _make_repo(outside)

    story = flow_db.create_story("git 验收用例", assignee="agent-a")
    P.create_project("shepherd", created_by="human", project_key="SHPR")
    P.add_path("shepherd", str(flow_dir), name="flow", role="primary")
    P.add_path("shepherd", str(flute_dir), name="flute", role="secondary")
    P.bind_story(story.id, "shepherd", bound_by="human", source="manual")
    pctx.set_story_id_provider(lambda: story.id)

    yield SimpleNamespace(
        tmp=tmp_path, ws=ws, flow=flow_dir, flute=flute_dir, outside=outside, story=story
    )
    pctx.set_story_id_provider(None)


class TestProjectContext:
    def test_omitted_repo_falls_back_to_project_primary(self, bound_project):
        text = _run(GT.git(action="status"))
        assert "repo: " in text
        assert "c.txt" in text  # primary 仓库的工作树改动

    def test_alias_resolves_and_is_annotated(self, bound_project):
        text = _run(GT.git(action="status", repo="@flute"))
        assert "alias resolved" in text and "@flute" in text
        assert "c.txt" in text

    def test_unknown_alias_is_annotated_not_silently_swallowed(self, bound_project):
        text = _run(GT.git(action="status", repo="@nope"))
        assert "未知路径别名" in text
        assert "@nope" in text

    def test_out_of_scope_is_inspected_and_marked_not_refused(self, bound_project):
        text = _run(GT.git(action="status", repo=str(bound_project.outside)))
        assert "c.txt" in text
        assert "超出项目路径范围" in text
        assert "已照常执行" in text

    def test_unbound_omitted_repo_uses_process_cwd(self, tmp_path, monkeypatch, scratch_home):
        work = tmp_path / "cwd_repo"
        _make_repo(work)
        monkeypatch.chdir(work)
        text = _run(GT.git(action="status"))
        assert "repo: " in text
        assert "c.txt" in text


# ══════════════════════════════════════════════════════════════════════
# ⑦ 策略声明（六动作全只读 · 无审批 · 汇总回合放行）
# ══════════════════════════════════════════════════════════════════════

class TestPolicy:
    def test_all_six_actions_are_declared_read_only_summary_turn_class_read(self):
        from shepherd.tools import tool_policy as TP

        decl = TP.declaration("git")
        assert decl is not None
        assert set(decl["actions"]) == set(_ACTIONS)
        for action, attrs in decl["actions"].items():
            assert attrs["risk"] == TP.RISK_READ_ONLY, action
            assert attrs["summary_turn"] is True, action
            assert attrs["class"] == TP.CLASS_READ, action

    def test_audit_risk_and_approval_tools(self):
        from shepherd.tools import tool_policy as TP

        for action in _ACTIONS:
            assert TP.audit_risk("git", params={"action": action}) == "read_only"
            assert TP.decide("git", params={"action": action}) == TP.ALLOW
            assert TP.decide("git", params={"action": action}, summary_turn=True) == TP.ALLOW
        assert "git" not in TP.approval_tools()
        assert TP.summary_turn_allows("git") is True
        assert TP.registration_problem(GT_TOOL) is None

    def test_validate_reports_no_git_drift(self):
        from shepherd.core.loop import _build_registry
        from shepherd.tools import tool_policy as TP

        problems = TP.validate(_build_registry().tool_defs())
        assert [p for p in problems if "git" in p] == []

    def test_schema_fields_match_limits_registry(self):
        props = GT_TOOL["input_schema"]["properties"]
        assert props["limit"]["maximum"] == tool_limits.GIT_LOG_MAX_LIMIT
        assert props["limit"]["default"] == tool_limits.GIT_LOG_DEFAULT_LIMIT
        assert props["context"]["maximum"] == tool_limits.GIT_DIFF_CONTEXT_MAX
        assert props["timeout"]["maximum"] == tool_limits.GIT_TIMEOUT_MAX
        assert props["timeout"]["default"] == tool_limits.GIT_TIMEOUT_DEFAULT
        assert props["action"]["enum"] == _ACTIONS

    def test_description_names_replaced_commands_and_write_boundary(self):
        desc = GT_TOOL["description"]
        assert desc.startswith("Read-only git inspection. Use this instead of cd <repo>")
        for needle in (
            "git status|log|diff|show|rev-parse|branch",
            "`status`", "`log`", "`diff`", "`show`", "`branch_list`", "`rev_parse`",
        ):
            assert needle in desc
        assert "Write actions" in desc and "terminal" in desc
        assert "50000" in desc or "50,000" in desc


# ══════════════════════════════════════════════════════════════════════
# ⑧ 并发 / 图标 / 语言包 / 可见性 / registry
# ══════════════════════════════════════════════════════════════════════

class TestWiring:
    def test_concurrency_classifier_accepts_valid_shape(self, tmp_path):
        assert git_is_concurrency_safe({"action": "status"}) is True
        assert git_is_concurrency_safe({
            "action": "log", "limit": 200, "ref": "HEAD~1", "stat": True, "path": "a.txt",
        }) is True
        assert git_is_concurrency_safe({"action": "diff", "staged": True, "range": "A..B",
                                        "context": 10, "timeout": 60}) is True
        assert git_is_concurrency_safe({"action": "branch_list", "all": True, "verbose": True}) is True
        assert git_is_concurrency_safe({"action": "rev_parse", "short": True, "ref": "HEAD"}) is True
        repo_dir = tmp_path / "r"
        repo_dir.mkdir()
        assert git_is_concurrency_safe({"action": "status", "repo": str(repo_dir)}) is True
        assert git_is_concurrency_safe({"action": "status", "repo": "@alias/sub"}) is True

    def test_concurrency_classifier_rejects_unknown_keys_and_bad_shapes(self, tmp_path):
        assert git_is_concurrency_safe({}) is False
        assert git_is_concurrency_safe([]) is False  # type: ignore[arg-type]
        assert git_is_concurrency_safe({"bogus": 1}) is False
        assert git_is_concurrency_safe({"action": "push"}) is False
        assert git_is_concurrency_safe({"action": "status", "repo": str(tmp_path / "missing")}) is False
        assert git_is_concurrency_safe({"action": "status", "repo": ""}) is False
        assert git_is_concurrency_safe({"action": "status", "repo": 123}) is False
        assert git_is_concurrency_safe({"action": "log", "limit": 201}) is False
        assert git_is_concurrency_safe({"action": "log", "limit": 0}) is False
        assert git_is_concurrency_safe({"action": "log", "limit": True}) is False
        assert git_is_concurrency_safe({"action": "diff", "context": 11}) is False
        assert git_is_concurrency_safe({"action": "status", "timeout": 61}) is False
        assert git_is_concurrency_safe({"action": "status", "short": "yes"}) is False
        assert git_is_concurrency_safe({"action": "show", "ref": "-x"}) is False
        assert git_is_concurrency_safe({"action": "diff", "range": "main"}) is False
        assert git_is_concurrency_safe({"action": "status", "path": "--x"}) is False
        assert git_is_concurrency_safe({"action": "status", "path": "a\nb"}) is False
        assert git_is_concurrency_safe({"action": "status", "path": 7}) is False

    def test_icon_is_registered_and_not_shared(self):
        from shepherd.gateway.status import TOOL_ICONS

        assert TOOL_ICONS["git"] == "🌿"
        assert [t for t, i in TOOL_ICONS.items() if i == "🌿"] == ["git"]

    def test_locale_label_and_six_action_previews_both_languages(self):
        from shepherd.locales import LocaleManager

        zh, en = LocaleManager("zh"), LocaleManager("en")
        assert zh.t("tool.label.git") == "版本库"
        assert en.t("tool.label.git") == "git"
        expected_zh = {
            "status": "查看状态", "log": "查看日志", "diff": "查看差异",
            "show": "查看 {ref:最新提交}", "branch_list": "查看分支",
            "rev_parse": "解析 {ref:最新提交}",
        }
        expected_en = {
            "status": "status", "log": "log", "diff": "diff",
            "show": "show {ref:HEAD}", "branch_list": "branches",
            "rev_parse": "rev-parse {ref:HEAD}",
        }
        for action in _ACTIONS:
            assert zh.t(f"tool.action.git.{action}") == expected_zh[action], action
            assert en.t(f"tool.action.git.{action}") == expected_en[action], action
            assert zh.t(f"tool.action.git.{action}") != f"tool.action.git.{action}"
            assert en.t(f"tool.action.git.{action}") != f"tool.action.git.{action}"

    def test_visible_by_default_and_removable_with_disabled_tools(self):
        from shepherd.core.loop import _apply_tool_visibility, _build_registry, resolve_tool_visibility

        cfg = {
            "model": {"default": "test-model", "base_url": "http://localhost"},
            "runtime": {"max_turns": 3},
            "capabilities": {},
        }
        registry = _apply_tool_visibility(_build_registry(), cfg, profile="probe")
        assert "git" in {s["name"] for s in registry.get_schemas()}

        off = dict(cfg, capabilities={"disabled_tools": ["git"]})
        assert "git" not in {
            s["name"] for s in _apply_tool_visibility(_build_registry(), off, profile="probe").get_schemas()
        }
        assert "git" in resolve_tool_visibility(off).disabled

    def test_handler_executes_through_registry(self, repo):
        from shepherd.core.loop import _build_registry

        registry = _build_registry()
        text = _run(registry.execute("git", {"action": "status", "repo": str(repo)}))
        assert "git status" in text and "c.txt" in text
        # 未知参数名在进入 handler 之前就被 registry 拒（不静默忽略）
        rejected = _run(registry.execute("git", {"action": "status", "bogus": 1}))
        assert "本条未执行" in rejected
        # 参数越界也走 Error 文本（记失败，不抛栈）
        refused = _run(registry.execute("git", {"action": "log", "repo": str(repo), "limit": 201}))
        assert refused.startswith("Error:") and "本条未执行" in refused
