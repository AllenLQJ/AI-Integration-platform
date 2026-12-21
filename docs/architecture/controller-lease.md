# 主控租约（按工作项生效）

主控租约用于在多会话接管时防止旧主控（脑裂）继续派发或修改任务状态，核心实现位于 `src/agent_hub/verification.py` 与 `src/agent_hub/service.py`。

```mermaid
sequenceDiagram
    participant A as 主控 A (epoch=1)
    participant Hub as Hub Service / Verification
    participant B as 主控 B (接管方)

    A->>Hub: claim_controller(task_id=work_item_id, controller_id="A")
    Hub-->>A: epoch=1
    A->>Hub: submit_task(work_item_id, request_id="r1", controller_id="A", controller_epoch=1)
    Hub-->>A: 创建 task_1 (queued)
    Note over A: 主控 A 中断/离线
    B->>Hub: claim_controller(task_id=work_item_id, controller_id="B")
    Hub-->>B: epoch=2 (递增并写入 work_item_controllers)
    A->>Hub: submit_task(work_item_id, request_id="r2", controller_id="A", controller_epoch=1)
    Hub-->>A: 拒绝 CONTROLLER_STALE (旧 epoch 被围栏拦截)
    B->>Hub: submit_task(work_item_id, request_id="r1", 原样参数)
    Hub-->>B: 幂等重放直接返回原 task_1 (不校验租约)
```

## 关键设计选择

- **工作项租约 vs 旧的按根租约**：`agent_hub.verification.Verification.claim` 通过 `_resolve_lease_target_db` 优先解析工作项：若目标属于 `work_items` 或任务链已关联 `work_item_id`，租约写入 `work_item_controllers` 表，覆盖该工作项下全部开发、审核、返工任务；仅历史无工作项任务回退到按 `root_task_id` 写入 `controllers` 表。
- **epoch 连续性与生效时机**：`epoch` **仅在调用 `agent_hub.verification.Verification.claim` 时递增**（同一 `request_id` 的 `claim` 幂等重放不会再次递增 `epoch`），`link_task` 等关联操作不会递增 `epoch`。当对工作项执行 `claim` 时，`agent_hub.verification.Verification._max_member_legacy_epoch_db` 查询该工作项所有成员根任务在旧 `controllers` 表中的最大 `epoch`，新 `epoch` 取 `max(current_epoch, legacy_max) + 1`，确保从旧按根租约接管或迁入工作项后旧 `epoch` 绝不复燃。若待关联任务的祖先或后代已归属其他工作项，`agent_hub.work_items.WorkItems.link_task` 在写入时直接以 `WORK_ITEM_CONFLICT` 拒绝跨工作项关联，不支持合并不同工作项。
- **锁集合与重解析**：`agent_hub.verification.Verification.lease_lock_keys`（内部 `agent_hub.verification.Verification._lease_lock_keys_db`）按规范排序生成 `wi:<wid>` 与 `task:<root>` 锁键；`claim` 时通过 `agent_hub.verification.Verification._work_item_member_roots_db` 收集全部成员根任务（含 `work_item_members` 与旧 `tasks.data.work_item_id`）。`agent_hub.verification.Verification.lease_locks` 加锁后立即重新解析锁键，若并发 `link_task` 导致锁集合变化则释放全部锁重试（最多 8 次，仍不稳则报 `CONTROLLER_STALE` 失败关闭）。
- **类型强校验（MCP StrictInt）**：`src/agent_hub/mcp_server.py` 对所有受控工具的 `controller_epoch` 参数使用 `pydantic.StrictInt`，服务端 `agent_hub.verification.Verification._validate_lease` 同样用 `type(controller_epoch) is not int` 检查，拒绝布尔值 `True/False` 或字符串伪装整数。

## 异常路径与写入围栏

- **`submit_task` 重放与围栏**：`agent_hub.service.Service.submit` 先检查 `request_id` 是否已存在；若为同参数幂等重放，直接返回原任务（且 `controller_id`/`controller_epoch` 不参与幂等摘要），供新主控按原参数对账恢复；若为新 `request_id`，则在 `IMMEDIATE` 事务内通过 `before_insert` 原子执行 `check_work_item_controller_db`，旧 epoch 被拒（`CONTROLLER_STALE`）且不创建任务、不生成收据。
- **`link_task` 写入时拒绝冲突**：`agent_hub.work_items.WorkItems.link_task` 在事务内先执行 `before_apply`（同时校验任务侧与目标工作项侧租约），再由 `agent_hub.work_items.WorkItems._attach_db` 调用 `_check_lineage_work_item_conflict_db` 检查祖先与后代是否已归属其他工作项；若存在跨工作项冲突或环路，直接在写入时抛 `WORK_ITEM_CONFLICT` / `INVALID_ARGUMENT` 拒绝。
- **受控写操作全覆盖**：`Service.CONTROLLED_TOOLS`（`continue_task`、`cancel_task`、`verify_task`、`record_verification`、`switch_executor`、`record_external_verification`、`record_activity`、`link_task`、`reconcile_task`、`resume_task`）统一经 `agent_hub.service.Service._call_controlled` 持锁验租；`reconcile_task` 在锁外做网络探针，写回前再次加锁复核租约。
