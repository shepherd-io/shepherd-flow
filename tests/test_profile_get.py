"""配置读面 · ``shepherd profile get / list / show / registry rebuild``（本卡验收）.

钉住五件事：

1. **`get` 的契约**：一行人读 / `--json` 固定字段 + `schema_version` / 前缀子树 /
   `--all` / `--only-alive`；退出码 ``0/1/2/3``。
2. **来源层是真的**：值来自五层合并，`origin` 是最后一层，之前都在 `shadowed[]`
   里且带 `value`；``SHEPHERD_OVERRIDE_*`` 生效时 L4 在最前、L3 进 shadowed。
3. **`get` 不读 registry**：身份判据是 ``profiles/<id>/profile.yaml`` 存在。
4. **`list` / `show` 以文件为准**：三区列表、索引 orphan（``memory.db::profile_registry``）、
   `PROFILE_METADATA_STALE`。
5. **`registry rebuild --dry-run`（缺省）只打印计划**：不建库、不写行。
6. **旧键别名不说反话**：值来自 ``model.compress_threshold`` 时，新键那一行的
   `value` / `origin` / `deprecated_alias` 都指向旧键那一层；只有旧键 / 只有新键 /
   两者都有 三种态的单测；schema 认得但没写的键不报「键不存在」。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

import pytest
import yaml

from shepherd.profile_cli import profile as profile_cmd

# ── 夹具 · Fixtures ──────────────────────────────────────────────────

ALPHA = {
    "profile": {
        "id": "alpha",
        "name": "阿尔法",
        "icon": "🐺",
        "description": "测试身份",
        "inherits": "default",
    },
    "model": {
        "default": "test-model",
        "provider": "deepseek",
        "context_length": 500000,
    },
    "capabilities": {"toolsets": ["file"], "disabled_tools": []},
    "deployment": {
        "gateway_mode": "standalone",
        "platforms": ["feishu"],
        "feishu": {
            "app_id_env": "FEISHU_APP_ID",
            "app_secret_env": "FEISHU_APP_SECRET",
        },
    },
    "role": "standard",
}

SHARED = {
    "model": {"providers": {"deepseek": {"base_url": "http://legacy.example/v1"}}},
    "language": "zh",
}


def _dump(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


@pytest.fixture()
def home(tmp_path) -> Path:
    """一块隔离的 SHEPHERD_HOME：1 个身份 / 1 个设备目录 / 1 条 orphan。"""
    base = tmp_path / "data"
    _dump(base / "profiles" / "alpha" / "profile.yaml", ALPHA)
    (base / "profiles" / "dev-only").mkdir(parents=True)
    (base / "profiles" / "dev-only" / "device_id").write_text("dev-1", encoding="utf-8")
    _dump(base / "shared.yaml", SHARED)
    _write_index(
        base,
        [
            {
                "id": "ghost",
                "name": "幽灵",
                "status": "draft",
                "model": "ghost-model",
                "gateway_mode": "shared",
            }
        ],
    )
    return base


def _write_index(base: Path, rows: list[dict]) -> None:
    """写派生索引（``memory.db::profile_registry``）的登记行 · Seed the index snapshot."""
    db = base / "data" / "memory.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS profile_registry (
               id TEXT PRIMARY KEY, name TEXT NOT NULL, icon TEXT DEFAULT '🐑',
               description TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'draft',
               inherits TEXT DEFAULT 'default', model TEXT NOT NULL,
               gateway_mode TEXT DEFAULT 'shared', created_at TEXT DEFAULT '',
               updated_at TEXT DEFAULT '', config_hash TEXT, soul_hash TEXT,
               capability_domains TEXT)"""
    )
    for row in rows:
        conn.execute(
            "INSERT OR REPLACE INTO profile_registry "
            "(id, name, status, model, gateway_mode) VALUES (?, ?, ?, ?, ?)",
            (
                row["id"],
                row["name"],
                row.get("status", "draft"),
                row["model"],
                row.get("gateway_mode", "shared"),
            ),
        )
    conn.commit()
    conn.close()


