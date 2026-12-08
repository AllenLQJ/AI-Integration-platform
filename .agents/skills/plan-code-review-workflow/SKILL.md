---
name: plan-code-review-workflow
description: Enforce a quota-aware Plan → Code → Review → Real-world Acceptance → Merge & Cleanup workflow across Claude Pro (controller, architecture design, hardest core code), GPT Plus (GPT-6.2 Astra for plan and core review, GPT-6.2 Sol for mid-high coding, rework and routine review), Grok Build (routine and tiny edits) and Gemini Pro (Gemini 4 Neon for research, reviewing GPT-written code and first-pass real-world testing, Gemini 4 Hydrogen for check runs). Use when designing architecture, splitting and routing coding tasks, running cross-family reviews, doing real-environment acceptance, taking the small-change fast path, or merging and cleaning up Hub worktrees.
---
# Plan-Code-Review Multi-Model Workflow（四订阅分工版 v2）

把一个需求按 **计划 → 编码 → 审核 → 实测验收 → 合并清理** 走完，分工由下面的「角色表」决定。小改动走第 7 节的快速通道。与 `agent-hub-orchestrator`（HubGateway v1 MCP）配合使用。

## 1. 角色表（唯一写具体模型名的地方）

其他章节、模板和 `docs/plan.md` 使用**角色名**。换模型时更新本节和 Hub 的 `config.json`。

| 角色 | 负责什么 | 模型 | Hub 执行器 / 方式 |
| :--- | :--- | :--- | :--- |
| **总控** | 设计 `SPEC.md` 与 `docs/plan.md`、派发、裁决、最难的少量核心代码、合并与清理、实测复核 | Claude Opus 5.5 | 总控自己的会话（有终端和浏览器） |
| **调研** | 读长文档、SDK 手册、旧代码库，写 `docs/research-context.md` | Gemini 4 Neon | `antigravity`，`read_only` |
| **设计审核** | 审 `SPEC.md` 与 `docs/plan.md` | GPT-6.2 Astra | `codex`，`read_only`，`relation=review` |
| **普通编码** | 普通页面、补测试、修 P2、文案与无障碍、单文件极小改动 | Grok 4.7（关闭 Fast，默认；除非用户显式指定其他模型） | `grok_build`，`edit_worktree` |
| **中高编码** | 复杂逻辑、状态机、跨模块联调、所有返工 | GPT-6.2 Sol | `codex_sol`，`edit_worktree` |
| **最难核心** | 需要“改代码 → 跑测试 → 看报错 → 再修”闭环的少量核心 | Claude Opus 5.5 | 总控在自己的会话里直接做（Hub 的 `claude` 适配器不能跑终端） |
| **普通审核** | 审普通编码（Grok）写的代码 | GPT-6.2 Sol | `codex_sol`，`read_only`，`relation=review` |
| **核心审核** | 审核心模块（见第 4 节）和总控写的代码，不降级 | GPT-6.2 Astra | `codex`，`read_only`，`relation=review` |
| **GPT 代码审核** | 审 Sol / Astra 写的代码；大 PR 跨模块一致性 | Gemini 4 Neon | `antigravity`，`read_only`，`relation=review` |
| **代跑检查** | 固定 SHA 后跑类型检查、lint、测试、构建，只跑命令不改代码 | Gemini 4 Hydrogen | `antigravity_hydrogen`（见 `agent-hub-orchestrator` 的代跑流程） |
| **实测** | 按第 5 节清单实际操作 | Gemini 4 Neon 首轮，总控复核 | 先用 `list_agents` 确认 `antigravity` 能操作浏览器。需要浏览器替补时用 `muse`（`delegate`）或总控自己的浏览器。`muse` 遇登录、2FA 或验证码时暂停，进入 `waiting_for_user`，等待人工接管 |
| **远端委托** | 云端独立任务或资料收集，任务无需本地仓库 `cwd` | 由远端会话配置 | `grokbot`，`delegate`，不用于本地代码修改 |

