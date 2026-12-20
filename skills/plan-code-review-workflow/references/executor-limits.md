# 执行器限制与固定做法（`plan-code-review-workflow` §6，设计时直接写进 plan）

| 限制 | 固定做法 |
| :--- | :--- |
| 默认不开沙箱：Codex 用 `sandbox_mode: danger-full-access`，Antigravity 用 `os_sandbox: off`；执行器能跑 git、测试和装依赖 | 执行器自己跑测试并提交。总控仍在本机重跑一次，不信执行器自报：agy 的 brain/presence/log 目录各会话共享，自报结果可能被别的会话改写。Hub 收尾若发现非本任务分支变化（`ref_integrity.status=changed`）会隔离工作区并设 `merge_blocked=true`，总控核对后才能合并；`stage/`、`review/` 等总控命名空间的新增、可达删除和快进不会阻断。关沙箱后 `read_only` 只由提示词约束；Hub 会在只读任务前后比对工作目录，发现变化时在 `get_result` 里给出 `workspace_modified`（不自动回滚），总控须核对 |
| 不要重新打开沙箱：Codex `sandbox_mode: workspace-write` 不能联网、写不了 git 索引；Antigravity `os_sandbox: seatbelt` 下，agy 1.6.1 每条终端命令前都要在 `~/.gemini/antigravity-cli/plugin_cli_shims/` 建目录，被拒后测试、git、提交全部失败（2026-12-20 冒烟实测）。放行该目录会让沙箱任务往其他会话会执行的垫片目录写文件，属于逃逸风险 | 需要强隔离时用容器工作区（第二档），不在 OS 沙箱上打补丁。确需临时开启 Codex 沙箱时：依赖在主仓库装一次，验证任务把 `node_modules` 等链接进工作区；无法提交时由 `antigravity_hydrogen` 代为提交，总控不代劳；依赖 `.git` 目录的测试由总控本机跑 |
| `read_only` 检出的是传入 `cwd` 的 HEAD（Antigravity 另建一次性检出，再在里面运行） | 要审固定版本：把被审 SHA `git worktree add --detach` 到 Hub 的 `clones/`、`worktrees/` 之外，以该目录为 `cwd`，三家执行器都适用。审核材料仍按 §4 附上 |
| 执行器 hooks 覆盖：Antigravity 以 `--dangerously-skip-permissions` 启动，agy hooks 不执行；Hub 的 `claude` 适配器传了 `disableAllHooks`；Codex 带 `--ignore-user-config`，用户级配置不加载 | 不把安全寄托在执行器 hooks 上，靠 `ref_integrity`、`pre-push` 和总控的候选核对（祖先、改动路径、受保护路径） |
| 推送护栏：主仓库 `.git/hooks/pre-push` 默认拒绝推送 | 用户推送用 `ALLOW_PUSH=1 git push`；在其他仓库跑批次前同样安装 |
| `muse` 仅支持 `delegate`，Hub 无法强制只读 | 在委托中明确允许的操作范围 |
| Hub 的 `claude` 适配器不能跑终端 | 不派编码任务给该适配器，也不用总控的 Claude 订阅额度跑编码。升级链在 GPT 之后的编码档派给 `antigravity_claude`。总控不亲自改代码 |
| 代跑结果要能对上被审的代码 | 必须对上该 SHA（`git rev-parse HEAD`），对不上就失败。默认总控本机跑，只读结尾几行，输出连同 SHA 归档。备用代跑执行器（`antigravity_hydrogen`）仅总控不在场时备用，其结果不能替代总控本机结果。具体命令见 `agent-hub-orchestrator` 第 5 步 |

**审核快照和临时工作区放在仓库外**（例如 `~/.agent-hub/review/<项目>/`）。如果必须放在仓库内，同一提交里把该目录加进 `.gitignore`、测试和 lint 的排除配置，否则全量测试和 lint 会扫到它们而失败。
