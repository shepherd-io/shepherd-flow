# 身份迁移切换 runbook（`shepherd:<profile>` → 16 位 uid）

> 真源：[`../design/account-identity.md`](../design/account-identity.md) §八（迁移）
> 工具：`scripts/identity_rollout.py`（四子命令全部幂等，可反复重跑）

这份 runbook 只回答一件事：**存量部署怎么切过去，以及切坏了怎么退回来**。
每一步都给出「跑什么 / 看到什么才算过 / 不过怎么办」，不靠「发不出消息了」来发现漏改。

---

## 一、为什么顺序是「先服务端、后客户端」

```
① 牧笛服务端上线新版本（认识 uid / handle / 别名）
        ↓  服务端不认识 uid 时，客户端的注册请求直接 404
② 客户端注册，拿到 uid + agent_key（写 agent.json 0600）
        ↓  只写文件，不重启就还没生效
③ 重启 Agent 网关（客户端读出身份，出站改用 uid）
        ↓  旧 id 仍在别名表里 ⇒ 切的过程中对端照旧能找到你
④ 观察期：看别名还有没有命中
        ↓  连续 7 天 0 命中才删别名
⑤ 删别名（收尾，不可逆 ⇒ 单独一步）
```

**任一步都可停在原地**：①之后客户端行为完全不变（旧版本客户端只认 legacy id，
服务端保留别名兼容）；②只写文件不重启也不生效；③之后随时可用 `--rollback` 退回。

---

## 二、切换步骤

以下命令都在框架仓库根执行，用**项目环境**的解释器（系统 python 可能缺依赖）：

```bash
PY=.venv/bin/python          # 或你的项目虚拟环境
export PYTHONPATH=src
```

### 步 0 · 留底（注册之前先看现状）

```bash
$PY scripts/identity_rollout.py --check
```

看到什么才算过：

- 每个 profile 一行，`legacy_id` 形如 `shepherd:<profile>`，`uid` 列显示「未注册」
- 最后一行汇总：`N 个 profile / 0 已注册 / N 未注册 / 0 文件不合格 / 0 权限不是 0600`
- 退出码 0

把这份输出贴进变更单（这是回滚时对照的基线）。

### 步 1 · 牧笛服务端上线新版本

按你所在部署的方式重启牧笛服务（**这一步不进本脚本**：服务重启是运维动作）。
重启后确认接口认得身份层：

```bash
curl -s http://127.0.0.1:8765/api/v1/agents | head -c 300
```

- 每条记录里出现 `uid` / `handle` 字段 ⇒ 新版本已生效
- 只有 `agent_id` / `display_name` ⇒ 还是旧版本，**停在这里**，别往下跑
  （旧版本对 `--register` 只会回 404，脚本会提示「牧笛不认识 uid」）

### 步 2 · 注册口令就位

```bash
ls -l "$SHEPHERD_HOME/agent-invite"     # 期望：-rw-------（0600）
```

- 没有这个文件 ⇒ `--register` 会直接报「缺少注册口令」并退出码 2（不会去猜）
- 口令只在注册时用一次，**不要**写进 wiki / 聊天 / 提交

### 步 3 · 注册（幂等，可重跑）

```bash
$PY scripts/identity_rollout.py --register
```

看到什么才算过：

- 每个启用了牧笛的 profile 一行 `✅ <profile>: uid=… handle=… display_name=… → agent.json 0600`
- 没启牧笛的 profile 一行 `跳过 —— 未启用牧笛`
- 结尾 `注册结束：成功 N 个 profile`，退出码 0

再跑一次（幂等验证）：所有行变成 `已注册，跳过（uid=…）`，`agent.json` 内容不变。

### 步 4 · 核对 uid 与权限

```bash
$PY scripts/identity_rollout.py --check
```

逐条核对：

- 有身份的 profile：`uid` 匹配 `^[0-9A-HJKMNP-TV-Z]{16}$`、各 profile 之间**不重复**
- `agent.json` 列显示 `0600`（不是 0600 ⇒ 汇总行会点出来，`chmod 600` 修）
- 汇总行「已注册」数 = 步 3 成功的个数

### 步 5 · 重启各 Agent 网关（客户端生效）

客户端在启动时读 `$SHEPHERD_HOME/profiles/<profile>/agent.json`，出站身份从
`shepherd:<profile>` 换成 uid。**不重启就还是旧身份**。

重启后看日志：出站消息的 `Authorization: Bearer ***` 出现、`sender` 是 uid。

### 步 6 · 端到端自测

```bash
$PY scripts/identity_rollout.py --verify
```

看到什么才算过：

- 每个已注册 profile 两行：`目录回读一致 uid=… matched_by=uid` +
  `端到端投递成功（<对端> → uid） resolved_target=<自身 uid> == 自身 uid`
