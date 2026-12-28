# ADR-A037: 只读接口的系统级单元也由单元生成器渲染（路径成为参数）

- **ID**：ADR-A037
- **Date**：2026-11-25
- **Status**：accepted
- **Context**：`deploy/shepherd-api.service` 是一份手写的系统级单元，`ExecStart` /
  `WorkingDirectory` 写死了一个安装落点（`/opt/<检出>`）。后果：任何不装在该路径的机器
  直接起不来，而 `systemd-analyze verify` 只报 `Command … is not executable` —— **症状指向
  解释器，根因是「部署路径是常量」**。同时它与网关单元形成两套部署模型（网关单元由
  `shepherd.deploy.service_unit` 按实例参数渲染，API 单元写死），同一份仓库里两种形态。
  备选：(a) 单元改成从 `Environment=` 读路径，`ExecStart=$SHEPHERD_API_PYTHON …` ——
  **否决**：`systemd.service(5)` 规定 ExecStart 的第一个参数不能是变量，只能再套一层
  启动器，而启动器自身路径又得写死（问题推后一步），且「解释器指错」从 verify 期能发现
  退化成起服务时静默失败；(b) 仓库继续留一份单元 + 部署脚本 `sed` 替换占位 —— **否决**：
  两份真相必然漂移（`sed` 后的副本才开始跑偏）；(c) 另写第二个生成器专管 API 单元 ——
  **否决**：同一件事的第二套实现，参数语义会分叉。
- **Decision**：复用**同一个**生成器，新增 ``api-render`` / ``api-install`` / ``api-check``
  三个动作（`ApiUnitParams` 全显式参数：代码目录、解释器、数据目录、StateDirectory 名、
  环境文件、账号/组、监听面）。`deploy/shepherd-api.service` 从仓库删除（与网关单元一致：
  服务定义不是仓库资产）。每次渲染都跑
  `assert_paths_derived_from_params`：单元里**每个绝对路径**都必须由参数派生，写死一条
  即 exit 2 并指出行号 —— 这就是「路径可配置」的可判据化。
- **Consequences**：改路径 = 换参数重跑 `api-install`（不要手改已装单元；`--force` 才覆盖）。
  `StateDirectory=` 只接受**名字**（systemd 255 实测：绝对路径被忽略）⇒ 唯一可写落点固定为
  `/var/lib/<name>`，审计库不能挪出该目录（挪出去只能加 `ReadWritePaths=`，等于扩大可写面，
  故刻意不提供开关）。幂等语义与网关单元一致：内容相同 ⇒ 不动，用户改过 ⇒ 不覆盖。
  安全面（独立 `User=` / `ProtectSystem=strict` / `ReadOnlyPaths=` / `Restart=on-failure`
  + `StartLimit`）原样保留，`systemd-analyze security` 仍为 1.9 OK。
- **Related**：[api-deploy.md](../api-deploy.md) §4.2 ·
  [configuration.md](../design/configuration.md) §7.2 ·
  `src/shepherd/deploy/service_unit.py` · `tests/test_api_unit.py`
