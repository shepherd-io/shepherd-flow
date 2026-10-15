"""模型预设定单 —— 分组结构 / 合并去重 / 默认项优先级 / 宽容读 / 红线。

覆盖（卡片验收 A4）：

  C1 分组结构      —— ``as_map()`` 就是「可读的分组结构」
  C2 合并与去重    —— 内置在前、实例追加在后、同名去重、内置优先
  C3 默认项优先级  —— ``model.default`` > 该组 ``recommended`` > 无
  C4 宽容读        —— 空 / 缺失 / 形状不对的实例配置**一律不报错**
  C5 红线          —— 名单里无内网端点 / 无绝对路径 / 无 http 明文端点
  C6 结构不变量    —— 重复 id、一组多条 ``recommended`` ⇒ 早响（CatalogError）
  C7 入口          —— ``main --json`` 能出机器可读结构；**调不到 ≠ 没有**
  C8 行协议        —— ``--lines``（安装器菜单读它）：**键=值**、空字段省略、三种结果可区分

不回归（正向对照）：``load_catalog(None)`` 与 ``load_catalog({})`` 必须逐字同构 ——
「没有实例配置」与「实例配置里没有模型」是两回事，但都**不该**改变内置名单。
"""

from __future__ import annotations

import json
import re

import pytest

from shepherd.providers import model_catalog as mc
from shepherd.providers.model_catalog import (
    CATALOG,
    UNGROUPED_ID,
    UNGROUPED_LABEL,
    CatalogError,
    ProviderEntry,
    load_catalog,
    main,
    render_lines,
    validate_catalog,
)


def _group(catalog, group_id) -> mc.CatalogGroup:
    for g in catalog.groups:
        if g.id == group_id:
            return g
    raise AssertionError(f"分组不存在：{group_id!r}（现有：{[g.id for g in catalog.groups]}）")


def _ids(catalog, group_id):
    return _group(catalog, group_id).model_ids()


# ══════════════════════════════════════════════════════════════════════
# C1 · 分组结构可读
# ══════════════════════════════════════════════════════════════════════


class TestGroupedStructure:
    def test_as_map_is_grouped_triples(self):
        """``{提供商 id → [(模型 id, 展示名, 该组默认)]}``（验收 1 的口径）。"""
        catalog = load_catalog()
        as_map = catalog.as_map()

        assert list(as_map) == [p.id for p in CATALOG]   # 顺序 = 内置顺序
        assert all(isinstance(v, list) for v in as_map.values())
        for models in as_map.values():
            for item in models:
                assert isinstance(item, tuple) and len(item) == 3
                model_id, label, is_default = item
                assert isinstance(model_id, str) and model_id
                assert label                      # 展示名非空（空则退回 id）
                assert isinstance(is_default, bool)

    def test_every_builtin_provider_is_a_group(self):
        catalog = load_catalog()
        assert {g.id for g in catalog.groups} == {p.id for p in CATALOG}

    def test_group_carries_label_and_hint_and_models(self):
        catalog = load_catalog()
        deepseek = _group(catalog, "deepseek")
        assert deepseek is not None
        assert deepseek.label == "DeepSeek"
        assert deepseek.hint                        # 一句话说明（菜单第一级要显示）
        assert deepseek.model_ids()                 # 有候选

    def test_models_carry_label_note_and_origin(self):
        catalog = load_catalog()
        for group in catalog.groups:
            for model in group.models:
                assert model.id
                assert model.label
                assert model.origin in (mc.ORIGIN_CATALOG, mc.ORIGIN_INSTANCE)
                if model.origin == mc.ORIGIN_CATALOG:
                    assert model.note            # 内置条目都要有一句话定位

    def test_catalog_is_not_empty(self):
        """首装（无实例配置）也有内容 —— 这正是本卡存在的理由。"""
        catalog = load_catalog()
        assert catalog.is_empty() is False
        assert sum(len(g.models) for g in catalog.groups) >= len(CATALOG)


# ══════════════════════════════════════════════════════════════════════
# C2 · 合并与去重（内置 ∪ 实例）
# ══════════════════════════════════════════════════════════════════════


