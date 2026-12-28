# ADR-A064: 单元名由角色派生，产物必须等于生成器输出

- **ID**：ADR-A064
- **Date**：2026-12-03
- **Status**：accepted（落地 [配置与实例管理](../design/configuration.md) §2.2 · `service_unit.py` · `scripts/install.sh` doctor D2/D5b/D5c）
- **Context**：生成器早就写明规则 —— `platform-admin` ⇒ `shepherd-listener.service`，其余 ⇒ `shepherd-<profile>.service`。但线上五个网关单元实际叫 `shepherd-<profile>-gateway.service`，**生成器从来没产出过这个名字**（历史手写产物，从未按生成器重生成）。后果是 `shepherd profile restart <p>` 拿规范名去 systemd 里找，除管理员外一律误报「单元不存在」。同一天还暴露了同一病根的另一面：`ExecStartPost` 用的是系统 `python3`（生成器默认已是 venv），一次重启直接把单元判 failed、主进程被杀、服务掉线 70 秒。两个事故的共同点是**验收只看代码、不看产物**。备选：(a) 把生成器模板改成 `-gateway` 去迁就线上 —— 否决：那会让真源迁就产物，且 `shepherd-listener` 变成更刺眼的例外（要么一起改名影响 56 处引用，要么留一条「管理员不带后缀」的怪规则）；(b) 只加 `Alias=` 零停机 —— 否决作为终态：两个名字永久并存，`list-unit-files` 里仍是历史形态，「规范」只完成一半（保留为可选折中）；(c) 派生返回候选表 + systemctl 探测 —— 采纳：既承认线上形态，又不靠猜。
- **Decision**：① 名字**只由 role 派生一次**，候选表 = 规范名在前、历史 `-gateway` 其次，`list-unit-files` 探测命中即用，全不命中才报错并列出探测过的名字；② 五个线上单元**改名为规范形态**（逐只、drop-in 目录先行），`shepherd-listener.service` 作为 platform-admin 的唯一例外保留；③ doctor 新增 **D5c**：逐 profile 比对「生成器应产出的单元名 + 解释器」与「线上实际名 + `ExecStartPost` 解释器」，不一致只 WARN（不自动收敛），并给 `install --dry-run` 预览。
- **Consequences**：产物与生成器重新对齐，`restart` 回到单值语义；代价是五只各停机 10–15 秒（迁移窗口内该身份收不到飞书消息），且**迁移顺序被锁死**：drop-in 目录必须先于 unit 文件改名，否则 `ExecStartPost` 退回系统解释器，重演 02:22 事故。兼容槽（`-gateway`）在候选表里**保留**，直到确认无站点仍用旧名 —— 它现在是「历史形态」，不是「规范」。**口径已统一（2026-12-03 同日）**：`audit` 把「没有单元」拆成 `not_deployed`（无单元、无就绪标记 ⇒ 模板 profile，不报警）与 `missing`（有就绪标记但单元没了 ⇒ 真缺口），doctor 的 D5c 以前者只做脚注、后者升级为 WARN —— 此前 audit 报 `missing`、doctor 报「未部署」的两套说法不再并存。
- **Related**：[配置与实例管理](../design/configuration.md) · [`deploy/service_unit.py`](../../src/shepherd/deploy/service_unit.py) · [`scripts/install.sh`](../../scripts/install.sh) · 设计部《单元命名收敛方案（2026-12-03）》
