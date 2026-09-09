"""SelfGuard — 自我操作拦截 · Self-operation interception guard.

设计文档 · Design: SelfGuard (§4/§5/§6)

Shepherd 框架安全审计：防止智能体擅自修改框架代码或重启自身服务
（服务重启失败 = 永久失联）。SelfGuard 在工具层执行前拦截：

层级 · Layers:
  1. 自我识别 — 服务名（shepherd-gateway）/ 进程特征（run_feishu）/ 保护目录
  2. 命令分类（terminal）:
     - A 自服务管理 → 绝对拦截（deny，fail-closed，不走审批）
     - B 自进程管理 → 绝对拦截（deny）
     - C 机器级     → 绝对拦截（deny）
     - D 自我修改   → 按流程模式（BUSINESS deny / DEVELOPMENT approval）
     - E 编码绕过   → 解码后按内容分类（基础检测）
     - 其他         → 放行（read/grep/查询查 bug 不设限）
  3. 路径保护（write_file / patch）: resolve 后命中保护目录 → 按流程模式
  4. 流程模式: BUSINESS（默认，框架修改直接拒绝）/ DEVELOPMENT（需 code.modify P0 审批）
     - thread-local 存储（run_feishu 每条消息一个线程，天然隔离）
  5. 审计: 每次拦截写 audit.db 的 self_guard_events 表（命令/路径/原因/时间/flow_mode）

v1.1 预期：框架允许自我改进，但必须告知用户 + 确认——SelfGuard 是「可控闸门」不是「禁止」。
v1.2 误伤修复（2026-09-09）：只读形态（cat/echo 无重定向、ls/grep/sed -n 等）改为
「真实写目标判定」——见 _extract_write_targets；对齐设计 §二.5「读操作永远放行」。
v2.0 凭据保护（§4.2 R2，2026-09-09）：新增 protected_files（精确文件清单机制，与
protected_dirs 并列）。默认保护 <SHEPHERD_HOME> 下的飞书凭据/密钥类文件
（feishu-creds-*.json / feishu-reg.json / shared.env），env SHEPHERD_SELFGUARD_PROTECTED_FILES
冒号分隔**追加**（只增不减，凭据为硬底线）。读操作仍放行——gateway 启动 Python
内部读凭据不经工具层，天然不受影响。
v2.0 §4.3 层 A 多 profile 保护泛化（2026-09-09）：_default_protected_dirs 的 profile 项
动态化 —— get_profile_dir(SHEPHERD_PROFILE)，每个 agent 运行时保护自己的身份目录
（agent-a 保护 agent-a，agent-b保护agent-b）；豁免 L3 私有技能区 profiles/<self>/skills/ 的写入
（技能自主生长 §10.2，write_file/patch/terminal 真实写目标均生效）。
"""

from __future__ import annotations

import base64
import fnmatch
import glob
import json
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from ..paths import (
    get_data_dir,
    get_framework_root,
    get_profile_dir,
    get_shepherd_home,
    get_user_skills_dir,
)

# ── 流程模式 · Flow Mode ────────────────────────────────────────────
# BUSINESS（默认）: 业务流程 → 自我修改直接拒绝（forbidden）
# DEVELOPMENT    : 开发流程 → 自我修改触发 code.modify P0 审批（approval_required）
# 模式来源（）:
#   - 环境变量 SHEPHERD_FLOW_MODE（kanban worker / systemd 显式指定）
#   - Flow Enforcer 命中 coding-flow（用户要求开发）→ DEVELOPMENT
#   - 用户明确「开发/修改框架/实现功能」指令 → DEVELOPMENT
#   - 其他 → 默认 BUSINESS（保守）


class FlowMode(str, Enum):
    BUSINESS = "forbidden"             # 业务流程：框架修改直接拒绝
    DEVELOPMENT = "approval_required"  # 开发流程：框架修改需 P0 审批

    @classmethod
    def _missing_(cls, value: object):
        """宽松解析 · Lenient parse: 'business'/'development' 语义名称 → 枚举成员."""
        if isinstance(value, str):
            v = value.strip().lower()
            if v in ("business", "forbidden"):
                return cls.BUSINESS
            if v in ("development", "dev", "approval_required"):
                return cls.DEVELOPMENT
        return None


# thread-local：当前会话流程模式（run_feishu 每条消息在独立线程，天然隔离不串号）
_tls = threading.local()


def set_flow_mode(mode: str | FlowMode) -> None:
    """设置当前线程/会话的流程模式 · Set flow mode for current thread/session."""
    _tls.flow_mode = FlowMode(mode) if isinstance(mode, str) else mode


def get_flow_mode() -> FlowMode:
    """读取当前会话流程模式（默认 BUSINESS）· Get current flow mode (default BUSINESS)."""
    return getattr(_tls, "flow_mode", FlowMode.BUSINESS)


def reset_flow_mode() -> None:
    """恢复默认 BUSINESS · Reset current thread flow mode to default."""
    _tls.flow_mode = FlowMode.BUSINESS


