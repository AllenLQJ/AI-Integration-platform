---
name: agent-hub-orchestrator
description: Dispatch and coordinate tasks across Codex, Claude Code, Muse and Antigravity through the Agent Hub (HubGateway v1) MCP tools. Use for submitting local or remote agent tasks, work items, isolated Git worktree edits, SHA-pinned reviews and check runs, switching executors, browser acceptance and human-in-the-loop resumes, recovering unknown remote states, and cleaning up merged Hub worktrees.
---
# Agent Hub Orchestrator

How to use the HubGateway v1 MCP tools exposed by `local-agent-hub`. Who writes, who reviews, rework limits and merge approval are decided in `plan-code-review-workflow`; this skill does not repeat them.

## Steps

### 1. Discover
Before the first dispatch of a session, call `list_agents` for availability, model and supported modes (`text_only`, `read_only`, `edit_worktree`, `delegate`, `continue`), plus remaining subscription `quota` when enabled. If the intended executor is unavailable, say so instead of silently substituting. Call `get_capabilities` or `list_nodes` only for distributed nodes or static limits; a non-empty `get_capabilities().runtime.stale` means the daemon needs `agent-hub restart` or the MCP server a reconnect.

### 2. Create a work item and claim it
- `submit_task` requires `work_item_id`. Call `create_work_item` with a unique `request_id`, a title and optional acceptance criteria. One requirement = one work item; coding, review, rework and acceptance all hang under it.
- Call `claim_controller` with `request_id`, `task_id=<work_item_id>` and your `controller_id`. The lease covers the whole work item. Pass `controller_id` and `controller_epoch` on every later dispatch and mutation.
- `link_task` attaches an earlier standalone task to the work item.

### 3. Submit with the least-privileged mode
- `read_only`: research, plan review, code review, diagnosis. It sees the HEAD of `cwd`.
- `edit_worktree`: any code change; `cwd` must be a Git repository. The daemon creates `hub/<task_id>` from the current HEAD, or from `base_ref` (branch or SHA) when given.
- `text_only`: only where advertised. `codex` and `antigravity` do not support it.
- `delegate`: browser work (`muse`) or external research. The Hub cannot enforce read-only here, so state the allowed actions in the prompt.
- `submit_task` returns the task ID as `id`.
- Use a stable, unique `request_id` per mutation. Reuse it only to retry the same request with identical content, which returns the original task; changed content is rejected with `REQUEST_CONFLICT`.

### 4. Wait and read results
- **Long tasks**: run `<hub-python> -m agent_hub wait <task_id>[,<task_id>...] --timeout <seconds>` in a background shell. Exit 0 = all terminal, 3 = one needs the user, 2 = timeout.
- **Quota refusals**: `QUOTA_EXHAUSTED` means no task was created. `details.alternatives` lists executors in other pools (check the model family before using one for review). To wait, run `<hub-python> -m agent_hub wait-quota <executor or pool>[,...] --timeout <seconds>` in a background shell: exit 0 = one can be dispatched to, 2 = timeout, 4 = quota unreadable. Then replay the same request. `QUOTA_SWITCHING`: replay the same request shortly. Use `force_quota=true` only when the user asks for it.
- **Short waits**: `wait_for_task` (0–10 s long poll) returns only state and counters; pass `include_events=true` only when you need event detail.
- `get_result` holds the reply (`answer`) and `artifacts`. `artifacts.diff_stat` replaces the full diff; use `include_diff=true` or `git diff <baseline>` in `artifacts.workspace` when you need the text.
- `workspace_modified` means the directory changed during a read-only run. Nothing was reverted; check those paths.
- `succeeded` means the executor finished, not that the work or the review passed. Read the answer.
- `get_work_item` omits event bodies and `get_events` pages stop at about 32 KB; carry `next_seq` forward. Do not pull either in full unless you need the detail.

### 5. Pin the SHA, check, review
- Executors commit on `hub/<task_id>` and report the SHA. Verify it against the branch tip, then read the diff.
- **Check run**: in a detached checkout of the SHA, on the host, confirm `git rev-parse HEAD` first. Read only the last lines and keep them with the SHA.
- **Review**: `submit_task` with `mode="read_only"`, `relation="review"`, `related_task_id=<target_task_id>` and `cwd` set to a detached checkout of the SHA. For initial reviews only, omit `related_task_id` when the commit has no Hub task, such as code the controller wrote. `related_task_id` does not mount the implementation worktree, so put the materials in the prompt.

### 6. Follow up
- **Re-review after a failed review**: use a new read-only `submit_task` with the same `work_item_id`, `relation="review"` and `related_task_id=<failed_review_task_id>`. Identify the fixed SHA and original findings in the prompt. Each pass resolves only the review it explicitly targets.
- **Rework, same executor**: `continue_task` by default; it keeps the session and commits on the branch of the task it continues.
- **Rework, new session** (other executor, wrong direction, session gone, conflict with the target branch): `submit_task` with `relation="rework"`, `related_task_id` and `base_ref=<candidate SHA>`.
- **Change executor**: `switch_executor` on a terminal task (`cancel_task` first and wait for `cancelled`). The child gets a handoff summary, so the prompt only needs the new instruction. Never pass one agent's `session_id` to another.
- **Configured acceptance checks**: `verify_task`; read the evidence before presenting the result.
- **Unknown state**: on `REMOTE_STATE_UNKNOWN`, retain the original task ID and do not resend. Use `reconcile_task` only with an adapter implementing `reconcile`. Built-in Muse and SSH Remote require manual status checks.
- **Dashboard 需处理 item settled without a follow-up task**: `record_activity` on that task with `{"kind": "system", "operation_id": "attention.resolved", "status": "completed", "title": "已处理", "text": "<one-line decision>"}`. A rework, re-review or retry closes it automatically.

### 7. User intervention
When a task reaches `waiting_for_user`, stop polling, show the user the prompt, and call `resume_task` with `intervention.intervention_id` after they confirm. Details: `references/acceptance.md`.

### 8. Merge and clean up
Read `ref_integrity.status` and `merge_blocked` from `get_result` before landing. If blocked, check whether every changed branch was a normal operation before proceeding. Commands and the cross-project `prune` sweep: `references/merge-and-cleanup.md`.

## Gotchas
- `get_task` is for snapshots; do not loop on it.
- After `cancel_task`, confirm `cancelled` before starting a replacement in the same directory.
- The controller moving `main` or rewriting other branches while a task runs raises a false `merge_blocked` on it. Commits by other Hub tasks, including `continue_task`, do not.
- Worktrees under `~/.agent-hub/worktrees` are full checkouts and take disk space; clean up as you go.
