"""i18n 单测 · i18n unit tests (docs/design/i18n.md).

覆盖 · Coverage:
- LocaleManager 语言回退：zh 缺 key → en 兜底；双缺 → key 名 + 开发期告警日志
- 插值：{var} str.format（含缺参不崩溃）
- `locales check` 同步校验：en/zh key 集合一致（一致 pass / 不一致 fail）
- CLI：python -m shepherd.locales check 退出码
- 迁移回归：approval.* / story.* key 在 en+zh 都存在
- 协议常量占位符的**窄豁免**：{marker_open}/{marker_close} 不算混排，且豁免
  不掩盖真实混排、不构成整段/整键豁免
- steer 标记逐字一致：语言文件不硬写 marker 原文，渲染结果 == 代码常量
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from shepherd.locales import (
    _PROTOCOL_PLACEHOLDERS,
    LocaleManager,
    check_locales_sync,
    check_no_mixed_language,
    flatten_keys,
    locales_dir,
    main,
)


# ═══════════════════════════════════════════════════════
# Fixtures · 临时 locales 目录（模拟 zh 缺 key 场景）
# ═══════════════════════════════════════════════════════

@pytest.fixture
def partial_locales_dir(tmp_path):
    """en 有 only_en key、zh 缺该 key 的临时语言目录."""
    (tmp_path / "en.yaml").write_text(
        'gateway:\n  start: "Gateway {profile}"\nonly_en: "English-only string"\n',
        encoding="utf-8",
    )
    (tmp_path / "zh.yaml").write_text(
        'gateway:\n  start: "网关 {profile}"\n',
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def mismatched_locales_dir(tmp_path):
    """zh 与 en key 集合不一致（zh 缺 only_en、多 extra_key）."""
    (tmp_path / "en.yaml").write_text(
        'gateway:\n  start: "Gateway {profile}"\nonly_en: "English-only"\n',
        encoding="utf-8",
    )
    (tmp_path / "zh.yaml").write_text(
        'gateway:\n  start: "网关 {profile}"\nextra_key: "多余"\n',
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def mixed_language_dir(tmp_path):
    """含双语混排的临时语言目录（en 含中文 / zh 含 中文·English 与英文词）."""
    (tmp_path / "en.yaml").write_text(
        'approval:\n  approved: "✅ 已批准 · Approved"\n  title: "🔐 审批请求 — {action}"\n',
        encoding="utf-8",
    )
    (tmp_path / "zh.yaml").write_text(
        'approval:\n  approved: "✅ 已批准 · Approved"\n  decided_by: "**审批人**: {decided_by}"\n'
        'story:\n  deleted: "Story 已不存在"\n  not_found: "Story not found: {story_id}"\n'
        'commands:\n  tip_5: "输入 /tools on|off 开关显示，触发 coding-flow"\n',
        encoding="utf-8",
    )
    return tmp_path


# ═══════════════════════════════════════════════════════
# LocaleManager 语言回退 · Language fallback
# ═══════════════════════════════════════════════════════

class TestLanguageFallback:

    def test_zh_missing_key_falls_back_to_en(self, partial_locales_dir):
        lm = LocaleManager("zh", locales_dir=str(partial_locales_dir))
        assert lm.t("only_en") == "English-only string"

    def test_zh_present_key_uses_zh(self, partial_locales_dir):
        lm = LocaleManager("zh", locales_dir=str(partial_locales_dir))
        assert lm.t("gateway.start", profile="x") == "网关 x"

    def test_en_missing_key_returns_key(self, partial_locales_dir):
        lm = LocaleManager("en", locales_dir=str(partial_locales_dir))
        assert lm.t("nope.missing") == "nope.missing"

    def test_both_missing_returns_key(self, partial_locales_dir):
        lm = LocaleManager("zh", locales_dir=str(partial_locales_dir))
        assert lm.t("both.missing") == "both.missing"

    def test_missing_key_logs_warning(self, partial_locales_dir, caplog):
        import logging
        with caplog.at_level(logging.WARNING):
            lm = LocaleManager("zh", locales_dir=str(partial_locales_dir))
            lm.t("both.missing")
        assert any("missing key" in r.message for r in caplog.records)

    def test_real_locales_have_approval_and_story_keys(self):
        """迁移回归：approval.* / story.* key 在真实 en/zh 都存在且可解析."""
        for lang in ("en", "zh"):
            lm = LocaleManager(lang)
            assert lm.t("approval.approved") != "approval.approved"
            assert lm.t("approval.rejected") != "approval.rejected"
            assert lm.t("approval.timeout") != "approval.timeout"
            assert lm.t("approval.confirm_delete_title") != "approval.confirm_delete_title"
            assert lm.t("story.deleted") != "story.deleted"
            assert lm.t("story.not_found", story_id="s1") != "story.not_found"
            assert lm.t("story.timeout") != "story.timeout"


class TestPathToolActionKeys:
    """路径类工具 action 级缺键补齐（运行时日志实证：missing key 'tool.action.*'）.

    这些键此前**两个语言文件都没有** ⇒ 每次调用都回落通用字段扫描 + 刷告警日志。
    `write_file` 是后补的一例（运行时日志实证：`[locales] missing key
    'tool.action.write_file' (lang=zh, source=en)`)。
    """

    #: 运行时日志点名的缺键 · Keys missing in both language files
    MISSING_KEYS = ("terminal", "read_file", "write_file", "search_files")

    @pytest.mark.parametrize("tool", MISSING_KEYS)
    def test_keys_exist_in_both_languages(self, tool):
        key = f"tool.action.{tool}"
        for lang in ("en", "zh"):
            lm = LocaleManager(lang)
            val = lm.t(key)
            assert val != key, f"{lang} 缺 {key}（会回落通用扫描 + 告警）"
            assert "{" in val, f"{lang} {key} 应为对象式模板（缺参自动回落）"

    def test_placeholders_are_object_only(self):
        """模板只放**对象**：label 已表达动作 ⇒ 避免「读取: 读取 x」动词重复."""
        assert LocaleManager("zh").t("tool.action.terminal") == "{command}"
        assert LocaleManager("zh").t("tool.action.read_file") == "{path}"
        assert LocaleManager("zh").t("tool.action.write_file") == "{path}"
        assert LocaleManager("zh").t("tool.action.search_files") == "{pattern}"
        assert LocaleManager("en").t("tool.action.write_file") == "{path}"
        assert LocaleManager("en").t("tool.action.search_files") == "{pattern}"

    def test_lookup_with_args_logs_no_missing_key(self, caplog):
        """带参渲染不再报缺失（缺键告警消失 = 补齐生效）· No dev-mode warning anymore."""
        import logging

        with caplog.at_level(logging.WARNING):
            for lang in ("en", "zh"):
                lm = LocaleManager(lang)
                for tool in self.MISSING_KEYS:
                    lm.t(f"tool.action.{tool}", command="ls -la", path="x.py", pattern="needle")
        assert "missing key" not in caplog.text, caplog.text

    def test_story_action_keys_untouched(self):
        """不回归：既有 story_* action 模板逐字不变."""
        assert LocaleManager("zh").t("tool.action.story_archive") == "归档 {story_id}"
        assert LocaleManager("zh").t("tool.action.story.create") == "创建 {title}"
        assert LocaleManager("en").t("tool.action.story_flow.complete") == "complete {story_id}"


class TestSubagentActionKeys:
    """智能体工具（subagent）动作级缺键补齐（#632）.

    运行时日志实证：``subagent`` 可用了之后，每次调用刷多条
    ``[locales] missing key 'tool.action.subagent*'`` —— 父键与五个动作键在
    两个语言文件里都不存在 ⇒ 工具行预览回落成裸参数、中文短名还是旧称。

    判据两条：① 键集合与 ``tools/subagent.py`` 声明的动作集合同源（不手抄五个名字）；
    ② 渲染五个动作**零** missing-key 告警（告警消失 = 补齐生效）。
    """

    @staticmethod
    def _actions() -> tuple[str, ...]:
        from shepherd.tools.subagent import SUBAGENT_TOOL_DEF
        return tuple(SUBAGENT_TOOL_DEF["input_schema"]["properties"]["action"]["enum"])

    def test_actions_match_declared_policy(self):
        """动作集合同增同减：schema enum ↔ policy actions ↔ ACTIONS 常量."""
        from shepherd.tools.subagent import ACTIONS, SUBAGENT_TOOL_DEF
        assert tuple(ACTIONS) == self._actions()
        assert sorted(SUBAGENT_TOOL_DEF["policy"]["actions"]) == sorted(ACTIONS)

    def test_every_action_has_template_in_both_languages(self):
        for lang in ("en", "zh"):
            lm = LocaleManager(lang)
            for action in self._actions():
                key = f"tool.action.subagent.{action}"
                assert lm.t(key) != key, f"{lang} 缺 {key}（会回落裸参数 + 刷告警）"

    def test_zh_wording_has_no_legacy_zi(self):
        """中文称谓统一「智能体」：短名与动作模板都不出现旧称."""
        lm = LocaleManager("zh")
        assert lm.t("tool.label.subagent") == "智能体"
        for action in self._actions():
            assert "子" not in lm.t(f"tool.action.subagent.{action}"), action
        assert LocaleManager("en").t("tool.label.subagent") == "subagent"

    def test_object_bearing_actions_carry_their_object(self):
        """除静态 list 外都带占位符（§2.8.3 工具行的可判别性）."""
        zh, en = LocaleManager("zh"), LocaleManager("en")
        assert "{" not in zh.t("tool.action.subagent.list")
        assert "{" not in en.t("tool.action.subagent.list")
        for action in ("spawn", "wait", "result", "cancel"):
            assert "{" in zh.t(f"tool.action.subagent.{action}"), action
            assert "{" in en.t(f"tool.action.subagent.{action}"), action

    def test_rendering_all_actions_logs_no_missing_key(self, caplog):
        import logging
        with caplog.at_level(logging.WARNING, logger="shepherd.locales"):
            for lang in ("en", "zh"):
                lm = LocaleManager(lang)
                lm.t("tool.action.subagent")  # 父键（dict）不再告警
                for action in self._actions():
                    lm.t(f"tool.action.subagent.{action}")
        assert "missing key" not in caplog.text, caplog.text


# ═══════════════════════════════════════════════════════
# 插值 · Interpolation
# ═══════════════════════════════════════════════════════

class TestInterpolation:

    def test_format_interpolation(self):
        lm = LocaleManager("en")
        assert "myprofile" in lm.t("gateway.start", profile="myprofile")

    def test_format_no_kwargs_returns_raw_template(self):
        # 无 kwargs → 返回原始模板（_arg_preview 等调用方自己 format，依赖此行为）
        lm = LocaleManager("en")
        assert "{" in lm.t("gateway.start")

    def test_format_wrong_param_returns_key_no_crash(self):
        # kwargs 有但缺所需占位符 → 不崩溃，返回 key + 告警
        lm = LocaleManager("en")
        assert lm.t("gateway.start", wrong="x") == "gateway.start"

    def test_partial_path_fallback(self):
        lm = LocaleManager("en")
        assert lm.t("gateway.start.extra") == "gateway.start.extra"

    def test_non_string_hit_returns_key(self):
        # 命中父命名空间（dict）→ 返回 key
        lm = LocaleManager("en")
        assert lm.t("gateway") == "gateway"


# ═══════════════════════════════════════════════════════
# flatten_keys
# ═══════════════════════════════════════════════════════

class TestFlattenKeys:

    def test_nested_flatten(self):
        data = {"a": {"b": "1", "c": {"d": "2"}}, "e": "3"}
        assert flatten_keys(data) == {"a.b", "a.c.d", "e"}


# ═══════════════════════════════════════════════════════
# locales check · 同步校验
# ═══════════════════════════════════════════════════════

class TestCheckLocalesSync:

    def test_real_locales_in_sync(self):
        ok, report = check_locales_sync()
        assert ok is True, f"locales out of sync: {report}"
        assert report == {}

    def test_mismatch_reported(self, mismatched_locales_dir):
        ok, report = check_locales_sync(str(mismatched_locales_dir))
        assert ok is False
        assert "zh" in report
        zh_issues = " ".join(report["zh"])
        assert "only_en" in zh_issues   # zh 缺 only_en
        assert "extra_key" in zh_issues  # zh 多 extra_key

    def test_missing_en_yaml_reported(self, tmp_path):
        ok, report = check_locales_sync(str(tmp_path))
        assert ok is False
        assert "error" in report


# ═══════════════════════════════════════════════════════
# 双语混排检测 · Mixed-language detection (docs/design/i18n.md)
# ═══════════════════════════════════════════════════════

class TestNoMixedLanguage:

    def test_real_locales_clean(self):
        ok, report = check_no_mixed_language()
        assert ok is True, f"mixed-language detected: {report}"
        assert report == {}

    def test_en_containing_cjk_fails(self, mixed_language_dir):
        ok, report = check_no_mixed_language(str(mixed_language_dir))
        assert ok is False
        assert "en" in report
        en_issues = " ".join(report["en"])
        assert "approval.approved" in en_issues
        assert "contains CJK" in en_issues

    def test_zh_mixed_dot_pattern_fails(self, mixed_language_dir):
        ok, report = check_no_mixed_language(str(mixed_language_dir))
        assert ok is False
        assert "zh" in report
        zh_issues = " ".join(report["zh"])
        assert "approval.approved" in zh_issues
        assert "mixed" in zh_issues

    def test_zh_non_whitelisted_latin_word_fails(self, mixed_language_dir):
        ok, report = check_no_mixed_language(str(mixed_language_dir))
        assert ok is False
        assert "zh" in report
        zh_issues = " ".join(report["zh"])
        assert "story.not_found" in zh_issues
        assert "non-whitelisted" in zh_issues

    def test_zh_whitelist_and_slash_cmd_pass(self, mixed_language_dir):
        # 白名单词（Story）、斜杠命令参数（/tools on|off）、连字符专名（coding-flow）不算混排
        ok, report = check_no_mixed_language(str(mixed_language_dir))
        zh_issues = " ".join(report.get("zh", []))
        assert "story.deleted" not in zh_issues
        assert "commands.tip_5" not in zh_issues
        assert "approval.decided_by" not in zh_issues

    def test_missing_yaml_reported(self, tmp_path):
        ok, report = check_no_mixed_language(str(tmp_path))
        assert ok is False
        assert "zh" in report

    def test_framework_injection_prefix_not_counted_as_mixed(self, tmp_path):
        """框架注入来源前缀是机器可见标注（非语言内容），不算混排。"""
        from shepherd.context.comparator import FRAMEWORK_INJECTION_PREFIX
        prefix = FRAMEWORK_INJECTION_PREFIX
        (tmp_path / "en.yaml").write_text(
            f'loop:\n  reminder: "{prefix} 8 turns remain"\n', encoding="utf-8",
        )
        (tmp_path / "zh.yaml").write_text(
            f'loop:\n  reminder: "{prefix} 本轮还剩 8 轮"\n', encoding="utf-8",
        )
        ok, report = check_no_mixed_language(str(tmp_path))
        assert ok is True, f"framework prefix flagged as mixed language: {report}"

    def test_latin_outside_framework_prefix_still_fails(self, tmp_path):
        """前缀豁免不掩盖真实混排：前缀之外的英文单词仍被检出。"""
        from shepherd.context.comparator import FRAMEWORK_INJECTION_PREFIX
        prefix = FRAMEWORK_INJECTION_PREFIX
        (tmp_path / "en.yaml").write_text(
            f'loop:\n  reminder: "{prefix} 8 turns remain"\n', encoding="utf-8",
        )
        (tmp_path / "zh.yaml").write_text(
            f'loop:\n  reminder: "{prefix} 本轮还剩 8 turns"\n', encoding="utf-8",
        )
        ok, report = check_no_mixed_language(str(tmp_path))
        assert ok is False
        assert "loop.reminder" in " ".join(report["zh"])


# ═══════════════════════════════════════════════════════
# CLI · python -m shepherd.locales check
# ═══════════════════════════════════════════════════════

class TestCli:

    def test_main_check_ok(self):
        assert main(["check"]) == 0

    def test_main_check_mixed_language_fails(self, mixed_language_dir, monkeypatch):
        import shepherd.locales as loc
        monkeypatch.setattr(loc, "_DEFAULT_LOCALES_DIR", str(mixed_language_dir))
        assert main(["check"]) == 1

    def test_main_no_args_usage(self):
        assert main([]) == 2

    def test_main_bad_subcommand(self):
        assert main(["bogus"]) == 2

    def test_subprocess_check_exit_0(self):
        """CI 可跑：python -m shepherd.locales check 退出码 0."""
        repo_root = os.path.join(os.path.dirname(__file__), "..")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.path.join(repo_root, "src")
        proc = subprocess.run(
            [sys.executable, "-m", "shepherd.locales", "check"],
            capture_output=True, text=True, cwd=repo_root, env=env,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "sync OK" in proc.stdout


# ═══════════════════════════════════════════════════════
# 协议常量占位符 · 窄豁免 (protocol-constant placeholders)
# ═══════════════════════════════════════════════════════

@pytest.fixture
def protocol_placeholder_dir(tmp_path):
    """zh 用 {marker_open}/{marker_close} 占位（代码注入协议常量的正确写法）."""
    (tmp_path / "en.yaml").write_text(
        'loop:\n  note: "wrapped in {marker_open} ... {marker_close}"\n',
        encoding="utf-8",
    )
    (tmp_path / "zh.yaml").write_text(
        'loop:\n  note: "被 {marker_open} 与 {marker_close} 包起来的文本"\n',
        encoding="utf-8",
    )
    return tmp_path


class TestProtocolPlaceholderExemption:
    """豁免必须**窄**：名字级白名单，不掩盖混排，不构成整段/整键豁免."""

    def test_exempt_placeholders_pass(self, protocol_placeholder_dir):
        ok, report = check_no_mixed_language(str(protocol_placeholder_dir))
        assert ok is True, f"protocol placeholders flagged as mixed: {report}"

    def test_exemption_list_is_narrow(self):
        assert set(_PROTOCOL_PLACEHOLDERS) == {"marker_open", "marker_close"}

    def test_latin_next_to_placeholder_still_fails(self, tmp_path):
        """豁免不掩盖真实混排：占位符之外的英文照旧检出（无整段豁免）."""
        (tmp_path / "en.yaml").write_text(
            'loop:\n  note: "wrapped in {marker_open} ... {marker_close}"\n',
            encoding="utf-8",
        )
        (tmp_path / "zh.yaml").write_text(
            'loop:\n  note: "被 {marker_open} 与 {marker_close} 包起来的 text"\n',
            encoding="utf-8",
        )
        ok, report = check_no_mixed_language(str(tmp_path))
        assert ok is False
        zh_issues = " ".join(report["zh"])
        assert "loop.note" in zh_issues
        assert "text" in zh_issues

    def test_hardcoded_marker_text_still_fails(self, tmp_path):
        """硬写 marker 原文（不开占位）仍被检出 —— 没有「整键豁免」这条捷径."""
        (tmp_path / "en.yaml").write_text('loop:\n  note: "wrapped"\n', encoding="utf-8")
        (tmp_path / "zh.yaml").write_text(
            'loop:\n  note: "[OUT-OF-BAND USER MESSAGE — a direct message from the '
            'user, delivered mid-turn; not tool output]"\n',
            encoding="utf-8",
        )
        ok, report = check_no_mixed_language(str(tmp_path))
        assert ok is False
        assert "loop.note" in " ".join(report["zh"])

    def test_arbitrary_braces_are_not_a_backdoor(self, tmp_path):
        """花括号不是「任意内容豁免」后门：非标识符内容照旧参与检测."""
        (tmp_path / "en.yaml").write_text('loop:\n  note: "x"\n', encoding="utf-8")
        (tmp_path / "zh.yaml").write_text(
            'loop:\n  note: "（{not a placeholder}）"\n', encoding="utf-8",
        )
        ok, report = check_no_mixed_language(str(tmp_path))
        assert ok is False
        assert "loop.note" in " ".join(report["zh"])


class TestDefaultValuePlaceholder:
    """带默认值的占位符 ``{var:默认值}``（设计 §2.8.3）：剥字段名、**留默认值**."""

    def test_field_name_is_stripped_but_default_stays(self, tmp_path):
        """字段名由代码提供（英文正常）⇒ 剥离；默认值是**人类可见文案** ⇒ 照旧检测."""
        (tmp_path / "en.yaml").write_text(
            'tool:\n  note: "list ({status:all})"\n', encoding="utf-8",
        )
        (tmp_path / "zh.yaml").write_text(
            'tool:\n  note: "列表（{status:所有}）"\n', encoding="utf-8",
        )
        ok, report = check_no_mixed_language(str(tmp_path))
        assert ok is True, report

    def test_english_hidden_in_a_default_still_fails(self, tmp_path):
        """默认值不是免检区：``{x:some english}`` 在 zh.yaml 里必须被检出."""
        (tmp_path / "en.yaml").write_text('tool:\n  note: "x"\n', encoding="utf-8")
        (tmp_path / "zh.yaml").write_text(
            'tool:\n  note: "列表（{status:all the}s）"\n', encoding="utf-8",
        )
        ok, report = check_no_mixed_language(str(tmp_path))
        assert ok is False, report
        assert "all" in " ".join(report["zh"])

    def test_arbitrary_braces_are_still_not_a_backdoor(self, tmp_path):
        """``{任意文本}``（无标识符字段名）照旧不剥离 —— 后门没有开宽."""
        (tmp_path / "en.yaml").write_text('tool:\n  note: "x"\n', encoding="utf-8")
        (tmp_path / "zh.yaml").write_text(
            'tool:\n  note: "（{not a placeholder}）"\n', encoding="utf-8",
        )
        ok, report = check_no_mixed_language(str(tmp_path))
        assert ok is False
        assert "loop.note" not in " ".join(report["zh"])   # 命中的是 tool.note
        assert "tool.note" in " ".join(report["zh"])


# ═══════════════════════════════════════════════════════
# steer 标记逐字一致 · marker verbatim (协议常量不进语言文件)
# ═══════════════════════════════════════════════════════

@pytest.fixture
def loop_locale():
    """切换 shepherd.core.loop 的语言并还原（模块级全局，避免测试串味）."""
    from shepherd.core import loop
    prev = loop._locales.lang
    try:
        yield loop.set_locale
    finally:
        loop.set_locale(prev)


class TestSteerMarkerVerbatim:

    def test_locale_files_do_not_hardcode_marker(self):
        """marker 是协议常量：语言文件里只准出现占位符，不准出现原文."""
        from shepherd.core.loop import STEER_MARKER_CLOSE, STEER_MARKER_OPEN
        for name in ("zh.yaml", "en.yaml"):
            with open(os.path.join(locales_dir(), name), encoding="utf-8") as f:
                text = f.read()
            assert STEER_MARKER_OPEN not in text, f"{name} 硬写了 marker 原文（应走占位符）"
            assert STEER_MARKER_CLOSE not in text, f"{name} 硬写了 marker 原文（应走占位符）"
            assert "{marker_open}" in text and "{marker_close}" in text

    @pytest.mark.parametrize("lang", ["zh", "en"])
    def test_render_matches_code_constant(self, lang, loop_locale):
        """渲染结果 == 代码常量逐字注入结果（差一个字符模型就不认）."""
        from shepherd.core.loop import (
            STEER_MARKER_CLOSE,
            STEER_MARKER_OPEN,
            steer_channel_note,
        )
        loop_locale(lang)
        raw = LocaleManager(lang).t("loop.steer_channel_note")  # 无 kwargs → 原始模板
        expected = raw.format(
            marker_open=STEER_MARKER_OPEN, marker_close=STEER_MARKER_CLOSE,
        )
        assert steer_channel_note() == expected
        assert STEER_MARKER_OPEN in expected
        assert STEER_MARKER_CLOSE in expected
        assert "{marker_open}" not in expected
        assert "{marker_close}" not in expected
