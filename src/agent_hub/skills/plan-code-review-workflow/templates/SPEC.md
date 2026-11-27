# SPEC: <Feature / Refactor Name>

> **Architecture Author (Phase 1B)**: `Claude Pro (Opus 5.5 / Fable 5.2)`  
> **Architecture Reviewer (Phase 1C)**: `GPT Plus (GPT-6.2 Astra)`  
> **Research Input (Phase 1A)**: `docs/research-context.md` (produced by `Gemini Pro / Gemini 4 Carbon`, if applicable)  
> **Linked Plan**: `docs/plan.md`  
> **Work Item ID**: `<optional Hub work_item_id>`  
> **Spec Status**: `Draft (Claude)` | `Revision Required` | `Approved (GPT-6.2 Astra)` | `Amended`

---

## 1. 背景与目标（Goals）
- **要解决的问题**：<一句话说明核心痛点或业务需求>
- **核心目标**：
  1. <可验证目标 1>
  2. <可验证目标 2>

## 2. 明确非目标（Non-Goals / 边界红线）
- <明确本次不做的内容，防止 Code 阶段模型过度重构或范围蔓延>

## 3. 调研结论摘要（来自 Gemini 4 Carbon）
- **现有模块现状**：<关键文件路径、核心类/函数、依赖版本>
- **第三方 SDK / 外部限制**：<配额、协议限制、已知坑点>

## 4. 核心框架与模块设计（由 Claude 起草）
- **核心架构 / 数据流 / 状态机**：
  - `<Step 1 -> Step 2 -> Step 3>`
- **涉及文件清单**：
  | 文件路径 | 改动类型（新增/修改/删除） | 职责说明 |
  | :--- | :--- | :--- |
  | `path/to/file.py` | 修改 | <简述改动> |

## 5. 接口契约与数据模型（Contracts）
- **输入 / 输出 Schema**：
  ```json
  {
    "example_field": "type & constraint"
  }
  ```
- **兼容性要求**：<向后兼容 / 迁移策略 / 错误码约定>

## 6. 并发、异常与安全边界
- **并发与幂等性**：<锁粒度、重试幂等键、竞态防护>
- **失败模式与降级**：<超时、断网、空值、部分失败处理>
- **安全与权限**：<鉴权、输入校验、敏感信息脱敏>

## 7. 框架设计审核签核（Phase 1C — 由 GPT Plus / GPT-6.2 Astra 输出审核意见，总控或设计者登记签核结论）
- **审核结论**：`Pending` | `Approved` | `Revision Required`
- **架构风险与边界意见**：<汇总 GPT-6.2 Astra 对耦合度、并发安全、接口契约及任务难度分级的审核意见>
- **Claude 修订确认**：<若打回，记录修订要点；无阻断项则填 N/A>

## 8. 验收标准（Acceptance Criteria）
- [ ] 框架设计已由 `GPT-6.2 Astra` 审核签核（`Approved`）
- [ ] 功能验收：<具体行为断言>
- [ ] 自动化测试命令：`<例如 pytest tests/test_xxx.py -v>`
- [ ] 跨家族代码审查通过：`GPT-6.2 Astra`（审 Cursor/Claude 代码）+ `Gemini 4`（大 PR 一致性及 GPT 所写代码交叉复核）

## 9. 变更记录（Spec Amendments）
| 日期 | 变更原因 | 触发阶段/模型 | 变更摘要 |
| :--- | :--- | :--- | :--- |
| YYYY-MM-DD | 初版框架设计 | Plan-B / Claude | 初始架构与契约 |
