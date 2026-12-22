# 执行器现状

核实日期：2026-12-21。模型和配置会变，每次会话首次派发前用 `list_agents` 核对；与本表不一致时以实际返回为准，并更新本表。具体模型名只写在这里。

## 用途

| 执行器 | 模型（家族） | 适合 | 额度 |
| :--- | :--- | :--- | :--- |
| `antigravity` | Gemini Neon（Gemini） | 默认的编码方：复杂逻辑、跨模块、核心模块的大改、本地调研、首轮实测 | 宽裕 |
| `antigravity_hydrogen` | Gemini Hydrogen（Gemini） | 边界清楚的普通编码、补测试、文案、外部资料调研（`delegate`，联网检索待实测） | 宽裕 |
| `codex` | GPT Astra（GPT） | 核心审核、设计审核；疑难问题的最后手段 | 紧，与 `codex_sol` 共用 |
| `codex_sol` | GPT Sol（GPT） | 普通代码需要换家族审时；其他执行器做不好的编码 | 紧，与 `codex` 共用 |
| `antigravity_claude` | Claude Opus（Claude） | 审 Gemini 或 GPT 写的代码；安全类疑难返工 | 很少，常用完 |
| `muse` | — | 需要真实浏览器的操作；遇到登录或验证码会暂停等用户 | — |
| `claude` | Claude（Claude） | 不用于编码和审核：不能跑终端，还占用户的 Claude 订阅 | 很紧 |

总控自己的会话也占额度。总控是 Claude 时，用的是用户的 Claude 订阅，所以只做判断、小修、合入和本机验证，大块编码派出去。

## 换家族审

- 作者是 Gemini → GPT 或 Claude 审。总控是 Claude 时，读 diff 已经算一份 Claude 意见，不必再派 `antigravity_claude`。
- 作者是 Claude（含总控自己写的）→ GPT 审，普通代码也可由 Gemini 审。
- 作者是 GPT → Claude 或 Gemini 审。
- 核心模块由 Astra 审。Astra 写过该项时，改由另一家族审，并在记录里注明。
- 同一家族的不同执行器互审不算换家族。

## 额度用完时

- 结果里出现 usage limit、429、quota 等字样就是额度失败：不算审核不过，不计返工。先确认原任务已结束，等恢复后用新的请求键重派。
- **GPT 用完**：核心审核排队等待；普通代码的换家族审可改派 `antigravity_claude`。
- **Gemini 用完**：大块编码排队，总控继续做小修和验证；要改派给 GPT 先问用户。
- 恢复后分批提交，不要一次打满。

## 限制和固定做法

| 事实 | 做法 |
| :--- | :--- |
| Codex 开着沙箱（`workspace-write`）：能改工作区、跑测试、提交；不能联网，也不能监听本地端口 | 需要联网或本地端口的测试由总控在本机跑，这类失败不算代码问题。保持禁网 |
| Antigravity 没有 OS 沙箱（seatbelt 与 agy 1.6.1 不兼容） | 不把安全寄托在它身上，不让它处理不可信的外部输入。需要硬隔离时用容器工作区 |
| Antigravity 的 `read_only` 只靠提示词约束和事后检测 | 看到 `workspace_modified` 就核对那些路径 |
| 执行器里的 git 有护栏，拦截切主分支、删工作区等命令 | 因此失败的测试由总控在本机重跑 |
| 并发任务移动分支、在父任务分支上续接返工，都可能误报 `merge_blocked` | 逐个核对变化的分支，确认是正常操作后放行，并记录结论 |
| `read_only` 看到的是 `cwd` 的 HEAD | 审固定版本时，先把该 SHA 检出到独立目录，再以它为 `cwd` |
| 仓库的 `pre-push` 默认拒绝推送 | 用户授权后用 `ALLOW_PUSH=1 git push`；其他仓库跑批次前同样安装 |

审核检出和临时工作区放在仓库外，例如 `~/.agent-hub/review/<项目>/`。放在 Hub 的 `clones/`、`worktrees/` 之外，也不要放进仓库里，否则测试和 lint 会扫到。
