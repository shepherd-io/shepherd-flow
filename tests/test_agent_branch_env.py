"""0.3.0 · S2b3 —— 分支环境配方（env recipe）/ 指纹 / 步骤执行（纯函数面）。

真源：``docs/design/agent-branches.md`` §11 + ``docs/contracts/api-v1.yaml``
（``AgentBranch.env_state`` / ``env:verify`` / ``env:cleanup``）。

覆盖判据：
1. **recipe 结构 fail closed**：版本、argv 数组（永不经 shell 字符串）、未知键、
   超时上限、敏感变量名进 allowlist ⇒ 一律 ``env_recipe_invalid``。
2. **目录解析**：未知 ref / 非本项目声明 ⇒ ``env_recipe_not_found``；坏配置不静默跳过。
3. **子进程环境**：只透传 ``PATH`` / ``HOME`` + 声明变量；未声明变量（密钥）不出现。
4. **argv 执行**：``shell=False``（``$VAR`` 不被展开）、退出码 / 超时 / 截断摘要。
5. **指纹**：确定性、含 lockfile 与「变量是否存在」（只记 bool 不记值）、worktree 缺失失败。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from shepherd.flow import agent_branch_env as env

PRJ = "prj-env-unit"


def _valid_recipe(**overrides):
    base = {
        "version": 1,
        "prepare": ["sh", "-c", "true"],
        "verify": ["sh", "-c", "true"],
        "timeout_seconds": 5,
        "env_allowlist": ["APP_MODE"],
    }
    base.update(overrides)
    return base


# ══════════════════════════════════════════════════════════════════════════
# ① recipe 结构校验
# ══════════════════════════════════════════════════════════════════════════


def test_parse_recipe_accepts_minimal_and_full():
    minimal = {"version": 1, "prepare": ["true"], "verify": ["true"], "env_allowlist": []}
    parsed = env.parse_recipe("min", minimal)
    assert parsed.ref == "min"
    assert parsed.version == 1
    assert parsed.prepare == ("true",)
    assert parsed.verify == ("true",)
    assert parsed.cleanup == ()
    assert parsed.timeout_seconds == env.DEFAULT_TIMEOUT_SECONDS
    assert parsed.env_allowlist == ()

    full = env.parse_recipe(
        "full",
        _valid_recipe(cleanup=["rm", "-f", "marker"], env_allowlist=["APP_MODE", "CI"]),
    )
    assert full.cleanup == ("rm", "-f", "marker")
    assert full.env_allowlist == ("APP_MODE", "CI")
    assert full.argv_for("prepare") == ("sh", "-c", "true")
    assert full.argv_for("cleanup") == ("rm", "-f", "marker")


@pytest.mark.parametrize(
    "raw",
    [
        "sh -c true",  # 整个 recipe 是字符串（不是对象）
        _valid_recipe(version=2),  # 不支持的版本
        _valid_recipe(version="1"),  # 字符串版本
        _valid_recipe(version=True),  # bool 不是 int
        _valid_recipe(prepare="sh -c true"),  # 字符串命令行 —— 永不经 shell
        _valid_recipe(verify=["sh", 1]),  # argv 非字符串
        _valid_recipe(prepare=[]),  # argv[0] 缺失
        _valid_recipe(verify=["", "-c", "true"]),  # 空 argv[0]
        _valid_recipe(timeout_seconds=0),  # 非正超时
        _valid_recipe(timeout_seconds=env.MAX_TIMEOUT_SECONDS + 1),
        _valid_recipe(env_allowlist=["BAD-NAME"]),
        _valid_recipe(env_allowlist=["OPENAI_API_KEY"]),  # 敏感变量名
        _valid_recipe(env_allowlist=["GITHUB_TOKEN"]),
        _valid_recipe(env_allowlist=["SHEPHERD_HOME"]),  # 框架前缀
        _valid_recipe(env_allowlist="APP_MODE"),  # 非数组
        _valid_recipe(unknown_field=1),  # 未知键
    ],
)
def test_parse_recipe_rejects_bad_structure(raw):
    with pytest.raises(env.EnvError) as exc:
        env.parse_recipe("bad", raw)
    assert exc.value.code == env.CODE_ENV_RECIPE_INVALID


# ══════════════════════════════════════════════════════════════════════════
# ② 服务端目录：按 project 解析，未知 / 坏配置 fail closed
# ══════════════════════════════════════════════════════════════════════════


def test_resolve_recipe_by_project_and_empty_ref(tmp_path):
    path = tmp_path / "recipes.json"
    path.write_text(
        json.dumps({"projects": {PRJ: {"recipes": {"py": _valid_recipe()}}}}),
        encoding="utf-8",
    )
    recipe = env.resolve_recipe(PRJ, "py", recipes_path=str(path))
    assert recipe is not None and recipe.ref == "py"
    # 空 ref ⇒ 无 recipe 分支（None）
    assert env.resolve_recipe(PRJ, "", recipes_path=str(path)) is None
    # 目录文件不存在 ⇒ 空目录（不是错误）；但声明了 ref 就查不到
    with pytest.raises(env.EnvError) as exc:
        env.resolve_recipe(PRJ, "py", recipes_path=str(tmp_path / "absent.json"))
    assert exc.value.code == env.CODE_ENV_RECIPE_NOT_FOUND


def test_resolve_recipe_rejects_other_project_and_unknown_ref(tmp_path):
    path = tmp_path / "recipes.json"
    path.write_text(
        json.dumps({"projects": {PRJ: {"recipes": {"py": _valid_recipe()}}}}),
        encoding="utf-8",
    )
    for pid, ref in ((PRJ, "nope"), ("prj-other", "py")):
        with pytest.raises(env.EnvError) as exc:
            env.resolve_recipe(pid, ref, recipes_path=str(path))
        assert exc.value.code == env.CODE_ENV_RECIPE_NOT_FOUND


@pytest.mark.parametrize(
    "document",
    [
        "not json",
        "[]",
        json.dumps({"projects": {}, "extra": 1}),
        json.dumps({"projects": []}),
        json.dumps({"projects": {PRJ: {"recipes": {"py": {"version": 1}}}}}),
    ],
)
def test_load_catalog_fails_closed_on_corrupt_config(tmp_path, document):
    path = tmp_path / "recipes.json"
    path.write_text(document, encoding="utf-8")
    with pytest.raises(env.EnvError) as exc:
        env.load_recipe_catalog(str(path))
    assert exc.value.code == env.CODE_ENV_RECIPE_INVALID


def test_default_recipes_path_honours_env_var(monkeypatch, tmp_path):
    target = str(tmp_path / "custom.json")
    monkeypatch.setenv(env.ENV_RECIPES_ENV_VAR, target)
    assert env.default_recipes_path() == target


# ══════════════════════════════════════════════════════════════════════════
# ③ 子进程环境 / 变量存在性
# ══════════════════════════════════════════════════════════════════════════


def test_build_child_env_only_passes_path_home_and_allowlisted():
    parent = {
        "PATH": "/usr/bin",
        "HOME": "/home/u",
        "APP_MODE": "ci",
        "SECRET_TOKEN": "shh",
        "EXTRA": "nope",
    }
    child = env.build_child_env(["APP_MODE", "SECRET_TOKEN", "MISSING"], parent=parent)
    assert child == {"PATH": "/usr/bin", "HOME": "/home/u", "APP_MODE": "ci"}
    assert "SECRET_TOKEN" not in child and "EXTRA" not in child
    # 直接构造 EnvRecipe 也挡得住敏感变量名（二次防线）
    assert "OPENAI_API_KEY" not in env.build_child_env(
        ["OPENAI_API_KEY"], parent={"OPENAI_API_KEY": "k"}
    )


def test_env_presence_records_booleans_only():
    presence = env.env_presence(["APP_MODE", "ABSENT"], parent={"APP_MODE": "very-secret"})
    assert presence == {"APP_MODE": True, "ABSENT": False}
    # 值绝不出现在结果里
    assert "very-secret" not in json.dumps(presence)


# ══════════════════════════════════════════════════════════════════════════
# ④ argv 执行：shell=False / 退出码 / 超时 / 输出截断
# ══════════════════════════════════════════════════════════════════════════


def _child_env(**extra: str) -> dict[str, str]:
    base = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")}
    base.update(extra)
    return base


def test_run_step_does_not_expand_shell_syntax(tmp_path):
    """``shell=False``：``$HOME`` 作为字面量传给子进程（没被 shell 展开）。"""
    script = (
        "import sys; "
        "sys.exit(0 if sys.argv[1] == '$HOME' else 7)"
    )
    plain = env.run_step(
        "verify",
        ["python3", "-c", script, "$HOME"],
        worktree=str(tmp_path),
        timeout_seconds=10,
        child_env=_child_env(HOME="/nonexistent-home-for-literal-test"),
    )
    assert plain.status == "ok", plain
    assert plain.exit_code == 0


def test_run_step_uses_allowlisted_env_and_reports_exit_code(tmp_path):
    script = "import os,sys; sys.exit(0 if os.environ.get('APP_MODE')=='ci' else 4)"
    ok = env.run_step(
        "verify",
        ["python3", "-c", script],
        worktree=str(tmp_path),
        timeout_seconds=10,
        child_env=_child_env(APP_MODE="ci"),
    )
    assert ok.status == "ok" and ok.exit_code == 0

    bad = env.run_step(
        "verify",
        ["python3", "-c", script],
        worktree=str(tmp_path),
        timeout_seconds=10,
        child_env=_child_env(),  # APP_MODE 没声明 ⇒ 子进程看不到
    )
    assert bad.status == "failed" and bad.exit_code == 4


def test_run_step_timeout_is_killed_and_reported(tmp_path):
    result = env.run_step(
        "prepare",
        ["python3", "-c", "import time; time.sleep(10)"],
        worktree=str(tmp_path),
        timeout_seconds=0.2,
        child_env=_child_env(),
    )
    assert result.status == "timeout"
    assert result.timed_out is True
    assert result.exit_code is None
    assert result.duration_ms < 5000


def test_run_step_truncates_large_output(tmp_path):
    result = env.run_step(
        "verify",
        ["python3", "-c", "print('a' * 50000)"],
        worktree=str(tmp_path),
        timeout_seconds=10,
        child_env=_child_env(),
    )
    assert result.status == "ok"
    assert result.output_truncated is True
    assert result.output_bytes > env.OUTPUT_CAP_BYTES


def test_run_step_missing_binary_is_error(tmp_path):
    result = env.run_step(
        "prepare",
        ["definitely-not-a-real-binary-xyz"],
        worktree=str(tmp_path),
        timeout_seconds=5,
        child_env=_child_env(),
    )
    assert result.status == "error"
    assert result.exit_code is None


def test_run_recipe_steps_stops_at_first_failure(tmp_path):
    marker = tmp_path / "ran-verify"
    recipe = env.parse_recipe(
        "r",
        {
            "version": 1,
            "prepare": ["python3", "-c", "import sys; sys.exit(3)"],
            "verify": [
                "python3",
                "-c",
                f"open({str(marker)!r}, 'w').write('x')",
            ],
            "env_allowlist": [],
        },
    )
    results, ok = env.run_recipe_steps(
        recipe, worktree=str(tmp_path), parent_env=dict(os.environ)
    )
    assert ok is False
    assert [item.step for item in results] == ["prepare"]
    assert results[0].status == "failed" and results[0].exit_code == 3
    assert not marker.exists()
    assert env.steps_summary(results) == "prepare=failed(exit=3)"


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 指纹
# ══════════════════════════════════════════════════════════════════════════


def _git_repo(root: Path) -> Path:
    repo = root / "wt"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
    env_vars = {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_AUTHOR_NAME": "T",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "T",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, env=env_vars)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True, env=env_vars)
    return repo


def test_compute_fingerprint_is_deterministic_and_tracks_lockfiles(tmp_path):
    repo = _git_repo(tmp_path)
    recipe = env.parse_recipe("r", _valid_recipe())

    def probe():
        return {"node": "", "python": "3.14.0"}

    first = env.compute_fingerprint(
        base_commit="abc",
        snapshot_commit="abc",
        worktree=str(repo),
        recipe=recipe,
        parent_env={"APP_MODE": "x"},
        runtime_probe=probe,
    )
    second = env.compute_fingerprint(
        base_commit="abc",
        snapshot_commit="abc",
        worktree=str(repo),
        recipe=recipe,
        parent_env={"APP_MODE": "x"},
        runtime_probe=probe,
    )
    assert first["digest"] == second["digest"]
    assert first["env_present"] == {"APP_MODE": True}
    assert first["recipe_ref"] == "r"
    assert "x" not in json.dumps(first["env_present"])

    # 加一个 lockfile ⇒ 指纹变化
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    third = env.compute_fingerprint(
        base_commit="abc",
        snapshot_commit="abc",
        worktree=str(repo),
        recipe=recipe,
        parent_env={"APP_MODE": "x"},
        runtime_probe=probe,
    )
    assert third["digest"] != first["digest"]
    assert "uv.lock" in third["lockfiles"]

    # 变量是否存在也会进指纹（值变不影响，存在性变才影响）
    absent = env.compute_fingerprint(
        base_commit="abc",
        snapshot_commit="abc",
        worktree=str(repo),
        recipe=recipe,
        parent_env={},
        runtime_probe=probe,
    )
    assert absent["digest"] != third["digest"]
    assert absent["env_present"] == {"APP_MODE": False}


def test_compute_fingerprint_requires_worktree(tmp_path):
    with pytest.raises(env.EnvError) as exc:
        env.compute_fingerprint(
            base_commit="a",
            snapshot_commit="a",
            worktree=str(tmp_path / "missing"),
            recipe=None,
        )
    assert exc.value.code == env.CODE_ENV_FINGERPRINT_FAILED


def test_fingerprint_matches_fails_closed_on_empty_stored(tmp_path):
    repo = _git_repo(tmp_path)
    computed = env.compute_fingerprint(
        base_commit="a",
        snapshot_commit="a",
        worktree=str(repo),
        recipe=None,
        runtime_probe=lambda: {"node": "", "python": "x"},
    )
    assert env.fingerprint_matches(computed, computed) is True
    assert env.fingerprint_matches({}, computed) is False
    assert env.fingerprint_matches(None, computed) is False
    assert env.fingerprint_matches({"digest": "tampered"}, computed) is False
