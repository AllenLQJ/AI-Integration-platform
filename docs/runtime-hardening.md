# Runtime configuration and executor loading

These settings are read from the Hub process environment. Restart the Hub when
you intentionally apply new runtime settings; installing the code alone does
not change an already running daemon.

| Variable | Default | Meaning |
| --- | --- | --- |
| `AGENT_HUB_SQLITE_BUSY_TIMEOUT_MS` | `5000` | SQLite busy timeout in milliseconds, clamped to zero or greater. |
| `AGENT_HUB_SESSION_LIMIT` | `1024` | Workbench session limit, at least one. |
| `AGENT_HUB_WORKBENCH_PAGE` | `200` | Workbench event page size, clamped to 1–200 (the event API limit). |
| `AGENT_HUB_MAX_HTTP_THREADS` | `64` | Maximum active HTTP workers, at least eight. At capacity, new connections are closed; clients may retry. |
| `AGENT_HUB_ALLOWED_PLUGINS` | unset | Optional comma-separated exact executor entry-point names. `*` permits any explicitly configured plugin. |

Numeric settings must be integers. An unset or whitespace-only plugin allowlist
preserves existing behavior: only plugins explicitly selected in `config.json`
are loaded. Installing a distribution does not enable it. For example,
`AGENT_HUB_ALLOWED_PLUGINS=echo,company-executor` allows those two entry-point
names, independent of the configured agent instance names. The Python
`load_plugin(..., allowed_plugins=...)` argument overrides the environment; an
empty collection denies all plugins. A nonempty comma-only environment value
also denies all plugins.

Plugin state paths are resolved before loading, including existing symlinks and
Windows junctions, and must stay under the Hub root. Plugins still execute with
the Hub user's privileges; this validation is not an operating-system sandbox.

`Store.connection(write=True)` serializes internal writers on one Store instance.
Read transactions retain WAL concurrency. SQLite's busy timeout still handles
other processes or other Store instances; it does not promise writes can never
time out. Long polls wake after committed changes and check at most once per
second while idle to observe writes from another process.

Windows executors keep suspended creation and assignment to a kill-on-close Job
Object before being resumed. `bind_process_to_job(pid)` is a best-effort helper
for existing children; callers must retain the returned handle and close it when
the tree should stop. It returns `None` when binding is unavailable. POSIX
executors start a new session and avoid signaling the daemon's own process group.

Install developer dependencies with `python -m pip install -e ".[dev]"` and run
`python -m pytest tests`. Canonical skills live under `skills/` (including
`skills/agent-hub-orchestrator/SKILL.md` and `skills/plan-code-review-workflow/`),
are mirrored under `.agents/skills` and `.claude/skills`, and are packaged under
`agent_hub/skills/` inside the wheel.
Edit only the canonical source files under `skills/` and run
`python scripts/sync_skills.py`; CI runs `python scripts/sync_skills.py --check`
and verifies every canonical skill file in the wheel.

## Verification on Windows (2026-10-30)

- Full pytest: **583 passed, 6 skipped**, no failures. Skips cover POSIX process/SSH tests and browser tests requiring Unix file descriptors.
- All 42 source Python modules compile; `pip check` reports no broken requirements.
- Wheel build succeeds and includes the skill with matching content and dependency metadata.
- Independent read-only code review found no actionable new issues.
- Implementation and hardening changes landed in [PR #21](https://github.com/AllenLQJ/AI-Integration-platform/pull/21) (`codex/hub-runtime-hardening`).

## Workspace Git Hardening

All Hub git invocations outside the executor sandbox (`workspaces.py` and `prune.py`)
route through a shared hardened helper (`run_safe_git` / `popen_safe_git`):

- **Safe config and isolated environment**: Every call injects `-c core.fsmonitor=false`,
  `-c core.hooksPath=<os.devnull>`, `-c core.pager=cat`, `-c diff.external=`,
  `-c core.sshCommand=false`, `-c core.askPass=`, `-c credential.helper=`, and adds
  `--no-ext-diff --no-textconv` on `diff` commands. Inherited `GIT_*` environment
  variables are stripped, and `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=<os.devnull>`,
  and `GIT_TERMINAL_PROMPT=0` are forced.
- **Worktree pointer verification**: `prepare()` records the expected `workspace_gitdir`
  (`<main common dir>/worktrees/<name>`) and `workspace_commondir`. Before running git
  against a task worktree (`artifacts()`, resumed `prepare()`, `prune`), Hub validates
  that `<workspace>/.git`, `<gitdir>/commondir`, and `<gitdir>/gitdir` are regular files
  matching the recorded gitdir and main common dir. Because git ignores
  `-c extensions.worktreeConfig=false` once enabled in the shared repo config, Hub
  refuses any `config.worktree` (or `config`) file inside the worktree gitdir. Any
  mismatch aborts before invoking git with `WORKSPACE_GIT_TAMPERED`, emits a `system`
  event, and quarantines the workspace (`workspace_quarantined=True`).
- **Branch ref integrity**: `prepare()` snapshots `refs/heads/*` (including packed refs)
  via hardened `git for-each-ref`, and task finalization compares against an end snapshot.
  Changes outside the task's own `hub/<task_id>` (or inherited worktree branch) are
  reported in `result['ref_integrity'] = {'changed': [...]}` and a `system` event without
  auto-rollback.
