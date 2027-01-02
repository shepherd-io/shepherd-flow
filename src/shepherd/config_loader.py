"""配置加载器 — 内置默认 + 三层合并 + 继承解析 + 环境变量覆盖。

层级（v2 · defaults.yaml 收敛进代码）:
  Layer 0: DEFAULT_CONFIG                     (代码内置默认 · code-embedded defaults)
  Layer 1: ~/.shepherd/defaults.yaml          (可选文件覆盖 · 兼容旧实例，不存在则跳过)
  Layer 2: ~/.shepherd/shared.yaml            (实例共享配置)
  Layer 3: ~/.shepherd/profiles/<id>/profile.yaml   (Profile 覆盖)
  Layer 4: SHEPHERD_OVERRIDE_* 环境变量        (运行时覆盖)

两层 API：
  · ``load_profile_config()``               —— 只要合并结果（签名与行为不变）
  · ``load_profile_config_with_origin()``   —— 额外返回每个键**来自哪一层**
    （``origin``），供 ``get`` 回答「生效值 / 来源 / 被谁覆盖」。

L4 环境变量语法（设计评审 D2 · ``docs/design/configuration.md`` §2.1）:
  · 新写法 ``__`` 分隔路径：``SHEPHERD_OVERRIDE_MODEL__CONTEXT_LENGTH``
  · 旧写法按 ``path.replace(".", "_").upper()`` 生成的**精确别名**匹配（不做 split）
  · 未命中 ⇒ **硬失败**（``EnvOverrideError``），打印最近似的 3 个候选名 ——
    静默丢弃正是本次事故的根因，不能再降级成告警。

开源红线（oss-commit-redline）：DEFAULT_CONFIG 随开源仓库分发，禁止含内部信息 —
- 路径一律用 SHEPHERD_HOME / SHEPHERD_WORKSPACE 语义，不硬编码 /home/... 等主机路径
- 不出现任何实例 profile 名 / 内部羊名
- workspace.path 不设内置默认：由 shared.yaml / profile.yaml 显式提供，
  或运行时经 paths.get_workspace_path() 解析（SHEPHERD_WORKSPACE 环境变量可覆盖）
- workspace.mode 有内置默认（team）：它是**布局模式**，不是主机路径

Design: docs/architecture.md
"""

from __future__ import annotations

import os
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

import yaml

from .config_schema import (
    CONFIG_SCHEMA,
    ENV_OVERRIDE_PREFIX,
    KeySpec,
    build_env_index,
    env_var_name,
    matches_type,
)
from .paths import get_shepherd_home

