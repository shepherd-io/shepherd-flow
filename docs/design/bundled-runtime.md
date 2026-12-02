# 内置运行时（bundled runtime）与解释器复用

> 状态：待评审（未实现）
> 适用：安装器、发布产物、牧笛（Flute）安装器

## 一、要解决的问题

现状：安装器把「下载」放在安装路径的关键位置上。

- `scripts/install.sh` 的解释器解析顺序是：uv 已托管同 minor → 系统同 minor → `uv python install`（联网下载独立 Python）
- 依赖也同样联网解析（`uv pip install`）
- 结果：网络抖一下（大文件被截断、长时间无响应），安装就整体失败；失败还被包装成「压缩包损坏」，指向错误的排查方向

目标：把「必须联网才能装」改成「**一次拿到完整包，之后零网络**」。工具链随发布产物分发，落到实例自己的目录，不与宿主上任何其它框架（含 Hermes）共享。

## 二、形态：对齐 Hermes 的包仓库模型

Hermes 的做法不是「把二进制塞进 git」，而是三层：

1. **store**：解压即可用的包目录（`<pkg>-<version>-<target>/`）
2. **facts**：清单（`schema / packages / version / target / entry / artifacts[sha256] / digest / env`）
3. **离线依赖**：staged uv cache，使依赖解析在无网时也能完成

本方案照此实现，只保留牧羊人需要的两个包（Python、uv），不引入 Hermes 的通用包管理器。

## 三、版本锚点（单一真源）

- Python：**3.14.7**，精确到补丁号
  - 上游：python-build-standalone `install_only_stripped`，目标 `x86_64-unknown-linux-gnu`
  - 压缩包 35.9 MB / 解压 96 MB / 4568 个文件
  - 压缩包 sha256：`3959f92825141e04adf44982d3a83ee57af0877e893b0796e04c1468749d9b04`
- uv：**0.12.3**（与现有 pin 表一致）
  - 目标 `x86_64-unknown-linux-gnu`，压缩包 sha256：`600cf9a742aca00d292673b16b5acffaa7b8c269a364ad0c2e79498dcb1fe101`
  - 解压后 54 MB

为什么精确到 3.14.7：uv 的公共索引里 3.14 只解析到 3.14.5。只写 `PY_PIN=3.14` 不等于「统一到一个版本」，不同机器会拿到不同补丁号。**按 sha256 钉住确定产物**，版本号才有意义。

## 四、产物布局

发布产物：`shepherd-bundle-<shepherd-version>-linux-x64.tar.zst`

```
bundle/
  manifest.json          bundle 元信息：schema / shepherd_version / target / built_at / sizes
  facts.json             与 Hermes 同构的包清单（packages.uv / packages.python）
  dist/
    uv-0.12.3-x86_64-unknown-linux-gnu.tar.gz
    cpython-3.14.7-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz
  uv-cache/              依赖的 wheel 与解析元数据（离线解析用）
```

安装后落在实例目录（与 facts 的 `entry` 对应）：

```
$SHEPHERD_HOME/
  tools/
    uv-0.12.3-linux-x64/uv
    python-3.14.7-linux-x64/bin/python3
    uv-cache/            ← bundle 里的 cache 原样落地
  .venv/                 ← 由内置解释器创建
  install.json           ← 安装标记：解释器路径、版本、bundle 摘要
```

要点：

- bundle 里放**上游原始压缩包**，安装时解压成 store：体积比直接放解压树小一半，且来源可审（sha256 与上游一致）
- `facts.json` 的 `artifacts` 是上游压缩包摘要，`entry` 是解压后的目录名；安装器只信摘要，不信文件名
- `uv-cache/` 是「离线可解析」的关键：没有它，`uv pip install` 仍会尝试联网
- `install.json` 与 `extensions.json` 是**两份独立契约**：前者描述**运行时**（解释器 / uv / bundle 摘要），后者描述**扩展**（名字 / 版本 / commit / sha256）。生命周期不同 —— 换运行时不改扩展记录，装扩展不改运行时记录；合成一份就会出现「升运行时把扩展记录写没了」（[configuration.md](configuration.md) §7.4）

## 五、安装器解析顺序（改后）

