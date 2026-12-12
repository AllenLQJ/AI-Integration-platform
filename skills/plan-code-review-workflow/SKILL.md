---
name: plan-code-review-workflow
description: Enforce a quota-aware Plan → Code → Review → Real-world Acceptance → Merge & Cleanup workflow. Claude is the scarce controller (planning, key decisions, merge and cleanup, local check runs, and adjudication only; it does not edit code). Borrowed-quota Claude (Antigravity quota and Cursor quota) does core-review second opinions, ordinary cross-family review, security rework, and the coding tier after GPT. GPT is next (design review, final core review, and escalation coding). Cursor grok_build and Antigravity take ordinary coding, mid-high coding, other rework, cross-family ordinary review, local-repo research, and first-pass testing. Grok Bot does external research. Use when designing architecture, splitting and routing coding tasks, running cross-family reviews, doing real-environment acceptance, taking the small-change fast path, or merging and cleaning up Hub worktrees.
---
# Plan-Code-Review Multi-Model Workflow（额度优先分工版）

把一个需求按 **计划 → 编码 → 审核 → 实测验收 → 合并清理** 走完，分工由下面的「角色表」决定。按第 7 节的三档风险（小改动 / 普通功能 / 核心模块）选择流程。与 `agent-hub-orchestrator`（HubGateway v1 MCP）配合使用。

## 0. 默认路由（日常只看这张）

| 场景 | 默认执行器 |
| :--- | :--- |
| 小改动、普通功能编码与返工 | `grok_build`（额度最多） |
| 中高难度、跨模块、本地调研 | `antigravity` |
| 互审（普通代码） | 与作者不同家族：Cursor ↔ Antigravity |
| 核心模块最终把关 | `codex`（Astra），`read_only`，最多 1 轮 |
| 两次失败后升级 | `codex_sol` → `antigravity_claude` → 总控裁决 |
| 外部资料调研 | `grokbot` |

下面第 1 节的完整角色表是备用与细则：只在默认路由不适用（额度用完、家族冲突、安全类任务）时查它。

## 1. 角色表（唯一写具体模型名的地方）

其他章节、模板和 `docs/plan.md` 使用**角色名**。同系列升级只改 Hub 的 `config.json`，重启后台后用 `list_agents` 核对。下表列出目标模型系列。若未返回模型，检查对应执行器的 `model` 或 `args`。Auto 或未指定时，不能仅凭执行器名认定模型家族或独立审核资格。

