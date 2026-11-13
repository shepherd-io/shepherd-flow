# 模型端点可配置（base URL / 接口风格）

> 面向读者：部署者、框架维护者、安装器维护者
> 前置阅读：[configuration.md](configuration.md) §7.1、[bundled-runtime.md](bundled-runtime.md)

一句话定位：**同一个模型可以跑在不同端点上**——官方、第三方转发、自建推理服务；端点与方言必须是实例配置，不能写死在代码里。

## 一、问题

DeepSeek 的权重是开源的，实际部署里至少有三种端点形态：

1. 官方 `api.deepseek.com`（Anthropic 兼容通道）
2. 第三方转发 / 代理（多为 OpenAI 兼容）
3. 自建 vLLM / SGLang / LMDeploy（OpenAI 兼容，端口自定义，常在 http 内网）

当前安装产物只认官方端点。用户想换端点，只能手工改 `profile.yaml`；而且**改了 base_url 也不一定生效**——请求方言仍按 provider 名判定，自建 OpenAI 兼容端点会被当成 Anthropic 调，表现为 404 或响应解析失败。

## 二、现状盘点：哪些地方是写死的

| # | 位置 | 现状 | 影响 |
|---|---|---|---|
| 1 | `src/shepherd/config_loader.py` `DEFAULT_CONFIG["providers"]` | 只有 `deepseek`（`https://api.deepseek.com/anthropic`）与 `doubao`（火山方舟）两条官方端点 | 新增端点无声明处 |
| 2 | `src/shepherd/core/llm.py` `LLM.from_merged_config` | `base_url` = `model.base_url` → `providers.<provider>.base_url`（**这一层已支持覆盖**）；`api_style` 只取 `providers.<provider>.type`，兜底 `anthropic` | 换端点后方言仍是 Anthropic |
| 3 | `src/shepherd/profile_cli/profile.py` `create` | 只有 `--model`；产出的 `profile.yaml` 不带 `base_url` / `api_style` | 安装完必须手改 YAML |
| 4 | `scripts/install.sh` 身份阶段 | `profile.env` 骨架只写 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` | 端点没有「填哪里」的指引 |
| 5 | `src/shepherd/config_validator.py` `KNOWN_PROVIDERS` | 硬编码 `{deepseek, openai, anthropic, google}`，且不含 catalog 里的 `doubao` / `moonshot` | 自定义 provider 名被判非法；已内置的名字反而过不了校验 |
| 6 | `scripts/install.sh` doctor G（出站可达性） | 只读 `providers.<provider>.base_url`（忽略 `model.base_url` / env），且**端口写死 443、必做 TLS** | http 自建端点必定假红；自建域名探错主机 |
| 7 | `src/shepherd/feishu.py`、`src/shepherd/gateway/feishu_adapter.py` | `FEISHU_BASE` 两处写死 `open.feishu.cn`，且重复定义 | 同类问题，**本次不做**（另立卡） |

第 2 条是这次的关键：**`base_url` 的覆盖能力已经存在，缺的是方言跟着端点走**。只加一个环境变量而不改方言判定，等于给了个能改却改不对的开关。

## 三、设计决策

**D1 · 端点属实例配置，与 API Key 同构（手动配置）**
不新增向导问题、不新增 `--base-url` 参数。端点和 key 一样，写进实例环境文件（`profile.env`，由 systemd `EnvironmentFile=` 加载），安装器只写**键名**（生效空行，不写值），值由部署侧注入。

理由：端点是部署拓扑的一部分（哪台机器、哪个端口、有没有反代），不是每个装框架的人都需要回答的问题；把它塞进向导会让「三问路径」和它的测试全部变长，收益不成比例。

**D2 · 生效优先级（唯一真源）**

```
SHEPHERD_BASE_URL  >  model.base_url（profile.yaml）  >  providers.<provider>.base_url  >  空（硬失败，不猜）
```

**D3 · 方言优先级**

```
SHEPHERD_API_STYLE / model.api_style（显式）
    > 端点启发：URL 路径含 /anthropic ⇒ anthropic，否则 openai_chat
    > providers.<provider>.type
    > anthropic
