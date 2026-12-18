---
name: agent-hub-orchestrator
description: Orchestrate multi-agent tasks across Codex, Claude Code, Muse, and Antigravity using the AI-Integration-platform (HubGateway v1) MCP tools. Use when the user asks to dispatch tasks to local or remote agents, manage work items, switch executors, handle isolated Git worktree edits, pin review SHAs and run checks, run real-world acceptance with a browser executor, clean up merged Hub worktrees, recover unknown remote task states, or resume browser tasks after human intervention.
---
# Agent Hub Orchestrator
Coordinate heterogeneous AI executors (Codex, Claude Code, Muse, and Antigravity) through the HubGateway v1 MCP tools exposed by `local-agent-hub`.

> **分工以 `plan-code-review-workflow` 的「角色表」为准**（`skills/plan-code-review-workflow/SKILL.md` 第 1 节）。本 skill 只讲怎么用 Hub 工具把各角色串起来，不重复写模型名；角色对应的执行器和模型以那张表和 Hub `config.json` 为准。

## When to Use
- Dispatching background coding, research, review, check-run, or browser tasks to local or remote executors via `submit_task`
- Coordinating multi-attempt or multi-agent workflows under a shared `work_item_id`
- Performing isolated code changes in a Git worktree (`edit_worktree` mode), pinning the reviewed SHA, and merging
- Running real-world acceptance with a browser-capable executor
- Cleaning up worktrees and branches after merge
- Handling human-in-the-loop pauses (`waiting_for_user`) for Muse browser login or CAPTCHA verification
- Switching executors mid-stream (`switch_executor`) when one agent stalls or needs another agent's specialty
- Recovering tasks stuck in `REMOTE_STATE_UNKNOWN` via `reconcile_task`

## Steps

### 1. Discover Available Executors and Capabilities
Before submitting the first task in a session, call `list_agents` to check which executors are `available: true`, which model each targets, and which modes (`text_only`, `read_only`, `edit_worktree`, `delegate`, `continue`) each supports. Map them onto the role table; if a role's executor is unavailable, tell the user instead of silently substituting.
- Also confirm which executor can drive a browser for real-world acceptance (step 7).
- Call `get_capabilities` or `list_nodes` only when targeting distributed nodes or checking HubGateway v1 static limits.

### 2. Initialize a Work Item
`submit_task` requires `work_item_id`, so create one before every public submission, including single tasks.
- Call `create_work_item` with a unique `request_id`, a clear title, and optional acceptance criteria to obtain a stable `work_item_id`. One requirement = one work item; plan review, coding, review, rework, check runs and acceptance all hang under it.
- After an attempt exists, call `claim_controller` with `request_id`, `task_id`, and your `controller_id` before controlled mutations or executor switches. Always pass the returned `controller_epoch` on subsequent controller operations.
- Use `link_task` if an earlier standalone `task_id` needs to be attached to the `work_item_id`.

### 3. Submit Tasks with the Least-Privileged Mode
Call `submit_task` with a unique `request_id`, the `work_item_id`, and the least-privileged `mode` the target advertises (the MCP tool has no `auto_start_worktree` argument):
- `text_only`: only on executors that advertise it (for example `claude`). `codex` and `antigravity` do not; use `read_only` for their reviews.
- `read_only`: local-repo research, plan review, code review, diagnosis.
- `edit_worktree`: any code change, with a valid Git repository `cwd`. The daemon creates `hub/<task_id>` from the current HEAD. Dispatch order: `plan-code-review-workflow` §3.
- `delegate`: browser backup (`muse`) or external research on `antigravity_hydrogen`. Limits: `plan-code-review-workflow` §6.
- Prompts reference `SPEC.md` and the single task in `docs/plan.md`, and state the allowed file scope.
- Call `record_activity` at each stage change, escalation and review verdict. What this replaces in `docs/plan.md`: `plan-code-review-workflow` §9.

### 4. Wait for Completion
- **Long tasks**: run `agent-hub wait <task_id>[,<task_id>...] --timeout <seconds>` in a background shell (`<python> -m agent_hub wait ...`). It blocks without consuming controller context and exits 0 when all are terminal, 3 when one needs the user, 2 on timeout.
- **Short waits**: call `wait_for_task` (0–10 s server-side long poll) until the task reaches a terminal state (`succeeded`, `failed`, `timed_out`, `cancelled`, `interrupted`, `delivery_unknown`) or pauses at `waiting_for_user`. By default it returns only `state`, `next_seq`, `needs_user`, `intervention`, `event_count`, and `last_message`; pass `include_events=true` only when you need event detail. Do not pull the full event stream into the controller context.
- On `succeeded`, call `get_result` for the `answer`, `artifacts`, and `source_urls`. `artifacts.diff_stat` lists changed files with added/removed line counts instead of the full diff; pass `include_diff=true` or run `git diff <baseline>` in `artifacts.workspace` only when you must read the text. Read that short result; do not expand it from the event log. Reply-length rules: `plan-code-review-workflow` 分工铁律 4.

