# 发布门禁 · 判不了 = 不放行

> 代码：`src/shepherd/flow/gate.py`
> 契约：[contracts/release-gate.md](../contracts/release-gate.md)
> 上位设计：[api-and-state-integrity.md](api-and-state-integrity.md) §九
> 验证：`python -m pytest tests/test_flow_gate_check_error.py tests/test_flow_gate.py -q`

---

## 一、这条纪律在管什么

门禁只有两种「通过」：

1. **判过了，没有 blocker** —— `ok=True`，启用态下签发一次性 `gate_token`。
2. **关闭态，压根没判** —— 该项目 `gate_policy` 没有 `enforce=1` 的行，
   `release_gate` 第一时间返回 `ok=True`（`snapshot.policy="disabled"`），
   不算 blocker、不写表、不签 token。**这是「装 ≠ 启用」的另一半。**

除此之外没有第三种通过。尤其是：

> **判不了 ≠ 没问题。** 一项检查因为表结构漂移、SQL 报错、库里没有那张表而
> 求值失败时，结论是「这一项没判出来」，不是「这一项没问题」。

本文写清第二条：**已开闸项目上，任何一项检查求值失败都必须拦下**（fail-closed），
以及为什么这样做不会波及没开闸的项目。

---

## 二、三种「判不了」，三种处置

| 情形 | 编码 | 是否拦 | 为什么 |
|---|---|---|---|
| `flow.db` 打不开（路径错 / 库还没建 / 传了别的 `conn`） | `gate_unavailable` | **拦**（默认） | 判库 ≠ 写库：在空库上判「关闭态」会放行一次本该被拦的写入。确需放行必须显式 `allow_unavailable=True` |
| 已开闸，但某一项 blocker 求值抛异常 | `check_error` | **拦** | 这一项没判出来。旧行为是 `logger.warning` 后跳过该项 ⇒ 静默放行 |
| 表不存在 / 列不存在（没装门禁层 / 老库） | — | 放（关闭态） | 这是「没装门禁层」，与「装了但判不出来」不是一回事 |

`check_error` 与 `gate_unavailable` 一样，**刻意不在 `BLOCKER_CODES` 枚举里**：

- 它们不是业务检查项，而是「这一项/这一套没判出来」；
- 进枚举会改变默认 `checks` 的数量、返回顺序与 `snapshot.checked` 计数 ——
  那是把「跑不了」伪装成「跑过了」；
- 业务枚举的顺序语义因此保持不变：业务 blocker 按 `BLOCKER_CODES` 顺序在前，
  `check_error` 追加在后。

---

## 三、为什么不能跳过失败的那一项

跳过等于在这三条路径上给对方一张假绿：

1. **列漂移**：`flow_tasks` 少了 `verified_delivery_id`（半迁移 / 手工改表）⇒
   证据面 SQL 报 `no such column` ⇒ 旧行为跳过 ⇒ 「已完成但未验收」的 Story 被放行。
2. **表缺失但代码以为是关闭态**：新增一张表后忘记跑迁移，检查查询直接 `no such table`。
3. **SQL 语法/类型错误**：门禁自己改坏了，恰好落在某个检查里。

三种都属于「门禁本身不可信」的场合。门禁不可信时**放行**是最坏的选择：它把
「校验失败」伪装成「校验通过」，而事后审计只能看到一条 warning。

---

## 四、可观测性：拦了要能查

判不了不是「静默拒绝」，而是**留足证据**：

- `snapshot.errors = [{"check": "<blocker 编码>", "error_type": "<异常类名>"}]`
  - 键恒在（全判出来时是空列表），消费方不必判存在性；
  - 证据面三项（`missing_evidence` / `unverified_delivery` / `superseded_delivery`）
    由一次扫描产出，扫描失败时**三条都记**（不挑一条假装判过）；
  - 任务清单都读不出来时，默认口径下**每一项都记**（宁可全拦，不猜）。
- blocker 本体：`code="check_error"`，`items` 是 `"<check> — <异常类型>"`，
  `refs` 是 check 编码 —— 日志与授权卡上都能直接看出是哪一项。
- 日志等级 `logger.error`（不是 `warning`）：这是「门禁失效」，不是「提示」。
- `doctor` 的 `F4 门禁策略`：把「这个库哪些项目开了闸」如实上屏，并提示
  「任一项求值失败即 `check_error` 拦下（判不了 = 不放行）」+ 一行回滚 SQL。
  排障时最常见的困惑是「为什么归档被拦」，答案常常就在这一行里。

---

## 五、关闭态：零行为改变

未开闸的项目（`gate_policy` 无 `enforce=1`）走的是 `release_gate` 的**第一时间
返回**分支：连 blocker 求值都不发生。

于是：

