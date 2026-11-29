"""Shepherd i18n — 统一翻译目录 · Unified translation catalog.

设计 · Design: docs/design/i18n.md (v1.1: 运行时单语言显示 · runtime single-language)
- `en.yaml` / `zh.yaml` 双基准，key 集合必须完全一致（`locales check` 校验同步）
- 语言回退链：当前语言 → en.yaml → 返回 key 名 + 开发期告警日志
- 插值：`{var}` 保持 str.format 语法
- v1.1 单语言：zh 纯中文 / en 纯英文，禁止中英混排（`locales check` 检测）
  例外：框架注入来源前缀 `[framework-reminder]` 是机器可见标注，两种语言下
  逐字相同，检测时先剥离（单一真源 `context.comparator`）。

CLI:
    python -m shepherd.locales check     # 校验 en/zh key 集合一致 + 双语混排检测（CI 可跑）

Usage:
    from shepherd.locales import LocaleManager
    lm = LocaleManager("zh")
    lm.t("approval.approved")            # → "✅ 已批准"
"""

from __future__ import annotations

import logging
import os
import re
import sys
from typing import Any

# 框架注入来源前缀是全框架共用的机器可见标注（非语言内容），检测前须剥离。
# Single source of truth for the framework-injection source marker — stripped
# before language checks since it is annotation, not user-facing language.
from .context.comparator import FRAMEWORK_INJECTION_PREFIX

logger = logging.getLogger("shepherd.locales")

# locales/ 目录相对于本模块（src/shepherd/locales.py → 项目根）
# Locales dir relative to this module (src/shepherd/locales.py → project root).
_DEFAULT_LOCALES_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "locales")
)

__all__ = [
    "LocaleManager",
    "check_locales_sync",
    "check_no_mixed_language",
    "flatten_keys",
    "flatten_values",
    "locales_dir",
    "main",
    "_PROTOCOL_PLACEHOLDERS",
]


def locales_dir() -> str:
    """返回 locales/ 目录绝对路径 · Absolute path to the locales directory."""
    return _DEFAULT_LOCALES_DIR


def flatten_keys(data: dict, prefix: str = "") -> set[str]:
    """把嵌套 dict 展平成点路径 key 集合（叶节点为字符串值）· Flatten nested dict.

    ``{"approval": {"approved": "✅"}}`` → ``{"approval.approved"}``
    """
    keys: set[str] = set()
    for k, v in data.items():
        path = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            keys |= flatten_keys(v, path)
        else:
            keys.add(path)
    return keys


def flatten_values(data: dict, prefix: str = "") -> dict[str, Any]:
    """把嵌套 dict 展平成 key→叶值映射 · Flatten nested dict to key→leaf map.

    ``{"approval": {"approved": "✅ 已批准"}}`` → ``{"approval.approved": "✅ 已批准"}``
    """
    out: dict[str, Any] = {}
    for k, v in data.items():
        path = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(flatten_values(v, path))
        else:
            out[path] = v
    return out


