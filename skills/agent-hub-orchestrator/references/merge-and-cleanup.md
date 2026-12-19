# Merge and clean up (`agent-hub-orchestrator` step 9)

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
