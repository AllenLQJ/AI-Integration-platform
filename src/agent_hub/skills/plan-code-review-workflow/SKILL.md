---
name: plan-code-review-workflow
description: Quota-aware Plan → Code → Review → Real-world Acceptance → Merge & Cleanup workflow for multi-model coding through Agent Hub. Claude is the scarce controller (plans, adjudicates, merges, runs checks; does not edit code); Antigravity codes, GPT and borrowed-quota Claude review across families. Use when designing architecture, splitting and routing coding tasks, running cross-family reviews, doing real-environment acceptance, taking the small-change fast path, or merging and cleaning up Hub worktrees.
---
# Plan-Code-Review Multi-Model Workflow（额度优先分工版）

把一个需求按 **计划 → 编码 → 审核 → 实测验收 → 合并清理** 走完，分工由 §0 默认路由和 `references/roles.md` 的角色表决定。按第 7 节的三档风险（小改动 / 普通功能 / 核心模块）选择流程。与 `agent-hub-orchestrator`（HubGateway v1 MCP）配合使用。

## 0. 默认路由（日常只看这张）

| 场景 | 默认执行器 |
| :--- | :--- |
| 小改动、普通功能编码与返工 | `antigravity_hydrogen` |
| 中高难度、跨模块、本地调研 | `antigravity` |
| 互审（普通代码） | 与作者不同家族：Gemini 写的交 `antigravity_claude` 审，不可用时 `codex_sol` |
| 核心模块最终把关 | `codex`（Astra），`read_only`，最多 1 轮 |
| 两次失败后升级 | `codex_sol` → `antigravity_claude` → 总控裁决 |
| 外部资料调研 | `antigravity_hydrogen`（`delegate`，联网检索能力待实测） |

完整角色表、模型选用细则和无 Claude 时的替补分工在 `references/roles.md`：只在默认路由不适用（额度用完、家族冲突、安全类任务）时读它。

## 1. 角色与分工铁律

角色名对应的执行器与模型只写在 `references/roles.md`（唯一写具体模型名的地方）；其他章节、模板和 `docs/plan.md` 只用角色名。额度从紧到松：总控的 Claude 订阅 → GPT → Antigravity；能派给额度多的就不占更紧的。

### 分工铁律
1. **跨家族互审，禁止自审**：Antigravity 的 Hydrogen 与 Neon 同属 Gemini 家族，互相不审；Gemini 写的普通代码由 `antigravity_claude` 审，不可用时由 `codex_sol` 审。Claude（借用额度）与总控同属 Claude 家族，不得审 Claude 写的代码（含总控）；这类改动不安排 Claude 第二意见。核心模块在作者不是 Claude 时，先由 Claude（借用额度）审一轮，通过后再由核心审核（Astra）最终把关，不降级。GPT 升级档写的代码交给 Antigravity 审。
2. **升级链**：普通任务从普通编码（Hydrogen）起步；同一任务审核连续 2 轮不过，升到中高编码（Neon）；再连续 2 轮不过，升到 GPT（普通模块 Sol，核心模块 Astra）；仍不过，升到 Claude（借用额度，`antigravity_claude`）；仍不过则总控只裁决（拆小任务、换方案或请用户决定），不亲自改代码。中高任务从 Neon 起步。安全类返工（沙箱、权限、git 内部机制、持久化）直接交给 `antigravity_claude`，不必先过 Neon；其他返工从 Neon 起步。派任务时总控可判断「沙箱/权限/git/持久化」类任务直接从 `antigravity_claude` 起步（可，不是硬规则）。每档最多 2 轮审核后升档。
3. **审核轮数**：核心模块最多 1 轮审核，普通功能默认不设审核轮（见第 7 节）；需要审核且不过时，每一档最多 2 轮就升档，不在同一档打第三轮。设计审核最多 2 轮，之后由总控裁决。
4. **回复要短，总控只读结论**：审核只写结论 + P0/P1，不超过 15 行（P2 写进备注，不挡合并）。执行结果不超过 25 行。总控不把完整事件流拉进上下文。等待任务的具体操作见 `agent-hub-orchestrator` 第 4 步。
5. **总控不做机械活，也不做普通返工**：总控只做规划、关键裁决、合并与清理，以及本机代跑检查（这是例外：不派给模型）。不亲自改代码，不搬运 diff、不 `git apply`、不代为提交。能提交的执行器自行提交；不能提交的由备用代跑执行器代为提交。返工按升级链走（安全类见铁律 2）。
6. **额度保护**：按上面的额度优先级派发。总控的 Claude 不写代码，也不无边界漫游大仓库；其订阅额度不用于 `antigravity_claude`。GPT 不承接普通编码和中高编码；普通审核优先走 `antigravity_claude`，不可用时才用 `codex_sol`。

## 2. 阶段 1：计划

