# ADR-A066: 发布包的依赖契约 = 运行期闭包；doctor 判「能不能导入」而不是「cache 目录在不在」

- **ID**：ADR-A066
- **Date**：2026-12-10
- **Status**：accepted（落地 [内置运行时](../design/bundled-runtime.md) §13、`scripts/install.sh` 的 A10/A11/A11b 与 `doctor --deps`、`tests/test_install_doctor_deps.py`）
- **Context**：#16 问「发布包到底承诺哪些依赖、装完怎么验证」。三处事实同时成立却互相矛盾：①`pyproject.toml` 的运行期依赖 7 个，`scripts/bundle/build.sh` 用 `uv export --no-dev --no-emit-project --frozen` 只投影运行期闭包；②`scripts/install.sh` 的 bundle 路径已全程 `uv pip install --offline`，缺清单 / 缺 cache / 漂移都硬失败；③`docs/design/bundled-runtime.md` 头部仍写「待评审（未实现）」，且 doctor 的 A10 **只查 `uv-cache` 目录是否存在**、不查依赖能否导入。于是「手工卸掉一个包 / 半途失败的安装」会得到一份**全绿的 doctor** 和一个起不来的实例。备选：(a) 把 pytest / ruff 打进发布包 —— 否决：体积与攻击面不划算，且违背锁定清单的 `--no-dev` 契约；(b) 安装期再联网校验 —— 否决：离线可装是本设计的**前提**；(c) 只改文档 —— 否决：判据缺口照旧，下次还会问同样的问题。
- **Decision**：
  1. **契约写成可执行的一条**：发布包只承诺运行期依赖闭包，由锁定清单唯一确定、随 bundle 的 `uv-cache/` 离线安装；dev 工具保持 optional（`uv sync --extra dev`），不进发行物。
  2. **doctor 增加导入级判据**：A11 逐个 `import` 7 个运行期顶层包（`BUNDLE_IMPORT_NAMES`，与发行名逐位对应），**任一失败 ⇒ FAIL** 并给可复制的修法；A11b 用 `uv pip check` 判元数据一致性，不通过仅 WARN；A10（cache 目录）保持 WARN —— cache 缺失只影响离线重装，不挡在跑的实例。
  3. **`install.sh doctor --deps`** 作为「装完 / 卸包 / 升级后」的收口视图，与全量 doctor **共用同一份判据实现**（两套判据必漂）；单独给 `--deps` 是用法错误（exit 2），绝不悄悄走安装流程。
  4. 安装期失败语义不变：`--offline` 硬失败（`EXIT_BUNDLE_OFFLINE`），刻意不静默联网。
- **Consequences**：「东西能不能跑」从「看日志猜」变成一条可离线复现的判据；文档状态与实现入口写在同一节，代码变了不改它就等于再次失真（用测试钉住调用点与导入名清单）。代价：doctor 多花一次子进程 import（毫秒级）；A11 依赖实例 venv 存在，不存在时如实 WARN「取不到」而不 FAIL（还没装的东西不算坏）。
- **Related**：[内置运行时](../design/bundled-runtime.md) §13、`scripts/install.sh`（`doctor_deps_*` / `--deps`）、`tests/test_install_doctor_deps.py`、`tests/test_install_bundle.py`
