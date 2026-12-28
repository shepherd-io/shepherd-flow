"""服务定义生成器 · Service-unit generator（网关用户级 + 只读接口系统级）。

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
    生成器**统一走仓库 venv**（``--notify-python`` 可覆盖），理由是：venv 由安装器的
    ``python-deps`` 阶段保证装全本仓库依赖（含 requests / yaml），而系统 python 是否带
    这些包**因发行版与机器而异**（干净机器上常缺）⇒ 统一走 venv 才不会换一台机器就
    静默播报失败。

    🔴 **为什么这条选择必须能核验**（2026-12-03 事故）：``ExecStartPost`` 失败 =
    **整个单元 failed** —— ``Type=simple`` 下控制进程非零退出会把主进程一起带走，
    这不是「播报失败」而是「网关起不来」。当时线上单元的 ``ExecStartPost`` 写的是
    ``/usr/bin/python3``（**旧产物**：生成器早就是 venv，但那几份 unit 从没重新生成），
    而 helper 的 import 链恰好在那天被改成需要 venv 依赖 ⇒ 单元 failed、服务掉线
    约 70 秒。「生成器对、产物错」只有**漂移检查**能发现，所以：本模块提供
    ``check-notify``（:func:`check_notify_interpreter`）——按 systemd 语义合并
    **主文件 + ``<unit>.d/*.conf``** 后，断言每个 ``ExecStartPost`` 的解释器就是该
    profile 的 venv 解释器；``doctor`` 的 ``D5b 播报解释器`` 直接委托它（不在 bash 里
    重抄一份判据）。


退出码 · Exit codes
    0 = 成功；2 = 配置/用法错误（**立刻停下说清，不进退避重试**）；
    3 = 系统操作失败（``systemctl`` 执行失败等，可重试的运维层）。

用法 · Usage
    python -m shepherd.deploy.service_unit render   --profile <id> --repo <path> --venv <path>
    python -m shepherd.deploy.service_unit resolve  --profile <id> [--unit-dir DIR]
    python -m shepherd.deploy.service_unit audit    [--unit-dir DIR]
    python -m shepherd.deploy.service_unit check-notify --profile <id> [--unit-dir DIR]
    python -m shepherd.deploy.service_unit install  --profile <id> --repo <path> --venv <path> \\
        [--unit-dir DIR] [--enable] [--force] [--dry-run]
    python -m shepherd.deploy.service_unit finalize --profile <id> --repo <path> --venv <path> \\
        [--unit-dir DIR] [--enable] [--force] [--commit SHA] [--branch BR] [--dry-run]

单元名**由角色派生**（单一真源，不另设参数）：读该 profile 的
``$SHEPHERD_HOME/profiles/<id>/profile.yaml`` 顶层 ``role`` ——
``platform-admin`` ⇒ ``shepherd-listener.service``；其余（含未声明 / 读不到）
⇒ ``shepherd-<profile>.service``。``resolve`` 只打印派生出的单元路径，供安装器
取用（bash 不自己拼名字，否则就是第二份真相）。

派生出来的不是**一个**名字，而是一张**候选表**（:func:`resolve_unit_candidates`）
    ``shepherd-listener.service`` / ``shepherd-<profile>-gateway.service`` /
    ``shepherd-<profile>.service`` —— 生成器**只产出**候选表的第一个（安装面的规范名），
    而「这个身份在线上叫什么」必须**探测**（``systemctl --user list-unit-files``），
    **不是**拿规范名去猜（2026-12-03 事故：线上六个网关单元全是历史命名
    ``shepherd-<profile>-gateway.service``，而 ``restart`` 只认规范名 ⇒ 除管理员外
    一律误报「单元不存在」）。``audit``（:func:`audit_installed_units`）把
    「生成器应产出的名字 + 解释器」与「线上实际 unit 名 + ExecStartPost 解释器」
    逐 profile 比一遍，供 doctor 的 ``D5c`` 使用 —— 「生成器对、线上产物错」只能靠
    读产物发现。

Design: docs/design/configuration.md

只读接口（API）的系统级单元**也**由本模块渲染（``api-render`` / ``api-install`` /
``api-check``）—— 理由见下面「只读接口（API）系统级单元」一节的注释：手写单元必然
写死一个安装落点，换台机器就起不来，而「路径写死」这件事只能在生成器里被参数化。
"""

from __future__ import annotations

import argparse
import grp
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

from ..paths import get_framework_root, get_shepherd_home
from ..profile_files import declared_name
from ..security.roles import (
    ROLE_PLATFORM_ADMIN,
    read_declared_role_at,
)
from .extensions import VERTICAL_EXTENSION, WEB_EXTENSION, extensions_dir

#: unit 名模板 —— 「谁的服务」自解释（`shepherd-<profile>.service`）
UNIT_NAME_TEMPLATE = "shepherd-{profile}.service"

#: 历史 / 线上形态 —— 2026-12 在跑的几个网关单元全是这个后缀（`shepherd-<p>-gateway`）。
#: 生成器**不产出**它，但派生时必须认得它：否则「线上叫什么」只能靠猜（本卡的事故）。
GATEWAY_UNIT_NAME_TEMPLATE = "shepherd-{profile}-gateway.service"

#: 管理员的单元名 —— 与既有实例形态一致，一眼可辨（跟普通实例**长得不一样**）
ADMIN_UNIT_NAME = "shepherd-listener.service"

#: 单元名与角色的一致性（doctor ``D2`` 的状态字；改名 = 契约变更，改前先改 doctor）
NAME_OK = "ok"                # 就是生成器产物（候选表第一个）
NAME_LEGACY = "legacy"        # 历史 `-gateway` 后缀：认得，但不是生成器产物（D5c 报）
NAME_MISMATCH = "mismatch"    # 与角色冲突（管理员跑到普通名下 / 反之）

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


def resolve_unit_candidates(profile: str, shepherd_home: str) -> tuple[list[str], str | None]:
    """按角色派生单元名**候选表** · Derive the ordered candidate unit names.

    为什么是**表**而不是一个名字
        「生成器应产出什么名字」与「这个身份在线上实际叫什么」是两件事。线上六个
        网关单元全是历史命名 ``shepherd-<p>-gateway.service``（2026-12 事故），而
        按角色派生只有 ``shepherd-<p>.service`` / ``shepherd-listener.service`` 两种
        ⇒ 除管理员外 ``restart`` 一律误报「单元不存在」。表里多列一个**已存在形态**，
        调用方就能去**探测**（``list-unit-files``），而不是拿规范名去猜。

    顺序 = 偏好（探测命中即用）：生成器的规范名在前，历史 ``-gateway`` 形态其次。
    ``platform-admin`` 有两种情形 —— 实例级 ``shepherd-listener.service`` 假设
    **只有一个**平台管理员：

      - 单 admin ⇒ ``shepherd-listener.service``、``shepherd-<p>-gateway.service``、
        ``shepherd-<p>.service``（既有 canonical 行为，部署不变形）
      - 多 admin ⇒ ``shepherd-<p>.service``、``shepherd-<p>-gateway.service``、
        ``shepherd-listener.service``（每个 admin 逐 profile 命名；实例级常量降为
        **历史兼容候选**排在最后，已在 listener 上运行的那位靠探测仍能解析到自己，
        见 issue #104）
      - 其余 / 未声明 / 读不到 ⇒ ``shepherd-<p>.service``、``shepherd-<p>-gateway.service``

    返回 ``(候选表, note)``：读不到 profile / role 时 ``note`` 是一行**提示**
    （调用方打印）——「不静默猜」：名字可以按普通命名走，但绝不假装读到了角色。
    """
    standard = UNIT_NAME_TEMPLATE.format(profile=profile)
    gateway = GATEWAY_UNIT_NAME_TEMPLATE.format(profile=profile)
    config_path = os.path.join(shepherd_home, "profiles", profile, "profile.yaml")
    if not os.path.isfile(config_path):
        return [standard, gateway], (
            f"提示: profile 不存在（{config_path}）⇒ 按普通命名 {standard}"
        )
    role = read_declared_role_at(config_path)  # 绝不抛：读不到 ⇒ None
    if role is None:
        # 文件在、但没有合法 role ⇒ 这是**正常**的 standard 形态，不必提示。
        return [standard, gateway], None
    if role == ROLE_PLATFORM_ADMIN:
        if len(_declared_platform_admins(shepherd_home)) <= 1:
            return [ADMIN_UNIT_NAME, gateway, standard], None
        return [standard, gateway, ADMIN_UNIT_NAME], None
    return [standard, gateway], None


