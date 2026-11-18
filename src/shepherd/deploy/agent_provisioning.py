"""安装期的身份物料 · Installer-side identity materials.

装一次就该问清、之后只读的两件事：

  1. **本机 handle 后缀** —— ``$SHEPHERD_HOME/shared.yaml`` 的
     ``agent.handle_suffix``（如 ``-a``）。同机所有 profile 的 handle 都是
     ``<profile><后缀>``（见 ``shepherd.identity.default_handle``）⇒ 多机批量安装时
     handle 互不冲突，不必一个实例一个实例起名。
     客户端侧只有**一个**读取点（``shepherd.identity.handle_suffix``），它**不再**从
     主机名猜 —— 一处派生、一处失效。
  2. **注册口令** —— ``$SHEPHERD_HOME/agent-invite``（0600）。本模块**不碰**它：
     口令是密钥，只允许安装器用 ``printf`` 直接落盘，绝不经过 argv / 日志 / 本模块的
     任何输出（打码口径见 ``scripts/install.sh`` 的 ``mask_invite``）。

为什么后缀的写入要 Python，而不是 bash 里 append 一行
    ``shared.yaml`` 是 YAML，且用户可能已经有 ``agent:`` 块（如
    ``tool_use_enforcement``）或注释。bash 里两种常见写法都有坏形态：

      * 文件末尾 append ``agent:\\n  handle_suffix: …`` —— 已有 ``agent:`` 块时
        产生**重复键**，YAML 加载直接失败（整个实例的配置都读不出来）；
      * 整份 ``yaml.safe_dump`` 回写 —— 注释全丢、键序被打乱。

    这里做**定点文本插入**：先用 ``yaml.safe_load`` 确认语义（键在不在、类型对不对），
    再只增/改那一行 —— 其余内容逐字不动。

纪律 · Disciplines
    * **只补不覆盖**：已有 ``agent.handle_suffix`` ⇒ 一个字不动，只有显式
      ``--force`` 才覆盖（覆盖也是逐行替换，不整份回写）；
    * 解析失败 / 顶层不是映射 / ``agent`` 不是映射 ⇒ 抛错退出（不猜、不重写用户文件）；
    * 只写这一个键，绝不顺手改别的配置。

Design: docs/design/account-identity.md（handle 全局唯一 / 后缀归实例级）
"""

from __future__ import annotations

import argparse
import os
import re
import sys

import yaml

EXIT_OK = 0
EXIT_CONFIG = 2

#: 后缀键名（``shared.yaml`` → ``agent.handle_suffix``）· The key this module manages.
SUFFIX_KEY = "handle_suffix"
#: 顶层块名 · Top-level block.
AGENT_BLOCK = "agent"
#: 形状（与安装器同一条正则）· Suffix shape: ≤ 8 chars of [a-z0-9-].
SUFFIX_PATTERN = re.compile(r"^[a-z0-9-]{0,8}$")

#: 新建文件时的唯一一行说明（只出现一次，别处不抄）。
NEW_FILE_HEADER = (
    "# 本机 handle 后缀（安装器一次性问清；同机所有智能体的 handle 都带它）\n"
)


class AgentProvisioningError(RuntimeError):
    """配置类错误 —— 立刻非零退出并说清（不进退避重试环）。"""


def validate_suffix(value: str) -> str:
    """校验并归一回后缀（空串 = 「不配」是合法值）。

    Raises:
        AgentProvisioningError: 形状不合格（**不**偷偷修正：修正过的值不是用户写的）。
    """
    suffix = str(value or "")
    if suffix == "":
        return ""
    if not SUFFIX_PATTERN.match(suffix):
        raise AgentProvisioningError(
            f"handle 后缀形状不合格：{suffix!r}（只允许小写字母 / 数字 / 连字符，最长 8 位）"
        )
    if suffix.endswith("-"):
        raise AgentProvisioningError(
            f"handle 后缀不能以 `-` 结尾：{suffix!r}（`<profile>{suffix}` 会拼出双连字符）"
        )
    return suffix