class TestMergeWithInstanceConfig:
    def test_instance_models_are_appended_after_builtin(self):
        builtin_ids = _ids(load_catalog(), "deepseek")
        catalog = load_catalog(
            {"providers": {"deepseek": {"models": ["my-custom-model"]}}}
        )
        merged = _ids(catalog, "deepseek")
        assert merged[: len(builtin_ids)] == builtin_ids      # 内置在前
        assert merged[len(builtin_ids):] == ["my-custom-model"]  # 实例追加在后

    def test_appended_model_is_marked_as_instance_origin(self):
        catalog = load_catalog(
            {"providers": {"deepseek": {"models": ["my-custom-model"]}}}
        )
        model = _group(catalog, "deepseek").find("my-custom-model")
        assert model is not None
        assert model.origin == mc.ORIGIN_INSTANCE
        assert model.recommended is False

    def test_same_name_is_deduped_and_builtin_wins(self):
        catalog = load_catalog(
            {"providers": {"deepseek": {"models": ["deepseek-chat", "deepseek-chat"]}}}
        )
        ids = _ids(catalog, "deepseek")
        assert ids.count("deepseek-chat") == 1
        model = _group(catalog, "deepseek").find("deepseek-chat")
        assert model.origin == mc.ORIGIN_CATALOG                 # 内置优先
        assert model.label == "DeepSeek Chat"                    # 保留内置展示名

    def test_unknown_provider_gets_its_own_group(self):
        catalog = load_catalog(
            {"providers": {"selfhosted": {"models": ["local-model"]}}}
        )
        group = _group(catalog, "selfhosted")
        assert group is not None
        assert group.label == "selfhosted"        # 名单里没有 ⇒ 标题退回 id
        assert group.model_ids() == ["local-model"]

    def test_instance_groups_come_after_builtin_groups(self):
        catalog = load_catalog(
            {"providers": {"zzz-vendor": {"models": ["m"]}}}
        )
        assert catalog.groups[-1].id == "zzz-vendor"
        assert [g.id for g in catalog.groups[:-1]] == [p.id for p in CATALOG]

    def test_fallback_models_land_in_the_model_provider_group(self):
        catalog = load_catalog(
            {
                "model": {"provider": "deepseek", "fallback": ["my-fallback-model"]},
            }
        )
        assert "my-fallback-model" in _ids(catalog, "deepseek")
        assert mc.UNGROUPED_ID not in [g.id for g in catalog.groups]

    def test_fallback_without_provider_goes_to_ungrouped_group(self):
        catalog = load_catalog({"model": {"fallback": ["my-fallback-model"]}})
        group = _group(catalog, UNGROUPED_ID)
        assert group is not None
        assert group.label == UNGROUPED_LABEL
        assert group.model_ids() == ["my-fallback-model"]

    def test_model_default_is_a_candidate_too(self):
        """``model.default`` 是实例声明的模型名 ⇒ 必须仍可选（原安装器行为）。"""
        catalog = load_catalog(
            {"model": {"provider": "deepseek", "default": "my-default-model"}}
        )
        assert "my-default-model" in _ids(catalog, "deepseek")
        assert catalog.default == "my-default-model"

    def test_model_already_listed_is_not_duplicated(self):
        catalog = load_catalog(
            {
                "providers": {"deepseek": {"models": ["deepseek-chat"]}},
                "model": {"provider": "deepseek", "fallback": ["deepseek-chat"]},
            }
        )
        assert _ids(catalog, "deepseek").count("deepseek-chat") == 1


# ══════════════════════════════════════════════════════════════════════
# C3 · 默认项优先级
# ══════════════════════════════════════════════════════════════════════


