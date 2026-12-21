# 批次复盘工具 (`scripts/retro.py`)

`scripts/retro.py` 从 Agent Hub 的本地数据库（默认 `~/.agent-hub/tasks.db`）只读提取审核结论、P0/P1 缺陷、返工记录与执行失败原因，去重归类后输出改进建议。工具**不修改任何仓库文件或 Hub 数据目录**。

## 用法

```bash
# 按 request_id 前缀复盘整批（输出 ≤80 行 Markdown 摘要）
python scripts/retro.py --request-prefix r7:

# 按一个或多个 work_item_id 复盘
python scripts/retro.py --work-item <id1> --work-item <id2>

# 输出完整 JSON 到仓库外文件
python scripts/retro.py --request-prefix r7: --json --out /tmp/r7-retro.json

# 指定自定义 Hub 数据目录
python scripts/retro.py --data-dir /path/to/hub --request-prefix r7:
```

**只读机制**：运行前先把 `tasks.db` 及同目录的 `-wal` / `-shm`（如存在）按字节复制到临时目录，再以 SQLite `?mode=ro` + `PRAGMA query_only = ON` 打开，绝不触碰源目录。

## 输出字段

- **默认 Markdown（≤80 行）**：批次总览（规模、首审通过率、P0/P1 与失败分布）、条目概览表、去重问题归类（出现 ≥2 次标 `[recurring]`）、改进建议列表。
- **`--json` 顶层字段**：
  - `filter`：`data_dir`、`work_items`、`request_prefix`。
  - `summary`：`total_tasks`、`total_items`、`total_reviews`、`total_reworks`、`total_p0`、`total_p1`、`first_review_passed/failed/unknown`、`first_pass_rate`、`failure_counts`、`cluster_count`、`recurring_cluster_count`。
  - `items[]`：逐条目统计，含 `reviews[]`（每轮 `verdict`、`p0_count`、`p1_count`、`files`、`findings[]`）、`rework_count`、`rework_reasons`、`first_review_passed`、`failures[]`。
  - `clusters[]`：去重归类结果，含 `id`、`severity`、`representative`、`count`、`recurring`、`items`、`files`、`recommendation`、`occurrences[]`。
  - `failures[]`：失败任务明细及 `category`（`quota` / `permission` / `env` / `code` / `other`）。
  - `recommendations[]`：汇总建议，含 `source`、`type`（`new_test` / `lint_or_arch_rule` / `guide_update` / `executor_limit` / `prompt_template`）、`count`、`recurring`、`items`、`reason`。

## 局限

1. **文本启发式解析**：审核结论（`PASS`/`FAIL`）与 `P0`/`P1`/`P2` 条目基于行首及常见 Markdown 列表格式匹配；非标准措辞或自由散文可能漏提或判为 `UNKNOWN`。
2. **失败分类规则**：按关键字优先级（`quota` → `permission` → `env` → `code` → `other`）匹配，复合报错只归入最高优先级类别。
3. **相似度去重**：使用标准库 `difflib` 结合文件路径重叠度合并，存在少量误并或漏并，建议结合 `--json` 中的 `occurrences` 人工复核。
4. **快照一致性**：若复盘时 Hub 守护进程正在并发写入，按字节复制的 WAL 快照可能包含短暂不一致；如遇读取错误，稍后重试即可。
5. **只读建议**：工具仅输出建议，不自动修改代码、测试、文档或 `AGENTS.md`。