class LocaleManager:
    """Language resolver chain: arg → SHEPHERD_LANGUAGE env → 'en', with
    en.yaml fallback for missing keys.

    Loads YAML language files from the *locales/* directory and provides
    ``t(key, **kwargs)`` for parameterized translations.

    Fallback chain (设计 3.4):
        当前语言缺 key → 回退 en.yaml → 再缺返回 key 名 + 开发期告警日志

    Usage::

        lm = LocaleManager("zh")
        lm.t("gateway.start", profile="shepherd")
        # → "✅ 网关已启动\\n- 账号：shepherd"
    """

    def __init__(self, lang: str | None = None, locales_dir: str | None = None):
        self.lang = lang or os.getenv("SHEPHERD_LANGUAGE", "en")
        self.locales_dir = os.path.abspath(locales_dir or _DEFAULT_LOCALES_DIR)
        self.strings: dict[str, Any] = self._load(self.lang)
        # en 是兜底基准 · en is the fallback baseline
        self._en_strings: dict[str, Any] = self._load("en")
        self._warned_keys: set[str] = set()

    def t(self, key: str, **kwargs: str | int | float) -> str:
        """Translate *key* with optional format interpolation.

        Keys are dot-separated paths into the YAML tree, e.g.
        ``"approval.approved"`` or ``"story.deleted"``.

        Args:
            key: Dot-separated path into the locale dictionary.
            **kwargs: Format parameters (``{name}`` style).

        Returns:
            The translated string; falls back to en.yaml, then returns *key*
            unchanged (with a dev-mode warning log).
        """
        val = self._lookup(self.strings, key)
        source = self.lang
        if val is None and self.lang != "en":
            # 回退 en.yaml · Fallback to en baseline
            val = self._lookup(self._en_strings, key)
            source = "en"
        if val is None:
            self._warn_missing(key, source)
            return key
        if isinstance(val, str):
            if kwargs:
                try:
                    return val.format(**kwargs)
                except (KeyError, IndexError, ValueError):
                    # 插值失败（占位符缺失/错配）→ 告警 + 返回 key · Format error
                    self._warn_missing(key, f"{source} (format {list(kwargs)})")
                    return key
            return val
        # 命中非字符串（如父命名空间）→ 返回 key · Non-string hit → key
        return key

    def t_or_none(self, key: str) -> str | None:
        """查 key；**缺 key 不告警**，返回 ``None``（可选文案的探测用）。

        与 :meth:`t` 的区别只在「缺 key 是正常情形」：调用方（如 ``tool.arg_label.*``
        这类**可选**语义标签）据此回落到按原值显示，而不是把 key 名当文案渲染、
        也不是每个未登记取值都刷一条 missing key 告警。

        Returns:
            命中的字符串（**空串是合法结果** —— 登记为空 = 该取值不显示）；
            缺 key 或命中非字符串节点 ⇒ ``None``。
        """
        val = self._lookup(self.strings, key)
        if val is None and self.lang != "en":
            val = self._lookup(self._en_strings, key)     # 回退 en 基线
        return val if isinstance(val, str) else None

    @staticmethod
    def _lookup(tree: dict, key: str) -> Any:
        """按点路径查树；缺 key 或路径提前结束返回 None · Resolve dotted path."""
        val: Any = tree
        for part in key.split("."):
            if isinstance(val, dict):
                val = val.get(part)
                if val is None:
                    return None
            else:
                return None  # path ended early
        return val

    def _warn_missing(self, key: str, source: str) -> None:
        """开发期告警：缺失 key 只记一次，避免刷屏 · Warn once per missing key."""
        if key in self._warned_keys:
            return
        self._warned_keys.add(key)
        logger.warning(
            "[locales] missing key %r (lang=%s, source=%s) — add to en.yaml + zh.yaml",
            key, self.lang, source,
        )

    def _load(self, lang: str) -> dict[str, Any]:
        """Load a YAML locale file."""
        path = os.path.join(self.locales_dir, f"{lang}.yaml")
        try:
            import yaml
            with open(path, "r") as f:
                return yaml.safe_load(f) or {}
        except Exception:
            return {}


# ═══════════════════════════════════════════════════════
# 同步校验 · Sync check (`python -m shepherd.locales check`)
# ═══════════════════════════════════════════════════════

def check_locales_sync(locales_dir: str | None = None) -> tuple[bool, dict[str, list[str]]]:
    """校验 en.yaml / zh.yaml key 集合完全一致 · Validate en/zh key sets match.

    设计 3.4：新增 key 必须两文件同时更新（中英并轨）。CI 可跑。

    Args:
        locales_dir: 覆盖 locales/ 目录（默认按模块定位）· Override locales dir.

    Returns:
        ``(ok, report)`` — report 为 ``{lang: [缺失/多余 key 列表]}``，一致时为空。
    """
    d = os.path.abspath(locales_dir or _DEFAULT_LOCALES_DIR)
    en_path = os.path.join(d, "en.yaml")
    if not os.path.exists(en_path):
        return False, {"error": [f"en.yaml not found in {d}"]}
    try:
        import yaml
        with open(en_path, "r") as f:
            en_keys = flatten_keys(yaml.safe_load(f) or {})
    except Exception as exc:
        return False, {"error": [f"failed to parse en.yaml: {exc}"]}

    ok = True
    report: dict[str, list[str]] = {}
    for name in sorted(os.listdir(d)):
        if not name.endswith(".yaml") or name == "en.yaml":
            continue
        lang = name[:-5]
        try:
            with open(os.path.join(d, name), "r") as f:
                lang_keys = flatten_keys(yaml.safe_load(f) or {})
        except Exception as exc:
            ok = False
            report[lang] = [f"failed to parse: {exc}"]
            continue
        missing = sorted(en_keys - lang_keys)
        extra = sorted(lang_keys - en_keys)
        if missing or extra:
            ok = False
            report[lang] = [f"missing: {k}" for k in missing] + [f"extra: {k}" for k in extra]
    return ok, report