def _ns(**kwargs) -> argparse.Namespace:
    base = {
        "command": "profile",
        "profile_action": "get",
        "id": "alpha",
        "key": None,
        "json": False,
        "all": False,
        "only_alive": False,
        "status": None,
        "base_dir": "~/.shepherd",
    }
    base.update(kwargs)
    return argparse.Namespace(**base)


def _get(home, key=None, **kwargs) -> int:
    return profile_cmd.handle_command(_ns(key=key, base_dir=str(home), **kwargs))


# ── 1. get 的契约 ────────────────────────────────────────────────────


def test_get_key_prints_value_and_origin_layer(home, capsys):
    assert _get(home, "model.context_length") == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("model.context_length = 500000 [L3 profiles/alpha/profile.yaml]")
    assert "生效: startup" in out
    assert "可写: human" in out


def test_get_json_has_every_contract_field(home, capsys):
    assert _get(home, "model.context_length", json=True) == 0
    payload = json.loads(capsys.readouterr().out)
    for field in (
        "key",
        "value",
        "type",
        "origin",
        "shadowed",
        "reload",
        "processes",
        "writable_by",
        "deprecated",
        "dead",
        "refs",
    ):
        assert field in payload, field
    assert payload["schema_version"] == 1
    assert payload["value"] == 500000
    assert payload["origin"] == {
        "layer": "L3",
        "path": "profiles/alpha/profile.yaml",
        "env": None,
        "value": 500000,
    }
    # 内置默认是「不声明窗口」（null）—— 它**是基值**，所以在链上留痕：
    # ``shadowed`` 要能回答「L3 压掉了谁」，答「压掉了 L0 的 null」才是完整的。
    # （覆盖层里的 null 不登记；只有 L0 的 null 登记，见 config_loader._record_layer）
    assert payload["shadowed"] == [
        {"layer": "L0", "path": "DEFAULT_CONFIG", "env": None, "value": None}
    ]