内置包优先，下载退到最后：

1. `--bundle PATH`（显式指定，离线/内网/测试用）
2. 环境变量 `SHEPHERD_BUNDLE`
3. 安装器同目录的 `dist/shepherd-bundle-*.tar.zst`
4. 发布地址（单文件，按 pin 表里的 sha256 校验）
5. **最后**才回落到现有的「自取 uv + `uv python install`」路径，日志明确写「回落到联网下载」

安装步骤：

1. 校验 bundle 的 sha256（pin 表）
2. 校验 `dist/*.tar.gz` 的 sha256（`facts.json` 的 `artifacts`）
3. 解压到 `$SHEPHERD_HOME/tools/`，目录名取自 `entry`
4. **双自证**：`tools/python-3.14.7-linux-x64/bin/python3 -V` 必须输出 `3.14.7`；`tools/uv-0.12.3-linux-x64/uv --version` 必须输出 `0.12.3`
5. `UV_CACHE_DIR=$SHEPHERD_HOME/tools/uv-cache tools/uv-0.12.3-linux-x64/uv venv --python <内置解释器绝对路径> $SHEPHERD_HOME/.venv`
6. `UV_CACHE_DIR=… uv pip install --python $SHEPHERD_HOME/.venv/bin/python --offline -r <锁定清单>`
7. 写 `install.json`（解释器路径 + 版本 + bundle 摘要），供牧笛发现
8. `doctor` 增加判据：解释器必须落在 `$SHEPHERD_HOME/tools/` 下、版本 3.14.7、uv 版本 0.12.3

失败分因（不再一句「下载失败」）：

- bundle 摘要不符 → 产物被截断或篡改
- 解压失败 → 归档损坏（此时才允许说「包坏了」）
- 版本不符 → 产物与本安装器 pin 不匹配
- 离线解析失败 → uv cache 与锁定清单漂移
- 以上四类各自有独立文案与退出码，不共用一句笼统报错

## 六、离线依赖（uv cache）

- 构建时用锁定的依赖清单预热 uv cache（`uv pip compile` / `uv pip install --dry-run` 到指定 `UV_CACHE_DIR`）
- 随 bundle 分发；安装时 `--offline` 解析，不发任何网络请求
- 运行期依赖：`httpx` / `lark-oapi` / `pyyaml` / `requests` / `websockets` / `croniter` / `aiohttp`
- 体积构建时实测并写入 `manifest.json`（预计 20–40 MB）
- **漂移闸门**：CI 比对「锁定清单」与「cache 内容」，不一致即失败 —— 改了依赖忘了重建 bundle 必须红

## 七、独立性约束（硬约束）

1. 安装与运行**不得读取 Hermes 的任何目录**（其运行时目录零引用）
2. 解释器、uv、venv、依赖、数据全部在 `$SHEPHERD_HOME` 内
3. 两个实例同机互不影响（各自一份 Python 与 uv）
4. 代价：每实例多占约 150 MB（Python 96 MB + uv 54 MB，解压后）。这是刻意取舍 —— 隔离优先于省空间

## 八、牧笛复用牧羊人的解释器

牧笛自身也要 3.14.7。规则：

1. `FLUTE_PYTHON` 显式指定 → 直接用（仍做版本校验）
2. 否则**发现牧羊人**：读 `$SHEPHERD_HOME/install.json`（或 `shepherd doctor --json` 的解释器字段），校验版本为 3.14.7
3. 命中 → 用该解释器创建**牧笛自己的 venv**，零下载；日志写明「复用牧羊人解释器 3.14.7」
4. 未命中 → 牧笛用**自己的**内置包（同一份 Python 产物）装成独立实例
5. 任何情况下都不读 Hermes 的运行时

边界：复用的是**解释器**（必要时加 uv），不是 venv、不是依赖、不是数据。牧笛的 venv 与 `websockets` 由它自己装。

## 九、构建与发布

