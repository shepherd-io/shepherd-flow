# ADR-A077: 归属级只在「申请」端点关掉，签发 gate 一律不开

- **ID**：ADR-A077
- **Date**：2026-12-12
- **Status**：accepted（落地 [智能体归属 · §6.2](../design/agent-ownership.md#62-bootstrap-例外只开在申请这一个端点) · `src/shepherd/flow/subjects.py::verified_subject`、`src/shepherd/api/auth.py::authenticate`、`src/shepherd/api/app.py`（`RouteSpec.check_ownership` / `_OWNERSHIP_WRITE_HANDLERS`）、`docs/contracts/api-v1.yaml`、`tests/test_api_ownership.py`）
- **Context**：P1b 的运行时 gate 让「没有 active 绑定的智能体」在所有受保护动作上返回 `agent_not_bound`。这在业务动作上是对的，但它把 P2 的入口堵死了：一个「有凭据、还没人认领」的智能体连**申请被认领**都调不进来 —— 「先有绑定才能申请绑定」是死锁。备选方案有三：(1) **给申请端点配一把专用凭据**（另一套签发与轮换，等于为一次 bootstrap 再造一套身份）；(2) **在 API 层给「申请」开一条完全不做 gate 的旁路**（连凭据 / 账号级也不判，最简单，但等于在鉴权层开一个天窗）；(3) **把归属级做成可选开关**，只在一处关掉，其余判据一条不动。
- **Decision**：走 (3)：
  1. `subjects.verified_subject(..., check_ownership: bool = True)` 增加可选开关，缺省 `True`（现有行为逐字不变）。`False` 时**不评估**归属级 —— 不进 `checks`，而 `Subject.verified` 的判据是「评估过的全通过」，跳过不等于通过。
  2. `api/auth.py::authenticate()` 透传；关掉哪一级由**路由表**表达（`RouteSpec.check_ownership`），全仓只有 `POST /v1/agents/{agentUid}/ownership-requests` 一处为 `False`，测试直接断言这张表 —— 例外是数据结构，不是注释。
  3. 关掉归属级后仍保留四条：凭据有效 / 账号 active / `kind == "agent"` / 路径 uid 与凭据 uid 逐字相等（后两条在 handler 里判）。除申请端点外，GET 绑定 / GET 请求 / confirm / reject 走完整五级 gate。
  4. **P2 不开放签发 gate**：这五个端点管的是「关系」，不铸凭据。第一把凭据仍走 `request → confirm → mint`（mint 由宿主 / 部署脚本调用）。**已被 [ADR-A112](ADR-A112-provisioning-agent-identity-http.md)（0.9.1）取代**：HTTP 新增 owner 开通入口（`POST /v1/identities` 建身份 + `POST /v1/agents/{agentUid}/keys` 铸造 + `.../keys/rotate` 无旧 key 重置）；原 `request → confirm → mint` 链路仍保留（邀请码 / enrollment 入口，判定不变）。
- **Consequences**：未绑定的智能体可以自助发起申请，其余动作的 gate 强度完全不变（`agent_not_bound` 在别的端点上仍是 403，只有「读/写这条绑定本身」对外是 404，因为资源确实不存在）。代价与已知限制：`check_ownership=False` 是**安全敏感参数**，未来任何人加一处都会扩大旁路面积 —— 因此它只存在于路由表字段里、缺省为 `True`，并有「关掉它的路由集合必须恰好等于一个」的测试守着；申请端点因此不做归属级判定，它**不能**用来读任何已有绑定的信息（那需要绑定的端点仍走 gate）。
- **Related**：[design/agent-ownership.md §6](../design/agent-ownership.md#六http-端点与-bootstrap-流程)、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/flow/subjects.py`、`src/shepherd/api/auth.py`、`src/shepherd/api/app.py`（`RouteSpec` / `_request_ownership` / `_authenticate_agent_ownership`）、`tests/test_api_ownership.py`