def read_handle_suffix(config_path: str) -> tuple[bool, str]:
    """读 ``agent.handle_suffix`` · Read the configured suffix.

    Returns:
        ``(found, value)`` —— ``found=False`` 表示**键不存在**（与「键在但为空」是
        两种不同的状态：前者是「没配过」，后者是「显式配成空」）。文件不存在 ⇒
        ``(False, "")``。
    """
    if not os.path.isfile(config_path):
        return False, ""
    try:
        with open(config_path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh.read()) or {}
    except yaml.YAMLError as exc:
        raise AgentProvisioningError(f"{config_path} 不是合法 YAML: {exc}") from exc
    except OSError as exc:
        raise AgentProvisioningError(f"读不了 {config_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise AgentProvisioningError(f"{config_path} 顶层不是映射")
    agent = data.get(AGENT_BLOCK)
    if agent is None:
        return False, ""
    if not isinstance(agent, dict):
        raise AgentProvisioningError(f"{config_path} 的 `{AGENT_BLOCK}` 不是映射")
    if SUFFIX_KEY not in agent:
        return False, ""
    return True, str(agent.get(SUFFIX_KEY) or "").strip()


# ── 定点文本插入 · Surgical text edit ──────────────────────────────────


def _render_block(suffix: str) -> str:
    """新建 ``shared.yaml`` 的正文（只有这一个键）。"""
    return NEW_FILE_HEADER + f"{AGENT_BLOCK}:\n  {SUFFIX_KEY}: \"{suffix}\"\n"


def _find_block(lines: list[str]) -> tuple[int, int, bool] | None:
    """定位顶层 ``agent:`` 块 ⇒ ``(起始行, 结束行(不含), 内联)``；没有 ⇒ ``None``。

    结束行 = 其后第一条**列 0 的非空非注释**行（YAML 顶层键的分界）。
    """
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^" + AGENT_BLOCK + r"\s*:", line):
            start = i
            break
    if start is None:
        return None
    head = lines[start]
    inline = "{" in head or "[" in head
    if inline:
        return start, start + 1, True
    end = len(lines)
    for j in range(start + 1, len(lines)):
        line = lines[j]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[:1].isspace():
            end = j
            break
    return start, end, False


def _splice_suffix(text: str, suffix: str, *, replace: bool) -> str | None:
    """在文本里增/改 ``agent.handle_suffix``。

    返回 ``None`` 表示形态不认识（内联映射等）⇒ 调用方决定是否整份回写。
    """
    lines = text.splitlines(keepends=True)
    located = _find_block(lines)
    if located is None:
        body = text
        if body and not body.endswith("\n"):
            body += "\n"
        if body.strip():
            body += "\n"
        return body + NEW_FILE_HEADER + f"{AGENT_BLOCK}:\n  {SUFFIX_KEY}: \"{suffix}\"\n"
    start, end, inline = located
    if inline:
        return None
    new_line = f'  {SUFFIX_KEY}: "{suffix}"'
    if replace:
        for j in range(start + 1, end):
            match = re.match(r"^(\s+)" + SUFFIX_KEY + r"\s*:", lines[j])
            if match:
                eol = "\n" if lines[j].endswith("\n") else ""
                lines[j] = match.group(1) + f'{SUFFIX_KEY}: "{suffix}"' + eol
                return "".join(lines)
        return None          # 解析说有键、文本却找不到 ⇒ 交给整份回写兜底
    # 缩进按块内第一条子键对齐（没有子键 ⇒ 两空格）
    indent = "  "
    for j in range(start + 1, end):
        line = lines[j]
        if line.strip() and not line.lstrip().startswith("#"):
            match = re.match(r"^\s*", line)
            indent = (match.group(0) if match else "") or "  "
            break
    if not lines[start].endswith("\n"):
        lines[start] += "\n"
    lines.insert(start + 1, indent + f'{SUFFIX_KEY}: "{suffix}"\n')
    return "".join(lines)


def _rewrite(original_text: str, suffix: str) -> str:
    """整份回写（仅内联映射等少见形态；**丢注释**，但数据一个不丢）。"""
    data = yaml.safe_load(original_text) or {}
    if not isinstance(data, dict):
        raise AgentProvisioningError("顶层不是映射 ⇒ 拒绝整份回写")
    block = data.get(AGENT_BLOCK)
    if block is None:
        block = {}
    if not isinstance(block, dict):
        raise AgentProvisioningError(f"`{AGENT_BLOCK}` 不是映射 ⇒ 拒绝整份回写")
    block[SUFFIX_KEY] = suffix
    data[AGENT_BLOCK] = block
    header = "# 注意：写入本机 handle 后缀时 `agent` 是内联映射 ⇒ 本文件被整份重写（注释已丢）\n"
    return header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)


