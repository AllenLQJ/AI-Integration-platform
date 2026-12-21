---
name: agent-hub-orchestrator
description: Dispatch and coordinate tasks across Codex, Claude Code, Muse and Antigravity through the Agent Hub (HubGateway v1) MCP tools. Use for submitting local or remote agent tasks, work items, isolated Git worktree edits, SHA-pinned reviews and check runs, switching executors, browser acceptance and human-in-the-loop resumes, recovering unknown remote states, and cleaning up merged Hub worktrees.
---
# Agent Hub Orchestrator
Coordinate heterogeneous AI executors (Codex, Claude Code, Muse, and Antigravity) through the HubGateway v1 MCP tools exposed by `local-agent-hub`.

> **分工以 `plan-code-review-workflow` 的角色表为准**（§0 默认路由，完整表在其 `references/roles.md`）。本 skill 只讲怎么用 Hub 工具把各角色串起来，不重复写模型名。

## Steps

### 1. Discover Available Executors and Capabilities
Before the first task in a session, call `list_agents` to check which executors are `available: true`, which model each targets, and which modes (`text_only`, `read_only`, `edit_worktree`, `delegate`, `continue`) each supports. Map them onto the role table; if a role's executor is unavailable, tell the user instead of silently substituting. Call `get_capabilities` or `list_nodes` only when targeting distributed nodes or checking static limits; `get_capabilities().runtime.stale` non-empty means the daemon needs `agent-hub restart` or the MCP server a reconnect.

### 2. Initialize a Work Item
`submit_task` requires `work_item_id`, so create one before every public submission, including single tasks.
- Call `create_work_item` with a unique `request_id`, a clear title, and optional acceptance criteria. One requirement = one work item; plan review, coding, review, rework, check runs and acceptance all hang under it.
- Call `claim_controller` with `request_id`, `task_id=<work_item_id>` (or a member `task_id`), and your `controller_id` to acquire a work-item lease covering the whole work item. Once claimed, pass `controller_id` and `controller_epoch` on all subsequent dispatches (`submit_task`) and controlled mutations (`record_activity`, `continue_task`, `cancel_task`, `resume_task`, `switch_executor`, `link_task`, `reconcile_task`, etc.). Same-content `submit_task` replay with an existing `request_id` returns the original task for reconciliation regardless of epoch.
- Use `link_task` if an earlier standalone `task_id` needs to be attached to the `work_item_id` (enforces both the task's and target work item's lease when present).

### 3. Submit Tasks with the Least-Privileged Mode
Call `submit_task` with a unique `request_id`, the `work_item_id`, and the least-privileged `mode` the target advertises:
- `text_only`: only on executors that advertise it (for example `claude`). `codex` and `antigravity` do not; use `read_only` for their reviews.
- `read_only`: local-repo research, plan review, code review, diagnosis.
- `edit_worktree`: any code change, with a valid Git repository `cwd`. The daemon creates `hub/<task_id>` from the current HEAD, or from `base_ref` (branch or SHA, `edit_worktree` only) when given; batch mode passes `stage/<batch>` (`plan-code-review-workflow` `references/batch-mode.md`). Dispatch order: `plan-code-review-workflow` §3.
- `delegate`: browser backup (`muse`) or external research on `antigravity_hydrogen`. Limits: `plan-code-review-workflow` §6.
- Prompts reference `SPEC.md` and the single task in `docs/plan.md`, and state the allowed file scope.
- Call `record_activity` at each stage change, escalation and review verdict (`plan-code-review-workflow` §9).
- When a task in the dashboard's 需处理 list is settled without a follow-up task (finding accepted as a known limit, `merge_blocked` checked and merged), close it with `record_activity` on that task: `{"kind": "system", "operation_id": "attention.resolved", "status": "completed", "title": "已处理", "text": "<one-line decision>"}`. A rework, re-review or retry closes it automatically.

