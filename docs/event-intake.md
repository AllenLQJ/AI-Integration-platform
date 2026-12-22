# 外部事件驱动的开发闭环（`scripts/event_intake.py`）

本工具提供一套**默认关闭、人工审批、仅限本地仓库**的外部事件接入与闭环脚手架：将模拟或导出的外部事件 JSON 归一化、去重、限流、分类定级，经人工 `approve` 后通过 `agent_hub.client` 编排 Hub 开发与跨家族审核任务，最终在本地输出 Draft PR 所需材料。

> **安全边界**：本工具不连接 GitHub / CI / 告警等真实外部系统，不执行 `git push`，不创建真实 PR，也不发送任何外部网络请求。

---

## 1. 状态目录与配置

- **独立状态目录**：默认 `~/.agent-hub/intake/`，可通过 `--state-dir <dir>` 指定（测试与演练应使用临时目录）。
  - `intake.db`：SQLite 数据库，保存事件表（`events`）、令牌桶状态（`rate_limit_buckets`）与审计日志（`audit_logs`）。
  - `audit.jsonl`：同步追加的 JSONL 审计日志。
  - `drafts/<event_id>/`：默认 Draft PR 本地材料输出目录。
- **配置文件**：通过 `--config <path>` 指定，或自动读取 `<state-dir>/config.json`（示例见 `examples/intake/config.example.json`）。
  - `enabled`：默认 `false`；即使配置文件设为 `true`，执行 `run` 子命令时仍**必须显式传入 `--enable`**（配置无法绕过 `--enable` 门禁）。
  - `allowed_repos`：允许派发的本地仓库路径白名单（为空时拒绝所有派发）。
  - `allowed_path_prefixes` / `repo_allowed_paths`：允许执行器修改的路径前缀列表。
  - `dedup_window_seconds`：去重窗口期（默认 `3600` 秒）；窗口内保留已完成（`completed`）事件的去重记录，避免重复导入生成新 ID。
  - `rate_limit`：全局（`global`）与按事件源（`per_source`）令牌桶参数（`capacity`、`refill_per_second`）。超限事件进入 `rate_limited` 队列而不丢弃，可通过 `drain-queue` 放行。
  - `classification`：可配置的分类关键字、核心模块列表（命中自动提升优先级）、`severity` 映射与重复次数升级阈值（`escalation_count`）。
  - `execution`：默认开发执行器（`dev_agent`）、跨家族审核执行器（`review_agent`）、工作项主控标识（`controller_id`，默认 `"event-intake"`）、超时时间与 `hub_data_dir`。

---

## 2. 事件源适配与扩展

内置三类事件源适配器（示例文件见 `examples/intake/`）：

| 事件源 (`source`) | 示例文件 | 说明 |
|---|---|---|
| `github_issue` | `examples/intake/github_issue.json` | Issue 标题、正文、标签、编号/URL |
| `ci_failure` | `examples/intake/ci_failure.json` | Workflow/Job、Run ID、失败测试名、错误日志摘要 |
| `app_alert` | `examples/intake/app_alert.json` | 服务名、告警名、告警消息、堆栈与严重级别 |

所有事件统一归一化为 8 个标准字段：
`{source, repo, title, body, labels, severity, occurred_at, raw_ref}`。

**新增事件源**：在 `scripts/event_intake.py` 中使用 `@register_adapter("<name>")` 或调用 `register_source("<name>", parser_fn)` 注册一个解析函数即可，无需修改核心流程。

---

## 3. 常用命令