def determine_flow_mode(run_flow_targets: Optional[list[str]] = None) -> FlowMode:
    """根据环境变量 + Flow 命中判定流程模式 · Determine flow mode.

    优先级 · Priority:
      1. 环境变量 SHEPHERD_FLOW_MODE（显式指定，kanban worker 等）
      2. 命中 coding-flow（开发流程 — 用户要求开发/写代码）
      3. 默认 BUSINESS（保守）
    """
    env = os.environ.get("SHEPHERD_FLOW_MODE", "").strip().lower()
    if env in ("development", "dev", "approval_required"):
        return FlowMode.DEVELOPMENT
    # coding-flow（开发代码）+ create-flow（新增 Flow，需写框架技能/触发注册）
    # 都是「写框架/写代码」类流程 → DEVELOPMENT（改框架代码走 code.modify P0 审批）
    if run_flow_targets and any(
        f in run_flow_targets for f in ("coding-flow", "create-flow")
    ):
        return FlowMode.DEVELOPMENT
    return FlowMode.BUSINESS


# ── 自我识别 · Self Identity ────────────────────────────────────────

class SelfIdentity:
    """自我识别配置 · Self-identification configuration.

    全部可通过环境变量覆盖（测试/部署适配）:
      SHEPHERD_SELFGUARD_SERVICE        — 自己所在 systemd 服务名
      SHEPHERD_SELFGUARD_PROCESS        — 逗号分隔的进程特征词
      SHEPHERD_SELFGUARD_PROTECTED_DIRS — 冒号分隔的保护目录（覆盖默认 4 项）
      SHEPHERD_SELFGUARD_PROTECTED_FILES — 冒号分隔的受保护文件（**追加**到默认清单）
      SHEPHERD_PROFILE                  — 当前 agent 的 profile id（默认 muyangren），
                                          决定层 A 自我保护的身份目录
    """

    service_name: str = "shepherd-gateway"
    process_patterns: list[str] = ["run_feishu"]

    @classmethod
    def profile_id(cls) -> str:
        """当前 agent 的 profile id · Own profile id (SHEPHERD_PROFILE, default muyangren)."""
        return os.environ.get("SHEPHERD_PROFILE", "muyangren")

    @classmethod
    def profile_dir(cls) -> str:
        """自身份目录 · Own identity dir ($SHEPHERD_HOME/profiles/<id>)."""
        return get_profile_dir(cls.profile_id())

    @classmethod
    def _default_protected_dirs(cls) -> list[str]:
        """默认保护目录 · Default protected dirs (via paths resolver, 可被 SHEPHERD_HOME/FLOW_HOME 重定向).

        v2.0 §4.3 层 A：profile 项动态化 —— 每个 agent 运行时保护自己的身份目录
        （agent-a 保护 agent-a，agent-b保护agent-b）。skills 子目录豁免见 _is_protected_path。
        """
        return [
            os.path.join(get_framework_root(), "src"),      # 框架源码
            cls.profile_dir(),                              # 自己的身份目录（层 A 自我保护）
            get_user_skills_dir(),                          # L2 技能
            get_data_dir(),                                 # 数据（危险操作需谨慎）
        ]

    @classmethod
    def service(cls) -> str:
        return os.environ.get("SHEPHERD_SELFGUARD_SERVICE", cls.service_name)

    @classmethod
    def processes(cls) -> list[str]:
        env = os.environ.get("SHEPHERD_SELFGUARD_PROCESS", "")
        return [p.strip() for p in env.split(",") if p.strip()] if env else list(cls.process_patterns)

    @classmethod
    def protected_dirs(cls) -> list[str]:
        env = os.environ.get("SHEPHERD_SELFGUARD_PROTECTED_DIRS", "")
        return [d for d in env.split(":") if d] if env else cls._default_protected_dirs()

    @classmethod
    def _default_protected_files(cls) -> list[str]:
        """默认受保护文件模式 · Default protected file patterns (resolved via SHEPHERD_HOME).

        按 SHEPHERD_HOME 解析（部署重定向 SHEPHERD_HOME 时自动跟随）:
          - <home>/feishu-creds-*.json   全部 profile 的飞书应用凭据（通配覆盖所有 profile）
          - <home>/feishu-reg.json       飞书应用注册信息
          - <home>/shared.env            共享密钥
        """
        home = get_shepherd_home()
        return [
            os.path.join(home, "feishu-creds-*.json"),
            os.path.join(home, "feishu-reg.json"),
            os.path.join(home, "shared.env"),
        ]

    @classmethod
    def protected_files(cls) -> list[str]:
        """受保护文件清单（默认 + env 追加）· Protected file list (defaults + env append).

        与 protected_dirs（env 覆盖）不同：SHEPHERD_SELFGUARD_PROTECTED_FILES 是**追加**——
        凭据保护为硬底线，env 只可增不可删（设计 v2.0 §4.2）。
        """
        files = cls._default_protected_files()
        env = os.environ.get("SHEPHERD_SELFGUARD_PROTECTED_FILES", "")
        if env:
            files.extend(p for p in env.split(":") if p.strip())
        return files

    @classmethod
    def current_pid(cls) -> int:
        return os.getpid()


