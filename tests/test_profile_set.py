"""配置写面 · ``shepherd profile set``（本卡验收）.

钉住七件事：

1. **最小 diff**：改一个键 ⇒ 只有那一行变；注释、键序、引号、缩进逐字不变。
2. **批量 = 一次写 / 一次校验 / 一份 diff**；``--dry-run`` 不落盘、不产备份。
3. **写前校验**：``validate_config`` error ⇒ 文件与备份一个字节都不动。
4. **权限三档照 schema**：agent 改 ``model.default`` 被拒、改 ``runtime.max_turns`` 通过；
   ``none`` 档不可写；未知键永远 error，且**三类报文各不相同**（凭据 / 豁免命名空间 / 真未知）。
5. **跨 profile 闸**：``--allow-other`` + ``--reason`` + TTY 缺一不可，通过时写 ``audit.db``。
6. **并发不丢更新**（flock）；备份保留最近 10 份；**不同步 registry**。
7. **拒绝而不是猜**：anchor / 多文档 / 重复键 ⇒ 报错退出，文件不动。
"""

from __future__ import annotations

import argparse
import difflib
import os
import sqlite3
import threading
from pathlib import Path

import pytest
import yaml

from shepherd.profile_cli import profile as profile_cmd
from shepherd.profile_cli import set as set_cmd

# ── 夹具 · Fixtures ──────────────────────────────────────────────────

ALPHA_YAML = """\
# 手写配置：这一段注释必须保留
profile:
  id: alpha
  name: 阿尔法   # 行内注释
  icon: "🐺"
model:
  default: test-model
  provider: deepseek
  context_length: 500000   # 窗口（注释不许动）
runtime:
  max_turns: 20
  ack:
    mode: reaction
  streaming: false
capabilities:
  toolsets: [file, terminal]
"""

