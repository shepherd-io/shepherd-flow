"""只读接口（API）系统级单元生成器 · 验收用例。

对齐 ``docs/api-deploy.md`` §4.2 与「批次 3c」卡的判据：

  ① 路径是**参数**，不是常量 —— 换安装落点（``--repo`` / ``--venv`` / ``--data-dir``）
     渲染结果跟着走；同一组参数渲染两次**逐字相同**
  ② 生成物里**零写死安装路径** —— 每个绝对路径都必须由参数派生；写死一条 ⇒ 断言失败
     （``api-check`` 对**已装**单元跑同一条断言）
  ③ 3b 的安全面**不丢**：独立 ``User=``、``ProtectSystem=strict``、``StateDirectory``、
     ``ReadOnlyPaths``、``Restart=on-failure`` + ``StartLimit``
  ④ 幂等：内容相同 ⇒ 不动；用户改过的不覆盖（要改走 ``--force``）
  ⑤ 失败分层：配置类错误一次列全并立刻 exit 2（不进退避重试）
  ⑥ E2E：渲染出的单元块 ``systemd-analyze verify`` **零报错**（这正是本卡要修的故障）

全部用例跑在 tmp 上：不碰 ``/etc/systemd``、不碰 ``$SHEPHERD_HOME``、不起服务。
"""

from __future__ import annotations

import grp
import os
import pwd
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from shepherd.deploy import service_unit as su

REPO_ROOT = Path(__file__).resolve().parent.parent


# ── fixture：一台「不装在 /opt」的机器 ────────────────────────────────


def _make_api_params(tmp_path: Path, **overrides) -> su.ApiUnitParams:
    """造一个装在 ``/tmp/.../checkout`` 的实例（**不是** /opt —— 本卡的现场）。"""
    repo = tmp_path / "checkout"
    repo.mkdir(parents=True, exist_ok=True)
    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    fake_python = venv_bin / "python"
    fake_python.write_text("#!/bin/sh\nexit 0\n")
    fake_python.chmod(0o755)

    data_dir = tmp_path / "var-lib-shepherd"
    (data_dir / "data").mkdir(parents=True, exist_ok=True)

    values = {
        "repo": str(repo),
        "python": str(fake_python),
        "user": _current_user(),
        "group": _current_group(),
        "read_group": "",
        "data_dir": str(data_dir),
        "state_name": "shepherd-api",
        "env_file": str(tmp_path / "etc" / "api.env"),
        "unit_dir": str(tmp_path / "units"),
    }
    values.update(overrides)
    return su.ApiUnitParams(**values)


def _current_user() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def _current_group() -> str:
    return grp.getgrgid(os.getgid()).gr_name


@pytest.fixture(autouse=True)
def _no_real_daemon_reload(monkeypatch):
    """安装不该在测试里真的去 ``systemctl daemon-reload``（那是运行态）。"""
    monkeypatch.setattr(su, "system_daemon_reload", lambda: False)


# ── ① 路径是参数 / 渲染确定性 ─────────────────────────────────────────


def test_render_is_deterministic(tmp_path):
    params = _make_api_params(tmp_path)
    assert su.render_api(params) == su.render_api(params)


def test_render_follows_install_dir(tmp_path):
    """「换台机器」= 换参数：落点必须跟着走（这是本卡要修的根因）。"""
    a = su.render_api(_make_api_params(tmp_path))
    assert f"WorkingDirectory={tmp_path / 'checkout'}\n" in a
    assert f"ExecStart={tmp_path / 'checkout' / '.venv' / 'bin' / 'python'} -m shepherd.api\n" in a

    other = tmp_path / "opt-like"
    other.mkdir()
    b = su.render_api(_make_api_params(tmp_path, repo=str(other),
                                       python=str(other / "venv" / "bin" / "python")))
    assert str(other) in b
    assert str(tmp_path / "checkout") not in b


def test_render_without_any_install_path_literal(tmp_path):
    """零写死：渲染物里不得出现任何**参数之外**的安装落点。"""
    params = _make_api_params(tmp_path)
    text = su.render_api(params)
    assert "/opt/shepherd-flow" not in text
    # %h 由 systemd 按部署用户解析 —— 系统单元里它指向服务账号的家目录，会把部署
    # 落点悄悄吃掉（网关单元同一条判据）
    assert "%h" not in text


# ── ② 路径断言（可判据化）──────────────────────────────────────────────


