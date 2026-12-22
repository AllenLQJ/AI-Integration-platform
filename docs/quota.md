# 订阅额度预检与自动切换（`quota`）

Agent Hub 可在派发本机任务前读取订阅剩余额度，在额度紧张时给出提醒、用尽时拦截并列出本机可用替代执行器；可选地在满足条件时自动切换 Antigravity 账号。该功能默认关闭。

## 1. 配置（`config.json` 顶层 `quota`）

```json
{
  "quota": {
    "enabled": false,
    "warn_percent": 80,
    "block_percent": 95,
    "cache_seconds": 120,
    "near_limit_cache_seconds": 15,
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
- `cache_seconds`（默认 `120`，范围 `1–86400`）：成功读数缓存时间（秒）。失败读数固定短缓存 `min(60, cache_seconds)` 秒，避免每次派发重复等待超时；重读失败即视为 `unknown` 并放行，不沿用旧读数。单个池读不出来（`unknown`）时也按这个短缓存重读。
- `near_limit_cache_seconds`（默认 `15`，范围 `1–cache_seconds`）：当缓存里目标池 `>= warn_percent`（或已过 `resetsAt` 但 Orca 尚未更新）时，派发前若缓存早于此间隔就重新读取。
- `timeout_seconds`（默认 `10`，范围 `1–10`）：单次外部命令及并发单飞等待的最长耗时（秒）；超时会终止子进程树。单次派发（含预热、切换、复核与切回）总耗时上限 55 秒，客户端对应 HTTP 超时为 60 秒。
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
- `unknown`：缺少数据、`status != "ok"`、字段缺失或类型异常（含 `bool`、`NaN`、负数、超过 100 的百分比）、当前账号读数 `updatedAt` 早于 30 分钟、或全部窗口均已过 `resetsAt`。`unknown` 不会拦截派发，并附带固定短码 `reason`（如 `source_unavailable`、`timeout`、`bad_data`、`stale`）。

输出中包含 `checked_at`（Hub 查询时间）与 `updated_at`（Orca 读数自身的时间）。当缓存窗口刚过 `resetsAt` 时，不会直接沿用旧的用尽状态，而是先刷新一次；若 Orca 仍未更新，后续派发按 `near_limit_cache_seconds` 节流重读，并忽略过期窗口（无可用窗口则判为 `unknown`）。判定只使用 Orca 的账号实际用量，不用本机任务记录推算。

## 3. 派发拦截与强制派发

适用于 `submit_task`、`continue_task`、`switch_executor`：

1. 在获取任何锁之前按缓存规则预热目标池（已存在 `request_id` 的幂等重放直接跳过，不触发查询或切换）。
2. 在全部既有校验（重放、主控租约、节点、模式、工作区）通过之后、写入任务之前，仅使用缓存结果判定，不在持锁期间做外部 I/O。
3. 拦截时返回 `QUOTA_EXHAUSTED`，消息包含池名、已用百分比与恢复时间，`details` 包含 `quota`、本机其他池中支持该模式且非 `exhausted` 的 `alternatives`、以及 `force_quota` 说明。Hub 只列出候选，不会自动更换执行器。
4. 传入 `force_quota=true`（严格布尔值）可跳过拦截且不触发账号切换，并在新任务上记录一条含池与已用百分比的 `system` 事件。`force_quota` 不进入任何幂等摘要；旧请求重放无论是否带 `force_quota` 均直接返回原任务。
5. `list_agents`（精简与 `verbose`）会在锁外为每个有池的本机执行器附带 `quota` 字段；未启用时不加该字段。
6. 任务以失败结束且错误文本明确命中额度/限流错误（如 `usage limit`、`quota exceeded/reached`、`rate limit`、`HTTP 429`）时，立刻作废该池缓存。
7. 自动返工复用 `continue_task`，持锁期间仅读缓存；被拦截时记录既有的“无法自动返工：QUOTA_EXHAUSTED”事件。

### 等额度恢复

`agent-hub wait-quota <执行器或池>[,...] --timeout 秒数` 在后台等待，任一目标可派发就返回，输出各目标的 `quota`。

- 每 5 分钟、以及到了 `resets_at` 时重新向 Hub 读数，只按新读数判断；恢复后又被其他机器用完就继续等。
- 到时限时会做最后一次读数，已恢复就按可派发返回，因此最多可能超出时限约 15 秒。
- 退出码：`0` 可派发；`2` 超时；`4` 某个目标持续约 15 分钟读不到额度，或未启用额度检查、该执行器没有额度池。
- `list_agents` 中 `exhausted` 的池带 `switchable: true` 时，表示下一次派发会先自动切换账号，等待命令也按可派发处理。

## 4. Antigravity 自动切换账号

仅在 `auto_switch=true` 时启用，且必须同时满足以下全部条件才会切换：

1. 当前账号目标池为 `exhausted`。
2. 另一账号同池读数在 6 小时内有效（未激活账号不会随 `list` 刷新，读数可能较旧，仅作初步判断；已过 `resetsAt` 的窗口按已恢复处理，但至少要有一个窗口可判断）且 `usedPercent < switch_below_percent`。
3. 距上次切换尝试已过 `switch_cooldown_seconds`（失败、结果不明或复核不通过切回同样计入冷却，避免多次派发反复来回切换）。
4. 只要当前账号另一个“本机已有配置执行器在用的池”不是 `exhausted`（含 `unknown`），候选账号该池为 `exhausted` 就不切。
5. 本机当前没有占槽的 Antigravity 任务（`running`、`waiting_for_user`、`cancelling`，按适配器 `quota_provider='antigravity'` 统计，不受 `model` 缺失或 `quota_pool=null` 覆盖影响）。若存在占槽任务，直接返回 `QUOTA_EXHAUSTED` 并提示等待它们结束后重试。

切换在释放全部锁后串行执行，拿到切换锁后会重新做一遍全部校验（租约、占槽、额度）；切换期间提交的 Antigravity 任务会等切换和复核结束再判定（等待超过派发时限则报 `QUOTA_SWITCHING`，不建任务，可用同一 `request_id` 重试）；切换期间调度器暂停启动所有 `quota_provider='antigravity'` 的排队任务（其他执行器照常派发），结束后清除标记并唤醒调度器。切换成功后立即作废缓存并重新读取复核。Orca 在切换后的几秒内状态为 `fetching`（还没有新读数），Hub 每秒重读一次，最多等 15 秒；平时遇到 `fetching` 也不会按正常缓存时间保留：

- 新账号目标池 `< block_percent` 且未让另一个在用池变为 `exhausted`：继续派发，并在新任务上记录 `system` 事件（对外仅使用“账号 1”“账号 2”等顺序编号，不记录邮箱或 `accountId`）。
- 仍 `exhausted`，或另一个在用的池因此变成 `exhausted`：切回原账号一次并确认切回，返回 `QUOTA_EXHAUSTED`，冷却生效。
- 目标池复核读数为 `unknown`，且另一个在用池没有变为 `exhausted`：保留新账号并放行（查询失败不拖垮派发），在事件中注明未能复核。
- 切回也失败或无法确认：不再重试，作废缓存，在错误与 daemon 日志中记录短码 `account_uncertain`。

## 5. 已知限制与注意事项

- **依赖 Orca CLI 与读数滞后**：当前仅实现 `OrcaQuotaSource`，依赖 `orca account list --json` 与 `orca account select`。Orca 对当前账号的读数最多可能滞后约 5 分钟且无强制刷新命令；未激活的 Antigravity 账号读数可能更旧，仅在切换过去后更新。不使用额度重置次数，不启用付费额度。
- **多机共用账号**：当同一批订阅账号在多台机器上高频共用时，各机器上的 Hub 互不知情，不做跨机器协调；本机额度拦截只是尽力而为。
- **隐私脱敏**：仅提取数值与时间戳字段；Orca 原始输出、错误原文、邮箱与 `accountId` 均不会写入日志、事件、错误信息或 RPC 返回。
- **本机切换范围**：`orca account select` 针对本机生效，会改变之后在本机启动的所有 `agy` 进程（包括用户手动启动的会话）；对其他机器的影响未验证。
- **检查时机**：仅在派发时检查；已进入 `queued` 状态的任务在调度启动前不会复查额度。
- **冷却仅存内存**：`switch_cooldown_seconds` 的上次切换时间仅保存在 daemon 内存中，daemon 重启后会重新计时。
- **服务条款责任**：多账号自动切换是否符合相关服务条款由用户自行判断，因此 `auto_switch` 默认关闭。