def _write_atomic(path: str, text: str, *, mode: int) -> None:
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def ensure_handle_suffix(config_path: str, suffix: str, *, force: bool = False) -> dict:
    """确保 ``agent.handle_suffix`` 已配置 · Ensure the suffix, **never** overwrite.

    Returns:
        ``{"action": "added"|"kept"|"replaced", "path": …, "previous": …, "value": …}``
    """
    suffix = validate_suffix(suffix)
    if not suffix:
        raise AgentProvisioningError("handle 后缀不能为空（「不配」请整条别传）")

    if not os.path.isfile(config_path):
        _write_atomic(config_path, _render_block(suffix), mode=0o600)
        return {"action": "added", "path": config_path, "previous": "", "value": suffix}

    with open(config_path, "r", encoding="utf-8") as fh:
        text = fh.read()
    found, previous = read_handle_suffix(config_path)
    if found and not force:
        return {"action": "kept", "path": config_path, "previous": previous, "value": previous}

    new_text = _splice_suffix(text, suffix, replace=found)
    if new_text is None:
        new_text = _rewrite(text, suffix)
    if new_text == text:
        return {"action": "kept", "path": config_path, "previous": previous, "value": previous}
    mode = os.stat(config_path).st_mode & 0o777
    _write_atomic(config_path, new_text, mode=mode or 0o600)
    return {
        "action": "replaced" if found else "added",
        "path": config_path,
        "previous": previous,
        "value": suffix,
    }


# ── 命令行 · CLI ───────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shepherd.deploy.agent_provisioning",
        description="安装期的身份物料（本机 handle 后缀 · 只补不覆盖）",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_ensure = sub.add_parser("ensure-handle-suffix", help="确保 shared.yaml 的 agent.handle_suffix")
    p_ensure.add_argument("--home", required=True, help="实例目录（$SHEPHERD_HOME）")
    p_ensure.add_argument("--suffix", required=True, help="后缀（如 -a）")
    p_ensure.add_argument(
        "--force", action="store_true", help="覆盖已存在的值（默认拒绝覆盖）"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.action != "ensure-handle-suffix":
        return EXIT_CONFIG
    config_path = os.path.join(args.home, "shared.yaml")
    try:
        result = ensure_handle_suffix(config_path, args.suffix, force=args.force)
    except (AgentProvisioningError, OSError) as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if result["action"] == "added":
        print(f"✅ 已写入本机 handle 后缀 {result['value']}（{config_path} · agent.handle_suffix）")
    elif result["action"] == "replaced":
        print(
            f"✅ 已覆盖本机 handle 后缀：{result['previous'] or '<空>'} → {result['value']}"
            f"（--force · {config_path}）"
        )
    else:
        print(f"ℹ️  沿用已有 handle 后缀 {result['value'] or '<空>'}（{config_path} 已有，不覆盖）")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
