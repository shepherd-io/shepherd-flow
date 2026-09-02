---
name: create-flow
description: >-
  新增 Flow（流程型技能）的标准流程：需求确认 → 模板生成 → 内容填充 → 自动校验 →
  触发注册 → 测试交付。当用户要「新建流程」「流程固化」「create-flow」等时触发。
  Standard process for creating a new Flow (process-type skill): confirm →
  scaffold → fill → validate → register trigger → test & deliver.
shepherd_category: process
process_contract:
  generates_flow:
    template: create-flow
    version: "1.0.0"
  steps_embed_mode: html_comment
  estimated_duration: "20-60 min"
  tools_required:
    - write_file
    - read_file
    - terminal
    - search_files
    - patch
  min_steps: 6
  edit_permission: reviewed
compatibility: "Requires write_file + read_file + terminal + search_files + patch tools; Step 5 需改 flow_enforcer.py（框架代码，运行时走 code.modify P0 审批）"
---

# Create Flow · 新增 Flow 的 Flow

> 把「新增流程型技能」从手工 + 自觉变成标准化 6 步流程：需求确认 → 模板生成 → 内容填充 → 自动校验 → 触发注册 → 测试交付。

用户说「新建流程」「新流程」「流程固化」「new-flow」「新建一个 flow」等时触发。
注意：**避免用「创建流程」「create-flow」** ——「创建/create」是 coding-flow 触发词，会双命中反问用户。

## 核心理念 · Core principle

> **校验自动化，不靠 LLM 自觉。** 每步复用现有校验器（flow_validator / parse_template / Flow Enforcer 查重），失败就回到上一步——保证每个新增 Flow 模板准确、触发不冲突、测试通过。

## 试验提示 · Experiment first

> 💡 如果只是验证一个流程想法，**先不要写 SKILL.md**：用 `story_create(entity='phase'/'task')` 手动创建 Story + Phase + Task 跑一遍流程，验证可行性和门禁，通过后再用本 Flow 固化成模板。试验验证想法，create-flow 固化资产。

## 前置条件 · Prerequisites
- 有明确的 Flow 需求（名称 / 触发场景 / 目标）
- 能访问框架源码（`SHEPHERD_FLOW_HOME`，默认仓库根；写技能 + 注册触发）
- 运行时（牧羊人）需在 DEVELOPMENT 流程模式（写框架代码走 P0 审批）

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 需求确认 · Confirm
- **动作**：确认 Flow 名称 / 触发场景（用户说什么词触发）/ 目标（输入→输出）→ 与用户对齐
- **输入**：用户的新 Flow 需求描述
- **输出**：已确认的 Flow 规格（名称、触发词、目标、与其他 Flow 的边界）
- **检查点**：名称合法（[a-z0-9-]，≤64 字符）+ 触发场景明确 + 有清晰目标。 ✅
- **异常**：
  - 只是试验想法 → 提示先用 story_create(entity='phase'/'task') 手动验证，暂不写模板
  - 名称不合法 → 纠正为小写字母/数字/连字符
  - 与现有 Flow 边界不清 → 参考 bug-fix-flow/coding-flow 的边界说明对齐

### Step 2: 模板生成 · Scaffold
- **动作**：复制 `src/shepherd/skills/TEMPLATE-process-skill.md` 生成 `<flow>/SKILL.md` → 填 frontmatter（name/description/process_contract）
- **输入**：Step 1 的 Flow 规格 + TEMPLATE-process-skill.md
- **输出**：`src/shepherd/skills/<flow>/SKILL.md` 骨架（frontmatter 已填）
- **检查点**：process_contract 必填字段齐全（generates_flow/steps_embed_mode/tools_required/min_steps/edit_permission）。 ✅
- **异常**：
  - 模板文件缺失 → 从 bug-fix-flow/SKILL.md 复制结构重建
  - min_steps < 4 → 提示流程太短，建议改能力型技能

### Step 3: 内容填充 · Fill
- **动作**：编写 PROCESS_STEPS 步骤（动作/输入/输出/检查点/异常）→ 补核心原则/常见陷阱/改进历史
- **输入**：Step 2 的 SKILL.md 骨架 + Step 1 的规格
- **输出**：完整的 <flow>/SKILL.md（PROCESS_STEPS 块填充完毕）
- **检查点**：每步有动作+输出+检查点；步骤数满足 min_steps；最后一步含「**完成** ✅」。 ✅
- **异常**：
  - 某步缺检查点 → 补上（flow_validator 会报错）
  - 步骤数 < min_steps → 合并/精简或调整 min_steps 声明

### Step 4: 自动校验 · Validate
- **动作**：运行 flow_validator 契约校验 + parse_template_from_skill_md 解析验证
- **输入**：Step 3 的 SKILL.md + flow_validator.py + process/template.py
- **输出**：校验报告（0 error）+ 解析成功的 ProcessTemplate（步骤数正确）
- **检查点**：契约校验通过 + 解析成功。 ✅
- **异常**：
  - 校验有 error → 回到 Step 3 修正（缺字段/缺标记/格式错）
  - 解析失败 → 检查 PROCESS_STEPS_BEGIN/END 标记与 `### Step N:` 头格式

### Step 5: 触发注册 · Register
- **动作**：在 flow_enforcer.py `_RULES` 添加 FlowRule + 触发词 → 查重（不与现有规则冲突，优先级顺序正确）
- **输入**：Step 1 的触发词 + flow_enforcer.py
- **输出**：flow_enforcer.py 新增规则（target=<flow-name>）
- **检查点**：触发词不冲突（现有规则无重叠命中）；优先级正确（专属流程在宽泛流程之前）。 ✅
- **异常**：
  - 触发词与现有规则冲突 → 换触发词或调整规则顺序（避免多命中反问用户）
  - 与 coding-flow 边界不清 → 维护类放 bug-fix-flow 后 coding-flow 前；专属词避免「创建/新增/写」等 coding 宽泛词

### Step 6: 测试交付 · Test & Deliver
- **动作**：写解析单测 + 触发单测 + 冒烟测试 → 跑全量回归 → 交付说明
- **输入**：Step 4/5 的产物 + tests/ 目录
- **输出**：测试通过 + 交付说明（触发词/适用场景/与其他 Flow 的关系）
- **检查点**：新增测试 PASS + 全量回归无新增失败。 ✅
- **完成** ✅
- **异常**：
  - 测试失败 → 修测试或回退步骤修正
  - 全量回归有新增失败 → 检查是否规则顺序影响了其他 Flow

<!-- PROCESS_STEPS_END -->

## 常见陷阱 · Common pitfalls
- **跳过试验直接写模板** — 想法没验证就固化，返工成本高。先手动 Phase/Task 试验
- **触发词与 coding-flow 撞车** — 「创建流程」「新增 flow」会双命中 → 反问用户。用「新建流程」「流程固化」等专属词
- **契约字段缺** — process_contract 六字段（generates_flow/steps_embed_mode/tools_required/min_steps/edit_permission）缺一不可
- **PROCESS_STEPS 格式错** — 必须 `### Step N:` 头 + `**动作**/**输入**/**输出**/**检查点**` 字段，否则 parse 失败
- **只写模板不注册** — 忘加 flow_enforcer 规则，流程永远不触发

## 改进历史 · Changelog
- v1.0.0: 初始版本（2026-08-23）