- 结尾 `汇总：N 通过 / 0 失败`，退出码 0

说明：脚本用**对端**向该 profile 投一条 `[身份自测]` 消息并核对响应里的
`resolved_target`（牧笛禁止自发送，所以不能自己发给自己）。收到的自测消息可忽略。

### 步 7 · 观察期（≥ 7 天）

```bash
$PY scripts/identity_rollout.py --legacy-report          # 人读
$PY scripts/identity_rollout.py --legacy-report --json   # 机读（每别名一行 JSON）
```

看三列：`近7天` / `近30天` / `全期` 命中数，加 `连续0命中` 天数。

- `保留` = 窗口内还有命中 ⇒ **仍有对端只认旧 id**，报告会列出是哪些发送方
- `✅ 可删别名` = 近 7 天 0 命中且连续 ≥ 7 天 0 命中

⚠️ 如果报告末尾出现「近 7 天一条消息都没有」的告警，那 0 命中**只说明没流量**，
不能证明对端已切走 —— 先确认对端都在正常收发，再回来看。

### 步 8 · 删别名（收尾，单独一步）

满足两个条件才动：

1. 步 7 的报告里该别名连续 ≥ 7 天 0 命中，且窗口内有正常消息流量
2. 目录里核对过：没有只认旧 id 的对端（`GET /api/v1/agents` 列全量账号逐个确认）

删别名**不在本脚本范围内**（它是不可逆动作，必须在服务端按 `agent_aliases` 逐条处理）。
建议先删一条、观察一天，再批量删。

---

## 三、回滚

### 单 profile 回退（最常用）

```bash
$PY scripts/identity_rollout.py --rollback <profile>
```

它做的只有一件事：`agent.json` → `agent.json.bak`（**不删**凭据；已有 `.bak`
时把旧的改成 `.bak.<时间戳>` 留档）。之后：

- 出站身份立刻回到 `shepherd:<profile>`（回落只发生在 `identity.agent_id` 一处）
- 对端仍能通过别名表找到你 ⇒ 收发不断
- **重启该 profile 的网关才生效**（客户端在启动时读身份文件）

确认回退到位：

```bash
$PY scripts/identity_rollout.py --check
```

该 profile 的 `uid` 列必须变回「未注册」。

### 恢复（把名字改回去）

```bash
mv "$SHEPHERD_HOME/profiles/<profile>/agent.json.bak" \
   "$SHEPHERD_HOME/profiles/<profile>/agent.json"
chmod 600 "$SHEPHERD_HOME/profiles/<profile>/agent.json"
# 再重启该 profile 的网关
```

### 全实例回退

逐个 profile 跑 `--rollback`，然后按顺序重启各网关。服务端**不用动**：
别名表本来就保留旧 id，客户端的 legacy id 一直可用。

---

## 四、常见错误（脚本给的是人话，这里是对应处置）

- `缺少注册口令：…/agent-invite`（退出码 2）
  ⇒ 口令没落盘。把牧笛侧同一口令写进该文件并 `chmod 600`，再重跑 `--register`。
- `牧笛端点不可达（…）：ConnectError: Connection refused`（退出码 1）
  ⇒ 牧笛没起来或地址不对。先启动牧笛；换地址用 `--endpoint http://host:port`。
- `牧笛不认识 uid …（404）`
  ⇒ 8765 上还是旧版本服务端。回到步 1。
- `handle 已被占用（<handle>）`
  ⇒ 全局唯一。换 handle 后缀（实例共享配置的 `agent.handle_suffix`）后重跑；
  已注册的 profile 不会被改写。
- `身份文件不合格 —— …`（`--check` 退出码 2）
  ⇒ `agent.json` 在但读不懂（坏 JSON / uid 形状不合格）。这是配置错误，脚本**不会**
  静默降级成 legacy id；修文件或 `--rollback` 退回。
- `本解释器读不了配置：No module named 'yaml'`
  ⇒ 用了系统 python。换项目环境的解释器重跑。

---

## 五、验收（本机可复现）

```bash
# 1. 静态：脚本自身的守门测试（假牧笛 + 临时实例，不碰真实数据）
.venv/bin/python -m pytest tests/test_identity_rollout.py -q
```

测试覆盖：未注册自检、注册幂等（第二次不改写文件）、uid 形状/唯一、端到端
`resolved_target` 等于自身 uid、单 profile 自发送判据、回滚后回落 legacy、
别名报告（命中/0 命中/库缺/旧库无身份表/窗口无流量告警）、两条异常路径不抛 traceback。

```bash
# 2. 实跑：在副本实例 + 副本库上做完整切换（含重启前的一切步骤）
```

实跑顺序与本文第二节一致（步 0 → 步 4 → 步 7 → 回滚），另加步 1 的服务端版本检查。