| 角色 | 负责什么 | 模型 | Hub 执行器 / 方式 |
| :--- | :--- | :--- | :--- |
| **总控** | 规划、关键裁决、合并与清理、本机代跑检查、实测抽查复核。不写代码 | Claude Opus | 总控自己的会话（有终端和浏览器） |
| **本地代码库调研** | 读本地仓库与旧代码，写入 `docs/research-context.md` 的代码库部分 | Gemini Neon | `antigravity`，`read_only` |
| **外部资料调研** | SDK 文档、版本与破坏性变更、报错检索、选型对比 | Grok Bot | `grokbot`，`delegate`（云端，读不到本地仓库） |
| **设计审核** | 审 `SPEC.md` 与 `docs/plan.md` | GPT Astra | `codex`，`read_only`，`relation=review` |
| **普通编码** | 普通页面、补测试、修 P2、文案与无障碍、单文件极小改动。可在工作区跑命令、跑测试并自行 `git commit`（默认不开沙箱，见第 6 节） | Grok Medium（关闭 Fast。Hub `config.json` 里 `grok_build` 通过 `args` 的 `--model` 显式指定模型，否则 Cursor 默认 Auto 可能选到其他家族） | `grok_build`，`edit_worktree` |
| **中高编码** | 复杂逻辑、状态机、跨模块联调，以及安全类以外的返工。中高任务从这里起步 | Gemini Neon | `antigravity`，`edit_worktree` |
| **普通审核** | 审 Cursor（`grok_build`）写的普通代码。Grok 与 Gemini 互审 | Gemini Neon | `antigravity`，`read_only`，`relation=review` |
| **普通审核** | 审 Antigravity 写的普通代码 | Grok Medium（与普通编码同一固定方式） | `grok_build`，`read_only`，`relation=review` |
| **Claude（借用额度）** | 审 Neon 写的普通代码（与 Cursor 审 Antigravity 并列，按额度宽松程度选）。核心模块的第二意见（作者不是 Claude 时）：通过后再交核心审核最终把关。不得审 Claude 写的代码（含总控）。不使用总控的 Claude 订阅额度 | Claude Opus Medium | `cursor_claude`（`grok_build` 命名实例，用 Cursor 额度） |
| **Claude（借用额度）** | 审 Cursor 写的普通代码（与 Antigravity 审 Cursor 并列，按额度宽松程度选）。核心模块的第二意见（作者不是 Claude 时）。安全类返工（沙箱、权限、git 内部机制、持久化）直接交给这里，不必先过 Neon。升级链在 GPT 之后的编码档。总控可判断沙箱/权限/git/持久化类任务直接从这里起步。不得审 Claude 写的代码（含总控）。不使用总控的 Claude 订阅额度 | Claude Opus Medium | `antigravity_claude`（antigravity，用 Antigravity 额度） |
| **核心审核** | 核心模块的最终把关，不降级：全局状态与持久化、事务回滚、鉴权与权限/沙箱、密钥、检索打分、外部模型流式调用。作者不是 Claude 时，须先过 Claude（借用额度）第二意见 | GPT Astra | `codex`，`read_only`，`relation=review` |
| **升级档（普通模块）** | 普通模块经中高编码仍连续 2 轮审核不过后的编码 | GPT Sol | `codex_sol`，`edit_worktree` |
| **升级档（核心模块）** | 核心模块经中高编码仍连续 2 轮审核不过后的编码 | GPT Astra | `codex`，`edit_worktree` |
| **链末裁决** | Claude（借用额度，`antigravity_claude`）仍审核不过时，总控只裁决（拆小任务、换方案或请用户决定），不亲自改代码 | （同总控，不另派模型） | 总控自己的会话（不派 Hub 的 `claude` 适配器） |
| **代跑检查** | 默认由总控在本机自己的终端跑：固定 SHA 的 `git checkout --detach` 或建只读检出，`git rev-parse HEAD` 核对后跑 typecheck / lint / test / build；只读结尾几行，不派给模型。理由：省额度、不会提前结束、结果不可被执行器伪造。沙箱重新打开后不能自行提交的执行器仍由备用执行器代为提交，总控不代劳 | 默认不派模型（总控本机）。备用：Gemini Hydrogen，仅总控不在场时；其结果不能替代总控本机结果 | 默认总控本机终端。备用 `antigravity_hydrogen`（见 `agent-hub-orchestrator` 第 5 步） |
| **实测** | 按第 5 节清单实际操作 | Gemini Neon 首轮，总控抽查复核 | `antigravity`。需要浏览器替补时用 `muse`（`delegate`）。`muse` 遇登录、2FA 或验证码时暂停，进入 `waiting_for_user`，等待人工接管 |

### 模型选用细则

额度从紧到松。能派给额度多的就不要占用更紧的：

- **总控的 Claude 订阅最珍贵**：只做总控（规划、关键裁决、合并与清理、本机代跑检查）。不写代码。`antigravity_claude` 与 `cursor_claude` 不使用这份订阅额度。
- **Claude（借用额度）**：`antigravity_claude`（Antigravity 额度）与 `cursor_claude`（Cursor 额度），模型见角色表。日常不只是升级链最后一档：核心审核的第二意见；普通审核（与 Cursor↔Antigravity 互审并列，按额度宽松程度选）；安全类返工和 GPT 之后的编码档走 `antigravity_claude`。两者都是 Claude 家族，不得审 Claude 写的代码（含总控）。Cursor 的 Fable 系列模型一律不用（NO ZDR）。
- **GPT 第二珍贵**：只做重要审核（设计审核、核心审核的最终把关）和升级档编码。Astra 仍是核心审核的最终把关，不降级。
- **Cursor（`grok_build`）与 Antigravity 额度多**：普通编码、中高编码、安全类以外的返工、普通互审、本地代码库调研和首轮实测，能派就派。**Grok Bot 额度充足**，外部资料调研交给它。
- 两个 Antigravity Pro 账号由用户手动切换，本 skill 不管。
- `submit_task` 无 `model` 参数。模型由 Hub 的 `config.json` 按执行器静态绑定。`grok_build` 必须写 `args: ["--model","<Grok Medium 模型 ID>"]`（关闭 Fast）。

### 无 Claude 时的替补分工

