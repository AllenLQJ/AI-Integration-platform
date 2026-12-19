# 执行器限制与固定做法（`plan-code-review-workflow` §6，设计时直接写进 plan）

| 限制 | 固定做法 |
| :--- | :--- |
| 默认不开沙箱：Codex 用 `sandbox_mode: danger-full-access`，Antigravity 用 `os_sandbox: off`；执行器能跑 git、测试和装依赖 | 执行器自己跑测试并提交。总控仍在本机重跑一次，不信执行器自报。Hub 收尾若发现非本任务分支变化（`ref_integrity.status=changed`）会隔离工作区并设 `merge_blocked=true`，总控核对后才能合并（并行任务时多为误报）。关沙箱后 `read_only` 只由提示词约束；Hub 会在只读任务前后比对工作目录，发现变化时在 `get_result` 里给出 `workspace_modified`（不自动回滚），总控须核对 |
| 若 `config.json` 重新打开沙箱（`sandbox_mode: workspace-write`、`os_sandbox: seatbelt`），执行器可能不能联网、写不了 git 索引或 `/tmp` | 依赖在主仓库装一次，验证任务把 `node_modules` 等链接进工作区；无法提交时由 `antigravity_hydrogen` 代为提交，总控不代劳；依赖 `.git` 目录的测试由总控本机跑 |
| `antigravity` 和 `antigravity_hydrogen` 的 `read_only` 只检出 HEAD | 审核材料按 §4 附上，不能靠工作区里的文件 |
| `muse` 仅支持 `delegate`，Hub 无法强制只读 | 在委托中明确允许的操作范围 |
| Hub 的 `claude` 适配器不能跑终端 | 不派编码任务给该适配器，也不用总控的 Claude 订阅额度跑编码。升级链在 GPT 之后的编码档派给 `antigravity_claude`。总控不亲自改代码 |
| 代跑结果要能对上被审的代码 | 必须对上该 SHA（`git rev-parse HEAD`），对不上就失败。默认总控本机跑，只读结尾几行，输出连同 SHA 归档。备用代跑执行器（`antigravity_hydrogen`）仅总控不在场时备用，其结果不能替代总控本机结果。具体命令见 `agent-hub-orchestrator` 第 5 步 |

**审核快照和临时工作区放在仓库外**（例如 `~/.agent-hub/review/<项目>/`）。如果必须放在仓库内，同一提交里把该目录加进 `.gitignore`、测试和 lint 的排除配置，否则全量测试和 lint 会扫到它们而失败。
