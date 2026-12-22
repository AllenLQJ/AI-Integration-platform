# 单会话批次推进与断点恢复

适用：用户一次批准一批目标后离开，总控在线逐项推进，**离线即停**。不动 `main`、不推送，最终由用户裁决。分工、审核和返工上限按 `SKILL.md`，这里只写批次特有的步骤。防重复派发、对账和合入步骤要照做，不要简化。

## 开批前

- **一个批次 = 一个 work item**。开批前调用 `claim_controller(task_id=<work_item_id>)` 一次取得整批的工作项租约（返回递增的 `controller_epoch`），一次覆盖该工作项下全部开发、审核、返工任务；后续所有派发（`submit_task`）与写入（`record_activity`、`continue_task`、`cancel_task`、`resume_task`、`link_task`、`reconcile_task` 等）都携带 `controller_id` 与 `controller_epoch`。
- **批次清单**（写进第一条 checkpoint，批准后锁定，改范围、预算或验收标准就暂停）：批次 ID、仓库、基线完整 SHA、目标、非目标、允许和禁止改动的路径、受保护路径（验证脚本、批准时锁定的验收测试、CI、hooks 配置、依赖锁文件）、条目（ID、前置依赖、风险档、可观察的通过条件）、批末必跑项、预算（时限、最大派发次数；返工上限按 `SKILL.md` 硬规则 5）。
- **开工前**：基线干净、相关检查能跑、必跑套件存在。已有失败单独列出，分不清新旧失败就停。
- **建暂存分支**：`git branch stage/<batch> <基线SHA>`。

## 单条目循环（B = `stage/<batch>` 当前头，C = 候选提交）

1. **派发**：先写意图 checkpoint（含完整请求参数），再 `submit_task(mode="edit_worktree", base_ref="stage/<batch>", request_id="<batch>:<item>:dev:<round>", ...)`。不传 Hub `acceptance`（批次不用服务自动返工），不预排后续任务。
2. **等待**：后台 `<hub-python> -m agent_hub wait <task_id> --timeout <秒>`。
3. **候选核对**（C 须等于任务分支末端）：`git merge-base --is-ancestor B C`；`git rev-list --merges B..C` 为空；`git diff --name-status B C` 只落在允许路径；仓库没有 `refs/replace/*` 和 `info/grafts`；任务工作区干净。碰受保护路径就停，等用户拍板。空差异不算已实现。
4. **检查**：在 Hub 的 `clones/`、`worktrees/` 之外 `git worktree add --detach <dir> C`，`git rev-parse HEAD` 必须等于 C；跑相关测试（及 lint），记命令、退出码、用例数、跳过项；跑完检出仍须干净（测试往仓库里写文件算失败）。执行器自报只作参考。
5. **审核**（按 `SKILL.md`「谁审」）：审核任务以 `<dir>` 为 `cwd`，这样看到的就是 C。跨家族按模型算，不按 CLI 算（`antigravity_claude` 属 Claude 家族）。审核前后总控核对 `<dir>` 的 HEAD 仍为 C、`git status --porcelain` 为空。结论分通过、需修改、证据不足；证据不足时补证据再审，不算返工。提示词的范围和格式见 `checklists.md`。
6. **返工**：把核实成立的阻塞意见汇总一次。小的由总控直接改（见下文「总控自己写代码时」），大的 `submit_task(..., base_ref=C, relation="rework", related_task_id=...)`。新候选重走第 3–5 步。次数用完仍不过，按预授权撤下。
7. **合入**：所有证据指向同一个 C 时，`git update-ref refs/heads/stage/<batch> C B`。旧值不是 B 就失败，即版本漂移，停。成功后写结果 checkpoint。合入前确认 stage 不是符号引用，`update-ref` 加 `--no-deref`。

## 额度用完时

派发返回 `QUOTA_EXHAUSTED` 时没有建任务，不计返工，也不停批：

1. **先看 `details.alternatives`**：能力够用、且不会让作者和审核方落到同一家族，就改派（换执行器要用新请求键，并在 checkpoint 注明替补）。核心审核不改派。
2. **没有合适的**：先做不依赖它的条目，包括总控自己能做的小修、核对和检查。
3. **只剩等额度的条目**：写 checkpoint，后台运行 `<hub-python> -m agent_hub wait-quota <执行器>[,<执行器>...] --timeout <秒>`，任一可派发就返回。退出码 0：用原请求键和原样参数重放。2（超时）：时限内就再等，否则停批。4（约 15 分钟读不到额度）：用原请求键直接派一次，能派出就继续，派不出就停批。
4. **不用 `force_quota`**，除非用户当次同意。`QUOTA_SWITCHING` 表示正在切换账号，稍后用原请求键重放。

任务已经开始、中途因额度失败的：先确认它已结束，按上面的步骤等恢复，再用新请求键重派。

## 并行