BETA_YAML = """\
profile:
  id: beta
  name: 贝塔
model:
  default: test-model
  provider: deepseek
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def home(tmp_path, monkeypatch) -> Path:
    """隔离实例：alpha（带注释）/ beta（合法最小配置）。"""
    base = tmp_path / "data"
    _write(base / "profiles" / "alpha" / "profile.yaml", ALPHA_YAML)
    _write(base / "profiles" / "beta" / "profile.yaml", BETA_YAML)
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    monkeypatch.setattr(set_cmd, "_is_tty", lambda: True)
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit.db"))
    for name in list(os.environ):
        if name.startswith("SHEPHERD_OVERRIDE_"):
            monkeypatch.delenv(name, raising=False)
    return base


def _ns(base: Path, **kwargs) -> argparse.Namespace:
    payload = {
        "command": "profile",
        "profile_action": "set",
        "assignments": [],
        "profile": "alpha",
        "dry_run": False,
        "quiet": False,
        "allow_other": False,
        "reason": "",
        "base_dir": str(base),
    }
    payload.update(kwargs)
    return argparse.Namespace(**payload)


def _set(base: Path, *assignments: str, **kwargs) -> int:
    return profile_cmd.handle_command(_ns(base, assignments=list(assignments), **kwargs))


def _alpha(base: Path) -> Path:
    return base / "profiles" / "alpha" / "profile.yaml"


def _backups(base: Path) -> list[Path]:
    return sorted(_alpha(base).parent.glob("profile.yaml.bak.*"))


# ── 1. 最小 diff ─────────────────────────────────────────────────────


def test_set_one_key_only_changes_that_line(home, capsys):
    before = _alpha(home).read_text(encoding="utf-8")
    assert _set(home, "runtime.max_turns=25") == 0
    after = _alpha(home).read_text(encoding="utf-8")

    diff = [
        line
        for line in difflib.unified_diff(
            before.splitlines(), after.splitlines(), lineterm=""
        )
        if line[:1] in "+-" and not line.startswith(("+++", "---"))
    ]
    assert diff == ["-  max_turns: 20", "+  max_turns: 25"]

    # 注释、键序、引号、缩进逐字不变 —— 除被改的那一行外全文相同
    assert after == before.replace("  max_turns: 20", "  max_turns: 25")
    assert "# 手写配置：这一段注释必须保留" in after
    assert "name: 阿尔法   # 行内注释" in after
    assert 'context_length: 500000   # 窗口（注释不许动）' in after
    assert yaml.safe_load(after)["runtime"]["max_turns"] == 25


def test_set_batch_writes_once_with_single_diff(home, capsys):
    assert _set(
        home, "runtime.max_turns=25", "runtime.gateway_timeout=120"
    ) == 0  # agent 档两个键都允许
    text = _alpha(home).read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert data["runtime"]["max_turns"] == 25
    assert data["runtime"]["gateway_timeout"] == 120
    assert len(_backups(home)) == 1  # 一批只落一份备份
    err = capsys.readouterr().err
    assert err.count("profile.yaml (before)") == 1  # 一份 diff


def test_set_dry_run_writes_nothing(home, capsys):
    before = _alpha(home).read_bytes()
    assert _set(home, "runtime.max_turns=25", dry_run=True) == 0
    assert _alpha(home).read_bytes() == before
    assert _backups(home) == []
    err = capsys.readouterr().err
    assert "--dry-run" in err
    assert "  max_turns: 25" in err  # 会产生的改动照样可见


def test_set_without_quiet_prints_diff_to_stderr(home, capsys):
    assert _set(home, "runtime.max_turns=25", quiet=False) == 0
    captured = capsys.readouterr()
    assert "runtime.max_turns" not in captured.out  # stdout 留给脚本
    assert "  max_turns: 25" in captured.err


def test_set_inserts_missing_key_under_existing_block(home):
    assert _set(home, "runtime.ack.text_fallback=false") == 0
    lines = _alpha(home).read_text(encoding="utf-8").splitlines()
    index = lines.index("    mode: reaction")
    assert lines[index + 1] == "    text_fallback: false"
    assert yaml.safe_load(_alpha(home).read_text())["runtime"]["ack"] == {
        "mode": "reaction",
        "text_fallback": False,
    }


def test_set_appends_missing_block_at_eof(home):
    assert _set(home, "flow.avatar.enabled=true", "flow.avatar.max_suspended=3") == 0
    text = _alpha(home).read_text(encoding="utf-8")
    assert text.endswith("flow:\n  avatar:\n    enabled: true\n    max_suspended: 3\n")
    assert yaml.safe_load(text)["flow"]["avatar"] == {
        "enabled": True,
        "max_suspended": 3,
    }
    assert "# 手写配置：这一段注释必须保留" in text


# ── 2. 写前校验：error ⇒ 一个字节都不动 ──────────────────────────────


def test_validation_error_keeps_file_and_backups_untouched(home, capsys):
    before = _alpha(home).read_bytes()
    assert _set(home, "model.provider=nope-provider") == 2
    assert _alpha(home).read_bytes() == before
    assert _backups(home) == []
    err = capsys.readouterr().err
    assert "校验未通过" in err
    assert "未写入" in err


def test_schema_range_error_is_refused(home, capsys):
    before = _alpha(home).read_bytes()
    assert _set(home, "runtime.max_turns=999") == 2
    assert _alpha(home).read_bytes() == before
    err = capsys.readouterr().err
    assert "不得大于" in err


def test_type_error_is_refused(home, capsys):
    before = _alpha(home).read_bytes()
    assert _set(home, "runtime.max_turns=not-a-number") == 2
    assert _alpha(home).read_bytes() == before
    assert "需要整数" in capsys.readouterr().err


# ── 3. 权限三档 ─────────────────────────────────────────────────────


def test_agent_cannot_write_human_tier_key(home, monkeypatch, capsys):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    before = _alpha(home).read_bytes()
    assert _set(home, "model.default=other-model") == 2
    assert _alpha(home).read_bytes() == before
    assert "human 档" in capsys.readouterr().err


def test_agent_may_write_agent_tier_key(home, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    assert _set(home, "runtime.max_turns=30") == 0
    assert yaml.safe_load(_alpha(home).read_text())["runtime"]["max_turns"] == 30


def test_human_terminal_may_write_human_tier_key(home):
    assert _set(home, "model.default=other-model", profile="alpha") == 0
    assert yaml.safe_load(_alpha(home).read_text())["model"]["default"] == "other-model"


def test_none_tier_key_is_refused(home, monkeypatch, capsys):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    assert _set(home, "model.api_key_env=SOME_KEY") == 2
    err = capsys.readouterr().err
    assert "none 档" in err
    assert "profile.env" in err


def test_credential_key_points_at_env_reference(home, monkeypatch, capsys):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    before = _alpha(home).read_bytes()
    assert _set(home, "deployment.flute.flute_token=plain-value") == 2
    assert _alpha(home).read_bytes() == before
    err = capsys.readouterr().err
    assert "flute_token_env" in err
    assert "profile.env" in err


def test_credential_like_value_is_refused(home, monkeypatch, capsys):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    secret = "0123456789abcdefghijklmnopqrstuv"  # 32 位、无空白、字母+数字
    assert _set(home, f"custom.blob={secret}") == 2
    assert "明文凭据" in capsys.readouterr().err


def test_exempt_namespace_is_not_settable_and_says_why(home, monkeypatch, capsys):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    assert _set(home, "deployment.flute.flute_socket=/tmp/bus.sock") == 2
    err = capsys.readouterr().err
    assert "豁免命名空间" in err
    assert "直接编辑 profile.yaml" in err
    assert "未知键" not in err  # 报文不能退化成「未知键」


def test_unknown_key_reports_unknown_and_suggests(home, monkeypatch, capsys):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    assert _set(home, "runtime.max_turnz=3") == 2
    err = capsys.readouterr().err
    assert "未知键" in err
    assert "runtime.max_turns" in err


# ── 4. 目标身份与跨 profile 闸 ───────────────────────────────────────


def test_no_target_refused(home, capsys):
    assert _set(home, "runtime.max_turns=25", profile=None) == 2
    assert "无法确定目标 profile" in capsys.readouterr().err


def test_anonymous_non_tty_refused(home, monkeypatch, capsys):
    monkeypatch.setattr(set_cmd, "_is_tty", lambda: False)
    assert _set(home, "runtime.max_turns=25", profile="alpha") == 2
    assert "非终端调用" in capsys.readouterr().err


def test_missing_profile_exits_3(home, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "ghost")
    assert _set(home, "runtime.max_turns=25", profile=None) == 3


def test_cross_profile_without_reason_refused(home, monkeypatch, capsys):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    assert (
        _set(home, "runtime.max_turns=25", profile="beta", allow_other=True) == 2
    )
    assert "--reason" in capsys.readouterr().err


def test_cross_profile_without_allow_other_refused(home, monkeypatch, capsys):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    assert _set(home, "runtime.max_turns=25", profile="beta", reason="x") == 2
    assert "--allow-other" in capsys.readouterr().err


def test_cross_profile_requires_tty(home, monkeypatch, capsys):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    monkeypatch.setattr(set_cmd, "_is_tty", lambda: False)
    assert (
        _set(
            home,
            "runtime.max_turns=25",
            profile="beta",
            allow_other=True,
            reason="帮 beta 调轮次",
        )
        == 2
    )
    assert "TTY" in capsys.readouterr().err


def test_cross_profile_writes_audit_row(home, monkeypatch, tmp_path):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    assert (
        _set(
            home,
            "runtime.max_turns=25",
            profile="beta",
            allow_other=True,
            reason="帮 beta 调轮次",
        )
        == 0
    )
    beta = yaml.safe_load((home / "profiles" / "beta" / "profile.yaml").read_text())
    assert beta["runtime"]["max_turns"] == 25

    rows = sqlite3.connect(tmp_path / "audit.db").execute(
        "SELECT tool_name, target, reason, decision, operator_profile "
        "FROM self_guard_events"
    ).fetchall()
    assert len(rows) == 1
    tool, target, reason, decision, operator = rows[0]
    assert tool == "profile.set"
    assert target == "profiles/beta/profile.yaml"
    assert "帮 beta 调轮次" in reason
    assert decision == "allow"
    assert operator == "alpha"


# ── 5. 并发 / 备份 / registry ────────────────────────────────────────


def test_concurrent_sets_do_not_lose_updates(home, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    errors: list[BaseException] = []

    def worker(assignment: str) -> None:
        try:
            assert _set(home, assignment) == 0
        except BaseException as exc:  # noqa: BLE001 - 把子线程异常带回主线程
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("runtime.max_turns=31",)),
        threading.Thread(target=worker, args=("runtime.length_continuation_max=7",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    data = yaml.safe_load(_alpha(home).read_text(encoding="utf-8"))
    assert data["runtime"]["max_turns"] == 31
    assert data["runtime"]["length_continuation_max"] == 7


def test_backups_kept_to_ten(home, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    for turn in range(12):
        assert _set(home, f"runtime.max_turns={10 + turn}") == 0
    assert len(_backups(home)) == set_cmd.BACKUP_KEEP


def test_registry_is_not_synced(home):
    (home / "registry.db").unlink(missing_ok=True)
    assert _set(home, "model.default=other-model", profile="alpha") == 0
    data = yaml.safe_load(_alpha(home).read_text())["model"]["default"]
    assert data == "other-model"
    # 写面不建库、不写第二份真源
    assert not (home / "registry.db").exists()


# ── 6. 拒绝而不是猜 ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "content",
    [
        "profile: &p\n  name: a\nmodel:\n  default: m\n  provider: deepseek\ncopy: *p\n",
        "profile:\n  name: a\nmodel:\n  default: m\n---\nmodel:\n  max_tokens: 1\n",
        "profile:\n  name: a\nmodel:\n  default: m\n  provider: deepseek\nruntime:\n  max_turns: 20\n  max_turns: 21\n",
    ],
    ids=["anchor-alias", "multi-doc", "duplicate-key"],
)
def test_unsafe_shapes_are_refused(home, monkeypatch, capsys, content):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    target = home / "profiles" / "alpha" / "profile.yaml"
    target.write_text(content, encoding="utf-8")
    before = target.read_bytes()
    assert _set(home, "runtime.max_turns=25") == 2
    assert target.read_bytes() == before
    assert _backups(home) == []
    assert "拒绝" in capsys.readouterr().err


def test_reload_hint_comes_from_schema(home, monkeypatch, capsys):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    assert _set(home, "runtime.max_turns=26", quiet=False) == 0
    err = capsys.readouterr().err
    assert "startup，需重启 shepherd-alpha.service" in err
    assert "shepherd profile restart alpha" in err

    assert _set(home, "gateway.feishu.tool_display.mode=txt", quiet=False) == 0
    assert "live，写文件即生效" in capsys.readouterr().err


# ── 7. 文本编辑的边界行为 · yaml_edit edge cases ────────────────────


def test_replacing_quoted_value_keeps_inline_comment(home, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    target = home / "profiles" / "alpha" / "profile.yaml"
    target.write_text(
        ALPHA_YAML.replace('  icon: "🐺"', '  icon: "🐺"   # 图标'),
        encoding="utf-8",
    )
    # 通过 profile.* 走不到 set（豁免命名空间）⇒ 直接验 yaml_edit 的文本行为
    from shepherd.profile_cli import yaml_edit

    new_text = yaml_edit.set_path(
        target.read_text(encoding="utf-8"), ["model", "max_tokens"], 2048
    )
    assert '  icon: "🐺"   # 图标' in new_text
    assert "  max_tokens: 2048\n" in new_text
    assert yaml.safe_load(new_text)["model"]["max_tokens"] == 2048


def test_yaml_edit_appends_to_file_without_trailing_newline():
    from shepherd.profile_cli import yaml_edit

    new_text = yaml_edit.set_path("runtime:\n  max_turns: 20", ["flow", "avatar", "enabled"], True)
    assert new_text.endswith("flow:\n  avatar:\n    enabled: true\n")
    assert yaml.safe_load(new_text)["runtime"]["max_turns"] == 20


def test_yaml_edit_quotes_values_that_yaml_would_reinterpret():
    from shepherd.profile_cli import yaml_edit

    new_text = yaml_edit.set_path("model:\n  max_tokens: 1\n", ["model", "max_tokens"], 2048)
    assert new_text == "model:\n  max_tokens: 2048\n"
    quoted = yaml_edit.set_path("model:\n  default: old\n", ["model", "default"], "true")
    assert yaml.safe_load(quoted)["model"]["default"] == "true"  # 字符串，不是布尔


def test_yaml_edit_refuses_block_scalar_and_object_overwrite():
    from shepherd.profile_cli import yaml_edit

    with pytest.raises(yaml_edit.EditRefused, match="多行标量"):
        yaml_edit.set_path(
            "model:\n  default: old\n  note: |\n    a\n    b\n",
            ["model", "default"],
            "new",
        )
    with pytest.raises(yaml_edit.EditRefused, match="对象"):
        yaml_edit.set_path("model:\n  default: old\n", ["model"], "new")
