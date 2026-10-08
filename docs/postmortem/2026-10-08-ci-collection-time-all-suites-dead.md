# 复盘：CI 测试在**收集期判死** —— 模块级 `pytest.skip()` 与「子集绿不算数」

> **面向读者**：维护测试套件与 CI 流水线的贡献者。
> **前置阅读**：[架构总览](../architecture.md)、[编码流程](../design/coding-flow.md)。
> **影响等级**：高（CI 红灯停摆、全仓测试零覆盖）｜ **状态**：已修复。

---

## 一、现象

每次推 `main`，CI 的 `Tests` 流水线都全红；矩阵里两个 Python 版本（3.11 / 3.12）
表现**完全一致**。红灯不在某个用例上，而在**收集期**：

```
==================================== ERRORS ====================================
__________ ERROR collecting tests/test_delivery_ownership_vectors.py ___________
Using pytest.skip outside of a test will skip the entire module.
If that's your intention, pass `allow_module_level=True`.
=========================== short test summary info ============================
ERROR tests/test_delivery_ownership_vectors.py
!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!
4812 tests collected, 1 error
```

要点：

- **一条用例都没执行** —— 收集阶段就中止，`4812 collected` 是「本可以跑」的条数，
  不是「跑过」的条数。
- 单独跑这一个文件也是同一形态（`1 error`），换 Python 版本、加矩阵维度都不变。
- CI 上表现为**快速失败**（数十秒量级），看起来像流水线配置问题，而不是测试问题。

## 二、影响

- **CI 失去判据**：红灯不代表「某条用例挂了」，绿灯也不代表「测试全过」。整套测试与
  流水线结论之间**断开**了。
- **零覆盖伪装成通过**：这条写法写的字面意思是「跳过这一个文件」，实际语义是
  「让整个会话在收集期异常退出」——本文件贡献 **0 条**覆盖，同一次运行里**其它测试
  文件也一条都没跑**，但没有任何用例级的失败信息能被看到。
- **排障方向被误导**：与 Python 版本无关 ⇒ 按「版本兼容」方向排查（降版本、缩矩阵、
  改解释器）全部无效。
- **本地复现不了**：本地有并列的牧笛仓库（或 `FLUTE_PROTOCOL_VECTORS` 指向清单），
  跳过分支根本不进 ⇒ 本地恒绿，只有 CI 红。

## 三、根因

`tests/test_delivery_ownership_vectors.py` 在**模块级**装载跨仓一致性向量清单
（清单真源不在本仓，在牧笛仓库的 `tests/delivery_ownership_vectors.py`）：

```
vectors = _load_vectors()          # 模块级：pytest 的收集期就会执行
```

清单找不到时（CI 上没有并列的牧笛仓库），`_load_vectors()` 直接 `pytest.skip(...)`
且**未带** `allow_module_level=True`。

pytest 的口径：在**非用例上下文**（收集期）调用 `pytest.skip()` 属于编程错误 ——
它抛 `CollectError`，而不是「友好的跳过」。带 `allow_module_level=True` 才是
「跳过整个模块」的合法写法；真正只想跳过个别用例，就应当用 `@pytest.mark.skip` /
`@pytest.mark.skipif` 或**夹具级** `pytest.skip()`。

更深一层：把「环境缺失（没有并列仓库）」写成了**导入期副作用**。导入期在现代测试
框架里等于**收集期** —— 任何在那里抛出的异常都会被升级成「整套判死」。凡是
「依赖外部环境」的测试，判定都应当发生在**用例/夹具执行期**，而不是导入期。

## 四、修复

1. **不再在导入期决定跳过**：`_load_vectors()` 改为返回哨兵（清单缺失时为 `None`），
   由**模块级夹具**做守卫 —— `pytest.skip()` 只摘掉真正需要清单的用例。
   效果：**不依赖清单**的用例（只读收尾模块的可见面）在任何环境下都真的跑
   （本文件覆盖 0 → 1），其余用例打出**可见的** skip 原因（不是静默消失）。
2. **钉死 dev 依赖**：`pyproject.toml` 的 `[dev]` 里 `pytest` / `pytest-asyncio`
   写死版本。收集期行为随大版本漂移，不钉版本会让这类「同一份源码、不同读数」的
   差异随机回来，而且只在 CI 暴露。升级变成**显式动作**。
3. **防同类回归的护栏**：新增 `tests/test_module_level_skip_guard.py` —— 静态扫描
   （`ast`）`tests/` 下所有 `.py`，凡在**导入期会执行**的位置（模块体，以及模块级
   `if` / `try` / `with` / `for` 的体；函数与类体内不算）调用 `pytest.skip(...)`
   或裸 `skip(...)` 而**未带** `allow_module_level` 即失败，并指出文件与行号。
   该文件自带正反对照用例（违规样本必红、合规样本必过），防止守卫本身空转腐烂。

为什么用**静态扫描**而不是「跑一遍看有没有 error」：收集期的 `CollectError` 会让
**本次 pytest 进程本身**以非零码终止 —— 想「跑一遍来检测」就必须先有一个不会死的
进程，而它已经死了。判据只能落在**导入之前**。

## 五、防复发

- **行为护栏**：`tests/test_module_level_skip_guard.py` —— 上述静态扫描 + 自证用例。
- **收集期门槛**：CI 以**全量** `pytest tests/ -q` 为准；只要出现
  `error during collection` 即算失败（不引入 `--continue-on-collection-errors`
  把收集期异常降级成警告 —— 那正是本次事故的形态）。
- **方法论：子集绿不算数。** 本次排障中，「同一个文件换选取跑」得到过
  `2 passed`、甚至「两支文件一起跑」得到过 `79 passed` 的读数，**全量单进程**却红。
  机制是**进程级模块状态**：某个工具模块在**导入期**把声明写进进程级全局表，于是
  同一次收集里**是否 import 过那个模块**（= 文件的执行顺序）决定了守卫用例的结论，
  与运行环境变量无关。⇒ 任何「本地绿 / CI 红」的分歧，第一步是**对齐跑法**
  （同一命令、同一范围、同一隔离口径），而不是缩小范围去证明它是绿的。
- **验证方式**：

  ```
  # 单文件（收集期必须无 error；清单缺席时应为「1 passed + 可见的 skip」）
  PYTHONPATH=src:. python -m pytest tests/test_delivery_ownership_vectors.py -q -rs

  # 防回归护栏（含正反对照用例）
  PYTHONPATH=src:. python -m pytest tests/test_module_level_skip_guard.py -q

  # 全量：CI 同款口径，收集期 0 error
  PYTHONPATH=src:. python -m pytest tests/ -q
  ```