# ── 代码内置默认配置 ──────────────────────────────────────────
# 来源：原 ~/.shepherd/defaults.yaml（实例文件已于配置治理时删除）。
# 所有 Profile 未显式配置（shared/profile 层）时使用这些默认值。
# DEFAULT_CONFIG: 原 defaults.yaml 全文，剔除内部绝对路径 workspace.path。
DEFAULT_CONFIG: dict = {
    # ── 提供商注册表 ──
    # 声明所有可用的 API provider，profile 用 provider 字段引用
    "providers": {
        "deepseek": {
            "type": "anthropic",
            "base_url": "https://api.deepseek.com/anthropic",
            "api_key_env": "SHEPHERD_API_KEY",
        },
        "doubao": {
            "type": "openai_chat",
            "base_url": "https://ark.cn-beijing.volces.com/api/v3",
            "api_key_env": "DOUBAO_API_KEY",
        },
    },
    # ── 模型默认值 ──
    # base_url 由 providers 注册表提供，内置默认不硬编码；
    # profile 如需覆盖，在 profile.yaml 中显式设置 model.base_url
    "model": {
        "provider": "deepseek",
        # ── 上下文窗口 · Context window ──
        # 🔴 窗口是**模型属性**，不是全局默认值：历史上这里是 131072，等于用一只
        #    智能体的窗口套所有智能体 —— 换模型就错，而且错得没有声音。
        #    ``None`` = 未声明 ⇒ 交给解析器（context/window.py）：
        #    显式声明 → 名单 model_catalog → 族表（最长前缀）→ 256_000 + 一次性告警。
        #    设计：docs/design/configuration.md §2.3
        "context_length": None,
        # 窗口是否已被人工核验（true ⇒ 压掉「未知模型 / 超出已知窗口」的提示，但留痕）。
        # 缺省不写（optional）：只有人显式声明过窗口时才值得勾这一笔。
        # 推理强度 · Reasoning effort（provider 支持时生效）
        "reasoning_effort": "medium",
        # ── 输出预算（单次调用的 max_tokens）· Output budget per call ──
        # 🔴 默认值 = 历史硬编码值（4096）⇒ **默认行为逐字不变**，向后兼容。
        #    存在的理由：上下文可以很大（如 512K），但输出预算若被**思考**吃满，
        #    答案区就会是空的（实测：某次会话连续两轮 out=4096 + content 为空，
        #    被误报成「模型返回为空」）。需要更长的输出时在 profile.yaml 显式
        #    写大（如 `model.max_tokens: 8192`）—— 提高预算 = 单次调用更贵，
        #    所以**不**改默认值（设计：llm-empty-response-truncation-v1）。
        "max_tokens": 4096,
        # ── 思考预算（Anthropic 风格显式声明）· Explicit thinking budget ──
        # null / 缺省 ⇒ 请求里**不出现**思考参数（默认行为逐字不变）。
        # 声明后受约束「思考预算 < 输出预算」—— 思考与正文共享同一个输出上限，
        # 违反会在**配置期**早响（不发请求），见 docs/contracts/adapter-contract.md §7.2 ③。
        "thinking_budget": None,
        # ── 上游错误重试预算 · Upstream retry budget（docs/design/llm-upstream-retry.md）──
        # 额外重试次数（不含首次尝试）：0 = 完全不重试（行为与改动前一致）。
        "max_retries": 3,
        # 指数退避：min(retry_max_delay, retry_base_delay * 2**attempt) + jitter。
        "retry_base_delay": 2.0,
        "retry_max_delay": 60.0,
        # 单次 HTTP 请求超时秒数（超时视为可重试的上游错误）。
        "timeout": 60.0,
        # api_key_env 不设默认值，每个 Profile 必须显式配置
        # 模型 fallback 链（#80 b 部分）：同一 provider / endpoint / api_key 下的
        # 候选模型 id 列表（不是 provider fallback）。主模型可重试错误耗尽重试
        # 预算后按序尝试，每个只做一次初始尝试；空 / 缺省 ⇒ 行为与改动前一致
        # （docs/design/llm-upstream-retry.md）。providers/model_catalog.py 也读它
        # 作为模型菜单的候选来源。
        "fallback": [],
    },
    # ── 工作区 · Workspace ──
    # 布局模式（**实例级**：shared.yaml / defaults.yaml 覆盖，见 docs/design/configuration.md §3.1）
    #   team（默认）—— 单团队模式：所有智能体落在同一个团队根
    #                  $SHEPHERD_HOME/workspaces/team（团队知识库 …/team/knowledge）
    #   solo        —— 单人安装：仍按 profile 分目录 $SHEPHERD_HOME/workspaces/<profile>
    # 🔴 只声明 mode（默认值唯一真源）：workspace.path **不设内置默认**
    #    （历史实例的绝对路径不进开源仓库；需要时由 shared/profile 提供）
    "workspace": {
        "mode": "team",
        # ── 临时区生命周期 · Scratch lifecycle（docs/design/workspace-scratch-lifecycle.md）
        # scratch 里的东西默认 24 小时过期 ⇒ 先进隔离区（不直接删）；隔离再 7 天才删。
        # handoff 是「交给下一个智能体」的产物，给 7 天。知识库（knowledge/）永不自动清理。
        "scratch_ttl_hours": 24,
        "handoff_ttl_days": 7,
        "quarantine_ttl_days": 7,
        # 完成闸门：临时区有未处置文件时拒绝静默完成（story_flow complete / 看板完成）。
        # 关掉 = 接受「模型可能忘记整理」这个风险（默认开）。
        "scratch_gate": True,
    },
    # ── 运行时默认值 ──
    "runtime": {
        # 单会话最大轮次 · Max reasoning turns per session.
        # 20 → 60（2026-09）：原值 20 是**测试期刻意压低**的，目的是控制 token 成本；
        # 实测发现 20 步对稍长的任务偏低——执行到一半就因轮次耗尽被切断。
        # 60 → 120（2026-12）：异常出口复盘（GitHub #17）实测「160 次工具调用烧穿
        # 60 轮」，正常长任务被预算切断的比例偏高。放宽到 120，与「一次性可跑完一个
        # 交付单元」的真实任务长度匹配；硬闸仍在校验上限 MAX_TURNS_MAX（200）之内。
        # 本层保证始终提供该值（Profile 未显式配置时继承），Profile 级
        # runtime.max_turns 优先级更高（三层合并：profile > shared > defaults）。
        "max_turns": 120,
        # ── 输出截断后的续写次数上限 · Continuations after an output-cap cutoff ──
        # 场景：`finish_reason=length`（输出预算被思考吃满、答案区为空）。此时
        # **原样重试必然再犯**（同样的上下文、同样的预算），正确处置是附一条
        # 「请直接给结论」的框架消息再调一次 —— 次数上限 1（再多只是更贵地
        # 重复同一件事）。`0` = 关闭续写（截断即判空）。
        # 设计：llm-empty-response-truncation-v1（D3 截断分流）
        "length_continuation_max": 1,
        # ── 预留收尾轮 · Reserved close-out turns ─────────────────────────────
        # 轮次预算的最后 N 轮**不再给工具**（省略 `tools` 字段，provider 侧最安全），
        # 强制模型产出文本 —— 否则最后一轮常常还在调工具，交回来的是空字符串或
        # 中途叙述，投递层只能拿中间态当最终回复（GitHub #17 的机制来源）。
        # `0` = 关闭预留（行为与改动前逐字一致）。
        # 设计：docs/design/core-loop.md §十一「轮次预算与异常出口」
        "closeout_turns": 1,
        # ── 单条工具结果进入 messages 的字符上限 · Per-tool_result char cap ──
        # 任何工具返回超大文本时，agent loop 在把结果拼进下一轮 LLM messages
        # 之前施加的框架级兜底上限：保头 + 保尾，中间插入可机读的截断标记。
        # 默认 65536 字符（约 16K token），防止单个 tool_result（例如超大的
        # workspace check 输出）把下一轮 LLM 调用打成 API 400。
        "tool_result_max_chars": 65536,
        # ── 并行工具组滚动池上限 · Rolling pool cap for a parallel tool group ──
        # 同一 assistant 消息里**连续的**并发安全调用组成并行组（见
        # docs/design/tool-call-scheduling.md）；本值是组内同时在途调用数上限。
        # `1` = 全部串行（与调度器落地前的行为逐字一致）。独占调用永远是
        # 单例组/顺序屏障，不受本值影响。
        "max_parallel_tool_calls": 4,
        "gateway_timeout": 600,
        "streaming": True,
        "clarify_timeout": 300,
        "temperature": None,       # null = 使用模型默认值
        # 收到消息回执策略（Typing reaction + ✅ 完成前缀 + 文本降级）
        # 心跳（⏳ 处理中… N 分钟）保持现状（180s 固定），未设开关键
        "ack": {
            "mode": "reaction",        # reaction | text | none（默认 reaction）
            "text_fallback": True,     # reaction 失败/平台不支持 → 「⏳ 处理中...」文本兜底
            "done_prefix": True,       # 最终回复开头加 ✅（平台无关，代码层注入）
        },
    },
    # ── 能力默认值 ──
    "capabilities": {
        "toolsets": ["file", "terminal", "web", "messaging"],
        # ── 工具可见性：减法 · Tool visibility: subtract ────────────────────
        # 语义：**默认全部可见**（含新加的工具），名单里的名字被**切掉** ——
        # schema 不出现、硬调返回 unknown tool guidance，见
        # ``core/loop.py::_apply_tool_visibility``。
        # 🔴 为什么是黑名单为主：白名单是**排除式快照** —— 写下的那天起就不再收录
        #    新工具（实测一份 15 条的旧白名单把后加的 ``session_search`` 永久挡在
        #    外面，不是有人决定不给它，是清单写的那天它还不存在）。黑名单的维护
        #    成本是「发现问题再拿掉」，与工具增长的方向一致。
        # 清单只能**切掉**：列了不存在的名字只是不生效（warning，不崩）。
        "disabled_tools": [],
        # ── 工具可见性：加法 · Tool visibility: add ────────────────────────
        # 两条用途（都是「显式点名才给」，缺省什么都不加）：
        #   ① 打开**默认隐藏**的 dangerous 工具（全部动作都是 dangerous 的工具，
        #      如 ``story_delete`` / ``issue_delete`` —— 见 tool_policy.default_hidden）
        #   ② 点名装上**条件工具**（``write_doc`` 这类只该属于某个职责的通道）
        # 🔴 与 ``disabled_tools`` 冲突（同一个名字两边都写）⇒ validate 报 error：
        #    「既是禁又是许」没有合理语义，必须选一个。
        "enabled_tools": [],
        # ── 工具白名单（DEPRECATED）· Tool allowlist (deprecated) ──────────
        # ⚠️ **已弃用**：仍按旧语义生效（缺省 / 空 = 不限制；非空 = 白名单，
        #    未列名 = 不可见），但它是排除式快照，写了就不再收录新工具。
        #    validate 对「写了本键」出 info 并给出换算式：把被裁掉的名字搬进
        #    ``disabled_tools``、把默认隐藏但确实要用的（含条件工具）搬进
        #    ``enabled_tools``，然后删掉本键。**不得静默改语义** —— 写了它仍是白名单。
        # 消费方仍是 ``core/loop.py::_apply_tool_visibility``（白名单模式优先）。
        "allowed_tools": [],
        # ── 自有长期记忆写入通道（灰度）· Self-authored long-term memory ──
        # 开 ⇒ 本 Profile 装上 ``remember`` 工具（写 ``scope='agent'`` 的长期记忆，
        #      归属 = 本 Profile，锁衰减，不进共享层）。
        # 关（缺省）⇒ 工具面与接线前**逐字相同**：没有哪个实例会因为代码落地而
        #      凭空多出一个写记忆的入口 —— 这是**上线保险**，不是可选项的堆砌。
        # 灰度口径：先给一个实例开，跑稳再全量（docs/design/memory-write-channel.md §4.2）。
        # 消费方：``core/loop.py::_register_opt_in_tools``（装配注册表时读）。
        "remember": False,
        # ── 跨 profile 只读会话检索的可见范围 · Cross-profile session search ──
        # 名单：本 Profile 的 ``session_search`` 工具**额外**可以查哪些 profile。
        # 缺省 ``[]`` ⇒ 只能查自己（默认最小）；列出的名字才放行，不支持通配符。
        # 为什么不是「能不能用」的布尔开关：查自己这件事对每个成员都该有
        # （定时巡检型成员的基本读面），收窄的是**范围**，不是**有无**。
        # 消费方：``core/loop.py::_register_session_search``（装配注册表时读，
        # 结果闭包持有 —— 模型改不了自己的可见范围）。
        "session_search_allow": [],
        "skills_dirs": ["skills/"],
        "preload_skills": [],
        # ── 能力域声明 · Capability domains（docs/design/profile-registry.md §5.4）──
        # 本 Profile 声明自己「会什么」的域名清单（``list[str]``）。
        # 缺省 ``[]`` = **无声明** —— 不是「全部能力」。
        # 真源是 ``profiles/<id>/profile.yaml`` 里的这份声明；派生索引
        # ``memory.db::profile_registry.capability_domains`` 只是它的投影。
        # 消费方：``perception/capability_matrix.py::_build_from_declarations``
        # （每次 build 经 ``load_config_value`` 现读 ⇒ 生效时机 live）。
        "capability_domains": [],
    },
    # ── 部署默认值 ──
    "deployment": {
        "gateway_mode": "shared",
        "platforms": ["feishu"],
        # 默认开启 · enabled by default
        # 定时是"智能体自主性"的最小形态；默认关造成的是「不可发现的缺失」——
        # 用户不知道自己缺这个功能，就不会去开，功能等于不存在（实证：默认关期间
        # 系统任务过期 25 天未运行、memory.db 从未备份，无人察觉）。
        # 不需要整套调度能力的用户显式设 false 即可（关得掉，见 start_cron_scheduler）。
        # Design: docs/design/scheduling.md §十二 决策表
        "cron_enabled": True,
        # ── 子智能体 worker · Subagent worker（docs/design/agent-branches.md §20）──
        # 默认开后（与 cron_enabled 同一决策口径：默认关 = 不可发现的缺失）：
        # gateway 进程内的后台 worker 消费 kind=subagent 的 queued run；
        # 并发默认 3 = 「同一父 run 最多 3 个活跃子 run」的同一数字。
        "subagent_worker": {
            "enabled": True,
            "max_concurrent": 3,
        },
        # ── 事件自动化 runner · Event automation runner（0.7.0 · #432 M2）──
        # 默认开后（与 cron_enabled 同一决策口径）：gateway 进程内的守护线程按
        # domain_events 游标消费规则（docs/design/event-automation.md §3.4）。
        # mode=standalone ⇒ 网关**不**起内嵌线程，由 `shepherd automation run` 常驻
        # 进程消费；两个入口共用同一核心与同一个租约名（automation_runner_lease）。
        # 不需要自动化能力的部署显式设 enabled=false 即可（关得掉）。
        "automation": {
            "enabled": True,
            "mode": "embedded",
            "poll_interval": 2.0,
            "batch_size": 100,
        },
        # ── knock 消费 · Knock consumer（docs/contracts/a2a-contract.md）──
        # gateway 进程内的 knock 轮询线程：缺省开、30s；enabled=false ⇒ 不起线程。
        "knock": {
            "enabled": True,
            "poll_interval": 30,
        },
        # ── wake 订阅宿主侧消费 · Wake subscription consumer（docs/design/gateway.md §8.6）──
        # 独立于 knock：knock.enabled=false 不连带关闭 wake 订阅消费（docs/design/wake-host §7）。
        # gateway 进程内的 wake 订阅轮询线程：缺省开、30s；每次唤醒后按订阅冷却 60s；
        # 一次合并唤醒最多带 20 条 id-only 事件。
        "wake_subscriptions": {
            "enabled": True,
            "poll_interval": 30,
            "cooldown": 60,
            "max_batch": 20,
        },
        # ── 学习复盘 · Learning review（docs/design/learning-loop.md §6）──
        # 默认值**只写在这里**（单一真源）。团队复盘（scope=team）是同一 review
        # 执行体的第二个作用域：按天在 controller profile 上执行；缺省关闭 ⇒
        # 回到既有 personal-only 路径（逐字不变）。
        "learning_review": {
            "enabled": True,
            "inject_insights": True,
            "inject_top_n": 3,
            "new_session_threshold": 3,
            "team": {
                "enabled": False,
                "controller_profile": "",
                "interval_hours": 24,
                "min_evidence": 2,
            },
            # 证据化学习决策（#134 · M5 · §9.3 五键）—— 缺省关：关 ⇒ 现有路径逐字不变。
            # 消费方：learning/evidence_wiring.py（经 load_feature_flag /
            # load_config_value **每次现读** ⇒ 开关 live 生效）。
            "evidence": {
                "enabled": False,
                "max_suggestions_per_tick": 3,
                "min_observations": 2,
                "provisional_ttl_days": 30,
                "recheck_default_days": 30,
            },
        },
    },
    # ── 上下文默认值 ──
    # 压缩键（target_ratio 已于 #616 退役）是**唯一真源**（消费方：gateway/run_feishu.py、plugins/platforms/web/runner.py
    # 导入期读 ⇒ reload: startup）。设计：docs/design/configuration.md §2.3
    "context": {
        "compression": {
            # 关 ⇒ **完全不压缩**（不是「换个阈值」）：上下文溢出风险由部署侧承担。
            # 默认开 = 与接线前行为一致（历史上压缩恒开）。
            "enabled": True,
            # 声明阈值（缺省 0.70）；窗口 ≤512K（512000）时生效阈值 raise-only 上调到 0.70（#617）。
            "threshold": 0.70,
            # 压缩后保留的近期尾部比例 —— 已退役（#616，无任何效果，ignored）。
            # 默认值保留只为存量配置的合并形态稳定；请删掉这个键。
            "target_ratio": 0.20,
            "protect_last_n": 20,
            # 显式 opt-in：true ⇒ 需要 reasoning replay 的模型族（DeepSeek V4.1 /
            # GPT-6.x）跳过破坏性历史压缩（保护 reasoning 项 / prefix cache）。
            # 默认 false = 压缩是标配，模型族不改变默认；显式 enabled: true 优先。
            "preserve_reasoning_history": False,
        },
        "prompt_caching": {
            "enabled": True,
            "cache_ttl": "5m",
        },
    },
    # ── 记忆 · Memory ──
    # 刻印（从会话推出事实记忆 / 技能候选）的配置块。
    # 🔴 默认值**只写在这里**（单一真源）—— 消费方
    #    ``gateway/imprint_async.py::imprint_config`` 直接读本处，
    #    代码里不另抄一份数字（模块常量由本处派生）。
    # 开关命名遵循「功能开关规范」：``<域>.<功能>.enabled``
    #    ⇒ ``memory.imprint.enabled`` / ``memory.imprint.skill_candidates``。
    # 覆盖层级：实例层（shared.yaml / 环境变量 SHEPHERD_OVERRIDE_*）→ Profile 层。
    "memory": {
        "imprint": {
            # ── 刻印异步化 · Imprint asynchrony（上线保险）──
            # 开（默认）⇒ 整段刻印经派发器：**宽限期内**跑完按原样交回结果
            #   （回执时序与接线前一致）；超出 ⇒ 转后台继续跑，会话这一段立即返回。
            # 关 ⇒ **完全回到接线前**：会话路径上同步 ``await``
            #   （异常语义同前，由调用方既有的 try/except 处理）。
            # 🔴 关闭语义 = 不用「等刻印」的方式跑 —— 而**不是**关掉刻印本身
            #    （生长不可关：记忆照常产出）。
            "enabled": True,
            # ── 刻印出口 B · Imprint exit B（技能候选）──
            # 开（默认）⇒ 一次读会话产**两个出口**：出口 A 事实记忆（既有路径）
            #   ＋ 出口 B **技能候选**（只入候选队列，**不建技能**）。
            # 关 ⇒ 只产出口 A；事实记忆的写入 / 去重行为与关前**逐字相同**。
            "skill_candidates": True,
            # ── A2A 回合刻印 · Imprint on agent-to-agent turns（issue #108）──
            # 关（默认）⇒ 牧笛入站 / 对端是智能体的回合**不刻印**（出口 A 事实
            #   记忆 ＋ 出口 B 技能候选都不跑，也不发「💾 记住 N 条」回执）——
            #   那是别的智能体的请求 / 摘要，不属于本 profile 的长期记忆。
            # 开 ⇒ 恢复接线前行为（A2A 回合照常刻印，可用于灰度验证）。
            # 人类回合（飞书等）不受本开关影响。
            # 消费方：``gateway/core.py::_finalize_profile_session`` →
            #   ``imprint_async.imprint_on_a2a_enabled``（每次经
            #   ``load_feature_flag`` 读 ⇒ 改配置即时生效）。
            "on_a2a": False,
            # ── 抽取模型 · Extraction model（可选，默认不变）──
            # 空串 = 不指定 ⇒ 与主模型同源（**默认行为保持现状**，不强制切换）。
            # 抽取是**结构化任务**（``predicate | object | category | confidence``），
            # 不需要强模型 ⇒ 可指向更便宜的模型。
            "model": "",
            # 模式门槛：**跨几次独立会话**重复出现才算模式。
            # ⚠️ 聚合提炼不在刻印路径上 —— 它留在复盘（见
            #    ``docs/design/learning-loop.md``）。
            "min_sessions": 3,
            # 候选阈值：低于此置信度的候选不入队（宁缺毋滥）。
            "min_confidence": 0.6,
            # 单次刻印最多产几条候选（限流；不是质量门）。
            "max_candidates": 3,
            # 异步化的两个时间常数（秒）：
            #   grace   = **同步等待上限**（超出即转后台）—— 不是「等刻印跑完」
            #   timeout = 后台任务的硬超时（超出 ⇒ 取消 + 静默降级）
            "grace_seconds": 0.25,
            "timeout_seconds": 60.0,
        },
        # ── 记忆注入数量 · Memory injection limits ──
        # 注入块四段 + 群聊感知两段的条数上限（docs/design/memory-write-channel.md §5.1）。
        # 🔴 默认值**只写在这里**（单一真源）—— 注入器（context/injector.py、
        #    context/group_aware.py）经 context/injection_config.py 读取，
        #    代码里不另抄一份数字；``own_long_term`` = 8 与设计文档 §5.1 一致。
        # 覆盖层级：实例层（~/.shepherd/shared.yaml 的 memory.injection.*）→
        #    Profile 层（profile.yaml 同路径）→ L4 环境变量。
        # 消费方：context/injection_config.py::resolve_injection_limits（三个构造点
        #    在进程启动期解析一次后交给 ContextBuilder）。
        "injection": {
            "short_term": 3,
            "decay": 3,
            "shared_long_term": 5,
            "own_long_term": 8,
            "group_user": 3,
            "group_agent": 3,
        },
        # ── 事实关键词双通道 · Fact keywords dual channel（0.9.0 M2）──
        # 依据：docs/design/memory-retrieval-governance.md §二·补 / §7.8。
        # 观察层（memory_keyword_candidates）与显式确认（remember keywords / fact_store
        # keywords）共用这一组上限：
        #   · auto_promote_after：同一候选词要被刻印看到多少次才转正进 memories.keywords
        #     （默认 2 —— 一次出现的词会污染检索，观察两遍再收）；
        #   · max：一条记忆最多几个已确认关键词（默认 12，显式 hard cap 与自动转正共用）。
        # 🔴 默认值**只写在这里**（单一真源）—— 消费方 memory_backend 经
        #    keyword_policy_defaults() 取、MemoryGate.from_profile_config 读 profile 合并值。
        "keywords": {
            "auto_promote_after": 2,
            "max": 12,
        },
        # ── 用户画像 · User profile（#537 M1）──
        # 依据：docs/design/session-and-memory.md §4.8。
        # 周整理（MemoryCurator）在记忆整理之后跑一个画像阶段：为「本周有变化的
        #   (user_id, agent_profile)」重建画像（ProfileBuilder 读该 user × 该 profile
        #   的 scope='user' 记忆 → LLM 归纳 → upsert user_profiles），再按同一 user
        #   做 shared 升级 / 90 天降级（ProfileCurator）。
        # 消费方：memory/curator.py::_run_profile_stage 每轮经 load_feature_flag /
        #   load_config_value 读 ⇒ 改配置即时生效（不重启）。
        "profile": {
            # 总开关（默认开）。关 ⇒ 周整理不跑画像阶段；注入读路径与既有数据不变。
            "enabled": True,
            # 每轮周整理里 (user_id, agent_profile) 的 LLM 归纳调用上限（成本护栏）：
            # 0 = 不调用；默认 3 ⇒ 每轮最多 3 个 user×profile 调 LLM。
            "max_llm_calls": 3,
        },
        # ── 记忆压缩 · Memory compaction（#538-a · 0.9.0 M6）──
        # 依据：docs/design/memory-retrieval-governance.md §3.5 / §7.11。
        # 周整理第 8 步（画像阶段之后）：把短期 / 衰减观测按
        #   (agent_profile, scope, user_id, predicate 根段, category) 簇归纳成
        #   tier='long_term' + category='pattern' + source='curator' +
        #   predicate='pattern.<category>.<root>' 的长期行（幂等、不删源行、不覆盖 gate 行）。
        # 消费方：memory/curator.py::_run_compaction_stage 每轮经 load_feature_flag /
        #   load_config_value 读 ⇒ 改配置即时生效（不重启）。
        "compaction": {
            # 总开关（默认**关**，灰度）：关 ⇒ 周整理与 0.8.3 逐字一致
            "enabled": False,
            # 一簇至少几条观测才生成 pattern（且至少 2 个不同 object）
            "min_observations": 3,
            # 只看最近 N 天内更新过的观测（MAX(updated_at, created_at)）
            "window_days": 28,
        },
        # ── 记忆过期 · Memory expiration（#538-b · 0.9.0 M7）──
        # 依据：docs/design/memory-retrieval-governance.md §3.5 / §7.13。
        # 周整理第 0 步（放最前）：扫 status='active' AND expires_at IS NOT NULL
        #   AND expires_at <= now → 逐条 archive_to_external(reason='expired')
        #   （副本进 memory_archive，不物理删除；不追溯旧行、不按 tier 推算）。
        # 消费方：memory/curator.py::_run_expiration_stage 每轮经 load_feature_flag 读
        #   ⇒ 改配置即时生效（不重启）。
        "expiration": {
            # 总开关（默认**开**：sweep 只处理显式 expires_at 的行，无值行行为不变）
            "enabled": True,
        },
        # ── 逐轮事实预取 · Per-turn fact prefetch（0.9.0 M5 · #534 P4）──
        # 依据：docs/design/memory-retrieval-governance.md §2.5.2（硬约束）· §7.12（落地）
        #       + 设计《0.9.0 · 自动事实召回（per-turn prefetch）》§四。
        # 每轮用户消息进入后、ContextAssembler.assemble() 前做一次有界 FTS 预取，
        # 结果作为独立块追加在 Zone 3（易变区），不写回 history。
        #   · enabled：默认开（2026-12-31 拍板；按 profile 可关）；关 ⇒ 组装结果
        #     与 0.8.3 逐字节一致（无空标题、无额外分隔）。
        #   · limit：单轮最多注入条数（硬上限，默认 5）。
        #   · max_tokens：整块 token 预算（默认 500；超预算直接停止加入，不截半句）。
        #   · min_trust：候选最低 trust_score（默认 0.3）。
        #   · repeat_suppress_turns：同 session 最近多少轮已注入的 id 不再重复
        #     （默认 6；进程内 LRU，重启重置，不新增表）。
        # 消费方：memory/prefetch.py::resolve_prefetch_settings —— 每轮经
        #   load_feature_flag / load_config_value 现读 ⇒ 改配置即时生效（不重启）。
        "prefetch": {
            "enabled": True,
            "limit": 5,
            "max_tokens": 500,
            "min_trust": 0.3,
            "repeat_suppress_turns": 6,
        },
    },
    # ── 业务线成长闭环 · Business-line growth loop ──
    # 归因分析器（采集 → 归因 → 建议 → 人工确认 → 回写 → 验证 的第 ②③⑥ 步）。
    # 依据：docs/design/business-line.md §6.5（归因与建议）/ §6.6（回写、验证与置信档）
    #       / §6.8（运行位置与开关）。
    # 🔴 三条纪律：
    #   ① **只出建议** —— 回写必须人工确认（analyzer 自己不得改定义）；
    #   ② **采集与分析解耦** —— 关掉分析器，采集照常（不丢语料）；
    #   ③ **指定执行者** —— 默认框架的编排智能体（主智能体）；Hermes 侧不接这条路径。
    # 消费方：``learning/business_line_analyzer.py::analyzer_should_run(running_agent)``
    "business_line": {
        "analyzer": {
            # 总开关（上线保险）。关 ⇒ 分析停摆，采集与命中路径**逐字不变**。
            "enabled": True,
            # 执行者：只有**正是这个智能体**在跑时才生效（默认主智能体）。
            "agent": "muyangren",
            # 阈值门：样本数低于此值一律不出建议（少样本 ⇒ 结论不可信）。
            "min_samples": 3,
        },
    },
    # ── 项目知识库灰度 · Project-KB rollout（上线保险 · 默认全关）──
    # 依据：docs/design/kb-rollout-canary.md（四个 flag + 指标 + 单群灰度）。
    # 🔴 这三个键与 ``gateway.topic_sync.enabled`` 一起构成「项目归属 + 知识库」
    #    这一批的上线开关；**默认 false**：代码落地 ≠ 行为落地，没显式打开时
    #    会话键 / 知识库访问 / 收件箱整理与接线前逐字一致。
    # 关闭语义：见 ``rollout.py`` 模块头（关 = 回到接线前，不写 / 不检索 / 不整理）。
    # 消费方：``src/shepherd/rollout.py``（唯一读取点，读不到 ⇒ 关 + 留痕）。
    "projects": {
        # 项目绑定与会话键（群话题会话键 = 智能体 × 项目 × 话题）。
        # 关 ⇒ ``gateway/core.py`` 不把项目域带进会话键（回落 per-user）。
        "enabled": False,
    },
    "knowledge": {
        # 知识库脚手架与检索（受门禁入口：rollout.scaffold_knowledge /
        # rollout.search_knowledge）。关 ⇒ 不建目录、不调用检索器。
        "enabled": False,
    },
    # ── 项目知识库整理者 · Project KB curator ──
    # 依据：docs/design/project-kb-inbox-curator.md（整理者 = 独立角色，不兜底）。
    # 🔴 框架默认 ``null``：没有整理者时候选知识**只进不出**（inbox 积压可见）——
    #    拿「回答者」或主智能体顶上，等于让没有被指派的人改写正式知识区。
    # 解析顺序：项目角色 ``curator``（project_agent_roles）→ 本键。
    # 消费方：``knowledge/curator.py::resolve_curator_agent``
    "curator": {
        "agent": None,
        # 收件箱整理总开关（受门禁入口：``rollout.curate_knowledge``）。
        # 关 ⇒ 一轮都不跑（收件箱只进不出，积压可见）。
        # ⚠️ 与 ``curator.agent`` **独立**：有整理者 + 开关关 ⇒ 仍不整理；
        #    开关开 + 没有整理者 ⇒ 跑一轮但 ``skipped_reason=no_curator``（零写入）。
        "enabled": False,
    },
    # ── 安全默认值 ──
    # 🔴 §13.2 裁定 3（2026-09-17）：未绑定 Project ⇒ **不做范围限制**（撤掉 workspace 默认范围）。
    #    这里曾有一个「工作区绑定」开关的默认值 —— **已删**：它全仓**零消费点**
    #    （只有定义、没有读取方），留着会让后人误以为「工作区是一道边界」；
    #    真正的边界只有 SelfGuard（保护目录 / 保护文件）那一层。
    #    ⚠️ 不要加回来：无消费点的开关 = 谎报安全。
    "security": {
        "approval_mode": "smart",
        "tool_safety_level": "standard",
        "dangerous_tools_require_approval": True,
        "command_allowlist": [],
    },
    # ── Agent 行为默认值 ──
    # 工具调用强制规则注入 · Tool-Use enforcement injection
    # auto:   自动检测模型族注入（GPT/Gemini/DeepSeek → 注入，Claude → 跳过）
    # always: 所有模型强制注入
    # never:  所有模型不注入
    # ["gpt", "deepseek"]: 仅匹配的模型注入
    "agent": {
        "tool_use_enforcement": "auto",
    },
    # ── 分身（具现）并发额度 · Avatar incarnation quotas ──
    # 🔴 上限**不是**拍脑袋的产物 —— 它是公理「单上下文单线程」在资源维度上的
    #    必然推论；**拍脑袋的只是「那个数字」**。因此数字必须是**可调项**：
    #    这里是唯一的内置默认源，实例层（shared.yaml / defaults.yaml）与
    #    Profile 层（profiles/<id>/profile.yaml）都可覆盖，**代码里不得再抄一份**。
    # 覆盖层级：flow.avatar.max_active_per_agent / max_suspended 走「实例 → Profile」；
    #          max_active_global 是**全局**语义，只在实例层生效（单本体不得改写全局）。
    # 依据：设计文档「本体身份与号数」附录 C.2 / C.3
    # ── 功能开关 · Feature flags（``<域>.<功能>.enabled``）──
    # 🔴 开关的**唯一**目的是「上线保险」：功能出问题时**一键退出**，
    #    而不必回退代码（回退本身是高风险动作）。
    #    默认值**只写在这里**（单一真源）—— 消费方一律经
    #    ``load_feature_flag()`` 读取，**代码里不得再抄一份默认值**。
    #    关闭语义 = **完全回到接线前**（不写表 / 不分配 / 不占额度 / 不发信号）。
    # 规范：设计文档「功能开关规范」§二（命名 / 默认 / 关闭语义 / 读取时机）
    "flow": {
        "avatar": {
            "max_active_per_agent": 3,   # 每本体**活跃**分身上限（挂起态不占）
            "max_active_global": 12,     # 全局活跃分身上限（跨本体合计，= 4 本体 × 3）
            "max_suspended": 20,         # 每本体**挂起**分身上限（另设，防无限堆积）
            # ── 唤醒源树三维上限 · Wake-tree limits（深度 / 宽度 / 轮次）──
            # 依据：设计文档「具现线程模型」§四（「唤醒源构成一棵树
            # = 溯源链 = 审计骨架」）+ v1.9 §三 **D6**（用户：需要上限，不然会被滥用）
            # 🔴 三个维度**互补**，缺一拦不住「无限委派 / 无限嵌套」：
            #    深度管链长（链式递归）｜宽度管扇出（一次唤醒几个）｜轮次管总量。
            # ⚠️ 与 C2 额度**行为不同**（别把两套搞混）：额度超限 = 排队不丢；
            #    树超限 = **明确拒绝 + 留证**（结构越界，再多资源也不该做）。
            # ⚠️ 只在**实例层**生效（不随 Profile 覆盖）—— 同 max_active_global 的理由：
            #    它是结构护栏，若某个 Profile 能改写，那个本体就等于给自己单方面
            #    放宽了递归上限（自我授权）。
            # 消费方：flow/avatar_wake.py 的 load_wake_tree_limits()（现读，不缓存）
            "max_wake_tree_depth": 5,
            "max_wake_tree_width": 5,
            "max_wake_tree_rounds": 25,
            # 分身（具现）治理总开关 · Master toggle for avatar governance.
            # 默认**开**：只有**显式** ``false`` 才关闭（缺失 / null ≠ 关闭）。
            "enabled": True,
            # ── 回注新增层总开关 · Handoff-layer toggle（上线保险）──
            # 关掉的对象 = 「分身结束 ⇒ 结论回注本体」这一整层（收件箱写入 +
            # 本体侧消费 + 出站登记的归属/署名列）——**全部**回到接线前：
            # 不写收件箱、不起消费线程、出站登记不带归属/署名。
            # 🔴 为什么必须能关：新增层是**旁路增强**，出问题时要能**一键退出**
            #    而不是回退代码（回退本身是高风险动作，见「功能开关规范」）。
            # ⚠️ 与 ``enabled``（治理总开关）**独立**：关它不影响具现/额度/队列。
            "handoff_enabled": True,
            # ── 接续落点回落链 · Continuation landing fallback（上线保险）──
            # 🔴 为什么需要：``deployment.feishu.allowed_users`` **未配**时，
            #    接续落点解析器（``gateway/run_feishu.py::_handoff_human_user``）
            #    永远取不到人类门牌号 ⇒ 接续 **100% 失败**（「上线即失效」）——
            #    那是**设计缺陷**，不是「让用户去配」。
            # 开（默认）⇒ 未配时**回落到** ``deployment.home_channel.feishu_chat_id``
            #    （会话级落点：接续目标是「会话」而不是「@某个 user」）；
            #    回落也不可用 ⇒ **告警**（绝不静默）。
            # 关 ⇒ 回到接线前：只认 ``allowed_users``，未配即告警（不接续）。
            # 消费方：``gateway/run_feishu.py::_handoff_landing``（现读，不缓存）
            "handoff_channel_fallback": True,
        },
        # ── 汇总模式（P2 · 设计 §L2）· Summary mode ──
        # 依据：设计文档「本体唤醒的意义 & Story 派发权」§L2（**用户已审定**）。
        #   判据：本体被唤醒 = **有结果要处理**（不是有活要干）
        #   ⇒ 唤醒本体的那一次 run 只做「收敛 / 汇报 / 决策下一步」，
        #     并**结构性收窄工具集**（不给：写盘 / 执行 / 派发 / 建 Story）。
        # 🔴 两个开关**各自独立**（设计 §九 第 8 条「三层各自可单独关闭」）：
        #    ① ``enabled``       总开关（关 ⇒ 不标记、不注入、不收窄）
        #    ② ``narrow_tools``  只关「工具集收窄」而**保留**上下文标记
        #       （软约束 / 硬约束分开试的对照通道）
        # 关闭语义 = **完全回到接线前**：``set_policy(None)`` ⇒ ``get_schemas()``
        #   与 ``execute()`` 逐字回到现状（工具集**逐字相同**）。
        # 消费方：``flow/summary_mode.py``（现读，不缓存）
        "summary_mode": {
            "enabled": True,
            "narrow_tools": True,
            # 🔴 回合**必须有明确的结束时刻**（P2.5 · 设计 §L2.7 第 ③ 条）：
            #    「N 秒无新消息 ⇒ 退出」防「永远待机」（本体被粘在被限制的状态里
            #    正是本次回声的机制之一）。阈值**可配**（数字可以拍，行为不能拍）。
            #    消费方：``flow/summary_mode.py::turn_timeout_seconds``（现读，不缓存）
            "turn_timeout_seconds": 300,
            # 🔴 被拒不得改道（设计 §「对外发送的边界」）：汇报回合内，绑在**对端通道**上的
            #    正文不得因为「本层投不出去」就**回落到 home channel** —— 那会把「给其他
            #    智能体的消息」变成「给人类的消息」（污染人类视图 ＋ 发送方误以为已送达）。
            #    消费方：``flow/summary_mode.py::reroute_blocked``（现读，不缓存）。
            #    关掉 ⇒ 回到接线前：汇报回合内同样允许回落（可单独摘除）。
            "block_home_reroute": True,
        },
        # ── Story 所有者模型（P0 · 设计 §L2.5）· Story owner model ──
        # 依据：设计文档「本体唤醒的意义 & Story 派发权」§L2.5（**用户已审定**）。
        #   ① 每条 Story 有且仅有一个所有者（**本体**，分身不得担任）
        #   ② 只有所有者可以调度（派发 / 拆解 / 推进）
        #   ③ 只有「本体」能创建新 Story / 开新会话
        #   ④ 所有者可转让，但**只由人类显式指定**触发
        # 🔴 三个开关**各自独立**（设计 §九 第 8 条「三层各自可单独关闭，回落现状」）：
        #    出问题时可只关坏掉的那一层，不必整体回退。
        # 关闭语义 = **完全回到接线前**：不登记 / 不判定 / 不拒绝 / 不写审计。
        "story": {
            # ① 所有者登记 + ③ 是否按所有者判定调度权
            "owner_model": True,
            # ② 分身（与其它智能体）**无创建权**：不得创建新 Story / 开新会话
            "creation_guard": True,
            # ④ 转让**仅人类显式指定**触发（关 ⇒ 回到「谁都能转」的接线前形态）
            "human_only_transfer": True,
            # ⑤ **Story 锚点存活时长**（秒）· Story-anchor TTL
            # 锚点 = 「这条对端的脉络」（回复时自动继承的 `story_id`）。
            # 🔴 两条清理路径**互补**（`tools/send_message`）：
            #   ① **Story 生命周期** —— 归档 / 关闭 ⇒ `forget_story_anchor`
            #      （唯一归档出口 `flow.db.archive_story` 调用）
            #   ② **TTL** —— 本项，读时判定（没人来清理时的兜底）
            # ⚠️ **单条消息的类型闭合**（入站 `deliver`/`done`）**一概不清锚点** ——
            #    「交付闭合」与「story 锚点」曾经焊在同一张表上：对端一交付，
            #    本方下一次派单就丢锚点（本卡缺陷 1）。
            "anchor_ttl_seconds": 604800,
        },
    },
    # ── 网关层（P0 · 设计 §L2.5 兜底）· Gateway-level guards ──
    "gateway": {
        # ── Issue 标识显示（框架事件）· Issue reference display ──
        # 用户裁定 2026-11-30：框架事件不再带「（框架事件）」后缀；
        # `需求 Xx` / `BUG Xx` 本身即判别标记。配置本模板后，事件里的
        # Issue 标识渲染为 Markdown 链接；留空 = 纯文本（默认）。
        # 模板必须包含 `{id}`（可另用 `{type}`：story / bug），且为 http(s)。
        # 环境变量 SHEPHERD_ISSUE_URL_TEMPLATE 优先（便于单实例覆盖）。
        # 消费方：gateway/issue_display.py
        "issue_url_template": "",
        # ── 工具输出的显示模式 · Tool-output display mode ──
        # 用户裁定（2026-12-01 · 设计 `ack-and-status.md` §2.13）：工具输出的
        # **两种显示形态**，开关本身就是它 —— **不新增群级开关、不新增 on/off**。
        #   txt（默认）：私聊把工具行攒进一条可编辑的「工具组」消息（现状逐字不变）；
        #               群聊受 ``gateway.chat.group.show_tool_progress`` 门禁。
        #   cot        ：私聊 / 群大厅开**一条飞书原生「思考过程」气泡**
        #               （``im/v1/message_cot``），工具事件写进去，不出文本组；
        #               群大厅**不受** show_tool_progress 限制（既定语义）。
        # 两种模式下**心跳**都沿用 ``show_tool_progress`` 门禁（cot 不放开它）。
        # 回滚 = 把本项改回 ``txt``（不需要回退代码）。
        # 2026-12-03：真机 smoke 全绿（主智能体 cot 模式实跑无异常），按原计划**单独
        #    一次提交**把默认从 ``txt`` 切到 ``cot`` —— 默认切换不与功能实现混在一起。
        # 消费方：``gateway/feishu_cot.py::mode()``（现读，不缓存）／
        #         ``gateway/status.py``（FeishuStatusReporter 按模式分流）
        "feishu": {
            "tool_display": {
                "mode": "cot",
            },
        },
        # ── 跨会话风暴熔断 · Cross-conversation storm fuse ──
        # 🔴 判据**不按**「单会话回合数」：每轮都开新 conv ⇒ 那个计数器每轮复位
        #    ⇒ 永远达不到上限（用户实测判定：那条防线在拦一个不会累积的量）。
        # 改按 **同一对智能体在时间窗内的新会话总数**（会累积、能熔断）。
        # 熔断后**停止处理这一对的消息**，直到**人工解除**（不自动过期）。
        # 关闭语义 = 回到接线前：不计数、不熔断、不拦截。
        "storm_fuse": {
            "enabled": True,
            # 时间窗（秒）· Sliding window size
            "window_seconds": 600,
            # 窗内新会话数**超过**这个值 ⇒ 熔断 + 告警（"10 分钟内 > 5 个"）
            "max_new_conversations": 5,
        },
        # ── 非本体消息卡片化（P2.6 · 设计 §L2.9）· Non-self message cards ──
        # 依据：设计 §L2.9（**用户已审定**）。
        #   背景：分身回报与**本体自己发的消息**在飞书里长得一样 ⇒ 人类第一眼
        #   分不清「这是谁在说」，而本体对它们的总结又混进主线对话。
        # 🔴 三条**各自独立**可关（设计「三层各自可单独关闭，回落现状」）:
        #   ① ``enabled``       非本体消息 ⇒ 卡片（关 ⇒ 回落 post+md / text）
        #   ② ``topic_reply``   本体对该卡片的回复 ⇒ 挂该卡片的话题（关 ⇒ 走主线）
        #   ③ ``queue_reports`` 分身回报 ⇒ 排队等人类那一轮跑完（关 ⇒ 到达即处理）
        # 关闭语义 = **回到接线前**：形态逐字不变、回复落主线、到达即处理。
        # 消费方：``gateway/non_self_card.py``（现读，不缓存）／
        #         ``gateway/delivery.py``／``gateway/report_card.py``
        "non_self_card": {
            "enabled": True,
            "topic_reply": True,
            "queue_reports": True,
            # ③ 排队上限（秒）：超过即按到达处理 —— **必须有上限**，
            #    否则一条报表可以永远不出现（比「打扰一下」更坏）。
            "queue_max_wait_seconds": 900,
            # ④ 工具调用摘要（P2.7 · 设计 §八 补正）：
            #    话题回复**不得只有最后结论** ⇒ 追加框架收束的「工具调用摘要」
            #    （做了什么 / 查了什么，精简清单）+ 结论。理由：人类若不看过程，
            #    **无法判断结论的可信度**（尤其「实读源码 / 实查库」这类取证型汇报）。
            #    关 ⇒ 话题回复**逐字回到接线前**（只有结论）。
            #    消费方：``gateway/tool_digest.py``（现读，不缓存）／
            #            ``gateway/delivery.py``
            "tool_digest": True,
        },
        # ── 未实现的平台事件静默（F7 · 设计附录 §三）· Silent platform events ──
        # 依据：docs/design/message-reliability.md 附录「投递链路可靠性修复要求」F7。
        #   背景：飞书 App 后台默认订阅了若干本网关**并不处理**的事件
        #   （`im.chat.access_event.bot_p2p_chat_entered_v1` /
        #    `im.message.message_read_v1` /
        #    `im.message.reaction.created_v1` / `im.message.reaction.deleted_v1` …）。
        #   lark_oapi 的 WS 客户端遇到未注册
        #   处理器的事件 ⇒ 抛 EventException ⇒ `logger.error` 刷屏（实测某实例
        #    1220 条），真问题被淹没。
        # 🔴 判据是**清单**，不是猜测：哪些事件可以静默是**部署事实**（取决于
        #    App 后台订阅了哪些事件）⇒ 它是配置，不是代码字面量。
        #    清单**外**的事件行为逐字不变（照旧 ERROR）—— 本层不掩盖真问题。
        # 关闭语义 = **回到接线前**：全部事件照旧 ERROR。
        # 消费方：``gateway/silent_events.py``（现读，不缓存）／
        #         ``gateway/run_feishu.py``（构建 handler 后接线）
        "silent_events": {
            "enabled": True,
            # 静默清单：只列**本网关不处理**的事件类型名（不带 `p2.` 前缀）。
            # ⚠️ 只做减法**方向安全**：漏写 ⇒ 继续 ERROR（吵但不丢）；
            #    已有真实处理器的事件**绝不会**被覆盖 ⇒ 不存在「吞掉要处理的事件」。
            #   表情回应（reaction）事件：网关只**发**回执表情，从不消费别人给的
            #   表情 ⇒ 无 handler 属良性。此前没进清单 ⇒ 每次被点表情都打一条
            #   `[Lark] [ERROR] … processor not found`（污染日志）。
            "types": [
                "im.chat.access_event.bot_p2p_chat_entered_v1",
                "im.message.message_read_v1",
                "im.message.reaction.created_v1",
                "im.message.reaction.deleted_v1",
            ],
        },
        # ── 话题历史同步 · Topic history sync（docs/design/topic-sync.md）──
        # 背景：群话题里只有 @ 本 bot 的消息进管线 ⇒ 被 @ 时看不到非 @ 的前情。
        # 打开后：消息进 lane 之前按游标增量把话题历史补进会话（首次 4 页 / 增量
        # 3 页，单次墙钟上限 2 秒；超时或失败用库内已有历史继续回复）。
        # 🔴 默认 **关**：真实群历史要 ``im:message.group_msg``（敏感权限，需管理员
        #    审批），未获批时每轮只会拿到 230027。关 = 回到接线前：不拉历史、不写库、
        #    上下文不加任何标注（提示文本本身也是行为变化）。
        # 消费方：``gateway/group_context.py::sync_for_lane / notice_for``（现读，不缓存）
        "topic_sync": {
            "enabled": False,
        },
    },
    # ── MCP 客户端 · MCP client（docs/design/mcp-client.md）──
    # 智能体连接外部 MCP server 的配置（per-profile）。**按需连接**：进程启动时不连
    # 任何 server；没有 ``mcp.servers`` 时行为与接线前逐字一致（不建子进程、不拉
    # 后台事件循环线程、不导入 MCP SDK）。
    # 🔴 ``servers`` 的每个 server 条目结构由 ``mcp/config.py::check_mcp_config`` 校验
    #    （server 名是 Profile 自定的动态空间 ⇒ ``mcp.servers.`` 进 EXEMPT_PREFIXES，
    #    UNKNOWN_KEY 那档不判它；``validate`` 走 ``_check_mcp`` 那一档）。
    "mcp": {
        # server 名 → 配置（空 = 不配置任何外部 server）。条目字段（语义对齐 Hermes
        # 的 ``mcp_servers``）：transport(stdio|streamable-http) / command,args,env,cwd /
        # url,headers / enabled / timeout / tools.include,exclude
        "servers": {},
        # 空闲多久后关闭连接（秒）：run 租约归零才计时；到期关闭 stdio 子进程 / HTTP
        # 会话，下次需要时按需重连。消费方：mcp/client.py::MCPManager。
        "idle_timeout_seconds": 300,
        # 连接 + 握手超时（秒）。消费方：mcp/client.py::MCPManager。
        "connect_timeout_seconds": 30,
    },
    # ── 工具默认值 · Tool defaults ──
    # 文件读取的「三层访问分层」上界（设计文档 §11.2 访问分层 + §12.13 数据量与任务量解耦）。
    # 🔴 上界**不写死在工具代码里** —— 这里是唯一真源；实例层
    #    （``~/.shepherd/shared.yaml``）与 Profile 层（``profiles/<id>/profile.yaml``）
    #    都可覆盖（§12.1「资源上限该放共享配置」）。
    #    消费方：``tools/read_file.py`` 的 ``_read_limits()``（现读，不缓存）。
    # 三层语义 · Three tiers:
    #   ① ≤ direct_max_bytes      ⇒ 直接读（现状，逐字不变）
    #   ② ≤ range_max_bytes       ⇒ 区间 / 分页读（offset + limit，并告知总行数）
    #   ③ >  range_max_bytes      ⇒ **拒绝整读**，改「查询式访问」+ 明确引导
    "tools": {
        "file_read": {
            # 第 1 层上限：100 KB —— 正常代码文件 100–500 行 ≈ 4–25 KB，
            # 超过 100 KB 基本可判定「不是正常代码」（ESLint 官方文档 max-lines）。
            "direct_max_bytes": 102400,
            # 直读的字符上限（对齐 Hermes ``tools/file_tools.py:35``：
            # ``_DEFAULT_MAX_READ_CHARS = 100_000``）—— 上下文窗口护栏。
            "direct_max_chars": 100000,
            # 第 3 层阈值：5 MB —— 超过则**拒绝整读**。
            # 依据：2026-09-16 18:33 全机 OOM；「大到不能整读」本身就是
            # 「它需要专门的访问方式」的信号（§11.2 关键）。
            "range_max_bytes": 5242880,
            # 区间读默认行数 / 单次行数上限。
            "range_default_limit": 500,
            "range_max_limit": 2000,
        },
        # Agent 侧 ``max_runs`` 的硬上限（边界 4）· Agent-side max_runs cap.
        # 默认 60 = 与旧常量同值（缺省行为零变化）。取值 1..10000；每次调用现读
        # （``reload: live``）⇒ 改 profile.yaml 即生效，不必重启网关。
        # 消费方：``tools/cron_tool.py::max_runs_limit()``（现读，不缓存）。
        "cron": {
            "max_runs_limit": 60,
            # 041（#123）：一个调度 tick 里并发执行的到期任务数上限。默认 1 = 串行
            # （= 现状，逐字不变）；2..16 ⇒ 信号量限并发 + 租约保活。每次 tick 现读
            # （``reload: live``）⇒ 改 profile.yaml 即生效。
            # 消费方：``cron/scheduler.py::CronScheduler._max_concurrent_runs``。
            "max_concurrent_runs": 1,
        },
    },
    # ── 内核工具钩子 · Kernel tool hooks（docs/design/agent-hooks.md）──
    # 🔴 默认关闭 ⇒ 未配置的 Profile 行为与接线前逐字一致。
    #    打开方式：``hooks.enabled: true`` + 选择管理员注册表里的 hook id
    #    （``$SHEPHERD_HOME/hooks/registry.yaml``）——Profile **不能**写命令。
    "hooks": {
        "enabled": False,
    },
}