```

方言跟着**端点**走，而不是跟着 provider 名走：同一个 `deepseek` 名字下可以是官方 Anthropic 通道，也可以是自建 OpenAI 兼容服务。启发式只用在「人没明说」的时候，显式配置永远优先。

**D4 · 取值收敛**
只认 `anthropic` / `openai_chat`。其它值在配置期直接失败并列出合法值——不静默退回默认（静默退回的后果是请求打到错误路径，比启动失败难查得多）。

**D5 · URL 校验（加载期与 doctor 共用同一函数）**

- 只接受 `http` / `https`，必须带 host
- 禁止 URL 内嵌凭据（`user:pass@host`）、禁止 query、禁止 fragment
- 去掉尾部 `/`
- 以 `/chat/completions`、`/v1/chat/completions`、`/v1/messages` 结尾 ⇒ 报错并点明「这里填**前缀**，不是完整端点」

**D6 · 安全**
`http` + 非环回且非私网地址 ⇒ 警告（API Key 会明文过网），不阻断。日志与 doctor 只显示 `host:port`，不打印完整路径（路径可能暴露内网拓扑）。

**D7 · provider 名单不再硬编码**
合法 provider 名 = `providers` 段已声明的键 ∪ 内置名单。未知名但配了 `base_url` ⇒ 允许，给一条「非内置 provider」提示。

**D8 · 安装器只写键名（生效空行，不写值）**
`profile.env` 骨架给出**键 + 一行说明**，值是空的（`KEY=`，不是注释）：空值语义 = 未设置
（`resolve_base_url` 空串跳过、`config_validator.from_env = bool(value) and …`）⇒ 用户不必先
把 `#` 摘掉就能就地填值，安装器的「骨架齐全性」检查也因此**补 0 项**：

```
# 自定义模型端点（留空 = 用 provider 内置官方端点；填前缀，如 http://127.0.0.1:8000/v1）
SHEPHERD_BASE_URL=
# 接口风格：anthropic | openai_chat（留空 = 按端点自动判断）
SHEPHERD_API_STYLE=
```

⚠️ 反例 —— **不要**把模型 key 也写进 `profile.env`：unit 里两个 `EnvironmentFile=` 都加载、
**后者覆盖前者**，而 `SHEPHERD_API_KEY=` 这种空赋值会把 `shared.env` 的真 key **置空**
（systemd 实测：`K1=real` 在前、`K1=` 在后 ⇒ 进程里 `K1=""`）。所以模型 key 只出现在
`shared.env`（见 `src/shepherd/deploy/env_skeleton.py`）。

**D9 · doctor G 按端点探**
从「生效端点」解析 scheme / host / port：`http` 默认 80、`https` 默认 443，显式端口优先；`http` 不做 TLS 握手；输出标注「官方端点 / 自定义端点」。

## 四、改动清单

- `src/shepherd/providers/provider_dialect.py`：新增 `normalize_base_url()`、`infer_api_style()`
- `src/shepherd/core/llm.py`：`from_merged_config` 读 `SHEPHERD_BASE_URL` / `SHEPHERD_API_STYLE`；方言按 D3
- `src/shepherd/config_validator.py`：`KNOWN_PROVIDERS` 改为按配置推导；新增 `model.base_url` 校验（D5）与 http 警告（D6）
- `scripts/install.sh`：`profile.env` 骨架加占位；doctor G 改为读生效端点 + 按 scheme 探测
- `docs/design/configuration.md` §7.1：补「模型端点」小节（两键手册 + 对照表）
- 测试：新增 `tests/test_model_endpoint.py`；安装器与 doctor 用例补断言

## 五、验收

1. 不设任何端点变量 ⇒ 行为与今天逐字一致（官方 DeepSeek，Anthropic 方言，请求打到 `/v1/messages`）
2. `SHEPHERD_BASE_URL=http://127.0.0.1:8000/v1` ⇒ 方言 `openai_chat`，请求打到 `http://127.0.0.1:8000/v1/chat/completions`
3. 同上 + `SHEPHERD_API_STYLE=anthropic` ⇒ 请求打到 `/v1/messages`
4. `SHEPHERD_BASE_URL=http://8.8.8.8:8000/v1` ⇒ 配置期 warning（明文过网），不阻断启动
5. `model.base_url` 与 env 同时存在 ⇒ env 胜；doctor 与运行时给出同一个主机（同一解析函数）
6. 填成完整端点 `.../v1/chat/completions` ⇒ 校验失败，文案指出「填前缀」
7. `model.provider: local-vllm` + `base_url` ⇒ 校验通过（不再因名字被拒）
8. `SHEPHERD_API_STYLE=openai`（非法值）⇒ 启动失败，错误列出 `anthropic | openai_chat`
9. `doctor` 对 `http://10.0.0.5:8000/v1` ⇒ 探 8000 端口、不做 TLS、输出「自定义端点 10.0.0.5:8000」
10. 安装产物 `profile.env` 含两行注释占位，权限仍为 600