def test_get_env_override_is_l4_and_shadows_l3(home, capsys, monkeypatch):
    monkeypatch.setenv("SHEPHERD_OVERRIDE_MODEL__CONTEXT_LENGTH", "88888")
    assert _get(home, "model.context_length", json=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["value"] == 88888
    assert payload["origin"]["layer"] == "L4"
    assert payload["origin"]["env"] == "SHEPHERD_OVERRIDE_MODEL__CONTEXT_LENGTH"
    assert any(
        shadow["layer"] == "L3" and shadow["value"] == 500000
        for shadow in payload["shadowed"]
    ), "L4 覆盖时 L3 的旧值必须留在 shadowed 里"


def test_get_prefix_returns_subtree(home, capsys):
    assert _get(home, "model") == 0
    out = capsys.readouterr().out
    assert "model/ —— 子树" in out
    assert "model.context_length = 500000" in out
    assert "model.default = test-model" in out
    assert "model.provider = deepseek" in out


def test_get_missing_key_exits_1(home, capsys):
    assert _get(home, "no.such.key") == 1
    assert "键不存在" in capsys.readouterr().err


def test_get_missing_profile_exits_3(home, capsys):
    assert _get(home, "model", id="ghost") == 3
    err = capsys.readouterr().err
    assert "不存在" in err
    assert "profile.yaml" in err
    # 身份判据不读 registry：ghost 有登记，结论仍是「没有配置 = 不存在」
    assert "不是 registry" in err


def test_get_all_has_unknown_and_dead_section(home, capsys):
    assert _get(home, all=True) == 0
    out = capsys.readouterr().out
    assert "未知键 / 死键" in out
    tail = out.split("未知键 / 死键", 1)[1]
    # schema 有、没人读 ⇒ 死键段（压缩四键已接线，不再在这里；
    # 工具可见性三键也已在 `_apply_tool_visibility` 接线）
    assert "context.compression.enabled" not in tail
    assert "capabilities.toolsets" in tail
    assert "capabilities.disabled_tools" not in tail
    # 配置里有、schema 没有 ⇒ 未知键段（`model.providers` 是历史块，零消费者）
    assert "model.providers.deepseek.base_url" in tail


def test_get_all_has_derived_section(home, capsys):
    """三个数都要能查：declared / effective / trigger（派生段）。"""
    assert _get(home, all=True) == 0
    out = capsys.readouterr().out
    assert "派生事实" in out
    assert "context.compression.effective_threshold" in out
    assert "context.compression.threshold_tokens" in out


def test_get_derived_key_single_lookup(home, capsys):
    """派生键能单点查（不是只有 --all 才看得到）。"""
    assert _get(home, "context.compression.threshold_tokens") == 0
    out = capsys.readouterr().out
    assert "threshold_tokens" in out
    # 500000 窗口（≤512 KiB ⇒ 生效阈值上调 0.70）：(500000 − 4096) × 0.70 = 347,132
    assert "347,132" in out


def test_get_only_alive_filters_dead_keys(home, capsys):
    assert _get(home, only_alive=True) == 0
    out = capsys.readouterr().out
    assert "model.context_length" in out
    assert "capabilities.toolsets" not in out
    assert "未知键 / 死键" not in out


# ── 2. list / show 以文件为准 ───────────────────────────────────────


def test_list_has_three_sections(home, capsys):
    assert profile_cmd.handle_command(
        _ns(profile_action="list", base_dir=str(home))
    ) == 0
    out = capsys.readouterr().out
    assert "profiles（身份 · 以 profile.yaml 为准 · 共 1 个）" in out
    assert "device dirs（只有 device_id，不是身份 · 共 1 个）" in out
    assert "registry orphans（有登记、无配置 · 共 1 个）" in out
    assert "阿尔法" in out and "dev-only" in out and "ghost" in out


def test_list_does_not_create_registry(home, capsys):
    (home / "data" / "memory.db").unlink()
    assert profile_cmd.handle_command(
        _ns(profile_action="list", base_dir=str(home))
    ) == 0
    assert "registry orphans（有登记、无配置 · 共 0 个）" in capsys.readouterr().out
    assert not (home / "data" / "memory.db").exists(), "只读命令不得建库"


def test_show_uses_yaml_and_flags_stale_registry(home, capsys):
    _write_index(
        home,
        [{"id": "alpha", "name": "旧名", "status": "active", "model": "old-model"}],
    )
    assert profile_cmd.handle_command(
        _ns(profile_action="show", base_dir=str(home))
    ) == 0
    captured = capsys.readouterr()
    assert "阿尔法" in captured.out
    assert "模型:        test-model (deepseek)" in captured.out
    assert "PROFILE_METADATA_STALE" in captured.err
    assert "old-model" in captured.err
    assert "profile registry rebuild" in captured.err  # 指路改 rebuild（sync 已删）


def test_show_missing_profile_exits_3(home, capsys):
    assert profile_cmd.handle_command(
        _ns(profile_action="show", id="ghost", base_dir=str(home))
    ) == 3
    err = capsys.readouterr().err
    assert "不存在" in err
    assert "orphan" in err


# ── 3. registry rebuild 缺省只打印计划 ──────────────────────────────


def test_registry_rebuild_dry_run_plans_and_does_not_write(home, capsys):
    """``rebuild --dry-run``（缺省）：只打印计划，不写一字节、不建归档."""
    db = home / "data" / "memory.db"
    before = db.read_bytes()
    assert profile_cmd.handle_command(
        _ns(profile_action="registry", registry_action="rebuild", apply=False,
            base_dir=str(home))
    ) == 0
    out = capsys.readouterr().out
    assert "insert=1 update=0 delete=1 capability_purge=0 unreadable=0" in out
    assert "id=alpha" in out and "ghost" in out
    assert db.read_bytes() == before, "dry-run 不得写一个字节"
    assert not (home / "data" / "backups").exists()


def test_registry_rebuild_apply_writes_the_index(home, capsys):
    """``rebuild --apply`` 是索引的唯一写手：孤儿行被清、真 profile 全部入索引."""
    assert profile_cmd.handle_command(
        _ns(profile_action="registry", registry_action="rebuild", apply=True,
            base_dir=str(home))
    ) == 0
    out = capsys.readouterr().out
    assert "inserted=1 updated=0 deleted=1 capability_purged=0" in out
    conn = sqlite3.connect(home / "data" / "memory.db")
    try:
        ids = {row[0] for row in conn.execute("SELECT id FROM profile_registry")}
    finally:
        conn.close()
    assert ids == {"alpha"}


# ── 4. 旧键别名（弃用键）在 get 上不说反话 ─────────────────────────
#
# 现象（本卡）：profile 只写了 ``model.compress_threshold: 0.35`` 时，
# ``get context.compression.threshold`` 报的是 L0 的 0.7，而运行时按 0.35 压缩 ——
# 唯一的取证入口在两个数之间自说自话。三种态都要一致：
#   只有旧键 / 只有新键 / 两者都有（新键赢，旧键 deprecated 且被 shadowed 收录）。


def _alias_profile(
    tmp_path: Path,
    *,
    model: dict | None = None,
    compression: dict | None = None,
) -> Path:
    """一块只放一个 profile 的 SHEPHERD_HOME（按需拼压缩相关键）."""
    base = tmp_path / "alias-home"
    config: dict = {
        "profile": {"id": "alp", "name": "alp"},
        "model": {"default": "deepseek-v4-pro", "provider": "deepseek"},
    }
    config["model"].update(model or {})
    if compression is not None:
        config["context"] = {"compression": compression}
    _dump(base / "profiles" / "alp" / "profile.yaml", config)
    return base


def test_get_new_key_reports_alias_value_and_origin(tmp_path, capsys):
    """只有旧键：新键那一行必须报**别名的值与来源**，不报自己的 L0 默认值."""
    base = _alias_profile(tmp_path, model={"compress_threshold": 0.35})
    assert _get(base, "context.compression.threshold", id="alp") == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith(
        "context.compression.threshold = 0.35 [L3 profiles/alp/profile.yaml]"
    ), out
    assert "← 旧键别名（已弃用）" in out
    assert "model.compress_threshold" in out
    assert "0.5" not in out, "不得再出现新键自己的 L0 默认值（否则就是双份真相）"


def test_get_new_key_from_alias_json_contract(tmp_path, capsys):
    """--json：origin 指向旧键那行，另加 deprecated_alias 字段（机器可读）."""
    base = _alias_profile(tmp_path, model={"compress_threshold": 0.35})
    assert _get(base, "context.compression.threshold", id="alp", json=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["value"] == 0.35
    assert payload["present"] is True
    assert payload["origin"]["layer"] == "L3"
    assert payload["origin"]["path"] == "profiles/alp/profile.yaml"
    assert payload["origin"]["value"] == 0.35
    assert payload["deprecated_alias"] == "model.compress_threshold"
    # 被别名压掉的是新键自己的 L0 默认值 —— 留在 shadowed 里可核对
    assert payload["shadowed"] == [
        {"layer": "L0", "path": "DEFAULT_CONFIG", "env": None, "value": 0.7}
    ]
    # 新键自己没被弃用（弃用的是它指向的旧键）
    assert payload["deprecated"] is False
    assert payload["alias_of"] is None


def test_get_new_key_and_derived_line_agree(tmp_path, capsys):
    """同一屏两行必须是同一个数（本卡的原始现象就在这里自相矛盾）."""
    base = _alias_profile(tmp_path, model={"compress_threshold": 0.35})
    assert _get(base, "context.compression", id="alp") == 0
    out = capsys.readouterr().out
    assert "context.compression.threshold = 0.35 [L3 profiles/alp/profile.yaml]" in out
    assert "context.compression.effective_threshold = 0.35（派生）" in out
    assert "= 0.7 [L0 DEFAULT_CONFIG]" not in out


def test_get_new_key_alone_has_no_alias(tmp_path, capsys):
    """只有新键：照旧报自己那一层，deprecated_alias 为 null."""
    base = _alias_profile(tmp_path, compression={"threshold": 0.42})
    assert _get(base, "context.compression.threshold", id="alp", json=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["value"] == 0.42
    assert payload["origin"]["layer"] == "L3"
    assert payload["deprecated_alias"] is None
    assert payload["shadowed"] == [
        {"layer": "L0", "path": "DEFAULT_CONFIG", "env": None, "value": 0.7}
    ]


def test_get_absent_alias_key_points_at_new_source(tmp_path, capsys):
    """旧键未声明：不报「键不存在」，也不把同名键列进「最近似」."""
    base = _alias_profile(tmp_path, compression={"threshold": 0.42})
    assert _get(base, "model.compress_threshold", id="alp") == 0
    captured = capsys.readouterr()
    assert "键不存在" not in captured.err
    assert "最近似" not in captured.err
    assert "未声明" in captured.out
    assert "新真源 context.compression.threshold = 0.42" in captured.out

    assert _get(base, "model.compress_threshold", id="alp", json=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["present"] is False
    assert payload["value"] is None
    assert payload["deprecated"] is True
    assert payload["alias_of"] == "context.compression.threshold"


def test_get_absent_optional_key_is_not_missing_key(tmp_path, capsys):
    """同上根因（schema 认得、配置没写）：可选键也不再自称「键不存在」."""
    base = _alias_profile(tmp_path)
    assert _get(base, "model.api_key_env", id="alp") == 0
    captured = capsys.readouterr()
    assert "键不存在" not in captured.err
    assert "未声明" in captured.out


def test_get_both_declared_new_key_wins(tmp_path, capsys):
    """两者都有：新键赢；旧键标 deprecated，并在新键的 shadowed 里留痕."""
    base = _alias_profile(
        tmp_path,
        model={"compress_threshold": 0.35},
        compression={"threshold": 0.42},
    )
    assert _get(base, "context.compression.threshold", id="alp", json=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["value"] == 0.42, "新键显式声明时旧键不参与（运行时同判据）"
    assert payload["origin"]["layer"] == "L3"
    assert payload["origin"]["value"] == 0.42
    assert payload["deprecated_alias"] is None
    losers = [entry for entry in payload["shadowed"] if entry.get("key")]
    assert losers == [
        {
            "layer": "L3",
            "path": "profiles/alp/profile.yaml",
            "env": None,
            "value": 0.35,
            "key": "model.compress_threshold",
        }
    ], "被压掉的旧键必须能在 shadowed 里核对"

    # 旧键那一行：仍是 deprecated，但必须说清楚它**不生效**
    assert _get(base, "model.compress_threshold", id="alp") == 0
    old_line = capsys.readouterr().out.strip()
    assert old_line.startswith("model.compress_threshold = 0.35 [L3")
    assert "已弃用 → context.compression.threshold" in old_line
    assert "未生效（新键已声明）" in old_line

    # 反向的 shadowed 留痕：旧键的 JSON 里记下是哪个新键赢了
    assert _get(base, "model.compress_threshold", id="alp", json=True) == 0
    old_payload = json.loads(capsys.readouterr().out)
    assert [entry.get("key") for entry in old_payload["shadowed"]] == [
        "context.compression.threshold"
    ]


# ── 7. 凭据面脱敏（明文清零 · D5）────────────────────────────────────
#
# 判据：**看键名，不看值**。凭据面的值长什么样都不上屏 —— 靠「值看起来像密钥」
# 来脱敏等于把判决权交给攻击者（短令牌 / 纯字母令牌就漏了）。
# 泄漏点不止顶层：``origin`` / ``shadowed[]`` 里各带一份值，子树 JSON 还是一条
# 独立的上屏路径。

PLAINTEXT_TOKEN = "plain-text-flute-token-must-never-be-printed"


def _cred_profile(tmp_path: Path) -> Path:
    """一个**尚未迁移**的身份：明文令牌 + 引用键并存（迁移窗口的真实形态）."""
    base = tmp_path / "cred"
    data = {
        "profile": {"id": "alpha", "name": "阿尔法"},
        "model": {"default": "test-model", "provider": "deepseek"},
        "deployment": {
            "gateway_mode": "standalone",
            "platforms": ["flute"],
            "feishu": {
                "app_id_env": "FEISHU_APP_ID",
                "app_secret_env": "FEISHU_APP_SECRET",
            },
            "flute": {
                "endpoint": "http://127.0.0.1:8765",
                "flute_token": PLAINTEXT_TOKEN,
                "flute_token_env": "FLUTE_TOKEN",
            },
        },
    }
    _dump(base / "profiles" / "alpha" / "profile.yaml", data)
    return base


def test_get_redacts_credential_value_in_human_line(tmp_path, capsys):
    base = _cred_profile(tmp_path)
    assert _get(base, "deployment.flute.flute_token") == 0
    out = capsys.readouterr().out
    assert out.startswith("deployment.flute.flute_token = ***（已脱敏；来源 L3 ")
    assert PLAINTEXT_TOKEN not in out
    assert "可写: none" in out


def test_get_redacts_value_and_origin_value_in_json(tmp_path, capsys):
    base = _cred_profile(tmp_path)
    assert _get(base, "deployment.flute.flute_token", json=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["redacted"] is True
    assert payload["value"] is None
    # 来源条目里也带着一份值 —— 「顶层脱敏、来源明目张胆」不算脱敏
    assert payload["origin"]["value"] is None
    assert all(entry["value"] is None for entry in payload["shadowed"])
    assert PLAINTEXT_TOKEN not in json.dumps(payload, ensure_ascii=False)


def test_get_all_and_subtree_never_print_credentials(tmp_path, capsys):
    base = _cred_profile(tmp_path)
    assert _get(base, all=True) == 0
    assert PLAINTEXT_TOKEN not in capsys.readouterr().out

    assert _get(base, "deployment.flute", json=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["value"]["flute_token"] is None, "值型凭据必须抹掉"
    # 引用键的值是**变量名**（排障必需），不脱敏
    assert payload["value"]["flute_token_env"] == "FLUTE_TOKEN"
    leaves = {leaf["key"]: leaf for leaf in payload["leaves"]}
    assert leaves["deployment.flute.flute_token"]["redacted"] is True
    assert leaves["deployment.flute.flute_token_env"]["redacted"] is False
    assert leaves["deployment.flute.endpoint"]["redacted"] is False


def test_reference_key_shows_the_variable_name(tmp_path, capsys):
    """``get <引用键>` 必须**明文显示**变量名 —— 这正是排障时要看的东西."""
    base = _cred_profile(tmp_path)
    assert _get(base, "deployment.flute.flute_token_env") == 0
    out = capsys.readouterr().out
    assert "deployment.flute.flute_token_env = FLUTE_TOKEN" in out
    assert "已脱敏" not in out
    assert PLAINTEXT_TOKEN not in out, "引用键那一行也不许把值型凭据带出来"


def test_redaction_separates_value_keys_from_reference_keys(home, capsys):
    """一句话核对词表边界：``app_id_env`` / ``app_secret_env`` 是引用 ⇒ 明文显示."""
    assert _get(home, "deployment.feishu.app_id_env") == 0
    assert "FEISHU_APP_ID" in capsys.readouterr().out

    assert _get(home, "deployment.feishu.app_secret_env") == 0
    out = capsys.readouterr().out
    assert "FEISHU_APP_SECRET" in out
    assert "已脱敏" not in out


def test_token_word_boundary_does_not_swallow_budget_numbers(tmp_path, capsys):
    """``model.max_tokens`` 是**预算数字**，不是密钥 —— 词表按词段匹配，不许被抹.

    子串匹配（``"token" in path``）会把 8192 抹成 ``***``：排障时看不出窗口预算、
    doctor 还会对干净实例误报明文凭据。这里同时钉住人读与 JSON 两条上屏路径。
    """
    base = tmp_path / "budget"
    data = {
        "profile": {"id": "alpha", "name": "阿尔法"},
        "model": {"default": "test-model", "provider": "deepseek", "max_tokens": 8192},
    }
    _dump(base / "profiles" / "alpha" / "profile.yaml", data)

    assert _get(base, "model.max_tokens") == 0
    out = capsys.readouterr().out
    assert "model.max_tokens = 8192" in out
    assert "已脱敏" not in out

    assert _get(base, "model.max_tokens", json=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["redacted"] is False
    assert payload["value"] == 8192