# ── 派生常量 · Derived constants ─────────────────────────────
# 内置默认轮次的单一真源 · Single source of truth for the built-in max turns.
# 消费方（core/loop.py 的兜底值、config_validator.py 的告警阈值）一律引用本常量，
# 不得各自硬编码数字：默认值调整时，兜底值与告警阈值自动跟随，不会各自漂移。
DEFAULT_MAX_TURNS: int = DEFAULT_CONFIG["runtime"]["max_turns"]

#: 兜底：单次调用的输出预算（配置未给 ``model.max_tokens`` 时）· Fallback output budget.
#: 唯一真源 = :data:`DEFAULT_CONFIG`；``core/llm.py`` 从这里取，避免两处各写一个 4096。
DEFAULT_MAX_TOKENS: int = DEFAULT_CONFIG["model"]["max_tokens"]

#: 上游重试预算的兜底值（唯一真源 = ``DEFAULT_CONFIG``）· Retry defaults.
DEFAULT_MAX_RETRIES: int = DEFAULT_CONFIG["model"]["max_retries"]
DEFAULT_RETRY_BASE_DELAY: float = DEFAULT_CONFIG["model"]["retry_base_delay"]
DEFAULT_RETRY_MAX_DELAY: float = DEFAULT_CONFIG["model"]["retry_max_delay"]
DEFAULT_REQUEST_TIMEOUT: float = DEFAULT_CONFIG["model"]["timeout"]