1. 先用 `list_agents` 确认 `claude` 不可用，明确告知用户后再切换。
2. 由当前 Antigravity 会话担任总控（规划、关键裁决、合并与清理）。两个 Pro 账号仍由用户手动切换。
3. 编码升级链仍可到 Claude（借用额度，`antigravity_claude`；不占总控订阅）。该档不可用或仍不过时，由 Antigravity 总控只裁决（拆小任务、改方案或请用户决定），不亲自改代码。Antigravity 总控不承接普通编码、中高编码与返工。
4. 跨家族互审保持不变：Grok 与 Gemini 互审普通代码；Claude（借用额度）在场时仍可作普通审核与核心第二意见（作者不是 Claude 时）；核心模块仍由 Astra 最终把关，不降级；Grok Bot 不审 Cursor 的代码。

### 分工铁律
1. **跨家族互审，禁止自审**：Cursor（Grok）与 Antigravity（Gemini）互审普通代码。与之并列，可按额度由 `cursor_claude` 审 Neon 写的普通代码、由 `antigravity_claude` 审 Cursor 写的普通代码。Claude（借用额度）与总控同属 Claude 家族，不得审 Claude 写的代码（含总控）；这类改动不安排 Claude 第二意见。核心模块在作者不是 Claude 时，先由 Claude（借用额度）审一轮，通过后再由核心审核（Astra）最终把关，不降级。GPT 升级档写的代码交给 Antigravity 审。Grok Bot 不得审 Cursor 的代码（同属 Grok 家族）。
2. **升级链**：普通任务从普通编码（Cursor）起步；同一任务审核连续 2 轮不过，升到中高编码（Neon）；再连续 2 轮不过，升到 GPT（普通模块 Sol，核心模块 Astra）；仍不过，升到 Claude（借用额度，`antigravity_claude`）；仍不过则总控只裁决（拆小任务、换方案或请用户决定），不亲自改代码。中高任务从 Neon 起步。安全类返工（沙箱、权限、git 内部机制、持久化）直接交给 `antigravity_claude`，不必先过 Neon；其他返工从 Neon 起步。派任务时总控可判断「沙箱/权限/git/持久化」类任务直接从 `antigravity_claude` 起步（可，不是硬规则）。每档最多 2 轮审核后升档。
3. **审核轮数**：核心模块最多 1 轮审核，普通功能默认不设审核轮（见第 7 节）；需要审核且不过时，每一档最多 2 轮就升档，不在同一档打第三轮。设计审核最多 2 轮，之后由总控裁决。
4. **回复要短，总控只读结论**：审核只写结论 + P0/P1，不超过 15 行（P2 写进备注，不挡合并）。执行结果不超过 25 行。总控不把完整事件流拉进上下文。等待任务的具体操作见 `agent-hub-orchestrator` 第 4 步。
5. **总控不做机械活，也不做普通返工**：总控只做规划、关键裁决、合并与清理，以及本机代跑检查（这是例外：不派给模型）。不亲自改代码，不搬运 diff、不 `git apply`、不代为提交。能提交的执行器自行提交；不能提交的由备用代跑执行器代为提交。返工按升级链走（安全类见铁律 2）。
6. **额度保护**：按上面的额度优先级派发。总控的 Claude 不写代码，也不无边界漫游大仓库；其订阅额度不用于 `antigravity_claude` / `cursor_claude`。GPT 不承接普通编码、中高编码和普通审核。

## 2. 阶段 1：计划

文书按档位：**小改动和普通功能不写 `SPEC.md` 和 `docs/plan.md`**，只用 Hub 的 work item 记录；只有核心模块或跨多任务的大功能才写 SPEC 和 plan，并走设计审核。

1. **调研**（需要时）：本地代码库调研读旧代码；外部资料调研查 SDK 文档、版本与破坏性变更、报错与选型（云端，读不到本地仓库）。两边写入 `docs/research-context.md`（现状、关键文件与符号、外部限制）。
2. **设计**：总控写 `SPEC.md`（`templates/SPEC.md`）和 `docs/plan.md`（`templates/plan.md`）。可先运行 `python scripts/init_pcr_handoff.py --feature <名称>` 生成骨架。plan 里每个任务必须写清：难度、角色、**只能改的文件范围**、验收命令、前置任务。
3. 设计时直接套用第 6 节的「执行器限制与固定做法」，不要等审核来提醒。
4. **设计审核**：设计审核角色按 `templates/review-checklist.md` Part 0 审核。总控据结论在 `SPEC.md` 登记 `Approved` / `Revision Required`。未 `Approved` 不开工。

## 3. 阶段 2：编码