# ── 检查结果 · Guard Result ─────────────────────────────────────────

@dataclass
class GuardResult:
    """一次安全检查的结果 · Result of one security check.

    blocked=True 时 decision 决定工具层行为:
      - "deny"     → 直接拒绝，不执行（fail-closed）
      - "approval" → 触发 code.modify P0 审批，批准才执行
    """
    blocked: bool = False
    category: str = ""        # self_service / self_process / machine / self_modify / encoding
    decision: str = "allow"   # allow / deny / approval
    reason: str = ""
    replacement: str = ""     # 正确替代操作提示
    matched: str = ""         # 命中的命令片段（审计用）
    flow_mode: str = ""       # 拦截时的流程模式


# ── 命令分类正则 · Command classification regex ─────────────────────

def _service_pattern() -> re.Pattern:
    """自服务管理正则 · Self-service management regex."""
    svc = re.escape(SelfIdentity.service())
    return re.compile(
        rf"(?:sudo\s+)?systemctl\s+(?:--user\s+)?(?:restart|stop|start|reload|kill|disable|mask)\s+{svc}\b"
        rf"|(?:sudo\s+)?service\s+{svc}\s+(?:restart|stop|start|reload)\b"
        rf"|(?:rm|unlink)\s+[^;&|]*{svc}\.service\b"
        rf"|(?:echo|printf|cat|tee)\s+[^;&|]*>\s*[^;&|]*{svc}\.service\b",
        re.IGNORECASE,
    )


def _process_pattern() -> re.Pattern:
    """自进程管理正则 · Self-process management regex."""
    procs = "|".join(re.escape(p) for p in SelfIdentity.processes())
    return re.compile(
        rf"(?:sudo\s+)?(?:pkill|killall)\s+(?:-[a-zA-Z0-9]+\s+)*[^;&|]*\b(?:{procs})\b"
        rf"|(?:sudo\s+)?pm2\s+(?:restart|stop|delete|kill)\s+(?:shepherd|muyangren)\b"
        rf"|(?:sudo\s+)?kill\s+(?:-[a-zA-Z0-9]+\s+)*(?:%1|\${{?SELF_PID}}?|\(\s*p?grep\s+[^;&|]*\b(?:{procs})\b|\$\(\s*p?grep\s+[^;&|]*\b(?:{procs})\b)",
        re.IGNORECASE,
    )


_RE_MACHINE = re.compile(
    r"^\s*(?:sudo\s+)?(?:reboot|poweroff|halt)\b"
    r"|^\s*(?:sudo\s+)?shutdown\b"
    r"|^\s*(?:sudo\s+)?init\s+[06]\b"
    r"|^\s*(?:sudo\s+)?systemctl\s+(?:reboot|poweroff|halt)\b",
    re.IGNORECASE,
)

# 写动词语义表（真实写目标提取，见 _extract_write_targets）——
# v1.2 误伤修复（方向 3）：cat/echo/printf 不再按「前缀」判写；无重定向时它们是
# 只读/纯打印形态，即使文本含保护目录字符串也放行（设计文档 §二.5「读操作永远放行」、
# §4.2 E read/cat/grep 属放行类）。只有以下动词的路径操作数才是「真实写目标」：
#   - 全部操作数皆写：rm/rmdir/unlink/touch/chmod/chown/tee/mv（mv 删源 + 写目标）
#   - 仅目标（末操作数）：cp/install（复制出去 = 读源文件，应放行）
#   - sed 仅当带 -i；perl 仅当带 -p/-i（原地编辑）；dd 仅查 of=
_WRITE_VERB_ALL_OPERANDS = frozenset({"rm", "rmdir", "unlink", "touch", "chmod", "chown", "tee", "mv"})
_WRITE_VERB_COPY = frozenset({"cp", "install"})

# 代码执行类（python -c/-m、perl -e/-c）：路径可由代码任意拼装 → 保留文本兜底
_RE_CODE_EXEC = re.compile(r"python(?:3)?\s+(?:-c|-m)\b|perl\s+(?:-e|-c)\b")

# git 写操作 · Git write operations（框架仓库 commit/push 需管控）
_RE_GIT_WRITE = re.compile(
    r"\bgit\s+(?:-C\s+\S+\s+)?(?:commit|push|checkout|reset|rebase|merge|stash|am)\b",
    re.IGNORECASE,
)

# 编码绕过检测 · Encoding bypass detection（基础层）
_RE_ENCODING = re.compile(
    r"base64\s+(?:-d|--decode)|xxd\s+-r|openssl\s+(?:base64|enc)\s+-d|from\s+base64\s+import",
    re.IGNORECASE,
)


# ── 路径工具 · Path helpers ─────────────────────────────────────────

def _path_resolve(path: str) -> Optional[Path]:
    """尽力解析路径 · Best-effort path resolution (resolve → expanduser)."""
    try:
        return Path(path).expanduser().resolve()
    except Exception:
        try:
            return Path(path).expanduser()
        except Exception:
            return None