#: 兜底：输出截断后的续写次数上限 · Fallback continuation cap.
DEFAULT_LENGTH_CONTINUATION_MAX: int = DEFAULT_CONFIG["runtime"]["length_continuation_max"]

#: 兜底：预留的收尾轮数 · Fallback number of reserved close-out turns.
#: 唯一真源 = :data:`DEFAULT_CONFIG`；``core/loop.py`` 从 :func:`core.loop.resolve_closeout_turns`
#: 读取（三层合并 → 本常量），避免两处各写一个数字。
DEFAULT_CLOSEOUT_TURNS: int = DEFAULT_CONFIG["runtime"]["closeout_turns"]

#: 兜底：单个 tool_result 进入 messages 的字符上限 · Fallback tool_result char cap.
#: 唯一真源 = :data:`DEFAULT_CONFIG`；``core/loop.py`` 从这里取，
#: 避免 loop 里再写一个魔法数字。
DEFAULT_TOOL_RESULT_MAX_CHARS: int = DEFAULT_CONFIG["runtime"]["tool_result_max_chars"]

#: 下限：单个 tool_result 字符上限（过小会把正常输出都截成标记）.
#: 与 ``CONFIG_SCHEMA["runtime.tool_result_max_chars"].min`` 同值。
TOOL_RESULT_MAX_CHARS_MIN: int = 256