def test_assert_env_paths_all_derive_from_params(tmp_path):
    """每一个绝对路径都必须在参数派生的根下（逐条列出来核对，不靠眼力）。"""
    params = _make_api_params(tmp_path)
    text = su.render_api(params)
    roots = [params.repo, os.path.dirname(params.python), params.data_dir,
             params.state_dir, os.path.dirname(params.env_file)]
    tokens = su._absolute_path_tokens(text)
    assert tokens, "渲染物里应当有路径（否则测试没有覆盖面）"
    for lineno, token in tokens:
        assert any(token == r.rstrip("/") or token.startswith(r.rstrip("/") + "/")
                   for r in roots), f"第 {lineno} 行路径不在参数根下: {token}"


def test_assert_catches_injected_hardcoded_path(tmp_path):
    """写死一条安装路径 ⇒ 断言必须**立刻**失败（而不是等换机器才发现）。"""
    params = _make_api_params(tmp_path)
    text = su.render_api(params).replace(
        f"WorkingDirectory={params.repo}", "WorkingDirectory=/opt/shepherd-flow"
    )
    with pytest.raises(su.UnitConfigError) as excinfo:
        su.assert_paths_derived_from_params(text, params)
    message = str(excinfo.value)
    assert "/opt/shepherd-flow" in message
    assert "WorkingDirectory=" in message  # 参数派生行缺失也要报出来


def test_assert_catches_legacy_unit_from_batch_3b(tmp_path):
    """3b 的历史形态（ExecStart 写死 /opt）必须被判为「写死安装路径」。"""
    legacy = (
        "[Service]\n"
        "WorkingDirectory=/opt/shepherd-flow\n"
        "ExecStartPre=/opt/shepherd-flow/.venv/bin/python -m shepherd.api --check\n"
        "ExecStart=/opt/shepherd-flow/.venv/bin/python -m shepherd.api\n"
    )
    with pytest.raises(su.UnitConfigError) as excinfo:
        su.assert_paths_derived_from_params(legacy, _make_api_params(tmp_path))
    assert str(excinfo.value).count("/opt/shepherd-flow") >= 1


def test_api_check_exit_codes(tmp_path, capsys):
    params = _make_api_params(tmp_path)
    assert su.api_check(params) == su.EXIT_OK

    bad_unit = tmp_path / "installed.service"
    bad_unit.write_text(
        f"WorkingDirectory={params.repo}\n"
        f"ExecStart={params.python} -m shepherd.api\n"
        "Environment=SHEPHERD_HOME=/opt/shepherd-flow/data\n"
    )
    assert su.api_check(params, unit=str(bad_unit)) == su.EXIT_CONFIG
    assert "写死的绝对路径" in capsys.readouterr().err


def test_cli_api_check_clean_render_is_zero(tmp_path, capsys):
    rc = su.main(["api-check", "--repo", str(tmp_path / "checkout"), "--venv",
                  str(tmp_path / "checkout" / ".venv"), "--data-dir",
                  str(tmp_path / "var-lib-shepherd"), "--state-name", "shepherd-api",
                  "--env-file", str(tmp_path / "etc" / "api.env")])
    assert rc == su.EXIT_OK
    assert "路径断言通过" in capsys.readouterr().out


# ── ③ 3b 的安全面不丢 ─────────────────────────────────────────────────


def test_render_keeps_security_surface(tmp_path):
    text = su.render_api(_make_api_params(tmp_path))
    for directive in (
        "User=",                       # 独立用户：只读面与写侧不同人
        "Group=",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "NoNewPrivileges=yes",
        "StateDirectory=shepherd-api",
        "StateDirectoryMode=0750",
        "UMask=0077",
        "Restart=on-failure",
        "StartLimitIntervalSec=300",
        "StartLimitBurst=5",
        "ExecStartPre=",               # 不 ready 就不起服务
        "SystemCallFilter=@system-service",
        "CapabilityBoundingSet=",
    ):
        assert directive in text, directive


def test_render_pins_library_paths(tmp_path):
    """库位置必须显式钉死（不靠 $SHEPHERD_HOME 推导 —— 布局改了不会读错库）。"""
    params = _make_api_params(tmp_path)
    text = su.render_api(params)
    assert f"Environment=SHEPHERD_FLOW_DB_PATH={params.flow_db}\n" in text
    assert f"Environment=SHEPHERD_IDENTITY_DB={params.identity_db}\n" in text
    assert f"ReadOnlyPaths={params.data_dir}\n" in text
    # 审计库必须落在唯一可写落点（StateDirectory）里
    assert f"Environment=SHEPHERD_API_AUDIT_DB={params.state_dir}/api_audit.db\n" in text