# ═══════════════════════════════════════════════════════
# 双语混排检测 · Mixed-language detection (docs/design/i18n.md)
# ═══════════════════════════════════════════════════════

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# 中文 · English 或 English · 中文（· 分隔混排）· CJK · latin separated by middle dot
_MIXED_DOT_RE = re.compile(
    r"[\u4e00-\u9fff]\s*[·•]\s*[A-Za-z]|[A-Za-z]\s*[·•]\s*[\u4e00-\u9fff]"
)
# 插值占位符 {var}（标识符形态 = Python str.format 字段名）——值由调用方提供，
# 本身就是英文/数字也正常（如 ``{status}`` → "第 3/50 轮"），不算文案语言。
# ⚠️ 只认标识符形态：``{任意文本}`` 不剥离，否则花括号会变成「任意内容豁免」的后门。
_PLACEHOLDER_RE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")
# 带默认值的占位符 ``{var:默认值}``（设计 §2.8.3 工具行的可判别性）：
# 字段名照旧由代码提供 ⇒ 剥离；但**默认值是人类可见文案** ⇒ 必须保留下来
# 照样参与语言检测。⇒ 豁免面没有变宽：``{x:some english}`` 在 zh.yaml 里
# 依然会被检出（花括号仍然不是后门）。
_TPL_DEFAULT_PLACEHOLDER_RE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*:([^{}]*)\}")
_SLASH_CMD_RE = re.compile(r"/[A-Za-z][A-Za-z-]*(?:\s+[A-Za-z][A-Za-z|]*)*")
# 纯字母词（连字符词如 coding-flow 拆成 coding + flow 各自检测）
_WORD_RE = re.compile(r"[A-Za-z]+")


def _strip_placeholders(text: str) -> str:
    """剥离插值占位符，但**保留带默认值占位符里的默认值文本**。

    ``{status:所有}`` → ``所有``（默认值是渲染出来给人看的文案）；
    ``{status}`` → ``""``（字段名本身不是文案）。
    """
    text = _TPL_DEFAULT_PLACEHOLDER_RE.sub(lambda m: f" {m.group(1)} ", text)
    return _PLACEHOLDER_RE.sub("", text)


# zh.yaml 白名单：专有名词/领域术语（Flow/Story/ID 等）· whitelist for zh values
_ZH_WHITELIST = {
    "story", "flow", "id", "phase", "task", "bug", "gate",
    "api", "cli", "url", "json", "yaml", "md", "os", "db",
    "tokens", "http", "https", "home", "channel", "coding",
    # 出站目标通道（Flute-4 · 设计 §「对外发送的边界」）：拒绝文案必须**点名**
    # 该发去哪 —— `feishu:<chat_id>` 是人类会话、`origin`/`home` 是来源别名、
    # `chat` 是**消息类型**名（模型照着 `flute_type` 枚举原样理解）。这几个是
    # **协议字面量**（工具参数取值），不是可翻译的词 ⇒ 名字级豁免。
    "feishu", "origin", "chat",
    # 工作项状态原值（036 上线前补口）：`issues.status` 走**原值透传**
    # （docs/design/api-and-state-integrity.md §12），`resolved` / `done` 是库/契约
    # 里的**状态字面量**，不是可翻译的词。完成通知必须点名真实落点（resolved）
    # 并说明它与 done 的区别，否则用户会以为「已完成 done」。
    "resolved", "done",
}

# ── 协议常量占位符（**窄豁免**）· Protocol-constant placeholders ──────────────
# 代码与语言文件之间的**协议常量**（如 steer 标记边界 STEER_MARKER_OPEN/CLOSE）
# 必须逐字一致 ⇒ 与语言无关、不可翻译 ⇒ **不硬写进语言文件**：语言文件里只留
# 占位符，由代码注入常量（单一真源）。
#
# 豁免面**必须窄**：只准这两个**名字**。禁止整段豁免（剥离一整段文本）与整键
# 豁免（跳过某个 key）——那会让「运行时单语言」规范被架空。这里登记的是
# 名字级白名单，豁免面收敛到唯一一处、可审计。
_PROTOCOL_PLACEHOLDERS = frozenset({"marker_open", "marker_close"})
_PROTOCOL_PLACEHOLDER_RE = re.compile(
    r"\{(?:" + "|".join(sorted(_PROTOCOL_PLACEHOLDERS)) + r")\}"
)