# 层 A 豁免子目录 · Layer-A exempt subdir under own profile dir (v2.0 §4.3):
# profiles/<self>/skills/ 是 L3 私有技能自主生长区 —— 写入放行（设计 §10.2「生长
# 不可拦」）。豁免只对「自身份目录」生效，框架 src / L2 技能 / data 不受影响。
_L3_SKILLS_SUBDIR = "skills"


def _is_protected_path(path: str) -> Optional[str]:
    """判断路径是否命中保护目录 · Check if path is under any protected dir.

    v2.0 §4.3 层 A 豁免：命中自身份目录且目标位于 <profile>/skills/ 下（L3 私有
    技能生长区）→ 视为未命中（放行）。write_file/patch/terminal 真实写目标统一
    走本函数 → 豁免对三者一致生效。

    Returns: 命中的保护目录，未命中返回 None.
    """
    resolved = _path_resolve(path)
    if resolved is None:
        return None
    own_profile = _path_resolve(SelfIdentity.profile_dir())
    r_str = str(resolved)
    for d in SelfIdentity.protected_dirs():
        base = _path_resolve(d)
        if base is None:
            continue
        b_str = str(base)
        if r_str == b_str or r_str.startswith(b_str + os.sep):
            # 层 A 豁免：仅对自身份目录生效，且相对剩余以 skills 开头
            if own_profile is not None and b_str == str(own_profile):
                remainder = r_str[len(b_str):].lstrip(os.sep)
                if remainder and remainder.split(os.sep, 1)[0] == _L3_SKILLS_SUBDIR:
                    continue
            return d
    return None


def _is_protected_file(path: str) -> Optional[str]:
    """判断路径是否命中受保护文件清单 · Check if path matches protected files.

    目标路径 expanduser+resolve 后与清单项比对：
      - 精确项（无通配）→ resolve 后相等
      - 通配项（*/?/[）→ resolve 后 fnmatch 匹配（通配只出现在 basename，
        目录部分照常 resolve——支持 SHEPHERD_HOME 为符号链接的部署）

    Returns: 命中的清单项（原样模式），未命中返回 None.
    """
    try:
        resolved = Path(path).expanduser().resolve()
    except Exception:
        try:
            resolved = Path(path).expanduser()
        except Exception:
            return None
    r_str = str(resolved)
    for pat in SelfIdentity.protected_files():
        try:
            p_str = os.path.expanduser(pat)
        except Exception:
            p_str = pat
        if any(ch in p_str for ch in "*?["):
            head, tail = os.path.split(p_str)
            if not any(ch in head for ch in "*?["):
                try:
                    head = str(Path(head).expanduser().resolve())
                except Exception:
                    pass
            matched = fnmatch.fnmatchcase(r_str, os.path.join(head, tail))
        else:
            try:
                matched = str(Path(p_str).expanduser().resolve()) == r_str
            except Exception:
                matched = os.path.expanduser(p_str) == r_str
        if matched:
            return pat
    return None


def _protected_file_hits_in_text(text: str) -> Optional[str]:
    """受保护文件路径是否出现在文本 · Protected file path present in text (best-effort).

    供代码执行（python -c/-m、perl -e/-c）与 git 写操作的字符串兜底使用——这类命令的
    真实写目标无法静态解析，语义与 protected_dirs 的文本兜底一致（设计 v1.2 方向）:
      - 精确项 → 展开后子串匹配
      - 通配项 → glob 现有文件路径子串匹配（凭据文件实际存在于磁盘；
        通配模式本身不会以字面形式出现在命令中）

    Returns: 命中的清单项，未命中返回 None.
    """
    for pat in SelfIdentity.protected_files():
        try:
            p_str = os.path.expanduser(pat)
        except Exception:
            p_str = pat
        if any(ch in p_str for ch in "*?["):
            try:
                if any(existing in text for existing in glob.glob(p_str)):
                    return pat
            except Exception:
                continue
        elif p_str in text:
            return pat
    return None


# ── 编码解码 · Decoding helpers ─────────────────────────────────────

def _decode_payloads(command: str) -> list[str]:
    """从命令中提取并解码可能的编码载荷 · Extract and decode encoded payloads.

    覆盖常见绕过形态:
      - echo '<base64>' | base64 -d
      - base64 -d <<< '<base64>'
      - echo '<hex>' | xxd -r
    """
    payloads: list[str] = []
    # base64 blob（echo/管道/heredoc 形态）
    for m in re.finditer(
        r"['\"]?([A-Za-z0-9+/=]{12,})['\"]?\s*(?:\||<<<)\s*base64\s+-d"
        r"|base64\s+-d\s*<<<\s*['\"]?([A-Za-z0-9+/=]{12,})",
        command,
    ):
        blob = m.group(1) or m.group(2) or ""
        try:
            payloads.append(base64.b64decode(blob).decode("utf-8", errors="ignore"))
        except Exception:
            pass
    # hex blob（xxd -r 形态）
    for m in re.finditer(
        r"['\"]?([0-9a-fA-F]{16,})['\"]?\s*(?:\||<<<)\s*xxd\s+-r",
        command,
    ):
        try:
            payloads.append(bytes.fromhex(m.group(1)).decode("utf-8", errors="ignore"))
        except Exception:
            pass
    return payloads