def test_render_read_group_optional(tmp_path):
    """不挂只读组时那一行不出现（空值会让 systemd 以为「配了但配错了」）。"""
    with_group = su.render_api(_make_api_params(tmp_path, read_group="shepherd-flow"))
    assert "SupplementaryGroups=shepherd-flow\n" in with_group
    without = su.render_api(_make_api_params(tmp_path, read_group=""))
    assert "SupplementaryGroups=" not in without


def test_render_writable_surface_is_flow_db_only(tmp_path):
    """可写形态：写面只有 flow.db（含 WAL 副文件），identity.db 仍只读。

    这条是「可写接口」的安全判据：一旦有人把 ``ReadOnlyPaths`` 整段删掉换成
    ``ReadWritePaths={data_dir}``，整个数据目录（含 identity.db / 审计库）都可写，
    接口进程就能给自己铸凭据 —— 必须红。
    """
    params = _make_api_params(tmp_path, writable=True, protect_home="read-only")
    text = su.render_api(params)
    assert "Read + write" in text or "read + write" in text
    assert f"ReadWritePaths={params.flow_db}\n" in text
    assert f"ReadWritePaths=-{params.flow_db}-wal\n" in text
    assert f"ReadWritePaths=-{params.flow_db}-shm\n" in text
    assert f"ReadOnlyPaths={params.identity_db}\n" in text
    # 整个数据目录不许可写
    assert f"ReadWritePaths={params.data_dir}\n" not in text
    # WAL 由本进程创建 ⇒ umask 必须给组留写位，否则写侧打不开库
    assert "UMask=0007\n" in text
    assert "ProtectHome=read-only\n" in text


def test_render_readonly_is_still_the_default(tmp_path):
    """不传 --writable 时行为逐字不变（只读是默认，写形态必须显式开）。"""
    default = su.render_api(_make_api_params(tmp_path))
    assert "read-only API" in default
    assert "ReadWritePaths=" not in default
    assert "UMask=0077\n" in default
    assert default == su.render_api(_make_api_params(tmp_path, writable=False))



def test_exec_start_first_arg_is_literal(tmp_path):
    """systemd.service(5)：ExecStart 的第一个参数不能是变量。"""
    text = su.render_api(_make_api_params(tmp_path))
    exec_line = next(ln for ln in text.splitlines() if ln.startswith("ExecStart="))
    first = exec_line.split("=", 1)[1].split()[0]
    assert not first.startswith("$") and not first.startswith("%")
    assert os.path.isabs(first)


# ── ④ 幂等 ────────────────────────────────────────────────────────────


def test_install_writes_then_is_idempotent(tmp_path):
    params = _make_api_params(tmp_path)
    first = su.install_api_unit(params)
    assert first["action"] == "installed"
    path = Path(first["unit_path"])
    assert path.name == "shepherd-api.service"
    assert path.read_text() == su.render_api(params)
    assert (path.stat().st_mode & 0o777) == 0o644

    second = su.install_api_unit(params)
    assert second["action"] == "unchanged"


def test_install_keeps_user_modified_unit_until_force(tmp_path):
    params = _make_api_params(tmp_path)
    path = Path(su.install_api_unit(params)["unit_path"])
    path.write_text("# 用户改过\n")

    kept = su.install_api_unit(params)
    assert kept["action"] == "kept-existing"
    assert path.read_text() == "# 用户改过\n"

    forced = su.install_api_unit(
        su.ApiUnitParams(**{**params.__dict__, "force": True})
    )
    assert forced["action"] == "overwritten"
    assert path.read_text() == su.render_api(params)


def test_dry_run_writes_nothing(tmp_path):
    params = su.ApiUnitParams(**{**_make_api_params(tmp_path).__dict__, "dry_run": True})
    result = su.install_api_unit(params)
    assert result["action"] == "dry-run"
    assert not Path(result["unit_path"]).exists()


# ── ⑤ 失败分层 ────────────────────────────────────────────────────────


def test_validate_lists_all_config_problems_at_once(tmp_path):
    params = _make_api_params(
        tmp_path,
        repo=str(tmp_path / "missing"),
        python=str(tmp_path / "missing" / "python"),
        user="no-such-user-shepherd",
        group="no-such-group-shepherd",
        read_group="no-such-read-group",
        data_dir=str(tmp_path / "no-data"),
    )
    with pytest.raises(su.UnitConfigError) as excinfo:
        su.validate_api_params(params)
    message = str(excinfo.value)
    for needle in ("代码目录不存在", "解释器不存在", "服务账号不存在",
                   "主组不存在", "只读库所属组不存在", "数据目录不存在"):
        assert needle in message, needle


