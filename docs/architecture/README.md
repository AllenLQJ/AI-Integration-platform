# Agent Hub 核心架构文档索引

本目录记录 Agent Hub 的核心运行时架构、状态流转与并发约束，所有内容以当前仓库源码为唯一事实来源。

## 文档目录与适用范围

| 文档 | 适用范围 | 对应核心源码 / 规范 |
| --- | --- | --- |
| [task-state-machine.md](task-state-machine.md) | 任务生命周期、看门狗、重启恢复与工作区占用 | `src/agent_hub/models.py`、`src/agent_hub/store.py`、`src/agent_hub/scheduler.py`、`src/agent_hub/service.py` |
| [controller-lease.md](controller-lease.md) | 工作项主控租约、epoch 围栏、锁集合与接管 | `src/agent_hub/verification.py`、`src/agent_hub/work_items.py`、`src/agent_hub/service.py`、`src/agent_hub/mcp_server.py` |
| [batch-flow.md](batch-flow.md) | 批次推进单条目循环、沙箱验收、送审与 CAS 合入 | `src/agent_hub/deliver.py`、`.agents/skills/plan-code-review-workflow/references/batch-mode.md` |

## 维护规则

1. **同步更新**：修改任务状态集合、看门狗/重启恢复逻辑、主控租约/锁集合解析，或`agent-hub deliver` 流程时，必须同步更新对应文档与 Mermaid 图，单篇保持在约 120 行以内，突出设计选择、约束与异常路径。
2. **路径引用约定**：反引号中含 `/` 且以 `.py` 或 `.md` 结尾的仓库相对路径（如 `src/agent_hub/models.py`），必须真实存在。
3. **符号引用约定**：反引号中以 `agent_hub.<module>.<symbol>`、`agent_hub.<module>.<Class>.<method>` 或 `scripts.<module>.<symbol>` 形式书写的引用（如 `agent_hub.store.Store.recover`），必须能在对应源文件中通过 AST 解析找到定义。
4. **防过期测试（`tests/test_architecture_docs.py`）**：
   - 解析 `docs/architecture/task-state-machine.md` 中 `stateDiagram-v2` 的状态集合，与代码中的 `queued`、`agent_hub.store.WORKER_HELD_STATES`、`agent_hub.models.TERMINAL` 及 `agent_hub.gateway.result_fields` 做双向比对，缺状态或出现不存在的状态均会失败。
   - 解析 `stateDiagram-v2` 的迁移边集合，与 `tests/test_architecture_docs.py` 中经源码核实的完整允许迁移边集合 `ALLOWED_STATE_TRANSITIONS` 做双向完全比对（多出或缺少任意一条均会失败）；代码新增或删除状态迁移时，必须同步更新 `docs/architecture/task-state-machine.md` 的状态图与 `ALLOWED_STATE_TRANSITIONS`。
   - 校验 `docs/architecture/` 下所有文档中的路径引用与符号引用是否有效。
   - 校验本索引列出的文档均存在，且 `docs/architecture/` 下每篇文档（除 `README.md` 外）均已在本索引列出。
