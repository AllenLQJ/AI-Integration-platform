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

All Hub git invocations outside the executor sandbox (`workspaces.py`, `prune.py`,
`adapters/antigravity.py`, and `adapters/grok_build.py`) route through a shared hardened
helper (`run_safe_git` / `popen_safe_git`):

- **Safe config, filter neutralization, and isolated environment**: Every call injects
  `-c core.fsmonitor=false`, `-c core.hooksPath=<os.devnull>`,
  `-c core.attributesFile=<os.devnull>`, `-c core.pager=cat`, `-c diff.external=`,
  `-c core.sshCommand=false`, `-c core.askPass=`, `-c credential.helper=`, and adds
  `--no-ext-diff --no-textconv` on `diff` commands. For non-`config` commands, Hub first
  reads `git config --name-only --null --get-regexp '^filter\.'` safely and appends
  `-c filter.<name>.clean= -c filter.<name>.smudge= -c filter.<name>.process= -c filter.<name>.required=false`
  for every configured filter driver (verified on git 2.50.1 to prevent clean/smudge/process
  execution). Inherited `GIT_*` environment variables are stripped, and
  `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=<os.devnull>`, and `GIT_TERMINAL_PROMPT=0`
  are forced.
- **Worktree pointer verification**: `prepare()` records the expected `workspace_gitdir`
  (`<main common dir>/worktrees/<name>`) and `workspace_commondir`. Pointer files (`.git`,
  `<gitdir>/commondir`, `<gitdir>/gitdir`) are parsed with strict git-consistent byte
  semantics: only a single trailing LF/CRLF is stripped, `.git` must start with `gitdir: `,
  and any NUL byte, non-UTF-8, extra line, or leading/trailing whitespace ambiguity is
  rejected with `WORKSPACE_GIT_TAMPERED`. Hub also refuses any `config.worktree` (or
  `config`) file inside the worktree gitdir. Any mismatch aborts before invoking git,
  emits a `system` event, and quarantines the workspace (`workspace_quarantined=True`).
- **Finalize ordering and prune protection**: When executor stop state is uncertain
  (`local_process_stopped=False`, unconfirmed remote cancel, `interrupted`, or
  `delivery_unknown`), Hub quarantines the workspace without reading the workspace or
  running git, skipping artifact collection and ref comparison. `prune.plan()` skips
  quarantined task groups; `prune.apply()` re-verifies each worktree against its expected
  `workspace_gitdir` before deletion and persists `workspace_quarantined=True` on mismatch.
- **Branch ref integrity**: `prepare()` snapshots `refs/heads/*` (including packed refs)
  via hardened `git for-each-ref`, and finalization compares against an end snapshot once
  the writer is confirmed stopped. Legacy tasks missing `workspace_branch`/`workspace_gitdir`
  recover them from the `parent_id` lineage or the `hub/<creator_task_id>` naming rule;
  if unrecoverable, ref integrity is marked `not_checked` without false positives. Changes
  outside the task's own branch are reported in `result['ref_integrity']` and a `system`
  event on a report-only basis (no blame, no auto-rollback; concurrent task branches or
  controller merges also appear in the diff).
