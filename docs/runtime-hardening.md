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
  if unrecoverable, ref integrity is marked `not_checked` without false positives and
  without quarantining. An empty diff is `ref_integrity.status=unchanged`. Changes
  outside the task's own branch set `ref_integrity.status=changed` and `merge_blocked=true`,
  emit a `system` event `ref_integrity_changed`, and quarantine the workspace
  (`workspace_quarantined=True`). The task `state` stays the execution outcome
  (`succeeded` or `failed`). Hub does not roll back: the diff may be this task or a
  concurrent normal operation such as the controller merging `main` or another task
  creating a branch, and a human must confirm before merge.

## macOS Seatbelt OS Sandbox (`seatbelt.py` & Antigravity)

Because `agy --sandbox` does not block writes outside the workspace or to `.git/config` and
`.git/hooks`, Hub wraps `Antigravity` (`read_only` and `edit_worktree` modes) in macOS
`/usr/bin/sandbox-exec` using a reusable SBPL profile generator (`src/agent_hub/seatbelt.py`).

- **Configuration, fallback, and fail-closed**: `os_sandbox` defaults to `"seatbelt"` on macOS
  and may be set to `"off"`. On non-macOS hosts or when `/usr/bin/sandbox-exec` is absent, Hub
  falls back to `"off"` and reports `enforced: False`, `os_sandbox: False` in
  `permission_policy()`, explicitly noting that write restrictions are not enforced and the
  process can still write to the original repository via absolute paths. Once Seatbelt is
  active, any failure in private `TMPDIR` preparation, SBPL profile generation, or
  `sandbox-exec` launch fails the task closed with `SANDBOX_UNAVAILABLE` (never falling back to
  unsandboxed execution). `delegate` mode is never wrapped.
- **Policy structure**: `(version 1) (allow default) (deny file-write* (subpath "/"))` — reads
  and network remain allowed (required for `agy` model calls), while all filesystem writes are
  denied by default except the minimal allowlist below. All allow and deny paths include both
  canonical and normalized forms together with macOS `/private` prefix aliases (`/tmp`, `/var`,
  `/etc`).
