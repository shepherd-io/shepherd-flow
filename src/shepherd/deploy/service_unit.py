"""网关服务定义生成器 · Gateway service-unit generator.

服务定义（systemd 用户级单元）**既不是仓库资产，也不是手工文件** —— 由本模块按
实例参数**渲染**、由命令行**安装**（设计依据：``docs/design/configuration.md`` §7.2）。

为什么是代码生成而不是模板文件
    模板文件一旦被复制，差异就转移到副本里，副本就开始跑偏。让差异成为**参数**
    （解释器 / 工作目录 / 环境文件 / 重启策略都是参数），副本才不可能跑偏。

为什么 render 与 install 分家
    ``render`` 只打印、不落盘 —— 供测试与「期望定义 vs 已安装定义」比对；
    ``install`` 落盘 + ``daemon-reload`` +（可选）``enable``。同一组参数渲染两次
    必须**逐字相同**，这条判据只有在 render 是纯函数时才成立。

为什么收尾是一个入口（单一完成路径）
    :func:`finalize` = 「渲染并安装 unit + 落完成标记」。安装器（``scripts/install.sh``）
    与将来的 ``update`` 复用**同一个**收尾入口 —— 否则「刚装的」与「升过级的」会
    分叉，而分叉只在出事时暴露。

ExecStartPost 的解释器选择（读本层注释即可复核这个选择）
    本机真身的 ``ExecStartPost`` 用的是**系统** ``/usr/bin/python3``（该机系统 python
    恰好带 ``requests`` / ``yaml``）。生成器**统一走仓库 venv**，理由是：
    venv 由安装器的 ``python-deps`` 阶段保证装全本仓库依赖（含 requests / yaml），
    而系统 python 是否带这两个包**因发行版与机器而异**（干净机器上常缺）⇒
    统一走 venv 才不会换一台机器就静默播报失败。可用 ``--notify-python`` 覆盖。

退出码 · Exit codes
    0 = 成功；2 = 配置/用法错误（**立刻停下说清，不进退避重试**）；
    3 = 系统操作失败（``systemctl`` 执行失败等，可重试的运维层）。

用法 · Usage
    python -m shepherd.deploy.service_unit render   --profile <id> --repo <path> --venv <path>
    python -m shepherd.deploy.service_unit resolve  --profile <id> [--unit-dir DIR]
    python -m shepherd.deploy.service_unit install  --profile <id> --repo <path> --venv <path> \\
        [--unit-dir DIR] [--enable] [--force] [--dry-run]
    python -m shepherd.deploy.service_unit finalize --profile <id> --repo <path> --venv <path> \\
        [--unit-dir DIR] [--enable] [--force] [--commit SHA] [--branch BR] [--dry-run]

单元名**由角色派生**（单一真源，不另设参数）：读该 profile 的
``$SHEPHERD_HOME/profiles/<id>/profile.yaml`` 顶层 ``role`` ——
``platform-admin`` ⇒ ``shepherd-listener.service``；其余（含未声明 / 读不到）
⇒ ``shepherd-<profile>.service``。``resolve`` 只打印派生出的单元路径，供安装器
取用（bash 不自己拼名字，否则就是第二份真相）。

Design: docs/design/configuration.md
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

from ..paths import get_framework_root, get_shepherd_home
from ..security.roles import ROLE_PLATFORM_ADMIN, read_declared_role_at
from .extensions import VERTICAL_EXTENSION, WEB_EXTENSION, extensions_dir

#: unit 名模板 —— 「谁的服务」自解释（`shepherd-<profile>.service`）
UNIT_NAME_TEMPLATE = "shepherd-{profile}.service"

#: 管理员的单元名 —— 与既有实例形态一致，一眼可辨（跟普通实例**长得不一样**）
ADMIN_UNIT_NAME = "shepherd-listener.service"

#: 完成标记：文件名与结构版本（重跑幂等 / 升级判据的载体）
COMPLETION_MARKER_NAME = ".shepherd-bootstrap-complete"
COMPLETION_SCHEMA_VERSION = 1

#: 网关入口与启动播报（相对仓库根的路径）
GATEWAY_ENTRY_REL = os.path.join("src", "shepherd", "gateway", "run_feishu.py")
STARTUP_NOTIFY_REL = os.path.join("scripts", "startup_notify.py")

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_SYSTEM = 3


class UnitConfigError(RuntimeError):
    """配置类错误 —— 立刻非零退出并说清，**不进**退避重试环（configuration.md §7.5）。"""


# ── 单元名派生 · Unit-name derivation（单一真源）─────────────────────────


def resolve_unit_name(profile: str, shepherd_home: str) -> tuple[str, str | None]:
    """按角色派生单元名 · Derive the unit name from the profile's declared role.

    单元名**只有一个来源** —— ``profile.yaml`` 顶层的 ``role``：

      - ``platform-admin`` ⇒ :data:`ADMIN_UNIT_NAME`（``shepherd-listener.service``）
      - 其余 / 未声明 / 读不到 ⇒ :data:`UNIT_NAME_TEMPLATE`（``shepherd-<profile>.service``）

    返回 ``(unit_name, note)``：读不到 profile / role 时 ``note`` 是一行**提示**
    （调用方打印）——「不静默猜」：名字可以按普通命名走，但绝不假装读到了角色。
    """
    standard = UNIT_NAME_TEMPLATE.format(profile=profile)
    config_path = os.path.join(shepherd_home, "profiles", profile, "profile.yaml")
    if not os.path.isfile(config_path):
        return standard, (
            f"提示: profile 不存在（{config_path}）⇒ 按普通命名 {standard}"
        )
    role = read_declared_role_at(config_path)  # 绝不抛：读不到 ⇒ None
    if role is None:
        # 文件在、但没有合法 role ⇒ 这是**正常**的 standard 形态，不必提示。
        return standard, None
    if role == ROLE_PLATFORM_ADMIN:
        return ADMIN_UNIT_NAME, None
    return standard, None


def _other_unit_name(profile: str, unit_name: str) -> str | None:
    """同一身份的**另一种命名** · The other naming for the same identity.

    ``unit_name`` 不在本生成器的两种命名之内（自定义名，测试或将来形态）⇒ 无从判
    「另一种命名」，返回 ``None``（不做启发式猜测）。
    """
    standard = UNIT_NAME_TEMPLATE.format(profile=profile)
    if unit_name == standard:
        return ADMIN_UNIT_NAME
    if unit_name == ADMIN_UNIT_NAME:
        return standard
    return None


def _unit_is_enabled_in(unit_dir: str, unit_name: str) -> bool:
    """``unit_dir`` 里该单元是否处于 enabled · Is the unit enabled in this dir.

    启用态在**文件系统上唯一的痕迹**是 ``<target>.wants/`` / ``<target>.requires/``
    下的链接（``systemctl --user enable`` 就写这个）。这里**刻意不调 systemctl**：

      - systemctl 只看它启动时固定的单元搜索路径 ⇒ ``--unit-dir`` 重定向它看不见，
        判据会与「可重定向」这条原则矛盾；
      - 真机上可能**恰好存在同名单元**（本机就有一个 enabled 的
        ``shepherd-listener.service``）⇒ 用 systemctl 会把别的实例误判成本次冲突。

    只看 ``unit_dir`` ⇒ 判据与重定向一致、可离线复现。``lexists`` 含悬空链接
    （链接在即「用户曾 enable 过」，改名同样不安全）。
    """
    try:
        entries = os.listdir(unit_dir)
    except OSError:
        return False
    for entry in entries:
        if not (entry.endswith(".wants") or entry.endswith(".requires")):
            continue
        if os.path.lexists(os.path.join(unit_dir, entry, unit_name)):
            return True
    return False


def _rename_conflict(params: "UnitParams") -> str | None:
    """改名冲突（已 enabled）⇒ 报错文案；无冲突 ⇒ ``None``。

    同一身份若**另一种命名**的单元已 enabled，两个单元会同时连同一个飞书 App
    （双连：同一条消息被回两次 / 抢同一个长连接）。这里**绝不**自动停用/删除/覆盖
    别人的单元，只把话说清楚让人来处置。
    """
    other = _other_unit_name(params.profile, params.unit_name)
    if other is None:
        return None
    other_path = os.path.join(params.unit_dir, other)
    if not os.path.lexists(other_path):
        return None
    if not _unit_is_enabled_in(params.unit_dir, other):
        return None
    return (
        f"同一身份（{params.profile}）的另一种命名单元已 enabled: {other}"
        f"（本次期望: {params.unit_name}）—— 两个单元会同时连同一个飞书 App（双连）。"
        f"请先 `systemctl --user disable --now {other}`，再重跑；"
        f"本安装器**绝不**自动停用 / 删除 / 覆盖别人的单元"
    )


def _rename_warning(params: "UnitParams") -> str | None:
    """改名提示（存在但**未** enabled）⇒ 警告文案；否则 ``None``（警告后继续）。"""
    other = _other_unit_name(params.profile, params.unit_name)
    if other is None:
        return None
    other_path = os.path.join(params.unit_dir, other)
    if not os.path.lexists(other_path):
        return None
    if _unit_is_enabled_in(params.unit_dir, other):
        return None  # 已 enabled 走 _rename_conflict，不是警告
    return (
        f"同一身份的另一种命名单元已存在但**未** enabled: {other}"
        f"（本次生成: {params.unit_name}）—— 继续；确认弃用后可自行删除旧文件"
    )


@dataclass(frozen=True)
class UnitParams:
    """渲染一份网关服务定义所需的**全部**参数（无隐式默认 —— 全部显式化）。"""

    profile: str
    repo: str
    venv: str
    home: str
    shepherd_home: str
    unit_dir: str
    unit_name: str
    notify_python: str
    enable: bool = False
    force: bool = False
    dry_run: bool = False
    #: 壳目录（写进 ``Environment=WEB_UI_DIR=``）；``None`` ⇒ 该行不出现
    web_ui_dir: str | None = None
    #: 垂类目录（写进 ``Environment=SHEPHERD_VERTICAL=``）；``None`` ⇒ 该行不出现
    vertical: str | None = None

    # ── 派生路径 ──
    @property
    def unit_path(self) -> str:
        return os.path.join(self.unit_dir, self.unit_name)

    @property
    def venv_python(self) -> str:
        return os.path.join(self.venv, "bin", "python")

    @property
    def gateway_entry(self) -> str:
        return os.path.join(self.repo, GATEWAY_ENTRY_REL)

    @property
    def startup_notify(self) -> str:
        return os.path.join(self.repo, STARTUP_NOTIFY_REL)

    @property
    def shared_env(self) -> str:
        return os.path.join(self.shepherd_home, "shared.env")

    @property
    def profile_env(self) -> str:
        return os.path.join(self.shepherd_home, "profiles", self.profile, "profile.env")

    @property
    def completion_marker(self) -> str:
        return os.path.join(self.shepherd_home, COMPLETION_MARKER_NAME)


# ── 渲染 · Render ──────────────────────────────────────────────────────


def _render_extension_env(params: "UnitParams") -> str:
    """扩展环境变量那几行（没有扩展就一行都不写 —— 不多出空注释）。

    为什么写在 unit 里而不是让内核自己猜：扩展落在 ``$SHEPHERD_HOME/extensions/<name>``，
    内核只看得到环境变量。默认值来自**实例布局**（目录存在才写），而显式设置的值
    （``--web-ui-dir`` / 环境变量）永远优先 —— 开发时挂工作区的壳只改环境变量、不改代码
    （设计 §四）。
    """
    lines: list[str] = []
    if params.web_ui_dir:
        lines.append(f"Environment=WEB_UI_DIR={params.web_ui_dir}")
    if params.vertical:
        lines.append(f"Environment=SHEPHERD_VERTICAL={params.vertical}")
    if not lines:
        return ""
    return (
        "# 扩展（壳 / 垂类）落在实例内（$SHEPHERD_HOME/extensions/<name>）：\n"
        "# 显式设置的值永远优先；没显式给才按实例里已装的扩展派生（§7.4）。\n"
        + "\n".join(lines)
        + "\n"
    )


def render(params: UnitParams) -> str:
    """按参数渲染服务定义文本 · Render the unit text.

    纯函数：同一组参数渲染两次**逐字相同**（判据）。文本里**没有**时间戳、随机数、
    主机名或任何未参数化的部署信息。
    """
    ext_env = _render_extension_env(params)
    # 路径一律**字面绝对路径**（不用 systemd 的 %h 说明符）——
    # 判据「可重定向：必须支持 HOME / SHEPHERD_HOME / --unit-dir 重定向」要求
    # `SHEPHERD_HOME` 指到非 ~ 场景时 unit 跟着走；`%h` 由 systemd 按部署用户解析，
    # 无视 SHEPHERD_HOME，会把重定向悄悄吃掉。
    return f"""\
