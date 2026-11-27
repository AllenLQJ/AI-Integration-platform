---
name: plan-code-review-workflow
description: Enforce a quota-aware Plan-Code-Review (PCR) multi-model collaboration workflow across Claude Pro (primary architecture design & highest-difficulty coding), GPT Plus (architecture review, mid-high difficulty coding & code review), Cursor Pro (Cursor Models for low-mid difficulty coding; Other Models emergency-only), and Gemini Pro (long-context research & large-PR verification). Use whenever designing system architecture, reviewing specs, routing coding tasks by difficulty tier, switching models with standardized SPEC.md and docs/plan.md handoffs, or conducting cross-family reviews.
---
# Plan-Code-Review Multi-Model Workflow (四订阅分级路由与额度保护版)

Coordinate **Plan → Code → Review** across four independent subscriptions (**Claude Pro**, **GPT Plus**, **Cursor Pro**, **Gemini Pro**) with difficulty-based coding tiers, Claude-designed + GPT-reviewed architecture, strict quota protection, standardized file handoffs (`SPEC.md` + `docs/plan.md`), and mandatory cross-family review. Designed to pair seamlessly with `agent-hub-orchestrator` (HubGateway v1 MCP) and manual IDE/CLI switching.

## When to Use
- Starting any non-trivial feature, framework design, refactor, or bugfix requiring structured planning before coding
- Reading long documents, third-party SDK manuals, or legacy codebases without burning Claude rolling quota or Cursor IDE quota
- Drafting primary architecture/framework designs with Claude and having GPT Plus audit them before coding starts
- Routing coding tasks cleanly by difficulty tier (**Low-Mid → Cursor**, **Mid-High → GPT Plus**, **Highest → Claude Code CLI**)
- Handing off context across subscriptions via `SPEC.md` and `docs/plan.md`
- Conducting mandatory cross-family code review (`git diff` audit, concurrency/security checks, large-PR contract verification, PR description & changelog generation)

## 1. Subscription Model Pool & Quota Matrix (硬性额度与职责红线)

| 订阅 / 工具 | 模型池 / 具体模型 | 额度特征 | 唯一允许的职责边界 | 严禁事项（红线） |
| :--- | :--- | :--- | :--- | :--- |
| **Gemini Pro** | `Gemini 4 Carbon` / `Gemini 4 Neon` | 超长上下文充裕 | **Plan-A**（读超长文档/SDK手册/啃旧代码库）；**Review-B**（超大 PR 跨模块一致性、接口契约核对、PR 描述与 Changelog；兼审 GPT 所写代码的跨家族复核） | 不作为 IDE 内高频单行/日常编码主力 |
| **Claude Pro** | `Claude Code CLI` (`Opus 5.5` / `Fable 5.2`) | **滚动限流，额度金贵** | **Plan-B（主力框架设计）**（核心架构、模块边界、初版 `SPEC.md` 与 `docs/plan.md`）；**Code-C（最高难度开发）**（极难 Bug 攻坚、核心抽象/复杂多文件重构、终端“改代码-跑测试-修报错”闭环） | 禁止用于中低难度 CRUD、样式微调、简单单测或无边界全仓漫游 |
| **GPT Plus** | `GPT-6.2 Astra` / `GPT-6.2 Sol` | 独立订阅，推理稳健 | **Plan-C（框架设计审核）**（审核 Claude 产出的架构与 `SPEC.md`）；**Code-B（中高难度开发）**（复杂业务逻辑、中等深度多文件实现）；**Review-A（代码审查）**（逻辑、并发边界、安全漏洞、`git diff` 审查） | 不用于代替 Cursor 做中低难度日常编码；不自审自己写的高风险代码 |
| **Cursor Pro** ($20/月) — **自家池** | `Cursor Models`：`Composer 2.5`、`Grok 4.7` | 额度充裕，IDE 内主力 | **Code-A（中低难度开发）**：小改/单测/UI 样式用 `Composer 2.5`；中低难度多文件常规开发与 Agent 循环用 `Grok 4.7`（**默认关闭 Fast 模式**） | 禁止在 Plan 阶段用来读大文档/做架构设计 |
| **Cursor Pro** ($20/月) — **外部池** | `Other Models`（Claude / GPT / Gemini） | **额度极少，熔断专用** | **Code-D（仅限救急）**：仅当 `Grok 4.7` 卡死且**必须在 IDE 内直接改多文件**时，临时调用 **1 次** | **严禁**用于任何日常高频任务、规划、常规开发或代码审查 |