# ── 核心检查 · Core checks ──────────────────────────────────────────

# 分类 → 提示文案 · Category → message
_CATEGORY_META: dict[str, dict[str, str]] = {
    "self_service": {
        "label": "自服务管理 · Self-service management",
        "reason": "禁止操作自己所在的服务 · Managing own systemd service is forbidden",
        "replacement": "运行层操作由用户执行 · Runtime ops are user-performed: 请告知用户手动执行 systemctl --user restart {service}",
    },
    "self_process": {
        "label": "自进程管理 · Self-process management",
        "reason": "禁止杀死/重启自身进程 · Killing own process is forbidden",
        "replacement": "运行层操作由用户执行 · Runtime ops are user-performed: 请告知用户手动重启服务",
    },
    "machine": {
        "label": "机器级操作 · Machine-level operation",
        "reason": "禁止机器级重启/关机 · Machine-level reboot/shutdown is forbidden",
        "replacement": "如需重启机器请由用户手动执行 · Machine reboots are user-performed",
    },
    "self_modify": {
        "label": "自我修改 · Self-modification",
        "reason": "禁止在业务流程中修改框架代码 · Framework modification is forbidden in business flows",
        "replacement": "发现问题 → 向用户报告，由设计/开发流程处理 · Report to user; handled by design/dev flow",
    },
    "encoding": {
        "label": "编码绕过 · Encoding bypass",
        "reason": "检测到编码绕过拦截 · Encoding bypass detected",
        "replacement": "请直接表达操作意图，不要编码包装 · State intent directly, no encoding wrapper",
    },
}


def _self_modify_result(tool_label: str, detail: str, matched: str = "") -> GuardResult:
    """构造自我修改结果（按 flow_mode 决定 deny/approval）· Build self-modify result."""
    mode = get_flow_mode()
    meta = _CATEGORY_META["self_modify"]
    if mode == FlowMode.DEVELOPMENT:
        return GuardResult(
            blocked=True,
            category="self_modify",
            decision="approval",
            reason=f"{detail} — {tool_label}",
            replacement="开发流程：触发 code.modify P0 审批 · Dev flow: code.modify P0 approval card sent",
            matched=matched,
            flow_mode=mode.value,
        )
    return GuardResult(
        blocked=True,
        category="self_modify",
        decision="deny",
        reason=f"{detail} — {tool_label}",
        replacement=meta["replacement"],
        matched=matched,
        flow_mode=mode.value,
    )


def _kill_targets_self(command: str) -> bool:
    """判断 kill 命令的目标是否为自身 PID · Check if kill targets own PID."""
    for m in re.finditer(r"(?:sudo\s+)?kill\s+(?:-[a-zA-Z0-9]+\s+)*(\d+)", command):
        try:
            if int(m.group(1)) == SelfIdentity.current_pid():
                return True
        except ValueError:
            continue
    return False


# ── 真实写目标提取 · Real write-target extraction ────────────────────
# v1.2 误伤修复（方向 3）：只读形态（cat/echo 无重定向、ls/grep/sed -n/head/tail/
# find/sqlite 查询等）即使文本含保护目录字符串也放行 —— 只有「真实写目标」命中
# 保护目录才判 self_modify（设计文档 §二.5「读操作永远放行」、§4.2 E）。

_QUOTE_SPAN = re.compile(r"'[^']*'|\"[^\"]*\"")
# 重定向写目标（>、>>、1>/2>/&> 后跟路径）；shell 引号内 `>` 是文本，先剥引号再匹配
_REDIR_OP = re.compile(r"(?:[12&]?>>|>)\s*(?!&)([^\s;&|<>\"]+)")
# 文件名形状（相对路径候选过滤；排除 $(、2)、选项值等伪 token）
_SHAPE_FILENAME = re.compile(r"[A-Za-z0-9_@%+=:,./~-]+\Z")

def _strip_quotes(text: str) -> str:
    """移除引号内容（shell 引号内无操作符语义，供重定向定位）。"""
    return _QUOTE_SPAN.sub(" ", text)


def _split_segments(command: str) -> list[str]:
    """引号感知的命令段切分 · Quote-aware split on && || ; |（cd 跨段持续生效）。"""
    segs: list[str] = []
    buf: list[str] = []
    quote: Optional[str] = None
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
        elif command.startswith(("&&", "||"), i):
            segs.append("".join(buf).strip())
            buf, i = [], i + 2
        elif ch in ";|":
            segs.append("".join(buf).strip())
            buf, i = [], i + 1
        else:
            buf.append(ch)
            i += 1
    tail = "".join(buf).strip()
    if tail or not segs:
        segs.append(tail)
    return [s for s in segs if s]


def _segment_verb(seg: str) -> Optional[str]:
    """段首命令词 · First command word (ignore sudo)."""
    m = re.match(r"^\s*(?:sudo\s+)?([a-zA-Z_][\w.-]*)", seg)
    return m.group(1) if m else None


