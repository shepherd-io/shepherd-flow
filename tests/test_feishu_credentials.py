"""飞书凭据解析 · ``shepherd.feishu_credentials`` 验收用例。

判据（对齐「飞书凭据双模型收口」卡）：

  C1 —— 环境变量优先（键名来自 ``profile.yaml`` 的 ``deployment.feishu.*_env``，
        缺省 ``FEISHU_APP_ID`` / ``FEISHU_APP_SECRET``）
  C2 —— 环境为空 ⇒ per-profile JSON（``feishu-creds-<profile>.json``）
  C3 —— per-profile 也没有 ⇒ 全局 JSON（``feishu-creds.json``）
  C4 —— 全都没有 ⇒ ``CredentialError``，文案说清「缺什么 + 填哪里」（可直接照做）
  C5 —— profile 自定义 env 键名被尊重（不是硬编码 FEISHU_*）
  C6 —— 历史凭据文件「位置取值」仍兼容（第一个值是 id、第二个是 secret）
  C7 —— ``describe_credentials_source`` 三态（``env:`` / ``json:`` / ``none``），且**不带值**
  C8 —— systemd ``EnvironmentFile=`` 口径的 env 文件读取与覆盖顺序（profile 覆盖 shared）
  C9 —— 网关 ``run_feishu.py`` 在**缺凭据**时退 2 且不打 traceback（配置类错误）

红线：任何断言都不许要求打印凭据值 —— 用例里同时钉住「输出不含值」。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from shepherd.feishu_credentials import (
    CredentialError,
    describe_credentials_source,
    env_from_files,
    feishu_declared,
    feishu_env_names,
    read_env_file,
    resolve_credentials,
    resolve_feishu_credentials,
)

#: 哨兵值：写进凭据/环境，用来断言它**绝不**出现在异常文案或 doctor 来源里
APP_ID_SENTINEL = "cli_SENTINEL_APP_ID_9f8a"
APP_SECRET_SENTINEL = "SENTINEL_APP_SECRET_2c4d"


# ══════════════════════════════════════════════════════════════════════
# 夹具 · helpers
# ══════════════════════════════════════════════════════════════════════


def _world(tmp_path: Path, *, feishu: dict | None = None, profile: str = "demo") -> Path:
    """造一个最小实例目录，返回 ``shepherd_home``（**不**碰真 HOME）。

    ``feishu=None`` ⇒ 不声明 ``deployment.feishu``（非飞书实例）。
    """
    shepherd_home = tmp_path / "home" / ".shepherd"
    pdir = shepherd_home / "profiles" / profile
    pdir.mkdir(parents=True, exist_ok=True)
    deployment: dict = {"platforms": ["feishu"] if feishu is not None else ["cli"]}
    if feishu is not None:
        deployment["feishu"] = feishu
    cfg = {
        "profile": {"id": profile, "name": "Demo"},
        "model": {"provider": "deepseek", "default": "m", "api_key_env": "DEMO_KEY"},
        "deployment": deployment,
    }
    (pdir / "profile.yaml").write_text(
        yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    return shepherd_home


def _write_creds(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _write_env(path: Path, lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


# ══════════════════════════════════════════════════════════════════════
# C1/C5 · 环境变量优先 & profile 自定义键名
# ══════════════════════════════════════════════════════════════════════


def test_env_wins_and_uses_profile_declared_key_names(tmp_path):
    """env 优先；键名取 profile.yaml 声明的那两个（不是硬编码 FEISHU_*）。"""
    home = _world(
        tmp_path,
        feishu={"app_id_env": "DEMO_FEISHU_ID", "app_secret_env": "DEMO_FEISHU_SECRET"},
    )
    # 同时放一份 JSON：env 有值就该赢
    _write_creds(
        home / "feishu-creds-demo.json",
        {"app_id": "cli_from_json", "app_secret": "secret_from_json"},
    )
    environ = {"DEMO_FEISHU_ID": APP_ID_SENTINEL, "DEMO_FEISHU_SECRET": APP_SECRET_SENTINEL}

    creds = resolve_credentials("demo", environ=environ, home=str(home))

    assert (creds.app_id, creds.app_secret) == (APP_ID_SENTINEL, APP_SECRET_SENTINEL)
    assert creds.source == "env:DEMO_FEISHU_ID"
    # 默认键名也照旧生效（未声明时）
    assert feishu_env_names("demo", home=str(home)) == (
        "DEMO_FEISHU_ID",
        "DEMO_FEISHU_SECRET",
    )


def test_default_env_names_when_profile_does_not_declare_them(tmp_path):
    """profile 只声明了「我是飞书实例」⇒ 键名回落 ``FEISHU_APP_ID`` / ``FEISHU_APP_SECRET``。"""
    home = _world(tmp_path, feishu={})
    assert feishu_env_names("demo", home=str(home)) == (
        "FEISHU_APP_ID",
        "FEISHU_APP_SECRET",
    )
    creds = resolve_credentials(
        "demo",
        environ={"FEISHU_APP_ID": APP_ID_SENTINEL, "FEISHU_APP_SECRET": APP_SECRET_SENTINEL},
        home=str(home),
    )
    assert creds.source == "env:FEISHU_APP_ID"


# ══════════════════════════════════════════════════════════════════════
# C2/C3 · JSON 两级回落
# ══════════════════════════════════════════════════════════════════════


def test_per_profile_json_is_used_when_env_is_empty(tmp_path):
    """env 空 ⇒ per-profile JSON（这条路径此前**只**被网关和审计脚本认）。"""
    home = _world(tmp_path, feishu={})
    creds_file = _write_creds(
        home / "feishu-creds-demo.json",
        {"app_id": APP_ID_SENTINEL, "app_secret": APP_SECRET_SENTINEL},
    )
    creds = resolve_credentials("demo", environ={}, home=str(home))
    assert (creds.app_id, creds.app_secret) == (APP_ID_SENTINEL, APP_SECRET_SENTINEL)
    assert creds.source == f"json:{creds_file}"


def test_global_json_is_the_last_fallback(tmp_path):
    """per-profile 没有 ⇒ 全局 ``feishu-creds.json``。"""
    home = _world(tmp_path, feishu={})
    creds_file = _write_creds(
        home / "feishu-creds.json",
        {"app_id": APP_ID_SENTINEL, "app_secret": APP_SECRET_SENTINEL},
    )
    assert resolve_feishu_credentials("demo", environ={}, home=str(home)) == (
        APP_ID_SENTINEL,
        APP_SECRET_SENTINEL,
    )
    assert describe_credentials_source("demo", environ={}, home=str(home)) == (
        f"json:{creds_file}"
    )


def test_legacy_positional_credential_file_still_resolves(tmp_path):
    """历史文件按**位置**取值（第一个 id、第二个 secret）—— 与旧 ``run_feishu`` 同口径。"""
    home = _world(tmp_path, feishu={})
    _write_creds(
        home / "feishu-creds-demo.json",
        {"whatever_id": APP_ID_SENTINEL, "whatever_secret": APP_SECRET_SENTINEL},
    )
    assert resolve_feishu_credentials("demo", environ={}, home=str(home)) == (
        APP_ID_SENTINEL,
        APP_SECRET_SENTINEL,
    )


# ══════════════════════════════════════════════════════════════════════
# C4 · 全缺 ⇒ 可直接照做的错误文案
# ══════════════════════════════════════════════════════════════════════


def test_missing_everything_raises_actionable_message(tmp_path):
    """四级来源全空 ⇒ 文案含键名、两个候选文件名、profile.env 路径与 chmod 提示。"""
    home = _world(
        tmp_path,
        feishu={"app_id_env": "DEMO_FEISHU_ID", "app_secret_env": "DEMO_FEISHU_SECRET"},
    )
    with pytest.raises(CredentialError) as excinfo:
        resolve_credentials(
            "demo", environ={"DEMO_FEISHU_ID": "", "DEMO_FEISHU_SECRET": ""}, home=str(home)
        )
    msg = str(excinfo.value)
    assert "未找到飞书凭据" in msg
    assert "DEMO_FEISHU_ID/DEMO_FEISHU_SECRET" in msg
    assert "feishu-creds-demo.json" in msg
    assert "feishu-creds.json" in msg
    assert str(home / "profiles" / "demo" / "profile.env") in msg
    assert "chmod 600" in msg
    # 红线：文案里不许有值（这里本来就没有值，钉住形态）
    assert APP_SECRET_SENTINEL not in msg


def test_bad_credential_file_falls_through_to_the_next_source(tmp_path):
    """坏 JSON（截断 / 空字段）等同于「没这个文件」，继续往下找，而不是崩。"""
    home = _world(tmp_path, feishu={})
    bad = home / "feishu-creds-demo.json"
    bad.write_text("{not json", encoding="utf-8")
    _write_creds(
        home / "feishu-creds.json",
        {"app_id": APP_ID_SENTINEL, "app_secret": APP_SECRET_SENTINEL},
    )
    assert resolve_feishu_credentials("demo", environ={}, home=str(home)) == (
        APP_ID_SENTINEL,
        APP_SECRET_SENTINEL,
    )


# ══════════════════════════════════════════════════════════════════════
# C7 · describe 三态
# ══════════════════════════════════════════════════════════════════════


def test_describe_reports_env_then_json_then_none(tmp_path):
    home = _world(tmp_path, feishu={})
    assert describe_credentials_source("demo", environ={}, home=str(home)) == "none"

    _write_creds(
        home / "feishu-creds-demo.json",
        {"app_id": APP_ID_SENTINEL, "app_secret": APP_SECRET_SENTINEL},
    )
    assert describe_credentials_source("demo", environ={}, home=str(home)).startswith("json:")

    env = {"FEISHU_APP_ID": APP_ID_SENTINEL, "FEISHU_APP_SECRET": APP_SECRET_SENTINEL}
    assert describe_credentials_source("demo", environ=env, home=str(home)) == "env:FEISHU_APP_ID"


def test_describe_never_leaks_values(tmp_path):
    """来源描述只报键名 / 路径 —— doctor 会把它打进屏幕与日志。"""
    home = _world(tmp_path, feishu={})
    env = {"FEISHU_APP_ID": APP_ID_SENTINEL, "FEISHU_APP_SECRET": APP_SECRET_SENTINEL}
    source = describe_credentials_source("demo", environ=env, home=str(home))
    assert APP_ID_SENTINEL not in source
    assert APP_SECRET_SENTINEL not in source


# ══════════════════════════════════════════════════════════════════════
# C8 · env 文件口径（systemd EnvironmentFile=）
# ══════════════════════════════════════════════════════════════════════


def test_read_env_file_follows_systemd_environmentfile_shape(tmp_path):
    """注释 / 空行 / 成对引号 / 值里带 ``=`` —— 都按 systemd 的口径读。"""
    path = tmp_path / "profile.env"
    path.write_text(
        "# 注释\n\n"
        "FEISHU_APP_ID=\"cli_quoted\"\n"
        "FEISHU_APP_SECRET='sec=with=equals'\n"
        "BROKEN_LINE\n",
        encoding="utf-8",
    )
    values = read_env_file(path)
    assert values["FEISHU_APP_ID"] == "cli_quoted"
    assert values["FEISHU_APP_SECRET"] == "sec=with=equals"
    assert "BROKEN_LINE" not in values


def test_env_from_files_lets_profile_env_override_shared_and_process_wins(tmp_path):
    """顺序恒为 shared → profile（后者覆盖），进程环境里的非空值最后赢。"""
    shared = _write_env(tmp_path / "shared.env", ["FEISHU_APP_ID=from_shared", "A=1"])
    prof = _write_env(tmp_path / "profile.env", ["FEISHU_APP_ID=from_profile"])
    assert env_from_files((str(shared), str(prof)), base={})["FEISHU_APP_ID"] == "from_profile"
    assert env_from_files((str(shared), str(prof)), base={"FEISHU_APP_ID": "from_env"})[
        "FEISHU_APP_ID"
    ] == "from_env"


def test_missing_env_file_is_empty_not_an_error():
    """文件不存在 ⇒ 空 dict（调用方据此判「没值」，不猜、不崩）。"""
    assert read_env_file("/nonexistent/path/profile.env") == {}
    assert read_env_file(None) == {}


# ══════════════════════════════════════════════════════════════════════
# feishu_declared · 非飞书实例要能被认出来（enable 预检据此跳过）
# ══════════════════════════════════════════════════════════════════════


def test_feishu_declared_true_and_false(tmp_path):
    assert feishu_declared("demo", home=str(_world(tmp_path / "a", feishu={}))) is True
    assert feishu_declared("demo", home=str(_world(tmp_path / "b", feishu=None))) is False
    # profile 读不到 ⇒ 保守按飞书处理（证明不了「非飞书」）
    assert feishu_declared("ghost", home=str(tmp_path / "nowhere")) is True


# ══════════════════════════════════════════════════════════════════════
# C9 · 网关缺凭据 ⇒ 退 2、无 traceback
# ══════════════════════════════════════════════════════════════════════


def test_run_feishu_exits_2_without_traceback_when_credentials_missing(tmp_path):
    """直接跑网关入口：缺凭据 ⇒ 退出码 2（配置类）＋ 一行可照做的人话。"""
    home = (tmp_path / "home" / ".shepherd")
    (home / "profiles" / "demo").mkdir(parents=True)
    (home / "profiles" / "demo" / "profile.yaml").write_text(
        yaml.safe_dump(
            {
                "profile": {"id": "demo", "name": "Demo"},
                "model": {"provider": "deepseek", "default": "m"},
                "deployment": {"platforms": ["feishu"], "feishu": {}},
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "SHEPHERD_HOME": str(home),
        "SHEPHERD_PROFILE": "demo",
    }
    for key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET"):
        env.pop(key, None)

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "src" / "shepherd" / "gateway" / "run_feishu.py")],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        cwd=str(tmp_path),
        timeout=180,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 2, out
    assert "未找到飞书凭据" in out, out
    assert "Traceback" not in out, out
    assert str(home / "profiles" / "demo" / "profile.env") in out, out