class TestDefaultResolution:
    def test_without_instance_config_group_default_is_the_recommended_one(self):
        catalog = load_catalog()
        for group in catalog.groups:
            recommended = [m.id for m in group.models if m.recommended]
            assert group.default == recommended[0]
            assert group.default_source == mc.SOURCE_CATALOG

    def test_without_instance_config_there_is_no_global_default(self):
        """不替你猜：没有 ``model.default`` ⇒ 全局默认为空（调用方自己决定）。"""
        catalog = load_catalog()
        assert catalog.default == ""
        assert catalog.default_source == ""
        assert catalog.default_provider == ""

    def test_model_default_beats_recommended(self):
        catalog = load_catalog(
            {"model": {"provider": "deepseek", "default": "deepseek-v4-pro"}}
        )
        group = _group(catalog, "deepseek")
        assert group.default == "deepseek-v4-pro"
        assert group.default_source == mc.SOURCE_INSTANCE_DEFAULT
        # 该组内置的 recommended 仍在名单里，只是不再是默认
        assert "deepseek-flash" in group.model_ids()
        assert group.find("deepseek-flash").recommended is True

    def test_global_default_is_located_with_its_provider(self):
        catalog = load_catalog(
            {"providers": {"moonshot": {"models": []}}, "model": {"default": "kimi-k2"}}
        )
        assert catalog.default == "kimi-k2"
        assert catalog.default_provider == "moonshot"

    def test_unknown_default_still_becomes_a_candidate(self):
        """``model.default`` 是实例声明 ⇒ 落进候选（不丢），归入兜底分组。

        与安装器既有行为对齐：候选 = 供应商 models + fallback + default
        （现状 ``model_candidates()`` 会把 default 插进候选，本层同样不丢）。
        """
        catalog = load_catalog({"model": {"default": "ghost-model-xyz"}})
        assert catalog.default == "ghost-model-xyz"
        assert catalog.default_provider == UNGROUPED_ID
        assert _group(catalog, UNGROUPED_ID).model_ids() == ["ghost-model-xyz"]
        assert _group(catalog, UNGROUPED_ID).default == "ghost-model-xyz"
        assert _group(catalog, UNGROUPED_ID).default_source == mc.SOURCE_INSTANCE_DEFAULT
        # 其它分组的默认不受影响（各自退回目录的 recommended）
        assert _group(catalog, "deepseek").default == "deepseek-flash"

    def test_other_groups_keep_catalog_defaults_when_instance_default_is_elsewhere(self):
        catalog = load_catalog({"model": {"provider": "moonshot", "default": "kimi-k2"}})
        assert catalog.default == "kimi-k2"
        for group in catalog.groups:
            if group.id == "moonshot":
                continue
            assert group.default_source == mc.SOURCE_CATALOG

    def test_every_group_default_is_one_of_its_own_candidates(self):
        catalog = load_catalog({"model": {"default": "kimi-k2"}})
        for group in catalog.groups:
            if group.default:
                assert group.default in group.model_ids()
                assert group.default_source in (
                    mc.SOURCE_CATALOG,
                    mc.SOURCE_INSTANCE_DEFAULT,
                )
            else:
                assert group.default_source == ""

    def test_to_dict_exposes_defaults_per_group(self):
        payload = load_catalog({"model": {"default": "kimi-k2"}}).to_dict()
        assert payload["default"] == "kimi-k2"
        assert payload["default_provider"] == "moonshot"
        by_id = {p["id"]: p for p in payload["providers"]}
        assert by_id["moonshot"]["default"] == "kimi-k2"
        assert by_id["deepseek"]["default"] == "deepseek-flash"
        assert payload["empty"] is False
        flagged = [m for m in by_id["moonshot"]["models"] if m["is_default"]]
        assert [m["id"] for m in flagged] == ["kimi-k2"]


# ══════════════════════════════════════════════════════════════════════
# C4 · 宽容读：空 / 缺失 / 形状不对 ⇒ 不报错
# ══════════════════════════════════════════════════════════════════════


class TestTolerantReads:
    def test_missing_or_empty_config_returns_pure_builtin(self):
        baseline = load_catalog().as_map()
        assert load_catalog(None).as_map() == baseline
        assert load_catalog({}).as_map() == baseline

    @pytest.mark.parametrize(
        "cfg",
        [
            {"providers": None, "model": None},
            {"providers": "not-a-dict", "model": "not-a-dict"},
            {"providers": 5, "model": 5},
            {"providers": {}, "model": {}},
            {"providers": {"a": None}, "model": {"fallback": None}},
            {"providers": {"a": "string-not-dict"}},
            {"providers": {"a": {"models": None}}},
            {"providers": {"a": {"models": 123}}},
            {"providers": {"a": {"models": {}}}},
            {"providers": {"a": {"models": ["ok-model", 7, None, {"x": 1}, ""]}}},
            {"model": {"provider": "", "default": "", "fallback": []}},
            {"model": {"provider": None, "default": None, "fallback": None}},
            {"model": {"fallback": "single-string-model"}},
            {"model": {"fallback": [None, 3, ""]}},
        ],
    )
    def test_broken_instance_config_never_raises(self, cfg):
        catalog = load_catalog(cfg)          # 不抛异常即通过
        assert catalog.is_empty() is False   # 内置名单仍在
        assert {"deepseek"} <= {g.id for g in catalog.groups}

    def test_unsorted_provider_keys_are_read_in_deterministic_order(self):
        cfg = {
            "providers": {
                "zzz": {"models": ["m-z"]},
                "aaa": {"models": ["m-a"]},
            }
        }
        tail = [g.id for g in load_catalog(cfg).groups if g.id in ("aaa", "zzz")]
        assert tail == ["aaa", "zzz"]

    def test_non_dict_config_object_is_ignored(self):
        assert load_catalog("not-a-dict").as_map() == load_catalog().as_map()
        assert load_catalog([]).as_map() == load_catalog().as_map()

    def test_set_declared_models_are_read_in_sorted_order(self):
        """集合没有顺序 ⇒ 排序后读（菜单顺序必须可复现，不能随哈希漂）。"""
        cfg = {"providers": {"a": {"models": {"m-b", "m-a", "m-c"}}}}
        assert _ids(load_catalog(cfg), "a") == ["m-a", "m-b", "m-c"]