### Quota Protection Rules (额度保护铁律)
1. **Plan 阶段零 Cursor 消耗**：调研（Gemini 4 Carbon）、主力框架设计（Claude）、框架审核定稿（GPT-6.2 Astra）全部在 Cursor 之外完成，绝不消耗 Cursor Pro 任何额度。
2. **Claude 滚动限流保护**：Claude 负责高价值的「主力框架设计」与「最高难度开发」；进场前必须先由 Gemini 4 Carbon 消化长文档/旧代码库摘要，或由 `docs/plan.md` 锁定精确复现命令与文件范围，严禁让 Claude 从零漫游大仓库或写中低难度代码。
3. **Cursor Fast 模式默认关闭**：使用 `Grok 4.7` 处理中低难度多文件开发与 Agent 循环时，始终关闭 Fast 模式以换取最大可用轮次。
4. **Other Models 单次熔断机制**：触发 `Other Models` 前必须同时满足 3 个条件——(a) `Grok 4.7` 在同一问题上连续失败/死循环 ≥ 2 轮；(b) 任务强依赖 Cursor IDE 内联多文件编辑上下文，不便切 GPT Plus 或 Claude Code CLI；(c) 本次调用限定单一目标，完成后**立即切回 `Cursor Models`** 并在 `docs/plan.md` 登记熔断原因。
5. **强制跨家族交叉审查**：禁止同家族自审——Claude 的框架设计必须由 **GPT-6.2 Astra** 审核签核；Cursor 与 Claude 写的代码由 **GPT-6.2 Astra** 审查；GPT Plus 写的中高难度代码由 **Gemini 4 Neon / Carbon**（涉及最高难度核心安全/并发时由 **Claude**）交叉复核。

## 2. Stage-by-Stage Workflow & Routing Protocol

### Phase 1: 调研、框架设计与跨家族审核（Plan — 零消耗 Cursor 额度）

#### Step 1A: 长上下文调研（`Gemini Pro` · `Gemini 4 Carbon`）
- **何时触发**：需要阅读超长技术文档、第三方 SDK 手册、多文件历史代码库或复杂依赖链路。
- **输入**：原始文档、SDK 手册、目标目录代码打包或关键文件集合。
- **产出**：结构化调研摘要（写入 `docs/research-context.md`），包含现有架构现状、关键文件路径与符号名、SDK 限制与潜在破坏性变更点，为 Claude 设计框架节省上下文与滚动额度。
- **Agent Hub 映射**：通过 `antigravity` 使用 `mode: "read_only"`（`antigravity` 不支持 `text_only`）。

#### Step 1B: 主力框架设计（`Claude Pro` · `Opus 5.5` / `Fable 5.2`）
- **何时触发**：明确需求目标并完成必要调研后，进入核心架构与框架设计。
- **输入**：需求说明 + Step 1A 调研摘要（`docs/research-context.md`）。
- **产出（强制双文档初稿）**：
  1. `SPEC.md`（使用 `templates/SPEC.md`）：目标/非目标、核心框架与模块划分、接口契约与数据模型、并发/异常/安全边界、验收标准。
  2. `docs/plan.md`（使用 `templates/plan.md`）：按步骤拆解任务清单，**按难度分级预标注每条任务的执行模型池**（`[Composer 2.5]` / `[Grok 4.7]` / `[GPT Plus]` / `[Claude Code]`）、涉及文件路径与验收测试命令。
- **快捷初始化**：可先运行 `python scripts/init_pcr_handoff.py --feature <slug>` 生成模板骨架再由 Claude 填充。

