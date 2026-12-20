# 单会话批次推进与断点恢复（`plan-code-review-workflow` §7「批量」）

适用：用户一次批准一批目标后离开，总控在线逐项推进，**离线即停**。不动 `main`、不推送，最终由用户裁决。流程写薄，力气花在验证上。

## 开批前

- **一个批次 = 一个 work item**。全部开发、审核、返工任务都挂在它下面，`claim_controller` 一次取得整批的主控租约（返回递增的 `controller_epoch`）。
- **批次清单**（写进第一条 checkpoint，批准后锁定，改范围、预算或验收标准就暂停）：批次 ID、仓库、基线完整 SHA、目标、非目标、允许和禁止改动的路径、受保护路径（验证脚本、批准时锁定的验收测试、CI、hooks 配置、依赖锁文件）、条目（ID、前置依赖、风险档、可观察的通过条件）、批末必跑项、预算（时限、最大派发次数、每条目自动返工最多 1 次）。
- **开工前**：基线干净、相关检查能跑、必跑套件存在。已有失败单独列出，分不清新旧失败就停。
- **建暂存分支**：`git branch stage/<batch> <基线SHA>`。

## 单条目循环（B = `stage/<batch>` 当前头，C = 候选提交）

1. **派发**：先写意图 checkpoint（含完整请求参数），再 `submit_task(mode="edit_worktree", base_ref="stage/<batch>", request_id="<batch>:<item>:dev:<round>", ...)`。不传 Hub `acceptance`（批次不用服务自动返工），不预排后续任务。
2. **等待**：后台 `<hub-python> -m agent_hub wait <task_id> --timeout <秒>`。
3. **候选核对**（C 须等于任务分支末端）：`git merge-base --is-ancestor B C`；`git rev-list --merges B..C` 为空；`git diff --name-status B C` 只落在允许路径。碰受保护路径就停，等用户拍板。空差异不算已实现。
4. **检查**：在 Hub 的 `clones/`、`worktrees/` 之外 `git worktree add --detach <dir> C`，`git rev-parse HEAD` 必须等于 C；跑相关测试（及 lint），记命令、退出码、用例数、跳过项。执行器自报只作参考。
5. **审核**（按 §7 三档）：审核任务以 `<dir>` 为 `cwd`，这样看到的就是 C。跨家族按模型算，不按 CLI 算（`antigravity_claude` 属 Claude 家族）。审核前后总控核对 `<dir>` 的 HEAD 仍为 C、`git status --porcelain` 为空。结论分通过、需修改、证据不足。
6. **返工**（每条目最多 1 次，换模型或会话不重置）：把全部阻塞意见汇总一次，`submit_task(..., base_ref=C, relation="rework", related_task_id=...)`，新候选重走第 3–5 步。再失败就停，交用户走升级链。
7. **合入**：所有证据指向同一个 C 时，`git update-ref refs/heads/stage/<batch> C B`。旧值不是 B 就失败，即版本漂移，停。成功后写结果 checkpoint。

## 并行

- 非核心条目可以并行开发，**合入一律串行**：后合入的条目在临时检出里 `git cherry-pick B..C` 到当前 stage 头得到 C′，重跑第 3–4 步再合入。有冲突就停，不沿用原审核结论。
- **核心条目独占**：从开发到合入期间不合入其他条目，避免审完又变基。
- `stage/`、`review/` 等总控命名空间的新增、可达删除和**快进**不会让在跑任务 `merge_blocked`；非快进移动仍会阻断。

## checkpoint 与恢复

- **写法**：`record_activity(task_id=<批次根任务>, activity={"kind": "system", "title": "batch-checkpoint:<item>:<stage>", "text": <JSON>}, controller_id=..., controller_epoch=...)`。JSON 含：请求键、完整请求参数、任务 ID、模型家族、B/C、证据、返工次数、已用和预留预算、下一步。
- **先查后派**：新会话先读 checkpoint（`get_work_item(include_events=true)`）和任务状态。有结果就复用；只有意图没有结果，就按 checkpoint 里的**原样参数**重放同一请求键（Hub 已受理则返回原任务，等于对账）。禁止改参数或换键；遇到 `REQUEST_CONFLICT` 就停。（Hub 的幂等摘要包含 prompt 全文，措辞一变就冲突。）
- **接管**：确认旧会话已关闭 → `claim_controller` → 核对 stage 头等于最新 checkpoint 记录的值。旧主控的 epoch 失效后写不了 checkpoint，按「先记意图再派发」也就派不出任务。
- **结果不明**：只查证（`reconcile_task`），不重发。

## 停止条件

缺测试；版本漂移（含 `update-ref` 失败）；结果不明；超预算（派发前按最坏情况预留，查不到用量不能按零算）；需要用户拍板（受保护路径、新依赖、无合格审核者、返工用完）。**真实越界**（误推送、改 `main`、越界写、凭据暴露）立即停批并报告。

## 批末

冻结 F = stage 头，核对每个通过项都在 `基线..F` 的提交链上。`python scripts/check.py F` 跑全量（用例数不为零、必跑项无跳过），适用时补实测验收。报告按条目列：SHA、实际差异、验证命令与结果、审核结论、消耗、未完成项。用户裁决是否快进 `main`；推送和清理需另行授权。

## 护栏（第一档）

- **执行环境**：执行器不开 OS 沙箱（Antigravity 的 seatbelt 与 agy 1.6.1 不兼容，见 `executor-limits.md`）。Antigravity 以 `--dangerously-skip-permissions` 启动，agy 的 hooks 不生效；Hub 的 `claude` 适配器禁用了 hooks。所以第一档的保护来自下面三条，加上总控在线。
- **引用与改动范围**：`ref_integrity` 发现 `main` 等非本任务分支被改就隔离并阻断合并；总控在第 3 步核对祖先、改动路径和受保护路径，越界即停。
- **推送**：仓库级 `.git/hooks/pre-push` 默认拒绝推送，用户推送用 `ALLOW_PUSH=1 git push`。在其他仓库跑批次前同样安装。
- **第二档（容器工作区）**：需要离线无人值守、处理外部不可信输入、需要写入范围和禁网的硬保证，或第一档出现越界时再启用。
