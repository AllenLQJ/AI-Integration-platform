# 批次推进单条目循环

批次由总控在线逐项推进，`stage/<batch>` 是暂存分支（当前头记为 `B`）。每条开发任务在独立 worktree 产出候选 `C`，由 `agent-hub deliver`（`src/agent_hub/deliver.py`）核对、验收、送审并合入。操作步骤见 `.agents/skills/plan-code-review-workflow/references/batch-mode.md`，清单格式与沙箱规则见 `docs/deliver.md`。

```mermaid
flowchart TD
    Start(["开批前: claim_controller + 建 stage/batch + deliver init 冻结清单"]) --> Dispatch["1. 写意图 checkpoint 并 submit_task (base_ref=stage)"]
    Dispatch --> Wait["2. deliver run --task --land: 等任务结束"]
    Wait --> Cand["3. 核对候选: 状态 / 工作区干净 / 祖先 / 路径范围"]
    Cand -->|不通过| Stop(["退出码 3: 交主控"])
    Cand --> Base{"B 是 C 的祖先?"}
    Base -->|是| Accept
    Base -->|否| Rebase["merge-tree 接到 B, 得到新提交 T"]
    Rebase -->|冲突| Stop
    Rebase --> Accept["4. 在 T 的干净检出里沙箱验收"]
    Accept -->|失败或沙箱不可用| Rework(["退出码 1: 返工后换新任务重跑"])
    Accept -->|通过, 非核心| Land
    Accept -->|通过, 核心| Review["5. 跨家族只读审核 T"]
    Review -->|没额度| Quota["放开 stage, 等额度恢复"]
    Quota --> Base
    Review -->|FAIL| Rework
    Review -->|结论无效| Stop
    Review -->|PASS| Land["6. 核对 T 的记录后 update-ref --no-deref stage T B"]
    Land --> Next(["一页结论, 退出码 0"])
```

## 设计选择

- **记录按提交号存**（`agent_hub.deliver.Delivery.proven`）：接到新 stage 头后提交号变了，必须重新验收和送审；清单条目变了，旧记录失效。
- **合入不运行仓库代码**（`agent_hub.deliver.Delivery.land`）：只重读磁盘上的记录，再用带旧值的 `update-ref` 快进。
- **接合提交可重现**（`agent_hub.deliver.rebase_onto`）：作者、时间、说明都取自候选，中断后重跑得到同一个 SHA，因此能找到自己的记录。
- **先存请求再派审核**（`agent_hub.deliver.Delivery.dispatch_review`）：重放使用同一请求键和同样参数，由 Hub 返回原任务。
- **串行**：读 stage 头到合入之间持有文件锁，所以通过终审的提交不会再变基；等额度时放开。

## 异常与恢复约束

- **重跑同一条命令**即可从断点继续；中断发生在合入之后时只补报结果。
- **新会话接管**：用 `get_events` 翻页读取 `batch-checkpoint:` 事件，对只有意图没有结果的派发按原样参数重放原 `request_id`，不改参数、不换键。
- **停批红线**：缺测试、越界改动、stage 被外部改动时停下，由主控核对。