#: 兜底：并行工具组滚动池上限 · Fallback parallel tool-call pool cap.
#: 唯一真源 = :data:`DEFAULT_CONFIG`；``core/loop.py`` 从
#: :func:`core.loop.resolve_max_parallel_tool_calls` 读取，1 = 串行。
DEFAULT_MAX_PARALLEL_TOOL_CALLS: int = DEFAULT_CONFIG["runtime"]["max_parallel_tool_calls"]

#: 上下限：``runtime.max_parallel_tool_calls``（与 CONFIG_SCHEMA 同值）.
MAX_PARALLEL_TOOL_CALLS_MIN: int = 1
MAX_PARALLEL_TOOL_CALLS_MAX: int = 32


def _resolve_base_dir(base_dir: str | None) -> str:
    """解析配置根目录：显式传入优先，否则用 SHEPHERD_HOME（默认 ~/.shepherd）。"""
    return os.path.expanduser(base_dir) if base_dir else get_shepherd_home()


def _load_defaults_file(base: str) -> dict:
    """加载可选 defaults.yaml 文件覆盖层；文件不存在返回空 dict。"""
    defaults_path = os.path.join(base, "defaults.yaml")
    if os.path.isfile(defaults_path):
        with open(defaults_path, "r") as f:
            return yaml.safe_load(f) or {}
    return {}