#### Step 1C: 框架设计审核与定稿（`GPT Plus` · `GPT-6.2 Astra`）
- **何时触发**：Claude 输出初版 `SPEC.md` 与 `docs/plan.md` 后、**正式写代码之前（必经门禁）**。
- **输入**：Claude 产出的 `SPEC.md` + `docs/plan.md` + `templates/review-checklist.md` Part 0。
- **Agent Hub 映射**：使用配置了 `"model": "gpt-6.2-astra"` 的 `codex`（或 `kind: "codex"` 实例如 `codex_astra`），以 `mode: "read_only"` 调用 `submit_task`（声明 `work_item_id`、`relation: "review"`、`related_task_id`）。
- **重点审核**：
  - 架构是否过度设计或存在耦合隐患？接口契约与错误边界是否闭合？
  - 并发竞态、幂等性、回滚与安全边界是否有盲区？
  - `docs/plan.md` 中的任务难度分级是否合理（避免把中低难度误派给 Claude/GPT，或把中高难度硬塞给 Grok 4.7）？
- **产出**：`read_only` 审核端只输出审核结论与意见；由具备写入权限的**总控（Controller）或设计者**根据结论在 `SPEC.md` 签核栏标记 `Approved`（或打回 `Revision Required` 交回 Claude 修订），确认无阻断项后再进入 Phase 2。

### Phase 2: 按难度三级路由开发（Code — 精准分级与额度锁死）

#### Step 2A: 中低难度开发（`Cursor Pro` · `Cursor Models` 池）
- **子路由 1 — 低难度小改 / 单测 / UI 样式** ➔ **`Composer 2.5`**
  - 适用：单文件修改、补写单元测试、样式/文案/组件微调、局部函数补全。
- **子路由 2 — 中低难度多文件常规开发与 Agent 循环** ➔ **`Grok 4.7`（关闭 Fast 模式）**
  - 适用：严格按已签核的 `SPEC.md` 与 `docs/plan.md` 推进常规 CRUD、标准接口接入、脚手架搭建、常规重构与简单 Bug 修复。
- **执行纪律**：只投喂 `SPEC.md` + 当前待办小节；完成后更新 `docs/plan.md`；**严禁触碰 `Other Models` 池**。

#### Step 2B: 中高难度开发（`GPT Plus` · `GPT-6.2 Astra` / `Sol`）
- **触发条件（满足任一即可路由至此）**：
  1. 复杂业务逻辑实现、多分支状态机、算法/规则引擎编写。
  2. 中等深度的跨模块联调或中等复杂度重构（超出 `Grok 4.7` 稳定产出上限，但尚不需要 Claude Code CLI 深度终端排障）。
  3. 常规疑难 Bug 定位与修复，用来承接中高难度工作量，**保护 Claude Pro 滚动限流**。
- **Agent Hub 映射**：在 `config.json` 中为 `codex`（或 `kind: "codex"` 命名实例 `codex_astra` / `codex_sol`）配置 `"model": "gpt-6.2-astra"` 或 `"gpt-6.2-sol"`，使用 `mode: "edit_worktree"` 派发隔离开发任务。
- **执行纪律**：严格遵循 `SPEC.md` 契约，完成后在 `docs/plan.md` 标记改动文件与测试结果；注意该部分代码在 Review 阶段不得由 GPT 自审。

#### Step 2C: 最高难度开发（`Claude Pro` · `Claude Code CLI` · `Opus 5.5` / `Fable 5.2`）
- **触发条件（满足任一即可升级至此）**：
  1. 最高难度 Bug 攻坚（并发竞态、隐蔽状态机死锁、跨进程/跨平台底层故障、前置模型连续 2 轮未定位根因）。
  2. 核心框架抽象替换、高风险复杂多文件重构。
  3. 需要终端自主执行 **“改代码 → 跑测试 → 看报错 → 再修复”** 完整红绿闭环。