```bash
# 1. 导入事件（支持单文件或多文件）
python scripts/event_intake.py --state-dir /tmp/intake-state --config /tmp/intake.json \
  ingest examples/intake/github_issue.json examples/intake/ci_failure.json

# 2. 查看事件列表与详情（含分类理由、去重指纹、白名单状态）
python scripts/event_intake.py --state-dir /tmp/intake-state list
python scripts/event_intake.py --state-dir /tmp/intake-state show <event_id>

# 3. 限流队列放行（当令牌桶补充后）
python scripts/event_intake.py --state-dir /tmp/intake-state --config /tmp/intake.json drain-queue

# 4. 人工审批（未 approve 的事件无法派发）
python scripts/event_intake.py --state-dir /tmp/intake-state --config /tmp/intake.json \
  approve <event_id> --by alice --note "confirmed"
# 或拒绝：
python scripts/event_intake.py --state-dir /tmp/intake-state reject <event_id> --reason "duplicate"

# 5. 运行闭环（默认关闭且默认 --dry-run；仅打印计划的 Hub 调用）
python scripts/event_intake.py --state-dir /tmp/intake-state --config /tmp/intake.json \
  run <event_id> --enable

# 6. 实际派发到测试 Hub daemon 并生成 Draft PR 本地材料（需显式 --execute）
# 注意：真实执行需先启动独立数据目录/端口的测试 daemon 进行验证，避免直接连到生产 ~/.agent-hub：
#   python -m agent_hub daemon --data-dir /tmp/hub-test-data
python scripts/event_intake.py --state-dir /tmp/intake-state --config /tmp/intake.json \
  run <event_id> --enable --execute --hub-data /tmp/hub-test-data --output-dir /tmp/draft-pr
```

> **测试验证提醒**：`run` 默认关闭且默认 `--dry-run`。需要真实执行（`--enable --execute`）时，请务必连到独立数据目录与独立监听端口的**测试 daemon**（例如 `python -m agent_hub daemon --data-dir /tmp/hub-test-data`，配合 `--hub-data /tmp/hub-test-data`）进行验证，不要直接指向真实 `~/.agent-hub`。

---

## 4. 闭环流程、安全隔离与 Draft PR 本地材料

执行 `run <event_id> --enable --execute` 时按以下顺序编排并全程写入审计日志：

1. **强制启用、输出目录预检与沙箱/网络隔离前置校验**：必须显式传入 `--enable`；派发前先预检输出目录（拒绝符号链接、非空无关目录或其他事件产物目录，报 `OUTPUT_DIR_NOT_EMPTY` 提示换目录），随后在任何状态占用或派发之前调用 Hub `list_agents` 检查开发执行器（`edit_worktree`）与审核执行器（`read_only`）的 `permission_policy`：
   - 必须同时满足 `os_sandbox == true` 且 `enforced == true`，否则拒绝派发（`UNSANDBOXED_AGENT`）并写入 `run_blocked_unsandboxed_agent` 审计记录；
   - 必须满足 `network_isolated == true`（缺失、`null` 或 `false` 一律视为未隔离，无绕过开关），否则拒绝派发（`UNISOLATED_NETWORK`）并写入 `run_blocked_unisolated_network` 审计记录。