# ── 来源记录 · Origin recording ──────────────────────────────
#
# ``origins[dotted] = [(layer, label, value), ...]``，**低层在前**（后写的赢）。
# 只为「叶子」记录：dict 继续下钻，list 视为叶子（合并语义 = 整块替换）。
# **覆盖层**里值为 None 的声明**不记录** —— ``_deep_merge`` 里 null 不覆盖基值，
# 把它记进来会让 ``origins[-1]``（生效来源）指向一个并未生效的值。
# 🔴 例外是 L0（代码内置基线）：那里的 ``null`` **本身就是基值**（例：
#    ``model.context_length: None`` = 未声明窗口），必须登记 —— 否则 L4 覆盖它的
#    时候 ``shadowed`` 会答不出「压掉了谁」，链上只剩 ``["L4"]``。
Origin = tuple[str, str, Any]


def _iter_leaves(data: Any, prefix: str = ""):
    """遍历 dict 的叶子（list 与标量都算叶子）· Yield ``(dotted, value)`` leaves."""
    if isinstance(data, dict):
        for key, value in data.items():
            child = f"{prefix}.{key}" if prefix else str(key)
            yield from _iter_leaves(value, child)
    else:
        yield prefix, data


def _record_layer(
    origins: dict[str, list[Origin]] | None,
    layer: str,
    label: str,
    data: dict,
    *,
    skip_none: bool = True,
) -> None:
    """把一层配置的叶子登记进 ``origins``（``origins is None`` ⇒ 不做记录）.

    ``skip_none``：覆盖层（L1–L4）默认跳过 ``None``（合并时它不生效）；L0 传
    ``False`` —— 基线层里的 ``null`` 是**真的值**（「未声明」），不记就无法回答
    「上层压掉了谁」。
    """
    if origins is None or not isinstance(data, dict):
        return
    for dotted, value in _iter_leaves(data):
        if not dotted:
            continue
        if value is None and skip_none:
            continue
        origins.setdefault(dotted, []).append((layer, label, value))


def _instance_layers(
    base: str,
    origins: dict[str, list[Origin]] | None = None,
) -> dict:
    """L0–L2 实例层（**唯一实现**）· Instance layers, with optional origin recording.

    :func:`load_instance_config` 与 :func:`load_profile_config_with_origin` 共用本函数
    —— 「实例层」的定义只有一处，不会各自漂移。
    """
    # Layer 0: 代码内置默认（defaults.yaml 收敛后，不再硬依赖实例文件）
    merged = deepcopy(DEFAULT_CONFIG)
    # L0 的 null 是基值（「未声明」），必须登记 ⇒ skip_none=False
    _record_layer(origins, "L0", "DEFAULT_CONFIG", DEFAULT_CONFIG, skip_none=False)

    # Layer 1: 可选 defaults.yaml（兼容旧实例；存在则覆盖内置默认）
    file_defaults = _load_defaults_file(base)
    if file_defaults:
        merged = _deep_merge(merged, file_defaults)
        _record_layer(origins, "L1", "defaults.yaml", file_defaults)

    # Layer 2: 实例共享配置
    shared_path = os.path.join(base, "shared.yaml")
    if os.path.isfile(shared_path):
        with open(shared_path, "r") as f:
            shared_config = yaml.safe_load(f) or {}
        merged = _deep_merge(merged, shared_config)
        _record_layer(origins, "L2", "shared.yaml", shared_config)

    return merged


# ── 公开 API ──

def load_instance_config(base_dir: str | None = None) -> dict:
    """实例级配置（**不含** Profile 覆盖层）· Instance-level config (no profile layer).

    层级 · Layers:
      Layer 0: ``DEFAULT_CONFIG``                 （代码内置默认）
      Layer 1: ``~/.shepherd/defaults.yaml``      （可选文件覆盖，兼容旧实例）
      Layer 2: ``~/.shepherd/shared.yaml``        （实例共享配置）

    ⚠️ 存在的理由：**全局语义**的配置项（如 ``flow.avatar.max_active_global``）
    必须能在**不读任何单个 Profile** 的前提下求值 —— 否则「全局上限」会被
    某个 Profile 的覆盖层悄悄改写，语义立刻就错了。

    环境变量覆盖（``SHEPHERD_OVERRIDE_*``）不在此层应用：它由
    :func:`load_profile_config` 在 Profile 合并之后统一应用（保持既有行为）。
    """
    return _instance_layers(_resolve_base_dir(base_dir))