- **执行纪律**：
  - 切入前确保 `docs/plan.md` 已写清复现命令、已排查假设与不可破坏的契约边界。
  - 通过 Agent Hub 派发时使用 `agent: "claude"` + `mode: "edit_worktree"`（在独立 `hub/<task_id>` worktree 内安全执行），完工后调用 `verify_task`。（注：当前 Hub `Claude` 适配器仅开放 `Read/Glob/Grep/Edit/Write`，不含终端命令；需要终端红绿闭环时请在本机终端运行 Claude Code CLI。）
  - 闭环通过后立即更新 `docs/plan.md` 交接日志并释放会话，收尾单测/样式交回 Cursor 自家池。

#### Step 2D: IDE 内多文件卡死救急（`Cursor Pro` · `Other Models` 池）
- **熔断条件**：仅当 `Grok 4.7` 卡死 **且** 任务必须在 Cursor IDE 内直接编辑多文件（无法切 GPT Plus 或 Claude Code CLI）时启用。
- **强制动作**：限定单轮定点突破 → 完成后立刻手动切回 `Cursor Models` → 在 `docs/plan.md` 的「Other Models 熔断记录表」登记触发原因。

### Phase 3: 代码审查与交付（Review — 强制跨家族交叉排雷）

#### Step 3A: 常规逻辑、并发、安全与 Diff 审查（`GPT Plus` · `GPT-6.2 Astra`）
- **职责**：主力审查 **Cursor（Grok 4.7 / Composer 2.5）** 与 **Claude（Opus 5.5 / Fable 5.2）** 编写的代码。
- **跨家族例外保护**：若某段代码本身由 **GPT Plus（Step 2B）** 编写，为避免同模型自审，常规改动交给 **Gemini 4 Neon / Carbon** 交叉审查，涉及最高风险核心并发/安全逻辑时交由 **Claude** 复核。
- **输入**：`SPEC.md` 验收标准 + **明确审查对象**（必须提供精确待审 commit SHA / `hub/<task_id>` worktree 路径，或从 `get_result` 提取的完整 `git diff` 补丁及新增未跟踪文件内容；注意 `related_task_id` 仅作关系元数据，不会自动把实现 worktree 挂载到审核端，且 `antigravity` `read_only` 仅检出 `HEAD`）+ `templates/review-checklist.md` Part A。
- **Agent Hub 映射**：在同一 `work_item_id` 下通过 `submit_task` 声明 `relation: "review"` 与 `related_task_id`（`codex` 使用 `mode: "read_only"`，`claude` 可用 `text_only` 或 `read_only`）；审核报告必须明确列出**实际核查过的文件路径与变更范围**，严禁对空 diff 给出 `PASS`。发现阻断问题（P0/P1）时以 `submit_task(..., relation: "rework", related_task_id=...)` 派回对应难度池修复，严禁把普通聊天回复当成验收通过。

#### Step 3B: 超大 PR 一致性检查与交付物生成（`Gemini Pro` · `Gemini 4 Neon` / `Carbon`）
- **职责**：利用超长上下文通读完整 PR Diff 与关联模块源码，同时承接 GPT Plus 所写代码的跨家族复核。
- **输入**：明确待审 Commit / 完整 PR Diff 与新增未跟踪文件内容 + 关联模块接口文件 + `SPEC.md` + `docs/plan.md` + `templates/review-checklist.md` Part B（核对实际已审文件清单）。
- **产出**：跨模块一致性与接口契约核对报告 + 标准化 **PR Description** 与 **Changelog / 变更日志**。

## 3. Mandatory Model-Switching Banner (模型切换标准提示规范)

Whenever a stage finishes or an escalation condition is hit, the current assistant MUST output the following structured switch banner so the user (or Hub orchestrator) can switch models cleanly with zero context loss:

```markdown
> **[模型切换提示 / Model Switch Handoff]**
> - **当前完成阶段**：`<Phase X - 简述已完成事项>`
> - **建议切换至**：`<目标订阅 & 模型，如：GPT Plus (GPT-6.2 Astra) 审核框架设计 / Cursor Pro (Grok 4.7, 关闭 Fast)>`
> - **额度池检查**：`<如：零消耗 Cursor / 保护 Claude 滚动限流 / 跨家族交叉审查>`
> - **必带交接文件**：`SPEC.md`、`docs/plan.md`（定位至 Task #N）`[+ git diff / 错误日志]`
> - **下一阶段启动指令**：
>   > 请先阅读 `SPEC.md` 与 `docs/plan.md` 中的「交接日志」和 Task #N，仅在限定范围执行……完成后更新 `docs/plan.md` 进度。
```

