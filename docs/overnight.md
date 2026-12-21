# 低风险过夜队列（Overnight Mode）

`scripts/overnight.py` 提供默认关闭的低风险过夜批处理执行器，与在线总控模式严格隔离。

## 在线模式 vs 过夜模式

| 维度 | 在线模式（总控在场） | 过夜模式（`scripts/overnight.py`） |
|---|---|---|
| 触发与运行 | 总控实时交互驱动 | 用户终端手动启动（可放 `tmux`/`nohup`），**不安装** `launchd`/`cron`/`systemd` |
| 任务范围 | 全量开发、核心模块与架构变更 | 仅低风险：`docs` / `tests` / `lint_fix` / `review_readonly` / `inspect` |
| 分支与写操作 | 总控审核后执行 `batch.py land` | 仅在独立 worktree 产出候选并跑 `batch.py candidate`；**不落分支、不合并、不推送** |
| 租约控制 | 在线总控可随时 `claim_controller` 接管 | 使用 `controller_id="overnight"`；重启时若状态文件有已派发任务，先 `get_task` 核对工作项归属再对该真实任务做 `record_activity` 探测（`CONTROLLER_STALE` 或任何错误立即停止并标注「已被在线主控接管/租约无效」，绝不抢占）；若无已派发任务则新建工作项并领新租约，后续提交遇 `REQUEST_CONFLICT` 立即停止并标 `needs_manual` |
| 验收方式 | 在线执行 `scripts/check.py` 与跨家族终审 | 过夜仅做 `batch.py candidate` 预检；次日由在线总控审阅晨报后决定是否进入在线审核与合入 |

## 启动与停止命令

默认开启 dry-run（仅校验队列并输出计划，不连接 Hub）：

```bash
python scripts/overnight.py --queue examples/overnight/queue.example.json
```

显式派发运行（必须加 `--run`）：

```bash
python scripts/overnight.py --queue examples/overnight/queue.example.json \
  --run --until 07:30 --max-tasks 10 --max-hours 8 \
  --output-dir /tmp/agent-hub-overnight
```

- **停止方式**：到达 `--until HH:MM`、`--max-tasks`、`--max-hours` 或收到 `CONTROLLER_STALE` 时自动退出；也可在终端 `Ctrl-C` 中断（重启后凭稳定 `request_id=overnight:<日期>:<id>` 自动对账）。
- **并发限制**：`--max-parallel` 默认 `1`，最大 `2`。

## 晨报字段（`report.md` / `report.json`）

输出目录生成 `report.md`（≤80 行摘要）与 `report.json`（完整结构）：

- 顶层字段：`date`、`dry_run`、`stopped_reason`、`work_item_id`、`controller_id`、`controller_epoch`、`exhausted_agents`、`items`
- 每项字段：
  - `id` / `kind` / `agent` / `mode` / `base_ref` / `request_id` / `task_id`
  - `status`：任务终态、`skipped`、`needs_manual` 或 `dry_run_valid`
  - `candidate_sha`：`edit_worktree` 成功后的候选提交 SHA
  - `candidate_result`：`scripts/batch.py candidate` 结果（`passed` / `failed: ...` / `skipped_deadline` / `not_applicable`）；每次使用唯一目录 `<output>/checkouts/<id>-<nonce>` 重新检出，旧目录仅按精确前缀 `<id>-` 匹配并在 `previous_checkouts` 列出，不复用不删除
  - `failure_category`：`quota_exhausted` / `timeout` / `cancelled` / `cancel_pending` / `interrupted` / `task_failed` / `candidate_failed` / `needs_manual`
  - `skip_reason`：低风险校验不通过、预算截止或额度熔断的跳过原因

## 低风险校验与已知限制

- **白名单与路径限制**：`docs`/`tests`/`lint_fix` 仅允许 `edit_worktree`（须提供 `stage/...` 或完整 SHA 的 `base_ref`，禁止 `main`），`review_readonly`/`inspect` 仅允许 `read_only`（提交时不传 `base_ref`）；`allowed_paths` 经 `posixpath.normpath` 与小写规范化后禁止含 `..` 或触及核心模块（含 `service.py`、`store.py`、`workspaces.py`、`workspace_integrity.py`、`verification.py`、`processes.py`、`seatbelt.py`、`quarantine.py`、`adapters/`、`scripts/check.py` 等）；所有 kind 均禁止 `claude` 适配器。
- **启发式指令检查**：对 `prompt` 中的 `push` / `merge` / `删除分支` 等关键词做简单正则拦截，属启发式防呆，不能替代在线总控的代码审阅。
- **额度熔断**：检测到 `usage limit` / `429` / `quota` 后，该执行器当晚不再派发新任务。
- **输出隔离**：`--output-dir` 与 `candidate --checkout` 必须位于仓库外部目录，保证仓库工作区洁净。