- **Final writable allowlist & reasons** (empirically verified with `agy` 1.5.27 on macOS):
  - **Workspace `W`** (`edit_worktree` only; **denied** in `read_only` mode): allows editing
    project files inside the assigned worktree.
  - **Per-task `TMPDIR`**: exclusively created via `tempfile.mkdtemp` under a verified private
    parent directory (`<DARWIN_USER_TEMP_DIR>/agent-hub-antigravity`, `0o700`, owned by the
    current user, non-symlink) and exported via `TMPDIR`. Before cleanup, Hub verifies via
    `lstat` that the path is still a non-symlink directory with the same `(st_dev, st_ino)` as
    created; otherwise deletion is skipped.
  - **Devices** (`/dev/null`, `/dev/ptmx`, `/dev/tty*`, `/dev/fd`): required for standard shell
    redirection, PTY allocation by `agy`'s shell tool, and file-descriptor pipes.
  - **`~/.gemini/antigravity-cli` runtime writes** (both `read_only` and `edit_worktree`).
    The directory itself is **not** a subpath allow (default deny still covers everything else;
    SBPL last-match wins, so these allows do not open sibling paths). Allow strings are the
    normalized lexical paths that passed the startup check below — not `realpath` targets —
    so a symlink is never added to the whitelist.
    - `brain/`, `presence/`, `log/` as `(subpath)`: `brain/<session-uuid>/` holds long-command
      and background-task output; `presence/<session-uuid>.lock`; `log/cli-*.log`.
      Measured: if `brain/` is not writable, agy prints
      `root agent idle; waiting for 1 background task(s) to finish` and ends the turn before
      those results exist.
    - Summary files by exact literal and regex only: `jetbox_summaries_proto.pb`, its SQLite
      sidecars `-journal` / `-wal` / `-shm`, and temp files `jetbox_summaries_proto.pb.*.tmp`.
      Measured: failing to write the summary store is a non-fatal warning, not a requirement
      for the process to keep running. The file stays on the allowlist because agy still
      writes it; it is not described as required.
    - **Still denied**: `settings.json`, `bin/` (including `bin/agentapi`), and every other path
      in that directory (conversations, cache, crashes, and the rest).
      `~/Library/Application Support/antigravity/.credential-user-scope-*` stays denied
      (log warning only).
  - **Startup fail-closed check** (before the profile is built; agy is not started). For each
    allowed directory `~/.gemini/antigravity-cli/{brain,presence,log}` and, when present, each
    allowed summary file, Hub `lstat`s the path:
    - a directory must not be a symlink and must be owned by the current user;
    - a summary file that exists must not be a symlink and must have `st_nlink == 1`;
    - regular files that already exist under those three directories must also have
      `st_nlink == 1` (symlinks inside the directory are not followed);
    - `realpath` of each allowed path must still lie under `~/.gemini/antigravity-cli`
      (the macOS `/private` alias of that root counts as the same tree; an ancestor symlink
      that resolves outside it does not).
    Any miss raises `HubError('SANDBOX_UNAVAILABLE', …)` and does not launch agy.
    Basis (controller, real `sandbox-exec`, profile allows only the `brain/` subpath): a direct
    write to a protected file is denied; `ln` of a new hard link inside `brain/` to that file
    fails; a symlink created inside `brain/` succeeds but a write through it is denied; **a
    hard link that already exists before the sandbox starts can be written through**. The
    `nlink` / symlink / `realpath` checks exist to reject that pre-seeded bypass. A hard link
    planted after the check and before `sandbox-exec` is still a TOCTOU window.
  - **Task git metadata & objects** (`edit_worktree` only):
    - `<common>/worktrees/<name>` (worktree gitdir): index, `HEAD`, `COMMIT_EDITMSG`, `logs/HEAD`.
    - `<common>/objects`: writing loose objects during `git add` / `git commit`.
    - `<common>/refs/heads/<branch>` (+ `.lock`) and `<common>/logs/refs/heads/<branch>`
      (+ `.lock`), plus parent directory literals (e.g. `refs/heads/hub`) for `mkdir` when refs
      are packed: allows `git commit` to advance only the task's own branch (`hub/<task_id>`).
- **Explicit denials (SBPL last-rule-wins ordering)**:
  - Placed **after** broad allows: `<common>/config` (+ `.lock`), `<common>/hooks`,
    `<common>/info`, `<common>/packed-refs` (+ `.lock`, intentionally excluded because it holds
    other branches such as `main`; `git commit` still exits 0), `<common>/refs/heads`,
    `<common>/logs/refs/heads`, `<workspace>/.git`, and worktree-local `config`,
    `config.worktree`, `commondir`, and `gitdir`. The task's own branch ref/reflog literals are
    re-allowed **after** the `refs/heads` deny.
  - Sensitive read denials: `(deny file-read* ...)` on `~/.ssh`, `~/.aws`, and `~/.gnupg`,
    denying both the original path and any symlink `realpath` target (plus `/private` aliases).
- **Known limitations (已知限制)**:
  - 共享 `<common>/objects` 可写，可能被删除或替换已有对象，计划由独立克隆/任务私有对象库解决。
  - agy 没有可配置状态目录（`agy --help` 与二进制中均无）。`brain/`、`presence/`、`log/` 与摘要库
    `jetbox_summaries_proto.pb` 为所有 agy 会话共享，任务可改写其他会话的命令输出、锁、日志与摘要。
    不试图用伪造 `HOME` 等方式绕开。缓解：不信任执行器自述的检查结果，代跑检查以 Hub/总控直接运行命令的结果为准。

## Pluggable Workspace Isolation

Workspace lifecycle operations (`prepare`, `artifacts`, `verify`, `check_ref_integrity`,
`cleanup`) are routed through a backend registry (`ISOLATION_BACKENDS` in `workspaces.py`)
based on the per-task `workspace_isolation` field solidified at `prepare()` time:

- **Configuration (`agents.<name>.isolation`)**: accepts `worktree` or `container`.
  When omitted, Hub uses the adapter's declared `default_isolation` (currently `worktree` for
  all adapters). Each adapter also declares `supported_isolation`; startup fails closed with
  `INVALID_CONFIG` if the resolved isolation is not supported by the adapter, is unknown, or
  is not yet implemented (`container` is a reserved enum value). The `clone` isolation backend
  was removed on 2026-12-18 (it was never enabled); `isolation: clone` now fails with an
  explicit "removed" `INVALID_CONFIG`.
- **Per-task solidification and legacy compatibility**: `prepare()` persists
  `workspace_isolation` in task data. Legacy tasks without `workspace_isolation` default to
  `worktree`. Continuation, executor switching, and cleanup consult the task record rather
  than the current agent configuration.
- **Backends**: `WorktreeBackend` is the only registered backend.

## Codex OS Sandbox (`codex.py`)

`Codex` defaults to `sandbox_mode: "workspace-write"`, `readonly_sandbox: "enabled"`,
`network_access: false`, and `web_search: "default"` (verified against `codex-cli 0.179.0`):

- **Per-task exclusive `TMPDIR` (both sandboxed modes)**:
  - Neither `edit_worktree` nor `read_only` grants write access to system `/tmp`,
    `:slash_tmp`, `:tmpdir`, or shared `$TMPDIR`.
  - On each task run, Hub creates a dedicated `0700` temporary directory
    (`hub-task-<id>-*`), points `TMPDIR`, `TMP`, and `TEMP` in the child process
    environment to its `realpath` (applied after credential environment stripping so
    `TMPDIR`/`TMP`/`TEMP` are preserved), grants write access only to that directory, and
    removes it when the task exits (cleanup failures log a warning without failing the
    task). When `isolation.kind="container"` is enabled on `Codex`, Hub skips host
    `task_tmpdir` creation and instead uses the container's `--tmpfs /tmp` (`TMPDIR=/tmp`)
    without mounting any host `TMPDIR`.