def check_no_mixed_language(locales_dir: str | None = None) -> tuple[bool, dict[str, list[str]]]:
    """检测双语混排（docs/design/i18n.md 运行时单语言）· Detect mixed-language values.

    - en.yaml 用户可见 value 不应含中文（[\\u4e00-\\u9fff]）
    - zh.yaml 用户可见 value 不应含「中文 · English」混排或非白名单英文单词
      （普通插值占位符 {var}、协议常量占位符 {marker_open}/{marker_close}、
      斜杠命令 /cmd、框架注入来源前缀 [framework-reminder] 先剥离；
      Flow/Story/ID 等白名单豁免）
    - 注释（# 开头）天然被 YAML 解析剔除，不参与检测
    - 豁免是**名字级**的窄豁免（见 :data:`_PROTOCOL_PLACEHOLDERS`）：只认登记过的
      协议常量占位符，不做整段/整键豁免 —— 硬写进语言文件的英文（含标记原文）
      仍会被检出

    Args:
        locales_dir: 覆盖 locales/ 目录（默认按模块定位）· Override locales dir.

    Returns:
        ``(ok, report)`` — report 为 ``{lang: [问题列表]}``，无问题时为空。
    """
    d = os.path.abspath(locales_dir or _DEFAULT_LOCALES_DIR)
    ok = True
    report: dict[str, list[str]] = {}
    for lang in ("zh", "en"):
        path = os.path.join(d, f"{lang}.yaml")
        if not os.path.exists(path):
            ok = False
            report[lang] = [f"{lang}.yaml not found in {d}"]
            continue
        try:
            import yaml
            with open(path, "r") as f:
                data = yaml.safe_load(f) or {}
        except Exception as exc:
            ok = False
            report[lang] = [f"failed to parse: {exc}"]
            continue
        issues: list[str] = []
        for key, val in flatten_values(data).items():
            if not isinstance(val, str):
                continue
            if lang == "en":
                if _CJK_RE.search(val):
                    issues.append(f"{key}: contains CJK: {val!r}")
            else:  # zh
                if _MIXED_DOT_RE.search(val):
                    issues.append(f"{key}: mixed '·' pattern: {val!r}")
                # ① 协议常量占位符（**窄豁免**）：名字级白名单，仅登记过的两个名字。
                #    剥离后不参与英文单词检测 —— 常量由代码注入（单一真源），
                #    不是语言内容。豁免不扩大到整段/整键（见 _PROTOCOL_PLACEHOLDERS）。
                cleaned = _PROTOCOL_PLACEHOLDER_RE.sub("", val)
                # ② 普通插值占位符 {var}（值由调用方提供，可能本身就是英文/数字）
                #    ＋ 带默认值的占位符 {var:默认值}（默认值保留，照旧参与检测）
                cleaned = _strip_placeholders(cleaned)
                # ③ 斜杠命令 /cmd [args]
                cleaned = _SLASH_CMD_RE.sub("", cleaned)
                # 框架注入来源前缀（[framework-reminder]）是标注而非语言内容 ——
                # 两种语言下逐字相同，剥离后不参与英文单词检测。
                # The framework-injection prefix is identical in every language:
                # strip it so the marker never counts as mixed-language content.
                cleaned = cleaned.replace(FRAMEWORK_INJECTION_PREFIX, " ")
                words = sorted({
                    w.lower() for w in _WORD_RE.findall(cleaned)
                    if len(w) >= 2 and w.lower() not in _ZH_WHITELIST
                })
                if words:
                    issues.append(f"{key}: non-whitelisted latin words {words}: {val!r}")
        if issues:
            ok = False
            report[lang] = issues
    return ok, report


def main(argv: list[str] | None = None) -> int:
    """CLI 入口 · CLI entry: ``python -m shepherd.locales check``."""
    args = list(argv) if argv is not None else sys.argv[1:]
    if args and args[0] == "check":
        ok, report = check_locales_sync()
        ok2, report2 = check_no_mixed_language()
        if ok and ok2:
            print("✅ locales sync OK: en.yaml / zh.yaml keys identical, no mixed-language values")
            return 0
        if not ok:
            print("❌ locales out of sync:")
            for lang, keys in report.items():
                for k in keys:
                    print(f"  [{lang}] {k}")
        if not ok2:
            print("❌ mixed-language detected (runtime shows ONE language per docs/design/i18n.md):")
            for lang, issues in report2.items():
                for line in issues:
                    print(f"  [{lang}] {line}")
        return 1
    print("Usage: python -m shepherd.locales check")
    return 2


if __name__ == "__main__":
    sys.exit(main())
