---
name: plan-code-review-workflow
description: Enforce a quota-aware Plan → Code → Review → Real-world Acceptance → Merge & Cleanup workflow. Claude is the scarce controller (planning, key decisions, merge and cleanup, and last-resort code only after the GPT escalation tier still fails review). GPT is next (design review, core review, and escalation coding). Cursor grok_build and Antigravity take ordinary coding, mid-high coding, rework, cross-family ordinary review, local-repo research, and first-pass testing. Grok Bot does external research. Use when designing architecture, splitting and routing coding tasks, running cross-family reviews, doing real-environment acceptance, taking the small-change fast path, or merging and cleaning up Hub worktrees.
---
# Plan-Code-Review Multi-Model Workflow（额度优先分工版）

把一个需求按 **计划 → 编码 → 审核 → 实测验收 → 合并清理** 走完，分工由下面的「角色表」决定。小改动走第 7 节的快速通道。与 `agent-hub-orchestrator`（HubGateway v1 MCP）配合使用。

## 1. 角色表（唯一写具体模型名的地方）

其他章节、模板和 `docs/plan.md` 使用**角色名**。换模型时更新本节和 Hub 的 `config.json`。

| 角色 | 负责什么 | 模型 | Hub 执行器 / 方式 |
| :--- | :--- | :--- | :--- |
| **总控** | 规划、关键裁决、合并与清理、实测抽查复核。不写普通代码 | Claude Opus 5.5 | 总控自己的会话（有终端和浏览器） |
| **本地代码库调研** | 读本地仓库与旧代码，写入 `docs/research-context.md` 的代码库部分 | Gemini 4 Neon | `antigravity`，`read_only` |
| **外部资料调研** | SDK 文档、版本与破坏性变更、报错检索、选型对比 | Grok Bot | `grokbot`，`delegate`（云端，读不到本地仓库） |
| **设计审核** | 审 `SPEC.md` 与 `docs/plan.md` | GPT-6.2 Astra | `codex`，`read_only`，`relation=review` |
| **普通编码** | 普通页面、补测试、修 P2、文案与无障碍、单文件极小改动。可在 Seatbelt 沙箱内于工作区跑命令、跑测试并自行 `git commit` | Grok 4.7 Medium（关闭 Fast。Hub `config.json` 里 `grok_build` 固定 `args: ["--model","grok-4.7-medium"]`，否则 Cursor 默认 Auto 可能选到其他家族） | `grok_build`，`edit_worktree` |
| **中高编码** | 复杂逻辑、状态机、跨模块联调，以及所有返工。中高任务从这里起步 | Gemini 4 Neon | `antigravity`，`edit_worktree` |
| **普通审核** | 审 Cursor（`grok_build`）写的普通代码。Grok 与 Gemini 互审 | Gemini 4 Neon | `antigravity`，`read_only`，`relation=review` |
| **普通审核** | 审 Antigravity 写的普通代码 | Grok 4.7 Medium（与普通编码同一固定方式） | `grok_build`，`read_only`，`relation=review` |
| **核心审核** | 核心模块无论谁写都不降级：全局状态与持久化、事务回滚、鉴权与权限/沙箱、密钥、检索打分、外部模型流式调用 | GPT-6.2 Astra | `codex`，`read_only`，`relation=review` |
| **升级档（普通模块）** | 普通模块经中高编码仍连续 2 轮审核不过后的编码 | GPT-6.2 Sol | `codex_sol`，`edit_worktree` |
| **升级档（核心模块）** | 核心模块经中高编码仍连续 2 轮审核不过后的编码 | GPT-6.2 Astra | `codex`，`edit_worktree` |
| **最后兜底** | 升级档仍审核不过时，总控亲自改代码 | Claude Opus 5.5 | 总控会话（Hub 的 `claude` 适配器不能跑终端） |
| **代跑检查** | 固定 SHA 后跑类型检查、lint、测试、构建。给不能自行提交的执行器（如 `codex` 沙箱写不了 git 索引）代为提交 | Gemini 4 Hydrogen | `antigravity_hydrogen`（见 `agent-hub-orchestrator` 的代跑流程） |
| **实测** | 按第 5 节清单实际操作 | Gemini 4 Neon 首轮，总控抽查复核 | `antigravity`。需要浏览器替补时用 `muse`（`delegate`）。`muse` 遇登录、2FA 或验证码时暂停，进入 `waiting_for_user`，等待人工接管 |

### 模型选用细则

额度从紧到松。能派给额度多的就不要占用更紧的：

