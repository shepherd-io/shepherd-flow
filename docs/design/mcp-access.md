# 内核 MCP 接入层（设计与用法）

> 一句话：智能体不拿内核令牌，用**牧笛身份**连 MCP；MCP 把身份映射成内核 uid，
> 以该 uid 铸短 TTL 凭据代其调用。内核看到的始终是智能体自己。

---

## 一、为什么是 MCP，而不是「再来一套 REST 客户端」

- **身份不发散**：令牌不再分发到每个智能体，撤销一处（牧笛停用 → 解绑 + 吊销）即全员生效
- **能力在服务端裁剪**：工具是一个个具名操作，不存在「万能 HTTP 转发」把整面接口暴露给模型
- **少往返**：`get_task_context` 一次拿到任务 + 故事 + 依赖 + 租约状态
- **重试安全**：写工具强制生成/透传幂等键；需要版本前提的工具显式传 `If-Match`，抢单失败变成可判定的 `conflict` 而不是静默覆盖

MCP 不缓存任何状态：真源永远只有内核一个。

---

## 二、身份链

1. 智能体在牧笛注册（`flute_agents.agent_id`）
2. 内核侧建立映射，两种形态都认（详见下「映射的两种形态」）：
   - 旧映射：`credentials bind-flute --uid <内核 uid> --flute-uid <牧笛 uid>`；
   - 新映射：智能体自助注册 `POST /v1/agent-enrollments`（见
     [agent-enrollment.md](agent-enrollment.md)）
3. 启动 MCP 时给出牧笛身份（牧笛 uid 或 handle），MCP 在 `account_bindings` 上做
   **双向**解析（牧笛外部 id → 内核 uid；内核 uid → 牧笛外部 id）得到内核 uid
4. MCP 为该内核 uid 铸一把短 TTL 凭据（**不是**服务账号代所有人办事）
5. 内核鉴权、审计、权限判定全部按这个 uid 走 —— 没有「代理身份」这一层需要额外信任

**映射的两种形态**（`src/shepherd/mcp/identity.py`）：

- **旧映射**：`channel='flute'`、`claim='default'`、`external_id=<牧笛 uid>`。
- **新映射**（自助注册写入）：`channel='<issuer>:<tenant>'`、`claim='agent'`、
  `external_id=sub`。Flute 侧的 issuer / tenant 读部署配置
  `SHEPHERD_FLUTE_ISSUER`（缺省 `flute`）与 `SHEPHERD_FLUTE_TENANT`（缺省
  `default`）；只按配置查找，不猜 tenant（配置值不是小写 slug ⇒ 显式报错）。
- 两条映射都只认**活行**（`revoked_at` 为空）；两条都存在且指向同一 uid ⇒ 可用，
  指向不同 uid ⇒ 显式错误，绝不挑第一条。反向同理：同一内核 uid 的两条映射给出
  不同外部 id ⇒ 显式错误。
- 映射缺失 / 已撤销 ⇒ 视为未映射；未映射的已注册牧笛账号，错误文案指向自助注册
  （`POST /v1/agent-enrollments`），并保留手工 `credentials bind-flute` 兜底提示。

凭据临期（60 秒内）自动续铸：**每个 session 只替换自己上一次铸出的那把凭据**
（按 `key_hash`），不再按 `uid + label` 全量吊销 —— 同一 uid 可以有多个并发
MCP session（一个进程一个会话），彼此不互踢。铸新 + 吊销旧在同一事务里完成；
首次续铸没有旧凭据行 ⇒ 只铸不吊销。牧笛侧停用后映射被解除，MCP 下一次解析即失败。

**身份状态边界**：内核身份账本的 `status` 只有 `active` / `disabled`（历史遗留
`suspended` 同样按非 active 处理）。目标内核身份必须**存在且 `active`** 才允许
建立 session —— 这条判定在 `resolve_session()` 覆盖的所有路径上提前生效：

- 直接给内核 uid（`SHEPHERD_MCP_AGENT`）：非 active ⇒ 立即拒绝，错误含「已停用」
- 牧笛 uid / handle 经 `account_bindings` 映射到内核 uid：映射目标非 active ⇒
  拒绝（含「已停用」）；映射指向账本里不存在的 uid（悬挂绑定）⇒ 拒绝
- `--self-check` / 服务端启动同样走这条入口：disabled 身份以退出码 `2` 退出并
  输出明确错误，而不是先拿到 session/token 等业务调用时才 403

**令牌是必须的，不是可选的**（校验纪律）：

- 账号在牧笛有映射（`account_bindings` 有未解绑行）⇒ 必须给对牧笛令牌，
  走内核 uid 还是牧笛 uid 都一样，否则一律拒