### 5. Pin the SHA, Run Checks, Review
Every review and check run targets one exact commit. Review materials and the empty-diff rule: `plan-code-review-workflow` §4.
- **Executors that commit themselves** (`antigravity`, `antigravity_hydrogen`, `codex` / `codex_sol`; sandboxes are off by default): they commit on `hub/<task_id>` and report the SHA. Verify that SHA against `get_result` and the branch tip. Executor limits: `plan-code-review-workflow` §6. The controller does not apply that diff by hand (分工铁律 5).
- **Executors that truly cannot commit** (for example `codex` when a re-enabled sandbox cannot write the git index): `antigravity_hydrogen`, not the controller, creates `review/<task_id>` from main, applies the diff and untracked files from `get_result`, and commits. That is the commit proxy only, not the check run. Commit trailers: `plan-code-review-workflow` §9.
- **Check run**: by default the controller runs this in its own local terminal and does not dispatch it to a model. From a detached checkout (`git checkout --detach <SHA>`) or a read-only checkout, `git rev-parse HEAD` must equal that SHA or the run fails; then typecheck / lint / test / build through local entry points (`npm run …`, `npm exec -- …`, `python -m …`). Read only the last few lines, and archive them with the SHA. This saves quota, does not end early, and the executor cannot forge the result. `antigravity_hydrogen` is only a backup when the controller is absent; its result cannot replace the controller's local result. Which suite to run: `plan-code-review-workflow` §8. Dependency install and linking if a sandbox is re-enabled and cannot reach the network: `plan-code-review-workflow` §6.
- **Review**: `submit_task` under the same `work_item_id` with `relation="review"`, `related_task_id=<target_task_id>`, the reviewer from the role table, and `read_only` (or `text_only` where supported). `related_task_id` does not mount the implementation worktree, so the prompt must carry the §4 materials. `read_only` checkout limits: `plan-code-review-workflow` §6.
- Reviewer reply rules: `plan-code-review-workflow` 分工铁律 4 and §11.
- P0/P1 → `submit_task(..., relation="rework", related_task_id=<review_or_target_task_id>)`. Which role receives it: `plan-code-review-workflow` 分工铁律 2.

### 6. Continue, Escalate, or Verify
- **Same-agent follow-up**: if the executor supports `continue` and returned a `session_id`, call `continue_task`.
- **Escalation** (`switch_executor`): for a **terminal** attempt (cancel a running one with `cancel_task` and wait for `cancelled` first), call `switch_executor` with `request_id`, `task_id`, `agent`, `mode`, `prompt` (referencing `SPEC.md` and `docs/plan.md`), and controller lease fields. It spawns a `relation="switch"` child with a handoff summary; it takes no `relation` argument. Never pass an old agent's `session_id` to another adapter.
- **Last resort on the escalation chain** (the GPT tier still fails review): dispatch the next coding tier to `antigravity_claude` (borrowed quota; role table). If that tier still fails review, the controller only adjudicates (split the task, change the approach, or ask the user) and does not edit code. Do not dispatch coding to the Hub `claude` adapter, and do not spend the controller's Claude subscription on that tier (`plan-code-review-workflow` §1 and §6). What the controller does not take: 分工铁律 5.
- **Verification**: for `edit_worktree` tasks, call `verify_task` to run configured acceptance checks; inspect the state and evidence before presenting the result.
- **Remote state recovery**: on `REMOTE_STATE_UNKNOWN`, call `reconcile_task` before any retry.

### 7. Real-World Acceptance
After all tasks are merged, run the acceptance checklist in `plan-code-review-workflow` §5.
- Dispatch to the first-pass tester from the role table. If it cannot drive a browser, use `muse` with `delegate` (login, 2FA, or CAPTCHA pauses at `waiting_for_user`; resume in step 8). The controller only spot-checks.
- Output format: `plan-code-review-workflow` §5. Fetch screenshots with `get_artifact`.
- Fixes that qualify use the small-change fast path (`plan-code-review-workflow` §7); re-test only the affected items. The controller spot-checks before declaring delivery.