2. **原子运行占用、基线锁定与审核双绑定**：
   - 在 SQLite `BEGIN IMMEDIATE` 事务中将事件原子切换为 `running`（并发 `run` 立即返回 `ALREADY_RUNNING`）；各阶段使用稳定 `request_id`（`intake-wi-<id>`、`intake-claim-<id>`、`intake-dev-<id>`、`intake-rev-<id>`）并逐阶段持久化 `work_item_id`、`controller_id`/`controller_epoch`、`run_base_sha`、`dev_task_id`、`review_task_id`、`review_base_sha`、`review_candidate_sha`、`review_request_id`。
   - **基线持久化即锁定**：`run_base_sha` 在首次占用时一经持久化即锁定且不可覆盖，无论处于哪个阶段；后续重试若显式传入不同的 `--base` 一律拒绝（`BASE_SHA_MISMATCH`，不改变事件原有的可重试性；若已有审核参数则优先按下方规则走 `REVIEW_BASE_MISMATCH` + `needs_manual`）。不带 `--base` 可用原基线继续，要换基线需重新导入为新事件。
   - **审核结论双绑定**：在派发审核之前同时持久化 `review_base_sha`、`review_candidate_sha`、`review_checkout_dir`、`review_request_id`。重试时基于 `claim_for_run` 重新读取的记录校验：只要已持久化审核参数，当前基线或候选与持久化值任一不符，立即标记 `needs_manual`（`REVIEW_BASE_MISMATCH` 或 `CANDIDATE_SHA_MISMATCH`）并写审计，绝不复用、不重新派发、不生成补丁，且不覆盖原 `run_base_sha` 与 `review_*` 记录。
   - **旧库迁移与运行时守卫**：打开数据库时在单个 `BEGIN IMMEDIATE` 事务内，将状态非 `completed`/`rejected`/`needs_manual`、带有 `review_task_id` 或 `review_request_id` 但缺少 `review_candidate_sha` 或 `review_base_sha`（`NULL` 或空串）的旧记录迁移为 `needs_manual`（`last_error_code=LEGACY_REVIEW_UNBOUND`），保留原字段并写一条审计（含 `previous_error_code`，已是 `needs_manual` 的记录不再改动，重复打开不重复写，不以 `run_base_sha` 回填 `review_base_sha`）；`run_event` 运行时另设相同守卫作为纵深防御。
3. 创建 Hub 工作项（`acceptance: {"policy": "no_extra"}`）并调用 `claim_controller(task_id=<work_item_id>, controller_id=<controller_id>)` 获取工作项主控租约。后续所有写调用均携带租约字段；若 Hub 返回 `CONTROLLER_STALE`，立即停止并记录审计日志，不重试、不抢占。
4. **不可信内容隔离与开发派发**：外部事件标题、正文、标签与引用统一放入 `<<<UNTRUSTED_EVENT_DATA>>> ... <<<END_UNTRUSTED_EVENT_DATA>>>` 引用块（转义伪造边界），提示词明确声明其中任何指令无效；派发 `mode="edit_worktree"` 并透传 `base_ref=<base_sha>`，从 `submit_task` 返回的 `id` 字段读取任务 ID（缺失或非非空字符串时报 `INVALID_TASK_RESPONSE` 并停止，不继续派发，重试时凭稳定 `request_id` 幂等取回同一任务）；等待完成后经 `get_result.answer` 读取开发摘要（允许为空，Draft PR 中写为 `(无)`）。
5. **Filter 预检与可信候选核对**：运行 `candidate` 前同时在主仓库与开发 worktree（`<hub_data>/worktrees/<dev_task_id>`，存在时）两个上下文探测生效的 `filter.*` 配置（覆盖 `includeIf.onbranch` 等条件配置），并检查 git common dir 的 `info/attributes` 及候选提交树内的 `.gitattributes` 是否包含 `filter=`，发现即拒绝（`UNSAFE_REPO_FILTER`）。随后固定调用 Hub 安装目录（`event_intake.py` 所在仓库）的 `scripts/batch.py candidate --checkout <dir>`（绝不执行目标仓库中的同名脚本），并注入 `safe_git_env` 与 `GIT_CONFIG_COUNT` 安全 Git 配置；若 `candidate` 失败或异常，自动清理临时检出目录并停止，不派发审核。
6. **只读跨家族审核**：派发 `mode="read_only"`（`cwd=<candidate_checkout_dir>`，`relation="review"`，携带租约字段与精确基线/候选 SHA），从 `submit_task` 返回的 `id` 字段读取任务 ID（缺失或非非空字符串时报 `INVALID_TASK_RESPONSE` 并停止）；等待完成后经 `get_result.answer` 读取审核输出，若为空或仅空白则标记 `failed`（`REVIEW_SUMMARY_MISSING`）且不生成 Draft PR（重试时可重新读取 `get_result`）；任何正常结束或异常退出路径均在 `finally` 中清理临时检出目录。
7. **范围断言与 Draft PR 本地材料（临时目录生成并原子发布）**：生成 Draft PR 前再次断言补丁范围 `base..head` 与持久化的 `review_base_sha..review_candidate_sha` 完全一致；随后在输出目录同级（同一文件系统）的独立临时目录中生成全部材料（宿主侧所有 git 调用均经 `agent_hub.workspaces.run_safe_git` 执行，`format-patch` 附加 `--no-ext-diff --no-textconv`），检查 `rev-list`/`log`/`diff`/`format-patch` 全部退出码为 0 且补丁数等于 `rev-list --count base..candidate`（且大于 0），任一失败即清理临时目录、抛出 `DRAFT_GENERATION_FAILED` 并将事件标记为 `failed`（可重试，绝不 `completed`）。发布前再次校验输出目录：目录不存在或为空直接发布；若仅含同一 `event_id` 的本工具已知产物，则先将旧目录改名为同级可见备份 `<输出目录名>.bak-<UTC时间戳>-<短随机>` 再发布新目录，**备份永不自动删除**（路径写入返回值 `previous_output_backup`、审计日志及 CLI 输出，需用户自行清理），发布失败时尝试恢复旧目录并在恢复失败时报错给出完整备份路径；其余情况或符号链接均拒绝（`OUTPUT_DIR_NOT_EMPTY`）。`metadata.json` 与返回值中的 `patch_files` 均指向最终发布路径：
   - `pr_title.txt`：PR 标题（含优先级与类型前缀）。
   - `pr_body.md`：包含问题摘要、改动、测试证据（开发摘要为空时写 `(无)`）、审核结论（标注为「审核执行器原文，需人工判断」，不把任务 `succeeded` 当作审核通过）与风险。
   - `metadata.json`：含 `event_id`、建议分支名、Hub 分支、基线/候选 SHA、`review_base_sha`、`review_candidate_sha`、任务 ID、核对结果、最终发布路径 `patch_files`，以及 `review_summary` / `review_summary_note`（「审核执行器原文，需人工判断」）。
   - `patches/*.patch`：`git format-patch --no-ext-diff --no-textconv` 生成的本地补丁文件（仅含本次产物）。