## 六、风险与取舍

- **启发式会误判**：路径不含 `/anthropic` 的中转代理会被当成 OpenAI 兼容。兜底是显式 `SHEPHERD_API_STYLE`；文档给一张「常见端点 → 方言」对照表。
- **明文 http 泄露 Key**：只警告不阻断——内网部署是合法场景，阻断会逼用户关掉检查。
- **双源不一致**：env 与 YAML 都可能写端点。靠「doctor 与运行时共用同一个解析函数 + 用例锁定」防漂移，不靠约定。

## 七、验证方式

```bash
pytest tests/test_model_endpoint.py -q
bash scripts/install.sh --dry-run --admin --model <模型> --dir <落点>   # 检查骨架文本
```

手工三条：官方默认、自建 OpenAI 兼容、自建但显式 Anthropic —— 各起一个实例看请求路径。

## 八、本次不做

- 向导第 4 问 / `--base-url` 参数（与 Key 同构，手动配置）
- 飞书域名可配（`FEISHU_BASE` 两处写死 + 重复定义，另立卡）
- 多端点负载均衡与故障转移（当前是单端点）

## 九、实现备注（落码时定下的两处细节）

两处都是「让本设计的验收例子真能跑通」的补充，不改 D1–D9 的任何决定：

1. **官方 Anthropic 端点按主机名判 `anthropic`**：D3 的启发式是「路径含 `/anthropic`」，
   而官方 Messages 端点（`https://api.anthropic.com`）路径只有 `/v1` ⇒ 只按路径会
   把它判成 OpenAI 兼容（真正走 Messages 协议反而被误判）。故 `infer_api_style()`
   额外认主机名 `api.anthropic.com`；其余端点仍只看路径。
2. **端点以 `/v1` 结尾时不再重复拼 `/v1`**：`_chat_anthropic` 的 URL 是
   `base + "/v1/messages"`，而自建端点的常见形态是 `http://host:8000/v1`
   ⇒ 会拼出 `/v1/v1/messages`（必然 404）。实现为「`base` 以 `/v1` 结尾 ⇒ 只拼
   `/messages`」。官方端点（`…/anthropic`，不含 `/v1`）**行为逐字不变**，
   所以验收 3 的同一个 `base` 在两种方言下都指向正确路径。

两处的判据都在 `tests/test_model_endpoint.py`（验收 1 / 3）与
`provider_dialect.py` 的单元面里钉死。

## 十、勘误与遗留（上线后回填）

设计里说得对、但**实现边界比文档窄**的两处，记在这里，免得下次照着上文以为已经覆盖：

### 执行体读不到 `profile.env`（已修：启动器补载）

- **现象**：按 D1 把 `SHEPHERD_BASE_URL` 写进实例环境文件 `profile.env` 后，**网关**按自定义端点
  跑，而框架 SOUL **执行体**（`deploy/systemd/shepherd-body-launch`）仍打到官方端点 —— 同一个
  实例里两个进程读到两套端点，表现为「对话正常、执行体里的调用 404 / 401」。
- **根因**：端点属**实例环境文件**（D1），而执行体启动器那时只继承 systemd 给的环境变量，**不读**
  `profile.env`。于是「端点属实例配置」这条对执行体那条路径根本没生效 —— 不是端点解析错，是
  **环境没进来**。
- **修法**：启动器按 `SHEPHERD_PROFILE` 补载 `<SHEPHERD_HOME>/profiles/<id>/profile.env`
  （`set -a` 全量导出；语义与 systemd 的 `Environment=` / `EnvironmentFile=` 同序 —— **后加载者
  覆盖先加载者**，故 profile.env 覆盖 shared.env）。带守卫：必须是普通文件、属主为当前用户、
  group/other 不可写；不满足只打**一行 stderr WARN 并继续**（不静默、也不因一个 env 文件拒绝启动），
  文件不存在则安静跳过。
