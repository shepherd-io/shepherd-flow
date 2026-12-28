# ADR-A057: Hook 面的信任根是「受信任管理员属主」，不是「非 world-writable」

- **ID**：ADR-A057
- **Date**：2026-11-30
- **Status**：accepted
- **Context**：内核 Hook v1 只拒绝 world-writable。但 `$SHEPHERD_HOME` 实际是 `ubuntu:ubuntu 775`，注册表与脚本若由运行用户创建，智能体自己的 `write_file` / `terminal` 就能改写它们 —— 下一次 run 加载任意命令，这就是权限提升；group-writable 同理（同组用户）。备选：(a) 只补 `S_IWGRP` —— 否决：属主仍是智能体，它随时可以 `chmod`；(b) 要求整条祖先链 root-owned —— 否决：`$SHEPHERD_HOME` 在 `/home/<user>` 下，永远不满足；(c) 要求注册表、`hooks/`、`hooks/bin/`、`command[0]` 的 `st_uid` = 受信任管理员 uid（默认 `0`），同时拦截 group/world 写位，并用 `SHEPHERD_HOOKS_ADMIN_UID` 给非 root 部署留出口 —— 采纳。
- **Decision**：信任根是**属主**，权限位只是附加条件。目录也要查属主（属主能在自己目录里删/换文件，「文件是 root 的」不够）。`SHEPHERD_HOOKS_ADMIN_UID` **只从进程环境读**，绝不从 Profile 读 —— 否则智能体写 Profile 就能自封管理员。
- **Consequences**：既有非 `root:root` 的部署会**拒跑**（刻意的：宁可吵，不可静默无守卫）；`umask 002` 上要显式 `install -m` 才不会写出 0664。父目录仍可被运行用户改写 ⇒ 只能做**破坏性替换**（删/换 `hooks/`），替换后的注册表因属主不符被拒收，不会静默加载攻击者的命令；要消除该 DoS 需把 `hooks/` 放到运行用户不可写的位置。测试用 `os.stat` 伪装属主，不需要真 root。
- **Related**：[agent-hooks.md §2.1](../design/agent-hooks.md)、[`src/shepherd/core/hooks.py`](../../src/shepherd/core/hooks.py)、[`tests/test_shepherd_hooks.py`](../../tests/test_shepherd_hooks.py)