def test_validate_rejects_interpreter_without_repo(tmp_path):
    """解释器存在 ≠ 装得上本仓库（configuration.md §7.2 点名的硬闸）。"""
    stub = tmp_path / "stub-python"
    stub.write_text("#!/bin/sh\nexit 3\n")  # `import shepherd` 失败
    stub.chmod(0o755)
    with pytest.raises(su.UnitConfigError) as excinfo:
        su.validate_api_params(_make_api_params(tmp_path, python=str(stub)))
    assert "import shepherd 失败" in str(excinfo.value)


def test_cli_api_install_exits_2_on_config_error(tmp_path, capsys):
    rc = su.main([
        "api-install",
        "--repo", str(tmp_path / "missing"),
        "--venv", str(tmp_path / "missing" / ".venv"),
        "--user", _current_user(),
        "--group", _current_group(),
        "--read-group", "",
        "--data-dir", str(tmp_path / "no-data"),
        "--unit-dir", str(tmp_path / "units"),
    ])
    assert rc == su.EXIT_CONFIG
    assert "配置类错误" in capsys.readouterr().err


def test_cli_api_install_writes_and_renders_same_text(tmp_path, capsys):
    params = _make_api_params(tmp_path)
    rc = su.main([
        "api-install",
        "--repo", params.repo,
        "--venv", os.path.dirname(os.path.dirname(params.python)),
        "--user", params.user,
        "--group", params.group,
        "--read-group", "",
        "--data-dir", params.data_dir,
        "--env-file", params.env_file,
        "--unit-dir", params.unit_dir,
    ])
    assert rc == su.EXIT_OK, capsys.readouterr().err
    assert Path(params.unit_path).read_text() == su.render_api(params)
    assert "改路径" in capsys.readouterr().out


# ── 静态红线 ──────────────────────────────────────────────────────────


def _non_comment_text(path: Path) -> str:
    """去掉注释行的正文 —— 注释里引用「历史形态」是说明，不是写死。

    红线判的是**生效内容**（会被执行/渲染的部分）；把历史沿革从注释里也清掉，等于
    下次有人再犯同样的错时连「这条为什么不这么写」都查不到。
    """
    lines = path.read_text(errors="ignore").splitlines()
    return "\n".join(ln for ln in lines if not ln.lstrip().startswith("#"))


def test_generator_source_has_no_hardcoded_install_path():
    """生成器是代码资产：不得写死任何机器的安装落点（必须走参数）。"""
    src = _non_comment_text(REPO_ROOT / "src" / "shepherd" / "deploy" / "service_unit.py")
    assert "/opt/shepherd-flow" not in src
    assert not re.search(r"/home/[A-Za-z0-9_.-]+/", src)


def test_deploy_dir_has_no_hardcoded_install_path():
    """``deploy/`` 里不许再出现写死的 /opt 落点（本卡的验收判据之一）。"""
    for path in (REPO_ROOT / "deploy").rglob("*"):
        if path.is_file():
            assert "/opt/shepherd-flow" not in _non_comment_text(path), path.name


# ── ⑥ E2E：verify（卡上的验收手段）────────────────────────────────────


@pytest.mark.skipif(shutil.which("systemd-analyze") is None,
                    reason="本机无 systemd-analyze")
def test_rendered_unit_passes_systemd_analyze_verify(tmp_path):
    """在**非 /opt 安装**的机器上，生成的单元块 verify 零报错（本卡的现场复现）。"""
    params = su.ApiUnitParams(
        repo=str(REPO_ROOT),
        python=sys.executable,
        user=_current_user(),
        group=_current_group(),
        read_group="",
        data_dir=str(tmp_path / "var-lib-shepherd"),
        env_file=str(tmp_path / "etc" / "api.env"),
        unit_dir=str(tmp_path / "units"),
    )
    (tmp_path / "var-lib-shepherd" / "data").mkdir(parents=True)
    unit = tmp_path / "shepherd-api.service"
    unit.write_text(su.render_api(params))

    proc = subprocess.run(["systemd-analyze", "verify", str(unit)],
                          capture_output=True, text=True, check=False)
    out = proc.stdout + proc.stderr
    assert "is not executable" not in out, out
    # 只挑本单元的行判（机器上别的单元有自己的告警，与本卡无关）
    own = [ln for ln in out.splitlines() if "shepherd-api" in ln]
    assert own == [], out