- **Claude 最珍贵**：只做总控（规划、关键裁决、合并与清理）。不写普通代码。只在升级链最后一档、连 GPT Astra 都改不好时，才由总控亲自改代码。
- **GPT 第二珍贵**：只做重要审核（设计审核、核心审核）和升级档编码。
- **Cursor（`grok_build`）与 Antigravity 额度多**：普通编码、中高编码、返工、普通互审、本地代码库调研和首轮实测，能派就派。**Grok Bot 额度充足**，外部资料调研交给它。
- 两个 Antigravity Pro 账号由用户手动切换，本 skill 不管。
- `submit_task` 无 `model` 参数。模型由 Hub 的 `config.json` 按执行器静态绑定。`grok_build` 必须写 `args: ["--model","grok-4.7-medium"]`（关闭 Fast）。

### 无 Claude 时的替补分工

1. 先用 `list_agents` 确认 `claude` 不可用，明确告知用户后再切换。
2. 由当前 Antigravity 会话担任总控（规划、关键裁决、合并与清理）。两个 Pro 账号仍由用户手动切换。
3. 升级链止于 GPT 升级档（普通模块 `codex_sol`，核心模块 `codex`，均为 `edit_worktree`），没有 Claude 兜底；GPT 档仍不过时由 Antigravity 总控裁决（拆小任务、改方案或请用户决定）。Antigravity 总控不承接普通编码、中高编码与返工。
4. 跨家族互审保持不变：Grok 与 Gemini 互审普通代码；核心模块仍由 Astra 审，不降级；Grok Bot 不审 Cursor 的代码。

### 分工铁律
1. **跨家族互审，禁止自审**：Cursor（Grok）与 Antigravity（Gemini）互审普通代码。核心模块无论谁写都由核心审核审，不降级。GPT 升级档写的代码交给 Antigravity 审。Grok Bot 不得审 Cursor 的代码（同属 Grok 家族）。
2. **升级链**：普通任务从普通编码（Cursor）起步；同一任务审核连续 2 轮不过，升到中高编码（Neon）；再连续 2 轮不过，升到 GPT（普通模块 Sol，核心模块 Astra）；仍不过，由 Claude 总控亲自改。中高任务与所有返工从 Neon 起步。每档最多 2 轮审核后升档。
3. **审核轮数**：代码审核每一档最多 2 轮，不过就升档，不在同一档打第三轮。设计审核最多 2 轮，之后由总控裁决。
4. **回复要短，总控只读结论**：审核只写结论 + P0/P1，不超过 15 行（P2 写进备注，不挡合并）。执行结果不超过 25 行。总控不把完整事件流拉进上下文；等待时用 `wait_for_task` 的 `after_seq`，或只看任务状态。
5. **总控不做机械活，也不做普通返工**：总控只做规划、关键裁决、合并与清理，以及升级链最后一档的亲自改代码。不搬运 diff、不 `git apply`、不代为提交。能提交的执行器自行提交；不能提交的交给代跑检查。返工按升级链走。
6. **额度保护**：按上面的额度优先级派发。Claude 不写普通代码，也不无边界漫游大仓库。GPT 不承接普通编码、中高编码和普通审核。

## 2. 阶段 1：计划

1. **调研**（需要时）：本地代码库调研读旧代码；外部资料调研查 SDK 文档、版本与破坏性变更、报错与选型（云端，读不到本地仓库）。两边写入 `docs/research-context.md`（现状、关键文件与符号、外部限制）。
2. **设计**：总控写 `SPEC.md`（`templates/SPEC.md`）和 `docs/plan.md`（`templates/plan.md`）。可先运行 `python scripts/init_pcr_handoff.py --feature <名称>` 生成骨架。plan 里每个任务必须写清：难度、角色、**只能改的文件范围**、验收命令、前置任务。
3. 设计时直接套用第 6 节的「执行器限制与固定做法」，不要等审核来提醒。
4. **设计审核**：设计审核角色按 `templates/review-checklist.md` Part 0 审核。总控据结论在 `SPEC.md` 登记 `Approved` / `Revision Required`。未 `Approved` 不开工。

## 3. 阶段 2：编码

- **按依赖图派发**：一个任务的全部前置任务审核通过并合并到 main 后，才派发它（`edit_worktree` 从 main 的 HEAD 建工作区）。
- **单一写入方**：路由表、全局 store、依赖与构建配置、设计令牌等共享入口文件，在 plan 里指定唯一写入任务；其他任务需要改时登记，由该任务的执行器修改，总控不代写。
- 编码者只拿 `SPEC.md` + 自己那条任务；完成后自行提交并报告 SHA。确实无法提交的执行器由代跑检查代为提交（见第 6 节），总控不代劳。
- 单测用夹具数据；依赖真实产物的验收单列为门禁任务（`G-*`）。

## 4. 阶段 3：审核

