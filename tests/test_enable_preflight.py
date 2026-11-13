"""enable 前置预检 · ``shepherd.deploy.enable_preflight`` 验收用例。

判据（对齐「飞书凭据双模型收口」卡 §2）：

  P1 —— 模型 key：``shared.env`` **或** ``profiles/<id>/profile.env`` 任一有值即可
        （旧门只看 shared.env ⇒ key 只在 profile.env 时被误判「没 key」）
  P2 —— 飞书凭据：走运行期同一个 resolver；非飞书实例跳过
  P3 —— 解释器：``-c "import shepherd"`` 真跑一次
  P4 —— 退出码：全过 = 0；缺前置但**不致命** = 3；用法错误 = 2
  P5 —— 输出**具体缺哪项 + 补法**；绝不打印凭据值
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from shepherd.deploy import enable_preflight as pf

SENTINEL_KEY = "sk-SENTINEL-MODEL-KEY-7d1e"
SENTINEL_ID = "cli_SENTINEL_ID_7d1e"
SENTINEL_SECRET = "SENTINEL_SECRET_7d1e"


# ══════════════════════════════════════════════════════════════════════
# 夹具
# ══════════════════════════════════════════════════════════════════════


def _world(tmp_path: Path, *, feishu: dict | None = None, profile: str = "demo") -> Path:
    """最小实例目录（返回 ``shepherd_home``）。``feishu=None`` ⇒ 非飞书实例。"""
    home = tmp_path / "home" / ".shepherd"
    pdir = home / "profiles" / profile
    pdir.mkdir(parents=True, exist_ok=True)
    deployment: dict = {"platforms": ["feishu"] if feishu is not None else ["cli"]}
    if feishu is not None:
        deployment["feishu"] = feishu
    (pdir / "profile.yaml").write_text(
        yaml.safe_dump(
            {
                "profile": {"id": profile, "name": "Demo"},
                "model": {"provider": "deepseek", "default": "m", "api_key_env": "DEMO_KEY"},
                "deployment": deployment,
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return home


def _env(path: Path, lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _creds(home: Path, profile: str, payload: dict) -> Path:
    path = home / f"feishu-creds-{profile}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _venv_like_python(tmp_path: Path) -> Path:
    """一个**真能 import shepherd** 的解释器路径（预检的解释器判据要真跑）。"""
    path = tmp_path / "bin" / "python"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    path.chmod(0o755)
    return path


def _checks(home: Path, py: Path, profile: str = "demo") -> dict[str, pf.Check]:
    return {c.name: c for c in pf.run_preflight(profile, shepherd_home=str(home), venv_python=str(py))}


# ══════════════════════════════════════════════════════════════════════
# P1 · 模型 key —— 两份 env 任一有值即可（旧门误判的那条）
# ══════════════════════════════════════════════════════════════════════


def test_model_key_in_profile_env_only_still_passes(tmp_path):
    """key **只在** profile.env ⇒ 通过（此前被误判为「没 key」，明明能起来却不 enable）。"""
    home = _world(tmp_path, feishu={})
    _env(home / "shared.env", ["DEMO_KEY="])
    _env(home / "profiles" / "demo" / "profile.env", [f"DEMO_KEY={SENTINEL_KEY}"])
    check = _checks(home, _venv_like_python(tmp_path))["模型 key"]
    assert check.ok, check.render()
    assert "profile.env" in check.detail


def test_model_key_in_shared_env_passes(tmp_path):
    home = _world(tmp_path, feishu={})
    _env(home / "shared.env", [f"DEMO_KEY={SENTINEL_KEY}"])
    _env(home / "profiles" / "demo" / "profile.env", ["DEMO_KEY="])
    check = _checks(home, _venv_like_python(tmp_path))["模型 key"]
    assert check.ok and "shared.env" in check.detail, check.render()


def test_model_key_missing_reports_both_files_and_fix(tmp_path):
    home = _world(tmp_path, feishu={})
    _env(home / "shared.env", ["DEMO_KEY="])
    _env(home / "profiles" / "demo" / "profile.env", ["DEMO_KEY="])
    check = _checks(home, _venv_like_python(tmp_path))["模型 key"]
    assert not check.ok
    assert "DEMO_KEY" in check.detail and "shared.env" in check.detail
    assert str(home / "shared.env") in check.fix and "profile.env" in check.fix


# ══════════════════════════════════════════════════════════════════════
# P2 · 飞书凭据（resolver 同源 / 非飞书跳过）
# ══════════════════════════════════════════════════════════════════════


def test_feishu_credentials_from_profile_env_pass(tmp_path):
    home = _world(tmp_path, feishu={})
    _env(
        home / "profiles" / "demo" / "profile.env",
        [f"FEISHU_APP_ID={SENTINEL_ID}", f"FEISHU_APP_SECRET={SENTINEL_SECRET}"],
    )
    check = _checks(home, _venv_like_python(tmp_path))["飞书凭据"]
    assert check.ok and "env:FEISHU_APP_ID" in check.detail, check.render()


def test_feishu_credentials_from_json_pass(tmp_path):
    home = _world(tmp_path, feishu={})
    _env(home / "profiles" / "demo" / "profile.env", ["FEISHU_APP_ID=", "FEISHU_APP_SECRET="])
    _creds(home, "demo", {"app_id": SENTINEL_ID, "app_secret": SENTINEL_SECRET})
    check = _checks(home, _venv_like_python(tmp_path))["飞书凭据"]
    assert check.ok and check.detail.startswith("来源 json:"), check.render()


def test_feishu_credentials_missing_fails_with_actionable_detail(tmp_path):
    home = _world(tmp_path, feishu={})
    _env(home / "profiles" / "demo" / "profile.env", ["FEISHU_APP_ID=", "FEISHU_APP_SECRET="])
    check = _checks(home, _venv_like_python(tmp_path))["飞书凭据"]
    assert not check.ok
    assert "未找到飞书凭据" in check.detail
    assert "chmod 600" in check.detail
    # 红线：不打印任何值（这里没值，钉住形态）
    assert SENTINEL_SECRET not in check.render()


def test_non_feishu_instance_skips_credential_check(tmp_path):
    home = _world(tmp_path, feishu=None)
    _env(home / "shared.env", [f"DEMO_KEY={SENTINEL_KEY}"])
    checks = _checks(home, _venv_like_python(tmp_path))
    assert checks["飞书凭据"].ok
    assert "跳过" in checks["飞书凭据"].detail


# ══════════════════════════════════════════════════════════════════════
# P3 · 解释器硬闸
# ══════════════════════════════════════════════════════════════════════


def test_interpreter_that_cannot_import_shepherd_fails(tmp_path):
    bogus = tmp_path / "bin" / "python"
    bogus.parent.mkdir(parents=True, exist_ok=True)
    bogus.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    bogus.chmod(0o755)
    check = pf.check_interpreter(str(bogus))
    assert not check.ok and "import shepherd" in check.detail
    assert pf.check_interpreter(str(tmp_path / "nope")).ok is False
    assert pf.check_interpreter(str(_venv_like_python(tmp_path))).ok is True


# ══════════════════════════════════════════════════════════════════════
# P4/P5 · 退出码与输出（四场景，走 CLI —— 安装器调的就是它）
# ══════════════════════════════════════════════════════════════════════


def _cli(home: Path, py: Path, profile: str = "demo") -> tuple[int, str]:
    import subprocess

    proc = subprocess.run(
        [sys.executable, "-m", "shepherd.deploy.enable_preflight", "--profile", profile,
         "--shepherd-home", str(home), "--venv-python", str(py)],
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    return proc.returncode, proc.stdout + proc.stderr


def test_cli_exit_3_lists_every_missing_item(tmp_path):
    """key 与 creds 都缺 ⇒ 退 3，且**两项**都列出来（不是只说第一项）。"""
    home = _world(tmp_path, feishu={})
    _env(home / "shared.env", ["DEMO_KEY="])
    _env(home / "profiles" / "demo" / "profile.env", ["FEISHU_APP_ID=", "FEISHU_APP_SECRET="])
    rc, out = _cli(home, _venv_like_python(tmp_path))
    assert rc == pf.EXIT_MISSING == 3, out
    assert "DEMO_KEY" in out and "未找到飞书凭据" in out, out
    assert "补法" in out and "不 enable" in out, out


def test_cli_exit_0_when_all_three_pass(tmp_path):
    home = _world(tmp_path, feishu={})
    _env(home / "profiles" / "demo" / "profile.env",
         [f"DEMO_KEY={SENTINEL_KEY}", f"FEISHU_APP_ID={SENTINEL_ID}",
          f"FEISHU_APP_SECRET={SENTINEL_SECRET}"])
    rc, out = _cli(home, _venv_like_python(tmp_path))
    assert rc == 0, out
    assert "三项全过" in out, out
    assert SENTINEL_KEY not in out and SENTINEL_SECRET not in out, f"不许打印值: {out}"


def test_cli_exit_3_when_only_credentials_missing(tmp_path):
    home = _world(tmp_path, feishu={})
    _env(home / "shared.env", [f"DEMO_KEY={SENTINEL_KEY}"])
    _env(home / "profiles" / "demo" / "profile.env", ["FEISHU_APP_ID=", "FEISHU_APP_SECRET="])
    rc, out = _cli(home, _venv_like_python(tmp_path))
    assert rc == 3, out
    assert "飞书凭据" in out and "模型 key" in out, out