文书按档位：**小改动和普通功能不写 `SPEC.md` 和 `docs/plan.md`**，只用 Hub 的 work item 记录；只有核心模块或跨多任务的大功能才写 SPEC 和 plan，并走设计审核。

1. **调研**（需要时）：本地代码库调研读旧代码；外部资料调研查 SDK 文档、版本与破坏性变更、报错与选型（云端，读不到本地仓库）。两边写入 `docs/research-context.md`（现状、关键文件与符号、外部限制）。
2. **设计**：总控写 `SPEC.md`（`templates/SPEC.md`）和 `docs/plan.md`（`templates/plan.md`）。可先运行 `python scripts/init_pcr_handoff.py --feature <名称>` 生成骨架。plan 里每个任务必须写清：难度、角色、**只能改的文件范围**、验收命令、前置任务。
3. 设计时直接套用 §6 的「执行器限制与固定做法」（`references/executor-limits.md`），不要等审核来提醒。
4. **设计审核**：设计审核角色按 `templates/review-checklist.md` Part 0 审核。总控据结论在 `SPEC.md` 登记 `Approved` / `Revision Required`。未 `Approved` 不开工。

## 3. 阶段 2：编码

- **按依赖图派发**：一个任务的全部前置任务审核通过并合并到 main 后，才派发它（`edit_worktree` 默认从 main 的 HEAD 建工作区；批次模式传 `base_ref` 从 `stage/<batch>` 建）。
- **单一写入方**：路由表、全局 store、依赖与构建配置、设计令牌等共享入口文件，在 plan 里指定唯一写入任务；其他任务需要改时登记，由该任务的执行器修改，总控不代写。
- 编码者只拿 `SPEC.md` + 自己那条任务；完成后自行提交并报告 SHA。确实无法提交的执行器由代跑检查的备用执行器代为提交（见第 6 节），总控不代劳。派任务时，总控可判断「沙箱/权限/git/持久化」类任务直接从 `antigravity_claude` 起步（可，不是硬规则；见分工铁律 2）。
- 单测用夹具数据；依赖真实产物的验收单列为门禁任务（`G-*`）。

## 4. 阶段 3：审核

- **审什么**：每次审核必须给出精确 SHA 或完整 diff（含新增未跟踪文件）；对空 diff 一律不得给 `PASS`。材料如何交给审核方见 `agent-hub-orchestrator` 第 5 步。
- **谁来审**：按角色表。**核心模块**在 plan 里列明，默认包括：全局状态与持久化、事务回滚、鉴权与权限/沙箱、密钥、检索打分、外部模型流式调用。作者不是 Claude 时，先由 Claude（借用额度）审一轮，通过后由核心审核做最终把关，不降级；Claude 写的代码（含总控）不安排 Claude 第二意见。派发核心模块（含沙箱/权限/git/持久化）任务时，提示词必须附上 `templates/review-checklist.md` 的 Part S，核心审核按 Part S 逐条核对。普通代码（Gemini 写）按角色表换家族审。
- **代跑检查**：默认总控在本机终端对固定 SHA 执行，不派给模型；只读结尾几行。命令与备用代跑执行器的限制见 `agent-hub-orchestrator` 第 5 步。合并前跑哪些检查见第 8 节分层检查，不是每次都跑完整全量。
- 审核按 `templates/review-checklist.md` Part A；大 PR 加 Part B。P0/P1 按升级链派发（见分工铁律 2）。`relation` 写法见 `agent-hub-orchestrator` 第 5 步。

## 5. 阶段 4：实测验收（面向最终用户的改动必经，不能用单测和代码审核代替）

适用范围：改动面向最终用户（仪表盘、前端、真实外部依赖、真实文件输入）时必经下面的清单。Hub 内部改动（适配器、状态机、配置、文档）不走整张清单，改为用真实执行器冒烟一次：派一个最小任务，确认能跑 git、跑测试、写文件并提交，由总控独立核对结果。

代码审核和固定时钟的单测查不出真实使用中的问题。**全部任务合并后、交付前**，实测角色按 `references/acceptance-checklist.md` 的 8 项清单实际操作，逐项写出“操作步骤 → 实际结果”，附截图。发现的问题属于 §7「小改动」档的直接修复，否则回到阶段 2；修完只复测相关条目，总控最后抽查复核并给出交付结论。

## 6. 执行器限制与固定做法（设计时直接写进 plan）

设计时读 `references/executor-limits.md`，把对应做法直接写进 plan。要点：默认不开沙箱（Antigravity 的 seatbelt 与当前 agy 不兼容，见该文件），执行器自己跑测试并提交，总控本机重跑一次；`read_only` 只由提示词约束，`get_result` 出现 `workspace_modified` 时总控须核对；`merge_blocked=true` 时核对后才合并；审核快照和临时工作区放在仓库外。

## 7. 按风险分三档（默认入口）