def _declared_platform_admins(shepherd_home: str) -> list[str]:
    """显式声明 ``role: platform-admin`` 的 profile（按名排序，未缓存）。

    多管理员判定需要知道「这个实例有几个平台管理员」：一个时实例级规范名
    ``shepherd-listener.service`` 仍归它；多个时那个常量无法同时是所有人的规范名，
    :func:`resolve_unit_candidates` 退回逐 profile 命名（见 issue #104）。
    """
    root = os.path.join(shepherd_home, "profiles")
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return []
    admins: list[str] = []
    for name in entries:
        config_path = os.path.join(root, name, "profile.yaml")
        if not os.path.isfile(config_path):
            continue
        if read_declared_role_at(config_path) == ROLE_PLATFORM_ADMIN:
            admins.append(name)
    return admins


def resolve_unit_name(profile: str, shepherd_home: str) -> tuple[str, str | None]:
    """**安装面的规范名** —— 候选表的第一个（生成器只产这一个）。

    只给「要渲染 / 要安装 / 要打印哪个名字」的调用方用；判断「线上是哪个单元」
    **必须**走 :func:`resolve_unit_candidates` + 探测，不要拿这个返回值去猜线上形态。
    """
    candidates, note = resolve_unit_candidates(profile, shepherd_home)
    return candidates[0], note


def read_profile_display_name(profile: str, shepherd_home: str) -> str | None:
    """该 profile 的**显示名**（profile.yaml 顶层 ``profile.name``）· Display name.

    给 ``Description=`` 用：``systemctl status`` 里「演示」比 ``demo`` 可读。
    读不到 / 没名字 ⇒ ``None``（调用方回落 profile id）—— 生成器不凭空造名字，
    也不把缺失写成 ``None`` 字面量。

    一条实现：委托 :func:`shepherd.profile_files.declared_name`（显式 ``base_dir`` ⇒
    不用 ``$SHEPHERD_HOME`` 环境版：``--shepherd-home`` 被重定向时读的仍是那个实例）。
    """
    return declared_name(profile, base_dir=shepherd_home) or None


def check_unit_name(profile: str, shepherd_home: str, actual: str) -> tuple[str, str]:
    """线上单元名与**角色派生**是否说得通 · Judge a unit name against the role.

    状态（:data:`NAME_OK` / :data:`NAME_LEGACY` / :data:`NAME_MISMATCH`）与一句人话。
    这是 doctor ``D2 单元名与角色`` 的判据（委托本函数，bash 不重抄）：

      - ``ok`` —— 就是生成器产物（候选表第一个）
      - ``legacy`` —— 历史 ``-gateway`` 后缀：**认得**（``restart`` 按候选表探测，
        正是靠它才不再误报「单元不存在」），但它不是生成器会写出的名字 ⇒ 风格漂移，
        由 ``D5c`` 报；D2 只判「角色说得通」。
      - ``mismatch`` —— 与角色冲突：管理员跑在 ``shepherd-<p>.service`` 下，或普通
        身份跑在 ``shepherd-listener.service`` 下。角色派生被忽略了，这不是命名风格。
    """
    candidates, _note = resolve_unit_candidates(profile, shepherd_home)
    expected = candidates[0]
    if actual == expected:
        return NAME_OK, f"{actual} 与角色派生的名字一致"
    legacy = GATEWAY_UNIT_NAME_TEMPLATE.format(profile=profile)
    if actual == legacy:
        return NAME_LEGACY, (
            f"{actual} 是该身份认得的历史形态（restart / 探测都认它）；"
            f"生成器产物是 {expected} —— 收敛见 D5c"
        )
    if actual == ADMIN_UNIT_NAME and ADMIN_UNIT_NAME in candidates:
        # 多个平台管理员共存时，实例级 ADMIN_UNIT_NAME 不再是规范名，但对仍在
        # 它上面运行的那位管理员仍是**认得的既有形态**（不是角色错位）。
        return NAME_LEGACY, (
            f"{actual} 是该身份认得的 platform-admin 历史形态（restart / 探测都认它）；"
            f"多管理员共存时规范名是 {expected} —— 不改名也能继续工作"
        )
    return NAME_MISMATCH, (
        f"单元名 {actual} 与角色派生的 {expected} 不一致"
        f"（候选表：{' / '.join(candidates)}）"
    )


def _other_unit_names(params: "UnitParams") -> list[str]:
    """同一身份在候选表里的**其余命名**（本次不产出的那些）。

    只认候选表 —— 不在表里的名字是自定义名（测试或将来形态）⇒ 返回空表
    （不做启发式猜测）。
    """
    candidates, _note = resolve_unit_candidates(params.profile, params.shepherd_home)
    others = [name for name in candidates if name != params.unit_name]
    # ``ADMIN_UNIT_NAME`` 是实例级历史形态：若磁盘上的那份单元声明的身份是**别的**
    # profile，它就不是「同一身份的另一种命名」—— 多个管理员共存时把别人的
    # listener 当成本身份的改名冲突会挡住新管理员安装自己的单元（issue #104）。
    if ADMIN_UNIT_NAME in others:
        owner = declared_profile_in(os.path.join(params.unit_dir, ADMIN_UNIT_NAME))
        if owner and owner != params.profile:
            others = [name for name in others if name != ADMIN_UNIT_NAME]
    return others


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
    """改名冲突（候选表里的**另一种命名**已 enabled）⇒ 报错文案；无冲突 ⇒ ``None``。

    同一身份若另一种命名的单元已 enabled，两个单元会同时连同一个飞书 App
    （双连：同一条消息被回两次 / 抢同一个长连接）。这里**绝不**自动停用/删除/覆盖
    别人的单元，只把话说清楚让人来处置。
    """
    enabled = [
        name for name in _other_unit_names(params)
        if os.path.lexists(os.path.join(params.unit_dir, name))
        and _unit_is_enabled_in(params.unit_dir, name)
    ]
    if not enabled:
        return None
    return (
        f"同一身份（{params.profile}）的另一种命名单元已 enabled: {' / '.join(enabled)}"
        f"（本次期望: {params.unit_name}）—— 两个单元会同时连同一个飞书 App（双连）。"
        f"请先 `systemctl --user disable --now <旧单元>`，再重跑；"
        f"本安装器**绝不**自动停用 / 删除 / 覆盖别人的单元"
    )