def load_profile_config_with_origin(
    profile_id: str,
    base_dir: str | None = None,
) -> tuple[dict, dict[str, list[Origin]]]:
    """五层合并 + **来源**（``origins``）· Merged config with per-key origins.

    Returns:
        ``(merged, origins)``，其中 ``origins[dotted] = [(layer, label, value), ...]``
        —— **低层在前**，最后一组即「生效来源」，之前的都是被覆盖的（``shadowed``）。
        ``layer`` ∈ ``L0/L1/L2/L3/L4``；``label`` 是相对路径或环境变量名。

    ``profile.id`` 由本函数注入（``profile.yaml`` 不一定声明），其来源标为
    ``("L3", "<注入>", <id>)`` —— 与「真的写在文件里」区分开。

    异常: FileNotFoundError (profile.yaml 不存在)、EnvOverrideError (L4 未命中 / 类型不符)
    """
    base = _resolve_base_dir(base_dir)
    origins: dict[str, list[Origin]] = {}

    # Layer 0-2: 实例层
    merged = _instance_layers(base, origins)

    # Layer 3: Profile 覆盖
    profile_config_path = os.path.join(base, "profiles", profile_id, "profile.yaml")
    if not os.path.isfile(profile_config_path):
        raise FileNotFoundError(
            f"Profile config not found: {profile_config_path}"
        )
    with open(profile_config_path, "r") as f:
        profile_config = yaml.safe_load(f) or {}
    merged = _deep_merge(merged, profile_config)
    _record_layer(origins, "L3", f"profiles/{profile_id}/profile.yaml", profile_config)

    # 注入 profile.id（文件里若已声明且同值，不重复登记来源）
    merged.setdefault("profile", {})
    merged["profile"]["id"] = profile_id
    injected = origins.setdefault("profile.id", [])
    if not injected or injected[-1][2] != profile_id:
        injected.append(("L3", "<注入>", profile_id))

    # Layer 4: 环境变量覆盖（记录来源；未命中 ⇒ 抛 EnvOverrideError）
    merged = _apply_env_overrides(merged, origins=origins)

    return merged, origins


def load_profile_config(profile_id: str, base_dir: str | None = None) -> dict:
    """四层合并加载 Profile 配置（内置默认 + 可选 defaults.yaml + shared + profile）。

    返回合并后的完整配置 dict。**薄封装**：与
    :func:`load_profile_config_with_origin` 同一实现（签名与行为不变）。
    异常: FileNotFoundError (profile.yaml 不存在)、EnvOverrideError (L4 覆盖非法)
    """
    merged, _origins = load_profile_config_with_origin(profile_id, base_dir)
    return merged


def load_defaults(base_dir: str | None = None) -> dict:
    """加载默认基线（Profile 创建用）：内置 DEFAULT_CONFIG + 可选 defaults.yaml 文件覆盖。

    defaults.yaml 存在时以文件为准（向后兼容旧实例），缺失时返回内置默认。
    """
    base = _resolve_base_dir(base_dir)
    merged = deepcopy(DEFAULT_CONFIG)
    file_defaults = _load_defaults_file(base)
    if file_defaults:
        merged = _deep_merge(merged, file_defaults)
    return merged


# ── 功能开关 · Feature flags ─────────────────────────────────────────
#
# 🔴 **一个统一入口，不是一套框架**（设计文档「功能开关规范」§三）:
#    以后新功能需要开关时，**从同一入口取**（``load_feature_flag``），
#    不再各造一套 —— 这个系统反复出现的病就是「每个功能自己发明一套」。
#
# 命名 · Naming: ``<域>.<功能>.enabled``（点分路径），本次第一个使用者 =
# ``flow.avatar.enabled``。
# 默认值 · Default: **只**写在 :data:`DEFAULT_CONFIG`（单一真源）。
# 层级 · Layers: 实例层 = 全局默认；Profile 层 = 按本体覆盖 → **天然支持灰度**。

class _Missing:
    """点分路径查不到时的哨兵（与「值为 null」区分开）."""

    def __repr__(self) -> str:  # pragma: no cover - 仅用于报错文案
        return "<missing>"


_MISSING = _Missing()


def _lookup_dotted(data: Any, dotted: str) -> Any:
    """按 ``a.b.c`` 取值；任一段缺失 / 中途不是 dict → ``_MISSING``."""
    current: Any = data
    for segment in dotted.split("."):
        if not isinstance(current, dict) or segment not in current:
            return _MISSING
        current = current[segment]
    return current


def load_feature_flag(
    path: str,
    *,
    agent: str = "",
    base_dir: str | None = None,
) -> bool:
    """功能开关**统一入口** · The single feature-flag entry point（只读查询）.

    Args:
        path: 点分路径 ``<域>.<功能>.enabled``（如 ``flow.avatar.enabled``）
        agent: 空 = **实例层**（全局默认）；非空 = 实例层 + 该 Profile 覆盖
            （→ 灰度：先只对一只羊关掉 / 打开）
        base_dir: 配置根覆盖（缺省 ``SHEPHERD_HOME`` / ``~/.shepherd``）

    Returns:
        生效的布尔值。**默认值来自 :data:`DEFAULT_CONFIG`** —— 本函数不另抄一份。

    Raises:
        ValueError: 开关**未在 DEFAULT_CONFIG 里声明**，或值不是布尔。
            刻意**报错而不静默回退**：拼错的名字（或 ``"false"`` 这种字符串）
            若被默默当成某个值，实际生效的就是**另一个开关状态** ——
            这正是本设计要消灭的那类静默失败（对照 ``avatar._limits_from_config``）。

    ⚠️ 环境变量覆盖（``SHEPHERD_OVERRIDE_*``）只作用于 Profile 层合并
        （与 :func:`load_profile_config` 既有行为一致）：例如
        ``SHEPHERD_OVERRIDE_FLOW_AVATAR_ENABLED=false`` 在 ``agent`` 非空时生效。
    """
    dotted = (path or "").strip()
    if not dotted:
        raise ValueError("load_feature_flag: empty flag path")

    instance = load_instance_config(base_dir)
    merged = instance

    agent = (agent or "").strip()
    if agent:
        try:
            merged = load_profile_config(agent, base_dir)
        except FileNotFoundError:
            # 未注册的本体（测试 / 临时 agent）→ 实例层（不假装有 Profile 覆盖）
            merged = instance

    raw = _lookup_dotted(merged, dotted)
    if raw is _MISSING or raw is None:
        raise ValueError(
            f"feature flag {dotted!r} is not declared in DEFAULT_CONFIG "
            f"(config_loader) — 开关必须先在单一真源里声明"
        )
    if not isinstance(raw, bool):
        raise ValueError(
            f"feature flag {dotted!r} must be a bool (true/false), got {raw!r}"
        )
    return raw


def load_config_value(
    path: str,
    *,
    agent: str = "",
    base_dir: str | None = None,
) -> Any:
    """配置项**统一入口**（非布尔）· The single config-value entry point.

    与 :func:`load_feature_flag` **同一套层级与同一份默认值**（``DEFAULT_CONFIG``
    是唯一真源），区别只有一处：本函数不做 ``bool`` 断言，用于**数字 / 时长 / 阈值**
    这类可调项（开关只回答「开不开」，阈值回答「多少」）。

    为什么要有它：数字若各自散落在模块里硬编码，改一个阈值就得改代码、重启服务
    —— 而「数字可以拍，行为不能拍」是本仓的既定纪律（分身上限同款）。

    Args:
        path: 点分路径（如 ``gateway.storm_fuse.window_seconds``）
        agent: 空 = 实例层；非空 = 实例层 + 该 Profile 覆盖（灰度）
        base_dir: 配置根覆盖（缺省 ``SHEPHERD_HOME`` / ``~/.shepherd``）

    Returns:
        生效值（类型由 ``DEFAULT_CONFIG`` 的默认值承担）。

    Raises:
        ValueError: 路径**未在 DEFAULT_CONFIG 里声明**（拼错的键名若被默默当成
            某个默认值，实际生效的就是**另一个数** —— 那正是要消灭的静默失败）。
            值本身非法（类型不符）由**消费方**判 —— 它才知道合法的取值空间。
    """
    dotted = (path or "").strip()
    if not dotted:
        raise ValueError("load_config_value: empty config path")

    instance = load_instance_config(base_dir)
    merged = instance

    agent = (agent or "").strip()
    if agent:
        try:
            merged = load_profile_config(agent, base_dir)
        except FileNotFoundError:
            merged = instance

    raw = _lookup_dotted(merged, dotted)
    if raw is _MISSING or raw is None:
        raise ValueError(
            f"config value {dotted!r} is not declared in DEFAULT_CONFIG "
            f"(config_loader) — 配置项必须先在单一真源里声明"
        )
    return raw


# ── 深度合并 ──

def _deep_merge(base: dict, override: dict) -> dict:
    """递归深度合并两个 dict。

    规则：
    - dict 字段：递归合并
    - list 字段：完全替换
    - 标量字段：override 非 None → 使用 override；否则使用 base
    - null 语义：保留 null（不 fallback 到 base）
    """
    result = deepcopy(base)
    for key, val in override.items():
        if key not in result:
            result[key] = deepcopy(val)
        elif isinstance(result[key], dict) and isinstance(val, dict):
            result[key] = _deep_merge(result[key], val)
        elif isinstance(result[key], list) and isinstance(val, list):
            result[key] = deepcopy(val)  # list: 完全替换
        elif val is not None:
            result[key] = deepcopy(val)
        # val is None: 保留 result[key]（base 值）
    return result


# ── 继承解析 ──