- 账号从没接过牧笛（纯内核部署）⇒ 无从校验，需要显式信任本机：
  `SHEPHERD_MCP_TRUST_LOCAL=1`（未装牧笛时默认即为信任）
- 牧笛账本读不动 ⇒ 拒绝，而不是放行

---

## 三、跑法

```bash
SHEPHERD_MCP_AGENT=<牧笛 uid 或内核 uid> \
SHEPHERD_MCP_FLUTE_TOKEN=<牧笛令牌> \
SHEPHERD_API_URL=http://127.0.0.1:8767 \
python -m shepherd.mcp.server
```

自检（不进入 MCP 循环，只验证身份解析）：

```bash
python -m shepherd.mcp.server --agent <uid> --self-check
```

客户端配置（以 stdio 型 MCP 客户端为例）：

```json
{
  "mcpServers": {
    "shepherd": {
      "command": "python",
      "args": ["-m", "shepherd.mcp.server"],
      "env": {
        "SHEPHERD_MCP_AGENT": "<牧笛 uid>",
        "SHEPHERD_MCP_FLUTE_TOKEN": "<牧笛令牌>",
        "SHEPHERD_API_URL": "http://127.0.0.1:8767"
      }
    }
  }
}
```

**一个智能体一个进程**：身份来自进程环境，不共享、不串号。若要多智能体共用，
就为每个智能体各起一个实例（同机部署，成本就是几个进程）。

---

## 四、工具面（21 个 canonical + 2 个 deprecated aliases = 23 条目）

**读（9）**：`whoami`、`list_projects`、`list_issues`、`get_issue`、`get_story_flow`、
`get_story_events`、`get_task_context`、`get_operation`、`status_semantics`

**写（12）**：`claim_task`、`release_claim`、`start_run`、`heartbeat_run`、`block_run`、
`stop_request_run`、`stop_confirm_run`、`submit_delivery`、`create_acceptance`、
`record_verdict`、`reassign_task`、`decline_task`

**deprecated aliases（2）**：`get_story`（→ `get_issue`）、`list_stories`（→ `list_issues`）——
与 canonical 工具同等行为，只为旧客户端不撞 `unknown tool`；下个大版本删除。

约定：

- **所有写工具**都接受 `idempotency_key`（不给则 MCP 生成一个非空键），统一透传为
  `Idempotency-Key` 头；重试前可先 `get_operation` 查结果
- `claim_task`、`submit_delivery`、`record_verdict` 接受 `expected_revision`；**只有显式
  提供**时才发送 `If-Match`（形状 `"rev=N"`）。缺省不发版本头 —— 不能默认成 `rev=0`，
  否则任何 `revision > 0` 的任务都会被判 `conflict`
- `release_claim` 与 `start_run` 用 body 里的 `fence` 做栅栏，不发 `If-Match`
- `reassign_task` 规范参数为 `to_uid`（必填，空串 = 撤回成无主）与 `reason`（必填）；
  旧参数 `assignee_uid` 仍兼容并映射到 `to_uid`，但发往内核的 body 只含 `to_uid` + `reason`
- `record_verdict` 的 `verdict` 是契约枚举 `pass` / `reject` / `undecidable`；说明字段是
  `note`（旧参数 `reason` 兼容映射到 `note`）
- 失败按语义返回：`denied` / `conflict` / `invalid` / `not_found` / `unavailable` / `internal`，
  附内核原始 `error` 信封（含 `request_id`，排障时直接给运维）

---

## 五、边界与已知限制

- MCP 只暴露工具，不实现资源、提示词与采样（多一分面就多一分风险）
- 传输只有 stdio：一个进程一个身份。要「一条连接服务多身份」得走流式 HTTP + 请求级鉴权，
  那是下一步的事，不要现在混进来
- 工具参数里的 `body` 直通契约字段（未逐字段建模的部分），契约以
  `docs/contracts/api-v1.yaml` 为准；建模过的字段（claim / release / verdict）有独立参数
- MCP 不判断业务对错：独立性、门禁、状态机全在内核，MCP 只做透传与错误翻译

---

## 六、验收

- 单测：`tests/test_mcp.py`（工具面、幂等透传、错误映射、身份解析：旧映射 / 自助注册
  新映射双向解析、双映射冲突显式报错、revoked / disabled 拒绝、未映射文案、部署配置
  选择渠道、不新增表 / 列）
- 端到端：临时库 + 真 HTTP —— `initialize` → `tools/list`（23 条目 = 21 canonical + 2
  deprecated aliases）→ `whoami` → `list_projects` → `claim_task`（拿到 `claim_id` /
  `fence`）→ `release_claim`（`released`）→ `get_task_context`（任务 + 故事）
- 身份链路：`--self-check` 应打印解析出的内核 uid
