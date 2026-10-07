# 部署单元 · Execution-body deployment units

框架 SOUL 执行体（刻印者 / 复盘者）的**部署单元**：`shepherd-body@.service`。
设计依据：[学习闭环](../../docs/design/learning-loop.md) §6.3、
[定时与自主调度](../../docs/design/scheduling.md) §1.3（载体轴）。
验证方式：`python3 -m pytest tests/test_execution_body_deployment.py -q`。

---

## 网关服务定义：生成与安装（不是手工文件）

上面这份执行体单元是**模板 + 启动器**；网关单元走另一条路 —— 由**生成器**产出
（设计依据：[配置与实例管理](../../docs/design/configuration.md) §7.2）。理由同 §7.2：
模板文件一旦被复制，差异就转移到副本里；让差异成为**参数**，副本才可能不跑偏。

    # 只打印（供比对 / 测试）—— 纯函数，同一组参数渲染两次逐字相同
    python -m shepherd.deploy.service_unit render   --profile <id> --repo <路径> --venv <路径>

    # 只打印**派生出的**单元路径 —— 安装器取它（bash 不自己拼名字，单一真源）
    python -m shepherd.deploy.service_unit resolve  --profile <id> [--unit-dir DIR]

    # 渲染 + 安装（幂等：与已安装定义逐字相同则不动；不同则**不覆盖**，要改走 --force）
    python -m shepherd.deploy.service_unit install  --profile <id> --repo <路径> --venv <路径> \
        [--unit-dir DIR] [--enable]

    # 收尾：安装 unit + 落完成标记（**单一完成路径**，一致命门：与将来的 update 共用）
    python -m shepherd.deploy.service_unit finalize --profile <id> --repo <路径> --venv <路径>

一键安装器 `scripts/install.sh` **只调**它，不自己拼 unit 文本、也不自己拼单元名：

    # 管理员实例：--admin 自带框架默认身份（muyangren / 牧羊人）⇒ 不用再给 --profile/--name
    bash scripts/install.sh --dir <安装目录> --model <模型> --admin [--no-enable] [--dry-run]
    # 其他实例：身份是这台部署特有的 ⇒ 必须显式 --profile（缺它即用法错误、退出码 2）
    bash scripts/install.sh --dir <安装目录> --model <模型> --profile <id> [--no-enable] [--dry-run]

**单元名由角色派生（单一真源）**：读实例 `profile.yaml` 顶层 `role` ——
`platform-admin` ⇒ `shepherd-listener.service`（管理员一眼可辨），其余（未声明 / 读不到）
⇒ `shepherd-<profile>.service`。`install` / `finalize` **不接受** `--unit-name`：
名字只能有一个来源，否则「管理员叫什么」就有第二份真相。

**改名不静默**：同一实例的**另一种命名**单元若已 `enabled` ⇒ 配置类错误、退出码 2，
报错同时列出两个单元名并提示先 `systemctl --user disable --now <旧单元>` —— 防同一
飞书 App 被两个单元同时连接（双连）；存在但**未** `enabled` ⇒ 警告后继续。
**绝不**自动停用 / 删除 / 覆盖别人的单元。启用态只看 `--unit-dir` 下
`*.wants/` / `*.requires/` 的链接：`systemctl --user` 只认它启动时固定的搜索路径
（`--unit-dir` 重定向它看不见），且真机上可能存在同名单元 ⇒ 用 systemctl 会误判。

`--admin` = 把该实例建成管理员（写 `profile.yaml` 顶层 `role: platform-admin`，**缺才写**，
已声明任何角色一个字不动）；与 `--skip-profile` 互斥（不建身份就无处声明角色）⇒ 退出码 2。

单元形态（与本机在跑的网关单元同款）：`SHEPHERD_PROFILE` **显式声明** / `HOME` 与
`SHEPHERD_HOME` **成对钉死**（§7.4：只改 `HOME` 会静默换库）/ 两个 `EnvironmentFile`
（`shared.env` + `profiles/<id>/profile.env` —— 无 `-` 前缀，缺失时单元直接起不来）/
`ExecStart` 走本仓库 venv / `ExecStartPost` 启动播报 / `WorkingDirectory` / `Restart=always` /
`KillSignal=SIGTERM` / `TimeoutStopSec=210`。

**`ExecStartPost` 的解释器选择（有意识的选择，不是默认值）**：本机真身用的是系统
`/usr/bin/python3`（那台机器的系统 python 恰好带 `requests` / `yaml`）；生成器**统一走仓库
venv** —— venv 由安装器的依赖阶段保证装全（`requests` / `yaml` 都在），而系统 python 是否带
这两个包**因发行版与机器而异**，换一台机器就会静默播报失败。要回到系统 python：
`--notify-python /usr/bin/python3`。

判据（用例：`tests/test_service_unit.py`）：

- **渲染确定性** —— 同一组参数渲染两次逐字相同（所以 `render` 只打印、不落盘）
- **可重定向** —— `HOME` / `SHEPHERD_HOME` / `--unit-dir` 都能改；unit 里用**字面绝对路径**，
  不用 systemd 的 `%h`（`%h` 由 systemd 按部署用户解析，会把 `SHEPHERD_HOME` 的重定向吃掉）
- **在正确的层失败** —— profile 不存在 / 解释器没 editable 装本仓库 / 环境文件缺失 ⇒
  **一次列全**并立刻以退出码 2 停下，**不进**退避重试环
