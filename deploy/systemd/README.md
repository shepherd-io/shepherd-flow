# 部署单元 · Execution-body deployment units

框架 SOUL 执行体（刻印者 / 复盘者）的**部署单元**：`shepherd-body@.service`。
设计依据：[学习闭环](../../docs/design/learning-loop.md) §6.3、
[定时与自主调度](../../docs/design/scheduling.md) §1.3（载体轴）。
验证方式：`python3 -m pytest tests/test_execution_body_deployment.py -q`。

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