- 非核心条目可以并行开发，**合入一律串行**：后合入的条目在临时检出里 `git cherry-pick <原基线>..C` 到当前 stage 头得到 C′，核对 C′ 与 C 的 `git patch-id --stable` 一致，重跑第 3–4 步再合入。有冲突就停，不沿用原审核结论。
- **核心条目在最终 SHA 上终审**：可以先合入已核对的非核心条目，再把核心候选接到 stage 头，在接好的 SHA 上跑全量和终审；终审通过到合入之间不合入其他条目，审完不再变基。
- `stage/`、`review/` 等总控命名空间的新增、可达删除和**快进**不会让在跑任务 `merge_blocked`；非快进移动仍会阻断。

## checkpoint 与恢复

- **写法**：`record_activity(task_id=<批次根任务>, activity={"kind": "system", "title": "batch-checkpoint:<item>:<stage>", "text": <JSON>}, controller_id=..., controller_epoch=...)`。JSON 含：请求键、完整请求参数、任务 ID、模型家族、B/C、证据、返工次数、已用和预留预算、下一步。
- **先查后派**：新会话先用 `get_events(task_id=<批次根任务>, after_seq=0, limit=200)` 按 `next_seq` 翻页至 `events` 为空，筛选 `data.title` 以 `batch-checkpoint:` 开头的 activity 事件读出全部 checkpoint（不用 `get_work_item(include_events=true)`，因其每个 attempt 只带最新 20 条事件，易被工具事件挤掉早先的 checkpoint），再查任务状态。有结果就复用；只有意图没有结果，就按 checkpoint 里的**原样参数**重放同一请求键（Hub 已受理则返回原任务，等于对账）。禁止改参数或换键；遇到 `REQUEST_CONFLICT` 就停。（Hub 的幂等摘要包含 prompt 全文，措辞一变就冲突。）
- **接管**：确认旧会话已关闭 → `claim_controller(task_id=<work_item_id>, ...)` 取得新 epoch → 核对 stage 头等于最新 checkpoint 记录的值。旧主控的 epoch 失效后，无论是 `submit_task` 派发新任务还是 `record_activity` 等写入都会被 Hub 拒绝（`CONTROLLER_STALE`）；同一 `request_id` 且内容相同的重放仍直接返回原任务用于对账。
- **结果不明**：只查证（`reconcile_task`），不重发。

## 预先授权的裁决（用户已批准，遇到时按规则处理，批末报告）

- **既有问题入待办**：审核报出的问题若改动前就存在（不是本次引入的，也不是本条目本应修复的），记入待办（checkpoint 与批末报告），不阻塞合入、不返工。判断依据写进 checkpoint，例如 `git blame` 指向基线之前的提交。
- **返工用完就撤下**：仍有本次引入的 P0/P1，就撤下该条目（不合入 stage，成果保留在原分支），其余不依赖它的条目照常推进，批末报告原因和审核意见。
- **审核方没额度**：按「额度用完时」处理：普通条目可改派另一个与作者不同家族的执行器，并注明「替补审核」；核心条目不合入 stage，候选留在原分支等额度恢复。
- 以下仍须停下问用户：改动超出清单范围、碰受保护路径、新增依赖、真实越界。

## 总控自己写代码时

在 Hub 的 `clones/`、`worktrees/` 之外从 stage 头建 detached 工作区（返工则从候选 C 建），每个条目一个提交；`scripts/batch.py candidate` 只认 Hub 任务，总控的提交按第 3、4 步手工核对，再用 `batch.py land --commit <SHA>` 合入；开批前同样用 `claim_controller(task_id=<work_item_id>)` 取得工作项租约，核心条目派审核时用 `relation="review"` 且不填 `related_task_id`（被审提交没有 Hub 任务），首个审核任务用于记 checkpoint。其余步骤同上。

## 停止条件

缺测试；版本漂移（含 `update-ref` 失败）；结果不明；超预算（派发前按最坏情况预留，查不到用量不能按零算）；需要用户拍板（受保护路径、新依赖）；剩下的条目都在等用户；等额度超过批次时限。**真实越界**（误推送、改 `main`、越界写、凭据暴露）立即停批并报告。

## 批末

冻结 F = stage 头，核对每个通过项都在 `基线..F` 的提交链上。`python scripts/check.py F` 跑全量（用例数不为零、必跑项无跳过、跑完检出干净），适用时补实测验收。报告按条目列：SHA、实际差异、验证命令与结果、审核结论、消耗、未完成项。快进 `main`、推送、重启服务、清理一次向用户问清，按授权范围执行。

## 护栏（第一档）

- **执行环境**：Codex 有 OS 沙箱且禁网，Antigravity 没有（见 `executors.md`），执行器的 hooks 也不可依赖。所以第一档的保护主要来自下面两条，加上总控在线核对。
- **引用与改动范围**：`ref_integrity` 发现 `main` 等非本任务分支被改就隔离并阻断合并；总控在第 3 步核对祖先、改动路径和受保护路径，越界即停。
- **推送**：仓库级 `.git/hooks/pre-push` 默认拒绝推送，用户推送用 `ALLOW_PUSH=1 git push`。在其他仓库跑批次前同样安装。
- **第二档（容器工作区）**：需要离线无人值守、处理外部不可信输入、需要写入范围和禁网的硬保证，或第一档出现越界时再启用。