# ══════════════════════════════════════════════════════════════════════
# C5 · 开源仓红线：名单里不得出现内网端点 / 绝对路径 / http 明文
# ══════════════════════════════════════════════════════════════════════

_PRIVATE_IPV4 = re.compile(
    r"(?:^|[^\d])(?:10|127|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}"
)
_FORBIDDEN_TOKENS = (
    "localhost",
    "0.0.0.0",
    "://",
    "/home/",
    "/Users/",
    "C:\\",
    ".local",
    ".internal",
    ".corp",
    "intranet",
    "内网",
    "实例名",
)


def _catalog_texts():
    for provider in CATALOG:
        yield provider.id, provider.label, provider.hint
        for model in provider.models:
            yield model.id, model.label, model.note


class TestRedLines:
    def test_no_forbidden_token_in_catalog(self):
        for texts in _catalog_texts():
            for text in texts:
                low = text.lower()
                for token in _FORBIDDEN_TOKENS:
                    assert token not in low, f"红线命中：{token} in {text!r}"

    def test_no_private_ipv4_anywhere(self):
        for texts in _catalog_texts():
            for text in texts:
                assert not _PRIVATE_IPV4.search(text), f"疑似内网地址：{text!r}"

    def test_model_ids_are_plain_names(self):
        """模型名 = 落进配置的值 ⇒ 不含空格 / 路径分隔符 / 引号。"""
        for provider in CATALOG:
            for model in provider.models:
                assert model.id == model.id.strip()
                assert " " not in model.id
                assert "/" not in model.id and "\\" not in model.id
                assert '"' not in model.id and "'" not in model.id


# ══════════════════════════════════════════════════════════════════════
# C6 · 结构不变量（早响，不做出处校验）
# ══════════════════════════════════════════════════════════════════════


class TestStructuralInvariants:
    def test_builtin_catalog_is_valid(self):
        validate_catalog()               # 不应抛

    def test_every_provider_has_at_most_one_recommended(self):
        for provider in CATALOG:
            assert sum(1 for m in provider.models if m.recommended) <= 1

    def test_ids_are_unique(self):
        provider_ids = [p.id for p in CATALOG]
        assert len(provider_ids) == len(set(provider_ids))
        for provider in CATALOG:
            model_ids = [m.id for m in provider.models]
            assert len(model_ids) == len(set(model_ids))

    def test_catalog_has_no_empty_id_or_model(self):
        for provider in CATALOG:
            assert provider.id
            assert provider.models, f"{provider.id} 是空分组"
            assert all(m.id for m in provider.models)

    def test_duplicate_provider_id_is_rejected(self):
        broken = (
            ProviderEntry(id="dup", models=(mc.ModelEntry(id="m1"),)),
            ProviderEntry(id="dup", models=(mc.ModelEntry(id="m2"),)),
        )
        with pytest.raises(CatalogError):
            validate_catalog(broken)

    def test_duplicate_model_id_in_one_provider_is_rejected(self):
        broken = (
            ProviderEntry(id="p", models=(mc.ModelEntry(id="m"), mc.ModelEntry(id="m"))),
        )
        with pytest.raises(CatalogError):
            validate_catalog(broken)

    def test_two_recommended_in_one_provider_is_rejected(self):
        broken = (
            ProviderEntry(
                id="p",
                models=(
                    mc.ModelEntry(id="m1", recommended=True),
                    mc.ModelEntry(id="m2", recommended=True),
                ),
            ),
        )
        with pytest.raises(CatalogError):
            validate_catalog(broken)

    def test_empty_ids_are_rejected(self):
        with pytest.raises(CatalogError):
            validate_catalog((ProviderEntry(id="", models=()),))
        with pytest.raises(CatalogError):
            validate_catalog((ProviderEntry(id="p", models=(mc.ModelEntry(id=""),)),))

    def test_missing_source_is_not_an_error(self):
        """🔴 出处缺失**不许**报错（名单可持续完善；硬报错会卡住补名单的人）。"""
        entry = mc.ModelEntry(id="m", label="M")   # 无 note / 无出处
        validate_catalog((ProviderEntry(id="p", models=(entry,)),))

    def test_tolerant_read_still_validates_the_builtin_catalog(self, monkeypatch):
        monkeypatch.setattr(
            mc,
            "CATALOG",
            (ProviderEntry(id="p", models=(mc.ModelEntry(id=""),)),),
        )
        with pytest.raises(CatalogError):
            load_catalog({"providers": None})


