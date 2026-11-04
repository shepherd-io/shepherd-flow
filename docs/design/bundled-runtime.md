# 内置运行时（bundled runtime）与解释器复用

> 状态：待评审（未实现）
> 适用：安装器、发布产物、牧笛（Flute）安装器

## 一、要解决的问题

现状：安装器把「下载」放在安装路径的关键位置上。

- `scripts/install.sh` 的解释器解析顺序是：uv 已托管同 minor → 系统同 minor → `uv python install`（联网下载独立 Python）
- 依赖也同样联网解析（`uv pip install`）
- 结果：网络抖一下（大文件被截断、长时间无响应），安装就整体失败；而且失败信息被包装成「压缩包损坏」，指向错误的排查方向

目标：把「必须联网才能装」改成「**一次拿到完整包，之后零网络**」。安装器自带解释器与依赖轮子，落到实例自己的目录，不与宿主上任何其它框架（含 Hermes）共享。

## 二、版本锚点（单一真源）

- Python：**3.14.7**，精确到补丁号
- 上游产物：python-build-standalone 的 `install_only_stripped` 独立构建
  - 目标：`x86_64-unknown-linux-gnu`
  - 压缩包 35.9 MB / 解压 96 MB / 4568 个文件
  - 压缩包 sha256：`3959f92825141e04adf44982d3a83ee57af0877e893b0796e04c1468749d9b04`
  - 自带 `bin/python3.14`、`bin/pip`、`ensurepip`
- uv：**不再作为安装前提**。内置解释器自带 pip，建 venv 与离线装轮子都用标准库能力；uv 仅作为可选的加速/锁文件工具保留

为什么精确到 3.14.7：uv 的公共索引里 3.14 只解析到 3.14.5。只写 `PY_PIN=3.14` 不等于「统一到一个版本」，不同机器会拿到不同补丁号。**按 sha256 钉住一个确定的产物**，版本号才有意义。

## 三、产物布局

发布产物 `shepherd-bundle-<shepherd-version>-linux-x64.tar`（不额外压缩：内部已含压缩包）

```
bundle/
  manifest.json           bundle 元信息：schema / shepherd_version / target / built_at
  facts.json              每个内置包：version / upstream_url / sha256 / entry
  python/
    cpython-3.14.7-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz
  wheelhouse/             运行期依赖的 wheel（按 lockfile 导出，见 §五）

安装后落在实例目录：

$SHEPHERD_HOME/
  tools/python-3.14.7/    从上面的 tar.gz 解压而来
  .venv/                  由 tools/python-3.14.7/bin/python3 -m venv 创建
```

要点：

- bundle 里放**上游原始压缩包**而不是解压树：体积更小、来源可审（sha256 与上游一致）、解压是一步原子操作
- `facts.json` 记录 `upstream_url` + `sha256`：安装器不信任「文件名」，只信任摘要
- 解压后的解释器**只服务于本实例**

## 四、安装器解析顺序（改后）

内置包（bundle）优先，下载是最后兜底：

1. `--bundle PATH`（显式指定，离线/内网/测试用）
2. 环境变量 `SHEPHERD_BUNDLE`
3. 安装器同目录的 `dist/shepherd-bundle-*.tar`
4. 发布地址（单文件，按 pin 表里的 sha256 校验）
5. **最后**才回落到现有的「自取 uv + `uv python install`」路径，并在日志里明确写「回落到联网下载」

安装步骤：

1. 校验 bundle 的 sha256（pin 表）
2. 校验 `python/*.tar.gz` 的 sha256（`facts.json`）
3. 解压到 `$SHEPHERD_HOME/tools/python-3.14.7/`
4. **自证**：执行 `tools/python-3.14.7/bin/python3 -V`，输出必须以 `3.14.7` 结尾；不匹配即失败并保留现场
5. `bin/python3 -m venv $SHEPHERD_HOME/.venv`
6. `$SHEPHERD_HOME/.venv/bin/pip install --no-index --find-links wheelhouse -r <依赖清单>`
7. `doctor` 增加一条判据：解释器路径必须落在 `$SHEPHERD_HOME/tools/` 下，且版本为 3.14.7

失败分因（不再一句「下载失败」）：

- bundle 摘要不符 → 产物被截断或篡改
- 解压失败 → 归档损坏（此时才允许说「包坏了」）
- 版本不符 → 产物与本安装器 pin 不匹配
- 轮子缺失 → `wheelhouse` 与依赖清单漂移