def _rename_warning(params: "UnitParams") -> str | None:
    """改名提示（候选表里的另一种命名存在但**未** enabled）⇒ 警告文案；否则 ``None``。"""
    stale: list[str] = []
    for name in _other_unit_names(params):
        if not os.path.lexists(os.path.join(params.unit_dir, name)):
            continue
        if _unit_is_enabled_in(params.unit_dir, name):
            continue  # 已 enabled 走 _rename_conflict，不是警告
        stale.append(name)
    if not stale:
        return None
    return (
        f"同一身份的另一种命名单元已存在但**未** enabled: {' / '.join(stale)}"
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
    #: 显示名（profile.yaml 顶层 ``profile.name``，写进 ``Description=``）；
    #: ``None`` ⇒ 回落 :attr:`profile`（无名不是「名字是 None」）
    display_name: str | None = None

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
Description=Shepherd Gateway ({params.display_name or params.profile} · Feishu WebSocket)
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


# ══ 漂移检查 · Drift check（ExecStartPost 的解释器）════════════════════════════
#
# 为什么单独一件事：生成器与已装产物是**两个时间点**的东西。生成器改对 ≠ 线上单元
# 改对 —— 2026-12-03 的事故就是「生成器早就是 venv，六份线上 unit 仍写系统 python3」。
# 所以判据只能读**已装产物**，且必须按 systemd 的合并语义读：只看主文件的话，一份
# drop-in 就能把结论带回假绿（反之亦然）。

#: 关注的键（渲染 / 解析 / 检查三处共用，不写字面量三次）
EXEC_START_POST_KEY = "ExecStartPost"

#: ``check-notify`` 的状态字（bash 侧按它分档；改名 = 契约变更，改前先改 doctor）
NOTIFY_OK = "ok"            # 每个 ExecStartPost 的解释器都是该 profile 的 venv 解释器
NOTIFY_NONE = "none"        # 单元里没有 ExecStartPost（自定义形态）⇒ 不判
NOTIFY_DRIFT = "drift"      # 有解释器不是 venv 解释器（helper 缺依赖 ⇒ 整单元 failed）
NOTIFY_MISSING = "missing"  # 单元不存在 ⇒ 无从判（不是「一致」）


def unit_dropin_paths(unit_path: str) -> list[str]:
    """该单元的 drop-in 文件 · Drop-in files for a unit（``<unit>.d/*.conf``，按名排序）。

    systemd 的生效值是「主文件 + drop-in」按**文件名排序**依次应用（``systemd.unit(5)``
    的 drop-in 语义）；这里的顺序必须与它一致，否则「后写的覆盖先写的」会判反。
    只认 ``*.conf``（systemd 忽略其它后缀）且只认**文件**（目录不是单元片段）。
    """
    dropin_dir = unit_path + ".d"
    try:
        names = sorted(os.listdir(dropin_dir))
    except OSError:
        return []
    return [
        os.path.join(dropin_dir, name)
        for name in names
        if name.endswith(".conf") and os.path.isfile(os.path.join(dropin_dir, name))
    ]


def effective_exec_start_post(unit_path: str) -> list[str]:
    """已装单元**生效**的 ``ExecStartPost`` 命令行列表（systemd 的合并语义）。

    实现的是本生成器会用到的那个子集，逐条对齐 ``systemd.service(5)``：

      - 主文件在前，drop-in 按文件名在后；
      - 空赋值（``ExecStartPost=``）**清空**此前所有行 —— 这正是「先清空再重设」
        的 drop-in 写法，读成两条就会把旧的系统解释器也算进来（假 FAIL）；
      - 非空赋值**追加**一条（systemd 允许多个 ExecStartPost，逐个执行）。

    行内 ``\\`` 续行不处理：生成器不产出续行，而「猜一个没见过的形态」比「读不懂
    就不下结论」危险。
    """
    commands: list[str] = []
    for path in [unit_path, *unit_dropin_paths(unit_path)]:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        for raw in text.splitlines():
            line = raw.strip()
            if not line.startswith(EXEC_START_POST_KEY + "="):
                continue
            value = line.split("=", 1)[1].strip()
            if value:
                commands.append(value)
            else:
                commands.clear()
    return commands


def notify_interpreter(command: str) -> str:
    """一条 ``ExecStartPost`` 命令的**解释器**（首个 token）；空命令 ⇒ 空串。"""
    parts = command.split()
    return parts[0] if parts else ""


def _same_venv_interpreter(actual: str, expected: str, venv: str) -> bool:
    """两个解释器路径是不是**同一个 venv** 的 python。

    刻意**不解析符号链接**：venv 的 ``bin/python`` 本身就是指向基础解释器的软链，
    realpath 比较会把「系统 ``python3``」和「由它建出来的 venv python」判成同一个
    文件 —— 恰好抹掉要抓的那次漂移。所以比**字面路径**：完全相等，或两者都在
    ``<venv>/bin/`` 下且都是 python 可执行文件（``python`` / ``python3`` /
    ``python3.14`` 视为等价 —— 它们指向同一套 site-packages）。
    """
    if not actual or not expected:
        return False
    a = os.path.abspath(os.path.expanduser(actual))
    e = os.path.abspath(os.path.expanduser(expected))
    if a == e:
        return True
    venv_bin = os.path.join(os.path.abspath(os.path.expanduser(venv)), "bin") + os.sep
    if not (a.startswith(venv_bin) and e.startswith(venv_bin)):
        return False
    return all(os.path.basename(p).startswith("python") for p in (a, e))


def check_notify_interpreter(
    params: "UnitParams", *, unit_path: str | None = None
) -> tuple[str, str]:
    """断言已装单元的 ``ExecStartPost`` 解释器 = 该 profile 的 venv 解释器。

    返回 ``(状态, 人话)``：状态取 :data:`NOTIFY_OK` / :data:`NOTIFY_NONE` /
    :data:`NOTIFY_DRIFT` / :data:`NOTIFY_MISSING`（见各自注释）。**只读**：不落盘、
    不改 unit、不调 systemctl —— doctor 与测试都按这个契约用它。

    ``unit_path`` 缺省用派生路径；调用方**找到了实际单元**时（doctor 按单元里声明的
    ``SHEPHERD_PROFILE`` 认身份，历史命名可能不叫派生名）就把它传进来 —— 判据必须
    落在**那个真在跑的单元**上，而不是「名字算出来的那个」。
    """
    target = unit_path or params.unit_path
    if not os.path.isfile(target):
        return NOTIFY_MISSING, f"单元不存在: {target}"
    commands = effective_exec_start_post(target)
    if not commands:
        return NOTIFY_NONE, "单元没有 ExecStartPost（自定义形态）⇒ 无从判"
    expected = os.path.abspath(os.path.expanduser(params.notify_python))
    drifted = [
        notify_interpreter(cmd) or "(空)"
        for cmd in commands
        if not _same_venv_interpreter(notify_interpreter(cmd), expected, params.venv)
    ]
    if drifted:
        return NOTIFY_DRIFT, (
            f"ExecStartPost 解释器 {' / '.join(drifted)} ≠ 该 profile 的 venv 解释器 "
            f"{expected}（helper 起不来 ⇒ 整个单元 failed、主进程被杀）"
        )
    dropins = len(unit_dropin_paths(target))
    origin = "（含 drop-in 覆盖）" if dropins else ""
    return NOTIFY_OK, f"{len(commands)} 条 ExecStartPost 全部指向 venv 解释器 {expected}{origin}"


# ══ 产物漂移比较 · Drift comparison（生成器期望 vs 线上实际）══════════════
#
# 2026-12 同一张卡暴露第二例「生成器对、线上产物错」：六个网关单元全叫历史命名
# ``shepherd-<p>-gateway.service``，而生成器按角色产出 ``shepherd-<p>.service``；
# 验收只在一个 profile 上跑过，命名分叉从未被看见。D5b 只看解释器，这里补上
# **名字**这一维，并且**逐 profile** 看 —— 单 profile 验收覆盖不到命名分叉。
#
# 判据两头都读产物：左边 = 生成器按 profile.yaml 派生（候选表第一个），右边 = unit 目录里
# 声明了 ``SHEPHERD_PROFILE=<p>`` 的那个文件（身份由声明认，不由文件名认 —— 文件名恰是
# 被检查的对象）。不一致 ⇒ drift，附一条 ``install --dry-run`` 预览命令（不改任何东西）。

#: ``audit`` 的状态字（bash 侧按它分档；改名 = 契约变更，改前先改 doctor）
AUDIT_OK = "ok"            # 名字与解释器都与生成器产物一致
AUDIT_DRIFT = "drift"      # 名字或解释器与生成器产物不一致
AUDIT_MISSING = "missing"  # 该 profile 没有任何声明自己的网关单元（**但有就绪标记**：曾启动过）
AUDIT_NOT_DEPLOYED = "not_deployed"  # 从未部署：无单元、也无就绪标记（模板 profile / 还没上线）

#: 单元文件里「这个单元是谁」的那一行（身份由声明认，不由文件名认）
_ENV_PROFILE_PREFIX = "Environment=SHEPHERD_PROFILE="


@dataclass(frozen=True)
class UnitAudit:
    """一个 profile 的产物比对结论 · One profile's drift verdict."""

    profile: str
    expected: str
    actual: str | None
    state: str
    detail: str


def declared_profile_in(unit_path: str) -> str | None:
    """单元文件里声明的 ``SHEPHERD_PROFILE``（无 ⇒ ``None``）。

    只读**主文件**（与 doctor 的 D1 同口径）：drop-in 也能改这个值，但「这个单元是
    谁」在本仓库的既有约定里写在主文件；读 drop-in 会让这套审计与 D1 判出两个身份。
    """
    try:
        with open(unit_path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(_ENV_PROFILE_PREFIX):
            value = line[len(_ENV_PROFILE_PREFIX):].strip()
            return value or None
    return None


def _main_exec_start_lines(unit_path: str) -> list[str]:
    """单元**主文件**里的 ``ExecStart`` 行（不含 drop-in）。

    身份分流只读主文件，与 :func:`declared_profile_in` 同口径 —— 分流口径与身份口径
    必须来自同一个文件，否则「同一个单元按身份算网关、按 ExecStart 算网页端」。
    """
    try:
        with open(unit_path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return []
    return [
        raw.strip()[len("ExecStart="):].strip()
        for raw in text.splitlines()
        if raw.strip().startswith("ExecStart=")
    ]


#: 单元种类（按 ``ExecStart`` 的内容分流，不按文件名判 —— 文件名恰恰是被检查的对象）
UNIT_KIND_GATEWAY = "gateway"  # 跑网关（指向 shepherd 的 gateway 入口 / 模块）
UNIT_KIND_WEB = "web"          # 网页端（plugins.platforms.web.runner，只装配 WebAdapter）
UNIT_KIND_OTHER = "other"      # 同实例的其它单元（定时脚本 / 自定义入口…）


def unit_kind(unit_path: str) -> str:
    """该单元是网关 / 网页端 / 其它（见 :data:`UNIT_KIND_*`）。

    为什么必须分流：同一个身份下合法地存在别的单元 —— 网页端不连飞书、定时摘要脚本
    （``reddit_daily.py``）更是与网关无关，它们声明同一个 ``SHEPHERD_PROFILE`` 只是
    「属于这个实例」。不摘出去就会把它们误报成「同一身份两个网关 = 双连风险」。
    """
    commands = _main_exec_start_lines(unit_path)
    for command in commands:
        if "plugins.platforms.web.runner" in command:
            return UNIT_KIND_WEB
    for command in commands:
        if "shepherd/gateway" in command or "shepherd.gateway" in command:
            return UNIT_KIND_GATEWAY
    return UNIT_KIND_OTHER


def units_by_declared_profile(unit_dir: str) -> dict[str, list[str]]:
    """``unit_dir`` 下 ``.service`` 按声明的 profile 分组 ⇒ ``{profile: [path, ...]}``。

    分组**不**过滤种类（网页端也在里面）：种类由 :func:`unit_kind` 判，调用方
    （:func:`audit_installed_units`）按网关 > 其它 的优先序挑「这个身份的那个单元」。
    """
    grouped: dict[str, list[str]] = {}
    try:
        names = sorted(os.listdir(unit_dir))
    except OSError:
        return grouped
    for name in names:
        if not name.endswith(".service"):
            continue
        path = os.path.join(unit_dir, name)
        if not os.path.isfile(path):
            continue
        profile = declared_profile_in(path)
        if profile is None:
            continue
        grouped.setdefault(profile, []).append(path)
    return grouped


def _profile_ids(shepherd_home: str) -> list[str]:
    """``$SHEPHERD_HOME/profiles/*/profile.yaml`` 的 profile id（按名排序）。"""
    root = os.path.join(shepherd_home, "profiles")
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return []
    return [
        name for name in entries
        if os.path.isfile(os.path.join(root, name, "profile.yaml"))
    ]


def audit_installed_units(params: "UnitParams") -> list[UnitAudit]:
    """逐 profile 比对「生成器产物」与「线上单元」（**只读**）。

    每个 profile 一条 :class:`UnitAudit`；既没有任何 profile 也没有任何 unit 时返回空表
    （调用方据此报「无可比对」而不是「一切正常」）。
    """
    grouped = units_by_declared_profile(params.unit_dir)
    profiles = sorted(set(_profile_ids(params.shepherd_home)) | set(grouped))
    out: list[UnitAudit] = []
    for profile in profiles:
        candidates, _note = resolve_unit_candidates(profile, params.shepherd_home)
        expected = candidates[0]
        declared = grouped.get(profile) or []
        # 挑「这个身份的那个单元」：网关优先；没有网关就退到「其它」（自定义入口，
        # 例如手写单元 / 测试桩）；只剩网页端 ⇒ 这个身份没有网关单元。
        gateways = [p for p in declared if unit_kind(p) == UNIT_KIND_GATEWAY]
        others = [p for p in declared if unit_kind(p) == UNIT_KIND_OTHER]
        paths = gateways or others
        if not paths:
            # 「没有单元」有两种，性质完全不同：
            #   ① 从未部署（模板 profile / 还没上线）——无单元也无就绪标记，不该报警；
            #   ② 曾启动过（有就绪标记）但单元没了——单元被删/被改名，这才是真缺口。
            # 只用「有没有单元」判，两种会被压成同一个 missing，doctor 只能一律说「未部署」，
            # 结果是真正的单元丢失永远不会被看见（2026-12-03 口径统一的起点）。
            marker = os.path.join(
                params.shepherd_home, "profiles", profile, "gateway.ready.json"
            )
            ever_ran = os.path.exists(marker)
            detail = (
                f"没有声明 SHEPHERD_PROFILE={profile} 的单元（生成器会产出 {expected}）"
                if not declared else
                f"只有网页端单元（{' / '.join(os.path.basename(p) for p in declared)}），"
                f"没有网关单元（生成器会产出 {expected}）"
            )
            if ever_ran:
                detail += "；有就绪标记 ⇒ 曾启动过，单元不该缺"
            else:
                detail += "；无就绪标记 ⇒ 从未部署"
            out.append(UnitAudit(
                profile=profile,
                expected=expected,
                actual=None,
                state=AUDIT_MISSING if ever_ran else AUDIT_NOT_DEPLOYED,
                detail=detail,
            ))
            continue

        actual_path = paths[0]
        actual = os.path.basename(actual_path)
        problems: list[str] = []
        if actual not in candidates:
            problems.append(
                f"单元名 {actual} 不在派生候选 {', '.join(candidates)} 之内（自定义命名："
                f"restart 需显式 --unit {actual}；按生成器收敛则重渲染 + 停用旧单元）"
            )
        elif actual != expected:
            problems.append(
                f"单元名 {actual} ≠ 生成器产物 {expected}（历史命名，restart 已认；"
                f"收敛需重渲染并停用旧单元）"
            )
        if len(paths) > 1:
            problems.append(
                f"同一身份有 {len(paths)} 个单元（"
                + " / ".join(os.path.basename(p) for p in paths)
                + "）—— 双连风险"
            )

        # 解释器：委托 check-notify（按 systemd 语义合并 drop-in），判**这个真在跑的单元**
        per_profile = UnitParams(
            profile=profile,
            repo=params.repo,
            venv=params.venv,
            home=params.home,
            shepherd_home=params.shepherd_home,
            unit_dir=params.unit_dir,
            unit_name=actual,
            notify_python=params.notify_python,
        )
        notify_state, notify_detail = check_notify_interpreter(
            per_profile, unit_path=actual_path
        )
        if notify_state == NOTIFY_DRIFT:
            problems.append(notify_detail)

        if problems:
            out.append(UnitAudit(
                profile=profile,
                expected=expected,
                actual=actual,
                state=AUDIT_DRIFT,
                detail="；".join(problems),
            ))
        else:
            out.append(UnitAudit(
                profile=profile,
                expected=expected,
                actual=actual,
                state=AUDIT_OK,
                detail=f"{actual} 与生成器产物一致；{notify_detail}",
            ))
    return out


# ══ 只读接口（API）系统级单元 · Read-only API system unit ═══════════════════
#
# 为什么 API 单元也走**同一个**生成器（而不是仓库里手写一份 systemd 文件）
#     手写单元必然写死一个安装落点（历史形态：``ExecStart=/opt/<检出>/.venv/bin/python``）。
#     落点一旦进了文件，装到别处的机器**直接起不来**；而 ``systemd-analyze verify``
#     报的是「Command … is not executable」，症状指向解释器、根因却是「部署路径是常量」。
#     同一份仓库里两种部署模型（网关单元参数化 / API 单元写死 /opt）本身就是漂移 ——
#     所以这里与网关单元**共用同一个生成器**，差异只能是参数（配置 §7.2 的同一条理由）。
#
# 为什么生成物里 ExecStart 仍是**字面路径**（而不是 ``$SHEPHERD_API_PYTHON``）
#     ``systemd.service(5)``：ExecStart 的第一个参数（要执行的程序）**不能是变量**。
#     走环境变量就得套一层启动器，而启动器自身的路径又只能是字面量（问题往后推一步），
#     且「解释器指错」会从*装之前就能发现*退化成*起服务时才静默失败*。渲染时钉成真值
#     才能让 verify 在正确的层失败（配置 §7.5）—— 这条与本卡要解决的故障同源。
#
# 「路径可配置」的可判据化：:func:`assert_paths_derived_from_params`
#     生成物里的每个绝对路径都必须是**参数派生**的。任何写死的安装路径都会让渲染直接
#     失败（而不是等换台机器才发现）。``api-check`` 还能校验**已装**单元是否同源。
#
# StateDirectory 只能给**名字**（systemd 的硬约束）
#     实测 systemd 255：``StateDirectory=<绝对路径>`` 会被忽略（"path is absolute,
#     ignoring"）。所以唯一可写落点固定为 ``/var/lib/<state-name>``，审计库必须落在这
#     里面 —— 想把它挪出去只能加 ``ReadWritePaths=``，那等于扩大可写面，本单元**刻意
#     不提供**这个开关（写面越窄越好）。

#: API 单元名（与网关单元一样由生成器落盘；不是 profile 派生的）
API_UNIT_NAME = "shepherd-api.service"

#: 系统级单元目录（需要 root；用户级 ``~/.config/systemd/user`` 不适用 —— 见 docs §1）
SYSTEM_UNIT_DIR = "/etc/systemd/system"

#: 单元文件里的「一个绝对路径」· An absolute path token in the unit text
_PATH_TOKEN_RE = re.compile(r"(?<![\w$@%{}])/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+")

#: URL 不是安装路径（``Documentation=https://github.com/...`` 会被误判成 / 开头）
_URL_RE = re.compile(r"https?://\S+")


@dataclass(frozen=True)
class ApiUnitParams:
    """渲染一份 API 系统级单元所需的**全部**参数（无隐式路径 —— 全部显式化）。"""

    repo: str
    python: str
    #: 服务账号（独立用户：只读面与写侧必须不同人，理由见 docs/api-deploy.md §1）
    user: str = "shepherd-api"
    #: 主组（缺省跟 ``user`` 同名 —— 与 ``useradd --gid <user>`` 的部署一致）
    group: str = ""
    #: 只读库所属组（``SupplementaryGroups=``）；空 ⇒ 该行不出现（不挂组）
    read_group: str = "shepherd-flow"
    #: 可写形态（``--writable``）。默认 **False = 只读**：写面越窄越好，只有明确要给
    #: 外部团队调写接口时才开。开时写面只放开 ``flow.db``（含 WAL 副文件），
    #: ``identity.db`` 仍然只读 —— 身份账本被接口进程写入等于能给自己铸凭据。
    writable: bool = False
    #: ``ProtectHome`` 取值。数据落点不在 ``/home`` 下时用 ``yes``（缺省）；
    #: 落点在 ``/home/...`` 下时只能 ``read-only``（此时写面完全由 ReadWritePaths 决定）。
    protect_home: str = "yes"
    #: 写侧的数据落点（``flow.db`` / ``identity.db`` 在它的 ``data/`` 下）
    data_dir: str = "/var/lib/shepherd"
    #: StateDirectory 的**名字**（systemd 只接受名字，落点固定 /var/lib/<name>）
    state_name: str = "shepherd-api"
    #: 游标 HMAC 密钥等私有值的环境文件（``-`` 前缀 ⇒ 缺失不致命）
    env_file: str = "/etc/shepherd/api.env"
    unit_dir: str = SYSTEM_UNIT_DIR
    host: str = "127.0.0.1"
    port: int = 8767
    audience: str = "shepherd-kernel-api"
    force: bool = False
    dry_run: bool = False

    def __post_init__(self) -> None:
        # 组缺省跟用户同名：systemd 也这么推，但写清楚比依赖缺省好读（且派生值要与
        # StateDirectory 的落点一致 —— 两处都从 ``user`` 来，不各算一遍）
        if not self.group:
            object.__setattr__(self, "group", self.user)

    # ── 派生路径 ──
    @property
    def unit_path(self) -> str:
        return os.path.join(self.unit_dir, API_UNIT_NAME)

    @property
    def data_subdir(self) -> str:
        return os.path.join(self.data_dir, "data")

    @property
    def flow_db(self) -> str:
        return os.path.join(self.data_subdir, "flow.db")

    @property
    def identity_db(self) -> str:
        return os.path.join(self.data_subdir, "identity.db")

    @property
    def state_dir(self) -> str:
        # systemd 的 StateDirectory 只认名字（绝对路径被忽略）⇒ 落点固定在这里
        return os.path.join("/var/lib", self.state_name)

    @property
    def audit_db(self) -> str:
        return os.path.join(self.state_dir, "api_audit.db")


def _absolute_path_tokens(text: str) -> list[tuple[int, str]]:
    """文本里的绝对路径 ⇒ ``[(行号, 路径)]``（URL 先剔掉 —— 它不是安装路径）。"""
    out: list[tuple[int, str]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = _URL_RE.sub("", raw)
        for match in _PATH_TOKEN_RE.finditer(line):
            out.append((lineno, match.group(0).rstrip("/")))
    return out


def assert_paths_derived_from_params(text: str, params: ApiUnitParams) -> None:
    """**判据**：生成物里的每个绝对路径都必须来自渲染参数。

    这条断言就是「路径可配置」的可判据化 —— 写死一个安装落点（如历史上的
    ``/opt/<检出>``）会让它立刻失败，而不是等换一台机器起不来才发现。
    同时反向校验：参数**真的**流进了它该出现的两行（否则「让差异成为参数」只是口号）。

    违反 ⇒ :class:`UnitConfigError`（配置类错误，exit 2；一次列全，不进退避重试）。
    """
    roots = [
        params.repo,
        os.path.dirname(params.python),
        params.data_dir,
        params.state_dir,
        os.path.dirname(params.env_file),
    ]
    problems: list[str] = []
    for lineno, token in _absolute_path_tokens(text):
        if any(token == root.rstrip("/") or token.startswith(root.rstrip("/") + "/")
               for root in roots if root):
            continue
        problems.append(f"第 {lineno} 行有写死的绝对路径: {token}（不是渲染参数派生的）")

    # 参数必须真的出现在该出现的位置（反过来证明没有第二份真相）
    for needle in (f"ExecStart={params.python} -m shepherd.api",
                   f"WorkingDirectory={params.repo}"):
        if needle not in text:
            problems.append(f"生成物里缺少参数派生的行: {needle}")

    if problems:
        raise UnitConfigError(
            "生成物含写死的安装路径（路径必须来自渲染参数）:\n  - " + "\n  - ".join(problems)
        )


def render_api(params: ApiUnitParams) -> str:
    """按参数渲染 API 系统级单元 · Render the read-only API system unit.

    纯函数：同一组参数渲染两次**逐字相同**；文本里没有时间戳、主机名或任何
    未参数化的部署信息（路径断言在返回前跑一遍）。
    """
    read_group = (
        f"SupplementaryGroups={params.read_group}\n" if params.read_group else ""
    )
    if params.writable:
        unit_note = ("内核接口（读写面：flow.db 可写，identity.db 仍只读）。"
                     "**本文件由生成器渲染** —— 不是仓库资产、不要手改：")
        description = "Shepherd kernel API (read + write: flow.db)"
        perm_comment = (
            "# 写面收敛：只有 flow.db（含 WAL 副文件）可写，其余数据目录仍然只读。\n"
            "# identity.db 不在写面里 —— 能写身份账本的接口进程等于能给自己铸凭据。\n"
            "# 文件权限由部署方保证：flow.db 0640 <写侧用户>:shepherd-flow，"
            "本服务用户属 shepherd-flow 组。\n"
        )
        # 写面只能给**目录**：SQLite 的 WAL 模式即便只读打开，也需要在库所在目录
        # 创建/映射 -shm；目录只读时 mode=ro 会直接失败，退到 immutable 又会丢掉
        # -wal 里的新行（读到旧快照）。所以目录可写、把「不许写」的库逐个 ReadOnlyPaths。
        perm_lines = (
            f"ReadWritePaths={params.data_dir}\n"
            f"ReadOnlyPaths={params.identity_db}\n"
            f"ReadOnlyPaths=-{params.data_subdir}/memory.db\n"
            f"ReadOnlyPaths=-{params.data_subdir}/audit.db\n"
        )
    else:
        unit_note = ("只读内核接口（flow / story 读面）。"
                     "**本文件由生成器渲染** —— 不是仓库资产、不要手改：")
        description = "Shepherd kernel read-only API (flow / story reads)"
        perm_comment = (
            "# 审计库目录由 systemd 创建（0750，属主 {user}）；除它之外全盘只读。\n"
        ).format(user=params.user)
        perm_lines = f"ReadOnlyPaths={params.data_dir}\n"
    # 可写形态下 WAL 副文件按 UMask 生成：0077 会让 API 新建的 -wal 只有自己可读，
    # 写侧（另一个用户）随后打不开库。组内可读写、组外不可见 ⇒ 0007。
    umask = "0007" if params.writable else "0077"
    text = f"""\
[Unit]
# {unit_note}
#   预览: python -m shepherd.deploy.service_unit api-render  --repo <代码目录> --venv <venv>
#   安装: python -m shepherd.deploy.service_unit api-install --repo <代码目录> --venv <venv>（需 root）
#   校验: python -m shepherd.deploy.service_unit api-check   ... --unit <已装单元>
# 部署与排障见 docs/api-deploy.md §4.2。
Description={description}
Documentation=https://github.com/shepherd-io/shepherd-flow/blob/main/docs/api-deploy.md
After=network.target
# 反复起不来时不要无限重启：先 `python -m shepherd.api --check` 找原因，
# 修完 `systemctl reset-failed shepherd-api` 再 start。
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
# 独立用户：API 与写侧（CLI / 网关）不同账号。
# 组 {params.read_group or params.group} 用于「读得到 0640 的库」；可写形态下
# flow.db 是 0640 且属组 {params.read_group or params.group} ⇒ 组员可写，identity.db 仍 0640 只读。
Type=exec
User={params.user}
Group={params.group}
{read_group}WorkingDirectory={params.repo}

# ── 库位置：渲染时**显式钉死**（不依赖 $SHEPHERD_HOME 推导 —— 部署布局改了也不读错库）
Environment=SHEPHERD_HOME={params.data_dir}
Environment=SHEPHERD_FLOW_DB_PATH={params.flow_db}
# 身份账本（accounts / identities）。**必须指对**：查不到账号 ⇒ 认证按 fail closed
# 判成 unauthorized，症状是「凭据明明刚铸的却全 401」。
Environment=SHEPHERD_IDENTITY_DB={params.identity_db}
# 代码目录在本单元里只读（ProtectSystem=strict）：别让解释器去 .pyc 上试写。
Environment=PYTHONDONTWRITEBYTECODE=1
# 拒绝审计：本进程唯一可写落点（在 StateDirectory 里，见下）。
# 不配这一条会退回 $SHEPHERD_HOME/data/api_audit.db —— 那里对 API 用户只读，
# 审计会以 WARNING 降级（响应不受影响，但证据丢了）。
Environment=SHEPHERD_API_AUDIT_DB={params.audit_db}

# ── 接口参数 ───────────────────────────────────────────────────────
# 受众必须与铸凭据时的 aud 逐字相等（不信前缀、不折叠大小写）。
Environment=SHEPHERD_API_AUDIENCE={params.audience}
# 只绑回环：对外由 nginx 在内网侧终结（deploy/nginx-shepherd-api.conf）。
Environment=SHEPHERD_API_HOST={params.host}
Environment=SHEPHERD_API_PORT={params.port}

# 游标 HMAC 密钥（SHEPHERD_CURSOR_HMAC_KEY=...）。
# 不配则退化为进程内临时密钥 ⇒ 重启后客户端手里的 next_cursor 全部失效。
# 文件 0640 root:{params.user}，不进仓库。
EnvironmentFile=-{params.env_file}

# 起服务前先证明「库读得到 + 迁移已应用」；不 ready 就不起（宁可不服务，也不半残服务）。
ExecStartPre={params.python} -m shepherd.api --check
ExecStart={params.python} -m shepherd.api
Restart=on-failure
RestartSec=5
KillSignal=SIGTERM
TimeoutStartSec=30
TimeoutStopSec=20

# ── 权限收敛 ───────────────────────────────────────────────────────
{perm_comment}StateDirectory={params.state_name}
StateDirectoryMode=0750
{perm_lines}
# 本进程只产出一个文件（拒绝审计库，里面有 uid）—— 不对任何其他人开放。
UMask={umask}

NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome={params.protect_home}
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=yes
RestrictSUIDSGID=yes
RemoveIPC=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
SystemCallFilter=@system-service
SystemCallArchitectures=native
CapabilityBoundingSet=
AmbientCapabilities=

[Install]
WantedBy=multi-user.target
"""
    assert_paths_derived_from_params(text, params)
    return text


def validate_api_params(params: ApiUnitParams) -> None:
    """安装前的配置类前置检查 —— 缺什么**一次说清**（不进退避重试）。"""
    problems: list[str] = []

    if not os.path.isdir(params.repo):
        problems.append(f"代码目录不存在: {params.repo}")
    if not os.path.isfile(params.python):
        problems.append(f"解释器不存在: {params.python}（先建 venv / 跑 python-deps 阶段）")
    elif not os.access(params.python, os.X_OK):
        problems.append(f"解释器不可执行: {params.python}")
    elif not _interpreter_has_shepherd(params.python):
        problems.append(
            f"解释器里没有本仓库（import shepherd 失败）: {params.python}；"
            "该解释器必须**可编辑安装**了本仓库"
        )

    # 「装了但起不来」的另两种形态：账号不存在 / 库目录不存在 —— 现在说清，别等 systemd。
    if _user_missing(params.user):
        problems.append(f"服务账号不存在: {params.user}（先建用户，见 docs/api-deploy.md §3）")
    if _group_missing(params.group):
        problems.append(f"主组不存在: {params.group}")
    if params.read_group and _group_missing(params.read_group):
        problems.append(f"只读库所属组不存在: {params.read_group}（先建组，见 docs §3）")
    if not os.path.isdir(params.data_dir):
        problems.append(
            f"数据目录不存在: {params.data_dir}（flow.db / identity.db 的上级；见 docs §3）"
        )

    if problems:
        raise UnitConfigError(
            "配置类错误（不重试，请先修配置）:\n  - " + "\n  - ".join(problems)
        )


def _user_missing(name: str) -> bool:
    try:
        pwd.getpwnam(name)
    except KeyError:
        return True
    except (OSError, AttributeError):  # 非 POSIX / 查不动 ⇒ 不猜（不告警）
        return False
    return False


def _group_missing(name: str) -> bool:
    try:
        grp.getgrnam(name)
    except KeyError:
        return True
    except (OSError, AttributeError):
        return False
    return False


def install_api_unit(params: ApiUnitParams) -> dict:
    """渲染并安装 API 系统级单元 · Render and install the system unit（幂等）。

    幂等语义与网关单元一致：内容相同 ⇒ 不动；不同 ⇒ **不覆盖**（用户改过的东西不能被
    重跑悄悄抹掉），要改走显式 ``--force``。落盘后 ``systemctl daemon-reload``（尽力而为）。
    """
    text = render_api(params)
    path = params.unit_path
    if params.dry_run:
        return {"unit_path": path, "action": "dry-run", "would_write": True, "text": text}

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

    reloaded = False
    if action in ("installed", "overwritten"):
        try:
            os.makedirs(params.unit_dir, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.chmod(path, 0o644)
        except OSError as exc:
            raise UnitConfigError(
                f"写不进 {path}: {exc}；系统级单元需要 root（sudo 运行本命令）"
            ) from exc
        reloaded = system_daemon_reload()

    return {
        "unit_path": path,
        "action": action,
        "unit_dirty": action in ("installed", "overwritten"),
        "daemon_reloaded": reloaded,
    }


def system_daemon_reload() -> bool:
    """``systemctl daemon-reload``（系统级，需 root）—— **尽力而为**。

    与用户级版本同一个取舍：无 systemctl（CI / 容器）不算失败，只提示一声。
    """
    if shutil.which("systemctl") is None:
        print("[service] 提示: 本机无 systemctl ⇒ 跳过 daemon-reload（单元已落盘）",
              file=sys.stderr)
        return False
    proc = subprocess.run(
        ["systemctl", "daemon-reload"], check=False,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    if proc.returncode != 0:
        print(f"[service] 提示: daemon-reload 失败（继续）: {proc.stderr.strip()}",
              file=sys.stderr)
        return False
    return True


def api_check(params: ApiUnitParams, unit: str | None = None) -> int:
    """断言「生成物里没有写死的安装路径」—— 可选地校验**已装**单元是否同源。

    - 无 ``unit`` ⇒ 只校验本次渲染（判据的最小用法）
    - 有 ``unit`` ⇒ 先对已装文件跑同一条断言，再与本次渲染比对（不同 ⇒ 警告：参数变了
      或被手改过。**不改写**它的内容 —— 覆盖只走 ``api-install --force``）
    """
    try:
        text = render_api(params)
        if unit:
            target = os.path.abspath(os.path.expanduser(unit))
            with open(target, "r", encoding="utf-8") as fh:
                installed = fh.read()
            assert_paths_derived_from_params(installed, params)
            if installed != text:
                print(
                    f"[service] ⚠️  {target} 与本次渲染不同（参数不同或被人手改过）——"
                    "确认后用 api-install --force 覆盖",
                    file=sys.stderr,
                )
    except UnitConfigError as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except OSError as exc:
        print(f"⛔ 读不了单元文件: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    print("[service] 路径断言通过：生成物里的每个绝对路径都来自渲染参数（无写死的安装路径）")
    return EXIT_OK


def api_params_from_args(args: argparse.Namespace) -> ApiUnitParams:
    """把命令行参数补齐成**全显式**的 :class:`ApiUnitParams`。"""
    repo = os.path.abspath(os.path.expanduser(args.repo or get_framework_root()))
    venv = os.path.abspath(os.path.expanduser(args.venv or os.path.join(repo, ".venv")))
    python = os.path.abspath(
        os.path.expanduser(args.python or os.path.join(venv, "bin", "python"))
    )
    return ApiUnitParams(
        repo=repo,
        python=python,
        user=args.user or "shepherd-api",
        group=args.group or "",
        read_group="shepherd-flow" if args.read_group is None else args.read_group,
        writable=bool(getattr(args, "writable", False)),
        protect_home=getattr(args, "protect_home", None) or "yes",
        data_dir=os.path.abspath(os.path.expanduser(args.data_dir or "/var/lib/shepherd")),
        state_name=args.state_name or "shepherd-api",
        env_file=os.path.abspath(
            os.path.expanduser(args.env_file or "/etc/shepherd/api.env")
        ),
        unit_dir=os.path.abspath(os.path.expanduser(args.unit_dir or SYSTEM_UNIT_DIR)),
        host=args.host or "127.0.0.1",
        port=int(args.port or 8767),
        audience=args.audience or "shepherd-kernel-api",
        force=bool(getattr(args, "force", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
    )


def _main_api(args: argparse.Namespace) -> int:
    """``api-render`` / ``api-install`` / ``api-check`` 三个动作的收口。"""
    try:
        params = api_params_from_args(args)
        if args.action == "api-render":
            sys.stdout.write(render_api(params))
            print("[service] 提示: 只打印，未落盘（安装用 api-install，需要 root）",
                  file=sys.stderr)
            return EXIT_OK

        if args.action == "api-check":
            return api_check(params, unit=getattr(args, "unit", None))

        validate_api_params(params)
        result = install_api_unit(params)
        print(f"[service] {result['action']}: {result['unit_path']}")
        print(
            "[service] 改路径 = 用新的 --repo / --venv / --data-dir 重跑 api-install"
            "（不要手改单元；见 docs/api-deploy.md §4.2）"
        )
        return EXIT_OK
    except UnitConfigError as exc:
        print(f"⛔ {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except RuntimeError as exc:
        print(f"⛔ 系统操作失败: {exc}", file=sys.stderr)
        return EXIT_SYSTEM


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


def _add_audit_args(parser: argparse.ArgumentParser) -> None:
    """``audit`` 的参数 —— **不认 profile**（它扫全部 profile），故与公共参数分开。"""
    parser.add_argument("--repo", default=None, help="仓库路径（默认：框架根目录）")
    parser.add_argument("--venv", default=None, help="解释器 venv 路径（默认：<repo>/.venv）")
    parser.add_argument("--home", default=None, help="部署用户 HOME（默认：$HOME）")
    parser.add_argument("--shepherd-home", default=None,
                        help="运行时数据目录（默认：$SHEPHERD_HOME 或 <home>/.shepherd）")
    parser.add_argument("--unit-dir", default=None,
                        help="unit 目录（默认：<home>/.config/systemd/user）")
    parser.add_argument("--notify-python", default=None,
                        help="期望的 ExecStartPost 解释器（默认：venv 解释器）")


def _add_api_args(parser: argparse.ArgumentParser) -> None:
    """只读接口（API）系统级单元的参数 —— 每个路径都是**参数**（没有隐式安装落点）。"""
    parser.add_argument("--repo", default=None, help="代码目录（默认：框架根目录）")
    parser.add_argument("--venv", default=None, help="解释器 venv（默认：<repo>/.venv）")
    parser.add_argument("--python", default=None,
                        help="解释器绝对路径（默认：<venv>/bin/python）")
    parser.add_argument("--user", default=None, help="服务账号（默认：shepherd-api）")
    parser.add_argument("--group", default=None, help="主组（默认：与服务账号同名）")
    parser.add_argument("--read-group", default=None,
                        help="只读库所属组（默认：shepherd-flow；传空串 ⇒ 不挂组）")
    parser.add_argument("--writable", action="store_true",
                        help="可写形态：只有 flow.db（含 -wal/-shm）可写，identity.db 仍只读。"
                             "默认只读；给外部团队调写接口时才开")
    parser.add_argument("--protect-home", default=None, choices=["yes", "read-only", "no"],
                        help="ProtectHome 取值（默认 yes；数据落点在 /home 下时用 read-only）")
    parser.add_argument("--data-dir", default=None,
                        help="写侧数据落点（flow.db/identity.db 在它的 data/ 下；"
                             "默认：/var/lib/shepherd）")
    parser.add_argument("--state-name", default=None,
                        help="StateDirectory 名（唯一可写落点，固定 /var/lib/<name>；"
                             "默认：shepherd-api）")
    parser.add_argument("--env-file", default=None,
                        help="游标密钥等私有值的环境文件（默认：/etc/shepherd/api.env）")
    parser.add_argument("--unit-dir", default=None,
                        help=f"单元落盘目录（默认：{SYSTEM_UNIT_DIR}，需要 root）")
    parser.add_argument("--host", default=None, help="监听地址（默认：127.0.0.1）")
    parser.add_argument("--port", default=None, help="监听端口（默认：8767）")
    parser.add_argument("--audience", default=None,
                        help="凭据受众 aud（默认：shepherd-kernel-api）")
    parser.add_argument("--dry-run", action="store_true", help="只说明会做什么，不落盘")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shepherd.deploy.service_unit",
        description="服务定义生成器 —— 网关单元（用户级）/ 只读接口单元（系统级）/ 完成标记",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_render = sub.add_parser("render", help="只打印 unit 文本，不落盘（供测试与比对）")
    _add_common_args(p_render)

    p_resolve = sub.add_parser(
        "resolve", help="只打印按角色派生的 unit 路径（单一真源，供安装器取用）"
    )
    _add_common_args(p_resolve)

    # 名字与角色（只读）：doctor D2 的判据委托它 —— 线上单元名是不是这个角色说得通的
    # 那个名字（规范名 / 历史 `-gateway` ／ 与角色冲突）。
    p_name_check = sub.add_parser(
        "name-check",
        help="判「线上单元名 vs 角色派生」：ok / legacy / mismatch（只读，供 doctor D2）",
    )
    _add_common_args(p_name_check)
    p_name_check.add_argument(
        "--actual", required=True, help="线上实际的单元名（doctor 按 SHEPHERD_PROFILE 找到的那个）"
    )

    # 产物漂移审计（只读）：逐 profile 比对「生成器应产出的单元名 + 解释器」与
    # 「线上实际 unit 名 + ExecStartPost 解释器」。独立成动作而不是塞进 install：
    # install 只在安装/升级那一刻跑，而漂移恰恰是「当时装对了、后来生成器改对」的形态。
    p_audit = sub.add_parser(
        "audit",
        help="逐 profile 比对：生成器应产出的单元名/解释器 vs 线上实际（只读）",
    )
    _add_audit_args(p_audit)

    p_install = sub.add_parser("install", help="渲染并安装 unit（幂等；不覆盖已改定义）")
    _add_common_args(p_install)
    p_install.add_argument("--enable", action="store_true",
                           help="安装后 systemctl --user enable --now")
    p_install.add_argument("--force", action="store_true",
                           help="已存在的定义与期望不同时**覆盖**（默认保留用户改动）")

    # 漂移检查（只读）：断言**已装产物**的 ExecStartPost 解释器 = 该 profile 的 venv。
    # 独立成一个动作而不是塞进 install：install 只在安装/升级那一刻跑，而「产物漂移」
    # 恰恰是**当时装对了、后来生成器改对**的形态 ⇒ 需要一个随时可跑、不改任何东西的判据。
    p_check_notify = sub.add_parser(
        "check-notify",
        help="断言：已装单元的 ExecStartPost 解释器 = venv 解释器（含 drop-in；只读）",
    )
    _add_common_args(p_check_notify)
    p_check_notify.add_argument(
        "--unit", default=None,
        help="已装单元路径（默认：按角色派生的路径）—— doctor 用**实际找到的那个**"
             "单元来判（历史命名可能不叫派生名）",
    )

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

    # ── 只读接口（API）系统级单元 ──────────────────────────────────
    # 三个动作分开的理由与网关单元同源：render 只打印（供测试/比对）、install 才落盘
    # （需 root）、check 只断言（可校验**已装**单元是否与参数同源）。
    p_api_render = sub.add_parser(
        "api-render", help="打印只读接口的系统级单元（不落盘；含路径断言）"
    )
    _add_api_args(p_api_render)

    p_api_install = sub.add_parser(
        "api-install", help="渲染并安装只读接口的系统级单元（需 root；幂等）"
    )
    _add_api_args(p_api_install)
    p_api_install.add_argument("--force", action="store_true",
                               help="已存在的单元与期望不同时**覆盖**（默认保留）")

    p_api_check = sub.add_parser(
        "api-check", help="断言：生成物里没有写死的安装路径（可校验已装单元）"
    )
    _add_api_args(p_api_check)
    p_api_check.add_argument("--unit", default=None,
                             help="额外的已装单元路径（比对 + 同断言；不改写）")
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
        display_name=read_profile_display_name(args.profile, shepherd_home),
    )


def _print_extension_env(params: UnitParams) -> None:
    """把**实际写进 unit** 的扩展路径打印出来（便于核对，不用去读 unit 文件）。

    没有扩展就没有这一行 —— 不给「空值」留错觉。
    """
    for key, value, origin in describe_extension_env(params):
        print(f"[service] {key}={value}（{origin}）")


def _audit_params_from_args(args: argparse.Namespace) -> UnitParams:
    """``audit`` 用的 :class:`UnitParams`：**不派生 profile**（profile 为空 —— 它扫全部）。"""
    home = os.path.expanduser(args.home or os.environ.get("HOME") or "~")
    repo = os.path.abspath(os.path.expanduser(args.repo or get_framework_root()))
    venv = os.path.abspath(os.path.expanduser(args.venv or os.path.join(repo, ".venv")))
    if getattr(args, "shepherd_home", None):
        shepherd_home = os.path.abspath(os.path.expanduser(args.shepherd_home))
    else:
        shepherd_home = os.path.abspath(os.path.expanduser(get_shepherd_home()))
    unit_dir = os.path.abspath(
        os.path.expanduser(args.unit_dir or os.path.join(home, ".config", "systemd", "user"))
    )
    return UnitParams(
        profile="",
        repo=repo,
        venv=venv,
        home=home,
        shepherd_home=shepherd_home,
        unit_dir=unit_dir,
        unit_name="",
        notify_python=os.path.abspath(
            os.path.expanduser(args.notify_python or os.path.join(venv, "bin", "python"))
        ),
    )


def _main_audit(args: argparse.Namespace) -> int:
    """``audit`` 的收口：行协议 ``状态 <TAB> profile <TAB> 期望名 <TAB> 实际名 <TAB> 人话``。

    只读、不落盘、不调 systemctl。状态字见 :data:`AUDIT_OK` / :data:`AUDIT_DRIFT` /
    :data:`AUDIT_MISSING`（曾启动过但单元缺失）/ :data:`AUDIT_NOT_DEPLOYED`（从未部署）；
    **没有可比的 profile** 时输出为空（调用方报「无可比对」，不能把空当成「全部一致」）。
    """
    params = _audit_params_from_args(args)
    for audit in audit_installed_units(params):
        detail = audit.detail.replace("\t", " ").replace("\n", " ")
        print(
            f"{audit.state}\t{audit.profile}\t{audit.expected}\t"
            f"{audit.actual or '-'}\t{detail}"
        )
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    # API 单元的动作**不认 profile**（它读库、不建身份）⇒ 在任何 profile 解析之前分流。
    if args.action in ("api-render", "api-install", "api-check"):
        return _main_api(args)

    # audit 同理：它扫**全部** profile，不该被「必须给 --profile」绑住。
    if args.action == "audit":
        return _main_audit(args)

    params = params_from_args(args)

    try:
        if args.action == "check-notify":
            state, detail = check_notify_interpreter(params, unit_path=args.unit)
            # 行协议（bash 侧 doctor 按行取）：① 状态字 ② 人话。只读，不落盘。
            print(state)
            print(detail)
            return EXIT_OK if state in (NOTIFY_OK, NOTIFY_NONE) else EXIT_CONFIG

        if args.action == "render":
            sys.stdout.write(render(params))
            return EXIT_OK

        if args.action == "resolve":
            print(params.unit_path)
            return EXIT_OK

        if args.action == "name-check":
            state, detail = check_unit_name(
                args.profile, params.shepherd_home, args.actual.strip().split("/")[-1]
            )
            # 行协议（bash 侧按行取）：① 状态字 ② 人话。只读，不落盘。
            print(state)
            print(detail)
            return EXIT_OK if state in (NAME_OK, NAME_LEGACY) else EXIT_CONFIG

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