def resolve_inheritance_chain(profile_id: str, base_dir: str | None = None) -> list[str]:
    """解析继承链，返回 [祖先, ..., 父, 自身]。

    规则：
    - 深度限制 ≤ 3 层（含自身）
    - 循环检测：ID 重复出现 → 报错
    - inherits 指向不存在的 Profile → 报错
    """
    base = _resolve_base_dir(base_dir)
    chain: list[str] = [profile_id]
    visited: set[str] = {profile_id}
    current = profile_id

    while True:
        config_path = os.path.join(base, "profiles", current, "profile.yaml")
        if not os.path.isfile(config_path):
            break  # 配置文件不存在则链终止

        with open(config_path, "r") as f:
            cfg = yaml.safe_load(f) or {}

        inherits = cfg.get("inherits")
        if inherits is None or inherits == current:
            break  # 无继承或自继承，链终止

        if len(chain) >= 3:
            raise RecursionError(
                f"Inheritance depth exceeded for '{profile_id}': "
                f"max 3 levels allowed, attempted chain: {' → '.join(chain)}"
            )

        if inherits in visited:
            raise RecursionError(
                f"Circular inheritance detected at '{inherits}' "
                f"in chain: {' → '.join(chain)} → {inherits}"
            )

        # 验证父 Profile 存在
        parent_path = os.path.join(base, "profiles", inherits, "profile.yaml")
        if not os.path.isfile(parent_path):
            raise FileNotFoundError(
                f"Parent profile '{inherits}' (referenced by '{current}') "
                f"not found at {parent_path}"
            )

        chain.append(inherits)
        visited.add(inherits)
        current = inherits

    # 反转：祖先在前
    chain.reverse()
    return chain


# ── 环境变量覆盖（L4）· Environment overrides ──────────────────
#
# 语法（设计评审 D2）:
#   · 新写法 ``__``：SHEPHERD_OVERRIDE_MODEL__CONTEXT_LENGTH → model.context_length
#   · 旧写法：SHEPHERD_OVERRIDE_MODEL_CONTEXT_LENGTH（精确别名，**不做 split**）
#   · 未命中 / 类型不符 / 别名碰撞 ⇒ **抛 EnvOverrideError**（启动失败 + 候选提示）
#
# 🔴 为什么必须硬失败：``SHEPHERD_OVERRIDE_`` 前缀本身就是**显式意图声明**，
#    静默丢弃是最坏的失败模式 —— 那正是「配了看起来生效、实际没生效」的事故根因。


@dataclass(frozen=True)
class EnvOverrideIssue:
    """一条 L4 覆盖问题 · One rejected env-override finding."""

    variable: str
    code: str
    message: str
    severity: str = "error"
    candidates: tuple[str, ...] = ()


class EnvOverrideError(ValueError):
    """L4 覆盖无法应用（未命中 / 类型不符 / 别名碰撞）· Env overrides rejected.

    单独一个异常类型：调用方（CLI / 启动路径）可以只捕获 L4 的问题并打印
    「怎么改」，而不是把它当通用配置错误处理。
    """

    def __init__(self, issues: list[EnvOverrideIssue]) -> None:
        self.issues: list[EnvOverrideIssue] = list(issues)
        lines = [
            f"  [{i.severity}] {i.variable}: {i.code} — {i.message}"
            for i in self.issues
        ]
        super().__init__(
            "SHEPHERD_OVERRIDE_* 覆盖无法应用 · environment overrides rejected:\n"
            + "\n".join(lines)
        )


class _EnvPathError(Exception):
    """路径不可写（父级缺失 / 末段不是标量）· Internal: path not writable."""


_MAX_CANDIDATES = 3


def _collect_env_overrides(
    environ,
    schema: dict[str, KeySpec] | None = None,
) -> tuple[list[tuple[str, str, Any]], list[EnvOverrideIssue]]:
    """扫描环境变量，返回 ``([(path, var, coerced)], issues)`` · Classify L4 env vars.

    名字与类型都在这里判定（``validate`` 与 ``apply`` 共用同一判据）：
      · 未命中 ⇒ ``ENV_OVERRIDE_UNMATCHED`` + 最近似 3 个候选
      · 别名碰撞 ⇒ ``AMBIGUOUS_ENV_ALIAS``（该键只接受 ``__`` 写法）
      · coerce 之后类型不符 ⇒ ``ENV_OVERRIDE_TYPE_INVALID``
    """
    env = os.environ if environ is None else environ
    table = CONFIG_SCHEMA if schema is None else schema
    index = build_env_index(table)
    candidates = index.candidates()

    matched: list[tuple[str, str, Any]] = []
    issues: list[EnvOverrideIssue] = []

    for name in sorted(env):
        if not name.startswith(ENV_OVERRIDE_PREFIX):
            continue
        raw = env.get(name)
        if raw is None or not str(raw).strip():
            # 空值 = 未设置（部署脚本里 ``FOO=`` 很常见，历史行为也未覆盖）
            continue

        path = index.new.get(name) or index.legacy.get(name)
        if path is None:
            if name in index.ambiguous:
                paths = index.ambiguous[name]
                issues.append(EnvOverrideIssue(
                    variable=name,
                    code="AMBIGUOUS_ENV_ALIAS",
                    message=(
                        f"旧写法有歧义（{', '.join(paths)} 都映射到 {name}）—— 请改用 __ 写法："
                        + " / ".join(env_var_name(p) for p in paths)
                    ),
                    candidates=tuple(env_var_name(p) for p in paths),
                ))
                continue
            closest = _closest_names(name, candidates)
            issues.append(EnvOverrideIssue(
                variable=name,
                code="ENV_OVERRIDE_UNMATCHED",
                message=(
                    "没有匹配的配置键（环境变量名拼错 / 路径未在 CONFIG_SCHEMA 声明）—— "
                    "近似候选：" + (", ".join(closest) if closest else "无")
                ),
                candidates=tuple(closest),
            ))
            continue

        spec = table.get(path)
        if spec is None:  # pragma: no cover - index 来自同一张表
            continue
        value = _coerce_value(str(raw))
        if not matches_type(value, spec):
            issues.append(EnvOverrideIssue(
                variable=name,
                code="ENV_OVERRIDE_TYPE_INVALID",
                message=(
                    f"{path} 要求 {'/'.join(spec.types)}，得到 {value!r}（原始值 {raw!r}）"
                ),
            ))
            continue
        matched.append((path, name, value))

    return matched, issues


def schema_alias_issues(
    schema: dict[str, KeySpec] | None = None,
) -> list[EnvOverrideIssue]:
    """schema 层面的别名碰撞（与是否设置变量无关）· Schema-level alias collisions.

    旧写法碰撞是**表本身**的缺陷：``validate`` 必须无条件看见它，否则只有
    「恰好设了那个变量的人」才会撞上。
    """
    table = CONFIG_SCHEMA if schema is None else schema
    index = build_env_index(table)
    issues: list[EnvOverrideIssue] = []
    for legacy_name, paths in sorted(index.ambiguous.items()):
        issues.append(EnvOverrideIssue(
            variable=legacy_name,
            code="AMBIGUOUS_ENV_ALIAS",
            message=(
                f"schema 别名歧义：{', '.join(paths)} 都映射到 {legacy_name} —— "
                "这些键只接受 __ 写法："
                + " / ".join(env_var_name(p) for p in paths)
            ),
            candidates=tuple(env_var_name(p) for p in paths),
        ))
    return issues


def _closest_names(name: str, candidates: list[str]) -> list[str]:
    """最近似的候选名（≤3）· Closest accepted names for a typo."""
    import difflib

    return difflib.get_close_matches(name, candidates, n=_MAX_CANDIDATES, cutoff=0.6)


def env_override_issues(
    environ=None,
    schema: dict[str, KeySpec] | None = None,
) -> list[EnvOverrideIssue]:
    """只诊断不应用（``validate`` / ``get`` 用）· Diagnose L4 overrides, read-only.

    含两类：① 当前环境里**无法应用**的变量；② schema 层面的别名碰撞
    （与是否设置了变量无关）。
    """
    _matched, issues = _collect_env_overrides(environ, schema)
    return issues + schema_alias_issues(schema)


def _apply_env_overrides(
    config: dict,
    *,
    environ=None,
    schema: dict[str, KeySpec] | None = None,
    origins: dict[str, list[Origin]] | None = None,
) -> dict:
    """应用 ``SHEPHERD_OVERRIDE_*`` 到配置（L4）· Apply environment overrides.

    规则：
      1. 名字必须命中 schema 生成的新写法或**无碰撞的**旧别名（否则 error）
      2. coerce 之后按 schema 校验**类型**（``enabled=yes`` 不许存成字符串）
      3. 只覆盖标量；路径末段不存在时**不再新建**（那是死键的成因）——
         例外：``optional`` 键（schema 明示「内置默认里没有」）

    取值域（``enum`` / ``min`` / ``max``）留给 ``set`` 与 ``validate``：
    L4 只做「类型对不对」的判定（本卡范围），避免把存量部署误杀。

    Raises:
        EnvOverrideError: 任意一条覆盖无法应用（**一次性列出全部**，不只报第一条）
    """
    table = CONFIG_SCHEMA if schema is None else schema
    matched, issues = _collect_env_overrides(environ, table)

    result = deepcopy(config)
    for path, var_name, value in matched:
        spec = table.get(path)
        try:
            _set_nested_scalar(result, path.split("."), value, spec=spec)
        except _EnvPathError as exc:
            issues.append(EnvOverrideIssue(
                variable=var_name,
                code="ENV_OVERRIDE_PATH_INVALID",
                message=f"{path}: {exc}",
            ))
            continue
        if origins is not None:
            origins.setdefault(path, []).append(("L4", var_name, value))

    if issues:
        raise EnvOverrideError(issues)
    return result


def _coerce_value(raw: str):
    """类型推断：true/false → bool，纯数字 → int/float，其他 → str。"""
    lower = raw.strip().lower()
    if lower in ("true", "false"):
        return lower == "true"
    text = raw.strip()
    if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
        return int(text)
    try:
        return float(text)
    except ValueError:
        pass
    return raw


def _set_nested_scalar(
    data: dict,
    path: list[str],
    value,
    *,
    spec: KeySpec | None = None,
) -> None:
    """按路径设置嵌套**标量** · Set one nested scalar.

    🔴 「末段不存在就新建」的行为**已删除**（设计评审 D2 附带必修）：它让一个
    拼错的变量名变成一条永远没人读的死键。现在：
      - 父级缺失 / 不是 dict ⇒ :class:`_EnvPathError`
      - 末段缺失 ⇒ 只有 schema 声明 ``optional`` 的键才允许（内置默认里本来没有）
      - 末段是 dict / list ⇒ :class:`_EnvPathError`（只覆盖标量）

    Raises:
        _EnvPathError: 见上
    """
    if not path:
        raise _EnvPathError("空路径")
    current: dict = data
    for index_, segment in enumerate(path[:-1]):
        nxt = current.get(segment)
        if not isinstance(nxt, dict):
            where = ".".join(path[: index_ + 1])
            raise _EnvPathError(f"父级 {where!r} 不存在或不是对象")
        current = nxt

    final_key = path[-1]
    if final_key in current:
        if isinstance(current[final_key], (dict, list)):
            raise _EnvPathError(
                f"末段 {final_key!r} 当前是 {type(current[final_key]).__name__} —— 只能覆盖标量"
            )
    elif not (spec is not None and spec.optional):
        raise _EnvPathError(f"末段 {final_key!r} 未在配置中声明（不新建未声明的键）")
    current[final_key] = value
