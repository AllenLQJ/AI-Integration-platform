# 批次推进单条目循环

批次模式由总控在线逐项推进，以 `stage/<batch>` 为暂存分支（当前头记为 `B`），每条开发任务在独立 worktree 产出候选提交 `C`，经 `scripts/batch.py`（`candidate` 与 `land`）和跨家族审核闭环后以 CAS 方式推进 `stage/<batch>`。规范见 `.agents/skills/plan-code-review-workflow/references/batch-mode.md`。

```mermaid
flowchart TD
    Start(["开批前: claim_controller 拿工作项租约 + 建 stage/batch (B)"]) --> Dispatch["1. 写意图 checkpoint 并 submit_task (base_ref=B)"]
    Dispatch --> Wait["2. wait_for_task / agent_hub wait 等待终态"]
    Wait --> Cand["3. scripts.batch.cmd_candidate 候选核对"]
    Cand -->|不通过 / 碰受保护路径| Stop(["停批交用户或核对"])
    Cand -->|通过: 生成只读 detached 检出 dir| Check["4. 在 dir 上跑相关测试与 lint"]
    Check -->|测试把检出写脏| Stop
    Check -->|测试失败| Rework
    Check -->|通过| Review["5. 跨家族审核 (cwd=dir, 核对 HEAD==C 且干净; 核心条目须在已接 stage 头的最终 SHA 上终审)"]
    Review -->|需修改| ReworkCheck{"返工次数未达上限?"}
    ReworkCheck -->|是: 普通<=1 / 核心<=2| Rework["6. 汇总意见 submit_task (relation=rework, base_ref=C)"]
    Rework --> Wait
    ReworkCheck -->|否| Escalate(["普通条目停下交用户 / 核心条目按预授权撤下"])
    Review -->|通过: 核心条目终审后不变基且不先合入其他条目| Land["7. scripts.batch.cmd_land: 非核心必要时 cherry-pick 得 C'"]
    Land --> LandCheck{"patch-id 一致 & 测试通过 & 干净?"}
    LandCheck -->|冲突 / 失败| Stop
    LandCheck -->|通过| CAS["git update-ref --no-deref stage/batch C' B"]
    CAS -->|旧值非 B: 版本漂移| Stop
    CAS -->|成功| Next(["写结果 checkpoint, 进入下一条目"])
```

## 关键步骤与工具对应

1. **派发与等待**：开批前仅调用一次 `claim_controller` 取得整批工作项租约。批次工作项必须以 `acceptance={"policy":"no_extra"}` 创建（若仅在 `submit_task` 中省略 `acceptance`，仍会继承工作项验收配置并可能触发自动返工）；派发前先通过 `record_activity` 写入 `batch-checkpoint:<item>:<stage>`，再调用 `submit_task(mode="edit_worktree", base_ref="stage/<batch>")`（不传额外 `acceptance`）。
2. **候选核对与固定检出（`scripts.batch.cmd_candidate`）**：
   - 强制校验：`B` 是 `C` 的祖先；`B != C` 且非空差异；`B..C` 无 merge 提交；改动路径全在 `--allow` 白名单内；仓库无 `refs/replace/*` 与 `info/grafts`；Hub 工作区干净。
   - 目标检出目录 `--checkout` 必须不存在且未注册为 git worktree，脚本独占创建并 `git worktree add --detach` 后校验 `HEAD == C`。
3. **测试与跨家族审核**：在固定检出 `dir` 上执行测试，要求测试前工作区干净、测试后无未跟踪/脏文件；**测试把检出写脏时立即停批**，不进入返工。审核任务以 `dir` 为 `cwd`，审核前后总控均复核 `HEAD == C` 与工作区干净，防止审核侧篡改或看错提交。**核心条目必须在最终（已接到 `stage/<batch>` 头的）SHA 上完成终审，终审后不再变基，且终审通过到合入之间不合入其他条目。**
4. **串行合入与 CAS（`scripts.batch.cmd_land`）**：
   - 若 `stage/<batch>` 已推进（`B` 不再是 `C` 的祖先），非核心条目由 `cmd_land` 在临时 worktree 中执行 `git cherry-pick <orig_base>..C` 得到 `C'`，校验 `git patch-id --stable` 与原差异一致，重新核对白名单、测试与工作区干净（核心条目须在接到新 `stage` 头的 SHA 上跑全量与终审，不得仅凭 cherry-pick 直接沿用旧终审结论）。
   - 传入 `--apply` 时先确认 `stage/<batch>` 非符号引用，再执行 `git update-ref --no-deref refs/heads/stage/<batch> C' B`；若期间被外部修改导致旧值不再等于 `B`，CAS 失败并报告「版本漂移」，绝不强推覆盖。

## 异常与恢复约束

- **新会话接管恢复**：必须用 `get_events` 翻页读取 `batch-checkpoint:` 事件（不用仅带最新 20 条的 `get_work_item(include_events=true)`），对只有意图没有结果的条目按原样参数重放原 `request_id` 对账，禁止修改参数或更换 `request_id`。
- **停批红线**：发现测试缺失、工作区被测试污染、跨家族审核额度耗尽、越界改动或版本漂移时立即停批。
