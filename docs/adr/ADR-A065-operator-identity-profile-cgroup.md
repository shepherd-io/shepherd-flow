# ADR-A065: 操作者身份 = profile 声称 + cgroup 证明；非管理员不得自改配置、不得自重启

- **ID**：ADR-A065
- **Date**：2026-12-03
- **Status**：accepted（落地 [配置与实例管理](../design/configuration.md) §2.2「restart 权限」与 §2.4「权限边界」· `src/shepherd/profile_cli/operator.py`）
- **Supersedes**：ADR-A062
- **Context**：一次常规运维（给另一个实例关掉压缩）被权限闸拦了两次 —— 跨 profile 写入要求 `--allow-other --reason` **且**必须「人类在终端（TTY）」，而执行者是无人值守的进程，TTY 这条永远不满足。最后的绕法是**手改 YAML**，于是那次修改**没有进 `audit.db`**：闸挡住了正路，把人逼到了无痕的旁路。追查发现三个结构问题：①判据只认「你是谁」（环境变量），不认「你是什么角色」（`profile.yaml` 的 `role`），也不看进程实际属于哪个单元；②跨 profile 必 TTY ⇒ 平台管理员（无 TTY 的进程）永远改不了别人，而人类在终端本来就不需要这套 CLI；③`restart` 只挡自重启，**跨 profile 重启完全无闸** —— 任何一只普通羊都能重启另一只的网关。备选：(a) 只把 TTY 要求删掉 —— 否决：那等于「任何羊都能改别人」，闸形同虚设；(b) 相信 `$SHEPHERD_PROFILE` + `role` —— 否决：任何进程 `export SHEPHERD_PROFILE=<管理员>` 就能冒充管理员，等于没有闸；(c) 角色 + `$SHEPHERD_PROFILE` 声称 与 `/proc/self/cgroup` 证明的实际单元一致 —— 采纳：成本极低（读一个文件），挡掉最低成本的冒充。
- **Decision**：
  1. **身份 = 声称 + 证明**：`role: platform-admin`（profile.yaml 显式声明）**且** `$SHEPHERD_PROFILE` 声称的身份与 `/proc/self/cgroup` 末段单元名一致（∈ `resolve_unit_candidates()` 候选表，规范名与历史 `-gateway` 形态都认）。任一步失败 ⇒ fail-closed，按 `agent` 对待并打印**具体原因**（读不到 cgroup / 单元不符 / role 读不到）；容器等无法证明的环境要说「本环境无法证明身份」，不静默降级。
  2. **四档矩阵**：`human`（无 `SHEPHERD_PROFILE` + TTY）四路径全放行；`admin` 改/重启自己放行，跨 profile 需 `--allow-other --reason`（**不再要 TTY**）并写 `audit.db`；`agent`（其余已声明身份，含 `skill-admin`）改自己 / 改别人 / 重启任何人**一律拒绝**并提示交给管理员；`anonymous` 一律拒绝。`skill-admin` **不**给跨 profile 权力（要走显式白名单，不按 role 前缀匹配）。
  3. **单一判据**：新模块 `profile_cli/operator.py` 提供 `resolve_operator()` + `judge()`，`set` 与 `restart` 共用，禁止两处各写一套。
  4. **审计**：`self_guard_events` 新增 `unit` 列（老库自动补列），管理员每次跨 profile 写入 / 重启记 `operator` / `role` / `unit` / `target` / `keys` / `reason` / `ts`。
  5. **退出码**沿用 `0` 成功 / `2` 配置或权限拒绝 / `3` 身份无法确定（含目标 profile 不存在）。`--allow-self` 删除：自重启闸已被角色闸取代，留一个永远不起作用的开关只会误导。
- **Consequences**：①**行为变化**：普通实例不能再自己调自己的参数，也不能自重启 —— 要改找管理员或人类。这是刻意的：自改会把「谁改的」从管理员变成被改者，且自重启会挟断正在回答的那一回合。②**已知限制**：不在任何 shepherd 单元里跑的调用（kanban worker 的 scope、容器、本地 shell）证不出身份 ⇒ 一律按 agent 处理，改配置必须转给管理员。这不是 bug，是「证不出来就不承认」。③护栏性质不变：同 UID 下能改写自身 cgroup 视角的进程仍可绕过，`role` + cgroup 都是同一台机器上的自证，不是凭据学鉴权。④`audit.db` 的 `unit` 列对历史行为空串（老库补列），查询时不要把它当「一定填过」。
- **Related**：[配置与实例管理](../design/configuration.md) §2.2 / §2.4；`src/shepherd/profile_cli/operator.py`、`set.py`、`restart.py`；`src/shepherd/deploy/service_unit.py`（候选表）、`src/shepherd/security/self_guard.py`（审计列）；`tests/test_profile_operator.py`、`tests/test_profile_set.py`、`tests/test_profile_restart.py`