- **审什么**：每次审核必须给出精确 SHA 或完整 diff（含新增未跟踪文件）。`related_task_id` 只是关系记录，不会把实现的工作区挂给审核方；对空 diff 一律不得给 `PASS`。
- **谁来审**：按角色表。**核心模块**在 plan 里列明，默认包括：全局状态与持久化、事务回滚、鉴权与权限/沙箱、密钥、检索打分、外部模型流式调用。无论谁写都由核心审核审，不降级。
- **代跑检查**：合并前由代跑检查角色在固定 SHA 上跑一次全量检查，输出归档。
- 审核按 `templates/review-checklist.md` Part A；大 PR 加 Part B。P0/P1 用 `relation=rework` 按升级链派发（普通任务的返工从中高编码起；同一档连续 2 轮审核不过再升到下一档）。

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
| `grok_build` 可在 Cursor Seatbelt 沙箱内于工作区跑命令与 `git commit` | Hub 不额外放行目录。沙箱拦截 `.git` 的 `config` / `hooks` / `info`，但 git 对象与分支引用可写；合并前核对 SHA。Hub 收尾若发现非本任务分支变化（`ref_integrity.status=changed`）会隔离工作区并设 `merge_blocked=true`，总控核对后才能合并。仓库启用 `extensions.worktreeConfig` 时 Shell 被禁止。沙箱内 `/tmp` 不可写，Hub 已为任务设置 `TMPDIR`；沙箱也禁止新建名为 `.git`、`.cursor`、`.claude` 的目录，依赖这类目录的测试由代跑检查在沙箱外运行，不因此阻塞提交 |
| `codex` 沙箱可能不能联网，也可能写不了 git 索引而无法提交 | 依赖在主仓库装一次；验证任务把 `node_modules` 等依赖目录链接进工作区，并在 plan 中登记。无法提交时由代跑检查（`antigravity_hydrogen`）代为提交，总控不代劳 |
| `antigravity` 和 `antigravity_hydrogen` 的 `read_only` 只检出 HEAD | 审核材料必须附 SHA 或完整 diff |
| `muse` 和 `grokbot` 仅支持 `delegate`，Hub 无法强制只读 | 在委托中明确允许的操作范围 |
| `grokbot` 在云端运行，读不到本地仓库 | 只做外部资料调研（SDK 文档、版本与破坏性变更、报错检索、选型对比）。不改本地代码，也不审 Cursor 的代码 |
| Hub 的 `claude` 适配器不能跑终端 | 升级链最后一档由总控在自己的会话里改，不派给 `claude` 适配器 |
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
1. 合并前用 get_result 确认 `ref_integrity.status` 不是 `changed`（`merge_blocked` 不为 true）；若为 changed，由总控核对变化的分支是否为同期正常操作，确认后才合并，否则不合并并检查该任务。
2. 合并到 main，确认代跑检查通过。
3. 在 `docs/plan.md` 把任务状态改为 `[x]`，填上合并后的 SHA。
4. 删除该任务的工作区和分支：`git worktree remove <路径>`、`git branch -d hub/<task_id>`（以及 `review/<task_id>`），最后 `git worktree prune`。**未合并的分支不要强删**，先问用户。
5. 删除仓库外对应的审核快照。

**整个需求结束后用 Hub 自带的 `prune` 兜底清理**（之后可定期跑）。要用安装 Hub 的那个 Python 环境，系统自带的 `python3` 通常找不到 `agent_hub`：

```bash
<Hub 目录>/.venv/bin/python -m agent_hub prune --older-than 1          # 只预览，不删除
<Hub 目录>/.venv/bin/python -m agent_hub prune --older-than 1 --apply  # 确认后才删除
```

- 它清理 Hub 数据目录里**所有项目**的任务，不能只选某个项目。先把预览给用户看，同意后才加 `--apply`。
- 它按整组（同一工作项、父子或审核关系）处理：工作项还在活动时，单个任务仍按上面第 4 步手动清理。
- 会删除任务的结果文件、日志和大部分事件，需要保留的结果先另存。不处理 `review/` 分支和审核快照。
- 详细条件见 `agent-hub-orchestrator` 第 9 步。

全部交付后再检查一次：`git worktree list` 和 `git branch` 中不应残留本需求的 `hub/`、`review/` 条目。

## 9. 记录方式

- **`SPEC.md`** 是静态契约：编码中发现假设不成立，先在 §9 登记并让总控确认，再改代码。
- **`docs/plan.md` 只维护任务表**（状态、角色、文件范围、SHA）。过程记录（谁派发、谁审核、几轮、结论）用 Hub 的 `record_activity` 和事件流，不再手填交接日志。
- **提交署名**：执行器自行提交，或代跑检查代为提交时，标题只写改动本身，执行者和审核者写在尾注里（角色名 + 执行器，模型名只出现在第 1 节），便于统计：
  ```
  fix: 入库时识别 GBK 编码

  Executed-by: 普通编码 (grok_build)
  Reviewed-by: 普通审核 (antigravity)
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
