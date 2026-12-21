# 任务状态机

任务状态分为三类：初始态 `queued`（`agent_hub.store.Store.create` 写入）、在途态 `agent_hub.store.WORKER_HELD_STATES`（`running`、`waiting_for_user`、`cancelling`），以及终态 `agent_hub.models.TERMINAL`（`succeeded`、`failed`、`timed_out`、`cancelled`、`interrupted`、`delivery_unknown`）。普通更新不可逆转终态（`agent_hub.store.Store._update_task` 遇到终态直接返回 `False`）；唯一受控特例是 `agent_hub.service.Service.reconcile_task` 在核实完整远端完成证据后，经 `agent_hub.store.Store.apply_reconcile` 允许 `interrupted` / `delivery_unknown` → `succeeded`。

```mermaid
stateDiagram-v2
    [*] --> queued : Store.create 写入
    queued --> running : 调度器派发 (_dispatch_tasks)
    running --> queued : 执行线程启动失败回退 (_dispatch_tasks)
    queued --> cancelled : cancel_task 取消
    queued --> failed : 隔离不支持 / 执行器不可用
    queued --> interrupted : 目标工作区已被隔离 (WORKSPACE_UNCERTAIN)

    running --> waiting_for_user : waiting_for_user 事件
    waiting_for_user --> running : resume_task / user_wait_resumed
    running --> cancelling : cancel_task 置位
    waiting_for_user --> cancelling : cancel_task 置位

    running --> succeeded : 执行器正常返回
    running --> failed : 执行异常 / EXECUTION_LOST / 篡改 / 落盘失败
    running --> timed_out : 超时定时器触发 (TIMED_OUT)
    running --> cancelled : 服务停机取消 (Service.close / SERVICE_STOPPED)
    running --> delivery_unknown : 远端投递状态未知 (DELIVERY_UNKNOWN)
    running --> interrupted : 服务重启 recover / 远端状态未知

    waiting_for_user --> timed_out : 等待超时或执行超时
    waiting_for_user --> cancelled : 服务停机取消 (Service.close / SERVICE_STOPPED)
    waiting_for_user --> interrupted : 服务重启 recover / 远端状态未知
    waiting_for_user --> delivery_unknown : 远端投递状态未知 (DELIVERY_UNKNOWN)
    waiting_for_user --> failed : 执行线程丢失 (EXECUTION_LOST) / 执行异常

    cancelling --> cancelled : 执行器停止确认 / 取消收尾
    cancelling --> timed_out : 取消期间超时定时器已触发
    cancelling --> interrupted : 服务重启 recover / 远端状态未知
    cancelling --> delivery_unknown : 远端投递状态未知 (DELIVERY_UNKNOWN)
    cancelling --> failed : 执行线程丢失 (EXECUTION_LOST) / 执行异常

    interrupted --> succeeded : reconcile_task 完整远端证据确认完成 (apply_reconcile)
    delivery_unknown --> succeeded : reconcile_task 完整远端证据确认完成 (apply_reconcile)

    interrupted --> [*]
    delivery_unknown --> [*]
    succeeded --> [*]
    failed --> [*]
    timed_out --> [*]
    cancelled --> [*]
```

## 关键设计选择与约束

- **在途登记先于状态落库**：`agent_hub.scheduler.SchedulerMixin._dispatch_tasks` 先将任务写入 `self.active` 再更新为 `running`，避免看门狗 `_watch_running_task` 在线程启动窗口误判 `EXECUTION_LOST`（有 `EXECUTION_LOST_GRACE_SECONDS` 宽限）。
- **人工恢复（`waiting_for_user` → `running`）**：`agent_hub.service.Service.resume_task` 仅在任务处于 `waiting_for_user`、仍在 `self.active` 且未超过 `wait_deadline` 时写恢复指令并切回 `running`；相同 `intervention_id` 的重试按收据幂等返回。
- **看门狗只警告不强杀**：`agent_hub.scheduler.SchedulerMixin._warn_if_stalled` 发现无进度仅记录 `stalled` 事件；只有线程已死才经 `_fail_execution_lost` 隔离工作区并落 `failed`。

## 服务重启恢复与工作区占用

- **重启恢复（`agent_hub.store.Store.recover`）**：服务启动时扫描所有 `WORKER_HELD_STATES` 任务，先持久化 `workspace_quarantined=True`（若 `edit_worktree` 尚未记录 `workspace`，先用 `planned_workspace` 补全以免回退到源目录），再将状态置为 `interrupted`。未自动重发，防止重复执行产生副作用。
- **哪些状态占用工作区**：
  1. `WORKER_HELD_STATES`（`running`、`waiting_for_user`、`cancelling`）：通过 `self.active` 占位（写任务独占，只读任务满足 `_shares_workspace` 时可共享，但写者等待时阻塞新读者防饥饿）。
  2. 待隔离收尾态（`pending_isolation`）：执行线程已退出 `self.active` 但隔离尚未持久化前仍占工作区。
  3. 已隔离工作区（`workspace_quarantined=1`）：阻止同工作区新任务启动（`queued` 任务直接落 `interrupted`，新 `submit` 报 `WORKSPACE_UNCERTAIN`），直到终态后由 `agent_hub.store.Store.clear_workspace_quarantine` 人工解除。
- **核对后补救**：`interrupted` 与 `delivery_unknown` 任务若已持久化 `accepted`/`baseline`/`session_id`，可通过 `agent_hub.service.Service.reconcile_task` 向远端核对，仅当核实完整远端完成证据（`allow_complete=True` 且 `evidence_ok` 成立）时由 `agent_hub.store.Store.apply_reconcile` 转为 `succeeded`。