### 模型选用细则

- **GPT**：GPT-6.2 Astra（`codex`）负责设计审核、核心审核、无 Claude 时的最难核心编码，以及低档连续 2 轮审核不过后的升档攻坚。GPT-6.2 Sol（`codex_sol`）负责中高编码、所有返工（`rework`）和普通审核（审 Grok 代码）。
- **Antigravity**：Gemini 4 Neon（`antigravity`）负责深度调研、GPT 代码审核和大 PR 跨模块一致性检查、无 Claude 时的总控设计与裁决，以及首轮复杂实测。Gemini 4 Hydrogen（`antigravity_hydrogen`）负责代跑检查、常规总控调度与清理，以及轻量核对。
- **Grok Build**：默认固定用 Grok 4.7（关闭 Fast），除非用户显式指定其他模型。计划阶段不用 Grok Build。
- `submit_task` 无 `model` 参数。模型由 Hub 的 `config.json` 按执行器静态绑定。

### 无 Claude 时的替补分工

1. 先用 `list_agents` 确认 `claude` 不可用，明确告知用户后再切换。
2. 由当前 Antigravity 会话担任总控。设计和裁决用 Gemini 4 Neon，日常派发和清理用 Gemini 4 Hydrogen。
3. 最难核心编码交给 GPT-6.2 Astra（`codex`，`edit_worktree`），由其自行跑终端测试并根据结果修正。少量高度依赖总控上下文的核心代码可由总控用 Gemini 4 Neon 直接修改。
4. 执行跨家族互审。Gemini 写的代码由 GPT 审，GPT 写的由 Gemini 审，Grok 写的由 GPT 审。

### 分工铁律
1. **跨家族互审，禁止自审**：Claude 和 Grok Build 写的由 GPT 审；GPT 写的由 Gemini 审。
2. **升级规则**：同一任务低档连续 2 轮审核不过，第 3 轮升一档执行（普通编码 → 中高编码 → 最难核心）。
3. **审核轮数上限**：设计审核和代码审核各最多 2 轮，之后由总控裁决。
4. **审核回复要短**：只写结论 + P0/P1，不超过 15 行；P2 写进备注，不挡合并。
5. **总控不做普通返工**：返工交给中高编码；总控只做规划、裁决和最难的少量核心。
6. **额度保护**：计划阶段不用 Grok Build；不用 Claude 写中低难度代码或无边界漫游大仓库。

## 2. 阶段 1：计划

1. **调研**（需要时）：调研角色把长文档、旧代码压缩成 `docs/research-context.md`（现状、关键文件与符号、外部限制）。
2. **设计**：总控写 `SPEC.md`（`templates/SPEC.md`）和 `docs/plan.md`（`templates/plan.md`）。可先运行 `python scripts/init_pcr_handoff.py --feature <名称>` 生成骨架。plan 里每个任务必须写清：难度、角色、**只能改的文件范围**、验收命令、前置任务。
3. 设计时直接套用第 6 节的「执行器限制与固定做法」，不要等审核来提醒。
4. **设计审核**：设计审核角色按 `templates/review-checklist.md` Part 0 审核。总控据结论在 `SPEC.md` 登记 `Approved` / `Revision Required`。未 `Approved` 不开工。

## 3. 阶段 2：编码

- **按依赖图派发**：一个任务的全部前置任务审核通过并合并到 main 后，才派发它（`edit_worktree` 从 main 的 HEAD 建工作区）。
- **单一写入方**：路由表、全局 store、依赖与构建配置、设计令牌等共享入口文件，在 plan 里指定唯一写入任务；其他任务需要改时登记，由总控统一修改。
- 编码者只拿 `SPEC.md` + 自己那条任务；完成后报告提交 SHA（能跑 git 的执行器）或由总控代为提交（见第 6 节）。
- 单测用夹具数据；依赖真实产物的验收单列为门禁任务（`G-*`）。