- 发布流程一次性构建 bundle，随 release 上传；安装器 pin 表记录 bundle 的 sha256
- **每次构建产出两份同源产物**：`.tar.zst`（首选，体积更小、解压更快）与 `.tar.gz`（兜底，目标机不需要 zstd）。两份由**同一份 tar** 压出，内容一致，各带 `.sha256` 边车；发布目录另写一份 `SHA256SUMS` 登记两份
- **发布是一个动作，不是一句「随 release 上传」**：`build.sh --publish --publish-dir <站点 dist 目录>` 会构建 → 落盘 → 线上验收，漏发会被验收直接拦住（退出码 25）
- 站点路径按实例注入（`--publish-dir` 或 `SHEPHERD_PUBLISH_DIR`），仓库不写死绝对路径；站点基址用 `SHEPHERD_PUBLISH_URL_BASE` 覆盖（默认 `https://shepherd-flow.io`）
- 发布后入口必须同时 200：`/install.sh`、`/flute/install.sh`、`/dist/<bundle>.tar.zst`、`/dist/<bundle>.tar.gz`、`/dist/SHA256SUMS`。引导文件校验首行 shebang（防被反代或错误页顶替），两份 bundle 各自校验体积 + 边车摘要；`--verify-full` 会整包下载复核 sha256
- 只补发布已有产物：`--publish-only`；只做线上验收：`--verify-publish`（可挂 CI 或定时巡检）
- **解压前提**：`.tar.zst` 需要 zstd（安装器走 `zstd -dc | tar -x`，不依赖 tar 版本；bsdtar 自带 `--zstd` 也可）；`.tar.gz` 只需 gzip/tar，POSIX 基线即有。安装器按本机能力自动选：有 zstd 用 zst，没有就下载同版本 gz。两者都缺按退出码 24 报「缺少解压工具」，**不得判定为产物损坏**（摘要闸门在解压之前，能走到解压说明字节与 pin 一致）
- 构建在 CI 完成：下载上游产物 → 校验 sha256 → 预热 uv cache → 生成 `facts.json` / `manifest.json`
- 跨平台：先只做 `linux-x64`；`darwin-arm64` / `win32-x64` 各自一份 bundle，`facts.json` 结构不变
- 版本升级 = 改 pin（Python 或 uv）+ 重建 bundle + 复跑全部验收，不手工改 store

## 十、验收标准

1. **离线可装**：断网（或 `--bundle` + 禁用出网）下完成安装，`doctor` 全绿，依赖解析零网络请求
2. **双版本自证**：`tools/python-3.14.7-linux-x64/bin/python3 -V` 与 `.venv/bin/python -V` 都是 `3.14.7`；`tools/uv-0.12.3-linux-x64/uv --version` 是 `0.12.3`
3. **零 Hermes 引用**：仓库与安装产物中不得出现 Hermes 的运行时路径
4. **摘要闸门**：把 bundle 截断 1 KB，安装必须失败且报「摘要不符」，不能进入解压
5. **牧笛复用**：已装牧羊人的机器上装牧笛，日志出现「复用牧羊人解释器」，且无网络请求
6. **牧笛独立**：未装牧羊人的机器上，牧笛装成独立实例，解释器在自己的目录下
7. **依赖漂移**：改一条依赖不重建 bundle，CI 必须红
8. **幂等**：重复执行安装器不重建已存在的 tools 与 venv，末态一致

## 十一、风险与取舍

- **体积**：每实例约 +150 MB；bundle 本体预计 55–80 MB（含 cache）。换来「装得上」与「版本确定」
- **来源**：依赖上游构建，钉 sha256 是对策；升级等于重建产物 + 全量验收
- **uv cache 完整性**：cache 若缺条目，离线安装会在 `--offline` 下失败而不是静默联网 —— 这是刻意选择（宁可失败也不悄悄下载）
- **牧笛复用的耦合**：牧笛读牧羊人的安装标记，但不读其代码与数据；牧羊人不存在时行为不降级
- **迁移**：已装实例不重建（幂等早退）；新装与重装走 bundle

## 十二、与既有决策的关系

- 与「安装器自给自足（自取 uv + 自取 Python）」相比，本方案把「自取」换成「自带」：前提从「能联网」变成「拿得到 bundle」
- 与「框架不内置牧笛」一致：bundle 只含牧羊人自己的运行时，不含牧笛代码
- 牧笛安装器同步改用 3.14.7，并新增「复用宿主框架解释器」一步；CI 矩阵增加 3.14.7
