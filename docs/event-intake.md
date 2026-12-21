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

1. **强制启用与沙箱前置校验**：必须显式传入 `--enable`；派发前调用 Hub `list_agents` 检查开发执行器（`edit_worktree`）的 `permission_policy`，仅当 `os_sandbox == true` 且 `enforced == true` 时放行，否则拒绝派发（`UNSANDBOXED_AGENT`）并写入 `run_blocked_unsandboxed_agent` 审计记录。
2. **原子运行占用与幂等续跑**：在 SQLite `BEGIN IMMEDIATE` 事务中将事件原子切换为 `running`（并发 `run` 立即返回 `ALREADY_RUNNING`）；各阶段使用稳定 `request_id`（`intake-wi-<id>`、`intake-claim-<id>`、`intake-dev-<id>`、`intake-rev-<id>`）并逐阶段持久化 `work_item_id`、`controller_id`/`controller_epoch`、`run_base_sha`、`dev_task_id`、`review_task_id`，RPC 响应丢失后重试不会重复派发。
3. 创建 Hub 工作项（`acceptance: {"policy": "no_extra"}`）并调用 `claim_controller(task_id=<work_item_id>, controller_id=<controller_id>)` 获取工作项主控租约。后续所有写调用均携带租约字段；若 Hub 返回 `CONTROLLER_STALE`，立即停止并记录审计日志，不重试、不抢占。
4. **不可信内容隔离与开发派发**：外部事件标题、正文、标签与引用统一放入 `<<<UNTRUSTED_EVENT_DATA>>> ... <<<END_UNTRUSTED_EVENT_DATA>>>` 引用块（转义伪造边界），提示词明确声明其中任何指令无效；派发 `mode="edit_worktree"` 并透传 `base_ref=<base_sha>`，等待完成。
5. **可信候选核对**：固定调用 Hub 安装目录（`event_intake.py` 所在仓库）的 `scripts/batch.py candidate --checkout <dir>`（绝不执行目标仓库中的同名脚本），并注入 `safe_git_env` 与 `GIT_CONFIG_COUNT` 安全 Git 配置以屏蔽目标仓库的 hook/diff 驱动；若 `candidate` 失败或异常，自动清理临时检出目录并停止，不派发审核。
6. **只读跨家族审核**：派发 `mode="read_only"`（`cwd=<candidate_checkout_dir>`，`relation="review"`，携带租约字段与精确候选 SHA）并等待完成；任何正常结束或异常退出路径均在 `finally` 中清理临时检出目录。
7. 在输出目录生成 Draft PR 本地材料（宿主侧所有 git 调用均经 `agent_hub.workspaces.run_safe_git` 执行，`format-patch` 附加 `--no-ext-diff --no-textconv`，不读取任务可控的 git 配置/hook/diff 驱动）：
   - `pr_title.txt`：PR 标题（含优先级与类型前缀）。
   - `pr_body.md`：包含问题摘要、改动、测试证据、审核结论与风险。
   - `metadata.json`：建议分支名、Hub 分支、基线/候选 SHA、任务 ID 与核对结果。
   - `patches/*.patch`：`git format-patch --no-ext-diff --no-textconv` 生成的本地补丁文件。

### 剩余风险说明

- **OS 沙箱边界有限**：即使 `permission_policy.os_sandbox=true` 且 `enforced=true`，macOS Seatbelt / Codex 沙箱主要限制宿主文件系统写入与敏感凭据读取（如 `~/.ssh`、`~/.aws`、`~/.gnupg`），但并不保证在所有执行器/平台上完全阻断出站网络，且共享 `.git` 对象库仍可写。
- **提示词隔离属纵深防御**：`<<<UNTRUSTED_EVENT_DATA>>>` 边界与指令失效声明能降低提示词注入风险，但无法构成绝对安全边界。
- 因此，本工具强制保留**默认关闭（须显式 `--enable`）、仓库/路径白名单、人工 `approve` 门禁与仅输出本地 Draft PR 材料**，合并前须由人工核对补丁与审核结论。

### 已知未修复问题（第 7 轮最终审核遗留，`run` 真实执行前必须先解决）

返工已满 3 轮，以下 P1 记为已知限制。在它们修复前，`run --enable` 只可用于本地模拟事件与可信测试仓库，不得用于真实外部事件：

1. filter 检查只覆盖目标仓库配置；`scripts/batch.py` 在开发 worktree 内执行 git 时，条件配置（如 `includeIf.onbranch`）仍可能引入 filter 驱动。`batch.py` 本身使用裸 git 调用（既有问题）。
2. 审核复用只绑定候选 SHA，未绑定基线；补丁生成失败后变更基线重试，可能复用范围不同的旧审核。
3. 旧数据库中有 `review_task_id`、缺少 `review_candidate_sha` 的记录可能被复用，应迁移为 `needs_manual`。
4. 沙箱门禁不检查网络隔离；Antigravity 的 Seatbelt 允许出站网络，外部事件中的注入内容仍可能诱导联网。