先判档，再选流程。判档由总控在派发前定，写进 plan 任务行；拿不准就往高一档。目标是效率加少出错，审核轮数跟着风险走，不是所有任务走同一条链。

| 档位 | 判定（同时满足） | 流程 | 审核 |
| :--- | :--- | :--- | :--- |
| **小改动** | 不改 `SPEC.md` 契约、数据模型、权限规则；不碰核心模块；不新增依赖；约 3 个文件、150 行以内 | 总控可直接改（文案、配置、几行修复），或派普通编码；跑相关测试模块与 skill 同步检查；合并；清理 | 总控直接改时无需模型审核。派给执行器时只做总控本机检查，不另派审核 |
| **普通功能** | 适配器、新工具、前端、一般模块的新增或修改，不碰核心模块 | 一个执行器编码并自跑测试、自行提交；总控本机重跑相关测试一次；合并；清理 | 默认无单独审核轮，靠测试加总控检查。仅当 diff 含不易测的逻辑时，换家族审 1 轮 |
| **核心模块** | 全局状态与持久化、状态机（`service.py`、`store.py`）、数据丢失或失败静默路径、鉴权与权限、密钥 | 编码；总控本机跑完整全量；合并前再走一轮第二模型审核；清理 | 最多 1 轮（作者不是 Claude 时先 Claude 借用额度，再 Astra 最终把关；两者择一即可，时间紧只做 Astra）。**只有 P0/P1（数据丢失、fail-open、静默降级、永久卡死）阻塞合并**，其余写入已知限制，不再开第二轮 |

通用规则：
- **返工合并**：把一轮审核的所有意见合成一个返工任务，返工期间只跑相关测试文件，完整全量只在合并前跑一次。
- **升级链**仍按分工铁律 2，但"连续 2 轮审核不过才升档"只适用于核心模块；小改动和普通功能测试不过两次就换执行器。
- **批量**：用户一次批准一批目标后离开时，按 `references/batch-mode.md` 单会话推进：各条目从 `stage/<batch>` 建工作区，验过的候选用 `git update-ref` 带旧值快进 stage，不动 `main`、不推送；总控离线即停；批末全量通过后由用户裁决是否快进 `main`。
- **路线检查点**：开始长路线（多个任务的计划）前，先向用户确认目标和前提是否仍成立；做到一半发现收益不明显，立即停下来问，不要把路线做完。

## 8. 阶段 5：合并与清理（总控）

每个任务合并后立即清理，不要攒到最后：
1. 合并前检查 `merge_blocked`：不为 true 才合并。若为 true（`ref_integrity.status` 为 `changed`），由总控核对变化的分支是否为同期正常操作，确认后才合并，否则不合并并检查该任务。总控自己在任务运行期间合并 main 或删除其他任务分支会触发 `ref_integrity` 误报；此时核对变化的分支都是总控自己的操作即可放行，并在记录里注明。核对后放行、或裁决接受审核意见而不再派任务时，在该任务上登记处理结论（`record_activity`，`operation_id` 为 `attention.resolved`，见 `agent-hub-orchestrator`），看板随即把它移出「需处理」。
2. 合并到 main，确认该任务所需的代跑检查已通过。分层检查（怎么跑见 `agent-hub-orchestrator` 第 5 步；第 4 节只引用这里）：每个任务合并前，只需跑与改动文件对应的测试模块（几十秒）+ skill 同步检查；每一大步（一批相关任务）全部合并后，总控再在本机跑一次完整全量（Python 全量 + 前端 + 打包）。改动涉及核心模块（store / service / workspaces / verification / processes / 安全）时，合并前必须跑完整全量。完整全量未通过不得进入下一大步。
3. 在 `docs/plan.md` 把任务状态改为 `[x]`，填上合并后的 SHA。
4. 删除该任务的工作区与分支。未合并的分支不强删，先问用户。
5. 交付前无本需求残留的 `hub/`、`review/` 工作区与分支。

具体操作见 `agent-hub-orchestrator` 第 9 步。

## 9. 记录方式

`SPEC.md` 是静态契约，`docs/plan.md` 只维护任务表，过程记录用 Hub 的 `record_activity`。提交署名格式见 `references/records.md`。

## 10. 切换角色时的提示格式

阶段结束或需要升级时，按 `references/records.md` §10 的格式输出。

## 11. Gotchas
- **不要跳过实测验收**：本流程上一个项目在“验收 12/12 通过”后，实测又查出 7 个问题（生成中操作、删除后状态、白天时段图表、GBK 文件、多标签页、模型拒答统计、原始时间戳）。
- **不要让设计审核去发现执行器限制**：第 6 节的做法在设计时直接写进 plan。
- **不要把普通聊天回复当成审核通过**：审核结论必须列出实际核对过的文件。
- **不要攒着不清理**：上一个项目结束时残留 84 个工作区、77 个 `hub/` 分支，共约 15 GB。