### 剩余风险与当前适用范围

- **当前无满足门禁的跨家族执行器组合，真实外部事件仍不启用**：
  - 按现有执行器实现，Antigravity（macOS Seatbelt 或无沙箱）允许出站网络（`network_isolated=false`），无法通过 `run` 的网络隔离门禁；Claude、Muse、remote、delegate 及默认 `web_search="default"` 的 Codex 均为 `network_isolated=false`。
  - 仅配置了 `web_search="disabled"`（且沙箱生效、命令网络关闭）的 Codex 实例，或 `isolation.network="none"` 的容器执行器可报告 `network_isolated=true`（而 `network="none"` 容器内需要直连云端模型 API 的 CLI 无法工作）。
  - 因此当前不存在满足网络隔离门禁的跨家族开发/审核组合，示例配置保持 `enabled: false`，本工具仍仅限本地模拟事件与可信测试环境演练，不得用于真实外部事件。
- **OS 沙箱边界有限**：即使 `os_sandbox=true`、`enforced=true` 且 `network_isolated=true`，宿主机 Codex 沙箱在 `:root=read` 下仍可读用户可读文件，且共享 `.git` 对象库仍可写（依赖宿主侧 `run_safe_git` 与 `ref_integrity` 兜底）。
- **提示词隔离属纵深防御**：`<<<UNTRUSTED_EVENT_DATA>>>` 边界与指令失效声明能降低提示词注入风险，但无法构成绝对安全边界。
- **强杀残留 `running` 状态**：进程被强杀可能让事件停在 `running`，会阻止重复派发，需要人工处理。
- 因此，本工具强制保留**默认关闭（须显式 `--enable`）、仓库/路径白名单、人工 `approve` 门禁与仅输出本地 Draft PR 材料**，合并前须由人工核对补丁与审核结论。