- 同一个「必抛异常的检查」注入下，关闭态仍然 `ok=True`；
- 不写 `gate_tokens`、不写 `domain_events`、不产生 warning/error 日志；
- 这正是「安装 ≠ 启用」的保证：装 schema、装本改动，都不会让没开闸的项目开始拦人。

判据由两条用例钉住：`test_closed_gate_still_passes_with_same_injection`、
`test_closed_gate_does_not_compute_blockers`。

---

## 六、显式 `checks=` 不动

`check_story_complete`（L3 老口径，`checks=(unfinished_phase, unfinished_task)`）
与门禁开关无关，是**硬门**。它们的错误必须响亮：求值异常**原样抛出**，不吞、
不转成 blocker。本改动只影响 policy 模式，两条路径的差别写在 `_collect(strict=...)`
的文档里。

---

## 七、人类 override 仍然可用

`check_error` 出现的场合（结构漂移、门禁自身有 bug）恰恰最需要人推一把，
所以 `can_override=True`：人类可以用 `override_gate(reason=...)` 显式承担后果，
token 带 `override_reason`，`domain_events` 里记下当时的 blocker 清单（含
`check_error`）。

不给 AI 留暗门：`reason` 必填，且这条路径不接智能体工具。

---

## 八、验收与复现

```bash
# 定向用例（本纪律的全部判据）
python -m pytest tests/test_flow_gate_check_error.py -q

# 既有门禁用例（零行为改变 + token + 接线 + 降级）
python -m pytest tests/test_flow_gate.py tests/test_flow_gate_blocking.py -q

# doctor 的 F4 行（开闸/未开闸两种形态）
python -m pytest tests/test_install_doctor.py -q -k f4_reports
```

用例覆盖：

- 单项注入（`monkeypatch _CHECKS[code]`）⇒ `ok=False` + `check_error` + `snapshot.errors` 有记录 + 不签 token；
- 日志等级是 `ERROR`；
- 真 blocker 与 `check_error` 同时出现时，业务 blocker 仍按枚举顺序在前、`check_error` 在后；
- 证据面失败 ⇒ 三条 check 都进 `errors`；任务清单读不出 ⇒ 默认口径每一项都进；
- 归档入口端到端：`GateBlocked` 且 Story 状态一行不改；
- 人类 override 仍可签发（token 带原因、审计含 `check_error`）；
- 关闭态同一注入仍 `ok=True`、`snapshot` 无 `errors` 键；
- 显式 `checks=` 与 `check_story_complete` 照旧抛异常；
- `check_error` 不在 `BLOCKER_CODES`、枚举数量与首尾顺序不变；
- `policy_snapshot()` 五态（`absent` / `not_installed` / `closed` / `enforced` / `unreadable`）且**只读**（绝不在探测时建库）。

## 九、人手入口（开关工具化）

在 `shepherd gate` 之前，开/关闸只能手写 SQL：谁开的、什么时候开的、重复执行会不会
插出两行，全无人负责。现在有三条受控子命令（实现：`flow/gate.py::set_policy`
`policy_view`，CLI：`cli.py::_handle_gate`）：

| 命令 | 作用 |
| --- | --- |
| `shepherd gate status [--project X]` | 每项目「实际是否被拦 + 依据行 + 最近变更人/时间」，只读、不建库 |
| `shepherd gate enable --project X [--by UID]` | 写 `enforce=1`；**幂等**（现值相同 ⇒ 不写库、不写事件） |
| `shepherd gate disable --project X` | 写本项目行 `enforce=0`；无行时是空操作（不插空壳行） |

- **留痕**：真变更时 `gate_policy` upsert 与 `domain_events`
  （`gate.policy.enabled|disabled`，payload 带 `previous_enforce`）在**同一事务**里。
- **全局行优先**：`disable` 一个项目关不掉 `project_id=''` 的全局行 —— CLI 会告警；
  全关用 `--project global`。
- **不做隐式降级**：库/表不存在、项目名查不到 ⇒ 退出码 1 并说清原因（不开一个永远
  不会生效的死闸）。
- 自检：`python -m shepherd.api --check` 的 `gate` 格（0 个项目时明写
  「门禁未启用 ⇒ 完成/归档不会被拦」）+ `doctor` 的 `F4 门禁策略`。

定向用例：`python -m pytest tests/test_gate_policy_cli.py -q`。

---

## 十、已知限制

- **门禁自身的数据库故障会变成「全线拦下」**：这是 fail-closed 的代价，是有意为之。
  排障入口是 `doctor` 的 `F3 运行时 schema`（缺表/缺列）与 `F4 门禁策略`（开没开闸）。
- **`check_error` 只说明「这一项没判出来」，不说明「这一项有问题」**：明细里的
  `error_type` 才是根因线索（`OperationalError` 多为结构漂移，`TypeError` 多为代码缺陷）。
- **仍需人来决定是否退让**：本纪律不提供任何自动降级（例如「连续失败 N 次就放行」），
  那种自适应正是这类门禁最容易被利用的缺口。