# ══════════════════════════════════════════════════════════════════════
# C7 · 最小入口（安装器内联 python 用）
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture()
def empty_home(tmp_path, monkeypatch):
    """隔离的空实例目录 —— 用例**不得**依赖真实 ``SHEPHERD_HOME``。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    return tmp_path


class TestMainEntry:
    def test_json_entry_point_emits_readable_structure(self, empty_home, capsys):
        assert main(["--json"]) == mc.EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["instance_config"]["loaded"] is True
        assert {p["id"] for p in payload["providers"]} == {p.id for p in CATALOG}
        assert payload["default"] == ""            # 不替你猜

    def test_json_is_valid_with_broken_stdout_free_of_extras(self, empty_home, capsys):
        main(["--json"])
        out = capsys.readouterr().out
        json.loads(out)                            # 纯 JSON（stderr 另有说明）

    def test_home_dir_is_honoured(self, tmp_path, capsys):
        (tmp_path / "shared.yaml").write_text(
            "providers:\n"
            "  deepseek:\n"
            "    models:\n"
            "      - my-custom-model\n"
            "model:\n"
            "  provider: deepseek\n"
            "  default: my-custom-model\n",
            encoding="utf-8",
        )
        assert main(["--json", "--home", str(tmp_path)]) == mc.EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        ids = [
            m["id"]
            for p in payload["providers"]
            if p["id"] == "deepseek"
            for m in p["models"]
        ]
        assert "my-custom-model" in ids
        assert payload["default"] == "my-custom-model"
        assert payload["default_source"] == mc.SOURCE_INSTANCE_DEFAULT

    def test_text_view_mentions_groups_and_defaults(self, empty_home, capsys):
        assert main([]) == mc.EXIT_OK
        out = capsys.readouterr().out
        assert "DeepSeek" in out
        assert "deepseek-flash" in out
        assert "全局默认：无" in out

    def test_text_view_of_ungrouped_group_has_no_empty_parens(self, capsys, monkeypatch):
        import shepherd.config_loader as config_loader

        monkeypatch.setattr(
            config_loader,
            "load_instance_config",
            lambda *_a, **_k: {"model": {"fallback": ["my-fallback-model"]}},
        )
        assert main([]) == mc.EXIT_OK
        out = capsys.readouterr().out
        assert "（）" not in out
        assert UNGROUPED_LABEL in out
        assert "my-fallback-model" in out

    def test_unreadable_instance_config_is_explicit_and_not_silent(
        self, monkeypatch, capsys
    ):
        """🔴「调不到 ≠ 没有」：读不到 ⇒ 非零退出 + stderr 带原因，且内置名单照给。"""

        def _boom(*_args, **_kwargs):
            raise RuntimeError("yaml is missing in this interpreter")

        import shepherd.config_loader as config_loader

        monkeypatch.setattr(config_loader, "load_instance_config", _boom)
        rc = main(["--json"])
        captured = capsys.readouterr()

        assert rc == mc.EXIT_UNREADABLE
        assert "调不到" in captured.err
        assert "yaml is missing" in captured.err
        payload = json.loads(captured.out)          # 内置名单仍然给出
        assert payload["instance_config"]["loaded"] is False
        assert payload["empty"] is False

    def test_import_failure_of_config_loader_is_reported(self, monkeypatch, capsys):
        import builtins

        real_import = builtins.__import__

        def _fake_import(name, *args, **kwargs):
            if name == "shepherd.config_loader":
                raise ImportError("no yaml module")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _fake_import)
        rc = main(["--json"])
        captured = capsys.readouterr()
        assert rc == mc.EXIT_UNREADABLE
        assert "no yaml module" in captured.err
        json.loads(captured.out)


# ══════════════════════════════════════════════════════════════════════
# C8 · 行协议 —— 安装器菜单的机器接口（纯 shell 可读，不引 jq）
# ══════════════════════════════════════════════════════════════════════

#: 单值行（值没有键）—— 其余行的每个字段都必须是 ``键=值``
SINGLE_VALUE_KINDS = ("protocol", "status", "reason", "empty")


def _protocol_lines(text: str) -> list[tuple[str, dict[str, str]]]:
    """拆行协议 ⇒ ``[(kind, 字段 dict)]``；单值行落进 ``value`` 键。

    测试侧按**安装器同一套口径**解析（制表符切字段、``键=值`` 取键），于是协议一旦
    悄悄改成位置字段、或某个值里混进制表符，这里就会先红。
    """
    out: list[tuple[str, dict[str, str]]] = []
    for raw in text.splitlines():
        if not raw:
            continue
        cells = raw.split("\t")
        kind, fields = cells[0], cells[1:]
        kv: dict[str, str] = {}
        for cell in fields:
            key, _, value = cell.partition("=")
            kv[key if value else "value"] = value or key
        out.append((kind, kv))
    return out


def _records(lines: list[tuple[str, dict[str, str]]], kind: str) -> list[dict[str, str]]:
    return [kv for k, kv in lines if k == kind]


class TestProviderMenuDefault:
    """一级菜单（提供商）的默认项 —— 与 ``default_provider``（默认模型在哪组）分开算。"""

    def test_without_instance_default_it_is_the_first_group_with_a_default(self):
        catalog = load_catalog()
        assert catalog.provider_menu_default() == (CATALOG[0].id, mc.SOURCE_CATALOG)

    def test_instance_default_wins_and_carries_its_source(self):
        catalog = load_catalog(
            {"model": {"provider": "moonshot", "default": "kimi-k2"}}
        )
        assert catalog.provider_menu_default() == (
            "moonshot",
            mc.SOURCE_INSTANCE_DEFAULT,
        )

    def test_a_catalog_without_any_default_does_not_invent_one(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(
            mc, "CATALOG", (ProviderEntry(id="x", models=(mc.ModelEntry(id="m1"),)),)
        )
        catalog = load_catalog()
        assert catalog.provider_menu_default() == ("", "")
        assert [g.default for g in catalog.groups] == [""]

    def test_to_dict_exposes_it(self):
        payload = load_catalog().to_dict()
        assert payload["provider_menu_default"] == CATALOG[0].id
        assert payload["provider_menu_default_source"] == mc.SOURCE_CATALOG


class TestLineProtocol:
    def test_header_then_empty_then_defaults(self):
        lines = _protocol_lines(render_lines(load_catalog()))
        assert [k for k, _ in lines[:3]] == ["protocol", "status", "empty"]
        assert _records(lines, "protocol")[0]["value"] == mc.LINE_PROTOCOL_VERSION
        assert _records(lines, "status")[0]["value"] == mc.LINE_STATUS_OK
        assert _records(lines, "empty")[0]["value"] == "0"
        # 没有实例默认 ⇒ 该行只剩 kind（键省略，不写空值）
        assert _records(lines, "default") == [{}]

    def test_every_record_is_kind_plus_key_value_cells(self):
        """🔴 回归：**位置字段**曾在 shell 侧被 IFS 的空白规则吞掉空字段 ⇒ 全用键值对。"""
        catalog = load_catalog(
            {"providers": {"vendor-x": {"models": ["model-alpha"]}}}
        )
        for raw in render_lines(catalog).splitlines():
            assert "\t\t" not in raw, raw
            cells = raw.split("\t")
            assert all(cells), raw
            if cells[0] in SINGLE_VALUE_KINDS:
                assert len(cells) == 2 and "=" not in cells[1], raw
                continue
            for cell in cells[1:]:
                key, sep, value = cell.partition("=")
                assert sep and key and value, raw

    def test_group_records_carry_id_label_and_defaults(self):
        catalog = load_catalog({"providers": {"vendor-x": {"models": ["model-alpha"]}}})
        groups = {r["id"]: r for r in _records(_protocol_lines(render_lines(catalog)), "group")}
        assert groups["deepseek"]["label"] == "DeepSeek"
        assert groups["deepseek"]["default"] == "deepseek-flash"
        assert groups["deepseek"]["default_source"] == mc.SOURCE_CATALOG
        # 实例声明的组没有 hint / 没有默认项 ⇒ 键省略（不是空值）
        assert groups["vendor-x"]["label"] == "vendor-x"
        assert "hint" not in groups["vendor-x"]
        assert "default" not in groups["vendor-x"]

    def test_model_records_carry_flags_and_origin(self):
        catalog = load_catalog({"model": {"provider": "deepseek", "default": "deepseek-chat"}})
        models = {r["id"]: r for r in _records(_protocol_lines(render_lines(catalog)), "model")}
        assert models["deepseek-chat"]["group"] == "deepseek"
        assert models["deepseek-chat"]["is_default"] == "1"
        assert models["deepseek-flash"]["is_default"] == "0"
        assert models["deepseek-flash"]["recommended"] == "1"
        assert models["deepseek-flash"]["origin"] == mc.ORIGIN_CATALOG

    def test_provider_menu_default_record_carries_source(self):
        lines = _protocol_lines(render_lines(load_catalog()))
        assert _records(lines, "provider_menu_default") == [
            {"id": CATALOG[0].id, "source": mc.SOURCE_CATALOG}
        ]

    def test_tabs_and_newlines_in_values_never_split_a_record(self):
        """值里的制表符 / 换行会把行结构撕碎 ⇒ 必须压成空格（绝不静默丢内容）。"""
        catalog = load_catalog({"providers": {"x": {"models": ["a\tb", "c\nd"]}}})
        lines = _protocol_lines(render_lines(catalog))
        ids = [r["id"] for r in _records(lines, "model")]
        assert "a b" in ids and "c d" in ids
        assert all("\t" not in i and "\n" not in i for i in ids)


class TestLinesEntry:
    def test_lines_entry_point_emits_the_protocol(self, empty_home, capsys):
        assert main(["--lines"]) == mc.EXIT_OK
        lines = _protocol_lines(capsys.readouterr().out)
        assert _records(lines, "status")[0]["value"] == mc.LINE_STATUS_OK
        assert {r["id"] for r in _records(lines, "group")} == {p.id for p in CATALOG}
        assert _records(lines, "model"), "候选必须随协议一起给出"

    def test_unreadable_status_carries_the_reason(self, empty_home, monkeypatch, capsys):
        """🔴「调不到 ≠ 没有」：读不到 ⇒ ``status=unreadable`` + ``reason``（原因不许丢）。"""

        def _boom(*_args, **_kwargs):
            raise RuntimeError("yaml is missing in this interpreter")

        import shepherd.config_loader as config_loader

        monkeypatch.setattr(config_loader, "load_instance_config", _boom)
        rc = main(["--lines"])
        lines = _protocol_lines(capsys.readouterr().out)
        assert rc == mc.EXIT_UNREADABLE
        assert _records(lines, "status")[0]["value"] == mc.LINE_STATUS_UNREADABLE
        assert "yaml is missing" in _records(lines, "reason")[0]["value"]

    def test_empty_catalog_is_stated_not_implied(self, empty_home, monkeypatch, capsys):
        """框架**说没有**候选 ⇒ ``ok`` + ``empty 1``（与「调不到」分开，调用方据此分流）。"""
        monkeypatch.setattr(mc, "CATALOG", ())
        rc = main(["--lines"])
        lines = _protocol_lines(capsys.readouterr().out)
        assert rc == mc.EXIT_OK
        assert _records(lines, "status")[0]["value"] == mc.LINE_STATUS_OK
        assert _records(lines, "empty")[0]["value"] == "1"
        assert _records(lines, "model") == []
        assert _records(lines, "reason") == []
