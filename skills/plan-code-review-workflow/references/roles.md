# 角色表与模型选用（`plan-code-review-workflow` §1 的完整版）

默认路由不适用（额度用完、家族冲突、安全类任务）时查这里。分工铁律在 SKILL.md §1。

## 角色表（唯一写具体模型名的地方）

其他章节、模板和 `docs/plan.md` 使用**角色名**。同系列升级只改 Hub 的 `config.json`，重启后台后用 `list_agents` 核对。下表列出目标模型系列。若未返回模型，检查对应执行器的 `model` 或 `args`。Auto 或未指定时，不能仅凭执行器名认定模型家族或独立审核资格。

| 角色 | 负责什么 | 模型 | Hub 执行器 / 方式 |
| :--- | :--- | :--- | :--- |
| **总控** | 规划、关键裁决、合并与清理、本机代跑检查、实测抽查复核。不写代码 | Claude Opus | 总控自己的会话（有终端和浏览器） |
| **本地代码库调研** | 读本地仓库与旧代码，写入 `docs/research-context.md` 的代码库部分 | Gemini Neon | `antigravity`，`read_only` |
| **外部资料调研** | SDK 文档、版本与破坏性变更、报错检索、选型对比 | Gemini Hydrogen | `antigravity_hydrogen`，`delegate`（联网检索能力待实测；Grok Bot 已停用） |
| **设计审核** | 审 `SPEC.md` 与 `docs/plan.md` | GPT Astra | `codex`，`read_only`，`relation=review` |
| **普通编码** | 普通页面、补测试、修 P2、文案与无障碍、单文件极小改动。可在工作区跑命令、跑测试并自行 `git commit`（默认不开沙箱，见 `references/executor-limits.md`） | Gemini Hydrogen（Hub `config.json` 里 `antigravity_hydrogen` 通过 `model` 固定模型） | `antigravity_hydrogen`，`edit_worktree` |
| **中高编码** | 复杂逻辑、状态机、跨模块联调，以及安全类以外的返工。中高任务从这里起步 | Gemini Neon | `antigravity`，`edit_worktree` |
| **普通审核** | 审 Antigravity（Hydrogen / Neon，Gemini 家族）写的普通代码，必须换家族，Hydrogen 与 Neon 互不审 | Claude Opus Medium（借用额度，优先）；备用 GPT Sol | `antigravity_claude`，`read_only`，`relation=review`；备用 `codex_sol` |
| **Claude（借用额度）** | 审 Antigravity（Gemini）写的普通代码。核心模块的第二意见（作者不是 Claude 时）。安全类返工（沙箱、权限、git 内部机制、持久化）直接交给这里，不必先过 Neon。升级链在 GPT 之后的编码档。总控可判断沙箱/权限/git/持久化类任务直接从这里起步。不得审 Claude 写的代码（含总控）。不使用总控的 Claude 订阅额度 | Claude Opus Medium | `antigravity_claude`（antigravity，用 Antigravity 额度） |
| **核心审核** | 核心模块的最终把关，不降级：全局状态与持久化、事务回滚、鉴权与权限/沙箱、密钥、检索打分、外部模型流式调用。作者不是 Claude 时，须先过 Claude（借用额度）第二意见 | GPT Astra | `codex`，`read_only`，`relation=review` |
| **升级档（普通模块）** | 普通模块经中高编码仍连续 2 轮审核不过后的编码 | GPT Sol | `codex_sol`，`edit_worktree` |
| **升级档（核心模块）** | 核心模块经中高编码仍连续 2 轮审核不过后的编码 | GPT Astra | `codex`，`edit_worktree` |
| **链末裁决** | Claude（借用额度，`antigravity_claude`）仍审核不过时，总控只裁决（拆小任务、换方案或请用户决定），不亲自改代码 | （同总控，不另派模型） | 总控自己的会话（不派 Hub 的 `claude` 适配器） |
| **代跑检查** | 默认由总控在本机自己的终端跑：固定 SHA 的 `git checkout --detach` 或建只读检出，`git rev-parse HEAD` 核对后跑 typecheck / lint / test / build；只读结尾几行，不派给模型。理由：省额度、不会提前结束、结果不可被执行器伪造。沙箱重新打开后不能自行提交的执行器仍由备用执行器代为提交，总控不代劳 | 默认不派模型（总控本机）。备用：Gemini Hydrogen，仅总控不在场时；其结果不能替代总控本机结果 | 默认总控本机终端。备用 `antigravity_hydrogen`（见 `agent-hub-orchestrator` 第 5 步） |
| **实测** | 按 `references/acceptance-checklist.md` 实际操作 | Gemini Neon 首轮，总控抽查复核 | `antigravity`。需要浏览器替补时用 `muse`（`delegate`）。`muse` 遇登录、2FA 或验证码时暂停，进入 `waiting_for_user`，等待人工接管 |