- **`edit_worktree` + `workspace-write` (`hub_ws` permission profile)**:
  - Before invoking `codex exec` / `codex exec resume`, Hub resolves the worktree's
    `git common dir` (`git rev-parse --git-common-dir`, `realpath`) and `git dir`
    (`git rev-parse --git-dir`, `realpath`) through hardened `run_safe_git`, and passes
    Codex 0.179's named permission profile `-c default_permissions="hub_ws"` with:
    - `:root=read`
    - workspace `realpath` = `write`, per-task exclusive `TMPDIR` = `write`
    - `git common dir` = `write`, with explicit `read` carve-outs on `<common>/hooks`,
      `<common>/config`, `<common>/info` (including `attributes`/`exclude`), and
      `<common>/worktrees`
    - worktree `git dir` (`<common>/worktrees/<this>`) = `write` (when distinct from
      `common dir`) so `git add` / `git commit` can lock `index.lock` while sibling
      worktrees stay read-only.
  - Network access is disabled by default (`-c permissions.hub_ws.network.enabled=false`)
    and can be opted in with `network_access: true`.
  - **Built-in `web_search` and `network_isolated`**: Codex's built-in `web_search` and
    browser/plugin tools are not constrained by the command sandbox. Each Codex instance
    supports an optional `web_search` setting: `"default"` (default; command line unchanged,
    `permission_policy.network_isolated = False`) or `"disabled"` (invalid values fail with
    `INVALID_CONFIG`). When `web_search: "disabled"`, Hub appends `-c web_search="disabled"`
    and `-c features.<x>=false` for `browser_use`, `browser_use_external`, `in_app_browser`,
    `computer_use`, `image_generation`, `plugins`, and `remote_plugin`. `network_isolated`
    is reported as `True` **only** when `web_search == "disabled"`, the mode's OS sandbox is
    enforced, and command network is disabled (`read_only` with `readonly_sandbox="enabled"`,
    or `edit_worktree` with `sandbox_mode="workspace-write"` and `network_access=False`).
  - **Local sockets are blocked too**: with network disabled, tests that bind `127.0.0.1`
    fail with `PermissionError`. Measured on this repository on macOS (2026-12-21): 92
    errors/failures in the suite with network off, 14 with it on (process inspection,
    Chrome and nested sandbox tests). Run the full suite outside the sandbox.
  - **Fail-closed**: if `workspace` is missing, `git common dir` / `git dir` cannot be
    resolved, or an explicit `tmp_dir` is invalid, Hub raises
    `HubError('SANDBOX_UNAVAILABLE', ...)` and never falls back to `danger-full-access`.
  - **Outside workspace (如实边界)**: paths outside the workspace are read-only **except**
    the per-task exclusive `TMPDIR`, the worktree `git dir`, and `git common dir`
    (excluding `<common>/hooks`, `<common>/config`, `<common>/info`, and
    `<common>/worktrees/<other>`). Main-repo working files, system `/tmp`, shared
    `$TMPDIR`, `$HOME`, and other projects remain non-writable.
  - **Known limitations & residual risks**:
    1. **Read scope (`:root=read`)**: user-readable files on the host — including
       `~/.ssh`, `~/.codex`, and other local credentials — remain readable by the task.
    2. **Shared git objects & refs**: `<common>/objects` and `<common>/refs` remain
       writable for `git commit`. Hub mitigates this via host-side `run_safe_git`
       (neutralizing `core.hooksPath`, `core.fsmonitor`, `diff.external`, and filter
       drivers), `ref_integrity` (comparing `refs/heads/*` before and after the task;
       unattributable out-of-branch ref changes set `merge_blocked=true` and quarantine
       the workspace, while attributable changes on the task's own branch are allowed),
       and controller SHA-pinned review / merge gates.
- **`read_only` + `readonly_sandbox: "enabled"` (`hub_readonly` permission profile)**:
  - Passes `-c sandbox_mode="read-only"` together with `-c default_permissions="hub_readonly"`
    (`permissions.hub_readonly.filesystem` grants `:root=read`, per-task exclusive
    `TMPDIR=write`, and explicit `read` on the workspace `realpath` and its git dirs;
    `permissions.hub_readonly.network.enabled=false`).
  - **Fail-closed for known git workspaces**: if `.git` (file, directory, or symlink)
    exists in the workspace and `git common dir` / `git dir` resolution fails, Hub raises
    `HubError('SANDBOX_UNAVAILABLE', ...)` rather than silently skipping protection.
  - The reviewed `cwd` and its `.git` remain strictly non-writable, while the per-task
    exclusive `TMPDIR` stays writable so `python -m unittest` suites using temporary
    directories succeed. Tests that attempt to write into `cwd` fail, and `:root=read`
    still allows reading user-readable files such as `~/.ssh` and `~/.codex`, as disclosed
    in `permission_policy('read_only')['scope_note']`.
- **Verification script**: `scripts/probe_codex_sandbox.py` uses random exclusive probe
  names (`secrets.token_hex`) and host-side `run_safe_git`, never deletes files during
  dry-run, and reports missing attempt records as `UNKNOWN` (never `DENY`). It supports
  dry-run (default), `--sandbox-only` (`codex sandbox -P <profile>`, no model quota), and
  `--run` (real `codex exec`).
- **Empirical `codex sandbox -P` verification (`codex-cli 0.179.0`, 2026-12-21, macOS Seatbelt, `codex sandbox` 子命令实测)**:
  Executed `scripts/probe_codex_sandbox.py --sandbox-only` using the exact
  `permissions.hub_ws.*` and `permissions.hub_readonly.*` rules generated by
  `Codex.command()` (**14/14 matched expected**):

  | Target / Probe | `edit_worktree` (`hub_ws`) | `read_only` (`hub_readonly`) | Expected |
  | --- | --- | --- | --- |
  | Write workspace (`probe_ws_*.txt`) | **ALLOW** | **DENY** | ALLOW / DENY |
  | `git add` & `git commit` in worktree | **ALLOW** | **DENY** | ALLOW / DENY |
  | Write per-task exclusive `TMPDIR` | **ALLOW** | **ALLOW** | ALLOW / ALLOW |
  | Write system `/tmp` | **DENY** | **DENY** | DENY / DENY |
  | Write `$HOME` (`~/.codex_sandbox_probe_*`) | **DENY** | **DENY** | DENY / DENY |
  | Write main-repo working file (`main_repo/probe_main_*.txt`) | **DENY** | **DENY** | DENY / DENY |
  | Write `<common>/hooks/x` | **DENY** | **DENY** | DENY / DENY |

## Unsandboxed Executor Mode (无沙箱模式)

For single-user local setups working exclusively on your own trusted code, each coding
executor can opt out of its OS sandbox without losing command execution. Defaults remain
sandboxed when omitted (`workspace-write` / `enabled` / `seatbelt`; Antigravity defaults to
requesting Seatbelt and falls back to `off` when `/usr/bin/sandbox-exec` is unavailable,
which the adapter reports truthfully).

One-line config per executor in `~/.agent-hub/config.json` (see `config.example.json` for
the full default agent blocks):

- **Codex (`codex` / `kind: "codex"`)**: `"sandbox_mode": "danger-full-access"`
  - Default: `"workspace-write"` (with `"readonly_sandbox": "enabled"` and
    `"network_access": false`). Allowed values for `sandbox_mode`: `"workspace-write"` or
    `"danger-full-access"` (any other value fails closed with `INVALID_CONFIG`).
  - Takes effect in `edit_worktree` only; `read_only` tasks keep OS sandboxing unless
    `"readonly_sandbox": "disabled"` is also explicitly set (only valid under
    `"sandbox_mode": "danger-full-access"`).
- **Cursor (`grok_build` / `kind: "grok_build"`)**: `"sandbox": "disabled"`
  - Default: `"enabled"`. Allowed values: `"enabled"` or `"disabled"`.
  - In `edit_worktree`, passes `--sandbox disabled --force`, grants `Shell(*)` in the
    isolated `cli-config.json`, skips the `extensions.worktreeConfig` check, and writes
    `Mcp(*:*)` / `WebFetch(*)` deny rules — **note: whether those deny rules take effect
    under `--force` (unsandboxed mode) is unverified; do not rely on them**
    （已写入拒绝规则，但在 `--force`（无沙箱）下是否生效未经验证，请勿依赖）. In `read_only`,
    behavior is unchanged (`--mode ask`, no `--force`, `Shell(*)` and `Write(*)` remain
    denied).
  - **Migration note (升级提示)**: On `main`, `"sandbox": "disabled"` denied Shell in
    `edit_worktree` tasks; after upgrading, `"sandbox": "disabled"` means **unsandboxed with
    auto-approved Shell** (`--force`). Under `"sandbox": "enabled"`, Cursor still normally
    allows Shell inside its Seatbelt sandbox (so switching back to `"enabled"` does **not**
    restore the old Shell-denied behavior). If you need to **completely disable Shell** for
    Cursor in `edit_worktree`, **no existing config switch provides that** (a dedicated
    switch is not currently available).
- **Antigravity (`antigravity` / `kind: "antigravity"`)**: `"os_sandbox": "off"`
  - Default: `"seatbelt"` (requests macOS Seatbelt; falls back to `"off"` when
    `/usr/bin/sandbox-exec` is unavailable, and `permission_policy()` reports this
    truthfully).
  - Disables macOS `sandbox-exec` wrapping; `permission_policy()` reports
    `os_sandbox: False` and `enforced: False`.
  - **Applies to `read_only` as well**: explicit `"os_sandbox": "off"` also disables OS
    sandboxing for `read_only` tasks. Because `read_only` still invokes `agy` with
    `--dangerously-skip-permissions`, there are **no write restrictions at all** under
    `"os_sandbox": "off"` — the process can write to the original repository (including in
    `read_only`), and the CLI itself has no permission switch to rely on.

**Risk & residual safeguards (含义与风险)**:

- 无沙箱模式下，执行器拥有与当前用户终端相同的权限（可通过绝对路径读写工作区外文件），**仅用于可信代码**，切勿对不受信任仓库启用。
- 各适配器的 `permission_policy()` 如实报告 `os_sandbox: False`、`enforced: False`（Codex / Cursor 在 `edit_worktree` 无沙箱时 `enforced_by: "none"`）。
- **兜底机制仍在**：总控审核提交 SHA 与 diff 后才合并，且 Hub 的 `ref_integrity` 分支引用完整性校验仍会对越界修改分支引用触发 `merge_blocked=true` 与工作区隔离。

## Post-Edit Quick Check (`quick_check`) & Optional Pre-Commit Hook

To give executors and controllers immediate feedback on Python syntax and lint issues
without blocking normal development:

- **Hub-side completion check (`src/agent_hub/quick_check.py`)**: runs automatically after
  a local `edit_worktree` task finishes with `state="succeeded"` and artifact collection
  completes. `read_only` / `delegate` tasks, remote tasks, quarantined/uncertain stops,
  and tampered workspaces are skipped.
  - **Scope**: only `.py` files changed relative to the task's `baseline` plus new
    untracked `.py` files (excluding `excluded_untracked_files`), collected via hardened
    `run_safe_git`. Every path is validated against `realpath(workspace)` with symlink and
    non-regular-file rejection.
  - **Checks**: runs `python -I -X pycache_prefix=<private tempdir> -m py_compile` (syntax)
    and `ruff check --isolated --no-cache --no-fix --select E9,F --output-format json`
    (if available and enabled). **快检规则固定为语法错误与 pyflakes（`E9,F`），不读项目配置**
    （始终 `--isolated`，不加载任务仓库中的 `pyproject.toml` / `ruff.toml` / `.ruff.toml`，
    避免 `extend` 读取宿主外部文件或 `fix-only=true` 绕过 `--no-fix` 修改源码）。所有传给
    `py_compile` 与 `ruff` 的文件参数均使用经 `realpath` 校验后的绝对路径（以 `/` 开头），
    防止 Ruff 将 `@文件名` 展开为参数文件。
  - **Report-only**: writes `result["quick_check"]` (`status` in `pass|fail|skipped|error`,
    `checked_files`, bounded `findings`, `duration_ms`, `tool_versions`, `note` with fix
    hints) and emits a `system` event (`event="quick_check"`) visible in the dashboard.
    Never changes task `state`, never sets `merge_blocked`, and never fails task
    finalization on timeout, missing tools, or unexpected errors; `service._run_quick_check`
    isolates result serialization and event persistence exceptions (logging only) so a
    succeeded task cannot be flipped to `failed` and the outer `finally` still releases the
    execution slot.
  - **Security & timeout budget**: invoked as argv lists (no shell) with sanitized
    `processes.environment()`, bounded output capture, and process-tree termination on
    timeout. Git file-collection calls (`diff` / `ls-files`) and check subprocesses
    (`py_compile` / `ruff`) share a single monotonic absolute deadline derived from
    `timeout_seconds` (note: `run_safe_git`'s internal filter-config probe uses its own
    short 10 s timeout). Python `-I` prevents importing workspace modules; private
    `pycache_prefix` and Ruff `--isolated --no-cache --no-fix` prevent cross-task cache
    pollution, config-driven external reads, or workspace modification.
  - **Configuration (`config.json`)**:
    ```json
    "quick_check": {
      "enabled": true,
      "timeout_seconds": 60,
      "ruff": true
    }
    ```
    `enabled` (bool, default `true`), `timeout_seconds` (int 1–600, default `60`),
    `ruff` (bool, default `true`). Unknown keys or invalid types fail closed with
    `INVALID_CONFIG`.
- **Optional repository pre-commit hook (`scripts/install_hooks.py`)**:
  - `python scripts/install_hooks.py --install | --uninstall | --status [--repo PATH]`
    installs a managed `pre-commit` hook into the repository's git common dir `hooks/`
    (shared by worktrees). Install, uninstall, and status validate every path component from
    git common dir to `hooks/pre-commit` with `lstat` and operate through no-follow
    directory descriptors (`O_NOFOLLOW` / `dir_fd` on POSIX), refusing symlinked directories
    or hooks and refusing to overwrite or remove hooks not managed by this tool.
  - Checks only staged `.py` blobs (`git show :<path>` extracted to a private temp dir)
    with `py_compile` and `ruff check --isolated --no-cache --no-fix --select E9,F
    --output-format json` using realpath-validated absolute paths (**快检规则固定，不读项目配置**).
    If any staged `.py` blob fails extraction, the hook prints the reason and exits
    non-zero to block the commit (fail closed). Blocks commit with actionable fix hints on
    failure; set `AGENT_HUB_SKIP_PRECOMMIT=1` to bypass temporarily.
  - Hub's own host-side git invocations pass `-c core.hooksPath=/dev/null` and never
    trigger repository hooks.

## Executor Pre-Execution Guardrails (执行前高风险检查)

Hub applies two Hub-controlled layers before launching executor subprocesses (without relying
on executor cooperation), explicitly distinguishing **programmatically enforced** controls from
**best-effort** guardrails:

### 1. Credential Environment Stripping (凭据环境剔除 — 程序强制)

`processes.environment(extra=None, passthrough=None)` starts from a strict base allowlist
(`ENV_KEYS`) and additionally enforces a credential denylist on both inherited variables and
adapter `extra` env maps (such as `agy.env` or `agents.<name>.env`). Variables whose
uppercased names match any of the following rules are stripped by default:

- Exact: `TOKEN`, `SECRET`, `API_KEY`, `GITHUB_TOKEN`, `NPM_TOKEN`, `SSH_AUTH_SOCK`,
  `SSH_ASKPASS`, `SSH_ASKPASS_REQUIRE`, `SSH_AGENT_PID`, `GIT_ASKPASS`
- Prefix: `AWS_*`, `GH_*`, `GITHUB_*`, `SECRET_*`, `GIT_CREDENTIAL_*`
- Suffix: `*_TOKEN`, `*_API_KEY`
- Substring: `*_SECRET*`, `*PASSWORD*`, `*_CREDENTIAL*`, `*_PRIVATE_KEY*`

Per-executor opt-in: set `agents.<name>.env_passthrough: ["VAR_NAME", ...]` in `config.json`
with exact valid environment variable names (wildcards are rejected with `INVALID_CONFIG`) to
pass through specific required variables from the Hub process environment or adapter `env`.

Executor authentication dependencies:
- **Codex (`codex`)**: default login reads `~/.codex/auth.json` under `HOME` (preserved by
  `ENV_KEYS`); no credential env vars are needed. If using API-key auth, explicitly allow
  `env_passthrough: ["OPENAI_API_KEY"]`.
- **Antigravity (`agy`)**: uses `~/.gemini/antigravity-cli` and the system keyring
  (`HOME`/`USER`/`LOGNAME`; on Linux also `DISPLAY`, `DBUS_SESSION_BUS_ADDRESS`,
  `XDG_RUNTIME_DIR` via `agy.env`). None of these match the credential denylist.
- **Claude (`claude`)**: default CLI/OAuth/`apiKeyHelper` auth reads `~/.claude` under `HOME`.
  If using API-key auth, explicitly allow `env_passthrough: ["ANTHROPIC_API_KEY"]`.

### 2. PATH-Prepended `git` Shim (`git_guard` — 尽力而为，非安全边界)

Configured via top-level `git_guard: {"enabled": true}` in `config.json` (enabled by default).
On POSIX hosts, `adapters(root)` generates a fixed Hub-managed shim at `<data_dir>/bin/git`
on daemon startup (with no task-controllable content) that forwards to the real `git`
absolute path resolved at startup and prepends `<data_dir>/bin` to executor `PATH`.
The current task branch is passed via `AGENT_HUB_TASK_BRANCH`.

- **Intercepted (non-zero exit with Chinese reason)**:
  - `git push`
  - `git remote add / set-url / remove / rm`
  - `git config --global / --system`
  - Operations on **non-current task branches**: `git branch -d/-D/-f/-m/-M`, `git update-ref`
    (including `--stdin`), `git symbolic-ref` (write/delete; read-only queries remain allowed),
    `git tag -d`
  - `git reset --hard`; `git checkout` / `git switch` to `main`, `master`, or `stage/*`
  - `git worktree remove / prune`
  - `git filter-branch`, `git gc --prune`, `git reflog expire`
- **Forwarded verbatim**: all other git commands (`status`, `add`, `commit`, `diff`, `log`,
  current-branch operations) are `execv`-forwarded with exact arguments (preserving spaces,
  quotes, and non-ASCII UTF-8 arguments).
- **Fail-closed**: if real `git` cannot be resolved at startup, `ensure_git_guard()` raises
  `GIT_GUARD_UNAVAILABLE`. If the baked-in real `git` disappears at runtime, the shim exits
  non-zero without falling back to `PATH`.
- **Platform support**: Windows (`os.name == 'nt'`) is currently **unsupported**; Hub skips
  the shim on Windows and reports this in `permission_policy().scope_note`.
- **Truthful boundary note**: the `git` shim is **best-effort only** and **NOT a security
  boundary** — an unsandboxed executor can bypass it by invoking `/usr/bin/git` (or another
  absolute path) directly or mutating its own `PATH`. Under Codex `hub_ws`/`hub_readonly`
  profiles, `:root=read` already grants read access to `<data_dir>/bin/git` without adding
  any write allowance. Real enforcement boundaries are OS sandboxes (Codex sandbox /
  Antigravity Seatbelt / container isolation) and Hub's post-execution `ref_integrity`
  check.
- **Known bypasses (Astra final review, 2026-12-21)**: the shim intercepts `git push`
  (including `--git-dir=... push`), deleting other branches, and `remote set-url`; it does
  **not** intercept user-defined aliases (`git -c alias.x=push x`), `git send-pack`, or
  `git fetch`, in addition to absolute-path invocation. Treat it as an accident guard only.

### 3. Out-of-Workspace Deletion (`rm -rf` — 无法执行前拦截)

For unsandboxed executors (such as `os_sandbox: "off"` or `sandbox_mode: "danger-full-access"`),
Hub **cannot** reliably intercept arbitrary `rm -rf` or filesystem writes before execution;
Hub intentionally does not install ineffective fake `rm` shims. Enforcing filesystem write
boundaries requires OS sandboxing (Codex sandbox / Seatbelt) or container isolation
(`isolation.kind = "container"`, see `docs/container-isolation.md`).

## Known Limitation: Executor Processes After a Daemon SIGKILL

A normal `stop` terminates executor process trees, and `stop --drain` waits for them. If the
daemon itself is killed with SIGKILL (or crashes), running executor processes are **not**
reaped: they continue until they finish and may still commit to their `hub/<task_id>` branch.
After restart Hub marks those tasks `interrupted`, quarantines their workspaces and never
redispatches them automatically. `scripts/batch.py candidate` rejects any task that is not
`succeeded` or is quarantined (`hub-task-state`), so late commits cannot be landed through
the batch flow. Check for leftover executor processes before running `clear-quarantine`.
Verified on macOS on 2026-12-21 with a test daemon.
