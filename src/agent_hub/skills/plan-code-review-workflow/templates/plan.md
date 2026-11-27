# Execution Plan & Model Handoff Ledger (`docs/plan.md`)

> **Feature**: `<Feature / Refactor Name>`  
> **Spec Ref**: `SPEC.md` (Claude 起草 → GPT-6.2 Astra 审核签核)  
> **Work Item ID**: `<optional Hub work_item_id>`  
> **Branch / Worktree**: `<branch or hub/<task_id>>`  
> **Current Stage**: `Plan-Research` | `Plan-Design(Claude)` | `Plan-Review(GPT)` | `Code-LowMid(Cursor)` | `Code-MidHigh(GPT)` | `Code-Highest(Claude)` | `Review-Logic` | `Review-PR` | `Done`

---

## 1. 任务拆解与难度分级路由（Claude 起草 → GPT-6.2 Astra 复核）

> **难度分级路由标签约定**：
> - `[Composer 2.5]`：Cursor 自家池 — **低难度**（小改 / 单测 / UI 样式）
> - `[Grok 4.7]`：Cursor 自家池（**关闭 Fast**）— **中低难度**（多文件常规开发与 Agent 循环）
> - `[GPT Plus]`：GPT-6.2 Astra / Sol — **中高难度**（复杂业务逻辑、中等深度多文件实现）
> - `[Claude Code]`：Claude Pro CLI（`Opus 5.5` / `Fable 5.2`）— **最高难度**（极难 Bug / 核心重构 / 终端测试闭环）

| ID | 状态 | 难度级别 | 任务描述 | 预分配模型池 | 涉及文件范围 | 验收命令 / 检查点 |
| :--- | :---: | :---: | :--- | :--- | :--- | :--- |
| T1 | `[ ]` | 中低 | <常规脚手架/接口接入> | `[Grok 4.7]` | `src/...` | `pytest tests/...` |
| T2 | `[ ]` | 中高 | <复杂业务逻辑/状态流转> | `[GPT Plus]` | `src/...` | `pytest tests/...` |
| T3 | `[ ]` | 最高 | <核心抽象重构/疑难并发攻坚> | `[Claude Code]` | `src/...` | `pytest -q` |
| T4 | `[ ]` | 低 | <补齐单测/UI 样式微调> | `[Composer 2.5]` | `tests/...` | `pytest tests/...` |

---

## 2. 模型交接日志（每次切换模型前必填）

> 离开当前模型前必须补齐一行，确保下一模型零损耗接手（切入 Claude Code CLI 前必须附带精确复现命令）。

| 时间 | 阶段 | 离开模型 | 下一模型 | 改动文件 / Commit | 测试命令与真实结果 | 遗留卡点 / 交接说明 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| YYYY-MM-DD HH:MM | Plan-B | Claude (Opus 5.5 / Fable 5.2) | GPT Plus (GPT-6.2 Astra) | `SPEC.md`, `docs/plan.md` | N/A | 初版框架设计与难度分级已就绪，请 GPT Plus 审核签核 |

---

## 3. Cursor `Other Models` 熔断登记表（严格受控）

> 仅在 `Grok 4.7` 连续失败 ≥ 2 轮且必须在 IDE 内改多文件（不便切 GPT Plus 或 Claude Code CLI）时允许登记并单次调用，用完立刻切回 `Cursor Models`。

| 时间 | 关联任务 | Grok 4.7 卡死表现 | 为何不切 GPT Plus / Claude CLI | 临时调用模型 | 是否已切回 Cursor Models |
| :--- | :--- | :--- | :--- | :--- | :---: |
| — | — | — | — | — | `[ ]` |

---

## 4. 跨家族审核与审查签核（Cross-Family Sign-off）

- **Plan-C（框架设计审核）**
  - 审核模型：`GPT Plus (GPT-6.2 Astra)`（审核 Claude 的框架设计）
  - 审核结论：`Pending` | `Approved` | `Revision Required`
  - 备注：<填写>
- **Review-A（代码逻辑 / 并发 / 安全 / `git diff` 审查）**
  - 审查模型：`GPT Plus (GPT-6.2 Astra)`（审 Cursor 与 Claude 代码；GPT 自写代码改由 `Gemini 4` / 核心高危部分由 `Claude` 交叉复核）
  - 审查结论：`Pending` | `Pass` | `Rework Required`
  - 关键意见与修复 Commit：<填写>
- **Review-B（超大 PR 跨模块一致性 / 接口契约 / PR 描述与 Changelog）**
  - 审查模型：`Gemini Pro (Gemini 4 Neon / Carbon)`
  - 审查结论：`Pending` | `Pass` | `N/A (Small PR)`
  - PR 描述与变更日志位置：<填写>