## 4. 阶段 3：审核

- **审什么**：每次审核必须给出精确 SHA 或完整 diff（含新增未跟踪文件）。`related_task_id` 只是关系记录，不会把实现的工作区挂给审核方；对空 diff 一律不得给 `PASS`。
- **谁来审**：按角色表。**核心模块**在 plan 里列明，默认包括：全局状态与持久化、事务与回滚、鉴权与权限、密钥处理、检索与打分、外部模型/API 流式调用。
- **代跑检查**：合并前由代跑检查角色在固定 SHA 上跑一次全量检查，输出归档。
- 审核按 `templates/review-checklist.md` Part A；大 PR 加 Part B。P0/P1 用 `relation=rework` 派回中高编码（或按升级规则升档）。

## 5. 阶段 4：实测验收（必经，不能用单测和代码审核代替）

代码审核和固定时钟的单测查不出真实使用中的问题。**全部任务合并后、交付前**，实测角色按下面清单实际操作，逐项写出“操作步骤 → 实际结果”，附截图：

1. **线上同款构建**：用生产构建或部署地址测试，并确认看到的是最新构建（版本号、构建时间或新功能可见）。
2. **真实时间**：按当前真实时钟运行；涉及时间的显示要在不同时段、跨天各看一次，不只看测试固定的时间点。
3. **真实外部依赖**：真实模型 / API，包括报错、超时、断网、限流、**拒答或答非所问**，确认失败时的兜底和统计口径都对。
4. **真实输入**：用户实际会给的文件（非 UTF-8 编码、大文件、空文件、扫描件）和超长输入、特殊字符。
5. **过程中操作**：加载、生成、上传过程中点击、停止、跳转、刷新。
6. **并发与状态**：多标签页同时使用、切换角色、刷新后状态是否保留且不互相覆盖。
7. **破坏性操作之后**：删除、撤销、重置后，界面提示和停留位置是否正确。
8. **目标设备与分辨率**：按 `SPEC.md` 承诺的范围。

发现的问题按严重程度登记：符合第 7 节条件的走快速通道修复，否则回到阶段 2。修完后只复测相关条目。总控最后抽查复核并给出交付结论。

## 6. 执行器限制与固定做法（设计时直接写进 plan）

| 限制 | 固定做法 |
| :--- | :--- |
| `grok_build`（Grok）不能运行命令，也不能提交 | 总控用 `get_result` 取完整 diff 和未跟踪文件，在主仓库以 main 为基点建 `review/<task_id>` 分支，`git apply` 后提交，得到待审 SHA |
| `codex` 沙箱可能不能联网 | 依赖在主仓库装一次；验证任务把 `node_modules` 等依赖目录链接进工作区，并在 plan 中登记 |
| `antigravity` 和 `antigravity_hydrogen` 的 `read_only` 只检出 HEAD | 审核材料必须附 SHA 或完整 diff |
| `muse` 和 `grokbot` 仅支持 `delegate`，Hub 无法强制只读 | 在委托中明确允许的操作范围 |
| `grokbot` 在云端运行，本机 `cwd` 不同步，无法直接修改本地仓库代码 | 将本地代码修改交给支持 `edit_worktree` 的执行器 |
| Hub 的 `claude` 适配器不能跑终端 | 需要测试闭环的核心任务由总控在自己的会话里做 |
| 代跑结果要能对上被审的代码 | 代跑任务先 `git checkout --detach <SHA>`，再用 `git rev-parse HEAD` 核对，不一致就失败退出；输出连同 SHA 归档 |

**审核快照和临时工作区放在仓库外**（例如 `~/.agent-hub/review/<项目>/`）。如果必须放在仓库内，同一提交里把该目录加进 `.gitignore`、测试和 lint 的排除配置，否则全量测试和 lint 会扫到它们而失败。

## 7. 小改动快速通道