### 4. Wait for Completion and Read Results
- **Long tasks**: run `agent-hub wait <task_id>[,<task_id>...] --timeout <seconds>` in a background shell (`<hub-python> -m agent_hub wait ...`). It blocks without consuming controller context and exits 0 when all are terminal, 3 when one needs the user, 2 on timeout.
- **Short waits**: `wait_for_task` (0–10 s long poll) returns only `state`, `next_seq`, `needs_user`, `intervention`, `event_count` and `last_message`; pass `include_events=true` only when you need event detail.
- On `succeeded`, call `get_result` for the `answer` and `artifacts`. `artifacts.diff_stat` replaces the full diff; pass `include_diff=true` or run `git diff <baseline>` in `artifacts.workspace` only when you must read the text. Reply-length rules: `plan-code-review-workflow` 分工铁律 4.
- `workspace_modified` in a result means the directory changed during a read-only run that nothing enforced (Codex without a sandbox, writes past Antigravity's disposable copy). Nothing was reverted; check those paths before trusting the checkout.
- `get_work_item` omits tool and activity event bodies by default (`events_omitted` counts them); `get_events` pages stop at about 32 KB (`truncated_by_size`). Do not pull either in full unless you need the detail.

### 5. Pin the SHA, Run Checks, Review
Every review and check run targets one exact commit. Review materials and the empty-diff rule: `plan-code-review-workflow` §4.
- **Executors that commit themselves** (`antigravity`, `antigravity_hydrogen`, `codex` / `codex_sol`; sandboxes are off by default) commit on `hub/<task_id>` and report the SHA. Verify it against `get_result` and the branch tip. The controller does not apply the diff by hand (分工铁律 5).
- **Executors that truly cannot commit** (a re-enabled sandbox cannot write the git index; Antigravity under seatbelt cannot run any command at all): `antigravity_hydrogen`, not the controller, creates `review/<task_id>` from main, applies the diff and untracked files from `get_result`, and commits. Commit trailers: `plan-code-review-workflow` §9.
- **Check run**: the controller runs it in its own terminal, not through a model. In a detached checkout of the SHA (`git checkout --detach <SHA>`), `git rev-parse HEAD` must equal it or the run fails; then typecheck / lint / test / build through local entry points (`npm run …`, `python -m …`). Read only the last lines and archive them with the SHA. `antigravity_hydrogen` is a backup only when the controller is absent. Which suite: `plan-code-review-workflow` §8.
- **Review**: `submit_task` under the same `work_item_id` with `relation="review"`, `related_task_id=<target_task_id>` (omit it when the commit under review has no Hub task, e.g. code the controller wrote), the reviewer from the role table, and `read_only` (or `text_only` where supported). `related_task_id` does not mount the implementation worktree, so the prompt must carry the §4 materials. Reviewer reply rules: 分工铁律 4 and §11.
- P0/P1 → `submit_task(..., relation="rework", related_task_id=<review_or_target_task_id>)`; the receiving role follows 分工铁律 2.

### 6. Continue, Escalate, or Verify
- **Same-agent follow-up**: if the executor supports `continue` and returned a `session_id`, call `continue_task`.
- **Escalation** (`switch_executor`): for a **terminal** attempt (cancel a running one with `cancel_task` and wait for `cancelled` first), call `switch_executor` with `request_id`, `task_id`, `agent`, `mode`, `prompt`, and controller lease fields. The child starts a new native session with a handoff summary (goal, acceptance, outcome, failed checks, previous answer, changed files), so the prompt only needs the new instruction. It takes no `relation` argument. Never pass an old agent's `session_id` to another adapter. The escalation order and its last resort are 分工铁律 2; do not dispatch coding to the Hub `claude` adapter.
- **Verification**: for `edit_worktree` tasks, call `verify_task` to run configured acceptance checks; inspect the state and evidence before presenting the result.
- **Remote state recovery**: on `REMOTE_STATE_UNKNOWN`, call `reconcile_task` before any retry.

### 7–8. Real-World Acceptance and Human-in-the-Loop
After all tasks are merged, run acceptance per `plan-code-review-workflow` §5. When a browser executor pauses at `waiting_for_user` (`needs_user: true`), stop polling, show the user the prompt, and after they confirm call `resume_task` with `intervention.intervention_id`. Details: `references/acceptance.md`.

### 9. Merge and Clean Up
Before merging read `ref_integrity.status` and `merge_blocked` from `get_result`; merge only after the check run passed on that SHA; then remove the worktree and `hub/` / `review/` branches with `git branch -d`. Steps and the cross-project `prune` sweep (preview first, `--apply` only after the user agrees): `references/merge-and-cleanup.md`.

## Gotchas
- **Never tight-loop `get_task`**: use `agent-hub wait` or `wait_for_task` for blocking waits; `get_task` only for non-blocking snapshots across tasks.
- **Never retry `REMOTE_STATE_UNKNOWN` blindly**: call `reconcile_task` first.
- **Never pass an unsupported mode**: check `list_agents` first (`codex` and `antigravity` use `read_only`, not `text_only`).
- **Never review or check an unpinned commit**: materials and the one-SHA rule are `plan-code-review-workflow` §4.
- **Never let a model family approve its own code**: who reviews whom is 分工铁律 1.
- **Clean cancellation**: after `cancel_task`, confirm `cancelled` before starting a replacement attempt in the same directory.
- **Clean up as you go**: `plan-code-review-workflow` §11. Worktrees under `~/.agent-hub/worktrees` are full checkouts.

## Current API details
- Use a stable unique `request_id` for idempotent mutations; reuse it only when retrying the same request.
- `get_events` returns `next_seq`; carry it forward. `wait_for_task` also returns `has_more`, and waits for a terminal state, human intervention, or timeout even if events arrive.
- Declare `relation=review` or `relation=rework` and `related_task_id` on `submit_task` (or `link_task`) for those roles under the same `work_item_id`.
- Executor success is distinct from acceptance passing.