## 五、依赖轮子的来源

- 由发布流程从 `pyproject.toml` 的依赖导出（`pip download --only-binary=:all:`，目标 `cp314` / `manylinux`）
- 运行期依赖是 `httpx` / `lark-oapi` / `pyyaml` / `requests` / `websockets` / `croniter` / `aiohttp`
- 体积预计 10–20 MB，构建时实测并写入 `manifest.json`
- **漂移闸门**：CI 里比对「依赖清单解析结果」与「wheelhouse 内容」，不一致即失败 —— 避免改了依赖忘了重建 bundle

## 六、独立性约束（硬约束）

1. 安装与运行**不得读取 Hermes 的任何目录**（其运行时目录零引用）
2. 解释器、venv、依赖、数据全部在 `$SHEPHERD_HOME` 内
3. 两个实例装在同一台机器上，互不影响（各自一份 Python）
4. 代价：每实例多占约 96 MB（解压后）；这是刻意的取舍 —— 隔离优先于省空间

## 七、牧笛复用牧羊人的解释器

牧笛自身也要 3.14.7。规则：

1. `FLUTE_PYTHON` 显式指定 → 直接用（仍做版本校验）
2. 否则**发现牧羊人**：读牧羊人的安装标记（`$SHEPHERD_HOME/install.json`，或 `shepherd doctor --json` 的解释器字段），校验版本为 3.14.7
3. 命中 → 用该解释器创建**牧笛自己的 venv**，零下载；日志写明「复用牧羊人解释器 3.14.7」
4. 未命中 → 牧笛用**自己的**内置包（同一个 Python 产物）装成独立实例
5. 任何情况下都不读 Hermes 的运行时

边界：复用的是**解释器**，不是 venv、不是依赖、不是数据。牧笛的 venv 与 `websockets` 由它自己装（可以用同一份 wheelhouse）。

## 八、构建与发布

- 由发布流程一次性构建 bundle，随 release 上传；安装器的 pin 表记录 bundle 的 sha256
- 构建不需要目标机联网；安装才需要拿到 bundle（内网可用 `--bundle` 直接给路径）
- 跨平台：先只做 `linux-x64`；`darwin-arm64` / `win32-x64` 各自一份 bundle，同一套 `facts.json` 结构

## 九、验收标准

1. **离线可装**：断网（或 `--bundle` + 禁用出网）下完成安装，`doctor` 全绿
2. **版本自证**：`$SHEPHERD_HOME/tools/python-3.14.7/bin/python3 -V` 与 `.venv/bin/python -V` 都是 `3.14.7`
3. **零 Hermes 引用**：仓库与安装产物中不得出现 Hermes 的运行时路径
4. **摘要闸门**：把 bundle 截断 1 KB，安装必须失败且报「摘要不符」，不能进入解压
5. **牧笛复用**：已装牧羊人的机器上装牧笛，日志出现「复用牧羊人解释器」，且**无网络请求**
6. **牧笛独立**：未装牧羊人的机器上，牧笛装成独立实例，解释器在自己的目录下
7. **依赖漂移**：改一条依赖不重建 bundle，CI 必须红

## 十、风险与取舍

- **体积**：每实例约 +96 MB（Python 解压后），bundle 本体约 36 MB + 轮子。换来的是「装得上」与「版本确定」
- **来源**：依赖上游独立构建。钉 sha256 是对策；升级 Python = 改 pin + 重建 bundle + 复跑全部验收
- **不引入 uv 的代价**：失去 lockfile 的跨平台解析能力；依赖版本仍由 `pyproject.toml` + 构建时的 wheelhouse 固定
- **牧笛复用带来的耦合**：牧笛读得到牧羊人的安装标记，但不读它的代码与数据；牧羊人不存在时行为不降级（走自己的包）
- **迁移**：已装实例不重建（幂等早退）；新装与重装走 bundle

## 十一、与既有决策的关系

- 与「安装器自给自足（自取 uv + 自取 Python）」相比，本方案把「自取」换成「自带」：前提从「能联网」变成「拿得到 bundle」
- 与「框架不内置牧笛」一致：bundle 只含牧羊人自己的运行时，不含牧笛代码
- 牧笛安装器同步改用 3.14.7，并新增「复用宿主框架解释器」一步；CI 矩阵增加 3.14.7