- **按依赖图派发**：一个任务的全部前置任务审核通过并合并到 main 后，才派发它（`edit_worktree` 从 main 的 HEAD 建工作区）。
- **单一写入方**：路由表、全局 store、依赖与构建配置、设计令牌等共享入口文件，在 plan 里指定唯一写入任务；其他任务需要改时登记，由该任务的执行器修改，总控不代写。
- 编码者只拿 `SPEC.md` + 自己那条任务；完成后自行提交并报告 SHA。确实无法提交的执行器由代跑检查的备用执行器代为提交（见第 6 节），总控不代劳。派任务时，总控可判断「沙箱/权限/git/持久化」类任务直接从 `antigravity_claude` 起步（可，不是硬规则；见分工铁律 2）。
- 单测用夹具数据；依赖真实产物的验收单列为门禁任务（`G-*`）。

## 4. 阶段 3：审核

- **审什么**：每次审核必须给出精确 SHA 或完整 diff（含新增未跟踪文件）；对空 diff 一律不得给 `PASS`。材料如何交给审核方见 `agent-hub-orchestrator` 第 5 步。
- **谁来审**：按角色表。**核心模块**在 plan 里列明，默认包括：全局状态与持久化、事务回滚、鉴权与权限/沙箱、密钥、检索打分、外部模型流式调用。作者不是 Claude 时，先由 Claude（借用额度）审一轮，通过后由核心审核做最终把关，不降级；Claude 写的代码（含总控）不安排 Claude 第二意见。派发核心模块（含沙箱/权限/git/持久化）任务时，提示词必须附上 `templates/review-checklist.md` 的 Part S，核心审核按 Part S 逐条核对。普通代码在 Cursor↔Antigravity 互审之外，可按额度由 Claude（借用额度）审（谁审谁见角色表）。
- **代跑检查**：默认总控在本机终端对固定 SHA 执行，不派给模型；只读结尾几行。命令与备用代跑执行器的限制见 `agent-hub-orchestrator` 第 5 步。合并前跑哪些检查见第 8 节分层检查，不是每次都跑完整全量。
- 审核按 `templates/review-checklist.md` Part A；大 PR 加 Part B。P0/P1 按升级链派发（见分工铁律 2）。`relation` 写法见 `agent-hub-orchestrator` 第 5 步。

## 5. 阶段 4：实测验收（面向最终用户的改动必经，不能用单测和代码审核代替）

适用范围：改动面向最终用户（仪表盘、前端、真实外部依赖、真实文件输入）时必经下面的清单。Hub 内部改动（适配器、状态机、配置、文档）不走整张清单，改为用真实执行器冒烟一次：派一个最小任务，确认能跑 git、跑测试、写文件并提交，由总控独立核对结果。

代码审核和固定时钟的单测查不出真实使用中的问题。**全部任务合并后、交付前**，实测角色按下面清单实际操作，逐项写出“操作步骤 → 实际结果”，附截图：

1. **线上同款构建**：用生产构建或部署地址测试，并确认看到的是最新构建（版本号、构建时间或新功能可见）。
2. **真实时间**：按当前真实时钟运行；涉及时间的显示要在不同时段、跨天各看一次，不只看测试固定的时间点。
3. **真实外部依赖**：真实模型 / API，包括报错、超时、断网、限流、**拒答或答非所问**，确认失败时的兜底和统计口径都对。
4. **真实输入**：用户实际会给的文件（非 UTF-8 编码、大文件、空文件、扫描件）和超长输入、特殊字符。
5. **过程中操作**：加载、生成、上传过程中点击、停止、跳转、刷新。
6. **并发与状态**：多标签页同时使用、切换角色、刷新后状态是否保留且不互相覆盖。
7. **破坏性操作之后**：删除、撤销、重置后，界面提示和停留位置是否正确。
8. **目标设备与分辨率**：按 `SPEC.md` 承诺的范围。

发现的问题按严重程度登记：属于第 7 节「小改动」档的直接修复，否则回到阶段 2。修完后只复测相关条目。总控最后抽查复核并给出交付结论。

## 6. 执行器限制与固定做法（设计时直接写进 plan）