## 模型选用细则

额度从紧到松。能派给额度多的就不要占用更紧的：

- **总控的 Claude 订阅最珍贵**：只做总控（规划、关键裁决、合并与清理、本机代跑检查）。不写代码。`antigravity_claude` 不使用这份订阅额度。
- **Claude（借用额度）**：`antigravity_claude`（Antigravity 额度），模型见角色表。日常不只是升级链最后一档：核心审核的第二意见；Gemini 写的普通代码的换家族审核；安全类返工和 GPT 之后的编码档。它是 Claude 家族，不得审 Claude 写的代码（含总控）。
- **GPT 第二珍贵**：只做重要审核（设计审核、核心审核的最终把关）和升级档编码。Astra 仍是核心审核的最终把关，不降级。
- **Antigravity 额度多**：普通编码（Hydrogen）、中高编码（Neon）、安全类以外的返工、本地代码库调研、外部资料调研（Hydrogen）和首轮实测，能派就派。
- 两个 Antigravity Pro 账号由用户手动切换，本 skill 不管。
- `submit_task` 无 `model` 参数。模型由 Hub 的 `config.json` 按执行器静态绑定（`antigravity`、`antigravity_hydrogen`、`antigravity_claude` 均通过 `model` 字段固定规范模型 ID）。

## 无 Claude 时的替补分工

1. 先用 `list_agents` 确认 `claude` 不可用，明确告知用户后再切换。
2. 由当前 Antigravity 会话担任总控（规划、关键裁决、合并与清理）。两个 Pro 账号仍由用户手动切换。
3. 编码升级链仍可到 Claude（借用额度，`antigravity_claude`；不占总控订阅）。该档不可用或仍不过时，由 Antigravity 总控只裁决（拆小任务、改方案或请用户决定），不亲自改代码。Antigravity 总控不承接普通编码、中高编码与返工。
4. 跨家族互审保持不变：Gemini 写的普通代码由 Claude（借用额度）或 GPT Sol 审；Claude（借用额度）在场时仍可作核心第二意见（作者不是 Claude 时）；核心模块仍由 Astra 最终把关，不降级。

## 额度不足时的降级

- **判定**：执行器结果出现 usage limit、HTTP 429、quota 等字样，记为额度失败（`scripts/route_metrics.py` 的失败分类 `quota`）。额度失败不算审核不过，也不计入返工轮数；按 CLI 提示的恢复时间重派，重派前先 `get_task` 确认原任务已终态，`request_id` 加后缀（如 `:3b`），不复用已失败的键。
- **GPT 用尽**（`codex` 与 `codex_sol` 共用一份额度）：普通审核改由 `antigravity_claude`；它也不可用时，审核排队到恢复时间，期间继续派 Gemini 的开发与返工。不改由同家族审核，总控不代审。核心终审（Astra）不降级，只等待。
- **`antigravity_claude` 不可用**：普通审核用 `codex_sol`；安全类返工改派 Neon，并在 work item 记录原因。
- **Antigravity 用尽**：开发与返工排队等待，不把普通编码转给 GPT（铁律 6）；确需转派时先问用户。
- **排队期间**：只派不依赖该执行器的任务；待审清单写进批次检查点，恢复后统一提交，避免一次性并发打满刚恢复的额度。

## 升级链与跨家族审核冲突

- 作者升档后家族改变，审核方跟着换：Gemini 作者由 Claude（借用额度）或 GPT 审；GPT 作者（升级档）由 Antigravity（Claude 借用额度或 Gemini）审；Claude（借用额度）作者由 GPT 审。
- **冲突时优先保住审核独立性**：按链本应升到 GPT，但 GPT 同时是该条目唯一可用的跨家族审核方（例如 `antigravity_claude` 不可用）时，作者不升到 GPT，改为同家族换执行器（Hydrogen → Neon）继续返工，审核仍由 GPT。同一模型不得既改又审同一条目。
- 每条目自动返工最多 3 轮；仍不过时保留成果、记录阻塞，交总控裁决（拆小、换方案或请用户决定）。
- 核心终审：Astra 若曾是该条目作者，终审改由 `antigravity_claude`，并在记录中注明。
- 审核在同一启发式问题上反复不过（例如要求无止境地补边界情况）时，总控可裁决改用更简单、如实标注限制的方案，并把裁决写进返工提示词，避免无效轮次。

## 历史数据一致性

- 批次收尾用只读巡检 `scripts/inspect_repo.py --data-dir ~/.agent-hub` 检查遗留工作区、异常任务，以及 `data.work_item_id` 已设但缺少成员行的历史任务。它只输出建议，不修改数据；修复由总控逐条确认后再做。
- 删除历史数据或未合入成果属于需用户单独授权的操作。