[Unit]
Description=Shepherd Gateway ({params.profile} · Feishu WebSocket)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
# 身份**显式**声明（不依赖「默认 profile 是某只羊」这种隐含约定）
Environment=SHEPHERD_PROFILE={params.profile}
# HOME 显式钉死：进程与子进程（含 startup_notify）一律以部署用户的 home 为准
Environment=HOME={params.home}
# 运行时数据目录与 HOME **成对**钉死（configuration.md §7.4）：
# 只改 HOME 不钉数据目录的后果是静默的 —— 进程会去找「新家目录下的数据目录」，
# 找不到就新建一个，进程照跑、数据却换了地方。
Environment=SHEPHERD_HOME={params.shepherd_home}
{ext_env}EnvironmentFile={params.shared_env}
EnvironmentFile={params.profile_env}
# 解释器 = 本仓库自己的 venv（不借用别的项目 / 别的机器的解释器）
ExecStart={params.venv_python} {params.gateway_entry}
# 启动播报：默认同一 venv（见模块头「ExecStartPost 的解释器选择」）
ExecStartPost={params.notify_python} {params.startup_notify} {params.profile}
WorkingDirectory={params.repo}
Restart=always
# 配置类退出码（2 = 缺凭据 / 技能重名等「重试一万次也一样」的错误）**不重启**：
# 否则一次确定的配置错误会变成每 5 秒一次的无限重启（实测重启计数 462），
# 日志刷屏之外，还让 `systemctl status` 永远停在 activating。运维层失败（1）照旧重试。
RestartPreventExitStatus=2
RestartSec=5
RestartMaxDelaySec=60
RestartSteps=3
KillMode=mixed
KillSignal=SIGTERM
TimeoutStopSec=210
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
"""


# ── 校验 · Validation（配置类错误在**正确的层**失败）────────────────────


def validate_for_install(params: UnitParams) -> None:
    """安装前的配置类前置检查 —— 缺什么**立刻说清**（不进退避重试）。"""
    problems: list[str] = []

    if not os.path.isdir(params.repo):
        problems.append(f"仓库目录不存在: {params.repo}")
    elif not os.path.isfile(params.gateway_entry):
        problems.append(f"仓库里没有网关入口: {params.gateway_entry}")

    if not os.path.isfile(params.venv_python):
        problems.append(f"解释器不存在: {params.venv_python}（先跑 venv / python-deps 阶段）")
    elif not _interpreter_has_shepherd(params.venv_python):
        # 「解释器存在 ≠ 装得上本仓库」—— 这是 configuration.md §7.2 点名的硬闸
        problems.append(
            f"解释器里没有本仓库（import shepherd 失败）: {params.venv_python}；"
            "该解释器必须**可编辑安装**了本仓库"
        )

    for env_file in (params.shared_env, params.profile_env):
        if not os.path.isfile(env_file):
            # unit 里是无 `-` 前缀的 EnvironmentFile ⇒ 文件缺失 unit 根本起不来。
            # 宁可现在明确失败，也不留一个「装了但起不来」的单元。
            problems.append(
                f"环境文件缺失: {env_file}（先跑 config / profile 阶段生成键名骨架）"
            )

    if not os.path.isfile(os.path.join(params.shepherd_home, "profiles", params.profile,
                                       "profile.yaml")):
        problems.append(
            f"Profile 不存在: {params.profile}"
            f"（缺 {os.path.join(params.shepherd_home, 'profiles', params.profile, 'profile.yaml')}）"
        )

    # 改名安全：同一身份的另一种命名单元若已 enabled ⇒ 配置类错误（**立刻停下**，
    # 防同一飞书 App 双连）。存在但未 enabled ⇒ 警告后继续。
    conflict = _rename_conflict(params)
    if conflict:
        problems.append(conflict)
    else:
        warning = _rename_warning(params)
        if warning:
            print(f"[service] ⚠️  {warning}", file=sys.stderr)

    if problems:
        raise UnitConfigError(
            "配置类错误（不重试，请先修配置）:\n  - " + "\n  - ".join(problems)
        )


def _interpreter_has_shepherd(interpreter: str) -> bool:
    try:
        proc = subprocess.run(
            [interpreter, "-c", "import shepherd"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


# ── 安装 · Install ─────────────────────────────────────────────────────


def install_unit(params: UnitParams) -> dict:
    """渲染并安装服务定义 · Render and install the unit（幂等）。

    幂等语义：已存在的定义
      - 与期望**逐字相同** ⇒ 不动（``unchanged``）
      - 与期望不同 ⇒ **不覆盖**（``kept-existing``）—— 用户改过的东西不能被重跑
        悄悄抹掉；要改走显式 ``--force``。这条与「不碰用户已改的 unit」同源。

    写入前先自检**改名冲突**（同一身份的另一种命名已 enabled）—— 正常路径由
    :func:`validate_for_install` 更早拦下，这里是**防御性冗余**：任何直接调用本函数
    的写入路径也不允许在双连风险下落地。
    """
    conflict = _rename_conflict(params)
    if conflict:
        raise UnitConfigError(
            "配置类错误（不重试，请先处理改名冲突）:\n  - " + conflict
        )
    text = render(params)
    path = params.unit_path
    if params.dry_run:
        return {
            "unit_path": path,
            "action": "dry-run",
            "would_write": True,
            "text": text,
        }

    existing = None
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            existing = fh.read()

    if existing is None:
        action = "installed"
    elif existing == text:
        action = "unchanged"
    elif params.force:
        action = "overwritten"
    else:
        action = "kept-existing"

    if action in ("installed", "overwritten"):
        os.makedirs(params.unit_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, 0o644)

    reloaded = False
    if action in ("installed", "overwritten"):
        reloaded = daemon_reload()

    if params.enable and action in ("installed", "overwritten", "unchanged"):
        enable_unit(params.unit_name)

    return {
        "unit_path": path,
        "action": action,
        "unit_dirty": action in ("installed", "overwritten"),
        "daemon_reloaded": reloaded,
        "enabled": bool(params.enable),
    }


def systemctl_user_available() -> bool:
    """本机是否有可用的用户级 systemd（无则安装照常，只跳过服务接线）。"""
    return shutil.which("systemctl") is not None


def daemon_reload() -> bool:
    """``systemctl --user daemon-reload`` —— **尽力而为**。

    无用户级 systemd（容器 / CI）时不算失败：installation 的其余部分照常完成，
    只提示一声。真正需要失败的只有显式 ``--enable``（那一步单独判定）。
    """
    if not systemctl_user_available():
        print("[service] 提示: 本机无 systemctl ⇒ 跳过 daemon-reload（服务定义已落盘）",
              file=sys.stderr)
        return False
    proc = subprocess.run(
        ["systemctl", "--user", "daemon-reload"], check=False,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    if proc.returncode != 0:
        print(f"[service] 提示: daemon-reload 失败（继续）: {proc.stderr.strip()}",
              file=sys.stderr)
        return False
    return True


def enable_unit(unit_name: str) -> None:
    """``systemctl --user enable --now <unit>`` —— 显式启用，**失败即失败**。

    只对「装完就想让它常驻」的一键安装路径调用；测试与 ``--no-enable`` 不走这里。
    """
    if not systemctl_user_available():
        raise RuntimeError(
            f"要求 --enable 但本机无 systemctl ⇒ 无法启用 {unit_name}（服务定义已落盘）"
        )
    proc = subprocess.run(
        ["systemctl", "--user", "enable", "--now", unit_name], check=False,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"启用 {unit_name} 失败: {proc.stdout.strip()}")


# ── 完成标记 · Completion marker ────────────────────────────────────────


def write_completion_marker(params: UnitParams, commit: str, branch: str) -> dict:
    """落完成标记 ``$SHEPHERD_HOME/.shepherd-bootstrap-complete``（幂等）。

    幂等语义（判据「重跑完成标记内容不变」）：``schemaVersion`` / ``pinnedCommit`` /
    ``pinnedBranch`` 三者与已有标记**相同** ⇒ 一个字都不动（``completedAt`` 也不改，
    否则重跑一次就 diff 一次，幂等无从判读）。三者有变（如 ``git pull`` 后升级）⇒
    重写并刷新 ``completedAt``。
    """
    path = params.completion_marker
    core = {
        "schemaVersion": COMPLETION_SCHEMA_VERSION,
        "pinnedCommit": commit,
        "pinnedBranch": branch,
    }
    existing = None
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                existing = json.load(fh)
        except (OSError, ValueError):
            existing = None
    if isinstance(existing, dict) and all(existing.get(k) == v for k, v in core.items()):
        return {"marker_path": path, "action": "unchanged", "marker": existing}

    payload = dict(core)
    payload["completedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if params.dry_run:
        return {"marker_path": path, "action": "dry-run", "marker": payload}

    os.makedirs(params.shepherd_home, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
    os.chmod(path, 0o644)
    return {
        "marker_path": path,
        "action": "updated" if existing else "created",
        "marker": payload,
    }


# ── 单一完成路径 · Single completion path ───────────────────────────────


def finalize(params: UnitParams, commit: str | None = None,
             branch: str | None = None) -> dict:
    """收尾：**渲染并安装 unit + 落完成标记**（一键安装与 ``update`` 的共用入口）。

    这是「单一完成路径」的落点 —— 安装与升级走同一段收尾，落同一个末态。
    """
    validate_for_install(params)
    unit = install_unit(params)
    if commit is None:
        commit = git_field(params.repo, "rev-parse", "HEAD")
    if branch is None:
        branch = git_field(params.repo, "rev-parse", "--abbrev-ref", "HEAD")
    marker = write_completion_marker(params, commit=commit, branch=branch)
    return {"unit": unit, "marker": marker}


def git_field(repo: str, *args: str) -> str:
    """读一个 git 字段（失败返回空串 —— 标记相应字段为空，不编造）。"""
    try:
        proc = subprocess.run(
            ["git", "-C", repo, *args], check=False,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    value = proc.stdout.strip()
    return value if proc.returncode == 0 else ""


# ── 命令行 · CLI ───────────────────────────────────────────────────────


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--profile", required=True, help="Profile ID（实例身份）")
    parser.add_argument("--repo", default=None, help="仓库路径（默认：框架根目录）")
    parser.add_argument("--venv", default=None, help="解释器 venv 路径（默认：<repo>/.venv）")
    parser.add_argument("--home", default=None, help="钉入 unit 的 HOME（默认：$HOME）")
    parser.add_argument("--shepherd-home", default=None,
                        help="运行时数据目录（默认：$SHEPHERD_HOME 或 <home>/.shepherd）")
    parser.add_argument("--unit-dir", default=None,
                        help="unit 落盘目录（默认：<home>/.config/systemd/user）")
    parser.add_argument("--notify-python", default=None,
                        help="ExecStartPost 的解释器（默认：venv 解释器）")
    parser.add_argument("--web-ui-dir", default=None,
                        help="壳目录（写进 Environment=WEB_UI_DIR；默认：$SHEPHERD_HOME/extensions/web"
                             " 若存在，否则不写）")
    parser.add_argument("--vertical", default=None,
                        help="垂类目录（写进 Environment=SHEPHERD_VERTICAL；默认："
                             "$SHEPHERD_HOME/extensions/game 若存在，否则不写）")
    parser.add_argument("--dry-run", action="store_true", help="只说明会做什么，不落盘")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shepherd.deploy.service_unit",
        description="网关服务定义生成器 —— 渲染 / 安装 / 收尾（落完成标记）",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_render = sub.add_parser("render", help="只打印 unit 文本，不落盘（供测试与比对）")
    _add_common_args(p_render)

    p_resolve = sub.add_parser(
        "resolve", help="只打印按角色派生的 unit 路径（单一真源，供安装器取用）"
    )
    _add_common_args(p_resolve)

    p_install = sub.add_parser("install", help="渲染并安装 unit（幂等；不覆盖已改定义）")
    _add_common_args(p_install)
    p_install.add_argument("--enable", action="store_true",
                           help="安装后 systemctl --user enable --now")
    p_install.add_argument("--force", action="store_true",
                           help="已存在的定义与期望不同时**覆盖**（默认保留用户改动）")

    p_final = sub.add_parser("finalize", help="收尾：安装 unit + 落完成标记（单一完成路径）")
    _add_common_args(p_final)
    p_final.add_argument("--enable", action="store_true")
    p_final.add_argument("--force", action="store_true")
    p_final.add_argument("--commit", default=None, help="钉入标记的提交（默认读 git HEAD）")
    p_final.add_argument("--branch", default=None, help="钉入标记的分支（默认读 git 当前分支）")

    # 只落标记（不装 unit）—— 给「只装框架不建身份」的路径复用同一份标记写法，
    # 免得 bash 那侧再抄一遍 JSON（两份真相必然漂移）。
    p_mark = sub.add_parser("mark", help="只落完成标记（不渲染/安装 unit）")
    p_mark.add_argument("--profile", default="", help="Profile ID（仅用于路径解析）")
    p_mark.add_argument("--repo", default=None)
    p_mark.add_argument("--venv", default=None)
    p_mark.add_argument("--home", default=None)
    p_mark.add_argument("--shepherd-home", default=None)
    p_mark.add_argument("--unit-dir", default=None)
    p_mark.add_argument("--notify-python", default=None)
    p_mark.add_argument("--commit", default=None)
    p_mark.add_argument("--branch", default=None)
    p_mark.add_argument("--dry-run", action="store_true")
    return parser


def _effective_ext_env(explicit: str | None, env_key: str, shepherd_home: str,
                       name: str) -> str | None:
    """扩展环境变量的**生效值** · Effective value for an extension env var.

    优先级（**显式永远优先**，不覆盖用户配置）：命令行参数 → 进程环境变量 →
    实例里已装的扩展（``$SHEPHERD_HOME/extensions/<name>`` 存在才算）。

    ``None`` ⇒ unit 里那一行**不出现**（不写空值：空值会让内核以为「配了但配错了」）。
    """
    value = (explicit or os.environ.get(env_key) or "").strip()
    if value:
        return os.path.abspath(os.path.expanduser(value))
    candidate = os.path.join(extensions_dir(shepherd_home), name)
    return candidate if os.path.isdir(candidate) else None


#: 实例扩展名 → (它给内核的环境变量, :class:`UnitParams` 上的字段)。
#: 顺序 = unit 里的书写顺序（WEB_UI_DIR 在 SHEPHERD_VERTICAL 之前）。
_EXT_ENV_BINDINGS = (
    (WEB_EXTENSION, "WEB_UI_DIR", "web_ui_dir"),
    (VERTICAL_EXTENSION, "SHEPHERD_VERTICAL", "vertical"),
)


def describe_extension_env(params: UnitParams) -> list[tuple[str, str, str]]:
    """这一份 unit 会写入的扩展环境变量 ⇒ ``[(变量名, 值, 来源)]``。

    安装器把结果打印出来，让人能直接核对「实际写进去的路径」，不必去读 unit 文件。
    来源只有两种说法（**如实**）：来自实例里的扩展 / 显式设置。
    """
    out: list[tuple[str, str, str]] = []
    for name, key, attr in _EXT_ENV_BINDINGS:
        value = getattr(params, attr)
        if not value:
            continue
        auto = os.path.join(extensions_dir(params.shepherd_home), name)
        origin = f"来自实例扩展 extensions/{name}" if value == auto else "显式设置"
        out.append((key, value, origin))
    return out


def params_from_args(args: argparse.Namespace) -> UnitParams:
    """把命令行参数补齐成**全显式**的 :class:`UnitParams`。"""
    home = os.path.expanduser(args.home or os.environ.get("HOME") or "~")
    repo = os.path.abspath(os.path.expanduser(args.repo or get_framework_root()))
    venv = os.path.abspath(os.path.expanduser(args.venv or os.path.join(repo, ".venv")))
    if args.shepherd_home:
        shepherd_home = os.path.abspath(os.path.expanduser(args.shepherd_home))
    else:
        shepherd_home = os.path.abspath(os.path.expanduser(get_shepherd_home()))
    unit_dir = os.path.abspath(
        os.path.expanduser(args.unit_dir or os.path.join(home, ".config", "systemd", "user"))
    )
    # 单元名**由角色派生**（单一真源）：读 profile.yaml 顶层 role，不另设参数。
    unit_name, note = resolve_unit_name(args.profile, shepherd_home)
    if note:
        print(f"[service] {note}", file=sys.stderr)
    return UnitParams(
        profile=args.profile,
        repo=repo,
        venv=venv,
        home=home,
        shepherd_home=shepherd_home,
        unit_dir=unit_dir,
        unit_name=unit_name,
        notify_python=os.path.abspath(
            os.path.expanduser(args.notify_python or os.path.join(venv, "bin", "python"))
        ),
        enable=bool(getattr(args, "enable", False)),
        force=bool(getattr(args, "force", False)),
        dry_run=bool(args.dry_run),
        web_ui_dir=_effective_ext_env(
            getattr(args, "web_ui_dir", None), "WEB_UI_DIR", shepherd_home, WEB_EXTENSION
        ),
        vertical=_effective_ext_env(
            getattr(args, "vertical", None), "SHEPHERD_VERTICAL", shepherd_home,
            VERTICAL_EXTENSION,
        ),
    )


def _print_extension_env(params: UnitParams) -> None:
    """把**实际写进 unit** 的扩展路径打印出来（便于核对，不用去读 unit 文件）。

    没有扩展就没有这一行 —— 不给「空值」留错觉。
    """
    for key, value, origin in describe_extension_env(params):
        print(f"[service] {key}={value}（{origin}）")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    params = params_from_args(args)

    try:
        if args.action == "render":
            sys.stdout.write(render(params))
            return EXIT_OK

        if args.action == "resolve":
            print(params.unit_path)
            return EXIT_OK

        if args.action == "install":
            validate_for_install(params)
            result = install_unit(params)
            print(f"[service] {result['action']}: {result['unit_path']}")
            _print_extension_env(params)
            return EXIT_OK

        if args.action == "mark":
            commit = args.commit or git_field(params.repo, "rev-parse", "HEAD")
            branch = args.branch or git_field(params.repo, "rev-parse", "--abbrev-ref", "HEAD")
            result = write_completion_marker(params, commit=commit, branch=branch)
            print(f"[complete] {result['action']}: {result['marker_path']}")
            return EXIT_OK

        # finalize
        result = finalize(params, commit=args.commit or None,
                          branch=args.branch or None)
        print(f"[service] {result['unit']['action']}: {result['unit']['unit_path']}")
        _print_extension_env(params)
        print(f"[complete] {result['marker']['action']}: {result['marker']['marker_path']}")
        return EXIT_OK
    except UnitConfigError as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except RuntimeError as exc:
        print(f"⛔ 系统操作失败: {exc}", file=sys.stderr)
        return EXIT_SYSTEM


if __name__ == "__main__":
    sys.exit(main())
