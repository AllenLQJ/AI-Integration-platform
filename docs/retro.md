# 批次复盘工具 (`scripts/retro.py`)

`scripts/retro.py` 从 Agent Hub 的本地数据库（默认 `~/.agent-hub/tasks.db`）只读提取审核结论、P0/P1 缺陷、返工记录与执行失败原因，去重归类后输出改进建议。工具**不修改任何仓库文件或 Hub 数据目录**。

## 用法

```bash
# 按 request_id 前缀复盘整批（输出 ≤80 行 Markdown 摘要）
python scripts/retro.py --request-prefix r7:

# 按一个或多个 work_item_id 复盘
python scripts/retro.py --work-item <id1> --work-item <id2>

# 输出完整 JSON 到 stdout（如需保存请由调用方自行重定向到仓库外路径）
python scripts/retro.py --request-prefix r7: --json

# 指定自定义 Hub 数据目录
python scripts/retro.py --data-dir /path/to/hub --request-prefix r7:
```

**只读机制**：工具仅输出到 `stdout`（不提供写文件参数）；运行前先把 `tasks.db` 及同目录的 `-wal` / `-shm`（如存在）按字节复制到临时目录，并在复制前后比对三者的 `(size, mtime_ns, inode)`，若发现并发变更最多重试 3 次，仍不一致则明确报错退出（绝不静默输出残缺结果）；一致后以 SQLite `?mode=ro` + `PRAGMA query_only = ON` 打开，绝不触碰源目录。

## 输出字段

- **默认 Markdown（≤80 行）**：批次总览（规模、首审通过率、P0/P1、跨条目复发/同条目未修复与失败分布）、条目概览表、去重问题归类（跨条目复发标 `[recurring]`，同条目连续轮次未修标 `[unfixed]`）、改进建议列表。
- **`--json` 顶层字段**：
  - `filter`：`data_dir`、`work_items`、`request_prefix`。
  - `summary`：`total_tasks`、`total_items`、`total_reviews`（仅含产出 `PASS`/`FAIL` 结论的审核轮次）、`total_review_attempts`（含失败/超时/取消等无结论审核尝试）、`total_reworks`、`total_rework_attempts`、`total_p0`、`total_p1`、`first_review_passed/failed/unknown/decided`、`first_pass_rate`（分母仅为有首审结论的条目 `first_review_decided`）、`failure_counts`、`cluster_count`、`recurring_cluster_count`、`unfixed_repeat_cluster_count`、`total_unfixed_repeats`、`total_cross_item_recurrences`。
  - `items[]`：逐条目统计（支持 `<前缀>:<波次>:<条目>:<角色>:<轮次>` 后的任意后缀如 `:s`/`3b`，并将 `<前缀>:core:<条目>:<角色>:<n>` 归入同一条目；排除 work item 根任务与 `:probe:` 探测任务），含 `reviews[]`（仅记录有 `PASS`/`FAIL` 结论的轮次，每轮含 `round`、`attempts`、`attempt_task_ids`、`verdict`、`p0_count`、`p1_count`、`files`、`findings[]`）、`review_rounds`、`review_attempts`、`rework_count`、`rework_attempts`、`rework_reasons`（不截断）、`first_review_passed`（取首个有结论的审核）、`failures[]`。
  - `clusters[]`：去重归类结果，含 `id`、`severity`、`representative`、`count`、`recurring`（跨条目复发）、`unfixed_repeats`（同条目连续轮次未修次数）、`cross_item_recurrences`（跨条目复发次数）、`items`、`files`、`recommendation`、`occurrences[]`。
  - `failures[]`：失败任务明细（覆盖 `failed` / `timed_out` / `interrupted` / `delivery_unknown`，`cancelled` 不算失败也不算 `quota`，错误详情不截断）及 `category`（`quota` / `permission` / `env` / `code` / `other`）。
  - `recommendations[]`：汇总建议，含 `source`、`type`（`new_test` / `lint_or_arch_rule` / `guide_update` / `executor_limit` / `prompt_template`；仅同条目连续未修且无跨条目复发时统一给 `prompt_template`）、`count`、`recurring`、`unfixed_repeats`、`cross_item_recurrences`、`items`、`reason`。

## 局限

1. **文本启发式解析**：审核结论（`PASS`/`FAIL`）与 `P0`/`P1`/`P2` 条目会跳过围栏代码块与引用块，支持列表项与行首直接严重级别；若正文同时出现 `PASS` 与 `FAIL` 歧义结论则判为 `UNKNOWN`。
2. **失败分类规则**：被取消（`cancelled`）的任务不计入失败或 `quota`；仅当错误信息明确含额度短语（如 `usage limit`、`quota reached`、`RESOURCE_EXHAUSTED`、`http 429`、`额度耗尽` 等）时才归入 `quota`；按关键字优先级（`quota` → `permission` → `env` → `code` → `other`）匹配，复合报错只归入最高优先级类别；无报错文本的 `timed_out` / `interrupted` / `delivery_unknown` 归入 `env`。
3. **相似度去重**：使用标准库 `difflib` 结合文件路径重叠度合并，存在少量误并或漏并，建议结合 `--json` 中的 `occurrences` 人工复核。
4. **快照一致性**：若复盘时 Hub 守护进程持续高频写入导致 3 次重试后快照仍不一致，工具会直接报错退出（返回码 2），稍后重试即可。
5. **只读建议**：工具仅输出到 `stdout`，不提供任何写文件入口，不自动修改代码、测试、文档或 `AGENTS.md`。
