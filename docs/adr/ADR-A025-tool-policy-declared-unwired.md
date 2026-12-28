# ADR-A025: 工具策略声明表的口径 = 未接线不声明；守卫判据 = 干净进程评估

- **ID**：ADR-A025
- **Date**：2026-10-08
- **Status**：accepted
- **Context**：动作级策略声明表（`tools/tool_policy.py` 的 `_DECLARATIONS`）是**进程级模块级全局**：每个工具模块在自己的定义里 `declare()`，写入发生在**导入期** ⇒ 表里有什么取决于**这个进程 import 过谁**，而不是取决于装配结果。防漂移守卫（`validate` / `report_drift`）拿它跟 `core.loop._build_registry` 装配出的注册表比对。CI 上出现三条红，读数都是「声明存在，但注册表里没有这个工具」（`remember`）。原推断是「HOME 口径产物」，实测**推翻**：干净 HOME 与真实 HOME 下同为 22 工具 / 22 声明且都**没有** `remember`；真变量是**同一次收集里是否 import 了 `shepherd.tools.remember`** —— `tests/test_remember_tool.py` 一进收集，该模块就在导入期登记，而它在 `src/` 内**零调用点**（声明落地了、装配从未接线）。备选方案：(a) 给 `remember` 补装配（把它注册进注册表）—— 已否决：该工具的声明与装配收尾归**工具作者**，且「它该不该进主 Agent 的能力面」是另一个待决问题，不该被一次 CI 修复顺手决定；(b) 在测试里预先把注册表塞进夹具、或清空声明表 —— 已否决：那是**把守卫调成绿的**，不是让判据反映生产；(c) 把判据恢复到生产口径（本次采用）。
- **Decision**：① **未接线不声明** —— 声明只对**装配后真实存在且会被调用**的工具写，声明与装配点**同片落地**（模块不被装配路径 import，就不该把自己写进全局表）。② **守卫的真注册表读数一律在干净进程里取**（判据与生产同构）：新进程只 import 装配路径上的模块（`core.loop` ＋ `tool_policy` ＋ `flow.summary_mode`），在**里面**装配真注册表再断言；子进程先自检「未接线的工具模块不在 `sys.modules` 里」，口径被污染就**失败**，不给假绿灯。③ 这条口径固化为 CI 守卫用例：`validate` / `declared_not_registered` / `summary_mode.allowlist_not_registered`（同一张表的三个消费者）读**同一个**子进程读数，另配一条**植入幽灵声明**的自证用例（否则「全绿」无法区分「真干净」与「判据空转」）。
- **Consequences**：守卫的结论不再随**收集顺序**漂移 —— 修前同一套守卫在子集里绿、在全量里红（实测：`test_tool_policy.py + test_summary_turn.py` ⇒ 79 passed；加上 `test_remember_tool.py` ⇒ 3 failed / 84 passed），而那份红是**测试口径**造的，还会把真漂移淹掉。代价与已知限制：守卫多起一个子进程（约 1 秒，会话内缓存复用）；声明表的**导入期登记**性质本身没改 —— 仍然是「谁 import 谁登记」，纪律 ① 靠**同片落地**守、不靠机制禁止；`remember` 的装配缺口仍在（它还没进主 Agent 的能力面），其声明 / 装配收尾归工具作者，本决策既不代它决定、也不为它放宽守卫。
- **Related**：[工具系统](../design/tool-system.md)、`src/shepherd/tools/tool_policy.py`、`src/shepherd/core/loop.py`、`tests/clean_registry_guard.py`
