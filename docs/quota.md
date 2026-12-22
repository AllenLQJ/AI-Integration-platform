# 订阅额度预检与自动切换（`quota`）

Agent Hub 可在派发本机任务前读取订阅剩余额度，在额度紧张时给出提醒、用尽时拦截并列出本机可用替代执行器；可选地在满足条件时自动切换 Antigravity 账号。该功能默认关闭。

## 1. 配置（`config.json` 顶层 `quota`）

```json
{
  "quota": {
    "enabled": false,
    "warn_percent": 80,
    "block_percent": 95,
    "cache_seconds": 300,
    "timeout_seconds": 10,
    "orca_cli": null,
    "auto_switch": false,
    "switch_below_percent": 80,
    "switch_cooldown_seconds": 1800
  }
}
```

- `enabled`（默认 `false`）：总开关。关闭时行为与未引入本模块完全一致。
- `warn_percent`（默认 `80`）：达到或超过该百分比时状态为 `tight`。须满足 `0 < warn_percent < block_percent <= 100`。
- `block_percent`（默认 `95`）：达到或超过该百分比时状态为 `exhausted`。
- `cache_seconds`（默认 `300`，范围 `1–86400`）：成功读数缓存时间（秒）。失败读数固定短缓存 `min(60, cache_seconds)` 秒，避免每次派发重复等待超时。
- `timeout_seconds`（默认 `10`，范围 `1–120`）：单次外部命令及并发单飞等待的最长耗时（秒）；超时会终止子进程树。
- `orca_cli`（默认 `null`）：显式指定 Orca CLI 路径。省略时按 `ORCA_CLI_COMMAND` → `PATH` 中的 `orca` → `/Applications/Orca.app/Contents/Resources/bin/orca` 顺序查找；显式指定但文件不存在时不会回退到其他路径。
- `auto_switch`（默认 `false`）：是否允许在 Antigravity 池用尽时自动切换账号。
- `switch_below_percent`（默认 `80`）：候选账号同池已用百分比必须严格小于该值，且须满足 `0 < switch_below_percent <= warn_percent`。
- `switch_cooldown_seconds`（默认 `1800`，范围 `0–86400`）：两次切换尝试的最小间隔（秒）。
- 未知键或非法类型/范围均会报 `INVALID_CONFIG`。

### 执行器与池映射

支持四个池 ID：`codex`、`claude`、`antigravity_gemini`、`antigravity_claude_gpt`。

- 默认映射：Codex → `codex`；Claude → `claude`；Antigravity 按 `model` 前缀判断（`gemini-*` → `antigravity_gemini`，`claude-*`/`gpt-*` → `antigravity_claude_gpt`，其他为 `null`）；`remote`、`command`、`plugin`、`muse` 为 `null`。
- 可通过 `agents.<名>.quota_pool` 显式覆盖为上述池 ID 或 `null`。
- 远端节点（`node_id` 非本机）上的任务不做额度判断。

## 2. 状态含义

每个池取所有未过期窗口中 `usedPercent` 最高的一个判定：

- `normal`：`< warn_percent`（默认 `< 80`），正常放行。
- `tight`：`warn_percent` 到 `block_percent` 之间（默认 `80–95`），放行并在返回值中附带 `quota` 与提示“额度紧张，建议留给核心审核”。
- `exhausted`：`>= block_percent`（默认 `>= 95`），默认拦截并报 `QUOTA_EXHAUSTED`。
- `unknown`：缺少数据、`status != "ok"`、字段缺失或类型异常（含 `bool`、`NaN`、负数）、读数 `updatedAt` 早于 30 分钟、或全部窗口均已过 `resetsAt`。`unknown` 不会拦截派发，并附带固定短码 `reason`（如 `source_unavailable`、`timeout`、`bad_data`、`stale`）。

当缓存窗口已过 `resetsAt` 时，不会直接沿用旧的用尽状态，而是先刷新一次；若刷新后仍过期则忽略该窗口，无可用窗口则判为 `unknown`。

## 3. 派发拦截与强制派发

适用于 `submit_task`、`continue_task`、`switch_executor`：

1. 在获取任何锁之前按缓存规则预热目标池（已存在 `request_id` 的幂等重放直接跳过，不触发查询或切换）。
2. 在全部既有校验（重放、主控租约、节点、模式、工作区）通过之后、写入任务之前，仅使用缓存结果判定，不在持锁期间做外部 I/O。
3. 拦截时返回 `QUOTA_EXHAUSTED`，消息包含池名、已用百分比与恢复时间，`details` 包含 `quota`、本机其他池中支持该模式且非 `exhausted` 的 `alternatives`、以及 `force_quota` 说明。Hub 只列出候选，不会自动更换执行器。
4. 传入 `force_quota=true`（严格布尔值）可跳过拦截且不触发账号切换，并在新任务上记录一条含池与已用百分比的 `system` 事件。`force_quota` 不进入任何幂等摘要；旧请求重放无论是否带 `force_quota` 均直接返回原任务。
5. `list_agents`（精简与 `verbose`）会在锁外为每个有池的本机执行器附带 `quota` 字段；未启用时不加该字段。
6. 任务以失败结束且错误文本明确命中额度/限流错误（如 `usage limit`、`quota exceeded/reached`、`rate limit`、`HTTP 429`）时，立刻作废该池缓存。
7. 自动返工复用 `continue_task`，持锁期间仅读缓存；被拦截时记录既有的“无法自动返工：QUOTA_EXHAUSTED”事件。

## 4. Antigravity 自动切换账号

仅在 `auto_switch=true` 时启用，且必须同时满足以下全部条件才会切换：

1. 当前账号目标池为 `exhausted`。
2. 另一账号同池读数有效且 `usedPercent < switch_below_percent`。
3. 距上次切换尝试已过 `switch_cooldown_seconds`（失败、结果不明或切换后仍用尽同样计入冷却，避免来回切换）。
4. 切换不会导致 Antigravity 另一个“本机已有配置执行器在用的池”从可用（`normal`/`tight`）变成 `exhausted`。
5. 本机当前没有占槽的 Antigravity 任务（`running`、`waiting_for_user`、`cancelling`）。若存在占槽任务，直接返回 `QUOTA_EXHAUSTED` 并提示等待它们结束后重试。

切换在释放全部锁后串行执行；切换期间调度器暂停启动 Antigravity 排队任务（其他执行器照常派发），结束后清除标记并唤醒调度器。切换完成后会作废缓存并重新读取确认活动账号已变化，随后整体重试一次原请求，并在新任务上记录 `system` 事件（对外仅使用“账号 1”“账号 2”等顺序编号，不记录邮箱或 `accountId`）。

## 5. 已知限制与注意事项

- **依赖 Orca CLI**：当前仅实现 `OrcaQuotaSource`，依赖 `orca account list --json` 与 `orca account select`。不使用额度重置次数，不启用付费额度。
- **隐私脱敏**：仅提取数值与时间戳字段；Orca 原始输出、错误原文、邮箱与 `accountId` 均不会写入日志、事件、错误信息或 RPC 返回。
- **全局生效范围**：`orca account select` 会改变本机全局的 Antigravity 活动账号，影响之后在本机启动的所有 `agy` 进程（包括用户手动启动的会话）。
- **检查时机**：仅在派发时检查；已进入 `queued` 状态的任务在调度启动前不会复查额度。
- **冷却仅存内存**：`switch_cooldown_seconds` 的上次切换时间仅保存在 daemon 内存中，daemon 重启后会重新计时。
- **服务条款责任**：多账号自动切换是否符合相关服务条款由用户自行判断，因此 `auto_switch` 默认关闭。
