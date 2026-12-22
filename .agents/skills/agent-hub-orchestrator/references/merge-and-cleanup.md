# Merge and clean up

Merging into the main branch, pushing and deleting unmerged work need the user's approval (`plan-code-review-workflow`, 硬规则 1).

1. Call `get_result` and read `ref_integrity.status` and `merge_blocked`. The controller merging main, another task creating a branch, or deleting other task branches during the run can all raise a false positive. If every changed branch is a normal operation, proceed and record it with `attention.resolved`.
2. Merge only the SHA that passed its checks and any required review.
3. If the project keeps `docs/plan.md`, set the task to `[x]` and record the merged SHA.
4. Remove the worktree and branches: `git worktree remove <path>`, `git branch -d hub/<task_id>`, then `git worktree prune`. Use `-d`. When the change landed by cherry-pick, `-d` refuses: confirm the patch-id matches the landed commits, then ask the user before a force delete unless they already approved this cleanup.
5. Delete that task's review checkouts.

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

Before delivery (after any approved merge), `git worktree list` and `git branch` should show no leftover `hub/` or `review/` entries for this work item.