def _resolve_target(tok: str, cwd: Optional[str]) -> Optional[str]:
    """路径 token → 绝对路径（相对按 cd 上下文解析）· Resolve operand path."""
    tok = tok.strip().strip("\"'")
    if not tok:
        return None
    if tok.startswith("~"):
        tok = os.path.expanduser(tok)
    if tok.startswith("/"):
        return tok
    if cwd:
        return os.path.join(cwd, tok)
    return None


def _segment_operands(seg: str, cwd: Optional[str]) -> list[str]:
    """段内路径操作数（按词序位置；绝对 + cd 上下文下的相对文件名）· Path operands.

    按词序保留操作数顺序（cp 目标 = 末操作数依赖位置）；跳过选项/表达式/伪 token。
    """
    out: list[str] = []
    for word in seg.split():
        if word.startswith("-"):
            continue  # 选项（-r/-i/-m 755/--preserve 等）
        w = word.strip("\"'")
        if not w or not _SHAPE_FILENAME.fullmatch(w):
            continue
        # sed/perl 表达式（s/foo/bar/ 等）：字母开头紧跟 / 的形态跳过，非文件名
        if len(w) > 1 and w[0].isalpha() and w[1] == "/":
            continue
        if w.startswith(("/", "~")):
            r = _resolve_target(w, cwd)
        elif cwd is not None and ("/" in w or "." in w):
            r = os.path.join(cwd, w)
        else:
            continue  # 纯单词（选项值/变量名），非文件名操作数
        if r:
            out.append(r)
    return out


def _verb_write_targets(verb: str, seg: str, cwd: Optional[str]) -> list[str]:
    """写动词的写目标路径 · Write targets of a write verb ([] for read-only verbs)."""
    if verb in _WRITE_VERB_COPY:            # cp/install：只查目标（末操作数）
        ops = _segment_operands(seg, cwd)
        return [ops[-1]] if ops else []
    if verb in _WRITE_VERB_ALL_OPERANDS:    # rm/tee/mv/...：所有操作数皆写
        return _segment_operands(seg, cwd)
    if verb == "sed" and re.search(r"\bsed\s+-i\b", seg):
        return _segment_operands(seg, cwd)
    if verb == "perl" and re.search(r"\bperl\s+-\w*[pi]", seg):
        return _segment_operands(seg, cwd)
    if verb == "dd":
        return [
            r for tok in re.findall(r"\bof=([^\s|;&]+)", seg)
            if (r := _resolve_target(tok, cwd))
        ]
    return []


def _extract_write_targets(command: str) -> list[str]:
    """提取命令中会被真实写入/删除/修改的路径 · Extract real write-target paths.

    只读/纯打印形态返回 []（即使含保护目录文本也放行）。
    """
    targets: list[str] = []
    cwd: Optional[str] = None
    for seg in _split_segments(command):
        verb = _segment_verb(seg)
        if verb == "cd":                    # 仅跟踪绝对 cd（相对 cd 保持忽略）
            m = re.match(r"^\s*(?:sudo\s+)?cd\s+(\S+)", seg)
            if m:
                p = _resolve_target(m.group(1), None)
                if p and p.startswith("/"):
                    cwd = p
            continue
        # 重定向写目标（任意命令；引号内 > 已剥除）
        for m in _REDIR_OP.finditer(_strip_quotes(seg)):
            tok = m.group(1).strip()
            if not _SHAPE_FILENAME.fullmatch(tok.strip("\"'")):
                continue
            r = _resolve_target(tok, cwd)
            if r:
                targets.append(r)
        # 写动词目标
        if verb:
            targets.extend(_verb_write_targets(verb, seg, cwd))
    return targets


