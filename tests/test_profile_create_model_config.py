"""`profile create` 模型配置不再写死 provider + API Key 环境变量引用校验 (#138).

钉住两件事：

1. `shepherd profile create` 接受 `--provider` / `--api-key-env`：
   - 显式传参时原样写入 `model.provider` / `model.api_key_env`；
   - 只传 `--provider` 时按合并后 providers 注册表推导 `api_key_env`
     （deepseek → SHEPHERD_API_KEY、doubao → DOUBAO_API_KEY）；
   - 不传新参数时保持既有默认（deepseek / SHEPHERD_API_KEY）；
   - 未知 provider 明确报错且不落盘。
2. `validate_config` 在 `model.api_key_env` 非空但目标环境变量未设置 / 为空时
   发 warning（`API_KEY_ENV_UNSET`），env 有值时不再误报。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import yaml

from shepherd.config_validator import API_KEY_ENV_UNSET_CODE, validate_config

REPO_ROOT = Path(__file__).resolve().parents[1]


# ── CLI 夹具 · CLI helpers ────────────────────────────────────────────


def _run_create(base: Path, *extra: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "SHEPHERD_HOME": str(base),
        "SHEPHERD_API_KEY": "",
        "DOUBAO_API_KEY": "",
    }
    return subprocess.run(
        [
            sys.executable, "-m", "shepherd.cli", "profile", "create",
            *extra, "--base-dir", str(base),
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO_ROOT),
        env=env,
        timeout=120,
    )


def _model_config(base: Path, profile_id: str) -> dict:
    path = base / "profiles" / profile_id / "profile.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))["model"]


# ── 1. CLI 参数 ──────────────────────────────────────────────────────


def test_create_with_provider_and_api_key_env_writes_both(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    proc = _run_create(
        base,
        "demo", "--name", "Demo", "--model", "doubao-seed-1.6",
        "--provider", "doubao", "--api-key-env", "DOUBAO_API_KEY",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    model = _model_config(base, "demo")
    assert model["provider"] == "doubao"
    assert model["api_key_env"] == "DOUBAO_API_KEY"
    assert model["default"] == "doubao-seed-1.6"


def test_create_without_new_flags_keeps_deepseek_defaults(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    proc = _run_create(base, "demo", "--name", "Demo", "--model", "test-model")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    model = _model_config(base, "demo")
    assert model["provider"] == "deepseek"
    assert model["api_key_env"] == "SHEPHERD_API_KEY"


def test_create_provider_only_derives_api_key_env(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    proc = _run_create(
        base,
        "demo", "--name", "Demo", "--model", "doubao-seed-1.6",
        "--provider", "doubao",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    model = _model_config(base, "demo")
    assert model["provider"] == "doubao"
    assert model["api_key_env"] == "DOUBAO_API_KEY"


def test_create_unknown_provider_is_rejected_before_writing(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    proc = _run_create(
        base,
        "demo", "--name", "Demo", "--model", "test-model",
        "--provider", "no-such-provider",
    )
    assert proc.returncode != 0
    assert "Unknown provider" in proc.stderr
    assert "no-such-provider" in proc.stderr
    assert not (base / "profiles" / "demo").exists()


# ── 2. validator：环境变量引用缺失/为空 ⇒ warning ─────────────────────


def _cfg(api_key_env: str | None = "MISSING_TEST_KEY") -> dict:
    model: dict = {
        "default": "m1",
        "provider": "deepseek",
        "context_length": 128_000,
    }
    if api_key_env is not None:
        model["api_key_env"] = api_key_env
    return {
        "profile": {"id": "tester", "name": "Tester"},
        "model": model,
        "deployment": {"gateway_mode": "shared"},
        "security": {"approval_mode": "smart"},
    }


def _key_env_issues(config: dict, environ: dict) -> list:
    return [
        issue for issue in validate_config(config, environ=environ)
        if issue.path == "model.api_key_env"
    ]


def test_unset_api_key_env_is_warning_naming_the_variable():
    issues = _key_env_issues(_cfg("MISSING_TEST_KEY"), environ={})
    matching = [i for i in issues if i.code == API_KEY_ENV_UNSET_CODE]
    assert len(matching) == 1
    assert matching[0].severity == "warning"
    assert "MISSING_TEST_KEY" in matching[0].message
    # warning 不阻断：不存在 error
    assert [i for i in issues if i.severity == "error"] == []


def test_empty_api_key_env_is_warning():
    issues = _key_env_issues(_cfg("MISSING_TEST_KEY"), environ={"MISSING_TEST_KEY": ""})
    matching = [i for i in issues if i.code == API_KEY_ENV_UNSET_CODE]
    assert len(matching) == 1
    assert matching[0].severity == "warning"


def test_present_api_key_env_has_no_warning():
    issues = _key_env_issues(_cfg("PRESENT_KEY"), environ={"PRESENT_KEY": "sk-test"})
    assert [i for i in issues if i.code == API_KEY_ENV_UNSET_CODE] == []


def test_missing_api_key_env_keeps_existing_recommended_warning_only():
    issues = _key_env_issues(_cfg(None), environ={})
    assert [i.code for i in issues] == ["MISSING_RECOMMENDED"]
    assert all(i.severity == "warning" for i in issues)
