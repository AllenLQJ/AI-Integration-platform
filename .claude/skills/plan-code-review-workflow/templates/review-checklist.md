# Cross-Family Architecture & Code Review Checklist

> **原则**：强制跨家族交叉排雷，禁止同模型自审。

---

## Part 0: 框架设计审核（Phase 1C — `GPT Plus` · `GPT-6.2 Astra`）

> 适用对象：审核 **Claude（Opus 5.5 / Fable 5.2）** 产出的初版 `SPEC.md` 与 `docs/plan.md`，通过后才允许进入编码阶段。

### 必查维度
1. **架构合理性与边界清晰度**
   - [ ] 模块职责划分是否清晰，是否存在过度设计或隐性循环依赖？
   - [ ] `Non-Goals` 是否明确，能否防止后续编码阶段范围蔓延？
2. **契约与异常完备性**
   - [ ] 接口输入/输出 Schema、错误码、向后兼容与回滚方案是否完整闭合？
   - [ ] 并发竞态、幂等性（如 `request_id`）及安全权限边界是否提前考虑？
3. **难度分级与额度路由合理性**
   - [ ] `docs/plan.md` 中每条任务的难度分级（低/中低/中高/最高）与对应模型池（`Composer 2.5` / `Grok 4.7` / `GPT Plus` / `Claude Code`）是否合理？
   - [ ] 验收测试命令是否具体可执行？

### 审核输出格式
- **阻断级（必须 Claude 修订）**：设计漏洞 / 契约缺失 + 修改建议
- **建议级（可选优化）**：简化或解耦建议
- **最终结论**：`APPROVED` 或 `REVISION_REQUIRED`

---

## Part A: 代码逻辑、并发、安全与 Diff 审查（Phase 3A — `GPT Plus` · `GPT-6.2 Astra`）

> 适用对象：审查 **Cursor（Grok 4.7 / Composer 2.5）** 与 **Claude（Opus 5.5 / Fable 5.2）** 编写的代码。  
> **跨家族例外**：若该段代码由 **GPT Plus（中高难度开发）** 编写，常规逻辑交由 **Gemini 4 Neon / Carbon** 交叉审查，核心高危并发/安全逻辑交由 **Claude** 复核，严禁 GPT 自审。

### 审查输入准备
- [ ] 已附已签核的 `SPEC.md` 契约与验收标准
- [ ] 已附精确待审范围：精确 commit SHA / `hub/<task_id>` worktree 路径，或完整 `git diff` 补丁 **及新增未跟踪文件内容**（注意 `related_task_id` 不会自动切换工作树，且 `antigravity` `read_only` 只检出 `HEAD`）
- [ ] 已附最新本地测试输出

### 必查维度
1. **业务与规格一致性**
   - [ ] 实现是否 100% 满足 `SPEC.md` 目标且未越界修改 Non-Goals？
   - [ ] 边界值（空集合、None/null、0、超大输入、非法 UTF-8/路径）是否妥善处理？
2. **并发与状态安全**
   - [ ] 是否存在竞态条件、共享状态无锁写入、重入或死锁风险？
   - [ ] 外部调用/写入是否具备幂等性与合理超时？
3. **安全与鲁棒性**
   - [ ] 是否存在命令注入、路径穿越、越权访问或凭据/Cookie 泄露风险？
   - [ ] 异常是否被静默吞掉？失败路径是否 fail-closed？
4. **测试充分性**
   - [ ] 新增/修改逻辑是否具备对应回归测试，而非只测 happy path？

### 审查输出格式
- **已审文件清单**：明确列出本次实际核对过的文件路径（若 diff 与未跟踪文件为空，必须拒绝给出 `PASS`）
- **阻断级（P0 / P1，必须 Rework）**：`[文件:行号]` 问题描述 + 复现条件 + 修复建议
- **建议级（P2，可选优化）**：`[文件:行号]` 建议说明
- **最终结论**：`PASS` 或 `REWORK`（若为 `REWORK`，指定派回 `[Composer 2.5]` / `[Grok 4.7]` / `[GPT Plus]` / `[Claude Code]`）

---

## Part B: 超大 PR 跨模块一致性与发布交付（Phase 3B — `Gemini Pro` · `Gemini 4 Neon` / `Carbon`）

> 适用对象：跨多模块、改动文件多或涉及协议/配置/文档联动的 PR，以及 GPT Plus 所写代码的跨家族复核。

### 必查维度
1. **跨模块一致性**：调用方与被调用方的函数签名、错误码、枚举值、配置文件样例（如 `config.example.json`）是否全部同步？
2. **接口契约核对**：代码实现是否与 `SPEC.md`、MCP 工具声明及 `README.md` / `README.zh-CN.md` 描述一致？
3. **Skill / 镜像一致性**：若修改了 `skills/`，是否已运行 `python scripts/sync_skills.py --check` 验证同步？

### 交付产出（要求 Gemini 4 直接生成）
1. **PR Description**：变更背景、核心改动摘要、测试证据、风险与回滚方式。
2. **Changelog 条目**：面向维护者/用户的简洁变更日志。