### 8. Handle Human-in-the-Loop Browser Interventions (`waiting_for_user`)
When a browser executor such as `muse` hits a login wall, 2FA prompt, or CAPTCHA, `wait_for_task` returns `state: "waiting_for_user"` with `needs_user: true` and an `intervention` containing `intervention_id`.
- Stop polling and show the prompt or screenshot (via `get_artifact`) to the user.
- Wait for the user to confirm they finished the action in the browser.
- Call `resume_task` with a unique `request_id`, the `task_id`, and `intervention.intervention_id`, then continue with `wait_for_task`.

### 9. Merge and Clean Up
Rules (clean up immediately after each merge, `merge_blocked`, check run passed, plan `[x]` and SHA, delete the worktree and branches, do not force-delete unmerged branches, nothing left before delivery): `plan-code-review-workflow` §8. Operations:
1. Before merging, call `get_result` and read `ref_integrity.status` and `merge_blocked`. Concurrent normal branch moves include the controller merging main, another task creating a branch, or the controller deleting other task branches during the run. The controller merging main or deleting other task branches false-positives `ref_integrity`; if every changed branch is the controller's own operation, proceed and note it in the record. The merge decision is `plan-code-review-workflow` §8.
2. Merge into main only after the check run has passed on that SHA (how to run it: step 5).
3. In `docs/plan.md`, set the task to `[x]` and record the merged SHA (what that file holds: `plan-code-review-workflow` §9).
4. Remove the task worktree and branches: `git worktree remove <path>`, `git branch -d hub/<task_id>` and `review/<task_id>`, then `git worktree prune`. Use `-d`, not a force delete (rule: `plan-code-review-workflow` §8).
5. Delete that task's review snapshots. Where they live: `plan-code-review-workflow` §6.

**Sweep with `prune`** once the whole work item is finished (and periodically afterwards). Run it with the Python environment the Hub is installed in (the one your MCP registration points to), for example `<hub-dir>/.venv/bin/python`; the system `python3` usually cannot import `agent_hub`.

```bash
<hub-python> -m agent_hub prune --older-than 1            # preview only, deletes nothing
<hub-python> -m agent_hub prune --older-than 1 --apply    # delete; add --vacuum to compact the database
```

- It covers **every project** in the Hub data directory and has no per-project filter. Show the user the preview (which `cwd`s lose worktrees, what is skipped and why) and run `--apply` only after they agree.
- It works on whole groups (linked by work item, parent, or review), so it cannot clean one task while its work item is still active; use the manual `git` steps above for that.
- A group is skipped if any task is unfinished, was active within `--older-than` days (minimum 1), has unsettled verification, or has a worktree with uncommitted changes.
- It removes `edit_worktree` worktrees and deletes `hub/<task_id>` with `git branch -d` (unmerged branches are kept and reported). It also deletes result files, logs, and non-state events, so save any `get_result` output you still need first.
- It does not touch `review/` branches or review snapshots, and its `total_bytes` does not include worktree sizes.

Before delivery, `git worktree list` and `git branch` should show no leftover `hub/` or `review/` entries for this work item.

## Gotchas
- **Never tight-loop `get_task`**: use `agent-hub wait` or `wait_for_task` for blocking waits; `get_task` only for non-blocking snapshots across tasks.
- **Never retry `REMOTE_STATE_UNKNOWN` blindly**: call `reconcile_task` first.
- **Never pass an unsupported mode**: check `list_agents` first (`codex` and `antigravity` use `read_only`, not `text_only`).
- **Never review or check an unpinned commit**: materials and the one-SHA rule are `plan-code-review-workflow` §4.
- **Never let a model family approve its own code**: who reviews whom is the role table in `plan-code-review-workflow` §1.
- **Clean cancellation**: after `cancel_task`, confirm `cancelled` before starting a replacement attempt in the same directory.
- **Clean up as you go**: `plan-code-review-workflow` §11. Worktrees under `~/.agent-hub/worktrees` are full checkouts.

## Current API details
- Use a stable unique `request_id` for idempotent mutations; reuse it only when retrying the same request.
- `get_events` returns `next_seq`; carry it forward. `wait_for_task` also returns `has_more`. `wait_for_task` waits for a terminal state, human intervention, or timeout even if events arrive.
- Declare `relation=review` or `relation=rework` and `related_task_id` on `submit_task` (or `link_task`) for those roles under the same `work_item_id`.
- Executor success is distinct from acceptance passing.