| 限制 | 固定做法 |
| :--- | :--- |
| 默认不开沙箱：Codex 用 `sandbox_mode: danger-full-access`，Cursor 用 `sandbox: disabled`（等价 `--force`），Antigravity 用 `os_sandbox: off`；执行器能跑 git、测试和装依赖 | 执行器自己跑测试并提交。总控仍在本机重跑一次，不信执行器自报。Hub 收尾若发现非本任务分支变化（`ref_integrity.status=changed`）会隔离工作区并设 `merge_blocked=true`，总控核对后才能合并（并行任务时多为误报）。关沙箱后 `read_only` 在 Antigravity 上不再有写保护，只读由提示词约束；Cursor 的 Mcp/WebFetch 禁用规则在 `--force` 下未验证 |
| 若 `config.json` 重新打开沙箱（`sandbox_mode: workspace-write`、`sandbox: enabled`、`os_sandbox: seatbelt`），执行器可能不能联网、写不了 git 索引或 `/tmp` | 依赖在主仓库装一次，验证任务把 `node_modules` 等链接进工作区；无法提交时由 `antigravity_hydrogen` 代为提交，总控不代劳；依赖 `.git`、`.cursor` 目录的测试由总控本机跑 |
| `antigravity` 和 `antigravity_hydrogen` 的 `read_only` 只检出 HEAD | 审核材料按第 4 节附上，不能靠工作区里的文件 |
| `muse` 和 `grokbot` 仅支持 `delegate`，Hub 无法强制只读 | 在委托中明确允许的操作范围 |
| `grokbot` 在云端运行，读不到本地仓库 | 只做外部资料调研（SDK 文档、版本与破坏性变更、报错检索、选型对比）。不改本地代码，也不审 Cursor 的代码 |
| Hub 的 `claude` 适配器不能跑终端 | 不派编码任务给该适配器，也不用总控的 Claude 订阅额度跑编码。升级链在 GPT 之后的编码档派给 `antigravity_claude`。总控不亲自改代码 |
| 代跑结果要能对上被审的代码 | 必须对上该 SHA（`git rev-parse HEAD`），对不上就失败。默认总控本机跑，只读结尾几行，输出连同 SHA 归档。备用代跑执行器（`antigravity_hydrogen`）仅总控不在场时备用，其结果不能替代总控本机结果。具体命令见 `agent-hub-orchestrator` 第 5 步 |

**审核快照和临时工作区放在仓库外**（例如 `~/.agent-hub/review/<项目>/`）。如果必须放在仓库内，同一提交里把该目录加进 `.gitignore`、测试和 lint 的排除配置，否则全量测试和 lint 会扫到它们而失败。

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
- **批量**：同一大步内的多个相关任务打包成一个需求派出，合并到暂存分支，跑一次全量后再快进 `main`。
- **路线检查点**：开始长路线（多个任务的计划）前，先向用户确认目标和前提是否仍成立；做到一半发现收益不明显，立即停下来问，不要把路线做完。

## 8. 阶段 5：合并与清理（总控）

每个任务合并后立即清理，不要攒到最后：
1. 合并前检查 `merge_blocked`：不为 true 才合并。若为 true（`ref_integrity.status` 为 `changed`），由总控核对变化的分支是否为同期正常操作，确认后才合并，否则不合并并检查该任务。总控自己在任务运行期间合并 main 或删除其他任务分支会触发 `ref_integrity` 误报；此时核对变化的分支都是总控自己的操作即可放行，并在记录里注明。
2. 合并到 main，确认该任务所需的代跑检查已通过。分层检查（怎么跑见 `agent-hub-orchestrator` 第 5 步；第 4 节只引用这里）：每个任务合并前，只需跑与改动文件对应的测试模块（几十秒）+ skill 同步检查；每一大步（一批相关任务）全部合并后，总控再在本机跑一次完整全量（Python 全量 + 前端 + 打包）。改动涉及核心模块（store / service / workspaces / verification / processes / 安全）时，合并前必须跑完整全量。完整全量未通过不得进入下一大步。
3. 在 `docs/plan.md` 把任务状态改为 `[x]`，填上合并后的 SHA。
4. 删除该任务的工作区与分支。未合并的分支不强删，先问用户。
5. 交付前无本需求残留的 `hub/`、`review/` 工作区与分支。

具体操作见 `agent-hub-orchestrator` 第 9 步。

## 9. 记录方式

- **`SPEC.md`** 是静态契约：编码中发现假设不成立，先在 §9 登记并让总控确认，再改代码。
- **`docs/plan.md` 只维护任务表**（状态、角色、文件范围、SHA）。过程记录（谁派发、谁审核、几轮、结论）用 Hub 的 `record_activity` 和事件流，不再手填交接日志。
- **提交署名**（可选，大功能才需要）：执行器自行提交，或代跑检查代为提交时，标题只写改动本身，需要统计时才在尾注写执行者和审核者（角色名 + 执行器，模型名只出现在第 1 节）。日常的用量统计以后由 Hub 记录，不靠尾注：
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