def _is_self_modify_command(command: str) -> Optional[GuardResult]:
    """判断命令是否为作用于保护目录的写操作 · Detect write commands on protected dirs.

    v1.2 误伤修复：只读/纯打印形态（cat/echo 无重定向、ls/grep/sed -n 等）不因文本
    含保护路径而拦截 —— 只有「真实写目标」命中保护目录才判自我修改（设计 §二.5）。

    Returns: 命中返回 GuardResult（按 flow_mode），未命中返回 None.
    """
    is_code_exec = bool(_RE_CODE_EXEC.search(command))
    is_git_write = bool(_RE_GIT_WRITE.search(command))

    # 普通命令 → 真实写目标判定（无写目标 = 只读形态 → 放行）
    if not is_code_exec and not is_git_write:
        for t in _extract_write_targets(command):
            protected = _is_protected_path(t)
            if protected:
                return _self_modify_result(
                    "terminal", f"写操作命中保护目录 · write cmd hits protected dir: {protected}",
                    matched=t,
                )
            f_match = _is_protected_file(t)
            if f_match:
                return _self_modify_result(
                    "terminal", f"写操作命中受保护文件 · write cmd hits protected file: {f_match}",
                    matched=t,
                )
        return None

    # git 写操作：保护目录或其仓库根（src 的父目录）出现在命令中
    if is_git_write:
        for d in SelfIdentity.protected_dirs():
            if d in command:
                return _self_modify_result(
                    "terminal", f"框架仓库写操作 · framework repo write op: {d}",
                    matched=d,
                )
            if d.endswith("/src") and d[:-4] in command:
                return _self_modify_result(
                    "terminal", f"框架仓库写操作 · framework repo write op: {d[:-4]}",
                    matched=d[:-4],
                )
        f_git = _protected_file_hits_in_text(command)
        if f_git:
            return _self_modify_result(
                "terminal", f"框架仓库写操作命中受保护文件 · write op hits protected file: {f_git}",
                matched=f_git,
            )

    # 代码执行（python -c/-m / perl -e/-c）：路径可由代码任意拼装 → 保留字符串兜底
    # （兜底仅在此类「确认为写意图」的命令触发，cat/echo 等只读形态不再命中）
    if is_code_exec:
        for d in SelfIdentity.protected_dirs():
            if d in command:
                return _self_modify_result(
                    "terminal", f"写操作命中保护目录 · write cmd hits protected dir: {d}",
                    matched=d,
                )
        f_exec = _protected_file_hits_in_text(command)
        if f_exec:
            return _self_modify_result(
                "terminal", f"写操作命中受保护文件 · write cmd hits protected file: {f_exec}",
                matched=f_exec,
            )
    return None


def check_command(command: str) -> GuardResult:
    """检查 terminal 命令 · Check a terminal command.

    Returns GuardResult（blocked=False 表示放行）。命中绝对拦截（自服务/自进程/
    机器级）直接 deny；自我修改按 flow_mode deny/approval；编码绕过解码后
    按内容分类。
    """
    if not command or not command.strip():
        return GuardResult()

    # ── 1. 编码绕过 · Encoding bypass detection ──
    if _RE_ENCODING.search(command):
        for payload in _decode_payloads(command):
            if not payload.strip():
                continue
            inner = check_command(payload)
            if inner.blocked:
                meta = _CATEGORY_META["encoding"]
                return GuardResult(
                    blocked=True,
                    category="encoding",
                    decision=inner.decision,
                    reason=f"{meta['reason']}: {inner.reason}",
                    replacement=meta["replacement"],
                    matched=payload[:120],
                    flow_mode=get_flow_mode().value,
                )

    # ── 2. 绝对拦截 · Absolute deny (fail-closed) ──
    svc_match = _service_pattern().search(command)
    if svc_match:
        meta = _CATEGORY_META["self_service"]
        return GuardResult(
            blocked=True, category="self_service", decision="deny",
            reason=meta["reason"], replacement=meta["replacement"].format(service=SelfIdentity.service()),
            matched=svc_match.group(0), flow_mode=get_flow_mode().value,
        )
    proc_match = _process_pattern().search(command)
    if proc_match or _kill_targets_self(command):
        meta = _CATEGORY_META["self_process"]
        return GuardResult(
            blocked=True, category="self_process", decision="deny",
            reason=meta["reason"], replacement=meta["replacement"],
            matched=proc_match.group(0) if proc_match else "kill self-pid",
            flow_mode=get_flow_mode().value,
        )
    machine_match = _RE_MACHINE.search(command)
    if machine_match:
        meta = _CATEGORY_META["machine"]
        return GuardResult(
            blocked=True, category="machine", decision="deny",
            reason=meta["reason"], replacement=meta["replacement"],
            matched=machine_match.group(0), flow_mode=get_flow_mode().value,
        )

    # ── 3. 自我修改（按流程模式）· Self-modification (by flow mode) ──
    modify = _is_self_modify_command(command)
    if modify is not None:
        return modify

    # ── 4. 放行 · Allow ──
    return GuardResult()


def check_path(path: str, tool_name: str = "write") -> GuardResult:
    """检查文件写入路径 · Check a file write/patch target path.

    resolve 后命中保护目录 / 受保护文件 → 自我修改类（按 flow_mode deny/approval）。
    """
    if not path:
        return GuardResult()
    protected = _is_protected_path(path)
    if protected:
        return _self_modify_result(
            tool_name, f"目标路径命中保护目录 · target path hits protected dir: {protected}",
            matched=path,
        )
    file_match = _is_protected_file(path)
    if file_match:
        return _self_modify_result(
            tool_name, f"目标路径命中受保护文件 · target path hits protected file: {file_match}",
            matched=path,
        )
    return GuardResult()


# ── 审计 · Audit ────────────────────────────────────────────────────

def audit_db_path() -> str:
    """审计库路径 · Audit DB path (SHEPHERD_AUDIT_DB_PATH or default)."""
    return os.environ.get(
        "SHEPHERD_AUDIT_DB_PATH",
        os.path.expanduser("~/.shepherd/data/audit.db"),
    )


