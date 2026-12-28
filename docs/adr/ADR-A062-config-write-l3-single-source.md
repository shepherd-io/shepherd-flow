# ADR-A062: 配置写面以 L3 原始文件为唯一真源（`set` 最小 diff · 三档护栏 · `restart` 就绪判据）

- **ID**：ADR-A062
- **Date**：2026-12-02
- **Status**：superseded（权限部分：TTY 与「谁能改谁」已被四档矩阵取代；写入面 / 最小 diff / 就绪判据仍有效）（落地 [配置与实例管理](../design/configuration.md) §2.2「生效语义」与 §2.4「权限边界」）
- **Superseded by**：ADR-A065
- **Context**：读面（同日 ADR）回答了「现在是什么」，但**改**仍只有手工编辑一条路。四个缺口：①手改 `profile.yaml` 无法保证「写前校验」，一次笔误就能让网关起不来，而错误要到重启时才暴露；②整篇 `yaml.safe_dump` 重写会吞掉注释、重排键序，改一个数字产出一份几百行 diff —— 评审看不出改了什么，回滚也回不干净；③「改完要不要重启」只能靠试：同一个键在三个进程里的读取时机不同；④「重启完了」过去等同于 `systemctl is-active`，而进程活着 ≠ 平台连上了。备选：(a) 用 `ruamel.yaml` 保留注释整篇重写 —— 否决：引入新依赖且仍会重排/重引号，diff 仍不可逐字核对；(b) schema 里手写「哪些键不许 CLI 写」的黑名单 —— 否决：与 `writable_by` 形成第二份权限真相；(c) 就绪只看 `is-active` —— 否决：网关在 pending 阶段也会重写就绪标记，时间戳会变新，只看它会报「已就绪」；(d) `set` 顺手同步 registry —— 否决：登记是派生索引，那就等于又造一份真源。
- **Decision**：写入面只写 L3 原始 `profile.yaml`，且是**文本级区间替换**（`yaml.compose()` 的 `start_mark`/`end_mark`）；写前 `_deep_merge` 到合并视图跑 `validate_config`，error 不落盘；原子写（`flock` + 同目录 tmp + `fsync` + `os.replace`）与 `profile.yaml.bak.<ts>`（保留 10 份）；权限照 schema 的 `writable_by` 查表（`agent`/`human`/`none`），跨 profile 需 `--allow-other --reason` + TTY 并写 `audit.db`；未知键分「凭据 / 豁免命名空间 / 真未知」三类报文，凭据判据优先。`restart` 的单元名走 `resolve_unit_name()`，就绪 = `is-active` 且 `gateway.ready.json.updated_at > 重启时刻` 且 `ready: true`。
- **Consequences**：`set` 拒绝所有「边界不可靠」的 YAML 形态（anchor / alias / 多文档 / 多行标量 / 重复键 / 覆盖对象）—— 这些文件仍可手工编辑，命令**报错退出**而不猜。护栏不是鉴权：同 UID 下仍可绕过（有意越权拦不住），价值在「误触被挡、越权留痕」。`set` **不同步 registry**，改 `model.default` 后 `profile show` 会标 `PROFILE_METADATA_STALE` —— 这是刻意的：一份事实一个来源。`restart` 新增 `ready: true` 判据（比设计原文的「时间戳晚于重启时刻」更严），理由写进 `profile_cli/restart.py` 模块头。
- **Related**：[配置与实例管理](../design/configuration.md) §2.2 / §2.4；`src/shepherd/profile_cli/set.py`、`yaml_edit.py`、`restart.py`；`tests/test_profile_set.py`、`tests/test_profile_restart.py`