- **验证**：`pytest tests/test_body_env_profile.py -q`。

### 端点形态三处「静默失败」（本轮回填：已收敛）

判据收敛到单一模块 `src/shepherd/providers/endpoint_checks.py`
（`is_private_host` / `endpoint_warnings`）：校验器（配置期）与运行时（`core/llm.py`
兜底）各调**同一份**，不留下两处会各自漂移的实现。

- **env 端点绕过明文告警（已收敛）** —— 原先 `config_validator._check_model_endpoint`
  只看 `profile.yaml` 的 `model.base_url`，于是安装器写进 `profile.env` 的
  `SHEPHERD_BASE_URL` **完全绕过** D6 的明文告警 —— 而向导用户走的正是 env 这条。
  现在判的是**生效端点**（`resolve_base_url`：env > yaml > providers），报错路径跟着来源走
  （env ⇒ `SHEPHERD_BASE_URL`，yaml ⇒ `model.base_url`），env 来源的格式错误同样报
  `FORMAT_INVALID`（仍是 `error`，`profile validate` 会拦住）。
- **`openai_chat` 前缀缺版本段（已收敛）** —— 代码只拼 `/chat/completions`、
  **不补** `/v1`；`base_url=http://host:8000` 会拼出 `/chat/completions`（多数自建
  OpenAI 兼容服务 404），而运行时与 doctor 都不吭声（doctor 只探 `host:port`，连通 ≠ 路径对）。
  现在「方言 = `openai_chat` 且路径最后一段不匹配 `^v[0-9]`」⇒ **warning**，文案直接带
  **实际会请求的完整 URL**（`<base>/chat/completions`）—— 那是唯一能让人一眼判断对错的信息。
  `v1` / `v1beta1` / `/openai/v1` 都算有版本段。误报面：少数服务端确实挂在
  `<path>/chat/completions` 的形态 —— 文案里写明「可忽略」，且 warning 不阻断。
- **Azure 形态（本轮回填：明确不支持）** —— `*.openai.azure.com`（或带
  `?api-version=`）⇒ **error**。Azure 需要 `api-version` 拼接与 `api-key` 头，而内核按
  `base + 路径`拼接且用 `Bearer` 鉴权，**属独立方言**；要支持就得新造一套 provider 方言，
  不在本轮范围。`normalize_base_url` 的「不要带 query」对**通用 query 逐字保留**，命中
  Azure 时换成「不支持 + 前置 OpenAI 兼容网关」的说明 —— 让人知道不是填错了。

级别取舍与兜底：

- 两条形态判据只做 **warning**，**不升级成 error**：内网明文 http 与「版本段由对端容错」
  都是合法部署形态，升级会让存量部署起不来。
- 运行时兜底：`LLM.from_merged_config` 在 `normalize_base_url` 成功后打同一份判据，
  同进程同 `(端点, 方言, 码)` 只打一次；**只记日志**，不改任何返回值或异常语义
  （执行体 / 网关不经 `profile validate`，日志是它们唯一的可见面）。
- doctor 面（本轮回填）：`scripts/install.sh` 的 G 段内嵌 python 也调同一份
  `endpoint_warnings`，每条打一行 `w <码> <文案>`，bash 侧渲染成
  `[WARN] G 端点形态 — [<码>] <文案>` + 一句改法。**先形态、后可达性**（形态结论与
  连通性无关，「TCP 通、路径错」正是原来漏掉的那类）；形态行**只告警**，不改退出码、
  不新增 FAIL、不落任何文件。计数口径：**只有 `t` 行**算「取到了一条端点」，
  `w` 行与 `!model` / `!feishu` 行都不算。
  验证：`pytest tests/test_install_doctor.py -q -k "endpoint or shape or cannot_resolve"`
  （正例三条 + 噪点检查两条 + 取不到端点一条）。
- 验证：`pytest tests/test_endpoint_checks.py -q`（配置期 7 条 + 运行时 3 条）、
  `pytest tests/test_model_endpoint.py -q`（既有验收 1–8 保持全绿）。