同时满足以下条件时，不更新 `SPEC.md`，不走设计审核：
- 不改 `SPEC.md` 的契约、数据模型、权限规则；
- 不碰第 4 节列出的核心模块；
- 不新增依赖；
- 改动不超过约 3 个文件、150 行。

流程：普通编码（或中高编码）改 → 换一个模型家族审 1 轮 → 代跑检查 → 合并 → 清理。`docs/plan.md` 任务表里补一行即可。实测中发现的问题大多走这条通道。

## 8. 阶段 5：合并与清理（总控）

每个任务合并后立即执行，不要攒到最后：
1. 合并到 main，确认代跑检查通过。
2. 在 `docs/plan.md` 把任务状态改为 `[x]`，填上合并后的 SHA。
3. 删除该任务的工作区和分支：`git worktree remove <路径>`、`git branch -d hub/<task_id>`（以及 `review/<task_id>`），最后 `git worktree prune`。**未合并的分支不要强删**，先问用户。
4. 删除仓库外对应的审核快照。

**整个需求结束后用 Hub 自带的 `prune` 兜底清理**（之后可定期跑）。要用安装 Hub 的那个 Python 环境，系统自带的 `python3` 通常找不到 `agent_hub`：

```bash
<Hub 目录>/.venv/bin/python -m agent_hub prune --older-than 1          # 只预览，不删除
<Hub 目录>/.venv/bin/python -m agent_hub prune --older-than 1 --apply  # 确认后才删除
```

- 它清理 Hub 数据目录里**所有项目**的任务，不能只选某个项目。先把预览给用户看，同意后才加 `--apply`。
- 它按整组（同一工作项、父子或审核关系）处理：工作项还在活动时，单个任务仍按上面第 3 步手动清理。
- 会删除任务的结果文件、日志和大部分事件，需要保留的结果先另存。不处理 `review/` 分支和审核快照。
- 详细条件见 `agent-hub-orchestrator` 第 9 步。

全部交付后再检查一次：`git worktree list` 和 `git branch` 中不应残留本需求的 `hub/`、`review/` 条目。

## 9. 记录方式

- **`SPEC.md`** 是静态契约：编码中发现假设不成立，先在 §9 登记并让总控确认，再改代码。
- **`docs/plan.md` 只维护任务表**（状态、角色、文件范围、SHA）。过程记录（谁派发、谁审核、几轮、结论）用 Hub 的 `record_activity` 和事件流，不再手填交接日志。
- **提交署名**：总控代为提交时，标题只写改动本身，执行者和审核者写在尾注里，便于统计：
  ```
  fix: 入库时识别 GBK 编码

  Executed-by: GPT-6.2 Sol (codex_sol)
  Reviewed-by: Gemini 4 Neon (antigravity)
  Task: T2.4
  ```
  统计命令：`git log --format='%(trailers:key=Executed-by,valueonly)' | sort | uniq -c`

## 10. 切换角色时的提示格式

阶段结束或需要升级时，输出：

```markdown
> **[角色切换]**
> - **已完成**：<阶段与任务编号>
> - **下一步交给**：<角色名>（<执行器>）
> - **必带材料**：`SPEC.md`、`docs/plan.md` 的 Task #N、待审 SHA 或 diff[、错误日志]
> - **启动指令**：请先阅读 `SPEC.md` 与 Task #N，只改任务列出的文件范围……
```

## 11. Gotchas
- **不要跳过实测验收**：本流程上一个项目在“验收 12/12 通过”后，实测又查出 7 个问题（生成中操作、删除后状态、白天时段图表、GBK 文件、多标签页、模型拒答统计、原始时间戳）。
- **不要让设计审核去发现执行器限制**：第 6 节的做法在设计时直接写进 plan。
- **不要把普通聊天回复当成审核通过**：审核结论必须列出实际核对过的文件。
- **不要攒着不清理**：上一个项目结束时残留 84 个工作区、77 个 `hub/` 分支，共约 15 GB。