- **单元名单一真源** —— 由 `role` 派生（`resolve` 是唯一出口）；`install` / `finalize` 不再收 `--unit-name`
- **改名不静默** —— 另一种命名已 `enabled` ⇒ 退出码 2 且报错含两个单元名（不自动停用别人的单元）

验证方式：

    python3 -m pytest tests/test_service_unit.py -q
    # 只印计划、不落盘（dry-run 判据：INSTALL_DIR / SHEPHERD_HOME 里不新增任何东西）
    bash scripts/install.sh --dry-run --profile demo --model <模型> --dir /tmp/x/repo

---

## 为什么是「服务」而不是「timer」

| 载体 | 谁算到点 | 「没跑」可计算吗 |
|---|---|---|
| OS timer（`OnCalendar` + `Persistent=`） | systemd | ❌ 只记得「错过的**一次**」，不记得欠了几轮；`.service` 是 oneshot，跑没跑成功不在排班面里 |
| **常驻服务**（本单元） | 执行体自己（槽位落库） | ✅ 停机期间到点的槽位可算（`plan` 的 `due` / `missed` / `dropped`），恢复后补跑 |

槽位排班的三条语义（首次即跑 / 网格锚定 / 漏跑补执行）都在执行体内，所以
**不需要**也在 OS 层再排一次班：两层排班 = 两套状态。

## 为什么 ExecStart 指向一个启动器脚本

`ExecStart` 的**第一个参数（要执行的程序）不能是变量**（`systemd.service(5)`：
「the first argument (i.e. the program to execute) may not be a variable」）。所以
解释器解析放在 `shepherd-body-launch` 里，`ExecStart` 只剩字面路径：

```ini
ExecStart=%h/shepherd-flow/deploy/systemd/shepherd-body-launch run %i
```

（写回 `ExecStart=${SHEPHERD_BODY_PYTHON} -m shepherd.process.execution_body run %i`
会被 `systemd-analyze verify` 判为
「Command ${SHEPHERD_BODY_PYTHON} is not executable」——**那条告警是对的**，不是误报。）

启动器还当场验证解释器 `import shepherd.process.execution_body` 能成：解释器存在
≠ 装得上本仓库。实测有的机器 `/usr/bin/python3` 里没有 editable 安装，直接
`-m shepherd...` 会 `ModuleNotFoundError` 退出 —— 那是一种「看起来在跑、其实一行
职责都没执行」的静默失败，宁可当场明确退出 2。

## 打开方式（可开关 · 可摘除）

1. **部署私有配置**（机器本地，不进仓库）：

   ```sh
   # ~/.shepherd/body-imprint.env
   SHEPHERD_PROFILE=<归属 profile>
   SHEPHERD_BODY_PYTHON=<editable 安装了本仓库的解释器>
   ```

   `SHEPHERD_PROFILE` = **配置来源**（读哪个 profile 的 `deployment.execution_bodies`）；
   归属身份（模型 / 凭据 / 技能目录）由配置块里的 `profile:` 决定，缺省同 `SHEPHERD_PROFILE`。
   `SHEPHERD_BODY_PYTHON` 由启动器读取（缺省 `python3`）；填错时启动器以退出码 2
   明确报错，不会静默降级。

2. **打开开关**（该 profile 的 `profile.yaml`；两个执行体**互不影响**）：

   ```yaml
   deployment:
     execution_bodies:
       imprint:
         enabled: true          # ← 先开这个
         interval_hours: 6
         catch_up_max: 3
       review:
         enabled: true          # ← 再开这个
   ```

3. **装单元并启动**（用户级 systemd）：

   ```sh
   install -Dm644 deploy/systemd/shepherd-body@.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now shepherd-body@imprint.service
   ```

4. **验收**：

   ```sh
   systemctl --user status shepherd-body@imprint.service
   journalctl --user -u shepherd-body@imprint.service -n 50 --no-pager   # 接线 + 排班日志
   shepherd-body show imprint        # 人格 / 身份 / 最近槽位
   shepherd-body plan imprint        # 本轮该跑哪些槽位（due / missed / dropped）
   ```

## 移交的两个前提（缺一不可）

1. **网关那一侧必须不跑同一件事**：职责移交后，网关内的对应路径由
   `adopted_by_independent_body(<body>)` 自查命中而**整轮跳过**
   （复盘在 `src/shepherd/gateway/learning_task.py`、刻印在
   `src/shepherd/gateway/core.py` 的 `_imprint_handed_over`）。
   缺省关闭 ⇒ 既有路径逐字不变；两处并行 = 两套排班各写一份状态。
2. **生效时机 = 网关重启**：自查读的是 profile 配置（进程启动时装配），
   改完开关要重启网关这一侧才看得见。

## 排错

- 退出码 `3` = 执行体没开（`deployment.execution_bodies.<name>.enabled` 不是 true）
- 退出码 `2` = 环境问题（解释器不可用 / 解释器里没有本仓库 / profile 不存在 /
  框架 SOUL 缺失）——绝不会静默降级成「跑过了」
- 退出码 `1` = 跑起来但那一轮失败（驱动器异常等，**已落库**）
- **`RestartPreventExitStatus=2 3`**：上面 2 / 3 两种是**永久性配置问题**，有人得去
  改配置，重试一万次也一样 —— 单元**停下**（`inactive (dead)`）而不是每 30s 退避重启
  刷屏。改完配置后 `systemctl --user reset-failed shepherd-body@imprint.service`
  再 `restart`；只有 `1` 才进退避重试（模型/网络类是暂时的）。
- 每个槽位（含失败、跳过、补跑）都落一行 `execution_body_slots` + 一行人类可读日志