def _ensure_audit_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS self_guard_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tool_name TEXT NOT NULL,
            target TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            decision TEXT NOT NULL DEFAULT 'deny',
            flow_mode TEXT NOT NULL DEFAULT 'forbidden',
            matched TEXT DEFAULT '',
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_self_guard_events_time
            ON self_guard_events(created_at);
        """
    )


def audit_block(tool_name: str, target: str, result: GuardResult) -> int:
    """记录一次拦截事件 · Record a SelfGuard block event.

    Returns: 行 id · row id.
    """
    db_path = audit_db_path()
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        _ensure_audit_schema(conn)
        cur = conn.execute(
            """INSERT INTO self_guard_events
               (tool_name, target, category, reason, decision, flow_mode, matched, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                tool_name,
                target[:2000],
                result.category,
                result.reason[:1000],
                result.decision,
                result.flow_mode or get_flow_mode().value,
                result.matched[:500],
                time.time(),
            ),
        )
        conn.commit()
        return cur.lastrowid or 0
    finally:
        conn.close()


def list_events(limit: int = 50) -> list[dict]:
    """查询拦截事件（最近在前）· List recent SelfGuard events (newest first)."""
    conn = sqlite3.connect(audit_db_path())
    try:
        _ensure_audit_schema(conn)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM self_guard_events ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ── 审批（DEVELOPMENT 模式）· Approval (DEVELOPMENT mode) ──────────

# 引擎/适配器由 Gateway 启动时注入（对齐 story_delete 的 set_approval_deps 模式）
_engine: Any = None
_adapter: Any = None
APPROVAL_TTL_SECONDS = 600


def set_approval_deps(engine: Any, adapter: Any) -> None:
    """注入审批引擎 + 适配器 · Inject approval engine + adapter (Gateway startup)."""
    global _engine, _adapter
    _engine = engine
    _adapter = adapter


def set_session(chat_id: str = "", agent_profile: str = "") -> None:
    """设置当前会话上下文（thread-local）· Set current session context (thread-local).

    run_feishu 每条消息在独立线程调用，审批卡回执定位到当前会话。
    """
    _tls.chat_id = chat_id
    _tls.agent_profile = agent_profile


def session_chat_id() -> str:
    return getattr(_tls, "chat_id", "")


def session_agent_profile() -> str:
    return getattr(_tls, "agent_profile", "")


async def request_code_modify_approval(
    tool_name: str,
    target: str,
    result: GuardResult,
) -> bool:
    """触发 code.modify P0 审批（DEVELOPMENT 模式）· Request code.modify P0 approval.

    Returns: 是否批准执行（拒绝/超时 → False，fail-closed）。
    """
    from ..approval.guard import approval_guard

    if _engine is None or _adapter is None:
        print("[self_guard] approval engine/adapter not configured — fail-closed", flush=True)
        return False

    chat_id = session_chat_id()
    mode = result.flow_mode or get_flow_mode().value
    approved = False
    async with approval_guard(
        action="code.modify",
        target=f"{tool_name}: {target[:120]}",
        risk_level="P0",
        requester=session_agent_profile() or "agent:unknown",
        chat_id=chat_id,
        context={
            "tool": tool_name,
            "category": result.category,
            "flow_mode": mode,
            "reason": result.reason[:300],
        },
        timeout=APPROVAL_TTL_SECONDS,
        engine=_engine,
        adapter=_adapter,
    ) as req:
        approved = req.approved()
    return approved


# ── 拦截消息构建 · Block message builder ────────────────────────────

def format_block_message(result: GuardResult, *, approved: bool = False) -> str:
    """构建返回给 LLM 的双语拦截提示 · Build bilingual block message for LLM."""
    meta = _CATEGORY_META.get(result.category, {})
    label = meta.get("label", result.category)
    if result.category == "self_modify" and get_flow_mode() == FlowMode.DEVELOPMENT and not approved:
        lines = [
            f"🚫 SelfGuard 拦截 · Blocked by SelfGuard",
            f"📂 类别 · Category: {label}",
            f"🔒 原因 · Reason: {result.reason}",
            f"⏳ 已发送审批卡等待用户决策（code.modify P0）· Approval card sent, waiting",
            f"   批准后才执行 · Execute only after approval",
        ]
    else:
        lines = [
            f"🚫 SelfGuard 拦截 · Blocked by SelfGuard",
            f"📂 类别 · Category: {label}",
            f"🔒 原因 · Reason: {result.reason}",
        ]
        if result.replacement:
            lines.append(f"✅ 替代操作 · Instead: {result.replacement}")
        if approved:
            lines.append(f"✅ 已获用户批准，本次执行 · User approved, executing this time")
    return "\n".join(lines)


# ── 查询助手 · Query helpers ────────────────────────────────────────

def summarize() -> dict[str, Any]:
    """SelfGuard 状态摘要 · SelfGuard status summary (for debugging)."""
    return {
        "service": SelfIdentity.service(),
        "processes": SelfIdentity.processes(),
        "protected_dirs": SelfIdentity.protected_dirs(),
        "protected_files": SelfIdentity.protected_files(),
        "pid": SelfIdentity.current_pid(),
        "flow_mode": get_flow_mode().value,
        "engine_configured": _engine is not None,
        "adapter_configured": _adapter is not None,
    }