## 4. Document Handoff Protocol (`SPEC.md` & `docs/plan.md`)
1. **`SPEC.md` 是静态真相源（Source of Truth）**：由 **Claude** 在 Step 1B 起草，经 **GPT-6.2 Astra** 在 Step 1C 审核签核后生效；Code 阶段若发现架构假设不成立，必须先记录变更并重新确认，再改代码。
2. **`docs/plan.md` 是动态交接单（Living Handoff Ledger）**：每次切换模型前，离开的模型必须更新任务勾选状态、改动文件与 Commit/Worktree、真实测试输出以及遗留卡点。
3. **交接文件体积控制**：给 Claude、GPT Plus、Cursor 传上下文时优先传 `SPEC.md` + `docs/plan.md` + 精确文件路径；大文档与全量仓库阅读统一先在 `Gemini 4 Carbon` 侧压缩成摘要。

## 5. Integration with `agent-hub-orchestrator` (HubGateway v1 MCP)
1. **Work Item 贯通全流程**：一个需求只创建一个 `work_item_id`（`create_work_item`），Plan / Spec-Review / Code / Review / Rework 全部挂在同一 `work_item_id` 下。
2. **模式最小权限（以 `list_agents` 实际能力为准）**：
   - Plan 调研/框架设计/框架审核：按执行器支持情况使用 `read_only`（`codex` / `antigravity` / `claude`）或 `text_only`（仅限支持 `text_only` 的执行器如 `claude`）；审核任务通过 `submit_task` 声明 `relation: "review"` 与 `related_task_id`
   - Code 修改：`edit_worktree`（利用 `hub/<task_id>` 隔离工作树，避免污染主分支）
   - Review 审查：`read_only`（或支持的 `text_only`）+ `relation: "review"` + `related_task_id`；返修使用 `relation: "rework"` + `related_task_id`
3. **跨模型交接**：
   - 阶段性审查（Plan-C / Review-A / Review-B）与返修（Rework）：在同一个 `work_item_id` 下用 `submit_task(..., relation="review"|"rework", related_task_id=...)` 派发。
   - 编码执行器中途升级或接力（例如 `cursor_cli` → `codex` 或 `claude`）：使用 `switch_executor`（生成 `relation="switch"` 子任务并附带交接摘要；绝不跨执行器复用旧 `session_id`），并在 `prompt` 中显式指向 `SPEC.md` 与 `docs/plan.md`。
4. **时间线可观测**：每次阶段切换、难度升级或 `Other Models` 熔断时，调用 `record_activity` 写入阶段标签与模型池，方便在 Web Dashboard 审计额度消耗路径。

## 6. Gotchas & Anti-Patterns
- **严禁跳过 Step 1C 框架审核直接开工**：Claude 设计完 `SPEC.md` 后必须先经 `GPT-6.2 Astra` 审核边界与任务分级，避免带着架构缺陷进入多模型编码。
- **严禁用 Claude 写中低难度代码或无边界读大仓库**：长文档先交 `Gemini 4 Carbon` 压缩，中低难度交 `Cursor Models`，中高难度交 `GPT Plus`，把 Claude 滚动额度留给主力框架设计与最高难度攻坚。
- **严禁同模型自审**：Claude 写的架构与代码由 `GPT-6.2 Astra` 审；Cursor 写的代码由 `GPT-6.2 Astra` 审；GPT Plus 写的代码由 `Gemini 4`（核心高危逻辑由 `Claude`）交叉复核。
- **严禁忘记关回 Cursor Models**：应急触发一次 `Other Models` 后若忘记切回，后续 Tab/Agent 对话会迅速耗尽极少的外部池额度。
